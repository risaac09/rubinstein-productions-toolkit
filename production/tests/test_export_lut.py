"""
Tests for export_lut (rpresolve.framewrite.export_lut) and validate_dctl
(rpresolve.mcp.tools_read), through the MCP server against the shared Resolve fakes: a LUT is
written under export_frame's output rules, a .cube is read back from disk and kept only when
it is whole; a DCTL is valid only on an answer of None from a call that is there and works.

On Resolve Studio 21.2.2 on 2026-12-25 ExportLUT wrote all four kinds and ValidateDCTL answered an
error text for two sources; its None for a good source is the stub's and not run live.

Run: /usr/bin/python3 -m unittest tests.test_export_lut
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
from test_ported_tools import NEUTRAL, Base  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import api, framewrite, snapshot, workflows  # noqa: E402
from rpresolve.mcp import tools_read  # noqa: E402

GOOD = "__DEVICE__ float3 transform(int w, int h, int x, int y, float r, float g, float b)"


class TestExportLut(Base):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, "look.cube")

    def args(self, **kw):
        return {"timeline": "Look [auto]", "item": 2, "path": self.path, **kw}

    def sent(self):
        return [c[2][1:] for c in rf.CALLS if c[1] == "ExportLUT"]

    def test_a_cube_is_written_with_the_timeline_current_and_read_back(self):
        dry = call("export_lut", self.args(), self.resolve)
        self.assertEqual((self.sent(), dry["written"]), ([], False))
        self.assertIn("would export the grade of #2 B001 on 'Look [auto]' as cube33",
                      dry["summary"])
        self.assertIn("windows", dry["summary"])  # what a LUT cannot carry
        current = []
        takes = rf.Item.ExportLUT

        def spy(it, *a):
            current.append(self.project.current)
            return takes(it, *a)
        with mock.patch.object(rf.Item, "ExportLUT", spy):
            real = call("export_lut", self.args(dry_run=False, plan_sha=dry["plan_sha"]),
                        self.resolve)
        self.assertEqual(self.sent(), [(rf.Resolve.EXPORT_LUT_33PTCUBE, self.path)])
        self.assertEqual((current, self.project.current), ([self.look], self.edit))
        self.assertEqual((real["written"], real["returned"], real["cube"], real["exit_status"]),
                         (True, True, {"points": 33, "rows": 33 ** 3}, 0))
        self.assertIn("33 points a side, 35937 rows, checked", real["summary"])
        self.assertTrue(os.path.getsize(self.path))
        self.assertEqual({c[1] for c in rf.mutating_calls()}, {"SetCurrentTimeline", "ExportLUT"})
        self.assertEqual(self.journal(), ["started", "finished"])

    def test_each_kind_sends_its_constant_and_takes_its_extension(self):
        for kind, (constant, extension, points) in framewrite.LUT_KINDS.items():
            path = os.path.join(self.dir, kind + extension)
            _, real = self.run_tool("export_lut", self.args(kind=kind, path=path))
            self.assertEqual(self.sent()[-1], (getattr(rf.Resolve, constant), path))
            self.assertEqual((real["written"], (real["cube"] or {}).get("points")),
                             (True, points))
        self.assertIn("its inside is not checked", real["summary"])  # the Panasonic one

    def test_a_file_that_is_not_the_whole_cube_is_not_kept(self):
        def writes(text, answer=True):
            def export(it, kind, path):
                Path(path).write_text(text)
                return answer
            return export
        row = "0 0 0\n"
        good = "LUT_3D_SIZE 17\n" + row * 17 ** 3
        cases = [(writes("LUT_3D_SIZE 33\n" + row * 33 ** 3), "LUT_3D_SIZE is 33, not 17"),
                 (writes("LUT_3D_SIZE 17\n" + row * 17), "17 rows of values, not 4913"),
                 (writes(good + "0 0\n"), "does not read as a .cube"),
                 (writes(good.replace(row, "-inf 0 0\n", 1)), "does not read as a .cube"),
                 (writes("LUT_3D_SIZE x\n"), "does not read as a .cube"),
                 (writes(""), "LUT_3D_SIZE is None"),
                 (lambda it, kind, path: True, "wrote no file there"),
                 (lambda it, kind, path: Path(path + ".cube").write_text(good) and True,
                  "wrote no file there; new beside it: look.cube.cube")]
        for export, why in cases:
            with mock.patch.object(rf.Item, "ExportLUT", export):
                _, real = self.run_tool("export_lut", self.args(kind="cube17"))
            self.assertEqual((real["written"], real["exit_status"], os.path.exists(self.path)),
                             (False, 1, False), why)
            self.assertIn(why, real["summary"])
        shaper = "LUT_1D_SIZE 4\n# a comment\n" + good + row * 4
        for text, answer in ((shaper, True), (good, None)):  # the file decides, not the answer
            with mock.patch.object(rf.Item, "ExportLUT", writes(text, answer)):
                _, real = self.run_tool("export_lut", self.args(kind="cube17"))
            self.assertEqual((real["written"], real["returned"]), (True, answer))
            os.remove(self.path)
        with mock.patch.object(rf.Item, "ExportLUT", writes("vlt", None)):  # nothing to check
            _, real = self.run_tool("export_lut", self.args(
                kind="panasonic_vlut", path=os.path.join(self.dir, "look.vlt")))
        self.assertEqual((real["written"], real["exit_status"]), (False, 1))

    def test_a_call_that_raises_is_reported_and_the_ui_is_put_back(self):
        def dies(it, kind, path):
            raise RuntimeError("the call died")
        with mock.patch.object(rf.Item, "ExportLUT", dies):
            _, real = self.run_tool("export_lut", self.args())
        self.assertEqual((real["returned"], real["exit_status"], self.project.current),
                         ("RuntimeError: the call died", 1, self.edit))

    def test_the_plan_covers_the_inputs_and_the_grade(self):
        dry = call("export_lut", self.args(), self.resolve)
        others = [call("export_lut", self.args(**more), self.resolve)["plan_sha"] for more in
                  ({"item": 1}, {"kind": "cube17"}, {"path": self.path[:-5] + "2.cube"})]
        self.assertEqual(len({dry["plan_sha"], *others}), 4)
        self.items[1].cdls = {1: dict(NEUTRAL, Slope="2 2 2")}
        with self.assertRaisesRegex(workflows.Refused, "grade is part of it"):
            call("export_lut", self.args(dry_run=False, plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual(self.sent(), [])

    def test_a_grade_that_reads_differently_once_current_writes_nothing(self):
        def only_when_current(it, n):
            return dict(NEUTRAL, Saturation="1" if self.project.current is self.edit else "0")
        with mock.patch.object(type(self.items[1]), "GetCDL", only_when_current):
            with self.assertRaisesRegex(workflows.Refused, "reads differently"):
                self.run_tool("export_lut", self.args())
        self.assertEqual((self.sent(), self.project.current), ([], self.edit))

    def test_refusals(self):
        Path(self.dir, "taken.cube").write_text("x")
        cases = [(self.args(path=os.path.join(self.dir, "taken.cube")), "never written over"),
                 (self.args(path=os.path.join(self.dir, "look.txt")), "absolute .cube"),
                 (self.args(kind="panasonic_vlut"), "absolute .vlt"),
                 (self.args(path=str(HERE / "look.cube")), "git working tree"),
                 (self.args(item=4), "no item\\(s\\) \\[4\\]"),
                 (self.args(dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("export_lut", args, self.resolve)
        with mock.patch.object(snapshot, "_ICLOUD", (self.dir,)):
            with self.assertRaisesRegex(workflows.Refused, "iCloud syncs"):
                call("export_lut", self.args(), self.resolve)
        with mock.patch.object(rf.Resolve, "EXPORT_LUT_33PTCUBE", None):
            with self.assertRaisesRegex(workflows.Refused, "no TimelineItem.ExportLUT with"):
                call("export_lut", self.args(), self.resolve)
        self.items[1].graph = None
        with self.assertRaisesRegex(workflows.Refused, "no node graph"):
            call("export_lut", self.args(), self.resolve)
        self.assertEqual(rf.mutating_calls(), [])


class TestValidateDctl(Base):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, "look.dctl")

    def check(self, source=GOOD, path=None):
        path = path or self.path
        if isinstance(source, bytes):
            Path(path).write_bytes(source)
        elif source is not None:
            Path(path).write_text(source)
        # Not through call(): that helper adds the project the other tools need.
        tool = tools_read.validate_dctl
        return tool({"path": path}, mock.Mock(session=rf.Session(self.resolve)))

    def test_the_source_text_is_sent_and_the_answer_reported(self):
        r = self.check()
        self.assertEqual((r["valid"], r["error"], r["bytes"]), (True, None, len(GOOD)))
        self.assertEqual([c[2][0] for c in rf.CALLS if c[1] == "ValidateDCTL"],
                         [GOOD, tools_read.NOT_A_DCTL])
        r = self.check("half a dctl")
        self.assertEqual((r["valid"], r["error"]), (False, "error: no transform function"))
        self.assertIn("NOT VALID: error: no transform function", r["summary"])
        self.assertEqual(rf.mutating_calls(), [])

    def test_no_answer_is_never_valid(self):
        def dies(resolve, source):
            raise RuntimeError("gone")

        for answer, why in ((None, "has no ValidateDCTL"), (dies, "NOT checked"),
                            (lambda r, s: None, "proves nothing"),
                            (lambda r, s: True, "neither an error text nor None"),
                            (lambda r, s: "", "neither an error text nor None")):
            with mock.patch.object(rf.Resolve, "ValidateDCTL", answer):
                with self.assertRaisesRegex(api.ResolveAPIError, why):
                    self.check()

    def test_what_is_not_a_dctl_file_is_refused_before_resolve_is_asked(self):
        big = "/" * (tools_read.DCTL_MAX_BYTES + 1)
        for source, path, why in ((big, None, "is over 1000000 bytes"), (" \n", None, "is empty"),
                                  (b"\xff\xfe__DEVICE__", None, "not UTF-8"),
                                  (GOOD, self.path + "e", "must be a .dctl file"),
                                  (None, self.path + ".dctl", "is not a file"),
                                  (None, "look.dctl", "absolute path")):
            with self.assertRaisesRegex(ValueError, why):
                self.check(source, path)
        self.assertNotIn("ValidateDCTL", self.names())


if __name__ == "__main__":
    unittest.main()
