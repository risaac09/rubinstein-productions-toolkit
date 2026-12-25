"""
Tests for rpresolve.methods and the MCP edit_methods tool: every shipped method is
sound, validate names each kind of fault, and to_manifest's output is a version 2
manifest that interchange writes as FCPXML with the method's timing, dissolves and
scales, plus the effects apply_effect takes.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import copy
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import cutlist, interchange, methods  # noqa: E402
from rpresolve.cmd_effect import WIRING  # noqa: E402
from rpresolve.mcp import server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402

IDS = ["beat-burst", "cutout-clones", "matte-title", "punch-montage", "scale-window-stack",
       "slow-cinematic", "tempo-ladder", "word-burst"]


def fills(m, gap=2.0):
    """One fill per slot, each from its own place in one of two made-up sources, with
    room for dissolve handles either side."""
    out, t = [], 5.0
    for i, s in enumerate(m["slots"]):
        out.append({"source_path": f"/nowhere/src{i % 2}.mov", "in": t, "out": t + s["seconds"]})
        t += s["seconds"] + gap
    return out


class TestShippedMethods(unittest.TestCase):
    def test_every_method_is_sound(self):
        ms = methods.list_methods()
        self.assertEqual([m["id"] for m in ms], IDS)
        for m in ms:
            self.assertEqual(methods.validate(m), [], m["id"])
            self.assertEqual(methods.load(m["id"]), m)

    def test_file_names_are_ids_and_effects_are_macros(self):
        for name in os.listdir(methods.METHOD_DIR):
            m = methods.load(os.path.join(methods.METHOD_DIR, name))
            self.assertEqual(name, m["id"] + ".json")
            for s in m["slots"]:
                self.assertTrue(s["effect"] is None or s["effect"] in WIRING)

    def test_unknown_method(self):
        with self.assertRaisesRegex(ValueError, "no edit method 'nope'"):
            methods.load("nope")

    def test_no_method_sets_a_default_look(self):
        # decision of 2026-12-10: a look is applied only when the caller names one
        for name in sorted(os.listdir(methods.METHOD_DIR)):
            with open(os.path.join(methods.METHOD_DIR, name), encoding="utf-8") as f:
                self.assertIsNone(json.load(f)["look"], name)

    def test_a_plan_from_a_method_with_no_look_has_no_look_step(self):
        from rpresolve import drafts
        m = methods.load("beat-burst")
        man = methods.to_manifest(m, fills(m))
        self.assertIsNone(man["method"]["look"])
        self.assertFalse([e for e in man["effects"] if "look" in e["effect"] or "grade" in e["effect"]])
        self.assertFalse([s for s in man["method"]["ui_steps"] if "look" in json.dumps(s).lower()])
        with tempfile.TemporaryDirectory() as work:
            jobs, info = drafts.plan_jobs({"name": "p", "method": m, "manifest": man}, work, False,
                                          camera="S5II")
        self.assertIsNone(info["lut"])
        self.assertFalse([j for j in jobs if "lut3d" in " ".join(j["cmd"])])
        self.assertFalse([n for n in info["notes"] if n.startswith("look ")])  # "look X not applied"


class TestValidate(unittest.TestCase):
    def setUp(self):
        self.m = methods.load("punch-montage")

    def problems(self, change):
        m = copy.deepcopy(self.m)
        change(m)
        return " | ".join(methods.validate(m))

    def test_faults_are_named(self):
        cases = [
            (lambda m: m.update(fits=["travel", "beach"]), "fits tag 'beach'"),
            (lambda m: m.update(aspect="1:1"), "aspect"),
            (lambda m: m.update(look="no-such-look"), "look"),
            (lambda m: m.update(bpm=[130, 100]), "bpm"),
            (lambda m: m.update(extra=1), "unknown field 'extra'"),
            (lambda m: m["rules"].update(end="fade:1"), "rules.end"),
            (lambda m: m.update(length_s=20), "length_s"),
            (lambda m: m["slots"][0].update(move="zoom"), "slot 1: move"),
            (lambda m: m["slots"][0].update(effect="glow"), "slot 1: effect"),
            (lambda m: m["slots"][0].update(role="the runner at the lake"), "slot 1: role must be one of"),
            (lambda m: m["slots"][0].update(speed=0.5, effect="zoom-push"), "takes no effect"),
            (lambda m: m["slots"][0].update(seconds=0.05), "slot 1: seconds"),
            (lambda m: m["slots"][0].update(transition_out={"type": "cut", "frames": 3}),
             "a cut has 0 frames"),
            (lambda m: m["slots"][-1].update(transition_out={"type": "dissolve", "frames": 2}),
             "last slot"),
            (lambda m: m["slots"][1].update(text="caption"), "slot 2: text"),
            (lambda m: m["slots"][1].pop("query"), "slot 2: missing field 'query'"),
        ]
        for change, want in cases:
            self.assertIn(want, self.problems(change))
        self.assertEqual(self.problems(lambda m: None), "")


class TestSecondaries(unittest.TestCase):
    A = {"kind": "window", "target": "face", "why": "the face sits a stop under"}
    B = {"kind": "magic-mask", "target": "person", "why": "the sky look stays off skin"}

    def with_sec(self, sec, slot=1):
        m = copy.deepcopy(methods.load("punch-montage"))
        if sec is not None:
            m["slots"][slot]["secondaries"] = sec
        return m

    def test_absent_and_valid_are_sound(self):
        self.assertEqual(methods.validate(self.with_sec(None)), [])
        self.assertEqual(methods.validate(self.with_sec([self.A, self.B])), [])

    def test_each_bad_case_is_named(self):
        bad = {"an empty list": [], "not a list": "window", "not an object": ["window"],
               "unknown kind": [{**self.A, "kind": "vignette"}],
               "missing why": [{"kind": "window", "target": "face"}],
               "extra key": [{**self.A, "name": "x"}],
               "blank target": [{**self.A, "target": " "}],
               "non-string why": [{**self.A, "why": 3}]}
        for name, sec in bad.items():
            with self.subTest(name):
                p = methods.validate(self.with_sec(sec))
                self.assertTrue(p and all(x.startswith("slot 2: ") for x in p), p)

    def test_to_manifest_gives_one_colour_step_each(self):
        m = self.with_sec([self.A, self.B])
        steps = methods.to_manifest(m, fills(m))["method"]["ui_steps"]
        got = [x for x in steps if x["page"] == "Color"]
        self.assertEqual([(x["target"], x["control"], x["value"], x["why"]) for x in got],
                         [("span 1: face", "window", "face", self.A["why"]),
                          ("span 1: person", "magic-mask", "person", self.B["why"])])
        self.assertEqual([x["panel"] for x in got],
                         ["Windows palette", "Magic Mask palette"])

    OFX = {"kind": "ofx", "target": "sky", "why": "a glow the grade cannot give", "ref": "com.example.glow"}
    DRX = {"kind": "drx", "target": "face", "why": "the tracked window saved once", "ref": "/g/face.drx"}
    LUT = {"kind": "lut", "target": "whole frame", "why": "the baked curve", "ref": "/g/curve.cube"}

    def test_api_kinds_need_a_ref_and_screen_kinds_refuse_one(self):
        self.assertEqual(methods.validate(self.with_sec(
            [self.OFX, self.DRX, {**self.DRX, "mode": 0}, {**self.DRX, "mode": 2}, self.LUT,
             {**self.LUT, "node": 2}, {**self.LUT, "ref": "looks/curve.cube"}])), [])
        bad = {"ofx without ref": {k: v for k, v in self.OFX.items() if k != "ref"},
               "blank ref": {**self.OFX, "ref": " "},
               "ref on a window": {**self.A, "ref": "x"},
               "node on a drx": {**self.DRX, "node": 1},
               "node 0": {**self.LUT, "node": 0},
               "node true": {**self.LUT, "node": True},
               "mode on a lut": {**self.LUT, "mode": 1},
               "mode 3": {**self.DRX, "mode": 3},
               "mode true": {**self.DRX, "mode": True},
               "mode 1.0": {**self.DRX, "mode": 1.0},
               "relative drx": {**self.DRX, "ref": "face.drx"},
               "drx that is no still": {**self.DRX, "ref": "/g/face.cube"},
               "lut that is no cube": {**self.LUT, "ref": "/g/curve.drx"}}
        for name, sec in bad.items():
            with self.subTest(name):
                p = methods.validate(self.with_sec([sec]))
                self.assertEqual(len(p), 1, p)
                self.assertTrue(p[0].startswith("slot 2: secondaries 1: "), p)

    def test_api_kinds_compile_to_the_tool_and_its_arguments_not_to_a_screen_step(self):
        m = self.with_sec([self.A, self.OFX, self.DRX, {**self.LUT, "node": 3}, self.LUT,
                           {**self.DRX, "mode": 1}])
        method = methods.to_manifest(m, fills(m))["method"]
        self.assertEqual([x["control"] for x in method["ui_steps"] if x["page"] == "Color"], ["window"])
        self.assertEqual(method["api_steps"], [
            {"target": "span 1: sky", "span": 1, "tool": "item_effect_set",
             "args": {"action": "add", "category": "ofx", "effect_id": "com.example.glow"},
             "why": self.OFX["why"]},
            {"target": "span 1: face", "span": 1, "tool": "apply_grade",
             "args": {"drx": {"path": "/g/face.drx"}}, "why": self.DRX["why"]},
            {"target": "span 1: whole frame", "span": 1, "tool": "apply_grade",
             "args": {"lut": {"path": "/g/curve.cube", "node": 3}}, "why": self.LUT["why"]},
            {"target": "span 1: whole frame", "span": 1, "tool": "apply_grade",
             "args": {"lut": {"path": "/g/curve.cube", "node": 1}}, "why": self.LUT["why"]},
            # mode 1 or 2 keeps a tracked window; mode 0, apply_grade's default, drops it (T19)
            {"target": "span 1: face", "span": 1, "tool": "apply_grade",
             "args": {"drx": {"path": "/g/face.drx", "mode": 1}}, "why": self.DRX["why"]}])
        plain = self.with_sec([self.A])
        self.assertNotIn("api_steps", methods.to_manifest(plain, fills(plain))["method"])

    def test_a_tracker_on_a_word_slot_goes_to_fusion(self):
        m = methods.load("matte-title")
        m["slots"][0]["secondaries"] = [{"kind": "tracker", "target": "wall",
                                         "why": "the word sticks to it"}]
        steps = methods.to_manifest(m, fills(m))["method"]["ui_steps"]
        self.assertEqual([x["page"] for x in steps if x["control"] == "tracker"], ["Fusion"])


class TestToManifest(unittest.TestCase):
    def test_round_trips_through_interchange(self):
        for mid in IDS:
            m = methods.load(mid)
            man = methods.to_manifest(m, fills(m))
            cutlist.validate_manifest(json.loads(json.dumps(man)), allow_no_speech=True)
            self.assertEqual(man["version"], 2)
            self.assertIs(man["speech"], False)
            spans = man["clips"][0]["spans"]
            self.assertEqual(len(spans), len(m["slots"]))
            text, report = interchange.build(man, "fcpxml")
            self.assertEqual(report["spans"], len(spans), mid)
            want = sum(cutlist.frame(s["out"], m["fps"]) - cutlist.frame(s["in"], m["fps"])
                       for s in spans)
            self.assertEqual(report["frames"], want, mid)
            dissolves = sum(1 for s in m["slots"] if s["transition_out"]["type"] == "dissolve")
            self.assertEqual(report["transitions"], dissolves, mid)
            self.assertEqual(text.count("<transition "), dissolves, mid)
            want = []
            for i, s in enumerate(m["slots"]):
                if s["effect"]:
                    want.append({"span_index": i, "effect": s["effect"]})
                if s["speed"] != 1:
                    want.append({"span_index": i, "effect": "retime",
                                 "params": {"speed": s["speed"]}})
            self.assertEqual(man["effects"], want, mid)

    def test_timing_scale_and_hand_steps(self):
        m = methods.load("punch-montage")
        man = methods.to_manifest(m, fills(m))
        spans = man["clips"][0]["spans"]
        self.assertEqual(spans[0]["out"] - spans[0]["in"], 1.71)
        self.assertEqual(spans[1]["scale"], 1.15)
        self.assertNotIn("scale", spans[0])
        self.assertEqual(man["method"]["end"], "black:0.7")
        steps = {(x["target"], x["control"]): x for x in man["method"]["ui_steps"]}
        self.assertNotIn(("span 7", "Speed"), steps)
        self.assertIn({"span_index": 7, "effect": "retime", "params": {"speed": 0.7}},
                      man["effects"])
        self.assertEqual(steps[("span 2", "Styled Text")]["page"], "Fusion")
        self.assertEqual(steps[("after span 14", "Color and Duration")]["value"],
                         "black, 0.7 s, after the last item")
        for x in man["method"]["ui_steps"]:
            self.assertEqual(set(x), {"target", "page", "panel", "control", "value", "why"})
        self.assertEqual([s["path"] for s in man["sources"]],
                         ["/nowhere/src0.mov", "/nowhere/src1.mov"])
        wipe = methods.to_manifest(methods.load("slow-cinematic"),
                                   fills(methods.load("slow-cinematic")))
        w = [x for x in wipe["method"]["ui_steps"] if x["target"] == "the cut into span 5"]
        self.assertEqual(w[0]["panel"], "Effects > Video Transitions > Wipe > Edge Wipe")
        self.assertEqual(w[0]["value"], "29 frames, centred on the cut")

    def test_a_named_word_goes_to_the_text_effect_as_a_param(self):
        m = methods.load("punch-montage")
        i = next(k for k, s in enumerate(m["slots"]) if s["text"] == "word")
        self.assertIn(m["slots"][i]["effect"], methods.TEXT_MACROS)
        f = fills(m)
        f[i]["text"] = "HOME"
        man = methods.to_manifest(m, f)
        self.assertIn({"span_index": i, "effect": m["slots"][i]["effect"],
                       "params": {"text": "HOME"}}, man["effects"])
        self.assertFalse([x for x in man["method"]["ui_steps"] if x["control"] == "Styled Text"])
        f[i]["text"] = " "
        with self.assertRaisesRegex(ValueError, "non-empty word"):
            methods.to_manifest(m, f)

    def test_the_matte_slot_gets_the_magic_mask_recipe_step(self):
        m = methods.load("matte-title")
        i = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] == "person-matte-text")
        f = fills(m)
        f[i]["text"] = "HOME"
        man = methods.to_manifest(m, f)
        (step,) = [x for x in man["method"]["ui_steps"] if x["target"] == f"span {i}"]
        self.assertEqual((step["page"], step["panel"]),
                         ("Fusion", "comp rp-fx person-matte-text > SubjectMatte_PLACEHOLDER"))
        self.assertEqual(step["control"], "replace with a Person Magic Mask (Better)")
        for want in ("Track Forward and Reverse", "2 to 5 px", "Merge2.EffectMask",
                     "delete the placeholder", "get_image", "fusion-macros.md",
                     "untested live", "sandbox project first"):
            self.assertIn(want, step["value"])
        self.assertIn("in front of the subject", step["why"])

    def test_the_word_step_names_the_comp_of_the_slots_own_text_effect(self):
        m = methods.load("matte-title")
        i = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] == "person-matte-text")
        man = methods.to_manifest(m, fills(m))  # no word in the fill
        panels = [x["panel"] for x in man["method"]["ui_steps"] if x["target"] == f"span {i}"]
        self.assertIn("comp rp-fx person-matte-text > Text1", panels)
        self.assertNotIn("comp rp-fx text-word > Text1", panels)
        m = methods.load("cutout-clones")
        i = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] == "text-word")
        man = methods.to_manifest(m, fills(m))
        self.assertIn("comp rp-fx text-word > Text1",
                      [x["panel"] for x in man["method"]["ui_steps"] if x["target"] == f"span {i}"])

    def test_a_fill_gain_is_the_flash_params_gain(self):
        m = methods.load("punch-montage")
        i = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] == "exposure-flash")
        f = fills(m)
        plain = methods.to_manifest(m, f)
        self.assertIn({"span_index": i, "effect": "exposure-flash"}, plain["effects"])
        f[i]["gain"] = 10
        man = methods.to_manifest(m, f)
        self.assertIn({"span_index": i, "effect": "exposure-flash", "params": {"gain": 10}},
                      man["effects"])
        self.assertEqual(len(man["effects"]), len(plain["effects"]))
        f[i]["gain"] = 1
        self.assertIn("gain", [e for e in methods.to_manifest(m, f)["effects"]
                               if e["span_index"] == i][0]["params"])

    def test_a_gain_outside_1_to_20_or_off_a_flash_slot_is_refused(self):
        m = methods.load("punch-montage")
        i = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] == "exposure-flash")
        other = next(k for k, sl in enumerate(m["slots"]) if sl["effect"] != "exposure-flash")
        for bad in (0.5, 21, "2", True, float("nan")):
            f = fills(m)
            f[i]["gain"] = bad
            with self.assertRaisesRegex(ValueError, "a number from 1 to 20"):
                methods.to_manifest(m, f)
        f = fills(m)
        f[other]["gain"] = 2
        with self.assertRaisesRegex(ValueError, "gain is for an exposure-flash slot"):
            methods.to_manifest(m, f)

    def test_retime_and_reframe_pan_are_not_slot_effects(self):
        m = methods.load("punch-montage")
        for e in ("retime", "reframe-pan"):
            m["slots"][0]["effect"] = e
            self.assertIn("leave effect null", " | ".join(methods.validate(m)))

    def test_braw_sources_get_a_decode_recipe(self):
        m = methods.load("slow-cinematic")
        f = fills(m)
        for x in f[::2]:
            x["source_path"] = "/nowhere/A001_C002.BRAW"
        man = methods.to_manifest(m, f)
        braw = [x for x in man["method"]["ui_steps"] if x["control"] == "Decode Using"]
        self.assertEqual(len(braw), 1)
        self.assertEqual((braw[0]["page"], braw[0]["panel"], braw[0]["value"]),
                         ("Color", "Camera Raw palette", "Clip"))
        self.assertIn("never from Project Settings", braw[0]["why"])
        self.assertTrue(braw[0]["target"].startswith("every item from source s1"))
        plain = methods.to_manifest(m, fills(m))
        self.assertFalse(any(x["control"] == "Decode Using" for x in plain["method"]["ui_steps"]))

    def test_refusals(self):
        m = methods.load("punch-montage")
        f = fills(m)
        with self.assertRaisesRegex(ValueError, "one fill per slot"):
            methods.to_manifest(m, f[:-1])
        short = copy.deepcopy(f)
        short[0]["out"] = short[0]["in"] + 1.0
        with self.assertRaisesRegex(ValueError, "slot 1 .*holds 1.000 s"):
            methods.to_manifest(m, short)
        rel = copy.deepcopy(f)
        rel[0]["source_path"] = "src.mov"
        with self.assertRaisesRegex(ValueError, "absolute"):
            methods.to_manifest(m, rel)
        overlap = copy.deepcopy(f)
        overlap[2] = dict(overlap[0], out=overlap[0]["in"] + 4)
        with self.assertRaisesRegex(ValueError, "slot 3 .*: its fill overlaps slot 1"):
            methods.to_manifest(m, overlap)

    def test_reuse_marks_the_later_span(self):
        m = methods.load("word-burst")
        f = fills(m)
        f[-2] = dict(f[0], out=f[0]["in"] + 2)
        man = methods.to_manifest(m, f)
        self.assertTrue(man["clips"][0]["spans"][-2]["reuse"])
        cutlist.validate_manifest(man, allow_no_speech=True)


class TestTool(unittest.TestCase):
    def call(self, args):
        return server.build_registry().get("edit_methods").handler(args, ToolContext())

    def test_lists_and_returns_one(self):
        r = self.call({})
        self.assertTrue(r["ok"])
        self.assertEqual([x["id"] for x in r["methods"]], IDS)
        one = self.call({"id": "beat-burst"})
        self.assertEqual(one["method"]["aspect"], "9:16")

    def test_a_bad_file_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.json")
            with open(p, "w") as f:
                json.dump({"edit_method": 1}, f)
            r = self.call({"path": p})
            self.assertFalse(r["ok"])
            self.assertIn("missing field 'slots'", r["summary"])


class TestPrivacy(unittest.TestCase):
    def test_methods_and_macros_hold_no_links_or_handles(self):
        for d in (methods.METHOD_DIR, os.path.join(HERE.parent, "fusion-macros")):
            for name in os.listdir(d):
                text = Path(d, name).read_text(encoding="utf-8")
                self.assertIsNone(re.search(r"https?://|@[A-Za-z0-9_.]+|tiktok|/Users/", text,
                                            re.I), name)


if __name__ == "__main__":
    unittest.main()
