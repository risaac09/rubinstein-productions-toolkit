"""
rpresolve.methods: edit methods, reusable social edit recipes (production/edit-methods.md).

A method is a JSON file in production/edit-methods/: a timed list of slots, each a role
to fill from a shoot, with its move, transition, effect and scale. This module loads and
validates methods and turns a method plus the clips chosen for its slots into a version 2
cut manifest that interchange writes as FCPXML and import_timeline lands in Resolve; the
manifest's `effects` list says which Fusion macro apply_effect puts on which span.

    load(id_or_path)        a method by id or path, validated (ValueError if not)
    validate(m)             the list of problems ([] when the method is sound)
    list_methods()          every method in production/edit-methods/, by id
    to_manifest(m, fills)   fills: one {source_path, in, out} per slot, in seconds, plus an
                            optional text (a word) and gain (an exposure-flash slot's peak)

Stdlib only.
"""

import json
import math
import os
import re

from .cmd_effect import WIRING as MACROS

TEXT_MACROS = ("text-word", "person-matte-text")
SET_ELSEWHERE = ("retime", "reframe-pan")  # a slot's speed and a plan's params set these

METHOD_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "edit-methods")
LOOK_DIR = os.path.join(os.path.dirname(METHOD_DIR), "lutlab-looks")
FITS = ("travel", "event", "outdoor", "people", "food", "night", "motion", "portrait", "nature")
ASPECTS = ("16:9", "9:16", "2.39:1")
ROLES = ("establishing", "hero", "figure", "face", "group", "detail", "movement", "place", "closer")
MOVES = ("push-in", "static", "tilt-up", "pan", "handheld", "forward")
TRANSITIONS = ("cut", "dissolve", "dip", "wipe")
ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
END = re.compile(r"^black:(\d+(?:\.\d+)?)$")

TOP = {"edit_method", "id", "name", "summary", "fits", "aspect", "fps", "length_s", "bpm",
       "look", "rules", "slots"}
TOP_OPTIONAL = {"titles", "sound", "steps"}   # read from a reference by decon (titles, sound map, screen steps)
TITLE = {"text", "in_s", "out_s", "box", "animation", "animation_out"}
TITLE_ANIMATIONS = ("cut", "fade", "slide", "word")
TITLE_OPTIONAL = {"role"}   # decon_titles.ROLES; recipes from before roles have none
TITLE_ROLES = ("caption", "title", "ui")
SOUND_KINDS = ("speech", "sung", "music", "hallucination", "uncertain")
SWELL_KINDS = ("whoosh", "riser")
RULES = {"reuse", "min_shot_s", "snap_to_beat", "end"}
SLOT = {"role", "seconds", "query", "move", "speed", "transition_out", "effect", "scale", "text"}
SLOT_OPTIONAL = {"secondaries", "ramp", "freeze"}
SECONDARY_KINDS = ("window", "qualifier", "magic-mask", "tracker", "resolvefx")  # done on screen
SECONDARY_API = {"ofx": "item_effect_set", "drx": "apply_grade", "lut": "apply_grade"}  # kind: the MCP tool that applies its ref
SECONDARY = {"kind", "target", "why"}
END_PANEL = "Effects > Generators > Solid Color"  # the panel of the end black's ui_step
SECONDARY_PANEL = {"window": "Windows palette", "qualifier": "Qualifier palette",
                   "magic-mask": "Magic Mask palette", "tracker": "Tracker palette",
                   "resolvefx": "OpenFX palette (ResolveFX)"}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def end_black(m):
    """Seconds of black after the last slot (rules.end "black:S"), else 0."""
    e = (m.get("rules") or {}).get("end")
    match = END.match(e) if isinstance(e, str) else None
    return float(match.group(1)) if match else 0.0


def validate(m):
    """Every way m departs from the method format, as sentences; [] when it is sound."""
    if not isinstance(m, dict):
        return ["a method is a JSON object"]
    p = []
    p += [f"unknown field '{k}'" for k in sorted(set(m) - TOP - TOP_OPTIONAL)]
    if "titles" in m:
        p += _title_problems(m["titles"])
    p += [f"missing field '{k}'" for k in sorted(TOP - set(m))]
    if m.get("edit_method") != 1:
        p.append("edit_method must be 1")
    if not isinstance(m.get("id"), str) or not ID.match(m.get("id") or ""):
        p.append("id must be lowercase words joined by hyphens")
    for k in ("name", "summary"):
        if not isinstance(m.get(k), str) or not m.get(k).strip():
            p.append(f"{k} must be a non-empty string")
    fits = m.get("fits")
    if not isinstance(fits, list) or not fits or len(set(map(str, fits))) != len(fits):
        p.append("fits must be a non-empty list without repeats")
    else:
        p += [f"fits tag '{t}' is not one of {', '.join(FITS)}" for t in fits if t not in FITS]
    if m.get("aspect") not in ASPECTS:
        p.append(f"aspect must be one of {', '.join(ASPECTS)}")
    fps = m.get("fps")
    if not _num(fps) or fps <= 0:
        p.append("fps must be a positive number")
        fps = None
    bpm = m.get("bpm")
    if bpm is not None and not (isinstance(bpm, list) and len(bpm) == 2 and all(map(_num, bpm))
                                and 0 < bpm[0] <= bpm[1]):
        p.append("bpm must be null or [low, high] with 0 < low <= high")
    look = m.get("look")
    if look is not None and not (isinstance(look, str) and ID.match(look)
                                 and os.path.isfile(os.path.join(LOOK_DIR, look + ".json"))):
        p.append("look must be null or a look in production/lutlab-looks (its file name, "
                 "such as print-teal)")
    rules = m.get("rules")
    min_shot = 0.0
    if not isinstance(rules, dict):
        p.append("rules must be an object")
    else:
        p += [f"unknown rule '{k}'" for k in sorted(set(rules) - RULES)]
        p += [f"missing rule '{k}'" for k in sorted(RULES - set(rules))]
        for k in ("reuse", "snap_to_beat"):
            if not isinstance(rules.get(k), bool):
                p.append(f"rules.{k} must be true or false")
        if not _num(rules.get("min_shot_s")) or rules.get("min_shot_s") <= 0:
            p.append("rules.min_shot_s must be a positive number")
        else:
            min_shot = rules["min_shot_s"]
        e = rules.get("end")
        if e is not None and not (isinstance(e, str) and END.match(e)):
            p.append('rules.end must be null or "black:S" (seconds of black after the last slot)')
    slots = m.get("slots")
    if not isinstance(slots, list) or not slots:
        return p + ["slots must be a non-empty list"]
    if "sound" in m:
        p += _sound_problems(m["sound"], len(slots))
    st = m.get("steps")
    if "steps" in m and not (isinstance(st, list) and all(_num(x) and x >= 0 for x in st) and st == sorted(st)):
        p.append("steps must be a sorted list of seconds (a screen recording's steps that are no cut)")
    for i, s in enumerate(slots, 1):
        p += [f"slot {i}: {x}" for x in _slot_problems(s, min_shot, i == len(slots))]
    if not p and fps:
        total = sum(s["seconds"] for s in slots) + end_black(m)
        if not _num(m.get("length_s")) or abs(total - m["length_s"]) > 1.0 / fps:
            p.append(f"length_s is {m.get('length_s')}, but the slots and the end black add "
                     f"up to {total:.3f}")
    return p


def _slot_problems(s, min_shot, last):
    if not isinstance(s, dict):
        return ["a slot is an object"]
    p = [f"unknown field '{k}'" for k in sorted(set(s) - SLOT - SLOT_OPTIONAL)]
    p += [f"missing field '{k}'" for k in sorted(SLOT - set(s))]
    if "secondaries" in s:
        p += secondary_problems(s["secondaries"])
    if "ramp" in s:
        r = s["ramp"]
        if not (isinstance(r, list) and len(r) == 2 and all(_num(x) and 0.1 <= x <= 10 for x in r)):
            p.append("ramp must be [speed at the start, speed at the end], each 0.1 to 10")
        if s.get("speed") != 1 or s.get("effect") is not None:
            p.append("a ramp is the item's one retime comp: the slot's speed is 1 and its effect null")
    if "freeze" in s:
        f = s["freeze"]
        if not (isinstance(f, dict) and set(f) == {"at", "seconds"} and _num(f["at"]) and _num(f["seconds"])
                and f["at"] >= 0 and f["seconds"] > 0):
            p.append("freeze must be {at, seconds}: seconds into the slot, and how long it holds")
        elif _num(s.get("seconds")) and f["at"] + f["seconds"] > s["seconds"] + 1e-6:
            p.append("a freeze must end inside its slot")
    if s.get("role") not in ROLES:  # roles any shoot can fill, never one video's subject
        p.append(f"role must be one of {', '.join(ROLES)}")
    if not isinstance(s.get("query"), str) or not s.get("query").strip():
        p.append("query must be a non-empty string")
    if not _num(s.get("seconds")) or s.get("seconds") < min_shot:
        p.append(f"seconds must be a number of at least rules.min_shot_s ({min_shot})")
    if s.get("move") not in MOVES:
        p.append(f"move must be one of {', '.join(MOVES)}")
    if not _num(s.get("speed")) or s.get("speed") <= 0:
        p.append("speed must be a positive number")
    t = s.get("transition_out")
    if not isinstance(t, dict) or set(t) != {"type", "frames"}:
        p.append("transition_out must be {type, frames}")
    elif t["type"] not in TRANSITIONS:
        p.append(f"transition_out.type must be one of {', '.join(TRANSITIONS)}")
    elif not isinstance(t["frames"], int) or isinstance(t["frames"], bool) or t["frames"] < 0:
        p.append("transition_out.frames must be a whole number, 0 or more")
    elif (t["type"] == "cut") != (t["frames"] == 0):
        p.append("a cut has 0 frames and any other transition at least 1")
    elif last and t["type"] != "cut":
        p.append("the last slot ends the method, so its transition_out is a cut "
                 "(rules.end says what follows)")
    if s.get("effect") is not None and _num(s.get("speed")) and s.get("speed") != 1:
        p.append("a slot with a speed other than 1 takes no effect: its retime is the item's "
                 "one Fusion comp")
    if s.get("effect") is not None and s.get("effect") not in MACROS:
        p.append(f"effect must be null or a macro id ({', '.join(sorted(MACROS))})")
    elif s.get("effect") in SET_ELSEWHERE:
        p.append(f"effect {s['effect']} needs values a slot does not hold (retime comes from "
                 "speed); leave effect null")
    sc = s.get("scale")
    if sc is not None and not (isinstance(sc, list) and len(sc) == 2 and all(map(_num, sc))
                               and all(0.1 <= x <= 10 for x in sc)):
        p.append("scale must be null or [start, end], each 0.1 to 10")
    if s.get("text") not in (None, "word"):
        p.append('text must be null or "word"')
    return p


def _title_problems(titles):
    if not isinstance(titles, list):
        return ["titles must be a list"]
    p = []
    for j, t in enumerate(titles, 1):
        w = f"title {j}"
        if not isinstance(t, dict):
            p.append(f"{w}: a title is {{{', '.join(sorted(TITLE))}}}")
            continue
        p += [f"{w}: unknown field '{k}'" for k in sorted(set(t) - TITLE - TITLE_OPTIONAL)]
        if "role" in t and t["role"] not in TITLE_ROLES:
            p.append(f"{w}: role must be one of {', '.join(TITLE_ROLES)}")
        p += [f"{w}: missing field '{k}'" for k in sorted(TITLE - set(t))]
        if not (isinstance(t.get("text"), str) and t["text"].strip()):
            p.append(f"{w}: text must be a non-empty string")
        if not (_num(t.get("in_s")) and _num(t.get("out_s")) and 0 <= t["in_s"] < t["out_s"]):
            p.append(f"{w}: in_s and out_s must be seconds with 0 <= in_s < out_s")
        b = t.get("box")
        if not (isinstance(b, dict) and set(b) == {"x", "y", "w", "h"} and all(map(_num, b.values()))
                and b["w"] > 0 and b["h"] > 0 and b["x"] >= 0 and b["y"] >= 0
                and b["x"] + b["w"] <= 1.001 and b["y"] + b["h"] <= 1.001):
            p.append(f"{w}: box must be {{x, y, w, h}}, a share of the frame from its top left, inside it")
        for k in ("animation", "animation_out"):
            if k in t and t[k] not in TITLE_ANIMATIONS:
                p.append(f"{w}: {k} must be one of {', '.join(TITLE_ANIMATIONS)}")
    return p


def _sound_problems(sd, n_slots):
    """sound: {integrated_lufs, lra_lu, curve_db, spans, hits[, swells]} from decon's sound map."""
    if not isinstance(sd, dict):
        return ["sound must be an object"]
    keys = {"integrated_lufs", "lra_lu", "curve_db", "spans", "hits"}
    optional = {"swells"}
    p = [f"sound: unknown field '{k}'" for k in sorted(set(sd) - keys - optional)]
    p += [f"sound: missing field '{k}'" for k in sorted(keys - set(sd))]
    for k in ("integrated_lufs", "lra_lu"):
        if k in sd and sd[k] is not None and not _num(sd[k]):
            p.append(f"sound.{k} must be a number or null")
    c = sd.get("curve_db")
    if "curve_db" in sd and not (isinstance(c, list) and all(x is None or _num(x) for x in c)):
        p.append("sound.curve_db must be a list of numbers (null where a second has no reading)")
    for j, x in enumerate(sd.get("spans") if isinstance(sd.get("spans"), list) else [], 1):
        if not (isinstance(x, dict) and set(x) == {"start_s", "end_s", "kind"} and _num(x["start_s"])
                and _num(x["end_s"]) and 0 <= x["start_s"] < x["end_s"] and x["kind"] in SOUND_KINDS):
            p.append(f"sound.spans {j}: {{start_s, end_s, kind}}, start before end, kind one of "
                     f"{', '.join(SOUND_KINDS)}")
    if "spans" in sd and not isinstance(sd["spans"], list):
        p.append("sound.spans must be a list")
    h = sd.get("hits")
    if "hits" in sd and not isinstance(h, list):
        p.append("sound.hits must be a list")
    for j, x in enumerate(h if isinstance(h, list) else [], 1):
        if not (isinstance(x, dict) and set(x) == {"slot", "offset_frames"} and _num(x["offset_frames"])
                and isinstance(x["slot"], int) and not isinstance(x["slot"], bool)
                and 2 <= x["slot"] <= n_slots):
            p.append(f"sound.hits {j}: {{slot, offset_frames}}, slot a whole number from 2 to {n_slots}")
    if "swells" in sd:
        sw = sd["swells"]
        if not isinstance(sw, list):
            p.append("sound.swells must be a list")
        else:
            for j, x in enumerate(sw, 1):
                if not (isinstance(x, dict)
                        and set(x) == {"slot", "offset_frames", "rise_s", "rise_db", "kind"}
                        and isinstance(x["slot"], int) and not isinstance(x["slot"], bool)
                        and 2 <= x["slot"] <= n_slots
                        and _num(x["offset_frames"]) and _num(x["rise_s"]) and x["rise_s"] > 0
                        and _num(x["rise_db"]) and x["rise_db"] > 0 and x["kind"] in SWELL_KINDS):
                    p.append(f"sound.swells {j}: {{slot, offset_frames, rise_s, rise_db, kind}}, "
                             f"slot 2..{n_slots}, kind one of {', '.join(SWELL_KINDS)}")
    return p


def secondary_problems(sec):
    """Every problem with a slot's or a shot's `secondaries`. A screen kind is {kind, target,
    why}; a kind applied by API (SECONDARY_API) also needs `ref`, a `lut` may name a `node`
    and a `drx` a `mode` (apply_grade's drx.mode: 1 or 2 for a still with a tracked window,
    since mode 0 drops the tracking, resolve-traps.md T19)."""
    if not isinstance(sec, list) or not sec:
        return ["secondaries must be a non-empty list (leave the field out for none)"]
    p = []
    for j, x in enumerate(sec, 1):
        w = f"secondaries {j}"
        if not isinstance(x, dict):
            p.append(f"{w}: a secondary is {{kind, target, why}}")
            continue
        kind = x.get("kind")
        api = kind in tuple(SECONDARY_API)
        need = SECONDARY | {"ref"} if api else SECONDARY
        extra = {"node"} if kind == "lut" else {"mode"} if kind == "drx" else set()
        p += [f"{w}: unknown field '{k}'" for k in sorted(set(x) - need - extra)]
        p += [f"{w}: missing field '{k}'" for k in sorted(need - set(x))]
        if "kind" in x and not api and kind not in SECONDARY_KINDS:
            p.append(f"{w}: kind must be one of {', '.join(SECONDARY_KINDS + tuple(SECONDARY_API))}")
        p += [f"{w}: {k} must be a non-empty string" for k in ("target", "why", "ref")
              if k in need and k in x and not (isinstance(x[k], str) and x[k].strip())]
        ref = x.get("ref") if api and isinstance(x.get("ref"), str) else None
        if ref and kind == "drx" and not (os.path.isabs(ref) and ref.lower().endswith(".drx")):
            p.append(f"{w}: a drx ref is the absolute path of a .drx still")
        if ref and kind == "lut" and not ref.lower().endswith(".cube"):
            p.append(f"{w}: a lut ref is the path of a .cube file")
        if kind == "lut" and "node" in x and not (
                isinstance(x["node"], int) and not isinstance(x["node"], bool) and x["node"] >= 1):
            p.append(f"{w}: node must be a whole number from 1")
        if kind == "drx" and "mode" in x and not (type(x["mode"]) is int and x["mode"] in (0, 1, 2)):
            p.append(f"{w}: mode must be 0, 1 or 2")
    return p


def load(id_or_path):
    """A method by id (production/edit-methods/<id>.json) or by path, validated."""
    path = id_or_path
    if ID.match(id_or_path) and not os.path.exists(id_or_path):
        path = os.path.join(METHOD_DIR, id_or_path + ".json")
    if not os.path.isfile(path):
        raise ValueError(f"no edit method '{id_or_path}'; the methods are "
                         f"{', '.join(m['id'] for m in list_methods())}")
    with open(path, encoding="utf-8") as f:
        try:
            m = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: not JSON ({e})")
    problems = validate(m)
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    return m


def list_methods():
    """Every method in production/edit-methods/, validated, sorted by id."""
    return [load(os.path.join(METHOD_DIR, n)) for n in sorted(os.listdir(METHOD_DIR))
            if n.endswith(".json")]


def ui_step(target, page, panel, control, value, why):
    """One step the scripting API cannot do, as a computer-use recipe: the session runs
    it in Resolve after asking for access (it is never left for the operator)."""
    return {"target": target, "page": page, "panel": panel, "control": control,
            "value": value, "why": why}


def braw_steps(sources):
    """A recipe per BRAW source: Camera Raw 'Decode Using: Clip', so each clip decodes
    with its own metadata. No documented API sets it (Resolve 21.2: no clip property;
    the only BRAW call is TimelineItem.UpdateSidecar), and the project-level Camera Raw
    settings are never changed."""
    return [ui_step(f"every item from source {s['id']} ({os.path.basename(s['path'])})",
                    "Color", "Camera Raw palette", "Decode Using", "Clip",
                    "BRAW decodes from the clip, never from Project Settings > Camera RAW, which "
                    "stay as they are; press Update Sidecar after")
            for s in sources if s["path"].lower().endswith(".braw")]


def secondary_steps(i, secondaries, word):
    """(ui_steps, api_steps) for the secondaries of span i (from 0). A screen kind is a
    ui_step on the Color page, except a tracker when `word` is true: the word lives in its
    Fusion comp. A kind in SECONDARY_API is {target, span, tool, args, why}: the MCP tool
    that applies it and the arguments the secondary settles. The caller adds the project,
    the timeline, the track and the item, which no compiler knows. A drx entry carries
    `mode` only when the secondary gives one, so apply_grade's default (0) stands otherwise.
    Nothing here calls the tools, and item_effect_set (add, category ofx, the id as
    effect_id) is not run live."""
    ui, api = [], []
    for x in secondaries or []:
        target, kind = f"span {i}: {x['target']}", x["kind"]
        if kind in SECONDARY_API:
            args = ({"action": "add", "category": "ofx", "effect_id": x["ref"]} if kind == "ofx"
                    else {"lut": {"path": x["ref"], "node": x.get("node", 1)}} if kind == "lut"
                    else {"drx": {"path": x["ref"], **({"mode": x["mode"]} if "mode" in x else {})}})
            api.append({"target": target, "span": i, "tool": SECONDARY_API[kind], "args": args,
                        "why": x["why"]})
            continue
        fusion = kind == "tracker" and word
        ui.append(ui_step(target, "Fusion" if fusion else "Color",
                          "comp rp-fx > Tracker" if fusion else SECONDARY_PANEL[kind],
                          kind, x["target"], x["why"]))
    return ui, api


def to_manifest(method, fills):
    """A version 2 cut manifest (speech false) for one clip named after the method: one
    span per slot, in slot order. Each span starts at its fill's `in` and runs the slot's
    seconds (the method's timing, not the fill's), so a fill must hold that much. The
    join into a span carries the previous slot's dissolve; a static scale (start equal to
    end) is written as the span's scale. Added beside the manifest's own fields:
    `effects` [{span_index, effect, params?}] for apply_effect (span_index from 0, the
    timeline's clip number less one, which apply_effect takes as `spans`; a span may have several entries): a slot's effect,
    with `params.text` when the fill carries a `text` word and the effect is a text macro,
    or `params.gain` (1 to 20) when the fill carries a `gain` and the effect is exposure-flash,
    and a `retime` entry (`params.speed`) when the slot's speed is not 1. And `method` {id, aspect, look, end, ui_steps}: ui_steps
    are computer-use recipes (ui_step) for what no manifest field or script holds:
    BRAW decode, dips, wipes, animated scales, words no fill names, mattes, a slot's
    `secondaries` (windows, qualifiers, Magic Masks, trackers, ResolveFX), the end black.
    A secondary applied by API (an ofx id, a .drx, a .cube) goes to `method.api_steps`
    instead (secondary_steps), a key that is there only when there is one.
    Raises ValueError on a fill that is too short, on a gain outside 1 to 20 or on a slot that
    is not an exposure-flash, or on two fills that overlap in one source when the method's
    rules.reuse is false."""
    problems = validate(method)
    if problems:
        raise ValueError("the method is not sound: " + "; ".join(problems))
    slots = method["slots"]
    if not isinstance(fills, list) or len(fills) != len(slots):
        raise ValueError(f"{method['id']} has {len(slots)} slots; give one fill per slot")
    fps = method["fps"]
    ids, sources, spans, effects, steps, api_steps = {}, [], [], [], [], []
    for i, (slot, fill) in enumerate(zip(slots, fills)):
        where = f"slot {i + 1} ({slot['role']})"
        if not isinstance(fill, dict) or not isinstance(fill.get("source_path"), str) \
                or not os.path.isabs(fill["source_path"]) \
                or not _num(fill.get("in")) or not _num(fill.get("out")):
            raise ValueError(f"{where}: a fill is {{source_path (absolute), in, out}}")
        if fill["in"] < 0 or fill["out"] - fill["in"] < slot["seconds"] - 0.5 / fps:
            raise ValueError(f"{where}: the fill holds {fill['out'] - fill['in']:.3f} s; "
                             f"the slot needs {slot['seconds']} s")
        if fill.get("text") is not None and not (isinstance(fill["text"], str)
                                                 and fill["text"].strip()):
            raise ValueError(f"{where}: a fill's text is a non-empty word")
        gain = fill.get("gain")
        if gain is not None and slot["effect"] != "exposure-flash":
            raise ValueError(f"{where}: a fill's gain is for an exposure-flash slot; this one "
                             f"has {slot['effect'] or 'no effect'}")
        if gain is not None and not (_num(gain) and 1 <= gain <= 20):
            raise ValueError(f"{where}: a fill's gain is a number from 1 to 20")
        path = fill["source_path"]
        if path not in ids:
            ids[path] = f"s{len(ids) + 1}"
            sources.append({"id": ids[path], "path": path})
        span = {"source": ids[path], "in": round(fill["in"], 6),
                "out": round(fill["in"] + slot["seconds"], 6)}
        prev = slots[i - 1]["transition_out"] if i else None
        if prev and prev["type"] == "dissolve":
            span["transition"] = {"type": "dissolve", "frames": prev["frames"]}
        elif prev and prev["type"] != "cut":
            kind = ("Dissolve > Dip To Color Dissolve (black)" if prev["type"] == "dip"
                    else "Wipe > Edge Wipe")
            steps.append(ui_step(f"the cut into span {i}", "Edit",
                                 f"Effects > Video Transitions > {kind}", "Duration",
                                 f"{prev['frames']} frames, centred on the cut",
                                 "FCPXML carries dissolves only, so the manifest has a cut"))
        sc = slot["scale"]
        if sc and sc[0] == sc[1] and sc[0] != 1:
            span["scale"] = sc[0]
        elif sc and sc[0] != sc[1] and slot["effect"] not in ("zoom-push", "scale-window"):
            steps.append(ui_step(f"span {i}", "Edit", "Inspector > Transform", "Zoom keyframes",
                                 f"{sc[0]} at the first frame, {sc[1]} at the last, ease in "
                                 "and out", "no macro on the span animates the scale"))
        entry = {"span_index": i, "effect": slot["effect"]} if slot["effect"] else None
        if slot["text"] == "word" and fill.get("text") and slot["effect"] in TEXT_MACROS:
            entry["params"] = {"text": fill["text"]}
        elif slot["text"] == "word":
            comp = slot["effect"] if slot["effect"] in TEXT_MACROS else "text-word"
            steps.append(ui_step(f"span {i}", "Fusion", f"comp rp-fx {comp} > Text1",
                                 "Styled Text", "the word for this beat",
                                 "the method leaves the word to the edit"))
        if gain is not None:  # the draft draws the same number (drafts.py, trap T28)
            entry.setdefault("params", {})["gain"] = gain
        if slot["effect"] == "person-matte-text":
            steps.append(ui_step(f"span {i}", "Fusion",
                                 "comp rp-fx person-matte-text > SubjectMatte_PLACEHOLDER",
                                 "replace with a Person Magic Mask (Better)",
                                 "one stroke down the subject, Track Forward and Reverse, soft "
                                 "edge 2 to 5 px, its mask to Merge2.EffectMask, delete the "
                                 "placeholder, read the graph back, then check three frames "
                                 "with get_image; recipe in production/fusion-macros.md "
                                 "(untested live: sandbox project first)",
                                 "the macro's matte is a placeholder rectangle, and the draft "
                                 "draws the title in front of the subject"))
        ui, api = secondary_steps(i, slot.get("secondaries"), slot["text"] == "word")
        steps += ui
        api_steps += api
        for j, other in enumerate(spans):
            if other["source"] == span["source"] and other["in"] < span["out"] \
                    and span["in"] < other["out"]:
                if not method["rules"]["reuse"]:
                    raise ValueError(f"{where}: its fill overlaps slot {j + 1}'s in the same "
                                     "source, and the method does not reuse footage")
                span["reuse"] = True
        spans.append(span)
        if entry:
            effects.append(entry)
        if slot.get("ramp"):  # a linear speed change: the retime comp, as apply_effect builds it
            effects.append({"span_index": i, "effect": "retime",
                            "params": {"speed": slot["ramp"][0], "speed_to": slot["ramp"][1]}})
        if slot.get("freeze"):
            fz = slot["freeze"]
            steps.append(ui_step(f"span {i}", "Edit", "right-click the clip > Retime Controls > Freeze Frame",
                                 "Freeze Frame", f"at {fz['at']:g} s into the span, held {fz['seconds']:g} s",
                                 "no macro or script holds a frame"))
        if slot["speed"] != 1:  # apply_effect builds it; FCPXML retimes import broken (21.2)
            effects.append({"span_index": i, "effect": "retime",
                            "params": {"speed": slot["speed"]}})
    return {"version": 2, "speech": False, "fps": fps, "sources": sources,
            "clips": [{"name": method["id"], "spans": spans}],
            "effects": effects,
            "method": {"id": method["id"], "aspect": method["aspect"], "look": method["look"],
                       "end": method["rules"]["end"],
                       "ui_steps": braw_steps(sources) + steps + _end_steps(method, len(spans)),
                       **({"api_steps": api_steps} if api_steps else {})}}


def _end_steps(method, n):
    black = end_black(method)
    if not black:
        return []
    return [ui_step(f"after span {n - 1}", "Edit", END_PANEL,
                    "Color and Duration", f"black, {black:g} s, after the last item",
                    "the method ends on black; FCPXML from a manifest stops at the last span")]
