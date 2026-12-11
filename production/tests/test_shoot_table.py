"""
Hermetic tests for rpresolve.shoot_table and the shoot-table command.
Clips are made at test time with ffmpeg lavfi (a VFR clip, a silent clip, a
long clip, a normal one); exiftool is a stub script that returns fixed
tags, so the golden CSV is stable and no real footage is read. Tests that
need ffmpeg skip themselves when it is missing.

Run: python3 -m unittest production.tests.test_shoot_table -v
"""

import datetime
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import shoot_table  # noqa: E402

FFMPEG = os.environ.get("RPRESOLVE_FFMPEG") or shutil.which("ffmpeg")
FFPROBE = os.environ.get("RPRESOLVE_FFPROBE") or shutil.which("ffprobe")
WORKFLOW = HERE.parent / "resolve_workflow.py"
GOLDEN = HERE / "fixtures" / "shoot_table" / "golden.csv"

# Prints one JSON doc per non-option argument; the creation time and lens
# are fixed so the golden file does not move.
STUB_EXIFTOOL = """#!/bin/sh
printf '['
sep=''
for a in "$@"; do
  case "$a" in -*|LargeFileSupport=1) continue;; esac
  extra=''
  case "$a" in *_C002.braw) extra=',"Keys:OffspeedFrameTime":0.0416666679';; esac
  printf '%s{"SourceFile":"%s","QuickTime:CreateDate":"2026:10:16 10:00:00","ExifIFD:LensModel":"Test 24mm"%s}' "$sep" "$a" "$extra"
  sep=','
done
printf ']'
"""


def ff(*args):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-nostdin", *args], check=True)


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg and ffprobe")
class TestShootTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="shoot_table_")
        cls.dir = os.path.join(cls.tmp, "card")
        os.mkdir(cls.dir)
        cls.exiftool = os.path.join(cls.tmp, "exiftool")
        with open(cls.exiftool, "w") as f:
            f.write(STUB_EXIFTOOL)
        os.chmod(cls.exiftool, os.stat(cls.exiftool).st_mode | stat.S_IXUSR)
        cls.enc = ["-fflags", "+bitexact", "-metadata:s:v:0", "handler_name=OBS Video Handler", "-c:a", "pcm_s16le"]
        tone = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
        vid = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=2"]
        cls.p = {n: os.path.join(cls.dir, n) for n in
                 ("a_normal.mov", "b_silent.mov", "c_vfr.mov", "d_long.mov", "e_noaudio.mov", "f_derived.mov")}
        ff(*vid, *tone, "-shortest", *cls.enc, cls.p["a_normal.mov"])
        ff(*vid, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-shortest", *cls.enc, cls.p["b_silent.mov"])
        # VFR: drop every third frame, keep the timestamps (-fps_mode vfr)
        for flag in ("-fps_mode", "-vsync"):  # the first needs ffmpeg 5.1; CI's apt ffmpeg may be older
            try:
                ff(*vid, *tone, "-vf", "select='mod(n,3)'", flag, "vfr", *cls.enc, cls.p["c_vfr.mov"])
                break
            except subprocess.CalledProcessError:
                if flag == "-vsync":
                    raise
        # 701 s of 1 fps 16x16 video: long by duration alone, a second to encode
        ff("-f", "lavfi", "-i", "color=c=black:size=16x16:rate=1:duration=701", "-an",
           *cls.enc[:4], cls.p["d_long.mov"])
        ff(*vid, "-an", *cls.enc[:4], cls.p["e_noaudio.mov"])
        ff(*vid, *tone, "-shortest", "-c:a", "pcm_s16le", cls.p["f_derived.mov"])  # keeps the Lavf encoder tag

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def build(self, **kw):
        return shoot_table.build([self.dir], ffprobe=FFPROBE, exiftool=self.exiftool, ffmpeg=FFMPEG, **kw)

    def rows(self, **kw):
        rows, missing = self.build(**kw)
        self.assertEqual(missing, [])
        return {os.path.basename(r["file"]): r for r in rows}

    def test_columns_and_clean_row(self):
        r = self.rows()["a_normal.mov"]
        self.assertEqual(list(r), list(shoot_table.COLUMNS))
        self.assertEqual((r["camera"], r["fps"], r["size"], r["duration_s"]),
                         ("OBS (capture card)", "25", "64x48", "2.000"))
        self.assertEqual((r["local_start"], r["lens"], r["flags"]), ("2026-10-16T10:00:00", "Test 24mm", ""))
        self.assertTrue(r["audio_source"].startswith("embedded pcm_s16le 1ch"))

    def test_a_card_with_no_squeeze_record_is_flagged_and_a_record_fills_the_column(self):
        from rpresolve import squeeze
        card, record = self.dir + squeeze.CARD_SUFFIX, self.dir + squeeze.SUFFIX
        try:
            with open(card, "w") as f:
                f.write("{}")
            r = self.rows()["a_normal.mov"]
            self.assertIn("squeeze-unknown", r["flags"].split(";"))
            self.assertIn("squeeze unknown: no record, no file tag, no lens with contacts, no setting", r["note"])
            from unittest import mock  # a lens with contacts answers 1, and the note says where it came from
            with mock.patch.object(squeeze, "lens_answer", lambda path, exif=None: 1.0):
                r = self.rows()["a_normal.mov"]
            self.assertEqual((r["squeeze"], "squeeze-unknown" in r["flags"]), ("1", False))
            self.assertIn("squeeze 1: the header shows a lens with contacts", r["note"])
            with mock.patch.object(squeeze, "from_file", lambda path, ffprobe="ffprobe", exif=None: (1.5, "no lens")):
                r = self.rows()["a_normal.mov"]  # the owner's setting answered: the note says so
            self.assertEqual((r["squeeze"], "squeeze-unknown" in r["flags"]), ("1.5", False))
            self.assertIn("squeeze 1.5: no lens data, so the owner's no_lens_squeeze setting", r["note"])
            squeeze.write(self.dir, default=1, clips={"a_normal.mov": 1.5})
            rows = self.rows()
            self.assertEqual((rows["a_normal.mov"]["squeeze"], rows["e_noaudio.mov"]["squeeze"]), ("1.5", "1"))
            self.assertNotIn("squeeze-unknown", rows["a_normal.mov"]["flags"])
        finally:
            for p in (card, record):
                if os.path.exists(p):
                    os.remove(p)

    def test_flags(self):
        rows = self.rows()
        self.assertTrue({"weak-audio", "silent-audio"} <= set(rows["b_silent.mov"]["flags"].split(";")))
        self.assertIn("vfr", rows["c_vfr.mov"]["flags"].split(";"))
        self.assertEqual(rows["d_long.mov"]["flags"], "long-take;no-audio;no-audio-stream")
        self.assertEqual(rows["e_noaudio.mov"]["flags"], "no-audio;no-audio-stream")
        self.assertEqual(rows["e_noaudio.mov"]["audio_source"], "none")
        self.assertEqual(rows["f_derived.mov"]["flags"], "unexpected")

    def test_long_threshold_is_minutes(self):
        self.assertNotIn("long-take", self.rows(long_min=12)["d_long.mov"]["flags"])
        self.assertIn("long-take", self.rows(long_min=0.01)["a_normal.mov"]["flags"])

    def test_offset_by_camera(self):
        r = self.rows(offsets={"obs (capture card)": 90})
        self.assertEqual(r["a_normal.mov"]["local_start"], "2026-10-16T10:01:30")
        self.assertEqual(shoot_table.unknown_offsets(list(r.values()), {"GH7": 1}), ["GH7"])

    def test_mixed_clock_bases_need_no_offset(self):
        # The stub tags every file 10:00 UTC; the names hold a wall clock four hours behind it.
        card = os.path.join(self.tmp, "mixed")
        os.mkdir(card)
        vid = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=1", "-an", *self.enc[:4]]
        names = ("DJI_20261016060000_0001_D.MP4", "A001_10160600_C001.braw", "renamed.braw", "P1000001.MOV")
        for name in names:
            ff(*vid, "-f", "mov", os.path.join(card, name))
        rows, _ = shoot_table.build([card], ffprobe=FFPROBE, exiftool=self.exiftool, ffmpeg=FFMPEG)
        got = {os.path.basename(r["file"]): (r["local_start"], r["clock_base"]) for r in rows}
        self.assertEqual(got, {"DJI_20261016060000_0001_D.MP4": ("2026-10-16T06:00:00", "filename"),
                               "A001_10160600_C001.braw": ("2026-10-16T06:00:00", "filename"),
                               "renamed.braw": ("2026-10-16T10:00:00", "utc"),
                               "P1000001.MOV": ("2026-10-16T10:00:00", "tag")})
        renamed = next(r for r in rows if r["file"].endswith("renamed.braw"))
        self.assertIn("start is UTC", renamed["note"])

    def test_name_clock_shift(self):
        at = lambda *a: datetime.datetime(*a)
        self.assertEqual(shoot_table.name_clock_shift("DJI_20260520204844_0002_D.MP4", at(2026, 5, 21, 0, 48, 45)), -14400)
        self.assertEqual(shoot_table.name_clock_shift("A001_05201106_C003.braw", at(2026, 5, 20, 15, 6, 10)), -14400)
        self.assertEqual(shoot_table.name_clock_shift("A001_05201106_C003.mp4", at(2026, 5, 20, 15, 6, 10)), -14400)
        self.assertEqual(shoot_table.name_clock_shift("A001_12312330_C001.braw", at(2027, 1, 1, 3, 30, 20)), -14400)
        self.assertEqual(shoot_table.name_clock_shift("A001_01010030_C001.braw", at(2026, 12, 31, 23, 30, 20)), 3600)
        self.assertEqual(shoot_table.name_clock_shift("A001_02291200_C001.braw", at(2028, 2, 29, 17, 0, 0)), -18000)
        self.assertEqual(shoot_table.name_clock_shift("A001_05201106_C003.braw", at(2026, 5, 20, 16, 51, 0)), -20700)  # a quarter-hour zone
        self.assertIsNone(shoot_table.name_clock_shift("A001_05201106_C003.braw", at(2026, 1, 1, 0, 0, 0)))  # no zone explains it
        self.assertIsNone(shoot_table.name_clock_shift("A001_13991106_C003.braw", at(2026, 5, 20, 15, 0, 0)))  # not a date
        self.assertIsNone(shoot_table.name_clock_shift("P1000001.MOV", at(2026, 5, 20, 10, 39, 33)))

    def test_braw_rows_agree_with_detect(self):
        card = os.path.join(self.tmp, "braw")
        os.mkdir(card)
        vid = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=1", "-an", *self.enc[:4], "-f", "mov"]
        ff(*vid, os.path.join(card, "A001_10160600_C001.braw"))
        ff(*vid, os.path.join(card, "A001_10160601_C002.braw"))
        rows, _ = shoot_table.build([card], ffprobe=FFPROBE, exiftool=self.exiftool, ffmpeg=FFMPEG)
        plain, off = sorted(rows, key=lambda r: r["file"])
        self.assertEqual((plain["vfr"], plain["flags"], plain["duration_s"]), ("no", "", "1.000"))
        self.assertEqual((off["vfr"], off["flags"]), ("off-speed", "off-speed"))
        self.assertIn("off-speed: sensor 24 fps in a 25 fps container", off["note"])
        self.assertNotIn("conform", off["note"])
        self.assertEqual(off["audio_source"], "not measured (BRAW)")

    def test_golden_csv(self):
        rows, _ = self.build()
        text = re.sub(r"Lavf[\d.]+", "Lavf", shoot_table.format_csv(rows).replace(self.dir, "CARD"))
        if os.environ.get("UPDATE_GOLDEN"):
            GOLDEN.write_text(text, encoding="utf-8")
        self.assertEqual(text, GOLDEN.read_text(encoding="utf-8"))

    def test_command_exit_status_and_offset_typo(self):
        env = dict(os.environ, RPRESOLVE_FFPROBE=FFPROBE, RPRESOLVE_EXIFTOOL=self.exiftool,
                   RPRESOLVE_FFMPEG=FFMPEG)
        run = lambda *a: subprocess.run([sys.executable, str(WORKFLOW), "shoot-table", self.dir, *a],
                                        capture_output=True, text=True, env=env)
        ok = run()
        self.assertEqual(ok.returncode, 2, ok.stderr)  # flagged rows
        self.assertTrue(ok.stdout.startswith(",".join(shoot_table.COLUMNS)))
        bad = run("--offset", "GH7=3")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("names no camera", bad.stderr)
        self.assertEqual(run("--offset", "nonsense").returncode, 1)


try:
    import numpy  # noqa: F401
except ImportError:  # pragma: no cover
    numpy = None


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg missing")
@unittest.skipUnless(numpy, "needs numpy")
class TestCaptureAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="shoot_audit_")
        cls.exiftool = os.path.join(cls.tmp, "exiftool")
        with open(cls.exiftool, "w") as f:
            f.write(STUB_EXIFTOOL)
        os.chmod(cls.exiftool, os.stat(cls.exiftool).st_mode | stat.S_IXUSR)
        vid = lambda d: ["-f", "lavfi", "-i", f"color=c=black:size=16x16:rate=5:duration={d}"]
        aud = lambda e, d: ["-f", "lavfi", "-i", f"{e}:d={d}"]
        enc = ["-shortest", "-c:a", "pcm_s16le"]
        cls.dir = os.path.join(cls.tmp, "card")
        os.mkdir(cls.dir)
        P = cls.p = {n: os.path.join(cls.dir, n + ".mov") for n in
                     ("noaudio", "silent", "dead", "dualmono", "clipped", "tone3s")}
        ff(*vid(2), "-an", P["noaudio"])
        ff(*vid(2), *aud("anullsrc=r=48000:cl=mono", 2), *enc, P["silent"])
        # left a 0.3 amplitude tone, right dead silent
        ff(*vid(2), *aud("aevalsrc=0.3*sin(2*PI*440*t)|0:s=48000", 2), *enc, P["dead"])
        ff(*vid(2), *aud("aevalsrc=0.3*sin(2*PI*440*t)|0.3*sin(2*PI*440*t):s=48000", 2), *enc, P["dualmono"])
        ff(*vid(2), *aud("aevalsrc=2*sin(2*PI*440*t):s=48000", 2),
           *enc, P["clipped"])
        # 0.5 s loud tone, then 3 s of quiet noise (the room tone)
        ff(*vid(3.5), "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*300*t):s=48000:d=0.5",
           "-f", "lavfi", "-i", "anoisesrc=r=48000:a=0.001:d=3",
           "-filter_complex", "[1:a][2:a]concat=n=2:v=0:a=1[a]", "-map", "0:v", "-map", "[a]",
           "-shortest", "-c:a", "pcm_s16le", P["tone3s"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def rows(self, **kw):
        rows, _ = shoot_table.build([self.dir], ffprobe=FFPROBE, exiftool=self.exiftool, ffmpeg=FFMPEG, **kw)
        return {os.path.basename(r["file"])[:-4]: r for r in rows}

    def flags(self, name, **kw):
        return set(self.rows(**kw)[name]["flags"].split(";")) - {""}

    def test_no_audio_stream(self):
        r = self.rows()["noaudio"]
        self.assertIn("no-audio-stream", r["flags"])
        self.assertEqual((r["audio_streams"], r["audio_channels"], r["noise_floor_dbfs"]), (0, "", ""))

    def test_silent_audio(self):
        self.assertIn("silent-audio", self.flags("silent"))

    def test_dead_channel(self):
        r = self.rows()["dead"]
        self.assertEqual(r["dead_channel"], "2")
        self.assertNotIn("silent-audio", r["flags"])

    def test_dual_mono(self):
        r = self.rows()["dualmono"]
        self.assertEqual((r["dual_mono"], r["audio_channels"]), ("yes", 2))
        self.assertEqual(self.rows()["dead"]["dual_mono"], "no")

    def test_clipped_burst(self):
        r = self.rows()["clipped"]
        self.assertGreater(r["clip_runs"], 0)

    def test_room_tone(self):
        r = self.rows()["tone3s"]
        self.assertGreaterEqual(float(r["clean_tone_s"]), 2.9)
        self.assertNotIn("no-room-tone", r["flags"])
        self.assertIn("no-room-tone", self.flags("silent"))

    def test_audio_seconds_limits_the_window(self):
        # the first 0.4 s of tone3s is the loud tone only: no room tone in view
        r = self.rows(audio_seconds=0.4)["tone3s"]
        self.assertIn("no-room-tone", r["flags"])

    def test_audio_seconds_flag_reaches_the_command(self):
        env = dict(os.environ, RPRESOLVE_FFPROBE=FFPROBE, RPRESOLVE_EXIFTOOL=self.exiftool,
                   RPRESOLVE_FFMPEG=FFMPEG)
        out = subprocess.run([sys.executable, str(WORKFLOW), "shoot-table", self.dir,
                              "--audio-seconds", "0.4"], capture_output=True, text=True, env=env)
        line = [l for l in out.stdout.splitlines() if l.startswith(self.dir + "/tone3s")][0]
        self.assertIn("no-room-tone", line)

    def test_twenty_clip_card_is_fast(self):
        card = os.path.join(self.tmp, "card20")
        os.mkdir(card)
        for i in range(20):
            ff("-f", "lavfi", "-i", "color=c=black:size=16x16:rate=5:duration=5",
               "-f", "lavfi", "-i", f"sine=f={200 + i}:r=48000:d=5", "-shortest", "-c:a", "pcm_s16le",
               os.path.join(card, f"c{i:02d}.mov"))
        t = time.time()
        rows, _ = shoot_table.build([card], ffprobe=FFPROBE, exiftool=self.exiftool, ffmpeg=FFMPEG)
        self.assertEqual(len(rows), 20)
        self.assertLess(time.time() - t, 30)


class TestPure(unittest.TestCase):
    def test_parse_start(self):
        p = shoot_table.parse_start
        self.assertEqual(p("2026:10:16 10:00:00-04:00").isoformat(), "2026-10-16T10:00:00")
        self.assertEqual(p("2026-10-16T10:00:00.000000Z").isoformat(), "2026-10-16T10:00:00")
        self.assertIsNone(p("0000:00:00 00:00:00"))
        self.assertIsNone(p(""))


if __name__ == "__main__":
    unittest.main()
