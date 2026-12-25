"""
Tests for node_set (rpresolve.gradewrite.node_set) and the node colour and cache mode in
the grade read, through the MCP server against the shared Resolve fakes: the write plans
first, names a node by index or by label, reads each change back from a fresh graph,
refuses bad input, reports a leak onto another item, and on a timeline not ending [auto]
warns and snapshots first (a failed snapshot writes nothing).

The fakes stand in for setters that ran and read back on Resolve Studio 21.2.2 on 2026-12-25
(resolve-traps.md T70 says what that run did not cover).

Run: /usr/bin/python3 -m unittest tests.test_node_set
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from test_ported_tools import Base  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import grade, snapshot, workflows  # noqa: E402

SETTERS = ("SetNodeLabel", "SetNodeEnabled", "SetNodeColor", "SetNodeCacheMode")


class NodeBase(Base):
    def setUp(self):
        super().setUp()
        for it in self.items[:2]:  # items 1 and 2 carry two nodes; item 3 keeps its one
            it.graph = rf.Graph([("CST", "", None), ("Skin", "", None)])

    def args(self, action, **kw):
        return {"timeline": "Look [auto]", "action": action, "items": [1, 2], **kw}

    def sets(self):
        return [c[1:] for c in rf.CALLS if c[1] in SETTERS]


class TestNodeSet(NodeBase):
    def test_label_plans_then_writes_and_reads_back(self):
        self.items[1].graph.nodes[1] = ("Face", "", None)  # item 2 already carries the label
        label = self.args("label", node=2, label="Face")
        dry = call("node_set", label, self.resolve)
        self.assertEqual(self.sets(), [])
        self.assertEqual((dry["targets"], dry["unchanged"][0]["why"]),
                         ([{"index": 1, "name": "A001", "node": 2, "node_label": "Skin",
                            "current": "Skin"}], "node 2 is already in this state"))
        self.assertIn("would label node 2 'Face' on 1 item(s) on 'Look [auto]' V1", dry["summary"])
        real = call("node_set", {**label, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual(self.sets(), [("SetNodeLabel", (2, "Face"))])
        self.assertEqual(self.items[0].graph.nodes, [("CST", "", None), ("Face", "", None)])
        self.assertEqual(real["results"], [{"index": 1, "name": "A001", "ok": True,
                                            "detail": {"read_back": "Face", "returned": True}}])
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertIn("no other item's grade changed", real["summary"])
        self.assertEqual(self.journal(), ["started", "finished"])
        again = call("node_set", label, self.resolve)
        self.assertEqual((again["targets"], len(again["unchanged"])), ([], 2))

    def test_disable_then_enable_a_node_named_by_its_label(self):
        dry, real = self.run_tool("node_set", self.args("disable", node_label="Skin"))
        self.assertEqual([(t["node"], t["current"]) for t in dry["targets"]], [(2, True)] * 2)
        self.assertIn("would disable the node labelled 'Skin' on 2 item(s)", dry["summary"])
        self.assertEqual(self.sets(), [("SetNodeEnabled", (2, False))] * 2)
        self.assertEqual([it.graph.GetNodeEnabled(n) for it in self.items[:2] for n in (1, 2)],
                         [True, False, True, False])
        self.assertEqual(([r["ok"] for r in real["results"]], real["exit_status"]),
                         ([True, True], 0))
        self.items[1].graph.SetNodeEnabled(2, True)
        dry, _ = self.run_tool("node_set", self.args("enable", node=2))
        self.assertEqual(([t["index"] for t in dry["targets"]], len(dry["unchanged"])), ([1], 1))
        self.assertTrue(all(it.graph.GetNodeEnabled(2) for it in self.items[:2]))

    def test_color_and_cache_write_what_the_api_takes(self):
        _, real = self.run_tool("node_set", self.args("color", node=1, color="Teal"))
        self.assertEqual(real["results"][0]["detail"], {"read_back": "Teal", "returned": True})
        _, real = self.run_tool("node_set", self.args("cache", node=1, cache="on"))
        self.assertEqual(real["results"][0]["detail"], {"read_back": "on", "returned": True})
        self.assertEqual(self.sets(), [("SetNodeColor", (1, "Teal"))] * 2 +
                         [("SetNodeCacheMode", (1, 1))] * 2)
        dry, real = self.run_tool("node_set", {**self.args("color", node=1, color=""),
                                               "items": [1]})
        self.assertEqual((dry["targets"][0]["current"], self.items[0].graph.GetNodeColor(1)),
                         ("Teal", ""))
        again = call("node_set", self.args("cache", node=2, cache="auto"), self.resolve)
        self.assertEqual((again["targets"], len(again["unchanged"])), ([], 2))

    def test_refusals(self):
        self.items[2].graph = rf.Graph([("Skin", "", None), ("Skin", "", None)])
        one, three = {"items": [1]}, {"items": [3]}
        cases = [(self.args("enable", node=3), "item 1 has 2 node\\(s\\); the API cannot add"),
                 (self.args("enable", node_label="Sky"), "0 of its 2 node\\(s\\) are labelled"),
                 ({**self.args("enable", node_label="Skin"), **three},
                  "2 of its 2 node\\(s\\) are labelled 'Skin'; name one by node"),
                 (self.args("enable", node=1, node_label="CST"), "one of the two"),
                 (self.args("enable"), "one of the two"),
                 (self.args("label", node=1), "label takes label and no other value"),
                 (self.args("color", node=1, color="Teal", label="x"), "color takes color"),
                 (self.args("disable", node=1, cache="on"), "takes no label, color or cache"),
                 ({**self.args("enable", node=1), "items": [4]}, "no item\\(s\\) \\[4\\]")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("node_set", args, self.resolve)
        with self.assertRaisesRegex(AssertionError, "color"):  # the schema holds the names
            call("node_set", self.args("color", node=1, color="Mauve"), self.resolve)
        self.items[0].version = {"versionName": "Shared", "versionType": 1}
        with self.assertRaisesRegex(workflows.Refused, "item 1: its grade version is remote"):
            call("node_set", {**self.args("disable", node=1), **one}, self.resolve)
        self.items[1].graph = None
        with self.assertRaisesRegex(workflows.Refused, "item 2: it has no node graph"):
            call("node_set", {**self.args("disable", node=1), "items": [2]}, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call("node_set", {**self.args("disable", node=1), **three, "dry_run": False},
                 self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_refused_write_a_write_that_does_not_take_and_a_leak_fail_the_run(self):
        off = {**self.args("disable", node=1), "items": [1]}
        with mock.patch.object(rf.Graph, "SetNodeEnabled", lambda g, i, on: False):
            _, real = self.run_tool("node_set", off)
        self.assertEqual((real["results"][0], real["exit_status"]),
                         ({"index": 1, "name": "A001", "ok": False,
                           "detail": {"read_back": True, "returned": False}}, 1))
        with mock.patch.object(rf.Graph, "SetNodeEnabled", lambda g, i, on: True):  # says yes
            _, real = self.run_tool("node_set", off)
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"],
                          real["exit_status"]), (False, {"read_back": True, "returned": True}, 1))
        self.assertIn("did disable node 1 on 0 of 1 item(s)", real["summary"])

        def leaky(g, i, color):  # the colour also lands on item 3, which the call did not name
            self.items[2].graph.state["Color", 1] = color
            return g._set("Color", i, color)

        with mock.patch.object(rf.Graph, "SetNodeColor", leaky):
            _, real = self.run_tool("node_set", {**self.args("color", node=1, color="Navy"),
                                                 "items": [1]})
        self.assertEqual((real["results"][0]["ok"], real["leaks"]), (True, ["Look [auto] V1 #3"]))
        self.assertIn("NODE CHANGE LEAKED to 1 item(s)", real["summary"])
        self.assertEqual(real["exit_status"], 1)

    def test_the_read_back_decides_whatever_the_setter_answered(self):
        off = {**self.args("disable", node=1), "items": [1]}
        takes = rf.Graph.SetNodeEnabled
        with mock.patch.object(rf.Graph, "SetNodeEnabled",
                               lambda g, i, on: takes(g, i, on) and None):  # lands, says nothing
            _, real = self.run_tool("node_set", off)
        self.assertFalse(self.items[0].graph.GetNodeEnabled(1))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"],
                          real["exit_status"]), (True, {"read_back": False, "returned": None}, 0))
        self.assertIn("did disable node 1 on 1 of 1 item(s)", real["summary"])

        def dies(g, i, on):
            raise RuntimeError("the call died")

        with mock.patch.object(rf.Graph, "SetNodeEnabled", dies):  # the state is still read
            _, real = self.run_tool("node_set", {**self.args("enable", node=1), "items": [1]})
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"],
                          real["exit_status"]),
                         (False, {"read_back": False, "returned": "RuntimeError: the call died"},
                          1))

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        args = {"timeline": "Edit", "action": "disable", "items": [1], "node": 1}
        dry, real = self.run_tool("node_set", args)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("SetNodeEnabled"))
        self.assertEqual(real["snapshot"][0]["kind"], "timeline")
        kept = self.project.timelines[-1].tracks["video"][0][0].graph
        self.assertEqual((kept.GetNodeEnabled(1), self.other.graph.GetNodeEnabled(1)),
                         (True, False))
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertEqual(self.project.current, self.edit)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_a_failed_snapshot_sets_nothing(self):
        args = {"timeline": "Edit", "action": "disable", "items": [1], "node": 1}
        dry = call("node_set", args, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("node_set", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertEqual(self.sets(), [])


class TestNodeStateInTheGradeRead(NodeBase):
    def test_timeline_items_shows_colour_and_cache_and_the_fingerprint_ignores_them(self):
        graph = self.items[0].graph
        before = grade.graph_fingerprint(graph)
        graph.SetNodeColor(2, "Blue")
        graph.SetNodeCacheMode(2, 0)
        rf.CALLS.clear()
        r = call("timeline_items", {"timeline": "Look [auto]"}, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual([(n["label"], n["color"], n["cache"])
                          for n in r["rows"][0]["grade"]["nodes"]],
                         [("CST", "", "auto"), ("Skin", "Blue", "off")])
        self.assertEqual(grade.graph_fingerprint(graph), before)

    def test_a_build_without_the_calls_reads_none(self):
        class Old:  # a graph before 21.2: no GetNodeColor, and a cache call that fails
            def GetNodeCacheMode(self, i): raise RuntimeError("gone")

        self.assertEqual(grade.node_state(Old(), 1), (None, None))
        graph = rf.Graph([("", "", None)], {("CacheMode", 1): 7})
        self.assertEqual(grade.node_state(graph, 1), ("", 7))  # a value the README does not name


if __name__ == "__main__":
    unittest.main()
