"""
attributes: what a timeline item carries beside its grade, behind the MCP tools
output_blanking and copy_attributes.

output_blanking sets the black bars of a timeline or of single items, with Timeline and
TimelineItem.SetOutputBlanking and GetOutputBlanking and the item's
SetUseTimelineForOutputBlanking and GetUseTimelineForOutputBlanking (Resolve 21.1).

None of these calls is run live. Two things follow the stub and are guarded here, since they
decide what a value means:
- The stub calls each value "blanking in pixels" of its side, so the four are read as the
  width of four bars. The Resolve window may count Bottom and Right from the top left corner
  instead. A reading that does not fit as four bars is refused, before any write.
- An item that follows its timeline answers an empty dict. That is a state of its own here,
  apart from a reading that failed (None), which refuses the write.

copy_attributes is the Edit page's Paste Attributes, TimelineItem.CopyAttributes (21.1.2; its
changelog entry says "on Edit and Cut pages", so one of the two is opened for the call). It is
not run live. What the scripting API can read of each attribute is in read_attributes, and
what such a read leaves out is in COVERS; the result keeps what was confirmed, what read the
same before and what could not be read apart. Left out: LEFT_OUT.

The writes keep gradewrite's plan, snapshot, UI restore and leak check, with the blanking or
the attributes compared as well as the grade.
"""

import math

from rpresolve import api, effects, grade, gradewrite, snapshot
from rpresolve.workflows import Refused, _media_id, _timeline_size, plan_sha

SIDES = ("Top", "Bottom", "Left", "Right")
BLANKING_ACTIONS = ("set_timeline", "set_items", "follow_timeline")
FOLLOWS = {"uses_timeline": True, "own": {}}  # an item that uses its timeline's blanking

# copy_attributes: the names of the 21.2 stub's CopyAttributesOptions it takes. These are read
# with GetProperties, name -> the TimelineItemProperties keys:
PROPERTIES = {
    "compositionMode": ("CompositeMode",), "opacity": ("Opacity",), "position": ("Pan", "Tilt"),
    "rotationAngle": ("RotationAngle",), "anchorPoint": ("AnchorPointX", "AnchorPointY"),
    "pitch": ("Pitch",), "yaw": ("Yaw",), "scaleX": ("ZoomX",), "scaleY": ("ZoomY",),
    "cropLeft": ("CropLeft",), "cropRight": ("CropRight",), "cropTop": ("CropTop",),
    "cropBottom": ("CropBottom",), "cropSoftness": ("CropSoftness",),
    "retainImagePosition": ("CropRetain",), "flipV": ("FlipY",), "flipH": ("FlipX",),
    "retimeProcess": ("RetimeProcess",), "motionEstimation": ("MotionEstimation",)}
# ... and what a read back of each attribute covers, the others by calls of their own.
COVERS = {**dict.fromkeys(PROPERTIES, "the value; not its keyframes"),
          "clipColor": "all of it", "flags": "all of it", "markers": "all of it",
          "retimeEffect": "the speed in percent; not a speed curve",
          "videoPlugins": "the ofx effects' ids and on or off; not their settings",
          "fusionEffects": "the fusion effects' ids and on or off; not their settings",
          "colorCorrection": "each node's label, LUT, tool names, on or off and CDL; not its "
                             "curves, windows, tracks or other settings"}
WHOLE = {"clipColor", "flags", "markers"}  # a match here is a match in full
# Attributes a paste may replace or add to; the stub does not say which.
LISTS = ("flags", "markers", "videoPlugins", "fusionEffects")
_GROUP = "a group name stands for several attributes; name each one"
_AUDIO = "audio attributes are not on a video item, where this tool works"
LEFT_OUT = {
    "allClipAttributes": _GROUP, "allVideoAttributes": _GROUP, "allZoomAttributes": _GROUP,
    "allCropAttributes": _GROUP, "allFlipAttributes": _GROUP, "allAudioAttributes": _GROUP,
    "audioVolume": _AUDIO, "audioPlugins": _AUDIO, "audioEqualizer": _AUDIO,
    "rippleSequence": "it moves other clips",
    "keyframeTiming": "it is a setting; Resolve's default, maintain, is used"}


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


def read_attributes(item):
    """{attribute: what the API reads of it, None where it was not read} for every name in
    COVERS, plus `versionAndGroup`, the grade version and colour group, which no paste is
    asked to change."""
    props = api._safe_call(item, "GetProperties")
    props = props if isinstance(props, dict) else {}
    out = {name: [props[k] for k in keys] if all(props.get(k) is not None for k in keys)
           else None for name, keys in PROPERTIES.items()}
    color, flags = api._safe_call(item, "GetClipColor"), api._safe_call(item, "GetFlagList")
    markers, speed = api._safe_call(item, "GetMarkers"), api._safe_call(item, "GetSpeed")
    out["clipColor"] = color if isinstance(color, str) else None
    out["flags"] = sorted(flags) if isinstance(flags, (list, tuple)) else None
    out["markers"] = ({str(k): v for k, v in markers.items()} if isinstance(markers, dict)
                      else None)
    out["retimeEffect"] = speed.get("Percentage") if isinstance(speed, dict) else None
    fx = {c: rows and [[r["id"], r["enabled"]] for r in rows]
          for c, rows in effects.read_effects(item, ("ofx", "fusion")).items()}
    fx = {c: None if any(i is None for i, _ in rows or []) else rows for c, rows in fx.items()}
    out["videoPlugins"], out["fusionEffects"] = fx["ofx"], fx["fusion"]
    if fx["fusion"] == [] and api._safe_call(item, "GetFusionCompCount"):
        out["fusionEffects"] = None  # it has a comp that GetEffects does not list
    g = grade.read_grade(item)
    out["colorCorrection"] = g and {
        "graph": g["fingerprint"],
        "cdl": [gradewrite.read_cdl(item, n) for n in range(1, g["num_nodes"] + 1)]}
    out["versionAndGroup"] = g and [g["version"], g["color_group"]]
    return out


def _same(name, a, b):
    if name == "colorCorrection" and a and b:
        return a["graph"] == b["graph"] and all(
            x == y or gradewrite.same_cdl(x, y) for x, y in zip(a["cdl"], b["cdl"]))
    if name in PROPERTIES and a and b:  # stored at single precision, as api says
        return all(x == y or (isinstance(x, (int, float)) and isinstance(y, (int, float))
                              and math.isclose(x, y, rel_tol=api.FLOAT32_REL_TOLERANCE,
                                               abs_tol=api.NUMERIC_TOLERANCE))
                   for x, y in zip(a, b))
    return a == b


def _added(name, before, source, back):
    """Whether `back` is what the target had plus the source's, for a LISTS attribute."""
    if name not in LISTS or before is None:
        return False
    if name == "markers":
        return back == {**before, **source}
    if name == "flags":
        return back == sorted({*before, *source})
    return sorted(map(repr, back)) == sorted(map(repr, before + source))


def _judge(asked, source, before, back):
    """The detail of one paste: each asked attribute under confirmed (it reads as the source's
    and did not before), already_matched (it read so before too, so the read cannot tell),
    unread or differs; added_to names the confirmed ones that joined what was there; and
    also_changed is what nobody asked for."""
    d = {"confirmed": [], "already_matched": [], "unread": [], "differs": {}, "added_to": []}
    for a in asked:
        if source[a] is None or back[a] is None:
            d["unread"].append(a)
            continue
        same = _same(a, source[a], back[a])
        if not same and not _added(a, before[a], source[a], back[a]):
            d["differs"][a] = {"source": source[a], "read_back": back[a]}
        elif before[a] is not None and _same(a, before[a], back[a]):
            d["already_matched"].append(a)
        else:
            d["confirmed"].append(a)
            if not same:
                d["added_to"].append(a)
    d["also_changed"] = [a for a in back if a not in asked and None not in (before[a], back[a])
                         and not _same(a, before[a], back[a])]
    return d


def _layout(tl):
    """{place: (name, start, end)} of every item on every track of the timeline."""
    return {f"{tl.GetName()} {kind} {t} #{n} (its place or length)":
            (it.GetName(), it.GetStart(), it.GetEnd())
            for kind in ("video", "audio", "subtitle")
            for t in range(1, int(tl.GetTrackCount(kind) or 0) + 1)
            for n, it in enumerate(tl.GetItemListInTrack(kind, t) or [], 1)}


def _paste_warnings(n, name, asked, now, grade_default):
    out = []
    for a, kind in (("videoPlugins", "ofx"), ("fusionEffects", "fusion")):
        if a in asked and now[a]:
            out.append(f"#{n} {name}: it carries {len(now[a])} {kind} effect(s) already "
                       f"({', '.join(str(i) for i, _ in now[a])}); whether {a} replaces them "
                       "or adds to them is not known, so a second run may add copies")
    for a in ("flags", "markers"):
        if a in asked and now[a]:
            out.append(f"#{n} {name}: its {len(now[a])} {a} may be replaced or added to "
                       "(current keeps them)")
    if "colorCorrection" in asked and not grade_default:
        out.append(f"#{n} {name}: its grade ({len(now['colorCorrection']['graph'])} node(s)) "
                   "is replaced")
    return out


def copy_attributes(resolve, project_name, timeline, source, targets, attributes, track=1,
                    source_track=None, dry_run=False, project_id=None, check_cancel=None,
                    expect_sha=None):
    """Paste the named attributes (COVERS) of item `source` on video track `source_track`
    (default `track`) onto items `targets` of video track `track` of the same timeline, one
    TimelineItem.CopyAttributes call per target, with that timeline current on the Edit or Cut
    page. Every attribute is read before and after from the target and compared with the
    source's: see _judge for the detail. An item is ok when nothing reads differently from the
    source, nothing else on it changed, and, where some attribute could not be read or read
    the same before, the call answered True as well. An item of any track that moved or
    changed length is a leak.

    Refused: no attribute or a name not in COVERS (LEFT_OUT says why), the source among the
    targets, a videoPlugins or fusionEffects the source has none of, a LISTS attribute that
    cannot be read on the source or a target (a paste may add to it), and for colorCorrection
    an item with no node graph or a target on a remote grade version. A target is written even
    when it reads as the source already, since most reads are partial, unless every named
    attribute is one that reads in full (WHOLE)."""
    if not attributes or len(set(attributes)) != len(attributes):
        raise Refused(f"name each attribute once, at least one of: {', '.join(COVERS)}")
    bad = [a for a in attributes if a not in COVERS]
    if bad:
        raise Refused("cannot copy " + "; ".join(
            f"{a} ({LEFT_OUT.get(a, 'no such attribute')})" for a in bad))
    asked = [a for a in COVERS if a in attributes]
    source_track = source_track or track
    if source_track == track and source in targets:
        raise Refused(f"item {source} is the source; name other items as targets")
    pm, project, pin, tl, all_items = gradewrite._open(
        resolve, project_name, project_id, timeline, track, list(targets), "the attributes")

    def source_item():
        return (tl.GetItemListInTrack("video", source_track) or [])[source - 1:source]

    src = source_item()
    if not src:
        raise Refused(f"no source item {source} on V{source_track}")
    src_id, src_now = src[0].GetUniqueId(), read_attributes(src[0])
    policy = snapshot.not_auto(tl.GetName(), "the copied attributes")

    def readable(who, now):
        lost = [a for a in asked if now[a] is None and a in (*LISTS, "colorCorrection")]
        if lost:
            raise Refused(f"{who}: {' and '.join(lost)} cannot be read (for colorCorrection, "
                          "it has no node graph), so a paste cannot be planned or read back")

    readable(f"source item {source}", src_now)
    none = [a for a in ("videoPlugins", "fusionEffects") if a in asked and not src_now[a]]
    if none:
        raise Refused(f"source item {source} has no effect to copy as {' or '.join(none)}")
    warnings = [f"{a}: not read on the source, so its paste cannot be confirmed"
                for a in asked if src_now[a] is None]
    if "retimeEffect" in asked:
        warnings.append("retimeEffect may change an item's length; nothing is rippled, and an "
                        "item that moved or changed length fails the run")
    rows, unchanged = [], []
    for n in sorted(targets):
        it = all_items[n - 1]
        now = read_attributes(it)
        readable(f"item {n}", now)
        version = (now["versionAndGroup"] or [None])[0] or {}
        if "colorCorrection" in asked and version.get("type") == "remote":
            raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                          "using the clip")
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it),
               "current": {a: now[a] for a in asked}}
        if WHOLE.issuperset(asked) and all(_same(a, src_now[a], now[a]) and now[a] is not None
                                           for a in asked):
            unchanged.append({**row, "why": "it already has these of the source's"})
            continue
        rows.append(row)
        warnings += _paste_warnings(n, row["name"], asked, now, "colorCorrection" in asked and
                                    grade.is_default_graph(now["colorCorrection"]["graph"]))
    values = {a: src_now[a] for a in asked}
    sha = plan_sha("copy_attributes", pin.unique_id, tl.GetUniqueId(), track, source_track,
                   source, src_id, asked, values,
                   [(t["index"], t["name"], t["current"]) for t in rows])
    out = gradewrite._out(pin, tl, track, rows, unchanged, warnings, sha, dry_run, policy)
    out.update(attributes=asked, read_back_covers={a: COVERS[a] for a in asked},
               source={"index": source, "track": source_track, "name": src[0].GetName(),
                       "values": values})
    if dry_run or not rows:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    # Values in timeline pixels read differently once the timeline is current (T27).
    fixed = [a for a in asked if a not in PROPERTIES]

    def one(it, t):
        again = source_item()
        before, held = read_attributes(it), again and read_attributes(again[0])
        if (not again or again[0].GetUniqueId() != src_id
                or any(before[a] != t["current"][a] or held[a] != values[a] for a in fixed)):
            return False, {"returned": None, "not_written":
                           f"with '{tl.GetName()}' current the source or the item reads "
                           "differently from the plan, so nothing was pasted; make the "
                           "timeline current and run the dry run again"}
        if not gradewrite._on_page(resolve, "edit", "cut"):
            return False, {"returned": None, "not_written": "the Edit page could not be opened"}
        try:
            said = again[0].CopyAttributes([it], dict.fromkeys(asked, True))
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back = read_attributes(it)
        detail = {**_judge(asked, held, before, back), "returned": said,
                  "source_changed": read_attributes(again[0]) != held}
        ok = not (detail["differs"] or detail["also_changed"] or detail["source_changed"])
        if detail["unread"] or detail["already_matched"]:  # the read cannot tell
            ok = ok and said is True
        grew = [a for a in ("videoPlugins", "fusionEffects") if a in asked
                and (back[a] is None or len(back[a]) > len(before[a]))]
        if grew and not ok:
            detail["before_any_retry"] = (f"effects were or may have been added ({', '.join(grew)}"
                                          "): look at the item in Resolve first, since a retry "
                                          "may add another copy")
        return ok, detail

    placed = _layout(tl)
    out = gradewrite._write(resolve, project, pm, pin, tl, all_items, rows, out, check_cancel,
                            policy, one, current=True,
                            sig=lambda it: (gradewrite._sig(it), read_attributes(it)))
    now = _layout(tl)
    moved = [k for k in {**placed, **now} if placed.get(k) != now.get(k)]
    if moved:
        out["leaks"] += moved
        out["exit_status"] = 1
    return out
