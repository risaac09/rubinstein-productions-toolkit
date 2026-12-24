"""
Tests for rpresolve.traps and the group-graph read-back in rpresolve.grade: a dry run
of a tool where a known trap bites prints the trap's warning (T53 a title on the track,
T27 another timeline current, T66 a DJI Osmo clip under a LUT that is not its D-Log M
conversion); a real run whose timeline pin is lost writes nothing; a grade that lands in
the colour group's graph fails the read-back (T67). Every trap in code has its line in
resolve-traps.md.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from rpresolve import traps, workflows  # noqa: E402
from test_effect import give_fusion  # noqa: E402
from test_mcp_writes2 import Base, call, run_twice  # noqa: E402
from test_ported_tools import WARM, Base as CdlBase  # noqa: E402

TRAPS_DOC = (HERE.parent / "resolve-traps.md").read_text(encoding="utf-8")


class GradeBase(Base):
    """An [auto] copy of 'Edit', a LUT, and a .drx with its label manifest and fake graph."""

    def setUp(self):
        super().setUp()
        traps._PLANNED.clear()
        self.lut = os.path.join(self.dir, "Look.cube")
        open(self.lut, "w").close()
        self.drx = os.path.join(self.dir, "out709.drx")
        open(self.drx, "w").close()
        rf.DRX_GRAPHS[self.drx] = [("CST OUT 709", "", ["OFX: Color Space Transform"])]
        with open(os.path.join(self.dir, "out709.json"), "w") as f:
            json.dump({"num_nodes": 1, "labels": ["CST OUT 709"]}, f)
        self.auto = self.make_auto()
        rf.CALLS.clear()


class TestTrapWarnings(GradeBase):

    def test_each_trap_in_code_has_its_line_in_the_doc(self):
        for tid, _, _ in traps.TRAPS:
            self.assertTrue(re.search(rf"^- \*\*{tid}\. ", TRAPS_DOC, re.M), tid)
        self.assertTrue(re.search(r"^- \*\*T67\. ", TRAPS_DOC, re.M))

    def test_t53_a_title_on_the_track_warns_the_effect_dry_run(self):
        items = self.auto.tracks["video"][0]
        items.append(rf.Item("Text+", 86500, 86620, None, nodes=None))
        for it in items:
            give_fusion(it)
        dry = call("apply_effect", {"timeline": "Edit [auto]", "effect": "zoom-push"}, self.resolve)
        (w,) = [w for w in dry.get("warnings", []) if w.startswith("T53:")]
        self.assertIn("#3 Text+ is a title on the track", w)
        self.assertIn("ripple insert", w)
        self.assertIn(" TRAP T53:", dry["summary"])
        self.assertEqual(rf.mutating_calls(), [])

    def test_t27_another_timeline_current_warns_a_framing_dry_run_only(self):
        args = {"timeline": "Edit [auto]", "items": [{"index": 1, "zoom": 1.2}]}
        dry = call("transform_apply", args, self.resolve)
        (w,) = [w for w in dry.get("warnings", []) if w.startswith("T27:")]
        self.assertIn("'Where the operator is' is current, not 'Edit [auto]'", w)
        self.project.current = self.auto
        self.assertEqual([w for w in call("transform_apply", args, self.resolve)["warnings"]
                          if w.startswith("T27:")], [])
        # a LUT through the Graph API does not care which timeline is current
        self.project.current = self.here
        dry = call("apply_grade", {"timeline": "Edit [auto]", "lut": {"path": self.lut}}, self.resolve)
        self.assertEqual([w for w in dry.get("warnings", []) if w.startswith("T27:")], [])

    def test_t66_a_dji_osmo_clip_under_a_look_lut_warns_unless_the_lut_converts_it(self):
        self.clip.props["File Path"] = "/w/DJI_20251107120000_0001_D.MP4"
        args = {"timeline": "Edit [auto]", "lut": {"path": self.lut}}
        dry = call("apply_grade", args, self.resolve)
        (w,) = [w for w in dry.get("warnings", []) if w.startswith("T66:")]
        self.assertIn("#1 P1.MOV (untagged)", w)
        self.assertNotIn("#2", w)
        self.assertIn("D-Log M to Rec.709 conversion ahead of this LUT", w)
        self.clip.props["Input Color Space"] = "DJI D-Gamut/D-Log"
        self.assertEqual([w for w in call("apply_grade", args, self.resolve).get("warnings", [])
                          if w.startswith("T66:")], [])
        del self.clip.props["Input Color Space"]
        conv = self.lut.replace("Look.cube", "DJI Action 5 D-Log M to Rec709.cube")
        open(conv, "w").close()
        dry = call("apply_grade", {**args, "lut": {"path": conv}}, self.resolve)
        self.assertEqual([w for w in dry.get("warnings", []) if w.startswith("T66:")], [])
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_lost_pin_stops_the_write_before_it_starts(self):
        args = {"timeline": "Edit [auto]", "lut": {"path": self.lut}}
        dry = call("apply_grade", args, self.resolve)
        self.project.current = self.origin
        with self.assertRaisesRegex(workflows.Refused, "TIMELINE PIN LOST.*'Where the operator "
                                    "is' current and 'Edit' is current now"):
            call("apply_grade", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertNotIn("SetLUT", [c[1] for c in rf.CALLS])
        self.assertEqual(self.journal()[-2:], ["started", "finished"])
        self.project.current = self.here
        real = call("apply_grade", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual([r["ok"] for r in real["results"]], [True, True])
        self.assertNotIn("pin", " ".join(real.get("warnings", [])))

    def test_a_plan_from_another_process_runs_with_a_warning(self):
        args = {"timeline": "Edit [auto]", "lut": {"path": self.lut}}
        dry = call("apply_grade", args, self.resolve)
        traps._PLANNED.clear()
        real = call("apply_grade", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual([r["ok"] for r in real["results"]], [True, True])
        self.assertIn("timeline pin was not checked", real.get("warnings", [])[-1])
        self.assertIn(" TRAP the dry run of this plan ran in another server process", real["summary"])


class TestGroupGraphReadBack(GradeBase):
    def setUp(self):
        super().setUp()
        self.item = self.auto.tracks["video"][0][0]
        self.item.group = rf.ColorGroup("Scene 1", pre=[("Show LUT", "/l/show.cube", None)])

    def land_in_the_group(self, path, mode):
        """What issue 319 saw: True, node 1 of the group's pre-clip graph replaced, the clip
        graph left alone."""
        self.item.group.pre.nodes[0] = ("CST OUT 709", "", ["OFX: Color Space Transform"])
        return True

    def test_a_grade_that_lands_in_the_group_graph_fails_the_read_back(self):
        with mock.patch.object(rf.Graph, "ApplyGradeFromDRX", self.land_in_the_group):
            dry, real = run_twice("apply_grade", {"timeline": "Edit [auto]", "items": [1],
                                                  "drx": {"path": self.drx}}, self.resolve)
        (r,) = real["results"]
        self.assertFalse(r["ok"])
        self.assertIn("group pre-clip graph and not the clip's (T67)", r["detail"])
        self.assertEqual(real["exit_status"], 1)

    def test_a_grade_that_lands_on_the_clip_reports_the_group_graphs_unchanged(self):
        dry, real = run_twice("apply_grade", {"timeline": "Edit [auto]", "items": [1],
                                              "drx": {"path": self.drx}}, self.resolve)
        (r,) = real["results"]
        self.assertTrue(r["ok"])
        self.assertIn("group graphs unchanged", r["detail"])
        self.assertEqual(self.item.group.pre.nodes[0][0], "Show LUT")

    def test_a_lut_that_changes_the_group_graph_too_fails(self):
        def set_lut(graph, i, path):
            self.item.group.post.nodes.append(("", path, None))
            graph.nodes[0] = ("", path, None)
            return True
        with mock.patch.object(rf.Graph, "SetLUT", set_lut):
            dry, real = run_twice("apply_grade", {"timeline": "Edit [auto]", "items": [1],
                                                  "lut": {"path": self.lut}}, self.resolve)
        (r,) = real["results"]
        self.assertFalse(r["ok"])
        self.assertIn("group post-clip graph as well as the clip's (T67)", r["detail"])


class TestGroupGraphsAroundTheCdl(CdlBase):
    def test_a_cdl_that_changes_the_group_graph_fails_its_item(self):
        item = self.items[0]
        item.group = rf.ColorGroup("Scene 1", pre=[("Show LUT", "/l/show.cube", None)])

        def set_cdl(c):
            item.cdls = {1: {k: c[k] for k in ("Slope", "Offset", "Power", "Saturation")}}
            item.group.pre.nodes[0] = ("", "", None)
            return True
        item.on_set_cdl = set_cdl
        traps._PLANNED.clear()
        _, real = self.run_tool("cdl_apply", {"timeline": "Look [auto]", "items": [WARM]})
        (r,) = real["results"]
        self.assertFalse(r["ok"])
        self.assertIn("colour group's group pre-clip graph changed (T67)", r["detail"])
        self.assertEqual(real["exit_status"], 1)


if __name__ == "__main__":
    unittest.main()
