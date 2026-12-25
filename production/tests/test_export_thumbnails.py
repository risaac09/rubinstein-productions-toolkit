"""
Tests for export_thumbnails (rpresolve.framewrite.export_thumbnails), through the MCP server
against the shared Resolve fakes: one grid from a timeline, a timeline item or a media pool
clip, the frames checked against that source's length, export_frame's output rules, the file
on disk deciding the result, and nothing in the project changed.

ExportThumbnails ran on all three sources on Resolve Studio 21.2.2 on 2026-12-25. The fake's grid is
its own: Resolve put three 16:9 frames in one column.

Run: /usr/bin/python3 -m unittest tests.test_export_thumbnails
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
from test_ported_tools import Base  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import framewrite, snapshot, workflows  # noqa: E402


class TestExportThumbnails(Base):
    def setUp(self):
        super().setUp()
        self.project.pool.root.clips = [self.a, self.b]
        self.a.props.update({"Frames": "240", "Type": "Video + Audio"})
        self.path = os.path.join(self.dir, "sheet.jpg")

    def args(self, **kw):
        return {"timeline": "Edit", "frames": [40, 0, 99], "path": self.path, **kw}

    def sent(self):
        return [(c[0], *c[2]) for c in rf.CALLS if c[1] == "ExportThumbnails"]

    def test_a_timeline_sheet_is_written_and_nothing_in_the_project_changes(self):
        self.look.playhead = "00:57:36:05"

        def moves(frames, opts):  # the export moves the playhead, as a frame export may
            self.look.playhead = "00:59:00:00"
            self.look.on_thumbnails = None
            return self.look.ExportThumbnails(frames, opts)
        self.look.on_thumbnails = moves
        self.look.name = "Look"  # a timeline a person made, and not the current one
        args = self.args(timeline="Look")
        dry = call("export_thumbnails", args, self.resolve)
        self.assertEqual((self.sent(), os.path.exists(self.path)), ([], False))
        self.assertIn("would export a grid of 3 frame(s) of timeline 'Look'", dry["summary"])
        self.assertNotIn("WARNING", dry["summary"])  # no project write, so no snapshot
        real = call("export_thumbnails", {**args, "dry_run": False,
                                          "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual(self.sent()[-1], ("GTimeline", [40, 0, 99], {
            "outputType": "file", "filePath": self.path,
            "maxDimension": framewrite.SHEET_DIMENSION}))
        self.assertEqual({k: real[k] for k in ("written", "returned", "width", "height",
                                               "columns", "rows", "cell_width", "exit_status")},
                         {"written": True, "returned": True, "width": 640, "height": 360,
                          "columns": 2, "rows": 2, "cell_width": 320, "exit_status": 0})
        self.assertIn("(640x360, 2 columns, 2 rows)", real["summary"])
        self.assertEqual((self.look.playhead, self.project.current),
                         ("00:57:36:05", self.edit))
        self.assertEqual({c[1] for c in rf.mutating_calls()},
                         {"ExportThumbnails", "SetCurrentTimecode"})
        self.assertEqual(self.journal(), ["started", "finished"])

    def test_an_item_and_a_pool_clip_are_sources_of_their_own_length(self):
        item = self.args(timeline="Look [auto]", item=2, frames=[0, 99], labels=["in", "out"],
                         quality=80, max_dimension=1000)
        dry, real = self.run_tool("export_thumbnails", item)
        self.assertEqual(self.sent(), [("GItem", [{"frameOffset": 0, "label": "in"},
                                                  {"frameOffset": 99, "label": "out"}],
                                        {"outputType": "file", "filePath": self.path,
                                         "maxDimension": 1000, "quality": 80})])
        self.assertEqual({k: dry["source"][k] for k in ("kind", "name", "track", "index",
                                                        "frames")},
                         {"kind": "item", "name": "B001", "track": 1, "index": 2, "frames": 100})
        self.assertEqual(real["exit_status"], 0)
        os.remove(self.path)
        rf.CALLS.clear()
        for ref in ("clip-a", "A001"):  # by unique id, or by exact name
            dry = call("export_thumbnails", {"clip": ref, "frames": [239], "path": self.path},
                       self.resolve)
            self.assertEqual((dry["source"]["kind"], dry["source"]["unique_id"],
                              dry["source"]["frames"]), ("clip", "clip-a", 240))
        self.assertIn("source frames, no timeline grade", dry["summary"])
        real = call("export_thumbnails", {"clip": "A001", "frames": [239], "path": self.path,
                                          "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual((self.sent()[0][0], real["written"]), ("Clip", True))

    def test_the_plan_covers_every_input(self):
        base = self.args(timeline="Look [auto]", item=1, frames=[0, 1])
        shas = [call("export_thumbnails", {**base, **more}, self.resolve)["plan_sha"]
                for more in ({}, {"item": 3}, {"frames": [1, 0]}, {"labels": ["a", "b"]},
                             {"max_dimension": 500}, {"quality": 50},
                             {"path": self.path[:-4] + "2.jpg"})]
        self.assertEqual(len(set(shas)), len(shas))
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("export_thumbnails", {**base, "dry_run": False, "plan_sha": shas[1]},
                 self.resolve)
        self.assertEqual(self.sent(), [])

    def test_refusals(self):
        Path(self.dir, "taken.jpg").write_bytes(b"x")
        self.b.props["Type"] = "Audio"
        look = {"timeline": "Look [auto]"}
        pool = {"clip": "clip-a", "frames": [0], "path": self.path}
        cases = [(self.args(frames=[0, 100]), "100 frame\\(s\\) long; frames are from 0 to 99"),
                 (self.args(**{**look, "item": 1, "frames": [100]}), "'A001' is 100 frame"),
                 ({**pool, "frames": [240]}, "240 frame"),
                 (self.args(clip="clip-a"), "name one source"),
                 ({"frames": [0], "path": self.path}, "name one source"),
                 ({**pool, "item": 1}, "name one source"),
                 (self.args(track=1), "name one source"),
                 (self.args(**{**look, "item": 4}), "no item\\(s\\) \\[4\\]"),
                 (self.args(labels=["one"]), "1 label\\(s\\) for 3 frame"),
                 ({**pool, "clip": "clip-b"}, "sound with no picture"),
                 ({**pool, "clip": "Z9"}, "no clip under this bin"),
                 (self.args(path=os.path.join(self.dir, "taken.jpg")), "never written over"),
                 (self.args(path=os.path.join(self.dir, "s.gif")), "absolute .jpg"),
                 (self.args(path=str(HERE / "sheet.jpg")), "git working tree"),
                 (self.args(dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("export_thumbnails", args, self.resolve)
        with mock.patch.object(snapshot, "_ICLOUD", (self.dir,)):
            with self.assertRaisesRegex(workflows.Refused, "iCloud syncs"):
                call("export_thumbnails", self.args(), self.resolve)
        self.project.pool.root.clips.append(rf.Clip("A001", "clip-twin", {"Frames": "5"}))
        with self.assertRaisesRegex(workflows.Refused, "2 clips are named 'A001'"):
            call("export_thumbnails", {**pool, "clip": "A001"}, self.resolve)
        self.a.props["Frames"] = ""  # a length that cannot be read is not a length of zero
        with self.assertRaisesRegex(workflows.Refused, "reads no frame count"):
            call("export_thumbnails", pool, self.resolve)
        with self.assertRaisesRegex(AssertionError, "more than 100"):
            call("export_thumbnails", self.args(frames=[0] * 101), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_file_on_disk_decides_and_an_error_or_a_short_grid_fails(self):
        def writes(answer):
            def export(frames, opts):
                Path(opts["filePath"]).write_bytes(b"\xff\xd8 sheet")
                return answer
            return export

        cases = [(lambda f, o: {"success": True, "width": 640}, False, "wrote no file"),
                 (lambda f, o: {"success": False, "error": "no frames"}, False, "no frames"),
                 (writes({"success": False, "error": "half done"}), True, "'half done'"),
                 (writes({"success": True, "columns": 1, "rows": 2}), True,
                  "2 cell\\(s\\) for 3 frames"),
                 (writes(None), True, None)]  # an answer of nothing, and the file is there
        for n, (answer, written, why) in enumerate(cases):
            self.edit.on_thumbnails = answer
            _, real = self.run_tool("export_thumbnails", self.args(
                path=os.path.join(self.dir, f"s{n}.jpg")))
            self.assertEqual((real["written"], real["exit_status"]), (written, 1 if why else 0))
            if why:
                self.assertRegex(real["summary"], "FAILED to export.*" + why)


if __name__ == "__main__":
    unittest.main()
