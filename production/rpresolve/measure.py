"""
rpresolve.measure: numbers from a rendered file, so a grade or a camera
match is judged on the render rather than by eye alone. Offline: ffmpeg
reads the file; nothing touches Resolve.

Per sampled frame, and pooled over the file:
    - luma p1 / p5 / p50 / p95 / p99 in IRE (Rec.709 luma of the display RGB)
    - clipping: share of pixels with any channel at the top code value, or
      every channel at zero
    - legal range: ffmpeg signalstats YMIN / YMAX, scaled to 8-bit code
      values (legal video range is 16..235)
    - skin, where macOS Vision finds a face: Lab, chroma, and the
      vectorscope hue angle against the skin-tone line (123 degrees), read on
      the cheek apples as rpstills reads them, with L_srgb the number to set
      beside `rpstills audit`; warnings say when the read cannot be trusted
    - light: per face, the lighting ratio by the (key + fill) : fill
      convention in stops (the lit cheek's linear luma over the shadow
      cheek's; one stop is 2:1), withheld when the cheeks are at clip; the
      share of the frame in each shadow class
      (readable, sculpted, lost); highlight clip share and tail slope in
      the top 10 percent
With a delivery encode (--delivery), the readable-shadow share of the master
against the encode: the QC row for low-key work that social compression
crushes. Ratios and shadow classes are withheld when the file is tagged PQ,
HLG, linear or log, and the report names the transfer it read the file as;
the ratio names (flat, classic, dramatic, extreme) label and never gate.
With segments (label=start-end, seconds), the skin medians per label and
the pairwise CIEDE2000 between labels: the camera-match numbers.

The input is taken as display-encoded Rec.709 with a 2.4 gamma, the house
delivery encoding. The file's own colour tags are reported beside the
numbers, never used to guess a different decode.

numpy is required (the system /usr/bin/python3 has it). Face boxes need
macOS with swiftc; without them the skin section reads UNAVAILABLE.
"""

import json
import os
import re
import subprocess
import tempfile
import threading

import numpy as np

from . import color
from .detect import cropped_size, fit_frame  # noqa: F401  (stdlib home, shared with reframe)
# The Vision helper lives in vision.py (stdlib only); these names stay here too.
from .vision import CACHE_DIR, SWIFTC, VISION_SOURCE, face_boxes, vision_binary  # noqa: F401

FFMPEG = os.environ.get("RPRESOLVE_FFMPEG", "/opt/homebrew/bin/ffmpeg")
FFPROBE = os.environ.get("RPRESOLVE_FFPROBE", "/opt/homebrew/bin/ffprobe")

SKIN_LINE_DEG = 123.0
UNAVAILABLE = "UNAVAILABLE"
# Skin mask inside a face box, as YCbCr ranges on 8-bit full-range values
# (the widely used Chai and Ngan bounds). Only for a face without landmarks.
SKIN_CB, SKIN_CR = (77, 127), (133, 173)
# The cheek sample, as rpstills.skin and rpstills.measure take it. rpresolve does
# not import rpstills (numpy only, Python 3.9), so test_rpstills_skin pins these to it.
CHEEK_AT = 0.40             # share of the way from the eye centre to the same-side mouth corner
CHEEK_RADII = (0.06, 0.05)  # ellipse radii as shares of the face box (width, height)
CHEEK_TONE_CB, CHEEK_TONE_CR = (77, 135), (133, 180)  # BT.601 8-bit, as OpenCV's YCrCb
CHEEK_TONE_MIN = 0.5        # the tone gate applies only when at least this share of the patch passes it
CLIP_AT = 252 / 255         # a channel at or above this is clipped
CLIP_MAX = 0.05             # house convention: past this share of clipped sample pixels, the read is a floor
PIXEL_STRIDE = 2  # per-frame luma and clipping use every second row and column
TIMEOUT_S = 300   # per ffmpeg/ffprobe call; a stalled SMB read must not hang the run
READ_AS = "BT.1886 display: Rec.709 primaries, 2.4 gamma, D65"
NOT_REC709 = {"smpte2084": "PQ", "arib-std-b67": "HLG", "linear": "linear", "log100": "log", "log316": "log"}
SIDE_MIN_PIXELS = 50   # skin pixels each half of a face needs for a lighting ratio
# House conventions, not standards: where shadow starts and ends and what counts as texture.
SHADOW_MAX_IRE = 25.0  # a block whose mean luma is at or under this is shadow
LOST_IRE = 2.0         # shadow at or under this is lost: at the floor
TEXTURE_IRE = 0.75     # rms detail (pixel minus the mean of its four neighbours) that makes shadow readable
BLOCK = 8              # shadow classes are read per BLOCK x BLOCK tile
DELIVERY_LIMIT_PTS = 10.0  # trial C8: the encode keeps its readable-shadow share within this of the master
# ffprobe color_space tag -> ffmpeg scale in_color_matrix. Anything else,
# untagged included, is decoded as Rec.709 and the report says so.
MATRICES = {"bt709": "bt709", "smpte170m": "bt601", "bt470bg": "bt601",
            "bt2020nc": "bt2020", "bt2020c": "bt2020"}


class MeasureError(RuntimeError):
    pass


def _run(cmd, **kw):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=TIMEOUT_S, **kw)
    except subprocess.TimeoutExpired:
        raise MeasureError(f"{os.path.basename(cmd[0])} timed out after {TIMEOUT_S}s")


# ---------------------------------------------------------------------------
# Reading the render
# ---------------------------------------------------------------------------

def probe(path):
    """{width, height, duration, fps, codec, profile, color tags} of the
    first video stream."""
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
           "stream=duration,codec_name,profile,width,height,avg_frame_rate,color_range,color_space,color_transfer,"
           "color_primaries,pix_fmt:stream_side_data=rotation,crop_top,crop_bottom,crop_left,crop_right:stream_tags=rotate,DURATION:format=duration,format_name",
           "-of", "json", "file:" + path]
    proc = _run(cmd, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise MeasureError(f"ffprobe failed on {path}: {proc.stderr.strip()[-200:]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise MeasureError(f"no video stream in {path}")
    s = streams[0]
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        duration = 0.0
    if "image2" in (fmt.get("format_name") or "").split(","):
        duration = 0.0  # ffmpeg gives a JPEG one frame's 0.04s, and any seek then loses its only frame
    width, height = cropped_size(s)
    # ffmpeg auto-rotates on decode, so a quarter-turn swaps the frame's size.
    if rotation(s) % 180 == 90:
        width, height = height, width
    stream_duration = 0.0  # 0 when the container keeps none (Matroska, without its DURATION tag)
    try:
        stream_duration = float(s.get("duration") or 0)
        if not stream_duration and (s.get("tags") or {}).get("DURATION"):
            h, m, sec = (s["tags"]["DURATION"].split(":") + ["0", "0"])[:3]
            stream_duration = int(h) * 3600 + int(m) * 60 + float(sec)
    except ValueError:
        pass
    return {"width": width, "height": height, "duration": duration, "stream_duration": stream_duration,
            "fps": s.get("avg_frame_rate", ""), "codec": s.get("codec_name", ""),
            "profile": s.get("profile", ""),
            "tags": {k: s.get(k, "") for k in ("pix_fmt", "color_range", "color_space",
                                               "color_transfer", "color_primaries")}}


def rotation(stream):
    """Display rotation in degrees (0..359) from ffprobe's side data or the
    older 'rotate' tag."""
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def decode_filter(tags):
    """(-vf value, note) that decodes YUV with an explicit matrix and range
    from the file's tags; ffmpeg's own default is BT.601 when untagged. RGB
    sources need no filter."""
    if is_rgb_source(tags.get("pix_fmt")):
        return None, ""
    space = tags.get("color_space") or ""
    matrix = MATRICES.get(space, "bt709")
    note = "" if space in MATRICES else f"color_space '{space or 'untagged'}': decoded as bt709"
    rng = "full" if tags.get("color_range") == "pc" else "limited"
    return f"scale=in_color_matrix={matrix}:in_range={rng}", note


def sample_times(duration, count):
    """count times spread evenly through the file, avoiding the first and
    last instants. A still (no duration) gives one sample at 0."""
    if duration <= 0 or count <= 1:
        return [0.0] if duration <= 0 else [duration / 2]
    return [duration * (i + 0.5) / count for i in range(count)]


def read_frame(path, t, width, height, vf=None):
    """One frame at time t as float RGB 0..1, shape (h, w, 3), decoded by
    ffmpeg to full-range 16-bit RGB (limited-range sources are expanded).
    width and height are the displayed (rotated) size from probe(). A still
    reads at 0, which seeks nothing: a seek loses a JPEG's only frame."""
    seek = ["-ss", f"{t:.3f}"] if t > 0 else []
    cmd = [FFMPEG, "-v", "error", *seek, "-i", "file:" + path, "-frames:v", "1"]
    cmd += ["-vf", vf] if vf else []
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgb48le", "-"]
    proc = _run(cmd)
    want = width * height * 6
    if proc.returncode == 0 and len(proc.stdout) != want:  # trust the decoded frame over a probe a pixel off
        width, height = fit_frame(len(proc.stdout), width, height, 6) or (width, height)
        want = width * height * 6
    if proc.returncode != 0 or len(proc.stdout) < want:
        raise MeasureError(f"ffmpeg could not read a frame at {t:.3f}s: "
                           f"{proc.stderr.decode(errors='replace').strip()[-200:]}")
    arr = np.frombuffer(proc.stdout[:want], dtype="<u2").reshape(height, width, 3)
    return arr.astype(np.float64) / 65535.0


_STAT = re.compile(r"lavfi\.signalstats\.(YMIN|YMAX|YAVG|UAVG|VAVG)=([\d.]+)")


def signal_frames(path, bit_depth, t=0.0, count=1):
    """Per frame from ffmpeg signalstats, from time t: a list of dicts with
    ymin, ymax, yavg, uavg and vavg in 8-bit code values. Empty when
    signalstats printed nothing."""
    seek = ["-ss", f"{t:.3f}"] if t > 0 else []
    cmd = [FFMPEG, "-v", "error", *seek, "-i", "file:" + path, "-frames:v", str(count),
           "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-"]
    proc = _run(cmd, encoding="utf-8", errors="replace")
    scale = 2 ** (bit_depth - 8)
    frames = []
    for block in proc.stdout.split("frame:")[1:]:
        found = {k: float(v) / scale for k, v in _STAT.findall(block)}
        if len(found) == 5:
            frames.append({k.lower(): v for k, v in found.items()})
    return frames


def legal_range(path, t, bit_depth):
    """(YMIN, YMAX) from ffmpeg signalstats at time t, in 8-bit code values."""
    frames = signal_frames(path, bit_depth, t)
    return (frames[0]["ymin"], frames[0]["ymax"]) if frames else None


# ---------------------------------------------------------------------------
# One pass over every frame at a low rate: luma shares for the colour row
# ---------------------------------------------------------------------------

LEGAL_WHITE_Y = 235    # 8-bit code of legal white; a luma above this is over legal
HARD_HIGH_Y = 252      # at or above this a pixel is at hard clipping
HARD_LOW_Y = 4         # at or under this a pixel is crushed past legal black
LEGAL_BLACK_Y = 16
BAR_Y_MAX = 24         # a letterbox or pillarbox bar is dark ...
BAR_SPREAD = 3         # ... and flat to within this many codes in every frame read
BAR_PROBES = 12        # frames read to find the bars before the pass
PASS_TIMEOUT_S = 3600  # one decode of a long file, over a slow mount, still ends


def luma_bits(pix_fmt):
    """Bit depth to read luma at: the file's own above 8 bits (10 for yuv422p10le),
    else 8. Converting a deep source to 8-bit gray rescales and rounds, so a
    clamp at 10-bit 940 lands on 234, not 235."""
    m = re.search(r"(\d+)(?:le|be)$", pix_fmt or "")
    return int(m.group(1)) if m and 8 < int(m.group(1)) <= 16 else 8


def _luma_cmd(path, vf, seek=None, frames=None, bits=8, planes=1):
    """ffmpeg reading the Y plane as gray at `bits` (little-endian 16-bit words
    above 8), the code values of the file, never rescaled.
    The decoder applies Frame Cropping and rotation, as probe() reports.
    planes=3 reads Y, Cb and Cr at 4:4:4 instead, chroma repeated to the luma
    grid (nearest neighbour: an interpolating upsample overshoots at a colour
    edge and would invent out-of-range chroma)."""
    tail = "extractplanes=y,format=" + ("gray" if bits == 8 else f"gray{bits}le") if planes == 1 \
        else "scale=flags=neighbor,format=yuv444p" + ("" if bits == 8 else f"{bits}le")
    return [FFMPEG, "-v", "error", "-nostdin", *(["-ss", f"{seek:.3f}"] if seek else []),
            "-i", "file:" + path, *(["-frames:v", str(frames)] if frames else []),
            "-vf", vf + ("," if vf else "") + tail, "-f", "rawvideo", "-"]


def read_luma(path, t, width, height, bits=8):
    """One frame's Y plane at time t as codes (uint8, or uint16 above 8 bits), shape (h, w)."""
    item = 1 if bits == 8 else 2
    proc = _run(_luma_cmd(path, "", seek=t, frames=1, bits=bits))
    if proc.returncode == 0 and len(proc.stdout) != width * height * item:  # trust the decoded frame over a probe a pixel off
        width, height = fit_frame(len(proc.stdout) // item, width, height) or (width, height)
    if proc.returncode != 0 or len(proc.stdout) < width * height * item:
        raise MeasureError(f"ffmpeg could not read a frame at {t:.3f}s: "
                           f"{proc.stderr.decode(errors='replace').strip()[-200:]}")
    return np.frombuffer(proc.stdout[:width * height * item],
                         dtype=np.uint8 if item == 1 else "<u2").reshape(height, width)


def luma_stream(path, width, height, fps, bits=8, planes=1):
    """Yield every frame's Y plane at fps from one ffmpeg decode, one at a
    time (a long 4K file is never held whole). Raises MeasureError when the
    decode fails or ends mid-frame, which a wrong size would also look like.
    planes=3 yields Y, Cb and Cr at 4:4:4, shape (3, h, w)."""
    size = width * height * planes * (1 if bits == 8 else 2)
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(_luma_cmd(path, f"fps={fps:g}", bits=bits, planes=planes), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err)
        timer = threading.Timer(PASS_TIMEOUT_S, proc.kill)
        timer.start()
        try:
            while True:
                buf = bytearray(size)
                got = proc.stdout.readinto(buf)
                if not got:
                    break
                while got < size:
                    more = proc.stdout.readinto(memoryview(buf)[got:])
                    if not more:
                        raise MeasureError(f"ffmpeg ended mid-frame ({got} of {size} bytes): "
                                           "the picture is not the size ffprobe reported")
                    got += more
                yield np.frombuffer(buf, dtype=np.uint8 if bits == 8 else "<u2").reshape(
                    (height, width) if planes == 1 else (planes, height, width))
            rc = proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if rc != 0:
            err.seek(0)
            raise MeasureError(f"ffmpeg failed reading {os.path.basename(path)} (exit {rc}): "
                               + err.read().decode(errors="replace").strip()[-200:])


def edge_bars(frames):
    """(top, bottom, left, right): how many edge rows and columns are a bar
    in every frame given: dark (at most BAR_Y_MAX) and flat to within
    BAR_SPREAD codes across all of them. Never the whole picture: a file
    that is black throughout has no bars to mask."""
    lo_r = hi_r = lo_c = hi_c = None
    for y in frames:
        rmin, rmax = y.min(axis=1).astype(np.int16), y.max(axis=1).astype(np.int16)
        cmin, cmax = y.min(axis=0).astype(np.int16), y.max(axis=0).astype(np.int16)
        if lo_r is None:
            lo_r, hi_r, lo_c, hi_c = rmin, rmax, cmin, cmax
        else:
            lo_r, hi_r = np.minimum(lo_r, rmin), np.maximum(hi_r, rmax)
            lo_c, hi_c = np.minimum(lo_c, cmin), np.maximum(hi_c, cmax)
    if lo_r is None:
        return 0, 0, 0, 0
    row_bar = (hi_r <= BAR_Y_MAX) & (hi_r - lo_r <= BAR_SPREAD)
    col_bar = (hi_c <= BAR_Y_MAX) & (hi_c - lo_c <= BAR_SPREAD)

    def run(flags):  # leading True count
        n = int(np.argmin(flags)) if not flags.all() else len(flags)
        return n

    top, bottom = run(row_bar), run(row_bar[::-1])
    left, right = run(col_bar), run(col_bar[::-1])
    if top + bottom >= len(row_bar) or left + right >= len(col_bar):
        return 0, 0, 0, 0
    return top, bottom, left, right


def luma_shares(y, bars=(0, 0, 0, 0), bits=8):
    """Percent of the active picture (the frame less its bars) above legal
    white, exactly at it (a grade's clamp), at hard clipping, crushed to or under HARD_LOW_Y, and under legal
    black; its luma min and max; and how many bar pixels sit over legal
    white (a bar that held a picture after all). One histogram of the
    active picture gives all of it. y holds codes at `bits`; the thresholds
    are the 8-bit ones scaled up (legal white 235 is 940 at 10 bits) and
    ymin and ymax come back as 8-bit codes. Each 8-bit value owns the band of
    codes that floor to it (235 is 940 to 943 at 10 bits), so "over 235" starts
    at 944 and a clamp's ringing at 941 to 943 stays at legal white."""
    sh = bits - 8
    white, high, low, black = LEGAL_WHITE_Y << sh, HARD_HIGH_Y << sh, (HARD_LOW_Y + 1) << sh, LEGAL_BLACK_Y << sh
    over = (LEGAL_WHITE_Y + 1) << sh
    top, bottom, left, right = bars
    h, w = y.shape
    act = y[top:h - bottom, left:w - right]
    hist = np.bincount(act.ravel(), minlength=1 << bits)
    n = int(hist.sum())
    pct = lambda c: 100.0 * int(c) / n  # noqa: E731
    outside = int(np.count_nonzero(y >= over)) - int(hist[over:].sum()) if any(bars) else 0
    present = np.flatnonzero(hist)
    return {"over_235_pct": pct(hist[over:].sum()), "at_235_pct": pct(hist[white:over].sum()), "hard_high_pct": pct(hist[high:].sum()),
            "hard_low_pct": pct(hist[:low].sum()), "under_16_pct": pct(hist[:black].sum()),
            "ymin": int(present[0]) >> sh, "ymax": int(present[-1]) >> sh, "bar_hot_px": outside}


def _frame_pass(path, fps, check_cancel=None, read=None, planes=1):
    """Every frame of the file at fps (one decode), constant dark bars found
    first, each frame given to read(frame, bars, bits) for its dict. Returns
    (info, [w, h], bars, per_frame); raises MeasureError, also when the file
    ends early."""
    info = probe(path)
    w, h = info["width"], info["height"]
    dur = info["duration"]
    pic = info.get("stream_duration") or dur  # the picture's own length; audio may outlast it
    bits = luma_bits(info["tags"]["pix_fmt"])
    probes = [read_luma(path, t, w, h, bits) for t in sample_times(pic, BAR_PROBES)] if dur > 0 \
        else [read_luma(path, 0.0, w, h, bits)]
    bars = edge_bars([p >> (bits - 8) for p in probes])  # bar limits are 8-bit codes
    h, w = probes[0].shape  # the decoded size, which a probe can miss by a pixel
    del probes
    per = []
    for i, y in enumerate(luma_stream(path, w, h, fps, bits, planes)):
        if check_cancel:
            check_cancel()
        d = (read or luma_shares)(y, bars, bits)
        d["t"] = round(i / fps, 3)
        per.append(d)
    if not per:
        raise MeasureError("ffmpeg returned no frames")
    # ffmpeg exits 0 on a truncated file; the picture's own duration (not the container's, which
    # audio can outrun) says how many frames are due. A clip too short for two is not judged.
    vdur = info["stream_duration"]  # none known: no check, the container's duration would count audio
    due = int(vdur * fps)
    if vdur > 0 and len(per) < due - 2:
        raise MeasureError(f"read {len(per)} frames, {due} due at {fps:g} a second over {vdur:g} s: the file ends early")
    return info, [w, h], bars, per


def luma_pass(path, fps=1.5, check_cancel=None):
    """The colour row's numbers: every frame of the file at fps (one decode),
    each read as luma shares of the active picture with constant dark bars
    masked. Returns {frames, fps, bars, size, worst: {...}, per_frame: [...]};
    raises MeasureError. The Y code values are the file's own (limited range
    assumed: the caller skips full-range and RGB files)."""
    info, (w, h), bars, per = _frame_pass(path, fps, check_cancel)
    keys = ("over_235_pct", "at_235_pct", "hard_high_pct", "hard_low_pct", "under_16_pct", "bar_hot_px")
    worst = {k: max(d[k] for d in per) for k in keys}
    worst["ymin"], worst["ymax"] = min(d["ymin"] for d in per), max(d["ymax"] for d in per)
    return {"frames": len(per), "fps": fps, "size": [w, h], "bars": list(bars), "worst": worst,
            "per_frame": per, "tags": info["tags"]}


# ---------------------------------------------------------------------------
# Picture measures for the qc picture rows: gamut, flat-area noise, flicker.
# Working defaults, uncalibrated: no set of renders has been run against them.
# ---------------------------------------------------------------------------

CHROMA_LEGAL = (16, 240)  # 8-bit Cb and Cr codes of the legal range
FLAT_CODES = 2.0          # a tile is flat when its quadrant means lie within this many 8-bit codes ...
FLAT_NOISE_SHARE = 0.5    # ... or this share of its own noise, about what noise alone puts between them ...
FLAT_MIN_TILES = 50       # ... and a frame with fewer flat tiles has no flat area to read


def gamut_shares(yuv, bars=(0, 0, 0, 0), bits=8, tol=0.05):
    """Chroma and gamut of one frame's active picture. yuv holds limited-range
    BT.709 Y, Cb and Cr codes at `bits`, shape (3, h, w). out_pct: percent of
    pixels whose unclipped R'G'B' has a channel under -tol or over 1 + tol.
    chroma_illegal_pct: percent with Cb or Cr outside the legal 16 to 240
    (8-bit; each value owns the band of deeper codes that floor to it, as in
    luma_shares). chroma_p50 and chroma_p90: Lab C* percentiles of every
    second pixel each way, read as measure reads a display (clipped to 0..1)."""
    top, bottom, left, right = bars
    h, w = yuv.shape[1:]
    y, cb, cr = (p[top:h - bottom, left:w - right].astype(np.float32) / (1 << (bits - 8)) for p in yuv)
    illegal = (np.minimum(cb, cr) < CHROMA_LEGAL[0]) | (np.maximum(cb, cr) >= CHROMA_LEGAL[1] + 1)
    kr, kg, kb = color.REC709_LUMA
    y, cb, cr = (y - LEGAL_BLACK_Y) / 219, (cb - 128) / 224, (cr - 128) / 224
    r, b = y + 2 * (1 - kr) * cr, y + 2 * (1 - kb) * cb
    rgb = np.stack([r, (y - kr * r - kb * b) / kg, b], axis=-1)
    out = ((rgb < -tol) | (rgb > 1 + tol)).any(axis=-1)
    p50, p90 = np.percentile(color.chroma(color.rec709_to_lab(rgb[::2, ::2])), [50, 90])
    return {"out_pct": 100.0 * float(out.mean()), "chroma_illegal_pct": 100.0 * float(illegal.mean()),
            "chroma_p50": float(p50), "chroma_p90": float(p90)}


def flat_noise(y, bits=8):
    """Noise in the flat areas of one Y plane: a standard deviation in 8-bit
    codes, or None when fewer than FLAT_MIN_TILES tiles are flat. Per BLOCK x
    BLOCK tile the noise is the rms of the pixel minus its four neighbours'
    mean (the residual shadow_classes uses; a ramp leaves none), over sqrt(1.25)
    because that residual of white noise carries 1.25 times its variance. A
    tile is flat when its four quadrant means lie within FLAT_CODES, or within
    FLAT_NOISE_SHARE of its own noise when that is larger (so heavy noise does
    not unflatten a wall; a gate as wide as the noise itself let clean fine
    detail over shading through), and its mean is inside legal black and
    white, where noise is not clipped away. The frame's figure is the median
    over its flat tiles. Spatial only: fine texture on a flat tone reads as
    noise, and a clean graphic reads as none."""
    y = y.astype(np.float32) / (1 << (bits - 8))
    core = y[1:-1, 1:-1]
    res = core - (y[:-2, 1:-1] + y[2:, 1:-1] + y[1:-1, :-2] + y[1:-1, 2:]) / 4
    h, w = core.shape[0] // BLOCK, core.shape[1] // BLOCK
    if h * w < FLAT_MIN_TILES:
        return None
    half = BLOCK // 2
    tiles = lambda a: a[:h * BLOCK, :w * BLOCK].reshape(h, 2, half, w, 2, half)  # noqa: E731
    sigma = np.sqrt((tiles(res) ** 2).mean(axis=(1, 2, 4, 5)) / 1.25)
    quad = tiles(core).mean(axis=(2, 5))
    mean = quad.mean(axis=(1, 3))
    flat = ((quad.max(axis=(1, 3)) - quad.min(axis=(1, 3)) <= np.maximum(FLAT_CODES, FLAT_NOISE_SHARE * sigma))
            & (mean > LEGAL_BLACK_Y) & (mean < LEGAL_WHITE_Y))
    return float(np.median(sigma[flat])) if int(flat.sum()) >= FLAT_MIN_TILES else None


def flicker_level(yavg, fps, win_s=1.0):
    """Frame-to-frame luminance flicker of a series of per-frame mean luma:
    (level, seconds), the worst window's level and where that window starts,
    or None under three frames. Per frame the flicker is |mean minus the mean
    of its two neighbours|, so a ramp (a fade) reads 0; each window of win_s
    takes the median, so one cut does not move it. A beat slower than about
    2 Hz barely registers, and banding that leaves the frame mean alone
    does not at all."""
    y = np.asarray(yavg, dtype=np.float64)
    if len(y) < 3:
        return None
    d = np.abs(y[1:-1] - (y[:-2] + y[2:]) / 2)
    n = max(2, int(round(fps * win_s)))
    # a tail under half a window is left out: one cut there would be its whole median
    med = [float(np.median(d[i:i + n])) for i in range(0, len(d), n) if i == 0 or len(d) - i >= n / 2]
    k = int(np.argmax(med))
    return med[k], k * n / fps


def picture_pass(path, fps=1.5, tol=0.05):
    """The gamut and noise numbers of the qc picture rows: every frame of the
    file at fps (one decode at 4:4:4, the file's own codes), bars masked as in
    luma_pass. Returns {frames, fps, size, bars, per_frame: [gamut_shares'
    keys plus noise and t], tags}; raises MeasureError. Limited-range BT.709
    is assumed: the caller skips what is not."""
    def read(yuv, bars, bits):
        top, bottom, left, right = bars
        h, w = yuv.shape[1:]
        return dict(gamut_shares(yuv, bars, bits, tol),
                    noise=flat_noise(yuv[0, top:h - bottom, left:w - right], bits))
    info, size, bars, per = _frame_pass(path, fps, read=read, planes=3)
    return {"frames": len(per), "fps": fps, "size": size, "bars": list(bars), "per_frame": per,
            "tags": info["tags"]}


RGB_PIX_FMTS = ("rgb", "bgr", "gbr", "argb", "rgba", "abgr", "bgra", "gray", "pal8")


def is_rgb_source(pix_fmt):
    """True for RGB and greyscale pixel formats, where the Y'CbCr legal
    range (16..235) does not apply."""
    return (pix_fmt or "").startswith(RGB_PIX_FMTS)


def bit_depth(pix_fmt):
    """Bits per component of a Y'CbCr pixel format: yuv420p10le and
    p010le -> 10; formats without a width suffix are 8-bit."""
    m = re.search(r"(\d{2})(le|be)$", pix_fmt or "")
    return int(m.group(1)) if m else 8


# ---------------------------------------------------------------------------
# Pure measurements (tested on synthetic arrays)
# ---------------------------------------------------------------------------

def luma_stats(rgb, stride=PIXEL_STRIDE):
    y = color.luma_ire(rgb[::stride, ::stride].reshape(-1, 3))
    return {k: round(float(v), 2) for k, v in zip(("p1", "p5", "p50", "p95", "p99"),
                                                  np.percentile(y, [1, 5, 50, 95, 99]))}


def clipping(rgb, stride=PIXEL_STRIDE):
    """Share of pixels (percent) with any channel at the top code value, and
    with every channel at zero."""
    px = rgb[::stride, ::stride].reshape(-1, 3)
    top = 1.0 - 0.5 / 255
    bottom = 0.5 / 255
    return {"high_pct": round(float(np.mean(px.max(axis=1) >= top)) * 100, 3),
            "low_pct": round(float(np.mean(px.max(axis=1) <= bottom)) * 100, 3)}


def skin_mask(rgb):
    """Boolean mask of skin-coloured pixels (YCbCr bounds, 8-bit full range)."""
    y = color._dot3(rgb, color.REC709_LUMA)
    cb = 128 + 255 * (rgb[..., 2] - y) / 1.8556
    cr = 128 + 255 * (rgb[..., 0] - y) / 1.5748
    return ((cb >= SKIN_CB[0]) & (cb <= SKIN_CB[1]) & (cr >= SKIN_CR[0]) & (cr <= SKIN_CR[1]))


def face_region(rgb, box):
    """The inner part of a face box (normalized, top-left origin): the middle
    60 percent across and 25..85 percent down, which keeps cheeks and nose
    and leaves most hair and background out."""
    h, w = rgb.shape[:2]
    x0 = int((box["x"] + 0.2 * box["w"]) * w)
    x1 = int((box["x"] + 0.8 * box["w"]) * w)
    y0 = int((box["y"] + 0.25 * box["h"]) * h)
    y1 = int((box["y"] + 0.85 * box["h"]) * h)
    x0, x1 = max(0, x0), min(w, max(x0 + 1, x1))
    y0, y1 = max(0, y0), min(h, max(y0 + 1, y1))
    return rgb[y0:y1, x0:x1]


def cheek_patches(rgb, box):
    """(left, right) pixels of the cheek apples, image-left first: an ellipse
    CHEEK_AT of the way from each eye centre to the mouth corner on its side.
    Eyes and corners pair by image x, whatever Vision called them. None when
    the box has no landmarks."""
    marks = box.get("landmarks") or {}
    if not all(marks.get(k) for k in ("leftEye", "rightEye", "outerLips")):
        return None
    h, w = rgb.shape[:2]
    size = np.array([w, h], float)
    eyes = sorted((np.asarray(marks[k], float).reshape(-1, 2).mean(axis=0) * size for k in ("leftEye", "rightEye")),
                  key=lambda e: e[0])
    lips = np.asarray(marks["outerLips"], float).reshape(-1, 2) * size
    corners = lips[lips[:, 0].argmin()], lips[lips[:, 0].argmax()]
    rx, ry = max(1.0, CHEEK_RADII[0] * box["w"] * w), max(1.0, CHEEK_RADII[1] * box["h"] * h)
    patches = []
    for eye, corner in zip(eyes, corners):
        cx, cy = eye + CHEEK_AT * (corner - eye)
        x0, x1 = max(0, int(cx - rx)), max(0, min(w, int(cx + rx) + 2))  # landmarks can run off the frame
        y0, y1 = max(0, int(cy - ry)), max(0, min(h, int(cy + ry) + 2))
        yy, xx = np.ogrid[y0:y1, x0:x1]
        patches.append(rgb[y0:y1, x0:x1][((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2 <= 1])
    return tuple(patches)


def cheek_tone(px):
    """Which pixels (n, 3) sit in the cheek tone box: rpstills.skin.tone_mask."""
    q = np.rint(np.clip(px, 0, 1) * 255)
    y = color._dot3(q, (0.299, 0.587, 0.114))
    cr, cb = np.rint((q[:, 0] - y) * 0.713 + 128), np.rint((q[:, 2] - y) * 0.564 + 128)
    return ((cb >= CHEEK_TONE_CB[0]) & (cb <= CHEEK_TONE_CB[1])
            & (cr >= CHEEK_TONE_CR[0]) & (cr <= CHEEK_TONE_CR[1]))


def skin_sample(rgb, box):
    """The pixels one face's skin is read on: {"left", "right", "region",
    "clipped", "warnings"}. With landmarks, the cheek apples (region "cheek"),
    which stay put when the exposure moves, keeping only the tone box's pixels
    (a spectacle rim is not skin) unless under CHEEK_TONE_MIN of them pass.
    Without, skin_mask over the inner face box (region "box"): a fixed chroma
    box over eyes, brows and lips, which reads low and drops bright skin, so
    it always warns."""
    patches = cheek_patches(rgb, box)
    warnings = []
    if patches is None:
        inner = face_region(rgb, box)
        mask, half = skin_mask(inner), inner.shape[1] // 2
        left, right, region = inner[:, :half][mask[:, :half]], inner[:, half:][mask[:, half:]], "box"
        warnings.append("no face landmarks: read on the skin mask of the face box, not the cheek. It sits "
                        "well off a cheek read and loses bright skin; do not set exposure from it")
    else:
        left, right = patches
        region = "cheek"
    both = np.concatenate([left, right])
    if patches is not None and len(both):
        tone = cheek_tone(both)
        if tone.mean() >= CHEEK_TONE_MIN:
            left, right = left[cheek_tone(left)], right[cheek_tone(right)]
        else:
            warnings.append(f"only {tone.mean():.0%} of the cheek sample is in the skin tone box, so it is read "
                            "whole: the white balance is far off, or something other than skin is on the cheek")
    # A box is checked before its mask, which has already dropped the brightest skin.
    checked = both if patches is not None else inner.reshape(-1, 3)
    clip = float((checked.max(axis=1) >= CLIP_AT).mean()) if len(checked) else 0.0
    if clip > CLIP_MAX:
        warnings.append(f"{clip:.0%} of the sample has a channel at clip: L* and hue are limits, not readings, "
                        "and the lighting ratio is withheld")
    return {"left": left, "right": right, "region": region, "clipped": clip > CLIP_MAX, "warnings": warnings}


def linear_luma(rgb):
    """Linear light luma of display-encoded RGB read as a 2.4 gamma."""
    return color._dot3(np.clip(rgb, 0, 1) ** 2.4, color.REC709_LUMA)


# Names for the ratio in stops (key + fill : fill is 2:1 at one stop). Convention
# from memory; sources differ, so the name labels and nothing gates on it.
RATIO_NAMES = ((1.0, "flat"), (2.0, "classic"), (3.0, "dramatic"), (float("inf"), "extreme"))


def ratio_name(stops):
    return next(name for top, name in RATIO_NAMES if stops <= top)


def lighting_ratio(sample):
    """The lighting ratio of a skin_sample: the linear luma of the lit side
    over the shadow side, which is (key + fill) : fill because the shadow side
    gets fill only. None when a side has fewer than SIDE_MIN_PIXELS pixels, or
    when the sample is clipped: clipping eats the lit side's lead."""
    if sample["clipped"]:
        return None
    sides = [float(np.median(linear_luma(part))) if len(part) >= SIDE_MIN_PIXELS else None
             for part in (sample["left"], sample["right"])]
    if None in sides or min(sides) <= 0:
        return None
    ratio = max(sides) / min(sides)
    stops = float(np.log2(ratio))
    return {"lit_side": "left" if sides[0] >= sides[1] else "right", "ratio": round(ratio, 2),
            "stops": round(stops, 2), "name": ratio_name(stops)}


def shadow_classes(rgb):
    """Share of the frame (percent of tiles) that is readable, sculpted or
    lost shadow. A tile is shadow when its mean luma is at most
    SHADOW_MAX_IRE; lost when that mean is at most LOST_IRE; otherwise
    readable when its detail (the pixel minus its four neighbours' mean, rms)
    exceeds TEXTURE_IRE, else sculpted: a smooth gradient that still holds tone."""
    ire = color.luma_ire(rgb)
    res = ire[1:-1, 1:-1] - (ire[:-2, 1:-1] + ire[2:, 1:-1] + ire[1:-1, :-2] + ire[1:-1, 2:]) / 4
    core = ire[1:-1, 1:-1]
    h, w = (core.shape[0] // BLOCK) * BLOCK, (core.shape[1] // BLOCK) * BLOCK
    if h == 0 or w == 0:
        return {"readable_pct": 0.0, "sculpted_pct": 0.0, "lost_pct": 0.0, "shadow_pct": 0.0}

    def tiles(a):
        return a[:h, :w].reshape(h // BLOCK, BLOCK, w // BLOCK, BLOCK)

    mean = tiles(core).mean(axis=(1, 3))
    rms = np.sqrt((tiles(res) ** 2).mean(axis=(1, 3)))
    shadow = mean <= SHADOW_MAX_IRE
    lost = shadow & (mean <= LOST_IRE)
    readable = shadow & ~lost & (rms > TEXTURE_IRE)
    sculpted = shadow & ~lost & ~readable
    pct = {k: round(float(v.mean()) * 100, 2) for k, v in
           (("readable_pct", readable), ("sculpted_pct", sculpted), ("lost_pct", lost), ("shadow_pct", shadow))}
    return pct


def highlights(rgb, stride=PIXEL_STRIDE):
    """Clip share (percent at the top code value) and the tail slope: IRE
    gained per percentile point from p90 to p99. About 1 is an even roll-off;
    near 0 means the top of the frame has piled up against the ceiling."""
    y = color.luma_ire(rgb[::stride, ::stride].reshape(-1, 3))
    p90, p99 = np.percentile(y, [90, 99])
    return {"clip_pct": clipping(rgb, stride)["high_pct"], "tail_ire_per_pct": round(float(p99 - p90) / 9, 3)}


def skin_stats(rgb, boxes, min_pixels=200):
    """Skin Lab, chroma and median vectorscope hue over every face box, or
    None when no box yields min_pixels skin pixels. lab is on the 2.4 gamma
    like every number here; L_srgb is the same pixels on rpstills' sRGB curve.
    region is "cheek" when every face was read there; warnings say what not
    to trust. Cheeks take the mean, as rpstills does: two cheeks in side light
    are two tones, and a median lands on one of them. A box takes the median."""
    samples = [skin_sample(rgb, box) for box in boxes]
    if not samples:
        return None
    px = np.concatenate([part for s in samples for part in (s["left"], s["right"])])
    if len(px) < min_pixels:
        return None
    region = "cheek" if all(s["region"] == "cheek" for s in samples) else "box"
    average = np.mean if region == "cheek" else np.median
    lab = average(color.rec709_to_lab(px), axis=0)
    hue = float(np.median(color.vectorscope_angle(px)))
    return {"lab": [round(float(v), 3) for v in lab],
            "chroma": round(float(color.chroma(lab)), 3),
            "hue_deg": round(hue, 2),
            "hue_off_skin_line_deg": round(hue - SKIN_LINE_DEG, 2),
            "pixels": int(len(px)),
            "L_srgb": round(float(average(color.srgb_l_star(px))), 3),
            "region": region,
            "warnings": sorted({w for s in samples for w in s["warnings"]})}


def parse_segment(text):
    """'label=start-end' (seconds) -> (label, start, end)."""
    m = re.match(r"^([^=]+)=([\d.]+)-([\d.]+)$", text.strip())
    if not m:
        raise MeasureError(f"segment '{text}' is not label=start-end in seconds")
    start, end = float(m.group(2)), float(m.group(3))
    if end <= start:
        raise MeasureError(f"segment '{text}' ends before it starts")
    return m.group(1).strip(), start, end


def face_lighting(rgb, boxes):
    """The lighting ratio of each face box that yields one."""
    out = []
    for box in boxes:
        light = lighting_ratio(skin_sample(rgb, box))
        if light:
            out.append(light)
    return out


def mean_classes(per_frame):
    """Per-frame shadow class shares averaged over the frames."""
    return {k: round(float(np.mean([f[k] for f in per_frame])), 2) for k in per_frame[0]}


def pooled_lighting(frames):
    """One lighting reading from every face in every frame: the median ratio
    in stops, the lit side most faces show, and the ratio's name."""
    lights = [l for f in frames for l in f.get("lighting") or []]
    if not lights:
        return None
    stops = float(np.median([l["stops"] for l in lights]))
    sides = [l["lit_side"] for l in lights]
    return {"faces_measured": len(lights), "stops": round(stops, 2), "ratio": round(2 ** stops, 2),
            "lit_side": max(("left", "right"), key=sides.count), "name": ratio_name(stops)}


def camera_match(frames, segments, hero=None):
    """Skin medians per segment label and pairwise CIEDE2000 between labels.
    frames: [{t, skin, luma}]; segments: [(label, start, end)]."""
    per = {}
    for label, start, end in segments:
        labs = [f["skin"]["lab"] for f in frames
                if isinstance(f.get("skin"), dict) and start <= f["t"] <= end]
        p50 = [f["luma"]["p50"] for f in frames if start <= f["t"] <= end]
        per[label] = {"frames_with_skin": len(labs),
                      "skin_lab": [round(float(v), 3) for v in np.median(labs, axis=0)] if labs else None,
                      "luma_p50": round(float(np.median(p50)), 2) if p50 else None}
        if labs:
            per[label]["skin_chroma"] = round(float(color.chroma(np.array(per[label]["skin_lab"]))), 3)
    pairs = []
    labels = [s[0] for s in segments]
    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            la, lb = per[a]["skin_lab"], per[b]["skin_lab"]
            de = float(color.delta_e_2000(np.array(la), np.array(lb))) if la and lb else None
            dl = (abs(per[a]["luma_p50"] - per[b]["luma_p50"])
                  if per[a]["luma_p50"] is not None and per[b]["luma_p50"] is not None else None)
            pairs.append({"a": a, "b": b, "skin_de2000": None if de is None else round(de, 3),
                          "luma_p50_delta_ire": None if dl is None else round(dl, 2)})
    out = {"segments": per, "pairs": pairs}
    if hero and per.get(hero, {}).get("skin_chroma"):
        ref = per[hero]["skin_chroma"]
        out["chroma_vs_hero_pct"] = {k: round((v["skin_chroma"] / ref - 1) * 100, 2)
                                     for k, v in per.items() if v.get("skin_chroma")}
    return out


# ---------------------------------------------------------------------------
# Face boxes: vision.py (macOS Vision, compiled once)
# ---------------------------------------------------------------------------

def _write_png(rgb, path):
    import cv2  # the system python has opencv; imported only when faces are wanted
    bgr = (np.clip(rgb, 0, 1) * 255 + 0.5).astype(np.uint8)[..., ::-1]
    if not cv2.imwrite(path, bgr):
        raise MeasureError(f"could not write {path}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def transfer_of(tags):
    """{tag, read_as, withheld} for a file's colour_transfer tag. withheld
    names the curve when the tag says the display Rec.709 reading is wrong."""
    tag = tags.get("color_transfer") or "untagged"
    return {"tag": tag, "read_as": READ_AS, "withheld": NOT_REC709.get(tag)}


def shadow_compare(master, delivery, samples=5, check_cancel=None):
    """Master against delivery encode: the shadow-class shares of each, read at
    the same fractions of their durations, and the drop in readable shadow in
    percentage points. The QC row for low-key work that compression crushes
    (trial C8): within_limit is True when the drop is at most DELIVERY_LIMIT_PTS."""
    out, trs = {}, {}
    for name, path in (("master", master), ("delivery", delivery)):
        info = probe(path)
        tr = transfer_of(info["tags"])
        if tr["withheld"]:
            return {"transfer": tr, "withheld": f"{name} is tagged {tr['withheld']}: shadow classes are withheld",
                    "readable_drop_pts": None, "within_limit": None}
        vf, _ = decode_filter(info["tags"])
        fracs = [(i + 0.5) / samples for i in range(samples)] if info["duration"] > 0 else [0.0]
        per = []
        for fr in fracs:
            if check_cancel:
                check_cancel()
            per.append(shadow_classes(read_frame(path, fr * info["duration"], info["width"], info["height"], vf)))
        out[name] = mean_classes(per)
        trs[name] = tr
    drop = round(out["master"]["readable_pct"] - out["delivery"]["readable_pct"], 2)
    return {**out, "transfer": trs["master"], "limit_pts": DELIVERY_LIMIT_PTS,
            "readable_drop_pts": drop, "within_limit": drop <= DELIVERY_LIMIT_PTS}


def measure(path, samples=10, segments=(), hero=None, faces=True, check_cancel=None,
            progress=None, delivery=None):
    info = probe(path)
    transfer = transfer_of(info["tags"])
    depth = bit_depth(info["tags"]["pix_fmt"])
    rgb_source = is_rgb_source(info["tags"]["pix_fmt"])
    full_range = info["tags"].get("color_range") == "pc"
    vf, decode_note = decode_filter(info["tags"])
    frames, pooled = [], []
    with tempfile.TemporaryDirectory(prefix="rpresolve-measure-") as tmp:
        stills = []
        times = sample_times(info["duration"], samples)
        for i, t in enumerate(times):
            if check_cancel:
                check_cancel()
            if progress and i:
                progress(i, len(times))
            rgb = read_frame(path, t, info["width"], info["height"], vf)
            pooled.append(rgb[::PIXEL_STRIDE * 2, ::PIXEL_STRIDE * 2])
            frame = {"t": round(t, 3), "luma": luma_stats(rgb), "clipping": clipping(rgb),
                     "legal_8bit": None if rgb_source or full_range else legal_range(path, t, depth),
                     "highlights": highlights(rgb),
                     "shadows": None if transfer["withheld"] else shadow_classes(rgb),
                     "skin": None, "lighting": None}
            if faces:
                still = os.path.join(tmp, f"f{i:03d}.png")
                _write_png(rgb, still)
                stills.append((frame, still, rgb))
            frames.append(frame)
        boxes = face_boxes([s for _, s, _ in stills], landmarks=True) if stills else None
        for frame, still, rgb in stills:
            if boxes is None:
                frame["skin"] = UNAVAILABLE
            else:
                frame["faces"] = len(boxes.get(still, []))
                frame["skin"] = skin_stats(rgb, boxes.get(still, []))
                if not transfer["withheld"]:
                    frame["lighting"] = face_lighting(rgb, boxes.get(still, []))
    all_px = np.concatenate([p.reshape(-1, 3) for p in pooled])
    legal = [f["legal_8bit"] for f in frames if f["legal_8bit"]]
    report = {
        "file": path, "tags": info["tags"], "decode_note": decode_note,
        "frames_sampled": len(frames), "transfer": transfer,
        "luma": luma_stats(all_px.reshape(-1, 1, 3), stride=1),
        "clipping": clipping(all_px.reshape(-1, 1, 3), stride=1),
        "highlights": highlights(all_px.reshape(-1, 1, 3), stride=1),
        "shadows": (f"withheld: tagged {transfer['withheld']}" if transfer["withheld"]
                    else mean_classes([f["shadows"] for f in frames])),
        "legal_8bit": ("not applicable (RGB source)" if rgb_source else
                       "not applicable (full-range source)" if full_range else
                       {"ymin": min(l[0] for l in legal), "ymax": max(l[1] for l in legal),
                        "within_16_235": all(16 <= l[0] and l[1] <= 235 for l in legal)}
                       if legal else None),
        "frames": frames,
    }
    skins = [f["skin"] for f in frames if isinstance(f.get("skin"), dict)]
    if not faces:
        report["skin"] = "not measured (--no-faces)"
    elif any(f.get("skin") == UNAVAILABLE for f in frames):
        report["skin"] = UNAVAILABLE + " (macOS Vision helper could not be built or run)"
    elif skins:
        lab = np.median([s["lab"] for s in skins], axis=0)
        hue = float(np.median([s["hue_deg"] for s in skins]))
        report["skin"] = {"frames_with_skin": len(skins),
                          "lab": [round(float(v), 3) for v in lab],
                          "chroma": round(float(color.chroma(lab)), 3),
                          "hue_deg": round(hue, 2),
                          "hue_off_skin_line_deg": round(hue - SKIN_LINE_DEG, 2),
                          "L_srgb": round(float(np.median([s["L_srgb"] for s in skins])), 3),
                          "warnings": sorted({w for s in skins for w in s["warnings"]})}
    else:
        report["skin"] = "no face with enough skin pixels in the sampled frames"
    if transfer["withheld"]:
        report["lighting"] = f"withheld: tagged {transfer['withheld']}, not display Rec.709"
    elif not faces or report["skin"] == UNAVAILABLE or str(report["skin"]).startswith(UNAVAILABLE):
        report["lighting"] = report["skin"]
    else:
        report["lighting"] = pooled_lighting(frames) or ("no lighting ratio from the sampled frames: too few cheek pixels on a "
                                                       "side, or withheld at clip (see skin warnings)")
    if delivery:
        report["shadow_vs_delivery"] = dict(shadow_compare(path, delivery, check_cancel=check_cancel), file=delivery)
    if segments:
        report["camera_match"] = camera_match(frames, segments, hero)
    return report


def format_summary(report):
    """A short human-readable summary of a measure report."""
    lines = [f"measure: {report['file']}",
             f"  tags: " + ", ".join(f"{k}={v or '?'}" for k, v in report["tags"].items()),
             f"  frames sampled: {report['frames_sampled']}"
             + (f" ({report['decode_note']})" if report.get("decode_note") else ""),
             f"  transfer: {report['transfer']['tag']}, read as {report['transfer']['read_as']}",
             "  luma IRE p1/p5/p50/p95/p99: {p1} / {p5} / {p50} / {p95} / {p99}".format(**report["luma"]),
             "  clipping: {high_pct}% high, {low_pct}% low".format(**report["clipping"]),
             "  highlights: {clip_pct}% at the ceiling, tail slope {tail_ire_per_pct} IRE per percentile (p90 to p99)"
             .format(**report["highlights"])]
    sh = report["shadows"]
    lines.append("  shadow (share of frame): " + (
        "{readable_pct}% readable, {sculpted_pct}% sculpted, {lost_pct}% lost".format(**sh)
        if isinstance(sh, dict) else sh))
    li = report["lighting"]
    lines.append("  lighting ratio: " + (
        f"{li['ratio']}:1 ({li['stops']} stops, {li['name']}), {li['lit_side']} side lit, "
        f"{li['faces_measured']} face reading(s); (key + fill) : fill" if isinstance(li, dict) else li))
    cmp = report.get("shadow_vs_delivery")
    if cmp:
        lines.append("  readable shadow, master vs delivery: " + (
            cmp["withheld"] if cmp.get("withheld") else
            f"{cmp['master']['readable_pct']}% vs {cmp['delivery']['readable_pct']}% "
            f"(drop {cmp['readable_drop_pts']} pts, limit {cmp['limit_pts']}: "
            f"{'within' if cmp['within_limit'] else 'OVER'})"))
    legal = report.get("legal_8bit")
    if isinstance(legal, dict):
        legal_text = (f"{legal['ymin']:.1f}..{legal['ymax']:.1f}, "
                      f"{'within' if legal['within_16_235'] else 'OUTSIDE'} 16..235")
    else:
        legal_text = legal or UNAVAILABLE
    lines.append("  legal range (8-bit Y): " + legal_text)
    skin = report.get("skin")
    if isinstance(skin, dict):
        lines.append(f"  skin: {skin['frames_with_skin']} frame(s); chroma {skin['chroma']}; "
                     f"hue {skin['hue_deg']} deg ({skin['hue_off_skin_line_deg']:+} vs the 123 deg line)")
        lines += [f"  WARNING: skin in some frames: {w}" for w in skin["warnings"]]
    else:
        lines.append(f"  skin: {skin}")
    match = report.get("camera_match")
    if match:
        for p in match["pairs"]:
            lines.append(f"  {p['a']} vs {p['b']}: skin dE2000 {p['skin_de2000']}, "
                         f"luma p50 delta {p['luma_p50_delta_ire']} IRE")
        for k, v in (match.get("chroma_vs_hero_pct") or {}).items():
            lines.append(f"  {k} skin chroma vs hero: {v:+}%")
    return "\n".join(lines) + "\n"
