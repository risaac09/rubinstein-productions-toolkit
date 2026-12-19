"""Tests for Resolve 21.2.1 guarded write tools (resolve21.py), project.py PowerGrade/dual builds,
and vertical.py auto saliency framing."""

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
from rpresolve import cmd_vertical, project as rpproject, resolve21, workflows  # noqa: E402
from rpresolve.mcp import schema, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402


REG = server.build_registry()


def call(name, args, resolve):
    tool = REG.get(name)
    args = schema.coerce(tool.input_schema, args)
    errors = schema.validate(tool.input_schema, args)
    if errors:
        raise AssertionError(errors)
    return tool.handler(schema.with_defaults(tool.input_schema, args),
                        ToolContext(session=rf.Session(resolve)))


class TestResolve21Tools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.journal = os.path.join(self.dir, "logs", "writes.jsonl")
        self.env = mock.patch.dict(os.environ, {
            "RPRESOLVE_MCP_JOURNAL": self.journal,
            "RPRESOLVE_LOCK": os.path.join(self.dir, "lock"),
            "RPRESOLVE_MCP_OUT": os.path.join(self.dir, "out"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)

        rf.CALLS.clear()
        self.clip = rf.Clip("A001.MOV", "c1", {"File Path": "/tmp/A001.MOV", "FPS": "24"})
        self.v_item = rf.Item("A001.MOV", 86400, 86448, self.clip, source=(0, 48))
        self.v_item.SmartReframe = lambda: True
        self.a_item = rf.Item("A001.MOV", 86400, 86448, self.clip, source=(0, 48))
        self.a_item.AnalyzeAudioLevels = lambda mode: {"Integrated": -14.0, "TruePeak": -2.1}
        self.tl = rf.Timeline("Cut [auto]", "tl-1", 24.0, 86400, 86448, {
            "video": [[self.v_item]], "audio": [[self.a_item]]})
        self.tl.GetNormalizeAudioModes = lambda: ["ITU-R BS.1770-4", "True Peak"]
        self.tl.NormalizeAudioLevel = lambda items, opts=None: True
        self.project = rf.Project(timelines=[self.tl], current=self.tl)
        self.project.GetSmartReframeStatus = lambda: {"JobStatus": "Complete", "CompletionPercentage": 100}
        self.project.GetQuickExportRenderPresets = lambda: ["H.264 Master", "ProRes"]
        def quick_export(preset, info):
            Path(info["TargetDir"], info["CustomName"] + ".mov").write_bytes(b"review")
            return {"JobStatus": "Render Complete"}

        self.project.RenderWithQuickExport = quick_export
        self.project.GetRenderWithQuickExportStatus = lambda: {"JobStatus": "Render Complete"}
        self.resolve = rf.Resolve(self.project)
        self.resolve.NORMALIZE_AUDIO_SET_LEVEL_RELATIVE = 0
        self.resolve.NORMALIZE_AUDIO_SET_LEVEL_INDEPENDENT = 1

    def test_smart_reframe_dry_real_and_replay_refused(self):
        args = {"project": self.project.GetName(), "timeline": "Cut [auto]"}
        dry = call("smart_reframe", args, self.resolve)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(len(dry["targets"]), 1)
        real = call("smart_reframe", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 0)
        self.assertTrue(real["results"][0]["ok"])
        with self.assertRaisesRegex(workflows.Refused, "already ran"):
            call("smart_reframe", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)

    def test_normalize_audio_dry_and_real_reads_levels(self):
        args = {"project": self.project.GetName(), "timeline": "Cut [auto]", "target_level": -14.0}
        dry = call("normalize_audio", args, self.resolve)
        self.assertTrue(dry["dry_run"])
        real = call("normalize_audio", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 0)
        self.assertEqual(real["results"][0]["levels"]["Integrated"], -14.0)

    def test_quick_export_review_enforces_personal_mode_auto_timeline_and_no_overwrite(self):
        out_dir = os.path.join(self.dir, "exports")
        os.makedirs(out_dir)
        base = {"project": self.project.GetName(), "timeline": "Cut [auto]",
                "target_dir": out_dir, "custom_name": "review_v1"}
        with self.assertRaisesRegex(workflows.Refused, "personal_mode"):
            call("quick_export_review", base, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, r"\[auto\]"):
            call("quick_export_review", {**base, "timeline": "Client Master", "personal_mode": True}, self.resolve)
        dry = call("quick_export_review", {**base, "personal_mode": True}, self.resolve)
        real = call("quick_export_review", {**base, "personal_mode": True,
                                            "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 0)
        self.assertEqual(real["output_path"], os.path.join(out_dir, "review_v1.mov"))
        with self.assertRaisesRegex(workflows.Refused, "already exists"):
            call("quick_export_review", {**base, "personal_mode": True}, self.resolve)

    def test_quick_export_refuses_online_and_unverified_presets_before_render(self):
        tool = REG.get("quick_export_review")
        allowed = tool.input_schema["properties"]["preset"]["enum"]
        self.assertEqual(allowed, ["H.264 Master", "H.265 Master", "ProRes 422 HQ"])
        self.project.GetQuickExportRenderPresets = lambda: allowed + ["YouTube", "Dropbox", "Custom"]
        render = self.project.RenderWithQuickExport = mock.Mock()
        for preset in ("YouTube", "Dropbox", "Custom"):
            with self.subTest(preset=preset), self.assertRaisesRegex(workflows.Refused, "local review preset"):
                resolve21.quick_export_review(self.resolve, self.project.GetName(), "Cut [auto]",
                                               self.dir, "test", preset=preset, personal_mode=True,
                                               dry_run=False)
        args = {"project": self.project.GetName(), "timeline": "Cut [auto]", "personal_mode": True,
                "target_dir": self.dir, "custom_name": "test"}
        for preset in allowed:
            self.assertTrue(call("quick_export_review", dict(args, preset=preset), self.resolve)["plan_sha"])
        for unavailable in ([], None, ["H.265 Master"]):
            self.project.GetQuickExportRenderPresets = lambda: unavailable
            with self.assertRaisesRegex(workflows.Refused, "did not list"):
                call("quick_export_review", args, self.resolve)
        render.assert_not_called()

    def test_quick_export_requires_confirmation_and_a_nonempty_file(self):
        args = {"project": self.project.GetName(), "timeline": "Cut [auto]", "personal_mode": True,
                "target_dir": self.dir, "custom_name": "test"}
        with self.assertRaisesRegex(workflows.Refused, "filename stem"):
            call("quick_export_review", {**args, "custom_name": "../test"}, self.resolve)
        self.project.RenderWithQuickExport = lambda *a: True
        for i, state in enumerate(("Render Failed", "Render Cancelled", "Render Complete")):
            with self.subTest(state=state), mock.patch("rpresolve.resolve21.time.sleep", side_effect=AssertionError):
                args["custom_name"] = f"trial{i}"
                self.project.GetRenderWithQuickExportStatus = lambda: {"JobStatus": state}
                dry = call("quick_export_review", args, self.resolve)
                result = call("quick_export_review", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
                self.assertEqual(result["exit_status"], 1)
                self.assertIn("nonempty" if state == "Render Complete" else state, result["problems"][0])

    def test_create_project_compares_numeric_frame_rates(self):
        pm = self.resolve.GetProjectManager()
        pm.GetProjectListInCurrentFolder = lambda: []
        for got, code in [("24.0", 0), ("23.976", 1), ("unknown", 1)]:
            with self.subTest(got=got):
                created = rf.Project(name="Sandbox")
                getter = created.GetSetting
                created.GetSetting = lambda k: got if k == "timelineFrameRate" else getter(k)
                pm.CreateProject = lambda name: created
                args = {"project": "Sandbox", "confirm_switch_from": self.project.GetName(),
                        "personal_mode": True, "fps": "24"}
                dry = call("create_project", args, self.resolve)
                real = call("create_project", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
                self.assertEqual(real["exit_status"], code, real["problems"])

    def test_create_project_enforces_personal_mode_and_switch_confirmation(self):
        pm = self.resolve.GetProjectManager()
        created_projects = {}

        def fake_create(name):
            p = rf.Project(name=name)
            p.settings["colorScienceMode"] = ""
            p.SetProjectSettingsPreset = lambda preset: True
            created_projects[name] = p
            return p

        pm.GetProjectListInCurrentFolder = lambda: [self.project.GetName(), *created_projects]
        pm.CreateProject = fake_create

        with self.assertRaisesRegex(workflows.Refused, "personal_mode"):
            call("create_project", {"project": "Winter Walk"}, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "confirm_switch_from"):
            call("create_project", {"project": "Winter Walk", "personal_mode": True}, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "already exists"):
            call("create_project", {"project": self.project.GetName(),
                                    "confirm_switch_from": self.project.GetName(),
                                    "personal_mode": True}, self.resolve)

        args = {"project": "Winter Walk", "confirm_switch_from": self.project.GetName(),
                "personal_mode": True, "color_preset": "managed-dwg", "fps": "25"}
        dry = call("create_project", args, self.resolve)
        self.assertTrue(dry["dry_run"])
        real = call("create_project", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 0, real["problems"])
        self.assertEqual(created_projects["Winter Walk"].settings["colorSpaceTimeline"],
                         "DaVinci WG/Intermediate")
        self.assertEqual(created_projects["Winter Walk"].settings["timelineFrameRate"], "25")

    def test_normalize_audio_uses_target_loudness_for_lufs_modes_and_flags_drop(self):
        seen_opts = []
        a_track = self.tl.tracks["audio"][0]
        self.tl.GetNormalizeAudioModes = lambda: ["Sample Peak Program", "ITU-R BS.1770-4"]

        def fake_norm(items, opts):
            seen_opts.append(dict(opts))
            return True

        self.tl.NormalizeAudioLevel = fake_norm
        a_track[0].AnalyzeAudioLevels = lambda mode: {"Integrated": -14.2, "TruePeak": -1.8}
        dry = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                       "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0}, self.resolve)
        real = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                        "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0,
                                        "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 0, real["problems"])
        self.assertIn("targetLoudness", seen_opts[-1])
        self.assertNotIn("targetLevel", seen_opts[-1])
        self.assertNotIn("truePeak", dry["options"])
        self.assertEqual(set(dry["options"].keys()), set(seen_opts[-1].keys()))
        self.assertEqual(dry["true_peak_ceiling_dbtp"], -1.5)

        # Undershoot: if Resolve silently drops loudness below tolerance, fail read-back
        a_track[0].AnalyzeAudioLevels = lambda mode: {"Integrated": -28.7, "TruePeak": -14.0}
        dry2 = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                        "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0}, self.resolve)
        bad = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                       "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0,
                                       "dry_run": False, "plan_sha": dry2["plan_sha"]}, self.resolve)
        self.assertEqual(bad["exit_status"], 1)
        self.assertTrue(any("below target" in p for p in bad["problems"]), bad["problems"])

        # Overshoot: if loudness jumps above target + tolerance, fail read-back
        a_track[0].AnalyzeAudioLevels = lambda mode: {"Integrated": -9.5, "TruePeak": -2.0}
        dry3 = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                        "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0}, self.resolve)
        over = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                        "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0,
                                        "dry_run": False, "plan_sha": dry3["plan_sha"]}, self.resolve)
        self.assertEqual(over["exit_status"], 1)
        self.assertTrue(any("above target" in p for p in over["problems"]), over["problems"])

        # True-peak ceiling breach: loudness on target but TruePeak exceeds true_peak (-1.5 dBTP)
        a_track[0].AnalyzeAudioLevels = lambda mode: {"Integrated": -14.1, "TruePeak": -0.4}
        dry4 = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                        "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0,
                                        "true_peak": -1.5}, self.resolve)
        hot = call("normalize_audio", {"project": self.project.GetName(), "timeline": self.tl.GetName(),
                                       "normalization_mode": "ITU-R BS.1770-4", "target_level": -14.0,
                                       "true_peak": -1.5, "dry_run": False, "plan_sha": dry4["plan_sha"]}, self.resolve)
        self.assertEqual(hot["exit_status"], 1)
        self.assertTrue(any("exceeds ceiling" in p for p in hot["problems"]), hot["problems"])

    def test_smart_reframe_reports_failed_items_opens_edit_and_falls_back(self):
        v1 = rf.Item("A001.MOV", 86400, 86448, self.clip, source=(0, 48))
        v2 = rf.Item("A002.MOV", 86448, 86496, self.clip, source=(0, 48))
        v3 = rf.Item("A003.MOV", 86496, 86544, self.clip, source=(0, 48))
        v1.SmartReframe = lambda: True
        v2.SmartReframe = lambda: False
        v3.SmartReframe = lambda: True
        self.tl.tracks["video"] = [[v1, v2, v3]]
        pages = []
        orig_open = self.resolve.OpenPage
        self.resolve.OpenPage = lambda p: (pages.append(p), orig_open(p))[1]

        args = {"project": self.project.GetName(), "timeline": "Cut [auto]"}
        dry = call("smart_reframe", args, self.resolve)
        real = call("smart_reframe", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(real["exit_status"], 1)
        self.assertEqual(real["failed_items"], [2])
        self.assertIn("edit", pages)
        self.assertIn("[2]", real["summary"])
        self.assertIn("reframe_apply", real["summary"])

        # Fallback helper routes ONLY failed_items to workflows.reframe_apply
        with mock.patch("rpresolve.workflows.reframe_apply", return_value={"exit_status": 0, "items": [2]}) as m:
            fb = resolve21.smart_reframe_fallback(
                self.resolve, self.project.GetName(), "Cut [auto]", real, {"items": []}, dry_run=True
            )
            self.assertEqual(fb["items"], [2])
            m.assert_called_once()
            self.assertEqual(m.call_args.kwargs["items"], [2])

        # Clean SmartReframe result skips fallback without touching Resolve
        noop = resolve21.smart_reframe_fallback(
            self.resolve, self.project.GetName(), "Cut [auto]", {"failed_items": []}, {"items": []}
        )
        self.assertTrue(noop["skipped"])
        self.assertEqual(noop["exit_status"], 0)


class TestProjectPowerGradeAndVerticalAuto(unittest.TestCase):
    def test_project_answer_accepts_drx_and_none(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = {"work_root": td, "landing_root": None, "indexer": None,
                   "offsite_remote": None, "sheets_root": None, "music_root": None}
            rpproject.answer(cfg, "winter", True, look="/grades/LowContrast.drx", say=lambda *a: None)
            st = json.loads(Path(td, "winter", "project.json").read_text())
            self.assertEqual(st["answers"]["look"]["drx"], "/grades/LowContrast.drx")
            g = rpproject._grade_args(st["answers"]["look"], "winter [auto]", 1)
            self.assertEqual(g, {"timeline": "winter [auto]", "track": 1,
                                 "drx": {"path": "/grades/LowContrast.drx"}, "overwrite": True})

            rpproject.answer(cfg, "scratch", True, look="none", say=lambda *a: None)
            st2 = json.loads(Path(td, "scratch", "project.json").read_text())
            self.assertIsNone(rpproject._grade_args(st2["answers"]["look"], "scratch [auto]", 1))

    def test_vertical_auto_mode_uses_saliency_when_no_face(self):
        seen_kw = {}

        def fake_planner(items, **kw):
            seen_kw.update(kw)
            return {"items": [{"status": "scene", "entry": {"x": 1440.0, "src": [1920, 1080]},
                               "reason": "no face; saliency centre"}]}

        items = [{"name": "snow_wide", "path": "/tmp/snow.mov", "in": 0.0, "out": 3.0, "size": [1920, 1080]}]
        crops = cmd_vertical.plan(items, mode="auto", planner=fake_planner)
        self.assertTrue(seen_kw.get("scene"))
        self.assertEqual(crops["items"][0]["how"], "saliency")
        self.assertEqual(crops["items"][0]["status"], "scene")
        self.assertAlmostEqual(crops["items"][0]["cx"], 0.75, places=3)


if __name__ == "__main__":
    unittest.main()
