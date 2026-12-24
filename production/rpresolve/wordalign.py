"""
rpresolve.wordalign: Whisper word times re-timed by forced alignment against
the source audio, with whisperX's wav2vec2 aligner. Offline, never Resolve.

wordsnap moves a word edge onto the nearest energy edge, no further than its
reach; it cannot fix a word Whisper ran across a pause. wordalign keeps
Whisper's text and asks a phoneme model where each word sits inside its
segment. On a 14-minute seated interview, scored against pause edges read by
eye, the median edge error went from 85 ms (Whisper, and Whisper plus
wordsnap) to 21 to 32 ms over two Whisper runs, the worst from 285 ms to
155 ms, and no word ran across a pause.

Needs whisperx (whisperx==3.8.6, which brings torch and torchaudio; only its
alignment module is imported) and the language's alignment model already on
disk: nothing is downloaded. A missing model exits 2 and says how to fetch
it. When whisperx is not importable at all, wordalign runs wordsnap instead,
says so, and records it as the output's wordalign.fallback.

Output: the words JSON as given (segments[].words[], so cutlist.load_words
reads it unchanged) with each segment's words replaced by the aligned ones.
A word gets `moved_ms` {"start", "end"} (aligned minus Whisper, signed
milliseconds) when the aligner split its segment into the same words Whisper
did. A word the aligner could not time (a numeral, a symbol) is placed
between its neighbours and marked "aligned": false. A segment it could not
align at all keeps Whisper's words. Segment times and text are left as they
are. A top-level `wordalign` block echoes the source, language and counts.

Run from production/:
    python3 -m rpresolve.wordalign WORDS.json SOURCE --out ALIGNED.json --language CODE

It proposes word edges; a cut is still checked on the waveform (endcheck).
"""

import argparse
import copy
import json
import os
import re
import sys

from . import cutlist, paths, trimreview

FETCH = ("fetch it once yourself: python3 -c \"from whisperx import alignment; "
         "alignment.load_align_model('{lang}', 'cpu')\"")


class WordalignError(ValueError):
    """The aligner cannot run, or its input is not usable. Message is for the person."""


def _whisperx():
    """whisperX's alignment module, or None when whisperx is not installed."""
    try:
        from whisperx import alignment
    except ImportError:
        return None
    return alignment


def model_on_disk(wa, language):
    """False when the language's torchaudio model is not in torch's cache. None
    for a Hugging Face model: load_align_model(model_cache_only=True) checks it."""
    name = wa.DEFAULT_ALIGN_MODELS_TORCH.get(language)
    if not name:
        return None
    import torch
    import torchaudio
    ckpt = os.path.basename(getattr(torchaudio.pipelines, name)._path)
    return os.path.isfile(os.path.join(torch.hub.get_dir(), "checkpoints", ckpt))


def load_model(wa, language):
    if language not in wa.DEFAULT_ALIGN_MODELS_TORCH and language not in wa.DEFAULT_ALIGN_MODELS_HF:
        raise WordalignError(f"whisperX has no alignment model for language {language!r}")
    if model_on_disk(wa, language) is False:
        raise WordalignError(f"the {language} alignment model is not on disk. Nothing is "
                             "downloaded: " + FETCH.format(lang=language))
    try:
        return wa.load_align_model(language, "cpu", model_cache_only=True)
    except OSError as e:  # Hugging Face, local files only
        raise WordalignError(f"the {language} alignment model is not on disk ({e}). Nothing is "
                             "downloaded: " + FETCH.format(lang=language))


def _key(text):
    return re.sub(r"[^\w']", "", text.lower())


def place(aligned, start, end):
    """The aligner's words for one segment in the house shape. A word with no
    times sits between its timed neighbours (the segment's edges at the ends)."""
    out = []
    for i, w in enumerate(aligned):
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        if w.get("start") is not None and w.get("end") is not None:
            out.append({"word": text, "start": float(w["start"]), "end": float(w["end"])})
            continue
        prev = out[-1]["end"] if out else start
        nxt = next((float(v["start"]) for v in aligned[i + 1:] if v.get("start") is not None), end)
        out.append({"word": text, "start": prev, "end": max(prev, nxt), "aligned": False})
    return out


def align(data, audio, language, wa, model, meta):
    """A copy of the Whisper JSON `data` with its words aligned against audio
    (16 kHz mono float32), and the wordalign block (without source paths)."""
    out = copy.deepcopy(data)
    counts = {"segments": 0, "segments_kept": 0, "words": 0, "unaligned": 0, "same_words": 0}
    starts, ends = [], []
    for seg in out.get("segments") or []:
        text = str(seg.get("text") or "").strip()
        if not text or not seg.get("words"):
            continue
        counts["segments"] += 1
        # One segment per call: the aligner splits sentences, and this keeps its words in their segment.
        res = wa.align([{"start": float(seg["start"]), "end": float(seg["end"]), "text": text}],
                       model, meta, audio, "cpu")
        words = place([w for s in res.get("segments", []) for w in s.get("words", [])],
                      float(seg["start"]), float(seg["end"]))
        if not any(w.get("aligned", True) for w in words):
            counts["segments_kept"] += 1
            counts["words"] += len(seg["words"])
            continue
        old = seg["words"]
        if [_key(w["word"]) for w in words] == [_key(w["word"]) for w in old]:
            counts["same_words"] += 1
            for w, o in zip(words, old):
                w["moved_ms"] = {"start": int(round((w["start"] - float(o["start"])) * 1000)),
                                 "end": int(round((w["end"] - float(o["end"])) * 1000))}
                starts.append(abs(w["moved_ms"]["start"]))
                ends.append(abs(w["moved_ms"]["end"]))
        seg["words"] = words
        counts["words"] += len(words)
        counts["unaligned"] += sum(1 for w in words if w.get("aligned") is False)
    if not counts["segments"]:
        raise WordalignError("the words JSON has no segments with words to align")
    med = lambda v: sorted(v)[len(v) // 2] if v else 0
    out["wordalign"] = {"aligner": "whisperx wav2vec2", "language": language, **counts,
                        "median_abs_moved_ms": {"start": med(starts), "end": med(ends)}}
    return out


def decode(source, ffmpeg=None):
    import numpy as np
    raw = cutlist.decode_pcm(source, 0.0, None, ffmpeg, timeout=trimreview.DECODE_TIMEOUT_S)
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def build(words_path, source, language, ffmpeg=None):
    """The aligned words JSON, or wordsnap's when whisperx is not installed."""
    with open(words_path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise WordalignError(f"{words_path} is not a Whisper JSON object")
    if not os.path.isfile(source):
        raise WordalignError(f"{source} is not a file")
    wa = _whisperx()
    if wa is None:
        from . import wordsnap
        out = wordsnap.build(words_path, source, ffmpeg=ffmpeg)
        out["wordalign"] = {"fallback": "wordsnap", "reason": "whisperx is not installed"}
        return out
    language = language or data.get("language")
    if not language:
        raise WordalignError("the words JSON names no language: pass --language (en, de, ...)")
    model, meta = load_model(wa, language)
    out = align(data, decode(source, ffmpeg), language, wa, model, meta)
    out["wordalign"] = {"source": os.path.abspath(source),
                        "words_file": os.path.abspath(words_path), **out["wordalign"]}
    return out


def summary(report):
    wa = report["wordalign"]
    if wa.get("fallback"):
        from . import wordsnap
        return f"wordalign: {wa['reason']}, so wordsnap ran instead. " + wordsnap.summary(report)
    m = wa["median_abs_moved_ms"]
    return (f"wordalign: {wa['words']} word(s) in {wa['segments']} segment(s), {wa['language']}; "
            f"{wa['unaligned']} placed between neighbours, {wa['segments_kept']} segment(s) kept as "
            f"Whisper had them; |moved| median start {m['start']} ms, end {m['end']} ms.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def add_arguments(p):
    p.add_argument("words", help="Whisper JSON with word timestamps (rpresolve transcribe)")
    p.add_argument("source", help="the media file the words were transcribed from")
    p.add_argument("--out", required=True, help="aligned JSON, outside any git tree")
    p.add_argument("--language", help="language code; default: the words JSON's own")
    return p


def run(args):
    try:
        problem = paths.out_problem(args.out, any_git_tree=True)
        if problem:
            raise paths.OutputRefused(problem)
        if os.path.realpath(args.out) in map(os.path.realpath, (args.words, args.source)):
            raise paths.OutputRefused(f"{args.out} is an input; the aligned words never replace it")
        report = build(args.words, args.source, args.language)
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        paths.write_private(args.out, json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                            any_git_tree=True)
    except WordalignError as e:
        print(f"wordalign: {e}", file=sys.stderr)
        return 2
    except (cutlist.CutlistError, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(summary(report))
    print(f"Wrote {args.out}", file=sys.stderr)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m rpresolve.wordalign",
                                 description="Re-time Whisper word times by forced alignment "
                                             "(whisperX) against the source audio.")
    return run(add_arguments(ap).parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
