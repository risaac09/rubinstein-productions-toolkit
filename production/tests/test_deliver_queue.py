"""
Tests for queueing a render for a delivery destination, the only way to
queue one (rpresolve.workflows.queue_render, render.py's destination
helpers) against the shared Resolve fakes: dry run then plan_sha, every
pre-check refusal, a refused Deliver setting, the read back from the
render queue, and that nothing is ever started.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from test_delivercheck import make, needs_ffmpeg, statuses, tiny  # noqa: E402
from rpresolve import api, config as rpconfig, deliver, delivercheck as dc, render, workflows  # noqa: E402
from rpresolve.mcp import schema, server, tools_offline  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402

REG = server.build_registry()

P = "RP Automation Sandbox"
CLIP = {"show": "SW", "episode": 1, "guest": "Guest", "index": 1, "slug": "example-clip"}
MONTAGE = {"client": "Client", "slug": "example-montage"}


class Base(unittest.TestCase):
    def setUp(self):
        rf.CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.out = os.path.join(self.dir, "renders")
        os.makedirs(self.out)
        env = mock.patch.dict(os.environ, {
            "RPRESOLVE_MCP_JOURNAL": os.path.join(self.dir, "writes.jsonl"),
            "RPRESOLVE_LOCK": os.path.join(self.dir, "lock")})
        env.start()
        self.addCleanup(env.stop)
        self.config = rpconfig.load_config("/nonexistent/config.json")
        clip = rf.Clip("P1.MOV", "clip-1", {"File Path": "/w/P1.MOV"})
        caption = rf.Item("Subtitle 1", 86400, 86424, None, nodes=None)
        self.wide = rf.Timeline("Clip [auto]", "tl-wide", "23.976", tracks={
            "video": [[rf.Item("P1.MOV", 86400, 86500, clip)]],
            "audio": [[rf.Item("P1.MOV", 86400, 86500, clip, nodes=None)]],
            "subtitle": [[caption]]})
        self.bare = rf.Timeline("Bare [auto]", "tl-bare", 25.0, tracks={
            "video": [[rf.Item("P1.MOV", 86400, 86500, clip)]], "audio": [[]]},
            settings={"timelineResolutionWidth": "1920", "timelineResolutionHeight": "800"})
        self.here = rf.Timeline("Where the operator is", "tl-here")
        self.tall = self.shaped("Clip 9x16 [auto]", "tl-tall", 1080, 1920)
        self.square = self.shaped("Clip 1x1 [auto]", "tl-square", 1080, 1080)
        self.project = rf.Project(timelines=[self.wide, self.bare, self.here, self.tall,
                                             self.square], current=self.here)
        self.project.fmt = {"format": "mp4", "codec": "H264"}
        self.resolve = rf.Resolve(self.project, page="cut")

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def shaped(name, uid, width, height):
        """A captioned timeline of its own size."""
        clip = rf.Clip("P1.MOV", "clip-1", {"File Path": "/w/P1.MOV"})
        return rf.Timeline(name, uid, "23.976", tracks={
            "video": [[rf.Item("P1.MOV", 86400, 86500, clip)]],
            "audio": [[rf.Item("P1.MOV", 86400, 86500, clip, nodes=None)]],
            "subtitle": [[rf.Item("Subtitle 1", 86400, 86424, None, nodes=None)]]},
            settings={"timelineResolutionWidth": str(width),
                      "timelineResolutionHeight": str(height)})

    def queue(self, dest="youtube_16x9", timeline="Clip [auto]", parts=CLIP, **kw):
        return workflows.queue_render(self.resolve, P, timeline, output_dir=kw.pop("out", self.out),
                                      destination=dest, name_parts=parts, config=self.config, **kw)

    def twice(self, **kw):
        dry = self.queue(dry_run=True, **kw)
        return dry, self.queue(expect_sha=dry["plan_sha"], **kw)


class TestQueueDestination(Base):
    def test_dry_run_changes_nothing(self):
        r = self.queue(dry_run=True)
        name = "SW001_Guest_01_example-clip_16x9.mp4"
        sub = os.path.join(self.out, "youtube_16x9")
        self.assertEqual(r["output"], os.path.join(sub, name))
        self.assertEqual(r["sidecar"], os.path.join(sub, name[:-4] + ".srt"))
        self.assertFalse(os.path.exists(sub))  # a dry run makes no folder
        self.assertIsNone(r["made_folder"])
        self.assertEqual(r["timeline"]["subtitle_tracks"], [1])
        self.assertIn("GammaTag", r["deliver_changed"])
        self.assertEqual(len(r["plan_sha"]), 64)
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual(self.project.jobs, [])

    def test_the_job_ends_on_the_timelines_last_frame(self):
        self.wide.end = 86510
        self.wide.range_overrun = 1  # the entire timeline, marked one frame too far
        _, r = self.twice()
        self.assertEqual((r["job"]["MarkIn"], r["job"]["MarkOut"], r["readback_problems"]),
                         (86400, 86509, []))
        self.assertIs(self.project.render_settings["SelectAllFrames"], True)

    def test_real_run_queues_reads_back_and_restores(self):
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 0, r)
        job = r["job"]
        self.assertEqual((job["OutputFilename"], job["TargetDir"], job["TimelineName"]),
                         ("SW001_Guest_01_example-clip_16x9.mp4",
                          os.path.join(self.out, "youtube_16x9"), "Clip [auto]"))
        self.assertEqual(r["made_folder"], os.path.join(self.out, "youtube_16x9"))
        self.assertTrue(os.path.isdir(r["made_folder"]))
        self.assertEqual((job["FormatWidth"], job["FormatHeight"], job["VideoCodec"]),
                         (3840, 2160, "H265"))
        self.assertEqual(r["readback_problems"], [])
        # fields the fake's job list does not report stay unverified, by name
        for key in ("ColorSpaceTag", "GammaTag", "ExportSubtitle", "SubtitleFormat"):
            self.assertIn(key, r["unverified"])
        rs = self.project.render_settings
        self.assertEqual((rs["ColorSpaceTag"], rs["GammaTag"], rs["SubtitleFormat"],
                          rs["FrameRate"], rs["AudioCodec"], rs["CustomName"]),
                         ("Rec.709", "Rec.709-A", "SeparateFile", 23.976, "aac",
                          "SW001_Guest_01_example-clip_16x9"))
        self.assertEqual(self.project.fmt, {"format": "mp4", "codec": "H264"})  # put back
        self.assertEqual((self.resolve.page, self.project.current), ("cut", self.here))
        self.assertNotIn("StartRendering", [c[1] for c in rf.CALLS])
        self.assertEqual(len(self.project.jobs), 1)
        self.assertEqual(rs["DataBurnIn"], "None")
        self.assertNotIn("VideoQuality", r["carried_over"])
        self.assertEqual(rs["VideoQuality"], 60000)
        self.assertIn("render mode Single clip (put back)", r["deliver_changed"])

    def test_the_job_is_queued_in_single_clip_mode_and_the_mode_put_back(self):
        self.project.render_mode = 0  # Individual clips, as left after dailies
        modes = []
        add = self.project.AddRenderJob

        def add_and_note():
            modes.append(self.project.render_mode)
            return add()
        self.project.AddRenderJob = add_and_note
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 0, r)
        self.assertEqual(modes, [1])
        self.assertEqual(self.project.render_mode, 0)  # put back
        self.assertEqual(r["warnings"], [])

    def test_the_guard_names_the_settings_resolve_cannot_read_back(self):
        dry, r = self.twice()
        g = r["render_guard"]
        self.assertEqual(g["mismatched"], [])
        self.assertIn("AudioSampleRate", g["unrestorable"])
        self.assertIn("SelectAllFrames", g["hand_reset"])
        self.assertEqual(r["warnings"], [])  # true on every queue, so not a warning

    def test_a_render_mode_that_does_not_take_queues_nothing(self):
        self.project.render_mode = 0
        self.project.stuck_mode = True  # SetCurrentRenderMode says yes, the mode stays 0
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 1)
        self.assertIn("Single clip", r["warnings"][0])
        self.assertEqual(self.project.jobs, [])
        self.assertEqual(self.project.fmt, {"format": "mp4", "codec": "H264"})

    def test_one_job_per_destination_each_named_for_it(self):
        names = []
        for key in ("youtube_16x9", "youtube_16x9_hd", "linkedin_16x9", "substack_16x9"):
            parts = {**CLIP, "slug": key.replace("_", "-")}
            names.append(self.twice(dest=key, parts=parts)[1]["job"]["OutputFilename"])
        for key, tl in (("linkedin_9x16", "Clip 9x16 [auto]"), ("linkedin_1x1", "Clip 1x1 [auto]"),
                       ("social_9x16", "Clip 9x16 [auto]")):
            r = self.twice(dest=key, timeline=tl)[1]
            self.assertEqual(r["exit_status"], 0, r)
            names.append(r["job"]["OutputFilename"])
        r = self.twice(dest="client_master", timeline="Bare [auto]",
                       parts={"client": "Client", "slug": "example-slug"})[1]
        names.append(r["job"]["OutputFilename"])
        self.assertEqual((r["job"]["FormatWidth"], r["job"]["FormatHeight"]), (1920, 800))
        self.assertEqual(r["job"]["AudioBitDepth"], 24)
        self.assertEqual(self.project.render_settings["ExportSubtitle"], False)
        self.assertEqual(len(set(names)), 7)
        self.assertIn("SW001_Guest_01_example-clip_9x16.mp4", names)
        self.assertIn("Client_example-slug_master.mov", names)

    def test_one_clip_to_every_16x9_platform_in_one_target_folder(self):
        # One name per aspect, one subfolder per destination: no collision.
        outputs = []
        for key in ("youtube_16x9", "youtube_16x9_hd", "linkedin_16x9", "substack_16x9"):
            r = self.twice(dest=key)[1]
            self.assertEqual(r["exit_status"], 0, r)
            outputs.append(r["output"])
        self.assertEqual({os.path.basename(o) for o in outputs},
                         {"SW001_Guest_01_example-clip_16x9.mp4"})
        self.assertEqual([os.path.basename(os.path.dirname(o)) for o in outputs],
                         ["youtube_16x9", "youtube_16x9_hd", "linkedin_16x9", "substack_16x9"])
        self.assertEqual(len(self.project.jobs), 4)

    def test_a_subfolder_taken_by_a_file_is_refused(self):
        open(os.path.join(self.out, "youtube_16x9"), "w").close()
        with self.assertRaisesRegex(workflows.Refused, "not a folder"):
            self.queue(dry_run=True)

    def test_a_subfolder_that_is_a_link_is_refused(self):
        # A link would send the render past the mount and git checks on the target.
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, os.path.join(self.out, "youtube_16x9"))
        with self.assertRaisesRegex(workflows.Refused, "is a link"):
            self.queue(dry_run=True)

    def test_a_queue_that_raises_leaves_no_folder_behind(self):
        def boom(*a):
            raise RuntimeError("Resolve went away")
        dry = self.queue(dry_run=True)
        with mock.patch.object(render, "queue_destination_job", boom):
            with self.assertRaisesRegex(RuntimeError, "went away"):
                self.queue(expect_sha=dry["plan_sha"])
        self.assertFalse(os.path.exists(os.path.join(self.out, "youtube_16x9")))

    def test_timeline_size_falls_back_to_the_project(self):
        r = self.queue(dest="client_master", timeline="Clip [auto]", dry_run=True,
                       parts={"client": "Client", "slug": "s"})
        self.assertEqual((r["settings"][0]["settings"]["FormatWidth"],
                          r["settings"][0]["settings"]["FormatHeight"]), (3840, 2160))

    def test_an_old_overlay_that_still_has_render_presets_queues_the_same_job(self):
        overlay = os.path.join(self.dir, "old-overlay.json")
        with open(overlay, "w", encoding="utf-8") as f:
            json.dump({"render_presets": {"master": {"name": "Master ProRes", "suffix": "_master",
                                                     "format": "mov", "codec": "ProRes422HQ"}}}, f)
        old = rpconfig.load_config(overlay, strict=True)  # read without complaint
        plain = self.queue(dry_run=True)
        kept = workflows.queue_render(self.resolve, P, "Clip [auto]", output_dir=self.out,
                                      destination="youtube_16x9", name_parts=CLIP, config=old,
                                      dry_run=True)
        self.assertEqual(kept["plan_sha"], plain["plan_sha"])
        self.assertEqual((kept["output"], kept["settings"]), (plain["output"], plain["settings"]))

    def test_stale_sha_is_refused(self):
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.queue(expect_sha="0" * 64)
        self.assertEqual(self.project.jobs, [])


class TestYoutubeMusicDestination(Base):
    """youtube_16x9_music: youtube_16x9 for a music-only montage, as social_9x16_music is social_9x16's."""

    def test_it_validates_and_differs_from_youtube_16x9_only_in_captions_naming_and_tail(self):
        d = deliver.destination(self.config, "youtube_16x9_music")
        self.assertEqual(deliver.destination_problems(d), [])
        self.assertEqual((d["captions"], d["naming"], d["tail_fade"]), ("none", "montage", True))
        yt = deliver.destination(self.config, "youtube_16x9")
        same = {k for k in d if k not in ("name", "naming", "captions", "key", "subfolder", "tail_fade")}
        self.assertEqual({k: d[k] for k in same}, {k: yt[k] for k in same})

    def test_the_repo_config_and_the_built_in_default_agree(self):
        repo = rpconfig.load_config(rpconfig.CONFIG_PATH_DEFAULT, strict=True)
        self.assertEqual(repo["destinations"]["youtube_16x9_music"],
                         rpconfig.DEFAULT_CONFIG["destinations"]["youtube_16x9_music"])


class TestMusicDestination(Base):
    """social_9x16_music: a music-only montage, no captions, no frame rate floor."""

    def setUp(self):
        super().setUp()
        clip = rf.Clip("P1.MOV", "clip-1", {"File Path": "/w/P1.MOV"})
        self.music = rf.Timeline("Music 9x16 [auto]", "tl-music", "24", tracks={
            "video": [[rf.Item("P1.MOV", 86400, 86500, clip)]],
            "audio": [[rf.Item("P1.MOV", 86400, 86500, clip, nodes=None)]]},
            settings={"timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920"})
        self.project.add(self.music)

    def test_it_validates_and_differs_from_social_9x16_only_in_captions_floor_and_tail(self):
        d = deliver.destination(self.config, "social_9x16_music")
        self.assertEqual(deliver.destination_problems(d), [])
        self.assertEqual((d["captions"], d.get("min_fps"), d["loudness"]["integrated_lufs"]),
                         ("none", None, -14.0))
        self.assertEqual((d["resolution"], d["audio"]["codec"], d["audio"]["sample_rate"],
                          d["audio"]["bitrate_kbps"]),
                         ({"width": 1080, "height": 1920}, "aac", 48000, 320))
        self.assertIs(d["tail_fade"], True)  # its music is baked with a fade (musicbed)
        social = deliver.destination(self.config, "social_9x16")
        same = {k for k in d if k not in ("name", "naming", "captions", "min_fps", "key",
                                          "subfolder", "tail_fade")}
        self.assertEqual({k: d[k] for k in same}, {k: social[k] for k in same})

    def test_the_repo_config_and_the_built_in_default_agree(self):
        repo = rpconfig.load_config(rpconfig.CONFIG_PATH_DEFAULT, strict=True)
        self.assertEqual(repo["destinations"]["social_9x16_music"],
                         rpconfig.DEFAULT_CONFIG["destinations"]["social_9x16_music"])

    def test_a_timeline_with_no_captions_queues_with_no_fps_warning(self):
        dry, r = self.twice(dest="social_9x16_music", timeline="Music 9x16 [auto]", parts=MONTAGE)
        self.assertEqual(r["exit_status"], 0, r)
        self.assertEqual(r["job"]["OutputFilename"], "Client_example-montage_9x16.mp4")
        self.assertEqual(self.project.render_settings["ExportSubtitle"], False)
        self.assertFalse([w for w in r["warnings"] if "fps" in w], r["warnings"])
        self.assertIsNone(r["sidecar"])

    def test_social_9x16_still_wants_captions_on_the_same_timeline(self):
        with self.assertRaisesRegex(workflows.Refused, "no subtitle track"):
            self.queue(dest="social_9x16", timeline="Music 9x16 [auto]", dry_run=True)

    @needs_ffmpeg
    def test_delivercheck_does_not_warn_on_24_fps_or_missing_captions(self):
        with tempfile.TemporaryDirectory() as d:
            path = make(os.path.join(d, "Client_example-montage_9x16.mp4"), size="36x64",
                        rate="24", lufs=-14.0)
            r = dc.check(path, tiny("social_9x16_music"), loudness=False)
        s = statuses(r)
        self.assertEqual((s["captions"], s["fps_floor"]), (dc.PASS, dc.SKIP), dc.format_report(r))
        self.assertEqual((s["name"], r["status"]), (dc.PASS, "pass"), dc.format_report(r))

    def test_the_clip_parts_no_longer_name_it(self):
        with self.assertRaisesRegex(workflows.Refused, "missing client; not used: "
                                    "episode, guest, index, show"):
            self.queue(dest="social_9x16_music", timeline="Music 9x16 [auto]", dry_run=True)

    def test_the_aspect_is_not_a_name_part(self):
        # the aspect comes from the destination, never from the parts (a guard: the old clip rule
        # refused it too)
        with self.assertRaisesRegex(workflows.Refused, "not used: aspect"):
            self.queue(dest="social_9x16_music", timeline="Music 9x16 [auto]",
                       parts={**MONTAGE, "aspect": "16x9"}, dry_run=True)


class TestClientPrefixWarning(Base):
    """A second spelling of the client in one project's folders is a warning, never a refusal."""

    def setUp(self):
        super().setUp()
        clip = rf.Clip("P1.MOV", "clip-1", {"File Path": "/w/P1.MOV"})
        self.project.add(rf.Timeline("Music 9x16 [auto]", "tl-music", "24", tracks={
            "video": [[rf.Item("P1.MOV", 86400, 86500, clip)]],
            "audio": [[rf.Item("P1.MOV", 86400, 86500, clip, nodes=None)]]},
            settings={"timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920"}))

    def put(self, *parts):
        path = os.path.join(self.out, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()

    def montage(self, **kw):
        return self.queue(dest="social_9x16_music", timeline="Music 9x16 [auto]", parts=MONTAGE,
                          **kw)

    def drift(self, r):
        return [w for w in r["warnings"] if "client prefix" in w]

    def test_a_sibling_destination_folder_with_another_prefix_warns_and_still_queues(self):
        self.put("client_master", "ClientCo_earlier-slug_master.mov")
        dry = self.montage(dry_run=True)
        self.assertEqual(len(self.drift(dry)), 1, dry["warnings"])
        self.assertIn("'ClientCo'", self.drift(dry)[0])
        self.assertIn("this job's is 'Client'", self.drift(dry)[0])
        r = self.montage(expect_sha=dry["plan_sha"])
        self.assertEqual(r["exit_status"], 0, r)
        self.assertEqual(len(self.drift(r)), 1, r["warnings"])
        self.assertEqual(len(self.project.jobs), 1)

    def test_the_warning_does_not_move_the_plan_sha(self):
        before = self.montage(dry_run=True)["plan_sha"]
        self.put("client_master", "ClientCo_earlier-slug_master.mov")
        self.assertEqual(self.montage(dry_run=True)["plan_sha"], before)

    def test_a_master_job_is_warned_by_a_montage_file_and_the_target_folder(self):
        self.put("social_9x16_music", "ClientCo_one_9x16.mp4")
        r = self.queue(dest="client_master", timeline="Bare [auto]",
                       parts={"client": "Client", "slug": "example-slug"}, dry_run=True)
        self.assertIn("'ClientCo'", self.drift(r)[0])

    def test_one_prefix_clip_jobs_and_stray_files_are_quiet(self):
        self.put("client_master", "Client_earlier-slug_master.mov")
        self.put("client_master", "IMG_0001.mov")
        self.assertEqual(self.drift(self.montage(dry_run=True)), [])
        self.put("youtube_16x9", "ClientCo_earlier-slug_master.mov")
        self.assertEqual(self.drift(self.queue(dry_run=True)), [])  # a clip name has no client

    def test_through_the_tool_the_warning_is_in_the_result(self):
        tool = REG.get("queue_render")
        self.put("client_master", "ClientCo_earlier-slug_master.mov")
        args = schema.coerce(tool.input_schema, {
            "project": P, "timeline": "Music 9x16 [auto]", "destination": "social_9x16_music",
            "name": dict(MONTAGE), "target_dir": self.out})
        self.assertEqual(schema.validate(tool.input_schema, args), [])
        r = tool.handler(schema.with_defaults(tool.input_schema, args),
                         ToolContext(session=rf.Session(self.resolve)))
        self.assertEqual(len(self.drift(r)), 1, r["warnings"])
        self.assertIn("Client_example-montage_9x16.mp4", r["output"])


class TestRefusals(Base):
    def test_a_codec_or_format_resolve_does_not_offer_names_what_it_does(self):
        # The refusal names the choices, so no separate listing command is needed.
        dest = {"name": "x", "format": "mp4", "codec": "DNxHR"}
        r = render.queue_destination_job(self.project, dest, [])
        self.assertIn("Resolve offers H264, H265. Nothing was queued.", r["error"])
        r = render.queue_destination_job(self.project, {**dest, "format": "avi"}, [])
        self.assertIn("Resolve offers mov (QuickTime), mp4 (MP4). Nothing was queued.", r["error"])
        self.assertEqual((r["job_id"], self.project.jobs, rf.mutating_calls()), (None, [], []))

    def test_a_timeline_of_another_shape_is_refused(self):
        cases = (("linkedin_9x16", "Clip [auto]", "portrait"),    # 3840x2160, the project's
                 ("linkedin_1x1", "Clip [auto]", "square"),
                 ("youtube_16x9", "Clip 9x16 [auto]", "landscape"),
                 ("linkedin_16x9", "Clip 1x1 [auto]", "landscape"),
                 ("linkedin_9x16", "Clip 1x1 [auto]", "portrait"),
                 ("social_9x16", "Clip [auto]", "portrait"))
        for key, tl, shape in cases:
            with self.subTest(dest=key, timeline=tl):
                with self.assertRaisesRegex(workflows.Refused, f"{shape}.*with bars"):
                    self.queue(dest=key, timeline=tl, dry_run=True)
        self.assertEqual((self.project.jobs, rf.mutating_calls()), ([], []))

    def test_the_same_orientation_must_still_match_within_one_percent(self):
        self.project.add(self.shaped("DCI [auto]", "tl-dci", 4096, 2160))
        with self.assertRaisesRegex(workflows.Refused, "1.896:1.*1.778:1"):
            self.queue(timeline="DCI [auto]", dry_run=True)
        self.project.add(self.shaped("Near [auto]", "tl-near", 1920, 1088))  # 0.7% off
        r = self.queue(timeline="Near [auto]", dry_run=True)
        self.assertEqual(r["timeline"]["size"], [1920, 1088])

    def test_an_unreadable_timeline_size_is_refused_for_a_fixed_size(self):
        self.project.settings.pop("timelineResolutionWidth")
        with self.assertRaisesRegex(workflows.Refused, "could not be read"):
            self.queue(dry_run=True)

    def test_captions_without_a_subtitle_track(self):
        with self.assertRaisesRegex(workflows.Refused, "no subtitle track"):
            self.queue(timeline="Bare [auto]", dry_run=True)
        with self.assertRaisesRegex(workflows.Refused, "no subtitle track"):
            self.queue(dest="linkedin_9x16", timeline="Bare [auto]", dry_run=True)
        self.wide.tracks["subtitle"] = [[]]
        with self.assertRaisesRegex(workflows.Refused, "empty"):
            self.queue(dry_run=True)

    def test_captions_only_on_a_disabled_track(self):
        self.wide.disabled.add(("subtitle", 1))
        # Not current, so the dry run cannot read the switch and says so ...
        dry = self.queue(dry_run=True)
        self.assertTrue(any("checked when the job is queued" in w for w in dry["warnings"]))
        # ... and the real queue reads it once the timeline is current, and refuses.
        with self.assertRaisesRegex(workflows.Refused, "disabled track.*Nothing was queued"):
            self.queue(expect_sha=dry["plan_sha"])
        self.assertEqual(self.project.jobs, [])
        self.assertFalse(os.path.exists(os.path.join(self.out, "youtube_16x9")))
        self.assertIs(self.project.current, self.here)  # the UI is put back
        # When it is the current timeline, the dry run reads the switch itself.
        self.project.current = self.wide
        with self.assertRaisesRegex(workflows.Refused, "disabled track"):
            self.queue(dry_run=True)
        self.wide.tracks["subtitle"].append(
            [rf.Item("Subtitle 2", 86400, 86424, None, nodes=None)])
        r = self.queue(dry_run=True)
        self.assertEqual(r["timeline"]["subtitle_tracks"], [1])
        self.assertEqual(r["timeline"]["subtitle_tracks_disabled"], [1])

    def test_a_timeline_that_is_not_current_is_not_read_as_all_disabled(self):
        # Resolve 21.0.4.5 reports every track of a non-current timeline as off
        # (spike 19); that must not refuse captions that are really on.
        self.assertIsNot(self.project.current, self.wide)
        self.assertIs(self.wide.GetIsTrackEnabled("video", 1), False)
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 0, r)
        self.assertEqual(len(self.project.jobs), 1)

    def test_a_queued_job_that_hides_its_output_is_named(self):
        # A job without TargetDir/OutputFilename cannot be compared for a clash.
        self.project.jobs.append({"JobId": "j-old"})
        r = self.queue(dry_run=True)
        self.assertTrue(any("j-old" in w and "could not be checked" in w
                            for w in r["warnings"]), r["warnings"])

    def test_existing_file_or_sidecar_or_queued_job(self):
        os.makedirs(os.path.join(self.out, "youtube_16x9"))
        name = os.path.join(self.out, "youtube_16x9", "SW001_Guest_01_example-clip_16x9")
        open(name + ".mp4", "w").close()
        with self.assertRaisesRegex(workflows.Refused, "already exists"):
            self.queue(dry_run=True)
        os.remove(name + ".mp4")
        open(name + ".srt", "w").close()
        with self.assertRaisesRegex(workflows.Refused, "caption file"):
            self.queue(dry_run=True)
        os.remove(name + ".srt")
        self.twice()
        with self.assertRaisesRegex(workflows.Refused, "render queue"):
            self.queue(dry_run=True)

    def test_folder_rules(self):
        with self.assertRaisesRegex(workflows.Refused, "does not exist"):
            self.queue(out=os.path.join(self.dir, "nope"), dry_run=True)
        repo = os.path.join(self.dir, "repo")
        os.makedirs(os.path.join(repo, ".git"))
        with self.assertRaisesRegex(workflows.Refused, "git working tree"):
            self.queue(out=repo, dry_run=True)
        volumes = os.path.join(self.dir, "Volumes")
        leftover = os.path.join(volumes, "Work", "renders")
        os.makedirs(leftover)
        with self.assertRaisesRegex(workflows.Refused, "not mounted"):
            self.queue(out=leftover, volumes_root=volumes, dry_run=True)
        with self.assertRaisesRegex(workflows.Refused, "no target folder"):
            self.queue(out=None, dry_run=True)

    def test_names_destinations_and_a_running_render(self):
        with self.assertRaisesRegex(workflows.Refused, "guest"):
            self.queue(parts={**CLIP, "guest": "Two Words"}, dry_run=True)
        with self.assertRaisesRegex(workflows.Refused, "unknown destination"):
            self.queue(dest="tiktok", dry_run=True)
        self.project.rendering = True
        with self.assertRaisesRegex(workflows.Refused, "render is running"):
            self.queue(dry_run=True)

    def test_wrong_project_is_refused(self):
        with self.assertRaises(api.ProjectChanged):
            workflows.queue_render(self.resolve, "Other", "Clip [auto]", output_dir=self.out,
                                   destination="youtube_16x9", name_parts=CLIP,
                                   config=self.config, dry_run=True)

    def test_a_refused_required_setting_queues_nothing(self):
        self.project.refuse = {"GammaTag"}
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 1)
        self.assertIn("GammaTag", r["warnings"][0])
        self.assertEqual(self.project.jobs, [])
        # the folder the run made is removed again: nothing was queued into it
        self.assertIsNone(r["made_folder"])
        self.assertFalse(os.path.exists(os.path.join(self.out, "youtube_16x9")))
        self.assertEqual(self.project.fmt, {"format": "mp4", "codec": "H264"})

    def test_a_refused_optional_setting_is_a_warning(self):
        self.project.refuse = {"NetworkOptimization"}
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 0)
        self.assertTrue(any("NetworkOptimization" in w for w in r["warnings"]))
        self.assertEqual(len(self.project.jobs), 1)

    def test_a_codec_resolve_does_not_offer_queues_nothing(self):
        self.config["destinations"]["youtube_16x9"]["codec"] = "AV1"
        self.config["destinations"]["youtube_16x9"]["codec_fallbacks"] = []
        dry, r = self.twice()
        self.assertEqual(r["exit_status"], 1)
        self.assertIn("not offered", r["warnings"][0])
        self.assertEqual(self.project.jobs, [])


class TestReadback(unittest.TestCase):
    def test_exact_loose_and_unverified(self):
        job = {"TargetDir": "/out/", "OutputFilename": "a.mp4", "FormatWidth": "1920",
               "FrameRate": "25", "VideoCodec": "H.265", "AudioCodec": "Linear PCM"}
        problems, warnings, unverified = render.readback_report(
            job, {"TargetDir": "/out", "OutputFilename": "a.mp4", "FormatWidth": 1080,
                  "FrameRate": 25.0, "AudioSampleRate": 48000},
            {"VideoCodec": ["H265", "H.265"], "AudioCodec": ["lpcm"], "VideoFormat": ["mp4"]})
        self.assertEqual(problems, ["FormatWidth: queued '1920', expected 1080"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("AudioCodec", warnings[0])
        self.assertEqual(unverified, ["AudioSampleRate", "VideoFormat"])

    def test_frame_rate_allows_for_how_resolve_writes_it(self):
        for got in ("23.976023", "23.976", 23.976, "23.976 DF"):
            with self.subTest(got=got):
                self.assertEqual(render.readback_report({"FrameRate": got},
                                                        {"FrameRate": 23.976}, {})[0], [])
        self.assertEqual(render.readback_report({"FrameRate": "29.97 DF"},
                                                {"FrameRate": 29.97}, {})[0], [])
        for got in ("24", "25", "fast"):
            with self.subTest(got=got):
                self.assertEqual(len(render.readback_report({"FrameRate": got},
                                                            {"FrameRate": 23.976}, {})[0]), 1)

    def test_a_trailing_slash_and_a_number_as_text_are_the_same(self):
        job = {"TargetDir": "/out/", "FormatWidth": "3840", "FormatHeight": 2160.0}
        problems, warnings, unverified = render.readback_report(
            job, {"TargetDir": "/out", "FormatWidth": 3840, "FormatHeight": 2160}, {})
        self.assertEqual((problems, warnings, unverified), ([], [], []))
        self.assertEqual(len(render.readback_report({"TargetDir": "/out"},
                                                    {"TargetDir": "/elsewhere"}, {})[0]), 1)

    def test_queued_outputs(self):
        project = rf.Project(jobs=[{"JobId": "j1", "TargetDir": "/a", "OutputFilename": "b.mp4"},
                                   {"JobId": "j2"}])
        self.assertEqual(render.queued_outputs(project), {os.path.realpath("/a/b.mp4")})
        self.assertEqual(render.unreported_jobs(project), ["j2"])


class TestMCP(Base):
    """queue_render with a destination, as the protocol calls it."""

    def call(self, args):
        tool = REG.get("queue_render")
        args = schema.coerce(tool.input_schema, {"project": P, "timeline": "Clip [auto]",
                                                 **args})
        errors = schema.validate(tool.input_schema, args)
        if errors:
            raise AssertionError(errors)
        return tool.handler(schema.with_defaults(tool.input_schema, args),
                            ToolContext(session=rf.Session(self.resolve)))

    def args(self, **kw):
        return {"destination": "linkedin_16x9", "name": dict(CLIP), "target_dir": self.out, **kw}

    def journal(self):
        path = os.environ["RPRESOLVE_MCP_JOURNAL"]
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line)["event"] for line in f]

    def test_dry_run_then_real_run(self):
        dry = self.call(self.args())
        self.assertIn("would queue 'Clip [auto]' for LinkedIn 16:9", dry["summary"])
        self.assertIn("sidecar SW001_Guest_01_example-clip_16x9.srt", dry["summary"])
        self.assertIn(dry["plan_sha"], dry["summary"])
        self.assertIn("subfolder 'linkedin_16x9' is added under the target folder", dry["summary"])
        self.assertIn("render mode Single clip (put back)", dry["summary"])
        self.assertIn("VideoQuality", dry["summary"].split("as it stands:")[1])
        self.assertEqual((self.project.jobs, self.journal()), ([], []))
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            self.call(self.args(dry_run=False))
        real = self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual(real["exit_status"], 0, real["summary"])
        self.assertIn("NOT started", real["summary"])
        self.assertIn("GammaTag", real["summary"])  # named as unverified
        self.assertEqual(real["job"]["OutputFilename"], "SW001_Guest_01_example-clip_16x9.mp4")
        self.assertEqual(self.journal(), ["started", "finished"])
        self.assertEqual(real["journal"]["path"], os.environ["RPRESOLVE_MCP_JOURNAL"])
        self.assertNotIn("StartRendering", [c[1] for c in rf.CALLS])

    def test_social_dry_run_warns_under_the_fps_floor_and_still_queues(self):
        a = self.args(destination="social_9x16")
        a["timeline"] = "Clip 9x16 [auto]"  # 23.976
        dry = self.call(a)
        self.assertTrue(any("fps floor" in w for w in dry["warnings"]), dry["warnings"])
        real = self.call({**a, "dry_run": False, "plan_sha": dry["plan_sha"]})
        self.assertEqual(real["exit_status"], 0, real["summary"])
        self.assertEqual(real["plan_sha"], dry["plan_sha"])

    def test_no_fps_warning_at_the_floor_or_on_a_destination_without_one(self):
        self.tall.fps = "29.97"
        a = {**self.args(destination="social_9x16"), "timeline": "Clip 9x16 [auto]"}
        self.assertFalse([w for w in self.call(a)["warnings"] if "fps floor" in w])
        a = {**self.args(destination="linkedin_9x16"), "timeline": "Clip 9x16 [auto]"}
        self.tall.fps = "23.976"
        self.assertFalse([w for w in self.call(a)["warnings"] if "fps floor" in w])

    def test_a_mismatch_says_the_job_is_still_queued(self):
        add = self.project.AddRenderJob

        def add_then_differ():
            jid = add()
            self.project.jobs[-1]["FormatWidth"] = 1280
            return jid
        self.project.AddRenderJob = add_then_differ
        dry = self.call(self.args())
        r = self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual(r["exit_status"], 1)
        self.assertTrue(r["summary"].startswith("queued job job-1 but Resolve holds different "
                                                "values: FormatWidth"), r["summary"])
        self.assertIn("remove it or check it before rendering", r["summary"])
        self.assertNotIn("FAILED", r["summary"])
        self.assertEqual([j["JobId"] for j in self.project.jobs], ["job-1"])

    def test_failed_means_nothing_was_queued(self):
        self.project.refuse = {"GammaTag"}
        dry = self.call(self.args())
        r = self.call(self.args(dry_run=False, plan_sha=dry["plan_sha"]))
        self.assertEqual(r["exit_status"], 1)
        self.assertTrue(r["summary"].startswith("queue_render FAILED, nothing queued: "),
                        r["summary"])
        self.assertEqual(self.project.jobs, [])

    def test_a_destination_is_required_and_the_preset_arguments_are_gone(self):
        # destination or destinations: the schema cannot say "one of", so the handler does
        with self.assertRaisesRegex(ValueError, "either destination"):
            self.call({"target_dir": self.out})
        for gone in ({"preset": "master"}, {"output_dir": self.out}, {"custom_name": "x"}):
            with self.subTest(gone=gone):
                with self.assertRaisesRegex(AssertionError, "unknown property"):
                    self.call(self.args(**gone))
        # the destination form needs no preset, so a bare one is refused, not queued
        with self.assertRaisesRegex(AssertionError, "unknown property 'preset'"):
            self.call({"preset": "master", "output_dir": self.out})
        self.assertEqual((self.project.jobs, rf.CALLS, self.journal()), ([], [], []))

    def test_schema_and_argument_refusals(self):
        for bad in ({"name": {**CLIP, "slug": "Bad Slug"}},
                    {"name": {**CLIP, "index": 0}}, {"name": {**CLIP, "extra": "x"}}):
            with self.subTest(bad=bad):
                with self.assertRaises(AssertionError):
                    self.call(self.args(**bad))
        with self.assertRaisesRegex(ValueError, "absolute"):
            self.call(self.args(target_dir="relative/out"))
        # destinations are checked when called, against the config as it is then
        with self.assertRaisesRegex(workflows.Refused, "unknown destination 'tiktok'"):
            self.call(self.args(destination="tiktok"))
        with self.assertRaisesRegex(workflows.Refused, "missing guest"):
            self.call(self.args(name={k: v for k, v in CLIP.items() if k != "guest"}))
        with self.assertRaisesRegex(workflows.Refused, "no subtitle track"):
            self.call(self.args(timeline="Bare [auto]"))

    def test_an_overlay_can_carry_the_target_folder(self):
        overlay = os.path.join(self.dir, "overlay.json")
        with open(overlay, "w", encoding="utf-8") as f:
            json.dump({"destinations": {"linkedin_16x9": {"target_dir": self.out}}}, f)
        args = {k: v for k, v in self.args().items() if k != "target_dir"}
        with mock.patch.dict(os.environ, {"RPRESOLVE_CONFIG": overlay}):
            r = self.call(args)
        self.assertEqual(os.path.dirname(r["output"]), os.path.join(self.out, "linkedin_16x9"))
        # subfolder null in an overlay renders straight into the target folder
        with open(overlay, "w", encoding="utf-8") as f:
            json.dump({"destinations": {"linkedin_16x9": {"target_dir": self.out,
                                                           "subfolder": None}}}, f)
        with mock.patch.dict(os.environ, {"RPRESOLVE_CONFIG": overlay}):
            r = self.call({**args, "dry_run": True})
        self.assertEqual(os.path.dirname(r["output"]), self.out)
        with mock.patch.dict(os.environ, {"RPRESOLVE_CONFIG": overlay + ".missing"}):
            with self.assertRaisesRegex(ValueError, "not a file"):
                self.call(args)
        with self.assertRaisesRegex(workflows.Refused, "no target folder"):
            self.call(args)

    def test_an_overlay_that_does_not_parse_stops_the_tool(self):
        overlay = os.path.join(self.dir, "overlay.json")
        with open(overlay, "w", encoding="utf-8") as f:
            f.write('{"destinations": {"linkedin_16x9": {"target_dir": "%s"},}}' % self.out)
        media = os.path.join(self.dir, "SW001_Guest_01_example-clip_16x9.mp4")
        open(media, "w").close()
        check = REG.get("deliver_check")
        # Resolve must never be reached: any use of the session fails the test where it
        # happens, and the call counts are asserted too.
        reached = AssertionError("the tool reached Resolve with an overlay it could not read")
        with mock.patch.object(rf.Session, "get", side_effect=reached) as get, \
                mock.patch.object(rf.Session, "project", side_effect=reached) as project, \
                mock.patch.dict(os.environ, {"RPRESOLVE_CONFIG": overlay}):
            with self.assertRaisesRegex(ValueError, "RPRESOLVE_CONFIG.*could not read"):
                tools_offline.deliver_config()
            with self.assertRaisesRegex(ValueError, "could not read"):
                self.call(self.args())
            with self.assertRaisesRegex(ValueError, "could not read"):
                self.call(self.args(dry_run=False, plan_sha="0" * 64))
            with self.assertRaisesRegex(ValueError, "could not read"):
                check.handler(schema.with_defaults(check.input_schema, {
                    "file": media, "destination": "linkedin_16x9"}), ToolContext())
        self.assertEqual((get.call_count, project.call_count), (0, 0))
        self.assertEqual((self.project.jobs, rf.CALLS, self.journal()), ([], [], []))

    def test_the_tool_list(self):
        names = [t.name for t in REG.list()]
        self.assertEqual(len(names), 90)  # card_show, card_check, card_set and sheets, plus link_proxies, camera_sound, 28, plus the seven offline tools of VP-18, plus ograf_template_check, import_timeline, apply_effect, edit_methods, vertical_apply, assemble_timeline, set_current_timeline, notes, shotlist, watch and transform_apply, plus clip_keywords, plus cdl_apply, copy_grade, color_versions and export_frame, plus camera_bins, plus retag_input_space, plus save_powergrade, plus balance, plus music, smart_reframe, normalize_audio, quick_export_review, create_project and audio_state, plus item_effects and item_effect_set, plus node_set, plus export_thumbnails, plus auto_color, plus export_lut and validate_dctl, plus magic_mask, plus output_blanking, plus copy_attributes, plus still_albums and list_still_albums, plus settings_set, plus job_status, plus clip_transcription, plus clip_state, plus motion_deblur, plus list_extras_packages and extras_package, plus insert_generator and scene_cuts, plus render_job_delete
        for name in ("deliver_check", "deliver_captions", "deliver_fix_loudness", "create_captions", "reframe_plan"):
            self.assertIn(name, names)
        for name in ("deliver_captions", "create_captions"):
            self.assertFalse(REG.get(name).annotations["readOnlyHint"], name)
            self.assertTrue(REG.get(name).input_schema["properties"]["dry_run"]["default"])
        schema_ = REG.get("queue_render").input_schema
        self.assertEqual(schema_["required"], ["project", "timeline"])  # destination or destinations
        for gone in ("preset", "output_dir", "custom_name"):
            self.assertNotIn(gone, schema_["properties"])
        self.assertNotIn("preset", REG.get("queue_render").description.lower())
        self.assertNotIn("enum", schema_["properties"]["destination"])
        self.assertIn("client_master", schema_["properties"]["destination"]["description"])
        self.assertTrue(REG.get("deliver_check").annotations["readOnlyHint"])


if __name__ == "__main__":
    unittest.main()
