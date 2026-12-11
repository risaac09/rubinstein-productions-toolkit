"""
rpresolve.traps: the Resolve traps a write tool can check on its own dry run, and the
timeline pin a real run must still hold.

resolve-traps.md holds every trap in prose; this module holds the few a tool can see on
its result, so the dry run prints the warning where the trap bites instead of a session
rediscovering it. A trap is (id, tools, check): the number in resolve-traps.md, the tools
it bites, and check(args, result, project) -> a warning or None.

The pin: a plan is made with one timeline current, and Pan and Tilt are in that
timeline's pixels (T27). remember() keeps, per plan_sha, which timeline was current at
the dry run; check_pin() refuses the real run when another one is current by then.

Method after samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md): its api_truth ledger
puts a trap notice on the result of the tool that calls the symbol, and its timeline pin
refuses a write when a different timeline became current (TIMELINE_PIN_LOST, its issues
382 and 408). The traps and their wording are this toolkit's.
"""

import os
import re

from . import api
from .workflows import Refused

TITLE_WORDS = ("text+", "title")
# detect's own name rule for a DJI Osmo file (Pocket 3 or Action 5 Pro; it cannot tell which).
DJI_OSMO_NAME = re.compile(r"^DJI_\d{14}_\d{4}_D\.MP4$", re.IGNORECASE)
FRAMING_TOOLS = ("reframe_apply", "transform_apply", "vertical_apply")


def _current(project):
    tl = api._safe_call(project, "GetCurrentTimeline")
    return (api._safe_call(tl, "GetUniqueId"), api._safe_call(tl, "GetName")) if tl else (None, None)


def t53_title_on_the_track(args, result, project):
    """A title among the track's items: a scripted title is a ripple insert."""
    rows = [r for key in ("skipped", "refused") for r in result.get(key) or []
            if any(w in str(r.get("name") or "").lower() for w in TITLE_WORDS)]
    if not rows:
        return None
    where = ", ".join(f"#{r.get('position') or r.get('index')} {r['name']}" for r in rows[:4])
    return (f"T53: {where} is a title on the track. A scripted title "
            "(InsertFusionTitleIntoTimeline) is a ripple insert: it splits the destination "
            "track and moves every later item on every track (125 frames on 21.2.1). Read the "
            "item positions back against this plan before the real run; text over a clip goes "
            "on with apply_effect text-word, which moves nothing.")


def t27_another_timeline_is_current(args, result, project):
    """Pan and Tilt read and write in the current timeline's pixels."""
    tl = result.get("timeline") or {}
    cur_id, cur_name = _current(project)
    same = cur_id == tl.get("unique_id") if tl.get("unique_id") else cur_name == tl.get("name")
    if same or not tl:
        return None
    return (f"T27: '{cur_name}' is current, not '{tl.get('name')}'. Pan and Tilt read and "
            "write in the current timeline's pixels, so the framing the items hold reads "
            f"unknown here; the real run makes '{tl.get('name')}' current first and refuses "
            "if another timeline is current by then. Make it current (set_current_timeline) "
            "to see the held values in the plan.")


def t66_dlog_m_under_a_709_lut(args, result, project):
    """A DJI Osmo clip under a LUT that is not its D-Log M conversion."""
    lut = (args.get("lut") or {}).get("path") or ""
    if not lut or re.search(r"d-?log", os.path.basename(lut), re.IGNORECASE):
        return None
    tl = result.get("timeline") or {}
    try:
        _, timeline = api.find_timeline(project, tl.get("unique_id") or tl.get("name"))
    except api.ResolveAPIError:
        return None
    items = api._safe_call(timeline, "GetItemListInTrack", "video", tl.get("track") or 1) or []
    hits = []
    for t in result.get("targets") or []:
        it = items[t["index"] - 1] if 0 < t["index"] <= len(items) else None
        clip = api._safe_call(it, "GetMediaPoolItem")
        path = api._safe_call(clip, "GetClipProperty", "File Path") or ""
        space = api._safe_call(clip, "GetClipProperty", "Input Color Space") or ""
        if DJI_OSMO_NAME.match(os.path.basename(path)) and "log" not in str(space).lower():
            hits.append(f"#{t['index']} {t['name']} ({space or 'untagged'})")
    if not hits:
        return None
    return (f"T66: {', '.join(hits[:4])}: a DJI Osmo file, whose header does not say Normal or "
            "D-Log M, and Resolve 21.2 has no D-Log M input colour space, so a D-Log M clip sits "
            f"untagged. {os.path.basename(lut)} on its node then sees log, not Rec.709. Check the "
            "clip's profile on the card record first; a D-Log M clip takes its D-Log M to "
            "Rec.709 conversion ahead of this LUT.")


TRAPS = (
    ("T53", ("apply_effect", "vertical_apply", "apply_grade", "stabilize", "reframe_apply",
             "transform_apply", "cdl_apply", "copy_grade", "color_versions"),
     t53_title_on_the_track),
    ("T27", FRAMING_TOOLS, t27_another_timeline_is_current),
    ("T66", ("apply_grade",), t66_dlog_m_under_a_709_lut),
)


def warnings_for(tool, args, result, project):
    """The trap warnings for one tool's dry run, each starting with its number."""
    out = []
    for _, tools, check in TRAPS:
        if tool in tools:
            w = check(args, result, project)
            if w:
                out.append(w)
    return out


_PLANNED = {}  # plan_sha -> (uid, name) of the timeline current at its dry run, this process only


def remember(sha, project):
    if sha:
        _PLANNED[sha] = _current(project)


def check_pin(sha, project):
    """Right before a real write: the timeline current at the plan's dry run must still be
    current. Raises Refused when another one is (the pin is lost); returns a warning when
    this process never saw the dry run; else None."""
    if sha not in _PLANNED:
        return ("the dry run of this plan ran in another server process, so which timeline "
                "was current then is unknown and the timeline pin was not checked")
    was_id, was_name = _PLANNED[sha]
    now_id, now_name = _current(project)
    if was_id != now_id:
        raise Refused(f"TIMELINE PIN LOST: the plan was made with '{was_name}' current and "
                      f"'{now_name}' is current now; nothing was written. Make '{was_name}' "
                      "current again (set_current_timeline) or run the dry run again.")
    return None
