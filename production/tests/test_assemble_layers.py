"""Tests for assemble_timeline placing cutaways, overlays and sfx on Resolve tracks."""

import json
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
from rpresolve import cmd_assemble as a, musicbed  # noqa: E402
from rpresolve.workflows import Refused  # noqa: E402


class TestAssembleLayers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.a = os.path.join(self.dir, "A001.MOV")
        self.b = os.path.join(self.dir, "B002.MOV")
        self.ov = os.path.join(self.dir, "title.png")
        self.sfx = os.path.join(self.dir, "whoosh.wav")
        for p in (self.a, self.b, self.ov, self.sfx):
            Path(p).write_bytes(b"stub")
        self.manifest = {
            "version": 2, "speech": False, "fps": 24,
            "sources": [{"id": "s1", "path": self.a}],
            "clips": [{"name": "cut", "spans": [{"source": "s1", "in": 0.0, "out": 2.0}]}],
            "cutaways": [{"path": self.b, "in": 0.5, "out": 1.5, "frame": 10}],
            "overlays": [{"path": self.ov, "frame": 4, "frames": 12}],
            "sfx": [{"path": self.sfx, "frame": 8}],
        }
        self.mpath = os.path.join(self.dir, "manifest.json")
        Path(self.mpath).write_text(json.dumps(self.manifest), encoding="utf-8")

        rf.CALLS.clear()
        rf.IMPORT_PROPS.clear()
        for p in (self.a, self.b):
            rf.IMPORT_PROPS[p] = {"FPS": "24", "Resolution": "3840x2160"}
        rf.IMPORT_PROPS[self.ov] = {"FPS": "24", "Resolution": "3840x2160"}
        rf.IMPORT_PROPS[self.sfx] = {"FPS": "24", "Frames": "12"}
        self.here = rf.Timeline("Where", "tl-here")
        self.project = rf.Project(timelines=[self.here], current=self.here)
        self.project.settings["timelineFrameRate"] = "24"
        self.project.settings["colorScienceMode"] = "davinciYRGBColorManagedv2"
        self.resolve = rf.Resolve(self.project, page="cut")

    def tearDown(self):
        rf.IMPORT_PROPS.clear()
        self.tmp.cleanup()

    def test_cutaways_overlays_and_sfx_land_on_separate_tracks_and_read_back(self):
        with mock.patch("rpresolve.cmd_assemble.rpdetect.detect_paths", return_value=([], [])):
            dry = a.apply_assemble(self.resolve, self.project.GetName(), "Layers [auto]", self.mpath, dry_run=True)
            self.assertEqual(dry["exit_status"], 0)
            real = a.apply_assemble(self.resolve, self.project.GetName(), "Layers [auto]", self.mpath,
                                    dry_run=False, expect_sha=dry["plan_sha"])
        self.assertEqual(real["exit_status"], 0, real["problems"])
        self.assertEqual(len(real["cutaways"]), 1)
        self.assertEqual((real["cutaways"][0]["track"], real["cutaways"][0]["start"], real["cutaways"][0]["frames"]),
                         (2, 10, 24))
        self.assertEqual(len(real["overlays"]), 1)
        self.assertEqual((real["overlays"][0]["track"], real["overlays"][0]["start"], real["overlays"][0]["frames"]),
                         (3, 4, 12))
        self.assertEqual(len(real["sfx"]), 1)
        self.assertEqual((real["sfx"][0]["track"], real["sfx"][0]["start"], real["sfx"][0]["frames"]),
                         (1, 8, 12))

    def test_still_overlay_trimmed_with_set_end_when_resolve_inserts_default_length(self):
        orig_append = self.project.GetMediaPool().AppendToTimeline

        def still_append(infos):
            items = orig_append(infos) or []
            for info, it in zip(infos, items):
                if info.get("trackIndex") == 3:
                    # Simulate Resolve inserting a PNG at its 125-frame default still duration
                    it.end = it.start + 125
                    it.SetEnd = lambda end_f, _it=it: setattr(_it, "end", int(end_f)) or True
            return items

        with mock.patch("rpresolve.cmd_assemble.rpdetect.detect_paths", return_value=([], [])), \
                mock.patch.object(self.project.GetMediaPool(), "AppendToTimeline", side_effect=still_append):
            dry = a.apply_assemble(self.resolve, self.project.GetName(), "StillTrim [auto]", self.mpath, dry_run=True)
            real = a.apply_assemble(self.resolve, self.project.GetName(), "StillTrim [auto]", self.mpath,
                                    dry_run=False, expect_sha=dry["plan_sha"])
        self.assertEqual(real["exit_status"], 0, real["problems"])
        self.assertEqual((real["overlays"][0]["start"], real["overlays"][0]["frames"]), (4, 12))

    def test_missing_cutaway_or_overlay_refuses_before_resolve(self):
        os.remove(self.ov)
        with self.assertRaisesRegex(Refused, "not on this machine.*title.png"):
            a.apply_assemble(self.resolve, self.project.GetName(), "Layers [auto]", self.mpath, dry_run=True)

    def test_excluded_cutaway_is_refused(self):
        ex = os.path.join(self.dir, "exclude.json")
        Path(ex).write_text(json.dumps({"takes": ["B002"]}), encoding="utf-8")
        with self.assertRaisesRegex(Refused, "excluded take.*B002"):
            a.plan(self.mpath, exclude=ex)


if __name__ == "__main__":
    unittest.main()
