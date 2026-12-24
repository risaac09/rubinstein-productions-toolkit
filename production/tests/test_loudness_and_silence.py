"""
Tests for R-02 (audio safety: loudness.py, drafts.py, sfx.py, resolve21.py, vertcut_cut.py),
R-06 (editorial silence protection: trimreview.py profiles & story:hold-silence markers,
fairlight-template-spec.md, sound-spotting-template.md), and R-10 (sync primary-source
citations in cue-marker-sync.md).

All media and temporary files live strictly inside tempfile.TemporaryDirectory().
"""

import argparse
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import resolve_workflow  # noqa: E402
from rpresolve import cutlist, drafts, loudness, resolve21, sfx, trimreview as tr, workflows  # noqa: E402

FFMPEG = os.environ.get("RPRESOLVE_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = os.environ.get("RPRESOLVE_FFPROBE") or shutil.which("ffprobe") or "ffprobe"
HAS_FFMPEG = bool(shutil.which(FFMPEG) or os.access(FFMPEG, os.X_OK))
CUT = ROOT / "tools" / "vertcut" / "lib" / "vertcut_cut.py"

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def load_vertcut():
    spec = importlib.util.spec_from_file_location("vertcut_cut", CUT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def env_of(pieces, hop=cutlist.HOP_S):
    env, t = [], 0.0
    for secs, db in pieces:
        for _ in range(int(round(secs / hop))):
            env.append((round(t, 3), db))
            t += hop
    return env


def probe_audio_stream(path):
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name,sample_rate,channels,bits_per_sample",
         "-of", "json", path],
        capture_output=True, text=True, check=True,
    )
    return json.loads(r.stdout)["streams"][0]


class TestLoudnessHelpers(unittest.TestCase):
    def test_true_peak_limiter_filter_disables_autogain_and_oversamples(self):
        flt = loudness.true_peak_limiter_filter(ceiling_db=-1.5)
        self.assertEqual(
            flt,
            "aresample=192000,alimiter=limit=0.841395:level=disabled,aresample=48000",
        )
        self.assertIn("level=disabled", flt)

    def test_will_linear_fallback_and_is_dynamic_fallback(self):
        clean = {
            "input_i": "-20.0",
            "input_tp": "-8.0",
            "input_lra": "6.0",
            "input_thresh": "-30.0",
            "target_offset": "0.1",
        }
        fb, reason = loudness.will_linear_fallback(clean, target_i=-16.0, target_tp=-1.5, target_lra=11.0)
        self.assertFalse(fb)
        self.assertIsNone(reason)

        hot_peak = dict(clean, input_i="-24.0", input_tp="-5.0")
        fb, reason = loudness.will_linear_fallback(hot_peak, target_i=-14.0, target_tp=-1.5, target_lra=11.0)
        self.assertTrue(fb)
        self.assertIn("true peak", reason)

        wide_lra = dict(clean, input_lra="15.0")
        fb, reason = loudness.will_linear_fallback(wide_lra, target_i=-16.0, target_tp=-1.5, target_lra=11.0)
        self.assertTrue(fb)
        self.assertIn("LRA", reason)

        self.assertFalse(loudness.is_dynamic_fallback({"normalization_type": "linear"}))
        self.assertTrue(loudness.is_dynamic_fallback({"normalization_type": "dynamic"}))

    def test_two_pass_loudnorm_filter_includes_linear_and_resample(self):
        measured = {
            "input_i": "-20.0",
            "input_tp": "-8.0",
            "input_lra": "5.0",
            "input_thresh": "-30.0",
            "target_offset": "0.2",
        }
        flt = loudness.two_pass_loudnorm_filter(measured, target_i=-16.0, target_tp=-1.5, target_lra=11.0)
        self.assertIn("linear=true", flt)
        self.assertTrue(flt.endswith(",aresample=48000"))

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
    def test_true_peak_limiter_does_not_boost_quiet_signal_and_caps_hot_signal(self):
        with tempfile.TemporaryDirectory() as td:
            quiet_in = os.path.join(td, "quiet.wav")
            quiet_out = os.path.join(td, "quiet_lim.wav")
            hot_in = os.path.join(td, "hot.wav")
            hot_out = os.path.join(td, "hot_lim.wav")
            # Quiet -20 dBFS sine (amplitude 0.1)
            subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
                            "-af", "volume=-20dB", "-ac", "2", "-c:a", "pcm_s24le", quiet_in], check=True)
            # Hot 0 dBFS sine
            subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
                            "-ac", "2", "-c:a", "pcm_s24le", hot_in], check=True)
            flt = loudness.true_peak_limiter_filter(ceiling_db=-1.5)
            subprocess.run([FFMPEG, "-v", "error", "-y", "-i", quiet_in, "-af", flt,
                            "-c:a", "pcm_s24le", quiet_out], check=True)
            subprocess.run([FFMPEG, "-v", "error", "-y", "-i", hot_in, "-af", flt,
                            "-c:a", "pcm_s24le", hot_out], check=True)

            q_before = loudness.measure_loudnorm(quiet_in, ffmpeg=FFMPEG)
            q_after = loudness.measure_loudnorm(quiet_out, ffmpeg=FFMPEG)
            # Without level=disabled, FFmpeg's alimiter would add +1.5 to +1.94 dB makeup gain.
            self.assertAlmostEqual(float(q_after["input_i"]), float(q_before["input_i"]), delta=0.15)

            h_after = loudness.measure_loudnorm(hot_out, ffmpeg=FFMPEG)
            self.assertLessEqual(float(h_after["input_tp"]), -1.35)


class TestSfxAndDraftsAudioSafety(unittest.TestCase):
    def test_sfx_entries_optional_gain_db_validation(self):
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "hit.wav")
            Path(wav).write_bytes(b"")
            # Backward-compatible {path, frame}
            ok_legacy = sfx.entries({"sfx": [{"path": wav, "frame": 0}]}, total=10)
            self.assertEqual(sfx.gain_db_of(ok_legacy[0]), 0.0)
            # Optional gain_db
            ok_gain = sfx.entries({"sfx": [{"path": wav, "frame": 2, "gain_db": -6.5}]}, total=10)
            self.assertEqual(sfx.gain_db_of(ok_gain[0]), -6.5)
            for bad_gain in (True, "loud", float("nan"), -61.0, 25.0):
                with self.subTest(bad_gain=bad_gain):
                    with self.assertRaises(sfx.SfxError):
                        sfx.entries({"sfx": [{"path": wav, "frame": 0, "gain_db": bad_gain}]}, total=10)

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
    def test_sfx_make_and_camera_sound_write_24bit_pcm(self):
        with tempfile.TemporaryDirectory() as td:
            made = sfx.make(os.path.join(td, "sfx"))
            for kind, info in made.items():
                st = probe_audio_stream(info["path"])
                self.assertEqual(st["codec_name"], "pcm_s24le", kind)
                self.assertEqual(st["sample_rate"], "48000", kind)
                self.assertEqual(st["channels"], 2, kind)

            # camera_sound writes 24-bit PCM WAV
            src = os.path.join(td, "cam.mp4")
            subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "color=c=black:s=320x180:r=24:d=2",
                            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", src], check=True)
            cam_wav = os.path.join(td, "cam.wav")
            drafts.camera_sound([{"seconds": 1.0, "audio": (src, 0.2, 1.0)}], cam_wav)
            st = probe_audio_stream(cam_wav)
            self.assertEqual(st["codec_name"], "pcm_s24le")

            # finish applies gain_db cleanly on real audio
            vid = os.path.join(td, "v.mp4")
            subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "color=c=black:s=320x180:r=24:d=2",
                            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", vid], check=True)
            out_0 = os.path.join(td, "out0.mp4")
            out_m12 = os.path.join(td, "outm12.mp4")
            drafts.finish(vid, out_0, (320, 180), 24, 48, [],
                          [{"path": made["hit"]["path"], "frame": 12, "gain_db": 0.0}], False)
            drafts.finish(vid, out_m12, (320, 180), 24, 48, [],
                          [{"path": made["hit"]["path"], "frame": 12, "gain_db": -12.0}], False)
            pk0 = drafts.max_volume(out_0)
            pk12 = drafts.max_volume(out_m12)
            self.assertIsNotNone(pk0)
            self.assertIsNotNone(pk12)
            self.assertGreater(pk0 - pk12, 9.0)


class TestResolve21NormalizeSafety(unittest.TestCase):
    def test_true_peak_validation_and_plan_sha_parity(self):
        clip = rf.Clip("A001.MOV", "c1", {"File Path": "/tmp/A001.MOV", "FPS": "24"})
        a_item = rf.Item("A001.MOV", 86400, 86448, clip, source=(0, 48))
        a_item.AnalyzeAudioLevels = lambda mode: {"Integrated": -14.0, "TruePeak": -2.0}
        tl = rf.Timeline("Cut [auto]", "tl-1", 24.0, 86400, 86448, {"video": [[]], "audio": [[a_item]]})
        tl.GetNormalizeAudioModes = lambda: ["ITU-R BS.1770-4", "True Peak"]
        tl.NormalizeAudioLevel = lambda items, opts=None: True
        proj = rf.Project(timelines=[tl], current=tl)
        res = rf.Resolve(proj)

        with self.assertRaisesRegex(workflows.Refused, "true_peak"):
            resolve21.normalize_audio(res, proj.GetName(), "Cut [auto]", true_peak=1.0)
        with self.assertRaisesRegex(workflows.Refused, "true_peak"):
            resolve21.normalize_audio(res, proj.GetName(), "Cut [auto]", true_peak=True)

        dry_a = resolve21.normalize_audio(res, proj.GetName(), "Cut [auto]", true_peak=-1.5)
        dry_b = resolve21.normalize_audio(res, proj.GetName(), "Cut [auto]", true_peak=-2.0)
        self.assertNotIn("truePeak", dry_a["options"])
        self.assertEqual(dry_a["true_peak_ceiling_dbtp"], -1.5)
        self.assertNotEqual(dry_a["plan_sha"], dry_b["plan_sha"])


@unittest.skipUnless(HAVE_PIL, "Pillow missing")  # its own line: the 3.9 CI job has ffmpeg and no Pillow
@unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
class TestVertcutTwoPassAndSafeDefault(unittest.TestCase):
    def test_dry_run_skips_pass1_and_dynamic_fallback_warns_on_stderr(self):
        v = load_vertcut()
        self.assertEqual(v.CAPTION_BOTTOM, 1240)
        with tempfile.TemporaryDirectory() as td:
            # High-crest-factor audio: mostly -35 dBFS tone with a loud 0 dBFS transient burst,
            # so raising Integrated to -14 LUFS exceeds -1.5 dBTP and forces dynamic fallback.
            src = os.path.join(td, "crest.mp4")
            subprocess.run([
                FFMPEG, "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=4",
                "-f", "lavfi", "-i",
                "aevalsrc='if(between(t,1.5,1.6),0.95*sin(2*PI*1000*t),0.015*sin(2*PI*440*t))':d=4:s=48000",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-b:a", "192k", "-shortest", src,
            ], check=True)
            tsv = os.path.join(td, "clips.tsv")
            Path(tsv).write_text("1\t0.0\t3.8\tcrest clip\n")
            out_dry = os.path.join(td, "out-dry")
            out_real = os.path.join(td, "out-real")

            # 1. --dry-run must NEVER run loudness.measure_loudnorm
            argv_dry = ["vertcut cut", src, tsv, "-o", out_dry, "--no-captions",
                        "--draft-names", "--two-pass", "--dry-run"]
            with mock.patch.object(sys, "argv", argv_dry), \
                    mock.patch.object(v.loudness, "measure_loudnorm", side_effect=AssertionError("pass 1 ran in dry-run")):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    v.main()

            # 2. --two-pass on a real encode measures first and emits explicit stderr WARN on dynamic fallback
            r = subprocess.run([
                sys.executable, str(CUT), src, tsv, "-o", out_real, "--no-captions",
                "--draft-names", "--two-pass", "--lufs", "-14", "--tp", "-1.5", "--preset", "ultrafast",
            ], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("WARN clip 1: loudnorm", r.stderr)
            self.assertIn("dynamic mode", r.stderr)
            out_mp4 = os.path.join(out_real, "1-crest-clip.mp4")
            st = probe_audio_stream(out_mp4)
            self.assertEqual(st["sample_rate"], "48000")


class TestEditorialSilenceProtection(unittest.TestCase):
    # Speech (0-2), 3.0 s pause (2-5), speech (5-7), 5.0 s pause (7-12),
    # speech (12-14), 6.5 s pause (14-20.5), speech (20.5-22), 13.0 s pause (22-35), speech (35-37)
    PIECES = [
        (2.0, -20.0), (3.0, -90.0),
        (2.0, -20.0), (5.0, -90.0),
        (2.0, -20.0), (6.5, -90.0),
        (1.5, -20.0), (13.0, -90.0),
        (2.0, -20.0),
    ]

    def test_facilitated_doc_protects_co_regulatory_silences_under_6s(self):
        env = env_of(self.PIECES)
        # Legacy default (profile=None) surfaces all four pauses
        default_rows, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env)
        default_silences = [r for r in default_rows if r["kind"] == tr.SILENCE]
        self.assertEqual(len(default_silences), 4)

        # social_reel matches the tighter thresholds
        reel_rows, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env, profile="social_reel")
        reel_silences = [r for r in reel_rows if r["kind"] == tr.SILENCE]
        self.assertEqual([(r["start"], r["end"], r["suggestion"]) for r in reel_silences],
                         [(r["start"], r["end"], r["suggestion"]) for r in default_silences])

        # facilitated_doc skips the 3.0 s and 5.0 s pauses (< 6.0 s), keeps 6.5 s as keep,
        # and only flags the 13.0 s dead-air gap as cut-candidate.
        doc_rows, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env, profile="facilitated_doc")
        doc_silences = [r for r in doc_rows if r["kind"] == tr.SILENCE]
        self.assertEqual(len(doc_silences), 2)
        self.assertAlmostEqual(doc_silences[0]["start"], 14.0, delta=0.05)
        self.assertEqual(doc_silences[0]["suggestion"], tr.KEEP)
        self.assertAlmostEqual(doc_silences[1]["start"], 22.0, delta=0.05)
        self.assertEqual(doc_silences[1]["suggestion"], tr.CUT)

        with self.assertRaises(ValueError):
            tr.review_range("/x.wav", None, 0.0, 37.0, env=env, profile="nonexistent")

    def test_story_hold_silence_markers_and_spans_protect_pauses(self):
        env = env_of(self.PIECES)
        # Direct hold_spans protects 2-5 s
        rows, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env, hold_spans=[(3.0, 4.0)])
        starts = [r["start"] for r in rows if r["kind"] == tr.SILENCE]
        self.assertNotIn(2.0, starts)
        self.assertIn(7.0, starts)

        # Marker dicts (including point marker, frame-based marker, and non-hold marker)
        markers = [
            {"name": "story:hold-silence", "start": 3.5, "end": 3.5},               # point inside 2-5 s
            {"name": "story:hold-silence: breath", "frame": 200, "duration_frames": 25, "fps": 25},  # 8-9 s inside 7-12 s
            {"name": "story:hook", "start": 15.0, "end": 18.0},                     # NOT hold-silence!
            {"name": "snd:sting hit", "start": 25.0, "end": 26.0},                  # NOT hold-silence!
        ]
        rows2, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env, markers=markers)
        starts2 = [r["start"] for r in rows2 if r["kind"] == tr.SILENCE]
        self.assertEqual(starts2, [14.0, 22.0])

        # markers.tsv file (cue-marker-sync.md format)
        with tempfile.TemporaryDirectory() as td:
            mpath = os.path.join(td, "markers.tsv")
            Path(mpath).write_text(
                "frame\ttimecode\tduration_frames\tname\tcolour\tnote\tfps\n"
                "50\t00:00:02:00\t75\tstory:hold-silence: grief pause\tBlue\tkeep\t25\n"
                "350\t00:00:14:00\t10\tstory:beat\tGreen\tturn\t25\n"
                "550\t00:00:22:00\t300\tstory:hold-silence\tBlue\tkeep\t25\n",
                encoding="utf-8",
            )
            rows3, _ = tr.review_range("/x.wav", None, 0.0, 37.0, env=env, markers=mpath)
            starts3 = [r["start"] for r in rows3 if r["kind"] == tr.SILENCE]
            self.assertEqual(starts3, [7.0, 14.0])

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
    def test_cli_profile_and_markers_integration(self):
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "doc.wav")
            # 1 s tone, 3 s silence (1-4 s), 1 s tone (4-5 s), 7 s silence (5-12 s), 1 s tone (12-13 s)
            subprocess.run([
                FFMPEG, "-v", "error", "-y",
                "-f", "lavfi", "-i",
                "aevalsrc='if(between(t,1,4)+between(t,5,12),0,0.4*sin(2*PI*300*t))':d=13:s=16000",
                "-c:a", "pcm_s16le", wav,
            ], check=True)
            mpath = os.path.join(td, "markers.tsv")
            Path(mpath).write_text(
                "frame\ttimecode\tduration_frames\tname\tcolour\tnote\tfps\n"
                "150\t00:00:06:00\t50\tstory:hold-silence\tBlue\tkeep\t25\n",
                encoding="utf-8",
            )
            # Default profile finds both 3 s and 7 s silences
            ns_default = argparse.Namespace(
                input=wav, words=None, out=None, silence_db="-45",
                min_silence=None, tighten=None, cut=None,
                soft_fillers=False, no_audio=False, profile=None, markers=None,
            )
            out1 = io.StringIO()
            with redirect_stdout(out1), redirect_stderr(io.StringIO()):
                self.assertEqual(resolve_workflow.cmd_trim_review(ns_default), 0)
            self.assertEqual(len(out1.getvalue().splitlines()) - 1, 2)

            # facilitated_doc skips the 3 s pause, leaving only the 7 s pause
            ns_doc = argparse.Namespace(**{**vars(ns_default), "profile": "facilitated_doc"})
            out2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(io.StringIO()):
                self.assertEqual(resolve_workflow.cmd_trim_review(ns_doc), 0)
            lines2 = out2.getvalue().splitlines()[1:]
            self.assertEqual(len(lines2), 1)
            self.assertEqual(lines2[0].split("\t")[5], tr.KEEP)

            # Adding --hold-markers with story:hold-silence overlapping 6-8 s protects the 7 s pause too
            ns_hold = argparse.Namespace(**{**vars(ns_doc), "markers": mpath})
            out3 = io.StringIO()
            with redirect_stdout(out3), redirect_stderr(io.StringIO()):
                self.assertEqual(resolve_workflow.cmd_trim_review(ns_hold), 0)
            self.assertEqual(len(out3.getvalue().splitlines()) - 1, 0)


class TestDocsAndSyncCitations(unittest.TestCase):
    def test_cue_marker_sync_has_primary_source_citations_and_no_caveat(self):
        text = (ROOT / "production" / "cue-marker-sync.md").read_text(encoding="utf-8")
        self.assertNotIn("not yet read at source", text.lower())
        for needle in ("ITU-R BT.1359-1", "+45 ms", "-125 ms", "+90 ms", "-185 ms",
                       "EBU R37", "+5 ms", "-15 ms", "+40 ms", "-60 ms",
                       "ATSC IS-191", "+15 ms", "-45 ms"):
            self.assertIn(needle, text)

    def test_fairlight_and_spotting_specs_follow_voice_rules_and_architecture(self):
        fairlight = (ROOT / "production" / "fairlight-template-spec.md").read_text(encoding="utf-8")
        spotting = (ROOT / "production" / "sound-spotting-template.md").read_text(encoding="utf-8")
        for name, text in (("fairlight-template-spec.md", fairlight),
                           ("sound-spotting-template.md", spotting)):
            self.assertNotIn("\u2014", text, f"{name} must not contain em-dashes")
        for needle in ("A1", "A4", "A5", "A6", "A7", "A8", "A10", "A11", "A12",
                       "FlexBus", "DX", "AMB", "SFX", "MX", "M&E", "PrintMaster",
                       "-1.5 dBTP", "BS.1770-5", "Voice Isolation", "mixbuild"):
            self.assertIn(needle, fairlight)
        for needle in ("story:hold-silence", "ear_check", "Sonic Arc", "facilitated_doc", "-1.5 dBTP"):
            self.assertIn(needle, spotting)


if __name__ == "__main__":
    unittest.main()
