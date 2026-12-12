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

from .. import api, grade, render, workflows
from . import __version__, journal
from .registry import READ, Tool

TOOLKIT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
STATUS_LOCK_WAIT = 5.0
READ_LOCK_WAIT = 10.0
AUTO_SUFFIX = " [auto]"
TRACK_TYPES = ("video", "audio", "subtitle")
TRANSFORM = ("ZoomX", "ZoomY", "Pan", "Tilt", "RotationAngle", "CropLeft", "CropRight",
             "CropTop", "CropBottom")
CLIP_PROPS = ("File Path", "Type", "Input Color Space", "Data Level", "Resolution", "FPS",
              "Frames", "Duration", "Video Codec", "Start TC")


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
SCRIPTING_AUDITED_DATE, SCRIPTING_AUDITED_VERSION = "27 Nov 2026", "21.2.1"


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
                out["project"] = {
                    "open": True, "name": project.GetName(), "unique_id": project.GetUniqueId(),
                    "color_science_mode": project.GetSetting("colorScienceMode"),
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


def register(registry):
    registry.add(Tool(
        "resolve_status",
        "Report this server's toolkit commit, whether DaVinci Resolve is running and "
        "reachable, and the open project's name, unique id, colour science, timeline count, "
        "current timeline and render queue, plus which helper tools are installed. Works with "
        "Resolve closed. Call it first: every write tool must name the open project exactly.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        resolve_status, title="Resolve status", annotations=READ))

    project_props = {
        "project": {"type": "string",
                    "description": "The open project's name; refused if another is open."},
        "project_id": {"type": "string", "description": "The open project's unique id."}}
    paging = lambda default: {  # noqa: E731
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": default}}

    def obj(props, required=()):
        return {"type": "object", "properties": {**project_props, **props},
                "required": list(required), "additionalProperties": False}

    registry.add(Tool(
        "list_timelines",
        "List the open project's timelines: index, name, unique id, frame rate, start and "
        "end frames, track counts, which is current, and which are ' [auto]' (made by these "
        "tools). Changes nothing, not even the current timeline.",
        obj({"name_contains": {"type": "string",
                               "description": "Only timelines whose name contains this."},
             **paging(100)}),
        list_timelines, title="List timelines", annotations=READ))
    registry.add(Tool(
        "timeline_items",
        "The items on one timeline's tracks: timeline and source frames, media file, input "
        "colour space and data level, and for video the transform (zoom, pan, crop) and the "
        "grade (version, colour group, nodes with labels, LUTs and tools). index is the raw "
        "track position, a dissolve included; a video row's clip is the clip number "
        "apply_effect and vertical_apply count by (null for a dissolve). Reads a timeline "
        "without making it current.",
        obj({"timeline": {"type": "string", "description": "Timeline name or unique id."},
             "track_type": {"type": "string", "enum": list(TRACK_TYPES), "default": "video"},
             "track": {"type": "integer", "minimum": 1,
                       "description": "Only this track (default: all)."},
             "grades": {"type": "boolean", "default": True,
                        "description": "Read each video item's grade."},
             **paging(100)}, ["timeline"]),
        timeline_items, title="Timeline items", annotations=READ))
    registry.add(Tool(
        "media_pool",
        "The open project's media pool: the folder tree from a folder (with clip counts) and "
        "that folder's clips with file path, type, input colour space, data level, "
        "resolution, frame rate, duration and codec. Changes nothing, not even the "
        "selected bin.",
        obj({"folder": {"type": "string",
                        "description": "Folder path from the root, e.g. 'Source/Panasonic "
                        "DC-GH7' (default: the root)."},
             "depth": {"type": "integer", "minimum": 0, "maximum": 6, "default": 2,
                       "description": "Levels of subfolders to show."},
             "clips": {"type": "boolean", "default": True,
                       "description": "List the folder's own clips."},
             **paging(100)}),
        media_pool, title="Media pool", annotations=READ))
    registry.add(Tool(
        "render_queue_status",
        "The open project's render queue: every job's settings and status (queued, "
        "rendering, complete, failed, with percentage and error), whether a render is "
        "running, and the Deliver page's current format and codec. Changes nothing.",
        obj({**paging(50)}),
        render_queue_status, title="Render queue status", annotations=READ))
