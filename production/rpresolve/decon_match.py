"""
rpresolve.decon_match: Shoot-to-Reference Compatibility Gate and Footage-First Loose
Blueprint Compiler.

Scores how well an indexed shoot (from footage_index/shoot.py profile_shoot JSON or
footage_index/story.py find JSON) fits one or more blueprint_v2 specs, flags gaps and
macro fallbacks explicitly, and compiles a shoot's own ordered shot picks into a valid
version 2 cut manifest whose cut boundaries warp onto a new song's played notes and
carry cut-aligned transition SFX.

Stdlib only (Python 3.9+ safe).
"""

import glob
import json
import math
import os

from . import cutlist, decon_blueprint, sfx
from .cmd_effect import WIRING as MACROS

ENERGY_ORDER = {"quiet": 0, "even": 1, "kinetic": 2}
ENERGY_BPM = {
    "quiet": (55.0, 105.0),
    "even": (85.0, 130.0),
    "kinetic": (110.0, 180.0),
}

WEIGHT_SUPPLY = 30.0
WEIGHT_ENERGY = 25.0
WEIGHT_SHAPE = 20.0
WEIGHT_PRIMITIVES = 15.0
WEIGHT_MUSIC = 10.0

READY_SCORE_FLOOR = 65.0
MIN_SNAP_SHOT_S = 0.20


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _ramp(x, lo, hi):
    return float(min(1.0, max(0.0, (x - lo) / (hi - lo))))


def _tempo_gap(bpm, rng):
    """BPM distance to [lo, hi]. Direct 1x matches have 0 penalty; half/double-time
    octave matches carry a +12 BPM penalty so they do not swamp exact tempo fits."""
    lo, hi = rng
    def _dist(val):
        return 0.0 if lo <= val <= hi else min(abs(val - lo), abs(val - hi))
    return min(
        _dist(bpm),
        _dist(bpm * 2.0) + 12.0,
        _dist(bpm * 0.5) + 12.0,
    )


def _extract_shoot_info(shoot_profile):
    """Normalize either a footage_index/shoot.py profile dict or a footage_index/story.py
    find-report dict (or a combined wrapper dict) into one comparable record."""
    if not isinstance(shoot_profile, dict):
        raise ValueError("shoot_profile must be a JSON object")

    prof = shoot_profile.get("profile") if isinstance(shoot_profile.get("profile"), dict) else {}
    st = shoot_profile.get("story") if isinstance(shoot_profile.get("story"), dict) else {}
    merged = {}
    merged.update(prof)
    merged.update(st)
    merged.update(shoot_profile)

    # Shot supply: prefer explicit gated count (story.find), else gate.pass, else shots/clips (shoot.profile).
    gated = None
    if _num(merged.get("gated")):
        gated = int(merged["gated"])
    elif isinstance(merged.get("gate"), dict) and _num(merged["gate"].get("pass")):
        gated = int(merged["gate"]["pass"])
    elif _num(merged.get("shots")):
        gated = int(merged["shots"])
    elif _num(merged.get("clips")):
        gated = int(merged["clips"])
    else:
        gated = 0

    # Energy: story.find mode.energy first, then explicit energy, else inferred from shoot.profile signals.
    energy = None
    energy_source = "unknown"
    mode = merged.get("mode")
    if isinstance(mode, dict) and mode.get("energy") in ENERGY_ORDER:
        energy = mode["energy"]
        energy_source = "story.mode"
    elif merged.get("energy") in ENERGY_ORDER:
        energy = merged["energy"]
        energy_source = "explicit"
    else:
        moving = merged.get("moving_share")
        tags = merged.get("tags") if isinstance(merged.get("tags"), dict) else {}
        motion_tag = tags.get("motion")
        motion_strength = (
            float(motion_tag["strength"])
            if isinstance(motion_tag, dict) and _num(motion_tag.get("strength"))
            else (float(motion_tag) if _num(motion_tag) else None)
        )
        fps_mix = merged.get("fps_mix") if isinstance(merged.get("fps_mix"), dict) else {}
        total_clips = sum(int(v) for v in fps_mix.values() if _num(v)) if fps_mix else 0
        fast_share = (
            sum(int(v) for k, v in fps_mix.items() if str(k).isdigit() and int(k) >= 50 and _num(v)) / total_clips
            if total_clips > 0 else None
        )
        parts = []
        if _num(moving):
            parts.append(_ramp(float(moving), 0.2, 0.8))
        if motion_strength is not None:
            parts.append(motion_strength)
        if fast_share is not None and fast_share > 0:
            parts.append(_ramp(fast_share, 0.1, 0.6))
        if parts:
            e_val = sum(parts) / len(parts)
            energy = "kinetic" if e_val >= 0.60 else "quiet" if e_val <= 0.35 else "even"
            energy_source = "shoot.profile"

    # Story shapes: from story.find shapes dict and/or options list.
    shapes = {}
    raw_shapes = merged.get("shapes")
    if isinstance(raw_shapes, dict) and raw_shapes:
        for name, val in raw_shapes.items():
            if isinstance(val, dict) and _num(val.get("strength")):
                shapes[name] = float(val["strength"])
            elif _num(val):
                shapes[name] = float(val)
    if not shapes and isinstance(merged.get("options"), list):
        for opt in merged["options"]:
            if isinstance(opt, dict) and opt.get("shape") in decon_blueprint.STORY_SHAPES:
                shapes[opt["shape"]] = max(shapes.get(opt["shape"], 0.0), float(opt.get("strength") or 0.0))

    return {
        "gated_shots": max(0, gated),
        "energy": energy,
        "energy_source": energy_source,
        "shapes": shapes,
        "has_shapes": bool(shapes),
    }


def _normalize_music_candidates(music_candidates):
    if music_candidates is None:
        return None
    if isinstance(music_candidates, dict):
        if isinstance(music_candidates.get("tracks"), dict):
            return list(music_candidates["tracks"].values())
        if isinstance(music_candidates.get("tracks"), list):
            return list(music_candidates["tracks"])
        return [music_candidates]
    if isinstance(music_candidates, (list, tuple)):
        return list(music_candidates)
    raise ValueError("music_candidates must be None, a list of track dicts/paths, or a music library dict")


def score_fit(shoot_profile, blueprint, available_macros=None, music_candidates=None, taste=None):
    """Score shoot compatibility against one blueprint_v2 (0 to 100).

    Optional `taste` (decon_taste calibration dict or hand.py cut profile) applies a bounded
    taste adjustment without overriding structural shoot readiness.
    Returns {blueprint_id, archetype, label, score, ready, components, gaps, fallbacks_applied}.
    """
    problems = decon_blueprint.validate(blueprint)
    if problems:
        raise ValueError("invalid blueprint: " + "; ".join(problems))

    shoot_info = _extract_shoot_info(shoot_profile)
    req = blueprint["shoot_requirements"]
    gaps = []
    fallbacks_applied = []

    if blueprint.get("primitive_only"):
        gaps.append("blueprint is primitive_only (Type C): extract individual primitives rather than full-timeline compilation")

    # 1. Supply (30 pts)
    gated = shoot_info["gated_shots"]
    min_need = int(req["min_gated_shots"])
    if gated >= min_need:
        supply_score = WEIGHT_SUPPLY
        supply_detail = f"{gated} gated shot(s) meet minimum {min_need}"
    else:
        supply_score = round(WEIGHT_SUPPLY * (gated / float(min_need)), 1) if min_need > 0 else 0.0
        supply_detail = f"{gated} gated shot(s), needs at least {min_need}"
        gaps.append(f"insufficient shot supply: shoot has {gated} gated shot(s), blueprint needs >= {min_need}")

    # 2. Energy (25 pts)
    bp_energy = req["preferred_energy"]
    sh_energy = shoot_info["energy"]
    energy_dist = None
    if sh_energy is None:
        energy_score = round(WEIGHT_ENERGY * 0.5, 1)
        energy_detail = f"shoot energy unmeasured (blueprint prefers {bp_energy})"
    else:
        energy_dist = abs(ENERGY_ORDER[sh_energy] - ENERGY_ORDER[bp_energy])
        if energy_dist == 0:
            energy_score = WEIGHT_ENERGY
            energy_detail = f"exact energy match ({sh_energy})"
        elif energy_dist == 1:
            energy_score = 15.0
            energy_detail = f"adjacent energy: shoot is {sh_energy}, blueprint prefers {bp_energy}"
            gaps.append(energy_detail)
        else:
            energy_score = 0.0
            energy_detail = f"energy mismatch: shoot is {sh_energy}, blueprint prefers {bp_energy}"
            gaps.append(energy_detail)

    # 3. Story shape (20 pts)
    pref_shapes = list(req["preferred_shapes"])
    if shoot_info["has_shapes"]:
        best_pref = max(((s, shoot_info["shapes"].get(s, 0.0)) for s in pref_shapes), key=lambda kv: kv[1])
        best_any = max(shoot_info["shapes"].items(), key=lambda kv: kv[1])
        if best_pref[1] >= 0.5:
            shape_score = round(14.0 + 6.0 * min(1.0, best_pref[1]), 1)
            shape_detail = f"preferred shape '{best_pref[0]}' strength {best_pref[1]:.2f}"
        elif best_pref[1] > 0.0:
            shape_score = round(6.0 + 16.0 * best_pref[1], 1)
            shape_detail = f"weak preferred shape '{best_pref[0]}' strength {best_pref[1]:.2f}"
            gaps.append(f"weak preferred story shape ({best_pref[0]}={best_pref[1]:.2f})")
        elif best_any[1] >= 0.5:
            shape_score = 8.0
            shape_detail = f"no preferred shape ({', '.join(pref_shapes)}); shoot has {best_any[0]} ({best_any[1]:.2f})"
            gaps.append(shape_detail)
        else:
            shape_score = 4.0
            shape_detail = f"no strong story shape found (wanted {', '.join(pref_shapes)})"
            gaps.append(shape_detail)
    else:
        shape_score = 10.0
        shape_detail = "story shapes not measured in shoot profile (neutral)"

    # 4. Primitives & macro fallbacks (15 pts)
    avail = set(MACROS) if available_macros is None else set(available_macros)
    req_prims = list(blueprint.get("required_primitives") or [])
    fb_map = blueprint.get("fallbacks") or {}
    prim_score = WEIGHT_PRIMITIVES
    unmapped_missing = []
    for prim in req_prims:
        if prim in avail:
            continue
        if prim in fb_map:
            target = fb_map[prim]
            if target is not None and target in avail:
                fallbacks_applied.append({"primitive": prim, "fallback": target, "kind": "macro"})
                prim_score -= 2.5
            elif target is None:
                fallbacks_applied.append({"primitive": prim, "fallback": None, "kind": "hard_cut"})
                prim_score -= 4.0
                gaps.append(f"primitive '{prim}' unavailable; falls back to hard cut")
            else:
                unmapped_missing.append(prim)
                prim_score -= 6.0
                gaps.append(f"primitive '{prim}' fallback '{target}' is not in available_macros")
        else:
            unmapped_missing.append(prim)
            prim_score -= 6.0
            gaps.append(f"missing primitive '{prim}' with no available fallback")
    prim_score = round(max(0.0, prim_score), 1)
    if not req_prims:
        prim_detail = "no special macros required"
    elif not fallbacks_applied and not unmapped_missing:
        prim_detail = f"all {len(req_prims)} required primitive(s) available directly"
    else:
        prim_detail = (
            f"{len(req_prims) - len(fallbacks_applied) - len(unmapped_missing)} direct, "
            f"{len(fallbacks_applied)} fallback(s), {len(unmapped_missing)} unmapped missing"
        )

    # 5. Music (10 pts)
    tracks = _normalize_music_candidates(music_candidates)
    mc = blueprint["music_cueing"]
    min_dur = float(blueprint["duration_range_s"][0])
    bpm_rng = ENERGY_BPM[bp_energy]
    if tracks is None:
        music_score = 7.0
        music_detail = "no music candidates provided (neutral)"
    elif not tracks:
        if not mc.get("snap_to_notes") and mc.get("hit_share", 0.0) < 0.1:
            music_score = WEIGHT_MUSIC
            music_detail = "no music required"
        else:
            music_score = 2.0
            music_detail = "no music candidates supplied for music-cued blueprint"
            gaps.append(music_detail)
    else:
        good, any_valid, cleared = 0, 0, 0
        has_clearance_meta = False
        for tr in tracks:
            if isinstance(tr, str):
                any_valid += 1
                good += 1
                continue
            if not isinstance(tr, dict) or tr.get("error"):
                continue
            any_valid += 1
            dur_ok = (not _num(tr.get("duration_s"))) or float(tr["duration_s"]) >= min_dur
            bpm_val = tr.get("bpm")
            bpm_ok = (not _num(bpm_val)) or _tempo_gap(float(bpm_val), bpm_rng) <= 10.0
            cval = tr.get("clearance") or tr.get("license") or tr.get("licence")
            if cval is not None:
                has_clearance_meta = True
            is_cleared = str(cval or "").lower() in ("licensed", "cleared", "royalty_free", "platform-native", "original")
            if dur_ok and bpm_ok:
                good += 1
                if is_cleared:
                    cleared += 1
        if good > 0:
            music_score = WEIGHT_MUSIC
            music_detail = f"{good} of {any_valid} candidate track(s) fit {bp_energy} tempo/duration"
            if has_clearance_meta and cleared == 0:
                music_score = 6.0
                gaps.append("matching music tracks lack public clearance metadata")
        elif any_valid > 0:
            music_score = 5.0
            music_detail = f"none of {any_valid} music track(s) closely match {bp_energy} BPM {bpm_rng[0]:g}-{bpm_rng[1]:g} or >={min_dur:g}s"
            gaps.append(music_detail)
        else:
            music_score = 2.0
            music_detail = "no usable music tracks in candidates"
            gaps.append(music_detail)

    base_total = round(min(100.0, max(0.0, supply_score + energy_score + shape_score + prim_score + music_score)), 1)
    taste_adj, taste_reason = 0.0, None
    if taste is not None:
        from . import decon_taste
        taste_adj, taste_reason = decon_taste.adjustment_for(blueprint, taste)
    total = round(min(100.0, max(0.0, base_total + taste_adj)), 1)
    ready = bool(
        not blueprint.get("primitive_only")
        and gated >= min_need
        and not unmapped_missing
        and (energy_dist is None or energy_dist < 2)
        and base_total >= READY_SCORE_FLOOR
    )

    out = {
        "blueprint_id": blueprint["id"],
        "archetype": blueprint["archetype"],
        "label": blueprint["label"],
        "score": total,
        "ready": ready,
        "components": {
            "supply": {"score": supply_score, "max": WEIGHT_SUPPLY, "detail": supply_detail},
            "energy": {"score": energy_score, "max": WEIGHT_ENERGY, "detail": energy_detail},
            "story_shape": {"score": shape_score, "max": WEIGHT_SHAPE, "detail": shape_detail},
            "primitives": {"score": prim_score, "max": WEIGHT_PRIMITIVES, "detail": prim_detail},
            "music": {"score": music_score, "max": WEIGHT_MUSIC, "detail": music_detail},
        },
        "gaps": gaps,
        "fallbacks_applied": fallbacks_applied,
    }
    if taste is not None:
        out["taste_adjustment"] = {"delta": taste_adj, "reason": taste_reason}
    return out


def load_blueprints(path_or_dir):
    """Load one blueprint_v2 JSON file or all *.blueprint.json files from a folder."""
    if os.path.isfile(path_or_dir):
        return [decon_blueprint.load(path_or_dir)]
    if os.path.isdir(path_or_dir):
        files = sorted(glob.glob(os.path.join(path_or_dir, "*.blueprint.json")))
        if not files:
            raise ValueError(f"no *.blueprint.json files found in {path_or_dir}")
        return [decon_blueprint.load(p) for p in files]
    raise ValueError(f"blueprint path not found: {path_or_dir}")


def rank_blueprints(shoot_profile, blueprints, top_k=3, available_macros=None, music_candidates=None,
                    archetypes=None, taste=None):
    """Rank blueprints against shoot_profile and return the top_k shortlist.
    archetypes, when set (e.g. 'A' or ('A', 'B')), filters blueprints before scoring.
    taste, when set, applies bounded taste calibration from decon_taste."""
    if isinstance(blueprints, str):
        blueprints = load_blueprints(blueprints)
    if archetypes:
        want = {a.strip().upper() for a in ([archetypes] if isinstance(archetypes, str) else archetypes) if a and a.strip()}
        blueprints = [bp for bp in blueprints if str(bp.get("archetype", "")).upper() in want]
    results = [
        score_fit(shoot_profile, bp, available_macros=available_macros,
                  music_candidates=music_candidates, taste=taste)
        for bp in blueprints
    ]
    results.sort(key=lambda r: (not r["ready"], -r["score"], r["blueprint_id"]))
    return results if top_k is None else results[:max(0, int(top_k))]


def _normalize_note_times(note_times, music_in=0.0):
    """Extract sorted timeline-relative note times (seconds >= 0) from a list of floats,
    a notes.json dict ({onsets, strength}), or a beats.json dict ({beats_s})."""
    if note_times is None:
        return []
    if isinstance(note_times, dict):
        if "onsets" in note_times:
            onsets = note_times.get("onsets") or []
            strengths = note_times.get("strength") or []
            if len(strengths) == len(onsets) and strengths:
                strong = [float(t) - music_in for t, z in zip(onsets, strengths) if _num(t) and _num(z) and z >= 1.5]
                raw = strong if strong else [float(t) - music_in for t in onsets if _num(t)]
            else:
                raw = [float(t) - music_in for t in onsets if _num(t)]
            return sorted(t for t in raw if t > 0.0)
        if "beats_s" in note_times:
            return sorted(float(t) - music_in for t in (note_times.get("beats_s") or []) if _num(t) and float(t) - music_in > 0.0)
        raise ValueError("note_times dict must hold 'onsets' (notes.json) or 'beats_s' (beats.json)")
    if isinstance(note_times, (list, tuple)):
        return sorted(float(t) for t in note_times if _num(t) and float(t) > 0.0)
    raise ValueError("note_times must be None, a list of seconds, or a notes/beats dict")


def _segment_for_index(segments, idx, total):
    pos = (idx + 0.5) / float(total)
    acc = 0.0
    for seg_i, seg in enumerate(segments):
        acc += float(seg["share"])
        if pos <= acc or seg_i == len(segments) - 1:
            return seg_i, seg
    return len(segments) - 1, segments[-1]


def _resolve_sfx_spec(sfx_files, kind):
    """Return (abs_path, peak_s) for kind in sfx_files, or None if unavailable."""
    if not sfx_files or not isinstance(sfx_files, dict) or not kind:
        return None
    entry = sfx_files.get(kind)
    if entry is None:
        return None
    default_peak = sfx.KINDS[kind][2] if kind in sfx.KINDS else 0.0
    if isinstance(entry, str):
        path, peak_s = entry, default_peak
    elif isinstance(entry, dict) and isinstance(entry.get("path"), str):
        path = entry["path"]
        peak_s = float(entry["peak_s"]) if _num(entry.get("peak_s")) else default_peak
    else:
        raise ValueError(f"sfx_files['{kind}'] must be an absolute path or {{path, peak_s}}")
    if not os.path.isabs(path):
        raise ValueError(f"sfx_files['{kind}'] path must be absolute: {path!r}")
    return path, peak_s


def _select_sfx_cuts(internal_cut_frames, seg_indices, want_count, opening_swell):
    """Pick up to want_count distinct cut indices (0-based into internal_cut_frames),
    prioritizing opening cut when opening_swell is set and pacing-segment transitions."""
    n = len(internal_cut_frames)
    if n == 0 or want_count <= 0:
        return []
    want_count = min(n, want_count)
    chosen = []
    if opening_swell:
        chosen.append(0)
    # Segment transition cuts (where pacing phase changes between span i and span i + 1)
    for i in range(n):
        if i not in chosen and seg_indices[i] != seg_indices[i + 1]:
            chosen.append(i)
            if len(chosen) >= want_count:
                break
    # Fill remaining evenly across internal cuts
    if len(chosen) < want_count:
        step = n / float(want_count)
        for k in range(want_count):
            cand = min(n - 1, int(round((k + 0.5) * step - 0.5)))
            if cand not in chosen:
                chosen.append(cand)
            if len(chosen) >= want_count:
                break
        for i in range(n):
            if len(chosen) >= want_count:
                break
            if i not in chosen:
                chosen.append(i)
    return sorted(chosen[:want_count])


PORTRAIT_HOOK_MAX_S = 2.0
PORTRAIT_QUIET_HOOK_MAX_S = 2.5
PORTRAIT_TEXT_CAP = 0.09
PORTRAIT_TEXT_K = 0.336
_INDOOR_WORDS = ("indoor", "indoors", "interior", "kitchen", "bedroom", "bathroom", "office", "studio", "living room", "room", "cafe", "restaurant")
_OUTDOOR_WORDS = ("outdoor", "outdoors", "park", "street", "forest", "trail", "mountain", "river", "stream", "lake", "beach", "road", "roadside", "campus", "rural", "urban", "city", "garden", "hill", "snow")
_FOCUS_DEFECT_WORDS = ("out of focus", "out-of-focus", "defocused", "unfocused", "blurry", "bokeh")


def _has_focus_defect(shot):
    """True when caption/tags signal an out-of-focus or pure bokeh frame."""
    parts = [str(shot.get("subject") or ""), str(shot.get("action") or ""),
             str(shot.get("setting") or ""), str(shot.get("shot_size") or ""),
             " ".join(str(t) for t in (shot.get("tags") or ()))]
    blob = " ".join(parts).lower()
    return any(w in blob for w in _FOCUS_DEFECT_WORDS)


def _portrait_title_size(title):
    """Fit Text1.Size for a 9:16 frame (~80% width for longest line, capped at 0.09)."""
    lines = [line.strip() for line in str(title or "").splitlines() if line.strip()]
    max_line = max((len(line) for line in lines), default=1) or 1
    return round(min(PORTRAIT_TEXT_CAP, PORTRAIT_TEXT_K / max_line), 4)


def _setting_family(shot):
    """Classify a shot's caption/metadata setting into 'outdoor', 'indoor', or 'unknown'."""
    parts = [str(shot.get("setting") or ""), str(shot.get("subject") or ""),
             " ".join(str(t) for t in (shot.get("tags") or ()))]
    blob = " ".join(parts).lower()
    if not blob.strip():
        return "unknown"
    in_hits = sum(1 for w in _INDOOR_WORDS if w in blob)
    out_hits = sum(1 for w in _OUTDOOR_WORDS if w in blob)
    if out_hits > in_hits:
        return "outdoor"
    if in_hits > out_hits:
        return "indoor"
    return "unknown"


def _scale_family(shot):
    sz = str(shot.get("shot_size") or "").lower()
    if any(w in sz for w in ("close", "detail", "macro", "tight")):
        return "close"
    if "medium" in sz or "mid" in sz:
        return "medium"
    if any(w in sz for w in ("wide", "long", "establish")):
        return "wide"
    if (shot.get("faces") or 0) > 0 and float(shot.get("face_max") or 0.0) >= 0.06:
        return "close"
    return "unknown"


def select_picks(candidates, blueprint, count=None, aspect=None, min_hook_motion=0.03,
                 max_tilt_deg=4.0, setting_filter=None, min_sharpness=None,
                 max_consecutive_faces=2):
    """Select and order footage-aware shot picks for a blueprint_v2.

    Filters out derived renders, short handles (<0.5s), out-of-focus shots, and
    excessive horizon tilt; enforces dominant-setting coherence (unless
    setting_filter='any'); ranks slot 0 for scroll-stop hook quality (motion,
    faces, readable exposure, active subject); matches each blueprint pacing
    segment's scale preference; and alternates human close-ups with environment
    shots so portrait cuts do not stack consecutive faces.
    """
    problems = decon_blueprint.validate(blueprint)
    if problems:
        raise ValueError("invalid blueprint: " + "; ".join(problems))
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("candidates must be a non-empty list of shot dicts")

    s_lo, s_hi = blueprint["slot_count_range"]
    target_n = int(count) if count is not None else int(round((s_lo + s_hi) / 2.0))
    target_n = max(1, target_n)
    aspect_val = aspect if aspect is not None else blueprint["aspect"]

    # 1. Defect & hygiene filter
    clean = []
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        src = raw.get("source_path") or raw.get("path")
        if not isinstance(src, str) or not os.path.isabs(src):
            continue
        if str(raw.get("profile") or "").lower() == "derived":
            continue
        if raw.get("blur") is True or raw.get("out_of_focus") is True:
            continue
        sharp = raw.get("sharpness")
        if min_sharpness is not None and _num(sharp) and float(sharp) < float(min_sharpness):
            continue
        tilt = raw.get("tilt_deg")
        if _num(tilt) and abs(float(tilt)) > float(max_tilt_deg):
            continue
        p_in = raw.get("in") if "in" in raw else raw.get("in_s", 0.0)
        p_out = raw.get("out") if "out" in raw else raw.get("out_s")
        if not (_num(p_in) and _num(p_out)):
            continue
        p_in, p_out = float(p_in), float(p_out)
        if p_in < 0 or (p_out - p_in) < 0.5:
            continue
        item = dict(raw)
        item["source_path"] = src
        item["in"] = p_in
        item["out"] = p_out
        item["_dur"] = p_out - p_in
        item["_setting"] = _setting_family(raw)
        item["_scale"] = _scale_family(raw)
        item["_focus_defect"] = _has_focus_defect(raw)
        clean.append(item)
    if not clean:
        raise ValueError("no usable candidates survived defect/handle filtering")

    # 2. Dominant-setting coherence (avoids indoor non-sequiturs opening an outdoor shoot)
    fam_counts = {"outdoor": 0, "indoor": 0}
    for c in clean:
        if c["_setting"] in fam_counts:
            fam_counts[c["_setting"]] += 1
    dom_setting = None
    if setting_filter and setting_filter != "any":
        dom_setting = str(setting_filter).lower()
    elif setting_filter != "any":
        total_known = fam_counts["outdoor"] + fam_counts["indoor"]
        if total_known >= 3:
            if fam_counts["outdoor"] / total_known >= 0.70:
                dom_setting = "outdoor"
            elif fam_counts["indoor"] / total_known >= 0.70:
                dom_setting = "indoor"
    if dom_setting:
        coherent = [c for c in clean if c["_setting"] in (dom_setting, "unknown")]
        if len(coherent) >= min(target_n, s_lo):
            clean = coherent

    segments = blueprint["pacing_segments"]

    def _slot_score(c, slot_idx, seg, used_sources, last_subject, consecutive_faces):
        score = 0.0
        mot = float(c.get("motion") or 0.0)
        faces = int(c.get("faces") or 0)
        luma = float(c.get("luma") if _num(c.get("luma")) else 0.45)
        action = str(c.get("action") or "").lower()
        subj = str(c.get("subject") or "").lower()
        scale_pref = str(seg.get("scale_pref") or "mixed").lower()
        need_dur = float(seg.get("target_shot_s") or 1.5)
        if slot_idx == 0 and aspect_val == "9:16":
            need_dur = min(need_dur, PORTRAIT_HOOK_MAX_S)

        # Handle sufficiency
        if c["_dur"] >= need_dur:
            score += 2.5
        elif c["_dur"] >= need_dur * 0.65:
            score += 1.0
        else:
            score -= 2.0

        # Readable exposure (avoid crushed dark or blown frames)
        if 0.25 <= luma <= 0.75:
            score += 1.5
        elif luma < 0.18 or luma > 0.85:
            score -= 1.5

        # Focus & sharpness preference (push out-of-focus bokeh behind sharp shots)
        if c["_focus_defect"]:
            score -= 8.0 if slot_idx == 0 else 6.0
        sharp = c.get("sharpness")
        if _num(sharp):
            sh = float(sharp)
            if min_sharpness is not None:
                if sh >= float(min_sharpness) * 1.5:
                    score += 1.0
            elif sh >= 0.5:
                score += 1.0
            elif sh < 0.2:
                score -= 3.0

        # Motion & action energy
        static_action = any(w in action for w in ("static", "no action", "still", "empty"))
        if slot_idx == 0:
            # Hook slot strongly prefers clear motion + human presence + non-static action
            if mot >= min_hook_motion:
                score += 3.5 + min(2.0, mot * 15.0)
            else:
                score -= 3.0
            if faces > 0:
                score += 3.0 if aspect_val == "9:16" else 2.0
            if static_action:
                score -= 2.0
            if dom_setting and c["_setting"] == dom_setting:
                score += 2.0
        else:
            if seg.get("phase") == "burst":
                score += min(3.0, mot * 25.0)
            elif mot >= 0.02:
                score += 1.0
            if faces > 0:
                score += 1.5 if aspect_val == "9:16" else 0.8
            if static_action:
                score -= 0.6

        # Human/environment rhythm: avoid stacking consecutive face close-ups
        if (max_consecutive_faces is not None and max_consecutive_faces > 0
                and faces > 0 and consecutive_faces >= max_consecutive_faces):
            score -= 4.5

        # Scale progression match
        if scale_pref == "close" and c["_scale"] in ("close", "medium"):
            score += 2.0
        elif scale_pref == "wide" and c["_scale"] == "wide":
            score += 1.5
        elif aspect_val == "9:16" and c["_scale"] in ("close", "medium"):
            score += 1.0

        # Diversity penalties
        if c["source_path"] in used_sources:
            score -= 8.0
        if last_subject and subj and subj == last_subject:
            score -= 2.0
        return score

    chosen = []
    used_sources = set()
    used_indices = set()
    last_subject = ""
    consecutive_faces = 0
    pick_count = min(target_n, len(clean))
    for i in range(pick_count):
        _, seg = _segment_for_index(segments, i, pick_count)
        best_j = max(
            (j for j in range(len(clean)) if j not in used_indices),
            key=lambda j: _slot_score(clean[j], i, seg, used_sources, last_subject, consecutive_faces),
        )
        c = clean[best_j]
        used_indices.add(best_j)
        used_sources.add(c["source_path"])
        last_subject = str(c.get("subject") or "").lower()
        consecutive_faces = consecutive_faces + 1 if int(c.get("faces") or 0) > 0 else 0
        chosen.append({
            "source_path": c["source_path"],
            "in": c["in"],
            "out": c["out"],
            **({k: c[k] for k in ("subject", "setting", "shot_size", "motion", "faces") if k in c}),
        })
    return chosen


def _segment_ramp_factor(segments, seg_i, pos_in_seg, seg_len):
    """Natural duration multiplier inside multi-shot segments to avoid metronome uniformity."""
    if seg_len <= 1:
        return 1.0
    frac = pos_in_seg / float(seg_len - 1)  # 0.0 -> 1.0 across the segment
    cur_phase = segments[seg_i].get("phase", "even")
    next_phase = segments[seg_i + 1].get("phase") if seg_i + 1 < len(segments) else None
    if next_phase == "burst" and cur_phase != "burst":
        # Gently accelerate into the burst
        return 1.12 - 0.28 * frac
    if seg_i == len(segments) - 1 and cur_phase == "hold":
        # Gently settle/breathe out at the close
        return 0.88 + 0.26 * frac
    if cur_phase == "burst":
        # Slight rhythmic contrast inside bursts
        return 0.92 if (pos_in_seg % 2 == 0) else 1.10
    return 1.04 - 0.08 * frac


def compile_draft_manifest(picks, blueprint, note_times=None, music_path=None, sfx_files=None,
                           aspect=None, fps=None, music_in=0.0, hook_title=None, music_lufs=-14.0,
                           vary_pacing=True):
    """Compile a shoot's ordered shot picks with a blueprint_v2 into a valid v2 cut manifest.

    Assigns target shot durations from blueprint['pacing_segments'] clamped to each pick's
    real available handle [in, out], warps cut boundaries onto note_times when provided,
    and places cut-aligned SFX entries (frame = cut_frame - round(peak_s * fps)) when
    sfx_files are supplied and the blueprint requests swells or hits.
    """
    problems = decon_blueprint.validate(blueprint)
    if problems:
        raise ValueError("invalid blueprint: " + "; ".join(problems))
    if not isinstance(picks, list) or not picks:
        raise ValueError("picks must be a non-empty list of {source_path, in, out} dicts")

    fps_val = float(fps if fps is not None else blueprint["fps"])
    if not _num(fps_val) or fps_val <= 0:
        raise ValueError("fps must be a positive number")
    aspect_val = aspect if aspect is not None else blueprint["aspect"]

    if music_path is not None and (not isinstance(music_path, str) or not os.path.isabs(music_path)):
        raise ValueError("music_path must be an absolute path")
    if not _num(music_in) or float(music_in) < 0:
        raise ValueError("music_in must be a non-negative number")

    segments = blueprint["pacing_segments"]
    mc = blueprint["music_cueing"]
    snap_notes = _normalize_note_times(note_times, music_in=float(music_in)) if mc.get("snap_to_notes", True) else []

    sources = []
    source_ids = {}
    spans = []
    seg_indices = []
    cut_frames = [0]
    used_note_frames = set()

    n_picks = len(picks)
    seg_assignments = [_segment_for_index(segments, idx, n_picks) for idx in range(n_picks)]
    seg_counts = {}
    for seg_i, _ in seg_assignments:
        seg_counts[seg_i] = seg_counts.get(seg_i, 0) + 1
    seg_seen = {}

    for i, pick in enumerate(picks):
        if not isinstance(pick, dict):
            raise ValueError(f"pick {i + 1} must be a dict")
        src_path = pick.get("source_path") or pick.get("path")
        if not isinstance(src_path, str) or not os.path.isabs(src_path):
            raise ValueError(f"pick {i + 1}: source_path must be an absolute file path")
        p_in = pick.get("in") if "in" in pick else pick.get("in_s")
        p_out = pick.get("out") if "out" in pick else pick.get("out_s")
        if not (_num(p_in) and _num(p_out)) or float(p_in) < 0 or float(p_out) <= float(p_in):
            raise ValueError(f"pick {i + 1}: in and out must be seconds with 0 <= in < out")
        p_in, p_out = float(p_in), float(p_out)

        span_in = round(p_in, 6)
        in_frame = cutlist.frame(span_in, fps_val)
        out_frame_max = int(math.floor(p_out * fps_val + 1e-9))
        max_frames = out_frame_max - in_frame
        if max_frames < 1:
            raise ValueError(f"pick {i + 1}: available handle ({p_out - p_in:.4f}s) is shorter than 1 frame at {fps_val} fps")

        avail_s = max_frames / fps_val
        seg_i, seg = seg_assignments[i]
        pos_in_seg = seg_seen.get(seg_i, 0)
        seg_seen[seg_i] = pos_in_seg + 1
        seg_indices.append(seg_i)
        target_s = float(seg["target_shot_s"])

        if vary_pacing and seg_counts[seg_i] >= 2:
            target_s *= _segment_ramp_factor(segments, seg_i, pos_in_seg, seg_counts[seg_i])

        # Dedicated 9:16 portrait pacing adaptation: tighten opening hold & long holds
        if aspect_val == "9:16" and blueprint.get("aspect") != "9:16":
            if i == 0:
                cap = PORTRAIT_QUIET_HOOK_MAX_S if blueprint.get("energy") == "quiet" else PORTRAIT_HOOK_MAX_S
                target_s = min(target_s, cap)
            elif target_s > 2.4:
                target_s *= 0.88

        # Clamp planned duration to real available handle.
        min_shot_s = min(avail_s, max(1.0 / fps_val, MIN_SNAP_SHOT_S))
        plan_s = min(avail_s, max(min_shot_s, target_s))
        plan_frames = max(1, min(max_frames, int(round(plan_s * fps_val))))

        cur_frame = cut_frames[-1]
        cur_t = cur_frame / fps_val
        chosen_frames = plan_frames

        # Warp cut boundary onto the new song's played note if one sits within the snap window and handle.
        if snap_notes:
            t_plan = cur_t + plan_frames / fps_val
            snap_win = min(0.45, max(0.16, 0.45 * plan_s))
            min_frames = max(1, min(max_frames, int(round(min_shot_s * fps_val))))
            best_cand = None
            for nt in snap_notes:
                diff = abs(nt - t_plan)
                if diff > snap_win:
                    continue
                end_frame = cutlist.frame(nt, fps_val)
                cand_frames = end_frame - cur_frame
                if end_frame in used_note_frames:
                    continue
                if min_frames <= cand_frames <= max_frames:
                    if best_cand is None or diff < best_cand[0]:
                        best_cand = (diff, end_frame, cand_frames)
            if best_cand is not None:
                _, end_frame, cand_frames = best_cand
                chosen_frames = cand_frames
                used_note_frames.add(end_frame)

        span_out = round((in_frame + chosen_frames) / fps_val, 6)
        # Never let floating-point rounding push span_out past p_out.
        if span_out > p_out + 1e-6 and chosen_frames > 1:
            chosen_frames -= 1
            span_out = round((in_frame + chosen_frames) / fps_val, 6)

        if src_path not in source_ids:
            source_ids[src_path] = f"s{len(source_ids) + 1}"
            sources.append({"id": source_ids[src_path], "path": src_path})

        span = {"source": source_ids[src_path], "in": span_in, "out": span_out}
        for prev in spans:
            if prev["source"] == span["source"] and prev["in"] < span["out"] and span["in"] < prev["out"]:
                span["reuse"] = True
                break
        spans.append(span)
        cut_frames.append(cur_frame + chosen_frames)

    total_frames = cut_frames[-1]
    internal_cuts = cut_frames[1:-1]

    # Resolve built/fallback visual effects (safe for apply_effect & assemble_timeline).
    effects = []
    fb_map = blueprint.get("fallbacks") or {}
    resolved_prims = []
    for prim in blueprint.get("required_primitives") or ():
        target = prim if prim in MACROS else fb_map.get(prim)
        if target in MACROS and target not in resolved_prims:
            resolved_prims.append(target)

    if "text-word" in resolved_prims and blueprint["hook"].get("has_title_hook"):
        entry = {"span_index": 0, "effect": "text-word"}
        if isinstance(hook_title, str) and hook_title.strip():
            title = hook_title.strip()[:80]
            params = {"text": title}
            if aspect_val == "9:16":
                params["size"] = _portrait_title_size(title)
            entry["params"] = params
        else:
            # Never copy the reference video's verbatim title text into a renderable manifest.
            entry["placeholder"] = True
        effects.append(entry)

    flash_fx = ("white-matte-flash" if "white-matte-flash" in resolved_prims
                else "exposure-flash" if "exposure-flash" in resolved_prims else None)
    if flash_fx and len(spans) >= 2:
        # Place on the first pacing-segment transition (or first burst span), else span 1.
        flash_idx = next(
            (idx for idx in range(1, len(spans)) if seg_indices[idx] != seg_indices[idx - 1]),
            1,
        )
        effects.append({"span_index": flash_idx, "effect": flash_fx})

    if "zoom-push" in resolved_prims and len(spans) >= 1:
        # Avoid placing two Fusion comps on span 0 if text-word is already there.
        used_spans = {e["span_index"] for e in effects}
        target_idx = next((idx for idx in range(len(spans)) if idx not in used_spans), None)
        if target_idx is not None:
            effects.append({"span_index": target_idx, "effect": "zoom-push"})

    if "whip-slide" in resolved_prims and len(spans) >= 2:
        used_spans = {e["span_index"] for e in effects}
        target_idx = next(
            (idx for idx in range(1, len(spans)) if idx not in used_spans and seg_indices[idx] != seg_indices[idx - 1]),
            next((idx for idx in range(1, len(spans)) if idx not in used_spans), None),
        )
        if target_idx is not None:
            effects.append({"span_index": target_idx, "effect": "whip-slide", "params": {"direction": "left"}})

    if "letterbox-close" in resolved_prims and len(spans) >= 2:
        used_spans = {e["span_index"] for e in effects}
        last_idx = len(spans) - 1
        if last_idx not in used_spans:
            effects.append({"span_index": last_idx, "effect": "letterbox-close", "params": {"direction": "close"}})

    # Cut-aligned SFX entries when sfx_files are supplied and blueprint requests swells/hits.
    sfx_entries = []
    sfx_kind = mc.get("sfx_kind")
    opening_swell = bool(blueprint["hook"].get("opening_swell"))
    if sfx_kind is None and opening_swell and isinstance(sfx_files, dict):
        sfx_kind = "whoosh" if "whoosh" in sfx_files else ("riser" if "riser" in sfx_files else None)

    spec = _resolve_sfx_spec(sfx_files, sfx_kind)
    if spec is not None and internal_cuts:
        sfx_path, peak_s = spec
        share = float(mc.get("swell_share") or 0.0) if sfx_kind in ("whoosh", "riser") else float(mc.get("hit_share") or 0.0)
        if share > 0.0:
            want = max(1, int(round(share * len(internal_cuts))))
        elif opening_swell:
            want = 1
        else:
            want = 0
        peak_frames = int(round(peak_s * fps_val))
        seen_frames = set()
        for ci in _select_sfx_cuts(internal_cuts, seg_indices, want, opening_swell):
            start_frame = int(internal_cuts[ci] - peak_frames)
            if 0 <= start_frame < total_frames and start_frame not in seen_frames:
                sfx_entries.append({"path": sfx_path, "frame": start_frame})
                seen_frames.add(start_frame)
        sfx_entries.sort(key=lambda e: e["frame"])

    manifest = {
        "version": 2,
        "speech": False,
        "fps": fps_val,
        "aspect": aspect_val,
        "blueprint_id": blueprint["id"],
        "sources": sources,
        "clips": [{"name": blueprint["id"], "spans": spans}],
        "effects": effects,
    }
    if music_path is not None:
        manifest["music"] = {"path": music_path, "in": round(float(music_in), 6)}
        if music_lufs is not None and _num(music_lufs):
            manifest["music_lufs"] = round(float(music_lufs), 2)
    if sfx_entries:
        manifest["sfx"] = sfx_entries

    cutlist.validate_manifest(manifest, allow_no_speech=True)
    return manifest


def summary(ranked):
    """Human-readable summary of rank_blueprints output."""
    if not ranked:
        return "no blueprints scored"
    lines = []
    for idx, r in enumerate(ranked, 1):
        status = "READY" if r["ready"] else "NOT READY"
        c = r["components"]
        comp_str = (
            f"supply={c['supply']['score']:g}/{c['supply']['max']:g} "
            f"energy={c['energy']['score']:g}/{c['energy']['max']:g} "
            f"shape={c['story_shape']['score']:g}/{c['story_shape']['max']:g} "
            f"prim={c['primitives']['score']:g}/{c['primitives']['max']:g} "
            f"music={c['music']['score']:g}/{c['music']['max']:g}"
        )
        lines.append(f"{idx}. {r['blueprint_id']} (Type {r['archetype']} {r['label']}) -> {r['score']:.1f}/100 [{status}]")
        lines.append(f"   {comp_str}")
        if r["fallbacks_applied"]:
            fbs = ", ".join(f"{f['primitive']}->{f['fallback'] or 'hard_cut'}" for f in r["fallbacks_applied"])
            lines.append(f"   fallbacks: {fbs}")
        if r["gaps"]:
            lines.append(f"   gaps: {'; '.join(r['gaps'])}")
    return "\n".join(lines)
