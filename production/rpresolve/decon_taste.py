"""
rpresolve.decon_taste: closed-loop taste calibration for reference blueprint ranking (`decon taste`).
Offline, stdlib-only, Python 3.9+ safe.

Logs accept/tweak/reject review events outside any git tree (`review/events.jsonl`) and combines
them with optional `footage_index.hand` cut profiles to produce a bounded taste calibration file
(`taste_version: 1`) consumed by `decon_match.score_fit` / `rank_blueprints`.

Separation rule (matching footage_index/hand.py): `hand-cut` pieces and `draft-accepted` machine
drafts are tracked separately so machine defaults are never conflated with hand-edited taste.
"""

import json
import math
import os
from datetime import datetime, timezone

from . import paths

TASTE_VERSION = 1
VERDICTS = ("picked", "tweaked", "rejected")
SOURCE_KINDS = ("hand-cut", "draft-accepted")
VERDICT_WEIGHTS = {"picked": 1.0, "tweaked": 0.4, "rejected": -1.0}
MAX_BIAS = 8.0          # maximum blueprint ranking adjustment (+/- points on 0..100 scale)
PRIOR_SAMPLES = 3.0     # Bayesian smoothing so 1 pick cannot swing ranking to the maximum


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def record_event(events_path, blueprint_id, verdict, source_kind="draft-accepted",
                 shoot_id=None, scorecard=None, notes=None):
    """Append one review outcome JSON line to events_path (refuses paths inside any git tree)."""
    problem = paths.out_problem(events_path, any_git_tree=True)
    if problem:
        raise paths.OutputRefused(problem)
    if not isinstance(blueprint_id, str) or not blueprint_id.strip():
        raise ValueError("blueprint_id must be a non-empty string")
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}, got {verdict!r}")
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"source_kind must be one of {', '.join(SOURCE_KINDS)}, got {source_kind!r}")
    rec = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "blueprint_id": blueprint_id.strip(),
        "verdict": verdict,
        "source_kind": source_kind,
    }
    if shoot_id:
        rec["shoot_id"] = str(shoot_id)
    if isinstance(scorecard, dict) and _num(scorecard.get("score")):
        rec["score"] = round(float(scorecard["score"]), 1)
        rec["grade"] = scorecard.get("grade")
    elif _num(scorecard):
        rec["score"] = round(float(scorecard), 1)
    if notes:
        rec["notes"] = str(notes)[:240]
    os.makedirs(os.path.dirname(os.path.abspath(events_path)), exist_ok=True)
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def load_events(events_path):
    """Read valid JSONL review events from events_path ([] if file does not exist)."""
    if not events_path or not os.path.isfile(events_path):
        return []
    out = []
    with open(events_path, encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as e:
                raise ValueError(f"{events_path}:{line_no}: invalid JSON ({e})") from e
            if isinstance(row, dict) and row.get("blueprint_id") and row.get("verdict") in VERDICTS:
                out.append(row)
    return out


def _extract_slot_s(profile_doc):
    if not isinstance(profile_doc, dict):
        return {}
    raw = profile_doc.get("slot_s") or {}
    out = {}
    for energy in ("quiet", "even", "kinetic"):
        band = raw.get(energy)
        if isinstance(band, dict) and _num(band.get("median")):
            out[energy] = {
                "median": round(float(band["median"]), 3),
                "lo": round(float(band["lo"]), 3) if _num(band.get("lo")) else None,
                "hi": round(float(band["hi"]), 3) if _num(band.get("hi")) else None,
                "groups": int(band.get("groups") or 0),
            }
    return out


def build_calibration(events=None, hand_profile=None, draft_profile=None):
    """Aggregate review events and optional hand.py cut profiles into a bounded taste_calibration dict.
    Keeps hand-cut and draft-accepted evidence strictly separated."""
    if isinstance(events, str):
        events = load_events(events)
    events = list(events or ())

    if isinstance(hand_profile, str):
        with open(hand_profile, encoding="utf-8") as f:
            hand_profile = json.load(f)
    if isinstance(draft_profile, str):
        with open(draft_profile, encoding="utf-8") as f:
            draft_profile = json.load(f)

    by_bp = {}
    counts_by_kind = {k: 0 for k in SOURCE_KINDS}
    for ev in events:
        bp = ev["blueprint_id"]
        v = ev["verdict"]
        sk = ev.get("source_kind") if ev.get("source_kind") in SOURCE_KINDS else "draft-accepted"
        counts_by_kind[sk] += 1
        st = by_bp.setdefault(bp, {"picked": 0, "tweaked": 0, "rejected": 0, "hand_cut": 0, "draft_accepted": 0, "weight_sum": 0.0})
        st[v] += 1
        if sk == "hand-cut":
            st["hand_cut"] += 1
            # Hand-finished pieces carry 1.5x signal over machine-draft acceptance
            st["weight_sum"] += 1.5 * VERDICT_WEIGHTS[v]
        else:
            st["draft_accepted"] += 1
            st["weight_sum"] += VERDICT_WEIGHTS[v]

    bp_stats = {}
    bp_bias = {}
    for bp, st in sorted(by_bp.items()):
        n = st["picked"] + st["tweaked"] + st["rejected"]
        # Smoothed score in [-1, 1] scaled to [-MAX_BIAS, +MAX_BIAS]
        eff = st["hand_cut"] * 1.5 + st["draft_accepted"]
        bias = MAX_BIAS * (st["weight_sum"] / (eff + PRIOR_SAMPLES)) if n > 0 else 0.0
        bias = round(max(-MAX_BIAS, min(MAX_BIAS, bias)), 2)
        bp_bias[bp] = bias
        bp_stats[bp] = {
            "picked": st["picked"],
            "tweaked": st["tweaked"],
            "rejected": st["rejected"],
            "total": n,
            "accept_rate": round((st["picked"] + 0.5 * st["tweaked"]) / n, 3) if n else 0.0,
            "hand_cut": st["hand_cut"],
            "draft_accepted": st["draft_accepted"],
            "bias": bias,
        }

    hand_slots = _extract_slot_s(hand_profile)
    draft_slots = _extract_slot_s(draft_profile)
    return {
        "taste_version": TASTE_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "events_total": len(events),
        "events_by_kind": counts_by_kind,
        "blueprint_bias": bp_bias,
        "blueprint_stats": bp_stats,
        "profiles": {
            "hand_cut": {"name": (hand_profile or {}).get("name"), "slot_s": hand_slots} if hand_slots else None,
            "draft_accepted": {"name": (draft_profile or {}).get("name"), "slot_s": draft_slots} if draft_slots else None,
        },
        "max_bias": MAX_BIAS,
    }


def adjustment_for(blueprint, taste):
    """Compute bounded taste adjustment (points in [-MAX_BIAS, +MAX_BIAS]) and human-readable reason
    for one blueprint given a taste_calibration dict (or raw hand.py cut profile)."""
    if not isinstance(taste, dict) or not isinstance(blueprint, dict):
        return 0.0, None
    reasons = []
    delta = 0.0

    bp_id = blueprint.get("id")
    bias_map = taste.get("blueprint_bias") or {}
    if bp_id in bias_map and _num(bias_map[bp_id]):
        b = float(bias_map[bp_id])
        delta += b
        st = (taste.get("blueprint_stats") or {}).get(bp_id) or {}
        reasons.append(f"history {b:+.1f} ({st.get('picked', 0)}p/{st.get('tweaked', 0)}t/{st.get('rejected', 0)}r)")

    # Pacing alignment against hand-cut profile (preferred) else draft-accepted profile
    profiles = taste.get("profiles") or {}
    slot_s = ((profiles.get("hand_cut") or {}).get("slot_s")
              or (profiles.get("draft_accepted") or {}).get("slot_s")
              or _extract_slot_s(taste))
    energy = blueprint.get("energy")
    band = slot_s.get(energy) if isinstance(slot_s, dict) else None
    segs = blueprint.get("pacing_segments") or []
    if isinstance(band, dict) and _num(band.get("median")) and segs:
        weighted_s = sum(float(s["share"]) * float(s["target_shot_s"]) for s in segs if _num(s.get("share")) and _num(s.get("target_shot_s")))
        lo = band.get("lo") if _num(band.get("lo")) else band["median"] * 0.75
        hi = band.get("hi") if _num(band.get("hi")) else band["median"] * 1.25
        if lo <= weighted_s <= hi:
            delta += 2.0
            reasons.append(f"pacing {weighted_s:.2f}s fits {energy} cut profile [{lo:.2f}..{hi:.2f}]s (+2.0)")
        elif weighted_s < lo * 0.5 or weighted_s > hi * 1.8:
            delta -= 2.0
            reasons.append(f"pacing {weighted_s:.2f}s far from {energy} cut profile [{lo:.2f}..{hi:.2f}]s (-2.0)")

    clamped = round(max(-MAX_BIAS, min(MAX_BIAS, delta)), 1)
    return clamped, ("; ".join(reasons) if reasons else None)


def summary(cal):
    k = cal["events_by_kind"]
    lines = [
        f"taste calibration: {cal['events_total']} event(s) (hand-cut={k['hand-cut']}, draft-accepted={k['draft-accepted']}), "
        f"{len(cal['blueprint_bias'])} blueprint(s) calibrated",
    ]
    for bp_id, st in list(cal["blueprint_stats"].items())[:8]:
        lines.append(
            f"  {bp_id}: bias {st['bias']:+.2f} (picked={st['picked']}, tweaked={st['tweaked']}, "
            f"rejected={st['rejected']}, accept={st['accept_rate']:.0%})"
        )
    for key in ("hand_cut", "draft_accepted"):
        pr = (cal.get("profiles") or {}).get(key)
        if pr and pr.get("slot_s"):
            bits = ", ".join(f"{e}={v['median']}s" for e, v in pr["slot_s"].items())
            lines.append(f"  profile {key} ({pr.get('name') or 'unnamed'}): {bits}")
    return "\n".join(lines)
