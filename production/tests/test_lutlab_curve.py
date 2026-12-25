"""
Offline tests for lutlab curve: the S-curve itself, the guarded search on synthetic frames, the cube
against the function, and the command's files and refusals. Synthetic only, no footage. stdlib unittest;
numpy, OpenCV and Pillow from the ~/.venvs/rp-tools venv.

Run: ~/.venvs/rp-tools/bin/python -m unittest production.tests.test_lutlab_curve   (from the repo root)
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

PROD = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROD))

from lutlab import cube, curve, lutstats, spaces  # noqa: E402
from lutlab.__main__ import main  # noqa: E402


def frame(kind, seed=0, h=90, w=160):
    """Rec.709 code values. mid: one smooth hump of tones around the middle. silhouette: a dark mass under a
    bright sky, two humps."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    tex = 0.5 * np.sin(xx / 9.0) * np.cos(yy / 7.0) + 0.5 * np.sin((xx + yy) / 13.0)
    if kind == "mid":
        luma = 0.45 + 0.13 * tex + rng.normal(0, 0.01, (h, w))
    else:
        luma = np.where(yy > 0.4 * h, 0.035 + 0.012 * tex, 0.80 + 0.04 * tex) + rng.normal(0, 0.004, (h, w))
    tint = np.array([1.06, 1.0, 0.92])
    return np.clip(luma[..., None] * tint, 0, 1)


class CurveMathTest(unittest.TestCase):
    def test_ends_pivot_slope_and_budget(self):
        x = np.linspace(0, 1, 2001)
        for p in (0.2, 0.5, 0.8):
            y = curve.scurve(x, p, 1.4)
            self.assertEqual(float(y[0]), 0.0)
            self.assertAlmostEqual(float(y[-1]), 1.0, places=12)
            self.assertAlmostEqual(float(curve.scurve(np.array(p), p, 1.4)), p, places=12)
            self.assertTrue((np.diff(y) >= 0).all())
            self.assertAlmostEqual(float(curve.slope(np.array(p), p, 1.4)), 1.4, places=6)
            # fixed ends: the mean slope over the tone axis is 1, so contrast is moved, never added
            self.assertAlmostEqual(float(np.mean(curve.slope(x, p, 1.4))), 1.0, delta=2e-3)

    def test_white_and_points(self):
        self.assertAlmostEqual(curve.white("di"), 0.5138, delta=2e-4)
        self.assertEqual(curve.white("r709"), 1.0)
        pts = curve.points(0.6, 1.3, "di")
        self.assertEqual(len(pts), 5)
        self.assertEqual(pts[3], [round(curve.white("di"), 4)] * 2)   # display white pinned
        self.assertEqual(pts[4][0], pts[4][1])                        # identity above white
        self.assertLess(pts[0][1], pts[0][0])                         # toe under the diagonal
        self.assertGreater(pts[2][1], pts[2][0])                      # shoulder over it
        self.assertEqual(len(curve.points(0.5, 1.3, "r709")), 4)      # no room above white in a display space

    def test_cube_matches_the_function_and_keeps_neutrals(self):
        rng = np.random.default_rng(1)
        # colours a camera makes: a grey level with a moderate cast, not the corners of the wide gamut
        codes = np.clip(rng.uniform(0.05, 0.48, (500, 1)) + rng.normal(0, 0.03, (500, 3)), 0.02, curve.white("di"))
        for mode in ("rgb", "luma"):
            lut = {"table": curve.table(0.6, 1.3, "di", mode, 33), "domain_min": np.zeros(3),
                   "domain_max": np.ones(3), "title": ""}
            err = np.abs(lutstats.tetra(lut, codes) - np.clip(curve.apply(codes, 0.6, 1.3, "di", mode), 0, 1))
            self.assertLess(float(err.max()), 0.01, mode)
            g = curve.apply(np.full((4, 3), 0.25), 0.6, 1.3, "di", mode)
            self.assertAlmostEqual(float(np.ptp(g)), 0.0, places=9, msg=mode)
        above = np.full(3, 0.8)   # above display white in di: untouched
        np.testing.assert_allclose(curve.apply(above, 0.6, 1.3, "di"), above)
        corner = np.array([0.0, 0.0, 0.5])   # wide-gamut blue has no positive luminance: luma mode leaves it
        np.testing.assert_allclose(curve.apply(corner, 0.6, 1.3, "di", "luma"), corner, atol=1e-9)


class SolveTest(unittest.TestCase):
    def test_a_one_hump_shot_takes_a_curve_inside_the_guardrails(self):
        r = curve.solve([frame("mid", s) for s in range(3)], "r709")
        self.assertGreater(r["k"], 1.0)
        self.assertGreater(r["metrics"]["mid_contrast"], 1.05)
        self.assertGreater(r["metrics"]["rms_after"], r["metrics"]["rms_before"])
        self.assertLessEqual(abs(r["metrics"]["median_shift"]), curve.MAX_MEDIAN_SHIFT)
        self.assertLessEqual(r["metrics"]["clip_added"], curve.MAX_CLIP_PTS)
        self.assertEqual(len(r["points"]), 5)

    def test_a_silhouette_is_left_alone(self):
        r = curve.solve([frame("silhouette")], "r709")
        self.assertEqual(r["k"], 1.0)
        self.assertEqual(r["points"], [])
        self.assertNotEqual(r["stopped_by"], ["cap"])

    def test_the_cap_and_the_shot_wide_minimum(self):
        self.assertLessEqual(curve.solve([frame("mid")], "r709", cap=1.1)["k"], 1.1)
        both = curve.solve([frame("mid"), frame("silhouette")], "r709")
        self.assertLessEqual(both["k"], curve.solve([frame("mid")], "r709")["k"])   # every frame must accept it

    def test_letterbox_bars_do_not_change_the_answer(self):
        bare = frame("mid")
        boxed = np.zeros((bare.shape[0] + 40, bare.shape[1], 3))
        boxed[20:-20] = bare
        a, b = curve.solve([bare], "r709"), curve.solve([boxed], "r709")
        self.assertEqual((a["pivot"], a["k"]), (b["pivot"], b["k"]))
        dark = frame("silhouette")           # a dark foreground is picture, not a bar
        self.assertEqual(curve.active(spaces.to_lin709(dark, "r709")).shape, dark.shape)

    def test_refusals(self):
        with self.assertRaises(curve.Refused):
            curve.solve([np.zeros((90, 160, 3))], "r709")                       # black
        with self.assertRaises(curve.Refused):
            curve.solve([frame("mid") * 4.0], "lin709")                         # scene light above display white


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def shot(self, name, kind):
        import cv2
        d = self.tmp / name
        d.mkdir()
        for i in range(2):
            cv2.imwrite(str(d / f"{i}.png"), (frame(kind, i)[..., ::-1] * 65535).astype(np.uint16))
        return str(d)

    def test_files_and_refusals(self):
        out = self.tmp / "out"
        args = ["curve", self.shot("day", "mid"), self.shot("dusk", "silhouette"), "--in", "r709", "--out", str(out)]
        self.assertEqual(main(args), 0)
        doc = json.loads((out / "curve.json").read_text())
        ks = {s["shot"]: s["k"] for s in doc["shots"]}
        self.assertGreater(ks["day"], 1.0)
        self.assertEqual(ks["dusk"], 1.0)
        self.assertTrue((out / "day.curve.cube").exists())
        self.assertFalse((out / "dusk.curve.cube").exists())        # no curve, no cube
        self.assertEqual(cube.read_cube(str(out / "day.curve.cube"))["table"].shape, (33, 33, 33, 3))
        self.assertIn("leave the shot alone", (out / "curve.md").read_text())
        with self.assertRaises(FileExistsError):
            main(args)
        self.assertEqual(main(args + ["--overwrite"]), 0)
        with self.assertRaises(PermissionError):                     # never inside a git work tree
            main(args[:-1] + [str(PROD / "tests" / "lutlab-curve-out")])
        self.assertFalse((PROD / "tests" / "lutlab-curve-out").exists())


if __name__ == "__main__":
    unittest.main()
