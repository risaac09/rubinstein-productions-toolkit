"""
attributes: what a timeline item carries beside its grade, behind the MCP tools
output_blanking, copy_attributes and clip_state, and transform_apply's opacity, crop, flip,
anchor point, pitch, yaw and composite mode.

output_blanking sets the black bars of a timeline or of single items, with Timeline and
TimelineItem.SetOutputBlanking and GetOutputBlanking and the item's
SetUseTimelineForOutputBlanking and GetUseTimelineForOutputBlanking (Resolve 21.1).

All six calls ran on Resolve Studio 21.2.2 on 2026-12-25. Two things decide what a value means and are guarded here:
- The stub calls each value "blanking in pixels" of its side, but an untouched 3840x2160
  timeline read Bottom 2160 and Right 3840 on Resolve Studio 21.2.2 (2026-12-25, T71). So the
  four are taken as the edges of the picture, counted from the top left corner: the tool takes
  the size of each bar and _edges turns it into those numbers. A reading that is no such
  picture area is refused, before any write, and so is an output resolution that is not the
  timeline's, since which of the two the pixels count in is not known.
- An item that follows its timeline answers an empty dict. That is a state of its own here,
  apart from a reading that failed (None), which refuses the write.

copy_attributes is the Edit page's Paste Attributes, TimelineItem.CopyAttributes (21.1.2; its
changelog entry says "on Edit and Cut pages", so one of the two is opened for the call). It ran
on 21.2.2 for a zoom, a grade and an effect; a source with no clip colour left the target's as
it was (T73). What the scripting API can read of each attribute is in read_attributes, and
what such a read leaves out is in COVERS; the result keeps what was confirmed, what read the
same before and what could not be read apart. Left out: LEFT_OUT.

set_properties is the part of transform_apply that writes with TimelineItem.SetProperties, all
of an item's values in one call: by README.md every key and value is checked before any is
applied, so all of them are set or none is. It also says a value past its range is clipped, so
a value out of the stub's range is refused here. rotation, zoom, pan and tilt stay with
workflows.transform_apply and its one SetProperty call per value. SetProperties ran on 21.2.2:
every key read back as written but AnchorPointY, which read back as another number (T72).

clip_state sets an item's render cache for its colour output (SetColorOutputCache) and its
Fusion output (SetFusionOutputCache), and switches an item on or off (SetClipEnabled, which ran
on 21.2.2). The stub gives the two cache calls a bool and a string; 21.2.2 refused both and
answered the getters with the cache constants' numbers (T74), so those numbers, README.txt's
cache_value, are what is sent, and 21.2.2 took them. An answer is read by STATE_WORDS; one
it does not hold counts as not read, and is shown.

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

# transform_apply's keys that set_properties writes: key -> (the TimelineItemProperties key, low,
# high, unit) from the 21.2 stub. unit 0 or 1 says the range counts in timeline widths or heights
# and the value is in pixels; low None is an on or off value.
PROPERTY_KEYS = {
    "opacity": ("Opacity", 0, 100, None),
    "crop_left": ("CropLeft", 0, 1, 0), "crop_right": ("CropRight", 0, 1, 0),
    "crop_top": ("CropTop", 0, 1, 1), "crop_bottom": ("CropBottom", 0, 1, 1),
    "crop_softness": ("CropSoftness", -100, 100, None),
    "crop_retain": ("CropRetain", None, None, None),
    "flip_x": ("FlipX", None, None, None), "flip_y": ("FlipY", None, None, None),
    "anchor_x": ("AnchorPointX", -4, 4, 0), "anchor_y": ("AnchorPointY", -4, 4, 1),
    "pitch": ("Pitch", -1.5, 1.5, None), "yaw": ("Yaw", -1.5, 1.5, None),
    "composite_mode": ("CompositeMode", None, None, None)}
PIXELS = {p for p, _, _, unit in PROPERTY_KEYS.values() if unit is not None}
ON_OFF = ("CropRetain", "FlipX", "FlipY")
# The stub's COMPOSITE_* constants, lower-cased; the number behind each is asked of Resolve.
COMPOSITE_MODES = (
    "normal", "add", "subtract", "diff", "multiply", "screen", "overlay", "hardlight",
    "softlight", "darken", "lighten", "color_dodge", "color_burn", "exclusion", "hue",
    "saturate", "colorize", "luma_mask", "divide", "linear_dodge", "linear_burn",
    "linear_light", "vivid_light", "pin_light", "hard_mix", "lighter_color", "darker_color",
    "foreground", "alpha", "inverted_alpha", "lum", "inverted_lum")

# clip_state: state -> (the TimelineItem getter, the setter, {the word asked: what is sent})
STATES = {
    "color_cache": ("GetIsColorOutputCacheEnabled", "SetColorOutputCache",
                    {"enabled": 1, "disabled": 0}),
    "fusion_cache": ("GetIsFusionOutputCacheEnabled", "SetFusionOutputCache",
                     {"auto": -1, "enabled": 1, "disabled": 0}),
    "clip_enabled": ("GetClipEnabled", "SetClipEnabled", {"enabled": True, "disabled": False})}
CACHE_WORDS = ("auto", "enabled", "disabled")
# clip_state's actions -> (the state each writes, the word it writes, None for `cache`'s)
STATE_ACTIONS = {"color_cache": ("color_cache", None), "fusion_cache": ("fusion_cache", None),
                 "enable": ("clip_enabled", "enabled"), "disable": ("clip_enabled", "disabled")}
# What a getter may answer, in any case and with a number as text: the stub gives a bool or a
# string and README.txt a cache_value, whose constants are -1, 0 and 1 (grade.CACHE_MODES).
STATE_WORDS = {"auto": "auto", "-1": "auto",
               "enabled": "enabled", "on": "enabled", "true": "enabled", "1": "enabled",
               "disabled": "disabled", "off": "disabled", "false": "disabled", "0": "disabled"}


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


def _edges(blanking, size):
    """Bar sizes as the picture's edges from the top left corner, which is how Resolve counts
    them (T71). The same sum turns edges back into bar sizes."""
    return {"Top": blanking["Top"], "Bottom": size[1] - blanking["Bottom"],
            "Left": blanking["Left"], "Right": size[0] - blanking["Right"]}


def _fits(edges, size):
    """Whether the four edges hold a picture inside `size`."""
    return (0 <= edges["Top"] < edges["Bottom"] <= size[1]
            and 0 <= edges["Left"] < edges["Right"] <= size[0])


def _known(name, edges, size):
    """Refused where the blanking `name` has now is no picture area in `size` (an item's empty
    dict, which uses the timeline's, is fine)."""
    if edges and not _fits(edges, size):
        raise Refused(f"{name} now reads {edges}, which is no picture area in {size[0]}x"
                      f"{size[1]} counted from the top left corner, as Resolve 21.2.2 counts "
                      "it, so what a value would do is not known; set it on screen")


def _one_size(project, tl, size):
    """Refused where the output resolution reads as another than the timeline's: which of the
    two the blanking counts in is not known, and a wrong guess would read as bars."""
    def read(key):
        return api._safe_call(tl, "GetSetting", key) or api._safe_call(project, "GetSetting", key)

    if str(read("timelineOutputResMatchTimelineRes")) == "1":
        return
    for key, now in zip(("timelineOutputResolutionWidth", "timelineOutputResolutionHeight"), size):
        got = read(key)
        if got not in (None, "") and api._as_number(got) != now:
            raise Refused(f"the output resolution of '{tl.GetName()}' is not its own "
                          f"{size[0]}x{size[1]} ({key} reads {got}); which of the two the "
                          "blanking counts in is not known, so set it on screen")


def output_blanking(resolve, project_name, timeline, action, items=None, blanking=None,
                    track=1, dry_run=False, project_id=None, check_cancel=None,
                    expect_sha=None):
    """One of: set_timeline (the timeline's blanking becomes `blanking`), set_items (each named
    item of one video track gets `blanking` of its own and stops using the timeline's),
    follow_timeline (each named item uses the timeline's again). `blanking` is {Top, Bottom,
    Left, Right}, the pixels of each bar, 0 for none; all four are needed. What Resolve is sent
    and answers are the picture's edges (_edges): `edges` holds the ones asked for, and
    `current` and `read_back` are Resolve's numbers as they came, while `blanking` and
    `timeline_blanking` are bar sizes. Each write is read back through a fresh read, and that
    read decides ok; the call's own answer is `returned`. An item whose own blanking does not
    read back is put back to the timeline's when it used that before. Refused: bars that leave
    no picture in the timeline's resolution, an output resolution of another size, a blanking
    now that is no picture area, a state that cannot be read. A timeline or item already in the
    asked state writes nothing."""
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
    _one_size(project, tl, size)
    edges = blanking and _edges(blanking, size)
    if edges and not _fits(edges, size):
        raise Refused(f"{blanking} leaves no picture in the {size[0]}x{size[1]} of "
                      f"'{tl.GetName()}'")
    now_tl = read_blanking(tl)
    if not now_tl:
        raise Refused(f"the output blanking of '{tl.GetName()}' could not be read "
                      "(GetOutputBlanking answered no four sides), so no change to it can be "
                      "planned or read back")
    _known(f"'{tl.GetName()}'", now_tl, size)
    policy = snapshot.not_auto(tl.GetName(), "the output blanking")
    goal = FOLLOWS if action == "follow_timeline" else {"uses_timeline": False, "own": edges}
    targets, unchanged = [], []
    if action == "set_timeline":
        (unchanged if now_tl == edges else targets).append(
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
    out.update(action=action, blanking=blanking, edges=edges, resolution=list(size),
               timeline_blanking=_edges(now_tl, size))
    if action == "set_timeline":
        out["timeline"] = {"name": tl.GetName(), "unique_id": tl.GetUniqueId()}
    if not dry_run:
        gradewrite._recheck(resolve, project, tl, out, lambda x, r: (
            read_blanking(x) == edges if x is tl else item_blanking(x) == goal))
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    if action == "set_timeline":
        return _set_timeline(resolve, project, pm, pin, tl, edges, now_tl, out, policy)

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
                said["SetOutputBlanking"] = it.SetOutputBlanking(dict(edges))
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


def _set_timeline(resolve, project, pm, pin, tl, edges, now, out, policy):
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
            said = tl.SetOutputBlanking(dict(edges))
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back = read_blanking(tl)
    out["results"] = [{"name": tl.GetName(), "ok": back == edges,
                       "detail": {"read_back": back, "returned": said}}]
    out["leaks"] = [label for (label, x, read), b in zip(watched, before) if read(x) != b]
    out["ui_restore_problems"] = out.get("ui_restore_problems", []) + snap.problems
    out["exit_status"] = 1 if back != edges or out["leaks"] else 0
    return out


def read_attributes(item):
    """{attribute: what the API reads of it, None where it was not read} for every name in
    COVERS, plus what no paste is asked to change: `versionAndGroup`, the grade version and
    colour group, and every key of GetProperties that has no name in PROPERTIES, as it is."""
    props = api._safe_call(item, "GetProperties")
    props = props if isinstance(props, dict) else {}
    out = {name: [props[k] for k in keys] if all(props.get(k) is not None for k in keys)
           else None for name, keys in PROPERTIES.items()}
    named = {k for keys in PROPERTIES.values() for k in keys}
    out.update((k, v) for k, v in props.items() if k not in named)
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


def _near(x, y):
    """Equal, or equal as numbers stored at single precision, as api says."""
    return x == y or (isinstance(x, (int, float)) and isinstance(y, (int, float))
                      and math.isclose(x, y, rel_tol=api.FLOAT32_REL_TOLERANCE,
                                       abs_tol=api.NUMERIC_TOLERANCE))


def _same(name, a, b):
    if name == "colorCorrection" and a and b:
        return a["graph"] == b["graph"] and all(
            x == y or gradewrite.same_cdl(x, y) for x, y in zip(a["cdl"], b["cdl"]))
    if name in PROPERTIES and a and b:
        return all(_near(x, y) for x, y in zip(a, b))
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
    d["also_changed"] = [a for a in back if a not in asked
                         and None not in (before.get(a), back[a])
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
                       "or adds to them is not known" + (
                           " for other effects than the source's (the same one pasted twice "
                           "stayed one on 21.2.2)" if kind == "ofx" else
                           ", so a second run may add copies"))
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
    targets, a videoPlugins, fusionEffects or clipColor the source has none of (a paste does
    not take the target's colour away, T73), a LISTS attribute that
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
    if "clipColor" in asked and src_now["clipColor"] == "":
        raise Refused(f"source item {source} has no clip colour, and Resolve 21.2.2 leaves the "
                      "target's as it is then; leave clipColor out")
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
    if not dry_run:
        gradewrite._recheck(resolve, project, tl, out, lambda it, r: all(
            now[a] is not None and _same(a, src_now[a], now[a])
            for now in map(read_attributes, (it, *source_item())) for a in asked))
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


def _properties(item):
    """TimelineItem.GetProperties as a dict, None when it answered none."""
    got = api._safe_call(item, "GetProperties")
    return got if isinstance(got, dict) and got else None


def _wanted(resolve, entry, size):
    """{TimelineItemProperties key: value} of one entry. Refused: a value out of range, a pixel
    value when the timeline's resolution is not known, a composite mode the build lacks."""
    n, out = entry["index"], {}
    for key, (prop, low, high, unit) in PROPERTY_KEYS.items():
        value = entry.get(key)
        if value is None:
            continue
        if key == "composite_mode":
            number = (getattr(resolve, "COMPOSITE_" + value.upper(), None)
                      if value in COMPOSITE_MODES else None)
            if not isinstance(number, (int, float)):
                raise Refused(f"item {n}: this build has no composite mode '{value}'")
            out[prop] = number
        elif low is None:
            out[prop] = bool(value)
        else:
            if unit is not None:
                if size[unit] is None:
                    raise Refused(f"item {n}: the timeline's resolution could not be read, so "
                                  f"{key} cannot be checked against it")
                low, high = low * size[unit], high * size[unit]
            if not low <= value <= high:
                raise Refused(f"item {n}: {key} {value:g} is out of range ({low:g} to {high:g}); "
                              "Resolve would clip it")
            out[prop] = round(float(value), 4)
    if not out:
        raise Refused(f"item {n}: nothing to set")
    return out


def _is_read(prop, value):
    """Whether `value` is a reading of `prop`: a dissolve answers False for every number (T29)."""
    return isinstance(value, (int, float)) and (prop in ON_OFF or not isinstance(value, bool))


def set_properties(resolve, project_name, timeline, items, track=1, dry_run=False,
                   project_id=None, check_cancel=None, expect_sha=None):
    """transform_apply for the PROPERTY_KEYS: each entry of `items` is {index, ...} and its
    values go to the item in one SetProperties call, with the timeline current, since the crop
    and anchor values are taken to be in the current timeline's pixels as Pan and Tilt are
    (T27). GetProperties before and after decides ok: every value asked reads as asked and
    nothing else changed; `differs` names each value that reads otherwise, as anchor_y did on
    21.2.2 (T72), which the plan warns of. The call's own answer is `returned`. Refused beside _wanted's cases:
    an entry with rotation, zoom, pan or tilt, a property that cannot be read. An item that
    holds every value already is left alone."""
    mixed = sorted({k for e in items for k in e if k != "index" and k not in PROPERTY_KEYS})
    if mixed:
        raise Refused(f"{', '.join(mixed)} cannot go in one call with {', '.join(PROPERTY_KEYS)}: "
                      "the two are written in different ways; make two calls")
    pm, project, pin, tl, all_items = gradewrite._open(
        resolve, project_name, project_id, timeline, track, [e["index"] for e in items],
        "the properties")
    size = _timeline_size(project, tl)
    policy = snapshot.not_auto(tl.GetName(), "the item properties")
    here = api._timeline_key(api._safe_call(project, "GetCurrentTimeline"))[0] == tl.GetUniqueId()
    targets, unchanged, warnings = [], [], []
    for e in sorted(items, key=lambda e: e["index"]):
        n = e["index"]
        it, props = all_items[n - 1], _wanted(resolve, e, size)
        held = _properties(it) or {}
        lost = [p for p in props if not _is_read(p, held.get(p))]
        if lost:
            raise Refused(f"item {n} {it.GetName()}: {', '.join(lost)} cannot be read "
                          "(GetProperties), so no change to it can be planned or read back")
        now = {p: held[p] if here or p not in PIXELS else None for p in props}
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it),
               "asked": {k: v for k, v in e.items() if k != "index"}, "props": props,
               "current": now}
        for section, prefix in (("CroppingEnabled", ("Crop",)),
                                ("CompositeEnabled", ("Opacity", "Composite")),
                                ("TransformEnabled", ("Flip", "Anchor", "Pitch", "Yaw"))):
            if held.get(section) is False and any(p.startswith(prefix) for p in props):
                warnings.append(f"#{n} {row['name']}: {section} reads False, so the value may "
                                "not show until that section is switched on in the Inspector")
        if props.get("AnchorPointY"):
            warnings.append(f"#{n} {row['name']}: anchor_y -30 read back as -25.3125 on Resolve "
                            "21.2.2 though the call answered True (T72), so it may land at "
                            "another value; look at a frame")
        if all(_near(now[p], v) for p, v in props.items()):
            unchanged.append({**row, "why": "the item already carries these values"})
            continue
        targets.append(row)
    sha = plan_sha("transform_apply", "properties", pin.unique_id, tl.GetUniqueId(), track, size,
                   [(t["index"], t["name"], t["props"], t["current"]) for t in targets])
    out = gradewrite._out(pin, tl, track, targets, unchanged, warnings, sha, dry_run, policy)
    out["timeline"]["size"] = list(size)
    if not dry_run:
        gradewrite._recheck(resolve, project, tl, out, lambda it, r: all(
            _near((_properties(it) or {}).get(p), v) for p, v in r["props"].items()))
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the properties changed since the dry run (items or values differ); run "
                      "the dry run again and review it")

    def one(it, t):
        before = _properties(it) or {}
        if any(p not in PIXELS and not _near(before.get(p), v) for p, v in t["current"].items()):
            return False, {"returned": None, "not_written":
                           f"with '{tl.GetName()}' current the item reads differently from the "
                           "plan, so nothing was changed; run the dry run again"}
        try:
            said = it.SetProperties(dict(t["props"]))
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back = _properties(it) or {}
        detail = {"read_back": {p: back.get(p) for p in t["props"]}, "returned": said,
                  "also_changed": {p: back.get(p) for p in {**before, **back}
                                   if p not in t["props"] and not _near(before.get(p), back.get(p))},
                  "differs": {p: {"asked": v, "read_back": back.get(p)}
                              for p, v in t["props"].items()
                              if not (_is_read(p, back.get(p)) and _near(back[p], v))}}
        return not (detail["differs"] or detail["also_changed"]), detail

    return gradewrite._write(resolve, project, pm, pin, tl, all_items, targets, out,
                             check_cancel, policy, one, current=True,
                             sig=lambda it: (gradewrite._sig(it), _properties(it)))


def read_state(item, state):
    """(word, answer): the answer of the state's getter as it came, and 'auto', 'enabled' or
    'disabled' for it, None when it is not one STATE_WORDS holds (the call is missing or failed
    too): not read."""
    got = api._safe_call(item, STATES[state][0])
    text = f"{got:g}" if isinstance(got, (int, float)) and not isinstance(got, bool) else str(got)
    return STATE_WORDS.get(text.strip().lower()), got


def _states(item):
    return {s: read_state(item, s)[0] for s in STATES}


def _switched(tl):
    """{unique id: (place, whether it is enabled as read_state's word)} of every item on every
    track of the timeline, sound and subtitles too."""
    return {it.GetUniqueId(): (f"{tl.GetName()} {letter}{t} #{n}", read_state(it, "clip_enabled")[0])
            for kind, letter in (("video", "V"), ("audio", "A"), ("subtitle", "S"))
            for t in range(1, int(tl.GetTrackCount(kind) or 0) + 1)
            for n, it in enumerate(tl.GetItemListInTrack(kind, t) or [], 1)}


def _linked(item, places):
    """The places of the items linked to `item` (GetLinkedItems), None when that was not read."""
    got = api._safe_call(item, "GetLinkedItems")
    if not isinstance(got, (list, tuple)):
        return None
    ids = [api._safe_call(x, "GetUniqueId") for x in got]
    return [places.get(i, ("an item that is not on this timeline",))[0] for i in ids
            if i != item.GetUniqueId()]


def _switch_warnings(project, tl, action, targets, places):
    """What a person should know before items are switched on or off."""
    out = []
    if api._timeline_key(api._safe_call(project, "GetCurrentTimeline"))[0] != tl.GetUniqueId():
        out.append(f"'{tl.GetName()}' is not the current timeline. A track reads as disabled "
                   "there whatever it is; whether an item reads right there is not known. The "
                   "real run reads each again with the timeline current")
    if action == "disable" and targets:
        out.append(f"{len(targets)} item(s) go out of the picture and out of every render for "
                   "their whole length; what lies under them, or black, shows instead: "
                   + ", ".join(f"#{t['index']} {t['name']}" for t in targets[:10])
                   + (f" and {len(targets) - 10} more" if len(targets) > 10 else ""))
    linked = sorted({p for t in targets for p in t["linked"] or []})
    if linked:
        out.append(f"linked items are not switched by this call: {', '.join(linked[:10])}"
                   + (f" and {len(linked) - 10} more" if len(linked) > 10 else "")
                   + "; whether Resolve switches them along is not known, and one that changes "
                   "is reported as a leak")
    if any(t["linked"] is None for t in targets):
        out.append("the items linked to a named one could not be read (GetLinkedItems)")
    unread = sum(1 for _, word in places.values() if word is None)
    if unread:
        out.append(f"{unread} item(s) of the timeline do not read as enabled or disabled, so a "
                   "change there would not be seen")
    return out


def clip_state(resolve, project_name, timeline, action, items, cache=None, track=1,
               dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """One of, on named items of one video track: color_cache (the render cache of the item's
    colour output becomes `cache`, enabled or disabled), fusion_cache (that of its Fusion
    output, auto as well), enable or disable (the item itself; a disabled one is out of the
    picture and of a render, which the plan says). For the last two every item on every track
    of the timeline is compared as well, so linked sound that switches along is seen: it is a
    leak, and `linked_changed` names it. Each write is made with the timeline current and read back with the
    getter: that read decides ok, with every other state of the item reading as before. The
    detail has the word read, Resolve's own `answer`, what was `sent` and what the setter
    `returned`; `refused` says that the setter answered False and nothing changed. Refused: a word the action does not take, a state that reads as none of the
    words. An item already in the asked state writes nothing."""
    if action not in STATE_ACTIONS:
        raise Refused(f"action must be one of {', '.join(STATE_ACTIONS)}")
    state, want = STATE_ACTIONS[action]
    getter, setter, sends = STATES[state]
    if want is None and cache not in sends:
        raise Refused(f"{action} takes cache: {', '.join(sends)}")
    if want and cache is not None:
        raise Refused(f"{action} takes no cache")
    want = want or cache
    switching = state == "clip_enabled"
    pm, project, pin, tl, all_items = gradewrite._open(
        resolve, project_name, project_id, timeline, track, list(items), action)
    policy = snapshot.not_auto(tl.GetName(), "the clip state")
    targets, unchanged = [], []
    places = _switched(tl) if switching else {}
    for n in sorted(items):
        it = all_items[n - 1]
        now, answer = read_state(it, state)
        if now is None:
            raise Refused(f"item {n}: its state cannot be read ({getter} answered {answer!r}), "
                          "so no change to it can be planned or read back")
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it), "current": now}
        if switching:
            row["linked"] = _linked(it, places)
        if now == want:
            unchanged.append({**row, "why": f"it already reads {want}"})
        else:
            targets.append(row)
    sha = plan_sha("clip_state", pin.unique_id, tl.GetUniqueId(), track, action, want,
                   [(t["index"], t["name"], t["current"], t.get("linked")) for t in targets])
    warnings = _switch_warnings(project, tl, action, targets, places) if switching else []
    out = gradewrite._out(pin, tl, track, targets, unchanged, warnings, sha, dry_run, policy)
    out.update(action=action, wanted=want)
    if not dry_run:
        gradewrite._recheck(resolve, project, tl, out,
                            lambda it, r: read_state(it, state)[0] == want)
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    seen, moved = {}, []

    def one(it, t):
        if switching and not seen:  # read here, with the timeline current
            seen.update(_switched(tl))
        ok, detail = write(it, t)
        if switching and t is targets[-1]:
            now, asked = _switched(tl), {all_items[x["index"] - 1].GetUniqueId() for x in targets}
            moved.extend(place for uid, (place, word) in seen.items() if uid not in asked
                         and now.get(uid, (None, None))[1] != word)
        return ok, detail

    def write(it, t):
        before = _states(it)
        if before[state] != t["current"]:
            return False, {"read_back": before[state], "returned": None, "not_written":
                           f"with '{tl.GetName()}' current the item reads {before[state]}, and "
                           f"the plan read {t['current']}, so nothing was changed; make the "
                           "timeline current and run the dry run again"}
        try:
            said = getattr(it, setter)(sends[want])
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back, answer = read_state(it, state)
        after = _states(it)
        changed = {s: after[s] for s in STATES if s != state and after[s] != before[s]}
        return back == want and not changed, {
            "read_back": back, "answer": answer, "sent": sends[want], "returned": said,
            "refused": said is False and after == before, "also_changed": changed}

    out = gradewrite._write(resolve, project, pm, pin, tl, all_items, targets, out,
                            check_cancel, policy, one, current=True,
                            sig=lambda it: (gradewrite._sig(it), _states(it)))
    if switching:
        linked = {p for t in targets for p in t["linked"] or []}
        out["linked_changed"] = [p for p in moved if p in linked]
        out["leaks"] += [p for p in moved if p not in out["leaks"]]
        out["exit_status"] = 1 if out["leaks"] else out["exit_status"]
    return out
