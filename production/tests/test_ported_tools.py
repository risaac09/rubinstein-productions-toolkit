"""
Tests for the tools ported in part from samuelgursky/davinci-resolve-mcp: cdl_apply,
copy_grade, color_versions (rpresolve.gradewrite), export_frame (rpresolve.framewrite) and
fusion_title (rpresolve.titlewrite), through the MCP server against the shared Resolve
fakes: dry run then plan_sha, the write read back, the journal, the refusals, a leak onto
another timeline, and on a timeline not ending [auto] the warning and the snapshot taken
first (a failed snapshot writes nothing).

Run: /usr/bin/python3 -m unittest tests.test_ported_tools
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
from test_reframe_apply import call  # noqa: E402
from rpresolve import gradewrite, snapshot, workflows  # noqa: E402

NEUTRAL = {"Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"}
WARM = {"index": 1, "slope": [1.1, 1.0, 0.9], "offset": [0.01, 0.0, -0.01],
        "power": [1.0, 1.0, 1.0], "saturation": 0.9}


class Group:
    def __init__(self, name): self.name = name
    def GetName(self): return self.name


class TextTool:
    def __init__(self):
        self.inputs = {"StyledText": "Custom Title", "Center": {1: 0.5, 2: 0.5}}

    def SetInput(self, key, value):
        rf.CALLS.append(("Tool", "SetInput", (key, value)))
        self.inputs[key] = value
        return True

    def GetInput(self, key): return self.inputs.get(key)


class Comp:
    def __init__(self): self.tool = TextTool()
    def GetToolList(self, selected, reg=None): return {1: self.tool} if reg == "TextPlus" else {}


class GItem(rf.Item):
    """An item with the colour calls: CDL per node, versions, takes, a colour group."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.cdls, self.versions = {}, ["Version 1"]
        self.version = {"versionName": "Version 1", "versionType": 0}
        self.takes = self.take = 0
        self.group, self.comps, self.on_set_cdl = None, [], None

    def SetCDL(self, c):
        rf.CALLS.append(("Item", "SetCDL", (dict(c),)))
        if self.on_set_cdl:
            return self.on_set_cdl(c)
        n = int(c["NodeIndex"])
        if not all(isinstance(v, str) for v in c.values()) or not 1 <= n <= len(self.graph.nodes):
            return False
        self.cdls = {**self.cdls, n: {k: c[k] for k in NEUTRAL}}  # a new dict: copies keep theirs
        return True

    def GetCDL(self, n): return dict(self.cdls.get(n, NEUTRAL))

    def CopyGrades(self, items):
        rf.CALLS.append(("Item", "CopyGrades", tuple(i.uid for i in items)))
        for i in items:
            i.graph = rf.Graph(list(self.graph.nodes))
            i.cdls = dict(self.cdls)
        return True

    def GetVersionNameList(self, kind): return list(self.versions) if kind == 0 else []

    def AddVersion(self, name, kind):
        rf.CALLS.append(("Item", "AddVersion", (name, kind)))
        self.versions = self.versions + [name]
        return True

    def LoadVersionByName(self, name, kind):
        rf.CALLS.append(("Item", "LoadVersionByName", (name, kind)))
        if name not in self.versions:
            return False
        self.version = {"versionName": name, "versionType": kind}
        return True

    def GetTakesCount(self): return self.takes
    def GetSelectedTakeIndex(self): return self.take

    def SelectTakeByIndex(self, i):
        rf.CALLS.append(("Item", "SelectTakeByIndex", (i,)))
        self.take = i
        return True

    def GetColorGroup(self): return self.group

    def AssignToColorGroup(self, g):
        rf.CALLS.append(("Item", "AssignToColorGroup", (g.GetName(),)))
        self.group = g
        return True

    def GetFusionCompCount(self): return len(self.comps)
    def GetFusionCompByIndex(self, i): return self.comps[i - 1]


class GTimeline(rf.Timeline):
    """A timeline with ExportFrame (which moves the playhead, to test the put back) and
    InsertFusionTitleIntoTimeline (a Text+ item at the playhead on V2)."""

    def ExportFrame(self, frame, opts):
        rf.CALLS.append(("Timeline", "ExportFrame", (frame, dict(opts))))
        self.playhead = "00:59:00:00"
        with open(opts["filePath"], "wb") as f:
            f.write(b"\xff\xd8 frame")
        return {"success": True, "width": 1920, "height": 1080}

    def InsertFusionTitleIntoTimeline(self, name):
        rf.CALLS.append(("Timeline", "InsertFusionTitleIntoTimeline", (name,)))
        h, m, s, f = (int(x) for x in self.playhead.split(":"))
        at = ((h * 60 + m) * 60 + s) * int(self.fps) + f
        it = GItem(name, at, at + 125)
        it.comps = [Comp()]
        while len(self.tracks["video"]) < 2:
            self.tracks["video"].append([])
        self.tracks["video"][1].append(it)
        return it


class Base(unittest.TestCase):
    def setUp(self):
        rf.CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.journal_path = os.path.join(self.dir, "writes.jsonl")
        env = mock.patch.dict(os.environ, {"RPRESOLVE_MCP_JOURNAL": self.journal_path,
                                           "RPRESOLVE_LOCK": os.path.join(self.dir, "lock")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.a, self.b = rf.Clip("A001", "clip-a"), rf.Clip("B001", "clip-b")
        self.items = [GItem("A001", 86400, 86500, self.a), GItem("B001", 86500, 86600, self.b),
                      GItem("A001", 86600, 86700, self.a)]
        self.look = GTimeline("Look [auto]", "tl-look", 25.0, 86400, 86700,
                              {"video": [self.items], "audio": [[]]})
        self.other = GItem("A001", 86400, 86500, self.a)
        self.edit = GTimeline("Edit", "tl-edit", 25.0, 86400, 86500,
                              {"video": [[self.other]], "audio": [[]]})
        self.project = rf.Project(timelines=[self.look, self.edit], current=self.edit)
        self.resolve = rf.Resolve(self.project)

    def run_tool(self, name, args):
        dry = call(name, args, self.resolve)
        return dry, call(name, {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                         self.resolve)

    def journal(self):
        if not os.path.exists(self.journal_path):
            return []
        with open(self.journal_path) as f:
            return [json.loads(line)["event"] for line in f]

    def names(self):
        return [c[1] for c in rf.CALLS]


class TestCdlApply(Base):
    ARGS = {"timeline": "Look [auto]", "items": [WARM]}

    def test_dry_run_then_real_run_sets_text_values_and_reads_back(self):
        dry = call("cdl_apply", self.ARGS, self.resolve)
        self.assertNotIn("SetCDL", self.names())
        self.assertEqual(dry["targets"][0]["current"], gradewrite.IDENTITY)
        self.assertIn("would set the CDL of 1 item(s)", dry["summary"])
        real = call("cdl_apply", {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        sent = [c[2][0] for c in rf.CALLS if c[1] == "SetCDL"][0]
        self.assertEqual(sent, {"NodeIndex": "1", "Slope": "1.1 1 0.9", "Offset": "0.01 0 -0.01",
                                "Power": "1 1 1", "Saturation": "0.9"})
        self.assertEqual([r["ok"] for r in real["results"]], [True])
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertEqual(self.journal(), ["started", "finished"])
        again = call("cdl_apply", self.ARGS, self.resolve)
        self.assertEqual((again["targets"], len(again["unchanged"])), ([], 1))

    def test_a_value_left_out_keeps_the_nodes_own(self):
        self.items[0].cdls = {1: {"Slope": "2 2 2", "Offset": "0 0 0", "Power": "1 1 1",
                                  "Saturation": "1"}}
        dry = call("cdl_apply", {**self.ARGS, "items": [{"index": 1, "saturation": 0.5}]},
                   self.resolve)
        self.assertEqual(dry["targets"][0]["cdl"]["slope"], [2.0, 2.0, 2.0])
        self.assertIn("not neutral and is replaced", dry["warnings"][0])

    def test_refusals(self):
        cases = [({"index": 1, "node": 2, "saturation": 1.2}, "1 node\\(s\\)"),
                 ({"index": 1}, "nothing to set"),
                 ({"index": 4, "saturation": 1.2}, "no item\\(s\\) \\[4\\]")]
        for entry, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("cdl_apply", {**self.ARGS, "items": [entry]}, self.resolve)
        self.items[0].version = {"versionName": "Shared", "versionType": 1}
        with self.assertRaisesRegex(workflows.Refused, "remote"):
            call("cdl_apply", self.ARGS, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call("cdl_apply", {**self.ARGS, "dry_run": False}, self.resolve)

    def test_a_refused_set_and_a_leak_fail_the_run(self):
        self.items[0].on_set_cdl = lambda c: False
        _, real = self.run_tool("cdl_apply", self.ARGS)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))

        def leaky(c):
            self.other.cdls = {1: dict(NEUTRAL, Slope="3 3 3")}
            self.items[0].on_set_cdl = None
            return self.items[0].SetCDL(c)
        self.items[0].on_set_cdl = leaky
        _, real = self.run_tool("cdl_apply", self.ARGS)
        self.assertEqual(real["leaks"], ["Edit V1 #1"])
        self.assertIn("CDL LEAKED", real["summary"])

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        args = {"timeline": "Edit", "items": [WARM]}
        dry, real = self.run_tool("cdl_apply", args)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("SetCDL"))
        self.assertEqual(real["snapshot"][0]["kind"], "timeline")
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertEqual(self.project.current, self.edit)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_a_failed_snapshot_sets_nothing(self):
        args = {"timeline": "Edit", "items": [WARM]}
        dry = call("cdl_apply", args, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("cdl_apply", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertNotIn("SetCDL", self.names())


class TestCopyGrade(Base):
    def test_copies_the_graph_and_cdl_and_reads_each_target_back(self):
        self.items[0].graph = rf.Graph([("Balance", "", ["CDL"]), ("Look", "x.cube", ["LUT"])])
        self.items[0].cdls = {1: dict(NEUTRAL, Slope="1.2 1 1")}
        dry, real = self.run_tool("copy_grade", {"timeline": "Look [auto]", "source": 1,
                                                 "targets": [2, 3]})
        self.assertIn("would copy the grade of #1 A001 to 2 item(s)", dry["summary"])
        self.assertEqual([r["ok"] for r in real["results"]], [True, True])
        self.assertEqual(self.items[2].cdls[1]["Slope"], "1.2 1 1")
        self.assertEqual([c for c in rf.CALLS if c[1] == "CopyGrades"],
                         [("Item", "CopyGrades", (self.items[1].uid, self.items[2].uid))])
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))

    def test_refusals(self):
        with self.assertRaisesRegex(workflows.Refused, "more than once"):
            call("copy_grade", {"timeline": "Look [auto]", "source": 1, "targets": [1]},
                 self.resolve)
        self.items[1].graph = rf.Graph([("Mine", "", ["CDL"])])
        with self.assertRaisesRegex(workflows.Refused, "not default"):
            call("copy_grade", {"timeline": "Look [auto]", "source": 1, "targets": [2]},
                 self.resolve)
        dry = call("copy_grade", {"timeline": "Look [auto]", "source": 1, "targets": [2],
                                  "overwrite": True}, self.resolve)
        self.assertIn("is replaced", dry["warnings"][0])


class TestColorVersions(Base):
    def args(self, action, **kw):
        return {"timeline": "Look [auto]", "action": action, "items": [1, 2], **kw}

    def test_add_then_load_a_version(self):
        _, real = self.run_tool("color_versions", self.args("add_version", name="Warm"))
        self.assertEqual([r["ok"] for r in real["results"]], [True, True])
        self.assertIn("Warm", self.items[1].versions)
        _, real = self.run_tool("color_versions", self.args("load_version", name="Warm"))
        self.assertEqual(self.items[0].version, {"versionName": "Warm", "versionType": 0})
        self.assertEqual(real["exit_status"], 0)
        self.assertIn("did load version 'Warm' on 2 of 2", real["summary"])
        with self.assertRaisesRegex(workflows.Refused, "no local version 'Cool'"):
            call("color_versions", self.args("load_version", name="Cool"), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "needs name"):
            call("color_versions", self.args("add_version"), self.resolve)

    def test_select_a_take(self):
        with self.assertRaisesRegex(workflows.Refused, "not a take selector"):
            call("color_versions", self.args("select_take", take=2), self.resolve)
        for it in self.items[:2]:
            it.takes, it.take = 3, 1
        with self.assertRaisesRegex(workflows.Refused, "3 take"):
            call("color_versions", self.args("select_take", take=4), self.resolve)
        _, real = self.run_tool("color_versions", self.args("select_take", take=2))
        self.assertEqual([it.take for it in self.items[:2]], [2, 2])
        self.assertEqual(real["exit_status"], 0)

    def test_assign_a_group_the_project_has(self):
        with self.assertRaisesRegex(workflows.Refused, "no colour group 'Day'"):
            call("color_versions", self.args("assign_group", group="Day"), self.resolve)
        day = Group("Day")
        self.project.GetColorGroupsList = lambda: [day]
        self.items[1].group = day
        dry, real = self.run_tool("color_versions", self.args("assign_group", group="Day"))
        self.assertEqual((len(dry["targets"]), len(dry["unchanged"])), (1, 1))
        self.assertIs(self.items[0].group, day)
        self.assertEqual(real["exit_status"], 0)


class TestExportFrame(Base):
    def args(self, name="frame.jpg", **kw):
        return {"timeline": "Look [auto]", "frame": 10, "path": os.path.join(self.dir, name),
                **kw}

    def test_writes_the_file_and_puts_the_playhead_back(self):
        self.look.playhead = "00:57:36:05"
        dry, real = self.run_tool("export_frame", self.args(roi={"x": 0.25, "y": 0.25,
                                                                  "width": 0.5, "height": 0.5}))
        self.assertIn("would export frame 10 of 'Look [auto]'", dry["summary"])
        frame, opts = [c[2] for c in rf.CALLS if c[1] == "ExportFrame"][0]
        self.assertEqual((frame, opts["roiWidth"], opts["outputType"]), (10, 0.5, "file"))
        self.assertTrue(real["written"])
        self.assertTrue(os.path.getsize(os.path.join(self.dir, "frame.jpg")) > 0)
        self.assertEqual(self.look.playhead, "00:57:36:05")
        self.assertEqual(self.project.current, self.edit)
        self.assertEqual((real["exit_status"], self.journal()), (0, ["started", "finished"]))

    def test_refusals(self):
        Path(self.dir, "taken.jpg").write_bytes(b"x")
        cases = [(self.args("taken.jpg"), "never written over"),
                 (self.args("f.tif", roi={"x": 0, "y": 0, "width": 0.5, "height": 0.5}),
                  "only to .jpg or .png"),
                 (self.args(roi={"x": 0.6, "y": 0, "width": 0.5, "height": 0.5}), "past the frame"),
                 ({**self.args(), "frame": 300}, "300 frame"),
                 (self.args("frame.gif"), "absolute")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("export_frame", args, self.resolve)
        self.assertNotIn("ExportFrame", self.names())


class TestFusionTitle(Base):
    ARGS = {"timeline": "Look [auto]", "text": "Day one", "frame": 50, "center": [0.5, 0.2]}

    def test_places_the_title_and_reads_text_and_centre_back(self):
        dry, real = self.run_tool("fusion_title", self.ARGS)
        self.assertIn("would put a Text+ title on 'Look [auto]'", dry["summary"])
        self.assertEqual(real["item"]["start"], 86450)
        self.assertEqual(real["item"]["track"], 2)
        tool = self.look.tracks["video"][1][0].comps[0].tool
        self.assertEqual(tool.inputs, {"StyledText": "Day one", "Center": {1: 0.5, 2: 0.2}})
        self.assertEqual((real["ok"], real["moved"], real["exit_status"]), (True, [], 0))
        self.assertEqual(self.project.current, self.edit)

    def test_a_title_that_lands_elsewhere_fails(self):
        real_insert = GTimeline.InsertFusionTitleIntoTimeline

        def late(tl, name):
            tl.playhead = "00:57:39:00"
            self.items[1].start += 10  # and an item moved
            return real_insert(tl, name)
        with mock.patch.object(GTimeline, "InsertFusionTitleIntoTimeline", late):
            _, real = self.run_tool("fusion_title", self.ARGS)
        self.assertFalse(real["ok"])
        self.assertIn("starts at frame 75, not 50", real["detail"])
        self.assertEqual(len(real["moved"]), 1)
        self.assertEqual(real["exit_status"], 1)

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        dry, real = self.run_tool("fusion_title", {**self.ARGS, "timeline": "Edit"})
        self.assertTrue(dry["summary"].startswith("WARNING:"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"),
                        names.index("InsertFusionTitleIntoTimeline"))
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])


if __name__ == "__main__":
    unittest.main()
