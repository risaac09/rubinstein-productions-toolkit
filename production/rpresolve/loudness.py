"""
rpresolve.loudness: shared stdlib-only helpers for true-peak-safe limiting
and two-pass linear EBU R128 / ITU-R BS.1770 loudness normalization.

Why this exists:
- FFmpeg's `alimiter` defaults to `level=enabled`, which applies automatic
  makeup gain of `1 / limit` (for example, +1.94 dB at `limit=0.80`), raising
  quiet passages and defeating a ceiling-only safety limiter. It also inspects
  sample peaks unless oversampled. `true_peak_limiter_filter()` wraps
  `alimiter=limit=...:level=disabled` in 4x oversampling (`aresample`),
  matching `rpresolve.mixbuild`'s limiter stage.
- Single-pass FFmpeg `loudnorm` runs in dynamic mode (variable gain riding /
  compression). Two-pass linear `loudnorm` measures the audio first, passes
  the measured stats with `linear=true`, and resamples back to 48 kHz
  (because `loudnorm` outputs 192 kHz internally). When linear gain would
  exceed the true-peak ceiling or input LRA already exceeds target LRA,
  FFmpeg falls back to dynamic mode; `will_linear_fallback()` and
  `is_dynamic_fallback()` make that fallback explicit so callers can warn.
"""

import json
import math
import os
import re
import shutil
import subprocess

DEFAULT_LUFS = -16.0
DEFAULT_TP = -1.5
DEFAULT_LRA = 11.0
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_OVERSAMPLE = 4
DEFAULT_TIMEOUT_S = 600

LOUDNORM_KEYS = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")


class LoudnessError(Exception):
    """Raised when loudness arguments, measurement, or filter construction fail."""


def _ffmpeg_bin(ffmpeg=None):
    return ffmpeg or os.environ.get("RPRESOLVE_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"


def _finite_number(value, name, lo=None, hi=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LoudnessError(f"{name} must be a number, got {value!r}")
    val = float(value)
    if not math.isfinite(val):
        raise LoudnessError(f"{name} must be finite, got {value!r}")
    if lo is not None and val < lo:
        raise LoudnessError(f"{name} {val:g} is below minimum {lo:g}")
    if hi is not None and val > hi:
        raise LoudnessError(f"{name} {val:g} is above maximum {hi:g}")
    return val


def _parse_measured_float(measured, key):
    raw = measured.get(key) if isinstance(measured, dict) else None
    if raw is None or isinstance(raw, bool):
        raise LoudnessError(f"loudnorm measurement missing {key!r}")
    text = str(raw).strip().lower()
    if text in ("-inf", "inf", "+inf", "nan", ""):
        raise LoudnessError(f"loudnorm read {key}={raw}: the signal is silent or unreadable")
    try:
        val = float(text)
    except ValueError as exc:
        raise LoudnessError(f"loudnorm read non-numeric {key}={raw!r}") from exc
    if not math.isfinite(val):
        raise LoudnessError(f"loudnorm read non-finite {key}={raw!r}")
    return val


def db_to_linear(db):
    """Convert decibels to linear amplitude."""
    return 10.0 ** (_finite_number(db, "db") / 20.0)


def true_peak_limiter_filter(ceiling_db=DEFAULT_TP, sample_rate=DEFAULT_SAMPLE_RATE,
                             attack_ms=None, release_ms=None, oversample=DEFAULT_OVERSAMPLE):
    """Return a 4x-oversampled FFmpeg `alimiter` filter string with auto-gain disabled.

    Example (default -1.5 dBTP at 48 kHz):
        aresample=192000,alimiter=limit=0.841395:level=disabled,aresample=48000
    """
    ceil = _finite_number(ceiling_db, "ceiling_db", -24.0, 0.0)
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
        raise LoudnessError(f"sample_rate must be a positive int, got {sample_rate!r}")
    if isinstance(oversample, bool) or not isinstance(oversample, int) or oversample < 1:
        raise LoudnessError(f"oversample must be an int >= 1, got {oversample!r}")
    lin = db_to_linear(ceil)
    parts = [f"limit={lin:.6f}", "level=disabled"]
    if attack_ms is not None:
        atk = _finite_number(attack_ms, "attack_ms", 0.1, 80.0)
        parts.append(f"attack={atk:g}")
    if release_ms is not None:
        rel = _finite_number(release_ms, "release_ms", 1.0, 8000.0)
        parts.append(f"release={rel:g}")
    lim = "alimiter=" + ":".join(parts)
    if oversample == 1:
        return f"{lim},aresample={sample_rate}"
    return f"aresample={sample_rate * oversample},{lim},aresample={sample_rate}"


def validate_loudnorm_targets(target_i=DEFAULT_LUFS, target_tp=DEFAULT_TP, target_lra=DEFAULT_LRA):
    """Validate loudnorm target I (LUFS), TP (dBTP), and LRA (LU)."""
    i_val = _finite_number(target_i, "target_i", -70.0, -5.0)
    tp_val = _finite_number(target_tp, "target_tp", -9.0, 0.0)
    lra_val = _finite_number(target_lra, "target_lra", 1.0, 50.0)
    return i_val, tp_val, lra_val


def loudnorm_pass1_filter(target_i=DEFAULT_LUFS, target_tp=DEFAULT_TP, target_lra=DEFAULT_LRA):
    """Return the pass-1 FFmpeg loudnorm measurement filter string."""
    i_val, tp_val, lra_val = validate_loudnorm_targets(target_i, target_tp, target_lra)
    return f"loudnorm=I={i_val:g}:TP={tp_val:g}:LRA={lra_val:g}:print_format=json"


def parse_loudnorm_json(stderr):
    """Extract and parse the final FFmpeg loudnorm JSON block from stderr."""
    if not isinstance(stderr, str):
        raise LoudnessError("loudnorm stderr must be a string")
    matches = list(re.finditer(r"\{[^{}]*\}", stderr))
    for match in reversed(matches):
        try:
            doc = json.loads(match.group(0))
        except ValueError:
            continue
        if isinstance(doc, dict) and "input_i" in doc:
            return doc
    raise LoudnessError("loudnorm JSON summary not found in ffmpeg stderr")


def validate_measured(measured):
    """Verify a pass-1 loudnorm dict contains finite numeric values for all required keys."""
    if not isinstance(measured, dict):
        raise LoudnessError(f"measured must be a dict, got {type(measured).__name__}")
    return {k: _parse_measured_float(measured, k) for k in LOUDNORM_KEYS}


def will_linear_fallback(measured, target_i=DEFAULT_LUFS, target_tp=DEFAULT_TP,
                         target_lra=DEFAULT_LRA):
    """Return (will_fallback, reason) predicting whether pass-2 linear loudnorm will fall back
    to dynamic mode because linear gain would exceed target_tp or input_lra exceeds target_lra."""
    i_val, tp_val, lra_val = validate_loudnorm_targets(target_i, target_tp, target_lra)
    stats = validate_measured(measured)
    gain = i_val - stats["input_i"]
    projected_tp = stats["input_tp"] + gain
    reasons = []
    if projected_tp > tp_val + 1e-6:
        reasons.append(
            f"linear gain {gain:+.2f} dB would push true peak to {projected_tp:.2f} dBTP "
            f"(above ceiling {tp_val:g} dBTP)"
        )
    if stats["input_lra"] > lra_val + 1e-6:
        reasons.append(
            f"input LRA {stats['input_lra']:.2f} LU exceeds target LRA {lra_val:g} LU"
        )
    if reasons:
        return True, "; ".join(reasons)
    return False, None


def is_dynamic_fallback(pass2_doc):
    """Return True when a parsed pass-2 loudnorm JSON block reports non-linear (dynamic) mode."""
    if not isinstance(pass2_doc, dict):
        return False
    norm_type = str(pass2_doc.get("normalization_type") or "").strip().lower()
    return bool(norm_type) and norm_type != "linear"


def measure_loudnorm(src, target_i=DEFAULT_LUFS, target_tp=DEFAULT_TP, target_lra=DEFAULT_LRA,
                     start=None, end=None, duration=None, ffmpeg=None, timeout=DEFAULT_TIMEOUT_S):
    """Run pass-1 loudnorm measurement on `src` (or a slice [start, end] / duration) and return
    the validated JSON dict from FFmpeg."""
    ln = loudnorm_pass1_filter(target_i, target_tp, target_lra)
    cmd = [_ffmpeg_bin(ffmpeg), "-hide_banner", "-nostdin", "-nostats"]
    if start is not None:
        cmd += ["-ss", f"{float(start):.3f}"]
    if end is not None:
        cmd += ["-to", f"{float(end):.3f}"]
    cmd += ["-i", src]
    if duration is not None:
        cmd += ["-t", f"{float(duration):.3f}"]
    cmd += ["-vn", "-af", ln, "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise LoudnessError(f"loudnorm pass 1 timed out after {timeout} s") from exc
    except OSError as exc:
        raise LoudnessError(f"loudnorm pass 1 failed to launch ffmpeg: {exc}") from exc
    if proc.returncode != 0:
        raise LoudnessError(f"loudnorm pass 1 failed: {proc.stderr.strip()[-300:]}")
    doc = parse_loudnorm_json(proc.stderr)
    validate_measured(doc)
    return doc


def two_pass_loudnorm_filter(measured, target_i=DEFAULT_LUFS, target_tp=DEFAULT_TP,
                             target_lra=DEFAULT_LRA, sample_rate=DEFAULT_SAMPLE_RATE,
                             print_format=None):
    """Build the pass-2 linear loudnorm filter string with explicit 48 kHz (or `sample_rate`)
    resampling after loudnorm's internal 192 kHz processing."""
    i_val, tp_val, lra_val = validate_loudnorm_targets(target_i, target_tp, target_lra)
    validate_measured(measured)
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
        raise LoudnessError(f"sample_rate must be a positive int, got {sample_rate!r}")
    parts = [
        f"I={i_val:g}",
        f"TP={tp_val:g}",
        f"LRA={lra_val:g}",
        f"measured_I={measured['input_i']}",
        f"measured_TP={measured['input_tp']}",
        f"measured_LRA={measured['input_lra']}",
        f"measured_thresh={measured['input_thresh']}",
        f"offset={measured['target_offset']}",
        "linear=true",
    ]
    if print_format:
        parts.append(f"print_format={print_format}")
    return f"loudnorm={':'.join(parts)},aresample={sample_rate}"
