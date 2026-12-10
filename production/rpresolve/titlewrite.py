"""
titlewrite: the work behind the MCP tool fusion_title. It puts a Fusion title (Text+ by
default) on a timeline at a frame with Timeline.InsertFusionTitleIntoTimeline, sets its
text and centre on the title's Text+ tool, and reads both back. Every other item of the
timeline is compared before and after: one that moved, appeared or went is reported.

Ported in part from samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md), file
src/server.py at commit 1cd70e4543062e90c0bba04710f67ca0a72b95c5 (timeline insert_fusion_title,
_fusion_set_text_plus, _fusion_find_text_tool, set_title_text):
- the title's text lives in the Text+ tool's StyledText input of the item's first Fusion
  comp, and reads back there; title keys through SetProperty are missing on some builds;
- the value is written with a bare SetInput, never inside Comp.Lock(): a value written
  under the lock reads back right and is ignored at render;
- the Text+ tool is found by its registry id (TextPlus).
The plan, guard, journal and read-back are this toolkit's.
"""

import re

from rpresolve import api, snapshot
from rpresolve.workflows import Refused, _frames_to_timecode, plan_sha

TEXT_TOOL = "TextPlus"


def _layout(tl):
    """{unique id: (kind, track, start, end)} of every item on the timeline."""
    out = {}
    for kind in ("video", "audio", "subtitle"):
        for t in range(1, int(tl.GetTrackCount(kind) or 0) + 1):
            for it in tl.GetItemListInTrack(kind, t) or []:
                out[it.GetUniqueId()] = (kind, t, it.GetStart(), it.GetEnd())
    return out


def _text_tool(item):
    comp = item.GetFusionCompByIndex(1) if int(item.GetFusionCompCount() or 0) else None
    tools = (comp.GetToolList(False, TEXT_TOOL) or {}) if comp else {}
    return next(iter(tools.values()), None)


def _point(v):
    """(x, y) from a Fusion point as the bridge returns it ({1: x, 2: y} or a list)."""
    try:
        return (float(v[1]), float(v[2])) if isinstance(v, dict) else (float(v[0]), float(v[1]))
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def fusion_title(resolve, project_name, timeline, text, frame=0, center=None, title="Text+",
                 dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """Insert the Fusion title `title` on `timeline` at `frame` (0-based from its start),
    set its Text+ StyledText to `text` and its Center to `center` ([x, y], 0 to 1, default
    the middle), and read back the item's start, the text and the centre. Resolve picks the
    track; the result names it. Returns {project, timeline, frame, title, text, center,
    item, moved, ok, detail, plan_sha, dry_run, exit_status}."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    policy = snapshot.not_auto(tl_name, "the title")
    start = int(tl.GetStartFrame() or 0)
    length = int(tl.GetEndFrame() or 0) - start
    if not 0 <= frame < length:
        raise Refused(f"'{tl_name}' is {length} frame(s) long; frame is from 0 to {length - 1}")
    if not text.strip():
        raise Refused("text is empty")
    x, y = (float(c) for c in (center or (0.5, 0.5)))
    raw_fps = str(api._safe_call(tl, "GetSetting", "timelineFrameRate") or "")
    m = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)", raw_fps)
    if not m:
        raise Refused(f"the frame rate of '{tl_name}' could not be read ({raw_fps!r}), so the "
                      "playhead cannot be placed")
    drop = (str(api._safe_call(tl, "GetSetting", "timelineDropFrameTimecode")) == "1"
            or "DF" in raw_fps.upper())
    tc = _frames_to_timecode(start + frame, float(m.group(1)), drop)
    before = _layout(tl)
    sha = plan_sha("fusion_title", pin.unique_id, tl_id, frame, title, text, [x, y],
                   sorted(before.items()))
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id}, "frame": frame,
           "timecode": tc, "title": title, "text": text, "center": [x, y], "item": None,
           "moved": [], "ok": False, "detail": None, "ui_restore_problems": [],
           "plan_sha": sha, "dry_run": dry_run, "exit_status": 0, "policy_warnings": policy}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the timeline or the title changed since the dry run; run it again")
    if policy:
        snapshot.timeline(project, tl)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if not project.SetCurrentTimeline(tl) or api._safe_call(
                api._safe_call(project, "GetCurrentTimeline"), "GetUniqueId") != tl_id:
            raise api.WriteNotApplied(f"could not make '{tl_name}' current for the title")
        if not tl.SetCurrentTimecode(tc) or tl.GetCurrentTimecode() != tc:
            raise api.WriteNotApplied(f"could not put the playhead of '{tl_name}' at {tc}")
        item = tl.InsertFusionTitleIntoTimeline(title)
        detail = []
        if not item:
            detail.append(f"InsertFusionTitleIntoTimeline('{title}') returned nothing")
        else:
            after = _layout(tl)
            uid = item.GetUniqueId()
            kind, track, a, b = after.get(uid, (None, None, item.GetStart(), item.GetEnd()))
            out["item"] = {"unique_id": uid, "name": item.GetName(), "track": track,
                           "start": a, "end": b}
            if a != start + frame:
                detail.append(f"the title starts at frame {a - start}, not {frame}")
            tool = _text_tool(item)
            if tool is None:
                detail.append(f"the title has no {TEXT_TOOL} tool to set")
            else:
                tool.SetInput("StyledText", text)  # bare, never under Comp.Lock()
                tool.SetInput("Center", {1: x, 2: y})
                if tool.GetInput("StyledText") != text:
                    detail.append("the text did not read back")
                got = _point(tool.GetInput("Center"))
                if got is None or abs(got[0] - x) > 1e-4 or abs(got[1] - y) > 1e-4:
                    detail.append(f"the centre read back as {got}")
            out["moved"] = [{"unique_id": k, "before": list(v), "after": list(after[k])
                             if k in after else None}
                            for k, v in before.items() if after.get(k) != v]
            out["moved"] += [{"unique_id": k, "before": None, "after": list(v)}
                             for k, v in after.items() if k not in before and k != uid]
            if out["moved"]:
                detail.append(f"{len(out['moved'])} other item(s) moved, appeared or went")
    out["ui_restore_problems"] = snap.problems
    out["ok"] = not detail
    out["detail"] = "; ".join(detail) or "placed, text and centre read back"
    out["exit_status"] = 0 if out["ok"] else 1
    return out
