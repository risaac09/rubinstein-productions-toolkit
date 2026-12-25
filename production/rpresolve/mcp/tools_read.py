"""
rpresolve.mcp.tools_read: tools that read the open Resolve project and
change nothing, not even the UI (no page or timeline switches).
"""

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from .. import api, audiostate, effects, grade, powergrade, render, resolve21, workflows
from . import __version__, journal
from .registry import READ, Tool
from .tools_offline import _abs

TOOLKIT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
STATUS_LOCK_WAIT = 5.0
READ_LOCK_WAIT = 10.0
AUTO_SUFFIX = " [auto]"
TRACK_TYPES = ("video", "audio", "subtitle")
TRANSFORM = ("ZoomX", "ZoomY", "Pan", "Tilt", "RotationAngle", "CropLeft", "CropRight",
             "CropTop", "CropBottom")
CLIP_PROPS = ("File Path", "Type", "Input Color Space", "Data Level", "Resolution", "FPS",
              "Frames", "Duration", "Video Codec", "Start TC")
RCM_KEYS = ("colorScienceMode", "colorSpaceTimeline", "colorSpaceOutput",
            "colorSpaceTimelineGamma", "colorSpaceOutputGamma")
RCM_OPTIONAL_KEYS = ("colorSpaceInput", "colorSpaceInputGamma",
                     "colorSpaceOutputToneMappingMethod", "colorSpaceOutputGamutMappingMethod",
                     "rcmPresetMode", "separateColorSpaceAndGamma",
                     "lutInterpolation", "3dLutInterpolation")


def _git(*args):
    try:
        out = subprocess.run(["git", "-C", TOOLKIT_DIR, *args], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             encoding="utf-8", timeout=10)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


LOADED_COMMIT = _git("rev-parse", "--short", "HEAD")  # once, at import: the commit this server runs
LOADED_SHA = _git("rev-parse", "HEAD")  # the same in full: --short grows as the repository does


def _mounts(volumes="/Volumes"):
    """One line per mounted media volume under /Volumes, or ["none"]. Names
    only, no stat of the volume's contents: a NAS that went to sleep must not
    hang resolve_status. The boot volume is a symlink there and is left out."""
    try:
        names = [n for n in sorted(os.listdir(volumes))
                 if not os.path.islink(os.path.join(volumes, n))]
    except OSError:
        names = []
    return [f"{n} mounted" for n in names] or ["none"]


def _server_info():
    commit = _git("rev-parse", "--short", "HEAD")
    status = _git("status", "--porcelain", "--untracked-files=no")
    info = {"version": __version__, "toolkit_path": os.path.dirname(TOOLKIT_DIR),
            "commit": commit, "loaded_commit": LOADED_COMMIT,
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(status) if status is not None else None,
            "python": sys.version.split()[0], "mounts": _mounts()}
    # Python read this code once at start, so a different commit on disk is code the server has not run.
    sha = _git("rev-parse", "HEAD")
    # None, not False, when git failed at either end: staleness cannot be judged.
    info["stale"] = (sha != LOADED_SHA) if sha and LOADED_SHA else None
    return info


SCRIPTING_CHANGELOG = ("/Library/Application Support/Blackmagic Design/DaVinci Resolve/"
                       "Developer/Scripting/CHANGELOG.md")
# What the toolkit's API knowledge was last audited against; update both after a scripting audit.
SCRIPTING_AUDITED_DATE, SCRIPTING_AUDITED_VERSION = "11 Dec 2026", "21.2.2"


def _scripting_info():
    """Blackmagic's scripting changelog date against the audit. A file read, never Resolve;
    `changed` is None when the file is missing or unparseable."""
    info = {"last_updated": None, "newest_version": None, "audited_date": SCRIPTING_AUDITED_DATE,
            "audited_version": SCRIPTING_AUDITED_VERSION, "changed": None}
    try:
        with open(SCRIPTING_CHANGELOG, encoding="utf-8") as f:
            text = f.read()
        date = re.search(r"^\*Last Updated:\s*(.+?)\s*\*\s*$", text, re.M)
        version = re.search(r"^##\s+(\S+)", text, re.M)
        info["last_updated"] = date and date.group(1)
        info["newest_version"] = version and version.group(1)
        def day(text):
            for fmt in ("%d %b %Y", "%d %B %Y"):
                try:
                    return datetime.datetime.strptime(text, fmt)
                except ValueError:
                    pass
            raise ValueError(text)
        if info["newest_version"] and info["newest_version"] != SCRIPTING_AUDITED_VERSION:
            info["changed"] = True  # a newer version heading stands whether or not the date reads
        else:
            info["changed"] = day(info["last_updated"]) > day(SCRIPTING_AUDITED_DATE)
    except (OSError, ValueError, TypeError):
        pass  # missing, unreadable or malformed: staleness cannot be judged
    return info


def _tools_available():
    def has(path):
        return os.access(path, os.X_OK)
    try:
        import numpy  # noqa: F401
        numpy_ok = True
    except ImportError:
        numpy_ok = False
    return {"ffmpeg": has("/opt/homebrew/bin/ffmpeg"), "ffprobe": has("/opt/homebrew/bin/ffprobe"),
            "exiftool": has("/usr/local/bin/exiftool"), "python3.14": has("/opt/homebrew/bin/python3.14"),
            "swiftc": bool(shutil.which("swiftc")), "numpy": numpy_ok}


def write_tools_hash():
    """sha256 of tools_write.py: stamped by the live harness, compared here."""
    p = os.path.join(os.path.dirname(os.path.realpath(__file__)), "tools_write.py")
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def live_pass_path():
    """The live harness's last-pass stamp, beside the write journal."""
    return os.path.join(os.path.dirname(journal.path()), "live-pass.json")


def live_pass():
    """The last pass of tests/live_mcp_sandbox.py (date, commit, passed, skipped,
    write_tools_sha256) with `stale` (the write tools changed since), or None."""
    try:
        with open(live_pass_path(), encoding="utf-8") as f:
            stamp = json.load(f)
    except (OSError, ValueError):
        return None
    stamp["stale"] = stamp.get("write_tools_sha256") != write_tools_hash()
    return stamp


def _live_pass_clause(stamp):
    if stamp is None:
        return f"; the live harness has no pass on record (no {live_pass_path()}): run it"
    skipped = stamp.get("skipped") or []
    return (f"; live harness passed {stamp.get('date')} at {stamp.get('commit')} "
            f"({len(stamp.get('passed') or [])} write tools run"
            + (f", {len(skipped)} never run live: {', '.join(skipped)}" if skipped else "") + ")"
            + ("; the write tools changed since that pass: run it again" if stamp["stale"] else ""))


def _rcm_settings(project):
    """Read back Resolve color-management settings; optional keys included when returned."""
    rcm = {k: _call(project, "GetSetting", k) for k in RCM_KEYS}
    for k in RCM_OPTIONAL_KEYS:
        val = _call(project, "GetSetting", k)
        if val not in (None, ""):
            rcm[k] = val
    return rcm


def resolve_status(args, ctx):
    """Server, Resolve and open-project state. Succeeds with Resolve closed."""
    out = {"summary": "", "server": _server_info(), "resolve": {"connected": False},
           "project": None, "tools": _tools_available(),
           "scripting": _scripting_info(), "live_pass": live_pass()}
    try:
        with api.ResolveLock(timeout=STATUS_LOCK_WAIT):
            resolve = ctx.session.get()
            out["resolve"] = {"connected": True, "product": resolve.GetProductName(),
                              "version": resolve.GetVersionString(),
                              "page": resolve.GetCurrentPage()}
            try:
                pm, project = api.current_project(resolve)
            except api.ProjectChanged as e:
                out["project"] = {"open": False, "error": str(e)}
            else:
                tl = project.GetCurrentTimeline()
                rcm = _rcm_settings(project)
                out["project"] = {
                    "open": True, "name": project.GetName(), "unique_id": project.GetUniqueId(),
                    "color_science_mode": rcm["colorScienceMode"],
                    "color_management": rcm,
                    "timeline_count": project.GetTimelineCount(),
                    "current_timeline": tl.GetName() if tl else None,
                    "render_jobs": len(project.GetRenderJobList() or []),
                    "rendering": bool(project.IsRenderingInProgress())}
    except api.ResolveBusy as e:
        out["resolve"] = {"connected": None, "busy": True, "error": str(e)}
    except api.ResolveAPIError as e:
        out["resolve"] = {"connected": False, "error": str(e)}
    r, p = out["resolve"], out["project"] or {}
    if r.get("connected"):
        out["summary"] = (f"Resolve {r['version']} connected; " +
                          (f"project '{p['name']}' open ({p['timeline_count']} timelines)"
                           if p.get("open") else "no project open"))
    elif r.get("busy"):
        out["summary"] = "Resolve is busy with another session"
    else:
        out["summary"] = "Resolve is not connected: " + r.get("error", "")
    if out["server"]["stale"] is None:
        out["summary"] += "; staleness cannot be judged (git could not read the loaded commit)"
    elif out["server"]["stale"]:
        out["summary"] += (f"; the server loaded {out['server']['loaded_commit']} but the checkout "
                           f"is at {out['server']['commit']}: restart it")
    if out["scripting"]["changed"]:
        out["summary"] += (f"; the Resolve scripting changelog ({out['scripting']['last_updated'] or 'undated'}, "
                           f"version {out['scripting']['newest_version']}) is "
                           f"newer than the toolkit's audit ({SCRIPTING_AUDITED_DATE})")
    elif out["scripting"]["last_updated"] and out["scripting"]["changed"] is None:
        out["summary"] += "; the scripting changelog date could not be read"
    if out["server"].get("dirty"):
        out["summary"] += "; the toolkit checkout has uncommitted changes"
    out["summary"] += _live_pass_clause(out["live_pass"])
    return out


def _call(obj, method, *args):
    return api._safe_call(obj, method, *args)


def _open_project(args, ctx):
    """(resolve, project) for the open project, checked against the optional
    project and project_id arguments. Reads never switch projects."""
    resolve, _pm, project = ctx.session.project()
    name, uid = project.GetName(), project.GetUniqueId()
    if args.get("project") and args["project"] != name:
        raise api.ProjectChanged(f"the open project is '{name}', not '{args['project']}'.")
    if args.get("project_id") and args["project_id"] != uid:
        raise api.ProjectChanged(f"the open project's unique id is {uid}, not {args['project_id']}.")
    return resolve, project


def _project_info(project):
    return {"name": project.GetName(), "unique_id": project.GetUniqueId()}


def _page(rows, args):
    offset, limit = args["offset"], args["limit"]
    page = rows[offset:offset + limit]
    nxt = offset + len(page)
    return {"total": len(rows), "offset": offset, "returned": len(page),
            "next_offset": nxt if nxt < len(rows) else None, "rows": page}


def _page_lazy(entries, args, build):
    """_page over cheap entries, building rows (the costly reads) for the page only."""
    page = _page(entries, args)
    page["rows"] = [build(e) for e in page["rows"]]
    return page


def _timelines(project):
    count = int(_call(project, "GetTimelineCount") or 0)
    return [(i, project.GetTimelineByIndex(i)) for i in range(1, count + 1)]


def _find_timeline(project, ref):
    """A timeline by unique id, else by exact name (refused when two share it)."""
    try:
        return api.find_timeline(project, ref)
    except api.ResolveAPIError as e:
        raise ValueError(f"{e} list_timelines shows them.") from None


# ---------------------------------------------------------------------------
# list_timelines
# ---------------------------------------------------------------------------

def list_timelines(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        current = _call(project.GetCurrentTimeline(), "GetUniqueId")
        needle = (args.get("name_contains") or "").lower()
        rows = []
        for i, tl in _timelines(project):
            name = _call(tl, "GetName") or ""
            if needle and needle not in name.lower():
                continue
            start, end = _call(tl, "GetStartFrame"), _call(tl, "GetEndFrame")
            uid = _call(tl, "GetUniqueId")
            rows.append({"index": i, "name": name, "unique_id": uid,
                         "fps": _call(tl, "GetSetting", "timelineFrameRate"),
                         "start_frame": start, "end_frame": end,
                         "frames": end - start if isinstance(start, int) and isinstance(end, int)
                         else None,
                         "tracks": {t: _call(tl, "GetTrackCount", t) for t in TRACK_TYPES},
                         "current": uid == current, "auto": name.endswith(AUTO_SUFFIX)})
        result = {"project": _project_info(project)}
    result.update(_page(rows, args))
    result["summary"] = (f"{result['total']} timeline(s) in '{result['project']['name']}'" +
                         (f" matching '{args['name_contains']}'" if needle else ""))
    return result


# ---------------------------------------------------------------------------
# timeline_items
# ---------------------------------------------------------------------------

def _media(mpi):
    if not mpi:
        return None
    props = _call(mpi, "GetClipProperty") or {}
    out = {"name": _call(mpi, "GetName"), "unique_id": _call(mpi, "GetUniqueId")}
    out.update({k: props.get(k) for k in ("File Path", "Input Color Space", "Data Level")})
    return out


def _own_pixels(project, tl):
    """(x, y) that turn Pan and Tilt, which Resolve answers in the current timeline's pixels
    (T27), into this timeline's own; (1, 1) when either size cannot be read."""
    current = _call(project, "GetCurrentTimeline")
    own, now = (workflows._timeline_size(project, t) for t in (tl, current))
    if current is None or not all(own) or not all(now):
        return 1, 1
    return own[0] / now[0], own[1] / now[1]


def _item_row(item, track_type, track, index, grades, clip=None, pixels=(1, 1)):
    row = {"track": track, "index": index, "name": _call(item, "GetName"),
           "start": _call(item, "GetStart"), "end": _call(item, "GetEnd"),
           "duration": _call(item, "GetDuration"),
           "left_offset": _call(item, "GetLeftOffset"),
           "source_start": _call(item, "GetSourceStartFrame"),
           "source_end": _call(item, "GetSourceEndFrame"),
           "enabled": _call(item, "GetClipEnabled"),
           "media": _media(_call(item, "GetMediaPoolItem"))}
    if track_type == "video":
        row["clip"] = clip  # apply_effect and vertical_apply number this way; None for a transition
        row["transform"] = {k: _call(item, "GetProperty", k) for k in TRANSFORM}
        for key, factor in zip(("Pan", "Tilt"), pixels):
            v = row["transform"].get(key)
            if factor != 1 and isinstance(v, (int, float)):
                row["transform"][key] = round(v * factor, 4)
        if grades:
            g = grade.read_grade(item)
            row["grade"] = {k: v for k, v in g.items() if k != "fingerprint"} if g else None
    return row


def timeline_items(args, ctx):
    kind = args["track_type"]
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        index, tl = _find_timeline(project, args["timeline"])
        tracks = int(_call(tl, "GetTrackCount", kind) or 0)
        wanted = [args["track"]] if args.get("track") else list(range(1, tracks + 1))
        if args.get("track") and args["track"] > tracks:
            raise ValueError(f"'{tl.GetName()}' has {tracks} {kind} track(s).")
        entries = []
        for t in wanted:
            clips = 0
            for n, item in enumerate(_call(tl, "GetItemListInTrack", kind, t) or [], 1):
                if api.is_clip(item):  # an item with no media pool clip has no clip number (T29)
                    clips += 1
                    entries.append((t, n, item, clips))
                else:
                    entries.append((t, n, item, None))

        pixels = _own_pixels(project, tl)

        def build(e):
            ctx.check_cancel()
            return _item_row(e[2], kind, e[0], e[1], args["grades"] and kind == "video", e[3],
                             pixels)
        page = _page_lazy(entries, args, build)
        result = {"project": _project_info(project),
                  "timeline": {"index": index, "name": tl.GetName(),
                               "unique_id": _call(tl, "GetUniqueId"),
                               "fps": _call(tl, "GetSetting", "timelineFrameRate"),
                               "start_frame": _call(tl, "GetStartFrame"),
                               "auto": tl.GetName().endswith(AUTO_SUFFIX)},
                  "track_type": kind, "tracks": tracks}
    result.update(page)
    result["summary"] = (f"{result['total']} {kind} item(s) on '{result['timeline']['name']}'"
                         f" across {len(wanted)} track(s)")
    result["note"] = ("start/end are timeline frames; source_start/source_end count in the "
                      "source clip's own frame rate. index is the raw track position, a dissolve "
                      "included; on a video track clip is the clip number apply_effect and "
                      "vertical_apply use (null for an item with no media pool clip). transform Pan and "
                      "Tilt are in this timeline's own pixels, as reframe_apply writes them.")
    return result


# ---------------------------------------------------------------------------
# item_effects
# ---------------------------------------------------------------------------

def item_effects(args, ctx):
    kind = args["track_type"]
    one = args.get("category")
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        resolve, project = _open_project(args, ctx)
        result = {"project": _project_info(project), "catalog": args["catalog"]}
        if args["catalog"]:
            needle = (args.get("name_contains") or "").lower()
            rows = [e for e in effects.catalog(resolve, kind)
                    if one in (None, e["category"]) and needle in str(e["name"] or "").lower()]
            result.update(_page(rows, args))
            result["summary"] = (f"{result['total']} effect(s) Resolve offers for a {kind} item" +
                                 (f" matching '{args['name_contains']}'" if needle else "") +
                                 (f" in {one}" if one else ""))
            return result
        if not args.get("timeline"):
            raise ValueError("pass timeline (its items' effects), or catalog true (the effects "
                             "Resolve offers).")
        index, tl = _find_timeline(project, args["timeline"])
        tracks = int(_call(tl, "GetTrackCount", kind) or 0)
        if args["track"] > tracks:
            raise ValueError(f"'{tl.GetName()}' has {tracks} {kind} track(s).")
        entries = list(enumerate(_call(tl, "GetItemListInTrack", kind, args["track"]) or [], 1))

        def build(e):
            ctx.check_cancel()
            return {"index": e[0], "name": _call(e[1], "GetName"),
                    "effects": effects.read_effects(e[1], [one] if one else effects.CATEGORIES)}
        result.update(_page_lazy(entries, args, build))
        result["timeline"] = {"index": index, "name": tl.GetName(),
                              "unique_id": _call(tl, "GetUniqueId"), "track": args["track"],
                              "auto": tl.GetName().endswith(AUTO_SUFFIX)}
        result["track_type"] = kind
    lists = [v for r in result["rows"] for v in r["effects"].values()]
    unread = sum(v is None for v in lists)
    result["summary"] = (f"{result['total']} {kind} item(s) on '{tl.GetName()}' "
                         f"{kind[0].upper()}{args['track']}; {sum(len(v or []) for v in lists)} "
                         f"effect(s) on the {result['returned']} returned" +
                         (f"; {unread} LIST(S) NOT READ (null: GetEffects answered no list, so "
                          "the item may carry effects)" if unread else ""))
    return result


# ---------------------------------------------------------------------------
# media_pool
# ---------------------------------------------------------------------------

def _folder_at(root, path):
    parts = [p for p in (path or "").split("/") if p]
    if parts and parts[0] == root.GetName():
        parts = parts[1:]
    folder, walked = root, [root.GetName()]
    for part in parts:
        subs = [f for f in _call(folder, "GetSubFolderList") or [] if f.GetName() == part]
        if not subs:
            names = [f.GetName() for f in _call(folder, "GetSubFolderList") or []]
            raise ValueError(f"no folder '{part}' in '{'/'.join(walked)}'; it has "
                             f"{', '.join(names) or 'no subfolders'}.")
        folder = subs[0]
        walked.append(part)
    return folder, "/".join(walked)


TREE_MAX_FOLDERS = 300


def _tree(folder, depth, budget=None):
    """The folder and its subfolders to `depth` levels, breadth-limited to
    TREE_MAX_FOLDERS nodes in all; a node whose children were cut off
    carries "children_omitted": True."""
    budget = budget if budget is not None else [TREE_MAX_FOLDERS - 1]
    subs = _call(folder, "GetSubFolderList") or []
    node = {"name": folder.GetName(), "clips": len(_call(folder, "GetClipList") or []),
            "subfolders": len(subs)}
    if depth > 0 and subs:
        if budget[0] < len(subs):
            node["children_omitted"] = True
        else:
            budget[0] -= len(subs)
            node["children"] = [_tree(f, depth - 1, budget) for f in subs]
    return node


def _omitted(node):
    return node.get("children_omitted") or any(_omitted(c) for c in node.get("children", ()))


def _clip_row(clip):
    props = _call(clip, "GetClipProperty") or {}
    row = {"name": _call(clip, "GetName"), "unique_id": _call(clip, "GetUniqueId")}
    row.update({k: props.get(k) for k in CLIP_PROPS})
    return row


def media_pool(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        root = project.GetMediaPool().GetRootFolder()
        folder, path = _folder_at(root, args.get("folder"))
        result = {"project": _project_info(project), "folder": path,
                  "tree": _tree(folder, args["depth"])}
        if _omitted(result["tree"]):
            result["tree_note"] = (f"the tree stops at {TREE_MAX_FOLDERS} folders; nodes marked "
                                   "children_omitted have more. Ask for a subfolder, or less "
                                   "depth.")
        clips = (_call(folder, "GetClipList") or []) if args["clips"] else []

        def build(clip):
            ctx.check_cancel()
            return _clip_row(clip)
        page = _page_lazy(clips, args, build)
    result.update(page)
    result["summary"] = (f"'{path}': {result['tree']['clips']} clip(s), "
                         f"{result['tree']['subfolders']} subfolder(s)")
    return result


# ---------------------------------------------------------------------------
# render_queue_status
# ---------------------------------------------------------------------------

def render_queue_status(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        jobs = render.list_jobs(project)
        fmt = _call(project, "GetCurrentRenderFormatAndCodec") or {}
        result = {"project": _project_info(project),
                  "rendering": bool(_call(project, "IsRenderingInProgress")),
                  "deliver": {"format": fmt.get("format"), "codec": fmt.get("codec")}}
    result.update(_page(jobs, args))
    states = {}
    for j in jobs:
        states[j.get("JobStatus") or "unknown"] = states.get(j.get("JobStatus") or "unknown", 0) + 1
    result["summary"] = (f"{len(jobs)} render job(s)" +
                         (": " + ", ".join(f"{n} {k}" for k, n in sorted(states.items()))
                          if jobs else "") + ("; rendering now" if result["rendering"] else ""))
    return result


# ---------------------------------------------------------------------------
# job_status
# ---------------------------------------------------------------------------

def job_status(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        rows = [resolve21.read_job(project, k) for k in args.get("kinds") or resolve21.JOB_CALLS]
        result = {"project": _project_info(project), "rows": rows}

    def said(s):
        pct = s.get("CompletionPercentage")
        return s["JobStatus"] + (f" {pct}%" if pct is not None else "")
    unread = [r for r in rows if r["status"] is None]
    result["summary"] = "; ".join(
        [f"{r['kind']}: {said(r['status'])}" for r in rows if r["status"]] +
        ([f"{len(unread)} NOT READ (null: a job may be running): " +
          "; ".join(r["reason"] for r in unread)] if unread else []))
    return result


# ---------------------------------------------------------------------------
# audio_state
# ---------------------------------------------------------------------------

def audio_state(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        if args.get("timeline"):
            _index, tl = _find_timeline(project, args["timeline"])
        else:
            tl = _call(project, "GetCurrentTimeline")
            if not tl:
                raise ValueError("no current timeline; pass timeline.")
        state = audiostate.read(project, tl)
        result = {"project": _project_info(project), **state}
    n_jobs = len((state.get("render") or {}).get("jobs") or [])
    result["summary"] = (f"audio_state '{state['timeline']}': {len(state['tracks'])} audio track(s), "
                         f"{len(state['items'])} item(s), {n_jobs} queued job(s)")
    return result


# ---------------------------------------------------------------------------
# list_still_albums
# ---------------------------------------------------------------------------

def list_still_albums(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        _resolve, project = _open_project(args, ctx)
        gallery = _call(project, "GetGallery")
        if not gallery:
            raise ValueError("the project has no gallery the API can read.")
        name = args.get("album")
        rows = [r for r in powergrade.read_albums(gallery, labels=bool(name))
                if not name or r["name"] == name]
        if name and not rows:
            raise ValueError(f"no still or PowerGrade album is named '{name}'.")
        current = _call(gallery, "GetAlbumName", _call(gallery, "GetCurrentStillAlbum"))
        result = {"project": _project_info(project), "current_album": current}
    result.update(_page([{k: v for k, v in r.items() if k != "album" and (name or k != "labels")}
                         for r in rows], args))
    unread = sum(r["stills"] is None for r in rows)
    result["summary"] = (
        f"{sum(r['kind'] == 'still' for r in rows)} still and "
        f"{sum(r['kind'] == 'powergrade' for r in rows)} PowerGrade album(s)" +
        (f" named '{name}'" if name else f"; the current one is '{current}'") +
        (f"; {unread} NOT READ (stills null: the album may hold stills)" if unread else ""))
    return result


# ---------------------------------------------------------------------------
# validate_dctl
# ---------------------------------------------------------------------------

DCTL_MAX_BYTES = 1000000
NOT_A_DCTL = "this is not a dctl"  # the control text: a working ValidateDCTL reports an error


def _dctl_error(resolve, source):
    """Resolve.ValidateDCTL's answer: its error text, or None. Raises ResolveAPIError when
    the build lacks the call, it raised, or it answered something the stub does not name, so
    that None is only ever an answer (api._safe_call gives None for all of these)."""
    check = getattr(resolve, "ValidateDCTL", None)
    if check is None:
        raise api.ResolveAPIError("this Resolve has no ValidateDCTL (new in 21.2); the DCTL "
                                  "was NOT checked")
    try:
        got = check(source)
    except Exception as e:
        raise api.ResolveAPIError(f"ValidateDCTL failed ({type(e).__name__}: {e}); the DCTL "
                                  "was NOT checked")
    if got is not None and not (isinstance(got, str) and got.strip()):
        raise api.ResolveAPIError(f"ValidateDCTL answered {got!r}, which is neither an error "
                                  "text nor None; whether the DCTL is valid is unknown")
    return got


def validate_dctl(args, ctx):
    path = _abs(args["path"], "path")
    if not path.lower().endswith(".dctl"):
        raise ValueError("path must be a .dctl file (an encrypted .dctle holds no source text).")
    if not os.path.isfile(path):
        raise ValueError(f"path {path} is not a file.")
    with open(path, "rb") as f:
        raw = f.read(DCTL_MAX_BYTES + 1)
    if len(raw) > DCTL_MAX_BYTES:
        raise ValueError(f"{path} is over {DCTL_MAX_BYTES} bytes; not read as a DCTL.")
    try:
        source = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"{path} is not UTF-8 text ({e}).") from None
    if not source.strip():
        raise ValueError(f"{path} is empty.")
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        resolve = ctx.session.get()
        error = _dctl_error(resolve, source)
        # None is also what a lost Resolve gives to every call, so None counts as valid only
        # while the same call still reports an error for a text that is no DCTL.
        if error is None and _dctl_error(resolve, NOT_A_DCTL) is None:
            raise api.ResolveAPIError("ValidateDCTL reports no error for a text that is not a "
                                      "DCTL either, so its answer proves nothing; whether the "
                                      "DCTL is valid is unknown")
    return {"path": path, "bytes": len(raw), "valid": error is None, "error": error,
            "summary": (f"{os.path.basename(path)}: " +
                        ("valid, ValidateDCTL reports no error" if error is None else
                         f"NOT VALID: {error}"))}


def list_extras_packages(args, ctx):
    with api.ResolveLock(timeout=READ_LOCK_WAIT):
        rows = resolve21.read_extras(ctx.session.get())
    parts = []
    for status in dict.fromkeys(r["status"] for r in rows):
        held = [r for r in rows if r["status"] == status]
        parts.append(f"{len(held)} {status} (" + ", ".join(
            r["name"] + (f", {resolve21.size_text(r['download_bytes'])} to download"
                         if status == "notInstalled" else f", progress {r['progress']}"
                         if status != "installed" else "") for r in held) + ")")
    return {"total": len(rows), "rows": rows,
            "summary": f"{len(rows)} Extras package(s): " + ("; ".join(parts) or "none")}


def register(registry):
    registry.add(Tool(
        "resolve_status",
        "Report server commit, Resolve reachability, open project (name, unique id, RCM settings, "
        "timelines, render queue), helper tools, scripting audit and live pass. Works with Resolve "
        "closed. Call first before any write tool.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        resolve_status, title="Resolve status", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "server": {"type": "object"},
            "resolve": {"type": "object"}, "project": {"type": ["object", "null"]},
            "tools": {"type": "object"}, "scripting": {"type": "object"},
            "live_pass": {"type": ["object", "null"]}},
            "required": ["summary", "server", "resolve"]}))

    project_props = {
        "project": {"type": "string", "description": "Open project name (refused if another is open)."},
        "project_id": {"type": "string", "description": "Open project unique id."}}
    paging = lambda default: {  # noqa: E731
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": default}}

    def obj(props, required=()):
        return {"type": "object", "properties": {**project_props, **props},
                "required": list(required), "additionalProperties": False}

    registry.add(Tool(
        "list_timelines",
        "List open project timelines (index, name, unique_id, fps, frames, tracks, current, auto). "
        "Read-only; changes nothing.",
        obj({"name_contains": {"type": "string", "description": "Filter by substring."},
             **paging(100)}),
        list_timelines, title="List timelines", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "total", "rows"]}))
    registry.add(Tool(
        "timeline_items",
        "List items on a timeline's tracks: timeline/source frames, media, input colour space, "
        "transform and video grade. Reads without switching the current timeline.",
        obj({"timeline": {"type": "string", "description": "Timeline name or unique id."},
             "track_type": {"type": "string", "enum": list(TRACK_TYPES), "default": "video"},
             "track": {"type": "integer", "minimum": 1, "description": "Track index (default: all)."},
             "grades": {"type": "boolean", "default": True, "description": "Include video grades."},
             **paging(100)}, ["timeline"]),
        timeline_items, title="Timeline items", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "timeline": {"type": "object"}, "track_type": {"type": "string"},
            "tracks": {"type": "integer"}, "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "timeline", "rows"]}))
    registry.add(Tool(
        "item_effects",
        "List the effects on the items of one track of a timeline, per category (fusion, ofx, "
        "audio): id, name, enabled and 1-based index (Resolve 21.2 TimelineItem.GetEffects "
        "and the Effect class). A category is null where GetEffects answered no list (not "
        "read), and [] where the item has none. With catalog true, list the effects Resolve "
        "offers (Resolve.GetEffectsList for track_type) instead, filtered by name_contains and "
        "category; an id is a path such as 'Resolve FX/Resolve FX Color/Dehaze'. Read-only; "
        "item_effect_set changes them.",
        obj({"timeline": {"type": "string",
                          "description": "Timeline name or unique id (not needed with catalog)."},
             "track_type": {"type": "string", "enum": ["video", "audio"], "default": "video"},
             "track": {"type": "integer", "minimum": 1, "default": 1},
             "catalog": {"type": "boolean", "default": False,
                         "description": "List what Resolve offers in place of the items' effects."},
             "name_contains": {"type": "string",
                               "description": "Catalog only: substring of the name, any case."},
             "category": {"type": "string", "enum": list(effects.CATEGORIES)},
             **paging(100)}),
        item_effects, title="Item effects", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "catalog": {"type": "boolean"}, "timeline": {"type": "object"},
            "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "catalog", "total", "rows"]}))
    registry.add(Tool(
        "media_pool",
        "Read media pool folder tree and clips (path, type, input colour space, resolution, fps, "
        "duration, codec). Read-only; never changes the selected bin.",
        obj({"folder": {"type": "string", "description": "Folder path from root (default: root)."},
             "depth": {"type": "integer", "minimum": 0, "maximum": 6, "default": 2},
             "clips": {"type": "boolean", "default": True},
             **paging(100)}),
        media_pool, title="Media pool", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "folder": {"type": "string"}, "tree": {"type": "object"},
            "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "folder", "tree", "rows"]}))
    registry.add(Tool(
        "render_queue_status",
        "Read the open project's render queue jobs, status, rendering flag, and Deliver format/codec. "
        "Read-only.",
        obj({**paging(50)}),
        render_queue_status, title="Render queue status", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "rendering": {"type": "boolean"}, "deliver": {"type": "object"},
            "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "rendering", "rows"]}))
    registry.add(Tool(
        "job_status",
        "Report the jobs Resolve runs on after a call returned, one row per kind: status is "
        "Resolve's own answer (JobStatus such as Inactive, Analyzing or Complete, with "
        "CompletionPercentage, EstimatedTimeRemaining, Error and the rest when given). status "
        "is null with a reason where it was not read, and a job may be running then. Resolve "
        "names no clip or timeline, and Complete may be an earlier job's. Render queue jobs "
        "are in render_queue_status. Read-only. Ran on 21.2.2 on 2026-12-25 with no job under "
        "way: every kind read Inactive.",
        obj({"kinds": {"type": "array", "minItems": 1, "uniqueItems": True,
                       "items": {"type": "string", "enum": list(resolve21.JOB_CALLS)},
                       "description": "Default: every kind."}}),
        job_status, title="Background job status", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "rows": {"type": "array"}},
            "required": ["summary", "project", "rows"]}))
    registry.add(Tool(
        "audio_state",
        "Read a timeline's audio state from Resolve: audio tracks, items, Audio* properties, "
        "Voice Isolation, audio mapping, Deliver format/codec, queued jobs' audio fields, "
        "loudness-meter settings, and what the API cannot read. Read-only.",
        obj({"timeline": {"type": "string",
                          "description": "Timeline name or unique id (default: current timeline)."}}),
        audio_state, title="Timeline audio state", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "timeline": {"type": ["string", "null"]}, "tracks": {"type": "array"},
            "items": {"type": "array"}, "render": {"type": "object"},
            "loudness_settings": {"type": "object"}, "unreadable": {"type": "array"},
            "notes": {"type": "array"}},
            "required": ["summary", "project", "timeline", "tracks", "unreadable"]}))
    registry.add(Tool(
        "list_still_albums",
        "List the Gallery's still albums and PowerGrade albums (kind, name, how many stills) "
        "and the current album's name; with album, only the albums of that name, with their "
        "stills' labels in order. stills is null where an album was not read. PowerGrade "
        "albums are shared by every project. Read-only; still_albums changes still albums. "
        "Ran on 21.2.2 on 2026-12-25.",
        obj({"album": {"type": "string", "minLength": 1,
                       "description": "An album's exact name: list its stills' labels."},
             **paging(100)}),
        list_still_albums, title="List still albums", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "project": {"type": "object"},
            "current_album": {"type": ["string", "null"]},
            "total": {"type": "integer"}, "rows": {"type": "array"}},
            "required": ["summary", "project", "current_album", "total", "rows"]}))
    registry.add(Tool(
        "list_extras_packages",
        "List the Extras packages Resolve offers on this computer (Resolve.GetExtrasPackages): the "
        "optional downloads, mostly AI models, that some functions need. Each has its name, status "
        "(Resolve's word: installed, downloading, installing or notInstalled), progress from 0 to "
        "1 of the phase the status names, download_bytes, installed_bytes and description. Fails, "
        "and never says none, when the list cannot be read. They are the application's, so no "
        "project is needed. Read-only. Ran on 21.2.2 on 2026-12-25.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        list_extras_packages, title="List Extras packages", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "total": {"type": "integer"},
            "rows": {"type": "array"}}, "required": ["summary", "total", "rows"]}))
    registry.add(Tool(
        "validate_dctl",
        "Check the source text of one .dctl file with Resolve.ValidateDCTL (Resolve 21.2): "
        "valid true, or false with Resolve's error text. Fails, and never says valid, when "
        "the call is missing, fails, or reports no error for a text that is no DCTL. Only the "
        "text is sent, so an #include may not be found. Resolve 21.2.2 said of a function with "
        "its whole body on one line that it has no return value: put the return on a line of its "
        "own before trusting that error. Read-only; needs Resolve running and no project.",
        {"type": "object", "properties": {
            "path": {"type": "string", "minLength": 1,
                     "description": f"Absolute .dctl path, up to {DCTL_MAX_BYTES} bytes."}},
         "required": ["path"], "additionalProperties": False},
        validate_dctl, title="Validate a DCTL", annotations=READ,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "path": {"type": "string"},
            "bytes": {"type": "integer"}, "valid": {"type": "boolean"},
            "error": {"type": ["string", "null"]}},
            "required": ["summary", "path", "valid", "error"]}))
