"""
rpresolve.sfx: effect sounds under the edit, one per transition, and a small set made here
with ffmpeg so a draft needs no library (edit-methods.md, "Overlays and effect sounds").

A manifest's `sfx` is a list of {path, frame}: an absolute audio file and the timeline frame
it starts on (0 is the first frame of the first span). The file plays at its own level. The
draft farm mixes them over the draft's sound. assemble_timeline lists them under not_built
until a live run in Resolve proves the placement.

    python3 -m rpresolve.sfx make OUT_DIR

writes whoosh.wav, hit.wav, click.wav and riser.wav (48 kHz stereo) and prints each one's
`peak_s`, the second the sound lands. To put a sound's landing on a cut at frame C, start it
at C - round(peak_s * fps). They are generated (filtered noise, a falling sine, a chirp), so
nothing is licensed and any of them can be swapped for a recorded one with the same name.
"""

import argparse
import json
import math
import os
import subprocess
import sys

# kind: (seconds, ffmpeg lavfi source, peak_s)
KINDS = {
    "whoosh": (0.5, "anoisesrc=d=0.5:c=pink:r=48000:a=0.8,highpass=f=300,lowpass=f=3500,"
                    "afade=t=in:d=0.32:curve=exp,afade=t=out:st=0.32:d=0.18:curve=exp", 0.32),
    "hit": (0.6, "aevalsrc='0.9*sin(2*PI*(70*t-30*t*t))*exp(-6*t)"
                 "+0.25*(2*random(0)-1)*exp(-60*t)':d=0.6:s=48000", 0.0),
    "click": (0.06, "aevalsrc='0.7*(2*random(0)-1)*exp(-120*t)':d=0.06:s=48000,highpass=f=1500", 0.0),
    "riser": (0.6, "aevalsrc='0.35*sin(2*PI*(300*t+900*t*t))*pow(t/0.6,2)"
                   "+0.15*(2*random(0)-1)*pow(t/0.6,3)':d=0.6:s=48000", 0.6),
}
KEYS = ("path", "frame", "gain_db")
GAIN_DB_RANGE = (-60.0, 24.0)


class SfxError(Exception):
    pass


def gain_db_of(entry):
    """Return the validated gain_db float for an sfx entry (defaults to 0.0)."""
    g = entry.get("gain_db")
    return 0.0 if g is None else float(g)


def entries(m, total=None):
    """The manifest's sfx, checked: [] when it has none. Each entry carries {path, frame}
    and optional gain_db (default 0.0). total, the draft's frame count, also refuses a sound
    that starts after the end."""
    items = m.get("sfx") or []
    if not isinstance(items, list):
        raise SfxError("sfx is a list of {path, frame} (with optional gain_db)")
    for i, s in enumerate(items, 1):
        if not isinstance(s, dict) or set(s) - set(KEYS):
            raise SfxError(f"sfx {i}: only {', '.join(KEYS)}")
        if not (isinstance(s.get("path"), str) and os.path.isabs(s["path"])):
            raise SfxError(f"sfx {i}: path must be an absolute audio file path")
        if not os.path.isfile(s["path"]):
            raise SfxError(f"sfx {i}: {s['path']} not found")
        f = s.get("frame")
        if not (isinstance(f, int) and not isinstance(f, bool) and f >= 0):
            raise SfxError(f"sfx {i}: frame is a whole number from 0")
        if total is not None and f >= total:
            raise SfxError(f"sfx {i}: frame {f} is past the edit's {total} frames")
        if "gain_db" in s and s["gain_db"] is not None:
            g = s["gain_db"]
            if isinstance(g, bool) or not isinstance(g, (int, float)) or not math.isfinite(g):
                raise SfxError(f"sfx {i}: gain_db must be a finite number")
            if not (GAIN_DB_RANGE[0] <= float(g) <= GAIN_DB_RANGE[1]):
                raise SfxError(
                    f"sfx {i}: gain_db {float(g):g} is outside {GAIN_DB_RANGE[0]:g} .. {GAIN_DB_RANGE[1]:g}"
                )
    return items


def make(out_dir):
    """Write the four 48 kHz stereo 24-bit WAV sounds into out_dir; returns {kind: {path, seconds, peak_s}}."""
    os.makedirs(out_dir, exist_ok=True)
    ffmpeg = os.environ.get("RPRESOLVE_FFMPEG") or "ffmpeg"
    out = {}
    for kind, (secs, src, peak) in KINDS.items():
        p = os.path.join(out_dir, kind + ".wav")
        r = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", src, "-t", f"{secs}",
                            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", p],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SfxError(f"{kind}: {r.stderr.strip()[-300:]}")
        out[kind] = {"path": p, "seconds": secs, "peak_s": peak}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m rpresolve.sfx", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    mk = sub.add_parser("make", help="write whoosh, hit, click and riser into OUT_DIR")
    mk.add_argument("out_dir")
    a = ap.parse_args(argv)
    try:
        print(json.dumps(make(a.out_dir), indent=1))
    except (SfxError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
