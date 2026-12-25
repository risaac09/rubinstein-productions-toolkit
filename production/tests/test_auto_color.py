"""
Tests for auto_color (rpresolve.gradewrite.auto_color), through the MCP server against the
shared Resolve fakes: apply, enable, disable and clear plan first and are read back with
GetAutoColorEnabled, no auto colour is kept apart from a state that cannot be read, a
replaced auto colour is said in the plan, the timeline is current for the write, and the
result names the frame each item was analysed at.

The four calls ran on Resolve Studio 21.2.2 on 2026-12-25 and answered as the fakes do; which frame
an apply analysed was not checked, so that rule is the stub's.

Run: /usr/bin/python3 -m unittest tests.test_auto_color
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
from rpresolve import snapshot, workflows  # noqa: E402

CALLS = ("ApplyAutoColor", "SetAutoColorEnabled", "ClearAutoColor")


class TestAutoColor(Base):
    def args(self, action, *items, **kw):
        return {"timeline": "Look [auto]", "action": action, "items": list(items) or [1, 2],
                **kw}

    def sets(self):
        return [c[1] for c in rf.CALLS if c[1] in CALLS]

    def states(self):
        return [it.auto_color for it in self.items]

    def test_apply_plans_then_writes_with_the_timeline_current_and_reads_back(self):
        self.items[1].auto_color = False
        self.look.playhead, self.look.current_item = "01:00:02:00", self.items[0]
        dry = call("auto_color", self.args("apply"), self.resolve)
        self.assertEqual(self.sets(), [])
        self.assertEqual([(t["index"], t["current"]) for t in dry["targets"]],
                         [(1, "none"), (2, "disabled")])
        self.assertEqual(dry["warnings"], ["#2 B001: it already has auto colour (disabled), "
                                           "which apply replaces"])
        self.assertIn("The item under the playhead (01:00:02:00) is analysed at that frame",
                      dry["summary"])
        current = []
        real_apply = rf.Item.ApplyAutoColor

        def spy(it):
            current.append(self.project.current)
            return real_apply(it)
        with mock.patch.object(rf.Item, "ApplyAutoColor", spy):
            real = call("auto_color", {**self.args("apply"), "dry_run": False,
                                       "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual((current, self.project.current), ([self.look] * 2, self.edit))
        self.assertEqual(self.states(), [True, True, None])
        self.assertEqual([r["detail"] for r in real["results"]], [
            {"read_back": "enabled", "returned": True,
             "analysed_frame": "the playhead's, 01:00:02:00"},
            {"read_back": "enabled", "returned": True,
             "analysed_frame": "the first of the item"}])
        self.assertEqual((real["leaks"], real["exit_status"], self.journal()),
                         ([], 0, ["started", "finished"]))
        self.assertIn("#1 analysed at the playhead's, 01:00:02:00", real["summary"])
        self.look.current_item = None
        _, real = self.run_tool("auto_color", self.args("apply", 3))
        self.assertIn("unknown", real["results"][0]["detail"]["analysed_frame"])

    def test_a_moved_playhead_makes_an_apply_plan_stale_and_no_other(self):
        self.items[0].auto_color = True
        for action, stale in (("apply", True), ("disable", False)):
            args = self.args(action, 1)
            dry = call("auto_color", args, self.resolve)
            self.look.playhead += "x"
            again = call("auto_color", args, self.resolve)
            self.assertEqual(dry["plan_sha"] != again["plan_sha"], stale)
            if stale:
                with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                    call("auto_color", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                         self.resolve)
        self.assertEqual(self.sets(), [])

    def test_disable_enable_and_clear(self):
        self.items[0].auto_color, self.items[1].auto_color = True, False
        dry, real = self.run_tool("auto_color", self.args("disable"))
        self.assertEqual(([t["index"] for t in dry["targets"]], dry["unchanged"][0]["why"]),
                         ([1], "its auto colour is already disabled"))
        self.assertEqual(real["results"][0]["detail"], {"read_back": "disabled",
                                                        "returned": True})
        self.assertNotIn("analysed", real["summary"])
        self.run_tool("auto_color", self.args("enable", 2))
        self.assertEqual(self.states(), [False, True, None])
        dry, real = self.run_tool("auto_color", self.args("clear", 1, 2, 3))
        self.assertEqual(([t["index"] for t in dry["targets"]], dry["unchanged"][0]["why"]),
                         ([1, 2], "it has no auto colour"))
        self.assertEqual((self.states(), real["exit_status"]), ([None] * 3, 0))
        self.assertEqual(self.sets(), ["SetAutoColorEnabled"] * 2 + ["ClearAutoColor"] * 2)

    def test_none_is_kept_apart_from_a_state_that_cannot_be_read(self):
        def dies(it):
            raise RuntimeError("gone")

        gone = {"GetAutoColorEnabled": lambda it: None, "GetUniqueId": lambda it: None}
        for patch in ({"GetAutoColorEnabled": dies}, {"GetAutoColorEnabled": None},
                      {"GetAutoColorEnabled": lambda it: 1}, gone):
            with mock.patch.multiple(rf.Item, **patch):
                for action in ("apply", "clear"):
                    with self.assertRaisesRegex(workflows.Refused, "does not read its auto"):
                        call("auto_color", self.args(action, 1), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])
        # A clear whose read-back is lost has not read back as cleared.
        self.items[0].auto_color = True
        real_clear = rf.Item.ClearAutoColor

        def clears_and_dies(it):
            it.GetAutoColorEnabled = lambda: dies(it)
            return real_clear(it)
        with mock.patch.object(rf.Item, "ClearAutoColor", clears_and_dies):
            _, real = self.run_tool("auto_color", self.args("clear", 1))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["read_back"],
                          real["exit_status"]), (False, "unread", 1))

    def test_refusals(self):
        cases = [(self.args("enable", 1), "item 1 has no auto colour to enable"),
                 (self.args("disable", 1), "item 1 has no auto colour to disable"),
                 (self.args("apply", 4), "no item\\(s\\) \\[4\\]"),
                 (self.args("apply", 1, 1), "more than once"),
                 (self.args("apply", 1, dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("auto_color", args, self.resolve)
        self.items[0].version = {"versionName": "Shared", "versionType": 1}
        self.items[1].graph = None
        for action in ("apply", "clear"):
            with self.assertRaisesRegex(workflows.Refused, "item 1: its grade version is remote"):
                call("auto_color", self.args(action, 1), self.resolve)
            with self.assertRaisesRegex(workflows.Refused, "item 2: it has no node graph"):
                call("auto_color", self.args(action, 2), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_read_back_decides_and_a_replaced_one_needs_the_answer_too(self):
        takes = rf.Item.ApplyAutoColor
        with mock.patch.object(rf.Item, "ApplyAutoColor", lambda it: takes(it) and None):
            _, real = self.run_tool("auto_color", self.args("apply", 1))  # lands, says nothing
            self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["returned"],
                              real["exit_status"]), (True, None, 0))
            _, real = self.run_tool("auto_color", self.args("apply", 1))  # enabled before too
            self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
            self.assertIn("whether it was replaced is unknown",
                          real["results"][0]["detail"]["unsure"])
        _, real = self.run_tool("auto_color", self.args("apply", 1))
        self.assertTrue(real["results"][0]["ok"])
        with mock.patch.object(rf.Item, "ApplyAutoColor", lambda it: True):  # says yes only
            _, real = self.run_tool("auto_color", self.args("apply", 2))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["read_back"]),
                         (False, "none"))

        def dies(it):
            raise RuntimeError("the call died")
        with mock.patch.object(rf.Item, "ApplyAutoColor", dies):
            _, real = self.run_tool("auto_color", self.args("apply", 2))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["returned"]),
                         (False, "RuntimeError: the call died"))

    def test_nothing_is_written_when_the_state_reads_differently_once_current(self):
        def only_when_current(it):
            return it.auto_color if self.project.current is self.look else None
        self.items[0].auto_color = True
        with mock.patch.object(rf.Item, "GetAutoColorEnabled", only_when_current):
            dry, real = self.run_tool("auto_color", self.args("apply", 1))
        self.assertEqual((dry["targets"][0]["current"], dry["warnings"]), ("none", []))
        self.assertIn("nothing was changed", real["results"][0]["detail"]["not_written"])
        self.assertEqual((self.sets(), real["exit_status"]), ([], 1))

    def test_an_item_left_out_of_the_plan_is_read_again_with_the_timeline_current(self):
        with mock.patch.object(rf.Item, "GetAutoColorEnabled",
                               lambda it: self.project.current is self.look):
            with self.assertRaisesRegex(workflows.Refused, "#1 A001 no longer reads"):
                self.run_tool("auto_color", self.args("disable", 1))
        self.assertEqual((self.sets(), self.project.current), ([], self.edit))

    def test_a_leak_of_auto_colour_onto_another_item_fails_the_run(self):
        takes = rf.Item.ApplyAutoColor

        def leaky(it):
            self.other.auto_color = True  # the same media on the other timeline
            return takes(it)
        with mock.patch.object(rf.Item, "ApplyAutoColor", leaky):
            _, real = self.run_tool("auto_color", self.args("apply", 1))
        self.assertEqual((real["results"][0]["ok"], real["leaks"], real["exit_status"]),
                         (True, ["Edit V1 #1"], 1))
        self.assertIn("AUTO COLOUR LEAKED to 1 item(s)", real["summary"])

    def test_an_apply_that_lands_in_the_groups_graph_fails(self):
        self.items[0].group = rf.ColorGroup("Day", pre=[("", "", None)])
        takes = rf.Item.ApplyAutoColor

        def on_the_group(it):
            it.group.pre.nodes[0] = ("Auto", "", None)
            return takes(it)
        with mock.patch.object(rf.Item, "ApplyAutoColor", on_the_group):
            _, real = self.run_tool("auto_color", self.args("apply", 1))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("T67", real["results"][0]["detail"])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_written(self):
        args = {"timeline": "Edit", "action": "apply", "items": [1]}
        dry = call("auto_color", args, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        real_args = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("auto_color", real_args, self.resolve)
        self.assertEqual(self.sets(), [])
        real = call("auto_color", real_args, self.resolve)
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("ApplyAutoColor"))
        self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))


if __name__ == "__main__":
    unittest.main()
