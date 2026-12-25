"""
Offline tests for rpresolve.color and rpresolve.measure. Synthetic arrays
and an ffmpeg-generated test clip only; no Resolve, no real footage.
Skipped where numpy (or, for the clip, ffmpeg) is missing.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import argparse
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import numpy as np
    from rpresolve import color, measure, vision
except ImportError:  # numpy missing on this interpreter
    np = None

needs_numpy = unittest.skipIf(np is None, "numpy not installed")


@needs_numpy
class TestColor(unittest.TestCase):
    # Pairs and expected CIEDE2000 from Sharma, Wu and Dalal (2005), table 1.
    SHARMA = [
        ((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485), 2.0425),
        ((50.0, 0.0, 0.0), (50.0, -1.0, 2.0), 2.3669),
        ((50.0, 2.5, 0.0), (73.0, 25.0, -18.0), 27.1492),
        ((60.2574, -34.0099, 36.2677), (60.4626, -34.1751, 39.4387), 1.2644),
    ]

    def test_delta_e_2000_matches_the_published_table(self):
        for a, b, want in self.SHARMA:
            self.assertAlmostEqual(float(color.delta_e_2000(np.array(a), np.array(b))), want, places=4)

    def test_lab_of_white_and_neutrals(self):
        white = color.rec709_to_lab(np.array([1.0, 1.0, 1.0]))
        self.assertAlmostEqual(white[0], 100.0, places=2)
        grey = color.rec709_to_lab(np.array([0.5, 0.5, 0.5]))
        self.assertAlmostEqual(grey[1], 0.0, places=2)
        self.assertAlmostEqual(grey[2], 0.0, places=2)

    def test_luma_and_vectorscope(self):
        self.assertAlmostEqual(float(color.luma_ire(np.array([1.0, 1.0, 1.0]))), 100.0, places=6)
        skin = np.array([0.80, 0.60, 0.50])  # a light skin tone
        self.assertLess(abs(float(color.vectorscope_angle(skin)) - measure.SKIN_LINE_DEG), 15)
        red = np.array([1.0, 0.0, 0.0])
        self.assertAlmostEqual(float(color.vectorscope_angle(red)), 103.6, delta=1.0)


@needs_numpy
class TestPureMeasurements(unittest.TestCase):
    def test_luma_and_clipping(self):
        img = np.zeros((40, 40, 3))
        img[:, :10] = 1.0          # a quarter of the frame at the top code value
        img[:, 10:20] = 0.5
        img[:, 20:30] = 0.25
        stats = measure.luma_stats(img)
        self.assertEqual(stats["p99"], 100.0)
        self.assertEqual(stats["p1"], 0.0)
        clip = measure.clipping(img)
        self.assertEqual((clip["high_pct"], clip["low_pct"]), (25.0, 25.0))

    def test_face_boxes_asks_the_helper_for_landmarks_only_when_told(self):
        done = subprocess.CompletedProcess([], 0, stdout='{"path": "a.png", "faces": [{"x": 0.1}]}\n', stderr="")
        with mock.patch.object(vision, "vision_binary", return_value="helper"), \
                mock.patch.object(vision.subprocess, "run", return_value=done) as run:
            self.assertEqual(vision.face_boxes(["a.png"], landmarks=True), {"a.png": [{"x": 0.1}]})
            vision.face_boxes(["a.png"])
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["helper", "--landmarks", "a.png"], ["helper", "a.png"]])

    def test_srgb_l_star_is_the_srgb_reading_of_the_same_value(self):
        self.assertAlmostEqual(float(color.srgb_l_star(np.array([0.5, 0.5, 0.5]))), 53.39, places=1)
        self.assertAlmostEqual(float(color.srgb_l_star(np.array([1.0, 1.0, 1.0]))), 100.0, places=2)
        self.assertLess(float(color.rec709_to_lab(np.array([0.5, 0.5, 0.5]))[0]), 51.0)  # the 2.4 reading

    def test_skin_stats_inside_a_face_box(self):
        img = np.zeros((100, 100, 3))
        img[:] = [0.1, 0.2, 0.8]                   # a blue background
        img[20:80, 30:70] = [0.80, 0.60, 0.50]     # a skin-toned face
        self.assertFalse(measure.skin_mask(img[0:1, 0:1]).any())
        box = {"x": 0.30, "y": 0.20, "w": 0.40, "h": 0.60}
        skin = measure.skin_stats(img, [box], min_pixels=10)
        self.assertIsNotNone(skin)
        self.assertLess(abs(skin["hue_off_skin_line_deg"]), 15)
        self.assertIsNone(measure.skin_stats(img, [], min_pixels=10))
        self.assertIsNone(measure.skin_stats(img, [{"x": 0, "y": 0, "w": 0.1, "h": 0.1}], min_pixels=10))

    def test_segments_and_camera_match(self):
        self.assertEqual(measure.parse_segment("A=0-12.5"), ("A", 0.0, 12.5))
        for bad in ("A=5-2", "A:0-1", "=0-1"):
            with self.assertRaises(measure.MeasureError):
                measure.parse_segment(bad)
        frames = [
            {"t": 1.0, "luma": {"p50": 50.0}, "skin": {"lab": [60.0, 15.0, 18.0]}},
            {"t": 2.0, "luma": {"p50": 52.0}, "skin": {"lab": [60.0, 15.0, 18.0]}},
            {"t": 11.0, "luma": {"p50": 47.0}, "skin": {"lab": [58.0, 12.0, 15.0]}},
            {"t": 12.0, "luma": {"p50": 47.0}, "skin": None},
        ]
        out = measure.camera_match(frames, [("A", 0, 5), ("B", 10, 15)], hero="A")
        pair = out["pairs"][0]
        want = float(color.delta_e_2000(np.array([60.0, 15.0, 18.0]), np.array([58.0, 12.0, 15.0])))
        self.assertAlmostEqual(pair["skin_de2000"], round(want, 3))
        self.assertEqual(pair["luma_p50_delta_ire"], 4.0)
        self.assertEqual(out["segments"]["B"]["frames_with_skin"], 1)
        self.assertLess(out["chroma_vs_hero_pct"]["B"], 0)
        self.assertEqual(out["chroma_vs_hero_pct"]["A"], 0.0)

    def test_camera_match_with_skin_unavailable(self):
        frames = [{"t": 1.0, "luma": {"p50": 50.0}, "skin": measure.UNAVAILABLE},
                  {"t": 11.0, "luma": {"p50": 48.0}, "skin": measure.UNAVAILABLE}]
        out = measure.camera_match(frames, [("A", 0, 5), ("B", 10, 15)])
        self.assertIsNone(out["pairs"][0]["skin_de2000"])
        self.assertEqual(out["pairs"][0]["luma_p50_delta_ire"], 2.0)

    def test_decode_filter_is_explicit(self):
        vf, note = measure.decode_filter({"pix_fmt": "yuv420p", "color_space": "", "color_range": ""})
        self.assertEqual(vf, "scale=in_color_matrix=bt709:in_range=limited")
        self.assertIn("untagged", note)
        vf, note = measure.decode_filter({"pix_fmt": "yuv420p", "color_space": "smpte170m",
                                          "color_range": "pc"})
        self.assertEqual((vf, note), ("scale=in_color_matrix=bt601:in_range=full", ""))
        self.assertEqual(measure.decode_filter({"pix_fmt": "rgb48le"}), (None, ""))

    def test_rotation_and_timeouts(self):
        self.assertEqual(measure.rotation({"side_data_list": [{"rotation": -90}]}), 270)
        self.assertEqual(measure.rotation({"tags": {"rotate": "90"}}), 90)
        self.assertEqual(measure.rotation({}), 0)
        from unittest import mock
        with mock.patch.object(measure.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("ffprobe", 1)):
            with self.assertRaises(measure.MeasureError):
                measure.probe("x.mov")

    def test_sampling_and_pixel_formats(self):
        self.assertEqual(measure.sample_times(0, 10), [0.0])
        self.assertEqual(measure.sample_times(10, 2), [2.5, 7.5])
        self.assertTrue(measure.is_rgb_source("rgb48le"))
        self.assertFalse(measure.is_rgb_source("yuv420p10le"))
        self.assertEqual(measure.bit_depth("yuv422p10le"), 10)
        self.assertEqual(measure.bit_depth("yuv420p"), 8)
        self.assertEqual(measure.bit_depth("p010le"), 10)


@needs_numpy
@unittest.skipUnless(os.access(measure.FFMPEG if np is not None else "", os.X_OK), "ffmpeg missing")
class TestOnAGeneratedClip(unittest.TestCase):
    def test_mid_grey_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = os.path.join(tmp, "grey.mov")
            subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            "color=c=0x808080:size=320x180:rate=24:duration=2",
                            "-pix_fmt", "yuv422p10le", "-c:v", "prores_ks", "-y", clip], check=True)
            report = measure.measure(clip, samples=2, faces=False)
        self.assertEqual(report["frames_sampled"], 2)
        self.assertAlmostEqual(report["luma"]["p50"], 50.2, delta=1.0)  # 0x80 = 50.2%
        self.assertEqual(report["clipping"], {"high_pct": 0.0, "low_pct": 0.0})
        self.assertTrue(report["legal_8bit"]["within_16_235"])
        self.assertEqual(report["skin"], "not measured (--no-faces)")
        self.assertEqual(report["decode_note"], "color_space 'untagged': decoded as bt709")

    def test_rotated_clip_is_not_scrambled(self):
        with tempfile.TemporaryDirectory() as tmp:
            flat, clip = os.path.join(tmp, "flat.mov"), os.path.join(tmp, "rot.mov")
            # Left half white, right half black, stored 320x180, displayed rotated 90.
            subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:size=320x180:rate=24:duration=1,"
                            "drawbox=x=0:y=0:w=160:h=180:color=white:t=fill",
                            "-c:v", "prores_ks", "-pix_fmt", "yuv422p10le", "-y", flat], check=True)
            subprocess.run([measure.FFMPEG, "-v", "error", "-display_rotation", "90", "-i", flat,
                            "-c", "copy", "-y", clip], check=True)
            info = measure.probe(clip)
            if (info["width"], info["height"]) == (320, 180):
                self.skipTest("this ffmpeg did not record the rotation")
            rgb = measure.read_frame(clip, 0.5, info["width"], info["height"],
                                     measure.decode_filter(info["tags"])[0])
        self.assertEqual(rgb.shape, (320, 180, 3))
        rows = rgb.mean(axis=(1, 2))
        # After a quarter turn the split runs across rows: each row is uniform.
        self.assertTrue(((rows > 0.9) | (rows < 0.1)).all(), rows[:5])
        self.assertAlmostEqual(float((rows > 0.9).mean()), 0.5, delta=0.02)


@needs_numpy
class TestLumaShares(unittest.TestCase):
    def frame(self):
        y = np.full((100, 200), 120, np.uint8)
        y[:12], y[-12:] = 16, 16  # letterbox
        return y

    def test_edge_bars_finds_flat_dark_bars_only(self):
        self.assertEqual(measure.edge_bars([self.frame(), self.frame()]), (12, 12, 0, 0))
        busy = self.frame()
        busy[:12, 50] = 200  # the top rows held a picture in one frame: not a bar
        self.assertEqual(measure.edge_bars([self.frame(), busy]), (0, 12, 0, 0))

    def test_edge_bars_ignores_a_bright_flat_edge_and_a_black_frame(self):
        white_top = self.frame()
        white_top[:12] = 240  # a blown sky is not a bar
        self.assertEqual(measure.edge_bars([white_top])[0], 0)
        self.assertEqual(measure.edge_bars([np.full((100, 200), 16, np.uint8)]), (0, 0, 0, 0))

    def test_shares_are_of_the_active_picture(self):
        y = self.frame()
        y[40:50, :100] = 240  # 1000 px of the 17600 active
        d = measure.luma_shares(y, (12, 12, 0, 0))
        self.assertAlmostEqual(d["over_235_pct"], 100 * 1000 / (76 * 200), places=3)
        self.assertEqual((d["hard_high_pct"], d["hard_low_pct"], d["under_16_pct"]), (0.0, 0.0, 0.0))
        y[40:42, :100] = 235  # a grade's clamp: at legal white, not over it
        self.assertAlmostEqual(measure.luma_shares(y, (12, 12, 0, 0))["at_235_pct"], 100 * 200 / (76 * 200), places=3)
        y[0, 0] = 255  # a hot pixel inside a bar is counted apart, not hidden
        self.assertEqual(measure.luma_shares(y, (12, 12, 0, 0))["bar_hot_px"], 1)
        self.assertEqual(measure.luma_shares(y)["under_16_pct"], 0.0)

    def test_hard_clipping_lines(self):
        y = np.full((10, 10), 120, np.uint8)
        y[0, :5], y[1, :3] = 252, 4
        d = measure.luma_shares(y)
        self.assertEqual((d["hard_high_pct"], d["hard_low_pct"], d["under_16_pct"]), (5.0, 3.0, 3.0))


@unittest.skipUnless(os.access(measure.FFMPEG if np is not None else "", os.X_OK), "ffmpeg missing")
class TestFrameCropping(unittest.TestCase):
    """A stream that says 640x360 but carries Frame Cropping side data decodes
    to the cropped picture; probe must report the size a reader gets."""

    def make(self, tmp, top, bottom, left=0, right=0, size="640x360"):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from cropfix import add_clap
        plain, out = os.path.join(tmp, "plain.mp4"), os.path.join(tmp, "cropped.mp4")
        subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=s={size}:r=25:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-y", plain], check=True)
        add_clap(plain, out, top, bottom, left, right)
        listed = subprocess.run([measure.FFPROBE, "-v", "error", "-show_streams", out],
                                capture_output=True, text=True).stdout
        if "Frame Cropping" not in listed:
            self.skipTest("this build does not read Frame Cropping from a clap box")
        return out

    def test_probe_reports_the_decoded_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self.make(tmp, 60, 60)
            info = measure.probe(clip)
            self.assertEqual((info["width"], info["height"]), (640, 240))
            rgb = measure.read_frame(clip, 0.5, info["width"], info["height"])
        self.assertEqual(rgb.shape, (240, 640, 3))

    def test_probe_applies_left_and_right_crops_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = measure.probe(self.make(tmp, 0, 0, 100, 120))
        self.assertEqual((info["width"], info["height"]), (420, 360))

    def test_an_odd_crop_total_gives_the_even_size_a_decoder_returns(self):
        st = lambda pf, **c: {"width": 640, "height": 360, "pix_fmt": pf,  # noqa: E731
                              "side_data_list": [{"crop_top": 0, **{"crop_" + k: v for k, v in c.items()}}]}
        self.assertEqual(measure.cropped_size(st("yuv420p", left=3)), (636, 360))
        self.assertEqual(measure.cropped_size(st("yuv420p", bottom=3)), (640, 356))
        self.assertEqual(measure.cropped_size(st("yuv422p", bottom=3)), (640, 357))
        self.assertEqual(measure.cropped_size(st("yuv420p", left=7, right=1)), (632, 360))

    def test_odd_crop_reports_the_even_size_the_decoder_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self.make(tmp, 113, 114, size="1920x1080")
            info = measure.probe(clip)
            self.assertEqual((info["width"], info["height"]), (1920, 852))
            self.assertEqual(measure.read_luma(clip, 0.2, 1920, 852).shape, (852, 1920))
            odd_w = self.make(tmp, 0, 0, 3, 0, size="1920x1080")
            self.assertEqual(measure.probe(odd_w)["width"], 1916)

    def test_a_probe_a_pixel_off_trusts_the_decoded_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self.make(tmp, 113, 114, size="1920x1080")
            self.assertEqual(measure.read_luma(clip, 0.2, 1920, 853).shape, (852, 1920))
            self.assertEqual(measure.read_frame(clip, 0.2, 1920, 853).shape, (852, 1920, 3))
            self.assertEqual(measure.luma_pass(clip, fps=2)["size"], [1920, 852])

    def test_fit_frame(self):
        self.assertEqual(measure.fit_frame(1920 * 852, 1920, 853), (1920, 852))
        self.assertEqual(measure.fit_frame(1920 * 853, 1920, 853), (1920, 853))
        self.assertIsNone(measure.fit_frame(1000, 1920, 853))

    def test_crop_size_helper_ignores_a_stream_without_side_data(self):
        self.assertEqual(measure.cropped_size({"width": 1920, "height": 1080}), (1920, 1080))


@needs_numpy
@unittest.skipUnless(os.path.exists(measure.FFMPEG if np else ""), "ffmpeg not found")
class TestStills(unittest.TestCase):
    def jpeg(self, tmp):
        """A JPEG big enough to open as ffmpeg's image2, as a camera's does; one
        small enough to end inside the probe buffer opens as jpeg_pipe and never fails."""
        path = os.path.join(tmp, "still.jpg")
        subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=1:duration=1",
                        "-frames:v", "1", "-q:v", "2", "-y", path], check=True)
        fmt = subprocess.run([measure.FFPROBE, "-v", "error", "-show_entries", "format=format_name",
                              "-of", "csv=p=0", "file:" + path], stdout=subprocess.PIPE, encoding="utf-8", check=True)
        self.assertEqual(fmt.stdout.strip(), "image2")
        return path

    def test_a_jpeg_reads_as_a_still(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.jpeg(tmp)
            info = measure.probe(path)
            self.assertEqual(info["duration"], 0.0)
            times = measure.sample_times(info["duration"], 5)
            self.assertEqual(times, [0.0])
            rgb = measure.read_frame(path, times[0], info["width"], info["height"],
                                     measure.decode_filter(info["tags"])[0])
            report = measure.measure(path, samples=5, faces=False)
        self.assertEqual(rgb.shape, (360, 640, 3))
        self.assertGreater(float(rgb.std()), 0.05)
        self.assertEqual(report["frames_sampled"], 1)

    def test_tiff_and_png_still_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("still.tif", "still.png"):
                path = os.path.join(tmp, name)
                subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=0x996644:size=64x48",
                                "-frames:v", "1", "-pix_fmt", "rgb48le", "-y", path], check=True)
                info = measure.probe(path)
                rgb = measure.read_frame(path, 0.0, info["width"], info["height"],
                                         measure.decode_filter(info["tags"])[0])
                self.assertAlmostEqual(float(rgb[..., 0].mean()), 0x99 / 255, delta=0.01)

    def test_a_clip_still_seeks(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = os.path.join(tmp, "clip.mov")
            subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:size=64x48:rate=24:duration=2,drawbox=w=64:h=48:color=white:t=fill:"
                            "enable='gte(t,1)'", "-c:v", "prores_ks", "-y", clip], check=True)
            info = measure.probe(clip)
            vf = measure.decode_filter(info["tags"])[0]
            self.assertGreater(info["duration"], 1.9)
            self.assertLess(float(measure.read_frame(clip, 0.0, 64, 48, vf).mean()), 0.2)
            self.assertGreater(float(measure.read_frame(clip, 1.5, 64, 48, vf).mean()), 0.8)


@needs_numpy
class TestLightReadouts(unittest.TestCase):
    SKIN = (0.80, 0.60, 0.50)  # np.array in face(): numpy may be missing at class-body time
    BOX = {"x": 0.30, "y": 0.20, "w": 0.40, "h": 0.60}

    def face(self, stops):
        """A 200x200 frame whose face has a lit left half and a right half
        `stops` darker in linear light (display = linear ** (1/2.4))."""
        img = np.full((200, 200, 3), (0.1, 0.2, 0.8))
        img[40:160, 60:100] = self.SKIN
        img[40:160, 100:140] = np.array(self.SKIN) * 2 ** (-stops / 2.4)
        return img

    def test_known_ratios_within_a_quarter_stop(self):
        for stops in (0.5, 1.0, 1.5, 2.0):
            got = measure.face_lighting(self.face(stops), [self.BOX])
            self.assertEqual(len(got), 1, stops)
            self.assertAlmostEqual(got[0]["stops"], stops, delta=0.25)
            self.assertEqual(got[0]["lit_side"], "left")
        # 2:1 is one stop in the (key + fill) : fill convention
        self.assertAlmostEqual(measure.face_lighting(self.face(1.0), [self.BOX])[0]["ratio"], 2.0, delta=0.1)

    def test_names_label_and_pool(self):
        self.assertEqual([measure.ratio_name(s) for s in (0.4, 1.0, 1.5, 2.5, 4)],
                         ["flat", "flat", "classic", "dramatic", "extreme"])
        frames = [{"lighting": [{"stops": 1.0, "lit_side": "left"}]},
                  {"lighting": [{"stops": 2.0, "lit_side": "left"}, {"stops": 3.0, "lit_side": "right"}]},
                  {"lighting": None}]
        pooled = measure.pooled_lighting(frames)
        self.assertEqual((pooled["faces_measured"], pooled["stops"], pooled["lit_side"], pooled["name"]),
                         (3, 2.0, "left", "classic"))
        self.assertIsNone(measure.pooled_lighting([{"lighting": None}]))

    def test_transfer_withholds(self):
        for tag in ("smpte2084", "arib-std-b67", "linear", "log100"):
            self.assertTrue(measure.transfer_of({"color_transfer": tag})["withheld"], tag)
        for tag in ("bt709", "iec61966-2-1", ""):
            self.assertIsNone(measure.transfer_of({"color_transfer": tag})["withheld"], tag)

    def test_shadow_classes(self):
        rng = np.random.default_rng(1)
        h, w = 96, 128
        grad = np.tile(np.linspace(0.06, 0.18, w), (h, 1))        # about 6..18 IRE, smooth
        smooth = measure.shadow_classes(np.dstack([grad] * 3))
        self.assertEqual((smooth["sculpted_pct"], smooth["lost_pct"]), (100.0, 0.0))
        noisy = measure.shadow_classes(np.dstack([np.clip(grad + rng.normal(0, 0.03, grad.shape), 0, 1)] * 3))
        self.assertGreater(noisy["readable_pct"], 95)
        self.assertEqual(measure.shadow_classes(np.zeros((h, w, 3)))["lost_pct"], 100.0)
        bright = measure.shadow_classes(np.full((h, w, 3), 0.8))
        self.assertEqual(bright["shadow_pct"], 0.0)

    def test_highlights_and_percentiles(self):
        ramp = np.tile(np.linspace(0, 1, 1000), (20, 1))
        ramp = np.dstack([ramp] * 3)
        hl = measure.highlights(ramp, stride=1)
        self.assertAlmostEqual(hl["tail_ire_per_pct"], 1.0, delta=0.05)
        clipped = ramp.copy()
        clipped[:, 850:] = 1.0
        hl = measure.highlights(clipped, stride=1)
        self.assertEqual(hl["tail_ire_per_pct"], 0.0)
        self.assertAlmostEqual(hl["clip_pct"], 15.0, delta=0.2)
        stats = measure.luma_stats(ramp, stride=1)
        self.assertAlmostEqual(stats["p5"], 5.0, delta=0.2)
        self.assertAlmostEqual(stats["p95"], 95.0, delta=0.2)


@needs_numpy
@unittest.skipUnless(os.access(measure.FFMPEG if np is not None else "", os.X_OK), "ffmpeg missing")
class TestLightOnClips(unittest.TestCase):
    def clip(self, tmp, name, vf):
        path = os.path.join(tmp, name)
        subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        "color=c=0x181818:size=320x180:rate=24:duration=2", "-vf", vf, "-pix_fmt", "yuv422p10le",
                        "-c:v", "prores_ks", "-y", path], check=True)
        return path

    def test_report_names_transfer_and_compares_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = self.clip(tmp, "m.mov", "noise=alls=40:allf=t")                 # grainy shadow
            crushed = self.clip(tmp, "d.mov", "eq=brightness=-0.2,format=yuv422p10le")  # shadow at the floor
            report = measure.measure(master, samples=2, faces=False, delivery=crushed)
        self.assertEqual(report["transfer"]["read_as"], measure.READ_AS)
        self.assertGreater(report["shadows"]["readable_pct"], 50)
        cmp = report["shadow_vs_delivery"]
        self.assertGreater(cmp["readable_drop_pts"], measure.DELIVERY_LIMIT_PTS)
        self.assertFalse(cmp["within_limit"])

    def test_hlg_tag_withholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            hlg = self.clip(tmp, "hlg.mov", "setparams=color_trc=arib-std-b67")
            if measure.probe(hlg)["tags"]["color_transfer"] != "arib-std-b67":
                self.skipTest("this ffmpeg did not record the HLG tag")
            withheld = measure.measure(hlg, samples=1, faces=False)
        self.assertEqual(withheld["transfer"]["withheld"], "HLG")
        self.assertTrue(withheld["shadows"].startswith("withheld"))
        self.assertTrue(withheld["lighting"].startswith("withheld"))
        self.assertIn("lighting ratio: withheld", measure.format_summary(withheld))


@needs_numpy
class TestCmdMeasure(unittest.TestCase):
    def test_hero_must_be_a_segment(self):
        import resolve_workflow as rw
        args = argparse.Namespace(file="x.mov", samples=1, segment=["A=0-1"], hero="B",
                                  no_faces=True, delivery=None, json=None)
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(rw.cmd_measure(args), 1)
        self.assertIn("--hero B", err.getvalue())

@unittest.skipUnless(os.access(measure.FFMPEG if np is not None else "", os.X_OK), "ffmpeg missing")
class TestLumaPassSources(unittest.TestCase):
    def test_audio_outlasting_the_picture_still_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = os.path.join(tmp, "tail.mkv")
            subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=2:d=57",
                            "-f", "lavfi", "-i", "sine=d=60", "-c:v", "ffv1", "-c:a", "pcm_s16le", "-y", clip],
                           check=True)
            info = measure.probe(clip)
            self.assertGreater(info["duration"] - info["stream_duration"], 1 / 24)
            self.assertGreater(measure.luma_pass(clip, fps=1)["frames"], 50)

    def test_ten_bit_legal_white_reads_at_235_not_234(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = os.path.join(tmp, "clamp.mkv")
            subprocess.run([measure.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=64x64:r=25:d=2",
                            "-vf", "format=yuv422p10le,geq=lum=940:cb=512:cr=512", "-c:v", "ffv1",
                            "-pix_fmt", "yuv422p10le", "-y", clip], check=True)
            w = measure.luma_pass(clip, fps=2)["worst"]
            self.assertEqual((w["at_235_pct"], w["over_235_pct"], w["ymax"]), (100.0, 0.0, 235))
            self.assertEqual(measure.luma_bits("yuv422p10le"), 10)
            self.assertEqual(measure.luma_bits("yuv420p"), 8)

    def test_ten_bit_codes_over_the_clamp_count_as_over(self):
        y = np.full((10, 10), 940, np.uint16)
        y[0, :3] = 944
        y[1, :2] = 943  # clamp ringing floors to 235: not over
        y[2, :1] = 941
        d = measure.luma_shares(y, bits=10)
        self.assertEqual((d["at_235_pct"], d["over_235_pct"]), (97.0, 3.0))
        low = np.full((10, 10), 500, np.uint16)
        low[0, :2], low[1, :3] = 19, 20  # 19 floors to 4 (crushed), 20 to 5
        self.assertEqual(measure.luma_shares(low, bits=10)["hard_low_pct"], 2.0)


@needs_numpy
class TestPictureMeasures(unittest.TestCase):
    """gamut_shares, flat_noise and flicker_level, the numbers under the qc
    picture rows, on synthetic arrays."""

    @staticmethod
    def yuv(rgb, bits=8):
        """Limited-range BT.709 codes, shape (3, h, w), of R'G'B' (h, w, 3)."""
        kr, _, kb = color.REC709_LUMA
        y = rgb @ color.REC709_LUMA
        planes = [16 + 219 * y, 128 + 224 * (rgb[..., 2] - y) / (2 * (1 - kb)),
                  128 + 224 * (rgb[..., 0] - y) / (2 * (1 - kr))]
        return np.rint(np.stack(planes) * (1 << (bits - 8))).astype(np.uint8 if bits == 8 else np.uint16)

    @staticmethod
    def noisy(base, sigma, seed=3):
        rng = np.random.default_rng(seed)
        return np.clip(np.rint(base + rng.standard_normal(base.shape) * sigma), 0, 255).astype(np.uint8)

    def test_gamut_grey_is_inside_and_has_no_chroma(self):
        d = measure.gamut_shares(np.full((3, 32, 32), 128, np.uint8))
        self.assertEqual((d["out_pct"], d["chroma_illegal_pct"]), (0.0, 0.0))
        self.assertLess(d["chroma_p90"], 0.01)

    def test_gamut_full_colour_patches_are_inside_at_8_and_10_bits(self):
        corners = np.array([[r, g, b] for r in (0, 1) for g in (0, 1) for b in (0, 1)], float)
        bars = np.repeat(np.repeat(corners[None], 32, 0), 8, 1)  # the eight corners of the R'G'B' cube
        d8, d10 = (measure.gamut_shares(self.yuv(bars, bits), bits=bits) for bits in (8, 10))
        for d in (d8, d10):
            self.assertEqual((d["out_pct"], d["chroma_illegal_pct"]), (0.0, 0.0))
            self.assertGreater(d["chroma_p90"], 100)
        self.assertAlmostEqual(d8["chroma_p50"], d10["chroma_p50"], delta=0.5)

    def test_gamut_counts_legal_codes_that_no_rgb_makes(self):
        hot = np.full((3, 32, 32), 128, np.uint8)
        hot[2, :, :16] = 240  # legal Y and legal Cr, and R' near 1.3
        d = measure.gamut_shares(hot)
        self.assertEqual((d["out_pct"], d["chroma_illegal_pct"]), (50.0, 0.0))
        self.assertEqual(measure.gamut_shares(hot, bars=(0, 0, 16, 0))["out_pct"], 0.0)  # a masked bar is not counted

    def test_gamut_tolerance_is_the_callers(self):
        over = self.yuv(np.full((8, 8, 3), [1.04, 0.5, 0.5]))
        self.assertEqual(measure.gamut_shares(over, tol=0.05)["out_pct"], 0.0)
        self.assertEqual(measure.gamut_shares(over, tol=0.02)["out_pct"], 100.0)

    def test_chroma_limit_is_16_to_240_with_ten_bit_bands(self):
        c = np.full((3, 10, 10), 128, np.uint8)
        c[1, 0, :3], c[2, 1, :2] = 241, 15
        self.assertEqual(measure.gamut_shares(c)["chroma_illegal_pct"], 5.0)
        deep = np.full((3, 10, 10), 512, np.uint16)
        deep[1, 0, :3], deep[1, 1, :2] = 963, 964  # 963 floors to 240 (legal), 964 is 241
        self.assertEqual(measure.gamut_shares(deep, bits=10)["chroma_illegal_pct"], 2.0)

    def test_noise_reads_the_sigma_on_a_flat_tone_and_on_a_shallow_ramp(self):
        flat = np.full((240, 320), 120.0)
        ramp = np.tile(np.linspace(60, 92, 320), (240, 1))  # a tenth of a code a pixel
        for base in (flat, ramp):
            self.assertAlmostEqual(measure.flat_noise(self.noisy(base, 3)), 3.0, delta=0.3)
        self.assertAlmostEqual(measure.flat_noise(self.noisy(flat, 12)), 12.0, delta=1.0)  # heavy noise is still a wall
        self.assertAlmostEqual(measure.flat_noise(self.noisy(flat, 3).astype(np.uint16) * 4, bits=10), 3.0, delta=0.3)

    def test_noise_of_a_clean_ramp_is_about_zero(self):
        ramp = np.tile(np.linspace(60, 92, 320), (240, 1))
        self.assertLess(measure.flat_noise(self.noisy(ramp, 0)), 0.5)

    def test_noise_is_none_without_a_flat_area(self):
        rng = np.random.default_rng(5)
        edges = np.repeat(np.repeat(rng.integers(16, 236, (60, 80)), 4, 0), 4, 1).astype(np.uint8)
        self.assertIsNone(measure.flat_noise(edges))
        self.assertIsNone(measure.flat_noise(np.full((240, 320), 16, np.uint8)))  # at the floor: noise is clipped away
        self.assertIsNone(measure.flat_noise(np.full((20, 20), 120, np.uint8)))   # too small to judge

    def test_noise_does_not_take_clean_fine_detail_over_shading_for_a_flat_area(self):
        # a clean weave: a one-pixel checker 5 codes either way on a slope of 1.75 codes a pixel. Every
        # tile's quadrant means lie 7 codes apart; a gate as wide as the tile's residual read it as 8.9 of noise
        yy, xx = np.mgrid[:240, :320]
        weave = np.rint(90 + 1.75 * np.abs(xx % 64 - 32) + 5 * (1 - 2 * ((xx + yy) % 2))).astype(np.uint8)
        self.assertIsNone(measure.flat_noise(weave))

    def test_noise_reads_the_flat_half_of_a_textured_frame(self):
        rng = np.random.default_rng(5)
        frame = self.noisy(np.full((240, 320), 120.0), 3)
        frame[:, 160:] = np.repeat(np.repeat(rng.integers(16, 236, (60, 40)), 4, 0), 4, 1)
        self.assertAlmostEqual(measure.flat_noise(frame), 3.0, delta=0.3)

    def test_flicker_is_zero_for_a_constant_a_ramp_and_one_cut(self):
        for series in ([100] * 50, list(range(50)), [50] * 30 + [150] * 30):
            self.assertEqual(measure.flicker_level(series, 25), (0.0, 0.0), series[:3])

    def test_flicker_reads_an_alternating_series_and_says_where(self):
        beat = [100 + 2 * (-1) ** i for i in range(25)]
        self.assertEqual(measure.flicker_level(beat * 2, 25), (4.0, 0.0))
        self.assertEqual(measure.flicker_level([100] * 50 + beat + [100] * 50, 25), (4.0, 2.0))

    def test_flicker_ignores_a_cut_in_a_short_tail_and_needs_three_frames(self):
        self.assertEqual(measure.flicker_level([100] * 51 + [200] * 3, 25), (0.0, 0.0))
        self.assertIsNone(measure.flicker_level([100, 104], 25))


if __name__ == "__main__":
    unittest.main()
