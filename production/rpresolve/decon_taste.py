"""
rpresolve.decon_taste: closed-loop taste calibration for reference blueprint ranking (`decon taste`).
Offline, stdlib-only, Python 3.9+ safe.

Logs accept/tweak/reject review outcomes and post-publish telemetry outside any git tree
(`review/publish-telemetry.jsonl`, separated from `review/events.jsonl` while remaining
backward compatible for reading legacy rows) and combines them with optional
`footage_index.hand` cut profiles to produce a bounded taste calibration file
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
DEFAULT_TELEMETRY_FILENAME = "publish-telemetry.jsonl"
LEGACY_EVENTS_FILENAME = "events.jsonl"
VERDICTS = ("picked", "tweaked", "rejected")
SOURCE_KINDS = ("hand-cut", "draft-accepted")
VERDICT_WEIGHTS = {"picked": 1.0, "tweaked": 0.4, "rejected": -1.0}
MAX_BIAS = 8.0          # maximum blueprint ranking adjustment (+/- points on 0..100 scale)
PRIOR_SAMPLES = 3.0     # Bayesian smoothing so 1 pick cannot swing ranking to the maximum


def default_telemetry_path(review_dir):
    """Canonical path for publish telemetry (<review_dir>/publish-telemetry.jsonl)."""
    return os.path.join(os.path.abspath(review_dir), DEFAULT_TELEMETRY_FILENAME)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


TELEMETRY_KEYS = ("platform", "views", "hold_3s_pct", "avg_watch_pct", "shares_per_1k", "saves_per_1k")


def _clean_telemetry(telemetry):
    if not isinstance(telemetry, dict):
        return None
    out = {}
    if telemetry.get("platform"):
        out["platform"] = str(telemetry["platform"]).strip().lower()[:32]
    for k in ("views", "hold_3s_pct", "avg_watch_pct", "shares_per_1k", "saves_per_1k"):
        v = telemetry.get(k)
        if _num(v) and float(v) >= 0.0:
            out[k] = round(float(v), 2)
    return out or None


def _audience_signal(tel):
    """Convert post-publish retention/share telemetry into a bounded [-1.0, +1.0] signal."""
    if not isinstance(tel, dict):
        return None
    parts = []
    if _num(tel.get("hold_3s_pct")):
        # 65% 3-second hold is neutral; 85%+ is +1.0, 45%- is -1.0
        parts.append(max(-1.0, min(1.0, (float(tel["hold_3s_pct"]) - 65.0) / 20.0)))
    if _num(tel.get("avg_watch_pct")):
        # 55% average watch is neutral; 85%+ is +1.0, 25%- is -1.0
        parts.append(max(-1.0, min(1.0, (float(tel["avg_watch_pct"]) - 55.0) / 30.0)))
    if _num(tel.get("shares_per_1k")):
        # 5 shares per 1k views is neutral; 15+ is +1.0, 0 is -0.5
        parts.append(max(-0.5, min(1.0, (float(tel["shares_per_1k"]) - 5.0) / 10.0)))
    if not parts:
        return None
    return round(sum(parts) / len(parts), 3)


def telemetry_to_audience_signal(row):
    """Convert a publish-telemetry.jsonl row (Royal Metrics + Nomadic Resonance) into
    a bounded [-1.0, +1.0] signal for taste calibration."""
    if not isinstance(row, dict):
        return None
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else row.get("telemetry")
    parts = []
    if isinstance(metrics, dict):
        base = _audience_signal(metrics)
        if base is not None:
            parts.append(base)
        if _num(metrics.get("avd_pct")):
            # YouTube average view duration %: 45% neutral, 75%+ is +1.0, 15%- is -1.0
            parts.append(max(-1.0, min(1.0, (float(metrics["avd_pct"]) - 45.0) / 30.0)))
        if _num(metrics.get("ctr_pct")):
            # YouTube CTR %: 5% neutral, 10%+ is +1.0, 0% is -1.0
            parts.append(max(-1.0, min(1.0, (float(metrics["ctr_pct"]) - 5.0) / 5.0)))
        if _num(metrics.get("open_rate_pct")):
            # Substack open rate %: 40% neutral, 65%+ is +1.0, 15%- is -1.0
            parts.append(max(-1.0, min(1.0, (float(metrics["open_rate_pct"]) - 40.0) / 25.0)))
    nomadic = row.get("nomadic_resonance")
    if isinstance(nomadic, dict):
        replies = float(nomadic.get("substantive_replies") or 0)
        dms = float(nomadic.get("dm_conversations") or 0)
        inquiries = float(nomadic.get("inquiries") or 0)
        # Positive resonance score: 3 weighted interactions neutral (0.0), 10+ saturates +1.0, 0 is -0.3
        weighted = replies + 2.0 * dms + 4.0 * inquiries
        parts.append(max(-0.3, min(1.0, (weighted - 3.0) / 7.0)))
    if not parts:
        return None
    return round(sum(parts) / len(parts), 3)


def record_event(events_path, blueprint_id, verdict, source_kind="draft-accepted",
                 shoot_id=None, scorecard=None, notes=None, telemetry=None,
                 allow_private_ledger=False):
    """Append one review outcome JSON line to events_path (refuses paths inside any git tree
    unless allow_private_ledger=True, which still refuses this public repository and non-JSONL paths)."""
    if allow_private_ledger and not str(events_path).lower().endswith(".jsonl"):
        raise ValueError(f"private ledger path must end with .jsonl (got {events_path!r})")
    problem = paths.out_problem(events_path, any_git_tree=not allow_private_ledger)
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
    clean_tel = _clean_telemetry(telemetry)
    if clean_tel:
        rec["telemetry"] = clean_tel
    os.makedirs(os.path.dirname(os.path.abspath(events_path)), exist_ok=True)
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def load_events(events_path):
    """Read valid JSONL blueprint review events from events_path ([] if file does not exist).
    Backward compatible with legacy review/events.jsonl and review/publish-telemetry.jsonl."""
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


def load_telemetry(telemetry_path):
    """Read publish-telemetry.jsonl rows (both `telemetry log` records and legacy rows with a
    `telemetry` dict). Returns [] if the file does not exist."""
    if not telemetry_path or not os.path.isfile(telemetry_path):
        return []
    out = []
    with open(telemetry_path, encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as e:
                raise ValueError(f"{telemetry_path}:{line_no}: invalid JSON ({e})") from e
            if not isinstance(row, dict):
                continue
            if row.get("record_type") == "publish_telemetry" or isinstance(row.get("telemetry"), dict):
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


def _summarize_publish_telemetry(rows):
    """Rollup summary of publish-telemetry.jsonl rows by platform, language and Nomadic Resonance."""
    by_platform = {}
    by_lang = {}
    by_window = {}
    signals = []
    replies = dms = inquiries = 0
    for row in rows:
        plat = row.get("platform") or (row.get("telemetry") or {}).get("platform") or "unknown"
        by_platform[plat] = by_platform.get(plat, 0) + 1
        lang = row.get("lang") or "unspecified"
        by_lang[lang] = by_lang.get(lang, 0) + 1
        win = row.get("window") or "unspecified"
        by_window[win] = by_window.get(win, 0) + 1
        sig = telemetry_to_audience_signal(row)
        if sig is not None:
            signals.append(sig)
        nr = row.get("nomadic_resonance")
        if isinstance(nr, dict):
            replies += int(nr.get("substantive_replies") or 0)
            dms += int(nr.get("dm_conversations") or 0)
            inquiries += int(nr.get("inquiries") or 0)
    return {
        "records": len(rows),
        "by_platform": by_platform,
        "by_lang": by_lang,
        "by_window": by_window,
        "avg_signal": round(sum(signals) / len(signals), 3) if signals else None,
        "nomadic_resonance": {
            "substantive_replies": replies,
            "dm_conversations": dms,
            "inquiries": inquiries,
        },
    }


def build_calibration(events=None, hand_profile=None, draft_profile=None, telemetry=None):
    """Aggregate review events, optional publish-telemetry.jsonl rows, and optional hand.py cut
    profiles into a bounded taste_calibration dict. Keeps hand-cut and draft-accepted evidence
    strictly separated."""
    if isinstance(events, str):
        events = load_events(events)
    events = list(events or ())

    if isinstance(telemetry, str):
        telemetry_rows = load_telemetry(telemetry)
    else:
        telemetry_rows = list(telemetry or ())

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
        st = by_bp.setdefault(bp, {
            "picked": 0, "tweaked": 0, "rejected": 0, "hand_cut": 0, "draft_accepted": 0,
            "weight_sum": 0.0, "audience_signals": [], "hold_3s": [], "avg_watch": [], "shares": [],
        })
        st[v] += 1
        if sk == "hand-cut":
            st["hand_cut"] += 1
            # Hand-finished pieces carry 1.5x signal over machine-draft acceptance
            st["weight_sum"] += 1.5 * VERDICT_WEIGHTS[v]
        else:
            st["draft_accepted"] += 1
            st["weight_sum"] += VERDICT_WEIGHTS[v]
        tel = _clean_telemetry(ev.get("telemetry"))
        if tel:
            sig = _audience_signal(tel)
            if sig is not None:
                st["audience_signals"].append(sig)
                # Published audience retention/share outcomes carry 1.25x real-world weight
                st["weight_sum"] += 1.25 * sig
            if _num(tel.get("hold_3s_pct")):
                st["hold_3s"].append(float(tel["hold_3s_pct"]))
            if _num(tel.get("avg_watch_pct")):
                st["avg_watch"].append(float(tel["avg_watch_pct"]))
            if _num(tel.get("shares_per_1k")):
                st["shares"].append(float(tel["shares_per_1k"]))

    # Fold publish-telemetry.jsonl rows that name a blueprint_id into that blueprint's signal.
    for row in telemetry_rows:
        bp = row.get("blueprint_id")
        if not bp or row.get("verdict") in VERDICTS:
            continue  # verdict rows already handled in `events` when loaded from the same ledger
        sig = telemetry_to_audience_signal(row)
        if sig is None:
            continue
        st = by_bp.setdefault(bp, {
            "picked": 0, "tweaked": 0, "rejected": 0, "hand_cut": 0, "draft_accepted": 0,
            "weight_sum": 0.0, "audience_signals": [], "hold_3s": [], "avg_watch": [], "shares": [],
        })
        st["audience_signals"].append(sig)
        st["weight_sum"] += 1.25 * sig
        m = row.get("metrics") or {}
        if _num(m.get("hold_3s_pct")):
            st["hold_3s"].append(float(m["hold_3s_pct"]))
        if _num(m.get("avg_watch_pct")):
            st["avg_watch"].append(float(m["avg_watch_pct"]))
        if _num(m.get("shares_per_1k")):
            st["shares"].append(float(m["shares_per_1k"]))

    bp_stats = {}
    bp_bias = {}
    for bp, st in sorted(by_bp.items()):
        n = st["picked"] + st["tweaked"] + st["rejected"]
        aud_n = len(st["audience_signals"])
        # Smoothed score in [-1, 1] scaled to [-MAX_BIAS, +MAX_BIAS]
        eff = st["hand_cut"] * 1.5 + st["draft_accepted"] + aud_n * 1.25
        bias = MAX_BIAS * (st["weight_sum"] / (eff + PRIOR_SAMPLES)) if (n > 0 or aud_n > 0) else 0.0
        bias = round(max(-MAX_BIAS, min(MAX_BIAS, bias)), 2)
        bp_bias[bp] = bias
        row = {
            "picked": st["picked"],
            "tweaked": st["tweaked"],
            "rejected": st["rejected"],
            "total": n,
            "accept_rate": round((st["picked"] + 0.5 * st["tweaked"]) / n, 3) if n else 0.0,
            "hand_cut": st["hand_cut"],
            "draft_accepted": st["draft_accepted"],
            "bias": bias,
        }
        if aud_n:
            row["audience"] = {
                "posts": aud_n,
                "signal": round(sum(st["audience_signals"]) / aud_n, 3),
                **({"avg_hold_3s_pct": round(sum(st["hold_3s"]) / len(st["hold_3s"]), 1)} if st["hold_3s"] else {}),
                **({"avg_watch_pct": round(sum(st["avg_watch"]) / len(st["avg_watch"]), 1)} if st["avg_watch"] else {}),
                **({"avg_shares_per_1k": round(sum(st["shares"]) / len(st["shares"]), 1)} if st["shares"] else {}),
            }
        bp_stats[bp] = row

    hand_slots = _extract_slot_s(hand_profile)
    draft_slots = _extract_slot_s(draft_profile)
    cal = {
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
    if telemetry_rows:
        cal["publish_telemetry"] = _summarize_publish_telemetry(telemetry_rows)
    return cal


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
