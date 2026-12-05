"""The cut profile on synthetic pieces: hand-made shot lists, painted frames and hand-made vectors. No footage, no model."""
import test_footage as tf  # noqa: F401  (first: it points the index at a temp folder before footage_index loads)
import json
import os
import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image
from test_footage import shoot  # noqa: F401  (the synthetic shoot fixture)

from footage_index import embed, gate as G, hand, store
from rpresolve import vision


def _paint(path, rgb, disc=None):
    """A flat colour, with a bright disc at disc=(x, y) in 0..1 when given."""
    arr = np.tile(np.array(rgb, np.float64), (54, 96, 1))
    if disc:
        yy, xx = np.mgrid[0:54, 0:96]
        arr[(xx - disc[0] * 96) ** 2 + (yy - disc[1] * 54) ** 2 < 36] = (250, 250, 250)
    Image.fromarray(arr.astype(np.uint8)).save(path, quality=95)
    return path


def test_pacing_reads_a_piece_that_speeds_up():
    p = hand.pacing([4, 4, 3.5, 3, 3, 2, 2, 1.5, 1, 1, 1, 1])
    assert p["shots"] == 12 and p["median_s"] == 2.0 and p["min_s"] == 1.0
    assert p["trend"] < -0.9 and p["thirds_s"][0] > p["thirds_s"][1] > p["thirds_s"][2]
    assert p["first_x"] == 2.0 and p["last_x"] == 0.5
    assert p["fastest_run"]["mean_s"] == 1.1 and p["fastest_run"]["at"] > 0.7
    assert hand.pacing([2, 2, 2])["fastest_run"] is None and hand.pacing([2, 2, 2])["trend"] == 0.0  # too short, and flat


def test_terms_score_like_frames_over_unlike_and_skip_what_is_missing(tmp_path):
    f = lambda name, rgb, disc: {**hand.look.measure(_paint(str(tmp_path / name), rgb, disc)), "luma": hand._luma(str(tmp_path / name))}
    a, b, c = f("a.jpg", (200, 120, 40), (0.8, 0.3)), f("b.jpg", (205, 122, 44), (0.78, 0.3)), f("c.jpg", (30, 60, 140), (0.2, 0.7))
    same, far = hand.terms({"f": a}, {"f": b}), hand.terms({"f": a}, {"f": c})
    assert same["eye"] > 0.9 > far["eye"] and same["hue"] > 0.9 and far["hue"] < 0.2
    assert same["luma"] < 0.02 < far["luma"] and same["warm"] < 2 < far["warm"]   # differences, not samenesses
    assert "vector" not in same and "scale" not in same                           # nothing given, nothing claimed
    grey = f("g.jpg", (128, 128, 128), None)
    assert "hue" not in hand.terms({"f": a}, {"f": grey}) and "eye" not in hand.terms({"f": a}, {"f": grey})
    v = np.eye(4, dtype=np.float32)
    t = hand.terms({"f": None, "v": v[0], "s": 0.0}, {"f": None, "v": v[0], "s": 0.5})
    assert t == {"scale": 0.5, "vector": 1.0}


def _pieces(n_groups, rng):
    """Pieces whose real joins are alike on luma, unlike on hue, and chance on graphic."""
    out = []
    for g in range(n_groups):
        real = [{"luma": rng.uniform(0, 0.05), "hue": rng.uniform(0, 0.4), "graphic": rng.uniform(0, 1)} for _ in range(12)]
        null = [{"luma": rng.uniform(0, 0.5), "hue": rng.uniform(0.3, 1), "graphic": rng.uniform(0, 1)} for _ in range(60)]
        out.append({"group": f"g{g}", "real": real, "random": null, "near": null})
    return out


def test_separation_finds_a_planted_match_and_calls_chance_none():
    s = hand.separation(_pieces(8, np.random.default_rng(1)))
    assert s["luma"]["direction"] == "alike" and s["luma"]["alike"] > 0.9   # a small difference is a likeness
    assert s["hue"]["direction"] == "unlike" and s["hue"]["alike"] < 0.2
    assert s["graphic"]["direction"] == "none" and s["graphic"]["lo"] < 0.5 < s["graphic"]["hi"]
    assert s["luma"]["cuts"] == 96 and s["luma"]["groups"] == 8 and "eye" not in s   # a term nobody measured is absent


def test_drafts_of_one_piece_do_not_narrow_the_interval():
    one = _pieces(1, np.random.default_rng(2))
    many = [{**one[0], "group": "same"} for _ in range(6)]   # six copies of one piece, one group
    s = hand.separation(many)["graphic"]
    assert s["groups"] == 1 and s["lo"] == s["hi"] == s["alike"]   # one group has no spread to resample ...
    assert s["direction"] == "too few"                              # ... so it is given no direction: no false certainty
    apart = hand.separation([{**one[0], "group": f"g{k}"} for k in range(6)])["graphic"]
    assert apart["groups"] == 6 and apart["direction"] != "too few"


def test_a_dissolve_between_two_frames_of_one_picture_is_handheld_motion():
    v = np.eye(4, dtype=np.float32)
    row = lambda k, into, va, vb, secs: {"shot": k, "in": 0.0, "out": secs, "seconds": secs, "into": into, "va": va, "vb": vb, "vm": va,
                                         "a": f"{k}a", "b": f"{k}b", "m": f"{k}m", "m2": None, "fa": None, "fb": None, "motion": None}
    rows = [row(1, "start", v[0], v[0], 2.0), row(2, "dissolve", v[0], v[0], 5.0),   # the same picture either side: one take
            row(3, "dissolve", v[1], v[1], 3.0),                                     # a real dissolve to another picture
            row(4, "cut", v[1], v[1], 1.0)]                                          # a jump cut stays a cut
    out = hand.settle(rows)
    assert [r["shot"] for r in out] == [1, 3, 4] and out[0]["seconds"] == 7.0 and out[0]["a"] == "1a" and out[0]["b"] == "2b"
    assert out[0]["m"] == "2m" and out[1]["into"] == "dissolve"   # the middle of the longer part
    bare = [{k: x for k, x in r.items() if not k.startswith("v")} for r in rows]
    assert hand.settle(bare) == bare   # no vectors, nothing to judge by


@pytest.fixture
def painted(monkeypatch, tmp_path):
    """Two 12-shot pieces whose shots brighten steadily (neighbours alike in luma), and one 3-shot piece."""
    monkeypatch.setattr(embed, "text", tf.fake_text)
    monkeypatch.setattr(tf, "_dims", {})
    for k, v in {"_pv": {}, "PROBE_CACHE": None}.items():
        monkeypatch.setattr(G, k, v)
    monkeypatch.setattr(vision, "face_boxes", lambda paths, landmarks=False: None)   # no face probe here, as on CI
    basis = np.eye(store.DIM, dtype=np.float32)

    def fake_images(paths):   # a frame's vector is its shot's own axis, plus the wide or close probe; shots 5 and 6 are one take
        out = []
        for p in paths:
            k = int(os.path.basename(p).split("-")[0])
            size = G.probe(G.SIZES["close" if k % 3 == 0 else "wide"])
            out.append(tf._unit(basis[5 if k == 6 else k] + 0.3 * size))
        return np.stack(out)
    monkeypatch.setattr(embed, "images", fake_images)

    def fake_cut_list(video, backend="pyscenedetect", dissolves=True):
        n = 3 if "short" in video else 12
        secs = [1.0] * n + [1.5] if "fast" in video else [3.0 - 0.1 * k for k in range(n)]   # the fast piece fades to black
        t, rows = 0.0, []
        for k, s in enumerate(secs):
            rows.append({"shot": k + 1, "in": t, "out": t + s, "duration": s, "into": "start" if not k else "dissolve" if k in (4, 12) else "cut",
                         "blend_in": "", "blend_out": ""})
            t += s
        return {"fps": 24.0, "duration_s": t, "shots": rows}

    def fake_grab(video, report, folder):
        os.makedirs(folder, exist_ok=True)
        rows = []
        for k, s in enumerate(report["shots"]):
            grey = 40 + 16 * k if k < 12 else 0
            if k == 12:   # the fade's tail: black
                fr = {w: _paint(os.path.join(folder, f"{k}-{w}.jpg"), (0, 0, 0)) for w in "amb"}
                rows.append({"shot": s["shot"], "in": s["in"], "out": s["out"], "seconds": s["duration"], "into": s["into"], **fr, "m2": None})
                continue
            fr = {w: _paint(os.path.join(folder, f"{k}-{w}.jpg"), (grey + 20, grey, grey - 20), ((0.2 + 0.05 * k), 0.5)) for w in "amb"}
            lift = 30 if "fast" in video else 0   # half a second on, the fast piece's picture has changed
            m2 = _paint(os.path.join(folder, f"{k}-m2.jpg"), (grey + 20 - lift, grey - lift, grey - 20), ((0.2 + 0.05 * k), 0.5))
            rows.append({"shot": s["shot"], "in": s["in"], "out": s["out"], "seconds": s["duration"], "into": s["into"], **fr, "m2": m2})
        return rows
    monkeypatch.setattr(hand, "cut_list", fake_cut_list)
    monkeypatch.setattr(hand, "grab", fake_grab)
    return str(tmp_path / "profiles")


def test_learn_writes_a_profile_a_pacing_table_can_read(painted):
    prof, path, ps = hand.learn(["/v/slow.mp4", "/v/slow-reframe.mp4", "/v/fast.mp4", "/v/short.mp4"], "test-hand",
                                groups={"/v/slow.mp4": "slow", "/v/slow-reframe.mp4": "slow"}, out=painted)
    assert path == os.path.join(painted, "test-hand.json") and json.load(open(path)) == prof   # plain floats and ints only
    assert prof["pieces"] == 3 and prof["groups"] == 2 and prof["left_out"] == [{"video": "/v/short.mp4", "cuts": 2}]
    # the still pieces are quiet and the moving one kinetic, each with its own median shot length
    assert prof["slot_s"]["quiet"]["median"] == 2.45 and prof["slot_s"]["quiet"]["groups"] == 1 and prof["slot_s"]["quiet"]["pieces"] == 2
    assert prof["slot_s"]["kinetic"]["median"] == 1.0 and prof["slot_s"]["even"] is None
    assert prof["transitions"] == {"cut": 30, "dissolve": 3} and prof["jumps"] == 3   # shots 5 and 6 share a vector
    assert prof["joins"] == 30 and prof["cuts"] == 33 and prof["drift"] == 0   # every shot's three frames are one picture
    j = prof["join"]["random"]
    assert j["luma"]["alike"] > 0.9 and j["luma"]["real"] < j["luma"]["null"] and j["eye"]["alike"] > 0.9
    assert j["luma"]["direction"] == "too few" and j["luma"]["groups"] == 2   # two groups are not enough to call it
    assert set(prof["scale_step"]["real"]) == {"0.0", "0.5", "1.0"} and prof["scale_step"]["real"]["0.5"] == 0.0   # wide and close only
    assert prof["spans"]["luma"]["random_p90"] > prof["spans"]["luma"]["real_p90"]
    assert prof["pace"]["speeds_up"] == 0.5 and prof["first_x"]["hi"] > 1   # one group speeds up, one is flat
    assert [p["fades_out"] for p in prof["by_piece"]] == [False, False, True, False] and prof["fades_out"] == 0.333   # the black tail is no shot
    assert all("rows" not in p and "real" not in p for p in prof["by_piece"]) and "rows" in ps[0]


def test_learn_without_vectors_claims_no_scale_and_no_jump(painted):
    prof, _path, _ps = hand.learn(["/v/slow.mp4"], "no-vectors", vectors=False, out=painted)
    assert prof["jumps"] == 0 and prof["joins"] == 11 and prof["scale_step"] == {"real": None, "random": None}
    assert "vector" not in prof["join"]["random"] and "luma" in prof["join"]["random"] and prof["close_x"] is None
    with pytest.raises(ValueError, match="lowercase"):
        hand.learn(["/v/slow.mp4"], "Not A Name", out=painted)


def test_source_matches_takes_judges_the_picks_and_reads_the_order(shoot):  # noqa: F811
    c, ids = shoot
    vec = lambda sid: np.frombuffer(c.execute("SELECT embedding FROM vec_shots WHERE shot_id = ?", (sid,)).fetchone()[0], np.float32)
    picks = ids["orig"][:5]
    for k, sid in enumerate(ids["orig"]):   # camera originals shot ten minutes apart, in id order
        c.execute("UPDATE clips SET mtime = ? WHERE id = (SELECT clip_id FROM shots WHERE id = ?)", (1000 + 600 * k, sid))
    rows = [{"vm": vec(s)} for s in picks] + [{"vm": vec(ids["ok"][0])}, {"vm": tf._unit(np.ones(store.DIM))}]
    out = hand.source(c, tf.SH, {"rows": rows})
    # the render under the prefix is never matched (a finished piece is often indexed beside its shoot), nor is a stranger
    assert out["matched"] == 5 and out["shots"] == 7 and out["state"].startswith("original:")
    assert sum(out["gate"].values()) == 5 and out["takes"] == {"picked": 5, "of": 8}
    assert set(out["pick"]) >= {"base", "keeper", "sharp", "motion", "luma"} and 0 <= out["pick"]["base"]["over"] <= 1
    assert out["order"]["rho"] == 1.0 and out["order"]["forward"] == 1.0 and out["order"]["back_to_take"] == 0.0
    back = hand.source(c, tf.SH, {"rows": [{"vm": vec(s)} for s in (picks[2], picks[0], picks[1], picks[2])]})
    assert back["order"]["rho"] < 0.5 and back["order"]["back_to_take"] > 0 and back["order"]["returns"] is True
    assert hand.source(c, tf.SH, {"rows": [{"vm": None}]})["matched"] == 0


def test_grab_keeps_clear_of_the_cut(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg and ffprobe")
    video = str(tmp_path / "rgb.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=320x180:d=2", "-f", "lavfi", "-i", "color=green:s=320x180:d=2",
                    "-f", "lavfi", "-i", "color=blue:s=320x180:d=2", "-filter_complex", "[0][1][2]concat=n=3:v=1", "-r", "24", video], check=True)
    report = {"fps": 24.0, "duration_s": 6.0, "shots": [   # the detector has its own tests; this one is about the frames
        {"shot": k + 1, "in": 2.0 * k, "out": 2.0 * k + 2, "duration": 2.0, "into": "cut" if k else "start", "blend_in": "", "blend_out": ""}
        for k in range(3)]}
    rows = hand.grab(video, report, str(tmp_path / "frames"))
    top = lambda p: int(np.asarray(Image.open(p).convert("RGB"), np.float64).mean((0, 1)).argmax())
    assert [[top(r[k]) for k in ("a", "m", "m2", "b")] for r in rows] == [[0] * 4, [1] * 4, [2] * 4]   # every frame is its own shot's colour
    assert Image.open(rows[0]["a"]).width == hand.THUMB_W and [r["seconds"] for r in rows] == [2.0, 2.0, 2.0]
    # a piece of many shots asks for more frames than one ffmpeg select expression can name
    many = {**report, "shots": [{"shot": k + 1, "in": k / 6, "out": (k + 1) / 6, "duration": 1 / 6, "into": "cut" if k else "start",
                                 "blend_in": "", "blend_out": ""} for k in range(36)]}
    rows = hand.grab(video, many, str(tmp_path / "many"))
    assert len(rows) == 36 and all(r["a"] and r["m"] and r["b"] and os.path.exists(r["b"]) for r in rows)
