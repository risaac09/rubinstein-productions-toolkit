"""
Tests for motion_deblur (rpresolve.resolve21.motion_deblur), through the MCP server against the
shared Resolve fakes: every option is sent as planned, the new clip is found by the pool before
and after, its file is checked on disk, and the source and the other clips are read again. What
cannot be known (where the file lands, whether the render is done) is said.

RemoveMotionBlur answers as the 21.2 stub says and is not run live.

Run: /usr/bin/python3 -m unittest tests.test_motion_deblur
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import resolve21, snapshot, workflows  # noqa: E402
from rpresolve.mcp import schema  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402
from test_reframe_apply import P, REG  # noqa: E402

TOOL = "motion_deblur"
OPTIONS = {"FileName": "%{Source Name} sharp", "Format": "mov", "Codec": "ProRes422HQ",
           "UseExtremeMode": False, "UseMarkInMarkOut": False, "RenderAtSourceRes": True,
           "UseMoreGpuMemory": False}


class DClip(rf.Clip):
    """A pool clip with the stub's RemoveMotionBlur: it writes a file and adds a clip."""

    marks, before_return = None, None

    def GetMarkInOut(self): return dict(self.marks or {})

    def RemoveMotionBlur(self, options):
        rf.CALLS.append(("Clip", "RemoveMotionBlur", (dict(options),)))
        stem = options["FileName"].replace("%{Source Name}", os.path.splitext(self.name)[0])
        path = os.path.join(self.renders, stem + "." + options["Format"])
        with open(path, "wb") as f:
            f.write(b"deblurred")
        new = rf.Clip(os.path.basename(path), "clip-new", {**self.props, "File Path": path})
        self.bin.clips.append(new)
        return self.before_return(new) if self.before_return else new


class TestMotionDeblur(tpt.Base):
    def setUp(self):
        super().setUp()
        self.media, self.renders = (os.path.join(self.dir, d) for d in ("card", "renders"))
        for d in (self.media, self.renders):
            os.mkdir(d)
        path = os.path.join(self.media, "take.mov")
        Path(path).write_bytes(b"source")
        self.clip = DClip("take.mov", "clip-t", {
            "File Path": path, "Type": "Video + Audio", "FPS": 25.0, "Frames": "150",
            "Resolution": "1920x1080", "Video Codec": "H.264"})
        self.bin = self.clip.bin = rf.Folder("Master", [self.clip, self.a])
        self.clip.renders = self.renders
        self.project = rf.Project(timelines=[self.look], current=self.look, root=self.bin)
        self.resolve = rf.Resolve(self.project)
        pause = mock.patch.object(resolve21, "DEBLUR_SETTLE_S", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def args(self, **kw):
        return {"clip": "take.mov", "file_name": "%{Source Name} sharp", "format": "mov",
                "codec": "ProRes422HQ", "extreme": False, "use_marks": False,
                "source_resolution": True, **kw}

    def real(self, **kw):
        return self.run_tool(TOOL, self.args(**kw))[1]

    def calls(self): return [c[2][0] for c in rf.CALLS if c[1] == "RemoveMotionBlur"]

    def test_a_new_clip_is_found_with_its_file_and_the_source_is_read_again(self):
        dry = call(TOOL, self.args(), self.resolve)
        self.assertEqual((rf.mutating_calls(), self.calls(), self.journal()), ([], [], []))
        self.assertEqual((dry["options"], dry["new_clips"]), (OPTIONS, []))
        self.assertIn("the folder is not known", dry["summary"])
        self.assertIn("where Resolve writes the new file is not known", dry["warnings"][0])
        self.assertIn("a cancel does not stop it", dry["warnings"][1])
        with mock.patch.object(snapshot, "project", wraps=snapshot.project) as snap:
            r = self.real()
        self.assertEqual((snap.call_count, self.calls()), (1, [OPTIONS]))
        path = os.path.join(self.renders, "take sharp.mov")
        self.assertEqual([(c["unique_id"], c["path"], c["bytes"], c["Frames"], c["bin"])
                          for c in r["new_clips"]], [("clip-new", path, 9, "150", "Master")])
        self.assertEqual((r["returned"], r["source"], r["leaks"], r["exit_status"]),
                         ({"name": "take sharp.mov", "unique_id": "clip-new"},
                          {"file_same": True, "properties_changed": [], "marks_same": True}, [], 0))
        self.assertIn("size and modification time read the same", r["summary"])
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_the_other_options_are_sent_only_when_given(self):
        self.real(codec="H265", format="mp4", encoder="Native", encoding_profile="Main10",
                  more_gpu_memory=True, extreme=True, use_marks=True, source_resolution=False)
        self.assertEqual(self.calls(), [{
            "FileName": "%{Source Name} sharp", "Format": "mp4", "Codec": "H265",
            "UseExtremeMode": True, "UseMarkInMarkOut": True, "RenderAtSourceRes": False,
            "UseMoreGpuMemory": True, "EncodingProfile": "Main10", "Encoder": "Native"}])

    def test_the_pool_and_the_disk_decide_and_not_the_answer(self):
        self.clip.before_return = lambda new: None  # the clip is there, the call answers nothing
        r = self.real()
        self.assertEqual((r["returned"], len(r["new_clips"]), r["exit_status"]), (None, 1, 0))
        self.bin.clips.pop()

        def says_so(new):
            self.bin.clips.remove(new)
            return new
        self.clip.before_return = says_so
        r = self.real()
        self.assertEqual((r["new_clips"], r["exit_status"]), ([], 1))
        self.assertIn("no new clip is in the media pool", r["summary"])
        self.assertIn("before any retry", r["summary"])

        def dies(new):
            self.bin.clips.remove(new)
            raise RuntimeError("no Studio licence")
        self.clip.before_return = dies
        r = self.real()
        self.assertEqual((r["returned"], r["exit_status"]), ("RuntimeError: no Studio licence", 1))

    def test_a_clip_with_no_file_or_an_old_one_fails(self):
        def empty(new):
            Path(new.props["File Path"]).write_bytes(b"")
        def gone(new):
            os.remove(new.props["File Path"])
        def old(new):
            new.props["File Path"] = self.clip.props["File Path"]
        for change, why in ((empty, "no file on disk"), (gone, "no file on disk"),
                            (old, "a clip of the pool played before")):
            self.clip.before_return = change
            r = self.real()
            self.assertEqual(r["exit_status"], 1)
            self.assertIn(why, r["summary"])
            self.bin.clips.pop()

    def test_a_render_that_is_not_done_a_length_and_a_second_clip_ask_for_a_look(self):
        def grows(seconds):
            with open(os.path.join(self.renders, "take sharp.mov"), "ab") as f:
                f.write(b"more")
        with mock.patch.object(resolve21.time, "sleep", grows):
            r = self.real()
        self.assertEqual(r["exit_status"], 2)
        self.assertIn("still changing size", r["summary"])
        self.bin.clips.pop()

        def short(new):
            new.props["Frames"] = "10"
            self.bin.clips.append(rf.Clip("other", "clip-o", {
                "File Path": new.props["File Path"], "Frames": "150"}))
            self.project.rendering = True
        self.clip.before_return = short
        r = self.real()
        self.assertEqual((r["exit_status"], len(r["review"])), (2, 3))
        for why in ("has 10 frames and the source 150", "2 clips are new", "still renders"):
            self.assertIn(why, r["summary"])

    def test_a_render_state_that_is_not_read_after_the_call_asks_for_a_look(self):
        self.clip.before_return = lambda new: setattr(self.project, "rendering", None)
        r = self.real()
        self.assertEqual((r["exit_status"], r["review"]), (2, [
            "whether Resolve still renders could not be read, so the new file may not be done"]))

    def test_a_changed_source_or_another_clip_that_changed_is_reported(self):
        def rewritten(new):
            Path(self.clip.props["File Path"]).write_bytes(b"source, rewritten")
        self.clip.before_return = rewritten
        r = self.real()
        self.assertEqual((r["source"]["file_same"], r["exit_status"]), (False, 1))
        self.assertIn("THE SOURCE FILE CHANGED", r["summary"])
        self.bin.clips.pop()

        def deleted(new):
            os.rename(self.clip.props["File Path"], self.clip.props["File Path"] + ".x")
        self.clip.before_return = deleted
        r = self.real()
        self.assertEqual((r["source"]["file_same"], r["exit_status"]), (None, 1))
        self.assertIn("WAS NOT READ AGAIN", r["summary"])
        self.bin.clips.pop()
        os.rename(self.clip.props["File Path"] + ".x", self.clip.props["File Path"])

        def tagged(new):
            self.clip.props["Data Level"] = "Full"
            self.clip.marks = {"video": {"in": 1, "out": 2}}
        self.clip.before_return = tagged
        r = self.real()
        self.assertEqual((r["source"], r["exit_status"]), (
            {"file_same": True, "properties_changed": ["Data Level"], "marks_same": False}, 2))
        self.bin.clips.pop()
        self.clip.before_return = lambda new: setattr(self.a, "name", "renamed")
        r = self.real()
        self.assertEqual((r["leaks"], r["exit_status"]), (["Master/A001"], 1))

    def test_a_pool_that_cannot_be_read_after_the_call_says_look_first(self):
        def lost(new):
            self.project.pool.root = None
        self.clip.before_return = lost
        r = self.real()
        self.assertEqual((r["exit_status"], r["source"]), (1, None))
        self.assertIn("could not be read after the call", r["summary"])
        self.assertIn("before any retry", r["summary"])

    def test_refusals(self):
        Path(self.media, "Take Two.MOV").write_bytes(b"x")
        cases = [({"clip": "gone"}, "no clip under"), ({"clip": "A001"}, "not a video clip"),
                 ({"file_name": "a/b"}, "without a folder"), ({"file_name": "..x"}, "a folder"),
                 ({"file_name": "%{Source Name}"}, "'take(.mov)?' is the name of"),
                 ({"file_name": "take two"}, "beside the source"),
                 ({"file_name": "a001"}, "a pool clip"),
                 ({"file_name": "%{Clip Name} x"}, "no other %"),
                 ({"encoding_profile": "Main10"}, "H.264 and H.265 only"),
                 ({"codec": "H.264", "encoder": "Native"}, "H.265 only"),
                 ({"dry_run": False}, "plan_sha")]
        for kw, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call(TOOL, self.args(**kw), self.resolve)
        self.project.rendering = True
        with self.assertRaisesRegex(workflows.Refused, "a render is running"):
            call(TOOL, self.args(), self.resolve)
        self.project.rendering = None
        with self.assertRaisesRegex(workflows.Refused, "whether one is could not be read"):
            call(TOOL, self.args(), self.resolve)
        self.project.rendering = False
        self.clip.RemoveMotionBlur = None  # as Resolve answers a call it lacks
        with self.assertRaisesRegex(workflows.Refused, "this build has no"):
            call(TOOL, self.args(), self.resolve)
        self.clip.props["File Path"] = "/nowhere/take.mov"
        del self.clip.RemoveMotionBlur
        with self.assertRaisesRegex(workflows.Refused, "is offline"):
            call(TOOL, self.args(), self.resolve)
        self.assertEqual(self.calls(), [])

    def test_a_codec_resolve_does_not_list_is_warned(self):
        self.assertIn("do not name 'Cinepak'",
                      call(TOOL, self.args(codec="Cinepak"), self.resolve)["warnings"][-1])
        self.assertEqual(len(call(TOOL, self.args(), self.resolve)["warnings"]), 2)

    def test_an_option_the_marks_or_a_new_source_file_make_the_plan_stale(self):
        dry = call(TOOL, self.args(), self.resolve)

        def stale(**kw):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call(TOOL, self.args(dry_run=False, plan_sha=dry["plan_sha"], **kw), self.resolve)
        for kw in ({"extreme": True}, {"use_marks": True}, {"source_resolution": False},
                   {"file_name": "x"}, {"more_gpu_memory": True}):
            stale(**kw)
        self.clip.marks = {"video": {"in": 5, "out": 9}}
        stale()
        self.clip.marks = None
        Path(self.clip.props["File Path"]).write_bytes(b"another take")
        stale()
        self.assertEqual(self.calls(), [])

    def test_a_cancel_or_a_failed_snapshot_comes_before_the_call(self):
        class Stop(Exception):
            pass

        def cancelled():
            raise Stop
        dry = call(TOOL, self.args(), self.resolve)
        tool = REG.get(TOOL)
        args = schema.with_defaults(tool.input_schema, {
            "project": P, **self.args(dry_run=False, plan_sha=dry["plan_sha"])})
        ctx = ToolContext(session=rf.Session(self.resolve))
        ctx.check_cancel = cancelled
        with self.assertRaises(Stop):
            tool.handler(args, ctx)
        self.resolve.pm.export_fails = True
        with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
            call(TOOL, self.args(dry_run=False, plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
