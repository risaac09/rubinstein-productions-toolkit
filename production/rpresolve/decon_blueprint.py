"""
rpresolve.decon_blueprint: compile reference triage JSON into validated blueprint_v2 JSON.

A blueprint_v2 captures transferable editorial grammar from a public reference video:
pacing curve segments, opening hook window, music cueing ratios, required visual/effect
primitives with fallbacks against cmd_effect.WIRING, and shoot-level requirements. It
never carries foreign subject queries or rigid frame-locked slots.

Archetype handling:
    A  montage         Compiled to a full blueprint_v2.
    B  narrative       Compiled to a full blueprint_v2.
    C  vfx_trick       Marked primitive_only=True (shelf builder logs primitives in
                       blueprint-index.json without emitting a montage blueprint file).
    D  tutorial_grade  Refused by default (skipped by shelf builder); pass force=True to
                       override for single-file compilation.

Stdlib only (Python 3.9+ safe).
"""

from datetime import datetime, timezone
import glob
import json
import math
import os
import re

from . import paths
from .cmd_effect import WIRING as MACROS

BLUEPRINT_VERSION = 2
ARCHETYPES = ("A", "B", "C", "D")
LABELS = {
    "A": "montage",
    "B": "narrative",
    "C": "vfx_trick",
    "D": "tutorial_grade",
}
ASPECTS = ("9:16", "16:9", "1:1")
ENERGIES = ("quiet", "even", "kinetic")
PHASES = ("hold", "even", "burst")
SCALE_PREFS = ("wide", "medium", "close", "mixed")
SFX_KINDS = ("whoosh", "riser", "hit")
STORY_SHAPES = ("journey", "approach", "day-arc", "transformation", "return", "parallel")

ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# Unbuilt or external editorial primitives mapped to built cmd_effect.WIRING macros or None (hard cut).
PRIMITIVE_FALLBACKS = {
    "white-matte-flash": "exposure-flash",
    "whip-pan": "zoom-push",
    "kinetic-typography": "text-word",
    "masked-title": "person-matte-text",
    "speed-ramp": "retime",
    "rotoscope": "person-matte-text",
    "freeze-frame": None,
    "camera-shake": None,
    "glitch-cut": None,
    "match-cut": None,
    "3d-camera": None,
}

# Text cue patterns used to infer transferable primitives from VLM notes or metadata.
_PRIMITIVE_CUES = (
    ("white-matte-flash", ("white matte flash", "white-matte-flash", "white flash", "flash matte")),
    ("whip-pan", ("whip pan", "whip-pan", "swish pan")),
    ("kinetic-typography", ("kinetic typography", "kinetic text", "word pop")),
    ("masked-title", ("masked title", "text behind", "person matte", "subject matte")),
    ("rotoscope", ("rotoscope", "roto mask")),
    ("camera-shake", ("camera shake", "impact shake", "shake transition")),
    ("glitch-cut", ("glitch", "rgb split")),
    ("match-cut", ("match cut", "match-cut")),
    ("3d-camera", ("3d camera", "3d track")),
    ("speed-ramp", ("speed ramp", "speed-ramp")),
    ("freeze-frame", ("freeze frame", "freeze-frame")),
)

TOP_KEYS = {
    "blueprint_version",
    "id",
    "source_id",
    "archetype",
    "label",
    "primitive_only",
    "aspect",
    "fps",
    "duration_range_s",
    "slot_count_range",
    "energy",
    "hook",
    "pacing_segments",
    "music_cueing",
    "required_primitives",
    "fallbacks",
    "shoot_requirements",
}
TOP_OPTIONAL = {"compiled_at", "notes"}
HOOK_KEYS = {"window_s", "opening_hold_s", "has_title_hook", "hook_titles", "opening_swell"}
SEGMENT_KEYS = {"phase", "share", "target_shot_s", "scale_pref"}
MUSIC_KEYS = {"snap_to_notes", "hit_share", "swell_share", "sfx_kind"}
SHOOT_REQ_KEYS = {"min_gated_shots", "preferred_energy", "preferred_shapes", "needs_titles"}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def slugify(text, default="blueprint"):
    """Normalize an identifier into lowercase words joined by single hyphens."""
    raw = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return raw or default


def _infer_energy(pac):
    med = float(pac.get("median_shot_s") or 0.0)
    cpm = float(pac.get("cuts_per_min") or 0.0)
    bursts = int(pac.get("burst_runs") or 0)
    if bursts >= 1 or (0.0 < med <= 1.35) or cpm >= 40.0:
        return "kinetic"
    if med >= 2.6 or (0.0 < cpm <= 16.0 and med >= 2.0):
        return "quiet"
    return "even"


def _build_pacing_segments(pac, archetype, energy):
    raw_phases = [p for p in (pac.get("phases") or []) if p in PHASES]
    if not raw_phases:
        raw_phases = ["burst" if energy == "kinetic" else "hold" if energy == "quiet" else "even"]

    med = float(pac.get("median_shot_s") or 0.0)
    min_s = float(pac.get("min_shot_s") or 0.0)
    open_s = float(pac.get("opening_shot_s") or 0.0)

    def target_for(phase, idx):
        if phase == "burst":
            base = min_s * 1.15 if min_s > 0 else 0.45
            return round(max(0.2, min(0.65, base)), 3)
        if phase == "hold":
            ref = open_s if idx == 0 and open_s >= 2.2 else max(med, 2.8)
            return round(max(2.2, min(6.0, ref)), 3)
        base = med if 0.7 <= med <= 2.2 else 1.4
        return round(max(0.7, min(2.2, base)), 3)

    def scale_for(phase, idx, total):
        if archetype == "B":
            if idx == 0:
                return "medium"
            return "close" if phase == "burst" else "mixed"
        if idx == 0:
            return "wide" if phase == "hold" else "mixed"
        if idx == total - 1:
            return "wide" if phase == "hold" else "close" if phase == "burst" else "mixed"
        return "close" if phase == "burst" else "mixed"

    n = len(raw_phases)
    base_share = round(1.0 / n, 3)
    segments = []
    used = 0.0
    for idx, phase in enumerate(raw_phases):
        share = round(1.0 - used, 3) if idx == n - 1 else base_share
        used += share
        segments.append({
            "phase": phase,
            "share": share,
            "target_shot_s": target_for(phase, idx),
            "scale_pref": scale_for(phase, idx, n),
        })
    return segments


def _infer_sfx_kind(snd, energy):
    if not snd.get("read"):
        return None
    swell_hits = snd.get("swell_hits") or []
    swells = snd.get("swells") or []
    swell_share = float(snd.get("swell_share") or 0.0)
    hit_share = float(snd.get("hit_share") or 0.0)

    pool = swell_hits if swell_hits else (swells if swell_share >= 0.10 else [])
    if pool:
        counts = {"whoosh": 0, "riser": 0}
        for item in pool:
            k = item.get("kind")
            if k in counts:
                counts[k] += 1
        if counts["riser"] > counts["whoosh"]:
            return "riser"
        if counts["whoosh"] > 0 or counts["riser"] > 0:
            return "whoosh"
    if swell_share >= 0.15:
        return "whoosh"
    if hit_share >= 0.35 and energy == "kinetic":
        return "hit"
    return None


def _has_opening_swell(snd, window_s):
    if not snd.get("read"):
        return False
    for item in snd.get("swell_hits") or ():
        if item.get("cut") == 1 or (item.get("peak_s") is not None and float(item["peak_s"]) <= window_s):
            return True
    for item in snd.get("swells") or ():
        if item.get("peak_s") is not None and float(item["peak_s"]) <= window_s:
            return True
    return False


def _extract_primitives(triage_doc):
    eff = triage_doc.get("effects") or {}
    tit = triage_doc.get("titles") or {}
    meta = triage_doc.get("meta") or {}
    vlm = triage_doc.get("vlm") or {}
    vlm_res = vlm.get("result") if vlm.get("used") and isinstance(vlm.get("result"), dict) else {}

    blob_parts = [
        str(meta.get("title") or ""),
        str(meta.get("description") or ""),
        " ".join(str(t) for t in (meta.get("tags") or ())),
        " ".join(str(p) for p in (vlm_res.get("transferable_primitives") or ())),
    ]
    blob = " ".join(blob_parts).lower()

    prims = []

    def add(name):
        if name and name not in prims:
            prims.append(name)

    if int(eff.get("flashes") or 0) > 0:
        if "white matte" in blob or "white-matte-flash" in blob or "white flash" in blob:
            add("white-matte-flash")
        else:
            add("exposure-flash")
    if int(eff.get("ramps") or 0) > 0:
        add("retime")
    if int(eff.get("freezes") or 0) > 0:
        add("freeze-frame")

    if int(tit.get("kinetic_count") or 0) > 0 or int(tit.get("title_count") or 0) > 0 or (tit.get("hook_titles") or []):
        add("text-word")

    for prim_name, cues in _PRIMITIVE_CUES:
        if any(c in blob for c in cues):
            # If retime is already present from ramps, avoid duplicating speed-ramp alias.
            if prim_name == "speed-ramp" and "retime" in prims:
                continue
            add(prim_name)

    for raw_p in vlm_res.get("transferable_primitives") or ():
        s = slugify(raw_p, default="")
        if s in MACROS or s in PRIMITIVE_FALLBACKS:
            add(s)

    fallbacks = {}
    for p in prims:
        if p not in MACROS:
            fb = PRIMITIVE_FALLBACKS.get(p)
            fallbacks[p] = fb if (fb is None or fb in MACROS) else None
    return prims, fallbacks


def _preferred_shapes(archetype, energy):
    if archetype == "A":
        if energy == "kinetic":
            return ["journey", "parallel", "transformation"]
        if energy == "quiet":
            return ["day-arc", "journey", "return"]
        return ["journey", "approach", "return"]
    if archetype == "B":
        if energy == "kinetic":
            return ["parallel", "transformation", "approach"]
        return ["approach", "transformation", "return"]
    if archetype == "C":
        return ["transformation", "parallel"]
    return ["transformation", "approach"]


def from_triage(triage_doc, ident=None, force=False):
    """Compile one `decon triage` dict into a validated blueprint_v2 dict.

    Refuses Type D (tutorial_grade) unless force=True. Marks Type C (vfx_trick)
    as primitive_only=True. Raises ValueError on malformed triage input or refused archetype.
    """
    if not isinstance(triage_doc, dict):
        raise ValueError("triage_doc must be a JSON object")
    verdict = triage_doc.get("verdict")
    if not isinstance(verdict, dict) or verdict.get("archetype") not in ARCHETYPES:
        raise ValueError("triage_doc is missing a valid verdict.archetype (A, B, C, or D)")

    archetype = verdict["archetype"]
    if archetype == "D" and not force:
        raise ValueError(
            "Type D (tutorial_grade) references are skipped for blueprint compilation; "
            "pass force=True to override"
        )

    meta = triage_doc.get("meta") or {}
    pac = triage_doc.get("pacing") or {}
    tit = triage_doc.get("titles") or {}
    snd = triage_doc.get("sound") or {}
    vlm = triage_doc.get("vlm") or {}
    vlm_res = vlm.get("result") if vlm.get("used") and isinstance(vlm.get("result"), dict) else {}

    file_stem = os.path.splitext(os.path.basename(str(triage_doc.get("file") or "")))[0]
    source_id = str(meta.get("id") or file_stem or "reference").strip()
    bp_id = slugify(ident if ident is not None else source_id)

    aspect = triage_doc.get("aspect") if triage_doc.get("aspect") in ASPECTS else "9:16"
    raw_fps = pac.get("fps")
    fps = round(float(raw_fps), 3) if _num(raw_fps) and raw_fps > 0 else 24.0

    dur_s = float(pac.get("duration_s") or 0.0)
    if dur_s <= 0:
        dur_s = 12.0
    dur_lo = round(max(2.0, dur_s * 0.7), 2)
    dur_hi = round(max(dur_lo, dur_s * 1.4), 2)

    shots_n = int(pac.get("shot_count") or 0)
    if shots_n <= 0:
        shots_n = 6
    slot_lo = max(3, int(round(shots_n * 0.6))) if shots_n >= 4 else max(1, shots_n)
    slot_hi = max(slot_lo, int(round(shots_n * 1.4)))

    energy = _infer_energy(pac)
    segments = _build_pacing_segments(pac, archetype, energy)

    window_s = 2.0
    opening_hold_s = round(max(0.0, float(pac.get("opening_shot_s") or segments[0]["target_shot_s"])), 3)
    raw_hooks = [str(t).strip() for t in (tit.get("hook_titles") or ()) if str(t).strip()]
    vlm_text_hook = str(((vlm_res.get("hook_0_2s") or {}).get("text_hook") or "")).strip()
    has_title_hook = bool(raw_hooks) or (bool(vlm_text_hook) and vlm_text_hook.lower() not in ("none", "n/a", "no"))
    opening_swell = _has_opening_swell(snd, window_s)

    hit_share = round(min(1.0, max(0.0, float(snd.get("hit_share") or 0.0))), 3) if snd.get("read") else 0.0
    swell_share = round(min(1.0, max(0.0, float(snd.get("swell_share") or 0.0))), 3) if snd.get("read") else 0.0
    sfx_kind = _infer_sfx_kind(snd, energy)

    req_prims, fallbacks = _extract_primitives(triage_doc)
    needs_titles = bool(
        has_title_hook
        or int(tit.get("title_count") or 0) > 0
        or int(tit.get("caption_count") or 0) >= 3
    )

    bp = {
        "blueprint_version": BLUEPRINT_VERSION,
        "id": bp_id,
        "source_id": source_id,
        "archetype": archetype,
        "label": LABELS[archetype],
        "primitive_only": archetype == "C",
        "aspect": aspect,
        "fps": fps,
        "duration_range_s": [dur_lo, dur_hi],
        "slot_count_range": [slot_lo, slot_hi],
        "energy": energy,
        "hook": {
            "window_s": window_s,
            "opening_hold_s": opening_hold_s,
            "has_title_hook": has_title_hook,
            "hook_titles": raw_hooks[:5],
            "opening_swell": opening_swell,
        },
        "pacing_segments": segments,
        "music_cueing": {
            "snap_to_notes": True,
            "hit_share": hit_share,
            "swell_share": swell_share,
            "sfx_kind": sfx_kind,
        },
        "required_primitives": req_prims,
        "fallbacks": fallbacks,
        "shoot_requirements": {
            "min_gated_shots": max(4, slot_lo) if shots_n >= 4 else slot_lo,
            "preferred_energy": energy,
            "preferred_shapes": _preferred_shapes(archetype, energy),
            "needs_titles": needs_titles,
        },
        "compiled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    problems = validate(bp)
    if problems:
        raise ValueError("compiled blueprint failed validation: " + "; ".join(problems))
    return bp


def validate(bp):
    """Return a list of schema problems for bp ([] when sound)."""
    if not isinstance(bp, dict):
        return ["a blueprint is a JSON object"]
    p = []
    p += [f"unknown field '{k}'" for k in sorted(set(bp) - TOP_KEYS - TOP_OPTIONAL)]
    p += [f"missing field '{k}'" for k in sorted(TOP_KEYS - set(bp))]

    if bp.get("blueprint_version") != BLUEPRINT_VERSION or isinstance(bp.get("blueprint_version"), bool):
        p.append(f"blueprint_version must be {BLUEPRINT_VERSION}")
    if not isinstance(bp.get("id"), str) or not ID_RE.match(bp.get("id") or ""):
        p.append("id must be lowercase words joined by hyphens")
    if not isinstance(bp.get("source_id"), str) or not bp.get("source_id").strip():
        p.append("source_id must be a non-empty string")

    arch = bp.get("archetype")
    if arch not in ARCHETYPES:
        p.append(f"archetype must be one of {', '.join(ARCHETYPES)}")
    elif bp.get("label") != LABELS[arch]:
        p.append(f"label for archetype {arch} must be '{LABELS[arch]}'")

    if not isinstance(bp.get("primitive_only"), bool):
        p.append("primitive_only must be true or false")
    elif arch == "C" and not bp["primitive_only"]:
        p.append("archetype C blueprints must set primitive_only to true")

    if bp.get("aspect") not in ASPECTS:
        p.append(f"aspect must be one of {', '.join(ASPECTS)}")
    if not _num(bp.get("fps")) or bp.get("fps") <= 0:
        p.append("fps must be a positive number")

    dr = bp.get("duration_range_s")
    if not (isinstance(dr, list) and len(dr) == 2 and all(_num(x) for x in dr) and 0 < dr[0] <= dr[1]):
        p.append("duration_range_s must be [low, high] with 0 < low <= high")

    sr = bp.get("slot_count_range")
    if not (isinstance(sr, list) and len(sr) == 2 and all(_is_int(x) for x in sr) and 1 <= sr[0] <= sr[1]):
        p.append("slot_count_range must be [low, high] whole numbers with 1 <= low <= high")

    if bp.get("energy") not in ENERGIES:
        p.append(f"energy must be one of {', '.join(ENERGIES)}")

    # hook
    hook = bp.get("hook")
    if not isinstance(hook, dict):
        p.append("hook must be an object")
    else:
        p += [f"hook: unknown field '{k}'" for k in sorted(set(hook) - HOOK_KEYS)]
        p += [f"hook: missing field '{k}'" for k in sorted(HOOK_KEYS - set(hook))]
        if not _num(hook.get("window_s")) or hook.get("window_s") <= 0:
            p.append("hook.window_s must be a positive number")
        if not _num(hook.get("opening_hold_s")) or hook.get("opening_hold_s") < 0:
            p.append("hook.opening_hold_s must be a non-negative number")
        for bk in ("has_title_hook", "opening_swell"):
            if not isinstance(hook.get(bk), bool):
                p.append(f"hook.{bk} must be true or false")
        ht = hook.get("hook_titles")
        if not isinstance(ht, list) or not all(isinstance(x, str) and x.strip() for x in ht):
            p.append("hook.hook_titles must be a list of non-empty strings")

    # pacing_segments
    segs = bp.get("pacing_segments")
    if not isinstance(segs, list) or not segs:
        p.append("pacing_segments must be a non-empty list")
    else:
        total_share = 0.0
        for idx, seg in enumerate(segs, 1):
            if not isinstance(seg, dict):
                p.append(f"pacing_segments[{idx}] must be an object")
                continue
            p += [f"pacing_segments[{idx}]: unknown field '{k}'" for k in sorted(set(seg) - SEGMENT_KEYS)]
            p += [f"pacing_segments[{idx}]: missing field '{k}'" for k in sorted(SEGMENT_KEYS - set(seg))]
            if seg.get("phase") not in PHASES:
                p.append(f"pacing_segments[{idx}].phase must be one of {', '.join(PHASES)}")
            sh = seg.get("share")
            if not _num(sh) or not (0 < sh <= 1.0):
                p.append(f"pacing_segments[{idx}].share must be in (0, 1]")
            else:
                total_share += sh
            if not _num(seg.get("target_shot_s")) or seg.get("target_shot_s") <= 0:
                p.append(f"pacing_segments[{idx}].target_shot_s must be a positive number")
            if seg.get("scale_pref") not in SCALE_PREFS:
                p.append(f"pacing_segments[{idx}].scale_pref must be one of {', '.join(SCALE_PREFS)}")
        if total_share > 0 and abs(total_share - 1.0) > 0.02:
            p.append(f"pacing_segments shares must sum to 1.0 (got {total_share:.3f})")

    # music_cueing
    mc = bp.get("music_cueing")
    if not isinstance(mc, dict):
        p.append("music_cueing must be an object")
    else:
        p += [f"music_cueing: unknown field '{k}'" for k in sorted(set(mc) - MUSIC_KEYS)]
        p += [f"music_cueing: missing field '{k}'" for k in sorted(MUSIC_KEYS - set(mc))]
        if not isinstance(mc.get("snap_to_notes"), bool):
            p.append("music_cueing.snap_to_notes must be true or false")
        for sk in ("hit_share", "swell_share"):
            v = mc.get(sk)
            if not _num(v) or not (0.0 <= v <= 1.0):
                p.append(f"music_cueing.{sk} must be a number in [0, 1]")
        if mc.get("sfx_kind") is not None and mc.get("sfx_kind") not in SFX_KINDS:
            p.append(f"music_cueing.sfx_kind must be null or one of {', '.join(SFX_KINDS)}")

    # required_primitives & fallbacks
    rp = bp.get("required_primitives")
    fb = bp.get("fallbacks")
    if not isinstance(rp, list) or not all(isinstance(x, str) and x.strip() for x in rp) or len(set(rp)) != len(rp):
        p.append("required_primitives must be a list of unique non-empty strings")
        rp = []
    if not isinstance(fb, dict):
        p.append("fallbacks must be an object mapping primitive -> built macro id or null")
        fb = {}
    else:
        for k, v in fb.items():
            if not isinstance(k, str) or not k.strip():
                p.append("fallbacks keys must be non-empty strings")
            if v is not None and v not in MACROS:
                p.append(f"fallbacks['{k}'] must be null or a built macro id ({', '.join(sorted(MACROS))})")
        for prim in rp:
            if prim not in MACROS and prim not in fb:
                p.append(f"unbuilt primitive '{prim}' must declare a fallback in fallbacks")

    # shoot_requirements
    req = bp.get("shoot_requirements")
    if not isinstance(req, dict):
        p.append("shoot_requirements must be an object")
    else:
        p += [f"shoot_requirements: unknown field '{k}'" for k in sorted(set(req) - SHOOT_REQ_KEYS)]
        p += [f"shoot_requirements: missing field '{k}'" for k in sorted(SHOOT_REQ_KEYS - set(req))]
        if not _is_int(req.get("min_gated_shots")) or req.get("min_gated_shots") < 1:
            p.append("shoot_requirements.min_gated_shots must be a whole number >= 1")
        if req.get("preferred_energy") not in ENERGIES:
            p.append(f"shoot_requirements.preferred_energy must be one of {', '.join(ENERGIES)}")
        shapes = req.get("preferred_shapes")
        if (not isinstance(shapes, list) or not shapes
                or len(set(map(str, shapes))) != len(shapes)
                or any(s not in STORY_SHAPES for s in shapes)):
            p.append(f"shoot_requirements.preferred_shapes must be a non-empty list of {', '.join(STORY_SHAPES)}")
        if not isinstance(req.get("needs_titles"), bool):
            p.append("shoot_requirements.needs_titles must be true or false")

    return p


def load(path):
    """Load and validate one blueprint_v2 JSON file."""
    if not os.path.isfile(path):
        raise ValueError(f"blueprint not found: {path}")
    with open(path, encoding="utf-8") as f:
        try:
            bp = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: not JSON ({e})")
    problems = validate(bp)
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    return bp


def build_shelf_blueprints(triage_dir, out_dir):
    """Compile all *.triage.json files in triage_dir into out_dir.

    Skips Type D items, logs Type C primitives separately in blueprint-index.json,
    and writes validated <id>.blueprint.json for every Type A and Type B item.
    Refuses out_dir inside any git tree.
    """
    problem = paths.out_problem(os.path.join(out_dir, "blueprint-index.json"), any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    if not os.path.isdir(triage_dir):
        raise ValueError(f"triage directory not found: {triage_dir}")

    os.makedirs(out_dir, exist_ok=True)
    triage_files = sorted(glob.glob(os.path.join(triage_dir, "*.triage.json")))

    blueprints, primitives, skipped, errors = [], [], [], []
    seen_ids = set()

    for path in triage_files:
        base = os.path.basename(path)
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            verdict = doc.get("verdict") if isinstance(doc, dict) else None
            arch = verdict.get("archetype") if isinstance(verdict, dict) else None
            if arch not in ARCHETYPES:
                raise ValueError("missing or invalid verdict.archetype")

            if arch == "D":
                sid = str((doc.get("meta") or {}).get("id") or os.path.splitext(base)[0])
                skipped.append({
                    "id": slugify(sid),
                    "source_id": sid,
                    "archetype": "D",
                    "label": LABELS["D"],
                    "triage_file": base,
                    "reason": "Type D tutorial/grade skipped",
                })
                continue

            bp = from_triage(doc)
            if bp["id"] in seen_ids:
                suffix = 2
                while f"{bp['id']}-{suffix}" in seen_ids:
                    suffix += 1
                bp["id"] = f"{bp['id']}-{suffix}"
            seen_ids.add(bp["id"])

            if arch == "C":
                primitives.append({
                    "id": bp["id"],
                    "source_id": bp["source_id"],
                    "archetype": "C",
                    "label": LABELS["C"],
                    "primitive_only": True,
                    "required_primitives": bp["required_primitives"],
                    "fallbacks": bp["fallbacks"],
                    "sfx_kind": bp["music_cueing"]["sfx_kind"],
                    "triage_file": base,
                })
                continue

            out_path = os.path.join(out_dir, f"{bp['id']}.blueprint.json")
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(bp, f, indent=1)
            blueprints.append({
                "id": bp["id"],
                "source_id": bp["source_id"],
                "archetype": bp["archetype"],
                "label": bp["label"],
                "energy": bp["energy"],
                "aspect": bp["aspect"],
                "slot_count_range": bp["slot_count_range"],
                "duration_range_s": bp["duration_range_s"],
                "blueprint_file": os.path.basename(out_path),
                "triage_file": base,
            })
        except Exception as e:
            errors.append({"triage_file": base, "error": str(e)})

    index = {
        "index_version": BLUEPRINT_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {
            "blueprints": len(blueprints),
            "A": sum(1 for b in blueprints if b["archetype"] == "A"),
            "B": sum(1 for b in blueprints if b["archetype"] == "B"),
            "primitives_C": len(primitives),
            "skipped_D": len(skipped),
            "errors": len(errors),
        },
        "blueprints": blueprints,
        "primitives": primitives,
        "skipped": skipped,
        "errors": errors,
    }
    index_path = os.path.join(out_dir, "blueprint-index.json")
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return index


def summary(bp):
    """One-block human summary of a blueprint_v2."""
    segs = " -> ".join(f"{s['phase']}({s['target_shot_s']:g}s)" for s in bp["pacing_segments"])
    prims = ", ".join(bp["required_primitives"]) or "none"
    fbs = ", ".join(f"{k}->{v or 'cut'}" for k, v in bp["fallbacks"].items())
    fb_str = f" [fallbacks: {fbs}]" if fbs else ""
    mode = " [primitive-only]" if bp.get("primitive_only") else ""
    return (
        f"blueprint {bp['id']} (Type {bp['archetype']} {bp['label']}{mode}): "
        f"{bp['aspect']} @ {bp['fps']:g}fps, {bp['energy']} energy, "
        f"{bp['slot_count_range'][0]}-{bp['slot_count_range'][1]} slots "
        f"({bp['duration_range_s'][0]}-{bp['duration_range_s'][1]}s)\n"
        f"  pacing:     {segs}\n"
        f"  music/sfx:  snap={bp['music_cueing']['snap_to_notes']} "
        f"hits={bp['music_cueing']['hit_share']:.0%} swells={bp['music_cueing']['swell_share']:.0%} "
        f"sfx={bp['music_cueing']['sfx_kind'] or 'none'}\n"
        f"  primitives: {prims}{fb_str}\n"
        f"  shoot req:  >={bp['shoot_requirements']['min_gated_shots']} gated shots, "
        f"shapes={', '.join(bp['shoot_requirements']['preferred_shapes'])}"
    )
