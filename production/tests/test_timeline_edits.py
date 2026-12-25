"""
Tests for insert_generator and scene_cuts (rpresolve.timelineedit), through the MCP server
against the shared Resolve fakes: the plan says what an insert may split and move; the new item
is found by reading every track before and after, and every other change is listed; the scene cut
job is followed and called complete only when it was seen to run or to end after the call.

The fake inserts as Resolve did for a title (resolve-traps.md T53, measured): on V1, splitting
the item under the playhead and moving every later item of every video track by 120 frames. A
standard and a Fusion generator did so on 21.2.2 on 2026-12-25, on a timeline with one video
track. An OFX generator that goes in and DetectSceneCuts are not run live.

Run: /usr/bin/python3 -m unittest tests.test_timeline_edits
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import api, resolve21, snapshot, timelineedit, workflows  # noqa: E402

START = 86400


class ETimeline(tpt.GTimeline):
    """Inserts as T53 saw; DetectSceneCuts starts a job that ends after a few status reads."""

    names, locked, cuts = ("Solid Color",), False, ()

    def _insert(self, call, name):
        rf.CALLS.append(("Timeline", call, (name, self.playhead, self.project.current.name,
                                           self.project.resolve.page)))
        if name not in self.names or self.locked:
            return None
        hh, mm, ss, ff = (int(x) for x in self.playhead.split(":"))
        at = round(((hh * 60 + mm) * 60 + ss) * self.fps) + ff
        for n, track in enumerate(self.tracks["video"]):
            for it in list(track):
                if it.start >= at:
                    it.start, it.end = it.start + 120, it.end + 120
                elif it.end > at and n == 0:
                    tail = rf._copy_item(it)
                    tail.start, tail.end, it.end = at + 120, it.end + 120, at
                    track.append(tail)
        new = rf.Item(name, at, at + 120, nodes=None)
        self.tracks["video"][0].append(new)
        self.tracks["video"][0].sort(key=lambda it: it.start)
        self.end = max(self.end, new.end)
        return new

    def InsertOFXGeneratorIntoTimeline(self, name): return self._insert("ofx", name)
    def InsertFusionGeneratorIntoTimeline(self, name): return self._insert("fusion", name)
    def InsertGeneratorIntoTimeline(self, name): return self._insert("standard", name)

    def DetectSceneCuts(self):
        rf.CALLS.append(("Timeline", "DetectSceneCuts", (self.project.current.name,
                                                       self.project.resolve.page)))
        self.project.job = list(self.project.after_call)
        for at in self.cuts:
            track = self.tracks["video"][0]
            it = next(i for i in track if i.start < at < i.end)
            tail = rf._copy_item(it)
            tail.start, it.end = at, at
            track.insert(track.index(it) + 1, tail)
        return True


class Base(tpt.Base):
    def setUp(self):
        with mock.patch.object(tpt, "GTimeline", ETimeline):
            super().setUp()
        self.look.tracks["video"].append([tpt.GItem("B001", START + 150, START + 250, self.b)])
        self.look.tracks["audio"] = [[rf.Item("A001", START, START + 100, self.a, nodes=None)]]
        self.project.job = ["Inactive"]  # what the status reads next; the last word stays
        self.project.after_call = ["Analyzing", "Analyzing", "Complete"]

        def status():
            word = self.project.job[0]
            if len(self.project.job) > 1:
                self.project.job.pop(0)
            return {"JobStatus": word, "CompletionPercentage": 50} if word else None

        self.project.GetDetectSceneCutsStatus = status
        for name, value in (("PARK_PAUSE_S", 0), ("JOB_START_S", 0.05), ("JOB_WAIT_S", 0.2),
                            ("JOB_POLL_S", 0.001)):
            patch = mock.patch.object(timelineedit, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def places(self, track=1, kind="video", tl=None):
        return [(i.name, i.start - START, i.end - START)
                for i in (tl or self.look).tracks[kind][track - 1]]


class TestInsertGenerator(Base):
    def args(self, **kw):
        return {"timeline": "Look [auto]", "kind": "standard", "name": "Solid Color",
                "frame": 300, **kw}

    def inserts(self): return [c for c in rf.CALLS if c[1] in timelineedit.GENERATORS]

    def test_at_the_end_nothing_else_changes(self):
        before = self.places(), self.places(2), self.places(1, "audio")
        dry = call("insert_generator", self.args(), self.resolve)
        self.assertEqual((rf.mutating_calls(), self.inserts()), ([], []))
        self.assertIn("nothing lies under or after it", dry["summary"])
        self.assertTrue(any("T53" in w and "nothing to split or move" in w
                            for w in dry["warnings"]))
        real = call("insert_generator", self.args(dry_run=False, plan_sha=dry["plan_sha"]),
                    self.resolve)
        self.assertEqual(self.inserts(), [("Timeline", "standard", (
            "Solid Color", "00:57:48:00", "Look [auto]", "edit"))])
        self.assertEqual((real["inserted"]["track"], real["inserted"]["start"],
                          real["inserted"]["frames"]), ("V1", START + 300, 120))
        self.assertEqual((real["changed"], real["leaks"], real["exit_status"]), ([], [], 0))
        self.assertEqual(self.places()[:3], before[0])
        self.assertEqual((self.places(2), self.places(1, "audio")), before[1:])
        self.assertIn("no other item of the timeline changed", real["summary"])
        self.assertEqual((self.project.current, self.look.playhead, self.resolve.page),
                         (self.edit, "01:00:00:00", "edit"))
        self.assertEqual(self.journal(), ["started", "finished"])

    def test_in_the_middle_every_split_and_move_is_listed(self):
        self.resolve.page = "color"
        dry, real = self.run_tool("insert_generator", self.args(frame=120, kind="ofx"))
        self.assertEqual((dry["under"], dry["later"]), (["V1 #2 B001"], 2))
        self.assertIn("1 item(s) under the frame may be split and 2 later one(s) moved",
                      dry["summary"])
        self.assertEqual(real["changed_counts"], {"moved": 2, "cut": 1, "new": 1})
        self.assertIn({"what": "cut", "name": "B001", "was": ["V1", START + 100, START + 200],
                       "now": ["V1", START + 100, START + 120]}, real["changed"])
        self.assertIn({"what": "moved", "name": "B001", "was": ["V2", START + 150, START + 250],
                       "now": ["V2", START + 270, START + 370]}, real["changed"])
        self.assertIn({"what": "new", "name": "B001", "was": None,
                       "now": ["V1", START + 240, START + 320]}, real["changed"])
        self.assertEqual((real["inserted"]["name"], real["exit_status"]), ("Solid Color", 2))
        self.assertIn("OTHER ITEMS CHANGED: 2 moved, 1 cut, 1 new", real["summary"])
        self.assertEqual(self.resolve.page, "color")

    def test_the_read_decides_over_the_calls_answer(self):
        lands = ETimeline.InsertGeneratorIntoTimeline
        with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline",
                               lambda tl, name: lands(tl, name) and None):
            _, real = self.run_tool("insert_generator", self.args())
        self.assertEqual((real["returned"], real["inserted"]["start"], real["exit_status"]),
                         (None, START + 300, 0))
        with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline",
                               lambda tl, name: rf.Item(name, 0, 10)):
            _, real = self.run_tool("insert_generator", self.args(frame=420))
        self.assertEqual((real["inserted"], real["exit_status"]), (None, 1))
        self.assertEqual(real["returned"]["name"], "Solid Color")

    def test_a_wrong_name_and_a_locked_track_insert_nothing(self):
        _, real = self.run_tool("insert_generator", self.args(name="No Such"))
        self.assertEqual((real["inserted"], real["changed"], real["exit_status"]), (None, [], 1))
        self.assertIn("FAILED to insert", real["summary"])
        self.assertNotIn("before_any_retry", real)

    def test_an_item_that_lands_elsewhere_says_look_before_a_retry(self):
        def strays(tl, name):
            tl.tracks["video"][1].append(rf.Item(name, START + 250, START + 260, nodes=None))
        with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline", strays):
            _, real = self.run_tool("insert_generator", self.args())
        self.assertEqual((real["inserted"], real["changed_counts"], real["exit_status"]),
                         (None, {"new": 1}, 1))
        self.assertIn("a retry inserts again", real["summary"])

        def breaks(tl, name):
            tl.GetItemListInTrack = lambda kind, n: None
        with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline", breaks):
            _, real = self.run_tool("insert_generator", self.args())
        self.assertEqual((real["inserted"], real["exit_status"]), (None, 1))
        self.assertIn("could not be read after the call", real["summary"])

    def test_the_new_item_is_told_from_other_new_ones_at_the_frame(self):
        lands = ETimeline.InsertGeneratorIntoTimeline

        def with_more(clip):
            def insert(tl, name):
                new = lands(tl, name)
                tl.tracks["video"][0].insert(0, rf.Item("Extra", START + 420, START + 430, clip,
                                                        nodes=None))
                return None if clip else new  # with a clip beside it the answer is not needed
            return insert
        call_it = self.args(frame=300)
        self.run_tool("insert_generator", call_it)  # the timeline is 420 long now
        for clip in (self.a, None):  # a clip is no generator; of two without one, the answer's
            with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline", with_more(clip)):
                dry = call("insert_generator", self.args(frame=420), self.resolve)
                kept = [list(t) for t in self.look.tracks["video"]]
                real = call("insert_generator", self.args(
                    frame=420, dry_run=False, plan_sha=dry["plan_sha"]), self.resolve)
            self.assertEqual((real["inserted"]["name"], [c["name"] for c in real["changed"]]),
                             ("Solid Color", ["Extra"]))
            self.look.tracks["video"], self.look.end = kept, START + 420

    def test_an_item_without_its_own_id_and_another_project_are_refused(self):
        dry = call("insert_generator", self.args(), self.resolve)
        self.items[1].uid = self.items[0].uid
        with self.assertRaisesRegex(workflows.Refused, "no unique id of its own"):
            call("insert_generator", self.args(), self.resolve)
        self.items[1].uid = "item-b"
        dry = call("insert_generator", self.args(), self.resolve)
        switch = rf.Project.SetCurrentTimeline

        def other_project(project, tl):
            self.resolve.pm.project = rf.Project("Other", "other-id")
            return switch(project, tl)
        with mock.patch.object(rf.Project, "SetCurrentTimeline", other_project):
            with self.assertRaisesRegex(api.ProjectChanged, "changed from"):
                call("insert_generator", self.args(dry_run=False, plan_sha=dry["plan_sha"]),
                     self.resolve)
        self.assertEqual(self.inserts(), [])

    def test_another_timeline_that_changes_is_a_leak(self):
        lands = ETimeline.InsertGeneratorIntoTimeline

        def leaky(tl, name):
            self.other.end += 5
            return lands(tl, name)
        with mock.patch.object(ETimeline, "InsertGeneratorIntoTimeline", leaky):
            _, real = self.run_tool("insert_generator", self.args())
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit"], 1))

    def test_a_playhead_that_is_slow_or_slips_is_set_again(self):
        moves, reads = ETimeline.SetCurrentTimecode, ETimeline.GetCurrentTimecode
        for slips in (False, True):  # the move is dropped twice (T75), or reads right once only
            tries, late = [], []

            def move(tl, tc):
                tries.append(tc)
                return True if len(tries) < 3 and not slips else moves(tl, tc)

            def read(tl):
                late.append(tl.playhead)
                if slips and len(tries) == 1 and late.count(tries[0]) == 2:
                    tl.playhead = "01:00:06:00"
                return reads(tl)
            with mock.patch.object(ETimeline, "SetCurrentTimecode", move), \
                    mock.patch.object(ETimeline, "GetCurrentTimecode", read):
                dry, real = self.run_tool("insert_generator", self.args())
            self.assertEqual(real["inserted"]["start"], START + dry["frame"])
            self.assertEqual(tries[:-1], [dry["timecode"]] * (2 if slips else 3))
            self.assertEqual((self.inserts()[-1][2][1], real["ui_restore_problems"]),
                             (dry["timecode"], []))

    def test_refusals(self):
        with self.assertRaisesRegex(workflows.Refused, "frame is from 0 to 300"):
            call("insert_generator", self.args(frame=301), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call("insert_generator", self.args(dry_run=False), self.resolve)
        dry = call("insert_generator", self.args(), self.resolve)
        real = self.args(dry_run=False, plan_sha=dry["plan_sha"])
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("insert_generator", {**real, "frame": 200}, self.resolve)
        with mock.patch.object(ETimeline, "SetCurrentTimecode", lambda tl, tc: True):
            with self.assertRaisesRegex(workflows.Refused, "the playhead reads .* answered True"):
                call("insert_generator", real, self.resolve)
        with mock.patch.object(rf.Resolve, "OpenPage", lambda r, page: False):
            self.resolve.page = "deliver"
            with self.assertRaisesRegex(workflows.Refused, "Edit page could not be opened"):
                call("insert_generator", real, self.resolve)
        self.resolve.page = "edit"
        switch = rf.Project.SetCurrentTimeline

        def edited(project, tl):
            if tl is self.look:
                tl.tracks["video"][0][2].start += 1
            return switch(project, tl)
        with mock.patch.object(rf.Project, "SetCurrentTimeline", edited):
            with self.assertRaisesRegex(workflows.Refused, "changed since the plan"):
                call("insert_generator", real, self.resolve)
        with mock.patch.object(ETimeline, "GetItemListInTrack", lambda tl, kind, n: None):
            with self.assertRaisesRegex(workflows.Refused, "could not be read"):
                call("insert_generator", self.args(), self.resolve)
        self.assertEqual(self.inserts(), [])

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        args = self.args(timeline="Edit", frame=100)
        dry, real = self.run_tool("insert_generator", args)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("standard"))
        self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))
        dry = call("insert_generator", self.args(timeline="Edit", frame=220), self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaises(snapshot.SnapshotFailed):
                call("insert_generator", self.args(timeline="Edit", frame=220, dry_run=False,
                                                   plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual(len(self.inserts()), 1)


class TestSceneCuts(Base):
    ARGS = {"timeline": "Look [auto]"}

    def test_the_job_is_followed_and_the_items_counted(self):
        self.look.cuts = (START + 40, START + 130)
        dry = call("scene_cuts", self.ARGS, self.resolve)
        self.assertNotIn("DetectSceneCuts", self.names())
        self.assertIn("(items now: V1 3, V2 1, A1 1)", dry["summary"])
        real = call("scene_cuts", {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertIn(("Timeline", "DetectSceneCuts", ("Look [auto]", "edit")), rf.CALLS)
        self.assertEqual((real["outcome"], real["added"], real["counts"]["after"]),
                         ("complete", 2, {"V1": 5, "V2": 1, "A1": 1}))
        self.assertEqual((real["problems"], real["leaks"], real["exit_status"]), ([], [], 0))
        self.assertEqual(real["job"]["status"]["JobStatus"], "Complete")
        self.assertIn("is complete; 2 item(s) more than before", real["summary"])
        self.assertIs(self.project.current, self.edit)

    def test_only_a_job_seen_after_the_call_is_complete(self):
        for before, after, outcome, status in (
                ("Inactive", ["Complete"], "complete", 0),      # it turned Complete
                ("Complete", ["Complete"], "unconfirmed", 2),   # it may be an earlier job's
                ("Complete", ["Analyzing", "Complete"], "complete", 0),
                ("Inactive", ["Inactive"], "unconfirmed", 2),
                ("Complete", ["Inactive", "Analyzing", "Analyzing", "Complete"], "complete", 0),
                ("Failed", ["Inactive"], "unconfirmed", 2),
                ("Inactive", ["Analyzing", "Inactive"], "unconfirmed", 2),
                ("Inactive", ["Analyzing"], "running", 2),
                ("Inactive", ["Analyzing", None], "unconfirmed", 2),
                ("Inactive", ["Analyzing", "Failed"], "failed", 1),
                ("Inactive", ["Analyzing", "Cancelled"], "cancelled", 1)):
            with self.subTest(before=before, after=after):
                self.project.job, self.project.after_call = [before], after
                _, real = self.run_tool("scene_cuts", self.ARGS)
                self.assertEqual((real["outcome"], real["exit_status"]), (outcome, status))
        self.assertIn("CANCELLED", real["summary"])

    def test_a_refusing_call_started_nothing(self):
        with mock.patch.object(ETimeline, "DetectSceneCuts", lambda tl: False):
            _, real = self.run_tool("scene_cuts", self.ARGS)
        self.assertEqual((real["outcome"], real["added"], real["exit_status"]),
                         ("not started", 0, 1))

    def test_a_cancel_ends_the_wait_and_the_result_says_it_still_runs(self):
        self.project.after_call = ["Analyzing"]
        dry = timelineedit.scene_cuts(self.resolve, self.project.name, "Look [auto]", dry_run=True)

        def cancel():
            if "DetectSceneCuts" in self.names():
                raise RuntimeError("cancelled by the client")
        real = timelineedit.scene_cuts(self.resolve, self.project.name, "Look [auto]",
                                       check_cancel=cancel, expect_sha=dry["plan_sha"])
        self.assertEqual((real["outcome"], real["exit_status"]), ("running", 2))

    def test_items_that_moved_and_another_timeline_fail_the_run(self):
        detects = ETimeline.DetectSceneCuts

        def shifts(tl):
            tl.tracks["video"][1][0].start += 3
            self.other.end -= 1
            return detects(tl)
        with mock.patch.object(ETimeline, "DetectSceneCuts", shifts):
            _, real = self.run_tool("scene_cuts", self.ARGS)
        self.assertEqual((real["outcome"], real["leaks"], real["exit_status"]),
                         ("complete", ["Edit"], 1))
        self.assertIn("V2 no longer cover(s)", real["problems"][0])

    def test_refusals(self):
        self.project.job = ["Analyzing"]
        with self.assertRaisesRegex(workflows.Refused, "already reads Analyzing"):
            call("scene_cuts", self.ARGS, self.resolve)
        self.project.job = [None]
        with self.assertRaisesRegex(workflows.Refused, "no JobStatus"):
            call("scene_cuts", self.ARGS, self.resolve)
        self.project.job, self.project.rendering = ["Inactive"], True
        with self.assertRaisesRegex(workflows.Refused, "a render is running"):
            call("scene_cuts", self.ARGS, self.resolve)
        self.project.rendering = False
        dry = call("scene_cuts", self.ARGS, self.resolve)
        self.items[0].end -= 1
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("scene_cuts", {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]},
                 self.resolve)
        self.look.tracks["video"] = [[]]
        with self.assertRaisesRegex(workflows.Refused, "no video clip"):
            call("scene_cuts", self.ARGS, self.resolve)
        self.assertNotIn("DetectSceneCuts", self.names())

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        dry, real = self.run_tool("scene_cuts", {"timeline": "Edit"})
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("DetectSceneCuts"))
        self.assertEqual(real["snapshot"][0]["kind"], "timeline")

    def test_poll_status_waits_on_inactive_unless_told_it_ends(self):
        reads = []
        project = mock.Mock(GetX=lambda: reads.append(1) or {"JobStatus": "Inactive"})
        resolve21._poll_status(project, "GetX", timeout_s=0.02, poll_s=0.001)
        self.assertGreater(len(reads), 1)
        reads.clear()
        resolve21._poll_status(project, "GetX", timeout_s=5, ends=("inactive",))
        self.assertEqual(len(reads), 1)


if __name__ == "__main__":
    unittest.main()
