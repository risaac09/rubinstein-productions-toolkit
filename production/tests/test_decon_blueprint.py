"""
Tests for Wave 2 reference-driven editing modules:
- decon_blueprint: blueprint_v2 compilation from triage JSON, schema validation,
  fallback checks against cmd_effect.WIRING, and shelf batch builder.
- decon_match: shoot-to-reference compatibility gate (shoot.py profile + story.py
  find JSON), ranking, and footage-first loose blueprint compiler (duration clamping,
  note-time cut warping, SFX peak_s alignment, v2 manifest / sfx.entries / assemble
  compatibility).
- cmd_decon: `decon blueprint` and `decon match` CLI round-trips and git-tree refusal.

Stdlib only (Python 3.9+ safe).
Run: ~/.venvs/rp-tools/bin/python -m unittest production.tests.test_decon_blueprint -v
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

from rpresolve import (  # noqa: E402
    cmd_assemble,
    cmd_decon,
    cutlist,
    decon_blueprint,
    decon_match,
    interchange,
    paths,
    sfx,
)
from rpresolve.cmd_effect import WIRING as MACROS  # noqa: E402


def _triage_type_a(ident="alpine-kinetic-01", with_white_flash=True):
    return {
        "triage_version": 1,
        "file": f"{ident}.mp4",
        "width": 1080,
        "height": 1920,
        "aspect": "9:16",
        "meta": {
            "id": ident,
            "uploader": "trailmaker",
            "title": "Kinetic trail montage with white flash transition" if with_white_flash else "Trail montage",
            "description": "Fast visual edit",
            "tags": ["hiking", "montage"],
        },
        "verdict": {
            "archetype": "A",
            "label": "montage",
            "confidence": 0.91,
            "scores": {"A": 5.8, "B": 0.0, "C": 1.2, "D": 0.0},
            "reasons": ["full-frame multi-shot camera edit"],
            "route": "blueprint_montage",
            "compatible_with_decon_recipe": True,
        },
        "pacing": {
            "shot_count": 12,
            "cuts": 11,
            "duration_s": 14.4,
            "fps": 24,
            "cuts_per_min": 45.8,
            "median_shot_s": 1.0,
            "min_shot_s": 0.4,
            "max_shot_s": 2.4,
            "cv": 0.45,
            "opening_shot_s": 2.4,
            "burst_shots": 4,
            "burst_runs": 1,
            "phases": ["hold", "burst", "even"],
        },
        "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.1},
        "viewport": None,
        "effects": {"flashes": 2 if with_white_flash else 0, "ramps": 0, "freezes": 0},
        "titles": {
            "read": True,
            "ui_count": 0,
            "title_count": 1,
            "caption_count": 0,
            "ui_ratio": 0.0,
            "kinetic_count": 0,
            "hook_titles": ["BEGIN"],
            "kept": [],
        },
        "sound": {
            "read": True,
            "hit_share": 0.55,
            "swell_share": 0.36,
            "swells_count": 4,
            "swell_hits_count": 4,
            "swells": [{"peak_s": 1.6, "kind": "whoosh"}],
            "swell_hits": [
                {"cut": 1, "peak_s": 1.6, "kind": "whoosh"},
                {"cut": 4, "peak_s": 5.2, "kind": "whoosh"},
                {"cut": 7, "peak_s": 8.4, "kind": "whoosh"},
                {"cut": 9, "peak_s": 11.0, "kind": "riser"},
            ],
            "span_shares": {"music": 0.92, "speech": 0.0, "sung": 0.0},
        },
        "vlm": {"used": False, "backend": "none"},
    }


def _triage_type_a_quiet(ident="slow-dawn-02"):
    return {
        "triage_version": 1,
        "file": f"{ident}.mp4",
        "width": 1920,
        "height": 1080,
        "aspect": "16:9",
        "meta": {"id": ident, "title": "Calm winter landscape film", "tags": ["nature"]},
        "verdict": {
            "archetype": "A",
            "label": "montage",
            "confidence": 0.85,
            "scores": {"A": 4.5, "B": 0.0, "C": 0.0, "D": 0.0},
            "reasons": ["calm multi-shot edit"],
            "route": "blueprint_montage",
            "compatible_with_decon_recipe": True,
        },
        "pacing": {
            "shot_count": 6,
            "cuts": 5,
            "duration_s": 22.0,
            "fps": 24,
            "cuts_per_min": 13.6,
            "median_shot_s": 3.6,
            "min_shot_s": 2.4,
            "max_shot_s": 4.8,
            "cv": 0.25,
            "opening_shot_s": 4.2,
            "burst_shots": 0,
            "burst_runs": 0,
            "phases": ["hold", "hold", "hold"],
        },
        "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.2},
        "viewport": None,
        "effects": {"flashes": 0, "ramps": 0, "freezes": 0},
        "titles": {
            "read": True,
            "ui_count": 0,
            "title_count": 0,
            "caption_count": 0,
            "ui_ratio": 0.0,
            "kinetic_count": 0,
            "hook_titles": [],
            "kept": [],
        },
        "sound": {
            "read": True,
            "hit_share": 0.15,
            "swell_share": 0.0,
            "swells_count": 0,
            "swell_hits_count": 0,
            "swells": [],
            "swell_hits": [],
            "span_shares": {"music": 0.85, "speech": 0.0, "sung": 0.0},
        },
        "vlm": {"used": False, "backend": "none"},
    }


def _triage_type_b(ident="narrative-hook-03"):
    return {
        "triage_version": 1,
        "file": f"{ident}.mp4",
        "width": 1080,
        "height": 1920,
        "aspect": "9:16",
        "meta": {"id": ident, "title": "Three lessons from field work", "tags": ["storytelling"]},
        "verdict": {
            "archetype": "B",
            "label": "narrative",
            "confidence": 0.88,
            "scores": {"A": 1.0, "B": 5.4, "C": 0.0, "D": 0.0},
            "reasons": ["speech-led audio"],
            "route": "narrative_hook_pattern",
            "compatible_with_decon_recipe": True,
        },
        "pacing": {
            "shot_count": 8,
            "cuts": 7,
            "duration_s": 24.0,
            "fps": 30,
            "cuts_per_min": 17.5,
            "median_shot_s": 2.9,
            "min_shot_s": 1.5,
            "max_shot_s": 4.5,
            "cv": 0.32,
            "opening_shot_s": 3.0,
            "burst_shots": 0,
            "burst_runs": 0,
            "phases": ["hold", "even", "hold"],
        },
        "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.25},
        "viewport": None,
        "effects": {"flashes": 0, "ramps": 0, "freezes": 0},
        "titles": {
            "read": True,
            "ui_count": 0,
            "title_count": 1,
            "caption_count": 8,
            "ui_ratio": 0.0,
            "kinetic_count": 0,
            "hook_titles": ["STOP DOING THIS"],
            "kept": [],
        },
        "sound": {
            "read": True,
            "hit_share": 0.1,
            "swell_share": 0.0,
            "swells_count": 0,
            "swell_hits_count": 0,
            "swells": [],
            "swell_hits": [],
            "span_shares": {"music": 0.15, "speech": 0.85, "sung": 0.0},
        },
        "vlm": {"used": False, "backend": "none"},
    }


def _triage_type_c(ident="vfx-whip-04"):
    return {
        "triage_version": 1,
        "file": f"{ident}.mp4",
        "width": 1080,
        "height": 1920,
        "aspect": "9:16",
        "meta": {"id": ident, "title": "Whip pan and white flash speed ramp trick", "tags": ["vfx", "transition"]},
        "verdict": {
            "archetype": "C",
            "label": "vfx_trick",
            "confidence": 0.90,
            "scores": {"A": 1.4, "B": 0.0, "C": 6.2, "D": 0.0},
            "reasons": ["effect-heavy shots"],
            "route": "extract_motion_or_sfx_primitive",
            "compatible_with_decon_recipe": False,
        },
        "pacing": {
            "shot_count": 9,
            "cuts": 8,
            "duration_s": 9.0,
            "fps": 30,
            "cuts_per_min": 53.3,
            "median_shot_s": 0.55,
            "min_shot_s": 0.25,
            "max_shot_s": 1.2,
            "cv": 0.5,
            "opening_shot_s": 0.9,
            "burst_shots": 5,
            "burst_runs": 2,
            "phases": ["even", "burst", "burst"],
        },
        "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.1},
        "viewport": None,
        "effects": {"flashes": 3, "ramps": 2, "freezes": 1},
        "titles": {
            "read": True,
            "ui_count": 0,
            "title_count": 2,
            "caption_count": 0,
            "ui_ratio": 0.0,
            "kinetic_count": 2,
            "hook_titles": [],
            "kept": [],
        },
        "sound": {
            "read": True,
            "hit_share": 0.5,
            "swell_share": 0.5,
            "swells_count": 4,
            "swell_hits_count": 4,
            "swells": [{"peak_s": 1.0, "kind": "riser"}],
            "swell_hits": [{"cut": 1, "peak_s": 1.0, "kind": "riser"}],
            "span_shares": {"music": 0.85, "speech": 0.0, "sung": 0.0},
        },
        "vlm": {"used": False, "backend": "none"},
    }


def _triage_type_d(ident="resolve-tut-05"):
    return {
        "triage_version": 1,
        "file": f"{ident}.mp4",
        "width": 1920,
        "height": 1080,
        "aspect": "16:9",
        "meta": {"id": ident, "title": "DaVinci Resolve node tree tutorial", "tags": ["davinci", "tutorial"]},
        "verdict": {
            "archetype": "D",
            "label": "tutorial_grade",
            "confidence": 0.95,
            "scores": {"A": 0.0, "B": 0.0, "C": 0.0, "D": 8.4},
            "reasons": ["screen-recording motion signature"],
            "route": "look_or_technique_study_skip_recipe",
            "compatible_with_decon_recipe": False,
        },
        "pacing": {
            "shot_count": 3,
            "cuts": 2,
            "duration_s": 30.0,
            "fps": 30,
            "cuts_per_min": 4.0,
            "median_shot_s": 10.0,
            "min_shot_s": 8.0,
            "max_shot_s": 12.0,
            "cv": 0.16,
            "opening_shot_s": 10.0,
            "burst_shots": 0,
            "burst_runs": 0,
            "phases": ["hold", "hold", "hold"],
        },
        "screen": {"looks_like_screen": True, "holds_per_min": 20.0, "still": 0.92},
        "viewport": {"x": 0.1, "y": 0.1, "w": 0.6, "h": 0.5},
        "effects": {"flashes": 0, "ramps": 0, "freezes": 4},
        "titles": {
            "read": True,
            "ui_count": 30,
            "title_count": 2,
            "caption_count": 0,
            "ui_ratio": 0.93,
            "kinetic_count": 0,
            "hook_titles": [],
            "kept": [],
        },
        "sound": {"read": False, "reason": "disabled"},
        "vlm": {"used": False, "backend": "none"},
    }


class TestBlueprintCompilationAndValidation(unittest.TestCase):
    def test_from_triage_type_a_and_b_and_c_and_refuses_d(self):
        bp_a = decon_blueprint.from_triage(_triage_type_a())
        self.assertEqual(decon_blueprint.validate(bp_a), [])
        self.assertEqual(bp_a["blueprint_version"], 2)
        self.assertEqual(bp_a["archetype"], "A")
        self.assertEqual(bp_a["label"], "montage")
        self.assertFalse(bp_a["primitive_only"])
        self.assertEqual(bp_a["energy"], "kinetic")
        self.assertTrue(bp_a["hook"]["has_title_hook"])
        self.assertTrue(bp_a["hook"]["opening_swell"])
        self.assertEqual(bp_a["music_cueing"]["sfx_kind"], "whoosh")
        self.assertTrue(bp_a["music_cueing"]["snap_to_notes"])
        self.assertIn("white-matte-flash", bp_a["required_primitives"])
        self.assertIn("white-matte-flash", MACROS)
        self.assertNotIn("white-matte-flash", bp_a["fallbacks"])
        self.assertNotIn("slots", bp_a)

        bp_b = decon_blueprint.from_triage(_triage_type_b())
        self.assertEqual(decon_blueprint.validate(bp_b), [])
        self.assertEqual(bp_b["archetype"], "B")
        self.assertFalse(bp_b["primitive_only"])
        self.assertTrue(bp_b["shoot_requirements"]["needs_titles"])
        self.assertEqual(bp_b["hook"]["hook_titles"], ["STOP DOING THIS"])

        bp_c = decon_blueprint.from_triage(_triage_type_c())
        self.assertEqual(decon_blueprint.validate(bp_c), [])
        self.assertEqual(bp_c["archetype"], "C")
        self.assertTrue(bp_c["primitive_only"])
        self.assertIn("whip-pan", bp_c["required_primitives"])
        self.assertEqual(bp_c["fallbacks"]["whip-pan"], "zoom-push")
        self.assertIn("freeze-frame", bp_c["required_primitives"])
        self.assertIsNone(bp_c["fallbacks"]["freeze-frame"])
        self.assertEqual(bp_c["music_cueing"]["sfx_kind"], "riser")

        with self.assertRaises(ValueError):
            decon_blueprint.from_triage(_triage_type_d())
        bp_d = decon_blueprint.from_triage(_triage_type_d(), force=True)
        self.assertEqual(decon_blueprint.validate(bp_d), [])
        self.assertEqual(bp_d["archetype"], "D")

    def test_validate_catches_schema_and_fallback_violations(self):
        bp = decon_blueprint.from_triage(_triage_type_a())
        bad_slots = {**bp, "slots": [{"query": "mountain"}]}
        self.assertTrue(any("unknown field 'slots'" in p for p in decon_blueprint.validate(bad_slots)))

        bp_c = decon_blueprint.from_triage(_triage_type_c())
        bad_fb = {**bp_c, "fallbacks": {"whip-pan": "nonexistent-macro", "freeze-frame": None}}
        self.assertTrue(any("built macro id" in p for p in decon_blueprint.validate(bad_fb)))

        missing_fb = {**bp_c, "fallbacks": {}}
        self.assertTrue(any("must declare a fallback" in p for p in decon_blueprint.validate(missing_fb)))

        bad_share = {**bp, "pacing_segments": [{"phase": "hold", "share": 0.4, "target_shot_s": 2.0, "scale_pref": "wide"}]}
        self.assertTrue(any("sum to 1.0" in p for p in decon_blueprint.validate(bad_share)))

        bad_c = {**bp_c, "primitive_only": False}
        self.assertTrue(any("primitive_only to true" in p for p in decon_blueprint.validate(bad_c)))

    def test_build_shelf_blueprints_routes_a_b_c_d_and_refuses_git_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            t_dir = os.path.join(tmp, "triage")
            out_dir = os.path.join(tmp, "blueprints")
            os.makedirs(t_dir)
            for name, doc in (
                ("a.triage.json", _triage_type_a()),
                ("b.triage.json", _triage_type_b()),
                ("c.triage.json", _triage_type_c()),
                ("d.triage.json", _triage_type_d()),
            ):
                with open(os.path.join(t_dir, name), "w", encoding="utf-8") as f:
                    json.dump(doc, f)

            index = decon_blueprint.build_shelf_blueprints(t_dir, out_dir)
            self.assertEqual(index["counts"]["blueprints"], 2)
            self.assertEqual(index["counts"]["A"], 1)
            self.assertEqual(index["counts"]["B"], 1)
            self.assertEqual(index["counts"]["primitives_C"], 1)
            self.assertEqual(index["counts"]["skipped_D"], 1)
            self.assertEqual(index["counts"]["errors"], 0)

            files = sorted(os.listdir(out_dir))
            self.assertIn("blueprint-index.json", files)
            self.assertIn("alpine-kinetic-01.blueprint.json", files)
            self.assertIn("narrative-hook-03.blueprint.json", files)
            self.assertNotIn("vfx-whip-04.blueprint.json", files)
            self.assertNotIn("resolve-tut-05.blueprint.json", files)

            loaded = decon_match.load_blueprints(out_dir)
            self.assertEqual(len(loaded), 2)

            bad_out = str(Path(__file__).resolve().parent / "forbidden-blueprints")
            with self.assertRaises(paths.OutputRefused):
                decon_blueprint.build_shelf_blueprints(t_dir, bad_out)


class TestCompatibilityGateAndRanking(unittest.TestCase):
    def setUp(self):
        self.bp_kinetic = decon_blueprint.from_triage(_triage_type_a("kinetic-a", with_white_flash=True))
        self.bp_quiet = decon_blueprint.from_triage(_triage_type_a_quiet("quiet-a"))
        self.bp_narr = decon_blueprint.from_triage(_triage_type_b("narr-b"))
        self.bp_vfx = decon_blueprint.from_triage(_triage_type_c("vfx-c"))

    def test_ranks_kinetic_vs_quiet_shoots_for_both_story_and_shoot_profiles(self):
        # story.py find-report shape (kinetic journey shoot)
        story_kinetic = {
            "story": 1,
            "prefix": "shoots/run-2026/",
            "gated": 28,
            "mode": {"energy": "kinetic", "tone": "warm", "name": "kinetic-warm", "slot_s": 1.2},
            "shapes": {
                "journey": {"kind": "found", "strength": 0.82},
                "day-arc": {"kind": "found", "strength": 0.0},
                "parallel": {"kind": "built", "strength": 0.6},
            },
        }
        ranked_k = decon_match.rank_blueprints(
            story_kinetic, [self.bp_quiet, self.bp_kinetic, self.bp_narr], top_k=3
        )
        self.assertEqual(ranked_k[0]["blueprint_id"], "kinetic-a")
        self.assertTrue(ranked_k[0]["ready"])
        self.assertGreater(ranked_k[0]["score"], ranked_k[-1]["score"])
        # white-matte-flash is now natively installed (Wave 3), so zero fallbacks are needed
        self.assertEqual(ranked_k[0]["fallbacks_applied"], [])

        # story.py find-report shape (quiet day-arc shoot)
        story_quiet = {
            "story": 1,
            "prefix": "shoots/fjord-dawn/",
            "gated": 20,
            "mode": {"energy": "quiet", "tone": "plain", "name": "quiet-plain", "slot_s": 3.5},
            "shapes": {
                "day-arc": {"kind": "found", "strength": 0.85},
                "journey": {"kind": "found", "strength": 0.3},
                "return": {"kind": "built", "strength": 0.6},
            },
        }
        ranked_q = decon_match.rank_blueprints(
            story_quiet, [self.bp_kinetic, self.bp_quiet], top_k=2
        )
        self.assertEqual(ranked_q[0]["blueprint_id"], "quiet-a")
        self.assertTrue(ranked_q[0]["ready"])
        self.assertFalse(ranked_q[1]["ready"])
        self.assertTrue(any("energy mismatch" in g for g in ranked_q[1]["gaps"]))

        # shoot.py profile_shoot shape (no story shapes yet, high motion)
        shoot_prof_kinetic = {
            "prefix": "shoots/trail/",
            "clips": 18,
            "shots": 32,
            "fps_mix": {"24": 6, "60": 12},
            "moving_share": 0.78,
            "faces_share": 0.25,
            "dark_share": 0.05,
            "tags": {"motion": {"strength": 0.88, "evidence": ["78% moving"]}},
        }
        fit_prof = decon_match.score_fit(shoot_prof_kinetic, self.bp_kinetic)
        self.assertTrue(fit_prof["ready"])
        self.assertEqual(fit_prof["components"]["energy"]["score"], 25.0)
        self.assertEqual(fit_prof["components"]["supply"]["score"], 30.0)

    def test_flags_insufficient_supply_missing_macros_primitive_only_and_music(self):
        short_shoot = {
            "story": 1,
            "gated": 3,
            "mode": {"energy": "kinetic", "tone": "plain", "slot_s": 1.2},
            "shapes": {"journey": {"strength": 0.8}},
        }
        fit_short = decon_match.score_fit(short_shoot, self.bp_kinetic)
        self.assertFalse(fit_short["ready"])
        self.assertTrue(any("insufficient shot supply" in g for g in fit_short["gaps"]))

        # Missing fallback macro in available_macros blocks readiness
        good_shoot = {
            "story": 1,
            "gated": 20,
            "mode": {"energy": "kinetic", "tone": "plain", "slot_s": 1.2},
            "shapes": {"journey": {"strength": 0.8}},
        }
        fit_no_macros = decon_match.score_fit(good_shoot, self.bp_kinetic, available_macros=set())
        self.assertFalse(fit_no_macros["ready"])
        self.assertTrue(any("not in available_macros" in g or "missing primitive" in g for g in fit_no_macros["gaps"]))

        # Type C primitive_only blueprint is never marked ready for full timeline compile
        fit_vfx = decon_match.score_fit(good_shoot, self.bp_vfx)
        self.assertFalse(fit_vfx["ready"])
        self.assertTrue(any("primitive_only" in g for g in fit_vfx["gaps"]))
        self.assertTrue(any(f["kind"] == "hard_cut" and f["primitive"] == "freeze-frame" for f in fit_vfx["fallbacks_applied"]))

        # Music library matching vs empty candidate list
        lib_good = {"tracks": {"abc": {"path": "song.wav", "bpm": 128.0, "duration_s": 90.0}}}
        fit_music_ok = decon_match.score_fit(good_shoot, self.bp_kinetic, music_candidates=lib_good)
        fit_music_empty = decon_match.score_fit(good_shoot, self.bp_kinetic, music_candidates=[])
        self.assertEqual(fit_music_ok["components"]["music"]["score"], 10.0)
        self.assertEqual(fit_music_empty["components"]["music"]["score"], 2.0)
        self.assertTrue(any("music" in g for g in fit_music_empty["gaps"]))


class TestLooseBlueprintCompiler(unittest.TestCase):
    def test_compile_draft_manifest_clamps_handles_snaps_notes_and_aligns_sfx(self):
        bp = decon_blueprint.from_triage(_triage_type_a("trail-remix", with_white_flash=True))
        fps = 24
        with tempfile.TemporaryDirectory() as tmp:
            # Create dummy SFX and media paths (real files for sfx.entries verification)
            whoosh_path = os.path.join(tmp, "whoosh.wav")
            music_path = os.path.join(tmp, "new-song.wav")
            with open(whoosh_path, "wb") as f:
                f.write(b"RIFF0000WAVE")
            with open(music_path, "wb") as f:
                f.write(b"RIFF0000WAVE")

            # 6 ordered picks from a shoot; pick 1 is intentionally short (1.2s handle)
            # even though segment 0 wants a 2.4s hold, proving clamping to real handles.
            picks = [
                {"source_path": os.path.join(tmp, "c1.mov"), "in": 1.0, "out": 2.2},     # 1.2s max
                {"source_path": os.path.join(tmp, "c2.mov"), "in": 0.5, "out": 4.5},     # 4.0s max
                {"source_path": os.path.join(tmp, "c3.mov"), "in": 2.0, "out": 6.0},     # 4.0s max
                {"source_path": os.path.join(tmp, "c4.mov"), "in": 0.0, "out": 3.0},     # 3.0s max
                {"source_path": os.path.join(tmp, "c5.mov"), "in": 1.0, "out": 5.0},     # 4.0s max
                {"source_path": os.path.join(tmp, "c1.mov"), "in": 1.2, "out": 2.1},     # overlaps c1 -> reuse=True
            ]
            # New song's played note timestamps (deliberately offset from raw targets)
            note_times = [1.0, 2.5, 3.0, 3.5, 4.75, 5.5]
            sfx_files = {"whoosh": {"path": whoosh_path, "peak_s": 0.32}}

            m = decon_match.compile_draft_manifest(
                picks,
                bp,
                note_times=note_times,
                music_path=music_path,
                sfx_files=sfx_files,
                fps=fps,
            )

            # Valid v2 cut manifest
            self.assertEqual(m["version"], 2)
            self.assertEqual(m["fps"], 24.0)
            self.assertEqual(m["aspect"], "9:16")
            self.assertEqual(m["blueprint_id"], "trail-remix")
            self.assertEqual(m["music"], {"path": music_path, "in": 0.0})
            cutlist.validate_manifest(m, allow_no_speech=True)

            spans = m["clips"][0]["spans"]
            self.assertEqual(len(spans), 6)
            # Pick 6 overlaps pick 1 in c1.mov, so reuse must be marked True
            self.assertTrue(spans[5].get("reuse"))

            # Verify strict handle clamping for every pick
            for pick, span in zip(picks, spans):
                self.assertGreaterEqual(span["in"], pick["in"] - 1e-6)
                self.assertLessEqual(span["out"], pick["out"] + 1e-6)
                self.assertLess(span["in"], span["out"])

            # Verify cut boundaries warped onto the new song's played notes
            cum = 0
            cut_frames = [0]
            for span in spans:
                cum += cutlist.frame(span["out"], fps) - cutlist.frame(span["in"], fps)
                cut_frames.append(cum)
            # First cut: pick 1 max is 1.2s, nearest note within snap window is 1.0s (frame 24)
            self.assertEqual(cut_frames[1], cutlist.frame(1.0, fps))
            # Check multiple internal cuts land right on provided note_times
            note_frame_set = {cutlist.frame(t, fps) for t in note_times}
            snapped_count = sum(1 for cf in cut_frames[1:-1] if cf in note_frame_set)
            self.assertGreaterEqual(snapped_count, 3, (cut_frames, note_frame_set))

            # Verify SFX alignment: frame == cut_frame - round(0.32 * 24)
            self.assertIn("sfx", m)
            self.assertTrue(len(m["sfx"]) >= 1)
            checked = sfx.entries(m, total=cut_frames[-1])
            self.assertEqual(checked, m["sfx"])
            peak_frames = round(0.32 * fps)
            internal_cuts = set(cut_frames[1:-1])
            for item in m["sfx"]:
                self.assertEqual(item["path"], whoosh_path)
                self.assertIn(item["frame"] + peak_frames, internal_cuts)

            # Verify native white-matte-flash macro applied directly (Wave 3)
            fx_names = [e["effect"] for e in m["effects"]]
            self.assertIn("white-matte-flash", fx_names)
            self.assertIn("text-word", fx_names)
            # Reference TikTok title text ("BEGIN") must NEVER be copied into params.text
            tw = next(e for e in m["effects"] if e["effect"] == "text-word")
            self.assertTrue(tw.get("placeholder"))
            self.assertNotIn("params", tw)
            # music_lufs must be emitted so assemble_timeline bakes linear gain
            self.assertEqual(m.get("music_lufs"), -14.0)

            # Explicit user hook_title populates params.text cleanly without placeholder
            m_titled = decon_match.compile_draft_manifest(
                picks, bp, note_times=note_times, music_path=music_path,
                sfx_files=sfx_files, fps=fps, hook_title="Morning on the ridge",
            )
            tw2 = next(e for e in m_titled["effects"] if e["effect"] == "text-word")
            self.assertFalse(tw2.get("placeholder", False))
            self.assertEqual(tw2["params"]["text"], "Morning on the ridge")

            # Verify compatibility with assemble_timeline offline planner and interchange FCPXML
            plan = cmd_assemble.plan(m)
            self.assertEqual(len(plan["spans"]), 6)
            self.assertEqual(plan["frames"], cut_frames[-1])
            self.assertEqual(plan["music"]["path"], music_path)

            m_ic = {**m, "music": {"path": os.path.join(tmp, "unprobed-song.wav"), "in": 0.0}}
            xml_text, ic_rep = interchange.build(m_ic, "fcpxml")
            self.assertIn("<fcpxml", xml_text)
            self.assertEqual(ic_rep["spans"], 6)
            self.assertEqual(ic_rep["frames"], cut_frames[-1])

    def test_compile_accepts_notes_json_dict(self):
        bp = decon_blueprint.from_triage(_triage_type_a_quiet("quiet-notes"))
        notes_doc = {
            "period": 0.6,
            "bpm": 100.0,
            "onsets": [1.5, 3.0, 3.5, 6.2, 9.4],
            "strength": [0.8, 2.4, 0.9, 2.8, 2.1],
        }
        picks = [
            {"source_path": "/tmp/a.mov", "in": 0.0, "out": 5.0},
            {"source_path": "/tmp/b.mov", "in": 0.0, "out": 5.0},
            {"source_path": "/tmp/c.mov", "in": 0.0, "out": 5.0},
        ]
        m = decon_match.compile_draft_manifest(picks, bp, note_times=notes_doc, fps=24)
        spans = m["clips"][0]["spans"]
        # First shot target is 4.2s; wait: strong onset at 3.5 is weak (0.9), strong onset 3.0 is outside 0.45s window.
        # Verify valid manifest and no crash with notes.json dict input.
        self.assertEqual(len(spans), 3)
        cutlist.validate_manifest(m, allow_no_speech=True)

    def test_select_picks_filters_defects_and_adapts_9x16_pacing(self):
        bp_16 = decon_blueprint.from_triage(_triage_type_a("wide-trail"))
        bp_16["aspect"] = "16:9"
        bp_16["pacing_segments"] = [
            {"phase": "hold", "share": 0.4, "target_shot_s": 3.8, "scale_pref": "wide"},
            {"phase": "burst", "share": 0.3, "target_shot_s": 0.6, "scale_pref": "close"},
            {"phase": "hold", "share": 0.3, "target_shot_s": 2.8, "scale_pref": "wide"},
        ]
        cands = [
            {"source_path": "/tmp/derived.mov", "in": 0.0, "out": 8.0, "profile": "derived", "motion": 0.1, "setting": "park"},
            {"source_path": "/tmp/tilted.mov", "in": 0.0, "out": 8.0, "tilt_deg": 12.5, "motion": 0.2, "setting": "park"},
            {"source_path": "/tmp/kitchen.mov", "in": 0.0, "out": 8.0, "motion": 0.01, "setting": "kitchen", "subject": "pan", "action": "static", "luma": 0.3},
            {"source_path": "/tmp/walker.mov", "in": 0.0, "out": 8.0, "motion": 0.09, "faces": 1, "setting": "park", "subject": "person walking", "action": "walking", "shot_size": "medium", "luma": 0.45},
            {"source_path": "/tmp/river.mov", "in": 0.0, "out": 8.0, "motion": 0.07, "faces": 0, "setting": "stream", "subject": "stream", "action": "flowing", "shot_size": "close-up", "luma": 0.45},
            {"source_path": "/tmp/trees.mov", "in": 0.0, "out": 8.0, "motion": 0.05, "faces": 0, "setting": "forest", "subject": "trees", "action": "swaying", "shot_size": "wide", "luma": 0.45},
            {"source_path": "/tmp/bridge.mov", "in": 0.0, "out": 8.0, "motion": 0.06, "faces": 0, "setting": "urban street", "subject": "bridge", "action": "walking", "shot_size": "wide", "luma": 0.50},
            {"source_path": "/tmp/ridge.mov", "in": 0.0, "out": 8.0, "motion": 0.08, "faces": 0, "setting": "trail", "subject": "ridge", "action": "hiking", "shot_size": "wide", "luma": 0.48},
            {"source_path": "/tmp/sunset.mov", "in": 0.0, "out": 8.0, "motion": 0.04, "faces": 0, "setting": "park", "subject": "sunset", "action": "glowing", "shot_size": "wide", "luma": 0.50},
        ]
        picks = decon_match.select_picks(cands, bp_16, count=6, aspect="9:16")
        paths_picked = [p["source_path"] for p in picks]
        # Must reject derived, tilted, and indoor kitchen outlier; slot 0 must be active human walker
        self.assertNotIn("/tmp/derived.mov", paths_picked)
        self.assertNotIn("/tmp/tilted.mov", paths_picked)
        self.assertNotIn("/tmp/kitchen.mov", paths_picked)
        self.assertEqual(paths_picked[0], "/tmp/walker.mov")

        # Compile 16:9 vs 9:16 manifests -> 9:16 must tighten opening hold <= 2.0s and differ from 16:9
        m16 = decon_match.compile_draft_manifest(picks, bp_16, aspect="16:9", fps=25)
        m9 = decon_match.compile_draft_manifest(picks, bp_16, aspect="9:16", fps=25)
        d16 = [round(sp["out"] - sp["in"], 3) for sp in m16["clips"][0]["spans"]]
        d9 = [round(sp["out"] - sp["in"], 3) for sp in m9["clips"][0]["spans"]]
        self.assertLessEqual(d9[0], 2.05)
        self.assertGreater(d16[0], d9[0])
        # Verify non-metronome segment ramp (first two hold shots should not be identical)
        self.assertNotEqual(d16[0], d16[1])

    def test_select_picks_filters_blur_alternates_faces_and_fits_9x16_title(self):
        bp = decon_blueprint.from_triage(_triage_type_a("trail-portrait"))
        bp["aspect"] = "9:16"
        cands = [
            # Blurry / out-of-focus defects that must be rejected or pushed to the back
            {"source_path": "/tmp/blur_flag.mov", "in": 0.0, "out": 6.0, "blur": True, "motion": 0.1, "faces": 1, "setting": "park", "luma": 0.5},
            {"source_path": "/tmp/soft_sharp.mov", "in": 0.0, "out": 6.0, "sharpness": 0.12, "motion": 0.1, "faces": 1, "setting": "park", "luma": 0.5},
            {"source_path": "/tmp/bokeh_cap.mov", "in": 0.0, "out": 6.0, "subject": "out of focus bokeh lights", "motion": 0.09, "faces": 0, "setting": "park", "luma": 0.5},
            # Four crisp face shots
            {"source_path": "/tmp/face1.mov", "in": 0.0, "out": 6.0, "sharpness": 0.85, "motion": 0.10, "faces": 1, "face_max": 0.15, "subject": "hiker", "setting": "park", "shot_size": "close-up", "action": "walking", "luma": 0.48},
            {"source_path": "/tmp/face2.mov", "in": 0.0, "out": 6.0, "sharpness": 0.80, "motion": 0.08, "faces": 1, "face_max": 0.14, "subject": "runner", "setting": "park", "shot_size": "close-up", "action": "jogging", "luma": 0.48},
            {"source_path": "/tmp/face3.mov", "in": 0.0, "out": 6.0, "sharpness": 0.78, "motion": 0.08, "faces": 1, "face_max": 0.14, "subject": "cyclist", "setting": "park", "shot_size": "close-up", "action": "riding", "luma": 0.48},
            {"source_path": "/tmp/face4.mov", "in": 0.0, "out": 6.0, "sharpness": 0.76, "motion": 0.07, "faces": 1, "face_max": 0.14, "subject": "walker", "setting": "park", "shot_size": "close-up", "action": "walking", "luma": 0.48},
            # Four crisp environment shots
            {"source_path": "/tmp/env1.mov", "in": 0.0, "out": 6.0, "sharpness": 0.82, "motion": 0.06, "faces": 0, "subject": "bridge", "setting": "park", "shot_size": "wide", "action": "panning", "luma": 0.48},
            {"source_path": "/tmp/env2.mov", "in": 0.0, "out": 6.0, "sharpness": 0.80, "motion": 0.06, "faces": 0, "subject": "river", "setting": "park", "shot_size": "wide", "action": "flowing", "luma": 0.48},
            {"source_path": "/tmp/env3.mov", "in": 0.0, "out": 6.0, "sharpness": 0.79, "motion": 0.05, "faces": 0, "subject": "trees", "setting": "park", "shot_size": "medium", "action": "swaying", "luma": 0.48},
            {"source_path": "/tmp/env4.mov", "in": 0.0, "out": 6.0, "sharpness": 0.77, "motion": 0.05, "faces": 0, "subject": "facade", "setting": "park", "shot_size": "wide", "action": "tracking", "luma": 0.48},
        ]
        picks = decon_match.select_picks(cands, bp, count=6, aspect="9:16", min_sharpness=0.4, max_consecutive_faces=2)
        picked_paths = [p["source_path"] for p in picks]
        self.assertNotIn("/tmp/blur_flag.mov", picked_paths)
        self.assertNotIn("/tmp/soft_sharp.mov", picked_paths)
        self.assertNotIn("/tmp/bokeh_cap.mov", picked_paths)
        # Never stack more than 2 consecutive face shots
        run = 0
        max_run = 0
        for p in picks:
            run = run + 1 if int(p.get("faces") or 0) > 0 else 0
            max_run = max(max_run, run)
        self.assertLessEqual(max_run, 2, [p["source_path"] for p in picks])

        # Portrait text-word title must auto-fit size to 9:16 width; 16:9 keeps macro default
        m9 = decon_match.compile_draft_manifest(picks, bp, aspect="9:16", fps=25, hook_title="LATE NOVEMBER")
        m16 = decon_match.compile_draft_manifest(picks, bp, aspect="16:9", fps=25, hook_title="LATE NOVEMBER")
        tw9 = next(e for e in m9["effects"] if e["effect"] == "text-word")
        tw16 = next(e for e in m16["effects"] if e["effect"] == "text-word")
        self.assertEqual(tw9["params"]["text"], "LATE NOVEMBER")
        self.assertLessEqual(tw9["params"]["size"], 0.09)
        self.assertAlmostEqual(tw9["params"]["size"], round(0.336 / len("LATE NOVEMBER"), 4), places=4)
        self.assertNotIn("size", tw16["params"])


class TestDeconBlueprintAndMatchCli(unittest.TestCase):
    def test_cli_blueprint_single_batch_match_and_git_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            t_dir = os.path.join(tmp, "triage")
            bp_dir = os.path.join(tmp, "bps")
            os.makedirs(t_dir)
            a_path = os.path.join(t_dir, "a.triage.json")
            q_path = os.path.join(t_dir, "q.triage.json")
            d_path = os.path.join(t_dir, "d.triage.json")
            for p, doc in ((a_path, _triage_type_a()), (q_path, _triage_type_a_quiet()), (d_path, _triage_type_d())):
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(doc, f)

            # 1. Single-file blueprint CLI
            single_out = os.path.join(tmp, "one.blueprint.json")
            buf = StringIO()
            with redirect_stdout(buf), redirect_stderr(StringIO()):
                rc = cmd_decon.run(argparse.Namespace(
                    action="blueprint", triage_json=a_path, out=single_out,
                    bp_id=None, force=False, triage_dir=None, out_dir=None,
                ))
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertEqual(decon_blueprint.validate(decon_blueprint.load(single_out)), [])

            # 2. Batch blueprint CLI
            buf = StringIO()
            with redirect_stdout(buf), redirect_stderr(StringIO()):
                rc = cmd_decon.run(argparse.Namespace(
                    action="blueprint", triage_json=None, out=None,
                    bp_id=None, force=False, triage_dir=t_dir, out_dir=bp_dir,
                ))
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertTrue(os.path.isfile(os.path.join(bp_dir, "blueprint-index.json")))

            # 3. Match CLI
            shoot_path = os.path.join(tmp, "shoot.json")
            with open(shoot_path, "w", encoding="utf-8") as f:
                json.dump({
                    "story": 1,
                    "gated": 22,
                    "mode": {"energy": "kinetic", "tone": "warm", "slot_s": 1.2},
                    "shapes": {"journey": {"strength": 0.8}},
                }, f)
            match_out = os.path.join(tmp, "match.json")
            buf = StringIO()
            with redirect_stdout(buf), redirect_stderr(StringIO()):
                rc = cmd_decon.run(argparse.Namespace(
                    action="match", shoot=shoot_path, blueprints=bp_dir,
                    top=2, music=None, out=match_out,
                ))
            self.assertEqual(rc, 0, buf.getvalue())
            with open(match_out, encoding="utf-8") as f:
                report = json.load(f)
            self.assertEqual(report["blueprints_scored"], 2)
            self.assertEqual(report["matches"][0]["blueprint_id"], "alpine-kinetic-01")
            self.assertTrue(report["matches"][0]["ready"])

            # 3b. Archetype filter keeps Type A and excludes unmatched Type B
            match_a = os.path.join(tmp, "match-a.json")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                rc_a = cmd_decon.run(argparse.Namespace(
                    action="match", shoot=shoot_path, blueprints=bp_dir, top=5, archetype="A", music=None, out=match_a,
                ))
            self.assertEqual(rc_a, 0)
            with open(match_a, encoding="utf-8") as f:
                rep_a = json.load(f)
            self.assertEqual(rep_a["archetypes"], ["A"])
            self.assertEqual(rep_a["blueprints_scored"], 2)
            self.assertEqual([m["archetype"] for m in rep_a["matches"]], ["A", "A"])

            match_b = os.path.join(tmp, "match-b.json")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                rc_b = cmd_decon.run(argparse.Namespace(
                    action="match", shoot=shoot_path, blueprints=bp_dir, top=5, archetype="B", music=None, out=match_b,
                ))
            self.assertEqual(rc_b, 0)
            with open(match_b, encoding="utf-8") as f:
                rep_b = json.load(f)
            self.assertEqual(rep_b["archetypes"], ["B"])
            self.assertEqual(rep_b["blueprints_scored"], 0)
            self.assertEqual(rep_b["matches"], [])

            # 4. Git-tree output refusal for blueprint and match
            bad_out = str(Path(__file__).resolve().parent / "forbidden.json")
            for ns in (
                argparse.Namespace(action="blueprint", triage_json=a_path, out=bad_out,
                                   bp_id=None, force=False, triage_dir=None, out_dir=None),
                argparse.Namespace(action="blueprint", triage_json=None, out=None,
                                   bp_id=None, force=False, triage_dir=t_dir,
                                   out_dir=str(Path(__file__).resolve().parent / "forbidden-dir")),
                argparse.Namespace(action="match", shoot=shoot_path, blueprints=bp_dir,
                                   top=2, music=None, out=bad_out),
            ):
                err = StringIO()
                with redirect_stdout(StringIO()), redirect_stderr(err):
                    rc = cmd_decon.run(ns)
                self.assertEqual(rc, 1)
                self.assertIn("ERROR:", err.getvalue())

    def test_system_python_help_works_without_numpy(self):
        for subcmd in ("blueprint", "match"):
            proc = subprocess.run(
                [sys.executable, str(PROD / "resolve_workflow.py"), "decon", subcmd, "--help"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(subcmd, proc.stdout)


if __name__ == "__main__":
    unittest.main()
