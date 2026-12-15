"""
Tests for Wave 1 reference triage upgrades:
- decon_titles: portrait social HUD masking, viewport position split, subtle centred title preservation,
  and estimate_viewport on synthetic screen-recording vs full-frame video
- decon_sound: rising-envelope swell detection (whoosh + riser) and cut alignment, rejecting step tones
- decon_triage: A/B/C/D classification, end-to-end triage on synthetic clips, and cmd_decon triage CLI

Run: ~/.venvs/rp-tools/bin/python -m unittest production.tests.test_decon_triage -v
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import decon_titles as dt, delivercheck as dc, methods, sfx  # noqa: E402

try:
    import numpy as np
    from rpresolve import cmd_decon, decon, decon_sound, decon_triage, shots  # noqa: E402
except ImportError:
    np = None

FPS, SR = 25, 16000


def _box(cx, cy, w=0.3, h=0.025):
    return {"x": cx - w / 2, "y": cy - h / 2, "w": w, "h": h}


class TestTitlesHudAndViewport(unittest.TestCase):
    def test_position_split_keeps_subtle_centred_title_and_drops_edge_tiny(self):
        subtle_mid = _box(0.5, 0.55, w=0.28, h=0.009)     # subtle centred real title inside safe zone
        edge_tiny = _box(0.5, 0.80, w=0.07, h=0.008)      # timecode in bottom chrome
        top_tiny = _box(0.5, 0.06, w=0.10, h=0.009)       # top status bar
        got = dt.roles([subtle_mid, edge_tiny, top_tiny])
        self.assertEqual(got, ["title", "ui", "ui"])

    def test_portrait_platform_hud_mask(self):
        real_title = _box(0.5, 0.42, w=0.45, h=0.04)
        real_cap = [_box(0.5, 0.65, w=0.4, h=0.025) for _ in range(3)]
        hud_top = _box(0.5, 0.04, w=0.25, h=0.02)          # "Following | For You"
        hud_right = _box(0.92, 0.58, w=0.08, h=0.02)       # like counter
        hud_bot_left = {"x": 0.04, "y": 0.84, "w": 0.55, "h": 0.02}  # @handle / caption
        hud_bot_nav = _box(0.5, 0.95, w=0.80, h=0.025)     # bottom navigation bar
        boxes = [real_title] + real_cap + [hud_top, hud_right, hud_bot_left, hud_bot_nav]
        got = dt.roles(boxes, platform_hud=True)
        self.assertEqual(got, ["title", "caption", "caption", "caption", "ui", "ui", "ui", "ui"])

    def test_viewport_filters_outside_and_re_centres_inside(self):
        vp = dt.parse_viewport("0.1,0.1,0.5,0.5")
        inside_centred = _box(0.35, 0.35, w=0.22, h=0.025)   # centred in vp (mid_x = 0.35), off-centre in full frame
        outside_inspector = _box(0.80, 0.35, w=0.15, h=0.05) # tall inspector header outside preview box
        outside_timeline = _box(0.50, 0.82, w=0.40, h=0.03)  # centred timeline label outside preview box
        got = dt.roles([inside_centred, outside_inspector, outside_timeline], viewport=vp)
        self.assertEqual(got, ["title", "ui", "ui"])

    def test_parse_viewport_pixels_and_validation(self):
        self.assertEqual(dt.parse_viewport("100,200,500,400", (1000, 1000)),
                         {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.4})
        with self.assertRaises(ValueError):
            dt.parse_viewport("100,200,500,400")
        with self.assertRaises(ValueError):
            dt.parse_viewport("0.8,0.1,0.5,0.2")


@unittest.skipIf(np is None, "numpy not installed")
@unittest.skipUnless(os.access(dc.FFMPEG, os.X_OK), "ffmpeg missing")
class TestSwellsAndViewportVideo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sfx_dir = os.path.join(cls.tmp.name, "sfx")
        cls.made = sfx.make(cls.sfx_dir)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _decode_16k(self, path):
        raw = subprocess.check_output(
            [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-i", path,
             "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
            stdin=subprocess.DEVNULL,
        )
        return np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0

    def test_swells_catch_whoosh_and_riser_and_reject_step_tone(self):
        # 8 s track: quiet noise floor, whoosh peaking at 2.0s, riser peaking at 4.0s, abrupt steady tone 6.0-6.7s
        n = int(SR * 8.0)
        y = np.random.RandomState(42).randn(n) * 2e-4
        whoosh = self._decode_16k(self.made["whoosh"]["path"])
        riser = self._decode_16k(self.made["riser"]["path"])
        w_start = int(round((2.0 - self.made["whoosh"]["peak_s"]) * SR))
        r_start = int(round((4.0 - self.made["riser"]["peak_s"]) * SR))
        y[w_start:w_start + len(whoosh)] += whoosh * 0.8
        y[r_start:r_start + len(riser)] += riser * 0.8
        # Abrupt step tone at 6.0 s (must NOT be classified as a swell)
        i0, i1 = int(6.0 * SR), int(6.7 * SR)
        y[i0:i1] += 0.25 * np.sin(2 * np.pi * 440 * np.arange(i1 - i0) / SR)

        sw = decon_sound.swells(y, SR)
        self.assertTrue(any(abs(s["peak_s"] - 2.0) <= 0.12 for s in sw), sw)
        self.assertTrue(any(abs(s["peak_s"] - 4.0) <= 0.12 for s in sw), sw)
        self.assertFalse(any(5.7 <= s["peak_s"] <= 6.8 for s in sw), sw)

        hits = decon_sound.swells_at_cuts(sw, [2.0, 4.0, 6.0], FPS)
        self.assertEqual([h["cut"] for h in hits], [1, 2], hits)
        r_hit = next(h for h in hits if h["cut"] == 2)
        self.assertEqual(r_hit["kind"], "riser")

        # Validate recipe round-trip with swells attached
        wav = os.path.join(self.tmp.name, "swells.wav")
        pcm = (np.clip(y, -1, 1) * 32767).astype("<i2").tobytes()
        subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "s16le",
                        "-ar", str(SR), "-ac", "1", "-i", "-", wav], input=pcm, check=True)
        vid = os.path.join(self.tmp.name, "swells.mkv")
        colours = ["0xe8e8e8", "0x202080", "0xe0c020", "0x208020"]
        parts = ";".join(f"color=c={c}:s=192x108:r={FPS}:d=2,format=yuv420p[v{i}]" for i, c in enumerate(colours))
        graph = parts + ";" + "".join(f"[v{i}]" for i in range(4)) + "concat=n=4:v=1:a=0[v]"
        subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", wav,
                        "-filter_complex", graph, "-map", "[v]", "-map", "0:a", "-c:v", "ffv1",
                        "-c:a", "pcm_s16le", vid], check=True, stdin=subprocess.DEVNULL)
        rep = shots.build(vid, dissolves=False, adaptive=True)
        sm = decon_sound.build(vid, rep, kinds=False)
        self.assertEqual(len(sm["swell_hits"]), 2, sm)
        rec = decon.recipe(rep, vid, "swell-test", sound=sm)
        self.assertEqual(methods.validate(rec), [])
        self.assertEqual([s["slot"] for s in rec["sound"]["swells"]], [2, 3])
        self.assertIn("swell(s)", decon_sound.summary(sm))

    def test_estimate_viewport_detects_screen_recording_preview_and_ignores_full_frame(self):
        # Screen recording: static dark outer frame (320x240), bright moving inner box at x=80..240, y=40..160
        scr = os.path.join(self.tmp.name, "screen.mkv")
        graph = (
            "color=c=0x181818:s=320x240:r=10:d=4[bg];"
            "testsrc2=s=160x120:r=10:d=4[inner];"
            "[bg][inner]overlay=80:40,format=yuv420p[v]"
        )
        subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                        "-filter_complex", graph, "-map", "[v]", "-c:v", "ffv1", scr],
                       check=True, stdin=subprocess.DEVNULL)
        vp = dt.estimate_viewport(scr, 4.0, (320, 240))
        self.assertIsNotNone(vp)
        self.assertAlmostEqual(vp["x"], 80 / 320, delta=0.06)
        self.assertAlmostEqual(vp["y"], 40 / 240, delta=0.06)
        self.assertAlmostEqual(vp["w"], 160 / 320, delta=0.08)
        self.assertAlmostEqual(vp["h"], 120 / 240, delta=0.08)
        self.assertGreaterEqual(vp["static_outer"], 0.85)

        # Full-frame moving video must NOT trigger a viewport crop
        full = os.path.join(self.tmp.name, "full.mkv")
        subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc2=s=320x240:r=10:d=4", "-c:v", "ffv1", full],
                       check=True, stdin=subprocess.DEVNULL)
        self.assertIsNone(dt.estimate_viewport(full, 4.0, (320, 240)))


@unittest.skipIf(np is None, "numpy not installed")
class TestTriageClassifierAndCli(unittest.TestCase):
    def test_classify_four_archetypes(self):
        # Type A: multi-shot camera montage
        a = decon_triage.classify({
            "meta": {"uploader": "scoobafiles", "title": "Autumn alpine hiking cinematic montage"},
            "pacing": {"shot_count": 18, "duration_s": 16.0, "cuts_per_min": 63.8, "median_shot_s": 0.8, "burst_runs": 1},
            "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.1},
            "viewport": None,
            "effects": {"flashes": 0, "ramps": 0, "freezes": 0},
            "titles": {"ui_count": 0, "ui_ratio": 0.0, "caption_count": 0, "title_count": 1, "kinetic_count": 0, "hook_titles": []},
            "sound": {"hit_share": 0.55, "swell_share": 0.1, "swell_hits_count": 1, "span_shares": {"music": 0.9, "speech": 0.0}},
        })
        self.assertEqual(a["archetype"], "A")
        self.assertTrue(a["compatible_with_decon_recipe"])

        # Type B: spoken / caption narrative reel
        b = decon_triage.classify({
            "meta": {"uploader": "nicksaraevfans", "title": "Stop doing this AI automation mistake"},
            "pacing": {"shot_count": 6, "duration_s": 28.0, "cuts_per_min": 10.7, "median_shot_s": 4.2, "burst_runs": 0},
            "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.25},
            "viewport": None,
            "effects": {"flashes": 0, "ramps": 0, "freezes": 0},
            "titles": {"ui_count": 0, "ui_ratio": 0.0, "caption_count": 9, "title_count": 1, "kinetic_count": 1, "hook_titles": ["STOP DOING THIS"]},
            "sound": {"hit_share": 0.1, "swell_share": 0.0, "swell_hits_count": 0, "spans_from": "ref.kinds.json",
                      "span_shares": {"speech": 0.85, "music": 0.1}},
        })
        self.assertEqual(b["archetype"], "B")
        self.assertTrue(b["compatible_with_decon_recipe"])

        # Type C: VFX / transition / ramp showcase
        c = decon_triage.classify({
            "meta": {"uploader": "themotionpulse", "title": "Crazy CapCut whip pan transition + speed ramp trick"},
            "pacing": {"shot_count": 10, "duration_s": 11.0, "cuts_per_min": 49.1, "median_shot_s": 0.5, "burst_runs": 2},
            "screen": {"looks_like_screen": False, "holds_per_min": 0.0, "still": 0.1},
            "viewport": None,
            "effects": {"flashes": 3, "ramps": 2, "freezes": 0},
            "titles": {"ui_count": 0, "ui_ratio": 0.0, "caption_count": 0, "title_count": 4, "kinetic_count": 4, "hook_titles": []},
            "sound": {"hit_share": 0.4, "swell_share": 0.4, "swell_hits_count": 3, "span_shares": {"music": 0.8, "speech": 0.0}},
        })
        self.assertEqual(c["archetype"], "C")
        self.assertFalse(c["compatible_with_decon_recipe"])

        # Type D: Resolve screen recording / grading tutorial
        d = decon_triage.classify({
            "meta": {"uploader": "resolvedtools", "title": "DaVinci Resolve 21 color grading node tree tutorial"},
            "pacing": {"shot_count": 3, "duration_s": 32.0, "cuts_per_min": 3.8, "median_shot_s": 10.0, "burst_runs": 0},
            "screen": {"looks_like_screen": True, "holds_per_min": 24.0, "still": 0.94},
            "viewport": {"x": 0.15, "y": 0.12, "w": 0.55, "h": 0.45, "area": 0.25, "static_outer": 0.92},
            "effects": {"flashes": 0, "ramps": 0, "freezes": 12},
            "titles": {"ui_count": 42, "ui_ratio": 0.88, "caption_count": 0, "title_count": 5, "kinetic_count": 0, "hook_titles": []},
            "sound": {"hit_share": 0.0, "swell_share": 0.0, "swell_hits_count": 0, "span_shares": {"speech": 0.7, "music": 0.0}},
        })
        self.assertEqual(d["archetype"], "D")
        self.assertFalse(d["compatible_with_decon_recipe"])

        # Narrated DaVinci timeline reveal with heavy UI text must stay Type D (not narrative B)
        tr = decon_triage.classify({
            "meta": {"uploader": "leokellr", "title": "Editing timeline of my 200K film #davinciresolve"},
            "pacing": {"shot_count": 30, "duration_s": 60.0, "cuts_per_min": 29.0, "median_shot_s": 1.6, "burst_runs": 0},
            "screen": {"looks_like_screen": True, "holds_per_min": 30.0, "still": 0.90},
            "viewport": None,
            "effects": {"flashes": 0, "ramps": 2, "freezes": 10},
            "titles": {"ui_count": 400, "ui_ratio": 0.94, "caption_count": 12, "title_count": 8, "kinetic_count": 0, "hook_titles": ["TIMELINE"]},
            "sound": {"hit_share": 0.1, "swell_share": 0.1, "swell_hits_count": 2, "spans_from": "vertcut kinds",
                      "span_shares": {"speech": 0.8, "music": 0.1}},
        })
        self.assertEqual(tr["archetype"], "D")
        self.assertFalse(tr["compatible_with_decon_recipe"])

        # Heavy-UI AI/GitHub software showcase without looks_like_screen still routes to Type D
        ai_tut = decon_triage.classify({
            "meta": {"uploader": "nicksaraevfans", "title": "These 16 GitHub repos make your AI videos look gorgeous #claude"},
            "pacing": {"shot_count": 25, "duration_s": 48.0, "cuts_per_min": 29.8, "median_shot_s": 1.9, "burst_runs": 0},
            "screen": {"looks_like_screen": False, "holds_per_min": 9.9, "still": 0.77},
            "viewport": None,
            "effects": {"flashes": 0, "ramps": 4, "freezes": 6},
            "titles": {"ui_count": 121, "ui_ratio": 0.62, "caption_count": 24, "title_count": 50, "kinetic_count": 4, "hook_titles": ["GitHub repos"]},
            "sound": {"hit_share": 0.1, "swell_share": 0.1, "swell_hits_count": 2, "span_shares": {"speech": 0.99, "music": 0.0}},
        })
        self.assertEqual(ai_tut["archetype"], "D")
        self.assertFalse(ai_tut["compatible_with_decon_recipe"])

    @unittest.skipUnless(os.access(dc.FFMPEG, os.X_OK), "ffmpeg missing")
    def test_cli_triage_runs_end_to_end_and_refuses_git_tree_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            scr = os.path.join(tmp, "tut.mkv")
            graph = (
                "color=c=0x181818:s=320x240:r=10:d=4[bg];"
                "testsrc2=s=140x100:r=10:d=4[inner];"
                "[bg][inner]overlay=90:50,format=yuv420p[v]"
            )
            subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                            "-filter_complex", graph, "-map", "[v]", "-c:v", "ffv1", scr],
                           check=True, stdin=subprocess.DEVNULL)
            out = os.path.join(tmp, "tut.triage.json")
            buf = StringIO()
            with redirect_stdout(buf), redirect_stderr(StringIO()):
                rc = cmd_decon.run(argparse.Namespace(
                    action="triage", reference=scr, out=out, urls=None, fetch_dir=None, out_dir=None,
                    yt_dlp=None, no_titles=True, no_sound=True, kinds=None, viewport=None,
                    vlm="none", vlm_model="gemini-4-hydrogen", backend="scdet", no_dissolves=True))
            self.assertEqual(rc, 0, buf.getvalue())
            with open(out, encoding="utf-8") as f:
                doc = json.load(f)
            self.assertEqual(doc["verdict"]["archetype"], "D")
            self.assertEqual(doc["viewport_source"], "estimated")

            # Output inside the git repo must be refused
            bad_out = str(Path(__file__).resolve().parent / "forbidden.triage.json")
            err = StringIO()
            with redirect_stdout(StringIO()), redirect_stderr(err):
                rc2 = cmd_decon.run(argparse.Namespace(
                    action="triage", reference=scr, out=bad_out, urls=None, fetch_dir=None, out_dir=None,
                    yt_dlp=None, no_titles=True, no_sound=True, kinds=None, viewport=None,
                    vlm="none", vlm_model="gemini-4-hydrogen", backend="scdet", no_dissolves=True))
            self.assertEqual(rc2, 1)
            self.assertFalse(os.path.exists(bad_out))


if __name__ == "__main__":
    unittest.main()
