"""
rpresolve.cutlist: the offline half of the edit tools. A cut manifest, the
checks every cut must pass, and select proposals. Stdlib only; nothing here
touches Resolve (cut.py does that).

A manifest is JSON:
    {"version": 1,
     "source_path": "/abs/source.mp4", "source_sha256": "...", "fps": 25,
     "words": "/abs/source.words.json",        mlx_whisper word-level JSON
     "approved_text": "/abs/essay.md",         what every clip may say
     "clips": [{"name": "twenty_60",
                "spans": [{"in": 2125.9, "out": 2176.9,
                           "end_words": "...", "source_text": "..."}],
                "reframe": {"face_x": 270}}]}
Version 2 ("version": 2; see manifest.md) names a list of "sources" instead
of source_path/source_sha256/words/approved_text, lets a span name its
"source" and play in any order, and lets a source have no approved text. A
manifest with no "version", or 1, is read exactly as before. Tools reach the
source through sources(m) and source_for(m, span), never m["source_path"].

in and out are seconds in the source. A span keeps source time [in, out):
the out-point is where the next frame would start, so a cut covers
round(out * fps) - round(in * fps) frames.

Footage with no spoken words (a performance, a landscape) has no words to
check and no approved text. Mark its manifest "speech": false and it needs
only source_path and clips; reframe_plan reads such a manifest (and nothing
else does: cut, endcheck and selects refuse it, since they check words).

The words JSON is the one ASR source of truth: end_words and source_text
are read from it, and endcheck checks every out-point against it. It is read
through rpresolve.guard: text Whisper wrote for singing, music or wind is
withheld (a [label], no words), so no span's words, end_words or source_text
can be lyrics, and endcheck and selects refuse a span that overlaps what was
withheld.

Word timestamps say which words a span holds; they cannot place a cut.
Whisper's word boundaries drift by a couple of tenths of a second and often
touch (one word "ends" exactly where the next "starts"), so on Ep 002 the
word times put the "20%" out-point after "very quiet" while the audio shows
it in the middle of "being". So a word belongs to a span by its midpoint,
and the cut itself is checked against the audio.

Checks (endcheck):
    - end word: the last word whose midpoint falls before the out-point
      equals the end of end_words (case and punctuation ignored)
    - clean cut: the out-point sits in a silence of the source audio (every
      10 ms window below SILENCE_DB) at least MIN_SILENCE_S long, and at
      least EDGE_S from either edge of it; the check proposes the nearest
      clean out-point after the end word when it fails
    - approved text: the span's claim-bearing words sit inside the approved
      text (pass / review / fail; see PASS_COVERAGE and friends)
"""

import array
import ast
import bisect
import copy
import csv
import difflib
import hashlib
import json
import math
import os
import re
import subprocess

FFMPEG = os.environ.get("RPRESOLVE_FFMPEG", "/opt/homebrew/bin/ffmpeg")
AUDIO_RATE = 16000
HOP_S = 0.010
SILENCE_DB = -45.0
MIN_SILENCE_S = 0.030
EDGE_S = 0.010
SEARCH_S = 1.5
SEEK_PREROLL_S = 1.0  # decode_pcm decodes this much before t0 rather than seek to it
# The approved-text gate has three verdicts, calibrated on Ep 002 (approved
# spans score 0.63-0.89 on content words, the lines the essay check dropped
# 0.00-0.33): fail below FAIL_COVERAGE or at a missing run of FAIL_RUN words;
# review below PASS_COVERAGE or at a missing run of REVIEW_RUN; pass otherwise.
# An essay is an edit of the speech, so review means a person reads the
# missing phrase; only fail blocks a cut.
PASS_COVERAGE = 0.80
FAIL_COVERAGE = 0.50
REVIEW_RUN = 3
FAIL_RUN = 6
# Words that carry no claim of their own: fillers, and the function words an
# edited essay freely swaps ("as if" for "like"). Dropped before the check.
FILLERS = {"um", "uh", "erm", "hmm", "mm", "mhm", "ah", "like", "know", "mean", "kind",
           "sort", "just", "really", "actually", "basically", "literally", "yeah", "okay", "ok",
           "right", "so", "well", "oh"}
STOPWORDS = {"a", "an", "the", "and", "or", "but", "if", "as", "of", "to", "in", "on", "at", "by",
             "for", "with", "from", "into", "about", "than", "then", "that", "this", "these",
             "those", "it", "it's", "its", "is", "are", "was", "were", "be", "been", "being",
             "am", "i", "i'm", "me", "my", "we", "we're", "our", "you", "you're", "your", "he",
             "she", "they", "they're", "them", "their", "there", "here", "what", "which", "who",
             "how", "when", "where", "why", "do", "does", "did", "have", "has", "had", "can",
             "could", "would", "should", "will", "not", "no", "yes", "all", "some", "any", "also",
             "very", "too", "more", "most", "much", "many", "one", "because", "whereas", "while",
             "now", "still", "even", "up", "out", "down", "over", "again", "that's", "there's",
             "don't", "didn't", "can't", "isn't", "i've", "i'd", "i'll", "let's", "get", "got"}

_WORD = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")


class CutlistError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def tokens(text):
    """Lower-case word tokens with curly quotes straightened and other
    punctuation dropped: "It's 20%." -> ["it's", "20"]."""
    text = (text or "").lower().replace("’", "'").replace("‘", "'")
    return _WORD.findall(text)


def stem(tok):
    """Fold simple English inflections so an edit's "kept" still meets the
    spoken "keeping": a crude suffix strip, not a lemmatizer."""
    for suf in ("ingly", "ing", "edly", "ed", "ly", "es", "s"):
        if len(tok) > len(suf) + 2 and tok.endswith(suf):
            return tok[: -len(suf)]
    return tok


def content_tokens(text):
    """Claim-bearing tokens of a text: '%' read as 'percent', fillers and
    function words dropped, inflections folded."""
    text = (text or "").replace("%", " percent ")
    return [stem(t) for t in tokens(text) if t not in FILLERS and t not in STOPWORDS]


def strip_frontmatter(text):
    """Markdown without a leading YAML frontmatter block."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:]
    return text


def load_approved(path):
    with open(path, encoding="utf-8") as f:
        return content_tokens(strip_frontmatter(f.read()))


def approved_check(span_tokens, approved_tokens):
    """Whether a span's claim-bearing words sit inside the approved text.
    Both sides come from content_tokens. The span is anchored on its longest
    run shared with the approved text; the approved words within a window
    around that anchor (the span's length again on each side) form the local
    vocabulary. Returns {coverage, longest_unmatched_run, unmatched,
    verdict, ok}:
    coverage is the share of span words found in that vocabulary, and the
    unmatched run is the longest stretch of consecutive span words missing
    from it, which is how a line the essay never says shows up."""
    n = len(span_tokens)
    if n == 0:
        return {"coverage": 0.0, "longest_unmatched_run": 0, "unmatched": "",
                "verdict": "fail", "ok": False}
    sm = difflib.SequenceMatcher(None, span_tokens, approved_tokens, autojunk=False)
    anchor = sm.find_longest_match(0, n, 0, len(approved_tokens))
    lo = max(0, anchor.b - anchor.a - n)
    hi = min(len(approved_tokens), anchor.b + (n - anchor.a) + n)
    vocab = set(approved_tokens[lo:hi])
    matched = [t in vocab for t in span_tokens]
    coverage = sum(matched) / n
    run = best = best_end = 0
    for i, m in enumerate(matched):
        run = 0 if m else run + 1
        if run > best:
            best, best_end = run, i + 1
    unmatched = " ".join(span_tokens[best_end - best:best_end]) if best else ""
    if coverage < FAIL_COVERAGE or best >= FAIL_RUN:
        verdict = "fail"
    elif coverage < PASS_COVERAGE or best >= REVIEW_RUN:
        verdict = "review"
    else:
        verdict = "pass"
    return {"coverage": round(coverage, 3), "longest_unmatched_run": best,
            "unmatched": unmatched, "verdict": verdict, "ok": verdict != "fail"}


# ---------------------------------------------------------------------------
# Words (mlx_whisper word-level JSON)
# ---------------------------------------------------------------------------

class Words(list):
    """The spoken words of a transcript, [{start, end, word}], and what was
    withheld from it: `blocks`, [{start, end, kind, label}] for each segment
    guard took out (singing, music, hallucination, or a sung-leaning
    uncertain one), and `audio_checked`, whether singing was screened from
    the audio. The blocks travel with the list so a caller that only passes
    the words on still has them."""
    blocks = ()
    audio_checked = False


def load_words(path):
    """Words (a list of {start, end, word} in source-time order) from a
    Whisper JSON with word timestamps (segments[].words[]), read through
    rpresolve.guard: withheld segments carry no words, and Words.blocks
    says where they were."""
    from . import guard
    try:
        data, blocks, checked = guard.load(path)
    except guard.GuardError as e:
        raise CutlistError(str(e))
    words = Words()
    for seg in data.get("segments") or []:
        for w in seg.get("words") or []:
            text = (w.get("word") or w.get("text") or "").strip()
            if text and w.get("start") is not None and w.get("end") is not None:
                words.append({"start": float(w["start"]), "end": float(w["end"]), "word": text})
    words.blocks, words.audio_checked = blocks, checked
    if not words:
        why = (f"; {len(blocks)} segment(s) were withheld as singing, music or hallucination"
               if blocks else "")
        raise CutlistError(f"no word timestamps in {path} (transcribe with word timestamps){why}")
    words.sort(key=lambda w: (w["start"], w["end"]))
    return words


def blocks_of(words):
    """The withheld spans that came with a words list ([] for a plain list)."""
    return list(getattr(words, "blocks", ()) or ())


def overlaps_block(blocks, a, b):
    """The first withheld span overlapping [a, b), or None."""
    for blk in blocks:
        if blk["start"] < b and blk["end"] > a:
            return blk
    return None


def repetition_loops(words, n=3, repeats=3):
    """[(start, end, phrase)] where an n-word phrase repeats back to back at
    least `repeats` times: Whisper's hallucination loop. Spans overlapping
    one cannot be trusted to the words."""
    toks = [tokens(w["word"])[:1] or [""] for w in words]
    toks = [t[0] for t in toks]
    loops, i = [], 0
    while i + n * repeats <= len(toks):
        phrase = toks[i:i + n]
        k = 1
        while toks[i + k * n:i + (k + 1) * n] == phrase:
            k += 1
        if k >= repeats and any(phrase):
            end = i + k * n - 1
            loops.append((words[i]["start"], words[end]["end"], " ".join(phrase)))
            i = end + 1
        else:
            i += 1
    return loops


def midpoint(w):
    return (w["start"] + w["end"]) / 2


def words_between(words, a, b):
    """Words whose midpoint falls in [a, b)."""
    return [w for w in words if a <= midpoint(w) < b]


def span_text(words, a, b):
    return " ".join(w["word"] for w in words_between(words, a, b))


def end_words_for(words, out, count=3):
    """The last `count` words whose midpoint falls before `out`."""
    before = [w for w in words if midpoint(w) < out]
    return " ".join(w["word"] for w in before[-count:])


# ---------------------------------------------------------------------------
# Audio: where the silences are
# ---------------------------------------------------------------------------

def decode_pcm(source, t0, t1=None, ffmpeg=None, timeout=120, stream=0):
    """Mono 16 kHz signed 16-bit samples (bytes) of source[t0:t1]; t1 None
    reads to the end. stream is the audio-stream index, as 0:a:N in audioreport."""
    t0 = max(0.0, t0)
    # On ffmpeg 7+ an input seek on AAC, even to 0, decodes the audio up to one
    # 1024-sample packet early (23 ms at 44.1 kHz, 64 ms at 16 kHz). So the input
    # seek stops SEEK_PREROLL_S short (none for a read near the start) and the
    # rest is decoded and dropped by an output seek, which is exact.
    head = round(max(0.0, t0 - SEEK_PREROLL_S), 3)
    pre = round(t0 - head, 3)
    cmd = [ffmpeg or FFMPEG, "-v", "error"] + (["-ss", f"{head:.3f}"] if head > 0 else [])
    cmd += ["-i", "file:" + source] + (["-ss", f"{pre:.3f}"] if pre > 0 else [])
    cmd += ["-t", f"{t1 - t0:.3f}"] if t1 is not None else []
    cmd += ["-map", f"0:a:{stream}", "-vn", "-ac", "1", "-ar", str(AUDIO_RATE), "-f", "s16le", "-"]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CutlistError(f"ffmpeg timed out reading audio at {t0:.2f}s")
    if proc.returncode != 0:
        raise CutlistError(f"ffmpeg could not read audio at {t0:.2f}s: "
                           f"{proc.stderr.decode(errors='replace').strip()[-160:]}")
    return proc.stdout[:len(proc.stdout) // 2 * 2]


def envelope(source, t0, t1, ffmpeg=None, timeout=120, stream=0):
    """[(time, dBFS)] per 10 ms of mono 16 kHz audio from source[t0:t1]
    (t1 None: to the end)."""
    t0 = max(0.0, t0)
    samples = array.array("h")
    samples.frombytes(decode_pcm(source, t0, t1, ffmpeg, timeout, stream))
    hop = int(AUDIO_RATE * HOP_S)
    out = []
    for i in range(0, len(samples) - hop + 1, hop):
        chunk = samples[i:i + hop]
        rms = math.sqrt(sum(x * x for x in chunk) / hop) / 32768.0
        out.append((t0 + i / AUDIO_RATE, 20 * math.log10(rms + 1e-9)))
    return out


def silences(env, threshold=SILENCE_DB, min_len=MIN_SILENCE_S):
    """[(start, end)] runs of windows below threshold, at least min_len long."""
    runs, start = [], None
    for t, db in env + [(env[-1][0] + HOP_S if env else 0.0, 0.0)]:
        if db < threshold and start is None:
            start = t
        elif db >= threshold and start is not None:
            if t - start >= min_len - 1e-9:
                runs.append((round(start, 3), round(t, 3)))
            start = None
    return runs


def cut_is_clean(runs, out, edge=EDGE_S):
    """The silence run holding out, when out is at least `edge` from both
    of its ends; else None."""
    for a, b in runs:
        if a + edge - 1e-9 <= out <= b - edge + 1e-9:
            return (a, b)
    return None


# A cut that ends on one of these has run into the next sentence.
DANGLING = {"and", "so", "but", "or", "the", "a", "an", "because", "which", "to", "of",
            "like", "um", "uh"}


def words_before(words, t, count=3):
    return " ".join(w["word"] for w in [w for w in words if midpoint(w) < t][-count:])


def nearest_clean(words, env, out):
    """The clean cuts closest to `out` on each side: {"before": {t, ends},
    "after": {t, ends}}, each None when the window has none. A clean cut is
    the middle of a silence run long enough for EDGE_S on both sides."""
    near = {"before": None, "after": None}
    for a, b in silences(env):
        c = round((a + b) / 2, 3)
        if b - a < 2 * EDGE_S:
            continue
        side = "before" if c <= out else "after"
        best = near[side]
        if best is None or abs(c - out) < abs(best["t"] - out):
            near[side] = {"t": c, "ends": words_before(words, c)}
    return near


def end_check(words, out, end_words, env=None):
    """Check one out-point. words decide the end word (by midpoint); env,
    the audio envelope around out, decides whether the cut is clean. With
    env None only the word check runs and the result says so. Returns
    {ok, reason, last, silence, suggest}."""
    before = [w for w in words if midpoint(w) < out]
    last = before[-1] if before else None
    want = tokens(end_words)
    result = {"ok": False, "reason": "", "last": last, "silence": None, "suggest": None,
              "nearest": None, "dangling": None, "audio_checked": env is not None}
    if last and tokens(last["word"])[-1:] and tokens(last["word"])[-1] in DANGLING:
        result["dangling"] = last["word"]
    if not want:
        result["reason"] = "no end_words recorded"
        return result
    got = tokens(" ".join(w["word"] for w in before[-len(want):]))
    if got[-len(want):] != want:
        result["reason"] = (f"last words before the out-point are \"{' '.join(got)}\", "
                            f"expected \"{' '.join(want)}\"")
    if env is not None:
        runs = silences(env)
        result["silence"] = cut_is_clean(runs, out)
        result["nearest"] = nearest_clean(words, env, out)
        if result["silence"] is None and not result["reason"]:
            if env and env[0][0] - HOP_S <= out <= env[-1][0] + HOP_S:
                db = min((abs(t - out), d) for t, d in env)[1]
                result["reason"] = (f"out-point is not in a silence (audio {db:.0f} dBFS there); "
                                    "it would clip a word")
            else:
                result["reason"] = "no audio at the out-point"
        # Suggest the earliest silence in the window whose midpoint passes
        # the word rule itself: the words before it end in end_words.
        mids = [midpoint(w) for w in words]
        for a, b in runs:
            c = round((a + b) / 2, 3)
            k = bisect.bisect_left(mids, c)
            tail = tokens(" ".join(w["word"] for w in words[max(0, k - len(want) - 2):k]))
            if tail[-len(want):] == want:
                result["suggest"] = c
                break
    if result["dangling"] and not result["reason"]:
        result["reason"] = f"ends on \"{result['dangling']}\": the cut runs into the next sentence"
    result["ok"] = not result["reason"]
    return result


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


SOURCE_ID = re.compile(r"[a-z0-9_-]+")
SOURCE_KEYS = ("id", "path", "sha256", "words", "approved_text")
V1_SOURCE_KEYS = ("source_path", "source_sha256", "words", "approved_text")


def version(m):
    return m.get("version", 1)


def sources(m):
    """[{id, path, sha256, words, approved_text}] of a manifest of either
    version. A v1 manifest is one source with the id "main"."""
    if version(m) == 2:
        return [{k: s.get(k) for k in SOURCE_KEYS} for s in m["sources"]]
    return [{"id": "main", "path": m["source_path"], "sha256": m.get("source_sha256"),
             "words": m.get("words"), "approved_text": m.get("approved_text")}]


def source_for(m, span=None):
    """The source a span plays from (the only source when it names none)."""
    srcs = sources(m)
    want = (span or {}).get("source")
    if want is None:
        if len(srcs) != 1:
            raise CutlistError("a span of a manifest with several sources must name its source")
        return srcs[0]
    for s in srcs:
        if s["id"] == want:
            return s
    raise CutlistError(f"span names source {want!r}; the manifest has "
                       f"{', '.join(s['id'] for s in srcs)}")


def load_exclude(path):
    """The operator's exclude list: {path, takes, sha256, not_checked}. A JSON object whose
    `takes` is a list of strings; a file with no such list is refused, so a mis-keyed file
    never passes silently. `shots` is allowed and not checked here (not_checked says so)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        doc = json.loads(raw)
    except (OSError, ValueError) as e:
        raise CutlistError(f"cannot read the exclude list {path}: {e}")
    takes = doc.get("takes") if isinstance(doc, dict) else None
    if not isinstance(takes, list) or not all(isinstance(t, str) and t.strip() for t in takes):
        raise CutlistError(f"{path}: an exclude list is a JSON object with `takes`, a list of "
                           "non-empty strings")
    return {"path": path, "takes": takes, "sha256": hashlib.sha256(raw).hexdigest(),
            "not_checked": ("not checked here: shot ids belong to the planner's index"
                            if "shots" in doc else None)}


NO_EXCLUDE = "no exclude list given"


def exclude_report(ex):
    """What a build that found no excluded take carries: the list's path, takes and hash."""
    return {"path": ex["path"], "takes": ex["takes"], "sha256": ex["sha256"], "matches": [],
            "not_checked": ex["not_checked"]}


def exclude_note(report):
    """None when a list was checked, else the sentence saying nothing was."""
    return None if report else NO_EXCLUDE + ": nothing was checked for excluded takes"


def named_by(path, takes):
    """Takes naming a file: its stem, its basename or a path suffix, ignoring case."""
    full = str(path).replace("\\", "/").lower()
    base = full.rsplit("/", 1)[-1]
    bare = full.rsplit(".", 1)[0] if "." in base else full  # the path without its extension
    out = []
    for take in takes:
        t = take.replace("\\", "/").strip().lower()
        if t in (base.rsplit(".", 1)[0], base) or any(x == t or x.endswith("/" + t.lstrip("/")) for x in (full, bare)):
            out.append(take)
    return out


def exclude_matches(m, takes):
    """[(span index from 0, source path, take)] for every span of the manifest's first clip
    whose source a take names: its stem, its basename or a path suffix, ignoring case."""
    return [(i, path, take) for i, span in enumerate(m["clips"][0]["spans"])
            for path in [source_for(m, span)["path"]] for take in named_by(path, takes)]


def exclude_music_matches(m, takes):
    """[(music path, take)] when the manifest's music file is one a take names (same rule
    as exclude_matches); empty when there is no music."""
    music = m.get("music")
    path = music.get("path") if isinstance(music, dict) else None
    return [(path, take) for take in named_by(path, takes)] if path else []


def single_source(m, what="this tool"):
    """The one source of a manifest, or CutlistError saying that what reads
    one source only."""
    srcs = sources(m)
    if len(srcs) != 1:
        raise CutlistError(f"the manifest has {len(srcs)} sources; {what} reads one source "
                           "per manifest")
    return srcs[0]


def check_split_sources(spans, where=""):
    """CutlistError when a split edit (audio_lead, audio_tail) sits at a change
    of source: its sound would come from a file the neighbour does not play."""
    for i, s in enumerate(spans):
        for key, j in (("audio_lead", i - 1), ("audio_tail", i + 1)):
            if s.get(key) and 0 <= j < len(spans) and \
                    spans[j].get("source") != s.get("source"):
                raise CutlistError(f"{where}span {i + 1}: {key} at a change of source is not "
                                   "supported; the sound would come from two files. Cut on the "
                                   "picture there")


def load_manifest(path, allow_no_speech=False):
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    validate_manifest(m, allow_no_speech=allow_no_speech)
    return m


def _validate_v2(m, no_speech):
    for key in V1_SOURCE_KEYS:
        if key in m:
            raise CutlistError(f"a version 2 manifest names 'sources', not '{key}'")
    srcs = m.get("sources")
    if not isinstance(srcs, list) or not srcs:
        raise CutlistError("manifest has no 'sources'")
    ids = set()
    for s in srcs:
        sid = s.get("id")
        if not isinstance(sid, str) or not SOURCE_ID.fullmatch(sid) or sid in ids:
            raise CutlistError(f"source id missing, repeated or not [a-z0-9_-]+: {sid!r}")
        ids.add(sid)
        need = ("path",) if no_speech else ("path", "sha256", "words")
        for key in need:
            if not s.get(key):
                raise CutlistError(f"source {sid} has no '{key}'")
    if not no_speech and "fps" not in m:
        raise CutlistError("manifest has no 'fps'")
    return ids


def validate_manifest(m, allow_no_speech=False):
    ver = version(m)
    if ver not in (1, 2):
        raise CutlistError(f"manifest version {ver!r} is not one this tool reads (1 or 2)")
    no_speech = m.get("speech") is False
    if no_speech and not allow_no_speech:
        raise CutlistError('manifest is marked "speech": false (footage with no spoken words); '
                           "only reframe_plan reads such a manifest. This tool checks words, so it "
                           "needs words, approved_text and source_sha256")
    if "clips" not in m:
        raise CutlistError("manifest has no 'clips'")
    if ver == 2:
        ids = _validate_v2(m, no_speech)
    else:
        required = (("source_path",) if no_speech else
                    ("source_path", "source_sha256", "fps", "words", "approved_text"))
        for key in required:
            if key not in m:
                raise CutlistError(f"manifest has no '{key}'")
        ids = None
    names = set()
    for clip in m["clips"]:
        name = clip.get("name")
        if not name or name in names:
            raise CutlistError(f"clip name missing or repeated: {name!r}")
        names.add(name)
        prev_out = None
        for s in clip.get("spans") or []:
            if not (isinstance(s.get("in"), (int, float)) and isinstance(s.get("out"), (int, float))):
                raise CutlistError(f"{name}: span without numeric in/out: {s}")
            if s["out"] <= s["in"]:
                raise CutlistError(f"{name}: span ends before it starts: {s['in']}-{s['out']}")
            if ver == 1:
                if prev_out is not None and s["in"] < prev_out:
                    raise CutlistError(f"{name}: spans overlap or run backwards at {s['in']}")
                prev_out = s["out"]
            else:
                src = s.get("source")
                if src is None and len(ids) != 1 or src is not None and src not in ids:
                    raise CutlistError(f"{name}: span at {s['in']} names source {src!r}; "
                                       f"sources are {', '.join(sorted(ids))}")
        if ver == 2:
            _check_reuse(name, clip.get("spans") or [], next(iter(ids)) if len(ids) == 1 else None)
        if not clip.get("spans"):
            raise CutlistError(f"{name}: no spans")
    _validate_cutaways(m)
    return m


CUTAWAY_KEYS = ("path", "in", "out", "frame")


def _validate_cutaways(m):
    """`cutaways`: B-roll laid on V2 over the clip's timeline, [{path, in, out, frame}]. path is
    an absolute file, in and out seconds in it ([in, out), counted as a span is), frame the
    timeline frame it starts on (0 is the first frame of the first span). Its picture covers
    the A-roll's; the A-roll's sound plays on under it and its own sound is not used. Listed in
    timeline order, none overlapping another (one track), none running past the clip's end."""
    cuts = m.get("cutaways")
    if cuts is None:
        return
    if not isinstance(cuts, list):
        raise CutlistError("cutaways is a list of {path, in, out, frame}")
    if cuts and len(m["clips"]) != 1:
        raise CutlistError("cutaways lie over one clip's timeline; a manifest with cutaways "
                           f"holds one clip, not {len(m['clips'])}")
    fps = m.get("fps")
    if cuts and not (isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 0):
        raise CutlistError("cutaways are placed in frames: the manifest needs its fps")
    total = clip_frames(m["clips"][0], fps) if cuts else 0
    end = 0
    for i, c in enumerate(cuts, 1):
        if not isinstance(c, dict) or set(c) - set(CUTAWAY_KEYS):
            raise CutlistError(f"cutaway {i}: only {', '.join(CUTAWAY_KEYS)}")
        if not (isinstance(c.get("path"), str) and os.path.isabs(c["path"])):
            raise CutlistError(f"cutaway {i}: path must be an absolute file path")
        a, b, f = c.get("in"), c.get("out"), c.get("frame")
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                   for x in (a, b)) or not 0 <= a < b:
            raise CutlistError(f"cutaway {i}: in and out are seconds with 0 <= in < out")
        if not (isinstance(f, int) and not isinstance(f, bool) and f >= 0):
            raise CutlistError(f"cutaway {i}: frame is a whole number from 0")
        n = frames(c, fps)
        if n < 1:
            raise CutlistError(f"cutaway {i}: {a}-{b} s holds no whole frame at {fps} fps")
        if f < end:
            raise CutlistError(f"cutaway {i} starts at frame {f}, before cutaway {i - 1} ends "
                               f"(frame {end}); cutaways are listed in order and share one track")
        end = f + n
        if end > total:
            raise CutlistError(f"cutaway {i}: frames {f} to {end - 1} run past the clip's "
                               f"{total} frames")


def refuse_cutaways(m, tool):
    """CutlistError when a manifest that carries cutaways reaches a tool that moves its spans:
    each cutaway's frame was placed on the span timing as it is, so it would land on other words."""
    n = len(m.get("cutaways") or [])
    if n:
        raise CutlistError(f"the manifest carries {n} cutaway(s), placed on its spans as they are "
                           f"now; {tool} moves the spans, so the cutaways would land on other words. "
                           f"Run {tool} on the manifest without cutaways, then run cutaway-plan "
                           "again on its result")


def same_source(a, b, sole=None):
    """Whether two spans play from one source (sole: the id a span without
    one means, when the manifest has just the one)."""
    return (a.get("source") or sole) == (b.get("source") or sole)


def _check_reuse(name, spans, sole=None):
    """v2 may play spans in any order, but the same footage twice in one
    clip is nearly always a slip: refuse it unless the later span says
    "reuse": true."""
    for j, b in enumerate(spans):
        if b.get("reuse"):
            continue
        for a in spans[:j]:
            if same_source(a, b, sole) and a["in"] < b["out"] and b["in"] < a["out"]:
                raise CutlistError(f"{name}: spans {a['in']}-{a['out']} and {b['in']}-{b['out']} "
                                   'overlap in one source; set "reuse": true on the later one '
                                   "if it is meant")


def to_v2(m):
    """A version 2 copy of a manifest (v2 comes back as a copy). The one
    source keeps its id "main"; nothing else changes."""
    out = copy.deepcopy(m)
    if version(m) == 2:
        return out
    src = sources(m)[0]
    for k in V1_SOURCE_KEYS:
        out.pop(k, None)
    out["version"] = 2
    out["sources"] = [{k: v for k, v in src.items() if v is not None}]
    return validate_manifest(out, allow_no_speech=m.get("speech") is False)


def unbuilt_lines(m, tool, top=(), span=(), clips=None):
    """One line per manifest field a tool was given and does not honour: the top-level `top`
    fields first, then each clip span's `span` fields (numbered from 1 within its clip; the
    clip is named when the manifest has several). A field is named when it is present and not
    empty, whatever its value: 0 and false are settings too. A field a tool half-honours
    (camera_sound, method.end, fps) is judged by the caller against what it does."""
    out = [f"{f}: not built by {tool}" for f in top if m.get(f) not in (None, "", [], {})]
    clips = m["clips"] if clips is None else clips
    for c in clips:
        where = f" of {c['name']}" if len(m["clips"]) > 1 else ""
        for i, s in enumerate(c["spans"], 1):
            out += [f"{f} on span {i}{where}: not built by {tool}"
                    for f in span if s.get(f) not in (None, "", [], {})]
    return out


def silent_sound_line(m, tool):
    """The line for camera_sound: false at a tool that keeps the camera sound; [] when the
    manifest leaves it unset or true (assemble_timeline builds the bed only for true)."""
    return ([f"camera_sound: false not built by {tool} (camera sound is kept)"]
            if m.get("camera_sound") is False else [])


def frame(t, fps):
    """The frame a time falls on, rounding half up (Python's round() goes to
    the even neighbour at exact halves)."""
    return int(math.floor(t * fps + 0.5))


def frames(span, fps):
    """Frames a span covers: source frames [frame(in), frame(out))."""
    return frame(span["out"], fps) - frame(span["in"], fps)


def clip_frames(clip, fps):
    return sum(frames(s, fps) for s in clip["spans"])


# ---------------------------------------------------------------------------
# Importers: the three cut formats already in use
# ---------------------------------------------------------------------------

def spans_from_cuts_script(path, var="CUTS"):
    """{clip: [(in, out), ...]} from a Python file that assigns a literal
    dict to CUTS (the Ep 002 cut script). Parsed with ast; never executed."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == var for t in node.targets):
            value = ast.literal_eval(node.value)
            return {k: [tuple(map(float, s)) for s in v] for k, v in value.items()}
    raise CutlistError(f"no {var} = {{...}} assignment in {path}")


def parse_timecode(text, fps=None):
    """Seconds from SS.mmm, MM:SS(.mmm), HH:MM:SS(.mmm) or HH:MM:SS:FF (needs fps)."""
    parts = text.strip().split(":")
    if len(parts) == 4:
        if not fps:
            raise CutlistError(f"{text}: HH:MM:SS:FF needs fps")
        from fractions import Fraction
        from . import captions
        rate = next((Fraction(n, 1001) for n in (24000, 30000, 60000)
                     if abs(float(fps) - n / 1001) < 0.01), Fraction(fps).limit_denominator(1000))
        try:  # NTSC labels count at the nominal rate, then divide by the real one
            return float(captions.parse_timecode(text, rate))
        except captions.CaptionError as e:
            raise CutlistError(str(e))
    try:
        total = 0.0
        for p in parts:
            total = total * 60 + float(p)
        return total
    except ValueError:
        raise CutlistError(f"not a timecode: {text!r}")


def spans_from_vertcut_tsv(path, fps=None, offset=0.0):
    """{id: [(in, out)]} from a vertcut TSV (id, in, out, title); one
    continuous span per row."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for row in csv.reader(f, delimiter="\t"):
            if not row or row[0].startswith("#") or len(row) < 3:
                continue
            a = parse_timecode(row[1], fps) + offset
            b = parse_timecode(row[2], fps) + offset
            out.setdefault(row[0].strip(), []).append((a, b))
    return out


def spans_from_edl(path):
    """{source: [(start, end)]} from a video-use edl.json (ranges[])."""
    with open(path, encoding="utf-8") as f:
        edl = json.load(f)
    out = {}
    for r in edl.get("ranges") or []:
        out.setdefault(r["source"], []).append((float(r["start"]), float(r["end"])))
    return out


def build_manifest(spans_by_clip, source_path, fps, words_path, approved_path,
                   source_sha256=None, reframe=None, words=None, version=1):
    """A manifest from {clip: [(in, out)]}, filling end_words and source_text
    from the words JSON. version=2 writes the same single source as a
    version 2 manifest (to_v2)."""
    words = words if words is not None else load_words(words_path)
    clips = []
    for name, spans in spans_by_clip.items():
        clips.append({"name": name,
                      "spans": [{"in": a, "out": b, "end_words": end_words_for(words, b),
                                 "source_text": span_text(words, a, b)} for a, b in spans],
                      **({"reframe": dict(reframe)} if reframe else {})})
    m = {"version": 1, "source_path": source_path,
         "source_sha256": source_sha256 or sha256_file(source_path), "fps": fps,
         "words": words_path, "approved_text": approved_path, "clips": clips}
    validate_manifest(m)
    return to_v2(m) if version == 2 else m


# ---------------------------------------------------------------------------
# endcheck and selects
# ---------------------------------------------------------------------------

NO_TEXT = {"coverage": None, "longest_unmatched_run": 0, "unmatched": "",
           "verdict": "none", "ok": True}  # a source with no approved text: no claim gate


def endcheck(manifest, words=None, approved=None, audio=True, ffmpeg=None,
             check_cancel=None, progress=None):
    """Every span of every clip against the words, the source audio and the
    approved text. Returns [{clip, span, source, in, out, frames, end, text,
    ok}]. words and approved, when given, replace those of every source (a
    single-source caller's override). A source with no approved text gets
    the verdict "none" (ok, never "pass"). A span that overlaps text the
    guard withheld (singing, music, a hallucination) fails without a check.
    check_cancel() is called before each span (it raises to stop);
    progress(done, total) after each."""
    cache = {}

    def of(src):
        if src["id"] not in cache:
            w = words if words is not None else load_words(src["words"])
            ap = approved if approved is not None else (
                load_approved(src["approved_text"]) if src.get("approved_text") else None)
            cache[src["id"]] = (w, ap, repetition_loops(w), blocks_of(w))
        return cache[src["id"]]

    rows = []
    total = sum(len(c["spans"]) for c in manifest["clips"])
    for clip in manifest["clips"]:
        for i, s in enumerate(clip["spans"], 1):
            if check_cancel:
                check_cancel()
            if progress and rows:
                progress(len(rows), total)
            src = source_for(manifest, s)
            w, ap, loops, blocks = of(src)
            base = {"clip": clip["name"], "span": i, "source": src["id"], "in": s["in"],
                    "out": s["out"], "frames": frames(s, manifest["fps"])}
            held = overlaps_block(blocks, s["in"], s["out"])
            if held:
                rows.append({**base, "end": None, "text": None, "ok": False,
                             "reason": f"the span overlaps text withheld as {held['kind']} at "
                             f"{held['start']:.1f}-{held['end']:.1f}s; label the span with "
                             "`vertcut kinds --apply-overrides` or cut elsewhere"})
                continue
            bad = [lp for lp in loops if lp[0] < s["out"] + SEARCH_S and lp[1] > s["in"]]
            if bad:
                a0, b0, phrase = bad[0]
                rows.append({**base, "end": None, "text": None,
                             "ok": False, "reason": f"transcript loops \"{phrase} ...\" "
                             f"at {a0:.1f}-{b0:.1f}s; re-transcribe before trusting this span"})
                continue
            env = (envelope(src["path"], s["out"] - SEARCH_S, s["out"] + SEARCH_S, ffmpeg)
                   if audio else None)
            end = end_check(w, s["out"], s.get("end_words", ""), env)
            text = (approved_check(content_tokens(span_text(w, s["in"], s["out"])), ap)
                    if ap is not None else dict(NO_TEXT))
            rows.append({**base, "end": end, "text": text,
                         "ok": end["ok"] and text["ok"], "review": text["verdict"] == "review",
                         "reason": "; ".join(r for r in (end["reason"],
                                   "" if text["ok"] else "not inside the approved text") if r)})
    if progress:
        progress(len(rows), total)
    return rows


def endcheck_status(r):
    """PASS, REVIEW or FAIL for one endcheck row."""
    return "PASS" if r["ok"] and not r.get("review") else ("REVIEW" if r["ok"] else "FAIL")


def endcheck_counts(rows):
    """{pass, review, fail} over endcheck rows."""
    fails = sum(1 for r in rows if not r["ok"])
    reviews = sum(1 for r in rows if r["ok"] and r.get("review"))
    return {"pass": len(rows) - fails - reviews, "review": reviews, "fail": fails}


def endcheck_line(r):
    """One row as the line the CLI prints."""
    end, text = r.get("end") or {}, r.get("text") or {}
    near = (end.get("nearest") or {}) if end else {}
    extra = []
    if end.get("suggest"):
        extra.append(f"suggest out {end['suggest']}")
    elif not r["ok"] and near:
        for side in ("before", "after"):
            if near.get(side):
                extra.append(f"clean {side} {near[side]['t']} ends \"{near[side]['ends']}\"")
    if text and text.get("verdict") != "pass" and text.get("unmatched"):
        extra.append(f"essay {text['verdict']} {text['coverage']:.2f}: [{text['unmatched']}]")
    return (f"{endcheck_status(r):6} {r['clip']:<14} span {r['span']}  out {r['out']:<9} "
            f"{r['reason'] or ''}" + ("  | " + "; ".join(extra) if extra else ""))


def sentences(words, gap=0.6):
    """Group words into sentences: a break after end punctuation, or at a
    silence longer than `gap` seconds."""
    out, cur = [], []
    for w in words:
        if cur and (w["start"] - cur[-1]["end"] > gap or cur[-1]["word"].rstrip()[-1:] in ".?!"):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def selects(words, approved, min_s=20.0, max_s=65.0, pad=0.15):
    """Spans of consecutive sentences that sit inside the approved text and
    last between min_s and max_s seconds, best first, non-overlapping.
    Each: {in, out, seconds, coverage, end_words, text}. Every sentence is
    matched against the approved text once; a window's coverage is the sum
    of its sentences' matched words over their total, and a window holding
    any sentence that fails on its own is skipped."""
    sents = sentences(words)
    blocks = blocks_of(words)
    scored = []
    for s in sents:
        toks = content_tokens(" ".join(w["word"] for w in s))
        r = approved_check(toks, approved) if toks else {"verdict": "pass", "coverage": 1.0,
                                                        "longest_unmatched_run": 0}
        scored.append((len(toks), round(r["coverage"] * len(toks)), r))
    candidates = []
    for i in range(len(sents)):
        n = matched = 0
        for j in range(i, len(sents)):
            if scored[j][2]["verdict"] == "fail":
                break
            n, matched = n + scored[j][0], matched + scored[j][1]
            a, b = sents[i][0]["start"], sents[j][-1]["end"]
            dur = b - a
            if dur > max_s:
                break
            if blocks and overlaps_block(blocks, a - 0.05, b + pad):
                break               # text was withheld in here: not a window to propose
            if dur < min_s or n == 0:
                continue
            span_words = [w for s in sents[i:j + 1] for w in s]
            coverage = matched / n
            worst_run = max(scored[k][2]["longest_unmatched_run"] for k in range(i, j + 1))
            check = {"coverage": round(coverage, 3)}
            if coverage >= PASS_COVERAGE and worst_run < REVIEW_RUN:
                nxt = sents[j + 1][0]["start"] if j + 1 < len(sents) else b + 1.0
                out = round(min(b + pad, (b + nxt) / 2), 2)
                candidates.append({"in": round(max(0.0, a - 0.05), 2), "out": out,
                                   "seconds": round(out - a, 1), "coverage": check["coverage"],
                                   "end_words": " ".join(w["word"] for w in span_words[-3:]),
                                   "text": " ".join(w["word"] for w in span_words)})
    candidates.sort(key=lambda c: (-c["coverage"], -c["seconds"]))
    chosen = []
    for c in candidates:
        if all(c["out"] <= k["in"] or c["in"] >= k["out"] for k in chosen):
            chosen.append(c)
    return sorted(chosen, key=lambda c: c["in"])


SELECTS_COLUMNS = ("in", "out", "seconds", "coverage", "end_words", "text")


def selects_tsv(rows):
    """selects() rows as the TSV the CLI prints."""
    lines = ["\t".join(SELECTS_COLUMNS)]
    lines += ["\t".join(re.sub(r"[\t\r\n]+", " ", str(r[k])) for k in SELECTS_COLUMNS)
              for r in rows]
    return "\n".join(lines) + "\n"
