"""
Tests for R-03a (MCP core slimming, <40k byte budget, profiles, frozen hiding,
outputSchema, audio_state, resolve_status RCM), R-03b (taste-profile.json,
footage_index/edit.py taste parsing, review/events.jsonl vs publish-telemetry.jsonl
separation), and R-12 (manual-first bilingual audience telemetry CLI + decon_taste
calibration integration).

Stdlib only; no Resolve or media required.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PROD = HERE.parent
sys.path.insert(0, str(PROD))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from rpresolve import cli, cmd_telemetry, decon_taste, paths, reviewlog, tastedistill  # noqa: E402
from rpresolve.mcp import protocol, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402
from test_mcp import Harness, init  # noqa: E402

SERVER = PROD / "resolve_mcp.py"


class TestMCPCoreSlimmingAndProfiles(unittest.TestCase):
    def test_default_core_profile_is_under_40kb_and_hides_frozen_tools(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RPRESOLVE_MCP_PROFILE", None)
            os.environ.pop("RPRESOLVE_MCP_FROZEN", None)
            reg = server.build_registry()
            h = Harness(reg)
            try:
                init_res = init(h, "2025-11-25")["result"]
                h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                tools = h.recv()["result"]["tools"]
            finally:
                h.close()

        names = {t["name"] for t in tools}
        self.assertGreaterEqual(len(tools), 22)
        self.assertLessEqual(len(tools), 28)
        self.assertEqual(names, set(server.CORE_TOOLS))
        for essential in ("resolve_status", "audio_state", "deliver_check", "qc",
                          "detect", "balance", "reframe_plan", "queue_render"):
            self.assertIn(essential, names)
        for frozen in ("apply_effect", "vertical_apply", "perceive"):
            self.assertNotIn(frozen, names)

        # Upfront byte budget: tools/list JSON + INSTRUCTIONS strictly < 40,000 bytes (< 10k tokens)
        tools_bytes = len(json.dumps({"tools": tools}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        instr_bytes = len(server.INSTRUCTIONS.encode("utf-8"))
        combined = tools_bytes + instr_bytes
        self.assertLess(combined, 40000, f"core MCP payload {combined} B exceeds 40,000 B budget")
        self.assertEqual(init_res["protocolVersion"], "2025-11-25")

        # At least top 15 core tools expose a valid object outputSchema under 2025-11-25
        with_schema = [t for t in tools if "outputSchema" in t]
        self.assertGreaterEqual(len(with_schema), 15)
        for t in with_schema:
            self.assertEqual(t["outputSchema"]["type"], "object", t["name"])

    def test_output_schema_omitted_for_legacy_2024_protocol(self):
        reg = server.build_registry(profile="core", include_frozen=False)
        h = Harness(reg)
        try:
            init(h, "2024-11-05")
            h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            tools = h.recv()["result"]["tools"]
        finally:
            h.close()
        self.assertTrue(all("outputSchema" not in t for t in tools))

    def test_full_profile_and_frozen_opt_in(self):
        reg = server.build_registry()
        with mock.patch.dict(os.environ, {"RPRESOLVE_MCP_PROFILE": "full", "RPRESOLVE_MCP_FROZEN": "0"}):
            full_names = {t.name for t in reg.list_visible()}
        self.assertEqual(len(full_names), 82)
        for frozen in server.FROZEN_TOOLS:
            self.assertNotIn(frozen, full_names)
        self.assertIn("selects", full_names)
        self.assertIn("audio_state", full_names)

        with mock.patch.dict(os.environ, {"RPRESOLVE_MCP_PROFILE": "full", "RPRESOLVE_MCP_FROZEN": "1"}):
            all_names = {t.name for t in reg.list_visible()}
        self.assertEqual(len(all_names), 85)
        for frozen in server.FROZEN_TOOLS:
            self.assertIn(frozen, all_names)

        with mock.patch.dict(os.environ, {"RPRESOLVE_MCP_PROFILE": "core", "RPRESOLVE_MCP_FROZEN": "1"}):
            core_frozen = {t.name for t in reg.list_visible()}
        self.assertEqual(core_frozen, set(server.CORE_TOOLS) | set(server.FROZEN_TOOLS))

    def test_subprocess_default_profile_under_40kb(self):
        env = dict(os.environ, RPRESOLVE_MCP_NO_RESOLVE="1")
        env.pop("RPRESOLVE_MCP_PROFILE", None)
        env.pop("RPRESOLVE_MCP_FROZEN", None)
        p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        out, err = p.communicate(b"".join(json.dumps(r).encode() + b"\n" for r in reqs), timeout=60)
        self.assertEqual(p.returncode, 0, err.decode()[-400:])
        by_id = {m["id"]: m for m in (json.loads(line) for line in out.decode().splitlines())}
        instr = by_id[1]["result"]["instructions"]
        tools = by_id[2]["result"]["tools"]
        total = len(json.dumps({"tools": tools}, separators=(",", ":")).encode("utf-8")) + len(instr.encode("utf-8"))
        self.assertLess(total, 40000)
        self.assertEqual(len(tools), len(server.CORE_TOOLS))


class TestTasteLoopRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.realpath(self.tmp.name)

    def _ev(self, choice="A", question="look", opts=None):
        return {
            "ts": "2026-12-16T10:00:00Z", "project": "P-0001", "step": "look",
            "question": question, "options": opts or {"A": "print-teal.cube", "B": "neutral.cube"},
            "choice": choice, "reason": None, "device": "desktop",
        }

    def test_tastedistill_emits_structured_json_alongside_markdown(self):
        log = os.path.join(self.dir, "events.jsonl")
        rows = [self._ev("A")] * 6 + [self._ev("B")]
        Path(log).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        md_out = os.path.join(self.dir, "taste-profile.md")
        md_text, profile, json_out = tastedistill.build_files(log, md_out, updated_ts="2026-12-16T12:00:00Z")
        self.assertTrue(os.path.isfile(md_out))
        self.assertTrue(os.path.isfile(json_out))
        self.assertEqual(json_out, os.path.join(self.dir, "taste-profile.json"))
        self.assertIn("- Rule: prefers print-teal.cube (6 of 7)", md_text)

        saved = json.loads(Path(json_out).read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["updated_ts"], "2026-12-16T12:00:00Z")
        self.assertEqual(saved["prefers"], {"look": "print-teal.cube"})
        self.assertEqual(len(saved["rules"]), 1)
        rule = saved["rules"][0]
        self.assertEqual(rule["axis"], "look")
        self.assertEqual(rule["direction"], "print-teal.cube")
        self.assertEqual(rule["wins"], 6)
        self.assertEqual(rule["total"], 7)
        self.assertAlmostEqual(rule["confidence"], round(6 / 7, 4), places=4)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "numpy missing")
    def test_footage_index_edit_reads_json_rule_prefers_and_legacy_over(self):
        import types
        stubs = {}
        try:
            import sqlite_vec  # noqa: F401
            import torch  # noqa: F401
        except ImportError:
            stubs["footage_index.embed"] = types.ModuleType("footage_index.embed")
            stubs["footage_index.search"] = types.ModuleType("footage_index.search")
            stubs["footage_index.shoot"] = types.ModuleType("footage_index.shoot")
            stubs["footage_index.gate"] = types.ModuleType("footage_index.gate")
            stubs["footage_index.trim"] = types.ModuleType("footage_index.trim")
        with mock.patch.dict(sys.modules, stubs):
            from footage_index import edit as fi_edit
        looks = ["print-teal", "warm-film", "cool-slate", "neutral"]

        # 1. Structured taste-profile.json
        json_path = os.path.join(self.dir, "taste-profile.json")
        Path(json_path).write_text(json.dumps({
            "version": 1, "updated_ts": "2026-12-16T12:00:00Z",
            "rules": [{"axis": "look", "direction": "print-teal", "wins": 5, "total": 5, "confidence": 1.0}],
            "prefers": {"look": "print-teal"},
        }), encoding="utf-8")
        _, matched_json = fi_edit.taste(looks, taste_path=json_path, events_path="")
        self.assertEqual(matched_json, {"print-teal"})

        # 2. Markdown with `- Rule: prefers <direction> (N of M)` (no sibling json)
        md_dir = os.path.join(self.dir, "mdonly")
        os.makedirs(md_dir)
        md_path = os.path.join(md_dir, "taste-profile.md")
        Path(md_path).write_text(
            "# Taste profile\n\n## look\n- Rule: prefers warm-film (5 of 6)\n"
            "- Legacy: cool-slate over neutral\n",
            encoding="utf-8",
        )
        _, matched_md = fi_edit.taste(looks, taste_path=md_path, events_path="")
        self.assertEqual(matched_md, {"warm-film", "cool-slate"})

        # 3. Markdown with sibling taste-profile.json auto-discovered
        both_dir = os.path.join(self.dir, "both")
        os.makedirs(both_dir)
        both_md = os.path.join(both_dir, "taste-profile.md")
        both_json = os.path.join(both_dir, "taste-profile.json")
        Path(both_md).write_text("# Taste profile\n", encoding="utf-8")
        Path(both_json).write_text(json.dumps({
            "version": 1, "updated_ts": "2026-12-16T12:00:00Z",
            "rules": [{"axis": "look", "direction": "warm-film.cube", "wins": 6, "total": 6, "confidence": 1.0}],
            "prefers": {"look": "warm-film.cube"},
        }), encoding="utf-8")
        _, matched_both = fi_edit.taste(looks, taste_path=both_md, events_path="")
        self.assertEqual(matched_both, {"warm-film"})

    def test_events_jsonl_and_publish_telemetry_separation_and_private_ledger(self):
        # Private git-synced review repo (outside the public toolkit repo)
        priv_repo = os.path.join(self.dir, "private-ledger")
        os.makedirs(priv_repo)
        subprocess.run(["git", "init", "-q", priv_repo], check=True)
        review_dir = os.path.join(priv_repo, "review")
        events_path = os.path.join(review_dir, reviewlog.EVENTS_FILENAME)
        tel_path = decon_taste.default_telemetry_path(review_dir)
        self.assertTrue(tel_path.endswith("publish-telemetry.jsonl"))

        # Default refuses git repo
        with self.assertRaises(reviewlog.Refused):
            reviewlog.append(priv_repo, "P-0001", "sound", "desktop", choice="approve",
                             question="ear_check", log_path=events_path)

        # allow_private_ledger permits lightweight .jsonl in private git repo
        row = reviewlog.append(priv_repo, "P-0001", "sound", "desktop", choice="approve",
                               question="ear_check", log_path=events_path,
                               allow_private_ledger=True)
        self.assertTrue(reviewlog.is_review_event(row))

        # Still refuses this public toolkit repository even with allow_private_ledger
        with self.assertRaises(reviewlog.Refused):
            reviewlog.append(str(PROD), "P-0001", "sound", "desktop", choice="approve",
                             log_path=os.path.join(str(PROD), "forbidden.jsonl"),
                             allow_private_ledger=True)

        # Backward compat: decon_taste reads legacy blueprint rows from events.jsonl
        legacy = os.path.join(self.dir, "legacy-events.jsonl")
        decon_taste.record_event(legacy, "bp-legacy", "picked", source_kind="hand-cut")
        self.assertEqual(len(decon_taste.load_events(legacy)), 1)


class TestBilingualTelemetryCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.realpath(self.tmp.name)
        self.log = os.path.join(self.dir, "review", "publish-telemetry.jsonl")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["telemetry", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_auto_discovered_by_cli(self):
        names = [m.NAME for m in cli.commands()]
        self.assertIn("telemetry", names)

    def test_log_and_summary_across_platforms_and_languages_feeds_decon_taste(self):
        # YouTube Day-7 English
        code, out, err = self.run_cli(
            "log", "--log", self.log, "--piece", "sw-014-craft", "--platform", "youtube",
            "--window", "day7", "--lang", "en", "--published-at", "2026-12-09",
            "--blueprint-id", "bp-essay-01",
            "--views", "1450", "--avd-pct", "64.2", "--ctr-pct", "7.1", "--shares-per-1k", "11.5",
            "--substantive-replies", "8", "--dm-conversations", "3",
            "--resonance-quote", "This named the exact friction in my studio.", "--inquiries", "1",
        )
        self.assertEqual((code, err), (0, ""))
        rec1 = json.loads(out)
        self.assertEqual(rec1["record_type"], "publish_telemetry")
        self.assertEqual(rec1["lang"], "en")
        self.assertEqual(rec1["nomadic_resonance"]["inquiries"], 1)

        # Instagram Trial Reel Day-7 Spanish
        code, out, err = self.run_cli(
            "log", "--log", self.log, "--piece", "sw-014-reel-es", "--platform", "instagram_trial_reel",
            "--window", "day7", "--lang", "es", "--blueprint-id", "bp-essay-01",
            "--views", "8200", "--hold-3s-pct", "79.0", "--avg-watch-pct", "71.5",
            "--non-follower-reach-pct", "94.0", "--trial-promoted", "yes", "--shares-per-1k", "14.2",
            "--substantive-replies", "5", "--dm-conversations", "4",
            "--resonance-quote", "Me dio ganas de volver a filmar con calma.", "--inquiries", "0",
        )
        self.assertEqual((code, err), (0, ""))

        # Substack Day-28 Bilingual
        code, out, err = self.run_cli(
            "log", "--log", self.log, "--piece", "sw-014-letter", "--platform", "substack",
            "--window", "day28", "--lang", "bilingual",
            "--open-rate-pct", "58.4", "--click-rate-pct", "9.1", "--reply-rate-pct", "3.2",
            "--free-subs-gained", "24", "--paid-conversions", "2",
            "--substantive-replies", "12", "--dm-conversations", "5",
            "--resonance-quote", "Best framing of pacing I have read all year.", "--inquiries", "2",
        )
        self.assertEqual((code, err), (0, ""))

        # Summary JSON + decon_taste output
        taste_out = os.path.join(self.dir, "review", "taste-calibration.json")
        code, out, err = self.run_cli("summary", "--log", self.log, "--json", "--taste-out", taste_out)
        self.assertEqual((code, err), (0, ""))
        rep = json.loads(out)
        self.assertEqual(rep["records"], 3)
        self.assertEqual(rep["by_lang"], {"en": 1, "es": 1, "bilingual": 1})
        self.assertEqual(rep["by_platform"], {"youtube": 1, "instagram_trial_reel": 1, "substack": 1})
        self.assertEqual(rep["nomadic_resonance"]["substantive_replies"], 25)
        self.assertEqual(rep["nomadic_resonance"]["dm_conversations"], 12)
        self.assertEqual(rep["nomadic_resonance"]["inquiries"], 3)

        # Verify decon_taste calibration received positive blueprint signal
        cal = json.loads(Path(taste_out).read_text(encoding="utf-8"))
        self.assertIn("bp-essay-01", cal["blueprint_bias"])
        self.assertGreater(cal["blueprint_bias"]["bp-essay-01"], 0.0)
        self.assertEqual(cal["publish_telemetry"]["records"], 3)
        self.assertGreater(cal["publish_telemetry"]["avg_signal"], 0.0)

        # Filter by language
        code, out, _ = self.run_cli("summary", "--log", self.log, "--lang", "es", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["records"], 1)

        # Human-readable text summary
        code, out, _ = self.run_cli("summary", "--log", self.log)
        self.assertEqual(code, 0)
        self.assertIn("nomadic resonance: replies=25, dms=12, inquiries=3", out)

    def test_refuses_missing_or_invalid_nomadic_resonance_and_transcripts(self):
        # Missing mandatory Nomadic Resonance flags causes argparse exit 2
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli("log", "--log", self.log, "--piece", "sw-01",
                         "--platform", "youtube", "--window", "day7")
        self.assertEqual(ctx.exception.code, 2)

        # Empty quote refused
        code, _, err = self.run_cli(
            "log", "--log", self.log, "--piece", "sw-01", "--platform", "youtube",
            "--window", "day7", "--substantive-replies", "1", "--dm-conversations", "0",
            "--resonance-quote", "   ", "--inquiries", "0",
        )
        self.assertEqual(code, 2)
        self.assertIn("non-empty", err)

        # Transcript SRT timestamp refused
        code, _, err = self.run_cli(
            "log", "--log", self.log, "--piece", "sw-01", "--platform", "youtube",
            "--window", "day7", "--substantive-replies", "1", "--dm-conversations", "0",
            "--resonance-quote", "00:00:01,000 --> 00:00:03,000 Hello", "--inquiries", "0",
        )
        self.assertEqual(code, 2)
        self.assertIn("transcript", err)

    def test_private_ledger_flag_allows_private_git_jsonl_but_refuses_media_and_public_repo(self):
        priv_repo = os.path.join(self.dir, "private-ledger")
        os.makedirs(priv_repo)
        subprocess.run(["git", "init", "-q", priv_repo], check=True)
        priv_log = os.path.join(priv_repo, "review", "publish-telemetry.jsonl")

        base = [
            "log", "--piece", "sw-02", "--platform", "substack", "--window", "day7",
            "--substantive-replies", "2", "--dm-conversations", "1",
            "--resonance-quote", "Clear and grounded.", "--inquiries", "0",
        ]
        # Refused without --allow-private-ledger
        code, _, err = self.run_cli(*base, "--log", priv_log)
        self.assertEqual(code, 2)
        self.assertIn("git working tree", err)

        # Allowed with --allow-private-ledger
        code, _, err = self.run_cli(*base, "--log", priv_log, "--allow-private-ledger")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(os.path.isfile(priv_log))

        # Media / transcript files STILL refused even with --allow-private-ledger
        for bad in ("clip.mov", "captions.srt", "audio.wav", "clip.raw.json", "notes.txt"):
            code, _, err = self.run_cli(*base, "--log", os.path.join(priv_repo, bad), "--allow-private-ledger")
            self.assertEqual(code, 2, bad)

        # Public toolkit repo STILL refused even with --allow-private-ledger
        code, _, err = self.run_cli(*base, "--log", os.path.join(str(PROD), "leak.jsonl"), "--allow-private-ledger")
        self.assertEqual(code, 2)
        self.assertIn("this repository", err)


if __name__ == "__main__":
    unittest.main()
