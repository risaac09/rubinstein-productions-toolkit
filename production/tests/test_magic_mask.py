"""
Tests for magic_mask (rpresolve.gradewrite.magic_mask), through the MCP server against the
shared Resolve fakes: it plans first, tracks or regenerates with the timeline current on the
Color page, and reports the call's answer as the only evidence, never as read back.

CreateMagicMask answered False live on an item nobody had drawn on (T21). A track of a drawn
mask and RegenerateMagicMask are not run live.

Run: /usr/bin/python3 -m unittest tests.test_magic_mask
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

CALLS = ("CreateMagicMask", "RegenerateMagicMask")


class TestMagicMask(Base):
    def setUp(self):
        super().setUp()
        self.items[0].graph.nodes.append(("Face", "", ["AI Magic Mask", "Primary Balance"]))
        self.items[0].mask_drawn = True

    def args(self, *items, action="track", mode="BI", **kw):
        return {"timeline": "Look [auto]", "action": action, "items": list(items) or [1],
                **({"mode": mode} if mode else {}), **kw}

    def sent(self):
        return [(c[1], *c[2][1:]) for c in rf.CALLS if c[1] in CALLS]

    def test_a_drawn_mask_is_tracked_and_never_called_verified(self):
        dry = call("magic_mask", self.args(1, 2), self.resolve)
        self.assertEqual(self.sent(), [])
        self.assertEqual([(t["index"], t["mask_nodes"]) for t in dry["targets"]],
                         [(1, [2]), (2, [])])
        self.assertEqual(len(dry["warnings"]), 1)
        self.assertIn("#2 B001: no node of its graph lists a Magic Mask", dry["warnings"][0])
        self.assertIn("nothing will be read back", dry["summary"])
        seen = []
        takes = rf.Item.CreateMagicMask

        def spy(it, mode):
            seen.append((self.project.current, self.resolve.page))
            return takes(it, mode)
        with mock.patch.object(rf.Item, "CreateMagicMask", spy):
            real = call("magic_mask", self.args(1, 2, dry_run=False, plan_sha=dry["plan_sha"]),
                        self.resolve)
        self.assertEqual(seen, [(self.look, "color")] * 2)
        self.assertEqual((self.project.current, self.resolve.page), (self.edit, "edit"))
        self.assertEqual(self.sent(), [("CreateMagicMask", "BI")] * 2)
        self.assertEqual([(r["ok"], r["detail"]) for r in real["results"]],
                         [(True, {"returned": True, "mask_nodes": [2]}),
                          (False, {"returned": False, "mask_nodes": []})])
        self.assertEqual((real["verified"], real["leaks"], real["exit_status"], self.journal()),
                         (False, [], 1, ["started", "finished"]))
        self.assertIn("answered True for 1 of 2 item(s)", real["summary"])
        self.assertIn("NOT VERIFIED", real["summary"])
        self.assertIn("a person must look", real["summary"])
        self.assertNotIn("read back", real["summary"])

    def test_regenerate_takes_no_mode(self):
        _, real = self.run_tool("magic_mask", self.args(1, action="regenerate", mode=None))
        self.assertEqual((self.sent(), real["exit_status"], real["verified"]),
                         ([("RegenerateMagicMask",)], 0, False))

    def test_only_an_answer_of_true_counts(self):
        def dies(it, mode):
            raise RuntimeError("the call died")
        for patch, said in ((lambda it, mode: None, None), (lambda it, mode: 1, 1),
                            (dies, "RuntimeError: the call died")):
            with mock.patch.object(rf.Item, "CreateMagicMask", patch):
                _, real = self.run_tool("magic_mask", self.args(1))
            self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["returned"],
                              real["exit_status"]), (False, said, 1))

    def test_nothing_is_called_when_the_color_page_does_not_open(self):
        with mock.patch.object(rf.Resolve, "OpenPage", lambda r, page: False):
            _, real = self.run_tool("magic_mask", self.args(1))
        self.assertEqual((self.sent(), real["exit_status"]), ([], 1))
        self.assertIn("Color page", real["results"][0]["detail"]["not_called"])

    def test_refusals(self):
        cases = [(self.args(1, mode=None), "track needs mode"),
                 (self.args(1, action="regenerate"), "regenerate takes none"),
                 (self.args(4), "no item\\(s\\) \\[4\\]"),
                 (self.args(1, 1), "more than once"),
                 (self.args(1, dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("magic_mask", args, self.resolve)
        self.items[0].version = {"versionName": "Shared", "versionType": 1}
        self.items[1].graph = None
        for n, why in ((1, "grade version is remote"), (2, "no node graph")):
            with self.assertRaisesRegex(workflows.Refused, f"item {n}: .*{why}"):
                call("magic_mask", self.args(n), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_changed_graph_mode_or_playhead_makes_the_plan_stale(self):
        dry = call("magic_mask", self.args(1), self.resolve)

        def stale(**kw):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call("magic_mask", self.args(1, dry_run=False, plan_sha=dry["plan_sha"], **kw),
                     self.resolve)
        stale(mode="F")
        self.look.playhead = "01:00:03:00"
        stale()
        self.look.playhead = "01:00:00:00"
        self.items[0].graph.nodes[1] = ("Face", "", [])
        stale()
        self.assertEqual(self.sent(), [])

    def test_a_grade_that_changes_elsewhere_or_in_the_group_fails_the_run(self):
        takes = rf.Item.CreateMagicMask

        def leaky(it, mode):
            self.other.graph.nodes[0] = ("Mask", "", None)  # the same media, another timeline
            return takes(it, mode)
        with mock.patch.object(rf.Item, "CreateMagicMask", leaky):
            _, real = self.run_tool("magic_mask", self.args(1))
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit V1 #1"], 1))
        self.assertIn("THE GRADE CHANGED on 1 item(s)", real["summary"])
        self.items[0].group = rf.ColorGroup("Day", pre=[("", "", None)])

        def on_the_group(it, mode):
            it.group.pre.nodes[0] = ("Mask", "", None)
            return takes(it, mode)
        with mock.patch.object(rf.Item, "CreateMagicMask", on_the_group):
            _, real = self.run_tool("magic_mask", self.args(1))
        self.assertFalse(real["results"][0]["ok"])
        self.assertIn("T67", real["results"][0]["detail"])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_called(self):
        args = self.args(1, timeline="Edit")
        dry = call("magic_mask", args, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        real_args = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("magic_mask", real_args, self.resolve)
        self.assertEqual(self.sent(), [])
        call("magic_mask", real_args, self.resolve)
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("CreateMagicMask"))


if __name__ == "__main__":
    unittest.main()
