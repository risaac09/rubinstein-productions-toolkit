"""
attributes: what a timeline item carries beside its grade, behind the MCP tool
output_blanking: the black bars of a timeline or of single items, with Timeline and
TimelineItem.SetOutputBlanking and GetOutputBlanking and the item's
SetUseTimelineForOutputBlanking and GetUseTimelineForOutputBlanking (Resolve 21.1).

None of these calls is run live. Two things follow the stub and are guarded here, since they
decide what a value means:
- The stub calls each value "blanking in pixels" of its side, so the four are read as the
  width of four bars. The Resolve window may count Bottom and Right from the top left corner
  instead. A reading that does not fit as four bars is refused, before any write.
- An item that follows its timeline answers an empty dict. That is a state of its own here,
  apart from a reading that failed (None), which refuses the write.

The writes keep gradewrite's plan, snapshot, UI restore and leak check, with the blanking
compared as well as the grade.
"""

from rpresolve import api, gradewrite, snapshot
from rpresolve.workflows import Refused, _media_id, _timeline_size, plan_sha

SIDES = ("Top", "Bottom", "Left", "Right")
BLANKING_ACTIONS = ("set_timeline", "set_items", "follow_timeline")
FOLLOWS = {"uses_timeline": True, "own": {}}  # an item that uses its timeline's blanking


def read_blanking(obj):
    """{Top, Bottom, Left, Right} as a timeline or an item answers it, {} for the empty dict
    of an item that uses its timeline's, None when it was not read (the call is missing or
    failed, or a side is missing or no number)."""
    got = api._safe_call(obj, "GetOutputBlanking")
    if not isinstance(got, dict):
        return None
    if got and any(isinstance(got.get(s), bool) or not isinstance(got.get(s), (int, float))
                   for s in SIDES):
        return None
    return {s: got[s] for s in SIDES} if got else {}


def item_blanking(item):
    """{uses_timeline, own}: the flag (None when not read) and read_blanking."""
    flag = api._safe_call(item, "GetUseTimelineForOutputBlanking")
    return {"uses_timeline": flag if isinstance(flag, bool) else None,
            "own": read_blanking(item)}


def _fits(blanking, size):
    """Whether the four bars leave a picture inside `size` (an item's empty dict does)."""
    top, bottom, left, right = (blanking.get(s, 0) for s in SIDES)
    return (min(top, bottom, left, right) >= 0
            and left + right < size[0] and top + bottom < size[1])


def _known(name, blanking, size):
    """Refused where the blanking `name` has now does not fit as four bars."""
    if not _fits(blanking, size):
        raise Refused(f"{name} now reads {blanking}, which leaves no picture as four bars in "
                      f"{size[0]}x{size[1]}: this build may count Bottom and Right from the top "
                      "left corner, so what a value would do is not known; set it on screen")


def output_blanking(resolve, project_name, timeline, action, items=None, blanking=None,
                    track=1, dry_run=False, project_id=None, check_cancel=None,
                    expect_sha=None):
    """One of: set_timeline (the timeline's blanking becomes `blanking`), set_items (each named
    item of one video track gets `blanking` of its own and stops using the timeline's),
    follow_timeline (each named item uses the timeline's again). `blanking` is {Top, Bottom,
    Left, Right}, the pixels of each bar, 0 for none; all four are needed. Each write is read
    back through a fresh read, and that read decides ok; the call's own answer is `returned`.
    An item whose own blanking does not read back is put back to the timeline's when it used
    that before. Refused: bars that leave no picture in the timeline's resolution, a blanking
    now that does not fit as bars, a state that cannot be read. A timeline or item already in
    the asked state writes nothing."""
    if action not in BLANKING_ACTIONS:
        raise Refused(f"action must be one of {', '.join(BLANKING_ACTIONS)}")
    if (blanking is None) != (action == "follow_timeline"):
        raise Refused(f"{action} takes " + ("no blanking" if blanking else
                                            "blanking: top, bottom, left and right"))
    if bool(items) == (action == "set_timeline"):
        raise Refused(f"{action} takes " + ("no items; set_items gives items their own" if items
                                            else "items: the raw track positions"))
    if action == "set_timeline":
        pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
        _, tl = api.find_timeline(project, timeline)
        all_items = []
    else:
        pm, project, pin, tl, all_items = gradewrite._open(
            resolve, project_name, project_id, timeline, track, list(items), "output blanking")
    size = _timeline_size(project, tl)
    if None in size:
        raise Refused(f"the resolution of '{tl.GetName()}' could not be read, so the bars "
                      "cannot be checked against it")
    if blanking and not _fits(blanking, size):
        raise Refused(f"{blanking} leaves no picture in the {size[0]}x{size[1]} of "
                      f"'{tl.GetName()}'")
    now_tl = read_blanking(tl)
    if not now_tl:
        raise Refused(f"the output blanking of '{tl.GetName()}' could not be read "
                      "(GetOutputBlanking answered no four sides), so no change to it can be "
                      "planned or read back")
    _known(f"'{tl.GetName()}'", now_tl, size)
    policy = snapshot.not_auto(tl.GetName(), "the output blanking")
    goal = FOLLOWS if action == "follow_timeline" else {"uses_timeline": False, "own": blanking}
    targets, unchanged = [], []
    if action == "set_timeline":
        (unchanged if now_tl == blanking else targets).append(
            {"name": tl.GetName(), "current": now_tl})
    for n in sorted(items or []):
        it = all_items[n - 1]
        now = item_blanking(it)
        if None in now.values():
            raise Refused(f"item {n}: this build does not read its output blanking "
                          f"({now}; None was not read, an empty dict is an item that uses the "
                          "timeline's), so no change to it can be planned or read back")
        _known(f"item {n}", now["own"], size)
        (unchanged if now == goal else targets).append(
            {"index": n, "name": it.GetName(), "media_id": _media_id(it), "current": now})
    sha = plan_sha("output_blanking", pin.unique_id, tl.GetUniqueId(), track, action, blanking,
                   size, now_tl, [(t.get("index"), t["name"], t["current"]) for t in targets])
    out = gradewrite._out(pin, tl, track, targets, unchanged, [], sha, dry_run, policy)
    out.update(action=action, blanking=blanking, resolution=list(size), timeline_blanking=now_tl)
    if action == "set_timeline":
        out["timeline"] = {"name": tl.GetName(), "unique_id": tl.GetUniqueId()}
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    if action == "set_timeline":
        return _set_timeline(resolve, project, pm, pin, tl, blanking, now_tl, out, policy)

    def one(it, t):
        now = item_blanking(it)
        if now != t["current"]:
            return False, {"read_back": now, "returned": None, "not_written":
                           f"with '{tl.GetName()}' current the item's blanking reads "
                           "differently from the plan, so nothing was changed; make the "
                           "timeline current and run the dry run again"}
        said = {}
        try:
            if action == "follow_timeline" or now["uses_timeline"]:
                said["SetUseTimelineForOutputBlanking"] = it.SetUseTimelineForOutputBlanking(
                    action == "follow_timeline")
            if action == "set_items":
                said["SetOutputBlanking"] = it.SetOutputBlanking(dict(blanking))
        except Exception as e:
            said["error"] = f"{type(e).__name__}: {e}"
        back = item_blanking(it)
        ok, detail = back == goal, {"read_back": back, "returned": said}
        if not ok and action == "set_items" and now["uses_timeline"] and back != now:
            api._safe_call(it, "SetUseTimelineForOutputBlanking", True)
            detail["put_back"] = item_blanking(it) == now
        if read_blanking(tl) != now_tl:
            ok, detail["timeline_changed_to"] = False, read_blanking(tl)
        return ok, detail

    return gradewrite._write(resolve, project, pm, pin, tl, all_items, targets, out,
                             check_cancel, policy, one, current=True,
                             sig=lambda it: (gradewrite._sig(it), item_blanking(it)))


def _set_timeline(resolve, project, pm, pin, tl, blanking, now, out, policy):
    """output_blanking's set_timeline: the write, its read-back, and what else could change:
    the blanking of every other timeline and of every video item of this one."""
    if policy:
        snapshot.timeline(project, tl)
    watched = [(f"'{t.GetName()}'", t, read_blanking) for t in
               (project.GetTimelineByIndex(i)
                for i in range(1, int(project.GetTimelineCount() or 0) + 1))
               if t.GetUniqueId() != tl.GetUniqueId()]
    watched += [(f"{tl.GetName()} V{k} #{n}", it, item_blanking)
                for k in range(1, int(tl.GetTrackCount("video") or 0) + 1)
                for n, it in enumerate(tl.GetItemListInTrack("video", k) or [], 1)]
    before = [read(x) for _, x, read in watched]
    snap = api.UISnapshot(resolve, project)
    with snap, api.timeline_current(resolve, project, tl):
        if read_blanking(tl) != now:
            raise Refused(f"the blanking of '{tl.GetName()}' reads differently with it current, "
                          "so nothing was changed; make it current and run the dry run again")
        pin.check(pm)
        try:
            said = tl.SetOutputBlanking(dict(blanking))
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back = read_blanking(tl)
    out["results"] = [{"name": tl.GetName(), "ok": back == blanking,
                       "detail": {"read_back": back, "returned": said}}]
    out["leaks"] = [label for (label, x, read), b in zip(watched, before) if read(x) != b]
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if back != blanking or out["leaks"] else 0
    return out
