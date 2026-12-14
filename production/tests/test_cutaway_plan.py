"""
Tests for cutaways: the manifest field and its checks (cutlist), the planner (cmd_cutaway_plan)
on synthetic word times, interchange naming them as not built, and the draft farm drawing them
on lavfi clips: the B-roll's picture on its frames, the talking clip's sound unbroken under it;
and trim-apply and reel plan refusing a manifest that carries them.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import cmd_cutaway_plan as cp, cutlist, drafts, interchange, methods  # noqa: E402
from rpresolve import reel, trimapply  # noqa: E402

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
FPS = 25
# Source words. Span 1 plays source 0-6 s at timeline 0-6, span 2 source 10-16 at timeline 6-12.
# Pauses of 0.25 s or more on the timeline, by their middle frame: 2.0 (50), 3.2 (80), 4.4 (110),
# the join 6.0 (150), 8.0 (200), 9.4 (235) and the tail 11.0 (275). The 0.2 s gap before "road"
# is no pause, and "outside" lies in no span.
WORDS = [("We", 0.5, 0.8), ("drove", 0.8, 1.1), ("north.", 1.1, 1.6), ("The", 2.4, 2.7),
         ("road", 2.9, 3.0), ("was", 3.4, 3.6), ("empty", 3.6, 4.2), ("and", 4.6, 4.8),
         ("cold.", 4.8, 5.4), ("outside", 7.0, 7.5), ("Then", 10.6, 10.9), ("we", 10.9, 11.1),
         ("stopped.", 11.1, 11.6), ("and", 12.4, 12.7), ("looked", 12.7, 13.2), ("up.", 13.6, 14.0)]
CUTS = [50, 80, 110, 150, 200, 235, 275]


def words_doc():
    return {"segments": [{"words": [{"word": " " + w, "start": a, "end": b} for w, a, b in WORDS]}]}


def manifest(src="/media/a.mov", words="/media/a.words.json"):
    return {"version": 2, "fps": FPS,
            "sources": [{"id": "a", "path": src, "sha256": "0" * 64, "words": words}],
            "clips": [{"name": "talk", "spans": [{"in": 0.0, "out": 6.0}, {"in": 10.0, "out": 16.0}]}]}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.broll = os.path.join(self.dir, "broll.mp4")
        Path(self.broll).write_bytes(b"x")

    def picks(self):
        return [{"path": self.broll, "in": 1.0, "out": 6.0, "at": 2.1},     # 1: placed 50-150
                {"path": self.broll, "in": 0.0, "out": 5.0, "at": 0.0},     # 2: in the first line
                {"path": self.broll, "in": 0.0, "out": 1.0, "at": 3.0},     # 3: under the hold
                {"path": self.broll, "in": 0.0, "out": 2.0, "at": 8.0},     # 4: 200 cannot end, 235 can
                {"path": self.broll + ".gone", "in": 0, "out": 3, "at": 8},  # 5: no file
                {"path": self.broll, "in": 0.0, "out": 1.6, "at": 8.0}]     # 6: no room left


class TestValidate(unittest.TestCase):
    def test_good_cutaways_pass_and_each_fault_is_refused(self):
        m = manifest()
        m["cutaways"] = [{"path": "/b.mov", "in": 1.0, "out": 3.0, "frame": 50},
                         {"path": "/b.mov", "in": 0.0, "out": 1.0, "frame": 100}]
        cutlist.validate_manifest(m)
        for bad, why in (
                ([{"path": "b.mov", "in": 0, "out": 1, "frame": 0}], "absolute"),
                ([{"path": "/b.mov", "in": 0, "out": 1, "frame": 0, "gain": 1}], "only"),
                ([{"path": "/b.mov", "in": 1, "out": 1, "frame": 0}], "0 <= in < out"),
                ([{"path": "/b.mov", "in": 0, "out": 0.01, "frame": 0}], "no whole frame"),
                ([{"path": "/b.mov", "in": 0, "out": 1, "frame": 1.5}], "whole number"),
                ([{"path": "/b.mov", "in": 0, "out": 2, "frame": 0},
                  {"path": "/b.mov", "in": 0, "out": 1, "frame": 40}], "before cutaway 1 ends"),
                ([{"path": "/b.mov", "in": 0, "out": 1, "frame": 280}], "run past the clip's 300"),
                ({"path": "/b.mov"}, "a list")):
            m["cutaways"] = bad
            with self.assertRaisesRegex(cutlist.CutlistError, why):
                cutlist.validate_manifest(m)
        m["cutaways"] = [{"path": "/b.mov", "in": 0, "out": 1, "frame": 0}]
        m["clips"].append({"name": "two", "spans": [{"in": 20, "out": 21}]})
        with self.assertRaisesRegex(cutlist.CutlistError, "one clip"):
            cutlist.validate_manifest(m)


class TestPlan(Tmp):
    def plan(self, picks, **kw):
        w =[{"start": a, "end": b, "word": t} for t, a, b in WORDS]
        return cp.plan(manifest(), lambda src: w, picks, **kw)

    def test_the_cut_points_are_the_middles_of_the_pauses_on_the_timeline(self):
        w = [{"start": a, "end": b, "word": t} for t, a, b in WORDS]
        tl, total = cp.timeline_words(manifest(), lambda src: w)
        self.assertEqual(total, 300)
        self.assertNotIn("outside", [x["word"] for x in tl])
        self.assertEqual(cp.cut_frames(tl, total, FPS, cp.PAUSE_S), CUTS)

    def test_each_pick_lands_in_pauses_or_is_refused_by_name(self):
        r = self.plan(self.picks())
        self.assertEqual([(c["frame"], c["frames"]) for c in r["placed"]], [(50, 100), (235, 40)])
        self.assertEqual(r["cutaways"][0], {"path": self.broll, "in": 1.0, "out": 5.0, "frame": 50})
        self.assertEqual(r["cutaways"][1]["out"], 1.6)
        self.assertEqual(r["placed"][0]["covers"], "The road was empty and cold.")
        self.assertEqual(r["placed"][1]["moved_s"], 1.4)
        self.assertEqual(r["first_line_end_s"], 1.6)
        why = {x["pick"]: x["reason"] for x in r["refused"]}
        self.assertEqual(sorted(why), [2, 3, 5, 6])
        self.assertIn("after the first line", why[2])
        self.assertIn("minimum hold", why[3])
        self.assertEqual(why[5], "file not found")
        self.assertIn("no pause to end on", why[6])
        self.assertIn("pick 6 (broll.mp4)", [x["name"] for x in r["refused"]])
        # no cut lands inside a word, and the first line is never covered
        tl, _ = cp.timeline_words(manifest(), lambda src: [{"start": a, "end": b, "word": t}
                                                           for t, a, b in WORDS])
        for c in r["placed"]:
            for f in (c["frame"], c["frame"] + c["frames"]):
                self.assertFalse(any(x["start"] < f / FPS < x["end"] for x in tl), f)
            self.assertGreaterEqual(c["frame"] / FPS, 1.6)
        m = manifest()
        m["cutaways"] = r["cutaways"]
        cutlist.validate_manifest(m)

    def test_the_hold_and_the_move_are_settings(self):
        pick = [{"path": self.broll, "in": 0.0, "out": 5.0, "at": 0.0}]
        self.assertEqual(self.plan(pick, max_move=1.9)["placed"], [])
        self.assertEqual(self.plan(pick)["placed"][0]["frame"], 50)
        short = [{"path": self.broll, "in": 0.0, "out": 1.2, "at": 3.2}]
        self.assertEqual(self.plan(short)["placed"], [])
        self.assertEqual(self.plan(short, min_hold=1.0)["placed"][0]["frames"], 30)


class TestCommand(Tmp):
    def setUp(self):
        super().setUp()
        self.words = os.path.join(self.dir, "a.words.json")
        Path(self.words).write_text(json.dumps(words_doc()))
        self.man = os.path.join(self.dir, "in", "manifest.json")
        os.makedirs(os.path.dirname(self.man))
        Path(self.man).write_text(json.dumps(manifest(words=self.words)))
        self.picks_path = os.path.join(self.dir, "picks.json")
        Path(self.picks_path).write_text(json.dumps(self.picks()))

    def run_cmd(self, out, *extra):
        p = argparse.ArgumentParser()
        cp.add_arguments(p)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cp.run(p.parse_args([self.man, self.picks_path, "--out", out, *extra]))
        return code, buf.getvalue()

    def test_it_writes_a_plan_the_draft_farm_reads_and_exits_1_on_a_refusal(self):
        out = os.path.join(self.dir, "plan")
        code, text = self.run_cmd(out)
        self.assertEqual(code, 1)
        self.assertIn("REFUSED pick 3 (broll.mp4)", text)
        self.assertIn("2 placed, 4 refused", text)
        plan = drafts.load_plan(out)
        self.assertEqual(len(plan["manifest"]["cutaways"]), 2)
        self.assertEqual((plan["method"]["fps"], plan["method"]["aspect"]), (FPS, "16:9"))
        self.assertEqual(len(plan["method"]["slots"]), 2)
        report = json.loads(Path(out, "cutaways.json").read_text())
        self.assertEqual([r["pick"] for r in report["refused"]], [2, 3, 5, 6])
        self.assertEqual(methods.validate(plan["method"]), [])

    def test_outputs_in_a_git_tree_or_over_the_input_are_refused(self):
        repo = os.path.join(self.dir, "repo")
        os.makedirs(os.path.join(repo, ".git"))
        self.assertEqual(self.run_cmd(os.path.join(repo, "plan"))[0], 2)
        before = Path(self.man).read_text()
        code, text = self.run_cmd(os.path.dirname(self.man))
        self.assertEqual(code, 2)
        self.assertIn("never written over", text)
        self.assertEqual(Path(self.man).read_text(), before)


class TestTrimGuard(unittest.TestCase):
    """A tool that moves the spans would leave each cutaway on other words: it refuses, and
    says to trim without them and plan again."""

    def test_trim_apply_and_reel_plan_refuse_a_manifest_with_cutaways(self):
        m = manifest()
        self.assertEqual(trimapply.apply(m, [], [])[0]["clips"], m["clips"])  # none: no refusal
        m["cutaways"] = [{"path": "/b.mov", "in": 0, "out": 2, "frame": 50}]
        with self.assertRaisesRegex(cutlist.CutlistError, "1 cutaway.*trim-apply moves the spans.*"
                                    "run cutaway-plan again"):
            trimapply.apply(m, [], [])
        with self.assertRaisesRegex(cutlist.CutlistError, "reel plan moves the spans"):
            reel.plan(m, "/song.m4a", {"beats_s": [0.5], "tempo": 120}, "/out")
        self.assertEqual(len(m["cutaways"]), 1)  # nothing dropped or shifted


class TestInterchange(unittest.TestCase):
    def test_cutaways_are_a_warning_not_a_silent_drop(self):
        m = manifest()
        m["cutaways"] = [{"path": "/b.mov", "in": 0, "out": 1, "frame": 60}]
        tl = interchange.timeline(m)
        self.assertIn("cutaways: not built by interchange", tl["warnings"])
        del m["cutaways"]
        self.assertNotIn("cutaways: not built by interchange", interchange.timeline(m)["warnings"])


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class TestDraft(Tmp):
    def lavfi(self, path, video, audio, secs):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{video}:s=320x180:r={FPS}:d={secs}",
                        "-f", "lavfi", "-i", audio, "-t", str(secs), "-pix_fmt", "yuv420p",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", path], check=True)

    def test_the_broll_covers_its_frames_and_the_talking_sound_plays_on_under_it(self):
        talk = os.path.join(self.dir, "talk.mp4")
        self.lavfi(talk, "color=c=0x202020", "sine=f=440:r=48000", 17)  # about -18 dBFS
        self.lavfi(self.broll, "color=c=white", "anoisesrc=r=48000:a=0.9", 4)
        plan_dir = os.path.join(self.dir, "plan")
        os.makedirs(plan_dir)
        m = manifest(src=talk)
        m["cutaways"] = [{"path": self.broll, "in": 0.5, "out": 2.5, "frame": 50},
                         {"path": self.broll, "in": 1.0, "out": 2.6, "frame": 235}]
        Path(plan_dir, "manifest.json").write_text(json.dumps(m))
        Path(plan_dir, "method.json").write_text(json.dumps(cp.plain_method(m, "16:9")))
        doc = drafts.build([plan_dir], os.path.join(self.dir, "out"), hw=False, lanes=2)
        d = doc["drafts"][0]
        self.assertEqual([(c["frame"], c["frames"]) for c in d["cutaways"]], [(50, 50), (235, 40)])
        notes = " | ".join(d["notes"])
        self.assertIn("cutaway 1: broll.mp4 0.5-2.5 s over frames 50 to 99, picture only", notes)
        self.assertIn("camera sound kept", notes)
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", d["file"], "-vf", "scale=8:8,format=gray",
                            "-f", "rawvideo", "-"], capture_output=True, check=True)
        luma = [sum(r.stdout[i:i + 64]) / 64 for i in range(0, len(r.stdout), 64)]
        self.assertEqual(len(luma), 300)
        self.assertEqual([i for i, y in enumerate(luma) if y > 200], list(range(50, 100)) + list(range(235, 275)))
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", d["file"], "-af",
                            "asetnsamples=n=4800,astats=metadata=1:reset=1,"
                            "ametadata=print:key=lavfi.astats.Overall.Peak_level:file=-", "-f", "null", "-"],
                           capture_output=True, text=True, check=True)
        peaks = [float(x.split("=")[1]) for x in r.stdout.split() if "Peak_level=" in x]
        self.assertGreaterEqual(len(peaks), 120)  # tenths of a second; AAC may add a partial one
        self.assertLess(max(peaks), -12, "the B-roll's noise reached the draft")
        self.assertGreater(min(peaks[1:119]), max(peaks) - 3, "the talking clip's tone broke off")


if __name__ == "__main__":
    unittest.main()
