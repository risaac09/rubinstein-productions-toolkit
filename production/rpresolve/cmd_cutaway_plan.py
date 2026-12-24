"""
cutaway-plan: lay B-roll picks over a talking clip as the manifest's `cutaways`, each cut in
and out in a pause between words. Offline; it reads word times and never the audio.

    python3 resolve_workflow.py cutaway-plan MANIFEST PICKS.json --out PLAN_DIR
        [--pause 0.25] [--min-hold 1.5] [--max-move 2] [--aspect 16:9]

MANIFEST is the talking clip (one clip, word times for each source). PICKS.json is a list of
{path, in, out, at}: a B-roll file, the stretch of it to show, and `at`, the second on the
clip's timeline where it should start. Each pick starts at the nearest pause within
--max-move of `at`, never before the first sentence ends, and ends at the latest pause that
keeps it between --min-hold and its own length, clear of the cutaways placed before it. A
pick that cannot fit is named with the reason and left out (exit 1). PLAN_DIR gets
manifest.json (the input with `cutaways`), method.json (a plain method, so the draft farm
reads the folder) and cutaways.json (what was placed, what it covers, what was refused).
PLAN_DIR inside any git tree is refused (exit 2). See production/manifest.md, Cutaways.
"""

import copy
import json
import math
import os
import sys

from rpresolve import cli, cutlist, methods, shotlist
from rpresolve import paths as rppaths

NAME = "cutaway-plan"
HELP = "Offline: lay B-roll picks over a talking clip, cutting in pauses between words"

PAUSE_S = 0.25     # a gap between words at least this long is a pause
MIN_HOLD_S = 1.5   # shorter, a cutaway reads as a flash, not a shot
MAX_MOVE_S = 2.0   # how far a cutaway may start from the pick's `at`
PICK_KEYS = ("path", "in", "out", "at")


def add_arguments(p):
    p.add_argument("manifest", help="the talking clip's cut manifest (one clip, with word times)")
    p.add_argument("picks", help="JSON list of {path, in, out, at}: B-roll file, seconds in it, "
                                 "and the second on the clip's timeline to start at")
    p.add_argument("--out", required=True, help="plan folder, outside any git tree")
    p.add_argument("--pause", type=float, default=PAUSE_S,
                   help="shortest gap between words that counts as a pause (default %(default)g s)")
    p.add_argument("--min-hold", type=float, default=MIN_HOLD_S,
                   help="shortest cutaway (default %(default)g s)")
    p.add_argument("--max-move", type=float, default=MAX_MOVE_S,
                   help="how far from `at` a cutaway may start (default %(default)g s)")
    p.add_argument("--aspect", choices=methods.ASPECTS, default="16:9",
                   help="the draft's shape (default %(default)s)")


def timeline_words(m, words_of):
    """(words on the clip's timeline [{start, end, word}], the clip's frames). A word belongs
    to the span holding its midpoint and is clipped to that span's frames."""
    fps, out, rec = m["fps"], [], 0
    for s in m["clips"][0]["spans"]:
        n = cutlist.frames(s, fps)
        a = cutlist.frame(s["in"], fps) / fps
        t0, t1 = rec / fps, (rec + n) / fps
        for w in cutlist.words_between(words_of(cutlist.source_for(m, s)), s["in"], s["out"]):
            out.append({"start": max(t0, t0 + w["start"] - a), "end": min(t1, t0 + w["end"] - a),
                        "word": w["word"]})
        rec += n
    return out, rec


def cut_frames(words, total, fps, pause):
    """The frame in the middle of each pause: each gap between words of at least `pause`
    seconds, and the one after the last word."""
    gaps = [(a["end"], b["start"]) for a, b in zip(words, words[1:])]
    gaps.append((words[-1]["end"], total / fps))
    return [cutlist.frame((a + b) / 2, fps) for a, b in gaps if b - a >= pause - 1e-9]


def plan(m, words_of, picks, pause=PAUSE_S, min_hold=MIN_HOLD_S, max_move=MAX_MOVE_S):
    """{cutaways, placed, refused, first_line_end_s} for a validated one-clip manifest.
    words_of(source) gives a source's words; picks are checked by load_picks."""
    fps = m["fps"]
    words, total = timeline_words(m, words_of)
    if not words:
        raise cutlist.CutlistError("the clip holds no words: nothing to cut between")
    first_end = cutlist.sentences(words)[0][-1]["end"]
    cuts = [c for c in cut_frames(words, total, fps, pause) if c / fps >= first_end]
    hold_min = math.ceil(min_hold * fps - 1e-9)
    taken, placed, refused = [], [], []
    for i, p in enumerate(picks, 1):
        name = f"pick {i} ({os.path.basename(p['path'])})"
        length = cutlist.frame(p["out"], fps) - cutlist.frame(p["in"], fps)
        want = cutlist.frame(p["at"], fps)
        why = None
        if not os.path.isfile(p["path"]):
            why = "file not found"
        elif length < hold_min:
            why = f"its {length / fps:.2f} s is under the {min_hold:g} s minimum hold"
        starts = sorted((c for c in cuts if abs(c - want) <= max_move * fps + 1e-9
                         and not any(a <= c < b for a, b in taken)), key=lambda c: (abs(c - want), c))
        if not why and not starts:
            why = (f"no pause within {max_move:g} s of {p['at']:g} s that is after the first line "
                   f"(it ends at {first_end:.2f} s) and clear of the other cutaways")
        pick = None
        for st in [] if why else starts:
            ends = [c for c in cuts if st + hold_min <= c <= st + length
                    and not any(st < b and a < c for a, b in taken)]
            if ends:
                pick = (st, max(ends))
                break
        if not why and not pick:
            why = (f"no pause to end on {min_hold:g} to {length / fps:.2f} s after a start near "
                   f"{p['at']:g} s, clear of the other cutaways")
        if why:
            refused.append({"pick": i, "name": name, "reason": why})
            continue
        st, en = pick
        taken.append(pick)
        src_out = round((cutlist.frame(p["in"], fps) + en - st) / fps, 6)
        placed.append({"pick": i, "name": name, "frame": st, "frames": en - st,
                       "start_s": round(st / fps, 3), "end_s": round(en / fps, 3),
                       "moved_s": round((st - want) / fps, 3),
                       "covers": " ".join(w["word"] for w in words
                                          if st / fps <= cutlist.midpoint(w) < en / fps),
                       "cutaway": {"path": p["path"], "in": p["in"], "out": src_out, "frame": st}})
    placed.sort(key=lambda r: r["frame"])
    return {"cutaways": [r["cutaway"] for r in placed], "placed": placed, "refused": refused,
            "first_line_end_s": round(first_end, 3)}


def load_picks(path):
    with open(path, encoding="utf-8") as f:
        picks = json.load(f)
    if not isinstance(picks, list) or not picks:
        raise ValueError(f"{path}: picks are a non-empty JSON list of {{path, in, out, at}}")
    for i, p in enumerate(picks, 1):
        if not isinstance(p, dict) or set(p) != set(PICK_KEYS):
            raise ValueError(f"pick {i}: give exactly {', '.join(PICK_KEYS)}")
        if not (isinstance(p["path"], str) and os.path.isabs(p["path"])):
            raise ValueError(f"pick {i}: path must be an absolute file path")
        nums = [p[k] for k in ("in", "out", "at")]
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                   for x in nums) or not 0 <= p["in"] < p["out"] or p["at"] < 0:
            raise ValueError(f"pick {i}: in, out and at are seconds with 0 <= in < out and at >= 0")
    return picks


def plain_method(m, aspect):
    """The method.json the draft farm reads beside the manifest: one plain slot per span."""
    fps = m["fps"]
    spans = m["clips"][0]["spans"]
    meth = shotlist.method_for({"fps": fps, "aspect": aspect, "look": None, "end": None,
                                "shots": [{"name": f"span {i}"} for i in range(1, len(spans) + 1)]},
                               [cutlist.frames(s, fps) for s in spans])
    meth.update(id="talking-cutaways", name="Talking clip with cutaways",
                summary="a talking clip with B-roll over its words", fits=["people"])
    return meth


def run(args):
    if not (args.pause > 0 and args.min_hold > 0 and args.max_move >= 0):
        print("ERROR: --pause and --min-hold must be above 0, --max-move at least 0", file=sys.stderr)
        return 2
    try:
        m = cutlist.load_manifest(args.manifest)
        if len(m["clips"]) != 1:
            raise ValueError(f"the manifest holds {len(m['clips'])} clips; cutaways lie over one")
        picks = load_picks(args.picks)
        names = ("manifest.json", "method.json", "cutaways.json")
        outs = [os.path.join(args.out, n) for n in names]
        if rppaths.in_any_git_tree(args.out):
            raise rppaths.OutputRefused(f"{args.out} is inside a git working tree. The plan names "
                                        "media; write it outside any repository.")
        clash = rppaths.source_problem(outs, [args.manifest, args.picks])
        if clash:
            raise rppaths.OutputRefused(clash)
        cache = {}

        def words_of(src):
            if src["id"] not in cache:
                cache[src["id"]] = cutlist.load_words(src["words"])
            return cache[src["id"]]

        res = plan(m, words_of, picks, args.pause, args.min_hold, args.max_move)
        out = copy.deepcopy(m)
        had = len(out.get("cutaways") or [])
        out["cutaways"] = res["cutaways"]
        cutlist.validate_manifest(out)
        report = {"manifest": os.path.abspath(args.manifest), "picks": os.path.abspath(args.picks),
                  "fps": m["fps"], "pause_s": args.pause, "min_hold_s": args.min_hold,
                  "max_move_s": args.max_move, "first_line_end_s": res["first_line_end_s"],
                  "replaced": had, "placed": res["placed"], "refused": res["refused"]}
        os.makedirs(args.out, exist_ok=True)
        for path, doc in zip(outs, (out, plain_method(m, args.aspect), report)):
            rppaths.write_private(path, json.dumps(doc, indent=1) + "\n")
    except (cutlist.CutlistError, rppaths.OutputRefused, ValueError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if had:
        print(f"note: replaced the {had} cutaway(s) the manifest already had")
    for r in res["placed"]:
        print(f"PLACED  {r['name']}: {r['start_s']:.2f}-{r['end_s']:.2f} s (frame {r['frame']}, "
              f"{r['frames']} frames, moved {r['moved_s']:+.2f} s) over \"{r['covers']}\"")
    for r in res["refused"]:
        print(f"REFUSED {r['name']}: {r['reason']}")
    print(f"{args.out}: {len(res['placed'])} placed, {len(res['refused'])} refused")
    return 1 if res["refused"] else 0


if __name__ == "__main__":
    cli.script(__name__)
