"""
telemetry: manual-first bilingual post-publish audience telemetry ledger.

Logs Day-7 and Day-28 Royal Metrics for YouTube, Instagram Trial Reels and
Substack alongside a mandatory Nomadic Resonance block (`substantive_replies`,
`dm_conversations`, `resonance_quote`, `inquiries`) into
`publish-telemetry.jsonl`, and summarizes the ledger for `decon_taste`.

Standard library only; offline (never connects to Resolve). Output defaults to
refusing any git working tree; `--allow-private-ledger` permits lightweight
`.jsonl` (or `.json` for `--taste-out`) in a private git-synced review folder
while still refusing this public repository and any media or transcript file.
"""

import json
import math
import os
import re
import sys
from datetime import datetime, timezone

from rpresolve import cli

NAME = "telemetry"
HELP = "Log and summarize bilingual post-publish telemetry (Royal Metrics + Nomadic Resonance)"

PLATFORMS = ("youtube", "instagram_trial_reel", "substack")
WINDOWS = ("day7", "day28")
LANGUAGES = ("en", "es", "bilingual")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PIECE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")

MEDIA_AND_TRANSCRIPT_SUFFIXES = (
    ".mov", ".mp4", ".m4v", ".mkv", ".braw", ".r3d", ".mxf", ".avi",
    ".wav", ".aif", ".aiff", ".mp3", ".m4a", ".flac", ".aac",
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".heic", ".dng",
    ".srt", ".vtt", ".ttml", ".scc", ".ass",
    ".raw.json", ".words.json", ".kinds.json",
)
TRANSCRIPT_PATTERNS = (
    re.compile(r"\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}"),
    re.compile(r"WEBVTT", re.I),
)


class TelemetryError(ValueError):
    """A validation or safety refusal for the telemetry ledger."""


def _is_finite(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _check_ledger_path(path, allow_private_ledger=False, expected_ext=".jsonl"):
    """Validate an output path for telemetry or calibration JSON.
    Refuses media/transcript paths always, refuses this public repository always,
    and refuses any other git working tree unless allow_private_ledger is True."""
    from rpresolve import paths
    if not path or not str(path).strip():
        raise TelemetryError("ledger path is required (pass --log or configure telemetry_log)")
    p = os.path.abspath(os.path.expanduser(str(path)))
    low = p.lower()
    for bad_ext in MEDIA_AND_TRANSCRIPT_SUFFIXES:
        if low.endswith(bad_ext):
            raise TelemetryError(f"refused media or transcript path: {p}")
    if allow_private_ledger and not low.endswith(expected_ext):
        raise TelemetryError(f"--allow-private-ledger permits only {expected_ext} files (got {p})")
    problem = paths.out_problem(p, any_git_tree=not allow_private_ledger)
    if problem:
        raise TelemetryError(problem)
    return p


def _resolve_log_path(explicit_path):
    """Return explicit path, else telemetry_log from $RP_PIPELINE_CONFIG, else None."""
    if explicit_path:
        return os.path.abspath(os.path.expanduser(explicit_path))
    cfg_path = os.environ.get("RP_PIPELINE_CONFIG", "").strip()
    if not cfg_path:
        return None
    try:
        with open(os.path.expanduser(cfg_path), encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except (OSError, ValueError):
        return None
    cand = cfg.get("telemetry_log") or (cfg.get("footage_index") or {}).get("telemetry_log")
    return os.path.abspath(os.path.expanduser(cand)) if cand else None


def _clean_text(value, field, max_len, required=False):
    if value is None:
        if required:
            raise TelemetryError(f"{field} is required")
        return None
    text = " ".join(str(value).splitlines()).strip()
    if required and not text:
        raise TelemetryError(f"{field} must be non-empty")
    if len(text) > max_len:
        raise TelemetryError(f"{field} exceeds {max_len} characters (transcripts are not allowed in the ledger)")
    for pat in TRANSCRIPT_PATTERNS:
        if pat.search(text):
            raise TelemetryError(f"{field} looks like transcript text, which is refused in the ledger")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise TelemetryError(f"{field} is not valid UTF-8")
    return text


def _nonneg_int(value, field, required=False):
    if value is None:
        if required:
            raise TelemetryError(f"{field} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TelemetryError(f"{field} must be a non-negative integer (got {value!r})")
    return value


def _bounded_num(value, field, lo=0.0, hi=None):
    if value is None:
        return None
    if not _is_finite(value) or float(value) < lo or (hi is not None and float(value) > hi):
        bound = f"{lo}..{hi}" if hi is not None else f">= {lo}"
        raise TelemetryError(f"{field} must be {bound} (got {value!r})")
    return round(float(value), 2)


def log_record(log_path, piece, platform, window, lang="en",
               substantive_replies=None, dm_conversations=None,
               resonance_quote=None, inquiries=None,
               metrics=None, published_at=None, blueprint_id=None,
               notes=None, allow_private_ledger=False):
    """Validate and append one bilingual telemetry row to publish-telemetry.jsonl."""
    target = _check_ledger_path(log_path, allow_private_ledger=allow_private_ledger, expected_ext=".jsonl")
    if not PIECE_RE.fullmatch(str(piece or "")):
        raise TelemetryError(f"piece {piece!r} must be a slug (letters, digits, '.', '_' or '-')")
    if platform not in PLATFORMS:
        raise TelemetryError(f"platform {platform!r} must be one of {', '.join(PLATFORMS)}")
    if window not in WINDOWS:
        raise TelemetryError(f"window {window!r} must be one of {', '.join(WINDOWS)}")
    if lang not in LANGUAGES:
        raise TelemetryError(f"lang {lang!r} must be one of {', '.join(LANGUAGES)}")
    if published_at is not None and not DATE_RE.fullmatch(str(published_at)):
        raise TelemetryError(f"published_at {published_at!r} must be YYYY-MM-DD")

    # Mandatory Nomadic Resonance block
    nomadic = {
        "substantive_replies": _nonneg_int(substantive_replies, "substantive_replies", required=True),
        "dm_conversations": _nonneg_int(dm_conversations, "dm_conversations", required=True),
        "resonance_quote": _clean_text(resonance_quote, "resonance_quote", 280, required=True),
        "inquiries": _nonneg_int(inquiries, "inquiries", required=True),
    }

    raw_metrics = dict(metrics or {})
    clean_metrics = {}
    int_fields = ("views", "returning_viewers", "new_viewers", "free_subs_gained", "paid_conversions")
    pct_100 = ("ctr_pct", "hold_3s_pct", "non_follower_reach_pct", "open_rate_pct", "click_rate_pct", "reply_rate_pct")
    pct_500 = ("avd_pct", "avg_watch_pct")
    nonneg_floats = ("avd_seconds", "shares_per_1k", "saves_per_1k")

    for k in int_fields:
        v = _nonneg_int(raw_metrics.get(k), k)
        if v is not None:
            clean_metrics[k] = v
    for k in pct_100:
        v = _bounded_num(raw_metrics.get(k), k, 0.0, 100.0)
        if v is not None:
            clean_metrics[k] = v
    for k in pct_500:
        v = _bounded_num(raw_metrics.get(k), k, 0.0, 500.0)
        if v is not None:
            clean_metrics[k] = v
    for k in nonneg_floats:
        v = _bounded_num(raw_metrics.get(k), k, 0.0, None)
        if v is not None:
            clean_metrics[k] = v
    if raw_metrics.get("trial_promoted") is not None:
        clean_metrics["trial_promoted"] = bool(raw_metrics["trial_promoted"])

    rec = {
        "record_type": "publish_telemetry",
        "schema_version": 1,
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "piece": piece,
        "platform": platform,
        "window": window,
        "lang": lang,
        "metrics": clean_metrics,
        "nomadic_resonance": nomadic,
    }
    if published_at:
        rec["published_at"] = published_at
    if blueprint_id:
        rec["blueprint_id"] = _clean_text(blueprint_id, "blueprint_id", 80, required=True)
    cleaned_notes = _clean_text(notes, "notes", 240, required=False)
    if cleaned_notes:
        rec["notes"] = cleaned_notes

    payload = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd = os.open(target, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        lead = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""
        os.write(fd, lead + payload)
    finally:
        os.close(fd)
    return rec


def summarize(log_path, platform=None, lang=None, window=None, events_path=None):
    """Read publish-telemetry.jsonl, aggregate bilingual Royal Metrics and Nomadic Resonance,
    and build a decon_taste calibration preview."""
    from rpresolve import decon_taste
    rows = decon_taste.load_telemetry(log_path)
    filtered = []
    for r in rows:
        plat = r.get("platform") or (r.get("telemetry") or {}).get("platform")
        if platform and plat != platform:
            continue
        if lang and r.get("lang") != lang:
            continue
        if window and r.get("window") != window:
            continue
        filtered.append(r)

    pieces = sorted({r["piece"] for r in filtered if r.get("piece")})
    by_platform = {}
    by_lang = {}
    by_window = {}
    metric_sums = {}
    metric_counts = {}
    replies = dms = inquiries = 0
    quotes = []

    for r in filtered:
        plat = r.get("platform") or (r.get("telemetry") or {}).get("platform") or "unknown"
        by_platform[plat] = by_platform.get(plat, 0) + 1
        lg = r.get("lang") or "unspecified"
        by_lang[lg] = by_lang.get(lg, 0) + 1
        win = r.get("window") or "unspecified"
        by_window[win] = by_window.get(win, 0) + 1

        m = r.get("metrics") if isinstance(r.get("metrics"), dict) else (r.get("telemetry") or {})
        for k, v in m.items():
            if _is_finite(v):
                key = f"{plat}.{k}"
                metric_sums[key] = metric_sums.get(key, 0.0) + float(v)
                metric_counts[key] = metric_counts.get(key, 0) + 1

        nr = r.get("nomadic_resonance")
        if isinstance(nr, dict):
            replies += int(nr.get("substantive_replies") or 0)
            dms += int(nr.get("dm_conversations") or 0)
            inquiries += int(nr.get("inquiries") or 0)
            if nr.get("resonance_quote"):
                quotes.append({
                    "piece": r.get("piece"),
                    "platform": plat,
                    "lang": lg,
                    "window": win,
                    "quote": nr["resonance_quote"],
                })

    metric_avgs = {k: round(metric_sums[k] / metric_counts[k], 2) for k in sorted(metric_sums)}
    cal = decon_taste.build_calibration(events=events_path, telemetry=filtered)
    return {
        "records": len(filtered),
        "pieces": pieces,
        "by_platform": by_platform,
        "by_lang": by_lang,
        "by_window": by_window,
        "metric_averages": metric_avgs,
        "nomadic_resonance": {
            "substantive_replies": replies,
            "dm_conversations": dms,
            "inquiries": inquiries,
            "quotes": quotes[-10:],
        },
        "calibration": cal,
    }


def format_summary(report):
    lines = [
        f"telemetry summary: {report['records']} record(s) across {len(report['pieces'])} piece(s)",
    ]
    if report["by_platform"]:
        lines.append("  platforms: " + ", ".join(f"{k}={v}" for k, v in sorted(report["by_platform"].items())))
    if report["by_lang"]:
        lines.append("  languages: " + ", ".join(f"{k}={v}" for k, v in sorted(report["by_lang"].items())))
    if report["by_window"]:
        lines.append("  windows: " + ", ".join(f"{k}={v}" for k, v in sorted(report["by_window"].items())))
    nr = report["nomadic_resonance"]
    lines.append(
        f"  nomadic resonance: replies={nr['substantive_replies']}, "
        f"dms={nr['dm_conversations']}, inquiries={nr['inquiries']}"
    )
    if report["metric_averages"]:
        bits = ", ".join(f"{k}={v}" for k, v in report["metric_averages"].items())
        lines.append(f"  royal metrics avg: {bits}")
    pt = (report.get("calibration") or {}).get("publish_telemetry") or {}
    if pt.get("avg_signal") is not None:
        lines.append(f"  decon_taste avg audience signal: {pt['avg_signal']:+.3f}")
    for q in nr["quotes"][-3:]:
        lines.append(f"  quote [{q['piece']}/{q['platform']}/{q['lang']}]: {q['quote']}")
    return "\n".join(lines) + "\n"


def add_arguments(p):
    sub = p.add_subparsers(dest="action", required=True)

    pl = sub.add_parser("log", help="Append one Day-7 or Day-28 Royal Metrics + Nomadic Resonance record")
    pl.add_argument("--log", "--out", dest="log",
                    help="Path to publish-telemetry.jsonl (defaults to telemetry_log in $RP_PIPELINE_CONFIG)")
    pl.add_argument("--allow-private-ledger", action="store_true",
                    help="Allow appending .jsonl inside a private git-synced review folder (still refuses this repo and media/transcripts)")
    pl.add_argument("--piece", required=True, help="Piece slug or identifier (e.g. ep014-craft)")
    pl.add_argument("--platform", required=True, choices=PLATFORMS)
    pl.add_argument("--window", required=True, choices=WINDOWS)
    pl.add_argument("--lang", default="en", choices=LANGUAGES)
    pl.add_argument("--published-at", help="Publication date YYYY-MM-DD")
    pl.add_argument("--blueprint-id", help="Optional blueprint or method id for decon_taste calibration")
    pl.add_argument("--notes", help="Optional short note (max 240 chars)")

    # Royal Metrics (shared + per-platform)
    pl.add_argument("--views", type=int)
    pl.add_argument("--shares-per-1k", type=float)
    pl.add_argument("--saves-per-1k", type=float)
    pl.add_argument("--avd-pct", type=float, help="YouTube average view duration percent")
    pl.add_argument("--avd-seconds", type=float, help="YouTube average view duration seconds")
    pl.add_argument("--ctr-pct", type=float, help="YouTube click-through rate percent")
    pl.add_argument("--returning-viewers", type=int)
    pl.add_argument("--new-viewers", type=int)
    pl.add_argument("--hold-3s-pct", type=float, help="Instagram Trial Reel 3-second hook hold percent")
    pl.add_argument("--avg-watch-pct", type=float, help="Instagram Trial Reel average watch percent")
    pl.add_argument("--non-follower-reach-pct", type=float, help="Instagram non-follower reach percent")
    pl.add_argument("--trial-promoted", choices=("yes", "no"), help="Whether the trial reel promoted to main feed")
    pl.add_argument("--open-rate-pct", type=float, help="Substack open rate percent")
    pl.add_argument("--click-rate-pct", type=float, help="Substack click rate percent")
    pl.add_argument("--reply-rate-pct", type=float, help="Substack reply rate percent")
    pl.add_argument("--free-subs-gained", type=int, help="Substack free subscribers gained")
    pl.add_argument("--paid-conversions", type=int, help="Substack paid conversions")

    # Mandatory Nomadic Resonance block
    pl.add_argument("--substantive-replies", type=int, required=True,
                    help="Count of substantive replies or comments (mandatory)")
    pl.add_argument("--dm-conversations", type=int, required=True,
                    help="Count of DM or email conversations sparked (mandatory)")
    pl.add_argument("--resonance-quote", required=True,
                    help="Verbatim short reader/viewer resonance quote, max 280 chars (mandatory)")
    pl.add_argument("--inquiries", type=int, required=True,
                    help="Count of inbound work or collaboration inquiries (mandatory)")

    ps = sub.add_parser("summary", help="Summarize publish-telemetry.jsonl and feed decon_taste")
    ps.add_argument("--log", help="Path to publish-telemetry.jsonl (defaults to telemetry_log in $RP_PIPELINE_CONFIG)")
    ps.add_argument("--events", help="Optional decon_taste blueprint events JSONL to combine")
    ps.add_argument("--platform", choices=PLATFORMS)
    ps.add_argument("--lang", choices=LANGUAGES)
    ps.add_argument("--window", choices=WINDOWS)
    ps.add_argument("--json", action="store_true", help="Print JSON summary")
    ps.add_argument("--taste-out", help="Optional output path for decon_taste calibration JSON")
    ps.add_argument("--allow-private-ledger", action="store_true",
                    help="Allow writing --taste-out JSON inside a private git-synced review folder")


def run(args):
    from rpresolve import paths
    log_path = _resolve_log_path(args.log)
    if args.action == "log":
        metrics = {
            "views": args.views,
            "shares_per_1k": args.shares_per_1k,
            "saves_per_1k": args.saves_per_1k,
            "avd_pct": args.avd_pct,
            "avd_seconds": args.avd_seconds,
            "ctr_pct": args.ctr_pct,
            "returning_viewers": args.returning_viewers,
            "new_viewers": args.new_viewers,
            "hold_3s_pct": args.hold_3s_pct,
            "avg_watch_pct": args.avg_watch_pct,
            "non_follower_reach_pct": args.non_follower_reach_pct,
            "trial_promoted": (None if args.trial_promoted is None else args.trial_promoted == "yes"),
            "open_rate_pct": args.open_rate_pct,
            "click_rate_pct": args.click_rate_pct,
            "reply_rate_pct": args.reply_rate_pct,
            "free_subs_gained": args.free_subs_gained,
            "paid_conversions": args.paid_conversions,
        }
        try:
            rec = log_record(
                log_path, args.piece, args.platform, args.window, lang=args.lang,
                substantive_replies=args.substantive_replies,
                dm_conversations=args.dm_conversations,
                resonance_quote=args.resonance_quote,
                inquiries=args.inquiries,
                metrics=metrics,
                published_at=args.published_at,
                blueprint_id=args.blueprint_id,
                notes=args.notes,
                allow_private_ledger=args.allow_private_ledger,
            )
        except (TelemetryError, paths.OutputRefused, OSError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        print(json.dumps(rec, ensure_ascii=False))
        return 0

    if args.action == "summary":
        if not log_path:
            print("ERROR: --log is required (or set telemetry_log in $RP_PIPELINE_CONFIG)", file=sys.stderr)
            return 2
        try:
            report = summarize(log_path, platform=args.platform, lang=args.lang,
                               window=args.window, events_path=args.events)
            if args.taste_out:
                out_path = _check_ledger_path(args.taste_out, allow_private_ledger=args.allow_private_ledger,
                                              expected_ext=".json")
                paths.write_private(out_path, json.dumps(report["calibration"], indent=2, ensure_ascii=False) + "\n",
                                    any_git_tree=not args.allow_private_ledger)
        except (TelemetryError, paths.OutputRefused, ValueError, OSError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(format_summary(report), end="")
        return 0

    print(f"ERROR: unknown action {args.action!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    cli.script(__name__)
