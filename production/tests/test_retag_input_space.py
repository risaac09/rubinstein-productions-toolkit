"""
Tests for retag_input_space: detect's Input Color Space and Data Level onto clips
already in the pool (rpresolve.retag through the MCP handler) against the shared
Resolve fakes. detect is stubbed; nothing here runs ffprobe, exiftool or Resolve.
Clip names and files are synthetic.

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
from rpresolve import api, detect, retag, workflows  # noqa: E402
from rpresolve.mcp import schema, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402

REG = server.build_registry()
P = "RP Automation Sandbox"
SCENE = "Rec.709 (Scene)"


class TagClip(rf.Clip):
    """A pool clip whose SetClipProperty lands, except for the keys in `stuck`."""
    stuck = ()

    def __init__(self, name, uid, path, ics="Project", level="Auto", kind="Video + Audio"):
        super().__init__(name, uid, {"File Path": path, "Type": kind,
                                     "Input Color Space": ics, "Data Level": level})

    def SetClipProperty(self, key, value):
        rf._log(self, "SetClipProperty", self.name, key, value)
        if key not in self.stuck:
            self.props[key] = value
        return True


def drow(path, cs=detect.CS_VLOG, profile="V-Log", level="full", note=""):
    return {"path": path, "camera": "Test Cam", "profile": profile, "input_color_space": cs,
            "data_level": level, "vfr": "no", "confidence": "high" if cs else "low",
            "rule": "4", "note": note}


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
        self.log = TagClip("LOG1.MOV", "id-log", f("LOG1.MOV"), ics=SCENE)      # wrong tag
        self.ok = TagClip("LOG2.MOV", "id-ok", f("LOG2.MOV"), ics=detect.CS_VLOG, level="Full")
        self.lvl = TagClip("LOG3.MOV", "id-lvl", f("LOG3.MOV"), ics=detect.CS_VLOG)  # level only
        self.rev = TagClip("REV1.MP4", "id-rev", f("REV1.MP4"))                  # detect: review
        self.bad = TagClip("BAD1.MOV", "id-bad", f("BAD1.MOV"))                  # detect: corrupt
        self.raw = TagClip("RAW1.braw", "id-raw", f("RAW1.braw"))
        self.off = TagClip("GONE.MOV", "id-off", os.path.join(self.dir, "gone", "GONE.MOV"))
        self.snd = TagClip("SND1.WAV", "id-snd", f("SND1.WAV"), kind="Audio")
        self.tl = rf.Clip("Edit [auto]", "id-t", {"Type": "Timeline"})
        self.rows = {self.log.props["File Path"]: drow(self.log.props["File Path"]),
                     self.ok.props["File Path"]: drow(self.ok.props["File Path"]),
                     self.lvl.props["File Path"]: drow(self.lvl.props["File Path"]),
                     self.rev.props["File Path"]: drow(self.rev.props["File Path"], cs="",
                                                       profile="review", note="no colour tag"),
                     self.bad.props["File Path"]: drow(self.bad.props["File Path"], cs="",
                                                       profile=detect.CORRUPT, level="unknown")}
        self.cams = rf.Folder("Test Cam", clips=[self.ok, self.lvl, self.rev, self.bad, self.raw])
        self.root = rf.Folder("Master", clips=[self.log, self.off, self.snd, self.tl],
                              subs=[rf.Folder("Source", subs=[self.cams])])
        self.graded = rf.Item("LOG1.MOV", 0, 100, clip=self.log,
                              nodes=(("EXP", "", None), ("WB", "", None)))
        self.plain = rf.Item("LOG3.MOV", 100, 200, clip=self.lvl)
        self.timeline = rf.Timeline("Grade", "tl-1",
                                    tracks={"video": [[self.graded, self.plain]], "audio": [[]]})
        self.project = rf.Project(root=self.root, timelines=[self.timeline])
        self.resolve = rf.Resolve(self.project)
        self.probed = []
        stub = mock.patch.object(retag.rpdetect, "detect_paths", self.detect)
        stub.start()
        self.addCleanup(stub.stop)

    def detect(self, paths):
        self.probed += list(paths)
        return [self.rows[p] for p in paths if p in self.rows], []

    def events(self):
        if not os.path.exists(self.journal):
            return []
        with open(self.journal) as f:
            return [json.loads(line) for line in f]

    def run_tool(self, **args):
        tool = REG.get("retag_input_space")
        a = schema.coerce(tool.input_schema, {"project": P, **args})
        errors = schema.validate(tool.input_schema, a)
        self.assertFalse(errors, errors)
        return tool.handler(schema.with_defaults(tool.input_schema, a),
                            ToolContext(session=rf.Session(self.resolve)))

    def real(self, **args):
        dry = self.run_tool(**args)
        return dry, self.run_tool(dry_run=False, plan_sha=dry["plan_sha"], **args)

    def writes(self):
        return [c[2] for c in rf.CALLS if c[1] == "SetClipProperty"]


class TestRetag(Base):
    def test_registered_as_a_write_with_a_required_project(self):
        tool = REG.get("retag_input_space")
        self.assertFalse(tool.annotations["readOnlyHint"])
        self.assertEqual(tool.input_schema["required"], ["project"])
        self.assertTrue(tool.input_schema["properties"]["dry_run"]["default"])

    def test_dry_run_lists_current_proposed_and_why_and_writes_nothing(self):
        dry = self.run_tool()
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual(self.events(), [])
        by = {r["name"]: r for r in dry["results"]}
        log = by["LOG1.MOV"]
        self.assertEqual(log["result"], "planned")
        self.assertEqual(log["current"], {"input_color_space": SCENE, "data_level": "Auto"})
        self.assertEqual(log["proposed"], {"input_color_space": detect.CS_VLOG, "data_level": "Full"})
        self.assertIn("V-Log (rule 4, high confidence)", log["why"])
        self.assertEqual(log["bin"], "Master")
        self.assertEqual(by["LOG2.MOV"]["result"], "already tagged")
        self.assertEqual((by["LOG3.MOV"]["result"], by["LOG3.MOV"]["bin"]),
                         ("planned", "Source/Test Cam"))
        self.assertEqual(retag.describe(by["LOG3.MOV"]), "LOG3.MOV: Data Level Auto -> Full")
        self.assertEqual(by["REV1.MP4"]["result"], "needs a person")
        self.assertIn("no colour tag", by["REV1.MP4"]["reason"])
        self.assertEqual(by["BAD1.MOV"]["result"], "needs a person")
        self.assertIn("corrupt", by["BAD1.MOV"]["reason"])
        self.assertEqual(by["RAW1.braw"]["result"], "refused")
        self.assertIn("camera RAW", by["RAW1.braw"]["reason"])
        self.assertEqual(by["GONE.MOV"]["result"], "offline")
        self.assertEqual(by["SND1.WAV"]["result"], "skipped")
        self.assertEqual(by["Edit [auto]"]["result"], "skipped")
        # detect reads only online, non-RAW files with picture
        self.assertNotIn(self.raw.props["File Path"], self.probed)
        self.assertNotIn(self.off.props["File Path"], self.probed)
        self.assertEqual(dry["exit_status"], 2)
        s = dry["summary"]
        self.assertTrue(s.startswith("WARNING: 2 clip(s) in 'Master' change their input tags"), s)
        self.assertIn("WARNING: 'LOG1.MOV' is graded (Grade V1 #1): its look changes", s)
        self.assertNotIn("'LOG3.MOV' is graded", s)  # a default graph is not a grade
        self.assertIn(f"would retag LOG1.MOV: Input Color Space {SCENE} -> {detect.CS_VLOG}, "
                      "Data Level Auto -> Full", s)
        self.assertIn("NEEDS A PERSON (detect could not pin): REV1.MP4, BAD1.MOV", s)
        self.assertIn(dry["plan_sha"], s)

    def test_real_run_snapshots_journals_writes_and_reads_back(self):
        dry, real = self.real()
        self.assertEqual(self.log.props["Input Color Space"], detect.CS_VLOG)
        self.assertEqual(self.log.props["Data Level"], "Full")
        self.assertEqual(self.lvl.props["Data Level"], "Full")
        self.assertEqual(self.writes(), [("LOG1.MOV", "Input Color Space", detect.CS_VLOG),
                                         ("LOG1.MOV", "Data Level", "Full"),
                                         ("LOG3.MOV", "Data Level", "Full")])
        for untouched in (self.ok, self.rev, self.bad, self.raw, self.off):
            self.assertNotIn(untouched.name, [w[0] for w in self.writes()])
        self.assertEqual([e["event"] for e in self.events()],
                         ["started", "snapshot", "undo", "finished"])
        self.assertTrue(real["snapshot"][0]["path"].endswith(".drp"))
        undo = next(e for e in self.events() if e["event"] == "undo")
        self.assertIn(SCENE, json.dumps(undo))
        self.assertEqual(real["counts"]["retagged"], 2)
        self.assertEqual(real["exit_status"], 2)  # the review, corrupt, RAW and offline rows
        self.assertIn("each tag read back", real["summary"])
        names = [c[1] for c in rf.CALLS]
        self.assertLess(names.index("ExportProject"), names.index("SetClipProperty"))

    def test_a_second_run_has_nothing_to_do(self):
        self.real()
        rf.CALLS.clear()
        dry = self.run_tool()
        self.assertNotIn("planned", dry["counts"])
        self.assertNotIn("warnings", dry)

    def test_clips_and_folder_narrow_the_walk(self):
        dry = self.run_tool(clips=["id-log"])
        self.assertEqual([r["name"] for r in dry["results"]], ["LOG1.MOV"])
        self.assertEqual(self.probed, [self.log.props["File Path"]])
        dry = self.run_tool(folder="Source", clips=["LOG3.MOV", "LOG1.MOV"])
        by = {r["name"]: r["result"] for r in dry["results"]}
        self.assertEqual(by, {"LOG1.MOV": "not found", "LOG3.MOV": "planned"})
        self.cams.clips.append(TagClip("LOG3.MOV", "id-twin", self.lvl.props["File Path"]))
        dry = self.run_tool(clips=["LOG3.MOV"])
        self.assertEqual(dry["results"][0]["result"], "ambiguous")

    def test_a_person_answer_on_the_card_counts(self):
        answered = dict(self.rows[self.rev.props["File Path"]], profile="HLG",
                        input_color_space=detect.CS_HLG, answer="person",
                        note="HLG by a person's answer on the card record")
        with mock.patch.object(retag, "with_answers",
                               lambda rows: [answered if r["path"] == answered["path"] else r
                                             for r in rows]):
            dry = self.run_tool(clips=["id-rev"])
        r = dry["results"][0]
        self.assertEqual((r["result"], r["proposed"]["input_color_space"]), ("planned", detect.CS_HLG))
        self.assertIn("person's answer", r["why"])

    def test_derived_and_unknown_range(self):
        p = self.rev.props["File Path"]
        self.rows[p] = drow(p, cs="", profile="derived")
        self.rows[self.log.props["File Path"]]["data_level"] = "unknown"
        by = {r["name"]: r for r in self.run_tool()["results"]}
        self.assertEqual(by["REV1.MP4"]["result"], "left")
        self.assertIn("derived", by["REV1.MP4"]["reason"])
        self.assertEqual(by["LOG1.MOV"]["proposed"]["data_level"], "")
        self.assertIn("Data Level stays", by["LOG1.MOV"]["reason"])

    def test_a_braw_fourcc_in_another_container_is_refused(self):
        p = self.log.props["File Path"]
        self.rows[p] = drow(p, cs=detect.CS_CAMERA_RAW, profile="BRAW")
        r = self.run_tool(clips=["id-log"])["results"][0]
        self.assertEqual(r["result"], "refused")

    def test_refusals(self):
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            self.run_tool(dry_run=False)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(dry_run=False, plan_sha="0" * 64)
        with self.assertRaisesRegex(workflows.Refused, "no bin 'Nope'"):
            self.run_tool(folder="Nope")
        with self.assertRaisesRegex(api.ResolveAPIError, "project"):
            self.run_tool(project="Other")
        self.project.settings["colorScienceMode"] = "davinciYRGB"
        with self.assertRaisesRegex(workflows.Refused, "colorScienceMode is 'davinciYRGB'"):
            self.run_tool()
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_stale_plan_writes_nothing(self):
        dry = self.run_tool()
        self.log.props["Input Color Space"] = "Rec.709 Gamma 2.4"  # someone retagged it by hand
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(dry_run=False, plan_sha=dry["plan_sha"])
        self.assertEqual(self.writes(), [])

    def test_a_grade_added_after_the_dry_run_makes_the_plan_stale(self):
        dry = self.run_tool()
        self.plain.graph.nodes[:] = [("LOOK", "", None)]
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(dry_run=False, plan_sha=dry["plan_sha"])

    def test_a_tag_that_does_not_stick_fails(self):
        self.log.stuck = ("Input Color Space",)
        dry, real = self.real()
        r = next(x for x in real["results"] if x["name"] == "LOG1.MOV")
        self.assertTrue(r["result"].startswith("FAILED"), r)
        self.assertEqual(real["exit_status"], 1)
        self.assertIn("PROBLEMS: LOG1.MOV", real["summary"])
        self.assertEqual(self.lvl.props["Data Level"], "Full")  # the others still go on

    def test_a_second_write_that_moves_the_first_fails(self):
        def set_and_reset(clip, key, value):
            rf._log(clip, "SetClipProperty", clip.name, key, value)
            clip.props[key] = value
            if key == "Data Level":
                clip.props["Input Color Space"] = SCENE  # as if the level write reset the space
            return True
        with mock.patch.object(TagClip, "SetClipProperty", set_and_reset):
            dry, real = self.real(clips=["id-log"])
        self.assertIn("is not Panasonic V-Gamut/V-Log", real["results"][0]["result"])
        self.assertEqual(real["exit_status"], 1)


if __name__ == "__main__":
    unittest.main()
