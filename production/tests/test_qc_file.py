"""
Tests for qc's file rows (frame_count, decode, fresh) on media made here with ffmpeg
lavfi sources (testsrc2 and sine; 160x90, 10 fps, 3 s, PCM audio in .mov with the index
at the front): a whole file, a copy cut off at six tenths of its bytes, a copy with five
frames dropped (also as a variable-rate .mkv), copies a few hundred bytes short at the
end, and a sound-only file. Skipped where ffmpeg, ffprobe or libx264 is missing.

Run: /usr/bin/python3 -m unittest production.tests.test_qc_file -v
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import delivercheck as dc, qc  # noqa: E402

WORKFLOW = Path(__file__).resolve().parent.parent / "resolve_workflow.py"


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


def _rows(result):
    return {r["check"]: r for r in result["checks"]}


@unittest.skipUnless(_have_tools(), "needs ffmpeg and ffprobe with libx264")
class FileRows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        t = cls._tmp.name
        cls.whole, cls.cut, cls.gap, cls.sound = (
            os.path.join(t, n) for n in ("whole.mov", "cut.mov", "gap.mov", "sound.wav"))
        enc = ["-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
               "-c:a", "pcm_s16le", "-movflags", "+faststart"]
        tone = "sine=f=1000:r=48000:d=3,volume=0.5[a]"
        _ffmpeg(["-filter_complex", "testsrc2=s=160x90:r=10:d=3[v];" + tone] + enc + [cls.whole])
        with open(cls.whole, "rb") as f:
            data = f.read()
        with open(cls.cut, "wb") as f:  # the header still says 3 s and 30 frames
            f.write(data[:len(data) * 6 // 10])
        # -fps_mode vfr keeps the gap: without it an older ffmpeg fills it with repeated frames
        _ffmpeg(["-filter_complex", "testsrc2=s=160x90:r=10:d=3,select='not(between(n,10,14))'[v];"
                 + tone] + enc + ["-fps_mode", "vfr", cls.gap])
        _ffmpeg(["-f", "lavfi", "-i", "sine=f=1000:r=48000:d=1", cls.sound])
        cls.r_whole = qc.run(cls.whole)
        cls.r_cut = qc.run(cls.cut)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_whole_file_passes(self):
        rows = _rows(self.r_whole)
        self.assertEqual(rows["frame_count"]["status"], qc.PASS)
        self.assertEqual(rows["frame_count"]["found"], "30 frames")
        self.assertEqual(rows["decode"]["status"], qc.PASS)
        self.assertEqual(rows["fresh"]["status"], qc.SKIP)
        self.assertEqual(self.r_whole["status"], "pass")

    def test_cut_off_file_fails_count_and_decode(self):
        rows = _rows(self.r_cut)
        self.assertEqual(rows["frame_count"]["status"], qc.FAIL)
        self.assertIn("30 frames", rows["frame_count"]["expected"])
        self.assertLess(int(rows["frame_count"]["found"].split()[0]), 29)
        self.assertEqual(rows["decode"]["status"], qc.FAIL)
        self.assertTrue(rows["decode"]["found"].startswith("end: "), rows["decode"]["found"])
        self.assertEqual(self.r_cut["status"], "fail")
        self.assertEqual(self.r_cut["checks"][0]["status"], qc.FAIL)  # FAIL rows first

    def test_expected_frames_is_exact(self):
        self.assertEqual(_rows(qc.run(self.whole, expected_frames=30))["frame_count"]["status"], qc.PASS)
        row = _rows(qc.run(self.whole, expected_frames=31))["frame_count"]
        self.assertEqual((row["status"], row["found"], row["expected"]),
                         (qc.FAIL, "30 frames", "31 frames (given)"))

    def test_dropped_frames_warn_then_fail_against_a_count(self):
        row = _rows(qc.run(self.gap))["frame_count"]
        self.assertEqual((row["status"], row["found"]), (qc.WARN, "25 frames"))
        self.assertIn("--frames", row["note"])
        self.assertEqual(_rows(qc.run(self.gap, expected_frames=30))["frame_count"]["status"], qc.FAIL)

    def test_fresh_against_a_start(self):
        os.utime(self.whole, (1000000000, 1000000000))
        self.assertEqual(_rows(qc.run(self.whole, started=999999999.0))["fresh"]["status"], qc.PASS)
        self.assertEqual(_rows(qc.run(self.whole, started=1000000000.0))["fresh"]["status"], qc.PASS)
        r = qc.run(self.whole, started=1000000001.0)
        row = _rows(r)["fresh"]
        self.assertEqual(row["status"], qc.FAIL)
        self.assertIn("older file", row["note"])
        self.assertEqual(r["status"], "fail")

    def test_sound_only_file_skips(self):
        rows = _rows(qc.run(self.sound))
        self.assertEqual(rows["frame_count"]["status"], qc.SKIP)
        self.assertEqual(rows["decode"]["status"], qc.SKIP)

    def _short(self, src, name, n):
        """A copy of `src` with its last n bytes gone."""
        out = os.path.join(self._tmp.name, name)
        with open(src, "rb") as f:
            data = f.read()
        with open(out, "wb") as f:
            f.write(data[:-n])
        return out

    def test_a_few_hundred_bytes_off_the_end_fail(self):
        self.assertEqual(_rows(self.r_whole)["complete"]["status"], qc.PASS)
        self.assertEqual(_rows(self.r_cut)["complete"]["status"], qc.FAIL)
        # picture only, so the file ends in its last frame: every packet still counts
        mute = os.path.join(self._tmp.name, "mute.mov")
        _ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=3", "-c:v", "libx264", "-pix_fmt",
                 "yuv420p", "-movflags", "+faststart", mute])
        r = qc.run(self._short(mute, "mute-short.mov", 300), expected_frames=30)
        rows = _rows(r)
        self.assertEqual(rows["frame_count"]["status"], qc.PASS)
        self.assertEqual(rows["decode"]["status"], qc.FAIL)
        self.assertIn("end: ", rows["decode"]["found"])  # so small a file can fail the middle too
        self.assertEqual(rows["complete"]["status"], qc.FAIL)
        self.assertIn("300 bytes", rows["complete"]["found"])
        self.assertEqual(r["status"], "fail")
        # with sound the file ends in sound: every frame is there and decodes
        r = qc.run(self._short(self.whole, "sound-short.mov", 100))
        rows = _rows(r)
        self.assertEqual((rows["frame_count"]["status"], rows["decode"]["status"]), (qc.PASS, qc.PASS))
        self.assertEqual(rows["complete"]["status"], qc.FAIL)
        self.assertEqual(r["status"], "fail")

    def test_a_variable_rate_mkv_warns_and_passes(self):
        mkv = os.path.join(self._tmp.name, "gap.mkv")
        _ffmpeg(["-filter_complex", "testsrc2=s=160x90:r=10:d=3,select='not(between(n,10,14))'[v]",
                 "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-fps_mode", "vfr", mkv])
        r = qc.run(mkv)
        row = _rows(r)["frame_count"]
        self.assertEqual((row["status"], row["found"]), (qc.WARN, "25 frames"))
        self.assertIn("--frames", row["note"])
        self.assertEqual(_rows(r)["complete"]["status"], qc.SKIP)
        self.assertEqual(r["status"], "pass")
        self.assertEqual(_rows(qc.run(mkv, expected_frames=25))["frame_count"]["status"], qc.PASS)
        self.assertEqual(_rows(qc.run(mkv, expected_frames=30))["frame_count"]["status"], qc.FAIL)

    def test_command_flags(self):
        def run(*args):
            return subprocess.run([sys.executable, str(WORKFLOW), "qc", *args], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True)
        p = run(self.whole, "--frames", "30", "--started", "1970-01-02T00:00:00Z")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"PASS\s+fresh")
        p = run(self.whole, "--frames", "31")
        self.assertEqual(p.returncode, 1)
        self.assertRegex(p.stdout, r"FAIL\s+frame_count\s+found 30 frames")
        p = run(self.cut)
        self.assertEqual(p.returncode, 1)
        self.assertRegex(p.stdout, r"FAIL\s+decode")
        p = run(self.whole, "--started", "yesterday")
        self.assertEqual(p.returncode, 1)
        self.assertIn("ISO 8601", p.stderr)

    def test_mcp_qc_takes_frames_and_started(self):
        from rpresolve.mcp import schema, server
        from rpresolve.mcp.registry import ToolContext
        tool = server.build_registry().get("qc")
        args = {"file": self.whole, "frames": 31, "started": "1970-01-02T00:00:00Z"}
        self.assertEqual(schema.validate(tool.input_schema, args), [])
        r = tool.handler(schema.with_defaults(tool.input_schema, args), ToolContext())
        rows = _rows(r)
        self.assertEqual(rows["frame_count"]["status"], qc.FAIL)
        self.assertEqual(rows["fresh"]["status"], qc.PASS)


class ParseWhen(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(qc.parse_when("1700000000.5"), 1700000000.5)
        self.assertEqual(qc.parse_when("1970-01-02T00:00:00Z"), 86400.0)
        self.assertEqual(qc.parse_when("1970-01-02T01:00:00+01:00"), 86400.0)
        self.assertIsInstance(qc.parse_when("2026-01-02 15:04:05"), float)  # local time

    def test_refuses_what_is_not_a_time(self):
        for bad in ("yesterday", "", "12:00", "inf", "nan"):
            with self.assertRaises(ValueError):
                qc.parse_when(bad)


if __name__ == "__main__":
    unittest.main()
