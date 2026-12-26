"""
Tests for the cut-sheet command on media made here with ffmpeg lavfi sources: three shots
(testsrc2, a flat colour, testsrc; 160x90, 10 fps, 1 s each) over a sine tone, so the cuts
sit at frames 10 and 20, and the same picture with no sound. Skipped where ffmpeg, ffprobe
or libx264 is missing.

Run: /usr/bin/python3 -m unittest production.tests.test_cut_sheet -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import cmd_cut_sheet as cs, delivercheck as dc, paths  # noqa: E402

WORKFLOW = Path(__file__).resolve().parent.parent / "resolve_workflow.py"
PICTURE = ("testsrc2=s=160x90:r=10:d=1[v0];color=c=blue:s=160x90:r=10:d=1[v1];"
           "testsrc=s=160x90:r=10:d=1[v2];[v0][v1][v2]concat=n=3:v=1:a=0[v]")


def _have_tools():
    if not all(os.access(t, os.X_OK) for t in (dc.FFMPEG, dc.FFPROBE)):
        return False
    enc = subprocess.run([dc.FFMPEG, "-hide_banner", "-encoders"], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True).stdout
    return "libx264" in enc


def _ffmpeg(args):
    proc = subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y"] + args,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)


def _size(path):
    out = subprocess.run([dc.FFPROBE, "-v", "error", "-show_entries", "stream=width,height", "-of",
                          "csv=p=0", path], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
    return tuple(int(x) for x in out.strip().split(","))


def _bytes(path):
    with open(path, "rb") as f:
        return f.read()


@unittest.skipUnless(_have_tools(), "needs ffmpeg and ffprobe with libx264")
class CutSheet(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.t = os.path.realpath(cls._tmp.name)
        cls.film, cls.mute = os.path.join(cls.t, "film.mov"), os.path.join(cls.t, "mute.mov")
        enc = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        _ffmpeg(["-filter_complex", PICTURE + ";sine=f=1000:r=48000:d=3[a]", "-map", "[v]", "-map", "[a]"]
                + enc + ["-c:a", "pcm_s16le", cls.film])
        _ffmpeg(["-filter_complex", PICTURE, "-map", "[v]"] + enc + [cls.mute])

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def out(self, name):
        return os.path.join(self.t, self._testMethodName + "-" + name)

    def test_one_strip_per_given_cut(self):
        out = self.out("sheet.jpg")
        r = cs.make(self.film, out, "1,2", cols=2, width=64)
        self.assertEqual((r["cuts"], r["audio"]), ([10, 20], True))
        # a strip is 4 frames wide; label 28, frames 36, waveform 32 high; margin and padding 10
        self.assertEqual(_size(out), (2 * 256 + 30, 28 + 36 + 32 + 20))
        self.assertEqual([n for n in os.listdir(self.t) if ".part" in n], [])

    def test_an_odd_count_fills_a_second_row(self):
        out = self.out("sheet.png")
        self.assertEqual(cs.make(self.film, out, "1,1.5,2", cols=2, width=64)["cuts"], [10, 15, 20])
        self.assertEqual(_size(out), (2 * 256 + 30, 2 * (28 + 36 + 32) + 30))

    def test_scdet_finds_the_cuts_without_a_list(self):
        self.assertEqual(cs.make(self.film, self.out("sheet.jpg"), width=64)["cuts"], [10, 20])

    def test_no_sound_draws_frames_only(self):
        out = self.out("sheet.jpg")
        r = cs.make(self.mute, out, "1", cols=1, width=64)
        self.assertEqual((r["cuts"], r["audio"]), ([10], False))
        self.assertEqual(_size(out), (256 + 20, 28 + 36 + 20))

    def test_cut_file_and_boundaries(self):
        src = self.out("cuts.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump({"cut_frames": [0, 10, 20, 30]}, f)  # watch's form: shots + 1 boundaries
        self.assertEqual(cs.cut_frames(src, 10.0, 30), [10, 20])
        self.assertEqual(cs.cut_frames("2,1,1,0,3", 10.0, 30), [10, 20])
        with self.assertRaises(ValueError):
            cs.cut_frames("one,two", 10.0, 30)

    def test_refuses_to_write_over_an_input(self):
        before = _bytes(self.film)
        link = self.out("link.jpg")
        os.symlink(self.film, link)  # another name for the video: only realpath sees it
        cuts = self.out("cuts.png")
        with open(cuts, "w", encoding="utf-8") as f:
            json.dump({"cut_times": [1, 2]}, f)
        for out, src in ((link, "1,2"), (cuts, cuts)):
            with self.assertRaises(paths.OutputRefused) as e:
                cs.make(self.film, out, src, width=64)
            self.assertIn("is an input", str(e.exception))
        with self.assertRaises(paths.OutputRefused):
            cs.make(self.film, self.film, "1,2", width=64)
        self.assertEqual(_bytes(self.film), before)
        self.assertEqual(json.loads(_bytes(cuts)), {"cut_times": [1, 2]})

    def test_refuses_inside_a_git_tree_and_other_extensions(self):
        inside = str(Path(__file__).resolve().parent / "cut-sheet-never-written.jpg")
        with self.assertRaises(paths.OutputRefused):
            cs.make(self.film, inside, "1,2", width=64)
        self.assertFalse(os.path.exists(inside))
        with self.assertRaises(paths.OutputRefused):
            cs.make(self.film, self.out("sheet.mov"), "1,2", width=64)

    def test_no_cuts_writes_nothing(self):
        out = self.out("sheet.jpg")
        with self.assertRaises(dc.CheckError):
            cs.make(self.film, out, "0,3", width=64)
        self.assertFalse(os.path.exists(out))

    def test_a_reserved_transfer_tag_still_draws(self):
        tagged = self.out("tagged.mov")  # some masters carry transfer 3, "reserved"
        try:
            _ffmpeg(["-filter_complex", PICTURE, "-map", "[v]", "-c:v", "prores_ks", "-pix_fmt",
                     "yuv422p10le", "-bsf:v", "prores_metadata=color_trc=3", tagged])
        except RuntimeError as e:
            self.skipTest(f"this ffmpeg cannot make the clip: {e}")
        self.assertEqual(cs.make(tagged, self.out("sheet.jpg"), "1,2", width=64)["cuts"], [10, 20])

    def test_a_cut_with_no_picture_writes_no_sheet(self):
        whole, short, out = self.out("whole.mov"), self.out("short.mov"), self.out("sheet.jpg")
        _ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=3", "-c:v", "libx264", "-pix_fmt",
                 "yuv420p", "-movflags", "+faststart", whole])
        data = _bytes(whole)
        with open(short, "wb") as f:  # the header still says 3 s; the frames stop near 2.4 s
            f.write(data[:len(data) * 8 // 10])
        with self.assertRaises(dc.CheckError) as e:
            cs.make(short, out, "0.5,2.8", width=64)
        self.assertIn("cut 2", str(e.exception))
        self.assertFalse(os.path.exists(out))

    def test_a_sheet_too_big_for_a_jpg_says_so(self):
        cuts = "0.5,1,1.5,2,2.5,2.7"
        with self.assertRaises(dc.CheckError) as e:
            cs.make(self.mute, self.out("sheet.jpg"), cuts, cols=6, width=2800)  # 6 x 11200 px across
        self.assertIn(".png", str(e.exception))
        self.assertFalse(os.path.exists(self.out("sheet.jpg")))

    def test_command_exit_codes(self):
        def run(*args):
            return subprocess.run([sys.executable, str(WORKFLOW), "cut-sheet", *args], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True)
        out = self.out("sheet.jpg")
        p = run(self.film, "--out", out, "--cuts", "1,2", "--width", "64")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("2 cuts at frames 10, 20", p.stdout)
        self.assertTrue(os.path.isfile(out))
        p = run(self.film, "--out", self.film, "--cuts", "1,2")
        self.assertEqual(p.returncode, 2)
        self.assertIn("cut-sheet:", p.stderr)
        self.assertEqual(run(self.film, "--out", self.out("none.jpg"), "--cuts", "0").returncode, 1)


class Label(unittest.TestCase):
    def test_label_is_a_pgm_of_the_asked_width_and_clips(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "l.pgm")
            cs.label_pgm("01  2.50  25", 256, p)
            data = _bytes(p)
            self.assertTrue(data.startswith(b"P5 256 28 255\n"))
            self.assertEqual(len(data), len(b"P5 256 28 255\n") + 256 * 28)
            self.assertIn(b"\xff", data)
            cs.label_pgm("0123456789", 40, p)  # too long for the width: the rest is left off
            self.assertEqual(len(_bytes(p)), len(b"P5 40 28 255\n") + 40 * 28)


if __name__ == "__main__":
    unittest.main()
