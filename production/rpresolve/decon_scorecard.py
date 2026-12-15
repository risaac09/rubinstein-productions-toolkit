"""
rpresolve.decon_scorecard: Editorial Readiness Scorecard for cross-footage remakes (`decon score`).
Offline and stdlib-only (reuses qc, rhythm, delivercheck, cutlist, decon_blueprint, decon_match).

Replaces timing-only `decon compare` and pixel-likeness diffing when a reference blueprint is
adapted onto different footage and a new song. Scores 0 to 100 across five equal dimensions
(20 points each):

    hook               Frame 0-2s visual/audio entry and non-dead tail
    musical_alignment  On-note/on-beat cut accuracy above random chance on the draft's own track
    pacing_fit         Shot-count, duration, CV, and glitch-free rhythm against blueprint or defaults
    delivery_qc        Technical QC cleanliness (true peak, loudness, black, freeze, silence, privacy)
    taste_fit          Pacing alignment against a hand.py cut profile (neutral when none is given)

Supports both rendered video files (`score_video`) and pre-render v2 manifests (`score_manifest`).
"""

import json
import math
import os
import statistics
from datetime import datetime, timezone

from . import cutlist, decon_blueprint, decon_match, delivercheck as dc, qc, rhythm

SCORECARD_VERSION = 1
DIM_MAX = 20.0
READY_FLOOR = 75.0
TWEAK_FLOOR = 55.0
HOOK_MIN_S = 0.25
HOOK_MAX_S = 5.5
MIN_LUFS = -20.0
MAX_LUFS = -10.0


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _load_json(path_or_dict):
    if path_or_dict is None:
        return None
    if isinstance(path_or_dict, dict):
        return path_or_dict
    with open(path_or_dict, encoding="utf-8") as f:
        return json.load(f)


def _durs_from_manifest(manifest):
    m = cutlist.validate_manifest(manifest, allow_no_speech=True)
    fps = float(m.get("fps") or 25.0)
    spans = m["clips"][0]["spans"]
    durs = [round(float(sp["out"]) - float(sp["in"]), 6) for sp in spans]
    return durs, fps, m


def _durs_from_video(video, manifest=None):
    if manifest is not None:
        durs, fps, _ = _durs_from_manifest(manifest)
        return durs, fps, "manifest"
    info = dc.probe(video)
    vs = next((s for s in info.get("streams") or () if s.get("codec_type") == "video"), None)
    if not vs:
        raise ValueError(f"{video} has no video stream")
    num, _, den = str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "25/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 25.0
    dur = float((info.get("format") or {}).get("duration") or 0.0)
    # Use rhythm's scdet reader (stdlib ffmpeg pass)
    durs, detected_fps = rhythm.from_render(video)
    return durs, float(detected_fps or fps), "scdet"


def _row_map(qc_table):
    if not qc_table:
        return {}
    return {r["check"]: r for r in qc_table.get("checks") or ()}


def _score_hook(durs, qc_table, blueprint):
    pts = 0.0
    issues = []
    notes = []
    rows = _row_map(qc_table)

    # 1. Visual opening (8 pts)
    ho = rows.get("hook_open")
    bd = rows.get("blackdetect")
    fd = rows.get("freezedetect")
    if ho and ho["status"] != qc.SKIP:
        if ho["status"] == qc.PASS:
            pts += 8.0
            notes.append("moving picture from frame 0")
        else:
            pts += 2.0
            issues.append(f"weak opening frame ({ho['found']})")
    elif qc_table is not None:
        bad_open = (bd and bd["status"] == qc.FAIL) or (fd and fd["status"] == qc.FAIL)
        pts += 2.0 if bad_open else 8.0
        notes.append("clean visual head" if not bad_open else "black or freeze defect present")
    else:
        pts += 6.0
        notes.append("pre-render manifest (visual head unprobed)")

    # 2. Audio entry + live tail (6 pts)
    hs = rows.get("hook_sound")
    dt = rows.get("dead_tail")
    sd = rows.get("silencedetect")
    if hs and hs["status"] != qc.SKIP:
        pts += 4.0 if hs["status"] == qc.PASS else 1.0
        if hs["status"] != qc.PASS:
            issues.append(f"delayed opening sound ({hs['found']})")
        if dt and dt["status"] != qc.SKIP:
            pts += 2.0 if dt["status"] == qc.PASS else 0.0
            if dt["status"] != qc.PASS:
                issues.append(f"dead tail ({dt['found']})")
        else:
            pts += 2.0
    elif qc_table is not None:
        pts += 2.0 if (sd and sd["status"] == qc.FAIL) else 6.0
    else:
        pts += 4.5

    # 3. Opening shot pacing (6 pts)
    first = durs[0] if durs else 0.0
    bp_hold = (blueprint or {}).get("hook", {}).get("opening_hold_s")
    if bp_hold and _num(bp_hold):
        lo = max(HOOK_MIN_S, float(bp_hold) * 0.45)
        hi = max(HOOK_MAX_S, float(bp_hold) * 1.8)
    else:
        lo, hi = HOOK_MIN_S, HOOK_MAX_S
    if lo <= first <= hi:
        pts += 6.0
        notes.append(f"opening shot {first:.2f}s inside [{lo:.2f}..{hi:.2f}]s")
    elif first > 0:
        pts += 2.5
        issues.append(f"opening shot {first:.2f}s outside [{lo:.2f}..{hi:.2f}]s hook window")
    else:
        issues.append("no shots to evaluate opening hook")

    return {"score": round(min(DIM_MAX, pts), 1), "max": DIM_MAX, "detail": "; ".join(notes) or "checked"}, issues


def _score_musical(durs, fps, note_times, music_in=0.0):
    issues = []
    if note_times is None or len(durs) < 2:
        reason = "no note/beat map supplied (neutral)" if note_times is None else "fewer than 2 shots"
        return {
            "score": 12.0, "max": DIM_MAX, "detail": reason,
            "on_beat_2f": None, "chance_2f": None, "lift_2f": None,
        }, issues
    beats = decon_match._normalize_note_times(note_times, music_in=float(music_in))
    if not beats:
        return {
            "score": 12.0, "max": DIM_MAX, "detail": "empty beat/note list (neutral)",
            "on_beat_2f": None, "chance_2f": None, "lift_2f": None,
        }, issues
    ob = rhythm.on_beat(durs, beats, fps, tolerances=(1, 2))
    hit2, chance2 = ob[2]
    lift = hit2 - chance2
    if hit2 >= 0.75 and lift >= 0.10:
        pts = 20.0
    elif lift <= 0.0:
        pts = max(2.0, round(10.0 * hit2, 1))
        issues.append(f"cuts do not beat chance on music ({hit2:.0%} vs {chance2:.0%} chance)")
    else:
        # Scale smoothly from chance (10 pts) up to +0.35 lift or 0.75 hit share (20 pts)
        gain = min(1.0, max(lift / 0.35, (hit2 - chance2) / max(0.05, 1.0 - chance2)))
        pts = round(10.0 + 10.0 * gain, 1)
    if hit2 < 0.45 and lift < 0.15:
        issues.append(f"low musical alignment ({hit2:.0%} within 2 frames, chance {chance2:.0%})")
    return {
        "score": round(min(DIM_MAX, pts), 1),
        "max": DIM_MAX,
        "detail": f"{hit2:.0%} of cuts within 2f of a note (chance {chance2:.0%}, lift {lift:+.0%})",
        "on_beat_2f": round(hit2, 3),
        "chance_2f": round(chance2, 3),
        "lift_2f": round(lift, 3),
    }, issues


def _score_pacing(durs, fps, blueprint):
    issues = []
    if not durs:
        return {"score": 0.0, "max": DIM_MAX, "detail": "no shots"}, ["draft has no shots"]
    st = rhythm.stats(durs, fps)
    pts = 0.0
    notes = []

    if blueprint:
        s_lo, s_hi = blueprint["slot_count_range"]
        d_lo, d_hi = blueprint["duration_range_s"]
        n = st["shots"]
        tot = st["total"]
        if s_lo <= n <= s_hi:
            pts += 8.0
            notes.append(f"{n} shots inside [{s_lo}..{s_hi}]")
        else:
            dist = (s_lo - n) if n < s_lo else (n - s_hi)
            pts += max(1.0, round(8.0 * max(0.0, 1.0 - dist / max(4.0, float(s_lo))), 1))
            issues.append(f"shot count {n} outside blueprint range [{s_lo}..{s_hi}]")
        if d_lo <= tot <= d_hi:
            pts += 6.0
            notes.append(f"{tot:.1f}s inside [{d_lo:.1f}..{d_hi:.1f}]s")
        else:
            pts += 2.5
            issues.append(f"duration {tot:.1f}s outside blueprint range [{d_lo:.1f}..{d_hi:.1f}]s")
        allow_flash = blueprint.get("energy") == "kinetic"
    else:
        pts += 8.0 if st["shots"] >= 4 else 4.0
        pts += 6.0 if st["cv"] >= 0.20 else 3.5
        notes.append(f"{st['shots']} shots, median {st['median']:.2f}s, CV {st['cv']:.2f}")
        allow_flash = False

    # Glitch/flash-frame check (6 pts)
    very_short = [i for i, d in enumerate(durs) if d * fps < 3.0 - 1e-6]
    if very_short:
        pts += 1.0
        issues.append(f"{len(very_short)} ultra-short glitch shot(s) under 3 frames")
    elif st["flash"] and not allow_flash:
        pts += 3.5
        issues.append(f"{len(st['flash'])} flash shot(s) under {rhythm.FLASH_FRAMES} frames")
    else:
        pts += 6.0
        notes.append("no accidental flash-frame glitches")

    return {"score": round(min(DIM_MAX, pts), 1), "max": DIM_MAX, "detail": "; ".join(notes)}, issues


def _score_qc(qc_table):
    issues = []
    if qc_table is None:
        return {"score": 14.0, "max": DIM_MAX, "detail": "pre-render manifest (QC deferred to render)",
                "fails": 0, "warns": 0, "passes": 0}, issues
    counts = qc_table.get("counts") or {}
    fails = int(counts.get(qc.FAIL, 0))
    warns = int(counts.get(qc.WARN, 0))
    passes = int(counts.get(qc.PASS, 0))
    for row in qc_table.get("checks") or ():
        if row["status"] == qc.FAIL:
            issues.append(f"QC FAIL {row['check']}: {row['found']} (expected {row['expected']})")
        elif row["status"] == qc.WARN:
            issues.append(f"QC WARN {row['check']}: {row['found']}")
    pts = max(0.0, DIM_MAX - 7.0 * fails - 2.5 * warns)
    return {
        "score": round(pts, 1),
        "max": DIM_MAX,
        "detail": f"qc {passes} pass, {warns} warn, {fails} fail",
        "fails": fails,
        "warns": warns,
        "passes": passes,
    }, issues


def _infer_energy(durs, blueprint):
    if blueprint and blueprint.get("energy") in ("quiet", "even", "kinetic"):
        return blueprint["energy"]
    med = statistics.median(durs) if durs else 2.0
    if med <= 1.25:
        return "kinetic"
    if med >= 3.0:
        return "quiet"
    return "even"


def _score_taste(durs, blueprint, hand_profile):
    issues = []
    if not hand_profile or not durs:
        return {"score": 14.0, "max": DIM_MAX, "detail": "no hand.py cut profile supplied (neutral)"}, issues
    slot_map = hand_profile.get("slot_s") or {}
    energy = _infer_energy(durs, blueprint)
    band = slot_map.get(energy) or slot_map.get("even") or next((v for v in slot_map.values() if isinstance(v, dict)), None)
    if not isinstance(band, dict) or not _num(band.get("median")):
        return {"score": 14.0, "max": DIM_MAX, "detail": f"cut profile has no {energy} pacing interval (neutral)"}, issues
    med = statistics.median(durs)
    lo = float(band.get("lo") if _num(band.get("lo")) else band["median"] * 0.7)
    hi = float(band.get("hi") if _num(band.get("hi")) else band["median"] * 1.3)
    target = float(band["median"])
    if lo <= med <= hi:
        pts = 20.0
        detail = f"median shot {med:.2f}s inside {energy} cut-profile [{lo:.2f}..{hi:.2f}]s"
    else:
        gap = (lo - med) if med < lo else (med - hi)
        scale = max(0.5, hi - lo, target * 0.5)
        pts = round(max(4.0, 20.0 * max(0.0, 1.0 - gap / (2.0 * scale))), 1)
        detail = f"median shot {med:.2f}s outside {energy} cut-profile [{lo:.2f}..{hi:.2f}]s (target {target:.2f}s)"
        issues.append(detail)
    return {"score": pts, "max": DIM_MAX, "detail": detail}, issues


def _extract_audio_metrics(qc_table):
    rows = _row_map(qc_table)
    lufs, tp = None, None
    lr = rows.get("loudness")
    if lr and isinstance(lr.get("found"), str):
        parts = lr["found"].split()
        try:
            lufs = float(parts[0])
        except (ValueError, IndexError):
            pass
    tpr = rows.get("true_peak")
    if tpr and isinstance(tpr.get("found"), str):
        parts = tpr["found"].split()
        try:
            tp = float(parts[0])
        except (ValueError, IndexError):
            pass
    return lufs, tp


def score_manifest(manifest, blueprint=None, note_times=None, hand_profile=None, music_in=0.0):
    """Score a v2 cut manifest offline before rendering (zero video decode)."""
    manifest = _load_json(manifest)
    blueprint = decon_blueprint.load(blueprint) if isinstance(blueprint, str) else blueprint
    hand_profile = _load_json(hand_profile)
    durs, fps, valid_m = _durs_from_manifest(manifest)
    if music_in == 0.0 and isinstance(valid_m.get("music"), dict) and _num(valid_m["music"].get("in")):
        music_in = float(valid_m["music"]["in"])
    return _assemble_scorecard(
        target_name=valid_m.get("blueprint_id") or "manifest",
        mode="manifest",
        durs=durs,
        fps=fps,
        cuts_source="manifest",
        qc_table=None,
        blueprint=blueprint,
        note_times=note_times,
        hand_profile=hand_profile,
        music_in=music_in,
    )


def score_video(video, manifest=None, blueprint=None, note_times=None, hand_profile=None,
                dest=None, music_in=0.0):
    """Score a rendered draft video via qc.run + shot pacing + musical alignment + hand.py taste."""
    if not os.path.isfile(video):
        raise ValueError(f"draft video not found: {video}")
    manifest_doc = _load_json(manifest)
    blueprint = decon_blueprint.load(blueprint) if isinstance(blueprint, str) else blueprint
    hand_profile = _load_json(hand_profile)
    if music_in == 0.0 and isinstance(manifest_doc, dict) and isinstance(manifest_doc.get("music"), dict):
        if _num(manifest_doc["music"].get("in")):
            music_in = float(manifest_doc["music"]["in"])

    durs, fps, cuts_source = _durs_from_video(video, manifest=manifest_doc)
    cut_times = rhythm.starts(durs)[1:] if len(durs) > 1 else None
    qc_table = qc.run(video, dest=dest, shot_cut_times=cut_times)
    return _assemble_scorecard(
        target_name=os.path.basename(video),
        mode="video",
        durs=durs,
        fps=fps,
        cuts_source=cuts_source,
        qc_table=qc_table,
        blueprint=blueprint,
        note_times=note_times,
        hand_profile=hand_profile,
        music_in=music_in,
    )


def _assemble_scorecard(target_name, mode, durs, fps, cuts_source, qc_table, blueprint,
                        note_times, hand_profile, music_in):
    c_hook, i_hook = _score_hook(durs, qc_table, blueprint)
    c_music, i_music = _score_musical(durs, fps, note_times, music_in=music_in)
    c_pace, i_pace = _score_pacing(durs, fps, blueprint)
    c_qc, i_qc = _score_qc(qc_table)
    c_taste, i_taste = _score_taste(durs, blueprint, hand_profile)

    total = round(c_hook["score"] + c_music["score"] + c_pace["score"] + c_qc["score"] + c_taste["score"], 1)
    qc_fails = c_qc["fails"]
    ready = qc_fails == 0 and total >= READY_FLOOR
    grade = "ready" if ready else ("tweak" if qc_fails == 0 and total >= TWEAK_FLOOR else "rebuild")
    st = rhythm.stats(durs, fps) if durs else {"shots": 0, "total": 0.0, "median": 0.0, "cv": 0.0}
    lufs, tp = _extract_audio_metrics(qc_table)

    return {
        "scorecard_version": SCORECARD_VERSION,
        "scored_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": target_name,
        "mode": mode,
        "blueprint_id": blueprint["id"] if isinstance(blueprint, dict) else None,
        "score": total,
        "grade": grade,
        "ready": ready,
        "components": {
            "hook": c_hook,
            "musical_alignment": c_music,
            "pacing_fit": c_pace,
            "delivery_qc": c_qc,
            "taste_fit": c_taste,
        },
        "metrics": {
            "shots": st["shots"],
            "cuts_source": cuts_source,
            "fps": round(float(fps), 3),
            "duration_s": round(float(st["total"]), 3),
            "median_shot_s": round(float(st["median"]), 3),
            "cv": round(float(st["cv"]), 3),
            "lufs": lufs,
            "true_peak_dbtp": tp,
            "on_beat_2f": c_music["on_beat_2f"],
            "chance_2f": c_music["chance_2f"],
            "lift_2f": c_music["lift_2f"],
            "qc_pass": c_qc["passes"],
            "qc_warn": c_qc["warns"],
            "qc_fail": c_qc["fails"],
        },
        "issues": i_qc + i_hook + i_music + i_pace + i_taste,
    }


def summary(card):
    c = card["components"]
    m = card["metrics"]
    lines = [
        f"scorecard {card['target']} ({card['mode']}): {card['score']:.1f}/100 [{card['grade'].upper()}]"
        + (f" blueprint={card['blueprint_id']}" if card.get("blueprint_id") else ""),
        f"  hook={c['hook']['score']:.1f}/20 music={c['musical_alignment']['score']:.1f}/20 "
        f"pacing={c['pacing_fit']['score']:.1f}/20 qc={c['delivery_qc']['score']:.1f}/20 "
        f"taste={c['taste_fit']['score']:.1f}/20",
        f"  metrics: {m['shots']} shots ({m['cuts_source']}), {m['duration_s']}s, med {m['median_shot_s']}s, "
        f"CV {m['cv']}"
        + (f", {m['lufs']} LUFS / {m['true_peak_dbtp']} dBTP" if m["lufs"] is not None else "")
        + (f", on-note {m['on_beat_2f']:.0%} ({m['lift_2f']:+.0%} vs chance)" if m["on_beat_2f"] is not None else ""),
    ]
    if card["issues"]:
        lines.append("  issues: " + "; ".join(card["issues"][:5]))
    return "\n".join(lines)
