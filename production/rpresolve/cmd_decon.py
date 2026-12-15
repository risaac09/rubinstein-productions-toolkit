"""
decon: take a finished video apart and score a rebuild. `decon recipe REF --out
recipe.json` writes the reference's cuts, dissolves, end black and (with --beats) tempo
as an edit method that methods.validate passes (`--effects` adds flashes, freeze frames and speed ramps; `--grade` adds a folder of per-scene .cube grades;
`--moves` each shot's camera move from feature tracking, D3 and D4, with a .moves.json beside it); `--against METHOD` checks the round trip
on a render of a known method. `decon compare REF REBUILD --out compare.json [--sheet
sheet.png]` gives cut-time error, rhythm and colour distance and one score out of 100;
`decon compare REF --key KEY.json` instead scores the reference's own cuts and titles against a key
measured by eye ({steps_s, titles}), kept outside git with the reference.
`--titles` on either reads on-screen text with macOS Vision (rpresolve/decon_titles.py): the
recipe carries it as `titles`, compare scores title timing.
`decon sound REF --out sound.json` maps the sound (loudness curve, speech or music spans, hits at cuts); `recipe --sound` carries it into the recipe.
`decon fetch URL --out-dir DIR` downloads one reference with yt-dlp (study only, outside any git
tree). The rest is offline; the work is rpresolve/decon.py, the cuts come from rpresolve/shots.py.
"""

import json
import os
import sys

from rpresolve import cli

NAME = "decon"
HELP = "Offline: a finished video as an edit-method recipe, and a rebuild scored against it"


def _shots_flags(p):
    p.add_argument("--backend", choices=("scdet", "pyscenedetect"), default="scdet",
                   help="hard-cut detector, as shots (pyscenedetect finds more on real edits)")
    p.add_argument("--no-dissolves", action="store_true", help="skip the dissolve pass (handheld footage)")


def add_arguments(p):
    sub = p.add_subparsers(dest="action", required=True)
    f = sub.add_parser("fetch", help="download one reference with yt-dlp and record it (study only, never committed)")
    f.add_argument("url", help="an http or https video URL")
    f.add_argument("--out-dir", required=True, help="folder for the video, info json and <id>.ref.json, outside any "
                   "git tree. References are for study only: never commit or publish them.")
    f.add_argument("--yt-dlp", help="path to yt-dlp (default: on PATH)")
    r = sub.add_parser("recipe", help="a reference video as an edit method (timing only)")
    r.add_argument("reference")
    r.add_argument("--out", required=True, help="recipe .json, outside any git tree")
    r.add_argument("--id", default="reference-recipe", help="the method id (lowercase words and hyphens)")
    r.add_argument("--name", help="the method name")
    r.add_argument("--fits", default="motion", help="comma-separated fits tags (placeholder: motion)")
    r.add_argument("--beats", help="a beat map (beats_s) on the reference's own clock, for bpm and snap")
    r.add_argument("--grade", action="store_true",
                   help="also estimate a grade per scene as .cube files in OUT's sibling folder (OUT minus .json, plus .grade)")
    r.add_argument("--titles", action="store_true",
                   help="also read on-screen text (in, out, box, animation) into the recipe's titles (macOS Vision)")
    r.add_argument("--title-min-h", type=float, default=0.0,
                   help="with --titles: ignore text shorter than this share of the frame height")
    r.add_argument("--title-drop-ui", action="store_true",
                   help="with --titles: ignore interface text (off-centre chrome, outside viewport, or portrait HUD)")
    r.add_argument("--title-viewport", metavar="X,Y,W,H",
                   help="with --titles: active preview box (normalized 0..1 or pixels); text outside it is marked ui")
    r.add_argument("--title-hud-mask", action="store_true",
                   help="with --titles: mask portrait TikTok/Reels platform HUD zones as ui")
    r.add_argument("--effects", action="store_true",
                   help="also put flashes, freeze frames and speed ramps on the slots (one more decode)")
    r.add_argument("--screen", action="store_true",
                   help="the reference is a screen recording: with --effects its holds and scrolls are not freezes or ramps; "
                   "the recipe gains `steps`, the times part of the screen changes at once with no cut (a menu opens)")
    r.add_argument("--motion", action="store_true",
                   help="the recipe's `steps` also gain motion steps: a punch-in, pan or scale change inside one take "
                   "(rpresolve/decon_motion.py)")
    r.add_argument("--sound", action="store_true",
                   help="also map the sound (loudness curve, speech or music spans, hits at cuts) into the recipe's `sound` field")
    r.add_argument("--kinds", help="with --sound: a <name>.kinds.json from `vertcut transcribe` (default: the one beside the "
                   "video, else `vertcut kinds` on the audio alone)")
    r.add_argument("--moves", action="store_true",
                   help="also measure each shot's camera move (zoom, pan, tilt, shake, speed ramp) into the slots' "
                   "move, role and scale, with the detail in OUT minus .json, plus .moves.json (needs OpenCV)")
    r.add_argument("--against", help="a method id or path this video was built from: check the round trip")
    _shots_flags(r)
    so = sub.add_parser("sound", help="a reference video's sound map: loudness curve, speech or music spans, hits at cuts")
    so.add_argument("reference")
    so.add_argument("--out", required=True, help="sound .json, outside any git tree")
    so.add_argument("--kinds", help="a <name>.kinds.json (default: the one beside the video, else `vertcut kinds` on the audio)")
    _shots_flags(so)
    c = sub.add_parser("compare", help="score a rebuild against its reference, or the reference against a measured key")
    c.add_argument("reference")
    c.add_argument("rebuild", nargs="?")
    c.add_argument("--key", help="a measured key .json ({steps_s, titles}) to score the reference's own cuts and titles "
                   "against, in place of a rebuild")
    c.add_argument("--out", required=True, help="compare .json, outside any git tree")
    c.add_argument("--sheet", help="side-by-side PNG of the matched shots, outside any git tree")
    c.add_argument("--titles", action="store_true", help="also score title timing (macOS Vision)")
    c.add_argument("--title-drop-ui", action="store_true",
                   help="with --titles: ignore interface text in both videos")
    c.add_argument("--title-viewport", metavar="X,Y,W,H",
                   help="with --titles: active preview box (normalized 0..1 or pixels) for the reference")
    c.add_argument("--title-hud-mask", action="store_true",
                   help="with --titles: mask portrait TikTok/Reels platform HUD zones as ui")
    c.add_argument("--motion", action="store_true",
                   help="with --key: also count motion steps (a punch-in, pan or scale change inside one take, "
                   "rpresolve/decon_motion.py) as found")
    c.add_argument("--roi", action="append", metavar="X,Y,W,H",
                   help="with a rebuild: a region of the reference (pixels, repeatable); prints and writes when change "
                   "turns on and off in it, beside the rebuild's")
    c.add_argument("--rebuild-roi", metavar="X,Y,W,H", help="with --roi: the rebuild's region (default: the whole frame)")
    c.add_argument("--screen", action="store_true",
                   help="with --key: the reference is a screen recording, so its steps with no cut count as found too")
    _shots_flags(c)
    tr = sub.add_parser("triage", help="classify one reference (or a URL list) into Type A/B/C/D before recipe building")
    tr.add_argument("reference", nargs="?", help="path to a local reference video, or an http/https URL (with --fetch-dir)")
    tr.add_argument("--urls", help="text file with one public reference URL per line (batch mode; writes shelf-index.json)")
    tr.add_argument("--fetch-dir", help="folder outside any git tree for downloaded study references")
    tr.add_argument("--out", help="single-clip triage .json, outside any git tree")
    tr.add_argument("--out-dir", help="batch mode output folder outside any git tree")
    tr.add_argument("--yt-dlp", help="path to yt-dlp (default: on PATH)")
    tr.add_argument("--no-titles", action="store_true", help="skip macOS Vision title/UI scan")
    tr.add_argument("--no-sound", action="store_true", help="skip audio hit/swell analysis")
    tr.add_argument("--kinds", help="optional <name>.kinds.json sidecar for single-clip triage")
    tr.add_argument("--viewport", metavar="X,Y,W,H", help="explicit preview viewport (normalized 0..1 or pixels)")
    tr.add_argument("--vlm", choices=("none", "gemini"), default="none",
                    help="optional multimodal enrichment on public references only (default: none / offline)")
    tr.add_argument("--vlm-model", default="gemini-4-hydrogen", help="model name for --vlm gemini")
    _shots_flags(tr)
    bp = sub.add_parser("blueprint", help="compile triage JSON (or a triage folder) into blueprint_v2 JSON")
    bp.add_argument("triage_json", nargs="?", help="path to one .triage.json file")
    bp.add_argument("--out", help="single blueprint .json output, outside any git tree")
    bp.add_argument("--id", dest="bp_id", help="override blueprint id (lowercase words and hyphens)")
    bp.add_argument("--force", action="store_true", help="allow compiling a Type D tutorial/grade triage JSON")
    bp.add_argument("--triage-dir", help="folder of *.triage.json files (batch mode; writes blueprint-index.json)")
    bp.add_argument("--out-dir", help="batch mode output folder, outside any git tree")
    mt = sub.add_parser("match", help="rank blueprint_v2 candidates against a shoot profile or story report")
    mt.add_argument("--shoot", required=True, help="path to a profile_shoot or story.find JSON file")
    mt.add_argument("--blueprints", required=True, help="path to one blueprint .json or a folder of *.blueprint.json")
    mt.add_argument("--top", type=int, default=3, help="number of top-ranked blueprints to show (default: 3)")
    mt.add_argument("--archetype", help="filter blueprints by archetype before scoring (e.g. A, B, or A,B)")
    mt.add_argument("--music", help="optional music library.json or candidate track list JSON")
    mt.add_argument("--taste", help="optional taste calibration JSON (decon taste) or hand.py cut profile JSON")
    mt.add_argument("--out", help="optional match report .json output, outside any git tree")
    sc = sub.add_parser("score", help="Editorial Readiness Scorecard for a rendered draft video or v2 manifest")
    sc.add_argument("target", help="path to a rendered draft video (.mp4/.mov) or a v2 cut manifest (.json)")
    sc.add_argument("--manifest", help="optional v2 manifest to compare with measured render timing")
    sc.add_argument("--blueprint", help="optional blueprint_v2 JSON to check pacing and hook fit")
    sc.add_argument("--notes", help="optional notes.json or beats.json on the draft's own music clock")
    sc.add_argument("--profile", help="optional footage_index.hand cut profile JSON for taste alignment")
    sc.add_argument("--dest", help="optional delivery destination key for qc checks")
    sc.add_argument("--out", help="optional scorecard .json output, outside any git tree")
    ts = sub.add_parser("taste", help="record review outcomes and build a bounded taste calibration JSON")
    ts.add_argument("--events", help="JSONL event log path outside any git tree (e.g. review/events.jsonl)")
    ts.add_argument("--record", action="store_true", help="append one review event (--blueprint and --verdict required)")
    ts.add_argument("--blueprint", help="with --record: blueprint id")
    ts.add_argument("--verdict", choices=("picked", "tweaked", "rejected"), help="with --record: review outcome")
    ts.add_argument("--kind", choices=("hand-cut", "draft-accepted"), default="draft-accepted",
                    help="with --record: keep hand-cut pieces separated from draft-accepted machine drafts")
    ts.add_argument("--shoot", help="with --record: optional shoot id or folder label")
    ts.add_argument("--scorecard", help="with --record: optional decon score JSON to attach score and grade")
    ts.add_argument("--notes", help="with --record: optional short review note")
    ts.add_argument("--platform", help="with --record: published platform (e.g. reels, tiktok, shorts)")
    ts.add_argument("--hold-3s", type=float, dest="hold_3s", help="with --record: published 3-second hold rate (percent)")
    ts.add_argument("--avg-watch", type=float, dest="avg_watch", help="with --record: average watch percentage (percent)")
    ts.add_argument("--shares-per-1k", type=float, dest="shares_per_1k", help="with --record: shares per 1,000 views")
    ts.add_argument("--hand-profile", help="optional hand.py cut profile JSON learned from hand-cut pieces")
    ts.add_argument("--draft-profile", help="optional hand.py cut profile JSON learned from machine drafts")
    ts.add_argument("--out", help="optional taste calibration .json output, outside any git tree")


def _fetch(args):
    from rpresolve import decon_fetch, delivercheck as dc, paths
    try:
        rec = decon_fetch.fetch(args.url, args.out_dir, args.yt_dlp)
    except (dc.ToolMissing, dc.CheckError, paths.OutputRefused, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"fetched {rec['id']}: {rec['duration']} s, {rec['width']}x{rec['height']}, {rec['file']}")
    print(f"Wrote {os.path.join(args.out_dir, rec['id'] + '.ref.json')}", file=sys.stderr)
    return 0


def _steps(args, ref):
    """Screen steps (--screen) and motion steps (--motion) with no cut, sorted; None when neither flag is set."""
    from rpresolve import decon
    out = None
    if getattr(args, "screen", False):
        from rpresolve import decon_steps
        out = decon_steps.find(args.reference, decon._bounds(ref))
    if getattr(args, "motion", False):
        from rpresolve import decon_motion
        out = (out or []) + decon_motion.find(args.reference, decon._bounds(ref))
    return None if out is None else sorted(out)


def _triage(args):
    from rpresolve import decon_fetch, decon_triage, delivercheck as dc, paths
    try:
        dissolves = not getattr(args, "no_dissolves", False)
        read_titles = not getattr(args, "no_titles", False)
        read_sound = not getattr(args, "no_sound", False)
        backend = getattr(args, "backend", "scdet")
        vlm = getattr(args, "vlm", "none")
        vlm_model = getattr(args, "vlm_model", decon_triage.VLM_DEFAULT_MODEL)
        if getattr(args, "urls", None):
            if not getattr(args, "fetch_dir", None) or not getattr(args, "out_dir", None):
                raise ValueError("triage --urls requires --fetch-dir and --out-dir")
            with open(args.urls, encoding="utf-8") as f:
                urls = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
            shelf = decon_triage.triage_batch(
                urls, args.fetch_dir, args.out_dir, yt_dlp=getattr(args, "yt_dlp", None),
                backend=backend, dissolves=dissolves, read_titles=read_titles, read_sound=read_sound,
                vlm=vlm, vlm_model=vlm_model,
            )
            c = shelf["counts"]
            print(f"triaged {shelf['total']} reference(s): A={c['A']} montage, B={c['B']} narrative, "
                  f"C={c['C']} vfx_trick, D={c['D']} tutorial_grade; {len(shelf['errors'])} error(s)")
            for item in shelf["items"]:
                print(f"  [{item['archetype']}] {item['id']} ({item['uploader'] or '?'}) "
                      f"{item['shots']} shots/{item['duration_s']}s ui={item['ui_count']} "
                      f"kept={item['kept_titles']} swells={item['swells']} -> {item['route']}")
            print(f"Wrote {os.path.join(args.out_dir, 'shelf-index.json')}", file=sys.stderr)
            return 0
        if not getattr(args, "reference", None) or not getattr(args, "out", None):
            raise ValueError("triage needs REFERENCE and --out (or --urls with --fetch-dir and --out-dir)")
        problem = paths.out_problem(args.out, any_git_tree=True)
        if problem:
            raise paths.OutputRefused(problem)
        ref = args.reference
        if ref.startswith(("http://", "https://")):
            if not getattr(args, "fetch_dir", None):
                raise ValueError("triage with a URL requires --fetch-dir outside any git tree")
            media = decon_triage.find_fetched_media(args.fetch_dir, ref)
            if media is None:
                rec = decon_fetch.fetch(ref, args.fetch_dir, yt_dlp=getattr(args, "yt_dlp", None))
                media = os.path.join(args.fetch_dir, rec["file"])
            ref = media
        doc = decon_triage.triage(
            ref, backend=backend, dissolves=dissolves, read_titles=read_titles, read_sound=read_sound,
            kinds=getattr(args, "kinds", None), viewport=getattr(args, "viewport", None),
            vlm=vlm, vlm_model=vlm_model,
        )
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
        print(decon_triage.summary(doc))
        print(f"Wrote {args.out}", file=sys.stderr)
        return 0
    except (dc.ToolMissing, dc.CheckError, paths.OutputRefused, OSError, ValueError, ImportError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def _blueprint(args):
    from rpresolve import decon_blueprint, paths
    try:
        triage_dir = getattr(args, "triage_dir", None)
        out_dir = getattr(args, "out_dir", None)
        if triage_dir or out_dir:
            if not triage_dir or not out_dir:
                raise ValueError("blueprint batch mode requires both --triage-dir and --out-dir")
            index = decon_blueprint.build_shelf_blueprints(triage_dir, out_dir)
            c = index["counts"]
            print(
                f"compiled {c['blueprints']} blueprint(s) (A={c['A']}, B={c['B']}), "
                f"{c['primitives_C']} Type C primitive(s), skipped {c['skipped_D']} Type D, "
                f"{c['errors']} error(s)"
            )
            print(f"Wrote {os.path.join(out_dir, 'blueprint-index.json')}", file=sys.stderr)
            return 0
        triage_json = getattr(args, "triage_json", None)
        out_path = getattr(args, "out", None)
        if not triage_json or not out_path:
            raise ValueError("blueprint needs TRIAGE_JSON and --out (or --triage-dir and --out-dir)")
        problem = paths.out_problem(out_path, any_git_tree=True)
        if problem:
            raise paths.OutputRefused(problem)
        with open(triage_json, encoding="utf-8") as f:
            doc = json.load(f)
        bp = decon_blueprint.from_triage(doc, ident=getattr(args, "bp_id", None), force=bool(getattr(args, "force", False)))
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(bp, f, indent=1)
        print(decon_blueprint.summary(bp))
        print(f"Wrote {out_path}", file=sys.stderr)
        return 0
    except (paths.OutputRefused, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def _match(args):
    from rpresolve import decon_match, paths
    try:
        out_path = getattr(args, "out", None)
        if out_path:
            problem = paths.out_problem(out_path, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        with open(args.shoot, encoding="utf-8") as f:
            shoot_profile = json.load(f)
        music_candidates = None
        music_path = getattr(args, "music", None)
        if music_path:
            with open(music_path, encoding="utf-8") as f:
                music_candidates = json.load(f)
        taste = None
        taste_path = getattr(args, "taste", None)
        if taste_path:
            with open(taste_path, encoding="utf-8") as f:
                taste = json.load(f)
        bps = decon_match.load_blueprints(args.blueprints)
        arch_arg = getattr(args, "archetype", None)
        archetypes = [x.strip().upper() for x in arch_arg.split(",") if x.strip()] if arch_arg else None
        if archetypes:
            bps = [bp for bp in bps if str(bp.get("archetype", "")).upper() in set(archetypes)]
        top_k = getattr(args, "top", 3)
        ranked = decon_match.rank_blueprints(
            shoot_profile, bps, top_k=top_k, music_candidates=music_candidates, taste=taste,
        )
        report = {
            "shoot": os.path.basename(args.shoot),
            "archetypes": archetypes,
            "taste_applied": taste is not None,
            "blueprints_scored": len(bps),
            "top_k": top_k,
            "matches": ranked,
        }
        if out_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=1)
            print(f"Wrote {out_path}", file=sys.stderr)
        print(decon_match.summary(ranked))
        return 0
    except (paths.OutputRefused, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def _score(args):
    from rpresolve import decon_scorecard, deliver, delivercheck as dc, paths
    try:
        out_path = getattr(args, "out", None)
        if out_path:
            problem = paths.out_problem(out_path, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        note_times = None
        notes_path = getattr(args, "notes", None)
        if notes_path:
            with open(notes_path, encoding="utf-8") as f:
                note_times = json.load(f)
        dest_obj = None
        dest_key = getattr(args, "dest", None)
        if dest_key:
            dest_obj = deliver.destination(dest_key)
        target = args.target
        if target.lower().endswith(".json"):
            card = decon_scorecard.score_manifest(
                target,
                blueprint=getattr(args, "blueprint", None),
                note_times=note_times,
                hand_profile=getattr(args, "profile", None),
            )
        else:
            card = decon_scorecard.score_video(
                target,
                manifest=getattr(args, "manifest", None),
                blueprint=getattr(args, "blueprint", None),
                note_times=note_times,
                hand_profile=getattr(args, "profile", None),
                dest=dest_obj,
            )
        if out_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(card, f, indent=1)
            print(f"Wrote {out_path}", file=sys.stderr)
        print(decon_scorecard.summary(card))
        return 0
    except (dc.ToolMissing, dc.CheckError, paths.OutputRefused, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def _taste(args):
    from rpresolve import decon_taste, paths
    try:
        out_path = getattr(args, "out", None)
        if out_path:
            problem = paths.out_problem(out_path, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        events_path = getattr(args, "events", None)
        if getattr(args, "record", False):
            if not events_path:
                raise ValueError("taste --record requires --events PATH outside any git tree")
            if not getattr(args, "blueprint", None) or not getattr(args, "verdict", None):
                raise ValueError("taste --record requires --blueprint ID and --verdict")
            sc_doc = None
            if getattr(args, "scorecard", None):
                with open(args.scorecard, encoding="utf-8") as f:
                    sc_doc = json.load(f)
            tel = {
                k: v for k, v in (
                    ("platform", getattr(args, "platform", None)),
                    ("hold_3s_pct", getattr(args, "hold_3s", None)),
                    ("avg_watch_pct", getattr(args, "avg_watch", None)),
                    ("shares_per_1k", getattr(args, "shares_per_1k", None)),
                ) if v is not None
            } or None
            rec = decon_taste.record_event(
                events_path, args.blueprint, args.verdict,
                source_kind=getattr(args, "kind", "draft-accepted"),
                shoot_id=getattr(args, "shoot", None),
                scorecard=sc_doc,
                notes=getattr(args, "notes", None),
                telemetry=tel,
            )
            print(f"recorded {rec['verdict']} ({rec['source_kind']}) for {rec['blueprint_id']}")
        cal = decon_taste.build_calibration(
            events=events_path,
            hand_profile=getattr(args, "hand_profile", None),
            draft_profile=getattr(args, "draft_profile", None),
        )
        if out_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(cal, f, indent=1)
            print(f"Wrote {out_path}", file=sys.stderr)
        print(decon_taste.summary(cal))
        return 0
    except (paths.OutputRefused, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def _titles(report, video, min_h=0.0, drop_ui=False, viewport=None, hud_mask=False):
    from rpresolve import decon, decon_titles
    fps = report.get("fps")
    dims = decon._dims(video)
    vp = decon_titles.parse_viewport(viewport, dims) if isinstance(viewport, str) else viewport
    return decon_titles.detect(video, fps, round(report["duration_s"] * fps) if fps else 0, dims, min_h, drop_ui,
                               viewport=vp, platform_hud=hud_mask)


def run(args):
    if args.action == "fetch":
        return _fetch(args)
    if args.action == "triage":
        return _triage(args)
    if args.action == "blueprint":
        return _blueprint(args)
    if args.action == "match":
        return _match(args)
    if args.action == "score":
        return _score(args)
    if args.action == "taste":
        return _taste(args)
    from rpresolve import delivercheck as dc, paths
    try:
        from rpresolve import audioreport, cutlist, decon, decon_sound, methods, shots
    except ModuleNotFoundError as e:
        print(f"ERROR: decon needs {e.name}, which this Python does not have", file=sys.stderr)
        return 1
    try:
        for out in (args.out, getattr(args, "sheet", None)):
            problem = out and paths.out_problem(out, any_git_tree=True)
            if problem:
                raise paths.OutputRefused(problem)
        decon.check_outputs([args.reference, getattr(args, "rebuild", None), args.beats if args.action == "recipe" else None,
                             getattr(args, "kinds", None), getattr(args, "key", None)],
                            [args.out, getattr(args, "sheet", None)])
        dissolves = not args.no_dissolves
        ref = shots.build(args.reference, dissolves=dissolves, backend=args.backend, adaptive=True)
        if args.action == "recipe":
            fits = [f.strip() for f in args.fits.split(",") if f.strip()]
            titles = (_titles(ref, args.reference, args.title_min_h, args.title_drop_ui,
                              getattr(args, "title_viewport", None), getattr(args, "title_hud_mask", False))
                      if args.titles else None)
            found = None
            if args.effects:
                from rpresolve import decon_effects
                found = decon_effects.detect(ref, args.reference, getattr(args, "screen", False))
            sm, sound_note = None, ""
            if getattr(args, "sound", False):
                try:
                    sm = decon_sound.build(args.reference, ref, args.kinds)
                except decon_sound.SoundError as e:   # a silent screen recording is still a reference
                    sound_note = f"\nsound: skipped ({e})"
            steps = _steps(args, ref)
            doc = decon.recipe(ref, args.reference, args.id, args.name, fits, args.beats, titles, found, sm, steps)
            msg = f"recipe: {len(doc['slots'])} slots, {doc['length_s']} s, end {doc['rules']['end']}"
            if titles is not None:
                msg += f", {len(titles)} titles"
            if steps is not None:
                msg += f", {len(steps)} screen steps"
            if found is not None:
                n = {k: sum(p["kind"] == k for p in found["placed"]) for k in ("flash", "freeze", "ramp")}
                msg += (f"\neffects: {n['flash']} flash, {n['freeze']} freeze, {n['ramp']} ramp placed"
                        f"; {len(found['left_off'])} flash left off (not at a slot's start)")
                hint = found["screen"]
                if getattr(args, "screen", False):
                    msg += "\neffects: screen recording (--screen): freezes and ramps not read"
                elif hint["looks_like_screen"]:
                    msg += (f"\neffects: this looks like a screen recording ({hint['holds_per_min']} holds a minute, "
                            f"{hint['still']:.0%} of the picture still): if it is, run again with --screen")
            ok = True
            msg += sound_note
            if sm:
                msg += "\n" + decon_sound.summary(sm)
            if args.grade:
                from rpresolve import decon_grade
                gdir = os.path.splitext(args.out)[0] + ".grade"
                problem = paths.out_problem(gdir, any_git_tree=True)
                if problem:
                    raise paths.OutputRefused(problem)
                g = decon_grade.grade(ref, args.reference, gdir)
                msg += f"\ngrade: {len(g['scenes'])} scenes, {sum(1 for s in g['scenes'] if s['cube'])} cubes in {gdir}"
            if getattr(args, "moves", False):
                from rpresolve import decon_moves
                side = os.path.splitext(args.out)[0] + ".moves.json"
                problem = paths.out_problem(side, any_git_tree=True)
                if problem:
                    raise paths.OutputRefused(problem)
                decon.check_outputs([args.reference, args.beats, getattr(args, "kinds", None), args.out], [side])
                mv = decon_moves.measure(ref, args.reference, len(doc["slots"]))
                doc = decon_moves.apply(doc, mv)
                with open(side, "w", encoding="utf-8") as f:
                    json.dump(mv, f, indent=1)
                msg += f"\n{decon_moves.summary(mv)} ({side})"
            if args.against:
                trip = decon.match_method(doc, methods.load(args.against))
                ok = trip["ok"]
                msg += (f"\nround trip against {args.against}: slots {trip['slots'][0]} vs {trip['slots'][1]}, "
                        f"worst {trip['max_error_frames']} frames: {'pass' if trip['ok'] else 'FAIL'}")
        elif args.action == "sound":
            doc = decon_sound.build(args.reference, ref, args.kinds)
            msg, ok = decon_sound.summary(doc), True
        elif getattr(args, "key", None):
            if args.rebuild or args.sheet:
                raise ValueError("compare --key takes no rebuild and no --sheet")
            with open(args.key) as f:
                key = json.load(f)
            titles = (_titles(ref, args.reference, drop_ui=args.title_drop_ui,
                              viewport=getattr(args, "title_viewport", None),
                              hud_mask=getattr(args, "title_hud_mask", False))
                      if args.titles else None)
            if args.roi or args.rebuild_roi:
                raise ValueError("compare --roi and --rebuild-roi work with a rebuild, not --key")
            steps = _steps(args, ref) or ()
            doc = decon.compare_key(ref, args.reference, key, titles, steps)
            msg, ok = decon.summary_key(doc), True
        else:
            if not args.rebuild:
                raise ValueError("compare needs a rebuild video or --key")
            if args.screen or args.motion:
                raise ValueError("compare --screen and --motion work with --key only")
            if args.rebuild_roi and not args.roi:
                raise ValueError("compare --rebuild-roi needs --roi")
            rb = shots.build(args.rebuild, dissolves=dissolves, backend=args.backend, adaptive=True)
            titles = (_titles(ref, args.reference, drop_ui=args.title_drop_ui,
                              viewport=getattr(args, "title_viewport", None),
                              hud_mask=getattr(args, "title_hud_mask", False)),
                      _titles(rb, args.rebuild, drop_ui=args.title_drop_ui,
                              hud_mask=getattr(args, "title_hud_mask", False))) if args.titles else None
            doc = decon.compare(ref, rb, args.reference, args.rebuild, args.sheet, titles)
            msg, ok = decon.summary_compare(doc), True
            if args.roi:
                from rpresolve import decon_motion as dm
                doc["regions"] = dm.region_table(args.reference, [dm.parse_roi(r) for r in args.roi], args.rebuild,
                                                 dm.parse_roi(args.rebuild_roi) if args.rebuild_roi else None,
                                                 decon._bounds(ref), decon._bounds(rb))
                msg += "\n" + dm.summary_table(doc["regions"])
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
    except (dc.ToolMissing, dc.CheckError, audioreport.ReportError, cutlist.CutlistError, OSError, ValueError,
            ImportError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(msg)
    print(f"Wrote {args.out}" + (f" and {args.sheet}" if getattr(args, "sheet", None) else ""), file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    cli.script(__name__)
