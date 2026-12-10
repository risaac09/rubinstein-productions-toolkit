"""
Tests for camera_bins: sorting one pool bin's clips into a bin per camera
(rpresolve.camerabins through the MCP handler) against the shared Resolve
fakes. detect is stubbed; nothing here runs ffprobe, exiftool or Resolve.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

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
from rpresolve import api, camerabins, workflows  # noqa: E402
from rpresolve.mcp import schema, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402
from test_clip_keywords import MetaClip  # noqa: E402

REG = server.build_registry()
P = "RP Automation Sandbox"


class Base(unittest.TestCase):
    def setUp(self):
        rf.CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.journal = os.path.join(self.dir, "logs", "writes.jsonl")
        env = mock.patch.dict(os.environ, {"RPRESOLVE_MCP_JOURNAL": self.journal,
                                           "RPRESOLVE_LOCK": os.path.join(self.dir, "lock")})
        env.start()
        self.addCleanup(env.stop)

        def f(name):
            path = os.path.join(self.dir, name)
            Path(path).write_bytes(b"x")
            return path
        self.a = MetaClip("A001.braw", "id-a", f("A001.braw"), {"Camera Type": "Pocket 6K"})
        self.b = MetaClip("B001.MP4", "id-b", f("B001.MP4"))  # no metadata: detect names it
        self.c = MetaClip("C001.MOV", "id-c", f("C001.MOV"))  # detect finds nothing
        self.snd = MetaClip("ZOOM0001.WAV", "id-s", f("ZOOM0001.WAV"))
        self.snd.props["Type"] = "Audio"
        self.tl = rf.Clip("Edit [auto]", "id-t", {"Type": "Timeline"})
        self.still = MetaClip("ramp.tif", "id-r", f("ramp.tif"))
        self.still.props["Type"] = "Still"
        self.off = MetaClip("GONE.MOV", "id-g", os.path.join(self.dir, "gone", "GONE.MOV"))
        self.keep = MetaClip("K001.MOV", "id-k", f("K001.MOV"), {"Camera Type": "Pocket 6K"})
        self.source = rf.Folder("Source", subs=[rf.Folder("Pocket 6K")])
        self.root = rf.Folder("Master", clips=[self.a, self.b, self.c, self.snd, self.tl, self.off,
                                                     self.still],
                              subs=[rf.Folder("Selects", clips=[self.keep]), self.source])
        self.project = rf.Project(root=self.root)
        self.resolve = rf.Resolve(self.project)
        self.probed = []
        self.cameras = {self.b.props["File Path"]: {"camera": "DJI Osmo Action 5", "profile": "D-Log M"},
                        self.c.props["File Path"]: {"camera": "", "profile": "review"}}
        detect = mock.patch.object(camerabins.rpdetect, "detect_paths", self.detect)
        detect.start()
        self.addCleanup(detect.stop)

    def detect(self, paths):
        self.probed += list(paths)
        return [{"path": p, **self.cameras[p]} for p in paths if p in self.cameras], []

    def events(self):
        if not os.path.exists(self.journal):
            return []
        with open(self.journal) as f:
            return [json.loads(line) for line in f]

    def run_tool(self, **args):
        tool = REG.get("camera_bins")
        a = schema.coerce(tool.input_schema, {"project": P, **args})
        errors = schema.validate(tool.input_schema, a)
        self.assertFalse(errors, errors)
        return tool.handler(schema.with_defaults(tool.input_schema, a),
                            ToolContext(session=rf.Session(self.resolve)))

    def real(self, **args):
        dry = self.run_tool(**args)
        return dry, self.run_tool(dry_run=False, plan_sha=dry["plan_sha"], **args)

    def names(self, *path):
        f = self.root
        for p in path:
            f = next(s for s in f.subs if s.name == p)
        return sorted(c.name for c in f.clips)


class TestCameraBins(Base):
    def test_registered_as_a_write_with_a_required_project(self):
        tool = REG.get("camera_bins")
        self.assertFalse(tool.annotations["readOnlyHint"])
        self.assertEqual(tool.input_schema["required"], ["project"])
        self.assertTrue(tool.input_schema["properties"]["dry_run"]["default"])

    def test_dry_run_moves_and_journals_nothing_and_warns(self):
        dry = self.run_tool()
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual(self.events(), [])
        by = {r["name"]: r for r in dry["results"]}
        self.assertEqual((by["A001.braw"]["bin"], by["A001.braw"]["from"]),
                         ("Source/Pocket 6K", "metadata 'Camera Type'"))
        self.assertEqual((by["B001.MP4"]["bin"], by["B001.MP4"]["from"]),
                         ("Source/DJI Osmo Action 5", "detect"))
        self.assertEqual(by["C001.MOV"]["bin"], "Source/Unknown")
        self.assertEqual(by["ZOOM0001.WAV"]["result"], "skipped")
        self.assertEqual(by["Edit [auto]"]["result"], "skipped")
        self.assertIn("sound", by["ZOOM0001.WAV"]["reason"])
        self.assertIn("Still clip, not video", by["ramp.tif"]["reason"])
        self.assertEqual(by["GONE.MOV"]["result"], "offline")
        self.assertEqual(dry["would_create"], ["Source/DJI Osmo Action 5", "Source/Unknown"])
        self.assertTrue(dry["summary"].startswith("WARNING: 3 clip(s) move out of 'Master'"),
                        dry["summary"])
        self.assertEqual(dry["exit_status"], 2)  # the offline clip is left and reported
        # detect is asked only about online clips with no camera metadata
        self.assertEqual(sorted(self.probed), sorted([self.b.props["File Path"],
                                                      self.c.props["File Path"]]))

    def test_real_run_snapshots_moves_reuses_bins_and_reads_back(self):
        dry, real = self.real()
        self.assertEqual(self.names("Source", "Pocket 6K"), ["A001.braw"])
        self.assertEqual(self.names("Source", "DJI Osmo Action 5"), ["B001.MP4"])
        self.assertEqual(self.names("Source", "Unknown"), ["C001.MOV"])
        self.assertEqual(sorted(c.name for c in self.root.clips),
                         ["Edit [auto]", "GONE.MOV", "ZOOM0001.WAV", "ramp.tif"])
        self.assertEqual(self.names("Selects"), ["K001.MOV"])  # a sub-bin is never touched
        self.assertEqual([s.name for s in self.source.subs],  # one Pocket 6K, reused
                         ["Pocket 6K", "DJI Osmo Action 5", "Unknown"])
        self.assertEqual(real["created"], ["Source/DJI Osmo Action 5", "Source/Unknown"])
        self.assertEqual(len(real["moved"]), 3)
        self.assertEqual([e["event"] for e in self.events()],
                         ["started", "snapshot", "undo", "finished"])
        self.assertTrue(real["snapshot"][0]["path"].endswith(".drp"))
        undo = next(e for e in self.events() if e["event"] == "undo")
        self.assertIn("Master", json.dumps(undo))
        self.assertFalse([c for c in rf.CALLS if c[1].startswith("Delete")])

    def test_a_second_run_has_nothing_to_move(self):
        self.real()
        rf.CALLS.clear()
        dry = self.run_tool()
        self.assertEqual(dry.get("bins"), {})
        self.assertNotIn("warnings", dry)

    def test_a_missing_parent_is_made_and_a_sub_bin_can_be_the_source(self):
        dry, real = self.real(folder="Selects", parent="Cameras")
        self.assertEqual(real["created"], ["Cameras/Pocket 6K"])
        self.assertEqual(self.names("Cameras", "Pocket 6K"), ["K001.MOV"])
        self.assertEqual(self.names("Selects"), [])
        self.assertEqual([s.name for s in self.root.subs], ["Selects", "Source", "Cameras"])

    def test_key_empty_and_detect_off(self):
        dry = self.run_tool(key="", detect=False)
        self.assertEqual({r["bin"] for r in dry["results"] if r["result"] == "planned"},
                         {"Source/Unknown"})
        self.assertEqual(self.probed, [])

    def test_detect_derived_or_proxy_is_left(self):
        self.cameras[self.c.props["File Path"]] = {"camera": "camera proxy", "profile": "proxy"}
        dry = self.run_tool()
        c = next(r for r in dry["results"] if r["name"] == "C001.MOV")
        self.assertEqual(c["result"], "left")
        self.assertIn("proxy", c["reason"])

    def test_refusals(self):
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            self.run_tool(dry_run=False)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(dry_run=False, plan_sha="0" * 64)
        with self.assertRaisesRegex(workflows.Refused, "no bin 'Nope'"):
            self.run_tool(folder="Nope")
        with self.assertRaisesRegex(workflows.Refused, "one bin name"):
            self.run_tool(parent="A/B")
        self.source.subs.append(rf.Folder("Pocket 6K"))
        with self.assertRaisesRegex(workflows.Refused, "more than one bin named 'Pocket 6K'"):
            self.run_tool()
        self.root.subs.append(rf.Folder("Source"))
        with self.assertRaisesRegex(workflows.Refused, "more than one bin named 'Source'"):
            self.run_tool()
        with self.assertRaisesRegex(api.ResolveAPIError, "project"):
            self.run_tool(project="Other")
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_stale_plan_moves_nothing(self):
        dry = self.run_tool()
        self.b.meta["Camera Type"] = "Something else"
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(dry_run=False, plan_sha=dry["plan_sha"])
        self.assertFalse([c for c in rf.CALLS if c[1] == "MoveClips"])

    def test_a_move_that_does_not_read_back_fails(self):
        self.project.GetMediaPool().move_stuck = True
        dry, real = self.real()
        self.assertEqual(real["exit_status"], 1)
        self.assertTrue(all(r["result"].startswith("FAILED") for r in real["results"]
                            if r["bin"]), real["results"])
        self.assertIn("PROBLEMS", real["summary"])

    def test_a_refused_move_fails(self):
        self.project.GetMediaPool().move_ok = False
        dry, real = self.real()
        self.assertEqual(real["exit_status"], 1)
        self.assertIn("MoveClips returned false", real["summary"])


if __name__ == "__main__":
    unittest.main()
