"""
OpenTimelineIO reads back what rpresolve.interchange writes. OTIO is the
outside reader here: the EDL, FCPXML and OTIO files our writers make are
written to disk and read with OTIO's own adapters (cmx_3600 and fcpx_xml are
separate Apache-2.0 packages since OTIO 0.17), and every clip's count, order,
source range and record range is checked against the frames the writer
counted. No media is probed: the source is described as probe() would.

Run: ~/.venvs/rp-tools/bin/python -m unittest discover production/tests -p test_interchange_otio.py -v
"""

import os
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rpresolve import interchange as ic
from test_interchange import NTSC30, manifest, media

try:
    import opentimelineio as otio
    ADAPTERS = set(otio.adapters.available_adapter_names())
    MISSING = ""
except Exception as e:  # ImportError, or a build that fails at import (RuntimeError)
    otio, ADAPTERS = None, set()
    MISSING = f"opentimelineio is not importable: {e!r}"

NEEDED = {"edl": "cmx_3600", "fcpxml": "fcpx_xml", "otio": "otio_json"}
if not MISSING:
    lost = sorted(set(NEEDED.values()) - ADAPTERS)
    if lost:
        MISSING = f"opentimelineio adapters not installed: {', '.join(lost)} (requirements.txt)"

# three spans, a J cut into the second: picture and sound differ on two events
SPANS = [{"in": 0.5, "out": 1.5}, {"in": 2.0, "out": 3.0, "audio_lead": 0.2}, {"in": 4.0, "out": 5.0}]
RATES = {"25": (Fraction(25), "01:02:03:04"), "29.97": (NTSC30, "01:02:03;04")}


def written(fmt, rate, tc, fps):
    """(our timeline dict, the file OTIO reads) for SPANS at this rate."""
    tl = ic.timeline(manifest(SPANS, fps=fps), media=media(rate, tc=tc, frames=1000))
    text = ic.WRITERS[fmt](tl)
    d = tempfile.mkdtemp()
    path = os.path.join(d, "cut." + fmt)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return tl, path


def ranges(track):
    """[(source start, duration, record start)] in frames for each clip, in order."""
    out = []
    for item in track:
        if isinstance(item, otio.schema.Clip):
            sr, rr = item.source_range, track.range_of_child(item)
            out.append((sr.start_time.value, sr.duration.value, rr.start_time.value))
    return out


def expected(tl, side):
    """The same tuples from the writer's own frame counts; side is v or a."""
    s0 = tl["source"]["start"]
    key = {"v": ("v_in", "v_out", "rec_in"), "a": ("a_in", "a_out", "a_rec_in")}[side]
    return [(s0 + e[key[0]], e[key[1]] - e[key[0]], e[key[2]]) for e in tl["events"]]


@unittest.skipIf(MISSING, MISSING)
class TestOTIOReadsOurFiles(unittest.TestCase):
    def test_otio_json(self):
        for label, (rate, tc) in RATES.items():
            with self.subTest(rate=label):
                tl, path = written("otio", rate, tc, float(label))
                t = otio.adapters.read_from_file(path)
                self.assertIsInstance(t, otio.schema.Timeline)
                self.assertEqual(t.global_start_time.value, tl["record_start"])
                self.assertEqual([(tr.name, tr.kind) for tr in t.tracks], [("V1", "Video"), ("A1", "Audio")])
                video, audio = t.tracks
                self.assertEqual(ranges(video), expected(tl, "v"))
                self.assertEqual(ranges(audio), expected(tl, "a"))
                self.assertNotEqual(ranges(video), ranges(audio))  # the J cut arrived
                for clip in list(video) + list(audio):
                    self.assertEqual(clip.source_range.start_time.rate, float(rate))
                    ref = clip.media_reference
                    self.assertEqual(ref.target_url, tl["source"]["url"])
                    self.assertEqual((ref.available_range.start_time.value, ref.available_range.duration.value),
                                     (tl["source"]["start"], 1000))

    def test_otio_cutaway_track(self):
        m = manifest(SPANS, fps=25)
        m["cutaways"] = [{"path": "/nonexistent-interchange-test/b.mov", "in": 2.0, "out": 3.0, "frame": 40}]
        tl = ic.timeline(m, media=media(Fraction(25), tc="01:02:03:04", frames=1000))
        path = os.path.join(tempfile.mkdtemp(), "cut.otio")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ic.otio(tl))
        t = otio.adapters.read_from_file(path)
        self.assertEqual([tr.name for tr in t.tracks], ["V1", "V2", "A1"])
        self.assertEqual(ranges(t.tracks[0]), expected(tl, "v"))  # the spans are as they were
        self.assertEqual(ranges(t.tracks[1]), [(50, 25, 40)])

    def test_edl(self):
        for label, (rate, tc) in RATES.items():
            with self.subTest(rate=label):
                tl, path = written("edl", rate, tc, float(label))
                t = otio.adapters.read_from_file(path, rate=float(rate))
                # a V event and an AA event per span: one video track, two audio tracks
                self.assertEqual([tr.kind for tr in t.tracks], ["Video", "Audio", "Audio"])
                video, a1, a2 = t.tracks
                self.assertEqual(ranges(video), expected(tl, "v"))
                self.assertEqual(ranges(a1), expected(tl, "a"))
                self.assertEqual(ranges(a2), expected(tl, "a"))
                # the reader keeps the record start as the track's offset
                for tr in t.tracks:
                    self.assertEqual(-tr.source_range.start_time.value, tl["record_start"])
                self.assertEqual([c.metadata["cmx_3600"]["reel"] for c in video],
                                 [tl["source"]["reel"]] * 3)
                self.assertEqual([c.name for c in video], [tl["source"]["name"]] * 3)

    def fcpxml_check(self, label):
        rate, tc = RATES[label]
        tl, path = written("fcpxml", rate, tc, float(label))
        col = otio.adapters.read_from_file(path)
        self.assertEqual([type(x).__name__ for x in col], ["Timeline"])
        t = col[0]
        self.assertEqual(t.name, tl["title"])
        # the adapter reads the spine as one video track, with the sequence's
        # tcStart as a leading gap; it reads no audio, so the J cut is not visible here
        self.assertEqual(len(t.tracks), 1)
        video = t.tracks[0]
        r0 = tl["record_start"]
        self.assertEqual(ranges(video), [(a, d, r0 + r) for a, d, r in expected(tl, "v")])
        clips = [c for c in video if isinstance(c, otio.schema.Clip)]
        self.assertEqual([c.name for c in clips], [tl["source"]["name"]] * 3)
        for clip in clips:
            self.assertEqual(clip.source_range.start_time.rate, float(rate))

    def test_fcpxml_integer_rate(self):
        self.fcpxml_check("25")

    def test_fcpxml_cutaway_is_read_at_its_record_frame(self):
        m = manifest(SPANS, fps=25)
        m["cutaways"] = [{"path": "/nonexistent-interchange-test/b.mov", "in": 2.0, "out": 3.0, "frame": 40}]
        tl = ic.timeline(m, media=media(Fraction(25), tc="01:02:03:04", frames=1000))
        path = os.path.join(tempfile.mkdtemp(), "cut.fcpxml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ic.fcpxml(tl))
        spine, lane = otio.adapters.read_from_file(path)[0].tracks
        self.assertEqual([(sr, d, r) for sr, d, r in ranges(lane)], [(50, 25, tl["record_start"] + 40)])

    @unittest.expectedFailure
    def test_fcpxml_ntsc_rate(self):
        # otio-fcpx-xml-adapter 1.0.0 reads the format's frameDuration 1001/30000s as
        # int(30000/1001) = 29 fps, so every time in the file lands on the wrong frame.
        # The adapter's bug, not the writer's (interchange.md, checks before trusting a
        # file); drop this decorator when the adapter is fixed.
        self.fcpxml_check("29.97")


if __name__ == "__main__":
    unittest.main()
