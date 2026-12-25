"""
Tests for copy_attributes (rpresolve.attributes.copy_attributes), through the MCP server
against the shared Resolve fakes: named attributes go from one item onto others, each is
compared with the source after the call, and what was confirmed, what read the same before and
what could not be read stay apart; a paste that adds effects is told from one that replaces
them; anything else that changed fails the run.

CopyAttributes ran on Resolve Studio 21.2.2 for framing, a grade and an effect; a source with no
clip colour left the target's as it was there (T73), as the fake does.

Run: /usr/bin/python3 -m unittest tests.test_copy_attributes
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from test_ported_tools import Base, GItem  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import attributes, snapshot, workflows  # noqa: E402

# Every key of the 21.2 stub's CopyAttributesOptions.
STUB = set("""keyframeTiming allClipAttributes clipColor flags markers allVideoAttributes
compositionMode opacity position rotationAngle anchorPoint pitch yaw allZoomAttributes scaleX
scaleY allCropAttributes cropLeft cropRight cropTop cropBottom cropSoftness retainImagePosition
allFlipAttributes flipV flipH retimeProcess motionEstimation videoPlugins colorCorrection
fusionEffects allAudioAttributes audioVolume audioPlugins audioEqualizer retimeEffect
rippleSequence""".split())
GLOW, BLUR = "Resolve FX/Light/Glow", "Resolve FX/Blur/Box"


class TestCopyAttributes(Base):
    def setUp(self):
        super().setUp()
        for n, it in enumerate(self.items):
            it.props = {"Pan": 10.0 * n, "Tilt": 0.0, "Opacity": 100.0 - n, "ZoomX": 1.0}

    def args(self, *names, targets=(2,), **kw):
        return {"timeline": "Look [auto]", "source": 1, "targets": list(targets),
                "attributes": list(names), **kw}

    def sent(self):
        return [c[2] for c in rf.CALLS if c[1] == "CopyAttributes"]

    def paste(self, *names, **kw):
        dry, real = self.run_tool("copy_attributes", self.args(*names, **kw))
        return dry, real, real["results"][0]["detail"]

    def fx(self, item, *ids):
        item.effects = [rf.Effect(item, "ofx", i) for i in ids]

    def refused(self, why, *names, **kw):
        with self.assertRaisesRegex(workflows.Refused, why):
            call("copy_attributes", self.args(*names, **kw), self.resolve)

    def test_the_names_are_the_stubs_and_each_left_out_has_a_reason(self):
        self.assertEqual(set(attributes.COVERS) | set(attributes.LEFT_OUT), STUB)
        self.assertFalse(set(attributes.COVERS) & set(attributes.LEFT_OUT))
        for name, why in (("rippleSequence", "moves other clips"), ("audioVolume", "audio"),
                          ("allVideoAttributes", "name each"), ("shine", "no such attribute")):
            with self.assertRaisesRegex(workflows.Refused, why):
                attributes.copy_attributes(self.resolve, self.project.GetName(), "Look [auto]",
                                           1, [2], ["opacity", name])
        with self.assertRaisesRegex(workflows.Refused, "at least one"):
            attributes.copy_attributes(self.resolve, self.project.GetName(), "Look [auto]", 1,
                                       [2], [])

    def test_a_paste_is_planned_then_made_per_target_and_compared_with_the_source(self):
        self.resolve.page = "color"
        self.items[0].clip_color = "Orange"
        args = self.args("clipColor", "opacity", "position", targets=(2, 3))
        dry = call("copy_attributes", args, self.resolve)
        self.assertEqual(self.sent(), [])
        self.assertEqual(dry["attributes"], ["opacity", "position", "clipColor"])
        self.assertEqual(dry["source"]["values"],
                         {"opacity": [100.0], "position": [0.0, 0.0], "clipColor": "Orange"})
        self.assertEqual(dry["targets"][0]["current"],
                         {"opacity": [99.0], "position": [10.0, 0.0], "clipColor": ""})
        self.assertIn("not its keyframes", dry["read_back_covers"]["opacity"])
        self.assertIn("would paste opacity, position, clipColor of V1 #1 A001 onto 2 item(s)",
                      dry["summary"])
        seen = []
        takes = rf.Item.CopyAttributes

        def spy(src, targets, options):
            seen.append((self.project.current, self.resolve.page))
            return takes(src, targets, options)
        with mock.patch.object(rf.Item, "CopyAttributes", spy):
            real = call("copy_attributes", {**args, "dry_run": False,
                                            "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertEqual((seen, self.project.current, self.resolve.page),
                         ([(self.look, "edit")] * 2, self.edit, "color"))
        options = {"clipColor": True, "opacity": True, "position": True}
        self.assertEqual(self.sent(), [(self.items[0].uid, [self.items[n].uid], options)
                                       for n in (1, 2)])
        self.assertEqual(real["results"][0]["detail"], {
            "confirmed": ["opacity", "position", "clipColor"], "already_matched": [],
            "unread": [], "differs": {}, "added_to": [], "also_changed": [], "returned": True,
            "source_changed": False})
        self.assertEqual((real["leaks"], real["exit_status"], self.journal()),
                         ([], 0, ["started", "finished"]))
        self.assertIn("opacity reads as the source's now (#2, #3)", real["summary"])

    def test_what_cannot_be_read_back_is_said_and_needs_the_answer(self):
        dry, real, detail = self.paste("opacity", "pitch")
        self.assertIn("pitch: not read on the source, so its paste cannot be confirmed",
                      dry["warnings"])
        self.assertEqual((detail["confirmed"], detail["unread"], real["exit_status"]),
                         (["opacity"], ["pitch"], 0))
        self.assertIn("pitch COULD NOT BE READ BACK (#2)", real["summary"])
        takes = rf.Item.CopyAttributes
        with mock.patch.object(rf.Item, "CopyAttributes", lambda *a: takes(*a) and None):
            _, real, detail = self.paste("opacity", "pitch", targets=(3,))
            self.assertEqual((detail["returned"], real["exit_status"]), (None, 1))
            self.items[2].props["Opacity"] = 5.0  # read in full: the read alone decides
            self.assertEqual(self.paste("opacity", targets=(3,))[1]["exit_status"], 0)
            _, real, detail = self.paste("opacity", targets=(3,))  # it reads the same before
        self.assertEqual((detail["already_matched"], detail["confirmed"], real["exit_status"]),
                         (["opacity"], [], 1))
        self.assertIn("the read cannot tell", real["summary"])

    def test_a_call_that_says_yes_and_changes_nothing_fails(self):
        with mock.patch.object(rf.Item, "CopyAttributes", lambda *a: True):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["differs"], real["exit_status"]),
                         ({"opacity": {"source": [100.0], "read_back": [99.0]}}, 1))
        self.assertIn("opacity READS DIFFERENTLY FROM THE SOURCE", real["summary"])

        def dies(*a):
            raise RuntimeError("the call died")
        with mock.patch.object(rf.Item, "CopyAttributes", dies):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["returned"], real["exit_status"]),
                         ("RuntimeError: the call died", 1))

    def test_effects_that_are_added_are_told_from_effects_that_are_replaced(self):
        self.fx(self.items[0], GLOW)
        self.fx(self.items[1], BLUR)
        dry, real, detail = self.paste("videoPlugins")
        self.assertIn(f"#2 B001: it carries 1 ofx effect(s) already ({BLUR}); whether "
                      "videoPlugins replaces them or adds to them is not known for other effects "
                      "than the source's (the same one pasted twice stayed one on 21.2.2)",
                      dry["warnings"])
        self.assertEqual((detail["confirmed"], detail["added_to"], real["exit_status"]),
                         (["videoPlugins"], [], 0))
        self.items[0].paste_adds = self.items[1].paste_adds = True
        self.fx(self.items[1], BLUR)
        _, real, detail = self.paste("videoPlugins")
        self.assertEqual((detail["confirmed"], detail["added_to"], real["exit_status"]),
                         (["videoPlugins"], ["videoPlugins"], 0))
        dry, _, detail = self.paste("videoPlugins")  # the second run plans it, and adds a copy
        self.assertIn(f"2 ofx effect(s) already ({BLUR}, {GLOW})", dry["warnings"][0])
        self.assertEqual([e.id for e in self.items[1].effects], [BLUR, GLOW, GLOW])

        def wrong(src, targets, options):
            targets[0].effects = [*targets[0].effects, rf.Effect(targets[0], "ofx", "Other")]
            return True
        with mock.patch.object(rf.Item, "CopyAttributes", wrong):
            _, real, detail = self.paste("videoPlugins")
        self.assertEqual(real["exit_status"], 1)
        self.assertIn("a retry may add another copy", detail["before_any_retry"])
        self.assertIn("before any retry", real["summary"])

    def test_flags_and_markers_match_in_full_so_a_second_run_writes_nothing(self):
        self.items[0].flags = ("Red", "Blue")
        self.items[0].item_markers = {4: {"color": "Red", "name": "a"}}
        self.items[1].item_markers = {9: {"color": "Blue", "name": "b"}}
        dry, real, detail = self.paste("flags", "markers")
        self.assertEqual((detail["confirmed"], real["exit_status"]), (["flags", "markers"], 0))
        self.assertEqual(dry["warnings"], ["#2 B001: its 1 markers may be replaced or added to "
                                           "(current keeps them)"])
        dry, real = self.run_tool("copy_attributes", self.args("flags", "markers"))
        self.assertEqual((dry["targets"], len(dry["unchanged"]), len(self.sent())), ([], 1, 1))
        self.assertIn("nothing to write", real["summary"])
        merged = {"4": {"n": 1}, "9": {"n": 2}}
        self.assertTrue(attributes._added("markers", {"9": {"n": 2}}, {"4": {"n": 1}}, merged))
        self.assertFalse(attributes._added("markers", {}, {"4": {"n": 1}}, merged))
        self.assertTrue(attributes._added("flags", ["Red"], ["Blue"], ["Blue", "Red"]))

    def test_a_grade_is_warned_replaced_and_compared_node_by_node(self):
        self.items[0].graph = rf.Graph([("Base", "a.cube", ["LUT: a"]), ("Skin", "", None)])
        self.items[1].graph = rf.Graph([("Mine", "", ["Primary Balance"])])
        self.items[0].cdls = {1: {"Slope": "2 2 2", "Offset": "0 0 0", "Power": "1 1 1",
                                  "Saturation": "1"}}
        dry, real, detail = self.paste("colorCorrection", targets=(2, 3))
        self.assertEqual(dry["warnings"], ["#2 B001: its grade (1 node(s)) is replaced"])
        self.assertEqual((detail["confirmed"], real["leaks"], real["exit_status"]),
                         (["colorCorrection"], [], 0))
        self.items[1].cdls = {}
        with mock.patch.object(rf.Item, "CopyAttributes", lambda *a: True):
            _, real, detail = self.paste("colorCorrection")
        self.assertEqual((list(detail["differs"]), real["exit_status"]), (["colorCorrection"], 1))

    def test_a_grade_that_lands_in_the_targets_group_fails(self):
        self.items[1].group = rf.ColorGroup("Day", pre=[("", "", None)])
        takes = rf.Item.CopyAttributes

        def on_the_group(src, targets, options):
            targets[0].group.pre.nodes[0] = ("Base", "", None)
            return takes(src, targets, options)
        with mock.patch.object(rf.Item, "CopyAttributes", on_the_group):
            _, real = self.run_tool("copy_attributes", self.args("colorCorrection"))
        self.assertEqual(real["exit_status"], 1)
        self.assertIn("T67", real["results"][0]["detail"])

    def test_what_nobody_asked_for_fails_the_run(self):
        takes = rf.Item.CopyAttributes

        def also(change):
            def run(src, targets, options):
                change(src, targets[0])
                return takes(src, targets, options)
            return mock.patch.object(rf.Item, "CopyAttributes", run)
        with also(lambda src, t: t.props.update(ZoomX=2.0)):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["also_changed"], real["exit_status"]), (["scaleX"], 1))
        self.assertIn("scaleX CHANGED UNASKED", real["summary"])
        with also(lambda src, t: setattr(t, "version", {"versionName": "V2", "versionType": 0})):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["also_changed"], real["exit_status"]), (["versionAndGroup"], 1))
        for it in self.items:  # properties no attribute is named for
            it.props.update(Distortion=0.0, Scaling=0, CroppingEnabled=False)
        with also(lambda src, t: t.props.update(Distortion=0.7, Scaling=3)):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["also_changed"], real["exit_status"]),
                         (["Distortion", "Scaling"], 1))
        with also(lambda src, t: self.items[2].props.update(CroppingEnabled=True)):
            _, real, detail = self.paste("opacity")
        self.assertEqual((detail["also_changed"], real["leaks"]), ([], ["Look [auto] V1 #3"]))
        with also(lambda src, t: self.other.props.update(Opacity=1.0)):  # another timeline
            _, real, detail = self.paste("opacity", targets=(3,))
        self.assertEqual((real["leaks"], real["exit_status"]), (["Edit V1 #1"], 1))

    def test_an_item_that_moves_or_changes_length_is_reported(self):
        self.look.tracks["audio"] = [[rf.Item("A001", 86400, 86500, self.a)]]
        self.items[0].speed = 50.0
        dry, real, detail = self.paste("retimeEffect")
        self.assertIn("retimeEffect may change an item's length", dry["warnings"][0])
        self.assertEqual((detail["confirmed"], real["leaks"], real["exit_status"]),
                         (["retimeEffect"], [], 0))
        self.items[1].speed = 100.0
        takes = rf.Item.CopyAttributes

        def ripples(src, targets, options):
            self.look.tracks["audio"][0][0].end += 100
            targets[0].end += 100
            return takes(src, targets, options)
        with mock.patch.object(rf.Item, "CopyAttributes", ripples):
            _, real, _ = self.paste("retimeEffect")
        self.assertEqual((real["leaks"], real["exit_status"]), (
            ["Look [auto] video 1 #2 (its place or length)",
             "Look [auto] audio 1 #1 (its place or length)"], 1))

    def test_the_source_can_sit_on_another_track(self):
        top = GItem("B001", 86400, 86500, self.b)
        top.props = {"Opacity": 33.0}
        self.look.tracks["video"].append([top])
        dry, real, detail = self.paste("opacity", targets=(1,), source_track=2)
        self.assertEqual((dry["source"]["track"], self.items[0].props["Opacity"],
                          real["exit_status"]), (2, 33.0, 0))
        self.refused("no source item 2 on V2", "opacity", source=2, source_track=2)
        takes = rf.Item.CopyAttributes

        def turns_the_source(src, targets, options):  # V2 is outside the leak check
            src.clip_color = "Teal"
            return takes(src, targets, options)
        with mock.patch.object(rf.Item, "CopyAttributes", turns_the_source):
            _, real, detail = self.paste("opacity", targets=(3,), source_track=2)
        self.assertEqual((detail["source_changed"], real["leaks"], real["exit_status"]),
                         (True, [], 1))
        self.assertIn("THE SOURCE ITEM CHANGED (#3)", real["summary"])

    def test_refusals(self):
        self.refused("item 1 is the source", "opacity", targets=(1, 2))
        self.refused("no source item 4", "opacity", source=4)
        self.refused("no item\\(s\\) \\[4\\]", "opacity", targets=(4,))
        self.refused("more than once", "opacity", targets=(2, 2))
        self.refused("plan_sha", "opacity", dry_run=False)
        self.refused("no effect to copy as videoPlugins", "videoPlugins")
        self.items[1].version = {"versionName": "Shared", "versionType": 1}
        self.refused("item 2: its grade version is remote", "colorCorrection")
        call("copy_attributes", self.args("opacity"), self.resolve)  # that is for a grade only
        self.items[1].graph = None
        self.refused("item 2: colorCorrection cannot be read", "colorCorrection")
        self.assertEqual(rf.mutating_calls(), [])

    def test_effects_flags_or_markers_that_cannot_be_read_refuse_the_paste(self):
        self.fx(self.items[0], GLOW)
        for call_name, name in (("GetEffects", "videoPlugins"), ("GetFlagList", "flags"),
                                ("GetMarkers", "markers")):
            for who, item in (("source item 1", self.items[0]), ("item 2", self.items[1])):
                setattr(item, call_name, lambda *a: None)
                self.refused(f"{who}: {name} cannot be read", name)
                delattr(item, call_name)
        self.items[1].effects = [rf.Effect(self.items[1], "ofx", None, "x")]
        self.refused("item 2: videoPlugins cannot be read", "videoPlugins")
        self.items[0].effects = [rf.Effect(self.items[0], "fusion", "Shake")]
        self.items[1].comps = [object()]  # a comp GetEffects does not list
        self.refused("item 2: fusionEffects cannot be read", "fusionEffects")
        self.assertEqual(rf.mutating_calls(), [])

    def test_nothing_is_pasted_without_the_page_or_on_another_state_once_current(self):
        self.resolve.page = "color"
        with mock.patch.object(rf.Resolve, "OpenPage", lambda r, page: False):
            _, _, detail = self.paste("opacity")
        self.assertIn("Edit page", detail["not_written"])
        self.fx(self.items[0], GLOW)
        real_read = rf.Item.GetEffects

        def when_current(it, category):
            got = real_read(it, category)
            return got * 2 if self.project.current is self.look and it is self.items[0] else got
        with mock.patch.object(rf.Item, "GetEffects", when_current):
            _, real, detail = self.paste("videoPlugins")
        self.assertIn("nothing was pasted", detail["not_written"])
        self.assertIn("NOTHING PASTED (#2)", real["summary"])
        self.assertEqual((self.sent(), real["exit_status"]), ([], 1))
        self.resolve.page = "cut"  # the Cut page is fine as it is
        rf.CALLS.clear()
        self.paste("opacity")
        self.assertNotIn("OpenPage", self.names())

    def test_a_source_with_no_clip_colour_is_refused(self):
        self.items[1].clip_color = "Blue"
        with self.assertRaisesRegex(workflows.Refused, "item 1 has no clip colour"):
            call("copy_attributes", self.args("clipColor", "opacity"), self.resolve)
        self.assertEqual(self.sent(), [])

    def test_a_target_left_out_is_read_again_with_the_timeline_current(self):
        for item in (self.items[1], self.items[0]):
            with mock.patch.object(rf.Item, "GetClipColor", lambda it: "Teal" if
                                   self.project.current is not self.look or it is not item
                                   else "Orange"):
                self.assertRaisesRegex(workflows.Refused, "#2 B001 no longer reads",
                                       self.run_tool, "copy_attributes", self.args("clipColor"))
        self.assertEqual((self.sent(), self.project.current), ([], self.edit))

    def test_a_changed_source_target_or_list_makes_the_plan_stale(self):
        dry = call("copy_attributes", self.args("opacity"), self.resolve)

        def stale(*names, **kw):
            self.refused("plan changed", *names, dry_run=False, plan_sha=dry["plan_sha"], **kw)
        stale("opacity", "position")
        stale("opacity", source=3)
        for item in self.items[:2]:
            was, item.props = item.props, {**item.props, "Opacity": 7.0}
            stale("opacity")
            item.props = was
        self.assertEqual(self.sent(), [])

    def test_a_timeline_a_person_made_is_snapshotted_first_or_nothing_is_pasted(self):
        second = GItem("B001", 86500, 86600, self.b)
        self.other.props, second.props = {"Opacity": 50.0}, {"Opacity": 100.0}
        self.edit.tracks["video"][0].append(second)
        args = self.args("opacity", timeline="Edit")
        dry = call("copy_attributes", args, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        real_args = {**args, "dry_run": False, "plan_sha": dry["plan_sha"]}
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("copy_attributes", real_args, self.resolve)
        self.assertEqual(self.sent(), [])
        real = call("copy_attributes", real_args, self.resolve)
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("CopyAttributes"))
        self.assertEqual((real["snapshot"][0]["kind"], real["exit_status"]), ("timeline", 0))


if __name__ == "__main__":
    unittest.main()
