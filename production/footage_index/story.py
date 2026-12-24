"""A story from one shoot's pictures alone (no speech): what the passing shots of every camera-original colour state, in
capture order, can carry. A shoot is one folder prefix, or a list of them (card folders that share no parent) read as one.

Measured: scenes (runs of takes split at a long pause or a change of picture), six story shapes each with a 0-1 strength and
its evidence, a mode (energy and tone) that sets pacing, how well one shot follows another (join: the pictures, and the
camera's movement where motion.shot can read it), and the order of picks that fits a shape best. Four shapes are "found": the gradient exists in capture order and beats shuffled scene orders
(journey: the pictures drift; approach: the framing moves between wide and close; day-arc: the light rises and falls;
transformation: a before and an after). Two are "built": the supply exists and an editor could impose the shape (return,
parallel). Nothing is stored per shot; the clock reads clips.captured_at where the index holds it; find and plan write
only under <edits_dir>.

The constants are starting values. The scene split (GAP_MIN_S, MAD_K), the clock's overlap bar, the duplicate bar and
the tone, return and thread values were moved after one read of ten real shoots; the rest have been read on none."""
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import edit, gate as G, look, motion, search, sheet, shoot, store

MIN_SHOTS = 12          # gated shots a shoot needs before anything is tested
CLOCK_TRUST = 0.9       # the clock is "capture" when this share of takes has a stored capture time; file times are tried
                        # when this share has a camera original as its earliest copy
OVERLAP_MAX = 0.05      # ... and under this share of takes starts before the one before it ended: one camera cannot overlap
                        # itself (real clocks read 0 to 1 percent, copy times 27 to 100)
GAP_MIN_S = 300.0       # a pause shorter than this never starts a scene
MAD_K = 0.0             # a boundary is a gap, or a change of picture, this many scaled MADs over the shoot's median (0: over the median)
WIN = 3                 # takes each side of a boundary that are averaged to measure the change of picture
EMB_MIN = 0.15          # 1 - cosine across a boundary must be at least this
SCENE_MIN = 2           # takes in a scene; a smaller one joins the neighbour it looks more like
MAX_SCENES = 24         # more scenes than this are merged, the most alike neighbours first
THREAD_COS, THREAD_SCENES = 0.85, 3   # takes this alike are one recurring picture; it is reported when in this many scenes
N_PERM, ALPHA = 2000, 0.05 / 4      # shuffled scene orders per test; four order tests share the 5 percent
NEED = {"journey": 6, "approach": 6, "day-arc": 7, "transformation": 10, "return": 4, "parallel": 6}   # scenes
EFFECT_MIN = {"journey": 0.3, "approach": 0.5, "day-arc": 0.6, "transformation": 0.4}   # a found shape's effect floor
ARM, SIDE = 3, 4        # scenes each side of a day arc's apex, and of a transformation's split
RETURN_COS, RETURN_HI, RETURN_MARGIN = 0.85, 0.95, 0.10   # a return's cosine: floor, full strength, lead over the scenes between
PARALLEL_LO, PARALLEL_HI = 0.08, 0.25   # within-kind minus across-kind cosine: no parallel under LO, full strength at HI
BUILT_MIN = 0.5         # a built shape is offered at this strength or more
DAY, NIGHT = "bright midday daylight", "a night scene"   # text probes; their difference is the picture's own word on light
ENERGY_HI, ENERGY_LO = 0.6, 0.35    # energy at HI or more is kinetic, at LO or less quiet
SLOT_S = {"quiet": 3.5, "even": 2.2, "kinetic": 1.2}   # seconds a slot runs in each energy
WARM_MIN, SAT_MIN, STARK_CONTRAST, SAT_LOW = 12.0, 12.0, 60.0, 5.0     # Lab units
MIN_SHOT_S = 0.8        # the shortest slot a story plan lays
POOL_K = 3              # takes per scene offered to the order search (more when fewer cannot fill the slots)
DUP_COS = 0.93          # two shots this alike are near-copies (frames of one take read 0.93 and up): the join is 0 whatever their scale
MIN_SLOTS = 4           # an order of fewer picks than this is not offered
JOIN_W, BASE_W = 1.0, 0.15   # the weight of a join, and of a pick's gate score, against a slot's fit
WEIGHT_CONF = 0.5       # both shots' visual weight must be this sure before its position counts in a join
# Each term's share of a join's match. "move" (motion.direction_term) is a starting value, read on no shoot. The four
# picture terms are 0.25, 0.30, 0.25 and 0.20 scaled by 0.87, so a join with no measured move scores as it did without it.
JOIN_WEIGHTS = {"eye": 0.2175, "scale": 0.261, "colour": 0.2175, "graphic": 0.174, "move": 0.13}
MOVE_LANES = 4          # decodes at once when the order search's candidates are measured for camera movement
LUMA_SPAN, WARM_SPAN = 0.25, 20.0   # a difference this large reads as fully different
SHEET_PER, SHEET_W = 6, 192   # shots on a scene's sheet, and the width in px of a cell on the scene and option sheets

FOUND, BUILT = ("journey", "approach", "day-arc", "transformation"), ("return", "parallel")
_ramp = shoot._ramp


def _unit(v):
    return v / (np.linalg.norm(v) or 1.0)


def _z(x):
    """z-scores; a constant column becomes zeros."""
    x = np.asarray(x, np.float64)
    return (x - x.mean()) / x.std() if x.std() > 1e-9 else np.zeros(len(x))


def _rank(a):
    """Average ranks along the last axis (ties share a rank)."""
    a = np.asarray(a, np.float64)
    return (a[..., :, None] > a[..., None, :]).sum(-1) + ((a[..., :, None] == a[..., None, :]).sum(-1) + 1) / 2


def _corr(a, y):
    """Pearson correlation of each row of a (its last axis) with y; 0 where either side is constant."""
    a, y = a - a.mean(-1, keepdims=True), y - np.mean(y)
    den = np.sqrt((a * a).sum(-1) * (y * y).sum())
    return np.where(den > 1e-12, (a * y).sum(-1) / np.maximum(den, 1e-12), 0.0)


def _spearman(x, y):
    """Pearson correlation of average ranks; 0 when either side is constant."""
    return float(_corr(_rank(x), _rank(y)))


def _natural(s):
    """Sort key in which digit runs compare as numbers (clip2 before clip10)."""
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]


def _size(s):
    """The name of a scale class (0 wide, 0.5 medium, 1 close)."""
    return "wide" if s < 0.25 else "medium" if s < 0.75 else "close"


class Pool:
    """Story's population: every camera-original colour state of a shoot, each gated against its own state's statistics
    (one Gate per state), one copy per take across states; a proxy comes in only for a take that has no original, and a
    render ("graded") never does beside an original state: a finished edit under the prefix is no take, has no capture
    time and would cost the clock its trust. A shoot with no original state at all is read from whatever it has. Every row
    left out has a reason, so shots = passes + rejects. A named state gives that state alone, as a Gate would. Every gate holds the same rows in the same order, so
    an index into the pool is an index into each; the pool presents what story and look read of a Gate (rows, V, ok, base,
    take, state_of, dur, size, zt, summary), plus captured, {clip id: stored capture time}. prefix may be a tuple of
    folders: they are one population (store.under selects the rows), and self.prefix keeps the form."""

    def __init__(self, c, prefix, state=None, exclude=None):
        first = G.Gate(c, prefix, state, exclude)
        self.prefix, self.n, self.rows, self.V, self.take, self.dur = first.prefix, first.n, first.rows, first.V, first.take, first.dur
        self.state_of, self.zcache = np.array(first.state_of, object), {}
        # camera originals first, the state with the most shots leading; then the rest, for takes no original holds
        names = [first.state] if state or not first.n else sorted(
            first.states, key=lambda k: (not k.startswith("original:"), -first.states[k]["unique"], k))
        if names[0].startswith("original:"):
            names = [k for k in names if k != "graded"]
        rank, own = {k: q for q, k in enumerate(names)}, {}  # own: the state each take is drawn from
        for i in range(self.n):
            k, t = first.state_of[i], first.take[i]
            if first.reason[i] not in ("excluded", "derived") and k in rank and rank[k] < rank.get(own.get(t), len(rank)):
                own[t] = k
        takes = {r["clip_id"]: t for r, t in zip(first.rows, first.take)}  # worked out once: same_take is the slow part
        self.gates = {k: first if k == first.state else G.Gate(c, prefix, k, exclude, takes) for k in names if k in own.values()}
        self.first, self.reason, self.flag = first, list(first.reason), list(first.flag)
        self.ok, self.base, self.size = np.zeros(self.n, bool), np.array(first.base, np.float64), np.array(first.size)
        for k, g in self.gates.items():
            m = self.state_of == k
            self.ok[m], self.base[m], self.size[m] = g.ok[m], g.base[m], g.size[m]
            for i in np.flatnonzero(m):
                self.flag[i] = g.flag[i]  # judged against its own state's spread
                self.reason[i] = g.reason[i] if own.get(self.take[i]) == k else self.reason[i] or "other_state"
        self.ok &= np.array([r is None for r in self.reason], bool)
        # a row of a state that gives the pool nothing (the first gate's own, when it owns no take; a render) is another state's
        self.reason = [r or (None if ok else "other_state") for r, ok in zip(self.reason, self.ok)]
        self.states = {k: n for k in self.gates if (n := int(self.ok[self.state_of == k].sum()))}  # gated shots each state gives
        self.state = "mixed" if len(self.states) > 1 else next(iter(self.states), first.state)
        self.captured = {cid: t for cid, (t, _) in store.capture_times(c, self.prefix).items()}

    def gate(self, i):
        """The Gate that row i was judged by (the first one, for a row of a state no take is drawn from)."""
        return self.gates.get(self.state_of[i], self.first)

    def zt(self, text):
        """Each row's z-scored similarity to a text probe, against its own state's population."""
        if text not in self.zcache:
            z = np.array(self.first.zt(text), np.float64)
            for k, g in self.gates.items():
                z[self.state_of == k] = g.zt(text)[self.state_of == k]
            self.zcache[text] = z
        return self.zcache[text]

    def summary(self):
        return {"prefix": self.prefix, "shots": self.n, "passes": int(self.ok.sum()), "state": self.state,
                "rejects": G.tally(self.reason), "flags": G.tally(f for f, ok in zip(self.flag, self.ok) if ok), "states": self.states}


def _takes(g):
    """(takes in order, clock). A take is a take key with at least one gated shot (g: a Pool, or a Gate, which has no
    stored capture times). clock is "capture" when CLOCK_TRUST of the takes have a stored capture time (the earliest among
    a take's copies that are not renders: a render's container says when it was rendered); else "file times" when the
    files' own times can be trusted (a take's time is its EARLIEST copy's mtime among all rows, less its length: the gate
    keeps the newest copy, the one most likely to carry a copy time; CLOCK_TRUST of those earliest copies must be camera
    originals, and under OVERLAP_MAX of the takes may start before the one before it ended); else "names" (file-name
    order, gaps unknown)."""
    first, shot, by, cap = {}, {}, {}, getattr(g, "captured", {})
    for i, r in enumerate(g.rows):
        k, t = g.take[i], cap.get(r["clip_id"])
        if r["mtime"] is not None and (k not in first or r["mtime"] < g.rows[first[k]]["mtime"]):
            first[k] = i
        if t is not None and g.state_of[i] != "graded":
            shot[k] = min(shot.get(k, t), t)
    for i in np.flatnonzero(g.ok):
        by.setdefault(g.take[i], []).append(int(i))
    takes = []
    for key, idx in by.items():
        idx.sort(key=lambda i: g.rows[i]["t"])
        best, e = max(idx, key=lambda i: (g.flag[i] not in G.PUSH, g.base[i])), first.get(key)  # a keyframe not flagged motion or keeper first
        dur = float(g.dur[best])
        takes.append({"key": key, "shots": idx, "vec": _unit(g.V[idx].mean(axis=0)), "dur": dur, "best": best,
                      "rel": g.rows[best]["relpath"], "start": shot.get(key), "file": None if e is None else g.rows[e]["mtime"] - dur,
                      "trusted": e is not None and g.state_of[e].startswith("original:")})
    takes.sort(key=lambda t: _natural(t["rel"]))
    timed = lambda: sorted(takes, key=lambda t: (t["start"], _natural(t["rel"])))
    if takes and sum(t["start"] is not None for t in takes) >= CLOCK_TRUST * len(takes):
        for q, t in enumerate(takes):  # a take with no capture time sits right after the one before it by file name
            if t["start"] is None and q and takes[q - 1]["start"] is not None:
                t["start"] = takes[q - 1]["start"] + takes[q - 1]["dur"]
        for q in range(len(takes) - 2, -1, -1):  # ... or right before the one after it, at the head of the list
            if takes[q]["start"] is None:
                takes[q]["start"] = takes[q + 1]["start"] - takes[q]["dur"]
        return timed(), "capture"
    if takes and all(t["file"] is not None for t in takes) and sum(t["trusted"] for t in takes) >= CLOCK_TRUST * len(takes):
        for t in takes:
            t["start"] = t["file"]
        out = timed()
        early = sum(b["start"] < a["start"] + a["dur"] for a, b in zip(out, out[1:]))
        if early < OVERLAP_MAX * max(len(out) - 1, 1):  # files copied together carry the copy's times, and those overlap
            return out, "file times"
    return takes, "names"


def _over(x):
    """The value a member of x must pass to stand out: MAD_K scaled MADs over the median."""
    return np.median(x) + MAD_K * 1.4826 * np.median(np.abs(x - np.median(x)))


def _thread(g, groups, S):
    """A recurring picture: greedy clusters, in order, of the takes framed medium or closer; the one in the most scenes,
    when that is THREAD_SCENES or more. It is shown to a person. It never drives order."""
    leaders, seen = [], []  # each cluster's first take vector, and {scene index: its first take there}
    for k, grp in enumerate(groups):
        for t in grp:
            if np.median(np.asarray(S["scale"])[t["shots"]]) < 0.5:
                continue
            sims = [float(v @ t["vec"]) for v in leaders]
            j = int(np.argmax(sims)) if sims else -1
            if j < 0 or sims[j] < THREAD_COS:
                leaders.append(t["vec"]); seen.append({})
                j = len(leaders) - 1
            seen[j].setdefault(k, t)
    best = max(seen, key=len, default={})
    return {"scenes": len(best), "of": len(groups), "shots": [g.rows[t["best"]]["id"] for t in best.values()]} \
        if len(best) >= THREAD_SCENES else None


def scenes(g, F, S, caps=None):
    """(scenes, info). F: look.features(g); S: look.scale(c, g); caps: {shot id: caption dict}, for each scene's words (all
    None without it). A scene is a run of takes, never part of one. "shots" are indices into g.rows; "medoid" is a shot id."""
    takes, clock = _takes(g)
    n = len(takes)
    cut = np.zeros(max(n - 1, 0), bool)  # cut[k]: a scene ends after take k
    if n > 1:
        if clock != "names":
            gap = np.array([max(0.0, takes[k + 1]["start"] - (takes[k]["start"] + takes[k]["dur"])) for k in range(n - 1)])
            cut |= (gap >= GAP_MIN_S) & (np.log1p(gap) > _over(np.log1p(gap)))
        V = np.stack([t["vec"] for t in takes])
        e = np.array([1 - float(_unit(V[max(0, k - WIN + 1):k + 1].mean(axis=0)) @ _unit(V[k + 1:k + 1 + WIN].mean(axis=0)))
                      for k in range(n - 1)])
        for k in np.flatnonzero((e >= EMB_MIN) & (e > _over(e))):
            lo = max(0, k - 2)
            cut[k] |= lo + int(np.argmax(e[lo:k + 3])) == k  # the largest within two positions either side, first on a tie
    groups, cur = [], []
    for k, t in enumerate(takes):
        cur.append(t)
        if k == n - 1 or cut[k]:
            groups.append(cur)
            cur = []
    cen = lambda grp: _unit(g.V[[i for t in grp for i in t["shots"]]].mean(axis=0))
    while len(groups) > 1 and any(len(x) < SCENE_MIN for x in groups):
        k = next(i for i, x in enumerate(groups) if len(x) < SCENE_MIN)
        left = float(cen(groups[k]) @ cen(groups[k - 1])) if k else -np.inf
        right = float(cen(groups[k]) @ cen(groups[k + 1])) if k + 1 < len(groups) else -np.inf
        k -= left >= right
        groups[k:k + 2] = [groups[k] + groups[k + 1]]
    while len(groups) > MAX_SCENES:
        cs = [cen(x) for x in groups]
        k = int(np.argmax([float(cs[i] @ cs[i + 1]) for i in range(len(groups) - 1)]))
        groups[k:k + 2] = [groups[k] + groups[k + 1]]

    med = lambda vals: float(np.median(v)) if (v := [x for x in vals if x is not None]) else None
    scale, out = np.asarray(S["scale"], np.float64), []
    for k, grp in enumerate(groups):
        idx, c0 = [i for t in grp for i in t["shots"]], cen(grp)
        mix, words = {"wide": 0, "medium": 0, "close": 0}, {}
        for i in idx:
            mix[_size(scale[i])] += 1
        for key in ("setting", "time_of_day", "light"):
            vals = [v for i in idx if (v := ((caps or {}).get(g.rows[i]["id"]) or {}).get(key))]
            words[key] = max(dict.fromkeys(vals), key=vals.count) if vals else None
        out.append({"n": k + 1, "takes": [t["key"] for t in grp], "shots": idx,
                    "t0": float(grp[0]["start"]) if clock != "names" else None,
                    "t1": float(max(t["start"] + t["dur"] for t in grp)) if clock != "names" else None,
                    "centroid": c0, "luma": med(g.rows[i]["luma"] for i in idx),
                    **{key: med(F[i][key] if F[i] else None for i in idx) for key in ("sat", "warm", "contrast")},
                    "scale": float(np.median(scale[idx])), "scale_mix": mix, "words": words,
                    "medoid": g.rows[idx[int(np.argmax(g.V[idx] @ c0))]]["id"]})
    return out, {"clock": clock, "takes": n, "thread": _thread(g, groups, S)}


def _col(sc, key):
    """One value per scene, as an array."""
    # shortcut: a scene with no value takes the median of the others, drop such scenes from the test when unreadable
    # thumbnails prove common
    v = np.array([np.nan if s[key] is None else s[key] for s in sc], np.float64)
    return np.where(np.isnan(v), np.nanmedian(v) if np.isfinite(v).any() else 0.0, v)


def _perms(n):
    """Scene orders: the real one (row 0), then N_PERM shuffles. Seeded, so results repeat."""
    rng = np.random.default_rng(0)
    return np.vstack([np.arange(n), rng.permuted(np.tile(np.arange(n), (N_PERM, 1)), axis=1)])


def _arc(light, P):
    """(score, apex index, sign) for each scene order in P (rows of indices into light, one value per scene). For an apex
    with ARM scenes each side and a sign (1 a bright middle, -1 a dark one) the signed light must rise to the apex and fall
    after it (rank correlation with position over 0 on the left arm, under 0 on the right); the score is then its rank
    correlation with nearness to the apex. The best valid one, 0 when none is valid (so a ramp scores 0)."""
    n, k = len(light), np.arange(len(light))
    # Compared once; an order only indexes the table. cum[o, i, j] + 0.5 is the rank of order o's scene i among its first j + 1.
    more = (light[:, None] > light[None, :]) + 0.5 * (light[:, None] == light[None, :])
    cum = np.cumsum(more[P[:, :, None], P[:, None, :]], axis=2)
    best, apex, sign = np.zeros(len(P)), np.zeros(len(P), int), np.ones(len(P), int)
    for a in range(ARM, n - ARM):
        up, down = _corr(cum[:, :a + 1, a], k[:a + 1]), _corr(cum[:, a:, -1] - cum[:, a:, a - 1], k[a:])
        score = _corr(cum[:, :, -1], _rank(-np.abs(k - a)))
        for sg in (1, -1):
            s = np.where((sg * up > 0) & (sg * down < 0), sg * score, 0.0)
            better = s > best
            best, apex, sign = np.where(better, s, best), np.where(better, a, apex), np.where(better, sg, sign)
    return best, apex, sign


def _split(Z):
    """(value, scenes before the split) per order of Z (orders x scenes x measures): the best two-part split with SIDE
    scenes each side, as the share of all the scenes' variation that the difference between the two parts' means explains."""
    n, s = Z.shape[1], np.arange(SIDE, Z.shape[1] - SIDE + 1)
    cs = np.cumsum(Z, axis=1)
    diff = cs[:, s - 1] / s[:, None] - (cs[:, -1:] - cs[:, s - 1]) / (n - s)[:, None]
    val = (s * (n - s) / n) * (diff ** 2).sum(-1) / (Z[0] ** 2).sum()
    return val.max(axis=1), s[val.argmax(axis=1)]


def shapes(g, sc, info, S):
    """{name: {"strength", "kind", "p", "n", "evidence", "detail"}} for all six shapes, always. A shape that cannot be tested
    has strength 0 and one sentence saying why. The order tests work on one value per scene, never per shot (neighbouring
    keyframes are near copies): p = (1 + shuffled orders that do at least as well) / (N_PERM + 1)."""
    n, out = len(sc), {}

    def put(name, strength=0.0, evidence="", p=None, detail=None):
        out[name] = {"strength": round(float(strength), 3), "kind": "found" if name in FOUND else "built",
                     "p": None if p is None else round(p, 4), "n": n, "evidence": [evidence], "detail": detail or {}}

    def test(name, stats, what, said, detail):
        """Settle one order test. stats: the statistic for the real order, then for each shuffle."""
        effect, hits = max(float(stats[0]), 0.0), int((stats[1:] >= stats[0] - 1e-9).sum())
        p, tally = (1 + hits) / len(stats), f"{hits} of {len(stats) - 1} shuffled orders did as well"
        if p > ALPHA:
            return put(name, 0, f"not found: {what} {effect:.2f}, and {tally} (p {p:.3f}; it must be {ALPHA:g} or less)",
                       p, detail)
        if effect < EFFECT_MIN[name]:
            return put(name, 0, f"not found: {what} {effect:.2f} is under {EFFECT_MIN[name]:g} ({tally})", p, detail)
        put(name, effect, f"{said} ({what} {effect:.2f}; {tally}).", p, detail)

    why = {k: f"untested: {n} scenes, needs {NEED[k]}" for k in NEED if n < NEED[k]}
    if info["clock"] == "names":
        why.setdefault("day-arc", "untested: capture times are not trusted")
    if not S["measurable"]:
        why.setdefault("approach", f"untested: shot scale is not measurable here ({S['note']})")
    for name, text in why.items():
        put(name, 0, text)
    if n < 2:
        return {k: out[k] for k in FOUND + BUILT}
    P, k = _perms(n), np.arange(n)
    C = np.stack([s["centroid"] for s in sc]).astype(np.float64)
    Cos, iu = C @ C.T, np.triu_indices(n, 1)

    if "journey" not in why:  # a Mantel test: are scenes further apart in order further apart in picture
        Rm = np.zeros((n, n))
        Rm[iu] = _rank(1 - Cos[iu])
        Rm += Rm.T
        test("journey", _corr(Rm[P[:, iu[0]], P[:, iu[1]]], _rank(iu[1] - iu[0])), "rank correlation",
             f"pictures drift steadily across {n} scenes", {})
        if out["journey"]["strength"]:
            out["journey"]["evidence"][0] += " This measures the pictures changing, not the place."
    if "approach" not in why:
        rho = _corr(_rank(_col(sc, "scale"))[P], k)
        d = "approach" if rho[0] > 0 else "withdrawal"
        test("approach", np.abs(rho), "rank correlation",
             f"the framing moves from {'wide to close' if d == 'approach' else 'close to wide'} across {n} scenes",
             {"direction": d})
        if S["agree"] is None:  # too few captions to check the probe: the test ran on its word alone
            out["approach"]["evidence"][0] += " Shot scale is unchecked here: too few captions to test the size probe against."
    if "day-arc" not in why:
        dn = g.zt(DAY) - g.zt(NIGHT)
        light = _z(_col(sc, "luma")) + _z([float(np.median(dn[s["shots"]])) for s in sc])
        score, apex, sign = _arc(light, P)
        mid = "bright" if sign[0] > 0 else "dark"
        at = sc[int(apex[0])]["n"]
        test("day-arc", score, "fit to an arc", f"the light rises to scene {at} and falls away" if mid == "bright" else
             f"the light falls to scene {at} and comes back",
             {"apex": at, "middle": mid} if score[0] > 0 else {})  # no arm rises and falls: there is no apex to name
    if "transformation" not in why:
        names = ("light", "colour", "warmth", "contrast")
        Z = np.stack([_z(_col(sc, key)) for key in ("luma", "sat", "warm", "contrast")], axis=1)
        if not Z.any():
            put("transformation", 0, "not found: the scenes do not differ in light, colour, warmth or contrast")
        else:
            val, at = _split(Z[P])
            s = int(at[0])
            what = names[int(np.argmax(np.abs(Z[:s].mean(axis=0) - Z[s:].mean(axis=0))))]
            test("transformation", val, "share of the scenes' variation",
                 f"the {what} shifts after scene {sc[s - 1]['n']} of {n}", {"after_scene": sc[s - 1]["n"], "what": what})
    if "return" not in why:
        best = None
        for i in range(n):
            for j in range(i + -(-n // 2), n):
                between = float(np.median(Cos[i, i + 1:j]))
                if Cos[i, j] >= RETURN_COS and Cos[i, j] - between >= RETURN_MARGIN and (best is None or Cos[i, j] > best[0]):
                    best = (float(Cos[i, j]), i, j, between)
        if best is None:
            put("return", 0, f"none: no scene looks like one half the shoot or more before it (cosine {RETURN_COS:g} or more, "
                             f"and {RETURN_MARGIN:g} over the scenes between them)")
        else:
            cos, i, j, between = best
            put("return", _ramp(cos, RETURN_COS, RETURN_HI),
                f"scene {sc[j]['n']} looks like scene {sc[i]['n']} (cosine {cos:.2f}, against {between:.2f} for the scenes "
                "between them). This is a picture that comes back, not an order the day had.",
                detail={"open": sc[i]["n"], "close": sc[j]["n"]})
    if "parallel" not in why:  # 2-means on the scene centroids, seeded with the farthest pair
        cen, lab = C[list(np.unravel_index(int(np.argmin(Cos)), Cos.shape))], np.zeros(n, int)
        for _ in range(10):
            lab = np.argmax(C @ cen.T, axis=1)
            if lab.all() or not lab.any():
                break
            cen = np.stack([_unit(C[lab == q].mean(axis=0)) for q in (0, 1)])
        lab = lab ^ lab[0]  # kind a is the first scene's
        same, n1 = lab[iu[0]] == lab[iu[1]], int((lab == 0).sum())
        if same.all():
            put("parallel", 0, "none: the scenes do not fall into two kinds of picture")
        else:
            inside, across = float(Cos[iu][same].mean()), float(Cos[iu][~same].mean())
            turns = int((lab[1:] != lab[:-1]).sum())
            put("parallel", 2 * min(n1, n - n1) / n * _ramp(inside - across, PARALLEL_LO, PARALLEL_HI)
                * _ramp(turns / (n - 1), 0.3, 0.7),
                f"two kinds of picture, {n1} scenes and {n - n1} (cosine {inside:.2f} inside a kind, {across:.2f} across), changing "
                f"{turns} times over {n - 1} scene changes. This is a pattern an editor could build, not an order the day had.",
                detail={"a": [sc[i]["n"] for i in np.flatnonzero(lab == 0)], "b": [sc[i]["n"] for i in np.flatnonzero(lab == 1)]})
    return {name: out[name] for name in FOUND + BUILT}


def mode(g, F):
    """Energy (how much moves, how short the takes run) and tone (the thumbnails' colour), over the gated shots. Energy sets
    the seconds a slot runs."""
    idx = [int(i) for i in np.flatnonzero(g.ok)]
    moving = sum((g.rows[i]["motion"] or 0) >= shoot.MOVING for i in idx) / max(len(idx), 1)  # a null motion counts as still
    take_s = float(np.median(list({g.take[i]: g.dur[i] for i in idx}.values()))) if idx else 0.0
    e = (_ramp(moving, 0.2, 0.8) + (_ramp(1 / take_s, 1 / 20, 1 / 4) if take_s else 0.0)) / 2
    energy = "kinetic" if e >= ENERGY_HI else "quiet" if e <= ENERGY_LO else "even"
    med = lambda key: float(np.median(v)) if (v := [F[i][key] for i in idx if F[i]]) else None
    warm, sat, contrast = med("warm"), med("sat"), med("contrast")
    tone = "plain" if warm is None else "warm" if warm >= WARM_MIN and sat >= SAT_MIN else \
        "stark" if contrast >= STARK_CONTRAST and sat < SAT_LOW else "plain"
    return {"energy": energy, "tone": tone, "name": f"{energy}-{tone}", "slot_s": SLOT_S[energy],
            "evidence": [f"{moving:.0%} of shots moving and a median take of {take_s:.1f} s: energy {e:.2f}, {energy}",
                         "no thumbnail could be measured, so the tone is plain" if warm is None else
                         f"median warmth {warm:.1f}, colour {sat:.1f} and contrast {contrast:.1f} (Lab units): {tone}"]}


def join(i, j, g, F, S, boundary, moves=None):
    """How well shot j follows shot i (indices into g.rows), 0 to 1. Each term is a sameness in 0..1 and is skipped when its
    inputs are missing. Inside a scene the join is the terms' weighted mean; at a boundary it may instead be a contrast (two
    picture terms opposed while one holds). A jump cut (the same scale class of a like picture), a near-copy (DUP_COS,
    whatever the scale: scale flips between its sources inside one framing) and two shots of one take score 0.
    moves: {row index: motion.shot's result}; the "move" term counts only when both shots were measured."""
    si, sj, cos = float(S["scale"][i]), float(S["scale"][j]), float(g.V[i] @ g.V[j])
    if g.take[i] == g.take[j] or cos >= DUP_COS or (si == sj and cos >= edit.MAX_COS):
        return 0.0
    a, b, t, col = F[i], F[j], {}, []
    if a and b and min(a["weight_conf"], b["weight_conf"]) >= WEIGHT_CONF:
        t["eye"] = 1 - min(1.0, float(np.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"])) / 0.5)
    if S["measurable"]:
        t["scale"] = {0.5: 1.0, 1.0: 0.6}.get(abs(si - sj), 0.5)  # one step of scale reads best, none reads as a near jump
    if a and b:
        if np.any(a["hue"]) and np.any(b["hue"]):
            col.append(float(np.minimum(a["hue"], b["hue"]).sum()))
        col.append(1 - min(1.0, abs(a["warm"] - b["warm"]) / WARM_SPAN))
        if np.any(a["ori"]) and np.any(b["ori"]):
            t["graphic"] = float(np.minimum(a["ori"], b["ori"]).sum())
    if g.rows[i]["luma"] is not None and g.rows[j]["luma"] is not None:
        col.append(1 - min(1.0, abs(g.rows[i]["luma"] - g.rows[j]["luma"]) / LUMA_SPAN))
    if col:
        t["colour"] = sum(col) / len(col)
    move = motion.direction_term(moves.get(i), moves.get(j)) if moves else None
    if move is not None:
        t["move"] = move
    if not t:
        return 0.0
    match = sum(JOIN_WEIGHTS[key] * v for key, v in t.items()) / sum(JOIN_WEIGHTS[key] for key in t)
    v = sorted(x for key, x in t.items() if key != "move")  # a contrast is of the picture: a turn of direction is not one
    if boundary and len(v) >= 3:
        match = max(match, (2 - v[0] - v[1]) / 2 * v[-1])
    return float(match)


def _move(r):
    """motion.shot of a shot row, None when it cannot be read for any reason: the join then goes without the term."""
    try:
        return motion.shot(r)
    except (OSError, ValueError):
        return None


def _spine(sc, option):
    """The scenes in the order the shape plays them."""
    d = option.get("detail") or {}
    if option["shape"] == "return":
        return [s for s in sc if d["open"] <= s["n"] <= d["close"]]
    if option["shape"] == "parallel":
        a, b = ([s for s in sc if s["n"] in d[key]] for key in ("a", "b"))
        return [s for pair in zip(a, b) for s in pair] + a[len(b):] + b[len(a):]
    return list(sc)


def order(g, sc, F, S, option, n=8, moves=None):
    """The picks for one option ({"shape", "detail"}), one dict per slot: {"i" (index into g.rows), "shot_id", "scene", "fit",
    "join_in" (None for the first)}. Each scene offers the best shot of its POOL_K best takes that are long enough (of more
    when that cannot fill the slots, so a shoot of one scene or a few takes is still laid in order); an exact
    search over rising candidate indices (so no take twice, and the spine's order kept) maximises the slots' fit plus the
    joins between them. ValueError when fewer than MIN_SLOTS picks can be laid. moves: None, or a dict that is filled with
    motion.shot's result for each candidate of this pool not yet in it (no other shot is decoded) and given to join; one
    dict passed to every call reads a candidate once."""
    shape, d, spine = option["shape"], option.get("detail") or {}, _spine(sc, option)
    pool, bests = [], []  # (shot index, scene n, pos in 0..1 along the spine); each spine scene's usable takes' best shots
    for s in spine:
        by = {}
        for i in s["shots"]:
            by.setdefault(g.take[i], []).append(i)
        bests.append([b for b in (max(v, key=lambda i: g.base[i]) for v in by.values()) if g.dur[b] >= MIN_SHOT_S + edit.LEN_MARGIN])
    per = POOL_K
    while sum(min(per, len(b)) for b in bests) < n and any(len(b) > per for b in bests):
        per += 1
    for si, (s, best) in enumerate(zip(spine, bests)):
        keep = sorted(sorted(range(len(best)), key=lambda q: -g.base[best[q]])[:per])  # the best takes, in capture order
        for q, b in enumerate(keep):
            pos, cut = (si + (q + 0.5) / len(keep)) / len(spine), d.get("after_scene")
            if shape == "transformation":  # the split sits at the middle of the cut
                pos = pos * len(spine) / cut / 2 if si < cut else 0.5 + (pos * len(spine) - cut) / (len(spine) - cut) / 2
            pool.append((best[b], s["n"], pos))
    M, N = len(pool), min(n, len(pool))
    if N < MIN_SLOTS:
        raise ValueError(f"{M} take(s) long enough in {len(spine)} scene(s) for {n} slot(s); an order needs {MIN_SLOTS} or more")
    idx, scn, u = [p[0] for p in pool], [p[1] for p in pool], np.arange(N) / (N - 1)
    fit = 1 - np.abs(np.array([p[2] for p in pool])[None, :] - u[:, None])
    if shape == "approach":
        target = 1 - u if d.get("direction") == "withdrawal" else u
        fit = (fit + 0.5 * (1 - np.abs(np.asarray(S["scale"], np.float64)[idx][None, :] - target[:, None]))) / 1.5
    fit = fit + BASE_W * np.clip(G.z(g.base[idx]), -2, 2) / 2
    if shape == "return":  # the cut opens on the first picture and closes on the one that comes back
        fit[0, [s != d["open"] for s in scn]] = fit[-1, [s != d["close"] for s in scn]] = -np.inf
    if moves is not None:
        new = [i for i in dict.fromkeys(idx) if i not in moves]
        with ThreadPoolExecutor(MOVE_LANES) as lanes:
            moves.update(zip(new, lanes.map(lambda i: _move(g.rows[i]), new)))
    J = np.zeros((M, M))
    for p in range(M):
        for c in range(p + 1, M):
            J[p, c] = join(idx[p], idx[c], g, F, S, scn[p] != scn[c], moves)
    score, back = np.full((N, M), -np.inf), np.zeros((N, M), int)
    score[0] = fit[0]
    for k in range(1, N):
        for c in range(k, M):
            prev = score[k - 1, :c] + JOIN_W * J[:c, c]
            back[k, c] = int(np.argmax(prev))  # ties go to the lower index
            score[k, c] = fit[k, c] + prev[back[k, c]]
    c = int(np.argmax(score[-1]))
    if not np.isfinite(score[-1, c]):
        raise ValueError(f"no order of {N} picks opens on scene {d.get('open')} and closes on scene {d.get('close')}")
    picks = [c]
    for k in range(N - 1, 0, -1):
        picks.append(int(back[k, picks[-1]]))
    picks.reverse()
    return [{"i": int(idx[c]), "shot_id": g.rows[idx[c]]["id"], "scene": scn[c], "fit": round(float(fit[k, c]), 3),
             "join_in": round(float(J[picks[k - 1], c]), 3) if k else None} for k, c in enumerate(picks)]


def _line(shape, d, n, found):
    """An option's one-line story, from the facts. The calling agent may rewrite it after reading the sheets."""
    if shape == "journey":
        return f"The pictures change steadily from the first scene to the last across {n} scenes."
    if shape == "approach":
        return f"The framing moves from {'close to wide' if d['direction'] == 'withdrawal' else 'wide to close'} across {n} scenes."
    if shape == "day-arc":
        return (f"The light falls to scene {d['apex']} and comes back." if d["middle"] == "dark"
                else f"The light rises to scene {d['apex']} and falls away.")
    if shape == "transformation":
        return f"The {d['what']} shifts after scene {d['after_scene']}: a before and an after."
    if shape == "return":
        return f"Scene {d['close']} looks like scene {d['open']}: the cut can open and close on the same picture."
    if shape == "parallel":
        return "Two kinds of picture alternate: the cut can move between them."
    if found:
        return "The shoot in order, with the best joins."
    return "No story shape was found. This is the shoot in order, with the best joins."


def _captions(c, g):
    """{shot id: caption dict} for the shoot's captioned shots."""
    where, args = store.under(g.prefix)
    return {r[0]: json.loads(r[1]) for r in c.execute(
        "SELECT cap.shot_id, cap.data FROM captions cap JOIN shots s ON s.id = cap.shot_id JOIN clips cl ON cl.id = s.clip_id "
        f"WHERE {where}", args)}


def _name(prefix):
    """What an output folder is named after: the prefix, or the first of several plus "-and-N-more-<hash>", six hex digits
    of the whole sorted list, so two lists with one first folder and one count do not write over each other."""
    if isinstance(prefix, str):
        return prefix
    return f"{prefix[0].rstrip('/')}-and-{len(prefix) - 1}-more-{hashlib.sha1(chr(10).join(sorted(prefix)).encode()).hexdigest()[:6]}"


def _analyse(c, prefix, state=None, moves=True):
    """find's result, and what plan needs to lay an option: (gate, scenes, F, S, captions, mode, moves), None under MIN_SHOTS."""
    ps = list(dict.fromkeys(search.shoot_prefix(p, c) for p in ([prefix] if isinstance(prefix, str) else prefix)))
    if not ps:
        raise ValueError("a story needs a folder prefix")
    for p in ps:
        if not c.execute("SELECT 1 FROM clips WHERE substr(relpath, 1, ?) = ? LIMIT 1", (len(p), p)).fetchone():
            raise ValueError(f"no clip in the index is under {p}")
    prefix = ps[0] if len(ps) == 1 else tuple(ps)  # one folder stays a string all the way down, as before
    # every folder's exclude list holds over the whole pool
    g = Pool(c, prefix, state, {k: [x for p in ps for x in edit.load_exclude(p).get(k) or []] for k in ("shots", "takes")})
    d, gated, ctx, mv = edit.out_dir("story", _name(prefix)), int(g.ok.sum()), None, {} if moves else None
    gave = dict.fromkeys(ps, 0)  # gated shots by folder; a shot under two of them counts for the first
    for i in np.flatnonzero(g.ok):
        gave[next(p for p in ps if g.rows[i]["relpath"].startswith(p))] += 1
    res = {"story": 1, "prefix": prefix if len(ps) == 1 else ps, "prefixes": gave, "state": g.state, "states": g.states, "clock": None,
           "gated": gated, "dropped": g.summary()["rejects"], "gate": G.counts(g.summary()),
           "scale": None, "scenes": [], "thread": None, "shapes": {}, "found": False, "mode": None, "options": [], "skipped": [],
           "moves": None, "dir": d, "note": None}
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):  # an earlier run's sheets would sit beside this run's story.json as if they were its own
        if re.fullmatch(r"(scene-\d+|option-[A-Z])\.jpg", f):
            os.remove(os.path.join(d, f))
    if gated < MIN_SHOTS:
        res["note"] = f"{gated} shot(s) passed the gate; a story needs {MIN_SHOTS} or more"
    else:
        F, S, caps = look.features(g), look.scale(c, g), _captions(c, g)
        sc, info = scenes(g, F, S, caps)
        sh, md = shapes(g, sc, info, S), mode(g, F)
        found = any(sh[k]["strength"] > 0 for k in FOUND)
        for s in sc:
            G.contact([(g.rows[i]["thumb"], f"s{s['n']} {g.rows[i]['id']}") for i in sheet._pick(s["shots"], SHEET_PER)],
                      os.path.join(d, f"scene-{s['n']:02d}.jpg"), cols=SHEET_PER, width=SHEET_W)
        ranked = ([k for k in sorted(FOUND, key=lambda k: -sh[k]["strength"]) if sh[k]["strength"] > 0]
                  + [k for k in sorted(BUILT, key=lambda k: -sh[k]["strength"]) if sh[k]["strength"] >= BUILT_MIN] + ["order"])
        for shape in ranked:
            o = {"letter": "ABCDEFG"[len(res["options"])], "shape": shape, "kind": sh[shape]["kind"] if shape in sh else "order",
                 "strength": sh[shape]["strength"] if shape in sh else 0.0, "detail": sh[shape]["detail"] if shape in sh else {}}
            try:
                picks = order(g, sc, F, S, o, moves=mv)
            except ValueError as e:
                res["skipped"].append(f"{shape}: {e}")
                continue
            same = next((p["letter"] for p in res["options"] if p["picks"] == [q["shot_id"] for q in picks]), None)
            if same:  # shapes that share a spine can lay the same shots: one cut is one option, under its stronger name
                res["skipped"].append(f"{shape}: same cut as {same}")
                continue
            o.update(line=_line(shape, o["detail"], len(sc), found), picks=[p["shot_id"] for p in picks],
                     sheet=os.path.join(d, f"option-{o['letter']}.jpg"))
            G.contact([(g.rows[p["i"]]["thumb"], f"{k} s{p['scene']}") for k, p in enumerate(picks, 1)], o["sheet"],
                      cols=len(picks), width=SHEET_W)
            res["options"].append(o)
        res.update(clock=info["clock"], thread=info["thread"], shapes=sh, found=found, mode=md,
                   scale={"agree": None if S["agree"] is None else float(S["agree"]), "measurable": bool(S["measurable"]),
                          "note": str(S["note"])},
                   scenes=[{**{k: v for k, v in s.items() if k != "centroid"}, "shots": [g.rows[i]["id"] for i in s["shots"]]}
                           for s in sc])
        if moves:  # how many of the order search's candidates gave a camera movement
            res["moves"] = {"measured": sum(v is not None for v in mv.values()), "of": len(mv)}
        ctx = (g, sc, F, S, caps, md, mv)
    with open(os.path.join(d, "story.json"), "w") as f:
        json.dump(res, f, indent=1)
    return res, ctx


def find(c, prefix, state=None, moves=True):
    """Scenes, shapes, mode and lettered options for one shoot, also written to <edits_dir>/<shoot>-story/ (scene-NN.jpg,
    option-<letter>.jpg, story.json). found is True only when a found shape has strength. The last option is the shoot in
    order, and says so when nothing was found; a built shape of BUILT_MIN or more is offered either way. An option that
    lays the same shots as a stronger one is listed under skipped instead. "states" counts the gated shots each colour
    state gave ("state" is that state, or "mixed"). ValueError when no clip is under the prefix. Shot ids in the result
    are database shot ids. prefix may be a list of folders read as one shoot: "prefix" is then the list, the folder is
    named from the first plus "-and-N-more-<hash>" (_name), and "prefixes" always says how many gated shots each folder gave. moves=False
    leaves camera movement out of the joins; "moves" otherwise counts the order search's candidates that could be measured."""
    return _analyse(c, prefix, state, moves)[0]


def plan(c, prefix, pick, n=8, music=None, state=None, trim_mode="motion", moves=True):
    """(fills, folder, what was written) for one option of find, named by its letter or shape: a generated edit method (cuts
    only, no look, no beats) with its fills, written as edit.plan writes any plan, so check, swap and the draft renderer take
    it. The story's facts for each pick sit in fills["story"], keyed by shot id (edit.swap rebuilds a slot and would drop them).
    fills["state"] is "mixed" when the picks come from more than one colour state. For a list of folders fills["shoot"] is
    the first and fills["shoots"] all of them. A slot's move is motion's word for the shot where it was measured."""
    res, ctx = _analyse(c, prefix, state, moves)
    ps, want = list(res["prefixes"]), str(pick).strip().lower()
    o = next((o for o in res["options"] if want in (o["letter"].lower(), o["shape"])), None)
    if o is None:
        offered = ", ".join(f"{o['letter']} {o['shape']}" for o in res["options"]) or "nothing"
        raise ValueError(f"no story option {pick!r} for {', '.join(ps)}; offered: {offered}")
    g, sc, F, S, caps, md, mv = ctx
    picks = order(g, sc, F, S, o, n, mv)
    rows, slots = [edit.gate_row(c, g.gate(p["i"]), p["i"], 0.0, g.base[p["i"]]) for p in picks], []
    for k, (p, r) in enumerate(zip(picks, rows)):
        size, ends = _size(float(S["scale"][p["i"]])), k in (0, len(picks) - 1)
        moving, faces, cap = (r["motion"] or 0) >= shoot.MOVING, r["faces"] or 0, caps.get(r["id"]) or {}
        role = ("establishing" if k == 0 and size == "wide" else "closer" if k == len(picks) - 1 else
                "movement" if moving and not ends else "place" if size == "wide" else
                ("group" if faces >= 2 else "figure") if size == "medium" else "face" if faces else "detail")
        # no slot of a story method has an effect, so no take owes the next slot a handle (edit._handle is 0 below)
        seconds = md["slot_s"] * (1.4 if ends else 1.0) * (0.8 if size == "close" else 1.0)
        # the take's room is floored to the hundredth: rounded up, the slot would outrun the room the motion trim needs
        seconds = max(MIN_SHOT_S, min(round(seconds, 2), np.floor(((r["duration"] or 0) - edit.LEN_MARGIN) * 100) / 100))
        seconds = round(float(seconds), 2)
        slots.append({"role": role, "seconds": seconds, "speed": 1.0,
                      "move": ((mv or {}).get(p["i"]) or {}).get("move") or ("handheld" if moving else "static"),
                      "query": f"{cap['subject']}, {cap['setting']}" if cap.get("subject") and cap.get("setting")
                      else G.SIZES["mid" if size == "medium" else size],  # so plan --swap still finds like shots
                      "transition_out": {"type": "cut", "frames": 0}, "effect": None, "scale": None, "text": None})
    tags = {}  # each tag's strongest reading over the folders
    for p in ps:
        if store.explicit(p) and not store.explicit(ps):  # beside an open folder a restricted one gives no shots, so no tags either
            continue
        for t, v in shoot.profile(c, p)["tags"].items():
            tags[t] = max(tags.get(t, 0.0), v["strength"])
    tags = dict(sorted(tags.items(), key=lambda kv: -kv[1]))  # strongest first, as one profile already is
    m = {"edit_method": 1, "id": f"story-{o['shape']}", "name": f"Story: {o['shape']}",
         "summary": f"{o['line']} {len(picks)} shots, {md['name']} pacing.",
         "fits": [t for t, v in tags.items() if v >= 0.5] or list(tags)[:1], "aspect": "16:9", "fps": 24,
         "length_s": round(sum(s["seconds"] for s in slots), 3), "bpm": None, "look": None,
         "rules": {"reuse": False, "min_shot_s": MIN_SHOT_S, "snap_to_beat": False, "end": None}, "slots": slots}
    filled = []
    for k, (r, slot) in enumerate(zip(rows, slots), 1):
        handle = edit._handle(m, k)
        filled.append(edit.fill(m, slot, k, r, edit._span(r, slot["seconds"], trim_mode, handle), slot["seconds"], handle))
    used = sorted({r["state"] for r in rows})  # the states in this cut, which may be fewer than the shoot's
    fills = {"fills": 1, "method": m["id"], "shoot": ps[0], **({"shoots": ps} if len(ps) > 1 else {}), "music": music, "slots": filled,
             "state": used[0] if len(used) == 1 else "mixed", "gate": res["gate"],
             "story": {"shape": o["shape"], "kind": o["kind"], "strength": o["strength"], "mode": md["name"], "line": o["line"],
                       "picks": {str(p["shot_id"]): {key: p[key] for key in ("scene", "fit", "join_in")} for p in picks}}}
    d = edit.out_dir(m["id"], _name(res["prefix"]))
    return fills, d, edit._write(m, fills, d)
