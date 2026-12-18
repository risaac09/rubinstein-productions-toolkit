"""
rpresolve.trimreview: where an edit could be tightened, as a list to
review. Long silences come from the source audio, filler words and
repeats from the mlx_whisper word JSON (cutlist.load_words), and the rows
go to a TSV and, through workflows.trim_review_markers, onto an [auto]
timeline as markers. Nothing is cut, rippled or deleted, here or
downstream: the list proposes and a person trims. Stdlib only; numpy, when
present, only makes the silence envelope faster.

Kinds, colours (markers) and suggestions:
    silence    Blue    a run of 10 ms windows below the threshold at least
                       min_silence_s long (cutlist.silences): cut-candidate
                       from CUT_S, tighten from TIGHTEN_S, keep below
    filler     Yellow  um, uh, erm, er (high), hmm, mm, mhm, ah (medium):
                       cut-candidate; a take's opening "okay, so" (a leading
                       run of okay, ok and so holding an okay or ok, starting
                       in the first OPENING_S seconds) is one high row:
                       cut-candidate; with soft=True also "like", "you
                       know" and "I mean" (low): keep
    repeat     Purple  a word or two said again back to back ("I I", "we
                       were we were"): tighten; an emphatic double ("very
                       very", "no no") is low and keep
    asr-loop   Red     a phrase Whisper wrote three times or more
                       (cutlist.repetition_loops): the transcript is wrong
                       there, so keep, re-transcribe, and read nothing into
                       the other rows inside it
    non-speech Rose    a span the transcript guard withheld (singing, music,
                       a hallucination): the text is a [label], so there are
                       no words to review there; keep, and look at it before
                       it goes anywhere. Never carries words

Confidence of a silence: high when no word's midpoint falls inside it,
medium when one does (Whisper heard something quiet there) or when there
are no words to compare. Whisper's word times drift by about 0.2 s and it
leaves out many fillers, so a row says where to look; the cut itself is
made on the waveform, and a filler Whisper did not write is not listed.

Times: over a whole source, rows are in source seconds. Over a cut
manifest, each row names its clip and span, start and end are seconds on
that clip's timeline (spans laid end to end at the manifest's fps, as cut
builds them), and source_start and source_end keep the source time.

North register: the TSV is a new human-fed surface, fed once per episode
by the cut run. Its kill criterion is six unfed weeks: if six weeks pass
with no TSV read or acted on, it retires to markers only, with a one-line
note in resolve-template-spec.md.
"""

from fractions import Fraction
import math
import os
import re
from bisect import bisect_left

from . import cutlist

SILENCE_DB = cutlist.SILENCE_DB
AUTO_MARGIN_DB = 10.0         # "auto": the quietest tenth of the windows plus this
AUTO_RANGE_DB = (-70.0, -30.0)
MIN_SILENCE_S = 0.8
TIGHTEN_S = 1.2
CUT_S = 2.5
DECODE_TIMEOUT_S = 900
ENVELOPE_BLOCK = 30000        # 10 ms windows per block: five minutes

# Editorial pacing profiles. Default (profile=None) preserves MIN_SILENCE_S / TIGHTEN_S / CUT_S
# for backward compatibility. facilitated_doc protects co-regulatory and thinking silences under
# 6.0 s so routine pauses are never proposed as trims; social_reel applies the tighter thresholds.
PROFILES = {
    "facilitated_doc": {"min_silence_s": 6.0, "tighten_s": 8.0, "cut_s": 12.0},
    "social_reel": {"min_silence_s": MIN_SILENCE_S, "tighten_s": TIGHTEN_S, "cut_s": CUT_S},
}
HOLD_SILENCE_PREFIX = "story:hold-silence"

FILLERS = {"um": "high", "umm": "high", "uh": "high", "uhh": "high", "uhm": "high",
           "erm": "high", "er": "high", "hmm": "medium", "hm": "medium", "mm": "medium",
           "mhm": "medium", "ah": "medium"}
SOFT_SINGLE = {"like"}
SOFT_PAIRS = {("you", "know"), ("i", "mean")}
EMPHATIC = {"very", "really", "so", "no", "yes", "yeah", "go", "ha", "bye", "okay", "ok",
            "hey", "wow", "right", "much", "many", "more"}
# A talking-head take that opens on "okay, so" (a speaker settling in before the point):
# the leading run of these words is a filler row, cut-candidate, when it holds an okay or
# ok and starts within OPENING_S of the source's start. Anywhere else they stay emphatic.
OPENERS = {"okay", "ok", "so"}
OPENING_S = 10.0

KEEP, TIGHTEN, CUT = "keep", "tighten", "cut-candidate"
SILENCE, FILLER, REPEAT, LOOP = "silence", "filler", "repeat", "asr-loop"
NONSPEECH = "non-speech"
KINDS = (SILENCE, FILLER, REPEAT, LOOP, NONSPEECH)
COLORS = {SILENCE: "Blue", FILLER: "Yellow", REPEAT: "Purple", LOOP: "Red", NONSPEECH: "Rose"}
COLUMNS = ("start", "end", "kind", "text", "confidence", "suggestion",
           "clip", "span", "source_start", "source_end")
V2_COLUMNS = COLUMNS + ("source",)  # a version 2 manifest's review says which source a row is in


def resolve_profile(profile=None, min_silence_s=None, tighten_s=None, cut_s=None):
    """Return (min_silence_s, tighten_s, cut_s) for `profile`, with explicit numeric
    arguments overriding the profile's values. profile=None keeps legacy defaults."""
    if profile is not None:
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r}; choose from {', '.join(sorted(PROFILES))}")
        base = PROFILES[profile]
    else:
        base = {"min_silence_s": MIN_SILENCE_S, "tighten_s": TIGHTEN_S, "cut_s": CUT_S}
    return (
        base["min_silence_s"] if min_silence_s is None else float(min_silence_s),
        base["tighten_s"] if tighten_s is None else float(tighten_s),
        base["cut_s"] if cut_s is None else float(cut_s),
    )


def _parse_fps(val):
    if val is None or isinstance(val, bool):
        raise ValueError("marker frame conversion requires a positive fps")
    if isinstance(val, (int, float)):
        rate = float(val)
    else:
        rate = float(Fraction(str(val).strip()))
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"invalid fps {val!r}")
    return rate


def _is_hold_silence_name(name):
    if not isinstance(name, str):
        return False
    low = name.strip().lower()
    if low == HOLD_SILENCE_PREFIX:
        return True
    return low.startswith(HOLD_SILENCE_PREFIX) and not low[len(HOLD_SILENCE_PREFIX)].isalnum()


def load_hold_markers(path, fps=None):
    """Read `story:hold-silence` spans from a cue-marker-sync markers.tsv file as
    [(start_s, end_s), ...]."""
    spans = []
    with open(path, encoding="utf-8") as fh:
        lines = [ln.rstrip("\r\n") for ln in fh if ln.strip()]
    if not lines:
        return spans
    header = lines[0].split("\t")
    for lineno, line in enumerate(lines[1:], 2):
        parts = line.split("\t")
        row = dict(zip(header, parts))
        if not _is_hold_silence_name(row.get("name", "")):
            continue
        if "start" in row and row["start"] != "":
            s = float(row["start"])
            e = float(row["end"]) if row.get("end", "") != "" else s
            spans.append((s, e))
            continue
        if "frame" not in row or row["frame"] == "":
            raise ValueError(f"{path}:{lineno}: hold-silence marker missing frame or start")
        rate = _parse_fps(row.get("fps") or fps)
        frame = float(row["frame"])
        dur_frames = float(row["duration_frames"]) if row.get("duration_frames", "") != "" else 1.0
        spans.append((frame / rate, (frame + max(0.0, dur_frames)) / rate))
    return spans


def extract_hold_spans(markers=None, hold_spans=None, fps=None):
    """Normalize `hold_spans` (seconds pairs/dicts) and `markers` (markers.tsv path or
    iterable of marker dicts) into a list of (start_s, end_s) tuples for
    `story:hold-silence` protection."""
    out = []
    for sp in hold_spans or ():
        if isinstance(sp, dict):
            s = float(sp["start"])
            e = float(sp["end"]) if sp.get("end") is not None else s + float(sp.get("duration") or 0.0)
        else:
            s, e = float(sp[0]), float(sp[1])
        out.append((s, e))
    if markers is None:
        return out
    if isinstance(markers, (str, os.PathLike)):
        out.extend(load_hold_markers(markers, fps=fps))
        return out
    for m in markers:
        if not isinstance(m, dict) or not _is_hold_silence_name(m.get("name", "")):
            continue
        if m.get("start") is not None:
            s = float(m["start"])
            e = float(m["end"]) if m.get("end") is not None else s + float(m.get("duration") or 0.0)
            out.append((s, e))
        elif m.get("frame") is not None:
            rate = _parse_fps(m.get("fps") if m.get("fps") is not None else fps)
            frame = float(m["frame"])
            dur_raw = m.get("duration_frames")
            if dur_raw is None:
                dur_raw = m.get("duration", 1)
            dur_frames = float(dur_raw)
            out.append((frame / rate, (frame + max(0.0, dur_frames)) / rate))
    return out


def _overlaps_hold(s, e, spans):
    for hs, he in spans:
        if he > hs:
            if s < he and e > hs:
                return True
        else:
            if s <= hs <= e:
                return True
    return False


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def envelope(source, t0, t1=None, ffmpeg=None):
    """[(time, dBFS)] per 10 ms of source[t0:t1] (t1 None: to the end), as
    cutlist.envelope computes it. With numpy the windows are computed a
    block at a time, so an hour of audio never sits in memory as floats;
    without it, cutlist's own loop runs (slower: tens of seconds an hour)."""
    try:
        import numpy as np
    except ImportError:
        return cutlist.envelope(source, t0, t1, ffmpeg, timeout=DECODE_TIMEOUT_S)
    t0 = max(0.0, t0)
    raw = cutlist.decode_pcm(source, t0, t1, ffmpeg, timeout=DECODE_TIMEOUT_S)
    x = np.frombuffer(raw, dtype="<i2")
    hop = int(cutlist.AUDIO_RATE * cutlist.HOP_S)
    n = len(x) // hop
    out = []
    for b0 in range(0, n, ENVELOPE_BLOCK):
        b1 = min(n, b0 + ENVELOPE_BLOCK)
        block = x[b0 * hop:b1 * hop].reshape(b1 - b0, hop).astype(np.float64)
        db = 20 * np.log10(np.sqrt((block * block).mean(axis=1)) / 32768.0 + 1e-9)
        out += [(t0 + (b0 + i) * cutlist.HOP_S, float(v)) for i, v in enumerate(db)]
    return out


def threshold(env, silence_db=SILENCE_DB):
    """The silence threshold in dBFS: a number as given, or "auto": the
    10th percentile of the windows plus AUTO_MARGIN_DB, kept within
    AUTO_RANGE_DB."""
    if silence_db != "auto":
        return float(silence_db)
    if not env:
        return SILENCE_DB
    dbs = sorted(d for _, d in env)
    floor = dbs[int(0.1 * (len(dbs) - 1))]
    return round(min(max(floor + AUTO_MARGIN_DB, AUTO_RANGE_DB[0]), AUTO_RANGE_DB[1]), 1)


# ---------------------------------------------------------------------------
# Rows over one range of the source (source seconds)
# ---------------------------------------------------------------------------

def _row(start, end, kind, text, confidence, suggestion):
    return {"start": round(start, 3), "end": round(end, 3), "kind": kind, "text": text,
            "confidence": confidence, "suggestion": suggestion}


class WordIndex:
    """Words indexed once, so a row's range is a bisect, not a scan of every word.
    Answers come back in the words' own order, as the list comprehensions did."""

    def __init__(self, words):
        self.words = words
        self.blocks = cutlist.blocks_of(words)   # the withheld spans travel with the index
        # a word with a null or NaN time never fell in a range under the old scans: leave it out
        ok = [i for i, w in enumerate(words) if all(
            isinstance(w.get(k), (int, float)) and math.isfinite(w[k]) for k in ("start", "end"))]
        self._mid = sorted((cutlist.midpoint(words[i]), i) for i in ok)
        self._start = sorted((words[i]["start"], i) for i in ok)

    def midpoint_in(self, a, b=None):
        """Words whose midpoint falls in [a, b); b None is no upper bound."""
        lo = bisect_left(self._mid, (a, -1))
        hi = len(self._mid) if b is None else bisect_left(self._mid, (b, -1))
        return [self.words[i] for i in sorted(i for _, i in self._mid[lo:hi])]

    def contained(self, a, b):
        """Words with start >= a and end <= b."""
        lo = bisect_left(self._start, (a, -1))
        hi = bisect_left(self._start, (b, len(self.words) + 1))  # a start of exactly b still fits
        return [self.words[i] for i in sorted(i for _, i in self._start[lo:hi])
                if self.words[i]["end"] <= b]


def silence_rows(env, words, a, b, thr, min_s=MIN_SILENCE_S, tighten_s=TIGHTEN_S, cut_s=CUT_S,
                 hold_spans=None):
    """Silence rows in [a, b) from an envelope already computed over it.
    Any silence overlapping `hold_spans` (for example `story:hold-silence` markers)
    is protected and never proposed."""
    rows = []
    idx = None
    holds = list(hold_spans) if hold_spans else ()
    for s, e in cutlist.silences(env, thr, min_s):
        s, e = max(s, a), min(e, b)
        if e - s < min_s - 1e-9:
            continue
        if holds and _overlaps_hold(s, e, holds):
            continue
        length = e - s
        where = ("at the head of the range; " if s <= a + cutlist.HOP_S else
                 "at the tail of the range; " if e >= b - cutlist.HOP_S else "")
        if words is not None and idx is None:
            idx = WordIndex(words)
        heard = idx.midpoint_in(s, e) if words is not None else []
        if words is None:
            conf, note = "medium", "no words to compare"
        elif heard:
            conf, note = "medium", "Whisper heard: " + " ".join(w["word"].strip()
                                                                for w in heard[:6])
        else:
            conf, note = "high", ""
        sug = CUT if length >= cut_s else TIGHTEN if length >= tighten_s else KEEP
        rows.append(_row(s, e, SILENCE, f"{where}{length:.2f} s below {thr:g} dBFS" +
                         (f"; {note}" if note else ""), conf, sug))
    return rows


def _tok(w):
    t = cutlist.tokens(w["word"])
    return t[0] if t else ""


def filler_rows(words, soft=False):
    """Filler rows from the words (source seconds)."""
    rows = []
    toks = [_tok(w) for w in words]
    i = 0
    while i < len(words):
        t = toks[i]
        whole = cutlist.tokens(words[i]["word"])
        if t in FILLERS and len(whole) == 1:
            rows.append(_row(words[i]["start"], words[i]["end"], FILLER, words[i]["word"].strip(),
                             FILLERS[t], CUT))
        elif soft and i + 1 < len(words) and (t, toks[i + 1]) in SOFT_PAIRS:
            rows.append(_row(words[i]["start"], words[i + 1]["end"], FILLER,
                             f"{words[i]['word'].strip()} {words[i + 1]['word'].strip()}",
                             "low", KEEP))
            i += 2
            continue
        elif soft and t in SOFT_SINGLE and len(whole) == 1:
            rows.append(_row(words[i]["start"], words[i]["end"], FILLER, words[i]["word"].strip(),
                             "low", KEEP))
        i += 1
    return rows


def opening_rows(index):
    """The take's opening "okay, so" as one filler row (source seconds), or [].
    index is a WordIndex of every word of the source; leading hard fillers
    (um, uh) are passed over, as they carry rows of their own."""
    first = [index.words[i] for _, i in index._start[:12]]
    run = []
    for w in first:
        whole = cutlist.tokens(w["word"])
        if not run and len(whole) == 1 and whole[0] in FILLERS:
            continue
        if whole and all(t in OPENERS for t in whole):
            run.append(w)
            continue
        break
    if not run or run[0]["start"] > OPENING_S or not any(
            t in ("okay", "ok") for w in run for t in cutlist.tokens(w["word"])):
        return []
    text = " ".join(w["word"].strip() for w in run)
    return [_row(run[0]["start"], run[-1]["end"], FILLER, f"{text} (opening)", "high", CUT)]


def _overlaps(a, b, spans):
    return any(a < e and b > s for s, e in spans)


def repeat_rows(words):
    """(repeat rows, asr-loop rows) from the words (source seconds)."""
    idx = None
    loops = [_row(s, e, LOOP, f"Whisper repeats \"{phrase} ...\"; re-transcribe before trusting "
                  "this stretch", "high", KEEP)
             for s, e, phrase in cutlist.repetition_loops(words)]
    taken = [(r["start"], r["end"]) for r in loops]
    rows = []
    for n in (1, 2):
        for s, e, phrase in cutlist.repetition_loops(words, n=n, repeats=2):
            first = phrase.split()[0] if phrase else ""
            if _overlaps(s, e, taken) or (n == 1 and first in FILLERS):
                continue
            idx = idx or WordIndex(words)
            said = " ".join(w["word"].strip() for w in idx.contained(s, e))
            emphatic = n == 1 and first in EMPHATIC
            rows.append(_row(s, e, REPEAT, said or phrase, "low" if emphatic else "medium",
                             KEEP if emphatic else TIGHTEN))
            taken.append((s, e))
    return rows, loops


def nonspeech_rows(blocks, a, b):
    """One row per withheld span that overlaps [a, b): the label and the
    kind, never the words (there are none)."""
    rows = []
    for blk in blocks:
        s, e = max(blk["start"], a), min(blk["end"], b if b is not None else blk["end"])
        if e <= s:
            continue
        rows.append(_row(s, e, NONSPEECH, f"{blk['label'] or '[inaudible]'} withheld as "
                         f"{blk['kind']}", "high", KEEP))
    return rows


def review_range(source, words, a, b=None, audio=True, silence_db=SILENCE_DB,
                 min_silence_s=None, tighten_s=None, cut_s=None, soft=False,
                 ffmpeg=None, env=None, profile=None, hold_spans=None, markers=None, fps=None):
    """Rows for source[a:b] in source seconds, sorted by start. words is
    every word of the source (or None for audio only); the ones whose
    midpoint falls in [a, b) count; a WordIndex of them saves re-sorting per
    range. `profile` selects an editorial pacing profile (`facilitated_doc` or
    `social_reel`); `hold_spans` / `markers` protect pauses overlapping
    `story:hold-silence` spans. Returns (rows, threshold used)."""
    min_s, tig_s, c_s = resolve_profile(profile, min_silence_s, tighten_s, cut_s)
    holds = extract_hold_spans(markers=markers, hold_spans=hold_spans, fps=fps)
    inside, opening = None, []
    blocks = cutlist.blocks_of(words) if words is not None else []
    if words is not None:
        index = words if isinstance(words, WordIndex) else WordIndex(words)
        inside = index.midpoint_in(a, b)
        opening = [r for r in opening_rows(index)
                   if a <= (r["start"] + r["end"]) / 2 and (b is None or (r["start"] + r["end"]) / 2 < b)]
    rows, thr = [], None
    if audio:
        env = env if env is not None else envelope(source, a, b, ffmpeg)
        thr = threshold(env, silence_db)
        end = b if b is not None else (env[-1][0] + cutlist.HOP_S if env else a)
        rows += silence_rows(env, inside, a, end, thr, min_s, tig_s, c_s, hold_spans=holds)
    if inside:
        rows += filler_rows(inside, soft) + opening
        reps, loops = repeat_rows(inside)
        loop_spans = [(r["start"], r["end"]) for r in loops]
        rows += loops + reps
        rows = [r for r in rows if r["kind"] in (LOOP, SILENCE)
                or not _overlaps(r["start"], r["end"], loop_spans)]
    rows += nonspeech_rows(blocks, a, b)
    order = {k: i for i, k in enumerate(KINDS)}
    rows.sort(key=lambda r: (r["start"], order[r["kind"]]))
    return rows, thr


# ---------------------------------------------------------------------------
# A whole source, or a cut manifest
# ---------------------------------------------------------------------------

def review_source(source, words=None, ranges=None, **opts):
    """Rows over the whole source, or over `ranges` [(a, b)] of it, in
    source seconds with source_start and source_end filled in. Returns
    {rows, thresholds}."""
    rows, thresholds = [], []
    if words is not None:
        words = WordIndex(words)
    for a, b in ranges or [(0.0, None)]:
        got, thr = review_range(source, words, a, b, **opts)
        thresholds.append(thr)
        for r in got:
            rows.append({**r, "clip": "", "span": "", "source_start": r["start"],
                         "source_end": r["end"]})
    return {"rows": rows, "thresholds": thresholds}


def review_manifest(manifest, words=None, **opts):
    """Rows per clip and span of a cut manifest (cutlist.load_manifest):
    start and end on the clip's timeline, source_start and source_end in
    the source. Timeline `markers` / `hold_spans` are mapped onto each span.
    Returns {rows, thresholds}."""
    fps = manifest["fps"]
    v2 = cutlist.version(manifest) == 2
    base_opts = dict(opts)
    tl_holds = extract_hold_spans(
        markers=base_opts.pop("markers", None),
        hold_spans=base_opts.pop("hold_spans", None),
        fps=base_opts.pop("fps", None) or fps,
    )
    rows, thresholds, loaded = [], [], {}
    for clip in manifest["clips"]:
        offset = 0.0
        for i, s in enumerate(clip["spans"], 1):
            src = cutlist.source_for(manifest, s)
            if src["id"] not in loaded:  # words given replace every source's own
                loaded[src["id"]] = WordIndex(words if words is not None
                                              else cutlist.load_words(src["words"]))
            a = cutlist.frame(s["in"], fps) / float(fps)
            b = cutlist.frame(s["out"], fps) / float(fps)
            call_opts = dict(base_opts)
            if tl_holds:
                call_opts["hold_spans"] = [(hs - offset + a, he - offset + a) for hs, he in tl_holds]
            got, thr = review_range(src["path"], loaded[src["id"]], a, b, **call_opts)
            thresholds.append(thr)
            for r in got:
                rows.append({**r, "start": round(offset + r["start"] - a, 3),
                             "end": round(offset + r["end"] - a, 3), "clip": clip["name"],
                             "span": i, "source_start": r["start"], "source_end": r["end"],
                             **({"source": src["id"]} if v2 else {})})
            offset += cutlist.frames(s, fps) / float(fps)
    return {"rows": rows, "thresholds": thresholds}


def is_manifest(path):
    """True when path reads as a cut manifest (JSON with clips and a
    source_path, or sources for version 2)."""
    if not path.lower().endswith(".json"):
        return False
    import json
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and "clips" in doc and ("source_path" in doc or "sources" in doc)


def counts(rows):
    """{kind: n} and {suggestion: n} over rows."""
    by_kind = {k: 0 for k in KINDS}
    by_sug = {KEEP: 0, TIGHTEN: 0, CUT: 0}
    for r in rows:
        by_kind[r["kind"]] += 1
        by_sug[r["suggestion"]] += 1
    return {"kind": by_kind, "suggestion": by_sug}


def summary(rows):
    c = counts(rows)
    return (f"trim-review: {len(rows)} row(s): " +
            ", ".join(f"{n} {k}" for k, n in c["kind"].items()) + "; suggestions " +
            ", ".join(f"{n} {k}" for k, n in c["suggestion"].items()) +
            ". Nothing is cut: the rows are proposals.")


def tsv(rows):
    """Rows as the review TSV: COLUMNS (V2_COLUMNS when the rows name a
    source), one row per line."""
    cols = V2_COLUMNS if any("source" in r for r in rows) else COLUMNS
    def cell(v):
        return re.sub(r"[\t\r\n]+", " ", "" if v is None else str(v))
    lines = ["\t".join(cols)]
    lines += ["\t".join(cell(r.get(k, "")) for k in cols) for r in rows]
    return "\n".join(lines) + "\n"
