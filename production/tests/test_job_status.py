"""
Tests for job_status (rpresolve.resolve21.read_job), through the MCP server against the shared
Resolve fakes: each kind's answer comes back as Resolve gave it, a call that is missing, that
fails or that names no JobStatus is null with a reason and never 'Inactive', and nothing in
the project is touched.

The tool ran on Resolve Studio 21.2.2 on 2026-12-25 with no job under way and read Inactive for all
six kinds; the other status words are the stub's.

Run: /usr/bin/python3 -m unittest tests.test_job_status
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import api, resolve21  # noqa: E402


class TestJobStatus(unittest.TestCase):
    def setUp(self):
        rf.CALLS.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"RPRESOLVE_LOCK": os.path.join(tmp.name, "lock")})
        env.start()
        self.addCleanup(env.stop)
        self.project = rf.Project(timelines=[], current=None)
        self.resolve = rf.Resolve(self.project)
        for name in resolve21.JOB_CALLS.values():
            setattr(self.project, name, lambda: {"JobStatus": "Inactive"})

    def rows(self, **args):
        self.result = call("job_status", args, self.resolve)
        return {r["kind"]: r for r in self.result["rows"]}

    def test_every_kind_is_read_as_resolve_answers_it(self):
        running = {"JobStatus": "Analyzing", "CompletionPercentage": 40, "CurrentClipIndex": 1,
                   "TotalClips": 3, "EstimatedTimeRemaining": 12}
        self.project.GetTranscribeAudioStatus = lambda: running
        rows = self.rows()
        self.assertEqual(list(rows), ["transcription", "scene_cuts", "smart_reframe",
                                      "subtitles", "slate", "quick_export"])
        self.assertEqual((rows["transcription"]["status"], rows["transcription"]["reason"]),
                         (running, None))
        self.assertEqual(rows["scene_cuts"]["status"], {"JobStatus": "Inactive"})
        self.assertIn("transcription: Analyzing 40%; scene_cuts: Inactive", self.result["summary"])
        self.assertNotIn("NOT READ", self.result["summary"])
        self.assertEqual(rf.CALLS, [])

    def test_only_the_kinds_asked_for_are_read(self):
        self.project.GetSmartReframeStatus = lambda: self.fail("not asked for")
        self.assertEqual(list(self.rows(kinds=["scene_cuts"])), ["scene_cuts"])

    def test_a_status_that_was_not_read_is_null_with_the_reason(self):
        def lost():
            raise RuntimeError("gone")
        self.project.GetTranscribeAudioStatus = None  # as Resolve answers a call it lacks
        self.project.GetDetectSceneCutsStatus = lost
        self.project.GetSmartReframeStatus = lambda: None
        self.project.GetCreateSubtitlesFromAudioStatus = lambda: {}
        self.project.GetAnalyzeForSlateStatus = lambda: {"JobStatus": " "}
        rows = self.rows()
        for kind, reason in (("transcription", "no Project.GetTranscribeAudioStatus"),
                             ("scene_cuts", "RuntimeError: gone"), ("smart_reframe", "nothing"),
                             ("subtitles", "a dict with no JobStatus"),
                             ("slate", "a dict with no JobStatus")):
            self.assertIsNone(rows[kind]["status"], kind)
            self.assertIn(reason, rows[kind]["reason"])
        self.assertIn("5 NOT READ", self.result["summary"])
        self.assertEqual(self.result["summary"].count("Inactive"), 1)  # quick_export's own

    def test_another_open_project_and_an_unknown_kind_are_refused(self):
        with self.assertRaises(api.ProjectChanged):
            self.rows(project="Other")
        with self.assertRaisesRegex(AssertionError, "kinds"):
            self.rows(kinds=["render"])


if __name__ == "__main__":
    unittest.main()
