"""Camera movement from synthetic frames with known moves: a texture rolled, scaled, jittered, flat, and a block crossing
a still background. No footage; the one test that decodes a file makes it with ffmpeg and skips without it."""
import test_footage as tf  # first: it sets the environment footage_index reads at import

import json
import os
import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from footage_index import motion, trim

H, W, N = trim.HEIGHT, trim.WIDTH, 13  # a second of frames


def texture(seed=0, n=512):
    """Smooth noise in 0..1 with detail at every size, n px square: a stand-in for a picture."""
    f = np.fft.fft2(np.random.default_rng(seed).normal(size=(n, n)))
    k = np.hypot(*np.meshgrid(np.fft.fftfreq(n), np.fft.fftfreq(n)))
    k[0, 0] = 1
    g = np.real(np.fft.ifft2(f / k ** 1.2))
    return ((g - g.min()) / (g.max() - g.min())).astype(np.float32)


def view(tex, dx=0.0, dy=0.0, s=1.0):
    """An H x W view of tex whose content sits (dx, dy) px right and down of the unmoved view and s times its size."""
    a = 2.0 / s  # the texture is read at twice the view's size, so a zoom in has detail to show
    coef = (a, 0, tex.shape[1] / 2 - a * (W / 2 + dx), 0, a, tex.shape[0] / 2 - a * (H / 2 + dy))
    return np.asarray(Image.fromarray(tex).transform((W, H), Image.AFFINE, coef, Image.BICUBIC), np.float32)


def stack(move):
    """N frames; move(i) gives frame i's (dx, dy, scale)."""
    tex = texture()
    return np.stack([view(tex, *move(i)) for i in range(N)])


def test_shift_reads_a_roll_and_a_fraction_of_a_pixel():
    a = view(texture())
    dx, dy, pk = motion.shift(a, np.roll(a, (3, -7), axis=(0, 1)))
    assert abs(dx + 7) < 0.05 and abs(dy - 3) < 0.05 and pk > 0.9
    for sx, sy in [(0.3, -0.6), (2.5, 1.4), (-11.2, 4.7)]:
        dx, dy, pk = motion.shift(a, view(texture(), sx, sy))
        assert abs(dx - sx) < 0.15 and abs(dy - sy) < 0.15 and pk > 0.5
    assert motion.shift(np.full((H, W), 0.4, np.float32), np.full((H, W), 0.4, np.float32))[2] < 0.05  # flat: no peak
    noise = np.random.default_rng(1).random((2, H, W)).astype(np.float32)
    assert motion.shift(noise[0], noise[1])[2] < motion.MATCH_MIN / 2  # unrelated pictures


def test_match_reads_a_known_scale_and_shift():
    a = view(texture())
    for sc in (1.01, 1.03, 0.97):
        dx, dy, z, conf = motion.match(a, view(texture(), s=sc))
        assert abs(z - (sc - 1)) < 0.004 and abs(dx) < 0.2 and abs(dy) < 0.2 and conf > 0.5
    dx, dy, z, conf = motion.match(a, view(texture(), 2.0, -1.0))
    assert abs(dx - 2.0) < 0.15 and abs(dy + 1.0) < 0.15 and abs(z) < 0.002  # a shift is not a zoom
    dx, dy, z, conf = motion.match(a, view(texture(), 30.0, 0.0))  # too far for half-frame tiles: the whole picture answers
    assert abs(dx - 30.0) < 0.5 and z is None and conf > motion.MATCH_MIN
    assert motion.match(np.zeros((H, W), np.float32), np.zeros((H, W), np.float32))[2:] == (None, 0.0)


@pytest.mark.parametrize("move, cls, word, way", [
    (lambda i: (0, 0, 1), "static", "static", None),
    (lambda i: (2.0 * i, 0, 1), "pan", "pan", "right"),           # 24 px a second: 0.15 of the width
    (lambda i: (-2.5 * i, 0, 1), "pan", "pan", "left"),
    (lambda i: (0, 1.0 * i, 1), "tilt", "tilt-up", "down"),       # the picture slides down: the camera tilts up
    (lambda i: (0, -1.0 * i, 1), "tilt", "tilt-up", "up"),        # one tilt word for both
    (lambda i: (0, 0, 1.005 ** i), "push", "push-in", "in"),      # 6 percent a second, steady
    (lambda i: (0, 0, 0.995 ** i), "pull", "static", "out"),      # no pull in the vocabulary
    (lambda i: (0, 0, 1.02 ** i), "forward", "forward", "in"),    # 24 percent a second: travelling
])
def test_known_moves(move, cls, word, way):
    m = motion.classify(motion.measure(stack(move)))
    assert (m["class"], m["move"], m["direction"]) == (cls, word, way) and m["confidence"] > 0.5


def test_measured_rates_match_the_move():
    m = motion.measure(stack(lambda i: (2.0 * i, -0.5 * i, 1)))
    assert abs(m["pan"] - 2.0 * trim.FPS / W) < 0.01 and abs(m["tilt"] + 0.5 * trim.FPS / H) < 0.01 and m["shake"] < 0.001
    m = motion.measure(stack(lambda i: (0, 0, 1.005 ** i)))
    assert abs(m["zoom"] - np.log(1.005) * trim.FPS) < 0.012 and abs(m["pan"]) < 0.01
    fast = motion.measure(stack(lambda i: (9.0 * i, 0, 1)))  # past REKEY every other frame: the key frame moves on
    assert abs(fast["pan"] - 9.0 * trim.FPS / W) < 0.03


def test_a_move_must_outrun_the_shake():
    j = np.random.default_rng(3).normal(0, 1.2, (N, 2))
    m = motion.classify(motion.measure(stack(lambda i: (j[i, 0], j[i, 1], 1))))
    assert m["class"] == "handheld" and m["direction"] is None and m["shake"] >= motion.SHAKE
    m = motion.classify(motion.measure(stack(lambda i: (j[i, 0] + 0.8 * i, j[i, 1], 1))))  # a drift inside the shake: the hand
    assert m["class"] == "handheld" and m["move"] == "handheld"
    m = motion.classify(motion.measure(stack(lambda i: (j[i, 0] + 9.0 * i, j[i, 1], 1))))  # a whip the same hand makes
    assert (m["class"], m["direction"]) == ("pan", "right")
    m = motion.classify(motion.measure(stack(lambda i: (j[i, 0] / 4, j[i, 1] / 4, 1.02 ** i))))  # a walk forward, stabilised
    assert m["class"] == "forward"


def test_the_fastest_move_that_clears_its_line_names_the_shot():
    base = {"tilt": 0.0, "shake": 0.001, "confidence": 0.7}
    cls = lambda **k: motion.classify({**base, **k})["class"]
    assert cls(pan=0.30, zoom=-0.14) == "pan"      # a zoom read under a faster pan does not rename it
    assert cls(pan=0.05, zoom=0.06) == "push"      # a slow push over a drift too small to be a pan
    assert cls(pan=0.12, zoom=0.20) == "forward" and cls(pan=0.09, zoom=0.03) == "static"
    assert cls(pan=0.12, zoom=None) == "pan" and motion.classify({**base, "pan": 0.3, "zoom": 0.0, "confidence": 0.39}) is None


def test_flat_and_noise_say_nothing():
    assert motion.classify(motion.measure(np.full((N, H, W), 0.5, np.float32))) is None
    assert motion.classify(motion.measure(np.random.default_rng(4).random((N, H, W)).astype(np.float32))) is None
    assert motion.measure(np.zeros((3, H, W), np.float32)) is None  # too few frames
    assert motion.classify(None) is None


def test_a_block_crossing_a_still_background_is_static():
    back = view(texture())
    f = np.stack([back.copy() for _ in range(N)])
    for i in range(N):
        f[i, 30:55, 10 + 8 * i:40 + 8 * i] = 0.9  # 96 px a second across a locked frame
    m = motion.classify(motion.measure(f))
    assert m["class"] == "static" and abs(m["pan"]) < 0.01 and abs(m["zoom"]) < 0.01


def test_tiles_hold_when_a_subject_outweighs_the_background():
    """A figure with far more contrast than the wall behind it, moving along one side: the whole picture's peak follows
    the figure, the tiles do not, and a shift on one side alone is not taken for a zoom."""
    back, fig = 0.5 + 0.05 * (view(texture()) - 0.5), view(texture(1))
    f = np.stack([back.copy() for _ in range(N)])
    for i in range(N):
        d = int(round(1.5 * i))
        f[i, 45:90, 90 + d:140 + d] = fig[45:90, 90:140]
    assert abs(motion.shift(f[0], f[-1])[0] - 18) < 1  # the whole picture reads the figure's 18 px
    m = motion.classify(motion.measure(f))
    assert m["class"] == "static" and abs(m["pan"]) < 0.01 and abs(m["zoom"]) < 0.01 and m["shake"] < motion.SHAKE


def test_direction_term():
    d = lambda way: {"direction": way}
    assert motion.direction_term(d("left"), d("left")) == 1.0 and motion.direction_term(d("in"), d("in")) == 1.0
    assert motion.direction_term(d("left"), d("right")) == 0.0 and motion.direction_term(d("up"), d("down")) == 0.0
    assert motion.direction_term(d("in"), d("out")) == 0.0
    assert motion.direction_term(d("left"), d(None)) == motion.REST == motion.direction_term(d(None), d(None))
    assert motion.direction_term(d("left"), d("up")) == motion.REST  # another axis: nothing continues, nothing opposes
    assert motion.direction_term(None, d("left")) is None and motion.direction_term(d("left"), None) is None


def test_words_are_the_vocabulary_and_match_decon_moves():
    from rpresolve import decon_moves, methods
    assert set(motion.WORDS.values()) <= set(methods.MOVES)
    assert all(motion.WORDS[k] == word for k, (word, _role) in decon_moves.MOVE_WORDS.items())


def test_shot_caches_the_numbers_and_says_nothing_when_unreadable(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(trim, "ROOTS", [str(tmp_path)])
    monkeypatch.setattr(motion.store, "DB", str(tmp_path / "idx" / "f.db"))
    r = {"relpath": "a.mov", "duration": 9.0, "t": 4.0}
    assert motion.shot(r) is None  # offline
    (tmp_path / "a.mov").write_bytes(b"")

    def no_decoder(path, t0, t1):
        raise ValueError("no motion curve: no decoder found")
    monkeypatch.setattr(trim, "frames", no_decoder)
    assert motion.shot(r) is None and not (tmp_path / "idx" / "motion-cache").exists()  # unreadable, and not cached

    def hung(path, t0, t1):
        raise subprocess.TimeoutExpired("ffmpeg", 180)
    monkeypatch.setattr(trim, "frames", hung)
    assert motion.shot(r) is None  # a decode that never came back is unreadable too

    def pan(path, t0, t1):
        calls.append((t0, t1))
        return stack(lambda i: (2.0 * i, 0, 1))
    monkeypatch.setattr(trim, "frames", pan)
    m = motion.shot(r)
    assert m["move"] == "pan" and m["direction"] == "right" and calls == [(3.5, 4.5)]
    files = list((tmp_path / "idx" / "motion-cache").iterdir())
    assert len(files) == 1 and "move" not in json.loads(files[0].read_text())  # the numbers, before any threshold
    monkeypatch.setattr(motion, "MOVE_MIN", 0.5)  # the numbers were kept, so only the word changes
    assert motion.shot(r)["class"] == "static" and len(calls) == 1  # a changed constant re-reads the cache, no decode
    assert motion.shot({"relpath": "a.mov", "duration": 4.2, "t": 4.0}) and calls[-1] == (3.5, 4.2)  # clipped to the take


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_frames_and_shot_from_video(monkeypatch, tmp_path):
    big = np.kron(view(texture()), np.ones((2, 2), np.float32))  # 320 x 180
    raw = b"".join(np.round(np.roll(big, 4 * i, axis=1) * 255).astype(np.uint8).tobytes() for i in range(72))  # 96 px a second
    path = str(tmp_path / "pan.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "320x180", "-r", "24", "-i", "-",
                    "-pix_fmt", "yuv420p", path], input=raw, check=True)
    f = trim.frames(path, 1.0, 2.0)
    assert f.shape[1:] == (H, W) and f.dtype == np.float32 and 11 <= len(f) <= 13 and 0 <= f.min() and f.max() <= 1
    ts, m = trim.curve(path, 1.0, 2.0)
    assert len(m) == len(f) - 1 and np.allclose(m, np.abs(np.diff(f.reshape(len(f), -1), axis=0)).mean(axis=1))
    with pytest.raises(ValueError):
        trim.frames(str(tmp_path / "missing.mp4"), 0.0, 1.0)
    monkeypatch.setattr(trim, "ROOTS", [str(tmp_path)])
    monkeypatch.setattr(motion.store, "DB", str(tmp_path / "idx" / "f.db"))
    got = motion.shot({"relpath": "pan.mp4", "duration": 3.0, "t": 1.5})
    assert got["move"] == "pan" and got["direction"] == "right" and abs(got["pan"] - 0.3) < 0.03
