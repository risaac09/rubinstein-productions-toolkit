"""lutlab.curve: one guarded S-curve per shot, as control points and a .cube.

  ~/.venvs/rp-tools/bin/python -m lutlab curve SHOT [SHOT ...] --in SPACE [--work di] [--frames 5]
        [--cap 1.6] [--mode luma|rgb] [--size 33|65] [--out DIR] [--name NAME] [--overwrite]
        -> DIR/curve.json, DIR/curve.md, DIR/<shot>.curve.cube for every shot that takes a curve

The curve acts on the working space's code values (--work, DaVinci Intermediate by default), black and
display white fixed, pivot at the shot's median, slope k at the pivot. k is the largest of 1.00..cap in
steps of 0.05 that every sampled frame accepts under the guardrails below; k = 1.00 means leave the shot
alone, and no cube is written. Why these rules, and what they were tested on: ../lutlab-curve.md.

A monotonic curve with fixed ends has a mean slope of 1, so contrast is moved, never added: the curve
helps a shot only when its pixels sit where the slope is above 1. The guardrails measure that."""

import json
from pathlib import Path

import numpy as np

from . import balance, cube, guard, spaces

KS = np.round(np.arange(1.0, 1.601, 0.05), 2)
CAP = 1.6
SIZES = (33, 65)
PIVOT_RANGE = (0.08, 0.90)      # of black..white; a pivot at an end has no toe or shoulder left
BLACK_L, WHITE_L = 2.0, 98.0    # L* counted as crushed and as clipped
BAR_LINEAR = 1e-4               # a row or column that never rises above this is a letterbox bar, not picture
# guardrails, each against the same frame without the curve
MAX_CLIP_PTS = 1.0              # crushed + clipped pixels, percentage points added
MAX_ENTROPY_DROP = 0.02         # bits of the 256-bin L* histogram
MIN_PIXEL_SLOPE = 1.0           # mean curve slope over the frame's pixels
MIN_ZONE_CONTRAST = 0.85        # local contrast kept in the shadows (L* < 25) and highlights (L* > 75)
MAX_MEDIAN_SHIFT = 1.5          # L*
MAX_HUE_SHIFT = 3.0             # degrees of CIELAB hue, chroma-weighted


class Refused(ValueError):
    pass


def white(work):
    """Display white in the working space's code values (1.0 for a display space, 0.5138 for di)."""
    return float(spaces.from_lin709(np.ones(3), work)[0])


def scurve(t, p, k):
    """S-curve on 0..1: ends fixed, pivot p fixed, slope k at the pivot, monotonic."""
    t = np.clip(t, 0.0, 1.0)
    return np.where(t < p, p * (t / p) ** k, 1 - (1 - p) * ((1 - t) / (1 - p)) ** k)


def slope(t, p, k):
    t = np.clip(t, 1e-6, 1 - 1e-6)
    return np.where(t < p, k * (t / p) ** (k - 1), k * ((1 - t) / (1 - p)) ** (k - 1))


def _neutral_code(y, work):
    return spaces.from_lin709(np.repeat(np.asarray(y, np.float64)[..., None], 3, -1), work)[..., 0]


def apply(code, p, k, work, mode="rgb"):
    """Working-space code values through the curve. rgb: each channel, as a ganged curve does (adds
    chroma). luma: the luminance only, RGB ratios kept. Values above display white pass unchanged."""
    code = np.asarray(code, np.float64)
    wh = white(work)
    if mode == "rgb":
        return np.where(code <= wh, wh * scurve(code / wh, p, k), code)
    lin = spaces.to_lin709(code, work)
    y = spaces.luminance(lin)
    yc = _neutral_code(np.maximum(y, 0), work)
    y2 = spaces.to_lin709(np.repeat(np.where(yc <= wh, wh * scurve(yc / wh, p, k), yc)[..., None], 3, -1), work)[..., 0]
    # a colour with no positive luminance (outside Rec.709, as a wide-gamut lattice corner is) passes unchanged
    gain = np.where(y > 1e-4, y2 / np.maximum(y, 1e-4), 1.0)
    return spaces.from_lin709(lin * gain[..., None], work)


def table(p, k, work, mode="rgb", size=33):
    return np.clip(apply(cube.lattice(size), p, k, work, mode), 0.0, 1.0)


def points(p, k, work):
    """Control points for a hand-drawn curve (input, output in working code values): toe, pivot,
    shoulder, display white pinned, and one on the identity above white when the space has room there.
    An editor's spline through them is close to the curve, not equal to it; the cube is exact."""
    wh = white(work)
    ts = [0.4 * p, p, p + 0.6 * (1 - p), 1.0]
    pts = [[round(wh * t, 4), round(wh * float(scurve(np.array(t), p, k)), 4)] for t in ts]
    if wh < 0.99:
        pts.append([round((wh + 1) / 2, 4)] * 2)
    return pts


def active(lin):
    """The picture without letterbox or pillarbox bars; None for a black frame."""
    y = spaces.luminance(lin)
    rows, cols = np.where(y.max(1) > BAR_LINEAR)[0], np.where(y.max(0) > BAR_LINEAR)[0]
    if len(rows) < 16 or len(cols) < 16:
        return None
    lin = lin[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
    return lin if np.percentile(spaces.cielab(np.clip(lin, 0, 1))[..., 0], 99) > 8 else None


def _entropy(L):
    h = np.histogram(L, 256, (0, 100))[0] / L.size
    h = h[h > 0]
    return float(-(h * np.log2(h)).sum())


def _clipped(L):
    return 100 * float((L < BLACK_L).mean() + (L > WHITE_L).mean())


def measure(lin, out, pixel_slope):
    """What the curve did to one frame, in display terms (linear Rec.709 in and out, clipped to 0..1)."""
    a, b = spaces.cielab(np.clip(lin, 0, 1)), spaces.cielab(np.clip(out, 0, 1))
    La, Lb = a[..., 0], b[..., 0]
    ga, gb = np.hypot(*np.gradient(La)), np.hypot(*np.gradient(Lb))

    def zone(m):
        return float(gb[m].sum() / max(ga[m].sum(), 1e-9)) if m.mean() > 0.02 else None

    ca, cb = np.hypot(a[..., 1], a[..., 2]), np.hypot(b[..., 1], b[..., 2])
    dh = np.degrees(np.angle(np.exp(1j * (np.arctan2(b[..., 2], b[..., 1]) - np.arctan2(a[..., 2], a[..., 1])))))
    return {"rms_before": float(La.std()), "rms_after": float(Lb.std()),
            "median_shift": float(np.median(Lb) - np.median(La)),
            "clip_added": _clipped(Lb) - _clipped(La), "entropy_change": _entropy(Lb) - _entropy(La),
            "pixel_slope": float(np.mean(pixel_slope)),
            "shadow_contrast": zone(La < 25), "mid_contrast": zone((La >= 25) & (La <= 75)),
            "highlight_contrast": zone(La > 75),
            "chroma_pct": 100 * float(cb.mean() / max(ca.mean(), 1e-9) - 1),
            "hue_shift": float((np.abs(dh) * ca).sum() / max(ca.sum(), 1e-9))}


def failed(m):
    """Names of the guardrails this measurement breaks; empty when the curve is accepted."""
    checks = {"clip": m["clip_added"] <= MAX_CLIP_PTS,
              "entropy": m["entropy_change"] >= -MAX_ENTROPY_DROP,
              "slope": m["pixel_slope"] >= MIN_PIXEL_SLOPE,
              "shadows": m["shadow_contrast"] is None or m["shadow_contrast"] >= MIN_ZONE_CONTRAST,
              "highlights": m["highlight_contrast"] is None or m["highlight_contrast"] >= MIN_ZONE_CONTRAST,
              "median": abs(m["median_shift"]) <= MAX_MEDIAN_SHIFT,
              "hue": m["hue_shift"] <= MAX_HUE_SHIFT}
    return [name for name, passed in checks.items() if not passed]


def solve(frames, src, work="di", cap=CAP, mode="luma"):
    """frames: float RGB code values in src. -> {pivot, k, stopped_by, points, metrics} for the shot.
    One curve for the whole shot: pivot from all frames together, k the largest every frame accepts."""
    lins = [f for f in (active(spaces.to_lin709(np.asarray(c, np.float64), src)) for c in frames) if f is not None]
    if not lins:
        raise Refused("every sampled frame is black")
    wh = white(work)
    codes = [spaces.from_lin709(lin, work) for lin in lins]
    vs = [_neutral_code(np.maximum(spaces.luminance(lin), 0), work) / wh for lin in lins]
    if max(float(np.percentile(v, 99.9)) for v in vs) > 1.02:
        raise Refused("picture above display white in the working space: tone-map it first")
    p = float(np.clip(np.median(np.concatenate([v.ravel() for v in vs])), *PIVOT_RANGE))

    def run(k):
        return [measure(lin, spaces.to_lin709(apply(code, p, k, work, mode), work), slope(v, p, k))
                for lin, code, v in zip(lins, codes, vs)]

    k_ok, ms, stopped = 1.0, run(1.0), ["cap"]
    for k in KS[1:]:
        if k > cap + 1e-9:
            break
        trial = run(float(k))
        broken = sorted({name for m in trial for name in failed(m)})
        if broken:
            stopped = broken
            break
        k_ok, ms = float(k), trial
    keys = [key for key in ms[0] if all(m[key] is not None for m in ms)]
    return {"pivot": round(p * wh, 4), "k": k_ok, "stopped_by": stopped, "frames": len(lins),
            "points": points(p, k_ok, work) if k_ok > 1 else [],
            "metrics": {key: round(float(np.mean([m[key] for m in ms])), 3) for key in keys},
            "_p": p}


def table_md(rows):
    out = ["| Shot | Pivot | k | Stopped by | Mid contrast | RMS L* | Clip added | Median shift | Chroma | Hue | Points (in, out) |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if "refused" in r:
            out.append(f"| {r['shot']} | refused: {r['refused']} |" + " |" * 9)
            continue
        m = r["metrics"]
        pts = "; ".join(f"{x:.3f}, {y:.3f}" for x, y in r["points"]) or "leave the shot alone"
        out.append(f"| {r['shot']} | {r['pivot']:.3f} | {r['k']:.2f} | {', '.join(r['stopped_by'])} | "
                   f"{m.get('mid_contrast', float('nan')):.2f} | {m['rms_before']:.1f} to {m['rms_after']:.1f} | "
                   f"{m['clip_added']:+.2f} | {m['median_shift']:+.1f} | {m['chroma_pct']:+.0f}% | {m['hue_shift']:.1f} | {pts} |")
    return "\n".join(out) + "\n"


def write_outputs(rows, out, name, work, mode, size, overwrite=False):
    """curve.json, curve.md and <shot>.curve.cube for each shot with k above 1. FileExistsError, before
    anything is written, when one of them exists."""
    out = Path(out)
    doc = {"tool": "lutlab curve", "work": work, "mode": mode,
           "shots": [{k: v for k, v in r.items() if k != "_p"} for r in rows]}
    cubes = [r for r in rows if r.get("k", 1.0) > 1.0]
    names = ["curve.json", "curve.md"] + [f"{r['shot']}.curve.cube" for r in cubes]
    clash = [str(out / f) for f in names if (out / f).exists()]
    if clash and not overwrite:
        raise FileExistsError(", ".join(clash))
    files = [cube.write_text(str(out / "curve.json"), json.dumps(doc, indent=1) + "\n", overwrite),
             cube.write_text(str(out / "curve.md"), f"# {name}: curve ({work}, {mode})\n\n" + table_md(rows), overwrite)]
    for r in cubes:
        sm = r["shot"]
        files.append(cube.write_cube(str(out / f"{sm}.curve.cube"), table(r["_p"], r["k"], work, mode, size),
                                     f"{sm} curve k {r['k']:.2f} ({work}, {mode})", overwrite=overwrite))
    return files


def add_arguments(p):
    p.add_argument("shots", nargs="+", help="video files (one shot each) or folders of frames")
    p.add_argument("--in", dest="src", required=True, help="the code space of the frames as given")
    p.add_argument("--work", default="di", help="the space the curve acts in (default di)")
    p.add_argument("--frames", type=int, default=5)
    p.add_argument("--cap", type=float, default=CAP)
    p.add_argument("--mode", choices=("luma", "rgb"), default="luma")
    p.add_argument("--size", type=int, default=33, choices=SIZES)
    p.add_argument("--out")
    p.add_argument("--name", default="curve")
    p.add_argument("--overwrite", action="store_true")


def run(a):
    for s in (a.src, a.work):
        spaces.check_space(s)
    out = guard.out_dir(a.out, a.name)
    stems = [Path(s).stem for s in a.shots]
    if len(set(stems)) < len(stems):
        raise SystemExit("lutlab curve: two shots share a name; the cubes are named after it")
    rows = []
    for shot, sm in zip(a.shots, stems):
        try:
            frames = [f for _, f in balance.read_frames(shot, a.frames)]
            rows.append({"shot": sm, **solve(frames, a.src, a.work, a.cap, a.mode)})
        except (Refused, balance.Refused) as e:
            rows.append({"shot": sm, "refused": str(e)})
    for f in write_outputs(rows, out, a.name, a.work, a.mode, a.size, a.overwrite):
        print(f)
    print(table_md(rows), end="")
    return 0 if any("refused" not in r for r in rows) else 1
