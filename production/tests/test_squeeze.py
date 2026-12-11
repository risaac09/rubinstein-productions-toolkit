"""
Tests for rpresolve.squeeze and the squeeze command: the record is found beside a card
copy or inside a folder, a named clip beats the default, a card with no record is an open
question, a bad factor is refused, and `set` writes what `show` reads back.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import contextlib
import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import cmd_squeeze, squeeze  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.card = os.path.join(self.dir, "CAM-abc123")
        os.makedirs(os.path.join(self.card, "DCIM"))
        self.clips = [os.path.join(self.card, "DCIM", n) for n in ("A.MOV", "B.MOV", "C.MP4")]
        for c in self.clips:
            Path(c).write_text("")
        env = mock.patch.dict(os.environ)  # this machine's own pipeline config must not answer here
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(squeeze.CONFIG_ENV, None)

    def make_card(self):
        Path(self.card + squeeze.CARD_SUFFIX).write_text("{}")


class TestRecord(Base):
    def test_no_record_is_none_and_only_a_card_is_an_open_question(self):
        self.assertIsNone(squeeze.factor(self.clips[0]))
        self.assertFalse(squeeze.unanswered(self.clips[0]))  # loose footage: nobody is asked
        self.make_card()
        self.assertEqual(squeeze.card_root(self.clips[0]), self.card)
        self.assertTrue(squeeze.unanswered(self.clips[0]))

    def test_a_named_clip_beats_the_default_and_one_answers_the_card(self):
        self.make_card()
        record = squeeze.write(self.card, default=1, clips={"A.MOV": 1.5})
        self.assertEqual(record, self.card + squeeze.SUFFIX)
        self.assertEqual([squeeze.factor(c) for c in self.clips], [1.5, 1.0, 1.0])
        self.assertFalse(any(squeeze.unanswered(c) for c in self.clips))

    def test_write_merges_and_a_record_without_a_default_leaves_the_rest_open(self):
        self.make_card()
        squeeze.write(self.card, clips={"A.MOV": 2})
        self.assertEqual(squeeze.factor(self.clips[0]), 2.0)
        self.assertTrue(squeeze.unanswered(self.clips[1]))
        squeeze.write(self.card, default=1)
        self.assertEqual([squeeze.factor(c) for c in self.clips], [2.0, 1.0, 1.0])

    def test_a_record_inside_a_folder_and_the_nearest_one_wins(self):
        Path(self.card, squeeze.INSIDE).write_text(json.dumps({"default": 1.33}))
        self.assertEqual(squeeze.factor(self.clips[0]), 1.33)
        Path(self.card, "DCIM", squeeze.INSIDE).write_text(json.dumps({"default": 1.8}))
        self.assertEqual(squeeze.factor(self.clips[0]), 1.8)

    def test_refusals(self):
        for bad in (0.39, 0, -1.5, 3, "1.5", True, None):
            self.assertTrue(squeeze.factor_problem(bad), bad)
        self.assertIsNone(squeeze.factor_problem(1))
        with self.assertRaisesRegex(squeeze.SqueezeError, "a number from 0.4 to 2.5"):
            squeeze.write(self.card, default=4)
        with self.assertRaisesRegex(squeeze.SqueezeError, "not a folder"):
            squeeze.write(self.clips[0], default=1)
        Path(self.card + squeeze.SUFFIX).write_text("{not json")
        with self.assertRaisesRegex(squeeze.SqueezeError, "cannot read the squeeze record"):
            squeeze.factor(self.clips[0])
        Path(self.card + squeeze.SUFFIX).write_text(json.dumps({"clips": {"A.MOV": 9}}))
        with self.assertRaisesRegex(squeeze.SqueezeError, "A.MOV"):
            squeeze.factor(self.clips[0])


class TestSqueezeInTheHeight(Base):
    """A lens turned 90 degrees: the factor is below 1, 1 over the lens's own."""

    def test_the_factor_a_turned_lens_records_and_how_it_reads(self):
        self.assertEqual([squeeze.in_height(f) for f in (1.5, 1.33, 2)], [0.6667, 0.7519, 0.5])
        self.assertEqual((squeeze.said(1.5, "height"), squeeze.said(1.5), squeeze.said(2.0), squeeze.said(None)),
                         (0.6667, 1.5, 2, None))
        self.assertEqual([squeeze.label(f) for f in (1.5, 1, 0.6667, 0.5)],
                         ["1.5x", "1x", "1.5x in the height", "2x in the height"])
        self.assertEqual((squeeze.said_line(1.5), squeeze.said_line(0.6667)),
                         ("1.5", "0.6667 (1.5x in the height)"))
        for f, axis in ((1, "height"), (0.6667, "height"), (3, "height"), (None, "height")):
            with self.assertRaises(squeeze.SqueezeError, msg=(f, axis)):
                squeeze.said(f, axis)

    def test_a_record_below_one_is_read_and_every_older_record_still_is(self):
        squeeze.write(self.card, default=1.5, clips={"C.MOV": 0.6667})
        self.assertEqual([squeeze.factor(c) for c in self.clips[:1]] + [squeeze.factor(os.path.join(self.card, "C.MOV"))],
                         [1.5, 0.6667])
        self.assertEqual(squeeze.answer(os.path.join(self.card, "C.MOV")), (0.6667, "record"))

    def test_the_stretch_owed_to_a_proxy_of_a_clip_squeezed_in_the_height(self):
        # a camera proxy of the whole 3:2 sensor still owes the whole factor; one made at the real shape owes none
        self.assertAlmostEqual(squeeze.remaining(0.6667, 1.5, 1.5), 0.6667)
        self.assertIsNone(squeeze.remaining(0.6667, 1.5, 1.0))

    def test_the_refusal_names_the_clip_the_tool_and_the_way_forward(self):
        tall = os.path.join(self.card, "C.MOV")
        squeeze.write(self.card, default=1.5, clips={"C.MOV": 0.6667})
        why = squeeze.height_refusal(tall, "vertical plan")
        for bit in ("C.MOV", "1.5x in the height", "factor 0.6667", "vertical plan", "assemble_timeline"):
            self.assertIn(bit, why)
        self.assertIsNone(squeeze.height_refusal(self.clips[0], "vertical plan"))  # 1.5 across the width
        self.assertIsNone(squeeze.height_refusal("/nowhere/loose.mov", "vertical plan"))
        Path(self.card + squeeze.SUFFIX).write_text("{not json")
        self.assertIn("cannot read the squeeze record", squeeze.height_refusal(tall, "vertical plan"))


FAKE_FFPROBE = """#!/bin/sh
# stands in for ffprobe: a BRAW tag for *tagged*.braw, a cropped 16:9 frame for *wide*
case "$*" in
  *format_tags*) case "$*" in
      *tagged*) echo '{"format":{"tags":{"anamorphic":"1.5x"}}}';;
      *streamtag*) echo '{"format":{"tags":{}},"streams":[{"tags":{"com.blackmagic-design.Anamorphic":"2x"}}]}';;
      *junk*) echo '{"format":{"tags":{"anamorphic":"wide"}}}';;
      *below*) echo '{"format":{"tags":{"anamorphic":"0.67x"}}}';;
      *) echo '{"format":{"tags":{}}}';; esac;;
  *) case "$*" in
       *wide*) echo '{"streams":[{"width":1920,"height":1080,"side_data_list":[{"crop_top":113,"crop_bottom":114,"crop_left":0,"crop_right":0}]}]}';;
       *broken*) echo 'not json';;
       *) echo '{"streams":[{"width":6064,"height":4048}]}';;
     esac;;
esac
"""


class TestFileTagAndProxies(Base):
    def setUp(self):
        super().setUp()
        self.ffprobe = os.path.join(self.dir, "ffprobe")
        Path(self.ffprobe).write_text(FAKE_FFPROBE)
        os.chmod(self.ffprobe, 0o755)
        self.braw = {n: os.path.join(self.card, n + ".braw") for n in ("tagged", "plain", "junk", "streamtag")}

    def test_a_braw_states_its_own_squeeze_and_an_empty_or_odd_tag_is_no_answer(self):
        self.assertEqual(squeeze.file_tag(self.braw["tagged"], self.ffprobe), 1.5)
        self.assertIsNone(squeeze.file_tag(self.braw["plain"], self.ffprobe))
        self.assertIsNone(squeeze.file_tag(self.braw["junk"], self.ffprobe))
        # only a person records a squeeze in the height: a tag below 1 is no answer
        self.assertIsNone(squeeze.file_tag(os.path.join(self.card, "below.braw"), self.ffprobe))
        self.assertIsNone(squeeze.file_tag(self.clips[0], self.ffprobe))  # not BRAW: never probed
        self.assertIsNone(squeeze.file_tag(self.braw["tagged"], os.path.join(self.dir, "no-ffprobe")))

    def test_a_tag_under_another_spelling_or_on_a_stream_is_still_the_files_answer(self):
        # reframe.squeeze_tag reads any key holding "anamorphic", case aside, on the format or a stream
        self.assertEqual(squeeze.file_tag(self.braw["streamtag"], self.ffprobe), 2.0)

    def test_a_record_beats_the_tag_and_a_tagged_clip_is_not_an_open_question(self):
        self.make_card()
        self.assertEqual(squeeze.answer(self.braw["tagged"], self.ffprobe), (1.5, "file tag"))
        self.assertFalse(squeeze.unanswered(self.braw["tagged"], self.ffprobe))
        self.assertTrue(squeeze.unanswered(self.braw["plain"], self.ffprobe))
        squeeze.write(self.card, clips={"tagged.braw": 1})
        self.assertEqual(squeeze.answer(self.braw["tagged"], self.ffprobe), (1.0, "record"))

    def test_the_decoded_picture_and_what_a_desqueezed_proxy_still_owes(self):
        src = squeeze.picture_aspect(self.braw["tagged"], self.ffprobe)
        proxy = squeeze.picture_aspect(os.path.join(self.dir, "wide.mov"), self.ffprobe)
        self.assertAlmostEqual(src, 6064 / 4048)
        self.assertAlmostEqual(proxy, 1920 / 853)  # the frame cropping is applied
        self.assertIsNone(squeeze.picture_aspect(os.path.join(self.dir, "broken.mov"), self.ffprobe))
        self.assertIsNone(squeeze.remaining(1.5, src, proxy))      # already desqueezed
        self.assertAlmostEqual(squeeze.remaining(1.5, src, src), 1.5)  # a squeezed proxy
        self.assertEqual(squeeze.remaining(1.5, None, None), 1.5)  # the source itself is drawn
        for f in (None, 1, 1.0):
            self.assertIsNone(squeeze.remaining(f, src, src))


LENS = {"Panasonic:LensType": "24-70mm F2.8", "ExifIFD:FNumber": 2.8}


class TestLensRule(Base):
    """A header that shows a lens with electronic contacts answers 1; nothing else in a
    header does. Headers are faked: {file name: exiftool dict}."""

    def headers(self, by_name):
        calls = []

        def fake(paths):
            paths = list(paths)
            calls.append(paths)
            return {p: by_name[os.path.basename(p)] for p in paths if os.path.basename(p) in by_name}
        patch = mock.patch.object(squeeze, "headers", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def test_a_lens_with_contacts_answers_one_and_says_where_it_came_from(self):
        self.make_card()
        self.headers({"A.MOV": LENS, "B.MOV": {}})
        self.assertEqual(squeeze.answer(self.clips[0]), (1.0, "lens"))
        self.assertFalse(squeeze.unanswered(self.clips[0]))
        self.assertEqual(squeeze.answer(self.clips[1]), (None, None))  # no lens data
        self.assertTrue(squeeze.unanswered(self.clips[1]))
        self.assertEqual(squeeze.answer(self.clips[2]), (None, None))  # a header exiftool could not read
        self.assertEqual(squeeze.answer(self.clips[1], exif=LENS), (1.0, "lens"))  # the caller's own read

    def test_a_name_without_the_aperture_the_lens_reported_is_no_answer(self):
        self.make_card()
        for exif in ({"Panasonic:LensType": "NO-LENS", "ExifIFD:FNumber": 0},        # the camera's placeholder
                     {"ExifIFD:LensModel": "TYPED NAME", "ExifIFD:FNumber": 0},     # typed in for a manual lens
                     {"ExifIFD:LensModel": "24-70mm F2.8"},                         # no aperture at all
                     {"Keys:LensType": "24-70mm F2.8"},                             # all a BRAW header carries
                     {"ExifIFD:LensModel": "24-70mm", "ExifIFD:FNumber": 2.8, "Other:FNumber": 0},
                     {"ExifIFD:LensModel": "24-70mm", "ExifIFD:FNumber": "n/a"},
                     {"ExifIFD:LensModel": "24-70mm", "ExifIFD:FNumber": "inf"},     # exiftool's word for x/0
                     {"ExifIFD:FNumber": 2.8},                                      # an aperture and no name
                     {"ExifIFD:LensModel": "50mm T2 1.33x", "ExifIFD:FNumber": 2},   # a name that carries a factor
                     {"ExifIFD:LensModel": "40mm Anamorphic AF", "ExifIFD:FNumber": 2}):
            self.assertIsNone(squeeze.lens_answer(self.clips[0], exif), exif)
            self.assertEqual(squeeze.answer(self.clips[0], exif=exif), (None, None), exif)

    def test_the_frame_shape_is_never_an_answer(self):
        self.make_card()
        for w, h in ((5760, 4320), (5952, 3968), (3840, 2160)):  # 4:3 and open gate are shot spherical too
            exif = {"QuickTime:ImageWidth": w, "QuickTime:ImageHeight": h, "Composite:AspectRatio": f"{w}:{h}"}
            self.assertEqual(squeeze.answer(self.clips[0], exif=exif), (None, None))

    def test_a_persons_record_and_a_braw_tag_come_before_the_lens(self):
        self.make_card()
        self.headers({"A.MOV": LENS, "b.braw": LENS})
        squeeze.write(self.card, clips={"A.MOV": 1.5})  # an anamorphic lens that has contacts
        self.assertEqual(squeeze.answer(self.clips[0]), (1.5, "record"))
        braw = os.path.join(self.card, "b.braw")
        Path(braw).write_text("")
        with mock.patch.object(squeeze, "file_tag", lambda p, ffprobe="ffprobe": 1.33):
            self.assertEqual(squeeze.answer(braw), (1.33, "file tag"))

    def test_no_exiftool_answers_nothing_and_a_missing_file_is_not_read(self):
        from rpresolve import detect
        self.make_card()

        def missing(paths, *a, **k):
            raise detect.ToolMissing("cannot run exiftool")
        with mock.patch.object(detect, "run_exiftool", missing):
            self.assertEqual(squeeze.headers(self.clips), {})
            self.assertTrue(squeeze.unanswered(self.clips[0]))
        seen = []
        with mock.patch.object(detect, "run_exiftool", lambda paths, *a, **k: seen.append(paths) or {}):
            squeeze.headers([self.clips[0], os.path.join(self.card, "gone.MOV")])
        self.assertEqual(seen, [[self.clips[0]]])

    def test_the_cards_open_list_drops_a_lens_answered_clip_in_one_header_read(self):
        from rpresolve import card as rpcard
        self.make_card()
        calls = self.headers({"A.MOV": LENS})
        c = rpcard.load(self.card)
        ids = {k["relpath"]: k["clip_id"] for k in c["clips"]}
        self.assertEqual([o for o in c["open"] if o.startswith("squeeze ")],
                         [f"squeeze {ids['DCIM/B.MOV']}", f"squeeze {ids['DCIM/C.MP4']}"])
        self.assertEqual(len(calls), 1)  # one exiftool run for the card, not one a clip
        a = next(k for k in c["clips"] if k["relpath"] == "DCIM/A.MOV")
        self.assertEqual(rpcard.squeeze_answer(c, a), (1.0, "lens"))
        self.assertEqual(rpcard.check(c, full=False)["S3"], [o for o in c["open"] if o.startswith("squeeze ")])

    def test_a_record_whose_clip_paths_start_dot_slash_still_answers_by_path(self):
        Path(self.card + squeeze.CARD_SUFFIX).write_text(json.dumps({
            "schema": {"name": "card.record", "version": 2},
            "clips": [{"clip_id": "CAM-abc123/A", "relpath": "./DCIM/A.MOV", "proxy": None}],
            "answers": {"squeeze": {"default": None, "clips": {"CAM-abc123/A": 1.5}}}}))
        self.assertEqual(squeeze.answer(self.clips[0]), (1.5, "record"))
        self.assertEqual(squeeze.open_lines(self.clips[:1]), [])

    def test_open_lines_name_the_card_its_clips_and_the_call_that_answers(self):
        self.assertEqual(squeeze.open_lines(self.clips), [])  # loose footage: nobody is asked
        self.make_card()
        calls = self.headers({"A.MOV": LENS})
        lines = squeeze.open_lines(self.clips + [os.path.join(self.dir, "elsewhere.MOV")])
        self.assertEqual(len(lines), 1)
        self.assertIn(f"squeeze unknown for 2 clip(s) of the card {self.card} (B.MOV, C.MP4)", lines[0])
        self.assertIn(f"card_set (path {self.card}, squeeze 1 for a spherical lens", lines[0])
        self.assertEqual(len(calls), 1)
        squeeze.write(self.card, default=1)
        self.assertEqual(squeeze.open_lines(self.clips), [])
        Path(self.card + squeeze.SUFFIX).write_text("{not json")  # a record that cannot be read is not a pass
        self.assertIn("cannot read the squeeze record", squeeze.open_lines(self.clips[:1])[0])


NO_LENS = {"IFD0:Model": "CAM-1", "ExifIFD:FNumber": 0, "ExifIFD:DateTimeOriginal": "2030:01:02 00:00:01"}


class TestNoLensRule(Base):
    """The owner's setting answers a header that names its camera and carries an aperture of 0,
    from the setting's first day on. Without it, before it, and for every other header, the
    clip stays a question."""

    headers = TestLensRule.headers

    def setting(self, value=None):
        cfg = os.path.join(self.dir, "pipeline.json")
        Path(cfg).write_text(json.dumps({"work_root": "/w", "no_lens_squeeze": value or {"factor": 1.5, "from": "2030-01-02"}}))
        os.environ[squeeze.CONFIG_ENV] = cfg  # Base.setUp puts the environment back

    def test_with_no_setting_a_header_with_no_lens_answers_nothing(self):
        self.make_card()
        self.assertIsNone(squeeze.no_lens_setting())
        self.assertEqual(squeeze.answer(self.clips[0], exif=NO_LENS), (None, None))
        os.environ[squeeze.CONFIG_ENV] = os.path.join(self.dir, "gone.json")
        self.assertEqual(squeeze.answer(self.clips[0], exif=NO_LENS), (None, None))
        Path(self.dir, "other.json").write_text(json.dumps({"work_root": "/w"}))  # a config without the key
        os.environ[squeeze.CONFIG_ENV] = os.path.join(self.dir, "other.json")
        self.assertEqual(squeeze.answer(self.clips[0], exif=NO_LENS), (None, None))

    def test_from_its_first_day_a_header_with_no_lens_answers_the_owners_factor(self):
        self.make_card()
        self.setting()
        self.assertEqual(squeeze.no_lens_setting(), (1.5, datetime.date(2030, 1, 2)))
        for more in ({}, {"Panasonic:LensType": "NO-LENS"}, {"ExifIFD:LensModel": "TYPED NAME"},
                     {"ExifIFD:LensModel": "TYPED 50MM 1.5X"},
                     {"ExifIFD:DateTimeOriginal": "2031:06:01 12:00:00"}):
            self.assertEqual(squeeze.answer(self.clips[0], exif=dict(NO_LENS, **more)), (1.5, "no lens"), more)

    def test_what_the_setting_never_answers(self):
        self.make_card()
        self.setting()
        without = {k: v for k, v in NO_LENS.items() if k != "ExifIFD:FNumber"}
        for exif in (dict(NO_LENS, **{"ExifIFD:DateTimeOriginal": "2030:01:01 23:59:59"}),  # the day before
                     dict(NO_LENS, **{"ExifIFD:DateTimeOriginal": ""}),                     # no clock in the header
                     dict(NO_LENS, **{"IFD0:Model": ""}),                                   # a camera that is not named
                     without,                                                              # a recorder: no aperture field
                     dict(without, **{"Keys:AppleProappsExifExifFNumber": 0}),              # not the aperture tag itself
                     dict(NO_LENS, **{"ExifIFD:FNumber": "inf"}),
                     dict(NO_LENS, **{"ExifIFD:FNumber": "undef"}),
                     dict(NO_LENS, **{"Other:FNumber": 2.8}),                               # one tag says a lens reported
                     dict(NO_LENS, **{"ExifIFD:LensModel": "TYPED 50MM 1.33X"}),            # a typed name states another factor
                     {}):
            self.assertEqual(squeeze.answer(self.clips[0], exif=exif), (None, None), exif)
        braw = os.path.join(self.card, "DCIM", "b.braw")  # an untagged BRAW with no lens may be a turned lens
        self.assertIsNone(squeeze.no_lens_answer(braw, NO_LENS))
        self.assertIsNone(squeeze.lens_answer(braw, LENS))
        with mock.patch.object(squeeze, "file_tag", lambda p, ffprobe="ffprobe": None):
            self.assertEqual(squeeze.answer(braw, exif=NO_LENS), (None, None))
            self.assertEqual(squeeze.answer(braw, exif=LENS), (None, None))

    def test_a_cameras_own_proxy_is_never_answered_from_its_header(self):
        self.setting()
        os.makedirs(os.path.join(self.card, "BRAW", "Proxy"))
        braw, proxy = os.path.join(self.card, "BRAW", "A001.braw"), os.path.join(self.card, "BRAW", "Proxy", "A001.mp4")
        for p in (braw, proxy):
            Path(p).write_text("")
        self.assertEqual(squeeze.answer(proxy, exif=NO_LENS), (1.5, "no lens"))  # loose footage: a file like any other
        self.make_card()
        self.assertFalse(squeeze.asks_about(proxy))  # the card knows it as A001.braw's proxy
        with mock.patch.object(squeeze, "file_tag", lambda p, ffprobe="ffprobe": None):
            for exif in (NO_LENS, LENS):
                self.assertEqual(squeeze.answer(proxy, exif=exif), (None, None), exif)
            squeeze.write(self.card, clips={"A001.braw": 1.5})  # the original's record is the proxy's too
            self.assertEqual(squeeze.answer(proxy, exif=NO_LENS), (1.5, "record"))

    def test_a_record_a_braw_tag_and_a_lens_with_contacts_come_first(self):
        self.make_card()
        self.setting()
        self.assertEqual(squeeze.answer(self.clips[0], exif=dict(NO_LENS, **LENS)), (1.0, "lens"))
        with mock.patch.object(squeeze, "file_tag", lambda p, ffprobe="ffprobe": 1.33):
            self.assertEqual(squeeze.answer(self.clips[0], exif=NO_LENS), (1.33, "file tag"))
        squeeze.write(self.card, clips={"A.MOV": 0.6667})  # the lens was turned: only a person knows
        self.assertEqual(squeeze.answer(self.clips[0], exif=NO_LENS), (0.6667, "record"))

    def test_a_setting_that_cannot_be_used_answers_nothing_and_is_said(self):
        self.make_card()
        self.headers({"A.MOV": NO_LENS})
        for bad in (1.5, {"factor": 1.5}, {"from": "2030-01-02"}, {"factor": 1, "from": "2030-01-02"},
                    {"factor": 0.6667, "from": "2030-01-02"}, {"factor": 9, "from": "2030-01-02"},
                    {"factor": "1.5", "from": "2030-01-02"}, {"factor": 1.5, "from": "soon"},
                    {"factor": 1.5, "from": 20300102}):
            self.setting(bad)
            with self.assertRaisesRegex(squeeze.SqueezeError, "no_lens_squeeze is"):
                squeeze.no_lens_setting()
            self.assertEqual(squeeze.answer(self.clips[0]), (None, None), bad)
            lines = squeeze.open_lines(self.clips[:1])
            self.assertEqual(len(lines), 2, bad)
            self.assertIn("squeeze unknown for 1 clip(s)", lines[0])
            self.assertIn("no_lens_squeeze is", lines[1])

    def test_the_cards_open_list_and_the_plan_lines_drop_a_clip_the_setting_answers(self):
        from rpresolve import card as rpcard
        self.make_card()
        self.setting()
        self.headers({"A.MOV": NO_LENS, "B.MOV": dict(NO_LENS, **{"ExifIFD:DateTimeOriginal": "2029:12:31 10:00:00"})})
        c = rpcard.load(self.card)
        ids = {k["relpath"]: k["clip_id"] for k in c["clips"]}
        self.assertEqual([o for o in c["open"] if o.startswith("squeeze ")],
                         [f"squeeze {ids['DCIM/B.MOV']}", f"squeeze {ids['DCIM/C.MP4']}"])
        a = next(k for k in c["clips"] if k["relpath"] == "DCIM/A.MOV")
        self.assertEqual(rpcard.squeeze_answer(c, a), (1.5, "no lens"))
        lines = squeeze.open_lines(self.clips)
        self.assertEqual(len(lines), 1)
        self.assertIn("(B.MOV, C.MP4)", lines[0])


class TestCommand(Base):
    EXIF = {"A.MOV": {}, "B.MOV": {"Panasonic:LensType": "24-70mm", "ExifIFD:FNumber": 2.8},
            "C.MP4": {"ExifIFD:LensModel": ""}}

    def run_cmd(self, *argv):
        import argparse
        p = argparse.ArgumentParser()
        cmd_squeeze.add_arguments(p)
        exif = {c: self.EXIF[os.path.basename(c)] for c in self.clips}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cmd_squeeze, "_exif_for", lambda files: exif), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cmd_squeeze.run(p.parse_args(list(argv)))
        return status, out.getvalue(), err.getvalue()

    def test_show_marks_an_unanswered_card_and_the_lensless_clips(self):
        status, out, err = self.run_cmd("show", self.card)
        self.assertEqual(status, 0)  # not a card yet: nothing is asked
        self.assertIn("none", out)
        self.make_card()
        status, out, err = self.run_cmd("show", self.card)
        self.assertEqual(status, 2)
        self.assertEqual(out.count("unanswered"), 2)  # B.MOV shows a lens with contacts: it answers 1
        self.assertRegex(out, r"\s1\s+lens\s+24-70mm\s.*B\.MOV")
        self.assertEqual(out.count("(no lens data)"), 2)
        self.assertIn("2 unanswered (no lens with contacts", err)
        self.assertIn("no_lens_squeeze not set", err)

    def test_show_names_the_no_lens_setting_and_the_clips_it_answers(self):
        self.make_card()
        cfg = os.path.join(self.dir, "pipeline.json")
        Path(cfg).write_text(json.dumps({"no_lens_squeeze": {"factor": 1.5, "from": "2030-01-02"}}))
        os.environ[squeeze.CONFIG_ENV] = cfg
        with mock.patch.dict(self.EXIF, {"A.MOV": NO_LENS}):
            status, out, err = self.run_cmd("show", self.card)
        self.assertEqual(status, 2)  # C.MP4 is still open
        self.assertRegex(out, r"\s1\.5\s+no lens\s+\(no lens data\)\s.*A\.MOV")
        self.assertIn("1 unanswered", err)
        self.assertIn("no_lens_squeeze 1.5 from 2030-01-02", err)
        Path(cfg).write_text(json.dumps({"no_lens_squeeze": 1.5}))
        status, _, err = self.run_cmd("show", self.card)
        self.assertEqual(status, 1)
        self.assertIn("ERROR:", err)
        self.assertIn("no_lens_squeeze is", err)

    def test_set_for_the_card_for_named_clips_and_for_manual_lenses(self):
        self.make_card()
        self.assertEqual(self.run_cmd("set", self.card)[0], 1)  # no factor
        self.assertEqual(self.run_cmd("set", self.card, "--factor", "9")[0], 1)
        status, out, _ = self.run_cmd("set", self.card, "--factor", "1.5", "--manual-lens")
        self.assertEqual(status, 0)
        self.assertEqual([squeeze.factor(c) for c in self.clips], [1.5, 1.0, 1.5])
        self.assertEqual(self.run_cmd("show", self.card)[0], 0)
        status, _, _ = self.run_cmd("set", self.card, "--factor", "2", "--clip", "B.MOV")
        self.assertEqual(squeeze.factor(self.clips[1]), 2.0)
        self.assertEqual(json.loads(Path(self.card + squeeze.SUFFIX).read_text())["default"], 1)
        self.run_cmd("set", self.card, "--factor", "1")
        self.assertEqual(squeeze.factor(self.clips[0]), 1.5)  # a named clip outlives a new default

    def test_a_mistyped_clip_name_and_an_unread_clip_are_not_answered_for(self):
        self.make_card()
        status, _, err = self.run_cmd("set", self.card, "--factor", "1.5", "--clip", "A.MOV", "--clip", "Z.MOV")
        self.assertEqual(status, 1)
        self.assertIn("no such clip", err)
        self.assertIsNone(squeeze.factor(self.clips[0]))  # nothing was written
        exif = {self.clips[1]: self.EXIF["B.MOV"], self.clips[2]: self.EXIF["C.MP4"]}  # A.MOV unread
        with mock.patch.object(cmd_squeeze, "_exif_for", lambda files: exif), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            import argparse
            p = argparse.ArgumentParser()
            cmd_squeeze.add_arguments(p)
            cmd_squeeze.run(p.parse_args(["set", self.card, "--factor", "1.5", "--manual-lens"]))
        self.assertIn("left open: A.MOV", err.getvalue())
        self.assertEqual(json.loads(Path(self.card + squeeze.SUFFIX).read_text())["clips"], {"C.MP4": 1.5})

    def test_a_record_in_a_parent_folder_does_not_stand_in_for_this_cards_default(self):
        Path(self.dir, squeeze.INSIDE).write_text(json.dumps({"default": 1.33}))
        self.run_cmd("set", self.card, "--factor", "1.5", "--manual-lens")
        self.assertEqual([squeeze.factor(c) for c in self.clips], [1.5, 1.0, 1.5])

    def test_manual_lens_keeps_a_default_somebody_already_gave(self):
        squeeze.write(self.card, default=1.33)
        self.run_cmd("set", self.card, "--factor", "1.5", "--manual-lens")
        self.assertEqual([squeeze.factor(c) for c in self.clips], [1.5, 1.33, 1.5])


if __name__ == "__main__":
    unittest.main()
