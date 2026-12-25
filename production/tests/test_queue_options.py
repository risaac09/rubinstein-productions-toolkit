"""
Tests for queue_render's render options (flat_pass, disable_sizing, check_size) against the
shared Resolve fakes: each option asked for is a required setting, part of the plan, read back
from the queued job and switched off on the Deliver page again, also when the queue fails, so
the next job is graded and framed; a size is checked against Resolve's own list only when asked;
and a call without an option plans, calls and answers what it did before the options existed.

The settings and GetRenderResolutions are the 21.2 stub's. They ran on Resolve Studio 21.2.2, but no
flat job was rendered there and no size was refused.

Run: /usr/bin/python3 -m unittest tests.test_queue_options
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_deliver_queue as tdq  # noqa: E402
from rpresolve import api, deliver, workflows  # noqa: E402

FLAT, SIZING = "FlatPass", "DisableSizingAndBlankingOutput"


class Base(tdq.Base):
    call, args = tdq.TestMCP.call, tdq.TestMCP.args

    def both(self, **kw):
        dry = self.call(self.args(**kw))
        return dry, self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"], **kw))

    def sent(self, key):
        return [c[2][0][key] for c in rf.CALLS if c[1] == "SetRenderSettings" and key in c[2][0]]


class TestWithoutOptions(Base):
    def test_the_plan_the_calls_and_the_result_are_as_before(self):
        # plan_sha of the destination and its steps, taken before the options were added
        for key, sha in (
                ("youtube_16x9", "02b252144210bdb9fa677b7ba4c4a314898ccef6379e617459ba674df8fe5fbe"),
                ("client_master", "0673fc016d96a44d9a78040fb4ff4467cf4fcb199bb251d4f745dbb5cdc5be0a")):
            d = deliver.destination(self.config, key)
            steps = deliver.render_steps(d, "/out", "f.mp4", size=(3840, 2160), fps=25.0,
                                         marks=(0, 99))
            self.assertEqual(workflows.plan_sha(d, steps), sha)
        plain = self.queue(dest="linkedin_16x9", dry_run=True)
        dry = self.call(self.args())
        self.assertEqual(dry["plan_sha"], plain["plan_sha"])
        rf.CALLS.clear()
        self.twice(dest="linkedin_16x9", parts={**tdq.CLIP, "slug": "direct"})  # the core alone
        core = [c[1] for c in rf.CALLS]
        rf.CALLS.clear()
        r = self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual([c[1] for c in rf.CALLS], core)
        self.assertEqual((self.sent(FLAT), self.sent(SIZING)), ([], []))
        self.assertNotIn("GetRenderResolutions", [c[1] for c in rf.CALLS])
        self.assertEqual(set(r) - {"summary", "journal"}, set(plain) - {"policy_warnings"})
        self.assertEqual((r["warnings"], r["carried_over"]), ([], plain["carried_over"]))
        for key in (FLAT, SIZING):
            self.assertNotIn(key, r["summary"])


class TestOptions(Base):
    def test_an_option_is_planned_queued_read_back_and_switched_off(self):
        dry, r = self.both(flat_pass="on", disable_sizing=True)
        for key in (FLAT, SIZING):
            self.assertIn(key, dry["deliver_changed"])
        self.assertEqual([s for s in dry["settings"] if FLAT in s["settings"]],
                         [{"settings": {FLAT: 2}, "required": True}])
        self.assertIn("RenderAtSourceResolution", dry["carried_over"])
        self.assertIn("the grade is left out, for every clip", dry["summary"])
        self.assertEqual((r["exit_status"], r["job"][FLAT], r["job"][SIZING]), (0, 2, True), r)
        self.assertEqual((self.sent(FLAT), self.sent(SIZING)), ([2, 0], [True, False]))
        self.assertIn(f"{FLAT} was set to off after the job", r["summary"])
        self.assertNotIn(FLAT, r["unverified"])

    def test_the_next_job_is_graded(self):
        self.both(flat_pass="on")
        self.both(name={**tdq.CLIP, "slug": "graded"})
        self.assertEqual([j[FLAT] for j in self.project.jobs], [2, 0])

    def test_each_value_is_resolves_constant_and_part_of_the_plan(self):
        shas = set()
        for value, want in (("off", 0), ("clip_settings", 1), ("on", 2)):
            dry = self.call(self.args(flat_pass=value))
            shas.add(dry["plan_sha"])
            self.assertEqual(dry["render_options"], {FLAT: want})
            self.assertEqual("left out" in dry["summary"], want > 0)
        shas |= {self.call(self.args(**kw))["plan_sha"] for kw in (
            {}, {"disable_sizing": False}, {"disable_sizing": True}, {"check_size": True})}
        self.assertEqual(len(shas), 7)
        dry = self.call(self.args(flat_pass="on"))
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"]))

    def test_a_refused_option_queues_nothing_and_is_not_left_on(self):
        self.project.refuse = {SIZING}
        _, r = self.both(flat_pass="on", disable_sizing=True)
        self.assertEqual((r["exit_status"], self.project.jobs), (1, []))
        self.assertIn(f"Resolve refused {SIZING}=True", r["warnings"][0])
        self.assertEqual(self.project.render_settings[FLAT], 0)
        self.assertIn(f"COULD NOT set the Deliver page's {SIZING} to off", r["summary"])

    def test_a_queue_that_raises_leaves_no_option_on(self):
        dry = self.call(self.args(flat_pass="on"))
        with mock.patch.object(self.project, "AddRenderJob", side_effect=RuntimeError("gone")):
            with self.assertRaisesRegex(RuntimeError, "gone"):
                self.call(self.args(flat_pass="on", dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual(self.project.render_settings[FLAT], 0)

    def test_a_job_that_holds_another_value_or_does_not_say(self):
        add = self.project.AddRenderJob

        def added(**change):
            def go():
                jid = add()
                self.project.jobs[-1].update(change)
                return jid
            return go
        self.project.AddRenderJob = added(FlatPass=0)
        _, r = self.both(flat_pass="on")
        self.assertEqual((r["exit_status"], r["readback_problems"]),
                         (1, [f"{FLAT}: queued 0, expected 2"]))
        self.assertIn("but Resolve holds different values: FlatPass", r["summary"])
        self.project.AddRenderJob = added(FlatPass=None)
        _, r = self.both(flat_pass="on", name={**tdq.CLIP, "slug": "other"})
        self.assertEqual((r["exit_status"], FLAT in r["unverified"]), (0, True))

    def test_several_destinations_each_take_the_options(self):
        many = {"destination": None, "destinations": ["linkedin_16x9", "youtube_16x9"],
                "flat_pass": "on"}
        args = {k: v for k, v in self.args(**many).items() if v is not None}
        dry = self.call(args)
        r = self.call({**args, "dry_run": False, "plan_sha": dry["plan_sha"]})
        self.assertEqual((r["exit_status"], [j[FLAT] for j in self.project.jobs]), (0, [2, 2]))
        self.assertEqual(self.sent(FLAT), [2, 0, 2, 0])

    def test_a_build_without_the_constants_is_refused(self):
        for name, value in (("FLAT_PASS_ALWAYS_ON", None), ("FLAT_PASS_OFF", 3.0)):
            with mock.patch.object(rf.Resolve, name, value):
                with self.assertRaisesRegex(api.ResolveAPIError, "nothing was queued"):
                    self.call(self.args(flat_pass="on"))


class TestCheckSize(Base):
    def test_a_listed_size_queues_and_another_is_refused(self):
        _, r = self.both(check_size=True)
        self.assertEqual(r["exit_status"], 0)
        self.assertIn(("Project", "GetRenderResolutions", ("mp4", "H264")), rf.CALLS)
        self.project.resolutions = ((1280, 720),)
        with self.assertRaisesRegex(workflows.Refused, "linkedin_16x9: 1920x1080 is not among the 1"):
            self.call(self.args(check_size=True, name={**tdq.CLIP, "slug": "other"}))

    def test_the_real_run_checks_again(self):
        dry = self.call(self.args(check_size=True))
        self.project.resolutions = ((1280, 720),)
        with self.assertRaisesRegex(workflows.Refused, "not among"):
            self.call(self.args(check_size=True, dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual(self.project.jobs, [])

    def test_a_list_that_was_not_read_is_not_a_pass(self):
        for answer in (lambda *a: None, lambda *a: [], None):
            self.project.GetRenderResolutions = answer
            with self.assertRaisesRegex(workflows.Refused, "could not be checked"):
                self.call(self.args(check_size=True))


if __name__ == "__main__":
    unittest.main()
