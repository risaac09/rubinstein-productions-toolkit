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
from rpresolve import cmd_vertical, project as rpproject, workflows  # noqa: E402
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
        self.project.RenderWithQuickExport = lambda preset, info: {"JobStatus": "Complete", "CompletionPercentage": 100}
        self.project.GetRenderWithQuickExportStatus = lambda: {"JobStatus": "Complete", "CompletionPercentage": 100}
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
        Path(out_dir, "review_v1.mp4").write_bytes(b"done")
        with self.assertRaisesRegex(workflows.Refused, "already exists"):
            call("quick_export_review", {**base, "personal_mode": True}, self.resolve)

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
