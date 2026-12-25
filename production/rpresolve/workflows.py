"""
rpresolve.workflows: the orchestration behind the MCP tools (and the
script's offline detect and survey), as functions that return a dict and
raise typed errors. The MCP server calls the write paths, so every write
enforces the same gates.

Nothing here prints or exits the interpreter. Preconditions that fail raise
Refused (a ResolveAPIError); Resolve problems raise api's own errors;
detect.ToolMissing and cutlist.CutlistError pass through.

Write paths (ingest, cut, duplicate_auto, set_color_management,
timeline_from_clips, apply_grade, stabilize, queue_render and its destination form,
queue_destination, create_captions, sync, trim_review_markers) pin the open project by name (and unique id when
given), re-check the pin before every batch of writes, and take a
`check_cancel` callable that raises to stop at the next safe point. A dry
run returns a plan_sha; a real run given that sha refuses when the plan it
would carry out differs from the one the dry run showed.
"""

import hashlib
import json
import math
import os
import subprocess
import re
import time
from pathlib import Path

from . import api, captions, grade
from . import detect as rpdetect
from . import filmed as rpfilmed
from . import ingest as rpingest
from . import proxies as rpproxies
from . import relink as rprelink
from . import snapshot
from . import squeeze as rpsqueeze
from .renderguard import RenderGuard

# RPRESOLVE_SURVEY_PYTHON names another Python 3.14+ (the survey needs compression.zstd).
SURVEY_PYTHON = os.environ.get("RPRESOLVE_SURVEY_PYTHON") or "/opt/homebrew/bin/python3.14"
SURVEY_SCRIPT = Path(__file__).resolve().parent.parent / "resolve_survey.py"


class Refused(api.ResolveAPIError):
    """A precondition failed; nothing was written."""


def plan_sha(*parts):
    """sha256 of the canonical JSON of parts: what a dry run showed."""
    blob = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def check_exclude(path, hits_of, where):
    """The operator's exclude list as a report (cutlist.exclude_report) once hits_of(takes)
    names no take in `where`; None when no list is given. Raises Refused on a relative path,
    a list that cannot be read, or any hit."""
    from . import cutlist
    if not path:
        return None
    if not os.path.isabs(path):
        raise Refused("exclude must be an absolute path")
    try:
        ex = cutlist.load_exclude(path)
        hits = hits_of(ex["takes"])
    except cutlist.CutlistError as e:
        raise Refused(str(e))
    if hits:
        raise Refused(f"excluded take(s) in {where}: " + "; ".join(hits))
    return cutlist.exclude_report(ex)


def _check(pin, pm, check_cancel):
    def check():
        if check_cancel:
            check_cancel()
        pin.check(pm)
    return check


# ---------------------------------------------------------------------------
# detect (offline)
# ---------------------------------------------------------------------------

def detect(paths):
    """Classify media under paths. Returns {rows, missing, summary, counts,
    exit_status}: exit_status 0 all pinned, 2 any needs review. Raises
    Refused when no video file was found; ToolMissing passes through."""
    rows, missing = rpdetect.detect_paths(paths)
    if not rows:
        raise Refused("No video files found (directories are searched recursively).")
    corrupt = sum(1 for r in rows if r["profile"] == rpdetect.CORRUPT)
    review = sum(1 for r in rows if rpdetect.needs_review(r)) - corrupt
    return {"rows": rows, "missing": missing, "summary": rpdetect.summarize(rows),
            "counts": {"pinned": len(rows) - review - corrupt, "review": review,
                       "corrupt": corrupt},
            "exit_status": 2 if review or corrupt else 0}


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------

def require_color_managed(project):
    """Raise Refused unless the project is DaVinci YRGB Color Managed, naming what it is."""
    mode = str(project.GetSetting("colorScienceMode") or "")
    if not mode.startswith("davinciYRGBColorManaged"):
        raise Refused(f"colorScienceMode is '{mode}'. Input color space tags only take effect "
                      "under DaVinci YRGB Color Managed; set it in Project Settings first.")


def ingest(resolve, project_name, paths, parent="Source", dry_run=False, project_id=None,
           rows=None, check_cancel=None, expect_sha=None):
    """Detect, plan and (unless dry_run) import and tag, in the open project
    named project_name. Returns {project, dry_run, plan, results, counts,
    missing, flagged, exit_status, plan_sha, policy_warnings (one line per card with a clip
    whose squeeze nothing answers: squeeze.open_lines)}. exit_status: 0 done as planned,
    2 something needs a person (Review, corrupt, VFR), 1 any FAILED row."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    require_color_managed(project)
    missing = []
    if rows is None:
        rows, missing = rpdetect.detect_paths(paths)
    rows = rpingest.with_answers(rows)
    if not rows:
        raise Refused("No video files found (directories are searched recursively).")

    project = pin.check(pm)
    media_pool, root = api.media_pool_root(project)
    plan = rpingest.plan_ingest(rows, rpingest.pool_file_paths(root), parent=parent)
    sha = plan_sha("ingest", pin.unique_id, plan)
    if not dry_run and expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (files or the media pool differ); "
                      "run the dry run again and review it")
    if dry_run:
        results = [{"path": e["path"], "bin": "/".join(e["bin"] or []), "action": e["action"],
                    "result": "planned" if e["action"] != rpingest.SKIP else "skipped",
                    "input_color_space": e["input_color_space"], "data_level": e["data_level"]}
                   for e in plan]
    else:
        previous = media_pool.GetCurrentFolder()
        try:
            results = rpingest.apply_plan(media_pool, root, plan,
                                          check=_check(pin, pm, check_cancel))
        finally:
            if previous:
                media_pool.SetCurrentFolder(previous)
    counts = {}
    for r in results:
        key = r["result"].split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    # A Review file, a corrupt file, or a VFR clip that must be conformed to
    # CFR before editing needs a person.
    flagged = [e["path"] for e in plan
               if (e["bin"] and e["bin"][-1] == rpingest.REVIEW_BIN)
               or e["profile"] == rpdetect.CORRUPT or e["reason"].startswith("VFR")]
    failed = any(r["result"].startswith("FAILED") for r in results)
    return {"project": {"name": pin.name, "id": pin.unique_id}, "dry_run": dry_run,
            "plan": plan, "results": results, "counts": counts, "missing": missing,
            "flagged": flagged, "plan_sha": sha,
            "policy_warnings": rpsqueeze.open_lines(e["path"] for e in plan if e["action"] != rpingest.SKIP),
            "exit_status": 1 if failed else (2 if flagged else 0)}


# ---------------------------------------------------------------------------
# relink
# ---------------------------------------------------------------------------

def _probe_file(path):
    """Comparable facts of a media file from ffprobe, or None when it cannot be read."""
    info, _ = rpdetect.run_ffprobe(path)
    if not info:
        return None
    return rprelink.probe_facts(info, captions.file_start(info)[0])


def _find_bin(root, path):
    current = root
    for part in [p for p in path.split("/") if p]:
        current = next((f for f in current.GetSubFolderList() or [] if f.GetName() == part), None)
        if current is None:
            raise Refused(f"there is no bin '{path}' in the media pool")
    return current


def _walk_bins(folder, prefix=""):
    """(bin path, clip) for every clip under folder, depth first."""
    for clip in folder.GetClipList() or []:
        yield prefix or "Master", clip
    for sub in folder.GetSubFolderList() or []:
        yield from _walk_bins(sub, f"{prefix}/{sub.GetName()}" if prefix else sub.GetName())


def _same_path(a, b):
    return rprelink.nfc(os.path.normpath(a)) == rprelink.nfc(os.path.normpath(b))


def relink(resolve, project_name, search_roots, folder=None, dry_run=True, project_id=None,
           max_items=None, check_cancel=None, expect_sha=None, probe=None,
           exists=os.path.exists, stat=os.stat, index=None, online=False):
    """Point offline clips of the open project at files under search_roots that
    verify as the same take (rpresolve.relink: timecode, frames, resolution and
    frame rate). A clip that is offline at plan time is planned; with online
    true, an online clip is planned too, with a warning, when another file
    verifies as the same take (its own file never counts). The clip keeps its
    identity, timeline items, grade and tags, and each relink is read back. A
    real run that relinks exports the project as a .drp first (snapshot.project). Returns {project, dry_run, results, counts, online, relinked,
    problems, ui_restore_problems, plan_sha, exit_status}. exit_status: 0 every
    offline clip relinked, 2 some offline clip remains (nothing verified for
    it, or max_items stopped the run), 1 any relink failed or drifted.
    index: rprelink.index_roots(search_roots), when the caller walked the roots
    before taking the Resolve lock."""
    probe_file = probe or _probe_file
    cache = {}

    def probe(path):  # one ffprobe per file per call, however many clips name it
        if path not in cache:
            cache[path] = probe_file(path)
        return cache[path]

    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    start = _find_bin(root, folder) if folder else root
    prefix = "/".join(p for p in (folder or "").split("/") if p)  # bins are named from the root
    pool, offline, was_online = {}, [], set()
    for bin_path, clip in _walk_bins(start, prefix):
        props = clip.GetClipProperty() or {}
        path = props.get("File Path") or ""
        if not path:
            continue  # generators, compound clips, titles: not file-backed
        pool[clip.GetUniqueId()] = clip
        if not exists(path):
            offline.append((bin_path, clip, props))
        elif online:
            was_online.add(clip.GetUniqueId())
    online_count = len(pool) - len(offline)
    if online:  # planned after the offline ones, in pool order
        offline += [(b, c, c.GetClipProperty() or {}) for b, c in _walk_bins(start, prefix)
                    if c.GetUniqueId() in was_online]

    if index is None:
        index = rprelink.index_roots(search_roots, check=check_cancel)
    volumes = {}
    for _, c, p in offline:
        if c.GetUniqueId() in was_online:
            continue  # its file is there: not an offline path
        v = rprelink.volume_of(p["File Path"])
        volumes[v] = volumes.get(v, 0) + 1
    votes = rprelink.folder_votes([os.path.basename(p["File Path"]) for _, _, p in offline], index)
    entries = []
    for bin_path, clip, props in offline:
        if check_cancel:
            check_cancel()
        facts = rprelink.clip_facts(props)
        probed = []
        if facts["kind"] == "video":
            for cand in rprelink.rank_candidates(index.get(rprelink.name_key(os.path.basename(facts["path"])), []), votes):
                if _same_path(cand, facts["path"]):
                    continue  # an online clip's own file is not another copy
                try:
                    probed.append((cand, probe(cand), stat(cand).st_size))
                except OSError:
                    probed.append((cand, None, None))
        decision = rprelink.decide(facts, probed, search_roots)
        mtime = None
        if decision["status"] == rprelink.VERIFIED:
            try:
                mtime = stat(decision["path"]).st_mtime
            except OSError:
                decision.update(status=rprelink.NO_MATCH, path="", reason="the file vanished while planning")
        entries.append({"id": clip.GetUniqueId(), "name": clip.GetName(), "bin": bin_path,
                        "online": clip.GetUniqueId() in was_online,
                        "old_path": facts["path"], "new_path": decision["path"],
                        "status": decision["status"], "reason": decision["reason"],
                        "alternates": decision["alternates"], "size": decision["size"], "mtime": mtime})
    sha = plan_sha("relink", pin.unique_id,
                   [[e["id"], e["old_path"], e["status"], e["new_path"], e["size"], e["mtime"]]
                    for e in entries], *(["online"] if online else []))
    verified = [e for e in entries if e["status"] == rprelink.VERIFIED]
    moving = [e["name"] for e in verified if e["online"]]
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "dry_run": dry_run,
           "plan_sha": sha, "online": online_count, "offline_volumes": dict(sorted(volumes.items())),
           "problems": [], "ui_restore_problems": [],
           "relinked": [], "exit_status": 0,
           "policy_warnings": [f"{len(moving)} online clip(s) would move to another copy of the "
                               "same take: " + ", ".join(moving[:10])] if moving else []}

    def row(e, result, **more):
        return {"id": e["id"], "name": e["name"], "bin": e["bin"], "old_path": e["old_path"],
                "new_path": e["new_path"], "status": e["status"], "reason": e["reason"],
                "alternates": e["alternates"], "result": result, **more}

    if dry_run:
        out["results"] = [row(e, "planned" if e["status"] == rprelink.VERIFIED else "refused")
                          for e in entries]
    else:
        if expect_sha and expect_sha != sha:
            raise Refused("the plan changed since the dry run (the media pool or the files under "
                          "the search roots differ); run the dry run again and review it")
        todo = verified[:max_items] if max_items else verified
        if todo:
            snapshot.project(pm, project)
        done = {e["id"]: None for e in todo}
        check = _check(pin, pm, check_cancel)
        previous = media_pool.GetCurrentFolder()
        snap = api.UISnapshot(resolve, project)
        with snap:
            try:
                for e in todo:
                    check()
                    done[e["id"]] = _relink_one(media_pool, pool[e["id"]], e, exists, stat)
                    if done[e["id"]]["result"] == "relinked":
                        out["relinked"].append({"id": e["id"], "name": e["name"],
                                                "old_path": e["old_path"], "new_path": e["new_path"]})
            except BaseException as stop:
                # A stop part-way (project switched, cancel, a Resolve error) must not lose
                # which clips already moved: the journal's error line carries them.
                stop.relinked = list(out["relinked"])
                if out["relinked"]:
                    stop.args = (f"{stop.args[0] if stop.args else stop} ({len(out['relinked'])} clip(s) "
                                 "were already relinked; the journal lists them)",) + tuple(stop.args[1:])
                raise
            finally:
                if previous:
                    media_pool.SetCurrentFolder(previous)
        out["ui_restore_problems"] = snap.problems
        results = []
        for e in entries:
            if e["id"] in done and done[e["id"]] is not None:
                r = done[e["id"]]
                results.append(row(e, r["result"], drift=r.get("drift") or {}))
                if r.get("drift"):
                    out["problems"].append(f"{e['name']}: {', '.join(r['drift'])} read differently "
                                           "after the relink; nothing was set back")
            elif e["status"] == rprelink.VERIFIED:
                results.append(row(e, "not attempted (max_items)"))
            else:
                results.append(row(e, "refused"))
        out["results"] = results
        failed = any(r["result"].startswith("FAILED") for r in results)
        # An online clip with no other copy is not a clip left offline.
        left = any(r["result"] != "relinked" and not (e["online"] and r["result"] == "refused")
                   for e, r in zip(entries, results))
        out["exit_status"] = 1 if failed or out["problems"] else (2 if left else 0)
    counts = {}
    for r in out["results"]:
        key = r["result"].split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    out["counts"] = counts
    out["status_counts"] = {}
    for e in entries:
        out["status_counts"][e["status"]] = out["status_counts"].get(e["status"], 0) + 1
    return out


def _set_filmed_rate(clip, probe):
    """A note for the result row; a clip on a timeline keeps its rate."""
    try:
        want = probe(clip.GetClipProperty("File Path"))["fps"]
    except ValueError:
        return ", filmed rate unreadable, so its rate stays"
    if abs(float(clip.GetClipProperty("FPS")) - float(want)) <= 0.01:
        return ""
    if str(clip.GetClipProperty("Usage") or "0") != "0":
        return f", filmed at {want} but a timeline uses it, so its rate stays"
    clip.SetClipProperty("FPS", want)
    if abs(float(clip.GetClipProperty("FPS")) - float(want)) > 0.01:
        return f", could not set {want} fps"
    return f" at {want} fps"


def _relink_one(media_pool, clip, e, exists, stat):
    """Relink one verified clip and read it back: {result, drift}."""
    props = clip.GetClipProperty() or {}
    if not e.get("online") and exists(props.get("File Path") or ""):
        return {"result": "skipped: the clip is online now"}
    if e.get("online") and not _same_path(props.get("File Path") or "", e["old_path"]):
        return {"result": "skipped: the clip moved since the plan"}
    try:
        size = stat(e["new_path"]).st_size
    except OSError:
        return {"result": "FAILED: the file is gone"}
    if size != e["size"]:
        return {"result": "FAILED: the file changed since the plan"}
    before = {k: props.get(k) for k in rprelink.STABLE_PROPS}
    ok = media_pool.RelinkClips([clip], os.path.dirname(e["new_path"]))
    after = clip.GetClipProperty() or {}
    if not ok:
        return {"result": "FAILED: Resolve's RelinkClips returned false"}
    if not _same_path(after.get("File Path") or "", e["new_path"]):
        return {"result": f"FAILED: File Path reads '{after.get('File Path')}' after the relink"}
    return {"result": "relinked", "drift": rprelink.drift(before, after)}


# ---------------------------------------------------------------------------
# link_proxies
# ---------------------------------------------------------------------------

def link_proxies(resolve, project_name, folder=None, dry_run=True, project_id=None,
                 check_cancel=None, expect_sha=None, exists=os.path.exists,
                 probe=rpfilmed.read):
    """Link each BRAW clip of the open project to its ProRes LT proxy in folder
    (default rpproxies.proxy_dir) and set the project to prefer proxies, each
    read back. A clip no timeline uses then takes the rate it was filmed at:
    after the link, because Resolve refuses a link on a clip at a changed rate.
    A real run that links or switches the mode exports the project as a .drp
    first (snapshot.project).
    Returns {project, dry_run, folder, results, counts, plan_sha,
    exit_status}. exit_status: 0 every clip is on its proxy, 2 some have none
    yet, 1 a link failed."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, root = api.media_pool_root(project)
    folder = folder or rpproxies.proxy_dir(pin.name)
    clips = [(c, c.GetClipProperty() or {}) for _, c in _walk_bins(root)]
    rows = rpproxies.plan_links(clips, folder, exists=exists)
    sha = plan_sha("link_proxies", pin.unique_id, folder,
                   [(r["name"], r["action"]) for r in rows])
    if not dry_run and expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again and review it")
    if not dry_run and (any(r["action"] == "link" for r in rows) or
                        str(project.GetSetting("perfProxyMediaMode")) != rpproxies.PREFER_PROXIES):
        snapshot.project(pm, project)
    results = []
    check = _check(pin, pm, check_cancel)
    for r in rows:
        result = r["action"] if dry_run or r["action"] != "link" else None
        if result is None:
            check()
            ok = r["clip"].LinkProxyMedia(r["proxy"])
            read = r["clip"].GetClipProperty("Proxy Media Path")
            result = "linked" if ok and read == r["proxy"] else f"FAILED: reads '{read}'"
            if result == "linked":
                result += _set_filmed_rate(r["clip"], probe)
        results.append({"name": r["name"], "proxy": r["proxy"], "result": result})
    mode = str(project.GetSetting("perfProxyMediaMode"))
    if not dry_run and mode != rpproxies.PREFER_PROXIES:
        project.SetSetting("perfProxyMediaMode", rpproxies.PREFER_PROXIES)
        mode = str(project.GetSetting("perfProxyMediaMode"))
    counts = {}
    for r in results:
        key = r["result"].split(":")[0].split(",")[0]
        counts[key] = counts.get(key, 0) + 1
    failed = "FAILED" in counts or (not dry_run and mode != rpproxies.PREFER_PROXIES)
    return {"project": {"name": pin.name, "id": pin.unique_id}, "dry_run": dry_run,
            "folder": folder, "results": results, "counts": counts, "proxy_mode": mode,
            "plan_sha": sha, "exit_status": 1 if failed else (2 if "no proxy yet" in counts else 0)}


# ---------------------------------------------------------------------------
# survey (offline, Python 3.14 subprocess)
# ---------------------------------------------------------------------------

def _wanted_items(items, count):
    """None means every item; an explicit empty list is an error, not 'all'."""
    if items is None:
        return list(range(1, count + 1))
    if not items:
        raise Refused("items is empty; leave it out to take every item.")
    return sorted(set(items))


def _free_values(name, values):
    """Values for a nargs='+' option. One starting with '-' would be read as
    a second option (e.g. --out), and '--' cannot guard a nargs list."""
    if not values:
        raise Refused(f"{name} is empty; leave it out to take the default.")
    bad = [v for v in values if not isinstance(v, str) or not v or v.startswith("-")]
    if bad:
        raise Refused(f"{name} values must be non-empty and not start with '-': {bad!r}")
    return values


def survey_command(out, json_out=None, projects=None, projects_dir=None, metadata_cache=None,
                   no_metadata_cache=False, tree_labels=None, python=SURVEY_PYTHON,
                   script=SURVEY_SCRIPT):
    """The argv that runs resolve_survey.py."""
    cmd = [python, str(script), "--out", out]
    if json_out:
        cmd += ["--json", json_out]
    if projects is not None:
        cmd += ["--projects", *_free_values("projects", projects)]
    if projects_dir:
        cmd += ["--projects-dir", projects_dir]
    if metadata_cache:
        cmd += ["--metadata-cache", metadata_cache]
    if no_metadata_cache:
        cmd.append("--no-metadata-cache")
    if tree_labels is not None:
        cmd += ["--tree-labels", *_free_values("tree_labels", tree_labels)]
    return cmd


def survey(out, json_out=None, projects=None, projects_dir=None, metadata_cache=None,
           no_metadata_cache=False, tree_labels=None, capture=False, timeout=None):
    """Run the read-only survey (it reads Project.db snapshots, never
    Resolve). Returns {returncode, out, json_out, stdout_tail, stderr_tail};
    with capture=False the survey's own output goes to this process's
    stdout and stderr. Raises Refused when Python 3.14 or the script is
    missing."""
    if not os.path.exists(SURVEY_PYTHON):
        raise Refused(f"{SURVEY_PYTHON} not found. The survey needs Python 3.14+ "
                      "(compression.zstd); install it with Homebrew (python@3.14) "
                      "or set RPRESOLVE_SURVEY_PYTHON.")
    if not SURVEY_SCRIPT.exists():
        raise Refused(f"{SURVEY_SCRIPT} not found; keep resolve_survey.py next to "
                      "resolve_workflow.py.")
    cmd = survey_command(out, json_out, projects, projects_dir, metadata_cache,
                         no_metadata_cache, tree_labels)
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "encoding": "utf-8",
          "errors": "replace"} if capture else {}
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise Refused(f"the survey did not finish within {timeout}s")
    tail = (lambda t: (t or "")[-2000:]) if capture else (lambda t: "")
    return {"returncode": proc.returncode, "out": out, "json_out": json_out,
            "stdout_tail": tail(proc.stdout if capture else ""),
            "stderr_tail": tail(proc.stderr if capture else "")}


# ---------------------------------------------------------------------------
# cut
# ---------------------------------------------------------------------------

def _clip_sources(m, clips):
    """The manifest sources the clips' spans play from, in manifest order."""
    from . import cutlist
    ids = {cutlist.source_for(m, s)["id"] for c in clips for s in c["spans"]}
    return [s for s in cutlist.sources(m) if s["id"] in ids]


def cut_gate(manifest_path, only=None, audio=True, force=False, exclude=None):
    """The offline half of cut: load, check the exclude list, check the source
    sha256, run endcheck. Returns {manifest, clips (to build), blocked {clip:
    [reasons]}, forced, exclude (the checked list's report, or None), exclude_note}.
    `exclude` (absolute path) is the operator's exclude list: Refused when a
    span of a clip asked for plays from a source it names, endcheck or not.
    Raises Refused too when the source does not match or no clip may be built;
    CutlistError passes through."""
    from . import cut as rpcut, cutlist
    m = cutlist.load_manifest(manifest_path)
    clips = rpcut.plan_clips(m, only)
    cuts = m.get("cutaways") or []
    ex = check_exclude(
        exclude,
        lambda takes: [f"{c['name']} span {i + 1} {os.path.basename(src)} ({take})"
                       for c in clips
                       for i, src, take in cutlist.exclude_matches({**m, "clips": [c]}, takes)]
        + [f"cutaway {k} {os.path.basename(c['path'])} ({take})" for k, c in enumerate(cuts, 1)
           for take in cutlist.named_by(c["path"], takes)],
        "the manifest")
    gone = [f"cutaway {k} {c['path']}" for k, c in enumerate(cuts, 1) if not os.path.isfile(c["path"])]
    if gone:
        raise Refused(f"cutaway file(s) not found: {'; '.join(gone)}")
    for one in _clip_sources(m, clips):
        src = one["path"]
        if not os.path.isfile(src) or cutlist.sha256_file(src) != one["sha256"]:
            raise Refused(f"{src} is missing or no longer matches the manifest's sha256; the "
                          "words were read from a different file.")
    fails = rpcut.gate_clips(m, clips, audio=audio)
    blocked = {k: v for k, v in fails.items() if v}
    if blocked and not force:
        clips = [c for c in clips if c["name"] not in blocked]
    if not clips:
        raise Refused("no clip passed endcheck; nothing to build.")
    return {"manifest": m, "clips": clips, "blocked": blocked, "forced": bool(force and blocked),
            "exclude": ex, "exclude_note": cutlist.exclude_note(ex)}


# Manifest fields cut is given and never reads; its result names each one present.
CUT_IGNORED_TOP = ("music", "music_gain_db", "camera_sound_lufs", "camera_sound_fade_s",
                   "effects", "squeeze", "overlays", "sfx")
CUT_IGNORED_SPAN = ("audio_lead", "audio_tail", "transition", "scale", "layer", "cutout")


def cut_aspects(make_9x16=True, aspects=None):
    """The versions to build beside the 16:9: `aspects` when given, else
    9x16 unless make_9x16 is false. Raises Refused on an unknown aspect or
    on make_9x16 false with 9x16 asked for."""
    from . import cut as rpcut
    if aspects is None:
        return ("9x16",) if make_9x16 else ()
    aspects = tuple(dict.fromkeys(aspects))
    unknown = [a for a in aspects if a not in rpcut.ASPECT_SIZES]
    if unknown:
        raise Refused(f"unknown aspect(s) {', '.join(unknown)}; cut builds "
                      f"{', '.join(rpcut.ASPECT_SIZES)}")
    if not make_9x16 and "9x16" in aspects:
        raise Refused("make_9x16 is false but aspects asks for 9x16; say one or the other")
    return aspects


def cut(resolve, project_name, manifest_path, prefix="SW", only=None, force=False, audio=True,
        make_9x16=True, dry_run=False, project_id=None, check_cancel=None, expect_sha=None,
        gate=None, aspects=None, exclude=None):
    """Build [auto] timelines from a manifest in the open project named
    project_name: each clip's 16:9, then its versions in `aspects` (9x16
    and/or 1x1; default 9x16, none with make_9x16 false). Returns {project,
    gate, source_item, aspects, would_create, unreframed, refused,
    reframes, skipped_existing, results, left_behind, ui_restore_problems,
    plan_sha, exit_status, settings_drift_rows, exclude, exclude_note, not_built, cutaways,
    policy_warnings (squeeze.open_lines of the sources and cutaway files)}. A manifest's
    cutaways go on V2 (picture only) from media-pool clips of their files, Refused when one is
    not there; a version is made only from a 16:9 that holds them. not_built
    names each manifest field cut ignores (audio_lead, music, transition ...), one line each. `exclude` (absolute
    path) is the operator's exclude list, checked by cut_gate (a gate passed in
    carries its own): the result's `exclude` is its path, takes and hash, or None with
    `exclude_note` saying nothing was checked. A version with no reframe for a span is not
    built and is named in `unreframed`, and one whose input scaling the
    transform is not known for in `refused` (dry run and real run); a
    version whose picture does not fill the frame is built and named in
    each result's `bars`. A timeline a failed build left behind is named
    in `left_behind`. Each timeline is decided on its own: one that exists
    is skipped, and a missing version beside an existing 16:9 is built
    from it when its V1 items still match the manifest (refused when they
    do not). exit_status: 0 all built and read back, 2 built but some
    version leaves bars or is unreframed, 1 any failure or refused version. A
    dry run stops before anything is created. The settings guard is off by
    default (RPRESOLVE_SETTINGS_GUARD=on enables it): then each result's
    settings_drift is None and settings_drift_rows is []. When it is enabled,
    each result carries settings_drift (settingsguard's report on the
    timeline's settings around the custom-settings writes), and
    settings_drift_rows lists the timelines that drifted or could not be
    checked; it never changes exit_status."""
    from . import cut as rpcut, cutlist
    from . import settingsguard as rpguard
    aspects = cut_aspects(make_9x16, aspects)
    gate = gate or cut_gate(manifest_path, only, audio, force, exclude)
    m, clips = gate["manifest"], gate["clips"]
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    found, found_sources = {}, _clip_sources(m, clips)
    for one in found_sources:
        found[one["id"]] = rpcut.find_source_item(root, one["sha256"],
                                                  os.path.getsize(one["path"]))
        if found[one["id"]] is None:
            raise Refused(f"no media-pool clip in this project matches the manifest source "
                          f"{one['id']}'s sha256. Import the source first.")
    cuts = rpcut.cutaway_rows(m)
    have = {c["path"]: rpcut.find_path_item(root, c["path"]) for c in cuts}
    lost = [f"cutaway {c['index']} {c['path']}" for c in cuts if have[c["path"]] is None]
    if lost:
        raise Refused(f"no media-pool clip in this project is the file of {'; '.join(lost)}. "
                      "Import it first.")
    one = next(s for s in cutlist.sources(m) if s["id"] in found)
    item = found[one["id"]]
    # Spans name their source (or none, with one source): the clip each plays from.
    items_of = {c["name"]: {s.get("source"): found[cutlist.source_for(m, s)["id"]]
                            for s in c["spans"]} for c in clips}

    def clip_item(c):
        """The media-pool clip a one-source clip plays from, else the dict of them."""
        d = items_of[c["name"]]
        uniq = list({id(v): v for v in d.values()}.values())
        return uniq[0] if len(uniq) == 1 else d
    src = rpcut.parse_resolution(item.GetClipProperty("Resolution"))
    srcs_of = {c["name"]: (src if clip_item(c) is item else
                           rpcut.parse_resolution(clip_item(c).GetClipProperty("Resolution"))
                           if not isinstance(clip_item(c), dict) else None) for c in clips}
    existing = rpcut.timeline_names(project)
    scaling, scaling_note = rpcut.input_scaling(project)
    todo, skipped, would, unreframed, refused, reframes = [], [], [], [], [], []
    for c in clips:
        wide = f"{prefix}_{c['name']}{rpcut.AUTO}"
        names = {a: f"{prefix}_{c['name']}_{a}{rpcut.AUTO}" for a in aspects}
        e = {"clip": c, "wide": wide, "build_wide": wide not in existing,
             "aspects": [a for a in aspects if names[a] not in existing], "base": None,
             "mismatch": ""}
        skipped += ([] if e["build_wide"] else [wide]) + [names[a] for a in aspects
                                                          if names[a] in existing]
        if e["build_wide"]:
            would.append(wide)
        elif e["aspects"]:
            # Built from the 16:9 that exists: only when it is still the manifest's cut.
            rows, _, problems = rpcut.read_back_wide(existing[wide], c, m["fps"], clip_item(c))
            e["base"] = {"id": existing[wide].GetUniqueId(),
                         "items": [[r["start"], r["duration"], r["source_start"]] for r in rows]}
            own, _ = rpcut.item_scaling(existing[wide].GetItemListInTrack("video", 1) or [])
            uncut = rpcut.cutaway_items(existing[wide], have, cuts, m["fps"])[1] if cuts else []
            if problems:
                e["mismatch"] = (f"'{wide}' exists and its V1 items differ from the manifest's "
                                 f"spans ({'; '.join(problems)}); build under a new prefix")
            elif uncut:
                e["mismatch"] = (f"'{wide}' exists and its V2 does not match the manifest's "
                                 f"cutaways ({'; '.join(uncut)}); build under a new prefix")
            elif own:
                e["mismatch"] = (f"'{wide}' exists and {'; '.join(own)}; the transform is "
                                 "computed for 0 (use project settings), so set it back in the "
                                 "Inspector or build under a new prefix")
        if srcs_of[c["name"]] is None and e["aspects"]:
            # A reframe is planned from one source's picture; a clip over several is 16:9 only.
            unreframed += [f"{names[a]}: the clip plays from several sources, and a reframe is "
                           f"planned for one; the {a} version was not built (pass make_9x16 "
                           "false for a 16:9 only)" for a in e["aspects"]]
            e["aspects"] = []
        if not e["build_wide"] and not e["aspects"]:
            continue
        todo.append(e)
        for a in e["aspects"]:
            name = names[a]
            if e["mismatch"]:
                refused.append(f"{name}: {e['mismatch']}")
                continue
            if rpcut.scaling_problem(scaling):
                refused.append(f"{name}: {rpcut.scaling_problem(scaling)}")
                continue
            try:
                plans = rpcut.item_plans(c, a, srcs_of[c["name"]], scaling)
            except rpcut.Unreframed as err:
                unreframed.append(f"{name}: {err}")
                continue
            would.append(name)
            reframes += [{"timeline": name, "span": p["span"], "source": p["source"],
                          "props": {k: round(v, 4) for k, v in p["props"].items()},
                          "bars": p["bars"]} for p in plans]
    # The transforms shown depend on the source's resolution and the input
    # scaling, so both are part of what the dry run showed.
    sha = plan_sha("cut", pin.unique_id, prefix, [s["sha256"] for s in found_sources], list(aspects),
                   list(src), [srcs_of[c["name"]] for c in clips],
                   scaling, gate["exclude"],
                   [{"name": e["clip"]["name"], "spans": e["clip"]["spans"],
                              "reframe": e["clip"].get("reframe"), "build_wide": e["build_wide"],
                              "aspects": e["aspects"], "base": e["base"]} for e in todo], cuts)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "gate": {"blocked": gate["blocked"], "forced": gate["forced"]},
           "exclude": gate["exclude"], "exclude_note": gate["exclude_note"],
           "source_items": [{"id": k, "name": v.GetName()} for k, v in found.items()],
           "source_item": {"name": item.GetName(), "file_path": item.GetClipProperty("File Path"),
                           "resolution": list(src)},
           "aspects": list(aspects), "input_scaling": scaling, "would_create": would,
           "unreframed": unreframed, "refused": refused, "reframes": reframes,
           "cutaways": cuts,
           "not_built": (cutlist.unbuilt_lines(m, "cut", CUT_IGNORED_TOP, CUT_IGNORED_SPAN, clips)
                         + cutlist.silent_sound_line(m, "cut")
                         + (["method.end: not built by cut"]
                            if (m.get("method") or {}).get("end") else [])),
           "skipped_existing": skipped, "results": [], "left_behind": [],
           "ui_restore_problems": [], "plan_sha": sha, "dry_run": dry_run, "exit_status": 0,
           "settings_drift_rows": [],
           "policy_warnings": rpsqueeze.open_lines([s["path"] for s in found_sources]
                                                   + [c["path"] for c in cuts])}
    if scaling_note:
        out["input_scaling_note"] = scaling_note
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (manifest, project, existing "
                      "timelines, the source's resolution or the input scaling differ); run "
                      "the dry run again and review it")
    check = _check(pin, pm, check_cancel)
    failed = review = False
    snap = api.UISnapshot(resolve, project)
    with snap:
        for e in todo:
            clip = e["clip"]
            wide_drift = None  # the 16:9's report, when this run built it
            if e["build_wide"]:
                r = rpcut.build_clip(project, media_pool, clip_item(clip), clip, m["fps"], prefix,
                                     check=check, cutaways=cuts, have=have)
                r["kind"] = "16x9"
                wide_drift = r.get("settings_drift")
                out["results"].append(r)
                failed |= not r["ok"]
                if not r["ok"]:
                    continue
            for a in e["aspects"]:
                if e["mismatch"]:
                    out["results"].append({
                        "name": f"{prefix}_{clip['name']}_{a}{rpcut.AUTO}", "kind": a,
                        "ok": False, "refused": True, "unreframed": False,
                        "left_behind": None, "props": None, "items": [], "bars": [],
                        "warnings": [], "settings_drift": None,
                        "reason": f"REFUSED: {e['mismatch']}; the {a} version "
                        "was not built"})
                    failed = True
                    continue
                wide = rpcut.timeline_names(project).get(e["wide"])
                t = rpcut.build_aspect(project, wide, clip, srcs_of[clip["name"]], prefix, a, check=check,
                                       scaling=scaling, cutaways=cuts, have=have)
                if t.get("refused") and wide_drift:
                    # The 'plan was made for X' refusal can be the custom-settings write's doing;
                    # explain() answers only for a refusal that names the input scaling.
                    t["reason"] += rpguard.explain(wide_drift, rpcut.INPUT_SCALING, t["reason"])
                out["results"].append(t)
                # A version with no crop is not built and is named; the 16:9 still stands.
                failed |= not t["ok"] and not t.get("unreframed")
                review |= bool(t["bars"]) or bool(t.get("unreframed"))
    out["ui_restore_problems"] = snap.problems
    out["left_behind"] = [x["left_behind"] for x in out["results"] if x.get("left_behind")]
    out["settings_drift_rows"] = rpguard.digest([(x["name"], x.get("settings_drift"))
                                           for x in out["results"]])
    out["exit_status"] = 1 if failed else (2 if review else 0)
    return out


# ---------------------------------------------------------------------------
# duplicate, grade, queue a render ([auto] timelines, the MCP write tools)
# ---------------------------------------------------------------------------

AUTO = " [auto]"
TRACK_KINDS = ("video", "audio", "subtitle")


def _item_frames(tl):
    """Per track kind and index, each item's (start, end, source start,
    source end): what a duplicate must reproduce."""
    out = {}
    for kind in TRACK_KINDS:
        for t in range(1, int(api._safe_call(tl, "GetTrackCount", kind) or 0) + 1):
            out[f"{kind}{t}"] = [(api._safe_call(it, "GetStart"), api._safe_call(it, "GetEnd"),
                                  api._safe_call(it, "GetSourceStartFrame"),
                                  api._safe_call(it, "GetSourceEndFrame"))
                                 for it in tl.GetItemListInTrack(kind, t) or []]
    return out


def duplicate_auto(resolve, project_name, timeline, new_name=None, dry_run=False,
                   project_id=None, expect_sha=None):
    """Duplicate a timeline as a new ' [auto]' timeline, compare every
    item's frames with the origin, and put the current timeline and page
    back (DuplicateTimeline makes the copy current). Returns {project,
    origin, new_name, plan_sha, dry_run, created, mismatches,
    ui_restore_problems, exit_status}."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, origin = api.find_timeline(project, timeline)
    origin_name, origin_id = origin.GetName(), origin.GetUniqueId()
    name = new_name or (origin_name if origin_name.endswith(AUTO) else origin_name + AUTO)
    if name == origin_name:
        raise Refused(f"'{origin_name}' is already an [auto] timeline; give new_name.")
    if not name.endswith(AUTO):
        raise Refused(f"new_name must end with '{AUTO}' (got '{name}').")
    count = int(project.GetTimelineCount() or 0)
    if any(project.GetTimelineByIndex(i).GetName() == name for i in range(1, count + 1)):
        raise Refused(f"a timeline named '{name}' already exists; nothing is overwritten.")
    frames = _item_frames(origin)
    sha = plan_sha("duplicate", pin.unique_id, origin_id, name, frames)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "origin": {"name": origin_name, "unique_id": origin_id,
                      "items": sum(len(v) for v in frames.values())},
           "new_name": name, "plan_sha": sha, "dry_run": dry_run, "created": None,
           "mismatches": [], "ui_restore_problems": [], "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the timeline or its items differ); "
                      "run the dry run again and review it")
    snap = api.UISnapshot(resolve, project)
    with snap:
        project = pin.check(pm)
        dup = origin.DuplicateTimeline(name)
        if not dup:
            raise api.WriteNotApplied(f"DuplicateTimeline('{name}') failed")
        _, dup = api.find_timeline(project, name)
        got = _item_frames(dup)
    out["created"] = {"name": name, "unique_id": dup.GetUniqueId()}
    out["mismatches"] = [f"{k}: origin {frames.get(k)} copy {got.get(k)}"
                         for k in sorted(set(frames) | set(got)) if frames.get(k) != got.get(k)]
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if out["mismatches"] else 0
    return out


def set_current_timeline(resolve, project_name, timeline=None, restore_to=None, dry_run=False,
                         project_id=None, expect_sha=None):
    """Make a timeline the project's current one and read it back, so the frame-reading tools
    (which render only the current timeline) can see it. A `timeline` not ending ' [auto]' is
    made current with a warning (nothing in it changes, so no snapshot); `restore_to` names any timeline, [auto] or not, by name or unique id, to put the operator's
    own back (the `previous` or `previous_unique_id` an earlier call returned; use the id when
    two timelines share a name). With no current timeline, previous is None. Nothing else changes: no page switch, no playhead move. Returns {project,
    current, target, restoring, plan_sha, dry_run, previous, exit_status}."""
    if bool(timeline) == bool(restore_to):
        raise Refused("give exactly one of timeline (an [auto] timeline) or restore_to (the "
                      "previous timeline a call returned).")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, restore_to or timeline)
    name, uid = tl.GetName(), tl.GetUniqueId()
    policy = [] if restore_to or name.endswith(AUTO) else [
        f"'{name}' is not an [auto] timeline; it is made current as it stands (nothing in it "
        "changes). Put the operator's own back with restore_to"]
    cur = project.GetCurrentTimeline()
    cur_name, cur_id = (cur.GetName(), cur.GetUniqueId()) if cur else (None, None)
    sha = plan_sha("set_current_timeline", pin.unique_id, cur_id, uid)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "current": {"name": cur_name, "unique_id": cur_id},
           "target": {"name": name, "unique_id": uid}, "restoring": bool(restore_to),
           "plan_sha": sha, "dry_run": dry_run, "previous": None, "previous_unique_id": None,
           "exit_status": 0, "policy_warnings": policy}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the current timeline or the target "
                      "differ); run the dry run again and review it")
    project = pin.check(pm)
    ok = project.SetCurrentTimeline(tl)
    now = project.GetCurrentTimeline()
    got = (now.GetName(), now.GetUniqueId()) if now else (None, None)
    if not ok or got[1] != uid:
        raise api.WriteNotApplied(f"SetCurrentTimeline('{name}'): Resolve reports the current "
                                  f"timeline as '{got[0]}'. Check for a modal dialog in Resolve.")
    out.update(previous=cur_name, previous_unique_id=cur_id,
               current={"name": got[0], "unique_id": got[1]})
    return out


def set_color_management(resolve, project_name, preset=None, dry_run=False, project_id=None,
                         expect_sha=None, check_cancel=None):
    """Set a colour-management preset (rpresolve.colormgmt) on the open
    project, so `ingest` will take it. A project that is not fresh (it has
    timelines or clips, whose look the change moves) gets a warning. A real
    run that changes anything first exports the project as a .drp
    (snapshot.project, which saves it first). Writes each key of the
    preset in order, reads each back, then reads them all again to catch a
    key Resolve reset when another changed. Never creates or loads a
    project. Returns {project, preset, plan, would_change, applied, failed,
    drift, plan_sha, dry_run, ui_restore_problems, exit_status}: exit_status
    0 done or nothing to do, 1 a write failed or drifted."""
    from . import colormgmt as cm
    preset = preset or cm.DEFAULT_PRESET
    keys = cm.PRESETS.get(preset)
    if keys is None:
        raise Refused(f"unknown preset '{preset}'; the presets are {', '.join(sorted(cm.PRESETS))}.")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, root = api.media_pool_root(project)
    rows = cm.plan_rows(project, keys)
    todo = [r for r in rows if r["action"] == "set"]
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "preset": preset, "plan": rows,
           "would_change": [r["key"] for r in todo], "applied": [], "failed": None, "drift": [],
           "dry_run": dry_run, "ui_restore_problems": [], "exit_status": 0}
    reasons = cm.not_fresh(project, root) if todo else []
    out["policy_warnings"] = [
        f"'{pin.name}' is not a fresh project: it has " + " and ".join(reasons) +
        ". Changing colour science under existing timelines and clips changes how they look"
    ] if reasons else []
    out["plan_sha"] = plan_sha("color_management", pin.unique_id, preset, rows)
    if dry_run or not todo:
        return out
    if expect_sha and expect_sha != out["plan_sha"]:
        raise Refused("the plan changed since the dry run (the project's settings, timelines or "
                      "media pool differ); run the dry run again and review it")
    snapshot.project(pm, project)
    check = _check(pin, pm, check_cancel)
    for r in todo:
        check()
        try:
            got = api.set_setting_checked(project, r["key"], r["wanted"])
        except api.WriteNotApplied as e:
            out["failed"] = {"key": r["key"], "problem": str(e)}
            break
        out["applied"].append({"key": r["key"], "was": r["now"], "now": got})
    if not out["failed"]:
        out["drift"] = cm.final_drift(project, keys)
    out["exit_status"] = 1 if out["failed"] or out["drift"] else 0
    return out


def timeline_from_clips(resolve, project_name, name, bin=None, clips=None, order="name",
                        dry_run=False, project_id=None, expect_sha=None, check_cancel=None,
                        fps=None, width=None, height=None, probe=rpfilmed.read):
    """Build a new ' [auto]' timeline from media-pool clips in order
    (rpresolve.clipline): the clips directly in a bin, or the clips named in
    `clips` (unique ids, absolute file paths or names). Picture only, on V1,
    following the project's frame rate and size, unless fps='filmed' (the rate
    the clips were filmed at, each cut to the frames its file holds) or width
    and height say otherwise. Every item is read back.
    The current timeline, playhead and page are put back. Returns {project,
    timeline, rate, order, plan, skipped, total_frames, conformed, plan_sha,
    dry_run, created, items, problems, left_behind, lands_in_bin,
    ui_restore_problems, exit_status, policy_warnings (squeeze.open_lines of the clips'
    files)}. The new timeline goes into the media-pool
    folder that is open in Resolve (CreateEmptyTimeline adds it there);
    lands_in_bin names it."""
    from . import clipline as cl
    from . import deliver
    if not name.endswith(AUTO):
        raise Refused(f"the timeline name must end with '{AUTO}' (got '{name}').")
    if bool(bin) == bool(clips):
        raise Refused("give exactly one of bin (the clips directly in a bin) and clips (the "
                      "clips to place, by unique id, absolute path or name).")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    count = int(project.GetTimelineCount() or 0)
    if any(project.GetTimelineByIndex(i).GetName() == name for i in range(1, count + 1)):
        raise Refused(f"a timeline named '{name}' already exists; nothing is overwritten.")
    rate = str(project.GetSetting("timelineFrameRate") or "")
    tl_fps = deliver.exact_fps(rate)
    if not tl_fps:
        raise Refused(f"the project's timelineFrameRate reads '{rate}'; cannot plan lengths.")
    if bool(width) != bool(height):
        raise Refused("give both width and height, or neither.")
    settings = {}
    try:
        planned = cl.plan(root, tl_fps, bin_path=bin, refs=clips, order=order)
        if fps == "filmed":
            rate, real = rpfilmed.timeline_rate(planned["rows"], probe)
            planned = cl.plan(root, deliver.exact_fps(rate), bin_path=bin, refs=clips, order=order)
            rpfilmed.trim(planned["rows"], real)
            settings["timelineFrameRate"] = rate
    except (cl.PlanError, ValueError) as e:
        raise Refused(str(e))
    if width:
        settings.update(timelineResolutionWidth=str(width), timelineResolutionHeight=str(height))
    if settings:
        settings = {"useCustomSettings": "1", **settings}
    rows = planned["rows"]
    sha = plan_sha("clip_timeline", pin.unique_id, name, rate, order, rows, settings)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "timeline": name, "rate": rate,
           "order": order, "plan": rows, "skipped": planned["skipped"],
           "total_frames": sum(r["length"] for r in rows),
           "conformed": [r["name"] for r in rows if r["conformed"]], "plan_sha": sha,
           "dry_run": dry_run, "created": None, "items": [], "problems": [], "left_behind": None,
           "lands_in_bin": api._safe_call(media_pool.GetCurrentFolder(), "GetName"),
           "ui_restore_problems": [], "exit_status": 0,
           "policy_warnings": rpsqueeze.open_lines(r["path"] for r in rows if r.get("path"))}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the clips, their order or the project's "
                      "frame rate differ); run the dry run again and review it")
    snap = api.UISnapshot(resolve, project)
    with snap:
        project = pin.check(pm)
        built = cl.build(project, media_pool, name, rows, planned["clips"],
                         _check(pin, pm, check_cancel), settings)
    out["created"] = {"name": built["name"], "unique_id": built["unique_id"],
                      "items": len(built["items"])}  # the rows go in out["items"], not the journal
    out["items"] = built["items"]
    out["problems"] = built["problems"]
    out["left_behind"] = built["left_behind"]
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if built["problems"] else 0
    return out


def import_timeline(resolve, project_name, name, file, dry_run=False, project_id=None,
                    expect_sha=None, check_cancel=None, exclude=None):
    """Import an FCPXML file as a new ' [auto]' timeline through
    MediaPool.ImportTimelineFromFile, its source clips imported into the
    media-pool bin open in Resolve, and read the timeline back against what
    the file says (rpresolve.fcpxmlread): every video clip's record position
    and length on some video track and its ZoomX where the file set a static
    scale, every transition's position and length (as the transition items
    Resolve placed; the kind placed is reported), the item counts per track.
    Keyframed transforms and retimes are not read back. The current timeline,
    playhead and page are put back. `exclude` (absolute path) is the operator's
    exclude list: Refused when an event plays from a file it names (dry run and
    real run); `exclude` in the result is its path, takes and hash, or None with
    `exclude_note` saying nothing was checked; `unchecked` lists the events with no
    file path (a compound clip, a relative src) that the list could not be matched
    against, {name, record, why}. Returns {project, timeline, file,
    file_sha256, rate, events, transitions, media_missing, warnings, exclude, exclude_note, unchecked,
    plan_sha, dry_run, created, clips_added (what the import put in the open
    bin), items, tracks, problems, left_behind, lands_in_bin,
    ui_restore_problems, exit_status}."""
    from . import fcpxmlread
    if not name.endswith(AUTO):
        raise Refused(f"the timeline name must end with '{AUTO}' (got '{name}').")
    if not os.path.isabs(file) or not os.path.isfile(file):
        raise Refused(f"file must be an existing absolute path (got '{file}').")
    if not file.lower().endswith(".fcpxml"):
        raise Refused("only .fcpxml is read in this version (what rpresolve.interchange and "
                      "reel write).")
    try:
        read = fcpxmlread.read(file)
    except fcpxmlread.FcpxmlError as e:
        raise Refused(str(e))
    from . import cutlist
    ex = check_exclude(
        exclude,
        lambda takes: [f"{e['name']} at frame {e['record']} {os.path.basename(e['path'])} ({take})"
                       for e in read["events"] if e["path"] for take in cutlist.named_by(e["path"], takes)],
        "the file")
    # an event with no file path cannot be matched against the list; say so, never pass it
    unchecked = [{"name": e["name"], "record": e["record"], "why": e["no_path"]}
                 for e in read["events"] if ex and not e["path"]]
    if unchecked:
        read["warnings"].append(f"{len(unchecked)} event(s) could not be matched to a file and "
                                "were not checked against the exclude list")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    count = int(project.GetTimelineCount() or 0)
    if any(project.GetTimelineByIndex(i).GetName() == name for i in range(1, count + 1)):
        raise Refused(f"a timeline named '{name}' already exists; nothing is overwritten.")
    with open(file, "rb") as f:
        file_sha = hashlib.sha256(f.read()).hexdigest()
    rate = f"{read['rate'].numerator}/{read['rate'].denominator}"
    missing = sorted(p for p, ok in read["media"].items() if not ok)
    sha = plan_sha("import_timeline", pin.unique_id, name, file_sha, ex)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "timeline": name, "file": file,
           "file_sha256": file_sha, "rate": rate, "events": read["events"],
           "transitions": read["transitions"], "media_missing": missing,
           "exclude": ex, "exclude_note": cutlist.exclude_note(ex), "unchecked": unchecked,
           "warnings": list(read["warnings"]), "plan_sha": sha, "dry_run": dry_run,
           "created": None, "clips_added": [], "items": [], "tracks": {}, "problems": [],
           "left_behind": None,
           "lands_in_bin": api._safe_call(media_pool.GetCurrentFolder(), "GetName"),
           "ui_restore_problems": [], "exit_status": 0}
    if missing:
        out["warnings"].append(f"{len(missing)} media file(s) named in the file are not on this "
                               "machine; Resolve will import them offline")
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the file or the project differ); run "
                      "the dry run again and review it")
    snap = api.UISnapshot(resolve, project)
    with snap:
        project = pin.check(pm)
        if check_cancel:
            check_cancel()
        folder = media_pool.GetCurrentFolder()
        before = {_uid(c) for c in api._safe_call(folder, "GetClipList") or []}
        # setProjectSettings (21.2.1, default True) would let the file reset the project's settings.
        tl = media_pool.ImportTimelineFromFile(file, {"timelineName": name,
                                                      "importSourceClips": True,
                                                      "setProjectSettings": False})
        # the clips the import added to the open bin, named even when the timeline is wrong
        out["clips_added"] = [api._safe_call(c, "GetName")
                              for c in api._safe_call(folder, "GetClipList") or []
                              if _uid(c) not in before]
        if not tl or api._safe_call(tl, "GetName") != name:
            raise api.WriteNotApplied(f"ImportTimelineFromFile('{os.path.basename(file)}') "
                                      f"returned {tl and api._safe_call(tl, 'GetName')!r}; "
                                      f"{len(out['clips_added'])} clip(s) were added to the bin "
                                      f"'{out['lands_in_bin']}': {out['clips_added'][:5]}")
        out["created"] = {"name": name, "unique_id": _uid(tl)}
        try:
            (out["items"], out["transitions"], out["tracks"],
             out["problems"]) = _import_read_back(tl, read)
        except api.ResolveAPIError as e:
            out["problems"].append(f"{type(e).__name__}: {e}")
    out["ui_restore_problems"] = snap.problems
    if out["problems"]:
        out["left_behind"] = name
    out["exit_status"] = 1 if out["problems"] else 0
    return out


def _import_read_back(tl, read):
    """Every video event of the file against the timeline's video tracks: one
    item at its record position with its length, on any track (Resolve
    decides the track a lane lands on), its ZoomX when the file gave it a
    static scale; and every transition of the file against the transition
    items Resolve placed (an item with no media-pool clip; spike S0,
    2026-11-07: a Cross Dissolve reads back as one, a Dip to Color
    Dissolve comes in as a Cross Dissolve, so the kind placed is reported
    and only position and length are checked). Returns (items,
    transitions, tracks, problems); an item is {n, name, lane, record,
    frames, track, zoom, ok}; a transition is the file's entry plus
    {placed_as, track, ok}; tracks counts the items per track as read."""
    start0 = int(tl.GetStartFrame())
    have, tracks = [], {}
    for kind in ("video", "audio"):
        for t in range(1, int(api._safe_call(tl, "GetTrackCount", kind) or 0) + 1):
            its = tl.GetItemListInTrack(kind, t) or []
            tracks[f"{kind[0].upper()}{t}"] = len(its)
            for it in its:
                clip = api._safe_call(it, "GetMediaPoolItem")
                # no media-pool clip: a transition (an audio crossfade is not a placed clip)
                have.append({"kind": (kind if clip is not None else
                                      "transition" if kind == "video" else "audio_transition"),
                             "track": t,
                             "record": int(it.GetStart()) - start0,
                             "frames": int(it.GetEnd()) - int(it.GetStart()), "used": False,
                             "name": api._safe_call(it, "GetName"), "item": it})

    def take(kind, record, frames):
        h = next((h for h in have if h["kind"] == kind and not h["used"]
                  and h["record"] == record and h["frames"] == frames), None)
        if h:
            h["used"] = True
        return h

    def nearest(kind, record):
        near = [h for h in have if h["kind"] == kind and not h["used"]
                and abs(h["record"] - record) <= 2]
        return (f" (nearest: {near[0]['name']} at {near[0]['record']} for "
                f"{near[0]['frames']})" if near else "")

    items, problems = [], []
    for n, ev in enumerate(e for e in read["events"] if e["kind"] == "video"):
        match = take("video", ev["record"], ev["frames"])
        zoom = None
        bad = []
        if not match:
            bad.append(f"no item at record {ev['record']} for {ev['frames']} frames" +
                       nearest("video", ev["record"]))
        elif "scale" in ev:
            zoom = api._safe_call(match["item"], "GetProperty", "ZoomX")
            try:
                if abs(float(zoom) - ev["scale"]) > 0.001:
                    bad.append(f"ZoomX reads {zoom}, the file says {ev['scale']}")
            except (TypeError, ValueError):
                bad.append(f"ZoomX reads {zoom!r}, the file says {ev['scale']}")
        if bad:
            problems.append(f"#{n + 1} {ev['name']}: " + "; ".join(bad))
        items.append({"n": n + 1, "name": ev["name"], "lane": ev["lane"], "record": ev["record"],
                      "frames": ev["frames"], "track": match and match["track"], "zoom": zoom,
                      "ok": not bad})
    transitions = []
    for n, tr in enumerate(read["transitions"]):
        match = take("transition", tr["record"], tr["frames"])
        if not match:
            problems.append(f"transition #{n + 1} {tr['name']}: none at record {tr['record']} "
                            f"for {tr['frames']} frames" + nearest("transition", tr["record"]))
        transitions.append({**tr, "placed_as": match and match["name"],
                            "track": match and match["track"], "ok": bool(match)})
    for kind, what in (("video", "video item(s)"), ("transition", "transition(s)")):
        extra = [h for h in have if h["kind"] == kind and not h["used"]]
        if extra:
            problems.append(f"{len(extra)} {what} the file does not name: " +
                            ", ".join(f"{h['name']} at {h['record']}" for h in extra[:3]))
    want_audio = sum(1 for e in read["events"] if e["kind"] == "audio")
    got_audio = sum(1 for h in have if h["kind"] == "audio")
    if want_audio and not got_audio:
        problems.append(f"the file names {want_audio} audio clip(s); no audio item was placed")
    return items, transitions, tracks, problems


def _fingerprints(items):
    return [grade.graph_fingerprint(g) if g else None
            for g in (api._safe_call(it, "GetNodeGraph") for it in items)]


def _media_id(item):
    return api._safe_call(api._safe_call(item, "GetMediaPoolItem"), "GetUniqueId")


def _shared_items(project, target_tl_id, media_ids):
    """Every video item, on any timeline but the target, that uses one of
    the target's media: where a grade could leak."""
    found = []
    count = int(project.GetTimelineCount() or 0)
    for i in range(1, count + 1):
        tl = project.GetTimelineByIndex(i)
        if not tl or tl.GetUniqueId() == target_tl_id:
            continue
        for t in range(1, int(tl.GetTrackCount("video") or 0) + 1):
            for n, it in enumerate(tl.GetItemListInTrack("video", t) or [], 1):
                if _media_id(it) in media_ids:
                    found.append((f"{tl.GetName()} V{t} #{n}", it))
    return found


def resolve_lut(path):
    """An existing .cube: absolute, or relative to one of Resolve's LUT
    folders. Returns the absolute path; raises Refused."""
    p = os.path.expanduser(path)
    candidates = [p] if os.path.isabs(p) else [os.path.join(r, p) for r in api.DEFAULT_LUT_ROOTS]
    for c in candidates:
        if os.path.isfile(c):
            return c
    raise Refused(f"LUT '{path}' not found" + ("" if os.path.isabs(p) else
                  " under Resolve's LUT folders (" + ", ".join(api.DEFAULT_LUT_ROOTS) + ")"))


def apply_grade(resolve, project_name, timeline, lut=None, drx=None, track=1, items=None,
                overwrite=False, dry_run=False, project_id=None, check_cancel=None,
                expect_sha=None):
    """Apply a LUT (lut={path, node}) or a .drx still (drx={path, mode,
    manifest}) to items on one video track of an ' [auto]' timeline, read
    each back, and check that no item on any other timeline sharing the
    same media changed. Refuses a remote grade version always, and a graph
    that is not default unless overwrite. Returns {project, timeline, grade,
    targets, results, leaks, plan_sha, dry_run, ui_restore_problems,
    exit_status}."""
    if bool(lut) == bool(drx):
        raise Refused("give exactly one of lut or drx.")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the grade")
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    all_items = tl.GetItemListInTrack("video", track) or []
    wanted = _wanted_items(items, len(all_items))
    bad = [n for n in wanted if not 1 <= n <= len(all_items)]
    if bad:
        raise Refused(f"no item(s) {bad} on V{track} ({len(all_items)} item(s)).")
    if lut:
        lut_path = resolve_lut(lut["path"])
        spec = {"kind": "lut", "path": lut_path, "node": int(lut.get("node") or 1)}
    else:
        drx_path = os.path.expanduser(drx["path"])
        if not os.path.isfile(drx_path):
            raise Refused(f".drx '{drx_path}' not found.")
        man_path = os.path.expanduser(drx.get("manifest") or os.path.splitext(drx_path)[0] + ".json")
        if not os.path.isfile(man_path):
            raise Refused(f"no label manifest at {man_path}: a .drx is applied only with its "
                          "expected {num_nodes, labels} beside it, so the result can be read back.")
        with open(man_path, encoding="utf-8") as f:
            manifest = json.load(f)
        spec = {"kind": "drx", "path": drx_path, "mode": int(drx.get("mode") or 0),
                "manifest": manifest}
    targets, refusals = [], []
    for n in wanted:
        it = all_items[n - 1]
        g = grade.read_grade(it)
        fp = g["fingerprint"] if g else None
        why = []
        if g is None:
            why.append("no node graph")
        else:
            if (g.get("version") or {}).get("type") == "remote":
                why.append("its current grade version is remote (shared across timelines)")
            if not grade.is_default_graph(fp):
                why.append(f"its graph is not default ({g['num_nodes']} node(s))")
        if spec["kind"] == "lut" and g and spec["node"] > g["num_nodes"]:
            why.append(f"it has {g['num_nodes']} node(s); the API cannot add node {spec['node']}")
        entry = {"index": n, "name": it.GetName(), "media_id": _media_id(it),
                 "fingerprint": fp}
        # A remote version is shared by every timeline using the clip, so
        # grading it would change timelines these tools did not make: never,
        # whatever overwrite says.
        remote = bool(g) and (g.get("version") or {}).get("type") == "remote"
        hard = (g is None or remote or
                (spec["kind"] == "lut" and g and spec["node"] > g["num_nodes"]))
        if why and (hard or not overwrite):
            refusals.append({**entry, "reasons": why})
        else:
            entry["overwrites"] = why
            targets.append(entry)
    shown = {k: v for k, v in spec.items() if k != "manifest"}
    # The files' bytes, not only their paths: a LUT or .drx edited after the dry run is a new plan.
    from .cutlist import sha256_file  # LUTs and .drx stills are small
    try:
        digest = sha256_file(spec["path"])
    except OSError as e:
        raise Refused(f"cannot read {spec['path']}: {e.strerror or e}")
    contents = [digest] + (
        [spec["manifest"]] if spec["kind"] == "drx" else [])
    sha = plan_sha("grade", pin.unique_id, tl_id, track, shown, contents,
                   [(t["index"], t["name"], t["fingerprint"]) for t in targets], overwrite)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track,
                        "other_tracks": api.other_video_tracks(tl, track)},
           "grade": shown, "targets": [{k: v for k, v in t.items() if k != "fingerprint"}
                                       for t in targets],
           "refused": refusals, "results": [], "leaks": [], "plan_sha": sha,
           "dry_run": dry_run, "ui_restore_problems": [], "exit_status": 0,
           "policy_warnings": policy}
    if not targets:
        raise Refused("no item may be graded: " + "; ".join(
            f"#{r['index']} {r['name']}: {', '.join(r['reasons'])}" for r in refusals))
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (items or their grades differ); "
                      "run the dry run again and review it")
    if policy:
        snapshot.timeline(project, tl)
    media = {t["media_id"] for t in targets if t["media_id"]}
    shared = _shared_items(project, tl_id, media)
    before = _fingerprints([it for _, it in shared])
    untouched = [it for n, it in enumerate(all_items, 1) if n not in {t["index"] for t in targets}]
    untouched_before = _fingerprints(untouched)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if spec["kind"] == "lut":
            refresh = getattr(project, "RefreshLUTList", None)
            if refresh:
                refresh()
        for t in targets:
            if check_cancel:
                check_cancel()
            pin.check(pm)
            it = all_items[t["index"] - 1]
            if spec["kind"] == "lut":
                ok, detail = grade.apply_lut_to_item(it, spec["node"], spec["path"],
                                                     api.DEFAULT_LUT_ROOTS)
            else:
                ok, detail = grade.apply_drx_to_item(it, spec["path"], spec["mode"])
                if ok:
                    miss = api.assert_graph_matches(it.GetNodeGraph(), spec["manifest"])
                    if miss:
                        ok, detail = False, "read back against the manifest: " + "; ".join(miss)
            out["results"].append({"index": t["index"], "name": t["name"], "ok": ok,
                                   "detail": detail})
    after = _fingerprints([it for _, it in shared])
    out["leaks"] = [label for (label, _), a, b in zip(shared, before, after) if a != b]
    if _fingerprints(untouched) != untouched_before:
        out["leaks"].append(f"{tl_name}: an item that was not a target changed")
    out["ui_restore_problems"] = snap.problems
    failed = any(not r["ok"] for r in out["results"]) or out["leaks"]
    out["exit_status"] = 1 if failed else 0
    return out


FRAMING_FINGERPRINT = ("ZoomX", "ZoomY", "Pan", "Tilt", "RotationAngle", "CropLeft",
                       "CropRight", "CropTop", "CropBottom", "FlipX", "FlipY")


def _transforms(items):
    return [tuple(api._safe_call(it, "GetProperty", k) for k in FRAMING_FINGERPRINT)
            for it in items]


def _item_path(item):
    clip = api._safe_call(item, "GetMediaPoolItem")
    return api._safe_call(clip, "GetClipProperty", "File Path") or ""


def _source_seconds(item):
    """(in, out) of the item's source in seconds, or None when unread."""
    clip = api._safe_call(item, "GetMediaPoolItem")
    try:
        fps = float(api._safe_call(clip, "GetClipProperty", "FPS") or 0)
        a = api._safe_call(item, "GetSourceStartFrame")
        b = api._safe_call(item, "GetSourceEndFrame")
        if fps > 0 and a is not None and b is not None:
            return float(a) / fps, float(b) / fps
    except (TypeError, ValueError):
        pass
    return None


def load_framing(plan):
    """A framing plan (reframe.plan_items) from a dict or a JSON path."""
    if isinstance(plan, dict):
        p = plan
    else:
        path = os.path.expanduser(str(plan))
        if not os.path.isfile(path):
            raise Refused(f"framing plan '{path}' not found")
        with open(path, encoding="utf-8") as f:
            p = json.load(f)
    if p.get("kind") != "framing" or not isinstance(p.get("items"), list):
        raise Refused("not a framing plan: reframe_plan with items writes one")
    return p


def _pick(entries, span):
    """The plan item for a timeline item: the only one for its file, else
    the one whose [in, out) overlaps the item's source range most; None
    when the file has several and the item's range cannot be read, or none
    of them overlaps it."""
    if len(entries) == 1:
        return entries[0]
    if span is None:
        return None
    best = max(entries, key=lambda e: min(e["out"], span[1]) - max(e["in"], span[0]))
    return best if min(best["out"], span[1]) > max(best["in"], span[0]) else None


def reframe_apply(resolve, project_name, timeline, plan, track=1, items=None, allow_bars=False,
                  dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """Set ZoomX, ZoomY, Pan and Tilt on items of one video track of an
    ' [auto]' timeline from a framing plan (reframe.plan_items), read each
    back, and check that nothing changed on any other timeline using the
    same media, nor on items of this one that were not targets. Each item
    takes the plan entry for its file (by path; by source range when the
    file has several). The props are computed here, for the timeline's own
    size and input scaling, from the entry's centre and scale.
    A timeline not ending ' [auto]' is warned and snapshotted first.
    Refused: a timeline whose size, or
    input scaling, is not the plan's; an item whose own Scaling is not 0, or Fill
    on a scaleToCrop timeline (cut.item_scaling). Per item, refused: no plan entry, an entry with no
    crop (manual, no_face), a clip whose resolution is not the one planned,
    a scale below the fill scale unless allow_bars (it would show black).
    An entry whose move is 'none' writes nothing (centre fill already keeps
    the head), nor does one the item already carries. Returns {project,
    timeline, plan, targets, unchanged, refused, results, leaks, plan_sha,
    dry_run, exit_status}."""
    from . import cut as rpcut
    from . import reframe as rf
    fp = load_framing(plan)
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the framing")
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    size = _timeline_size(project, tl)
    if list(size) != list(fp["out"]):
        raise Refused(f"'{tl_name}' is {size[0]}x{size[1]}; the plan was made for "
                      f"{fp['out'][0]}x{fp['out'][1]}")
    scaling, note = rpcut.input_scaling(project, tl)
    if scaling != fp.get("scaling"):
        raise Refused(f"{rpcut.INPUT_SCALING} reads '{scaling}' on '{tl_name}' and the plan was "
                      f"made for '{fp.get('scaling')}'; plan again for this timeline")
    all_items = tl.GetItemListInTrack("video", track) or []
    wanted = _wanted_items(items, len(all_items))
    bad = [n for n in wanted if not 1 <= n <= len(all_items)]
    if bad:
        raise Refused(f"no item(s) {bad} on V{track} ({len(all_items)} item(s)).")
    # An item on Fill renders as scaleToCrop does (assemble_timeline sets it, T12).
    own, _ = rpcut.item_scaling([all_items[n - 1] for n in wanted],
                                ok=(0, rpcut.FILL) if scaling == rf.SCALE_TO_CROP else (0,))
    if own:
        raise Refused(f"on '{tl_name}', {'; '.join(own)}; the transform is computed for 0 "
                      "(use project settings), so set it back in the Inspector first")
    by_path = {}
    for e in fp["items"]:
        by_path.setdefault(rpingest.norm_path(e["path"]), []).append(e)
    out_size = tuple(fp["out"])
    targets, unchanged, refusals = [], [], []
    # Pan and Tilt read in the current timeline's pixels (T27); a dry run switches nothing, so
    # under another timeline the held framing is unknown and every item is a target.
    here = api._safe_call(api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") == tl_id
    held = {n: {k: api._safe_call(all_items[n - 1], "GetProperty", k) if here else None
                for k in ("ZoomX", "ZoomY", "Pan", "Tilt")} for n in wanted}
    for n in wanted:
        it = all_items[n - 1]
        name, path = it.GetName(), _item_path(it)
        row = {"index": n, "name": name, "media_id": _media_id(it)}
        entries = by_path.get(rpingest.norm_path(path)) if path else None
        if not entries:
            refusals.append({**row, "reasons": ["no plan entry for its file"]})
            continue
        tall = rpsqueeze.height_refusal(path, "reframe_apply")
        if tall:  # one zoom for both axes would undo the item's Zoom X
            refusals.append({**row, "reasons": [tall]})
            continue
        pe = _pick(entries, _source_seconds(it))
        if pe is None:
            refusals.append({**row, "reasons": [
                f"the plan has {len(entries)} entries for its file and the item's source range "
                "is unread or overlaps none of them"]})
            continue
        e = pe["entry"]
        row["plan_item"] = pe["name"]
        if e.get("x") is None or e.get("scale") is None:
            refusals.append({**row, "reasons": [f"the plan has no crop for it ({e.get('status')}: "
                                                f"{e.get('reason', '')})"]})
            continue
        clip = api._safe_call(it, "GetMediaPoolItem")
        res = rpcut.parse_resolution(api._safe_call(clip, "GetClipProperty", "Resolution"))
        stored = tuple(e.get("stored") or e["src"])
        if res[1] and tuple(res) != stored:
            refusals.append({**row, "reasons": [f"the clip is {res[0]}x{res[1]} and the plan was "
                                                f"made on {stored[0]}x{stored[1]}"]})
            continue
        src, area, scale = tuple(e["src"]), tuple(e["area"]), float(e["scale"])
        widest = rf.fill_scale(out_size, area)
        if scale < widest - 1e-4 and not allow_bars:
            refusals.append({**row, "reasons": [f"scale {scale:g} is below the fill scale "
                                                f"{widest:g}: it would show black (allow_bars)"]})
            continue
        props = {k: round(v, 4) for k, v in
                 rf.resolve_props(src, out_size, scale, (e["x"], e["y"]), scaling).items()}
        if not rf.TILT_CONFIRMED:
            props.pop("Tilt")
        now = {k: held[n].get(k) for k in props}
        if float(e.get("squeeze") or 1.0) != 1.0:
            row["warning"] = (f"squeeze {e['squeeze']:g}: the transform assumes Resolve fits the "
                              "desqueezed picture (the clip's Pixel Aspect Ratio set); no live "
                              "run has checked that, so look at the frame")
        if abs(props.get("Pan", 0.0)) > 1e-3 and api._safe_call(it, "GetFusionCompNameList"):
            # T7: Pan moves a Fusion comp's output too, and nothing here moves its pivot or centre.
            row["warning"] = "; ".join(filter(None, [row.get("warning"),
                "a Fusion comp sits on it and does not follow the Pan: set a zoom pivot or title "
                "centre by hand to 0.5 + (crop_x - 0.5) x (1 - timeline width / scaled width) (T7)"]))
        row.update(move=e.get("move"), props=props, current=now,
                   headroom_px=e.get("headroom_px"), status=e.get("status"))
        same = all(isinstance(now[k], (int, float)) and abs(now[k] - v) <= 1e-3
                   for k, v in props.items())
        if e.get("move") == "none" or same:
            row["why"] = ("centre fill already keeps the head" if e.get("move") == "none" else
                          "the item already carries this framing")
            unchanged.append(row)
        else:
            targets.append(row)
    sha = plan_sha("reframe_apply", pin.unique_id, tl_id, track, list(out_size), scaling,
                   [(t["index"], t["name"], t["props"]) for t in targets], allow_bars)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track,
                        "other_tracks": api.other_video_tracks(tl, track),
                        "size": list(size), "input_scaling": scaling},
           "plan": {"aspect": fp.get("aspect"), "out": fp["out"], "scaling": fp.get("scaling")},
           "targets": [{k: v for k, v in t.items() if k != "media_id"} for t in targets],
           "unchanged": [{k: v for k, v in t.items() if k != "media_id"} for t in unchanged],
           "refused": refusals, "results": [], "leaks": [], "plan_sha": sha,
           "dry_run": dry_run, "warnings": ([note] if note else []) +
           [f"#{t['index']} {t['name']}: {t['warning']}" for t in targets + unchanged
            if t.get("warning")], "exit_status": 0, "policy_warnings": policy}
    if dry_run or not targets:
        out["exit_status"] = 2 if refusals else 0
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (items or their framing differ); "
                      "run the dry run again and review it")
    if policy:
        snapshot.timeline(project, tl)
    _write_framing(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel)
    failed = any(not r["ok"] for r in out["results"]) or out["leaks"]
    out["exit_status"] = 1 if failed else (2 if refusals else 0)
    return out


def _write_framing(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel):
    """Write each target's props on its item with the timeline current (Pan and Tilt are in
    the current timeline's pixels, T27), read each back into out["results"], and put into
    out["leaks"] every item on another timeline using the same media, and any item of this
    track that was not a target, whose transform changed."""
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    with api.timeline_current(resolve, project, tl):
        media = {t["media_id"] for t in targets if t["media_id"]}
        shared = _shared_items(project, tl_id, media)
        before = _transforms([it for _, it in shared])
        idx = {t["index"] for t in targets}
        untouched = [it for n, it in enumerate(all_items, 1) if n not in idx]
        untouched_before = _transforms(untouched)
        for t in targets:
            if check_cancel:
                check_cancel()
            pin.check(pm)
            it = all_items[t["index"] - 1]
            try:
                back = {k: api.set_property_checked(it, k, v) for k, v in t["props"].items()}
                out["results"].append({"index": t["index"], "name": t["name"], "ok": True,
                                       "read_back": back})
            except api.WriteNotApplied as e:
                out["results"].append({"index": t["index"], "name": t["name"], "ok": False,
                                       "detail": str(e)})
        after = _transforms([it for _, it in shared])
        out["leaks"] = [label for (label, _), a, b in zip(shared, before, after) if a != b]
        if _transforms(untouched) != untouched_before:
            out["leaks"].append(f"{tl_name}: an item that was not a target changed")


# transform_apply's keys and the item properties each sets; zoom sets both axes.
TRANSFORM_KEYS = (("rotation", ("RotationAngle",)), ("zoom", ("ZoomX", "ZoomY")),
                  ("pan", ("Pan",)), ("tilt", ("Tilt",)))


def transform_apply(resolve, project_name, timeline, items, track=1, dry_run=False,
                    project_id=None, check_cancel=None, expect_sha=None):
    """Set RotationAngle, Zoom (X and Y together), Pan and Tilt on named items of one
    video track of an ' [auto]' timeline from an explicit list of {index, rotation,
    zoom, pan, tilt} (index is the raw track position, from 1), read each back, and
    check that nothing changed on another timeline using the same media nor on an
    item of this track that was not a target. Pan and Tilt are the Inspector's
    Position X and Y in the timeline's own pixels, written with it current (T27);
    a negative Tilt moves the picture down. For a clip filmed sideways or upside
    down, the fix framing tools cannot make. A quarter turn (90 or 270) with a zoom
    under the frame's long side over its short side gets a warning: on a source of
    the timeline's shape that shows black at the sides. A timeline not ending
    ' [auto]' is warned and snapshotted first. Refused: a track or index that is not there, an index given twice, an
    entry with nothing to set. An entry the item already carries writes nothing.
    Returns {project, timeline, targets, unchanged, results, leaks, warnings,
    plan_sha, dry_run, exit_status}."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the transforms")
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    all_items = tl.GetItemListInTrack("video", track) or []
    if not items:
        raise Refused("items is empty: name at least one item and what to set on it")
    idx = [e["index"] for e in items]
    twice = sorted({n for n in idx if idx.count(n) > 1})
    if twice:
        raise Refused(f"item(s) {twice} given more than once; give each item one entry")
    bad = [n for n in idx if not 1 <= n <= len(all_items)]
    if bad:
        raise Refused(f"no item(s) {bad} on V{track} ({len(all_items)} item(s)).")
    size = _timeline_size(project, tl)
    long_side = max(size) / min(size) if min(size) else 1.0
    here = api._safe_call(api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") == tl_id
    targets, unchanged, warnings = [], [], []
    for e in sorted(items, key=lambda e: e["index"]):
        n = e["index"]
        it = all_items[n - 1]
        props = {name: round(float(e[key]), 4)
                 for key, names in TRANSFORM_KEYS if e.get(key) is not None for name in names}
        if not props:
            raise Refused(f"item {n}: nothing to set (give rotation, zoom, pan or tilt)")
        # Pan and Tilt read in the current timeline's pixels (T27): held framing is unknown
        # under another timeline, so every entry is then a target.
        now = {k: api._safe_call(it, "GetProperty", k) if here else None for k in props}
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it), "props": props,
               "current": now}
        rot = props.get("RotationAngle")
        if rot is None and here:  # a zoom alone on an item already turned
            rot = api._safe_call(it, "GetProperty", "RotationAngle")
        zoom = props.get("ZoomX")
        if zoom is None:  # a rotation alone on an item already zoomed
            held_zoom = api._safe_call(it, "GetProperty", "ZoomX") if here else None
            zoom = held_zoom if isinstance(held_zoom, (int, float)) else 1.0
        if isinstance(rot, (int, float)) and abs(abs(rot) % 180 - 90) < 1 and \
                zoom < long_side - 1e-3:
            row["warning"] = (f"a quarter turn at zoom {zoom:g}: a source of "
                              f"the timeline's shape shows black at the sides below zoom "
                              f"{long_side:.3f}")
            warnings.append(f"#{n} {row['name']}: {row['warning']}")
        same = all(isinstance(now[k], (int, float)) and abs(now[k] - v) <= 1e-3
                   for k, v in props.items())
        if same:
            row["why"] = "the item already carries this transform"
            unchanged.append(row)
        else:
            targets.append(row)
    sha = plan_sha("transform_apply", pin.unique_id, tl_id, track,
                   [(t["index"], t["name"], t["props"]) for t in targets])
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track,
                        "other_tracks": api.other_video_tracks(tl, track), "size": list(size)},
           "targets": [{k: v for k, v in t.items() if k != "media_id"} for t in targets],
           "unchanged": [{k: v for k, v in t.items() if k != "media_id"} for t in unchanged],
           "results": [], "leaks": [], "warnings": warnings, "plan_sha": sha,
           "dry_run": dry_run, "exit_status": 0, "policy_warnings": policy}
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the transforms changed since the dry run (items or values differ); "
                      "run the dry run again and review it")
    if policy:
        snapshot.timeline(project, tl)
    _write_framing(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel)
    failed = any(not r["ok"] for r in out["results"]) or out["leaks"]
    out["exit_status"] = 1 if failed else 0
    return out


STABILIZE_PAGE = "color"
# Items per real call. Stabilize() can take minutes on a 6K item and the call holds the
# Resolve lock, so one call does at most this many; the result names what is left.
STABILIZE_DEFAULT_ITEMS = 10
STABILIZE_MAX_ITEMS = 25
STABILIZE_NOTE = (
    "Stabilize() returned the value reported per item. Stabilization is not visible through "
    "GetProperty (a 2026-09-26 spike found SmartReframe's result invisible there, and the "
    "same is assumed here until a live run shows otherwise), so nothing was read back and "
    "the effect is not verified. Stabilize() uses each item's current stabilizer settings "
    "(mode, strength, smooth, zoom) from the Color page, which the API can neither set nor "
    "read: the mode is whatever the Color page holds (Perspective, Similarity or Translation), "
    "so look at a frame. The re-run guard (a plan_sha already used is stale) lives in this "
    "server process's memory only: a restart forgets it, and it cannot see a run made by hand.")
# An item that returns this fast did not analyse: a re-run of a stabilized item returned in
# 0.3 s against 0.5 to 2 s for a first run (2026-11-13).
STABILIZE_NO_ANALYSIS_S = 0.2


def _frames_to_timecode(frame, fps, drop=False):
    """HH:MM:SS:FF for an absolute frame count at a nominal rate (23.976 counts as
    24); with drop (29.97 and 59.94 only) the drop-frame form with ';'."""
    base = int(round(float(fps)))
    frame = int(frame)
    sep = ":"
    if drop and base in (30, 60):
        skip = 2 if base == 30 else 4
        per_10 = base * 600 - skip * 9
        per_min = base * 60 - skip
        tens, rem = divmod(frame, per_10)
        if rem > skip:
            frame += skip * 9 * tens + skip * ((rem - skip) // per_min)
        else:
            frame += skip * 9 * tens
        sep = ";"
    ff = frame % base
    ss = (frame // base) % 60
    mm = (frame // (base * 60)) % 60
    hh = frame // (base * 3600)
    return f"{hh:02d}:{mm:02d}:{ss:02d}{sep}{ff:02d}"


_STABILIZE_RUNS = {}  # shortcut: per server process; a restart forgets, when it matters keep it on disk


def stabilize(resolve, project_name, timeline, track=1, items=None, max_items=None,
              dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """Call TimelineItem.Stabilize() on video items of one track of an ' [auto]'
    timeline in the open project named project_name. items are 1-based item
    numbers on the track (default all); max_items keeps only the first N of
    those (a sample: stabilize a few, look, dry run again for the rest). The
    timeline is made current, the Color page opened and the playhead put at
    each item's start for the call; the current timeline, page and playhead are
    put back after. Each result records what Stabilize() returned and the
    seconds it took. The effect is NOT verified: stabilization is not visible
    through GetProperty. Returns {project, timeline, targets, planned_total,
    results, verified, note, plan_sha, dry_run, ui_restore_problems,
    exit_status}; exit_status 1 when any item returned False. An error or a
    cancel mid-run carries the items done so far on the exception's
    `stabilized`."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the stabilizer")
    if project.IsRenderingInProgress():
        raise Refused("a render is running; stabilize after it finishes.")
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    all_items = tl.GetItemListInTrack("video", track) or []
    wanted = _wanted_items(items, len(all_items))
    bad = [n for n in wanted if not 1 <= n <= len(all_items)]
    if bad:
        raise Refused(f"no item(s) {bad} on V{track} ({len(all_items)} item(s)).")
    if max_items is None:
        max_items = STABILIZE_DEFAULT_ITEMS
    if not 1 <= max_items <= STABILIZE_MAX_ITEMS:
        raise Refused(f"max_items must be 1 to {STABILIZE_MAX_ITEMS} (one call holds the Resolve "
                      "lock while it runs; call again with items for the rest).")
    planned_total = len(wanted)
    remaining = wanted[max_items:]
    wanted = wanted[:max_items]
    if not wanted:
        raise Refused(f"no items on V{track} of '{tl_name}' to stabilize.")
    targets = []
    for n in wanted:
        it = all_items[n - 1]
        targets.append({"index": n, "name": it.GetName(),
                        "item_id": api._safe_call(it, "GetUniqueId"),
                        "source_start": api._safe_call(it, "GetSourceStartFrame"),
                        "source_end": api._safe_call(it, "GetSourceEndFrame")})
    # Stabilize() leaves nothing readable, so a plan cannot see that it already ran. What
    # does go stale: where the track's items sit and how many there are.
    placed = [(it.GetStart(), it.GetEnd()) for it in all_items]
    ran_key = (pin.unique_id, tl_id, track, tuple(t["item_id"] for t in targets))
    # The count of real runs of these items by this server: a plan_sha already used is stale.
    sha = plan_sha("stabilize", pin.unique_id, tl_id, track, placed, _STABILIZE_RUNS.get(ran_key, 0),
                   [(t["index"], t["item_id"], t["source_start"], t["source_end"])
                    for t in targets])
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track,
                        "other_tracks": api.other_video_tracks(tl, track)},
           "targets": targets, "planned_total": planned_total, "remaining": remaining,
           "results": [],
           "verified": False, "mode": "whatever the Color page holds; the API cannot read it",
           "guard": "in-memory, this server process only", "note": STABILIZE_NOTE,
           "plan_sha": sha, "dry_run": dry_run,
           "ui_restore_problems": [], "exit_status": 0, "policy_warnings": policy}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the items or their source frames "
                      "differ, or it already ran); run the dry run again and review it")
    _STABILIZE_RUNS[ran_key] = _STABILIZE_RUNS.get(ran_key, 0) + 1
    raw_fps = str(api._safe_call(tl, "GetSetting", "timelineFrameRate") or "")
    m = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)", raw_fps)
    if not m:
        raise Refused(f"the frame rate of '{tl_name}' could not be read ({raw_fps!r}), so the "
                      "playhead cannot be placed on each item.")
    fps = float(m.group(1))
    drop = (str(api._safe_call(tl, "GetSetting", "timelineDropFrameTimecode")) == "1"
            or "DF" in raw_fps.upper())
    if policy:
        snapshot.timeline(project, tl)
    snap = api.UISnapshot(resolve, project)
    try:
        with snap:
            if check_cancel:
                check_cancel()
            project = pin.check(pm)
            if project.IsRenderingInProgress():
                raise Refused("a render started; nothing was stabilized.")
            if not project.SetCurrentTimeline(tl) or api._safe_call(
                    api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") != tl_id:
                raise api.WriteNotApplied(f"could not make '{tl_name}' current to stabilize it")
            if api._safe_call(resolve, "GetCurrentPage") != STABILIZE_PAGE and not (
                    resolve.OpenPage(STABILIZE_PAGE)
                    and resolve.GetCurrentPage() == STABILIZE_PAGE):
                raise api.WriteNotApplied(f"could not open the {STABILIZE_PAGE} page to "
                                          f"stabilize on '{tl_name}'")
            for t in targets:
                if check_cancel:
                    check_cancel()
                pin.check(pm)
                it = all_items[t["index"] - 1]
                tc = _frames_to_timecode(it.GetStart(), fps, drop)
                at_item = bool(tl.SetCurrentTimecode(tc))
                row = {"index": t["index"], "name": t["name"], "item_id": t["item_id"],
                       "playhead": tc, "playhead_set": at_item}
                began = time.monotonic()
                try:
                    row["ok"] = bool(it.Stabilize())
                    row["detail"] = ("Stabilize() returned True" if row["ok"]
                                     else "Stabilize() returned False")
                except Exception as e:
                    row["ok"] = False
                    row["detail"] = f"Stabilize() raised {type(e).__name__}: {e}"
                row["elapsed_s"] = round(time.monotonic() - began, 3)
                row["no_new_analysis"] = bool(row["ok"] and row["elapsed_s"] < STABILIZE_NO_ANALYSIS_S)
                if row["no_new_analysis"]:
                    row["detail"] = (f"Stabilize() returned True in {row['elapsed_s']} s: no new "
                                     "analysis (a first run takes longer; the item was likely "
                                     "stabilized already)")
                if not at_item:
                    row["detail"] += "; the playhead could not be put at the item's start"
                out["results"].append(row)
    except BaseException as e:
        e.stabilized = list(out["results"])
        raise
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if any(not r["ok"] for r in out["results"]) else 0
    return out


def _rate(value):
    """A frame rate or frame count as Resolve gives it ('59.94', '24.0', 2912), or None."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)", str(value if value is not None else ""))
    return float(m.group(1)) if m and float(m.group(1)) > 0 else None


def camera_sound(resolve, project_name, timeline, track=1, dry_run=False, project_id=None,
                 check_cancel=None, expect_sha=None):
    """Each clip's own camera sound on A1 of an ' [auto]' timeline, under its picture on
    video `track`: the same media pool clip, source frames and record frame as the picture
    item, so a picture a person rotated, cropped or trimmed keeps its sound in step. An item
    with no media pool clip (a dissolve, title, generator) is skipped and listed. Refused
    unless A1 exists and is empty. Nothing that existed changes: the video items are read
    before and after, and every placed item is read back for start and length against its
    picture. Audio streams a source spills onto new tracks (T36) are reported as a problem,
    never deleted. Returns {project, timeline, targets, skipped, placed,
    problems, plan_sha, dry_run, ui_restore_problems, exit_status}."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "camera sound")
    if project.IsRenderingInProgress():
        raise Refused("a render is running; place the sound after it finishes.")
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    if int(tl.GetTrackCount("audio") or 0) < 1:
        raise Refused(f"'{tl_name}' has no audio track; add A1 by hand first.")
    held = tl.GetItemListInTrack("audio", 1) or []
    if held:
        raise Refused(f"A1 of '{tl_name}' already holds {len(held)} item(s); camera sound goes "
                      "only onto an empty A1.")
    items = tl.GetItemListInTrack("video", track) or []
    tl_fps = _rate(api._safe_call(tl, "GetSetting", "timelineFrameRate"))
    targets, skipped, clips = [], [], {}
    for n, it in enumerate(items, 1):
        clip = api._safe_call(it, "GetMediaPoolItem")
        a, b = api._safe_call(it, "GetSourceStartFrame"), api._safe_call(it, "GetSourceEndFrame")
        frames_ok = all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (a, b))
        if clip is None or not frames_ok or b <= a:
            skipped.append({"position": n, "name": it.GetName(),
                            "reason": "no media pool clip or no source frames"})
            continue
        t = {"index": n, "name": it.GetName(), "item_id": api._safe_call(it, "GetUniqueId"),
             "start": it.GetStart(), "frames": it.GetDuration(),
             "source_start": int(a), "source_end": int(b)}
        # The picture's source end is rounded down, so its sound came out a frame short of
        # the picture (2026-11-27, 23 of 23). Count the picture's frames in the clip's rate,
        # rounded up, as assemble_timeline does (T1), and stay inside the clip.
        sf, have = _rate(api._safe_call(clip, "GetClipProperty", "FPS")), _rate(
            api._safe_call(clip, "GetClipProperty", "Frames"))
        end = int(math.ceil(t["frames"] * sf / tl_fps - 1e-6)) + t["source_start"] \
            if sf and tl_fps else t["source_end"]
        t["audio_end"] = max(t["source_end"], min(end, int(have)) if have else end)
        clips[n] = clip
        targets.append(t)
    if not targets:
        raise Refused(f"no clip on V{track} of '{tl_name}' to place sound under.")
    sha = plan_sha("camera_sound", pin.unique_id, tl_id, track,
                   [(t["index"], t["item_id"], t["start"], t["frames"], t["source_start"],
                     t["audio_end"]) for t in targets])
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track},
           "targets": targets, "skipped": skipped, "placed": [], "problems": [],
           "plan_sha": sha, "dry_run": dry_run, "ui_restore_problems": [], "exit_status": 0,
           "policy_warnings": policy}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the items moved, or A1 changed); "
                      "run the dry run again and review it")
    if policy:
        snapshot.timeline(project, tl)
    problems = out["problems"]
    picture = [(it.GetStart(), it.GetDuration()) for it in items]
    top = int(tl.GetTrackCount("audio") or 0)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if project.IsRenderingInProgress():
            raise Refused("a render started; no sound was placed.")
        # AppendToTimeline writes to the current timeline; the snapshot puts the old one back
        if not project.SetCurrentTimeline(tl) or api._safe_call(
                api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") != tl_id:
            raise api.WriteNotApplied(f"could not make '{tl_name}' current to place sound on it")
        project.GetMediaPool().AppendToTimeline(
            [{"mediaPoolItem": clips[t["index"]], "startFrame": t["source_start"],
              "endFrame": t["audio_end"], "mediaType": 2, "trackIndex": 1,
              "recordFrame": t["start"]} for t in targets])
    now = int(tl.GetTrackCount("audio") or 0)
    if now > top:  # T36: deleting is not this tool's to do (the write-path guard)
        problems.append(f"Resolve put a source's extra audio streams on new track(s) A{top + 1} "
                        f"to A{now}; delete those tracks by hand if they are not wanted")
    out["ui_restore_problems"] = snap.problems
    got = {it.GetStart(): it for it in tl.GetItemListInTrack("audio", 1) or []}
    for t in targets:
        it = got.get(t["start"])
        if it is None:
            problems.append(f"item {t['index']} ({t['name']}): no sound placed under it "
                            "(a source with no audio places none)")
            continue
        row = {"index": t["index"], "name": it.GetName(), "start": t["start"],
               "frames": it.GetDuration()}
        if row["frames"] != t["frames"]:
            problems.append(f"item {t['index']}: its sound is {row['frames']} frames, its "
                            f"picture {t['frames']}")
        out["placed"].append(row)
    if len(got) != len(out["placed"]):
        problems.append(f"A1 holds {len(got)} item(s), {len(out['placed'])} of them under a picture")
    after = [(it.GetStart(), it.GetDuration()) for it in tl.GetItemListInTrack("video", track) or []]
    if after != picture:
        problems.append(f"V{track} changed while the sound was placed; check it by eye")
    out["exit_status"] = 1 if problems else 0
    return out


def queue_render(resolve, project_name, timeline, destination, output_dir=None,
                 name_parts=None, config=None, dry_run=False, project_id=None, expect_sha=None,
                 check_cancel=None, volumes_root="/Volumes"):
    """Queue one render job for a timeline for a delivery destination (a key
    in config["destinations"]), never start it. output_dir is the target
    folder (default: the destination's target_dir) and name_parts name the
    file; see queue_destination, which does the work and whose result this
    returns."""
    return queue_destination(resolve, project_name, timeline, destination, output_dir,
                             name_parts, config=config, dry_run=dry_run,
                             project_id=project_id, expect_sha=expect_sha,
                             check_cancel=check_cancel, volumes_root=volumes_root)


def queue_renders(resolve, project_name, timeline, destinations, output_dir=None,
                  name_parts=None, config=None, dry_run=False, project_id=None, expect_sha=None,
                  check_cancel=None, volumes_root="/Volumes"):
    """Queue one job per destination for one timeline, never start any.

    The several-masters-at-once recipe of DaVinci Resolve 21.2.1's SKILLS.md
    ("Render a timeline to several master files at once", Blackmagic Design),
    as queued jobs: every job renders the same timeline, and a second job to
    the same file would overwrite the first, so two destinations that name one
    output are refused. The recipe renders through quick export presets; this
    queues through the house destinations and starts nothing.

    Each destination is planned as queue_destination plans it, with the name
    parts its naming uses (a part no destination uses is refused). Any refusal
    refuses the whole call before a job is queued. plan_sha covers every
    destination's own plan. The real run queues in order and stops at the
    first job that does not come out clean; the jobs already queued stay and
    are listed. Returns {project, timeline, plan_sha, dry_run, jobs (each
    queue_destination's result), outputs, not_queued, policy_warnings,
    exit_status}."""
    from . import deliver
    from .config import load_config
    config = config or load_config()
    if len(set(destinations)) != len(destinations):
        raise Refused("a destination is listed twice; each one is queued once")
    parts = dict(name_parts or {})
    per, used = [], set()
    for key in destinations:
        try:
            dest = deliver.destination(config, key)
        except deliver.DeliverError as e:
            raise Refused(str(e))
        want = deliver.CLIP_PARTS if dest["naming"] == "clip" else deliver.MASTER_PARTS
        used.update(want)
        per.append({k: v for k, v in parts.items() if k in want})
    unused = sorted(set(parts) - used)
    if unused:
        raise Refused(f"name part(s) {', '.join(unused)} are used by none of these destinations")

    plans = [queue_destination(resolve, project_name, timeline, key, output_dir, p,
                               config=config, dry_run=True, project_id=project_id,
                               volumes_root=volumes_root)
             for key, p in zip(destinations, per)]
    outputs = [p["output"] for p in plans]
    twice = sorted({o for o in outputs if outputs.count(o) > 1})
    if twice:
        raise Refused("two destinations write the same file, and the second would overwrite "
                      "the first: " + ", ".join(twice))
    sha = plan_sha("queue_renders", [p["plan_sha"] for p in plans])
    policy = []
    for p in plans:
        for w in p.pop("policy_warnings", None) or []:
            if w not in policy:
                policy.append(w)
    out = {"project": plans[0]["project"], "timeline": plans[0]["timeline"], "plan_sha": sha,
           "dry_run": dry_run, "jobs": plans, "outputs": outputs, "not_queued": [],
           "policy_warnings": policy, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again and review it")
    jobs, queued = [], []
    try:
        for key, p, plan in zip(destinations, per, plans):
            r = queue_destination(resolve, project_name, timeline, key, output_dir, p,
                                  config=config, dry_run=False, project_id=project_id,
                                  expect_sha=plan["plan_sha"], check_cancel=check_cancel,
                                  volumes_root=volumes_root)
            r.pop("policy_warnings", None)
            jobs.append(r)
            if r.get("job"):
                queued.append({"destination": key, "output": r["output"],
                               "job": r["job"].get("JobId")})
            if r["exit_status"] != 0:
                break
    except BaseException as stop:
        stop.queued = queued
        if queued:
            stop.args = (f"{stop.args[0] if stop.args else stop} ({len(queued)} job(s) already "
                         "queued; the journal lists them)",) + tuple(stop.args[1:])
        raise
    out.update(jobs=jobs, queued=queued, not_queued=list(destinations[len(jobs):]),
               exit_status=max(r["exit_status"] for r in jobs))
    return out


def _subtitle_tracks(project, tl):
    """(items per enabled subtitle track, items per disabled one, whether
    the on/off state could be read). Resolve 21.0.4.5 answers
    GetIsTrackEnabled with False for every track, video included, of a
    timeline that is not current (spike 19), so the state is read only on
    the current timeline. Otherwise every track counts as enabled, and the
    real queue reads it again once it has made the timeline current."""
    cur = api._safe_call(project, "GetCurrentTimeline")
    readable = bool(cur) and api._safe_call(cur, "GetUniqueId") == tl.GetUniqueId()
    on, off = [], []
    for i in range(1, int(api._safe_call(tl, "GetTrackCount", "subtitle") or 0) + 1):
        count = len(tl.GetItemListInTrack("subtitle", i) or [])
        if readable and api._safe_call(tl, "GetIsTrackEnabled", "subtitle", i) is False:
            off.append(count)
        else:
            on.append(count)
    return on, off, readable


def _remove_if_empty(folder):
    """rmdir a folder this run made, only while it is still empty. True
    when it is gone."""
    try:
        os.rmdir(folder)
        return True
    except OSError:
        return False


def _timeline_size(project, tl):
    """(width, height) of a timeline, falling back to the project's."""
    def read(key):
        for obj in (tl, project):
            v = api._safe_call(obj, "GetSetting", key)
            try:
                if v not in (None, "") and int(float(v)) > 0:
                    return int(float(v))
            except (TypeError, ValueError):
                pass
        return None
    return read("timelineResolutionWidth"), read("timelineResolutionHeight")


def queue_destination(resolve, project_name, timeline, key, target_dir, name_parts, config=None,
                      dry_run=False, project_id=None, expect_sha=None, check_cancel=None,
                      volumes_root="/Volumes"):
    """Queue one job that renders a timeline for a delivery destination
    (rpresolve.deliver), named from name_parts into target_dir; never start
    it. Refused, with every reason, when: the destination or name parts are
    invalid; the timeline's name does not end ' [auto]' (checked first, dry
    run too); a render is running; the destination has a fixed size and the
    timeline another shape (or a size that cannot be read), since Resolve
    would scale the picture into the frame with bars; the target folder is
    missing, under /Volumes without its share mounted, or inside a git
    working tree; the file or its sidecar already exists, or a queued job
    already writes it; captions are wanted and the timeline has no subtitle
    track (or only empty ones). It warns, and still queues, when files in
    the target folder or its destination subfolders carry another client
    prefix than a master or montage job's (deliver.client_drift). A required
    Deliver setting that Resolve refuses stops the job from being queued.
    The queued job is read back
    from GetRenderJobList. Returns {project, timeline, destination, output,
    sidecar, settings, plan_sha, dry_run, job, readback_problems,
    unverified, deliver_changed, carried_over, codec, warnings,
    ui_restore_problems, exit_status}. carried_over names the render
    settings the job takes from whatever the Deliver page last held."""
    from . import deliver, render
    from .config import load_config
    config = config or load_config()
    try:
        dest = deliver.destination(config, key)
        filename = deliver.name_for(dest, name_parts)
    except deliver.DeliverError as e:
        raise Refused(str(e))
    target_dir = target_dir or dest.get("target_dir")
    if not target_dir:
        raise Refused(f"no target folder: give one, or set target_dir for '{key}' in a config "
                      "overlay kept outside this repository.")
    target_dir = os.path.expanduser(str(target_dir))
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    # Queueing changes no timeline, so a timeline a person made gets a warning, no snapshot.
    policy = [] if tl.GetName().endswith(AUTO) else [
        f"'{tl.GetName()}' is not an [auto] timeline; the job renders it as it stands"]
    if project.IsRenderingInProgress():
        raise Refused("a render is running; queue after it finishes.")
    subtitle_counts, subtitle_off, track_state_read = _subtitle_tracks(project, tl)
    fps_raw = (api._safe_call(tl, "GetSetting", "timelineFrameRate") or
               api._safe_call(project, "GetSetting", "timelineFrameRate"))
    fps = deliver.fps_number(fps_raw)
    size = _timeline_size(project, tl)
    problems = (deliver.shape_problems(dest, size, f"timeline '{tl.GetName()}'") +
                deliver.timeline_problems(dest, subtitle_counts, subtitle_off) +
                deliver.output_problems(target_dir, filename, dest,
                                        queued=render.queued_outputs(project),
                                        volumes_root=volumes_root,
                                        subfolder=dest.get("subfolder")))
    if problems:
        raise Refused(" ".join(problems))
    first, end = api._safe_call(tl, "GetStartFrame"), api._safe_call(tl, "GetEndFrame")
    marks = ((int(first), int(end) - 1) if first is not None and end is not None and end > first
             else None)
    try:
        steps = deliver.render_steps(dest, deliver.output_folder(target_dir, dest), filename,
                                     size=size, fps=fps, marks=marks)
    except deliver.DeliverError as e:
        raise Refused(str(e))
    # The destination's own subfolder of the target folder (deliver.output_folder).
    real_dir = deliver.output_folder(target_dir, dest)
    output = os.path.join(real_dir, filename)
    core = steps[0]["settings"]
    sha = plan_sha("deliver", pin.unique_id, tl.GetUniqueId(), key, dest, real_dir, filename,
                   steps)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl.GetName(), "unique_id": tl.GetUniqueId(), "fps": fps_raw,
                        "size": list(size), "subtitle_tracks": subtitle_counts,
                        "subtitle_tracks_disabled": subtitle_off},
           "destination": {k: dest.get(k) for k in ("key", "name", "format", "codec",
                                                    "resolution", "audio", "loudness",
                                                    "captions", "data_burn_in", "color")},
           "output": output,
           "sidecar": deliver.sidecar_path(output) if dest["captions"] == "sidecar" else None,
           "settings": steps, "plan_sha": sha, "dry_run": dry_run, "job": None,
           "readback_problems": [], "unverified": [],
           "deliver_changed": (["format/codec (put back)", "render mode Single clip (put back)"]
                               + deliver.changed_fields(steps)),
           "carried_over": deliver.carried_over(steps),
           "codec": None, "warnings": [], "ui_restore_problems": [], "exit_status": 0,
           "made_folder": None, "render_guard": None, "policy_warnings": policy}
    # Warns only; the plan_sha is already fixed, so this never moves it.
    out["warnings"] += deliver.client_drift(target_dir, filename, config)
    out["warnings"] += deliver.upscale_warnings(dest, size, f"timeline '{tl.GetName()}'")
    unnamed = render.unreported_jobs(project)
    if unnamed:
        out["warnings"].append(f"{len(unnamed)} job(s) already in the render queue do not report "
                               "their output file (TargetDir and OutputFilename), so a clash with "
                               "them could not be checked: " + ", ".join(map(str, unnamed)))
    if dry_run and dest["captions"] in ("sidecar", "burnin") and not track_state_read:
        out["warnings"].append("whether the subtitle tracks are switched on is checked when the "
                               "job is queued: Resolve reports it only for the current timeline")
    if fps is None:
        out["warnings"].append(f"the timeline's frame rate ({fps_raw!r}) could not be read, so "
                               "FrameRate is not set; check fps with deliver-check.")
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again and review it")
    restore_warnings = []
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if not project.SetCurrentTimeline(tl):
            raise api.WriteNotApplied(f"could not make '{tl.GetName()}' current to queue it")
        # Now current, so the subtitle tracks' on/off state reads true (_subtitle_tracks).
        late = deliver.timeline_problems(dest, *_subtitle_tracks(project, tl)[:2])
        if late:
            raise Refused(" ".join(late) + " Nothing was queued.")
        made = not os.path.isdir(real_dir)
        if made:
            try:
                os.mkdir(real_dir)
            except OSError as e:
                raise api.WriteNotApplied(f"could not make the destination folder "
                                          f"{real_dir}: {e}")
        guard = RenderGuard(project, tl)
        try:
            with guard:
                guard.touch(deliver.changed_fields(steps))
                q = render.queue_destination_job(project, dest, steps)
        except BaseException:
            if made:
                _remove_if_empty(real_dir)
            raise
        restore_warnings += guard.warnings()
        out["render_guard"] = dict(guard.report(), hand_reset=guard.hand_reset())
    out["codec"] = q["codec"]
    out["warnings"] += q["warnings"] + restore_warnings
    out["ui_restore_problems"] = snap.problems
    out["made_folder"] = real_dir if made else None
    if q["error"] or not q["job_id"]:
        out["exit_status"] = 1
        out["warnings"].insert(0, q["error"] or "no job id")
        if made and _remove_if_empty(real_dir):  # nothing was queued into it
            out["made_folder"] = None
        return out
    job = next((j for j in project.GetRenderJobList() or [] if j.get("JobId") == q["job_id"]),
               None)
    if job is None:
        out["exit_status"] = 1
        out["readback_problems"] = [f"job {q['job_id']} is not in the render queue"]
        return out
    out["job"] = dict(job)
    exact = {"TargetDir": real_dir, "OutputFilename": filename, "TimelineName": tl.GetName(),
             "FormatWidth": core["FormatWidth"], "FormatHeight": core["FormatHeight"],
             "AudioSampleRate": int(dest["audio"]["sample_rate"])}
    if dest["audio"].get("bit_depth"):
        exact["AudioBitDepth"] = int(dest["audio"]["bit_depth"])
    if marks:
        exact["MarkIn"], exact["MarkOut"] = marks
    if fps:
        exact["FrameRate"] = fps
    # The job list names the container its own way: 'QuickTime' for mov.
    loose = {"VideoFormat": [dest["format"], {"mov": "QuickTime", "mp4": "MP4"}[dest["format"]]],
             "VideoCodec": [q["codec"]["used"], q["codec"]["description"]],
             "AudioCodec": [dest["audio"].get("resolve_codec") or dest["audio"]["codec"]]}
    # VideoQuality's unit (kb/s) is unverified: a job that reports another value warns.
    vq = (dest.get("resolve") or {}).get("VideoQuality")
    if vq is not None:
        loose["VideoQuality"] = [str(vq)]
    problems, warnings, unverified = render.readback_report(job, exact, loose)
    unverified += [k for k in deliver.changed_fields(steps)
                   if k not in exact and k not in loose and job.get(k) is None]
    out["readback_problems"] = problems
    out["warnings"] += warnings
    out["unverified"] = unverified
    out["exit_status"] = 1 if problems else 0
    return out


# ---------------------------------------------------------------------------
# create_captions: Resolve's auto captions on an [auto] timeline
# ---------------------------------------------------------------------------

# Language codes to Resolve's AUTO_CAPTION_* language constants (the "Auto
# Caption Settings" section of the scripting README, 21.0.4.5).
CAPTION_LANGUAGES = {
    "auto": "AUTO_CAPTION_AUTO", "da": "AUTO_CAPTION_DANISH", "nl": "AUTO_CAPTION_DUTCH",
    "en": "AUTO_CAPTION_ENGLISH", "fr": "AUTO_CAPTION_FRENCH", "de": "AUTO_CAPTION_GERMAN",
    "it": "AUTO_CAPTION_ITALIAN", "ja": "AUTO_CAPTION_JAPANESE", "ko": "AUTO_CAPTION_KOREAN",
    "zh-hans": "AUTO_CAPTION_MANDARIN_SIMPLIFIED",
    "zh-hant": "AUTO_CAPTION_MANDARIN_TRADITIONAL", "no": "AUTO_CAPTION_NORWEGIAN",
    "pt": "AUTO_CAPTION_PORTUGUESE", "ru": "AUTO_CAPTION_RUSSIAN", "es": "AUTO_CAPTION_SPANISH",
    "sv": "AUTO_CAPTION_SWEDISH"}
CAPTION_LINE_BREAKS = {"single": "AUTO_CAPTION_LINE_SINGLE",
                       "double": "AUTO_CAPTION_LINE_DOUBLE"}
# Resolve 21.1.1 (2026-10-02) made CreateSubtitlesFromAudio asynchronous: it
# returns True once the job has started, and Project.GetCreateSubtitlesFromAudioStatus
# reports it ('Initializing', 'Analyzing', then 'Complete' or 'Failed'). Before
# that (live 2026-09-29, 21.0) the call returned only once the items were there,
# and there was no status. A Resolve with no status, or one whose status never
# turns active, gets CAPTION_SETTLE_S for the items to appear; one whose job runs
# is waited on until the job is over or the budget is spent (transcription runs
# about 10 s per minute of audio).
CAPTION_SETTLE_S = 3.0
CAPTION_WAIT_MIN_S = 60.0
CAPTION_WAIT_PER_MINUTE_S = 30.0
CAPTION_ACTIVE = ("Initializing", "Analyzing")
# The page CreateSubtitlesFromAudio is called from. Live, 2026-09-29: from the
# Deliver page it returns False and makes nothing (0.2 s to 11 s); from the
# Edit page it returns True with the items made (22 in 36 s). Other pages are
# untried.
CAPTION_PAGE = "edit"
# Whisper's tag for silence, which Resolve's captions place as a block of its own.
BLANK_CAPTION = re.compile(r"\W*BLANK[_ ]AUDIO\W*", re.I)


def _drop_blank_captions(tl):
    """Delete the subtitle items that are only the blank-audio tag. (removed, left): how many
    went, and how many Resolve would not delete."""
    def blank():
        return [it for i in range(1, int(api._safe_call(tl, "GetTrackCount", "subtitle") or 0) + 1)
                for it in tl.GetItemListInTrack("subtitle", i) or []
                if BLANK_CAPTION.fullmatch(str(api._safe_call(it, "GetName") or ""))]
    found = blank()
    if not found:
        return 0, 0
    api._safe_call(tl, "DeleteClips", found, False)
    left = len(blank())
    return len(found) - left, left


def _caption_status(project):
    """Project.GetCreateSubtitlesFromAudioStatus as a dict; {} on a Resolve
    without it (before 21.1.1)."""
    st = api._safe_call(project, "GetCreateSubtitlesFromAudioStatus")
    return st if isinstance(st, dict) else {}


def _caption_wait_s(tl):
    frames = (api._safe_call(tl, "GetEndFrame") or 0) - (api._safe_call(tl, "GetStartFrame") or 0)
    from .deliver import fps_number
    fps = fps_number(api._safe_call(tl, "GetSetting", "timelineFrameRate")) or 25.0
    return max(CAPTION_WAIT_MIN_S, frames / fps / 60.0 * CAPTION_WAIT_PER_MINUTE_S)


def _wait_for_captions(project, tl, returned, budget_s, check_cancel=None):
    """(items per subtitle track, first item, job statuses seen, error) once
    the caption job is over. The status right after the call can be stale
    ('Inactive', or an earlier job's 'Complete'), so a job counts as running
    only once it has read active; until then the items get CAPTION_SETTLE_S
    to appear, and a running job is waited on until it ends or budget_s is
    spent. A False return gets no wait."""
    now = time.monotonic()
    deadline = now + (budget_s if returned else 0)
    settle = now + (CAPTION_SETTLE_S if returned else 0)
    trace, was_active = [], False
    while True:
        st = _caption_status(project)  # before the items: a Complete job has placed them
        after, first = _subtitle_items(tl)
        status = st.get("JobStatus")
        if status and (not trace or trace[-1] != status):
            trace.append(status)
        active = status in CAPTION_ACTIVE
        was_active = was_active or active
        if status in ("Failed", "Cancelled"):
            return after, first, trace, st.get("Error") or status
        if not active and (any(after) or (was_active and status == "Complete")):
            return after, first, trace, None
        now = time.monotonic()
        if now >= deadline or (not was_active and now >= settle):
            return after, first, trace, None
        if check_cancel:
            check_cancel()
        time.sleep(0.5)


def _subtitle_items(tl):
    """(items per subtitle track in track order, {track, start, end} of the
    first item on the first track that has one, or None)."""
    counts, first = [], None
    for i in range(1, int(api._safe_call(tl, "GetTrackCount", "subtitle") or 0) + 1):
        items = tl.GetItemListInTrack("subtitle", i) or []
        counts.append(len(items))
        if items and first is None:
            first = {"track": i, "start": api._safe_call(items[0], "GetStart"),
                     "end": api._safe_call(items[0], "GetEnd")}
    return counts, first


def _constant(resolve, name):
    """resolve.<name>, or None when this Resolve does not define it: an
    unknown constant reads as None, silently. The known ones are floats,
    and some are 0.0, so only None counts as missing."""
    return getattr(resolve, name, None)


def caption_screen(project, tl):
    """(spans, warnings) for the audio an [auto] timeline plays, from the
    <media stem>.kinds.json sidecars `vertcut transcribe` writes beside each
    source: spans [{file, kind, source_start, source_end, timeline_start_s}]
    where a sidecar says the audio is sung or music, and warnings that
    say so in words (kinds and times, never a transcript). Resolve's auto
    captions transcribe whatever audio is there and cannot skip a span, so
    this cannot filter them; it makes the dry run say where the sung parts
    are so the caption blocks there can be relabelled or deleted by hand.
    A source with no sidecar is named too: its singing was not screened.
    Never raises: a failure here is a warning, not a refusal."""
    from . import deliver, guard, markers as mk
    spans, warnings = [], []
    try:
        tl_fps = deliver.exact_fps(api._safe_call(tl, "GetSetting", "timelineFrameRate") or
                                   api._safe_call(project, "GetSetting", "timelineFrameRate"))
        files = []
        for kind in ("video", "audio"):
            for t in range(1, int(api._safe_call(tl, "GetTrackCount", kind) or 0) + 1):
                for it in api._safe_call(tl, "GetItemListInTrack", kind, t) or []:
                    clip = api._safe_call(it, "GetMediaPoolItem")
                    path = api._safe_call(clip, "GetClipProperty", "File Path") or ""
                    if path and path not in files:
                        files.append(path)
        start_frame = api._safe_call(tl, "GetStartFrame") or 0
        unscreened = []
        for path in files:
            side = os.path.splitext(path)[0] + ".kinds.json"
            if not os.path.isfile(side):
                unscreened.append(os.path.basename(path))
                continue
            with open(side, encoding="utf-8") as f:
                doc = json.load(f)
            bad = [sp for sp in doc.get("spans") or []
                   if sp.get("withheld") and sp.get("kind") in guard.MUSICAL]
            if not bad or not tl_fps:
                continue
            found, _ = mk.source_items(tl, path)
            items, _ = mk.mappable(found, tl_fps)
            for it in items:
                for sp in bad:
                    a, b = max(sp["start"], it["src_start_s"]), min(sp["end"], it["src_end_s"])
                    if b > a:
                        spans.append({"file": os.path.basename(path), "kind": sp["kind"],
                                      "source_start": round(a, 2), "source_end": round(b, 2),
                                      "timeline_start_s": round(
                                          (it["start"] - start_frame) / float(tl_fps) +
                                          a - it["src_start_s"], 2)})
        if spans:
            where = "; ".join(f"{s['file']} {s['source_start']:g}-{s['source_end']:g} s as "
                              f"{s['kind']} (timeline {s['timeline_start_s']:g} s)"
                              for s in spans[:8])
            warnings.append(
                f"{len(spans)} span(s) of this timeline play audio the transcript guard "
                f"screened as sung or music: {where}" + (" and more" if len(spans) > 8 else "") +
                ". Resolve's auto captions transcribe it as words and cannot skip it: after "
                "captioning, relabel those caption blocks as [singing] or [music], or delete "
                "them, on the subtitle track by hand.")
        if unscreened:
            warnings.append(
                f"no kinds sidecar beside {', '.join(unscreened[:5])}"
                f"{' and more' if len(unscreened) > 5 else ''}: singing in "
                "that audio was not screened (run `vertcut transcribe` on it to write one).")
    except Exception as e:      # a warning that cannot be computed is not a reason to refuse
        warnings.append(f"the caption screen could not run ({type(e).__name__}); check by hand "
                        "that no sung audio is on the timeline.")
    return spans, warnings


def create_captions(resolve, project_name, timeline, language="en", dry_run=False,
                    project_id=None, expect_sha=None, config=None, check_cancel=None):
    """Transcribe an ' [auto]' timeline's audio into captions with Resolve's
    Timeline.CreateSubtitlesFromAudio, in the open project named
    project_name. Characters per line and line breaks come from the
    config's deliver.captions for the timeline's shape (landscape, portrait
    or square, from its resolution). Additive only: refused when the
    timeline already has any subtitle item, while a render runs, or when
    Resolve lacks a constant the settings need. The timeline is made
    current and the Edit page opened for the call (Resolve transcribes the
    current timeline, and returns False from the Deliver page), and the
    current timeline and page are put back after. Since Resolve 21.1.1 the
    call returns True once the job has started, so the job is waited on
    through Project.GetCreateSubtitlesFromAudioStatus (job_status is the
    statuses seen, error a failed job's reason, previous_job the stale
    status read before the call), and the subtitle tracks are read back:
    at least one item must be there. Returns {project, timeline, language,
    shape, settings, subtitle_tracks_before, subtitle_tracks_after, items,
    first_item, returned, previous_job, job_status, error, plan_sha,
    dry_run, withheld_spans, warnings, ui_restore_problems, exit_status}.
    withheld_spans and warnings come
    from caption_screen: where the sidecars say the audio is sung or music,
    which auto captions cannot skip."""
    from . import deliver
    from .config import load_config
    config = config or load_config()
    code = str(language or "en").strip().lower()
    if code not in CAPTION_LANGUAGES:
        raise Refused(f"unknown caption language '{language}'; use one of "
                      f"{', '.join(sorted(CAPTION_LANGUAGES))}.")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the captions")
    if project.IsRenderingInProgress():
        raise Refused("a render is running; make captions after it finishes.")
    before = _subtitle_items(tl)[0]
    if any(before):
        raise Refused(f"'{tl_name}' already has {sum(before)} subtitle item(s) on "
                      f"{sum(1 for n in before if n)} track(s); captions are only added to a "
                      "timeline that has none (additive only). Duplicate the timeline without "
                      "its captions, or remove them by hand.")
    size = _timeline_size(project, tl)
    shape = deliver.frame_shape(size)
    if shape is None:
        raise Refused(f"the resolution of '{tl_name}' could not be read ({size[0]}x{size[1]}), "
                      "so its frame shape, and with it the caption line length, is unknown.")
    try:
        chosen = deliver.caption_settings(config, shape)
    except deliver.DeliverError as e:
        raise Refused(f"'{tl_name}' is {size[0]}x{size[1]}, {shape}: {e}")
    names = {"SUBTITLE_LANGUAGE": CAPTION_LANGUAGES[code],
             "SUBTITLE_CHARS_PER_LINE": chosen["chars_per_line"],
             "SUBTITLE_LINE_BREAK": CAPTION_LINE_BREAKS[chosen["line_break"]]}
    wanted = ["SUBTITLE_LANGUAGE", "SUBTITLE_CHARS_PER_LINE", "SUBTITLE_LINE_BREAK",
              names["SUBTITLE_LANGUAGE"], names["SUBTITLE_LINE_BREAK"]]
    consts = {n: _constant(resolve, n) for n in wanted}
    missing = [n for n in wanted if consts[n] is None]
    if missing:
        raise Refused("this Resolve does not define " + ", ".join(f"resolve.{n}" for n in missing)
                      + " (an unknown constant reads as None), so the caption settings cannot "
                      "be given; check the scripting README's Auto Caption Settings.")
    # Keyed by the resolve.SUBTITLE_* constants; 21.2.1 also takes the stub's string
    # keys (language, charsPerLine, lineBreak), both measured live 2026-12-10.
    settings = {consts["SUBTITLE_LANGUAGE"]: consts[names["SUBTITLE_LANGUAGE"]],
                consts["SUBTITLE_CHARS_PER_LINE"]: chosen["chars_per_line"],
                consts["SUBTITLE_LINE_BREAK"]: consts[names["SUBTITLE_LINE_BREAK"]]}
    withheld, warnings = caption_screen(project, tl)
    sha = plan_sha("captions", pin.unique_id, tl_id, code, names, shape, list(size), before,
                   *([withheld] if withheld else []))
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "size": list(size)},
           "language": code, "shape": shape, "settings": names,
           "subtitle_tracks_before": before, "subtitle_tracks_after": None, "items": 0,
           "first_item": None, "returned": None, "previous_job": None, "job_status": [],
           "error": None, "plan_sha": sha, "dry_run": dry_run,
           "withheld_spans": withheld, "warnings": warnings,
           "ui_restore_problems": [], "exit_status": 0, "policy_warnings": policy,
           "blank_removed": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the timeline, its captions or the "
                      "caption settings differ); run the dry run again and review it")
    if policy:
        snapshot.timeline(project, tl)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if project.IsRenderingInProgress():
            raise Refused("a render started; nothing was transcribed.")
        if not project.SetCurrentTimeline(tl) or api._safe_call(
                api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") != tl_id:
            raise api.WriteNotApplied(f"could not make '{tl_name}' current to transcribe it")
        if api._safe_call(resolve, "GetCurrentPage") != CAPTION_PAGE and not (
                resolve.OpenPage(CAPTION_PAGE) and resolve.GetCurrentPage() == CAPTION_PAGE):
            raise api.WriteNotApplied(f"could not open the {CAPTION_PAGE} page to transcribe "
                                      f"'{tl_name}' (from the Deliver page Resolve returns False)")
        if any(_subtitle_items(tl)[0]):
            raise Refused(f"'{tl_name}' gained subtitle items since the plan; nothing was "
                          "transcribed.")
        budget = _caption_wait_s(tl)
        out["previous_job"] = _caption_status(project)  # app-wide and stale: the last job's
        out["returned"] = bool(tl.CreateSubtitlesFromAudio(settings))
        after, first, out["job_status"], out["error"] = _wait_for_captions(
            project, tl, out["returned"], budget, check_cancel)
        out["blank_removed"], left = _drop_blank_captions(tl)
        if out["blank_removed"]:
            after, first = _subtitle_items(tl)
        if left:
            out["warnings"] = [*out["warnings"], f"{left} [BLANK_AUDIO] caption(s) could not be "
                               "deleted; delete them in Resolve"]
        out["first_item"] = first
    out["subtitle_tracks_after"] = after
    out["items"] = sum(after)
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 0 if out["items"] > 0 else 1
    return out


# ---------------------------------------------------------------------------
# sync: dual-system sound as a stacked multitrack [auto] timeline
# ---------------------------------------------------------------------------

SYNC_KEYS = ("coarse", "overlap", "windows", "offset_s", "head_offset_s", "tail_offset_s", "drift",
             "drift_note", "frames", "polarity", "match", "reasons", "groups", "rival",
             "notes", "thresholds")


def _file_key(path):
    st = os.stat(path)
    return [path, st.st_size, int(st.st_mtime)]


def sync_inputs(resolve, project_name, reference, other, bin=None, project_id=None,
                probe=None, autosync=False, name=None):
    """(paths, timeline fps) sync will measure, read quickly so the caller can
    run the audio correlation before the Resolve lock; None when they cannot be
    read here, or when sync will refuse without needing the audio (autosync
    with no bin, a bin or timeline name already taken): sync itself then
    refuses with the reason, and the correlation is not run for nothing."""
    from . import deliver, syncbuild as sb
    if autosync and not bin:
        return None
    try:
        _, project, _ = api.pin_for_write(resolve, project_name, project_id)
        _, root = api.media_pool_root(project)
        if bin:
            if probe is None:
                from . import sync as rpsync  # numpy
                probe = rpsync.probe
            if any(f.GetName() == bin for f in root.GetSubFolderList() or []):
                return None
            paths = [os.path.realpath(os.path.expanduser(p)) for p in (reference, other)]
            vid = probe(paths[0])["video"]
            fps = vid["fps"] if vid else None
            first = os.path.basename(paths[0])
        else:
            infos = []
            for ref in (reference, other):
                clip, _ = sb.find_clip(root, ref)
                infos.append(sb.clip_info(clip) if clip is not None else None)
            if not all(infos):
                return None
            paths, fps, first = [i["path"] for i in infos], infos[0]["fps"], infos[0]["name"]
        rate = sb.rate_string(fps) if fps else None
        if not rate or not all(p and os.path.isfile(p) for p in paths):
            return None
        name = name or f"{os.path.splitext(first)[0]} sync{AUTO}"
        taken = {project.GetTimelineByIndex(i).GetName()
                 for i in range(1, int(project.GetTimelineCount() or 0) + 1)}
        names = [name, name[:-len(AUTO)] + f" (AutoSyncAudio){AUTO}"] if autosync else [name]
        if not name.endswith(AUTO) or taken & set(names):
            return None
        return paths, deliver.exact_fps(rate)
    except (api.ResolveAPIError, OSError, KeyError, TypeError, ValueError):
        return None


def precomputed_measure(measure, paths, fps, **kw):
    """measure(*paths, fps=fps, **kw) run now, offline; the returned callable
    answers sync's identical call from that result (or its error) and calls
    `measure` itself for any other."""
    from . import syncbuild as sb
    same = {k: v for k, v in kw.items() if k != "check_cancel"}
    try:
        got, err = measure(paths[0], paths[1], fps=fps, **kw), None
    except sb.SyncError as e:  # sync turns it into a refusal; replay it there
        got, err = None, e

    def replay(a, b, **kwargs):
        rest = {k: v for k, v in kwargs.items() if k not in ("fps", "check_cancel")}
        if (a, b) != tuple(paths) or kwargs.get("fps") != fps or rest != same:
            return measure(a, b, **kwargs)
        if err is not None:
            raise err
        return got
    return replay


def sync(resolve, project_name, reference, other, name=None, bin=None, autosync=False,
         window_s=None, dry_run=False, project_id=None, expect_sha=None, check_cancel=None,
         measure=None, probe=None):
    """Measure where `other` sits against `reference` from their audio
    (rpresolve.sync) and build a stacked multitrack ' [auto]' timeline in
    the open project named project_name: the reference on V1/A1, the other
    on A2 (or V2/A2 for a second camera) at the measured offset, every
    placement read back: its start and source start exactly as planned,
    its length within a frame (rate conversion rounds).

    reference and other name media-pool clips (unique id, file path or
    clip name). With bin they are files instead, imported into a new bin
    of that name at the pool's root, which the run then owns; only then
    may autosync run MediaPool.AutoSyncAudio on them, and its result is
    read back through a second ' [auto]' timeline and compared with the
    measured offset. A measurement that is not a match is refused; drift
    over the threshold is reported (exit_status 2), never corrected.
    measure and probe default to rpresolve.sync's (numpy); tests pass
    their own.
    Returns {project, mode, reference, other, measurement, timeline,
    would_create, bin, rate, offset_frames, plan, plan_sha, dry_run,
    imported, built, autosync, problems, ui_restore_problems,
    exit_status, settings_drift_rows}. The settings guard is off by default
    (RPRESOLVE_SETTINGS_GUARD=on enables it): then built and autosync carry
    settings_drift None and settings_drift_rows is []. When it is enabled,
    built and autosync each carry settings_drift (settingsguard's report on
    that timeline), and the top-level list names the timelines that drifted
    or could not be checked; it is not in problems and never changes
    exit_status."""
    from . import deliver, settingsguard as rpguard, syncbuild as sb
    if measure is None or (bin and probe is None):
        from . import sync as rpsync  # numpy
        measure, probe = measure or rpsync.measure, probe or rpsync.probe
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    importing = bool(bin)
    if autosync and not importing:
        raise Refused("AutoSyncAudio links the audio into the clips it syncs, which changes "
                      "media-pool items; it runs only on clips this run imports (give bin).")
    if importing:
        paths = []
        for p in (reference, other):
            full = os.path.expanduser(p)
            if not os.path.isabs(full) or not os.path.isfile(full):
                raise Refused(f"with bin, reference and other are absolute paths of files; "
                              f"{p} is not one.")
            paths.append(os.path.realpath(full))
        if os.path.samefile(paths[0], paths[1]):  # a hard link, or one name in NFC and NFD
            raise Refused("reference and other are the same file.")
        if any(f.GetName() == bin for f in root.GetSubFolderList() or []):
            raise Refused(f"a bin named '{bin}' already exists at the media pool's root; the run "
                          "imports into a bin it makes and owns. Choose another name.")
        pooled = {rpingest.norm_path(p) for p in rpingest.pool_file_paths(root)}
        already = [p for p in paths if rpingest.norm_path(p) in pooled]
        if already:
            raise Refused(f"{', '.join(already)} is already in the media pool; name the pool "
                          "clip instead of importing it again (and without autosync).")
        probes = [probe(p) for p in paths]
        if not probes[0]["video"] or not probes[0]["video"]["fps"]:
            raise Refused(f"the reference {paths[0]} has no video frame rate; the reference is "
                          "the camera clip, whose rate the timeline takes.")
        fps = probes[0]["video"]["fps"]
        infos = []
        for p, pr in zip(paths, probes):
            f = pr["video"]["fps"] if pr["video"] and pr["video"]["fps"] else fps
            infos.append({"name": os.path.basename(p), "uid": None, "path": p, "fps": f,
                          "frames": int(round(pr["duration"] * f)), "video": bool(pr["video"]),
                          "channels": pr["audio"]["channels"]})
        clips = {}
    else:
        clips, infos = {}, []
        for role, ref in (("reference", reference), ("other", other)):
            clip, why = sb.find_clip(root, ref)
            if clip is None:
                raise Refused(f"{role}: {why}.")
            clips[role] = clip
            infos.append(sb.clip_info(clip))
        if infos[0]["uid"] == infos[1]["uid"]:
            raise Refused("reference and other are the same media-pool clip.")
        for role, info in zip(("reference", "other"), infos):
            if not info["path"] or not os.path.isfile(info["path"]):
                raise Refused(f"the {role} clip's file {info['path'] or '(none)'} is not on disk "
                              "(offline media); its audio cannot be measured.")
            if not info["fps"] or not info["frames"]:
                raise Refused(f"Resolve does not report the {role} clip's FPS and Frames.")
        if os.path.samefile(infos[0]["path"], infos[1]["path"]):
            raise Refused("reference and other are two pool clips of the same file.")
        if not infos[0]["video"]:
            raise Refused("the reference clip has no video; the reference is the camera clip, "
                          "whose rate the timeline takes.")
        paths = [infos[0]["path"], infos[1]["path"]]
        fps = infos[0]["fps"]
    rate = sb.rate_string(fps)
    if rate is None:
        raise Refused(f"the reference runs at {fps:g} fps, which is not a timeline frame rate "
                      "Resolve offers.")
    tl_fps = deliver.exact_fps(rate)  # frames count at 30000/1001; the string is for SetSetting
    stem = os.path.splitext(infos[0]["name"])[0]
    name = name or f"{stem} sync{AUTO}"
    if not name.endswith(AUTO):
        raise Refused(f"the timeline name must end with '{AUTO}' (got '{name}').")
    vname = name[:-len(AUTO)] + f" (AutoSyncAudio){AUTO}"
    existing = {project.GetTimelineByIndex(i).GetName()
                for i in range(1, int(project.GetTimelineCount() or 0) + 1)}
    clash = [n for n in ([name, vname] if autosync else [name]) if n in existing]
    if clash:
        raise Refused(f"a timeline named '{clash[0]}' already exists; nothing is overwritten.")
    settings = None
    if autosync:
        settings, missing = sb.autosync_settings(resolve)
        if missing:
            raise Refused("this Resolve does not define " + ", ".join(
                f"resolve.{n}" for n in missing) + " (an unknown constant reads as None), so "
                "AutoSyncAudio's settings cannot be given.")
    kw = {"fps": tl_fps, "check_cancel": check_cancel}
    if window_s:
        kw["window_s"] = window_s
    try:
        report = measure(paths[0], paths[1], **kw)
    except sb.SyncError as e:
        raise Refused(f"the audio could not be measured: {e}")
    measurement = {k: report.get(k) for k in SYNC_KEYS if k in report}
    if not report["match"]:
        groups = ("; the windows agree in groups: " + "; ".join(
            f"{g['offset_s']:+.4f} s ({', '.join(g['windows'])})" for g in report["groups"])
            if report.get("groups") else "")
        raise Refused("the two recordings do not match well enough to place: " +
                      "; ".join(report["reasons"]) + groups + ". Nothing was built.")
    offset_frames = report["frames"]["placed"]
    the_plan = sb.plan(infos[0], infos[1], offset_frames, tl_fps)
    drift = report.get("drift") or {}
    sha = plan_sha("sync", pin.unique_id, "import" if importing else "pool",
                   [_file_key(p) for p in paths], bin, name, bool(autosync), rate,
                   round(report["offset_s"], 4), offset_frames, bool(drift.get("exceeds")),
                   the_plan["placements"] if not importing else
                   [{k: v for k, v in p.items() if k != "length"} for p in the_plan["placements"]])
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "mode": "import" if importing else "pool",
           "reference": {k: infos[0][k] for k in ("name", "uid", "path", "fps", "frames")},
           "other": {k: infos[1][k] for k in ("name", "uid", "path", "fps", "frames")},
           "measurement": measurement, "timeline": name,
           "would_create": [name] + ([vname] if autosync else []), "bin": bin, "rate": rate,
           "offset_frames": offset_frames, "plan": the_plan["placements"], "plan_sha": sha,
           "dry_run": dry_run, "imported": [], "built": None, "autosync": None, "problems": [],
           "ui_restore_problems": [], "exit_status": 0, "settings_drift_rows": []}
    if importing:
        out["lengths_note"] = ("lengths are from ffprobe until the files are imported; the real "
                               "run places them at the lengths Resolve reports")
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (files, clips, timelines or the "
                      "measured offset differ); run the dry run again and review it")
    check = _check(pin, pm, check_cancel)
    snap = api.UISnapshot(resolve, project)
    previous = media_pool.GetCurrentFolder() if importing else None
    with snap:
        try:
            check()
            if importing:
                # The new timelines go into the run's bin too (CreateEmptyTimeline
                # adds to the current folder); the folder is put back after.
                clips, infos = _import_pair(media_pool, root, bin, paths, rate, out)
                build_plan = sb.plan(infos[0], infos[1], offset_frames, tl_fps)
            else:
                build_plan = the_plan
            clips.update({"reference_info": infos[0], "other_info": infos[1]})
            built = sb.build(project, media_pool, name, rate, tl_fps, clips, build_plan,
                             check)
            tl = built.pop("timeline")
            out["built"] = built
            out["problems"] += built["problems"]
            if autosync:
                out["autosync"] = _autosync(resolve, project, media_pool, clips, infos, tl,
                                            built, build_plan, vname, rate, report["offset_s"],
                                            settings, check)
                out["problems"] += out["autosync"]["problems"]
        finally:
            if previous:
                media_pool.SetCurrentFolder(previous)
    out["ui_restore_problems"] = snap.problems
    out["settings_drift_rows"] = rpguard.digest([
        (name, (out["built"] or {}).get("settings_drift")),
        (vname, (out["autosync"] or {}).get("settings_drift"))])
    out["exit_status"] = (1 if out["problems"] else
                          2 if drift.get("exceeds") or (out["autosync"] or {}).get("verdict")
                          == "unverifiable" else 0)
    return out


def _uid(obj):
    return api._safe_call(obj, "GetUniqueId")


def _import_pair(media_pool, root, bin, paths, rate, out):
    """Make the run's bin at the pool's root, open it, import the two files
    there and read back what Resolve made of them. Leaves the bin open (the
    caller puts the folder back). Returns ({reference, other} clips,
    [reference info, other info])."""
    from . import syncbuild as sb
    folder = media_pool.AddSubFolder(root, bin)
    if not folder or not any(f.GetName() == bin for f in root.GetSubFolderList() or []):
        raise api.WriteNotApplied(f"could not make the bin '{bin}'")
    if not media_pool.SetCurrentFolder(folder):
        raise api.WriteNotApplied(f"could not open the bin '{bin}' to import into it")
    got = media_pool.ImportMedia(paths) or []
    by_norm = {rpingest.norm_path(c.GetClipProperty("File Path") or ""): c for c in got if c}
    by_path = {p: by_norm.get(rpingest.norm_path(p)) for p in paths}
    out["imported"] = [{"path": p, "uid": _uid(by_path[p])} for p in paths]
    if any(by_path[p] is None for p in paths):
        raise api.WriteNotApplied("ImportMedia did not return a clip for " + ", ".join(
            p for p in paths if by_path[p] is None) + f"; what it did import is in the bin "
            f"'{bin}'. Nothing was built.")
    clips = {"reference": by_path[paths[0]], "other": by_path[paths[1]]}
    infos = [sb.clip_info(clips["reference"]), sb.clip_info(clips["other"])]
    if not infos[0]["fps"] or sb.rate_string(infos[0]["fps"]) != rate or \
            not infos[0]["frames"] or not infos[1]["frames"] or not infos[1]["fps"]:
        raise api.WriteNotApplied(
            f"Resolve reports the imported clips as {infos[0]['fps']} fps / "
            f"{infos[0]['frames']} frames and {infos[1]['fps']} fps / {infos[1]['frames']} "
            f"frames, which does not fit the plan at {rate} fps; they stay in the bin "
            f"'{bin}'. Nothing was built.")
    return clips, infos


def _autosync(resolve, project, media_pool, clips, infos, tl, built, build_plan, vname, rate,
              offset_s, settings, check):
    """Run AutoSyncAudio on the two clips this run imported, then check it:
    the stacked timeline read again, the reference clip's properties before
    and after, and a second [auto] timeline holding the synced reference,
    whose items say where Resolve put the other file. Returns {returned,
    changed_properties, verification_timeline, implied_offset_s, verdict,
    problems, settings_drift}."""
    from . import deliver, syncbuild as sb
    fps = deliver.exact_fps(rate)
    res = {"returned": None, "changed_properties": [], "verification_timeline": vname,
           "implied_offset_s": None, "verdict": None, "problems": [], "settings_drift": None}
    check()
    before = sb.clip_props(clips["reference"])
    res["returned"] = bool(media_pool.AutoSyncAudio([clips["reference"], clips["other"]],
                                                    settings))
    after = sb.clip_props(clips["reference"])
    res["changed_properties"] = sorted(k for k in set(before) | set(after)
                                       if before.get(k) != after.get(k))
    rows, _ = sb.read_back(tl, build_plan["placements"],
                           {"reference": infos[0], "other": infos[1]}, built["start_frame"])
    was = [(p["role"], p["kind"], p["track"], p["got"]) for p in built["placements"]]
    now = [(p["role"], p["kind"], p["track"], p["got"]) for p in rows]
    if was != now:
        res["problems"].append("AutoSyncAudio changed the stacked timeline: " + "; ".join(
            f"{a[0]} {a[1][0].upper()}{a[2]} {a[3]} -> {b[3]}" for a, b in zip(was, now)
            if a != b))
    check()
    vt = sb.new_timeline(project, media_pool, vname, rate, report=res)  # sets res['settings_drift']
    problem = sb.ensure_track(vt, "audio", 2, sb.audio_subtype(infos[1]["channels"]))
    if problem:
        res["problems"].append(problem)
    sb.append(media_pool, clips["reference"], {"startFrame": 0, "endFrame": infos[0]["frames"],
                                               "trackIndex": 1, "record": 0, "mediaType": None},
              vt.GetStartFrame())
    implied = sb.implied_offset(vt, infos[0], infos[1], fps)
    if implied is None:
        res["verdict"] = "unverifiable"
        res["note"] = ("the synced reference shows no item of the other file on its own, so "
                       "where Resolve put it cannot be read back; the stacked timeline stands "
                       "on the measured offset alone")
    else:
        res["implied_offset_s"] = round(implied, 4)
        res["verdict"] = "agrees" if abs(implied - offset_s) <= 1.0 / fps + 1e-9 else "disagrees"
        if res["verdict"] == "disagrees":
            res["problems"].append(f"AutoSyncAudio put the other file at {implied:+.4f} s, the "
                                   f"measured offset is {offset_s:+.4f} s: more than a frame "
                                   "apart")
    if not res["returned"]:
        res["problems"].append("AutoSyncAudio returned False")
    return res


# ---------------------------------------------------------------------------
# trim-review markers: review rows as markers on an [auto] timeline
# ---------------------------------------------------------------------------

def _trim_scan(resolve, project_name, timeline, source, project_id):
    """The Resolve reads trim_review_markers starts with: the pinned project, the
    [auto] timeline, its frame rate and the items that play source."""
    from . import deliver, markers as mk
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    tl_fps = deliver.exact_fps(api._safe_call(tl, "GetSetting", "timelineFrameRate") or
                               api._safe_call(project, "GetSetting", "timelineFrameRate"))
    if not tl_fps:
        raise Refused(f"the frame rate of '{tl_name}' could not be read.")
    found, skipped = mk.source_items(tl, source)
    items, slow = mk.mappable(found, tl_fps)
    skipped += slow
    if not items:
        raise Refused(f"no item on '{tl_name}' plays {source} at its own speed" +
                      (": " + "; ".join(skipped) if skipped else "") + ".")
    return pm, project, pin, tl, tl_name, tl_id, tl_fps, items, skipped


def trim_ranges(resolve, project_name, timeline, source, project_id=None):
    """The source ranges the timeline plays, so the caller can run the silence
    review offline (rpresolve.trimreview.review_source) before the Resolve lock
    and pass the result to trim_review_markers as `review`."""
    from . import markers as mk
    return mk.ranges(_trim_scan(resolve, project_name, timeline, source, project_id)[7])


def trim_review_markers(resolve, project_name, timeline, source, words=None, audio=True,
                        review_opts=None, dry_run=False, project_id=None, expect_sha=None,
                        check_cancel=None, review=None):
    """Review the parts of `source` an ' [auto]' timeline plays
    (rpresolve.trimreview: silences, fillers, repeats) and add one marker
    per row there, reading each back with GetMarkers. Adds markers only:
    nothing is cut, rippled, moved or deleted. A row that would land on a
    frame already holding a marker is refused and reported. words: the
    list from cutlist.load_words, or None for silences only. Returns
    {project, timeline, source, items, skipped_items, rows, counts,
    thresholds, planned, refused, results, plan_sha, dry_run,
    ui_restore_problems, exit_status}.
    review: (trim_ranges(...), review_source result) computed before the lock;
    used only while the ranges still match the timeline."""
    from . import markers as mk, trimreview as tr
    pm, project, pin, tl, tl_name, tl_id, tl_fps, items, skipped = _trim_scan(
        resolve, project_name, timeline, source, project_id)
    if check_cancel:
        check_cancel()
    ranges = mk.ranges(items)
    if review is not None and review[0] == ranges:
        review = review[1]
    else:  # not precomputed, or the timeline moved since: review it now
        review = tr.review_source(source, words, ranges=ranges, audio=audio,
                                  **(review_opts or {}))
    existing = mk.existing_frames(tl)
    planned, refused = mk.plan(review["rows"], items, tl.GetStartFrame(), tl_fps, set(existing))
    shown = [{k: v for k, v in m.items() if k != "row"} for m in planned]
    sha = plan_sha("trim-markers", pin.unique_id, tl_id, sorted(existing), shown)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "fps": tl_fps,
                        "markers_before": len(existing)},
           "source": source,
           "items": [{k: it[k] for k in ("kind", "track", "start", "end", "src_start_s",
                                         "src_end_s")} for it in items],
           "skipped_items": skipped, "rows": len(review["rows"]),
           "counts": tr.counts(review["rows"]), "thresholds": review["thresholds"],
           "planned": shown,
           "refused": [{"frame": r["frame"], "reason": r["reason"], "kind": r["row"]["kind"],
                        "source_start": r["row"]["source_start"]} for r in refused],
           "results": [], "problems": [], "plan_sha": sha, "dry_run": dry_run,
           "ui_restore_problems": [], "exit_status": 0,
           "policy_warnings": snapshot.not_auto(tl_name, "the markers")}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the timeline, its markers or the "
                      "review differ); run the dry run again and review it")
    if out["policy_warnings"]:
        snapshot.timeline(project, tl)
    problems = []
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if not project.SetCurrentTimeline(tl) or _uid(project.GetCurrentTimeline()) != tl_id:
            raise api.WriteNotApplied(f"could not make '{tl_name}' current to mark it")
        before = mk.existing_frames(tl)
        if before != existing:
            raise Refused(f"the markers on '{tl_name}' changed since the plan; nothing was added.")
        out["results"] = mk.add(tl, planned, check=_check(pin, pm, check_cancel))
        after = mk.existing_frames(tl)
    changed = sorted(f for f in before if after.get(f) != before[f])
    extra = sorted(set(after) - set(before) - {m["frame"] for m in planned})
    if changed:
        problems.append(f"{len(changed)} marker(s) that were there before changed: frames "
                        f"{changed[:10]}")
    if extra:
        problems.append(f"{len(extra)} marker(s) appeared that were not planned: frames "
                        f"{extra[:10]}")
    out["problems"] = problems
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if problems or any(not r["ok"] for r in out["results"]) else 0
    return out
