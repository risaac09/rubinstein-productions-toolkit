"""
Tests for output_blanking (rpresolve.attributes.output_blanking), through the MCP server
against the shared Resolve fakes: a timeline's bars and an item's own plan first and are read
back; an item that uses its timeline's (an empty dict) is kept apart from one that cannot be
read; bars are checked against the timeline's resolution, and so is what is there now; the
leak check sees blanking on other timelines and items.

Resolve counts the four as the picture's edges from the top left corner (an untouched timeline
read so on 21.2.2, T71), and the tool takes bar sizes. The setters are not run live.

Run: /usr/bin/python3 -m unittest tests.test_output_blanking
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

CALLS = ("SetOutputBlanking", "SetUseTimelineForOutputBlanking")
BARS = {"top": 276, "bottom": 276, "left": 0, "right": 0}
SET = {"Top": 276, "Bottom": 1884, "Left": 0, "Right": 3840}  # BARS as edges of 3840x2160
FOLLOWS = {"uses_timeline": True, "own": {}}
OWN = {"uses_timeline": False, "own": SET}


class TestOutputBlanking(Base):
    def args(self, action, *items, blanking=BARS, **kw):
        return {"timeline": "Look [auto]", "action": action,
                **({"items": list(items)} if items else {}),
                **({"blanking": blanking} if blanking else {}), **kw}

    def sets(self):
        return [(c[0], c[1], *c[2][1:]) for c in rf.CALLS if c[1] in CALLS]

    def own(self, item, blanking=SET):
        item.uses_timeline_blanking, item.own_blanking = False, dict(blanking)

    def test_a_timelines_bars_are_set_with_it_current_and_read_back(self):
        dry = call("output_blanking", self.args("set_timeline"), self.resolve)
        self.assertEqual((self.sets(), dry["targets"][0]["current"], dry["resolution"]),
                         ([], rf.NO_BLANKING, [3840, 2160]))
        self.assertEqual((dry["edges"], dry["timeline_blanking"], dry["blanking"]["Bottom"]),
                         (SET, {"Top": 0, "Bottom": 0, "Left": 0, "Right": 0}, 276))
        self.assertIn("would set the output blanking of 'Look [auto]' to top 276", dry["summary"])
        self.assertNotIn("CHECK THE TRACK", dry["summary"])
        current = []
        takes = rf.Timeline.SetOutputBlanking

        def spy(tl, b):
            current.append(self.project.current)
            return takes(tl, b)
        with mock.patch.object(rf.Timeline, "SetOutputBlanking", spy):
            real = call("output_blanking", self.args("set_timeline", dry_run=False,
                                                     plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual((current, self.project.current), ([self.look], self.edit))
        self.assertEqual((self.look.blanking, self.edit.blanking), (SET, rf.NO_BLANKING))
        self.assertEqual((real["results"][0]["detail"], real["leaks"], real["exit_status"]),
                         ({"read_back": SET, "returned": True}, [], 0))
        self.assertIn("read back; no other timeline's", real["summary"])
        self.assertEqual(self.journal(), ["started", "finished"])
        dry, real = self.run_tool("output_blanking", self.args("set_timeline"))
        self.assertEqual((dry["targets"], real["results"], len(self.sets())), ([], [], 1))
        self.assertIn("already", real["summary"])

    def test_an_item_gets_its_own_and_goes_back_to_the_timelines(self):
        self.own(self.items[1])
        dry, real = self.run_tool("output_blanking", self.args("set_items", 1, 2))
        self.assertEqual([(t["index"], t["current"]) for t in dry["targets"]], [(1, FOLLOWS)])
        self.assertEqual([(t["index"], t["current"]) for t in dry["unchanged"]], [(2, OWN)])
        self.assertEqual(real["results"][0]["detail"], {"read_back": OWN, "returned": {
            "SetUseTimelineForOutputBlanking": True, "SetOutputBlanking": True}})
        self.assertEqual((real["leaks"], real["exit_status"], self.project.current),
                         ([], 0, self.edit))
        other = {**BARS, "top": 100}  # an item with its own already only takes the new values
        rf.CALLS.clear()
        self.run_tool("output_blanking", self.args("set_items", 2, blanking=other))
        self.assertEqual([c[1] for c in self.sets()], ["SetOutputBlanking"])
        dry, real = self.run_tool("output_blanking",
                                  self.args("follow_timeline", 1, 3, blanking=None))
        self.assertEqual(([t["index"] for t in dry["targets"]],
                          [t["index"] for t in dry["unchanged"]]), ([1], [3]))
        self.assertEqual((dry["targets"][0]["current"], real["results"][0]["detail"]["read_back"],
                          real["exit_status"]), (OWN, FOLLOWS, 0))

    def test_an_empty_dict_is_kept_apart_from_a_state_that_cannot_be_read(self):
        def dies(it):
            raise RuntimeError("gone")
        for patch in ({"GetOutputBlanking": lambda it: None}, {"GetOutputBlanking": dies},
                      {"GetOutputBlanking": lambda it: {"Top": 0}},
                      {"GetUseTimelineForOutputBlanking": lambda it: None}):
            with mock.patch.multiple(rf.Item, **patch):
                for args in (self.args("set_items", 1),
                             self.args("follow_timeline", 1, blanking=None)):
                    with self.assertRaisesRegex(workflows.Refused, "item 1: this build does not"):
                        call("output_blanking", args, self.resolve)
        for answer in (None, {}, {"Top": 0, "Bottom": 0, "Left": 0, "Right": "0"}):
            with mock.patch.object(rf.Timeline, "GetOutputBlanking", lambda tl: answer):
                with self.assertRaisesRegex(workflows.Refused, "could not be read"):
                    call("output_blanking", self.args("set_timeline"), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_bars_are_checked_against_the_timelines_resolution(self):
        for bad in ({**BARS, "top": 1884}, {**BARS, "left": 1920, "right": 1920}):
            for args in (self.args("set_timeline", blanking=bad),
                         self.args("set_items", 1, blanking=bad)):
                with self.assertRaisesRegex(workflows.Refused, "no picture in the 3840x2160"):
                    call("output_blanking", args, self.resolve)
        self.look.settings.update(timelineResolutionWidth="1080", timelineResolutionHeight="552")
        with self.assertRaisesRegex(workflows.Refused, "1080x552"):  # its own, not the project's
            call("output_blanking", self.args("set_timeline"), self.resolve)
        with mock.patch("rpresolve.attributes._timeline_size", return_value=(None, 1080)):
            with self.assertRaisesRegex(workflows.Refused, "resolution .* could not be read"):
                call("output_blanking", self.args("set_timeline"), self.resolve)

    def test_a_reading_that_is_no_picture_area_is_refused(self):
        bars = {"Top": 0, "Bottom": 0, "Left": 0, "Right": 0}  # a build that counts bar sizes
        self.own(self.items[0], bars)
        with self.assertRaisesRegex(workflows.Refused, "item 1 now reads .* top left corner"):
            call("output_blanking", self.args("set_items", 1), self.resolve)
        self.look.blanking = bars
        with self.assertRaisesRegex(workflows.Refused, "'Look \\[auto\\]' now reads"):
            call("output_blanking", self.args("set_timeline"), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_all_four_sides_are_counted_from_the_corner(self):
        for key, value in (("timelineResolutionWidth", "1000"), ("timelineResolutionHeight", "500")):
            self.look.settings[key] = value
        self.look.blanking = {"Top": 0.0, "Bottom": 500.0, "Left": 0.0, "Right": 1000.0}
        sides = {"top": 1, "bottom": 2, "left": 3, "right": 4}
        dry, real = self.run_tool("output_blanking", self.args("set_timeline", blanking=sides))
        self.assertEqual(self.sets()[0][2], {"Top": 1, "Bottom": 498, "Left": 3, "Right": 996})
        self.assertEqual((real["exit_status"], dry["unchanged"]), (0, []))
        again = call("output_blanking", self.args("set_timeline", blanking=sides), self.resolve)
        self.assertEqual((again["targets"], again["timeline_blanking"]),
                         ([], {"Top": 1, "Bottom": 2, "Left": 3, "Right": 4}))

    def test_another_output_resolution_is_refused(self):
        self.look.settings.update(timelineOutputResolutionWidth="3840",
                                  timelineOutputResolutionHeight="1080")
        with self.assertRaisesRegex(workflows.Refused, "output resolution of 'Look .auto.'"):
            call("output_blanking", self.args("set_timeline"), self.resolve)
        for holder in (self.look, self.project):  # then the two are stale; the project's counts too
            with mock.patch.dict(holder.settings, timelineOutputResMatchTimelineRes="1"):
                call("output_blanking", self.args("set_timeline"), self.resolve)

    def test_refusals(self):
        cases = [(self.args("set_timeline", 1), "takes no items"),
                 (self.args("set_items"), "takes items"),
                 (self.args("follow_timeline", blanking=None), "takes items"),
                 (self.args("follow_timeline", 1), "takes no blanking"),
                 (self.args("set_timeline", blanking=None), "takes blanking"),
                 (self.args("set_items", 4), "no item\\(s\\) \\[4\\]"),
                 (self.args("set_items", 1, 1), "more than once"),
                 (self.args("set_timeline", dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("output_blanking", args, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_read_back_decides_and_a_failed_item_is_put_back(self):
        with mock.patch.object(rf.Timeline, "SetOutputBlanking", lambda tl, b: True):
            _, real = self.run_tool("output_blanking", self.args("set_timeline"))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("FAILED", real["summary"])
        self.assertIn(f"edges from the top left corner read {rf.NO_BLANKING}, asked {SET}",
                      real["summary"])
        with mock.patch.object(rf.Item, "SetOutputBlanking", lambda it, b: True):
            _, real = self.run_tool("output_blanking", self.args("set_items", 1))
        row = real["results"][0]
        self.assertEqual((row["ok"], row["detail"]["put_back"], real["exit_status"],
                          self.items[0].uses_timeline_blanking), (False, True, 1, True))

        def dies(it, b):
            raise RuntimeError("the call died")
        with mock.patch.object(rf.Item, "SetOutputBlanking", dies):
            _, real = self.run_tool("output_blanking", self.args("set_items", 1))
        self.assertIn("the call died", real["results"][0]["detail"]["returned"]["error"])
        self.assertTrue(self.items[0].uses_timeline_blanking)
        takes = rf.Item.SetOutputBlanking  # lands and answers nothing
        with mock.patch.object(rf.Item, "SetOutputBlanking", lambda it, b: takes(it, b) and None):
            _, real = self.run_tool("output_blanking", self.args("set_items", 1))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

    def test_nothing_is_written_when_it_reads_differently_once_current(self):
        def when_current(it):
            return self.project.current is not self.look
        self.own(self.items[0], rf.NO_BLANKING)
        with mock.patch.object(rf.Item, "GetUseTimelineForOutputBlanking", when_current):
            _, real = self.run_tool("output_blanking", self.args("set_items", 1))
        self.assertIn("nothing was changed", real["results"][0]["detail"]["not_written"])
        with mock.patch.object(rf.Timeline, "GetOutputBlanking", lambda tl: dict(
                rf.NO_BLANKING, Top=int(self.project.current is self.look))):
            with self.assertRaisesRegex(workflows.Refused, "reads differently"):
                self.run_tool("output_blanking", self.args("set_timeline"))
        self.assertEqual(self.sets(), [])

    def test_what_is_left_out_of_the_plan_is_read_again_with_the_timeline_current(self):
        def elsewhere(cls, shown):
            reads = cls.GetOutputBlanking
            return mock.patch.object(cls, "GetOutputBlanking", lambda x: dict(shown) if
                                     self.project.current is not self.look else reads(x))
        with elsewhere(rf.Timeline, SET), self.assertRaisesRegex(
                workflows.Refused, "current 'Look .auto.' no longer reads"):
            self.run_tool("output_blanking", self.args("set_timeline"))
        self.own(self.items[0], {**SET, "Top": 1})
        with elsewhere(rf.Item, SET), self.assertRaisesRegex(
                workflows.Refused, "#1 A001 no longer reads"):
            self.run_tool("output_blanking", self.args("set_items", 1))
        self.assertEqual((self.sets(), self.project.current), ([], self.edit))

    def test_the_leak_check_sees_blanking(self):
        real_tl, real_item = rf.Timeline.SetOutputBlanking, rf.Item.SetOutputBlanking

        def onto(change, takes):
            def leaky(x, b):
                change()
                return takes(x, b)
            return leaky

        def others():
            self.edit.blanking = dict(SET)
            self.own(self.items[2])
        with mock.patch.object(rf.Timeline, "SetOutputBlanking", onto(others, real_tl)):
            _, real = self.run_tool("output_blanking", self.args("set_timeline"))
        self.assertEqual((real["results"][0]["ok"], real["leaks"], real["exit_status"]),
                         (True, ["'Edit'", "Look [auto] V1 #3"], 1))
        self.assertIn("BLANKING LEAKED to 2", real["summary"])
        with mock.patch.object(rf.Item, "SetOutputBlanking",
                               onto(lambda: self.own(self.other), real_item)):
            _, real = self.run_tool("output_blanking", self.args("set_items", 1))
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit V1 #1"], 1))

        def the_timeline():
            self.look.blanking = dict(rf.NO_BLANKING)
        with mock.patch.object(rf.Item, "SetOutputBlanking", onto(the_timeline, real_item)):
            _, real = self.run_tool("output_blanking", self.args("set_items", 2))
        self.assertEqual((real["results"][0]["ok"],
                          real["results"][0]["detail"]["timeline_changed_to"]),
                         (False, rf.NO_BLANKING))

    def test_other_values_a_new_state_or_another_size_make_the_plan_stale(self):
        dry = call("output_blanking", self.args("set_items", 1), self.resolve)

        def stale(**kw):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call("output_blanking", self.args("set_items", 1, dry_run=False,
                                                  plan_sha=dry["plan_sha"], **kw), self.resolve)
        stale(blanking={**BARS, "top": 1})
        self.look.settings.update(timelineResolutionWidth="4096", timelineResolutionHeight="2304")
        stale()
        self.look.settings.clear()
        self.look.blanking = {**SET, "Top": 5}
        stale()
        self.look.blanking = rf.NO_BLANKING
        self.own(self.items[0], rf.NO_BLANKING)
        stale()
        self.assertEqual(self.sets(), [])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_written(self):
        for action, items in (("set_timeline", ()), ("set_items", (1,))):
            rf.CALLS.clear()
            args = self.args(action, *items, timeline="Edit")
            dry = call("output_blanking", args, self.resolve)
            self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto]"))
            real_args = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
            with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
                with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                    call("output_blanking", real_args, self.resolve)
            self.assertEqual(self.sets(), [])
            real = call("output_blanking", real_args, self.resolve)
            names = self.names()
            self.assertLess(names.index("DuplicateTimeline"), names.index("SetOutputBlanking"))
            self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))


if __name__ == "__main__":
    unittest.main()
