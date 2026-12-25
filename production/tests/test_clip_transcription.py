"""
Tests for clip_transcription (rpresolve.cliptranscript, rpresolve.guard.screen), through the MCP
server's handler against the shared Resolve fakes: the transcription is started and never called
done; the export is screened against the clip's own sound, a sung part is withheld, a speaker's
name becomes a number, timecodes become seconds in and out of drop frame, and only the screened
copy is written. When the screen cannot run nothing is written, and no word or name of the
transcript is in a result, an error, the journal or the log.

TranscribeAudio and GetTranscription answer as the 21.2 stub says; neither is run live. The
sound is synthetic (segkind_synth).

Run: /usr/bin/python3 -m unittest tests.test_clip_transcription
"""

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import traceback
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import cliptranscript as ct, cutlist, guard, snapshot, workflows  # noqa: E402

TOOL = "clip_transcription"
# What must never leave the tool unscreened, or at all: words, a sung line, a person's name.
SPOKEN, SUNG, PERSON = "harbour", "moonlit", "Quillfeather"


def tc(seconds, fps=25, hours=1):
    f = round(seconds * fps)
    return f"{hours:02d}:{f // fps // 60:02d}:{f // fps % 60:02d}:{f % fps:02d}"


def segment(start, end, words, speaker=None):
    step = (end - start) / len(words)
    return {"start": tc(start), "end": tc(end), "text": " ".join(words), "speaker": speaker,
            "words": [{"start": tc(start + i * step), "end": tc(start + (i + 1) * step), "text": w}
                      for i, w in enumerate(words)]}


class TClip(rf.Clip):
    """A pool clip with the 21.2 stub's transcription calls; TranscribeAudio is a job that is
    still running when the call returns."""

    transcription, project, answer = None, None, True

    def TranscribeAudio(self, *speakers):
        rf.CALLS.append(("Clip", "TranscribeAudio", speakers))
        if self.answer is True:
            self.project.job = "Analyzing"
        return self.answer

    def GetTranscription(self): return self.transcription


class TProject(rf.Project):
    job = "Inactive"

    def GetTranscribeAudioStatus(self): return {"JobStatus": self.job}


class Base(tpt.Base):
    def setUp(self):
        super().setUp()
        self.media = os.path.join(self.dir, "take.wav")
        self.clip = TClip("take.wav", "clip-t", {
            "File Path": self.media, "Type": "Video + Audio", "FPS": 25.0, "Frames": "500",
            "Start TC": "01:00:00:00", "Drop frame": "0"})
        self.project = TProject(timelines=[self.look], current=self.look,
                                root=rf.Folder("Master", [self.clip, self.a]))
        self.clip.project = self.project
        self.resolve = rf.Resolve(self.project, page="edit")
        self.clip.transcription = {"language": "en", "segments": [
            segment(1, 4, ["the", SPOKEN, "wall", "(...)", "at", "dawn"], PERSON),
            {"start": tc(4), "end": tc(5), "text": "(...)", "words": [
                {"start": tc(4), "end": tc(5), "text": "(...)"}]},
            segment(5, 8, ["boats", "return", "before", "evening"], "Someone Else"),
            segment(12, 18, [SUNG, "river", "carry", "me", "home"], PERSON)]}
        self.out = os.path.join(self.dir, "out", "take.json")
        pause = mock.patch.object(ct, "SETTLE_S", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def run_tool(self, real=True, **args):
        args = {"clip": "take.wav", **args}
        dry = call(TOOL, args, self.resolve)
        return call(TOOL, {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve) if real else dry

    def started(self): return [c[2] for c in rf.CALLS if c[1] == "TranscribeAudio"]


class TestTranscribe(Base):
    def setUp(self):
        super().setUp()
        self.held, self.clip.transcription = self.clip.transcription, None

    def test_a_dry_run_starts_nothing_and_the_real_run_only_starts_it(self):
        dry = self.run_tool(real=False, action="transcribe")
        self.assertEqual((self.started(), rf.mutating_calls(), self.journal()), ([], [], []))
        self.assertIn("would start", dry["summary"])
        with mock.patch.object(snapshot, "project", wraps=snapshot.project) as snap:
            r = self.run_tool(action="transcribe")
        self.assertEqual((snap.call_count, self.started()), (1, [()]))
        self.assertEqual((r["outcome"], r["returned"], r["exit_status"], r["job"]),
                         ("running", True, 0, {"JobStatus": "Analyzing"}))
        self.assertIn("NOT done", r["summary"])
        self.assertIn("job_status", r["summary"])
        self.assertEqual(self.journal()[-1], "finished")

    def test_speaker_detection_is_passed_only_when_given(self):
        for given in (True, False):
            rf.CALLS.clear()
            self.project.job = "Inactive"
            self.run_tool(action="transcribe", speaker_detection=given)
            self.assertEqual(self.started(), [(given,)])

    def test_the_state_and_not_the_answer_decides(self):
        self.clip.answer = False
        r = self.run_tool(action="transcribe")
        self.assertEqual((r["outcome"], r["exit_status"], r["returned"]), ("not started", 1, False))
        self.assertIn("NO TRANSCRIPTION STARTED", r["summary"])

        self.clip.TranscribeAudio = lambda: True  # says so, and nothing shows
        r = self.run_tool(action="transcribe")
        self.assertEqual((r["outcome"], r["exit_status"]), ("unconfirmed", 2))

        def finished():
            self.clip.transcription = self.held
            self.project.job = "Complete"
            return False
        self.clip.TranscribeAudio = finished
        r = self.run_tool(action="transcribe")
        self.assertEqual((r["outcome"], r["exit_status"], r["returned"]), ("present", 0, False))

    def test_a_transcription_is_replaced_only_when_asked(self):
        self.clip.transcription = self.held
        with self.assertRaisesRegex(workflows.Refused, "overwrite"):
            self.run_tool(action="transcribe")
        dry = self.run_tool(real=False, action="transcribe", overwrite=True)
        self.assertTrue(dry["summary"].startswith("WARNING"))
        self.assertTrue(dry["replaces"])
        self.held["segments"][0]["text"] += " corrected"
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call(TOOL, {"clip": "take.wav", "action": "transcribe", "overwrite": True,
                        "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        # The old one still there and no job: not taken for a new one.
        self.clip.TranscribeAudio = lambda: True
        self.assertEqual(self.run_tool(action="transcribe", overwrite=True)["outcome"],
                         "unconfirmed")

    def test_an_unread_state_or_a_running_job_refuses(self):
        self.project.job = "Analyzing"
        with self.assertRaisesRegex(workflows.Refused, "is transcribing"):
            self.run_tool(action="transcribe")
        self.project.job = ""
        with self.assertRaisesRegex(workflows.Refused, "unknown"):
            self.run_tool(action="transcribe")
        self.project.job = "Inactive"

        def boom():
            raise RuntimeError(SPOKEN)
        for answer in (boom, lambda: "text", None):
            self.clip.GetTranscription = answer
            with self.assertRaises(workflows.Refused) as stop:
                self.run_tool(action="transcribe")
            self.assertNotIn(SPOKEN, str(stop.exception))
        self.assertEqual(self.started(), [])

    def test_a_clip_with_no_file_a_missing_one_and_wrong_arguments_are_refused(self):
        with self.assertRaisesRegex(workflows.Refused, "not a file-backed clip"):
            self.run_tool(clip="A001", action="transcribe")
        with self.assertRaisesRegex(workflows.Refused, "no clip under"):
            self.run_tool(clip="gone", action="transcribe")
        for args in ({"action": "transcribe", "path": self.out}, {"action": "export"},
                     {"action": "export", "path": self.out, "overwrite": True}):
            with self.assertRaisesRegex(workflows.Refused, "action export takes path"):
                self.run_tool(**args)


@unittest.skipIf(importlib.util.find_spec("numpy") is None, "the singing screen needs numpy")
class TestExport(Base):
    def setUp(self):
        super().setUp()
        import numpy as np
        import segkind_synth as synth
        x = np.concatenate([synth.speech_like(10, seed=1), synth.sung(10, seed=2)])
        synth.write_wav(self.media, x)
        self.log = io.StringIO()

    def export(self, **args):
        return self.run_tool(action="export", path=self.out, **args)

    def refused(self, pattern):
        """The export refuses for `pattern`, writes nothing and tells no word of it."""
        with self.assertRaisesRegex(workflows.Refused, pattern) as stop:
            self.export()
        self.assertFalse(os.path.exists(self.out))
        told = "".join(traceback.format_exception(type(stop.exception), stop.exception,
                                                  stop.exception.__traceback__))
        self.private(told)

    def private(self, told):
        for word in (SPOKEN, SUNG, PERSON, "Someone Else", "evening"):
            self.assertNotIn(word, told)

    def test_only_the_screened_copy_is_written_and_no_text_is_told(self):
        with contextlib.redirect_stdout(self.log), contextlib.redirect_stderr(self.log):
            dry = self.export(real=False)
            self.assertFalse(os.path.exists(os.path.dirname(self.out)))
            r = self.export()
        self.assertEqual((r["written"], r["exit_status"], r["withheld_segments"]), (True, 0, 1), r)
        self.assertEqual(os.listdir(os.path.dirname(self.out)), ["take.json"])
        self.assertEqual(stat.S_IMODE(os.stat(self.out).st_mode), 0o600)
        self.private(json.dumps([dry, r]) + self.log.getvalue() +
                     Path(self.journal_path).read_text())
        text = Path(self.out).read_text()
        self.assertIn(SPOKEN, text)  # speech is kept in the file
        for gone in (SUNG, PERSON, "Someone Else", ct.SILENCE):
            self.assertNotIn(gone, text)
        self.assertEqual([(x["start"], x["end"], x["withheld"], x["speaker"], x["segments"])
                          for x in r["ranges"]],
                         [(1.0, 4.0, False, "Speaker 1", 1), (5.0, 8.0, False, "Speaker 2", 1),
                          (12.0, 18.0, True, None, 1)])
        self.assertIn(r["ranges"][2]["kind"], ("sung", "music", "uncertain"))
        self.assertEqual(r["speakers"], {"Speaker 1": {"segments": 1, "seconds": 3.0},
                                         "Speaker 2": {"segments": 1, "seconds": 3.0}})
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_file_is_what_the_other_tools_read(self):
        self.export()
        words = cutlist.load_words(self.out)
        self.assertEqual([w["word"] for w in words][:3], ["the", SPOKEN, "wall"])
        self.assertEqual((words[0]["start"], len(words), words.audio_checked), (1.0, 9, True))
        self.assertEqual([(b["start"], b["end"]) for b in words.blocks], [(12.0, 18.0)])

    def test_ranges_are_paged(self):
        r = self.export(real=False, limit=2)
        self.assertEqual((r["total"], len(r["ranges"]), r["next_offset"]), (3, 2, 2))

    def test_a_screen_that_cannot_run_writes_nothing(self):
        def boom(*a):
            raise RuntimeError(SPOKEN)
        sk = guard._segkind()
        with mock.patch.object(sk, "load_audio", lambda p: None):
            self.refused("could not be decoded")
        with mock.patch.object(sk, "classify", boom):
            self.refused(r"screened \(RuntimeError\)")
        with mock.patch.object(guard, "_segkind", side_effect=guard.GuardError("not found")):
            self.refused("not found")

    def test_sound_that_is_not_the_transcribed_sound_is_refused(self):
        import numpy as np
        import segkind_synth as synth
        self.clip.props["Frames"] = "450"  # 18 s: a subclip of a 20 s file
        self.refused("cannot be lined up")
        self.clip.props["Frames"] = "500"
        synth.write_wav(self.media, np.zeros(20 * 16000))
        self.refused("no voice")
        self.clip.GetAudioMapping = lambda: json.dumps({"linked_audio": {"1": {"path": "/x"}}})
        self.refused("linked from another file")
        self.clip.GetAudioMapping = lambda: None
        self.refused("mapping could not be read")
        os.remove(self.media)
        self.refused("is offline")

    def test_a_transcription_that_does_not_fit_the_clip_is_refused(self):
        segs = self.clip.transcription["segments"]
        for bad in ({"start": tc(0, hours=0)}, {"end": tc(25)}, {"end": "01:00"},
                    {"start": SPOKEN}, {"words": [{"text": SPOKEN}]}, {"start": "01:00:01;00"}):
            with self.subTest(bad=bad), mock.patch.dict(segs[0], bad):
                self.refused("no transcript was written")
        self.clip.transcription = None
        self.refused("has no transcription")
        self.clip.transcription = {"segments": [segs[1]]}  # a pause and nothing else
        self.refused("holds no words")
        self.project.job = "Analyzing"
        self.refused("is transcribing")

    def test_a_file_that_exists_or_a_bad_path_is_refused(self):
        os.makedirs(os.path.dirname(self.out))
        Path(self.out).write_text("mine")
        with self.assertRaisesRegex(workflows.Refused, "never written over"):
            self.export()
        self.assertEqual(Path(self.out).read_text(), "mine")
        synced = os.path.join(self.dir, "synced")  # stands in for a folder iCloud syncs
        with mock.patch.object(snapshot, "_ICLOUD", (synced,)):
            for path, why in ((os.path.join(self.dir, "a.raw.json"), "unscreened"),
                              (os.path.join(self.dir, "a.txt"), "json"),
                              (str(HERE / "a.json"), "git working tree"),
                              (os.path.join(synced, "a.json"), "iCloud")):
                with self.assertRaisesRegex(workflows.Refused, why):
                    self.run_tool(action="export", path=path)

    def test_a_changed_transcription_or_a_bad_read_back_keeps_no_file(self):
        dry = self.export(real=False)
        first = self.clip.transcription["segments"][0]
        with mock.patch.dict(first, text="something else"):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call(TOOL, {"clip": "take.wav", "action": "export", "path": self.out,
                            "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        with mock.patch.object(guard, "load", side_effect=guard.GuardError(SPOKEN)):
            r = self.export()
        self.assertEqual((r["written"], r["exit_status"], os.path.exists(self.out)),
                         (False, 1, False))
        self.private(json.dumps(r))


class TestClock(unittest.TestCase):
    def clock(self, fps, start, **props):
        clip = rf.Clip("c", "id", {"FPS": fps, "Start TC": start, "Frames": "3000", **props})
        return ct._clock(clip)

    def test_timecodes_become_seconds_at_the_clips_own_rate(self):
        ntsc = Fraction(1800 * 1001, 30000)
        for fps, start, props, at, want in (
                (25.0, "01:00:00:00", {}, "01:00:02:05", Fraction(11, 5)),
                (23.976, "01:00:00:00", {}, "01:01:00:00", Fraction(1440 * 1001, 24000)),
                (29.97, "01:00:00:00", {"Drop frame": "0"}, "01:01:00:00", ntsc),
                # drop frame: labels 00 and 01 of minute 1 do not exist, so :02 is frame 1800
                (29.97, "01:00:00;00", {"Drop frame": "1"}, "01:01:00;02", ntsc),
                (29.97, "01:00:00:00", {"Drop frame": "1"}, "01:01:00:02", ntsc),
                (59.94, "00:00:00;00", {"Drop frame": "1"}, "00:10:00;00",
                 Fraction(35964 * 1001, 60000))):
            with self.subTest(fps=fps, start=start, **props):
                self.assertEqual(self.clock(fps, start, **props)[0](at), want)

    def test_a_count_that_is_open_is_refused(self):
        for fps, start, props, why in (
                (29.97, "01:00:00:00", {}, "two ways"),
                (29.97, "01:00:00;00", {"Drop frame": "0"}, "does not fit"),
                (29.97, "01:01:00;00", {"Drop frame": "1"}, "does not fit"),
                (25.0, "", {}, "no frame rate"), (None, "01:00:00:00", {}, "no frame rate"),
                (25.0, "01:00:00:30", {}, "does not fit")):
            with self.subTest(fps=fps, start=start, **props):
                with self.assertRaisesRegex(workflows.Refused, why):
                    self.clock(fps, start, **props)


if __name__ == "__main__":
    unittest.main()
