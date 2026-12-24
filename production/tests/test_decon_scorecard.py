"""
Tests for Wave 4 (Editorial Readiness Scorecard + closed-loop taste calibration):
- decon_scorecard: pre-render manifest scoring, rendered video scoring (pass vs QC defect),
  on-note musical alignment lift above chance, blueprint pacing checks, and hand.py taste fit
- decon_taste: separated hand-cut vs draft-accepted event logging, git-tree refusal, bounded
  Bayesian bias calibration, and decon_match.rank_blueprints(..., taste=...) tie-breaking
- cmd_decon: `decon score`, `decon taste`, and `decon match --taste` CLI round-trips on Python 3.9

Run: /usr/bin/python3 -m unittest production.tests.test_decon_scorecard -v
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

PROD = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROD))

from rpresolve import cmd_decon, decon_blueprint, decon_match, decon_scorecard, decon_taste, delivercheck as dc, paths  # noqa: E402


def _make_bp(bp_id="montage-a", energy="even", slot_range=(4, 12), dur_range=(6.0, 20.0)):
    return {
        "blueprint_version": 2,
        "id": bp_id,
        "source_id": bp_id,
        "archetype": "A",
        "label": "montage",
        "primitive_only": False,
        "aspect": "9:16",
        "fps": 25.0,
        "duration_range_s": list(dur_range),
        "slot_count_range": list(slot_range),
        "energy": energy,
        "hook": {"window_s": 2.0, "opening_hold_s": 2.0, "has_title_hook": False, "hook_titles": [], "opening_swell": False},
        "pacing_segments": [
            {"phase": "hold", "share": 0.4, "target_shot_s": 2.0, "scale_pref": "wide"},
            {"phase": "even", "share": 0.6, "target_shot_s": 1.6, "scale_pref": "mixed"},
        ],
        "music_cueing": {"snap_to_notes": True, "hit_share": 0.4, "swell_share": 0.1, "sfx_kind": "whoosh"},
        "required_primitives": ["exposure-flash"],
        "fallbacks": {},
        "shoot_requirements": {
            "min_gated_shots": slot_range[0],
            "preferred_energy": energy,
            "preferred_shapes": ["journey", "day-arc"],
            "needs_titles": False,
        },
    }


def _make_manifest(durs, fps=25.0, bp_id="montage-a"):
    spans, cur = [], 0.0
    for d in durs:
        spans.append({"source": "s1", "in": round(cur, 3), "out": round(cur + d, 3)})
        cur += d + 1.0
    return {
        "version": 2,
        "speech": False,
        "fps": fps,
        "aspect": "9:16",
        "blueprint_id": bp_id,
        "sources": [{"id": "s1", "path": "/tmp/fake-clip.mov"}],
        "clips": [{"name": bp_id, "spans": spans}],
    }


def _hand_profile():
    return {
        "name": "hand-cut-2026",
        "pieces": 6,
        "groups": 6,
        "slot_s": {
            "quiet": {"median": 3.4, "lo": 2.8, "hi": 4.2, "groups": 2},
            "even": {"median": 1.8, "lo": 1.4, "hi": 2.3, "groups": 3},
            "kinetic": {"median": 0.75, "lo": 0.5, "hi": 1.1, "groups": 3},
        },
    }


class TestScorecard(unittest.TestCase):
    def test_score_manifest_rewards_on_beat_and_taste_fit(self):
        bp = _make_bp()
        # 6 shots: cuts at 2.0, 4.0, 5.5, 7.0, 9.0 (exact on-beat hits)
        m = _make_manifest([2.0, 2.0, 1.5, 1.5, 2.0, 1.5])
        beats = [0.5, 2.0, 4.0, 5.5, 7.0, 9.0, 10.5]
        good = decon_scorecard.score_manifest(m, blueprint=bp, note_times={"beats_s": beats}, hand_profile=_hand_profile())
        self.assertTrue(good["ready"], good)
        self.assertEqual(good["grade"], "ready")
        self.assertGreaterEqual(good["components"]["musical_alignment"]["score"], 19.0)
        self.assertEqual(good["components"]["taste_fit"]["score"], 20.0)
        self.assertEqual(good["components"]["pacing_fit"]["score"], 20.0)
        self.assertIn("[READY]", decon_scorecard.summary(good))

        # Off-beat cuts (every beat shifted 0.4s away) + ultra-short 1-frame glitch shot
        m_bad = _make_manifest([2.0, 0.04, 2.0, 1.5, 1.5, 2.0])
        off_beats = [b + 0.42 for b in beats]
        bad = decon_scorecard.score_manifest(m_bad, blueprint=bp, note_times={"beats_s": off_beats}, hand_profile=_hand_profile())
        self.assertLess(bad["score"], good["score"] - 10.0)
        self.assertTrue(any("glitch" in i for i in bad["issues"]))
        self.assertTrue(any("chance" in i or "alignment" in i for i in bad["issues"]))

    @unittest.skipUnless(os.access(dc.FFMPEG, os.X_OK), "ffmpeg missing")
    def test_score_video_clean_vs_qc_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Clean 4-shot moving portrait video with broadcast-range bt709 tags and ~-16 LUFS tone
            clean = os.path.join(tmp, "clean-9x16.mp4")
            subprocess.run(
                [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                 "-f", "lavfi", "-i", "testsrc2=s=180x320:r=25:d=8.0",
                 "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=8.0",
                 "-filter_complex", "[0:v]negate=enable='between(n,50,99)+gte(n,150)',format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709[v];[1:a]volume=6dB[a]",
                 "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast",
                 "-c:a", "aac", "-b:a", "128k", clean],
                check=True, stdin=subprocess.DEVNULL,
            )
            bp = _make_bp(slot_range=(3, 8), dur_range=(5.0, 12.0))
            m = _make_manifest([2.0, 2.0, 2.0, 2.0])
            card = decon_scorecard.score_video(
                clean, manifest=m, blueprint=bp,
                note_times={"beats_s": [2.0, 4.0, 6.0, 8.0]},
                hand_profile=_hand_profile(),
                stabiliser=False,
            )
            self.assertEqual(card["metrics"]["qc_fail"], 0, card)
            self.assertEqual(card["metrics"]["color_transfer"], "bt709")
            self.assertGreaterEqual(card["score"], 85.0, card)
            self.assertTrue(card["ready"], card)

            # Quiet (-35 LUFS) untagged-transfer video must FAIL loudness even without --dest
            quiet_vid = os.path.join(tmp, "quiet-untagged.mp4")
            subprocess.run(
                [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                 "-f", "lavfi", "-i", "testsrc2=s=180x320:r=25:d=4.0",
                 "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=4.0",
                 "-filter_complex", "[0:v]format=yuv420p[v];[1:a]volume=-14dB[a]",
                 "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast",
                 "-c:a", "aac", "-b:a", "128k", quiet_vid],
                check=True, stdin=subprocess.DEVNULL,
            )
            q_card = decon_scorecard.score_video(quiet_vid, stabiliser=False)
            self.assertFalse(q_card["ready"], q_card)
            self.assertGreaterEqual(q_card["metrics"]["qc_fail"], 1, q_card)
            self.assertTrue(any("loudness" in i for i in q_card["issues"]), q_card)
            self.assertTrue(any("color_transfer" in i for i in q_card["issues"]), q_card)

            self.assertEqual(card["timing"]["observed"]["cuts_s"], [2.0, 4.0, 6.0])
            self.assertEqual(card["timing"]["issues"], [])
            self.assertEqual(card["metrics"]["cuts_source"], "scdet")
            self.assertIn("observed: 3 cuts", decon_scorecard.summary(card))

            # Same render, wrong edit list: do not award its claimed cuts or clock.
            wrong = decon_scorecard.score_video(clean, manifest=_make_manifest([1.0] * 7, fps=24))
            self.assertFalse(wrong["ready"])
            self.assertEqual(wrong["metrics"]["shots"], 4)
            self.assertEqual(wrong["timing"]["observed"]["frames"], 200)
            for text in ("frame rate:", "frames:", "duration:", "cuts:"):
                self.assertTrue(any(i.startswith(text) for i in wrong["timing"]["issues"]), wrong)

            # Black-filled video fails QC -> ready must be False, grade == rebuild
            black = os.path.join(tmp, "black.mp4")
            subprocess.run(
                [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                 "-f", "lavfi", "-i", "color=c=black:s=180x320:r=25:d=4.0,format=yuv420p",
                 "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "4.0",
                 "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", black],
                check=True, stdin=subprocess.DEVNULL,
            )
            bad_card = decon_scorecard.score_video(black)
            self.assertGreater(bad_card["metrics"]["qc_fail"], 0)
            self.assertFalse(bad_card["ready"])
            self.assertEqual(bad_card["grade"], "rebuild")


    @unittest.skipUnless(os.access(dc.FFMPEG, os.X_OK), "ffmpeg missing")
    def test_late_hold_and_off_beat_cut_use_presentation_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "late.mp4")
            # Leave a two-frame presentation interval at 5.92s. The last
            # cut is at 6.12s, three frames late (only two by frame index).
            subprocess.run(
                [dc.FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi",
                 "-i", "testsrc2=s=180x320:r=25:d=8", "-vf",
                 "negate=enable='between(n,50,99)+gte(n,153)',select='not(eq(n,149))'",
                 "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "ultrafast", video], check=True)
            card = decon_scorecard.score_video(video, manifest=_make_manifest([2.0] * 4),
                                               note_times={"beats_s": [2.0, 4.0, 6.0]})
            plan, seen = card["timing"]["planned"], card["timing"]["observed"]
            self.assertEqual(plan["cuts_s"], [2.0, 4.0, 6.0])
            self.assertEqual(plan["on_beat_2f"], 1.0)
            self.assertEqual(seen["gaps_s"], [[5.92, 6.0]])
            self.assertEqual(seen["frames"], 199)
            self.assertEqual(seen["cuts_s"], [2.0, 4.0, 6.12])
            self.assertEqual(card["metrics"]["on_beat_2f"], 0.667)
            self.assertIn("cuts more than 2 frames from plan: 3", card["issues"])
            self.assertIn("fewer observed cuts inside the two-frame beat window", card["issues"])
            self.assertFalse(card["ready"])


class TestTasteCalibrationAndCli(unittest.TestCase):
    def test_record_events_separation_git_refusal_and_match_rerank(self):
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = os.path.join(tmp, "review", "events.jsonl")
            # Git-tree refusal
            bad_ev = str(Path(__file__).resolve().parent / "forbidden-events.jsonl")
            with self.assertRaises(paths.OutputRefused):
                decon_taste.record_event(bad_ev, "bp-a", "picked")

            # Record hand-cut + draft-accepted verdicts for two otherwise-identical blueprints
            decon_taste.record_event(ev_path, "bp-fav", "picked", source_kind="hand-cut", shoot_id="winter-1")
            decon_taste.record_event(ev_path, "bp-fav", "picked", source_kind="draft-accepted", shoot_id="winter-2")
            decon_taste.record_event(ev_path, "bp-nope", "rejected", source_kind="draft-accepted", shoot_id="winter-1")
            decon_taste.record_event(ev_path, "bp-nope", "rejected", source_kind="draft-accepted", shoot_id="winter-2")

            cal = decon_taste.build_calibration(events=ev_path, hand_profile=_hand_profile())
            self.assertEqual(cal["events_total"], 4)
            self.assertEqual(cal["events_by_kind"], {"hand-cut": 1, "draft-accepted": 3})
            self.assertGreater(cal["blueprint_bias"]["bp-fav"], 0.0)
            self.assertLess(cal["blueprint_bias"]["bp-nope"], 0.0)
            self.assertLessEqual(abs(cal["blueprint_bias"]["bp-fav"]), decon_taste.MAX_BIAS)
            self.assertIsNotNone(cal["profiles"]["hand_cut"])
            self.assertIsNone(cal["profiles"]["draft_accepted"])

            # Verify taste re-ranks two structurally identical blueprints cleanly
            shoot = {"story": 1, "gated": 25, "mode": {"energy": "even"}, "shapes": {"journey": {"strength": 0.8}}}
            bp_fav = _make_bp("bp-fav")
            bp_nope = _make_bp("bp-nope")
            ranked = decon_match.rank_blueprints(shoot, [bp_nope, bp_fav], top_k=2, taste=cal)
            self.assertEqual(ranked[0]["blueprint_id"], "bp-fav")
            self.assertGreater(ranked[0]["score"], ranked[1]["score"])
            self.assertGreater(ranked[0]["taste_adjustment"]["delta"], 0.0)
            self.assertLess(ranked[1]["taste_adjustment"]["delta"], 0.0)

            # CLI round-trip for `decon taste`, `decon score`, and `decon match --taste`
            taste_out = os.path.join(tmp, "taste.json")
            buf = StringIO()
            with redirect_stdout(buf), redirect_stderr(StringIO()):
                rc = cmd_decon.run(argparse.Namespace(
                    action="taste", events=ev_path, record=True, blueprint="bp-fav", verdict="tweaked",
                    kind="draft-accepted", shoot="winter-3", scorecard=None, notes="trim end",
                    hand_profile=None, draft_profile=None, out=taste_out,
                ))
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertTrue(os.path.isfile(taste_out))

            m_path = os.path.join(tmp, "m.json")
            bp_path = os.path.join(tmp, "bp-fav.blueprint.json")
            score_out = os.path.join(tmp, "score.json")
            with open(m_path, "w", encoding="utf-8") as f:
                json.dump(_make_manifest([2.0, 1.8, 1.6, 1.8, 1.6]), f)
            with open(bp_path, "w", encoding="utf-8") as f:
                json.dump(bp_fav, f)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                rc_s = cmd_decon.run(argparse.Namespace(
                    action="score", target=m_path, manifest=None, blueprint=bp_path,
                    notes=None, profile=None, dest=None, out=score_out,
                ))
            self.assertEqual(rc_s, 0)
            with open(score_out, encoding="utf-8") as f:
                sc_doc = json.load(f)
            self.assertEqual(sc_doc["scorecard_version"], 1)

            shoot_path = os.path.join(tmp, "shoot.json")
            with open(shoot_path, "w", encoding="utf-8") as f:
                json.dump(shoot, f)
            match_out = os.path.join(tmp, "match.json")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                rc_m = cmd_decon.run(argparse.Namespace(
                    action="match", shoot=shoot_path, blueprints=bp_path, top=3,
                    archetype="A", music=None, taste=taste_out, out=match_out,
                ))
            self.assertEqual(rc_m, 0)
            with open(match_out, encoding="utf-8") as f:
                m_rep = json.load(f)
            self.assertTrue(m_rep["taste_applied"])

    def test_audience_telemetry_calibrates_blueprint_bias(self):
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = os.path.join(tmp, "review", "events.jsonl")
            # Both picked internally, but bp-hit holds 82% at 3s and 76% avg watch; bp-drop loses viewers
            decon_taste.record_event(
                ev_path, "bp-hit", "picked", source_kind="hand-cut",
                telemetry={"platform": "reels", "hold_3s_pct": 82.0, "avg_watch_pct": 76.0, "shares_per_1k": 14.0},
            )
            decon_taste.record_event(
                ev_path, "bp-drop", "picked", source_kind="hand-cut",
                telemetry={"platform": "reels", "hold_3s_pct": 42.0, "avg_watch_pct": 28.0, "shares_per_1k": 0.5},
            )
            cal = decon_taste.build_calibration(events=ev_path)
            self.assertGreater(cal["blueprint_bias"]["bp-hit"], cal["blueprint_bias"]["bp-drop"])
            self.assertIn("audience", cal["blueprint_stats"]["bp-hit"])
            self.assertEqual(cal["blueprint_stats"]["bp-hit"]["audience"]["avg_hold_3s_pct"], 82.0)

    def test_system_python_help_works_without_numpy(self):
        for subcmd in ("score", "taste"):
            proc = subprocess.run(
                [sys.executable, str(PROD / "resolve_workflow.py"), "decon", subcmd, "--help"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(subcmd, proc.stdout)


if __name__ == "__main__":
    unittest.main()
