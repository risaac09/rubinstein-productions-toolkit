"""
Tests for transform_apply's opacity, crop, flip, anchor, pitch, yaw and composite mode
(rpresolve.attributes.set_properties), through the MCP server against the shared Resolve
fakes: all of an item's values go in one SetProperties call with its timeline current and are
read back; values are held to the stub's ranges in the timeline's size; a call that mixes them
with rotation, zoom, pan or tilt is refused; and rotation, zoom, pan and tilt keep their plan_sha,
calls and results.

SetProperties ran on Resolve Studio 21.2.2, where anchor_y read back as another number (T72).

Run: /usr/bin/python3 -m unittest tests.test_item_properties
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_reframe_apply as tra  # noqa: E402
from test_ported_tools import Base  # noqa: E402
from rpresolve import snapshot, workflows  # noqa: E402
from rpresolve.mcp import schema  # noqa: E402

call = tra.call
HELD = {**tra.ZERO, "Opacity": 100.0, "CropSoftness": 0.0, "CropRetain": False,
        "AnchorPointX": 0.0, "AnchorPointY": 0.0, "Pitch": 0.0, "Yaw": 0.0,
        "CompositeMode": 0.0, "CroppingEnabled": True, "CompositeEnabled": True,
        "TransformEnabled": True}


class TestTheOldKeys(tra.Base):
    """The values below were taken from the code before the new keys existed."""

    def test_the_old_keys_plan_write_and_report_as_before(self):
        args = {"timeline": "Look [auto]", "items": [
            {"index": 1, "rotation": 90, "zoom": 2.25}, {"index": 2, "pan": 12.5, "tilt": -150}]}
        dry = call("transform_apply", args, self.resolve)
        self.assertEqual(dry["plan_sha"],
                         "920e0738cd97345ad609f33421e6703456404bd553ae6eb5e4b8ab86aff33f82")
        self.assertEqual(sorted(dry), ["dry_run", "exit_status", "leaks", "plan_sha", "project",
                                       "results", "summary", "targets", "timeline", "unchanged",
                                       "warnings"])
        rf.CALLS.clear()
        real = call("transform_apply", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual(rf.CALLS, [
            ("Project", "SetCurrentTimeline", ("Look [auto]",)),
            ("Item", "SetProperty", ("RotationAngle", 90.0)),
            ("Item", "SetProperty", ("ZoomX", 2.25)), ("Item", "SetProperty", ("ZoomY", 2.25)),
            ("Item", "SetProperty", ("Pan", 12.5)), ("Item", "SetProperty", ("Tilt", -150.0))])
        self.assertEqual(real["results"], [
            {"index": 1, "name": "STAND", "ok": True,
             "read_back": {"RotationAngle": 90.0, "ZoomX": 2.25, "ZoomY": 2.25}},
            {"index": 2, "name": "SEAT", "ok": True,
             "read_back": {"Pan": 12.5, "Tilt": -150.0}}])
        self.assertEqual(sorted(real), sorted([*dry, "applied", "journal"]))
        self.assertEqual(real["summary"], "set and read back the transform of 2 of 2 item(s) on "
                                          "'Look [auto]'; no other timeline changed")


class TestSetProperties(Base):
    def setUp(self):
        super().setUp()
        for it in (*self.items, self.other):
            it.props = dict(HELD)
        self.project.current = self.look

    def args(self, *entries, **kw):
        return {"timeline": "Look [auto]", "items": [dict(e) for e in entries], **kw}

    def sets(self): return [c[2][1] for c in rf.CALLS if c[1] == "SetProperties"]

    def test_all_values_of_an_item_go_in_one_call_and_are_read_back(self):
        entry = {"index": 1, "opacity": 50, "crop_left": 100, "crop_right": 0, "crop_top": 12.5,
                 "crop_bottom": 2160, "crop_softness": -5, "crop_retain": True, "flip_x": True,
                 "flip_y": False, "anchor_x": -15360, "anchor_y": 8640, "pitch": 1.5,
                 "yaw": -0.25, "composite_mode": "screen"}
        want = {"Opacity": 50.0, "CropLeft": 100.0, "CropRight": 0.0, "CropTop": 12.5,
                "CropBottom": 2160.0, "CropSoftness": -5.0, "CropRetain": True, "FlipX": True,
                "FlipY": False, "AnchorPointX": -15360.0, "AnchorPointY": 8640.0, "Pitch": 1.5,
                "Yaw": -0.25, "CompositeMode": 5.0}
        dry, real = self.run_tool("transform_apply", self.args(entry, {"index": 2, "yaw": 1}))
        self.assertEqual((dry["targets"][0]["props"], len(dry["warnings"])), (want, 1))
        self.assertIn("anchor_y -30 read back as -25.3125", dry["warnings"][0])
        self.assertEqual(dry["targets"][0]["asked"]["composite_mode"], "screen")
        self.assertEqual(self.sets(), [want, {"Yaw": 1.0}])
        self.assertNotIn("SetProperty", self.names())
        self.assertEqual(real["results"][0]["detail"],
                         {"read_back": want, "returned": True, "also_changed": {}, "differs": {}})
        self.assertEqual((real["leaks"], real["exit_status"], real["applied"]), ([], 0, 2))
        self.assertEqual(self.journal(), ["started", "finished"])
        again = call("transform_apply", self.args(entry), self.resolve)
        self.assertEqual((again["targets"], len(again["unchanged"])), ([], 1))

    def test_a_value_that_reads_otherwise_is_named(self):
        takes = rf.Item.SetProperties

        def scaled(it, p):  # what 21.2.2 did with anchor_y (T72)
            return takes(it, {k: v * 0.84375 if k == "AnchorPointY" else v for k, v in p.items()})
        with mock.patch.object(rf.Item, "SetProperties", scaled):
            _, real = self.run_tool("transform_apply", self.args(
                {"index": 1, "anchor_x": 20, "anchor_y": -30, "opacity": 80}))
        row = real["results"][0]
        self.assertEqual((row["ok"], row["detail"]["differs"], real["exit_status"]), (
            False, {"AnchorPointY": {"asked": -30.0, "read_back": -25.3125}}, 1))
        self.assertIn("FAILED: AnchorPointY reads -25.3125, asked -30.0 (the rest reads as asked)",
                      real["summary"])

    def test_a_refused_call_and_a_moved_group_are_reported(self):
        with mock.patch.object(rf.Item, "SetProperties", lambda it, p: False):
            _, real = self.run_tool("transform_apply", self.args({"index": 1, "opacity": 80}))
        self.assertIn("'returned': False", real["summary"])
        self.assertNotIn("the rest reads as asked", real["summary"])
        with mock.patch("rpresolve.grade.changed_graphs", return_value=["pre-clip"]):  # T67
            _, real = self.run_tool("transform_apply", self.args({"index": 1, "opacity": 80}))
        self.assertIn("(T67)", real["summary"])
        self.assertEqual(real["exit_status"], 1)

    def test_the_timeline_is_current_for_the_write_and_pixels_are_unknown_without_it(self):
        self.project.current = self.edit
        current, takes = [], rf.Item.SetProperties

        def spy(it, p):
            current.append(self.project.current)
            return takes(it, p)
        with mock.patch.object(rf.Item, "SetProperties", spy):
            dry, real = self.run_tool("transform_apply", self.args(
                {"index": 1, "crop_left": 0, "opacity": 40}))
        self.assertEqual(dry["targets"][0]["current"], {"Opacity": 100.0, "CropLeft": None})
        self.assertEqual((current, self.project.current, real["exit_status"]),
                         ([self.look], self.edit, 0))

    def test_ranges_are_the_stubs_in_the_timelines_own_size(self):
        self.look.settings.update(timelineResolutionWidth="1080", timelineResolutionHeight="1920")
        for bad in ({"crop_left": 1081}, {"crop_bottom": 1921}, {"anchor_x": -4321},
                    {"anchor_y": 7681}):
            with self.assertRaisesRegex(workflows.Refused, "out of range"):
                call("transform_apply", self.args({"index": 1, **bad}), self.resolve)
        call("transform_apply", self.args({"index": 1, "crop_bottom": 1920}), self.resolve)
        with mock.patch("rpresolve.attributes._timeline_size", return_value=(None, 1080)):
            with self.assertRaisesRegex(workflows.Refused, "resolution could not be read"):
                call("transform_apply", self.args({"index": 1, "crop_left": 1}), self.resolve)
            call("transform_apply", self.args({"index": 1, "crop_top": 1}), self.resolve)
        props = tra.REG.get("transform_apply").input_schema
        for bad in ({"opacity": 101}, {"pitch": 1.6}, {"yaw": -1.6}, {"crop_softness": -101},
                    {"flip_x": 1}, {"composite_mode": "sepia"}, {"crop_top": -1}):
            self.assertTrue(schema.validate(props, {"project": tra.P, "timeline": "x", "items": [
                {"index": 1, **bad}]}), bad)

    def test_refusals(self):
        cases = [((({"index": 1, "opacity": 5, "zoom": 2}),), "zoom cannot go in one call"),
                 (({"index": 1, "opacity": 5}, {"index": 2, "tilt": 2}), "make two calls"),
                 (({"index": 1, "opacity": 5}, {"index": 2}), "item 2: nothing to set"),
                 (({"index": 1, "composite_mode": "overlay"},), "no composite mode 'overlay'"),
                 (({"index": 9, "opacity": 5},), "no item\\(s\\) \\[9\\]"),
                 (({"index": 1, "opacity": 5}, {"index": 1, "yaw": 1}), "more than once")]
        for entries, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("transform_apply", self.args(*entries), self.resolve)
        for held in (None, {}, {**HELD, "Opacity": False}, {"Pan": 0.0}):
            with mock.patch.object(rf.Item, "GetProperties", lambda it: held):
                with self.assertRaisesRegex(workflows.Refused, "Opacity cannot be read"):
                    call("transform_apply", self.args({"index": 1, "opacity": 5}), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_section_that_is_off_is_warned(self):
        self.items[0].props["CroppingEnabled"] = False
        dry = call("transform_apply", self.args({"index": 1, "crop_top": 5}), self.resolve)
        self.assertIn("CroppingEnabled reads False", dry["warnings"][0])
        dry = call("transform_apply", self.args({"index": 1, "opacity": 5}), self.resolve)
        self.assertEqual(dry["warnings"], [])

    def test_the_read_back_decides(self):
        entry = {"index": 1, "opacity": 40}
        with mock.patch.object(rf.Item, "SetProperties", lambda it, p: True):
            _, real = self.run_tool("transform_apply", self.args(entry))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("#1 A001 FAILED", real["summary"])

        def dies(it, p):
            raise RuntimeError("gone")
        with mock.patch.object(rf.Item, "SetProperties", dies):
            _, real = self.run_tool("transform_apply", self.args(entry))
        self.assertEqual(real["results"][0]["detail"]["returned"], "RuntimeError: gone")
        takes = rf.Item.SetProperties
        with mock.patch.object(rf.Item, "SetProperties",
                               lambda it, p: takes(it, {**p, "Yaw": 1.0}) and None):
            _, real = self.run_tool("transform_apply", self.args(entry))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["also_changed"]),
                         (False, {"Yaw": 1.0}))
        with mock.patch.object(rf.Item, "SetProperties", lambda it, p: takes(
                it, {k: v + 1e-7 for k, v in p.items()}) and None):
            _, real = self.run_tool("transform_apply", self.args({**entry, "opacity": 30}))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

    def test_nothing_is_written_when_it_reads_differently_once_current(self):
        self.project.current = self.edit
        with mock.patch.object(rf.Item, "GetProperties", lambda it: dict(
                it.props, Opacity=90.0 if self.project.current is self.look else 100.0)):
            _, real = self.run_tool("transform_apply", self.args({"index": 1, "opacity": 40}))
        self.assertIn("nothing was changed", real["results"][0]["detail"]["not_written"])
        self.assertEqual((self.sets(), real["exit_status"]), ([], 1))

    def test_an_item_left_out_of_the_plan_is_read_again_with_the_timeline_current(self):
        self.project.current = self.edit
        with mock.patch.object(rf.Item, "GetProperties", lambda it: {
                **it.props, "Opacity": 100.0 if self.project.current is self.look else 40.0}):
            with self.assertRaisesRegex(workflows.Refused, "#1 A001 no longer reads"):
                self.run_tool("transform_apply", self.args({"index": 1, "opacity": 40}))
        self.assertEqual((self.sets(), self.project.current), ([], self.edit))

    def test_the_leak_check_sees_the_properties(self):
        takes = rf.Item.SetProperties

        def leaky(it, p):
            self.other.props = {**self.other.props, "Opacity": 1.0}
            self.items[2].props = {**self.items[2].props, "FlipX": True}
            return takes(it, p)
        with mock.patch.object(rf.Item, "SetProperties", leaky):
            _, real = self.run_tool("transform_apply", self.args({"index": 1, "opacity": 40}))
        self.assertEqual((sorted(real["leaks"]), real["exit_status"]),
                         (["Edit V1 #1", "Look [auto] V1 #3"], 1))

    def test_another_value_or_state_makes_the_plan_stale(self):
        dry = call("transform_apply", self.args({"index": 1, "opacity": 40}), self.resolve)

        def stale(value):
            with self.assertRaisesRegex(workflows.Refused, "changed since the dry run"):
                call("transform_apply", self.args({"index": 1, "opacity": value}, dry_run=False,
                                                  plan_sha=dry["plan_sha"]), self.resolve)
        stale(41)
        self.items[0].props["Opacity"] = 70.0
        stale(40)
        self.assertEqual(self.sets(), [])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_written(self):
        args = self.args({"index": 1, "opacity": 40}, timeline="Edit")
        dry = call("transform_apply", args, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto]"))
        real = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("transform_apply", real, self.resolve)
        self.assertEqual(self.sets(), [])
        done = call("transform_apply", real, self.resolve)
        self.assertLess(self.names().index("DuplicateTimeline"),
                        self.names().index("SetProperties"))
        self.assertEqual((done["snapshot"][0]["kind"], done["exit_status"]), ("timeline", 0))


if __name__ == "__main__":
    unittest.main()
