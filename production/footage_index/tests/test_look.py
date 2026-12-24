"""look.py on painted thumbnails and a synthetic shoot: no footage, no model, no real database."""
import test_footage as tf  # first: it points the index at a temp folder before footage_index loads

import itertools
import os
import types

import numpy as np
import pytest
from PIL import Image

from footage_index import embed, gate as G, look, store

SH = "Shoots/harvest-day"
Y, X = np.mgrid[0:216, 0:384]   # a stored thumbnail is 384 px wide
STRIPES = lambda t: 0.5 + 0.3 * np.sin(2 * np.pi * t / 48)
SCALARS = ("sat", "warm", "contrast", "coherence", "cx", "cy", "weight_conf", "empty", "empty_side")


@pytest.fixture
def paint(tmp_path):
    """paint(picture) -> the path of a picture (floats 0..1, grey or RGB) saved as a thumbnail is, a JPEG."""
    n = itertools.count()

    def save(arr):
        p = str(tmp_path / f"thumb-{next(n)}.jpg")
        Image.fromarray((np.clip(arr, 0, 1) * 255).round().astype(np.uint8)).save(p)
        return p
    return save


def test_look_patches(paint):
    orange, blue, grey = (look.measure(paint(np.ones((216, 384, 3)) * rgb))
                          for rgb in ((0.9, 0.5, 0.1), (0.1, 0.3, 0.8), (0.5, 0.5, 0.5)))
    assert orange["warm"] > 0 > blue["warm"]
    assert orange["hue"].max() > 0.45 and orange["hue"].argmax() != blue["hue"].argmax() and abs(orange["hue"].sum() - 1) < 1e-5
    assert not grey["hue"].any() and grey["sat"] < 1
    speck = np.ones((216, 384, 3)) * 0.5
    speck[:32, :64] = (0.9, 0.5, 0.1)   # 2.5% of the frame in colour is still a grey frame
    assert not look.measure(paint(speck))["hue"].any()
    # a flat frame has no line and no weight, and all of it is empty
    assert grey["line"] is None and not grey["ori"].any() and grey["empty"] == 1
    assert (grey["cx"], grey["cy"], grey["weight_conf"]) == (0.5, 0.5, 0.0)
    assert orange["hue"].dtype == orange["ori"].dtype == np.float32
    assert all(type(orange[k]) is float for k in SCALARS)   # json.dump raises on a numpy scalar


def test_look_lines(paint):
    hz, vt = look.measure(paint(STRIPES(Y))), look.measure(paint(STRIPES(X)))
    noise = look.measure(paint(np.random.default_rng(0).random((216, 384))))
    assert min(hz["line"], 180 - hz["line"]) < 5 and hz["coherence"] > 0.8   # 0 and 180 are one line
    assert abs(vt["line"] - 90) < 5 and vt["coherence"] > 0.8
    assert hz["ori"][[0, -1]].sum() > 0.9 and vt["ori"][[3, 4]].sum() > 0.9
    assert noise["line"] is None and noise["coherence"] < look.LINE_MIN


def test_look_weight(paint):
    disc = np.where((X - 288) ** 2 + (Y - 54) ** 2 < 30 ** 2, 0.9, 0.3)   # upper right, centred at (0.75, 0.25) of the frame
    m = look.measure(paint(disc))
    assert abs(m["cx"] - 0.75) < 0.05 and abs(m["cy"] - 0.25) < 0.05 and m["weight_conf"] > 0.5
    horizon = np.ones((216, 384, 3)) * (0.4, 0.6, 0.9)
    horizon[108:] = (0.3, 0.5, 0.2)
    for bare in (horizon, horizon.transpose(1, 0, 2)):   # a horizon, and the same edge standing up
        m = look.measure(paint(bare))
        assert m["weight_conf"] == 0 and (m["cx"], m["cy"]) == (0.5, 0.5)


def test_look_empty_and_bars(paint):
    pic = np.full((216, 384), 0.5)
    pic[:, 192:] = np.random.default_rng(0).random((216, 192))   # flat on the left, textured on the right
    m = look.measure(paint(pic))
    assert m["empty_side"] > 0.5 and 0.4 < m["empty"] < 0.6
    barred = np.zeros((216 + 64, 384 + 64))   # the same picture inside black bars on all four sides
    barred[32:-32, 32:-32] = pic
    b = look.measure(paint(barred))
    assert b["line"] is None and m["line"] is None   # a bar's edge left in the frame reads as a line
    assert all(abs(b[k] - m[k]) < 0.02 for k in SCALARS) and all(np.abs(b[k] - m[k]).max() < 0.02 for k in ("hue", "ori"))


def test_look_vertical_thumbnail(paint):
    y, x = np.mgrid[0:682, 0:384]
    assert abs(look.measure(paint(STRIPES(x)))["line"] - 90) < 5
    # a diagonal keeps its angle only if the frame keeps its aspect
    assert abs(look.measure(paint(STRIPES(x + y)))["line"] - 135) < 5


def test_look_unreadable(paint, tmp_path):
    assert look.measure(str(tmp_path / "missing.jpg")) is None
    (tmp_path / "not-a-picture.jpg").write_text("x")
    assert look.measure(str(tmp_path / "not-a-picture.jpg")) is None
    assert look.measure(paint(np.zeros((216, 384)))) is None       # all bar
    assert look.measure(paint(np.full((24, 384), 0.5))) is None    # 6 px tall at the working width


def test_features_align_with_rows_and_follow_a_redrawn_thumbnail(paint, tmp_path):
    p = paint(STRIPES(Y))
    g = types.SimpleNamespace(rows=[{"thumb": p}, {"thumb": str(tmp_path / "missing.jpg")}])
    first = look.features(g)
    assert first[0]["line"] is not None and first[1] is None
    assert look.features(g)[0] is first[0]   # measured once
    Image.fromarray(np.full((216, 384), 128, np.uint8)).save(p)   # a thumbnail redrawn in place, as refresh-squeeze does
    os.utime(p, (1, 1))
    assert look.features(g)[0]["line"] is None


@pytest.fixture
def lot(monkeypatch, tmp_path):
    """lot(shots) -> (connection, gate, shot ids): a shoot of one-shot takes in a fresh database. A shot is (size probe
    or None, caption shot_size or None, faces, face_max, luma). The gate's picture thresholds are switched off, so
    only luma drops a shot: scale is under test here, not the gate."""
    monkeypatch.setattr(embed, "text", tf.fake_text)
    monkeypatch.setattr(tf, "_dims", {})
    for k, v in {"_pv": {}, "_sharp": {}, "PROBE_CACHE": None, "SHARP_PCT": 0, "KEEPER_MIN": -1e9, "SIDE_MAX": 1e9}.items():
        monkeypatch.setattr(G, k, v)
    basis, n = np.eye(store.DIM, dtype=np.float32), itertools.count()

    def build(shots):
        c, ids = store.connect(str(tmp_path / f"look-{next(n)}.db")), []
        for i, (size, shot_size, faces, face_max, luma) in enumerate(shots):
            rel = f"{SH}/clip-{i:03d}_P{1900000 + i}.mov"
            cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=0, fps=24, duration=12.0, status="done")
            sid = store.add_shot(c, cid, 6.0, 4.0, 8.0, str(tmp_path / f"no-thumb-{i}.jpg"), motion=0.01, faces=faces,
                                 face_max=face_max, luma=luma)
            v = 0.6 * tf.fake_text(G.GOOD) + 0.6 * basis[i] + (0.5 * tf.fake_text(G.SIZES[size]) if size else 0)
            store.set_vector(c, sid, tf._unit(v))
            if shot_size:
                store.set_caption(c, sid, {"shot_size": shot_size}, "test")
            ids.append(sid)
        c.commit()
        return c, G.load(c, SH), ids
    return build


def _shot(size, shot_size=None, faces=0, face_max=0.0, luma=0.5):
    return size, shot_size, faces, face_max, luma


def test_scale_caption_then_face_then_probe(lot):
    shots = ([_shot("wide", "extreme wide")] * 4 + [_shot("mid", "Medium")] * 4 + [_shot("close", "close-up")] * 2
             + [_shot("detail", "extreme close-up")] * 2
             + [_shot("close", "wide", 1, 0.12),            # the caption outranks a large face and the probe
                _shot("wide", None, 1, 0.12),               # no caption, a large face
                _shot("wide", None, 1, 0.03),               # a face, not a large one
                _shot("wide", "unknown", 1, 0.03),          # a caption that names no size falls through to the face
                _shot("wide", None, 1, 0.01),               # a passer-by is no face: the probe answers
                _shot("detail"), _shot("mid"),
                _shot("wide", "close-up", luma=0.02)])      # too dark for the gate, so its caption is not counted
    c, g, ids = lot(shots)
    S = look.scale(c, g)
    at = {r["id"]: i for i, r in enumerate(g.rows)}
    got = [(float(S["scale"][at[s]]), S["source"][at[s]]) for s in ids]
    assert got[:12] == [(0.0, "caption")] * 4 + [(0.5, "caption")] * 4 + [(1.0, "caption")] * 4
    assert got[12:] == [(0.0, "caption"), (1.0, "face"), (0.5, "face"), (0.5, "face"), (0.0, "probe"), (1.0, "probe"),
                        (0.5, "probe"), (1.0, "caption")]
    assert int(g.ok.sum()) == 19 and S["agree"] == pytest.approx(12 / 13)   # 13 gated shots carry a caption size; one disagrees
    assert S["measurable"] is True and S["note"] == "checked against 13 captions" and S["spread"] > look.SCALE_SPREAD_MIN
    assert type(S["agree"]) is float and type(S["spread"]) is float and S["scale"].shape == (20,)
    # too few captions: the probe goes unchecked and is still taken at its word
    c, g, _ = lot([_shot("wide")] * 6 + [_shot("close", "close-up")] * 6)
    S = look.scale(c, g)
    assert S["agree"] is None and S["measurable"] is True and S["note"] == "unchecked: fewer than 10 captions"


def test_scale_not_measurable_when_probe_disagrees_with_captions(lot):
    c, g, _ = lot([_shot("wide", "close-up")] * 6 + [_shot("close", "wide")] * 6)
    S = look.scale(c, g)
    assert S["agree"] == 0 and S["measurable"] is False and S["note"] == "the probe agrees with 0% of captions"
    assert set(S["source"]) == {"caption"} and sorted(S["scale"]) == [0.0] * 6 + [1.0] * 6   # the captions still answer
    # half right is no better than calling every shot wide: SCALE_AGREE is over it
    c, g, _ = lot([_shot("wide", "wide")] * 6 + [_shot("close", "wide")] * 6)
    S = look.scale(c, g)
    assert S["agree"] == 0.5 < look.SCALE_AGREE and S["measurable"] is False and S["note"] == "the probe agrees with 50% of captions"
    # nor when the size probes read every picture the same
    c, g, _ = lot([_shot(None)] * 12)
    S = look.scale(c, g)
    assert S["agree"] is None and S["spread"] < look.SCALE_SPREAD_MIN and S["measurable"] is False and "cannot tell" in S["note"]
