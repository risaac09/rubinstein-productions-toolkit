"""
rpresolve.camerabins: sort the clips of one media pool bin into a bin per
camera, <parent>/<camera>, from each clip's camera metadata.

Ported from DaVinci Resolve 21.2.1's own SKILLS.md, "Create a media pool bin
for each camera from clip metadata" (Blackmagic Design), behind this toolkit's
guard. What the recipe taught and this keeps:
- GetMetadata(key) answers '' for a key the clip never set, and plain
  QuickTime and consumer files carry no camera metadata at all. Where the key
  is empty, the camera comes from detect on the clip's own file (the camera
  column ingest bins by), and only then is the clip unknown.
- AddSubFolder is not idempotent: it adds a second bin of the same name. A bin
  is looked up before it is made, and two same-named bins are refused, never
  guessed between.
- MoveClips moves; it does not copy. A clip leaves its bin, keeps its identity,
  and every timeline that uses it is unchanged.
Unlike the recipe this imports nothing (ingest does that), leaves stills alone (detect
reads video only), and is additive:
bins are made where missing, never deleted or renamed, and an emptied bin is
kept. Clips already in a sub-bin of the source bin are not touched; timelines,
compound clips and other clips with no file are left where they are, and so is
sound with no picture. A real run that moves exports the project as a .drp
first (snapshot.project), puts the undo record (each clip's bin before) in the
journal, and reads every move back.
"""

import os

from . import api, snapshot
from . import detect as rpdetect
from .ingest import SKIP_PROFILES, camera_bin, norm_path
from .workflows import Refused, _check, _find_bin, plan_sha

DEFAULT_KEY = "Camera Type"


def _detect_cameras(paths, detect_paths):
    """{normalised path: (camera, note)} from detect for the files given."""
    if not paths:
        return {}
    rows, _ = detect_paths(paths)
    out = {}
    for row in rows:
        if row.get("profile") in SKIP_PROFILES:
            out[norm_path(row["path"])] = ("", "detect: " + SKIP_PROFILES[row["profile"]])
        else:
            out[norm_path(row["path"])] = (" ".join((row.get("camera") or "").split()), "")
    return out


def camera_bins(resolve, project_name, folder="", parent="Source", key=DEFAULT_KEY,
                use_detect=True, dry_run=True, project_id=None, check_cancel=None,
                expect_sha=None, exists=os.path.exists, detect_paths=None, before_write=None):
    """Plan, and unless dry_run make, a bin per camera under root/<parent> and move
    the clips of `folder` (a bin path, '' for the root) into them. Returns
    {project, dry_run, plan_sha, folder, parent, results, bins, counts, problems,
    undo, exit_status}: 0 every clip moved or already placed, 2 a clip was left
    (offline with no camera metadata, or detect said derived, proxy or corrupt),
    1 a move failed. Each move is listed in policy_warnings."""
    detect_paths = detect_paths or rpdetect.detect_paths
    if not parent or "/" in parent or parent != parent.strip():
        raise Refused("parent must be one bin name with no slash and no outer spaces")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    pool, root = api.media_pool_root(project)
    source = _find_bin(root, folder) if folder else root
    where = folder or "Master"

    plan, probe = [], []
    for clip in source.GetClipList() or []:
        e = {"id": clip.GetUniqueId(), "name": clip.GetName(), "camera": "", "from": "",
             "bin": "", "result": "planned", "reason": ""}
        path = clip.GetClipProperty("File Path") or ""
        kind = str(clip.GetClipProperty("Type") or "")
        if not path:
            e.update(result="skipped", reason=f"not a file-backed clip ({kind or 'no type'})")
        elif kind.lower() == "audio":
            e.update(result="skipped", reason="sound with no picture stays where it is")
        elif kind and "video" not in kind.lower():
            e.update(result="skipped", reason=f"a {kind} clip, not video; detect reads video only")
        else:
            value = clip.GetMetadata(key) if key else ""
            value = " ".join(value.split()) if isinstance(value, str) else ""
            if value:
                e.update(camera=value, **{"from": f"metadata '{key}'"})
            elif not use_detect:
                e["from"] = "none"
            elif not exists(path):
                e.update(result="offline", reason=f"no '{key}' metadata and the file is missing, "
                         "so detect cannot read it")
            else:
                e["path"] = path
                probe.append(path)
        plan.append(e)
    found = _detect_cameras(probe, detect_paths) if probe else {}
    for e in plan:
        path = e.pop("path", None)
        if path is None:
            continue
        camera, note = found.get(norm_path(path), ("", ""))
        if note:
            e.update(result="left", reason=note)
        else:
            e.update(camera=camera, **{"from": "detect" if camera else "none"})

    if [f.GetName() for f in root.GetSubFolderList() or []].count(parent) > 1:
        raise Refused(f"the root has more than one bin named '{parent}'; rename one in Resolve")
    top = next((f for f in root.GetSubFolderList() or [] if f.GetName() == parent), None)
    have = [f.GetName() for f in (top.GetSubFolderList() or [])] if top else []
    for e in plan:
        if e["result"] != "planned":
            continue
        e["bin"] = f"{parent}/{camera_bin(e['camera'])}"
        child = camera_bin(e["camera"])
        if have.count(child) > 1:
            raise Refused(f"'{parent}' has more than one bin named '{child}'; rename one in Resolve")
        if e["bin"] == folder:
            e["result"] = "already there"
    moving = [e for e in plan if e["result"] == "planned"]
    bins = {}
    for e in moving:
        bins.setdefault(e["bin"], []).append(e["name"])
    new = sorted(b for b in bins if b.split("/", 1)[1] not in have)
    sha = plan_sha("camera_bins", pin.unique_id, where, parent, key, use_detect,
                   [[e["id"], e["name"], e["camera"], e["from"], e["bin"], e["result"]] for e in plan])
    undo = [{"id": e["id"], "name": e["name"], "bin_before": where, "bin_after": e["bin"]}
            for e in moving]
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "dry_run": dry_run,
           "plan_sha": sha, "folder": where, "parent": parent, "key": key,
           "would_create": new, "created": [], "undo": undo, "moved": [], "problems": [],
           "policy_warnings": [f"{len(moving)} clip(s) move out of '{where}' into camera bins "
                               f"under '{parent}'; their timelines do not change"] if moving else []}
    if not dry_run:
        if expect_sha != sha:
            raise Refused("the plan changed since the dry run (the bin's clips or their "
                          "metadata differ); run the dry run again and review it")
        check = _check(pin, pm, check_cancel)
        if moving:
            snapshot.project(pm, project)
            if before_write:
                before_write(undo)  # where each clip was is on record before the first move
        try:
            for name in sorted(bins):
                check()
                existed = top is not None and name.split("/", 1)[1] in have
                target = _ensure(pool, root, name.split("/"))
                if not existed:
                    out["created"].append(name)
                group = [e for e in moving if e["bin"] == name]
                clips = [c for c in source.GetClipList() or []
                         if c.GetUniqueId() in {e["id"] for e in group}]
                ok = len(clips) == len(group) and pool.MoveClips(clips, target)
                there = {c.GetUniqueId() for c in target.GetClipList() or []}
                still = {c.GetUniqueId() for c in source.GetClipList() or []}
                for e in group:
                    if e["id"] in there and e["id"] not in still:
                        e["result"] = "moved"
                        out["moved"].append({"id": e["id"], "name": e["name"], "bin": name})
                    else:
                        e["result"] = ("FAILED: MoveClips returned false" if not ok else
                                       "FAILED: read back, the clip is not in its new bin")
                        out["problems"].append(f"{e['name']}: {e['result']}")
                top = top or next((f for f in root.GetSubFolderList() or []
                                   if f.GetName() == parent), None)
                have = [f.GetName() for f in (top.GetSubFolderList() or [])] if top else []
        except BaseException as stop:
            stop.moved = list(out["moved"])
            if out["moved"]:
                stop.args = (f"{stop.args[0] if stop.args else stop} ({len(out['moved'])} clip(s) "
                             "already moved; the journal lists them)",) + tuple(stop.args[1:])
            raise
    out["results"] = plan
    out["bins"] = {b: len(n) for b, n in sorted(bins.items())}
    counts = {}
    for e in plan:
        k = e["result"].split(":")[0]
        counts[k] = counts.get(k, 0) + 1
    out["counts"] = counts
    failed = any(e["result"].startswith("FAILED") for e in plan)
    left = any(e["result"] in ("offline", "left") for e in plan)
    out["exit_status"] = 1 if failed else (2 if left else 0)
    return out


def _ensure(pool, root, parts):
    """The bin root/parts..., made where missing (AddSubFolder makes a duplicate, so
    look first)."""
    current = root
    for part in parts:
        match = next((f for f in current.GetSubFolderList() or [] if f.GetName() == part), None)
        if match is None:
            match = pool.AddSubFolder(current, part)
            if not match:
                raise api.WriteNotApplied(f"could not create bin '{'/'.join(parts)}'")
        current = match
    return current
