"""
rpresolve.guard: the one door a Whisper transcript goes through. Whisper
writes singing as words (lyrics, which a caption or an agent can then
repeat), and wind and silence as sentences. tools/vertcut/lib/segkind.py
decides, from numbers and never from the words, which segments are speech;
this module is how the library reaches it, and every reader of a Whisper
JSON in rpresolve goes through load() so none can skip it. A test scans the
sources for a reader that does not.

load() returns the transcript with withheld text already replaced by a
label, plus the withheld spans. A JSON that segkind already wrote is used
as it is; a raw Whisper JSON is screened in memory from the Whisper numbers
and the text counts alone (no audio here, so singing is not screened from
sound) and says so. A .raw.json is refused by name: it is the unredacted
transcript. If segkind cannot be found, nothing is read: fail closed.

screen() is the same door for a transcript a tool fetched in memory (Resolve's
own, rpresolve.cliptranscript). It carries no Whisper numbers, so the sound is
required there: without it nothing comes back.

Stdlib only. segkind uses numpy for audio when there is some.
"""

import itertools
import os
import sys


class GuardError(ValueError):
    pass


# kinds that mean "someone may be singing here": a clip must not be cut
# there without a person looking
MUSICAL = ("sung", "music", "uncertain")


def _segkind():
    try:
        import segkind
        return segkind
    except ImportError:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    lib = os.path.normpath(os.path.join(here, "..", "..", "tools", "vertcut", "lib"))
    if os.path.isdir(lib) and lib not in sys.path:
        sys.path.append(lib)
    try:
        import segkind
        return segkind
    except ImportError:
        raise GuardError("tools/vertcut/lib/segkind.py was not found, so the transcript cannot "
                         "be screened for singing and hallucinations; refusing to read it "
                         "unscreened")


def load(path, audio_path=None):
    """(safe_data, blocks, audio_checked). safe_data is the Whisper JSON
    with withheld segments redacted. blocks: [{start, end, kind, label}]
    for each withheld segment, in time order."""
    sk = _segkind()
    try:
        data, results, checked = sk.load_guarded(path, audio_path)
    except sk.SegkindError as e:
        raise GuardError(str(e))
    blocks = [{"start": r["start"], "end": r["end"], "kind": r["kind"], "label": r["label"]}
              for r in results if r["withheld"] and not r.get("empty")
              and r["start"] is not None and r["end"] is not None]
    return data, blocks, bool(checked)


AUDIO_SLACK_S = 1.0  # how far the sound's length may be from the clip's


def screen(data, audio_path, seconds):
    """(safe_data, report) for a Whisper-shaped transcript held in memory, screened against
    the sound of `audio_path`, a clip `seconds` long. report holds no text: `ranges`
    [{start, end, kind, withheld, segments, speaker}] (speaker None where withheld),
    `counts` per kind, `withheld_segments` and `withheld_seconds`. Raises GuardError when the
    sound cannot be decoded (numpy and ffmpeg do it), is not as long as the clip (a subclip,
    another file), or has no voice where the transcript has words: the singing screen would
    then be a guess. The messages never hold a word of the transcript."""
    sk = _segkind()
    x = sk.load_audio(audio_path)
    if x is None:
        raise GuardError("the clip's sound could not be decoded (it takes ffmpeg and numpy), so "
                         "singing was not screened")
    heard = len(x) / float(sk.SR)
    if abs(heard - seconds) > AUDIO_SLACK_S:
        raise GuardError(f"the file's sound is {heard:.1f} s long and the clip {seconds:.1f} s, so "
                         "the transcript cannot be lined up with it to screen for singing")
    results = sk.classify(data, sk.finish(sk.analyze(x)))
    if not any((r["features"].get("audio_voiced_s") or 0) > 0 for r in results):
        raise GuardError("the file's sound has no voice where the transcript has words, so it is "
                         "not the sound that was transcribed, or the words are not speech")
    safe = sk.redact(data, results, True)
    rows = [(None if r["withheld"] else seg.get("speaker"), r)
            for seg, r in zip(data["segments"], results)]
    ranges = [{**span, "speaker": who} for who, run in itertools.groupby(rows, key=lambda p: p[0])
              for span in sk.ranges([r for _, r in run])]
    sm = sk.summarize(results)
    return safe, {"ranges": ranges, **{k: sm[k] for k in ("counts", "withheld_segments",
                                                          "withheld_seconds")}}
