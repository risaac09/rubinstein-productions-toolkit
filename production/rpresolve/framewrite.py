"""
framewrite: the work behind the MCP tool export_frame. Timeline.ExportFrame (new in Resolve
21.2) writes one frame of a timeline, or a region of it, to an image file. Without `compare`
nothing in the project changes; the current timeline, page and the timeline's own playhead
are read before and put back after.

With `compare` it writes an off and on pair for a before and after sheet: the frame as it
is, then the same frame with the named colour nodes (Graph.SetNodeEnabled) or the one item
effect (Effect.SetIsEnabled) switched off, and then each is switched back on and read back,
also when the second export fails. That changes the project for a moment, so it is a write:
it keeps gradewrite's snapshot, UI restore and leak check. ExportFrame showed a node toggle
at once on Resolve Studio 21.2.2 on 2026-12-25; an effect toggle is not run live, and it is
made with the timeline current (T69). A pair that comes out identical is refused, and its
files are removed.

Ported in part from samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md), file
src/server.py at commit 1cd70e4543062e90c0bba04710f67ca0a72b95c5 (timeline_frame,
_playhead_frame_export): a still capture is a read of the picture, not an edit, so the
playhead and the current timeline are restored and the restore is checked; the file is
checked on disk, never taken on the call's word. That code exports through
ExportCurrentFrameAsStill; this one uses the newer Timeline.ExportFrame, which takes a
frame offset and a region of interest and does not need the playhead moved.
"""

import filecmp
import os

from rpresolve import api, effects, gradewrite, paths, snapshot
from rpresolve.workflows import Refused, _media_id, plan_sha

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


def _switches(item, n, compare):
    """What `compare` names on item n, as (rows, flip, sig). rows are the colour nodes
    [{what, node, label, enabled}] or the one effect [{what, category, index, id, name,
    enabled}]; flip(item, row, on) switches one and answers whether it then reads as asked
    (the read decides, whatever the setter answered or raised); sig is what a leak would
    change on another item."""
    nodes, effect = compare.get("nodes"), compare.get("effect")
    if bool(nodes) == bool(effect):
        raise Refused("compare names colour nodes (nodes, each an index or a label) or one "
                      "item effect (effect, with category and index), one of the two")
    if nodes:
        found = [gradewrite._node(item, n, *((x, None) if isinstance(x, int) else (None, x)))
                 for x in nodes]
        at = {i: g["nodes"][i - 1] for g, i in found}
        rows = [{"what": f"node {i}", "node": i, "label": at[i]["label"],
                 "enabled": at[i]["enabled"]} for i in sorted(at)]
        return rows, (lambda it, r, on: gradewrite._node_write(
            it, "SetNodeEnabled", r["node"], on, "enabled", on)[0]), gradewrite._node_sig
    row = effects._select(item, n, effect["category"], None, effect["index"])[0][1]

    def flip(it, r, on):
        for e, x in effects._live(it, r["category"]) or []:
            if (x["index"], x["id"]) == (r["index"], r["id"]):
                api._safe_call(e, "SetIsEnabled", on)
        return any((x["index"], x["id"], x["enabled"]) == (r["index"], r["id"], on)
                   for _, x in effects._live(it, r["category"]) or [])

    return [{"what": f"{row['category']} effect {row['index']}", **row}], flip, effects._sig


def _shot(tl, frame, opts, path):
    """One ExportFrame to `path`, the file checked on disk: (Resolve's answer, the problem
    or None)."""
    res = tl.ExportFrame(frame, {**opts, "filePath": path}) or {}
    if res.get("success") and os.path.isfile(path) and os.path.getsize(path) > 0:
        return res, None
    return res, res.get("error") or f"ExportFrame wrote no {os.path.basename(path)}"


def _back_on(flip, it, row):
    """Whether the node or effect reads as on after switching it back on."""
    try:
        return flip(it, row, True)
    except Exception:  # a read that fails is not on; it must not stop the other switches
        return False


def _same_picture(a, b):
    """(whether two image files hold the same picture, whether pixels were compared). The
    same bytes are the same picture. Pixels are compared where Pillow is installed and
    decodes both files; the MCP server itself needs only the standard library."""
    if filecmp.cmp(a, b, shallow=False):
        return True, False
    try:
        from PIL import Image
        with Image.open(a) as x, Image.open(b) as y:
            return (x.size, x.mode, x.tobytes()) == (y.size, y.mode, y.tobytes()), True
    except Exception:
        # shortcut: without Pillow, or on a file it cannot decode, only bytes are compared;
        # decode another way if a live run shows pairs that differ in metadata alone.
        return False, False


def export_frame(resolve, project_name, timeline, path, frame=0, roi=None, max_dimension=None,
                 quality=None, compare=None, dry_run=False, project_id=None, check_cancel=None,
                 expect_sha=None):
    """Write frame `frame` (0-based from the timeline's start) of `timeline` to `path` (an
    absolute .jpg, .png or .tif that does not exist yet, outside any git tree and iCloud),
    optionally only the region `roi` and capped to max_dimension pixels on the long edge.
    Returns {project, timeline, frame, path, options, written, width, height,
    ui_restore_problems, plan_sha, dry_run, exit_status}.

    With `compare` ({item, track (default 1), and nodes or effect}) it writes two files
    instead, `path` with .on and .off before the extension: the frame as it is, then with
    the named nodes or the effect of that item switched off, and then each is switched back
    on and read back. One already off is left alone and stays off in both pictures. The
    result also carries paths, compare, results, leaks, warnings, pixels_compared and, for
    a pair refused as identical, identical. Refused before anything is written: a frame
    outside the item, a state the build cannot read, nothing that is on. After a failed
    export or an identical pair no file is kept."""
    track = int((compare or {}).get("track") or 1)
    if compare:
        pm, project, pin, tl, all_items = gradewrite._open(
            resolve, project_name, project_id, timeline, track, [compare["item"]],
            "the off and on pair")
    else:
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
    stem, as_given = os.path.splitext(path)
    pair = {k: f"{stem}.{k}{as_given}" for k in ("on", "off")} if compare else {}
    for p in list(pair.values()) or [path]:
        if os.path.exists(p):
            raise Refused(f"{p} exists; a frame is never written over a file")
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
    plan = []
    if compare:
        n = compare["item"]
        item = all_items[n - 1]
        start = int(tl.GetStartFrame() or 0)
        first, last = int(item.GetStart()) - start, int(item.GetEnd()) - 1 - start
        if not first <= frame <= last:
            raise Refused(f"frame {frame} is outside item {n} (frames {first} to {last}); "
                          "switching its nodes or effect would not show there")
        rows, flip, sig = _switches(item, n, compare)
        unread = [r["what"] for r in rows if not isinstance(r["enabled"], bool)]
        if unread:
            raise Refused(f"item {n}: this build does not read whether {', '.join(unread)} "
                          "is enabled, so it could not be put back as it was")
        todo = [r for r in rows if r["enabled"]]
        if not todo:
            raise Refused(f"item {n}: {', '.join(r['what'] for r in rows)} is already off; "
                          "there is nothing to compare")
        plan = [[track, n, item.GetName(), rows]]
    sha = plan_sha("export_frame", pin.unique_id, tl_id, frame, path, opts, *plan)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id}, "frame": frame, "path": path,
           "options": {k: v for k, v in opts.items() if k not in ("outputType", "filePath")},
           "written": False, "width": None, "height": None, "ui_restore_problems": [],
           "plan_sha": sha, "dry_run": dry_run, "exit_status": 0, "policy_warnings": []}
    if compare:
        out["timeline"]["track"] = track
        out.update(
            paths=pair, results=[], leaks=[],
            compare={"track": track, "item": {"index": n, "name": item.GetName()},
                     "switches": rows},
            warnings=[f"{r['what']} of item {n} is already off and stays off in both pictures"
                      for r in rows if not r["enabled"]],
            policy_warnings=snapshot.not_auto(tl_name, "the switch off and back on"))
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    pin.check(pm)
    playhead = api._safe_call(tl, "GetCurrentTimecode")

    def one(it, _target):
        done, res, error = [], {}, None
        try:
            res, error = _shot(tl, frame, opts, pair["on"])
            for r in ([] if error else todo):
                done.append(r)  # before the call: a switch that did not read back may have landed
                if not flip(it, r, False):
                    error = f"{r['what']} did not read back as off"
                    break
            if not error:
                error = _shot(tl, frame, opts, pair["off"])[1]
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:  # each one back as it was, also after a failed export, and read back
            stuck = [r["what"] for r in done if not _back_on(flip, it, r)]
        if not error:
            same, out["pixels_compared"] = _same_picture(pair["on"], pair["off"])
            if same:
                out["identical"] = True
                error = ("the on and off pictures are identical: the preview was stale, or "
                         f"{', '.join(r['what'] for r in todo)} does nothing at frame {frame}")
        out["written"] = not error
        out["width"], out["height"] = res.get("width"), res.get("height")
        if error:
            for p in pair.values():  # this run's own files: half a pair or an identical one
                if os.path.isfile(p):
                    os.remove(p)
            error += "; no file was kept"
        if stuck:
            error = (f"{error}; " if error else "") + (
                f"COULD NOT SWITCH {', '.join(stuck)} of item {n} BACK ON: it does not read "
                "back as on, switch it on in Resolve")
        if error:
            out["error"] = error
        return not error, error or "on and off written; each switch put back and read back"

    if compare:
        gradewrite._write(resolve, project, pm, pin, tl, all_items,
                          [{"index": n, "name": item.GetName(), "media_id": _media_id(item)}],
                          out, check_cancel, out["policy_warnings"], one, sig=sig,
                          current=bool(compare.get("effect")))
    else:
        snap = api.UISnapshot(resolve, project)
        with snap:
            res = tl.ExportFrame(frame, opts) or {}
        out["ui_restore_problems"] = snap.problems
        out["written"] = bool(res.get("success")) and os.path.isfile(path) and \
            os.path.getsize(path) > 0
        out["width"], out["height"] = res.get("width"), res.get("height")
        if not out["written"]:
            out["error"] = res.get("error") or "ExportFrame wrote no file"
        out["exit_status"] = 0 if out["written"] else 1
    # The UI snapshot puts back the current timeline's playhead; this one is the target's.
    if playhead and api._safe_call(tl, "GetCurrentTimecode") != playhead and \
            not api._safe_call(tl, "SetCurrentTimecode", playhead):
        out["ui_restore_problems"].append(
            f"could not put the playhead of '{tl_name}' back to {playhead}")
    if out["ui_restore_problems"]:
        out["exit_status"] = 1
    return out
