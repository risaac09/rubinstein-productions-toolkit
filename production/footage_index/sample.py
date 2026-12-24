"""Per-clip pass: metadata from rpresolve.detect, keyframe thumbnails (log footage shown
through a colour-space transform to Rec.709), a motion cue and face counts. Read-only on the footage."""
import datetime
import json
import math
import os
import re
import subprocess
import tempfile
import threading

import numpy as np
from PIL import Image

from . import config
from rpresolve import detect, vision

TOOLKIT = config.PRODUCTION
THUMBS = config.get("thumbs")
CST_DIR = os.path.join(config.get("cache_dir"), "cst")  # lutlab refuses to write LUTs inside a git tree
LUTLAB_PY = config.get("tools_python")
BRAW2PPM = os.path.join(TOOLKIT, "lutlab/braw/braw2ppm")
STEP_S, MIN_N, MAX_N = 4.0, 3, 40
_CST_LOCK = threading.Lock()
# detect profile -> lutlab cst space; anything else is shown as decoded
LOG_SPACES = {"V-Log": "vlog", "Film Gen 5": "bmdfilm5", "LogC3": "logc3", "LogC4": "logc4"}  # substring of detect's profile


# A capture time written in a file name, where a camera writes one. Both forms were read beside their own container
# times on real files: an action camera's DJI_YYYYMMDDHHMMSS_nnnn (the name led the container by one second), and a
# cinema camera's roll_MMDDHHMM_clip (gate.TAKE_ID's second form; no year, no seconds; the container's time fell in the
# name's minute). Both are the camera's wall clock with no zone: on those files the container sat a whole number of hours
# away. The P1234567 and IMG_1234 forms of gate.TAKE_ID are counters and carry no time.
NAME_FULL = re.compile(r"DJI_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})_")
NAME_NO_YEAR = re.compile(r"A\d{3}_(\d{2})(\d{2})(\d{2})(\d{2})_C\d{3}", re.I)
EPOCH_MIN = 946684800   # 2000-01-01: a container time before it is a camera clock that was never set


def name_time(name, mtime=None):
    """Seconds since the epoch from a time in a file name, read as UTC (the name carries no zone), or None: digits that
    are no date or no time of day give None. A name with no year takes, of the year of the file's mtime, the one before
    and the one after, the year that puts the take nearest the mtime (a December take copied in January; a take in the
    first hours of 1 January on a clock ahead of UTC); with no mtime it gives None."""
    def at(*fields):  # a datetime refuses day 32, hour 25 and 29 February of a common year; calendar.timegm does not
        try:
            return datetime.datetime(*fields, tzinfo=datetime.timezone.utc).timestamp()
        except (ValueError, OverflowError):
            return None
    if m := NAME_FULL.search(name):
        return at(*map(int, m.groups()))
    if (m := NAME_NO_YEAR.search(name)) and mtime:
        year = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).year
        ts = [t for y in (year - 1, year, year + 1) if (t := at(y, *map(int, m.groups()))) is not None]
        return min(ts, key=lambda t: abs(t - mtime)) if ts else None
    return None


def _creation_stamps(path):
    """The creation_time tags ffprobe reads from a file, the format's first, then each stream's: [] when it read the
    file and found none, None when it failed, timed out or is not installed."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time:stream_tags=creation_time",
                            "-of", "json", "file:" + path], capture_output=True, text=True, timeout=120)
        if r.returncode:
            return None
        d = json.loads(r.stdout)
        return [s for tags in [d.get("format") or {}, *(d.get("streams") or [])] if (s := (tags.get("tags") or {}).get("creation_time"))]
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def capture_time(path):
    """(seconds since the epoch, "container" | "name") for when a take started, as its camera recorded it; (None, None)
    when neither the container nor the file name says, and when ffprobe could not read the file at all: a name's time is
    then not taken, since it would sit hours from the container times of the take's siblings and a later capture-times run
    (which reads only clips that have none) would never correct it. Read-only."""
    # creation_time in the format tags, then in the first stream that has one. Checked with ffprobe on six files from four
    # cameras (an action camera's MP4, three MOV files from mirrorless bodies, a cinema camera's raw file and its in-camera
    # proxy): all six carry the tag in the format tags and again in every stream, with one value; on none is it the file's
    # mtime (their copies were days later). On the action camera and the cinema camera it is the START of the take: it
    # sits within a second of the time in the file name and, on the cinema camera, on the seconds of the time-of-day
    # timecode. On the mirrorless files nothing else in the file says start or end, so that is not verified there. ffprobe
    # reads the raw file's container although ffmpeg cannot decode its picture, so a raw file falls to its name only when
    # its container has no tag. The stream tag never differed from the format tag; it is read for a container that has only that.
    # shortcut: a name's time is the camera's wall clock and a container's is UTC, so two cameras read from different
    # sources can sit hours apart; store the camera's zone when a shoot mixes the two (captured_from says which was read)
    stamps = _creation_stamps(path)
    if stamps is None:
        return None, None
    try:
        if stamps:
            t = datetime.datetime.fromisoformat(stamps[0].replace("Z", "+00:00"))
            t = (t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)).timestamp()
            if t >= EPOCH_MIN:
                return float(t), "container"
    except ValueError:  # a tag that is no time: the name, as for a clock that was never set
        pass
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    t = name_time(os.path.basename(path), mtime)
    return (t, "name") if t is not None else (None, None)


def sample_times(duration):
    """(t, t_in, t_out) keyframes every ~4 s, at least 3 and at most 40 per clip."""
    if not duration or duration <= 0:
        return [(0.0, 0.0, 0.0)]
    n = max(MIN_N, min(MAX_N, math.ceil(duration / STEP_S)))
    seg = duration / n
    return [(round(seg * (i + 0.5), 3), round(seg * i, 3), round(seg * (i + 1), 3)) for i in range(n)]


def cst_chain(space):
    """lut3d filter string, log -> DaVinci Intermediate -> Rec.709, built once with lutlab cst."""
    if not space:
        return ""
    os.makedirs(CST_DIR, exist_ok=True)
    cubes = []
    for a, b in ((space, "di"), ("di", "r709")):
        path = os.path.join(CST_DIR, f"{a}-to-{b}-33.cube")
        with _CST_LOCK:  # six lanes ask at once; lutlab refuses to overwrite
            if not os.path.exists(path):
                subprocess.run([LUTLAB_PY, "-m", "lutlab", "cst", "--from", a, "--to", b, "--size", "33", "--out", CST_DIR],
                               cwd=TOOLKIT, check=True, capture_output=True)
        cubes.append(f"lut3d=file='{path}'")
    return ",".join(cubes) + ","


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height,avg_frame_rate:format=duration", "-of", "default=nw=1",
                          "file:" + path], capture_output=True, text=True, timeout=120).stdout
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    num, _, den = kv.get("avg_frame_rate", "0/1").partition("/")
    fps = float(num) / float(den) if den and float(den) else None
    dur = float(kv["duration"]) if kv.get("duration", "N/A") != "N/A" else None
    return {"codec": kv.get("codec_name"), "width": int(kv.get("width") or 0) or None,
            "height": int(kv.get("height") or 0) or None, "fps": fps, "duration": dur}


def desqueeze_factor(path):
    """Anamorphic factor above 1 for a clip, else None. The one place the answer comes from (the toolkit's squeeze record,
    then the file's own tag); swap this body when the source moves."""
    try:
        try:
            f = _card_answer(path)
        except Exception:  # not in a card, or a record the toolkit rejects: the plain squeeze answer
            f = None
        if f is None:
            from rpresolve import squeeze
            f, _where = squeeze.answer(path)
    except Exception:  # no toolkit (CI), no ffprobe, an unreadable file: shown as decoded
        return None
    return f if f and f > 1 else None


_CARDS = {}


def _card_answer(path):
    """The card record's squeeze for this file (answers.squeeze, else a BRAW file's own tag), or None when no record covers it."""
    from rpresolve import card
    root = card.find(path)  # CardError when the file is in no card
    if root not in _CARDS:  # one load per card: it reads SHA256SUMS
        _CARDS[root] = card.load(root)
    c = _CARDS[root]
    rel = os.path.relpath(path, root)
    clip = next((x for x in c["clips"] if x["relpath"] == rel), None)
    return card.squeeze_answer(c, clip)[0] if clip else None


def _ffmpeg_frame(hw, path, t, out, vf, timeout):
    """(ok, reason). VideoToolbox fails on some 4K long-GOP h264 and stalls on large HEVC and ProRes RAW."""
    cmd = ["ffmpeg", "-v", "error", "-y", *(["-hwaccel", "videotoolbox"] if hw else []), "-ss", f"{t:.3f}", "-i", "file:" + path,
           "-frames:v", "1", "-vf", vf, "-q:v", "3", out]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"ffmpeg timed out after {timeout}s ({'videotoolbox' if hw else 'software'})"
    if r.returncode == 0 and os.path.exists(out):
        return True, ""
    lines = [l for l in r.stderr.decode(errors="replace").splitlines() if l.strip()]
    return False, (lines[-1] if lines else f"ffmpeg exit {r.returncode}")[:200]


def grab(path, t, out, vf, braw_fps=None, why=None, state=None):
    """One frame at t written to out (JPEG). BRAW goes through braw2ppm (ffmpeg cannot decode it). Anything else tries
    VideoToolbox for 60 s, then software; why (a list) collects the reason when both fail. state (a dict) remembers
    that hardware failed on this clip, so its later keyframes go straight to software."""
    if path.lower().endswith(".braw"):
        with tempfile.TemporaryDirectory() as tmp:
            ppm = os.path.join(tmp, "f.ppm")
            subprocess.run([BRAW2PPM, path, str(int(t * (braw_fps or 24))), ppm], capture_output=True, timeout=120)
            if not os.path.exists(ppm):
                if why is not None:
                    why.append("braw2ppm wrote no frame")
                return False
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ppm, "-frames:v", "1", "-vf", vf, "-q:v", "3", out],
                               capture_output=True, timeout=120)
        return r.returncode == 0 and os.path.exists(out)
    ok, reason = _ffmpeg_frame(True, path, t, out, vf, 60) if not (state and state.get("sw")) else (False, "")
    if not ok:
        ok, reason = _ffmpeg_frame(False, path, t, out, vf, 300)
        if ok and state is not None:
            state["sw"] = True
    if not ok and why is not None:
        why.append(reason)
    return ok


def small_grey(img_path):
    return np.asarray(Image.open(img_path).convert("L").resize((160, 90)), np.float32) / 255.0


def braw_size(path):
    """(width, height) of a BRAW file from braw2ppm's header line, or (None, None); the index stores none for BRAW."""
    try:
        err = subprocess.run([BRAW2PPM, path, "0", "1", "/dev/null"], capture_output=True, text=True, timeout=120).stderr
        w, h = next(l for l in err.splitlines() if l.startswith("header ")).split()[1].split("x")
        return int(w), int(h)
    except (OSError, subprocess.SubprocessError, StopIteration, ValueError):
        return None, None


def file_tag_factor(path):
    """The squeeze a BRAW file states for itself (above 1), else None."""
    try:
        from rpresolve import squeeze
        f = squeeze.file_tag(path)
    except Exception:
        return None
    return f if f and f > 1 else None


def vf_for(path, profile, factor):
    """The thumbnail filter: log to Rec.709, then stretch width by the squeeze factor (above 1), then 384 px wide."""
    space = next((v for k, v in LOG_SPACES.items() if k in (profile or "")), None) or \
        ("bmdfilm5" if path.lower().endswith(".braw") else None)
    return cst_chain(space) + (f"scale=trunc(iw*{factor}/2)*2:ih," if factor and factor > 1 else "") + "scale=384:-2"


def redraw(path, shots, profile, fps, factor):
    """Redraw each shot's thumbnail in place (same file, same keyframe) as the squeeze factor says; returns the shot ids drawn.
    shots: [(id, t, thumb)]. A frame that cannot be drawn keeps its old thumbnail."""
    vf, state, done = vf_for(path, profile, factor), {}, []
    for sid, t, thumb in shots:
        tmp = thumb + ".new.jpg"
        try:
            if grab(path, t, tmp, vf, fps, None, state):
                os.replace(tmp, thumb)
                done.append(sid)
        finally:  # a failed or interrupted grab leaves no stray .new.jpg
            if os.path.exists(tmp):
                os.remove(tmp)
    return done


def process(root, relpath, cid):
    """Everything for one clip, no db access: returns (meta, shots) or raises."""
    path = os.path.join(root, relpath)
    rows, _missing = detect.detect_paths([path])
    d = rows[0] if rows else {}
    meta = probe(path) if not path.lower().endswith(".braw") else {"codec": "braw", "width": None, "height": None,
                                                                   "fps": None, "duration": None}
    profile = d.get("profile") or ""
    vf = vf_for(path, profile, desqueeze_factor(path))  # stretch width by the factor first, so thumbnails and embeddings see the picture as shot
    if meta["duration"] is None and path.lower().endswith(".braw"):
        info = subprocess.run([BRAW2PPM, path, "0", "1", "/dev/null"], capture_output=True, text=True).stderr
        for line in info.splitlines():  # "rate <fps> ... frames <n> ..."
            parts = line.split()
            if parts[:1] == ["rate"] and "frames" in parts:
                meta["fps"] = float(parts[1])
                meta["duration"] = int(parts[parts.index("frames") + 1]) / meta["fps"]
    folder = os.path.join(THUMBS, str(cid))
    os.makedirs(folder, exist_ok=True)
    shots, why, state = [], [], {}
    for t, t_in, t_out in sample_times(meta["duration"]):
        thumb = os.path.join(folder, f"{t:09.3f}.jpg")
        if not grab(path, t, thumb, vf, meta["fps"], why, state):
            with open(path, "rb") as f:  # raises when the file went away (a dropped share, a moved folder): an error, not a bad clip
                f.read(1)
            if not shots and len(why) >= 3:  # three keyframes in a row fail both routes: not worth the other 37
                break
            continue
        motion = None
        nxt = os.path.join(folder, f".{t:09.3f}-next.jpg")
        if meta["duration"] and t + 0.5 < meta["duration"] and grab(path, t + 0.5, nxt, vf, meta["fps"], None, state):
            motion = float(np.abs(small_grey(thumb) - small_grey(nxt)).mean())
            os.remove(nxt)
        luma = float(np.asarray(Image.open(thumb).convert("L"), np.float32).mean() / 255.0)
        shots.append({"t": t, "t_in": t_in, "t_out": t_out, "thumb": thumb, "motion": motion, "luma": luma})
    if shots and meta["duration"] is None and meta["codec"] in (None, "braw"):  # a frame decodes, so the file was away while it was probed
        raise OSError("the probe read nothing from a clip that decodes")
    boxes = vision.face_boxes([s["thumb"] for s in shots]) if shots else {}
    for s in shots:
        b = (boxes or {}).get(s["thumb"])
        s["faces"] = None if b is None else len(b)
        s["face_max"] = max((x["w"] * x["h"] for x in b), default=0.0) if b else (None if b is None else 0.0)
    clip_meta = {"camera": d.get("camera"), "profile": profile or None, "color_space": d.get("input_color_space"),
                 **meta, **dict(zip(("captured_at", "captured_from"), capture_time(path)))}
    if not shots:  # both decode routes failed at every keyframe: the caller names it undecodable, with the last reason
        clip_meta["undecodable"] = why[-1] if why else "no frames"
    return clip_meta, shots
