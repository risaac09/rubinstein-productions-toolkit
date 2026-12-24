"""
Tests for rpresolve.overlays and rpresolve.sfx, and for the draft farm drawing them: a flash
PNG is white at the frame's size, a title writes one card per piece with the background
flipping, manifests with a bad entry are refused, the four effect sounds are made at their
lengths, and in a draft the flash lands on its frame and the sound on its own.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import copy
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

from rpresolve import drafts, methods, overlays, sfx  # noqa: E402

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
try:
    from PIL import Image
except ImportError:  # the stdlib-only 3.9 CI job
    Image = None
needs = unittest.skipUnless(FFMPEG, "needs ffmpeg")
needs_pil = unittest.skipIf(Image is None, "Pillow not installed")

METHOD = {
    "edit_method": 1, "id": "test-overlays", "name": "Test overlays", "summary": "two slots",
    "fits": ["outdoor"], "aspect": "16:9", "fps": 24, "length_s": 2.0, "bpm": None, "look": None,
    "rules": {"reuse": False, "min_shot_s": 0.2, "snap_to_beat": False, "end": None},
    "slots": [
        {"role": "establishing", "seconds": 1.0, "query": "wide", "move": "static", "speed": 1.0,
         "transition_out": {"type": "cut", "frames": 0}, "effect": None, "scale": None, "text": None},
        {"role": "closer", "seconds": 1.0, "query": "end", "move": "static", "speed": 1.0,
         "transition_out": {"type": "cut", "frames": 0}, "effect": None, "scale": None, "text": None}]}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)


class TestEntries(Tmp):
    def test_good_entries_pass_and_bad_ones_are_refused(self):
        png = os.path.join(self.dir, "a.png")
        open(png, "wb").close()
        self.assertEqual(overlays.entries({}), [])
        good = [{"path": png, "frame": 3, "frames": 2}]
        self.assertEqual(overlays.entries({"overlays": good}, total=5), good)
        for bad, why in (([{"path": "a.png", "frame": 0, "frames": 1}], "absolute"),
                         ([{"path": png, "frame": -1, "frames": 1}], "whole number"),
                         ([{"path": png, "frame": 0, "frames": 0}], "whole number"),
                         ([{"path": png, "frame": 0, "frames": 1, "x": 1}], "only"),
                         ([{"path": png + "x", "frame": 0, "frames": 1}], "not found"),
                         ([{"path": png, "frame": 4, "frames": 2}], "run past")):
            with self.assertRaisesRegex(overlays.OverlayError, why):
                overlays.entries({"overlays": bad}, total=5)
        self.assertEqual(sfx.entries({"sfx": [{"path": png, "frame": 4}]}, total=5)[0]["frame"], 4)
        for bad, why in (([{"path": png, "frame": 5}], "past"), ([{"path": png, "frame": True}], "whole"),
                         ("x", "list")):
            with self.assertRaisesRegex(sfx.SfxError, why):
                sfx.entries({"sfx": bad}, total=5)


@needs
class TestMake(Tmp):
    def test_the_four_sounds_are_made_at_their_lengths(self):
        made = sfx.make(self.dir)
        self.assertEqual(sorted(made), ["click", "hit", "riser", "whoosh"])
        for kind, d in made.items():
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=channels,sample_rate:format=duration",
                                "-of", "json", d["path"]], capture_output=True, text=True, check=True)
            j = json.loads(r.stdout)
            self.assertAlmostEqual(float(j["format"]["duration"]), sfx.KINDS[kind][0], delta=0.01)
            self.assertEqual((j["streams"][0]["channels"], j["streams"][0]["sample_rate"]), (2, "48000"))
            self.assertLessEqual(d["peak_s"], d["seconds"])

    def test_flash_is_white_at_the_size(self):
        p = overlays.flash(os.path.join(self.dir, "f.png"), 90, 160)
        if Image:
            im = Image.open(p).convert("RGB")
            self.assertEqual(im.size, (90, 160))
            self.assertEqual(im.getpixel((45, 80)), (255, 255, 255))


@needs_pil
class TestTitle(Tmp):
    def test_one_card_per_piece_and_the_background_flips(self):
        paths = overlays.title(self.dir, ["2", "20", "2026"], 180, 320, sub=["", "", "IN 100"],
                               height=0.15, flip=True)
        self.assertEqual([os.path.basename(p) for p in paths], ["title-01.png", "title-02.png", "title-03.png"])
        corners = [Image.open(p).convert("RGB").getpixel((2, 2)) for p in paths]
        self.assertEqual(corners, [(255, 255, 255), (0, 0, 0), (255, 255, 255)])
        # the text is drawn in the other colour somewhere in the middle band
        im = Image.open(paths[2]).convert("L").crop((0, 100, 180, 200))
        self.assertLess(im.getextrema()[0], 60)

    def test_clear_cards_keep_alpha_and_bad_heights_are_refused(self):
        p = overlays.title(self.dir, ["GO"], 120, 200)[0]
        self.assertEqual(Image.open(p).getpixel((1, 1))[3], 0)
        with self.assertRaisesRegex(overlays.OverlayError, "height"):
            overlays.title(self.dir, ["GO"], 120, 200, height=0.9)


@needs
class TestDraft(Tmp):
    def test_the_flash_lands_on_its_frame_and_the_sound_on_its_own(self):
        src = os.path.join(self.dir, "src.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202020:s=640x360:r=24:d=4",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", src], check=True)
        m = copy.deepcopy(METHOD)
        fills = [{"source_path": src, "in": 0.5, "out": 1.5}, {"source_path": src, "in": 2.0, "out": 3.0}]
        man = methods.to_manifest(m, fills)
        snd = sfx.make(os.path.join(self.dir, "sfx"))["hit"]["path"]
        man["overlays"] = [{"path": overlays.flash(os.path.join(self.dir, "f.png"), 640, 360),
                            "frame": 24, "frames": 2}]
        man["sfx"] = [{"path": snd, "frame": 24}]
        d = os.path.join(self.dir, "plans", "p")
        os.makedirs(d)
        for name, doc in (("method.json", m), ("manifest.json", man)):
            with open(os.path.join(d, name), "w") as f:
                json.dump(doc, f)
        doc = drafts.build([d], os.path.join(self.dir, "out"), hw=False, lanes=1)
        draft = doc["drafts"][0]
        self.assertIn("overlays drawn: 1; effect sounds mixed: 1", " | ".join(draft["notes"]))
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", draft["file"], "-vf",
                            "scale=8:8,format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True)
        luma = [sum(r.stdout[i:i + 64]) / 64 for i in range(0, len(r.stdout), 64)]
        self.assertEqual(len(luma), 48)
        bright = [i for i, y in enumerate(luma) if y > 200]
        self.assertEqual(bright, [24, 25])
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", draft["file"], "-af",
                            "asetnsamples=n=4800,astats=metadata=1:reset=1,"
                            "ametadata=print:key=lavfi.astats.Overall.Peak_level:file=-", "-f", "null", "-"],
                           capture_output=True, text=True, check=True)
        peaks = [float(x.split("=")[1]) for x in r.stdout.split() if "Peak_level=" in x]
        loud = [i for i, pk in enumerate(peaks) if pk > -30]  # tenths of a second
        self.assertTrue(loud and loud[0] == 10, peaks)

    def test_a_bad_entry_refuses_the_draft(self):
        src = os.path.join(self.dir, "src.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=24:d=4",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", src], check=True)
        man = methods.to_manifest(METHOD, [{"source_path": src, "in": 0.5, "out": 1.5},
                                           {"source_path": src, "in": 2.0, "out": 3.0}])
        man["sfx"] = [{"path": "/no/such.wav", "frame": 1}]
        d = os.path.join(self.dir, "plans", "p")
        os.makedirs(d)
        for name, doc in (("method.json", METHOD), ("manifest.json", man)):
            with open(os.path.join(d, name), "w") as f:
                json.dump(doc, f)
        with self.assertRaisesRegex(drafts.DraftError, "not found"):
            drafts.build([d], os.path.join(self.dir, "out"), hw=False, lanes=1)


if __name__ == "__main__":
    unittest.main()
