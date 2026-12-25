"""
rpresolve.mcp.tools_write: tools that add to a Resolve project, and
deliver_captions, which adds a file beside a render.

The rules every write tool keeps:
- The call names the project (project, and project_id when known); the
  open project must match, and is re-checked before every change.
- Warn and snapshot, never refuse for policy alone (decision of 2026-12-10). A
  write that reaches past what these tools made (a timeline not ending
  ' [auto]', a project that is not fresh, a clip's other description or pixel
  aspect ratio, an online clip with relink's online) returns its cases as
  policy_warnings, which _go puts into warnings and at the head of the summary.
  A real run first takes a snapshot (rpresolve.snapshot): a copy of the
  timeline, or a .drp of the project for pool-clip and project writes. A
  failed snapshot stops the write; each one is journalled before the write
  goes on and named in the result. Input and integrity checks stay refusals.
- dry_run defaults to true and returns a plan_sha. A real run must pass
  that plan_sha, and is refused when the plan has changed since.
- A delete takes one named thing, or the few the call lists, and never "all". A copy that
  holds the thing is made first, and what is beside it is read back too.
- Every run holds the cross-process lock; a real run is journalled
  (journal.py) before it touches Resolve and after.

deliver_captions never connects to Resolve, so it names no project and
takes no lock. It keeps the rest: it writes <stem>.srt beside a render
(never over a file, never inside a git working tree) and moves Resolve's
TTML to the Trash, so it plans first, runs only with the dry run's
plan_sha, and is journalled.
"""

import os

from .. import card as rpcard
from .. import cli
from .. import api, attributes, cmd_assemble, cmd_effect, cmd_vertical, effects, framewrite, grade, gradewrite, powergrade, deliver, delivercheck, ledgercheck, render, resolve21, settingsguard, syncbuild, timelineedit, workflows
from .. import detect as rpdetect
from .. import ingest as rpingest
from .. import camerabins, clipkeywords, cliptranscript, retag
from .. import overlay_fresh, proxies as rpproxies, relink as rprelink, trimreview
from . import journal
from .. import snapshot, traps
from .registry import WRITE, Tool

DESTRUCTIVE = {**WRITE, "destructiveHint": True}
from .tools_offline import (PAGING, REVIEW_PROPS, _abs, _existing, _limit, _page,
                            deliver_config, destination_keys)

WRITE_LOCK_WAIT = 30.0

# queue_render once took a render preset (preset, with output_dir and custom_name). A call
# that still passes one hears what to pass now, not just "unknown property".
QUEUE_RENDER_RETIRED = {
    "preset": "The render presets are gone: queue_render queues for a delivery destination. "
              "Pass 'destination' (a key in the config's destinations, such as youtube_16x9 or "
              "client_master) with 'name' and 'target_dir'.",
    "output_dir": "It went with the presets. Pass 'destination' with 'target_dir' (the folder) "
                  "and 'name' (the file name parts).",
    "custom_name": "It went with the presets. Pass 'destination' with 'name'; the house rule "
                   "names the file from those parts.",
}


def _require_sha(args):
    if not args["dry_run"] and not args.get("plan_sha"):
        raise workflows.Refused("a real run needs the plan_sha from a dry run of the same "
                                "call; run it with dry_run true first and review the plan.")


def _journalled(tool, args, run, wid_box=None):
    """Run a real write between a started and a finished journal line."""
    record = {k: v for k, v in args.items() if k not in ("offset", "limit")}
    project = ({"name": args["project"], "id": args.get("project_id")} if "project" in args
               else None)
    wid = journal.start(tool, project, record)
    if wid_box is not None:
        wid_box.append(wid)
    taken = []

    def on_snapshot(rec):  # journalled before the write goes on; a failed line stops it
        journal.note(wid, tool, "snapshot", rec)
        taken.append(rec)

    try:
        with snapshot.recording(on_snapshot):
            result = run()
    except BaseException as e:
        done = {k: getattr(e, k) for k in ("relinked", "stabilized", "effects_added", "keywords_written", "moved", "retagged", "queued", "undo")
                if getattr(e, k, None)}
        if taken:
            done["snapshot"] = taken
        warn = journal.finish(wid, tool, "error", f"{type(e).__name__}: {e}", done or None)
        if warn:
            e.args = (f"{e} ({warn})",) + e.args[1:]
        raise
    if taken:
        result["snapshot"] = taken
        result["summary"] = (result.get("summary") or "") + "; SNAPSHOT taken first: " + "; ".join(
            f"timeline '{t['name']}' (id {t['unique_id']})" if t["kind"] == "timeline"
            else f"project exported to {t['path']}" for t in taken)
    status = {0: "ok", 2: "needs_review"}.get(result.get("exit_status"), "failed")
    warn = journal.finish(wid, tool, status, result.get("summary"),
                          {k: result.get(k) for k in ("counts", "would_create", "created",
                                                      "applied", "left_behind", "plan_sha",
                                                      "settings_drift_rows", "relinked", "stabilized", "keywords_written", "moved", "retagged", "queued", "undo",
                                                      "snapshot", "warnings", "way_back",
                                                      "deleted")
                           if k in result})
    result["journal"] = {"id": wid, "path": journal.path()}
    if warn:
        result["journal"]["warning"] = warn
    return result


def _project(ctx, args):
    """The open project, for the trap checks; None for a tool that names no project."""
    if ctx is None or "project" not in args:
        return None
    pm = api._safe_call(ctx.session.get(), "GetProjectManager")
    return api._safe_call(pm, "GetCurrentProject")


def _go(tool, args, run, ctx=None, wid_box=None):
    """A dry run, or a journalled real run, with its policy warnings made loud: each goes
    into the result's warnings and leads the summary. A dry run also gets the warnings of
    the known traps that bite this tool (rpresolve.traps) and remembers which timeline was
    current; the real run is refused right before the write when another one is."""
    project = _project(ctx, args)
    pinned = []

    def guarded():
        if project is not None:
            pinned.append(traps.check_pin(args.get("plan_sha"), project))
        return run()

    r = run() if args["dry_run"] else _journalled(tool, args, guarded, wid_box)
    extra = [w for w in pinned if w]
    if project is not None and args["dry_run"]:
        traps.remember(r.get("plan_sha"), project)
        extra = traps.warnings_for(tool, args, r, project)
    if extra:
        r["warnings"] = list(r.get("warnings") or []) + extra
        r["summary"] = (r.get("summary") or "") + "".join(f" TRAP {w}" for w in extra)
    policy = r.pop("policy_warnings", None) or []
    if policy:  # last in warnings and first in the summary: a snapshot comes before anything
        r["warnings"] = list(r.get("warnings") or []) + policy
        r["summary"] = " ".join(f"WARNING: {w}." for w in policy) + " " + (r.get("summary") or "")
    return r


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------

def ingest(args, ctx):
    _require_sha(args)
    targets = [_abs(p, "paths") for p in args["paths"]]
    ctx.check_cancel()
    rows, missing = rpdetect.detect_paths(targets)  # offline, before the lock

    def run():
        return _summarised(workflows.ingest(
            ctx.session.get(), args["project"], targets, parent=args["parent"],
            dry_run=args["dry_run"], project_id=args.get("project_id"), rows=rows,
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha")))

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("ingest", args, run, ctx)
    r["missing"] = missing
    if not args["dry_run"]:  # the proxies outlive this call; link_proxies attaches them
        r["proxies"] = rpproxies.start(args["project"], [
            x["path"] for x in r["results"] if x["result"] in ("imported", "tagged")])
    # One row per file: the result, plus the plan's camera, profile and reason
    # (why a file is skipped, sent to Review, or needs conforming).
    by_path = {e["path"]: e for e in r.pop("plan")}
    rows = [{**x, **{k: by_path.get(x["path"], {}).get(k) for k in ("camera", "profile", "reason")}}
            for x in r.pop("results")]
    page = _page(rows, args)
    r["results"] = page.pop("rows")
    r.update(page)
    return r


def _summarised(r):
    c = ", ".join(f"{n} {k}" for k, n in sorted(r["counts"].items()))
    verb = "would" if r["dry_run"] else "did"
    r["summary"] = (f"ingest into '{r['project']['name']}' {verb}: {c}" +
                    (f"; {len(r['flagged'])} need a person" if r["flagged"] else "") +
                    ("" if not r["dry_run"] else
                     ". Nothing to do." if all(e["action"] == rpingest.SKIP for e in r["plan"])
                     else f". To run it, call again with dry_run false and plan_sha "
                          f"{r['plan_sha']}."))
    return r


# ---------------------------------------------------------------------------
# cut
# ---------------------------------------------------------------------------

def cut(args, ctx):
    _require_sha(args)
    manifest = _existing(args["manifest"], "manifest")
    ctx.check_cancel()
    # offline, before the lock
    gate = workflows.cut_gate(manifest, args.get("clips"), audio=args["audio"],
                              force=args["force"],
                              exclude=args.get("exclude") and _abs(args["exclude"], "exclude"))

    def run():
        r = workflows.cut(ctx.session.get(), args["project"], manifest, prefix=args["prefix"],
                          force=args["force"], audio=args["audio"],
                          make_9x16=args["make_9x16"], dry_run=args["dry_run"],
                          project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
                          expect_sha=args.get("plan_sha"), gate=gate,
                          aspects=args.get("aspects"))
        r["created"] = [x["name"] for x in r["results"] if x.get("ok")]
        blocked = r["gate"]["blocked"]
        if r["dry_run"]:
            bars = sorted({x["timeline"] for x in r["reframes"] if x["bars"]})
            r["summary"] = (f"cut would create {len(r['would_create'])} timeline(s) in "
                            f"'{r['project']['name']}'" +
                            (f", {len(r['skipped_existing'])} already exist" if
                             r["skipped_existing"] else "") +
                            (f"; {len(blocked)} clip(s) {'forced past' if r['gate']['forced'] else 'blocked by'} "
                             "endcheck" if blocked else "") +
                            _unreframed(r["unreframed"]) + _refused(r["refused"]) +
                            (f"; BARS (the picture does not fill the frame) on {', '.join(bars)}"
                             if bars else "") +
                            (f"; {r['exclude_note']}" if r["exclude_note"] else "") +
                            f". To run it, call again with dry_run false and plan_sha "
                            f"{r['plan_sha']}.")
        else:
            bad = [f"{x['name']} ({x['reason']})" if x.get("reason") else x["name"]
                   for x in r["results"]
                   if not x.get("ok") and not x.get("unreframed") and not x.get("refused")]
            bars = [x["name"] for x in r["results"] if x.get("bars")]
            r["summary"] = (f"cut created {len(r['created'])} timeline(s) in "
                            f"'{r['project']['name']}'" +
                            (f"; FAILED: {', '.join(bad)}" if bad else "") +
                            (f"; LEFT BEHIND (each exists as its failed build left it; delete "
                             f"before a re-run): {', '.join(r['left_behind'])}"
                             if r["left_behind"] else "") +
                            _unreframed([f"{x['name']}: {x['reason']}" for x in r["results"]
                                         if x.get("unreframed")]) +
                            _refused([f"{x['name']}: {x['reason']}" for x in r["results"]
                                      if x.get("refused")]) +
                            (f"; BARS (the picture does not fill the frame) on {', '.join(bars)}"
                             if bars else "") +
                            settingsguard.clause(r.get("settings_drift_rows")) +
                            (f"; {r['exclude_note']}" if r["exclude_note"] else "") +
                            ("; the UI was not fully restored" if r["ui_restore_problems"]
                             else ""))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("cut", args, run, ctx)


def _unreframed(names):
    return (f"; UNREFRAMED (not built): {'; '.join(names)}" if names else "")


def _refused(names):
    return (f"; REFUSED (not built): {'; '.join(names)}" if names else "")


# ---------------------------------------------------------------------------
# duplicate_timeline_auto, apply_grade, queue_render
# ---------------------------------------------------------------------------

def _how(r):
    return ("" if not r["dry_run"] else _other_tracks(r) + f". To run it, call again with "
            f"dry_run false and plan_sha {r['plan_sha']}.")


def _other_tracks(r):
    """A dry run's warning when the timeline has items on video tracks it does not touch: a
    montage built with a scale-window or crop-window is on V2 and V1 holds only plates."""
    tl = r.get("timeline")  # a name, for the tools that build a timeline
    other = tl.get("other_tracks") if isinstance(tl, dict) else None
    if not other:
        return ""
    where = ", ".join(f"V{t} holds {n}" for t, n in sorted(other.items()))
    return (f"; CHECK THE TRACK: this is V{r['timeline']['track']} and {where} (a montage "
            "built with a scale-window or crop-window is on V2, V1 holds only its plates; "
            "pass track 2 for the montage)")


def _ui(r):
    return "; the UI was not fully restored" if r["ui_restore_problems"] else ""


def _not_clean(r):
    """The summary of a real queue_render that did not come out clean. A
    job that was queued but reads back different stays in Resolve's render
    queue, so it is not called FAILED: Render All would render it."""
    if r.get("job"):
        return (f"queued job {r['job'].get('JobId')} but Resolve holds different values: " +
                "; ".join(r["readback_problems"]) + ". The job stays in the render queue, NOT "
                "started: remove it or check it before rendering" + _ui(r))
    return ("queue_render FAILED, nothing queued: " +
            "; ".join(r["warnings"][:1] + r["readback_problems"]) + _ui(r))


def duplicate_timeline_auto(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.duplicate_auto(ctx.session.get(), args["project"], args["timeline"],
                                     args.get("new_name"), dry_run=args["dry_run"],
                                     project_id=args.get("project_id"),
                                     expect_sha=args.get("plan_sha"))
        o = r["origin"]
        if r["dry_run"]:
            r["summary"] = (f"would duplicate '{o['name']}' ({o['items']} item(s)) as "
                            f"'{r['new_name']}'" + _how(r))
        else:
            r["summary"] = (f"duplicated '{o['name']}' as '{r['new_name']}'" +
                            (f"; {len(r['mismatches'])} track(s) differ from the origin"
                             if r["mismatches"] else "; every item matches the origin") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("duplicate_timeline_auto", args, run, ctx)


def set_current_timeline(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.set_current_timeline(ctx.session.get(), args["project"],
                                           args.get("timeline"), args.get("restore_to"),
                                           dry_run=args["dry_run"],
                                           project_id=args.get("project_id"),
                                           expect_sha=args.get("plan_sha"))
        was, to = r["current"]["name"], r["target"]["name"]
        if r["dry_run"]:
            r["summary"] = (f"would make '{to}' current (now "
                            f"{repr(was) if was else 'no current timeline'})" + _how(r))
        elif r["previous"] is None:
            r["summary"] = (f"made '{to}' current, read back; there was no current timeline "
                            "to put back")
        else:
            r["summary"] = (f"made '{to}' current, read back; previous was '{r['previous']}' "
                            f"(id {r['previous_unique_id']}). Put it back with restore_to "
                            "that id, or the name if it is unique")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("set_current_timeline", args, run, ctx)


# ---------------------------------------------------------------------------
# set_color_management, timeline_from_clips
# ---------------------------------------------------------------------------

def set_color_management(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.set_color_management(
            ctx.session.get(), args["project"], args.get("preset"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        name = r["project"]["name"]
        if not r["would_change"]:
            r["summary"] = (f"'{name}' already has the '{r['preset']}' settings; nothing to set")
        elif r["dry_run"]:
            r["summary"] = (f"would set {', '.join(r['would_change'])} on '{name}' "
                            f"('{r['preset']}' preset)" + _how(r))
        elif r["failed"]:
            kept = ", ".join(a["key"] for a in r["applied"]) or "none"
            r["summary"] = (f"set_color_management FAILED on {r['failed']['key']}: "
                            f"{r['failed']['problem']} Nothing is rolled back; keys already "
                            f"set and left as they are: {kept}")
        elif r["drift"]:
            r["summary"] = ("set " + ", ".join(a["key"] for a in r["applied"]) + f" on '{name}', "
                            "but Resolve changed something afterwards: " + "; ".join(r["drift"]))
        else:
            r["summary"] = (f"set {', '.join(a['key'] for a in r['applied'])} on '{name}' and "
                            "read each back")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("set_color_management", args, run, ctx)


def settings_set(args, ctx):
    _require_sha(args)

    def run():
        r = resolve21.settings_set(
            ctx.session.get(), args["project"], args["scope"], args["settings"],
            timeline=args.get("timeline"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        where = (f"timeline '{r['timeline']['name']}'" if r["timeline"] else
                 f"project '{r['project']['name']}'")
        todo = ", ".join(f"{p['key']} '{p['now']}' -> '{p['wanted']}'" for p in r["plan"]
                         if p["action"] == "set")
        if not todo:
            r["summary"] = f"nothing to set: {where} has these settings already"
        elif r["dry_run"]:
            r["summary"] = f"would set on {where}: {todo}" + "".join(
                f"; {w}" for w in r["warnings"]) + _how(r)
        else:
            r["applied"] = len(r["taken"])
            r["summary"] = (f"{where}: {len(r['taken'])} of {len(r['would_change'])} setting(s) "
                            f"TAKEN ({', '.join(r['taken']) or 'none'})")
            if r["not_taken"]:
                r["summary"] += "; NOT TAKEN: " + ", ".join(
                    f"{x['name']} reads '{x['detail']['read_back']}', wanted "
                    f"'{x['detail']['wanted']}'" for x in r["results"] if not x["ok"]) + (
                    f"; Resolve answered {r['returned']}, and what it took stays")
            if r["also_changed"]:
                r["summary"] += "; ALSO CHANGED, not asked for: " + ", ".join(
                    f"{c['key']} '{c['before']}' -> '{c['after']}'" for c in r["also_changed"])
            r["summary"] += (f"; SETTINGS CHANGED ELSEWHERE: {', '.join(r['leaks'])}"
                             if r["leaks"] else "; no other settings changed elsewhere") + "".join(
                                 f"; {w}" for w in r["warnings"]) + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("settings_set", args, run, ctx)


def timeline_from_clips(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.timeline_from_clips(
            ctx.session.get(), args["project"], args["name"], bin=args.get("bin"),
            clips=args.get("clips"), order=args["order"], dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"), fps=args.get("fps"), width=args.get("width"),
            height=args.get("height"))
        n, skipped, conf = len(r["plan"]), len(r["skipped"]), len(r["conformed"])
        extra = ((f"; {skipped} item(s) in the bin skipped (not placeable)" if skipped else "") +
                 (f"; {conf} clip(s) at another frame rate than the timeline, conformed by "
                  "Resolve to real time" if conf else ""))
        if r["dry_run"]:
            r["summary"] = (f"would build '{r['timeline']}' from {n} clip(s), "
                            f"{r['total_frames']} frames at {r['rate']} fps, in {r['order']} "
                            f"order, in the open bin '{r['lands_in_bin']}'" + extra + _how(r))
        elif r["problems"]:
            r["summary"] = (f"timeline_from_clips FAILED: '{r['timeline']}' was made but does "
                            "not match the plan, and is left in the project for you to check or "
                            "delete: " + "; ".join(r["problems"][:2]) + _ui(r))
        else:
            r["summary"] = (f"built '{r['timeline']}' from {n} clip(s), every item read back in "
                            "order" + extra + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("timeline_from_clips", args, run, ctx)
    page = _page(r["plan"], args)
    r["plan"] = page.pop("rows")
    r.update(page)
    return r


def import_timeline(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.import_timeline(
            ctx.session.get(), args["project"], args["name"], args["file"],
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"),
            exclude=args.get("exclude") and _abs(args["exclude"], "exclude"))
        n = sum(1 for e in r["events"] if e["kind"] == "video")
        na = len(r["events"]) - n
        nt = len(r["transitions"])
        what = f"{n} video clip(s), {na} audio clip(s) and {nt} transition(s) at {r['rate']} fps"
        excl = ("; " + r["exclude_note"] if r["exclude_note"] else "") + (
            f"; {len(r['unchecked'])} event(s) could not be matched to a file and were not "
            "checked against the exclude list" if r["unchecked"] else "")
        missing = (f"; {len(r['media_missing'])} media file(s) missing" if r["media_missing"]
                   else "") + excl
        if r["dry_run"]:
            r["summary"] = (f"would import '{os.path.basename(r['file'])}' as '{r['timeline']}': "
                            f"{what}, source clips into the open bin '{r['lands_in_bin']}'" +
                            missing + _how(r))
        elif r["problems"]:
            r["summary"] = (f"import_timeline FAILED: '{r['timeline']}' was made but does not "
                            "match the file, and is left in the project for you to check or "
                            "delete: " + "; ".join(r["problems"][:2]) + excl + _ui(r))
        else:
            kinds = sorted({t["placed_as"] for t in r["transitions"] if t.get("placed_as")})
            r["summary"] = (f"imported '{r['timeline']}': {what}; every video clip read back at "
                            "its record position" +
                            (f", every transition in place (placed as {', '.join(kinds)})"
                             if nt else "") +
                            excl + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("import_timeline", args, run, ctx)
    page = _page(r["events"], args)
    r["events"] = page.pop("rows")
    r.update(page)
    return r


def apply_grade(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.apply_grade(ctx.session.get(), args["project"], args["timeline"],
                                  lut=args.get("lut"), drx=args.get("drx"), track=args["track"],
                                  items=args.get("items"), overwrite=args["overwrite"],
                                  dry_run=args["dry_run"], project_id=args.get("project_id"),
                                  check_cancel=ctx.check_cancel,
                                  expect_sha=args.get("plan_sha"))
        g, tl = r["grade"], r["timeline"]["name"]
        what = (f"LUT {os.path.basename(g['path'])} on node {g['node']}" if g["kind"] == "lut"
                else f"{os.path.basename(g['path'])} (mode {g['mode']})")
        over = sum(1 for t in r["targets"] if t.get("overwrites"))
        skipped = f"; {len(r['refused'])} item(s) refused" if r["refused"] else ""
        if r["dry_run"]:
            r["summary"] = (f"would apply {what} to {len(r['targets'])} item(s) on '{tl}'" +
                            (f", replacing {over} existing grade(s)" if over else "") +
                            skipped + _how(r))
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            r["summary"] = (f"applied {what} to {ok} of {len(r['results'])} item(s) on '{tl}'" +
                            skipped +
                            (f"; GRADE LEAKED to {len(r['leaks'])} item(s) elsewhere"
                             if r["leaks"] else "; no other timeline changed") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("apply_grade", args, run, ctx)


def reframe_apply(args, ctx):
    _require_sha(args)
    plan = _abs(args["plan"], "plan")

    def run():
        r = workflows.reframe_apply(ctx.session.get(), args["project"], args["timeline"], plan,
                                    track=args["track"], items=args.get("items"),
                                    allow_bars=args["allow_bars"], dry_run=args["dry_run"],
                                    project_id=args.get("project_id"),
                                    check_cancel=ctx.check_cancel,
                                    expect_sha=args.get("plan_sha"))
        tl, n = r["timeline"]["name"], len(r["targets"])
        rest = (f"; {len(r['unchanged'])} unchanged" if r["unchanged"] else "") + \
               (f"; {len(r['refused'])} refused" if r["refused"] else "")
        if any("squeeze" in w for w in r["warnings"]):
            rest += "; squeezed items: the anamorphic transform is unchecked live, look at them"
        if r["dry_run"]:
            r["summary"] = (f"would set Zoom, Pan and Tilt on {n} item(s) on '{tl}' V"
                            f"{r['timeline']['track']}{rest}" + _how(r))
        elif not n:
            r["summary"] = f"nothing to write on '{tl}'{rest}"
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            r["applied"] = ok
            r["summary"] = (f"set and read back the framing of {ok} of {len(r['results'])} "
                            f"item(s) on '{tl}'{rest}" +
                            (f"; FRAMING LEAKED to {len(r['leaks'])} item(s) elsewhere"
                             if r["leaks"] else "; no other timeline changed"))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("reframe_apply", args, run, ctx)


def transform_apply(args, ctx):
    _require_sha(args)
    newer = any(k in attributes.PROPERTY_KEYS for e in args["items"] for k in e)

    def run_properties():
        r = attributes.set_properties(
            ctx.session.get(), args["project"], args["timeline"], args["items"],
            track=args["track"], dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        r["summary"] = _items_summary(r, "set the properties of", "set the properties of",
                                      "transform", what="properties or grade")
        for x in r["results"]:
            if not x["ok"]:
                d = x["detail"]  # text when the item's colour group moved (T67)
                short = (isinstance(d, dict) and d.get("returned") is True
                         and d["differs"] and not d["also_changed"])
                r["summary"] += f"; #{x['index']} {x['name']} FAILED: " + (", ".join(
                    f"{p} reads {v['read_back']}, asked {v['asked']}"
                    for p, v in d["differs"].items()) + (
                        " (the rest reads as asked)" if len(d["differs"]) < len(d["read_back"])
                        else "") if short else str(d))
        return r

    def run():
        r = workflows.transform_apply(ctx.session.get(), args["project"], args["timeline"],
                                      args["items"], track=args["track"],
                                      dry_run=args["dry_run"], project_id=args.get("project_id"),
                                      check_cancel=ctx.check_cancel,
                                      expect_sha=args.get("plan_sha"))
        tl, n = r["timeline"]["name"], len(r["targets"])
        rest = (f"; {len(r['unchanged'])} unchanged" if r["unchanged"] else "") + \
               (f"; {len(r['warnings'])} warning(s), read them" if r["warnings"] else "")
        if r["dry_run"]:
            r["summary"] = (f"would set the transform of {n} item(s) on '{tl}' V"
                            f"{r['timeline']['track']}{rest}" + _how(r))
        elif not n:
            r["summary"] = f"nothing to write on '{tl}'{rest}"
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            r["applied"] = ok
            r["summary"] = (f"set and read back the transform of {ok} of {len(r['results'])} "
                            f"item(s) on '{tl}'{rest}" +
                            (f"; TRANSFORM LEAKED to {len(r['leaks'])} item(s) elsewhere"
                             if r["leaks"] else "; no other timeline changed"))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("transform_apply", args, run_properties if newer else run, ctx)


def _items_summary(r, doing, done, tool, what="grade"):
    """The summary of the per-item writes (cdl_apply, copy_grade, color_versions,
    item_effect_set); what names the thing the leak check compares."""
    tl, n = r["timeline"]["name"], len(r["targets"])
    rest = (f"; {len(r['unchanged'])} unchanged" if r["unchanged"] else "") + \
           (f"; {len(r['warnings'])} warning(s), read them" if r["warnings"] else "")
    if r["dry_run"]:
        return f"would {doing} {n} item(s) on '{tl}' V{r['timeline']['track']}{rest}" + _how(r)
    if not n:
        return f"nothing to write on '{tl}'{rest}"
    ok = sum(1 for x in r["results"] if x["ok"])
    r["applied"] = ok
    return (f"{done} {ok} of {len(r['results'])} item(s) on '{tl}', read back{rest}" +
            (f"; {tool.upper()} LEAKED to {len(r['leaks'])} item(s) elsewhere"
             if r["leaks"] else f"; no other item's {what} changed") + _ui(r))


def cdl_apply(args, ctx):
    _require_sha(args)

    def run():
        r = gradewrite.cdl_apply(ctx.session.get(), args["project"], args["timeline"],
                                 args["items"], track=args["track"], dry_run=args["dry_run"],
                                 project_id=args.get("project_id"),
                                 check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        r["summary"] = _items_summary(r, "set the CDL of", "set the CDL of", "cdl")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("cdl_apply", args, run, ctx)


def copy_grade(args, ctx):
    _require_sha(args)

    def run():
        r = gradewrite.copy_grade(ctx.session.get(), args["project"], args["timeline"],
                                  args["source"], args["targets"], track=args["track"],
                                  overwrite=args["overwrite"], dry_run=args["dry_run"],
                                  project_id=args.get("project_id"),
                                  check_cancel=ctx.check_cancel,
                                  expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        src = r["source"]
        r["summary"] = _items_summary(r, f"copy the grade of #{src['index']} {src['name']} to",
                                      f"copied the grade of #{src['index']} to", "grade")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("copy_grade", args, run, ctx)


def color_versions(args, ctx):
    _require_sha(args)

    def run():
        action = args["action"]
        r = gradewrite.color_versions(
            ctx.session.get(), args["project"], args.get("timeline"), action,
            args.get("items"), track=args["track"], name=args.get("name"),
            take=args.get("take"), group=args.get("group"), new_name=args.get("new_name"),
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        if action == "create_group":
            where = f"colour group '{r['group']}' in '{r['project']['name']}'"
            r["summary"] = (
                f"would create the {where}" + _how(r) if r["dry_run"] else
                (f"CREATE_GROUP FAILED: the project's group list does not show the {where}"
                 if r["exit_status"] else f"created the {where}, read back from its group "
                 "list") + ("" if r["returned"] else " (AddColorGroup answered nothing)")
                + _ui(r))
            return r
        if action == "delete_group":
            where = f"colour group '{r['group']}' in '{r['project']['name']}'"
            held = (f"{r['clips']} clip(s)" + "".join(
                f"{', ' if i else ' ('}{n} on '{t}'" for i, (t, n) in enumerate(
                    list(r["clips_by_timeline"].items())[:10]))
                + (")" if r["clips"] else ""))
            nodes = " and ".join(f"{'UNREAD' if r[k] is None else r[k]} {w}-clip node(s)"
                                 for k, w in (("pre_clip_nodes", "pre"),
                                              ("post_clip_nodes", "post")))
            if r["dry_run"]:
                r["summary"] = (f"would DELETE the {where}: it ungroups {held}, and its shared "
                                f"grades ({nodes}) go with it" + _how(r))
                return r
            row = r["results"][0]
            d, dark = row["detail"], r["grades_not_read"]
            r["applied"] = int(row["ok"])
            r["summary"] = (
                (f"deleted the {where}, read back: {held} ungrouped" if row["ok"] else
                 f"DELETE_GROUP FAILED on the {where}: " + (d.get("unread") or (
                     "it is still listed" if d["listed"] else
                     f"still in a group: {', '.join(d['still_grouped'][:10])}"))
                 + f" (the call answered {d['returned']})")
                + (f"; ALSO CHANGED: {', '.join(r['leaks'][:10])}" if r["leaks"] else
                   "" if d.get("unread") else
                   "; nothing else that was read changed, but the grades of "
                   f"{dark['clips']} of its clip(s) and of {dark['groups']} other group(s) did "
                   "NOT READ" if any(dark.values()) else
                   "; no other group and no clip's own grade changed")
                + _ui(r))
            return r
        key = {"select_take": "take", "assign_group": "group",
               "remove_from_group": None}.get(action, "name")
        what = action.replace("_", " ") + (f" '{args.get(key)}'" if key else "") + (
            f" to '{args['new_name']}'" if action == "rename_version" else "")
        r["summary"] = _items_summary(r, f"{what} on", f"did {what} on", "grade") + (
            f"; {r['way_back']}" if r.get("way_back") else "")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("color_versions", args, run, ctx)


def item_effect_set(args, ctx):
    _require_sha(args)

    def run():
        r = effects.effect_set(
            ctx.session.get(), args["project"], args["timeline"], args["action"],
            args["items"], track=args["track"], category=args.get("category"),
            effect_id=args.get("effect_id"), index=args.get("index"),
            to_index=args.get("to_index"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        named = (f"'{args['effect_id']}'" if args.get("effect_id") else
                 f"{args.get('category')} effect {args.get('index')}")
        what = {"add": f"add the {args.get('category')} effect {named} to",
                "remove": f"REMOVE {named} from",
                "move": f"move {named} to index {args.get('to_index')} on"}.get(
                    args["action"], f"{args['action']} {named} on")
        r["summary"] = _items_summary(r, what, f"did {what}", "effect", what="effects") + (
            f"; {r['way_back']}" if r.get("way_back") else "")
        if args["action"] == "add" and r["targets"]:
            r["summary"] += ("; an added effect has its default settings, and its settings "
                             "are a screen step")
        unsure = [x["index"] for x in r["results"] if isinstance(x["detail"], dict)
                  and x["detail"].get("before_any_retry")]
        if unsure:
            r["summary"] += (f"; AN EFFECT WAS OR MAY HAVE BEEN ADDED TO ITEM(S) {unsure} AND "
                             "DOES NOT READ BACK: look at each in Resolve before any retry, "
                             "which adds another copy (remove takes one out by category and index)")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("item_effect_set", args, run, ctx)


def output_blanking(args, ctx):
    _require_sha(args)

    def run():
        action, b = args["action"], args.get("blanking")
        r = attributes.output_blanking(
            ctx.session.get(), args["project"], args["timeline"], action, args.get("items"),
            blanking=b and {s: b[s.lower()] for s in attributes.SIDES}, track=args["track"],
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        bars = b and "top {top}, bottom {bottom}, left {left}, right {right}".format(**b)
        if action != "set_timeline":
            what = ("put the timeline's output blanking back on" if b is None else
                    f"set an output blanking of its own ({bars}) on")
            r["summary"] = _items_summary(r, what, f"did {what}", "output blanking",
                                          what="blanking")
            return r
        where = f"the output blanking of '{r['timeline']['name']}'"
        if r["dry_run"]:
            r["summary"] = (f"{where} is already {bars}" if r["unchanged"] else
                            f"would set {where} to {bars}, seen on every item that uses the "
                            "timeline's") + _how(r)
        elif not r["results"]:
            r["summary"] = f"nothing to write: {where} is already {bars}"
        else:
            r["applied"] = int(r["results"][0]["ok"])
            r["summary"] = (
                (f"set {where} to {bars}, read back" if r["applied"] else
                 f"FAILED to set {where}: the picture's edges from the top left corner read "
                 f"{r['results'][0]['detail']['read_back']}, asked {r['edges']}")
                + (f"; BLANKING LEAKED to {len(r['leaks'])} other timeline(s) or item(s)"
                   if r["leaks"] else "; no other timeline's and no item's own changed")
                + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("output_blanking", args, run, ctx)


def copy_attributes(args, ctx):
    _require_sha(args)

    def run():
        r = attributes.copy_attributes(
            ctx.session.get(), args["project"], args["timeline"], args["source"],
            args["targets"], args["attributes"], track=args["track"],
            source_track=args.get("source_track"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        src = r["source"]
        what = (f"{', '.join(r['attributes'])} of V{src['track']} #{src['index']} "
                f"{src['name']}")
        if r["dry_run"] or not r["results"]:
            r["summary"] = _items_summary(r, f"paste {what} onto", "", "")
            return r
        r["applied"] = sum(1 for x in r["results"] if x["ok"])
        r["summary"] = (f"pasted {what} onto {r['applied']} of {len(r['results'])} item(s) on "
                        f"'{r['timeline']['name']}' V{r['timeline']['track']}")
        for key, text in (("confirmed", "reads as the source's now"),
                          ("already_matched", "read the same before, so the read cannot tell"),
                          ("unread", "COULD NOT BE READ BACK"),
                          ("differs", "READS DIFFERENTLY FROM THE SOURCE"),
                          ("also_changed", "CHANGED UNASKED"),
                          ("source_changed", "THE SOURCE ITEM CHANGED"),
                          ("not_written", "NOTHING PASTED"),
                          ("before_any_retry", "EFFECTS WERE OR MAY HAVE BEEN ADDED; look at "
                                               "the item in Resolve before any retry")):
            hit = {}
            for x in r["results"]:
                got = x["detail"].get(key) if isinstance(x["detail"], dict) else None
                for a in [""] if got is True or isinstance(got, str) else got or []:
                    hit.setdefault(a, []).append(f"#{x['index']}")
            for a, on in hit.items():
                r["summary"] += f"; {a + ' ' if a else ''}{text} ({', '.join(on)})"
        r["summary"] += (f"; ATTRIBUTES LEAKED to, or moved, {len(r['leaks'])} item(s)"
                         if r["leaks"] else "; no other item changed") + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("copy_attributes", args, run, ctx)


def clip_state(args, ctx):
    _require_sha(args)

    def run():
        r = attributes.clip_state(
            ctx.session.get(), args["project"], args["timeline"], args["action"], args["items"],
            cache=args.get("cache"), track=args["track"], dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        output = {"color_cache": "colour", "fusion_cache": "Fusion"}.get(args["action"])
        what = (f"set the render cache of the {output} output to {r['wanted']} on" if output else
                args["action"])
        r["summary"] = _items_summary(r, what, f"did {what}", "clip state", what="state")
        no = [f"#{x['index']}" for x in r["results"]
              if isinstance(x["detail"], dict) and x["detail"].get("refused")]
        if no:
            r["summary"] += (f"; RESOLVE REFUSED {', '.join(no)}: the call answered False and "
                             "the state reads as before, so set it on screen")
        if args["action"] == "disable" and r["targets"]:
            r["summary"] += ("; a disabled clip is out of the picture and of every render until "
                             "it is enabled")
        if r.get("linked_changed"):
            r["summary"] += ("; LINKED ITEMS SWITCHED ALONG: "
                             + ", ".join(r["linked_changed"][:10]))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("clip_state", args, run, ctx)


def node_set(args, ctx):
    _require_sha(args)

    def run():
        r = gradewrite.node_set(
            ctx.session.get(), args["project"], args["timeline"], args["action"],
            args["items"], track=args["track"], node=args.get("node"),
            node_label=args.get("node_label"), label=args.get("label"),
            color=args.get("color"), cache=args.get("cache"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        named = (f"node {args['node']}" if args.get("node") else
                 f"the node labelled '{args.get('node_label')}'")
        what = {"label": f"label {named} '{args.get('label')}'",
                "color": f"set the colour of {named} to '{args.get('color')}'",
                "cache": f"set the cache mode of {named} to {args.get('cache')}"}.get(
                    args["action"], f"{args['action']} {named}") + " on"
        r["summary"] = _items_summary(r, what, f"did {what}", "node change")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("node_set", args, run, ctx)


def auto_color(args, ctx):
    _require_sha(args)

    def run():
        action = args["action"]
        r = gradewrite.auto_color(
            ctx.session.get(), args["project"], args["timeline"], action, args["items"],
            track=args["track"], dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        what = "apply auto colour to" if action == "apply" else f"{action} the auto colour of"
        r["summary"] = _items_summary(r, what, f"did {what}", "auto colour")
        if action == "apply":
            r["summary"] += (
                f" The item under the playhead ({r['playhead']}) is analysed at that frame, "
                "every other at its first frame (the stub's rule)." if r["dry_run"] else
                "".join(f"; #{x['index']} analysed at {x['detail']['analysed_frame']}"
                        for x in r["results"] if isinstance(x["detail"], dict)
                        and x["detail"].get("analysed_frame")))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("auto_color", args, run, ctx)


def magic_mask(args, ctx):
    _require_sha(args)

    def run():
        action, mode = args["action"], args.get("mode")
        r = gradewrite.magic_mask(
            ctx.session.get(), args["project"], args["timeline"], action, args["items"],
            track=args["track"], mode=mode, dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        r.setdefault("ui_restore_problems", [])
        call = f"CreateMagicMask('{mode}')" if action == "track" else "RegenerateMagicMask()"
        where = f"on '{r['timeline']['name']}' V{r['timeline']['track']}"
        if r["dry_run"]:
            r["summary"] = (
                f"would call {call} on {len(r['targets'])} item(s) {where}"
                + (f"; {len(r['warnings'])} warning(s), read them" if r["warnings"] else "")
                + "; it can take a long time, and nothing will be read back: " + r["note"]
                + _how(r))
        else:
            r["applied"] = sum(1 for x in r["results"] if x["ok"])
            r["summary"] = (
                f"{call} answered True for {r['applied']} of {len(r['results'])} item(s) "
                f"{where}; NOT VERIFIED: {r['note']}"
                + (f"; THE GRADE CHANGED on {len(r['leaks'])} item(s) elsewhere" if r["leaks"]
                   else "; no other item's grade changed") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("magic_mask", args, run, ctx)


def export_frame(args, ctx):
    _require_sha(args)
    path = _abs(args["path"], "path")

    def run():
        r = framewrite.export_frame(ctx.session.get(), args["project"], args["timeline"], path,
                                   frame=args["frame"], roi=args.get("roi"),
                                   max_dimension=args.get("max_dimension"),
                                   quality=args.get("quality"), compare=args.get("compare"),
                                   dry_run=args["dry_run"],
                                   project_id=args.get("project_id"),
                                   check_cancel=ctx.check_cancel,
                                   expect_sha=args.get("plan_sha"))
        where = f"frame {r['frame']} of '{r['timeline']['name']}'"
        if r.get("compare"):
            c, (on, off) = r["compare"], (r["paths"]["on"], r["paths"]["off"])
            what = (", ".join(x["what"] for x in c["switches"] if x["enabled"])
                    + f" of #{c['item']['index']} {c['item']['name']}")
            if r["dry_run"]:
                r["summary"] = (f"would export {where} to {on} as it is and to {off} with "
                                f"{what} switched off, then switch it back on" + _how(r))
            elif r["results"][0]["ok"]:
                r["summary"] = (
                    f"exported {where} to {on} as it is and to {off} with {what} switched off "
                    f"({r['width']}x{r['height']}); the two differ, and {what} is back on, "
                    "read back" + (f"; THE SWITCH LEAKED to {len(r['leaks'])} item(s) elsewhere"
                                   if r["leaks"] else "; no other item changed") + _ui(r))
            else:
                r["summary"] = (
                    f"FAILED the off and on pair of {where}: {r['results'][0]['detail']}"
                    + ("; the two files were written" if r["written"] else "") + _ui(r))
        elif r["dry_run"]:
            r["summary"] = f"would export {where} to {r['path']}" + _how(r)
        elif r["written"]:
            r["summary"] = (f"exported {where} to {r['path']} ({r['width']}x{r['height']})"
                            + _ui(r))
        else:
            r["summary"] = f"FAILED to export {where}: {r.get('error')}" + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("export_frame", args, run, ctx)


def export_thumbnails(args, ctx):
    _require_sha(args)
    path = _abs(args["path"], "path")

    def run():
        r = framewrite.export_thumbnails(
            ctx.session.get(), args["project"], path, args["frames"],
            timeline=args.get("timeline"), item=args.get("item"), track=args.get("track"),
            clip=args.get("clip"), labels=args.get("labels"),
            max_dimension=args["max_dimension"], quality=args.get("quality"),
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            expect_sha=args.get("plan_sha"))
        s = r["source"]
        where = {"timeline": f"timeline '{s['name']}'",
                 "item": f"#{s.get('index')} {s['name']} on '{s.get('timeline')}' "
                         f"V{s.get('track')}",
                 "clip": f"media pool clip '{s['name']}' (source frames, no timeline grade)"
                 }[s["kind"]]
        what = f"a grid of {len(r['frames'])} frame(s) of {where}"
        if r["dry_run"]:
            r["summary"] = f"would export {what} to {r['path']}" + _how(r)
        elif r.get("error"):
            r["summary"] = f"FAILED to export {what}: {r['error']}" + _ui(r)
        else:
            r["summary"] = (f"exported {what} to {r['path']} ({r['width']}x{r['height']}, "
                            f"{r['columns']} columns, {r['rows']} rows)" + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("export_thumbnails", args, run, ctx)


def export_lut(args, ctx):
    _require_sha(args)
    path = _abs(args["path"], "path")

    def run():
        r = framewrite.export_lut(ctx.session.get(), args["project"], args["timeline"],
                                  args["item"], path, track=args["track"], kind=args["kind"],
                                  dry_run=args["dry_run"], project_id=args.get("project_id"),
                                  expect_sha=args.get("plan_sha"))
        what = (f"the grade of #{r['item']['index']} {r['item']['name']} on "
                f"'{r['timeline']['name']}' as {r['kind']}")
        if r["dry_run"]:
            r["summary"] = f"would export {what} to {r['path']}; {r['note']}" + _how(r)
        elif r["written"]:
            held = (f"{r['cube']['points']} points a side, {r['cube']['rows']} rows, checked"
                    if r["cube"] else "its inside is not checked")
            r["summary"] = f"exported {what} to {r['path']} ({held}); {r['note']}" + _ui(r)
        else:
            r["summary"] = f"FAILED to export {what}: {r['error']}" + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("export_lut", args, run, ctx)


def save_powergrade(args, ctx):
    _require_sha(args)
    out_dir = _abs(args["out_dir"], "out_dir")

    def run():
        r = powergrade.save_powergrade(
            ctx.session.get(), args["project"], args["timeline"], args["item"], args["name"],
            args["album"], out_dir, track=args["track"], dry_run=args["dry_run"],
            project_id=args.get("project_id"), expect_sha=args.get("plan_sha"))
        r["policy_warnings"] = r.pop("warnings")
        where = f"#{r['item']['index']} {r['item']['name']} as PowerGrade '{r['name']}'"
        if r["dry_run"]:
            r["summary"] = (f"would save {where} in '{r['album']}' "
                            f"({r['manifest']['num_nodes']} node(s)) and export its .drx to "
                            f"{out_dir}" + _how(r))
        elif r["ok"]:
            r["summary"] = f"saved {where}: {r['detail']}" + _ui(r)
        else:
            r["summary"] = f"FAILED to save {where}: {r['detail']}" + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("save_powergrade", args, run, ctx)


def still_albums(args, ctx):
    _require_sha(args)
    files = [_abs(p, "files") for p in args.get("files") or []]

    def run():
        action, album = args["action"], args["album"]
        r = powergrade.still_albums(
            ctx.session.get(), args["project"], action, album, files=files,
            timeline=args.get("timeline"), frame=args.get("frame"), stills=args.get("stills"),
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        what = {"delete_stills": "DELETE " + ", ".join(
                    f"#{s['index']} '{s['label']}'" for s in r.get("deletes", [])[:20])
                + (f" and {len(r['deletes']) - 20} more" if len(r.get("deletes", [])) > 20 else "")
                + f" from '{album}'",
                "create": f"make the still album '{album}'",
                "import": f"import {len(files)} still(s) into '{album}'"}.get(action) or (
            f"grab a still of each of the {r['clips']} clip(s) of '{r['timeline']['name']}' "
            f"({r['frame']} frame) into '{album}'")
        if r["dry_run"]:
            r["summary"] = f"would {what}; {'; '.join(r['warnings'])}" + _how(r)
            return r
        row = r["results"][0]
        d = row["detail"]
        r["applied"] = int(row["ok"])
        r["summary"] = ("did " if row["ok"] else "FAILED to ") + what
        if action != "create":
            r["summary"] += ((f": {-d['added']} still(s) gone, {d['stills_after']} left"
                              if action == "delete_stills" else
                              f": {d['added']} still(s) added") if d["added"] is not None else
                             ": its stills COULD NOT BE READ BACK")
        if r["exit_status"] == 2:
            r["summary"] += (f", and the timeline has {r['clips']} clip(s): look at the album "
                             "in the Gallery")
        for k in ("problem", "before_any_retry"):
            r["summary"] += f"; {d[k]}" if d.get(k) else ""
        if d.get("left_behind"):
            r["summary"] += f"; LEFT BEHIND, name or delete it on screen: {d['left_behind']}"
        if not row["ok"]:
            r["summary"] += f"; Resolve answered {d['returned']}"
        r["summary"] += (f"; ANOTHER ALBUM CHANGED: {', '.join(r['leaks'])}" if r["leaks"]
                         else "; no other album changed") + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("still_albums", args, run, ctx)


def stabilize(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.stabilize(ctx.session.get(), args["project"], args["timeline"],
                                track=args["track"], items=args.get("items"),
                                max_items=args.get("max_items"), dry_run=args["dry_run"],
                                project_id=args.get("project_id"),
                                check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        tl, n = r["timeline"]["name"], len(r["targets"])
        rest = r["remaining"]
        sample = ((f" ({n} of {r['planned_total']} item(s); call again with "
                   + (f"item {rest[0]}" if len(rest) == 1 else f"items {rest[0]} to {rest[-1]}")
                   + " for the rest)") if rest else "")
        if not r["dry_run"]:
            r["stabilized"] = r["results"]
        if r["dry_run"]:
            r["summary"] = (f"would call Stabilize() on {n} item(s) on '{tl}' V"
                            f"{r['timeline']['track']}{sample}; it can take a long time on large "
                            "items, and the effect cannot be read back; the mode is whatever the Color page "
                            "holds, and the re-run guard is in this server's memory only" + _how(r))
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            secs = sum(x["elapsed_s"] for x in r["results"])
            quick = [str(x["index"]) for x in r["results"] if x.get("no_new_analysis")]
            r["summary"] = (f"Stabilize() returned True for {ok} of {len(r['results'])} item(s) "
                            f"on '{tl}' in {secs:.1f} s{sample}; the effect is NOT verified "
                            "(stabilization is not visible through GetProperty); the mode is "
                            "whatever the Color page holds and cannot be read"
                            + (f"; no new analysis on item(s) {', '.join(quick)} (returned in "
                               f"under {workflows.STABILIZE_NO_ANALYSIS_S} s)" if quick else "")
                            + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("stabilize", args, run, ctx)


def camera_sound(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.camera_sound(ctx.session.get(), args["project"], args["timeline"],
                                   track=args["track"], dry_run=args["dry_run"],
                                   project_id=args.get("project_id"),
                                   check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        tl, n = r["timeline"]["name"], len(r["targets"])
        skip = f"; {len(r['skipped'])} item(s) skipped (no media pool clip)" if r["skipped"] else ""
        if r["dry_run"]:
            r["summary"] = (f"would place the camera sound of {n} item(s) on V"
                            f"{r['timeline']['track']} of '{tl}' onto A1, each under its "
                            f"picture{skip}" + _how(r))
        else:
            r["applied"] = len(r["placed"])
            r["summary"] = (f"placed the camera sound of {len(r['placed'])} of {n} item(s) on A1 "
                            f"of '{tl}', read back against each picture{skip}"
                            + (f"; {len(r['problems'])} problem(s): {r['problems'][0]}"
                               if r["problems"] else "; the picture did not change") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("camera_sound", args, run, ctx)


def _skipped_note(r):
    """'; N item(s) skipped' when the track held items that are not clips (apply_effect, vertical_apply)."""
    return f"; {len(r['skipped'])} item(s) skipped (no media pool clip; see skipped)" if r["skipped"] else ""


def apply_effect(args, ctx):
    _require_sha(args)

    def run():
        r = cmd_effect.apply_effect(ctx.session.get(), args["project"], args["timeline"],
                                    args["effect"], track=args["track"], items=args.get("items"),
                                    dry_run=args["dry_run"], project_id=args.get("project_id"),
                                    check_cancel=ctx.check_cancel,
                                    expect_sha=args.get("plan_sha"),
                                    params=args.get("params"), spans=args.get("spans"),
                                    ledger=args.get("ledger") and _abs(args["ledger"], "ledger"),
                                    draft=args.get("draft"), override=args.get("override"))
        tl, n, e = r["timeline"]["name"], len(r["targets"]), r["effect"]["id"]
        skipped = f"; {len(r['refused'])} item(s) refused" if r["refused"] else ""
        skipped += _skipped_note(r)
        if r["dry_run"]:
            what = (f"set the speed on the item itself (no comp) for" if r["effect"].get("route") == "native"
                    else f"add a Fusion comp '{r['effect']['comp']}' with the {e} macro to")
            r["summary"] = (f"would {what} "
                            f"{n} item(s) on '{tl}' V{r['timeline']['track']}{skipped}"
                            + ledgercheck.summary(r["ledger"]) + _how(r))
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            r["applied"] = ok
            r["summary"] = (f"added and read back the {e} comp on {ok} of {len(r['results'])} "
                            f"item(s) on '{tl}'{skipped}{ledgercheck.summary(r['ledger'])}; look at it on the "
                            "Fusion page")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("apply_effect", args, run, ctx)


def _colour_line(r):
    """What the colour rows of an assemble_timeline result say, for its summary."""
    c, rows = r["colour"], r["colour"]["sources"]
    tag = [x for x in rows if x["action"] == "tag"]
    bits = ([f"{len(tag)} to tag" if r["dry_run"] else
             f"{sum(1 for x in tag if x.get('result') == 'tagged')} of {len(tag)} tagged"]
            if tag else [])
    reuse = sum(1 for x in rows if x["action"] == "reuse")
    if reuse:
        bits.append(f"{reuse} pool clip(s) reused")
    flagged = [os.path.basename(x["path"]) for x in rows if x["flag"]]
    if flagged:
        bits.append("in the pool before this run, log by detect and reading Rec.709: "
                    + (", ".join(flagged) if len(flagged) <= 3 else f"{len(flagged)} sources"))
    names = [os.path.basename(x["path"]) for x in rows]
    bits.extend(cmd_assemble.once(c["notes"], names))
    return "; colour: " + "; ".join(bits) if bits else ""


def _squeeze_line(r):
    """What the pixel aspect ratio and shape rows of an assemble_timeline result say."""
    bits = []
    todo = [x for x in r["desqueeze"] if x["action"] in ("set", "replace")]
    if r["dry_run"] and todo:
        bits.append(f"would set Pixel Aspect Ratio on {len(todo)} clip(s) from the card record")
    elif r["desqueeze"] and not r["dry_run"]:
        bits.append(f"Pixel Aspect Ratio set on {sum(1 for x in r['desqueeze'] if x.get('result') == 'set')} "
                    f"of {len(r['desqueeze'])} clip(s), read back")
    tall = {s["index"] for s in r["plan"]["spans"] if s.get("zoom_x")}
    if tall and r["dry_run"]:
        bits.append(f"would set Zoom X on {len(tall)} item(s) squeezed in the height (Zoom Y stays at the scale)")
    elif tall:
        done = sum(1 for i in r["items"] if i["index"] in tall and "ZoomX" in i and "ZoomY" in i)
        bits.append(f"Zoom X set on {done} of {len(tall)} item(s) squeezed in the height "
                    "(Zoom Y at the scale), read back")
    bits += cmd_assemble.once([x["note"] for x in r["shape"] if x["note"]], [])
    return "; squeeze: " + "; ".join(bits) if bits else ""


def _level_line(r):
    """The camera sound level an assemble_timeline result reports, for its summary."""
    lv = r["camera_level"]
    if not lv:
        return ""
    verb = "would set" if r["dry_run"] else f"set on {lv['applied']} item(s),"
    return (f"; camera sound measures {lv['measured_lufs']:g} LUFS (true peak "
            f"{lv['true_peak_before']:g} dBTP): {verb} {lv['gain_db']:+g} dB for {lv['target']:g} LUFS "
            f"(peak {lv['true_peak_after']:g} dBTP)")


def _music_line(r):
    """The music bed level an assemble_timeline result reports, for its summary."""
    lv = r.get("music_level")
    if not lv:
        return ""
    back = lv.get("read_back")
    return (f"; music bed measures {lv['measured_lufs']:g} LUFS (true peak {lv['true_peak_before']:g} "
            f"dBTP): {lv['gain_db']:+g} dB baked for {lv['target']:g} LUFS (peak "
            f"{lv['true_peak_after']:g} dBTP)"
            + (f"; read back {back['integrated_lufs']:g} LUFS, {back['true_peak_dbtp']:g} dBTP"
               if back else ""))


def assemble_timeline(args, ctx):
    _require_sha(args)
    manifest = _abs(args["manifest"], "manifest")

    def run():
        r = cmd_assemble.apply_assemble(ctx.session.get(), args["project"], args["name"], manifest,
                                        width=args["width"], height=args["height"],
                                        dry_run=args["dry_run"], project_id=args.get("project_id"),
                                        expect_sha=args.get("plan_sha"),
                                        check_cancel=ctx.check_cancel,
                                        bed_dir=args.get("bed_dir") and _abs(args["bed_dir"], "bed_dir"),
                                        exclude=args.get("exclude") and _abs(args["exclude"], "exclude"),
                                        ledger=args.get("ledger") and _abs(args["ledger"], "ledger"),
                                        draft=args.get("draft"), override=args.get("override"),
                                        fps=args.get("fps"))
        p = r["plan"]
        what = (f"{len(p['spans'])} item(s), {p['frames']} frames at {r['rate']} fps"
                + (f", montage on V{p['track']} over {len(r['plates'])} plate(s) on V1 (the shot "
                   f"before each window playing on): pass track {p['track']} to apply_effect, "
                   "apply_grade, vertical_apply and reframe_apply, and grade V1 too"
                   if p["track"] > 1 else "")
                + (", each shot's camera sound on A1" if p["sound"] else "")
                + (f", music bed on A{2 if p['sound'] else 1} ({r['bed']['fade_s']:g} s fade baked in)"
                   if p["music"] else ""))
        skipped = f"; {r['rate_note']}" if r["rate_note"] else ""
        skipped += f"; not built: {'; '.join(p['not_built'])}" if p["not_built"] else ""
        skipped += (f"; {r['exclude_note']}" if r["exclude_note"] else "")
        skipped += ledgercheck.summary(r["ledger"]) + _colour_line(r) + _squeeze_line(r) + _level_line(r) + _music_line(r)
        if r["dry_run"]:
            r["summary"] = f"would build '{r['timeline']}' with {what}{skipped}" + _how(r)
            return cmd_assemble.compact(r)
        elif r["problems"]:
            names = [os.path.basename(x["path"]) for x in r["colour"]["sources"]]
            r["summary"] = (f"built '{r['timeline']}' with problems, left in place: "
                            + "; ".join(cmd_assemble.once(r["problems"], names)))
        else:
            r["summary"] = f"built and read back '{r['timeline']}': {what}{skipped}"
        return cmd_assemble.compact(r)

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("assemble_timeline", args, run, ctx)


def vertical_apply(args, ctx):
    _require_sha(args)
    crops = _abs(args["crops"], "crops")

    def run():
        r = cmd_vertical.apply_vertical(ctx.session.get(), args["project"], args["timeline"], crops,
                                        source_timeline=args.get("source_timeline"),
                                        track=args["track"], dry_run=args["dry_run"],
                                        project_id=args.get("project_id"),
                                        expect_sha=args.get("plan_sha"),
                                        check_cancel=ctx.check_cancel,
                                        text_size_override=args.get("text_size"))
        tl, n = r["timeline"]["name"], len(r["targets"])
        comps = sum(len(t["comps"]) for t in r["targets"])
        plates = len(r["plates"])
        stand_ins = sum(1 for t in r["targets"] for c in t["comps"] if c["notes"])
        made = (f"duplicate '{r['source_timeline']}' to '{tl}' at 1080x1920, then "
                if r["create"] else "")
        if r["dry_run"]:
            r["summary"] = (f"would {made}set Scaling 3, Pan and Tilt on {n} item(s) on '{tl}' V"
                            f"{r['timeline']['track']} and move {comps} rp-fx comp(s)"
                            + (f"; frame {plates} plate(s) on V{r['timeline']['track'] - 1} "
                               "with the crop of the item each continues" if plates else "")
                            + (f"; leave {len(r['unframed_below'])} other item(s) there as they are"
                               if r["unframed_below"] else "")
                            + _skipped_note(r)
                            + (f"; {stand_ins} person-matte-text comp(s) still hold the stand-in "
                               "matte, which is not moved (see the comp's notes)" if stand_ins else "")
                            + _how(r))
        elif r.get("duplicate", {}).get("mismatches"):
            r["summary"] = f"the copy '{tl}' does not match its source; nothing was framed"
        else:
            both = r["results"] + r["plate_results"]
            ok = sum(1 for x in both if x["ok"])
            r["applied"] = ok
            r["summary"] = (f"set and read back the 9:16 framing of {ok} of {len(both)} "
                            f"item(s) on '{tl}'" + (f" ({len(r['plate_results'])} of them plates)"
                                                    if r["plate_results"] else "")
                            + _skipped_note(r) + "; export a still of each and look before queueing")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("vertical_apply", args, run, ctx)


def _queue_summary(r, key, config):
    """queue_render's warnings and summary for one destination's result."""
    tl, d = r["timeline"]["name"], r["destination"]["name"]
    # Added after plan_sha is fixed, so it never moves the sha; it never refuses.
    floor, rate = deliver.destination(config, key).get("min_fps"), \
        deliver.exact_fps(r["timeline"]["fps"])
    try:  # a bad min_fps in a config overlay must not fail a job already queued
        floor = float(delivercheck.parse_fps(floor)) if floor else None
    except ValueError:
        floor = None
    if floor and rate is not None and rate < floor - 0.005:
        r["warnings"].append(f"the timeline runs at {r['timeline']['fps']} fps, under {d}'s "
                             f"{floor:.2f} fps floor; it is queued as it is, the frame "
                             "rate stays the timeline's.")
    side = f" with sidecar {os.path.basename(r['sidecar'])}" if r["sidecar"] else ""
    sub = deliver.destination(config, key).get("subfolder")
    side += f" (the destination's subfolder '{sub}' is added under the target folder)" if sub else ""
    if r["dry_run"]:
        r["summary"] = (f"would queue '{tl}' for {d} as {r['output']}{side} (not started); "
                        f"this sets the Deliver page's {', '.join(r['deliver_changed'])}; "
                        "the job takes these from the Deliver page as it stands: "
                        f"{', '.join(r['carried_over'])}" + _how(r))
    elif r["exit_status"] == 0:
        made = f" (made the folder {r['made_folder']})" if r.get("made_folder") else ""
        r["summary"] = (f"queued '{tl}' for {d} as {r['output']}{side}{made}, job "
                        f"{r['job']['JobId']}; NOT started, the operator starts renders. Resolve's "
                        "job list does not report " +
                        (", ".join(r["unverified"]) or "nothing else") +
                        "; check the rendered file with deliver_check" + _ui(r) +
                        (f"; {hand}" if (hand := (r.get("render_guard") or {})
                                         .get("hand_reset")) else ""))
    else:
        r["summary"] = _not_clean(r)
    return r


def queue_render(args, ctx):
    _require_sha(args)
    if ("destination" in args) == ("destinations" in args):
        raise ValueError("give either destination (one job) or destinations (one job each), "
                         "not both and not neither")
    config = deliver_config()
    overlay_fresh.refuse_if_stale()
    target = _abs(args["target_dir"], "target_dir") if args.get("target_dir") else None
    ctx.check_cancel()

    keys = args.get("destinations") or [args["destination"]]
    extra = {}

    def queue(fn, **kw):
        """fn's result. The call's render options go into each destination it names, where
        the steps and the plan_sha take them from; without any, `config` goes on untouched."""
        opts = render.options(ctx.session.get(), args.get("flat_pass"),
                              args.get("disable_sizing"))
        extra.update({"render_options": opts} if opts else {},
                     **({"check_size": True} if args.get("check_size") else {}))
        dests = config.get("destinations") or {}
        used = {**config, "destinations": {**dests, **{
            k: {**dests[k], **extra} for k in keys if dests.get(k)}}} if extra else config

        def plan(dry_run):
            return fn(ctx.session.get(), args["project"], args["timeline"], output_dir=target,
                      name_parts=args.get("name") or {}, config=used, dry_run=dry_run,
                      project_id=args.get("project_id"), expect_sha=args.get("plan_sha"),
                      check_cancel=ctx.check_cancel, **kw)
        if args.get("check_size"):
            r = plan(True)
            project = ctx.session.project()[2]
            bad = [f"{k}: {p}" for k, job in zip(keys, r.get("jobs") or [r]) for p in
                   [render.size_problem(project, deliver.destination(used, k),
                                        job["settings"][0]["settings"]["FormatWidth"],
                                        job["settings"][0]["settings"]["FormatHeight"])] if p]
            if bad:
                raise workflows.Refused("; ".join(bad) + ". Nothing was queued.")
        return plan(args["dry_run"])

    def summary(r, key):
        """_queue_summary, with the render options read back from the job and named."""
        opts = extra.get("render_options")
        if not opts:
            return _queue_summary(r, key, config)
        r["render_options"] = opts
        r["carried_over"] += [k for k in render.OPTION_KEYS if k not in opts]
        r["warnings"] += render.option_warnings(opts)
        differ = render.option_problems(r["job"] or {}, opts)
        r["readback_problems"] += differ
        r["exit_status"] = max(r["exit_status"], 1 if differ else 0)
        _queue_summary(r, key, config)
        r["summary"] += "".join(f"; {w}" for w in r["warnings"] if any(k in w for k in opts))
        return r

    def one():
        return summary(queue(workflows.queue_render, destination=args["destination"]),
                       args["destination"])

    def several():
        r = queue(workflows.queue_renders, destinations=keys)
        for key, job in zip(keys, r["jobs"]):
            summary(job, key)
        r["exit_status"] = max(job["exit_status"] for job in r["jobs"])
        r["warnings"] = [f"{job['destination']['name']}: {w}" for job in r["jobs"]
                         for w in job["warnings"]]
        lines = " | ".join(job["summary"] for job in r["jobs"])
        if r["dry_run"]:
            r["summary"] = f"{len(keys)} job(s), none started: {lines}"
        else:
            r["summary"] = (f"queued {len(r['queued'])} of {len(keys)} job(s), none started"
                            + (f"; NOT queued, after the first job that did not come out clean: "
                               f"{', '.join(r['not_queued'])}" if r["not_queued"] else "")
                            + f": {lines}")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("queue_render", args, several if "destinations" in args else one, ctx)


# ---------------------------------------------------------------------------
# create_captions (Resolve) and deliver_captions (offline, a file beside a render)
# ---------------------------------------------------------------------------

def render_job_delete(args, ctx):
    _require_sha(args)

    def run():
        r = render.delete_job(
            ctx.session.get(), args["project"], args["job_id"], dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        j = r["job"]
        what = (f"the render job '{j.get('RenderJobName')}' ({j['JobId']}): timeline "
                f"'{j.get('TimelineName')}' to {j.get('TargetDir')}/{j.get('OutputFilename')}, "
                f"status {j['JobStatus']}")
        if r["dry_run"]:
            r["summary"] = (f"would DELETE {what}; {r['jobs_before'] - 1} other job(s) stay"
                            + _how(r))
            return r
        d = r["results"][0]["detail"]
        r["applied"] = int(r["results"][0]["ok"])
        if r["applied"]:
            r["deleted"] = j
        r["summary"] = (
            (f"deleted {what}; {r['jobs_after']} job(s) left, read back" if r["applied"] else
             f"FAILED to delete {what}: " + ("it is still in the queue" if d["listed"] else
                                             "the queue could not be read back, look at the "
                                             "Deliver page")
             + f" (the call answered {d['returned']})")
            + (f"; OTHER JOBS CHANGED: {', '.join(r['leaks'])}" if r["leaks"] else "") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("render_job_delete", args, run, ctx)


def create_captions(args, ctx):
    _require_sha(args)
    config = deliver_config()
    ctx.check_cancel()

    def run():
        r = workflows.create_captions(ctx.session.get(), args["project"], args["timeline"],
                                      language=args["language"], dry_run=args["dry_run"],
                                      project_id=args.get("project_id"),
                                      expect_sha=args.get("plan_sha"), config=config,
                                      check_cancel=ctx.check_cancel)
        tl, st = r["timeline"]["name"], r["settings"]
        how = (f"{st['SUBTITLE_CHARS_PER_LINE']} characters per line, "
               f"{st['SUBTITLE_LINE_BREAK']} ({r['shape']})")
        if r["dry_run"]:
            r["summary"] = (f"would transcribe '{tl}' in {r['language']} with {how}; nothing is "
                            "on its subtitle tracks yet. The timeline is made current and the "
                            "Edit page opened for the call, and both are put back after" +
                            _how(r))
        elif r["exit_status"] == 0:
            f = r["first_item"] or {}
            r["summary"] = (f"made {r['items']} caption item(s) on '{tl}' with {how}; the first "
                            f"on subtitle track {f.get('track')}, frames {f.get('start')} to "
                            f"{f.get('end')}"
                            + (f"; {r['blank_removed']} [BLANK_AUDIO] block(s) deleted"
                               if r["blank_removed"] else "") + _ui(r))
        else:
            r["summary"] = (f"create_captions FAILED on '{tl}': no caption item is on the "
                            "timeline" + (" although Resolve's call returned True" if
                                          r["returned"] else "") +
                            "; check it has audio and that this is Resolve Studio" + _ui(r))
        if r.get("warnings"):
            r["summary"] += " WARNING: " + " ".join(r["warnings"])
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("create_captions", args, run, ctx)


def deliver_captions(args, ctx):
    from .. import captions
    _require_sha(args)
    path = _existing(args["file"], "file")
    dest = deliver.destination(deliver_config(), args["destination"])
    ctx.check_cancel()

    def run():
        r = captions.deliver_captions(path, dest, track=args.get("track"),
                                      keep_ttml=args["keep_ttml"], dry_run=args["dry_run"],
                                      expect_sha=args.get("plan_sha"))
        c, st = r["cues"], r["start"]
        shift = (f"taking off its start {st['timecode']} ({st['seconds']:.3f} s)"
                 if st["timecode"] else "with no timecode to take off")
        span = f"{c['count']} cue(s), {c['first'][0]:.3f} s to {c['last'][1]:.3f} s"
        if r["dry_run"]:
            r["summary"] = (f"would write {os.path.basename(r['srt'])} from "
                            f"{os.path.basename(r['ttml'])}, {shift}: {span} of a "
                            f"{r['duration']:.3f} s video; the TTML " +
                            ("stays" if args["keep_ttml"] else "goes to the Trash") + _how(r))
        else:
            r["summary"] = (f"wrote {r['srt']} ({span}, read back and matching the TTML), "
                            f"{shift}; the TTML " +
                            (f"is in {os.path.dirname(r['trashed'])}" if r["trashed"]
                             else "stays beside the file") +
                            ". Next: deliver-fix-loudness if needed, then deliver_check")
        r["exit_status"] = 0
        return r

    return _go("deliver_captions", args, run, ctx)


def deliver_fix_loudness(args, ctx):
    """The loudness fix beside its CLI command: <stem>.loudfix<ext> next to the
    render, never replacing it (replace stays a CLI choice, it moves a file
    to the Trash). Never connects to Resolve."""
    from .. import delivercheck as dc
    _require_sha(args)
    path = _existing(args["file"], "file")
    dest = deliver.destination(deliver_config(), args["destination"])
    size = cli.size(args["size"]) if args.get("size") else None
    if args.get("fps"):
        dc.parse_fps(args["fps"])
    ctx.check_cancel()
    if not deliver.has_loudness_target(dest):
        return _fix_peak(args, ctx, dest, path, size)
    plan = dc.fix_loudness(path, dest, fps=args.get("fps"), size=size, dry_run=True)
    st = os.stat(path)
    sha = workflows.plan_sha("deliver_fix_loudness", plan["original"], st.st_size, st.st_mtime_ns,
                             dest["key"], plan["fixed"], args.get("fps"), args.get("size"))

    def run():
        if args["dry_run"]:
            return {**plan, "plan_sha": sha, "exit_status": 0, "summary": (
                f"would write {plan['fixed']} from {os.path.basename(path)} at {dest['key']}'s "
                f"loudness target; the original stays untouched. To run it, call again with "
                f"dry_run false and plan_sha {sha}.")}
        if args["plan_sha"] != sha:
            raise workflows.Refused("plan_sha does not match this file, destination and size "
                                    "as they are now; run a dry run again.")
        r = dc.fix_loudness(path, dest, fps=args.get("fps"), size=size)
        r["plan_sha"], r["exit_status"] = sha, 0 if r["status"] == "pass" else 2
        r["summary"] = (f"wrote {r['fixed']}: loudnorm {r['result_loudnorm'].get('normalization_type')} "
                        f"mode, output {r['result_loudnorm'].get('output_i')} LUFS; its deliver_check "
                        f"is {r['check']['status'].upper()}, video stream "
                        f"{'identical' if r['video_identical'] else 'DIFFERENT'}. The original is "
                        "untouched. Listen before delivering: the ear check is the reviewer's.")
        return r

    return _go("deliver_fix_loudness", args, run, ctx)


def _fix_peak(args, ctx, dest, path, size):
    """deliver_fix_loudness for a destination with no loudness target: a peak-only
    copy (audio gain lowered under the ceiling, video copied), or nothing."""
    from .. import delivercheck as dc
    plan = dc.fix_peak(path, dest, fps=args.get("fps"), size=size, dry_run=True)
    if plan.get("nothing_to_fix"):
        return {**plan, "exit_status": 0, "summary": (
            f"true peak {plan['true_peak_dbtp']} dBTP is at or under {plan['ceiling_dbtp']:g}; "
            "nothing to fix, nothing written.")}
    st = os.stat(path)
    sha = workflows.plan_sha("deliver_fix_loudness", plan["original"], st.st_size, st.st_mtime_ns,
                             dest["key"], plan["fixed"], args.get("fps"), args.get("size"),
                             plan["gain_db"])

    def run():
        if args["dry_run"]:
            return {**plan, "plan_sha": sha, "exit_status": 0, "summary": (
                f"true peak {plan['true_peak_dbtp']} dBTP is over {plan['ceiling_dbtp']:g}: would "
                f"write {plan['fixed']} with the audio gain {plan['gain_db']:g} dB and the video "
                f"copied; the original stays untouched. To run it, call again with dry_run false "
                f"and plan_sha {sha}.")}
        if args["plan_sha"] != sha:
            raise workflows.Refused("plan_sha does not match this file, destination and size "
                                    "as they are now; run a dry run again.")
        r = dc.fix_peak(path, dest, fps=args.get("fps"), size=size)
        r["plan_sha"], r["exit_status"] = sha, 0 if r["status"] == "pass" else 2
        r["summary"] = (f"wrote {r['fixed']}: audio gain {r['gain_db']:g} dB; its deliver_check "
                        f"is {r['check']['status'].upper()}, video stream "
                        f"{'identical' if r['video_identical'] else 'DIFFERENT'}. The original is "
                        "untouched. Listen before delivering: the ear check is the reviewer's.")
        return r

    return _go("deliver_fix_loudness", args, run, ctx)


# ---------------------------------------------------------------------------
# card_set
# ---------------------------------------------------------------------------

def card_set(args, ctx):
    """Record squeeze answers and the project in a card's record. Never connects to Resolve."""
    _require_sha(args)
    path = _existing(args["path"], "path")
    if args.get("squeeze") is None and not args.get("project_slug"):
        raise ValueError("card_set wants squeeze and/or project_slug.")
    clips = args.get("clips") or []
    if clips and args.get("squeeze") is None:
        raise ValueError("clips name the clips a squeeze answer is for; give squeeze too.")
    from .. import squeeze as rpsqueeze
    try:
        f = rpsqueeze.said(args.get("squeeze"), args.get("axis") or "width")
    except rpsqueeze.SqueezeError as e:
        raise ValueError(str(e))
    card = rpcard.load(path)
    try:
        rpcard.refuse_git(card["root"])
        rec = rpcard.plan_set(card, default=None if clips else f, clips={c: f for c in clips} or None,
                              project=args.get("project_slug"))
    except rpcard.CardError as e:
        raise workflows.Refused(str(e))
    with open(card["root"] + rpcard.RECORD, encoding="utf-8") as fh:
        old = fh.read()
    sq = (rec["answers"].get("squeeze") or {}).get("at")
    if sq:  # the answer's time is when the real run happens, not part of the plan
        rec["answers"]["squeeze"]["at"] = None
    sha = workflows.plan_sha("card_set", card["root"], old, rpcard.dumps(rec))
    if sq:
        rec["answers"]["squeeze"]["at"] = sq
    if not args["dry_run"] and args["plan_sha"] != sha:
        raise workflows.Refused("the plan has changed since the dry run (the record or the call "
                                "differs); run it with dry_run true again and review it.")
    what = ", ".join(x for x in (
        (f"squeeze {rpsqueeze.said_line(f)} for {len(clips)} clip(s)" if clips
         else f"squeeze default {rpsqueeze.said_line(f)}") if f is not None else "",
        f"project {args['project_slug']}" if args.get("project_slug") else "",
        "upgrade the record from schema 1 to 2" if card["version"] == 1 else "") if x)
    r = {"card": card["root"], "record": card["root"] + rpcard.RECORD, "plan_sha": sha,
         "dry_run": args["dry_run"], "changes": what, "exit_status": 0}
    if args["dry_run"]:
        r["summary"] = f"would replace {r['record']}: {what}" + _how(r)
        return r

    def run():
        rpcard.write_record(card["root"], rec)
        back = rpcard.load(card["root"])  # read it back through the loader
        ok = back["version"] == 2 and not back["problems"] and back["record"] == rec
        r["summary"] = (f"replaced {r['record']}: {what}; read back and matching" if ok
                        else f"wrote {r['record']} but the read-back differs: {back['problems']}")
        r["exit_status"] = 0 if ok else 1
        return r

    return _journalled("card_set", args, run)


# ---------------------------------------------------------------------------
# sync and trim_review_markers
# ---------------------------------------------------------------------------

def sync(args, ctx):
    _require_sha(args)
    try:
        from .. import sync as rpsync  # numpy, before the lock
    except ImportError as e:
        raise RuntimeError(f"sync needs numpy ({e}); run the server on /usr/bin/python3.")
    if args.get("bin"):
        for field in ("reference", "other"):
            _existing(args[field], field)
    ctx.check_cancel()
    # The correlation runs here, before the lock; a short locked read gives it the files.
    measure = None
    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        got = workflows.sync_inputs(ctx.session.get(), args["project"], args["reference"],
                                    args["other"], bin=args.get("bin"),
                                    project_id=args.get("project_id"),
                                    autosync=args["autosync"], name=args.get("name"))
    if got:
        kw = {"check_cancel": ctx.check_cancel}
        if args["window_s"]:
            kw["window_s"] = args["window_s"]
        measure = workflows.precomputed_measure(rpsync.measure, got[0], got[1], **kw)
    ctx.check_cancel()

    def run():
        r = workflows.sync(ctx.session.get(), args["project"], args["reference"], args["other"],
                           name=args.get("name"), bin=args.get("bin"), autosync=args["autosync"],
                           window_s=args["window_s"], dry_run=args["dry_run"],
                           project_id=args.get("project_id"), expect_sha=args.get("plan_sha"),
                           check_cancel=ctx.check_cancel, measure=measure)
        m, f = r["measurement"], r["measurement"]["frames"]
        d = m.get("drift") or {}
        where = (f"offset {m['offset_s']:+.4f} s, placed at {f['placed']:+d} frame(s) at "
                 f"{r['rate']} fps (residual {f['residual_ms']:+.1f} ms)")
        drift = ("; drift " + syncbuild.drift_words(d, f["fps"]) if d else
                 f"; {m.get('drift_note', '')}") + "".join(
                     f"; note: {n}" for n in m.get("notes") or [])
        if r["dry_run"]:
            r["summary"] = (f"would build '{r['timeline']}' with {r['other']['name']} on "
                            f"{'V2/A2' if any(p['kind'] == 'video' and p['role'] == 'other' for p in r['plan']) else 'A2'}"
                            f": {where}{drift}" +
                            (f"; imports both files into a new bin '{r['bin']}'" if r["bin"]
                             else "") +
                            ("; then AutoSyncAudio, checked against this offset" if
                             args["autosync"] else "") + _how(r))
        else:
            ok = sum(1 for p in (r["built"] or {}).get("placements", []) if p["ok"])
            n = len((r["built"] or {}).get("placements", []))
            a = r["autosync"]
            r["summary"] = (f"built '{r['timeline']}': {ok} of {n} placement(s) read back as "
                            f"planned; {where}{drift}" +
                            (f"; AutoSyncAudio {a['verdict']}" if a else "") +
                            settingsguard.clause(r.get("settings_drift_rows")) +
                            (f"; PROBLEMS: {'; '.join(r['problems'])}" if r["problems"] else "") +
                            _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("sync", args, run, ctx)


def trim_review_markers(args, ctx):
    from .. import cutlist
    from .tools_offline import review_opts
    _require_sha(args)
    if bool(args.get("manifest")) == bool(args.get("source")):
        raise ValueError("give exactly one of manifest (a cut manifest) or source (a media file).")
    if args.get("manifest"):
        m = cutlist.load_manifest(_existing(args["manifest"], "manifest"))
        one = cutlist.single_source(m, "trim_review_markers")
        source = one["path"]
        words_path = _existing(args["words"], "words") if args.get("words") else one["words"]
    else:
        source = _existing(args["source"], "source")
        words_path = _existing(args["words"], "words") if args.get("words") else None
    words = cutlist.load_words(words_path) if words_path else None  # offline, before the lock
    ctx.check_cancel()
    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):  # a short read: which ranges the timeline plays
        ranges = workflows.trim_ranges(ctx.session.get(), args["project"], args["timeline"],
                                       source, project_id=args.get("project_id"))
    review = (ranges, trimreview.review_source(source, words, ranges=ranges, audio=args["audio"],
                                               **review_opts(args)))  # offline, before the lock
    ctx.check_cancel()

    def run():
        r = workflows.trim_review_markers(ctx.session.get(), args["project"], args["timeline"],
                                          source, words, audio=args["audio"],
                                          review_opts=review_opts(args), dry_run=args["dry_run"],
                                          project_id=args.get("project_id"),
                                          expect_sha=args.get("plan_sha"),
                                          check_cancel=ctx.check_cancel, review=review)
        tl, c = r["timeline"]["name"], r["counts"]["kind"]
        kinds = ", ".join(f"{n} {k}" for k, n in c.items() if n)
        why = {}
        for x in r["refused"]:
            why[x["reason"]] = why.get(x["reason"], 0) + 1
        refused = ("; refused, left unmarked: " + ", ".join(f"{n} ({k})" for k, n in why.items())
                   if why else "")
        if r["dry_run"]:
            r["summary"] = (f"would add {len(r['planned'])} marker(s) to '{tl}' ({kinds or 'no rows'})"
                            f"{refused}; nothing is cut" + _how(r))
        else:
            ok = sum(1 for x in r["results"] if x["ok"])
            r["summary"] = (f"added {ok} of {len(r['results'])} marker(s) to '{tl}', each read "
                            f"back{refused}; nothing was cut" +
                            (f"; PROBLEMS: {'; '.join(r['problems'])}" if r.get("problems")
                             else "") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("trim_review_markers", args, run, ctx)


def link_proxies(args, ctx):
    _require_sha(args)

    def run():
        r = workflows.link_proxies(ctx.session.get(), args["project"], folder=args.get("folder"),
                                   dry_run=args["dry_run"], project_id=args.get("project_id"),
                                   check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        c = ", ".join(f"{n} {k}" for k, n in sorted(r["counts"].items()))
        r["summary"] = f"proxies in {r['folder']}: {c or 'no BRAW clips'}" + _how(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("link_proxies", args, run, ctx)


def relink(args, ctx):
    _require_sha(args)
    roots = []
    for p in args["search_roots"]:
        root = _existing(p, "search_roots")
        if not os.path.isdir(root):
            raise ValueError(f"search_roots {root} is not a folder.")
        roots.append(os.path.normpath(root))
    ctx.check_cancel()
    index = rprelink.index_roots(roots, check=ctx.check_cancel)  # the walk, before the lock

    def run():
        r = workflows.relink(ctx.session.get(), args["project"], roots, folder=args.get("folder"),
                             dry_run=args["dry_run"], project_id=args.get("project_id"),
                             max_items=args.get("max_items"), check_cancel=ctx.check_cancel,
                             expect_sha=args.get("plan_sha"), index=index,
                             online=args["online"])
        sc = r["status_counts"]
        offline = sum(sc.values())
        left = "; ".join(f"{n} {k}" for k, n in sorted(sc.items()) if k != "VERIFIED")
        left = f"; not relinked: {left}" if left else ""
        if r["dry_run"]:
            where = ", ".join(f"{v} ({n})" for v, n in sorted(r["offline_volumes"].items(),
                                                              key=lambda kv: -kv[1])[:5])
            r["summary"] = (f"would relink {sc.get('VERIFIED', 0)} of {offline} "
                            f"{'clip(s) planned' if args['online'] else 'offline clip(s)'} "
                            f"({r['online']} online clip(s), "
                            f"{'planned too' if args['online'] else 'not touched'}){left}. Offline paths are "
                            f"under: {where or 'none'}; check that every share and drive you expect "
                            "is mounted, since an unmounted one reads as offline" + _how(r))
        else:
            c = r["counts"]
            r["summary"] = (f"relinked {c.get('relinked', 0)} of {offline} planned clip(s), each "
                            f"read back{left}"
                            + (f"; {c['FAILED']} FAILED" if c.get("FAILED") else "")
                            + (f"; {c['not attempted (max_items)']} not attempted (max_items): "
                               "dry run again to plan the rest"
                               if c.get("not attempted (max_items)") else "")
                        + (f"; PROBLEMS: {'; '.join(r['problems'])}" if r["problems"] else "")
                            + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("relink", args, run, ctx)
    page = _page(r.pop("results"), args)
    r["results"] = page.pop("rows")
    r.update(page)
    return r


def clip_keywords(args, ctx):
    _require_sha(args)
    with open(_existing(args["plan"], "plan"), encoding="utf-8") as f:
        rows, problems = clipkeywords.parse_plan(f.read())
    if problems:
        raise ValueError("the plan has problems: " + "; ".join(problems))

    wid_box = []

    def run():
        r = clipkeywords.clip_keywords(ctx.session.get(), args["project"], rows,
                                       dry_run=args["dry_run"], project_id=args.get("project_id"),
                                       check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"),
                                       before_write=lambda undo: journal.note(wid_box[0], "clip_keywords",
                                                                              "undo", undo))
        c = ", ".join(f"{n} {k}" for k, n in sorted(r["counts"].items()))
        r["summary"] = (("would write: " if r["dry_run"] else "wrote, each read back: ") + c
                        + (f"; PROBLEMS: {'; '.join(r['problems'])}" if r["problems"] else "")
                        + _how(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("clip_keywords", args, run, ctx, wid_box)


def clip_transcription(args, ctx):
    _require_sha(args)
    exporting = args["action"] == "export"
    given = [k for k in (("speaker_detection", "overwrite") if exporting else ("path",))
             if args.get(k) not in (None, False)]
    if given or (exporting and not args.get("path")):
        raise workflows.Refused("action export takes path, and neither speaker_detection nor "
                                "overwrite; action transcribe takes those two and no path")

    def run():
        kw = {"dry_run": args["dry_run"], "project_id": args.get("project_id"),
              "expect_sha": args.get("plan_sha"), "check_cancel": ctx.check_cancel}
        if exporting:
            r = cliptranscript.export(ctx.session.get(), args["project"], args["clip"],
                                      _abs(args["path"], "path"), **kw)
            page = _page(r["ranges"], args)
            r["ranges"] = page.pop("rows")
            r.update(page)
            kinds = ", ".join(f"{n} {k}" for k, n in r["counts"].items() if n)
            told = (f"{kinds} segment(s), {r['withheld_segments']} withheld, "
                    f"{len(r['speakers'])} speaker(s)")
            r["summary"] = (
                f"would write the screened transcript of '{r['clip']['name']}' to {r['path']}: "
                f"{told}" + _how(r) if r["dry_run"] else
                f"wrote the screened transcript of '{r['clip']['name']}' to {r['path']}: {told}"
                if r["written"] else f"NO TRANSCRIPT WRITTEN: {r['error']}")
            return r
        r = cliptranscript.transcribe(ctx.session.get(), args["project"], args["clip"],
                                      speakers=args.get("speaker_detection"),
                                      overwrite=args["overwrite"], **kw)
        name = r["clip"]["name"]
        r["summary"] = (
            f"would start Resolve's transcription of '{name}'" + _how(r) if r["dry_run"] else {
                "running": f"started the transcription of '{name}'; it is NOT done: follow it "
                           "with job_status, then export",
                "present": f"'{name}' has a new transcription; no transcription job is running",
                "unconfirmed": f"Resolve answered True for '{name}', but no job and no new "
                               "transcription shows; look at job_status and the clip",
                "not started": f"NO TRANSCRIPTION STARTED for '{name}' (Resolve answered "
                               f"{r['returned']})"}[r["outcome"]] + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("clip_transcription", args, run, ctx)


def motion_deblur(args, ctx):
    _require_sha(args)

    def run():
        r = resolve21.motion_deblur(
            ctx.session.get(), args["project"], args["clip"], args["file_name"], args["format"],
            args["codec"], args["extreme"], args["use_marks"], args["source_resolution"],
            more_gpu_memory=args["more_gpu_memory"], encoding_profile=args.get("encoding_profile"),
            encoder=args.get("encoder"), dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        name = r["clip"]["name"]
        if r["dry_run"]:
            r["summary"] = (f"would render '{name}' through Motion Deblur to a NEW file named "
                            f"'{args['file_name']}' ({args['format']}, {args['codec']}) and a new "
                            "pool clip; the folder is not known and it can take a long time"
                            + _how(r))
            return r
        source = {True: "the source file's size and modification time read the same",
                  False: "THE SOURCE FILE CHANGED", None: "THE SOURCE FILE WAS NOT READ AGAIN"}[
                      r["source"] and r["source"]["file_same"]]
        r["summary"] = (
            ("CHECKS FAILED: " if r["exit_status"] == 1 else "") + f"Motion Deblur of '{name}' took "
            f"{r['seconds']} s; new in the pool: {', '.join(r['created']) or 'nothing'}; {source}"
            + "".join(f"; {p}" for p in r["problems"]) + "".join(f"; LOOK: {p}" for p in r["review"])
            + (f"; {len(r['leaks'])} OTHER POOL CLIP(S) CHANGED" if r["leaks"] else "") + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("motion_deblur", args, run, ctx)


def camera_bins(args, ctx):
    _require_sha(args)
    wid_box = []

    def run():
        r = camerabins.camera_bins(ctx.session.get(), args["project"], folder=args["folder"],
                                   parent=args["parent"], key=args["key"],
                                   use_detect=args["detect"], dry_run=args["dry_run"],
                                   project_id=args.get("project_id"),
                                   check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"),
                                   before_write=lambda undo: journal.note(wid_box[0], "camera_bins",
                                                                          "undo", undo))
        c = ", ".join(f"{n} {k}" for k, n in sorted(r["counts"].items())) or "no clips"
        b = ", ".join(f"{k} ({n})" for k, n in r["bins"].items())
        if r["dry_run"]:
            r["summary"] = (f"in '{r['folder']}': {c}" + (f"; would move into {b}" if b else "") +
                            (f"; would make {', '.join(r['would_create'])}" if r["would_create"] else "")
                            + _how(r))
        else:
            r["summary"] = (f"in '{r['folder']}': {c}" + (f"; moved into {b}, each read back" if b else "")
                            + (f"; made {', '.join(r['created'])}" if r["created"] else "")
                            + (f"; PROBLEMS: {'; '.join(r['problems'])}" if r["problems"] else ""))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("camera_bins", args, run, ctx, wid_box)
    page = _page(r.pop("results"), args)
    r["results"] = page.pop("rows")
    r.update(page)
    return r


def retag_input_space(args, ctx):
    _require_sha(args)
    wid_box = []

    def run():
        r = retag.retag_input_space(ctx.session.get(), args["project"], folder=args["folder"],
                                    clips=args.get("clips"), dry_run=args["dry_run"],
                                    project_id=args.get("project_id"),
                                    check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"),
                                    before_write=lambda undo: journal.note(
                                        wid_box[0], "retag_input_space", "undo", undo))
        c = ", ".join(f"{n} {k}" for k, n in sorted(r["counts"].items())) or "no clips"
        rows = r["results"]
        planned = [retag.describe(e) for e in rows if e["result"] == "planned"]
        person = [e["name"] for e in rows if e["result"] == "needs a person"]
        r["summary"] = (f"in '{r['folder']}': {c}"
                        + (f"; would retag {'; '.join(planned[:10])}"
                           + (f" and {len(planned) - 10} more" if len(planned) > 10 else "")
                           if planned else "")
                        + ("; each tag read back" if r["retagged"] else "")
                        + (f"; NEEDS A PERSON (detect could not pin): {', '.join(person[:10])}"
                           if person else "")
                        + (f"; PROBLEMS: {'; '.join(r['problems'])}" if r["problems"] else "")
                        + _how(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        r = _go("retag_input_space", args, run, ctx, wid_box)
    page = _page(r.pop("results"), args)
    r["results"] = page.pop("rows")
    r.update(page)
    return r


def smart_reframe(args, ctx):
    _require_sha(args)

    def run():
        return resolve21.smart_reframe(
            ctx.session.get(), args["project"], args["timeline"],
            track=args["track"], items=args.get("items"), max_items=args.get("max_items"),
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            expect_sha=args.get("plan_sha"), check_cancel=ctx.check_cancel)

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("smart_reframe", args, run, ctx)


def insert_generator(args, ctx):
    _require_sha(args)

    def run():
        r = timelineedit.insert_generator(
            ctx.session.get(), args["project"], args["timeline"], args["kind"], args["name"],
            args["frame"], dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        what = (f"the {r['kind']} generator '{r['name']}' at frame {r['frame']} "
                f"({r['timecode']}) of '{r['timeline']['name']}'")
        if r["dry_run"]:
            r["summary"] = (f"would insert {what}: " + (
                f"{len(r['under'])} item(s) under the frame may be split and {r['later']} later "
                "one(s) moved" if r["under"] or r["later"] else "nothing lies under or after it")
                + _how(r))
            return r
        got = r["inserted"]
        r["created"] = [got["name"]] if got else []
        r["summary"] = (
            (f"inserted {what}: '{got['name']}' on {got['track']}, {got['frames']} frames, read "
             "back" if got else f"FAILED to insert {what}: no new item with no media pool clip "
             f"starts there (the call answered {r['returned']}; a wrong name and a locked "
             "destination track look the same)")
            + ("; OTHER ITEMS CHANGED: " + ", ".join(
                f"{n} {w}" for w, n in r["changed_counts"].items()) + ", see changed"
               if r["changed"] else "; no other item of the timeline changed")
            + (f"; {r['before_any_retry']}" if r.get("before_any_retry") else "")
            + (f"; OTHER TIMELINES CHANGED: {', '.join(r['leaks'])}" if r["leaks"] else "")
            + _ui(r))
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("insert_generator", args, run, ctx)


def scene_cuts(args, ctx):
    _require_sha(args)

    def run():
        r = timelineedit.scene_cuts(
            ctx.session.get(), args["project"], args["timeline"], dry_run=args["dry_run"],
            project_id=args.get("project_id"), check_cancel=ctx.check_cancel,
            expect_sha=args.get("plan_sha"))
        tl = f"'{r['timeline']['name']}'"
        items = ", ".join(f"{t} {n}" for t, n in r["counts"]["before"].items())
        if r["dry_run"]:
            r["summary"] = f"would detect scene cuts and cut {tl} at each (items now: {items})" \
                + _how(r)
            return r
        now = (r["job"]["status"] or {}).get("JobStatus") or r["job"]["reason"]
        r["summary"] = {
            "complete": f"scene cut detection on {tl} is complete",
            "running": f"scene cut detection STILL RUNS on {tl} and the counts are not final: "
                       "follow it with job_status, then read the timeline",
            "unconfirmed": f"scene cut detection on {tl} is NOT CONFIRMED: the call answered "
                           f"{r['returned']}, and its job reads {now}, which nothing ties to "
                           "this run; look at the timeline",
            "not started": f"NOTHING STARTED on {tl}: the call answered {r['returned']}",
        }.get(r["outcome"]) or (f"scene cut detection on {tl} {r['outcome'].upper()} "
                                f"({(r['job']['status'] or {}).get('Error') or 'no reason given'})")
        if r["added"] is not None:
            r["summary"] += (f"; {r['added']} item(s) more than before ({items}; after: "
                             + ", ".join(f"{t} {n}" for t, n in r["counts"]["after"].items()) + ")")
        r["summary"] += "".join(f"; PROBLEM: {p}" for p in r["problems"]) + (
            f"; OTHER TIMELINES CHANGED: {', '.join(r['leaks'])}" if r["leaks"] else "") + _ui(r)
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("scene_cuts", args, run, ctx)


def normalize_audio(args, ctx):
    _require_sha(args)

    def run():
        return resolve21.normalize_audio(
            ctx.session.get(), args["project"], args["timeline"],
            track=args["track"], items=args.get("items"),
            normalization_mode=args["normalization_mode"],
            target_level=args["target_level"],
            set_level_mode=args["set_level_mode"],
            true_peak=args["true_peak"],
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            expect_sha=args.get("plan_sha"), check_cancel=ctx.check_cancel)

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("normalize_audio", args, run, ctx)


def extras_package(args, ctx):
    _require_sha(args)

    def run():
        r = resolve21.extras_package(
            ctx.session.get(), args["project"], args["action"], args["name"],
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            check_cancel=ctx.check_cancel, expect_sha=args.get("plan_sha"))
        install, name = r["action"] == "install", f"'{r['package']['name']}'"
        size = resolve21.size_text(r["package"]["download_bytes"])
        if r["dry_run"]:
            r["summary"] = (
                (f"would queue the download and install of the Extras package {name}, {size}, and "
                 "of what it depends on. ASK A PERSON FIRST: each install needs their yes to this "
                 "package and size" if install else
                 f"would queue the removal of the Extras package {name} from the application"
                 + ("; IT IS DOWNLOADING, and this cancels the download"
                    if r["package"]["status"] == "downloading" else ""))
                + _how(r))
            return r
        r["summary"] = {
            "queued": f"queued the install of {name}; it is NOT installed yet: it reads "
                      f"{r['status_now']}, progress {r['progress_now']}. Follow it with "
                      "list_extras_packages",
            "installed": f"{name} reads installed",
            "not installed": f"{name} reads not installed",
            "unconfirmed": f"the {r['action']} of {name} is NOT CONFIRMED: the call answered "
                           f"{r['returned']} and the package reads {r['status_now']}"
                           + (f" ({r['unread']})" if r.get("unread") else "")
                           + "; look at list_extras_packages before any retry",
            "not started": f"NOTHING STARTED: {name} still reads {r['status_now']} (the call "
                           f"answered {r['returned']})"}[r["outcome"]] + "".join(
            f"; {x['name']} went from {x['was']} to {x['now']}" for x in r["also_changed"]) + (
            f"; NOT ASKED FOR: {', '.join(r['leaks'])}" if r["leaks"] else "")
        return r

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("extras_package", args, run, ctx)


def quick_export_review(args, ctx):
    _require_sha(args)

    def run():
        return resolve21.quick_export_review(
            ctx.session.get(), args["project"], args["timeline"],
            target_dir=args["target_dir"], custom_name=args["custom_name"],
            preset=args["preset"], personal_mode=args["personal_mode"],
            dry_run=args["dry_run"], project_id=args.get("project_id"),
            expect_sha=args.get("plan_sha"), check_cancel=ctx.check_cancel)

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("quick_export_review", args, run, ctx)


def create_project(args, ctx):
    _require_sha(args)

    def run():
        return resolve21.create_project(
            ctx.session.get(), args["project"],
            confirm_switch_from=args.get("confirm_switch_from"),
            color_preset=args.get("color_preset"),
            settings_preset=args.get("settings_preset"),
            fps=args.get("fps"),
            personal_mode=args["personal_mode"],
            dry_run=args["dry_run"],
            expect_sha=args.get("plan_sha"), check_cancel=ctx.check_cancel)

    with api.ResolveLock(timeout=WRITE_LOCK_WAIT):
        return _go("create_project", args, run, ctx)


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

PROJECT = {
    "project": {"type": "string", "minLength": 1, "description": "Open project's exact name."},
    "project_id": {"type": "string", "description": "Open project's unique id."},
}
DRY_RUN = {
    "dry_run": {"type": "boolean", "default": True, "description": "Plan only (default)."},
    "plan_sha": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                 "description": "plan_sha from a dry run; required when dry_run is false."},
}


def register(registry):
    registry.add(Tool(
        "ingest",
        "Import media into camera bins (parent/Camera) and tag Input Color Space and Data Level "
        "from detect, reading each tag back. Needs a colour-managed project. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "paths": {"type": "array", "minItems": 1, "maxItems": 500, "items": {"type": "string"},
                      "description": "Absolute media file or folder paths."},
            "parent": {"type": "string", "minLength": 1, "default": "Source"},
            **DRY_RUN,
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
         "required": ["project", "paths"], "additionalProperties": False},
        ingest, title="Ingest media", annotations=WRITE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "counts": {"type": "object"},
            "results": {"type": "array"}}, "required": ["summary", "dry_run", "results"]}))
    registry.add(Tool(
        "cut",
        "Build '<prefix>_<clip> [auto]' timelines and optional 9:16/1:1 reframed versions from a "
        "cut manifest, gated by endcheck and optional exclude list. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "manifest": {"type": "string", "description": "Absolute cut manifest path."},
            "exclude": {"type": "string", "description": "Absolute exclude list JSON path."},
            "prefix": {"type": "string", "pattern": "^[A-Za-z0-9-]{1,24}$", "default": "SW"},
            "clips": {"type": "array", "items": {"type": "string"}},
            "force": {"type": "boolean", "default": False},
            "audio": {"type": "boolean", "default": True},
            "make_9x16": {"type": "boolean", "default": True},
            "aspects": {"type": "array", "items": {"type": "string", "enum": ["9x16", "1x1"]},
                        "uniqueItems": True},
            **DRY_RUN},
         "required": ["project", "manifest"], "additionalProperties": False},
        cut, title="Cut clip timelines", annotations=WRITE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "would_create": {"type": "array"},
            "created": {"type": "array"}}, "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "duplicate_timeline_auto",
        "Duplicate a timeline to a new ' [auto]' name and verify every item against the origin. "
        "Restores UI. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "description": "Origin timeline name or unique id."},
            "new_name": {"type": "string", "pattern": " \\[auto\\]$"},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        duplicate_timeline_auto, title="Duplicate a timeline as [auto]", annotations=WRITE))
    registry.add(Tool(
        "set_current_timeline",
        "Switch the project's current timeline (or restore_to a prior one) and read it back. "
        "Warns on non-[auto] timelines; pass timeline or restore_to. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1},
            "restore_to": {"type": "string", "minLength": 1},
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        set_current_timeline, title="Make a timeline current", annotations=WRITE))
    registry.add(Tool(
        "set_color_management",
        "Set Resolve Color Management ('managed' or 'managed-dwg') on the open project and read "
        "each key back. Warns and exports a .drp snapshot if project is not empty. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "preset": {"type": "string", "enum": ["managed", "managed-dwg"], "default": "managed"},
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        set_color_management, title="Set colour management", annotations=DESTRUCTIVE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "preset": {"type": "string"},
            "would_change": {"type": "array"}}, "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "timeline_from_clips",
        "Build a new ' [auto]' V1 timeline from a bin or explicit clip list in name, path or given "
        "order, verified item by item. Restores UI. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "name": {"type": "string", "pattern": " \\[auto\\]$", "minLength": 8},
            "bin": {"type": "string", "minLength": 1},
            "clips": {"type": "array", "minItems": 1, "maxItems": 500, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1}},
            "order": {"type": "string", "enum": ["name", "path", "given"], "default": "name"},
            "fps": {"type": "string", "enum": ["filmed"]},
            "width": {"type": "integer", "minimum": 16, "maximum": 16384},
            "height": {"type": "integer", "minimum": 16, "maximum": 16384},
            **DRY_RUN,
            **PAGING, "limit": _limit(100, 500)},
         "required": ["project", "name"], "additionalProperties": False},
        timeline_from_clips, title="Build a timeline from clips", annotations=WRITE))
    registry.add(Tool(
        "import_timeline",
        "Import an FCPXML file as a new ' [auto]' timeline, verifying video clips and transitions "
        "read back. Optional exclude list. Restores UI. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "name": {"type": "string", "pattern": " \\[auto\\]$", "minLength": 8},
            "file": {"type": "string", "minLength": 1, "description": "Absolute .fcpxml path."},
            "exclude": {"type": "string", "description": "Absolute exclude list JSON path."},
            **DRY_RUN,
            **PAGING, "limit": _limit(100, 500)},
         "required": ["project", "name", "file"], "additionalProperties": False},
        import_timeline, title="Import a timeline from FCPXML", annotations=WRITE))
    registry.add(Tool(
        "apply_grade",
        "Apply a LUT (on one node) or a .drx grade still (with label manifest) to video track items "
        "and read each back. Warns/snapshots non-[auto] timelines; checks for leaks. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "description": "Timeline name or unique id."},
            "track": {"type": "integer", "minimum": 1, "default": 1},
            "items": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1},
                      "uniqueItems": True},
            "lut": {"type": "object", "properties": {
                "path": {"type": "string"},
                "node": {"type": "integer", "minimum": 1, "default": 1}},
                "required": ["path"], "additionalProperties": False},
            "drx": {"type": "object", "properties": {
                "path": {"type": "string"},
                "mode": {"type": "integer", "enum": [0, 1, 2], "default": 0},
                "manifest": {"type": "string"}},
                "required": ["path"], "additionalProperties": False},
            "overwrite": {"type": "boolean", "default": False},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        apply_grade, title="Apply a grade", annotations=DESTRUCTIVE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "targets": {"type": "array"}},
            "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "apply_effect",
        "Apply a Fusion macro from production/fusion-macros (effect: its id) to items on one "
        "video track of a timeline (A timeline not ending ' [auto]' gets a WARNING in the dry run and is snapshotted (duplicated as '<name> [snapshot <date time>]') before the real run writes): add a new Fusion comp named 'rp-fx "
        "<effect>' to each clip, build the macro's tools in it with their keyframes, wire them "
        "between MediaIn1 and MediaOut1, and read the comp back (tools, keyframes, no handle "
        "overshoot, wiring). Nothing existing changes: the comp is new, and an item that "
        "already has a Fusion comp is refused, since the new comp would become the one "
        "that renders, unless all its comps are emptied 'rp-fx' comps (only MediaIn1 and "
        "MediaOut1), which are built into again (plan row 'reuse'). Values are the macro's own; three need "
        "an eye before delivery (person-matte-text's placeholder matte, exposure-flash's "
        "strength, text-word's font and colour; fusion-macros.md). params sets the macro's "
        "whitelisted values (text, size, centre; gain for exposure-flash; speed, speed_to for "
        "retime, a constant speed set on the item itself with no comp; pan_from, pan_to, pan_base, "
        "fade_out for reframe-pan); an unknown key for the macro is refused and each value "
        "is read back. Clips are counted as vertical_apply counts them: a dissolve is a track "
        "item with no clip and is not a number, so items are clip numbers from 1 and spans are "
        "the manifest's span indices from 0 (clip n is span n - 1); give one of them, not both. "
        "Each target row names the clip number and the raw track position. Dry run first; the "
        "real run needs its plan_sha. With ledger (the draft farm's drafts.json) the effect "
        "is checked against what the draft drew: a span it marked not_drawn is flagged in the "
        "dry run and refused in the real run unless override names the effect.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The timeline's name or unique id (one not ending ' [auto]' is warned and snapshotted first)."},
            "effect": {"type": "string", "enum": sorted(cmd_effect.WIRING),
                       "description": "The macro id (fusion-macros.md)."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "The video track (default V1). A montage assembled with a "
                      "scale-window or crop-window is on track 2; V1 holds only its plates."},
            "items": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1},
                      "uniqueItems": True,
                      "description": "Clip numbers on the track, from 1, transitions not "
                                     "counted (default: all clips). Not with spans."},
            "spans": {"type": "array", "minItems": 1,
                      "items": {"type": "integer", "minimum": 0}, "uniqueItems": True,
                      "description": "The manifest's span indices, from 0 (an effects entry's "
                                     "span_index): span i is clip i + 1. Not with items."},
            "ledger": {"type": "string",
                       "description": "Absolute path of the plan's drafts.json from the draft "
                       "farm. The build applies only what the draft drew: the dry run flags "
                       "each effect the draft marked not_drawn, the real run refuses unless "
                       "override names it. Omitted, nothing is checked and the result says so."},
            "draft": {"type": "string",
                      "description": "The picked plan's name in the ledger's drafts; needed "
                      "when the file holds more than one."},
            "override": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                         "description": "Effect names to apply although the draft did not draw "
                         "them. Part of the plan_sha, so name them in the dry run too."},
            "params": {"type": "object", "additionalProperties": False, "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 80},
                "size": {"type": "number"},
                "centre": {"type": "number", "minimum": 0, "maximum": 1},
                "gain": {"type": "number", "minimum": 1, "maximum": 20},
                "speed": {"type": "number"}, "speed_to": {"type": "number"},
                "pan_from": {"type": "number", "minimum": 0, "maximum": 1},
                "pan_to": {"type": "number", "minimum": 0, "maximum": 1},
                "pan_base": {"type": "number", "minimum": 0, "maximum": 1},
                "fade_out": {"type": "number", "minimum": 0, "maximum": 5},
                "out": {"type": "number", "exclusiveMinimum": 0, "maximum": 600},
                "direction": {"type": "string", "enum": ["left", "right", "close", "open"]},
                "height": {"type": "number", "minimum": 0, "maximum": 1},
                "opacity": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
                "strip": {"type": "number", "exclusiveMinimum": 0, "maximum": 1}},
                "description": "Macro settings: text, size (text-word, person-matte-text); "
                               "centre, 0 to 1 across the frame (zoom-push, text-word); gain, 1 to 20, default 2 "
                               "(exposure-flash); speed "
                               "and optional speed_to, which makes a ramp comp (retime); "
                               "pan_from, pan_to, optional pan_base, optional fade_out in "
                               "seconds, 0 to 5 (reframe-pan: the picture also fades to "
                               "black over the item's last fade_out seconds); optional out, "
                               "seconds after the item's start (text-word: the word fades off "
                               "over 3 frames ending there); direction ('close' or 'open') and "
                               "height, 0 to 1 (letterbox-close); direction ('left' or 'right') "
                               "(whip-slide); opacity and strip, above 0 to 1 (white-matte-flash)."},
            **DRY_RUN},
         "required": ["project", "timeline", "effect"], "additionalProperties": False},
        apply_effect, title="Apply a Fusion effect", annotations=WRITE))
    registry.add(Tool(
        "assemble_timeline",
        "Build a method manifest (methods.to_manifest, with optional music {path, in}) as a "
        "new ' [auto]' timeline with MediaPool.AppendToTimeline: every span is cut from its "
        "clip at the clip's own frame rate, so 30 and 60 fps footage lands on a 24 fps "
        "timeline (import_timeline reads FCPXML, which holds one rate for both). The clips "
        "it needs are imported into a bin named 'methods [auto]', the new timeline gets its "
        "own size and fill-and-crop scaling (an item of another shape than it also gets Scaling "
        "Fill, since the timeline setting does not reach the render), a span's static scale "
        "becomes the item's zoom, "
        "a source a person recorded as squeezed in the height (a card record factor below 1: a "
        "lens turned 90 degrees) gets that factor as its items' Zoom X with Zoom Y left at the "
        "scale, read back (no Pixel Aspect Ratio is written for it; the shape rows say when "
        "the frame is wider than the picture and black is left at the sides), "
        "and the music goes on A1 (A2 when the manifest sets camera_sound) from the first frame through the end black as a bed that "
        "ffmpeg cuts first (the in point and a one second fade out baked into a 24-bit 48 kHz "
        "WAV beside the manifest, or in bed_dir; refused inside a git tree). SetFades is not "
        "used: it reads back and does not render (T18). "
        "An end black with no music gets a silent file of that length after the picture, so the "
        "timeline, and a render, reaches the end of it. "
        "The new timeline uses its own settings, so the project's timeline and output colour "
        "spaces (colorSpaceTimeline, colorSpaceOutput) are copied onto it and read back. A "
        "manifest with camera_sound true also places each span's own camera audio on A1 under "
        "its picture (same source frames, same record frame, read back) and the music moves to A2. "
        "camera_sound_lufs (a number, with camera_sound) sets one AudioVolume gain on every "
        "camera item so the A1 bed measures that level (ebur128 over the source ranges used); "
        "refused when it would put the true peak above -1.5 dBTP. With music and camera_sound the "
        "dry run also reports `mix`, the true peak of both summed as placed, and refuses above "
        "-1.5 dBTP. music_gain_db (-40 to 12, with music) is a gain baked into the bed; "
        "music_lufs (-40 to -5, music alone, not with music_gain_db) measures the bed over the span "
        "used and bakes the gain that lands it there (ebur128); the result's `music_level` shows "
        "measured, gain and peak after, refused above -2 dBTP (never limited), and a real run "
        "reads the baked file back; "
        "camera_sound_fade_s (with camera_sound, at most 5 s and half the last shot) bakes the "
        "last shot's camera sound, first stream, with that fade out and places the file on A1 "
        "in its place. The result's per-file lists "
        "are grouped: identical rows merge with a count and the file names. "
        "A clip already in the pool whose Pixel Aspect Ratio the run changes (another non-square "
        "value, replaced with a WARNING; a BRAW file with a person's squeeze record, set with a "
        "WARNING) makes the real run export a .drp snapshot first. Refused: a name that exists or does not end ' [auto]', a "
        "manifest whose fps is not the project's timeline rate, a missing file, a song that "
        "runs out before the bed does. A dissolve is "
        "added with AddTransition (Cross Dissolve, centred on the cut) and its length read "
        "back; any other transition is placed as a cut and named in the plan; effects are "
        "apply_effect's work. Colour (T30): detect runs on every source and the result lists, "
        "per file, the input colour space detect found and what a clip already in the methods "
        "[auto] bin reads. A pool clip in any bin that already reads what the run would write "
        "(ingest's, say) is used as it is, not imported again. On a colour-managed project a clip this run imports and detect can "
        "pin gets Input Color Space and Data Level (written and read back; a pool clip in any "
        "bin that already reads what the run would write, ingest's say, is used as it is; any "
        "other is imported again as a new clip, which is tagged); a clip that was in the "
        "pool is never written, and one that is log by detect and reads Rec.709 is a "
        "problem; a file detect cannot pin gets a note. An unmanaged project is not tagged. "
        "Every item's length is read back. A scale-window or crop-window on any span after the "
        "first opens over the shot before it playing on: the montage then goes on V2 (every "
        "span in its order and at its frame, so item N is still span N) and V1 holds a plate "
        "under each window span, the previous clip counted on from where its span stopped "
        "(37 frames for scale-window, 26 for crop-window, or the span's length when shorter). "
        "Refused when that source ends inside its plate. The result's track says where the "
        "montage is: pass it as track to apply_effect, apply_grade, reframe_apply, stabilize "
        "and vertical_apply, and grade V1 too. With no such span the montage is on V1 alone. "
        "Pass the operator's exclude list as exclude: a manifest naming a take on it is "
        "refused (a span's source or the music file), and the list's hash is part of the plan_sha. "
        "Omitted, nothing is checked and the result's exclude_note says so. With ledger (the draft farm's "
        "drafts.json) and draft, each manifest effect the draft marked not_drawn is flagged in "
        "the dry run and refused in the real run unless override names it; a ledger that is "
        "not this manifest's is refused. "
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "name": {"type": "string", "description": "The new timeline's name, ending ' [auto]'."},
            "manifest": {"type": "string",
                         "description": "Absolute path of the method manifest JSON."},
            "exclude": {"type": "string",
                        "description": "Absolute path of the operator's exclude list, JSON "
                        "with `takes`, a list of file stems, names or path suffixes. A "
                        "manifest naming one is refused."},
            "ledger": {"type": "string",
                       "description": "Absolute path of the plan's drafts.json from the draft "
                       "farm. The build applies only what the draft drew: the dry run flags "
                       "each effect the draft marked not_drawn, the real run refuses unless "
                       "override names it. Omitted, nothing is checked and the result says so."},
            "draft": {"type": "string",
                      "description": "The picked plan's name in the ledger's drafts; needed "
                      "when the file holds more than one."},
            "override": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                         "description": "Effect names to apply although the draft did not draw "
                         "them. Part of the plan_sha, so name them in the dry run too."},
            "bed_dir": {"type": "string",
                        "description": "Absolute folder for the baked music bed; default the "
                        "manifest's own folder. Refused inside a git working tree."},
            "width": {"type": "integer", "minimum": 16, "default": cmd_assemble.SIZE[0]},
            "height": {"type": "integer", "minimum": 16, "default": cmd_assemble.SIZE[1]},
            "fps": {"type": "number", "exclusiveMinimum": 0,
                    "description": "The new timeline's own frame rate (24, 29.97), set while it "
                    "is empty and read back; the project's rate is left alone. Must equal the "
                    "manifest's fps. Omitted, sources that all share one whole rate of 30 or "
                    "less set it (the manifest is retimed to it); otherwise the timeline takes "
                    "the project's rate and a manifest at another rate is refused."},
            **DRY_RUN},
         "required": ["project", "name", "manifest"], "additionalProperties": False},
        assemble_timeline, title="Assemble a method timeline", annotations=WRITE))
    registry.add(Tool(
        "vertical_apply",
        "Finish a 16:9 ' [auto]' montage as 9:16 from a reviewed crops.json (written offline by "
        "`resolve_workflow.py vertical plan`, marked by `vertical review` once its sheet has "
        "been read). When the target timeline does not exist, source_timeline is duplicated to "
        "it and the copy alone is set to 1080x1920; an existing target must already be "
        "1080x1920 and is never resized. On each item of one video track it sets the item's "
        "own Scaling to 3 (fill), Pan to (0.5 - cx) x 1080 x zoom and Tilt to 0, moves the "
        "pivot of an 'rp-fx zoom-push' comp, the centre and size of an 'rp-fx text-word' "
        "comp and the word of an 'rp-fx person-matte-text' comp to the crop centre (its matte "
        "stays on the subject and is not moved), re-renders those comps and reads everything back. Refused, "
        "writing nothing: a target that does not exist and does not end ' [auto]' (one that "
        "exists and does not gets a WARNING and is snapshotted first), crops.json not reviewed, an item "
        "count, name, file or zoom that differs from crops.json. On track 2 or above, a plate "
        "on the track below (an item that starts where montage item N starts and plays the file "
        "of item N - 1) gets item N - 1's crop, with its own zoom, so the outgoing shot does not "
        "move at the cut; other items on that track are left alone and named in unframed_below. "
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The 9:16 target's name, ending ' [auto]'."},
            "crops": {"type": "string",
                      "description": "Absolute path of the reviewed crops.json."},
            "source_timeline": {"type": "string",
                                "description": "The 16:9 timeline to duplicate when the target "
                                               "does not exist yet (name or unique id)."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "The video track (default V1). A montage assembled with a "
                      "scale-window or crop-window is on track 2; V1 holds only its plates."},
            "text_size": {"type": "number", "minimum": 0.001, "maximum": 1,
                          "description": "Text1.Size for every text-word comp (default: fitted "
                                         "to each word)."},
            **DRY_RUN},
         "required": ["project", "timeline", "crops"], "additionalProperties": False},
        vertical_apply, title="Finish a montage as 9:16", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "reframe_apply",
        "Set ZoomX, ZoomY, Pan and Tilt on video track items from a framing plan (reframe_plan "
        "with items) and read each back. Warns/snapshots non-[auto] timelines; checks for leaks. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "description": "Timeline name or unique id."},
            "plan": {"type": "string", "description": "Absolute framing plan JSON path."},
            "track": {"type": "integer", "minimum": 1, "default": 1},
            "items": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1},
                      "uniqueItems": True},
            "allow_bars": {"type": "boolean", "default": False},
            **DRY_RUN},
         "required": ["project", "timeline", "plan"], "additionalProperties": False},
        reframe_apply, title="Apply a framing plan", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "transform_apply",
        "Set Rotation Angle, Zoom (X and Y together), Pan and Tilt on named video items of "
        "one track of an ' [auto]' timeline, from an explicit list, and read each back: the "
        "fix for a clip filmed sideways (rotation 90 or -90 and zoom to fill) or upside down "
        "(rotation 180). Pan and Tilt are the Inspector's Position X and Y in the timeline's "
        "pixels; a negative Tilt moves the picture down. A quarter turn with a zoom below "
        "the frame's long side over its short side (1.778 on 16:9) is warned: black shows "
        "at the sides. A timeline not ending ' [auto]' gets a WARNING in the dry run and is snapshotted (duplicated as '<name> [snapshot <date time>]') before the real run writes. Refused: an index not on the track "
        "or given twice, an entry with nothing to set. An entry the item already carries "
        "writes nothing. After the real run every item on other timelines using the same "
        "media, and every other item of the track, is compared and any change is reported "
        "as a leak. A call of its own sets opacity, crop, flip, anchor point, pitch, yaw or "
        "composite mode instead: all of an item's values in one TimelineItem.SetProperties, "
        "which sets all or none. These cannot share a call with rotation, zoom, pan or tilt. "
        "A value out of range is refused, since Resolve would clip it; a property that cannot "
        "be read is refused; another property that changed fails the item. On Resolve "
        "21.2.2 anchor_y read back as another number than the one sent, which fails the item "
        "and is named in `differs`. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The timeline's name or unique id (one not ending ' [auto]' is warned and snapshotted first)."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "The video track (default V1)."},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "description": "One entry per item: its raw track position (timeline_items "
                                     "index, from 1, a dissolve counted) and at least one value.",
                      "items": {"type": "object", "properties": {
                          "index": {"type": "integer", "minimum": 1},
                          "rotation": {"type": "number", "minimum": -360, "maximum": 360,
                                       "description": "Rotation Angle in degrees; positive "
                                                      "turns counter-clockwise."},
                          "zoom": {"type": "number", "minimum": 0.01, "maximum": 100,
                                   "description": "Zoom X and Y together."},
                          "pan": {"type": "number", "minimum": -100000, "maximum": 100000,
                                  "description": "Position X in timeline pixels."},
                          "tilt": {"type": "number", "minimum": -100000, "maximum": 100000,
                                   "description": "Position Y in timeline pixels; negative "
                                                  "moves the picture down."},
                          "opacity": {"type": "number", "minimum": 0, "maximum": 100},
                          **{f"crop_{s}": {"type": "number", "minimum": 0, "maximum": 32768,
                                           "description": "Pixels, up to the timeline's "
                                           + ("width." if s in ("left", "right") else "height.")}
                             for s in ("left", "right", "top", "bottom")},
                          "crop_softness": {"type": "number", "minimum": -100, "maximum": 100},
                          "crop_retain": {"type": "boolean",
                                          "description": "Retain Image Position."},
                          "flip_x": {"type": "boolean", "description": "Flip horizontally."},
                          "flip_y": {"type": "boolean", "description": "Flip vertically."},
                          **{f"anchor_{s}": {"type": "number", "minimum": -131072,
                                             "maximum": 131072, "description":
                                             f"Pixels, up to 4 timeline {side} either way."}
                             for s, side in (("x", "widths"), ("y", "heights"))},
                          "pitch": {"type": "number", "minimum": -1.5, "maximum": 1.5},
                          "yaw": {"type": "number", "minimum": -1.5, "maximum": 1.5},
                          "composite_mode": {"type": "string",
                                             "enum": list(attributes.COMPOSITE_MODES)}},
                                "required": ["index"], "additionalProperties": False}},
            **DRY_RUN},
         "required": ["project", "timeline", "items"], "additionalProperties": False},
        transform_apply, title="Rotate, zoom and position items", annotations=DESTRUCTIVE))
    tl_field = {"type": "string", "minLength": 1,
                "description": "The timeline's name or unique id (one not ending ' [auto]' is "
                               "warned and snapshotted first)."}
    track_field = {"type": "integer", "minimum": 1, "default": 1,
                   "description": "The video track (default V1)."}
    triple = {"type": "array", "minItems": 3, "maxItems": 3,
              "items": {"type": "number", "minimum": -100, "maximum": 100}}
    WARN = ("A timeline not ending ' [auto]' gets a WARNING in the dry run and is snapshotted "
            "(duplicated as '<name> [snapshot <date time>]') before the real run writes. ")
    LEAK = ("After the real run every other item on this track and every item on other "
            "timelines using the same media is compared with before (graph, version, group, "
            "each node's CDL); a change is reported as a leak. ")
    registry.add(Tool(
        "cdl_apply",
        "Set ASC CDL (slope, offset, power, saturation) on one node of named video track items "
        "via SetCDL and read each back with GetCDL. Warns/snapshots non-[auto] timelines; checks for leaks. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "object", "properties": {
                          "index": {"type": "integer", "minimum": 1},
                          "node": {"type": "integer", "minimum": 1, "default": 1},
                          "slope": triple, "offset": triple, "power": triple,
                          "saturation": {"type": "number", "minimum": 0, "maximum": 4}},
                          "required": ["index"], "additionalProperties": False}},
            **DRY_RUN},
         "required": ["project", "timeline", "items"], "additionalProperties": False},
        cdl_apply, title="Set a node's CDL", annotations=DESTRUCTIVE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "targets": {"type": "array"}},
            "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "copy_grade",
        "Copy the grade of one item (source) onto other items (targets) of the same video "
        "track with TimelineItem.CopyGrades: the current node stack layer, replacing each "
        "target's graph. Each target is read back against the source (its graph and every "
        "node's CDL). " + WARN + "Refused: the source among the targets, a source with no "
        "node graph, a target whose grade version is remote, a target whose graph is not "
        "default unless overwrite is true. " + LEAK +
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "source": {"type": "integer", "minimum": 1,
                       "description": "The item to copy from (raw track position)."},
            "targets": {"type": "array", "minItems": 1, "maxItems": 500,
                        "items": {"type": "integer", "minimum": 1}},
            "overwrite": {"type": "boolean", "default": False,
                          "description": "Replace a target graph that is not default."},
            **DRY_RUN},
         "required": ["project", "timeline", "source", "targets"],
         "additionalProperties": False},
        copy_grade, title="Copy a grade to other items", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "color_versions",
        "One change per call on named items of one video track, each read back: add_version "
        "(a new local grade version `name`), load_version (make the local version `name` "
        "current), rename_version (the local version `name` becomes `new_name`), select_take "
        "(take `take`, from 1, of a take selector), assign_group (put the items in the "
        "project's existing colour group `group`) or remove_from_group (take the items out "
        "of their colour group). create_group acts on the project: it makes a "
        "new, empty colour group `group`, takes no timeline and no items, snapshots nothing "
        "and is read back from the project's group list. Versions are local only, since a "
        "remote one is shared with every timeline using the clip. TWO ACTIONS DELETE, one named "
        "thing each: delete_version (the local version `name` of each "
        "item, never its current or its only one; the real run makes the timeline current and "
        "duplicates it first, an [auto] one too, and `way_back` says what holds the version) and "
        "delete_group (the project's colour group `group`: it takes no timeline and no items, "
        "ungroups every clip in it, and its pre-clip and post-clip grades go with it; the dry "
        "run counts the clips per timeline and the real run exports a .drp first). " + WARN +
        "Refused: a missing name, new_name, take or group, a version the item does not have, "
        "a new_name the item already has, an item that is not a take selector or a take past "
        "its count, a group the project does not have (create_group makes it), a create_group "
        "name the project already has, delete_version of a version that is current or the only "
        "one. An item already in that state writes nothing. " + LEAK +
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(gradewrite.ACTIONS)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items). Every action but "
                                     "create_group and delete_group needs them, and timeline."},
            "name": {"type": "string", "minLength": 1,
                     "description": "The version, for add_version, load_version, "
                                    "delete_version and rename_version (the name it has now)."},
            "new_name": {"type": "string", "minLength": 1,
                         "description": "For rename_version: the version's new name."},
            "take": {"type": "integer", "minimum": 1, "description": "For select_take."},
            "group": {"type": "string", "minLength": 1,
                      "description": "For assign_group, create_group and delete_group."},
            **DRY_RUN},
         "required": ["project", "action"],
         "additionalProperties": False},
        color_versions, title="Grade versions, takes and colour groups",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "item_effect_set",
        "One change per call to the effects on named items of one video track (Resolve 21.2 "
        "TimelineItem.AddEffect, DeleteEffects and the Effect class; this is separate from "
        "apply_effect, which builds Fusion macros): add (category and effect_id, an id that "
        "Resolve.GetEffectsList lists; item_effects with catalog true shows them), enable or "
        "disable (the effects with effect_id, or the one at category and index), move "
        "(that one effect to to_index in its category) or remove (DELETE that one effect of each "
        "item, named by effect_id or by category and index, with its settings: the real run "
        "duplicates the timeline first, an [auto] one too, and `way_back` says what holds it). "
        "Indexes are 1-based. An added effect "
        "has its default settings: the scripting API has no setter for an OFX effect's "
        "parameters, so settings are a screen step. Each write is read back through "
        "GetEffects and that read decides ok (the call's answer is `returned` in the "
        "detail); a move is checked against the category's whole id order. An add that "
        "does not read back may still have landed: its detail carries before_any_retry, "
        "so look at the item in Resolve first, since a retry adds another copy. " + WARN +
        "Refused: an id GetEffectsList does not list, an effect the item does not carry, "
        "effects that cannot be read (GetEffects answers no list, or an effect reads no id "
        "or index), a move or remove naming more than one effect, a to_index past the "
        "count. An item already in that state writes nothing. After the real run the "
        "effect lists of every other item on this track and of every item on other "
        "timelines using the same media are compared with before; a change is reported as "
        "a leak. The real run makes the timeline current, which AddEffect needs (T69), and "
        "puts the UI back. add, disable and remove ran on 21.2.2; enable and move are not run "
        "live yet. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(effects.ACTIONS)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items)."},
            "category": {"type": "string", "enum": list(effects.CATEGORIES)},
            "effect_id": {"type": "string", "minLength": 1,
                          "description": "The effect's id, as GetEffectsList gives it."},
            "index": {"type": "integer", "minimum": 1,
                      "description": "The effect's place in its category, from 1."},
            "to_index": {"type": "integer", "minimum": 1, "description": "For move."},
            **DRY_RUN},
         "required": ["project", "timeline", "action", "items"],
         "additionalProperties": False},
        item_effect_set, title="Add, enable, disable, move or remove item effects",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "output_blanking",
        "Black bars with Resolve's output blanking, in pixels per side, each write read back "
        "(that read decides ok; the call's answer is `returned` in the detail): set_timeline "
        "(the timeline's blanking, seen on every item that uses it), set_items (the named "
        "items of one video track get `blanking` of their own and stop using the timeline's) "
        "or follow_timeline (the named items use the timeline's again; the plan's `current` "
        "keeps the values they had). An item that uses the timeline's reads as own {}, which "
        "is a state and not a failed read (null). " + WARN + "Refused: bars that leave no "
        "picture in the timeline's resolution, an output resolution of another size, a blanking "
        "now that is no picture area counted from the top left corner (as 21.2.2 counts it: "
        "`edges`, `current` and `read_back` are such numbers), a state that cannot be read. A timeline or item already in that state writes nothing. After the "
        "real run what else could change is compared with before and a change is reported as "
        "a leak: for set_timeline the blanking of every other timeline and of every video "
        "item of this one; for items the blanking and grade of the other items of the track "
        "and of every item on other timelines using the same media, and this timeline's own. "
        "The real run makes the timeline current and puts the UI back. The setters are "
        "not run live yet. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(attributes.BLANKING_ACTIONS)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items), for set_items and "
                                     "follow_timeline."},
            "blanking": {"type": "object", "properties": {
                s.lower(): {"type": "integer", "minimum": 0, "maximum": 32768}
                for s in attributes.SIDES},
                "required": [s.lower() for s in attributes.SIDES],
                "additionalProperties": False,
                "description": "The height or width of each bar in pixels, 0 for none; for "
                               "set_timeline and set_items."},
            **DRY_RUN},
         "required": ["project", "timeline", "action"],
         "additionalProperties": False},
        output_blanking, title="Set output blanking (black bars)",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "copy_attributes",
        "Paste named attributes of one item (source) onto other items (targets) of the same "
        "timeline: the Edit page's Paste Attributes, TimelineItem.CopyAttributes, on video "
        "tracks. attributes is an explicit list; group names (allVideoAttributes and the "
        "like) and the audio attributes are not taken, and rippleSequence is left out because "
        "it moves other clips. Each target's attributes are read before and after and "
        "compared with the source's. The detail lists per attribute: confirmed (reads as the "
        "source's now and did not before), already_matched (read so before too), unread "
        "(could not be read back), differs, and also_changed (nobody asked). An item with an "
        "unread or already_matched one also needs the call to answer True (`returned`). "
        "read_back_covers says what a read leaves out, such as keyframes, effect settings "
        "and most of a grade, so look at the picture. colorCorrection REPLACES the target's "
        "grade and is warned. videoPlugins and fusionEffects may replace the target's effects "
        "or add to them, which is known only for one OFX effect pasted twice (it stayed one): a "
        "target that has some is warned. " + WARN + "Refused: an unknown attribute, the source among the "
        "targets, effects or a clip colour asked of a source with none, effects, flags or markers that cannot "
        "be read, and for colorCorrection an item with no node graph or a remote grade "
        "version. " + LEAK + "Their attributes are compared too, and any item of the "
        "timeline that moved or changed length is reported. The real run makes the timeline "
        "current, opens the Edit page unless Edit or Cut is open, and puts the UI back. Dry "
        "run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "source": {"type": "integer", "minimum": 1,
                       "description": "The item to copy from (raw track position)."},
            "source_track": {"type": "integer", "minimum": 1,
                             "description": "The source's video track (default: track)."},
            "targets": {"type": "array", "minItems": 1, "maxItems": 500,
                        "items": {"type": "integer", "minimum": 1},
                        "description": "Raw positions on track (timeline_items)."},
            "attributes": {"type": "array", "minItems": 1, "uniqueItems": True,
                           "items": {"type": "string", "enum": list(attributes.COVERS)}},
            **DRY_RUN},
         "required": ["project", "timeline", "source", "targets", "attributes"],
         "additionalProperties": False},
        copy_attributes, title="Paste attributes onto other items",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "clip_state",
        "One change per call to named items of one video track, each read back (that read "
        "decides ok): color_cache (Resolve's render cache of the item's colour output, `cache` "
        "enabled or disabled, SetColorOutputCache) or fusion_cache (that of its Fusion output, "
        "auto as well, SetFusionOutputCache), which only set the choice, since Resolve renders "
        "the cache itself; or enable or disable (SetClipEnabled on the item). A DISABLED CLIP IS "
        "OUT OF THE PICTURE AND OF EVERY RENDER, and the plan names each. Linked sound is not "
        "switched by the call: every item on every track is compared, and one that switched "
        "along is a leak, named in `linked_changed`. Resolve 21.2.2 refused the cache calls with the stub's bool and "
        "words, so the cache constants' numbers are sent, which is not run live yet; the detail "
        "gives what was `sent`, Resolve's own `answer`, what the call `returned` and whether "
        "Resolve `refused` it. " + WARN + "Refused: a word the action does not take, a state that reads as "
        "none of the words. An item already in that state writes nothing. " + LEAK + "The cache "
        "states and whether an item is enabled are compared too. The real run makes the timeline "
        "current and puts the UI back. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(attributes.STATE_ACTIONS)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items)."},
            "cache": {"type": "string", "enum": list(attributes.CACHE_WORDS),
                      "description": "For color_cache (not auto) and fusion_cache."},
            **DRY_RUN},
         "required": ["project", "timeline", "action", "items"],
         "additionalProperties": False},
        clip_state, title="Render cache of items, items on or off", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "node_set",
        "One change per call to one existing colour node of named items of one video track "
        "(Resolve 21.2 Graph calls), each read back from a fresh graph (that read decides "
        "ok; the setter's answer is `returned` in the detail): label (the node's "
        "label becomes `label`, SetNodeLabel), enable or disable (SetNodeEnabled), color "
        "(SetNodeColor to `color`; an empty string clears it) or cache (SetNodeCacheMode to "
        "`cache`). Name the node by `node` (from 1) or by `node_label`, its current label on "
        "each item. The scripting API creates no node, window or qualifier: those are "
        "screen steps. " + WARN + "Refused: both or neither of node and node_label, a value "
        "the action does not take or lacks, an item with no node graph, a node past the "
        "graph's count, a label that matches no node or more than one, a remote grade "
        "version. An item whose node is already in that state writes nothing. " + LEAK +
        "Node colour and cache mode are compared too. Dry run first; the real run needs its "
        "plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(gradewrite.NODE_ACTIONS)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items)."},
            "node": {"type": "integer", "minimum": 1,
                     "description": "The node's index, from 1."},
            "node_label": {"type": "string", "minLength": 1,
                           "description": "The node's current label, instead of node."},
            "label": {"type": "string", "description": "For label; an empty string clears."},
            "color": {"type": "string", "enum": list(gradewrite.NODE_COLORS),
                      "description": "For color; an empty string clears."},
            "cache": {"type": "string", "enum": list(grade.CACHE_MODES.values()),
                      "description": "For cache."},
            **DRY_RUN},
         "required": ["project", "timeline", "action", "items"],
         "additionalProperties": False},
        node_set, title="Label, enable, disable, colour or cache a node",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "auto_color",
        "One change per call to the automatic colour of named items of one video track "
        "(Resolve 21.2 TimelineItem calls), each read back with GetAutoColorEnabled (that "
        "read decides ok; the call's answer is `returned` in the detail): apply "
        "(ApplyAutoColor analyses one frame of the item and grades it to balance; an auto "
        "colour the item already has is replaced, and the plan warns), enable or disable "
        "(SetAutoColorEnabled on the auto colour it has) or clear (ClearAutoColor). The real "
        "run makes the timeline current and puts the UI back, so by the stub's rule the item "
        "under the timeline's playhead is analysed at the playhead frame and every other at "
        "its first frame; the result says which for each item, and a moved playhead makes "
        "the plan stale. " + WARN + "Refused: an item with no node graph, a remote grade "
        "version, a state that cannot be read (kept apart from an item with no auto "
        "colour), enable or disable on an item with none. " + LEAK + "The auto colour state "
        "is compared too. Automatic colour is a starting point to judge by eye. Every "
        "action ran on 21.2.2 on 2026-12-25. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": list(gradewrite.AUTO_COLOR)},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items)."},
            **DRY_RUN},
         "required": ["project", "timeline", "action", "items"],
         "additionalProperties": False},
        auto_color, title="Apply, switch or clear automatic colour",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "magic_mask",
        "Track, or regenerate, the Magic Mask a person has already drawn on named items of one "
        "video track: track (TimelineItem.CreateMagicMask with mode F forward, B backward or "
        "BI both ways) or regenerate (RegenerateMagicMask, no mode). It draws nothing: the "
        "stroke is a screen step on the Color page, and both calls answered False on an "
        "item nobody had drawn on (T21). NOTHING IS READ BACK: no scripting call reads a "
        "mask's track, so the call's answer is the only evidence, `verified` is always false "
        "and a person must look at the mask over the whole clip; a preview of a re-tracked "
        "mask can be stale (T52). mask_nodes are the nodes that list a Magic Mask tool, which "
        "an empty mask does too; an item with none is warned. " + WARN + "Refused: a mode "
        "missing for track or given for regenerate, an item with no node graph, a remote "
        "grade version. " + LEAK + "Another item's mask cannot be compared. The real run "
        "makes the timeline current, opens the Color page and puts the UI back. It holds the "
        "Resolve lock while it tracks, so give few items; a cancel stops before the next one. "
        "Neither is run live yet on a drawn mask. Dry run first; the "
        "real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, "track": track_field,
            "action": {"type": "string", "enum": ["track", "regenerate"]},
            "mode": {"type": "string", "enum": list(gradewrite.MASK_MODES),
                     "description": "For track: F forward, B backward, BI both ways."},
            "items": {"type": "array", "minItems": 1, "maxItems": 25,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "Raw track positions (timeline_items)."},
            **DRY_RUN},
         "required": ["project", "timeline", "action", "items"],
         "additionalProperties": False},
        magic_mask, title="Track or regenerate a drawn Magic Mask",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "export_frame",
        "Write one frame of a timeline (frame, 0-based from its start) to an image file with "
        "Timeline.ExportFrame (new in Resolve 21.2): the graded, composited picture, or only "
        "a region of it (roi as fractions of the frame, jpg and png only), optionally capped "
        "to max_dimension pixels on the long edge. The path is absolute, .jpg, .png or .tif, "
        "must not exist, and is refused inside a git tree or iCloud. Without compare nothing "
        "in the project changes; the current timeline, page and the timeline's playhead are "
        "put back. The file is checked on disk. With compare it writes an off and on pair "
        "in one call, for a before and after sheet: the frame as it is to the path with .on "
        "before the extension, then the same frame, region and size with the named colour "
        "nodes (Graph.SetNodeEnabled) or the one item effect (Effect.SetIsEnabled) switched "
        "off and read back, to the path with .off, and then each is switched back on and "
        "read back, also when the second export fails. One that is already off is left "
        "alone. That is a write to the project. " + WARN + "The other items of the track "
        "and every item on other timelines using the same media are compared with before; "
        "a change is reported as a leak. Refused before anything is written: a frame "
        "outside the item, a node or effect the item does not have, a remote grade "
        "version, nothing that is on. A pair whose two pictures are identical (the same "
        "bytes, or the same pixels where Pillow is installed) is refused and no file is "
        "kept: the preview was stale or the node does nothing at that frame. compare on an "
        "effect makes the timeline current for the write and is not run live. Dry run first; "
        "the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "The timeline's name or unique id (with compare, one "
                                        "not ending ' [auto]' is warned and snapshotted "
                                        "first)."},
            "frame": {"type": "integer", "minimum": 0, "default": 0},
            "path": {"type": "string", "minLength": 1},
            "roi": {"type": "object", "properties": {
                k: {"type": "number", "minimum": 0, "maximum": 1}
                for k in ("x", "y", "width", "height")},
                "required": ["x", "y", "width", "height"], "additionalProperties": False},
            "max_dimension": {"type": "integer", "minimum": 16, "maximum": 16384},
            "quality": {"type": "integer", "minimum": 1, "maximum": 100,
                        "description": "JPEG quality (default 100)."},
            "compare": {
                "type": "object",
                "description": "Write an off and on pair: name the item and either nodes or "
                               "effect.",
                "properties": {
                    "track": {"type": "integer", "minimum": 1,
                              "description": "The video track (default V1)."},
                    "item": {"type": "integer", "minimum": 1,
                             "description": "The item's raw track position (timeline_items)."},
                    "nodes": {"type": "array", "minItems": 1, "maxItems": 50,
                              "items": {"type": ["integer", "string"], "minimum": 1,
                                        "minLength": 1},
                              "description": "Colour nodes of the item, each by index (from "
                                             "1) or by its label."},
                    "effect": {"type": "object", "properties": {
                        "category": {"type": "string", "enum": list(effects.CATEGORIES)},
                        "index": {"type": "integer", "minimum": 1}},
                        "required": ["category", "index"], "additionalProperties": False,
                        "description": "One effect of the item, by its category and 1-based "
                                       "index (item_effects lists them)."}},
                "required": ["item"], "additionalProperties": False},
            **DRY_RUN},
         "required": ["project", "timeline", "path"], "additionalProperties": False},
        export_frame, title="Export a timeline frame", annotations=WRITE))
    registry.add(Tool(
        "export_thumbnails",
        "Write several frames of one source as one labelled grid image with ExportThumbnails "
        "(Resolve 21.2), for looking over a grade or a cut in one picture. One source per "
        "call: timeline alone, timeline with item (and track), or clip, a media pool clip "
        "by unique id or exact name. A clip's cells are its source frames: no timeline grade "
        "is claimed to show there. frames are 0-based offsets from the source's start, each "
        f"checked against its length, at most {framewrite.MAX_THUMBNAILS}, drawn left to "
        "right in the order given; labels (one per frame) replace the offsets drawn over the "
        "cells. max_dimension caps the long edge of the whole sheet, so more frames make "
        "smaller cells. The path is absolute, .jpg, .png or .tif, must not exist, and is "
        "refused inside a git tree or iCloud. Nothing in the project changes; the current "
        "timeline, page and the timeline's playhead are put back. The file is checked on "
        "disk, and width, height, columns and rows are reported. All three sources ran on "
        "21.2.2 on 2026-12-25. Dry run "
        "first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "The timeline's name or unique id."},
            "track": {"type": "integer", "minimum": 1,
                      "description": "With item: its video track (default V1)."},
            "item": {"type": "integer", "minimum": 1,
                     "description": "With timeline: one item by its raw track position "
                                    "(timeline_items)."},
            "clip": {"type": "string", "minLength": 1,
                     "description": "A media pool clip's unique id or exact name, in place of "
                                    "timeline."},
            "frames": {"type": "array", "minItems": 1, "maxItems": framewrite.MAX_THUMBNAILS,
                       "items": {"type": "integer", "minimum": 0}},
            "labels": {"type": "array", "minItems": 1, "maxItems": framewrite.MAX_THUMBNAILS,
                       "items": {"type": "string", "minLength": 1}},
            "path": {"type": "string", "minLength": 1},
            "max_dimension": {"type": "integer", "minimum": 16, "maximum": 16384,
                              "default": framewrite.SHEET_DIMENSION},
            "quality": {"type": "integer", "minimum": 1, "maximum": 100,
                        "description": "JPEG quality (default 100)."},
            **DRY_RUN},
         "required": ["project", "frames", "path"], "additionalProperties": False},
        export_thumbnails, title="Export a grid of frames", annotations=WRITE))
    registry.add(Tool(
        "export_lut",
        "Write the grade of one timeline item as a LUT file with TimelineItem.ExportLUT: a "
        "17, 33 or 65 point .cube, or a Panasonic VLUT (.vlt). A LUT carries only what a LUT "
        "can hold, one colour in and one colour out: no windows, no tracking, no blur, glow, "
        "grain or other spatial or temporal effect of the grade. The path is absolute, ends "
        "in the kind's extension, must not exist, and is refused inside a git tree or "
        "iCloud. Nothing in the project changes; the real run makes the timeline current and "
        "puts the UI back. A .cube is read back from disk: it must state the size asked for "
        "and hold every row, or it is removed and the run fails. The inside of a .vlt is not "
        "checked. The item's grade is part of the plan, so a change to it makes the plan "
        "stale. Refused: an item with no node graph. All four kinds ran on 21.2.2 on "
        "2026-12-25. Dry run first; the "
        "real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "The timeline's name or unique id."},
            "track": track_field,
            "item": {"type": "integer", "minimum": 1,
                     "description": "The item's raw track position (timeline_items)."},
            "kind": {"type": "string", "enum": list(framewrite.LUT_KINDS),
                     "default": "cube33"},
            "path": {"type": "string", "minLength": 1},
            **DRY_RUN},
         "required": ["project", "timeline", "item", "path"], "additionalProperties": False},
        export_lut, title="Export an item's grade as a LUT", annotations=WRITE))
    registry.add(Tool(
        "save_powergrade",
        "Save the grade of one video item as a PowerGrade: make the timeline current, open "
        "the Color page, put the playhead on the item, and, only when the item is the one "
        "clip selected on its timeline (GrabStill takes the selected clip and the API cannot "
        "select one, T49: a person clicks it on screen; the dry run warns), grab a still into the PowerGrade album named album (made when missing), "
        "label it name, export it to out_dir as <name>_<still number>.drx, and write "
        "<name>_<still number>.json beside it, the {num_nodes, labels, enabled} manifest "
        "apply_grade reads the .drx back against. Refused: an item with a default graph, a "
        "still with that label already in the album, a file in out_dir starting <name>_, an "
        "out_dir in a git tree or iCloud. ExportStills writes only while the Gallery panel is "
        "open on the Color page, which no call can open: when it fails, the still stays in the "
        "album and the result says so (no tool deletes from a PowerGrade album). "
        "A PowerGrade album is shared by every project, so no "
        "snapshot is taken; the write only adds, and the dry run warns. The page, current "
        "timeline, current album and the timeline's playhead are put back. The API cannot "
        "add a node or set a Color Space Transform: build the grade first. Dry run first; "
        "the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "The timeline's name or unique id."},
            "track": {"type": "integer", "minimum": 1, "default": 1},
            "item": {"type": "integer", "minimum": 1,
                     "description": "Raw track position (timeline_items index)."},
            "name": {"type": "string", "minLength": 1,
                     "description": "The PowerGrade's label, also the file prefix."},
            "album": {"type": "string", "minLength": 1,
                      "description": "The PowerGrade album, by exact name."},
            "out_dir": {"type": "string", "minLength": 1,
                        "description": "An existing absolute folder for the .drx and manifest."},
            **DRY_RUN},
         "required": ["project", "timeline", "item", "name", "album", "out_dir"],
         "additionalProperties": False},
        save_powergrade, title="Save a grade as a PowerGrade", annotations=WRITE))
    registry.add(Tool(
        "still_albums",
        "Change the project's own still albums in the Gallery, one action per call: create (a "
        "new, empty album named album), import (files, saved stills, into album), grab_all "
        "(one still of every clip of a timeline, at its first or middle frame, into album, "
        "with Timeline.GrabAllStills) or delete_stills (DELETE the named stills from album, each "
        "given as its index, from 1, and the label list_still_albums shows there; any change to "
        "an album since makes the plan stale). album is an exact name; all but create need one "
        "that exists (list_still_albums shows them). The stills of every album are counted "
        "and their labels read before and after, and that decides ok; the calls' own answers "
        "are `returned`. A grab that adds another number of stills than the timeline has "
        "clips is marked for review (exit_status 2). Another album that changed is reported "
        "as a leak. Refused: a name that is taken (create), missing or shared by two albums, "
        "an album whose stills cannot be read, a file that is not a .drx or a still image, a "
        ".drx and its image given together, a still whose label is another than given. The API "
        "deletes no album, and a PowerGrade album is never written. The real run exports the "
        "project as a .drp first (the way back for a deleted still), makes the timeline "
        "current (grab_all), opens the Color page (all but create), and puts the "
        "current album, page, timeline and playhead back. Every action ran on 21.2.2 on "
        "2026-12-25. Dry run first; "
        "the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "action": {"type": "string", "enum": list(powergrade.STILL_ACTIONS)},
            "album": {"type": "string", "minLength": 1,
                      "description": "The still album's exact name."},
            "files": {"type": "array", "minItems": 1, "maxItems": 200, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1},
                      "description": "For import: absolute paths to saved stills "
                                     f"({', '.join(powergrade.STILL_FILES)})."},
            "timeline": {"type": "string", "minLength": 1,
                         "description": "For grab_all: the timeline's name or unique id."},
            "frame": {"type": "string", "enum": list(powergrade.STILL_FRAMES),
                      "description": "For grab_all: which frame of each clip (default first)."},
            "stills": {"type": "array", "minItems": 1, "maxItems": 200,
                       "items": {"type": "object", "properties": {
                           "index": {"type": "integer", "minimum": 1},
                           "label": {"type": "string"}},
                           "required": ["index", "label"], "additionalProperties": False},
                       "description": "For delete_stills: each still's place in the album, from "
                                      "1, and its label there (may be empty)."},
            **DRY_RUN},
         "required": ["project", "action", "album"], "additionalProperties": False},
        still_albums, title="Make or fill a still album, delete stills",
        annotations=DESTRUCTIVE))
    registry.add(Tool(
        "stabilize",
        "Call Resolve's TimelineItem.Stabilize() on video items of one track of an ' [auto]' "
        "timeline (another gets a WARNING and is snapshotted first). It makes the timeline current, opens "
        "the Color page and puts the playhead at each item's start, then calls Stabilize() "
        "item by item and records what it returned (True or False) and the seconds it took. "
        "Stabilize() uses each item's current stabilizer settings (mode, strength, smooth, "
        "zoom) from the Color page, which the API cannot set. THE EFFECT IS NOT VERIFIED: "
        "stabilization is not visible through GetProperty (a 2026-09-26 spike found "
        "SmartReframe's result invisible there; the same is assumed), so the tool reports "
        "only what Stabilize() returned. It can take a long time on large (6K) items, and the "
        "call holds the Resolve lock throughout, so one call does at most max_items (default "
        "10, at most 25) and names the rest; stabilize a small sample first and check it by eye. A cancel stops before the next "
        "item. The current timeline, page and playhead are put back. Dry run first; the real "
        "run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The timeline's name or unique id (one not ending ' [auto]' is warned and snapshotted first)."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "The video track (default V1). A montage assembled with a "
                      "scale-window or crop-window is on track 2; V1 holds only its plates."},
            "items": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1},
                      "uniqueItems": True,
                      "description": "Raw item positions on the track, from 1, a dissolve counted "
                                     "(timeline_items index; default: all)."},
            "max_items": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10,
                          "description": "Stabilize at most this many items per call, the first "
                          "of the selection (default 10, at most 25: one call holds the Resolve "
                          "lock); the result's remaining lists the item numbers left."},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        stabilize, title="Stabilize items", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "camera_sound",
        "Place each clip's own camera sound on A1 of an ' [auto]' timeline (another gets a "
        "WARNING and is snapshotted first), under its picture on one video track: the same media pool clip, source "
        "frames and record frame as the picture item, so a picture a person has rotated, "
        "cropped or trimmed keeps its sound in step. Refused unless A1 exists and is empty. "
        "Nothing that existed changes: the video items are read before and after, and every "
        "placed item is read back for start and length against its picture. An item with no "
        "media pool clip (a dissolve, title, generator) is skipped and listed. Audio streams a "
        "source spills onto new tracks are reported as a problem, never deleted. The current "
        "timeline, page and playhead are put back. Dry run first; the real run needs its "
        "plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The timeline's name or unique id (one not ending ' [auto]' is warned and snapshotted first)."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "The video track whose clips get their sound (default V1)."},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        camera_sound, title="Place camera sound under the picture", annotations=WRITE))
    registry.add(Tool(
        "queue_render",
        "Queue one render job for a delivery destination (or several via destinations) under the "
        "house file name; never starts a render. Warns on non-[auto] timelines; restores UI. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "description": "Timeline name or unique id."},
            "destination": {"type": "string", "minLength": 1,
                            "description": "Delivery destination key (" + ", ".join(destination_keys()) + ")."},
            "destinations": {"type": "array", "minItems": 2, "maxItems": 12, "uniqueItems": True,
                             "items": {"type": "string", "minLength": 1},
                             "description": "Multiple destinations queued under one plan_sha."},
            "name": {"type": "object", "properties": {
                "show": {"type": "string", "pattern": f"^{deliver.SHOW}$"},
                "episode": {"type": "integer", "minimum": 0, "maximum": 999},
                "guest": {"type": "string", "pattern": f"^{deliver.WORD}$"},
                "index": {"type": "integer", "minimum": 1, "maximum": 99},
                "slug": {"type": "string", "pattern": f"^{deliver.SLUG}$"},
                "client": {"type": "string", "pattern": f"^{deliver.WORD}$"}},
                "additionalProperties": False,
                "description": "File-name parts (show/episode/guest/index/slug, or client/slug)."},
            "target_dir": {"type": "string", "description": "Absolute target folder outside git."},
            "flat_pass": {"type": "string", "enum": ["off", "clip_settings", "on"],
                          "description": "Leave the grade out: every clip, or flagged clips."},
            "disable_sizing": {"type": "boolean",
                               "description": "Leave sizing and output blanking out."},
            "check_size": {"type": "boolean",
                           "description": "Refuse a size Resolve does not list for the codec."},
            **DRY_RUN},
         "required": ["project", "timeline"],
         "additionalProperties": False},
        queue_render, title="Queue a render", annotations=WRITE,
        retired_args=QUEUE_RENDER_RETIRED,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}, "exit_status": {"type": "integer"}},
            "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "render_job_delete",
        "Delete ONE job from the render queue by its id (render_queue_status lists them; "
        "Project.DeleteRenderJob). There is no way to name all jobs. The dry run shows the job as "
        "Resolve lists it: timeline, folder, file, size and status; the queue does not say who "
        "made a job, so ask when these tools did not queue it. Refused: while a render runs or "
        "when that cannot be read, a queue that cannot be read, an id it does not hold, a queue "
        "that changed since the dry run. The real run exports the project as a .drp first, but "
        "whether that holds the render queue is not known: take the deletion as final, and keep "
        "`job`, the settings to queue it again. The queue is read back: the job is off it and "
        "every other is as it was. Not run live yet as a tool. Dry run first; the real run needs "
        "its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "job_id": {"type": "string", "minLength": 1, "description": "The job's JobId."},
            **DRY_RUN},
         "required": ["project", "job_id"], "additionalProperties": False},
        render_job_delete, title="Delete one render job", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "create_captions",
        "Run Resolve Studio auto captions on a timeline with no existing subtitle items, sized "
        "for its aspect shape. Warns/snapshots non-[auto] timelines; restores UI. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "description": "Timeline name or unique id."},
            "language": {"type": "string", "enum": sorted(workflows.CAPTION_LANGUAGES),
                         "default": "en"},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        create_captions, title="Create auto captions", annotations=WRITE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}}, "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "sync",
        "Stack dual-system sound on a new ' [auto]' timeline: the reference camera clip on "
        "V1/A1, the other recording on A2 (or a second camera on V2/A2) at the offset measured "
        "from their audio (as sync_measure), then read every placement back: start and source "
        "start exactly as planned, length within a frame. reference and other are media-pool "
        "clips (unique id, file path or name), or, with bin, files imported into that new bin "
        "at the pool's root, which the run owns. Only then may autosync run Resolve's "
        "AutoSyncAudio on them; its result is read back through a second [auto] timeline and "
        "compared with the measured offset, never trusted alone. A weak or inconsistent match is "
        "refused; a placement that leaves either end of the overlap more than half a frame out "
        "(rounding plus half the drift) is reported with the retime that would cancel the "
        "drift, never corrected. When the settings guard is enabled "
        "(RPRESOLVE_SETTINGS_GUARD=on; off by default), a timeline whose settings read "
        "differently after its custom-settings write is named SETTINGS DRIFT "
        "(settings_drift_rows); it is reported, nothing is set back, and the exit status does "
        "not change. "
        "Making a multicam clip stays a hand step. Dry run first; the real run needs its "
        "plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "reference": {"type": "string", "minLength": 1,
                          "description": "The camera clip: a pool clip's unique id, file path "
                          "or name; with bin, an absolute file path."},
            "other": {"type": "string", "minLength": 1,
                      "description": "The audio file or second camera, the same way."},
            "bin": {"type": "string", "pattern": "^[A-Za-z0-9 _.()-]{1,80}$",
                    "description": "Import the two files into this new bin (it must not exist)."},
            "name": {"type": "string", "pattern": " \\[auto\\]$",
                     "description": "Timeline name; must end ' [auto]' (default: '<reference> "
                     "sync [auto]')."},
            "autosync": {"type": "boolean", "default": False,
                         "description": "With bin: also run AutoSyncAudio on the imported clips "
                         "and check it."},
            "window_s": {"type": "number", "minimum": 5, "maximum": 300, "default": 30,
                         "description": "Seconds per measuring window."},
            **DRY_RUN},
         "required": ["project", "reference", "other"], "additionalProperties": False},
        sync, title="Sync dual-system sound", annotations=WRITE))
    registry.add(Tool(
        "trim_review_markers",
        "Add trim-review rows as markers on an ' [auto]' timeline: long silences (Blue), "
        "fillers (Yellow), repeats (Purple) and Whisper loops (Red) in the parts of the source "
        "the timeline plays, each with its suggestion and confidence in the note, each read "
        "back with GetMarkers. It adds markers only: nothing is cut, rippled or deleted. A row "
        "that would land on a frame already holding a marker is refused and reported. Give a "
        "cut manifest (its source and words), or a source with its words. The timeline is made "
        "current while marking and the UI is put back. Dry run first; the real run needs its "
        "plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string",
                         "description": "The timeline's name or unique id (one not ending ' [auto]' is warned and snapshotted first)."},
            "manifest": {"type": "string", "description": "Absolute path of a cut manifest."},
            "source": {"type": "string",
                       "description": "Absolute path of the source media, instead of a manifest."},
            "words": {"type": "string",
                      "description": "Absolute path of the word JSON (default: the manifest's; "
                      "without it, silences only)."},
            **REVIEW_PROPS, **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        trim_review_markers, title="Mark silences and fillers", annotations=WRITE))
    registry.add(Tool(
        "relink",
        "Point the open project's offline clips (File Path missing on disk) at files under "
        "search_roots that verify as the same take: start timecode, frame count (one frame of "
        "slack), resolution and frame rate must all be known and agree. A name alone never "
        "relinks; stills and audio-only clips are reported UNVERIFIABLE and left alone; two "
        "verified files of different sizes are AMBIGUOUS and left alone. Online clips are left "
        "alone unless online is true: then an online clip with another file that verifies as the "
        "same take (never its own file) is planned too, with a WARNING. A real run exports the "
        "project as a .drp snapshot first and writes nothing if that fails. Uses Resolve's RelinkClips (the folder only), which should leave the clip's "
        "identity, timeline items, grade and tags alone; each clip is read back, and a property "
        "that reads differently afterwards is reported, never set back. That has not yet been "
        "confirmed on a live project: try it on a scratch project first. An unmounted share or drive "
        "reads as offline, so check the dry run's offline paths. Keep search_roots narrow: they "
        "are walked while the lock is held. max_items relinks a sample first; dry run again "
        "before the rest. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "search_roots": {"type": "array", "minItems": 1, "maxItems": 20,
                             "items": {"type": "string"},
                             "description": "Absolute folders to search for the files (walked "
                             "recursively; earlier folders win between identical copies)."},
            "folder": {"type": "string",
                       "description": "Only the clips in this media pool bin and below, "
                       "e.g. 'Source/GH7'. Default: the whole pool."},
            "max_items": {"type": "integer", "minimum": 1, "maximum": 5000,
                          "description": "Relink at most this many verified clips (a sample)."},
            "online": {"type": "boolean", "default": False,
                       "description": "Plan online clips too (move each to another copy of the "
                       "same take), with a warning."},
            **DRY_RUN,
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
         "required": ["project", "search_roots"], "additionalProperties": False},
        relink, title="Relink offline clips", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "link_proxies",
        "Link each BRAW clip of the open project to its ProRes LT proxy (made in the background "
        "after ingest, ~/Movies/RPProxies/<project>) and set the project to prefer proxies; "
        "every link is read back. A clip no timeline uses then takes the rate it was filmed at. A clip whose proxy has not landed is reported and left "
        "alone, so run it again later. The source file, grades and timelines are not touched. "
        "A real run that links or switches the mode exports a .drp snapshot of the project "
        "first and writes nothing if that fails. "
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "folder": {"type": "string", "description": "Absolute folder holding the proxies. "
                       "Default: ~/Movies/RPProxies/<project>."},
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        link_proxies, title="Link BRAW proxies", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "card_set",
        "Offline, never Resolve: record what a person said about a copied camera card, in its "
        "record (<CAM>-<id6>.card.json): the squeeze answer (1 is spherical; for the whole card, or "
        "for the clips named by clip id or file name) and the project slug. A lens turned 90 "
        "degrees squeezes the height: give its factor with axis 'height' and 1 / factor is "
        "recorded (1.5 becomes 0.6667). Nothing else is "
        "writable here. It replaces the record atomically, keeping every key it had and "
        "upgrading a schema 1 record to 2; it never touches the footage, SHA256SUMS, offsite.txt "
        "or a squeeze.json, and refuses inside a git working tree. It plans first like the write "
        "tools: dry run, then the real run with its plan_sha; the record is read back through "
        "the loader and journalled.",
        {"type": "object", "properties": {
            "path": {"type": "string", "description": "Absolute path of a card copy, a file in it, "
                     "or one of its sidecars."},
            "squeeze": {"type": "number", "minimum": 0.4, "maximum": 2.5,
                        "description": "The squeeze factor; 1 is spherical. Below 1 is a squeeze "
                        "in the height, 1 over the lens's factor (or give the lens's factor "
                        "with axis 'height')."},
            "axis": {"type": "string", "enum": ["width", "height"],
                     "description": "Where the squeeze is. 'height' (a lens turned 90 degrees) "
                     "records 1 / squeeze. Default 'width'."},
            "clips": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 500,
                      "description": "Clip ids (<CAM>-<id6>/<stem>) or file names the squeeze is "
                      "for. Omit it to answer for every clip not named."},
            "project_slug": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$",
                             "description": "The project this card belongs to."},
            **DRY_RUN},
         "required": ["path"], "additionalProperties": False},
        card_set, title="Record a card's answers", annotations=WRITE))
    registry.add(Tool(
        "deliver_captions",
        "Offline, never Resolve: convert Resolve's TTML sidecar beside a render to a zero-based "
        ".srt (subtracting start timecode, verifying cues, moving TTML to Trash unless keep_ttml). Dry run first.",
        {"type": "object", "properties": {
            "file": {"type": "string", "description": "Absolute rendered file path."},
            "destination": {"type": "string", "minLength": 1,
                            "description": "Sidecar destination key (" + ", ".join(destination_keys()) + ")."},
            "track": {"type": "string", "minLength": 1},
            "keep_ttml": {"type": "boolean", "default": False},
            **DRY_RUN},
         "required": ["file", "destination"], "additionalProperties": False},
        deliver_captions, title="Captions sidecar to .srt", annotations=WRITE))
    registry.add(Tool(
        "deliver_fix_loudness",
        "Offline, never Resolve: the loudness fix of the deliver loop. A two-pass loudnorm of the "
        "render's first audio stream to the destination's target, video copied untouched, written "
        "as '<stem>.loudfix<ext>' beside the render, then checked as deliver_check checks the "
        "original. Additive only: it never overwrites or replaces (the CLI's --replace, which "
        "moves the original to the Trash, stays a CLI choice). For a destination with no loudness target "
        "(a client master) it writes a peak-only copy instead: when the true peak is over the ceiling, "
        "the audio gain is lowered just under it and the video copied, and when it is not, nothing is "
        "written. Refused when the .loudfix file exists. A caption sidecar not yet made into an .srt "
        "fails the copy's check (run deliver_captions first). It reads the whole file twice, so it plans first like the write tools: dry "
        "run, then the real run with its plan_sha. The result is numbers: the ear check is a "
        "person's.",
        {"type": "object", "properties": {
            "file": {"type": "string", "description": "Absolute path of the rendered file."},
            "destination": {"type": "string", "minLength": 1,
                            "description": "The destination it was rendered for (at start: " +
                            ", ".join(destination_keys()) + ")."},
            "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?(/\d+)?$",
                    "description": "The timeline's frame rate to assert in the check."},
            "size": {"type": "string", "pattern": r"^\d+x\d+$",
                     "description": "WIDTHxHEIGHT to assert for a timeline-size destination."},
            **DRY_RUN},
         "required": ["file", "destination"], "additionalProperties": False},
        deliver_fix_loudness, title="Fix a render's loudness", annotations=WRITE))
    registry.add(Tool(
        "clip_keywords",
        "Write theme keywords and a description onto media pool clips from a TSV plan "
        "(clip_id, keywords separated by semicolons, description), so footage can be "
        "filtered by theme in Resolve. Keywords are added after a clip's existing ones (never "
        "removed or reordered, duplicates skipped); the description is set where the clip's is "
        "empty, and another description is replaced with a WARNING while it still reads as at "
        "plan time (the undo record keeps it). A real run that writes exports a .drp snapshot "
        "of the project first and writes nothing if that fails. "
        "A clip not found, offline or ambiguous (two clips of one name) is reported, never "
        "guessed; use a unique id. Each write is read back. Check the plan offline with "
        "`resolve_workflow.py clip-keywords-check`. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "plan": {"type": "string", "description": "Absolute path of the plan TSV."},
            **DRY_RUN},
         "required": ["project", "plan"], "additionalProperties": False},
        clip_keywords, title="Write clip keywords", annotations=WRITE))
    registry.add(Tool(
        "clip_transcription",
        "Resolve's own transcription of one media pool clip. action transcribe starts it "
        "(MediaPoolItem.TranscribeAudio) and returns while it runs: follow it with job_status. "
        "action export writes a screened copy to path as Whisper-shaped JSON with times in "
        "seconds and speakers as Speaker 1, 2: singing, music and hallucinations are withheld "
        "by listening to the clip's own file, and when that screen cannot run nothing is "
        "written. The result gives ranges, kinds, speakers and counts, never text. A clip that "
        "has a transcription needs overwrite. transcribe exports a .drp first. Not run live "
        "yet. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "action": {"type": "string", "enum": ["transcribe", "export"]},
            "clip": {"type": "string", "minLength": 1,
                     "description": "The pool clip's unique id or exact name."},
            "speaker_detection": {"type": "boolean",
                                  "description": "transcribe: on or off (default: the project's "
                                                 "setting)."},
            "overwrite": {"type": "boolean", "default": False,
                          "description": "transcribe: replace the transcription the clip has."},
            "path": {"type": "string",
                     "description": "export: an absolute .json that does not exist, outside git "
                                    "and iCloud."},
            **PAGING, "limit": _limit(100, 500), **DRY_RUN},
         "required": ["project", "action", "clip"], "additionalProperties": False},
        clip_transcription, title="Clip transcription", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "motion_deblur",
        "Render one media pool clip through Resolve's Motion Deblur to a NEW file, which Resolve "
        "adds to the pool as a new clip (MediaPoolItem.RemoveMotionBlur). The call takes no "
        "folder and the stub names none, so where the file lands is only known afterwards: the "
        "new clip is found by reading the pool before and after, and its file is checked on "
        "disk. It can take a long time, holds the Resolve lock, and a cancel does not stop it "
        "once begun; whether it returns before the render is done is not known, so a file that "
        "still grows is reported. The source's file (size and modification time), marks and "
        "properties and every other pool clip are compared with before. Each run renders another "
        "file: look at the result before any retry. A real run exports a .drp first. Refused: a "
        "clip that is offline or no video, a file_name with a folder or one a pool clip or a "
        "file beside the source has, a render that is running. Not run live yet. Dry run first; "
        "the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "clip": {"type": "string", "minLength": 1,
                     "description": "The pool clip's unique id or exact name."},
            "file_name": {"type": "string", "minLength": 1,
                          "description": "The new file's name, no folder; %{Source Name} stands "
                                         "for the source's name."},
            "format": {"type": "string", "pattern": "^[A-Za-z0-9]+$",
                       "description": "Such as mov or mp4."},
            "codec": {"type": "string", "minLength": 1,
                      "description": "Such as ProRes422, H264 or H265."},
            "extreme": {"type": "boolean", "description": "Extreme mode."},
            "use_marks": {"type": "boolean",
                          "description": "Only the clip's marked in to out range."},
            "source_resolution": {"type": "boolean",
                                  "description": "Render at the source's resolution."},
            "more_gpu_memory": {"type": "boolean", "default": False},
            "encoding_profile": {"type": "string", "minLength": 1,
                                 "description": "H.264 and H.265 only, such as Main10."},
            "encoder": {"type": "string", "enum": ["Native", "MainConcept"],
                        "description": "H.265 only."},
            **DRY_RUN},
         "required": ["project", "clip", "file_name", "format", "codec", "extreme", "use_marks",
                      "source_resolution"], "additionalProperties": False},
        motion_deblur, title="Motion Deblur to a new clip", annotations=WRITE))
    registry.add(Tool(
        "camera_bins",
        "Sort the clips of one media pool bin (default the root) into a bin per camera, "
        "<parent>/<camera> (parent default Source, as ingest makes them). The camera is the "
        "clip's metadata key (default Camera Type); where that is empty, detect reads the "
        "clip's file; with neither the clip goes to <parent>/Unknown. Additive: bins are made "
        "where missing and never deleted or renamed, a bin it empties is kept, and two bins of "
        "one name are refused. Sub-bins of the source bin, timelines, compound clips, stills and sound "
        "with no picture are left where they are; an offline clip with no camera metadata, and "
        "a file detect calls derived, proxy or corrupt, are reported and left. Every move is a "
        "WARNING in the dry run; a real run that moves exports a .drp snapshot of the project "
        "first, journals each clip's bin before, and reads every move back. Timelines do not "
        "change. Imports nothing (ingest does). Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "folder": {"type": "string", "default": "",
                       "description": "The bin whose clips are sorted, as a path from the root "
                       "('Footage/Day 1'); empty for the root."},
            "parent": {"type": "string", "minLength": 1, "default": "Source",
                       "description": "The bin under the root that holds the camera bins."},
            "key": {"type": "string", "default": camerabins.DEFAULT_KEY,
                    "description": "The clip metadata key that names the camera ('Camera Type', "
                    "'Camera #', 'Camera Manufacturer', 'Camera Serial #'); empty to use detect only."},
            "detect": {"type": "boolean", "default": True,
                       "description": "Where the key is empty, read the camera from the file "
                       "with detect (ffprobe and exiftool)."},
            **PAGING, "limit": _limit(100, 500),
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        camera_bins, title="Sort pool clips into camera bins", annotations=WRITE))
    registry.add(Tool(
        "retag_input_space",
        "Set the Input Color Space and Data Level of clips already in the media pool to what "
        "detect reads from each clip's file, the tags ingest writes at import, for a pool "
        "imported before it or tagged wrong. Walks one bin (folder, default the whole pool) and "
        "its sub-bins, or only the clips named (unique ids or exact names; a name that is not "
        "found or names two clips is reported, never guessed). The dry run lists per clip the "
        "current tags, the proposed tags and why; a clip already tagged so is skipped. A clip "
        "detect cannot pin (review) or a corrupt file is never tagged and is listed as needing "
        "a person; an offline clip and a camera RAW (BRAW) clip are listed and not touched; a "
        "project that is not colour managed is refused. Each change is a WARNING, and so is a "
        "clip graded on any timeline (its look changes with its input). A real run exports a "
        ".drp snapshot first, journals each clip's tags before, writes, and reads every tag back "
        "exactly. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "folder": {"type": "string", "default": "",
                       "description": "The bin to walk, with its sub-bins, as a path from the root "
                       "('Source/Panasonic DC-S5M2'); empty for the whole pool."},
            "clips": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "string", "minLength": 1},
                      "description": "Only these clips under folder: unique ids or exact names."},
            **PAGING, "limit": _limit(100, 500),
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        retag_input_space, title="Retag pool clips' input colour space", annotations=WRITE))
    registry.add(Tool(
        "smart_reframe",
        "Run DaVinci Resolve 21.1+ TimelineItem.SmartReframe() on video items of a timeline "
        "to dynamically track and reposition subjects within the timeline's aspect ratio "
        "(e.g. a 9:16 copy). On a non-[auto] timeline, warns and duplicates a snapshot first. "
        "Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "Timeline name or unique id."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "Video track index (default 1)."},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "1-based video item indexes on the track (default all)."},
            "max_items": {"type": "integer", "minimum": 1, "maxItems": 500,
                          "description": "Cap to the first N items for a sample pass."},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        smart_reframe, title="Smart Reframe timeline items", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "insert_generator",
        "Insert ONE generator into a timeline by its name, at `frame` (0-based from the "
        "timeline's start; its length is the end): kind ofx (InsertOFXGeneratorIntoTimeline), "
        "fusion (InsertFusionGeneratorIntoTimeline) or standard (InsertGeneratorIntoTimeline). "
        "IT CAN CUT AND MOVE OTHER ITEMS: a title inserted this way went onto the Edit page's "
        "destination track, which no call reads or sets, split the item under the playhead and "
        "moved every later item of every video track (T53), and a generator did the same on V1. The "
        "dry run counts what lies under and after the frame. Every track is read before and "
        "after: `inserted` is the new item found at the frame and decides ok, `changed` lists every other item that moved, was "
        "cut, is new or is gone (exit_status 2), and another timeline that changed is a leak. No "
        "call lists the generators, so a wrong name shows only as nothing inserted, and the "
        "length is Resolve's own (`frames` in the result). " + WARN + "Refused: a frame past the "
        "end, a track that cannot be read, a playhead that does not read back. The real run "
        "makes the timeline current, opens the Edit page, sets the playhead, and puts the UI "
        "back. No tool takes the generator out again. standard and fusion ran on 21.2.2 on "
        "2026-12-25; the one ofx name tried inserted nothing. Dry run first; the real "
        "run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field,
            "kind": {"type": "string", "enum": list(timelineedit.GENERATORS)},
            "name": {"type": "string", "minLength": 1,
                     "description": "The generator's name as Resolve's Effects panel shows it."},
            "frame": {"type": "integer", "minimum": 0},
            **DRY_RUN},
         "required": ["project", "timeline", "kind", "name", "frame"],
         "additionalProperties": False},
        insert_generator, title="Insert a generator", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "scene_cuts",
        "Have Resolve find the scene changes of a whole timeline and CUT ITS ITEMS THERE "
        "(Timeline.DetectSceneCuts). The call takes no track, range or threshold, and no tool "
        "joins the items again, so run it on a copy (duplicate_timeline_auto). The job runs on "
        "after the call: its status is followed for up to 5 minutes, holding the Resolve lock, "
        "and `outcome` is complete, failed, cancelled, running (follow it with job_status; the "
        "counts are not final), not started or unconfirmed (nothing ties the status to this "
        "run). `counts` has the items per track before and after, and what each track covers "
        "must be as before. " + WARN + "Refused: a timeline with no video clip, a render under "
        "way, a job status that cannot be read or shows a job under way. Another timeline that "
        "changed is a leak. The real run makes the timeline current, opens the Edit page and "
        "puts the UI back. Not run live yet. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT, "timeline": tl_field, **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        scene_cuts, title="Cut a timeline at its scene changes", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "normalize_audio",
        "Run DaVinci Resolve 21.1+ Timeline.NormalizeAudioLevel() on audio items of a track "
        "and read back levels via AnalyzeAudioLevels when available. On a non-[auto] timeline, "
        "warns and duplicates a snapshot first. Dry run first; the real run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1,
                         "description": "Timeline name or unique id."},
            "track": {"type": "integer", "minimum": 1, "default": 1,
                      "description": "Audio track index (default 1)."},
            "items": {"type": "array", "minItems": 1, "maxItems": 500,
                      "items": {"type": "integer", "minimum": 1},
                      "description": "1-based audio item indexes on the track (default all)."},
            "normalization_mode": {"type": "string", "default": "ITU-R BS.1770-4",
                                   "description": "Resolve loudness standard (e.g. 'ITU-R BS.1770-4')."},
            "target_level": {"type": "number", "minimum": -60, "maximum": 0, "default": -14.0,
                             "description": "Target integrated loudness in LUFS (default -14.0)."},
            "set_level_mode": {"type": "string", "enum": ["relative", "independent"],
                               "default": "relative",
                               "description": "Keep relative clip balance or normalize each item independently."},
            "true_peak": {"type": "number", "minimum": -12, "maximum": 0, "default": -1.5,
                          "description": "True peak limit in dBTP (default -1.5)."},
            **DRY_RUN},
         "required": ["project", "timeline"], "additionalProperties": False},
        normalize_audio, title="Normalize timeline audio levels", annotations=DESTRUCTIVE))
    registry.add(Tool(
        "extras_package",
        "Queue the install or the uninstall of ONE Extras package (list_extras_packages), the "
        "optional downloads, mostly AI models, that some functions need. INSTALL IS A DOWNLOAD "
        "FROM THE INTERNET: show a person the dry run, which names the package and its download "
        "size, and get their yes to that package before the real run, each time. The packages it "
        "depends on come with it. Uninstall removes it from the application for every project, "
        "and cancels a download that is under way. Both calls only queue: the list is read again "
        "and `outcome` says queued, installed, not installed, unconfirmed or not started; queued "
        "is never done. The change is to the application and not to the project, which is named "
        "for the pin and the journal, so no snapshot is taken. Refused: a name the list lacks, an "
        "install of a package that is installed or on its way, an uninstall of one that is not "
        "installed or is being installed. Neither call is run live yet. Dry run first; the real run "
        "needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "action": {"type": "string", "enum": ["install", "uninstall"]},
            "name": {"type": "string", "minLength": 1,
                     "description": "The package's exact name, as list_extras_packages gives it."},
            **DRY_RUN},
         "required": ["project", "action", "name"], "additionalProperties": False},
        extras_package, title="Install or remove an Extras package",
        annotations={**DESTRUCTIVE, "openWorldHint": True}))
    registry.add(Tool(
        "quick_export_review",
        "Personal/scratch mode only: render an [auto] timeline via RenderWithQuickExport into a "
        "local folder outside git. Requires personal_mode=true; client renders use queue_render. Dry run first.",
        {"type": "object", "properties": {
            **PROJECT,
            "timeline": {"type": "string", "minLength": 1, "description": "Must end ' [auto]'."},
            "target_dir": {"type": "string", "minLength": 1, "description": "Absolute local folder outside git/iCloud."},
            "custom_name": {"type": "string", "minLength": 1, "description": "Output filename stem."},
            "preset": {"type": "string", "minLength": 1, "default": "H.264 Master",
                       "enum": list(resolve21.LOCAL_REVIEW_PRESETS)},
            "personal_mode": {"type": "boolean", "default": False,
                              "description": "Must be true (personal/scratch projects only)."},
            **DRY_RUN},
         "required": ["project", "timeline", "target_dir", "custom_name"], "additionalProperties": False},
        quick_export_review, title="Quick export a personal review cut", annotations=WRITE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}}, "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "create_project",
        "Personal/scratch mode only: create a fresh Resolve project, apply colour management "
        "(default managed-dwg) and optional preset/fps, reading back each setting. Requires "
        "personal_mode=true and confirm_switch_from. Dry run first.",
        {"type": "object", "properties": {
            "project": {"type": "string", "minLength": 1, "description": "New project name."},
            "confirm_switch_from": {"type": "string", "description": "Exact currently open project name."},
            "color_preset": {"type": "string", "enum": ["managed", "managed-dwg"],
                             "default": "managed-dwg"},
            "settings_preset": {"type": "string"},
            "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?$"},
            "personal_mode": {"type": "boolean", "default": False,
                              "description": "Must be true (personal/scratch projects only)."},
            **DRY_RUN},
         "required": ["project"], "additionalProperties": False},
        create_project, title="Create a personal Resolve project", annotations=WRITE,
        output_schema={"type": "object", "properties": {
            "summary": {"type": "string"}, "dry_run": {"type": "boolean"},
            "plan_sha": {"type": "string"}}, "required": ["summary", "dry_run"]}))
    registry.add(Tool(
        "settings_set",
        "Set several project settings (scope project) or settings of one timeline (scope "
        "timeline) in one SetSettings call, under the names GetSettings lists, and read every "
        "one back. Resolve applies them one by one and keeps what it took when another fails, "
        "so the result lists `taken` and `not_taken`; the read decides, and the call's answer "
        "is `returned`. A setting nobody asked for that changed is in also_changed, and "
        "another timeline (or the project, for scope timeline) that changed is a leak. "
        "Colour settings (colour management, ACES, HDR, LUT, broadcast safe and others that "
        "change how grades render) are refused: set_color_management sets a project's colour "
        "management. Also refused: a name GetSettings does not list, and a timeline setting "
        "while the timeline follows the project's, unless useCustomSettings '1' is given "
        "too. Scope project exports a .drp first; " + WARN + "The real run makes the "
        "timeline current and puts the UI back. Scope timeline ran on 21.2.2 on 2026-12-25, "
        "scope project is not run live yet. Dry run first; the real "
        "run needs its plan_sha.",
        {"type": "object", "properties": {
            **PROJECT,
            "scope": {"type": "string", "enum": ["project", "timeline"]},
            "timeline": {"type": "string", "minLength": 1,
                         "description": "For scope timeline: its name or unique id."},
            "settings": {"type": "object",
                         "additionalProperties": {"type": ["string", "number"]},
                         "description": "{setting: value}, values as text ('1' for on), such as "
                                        "{\"useCustomSettings\": \"1\", "
                                        "\"timelineResolutionWidth\": \"1080\"}."},
            **DRY_RUN},
         "required": ["project", "scope", "settings"], "additionalProperties": False},
        settings_set, title="Set project or timeline settings", annotations=DESTRUCTIVE))
