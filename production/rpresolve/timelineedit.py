"""
timelineedit: writes that change which items a timeline holds, behind the MCP tools
insert_generator (Timeline.InsertOFXGeneratorIntoTimeline, InsertFusionGeneratorIntoTimeline and
InsertGeneratorIntoTimeline) and scene_cuts (Timeline.DetectSceneCuts).

A title inserted the same way (T53 and T54 in resolve-traps.md, measured) went in at the playhead
on the Edit page's destination track, split the item under the playhead there, moved every later
item of every video track, and was 120 frames long; with the destination track locked the call
answered None. On Resolve Studio 21.2.2 on 2026-12-25 a standard and a Fusion generator did the
same on a timeline with one video track, and the one OFX name tried answered None and changed
nothing. An OFX generator that goes in and DetectSceneCuts are not run live. No call reads or
sets the destination track, and none lists the generators. So the plan says what lies at and after
the frame, and the real run reads every track before and after and lists every item that moved,
was cut, is new or is gone.

DetectSceneCuts answers while its job still runs (changelog, 21.1.1). Its status is the
application's, not the timeline's, and may be an earlier job's, so a job counts as complete only
when it was seen to run or to turn Complete after the call.

Neither can be taken back by a tool here. A timeline not ending ' [auto]' is snapshotted first.
"""

import time

from rpresolve import api, framewrite, gradewrite, powergrade, resolve21, snapshot
from rpresolve.workflows import Refused, plan_sha

GENERATORS = {"ofx": "InsertOFXGeneratorIntoTimeline", "fusion": "InsertFusionGeneratorIntoTimeline",
              "standard": "InsertGeneratorIntoTimeline"}
MAX_CHANGES = 100  # rows of `changed` in a result; `changed_counts` has them all
JOB_ENDED = ("inactive", "complete", "cancelled", "failed")
PARK_TRIES, PARK_PAUSE_S = 10, 0.2
JOB_START_S, JOB_WAIT_S, JOB_POLL_S = 10.0, 300.0, 0.2


def read_layout(tl):
    """{unique id: {track, index, name, start, end, clip}} of every item on every track, clip
    being whether it plays a media pool clip. Refused where a track, an id or a place cannot be
    read: a change there would not be seen."""
    out = {}
    for kind, letter in (("video", "V"), ("audio", "A"), ("subtitle", "S")):
        for t in range(1, int(tl.GetTrackCount(kind) or 0) + 1):
            items = tl.GetItemListInTrack(kind, t)
            if items is None:
                raise Refused(f"{letter}{t} of '{tl.GetName()}' could not be read "
                              "(GetItemListInTrack answered nothing)")
            for n, it in enumerate(items, 1):
                uid, start, end = it.GetUniqueId(), it.GetStart(), it.GetEnd()
                if not uid or uid in out or start is None or end is None:
                    raise Refused(f"{letter}{t} #{n} of '{tl.GetName()}' has no unique id of its "
                                  "own or no start and end to go by")
                out[uid] = {"track": f"{letter}{t}", "index": n, "name": it.GetName(),
                            "start": start, "end": end, "clip": api.is_clip(it)}
    return out


def _read_after(tl):
    """read_layout after a write: None where it cannot be read, since the write has been made."""
    try:
        return read_layout(tl)
    except Exception:
        return None


def _others(project, tl_id):
    """{unique id: (name, its layout, None where it cannot be read)} of every other timeline."""
    tls = [project.GetTimelineByIndex(i)
           for i in range(1, int(project.GetTimelineCount() or 0) + 1)]
    return {tl.GetUniqueId(): (tl.GetName(), _read_after(tl)) for tl in tls
            if tl and tl.GetUniqueId() != tl_id}


def _check_others(project, tl_id, before, out):
    """Fill leaks (the other timelines that changed) and warn of those that were not read."""
    after = _others(project, tl_id)
    out["leaks"] = [name for uid, (name, was) in before.items()
                    if was is not None and after.get(uid) != (name, was)]
    unread = [name for name, was in before.values() if was is None]
    if unread:
        out["warnings"].append("not read, so a change there would not be seen: "
                               + ", ".join(unread[:10]))


def _changes(before, after):
    """[{what, name, was, now}] of the items that differ: moved (another place, the same length),
    cut (another length), gone or new. was and now are [track, start, end]."""
    def place(row):
        return row and [row["track"], row["start"], row["end"]]

    def length(row):
        return row["end"] - row["start"]

    out = []
    for uid in {**before, **after}:
        a, b = before.get(uid), after.get(uid)
        if place(a) != place(b):
            what = ("new" if a is None else "gone" if b is None else
                    "moved" if length(a) == length(b) else "cut")
            out.append({"what": what, "name": (b or a)["name"], "was": place(a), "now": place(b)})
    return out


def _open(resolve, project_name, project_id, timeline, what):
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl.GetName(), "unique_id": tl.GetUniqueId()},
           "policy_warnings": snapshot.not_auto(tl.GetName(), what), "leaks": [],
           "ui_restore_problems": [], "warnings": []}
    return pm, project, pin, tl, read_layout(tl), out


def _ready(resolve, pm, pin, tl, before, check_cancel):
    """The last checks, with the timeline current: the Edit page open, the items as planned."""
    if check_cancel:
        check_cancel()
    pin.check(pm)
    if not gradewrite._on_page(resolve, "edit"):
        raise Refused("the Edit page could not be opened, so nothing was changed")
    if read_layout(tl) != before:
        raise Refused(f"the items of '{tl.GetName()}' changed since the plan, so nothing was "
                      "changed; run the dry run again")


def _same_time(a, b):
    return str(a).replace(";", ":") == str(b).replace(";", ":")


def _park(tl, timecode, check_cancel):
    """Put the playhead at `timecode`, where the insert lands. Refused unless two reads
    PARK_PAUSE_S apart both say it is there. The move is made again up to PARK_TRIES times: one
    did not read back on 21.2.2 that did in the calls around it (T75)."""
    now = said = None
    for _ in range(PARK_TRIES):
        if check_cancel:
            check_cancel()
        said = api._safe_call(tl, "SetCurrentTimecode", timecode)
        now = api._safe_call(tl, "GetCurrentTimecode")
        time.sleep(PARK_PAUSE_S)
        if _same_time(now, timecode):
            now = api._safe_call(tl, "GetCurrentTimecode")
            if _same_time(now, timecode):
                return
    raise Refused(f"the playhead reads {now} and not {timecode} after {PARK_TRIES} tries (the "
                  f"last one answered {said}), so nothing was inserted")


def insert_generator(resolve, project_name, timeline, kind, name, frame, dry_run=False,
                     project_id=None, check_cancel=None, expect_sha=None):
    """Insert the generator `name` of `kind` (a GENERATORS key) at `frame`, counted from the
    timeline's start; `frame` equal to its length is the end, where nothing is left to move. The
    timeline is made current with the Edit page open and its playhead set and read back first.

    Every track is read before and after, and that decides ok: `inserted` is the one new item
    that starts at the frame and plays no media pool clip. The call's own answer is `returned`.
    `changed` lists every other item that moved, was cut, is new or is gone. exit_status: 1 when
    the item is not there, another timeline changed or the UI was not put back; 2 when other
    items of this timeline changed."""
    pm, project, pin, tl, before, out = _open(resolve, project_name, project_id, timeline,
                                              "the generator")
    first = int(tl.GetStartFrame())
    length = int(tl.GetEndFrame()) - first
    if not 0 <= frame <= length:
        raise Refused(f"frame is from 0 to {length}, the length of '{tl.GetName()}'")
    at = first + frame
    timecode = powergrade._timecode(tl, at)
    under = [r for r in before.values() if r["start"] < at < r["end"]]
    later = [r for r in before.values() if r["start"] >= at]
    risk = [f"{r['track']} #{r['index']} {r['name']}" for r in under]
    out["warnings"] += [
        "T53: a title inserted by script went onto the Edit page's destination track, which no "
        "call reads or sets, split the item under the playhead there and moved every later item "
        "of every video track. By that, here: " +
        (f"{len(under)} item(s) lie under the frame ({', '.join(risk[:8])}"
         + (f" and {len(risk) - 8} more" if len(risk) > 8 else "") + ") and "
         f"{len(later)} start at or after it" if under or later else
         "no item lies under or after the frame, so there is nothing to split or move"),
        f"no call lists the generators, so '{name}' is not checked; nor can its length be given "
        "(a scripted title was 120 frames, T54)"]
    sha = plan_sha("insert_generator", pin.unique_id, tl.GetUniqueId(), kind, name, at, before)
    out.update(kind=kind, name=name, frame=frame, timecode=timecode, under=risk,
               later=len(later), inserted=None, changed=[], changed_counts={}, returned=None,
               plan_sha=sha, dry_run=dry_run, exit_status=0)
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the items of the timeline differ); run "
                      "the dry run again")
    if out["policy_warnings"]:
        snapshot.timeline(project, tl)
    others = _others(project, tl.GetUniqueId())
    snap = api.UISnapshot(resolve, project)
    with snap, api.timeline_current(resolve, project, tl):
        _ready(resolve, pm, pin, tl, before, check_cancel)
        playhead = api._safe_call(tl, "GetCurrentTimecode")
        try:
            _park(tl, timecode, check_cancel)
            try:
                got = getattr(tl, GENERATORS[kind])(name)
            except Exception as e:
                got = f"{type(e).__name__}: {e}"
            uid = api._safe_call(got, "GetUniqueId")
            out["returned"] = ({"name": api._safe_call(got, "GetName"), "unique_id": uid} if uid
                               else got if isinstance(got, (bool, str)) else got and repr(got))
            after = _read_after(tl)
        finally:
            framewrite._playhead_back(tl, playhead, out)
    out["ui_restore_problems"] += snap.problems
    _check_others(project, tl.GetUniqueId(), others, out)
    if after is not None:
        hits = [u for u, r in after.items() if u not in before and r["start"] == at
                and not r["clip"] and r["track"].startswith("V")]
        hits = [u for u in hits if u == uid] if len(hits) > 1 else hits
        if hits:
            out["inserted"] = {**after[hits[0]], "frames": after[hits[0]]["end"] - at}
        changed = _changes(before, {u: r for u, r in after.items() if u not in hits})
        out["changed"] = changed[:MAX_CHANGES]
        out["changed_counts"] = {w: n for w in ("moved", "cut", "new", "gone")
                                 for n in [sum(c["what"] == w for c in changed)] if n}
    if not out["inserted"] and (after is None or out["changed"]):
        out["before_any_retry"] = ("the timeline " + (
            "could not be read after the call" if after is None else
            "changed and no new generator starts at the frame") +
            ": look at it in Resolve first, since a retry inserts again")
    failed = not out["inserted"] or out["leaks"] or out["ui_restore_problems"]
    out["exit_status"] = 1 if failed else 2 if out["changed"] else 0
    return out


def _counts(layout):
    out = {}
    for r in layout.values():
        out[r["track"]] = out.get(r["track"], 0) + 1
    return out


def _spans(layout):
    """{track: [[start, end]]} with items that touch merged: what the track covers, whichever way
    it is cut."""
    out = {}
    for r in sorted(layout.values(), key=lambda r: (r["track"], r["start"], r["end"])):
        spans = out.setdefault(r["track"], [])
        if spans and r["start"] <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], r["end"])
        else:
            spans.append([r["start"], r["end"]])
    return out


def _wait_for_cuts(project, was, returned, check_cancel):
    """(the last read_job row, whether the job was seen to run or end after the call). A cancel
    ends the wait and not the job."""
    seen, start = False, time.monotonic()
    while True:
        job = resolve21.read_job(project, "scene_cuts")
        state = resolve21._job_state(job["status"])
        # A stale Inactive can come before the job shows (workflows._wait_for_captions).
        seen = seen or bool(state) and (state not in JOB_ENDED or
                                        state not in (was, "inactive"))
        waited = time.monotonic() - start
        if (seen and state in JOB_ENDED) or \
                waited >= (JOB_WAIT_S if seen else JOB_START_S if returned else 0):
            return job, seen
        try:
            if seen:
                resolve21._poll_status(project, resolve21.JOB_CALLS["scene_cuts"], check_cancel,
                                       timeout_s=JOB_WAIT_S - waited, poll_s=JOB_POLL_S,
                                       ends=("inactive",))
            elif check_cancel:
                check_cancel()
        except Exception:  # check_cancel's: the outcome must still be read and journalled
            return resolve21.read_job(project, "scene_cuts"), seen
        time.sleep(JOB_POLL_S)


def scene_cuts(resolve, project_name, timeline, dry_run=False, project_id=None,
               check_cancel=None, expect_sha=None):
    """Timeline.DetectSceneCuts: Resolve finds the scene changes in the picture and cuts the
    items there. The call takes no track, item, range or threshold.

    `outcome` is what the job's status and the timeline show: complete (the job was seen to run or
    to turn Complete), failed, cancelled, running (it still ran when the wait ended, so the counts
    are not final), not started, or unconfirmed (nothing ties the status to this call). `counts`
    has the items per track before and after. What each track covers must be as before, since a
    cut moves nothing. Refused: a timeline with no video clip, a render in progress, a job status
    that cannot be read or shows a job under way. exit_status: 1 for failed, cancelled and not
    started, a track that covers other frames or a leak; 2 for running and unconfirmed."""
    pm, project, pin, tl, before, out = _open(resolve, project_name, project_id, timeline,
                                              "the cuts")
    clips = sum(r["clip"] and r["track"].startswith("V") for r in before.values())
    if not clips:
        raise Refused(f"'{tl.GetName()}' has no video clip to look for scene cuts in")
    job = resolve21.read_job(project, "scene_cuts")
    was = resolve21._job_state(job["status"])
    if not was:
        raise Refused(f"{job['reason']}, so whether the job runs or ended could not be told")
    if was not in JOB_ENDED:
        raise Refused(f"a scene cut job already reads {job['status']['JobStatus']}; wait for it "
                      "(job_status)")
    if api._safe_call(project, "IsRenderingInProgress") is not False:
        raise Refused("a render is running in Resolve, or whether one is could not be read")
    out["warnings"] += [
        f"Resolve cuts the {clips} video clip(s) of '{tl.GetName()}' wherever it sees a scene "
        "change: the call takes no track, range or threshold, and no tool here joins them again. "
        "Raw item numbers after a cut change"]
    sha = plan_sha("scene_cuts", pin.unique_id, tl.GetUniqueId(), before)
    out.update(counts={"before": _counts(before), "after": None}, added=None, job_before=job,
               job=None, outcome=None, problems=[], returned=None, plan_sha=sha, dry_run=dry_run,
               exit_status=0)
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the items of the timeline differ); run "
                      "the dry run again")
    if out["policy_warnings"]:
        snapshot.timeline(project, tl)
    others = _others(project, tl.GetUniqueId())
    snap = api.UISnapshot(resolve, project)
    with snap, api.timeline_current(resolve, project, tl):
        _ready(resolve, pm, pin, tl, before, check_cancel)
        try:
            out["returned"] = tl.DetectSceneCuts()
        except Exception as e:
            out["returned"] = f"{type(e).__name__}: {e}"
        out["job"], seen = _wait_for_cuts(project, was, out["returned"], check_cancel)
        after = _read_after(tl)
    out["ui_restore_problems"] = snap.problems
    _check_others(project, tl.GetUniqueId(), others, out)
    state = resolve21._job_state(out["job"]["status"])
    if state and state not in JOB_ENDED:
        out["outcome"] = "running"
    elif seen and state in ("complete", "failed", "cancelled"):
        out["outcome"] = state
    else:
        out["outcome"] = ("not started" if out["returned"] is not True and not seen
                          and after == before else "unconfirmed")
    if after is None:
        out["problems"].append("the timeline could not be read after the call")
    else:
        out["counts"]["after"] = _counts(after)
        out["added"] = len(after) - len(before)
        covers = _spans(after)
        moved = [t for t, s in _spans(before).items() if covers.get(t) != s]
        if moved:
            out["problems"].append(f"{', '.join(moved)} no longer cover(s) the frames covered "
                                   "before, which a cut would not change")
    if out["problems"] or out["leaks"] or out["ui_restore_problems"] or out["outcome"] in (
            "failed", "cancelled", "not started"):
        out["exit_status"] = 1
    elif out["outcome"] != "complete":
        out["exit_status"] = 2
    return out
