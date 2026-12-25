"""
Tests for the item effect tools, item_effects (read) and item_effect_set (write)
(rpresolve.effects), through the MCP server against the shared Resolve fakes: the read
changes nothing and pages the catalog; the write plans first, reads each change back
through GetEffects, refuses bad input, reports a leak onto another item, and on a timeline
not ending [auto] warns and snapshots first (a failed snapshot writes nothing). The read
back decides each result whatever the call answered, and effects that cannot be read are
kept apart from none, so nothing is added to an item whose list is unknown.

The fake refuses AddEffect on a timeline that is not current, as Resolve Studio 21.2.2 did
on 2026-12-25 (resolve-traps.md T69). SetIsEnabled(False) and DeleteEffects ran there too;
SetIsEnabled(True) and SetIndex are the stub's, not run live.

Run: /usr/bin/python3 -m unittest tests.test_item_effects
"""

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
from rpresolve import api, snapshot, workflows  # noqa: E402

BLUR = {"category": "ofx", "id": "ofx.blur", "name": "Gaussian Blur"}
GLOW = {"category": "ofx", "id": "ofx.glow", "name": "Glow"}
SHAKE = {"category": "fusion", "id": "fusion.shake", "name": "Camera Shake"}
ECHO = {"category": "audio", "id": "audio.echo", "name": "Echo"}


class FxBase(Base):
    def setUp(self):
        super().setUp()
        self.resolve.effects_list = {"video": [BLUR, GLOW, SHAKE], "audio": [ECHO]}

    def put(self, item, *ids, category="ofx"):
        item.effects = [*item.effects, *(rf.Effect(item, category, i) for i in ids)]
        return item.effects

    def ids(self, item, category="ofx"):
        return [e.id for e in item.GetEffects(category)]

    def args(self, action, **kw):
        return {"timeline": "Look [auto]", "action": action, "items": [1, 2], **kw}


class TestItemEffectsRead(FxBase):
    def test_lists_each_items_effects_per_category_and_changes_nothing(self):
        self.put(self.items[0], "ofx.blur", "ofx.glow")[1].enabled = False
        self.put(self.items[0], "fusion.shake", category="fusion")
        rf.CALLS.clear()
        r = call("item_effects", {"timeline": "Look [auto]"}, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])
        self.assertEqual((r["total"], r["rows"][0]["index"], r["rows"][0]["name"]), (3, 1, "A001"))
        self.assertEqual(r["rows"][0]["effects"], {
            "fusion": [{"index": 1, "id": "fusion.shake", "name": "fusion.shake", "enabled": True}],
            "ofx": [{"index": 1, "id": "ofx.blur", "name": "ofx.blur", "enabled": True},
                    {"index": 2, "id": "ofx.glow", "name": "ofx.glow", "enabled": False}],
            "audio": []})
        self.assertEqual(r["rows"][1]["effects"], {"fusion": [], "ofx": [], "audio": []})
        self.assertIn("3 video item(s) on 'Look [auto]' V1; 3 effect(s)", r["summary"])
        one = call("item_effects", {"timeline": "Look [auto]", "category": "fusion", "limit": 1},
                   self.resolve)
        self.assertEqual((list(one["rows"][0]["effects"]), one["next_offset"]), (["fusion"], 1))

    def test_the_catalog_is_filtered_and_paged(self):
        r = call("item_effects", {"catalog": True}, self.resolve)
        self.assertEqual((r["total"], r["rows"]), (3, [BLUR, GLOW, SHAKE]))
        r = call("item_effects", {"catalog": True, "name_contains": "GLO"}, self.resolve)
        self.assertEqual(r["rows"], [GLOW])
        r = call("item_effects", {"catalog": True, "category": "ofx", "limit": 1, "offset": 1},
                 self.resolve)
        self.assertEqual((r["total"], r["rows"], r["next_offset"]), (2, [GLOW], None))
        r = call("item_effects", {"catalog": True, "track_type": "audio"}, self.resolve)
        self.assertEqual(r["rows"], [ECHO])
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_list_that_cannot_be_read_is_null_and_an_empty_one_is_empty(self):
        self.put(self.items[1], "ofx.blur")

        def no_ofx(it, category):
            if category == "ofx":
                raise RuntimeError("the call died")
            return []

        for answer in (no_ofx, lambda it, category: None if category == "ofx" else []):
            with mock.patch.object(rf.Item, "GetEffects", answer):
                r = call("item_effects", {"timeline": "Look [auto]"}, self.resolve)
            self.assertEqual([row["effects"] for row in r["rows"]],
                             [{"fusion": [], "ofx": None, "audio": []}] * 3)
            self.assertIn("0 effect(s) on the 3 returned; 3 LIST(S) NOT READ", r["summary"])
        with mock.patch.object(rf.Effect, "GetInfo", lambda e: {"name": "Gaussian Blur"}):
            r = call("item_effects", {"timeline": "Look [auto]", "category": "ofx"}, self.resolve)
        self.assertEqual(r["rows"][1]["effects"]["ofx"], [  # the row shows what did not read
            {"index": 1, "id": None, "name": "Gaussian Blur", "enabled": True}])
        self.assertNotIn("NOT READ", r["summary"])

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, "pass timeline"):
            call("item_effects", {}, self.resolve)
        with self.assertRaisesRegex(ValueError, "1 video track"):
            call("item_effects", {"timeline": "Look [auto]", "track": 2}, self.resolve)


class TestItemEffectSet(FxBase):
    def test_add_plans_then_adds_and_reads_back(self):
        self.put(self.items[1], "ofx.blur")  # item 2 already carries it
        add = self.args("add", category="ofx", effect_id="ofx.blur")
        dry = call("item_effect_set", add, self.resolve)
        self.assertNotIn("AddEffect", self.names())
        self.assertEqual(([t["index"] for t in dry["targets"]], dry["unchanged"][0]["why"]),
                         ([1], "the item already carries this effect"))
        self.assertEqual(dry["effect"], BLUR)
        self.assertIn("would add the ofx effect 'ofx.blur' to 1 item(s)", dry["summary"])
        self.assertIn("default settings", dry["summary"])
        real = call("item_effect_set", {**add, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertEqual([c[2][1:] for c in rf.CALLS if c[1] == "AddEffect"], [("ofx", "ofx.blur")])
        self.assertEqual((self.ids(self.items[0]), self.ids(self.items[1])),
                         (["ofx.blur"], ["ofx.blur"]))
        self.assertEqual(real["results"][0]["detail"]["read_back"][0]["id"], "ofx.blur")
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertIn("no other item's effects changed", real["summary"])
        self.assertEqual(self.journal(), ["started", "finished"])
        again = call("item_effect_set", add, self.resolve)
        self.assertEqual((again["targets"], len(again["unchanged"])), ([], 2))

    def test_disable_then_enable_by_id_and_by_index(self):
        for it in self.items[:2]:
            self.put(it, "ofx.blur", "ofx.glow")
        _, real = self.run_tool("item_effect_set", self.args("disable", effect_id="ofx.glow"))
        self.assertEqual([r["ok"] for r in real["results"]], [True, True])
        self.assertEqual([e.enabled for e in self.items[0].effects], [True, False])
        dry, real = self.run_tool("item_effect_set",
                                  self.args("enable", category="ofx", index=2))
        self.assertEqual(dry["targets"][0]["effects"][0]["id"], "ofx.glow")
        self.assertEqual([e.enabled for it in self.items[:2] for e in it.effects], [True] * 4)
        self.assertEqual(real["exit_status"], 0)
        again = call("item_effect_set", self.args("enable", category="ofx", index=2),
                     self.resolve)
        self.assertEqual((again["targets"], again["unchanged"][0]["why"]), ([], "already enabled"))

    def test_move_puts_the_effect_at_the_index(self):
        self.put(self.items[0], "ofx.blur", "ofx.glow")
        self.put(self.items[0], "fusion.shake", category="fusion")
        move = {**self.args("move", effect_id="ofx.glow", to_index=1), "items": [1]}
        dry, real = self.run_tool("item_effect_set", move)
        self.assertIn("would move 'ofx.glow' to index 1 on 1 item(s)", dry["summary"])
        self.assertEqual(self.ids(self.items[0]), ["ofx.glow", "ofx.blur"])
        self.assertEqual(self.ids(self.items[0], "fusion"), ["fusion.shake"])
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))
        again = call("item_effect_set", move, self.resolve)
        self.assertEqual(again["unchanged"][0]["why"], "the effect is already at that index")

    def test_refusals(self):
        self.put(self.items[0], "ofx.blur", "ofx.blur")
        cases = [(self.args("add", category="ofx", effect_id="ofx.nope"), "lists no ofx effect"),
                 (self.args("add", category="ofx", effect_id="audio.echo"), "lists no ofx effect"),
                 (self.args("add", category="ofx"), "add takes category and effect_id"),
                 (self.args("enable", category="ofx"), "by effect_id, or by category and index"),
                 (self.args("enable", index=1), "by effect_id, or by category and index"),
                 (self.args("disable", effect_id="ofx.blur", to_index=1), "only move takes it"),
                 (self.args("move", effect_id="ofx.blur"), "move needs to_index"),
                 (self.args("disable", effect_id="ofx.glow"), "item 1 has no effect with id"),
                 (self.args("disable", category="ofx", index=3), "no ofx effect at index 3"),
                 ({**self.args("move", effect_id="ofx.blur", to_index=1), "items": [1]},
                  "carries 2 effects"),
                 ({**self.args("move", category="ofx", index=1, to_index=3), "items": [1]},
                  "to_index is from 1 to 2"),
                 ({**self.args("disable", effect_id="ofx.blur"), "items": [4]},
                  "no item\\(s\\) \\[4\\]")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("item_effect_set", args, self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call("item_effect_set", {**self.args("disable", effect_id="ofx.blur"), "items": [1],
                                     "dry_run": False}, self.resolve)
        self.assertEqual(rf.mutating_calls(), [])

    def test_a_refused_add_a_write_that_does_not_take_and_a_leak_fail_the_run(self):
        add = {**self.args("add", category="ofx", effect_id="ofx.blur"), "items": [1]}
        self.items[0].add_effect_returns = False
        _, real = self.run_tool("item_effect_set", add)
        self.assertEqual((real["results"][0], real["exit_status"]),
                         ({"index": 1, "name": "A001", "ok": False,
                           "detail": {"read_back": [], "returned": False}}, 1))
        self.assertNotIn("MAY HAVE BEEN ADDED", real["summary"])  # nothing says one landed
        self.items[0].add_effect_returns = True

        glow = self.put(self.items[1], "ofx.glow")[0]
        with mock.patch.object(rf.Effect, "SetIsEnabled", lambda e, on: True):  # says yes, keeps
            _, real = self.run_tool("item_effect_set", {**self.args(
                "disable", effect_id="ofx.glow"), "items": [2]})
        self.assertEqual((glow.enabled, real["results"][0]["ok"], real["exit_status"]),
                         (True, False, 1))

        self.items[0].on_add_effect = lambda: self.put(self.other, "ofx.blur")
        _, real = self.run_tool("item_effect_set", add)
        self.assertEqual((real["results"][0]["ok"], real["leaks"]), (True, ["Edit V1 #1"]))
        self.assertIn("EFFECT LEAKED to 1 item(s)", real["summary"])
        self.assertEqual(real["exit_status"], 1)

    def test_effects_that_cannot_be_read_are_never_added_to_or_changed(self):
        add = {**self.args("add", category="ofx", effect_id="ofx.blur"), "items": [1]}

        def dies(it, category):
            raise RuntimeError("the call died")

        for answer in (dies, lambda it, category: None, lambda it, category: {}):
            with mock.patch.object(rf.Item, "GetEffects", answer):
                for _ in range(3):  # a retry is refused each time, so no copy piles up
                    with self.assertRaisesRegex(workflows.Refused,
                                                "item 1: this build does not read its ofx"):
                        call("item_effect_set", add, self.resolve)
                with self.assertRaisesRegex(workflows.Refused, "does not read its fusion"):
                    call("item_effect_set", self.args("disable", effect_id="ofx.blur"),
                         self.resolve)
        self.put(self.items[0], "ofx.glow")
        with mock.patch.object(rf.Effect, "GetIndex", lambda e: 1.0):  # a number is an index
            call("item_effect_set", add, self.resolve)
        for unread in ({"GetInfo": lambda e: {"name": "Glow"}}, {"GetIndex": lambda e: None}):
            with mock.patch.multiple(rf.Effect, **unread):  # no id, or no index, to go by
                with self.assertRaisesRegex(workflows.Refused, "reads no id or index"):
                    call("item_effect_set", add, self.resolve)
                with self.assertRaisesRegex(workflows.Refused, "reads no id or index"):
                    call("item_effect_set", {**self.args("disable", category="ofx", index=1),
                                             "items": [1]}, self.resolve)
        self.assertEqual((rf.mutating_calls(), self.ids(self.items[0])), ([], ["ofx.glow"]))

    def test_an_add_that_lands_and_does_not_read_back_says_to_look_before_a_retry(self):
        add = {**self.args("add", category="ofx", effect_id="ofx.blur"), "items": [1]}
        # The effect lands under an id written another way than the catalog's.
        with mock.patch.object(rf.Effect, "GetInfo", lambda e: {"id": e.id.upper()}):
            _, real = self.run_tool("item_effect_set", add)
        detail = real["results"][0]["detail"]
        self.assertEqual((real["results"][0]["ok"], detail["returned"], real["exit_status"]),
                         (False, True, 1))
        self.assertEqual([r["id"] for r in detail["read_back"]], ["OFX.BLUR"])
        self.assertIn("an effect was added (the category grew by 1), and 'ofx.blur' does not "
                      "read back once: look at the item in Resolve first",
                      detail["before_any_retry"])
        self.assertIn("did add the ofx effect 'ofx.blur' to 0 of 1 item(s)", real["summary"])
        self.assertIn("AN EFFECT WAS OR MAY HAVE BEEN ADDED TO ITEM(S) [1]", real["summary"])
        self.assertEqual(len(self.items[0].effects), 1)

        # AddEffect answers with an effect and the list does not show it yet.
        with mock.patch.object(rf.Item, "AddEffect",
                               lambda it, category, id: rf.Effect(it, category, id)):
            _, real = self.run_tool("item_effect_set", {**add, "items": [2]})
        detail = real["results"][0]["detail"]
        self.assertEqual((real["results"][0]["ok"], detail["read_back"]), (False, []))
        self.assertIn("an effect may have been added, and", detail["before_any_retry"])
        self.assertIn("ADDED TO ITEM(S) [2]", real["summary"])

        # The list reads at the dry run and at the plan, and not after the add.
        listed = rf.Item.GetEffects
        rf.CALLS.clear()

        def once_added(it, category):
            return None if "AddEffect" in self.names() else listed(it, category)

        with mock.patch.object(rf.Item, "GetEffects", once_added):
            _, real = self.run_tool("item_effect_set", {**add, "items": [3]})
        detail = real["results"][0]["detail"]
        self.assertEqual((real["results"][0]["ok"], detail["read_back"]), (False, None))
        self.assertIn("an effect may have been added", detail["before_any_retry"])
        self.assertEqual(self.ids(self.items[2]), ["ofx.blur"])

    def test_the_read_back_decides_whatever_the_call_answered(self):
        add = {**self.args("add", category="ofx", effect_id="ofx.blur"), "items": [1]}
        lands = rf.Item.AddEffect
        with mock.patch.object(rf.Item, "AddEffect",
                               lambda it, category, id: lands(it, category, id) and None):
            _, real = self.run_tool("item_effect_set", add)
        detail = real["results"][0]["detail"]
        self.assertEqual((real["results"][0]["ok"], detail["returned"], real["exit_status"]),
                         (True, False, 0))
        self.assertNotIn("before_any_retry", detail)
        self.assertEqual(self.ids(self.items[0]), ["ofx.blur"])

        takes = rf.Effect.SetIsEnabled
        with mock.patch.object(rf.Effect, "SetIsEnabled",
                               lambda e, on: takes(e, on) and None):
            _, real = self.run_tool("item_effect_set", {**self.args(
                "disable", effect_id="ofx.blur"), "items": [1]})
        self.assertEqual((self.items[0].effects[0].enabled, real["results"][0]["ok"],
                          real["results"][0]["detail"]["returned"], real["exit_status"]),
                         (False, True, [None], 0))
        self.assertIn("did disable 'ofx.blur' on 1 of 1 item(s)", real["summary"])

    def test_a_move_is_checked_against_the_whole_order(self):
        self.put(self.items[0], "ofx.blur", "ofx.glow", "ofx.blur")
        move = {**self.args("move", category="ofx", index=3, to_index=1), "items": [1]}
        # SetIndex says yes and moves nothing: the other blur already sits at index 1.
        with mock.patch.object(rf.Effect, "SetIndex", lambda e, index: True):
            dry, real = self.run_tool("item_effect_set", move)
        self.assertEqual(dry["targets"][0]["want"], ["ofx.blur", "ofx.blur", "ofx.glow"])
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertEqual(self.ids(self.items[0]), ["ofx.blur", "ofx.glow", "ofx.blur"])
        moves = rf.Effect.SetIndex
        with mock.patch.object(rf.Effect, "SetIndex", lambda e, index: moves(e, index) and None):
            _, real = self.run_tool("item_effect_set", move)  # it moves and answers nothing
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["returned"],
                          real["exit_status"]), (True, [None], 0))
        self.assertEqual(self.ids(self.items[0]), ["ofx.blur", "ofx.blur", "ofx.glow"])

    def test_each_write_is_made_with_its_timeline_current_and_the_ui_is_put_back(self):
        self.assertIsNot(self.project.current, self.look)
        self.put(self.items[0], "ofx.glow")
        current = []

        def noting(method):
            def call_it(*a):
                current.append((method.__name__, self.project.current.name))
                return method(*a)
            return call_it

        with mock.patch.object(rf.Item, "AddEffect", noting(rf.Item.AddEffect)), \
                mock.patch.object(rf.Effect, "SetIsEnabled", noting(rf.Effect.SetIsEnabled)), \
                mock.patch.object(rf.Effect, "SetIndex", noting(rf.Effect.SetIndex)):
            for args in (self.args("add", category="ofx", effect_id="ofx.blur"),
                         self.args("disable", effect_id="ofx.blur"),
                         self.args("enable", effect_id="ofx.blur"),
                         self.args("move", effect_id="ofx.blur", to_index=1)):
                _, real = self.run_tool("item_effect_set", {**args, "items": [1]})
                self.assertEqual((real["results"][0]["ok"], real["exit_status"],
                                  real["ui_restore_problems"]), (True, 0, []))
                self.assertIs(self.project.current, self.edit)
        self.assertEqual(current, [(name, "Look [auto]") for name in
                                   ("AddEffect", "SetIsEnabled", "SetIsEnabled", "SetIndex")])

    def test_a_timeline_that_cannot_be_made_current_is_not_written_to(self):
        add = self.args("add", category="ofx", effect_id="ofx.blur")
        dry = call("item_effect_set", add, self.resolve)
        with mock.patch.object(rf.Project, "SetCurrentTimeline", lambda p, tl: False):
            with self.assertRaisesRegex(api.WriteNotApplied, "'Look \\[auto\\]' current to write"):
                call("item_effect_set", {**add, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertNotIn("AddEffect", self.names())

    def test_what_the_switch_shows_is_what_is_written_to(self):
        """The items and effects are fetched again once the timeline is current."""
        add = {**self.args("add", category="ofx", effect_id="ofx.blur"), "items": [1]}
        dry = call("item_effect_set", add, self.resolve)
        real_run = {**add, "dry_run": False, "plan_sha": dry["plan_sha"]}
        switch, listed = rf.Project.SetCurrentTimeline, rf.Item.GetEffects

        # A build that lists an item's effects only with its timeline current.
        self.put(self.items[0], "ofx.blur")

        def only_current(it, category):
            return listed(it, category) if self.project.current is self.look else []

        with mock.patch.object(rf.Item, "GetEffects", only_current):
            real = call("item_effect_set", real_run, self.resolve)
        self.assertIn("nothing was added", real["results"][0]["detail"]["not_written"])
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertNotIn("AddEffect", self.names())

        # The handles from before the switch are stale: a disable must use the new ones.
        stale = self.items[0]
        off = {**self.args("disable", effect_id="ofx.blur"), "items": [1]}

        def renew(project, tl):
            if tl is self.look:
                tl.tracks["video"][0] = [rf._copy_item(it) for it in tl.tracks["video"][0]]
            return switch(project, tl)

        with mock.patch.object(rf.Project, "SetCurrentTimeline", renew):
            _, real = self.run_tool("item_effect_set", off)
        self.assertEqual((real["results"][0]["ok"], stale.effects[0].enabled,
                          self.look.tracks["video"][0][0].effects[0].enabled),
                         (True, True, False))

        # An edit between the plan and the switch: the positions no longer name the plan's items.
        def edited(project, tl):
            if tl is self.look:
                tl.tracks["video"][0] = tl.tracks["video"][0][1:]
            return switch(project, tl)

        dry = call("item_effect_set", {**add, "items": [2]}, self.resolve)
        with mock.patch.object(rf.Project, "SetCurrentTimeline", edited):
            with self.assertRaisesRegex(workflows.Refused, "changed since the plan"):
                call("item_effect_set", {**add, "items": [2], "dry_run": False,
                                         "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertNotIn("AddEffect", self.names())
        self.assertIs(self.project.current, self.edit)

    def test_an_item_left_out_of_the_plan_is_read_again_with_the_timeline_current(self):
        listed = rf.Item.GetEffects
        self.put(self.items[0], "ofx.blur", "ofx.glow")

        self.resolve.effects_list["video"].append({**BLUR, "id": "ofx.new"})
        ghost = rf.Item("ghost", 0, 1)  # what item 1 shows while another timeline is current

        def by_timeline(it, category):
            away = it is self.items[0] and self.project.current is not self.look
            return listed(ghost if away else it, category)

        for args, shown, enabled in (
                (self.args("add", category="ofx", effect_id="ofx.new"), "ofx.new", True),
                (self.args("disable", effect_id="ofx.blur"), "ofx.blur", False),
                (self.args("move", effect_id="ofx.glow", to_index=1), "ofx.glow", True)):
            ghost.effects = [rf.Effect(ghost, "ofx", shown, enabled=enabled)]
            with self.subTest(args["action"]), \
                    mock.patch.object(rf.Item, "GetEffects", by_timeline):
                with self.assertRaisesRegex(workflows.Refused, "#1 A001 no longer reads"):
                    self.run_tool("item_effect_set", {**args, "items": [1]})
                self.assertIs(self.project.current, self.edit)
        self.assertFalse({"AddEffect", "SetIsEnabled", "SetIndex"} & set(self.names()))
        _, real = self.run_tool("item_effect_set",
                                self.args("enable", effect_id="ofx.blur", items=[1]))
        self.assertEqual((real["results"], real["ui_restore_problems"], real["exit_status"]),
                         ([], [], 0))

    def test_a_timeline_a_person_made_is_warned_and_snapshotted_first(self):
        self.put(self.other, "ofx.glow")
        args = {"timeline": "Edit", "action": "disable", "items": [1], "effect_id": "ofx.glow"}
        dry, real = self.run_tool("item_effect_set", args)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline"))
        names = self.names()
        self.assertLess(names.index("DuplicateTimeline"), names.index("SetIsEnabled"))
        self.assertEqual(real["snapshot"][0]["kind"], "timeline")
        kept = self.project.timelines[-1].tracks["video"][0][0].effects[0]
        self.assertEqual((kept.enabled, self.other.effects[0].enabled), (True, False))
        self.assertEqual((real["leaks"], real["exit_status"]), ([], 0))
        self.assertEqual(self.project.current, self.edit)
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_remove_takes_one_named_effect_after_a_copy_that_holds_it(self):
        self.put(self.items[0], "ofx.blur", "ofx.glow")
        self.put(self.items[0], "fusion.shake", category="fusion")
        args = {**self.args("remove", effect_id="ofx.blur"), "items": [1]}
        dry, real = self.run_tool("item_effect_set", args)
        self.assertIn("would REMOVE 'ofx.blur' from 1 item(s)", dry["summary"])
        self.assertTrue(any("settings are deleted with it" in w for w in dry["warnings"]))
        self.assertEqual((self.ids(self.items[0]), self.ids(self.items[0], "fusion")),
                         (["ofx.glow"], ["fusion.shake"]))
        detail = real["results"][0]["detail"]
        self.assertEqual((real["results"][0]["ok"], detail["returned"], detail["rest_unchanged"],
                          detail["not_read"], real["leaks"], real["exit_status"]),
                         (True, True, True, [], [], 0))
        names = self.names()  # an [auto] timeline is copied too, before the delete
        self.assertLess(names.index("DuplicateTimeline"), names.index("DeleteEffects"))
        self.assertIn("holds it", real["way_back"])
        self.assertIn(real["way_back"], real["summary"])
        self.assertEqual(self.ids(self.project.timelines[-1].tracks["video"][0][0]),
                         ["ofx.blur", "ofx.glow"])
        self.assertIs(self.project.current, self.edit)
        with self.assertRaisesRegex(workflows.Refused, "no effect with id 'ofx.blur'"):
            call("item_effect_set", args, self.resolve)

    def test_remove_by_index_of_one_of_two_with_the_same_id(self):
        first, second = self.put(self.items[0], "ofx.blur", "ofx.blur")
        by_id = {**self.args("remove", effect_id="ofx.blur"), "items": [1]}
        with self.assertRaisesRegex(workflows.Refused, "carries 2 effects"):
            call("item_effect_set", by_id, self.resolve)
        dry, real = self.run_tool("item_effect_set", {
            **self.args("remove", category="ofx", index=2), "items": [1]})
        self.assertTrue(any("cannot tell which of them went" in w for w in dry["warnings"]))
        self.assertEqual((self.items[0].effects, real["exit_status"]), ([first], 0))

    def test_a_remove_is_judged_by_everything_the_item_carries(self):
        deletes = rf.Item.DeleteEffects
        args = {**self.args("remove", effect_id="ofx.blur"), "items": [1]}

        def run(answer):
            self.items[0].effects = []
            self.put(self.items[0], "ofx.blur", "ofx.glow")
            self.put(self.items[0], "fusion.shake", category="fusion")
            with mock.patch.object(rf.Item, "DeleteEffects", answer):
                return self.run_tool("item_effect_set", args)[1]

        def also(kind):
            def answer(it, effects):
                deletes(it, [e for e in it.effects if e.category == kind])
                return deletes(it, effects)
            return answer

        def regrades(it, effects):
            it.graph.nodes.append(("new", "", None))
            return deletes(it, effects)
        for answer, ok in ((lambda it, e: True, False), (also("ofx"), False),
                           (also("fusion"), False), (regrades, False),
                           (lambda it, e: deletes(it, e) and None, True)):
            real = run(answer)
            self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (ok, int(not ok)))

        def leaks(it, effects):
            self.other.effects = []
            return deletes(it, effects)
        self.put(self.other, "ofx.glow")
        self.assertEqual(run(leaks)["leaks"], ["Edit V1 #1"])

    def test_a_remove_whose_copy_or_item_reads_otherwise(self):
        self.put(self.items[0], "ofx.blur", "ofx.glow")
        args = {**self.args("remove", effect_id="ofx.blur"), "items": [1]}
        copies = rf.Timeline.DuplicateTimeline

        def bare(tl, name=None):
            dup = copies(tl, name)
            dup.tracks["video"][0][0].effects = []
            return dup

        def meanwhile(tl, name=None):
            self.put(self.items[0], "ofx.blur")
            return copies(tl, name)
        dry = call("item_effect_set", args, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", meanwhile):
            real = call("item_effect_set", {**args, "dry_run": False,
                                            "plan_sha": dry["plan_sha"]}, self.resolve)
        self.assertIn("nothing was removed", real["results"][0]["detail"]["not_written"])
        self.assertNotIn("DeleteEffects", self.names())
        self.items[0].effects = self.items[0].effects[:2]
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", bare):
            _, real = self.run_tool("item_effect_set", args)
        self.assertEqual(([s["kind"] for s in real["snapshot"]], real["exit_status"]),
                         (["timeline", "project"], 0))
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaises(snapshot.SnapshotFailed):
                self.run_tool("item_effect_set", {**args, "effect_id": "ofx.glow"})
        self.assertEqual(self.ids(self.items[0]), ["ofx.glow"])

    def test_a_failed_snapshot_sets_nothing(self):
        self.put(self.other, "ofx.glow")
        args = {"timeline": "Edit", "action": "disable", "items": [1], "effect_id": "ofx.glow"}
        dry = call("item_effect_set", args, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("item_effect_set", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertNotIn("SetIsEnabled", self.names())


if __name__ == "__main__":
    unittest.main()
