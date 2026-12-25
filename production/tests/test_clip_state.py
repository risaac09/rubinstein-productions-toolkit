"""
Tests for clip_state (rpresolve.attributes.clip_state), through the MCP server against the shared
Resolve fakes: the render cache of an item's colour and Fusion output is set with the timeline
current and read back, whatever way a build spells its answer; an answer that is none of the
known words is not read, and refuses. An item is switched on or off; the plan of a disable says
that it leaves the picture and the render, and sound that switches along is a leak.

SetClipEnabled ran on Resolve Studio 21.2.2. The cache setters refused the stub's bool and words
there (T74), as the fakes do; the numbers sent now are not run live.

Run: /usr/bin/python3 -m unittest tests.test_clip_state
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
from rpresolve import attributes, snapshot, workflows  # noqa: E402

SETTERS = ("SetColorOutputCache", "SetFusionOutputCache", "SetClipEnabled")


class StateBase(Base):
    def args(self, action, *items, **kw):
        return {"timeline": "Look [auto]", "action": action, "items": list(items), **kw}

    def run_state(self, action, *items, **kw):
        return self.run_tool("clip_state", self.args(action, *items, **kw))

    def sets(self):
        return [(c[1], c[2][-1]) for c in rf.CALLS if c[1] in SETTERS]


class TestCaches(StateBase):
    def test_each_cache_is_set_with_the_timeline_current_and_read_back(self):
        current, takes = [], rf.Item.SetColorOutputCache

        def spy(it, on):
            current.append(self.project.current)
            return takes(it, on)
        dry = call("clip_state", self.args("color_cache", 1, cache="enabled"), self.resolve)
        self.assertEqual((rf.mutating_calls(), dry["targets"][0]["current"]), ([], "disabled"))
        self.assertIn("would set the render cache of the colour output to enabled",
                      dry["summary"])
        with mock.patch.object(rf.Item, "SetColorOutputCache", spy):
            _, real = self.run_state("color_cache", 1, cache="enabled")
        self.assertEqual((current, self.project.current), ([self.look], self.edit))
        self.assertEqual((real["results"][0]["detail"], real["leaks"], real["exit_status"]),
                         ({"read_back": "enabled", "answer": 1, "sent": 1, "returned": True,
                           "refused": False, "also_changed": {}}, [], 0))
        self.assertEqual(self.journal(), ["started", "finished"])
        for word, number in (("enabled", 1), ("disabled", 0), ("auto", -1)):
            _, real = self.run_state("fusion_cache", 1, 2, cache=word)
            self.assertEqual(([i.fusion_cache for i in self.items], real["exit_status"]),
                             ([number, number, -1], 0))
        self.assertEqual(self.sets(), [("SetColorOutputCache", 1)] + [
            ("SetFusionOutputCache", w) for w in (1, 0, -1) for _ in "12"])
        dry, real = self.run_state("fusion_cache", 1, cache="auto")
        self.assertEqual((dry["targets"], dry["unchanged"][0]["why"], real["results"]),
                         ([], "it already reads auto", []))

    def test_a_call_resolve_refuses_is_said_to_be_refused(self):
        for action, setter, said, refused in (
                ("color_cache", "SetColorOutputCache", False, True),
                ("fusion_cache", "SetFusionOutputCache", False, True),
                ("fusion_cache", "SetFusionOutputCache", True, False)):
            with mock.patch.object(rf.Item, setter, lambda it, v: said):
                _, real = self.run_state(action, 1, cache="enabled")
            row = real["results"][0]
            self.assertEqual((row["ok"], row["detail"]["refused"], real["exit_status"],
                              "RESOLVE REFUSED #1" in real["summary"]),
                             (False, refused, 1, refused))

    def test_a_moved_colour_group_is_reported(self):
        with mock.patch("rpresolve.grade.changed_graphs", return_value=["pre-clip"]):  # T67
            _, real = self.run_state("disable", 1)
        self.assertIn("(T67)", real["results"][0]["detail"])
        self.assertEqual(real["exit_status"], 1)

    def test_an_answer_is_read_however_it_is_spelled_and_shown_as_it_came(self):
        for answer, word in ((True, "enabled"), ("Enabled", "enabled"), (" ON ", "enabled"),
                             (1.0, "enabled"), (0, "disabled"), (False, "disabled"),
                             ("Auto", "auto"), (-1.0, "auto")):
            with mock.patch.object(rf.Item, "GetIsFusionOutputCacheEnabled", lambda it: answer):
                self.assertEqual(attributes.read_state(self.items[0], "fusion_cache"),
                                 (word, answer))

    def test_an_unknown_answer_is_not_read_and_refuses(self):
        def dies(it):
            raise RuntimeError("gone")
        for getter in (lambda it: None, lambda it: "smart", lambda it: 2, lambda it: "", dies):
            with mock.patch.object(rf.Item, "GetIsFusionOutputCacheEnabled", getter):
                with self.assertRaisesRegex(workflows.Refused, "item 1: its state cannot be read"):
                    self.run_state("fusion_cache", 1, cache="auto")
        self.assertEqual(self.sets(), [])

    def test_the_read_back_decides(self):
        with mock.patch.object(rf.Item, "SetFusionOutputCache", lambda it, v: True):
            _, real = self.run_state("fusion_cache", 1, cache="enabled")
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["read_back"],
                          real["results"][0]["detail"]["sent"], real["exit_status"]),
                         (False, "auto", 1, 1))
        takes = rf.Item.SetFusionOutputCache
        with mock.patch.object(rf.Item, "SetFusionOutputCache",
                               lambda it, v: takes(it, v) and None):
            _, real = self.run_state("fusion_cache", 1, cache="enabled")
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

        def dies(it, v):
            raise RuntimeError("the call died")
        with mock.patch.object(rf.Item, "SetFusionOutputCache", dies):
            _, real = self.run_state("fusion_cache", 1, cache="disabled")
        self.assertIn("the call died", real["results"][0]["detail"]["returned"])
        self.assertEqual(real["exit_status"], 1)

    def test_another_state_of_the_item_or_another_item_that_changes_fails(self):
        takes = rf.Item.SetColorOutputCache

        def both(it, on):
            it.fusion_cache = "disabled"
            return takes(it, on)
        with mock.patch.object(rf.Item, "SetColorOutputCache", both):
            _, real = self.run_state("color_cache", 1, cache="enabled")
        self.assertEqual((real["results"][0]["ok"], real["exit_status"],
                          real["results"][0]["detail"]["also_changed"]),
                         (False, 1, {"fusion_cache": "disabled"}))

        def leaky(it, on):
            self.items[1].color_cache = self.other.color_cache = True
            return takes(it, on)
        with mock.patch.object(rf.Item, "SetColorOutputCache", leaky):
            _, real = self.run_state("color_cache", 3, cache="enabled")
        self.assertEqual((sorted(real["leaks"]), real["exit_status"]),
                         (["Edit V1 #1", "Look [auto] V1 #2"], 1))
        self.assertIn("CLIP STATE LEAKED to 2", real["summary"])

    def test_nothing_is_written_when_it_reads_differently_once_current(self):
        with mock.patch.object(rf.Item, "GetIsColorOutputCacheEnabled",
                               lambda it: self.project.current is self.look):
            _, real = self.run_state("color_cache", 1, cache="enabled")
        self.assertIn("nothing was changed", real["results"][0]["detail"]["not_written"])
        self.assertEqual((self.sets(), real["exit_status"]), ([], 1))

    def test_an_item_left_out_of_the_plan_is_read_again_with_the_timeline_current(self):
        def elsewhere(getter, shown):  # it reads as asked only while another one is current
            return mock.patch.object(rf.Item, getter, lambda it: shown if
                                     self.project.current is not self.look else not shown)
        for getter, shown, action, kw in (
                ("GetClipEnabled", False, "disable", {}),
                ("GetIsColorOutputCacheEnabled", False, "color_cache", {"cache": "disabled"})):
            with self.subTest(action), elsewhere(getter, shown):
                dry = call("clip_state", self.args(action, 1, **kw), self.resolve)
                self.assertEqual((dry["targets"], len(dry["unchanged"])), ([], 1))
                with self.assertRaisesRegex(workflows.Refused, "#1 A001 no longer reads"):
                    call("clip_state", self.args(action, 1, dry_run=False,
                                                 plan_sha=dry["plan_sha"], **kw), self.resolve)
        self.assertEqual((self.sets(), self.project.current), ([], self.edit))
        rf.CALLS.clear()
        self.project.current = self.look  # it was read there already, so nothing is switched
        _, real = self.run_state("color_cache", 1, cache="disabled")
        self.assertEqual((real["results"], real["exit_status"]), ([], 0))
        self.assertNotIn("SetCurrentTimeline", self.names())

    def test_refusals(self):
        for args, why in ((self.args("color_cache", 1), "takes cache: enabled, disabled$"),
                          (self.args("color_cache", 1, cache="auto"), "takes cache"),
                          (self.args("fusion_cache", 1), "takes cache: auto"),
                          (self.args("color_cache", 4, cache="enabled"), "no item"),
                          (self.args("color_cache", 1, 1, cache="enabled"), "more than once"),
                          (self.args("color_cache", 1, cache="enabled", dry_run=False),
                           "plan_sha")):
            with self.assertRaisesRegex(workflows.Refused, why):
                call("clip_state", args, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_another_word_or_a_new_state_makes_the_plan_stale(self):
        dry = call("clip_state", self.args("fusion_cache", 1, cache="enabled"), self.resolve)

        def stale(word):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call("clip_state", self.args("fusion_cache", 1, cache=word, dry_run=False,
                                             plan_sha=dry["plan_sha"]), self.resolve)
        stale("disabled")
        self.items[0].fusion_cache = "disabled"
        stale("enabled")
        self.assertEqual(self.sets(), [])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_written(self):
        args = self.args("color_cache", 1, cache="enabled", timeline="Edit")
        dry = call("clip_state", args, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto]"))
        real_args = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("clip_state", real_args, self.resolve)
        self.assertEqual(self.sets(), [])
        real = call("clip_state", real_args, self.resolve)
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("SetColorOutputCache"))
        self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))


class TestEnabled(StateBase):
    def setUp(self):
        super().setUp()
        self.sound = [rf.Item("A001", 86400, 86500, self.a, nodes=None),
                      rf.Item("B001", 86500, 86600, self.b, nodes=None)]
        self.look.tracks["audio"] = [self.sound]
        self.items[0].linked = [self.sound[0]]
        self.project.current = self.look

    def test_a_disable_says_what_goes_and_an_enable_brings_it_back(self):
        dry, real = self.run_state("disable", 1, 3)
        self.assertEqual([t["linked"] for t in dry["targets"]], [["Look [auto] A1 #1"], []])
        self.assertIn("2 item(s) go out of the picture and out of every render", dry["warnings"][0])
        self.assertIn("#1 A001, #3 A001", dry["warnings"][0])
        self.assertIn("out of the picture and of every render", dry["summary"])
        self.assertIn("linked items are not switched by this call: Look [auto] A1 #1",
                      dry["warnings"][1])
        self.assertEqual(([i.clip_enabled for i in self.items], real["leaks"],
                          real["linked_changed"], real["exit_status"]),
                         ([False, True, False], [], [], 0))
        self.assertEqual(real["results"][0]["detail"], {
            "read_back": "disabled", "answer": False, "sent": False, "returned": True,
            "refused": False, "also_changed": {}})
        dry, real = self.run_state("enable", 1, 2, 3)
        self.assertEqual(([t["index"] for t in dry["targets"]],
                          [t["index"] for t in dry["unchanged"]]), ([1, 3], [2]))
        self.assertFalse([w for w in dry["warnings"] if "out of the picture" in w])
        self.assertNotIn("render", dry["summary"])
        self.assertEqual(([i.clip_enabled for i in self.items], real["exit_status"]),
                         ([True] * 3, 0))

    def test_sound_that_switches_along_is_a_leak_and_is_named(self):
        takes = rf.Item.SetClipEnabled

        def along(it, on):
            for x in [*it.linked, self.sound[1]]:
                x.clip_enabled = on
            return takes(it, on)
        with mock.patch.object(rf.Item, "SetClipEnabled", along):
            _, real = self.run_state("disable", 1, 2)
        self.assertEqual((real["leaks"], real["linked_changed"], real["exit_status"]),
                         (["Look [auto] A1 #1", "Look [auto] A1 #2"], ["Look [auto] A1 #1"], 1))
        self.assertIn("LINKED ITEMS SWITCHED ALONG: Look [auto] A1 #1", real["summary"])
        self.assertTrue(all(x["ok"] for x in real["results"]))

    def test_a_leak_on_the_track_is_seen_once_and_one_elsewhere_too(self):
        takes = rf.Item.SetClipEnabled

        def leaky(it, on):
            self.items[1].clip_enabled = self.other.clip_enabled = on
            return takes(it, on)
        with mock.patch.object(rf.Item, "SetClipEnabled", leaky):
            _, real = self.run_state("disable", 1)
        self.assertEqual((sorted(real["leaks"]), real["exit_status"]),
                         (["Edit V1 #1", "Look [auto] V1 #2"], 1))

    def test_a_leak_is_seen_where_only_the_current_timeline_reads_right(self):
        self.project.current = self.edit
        takes = rf.Item.SetClipEnabled

        def along(it, on):
            self.sound[0].clip_enabled = on
            return takes(it, on)
        with mock.patch.object(rf.Item, "GetClipEnabled", lambda it: it.clip_enabled
                               if self.project.current is self.look else True), \
                mock.patch.object(rf.Item, "SetClipEnabled", along):
            dry, real = self.run_state("disable", 1)
        self.assertIn("is not the current timeline", dry["warnings"][0])
        self.assertEqual((real["results"][0]["ok"], real["leaks"], real["exit_status"]),
                         (True, ["Look [auto] A1 #1"], 1))

    def test_what_could_not_be_read_is_said_or_refuses(self):
        with mock.patch.object(rf.Item, "GetLinkedItems", lambda it: None):
            dry = call("clip_state", self.args("disable", 1), self.resolve)
        self.assertIsNone(dry["targets"][0]["linked"])
        self.assertIn("could not be read (GetLinkedItems)", dry["warnings"][-1])
        self.sound[1].clip_enabled = None
        dry = call("clip_state", self.args("disable", 1), self.resolve)
        self.assertIn("1 item(s) of the timeline do not read", dry["warnings"][-1])
        self.items[0].clip_enabled = None
        with self.assertRaisesRegex(workflows.Refused, "GetClipEnabled answered None"):
            call("clip_state", self.args("disable", 1), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "disable takes no cache"):
            call("clip_state", self.args("disable", 2, cache="enabled"), self.resolve)
        self.assertEqual(self.sets(), [])


if __name__ == "__main__":
    unittest.main()
