"""A story from silent footage: synthetic shoots (hand-made vectors, painted thumbnails, stubbed probes), no footage, no model.

Scenes, shapes, mode, join and order are tested on measures built by hand (F shaped like look.features' return, S like
look.scale's); find and plan run end to end through look on the painted thumbnails."""
import test_footage as tf  # first: it sets FOOTAGE_DB and friends before footage_index loads

import itertools
import json
import os
import re
import types

import numpy as np
import pytest
from PIL import Image

from footage_index import edit, embed, shoot, store, story
from footage_index import gate as G

SH = "Shoots/harvest-day"
T0 = 1_700_000_000
E = np.eye(store.DIM)
place = lambda k: {"vec": E[10 * k]}                    # scenes that share nothing
drift = lambda k: {"vec": E[k] + E[k + 1] + E[k + 2]}   # each scene shares two thirds of its picture with the next, none past two on
ORDER = {"shape": "order", "detail": {}}


@pytest.fixture
def lab(monkeypatch, tmp_path):
    """build(scenes, ...) makes a shoot under SH in a fresh database and returns (c, ids): ids[scene][take] is that take's
    shot ids. Every shot passes the gate: the vectors carry nothing on the gate's probe axes, and the sharpness and motion
    percentiles are off. build.clip adds one more clip (a copy, a render, a proxy, a second camera's take)."""
    monkeypatch.setattr(embed, "text", tf.fake_text)
    monkeypatch.setattr(tf, "_dims", {})
    for k, v in {"_pv": {}, "_sharp": {}, "PROBE_CACHE": None, "SHARP_PCT": 0, "MOTION_PCT": 100}.items():
        monkeypatch.setattr(G, k, v)
    monkeypatch.setattr(shoot, "_probe", {})
    monkeypatch.setattr(edit, "EDITS", str(tmp_path / "edits"))
    monkeypatch.setattr(edit, "TOOLKIT", str(tmp_path / "no-toolkit"))
    rng, count = np.random.default_rng(7), [0]

    def clip(c, rel, mtime, vec, dur=10.0, shots=2, luma=0.5, state="original", motion=0.0, faces=0, face_max=0.0, caption=None,
             captured=None):
        prof = {"original": dict(camera="Cam", profile="V-Log", color_space="VG"), "second": dict(camera="Cam B", profile="Natural", color_space="709"),
                "proxy": dict(camera="Cam", profile="proxy"), "graded": dict(camera="Render", profile="derived")}[state]
        cid, _ = store.upsert_clip(c, rel, rel, 1, int(mtime), fps=24, duration=dur, status="done", **prof)
        if captured is not None:
            store.set_clip(c, cid, captured_at=captured, captured_from="container")
        out = []
        for q in range(shots):
            count[0] += 1
            thumb = str(tmp_path / f"t{count[0]}.jpg")
            Image.fromarray(np.clip(luma * 255 + rng.normal(0, 12, (54, 96, 3)), 0, 255).astype(np.uint8)).save(thumb)
            out.append(store.add_shot(c, cid, (q + 0.5) * dur / shots, q * dur / shots, (q + 1) * dur / shots, thumb,
                                      motion=motion, faces=faces, face_max=face_max, luma=luma))
            v = tf._unit(np.asarray(vec, np.float64)).astype(np.float64)
            v[:250] += rng.normal(0, 0.01, 250)  # shots of one place differ a little; nothing lands on a probe axis (300 and up)
            store.set_vector(c, out[-1], tf._unit(v))
            if caption:
                store.set_caption(c, out[-1], caption, "test")
        return out

    def build(scenes, takes=3, gap=600.0, copied=False, stamped=False, rel=lambda k: f"P{1000000 + k}.MOV", **kw):
        """scenes: one dict per scene: vec (its picture), and optionally takes, day (weight on the DAY probe), size (a gate
        size probe to lean on) and anything clip takes. Takes run 5 s apart, scenes `gap` seconds apart; copied gives every
        file a copy time instead (all within a minute, in no order); stamped stores each take's capture time in the index."""
        c = store.connect(str(tmp_path / f"s{len(os.listdir(tmp_path))}.db"))
        t, k, ids = float(T0), 0, []
        for s in scenes:
            s = {**kw, **s}
            vec = tf._unit(np.asarray(s.pop("vec"), np.float64)) + s.pop("day", 0.0) * tf.fake_text(story.DAY)
            if "size" in s:
                vec = vec + 0.3 * tf.fake_text(G.SIZES[s.pop("size")])
            ids.append([])
            for _ in range(s.pop("takes", takes)):
                k += 1
                ids[-1].append(clip(c, f"{SH}/{rel(k)}", T0 + (k * 7) % 19 if copied else t + s.get("dur", 10.0), vec,
                                    captured=t if stamped else None, **s))
                t += s.get("dur", 10.0) + 5.0
            t += gap
        c.commit()
        return c, ids

    build.clip = clip
    return build


def feat(sat=20.0, warm=0.0, contrast=40.0, cx=0.5, cy=0.5, conf=0.0, hue=None, ori=None):
    """One shot's measures, shaped like look.measure's return."""
    arr = lambda v, n: np.zeros(n, np.float32) if v is None else np.asarray(v, np.float32)
    return {"sat": sat, "warm": warm, "contrast": contrast, "hue": arr(hue, 12), "ori": arr(ori, 8), "line": None,
            "coherence": 0.0, "cx": cx, "cy": cy, "weight_conf": conf, "empty": 0.0, "empty_side": 0.0}


def scale_of(values, measurable=True, note="unchecked: fewer than 10 captions"):
    """Shot scale, shaped like look.scale's return."""
    return {"scale": np.asarray(values, np.float64), "source": ["probe"] * len(values), "agree": None, "spread": 0.05,
            "measurable": measurable, "note": note}


def hand(g, ids, feats=None, scale=None, **kw):
    """(F, S) built by hand and aligned with g.rows; feats (keywords for feat) and scale give one value per scene."""
    at = {sid: s for s, takes in enumerate(ids) for take in takes for sid in take}
    return ([feat(**feats[at.get(r["id"], 0)]) if feats else feat() for r in g.rows],
            scale_of([scale[at.get(r["id"], 0)] if scale else 0.0 for r in g.rows], **kw))


def read(c, ids, feats=None, scale=None, state=None, **kw):
    """(g, F, S, scenes, info, shapes) for a built shoot, through the pool story itself builds."""
    g = story.Pool(c, SH, state)
    F, S = hand(g, ids, feats, scale, **kw)
    sc, info = story.scenes(g, F, S)
    return g, F, S, sc, info, story.shapes(g, sc, info, S)


def tops(sh, name, alone=True):
    """True when `name` is found and is the strongest of the shapes capture order can show; alone: the others have no strength."""
    rest = [sh[k]["strength"] for k in story.FOUND if k != name]
    return sh[name]["kind"] == "found" and sh[name]["p"] <= story.ALPHA and sh[name]["strength"] > max(rest) and \
        (not alone or not any(rest))


# ---- the clock ----

def test_copy_times_fall_back_to_file_names(lab):
    by_card = lambda k: f"card{k}/P{1000000 + k}.MOV"
    c, ids = lab([place(k) for k in range(6)], copied=True, rel=by_card)  # every file written in the same minute
    g = G.load(c, SH)
    sc, info = story.scenes(g, *hand(g, ids))
    assert info["clock"] == "names" and info["takes"] == 18
    assert all(s["t0"] is None and s["t1"] is None for s in sc)  # gaps are unknown
    # digit runs compare as numbers: card2 comes before card10, as it was shot
    assert [t for s in sc for t in s["takes"]] == [f"P{1000000 + k}" for k in range(1, 19)]
    c, ids = lab([place(k) for k in range(6)])
    assert read(c, ids)[4]["clock"] == "file times"  # control: the same shoot with its own times
    c, ids = lab([place(k) for k in range(6)], state="graded")  # renders only: a render's time is when it was rendered
    assert read(c, ids)[4]["clock"] == "names"
    c, ids = lab([place(k) for k in range(6)], state="graded", stamped=True)  # ... and so is the time in a render's container
    assert read(c, ids)[4]["clock"] == "names"


def test_a_stored_capture_time_is_the_clock(lab):
    by_card = lambda k: f"card{(k * 7) % 19}/P{1000000 + k}.MOV"  # file names in no order either
    c, ids = lab([place(k) for k in range(7)], copied=True, stamped=True, rel=by_card)  # copied files, capture times in the index
    g, _, _, sc, info, sh = read(c, ids)
    assert info["clock"] == "capture" and [t for s in sc for t in s["takes"]] == [f"P{1000000 + k}" for k in range(1, 22)]
    assert [len(s["takes"]) for s in sc] == [3] * 7 and sc[0]["t0"] == T0 and sc[1]["t0"] - sc[0]["t1"] == 605.0  # gaps from it
    assert not sh["day-arc"]["evidence"][0].startswith("untested: capture times")
    assert story.scenes(G.load(c, SH), *hand(g, ids))[1]["clock"] == "names"  # a bare Gate holds no capture times
    # CLOCK_TRUST of the takes is enough: two of twenty-one without one sit beside their neighbours by file name. P1000001
    # (card7) goes right after card6's P1000009; P1000019 (card0, first by name) right before card1's P1000011
    c.execute("UPDATE clips SET captured_at = NULL WHERE relpath LIKE '%P1000019.MOV' OR relpath LIKE '%P1000001.MOV'")
    sc, info = read(c, ids)[3:5]
    order = [t for s in sc for t in s["takes"]]
    assert info["clock"] == "capture" and sorted(order) == [f"P{1000000 + k}" for k in range(1, 22)] and sc[0]["t0"] is not None
    assert order.index("P1000001") == order.index("P1000009") + 1 and order.index("P1000019") == order.index("P1000011") - 1
    c.execute("UPDATE clips SET captured_at = NULL WHERE relpath LIKE '%P100000_.MOV'")  # half of them gone: not a clock
    assert read(c, ids)[4]["clock"] == "names"
    # a proxy written by the camera carries the take's time; the original beside it has none
    c, ids = lab([place(k) for k in range(6)], copied=True)
    for k in range(1, 19):
        lab.clip(c, f"{SH}/Proxy/P{1000000 + k}.mp4", T0 + 50, place((k - 1) // 3)["vec"], state="proxy", captured=T0 + 100.0 * k)
    g, _, _, sc, info, _ = read(c, ids)
    assert info["clock"] == "capture" and g.states == {"original:Cam/V-Log/VG": 36} and sc[0]["t0"] == T0 + 100.0


def test_file_times_need_takes_that_do_not_overlap(lab):
    """The fallback when the index holds no capture times. One camera cannot overlap itself; files copied in a session do."""
    c, ids = lab([place(k) for k in range(10)])
    stamp = lambda times: [c.execute("UPDATE clips SET mtime = ? WHERE relpath = ?", (int(t), f"{SH}/P{1000001 + k}.MOV"))
                           for k, t in enumerate(times)]
    assert read(c, ids)[4]["clock"] == "file times"
    # a copy session about as long as the footage (30 takes of 10 s, one written every 6 s): the old span test passed it
    stamp(T0 + 6 * k for k in range(30))
    sc, info = read(c, ids)[3:5]
    assert info["clock"] == "names" and all(s["t0"] is None for s in sc)
    # one take of thirty that starts 2 s before the last one ended is under OVERLAP_MAX: still a clock
    stamp(T0 + 20 * k - 12 * (k == 7) for k in range(30))
    assert 1 / 29 < story.OVERLAP_MAX and read(c, ids)[4]["clock"] == "file times"
    stamp(T0 + 20 * k - 12 * (k in (7, 19)) for k in range(30))  # two of them is over it
    assert 2 / 29 >= story.OVERLAP_MAX and read(c, ids)[4]["clock"] == "names"


def test_a_take_keeps_its_earliest_copys_time(lab):
    c, ids = lab([place(k) for k in range(4)])
    # a backup of the second take written ten days later: the gate keeps this newer copy, the clock keeps the older time
    lab.clip(c, f"{SH}/backup/P1000002.MOV", T0 + 864000, place(0)["vec"])
    c.commit()
    g = G.load(c, SH)
    kept = [g.rows[i]["relpath"] for i in range(g.n) if g.ok[i] and g.take[i] == "P1000002"]
    assert kept and all("/backup/" in r for r in kept)
    sc, info = story.scenes(g, *hand(g, ids))
    assert info["clock"] == "file times" and [t for s in sc for t in s["takes"]] == [f"P{1000000 + k}" for k in range(1, 13)]
    assert sc[0]["takes"] == ["P1000001", "P1000002", "P1000003"] and sc[0]["t1"] - sc[0]["t0"] == 40.0
    # a graded render of every take, made a week later in the reverse order: the cut is drawn from the renders and the
    # clock still runs on the camera originals
    for k in range(1, 13):
        lab.clip(c, f"{SH}/graded/P{1000000 + k}_v1.mov", T0 + 604800 - k, place((k - 1) // 3)["vec"], state="graded")
    c.commit()
    g = G.load(c, SH, state="graded")
    assert g.state == "graded" and all("/graded/" in g.rows[i]["relpath"] for i in np.flatnonzero(g.ok))
    sc, info = story.scenes(g, *hand(g, ids))
    assert info["clock"] == "file times" and [t for s in sc for t in s["takes"]] == [f"P{1000000 + k}" for k in range(1, 13)]
    assert len(sc) == 4 and sc[0]["t0"] == T0


# ---- scenes ----

def test_scenes_split_on_a_gap_and_on_a_change_of_picture(lab, monkeypatch):
    # one place, a quarter of an hour's pause in the middle: the gap splits it
    c, ids = lab([place(0), place(0)], takes=4, gap=900.0)
    g, F, S, sc, info, _ = read(c, ids, scale=[0.0, 1.0])
    assert [len(s["takes"]) for s in sc] == [4, 4] and [s["n"] for s in sc] == [1, 2]
    assert sc[1]["t0"] - sc[0]["t1"] == 905.0 and sc[1]["t1"] > sc[1]["t0"]  # the pause, after the 5 s every take is followed by
    row = {r["id"]: i for i, r in enumerate(g.rows)}
    assert sc[0]["shots"] == [row[sid] for take in ids[0] for sid in take]  # indices into the gate's rows, in order
    assert sc[0]["medoid"] in {sid for take in ids[0] for sid in take}      # ... and the medoid is a shot id
    assert sc[0]["luma"] == 0.5 and sc[0]["sat"] == 20.0 and sc[0]["warm"] == 0.0 and sc[0]["contrast"] == 40.0
    assert sc[0]["scale"] == 0.0 and sc[0]["scale_mix"] == {"wide": 8, "medium": 0, "close": 0}
    assert sc[1]["scale"] == 1.0 and sc[1]["scale_mix"] == {"wide": 0, "medium": 0, "close": 8}
    assert abs(float(np.linalg.norm(sc[0]["centroid"])) - 1) < 1e-6 and sc[0]["words"] == {"setting": None, "time_of_day": None, "light": None}
    # a scene's words are its captions' commonest values, and an unreadable thumbnail's measures are skipped
    caps = {ids[0][0][0]: {"setting": "a barn", "light": "soft"}, ids[0][0][1]: {"setting": "a barn"}, ids[0][1][0]: {"setting": "a yard"}}
    F[sc[0]["shots"][0]] = None
    words = story.scenes(g, F, S, caps)[0][0]
    assert words["words"] == {"setting": "a barn", "time_of_day": None, "light": "soft"} and words["sat"] == 20.0
    # a pause under GAP_MIN_S never starts a scene, though it is far over the shoot's median pause
    c, ids = lab([place(0), place(0)], takes=4, gap=story.GAP_MIN_S - 10)
    assert len(read(c, ids)[3]) == 1
    # the bar is the shoot's median, not an outlier test: of pauses spread over orders of magnitude (5 s inside a scene, then
    # 6 minutes, an hour, a night, three days between them) every one over the median and GAP_MIN_S starts a scene
    c, ids = lab([place(0)] * 5, takes=2, gap=0.0)
    for k, t in enumerate(np.repeat(np.cumsum([0, 360, 3600, 50000, 260000]), 2) + np.tile([10, 25], 5)):
        c.execute("UPDATE clips SET mtime = ? WHERE relpath = ?", (int(T0 + t), f"{SH}/P{1000001 + k}.MOV"))
    assert [len(s["takes"]) for s in read(c, ids)[3]] == [2] * 5 and story.MAD_K == 0
    # a change of picture under EMB_MIN (the same place reframed) starts nothing, however far it stands out of a steady shoot
    c, ids = lab([place(0), {"vec": E[0] + 0.3 * E[5]}], takes=8, gap=0.0)
    assert [len(s["takes"]) for s in read(c, ids)[3]] == [16]
    # no pause at all, and the picture changes: the change splits it, at the change
    c, ids = lab([place(0), place(1)], takes=8, gap=0.0)
    sc = read(c, ids)[3]
    assert [len(s["takes"]) for s in sc] == [8, 8]
    # takes are the unit: no take sits in two scenes
    assert len({t for s in sc for t in s["takes"]}) == sum(len(s["takes"]) for s in sc) == 16
    # one boundary, at the largest change: the takes beside it change nearly as much (the windows overlap) and start nothing
    monkeypatch.setattr(story, "SCENE_MIN", 1)  # with no merging to tidy a second boundary away
    assert [len(s["takes"]) for s in read(c, ids)[3]] == [8, 8]
    # the shoot's usual pause starts nothing, however long: eight takes of one place, each ten minutes after the last
    c, ids = lab([place(0)] * 8, takes=1, gap=600.0)
    assert [len(s["takes"]) for s in read(c, ids)[3]] == [8]


def test_small_scenes_merge_and_the_cap_holds(lab, monkeypatch):
    # one take alone between two places, looking like the second: it joins the second
    c, ids = lab([place(0), {"vec": E[10] + 0.5 * E[11], "takes": 1}, place(1)])
    sc = read(c, ids)[3]
    assert [s["takes"] for s in sc] == [["P1000001", "P1000002", "P1000003"], ["P1000004", "P1000005", "P1000006", "P1000007"]]
    # ... and like the first, it joins the first
    c, ids = lab([place(0), {"vec": E[0] + 0.5 * E[11], "takes": 1}, place(1)])
    assert [len(s["takes"]) for s in read(c, ids)[3]] == [4, 3]
    # over the cap, the most alike neighbours are joined first
    monkeypatch.setattr(story, "MAX_SCENES", 4)
    c, ids = lab([place(0), place(1), {"vec": E[20] + E[21]}, {"vec": E[20] + E[22]}, place(4), {"vec": E[40] + 0.3 * E[50]}])
    sc = read(c, ids)[3]
    assert [len(s["takes"]) for s in sc] == [3, 3, 6, 6] and [s["n"] for s in sc] == [1, 2, 3, 4]
    assert [t for s in sc for t in s["takes"]] == [f"P{1000000 + k}" for k in range(1, 19)]


def test_a_recurring_picture_is_reported_as_a_thread(lab):
    # the same framed picture (medium or closer) comes back four times among eight scenes of other takes. It is unlike the
    # takes around it, so each time it joins the scene before it or the one after: four scenes either way
    scenes = [{"vec": E[10 * k], "takes": 2} for k in range(8)]
    c, ids = lab(scenes)
    for k in (0, 2, 4, 6):  # one more take at the end of each of those scenes' time (a scene starts every 630 s)
        ids[k].append(lab.clip(c, f"{SH}/P{2000000 + k}.MOV", T0 + k * 630.0 + 40, E[200]))
    c.commit()
    g = G.load(c, SH)
    back = {sid for k in (0, 2, 4, 6) for sid in ids[k][-1]}
    F, S = hand(g, ids)
    S["scale"] = np.array([0.5 if r["id"] in back else 0.0 for r in g.rows])
    sc, info = story.scenes(g, F, S)
    assert len(sc) == 8
    assert info["thread"]["scenes"] == 4 and info["thread"]["of"] == 8 and set(info["thread"]["shots"]) <= back
    S["scale"] = np.zeros(g.n)  # the same takes framed wide are places, not a recurring picture
    assert story.scenes(g, F, S)[1]["thread"] is None


# ---- planted shapes, each topping its own shoot ----

def test_planted_journey(lab, monkeypatch):
    c, ids = lab([drift(k) for k in range(9)])
    _, _, _, sc, _, sh = read(c, ids)
    assert set(sh) == set(story.FOUND + story.BUILT) and all(v["n"] == 9 for v in sh.values())
    j = sh["journey"]
    assert tops(sh, "journey") and j["strength"] >= story.EFFECT_MIN["journey"]
    C, iu = np.stack([s["centroid"] for s in sc]), np.triu_indices(9, 1)  # the statistic by its definition, pair by pair
    assert j["strength"] == round(story._spearman(iu[1] - iu[0], 1 - (C @ C.T)[iu]), 3)
    assert j["evidence"][0].startswith("pictures drift steadily across 9 scenes (rank correlation ")
    assert "of 2000 shuffled orders did as well" in j["evidence"][0]
    assert j["evidence"][0].endswith("This measures the pictures changing, not the place.")
    assert read(c, ids)[5] == sh  # the shuffles are seeded: the same answer every time
    monkeypatch.setitem(story.EFFECT_MIN, "journey", 0.99)  # a floor this drift does not reach: beating the shuffles is not enough
    weak = read(c, ids)[5]["journey"]
    assert weak["strength"] == 0 and weak["p"] == j["p"] and "is under 0.99" in weak["evidence"][0]


def test_planted_approach(lab):
    c, ids = lab([place(k) for k in range(9)])
    wide_to_close = [0.0, 0.0, 0.0, 0.5, 0.5, 0.5, 1.0, 1.0, 1.0]
    sh = read(c, ids, scale=wide_to_close)[5]
    assert tops(sh, "approach") and sh["approach"]["detail"] == {"direction": "approach"} and sh["approach"]["strength"] > 0.9
    assert "wide to close" in sh["approach"]["evidence"][0]
    # under look.SCALE_MIN_CAPS captions the probe went unchecked, and the evidence says so
    assert sh["approach"]["evidence"][0].endswith(" Shot scale is unchecked here: too few captions to test the size probe against.")
    g, F, S, sc, info, _ = read(c, ids, scale=wide_to_close)
    checked = story.shapes(g, sc, info, {**S, "agree": 0.9, "note": "checked against 40 captions"})["approach"]
    assert checked["strength"] == sh["approach"]["strength"] and "unchecked" not in checked["evidence"][0]
    sh = read(c, ids, scale=wide_to_close[::-1])[5]
    assert tops(sh, "approach") and sh["approach"]["detail"] == {"direction": "withdrawal"}
    assert "close to wide" in sh["approach"]["evidence"][0]
    # a probe that cannot be trusted on this shoot tests nothing, and says so
    sh = read(c, ids, scale=wide_to_close, measurable=False, note="the probe agrees with 31% of captions")[5]
    assert sh["approach"]["strength"] == 0 and sh["approach"]["p"] is None
    assert sh["approach"]["evidence"] == ["untested: shot scale is not measurable here (the probe agrees with 31% of captions)"]
    # six scenes in three steps climb just as steadily, and are not found: 16 of their 720 orders climb or fall as well
    c, ids = lab([place(k) for k in range(6)])
    few = read(c, ids, scale=[0.0, 0.0, 0.5, 0.5, 1.0, 1.0])[5]["approach"]
    assert few["strength"] == 0 and few["p"] > story.ALPHA and few["evidence"][0].startswith("not found: rank correlation 0.96, and ")


def test_planted_day_arc(lab):
    rise_and_fall = [0.30, 0.38, 0.46, 0.54, 0.62, 0.54, 0.46, 0.38, 0.30]
    c, ids = lab([{**place(k), "luma": v} for k, v in enumerate(rise_and_fall)])
    sh = read(c, ids)[5]
    assert tops(sh, "day-arc") and sh["day-arc"]["detail"] == {"apex": 5, "middle": "bright"} and sh["day-arc"]["strength"] > 0.9
    assert "the light rises to scene 5 and falls away" in sh["day-arc"]["evidence"][0]
    c, ids = lab([{**place(k), "luma": 0.92 - v} for k, v in enumerate(rise_and_fall)])
    sh = read(c, ids)[5]
    assert tops(sh, "day-arc") and sh["day-arc"]["detail"] == {"apex": 5, "middle": "dark"}
    assert "the light falls to scene 5 and comes back" in sh["day-arc"]["evidence"][0]
    # the stored luma flat, and the pictures themselves saying day then night (the text probes): still the light
    c, ids = lab([{**place(k), "day": 2 * (v - 0.3)} for k, v in enumerate(rise_and_fall[1:] + [0.22])])
    sh = read(c, ids)[5]  # (the probe's axis is part of these pictures, so they drift as well: the arc is the stronger of the two)
    assert tops(sh, "day-arc", alone=False) and sh["day-arc"]["detail"] == {"apex": 4, "middle": "bright"}
    # copy times cannot say what came first, so the arc is not tested at all
    g, F, S, sc, info, _ = read(c, ids)
    arc = story.shapes(g, sc, {**info, "clock": "names"}, S)["day-arc"]
    assert arc["strength"] == 0 and arc["p"] is None and arc["evidence"] == ["untested: capture times are not trusted"]


def test_the_arc_score_matches_its_definition():
    """The shuffles index one table of comparisons; here every order is ranked afresh, arm by arm, ties and all."""
    rng, k = np.random.default_rng(3), np.arange(10)
    for light in (rng.normal(size=10), rng.integers(0, 4, 10).astype(float), np.arange(10.0), -np.abs(k - 4.0)):
        P = story._perms(10)[:60]
        score, apex, sign = story._arc(light, P)
        for o, order in enumerate(P):
            best = (0.0, 0, 1)
            for a in range(story.ARM, 10 - story.ARM):
                for sg in (1, -1):
                    x = sg * light[order]
                    if story._spearman(k[:a + 1], x[:a + 1]) > 0 and story._spearman(k[a:], x[a:]) < 0:
                        best = max(best, (story._spearman(x, -np.abs(k - a)), a, sg), key=lambda b: b[0])
            assert score[o] == pytest.approx(best[0]) and (not best[0] or (apex[o], sign[o]) == best[1:])
    assert story._arc(np.arange(10.0), story._perms(10)[:1])[0][0] == 0  # the real order of a ramp: no arc
    assert story._arc(-np.abs(k - 4.0), story._perms(10)[:1])[0][0] == pytest.approx(1.0)


def test_a_ramp_is_not_a_day_arc(lab):
    c, ids = lab([{**place(k), "luma": 0.2 + 0.07 * k} for k in range(9)])  # the light only rises
    arc = read(c, ids)[5]["day-arc"]
    assert arc["strength"] == 0 and arc["p"] > story.ALPHA and arc["evidence"][0].startswith("not found: fit to an arc 0.00")
    assert arc["detail"] == {}  # no arm rises and falls, so no apex is named


def test_planted_transformation(lab):
    c, ids = lab([place(k) for k in range(12)])
    sh = read(c, ids, feats=[{"warm": 2.0 if k < 6 else 14.0} for k in range(12)])[5]
    assert tops(sh, "transformation") and sh["transformation"]["detail"] == {"after_scene": 6, "what": "warmth"}
    assert sh["transformation"]["strength"] > 0.9 and "the warmth shifts after scene 6 of 12" in sh["transformation"]["evidence"][0]
    sh = read(c, ids, feats=[{"sat": 30.0 if k < 5 else 6.0} for k in range(12)])[5]
    assert tops(sh, "transformation") and sh["transformation"]["detail"] == {"after_scene": 5, "what": "colour"}
    # a split leaves SIDE scenes each side: a shift after the second scene is read at the first split allowed
    sh = read(c, ids, feats=[{"warm": 2.0 if k < 2 else 14.0} for k in range(12)])[5]
    assert sh["transformation"]["detail"]["after_scene"] == story.SIDE
    sh = read(c, ids)[5]  # nothing differs: nothing to split
    assert sh["transformation"]["strength"] == 0 and sh["transformation"]["evidence"][0].startswith("not found: the scenes do not differ")


def test_return_and_parallel_are_built_not_found(lab):
    c, ids = lab([place(0), place(1), place(2), place(3), place(4), {"vec": E[0] + 0.2 * E[77]}])  # the last looks like the first
    sh = read(c, ids)[5]
    r = sh["return"]
    assert r["kind"] == "built" and r["p"] is None and r["strength"] >= story.BUILT_MIN and r["detail"] == {"open": 1, "close": 6}
    assert r["evidence"][0].startswith("scene 6 looks like scene 1 (cosine 0.9")
    # a scene as like the first as two scenes of one shoot usually are (cosine 0.80) is under RETURN_COS: no return
    c, ids = lab([place(0), place(1), place(2), place(3), place(4), {"vec": E[0] + 0.75 * E[77]}])
    assert 0.75 < 0.80 < story.RETURN_COS and read(c, ids)[5]["return"]["strength"] == 0
    assert r["evidence"][0].endswith("This is a picture that comes back, not an order the day had.")
    assert all(sh[k]["strength"] == 0 for k in story.FOUND) and sh["parallel"]["strength"] < story.BUILT_MIN
    c, ids = lab([place(0), place(1), {"vec": E[0] + 0.2 * E[77]}, place(3), place(4), place(5)])  # it comes back too soon
    assert read(c, ids)[5]["return"]["strength"] == 0  # under half the shoot apart is a repeat, not a return
    c, ids = lab([{"vec": E[k % 2] + 0.2 * E[100 + k]} for k in range(6)])  # two kinds of picture, turn about
    sh = read(c, ids)[5]
    p = sh["parallel"]
    assert p["kind"] == "built" and p["p"] is None and p["strength"] >= story.BUILT_MIN and p["detail"] == {"a": [1, 3, 5], "b": [2, 4, 6]}
    assert all(sh[k]["strength"] == 0 for k in story.FOUND)
    c, ids = lab([{"vec": E[k // 3] + 0.2 * E[100 + k]} for k in range(6)])  # the same two kinds, one after the other: no alternation
    assert read(c, ids)[5]["parallel"]["strength"] == 0
    # two kinds of unequal size count for less: four scenes of one and two of the other, by hand
    sc = [{"n": k + 1, "centroid": E[kind]} for k, kind in enumerate((0, 1, 0, 0, 1, 0))]
    assert story.shapes(None, sc, {"clock": "names"}, scale_of([], measurable=False))["parallel"]["strength"] == 0.667


def test_too_few_scenes_is_untested_not_zero_evidence(lab):
    c, ids = lab([drift(k) for k in range(5)])
    sh = read(c, ids, scale=[0.0, 0.0, 0.5, 1.0, 1.0])[5]
    assert {k: v["evidence"] for k, v in sh.items() if k != "return"} == {
        "journey": ["untested: 5 scenes, needs 6"], "approach": ["untested: 5 scenes, needs 6"],
        "day-arc": ["untested: 5 scenes, needs 7"], "transformation": ["untested: 5 scenes, needs 10"],
        "parallel": ["untested: 5 scenes, needs 6"]}
    assert all(v["strength"] == 0 and v["p"] is None and v["n"] == 5 for v in sh.values())
    assert not sh["return"]["evidence"][0].startswith("untested")  # five scenes are enough to look for a return


# ---- the nulls ----

def test_shuffled_shoot_finds_no_story(lab):
    """NULL A: the planted journey with its scenes in a shuffled order. No shape that capture order could show is found,
    and the only option is the shoot in order."""
    c, ids = lab([drift(int(k)) for k in np.random.default_rng(1).permutation(9)])
    assert all(v["strength"] == 0 for k, v in read(c, ids)[5].items() if k in story.FOUND)
    res = story.find(c, SH)
    assert len(res["scenes"]) == 9 and res["found"] is False
    assert all(res["shapes"][k]["strength"] == 0 for k in story.FOUND)
    assert [(o["letter"], o["shape"], o["kind"]) for o in res["options"]] == [("A", "order", "order")]
    assert res["options"][0]["line"] == "No story shape was found. This is the shoot in order, with the best joins."


def test_a_built_shape_is_offered_as_built_when_nothing_is_found(lab):
    """Another shuffle of the same journey. A shuffled drift still has two ends, and in this one they take turns often
    enough to read as two kinds of picture (parallel at BUILT_MIN or more). It is offered ahead of the shoot in order, as
    built: found stays False, and the last option still says that no story was found."""
    c, ids = lab([drift(int(k)) for k in np.random.default_rng(0).permutation(9)])
    res = story.find(c, SH)
    assert res["found"] is False and all(res["shapes"][k]["strength"] == 0 for k in story.FOUND)
    assert [(o["letter"], o["shape"], o["kind"]) for o in res["options"]] == [("A", "parallel", "built"), ("B", "order", "order")]
    assert res["options"][0]["strength"] == res["shapes"]["parallel"]["strength"] >= story.BUILT_MIN
    assert res["options"][0]["line"] == "Two kinds of picture alternate: the cut can move between them."
    assert res["options"][1]["line"] == "No story shape was found. This is the shoot in order, with the best joins."


def structureless(seed):
    """Scenes with nothing in their order: random unit centroids, light, colour and scale drawn afresh for each scene."""
    rng = np.random.default_rng(seed)
    n = int(rng.integers(10, 17))
    C = rng.normal(size=(n, 32))
    sc = [{"n": k + 1, "shots": [k], "centroid": C[k] / np.linalg.norm(C[k]), "luma": float(rng.uniform(0.3, 0.7)),
           "sat": float(rng.uniform(5, 40)), "warm": float(rng.normal(0, 8)), "contrast": float(rng.uniform(20, 70)),
           "scale": float(rng.choice([0.0, 0.5, 1.0]))} for k in range(n)]
    probe = rng.normal(size=n)
    return types.SimpleNamespace(zt=lambda text: probe if text == story.DAY else np.zeros(n)), sc


def test_structureless_shoots_rarely_find_a_story():
    """NULL B: shoots with no structure, all four order tests run on each; a found shape is a false alarm. The bar is one
    alarm in twenty shoots (the 5 percent the four tests share). Seeds 0 to 199 alone give 11 alarms, one over that bar for
    200; the count is too noisy at 200 to sit on a bar at the rate itself (3.3 percent measured over seeds 0 to 1999), so
    this runs 400 at the same rate: 17 shoots of the 400 raise an alarm. The constants moved after the first real shoots
    (the scene split, the clock, tone, return, thread, the duplicate bar) are not read by the four order tests, so the
    count did not move with them."""
    alarms = []
    for seed in range(400):
        g, sc = structureless(seed)
        sh = story.shapes(g, sc, {"clock": "capture"}, scale_of([s["scale"] for s in sc]))
        assert all(not sh[k]["evidence"][0].startswith("untested") for k in story.FOUND)
        alarms += [(seed, k) for k in story.FOUND if sh[k]["strength"] > 0]
    assert len({seed for seed, _ in alarms}) <= 20, alarms


def test_one_place_flat_light_finds_nothing(lab):
    """NULL C: twelve visits to one picture under one light."""
    c, ids = lab([place(0) for _ in range(12)])
    _, _, _, sc, _, sh = read(c, ids)
    assert len(sc) == 12 and all(v["strength"] == 0 for v in sh.values())
    assert not any(v["evidence"][0].startswith("untested") for v in sh.values())


# ---- mode ----

def test_mode_is_deterministic_and_sets_slot_seconds(lab):
    c, ids = lab([place(k) for k in range(4)], dur=30.0)  # long still takes, warm pictures
    g = G.load(c, SH)
    F, _ = hand(g, ids, feats=[{"warm": 12.0, "sat": 20.0}] * 4)
    m = story.mode(g, F)
    assert (m["energy"], m["tone"], m["name"], m["slot_s"]) == ("quiet", "warm", "quiet-warm", 3.5)
    assert story.mode(g, F) == m and "0% of shots moving" in m["evidence"][0] and "30.0 s" in m["evidence"][0]
    assert "warmth 12.0" in m["evidence"][1] and json.dumps(m)
    assert story.mode(g, hand(g, ids, feats=[{"warm": 12.0, "sat": 4.0}] * 4)[0])["tone"] == "plain"  # warm and grey is not a warm tone
    assert story.mode(g, hand(g, ids, feats=[{"warm": 10.0, "sat": 20.0}] * 4)[0])["tone"] == "plain"  # sunlit foliage reads this warm
    # ordinary overcast daylight (contrast 70, colour 6) is not stark: SAT_LOW is under it
    assert story.mode(g, hand(g, ids, feats=[{"contrast": 70.0, "sat": 6.0}] * 4)[0])["tone"] == "plain"
    c, ids = lab([place(k) for k in range(4)], dur=3.0, shots=1, motion=0.5)  # short takes, everything moving, hard and grey
    g = G.load(c, SH)
    m = story.mode(g, hand(g, ids, feats=[{"contrast": 70.0, "sat": 4.0}] * 4)[0])
    assert (m["name"], m["slot_s"]) == ("kinetic-stark", 1.2)
    c, ids = lab([{**place(k), "motion": 0.5 * (k % 2)} for k in range(4)])  # half moving, ten-second takes
    g = G.load(c, SH)
    m = story.mode(g, hand(g, ids)[0])
    assert (m["name"], m["slot_s"]) == ("even-plain", 2.2)
    assert story.mode(g, [None] * g.n)["tone"] == "plain"  # no thumbnail could be read


# ---- join ----

def pair(cos=0.0, takes=("a", "b"), luma=(0.5, 0.5)):
    """A stand-in gate holding two shots whose pictures have this cosine."""
    return types.SimpleNamespace(take=list(takes), V=np.array([[1.0, 0.0], [cos, (1 - cos ** 2) ** 0.5]]),
                                 rows=[{"luma": luma[0]}, {"luma": luma[1]}])


def test_join_scores_one_step_of_scale_over_none():
    g, F = pair(), [feat(), feat()]
    step, none, two = (story.join(0, 1, g, F, scale_of([0.0, s]), False) for s in (0.5, 0.0, 1.0))
    # the scale term (weight 0.30) beside a colour term of 1 (weight 0.25): one step 1.0, two 0.6, none 0.5
    assert step == pytest.approx(1.0) and two == pytest.approx((0.30 * 0.6 + 0.25) / 0.55) and none == pytest.approx((0.30 * 0.5 + 0.25) / 0.55)
    assert step > two > none
    assert story.join(1, 0, g, F, scale_of([0.5, 0.0]), False) == pytest.approx(1.0)  # a step in is a step out
    # where shot scale is not measurable the term is left out, not guessed
    assert story.join(0, 1, g, F, scale_of([0.0, 0.5], measurable=False), False) == \
        story.join(0, 1, g, F, scale_of([0.0, 0.0], measurable=False), False) == pytest.approx(1.0)
    # colour: the light and the warmth each read as fully different at their span, and the hues share nothing
    far = story.join(0, 1, pair(luma=(0.25, 0.75)), [feat(hue=E[0, :12]), feat(warm=story.WARM_SPAN, hue=E[6, :12])],
                     scale_of([0.0, 0.0], measurable=False), False)
    assert far == 0.0
    assert story.join(0, 1, pair(luma=(None, 0.5)), [None, feat()], scale_of([0.0, 0.5], measurable=False), False) == 0.0  # nothing to go on


def test_jump_cut_scores_zero():
    like, F = pair(cos=edit.MAX_COS + 0.05), [feat(), feat()]
    assert story.join(0, 1, like, F, scale_of([0.5, 0.5]), False) == 0.0   # the same scale of a like picture
    assert story.join(0, 1, like, F, scale_of([0.5, 0.5]), True) == 0.0    # ... at a boundary too
    assert story.join(0, 1, like, F, scale_of([0.5, 1.0]), False) > 0.5    # a step of scale on the like picture is a cut-in
    assert story.join(0, 1, pair(cos=edit.MAX_COS - 0.05), F, scale_of([0.5, 0.5]), False) > 0  # an unlike picture at one scale
    assert story.join(0, 1, pair(takes=("a", "a")), F, scale_of([0.0, 0.5]), True) == 0.0       # two shots of one take


def test_a_near_copy_scores_zero_whatever_its_scale():
    F = [feat(), feat()]
    for S in (scale_of([0.5, 1.0]), scale_of([0.0, 1.0]), scale_of([0.5, 0.5]), scale_of([0.0, 0.5], measurable=False)):
        assert story.join(0, 1, pair(cos=story.DUP_COS), F, S, False) == story.join(0, 1, pair(cos=0.96), F, S, True) == 0.0
    # just under the bar a step of scale is still a cut-in (the jump-cut rule alone, as before)
    assert edit.MAX_COS < 0.86 < story.DUP_COS and story.join(0, 1, pair(cos=0.86), F, scale_of([0.5, 1.0]), False) > 0.5
    assert story.join(0, 1, pair(cos=0.86), F, scale_of([0.5, 0.5]), False) == 0.0


def test_contrast_needs_a_boundary_and_a_held_axis():
    g = pair(luma=(0.2, 0.8))
    # colour and line opposed, the eye and the scale held
    a = feat(warm=-15.0, hue=E[0, :12], ori=E[0, :8], cx=0.3, cy=0.4, conf=0.9)
    b = feat(warm=15.0, hue=E[6, :12], ori=E[4, :8], cx=0.3, cy=0.4, conf=0.9)
    S = scale_of([0.0, 0.5])
    inside, across = story.join(0, 1, g, [a, b], S, False), story.join(0, 1, g, [a, b], S, True)
    assert inside == pytest.approx(0.25 + 0.30) and across == pytest.approx(1.0)  # the match alone; two axes opposed, one held
    # nothing held: the eye jumps the frame as well
    c = feat(warm=15.0, hue=E[6, :12], ori=E[4, :8], cx=0.9, cy=0.9, conf=0.9)
    loose = scale_of([0.0, 0.5], measurable=False)
    assert story.join(0, 1, g, [a, c], loose, True) == 0.0
    # two terms are not enough to call it a contrast (two steps of scale, so a contrast would outscore the match)
    d, e, two = feat(warm=-15.0, hue=E[0, :12]), feat(warm=15.0, hue=E[6, :12]), scale_of([0.0, 1.0])
    assert story.join(0, 1, g, [d, e], two, True) == story.join(0, 1, g, [d, e], two, False) == pytest.approx(0.30 * 0.6 / 0.55)


# ---- order ----

def varied(g, seed=5):
    """Hand measures that differ shot by shot, so no two joins score alike."""
    rng = np.random.default_rng(seed)
    F = [feat(warm=float(rng.uniform(-10, 10)), cx=float(rng.random()), cy=float(rng.random()), conf=1.0,
              hue=rng.dirichlet(np.ones(12)), ori=rng.dirichlet(np.ones(8))) for _ in g.rows]
    return F, scale_of(rng.choice([0.0, 0.5, 1.0], g.n))


def test_order_matches_brute_force_on_a_small_pool(lab):
    c, ids = lab([place(k) for k in range(4)], takes=2)
    g = G.load(c, SH)
    F, S = varied(g)
    sc, _ = story.scenes(g, F, S)
    assert [len(s["takes"]) for s in sc] == [2, 2, 2, 2]
    # the pool by hand: the best shot of each take, each placed along the four scenes
    row = {r["id"]: i for i, r in enumerate(g.rows)}
    pool = [(max((row[sid] for sid in take), key=lambda i: g.base[i]), s, (s + (q + 0.5) / 2) / 4)
            for s in range(4) for q, take in enumerate(ids[s])]
    idx = [p[0] for p in pool]
    base = story.BASE_W * np.clip(G.z(g.base[idx]), -2, 2) / 2
    approach = lambda d: {"shape": "approach", "detail": {"direction": d}}
    for option in (ORDER, approach("approach"), approach("withdrawal")):
        def fit(k, c):
            f, u = 1 - abs(pool[c][2] - k / 4), k / 4
            if option["shape"] == "approach":
                f = (f + 0.5 * (1 - abs(S["scale"][idx[c]] - (u if option["detail"]["direction"] == "approach" else 1 - u)))) / 1.5
            return f + base[c]

        def total(pick):
            return sum(fit(k, c) for k, c in enumerate(pick)) + story.JOIN_W * sum(
                story.join(idx[a], idx[b], g, F, S, pool[a][1] != pool[b][1]) for a, b in zip(pick, pick[1:]))

        best = max(itertools.combinations(range(8), 5), key=total)  # every rising choice of 5 from 8
        picks = story.order(g, sc, F, S, option, n=5)
        assert [p["i"] for p in picks] == [idx[c] for c in best], option
        assert [p["fit"] for p in picks] == pytest.approx([fit(k, c) for k, c in enumerate(best)], abs=1e-3)
        assert picks[0]["join_in"] is None and [p["join_in"] for p in picks[1:]] == pytest.approx(
            [story.join(idx[a], idx[b], g, F, S, pool[a][1] != pool[b][1]) for a, b in zip(best, best[1:])], abs=1e-3)
        assert [p["shot_id"] for p in picks] == [g.rows[p["i"]]["id"] for p in picks]
        assert [p["scene"] for p in picks] == [pool[c][1] + 1 for c in best]


def test_order_uses_no_take_twice(lab, monkeypatch):
    c, ids = lab([place(k) for k in range(9)])
    g = G.load(c, SH)
    F, S = varied(g)
    sc, _ = story.scenes(g, F, S)
    picks = story.order(g, sc, F, S, ORDER)
    takes = [g.take[p["i"]] for p in picks]
    assert len(picks) == 8 and len(set(takes)) == 8 and all(g.ok[p["i"]] for p in picks)
    assert [p["scene"] for p in picks] == sorted(p["scene"] for p in picks)  # the shoot's order is kept
    assert takes == sorted(takes)
    assert all(g.base[p["i"]] == max(g.base[i] for i in range(g.n) if g.take[i] == t) for p, t in zip(picks, takes))  # each take's best shot
    assert len(story.order(g, sc, F, S, ORDER, n=30)) == 27  # no more slots than takes: three a scene are offered
    # a return opens on the scene that comes back and closes on its return, and stays between them
    picks = story.order(g, sc, F, S, {"shape": "return", "detail": {"open": 2, "close": 7}}, n=6)
    assert picks[0]["scene"] == 2 and picks[-1]["scene"] == 7 and all(2 <= p["scene"] <= 7 for p in picks)
    monkeypatch.setattr(story, "BASE_W", 50.0)  # the gate's score outweighs every fit, and the two ends still hold
    picks = story.order(g, sc, F, S, {"shape": "return", "detail": {"open": 2, "close": 7}}, n=4)
    assert picks[0]["scene"] == 2 and picks[-1]["scene"] == 7
    # a parallel moves between its two kinds of picture
    picks = story.order(g, sc, F, S, {"shape": "parallel", "detail": {"a": [1, 3, 5, 7, 9], "b": [2, 4, 6, 8]}}, n=9)
    assert len({g.take[p["i"]] for p in picks}) == 9
    monkeypatch.setattr(story, "JOIN_W", 0.0)  # the spine alone: no joins, no gate score
    monkeypatch.setattr(story, "BASE_W", 0.0)
    assert [p["scene"] for p in story.order(g, sc, F, S, {"shape": "parallel", "detail": {"a": [1, 2, 3, 4, 5], "b": [6, 7, 8, 9]}}, n=9)] == \
        [1, 6, 2, 7, 3, 8, 4, 9, 5]
    # a transformation gives the before and the after half the cut each, wherever the split falls
    before = [p["scene"] <= 2 for p in story.order(g, sc, F, S, {"shape": "transformation", "detail": {"after_scene": 2, "what": "light"}}, n=8)]
    assert before == [True] * 4 + [False] * 4
    assert sum(p["scene"] <= 2 for p in story.order(g, sc, F, S, ORDER, n=8)) == 2  # in plain order the first two scenes get their share
    # too few takes long enough to lay MIN_SLOTS: an error that names the counts
    c, ids = lab([place(k) for k in range(4)], takes=2, dur=1.0)
    g = G.load(c, SH)
    F, S = hand(g, ids)
    with pytest.raises(ValueError, match=r"0 take\(s\) long enough in 4 scene\(s\) for 8 slot\(s\); an order needs 4 or more"):
        story.order(g, story.scenes(g, F, S)[0], F, S, ORDER)


def test_a_one_scene_shoot_is_still_laid_in_order(lab):
    c, ids = lab([place(0)], takes=7)  # one place, no pause: one scene of seven takes
    g = G.load(c, SH)
    F, S = hand(g, ids)
    sc, _ = story.scenes(g, F, S)
    assert len(sc) == 1 and story.POOL_K == 3
    picks = story.order(g, sc, F, S, ORDER)  # three takes a scene cannot fill MIN_SLOTS: the scene offers more
    assert len(picks) == 7 and len({g.take[p["i"]] for p in picks}) == 7 and [p["scene"] for p in picks] == [1] * 7
    assert len(story.order(g, sc, F, S, ORDER, n=5)) == 5
    res = story.find(c, SH)
    assert [(o["shape"], len(o["picks"])) for o in res["options"]] == [("order", 7)] and res["skipped"] == []
    # two scenes of five takes fill eight slots with four takes a scene, and no more than they need
    c, ids = lab([place(0), place(1)], takes=5)
    g = G.load(c, SH)
    F, S = hand(g, ids)
    sc, _ = story.scenes(g, F, S)
    assert [p["scene"] for p in story.order(g, sc, F, S, ORDER)] == [1] * 4 + [2] * 4
    # under MIN_SLOTS usable takes there is still nothing to lay
    c, ids = lab([place(0)], takes=3, shots=4)
    assert story.find(c, SH)["skipped"] == ["order: 3 take(s) long enough in 1 scene(s) for 8 slot(s); an order needs 4 or more"]


# ---- find and plan, end to end ----

def test_find_writes_sheets_and_json(lab):
    c, ids = lab([drift(k) for k in range(9)])
    d = edit.out_dir("story", SH)
    os.makedirs(d)
    for stale in ("scene-99.jpg", "option-G.jpg"):  # an earlier run's sheets
        open(os.path.join(d, stale), "w").close()
    res = story.find(c, SH)
    with open(os.path.join(d, "story.json")) as f:
        assert json.load(f) == res  # every value a plain JSON type, and the file is the return value
    assert res["dir"] == d and res["story"] == 1 and res["prefix"] == SH + "/" and res["state"] == "original:Cam/V-Log/VG"
    assert res["clock"] == "file times" and res["gated"] == 54 and res["dropped"] == {} and res["note"] is None
    assert res["states"] == {"original:Cam/V-Log/VG": 54}  # the gated shots each colour state gave
    assert set(res["scale"]) == {"agree", "measurable", "note"} and res["mode"]["name"] == "quiet-plain"
    assert res["found"] is True
    # a journey and the shoot in order share a spine and lay the same eight shots: one cut, offered once, under the stronger name
    assert [(o["letter"], o["shape"], o["kind"]) for o in res["options"]] == [("A", "journey", "found")]
    assert res["skipped"] == ["order: same cut as A"]
    a, = res["options"]
    assert a["strength"] == res["shapes"]["journey"]["strength"] > 0
    assert a["line"] == "The pictures change steadily from the first scene to the last across 9 scenes."
    assert sorted(os.listdir(d)) == ["option-A.jpg"] + [f"scene-{n:02d}.jpg" for n in range(1, 10)] + ["story.json"]
    assert a["sheet"] == os.path.join(d, "option-A.jpg") and Image.open(a["sheet"]).size == (8 * 192, 108)
    # shot ids are database ids, never the gate's row indices (which start at 0)
    every = [sid for scene in ids for take in scene for sid in take]
    assert [s["shots"] for s in res["scenes"]] == [[sid for take in scene for sid in take] for scene in ids]
    assert all(s["medoid"] in s["shots"] and "centroid" not in s for s in res["scenes"])
    assert all(len(o["picks"]) == 8 and set(o["picks"]) <= set(every) for o in res["options"])
    # too few gated shots: a result that says so, and nothing tested
    c, ids = lab([place(0), place(1)], takes=2)
    few = story.find(c, SH)
    assert few["found"] is False and few["scenes"] == [] and few["options"] == [] and few["note"].startswith("8 shot(s) passed the gate")
    assert sorted(os.listdir(d)) == ["story.json"]
    # a prefix no clip is under: an error that says so, and no folder
    with pytest.raises(ValueError, match="^no clip in the index is under Shoots/harvest-night/$"):
        story.find(c, "Shoots/harvest-night")
    with pytest.raises(ValueError, match="no clip in the index is under"):
        story.plan(c, "Shoots/harvest-night", "A")
    assert os.listdir(edit.EDITS) == ["harvest-day-story"]


def fake_absheet(paths, out, title=None):
    """Seals a key as rpstills.absheet does."""
    labels = {k: {"source": os.path.abspath(p)} for k, p in zip("ABCDE", paths)}
    os.makedirs(out + ".key", exist_ok=True)
    with open(out + ".key/key.json", "w") as f:
        json.dump({"labels": labels}, f)
    return {"labels": labels}


def test_a_cut_draws_on_every_camera_original_state(lab, monkeypatch):
    both = {"original:Cam/V-Log/VG": 30, "original:Cam B/Natural/709": 24}
    c, ids = lab([{**drift(k), "state": ("original", "second")[k % 2]} for k in range(9)])  # two cameras, scene about
    one = G.load(c, SH)
    assert one.state == "original:Cam/V-Log/VG" and int(one.ok.sum()) == 30 and one.summary()["rejects"] == {"other_state": 24}  # a gate keeps one
    P = story.Pool(c, SH)
    assert P.states == both and P.state == "mixed" and int(P.ok.sum()) == 54 and P.summary()["rejects"] == {}
    assert all(P.gate(i).state == P.state_of[i] == G.state_key(P.rows[i]) for i in range(P.n))  # each row by its own state's gate
    for k, g in P.gates.items():  # ... and scored against that state's own statistics
        m = P.state_of == k
        assert np.array_equal(P.base[m], g.base[m]) and np.array_equal(P.zt(story.DAY)[m], g.zt(story.DAY)[m])
    res = story.find(c, SH)
    assert res["state"] == "mixed" and res["states"] == both and res["gated"] == 54 and len(res["scenes"]) == 9
    assert res["options"][0]["shape"] == "journey"
    fills, d, _ = story.plan(c, SH, "A", trim_mode="centre")
    assert fills["state"] == "mixed" and {s["state"] for s in fills["slots"]} == set(both) and len(fills["slots"]) == 8
    by_cam = {s["relpath"]: s["state"] for s in fills["slots"]}
    assert all(G.state_key(c.execute("SELECT camera, profile, color_space FROM clips WHERE relpath = ?", (rel,)).fetchone()) == st
               for rel, st in by_cam.items())
    short, _, _ = story.plan(c, SH, "A", n=4, trim_mode="centre")  # "mixed" is about the cut: one that uses one state names it
    used = {s["state"] for s in short["slots"]}
    assert short["state"] == ("mixed" if len(used) > 1 else used.pop())
    # a named state is that state alone, as before
    alone = story.find(c, SH, "original:Cam B/Natural/709")
    assert alone["state"] == "original:Cam B/Natural/709" and alone["states"] == {"original:Cam B/Natural/709": 24}
    assert alone["dropped"] == {"other_state": 30}
    with pytest.raises(ValueError, match="no colour state 'original:nobody'"):
        story.find(c, SH, "original:nobody")
    # a mixed plan still swaps: the candidates come from the gate's own choice of state
    story.plan(c, SH, "A", trim_mode="centre")
    monkeypatch.setattr(edit, "_absheet", fake_absheet)
    offer = edit.swap(c, edit.get_method(os.path.join(d, "method.json")), SH, 2)
    assert len(offer["letters"]) >= 2


def test_a_take_is_drawn_once_and_a_proxy_only_when_it_has_no_original(lab):
    c, ids = lab([place(k) for k in range(4)])  # twelve takes, two shots each
    for k in range(1, 13):  # the camera's own proxy of every take, sampled more densely
        lab.clip(c, f"{SH}/Proxy/P{1000000 + k}.mp4", T0 + 5000 + k, place((k - 1) // 3)["vec"], state="proxy", shots=3)
    lone = lab.clip(c, f"{SH}/Proxy/P1000099.mp4", T0 + 9000, place(3)["vec"], state="proxy")  # a take whose original is not indexed
    c.commit()
    assert G.load(c, SH).state == "proxy"  # one gate takes the state with the most shots: the proxies, over the originals
    P = story.Pool(c, SH)
    assert P.states == {"original:Cam/V-Log/VG": 24, "proxy": 2} and P.summary()["rejects"] == {"other_state": 36}
    kept = {P.rows[i]["id"] for i in np.flatnonzero(P.ok)}
    assert kept == {sid for scene in ids for take in scene for sid in take} | set(lone)
    takes = [P.take[i] for i in np.flatnonzero(P.ok)]
    assert len(set(takes)) == 13 and all(takes.count(t) == 2 for t in set(takes))  # one copy of each take
    # the same take shot by two original states (an external recorder beside the camera): the larger state's copy
    lab.clip(c, f"{SH}/recorder/P1000001.MOV", T0 + 10, place(0)["vec"], state="second")
    c.commit()
    P = story.Pool(c, SH)
    assert P.states == {"original:Cam/V-Log/VG": 24, "proxy": 2} and "original:Cam B/Natural/709" not in P.gates
    # renders only: they are all there is, so they are the population
    c, ids = lab([place(k) for k in range(4)], state="graded")
    assert story.Pool(c, SH).states == {"graded": 24}


def test_find_reads_a_database_that_predates_the_capture_columns(lab):
    c, ids = lab([drift(k) for k in range(9)], stamped=True)
    assert story.find(c, SH)["clock"] == "capture"
    path = c.execute("PRAGMA database_list").fetchone()[2]
    c.execute("ALTER TABLE clips DROP COLUMN captured_at")
    c.execute("ALTER TABLE clips DROP COLUMN captured_from")
    c.commit(); c.close()
    ro = store.connect(path, readonly=True)  # opened as it is: no column is added
    res = story.find(ro, SH)
    assert res["clock"] == "file times" and len(res["scenes"]) == 9 and res["options"][0]["shape"] == "journey"
    assert "captured_at" not in {r[1] for r in ro.execute("PRAGMA table_info(clips)")}


def planned(lab):
    """A journey with wide, medium and close scenes turn about, faces in the framed ones, one scene moving, a few captions,
    and an exclude list naming one take."""
    scenes = [{**drift(k), "size": ("wide", "mid", "close")[k % 3], "faces": (0, 2, 1)[k % 3], "face_max": (0.0, 0.03, 0.1)[k % 3]}
              for k in range(9)]
    scenes[4]["motion"] = 0.5
    scenes[0]["caption"] = {"subject": "a field", "setting": "open farmland", "shot_size": "wide"}
    c, ids = lab(scenes)
    os.makedirs(edit.EDITS, exist_ok=True)
    with open(edit.exclude_path(SH), "w") as f:
        json.dump({"takes": ["P1000002"]}, f)
    return c, ids


def test_story_plan_validates_and_writes_a_manifest(lab):
    from rpresolve import methods as rm
    c, ids = planned(lab)
    fills, d, wrote = story.plan(c, SH, "journey", trim_mode="centre")  # centred trims: no footage exists to decode
    assert wrote == "fills.json and manifest.json" and d == edit.out_dir("story-journey", SH)
    assert sorted(os.listdir(d)) == ["fills.json", "manifest.json", "method.json", "minors.jpg"]
    with open(os.path.join(d, "method.json")) as f:
        m = json.load(f)
    assert rm.validate(m) == []
    assert (m["id"], m["name"], m["look"], m["bpm"], m["aspect"], m["fps"]) == ("story-journey", "Story: journey", None, None, "16:9", 24)
    assert m["rules"] == {"reuse": False, "min_shot_s": story.MIN_SHOT_S, "snap_to_beat": False, "end": None}
    assert m["summary"] == "The pictures change steadily from the first scene to the last across 9 scenes. 8 shots, quiet-plain pacing."
    assert all(s["transition_out"] == {"type": "cut", "frames": 0} and s["effect"] is None and s["speed"] == 1.0 for s in m["slots"])
    with open(os.path.join(d, "fills.json")) as f:
        assert json.load(f) == fills
    # every pick is gated, and the excluded take is not among them
    g = edit.build_gate(c, SH)
    gated = {g.rows[i]["id"] for i in np.flatnonzero(g.ok)}
    assert len(fills["slots"]) == 8 and all(s["shot_id"] in gated for s in fills["slots"]) and len({s["take"] for s in fills["slots"]}) == 8
    assert "P1000002" not in {s["take"] for s in fills["slots"]} and edit.check(c, SH, [d]) == []
    assert (fills["method"], fills["shoot"], fills["music"], fills["state"]) == ("story-journey", SH + "/", None, g.state)
    # the story's facts for each pick ride at the top of fills.json, keyed by shot id
    st = fills["story"]
    assert (st["shape"], st["kind"], st["mode"]) == ("journey", "found", "quiet-plain") and st["strength"] > 0
    assert list(st["picks"]) == [str(s["shot_id"]) for s in fills["slots"]]
    assert all(set(v) == {"scene", "fit", "join_in"} for v in st["picks"].values())
    # roles, lengths and queries come from the picks: quiet pacing is 3.5 s, the ends run 1.4 times, a close shot 0.8 times
    scene = [st["picks"][str(s["shot_id"])]["scene"] for s in fills["slots"]]
    want = lambda n, k: "establishing" if k == 0 and n % 3 == 1 else "closer" if k == 7 else "movement" if n == 5 else \
        ("place", "group", "face")[(n - 1) % 3]
    assert [s["role"] for s in m["slots"]] == [want(n, k) for k, n in enumerate(scene)] and m["slots"][0]["role"] == "establishing"
    secs = lambda n, k: round(3.5 * (1.4 if k in (0, 7) else 1.0) * (0.8 if n % 3 == 0 else 1.0), 2)
    assert [s["seconds"] for s in m["slots"]] == [secs(n, k) for k, n in enumerate(scene)]
    assert m["length_s"] == round(sum(s["seconds"] for s in m["slots"]), 3)
    assert all(abs(s["out_s"] - s["in_s"] - s["seconds"]) < 1e-6 and s["trim"].startswith("centred") for s in fills["slots"])
    assert [s["move"] for s in m["slots"]] == ["handheld" if n == 5 else "static" for n in scene]
    # a captioned pick (the first scene's) is described by its caption, any other by the size probe of its scale
    query = lambda n: "a field, open farmland" if n == 1 else G.SIZES[("wide", "mid", "close")[(n - 1) % 3]]
    assert [s["query"] for s in m["slots"]] == [query(n) for n in scene] and scene[0] == 1
    # the letter names the same option, in either case, and the slot count is the caller's
    res = story.find(c, SH)
    letter = next(o["letter"] for o in res["options"] if o["shape"] == "journey")
    again, d2, _ = story.plan(c, SH, letter.lower(), trim_mode="centre")
    assert d2 == d and again == fills
    short, _, _ = story.plan(c, SH, letter, n=5, music="/music/track.wav", trim_mode="centre")
    assert len(short["slots"]) == 5 and short["music"] == "/music/track.wav"


def test_plan_refuses_an_option_not_offered(lab):
    c, ids = lab([drift(k) for k in range(9)])
    with pytest.raises(ValueError, match=r"^no story option 'return' for Shoots/harvest-day/; offered: A journey$"):
        story.plan(c, SH, "return", trim_mode="centre")
    with pytest.raises(ValueError, match="no story option 'order'"):  # the same cut as A, so not an option of its own
        story.plan(c, SH, "order", trim_mode="centre")
    with pytest.raises(ValueError, match="no story option 'C'"):
        story.plan(c, SH, "C", trim_mode="centre")
    assert os.listdir(edit.EDITS) == ["harvest-day-story"]  # the analysis folder only: no plan folder was written
    c, ids = lab([place(0), place(1)], takes=2)  # too few shots to offer anything
    with pytest.raises(ValueError, match="offered: nothing"):
        story.plan(c, SH, "A", trim_mode="centre")


def test_swap_takes_a_story_plan_by_its_method_path(lab, monkeypatch):
    c, ids = planned(lab)
    fills, d, _ = story.plan(c, SH, "journey", trim_mode="centre")
    m = edit.get_method(os.path.join(d, "method.json"))  # the generated method is in no methods folder: it is named by its path
    assert m["id"] == "story-journey"

    monkeypatch.setattr(edit, "_absheet", fake_absheet)
    offer = edit.swap(c, m, SH, 3)
    assert offer["sheet"] == os.path.join(d, "swap-3", "sheet.jpg") and len(offer["letters"]) >= 2
    out = edit.swap(c, m, SH, 3, "A", trim_mode="centre")
    assert out["dir"] == d and out["wrote"] == "fills.json and manifest.json"
    old, new = fills["slots"][2], out["fills"]["slots"][2]
    assert new["take"] != old["take"] and new["take"] not in {s["take"] for s in fills["slots"]} and new["take"] != "P1000002"
    assert (new["slot"], new["role"], new["seconds"]) == (3, old["role"], old["seconds"])
    assert [s for k, s in enumerate(out["fills"]["slots"]) if k != 2] == [s for k, s in enumerate(fills["slots"]) if k != 2]
    assert out["fills"]["story"] == fills["story"]  # the story block outlives the swap
    assert edit.check(c, SH, [d]) == []


def test_gate_row_matches_the_old_dict(lab):
    c, ids = lab([place(k) for k in range(4)])
    lab.clip(c, f"{SH}/low res/P1000001_small.mp4", T0 + 99, place(0)["vec"])  # a low-res handoff of the first take
    c.commit()
    g = G.load(c, SH)
    low = next(i for i, r in enumerate(g.rows) if "/low res/" in r["relpath"])
    for i, short in ((0, False), (g.n // 2, True), (low, False)):
        sim, score = 0.123456, 1.234567
        old = {**g.rows[i], "idx": int(i), "sim": round(float(sim), 4), "score": round(float(score), 3), "take": g.take[i],
               "state": g.state_of[i], "kid": round(float(g.kid[i]), 4), "fps_short": short}
        assert edit.gate_row(c, g, i, np.float32(sim), np.float64(score), short) == edit.full_res(c, old)
    row = edit.gate_row(c, g, low, 0.0, 0.0)
    assert row["relpath"] == f"{SH}/P1000001.MOV" and row["low_res"] == f"{SH}/low res/P1000001_small.mp4" and row["fps_short"] is False


# ---- the command line ----

def test_story_command_prints_options_and_exits_nonzero_on_a_bad_pick(lab, monkeypatch, capsys):
    from footage_index import __main__ as cli
    c, ids = lab([drift(k) for k in range(9)])
    few, _ = lab([place(0), place(1)], takes=2)  # a second shoot, too small to test (built first: lab opens its own database)
    two, _ = lab([{**drift(k), "state": ("original", "second")[k % 2]} for k in range(9)])  # a third, shot on two cameras
    db, asked = [c], []
    monkeypatch.setattr(store, "connect", lambda *a, **k: asked.append(k) or db[0])
    d = edit.out_dir("story", SH)
    cli.main(["story", SH])
    out = capsys.readouterr().out
    assert asked == [{"readonly": True}]  # finding only reads, so it is safe beside a running indexer
    assert out.startswith("Shoots/harvest-day/: 54 of 54 shots pass the gate (colour state original:Cam/V-Log/VG), clock file times, 9 scenes\n")
    assert "  scene  1: 3 takes, 6 shots; wide " in out and "  scene  9: 3 takes" in out
    with open(os.path.join(d, "story.json")) as f:
        res = json.load(f)
    for name, v in res["shapes"].items():  # every shape: its strength and its first sentence of evidence
        assert f"  {name:14s} {v['strength']:.2f}  {v['evidence'][0]}\n" in out
    assert "mode quiet-plain, 3.5 s a slot: " in out
    a = res["options"][0]
    assert f"A. journey        found {a['strength']:.2f}  The pictures change steadily from the first scene to the last across 9 scenes.\n" in out
    assert "not offered: order: same cut as A\n" in out and "B. " not in out
    assert os.path.join(d, "option-A.jpg") in out and out.rstrip().endswith(f"1 option(s); sheets and story.json in {d}; plan one with --pick LETTER")
    assert '"story": 1' not in out  # the JSON is asked for
    cli.main(["story", SH, "--json", "--state", "original:Cam/V-Log/VG"])
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{\n"):]) == res
    # a pick that is not offered: the message, a non-zero exit and no plan folder
    with pytest.raises(SystemExit) as e:
        cli.main(["story", SH, "--pick", "return", "--trim", "centre"])
    assert e.value.code == "no story option 'return' for Shoots/harvest-day/; offered: A journey"  # a string exits 1, on stderr
    assert os.listdir(edit.EDITS) == ["harvest-day-story"] and capsys.readouterr().out == ""
    # a letter plans that option, with the caller's slots, music and trim
    cli.main(["story", SH, "--pick", "a", "--slots", "5", "--music", "/music/track.wav", "--trim", "centre"])
    out = capsys.readouterr().out
    plan = edit.out_dir("story-journey", SH)
    assert asked[-1] == {}  # a plan writes the shoot's profile row
    assert out.count("  sim 0.0\n") == 5 and out.endswith(f"wrote fills.json and manifest.json to {plan}\n")
    with open(os.path.join(plan, "fills.json")) as f:
        fills = json.load(f)
    assert len(fills["slots"]) == 5 and fills["music"] == "/music/track.wav" and all(s["trim"].startswith("centred") for s in fills["slots"])
    with pytest.raises(SystemExit, match=r"for 2 slot\(s\); an order needs 4 or more"):  # too few slots to lay an order is an error too
        cli.main(["story", SH, "--pick", "A", "--slots", "2", "--trim", "centre"])
    # too few shots: the note, no options, and nothing to pick
    db[0] = few
    cli.main(["story", SH])
    out = capsys.readouterr().out
    assert out == (f"Shoots/harvest-day/: 8 of 8 shots pass the gate (colour state original:Cam/V-Log/VG)\n"
                   f"8 shot(s) passed the gate; a story needs 12 or more\n0 option(s); sheets and story.json in {d}\n")
    with pytest.raises(SystemExit) as e:  # a prefix that matches no clip
        cli.main(["story", "Shoots/harvest-night"])
    assert e.value.code == "no clip in the index is under Shoots/harvest-night/"
    # two cameras: the first line says how many shots each colour state gave
    db[0] = two
    cli.main(["story", SH])
    assert capsys.readouterr().out.startswith("Shoots/harvest-day/: 54 of 54 shots pass the gate (colour states: original:Cam/V-Log/VG 30, "
                                              "original:Cam B/Natural/709 24), clock file times, 9 scenes\n")


# ---- several folders in one story ----

OTHER = "Cards/river-walk"  # a second card folder that shares no parent with SH


def more(lab, c, folder, scenes, t, k=2000000, **kw):
    """Scenes under another folder, laid as lab lays them (three takes 15 s apart, scenes 600 s apart) from time t."""
    ids = []
    for s in scenes:
        ids.append([])
        for _ in range(3):
            k += 1
            ids[-1].append(lab.clip(c, f"{folder}/P{k}.MOV", t + 10.0, s["vec"], **kw))
            t += 15.0
        t += 600.0
    c.commit()
    return ids


def two_folders(lab, **kw):
    """Nine drifting scenes: five under SH, then four under OTHER."""
    c, ids = lab([drift(k) for k in range(5)])
    return c, ids + more(lab, c, OTHER, [drift(k) for k in range(5, 9)], T0 + 5 * 645.0, **kw)


def test_under_selects_one_prefix_or_any_of_several():
    assert store.under("Shoots/a/") == ("(substr(cl.relpath, 1, ?) = ?)", [9, "Shoots/a/"])
    assert store.under(("Shoots/a/", "Cards/b/"), "relpath") == ("(substr(relpath, 1, ?) = ? OR substr(relpath, 1, ?) = ?)",
                                                                 [9, "Shoots/a/", 8, "Cards/b/"])


def test_a_story_reads_several_folders_as_one_shoot(lab):
    c, ids = two_folders(lab, captured=5.0, caption={"subject": "a heron", "setting": "a river bank", "shot_size": "wide"})
    both = [SH + "/", OTHER + "/"]
    P = story.Pool(c, tuple(both))
    assert P.prefix == tuple(both) and P.n == 54 and int(P.ok.sum()) == 54
    there = {r["clip_id"] for r in P.rows if r["relpath"].startswith(OTHER)}
    assert len(there) == 12 and set(P.captured) == there  # capture times come from every folder
    assert set(story._captions(c, P)) == {sid for scene in ids[5:] for take in scene for sid in take}  # ... and captions
    assert story.look.scale(c, P)["source"].count("caption") == 24
    res = story.find(c, [SH, OTHER])
    d = edit.out_dir("story", story._name(tuple(both)))  # named from the first folder, the count and a hash of the list
    assert re.fullmatch(r"harvest-day-and-1-more-[0-9a-f]{6}-story", os.path.basename(d))
    assert res["prefix"] == both and res["prefixes"] == {both[0]: 30, both[1]: 24} and res["gated"] == 54 and res["dir"] == d
    assert [s["shots"] for s in res["scenes"]] == [[sid for take in scene for sid in take] for scene in ids]
    assert res["scenes"][0]["words"]["setting"] is None and res["scenes"][-1]["words"]["setting"] == "a river bank"
    assert res["options"][0]["shape"] == "journey" and os.path.exists(os.path.join(d, "option-A.jpg"))
    with open(os.path.join(d, "story.json")) as f:
        assert json.load(f) == res
    # one folder, alone or as a list of one or named twice, is the single-prefix story it always was
    one = story.find(c, SH)
    assert one["prefix"] == SH + "/" and one["prefixes"] == {SH + "/": 30} and one["dir"] == edit.out_dir("story", SH)
    assert story.find(c, [SH]) == one == story.find(c, [SH, SH + "/"])
    # the plan: slots from both folders, the folder named the same way, and both folders named in the fills
    fills, pd, wrote = story.plan(c, [SH, OTHER], "A", trim_mode="centre")
    assert pd == d + "-journey" and wrote == "fills.json and manifest.json"
    assert (fills["shoot"], fills["shoots"]) == (both[0], both) and "shoots" not in story.plan(c, SH, "A", n=4, trim_mode="centre")[0]
    assert {s["relpath"].startswith(OTHER) for s in fills["slots"]} == {True, False}
    with pytest.raises(ValueError, match="^no story option 'Z' for Shoots/harvest-day/, Cards/river-walk/; offered: A journey$"):
        story.plan(c, [SH, OTHER], "Z")
    # a folder with no clip is named, whichever it is; no folder at all is an error too
    with pytest.raises(ValueError, match="^no clip in the index is under Cards/nowhere/$"):
        story.find(c, [SH, "Cards/nowhere"])
    with pytest.raises(ValueError, match="a story needs a folder prefix"):
        story.find(c, [])
    with pytest.raises(ValueError, match="no colour state 'original:nobody' under Shoots/harvest-day/, Cards/river-walk/; found"):
        story.find(c, [SH, OTHER], "original:nobody")


def test_every_folders_exclude_list_holds(lab):
    c, ids = two_folders(lab)
    os.makedirs(edit.EDITS, exist_ok=True)
    with open(edit.exclude_path(SH), "w") as f:
        json.dump({"takes": ["P1000002"]}, f)
    with open(edit.exclude_path(OTHER), "w") as f:
        json.dump({"shots": [ids[-1][0][0]], "why": "a note"}, f)
    res = story.find(c, [SH, OTHER])
    assert res["dropped"] == {"excluded": 3} and res["prefixes"] == {SH + "/": 28, OTHER + "/": 23}
    assert story.find(c, SH)["dropped"] == {"excluded": 2}


def test_story_command_takes_several_prefixes(lab, monkeypatch, capsys):
    from footage_index import __main__ as cli
    c, ids = two_folders(lab)
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    d = edit.out_dir("story", story._name((SH + "/", OTHER + "/")))
    cli.main(["story", SH, OTHER])
    out = capsys.readouterr().out
    assert out.startswith("Shoots/harvest-day/, Cards/river-walk/: 54 of 54 shots pass the gate (colour state original:Cam/V-Log/VG), "
                          "clock file times, 9 scenes\n  Shoots/harvest-day/ gave 30\n  Cards/river-walk/ gave 24\n")
    assert out.rstrip().endswith(f"sheets and story.json in {d}; plan one with --pick LETTER")
    cli.main(["story", SH, OTHER, "--pick", "A", "--slots", "5", "--trim", "centre"])
    assert capsys.readouterr().out.endswith(f"to {d}-journey\n")


def test_the_mcp_tools_take_a_prefix_a_list_or_both():
    server = pytest.importorskip("footage_index.server", reason="needs the mcp package")
    assert server._story_prefix(SH, None) == SH and server._story_prefix(SH, []) == SH
    assert server._story_prefix(None, [SH, OTHER]) == [SH, OTHER] == server._story_prefix(SH, [OTHER])
    assert server._story_prefix(None, None) == []  # story then says a folder is needed


# ---- camera movement in the join ----

def mv(way, move="pan"):
    """A motion.shot result, as far as story reads one."""
    return {"move": move, "direction": way}


def test_join_weights_keep_the_picture_terms_ratios():
    w = story.JOIN_WEIGHTS
    assert sum(w.values()) == pytest.approx(1.0) and 0 < w["move"] < min(v for k, v in w.items() if k != "move")
    assert [w[k] / (1 - w["move"]) for k in ("eye", "scale", "colour", "graphic")] == pytest.approx([0.25, 0.30, 0.25, 0.20])


def test_camera_movement_is_a_term_only_when_both_shots_are_measured():
    g, F, S, w = pair(luma=(0.5, 0.75)), [feat(), feat()], scale_of([0.0, 0.0], measurable=False), story.JOIN_WEIGHTS
    plain = story.join(0, 1, g, F, S, False)  # colour alone: hue unread, warmth the same, the light one span apart
    assert plain == pytest.approx(0.5)
    both = lambda a, b: story.join(0, 1, g, F, S, False, {0: a, 1: b})
    mixed = lambda term: (w["colour"] * 0.5 + w["move"] * term) / (w["colour"] + w["move"])
    assert plain < both(mv("left"), mv("left")) == pytest.approx(mixed(1.0))    # the same way
    assert plain > both(mv("left"), mv("right")) == pytest.approx(mixed(0.0))   # opposed
    assert both(mv("left"), mv(None, "static")) == pytest.approx(mixed(story.motion.REST))  # one rests
    # unmeasured on either side (offline, a raw file, low confidence), or not asked for: the join as it was
    assert both(mv("left"), None) == both(None, None) == story.join(0, 1, g, F, S, False, {}) == story.join(0, 1, g, F, S, False, {0: mv("left")}) == plain
    assert story.join(0, 1, pair(takes=("a", "a")), F, S, False, {0: mv("left"), 1: mv("left")}) == 0.0  # one take is still no join


def test_a_turn_of_direction_is_not_a_contrast():
    g = pair(luma=(0.2, 0.8))
    a = feat(warm=-15.0, hue=E[0, :12], ori=E[0, :8], cx=0.3, cy=0.4, conf=0.9)
    b = feat(warm=15.0, hue=E[6, :12], ori=E[4, :8], cx=0.3, cy=0.4, conf=0.9)
    S = scale_of([0.0, 0.5])
    assert story.join(0, 1, g, [a, b], S, True) == pytest.approx(1.0)  # colour and line opposed, the eye and the scale held
    assert story.join(0, 1, g, [a, b], S, True, {0: mv("left"), 1: mv("right")}) == pytest.approx(1.0)  # the contrast stands
    # two picture terms and an opposed move are still two terms: no contrast, and the move pulls the match down
    d, e, two = feat(warm=-15.0, hue=E[0, :12]), feat(warm=15.0, hue=E[6, :12]), scale_of([0.0, 1.0])
    turned = story.join(0, 1, g, [d, e], two, True, {0: mv("left"), 1: mv("right")})
    assert turned == story.join(0, 1, g, [d, e], two, False, {0: mv("left"), 1: mv("right")}) < story.join(0, 1, g, [d, e], two, True)


def test_order_measures_only_its_candidates_and_once(lab, monkeypatch):
    c, ids = lab([place(k) for k in range(9)], takes=4)  # four takes a scene: one of each scene's is never a candidate
    g = G.load(c, SH)
    F, S = varied(g)
    sc, _ = story.scenes(g, F, S)
    asked = []
    way = lambda r: asked.append(r["id"]) or (None if r["id"] % 5 == 0 else mv(("left", "right")[r["id"] % 2]))
    monkeypatch.setattr(story.motion, "shot", way)
    plain = story.order(g, sc, F, S, ORDER)
    assert asked == []  # not asked for: nothing is decoded
    seen = {}
    picks = story.order(g, sc, F, S, ORDER, moves=seen)
    best = {max((i for i in range(g.n) if g.take[i] == t), key=lambda i: g.base[i]) for t in set(g.take)}
    assert len(asked) == len(set(asked)) == 27 < len(best) < g.n and set(seen) <= best  # three takes a scene, each one's best shot
    assert sorted(asked) == sorted(g.rows[i]["id"] for i in seen) and sum(v is None for v in seen.values()) == sum(i % 5 == 0 for i in asked)
    scene = {p["i"]: p["scene"] for p in picks}
    assert [p["join_in"] for p in picks[1:]] == pytest.approx(
        [story.join(a["i"], b["i"], g, F, S, scene[a["i"]] != scene[b["i"]], seen) for a, b in zip(picks, picks[1:])], abs=1e-3)
    assert [p["join_in"] for p in picks] != [p["join_in"] for p in plain]  # the term reached the search
    story.order(g, sc, F, S, {"shape": "return", "detail": {"open": 2, "close": 7}}, n=6, moves=seen)
    assert len(asked) == 27  # a second option over the same candidates decodes nothing more
    # a reader that fails outright (no decoder on the path, a broken cache file) is an unmeasured shot, not an error
    def broken(r):
        raise OSError("no ffmpeg")
    monkeypatch.setattr(story.motion, "shot", broken)
    dead = {}
    assert [p["i"] for p in story.order(g, sc, F, S, ORDER, moves=dead)] == [p["i"] for p in plain] and set(dead.values()) == {None}


def test_a_slot_takes_motions_word_and_moves_can_be_switched_off(lab, monkeypatch, capsys):
    from rpresolve import methods as rm
    from footage_index import __main__ as cli
    c, ids = planned(lab)
    asked = []
    walk = lambda r: asked.append(r["id"]) or (mv("in", "forward") if r["faces"] == 2 else None)  # the medium scenes are measured
    monkeypatch.setattr(story.motion, "shot", walk)
    res = story.find(c, SH)
    assert res["moves"] == {"measured": 9, "of": 26} and len(set(asked)) == len(asked) == 26  # 27 takes less the excluded one
    fills, d, _ = story.plan(c, SH, "journey", trim_mode="centre")
    with open(os.path.join(d, "method.json")) as f:
        m = json.load(f)
    scene = [fills["story"]["picks"][str(s["shot_id"])]["scene"] for s in fills["slots"]]
    assert rm.validate(m) == [] and {n % 3 for n in scene} == {0, 1, 2}
    # motion's own word where the shot was measured, else the stored cue's rule (scene 5 moves, and is a medium scene)
    assert [s["move"] for s in m["slots"]] == ["forward" if n % 3 == 2 else "static" for n in scene]
    # switched off: nothing is decoded, the result says nothing of moves, and the slots fall back to the old rule
    asked.clear()
    assert story.find(c, SH, moves=False)["moves"] is None
    fills, d, _ = story.plan(c, SH, "journey", trim_mode="centre", moves=False)
    with open(os.path.join(d, "method.json")) as f:
        m = json.load(f)
    scene = [fills["story"]["picks"][str(s["shot_id"])]["scene"] for s in fills["slots"]]
    assert asked == [] and [s["move"] for s in m["slots"]] == ["handheld" if n == 5 else "static" for n in scene]
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    cli.main(["story", SH, "--no-moves"])
    assert asked == [] and "camera movement" not in capsys.readouterr().out
    cli.main(["story", SH])
    assert "camera movement read on 9 of 26 candidate shots\n" in capsys.readouterr().out and len(asked) == 26
    cli.main(["story", SH, "--pick", "A", "--no-moves", "--trim", "centre"])
    assert len(asked) == 26


# ---- after review ----

def test_a_render_with_no_original_stays_out_of_the_pool_and_off_the_clock(lab):
    c, ids = lab([drift(k) for k in range(9)], stamped=True)
    for k in range(4):  # finished edits under the prefix: renamed, so they match no take, and they carry no capture time
        lab.clip(c, f"{SH}/exports/final-cut-v{k}.mp4", T0 + 90000 + k, drift(k)["vec"], state="graded", dur=40.0 + k)
    lone = lab.clip(c, f"{SH}/Proxy/P1000099.mp4", T0 + 9000, drift(8)["vec"], state="proxy", captured=T0 + 9000.0)
    c.commit()
    P = story.Pool(c, SH)
    assert P.states == {"original:Cam/V-Log/VG": 54, "proxy": 2} and "graded" not in P.gates  # the lone proxy still comes in
    assert [P.reason[i] for i in range(P.n) if P.state_of[i] == "graded"] == ["other_state"] * 8
    takes, clock = story._takes(P)
    assert clock == "capture" and len(takes) == 28  # the four renders are no takes, so they cannot fail CLOCK_TRUST
    res = story.find(c, SH)
    assert res["clock"] == "capture" and res["dropped"] == {"other_state": 8} and res["gated"] == 56
    # a shoot with no camera original at all is its renders, as before
    c, ids = lab([place(k) for k in range(4)], state="graded")
    assert story.Pool(c, SH).states == {"graded": 24}


def test_every_shot_left_out_of_the_pool_has_a_reason(lab):
    c, ids = lab([place(k) for k in range(4)])  # twelve takes, two shots each
    for k in range(1, 13):  # a proxy of every take, sampled more densely: the largest state, and it owns no take
        lab.clip(c, f"{SH}/Proxy/P{1000000 + k}.mp4", T0 + 5000 + k, place((k - 1) // 3)["vec"], state="proxy", shots=3)
    c.commit()
    assert G.load(c, SH).state == "proxy"
    P = story.Pool(c, SH)
    s = P.summary()
    assert s["states"] == {"original:Cam/V-Log/VG": 24} and s["rejects"] == {"other_state": 36}
    assert s["shots"] == s["passes"] + sum(s["rejects"].values()) == 60
    assert all((r is None) == bool(ok) for r, ok in zip(P.reason, P.ok))


def test_a_clamped_slot_never_rounds_up_past_its_take(lab):
    dur = 3.006 + edit.LEN_MARGIN  # the room is 3.006 s: rounded to two places it would be 3.01, more than the take has
    c, ids = lab([drift(k) for k in range(9)], dur=dur)
    fills, d, _ = story.plan(c, SH, "A", trim_mode="centre")
    with open(os.path.join(d, "method.json")) as f:
        secs = [s["seconds"] for s in json.load(f)["slots"]]
    assert max(secs) == 3.0 and all(s + edit.LEN_MARGIN <= dur for s in secs)
    assert all(round(s * 100) == pytest.approx(s * 100) for s in secs)  # still two decimals


def test_two_lists_with_one_first_folder_do_not_share_an_output_folder():
    a, b = ("Shoots/harvest-day/", "Cards/river-walk/"), ("Shoots/harvest-day/", "Cards/orchard/")
    assert story._name(a) != story._name(b) and story._name(a) == story._name(tuple(a)) == story._name(list(a))
    assert re.fullmatch(r"Shoots/harvest-day-and-1-more-[0-9a-f]{6}", story._name(a))
    assert edit.out_dir("story", story._name(a)) != edit.out_dir("story", story._name(b))
    assert story._name("Shoots/harvest-day/") == "Shoots/harvest-day/"  # one folder keeps its name


def test_the_readme_states_the_near_copy_bar_the_code_uses():
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md")) as f:
        assert f"near-copies (cosine {story.DUP_COS:g} or more)" in f.read()
