"""
rpresolve.reel: a talking-head cut manifest and a music track into a
beat-aligned social reel plan, and a 9:16 preview of it. Offline; stdlib for
the plan, ffmpeg for the preview. Resolve gets the plan through
rpresolve.interchange (--format fcpxml) and the MCP import_timeline tool.
Run from production/:
    python3 -m rpresolve.reel plan MANIFEST --music TRACK --beats BEATS.json --out DIR
        [--max-s 45] [--transition dissolve:6|cut] [--punch 1.0,1.2]
        [--cutout 2,5] [--downbeat-offset 0] [--music-in 0] [--clip NAME] [--fps RATE]
    python3 -m rpresolve.reel duck REEL.json --out DIR [--depth 14]
    python3 -m rpresolve.reel preview REEL.json --out FILE.mp4 [--lufs -14] [--crf 18]

plan: the clip's spans play in manifest order from record 0, which is also
the music's time 0 (less --music-in). Every cut lands on a beat of the map
(rpresolve.beats): a span's out-point may sit anywhere in the pause after its
last word, from the word's end plus EDGE_S to the next word's start less
EDGE_S (or MAX_PAUSE_S past the word when no word follows), and its in-point
may move earlier, down to the previous word's end plus EDGE_S, never later.
Two consecutive spans either side of one pause split it, so their edges cannot
cross.
That gives each span a range of lengths; a dynamic programme over (span,
beat) picks the beats that change the original lengths least. The first cut,
the end of the hook, must be a downbeat: every BEATS_PER_BAR-th beat from
--downbeat-offset, since the beat map carries no bar phase. A span with no
beat in its range stops the plan and is named (exit 2); nothing is trimmed
into a word. The last span is the exception: the reel's end is not a cut, so
with no beat in range it ends where its words allow, with a warning. Over
--max-s whole trailing spans are dropped with a warning.
Run wordsnap on the words first: Whisper's edges drift into pauses.

Dressing, in the fields interchange writes (production/interchange.md, Reel
fields): --transition dissolve:N puts an N-frame Cross Dissolve on every cut
whose pauses hold ceil(N/2) frames on both sides, else that cut stays a cut
and the report says so; --punch a,b alternates a static scale over the spans that take one;
--cutout marks spans (cutout: true) for the cutout tool, which take no
punch-in; music goes in as {path, in}.

Output: DIR/reel.json (the manifest with the moved spans and the new
fields, so endcheck, pacing and interchange read it unchanged, plus a
"reel" block: tempo, beats file, one row per cut), DIR/reel-plan.tsv (span,
in, out, record, beat, offset ms, length change, transition, scale, cutout,
the words at the cut). The folder is refused inside any git working tree.
A manifest that carries `cutaways` is refused: they sit on the spans as they
are, so plan the reel from the manifest without them and run cutaway-plan
again on reel.json.

duck: the bed as a stem for the timeline, since FCPXML carries no ducking: the
reel's dialogue is built on the plan's frames, rpresolve.duckplan ducks the
music from its in-point under it, and DIR/reel-ducked.json is the plan with
its music pointing at DIR/music-ducked.wav ({path, in: 0, ducked: true,
source}). Use that file for interchange and preview. Needs numpy.

preview: the plan as a 1080x1920 H.264 file: each span filled and cropped to
9:16 (times its scale), cuts joined by concat and dissolves by xfade over
the same handles the FCPXML uses (so record positions match), a layer with
alpha overlaid where a span names one, the music bed ducked under the
dialogue by sidechaincompress (a stem from duck goes in as it is), loudnorm
to --lufs, AAC 320k 48 kHz stereo,
bt709 tags, faststart. No captions: those come from Resolve's
create_captions after the import, or from vertcut.

Also here, each under its own heading below: ab_packet, a blind A/B packet of
renders of one reel (the reel-ab command and vertcut), and spans_build, quoted
phrases to a checked cuts worksheet (the reel-spans command).
"""

import argparse
import csv
import difflib
import hashlib
import json
import math
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction

from . import cutlist, paths
from . import delivercheck as dc
from . import interchange as ic

BEATS_PER_BAR = 4
DEFAULT_MAX_S = 45.0
MAX_PAUSE_S = 1.0       # an out-point may drift this far past the last word with no word after it
EDGE_S = cutlist.EDGE_S
W, H = 1080, 1920
DEFAULT_LUFS, TP, LRA = -14.0, -1.5, 11.0   # short-form feeds; -16 for LinkedIn
DUCK = "sidechaincompress=threshold=0.02:ratio=6:attack=30:release=500:level_sc=1"
DUCK_DB = 14.0          # the stem's depth; duckplan calls 12 to 18 a common start under talk
# setparams is what makes the tags reach the file; the encoder flags alone leave them unspecified
COLOR_TAG = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"


class ReelError(ValueError):
    pass


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------

def load_beats(path):
    with open(path, encoding="utf-8") as f:
        b = json.load(f)
    beats = b.get("beats_s") if isinstance(b, dict) else None
    if not isinstance(beats, list) or len(beats) < 2 or not b.get("tempo"):
        raise ReelError(f"{path} is not a beats.json (needs beats_s and tempo)")
    if beats != sorted(beats):
        raise ReelError(f"{path}: beats_s is not in time order")
    b["beats_path"] = os.path.abspath(path)
    return b


def windows(words, span, fps):
    """How far a span's edges may move, in source frames: {in_lo, in_hi,
    out_lo, out_hi, d_orig, first, last}, and how far a dissolve's handles
    may reach before touching a word: {hold_lo, hold_hi}."""
    inside = cutlist.words_between(words, span["in"], span["out"])
    if not inside:
        raise ReelError(f"no words inside {span['in']}-{span['out']} s")
    first, last = inside[0], inside[-1]
    before = [w for w in words if cutlist.midpoint(w) < span["in"]]
    after = [w for w in words if cutlist.midpoint(w) >= span["out"]]
    prev_end = before[-1]["end"] if before else 0.0
    next_start = after[0]["start"] if after else None
    in_lo = max(0.0, prev_end + EDGE_S)
    in_hi = max(in_lo, min(span["in"], first["start"] - EDGE_S))
    out_lo = last["end"] + EDGE_S
    out_hi = (next_start - EDGE_S) if next_start is not None else last["end"] + MAX_PAUSE_S
    out_hi = max(out_hi, out_lo)
    f = lambda t: cutlist.frame(t, fps)
    lo, hi = math.ceil(in_lo * fps - 1e-9), math.floor(out_hi * fps + 1e-9)
    return {"in_lo": lo, "in_hi": f(in_hi), "out_lo": math.ceil(out_lo * fps - 1e-9), "out_hi": hi,
            "d_orig": f(span["out"]) - f(span["in"]), "first": first["word"].strip(),
            "last": last["word"].strip(), "hold_lo": lo, "hold_hi": hi}


def place(win, d):
    """(in_f, out_f) of a span given its chosen length d in frames: the
    out-point moves first, the in-point only when the out-point cannot."""
    out = min(win["out_hi"], max(win["out_lo"], win["in_hi"] + d))
    return out - d, out


def snap(wins, beat_f, offset):
    """The beat index each cut lands on, by dynamic programme: cut k is a
    beat whose distance from cut k-1 (record 0 for the first) lies in span
    k's length range; the first cut is a downbeat. Minimises the summed
    change of length. Returns [beat index per span] or raises ReelError
    naming the first span with no beat in range."""
    n = len(beat_f)
    prev = {None: (0, [])}  # beat index of the last cut -> (cost, path); None is record 0
    for k, w in enumerate(wins):
        lo, hi = w["out_lo"] - w["in_hi"], w["out_hi"] - w["in_lo"]
        if lo > hi:
            raise ReelError(f"span {k + 1}: the words leave it no room ({lo} to {hi} frames)")
        cur = {}
        for last, (cost, path) in prev.items():
            t0 = 0 if last is None else beat_f[last]
            for j in range(0 if last is None else last + 1, n):
                d = beat_f[j] - t0
                if d < lo:
                    continue
                if d > hi:
                    break
                if k == 0 and j % BEATS_PER_BAR != offset % BEATS_PER_BAR:
                    continue
                c = cost + abs(d - w["d_orig"])
                if j not in cur or c < cur[j][0]:
                    cur[j] = (c, path + [j])
        if not cur:
            raise ReelError(f"span {k + 1} ({w['first']} ... {w['last']}): no beat lands {lo} to "
                            f"{hi} frames after the cut before it" +
                            (" on a downbeat" if k == 0 else "") +
                            "; shorten or lengthen the span, or change --downbeat-offset")
        prev = cur
    return min(prev.values())[1]


def plan(manifest, music, beats, out_dir, max_s=DEFAULT_MAX_S, transition="cut", punch=None,
         cutout=(), downbeat_offset=0, music_in=0.0, clip=None, fps=None):
    """The reel plan. Returns (reel manifest dict, rows, warnings)."""
    cutlist.refuse_cutaways(manifest, "reel plan")
    clips = manifest["clips"]
    if clip is None:
        if len(clips) != 1:
            raise ReelError(f"the manifest holds {len(clips)} clips; name one with --clip")
        c = clips[0]
    else:
        c = next((x for x in clips if x["name"] == clip), None)
        if c is None:
            raise ReelError(f"no clip named {clip!r} in the manifest")
    if not (fps or manifest.get("fps")):
        raise ReelError("the manifest names no fps; pass --fps")
    rate = ic.parse_rate(fps or manifest["fps"])
    fr = manifest.get("fps")
    fr = fr if type(fr) in (int, float) and abs(fr - rate) < ic.NTSC_TOLERANCE else rate
    tr_type, tr_frames = _transition(transition)
    scales = _punch(punch)
    srcs = {s["id"]: s for s in cutlist.sources(manifest)}
    words_by = {}
    for s in srcs.values():
        if not s.get("words"):
            raise ReelError(f"source {s['id']} has no words file; the plan moves cuts between words")
        words_by[s["id"]] = cutlist.load_words(s["words"])
    spans = c["spans"]
    bad = [x for x in cutout if not 1 <= x <= len(spans)]
    if bad:
        raise ReelError(f"--cutout {bad[0]}: the clip has {len(spans)} span(s)")
    # the words stop before the file does; a source not on this machine is checked at preview
    length = {i: ic.probe(s["path"])["frames"] for i, s in srcs.items() if os.path.isfile(s["path"])}
    wins = []
    for s in spans:
        sid = cutlist.source_for(manifest, s)["id"]
        w = windows(words_by[sid], s, fr)
        if length.get(sid):
            w["out_hi"] = w["hold_hi"] = max(w["out_lo"], min(w["out_hi"], length[sid]))
        wins.append(w)
    _share_pauses(manifest, spans, wins)
    # the beats on the record clock; `skipped` keeps the downbeat phase of the file's own map
    beat_s = [b - music_in for b in beats["beats_s"] if b >= music_in]
    skipped = len(beats["beats_s"]) - len(beat_s)
    if len(beat_s) < 2:
        raise ReelError(f"--music-in {music_in:g}: the beat map ends before it")
    beat_f = [cutlist.frame(b, fr) for b in beat_s]
    warnings = []
    cap = cutlist.frame(max_s, fr)
    while True:
        try:
            picks = snap(wins, beat_f, downbeat_offset - skipped)
            ends = [beat_f[j] for j in picks]
        except ReelError:
            if len(wins) == 1:
                raise
            # the reel's end is not a cut: the last span may end where its words allow
            picks = snap(wins[:-1], beat_f, downbeat_offset - skipped)
            ends = [beat_f[j] for j in picks]
            w = wins[-1]
            ends.append(ends[-1] + min(w["out_hi"] - w["in_lo"],
                                       max(w["out_lo"] - w["in_hi"], w["d_orig"])))
            picks = picks + [None]
        if ends[-1] <= cap:
            break
        if len(wins) == 1:
            warnings.append(f"the one span left runs past {max_s:g} s; nothing to drop")
            break
        warnings.append(f"span {len(wins)} dropped: the reel would run past {max_s:g} s")
        wins, spans = wins[:-1], spans[:-1]
    if picks[-1] is None:
        warnings.append(f"span {len(wins)} ends off the beat: no beat in its range")
    new_spans, rows = [], []
    t_prev = punched = 0
    half = (tr_frames + 1) // 2 if tr_type == "dissolve" else 0
    for k, (s, w, j, end) in enumerate(zip(spans, wins, picks, ends)):
        d = end - t_prev
        in_f, out_f = place(w, d)
        ns = {kk: v for kk, v in s.items() if kk not in ("in", "out", "transition", "scale")}
        ns["in"], ns["out"] = round(in_f / fr, 4), round(out_f / fr, 4)
        tr = "cut"
        if k and half:
            room_after = wins[k - 1]["hold_hi"] - prev_out
            room_before = in_f - w["hold_lo"]
            if room_after >= half and room_before >= half:
                ns["transition"] = {"type": "dissolve", "frames": tr_frames}
                tr = f"dissolve {tr_frames}"
            else:
                warnings.append(f"span {k + 1}: the pause holds {min(room_after, room_before)} "
                                f"frame(s), a {tr_frames}-frame dissolve needs {half}; cut instead")
        is_cut = (k + 1) in cutout or bool(s.get("cutout"))
        if is_cut:
            ns["cutout"] = True
        if scales and not is_cut:
            ns["scale"] = scales[punched % len(scales)]
            punched += 1
        new_spans.append(ns)
        rows.append({"span": k + 1, "in": ns["in"], "out": ns["out"], "record_s": round(t_prev / fr, 4),
                     "cut_s": round(end / fr, 4), "beat": None if j is None else j + skipped,
                     "offset_ms": None if j is None else round((end / fr - beat_s[j]) * 1000, 1),
                     "change_frames": d - w["d_orig"], "transition": tr,
                     "scale": ns.get("scale"), "cutout": is_cut,
                     "words": f"{w['first']} ... {w['last']}"})
        t_prev, prev_out = end, out_f
    reel = dict(manifest)
    reel["clips"] = [dict(x, spans=new_spans) if x is c else x for x in clips]
    reel["music"] = {"path": os.path.abspath(music), "in": float(music_in)}
    reel["reel"] = {"beats": beats.get("beats_path"),
                    "tempo": beats["tempo"], "downbeat_offset": downbeat_offset % BEATS_PER_BAR,
                    "max_s": max_s, "frames": t_prev, "seconds": round(t_prev / fr, 3),
                    "cuts": [{"span": r["span"], "beat": r["beat"], "cut_s": r["cut_s"]}
                             for r in rows], "proposal": True}
    return reel, rows, warnings


def _share_pauses(manifest, spans, wins):
    """Two consecutive spans of one source that sit either side of the same
    pause split it at its middle, or at the later span's in-point when that
    comes first (an in-point never moves later), so the edges cannot cross.
    Dissolve handles may still overlap in the pause: hold_lo and hold_hi stay."""
    for k in range(1, len(spans)):
        a, b = spans[k - 1], spans[k]
        if cutlist.source_for(manifest, a)["id"] != cutlist.source_for(manifest, b)["id"]:
            continue
        first, second = (k - 1, k) if a["in"] <= b["in"] else (k, k - 1)
        wa, wb = wins[first], wins[second]
        if wb["in_lo"] < wa["out_hi"]:  # the ranges overlap: one pause between them
            mid = min((wa["out_lo"] + wa["out_hi"]) // 2, wb["in_hi"])
            wa["out_hi"] = max(wa["out_lo"], mid)
            wb["in_lo"] = max(wb["in_lo"], mid)


def _transition(spec):
    if spec in (None, "cut"):
        return "cut", 0
    kind, _, n = spec.partition(":")
    if kind != "dissolve" or not n.isdigit() or int(n) < 2:
        raise ReelError(f"--transition {spec!r}: use cut or dissolve:N (N frames, 2 or more)")
    return "dissolve", int(n)


def _punch(spec):
    if not spec or spec == "none":
        return None
    try:
        scales = [float(x) for x in spec.split(",")]
    except ValueError:
        raise ReelError(f"--punch {spec!r}: numbers separated by commas, such as 1.0,1.2")
    if len(scales) < 2 or any(not 0.1 <= s <= 10 for s in scales):
        raise ReelError("--punch needs two or more scales from 0.1 to 10")
    return scales


def tsv(rows):
    cols = ["span", "in", "out", "record_s", "cut_s", "beat", "offset_ms", "change_frames",
            "transition", "scale", "cutout", "words"]
    lines = ["\t".join(cols)]
    for r in rows:
        lines.append("\t".join("" if r[c] is None else str(r[c]) for c in cols))
    return "\n".join(lines) + "\n"


def write_plan(reel, rows, out_dir):
    rp = os.path.join(out_dir, "reel.json")
    problem = paths.out_problem(rp, any_git_tree=True)  # the file, so a second run may reuse the folder
    if problem:
        raise paths.OutputRefused(problem)
    os.makedirs(out_dir, exist_ok=True)
    from resolve_survey import write_report  # atomic: temp file, then replace
    write_report(rp, json.dumps(reel, indent=2) + "\n")
    write_report(os.path.join(out_dir, "reel-plan.tsv"), tsv(rows))
    return rp


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------

def out_rate(src_fps):
    """The source's rate, capped at 30 (59.94 goes to 30000/1001)."""
    fr = Fraction(src_fps).limit_denominator(1001)
    if fr <= 30:
        return fr
    return Fraction(30000, 1001) if fr.denominator == 1001 else Fraction(30)


def preview_command(reel, out, lufs=DEFAULT_LUFS, crf=18, clip=None, ffmpeg=None,
                    dialogue_only=False):
    """The ffmpeg command for the preview, built on interchange.timeline so
    the frames match the FCPXML. Returns (argv, seconds). dialogue_only
    writes the sound of a reel with no music as it stands, to a WAV."""
    media = {s["id"]: ic.probe(s["path"]) if os.path.isfile(s["path"]) else None
             for s in cutlist.sources(reel)}
    missing = [s["path"] for s in cutlist.sources(reel) if media[s["id"]] is None]
    if missing:
        raise ReelError(f"source not on this machine: {missing[0]}")
    tl = ic.timeline(reel, clip=clip, media=media)
    rate = out_rate(tl["rate"])
    inputs, idx = [], {}

    def inp(path):
        if path not in idx:
            idx[path] = len(inputs)
            inputs.append(path)
        return idx[path]

    for s in tl["sources"].values():
        inp(s["path"])
    f, chain = [], []
    fps = float(tl["rate"])
    fill = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
            f"fps={rate.numerator}/{rate.denominator},format=yuv420p")
    audio_fmt = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    events = tl["events"]
    # a dissolve of N frames starts ceil(N/2) before the cut (interchange's rec_in) and runs
    # N: the clip after it starts that early, the clip before it runs on for the rest of N
    head = [(e["transition"]["frames"] + 1) // 2 if e.get("transition") else 0 for e in events]
    tail = [events[k + 1]["transition"]["frames"] - head[k + 1]
            if k + 1 < len(events) and events[k + 1].get("transition") else 0
            for k in range(len(events))]
    for k, e in enumerate(events):
        src = tl["sources"][e["src"]]
        i = inp(src["path"])
        tr = e.get("transition")
        v_in, v_out = e["v_in"] - head[k], e["v_out"] + tail[k]
        vf = f"[{i}:v]trim=start_frame={v_in}:end_frame={v_out},setpts=PTS-STARTPTS,{fill}"
        if e.get("scale"):
            s = e["scale"]
            vf += f",scale=trunc(iw*{s}/2)*2:trunc(ih*{s}/2)*2," + (
                f"crop={W}:{H}" if s > 1 else f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2")
        if e.get("layer"):
            li = inp(e["layer"]["path"])
            # its first frame sits on the span's in-point, after the dissolve handle
            f.append(f"[{li}:v]trim=start_frame=0:end_frame={e['layer']['frames']},"
                     f"setpts=PTS-STARTPTS+{head[k] / fps:.6f}/TB,"
                     f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                     f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black@0,format=yuva420p,"
                     f"fps={rate.numerator}/{rate.denominator}[l{k}]")
            vf += f"[p{k}];[p{k}][l{k}]overlay=0:0:eof_action=pass"
        f.append(vf + f",settb=AVTB[v{k}]")  # concat's own timebase: xfade needs both inputs alike
        af = (f"[{i}:a]atrim=start={v_in / fps:.6f}:end={v_out / fps:.6f},asetpts=PTS-STARTPTS,"
              f"{audio_fmt}[a{k}]" if src["audio"] else
              f"anullsrc=r=48000:cl=stereo,atrim=end={(v_out - v_in) / fps:.6f}[a{k}]")
        f.append(af)
        chain.append((k, tr))
    v, a, length = "v0", "a0", events[0]["v_out"] - events[0]["v_in"] + tail[0]
    for k, tr in chain[1:]:
        e = events[k]
        body = e["v_out"] - e["v_in"] + head[k] + tail[k]
        if tr:
            d = tr["frames"] / fps
            f.append(f"[{v}][v{k}]xfade=transition=fade:duration={d:.6f}:"
                     f"offset={(length - tr['frames']) / fps:.6f}[x{k}]")
            f.append(f"[{a}][a{k}]acrossfade=d={d:.6f}:c1=tri:c2=tri[y{k}]")
            length += body - tr["frames"]
        else:
            f.append(f"[{v}][{a}][v{k}][a{k}]concat=n=2:v=1:a=1[x{k}][y{k}]")
            length += body
        v, a = f"x{k}", f"y{k}"
    assert length == tl["frames"], (length, tl["frames"])  # the preview is the timeline's length
    total_s = tl["frames"] / fps
    if tl.get("music"):
        m = tl["music"]
        mi = inp(m["path"])
        f.append(f"[{mi}:a]atrim=start={m['in'] / fps:.6f}:end={(m['in'] + m['frames']) / fps:.6f},"
                 f"asetpts=PTS-STARTPTS,{audio_fmt},apad=whole_dur={total_s:.6f}[mus]")
        mix = "amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix]"
        if reel["music"].get("ducked"):
            f.append(f"[mus][{a}]{mix}")
        else:
            f.append(f"[{a}]asplit[d1][d2]")
            f.append(f"[mus][d1]{DUCK}[duck]")
            f.append(f"[duck][d2]{mix}")
        a = "mix"
    f.append(f"[{v}]{COLOR_TAG}[vout]")
    argv = [ffmpeg or dc.FFMPEG, "-v", "error", "-y"]
    for p in inputs:
        argv += ["-i", p]
    if dialogue_only:  # an unmapped picture would stop the graph, so it goes to null
        return argv + ["-filter_complex", ";".join(f), "-map", "[vout]", "-f", "null", "-",
                       "-map", f"[{a}]", "-c:a", "pcm_s24le", "-ar", "48000", out], total_s
    f.append(f"[{a}]loudnorm=I={lufs:g}:TP={TP:g}:LRA={LRA:g}[aout]")
    argv += ["-filter_complex", ";".join(f), "-map", "[vout]", "-map", "[aout]",
             "-c:v", "libx264", "-crf", str(crf), "-preset", "medium", "-pix_fmt", "yuv420p",
             "-r", f"{rate.numerator}/{rate.denominator}",
             "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
             "-movflags", "+faststart", out]
    return argv, total_s


def preview(reel, out, **kw):
    problem = paths.out_problem(out, any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    argv, seconds = preview_command(reel, out, **kw)
    _ffmpeg(argv, out)
    return seconds


def _ffmpeg(argv, out):
    proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    if proc.returncode or not os.path.isfile(out):
        raise ReelError("ffmpeg failed: " + (proc.stderr or "").strip()[:800])  # the cause comes first


def duck(reel, out_dir, depth=DUCK_DB, clip=None):
    """The bed ducked under the reel's dialogue, as a stem. Returns the path
    of reel-ducked.json, the plan with its music pointing at the stem."""
    from . import duckplan  # numpy; the plan and the preview stay stdlib
    music = reel.get("music")
    if not music:
        raise ReelError("the plan has no music to duck")
    if music.get("ducked"):
        raise ReelError("the plan's music is already a ducked stem")
    out_dir = os.path.abspath(out_dir)  # the stem's path goes into the plan
    rp = os.path.join(out_dir, "reel-ducked.json")
    problem = paths.out_problem(rp, any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    os.makedirs(out_dir, exist_ok=True)
    dialogue, bed = os.path.join(out_dir, "dialogue.wav"), os.path.join(out_dir, "bed.wav")
    argv, seconds = preview_command({k: v for k, v in reel.items() if k != "music"}, dialogue,
                                    clip=clip, dialogue_only=True)
    _ffmpeg(argv, dialogue)
    _ffmpeg([dc.FFMPEG, "-v", "error", "-y", "-ss", f"{music.get('in') or 0:.6f}",
             "-t", f"{seconds:.6f}", "-i", music["path"], "-ar", "48000", "-ac", "2",
             "-c:a", "pcm_s24le", bed], bed)
    p = duckplan.render(bed, dialogue, out_dir, depth_db=depth)
    from resolve_survey import write_report  # atomic: temp file, then replace
    write_report(rp, json.dumps(dict(reel, music={"path": p["out"], "in": 0.0, "ducked": True,
                                                  "source": music}), indent=2) + "\n")
    return rp


# ---------------------------------------------------------------------------
# Reel A/B: ab_packet (was rpresolve.reelab)
#
# A blind A/B packet of 2 to 4 renders of one reel, for a phone.
# Standard library only (ffmpeg and ffprobe through rpresolve.delivercheck).
#
# The video counterpart of mixbuild.ab_packet. The same span is cut from each
# render and written as A.mp4, B.mp4 ... (720x1280 H.264 High, 8-bit 4:2:0, AAC,
# faststart, under 25 MiB), with the integrated loudness matched within 0.5 LU by
# turning the louder ones down. The letter order is shuffled by seed.
#
# The reviewer sees DIR (the files, packet.json, README.txt, optionally
# frame0.jpg). The key goes to DIR.key/key.json, beside the folder and never in
# it, the layout rpresolve.reviewlog reads; packet.json is the stimulus the
# review-log line hashes. Both outputs refuse any git tree and an existing path.
#
# rpstills.absheet.order is repeated here (rpresolve does not import rpstills, and
# the stdlib-only test job has no Pillow); a test holds the two equal. The loudness
# measure is mixbuild's ebur128 summary, read through delivercheck so numpy stays
# out of this module. --opening writes frame0.jpg through rpstills.absheet, which
# needs the rp-tools venv.
# ---------------------------------------------------------------------------

AB_LETTERS = "ABCD"
AB_TOLERANCE_LU = 0.5  # mixbuild.AB_TOLERANCE_LU
AB_MAX_SECONDS = 30.0
AB_MAX_BYTES = 25 * 1024 * 1024
AB_SIZE = (720, 1280)
AB_TIMEOUT_S = 600


class ReelAbError(ValueError):
    """An input or output that must be refused."""


def ab_order(n, seed):
    """rpstills.absheet.order: a permutation of range(n), never the identity for n >= 3;
    two come out in either order by seed."""
    perm = list(range(n))
    random.Random(seed).shuffle(perm)
    if n >= 3 and perm == sorted(perm):
        perm = perm[1:] + perm[:1]
    return perm


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def key_dir(out_dir):
    return os.path.abspath(out_dir).rstrip(os.sep) + ".key"


def _lufs(path, start=None, seconds=None):
    cmd = [dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}"]
    proc = dc._run(cmd + ["-i", dc._src(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=quiet",
                          "-f", "null", "-"], AB_TIMEOUT_S)
    try:
        v = dc.parse_ebur128(proc.stderr)["integrated_lufs"]
    except dc.CheckError as e:
        raise ReelAbError(f"could not measure loudness in {path}: {e}")
    if proc.returncode != 0 or v is None or v < -69.9:
        raise ReelAbError(f"{path} is silent in that span; pick another --start")
    return v


def _encode(src, out, start, seconds, gain_db):
    cmd = [dc.FFMPEG, "-hide_banner", "-nostdin", "-nostats", "-v", "error", "-y",
           "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", dc._src(src), "-map", "0:v:0", "-map", "0:a:0",
           "-vf", f"scale={AB_SIZE[0]}:{AB_SIZE[1]}:flags=lanczos,setsar=1,format=yuv420p",
           "-af", f"volume={gain_db:.6f}dB", "-c:v", "libx264", "-profile:v", "high", "-crf", "23",
           "-maxrate", "4M", "-bufsize", "8M", "-preset", "medium", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
           "-map_metadata", "-1", "-movflags", "+faststart", "-t", f"{seconds:.3f}", out]
    proc = dc._run(cmd, AB_TIMEOUT_S)
    if proc.returncode != 0:
        raise ReelAbError(f"could not encode {src}: {proc.stderr.strip()[-300:]}")


def _inspect(path):
    """(width, height, duration s) of a render; ReelAbError when it lacks video or sound."""
    try:
        info = dc.probe(path)
    except dc.CheckError as e:
        raise ReelAbError(str(e))
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    if not {"video", "audio"} <= kinds:
        raise ReelAbError(f"{path} needs a video stream and an audio stream")
    v = next(s for s in info["streams"] if s.get("codec_type") == "video")
    try:
        return int(v["width"]), int(v["height"]), float(info["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        raise ReelAbError(f"{path} has no readable size or duration")


def _frame0(files, out_jpg, seed):
    """frame0.jpg: each file's first frame as an absheet sheet whose cell letters are the file letters."""
    try:
        from rpstills import absheet  # rp-tools venv only; rpresolve itself never imports it
    except ImportError as e:
        raise ReelAbError(f"--opening needs Pillow and rpstills (the rp-tools venv): {e}")
    perm = ab_order(len(files), seed)
    with tempfile.TemporaryDirectory() as tmp:
        shots = []
        for k, f in enumerate(files):
            jpg = os.path.join(tmp, f"{k}.jpg")
            proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", dc._src(f),
                            "-frames:v", "1", "-q:v", "2", jpg], AB_TIMEOUT_S)
            if proc.returncode != 0:
                raise ReelAbError(f"could not take frame 0 of {f}: {proc.stderr.strip()[-300:]}")
            shots.append(jpg)
        # absheet shows images[perm[k]] in cell k; hand it the frames so cell k is letter k
        sheet = os.path.join(tmp, "sheet")
        try:
            absheet.build([shots[perm.index(j)] for j in range(len(shots))], sheet, seed=seed)
        except ValueError as e:
            raise ReelAbError(f"frame0.jpg: {e}")
        shutil.copyfile(os.path.join(sheet, "sheet.jpg"), out_jpg)


def ab_packet(files, out_dir, start=0.0, seconds=10.0, seed=None, opening=False):
    """Write the packet in out_dir and the key in key_dir(out_dir); returns packet.json's content.
    ReelAbError for any refusal."""
    dc.check_tools(ffmpeg=True)
    out_dir = os.path.abspath(out_dir)
    kdir = key_dir(out_dir)
    if not 2 <= len(files) <= len(AB_LETTERS):
        raise ReelAbError(f"{len(files)} renders; a packet takes 2 to {len(AB_LETTERS)}")
    if not 0 < seconds <= AB_MAX_SECONDS or not start >= 0:
        raise ReelAbError(f"--seconds must be above 0 and at most {AB_MAX_SECONDS:g}, and --start 0 or more")
    for p in (out_dir, kdir):
        if os.path.lexists(p):
            raise ReelAbError(f"{p} exists: a packet and its key are never replaced. Use a new folder.")
        problem = paths.out_problem(os.path.join(p, "x"))
        if problem:
            raise ReelAbError(problem)
    if opening:  # fail before the encodes, not after
        try:
            from rpstills import absheet  # noqa: F401
        except ImportError as e:
            raise ReelAbError(f"--opening needs Pillow and rpstills (the rp-tools venv): {e}")
    files = [os.path.abspath(f) for f in files]
    if len({os.path.realpath(f) for f in files}) < len(files):
        raise ReelAbError("a render is named twice; an A/B of one file with itself says nothing")
    for f in files:
        if not os.path.isfile(f):
            raise ReelAbError(f"not found: {f}")
    dims = [_inspect(f) for f in files]
    for f, (w, h, _) in zip(files, dims):
        if abs(w * 16 - h * 9) > h * 0.09:  # 9:16 within 1%
            raise ReelAbError(f"{f} is {w}x{h}; the packet is 9:16")
    shortest = min(d for _, _, d in dims)
    if start + seconds > shortest + 0.001:
        raise ReelAbError(f"{start:g} s + {seconds:g} s runs past the shortest render ({shortest:.2f} s)")
    seed = secrets.randbits(31) if seed is None else int(seed)
    perm = ab_order(len(files), seed)  # letter k holds files[perm[k]]
    labels = list(AB_LETTERS[:len(files)])
    loud = [_lufs(f, start, seconds) for f in files]
    gains = [min(loud) - v for v in loud]  # only turning down
    created = []  # only what this run made is removed on failure
    try:
        os.makedirs(out_dir)
        created.append(out_dir)
        os.makedirs(kdir)
        created.append(kdir)
        outs = [os.path.join(out_dir, f"{lab}.mp4") for lab in labels]
        measured = [0.0] * len(labels)
        todo = set(range(len(labels)))
        for attempt in range(3):  # the encoder moves loudness a little; trim up to twice
            for k in sorted(todo):
                _encode(files[perm[k]], outs[k], start, seconds, gains[perm[k]])
                measured[k] = _lufs(outs[k])
            if max(measured) - min(measured) <= 0.1 or attempt == 2:
                break
            low = min(measured)
            todo = {k for k in range(len(labels)) if measured[k] - low > 0.05}
            for k in todo:
                gains[perm[k]] += low - measured[k]
        spread = round(max(measured) - min(measured), 3)
        if spread > AB_TOLERANCE_LU:
            raise ReelAbError(f"loudness could not be matched within {AB_TOLERANCE_LU} LU (spread {spread} LU)")
        for o in outs:
            if os.path.getsize(o) >= AB_MAX_BYTES:
                raise ReelAbError(f"{o} is over 25 MiB; use a shorter --seconds")
        if opening:
            _frame0(outs, os.path.join(out_dir, "frame0.jpg"), seed)
        packet = {"labels": labels, "start_s": start, "seconds": seconds, "size": list(AB_SIZE),
                  "matched_lufs": {lab: round(measured[k], 2) for k, lab in enumerate(labels)},
                  "spread_lu": spread,
                  "files": {lab: {"file": f"{lab}.mp4", "bytes": os.path.getsize(outs[k]), "sha256": sha256(outs[k])}
                            for k, lab in enumerate(labels)}}
        key = {"tool": "reel-ab", "seed": seed, "start_s": start, "seconds": seconds,
               "sheet": {"file": "packet.json"},  # reviewlog hashes this as the stimulus
               "labels": {lab: {"source": files[perm[k]], "input_index": perm[k], "gain_db": round(gains[perm[k]], 3)}
                          for k, lab in enumerate(labels)}}
        key_path = os.path.join(kdir, "key.json")
        with open(key_path, "w", encoding="utf-8") as f:
            json.dump(key, f, indent=1, sort_keys=True)
        os.chmod(key_path, 0o400)
        packet["key_sha256"] = sha256(key_path)
        with open(os.path.join(out_dir, "packet.json"), "w", encoding="utf-8") as f:
            json.dump(packet, f, indent=1)
        with open(os.path.join(out_dir, "README.txt"), "w", encoding="utf-8") as f:
            f.write("Blind A/B of one reel. Watch the files in any ab_order, say which you prefer and why. "
                    f"Levels are matched within {AB_TOLERANCE_LU} LU, so loudness is not a clue. "
                    "The key is kept apart from this folder.\n")
    except BaseException:
        for d in created:
            shutil.rmtree(d, ignore_errors=True)
        raise
    return packet


# ---------------------------------------------------------------------------
# Reel spans: spans_build (was rpresolve.reelspans)
#
# reel-spans: quoted start and end phrases to a checked vertcut cuts worksheet. The tool
# proposes nothing. It finds the words the person quoted in a word-timed transcript and
# writes in at the first word of the start phrase and out at the last word of the end phrase,
# on those words' own edges. Matching ignores case and punctuation (cutlist.tokens).
#
# Per row, never fixed silently:
#   FAIL  a phrase not found (the nearest text is a hint, never used), a phrase found more
#         than once and no occurrence given (each time listed), an occurrence past the last
#         match, or the end before the start. A FAIL row is left out of the worksheet.
#   WARN  a span over SPAN_MAX_S or under SPAN_MIN_S, or ending on a word with no sentence-final
#         punctuation. A WARN row is written.
# ---------------------------------------------------------------------------

SPAN_MAX_S = 90.0
SPAN_MIN_S = 5.0
_FINAL = re.compile(r"[.!?…][\"')\]”’]*$")


def flatten(words):
    """[(token, word index)] over the transcript: a word may hold none or several tokens."""
    return [(t, i) for i, w in enumerate(words) for t in cutlist.tokens(w["word"])]


def find(flat, phrase):
    """(phrase tokens, every match as (first word index, last word index), in order)."""
    want = cutlist.tokens(phrase)
    if not want:
        return want, []
    toks = [t for t, _ in flat]
    n = len(want)
    hits, k = [], 0
    while k <= len(toks) - n:  # a match is not counted again inside itself ("no no" in "no no no")
        if toks[k:k + n] == want:
            hits.append((flat[k][1], flat[k + n - 1][1]))
            k += n
        else:
            k += 1
    return want, hits


def nearest(flat, want, words):
    """The transcript text most like the phrase, as a hint: "text" at 12.30 s."""
    toks = [t for t, _ in flat]
    n = min(len(want), len(toks))
    if not n:
        return None
    target = " ".join(want)
    best = max(range(len(toks) - n + 1),
               key=lambda k: difflib.SequenceMatcher(None, target, " ".join(toks[k:k + n])).ratio())
    a, b = flat[best][1], flat[best + n - 1][1]
    return '"%s" at %.2f s' % (" ".join(w["word"] for w in words[a:b + 1]), words[a]["start"])


def _pick(flat, words, phrase, occurrence, label):
    """(match or None, [FAIL messages])."""
    want, hits = find(flat, phrase)
    if not want:
        return None, ["%s phrase has no words" % label]
    if not hits:
        hint = nearest(flat, want, words)
        return None, ["%s phrase not found%s" % (label, "; nearest text: " + hint if hint else "")]
    if occurrence:
        if occurrence > len(hits):
            return None, ["%s phrase has %d match(es), occurrence %d asked for" % (label, len(hits), occurrence)]
        return hits[occurrence - 1], []
    if len(hits) > 1:
        times = ", ".join("%.2f s" % words[a]["start"] for a, _ in hits)
        return None, ["%s phrase found %d times (%s); give an occurrence number" % (label, len(hits), times)]
    return hits[0], []


def locate(words, rows, min_s=SPAN_MIN_S, max_s=SPAN_MAX_S):
    """rows: dicts title, start, end, start_occurrence, end_occurrence (the last two optional,
    1-based). Returns one result per row: n, row, in, out (None on FAIL), fails, warns."""
    flat = flatten(words)
    results = []
    for n, row in enumerate(rows, 1):
        a, fails = _pick(flat, words, row["start"], row.get("start_occurrence"), "start")
        b, more = _pick(flat, words, row["end"], row.get("end_occurrence"), "end")
        fails += more
        warns, tin, tout = [], None, None
        if a and b and b[1] < a[0]:
            fails.append("end phrase comes before the start phrase")
        if not fails:
            tin, tout = words[a[0]]["start"], words[b[1]]["end"]
            if tout - tin > max_s:
                warns.append("span is %.1f s, over %g s" % (tout - tin, max_s))
            if tout - tin < min_s:
                warns.append("span is %.1f s, under %g s" % (tout - tin, min_s))
            if not _FINAL.search(words[b[1]]["word"]):
                warns.append("ends mid-sentence on %r" % words[b[1]]["word"])
        results.append({"n": n, "row": row, "in": tin, "out": tout, "fails": fails, "warns": warns})
    return results


def _occurrence(text):
    if not text:
        return None
    if not text.isdigit() or int(text) < 1:
        raise ValueError("occurrence %r is not a whole number from 1" % text)
    return int(text)


def read_rows(path):
    """The person's TSV: title, start phrase, end phrase, then optional start and end occurrence
    numbers. A first row whose first cell is 'title' is a header; lines starting '# ' are comments."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:  # quotes in a phrase are text, not CSV quoting
        for lineno, cols in enumerate(csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE), 1):
            if not "".join(cols).strip() or re.match(r"#(\s|$)", cols[0].lstrip()):
                continue
            if not rows and cols[0].strip().lower() == "title":
                continue
            cols = [c.strip() for c in cols] + [""] * 5
            if not (cols[1] and cols[2]):
                raise ValueError("%s:%d needs title, start phrase and end phrase" % (path, lineno))
            try:
                rows.append({"title": cols[0], "start": cols[1], "end": cols[2],
                             "start_occurrence": _occurrence(cols[3]), "end_occurrence": _occurrence(cols[4])})
            except ValueError as e:
                raise ValueError("%s:%d %s" % (path, lineno, e))
    if not rows:
        raise ValueError("no rows in %s" % path)
    return rows


def worksheet(results):
    """The cuts worksheet text (id, in, out, title) for the rows with no FAIL, or None."""
    lines = ("r%02d\t%.3f\t%.3f\t%s" % (r["n"], r["in"], r["out"], r["row"]["title"])
             for r in results if not r["fails"])
    text = "".join(line.rstrip("\t") + "\n" for line in lines)
    return text or None


def report(results):
    lines = []
    for r in results:
        status = "FAIL" if r["fails"] else "WARN" if r["warns"] else "OK"
        span = "" if r["fails"] else " %.2f-%.2f s (%.1f s)" % (r["in"], r["out"], r["out"] - r["in"])
        lines.append("%s r%02d %s%s" % (status, r["n"], r["row"]["title"], span))
        lines += ["    FAIL: " + m for m in r["fails"]] + ["    WARN: " + m for m in r["warns"]]
    return "\n".join(lines)


def spans_build(words_path, tsv_path, out, min_s=SPAN_MIN_S, max_s=SPAN_MAX_S):
    """Locate the phrases and write the worksheet to `out` (refused in any git tree).
    Returns (results, report text, written path or None)."""
    problem = paths.out_problem(out) or paths.source_problem([out], [words_path, tsv_path])
    if problem:
        raise paths.OutputRefused(problem)
    words = cutlist.load_words(words_path)
    results = locate(words, read_rows(tsv_path), min_s, max_s)
    text = worksheet(results)
    if text:
        paths.write_private(out, text)
    return results, report(results), out if text else None


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------

def add_arguments(p):
    sub = p.add_subparsers(dest="step", required=True)
    a = sub.add_parser("plan", help="beat-aligned cuts, transitions, punch-ins, music: reel.json")
    a.add_argument("manifest", help="a cut manifest with words (run wordsnap first)")
    a.add_argument("--music", required=True, help="the music file (any format ffmpeg reads)")
    a.add_argument("--beats", required=True, help="its beats.json from rpresolve.beats")
    a.add_argument("--out", required=True, help="folder for reel.json and reel-plan.tsv, "
                                                "outside any git tree")
    a.add_argument("--max-s", type=float, default=DEFAULT_MAX_S,
                   help=f"longest reel in seconds (default {DEFAULT_MAX_S:g})")
    a.add_argument("--transition", default="cut", help="cut (default) or dissolve:N frames")
    a.add_argument("--punch", help="alternating scales by span, such as 1.0,1.2 (default none)")
    a.add_argument("--cutout", default="", help="span numbers to mark cutout: true, such as 2,5")
    a.add_argument("--downbeat-offset", type=int, default=0,
                   help=f"which beat of the map is a downbeat (0 to {BEATS_PER_BAR - 1})")
    a.add_argument("--music-in", type=float, default=0.0, help="seconds into the music at record 0")
    a.add_argument("--clip", help="the manifest clip to plan (needed when it holds several)")
    a.add_argument("--fps", help="frame rate (default: the manifest's)")
    b = sub.add_parser("preview", help="reel.json as a 1080x1920 H.264 file through ffmpeg")
    b.add_argument("reel", help="reel.json from plan")
    b.add_argument("--out", required=True, help="the .mp4 to write, outside any git tree")
    b.add_argument("--lufs", type=float, default=DEFAULT_LUFS,
                   help=f"loudness target (default {DEFAULT_LUFS:g}; -16 for LinkedIn)")
    b.add_argument("--crf", type=int, default=18)
    b.add_argument("--clip", help="the manifest clip (needed when it holds several)")
    c = sub.add_parser("duck", help="the bed as a stem ducked under the dialogue, for the timeline")
    c.add_argument("reel", help="reel.json from plan")
    c.add_argument("--out", required=True, help="folder for the stem and reel-ducked.json, outside "
                                                "any git tree")
    c.add_argument("--depth", type=float, default=DUCK_DB, help=f"dB (default {DUCK_DB:g})")
    c.add_argument("--clip", help="the manifest clip (needed when it holds several)")


def run(args):
    try:
        if args.step == "plan":
            if os.path.realpath(args.manifest) == os.path.realpath(os.path.join(args.out, "reel.json")):
                raise ReelError(f"{args.manifest} is the plan's own output; give another --out")
            manifest = cutlist.load_manifest(args.manifest)
            beats = load_beats(args.beats)
            if not os.path.isfile(args.music):
                raise ReelError(f"{args.music} is not a file")
            cut = [int(x) for x in args.cutout.split(",") if x.strip()] if args.cutout else []
            reel, rows, warnings = plan(manifest, args.music, beats, args.out, max_s=args.max_s,
                                        transition=args.transition, punch=args.punch, cutout=cut,
                                        downbeat_offset=args.downbeat_offset,
                                        music_in=args.music_in, clip=args.clip, fps=args.fps)
            path = write_plan(reel, rows, args.out)
            for w in warnings:
                print(f"warning: {w}", file=sys.stderr)
            r = reel["reel"]
            print(f"reel: {len(rows)} span(s), {r['seconds']} s at {r['tempo']} BPM, every cut on a "
                  f"beat, {sum(1 for x in rows if x['transition'] != 'cut')} dissolve(s) -> {path}")
            return 0
        with open(args.reel, encoding="utf-8") as fh:
            reel = json.load(fh)
        cutlist.validate_manifest(reel, allow_no_speech=True)
        if args.step == "duck":
            print(f"duck: {args.depth:g} dB -> {duck(reel, args.out, args.depth, args.clip)}")
            return 0
        seconds = preview(reel, args.out, lufs=args.lufs, crf=args.crf, clip=args.clip)
        print(f"preview: {seconds:.3f} s, {W}x{H} -> {args.out}")
        return 0
    # ReelError, CutlistError, InterchangeError, OutputRefused; RuntimeError from duckplan's tools
    except (OSError, ValueError, RuntimeError) as e:
        print(f"reel: {e}", file=sys.stderr)
        return 2


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m rpresolve.reel",
                                description=__doc__.split("\n\n")[0])
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
