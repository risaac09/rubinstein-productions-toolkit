"""
rpresolve.mcp.tools_offline: tools that never connect to Resolve.

detect and measure read media headers and frames with ffprobe, ffmpeg and
exiftool; survey reads Resolve's project databases from disk (safe while
Resolve is open); endcheck and selects read a transcript, an approved text
and, for endcheck, the source audio; deliver_check reads a rendered file
with ffprobe and ffmpeg and checks it against a delivery destination;
sync_measure correlates two recordings' audio; trim_review reads a source's
audio and its word JSON and writes a review TSV; shoot_table, qc,
pipeline_proof, overlay_check, perceive and audio_report read media with ffprobe
and ffmpeg (the last two write a packet or report folder); deliver_manifest
previews a delivery manifest and re-checks its checksums, writing nothing;
ograf_template_check hashes the installed OGraf templates against the repo's.

Destinations come from production/resolve-config.json, with the overlay at
$RPRESOLVE_CONFIG laid over it when that is set (deliver_config()).

Every path argument must be absolute (the server's working directory is
not the caller's). Output files name client media and words, so they are
refused inside any git working tree; with no `out` given, a full result
that does not fit in one reply is written under default_out_dir().
"""

import json
import os
import tempfile
import time

from .. import card as rpcard
from .. import cli, cutlist, paths, workflows
from .. import detect as rpdetect
from .. import shoot_table as rpshoot
from ..config import ConfigError, load_config
from .registry import READ, WRITE, Tool

MAX_PATHS = 500


def _abs(path, field):
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        raise ValueError(f"{field} must be an absolute path (got '{path}').")
    return p


def _existing(path, field):
    p = _abs(path, field)
    if not os.path.exists(p):
        raise ValueError(f"{field} {p} does not exist.")
    return p


def _out(args, field="out"):
    """The caller's output path, checked before any slow work, or None."""
    if not args.get(field):
        return None
    p = _abs(args[field], field)
    problem = paths.out_problem(p, any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    return p


def _auto_out(stem, ext):
    """A new, unique file under default_out_dir()."""
    fd, p = tempfile.mkstemp(prefix=f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}-",
                             suffix=ext, dir=paths.default_out_dir())
    os.close(fd)
    return p


def _drop_empty(path):
    """Remove an auto-created output file that nothing was written to."""
    try:
        if path and os.path.getsize(path) == 0:
            os.remove(path)
    except OSError:
        pass


def _page(rows, args):
    offset, limit = args["offset"], args["limit"]
    page = rows[offset:offset + limit]
    nxt = offset + len(page)
    return {"total": len(rows), "offset": offset, "returned": len(page),
            "next_offset": nxt if nxt < len(rows) else None, "rows": page}


PAGING = {
    "offset": {"type": "integer", "minimum": 0, "default": 0,
               "description": "First row to return."},
}


def _limit(default, maximum):
    return {"type": "integer", "minimum": 1, "maximum": maximum, "default": default,
            "description": "Most rows to return in this reply."}


def _out_prop(what):
    return {"type": "string", "description": f"Absolute path to also write {what} to. "
            "Refused inside any git working tree: the output names client media."}


# ---------------------------------------------------------------------------
# detect
# ---------------------------------------------------------------------------

def detect(args, ctx):
    out = _out(args)
    targets = [_abs(p, "paths") for p in args["paths"]]
    ctx.check_cancel()
    r = workflows.detect(targets)
    rows = r["rows"]
    result = {"summary": r["summary"], "counts": r["counts"],
              "status": "review" if r["exit_status"] else "pinned", "missing": r["missing"]}
    result.update(_page(rows, args))
    if out or result["next_offset"] is not None:
        result["file"] = paths.write_private(out or _auto_out("detect", ".json"),
                                             rpdetect.format_json(rows), any_git_tree=True)
    return result


# ---------------------------------------------------------------------------
# survey
# ---------------------------------------------------------------------------

def survey(args, ctx):
    given = _out(args)
    if given and args["json"] and given.lower().endswith(".json"):
        raise ValueError("out is the Markdown report and the JSON goes beside it with a .json "
                         "suffix; give an out path that does not end in .json.")
    out = given or _auto_out("survey", ".md")
    json_out = os.path.splitext(out)[0] + ".json" if args["json"] else None
    try:
        if json_out:
            problem = paths.out_problem(json_out, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        ctx.check_cancel()
        r = workflows.survey(out, json_out, projects=args.get("projects"),
                             tree_labels=args.get("tree_labels"), capture=True,
                             timeout=args["timeout"])
    except BaseException:
        _drop_empty(None if given else out)
        raise
    ok = r["returncode"] == 0
    if not ok:
        _drop_empty(None if given else out)
    r["summary"] = (f"survey written to {out}" + (f" and {json_out}" if json_out else "")
                    if ok else f"survey failed (exit {r['returncode']}); see stderr_tail")
    r["ok"] = ok
    return r


# ---------------------------------------------------------------------------
# measure
# ---------------------------------------------------------------------------

FRAMES_INLINE = 30


def measure(args, ctx):
    try:
        from .. import measure as rpmeasure
    except ImportError as e:
        raise RuntimeError(f"measure needs numpy ({e}); run the server on /usr/bin/python3.")
    path = _existing(args["file"], "file")
    out = _out(args)
    segments = [rpmeasure.parse_segment(s) for s in args.get("segments") or []]
    hero = args.get("hero")
    if hero and hero not in [s[0] for s in segments]:
        raise ValueError(f"hero '{hero}' is not one of the segment labels.")
    report = rpmeasure.measure(path, samples=args["samples"], segments=segments, hero=hero,
                               faces=args["faces"], check_cancel=ctx.check_cancel,
                               progress=ctx.progress)
    file = paths.write_private(out or _auto_out("measure", ".json"),
                               _json(report), any_git_tree=True)
    result = {"summary": rpmeasure.format_summary(report).strip(), "file": file}
    result["report"] = {k: v for k, v in report.items() if k != "frames"}
    if len(report["frames"]) <= FRAMES_INLINE:
        result["report"]["frames"] = report["frames"]
    else:
        result["frames_note"] = (f"{len(report['frames'])} per-frame results are in {file}, "
                                 "not inline.")
    return result


def _json(obj):
    return json.dumps(obj, indent=1, default=str) + "\n"


def _withheld_note(words):
    """{withheld: ...} when the transcript had text withheld (singing, music,
    hallucination), and {unscreened: ...} when singing was not screened from
    the audio. Numbers and kinds only."""
    note = {}
    blocks = getattr(words, "blocks", None)
    if blocks:
        kinds = sorted({b["kind"] for b in blocks})
        note["withheld"] = (f"{len(blocks)} transcript segment(s) are withheld ({', '.join(kinds)}); "
                            "no words from them are used, and nothing that overlaps them is "
                            "proposed. See the kinds sidecar or `vertcut kinds`.")
    if words is not None and not getattr(words, "audio_checked", True):
        note["unscreened"] = ("singing was not screened from the audio for this transcript "
                              "(it was not made by `vertcut transcribe`); label sung spans in "
                              "a sung.tsv if there is any.")
    return note


# ---------------------------------------------------------------------------
# endcheck
# ---------------------------------------------------------------------------

def endcheck(args, ctx):
    manifest = cutlist.load_manifest(_existing(args["manifest"], "manifest"))
    out = _out(args)
    only = args.get("clips")
    if only:
        names = {c["name"] for c in manifest["clips"]}
        unknown = sorted(set(only) - names)
        if unknown:
            raise ValueError(f"not in the manifest: {', '.join(unknown)}; "
                             f"it has {', '.join(sorted(names))}.")
        manifest = {**manifest, "clips": [c for c in manifest["clips"] if c["name"] in only]}
    rows = cutlist.endcheck(manifest, audio=args["audio"], check_cancel=ctx.check_cancel,
                            progress=ctx.progress)
    n = cutlist.endcheck_counts(rows)
    verdict = "fail" if n["fail"] else ("review" if n["review"] else "pass")
    result = {"summary": (f"endcheck: {len(rows)} span(s): {n['pass']} pass, {n['review']} "
                          f"review, {n['fail']} fail" +
                          ("" if args["audio"] else " (audio not checked)")),
              "verdict": verdict, "counts": n}
    result.update(_page(rows, args))
    result["lines"] = [cutlist.endcheck_line(r) for r in result["rows"]]
    if out or result["next_offset"] is not None:
        result["file"] = paths.write_private(out or _auto_out("endcheck", ".json"),
                                             _json(rows), any_git_tree=True)
    return result


# ---------------------------------------------------------------------------
# selects
# ---------------------------------------------------------------------------

def selects(args, ctx):
    if args["min_seconds"] >= args["max_seconds"]:
        raise ValueError("min_seconds must be less than max_seconds.")
    words = cutlist.load_words(_existing(args["words"], "words"))
    approved = cutlist.load_approved(_existing(args["approved"], "approved"))
    out = _out(args)
    ctx.check_cancel()
    rows = cutlist.selects(words, approved, args["min_seconds"], args["max_seconds"])
    result = {"summary": f"selects: {len(rows)} proposal(s) of {args['min_seconds']:g} to "
                         f"{args['max_seconds']:g} s inside the approved text"}
    result.update(_withheld_note(words))
    result.update(_page(rows, args))
    if out or result["next_offset"] is not None:
        result["file"] = paths.write_private(out or _auto_out("selects", ".tsv"),
                                             cutlist.selects_tsv(rows), any_git_tree=True)
    return result


# ---------------------------------------------------------------------------
# reframe_plan
# ---------------------------------------------------------------------------

def _framing_plan(args, ctx):
    """reframe_plan with items: a framing plan for a timeline's items."""
    from .. import reframe
    if bool(args.get("items")) == bool(args.get("manifest")):
        raise ValueError("give a manifest (a cut's spans) or items (a timeline's clips): one "
                         "of them, not both and not neither")
    aspects = args.get("aspects") or [reframe.MASTER]
    if len(aspects) != 1:
        raise ValueError("a framing plan for items is for one shape; give one aspect")
    hand = reframe.load_hand(_existing(args["hand"], "hand"), len(args["items"])) \
        if args.get("hand") else None
    items = []
    for it in args["items"]:
        it = dict(it)
        it["path"] = _abs(it["path"], "items.path")
        if it.get("stills"):
            it["stills"] = [_existing(p, "items.stills") for p in it["stills"]]
        elif not os.path.isfile(it["path"]):
            raise ValueError(f"{it['path']} does not exist; give stills for a file that is "
                             "not on this machine or that ffmpeg cannot read (BRAW)")
        items.append(it)
    out = _out(args) or _auto_out("framing-plan", ".json")
    stem = os.path.splitext(out)[0]
    problem = paths.out_problem(stem + ".tsv", any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    try:
        p = reframe.plan_items(items, aspect=aspects[0], master_size=args.get("master_size"),
                               scaling=args["input_scaling"], samples=args["samples"],
                               per_second=args["per_second"], min_checked=args["min_checked"],
                               subject_region=args.get("subject_region"),
                               min_face_height=args.get("min_face_height"),
                               prefer=args["prefer"], allow_bars=args["allow_bars"],
                               scene=bool(args.get("scene")), check_cancel=ctx.check_cancel,
                               progress=ctx.progress, hand=hand, framing=args.get("framing") or "centre",
                               require_native=bool(args.get("require_native")))
    except BaseException:
        _drop_empty(None if args.get("out") else out)
        raise
    write = lambda q, text: paths.write_private(q, text, any_git_tree=True)  # noqa: E731
    write(out, json.dumps(p, indent=1) + "\n")
    write(stem + ".tsv", reframe.tsv(p["rows"]))
    n = p["counts"]
    person = reframe.needs_person(p["rows"])
    assumed = [i["name"] for i in p["items"] if i["squeeze_from"] == "assumed"]
    result = {"summary": ((f"WARNING: squeeze not read for {len(assumed)} item(s) ("
                           + ", ".join(assumed[:4]) + (" ..." if len(assumed) > 4 else "")
                           + "): planned as 1.0, so give squeeze for an anamorphic source. "
                           if assumed else "")
                          + f"framing plan for {len(p['items'])} item(s) at {aspects[0]} "
                          f"{p['out'][0]}x{p['out'][1]}: {n['none']} need nothing, "
                          f"{n[reframe.PASS] - n['none']} pass with a move, "
                          f"{n[reframe.FALLBACK]} fallback, {n[reframe.MANUAL]} manual, "
                          f"{n[reframe.NO_FACE]} no face"
                          + (f", {n[reframe.SCENE]} scene crop (no face seen: look)"
                             if n[reframe.SCENE] else "")
                          + (f", {n[reframe.HAND]} by hand" if n[reframe.HAND] else "")
                          + (f"; {n['below_native']} with fewer source pixels than the "
                             "deliverable"
                             if n.get("below_native") else "")
                          + ("; scene reads unavailable" if p.get("scene") is False else "")),
              "counts": n, "verdict": "review" if person else "pass", "plan": out,
              "tsv": stem + ".tsv"}
    result.update(_page(p["rows"], args))
    result["lines"] = [reframe.line(r) for r in result["rows"]]
    return result


def reframe_plan(args, ctx):
    from .. import reframe
    if args.get("hand") and not args.get("items"):
        raise ValueError("hand frames the items of a framing plan: give items with it")
    if args.get("items") or not args.get("manifest"):
        return _framing_plan(args, ctx)
    args = dict(args, aspects=args.get("aspects") or ["9x16", "1x1"])
    if reframe.MASTER in args["aspects"] and not args.get("master_size"):
        raise ValueError("the master shape needs master_size: the timeline's width and height")
    manifest_path = _existing(args["manifest"], "manifest")
    m = cutlist.load_manifest(manifest_path, allow_no_speech=True)
    out = _out(args) or _auto_out("reframe-manifest", ".json")
    try:
        if os.path.realpath(manifest_path) == os.path.realpath(out):
            raise ValueError(f"out {out} is the manifest itself; give another path for the copy.")
        stem = os.path.splitext(out)[0] + ".reframe"
        for p in (stem + ".tsv", stem + ".json"):
            problem = paths.out_problem(p, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        report = reframe.plan(m, aspects=args["aspects"], samples=args["samples"],
                              per_second=args["per_second"], speaker_x=args.get("speaker_x"),
                              speaker_y=args.get("speaker_y"),
                              only=args.get("clips"), allow_bars=args["allow_bars"],
                              min_checked=args["min_checked"],
                              subject_region=args.get("subject_region"),
                              min_face_height=args.get("min_face_height"),
                              prefer=args["prefer"], master_size=args.get("master_size"),
                              scaling=args["input_scaling"], squeeze=args.get("squeeze"),
                              scene=bool(args.get("scene")), check_cancel=ctx.check_cancel,
                              progress=ctx.progress, framing=args.get("framing") or "centre",
                              require_native=bool(args.get("require_native")))
    except BaseException:
        _drop_empty(None if args.get("out") else out)
        raise
    write = lambda p, text: paths.write_private(p, text, any_git_tree=True)  # noqa: E731
    write(out, json.dumps(reframe.apply(m, report), indent=1) + "\n")
    tsv_path, json_path = reframe.write_report(stem, report, write)
    person = reframe.needs_person(report["rows"])
    result = {"summary": reframe.summary(report), "counts": report["counts"],
              "verdict": "review" if person else "pass", "rule": report["rule"],
              "manifest": out, "tsv": tsv_path, "report": json_path}
    result.update(_page(report["rows"], args))
    result["lines"] = [reframe.line(r) for r in result["rows"]]
    return result


# ---------------------------------------------------------------------------
# deliver_check
# ---------------------------------------------------------------------------

def deliver_config():
    """resolve-config.json with the overlay at $RPRESOLVE_CONFIG, if set.
    A named overlay that is missing, unreadable or not a JSON object raises
    ValueError (never a quiet fall back to the defaults), as does a
    resolve-config.json that does not parse."""
    path = os.environ.get("RPRESOLVE_CONFIG")
    if path and not os.path.isfile(path):
        raise ValueError(f"RPRESOLVE_CONFIG names {path}, which is not a file.")
    try:
        return load_config(path or None, strict=True)
    except ConfigError as e:
        raise ValueError(f"RPRESOLVE_CONFIG: {e}" if path else str(e))


def destination_keys():
    """For the schemas: the configured destinations, or the defaults when
    the overlay cannot be read (the handler then reports why)."""
    from .. import deliver
    try:
        return deliver.destination_keys(deliver_config())
    except ValueError:
        return deliver.destination_keys(load_config())


def deliver_check(args, ctx):
    from .. import deliver, delivercheck as dc
    path = _existing(args["file"], "file")
    config = deliver_config()
    dest = deliver.destination(config, args["destination"])
    size = None
    if args.get("size"):
        size = cli.size(args["size"])
    if args.get("fps"):
        dc.parse_fps(args["fps"])
    ctx.check_cancel()
    r = dc.check(path, dest, fps=args.get("fps"), size=size, loudness=args["loudness"],
                 folders=deliver.subfolders(config), expect_fade=args.get("expect_fade"),
                 manifest=args.get("manifest") and _existing(args["manifest"], "manifest"))
    if args.get("audio_state"):
        from .. import audiostate
        dc.add_rows(r, audiostate.compare(
            audiostate.load(_existing(args["audio_state"], "audio_state")), dest))
    log = _existing(args["review_log"], "review_log") if args.get("review_log") else None
    dc.add_rows(r, [dc.ear_check_row(path, log)])  # a hand step: owed until the reviewer logs it
    c = dict(r["counts"])
    owed = any(x["check"] == "ear_check" and x["status"] == dc.WARN for x in r["checks"])
    c[dc.WARN] = c.get(dc.WARN, 0) - owed  # the owed hand step is not advice about the file
    bad = [x["check"] for x in r["checks"] if x["status"] == dc.FAIL]
    r["summary"] = (f"deliver_check {os.path.basename(path)} as {dest['key']}: "
                    f"{c[dc.PASS]} pass, {c[dc.FAIL]} fail, {c[dc.SKIP]} skipped" +
                    (f", {c[dc.WARN]} warn" if c.get(dc.WARN) else "") +
                    (f"; FAILED: {', '.join(bad)}" if bad else
                     "; no failures, WARN rows are advice" if c.get(dc.WARN) else
                     "; every asserted rule passes") +
                    ("; ear_check is owed (a hand step)" if owed else ""))
    return r


# ---------------------------------------------------------------------------
# sync_measure and trim_review
# ---------------------------------------------------------------------------

def sync_measure(args, ctx):
    try:
        from .. import sync as rpsync
    except ImportError as e:
        raise RuntimeError(f"sync_measure needs numpy ({e}); run the server on /usr/bin/python3.")
    ref = _existing(args["reference"], "reference")
    other = _existing(args["other"], "other")
    out = _out(args)
    ctx.check_cancel()
    r = rpsync.measure(ref, other, fps=args.get("fps"), window_s=args["window_s"],
                       check_cancel=ctx.check_cancel)
    result = {"summary": rpsync.format_summary(r).strip(), "match": r["match"],
              "offset_s": r["offset_s"], "frames": r["frames"], "drift": r["drift"],
              "reasons": r["reasons"], "report": r}
    if out:
        result["file"] = paths.write_private(out, _json(r), any_git_tree=True)
    return result


def review_opts(args):
    """trimreview keyword options from tool arguments."""
    return {"silence_db": "auto" if args["auto_threshold"] else args["silence_db"],
            "min_silence_s": args["min_silence_s"], "tighten_s": args["tighten_s"],
            "cut_s": args["cut_s"], "soft": args["soft_fillers"]}


def trim_review(args, ctx):
    from .. import trimreview as tr
    if bool(args.get("manifest")) == bool(args.get("source")):
        raise ValueError("give exactly one of manifest (a cut manifest) or source (a media file "
                         "with words).")
    out = _out(args)
    ctx.check_cancel()
    if args.get("manifest"):
        m = cutlist.load_manifest(_existing(args["manifest"], "manifest"))
        words = cutlist.load_words(_existing(args["words"], "words")) if args.get("words") else None
        r = tr.review_manifest(m, words, audio=args["audio"], **review_opts(args))
    else:
        source = _existing(args["source"], "source")
        words = cutlist.load_words(_existing(args["words"], "words")) if args.get("words") \
            else None
        r = tr.review_source(source, words, audio=args["audio"], **review_opts(args))
    rows = r["rows"]
    result = {"summary": tr.summary(rows), "counts": tr.counts(rows),
              "thresholds": sorted({t for t in r["thresholds"] if t is not None})}
    result.update(_withheld_note(words))
    result.update(_page(rows, args))
    result["file"] = paths.write_private(out or _auto_out("trim-review", ".tsv"), tr.tsv(rows),
                                         any_git_tree=True)
    return result


REVIEW_PROPS = {
    "silence_db": {"type": "number", "maximum": 0, "default": -45.0,
                   "description": "Silence is audio below this dBFS (default -45)."},
    "auto_threshold": {"type": "boolean", "default": False,
                       "description": "Set the threshold from the recording instead: its "
                       "quietest tenth plus 10 dB, kept within -70..-30 dBFS."},
    "min_silence_s": {"type": "number", "minimum": 0.1, "maximum": 60, "default": 0.8,
                      "description": "Shortest silence listed, in seconds."},
    "tighten_s": {"type": "number", "minimum": 0.1, "maximum": 60, "default": 1.2,
                  "description": "A silence this long suggests tighten."},
    "cut_s": {"type": "number", "minimum": 0.1, "maximum": 600, "default": 2.5,
              "description": "A silence this long suggests cut-candidate."},
    "soft_fillers": {"type": "boolean", "default": False,
                     "description": "Also list 'like', 'you know' and 'I mean' (low "
                     "confidence, suggestion keep)."},
    "audio": {"type": "boolean", "default": True,
              "description": "Read the source audio for silences (false: words only)."},
}


# ---------------------------------------------------------------------------
# shoot_table, qc, pipeline_proof, deliver_manifest, perceive, audio_report,
# overlay_check
# ---------------------------------------------------------------------------

def _numpy(tool, e):
    return RuntimeError(f"{tool} needs numpy ({e}); run the server on /usr/bin/python3.")


def shoot_table(args, ctx):
    out = _out(args)
    targets = [_abs(p, "paths") for p in args["paths"]]
    offsets = {}
    for item in args.get("camera_offset") or []:
        cam, sep, secs = item.rpartition("=")
        if not sep or not cam:
            raise ValueError(f"camera_offset wants CAM=SECONDS (got '{item}').")
        try:
            offsets[cam] = float(secs)
        except ValueError:
            raise ValueError(f"camera_offset wants CAM=SECONDS (got '{item}').")
    ctx.check_cancel()
    rows, missing = rpshoot.build(targets, long_min=args["long_min"], weak_db=args["weak_db"],
                                  offsets=offsets, audio_seconds=args["audio_seconds"])
    if not rows:
        raise ValueError("no video files found.")
    bad = rpshoot.unknown_offsets(rows, offsets)
    if bad:
        raise ValueError("camera_offset names no camera in the table: " + ", ".join(bad) +
                         " (cameras: " + ", ".join(sorted({r["camera"] for r in rows})) + ").")
    result = {"summary": rpshoot.summarize(rows), "missing": missing}
    result.update(_page(rows, args))
    if out or result["next_offset"] is not None:
        result["file"] = paths.write_private(out or _auto_out("shoot-table", ".csv"),
                                             rpshoot.format_csv(rows), any_git_tree=True)
    return result


def qc(args, ctx):
    from .. import deliver, delivercheck as dc, qc as rpqc
    path = _existing(args["file"], "file")
    th = rpqc.parse_overrides(args.get("set"))
    if (args.get("fps") or args.get("size")) and not args.get("destination"):
        raise ValueError("fps and size assert against a destination: give destination.")
    dest = folders = None
    if args.get("destination"):
        config = deliver_config()
        dest, folders = deliver.destination(config, args["destination"]), deliver.subfolders(config)
    if args.get("fps"):
        dc.parse_fps(args["fps"])
    shots = _existing(args["shots"], "shots") if args.get("shots") else None
    words = _existing(args["words"], "words") if args.get("words") else None
    stems = [_existing(s, "stems") for s in args.get("stems") or []] or None
    ctx.check_cancel()
    r = rpqc.run(path, dest, config_folders=folders, fps=args.get("fps"),
                 size=cli.size(args["size"]) if args.get("size") else None,
                 expected_duration=args.get("duration"), thresholds=th,
                 shots=rpqc.shot_count(shots) if shots else None,
                 shot_cut_times=rpqc.shot_cuts(shots) if shots else None,
                 words=rpqc.load_words(words) if words else None, stems=stems,
                 sha256=args.get("sha256"),
                 sync_ref=_existing(args["sync_ref"], "sync_ref") if args.get("sync_ref") else None,
                 colour=bool(args.get("colour")), stabiliser=bool(args.get("stabiliser")))
    r["summary"] = rpqc.format_report(r).strip().splitlines()[-1]
    return r


def pipeline_proof(args, ctx):
    try:
        from .. import proof as rpproof
    except ImportError as e:
        raise _numpy("pipeline_proof", e)
    test, ref = _existing(args["test"], "test"), _existing(args["reference"], "reference")
    out = _out(args)
    ctx.check_cancel()
    r = rpproof.compare(test, ref, frames=args["frames"], thresholds={
        k: args.get(k) for k in ("psnr", "ssim", "vmaf", "luma_shift", "chroma_shift")})
    result = {"summary": rpproof.format_report(r).strip().splitlines()[-1], "passed": r["passed"],
              "rows": r["rows"]}
    if out:
        result["file"] = paths.write_private(out, _json(r), any_git_tree=True)
    return result


def deliver_manifest(args, ctx):
    """The manifest as text, or a checksums.txt re-check. Writes nothing."""
    from .. import delivercheck as dc, manifest as mf
    folder = _existing(args["folder"], "folder")
    ctx.check_cancel()
    if args["verify"]:
        rows = [{"status": s, "file": rel} for s, rel in mf.verify(folder)]
        bad = [r["file"] for r in rows if r["status"] != "OK"]
        return {"summary": f"checksums.txt: {len(rows)} file(s), " +
                (f"not OK: {', '.join(bad)}" if bad else "all OK"), "ok": not bad, "rows": rows}
    need = ("project", "approval", "prepared_by", "review_copy", "review_sha256")
    missing = [f for f in need if not args.get(f)]
    if missing:
        raise ValueError("a manifest preview needs " + ", ".join(missing) + ".")
    dc.check_tools(ffmpeg=args["loudness"])
    text, sums = mf.build(
        folder, deliver_config(), args["project"], args["approval"], args["prepared_by"],
        args["review_copy"], args["review_sha256"], args.get("delivered") or time.strftime("%Y-%m-%d"),
        machine_steps=args["machine_steps"], credits=args["credits"],
        platform_notes=args["platform_notes"], licences=args.get("licences") or [],
        loudness=args["loudness"])
    return {"summary": f"manifest.md for {len(sums)} file(s), not written; the CLI writes it "
                       "(deliver-manifest)", "manifest": text,
            "checksums": [{"file": rel, "sha256": h} for rel, h in sums]}


def perceive(args, ctx):
    try:
        from .. import perceive as rpperceive
    except ImportError as e:
        raise _numpy("perceive", e)
    path = _existing(args["file"], "file")
    ref = _existing(args["ref"], "ref") if args.get("ref") else None
    out = _abs(args["out"], "out")
    ctx.check_cancel()
    packet = rpperceive.perceive(path, out, at=args.get("at"), ref=ref, faces=args["faces"],
                                 with_targets=args["targets"])
    return {"summary": rpperceive.format_summary(packet, out).strip(), "folder": out,
            "packet": os.path.join(out, "packet.json")}


def audio_report(args, ctx):
    try:
        from .. import audioreport as ar
    except ImportError as e:
        raise _numpy("audio_report", e)
    from .. import deliver
    path = _existing(args["file"], "file")
    out = _abs(args["out"], "out")
    th, target = {}, args.get("target")
    if args.get("destination"):
        loud = deliver.destination(deliver_config(), args["destination"])["loudness"]
        th = {k: loud[k] for k in ("true_peak_max_dbtp", "tolerance_lu")}
        target = loud.get("integrated_lufs") if target is None else target
    start = ar.parse_time(args["start"]) if args.get("start") else None
    end = ar.parse_time(args["end"]) if args.get("end") else None
    ref = _existing(args["reference"], "reference") if args.get("reference") else None
    ctx.check_cancel()
    r = ar.report(path, out, stream=args["stream"], start=start, end=end, reference=ref,
                  ref_stream=args["ref_stream"], target_lufs=target, th=th)
    # The window-by-window curves are in audio-report.json, not in the reply.
    return {"summary": ar.format_summary(r).strip(), "flags": r["flags"], "images": r["images"],
            "file": os.path.join(out, "audio-report.json")}


def overlay_check(args, ctx):
    try:
        from .. import overlay
    except ImportError as e:
        raise _numpy("overlay_check", e)
    path = _existing(args["file"], "file")
    values = overlay.load_values(_existing(args["values"], "values")) if args.get("values") else None
    clear_at = [] if args["no_clear"] else args.get("clear_at", [0.0])
    ctx.check_cancel()
    r = overlay.check(
        path, expect=[overlay.parse_expect(s) for s in args.get("expect") or []],
        fps=args.get("fps"), clear_at=clear_at, hold=args.get("hold"),
        alpha_mode=args["alpha_mode"], values=values,
        samples=[overlay.parse_sample(s) for s in args.get("sample") or []],
        fringe_max=args.get("fringe_max", overlay.FRINGE_MAX),
        de_max=args.get("de_max", overlay.DE_MAX),
        sample_size=args.get("sample_box", overlay.SAMPLE_BOX))
    r["summary"] = overlay.format_report(r).strip().splitlines()[0]
    return r


def ograf_template_check(args, ctx):
    from .. import ografinstall
    r = ografinstall.check(args.get("template"))
    bad = [f"{x['template']}/{x['file']} {x['status']}" for x in r["rows"] if x["status"] != "installed"]
    r["summary"] = "; ".join(bad + [r["notice"]] * bool(r["notice"])) or (
        "all templates installed" if r["ok"] else "no template files found")
    return r


def edit_methods(args, ctx):
    from .. import methods
    if args.get("id") or args.get("path"):
        ref = args.get("path") or args["id"]
        if args.get("path"):
            _abs(ref, "path")
        try:
            m = methods.load(ref)
        except (ValueError, OSError) as e:
            return {"ok": False, "problems": [str(e)], "summary": f"not a sound method: {e}"}
        return {"ok": True, "method": m, "problems": [],
                "summary": f"{m['id']}: {len(m['slots'])} slots, {m['length_s']} s, {m['aspect']}"}
    rows, bad = [], {}
    for name in sorted(os.listdir(methods.METHOD_DIR)):
        if not name.endswith(".json"):
            continue
        try:
            m = methods.load(os.path.join(methods.METHOD_DIR, name))
        except (ValueError, OSError) as e:
            bad[name] = str(e)
            continue
        row = {k: m[k] for k in ("id", "name", "summary", "fits", "aspect", "fps", "length_s",
                                 "bpm", "look")}
        rows.append({**row, "slots": len(m["slots"])})
    return {"ok": not bad, "methods": rows, "problems": bad,
            "summary": f"{len(rows)} sound method(s)" + (f"; {len(bad)} not sound: "
                                                          f"{', '.join(sorted(bad))}" if bad else "")}


# ---------------------------------------------------------------------------
# balance: lutlab balance, the per-shot exposure and white balance, as CDL values
# ---------------------------------------------------------------------------

# What production/lutlab-balance.md gives as the way forward for each status that is not converged.
BALANCE_NEXT = {
    "no_neutral": "no_neutral: shoot a grey card, give neutral_box on a neutral in every frame, or wb_from a shot "
                  "in the same light (a matte only narrows the search to the person; it cannot make a neutral).",
    "no_face": "no_face: give face (x y w h, normalised); Vision needs macOS and swiftc.",
    "no_target": "no_target: give the shot, or a default, an entry in the targets file.",
    "no_matte": "no_matte: give another matte (vision, grabcut, an image, or a folder with one per frame).",
    "unreadable": "unreadable: give a video file or a folder of PNG, TIFF or JPEG frames; the row's error says why.",
    "pinned": "pinned: an axis reached its bound (ev 3 stops, mired 100, tint 40), so its CDL is not a solve.",
    "not_converged": "not_converged: the neutral clipped or a strong cast took it past its chroma limit; "
                     "give neutral_box on an unclipped neutral.",
}


def balance(args, ctx):
    try:
        import argparse
        from lutlab import balance as lb
    except ImportError as e:
        raise _numpy("balance", e)
    out = _outside_git(args["out"], "out")
    argv = [_existing(s, "shots") for s in args["shots"]] + ["--out", out]
    argv += _flags(args, ("camera", "space", "cdl_space", "frames", "wb_from", "target_L", "hero", "skin_width", "name"))
    if args.get("targets"):
        argv += ["--targets", _existing(args["targets"], "targets")]
    if args.get("matte"):
        m = args["matte"]
        argv += ["--matte", m if m in ("vision", "grabcut") else _existing(m, "matte")]
    for flag in ("neutral_box", "face", "target_lab"):
        if args.get(flag):
            argv += ["--" + flag.replace("_", "-"), *map(str, args[flag])]

    def refuse(message):
        raise ValueError(f"balance: {message}")

    parser = argparse.ArgumentParser(prog="balance")
    lb.add_arguments(parser)
    parser.error = refuse
    ns = parser.parse_args(argv)
    ctx.check_cancel()
    lb.run(ns, parser)
    with open(os.path.join(out, "balance.json"), encoding="utf-8") as f:
        shots = json.load(f)["shots"]
    rows = []
    for r in shots:
        row = {k: r[k] for k in ("shot", "status", "ev", "mired", "temp_k", "tint", "cdl_space", "error") if k in r}
        if r.get("after"):
            row["skin_after"] = r["after"]["skin"]
        if r.get("cdl"):
            c = r["cdl"]
            row["cdl"] = dict({k: [round(float(v), 6) for v in c[k]] for k in ("slope", "offset", "power")},
                              saturation=c["sat"])
        rows.append(row)
    solved = [r for r in rows if r["status"] == "converged"]
    failed = [r for r in rows if r["status"] != "converged"]
    summary = f"balance: {len(solved)} of {len(rows)} shot(s) solved."
    if failed:
        summary += (" Not solved: " + ", ".join(f"{r['shot']} ({r['status']})" for r in failed) + ". "
                    + " ".join(BALANCE_NEXT[s] for s in sorted({r["status"] for r in failed}) if s in BALANCE_NEXT))
    if solved:
        summary += (f" The solved shots' CDLs are in {solved[0]['cdl_space']} code values: apply one with cdl_apply "
                    "only on a node that sees that encoding.")
    else:
        summary += " No CDL to apply."
    return {"summary": summary, "rows": rows, "file": os.path.join(out, "balance.json"),
            "verdict": "pass" if not failed else "review"}


# ---------------------------------------------------------------------------
# notes, shotlist and watch: the footage-first commands, called as the CLI is
# ---------------------------------------------------------------------------

def _command(module, argv):
    """Run a command module's run() on argv, parsed as its CLI parses it, and return what it
    printed and its exit status. The module does the work."""
    import argparse
    import contextlib
    import io
    parser = argparse.ArgumentParser(prog=module.NAME)
    module.add_arguments(parser)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            ns = parser.parse_args(argv)
    except SystemExit:
        raise ValueError(f"{module.NAME}: {err.getvalue().strip().splitlines()[-1]}")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = module.run(ns) or 0
    text, errors = out.getvalue().strip(), err.getvalue().strip()
    first = (text or errors or "no output").splitlines()[0]
    return {"summary": f"{module.NAME} {argv[0]}: exit {status}; {first}", "exit": status,
            "ok": status == 0, "output": text, "errors": errors}


def _flags(args, names, paths_=()):
    """--name value for each given argument that is set (underscores become hyphens); a path
    argument must be absolute."""
    argv = []
    for n in names:
        if args.get(n) is not None:
            v = _abs(args[n], n) if n in paths_ else args[n]
            argv += ["--" + n.replace("_", "-"), str(v)]
    return argv


def _need(args, *names):
    for n in names:
        if args.get(n) is None:
            raise ValueError(f"{args['action']} needs {n}.")


def _outside_git(path, field):
    p = _abs(path, field)
    if paths.in_any_git_tree(p):
        raise paths.OutputRefused(f"{p} is inside a git working tree. The output names client "
                                  "media; write it outside any repository.")
    return p


def notes(args, ctx):
    from .. import cmd_notes
    a = args["action"]
    if a == "measure":
        _need(args, "audio", "out")
        argv = ["measure", _existing(args["audio"], "audio"), "--out", _outside_git(args["out"], "out")]
        argv += _flags(args, ("min_bpm", "max_bpm", "lines"), ("lines",))
    elif a == "snap":
        _need(args, "notes", "beats", "first")
        argv = ["snap", _existing(args["notes"], "notes")]
        argv += _flags(args, ("beats", "first", "fps", "window", "floor", "lead"))
    else:
        _need(args, "notes")
        if bool(args.get("cuts")) == bool(args.get("plan")):
            raise ValueError("check needs exactly one of cuts or plan.")
        argv = ["check", _existing(args["notes"], "notes")]
        argv += _flags(args, ("cuts", "plan", "music_in", "fps", "floor"), ("plan",))
    ctx.check_cancel()
    return _command(cmd_notes, argv)


def shotlist(args, ctx):
    from .. import cmd_shotlist
    _need(args, "list")
    argv = [args["action"], _existing(args["list"], "list")]
    if args["action"] == "compile":
        _need(args, "out")
        argv += ["--out", _outside_git(args["out"], "out")]
        argv += _flags(args, ("cuts", "period", "exclude"), ("cuts", "exclude"))
        if args.get("method"):  # an id, or an absolute path to a method file
            argv += ["--method", _abs(args["method"], "method") if os.sep in args["method"]
                     else args["method"]]
    ctx.check_cancel()
    return _command(cmd_shotlist, argv)


def watch(args, ctx):
    from .. import cmd_watch
    a = args["action"]
    if a == "sheets":
        _need(args, "video", "cuts", "out")
        cuts = args["cuts"]
        if "," not in cuts and not cuts.replace(".", "", 1).isdigit():
            cuts = _existing(cuts, "cuts")  # a JSON file; otherwise a comma list of seconds
        argv = ["sheets", _existing(args["video"], "video"), "--cuts", cuts,
                "--out", _outside_git(args["out"], "out")]
        argv += _flags(args, ("fps", "per_sheet"))
    elif a == "ack":
        _need(args, "dir", "notes")
        argv = ["ack", _existing(args["dir"], "dir"), "--notes", _existing(args["notes"], "notes")]
    else:
        _need(args, "dir")
        argv = ["status", _existing(args["dir"], "dir")]
    ctx.check_cancel()
    return _command(cmd_watch, argv)


def _music_root(args):
    if args.get("dir"):
        root = _existing(args["dir"], "dir")
        if not os.path.isdir(root):
            raise ValueError(f"dir {root} is not a folder.")
        return root
    from .. import project
    cfg = project.load_config()
    root = cfg.get("music_root")
    if not root:
        raise ValueError("give dir, or set music_root in the pipeline config ($RP_PIPELINE_CONFIG).")
    if not os.path.isdir(root):
        raise ValueError(f"music_root {root} is not a folder.")
    return root


def _music_query(lib, args):
    from .. import music as rpmusic
    need_s = float(args.get("min_seconds") or 0.0)
    rng = args.get("bpm")
    shot_s = None
    if args.get("manifest"):
        m_need, m_rng, shot_s = rpmusic.cut_need(_existing(args["manifest"], "manifest"), shots=True)
        need_s = max(need_s, m_need)
        if not rng:
            rng = m_rng
    if args.get("method") and not rng:
        from .. import methods
        rng = methods.load(args["method"]).get("bpm")
    feel = args.get("feel") or None
    genre = (args.get("genre") or "").strip().casefold() or None
    limit = int(args.get("limit") or (3 if args["action"] == "candidates" else 10))
    start = float(args.get("start") or 0.0)
    if args["action"] == "candidates" or args.get("manifest"):
        pool = rpmusic.candidates(lib, rng, feel, need_s + start, n=10 ** 6, shot_s=shot_s)
        if args.get("steady") is True:
            pool = [t for t in pool if t.get("steady")]
    else:
        pool = rpmusic.suggest(lib, method=None, bpm=rng, feel=feel, n=10 ** 6,
                               steady=bool(args.get("steady", True)))
        if need_s > 0:
            pool = [t for t in pool if (t.get("duration_s") or 0) >= need_s + start]
    if genre:
        pool = [t for t in pool if genre in str(t.get("genre") or t.get("tag_genre") or "").casefold()]
    return pool[:limit], need_s, rng, shot_s


def music(args, ctx):
    from .. import music as rpmusic
    root = _music_root(args)
    lib_path = os.path.join(root, rpmusic.LIBRARY)
    if not os.path.isfile(lib_path):
        raise ValueError(f"no {rpmusic.LIBRARY} in {root}; run `resolve_workflow.py music index {root}` first.")
    lib = rpmusic.load_library(root)
    a = args["action"]
    if a == "status":
        c = rpmusic.counts(lib)
        return {"root": root, "counts": c, "playlists": lib.get("playlists", []),
                "summary": (f"music library {root}: {c['tracks']} track(s), {c['with_tempo']} with tempo, "
                            f"{c['with_steady_pulse']} steady, {c['with_genre']} genre, {c['with_feel']} feel, "
                            f"{c['errors']} error(s)")}
    ctx.check_cancel()
    got, need_s, rng, shot_s = _music_query(lib, args)
    if a == "suggest":
        rows = [{**t, "abs_path": os.path.join(root, t["path"])} for t in got]
        rng_txt = f" at {rng[0]:g}-{rng[1]:g} BPM" if rng else ""
        return {"root": root, "count": len(rows), "need_s": round(need_s, 2) if need_s else None,
                "bpm_range": rng, "shot_s": round(shot_s, 3) if shot_s else None,
                "tracks": rows,
                "summary": f"{len(rows)} track(s) suggested from {root}{rng_txt}"}
    _need(args, "out")
    out = _abs(args["out"], "out")
    problem = paths.out_problem(os.path.join(out, "key.json"), any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    if not got:
        raise ValueError("no tracks matched the criteria in the music library.")
    start = float(args.get("start") or 0.0)
    seconds = float(args.get("seconds") or 25.0)
    seed = args.get("seed")
    key = rpmusic.excerpts(root, got, out, start=start, seconds=seconds, seed=seed)
    letters = sorted(key["options"])
    return {"root": root, "out": out, "count": len(letters), "letters": letters,
            "matched_to_lufs": key["matched_to_lufs"], "span": key["span"],
            "key_path": os.path.join(out, "key.json"),
            "files": [os.path.join(out, f"{x}.m4a") for x in letters],
            "summary": (f"{len(letters)} blind level-matched excerpt(s) ({', '.join(letters)}) "
                        f"at {key['matched_to_lufs']} LUFS in {out}; key sealed at {os.path.join(out, 'key.json')}")}


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# card_show, card_check, sheets
# ---------------------------------------------------------------------------

def card_show(args, ctx):
    c = rpcard.load(_existing(args["path"], "path"))
    sums, r = c["sums"], c["record"] or {}
    return {"summary": f"{c['name']}: schema {c['version'] or 'none'}, {len(c['clips'])} clip(s), "
                       f"{len([o for o in c['open'] if o.startswith('squeeze ')])} without a squeeze answer, "
                       f"{len(c['problems'])} problem(s)",
            "root": c["root"], "name": c["name"], "version": c["version"], "record": c["record"],
            "problems": c["problems"], "notes": c["notes"], "clips": c["clips"], "answers": c["answers"],
            "legacy_squeeze": c["legacy"], "open": c["open"], "offsite": c["offsite"],
            "sums": {"present": sums["present"], "files": len(sums["files"]), "bad_lines": sums["bad"]},
            "shoot": r.get("shoot"), "project": r.get("project")}


def card_check(args, ctx):
    path = _existing(args["path"], "path")
    try:
        folders = [rpcard.find(path)]
    except rpcard.CardError:
        folders = rpcard.cards(path, args["depth"])
        if not folders:
            raise ValueError(f"no card copies under {path}.")
    rows = []
    for f in folders:
        ctx.check_cancel()
        loaded = rpcard.load(f)
        res = rpcard.check(loaded, full=not args["quick"])
        rows.append({"card": f, "pass": not any(res.values()), "notes": loaded["notes"],
                     "failing": {s: res[s] for s in rpcard.STANDARDS if res[s]}})
    bad = [r for r in rows if not r["pass"]]
    result = {"summary": f"{len(rows)} card(s), {len(bad)} fail"
                         + (" (file sets and counts only; quick skips the hashing)" if args["quick"] else ""),
              "quick": args["quick"], "standards": "S1 record, S2 checksums, S3 squeeze, S4 offsite, S5 name"}
    result.update(_page(rows, args))
    return result


def sheets(args, ctx):
    from .. import cmd_sheets
    try:
        import PIL  # noqa: F401
    except ImportError as e:
        raise RuntimeError(f"sheets needs Pillow ({e}); run the server on /opt/homebrew/bin/python3.")
    folder = _existing(args["folder"], "folder")
    if not os.path.isdir(folder):
        raise ValueError(f"folder {folder} is not a folder.")
    out = _abs(args["out"], "out")
    if os.path.realpath(out).startswith("/Volumes/") or out.startswith("/Volumes/"):
        raise ValueError("out is on a mounted volume; sheets write only to a local folder outside any git tree.")
    problem = paths.out_problem(out, any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    ctx.check_cancel()
    r = cmd_sheets.make(folder, out, args["per_clip"], args["cols"], args["rows"], args.get("proxy_dir"))
    r["summary"] = ("".join(f"WARNING: {w}. " for w in r["warnings"])
                    + f"{r['cells']} cell(s) from {r['clips']} clip(s) on {len(r['sheets'])} sheet(s) in {out}")
    return r


def _obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


def register(registry):
    registry.add(Tool(
        "card_show",
        "Read a copied camera card's record from any path in or beside the copy: the record (schema "
        "1 or 2), its problems, the clips (originals, each with its in-card proxy), the answers a "
        "person gave (a legacy squeeze.json folded in), the SHA256SUMS and offsite.txt state, and "
        "what is still open. Reads only. Never connects to Resolve.",
        _obj({"path": {"type": "string", "description": "Absolute path of a card copy, a file in it, "
                       "or one of its sidecars."}}, ["path"]),
        card_show, title="Show a card's record", annotations=READ))
    registry.add(Tool(
        "card_check",
        "Check a card copy, or every card under a folder, against the five standards: S1 a sound "
        "record, S2 a SHA256SUMS that verifies the folder, S3 a squeeze answer for every clip (a "
        "record, a BRAW file's own tag, a lens with electronic contacts in the header, or the owner's "
        "no_lens_squeeze setting for a header with no lens), S4 an offsite.txt for this card, S5 the folder named "
        "<CAM>-<id6>. One row per card naming each failing standard. quick (the default) compares "
        "the file set and the record's counts and skips the hashing, which reads every byte; pass "
        "quick false to verify by hash. Reads only. Never connects to Resolve.",
        _obj({"path": {"type": "string", "description": "Absolute path of one card, or of a folder "
                       "holding cards."},
              "quick": {"type": "boolean", "default": True,
                        "description": "Skip hashing; false hashes every file."},
              "depth": {"type": "integer", "minimum": 0, "maximum": 12, "default": 6,
                        "description": "How deep under a folder to look for cards."},
              **PAGING, "limit": _limit(50, 200)}, ["path"]),
        card_check, title="Check cards against the standard", annotations=READ))
    registry.add(Tool(
        "sheets",
        "Tile frames of every video under a folder (a card copy or any folder, searched "
        "recursively) onto labelled contact sheets, desqueezed by the card's record, so a person "
        "can answer what the squeeze is; the summary leads with a WARNING for each card with a "
        "clip nothing answers. A BRAW source is read through its proxy. Writes "
        "sheet-NN.jpg and sheets.json into `out`, a folder outside any git tree and outside any "
        "mounted volume. Never connects to Resolve, never writes beside the footage.",
        _obj({"folder": {"type": "string", "description": "Absolute path of the folder of clips."},
              "out": {"type": "string", "description": "Absolute path of the folder to write "
                      "(made if its parent exists); not in a git tree, not under /Volumes."},
              "per_clip": {"type": "integer", "minimum": 1, "maximum": 24, "default": 6,
                           "description": "Frames per clip, spread over it."},
              "cols": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6},
              "rows": {"type": "integer", "minimum": 1, "maximum": 12, "default": 4},
              "proxy_dir": {"type": "string", "description": "Absolute folder of BRAW proxies "
                            "(<name>.mov or .mp4), when the card names none."}}, ["folder", "out"]),
        sheets, title="Contact sheets of a folder", annotations=WRITE))
    registry.add(Tool(
        "detect",
        "Classify media files by camera and picture profile from their headers (ffprobe, "
        "exiftool) and propose each one's Input Color Space and Data Level. Directories are "
        "searched recursively. A row is 'pinned' at high or medium confidence, else 'review'. "
        "Never connects to Resolve.",
        _obj({"paths": {"type": "array", "minItems": 1, "maxItems": MAX_PATHS,
                        "items": {"type": "string"},
                        "description": "Absolute paths of media files or folders."},
              **PAGING, "limit": _limit(100, 500),
              "out": _out_prop("every row as JSON")}, ["paths"]),
        detect, title="Detect camera profiles", annotations=WRITE))
    registry.add(Tool(
        "survey",
        "Survey Resolve's projects from the project databases on disk: timelines, media, "
        "input colour spaces, LUTs and grades per project, as a Markdown report (and JSON). "
        "Never connects to Resolve, so it is safe while Resolve is open. Can take minutes; "
        "returns the report's path.",
        _obj({"projects": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1, "pattern": "^[^-]"},
                           "description": "Only these project names (default: all)."},
              "tree_labels": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1, "pattern": "^[^-]"},
                              "description": "Only projects under these library labels."},
              "out": _out_prop("the Markdown report (the JSON goes beside it)"),
              "json": {"type": "boolean", "default": True,
                       "description": "Also write the survey as JSON."},
              "timeout": {"type": "integer", "minimum": 60, "maximum": 7200, "default": 1800,
                          "description": "Seconds before the survey is stopped."}}),
        survey, title="Survey Resolve projects", annotations=WRITE))
    registry.add(Tool(
        "measure",
        "Measure a rendered or source video file: luma percentiles, clipping, 8-bit legal "
        "range, skin tone in faces found by macOS Vision (Lab, hue off the skin line), and "
        "optionally how well labelled camera segments match a hero camera (Delta E 2000). "
        "Samples evenly spaced frames. The full report is written to a file.",
        _obj({"file": {"type": "string", "description": "Absolute path of the video."},
              "samples": {"type": "integer", "minimum": 1, "maximum": 120, "default": 10,
                          "description": "Frames to sample."},
              "segments": {"type": "array",
                           "items": {"type": "string", "pattern": r"^[^=]+=[\d.]+-[\d.]+$"},
                           "description": "Camera segments as 'label=start-end' in seconds."},
              "hero": {"type": "string", "description": "The segment label to match to."},
              "faces": {"type": "boolean", "default": True,
                        "description": "Find faces and measure skin."},
              "out": _out_prop("the full JSON report")}, ["file"]),
        measure, title="Measure a video", annotations=WRITE))
    registry.add(Tool(
        "endcheck",
        "Check a cut manifest's spans: does each out-point land in a real pause (source audio), "
        "on the intended end words (word-level transcript), and inside the approved text? "
        "Verdict pass, review (a paraphrase to read) or fail, with a suggested clean out-point "
        "when one is near. Changes nothing.",
        _obj({"manifest": {"type": "string", "description": "Absolute path of the manifest JSON."},
              "clips": {"type": "array", "items": {"type": "string"},
                        "description": "Only these clip names."},
              "audio": {"type": "boolean", "default": True,
                        "description": "Check the source audio (needs the source file)."},
              **PAGING, "limit": _limit(50, 200),
              "out": _out_prop("every row as JSON")}, ["manifest"]),
        endcheck, title="Check cut end points", annotations=WRITE))
    registry.add(Tool(
        "selects",
        "Propose clip spans from a word-level transcript that stay inside an approved text "
        "(an essay or script): runs of whole sentences between min_seconds and max_seconds, "
        "best coverage first, non-overlapping. Proposals only; nothing is cut.",
        _obj({"words": {"type": "string",
                        "description": "Absolute path of the Whisper JSON with word timestamps."},
              "approved": {"type": "string",
                           "description": "Absolute path of the approved text (Markdown)."},
              "min_seconds": {"type": "number", "minimum": 1, "default": 20},
              "max_seconds": {"type": "number", "minimum": 2, "maximum": 600, "default": 65},
              **PAGING, "limit": _limit(20, 200),
              "out": _out_prop("every proposal as TSV")}, ["words", "approved"]),
        selects, title="Propose selects", annotations=WRITE))
    registry.add(Tool(
        "reframe_plan",
        "Plan a static crop per span of a cut manifest for its 9:16, 1:1, 4:5 or 16:9 "
        "versions or the master shape, or (with items) a framing plan for the clips of a "
        "timeline that reframe_apply writes, centred on the subject's face, and check it: frames are sampled across each span (ffmpeg), "
        "faces found by macOS Vision and tracked across the samples, the primary face chosen "
        "(present in the most samples, then the larger; or the one nearest speaker_x and "
        "speaker_y; or, with prefer largest, the largest), the crop centred on its median "
        "centre inside the picture area, and every sampled face box (with a 10% margin, "
        "clipped to the picture) mapped through that crop must stay inside the frame. The "
        "scale is the clip's reframe.scale, else derived from the source and the aspect: the "
        "widest scale that fills the frame (a zoom of about 4 for a 5952x2646 source into "
        "9:16). With allow_bars and no clip scale the Ep 002 punch-in (2.25, calibrated on "
        "720p) is tried first, and kept when it holds the face though it leaves bars. A "
        "crop passes only when enough samples had a checked face (min_checked, default half, "
        "never fewer than 3): a face seen in one frame of fifteen is a manual span, not a "
        "pass. Where the footage has an audience, name the subject with subject_region or "
        "min_face_height. Footage with no speech needs a manifest with \"speech\": false and "
        "only source_path and clips (no words, approved text or hash); cut still needs a "
        "speech manifest. A span with no face gets no crop (with items, unless hand names a centre for it; a hand entry also replaces a face crop). Writes a copy of the manifest "
        "with per-span reframes (cut reads them) and a TSV and JSON report beside it. "
        "Heads: the face box stops at the brows, so the head's top is taken 0.6 face heights "
        "above it; the crop moves up, never down, to keep the whole head and 0.65 face "
        "heights of room above it where the picture has that room. A head past the top of "
        "the picture, or a crop that cannot give the room the picture holds, is a fallback "
        "with the reason. The master shape keeps the shot as shot (centre fill) and moves "
        "only for a head; 'move' says what changed (none, zoom, pan, tilt). Pan and Tilt "
        "are in Resolve's units, confirmed on six stills exported from Resolve 2026-10-15. An anamorphic source "
        "is planned desqueezed: squeeze from the manifest, the argument, the card's record, the "
        "file's tag, 1 for a lens with electronic contacts, or the owner's no_lens_squeeze factor "
        "for a header with no lens; a card clip with none is refused. "
        "Never connects to Resolve.",
        _obj({"manifest": {"type": "string",
                           "description": "Absolute path of the cut manifest (it is not changed). "
                           "Give this or items."},
              "items": {"type": "array", "minItems": 1, "items": {
                  "type": "object", "properties": {
                      "name": {"type": "string"},
                      "path": {"type": "string", "description": "The clip's file, absolute, as "
                               "Resolve's media pool names it (reframe_apply matches on it)."},
                      "in": {"type": "number", "minimum": 0, "description": "Source seconds."},
                      "out": {"type": "number", "minimum": 0, "description": "Source seconds."},
                      "squeeze": {"type": "number", "minimum": 0.5, "maximum": 3},
                      "stills": {"type": "array", "items": {"type": "string"},
                                 "description": "Images of the picture to judge in place of "
                                 "the file (BRAW, which ffmpeg cannot read): any size of the "
                                 "source's shape."},
                      "src": {"type": "array", "items": {"type": "integer", "minimum": 1},
                              "minItems": 2, "maxItems": 2,
                              "description": "With stills: the source's size as Resolve reads "
                              "it (6048x4032 for the Pyxis)."}},
                  "required": ["path"], "additionalProperties": False},
                  "description": "A timeline's clips, for a framing plan (one aspect)."},
              "hand": {"type": "string",
                       "description": "With items: absolute path of a JSON file of hand "
                       "framing, {\"<item number from 1>\": {\"x\": 0.4, \"y\": 0.5, \"zoom\": "
                       "1.15}} (y and zoom optional; a bare number is x). x and y are shares 0 "
                       "to 1 of the displayed (desqueezed) source; zoom multiplies the fill "
                       "scale (1 to 4, default 1; give the item's current Zoom so "
                       "reframe_apply keeps it) and the centre clamps for the zoomed width. An item with an entry is cropped "
                       "there at the widest filled scale (times zoom) and named hand, whatever "
                       "the face result (pass, fallback, bars, manual, no_face, scene): the hand "
                       "entry wins, with no head check, and a face crop it replaces is named in "
                       "the item's review list. An item with no entry is unchanged. A share outside 0 to 1, or "
                       "an item that does not exist, is refused before any work."},
              "master_size": {"type": "array", "items": {"type": "integer", "minimum": 1},
                              "minItems": 2, "maxItems": 2,
                              "description": "The master timeline's width and height."},
              "input_scaling": {"type": "string", "enum": ["scaleToFit", "scaleToCrop"],
                                "default": "scaleToFit",
                                "description": "The timeline's input scaling (Scale full frame "
                                "with crop is scaleToCrop)."},
              "squeeze": {"type": "number", "minimum": 0.5, "maximum": 3,
                          "description": "The source's anamorphic squeeze, when the manifest "
                          "and file do not say."},
              "aspects": {"type": "array", "items": {"type": "string", "enum": [
                              "9x16", "1x1", "4x5", "16x9", "master"]},
                          "minItems": 1, "uniqueItems": True,
                          "description": "Versions to plan (default 9x16 and 1x1 for a "
                          "manifest, master for items)."},
              "samples": {"type": "integer", "minimum": 2, "maximum": 120, "default": 8,
                          "description": "Frames sampled per span."},
              "per_second": {"type": "number", "minimum": 0, "maximum": 5, "default": 0.5,
                             "description": "Fewest samples per second of a span."},
              "speaker_x": {"type": "number", "minimum": 0,
                            "description": "The speaker's face x in source pixels: take the "
                            "face nearest it (two faces, as in a two-up call recording)."},
              "speaker_y": {"type": "number", "minimum": 0,
                            "description": "With speaker_x, the face's y in source pixels: "
                            "the nearest face by distance in both."},
              "subject_region": {"type": "array", "items": {"type": "number", "minimum": 0},
                                 "minItems": 4, "maxItems": 4,
                                 "description": "x0, y0, x1, y1 in source pixels: only faces "
                                 "whose centre is inside can be the subject (leave out an "
                                 "audience)."},
              "min_face_height": {"type": "number", "minimum": 0.001, "maximum": 1,
                                  "description": "Ignore faces shorter than this share of "
                                  "the frame height (an audience in the distance)."},
              "min_checked": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.5,
                              "description": "The share of a span's samples that must have a "
                              "checked face before its crop can pass (never fewer than 3)."},
              "prefer": {"type": "string", "enum": ["present", "largest"], "default": "present",
                         "description": "Which face is the subject when nothing names it: "
                         "present in the most samples, or the largest of those present in at "
                         "least half as many."},
              "clips": {"type": "array", "items": {"type": "string"},
                        "description": "Only these clip names."},
              "scene": {"type": "boolean", "default": False,
                        "description": "Also read each sampled frame's scene (saliency, sharpness, "
                        "motion; macOS): a span with no face is cropped on the saliency centre "
                        "and flagged, a tie between faces goes to it, and each span records "
                        "composition numbers and a move type (hold, pan or track). Off: the "
                        "plan is unchanged."},
              "framing": {"type": "string", "enum": ["centre", "rules"], "default": "centre",
                          "description": "centre: the crop starts on the face centre (as "
                          "before). rules: on the eye line at the upper third, and in a wide "
                          "frame a face turned away from camera on the third line behind its "
                          "look. Either way each crop records its subject, rule, shot size, the "
                          "file's pixels under it against the UHD deliverable (margin, and the "
                          "largest zoom over fill that stays native) and distractions at its "
                          "edge."},
              "require_native": {"type": "boolean", "default": False,
                                 "description": "Flag every crop below native resolution for "
                                 "its deliverable (2160x3840 for 9x16, 3840x2160 for 16x9). "
                                 "Off: flagged only when the source is native at fill and the "
                                 "crop's zoom loses it."},
              "allow_bars": {"type": "boolean", "default": False,
                             "description": "Try the Ep 002 punch-in (2.25) first when the clip "
                             "names no scale, and keep it when it holds the face but leaves "
                             "black bars (status 'bars', named in the report)."},
              **PAGING, "limit": _limit(50, 400),
              "out": _out_prop("the manifest copy (the .reframe.tsv and .reframe.json "
                               "reports go beside it), or the framing plan")}, []),
        reframe_plan, title="Plan reframes", annotations=WRITE))
    registry.add(Tool(
        "sync_measure",
        "Where one recording sits against another, from the sound both heard (dual-system "
        "audio: a camera clip and a recorder's file, or two cameras): FFT cross-correlation of "
        "the two mono signals at 8 kHz, on windows across the overlap. Returns the offset in "
        "seconds (where the other file's first frame lands on the reference, positive when it "
        "started later; with drift, the drift line's value at the overlap's midpoint) and in "
        "frames at fps with the half-frame residual of frame placement, clock drift (ms per "
        "minute, ppm, over the overlap, how far the placement leaves either end, and the "
        "retime that would cancel it), and each window's normalized correlation and "
        "peak-to-next-peak ratio. A weak, repeating or inconsistent result is not called a "
        "match, and says why. Never connects to Resolve.",
        _obj({"reference": {"type": "string",
                            "description": "Absolute path of the reference (the camera clip)."},
              "other": {"type": "string",
                        "description": "Absolute path of the other recording."},
              "fps": {"type": "number", "minimum": 1, "maximum": 240,
                      "description": "Frame rate for frames (default: the reference's)."},
              "window_s": {"type": "number", "minimum": 5, "maximum": 300, "default": 30,
                           "description": "Seconds per measuring window."},
              "out": _out_prop("the full JSON report")}, ["reference", "other"]),
        sync_measure, title="Measure dual-system sync", annotations=WRITE))
    registry.add(Tool(
        "trim_review",
        "Silence and filler review of an edit, as proposals: long silences from the source "
        "audio, filler words (um, uh, erm; hmm, mm, ah), words said twice back to back, and "
        "stretches where Whisper looped, from the mlx_whisper word JSON. Each row: start, end, "
        "kind, text, confidence, suggestion (keep, tighten, cut-candidate). Over a cut "
        "manifest, times are on each clip's timeline with the source time beside them; over a "
        "source, in source seconds. Writes the TSV to a file; nothing is cut. Never connects "
        "to Resolve.",
        _obj({"manifest": {"type": "string",
                           "description": "Absolute path of a cut manifest (its words and "
                           "source are used)."},
              "source": {"type": "string",
                         "description": "Absolute path of a media file, instead of a manifest."},
              "words": {"type": "string",
                        "description": "Absolute path of the word JSON (default: the "
                        "manifest's; without it a source gets silences only)."},
              **REVIEW_PROPS, **PAGING, "limit": _limit(100, 500),
              "out": _out_prop("the TSV")}),
        trim_review, title="Review silences and fillers", annotations=WRITE))
    registry.add(Tool(
        "deliver_check",
        "Check a rendered deliverable against a delivery destination from resolve-config.json, "
        "offline with ffprobe and ffmpeg: file name rule, container, video codec, size, fps "
        "as an exact rational, pixel format, colour tags and range (limited), audio codec, "
        "channels and sample rate, captions (a sidecar .srt that parses, or none at all), and "
        "integrated loudness and true peak, and for a destination with tail_fade true (or with "
        "expect_fade) a tail row: the 100 ms ending at the last video frame at least 12 dB below the "
        "window 3 s to 1.5 s before that frame. Every rule is PASS, FAIL, SKIP or WARN with what was "
        "found and expected; a WARN row (the frame-rate floor) is advice and never changes the "
        "outcome. An ear_check row is always added: a hand step, WARN (owed) until a person logs "
        "their ear check in the review log; it never passes by machine. Reads the whole file for loudness; set loudness false to skip "
        "that (the tail row is skipped too). Never connects to Resolve.",
        _obj({"file": {"type": "string", "description": "Absolute path of the rendered file."},
              "destination": {"type": "string", "minLength": 1,
                              "description": "The destination it was rendered for: a key "
                              "in the config's destinations, checked when called, so an "
                              "overlay edit needs no restart (at start: " +
                              ", ".join(destination_keys()) + ")."},
              "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?(/\d+)?$",
                      "description": "The timeline's frame rate to assert (23.976, 25, "
                      "24000/1001)."},
              "size": {"type": "string", "pattern": r"^\d+x\d+$",
                       "description": "WIDTHxHEIGHT to assert for a destination that renders "
                       "at the timeline's size."},
              "loudness": {"type": "boolean", "default": True,
                           "description": "Measure loudness (reads the whole file)."},
              "expect_fade": {"type": "boolean",
                              "description": "Assert the tail row: the 100 ms ending at the last "
                              "video frame at least 12 dB below the window 3 s to 1.5 s "
                              "before that frame. Default: "
                              "the destination's tail_fade (true for social_9x16_music and youtube_16x9_music); "
                              "true turns it on for another destination, false off."},
              "manifest": {"type": "string",
                           "description": "Absolute path of the method manifest the file was "
                           "built from: adds a shape row (the file's display aspect against "
                           "size, else the manifest's aspect) and, when a source is recorded "
                           "anamorphic, a squeeze row that FAILS a file whose aspect is the "
                           "squeezed sensor aspect."},
              "audio_state": {"type": "string",
                              "description": "Absolute path of an audio-state JSON (the "
                              "audio-state command's -o): also compares the audio codec, "
                              "sample rate and bit depth the queued Resolve jobs report with "
                              "the destination. Never connects to Resolve."},
              "review_log": {"type": "string",
                             "description": "Absolute path of the review log (review/events.jsonl): "
                             "the ear_check row passes only on a logged approve or go "
                             "(step sound, question ear_check) whose review_sha256 is this file's own sha256."}},
             ["file", "destination"]),
        deliver_check, title="Check a deliverable", annotations=READ))
    registry.add(Tool(
        "shoot_table",
        "One CSV row per clip of a shoot: camera, start, duration, fps, size, profile, lens and "
        "audio, with long-take, VFR, off-speed, weak-audio and unexpected-camera flags, a "
        "clock_base per row, a per-camera offset, and an audit of capture audio over its first audio_seconds (streams, noise "
        "floor, clipping, dead channel, dual mono, room tone). Never connects to Resolve.",
        _obj({"paths": {"type": "array", "minItems": 1, "maxItems": MAX_PATHS,
                        "items": {"type": "string"},
                        "description": "Absolute paths of media files or folders (searched "
                        "recursively)."},
              "camera_offset": {"type": "array", "items": {"type": "string"},
                         "description": "CAM=SECONDS: a clock offset added to local_start for "
                         "one camera name as detect names it. For a clock set wrong: the "
                         "zone between UTC tags and wall clock needs none."},
              "long_min": {"type": "number", "minimum": 0, "default": rpshoot.LONG_TAKE_MIN,
                           "description": "Flag takes longer than this many minutes."},
              "weak_db": {"type": "number", "default": rpshoot.WEAK_AUDIO_DB,
                          "description": "Flag audio whose mean volume is below this dB."},
              "audio_seconds": {"type": "number", "minimum": 1, "default": rpshoot.AUDIO_SECONDS,
                                "description": "Audit at most this many seconds of audio per "
                                "clip."},
              **PAGING, "limit": _limit(50, 200),
              "out": _out_prop("every row as CSV")}, ["paths"]),
        shoot_table, title="Tabulate a shoot", annotations=WRITE))
    registry.add(Tool(
        "qc",
        "One FAIL-first QC table for a rendered file: ffmpeg blackdetect, freezedetect, scdet, "
        "ebur128, astats and silencedetect rows, plus deliver_check's rows when a destination "
        "is given. Sound rows (lra, phone_proxy, true peak and silence at each cut, "
        "speech_vs_rest and voice_vs_bed with words, stems_sum with stems), sha256, privacy "
        "(metadata tags: location, serial, name, path, email), and for a social "
        "destination social_fps and safe_zone. Opt-in rows: sync (sync_ref; the offset is gate-ready, its drift is advisory), colour and stabiliser (both advisory; thresholds calibrated 2026-11-14 on 39 renders and proxies; a failed read is a WARN row). WARN rows never fail the table. The privacy row warns on a camera id or name only with a destination (a delivery); a camera original or proxy keeps its own, so pass a destination to check a master. Never connects "
        "to Resolve.",
        _obj({"file": {"type": "string", "description": "Absolute path of the rendered file."},
              "destination": {"type": "string", "minLength": 1,
                              "description": "A key in resolve-config.json's destinations "
                              "(checked when called): adds deliver_check's rows and the "
                              "loudness target."},
              "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?(/\d+)?$",
                      "description": "The timeline's frame rate to assert (with destination)."},
              "size": {"type": "string", "pattern": r"^\d+x\d+$",
                       "description": "WIDTHxHEIGHT to assert for a timeline-size destination."},
              "duration": {"type": "number", "minimum": 0,
                           "description": "Expected duration in seconds (the lock)."},
              "shots": {"type": "string", "description": "Absolute path of a shot list CSV: the "
                        "cut count is checked against its rows minus one."},
              "words": {"type": "string", "description": "Absolute path of the word JSON of this "
                        "file: adds speech_vs_rest."},
              "stems": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                        "description": "Absolute paths of stem files: adds stems_sum."},
              "sha256": {"type": "string", "pattern": r"^[0-9a-fA-F]{64}$",
                         "description": "Expected sha256 of the file."},
              "sync_ref": {"type": "string", "description": "Absolute path of the reference "
                           "(the camera or recorder file the sound should line up with): adds "
                           "the sync row: offset (FAIL over one frame at the file's rate, WARN over half) and "
                           "drift over several windows (advisory; needs numpy)."},
              "colour": {"type": "boolean", "default": False,
                         "description": "Adds the colour row (advisory): every frame at 1.5 a "
                         "second, bars masked; FAIL over 0.1 percent of the picture at hard "
                         "clipping, WARN over 1 percent above Y 235; the low side is reported."},
              "stabiliser": {"type": "boolean", "default": False,
                             "description": "Adds the stabiliser row (advisory, never a gate): the "
                             "worst of 12 bursts' frame-to-frame shake, sub-pixel (WARN; judges "
                             "the picture, not the setting)."},
              "set": {"type": "array", "items": {"type": "string"},
                      "description": "KEY=VALUE threshold overrides (keys are in "
                      "rpresolve/qc.py THRESHOLDS)."}}, ["file"]),
        qc, title="QC a render", annotations=READ))
    registry.add(Tool(
        "pipeline_proof",
        "Compare a test render with a reference render, for the G1 proof: per-frame luma and "
        "chroma shift, range, gamma or level shift, PSNR, SSIM and VMAF (where ffmpeg has "
        "libvmaf), PASS or FAIL per row. Compare render against render, or against Resolve's "
        "own decode exported as a file, never against an ffmpeg decode of a log source. Never "
        "connects to Resolve.",
        _obj({"test": {"type": "string", "description": "Absolute path of the render under test."},
              "reference": {"type": "string", "description": "Absolute path of the reference."},
              "frames": {"type": "integer", "minimum": 1, "maximum": 3000, "default": 300,
                         "description": "Frames to compare from the start."},
              "psnr": {"type": "number", "description": "Minimum PSNR in dB (default 45)."},
              "ssim": {"type": "number", "description": "Minimum SSIM (default 0.99)."},
              "vmaf": {"type": "number", "description": "Minimum VMAF (default 95)."},
              "luma_shift": {"type": "number",
                             "description": "Largest mean luma shift in 8-bit codes (default 1.5)."},
              "chroma_shift": {"type": "number", "description": "Largest mean chroma shift in "
                               "8-bit codes (default 1.5)."},
              "out": _out_prop("the full JSON report, per-frame shifts included")},
             ["test", "reference"]),
        pipeline_proof, title="Prove a pipeline", annotations=WRITE))
    registry.add(Tool(
        "deliver_manifest",
        "Preview the manifest.md and checksums.txt of a delivery folder "
        "(<folder>/<destination key>/<files>) from ffprobe and the files' bytes, or with "
        "verify re-check checksums.txt against the files. Writes nothing: the CLI's "
        "deliver-manifest writes the two files. Never connects to Resolve.",
        _obj({"folder": {"type": "string", "description": "Absolute path of the delivery root."},
              "verify": {"type": "boolean", "default": False,
                         "description": "Re-check checksums.txt instead of previewing."},
              "project": {"type": "string", "description": "Project slug, as used in the file "
                          "names."},
              "approval": {"type": "string", "description": "Approval reference id."},
              "prepared_by": {"type": "string", "description": "Name and role."},
              "review_copy": {"type": "string",
                              "description": "File name of the approved review copy."},
              "review_sha256": {"type": "string", "pattern": r"^[0-9a-f]{64}$",
                                "description": "SHA-256 of the review copy, lowercase hex."},
              "delivered": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$",
                            "description": "Delivery date, YYYY-MM-DD (default today)."},
              "machine_steps": {"type": "string", "default": "none stated"},
              "credits": {"type": "string", "default": "none requested"},
              "platform_notes": {"type": "string", "default": "none looked up"},
              "licences": {"type": "array", "items": {"type": "string"},
                           "description": "ASSET|LICENCE|ATTRIBUTION rows."},
              "loudness": {"type": "boolean", "default": True,
                           "description": "Measure each file's loudness (false: n/a)."}},
             ["folder"]),
        deliver_manifest, title="Preview a delivery manifest", annotations=READ))
    registry.add(Tool(
        "perceive",
        "One frame of a video or still as scopes, a Lab palette and numbers, for reading light "
        "and colour: a packet folder with packet.json, with face, skin and lighting-ratio "
        "numbers, and optionally a comparison with a reference. Needs a new or empty folder "
        "outside any git working tree. Never connects to Resolve.",
        _obj({"file": {"type": "string", "description": "Absolute path of a video or still."},
              "out": {"type": "string", "description": "Absolute path of a new folder for the "
                      "packet, outside any git working tree: the packet holds frames of the "
                      "media."},
              "at": {"type": "number", "minimum": 0,
                     "description": "Frame time in seconds (default the middle)."},
              "ref": {"type": "string", "description": "Absolute path of a reference still (or "
                      "clip) to compare against."},
              "faces": {"type": "boolean", "default": True,
                        "description": "Face, skin and lighting-ratio numbers."},
              "targets": {"type": "boolean", "default": False,
                          "description": "Also write targets.json (numbers only)."}},
             ["file", "out"]),
        perceive, title="Perceive a frame", annotations=WRITE))
    quad = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}
    registry.add(Tool(
        "balance",
        "Per-shot exposure and white balance for video (lutlab balance): each shot's neutral is put on neutral and "
        "its cheek on L* 64, skin hue left alone, and the correction comes back as ASC CDL values cdl_apply takes, "
        "with balance.json, balance.md, a .cc and a .cube per shot in a folder outside any git working tree. It reads "
        "whole clips (frames from the middle 80%), not a timeline item's range. A CDL is only right on a node that "
        "sees its code space: the footage's own (before any input transform) by default, or cdl_space di for a node "
        "under DaVinci Wide Gamut Intermediate, where white balance and tint are approximate. A shot with no neutral "
        "is refused unless wb_from names one in the same light. Never connects to Resolve.",
        _obj({"shots": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "string"},
                        "description": "Absolute paths of video files or folders of frames."},
              "out": {"type": "string", "description": "Absolute path of the output folder; an existing balance.json "
                      "there is never overwritten."},
              "camera": {"type": "string", "description": "A camera name lutlab knows (give camera or space)."},
              "space": {"type": "string", "description": "The footage's space: vlog, bmdfilm5, logc3, logc4 or di."},
              "cdl_space": {"type": "string", "description": "Code space of the CDL if not the footage's: di."},
              "frames": {"type": "integer", "minimum": 1, "maximum": 32, "description": "Frames per shot (default 8)."},
              "neutral_box": dict(quad, description="x0 y0 x1 y1, normalised: a grey card in every frame."),
              "face": dict(quad, description="x y w h, normalised: one face box for the shot."),
              "wb_from": {"type": "string", "description": "A shot name, or FILE.json:SHOT of an earlier "
                          "balance.json, whose white balance the others take."},
              "target_L": {"type": "number", "description": "Cheek L* to set exposure to (default 64)."},
              "target_lab": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3,
                             "description": "L a b: target mode, the cheek's whole Lab onto it (not with targets)."},
              "targets": {"type": "string", "description": "Absolute path of a JSON file, {\"default\": [L, a, b], "
                          "\"<shot>\": [L, a, b]}: target mode per shot (not with target_lab)."},
              "matte": {"type": "string", "description": "A person matte the neutral is searched inside: vision "
                        "(macOS), grabcut, or the absolute path of one image or a folder of one per frame. It narrows "
                        "the search; it cannot make a neutral the person lacks."},
              "skin_width": {"type": "number", "minimum": 1, "maximum": 180,
                             "description": "Hue degrees of the skin sector reported with a matte (default 24)."},
              "name": {"type": "string", "minLength": 1, "description": "Title of balance.md (default balance)."},
              "hero": {"type": "string", "description": "Shot name the set table compares against."}},
             ["shots", "out"]),
        balance, title="Balance shots", annotations=WRITE))
    registry.add(Tool(
        "audio_report",
        "Loudness over time, spectrogram, peaks, clipping, clicks, silences and octave balance "
        "of one audio stream, as audio-report.json, loudness.png and spectrogram.png in a "
        "folder outside any git working tree; the reply carries the summary and flags. "
        "Optionally against a destination's loudness target, or a reference file. Never "
        "connects to Resolve.",
        _obj({"file": {"type": "string", "description": "Absolute path of the media file."},
              "out": {"type": "string", "description": "Absolute path of the report folder "
                      "(made if its parent exists), outside any git working tree."},
              "start": {"type": "string", "description": "Seconds, m:ss or h:mm:ss (default 0)."},
              "end": {"type": "string", "description": "Where to stop (default the end)."},
              "stream": {"type": "integer", "minimum": 0, "default": 0,
                         "description": "Audio stream (0 is the first)."},
              "destination": {"type": "string", "minLength": 1,
                              "description": "A key in resolve-config.json's destinations: "
                              "its loudness target and true-peak ceiling."},
              "target": {"type": "number",
                         "description": "Integrated loudness target in LUFS (over destination's)."},
              "reference": {"type": "string",
                            "description": "Absolute path of a reference file, read whole."},
              "ref_stream": {"type": "integer", "minimum": 0, "default": 0,
                             "description": "Audio stream of the reference."}},
             ["file", "out"]),
        audio_report, title="Report on audio", annotations=WRITE))
    registry.add(Tool(
        "overlay_check",
        "Check a graphic master rendered with alpha: tags, frame rate, clear frames, opaque "
        "frames, edge fringe and brand colour at named pixels, each PASS, FAIL or SKIP. Never "
        "connects to Resolve.",
        _obj({"file": {"type": "string", "description": "Absolute path of the graphic master."},
              "expect": {"type": "array", "items": {"type": "string"},
                         "description": "KEY=VALUE tags the file must carry: color_range, "
                         "color_space, color_primaries, color_transfer or pix_fmt."},
              "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?(/\d+)?$",
                      "description": "The frame rate to assert (23.976, 25, 24000/1001)."},
              "clear_at": {"type": "array", "items": {"type": "number", "minimum": 0},
                           "description": "Times with nothing visible (default the first frame)."},
              "no_clear": {"type": "boolean", "default": False,
                           "description": "Skip the clear row, for a graphic that starts visible."},
              "hold": {"type": "number", "minimum": 0,
                       "description": "The time of the opaque, fringe and brand rows (default "
                       "mid-file)."},
              "alpha_mode": {"type": "string", "enum": ["straight", "premultiplied"],
                             "default": "straight",
                             "description": "How the timeline will read the alpha."},
              "values": {"type": "string", "description": "Absolute path of a JSON of name -> "
                         "'#rrggbb', kept outside the repo."},
              "sample": {"type": "array", "items": {"type": "string"},
                         "description": "NAME=X,Y[@SECONDS]: a pixel that must match the value "
                         "NAME."},
              "sample_box": {"type": "integer", "minimum": 1,
                             "description": "Side of the square each sample averages, odd."},
              "fringe_max": {"type": "number", "minimum": 0,
                             "description": "Edge error allowed, 10-bit codes at the median "
                             "edge pixel."},
              "de_max": {"type": "number", "minimum": 0,
                         "description": "CIEDE2000 allowed at a brand sample."}}, ["file"]),
        overlay_check, title="Check a graphic master", annotations=READ))
    registry.add(Tool(
        "ograf_template_check",
        "Compare the OGraf templates installed in Resolve with the copies in the toolkit by "
        "sha256: installed, missing or stale per file, plus a restart notice when a file was "
        "installed after Resolve started. Reads only; never copies. Never connects to Resolve.",
        _obj({"template": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9-]*$",
                           "description": "One template id (say-why-lower-third); default all."}}),
        ograf_template_check, title="Check OGraf templates", annotations=READ))

    registry.add(Tool(
        "edit_methods",
        "List the edit methods (production/edit-methods: reusable social edit recipes, one "
        "timed slot per shot) with their fits tags, aspect, length and slot count, checking "
        "each against the method format; with id or path, return one method in full or say "
        "why it is not sound. Reads only; never connects to Resolve.",
        _obj({"id": {"type": "string", "pattern": r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
                     "description": "One method's id (punch-montage)."},
              "path": {"type": "string",
                       "description": "Absolute path of a method JSON to check."}}),
        edit_methods, title="List edit methods", annotations=READ))

    registry.add(Tool(
        "notes",
        "Cut on the notes a song plays. action measure: the played onsets and beat period of an "
        "audio file, written to out (notes.json). snap: cut frames on the strongest played note "
        "near each planned beat (beats per shot, first = seconds of the first beat). check: how "
        "many cuts land within one frame of a note, against the chance level; a measurement that "
        "never fails. Returns the command's printed result and exit status. Never connects to "
        "Resolve. Writes a new file for measure, so it is not read-only.",
        _obj({"action": {"type": "string", "enum": ["measure", "snap", "check"]},
              "audio": {"type": "string", "description": "measure: absolute path of the audio file."},
              "out": {"type": "string", "description": "measure: absolute path of notes.json, "
                      "outside any git working tree."},
              "notes": {"type": "string", "description": "snap, check: absolute path of notes.json."},
              "min_bpm": {"type": "number", "description": "measure: slowest tempo to look for."},
              "max_bpm": {"type": "number", "description": "measure: fastest tempo to look for."},
              "lines": {"type": "string", "description": "measure: absolute path of a JSON list of "
                        "[start, end] seconds, carried in as timestamps."},
              "beats": {"type": "string", "description": "snap: beats per shot, e.g. 4,2,2; half beats as 0.5."},
              "first": {"type": "number", "description": "snap: seconds of the first planned beat."},
              "window": {"type": "number", "description": "snap: seconds either side of a beat."},
              "lead": {"type": "number", "description": "snap: seconds the music starts before "
                       "the first planned beat."},
              "cuts": {"type": "string", "description": "check: cut times in seconds after "
                       "music_in, comma-separated (or plan)."},
              "plan": {"type": "string", "description": "check: absolute path of a snap output "
                       "(cut_times, music_in) (or cuts)."},
              "music_in": {"type": "number", "description": "check: seconds; default 0, or the plan's."},
              "fps": {"type": "number", "minimum": 0.001, "description": "snap, check: the "
                      "timeline's frame rate (default 24)."},
              "floor": {"type": "number", "description": "snap: z-score a note needs to win over "
                        "the planned beat; check: only notes at or above this strength count."}},
             ["action"]),
        notes, title="Notes in a song", annotations=WRITE))
    registry.add(Tool(
        "shotlist",
        "A shot list written in story order. action check: validate it. compile: write "
        "manifest.json, method.json and, for a 9:16 list, crops.json into out, for the draft farm "
        "and assemble_timeline; shot lengths come from cuts (a snap output) or period (seconds "
        "per shot); exclude refuses a list that uses an excluded take; method copies an edit "
        "method's look and end rule. Returns the command's printed result and exit status. "
        "Never connects to Resolve. Writes new files for compile, so it is not read-only.",
        _obj({"action": {"type": "string", "enum": ["check", "compile"]},
              "list": {"type": "string", "description": "Absolute path of the shot list JSON."},
              "out": {"type": "string", "description": "compile: absolute path of the output "
                      "folder, outside any git working tree."},
              "cuts": {"type": "string", "description": "compile: absolute path of a cut plan "
                       "(cut_frames, music_in), as notes snap writes it."},
              "period": {"type": "number", "minimum": 0.001, "description": "compile: seconds "
                         "every shot lasts when there is no cuts."},
              "exclude": {"type": "string", "description": "compile: absolute path of the "
                          "exclude list."},
              "method": {"type": "string", "description": "compile: an edit method id, or an "
                         "absolute path to a method file."}},
             ["action", "list"]),
        shotlist, title="Shot list", annotations=WRITE))
    registry.add(Tool(
        "watch",
        "Look at a draft or render before it goes to a reviewer. action sheets: the first, "
        "middle and last frame of every shot on contact sheets plus watch.json, in out. ack: "
        "record that the sheets were read, with one non-empty line per shot in a notes file; "
        "refuses if the video changed. ack and status also take a folder of footage sheets "
        "(the sheets tool), one line per clip. status: acked, or why not (exit 1 when not acked). "
        "Returns the command's printed result and exit status. Needs ffmpeg, and Pillow for "
        "sheets. Never connects to Resolve. Writes files, so it is not read-only.",
        _obj({"action": {"type": "string", "enum": ["sheets", "ack", "status"]},
              "video": {"type": "string", "description": "sheets: absolute path of the video."},
              "cuts": {"type": "string", "description": "sheets: absolute path of a JSON with "
                       "cut_frames or cut_times, or a comma list of cut times in seconds."},
              "out": {"type": "string", "description": "sheets: absolute path of the folder for "
                      "the sheets and watch.json, outside any git working tree."},
              "fps": {"type": "string", "pattern": r"^\d+(\.\d+)?(/\d+)?$",
                      "description": "sheets: frame rate of cut_frames (default the video's own)."},
              "per_sheet": {"type": "integer", "minimum": 1, "description": "sheets: shots per "
                            "sheet (default 6)."},
              "dir": {"type": "string", "description": "ack, status: absolute path of the sheets "
                      "folder."},
              "notes": {"type": "string", "description": "ack: absolute path of a text file, one "
                        "non-empty line per shot."}},
             ["action"]),
        watch, title="Watch the shots", annotations=WRITE))
    registry.add(Tool(
        "music",
        "Query an indexed music library (library.json written by `resolve_workflow.py music index`). "
        "action status: track and tag counts. suggest: ranked tracks fitting a manifest, edit method, "
        "BPM range, feel, genre or minimum length, returning absolute file paths. candidates: write "
        "blind level-matched m4a excerpts (A.m4a, B.m4a...) and a sealed key.json into out (outside "
        "any git working tree) for ear review. Uses dir, else music_root from $RP_PIPELINE_CONFIG. "
        "Never connects to Resolve. Writes files for candidates, so it is not read-only.",
        _obj({"action": {"type": "string", "enum": ["status", "suggest", "candidates"]},
              "dir": {"type": "string", "description": "Absolute path of the indexed music folder "
                      "(optional when music_root is set in $RP_PIPELINE_CONFIG)."},
              "manifest": {"type": "string", "description": "suggest, candidates: absolute path of "
                           "a cut manifest (sets minimum duration, method BPM and mean shot pulse)."},
              "method": {"type": "string", "description": "suggest, candidates: an edit method id "
                         "whose BPM range filters tracks."},
              "bpm": {"type": "array", "items": {"type": "number", "minimum": 1},
                      "minItems": 2, "maxItems": 2,
                      "description": "suggest, candidates: [low, high] BPM range."},
              "feel": {"type": "array", "items": {"type": "string"},
                       "description": "suggest, candidates: feel tags (any matches)."},
              "genre": {"type": "string", "description": "suggest, candidates: genre substring match."},
              "min_seconds": {"type": "number", "minimum": 0,
                              "description": "suggest, candidates: minimum track duration in seconds."},
              "steady": {"type": "boolean", "description": "suggest: require a steady pulse (default true)."},
              "limit": {"type": "integer", "minimum": 1, "maximum": 26,
                        "description": "Maximum tracks (default 10 for suggest, 3 for candidates)."},
              "out": {"type": "string", "description": "candidates: absolute output folder outside "
                      "any git working tree."},
              "start": {"type": "number", "minimum": 0,
                        "description": "candidates: start offset in seconds (default 0)."},
              "seconds": {"type": "number", "minimum": 1,
                          "description": "candidates: excerpt length in seconds (default 25)."},
              "seed": {"type": "integer", "description": "candidates: shuffle seed for blind letters."}},
             ["action"]),
        music, title="Music library search and excerpts", annotations=WRITE))

    # These write new files (never over an existing one), so none is read-only.
    for name in ("survey", "measure", "reframe_plan", "trim_review", "perceive", "audio_report", "balance",
                 "sheets"):
        registry.get(name).description += " Always writes new files, so it is not read-only."
    for name, when in (("detect", "out is given or the reply is paged"),
                       ("endcheck", "out is given or the reply is paged"),
                       ("selects", "out is given or the reply is paged"),
                       ("shoot_table", "out is given or the reply is paged"),
                       ("sync_measure", "out is given"), ("pipeline_proof", "out is given")):
        registry.get(name).description += f" Writes a new file when {when}, so it is not read-only."
