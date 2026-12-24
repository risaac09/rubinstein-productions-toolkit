"""Learn a cut profile from finished videos: what an editor's own cuts say about pacing and joins, so the constants other
modules start from can be set from evidence. For each piece (one finished video): the cut list from the toolkit's shot
detector as `decon recipe` runs it, the shot lengths, how the pace moves through the piece, the transitions, and for
every cut the last frame before it and the first frame after it, measured with look.measure. A join measure counts as
evidence only against a null: frames of the same piece paired at random (any shot's last frame with another shot's
first), and paired two or three shots on. With an indexed source shoot, `source` matches each finished shot to its take
and asks what the picked takes have that the others lack, how many picks the gate would have refused, and whether the
cut keeps capture order. The profile is one JSON file under the index's data folder; nothing is written to footage.db.

Drafts, versions and reframes of one piece are one group, and a group counts once in every interval. A profile says
what was accepted, not why: a piece a machine drafted and a person approved repeats the method it was drafted from, so
keep pieces cut by hand apart from those (`learn` once per kind) before reading either as a taste.

Every constant below is a starting value, set on one editor's pieces."""
import json
import os
import re
import subprocess

import numpy as np
from PIL import Image
from rpresolve import delivercheck as dc, shots as shotlist, vision

from . import config, edit, embed, gate as G, look, sample, shoot

EDGE = 2             # frames kept clear of a cut on each side, so a blended frame is never measured
THUMB_W = 384        # frames are kept at the index's thumbnail width
MOTION_DT = 0.5      # seconds between the two frames of a shot's motion cue, as the indexer measures it
NEAR = (2, 3)        # the near null pairs a shot's last frame with the first frame of the shot this many places on
NULL_MAX = 400       # random pairs kept per piece
N_BOOT = 1000        # resamples of the groups behind every interval
MIN_CUTS = 3         # a piece with fewer cuts is listed and left out of every number
MIN_GROUPS = 5       # groups a join term needs before its interval is read as a direction
WEIGHT_CONF = 0.5    # both frames' visual weight must be this sure before its position counts (the story finder's rule)
BLACK = 0.04         # a shot whose middle frame has a mean luma under this is a fade's tail or a slate, not a shot
SAME_COS = 0.80      # a dissolve between two frames this alike is handheld motion (real dissolves read 0.75 and under, motion 0.85 and up)
JUMP_COS = 0.93      # a hard cut between two frames this alike is a jump inside one take, not a join of two pictures
MOVING_LO, MOVING_HI = 0.2, 0.8    # the share of moving shots is ramped between these, as shoot.profile does
ENERGY_HI, ENERGY_LO = 0.6, 0.35   # at or over the first a piece is kinetic, at or under the second quiet
RUN = 5              # shots in the fastest run
MATCH_COS = 0.80     # a finished shot and a source keyframe this alike are the same take
RETURN_COS = 0.75    # a last shot this like the first is a return to the opening picture
DIFFS = ("luma", "warm", "scale")  # terms kept as an absolute difference; every other term is a sameness in 0..1
TERMS = ("eye", "hue", "luma", "warm", "graphic", "line", "scale", "vector")
OUT = os.path.join(config.get("data_dir"), "cut-profiles")


def cut_list(video, backend="pyscenedetect", dissolves=True):
    """The piece's shots as `decon recipe` reads them: the dissolve and dip passes on, thresholds scaled to the footage."""
    return shotlist.build(video, dissolves=dissolves, backend=backend, adaptive=True)


def grab(video, report, folder):
    """Frames of every shot as JPEGs THUMB_W wide under folder: the first and last frame clear of its cuts (a and b:
    EDGE frames inside, and outside a dissolve's or a dip's blend), the middle (m) and the frame MOTION_DT after the
    middle (m2, when the shot runs that long). One dict per shot: shot, in, out, seconds, into and the four paths (None
    where ffmpeg wrote no frame)."""
    # shortcut: every frame is decoded once more here (the detector reads the file three times), make one small copy
    # with every frame and learn from that when the videos sit on a slow share
    fps, rows = report["fps"], report["shots"]
    last = max(0, int(report["duration_s"] * fps) - 2)
    plan = []
    for k, s in enumerate(rows):
        nxt = rows[k + 1] if k + 1 < len(rows) else None
        t0 = s["blend_out"] if s["blend_out"] != "" else s["in"]
        t1 = nxt["blend_in"] if nxt and nxt["blend_in"] != "" else s["out"]
        a, b = round(t0 * fps) + EDGE, round(t1 * fps) - 1 - EDGE
        if b < a:
            a = b = (a + b) // 2
        a, b = min(last, max(0, a)), min(last, max(0, b))
        m = (a + b) // 2
        m2 = m + round(MOTION_DT * fps)
        plan.append({"a": a, "m": m, "b": b, "m2": m2 if m2 <= b else None})
    want = sorted({n for p in plan for n in p.values() if n is not None})
    os.makedirs(folder, exist_ok=True)
    path = {}
    for i in range(0, len(want), 80):   # ffmpeg refuses a select expression of much over a hundred terms
        part = want[i:i + 80]
        pat = os.path.join(folder, f"part{i:05d}-%05d.jpg")
        r = subprocess.run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", dc._src(video), "-map", "0:v:0",
                            "-vf", "select='" + "+".join(f"eq(n\\,{n})" for n in part) + f"',scale={THUMB_W}:-2",
                            "-fps_mode", "passthrough", "-q:v", "3", pat],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=dc.READ_TIMEOUT_S)
        if r.returncode != 0:
            raise dc.CheckError(f"ffmpeg could not read frames of {video}: {r.stderr.decode(errors='replace').strip()[-300:]}")
        for k, n in enumerate(part):
            if os.path.exists(pat % (k + 1)):
                path[n] = os.path.join(folder, f"f{n:07d}.jpg")
                os.replace(pat % (k + 1), path[n])
    return [{"shot": s["shot"], "in": s["in"], "out": s["out"], "seconds": s["duration"], "into": s["into"],
             **{k: path.get(n) for k, n in p.items()}} for s, p in zip(rows, plan)]


def _ranks(v):
    """Average ranks from 1; ties share a rank."""
    _u, inv, cnt = np.unique(np.asarray(v, np.float64), return_inverse=True, return_counts=True)
    return (np.cumsum(cnt) - (cnt - 1) / 2)[inv]


def _spearman(x, y):
    if len(x) < 3:
        return 0.0
    a, b = _ranks(x), _ranks(y)
    a, b = a - a.mean(), b - b.mean()
    d = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d else 0.0


def _u(x, y):
    """How many (x, y) pairs have x over y, ties counting half: the Mann-Whitney statistic."""
    return float(_ranks(np.concatenate([x, y]))[:len(x)].sum() - len(x) * (len(x) + 1) / 2)


def pacing(seconds):
    """One piece's rhythm from its shot lengths in order: the median and spread, the first and last shot as multiples
    of the median, the median of each third, trend (rank correlation of length with position: under 0 the piece speeds
    up) and the fastest run of RUN shots (its mean length and where its middle sits, 0 the start and 1 the end)."""
    x = np.asarray(seconds, np.float64)
    pos, med = (np.cumsum(x) - x / 2) / x.sum(), float(np.median(x))
    third = [x[(pos >= i / 3) & (pos < (i + 1) / 3 + (i == 2))] for i in range(3)]
    out = {"shots": len(x), "median_s": round(med, 3), "p10_s": round(float(np.percentile(x, 10)), 3),
           "p90_s": round(float(np.percentile(x, 90)), 3), "min_s": round(float(x.min()), 3),
           "first_x": round(float(x[0] / med), 3), "last_x": round(float(x[-1] / med), 3),
           "thirds_s": [round(float(np.median(t)), 3) if len(t) else None for t in third],
           "trend": round(_spearman(pos, x), 3), "fastest_run": None}
    if len(x) >= 2 * RUN:
        runs = np.convolve(x, np.ones(RUN), "valid")
        k = int(runs.argmin())
        out["fastest_run"] = {"mean_s": round(float(runs[k] / RUN), 3), "at": round(float(pos[k:k + RUN].mean()), 3)}
    return out


def _luma(path):
    return float(np.asarray(Image.open(path).convert("L"), np.float32).mean() / 255.0)


def features(rows, vectors=True):
    """What each shot's frames show. Adds to every row: fa and fb (look.measure of its first and last clear frame, with
    luma as the index stores it), motion (the indexer's cue between m and m2, None for a shot too short to have one),
    and with vectors: va, vm, vb (SigLIP image vectors) and sa, sm, sb (shot scale: 0 wide, 0.5 medium, 1 close, from a
    face box when the face probe runs and else the gate's size probe, z-scored over the frames given)."""
    for r in rows:
        for k in "ab":
            f = look.measure(r[k]) if r[k] else None
            r["f" + k] = f and {**f, "luma": _luma(r[k])}
        r["motion"] = float(np.abs(sample.small_grey(r["m"]) - sample.small_grey(r["m2"])).mean()) if r["m"] and r["m2"] else None
    if not vectors:
        return rows
    paths = sorted({r[k] for r in rows for k in "amb" if r[k]})
    V = np.concatenate([embed.images(paths[i:i + 32]) for i in range(0, len(paths), 32)]) if paths else np.zeros((0, 768), np.float32)
    P = np.stack([G.z(V @ G.probe(t)) for t in G.SIZES.values()]) if len(paths) > 1 else np.zeros((4, len(paths)))
    sc = np.array([0.0, 0.5, 1.0, 1.0])[P.argmax(axis=0)]   # the gate's size probes: wide, mid, close, detail
    boxes = vision.face_boxes(paths) or {} if paths else {}
    at = {p: i for i, p in enumerate(paths)}
    for p, b in boxes.items():   # a face box outranks the probe, as look.scale has it
        big = max((x["w"] * x["h"] for x in b), default=0.0)
        if p in at and big >= edit.FACE_MIN:
            sc[at[p]] = 1.0 if big >= look.CLOSE_FACE else 0.5
    for r in rows:
        for k in "amb":
            r["v" + k], r["s" + k] = (V[at[r[k]]], float(sc[at[r[k]]])) if r[k] else (None, None)
    return rows


def settle(rows):
    """The shot list with handheld motion taken back out of it. The dissolve pass reads a slow move inside one take as a
    dissolve; a dissolve whose two sides are the same picture (SAME_COS or more between the frame before and the frame
    after) is no transition, so its two shots are joined: the first one's start, the last one's end, the middle and the
    motion cue of the longer. Rows without vectors are returned as they are."""
    out = []
    for r in rows:
        p = out[-1] if out else None
        if p and r["into"] == "dissolve" and p.get("vb") is not None and r.get("va") is not None and float(p["vb"] @ r["va"]) >= SAME_COS:
            keep = r if r["seconds"] > p["seconds"] else p
            out[-1] = {**p, **{k: keep.get(k) for k in ("m", "m2", "vm", "sm", "motion")}, **{k: r.get(k) for k in ("b", "fb", "vb", "sb")},
                       "out": r["out"], "seconds": round(p["seconds"] + r["seconds"], 3)}
        else:
            out.append(r)
    return out


def terms(x, y):
    """Two frames on each axis the story finder joins on; a term whose inputs are missing is left out. x and y are
    dicts with f (look.measure plus luma), and optionally v (a unit vector) and s (scale). Samenesses in 0..1: eye (how
    near the two visual weights sit), hue and graphic (histogram intersections), line (dominant lines parallel) and
    vector (cosine). Absolute differences (DIFFS): luma (0..1), warm (Lab units) and scale (0, 0.5 or 1)."""
    out, f, g = {}, x.get("f"), y.get("f")
    if f and g:
        if min(f["weight_conf"], g["weight_conf"]) >= WEIGHT_CONF:
            out["eye"] = 1 - min(1.0, float(np.hypot(f["cx"] - g["cx"], f["cy"] - g["cy"])) / 0.5)
        if f["hue"].any() and g["hue"].any():
            out["hue"] = float(np.minimum(f["hue"], g["hue"]).sum())
        if f["ori"].any() and g["ori"].any():
            out["graphic"] = float(np.minimum(f["ori"], g["ori"]).sum())
        if f["line"] is not None and g["line"] is not None:
            d = abs(f["line"] - g["line"]) % 180
            out["line"] = 1 - min(d, 180 - d) / 90
        out["luma"], out["warm"] = abs(f["luma"] - g["luma"]), abs(f["warm"] - g["warm"])
    if x.get("s") is not None and y.get("s") is not None:
        out["scale"] = abs(x["s"] - y["s"])
    if x.get("v") is not None and y.get("v") is not None:
        out["vector"] = float(x["v"] @ y["v"])
    return out


def joins(rows, seed=0):
    """(real, random, near) lists of terms() for one piece. real: each cut, the last clear frame before it against the
    first after it. random: a shot's last frame against the first frame of any shot but itself and the one that
    follows it, at most NULL_MAX pairs. near: against the first frame of the shot NEAR places on."""
    end = lambda r, k: {"f": r["f" + k], "v": r.get("v" + k), "s": r.get("s" + k)}
    n = len(rows)
    pair = lambda i, j: terms(end(rows[i], "b"), end(rows[j], "a"))
    anyp = [(i, j) for i in range(n) for j in range(n) if j not in (i, i + 1)]
    if len(anyp) > NULL_MAX:
        anyp = [anyp[k] for k in sorted(np.random.default_rng(seed).choice(len(anyp), NULL_MAX, replace=False))]
    return ([pair(i, i + 1) for i in range(n - 1)], [pair(i, j) for i, j in anyp],
            [pair(i, i + d) for i in range(n) for d in NEAR if i + d < n])


def separation(pieces, null="random", seed=0):
    """Per term, whether real joins sit apart from a null. pieces: dicts with group, real and the null's list. alike is
    the chance a real join is more alike than a null pair of the same piece (ties half, pieces pooled by their pair
    counts): 0.5 says the editor does not choose joins on this term. lo and hi bound it over N_BOOT resamples of the
    groups (5th and 95th percentile); direction is "alike" when lo is over 0.5, "unlike" when hi is under it, else
    "none", and "too few" under MIN_GROUPS groups, where a resampled interval is narrower than the truth. real and
    null are the medians of the term itself."""
    rng, out = np.random.default_rng(seed), {}
    for t in TERMS:
        sign = -1.0 if t in DIFFS else 1.0
        per = {}   # group -> [pairs won, pairs]
        real, other = [], []
        for p in pieces:
            x, y = [d[t] for d in p["real"] if t in d], [d[t] for d in p[null] if t in d]
            if not x or not y:
                continue
            g = per.setdefault(p["group"], [0.0, 0])
            g[0] += _u(sign * np.asarray(x), sign * np.asarray(y))
            g[1] += len(x) * len(y)
            real += x
            other += y
        if not per:
            continue
        w = np.array(list(per.values()))
        boot = [w[rng.integers(0, len(w), len(w))].sum(axis=0) for _ in range(N_BOOT)]
        lo, hi = np.percentile([b[0] / b[1] for b in boot], [5, 95])
        out[t] = {"alike": round(float(w[:, 0].sum() / w[:, 1].sum()), 3), "lo": round(float(lo), 3), "hi": round(float(hi), 3),
                  "direction": "too few" if len(per) < MIN_GROUPS else "alike" if lo > 0.5 else "unlike" if hi < 0.5 else "none",
                  "real": round(float(np.median(real)), 4),
                  "null": round(float(np.median(other)), 4), "cuts": len(real), "groups": len(per)}
    return out


def piece(video, folder, group=None, vectors=True, backend="pyscenedetect"):
    """Everything measured on one finished video. The dict keeps rows (the shots with their features) for `source`;
    `learn` drops it before writing."""
    report = cut_list(video, backend, dissolves=vectors)   # without vectors a dissolve cannot be told from handheld motion
    rows = grab(video, report, folder)
    black = [bool(r["m"]) and _luma(r["m"]) < BLACK for r in rows]
    rows = settle(features([r for r, b in zip(rows, black) if not b], vectors))
    if not rows:
        raise ValueError(f"{video} has no shot with a picture")
    real, rand, near = joins(rows)
    jump = [d.get("vector", 0.0) >= JUMP_COS for d in real]
    mot = [r["motion"] for r in rows if r["motion"] is not None]
    moving = float(np.mean(np.asarray(mot) >= shoot.MOVING)) if mot else None
    e = None if moving is None else shoot._ramp(moving, MOVING_LO, MOVING_HI)
    trans = {}
    for r in rows[1:]:
        trans[r["into"]] = trans.get(r["into"], 0) + 1
    # a shot whose first, middle and last frame are not one picture holds a cut the detector missed, or a take that travels
    drift = sum(1 for r in rows if r.get("vm") is not None and min(float(r["va"] @ r["vm"]), float(r["vm"] @ r["vb"])) < MATCH_COS)
    close = [r["seconds"] for r in rows if r.get("sm") == 1.0]
    rest = [r["seconds"] for r in rows if r.get("sm") is not None and r["sm"] < 1.0]
    return {"video": os.path.abspath(video), "group": group or os.path.abspath(video), "cuts": len(rows) - 1,
            "seconds": round(float(report["duration_s"]), 3), "pacing": pacing([r["seconds"] for r in rows]),
            "moving": None if moving is None else round(moving, 3),
            "energy": None if e is None else "kinetic" if e >= ENERGY_HI else "quiet" if e <= ENERGY_LO else "even",
            "transitions": trans, "jumps": int(sum(jump)), "drift": drift, "fades_out": bool(black and black[-1]),
            "close_x": round(float(np.median(close) / np.median(rest)), 3) if close and rest else None,
            # a jump inside one take is not a join of two pictures: the story finder never makes one
            "real": [d for d, j in zip(real, jump) if not j], "random": rand, "near": near, "rows": rows}


def _spread(xs):
    xs = np.asarray(xs, np.float64)
    return {"median": round(float(np.median(xs)), 3), "lo": round(float(xs.min()), 3), "hi": round(float(xs.max()), 3)}


def profile(pieces, name):
    """The profile dict from piece() results. Every pooled number takes one value per group (the median over its
    pieces), so a piece and its drafts count once."""
    used = [p for p in pieces if p["cuts"] >= MIN_CUTS]
    groups = sorted({p["group"] for p in used})
    per = lambda key, ps: [float(np.median([key(p) for p in ps if p["group"] == g and key(p) is not None]))
                           for g in sorted({p["group"] for p in ps}) if any(key(p) is not None for p in ps if p["group"] == g)]
    slot = {}
    for e in ("quiet", "even", "kinetic"):
        ps = [p for p in used if p["energy"] == e]
        slot[e] = {**_spread(per(lambda p: p["pacing"]["median_s"], ps)), "groups": len({p["group"] for p in ps}),
                   "pieces": len(ps), "shots": sum(p["pacing"]["shots"] for p in ps)} if ps else None
    lens = np.array([r["seconds"] for p in used for r in p["rows"]]) if used else np.zeros(0)
    trans = {}
    for p in used:
        for k, v in p["transitions"].items():
            trans[k] = trans.get(k, 0) + v
    step = lambda key: {str(s): round(float(np.mean([d["scale"] == s for p in used for d in p[key] if "scale" in d])), 3)
                        for s in (0.0, 0.5, 1.0)} if any("scale" in d for p in used for d in p[key]) else None
    span = lambda t, key, q: round(float(np.percentile([d[t] for p in used for d in p[key] if t in d], q)), 4) \
        if any(t in d for p in used for d in p[key]) else None
    trend = per(lambda p: p["pacing"]["trend"], used)
    fast = per(lambda p: (p["pacing"]["fastest_run"] or {}).get("at"), used)
    return {
        "cut_profile": 1, "name": name, "groups": len(groups), "pieces": len(used),
        "cuts": sum(p["cuts"] for p in used), "joins": sum(len(p["real"]) for p in used), "jumps": sum(p["jumps"] for p in used),
        "drift": sum(p["drift"] for p in used),   # shots to look at before trusting the shot lengths
        "left_out": [{"video": p["video"], "cuts": p["cuts"]} for p in pieces if p["cuts"] < MIN_CUTS],
        # median shot seconds per energy class: the keys a pacing table reads
        "slot_s": slot,
        "all_s": {**_spread(per(lambda p: p["pacing"]["median_s"], used)), "groups": len(groups)} if used else None,
        "first_x": _spread(per(lambda p: p["pacing"]["first_x"], used)) if used else None,
        "last_x": _spread(per(lambda p: p["pacing"]["last_x"], used)) if used else None,
        "close_x": _spread(per(lambda p: p["close_x"], used)) if any(p["close_x"] is not None for p in used) else None,
        "min_shot_s": {"min": round(float(lens.min()), 3), "p05": round(float(np.percentile(lens, 5)), 3)} if len(lens) else None,
        "pace": {"trend": _spread(trend), "speeds_up": round(float(np.mean(np.asarray(trend) < 0)), 3),
                 "fastest_at": _spread(fast) if fast else None} if used else None,
        "transitions": trans, "fades_out": round(float(np.mean([p["fades_out"] for p in used])), 3) if used else None,
        # each join term's measured separation: the evidence for or against its weight
        "join": {"random": separation(used, "random"), "near": separation(used, "near")},
        "scale_step": {"real": step("real"), "random": step("random")},
        # a difference this large is as far apart as the piece's own pictures get: the 90th percentile of random pairs
        "spans": {t: {"real_p50": span(t, "real", 50), "real_p90": span(t, "real", 90), "random_p50": span(t, "random", 50),
                      "random_p90": span(t, "random", 90)} for t in ("luma", "warm")},
        "by_piece": [{k: v for k, v in p.items() if k not in ("rows", "real", "random", "near")} for p in pieces],
    }


def learn(videos, name, groups=None, vectors=True, backend="pyscenedetect", out=None):
    """Measure every video and write <out>/<name>.json (out defaults to cut-profiles/ under the index's data folder;
    frames go to <out>/<name>/<n>/). groups maps a video path to a label shared by the drafts of one piece. Returns
    (profile, path, pieces); pieces still carry rows, for `source`."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ValueError(f"a profile name is lowercase words and hyphens, not {name!r}")
    out = out or OUT
    ps = [piece(v, os.path.join(out, name, f"{k:03d}"), (groups or {}).get(v), vectors, backend) for k, v in enumerate(videos, 1)]
    prof = profile(ps, name)
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, f"{name}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(prof, f, indent=1)
    return prof, path, ps


def source(c, prefix, p, state=None):
    """One piece against the shoot it was cut from. Each shot's middle frame is matched to the nearest keyframe under
    prefix that is not itself a render, at MATCH_COS or more. Returns {"matched", "shots", "gate": how the gate judges
    the matched keyframes (passes, and each refusal's count), "pick": per measure the chance a picked take scores over
    an unpicked one (0.5 says the measure does not predict a pick), "order": {"rho": rank correlation of cut order with
    capture order, "forward": share of cuts that move on in capture time, "back_to_take": share of matched shots whose
    take was shown before and left, "returns": the last shot is like the first}}. Needs piece(..., vectors=True)."""
    g = edit.build_gate(c, prefix, state)
    rows = [r for r in p["rows"] if r.get("vm") is not None]
    src = np.array([i for i in range(g.n) if g.state_of[i] != "graded"], int)
    if not rows or not len(src):
        return {"matched": 0, "shots": len(p["rows"]), "gate": None, "pick": None, "order": None}
    S = np.stack([r["vm"] for r in rows]) @ g.V[src].T
    hit = [(k, int(src[S[k].argmax()])) for k in range(len(rows)) if S[k].max() >= MATCH_COS]
    idx = [i for _k, i in hit]
    if state is None and idx:   # judge the picks in the colour state they were cut from
        vals = [g.state_of[i] for i in idx]
        st = max(set(vals), key=vals.count)
        if st != g.state:
            return source(c, prefix, p, st)
    why = {}
    for i in idx:
        k = g.reason[i] or (f"flag:{g.flag[i]}" if g.flag[i] else "pass")  # a flagged keyframe passes the gate
        why[k] = why.get(k, 0) + 1
    picked = {g.take[i] for i in idx}
    best = {}   # take -> its keyframe with the highest base score, among the plan's population
    for i in np.flatnonzero(g.pop):
        if g.take[i] not in best or g.base[i] > g.base[best[g.take[i]]]:
            best[g.take[i]] = int(i)
    F = {i: look.measure(g.rows[i]["thumb"]) for i in best.values()}
    val = {"base": lambda i: g.base[i], "keeper": lambda i: g.keeper[i], "sharp": lambda i: g.sharp_z[i],
           "motion": lambda i: g.rows[i]["motion"], "faces": lambda i: float((g.rows[i]["faces"] or 0) > 0),
           "luma": lambda i: g.rows[i]["luma"], "seconds": lambda i: g.dur[i],
           "close": lambda i: float(g.size[i] >= 2), **{k: (lambda i, k=k: F[i] and F[i][k]) for k in ("sat", "warm", "contrast", "empty")}}
    pick = {}
    for k, fn in val.items():
        x = [fn(i) for t, i in best.items() if t in picked]
        y = [fn(i) for t, i in best.items() if t not in picked]
        x, y = [v for v in x if v is not None], [v for v in y if v is not None]
        if x and y:
            pick[k] = {"over": round(_u(np.asarray(x, float), np.asarray(y, float)) / (len(x) * len(y)), 3),
                       "picked": round(float(np.median(x)), 4), "unpicked": round(float(np.median(y)), 4)}
    takes, first = [g.take[i] for i in idx], {}
    for t, r in zip(g.take, g.rows):   # a take's earliest copy is the one most likely to carry its capture time
        first[t] = min(first.get(t, np.inf), r["mtime"] or np.inf)
    when = [first[g.take[i]] - (g.rows[i]["duration"] or 0) + g.rows[i]["t"] for i in idx]
    back = [t in takes[:k - 1] and takes[k - 1] != t for k, t in enumerate(takes) if k]
    v0, v1 = p["rows"][0].get("vm"), p["rows"][-1].get("vm")
    return {"matched": len(idx), "shots": len(p["rows"]), "state": g.state, "takes": {"picked": len(picked), "of": len(best)},
            "gate": dict(sorted(why.items(), key=lambda kv: -kv[1])), "pick": pick,
            "order": {"rho": round(_spearman(np.arange(len(when)), when), 3),
                      "forward": round(float(np.mean(np.diff(when) > 0)), 3) if len(when) > 1 else None,
                      "back_to_take": round(float(np.mean(back)), 3) if back else None,
                      "returns": bool(v0 is not None and v1 is not None and len(p["rows"]) > 2 and float(v0 @ v1) >= RETURN_COS)}}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m footage_index.hand", description="Learn a cut profile from finished videos.")
    ap.add_argument("name", help="the profile's name: lowercase words and hyphens")
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--groups", help="a JSON file {video path: label}; drafts and reframes of one piece share a label")
    ap.add_argument("--source", metavar="PREFIX", help="the shoot every video was cut from: adds picks and order to each piece")
    ap.add_argument("--no-vectors", action="store_true", help="skip SigLIP: cuts only (no dissolves), no scale or jump-cut reading, no --source")
    ap.add_argument("--backend", choices=shotlist.BACKENDS, default="pyscenedetect")
    a = ap.parse_args(argv)
    groups = None
    if a.groups:
        with open(a.groups, encoding="utf-8") as f:
            groups = json.load(f)
    try:
        prof, path, ps = learn(a.videos, a.name, groups, not a.no_vectors, a.backend)
        if a.source and not a.no_vectors:
            from . import store
            c = store.connect(readonly=True)
            for p, row in zip(ps, prof["by_piece"]):
                row["source"] = source(c, a.source, p)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(prof, f, indent=1)
    except (ValueError, dc.CheckError, dc.ToolMissing) as e:
        print(e, file=__import__("sys").stderr)
        return 1
    print(f"{prof['pieces']} pieces in {prof['groups']} groups, {prof['cuts']} cuts ({prof['jumps']} jumps inside a take)")
    for e, s in prof["slot_s"].items():
        print(f"  {e:8s} " + (f"median shot {s['median']} s ({s['lo']} to {s['hi']}) over {s['groups']} groups, {s['shots']} shots" if s else "no piece"))
    for t, s in prof["join"]["random"].items():
        print(f"  join {t:8s} alike {s['alike']:.2f} ({s['lo']:.2f} to {s['hi']:.2f}) {s['direction']:6s} over {s['cuts']} cuts, {s['groups']} groups")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
