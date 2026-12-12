"""
Tests for rpresolve.wordalign: the aligner's words put back in the house
shape (moved_ms, an untimed word placed between its neighbours, a segment the
aligner could not time kept as it was), the model-on-disk refusal, the
wordsnap fallback when whisperx is missing, and the CLI's refusals.
whisperX, torch and the audio decode are stand-ins: no numpy, ffmpeg or model.

Run: python3 -m unittest production.tests.test_wordalign -v
"""

import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import cutlist, paths, wordalign as wal  # noqa: E402

WORDS = {"language": "en", "segments": [
    {"start": 0.0, "end": 2.0, "text": " Hello there.", "words": [
        {"word": " Hello", "start": 0.0, "end": 0.9}, {"word": " there.", "start": 0.9, "end": 2.0}]},
    {"start": 3.0, "end": 5.0, "text": " It was 2026", "words": [
        {"word": " It", "start": 3.0, "end": 3.2}, {"word": " was", "start": 3.2, "end": 3.5},
        {"word": " 2026", "start": 3.5, "end": 5.0}]},
    {"start": 6.0, "end": 7.0, "text": " Hmm", "words": [{"word": " Hmm", "start": 6.0, "end": 7.0}]},
]}

# What the aligner says about each segment, keyed by the segment's start.
ALIGNED = {
    0.0: [{"word": "Hello", "start": 0.12, "end": 0.6}, {"word": "there.", "start": 0.7, "end": 1.1}],
    3.0: [{"word": "It", "start": 3.05, "end": 3.2}, {"word": "was", "start": 3.25, "end": 3.5},
          {"word": "2026"}],  # a numeral: no characters the model knows, so no times
    6.0: [{"word": "Hmm"}],      # nothing timed at all
}


def fake_whisperx(on_disk=True):
    wa = types.SimpleNamespace(
        DEFAULT_ALIGN_MODELS_TORCH={"en": "WAV2VEC2_ASR_BASE_960H"},
        DEFAULT_ALIGN_MODELS_HF={"nl": "some/dutch-model"},
        calls=[])

    def load_align_model(language, device, model_cache_only=False):
        if not model_cache_only:
            raise AssertionError("wordalign must never let the aligner download")
        if not on_disk:
            raise OSError("not in the local cache")
        return "model", {"language": language}

    def align(transcript, model, meta, audio, device):
        (seg,) = transcript
        wa.calls.append(seg)
        return {"segments": [{"words": ALIGNED[seg["start"]]}]}

    wa.load_align_model, wa.align = load_align_model, align
    return wa


class Place(unittest.TestCase):
    def test_an_untimed_word_sits_between_its_neighbours(self):
        got = wal.place([{"word": "a", "start": 1.0, "end": 1.2}, {"word": "7"},
                         {"word": "b", "start": 1.5, "end": 1.8}], 0.5, 2.0)
        self.assertEqual(got[1], {"word": "7", "start": 1.2, "end": 1.5, "aligned": False})

    def test_untimed_at_the_ends_takes_the_segment_edges(self):
        got = wal.place([{"word": "7"}, {"word": "a", "start": 1.0, "end": 1.2}, {"word": "8"}], 0.5, 2.0)
        self.assertEqual([(w["start"], w["end"]) for w in got], [(0.5, 1.0), (1.0, 1.2), (1.2, 2.0)])

    def test_an_empty_word_is_dropped(self):
        self.assertEqual(wal.place([{"word": " "}], 0.0, 1.0), [])


class Align(unittest.TestCase):
    def setUp(self):
        self.wa = fake_whisperx()
        self.out = wal.align(WORDS, "audio", "en", self.wa, "model", {})

    def test_one_call_per_segment_on_its_own_text_and_times(self):
        self.assertEqual([(c["start"], c["text"]) for c in self.wa.calls],
                         [(0.0, "Hello there."), (3.0, "It was 2026"), (6.0, "Hmm")])

    def test_aligned_times_replace_whispers_and_say_how_far_they_moved(self):
        w = self.out["segments"][0]["words"]
        self.assertEqual([(x["start"], x["end"]) for x in w], [(0.12, 0.6), (0.7, 1.1)])
        self.assertEqual(w[0]["moved_ms"], {"start": 120, "end": -300})
        self.assertEqual(w[1]["moved_ms"], {"start": -200, "end": -900})

    def test_the_numeral_is_placed_and_marked(self):
        w = self.out["segments"][1]["words"][2]
        self.assertEqual((w["start"], w["end"], w["aligned"]), (3.5, 5.0, False))

    def test_a_segment_with_nothing_timed_keeps_whispers_words(self):
        self.assertEqual(self.out["segments"][2]["words"], WORDS["segments"][2]["words"])

    def test_the_block_counts_and_the_input_is_untouched(self):
        b = self.out["wordalign"]
        self.assertEqual((b["segments"], b["segments_kept"], b["words"], b["unaligned"], b["same_words"]),
                         (3, 1, 6, 1, 2))
        self.assertEqual(WORDS["segments"][0]["words"][0]["start"], 0.0)
        self.assertEqual(self.out["segments"][0]["text"], " Hello there.")

    def test_other_words_than_whispers_get_no_moved_ms(self):
        data = {"segments": [{"start": 0.0, "end": 2.0, "text": "Hello there.",
                              "words": [{"word": "Hello", "start": 0.0, "end": 0.9},
                                        {"word": "there", "start": 0.9, "end": 1.4},
                                        {"word": "now", "start": 1.4, "end": 2.0}]}]}
        out = wal.align(data, "audio", "en", fake_whisperx(), "model", {})
        self.assertNotIn("moved_ms", out["segments"][0]["words"][0])
        self.assertEqual(len(out["segments"][0]["words"]), 2)

    def test_a_screened_transcript_keeps_its_screening(self):
        # vertcut's safe JSON: a withheld span is a label with no words, and a safety block
        held = {"start": 2.2, "end": 2.8, "text": "[music]", "kind": "music", "redacted": True}
        data = {**WORDS, "safety": {"audio_checked": True},
                "segments": WORDS["segments"][:1] + [held] + WORDS["segments"][1:]}
        wa = fake_whisperx()
        out = wal.align(data, "audio", "en", wa, "model", {})
        self.assertNotIn("[music]", [c["text"] for c in wa.calls])
        self.assertEqual(out["segments"][1], held)
        self.assertEqual(out["safety"], {"audio_checked": True})

    def test_no_words_to_align_is_an_error(self):
        with self.assertRaises(wal.WordalignError):
            wal.align({"segments": [{"start": 0, "end": 1, "text": "x"}]}, "a", "en", fake_whisperx(), "m", {})


class Model(unittest.TestCase):
    def torch_stand_ins(self, hub):
        bundle = types.SimpleNamespace(_path="wav2vec2_fairseq_base_ls960_asr_ls960.pth")
        return {"torch": types.SimpleNamespace(hub=types.SimpleNamespace(get_dir=lambda: hub)),
                "torchaudio": types.SimpleNamespace(
                    pipelines=types.SimpleNamespace(WAV2VEC2_ASR_BASE_960H=bundle))}

    def test_a_torch_model_not_in_the_cache_is_refused_with_the_fetch_line(self):
        with tempfile.TemporaryDirectory() as hub, mock.patch.dict(sys.modules, self.torch_stand_ins(hub)):
            with self.assertRaises(wal.WordalignError) as e:
                wal.load_model(fake_whisperx(), "en")
        self.assertIn("Nothing is downloaded", str(e.exception))
        self.assertIn("load_align_model('en', 'cpu')", str(e.exception))

    def test_a_torch_model_in_the_cache_loads(self):
        with tempfile.TemporaryDirectory() as hub, mock.patch.dict(sys.modules, self.torch_stand_ins(hub)):
            os.makedirs(os.path.join(hub, "checkpoints"))
            Path(hub, "checkpoints", "wav2vec2_fairseq_base_ls960_asr_ls960.pth").write_bytes(b"")
            self.assertEqual(wal.load_model(fake_whisperx(), "en"), ("model", {"language": "en"}))

    def test_a_hugging_face_model_not_cached_is_refused(self):
        with self.assertRaises(wal.WordalignError) as e:
            wal.load_model(fake_whisperx(on_disk=False), "nl")
        self.assertIn("not on disk", str(e.exception))

    def test_a_language_with_no_model(self):
        with self.assertRaises(wal.WordalignError):
            wal.load_model(fake_whisperx(), "xx")


class Cli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.words = os.path.join(self._tmp.name, "words.json")
        Path(self.words).write_text(json.dumps(WORDS))
        self.src = os.path.join(self._tmp.name, "src.wav")
        Path(self.src).write_bytes(b"")

    def main(self, out, wa, language=None):
        argv = [self.words, self.src, "--out", out] + (["--language", language] if language else [])
        so, se = io.StringIO(), io.StringIO()
        with mock.patch.object(wal, "_whisperx", return_value=wa), \
                mock.patch.object(wal, "decode", return_value="audio"), \
                mock.patch.object(wal, "model_on_disk", return_value=True), \
                redirect_stdout(so), redirect_stderr(se):
            status = wal.main(argv)
        return status, so.getvalue(), se.getvalue()

    def test_writes_words_cutlist_reads(self):
        out = os.path.join(self._tmp.name, "loose", "aligned.json")
        status, so, _ = self.main(out, fake_whisperx())
        self.assertEqual(status, 0)
        self.assertIn("wordalign: 6 word(s) in 3 segment(s), en; 1 placed between neighbours", so)
        self.assertEqual(len(cutlist.load_words(out)), 6)
        self.assertEqual(json.loads(Path(out).read_text())["wordalign"]["source"], os.path.abspath(self.src))

    def test_no_language_anywhere_is_refused(self):
        Path(self.words).write_text(json.dumps({**WORDS, "language": None}))
        status, _, se = self.main(os.path.join(self._tmp.name, "a.json"), fake_whisperx())
        self.assertEqual(status, 2)
        self.assertIn("--language", se)

    def test_without_whisperx_wordsnap_runs_and_says_so(self):
        snapped = {**WORDS, "wordsnap": {"words": 6, "starts": {"moved": 0, "median_abs_ms": 0,
                                                                "max_abs_ms": 0},
                                         "ends": {"moved": 0, "median_abs_ms": 0, "max_abs_ms": 0},
                                         "floor_db": -60.0, "threshold_db": -48.0, "reach_s": 0.4}}
        stand_in = types.SimpleNamespace(build=lambda *a, **k: json.loads(json.dumps(snapped)),
                                         summary=lambda r: "wordsnap: 6 word(s).")
        out = os.path.join(self._tmp.name, "fallback.json")
        import rpresolve
        with mock.patch.dict(sys.modules, {"rpresolve.wordsnap": stand_in}), \
                mock.patch.object(rpresolve, "wordsnap", stand_in, create=True):
            status, so, _ = self.main(out, None)
        self.assertEqual(status, 0)
        self.assertIn("whisperx is not installed, so wordsnap ran instead", so)
        self.assertEqual(json.loads(Path(out).read_text())["wordalign"]["fallback"], "wordsnap")

    def test_refuses_a_git_tree_and_its_own_input(self):
        repo = os.path.join(self._tmp.name, "repo")
        os.makedirs(os.path.join(repo, ".git"))
        bad = os.path.join(repo, "aligned.json")
        status, _, se = self.main(bad, fake_whisperx())
        self.assertEqual(status, 1)
        self.assertIn("git working tree", se)
        self.assertFalse(os.path.exists(bad))
        status, _, se = self.main(self.words, fake_whisperx())
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(Path(self.words).read_text()), WORDS)
        self.assertTrue(issubclass(paths.OutputRefused, ValueError))


if __name__ == "__main__":
    unittest.main()
