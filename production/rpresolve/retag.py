"""
rpresolve.retag: set the Input Color Space and Data Level of clips already in
the media pool to what rpresolve.detect reads from their files, the tags
ingest writes at import, for a pool imported before it or tagged wrong.

What it keeps:
- detect runs on each clip's own file. A row detect cannot pin (review) and a
  corrupt file are never tagged and are listed as needing a person. A person's
  colour mode on the card record counts, as in ingest (with_answers); a
  derived file or a proxy is left, as ingest leaves it.
- A clip whose tags already match is skipped. An offline clip and a camera RAW
  clip (BRAW: RCM decodes it without an input tag) are listed and not touched.
  A project that is not colour managed is refused whole (T30: the tag only
  counts under colour management).
- Each change is a WARNING in the dry run, and so is a clip graded on any
  timeline (a node graph that is not default): its look changes with its input.
- A real run exports the project as a .drp first (snapshot.project), journals
  each clip's tags before (the undo record), writes, and reads every tag back
  exactly; one that does not stick is FAILED and named in problems.

Only 'Panasonic V-Gamut/V-Log' has been written through the API and read back
(detect's docstring); for every other name the read-back is the proof.
"""

import os

from . import api, grade, snapshot
from . import detect as rpdetect
from .ingest import DATA_LEVELS, SKIP_PROFILES, norm_path, with_answers
from .workflows import (Refused, _check, _find_bin, _media_id, _walk_bins, plan_sha,
                        require_color_managed)

ICS, LEVEL = "Input Color Space", "Data Level"
RAW = "camera RAW (BRAW): RCM decodes it without an input tag"
LEFT = ("offline", "refused", "needs a person", "left", "not found", "ambiguous")


def changes(e):
    """{property: value} of the proposed tags that differ from the clip's current ones."""
    cur, new = e["current"], e["proposed"]
    out = {}
    if new.get("input_color_space") and new["input_color_space"] != cur.get("input_color_space"):
        out[ICS] = new["input_color_space"]
    if new.get("data_level") and new["data_level"] != cur.get("data_level"):
        out[LEVEL] = new["data_level"]
    return out


def describe(e):
    """'<name>: Input Color Space A -> B, Data Level C -> D' for a planned row."""
    cur = {ICS: e["current"].get("input_color_space"), LEVEL: e["current"].get("data_level")}
    return f"{e['name']}: " + ", ".join(f"{k} {cur[k] or 'none'} -> {v}" for k, v in changes(e).items())


def _why(row):
    if row.get("answer"):
        return row["note"]
    note = row.get("note") or ""
    return (f"detect: {row.get('camera') or 'camera unknown'}, {row.get('profile')} (rule "
            f"{row.get('rule')}, {row.get('confidence')} confidence)" + (f"; {note}" if note else ""))


def _graded(project, ids):
    """{clip id: ['<timeline> V<t> #<n>', ...]}: the video items of those clips whose node
    graph is not default (grade.is_default_graph). Reads each item's current version only."""
    out = {}
    for i in range(1, int(project.GetTimelineCount() or 0) + 1):
        tl = project.GetTimelineByIndex(i)
        if not tl:
            continue
        for t in range(1, int(tl.GetTrackCount("video") or 0) + 1):
            for n, it in enumerate(tl.GetItemListInTrack("video", t) or [], 1):
                mid = _media_id(it)
                if mid not in ids:
                    continue
                g = api._safe_call(it, "GetNodeGraph")
                if g and not grade.is_default_graph(grade.graph_fingerprint(g)):
                    out.setdefault(mid, []).append(f"{tl.GetName()} V{t} #{n}")
    return out


def _pick(walked, wanted):
    """(bin, clip) pairs for the clips named by unique id or exact name, and a row for each
    name that is not found or names two clips: reported, never guessed."""
    by_id = {c.GetUniqueId(): (b, c) for b, c in walked}
    picked, rows = {}, []
    for ref in dict.fromkeys(wanted):
        hit = [by_id[ref]] if ref in by_id else [(b, c) for b, c in walked if c.GetName() == ref]
        if len(hit) == 1:
            picked[hit[0][1].GetUniqueId()] = hit[0]
        else:
            rows.append({"id": "", "name": ref, "bin": "", "current": {}, "proposed": {},
                         "why": "", "graded": [],
                         "result": "ambiguous" if hit else "not found",
                         "reason": (f"{len(hit)} clips are named '{ref}'; use a unique id" if hit
                                    else "no clip under this bin has this id or name")})
    return list(picked.values()), rows


def retag_input_space(resolve, project_name, folder="", clips=None, dry_run=True, project_id=None,
                      check_cancel=None, expect_sha=None, exists=os.path.exists,
                      detect_paths=None, before_write=None):
    """Plan, and unless dry_run write, detect's Input Color Space and Data Level onto the
    clips of `folder` (a bin path, '' for the whole pool) and its sub-bins, or only the
    `clips` named there (unique ids or exact names). Returns {project, dry_run, plan_sha,
    folder, results, counts, retagged, problems, undo, exit_status}: 0 every clip tagged
    as detect reads it, 2 a clip was left (offline, camera RAW, needs a person, derived,
    not found), 1 a tag did not stick."""
    detect_paths = detect_paths or rpdetect.detect_paths
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    require_color_managed(project)
    _, root = api.media_pool_root(project)
    where = folder or "Master"
    walked = list(_walk_bins(_find_bin(root, folder) if folder else root, folder))
    plan = []
    if clips:
        walked, plan = _pick(walked, clips)

    probe = []
    for b, clip in walked:
        e = {"id": clip.GetUniqueId(), "name": clip.GetName(), "bin": b, "current": {},
             "proposed": {}, "why": "", "graded": [], "result": "planned", "reason": ""}
        path = clip.GetClipProperty("File Path") or ""
        kind = str(clip.GetClipProperty("Type") or "")
        if not path:
            e.update(result="skipped", reason=f"not a file-backed clip ({kind or 'no type'})")
        elif kind.lower() == "audio":
            e.update(result="skipped", reason="sound with no picture takes no input colour space")
        elif kind and "video" not in kind.lower():
            e.update(result="skipped", reason=f"a {kind} clip, not video; detect reads video only")
        elif not exists(path):
            e.update(result="offline", reason="the clip's file is missing, so detect cannot read it")
        elif os.path.splitext(path)[1].lower() == ".braw":
            e.update(result="refused", reason=RAW)
        else:
            e["current"] = {"input_color_space": str(clip.GetClipProperty(ICS) or ""),
                            "data_level": str(clip.GetClipProperty(LEVEL) or "")}
            e["path"] = path
            probe.append(path)
        plan.append(e)

    found = {norm_path(r["path"]): r for r in with_answers(detect_paths(probe)[0])} if probe else {}
    for e in plan:
        path = e.pop("path", None)
        if path is None:
            continue
        row = found.get(norm_path(path))
        cs, profile = (row or {}).get("input_color_space", ""), (row or {}).get("profile", "")
        if row is None:
            e.update(result="needs a person", reason="detect returned no row for this file")
        elif profile in SKIP_PROFILES and profile != rpdetect.CORRUPT:
            e.update(result="left", reason=SKIP_PROFILES[profile] + "; never tagged, as ingest leaves it")
        elif row.get("answer") and not cs:
            e.update(result="left", reason=row["note"])
        elif not cs:
            e.update(result="needs a person", reason=(
                "detect: corrupt or truncated file" if profile == rpdetect.CORRUPT else
                "detect could not pin a profile: " + (row.get("note") or "no note")))
        elif cs == rpdetect.CS_CAMERA_RAW:
            e.update(result="refused", reason=RAW)
        else:
            level = DATA_LEVELS.get(row.get("data_level", ""), "")
            e.update(proposed={"input_color_space": cs, "data_level": level}, why=_why(row))
            if not level:
                e["reason"] = "the file does not say its range, so Data Level stays as it is"
            if not changes(e):
                e["result"] = "already tagged"

    planned = [e for e in plan if e["result"] == "planned"]
    graded = _graded(project, {e["id"] for e in planned}) if planned else {}
    for e in planned:
        e["graded"] = graded.get(e["id"], [])
    sha = plan_sha("retag_input_space", pin.unique_id, where, list(clips or []),
                   [[e["id"], e["name"], e["result"], e["current"], e["proposed"], e["graded"]]
                    for e in plan])
    undo = [{"id": e["id"], "name": e["name"], "bin": e["bin"],
             "input_color_space_before": e["current"]["input_color_space"],
             "data_level_before": e["current"]["data_level"]} for e in planned]
    warnings = [f"{len(planned)} clip(s) in '{where}' change their input tags in the pool; "
                "every timeline that uses them reads them anew"] if planned else []
    for e in planned:
        if e["graded"]:
            more = f" and {len(e['graded']) - 5} more" if len(e["graded"]) > 5 else ""
            warnings.append(f"'{e['name']}' is graded ({', '.join(e['graded'][:5])}{more}): "
                            "its look changes with its input")
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "dry_run": dry_run,
           "plan_sha": sha, "folder": where, "undo": undo, "retagged": [], "problems": [],
           "policy_warnings": warnings}
    if not dry_run:
        if expect_sha != sha:
            raise Refused("the plan changed since the dry run (the clips, their tags, their files "
                          "or their grades differ); run the dry run again and review it")
        check = _check(pin, pm, check_cancel)
        if planned:
            snapshot.project(pm, project)
            if before_write:
                before_write(undo)  # each clip's tags before are on record before the first write
        by_id = {c.GetUniqueId(): c for _, c in walked}
        try:
            for e in planned:
                check()
                clip = by_id[e["id"]]
                try:
                    for key, value in changes(e).items():
                        api.set_clip_property_checked(clip, key, value)
                    # a second write could move the first: both must still read as planned
                    after = {"input_color_space": str(clip.GetClipProperty(ICS) or ""),
                             "data_level": str(clip.GetClipProperty(LEVEL) or "")}
                    drift = changes({"current": after, "proposed": e["proposed"]})
                    if drift:
                        raise api.WriteNotApplied("read back after the write: " + ", ".join(
                            f"{k} is not {v}" for k, v in drift.items()))
                    e["result"] = "retagged"
                    out["retagged"].append({"id": e["id"], "name": e["name"], **after})
                except api.WriteNotApplied as err:
                    e["result"] = f"FAILED: {err}"
                    out["problems"].append(f"{e['name']}: {err}")
        except BaseException as stop:
            stop.retagged = list(out["retagged"])
            if out["retagged"]:
                stop.args = (f"{stop.args[0] if stop.args else stop} ({len(out['retagged'])} clip(s) "
                             "already retagged; the journal lists them)",) + tuple(stop.args[1:])
            raise
    out["results"] = plan
    counts = {}
    for e in plan:
        k = e["result"].split(":")[0]
        counts[k] = counts.get(k, 0) + 1
    out["counts"] = counts
    failed = any(e["result"].startswith("FAILED") for e in plan)
    left = any(e["result"] in LEFT for e in plan)
    out["exit_status"] = 1 if failed else (2 if left else 0)
    return out
