"""
Tests for the tools ported in part from samuelgursky/davinci-resolve-mcp: cdl_apply,
copy_grade, color_versions (rpresolve.gradewrite) and export_frame (rpresolve.framewrite),
through the MCP server against the shared Resolve
fakes: dry run then plan_sha, the write read back, the journal, the refusals, a leak onto
another timeline, and on a timeline not ending [auto] the warning and the snapshot taken
first (a failed snapshot writes nothing). color_versions' create_group, remove_from_group,
rename_version, delete_version and delete_group are this toolkit's own and are covered here too:
a delete makes the way back first, takes the one named thing and nothing else. export_frame's compare (an off and on pair) is
covered too: the fake's picture changes with every node and effect switch. Resolve Studio
21.2.2 showed a node switch at once on 2026-12-25; an effect switch is not run live.

Run: /usr/bin/python3 -m unittest tests.test_ported_tools
"""

import importlib.util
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
from rpresolve import framewrite, gradewrite, snapshot, workflows  # noqa: E402

NEUTRAL = {"Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"}
WARM = {"index": 1, "slope": [1.1, 1.0, 0.9], "offset": [0.01, 0.0, -0.01],
        "power": [1.0, 1.0, 1.0], "saturation": 0.9}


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
        self.group, self.comps, self.on_set_cdl, self.on_rename = None, [], None, None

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

    def RenameVersionByName(self, old, new, kind):
        rf.CALLS.append(("Item", "RenameVersionByName", (old, new, kind)))
        if self.on_rename:
            return self.on_rename(old, new)
        if kind != 0 or old not in self.versions or new in self.versions:
            return False
        self.versions = [new if v == old else v for v in self.versions]
        if self.version["versionName"] == old:
            self.version = {"versionName": new, "versionType": kind}
        return True

    def DeleteVersionByName(self, name, kind):  # seen on 21.2.2: True, the others stay
        rf.CALLS.append(("Item", "DeleteVersionByName", (name, kind)))
        self.versions = [v for v in self.versions if v != name]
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

    def RemoveFromColorGroup(self):
        rf.CALLS.append(("Item", "RemoveFromColorGroup", ()))
        self.group = None
        return True

    def GetFusionCompCount(self): return len(self.comps)
    def GetFusionCompByIndex(self, i): return self.comps[i - 1]


class GTimeline(rf.Timeline):
    """A timeline with ExportFrame (which moves the playhead, to test the put back). The
    picture it writes changes with every node and effect switch on its video items, as
    Resolve's did for a node (T70); for an effect that is not run live."""

    on_export = None  # on_export(opts) -> an answer to give instead of writing; it may raise

    def picture(self):
        return repr([(sorted(it.graph.state.items()) if it.graph else None,
                      [e.enabled for e in it.effects])
                     for track in self.tracks["video"] for it in track]).encode()

    def ExportFrame(self, frame, opts):
        rf.CALLS.append(("Timeline", "ExportFrame", (frame, dict(opts))))
        self.playhead = "00:59:00:00"
        answer = self.on_export(opts) if self.on_export else None
        if answer:
            return answer
        with open(opts["filePath"], "wb") as f:
            f.write(b"\xff\xd8 frame" + self.picture())
        return {"success": True, "width": 1920, "height": 1080}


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
        day = rf.ColorGroup("Day", pre=[("Show LUT", "/l/show.cube", None)])
        self.project.groups = [day]
        self.items[1].group = day
        dry, real = self.run_tool("color_versions", self.args("assign_group", group="Day"))
        self.assertEqual((len(dry["targets"]), len(dry["unchanged"])), (1, 1))
        self.assertIs(self.items[0].group, day)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

    def test_create_a_group_then_assign_and_remove(self):
        with self.assertRaisesRegex(workflows.Refused, "make it with create_group first"):
            call("color_versions", self.args("assign_group", group="Night"), self.resolve)
        make = {"action": "create_group", "group": "Night"}
        with self.assertRaisesRegex(workflows.Refused, "takes no items"):
            call("color_versions", {**make, "items": [1]}, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "needs group"):
            call("color_versions", {"action": "create_group"}, self.resolve)
        dry = call("color_versions", make, self.resolve)
        self.assertEqual((self.project.groups, rf.mutating_calls()), ([], []))
        self.assertIn("would create the colour group 'Night'", dry["summary"])
        real = call("color_versions", {**make, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual((real["groups"], real["exit_status"]), (["Night"], 0))
        self.assertIn("read back", real["summary"])
        self.assertEqual(self.journal(), ["started", "finished"])
        self.assertNotIn("snapshot", real)  # it changes no timeline
        with self.assertRaisesRegex(workflows.Refused, "already has a colour group 'Night'"):
            call("color_versions", make, self.resolve)
        self.assertEqual(len(self.project.groups), 1)

        _, real = self.run_tool("color_versions", self.args("assign_group", group="Night"))
        self.assertEqual([it.group.GetName() for it in self.items[:2]], ["Night", "Night"])
        dry, real = self.run_tool("color_versions", {**self.args("remove_from_group"),
                                                     "items": [1, 3]})
        self.assertEqual(([t["current"] for t in dry["targets"]], len(dry["unchanged"])),
                         (["Night"], 1))  # item 3 was in no group
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]),
                         (True, {"read_back": None}))
        self.assertEqual([it.group and it.group.GetName() for it in self.items],
                         [None, "Night", None])
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertIn("did remove from group on 1 of 1 item(s)", real["summary"])

    def test_a_group_that_is_not_listed_or_not_left_fails_the_run(self):
        make = {"action": "create_group", "group": "Night"}
        self.project.refuse_group = True
        dry = call("color_versions", make, self.resolve)
        real = call("color_versions", {**make, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual(real["exit_status"], 1)
        self.assertIn("CREATE_GROUP FAILED", real["summary"])
        self.assertIn("(AddColorGroup answered nothing)", real["summary"])
        self.items[0].group = rf.ColorGroup("Day")
        self.items[0].RemoveFromColorGroup = lambda: True  # says yes and stays in the group
        _, real = self.run_tool("color_versions", {**self.args("remove_from_group"),
                                                   "items": [1]})
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))

    def test_the_group_list_decides_whatever_add_color_group_answered(self):
        make = {"action": "create_group", "group": "Night"}
        makes = rf.Project.AddColorGroup
        with mock.patch.object(rf.Project, "AddColorGroup",
                               lambda p, name: makes(p, name) and None):  # makes it, says nothing
            _, real = self.run_tool("color_versions", make)
        self.assertEqual((real["groups"], real["returned"], real["exit_status"]),
                         (["Night"], False, 0))
        self.assertIn("created the colour group 'Night'", real["summary"])
        self.assertIn("(AddColorGroup answered nothing)", real["summary"])
        make["group"] = "Dusk"
        with mock.patch.object(rf.Project, "AddColorGroup",
                               lambda p, name: rf.ColorGroup(name)):  # answers, lists nothing
            _, real = self.run_tool("color_versions", make)
        self.assertEqual((real["groups"], real["returned"], real["exit_status"]),
                         (["Night"], True, 1))
        self.assertIn("CREATE_GROUP FAILED: the project's group list does not show",
                      real["summary"])
        self.assertNotIn("answered nothing", real["summary"])

    def test_rename_a_local_version(self):
        args = self.args("rename_version", name="Version 1", new_name="Base")
        with self.assertRaisesRegex(workflows.Refused, "needs new_name"):
            call("color_versions", self.args("rename_version", name="Version 1"), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "no local version 'Cool'"):
            call("color_versions", {**args, "name": "Cool"}, self.resolve)
        self.items[1].versions = ["Version 1", "Base"]
        with self.assertRaisesRegex(workflows.Refused, "item 2 already has a local version"):
            call("color_versions", args, self.resolve)
        self.items[1].versions = ["Base"]  # renamed before: nothing to write there
        dry, real = self.run_tool("color_versions", args)
        self.assertEqual((len(dry["targets"]), len(dry["unchanged"])), (1, 1))
        self.assertEqual([c[2] for c in rf.CALLS if c[1] == "RenameVersionByName"],
                         [("Version 1", "Base", 0)])
        self.assertEqual(self.items[0].versions, ["Base"])
        self.assertEqual(real["results"][0]["detail"], {"read_back": ["Base"]})
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertIn("did rename version 'Version 1' to 'Base' on 1 of 1", real["summary"])

    def test_a_rename_that_does_not_read_back_or_leaks_fails_the_run(self):
        args = {**self.args("rename_version", name="Version 1", new_name="Base"), "items": [1]}
        self.items[0].on_rename = lambda old, new: True  # says yes and renames nothing
        _, real = self.run_tool("color_versions", args)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))

        def leaky(old, new):  # the same media's item on the other timeline is renamed too
            self.other.version = {"versionName": new, "versionType": 0}
            self.items[0].on_rename = None
            return self.items[0].RenameVersionByName(old, new, 0)
        self.items[0].on_rename = leaky
        _, real = self.run_tool("color_versions", args)
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit V1 #1"], 1))

    def test_a_timeline_a_person_made_is_snapshotted_before_a_group_change(self):
        self.other.group = rf.ColorGroup("Day")
        dry, real = self.run_tool("color_versions", {"timeline": "Edit", "items": [1],
                                                     "action": "remove_from_group"})
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        self.assertLess(self.names().index("DuplicateTimeline"),
                        self.names().index("RemoveFromColorGroup"))
        self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))
        with self.assertRaisesRegex(workflows.Refused, "needs timeline"):
            call("color_versions", {"action": "remove_from_group", "items": [1]}, self.resolve)


class TestDeleteVersion(Base):
    def setUp(self):
        super().setUp()
        for it in (*self.items[:2], self.other):
            it.versions = ["Version 1", "Warm", "Cool"]

    def args(self, name="Warm", **kw):
        return {"timeline": "Look [auto]", "action": "delete_version", "items": [1], "name": name,
                **kw}

    def test_one_named_version_goes_after_a_copy_that_holds_it(self):
        dry, real = self.run_tool("color_versions", self.args(items=[1, 2]))
        self.assertIn("would delete version 'Warm' on 2 item(s)", dry["summary"])
        self.assertTrue(any("the grade in version 'Warm' is deleted" in w
                            for w in dry["warnings"]))
        self.assertEqual([c[2] for c in rf.CALLS if c[1] == "DeleteVersionByName"],
                         [("Warm", 0)] * 2)
        self.assertEqual(self.items[0].versions, ["Version 1", "Cool"])
        self.assertEqual(real["results"][0]["detail"], {
            "read_back": ["Cool", "Version 1"], "returned": True, "rest_unchanged": True})
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        names = self.names()  # an [auto] timeline is copied too, before the delete
        self.assertLess(names.index("DuplicateTimeline"), names.index("DeleteVersionByName"))
        self.assertIn(f"the timeline copy '{real['snapshot'][0]['name']}' holds it",
                      real["summary"])
        self.assertEqual(self.project.timelines[-1].tracks["video"][0][0].versions,
                         ["Version 1", "Warm", "Cool"])
        self.assertIs(self.project.current, self.edit)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_a_copy_that_does_not_hold_it_adds_a_project_export(self):
        copies = rf.Timeline.DuplicateTimeline

        def bare(tl, name=None):
            dup = copies(tl, name)
            for it in dup.tracks["video"][0]:
                it.versions = ["Version 1"]
            return dup
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", bare):
            _, real = self.run_tool("color_versions", self.args())
        self.assertEqual([s["kind"] for s in real["snapshot"]], ["timeline", "project"])
        self.assertIn("does not read as holding it", real["way_back"])
        self.assertLess(self.names().index("ExportProject"),
                        self.names().index("DeleteVersionByName"))
        self.assertEqual(real["exit_status"], 0)

    def test_the_current_the_last_and_an_unknown_version_are_refused(self):
        self.items[2].version = None
        self.items[2].versions = ["Version 1", "Warm"]
        for args, why in ((self.args("Version 1"), "is its current version"),
                          (self.args("Gone"), "no local version 'Gone'"),
                          (self.args(items=[3]), "which one is could not be read"),
                          (self.args(items=[1], name=None), "needs name")):
            args = {k: v for k, v in args.items() if v is not None}
            with self.assertRaisesRegex(workflows.Refused, why):
                call("color_versions", args, self.resolve)
        self.items[0].versions = ["Warm"]
        self.items[0].version = {"versionName": "R", "versionType": 1}
        with self.assertRaisesRegex(workflows.Refused, "only local version"):
            call("color_versions", self.args(), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_version_that_is_or_may_be_the_current_one_is_never_deleted(self):
        def current(away, here):
            return mock.patch.object(GItem, "GetCurrentVersion", lambda it: {
                "versionName": "Warm",
                "versionType": here if self.project.current is self.look else away})
        with current(1, 0):  # remote until the timeline is current, local then
            _, real = self.run_tool("color_versions", self.args())
        self.assertIn("nothing was deleted", real["results"][0]["detail"]["not_written"])
        self.assertEqual(real["exit_status"], 1)
        with current(None, None), self.assertRaisesRegex(workflows.Refused, "current version"):
            call("color_versions", self.args(), self.resolve)
        self.assertNotIn("DeleteVersionByName", self.names())

    def test_the_read_decides_and_anything_else_that_changed_fails(self):
        with mock.patch.object(GItem, "DeleteVersionByName", lambda it, name, kind: True):
            _, real = self.run_tool("color_versions", self.args())
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        takes = GItem.DeleteVersionByName
        with mock.patch.object(GItem, "DeleteVersionByName",
                               lambda it, name, kind: takes(it, name, kind) and None):
            _, real = self.run_tool("color_versions", self.args())
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

        def switches(it, name, kind):  # the item ends on another version
            it.version = {"versionName": "Version 1", "versionType": 1}
            return takes(it, name, kind)
        with mock.patch.object(GItem, "DeleteVersionByName", switches):
            _, real = self.run_tool("color_versions", self.args("Cool"))
        self.assertEqual((real["results"][0]["detail"]["rest_unchanged"], real["exit_status"]),
                         (False, 1))

        def leaks(it, name, kind):  # the same media's item on the other timeline loses it too
            self.other.versions = [v for v in self.other.versions if v != name]
            return takes(it, name, kind)
        with mock.patch.object(GItem, "DeleteVersionByName", leaks):
            _, real = self.run_tool("color_versions", self.args(items=[2]))
            self.assertEqual(real["leaks"], [])  # item 2 plays other media than Edit's
            self.items[0].versions = ["Version 1", "Cool"]
            self.items[0].version = {"versionName": "Version 1", "versionType": 0}
            _, real = self.run_tool("color_versions", self.args("Cool"))
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit V1 #1"], 1))

    def test_versions_that_differ_once_the_timeline_is_current_are_not_touched(self):
        dry = call("color_versions", self.args(), self.resolve)
        copies = rf.Timeline.DuplicateTimeline

        def meanwhile(tl, name=None):
            self.items[0].versions = ["Version 1", "Warm", "Cool", "New"]
            return copies(tl, name)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", meanwhile):
            real = call("color_versions", self.args(dry_run=False, plan_sha=dry["plan_sha"]),
                        self.resolve)
        self.assertIn("nothing was deleted", real["results"][0]["detail"]["not_written"])
        self.assertNotIn("DeleteVersionByName", self.names())


class TestDeleteGroup(Base):
    ARGS = {"action": "delete_group", "group": "Night"}

    def setUp(self):
        super().setUp()
        self.night = rf.ColorGroup("Night", pre=[("in", "", None)],
                                   post=[("a", "", None), ("b", "", None)])
        self.day = rf.ColorGroup("Day", pre=[("in", "", None)])
        self.project.groups = [self.night, self.day]
        self.items[0].group = self.items[1].group = self.other.group = self.night
        self.items[2].group = self.day

    def test_the_plan_names_what_goes_and_the_run_takes_only_that(self):
        dry = call("color_versions", self.ARGS, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual((dry["clips"], dry["clips_by_timeline"], dry["pre_clip_nodes"],
                          dry["post_clip_nodes"]), (3, {"Look [auto]": 2, "Edit": 1}, 1, 2))
        self.assertTrue(dry["summary"].startswith("WARNING: clips on timelines that are not"))
        self.assertIn("would DELETE the colour group 'Night' in 'RP Automation Sandbox': it "
                      "ungroups 3 clip(s) (2 on 'Look [auto]', 1 on 'Edit'), and its shared grades "
                      "(1 pre-clip node(s) and 2 post-clip node(s)) go with it", dry["summary"])
        real = call("color_versions", {**self.ARGS, "dry_run": False,
                                       "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual((self.project.groups, self.items[0].group, self.other.group,
                          self.items[2].group), ([self.day], None, None, self.day))
        self.assertEqual((real["results"][0]["ok"], real["groups"], real["leaks"],
                          real["exit_status"]), (True, ["Day"], [], 0))
        names = self.names()
        self.assertLess(names.index("ExportProject"), names.index("DeleteColorGroup"))
        self.assertNotIn("DuplicateTimeline", names)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_refusals(self):
        for more, why in (({"group": "Gone"}, "no colour group.s. 'Gone'"),
                          ({"timeline": "Look [auto]"}, "takes no timeline and no items"),
                          ({"items": [1]}, "takes no timeline and no items")):
            with self.assertRaisesRegex(workflows.Refused, why):
                call("color_versions", {**self.ARGS, **more}, self.resolve)
        self.project.groups.append(rf.ColorGroup("Night"))
        with self.assertRaisesRegex(workflows.Refused, "has 2 colour group"):
            call("color_versions", self.ARGS, self.resolve)
        self.project.groups.pop()
        dry = call("color_versions", self.ARGS, self.resolve)
        real = {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]}
        self.items[2].group = self.night
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("color_versions", real, self.resolve)
        self.items[2].group = self.day
        self.night.post.nodes.pop()
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("color_versions", real, self.resolve)
        self.night.post.nodes.append(("b", "", None))
        self.resolve.pm.export_fails = True
        with self.assertRaises(snapshot.SnapshotFailed):
            call("color_versions", real, self.resolve)
        self.assertNotIn("DeleteColorGroup", self.names())

    def test_grades_that_do_not_read_are_said_and_not_called_unchanged(self):
        self.items[0].graph = self.other.graph = self.day.post = None
        dry, real = self.run_tool("color_versions", self.ARGS)
        why = "the grades of 2 of its clip(s) and of 1 other group(s) "
        self.assertEqual((dry["grades_not_read"], real["exit_status"]),
                         ({"clips": 2, "groups": 1}, 0))
        self.assertTrue(any(why + "do not read" in w for w in dry["warnings"]))
        self.assertIn(why + "did NOT READ", real["summary"])
        self.assertNotIn("own grade changed", real["summary"])

    def test_a_group_that_stays_a_clip_still_grouped_and_a_leak_fail_the_run(self):
        deletes = rf.Project.DeleteColorGroup

        def run(answer):
            with mock.patch.object(rf.Project, "DeleteColorGroup", answer):
                return self.run_tool("color_versions", self.ARGS)[1]
        real = run(lambda p, g: True)
        self.assertEqual((real["results"][0]["detail"]["listed"], real["exit_status"]), (True, 1))
        self.assertIn("it is still listed", real["summary"])

        def others(p, g):  # another group's clip, another group's grade, a clip's own grade
            self.items[2].group = None
            self.day.pre.nodes.append(("new", "", None))
            self.items[0].graph.nodes.append(("new", "", None))
            return deletes(p, g)
        real = run(others)
        self.assertEqual((real["results"][0]["ok"], sorted(real["leaks"]), real["exit_status"]), (
            True, ["Look [auto] V1 #1 (its own grade)", "Look [auto] V1 #3",
                   "colour group 'Day'"], 1))

    def test_a_member_left_grouped_and_a_dead_read_are_said(self):
        def unlist(p, g):
            p.groups = [self.day]
            return True
        with mock.patch.object(rf.Project, "DeleteColorGroup", unlist):
            _, real = self.run_tool("color_versions", self.ARGS)
        self.assertEqual((len(real["results"][0]["detail"]["still_grouped"]),
                          real["exit_status"]), (3, 1))
        self.project.groups = [self.night, self.day]

        def dies(p, g):
            p.GetColorGroupsList = mock.Mock(side_effect=RuntimeError("gone"))
            return True
        with mock.patch.object(rf.Project, "DeleteColorGroup", dies):
            _, real = self.run_tool("color_versions", self.ARGS)
        self.assertIn("could not be read back", real["summary"])
        self.assertEqual(real["exit_status"], 1)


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

    def test_without_compare_the_plan_and_the_export_are_as_they_were(self):
        # On a timeline a person made: a plain export is still no project write, so it
        # gets no warning and no snapshot, and its plan_sha is the one it always had.
        path = os.path.join(self.dir, "frame.jpg")
        dry, real = self.run_tool("export_frame", {"timeline": "Edit", "frame": 10,
                                                   "path": path})
        self.assertEqual(dry["plan_sha"], workflows.plan_sha(
            "export_frame", dry["project"]["id"], "tl-edit", 10, path,
            {"outputType": "file", "filePath": path}))
        self.assertEqual(sorted(dry), sorted([
            "project", "timeline", "frame", "path", "options", "written", "width", "height",
            "ui_restore_problems", "plan_sha", "dry_run", "exit_status", "summary"]))
        self.assertEqual(dry["timeline"], {"name": "Edit", "unique_id": "tl-edit"})
        self.assertEqual(sorted(set(real) - set(dry)), ["journal"])
        self.assertEqual([c[1] for c in rf.mutating_calls()
                          if c[1] not in ("SetCurrentTimecode",)], ["ExportFrame"])
        self.assertEqual((real["written"], real["exit_status"], os.listdir(self.dir).count(
            "frame.jpg"), self.journal()), (True, 0, 1, ["started", "finished"]))


class TestExportFramePair(Base):
    """export_frame with compare: the frame as it is, then with a node or an effect off."""

    def setUp(self):
        super().setUp()
        for it in (self.items[0], self.other):
            it.graph = rf.Graph([("Base", "", None), ("Window", "", None)])
        self.graph = self.items[0].graph

    def args(self, compare=None, timeline="Look [auto]", **kw):
        return {"timeline": timeline, "frame": 10, "path": os.path.join(self.dir, "pair.jpg"),
                "compare": {"item": 1, **(compare or {"nodes": ["Window"]})}, **kw}

    def trace(self):
        """The exports, by file name, and the switches, in the order they were made."""
        return [os.path.basename(a[1]["filePath"]) if name == "ExportFrame" else (name, *a)
                for _, name, a in rf.CALLS
                if name in ("ExportFrame", "SetNodeEnabled", "SetIsEnabled")]

    def files(self):
        return sorted(f for f in os.listdir(self.dir) if f.startswith("pair"))

    def test_on_is_exported_first_then_off_and_each_node_is_put_back_as_it_was(self):
        self.graph.SetNodeEnabled(1, False)  # off before the call: it is left alone
        rf.CALLS.clear()
        roi = {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
        dry, real = self.run_tool("export_frame", self.args({"nodes": [1, "Window", 2]},
                                                            roi=roi, max_dimension=640))
        self.assertEqual(self.trace(), ["pair.on.jpg", ("SetNodeEnabled", 2, False),
                                        "pair.off.jpg", ("SetNodeEnabled", 2, True)])
        self.assertEqual([self.graph.GetNodeEnabled(i) for i in (1, 2)], [False, True])
        shots = [c[2] for c in rf.CALLS if c[1] == "ExportFrame"]
        self.assertEqual([frame for frame, _ in shots], [10, 10])
        same = [{k: v for k, v in opts.items() if k != "filePath"} for _, opts in shots]
        self.assertEqual((same[0], same[0]["roiWidth"], same[0]["maxDimension"]),
                         (same[1], 0.5, 640))
        self.assertEqual(self.files(), ["pair.off.jpg", "pair.on.jpg"])
        on, off = (Path(real["paths"][k]).read_bytes() for k in ("on", "off"))
        self.assertNotEqual(on, off)
        self.assertEqual((real["written"], real["results"][0]["ok"], real["leaks"],
                          real["exit_status"]), (True, True, [], 0))
        self.assertIn("node 1 of item 1 is already off", dry["warnings"][0])
        self.assertIn("with node 2 of #1 A001 switched off", real["summary"])
        self.assertEqual(self.journal(), ["started", "finished"])

    def test_one_item_effect_is_switched_off_and_back_on(self):
        fx = self.items[0].AddEffect("ofx", "blur")
        rf.CALLS.clear()
        current, takes = [], rf.Effect.SetIsEnabled

        def noting(e, on):
            current.append(self.project.current.name)
            return takes(e, on)

        with mock.patch.object(rf.Effect, "SetIsEnabled", noting):
            _, real = self.run_tool("export_frame",
                                    self.args({"effect": {"category": "ofx", "index": 1}}))
        self.assertEqual((current, self.project.current), (["Look [auto]"] * 2, self.edit))
        self.assertEqual(self.trace(), ["pair.on.jpg", ("SetIsEnabled", "blur", False),
                                        "pair.off.jpg", ("SetIsEnabled", "blur", True)])
        self.assertEqual((fx.enabled, real["written"], real["exit_status"]), (True, True, 0))
        self.assertEqual(real["compare"]["switches"][0]["what"], "ofx effect 1")

    def test_a_failed_second_export_still_puts_the_node_back_and_keeps_no_file(self):
        def refuses(opts):
            return {"success": False, "error": "no render"} if ".off." in opts["filePath"] else None

        def raises(opts):
            if ".off." in opts["filePath"]:
                raise RuntimeError("the call died")

        for hook, why in ((refuses, "no render"), (raises, "RuntimeError: the call died")):
            with self.subTest(why):
                rf.CALLS.clear()
                self.look.on_export = hook
                _, real = self.run_tool("export_frame", self.args())
                self.assertEqual(self.trace(), ["pair.on.jpg", ("SetNodeEnabled", 2, False),
                                                "pair.off.jpg", ("SetNodeEnabled", 2, True)])
                self.assertTrue(self.graph.GetNodeEnabled(2))
                self.assertEqual((real["written"], real["exit_status"], self.files()),
                                 (False, 1, []))
                self.assertIn(why, real["error"])
                self.assertIn("FAILED the off and on pair", real["summary"])

    def test_a_node_that_does_not_read_back_as_on_again_fails_the_run_loudly(self):
        switch = self.graph.SetNodeEnabled
        self.graph.SetNodeEnabled = lambda i, on: on is False and switch(i, on)  # never back on
        _, real = self.run_tool("export_frame", self.args())
        self.assertIn("COULD NOT SWITCH node 2 of item 1 BACK ON", real["summary"])
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))

    def test_a_switch_is_judged_by_the_state_read_whatever_the_setter_answered(self):
        takes = rf.Graph.SetNodeEnabled
        with mock.patch.object(rf.Graph, "SetNodeEnabled",
                               lambda g, i, on: takes(g, i, on) and None):  # lands, says nothing
            _, real = self.run_tool("export_frame", self.args())
        self.assertEqual(self.trace(), ["pair.on.jpg", ("SetNodeEnabled", 2, False),
                                        "pair.off.jpg", ("SetNodeEnabled", 2, True)])
        self.assertEqual((real["written"], real["exit_status"], self.graph.GetNodeEnabled(2)),
                         (True, 0, True))
        os.remove(real["paths"]["on"]), os.remove(real["paths"]["off"])

        def dies(g, i, on):
            raise RuntimeError("the call died")

        # A setter that changes nothing fails the pair, and raises no alarm about a node
        # that never went off.
        for stuck in (lambda g, i, on: False, dies):
            with mock.patch.object(rf.Graph, "SetNodeEnabled", stuck):
                _, real = self.run_tool("export_frame", self.args())
            self.assertIn("node 2 did not read back as off", real["error"])
            self.assertNotIn("COULD NOT SWITCH", real["summary"])
            self.assertEqual((self.graph.GetNodeEnabled(2), real["exit_status"], self.files()),
                             (True, 1, []))

    def test_an_effect_switch_is_judged_by_the_state_read_too(self):
        fx = self.items[0].AddEffect("ofx", "blur")
        pair = self.args({"effect": {"category": "ofx", "index": 1}})
        takes = rf.Effect.SetIsEnabled
        with mock.patch.object(rf.Effect, "SetIsEnabled", lambda e, on: takes(e, on) and None):
            _, real = self.run_tool("export_frame", pair)
        self.assertEqual((fx.enabled, real["written"], real["exit_status"]), (True, True, 0))
        os.remove(real["paths"]["on"]), os.remove(real["paths"]["off"])
        with mock.patch.object(rf.Effect, "SetIsEnabled", lambda e, on: False):  # changes nothing
            _, real = self.run_tool("export_frame", pair)
        self.assertIn("ofx effect 1 did not read back as off", real["error"])
        self.assertNotIn("COULD NOT SWITCH", real["summary"])
        self.assertEqual((fx.enabled, real["exit_status"]), (True, 1))
        fx.SetIsEnabled = lambda on: on is False and takes(fx, on)  # goes off, never back on
        _, real = self.run_tool("export_frame", pair)
        self.assertIn("COULD NOT SWITCH ofx effect 1 of item 1 BACK ON", real["summary"])
        self.assertEqual((fx.enabled, real["exit_status"]), (False, 1))

    def test_an_identical_pair_is_refused_and_no_file_is_kept(self):
        self.look.picture = lambda: b""  # a stale preview: the switch does not show
        _, real = self.run_tool("export_frame", self.args())
        self.assertEqual((real["identical"], real["written"], real["exit_status"],
                          self.files()), (True, False, 1, []))
        self.assertIn("identical: the preview was stale, or node 2 does nothing at frame 10",
                      real["error"])
        self.assertTrue(self.graph.GetNodeEnabled(2))
        self.assertEqual(self.journal(), ["started", "finished"])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow to decode the files")
    def test_the_same_pixels_in_different_bytes_are_the_same_picture(self):
        from PIL import Image, PngImagePlugin
        a, b, c = (os.path.join(self.dir, f"{n}.png") for n in "abc")
        note = PngImagePlugin.PngInfo()
        note.add_text("Comment", "written a second later")
        Image.new("RGB", (4, 4), (10, 20, 30)).save(a)
        Image.new("RGB", (4, 4), (10, 20, 30)).save(b, pnginfo=note)
        Image.new("RGB", (4, 4), (10, 20, 31)).save(c)
        self.assertNotEqual(Path(a).read_bytes(), Path(b).read_bytes())
        self.assertEqual(framewrite._same_picture(a, b), (True, True))
        self.assertEqual(framewrite._same_picture(a, c), (False, True))
        self.assertEqual(framewrite._same_picture(a, a), (True, False))

    def test_the_dry_run_writes_and_switches_nothing(self):
        dry = call("export_frame", self.args(), self.resolve)
        self.assertEqual((rf.mutating_calls(), self.files(), self.journal()), ([], [], []))
        self.assertEqual(dry["compare"], {
            "track": 1, "item": {"index": 1, "name": "A001"},
            "switches": [{"what": "node 2", "node": 2, "label": "Window", "enabled": True}]})
        self.assertEqual(dry["paths"], {k: os.path.join(self.dir, f"pair.{k}.jpg")
                                        for k in ("on", "off")})
        self.assertFalse(dry["written"])
        self.assertIn("would export frame 10 of 'Look [auto]'", dry["summary"])
        self.assertNotEqual(dry["plan_sha"], call("export_frame", self.args({"nodes": [1]}),
                                                  self.resolve)["plan_sha"])

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        args = self.args(timeline="Edit")
        dry, real = self.run_tool("export_frame", args)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("ExportFrame"))
        self.assertEqual((real["snapshot"][0]["kind"], real["written"], real["exit_status"]),
                         ("timeline", True, 0))
        self.assertEqual(self.project.current, self.edit)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])
        rf.CALLS.clear()
        os.remove(real["paths"]["on"]), os.remove(real["paths"]["off"])
        dry = call("export_frame", args, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("export_frame", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertEqual((self.trace(), self.files()), ([], []))

    def test_a_switch_that_lands_on_another_item_is_reported_as_a_leak(self):
        def leaky(g, i, on):  # switching off also switches off item 3, and that one stays off
            if not on:
                self.items[2].graph.state["Enabled", 1] = False
            return g._set("Enabled", i, on)

        with mock.patch.object(rf.Graph, "SetNodeEnabled", leaky):
            _, real = self.run_tool("export_frame", self.args())
        self.assertEqual((real["leaks"], real["exit_status"]), (["Look [auto] V1 #3"], 1))
        self.assertIn("THE SWITCH LEAKED to 1 item(s)", real["summary"])

    def test_refusals(self):
        Path(self.dir, "taken.off.png").write_bytes(b"x")
        cases = [(self.args({"nodes": [1], "effect": {"category": "ofx", "index": 1}}),
                  "one of the two"),
                 (self.args({"track": 1}), "one of the two"),
                 (self.args({"item": 2, "nodes": [1]}), "frame 10 is outside item 2"),
                 (self.args({"item": 9, "nodes": [1]}), r"no item\(s\) \[9\]"),
                 (self.args({"nodes": ["Sky"]}), "labelled 'Sky'"),
                 (self.args({"nodes": [3]}), "has 2 node"),
                 (self.args({"effect": {"category": "ofx", "index": 1}}), "no ofx effect"),
                 ({**self.args(), "path": os.path.join(self.dir, "taken.png")},
                  "taken.off.png exists")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("export_frame", args, self.resolve)
        self.graph.SetNodeEnabled(2, False)
        rf.CALLS.clear()
        with self.assertRaisesRegex(workflows.Refused, "node 2 is already off"):
            call("export_frame", self.args(), self.resolve)
        self.items[0].version = {"versionName": "Shared", "versionType": 1}
        with self.assertRaisesRegex(workflows.Refused, "remote"):
            call("export_frame", self.args(), self.resolve)
        self.assertEqual(self.trace(), [])


if __name__ == "__main__":
    unittest.main()
