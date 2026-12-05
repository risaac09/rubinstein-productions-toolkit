"""Camera movement and screen direction of a shot, measured on about a second of low-resolution grey frames around its
keyframe (trim.frames: the trim curve's own decode, 160 x 90 at 12 fps). Read-only on the footage; nothing is written to
footage.db, and the numbers are cached beside the index like the trim curve.

Each frame is matched to a key frame by phase correlation: both pictures under a Hann window, the cross-power spectrum
whitened and weighted by a Gaussian, so the peak is a Gaussian that three samples place to a fraction of a pixel, and its
height says how much of the picture agreed. A 3 x 3 grid of half-frame tiles votes. A zoom carries each tile away from
the centre in proportion to its distance from it, so the median slope of tile shift on tile position is the change of
scale, and the median of what is left is the shift: a figure crossing a locked frame moves neither. Where too few tiles
agree, the whole picture's shift stands in. The key frame moves on when the picture has shifted or scaled far enough to
thin the overlap. (A log-polar correlation was the other way to the zoom. On synthetic zooms of 0.5 to 5 percent it was
off by 0.004 to 0.02 of scale, the tiles by 0.002: one of its radial bins at this size is about 3 percent.)

From the track: pan and tilt (share of the frame a second, as the picture moves: right and down positive), zoom (log
scale a second, positive as the picture grows), shake (RMS of each step's shift less its 5-step running mean, share of
the width, the jitter of rpresolve.decon_moves at this module's frame rate) and a class, written in the edit-method
vocabulary (rpresolve.methods.MOVES) by the rule decon_moves uses: the vocabulary has no pull and one tilt word.

It reads the picture, not the camera. A subject that fills most of the frame, or crosses a ground with no texture (snow,
sky), is read as the camera moving; a camera that follows a subject reads as the background sliding the other way, or
as nothing; water and wind read as shake; a zoom read during a pan is not to be trusted.
Every constant is a starting value, set on synthetic frames and on two of nine shoots of one mixed sample (the README has
the counts); read a sheet on a new shoot before trusting them."""
import hashlib
import json
import os
import subprocess

import numpy as np

from . import store, trim

HALF = 0.5          # seconds read each side of the keyframe
SIGMA = 0.15        # Gaussian weight on the whitened spectrum, cycles a pixel. On synthetic sub-pixel shifts the Gaussian
                    # peak read within 0.03 px (median); a parabola on the unweighted peak within 0.15 px
GRID = 3            # tiles a side; each is half the frame, so neighbours overlap by half
TILE_PEAK = 0.3     # a tile matched more weakly than this (sky, snow, a wall, a blur) does not vote
TILE_OFF = 1.5      # px a tile may sit off the fit and still count as agreeing. 1.0 lost the zoom of a walk through
                    # trees, where near ground runs faster than a plain zoom would carry it
TILES_MIN = 5       # tiles that must agree, of GRID * GRID, for the tiles to be believed
ZOOM_AGREE = 0.33   # the zoom read across the frame and the zoom read down it must be within this ratio of each other
REKEY = 0.1         # the key frame moves on once the picture has shifted this share of the frame
REKEY_ZOOM = 0.03   # or changed scale by this much
MATCH_MIN = 0.3     # a frame matched more weakly than this is not matched; unrelated pictures peak near 0.05
CONF_MIN = 0.4      # median confidence below which nothing is said: under it, paddles and passing runners read as pans
MOVE_MIN = 0.1      # |pan| or |tilt| a second that reads as a move: held and body-worn cameras drifted up to 0.1, the
                    # slowest meant pan measured 0.15
ZOOM_MIN = 0.04     # |zoom| a second that reads as a move
STEADY = 1.5        # a move must cover this many times the shake each step, or it is the hand, not a move: walking
                    # selfies sat at 0.1 to 1.2, a whip pan after a runner at 2.3
SHAKE = 0.0025      # shake that reads as a hand on the camera (decon_moves' line, there at the file's own frame rate)
FORWARD = 0.07      # a picture growing this fast is the camera travelling, not a push-in: walks measured 0.07 to 0.5
REST = 0.6          # direction_term when either shot rests, or the two move on different axes

# class -> the method format's word. Kept equal to rpresolve.decon_moves.MOVE_WORDS by a test; forward is this module's own.
WORDS = {"static": "static", "push": "push-in", "pull": "static", "pan": "pan", "tilt": "tilt-up", "handheld": "handheld",
         "forward": "forward"}
OPPOSITE = {"left": "right", "right": "left", "up": "down", "down": "up", "in": "out", "out": "in"}
_plans, _grids = {}, {}


def _plan(h, w):
    """(Hann window, Gaussian spectrum weight scaled so a perfect copy peaks at 1.0) for an h x w picture."""
    if (h, w) not in _plans:
        fy, fx = np.fft.fftfreq(h)[:, None] ** 2, np.fft.fftfreq(w)[None, :] ** 2
        g = np.exp(-(fy + fx) / (2 * SIGMA ** 2))
        _plans[(h, w)] = np.outer(np.hanning(h), np.hanning(w)), g[:, : w // 2 + 1] * (h * w / g.sum())
    return _plans[(h, w)]


def _sub(m, c, p):
    """A peak's offset from its middle sample: a Gaussian through three samples, a parabola when one is not positive."""
    if min(m, c, p) > 0:
        m, c, p = np.log(m), np.log(c), np.log(p)
    d = m - 2 * c + p
    return float(np.clip(0.5 * (m - p) / d, -1, 1)) if d < 0 else 0.0


def shift(a, b):
    """(dx, dy, peak): where picture b sits against picture a, in pixels (content moved right and down is positive), and
    the height of the correlation peak: 1.0 for a shifted copy, near 0 for a flat or unrelated picture."""
    h, w = a.shape
    win, g = _plan(h, w)
    r = np.fft.rfft2((b - b.mean()) * win) * np.conj(np.fft.rfft2((a - a.mean()) * win))
    r = np.fft.irfft2(r / (np.abs(r) + 1e-12) * g, s=(h, w))
    y, x = np.unravel_index(int(np.argmax(r)), r.shape)
    dx = x + _sub(r[y, x - 1], r[y, x], r[y, (x + 1) % w])
    dy = y + _sub(r[y - 1, x], r[y, x], r[(y + 1) % h, x])
    return (dx - w if dx > w / 2 else dx), (dy - h if dy > h / 2 else dy), float(r[y, x])


def _tiles(h, w):
    """[(slice, (x, y) of its centre from the frame centre in px)] for the GRID x GRID half-frame tiles."""
    if (h, w) not in _grids:
        th, tw = h // 2, w // 2
        _grids[(h, w)] = [((slice(y, y + th), slice(x, x + tw)), (x + tw / 2 - w / 2, y + th / 2 - h / 2))
                          for y in np.linspace(0, h - th, GRID).round().astype(int)
                          for x in np.linspace(0, w - tw, GRID).round().astype(int)]
    return _grids[(h, w)]


def _slope(dc, dv):
    """Median of dv / dc over the tile pairs that sit apart on this axis (dc not 0): a slope that a few tiles cannot move."""
    return float(np.median(dv[dc != 0] / dc[dc != 0])) if (dc != 0).any() else 0.0


def match(a, b):
    """(dx, dy, zoom, confidence) of picture b against picture a. The tiles vote. Zoom (scale - 1) is the median slope of
    tile shift on tile position, taken across and down the frame separately and believed only when the two agree: a figure
    moving along one side of a locked frame slopes one axis alone. The shift is the median of what is left, and the
    confidence is the share of the picture within TILE_OFF px of that. With fewer than TILES_MIN tiles there (a fast pan
    thins their overlap; snow or sky gives them nothing to hold) it is the whole picture's shift and peak, zoom None."""
    q = np.array([(cx, cy, *shift(a[s], b[s])) for s, (cx, cy) in _tiles(*a.shape)])
    q = q[q[:, 4] >= TILE_PEAK]
    if len(q) >= TILES_MIN:
        i, j = np.triu_indices(len(q), 1)
        zx, zy = (_slope(q[j, k] - q[i, k], q[j, k + 2] - q[i, k + 2]) for k in (0, 1))
        z = (zx + zy) / 2 if zx * zy > 0 and min(abs(zx), abs(zy)) >= ZOOM_AGREE * max(abs(zx), abs(zy)) else 0.0
        gx, gy = np.median(q[:, 2] - z * q[:, 0]), np.median(q[:, 3] - z * q[:, 1])
        ok = np.hypot(q[:, 2] - gx - z * q[:, 0], q[:, 3] - gy - z * q[:, 1]) <= TILE_OFF
        if ok.sum() >= TILES_MIN:
            return float(gx), float(gy), float(z), float(q[ok, 4].sum() / GRID ** 2)
    dx, dy, pk = shift(a, b)
    return dx, dy, None, pk


def track(f):
    """Per frame after the first: (x, y, log scale, confidence) of the picture against frame 0, x and y in pixels, log
    scale NaN where no zoom was read. Each frame is matched to a key frame, not its neighbour, so sub-pixel errors do not
    add up over a still shot."""
    h, w = f.shape[1:]
    key, at, prev, out = 0, np.zeros(3), np.zeros(3), []
    for i in range(1, len(f)):
        dx, dy, z, c = match(f[key], f[i])
        if c < MATCH_MIN and key != i - 1:  # too far from the key frame: match the previous frame instead
            key, at = i - 1, prev
            dx, dy, z, c = match(f[key], f[i])
        if c < MATCH_MIN:  # no match even to its neighbour: the step counts as no motion and the confidence says so
            dx, dy, z = 0.0, 0.0, None
        # shortcut: shifts are summed across key frames without the scale between them, exact only for a small zoom
        cur = at + (dx, dy, np.log1p(z) if z is not None else 0.0)
        out.append((cur[0], cur[1], cur[2] if z is not None else np.nan, c))
        prev = cur
        if c < MATCH_MIN or abs(dx) > REKEY * w or abs(dy) > REKEY * h or abs(z or 0.0) > REKEY_ZOOM:
            key, at = i, cur
    return out


def measure(f):
    """The numbers of a stack of grey frames (n, h, w) in 0..1, trim.FPS a second, before any threshold: pan, tilt, zoom
    (None when under half the frames gave one), shake and confidence (the median over the frames)."""
    f = np.asarray(f, np.float32)
    if len(f) < 4:
        return None
    h, w = f.shape[1:]
    x, y, z, c = (np.array([0.0, *col], float) for col in zip(*track(f)))
    t = np.arange(len(f)) / trim.FPS
    slope = lambda v: float(np.polyfit(t[np.isfinite(v)], v[np.isfinite(v)], 1)[0])
    steps = np.diff(np.stack([x, y], 1), axis=0) / w
    smooth = np.stack([np.convolve(steps[:, k], np.ones(5) / 5, mode="same") for k in (0, 1)], 1)
    edge = 2 if len(steps) > 6 else 0  # the running mean is short at the ends
    shake = float(np.sqrt(((steps - smooth)[edge:len(steps) - edge] ** 2).sum(1).mean()))
    return {"pan": slope(x / w), "tilt": slope(y / h), "zoom": slope(z) if np.isfinite(z).sum() > len(z) / 2 else None,
            "shake": shake, "confidence": float(np.median(c[1:]))}


def classify(m):
    """measure()'s numbers with the words added: class, move (one of rpresolve.methods.MOVES) and direction, the way the
    picture moves (left, right, up, down, in, out; None for a shot at rest). None when the confidence is under CONF_MIN."""
    if m is None or m["confidence"] < CONF_MIN:
        return None
    z = m["zoom"] or 0.0
    # the fastest of the moves that clear their own line: a slow push still counts, but a pan outranks the zoom read under it
    moves = [(abs(z), "push" if z > 0 else "pull")] * (abs(z) >= ZOOM_MIN) + [(abs(m[k]), k) for k in ("pan", "tilt") if abs(m[k]) >= MOVE_MIN]
    rate, cls = max(moves, default=(0.0, None))
    if cls is None or rate / trim.FPS < STEADY * m["shake"]:
        cls = "handheld" if m["shake"] >= SHAKE else "static"
    elif cls == "push" and z >= FORWARD:
        cls = "forward"
    way = {"pan": "right" if m["pan"] > 0 else "left", "tilt": "down" if m["tilt"] > 0 else "up",
           "push": "in", "forward": "in", "pull": "out"}.get(cls)
    return dict(m, **{"class": cls, "move": WORDS[cls], "direction": way})


def shot(r):
    """classify(measure()) of the second around a shot row's keyframe (r needs relpath, duration, t). None when the file is
    offline, when ffmpeg cannot read it (it has no BRAW decoder), or when the confidence is low."""
    try:
        path = trim.media_path(r["relpath"])
    except OSError:
        return None
    t0, t1 = max(0.0, r["t"] - HALF), min(r["duration"] or r["t"] + HALF, r["t"] + HALF)
    # Kept beside the index (never in git), before any threshold, so a changed constant needs no second decode.
    hit = os.path.join(os.path.dirname(store.DB), "motion-cache", hashlib.sha1(
        f"{path}|{t0:.3f}|{t1:.3f}|{trim.FPS}|{trim.WIDTH}x{trim.HEIGHT}|{SIGMA}|{GRID}".encode()).hexdigest() + ".json")
    if os.path.exists(hit):
        with open(hit) as fh:
            return classify(json.load(fh))
    try:
        m = measure(trim.frames(path, t0, t1))
    except (ValueError, subprocess.TimeoutExpired):  # unreadable now; not cached, since a proxy or a decoder may turn up
        return None
    os.makedirs(os.path.dirname(hit), exist_ok=True)
    with open(hit, "w") as fh:
        json.dump(m, fh)
    return classify(m)


def direction_term(a, b):
    """How well shot b's movement follows shot a's, for two shot() results: 1.0 the same direction, 0.0 opposed, REST
    when either rests or they move on different axes; None when either is unmeasured. A sameness in 0..1, the form a join
    score's terms take."""
    if a is None or b is None:
        return None
    da, db = a["direction"], b["direction"]
    if da is None or db is None:
        return REST
    return 1.0 if da == db else 0.0 if OPPOSITE[da] == db else REST
