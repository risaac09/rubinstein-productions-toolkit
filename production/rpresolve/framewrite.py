"""
framewrite: the work behind the MCP tool export_frame. Timeline.ExportFrame (new in Resolve
21.2) writes one frame of a timeline, or a region of it, to an image file. Nothing in the
project changes; the current timeline, page and the timeline's own playhead are read before
and put back after.

Ported in part from samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md), file
src/server.py at commit 1cd70e4543062e90c0bba04710f67ca0a72b95c5 (timeline_frame,
_playhead_frame_export): a still capture is a read of the picture, not an edit, so the
playhead and the current timeline are restored and the restore is checked; the file is
checked on disk, never taken on the call's word. That code exports through
ExportCurrentFrameAsStill; this one uses the newer Timeline.ExportFrame, which takes a
frame offset and a region of interest and does not need the playhead moved.
"""

import os

from rpresolve import api, paths, snapshot
from rpresolve.workflows import Refused, plan_sha

FORMATS = (".jpg", ".jpeg", ".png", ".tif", ".tiff")
ROI_FORMATS = (".jpg", ".jpeg", ".png")  # the stub: a region only for jpg and png


def _roi(roi):
    """ExportFrame's roiX, roiY, roiWidth, roiHeight from {x, y, width, height} fractions."""
    x, y, w, h = (float(roi[k]) for k in ("x", "y", "width", "height"))
    if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1):
        raise Refused("roi x and y are from 0 to under 1, width and height above 0 to 1, as "
                      "fractions of the frame")
    if x + w > 1 + 1e-9 or y + h > 1 + 1e-9:
        raise Refused("the roi runs past the frame (x + width or y + height above 1)")
    return {"roiX": x, "roiY": y, "roiWidth": w, "roiHeight": h}


def export_frame(resolve, project_name, timeline, path, frame=0, roi=None, max_dimension=None,
                 quality=None, dry_run=False, project_id=None, expect_sha=None):
    """Write frame `frame` (0-based from the timeline's start) of `timeline` to `path` (an
    absolute .jpg, .png or .tif that does not exist yet, outside any git tree and iCloud),
    optionally only the region `roi` and capped to max_dimension pixels on the long edge.
    Returns {project, timeline, frame, path, options, written, width, height,
    ui_restore_problems, plan_sha, dry_run, exit_status}."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    length = int(tl.GetEndFrame() or 0) - int(tl.GetStartFrame() or 0)
    if not 0 <= frame < length:
        raise Refused(f"'{tl_name}' is {length} frame(s) long; frame is from 0 to {length - 1}")
    path = os.path.expanduser(path)
    ext = os.path.splitext(path)[1].lower()
    if not os.path.isabs(path) or ext not in FORMATS:
        raise Refused(f"path must be an absolute {', '.join(FORMATS)} file")
    if os.path.exists(path):
        raise Refused(f"{path} exists; a frame is never written over a file")
    problem = (snapshot._folder_problem(os.path.dirname(path))
               or paths.out_problem(path))
    if problem:
        raise Refused(problem)
    opts = {"outputType": "file", "filePath": path}
    if roi:
        if ext not in ROI_FORMATS:
            raise Refused("a region (roi) is exported only to .jpg or .png")
        opts.update(_roi(roi))
    if max_dimension:
        opts["maxDimension"] = int(max_dimension)
    if quality and ext in (".jpg", ".jpeg"):
        opts["quality"] = int(quality)
    sha = plan_sha("export_frame", pin.unique_id, tl_id, frame, path, opts)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id}, "frame": frame, "path": path,
           "options": {k: v for k, v in opts.items() if k not in ("outputType", "filePath")},
           "written": False, "width": None, "height": None, "ui_restore_problems": [],
           "plan_sha": sha, "dry_run": dry_run, "exit_status": 0, "policy_warnings": []}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    pin.check(pm)
    playhead = api._safe_call(tl, "GetCurrentTimecode")
    snap = api.UISnapshot(resolve, project)
    with snap:
        res = tl.ExportFrame(frame, opts) or {}
    # The UI snapshot puts back the current timeline's playhead; this one is the target's.
    if playhead and api._safe_call(tl, "GetCurrentTimecode") != playhead and \
            not api._safe_call(tl, "SetCurrentTimecode", playhead):
        snap.problems.append(f"could not put the playhead of '{tl_name}' back to {playhead}")
    out["ui_restore_problems"] = snap.problems
    out["written"] = bool(res.get("success")) and os.path.isfile(path) and \
        os.path.getsize(path) > 0
    out["width"], out["height"] = res.get("width"), res.get("height")
    if not out["written"]:
        out["error"] = res.get("error") or "ExportFrame wrote no file"
    out["exit_status"] = 0 if out["written"] and not snap.problems else 1
    return out
