"""What a thumbnail shows that its stored row does not, measured on demand (nothing is written to footage.db): colour
(saturation, warmth on the orange against teal axis, contrast, a hue histogram), line (an orientation histogram, the
dominant line and how coherent it is), visual weight (where the busiest region sits, and how sure that is) and empty
space (how much of the frame is flat, and on which side). Shot scale comes in three classes, wide, medium and close,
from the caption, else the face box, else the gate's size probe, and the probe is checked against the captions.

Every constant below is a starting value. SCALE_AGREE was moved after one read of ten real shoots; the rest were left
where they were by that read or have been read on none."""
import json
import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image
from rpresolve.color import chroma, rec709_to_lab

from . import edit, gate as G, store

W = 96                           # working width in px; the height follows the thumbnail's own aspect (a vertical clip stays vertical)
BAR_MEAN, BAR_STD = 0.02, 0.01   # a border row or column this dark and this flat is a letterbox bar
CHROMA_MIN = 8.0                 # Lab chroma under this carries no hue
GREY_SHARE = 0.05                # under this share of coloured pixels the hue histogram is all zero
HUE_BINS, ORI_BINS = 12, 8
EDGE_MIN = 2.0                   # L* change per pixel under this is not an edge
LINE_MIN = 0.25                  # orientation coherence under this: no dominant line
WEIGHT_RMS_MIN = 0.1             # RMS Lab distance over the frame under this is 8-bit rounding: the picture has no visual weight
FLAT_MAX = 1.0                   # a 5x5 box mean of edge strength under this is empty space
CLOSE_FACE = 0.08                # largest face box, as a share of the frame, that makes a close shot
SCALE_MIN_CAPS = 10              # captioned shots needed before the probe's scale is checked against captions
SCALE_AGREE = 0.6                # the probe must match the captions' shot size this often, or scale is not measurable
SCALE_SPREAD_MIN = 0.01          # std of (close probe - wide probe) cosine over the shoot; under it the probe cannot tell sizes apart

_memo = {}  # thumbnail path -> (mtime, measures): a thumbnail redrawn in place is measured again


def measure(path):
    """One thumbnail's measures, or None when it cannot be read or is under 8 px on a side once its bars are trimmed.
    sat, warm and contrast are in Lab units; line is in degrees, 0 horizontal and 90 vertical, turning clockwise on
    screen (y runs down, so a line falling to the right reads 45); cx, cy are fractions of the frame, x to the right
    and y down; weight_conf is 0 for a field with no busiest region and nears 1 for a single small one."""
    try:
        im = Image.open(path).convert("RGB")
    except (OSError, ValueError):
        return None
    # Bars come off at the thumbnail's own size: after the resize a bar's last row is a blend with the picture, too
    # bright to be a bar, and it reads as a hard horizontal line.
    # shortcut: JPEG ringing can lift a bar's last rows over BAR_MEAN or BAR_STD and they stay, trim a margin past a
    # found bar when a letterboxed shoot shows horizontal lines it does not have
    grey, box = np.asarray(im, np.float64).mean(axis=2) / 255.0, []
    for axis in (0, 1):  # rows, then columns of what is left
        keep = np.flatnonzero((grey.mean(axis=1 - axis) >= BAR_MEAN) | (grey.std(axis=1 - axis) >= BAR_STD))
        if not len(keep):
            return None
        grey = grey.take(np.arange(keep[0], keep[-1] + 1), axis=axis)
        box.append((int(keep[0]), int(keep[-1]) + 1))
    im = im.crop((box[1][0], box[0][0], box[1][1], box[0][1]))
    arr = np.asarray(im.resize((W, max(1, round(im.height * W / im.width))), Image.Resampling.BILINEAR), np.float64) / 255.0
    h, w = arr.shape[:2]
    if min(h, w) < 8:
        return None
    lab = rec709_to_lab(arr)
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    C = chroma(lab)

    hue, col = np.zeros(HUE_BINS), C >= CHROMA_MIN
    if col.mean() >= GREY_SHARE:
        k = (np.degrees(np.arctan2(b[col], a[col])) % 360 // (360 / HUE_BINS)).astype(int) % HUE_BINS
        hue = np.bincount(k, C[col], HUE_BINS)
        hue = 0.25 * np.roll(hue, 1) + 0.5 * hue + 0.25 * np.roll(hue, -1)
        hue /= hue.sum()

    gy, gx = np.gradient(L)
    m = np.hypot(gx, gy)
    edge, ori, coherence, line = m > EDGE_MIN, np.zeros(ORI_BINS), 0.0, None
    if edge.any():
        theta = (np.arctan2(gy[edge], gx[edge]) + np.pi / 2) % np.pi   # the line runs across the gradient
        ori = np.bincount((theta // (np.pi / ORI_BINS)).astype(int) % ORI_BINS, m[edge], ORI_BINS)
        ori /= ori.sum()
        z = (m[edge] * np.exp(2j * theta)).sum()
        coherence = float(abs(z) / m[edge].sum())
        if coherence >= LINE_MIN:
            line = float(np.degrees((np.angle(z) / 2) % np.pi))

    # Visual weight is the busiest region, not "the subject": a pixel counts by how far its colour sits from both its
    # row's and its column's median colour, so a horizon or a pole (which matches one of them) scores 0.
    d = np.minimum(np.linalg.norm(lab - np.median(lab, axis=1, keepdims=True), axis=2),
                   np.linalg.norm(lab - np.median(lab, axis=0, keepdims=True), axis=2))
    wx, wy = (d ** 2).sum(axis=0), (d ** 2).sum(axis=1)
    cx, cy, conf, total = 0.5, 0.5, 0.0, float(wx.sum())
    if total > WEIGHT_RMS_MIN ** 2 * h * w:
        x, y = (np.arange(w) + 0.5) / w, (np.arange(h) + 0.5) / h
        cx, cy = float(wx @ x / total), float(wy @ y / total)
        spread = np.sqrt((wx @ (x - cx) ** 2 + wy @ ((y - cy) * h / w) ** 2) / total)   # RMS distance in frame widths
        conf = float(np.clip(1 - spread / np.sqrt((1 + (h / w) ** 2) / 12), 0, 1))     # against a uniform field's RMS radius

    pad = np.pad(m, 2, mode="edge")
    flat = sum(pad[i:i + h, j:j + w] for i in range(5) for j in range(5)) / 25 < FLAT_MAX
    return {"sat": float(np.median(C)), "warm": float(0.5 * a.mean() + 0.866 * b.mean()),
            "contrast": float(np.percentile(L, 95) - np.percentile(L, 5)),
            "hue": hue.astype(np.float32), "ori": ori.astype(np.float32), "line": line, "coherence": coherence,
            "cx": cx, "cy": cy, "weight_conf": conf, "empty": float(flat.mean()),
            "empty_side": float(flat[:, :w // 2].mean() - flat[:, (w + 1) // 2:].mean())}


def _measured(path):
    try:
        mtime = os.path.getmtime(path)
    except (OSError, TypeError):
        return None
    if _memo.get(path, (None,))[0] != mtime:
        _memo[path] = (mtime, measure(path))
    return _memo[path][1]


def features(g):
    """measure() of every row's thumbnail, aligned with g.rows (None where a thumbnail cannot be read)."""
    # shortcut: nothing kept on disk, add a cache keyed by thumbnail path and mtime when a large shoot proves slow
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(_measured, [r["thumb"] for r in g.rows]))


def _caption_scale(data):
    """A caption's shot_size (extreme wide, wide, medium, close-up, extreme close-up) as 0, 0.5 or 1; None when it names none."""
    size = str(data.get("shot_size") or "").lower()
    return next((v for word, v in (("close", 1.0), ("medium", 0.5), ("wide", 0.0)) if word in size), None)


def scale(c, g):
    """Shot scale for every row of g.rows in three classes, 0 wide, 0.5 medium, 1 close, each from the first source that
    answers: the caption's shot_size, a detected face (CLOSE_FACE of the frame is close, edit.FACE_MIN medium), the
    gate's size probe. Returns {"scale", "source", "agree", "spread", "measurable", "note"}: agree is the share of gated
    captioned shots whose probe class is the caption's (None under SCALE_MIN_CAPS of them), spread the std over gated
    shots of the close probe's cosine minus the wide probe's, and measurable is False when either says the probe
    cannot be trusted on this shoot."""
    where, args = store.under(g.prefix)
    cap = {r[0]: _caption_scale(json.loads(r[1])) for r in c.execute(
        "SELECT cap.shot_id, cap.data FROM captions cap JOIN shots s ON s.id = cap.shot_id JOIN clips cl ON cl.id = s.clip_id "
        f"WHERE {where}", args)}
    probe = np.array([0.0, 0.5, 1.0, 1.0])[g.size]   # the gate's argmax over gate.SIZES: wide, mid, close, detail
    out, source = probe.copy(), ["probe"] * g.n
    for i, r in enumerate(g.rows):
        face = r["face_max"] or 0.0
        if cap.get(r["id"]) is not None:
            out[i], source[i] = cap[r["id"]], "caption"
        elif (r["faces"] or 0) > 0 and face >= CLOSE_FACE:
            out[i], source[i] = 1.0, "face"
        elif face >= edit.FACE_MIN:
            out[i], source[i] = 0.5, "face"
    ok = np.flatnonzero(g.ok)
    capped = [i for i in ok if source[i] == "caption"]
    agree = float(np.mean(probe[capped] == out[capped])) if len(capped) >= SCALE_MIN_CAPS else None
    spread = float((g.V[ok] @ (G.probe(G.SIZES["close"]) - G.probe(G.SIZES["wide"]))).std()) if len(ok) else 0.0
    why = ([f"the probe agrees with {agree:.0%} of captions"] if agree is not None and agree < SCALE_AGREE else []) + \
        ([f"the probe cannot tell shot sizes apart here (spread {spread:.3f})"] if spread < SCALE_SPREAD_MIN else [])
    note = "; ".join(why) or (f"checked against {len(capped)} captions" if agree is not None
                              else f"unchecked: fewer than {SCALE_MIN_CAPS} captions")
    return {"scale": out, "source": source, "agree": agree, "spread": spread, "measurable": not why, "note": note}
