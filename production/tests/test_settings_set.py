"""
Tests for settings_set (rpresolve.resolve21.settings_set), through the MCP server against the
shared Resolve fakes: several project or timeline settings go in one SetSettings call and each
is read back; a partial write names what took and what did not; a colour setting, an unknown
name and a timeline that follows its project are refused; settings nobody asked for and other
timelines are compared; the project is exported, or the timeline copied, first.

Timeline.SetSettings ran on Resolve Studio 21.2.2 on 2026-12-25: beside a bad value it answered False
and kept the good one, as the fake does. Project.SetSettings is not run live.

Run: /usr/bin/python3 -m unittest tests.test_settings_set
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

SIZE = {"timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920"}
OWN = {"useCustomSettings": "1", "timelineResolutionWidth": "3840",
       "timelineResolutionHeight": "2160", "colorSpaceTimeline": "Rec.709",
       "timelineDropFrameTimecode": "0"}


class SBase(Base):
    def setUp(self):
        super().setUp()
        self.project.settings.update(perfRenderCacheMode="None", superScale=1,
                                     timelineDropFrameTimecode="0")
        for tl in (self.look, self.edit):
            tl.settings["useCustomSettings"] = "0"

    def sets(self): return [c[2][0] for c in rf.CALLS if c[1] == "SetSettings"]

    def args(self, settings, timeline=None, **kw):
        return {"scope": "timeline" if timeline else "project", "settings": settings,
                **({"timeline": timeline} if timeline else {}), **kw}

    def run_set(self, settings, timeline=None):
        return self.run_tool("settings_set", self.args(settings, timeline))


class TestProject(SBase):
    def test_settings_are_planned_sent_in_one_call_and_read_back(self):
        want = {**SIZE, "timelineFrameRate": 25.0, "superScale": 2}
        dry = call("settings_set", self.args(want), self.resolve)
        self.assertEqual((self.sets(), dry["would_change"]), ([], [*SIZE, "superScale"]))
        self.assertTrue(dry["summary"].startswith("WARNING: 2 timeline(s) of"))
        self.assertIn("timelineResolutionWidth '3840' -> '1080'", dry["summary"])
        real = call("settings_set", self.args(want, dry_run=False, plan_sha=dry["plan_sha"]),
                    self.resolve)
        self.assertEqual(self.sets(), [{**SIZE, "superScale": 2}])
        self.assertNotIn("SetSetting", self.names())
        self.assertEqual((real["taken"], real["not_taken"], real["also_changed"], real["leaks"],
                          real["exit_status"], real["returned"]),
                         ([*SIZE, "superScale"], [], [], [], 0, True))
        self.assertEqual((real["snapshot"][0]["kind"], self.journal()),
                         ("project", ["started", "snapshot", "finished"]))
        self.assertLess(self.names().index("ExportProject"), self.names().index("SetSettings"))
        again = call("settings_set", self.args(want), self.resolve)
        self.assertIn("has these settings already", again["summary"])

    def test_a_partial_write_names_what_took_and_what_did_not(self):
        self.project.refuse_settings = ("timelineResolutionHeight",)
        _, real = self.run_set({**SIZE, "perfRenderCacheMode": "Smart"})
        self.assertEqual((real["taken"], real["not_taken"], real["returned"], real["exit_status"]),
                         (["timelineResolutionWidth", "perfRenderCacheMode"],
                          ["timelineResolutionHeight"], False, 1))
        self.assertIn("2 of 3 setting(s) TAKEN", real["summary"])
        self.assertIn("NOT TAKEN: timelineResolutionHeight reads '2160', wanted '1920'",
                      real["summary"])
        self.assertEqual(real["results"][1]["detail"],
                         {"was": "2160", "wanted": "1920", "read_back": "2160"})

    def test_the_read_decides_over_the_calls_answer(self):
        with mock.patch.object(rf.Project, "SetSettings", lambda p, s: True):
            _, real = self.run_set(SIZE)
        self.assertEqual((real["taken"], real["exit_status"]), ([], 1))
        takes = rf.Project.SetSettings
        with mock.patch.object(rf.Project, "SetSettings", lambda p, s: takes(p, s) and None):
            _, real = self.run_set(SIZE)
        self.assertEqual((real["not_taken"], real["exit_status"]), ([], 0))

        def dies(p, s):
            p.settings["perfRenderCacheMode"] = s["perfRenderCacheMode"]
            raise RuntimeError("gone")
        with mock.patch.object(rf.Project, "SetSettings", dies):
            _, real = self.run_set({"perfRenderCacheMode": "User", "superScale": 3})
        self.assertEqual((real["taken"], real["not_taken"], real["returned"]),
                         (["perfRenderCacheMode"], ["superScale"], "RuntimeError: gone"))

    def test_a_setting_that_moved_with_it_is_said_and_a_colour_one_fails(self):
        self.project.reset_on = {"superScale": {"perfRenderCacheMode": "Smart"}}
        _, real = self.run_set({"superScale": 2})
        self.assertEqual((real["also_changed"], real["exit_status"]), ([
            {"key": "perfRenderCacheMode", "before": "None", "after": "Smart"}], 2))
        self.assertIn("ALSO CHANGED", real["summary"])
        self.project.reset_on = {"superScale": {"colorScienceMode": "davinciYRGB"}}
        _, real = self.run_set({"superScale": 3})
        self.assertEqual(real["exit_status"], 1)
        self.project.settings["timelineOutputResolutionHeight"] = "2160"  # follows the size
        self.project.reset_on = {"timelineResolutionHeight": {
            "timelineOutputResolutionHeight": "1920"}}
        _, real = self.run_set({"timelineResolutionHeight": "1920"})
        self.assertEqual((real["also_changed"], real["exit_status"]), ([], 0))
        self.project.settings["timelineOutputResMatchTimelineRes"] = "0"
        self.project.reset_on = {"timelineResolutionHeight": {
            "timelineOutputResolutionHeight": "99"}}
        _, real = self.run_set({"timelineResolutionHeight": "2000"})
        self.assertEqual(real["exit_status"], 2)

    def test_a_timeline_with_settings_of_its_own_that_changed_is_a_leak(self):
        self.look.settings.update(OWN)
        takes = rf.Project.SetSettings

        def leaky(p, s):
            self.look.settings["timelineResolutionWidth"] = "1"
            return takes(p, s)
        with mock.patch.object(rf.Project, "SetSettings", leaky):
            dry, real = self.run_set({"superScale": 2})
        self.assertIn("1 timeline(s) of", dry["summary"])  # only the one that follows
        self.assertEqual((real["leaks"], real["exit_status"]), (["'Look [auto]'"], 1))

    def test_a_drop_frame_rate_reads_as_a_number_and_a_flag(self):
        self.project.settings["timelinePlaybackFrameRate"] = "25"
        self.project.reset_on = {"timelineFrameRate": {"timelineFrameRate": 29.97,
                                                       "timelinePlaybackFrameRate": "29.97",
                                                       "timelineDropFrameTimecode": "1"}}
        _, real = self.run_set({"timelineFrameRate": "29.97 DF"})
        self.assertEqual((real["taken"], real["also_changed"], real["exit_status"]),
                         (["timelineFrameRate"], [], 0))
        dry = call("settings_set", self.args({"timelineFrameRate": "29.97"}), self.resolve)
        self.assertEqual(dry["would_change"], ["timelineFrameRate"])  # drop frame is on now
        _, real = self.run_set({"timelineFrameRate": 29.97})
        self.assertEqual((real["not_taken"], real["exit_status"]), (["timelineFrameRate"], 1))


class TestTimeline(SBase):
    def test_a_timeline_goes_custom_and_takes_its_settings_while_current(self):
        current, takes = [], rf.Timeline.SetSettings

        def spy(tl, s):
            current.append(self.project.current)
            return takes(tl, s)
        with mock.patch.object(rf.Timeline, "SetSettings", spy):
            dry, real = self.run_set({**SIZE, "useCustomSettings": "1"}, "Look [auto]")
        self.assertNotIn("WARNING", dry["summary"])
        self.assertEqual((current, self.project.current), ([self.look], self.edit))
        self.assertEqual((real["taken"], real["leaks"], real["exit_status"]),
                         ([*SIZE, "useCustomSettings"], [], 0))
        self.assertEqual((self.look.settings["timelineResolutionWidth"],
                          self.project.settings["timelineResolutionWidth"]), ("1080", "3840"))
        self.assertNotIn("snapshot", real)

    def test_a_timeline_that_follows_the_project_is_refused_without_the_flag(self):
        cases = [({"useCustomSettings": "1", "perfRenderCacheMode": "Smart"},
                  "no setting perfRenderCacheMode"),  # the project's, not a timeline's
                 (SIZE, "only be changed while useCustomSettings is '1'"),
                 ({**SIZE, "useCustomSettings": "0"}, "only be changed while"),
                 ({"useCustomSettings": "yes"}, "is '0' or '1'")]
        for settings, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("settings_set", self.args(settings, "Look [auto]"), self.resolve)
        del self.look.settings["useCustomSettings"]
        with self.assertRaisesRegex(workflows.Refused, "of its own could not be read"):
            call("settings_set", self.args(SIZE, "Look [auto]"), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_flip_of_colour_or_a_change_elsewhere_fails(self):
        self.look.set_also = {"colorScienceMode": "davinciYRGB"}
        _, real = self.run_set({"useCustomSettings": "1"}, "Look [auto]")
        self.assertEqual((real["taken"], real["also_changed"][0]["key"], real["exit_status"]),
                         (["useCustomSettings"], "colorScienceMode", 1))
        self.look.set_also, takes = {}, rf.Timeline.SetSettings

        def leaky(tl, s):
            self.project.settings["superScale"] = 4
            return takes(tl, s)
        with mock.patch.object(rf.Timeline, "SetSettings", leaky):
            _, real = self.run_set(SIZE, "Look [auto]")
        self.assertEqual((real["leaks"], real["exit_status"]), (["'Edit'", "the project"], 1))

    def test_going_back_to_the_projects_settings(self):
        self.look.settings.update(OWN, timelineResolutionWidth="1080")
        self.project.settings["colorSpaceTimeline"] = "DaVinci WG/Intermediate"
        back = {"useCustomSettings": "0"}
        with self.assertRaisesRegex(workflows.Refused, "colorSpaceTimeline of 'Look"):
            call("settings_set", self.args(back, "Look [auto]"), self.resolve)
        self.project.settings["colorSpaceTimeline"] = "Rec.709"
        dry, real = self.run_set(back, "Look [auto]")
        self.assertIn("goes from '1080' to the project's '3840'", dry["summary"])
        self.assertEqual((real["taken"], real["also_changed"], real["exit_status"]),
                         (["useCustomSettings"], [], 0))

    def test_what_would_move_to_the_projects_value_is_in_the_plan(self):
        self.look.settings.update(OWN)
        self.project.settings["colorSpaceTimeline"] = "Rec.709"
        args = self.args({"useCustomSettings": "0"}, "Look [auto]")
        dry = call("settings_set", args, self.resolve)
        self.assertEqual(dry["warnings"], [])
        self.project.settings.update(timelineResolutionWidth="1280")
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("settings_set", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                 self.resolve)
        # The same for the timelines that follow the project.
        args = self.args(SIZE)
        dry = call("settings_set", args, self.resolve)
        self.edit.settings.update(OWN)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("settings_set", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                 self.resolve)
        self.assertEqual(self.sets(), [])

    def test_a_colour_setting_only_one_reading_lists_is_not_taken_for_equal(self):
        self.project.settings["colorSpaceTimeline"] = "Rec.709"
        self.look.settings.update(OWN, acesVersion="ACES 1.3", use203NitsReference="1")
        with self.assertRaisesRegex(workflows.Refused, "acesVersion, use203NitsReference of "
                                    "'Look .auto.': the project's settings do not list these"):
            call("settings_set", self.args({"useCustomSettings": "0"}, "Look [auto]"),
                 self.resolve)
        self.assertEqual(self.sets(), [])
        self.edit.set_also = {"acesVersion": "ACES 1.3"}
        _, real = self.run_set({"useCustomSettings": "1"}, "Edit")
        self.assertIn("acesVersion: 'Edit' lists these only since the write", real["summary"])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_written(self):
        self.edit.settings.update(OWN)
        dry = call("settings_set", self.args(SIZE, "Edit"), self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto]"))
        real = self.args(SIZE, "Edit", dry_run=False, plan_sha=dry["plan_sha"])
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("settings_set", real, self.resolve)
        self.assertEqual(self.sets(), [])
        done = call("settings_set", real, self.resolve)
        self.assertLess(self.names().index("DuplicateTimeline"), self.names().index("SetSettings"))
        self.assertEqual((done["snapshot"][0]["kind"], done["exit_status"]), ("timeline", 0))

    def test_nothing_is_set_when_it_reads_differently_once_current(self):
        self.look.settings.update(OWN)
        reads = rf.Timeline.GetSettings
        with mock.patch.object(rf.Timeline, "GetSettings", lambda tl: {
                **reads(tl), "timelineResolutionWidth":
                "9" if self.project.current is self.look else "3840"}):
            with self.assertRaisesRegex(workflows.Refused, "read differently now"):
                self.run_set(SIZE, "Look [auto]")
        self.assertEqual(self.sets(), [])


class TestRefusals(SBase):
    def test_a_colour_setting_is_refused_and_names_the_tool_for_it(self):
        for key in ("colorScienceMode", "colorSpaceOutput", "acesVersion", "hdrMasteringOn",
                    "isAutoColorManage", "inputDRT", "useInverseDRT", "graphicsWhiteLevel",
                    "lutInterpolation", "3dLutInterpolation", "nodeStackLayers",
                    "limitBroadcastSafeOn", "limitBroadcastSafeLevels", "colorUseContrastSCurve", "COLORSPACEINPUT"):
            self.project.settings[key] = "x"
            with self.assertRaisesRegex(workflows.Refused, f"{key}: .*set_color_management"):
                call("settings_set", self.args({**SIZE, key: "y"}), self.resolve)
        for key in ("colorGalleryStillsNamingEnabled", "colorVersion1Name"):
            self.project.settings[key] = "x"
            call("settings_set", self.args({key: "y"}), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_other_refusals(self):
        cases = [(self.args({}), "settings is empty"),
                 (self.args({"noSuchKey": "1"}), "has no setting noSuchKey"),
                 (self.args({"useCustomSettings": "1"}), "has no setting useCustomSettings"),
                 (self.args({"superScale": True}), "text or a number"),
                 (self.args({"superScale": ["2"]}), "text or a number"),
                 (self.args({"superScale": "2x"}), "superScale: 0"),
                 ({**self.args(SIZE), "timeline": "Edit"}, "takes no timeline"),
                 ({**self.args(SIZE), "scope": "timeline"}, "takes the timeline"),
                 (self.args(SIZE, dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("settings_set", args, self.resolve)
        with mock.patch.multiple(rf.Project, GetSettings=lambda p: None,
                                 GetSetting=lambda p, key=None: None):
            with self.assertRaisesRegex(workflows.Refused, "could not be read"):
                call("settings_set", self.args(SIZE), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_stale_plan_or_a_failed_snapshot_writes_nothing(self):
        dry = call("settings_set", self.args(SIZE), self.resolve)
        real = {"dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(self.resolve.pm, "export_fails", True):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("settings_set", self.args(SIZE, **real), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("settings_set", self.args({**SIZE, "superScale": 2}, **real), self.resolve)
        self.project.settings["timelineResolutionWidth"] = "720"
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("settings_set", self.args(SIZE, **real), self.resolve)
        self.assertEqual(self.sets(), [])


if __name__ == "__main__":
    unittest.main()
