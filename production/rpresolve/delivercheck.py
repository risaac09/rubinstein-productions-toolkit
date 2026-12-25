"""
rpresolve.delivercheck: check a rendered deliverable against its
destination, and fix its loudness. Offline: ffprobe and ffmpeg only, never
Resolve. Stdlib only.

check() reports every rule as PASS, FAIL, SKIP or WARN with what it found and
what it expected:
    name          the file name follows the naming rule for the destination
    folder        the file sits in its destination's subfolder; FAIL when it
                  sits in another destination's, SKIP when in neither
    container     .mp4 or .mov, and the brand ffprobe reads agrees
    video_codec   codec (and profile, where the destination fixes one)
    size          width x height (a "timeline" size needs --size to assert)
    fps           an exact rational; a standard rate, and --fps when given
    fps_floor     WARN under the destination's min_fps, SKIP with none; never FAIL
    fps_constant  average and nominal frame rate agree (no VFR)
    pix_fmt       chroma family and bit depth, where the destination fixes them
    video_bitrate expect.min_video_kbps (YouTube's lowest recommended upload
                  rate; min_video_kbps_hfr instead above 30 fps): WARN under, never FAIL; SKIP with none, still showing
                  the bit rate ffprobe read
    video_bitrate_max, file_size, duration
                  the platform ceilings a destination's expect block states
                  (max_video_kbps, max_file_mb, max_duration_s): WARN over,
                  SKIP with none; never FAIL, since each is the platform's
                  limit for one upload route (platform-specs.md)
    safe_zone     caption and super boxes (boxes=, from captionlint or
                  overlay-check) inside rpresolve.safezone's margins; SKIP
                  with no boxes
    color_*       primaries, transfer and matrix tags against the config;
                  an expected value of null is only reported. color_range:
                  limited ("tv") by default; a yuvj* pix_fmt counts as full
                  range, an unflagged YUV stream as limited
    log_flat      for a destination that expects bt709 primaries: FAIL when 5 sampled
                  frames never get near black or white, the look of a log picture
                  rendered with bt709 tags (resolve-traps T30). Heuristic.
    audio_*       codec, channels, sample rate, bit depth for LPCM
    captions      sidecar: <stem>.srt beside the file parses, has cues,
                  runs in time order, and every cue starts at or after 0
                  and ends by the video's duration plus CAPTION_END_SLACK_S
                  (an .srt timed from the timeline's 01:00:00:00 runs an
                  hour late); with no .srt but Resolve's <stem>_<track>.ttml
                  beside it, the note says to run deliver-captions.
                  burn-in or none: no caption file for the stem beside it
                  (deliver.caption_files: .srt, .vtt, .scc, .ttml, .xml,
                  any case, dangling links too) and no subtitle stream
                  (burnt-in text is not read from pixels)
    loudness      ffmpeg ebur128 with peak=true: integrated LUFS within the
                  tolerance; SKIP when the destination has no target
    true_peak     the same read: true peak at or under the destination's
                  maximum, TRUE_PEAK_DEFAULT_DBTP (-1.5) when it names none. Runs
                  for every destination whenever loudness is read, a
                  client_master included (its loudness stays unasserted)
    clipping      runs whenever loudness is read: FAIL when the first audio
                  stream holds a run of CLIP_RUN or more identical samples at
                  CLIP_LEVEL of full scale or above (a flat top). Counted on the
                  decoded float samples, so a lossy file's overshoot, which the
                  decoder does not flatten, is the true_peak row's to catch
    tail          opt-in (the destination's tail_fade true, or expect_fade): the
                  level of the 100 ms ending at the last video frame against the
                  window from 3 s to 1.5 s before that frame (not the file's end:
                  the container's audio runs past the picture by codec padding;
                  the end is the video stream's start plus duration, else the
                  last video packet's end, which an .mkv needs);
                  FAIL unless the tail is at least TAIL_DROP_DB lower, with both
                  levels in the row, or when the sound stops before the picture
                  ends and those 100 ms hold none. SKIP with a note when there is
                  no audio, loudness reading is off or the file is under 4 s. No
                  row at all when the destination does not ask for it; the
                  report then says the tail was not asserted (result key
                  tail_asserted), so a reader knows the ending was not checked

approval_row() is opt-in (cmd_deliver_check --review-log): a WARN-only row from
the review log's approve or go line. It is not part of check(), so qc never
shows it.

fix_loudness() is a two-pass loudnorm (measure, then linear with the
measured values) that copies the video stream untouched and writes
<stem>.loudfix<ext> beside the original; it never overwrites anything.
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction

from . import deliver, safezone

FFMPEG = os.environ.get("RPRESOLVE_FFMPEG", "/opt/homebrew/bin/ffmpeg")
FFPROBE = os.environ.get("RPRESOLVE_FFPROBE", "/opt/homebrew/bin/ffprobe")
PROBE_TIMEOUT_S = 120
# Loudness reads the whole file; a long render on a share takes a while.
READ_TIMEOUT_S = 3600

PASS, FAIL, SKIP, WARN = "PASS", "FAIL", "SKIP", "WARN"
# How long after the video's last frame a caption cue may still end.
CAPTION_END_SLACK_S = 0.5
# Timeline rates as written in Resolve, as exact rationals.
NTSC = {"23.976": "24000/1001", "23.98": "24000/1001", "29.97": "30000/1001",
        "47.952": "48000/1001", "59.94": "60000/1001", "119.88": "120000/1001"}
PCM = {16: ("pcm_s16le", "pcm_s16be"), 24: ("pcm_s24le", "pcm_s24be"),
       32: ("pcm_s32le", "pcm_s32be")}
CAPTION_TAGS = {"c608", "c708", "tx3g", "wvtt", "stpp"}
# The tail row: the TAIL_S seconds ending at the last video frame against the window from
# TAIL_REF_FAR to TAIL_REF_NEAR seconds before it. A music bed baked with a one second fade (musicbed.py) drops far
# more than TAIL_DROP_DB; a file that ends on a hard cut does not drop at all.
TAIL_S = 0.1
TAIL_REF_FAR, TAIL_REF_NEAR = 3.0, 1.5
TAIL_DROP_DB = 12.0
TAIL_MIN_S = 4.0
# The true_peak row's ceiling for a destination that names none (config.py's default too).
TRUE_PEAK_DEFAULT_DBTP = -1.5
# The clipping row: CLIP_RUN or more consecutive identical samples at CLIP_LEVEL of full scale
# or above. A clipped signal repeats its ceiling value exactly; a clean sine never does
# (neighbours at the crest differ by far more than a bit, down to about 30 Hz at 24 bit),
# so a full-scale sine passes and a flat-topped one fails. Two repeats can occur by chance
# at a crest, three do not. shortcut: a clean sine below about 30 Hz at 16 bit can repeat
# a value three times at the crest; upgrade to a slope test if such material appears.
CLIP_LEVEL = 0.999
CLIP_RUN = 3
CLIP_CHUNK_FRAMES = 1 << 18
# The log_flat row: luma extremes (signalstats YMIN, YMAX) on LOG_FRAMES frames spread over the
# file, as a fraction of the nominal black-to-white span. A graded Rec.709 picture reaches
# black (about 0.04 on the files measured) and bright whites (0.8 and over). A log picture
# rendered unconverted keeps its blacks near 0.15 to 0.22 and tops out near 0.85.
LOG_FRAMES = 5
LOG_FLOOR, LOG_CEIL = 0.10, 0.92
# A transfer tag that names a log, HLG or PQ picture on purpose; a flat look is then expected.
FLAT_TRANSFERS = {"smpte2084", "arib-std-b67", "log", "log_sqrt", "smpte428"}


class ToolMissing(RuntimeError):
    """ffprobe or ffmpeg is not where this module expects it."""


class CheckError(RuntimeError):
    """The file could not be read, or a fix could not be made."""


def check_tools(ffmpeg=True):
    """Raise ToolMissing unless ffprobe (and ffmpeg when needed) run."""
    need = [("ffprobe", FFPROBE)] + ([("ffmpeg", FFMPEG)] if ffmpeg else [])
    missing = [f"{name} not found at {path} (brew install ffmpeg, or set "
               f"RPRESOLVE_{name.upper()})" for name, path in need
               if not (os.path.isfile(path) and os.access(path, os.X_OK))]
    if missing:
        raise ToolMissing("; ".join(missing))


def _run(cmd, timeout):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckError(f"{os.path.basename(cmd[0])} timed out after {timeout}s")


def _src(path):
    return "file:" + os.path.abspath(path)


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------

def probe(path):
    """ffprobe's streams and format for path. Raises CheckError."""
    proc = _run([FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json",
                 _src(path)], PROBE_TIMEOUT_S)
    if proc.returncode != 0:
        raise CheckError(f"ffprobe could not read {path}: {proc.stderr.strip()[-300:]}")
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError as e:
        raise CheckError(f"ffprobe returned unreadable JSON for {path}: {e}")


def parse_ebur128(text):
    """{integrated_lufs, true_peak_dbtp, lra_lu} from ebur128's summary.
    Raises CheckError when there is no summary."""
    i = text.rfind("Summary:")
    if i < 0:
        raise CheckError("ffmpeg printed no ebur128 summary: " + text.strip()[-300:])
    body = text[i:]

    def grab(section, label):
        m = re.search(section + r":.*?" + label + r":\s*(-?(?:inf|\d+(?:\.\d+)?))", body, re.S)
        return float(m.group(1)) if m else None
    return {"integrated_lufs": grab("Integrated loudness", "I"),
            "true_peak_dbtp": grab("True peak", "Peak"),
            "lra_lu": grab("Loudness range", "LRA")}


def measure_loudness(path, stream=0):
    """Integrated loudness, true peak and range of an audio stream."""
    proc = _run([FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", _src(path),
                 "-map", f"0:a:{stream}", "-af", "ebur128=peak=true:framelog=quiet",
                 "-f", "null", "-"], READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise CheckError(f"ffmpeg could not measure loudness in {path}: "
                         f"{proc.stderr.strip()[-300:]}")
    return parse_ebur128(proc.stderr)


def flat_runs(chunks, sample_rate):
    """Count the flat tops in float sample chunks (arrays of shape (frames, channels)):
    runs of CLIP_RUN or more identical samples whose magnitude is CLIP_LEVEL or more, per
    channel, runs carried across chunk edges. Returns {runs, samples, first_s, longest}
    (first_s the time of the first run's first sample, None without one)."""
    import numpy as np
    out = {"runs": 0, "samples": 0, "first_s": None, "longest": 0}
    carry = {}      # channel -> [value, length, global start frame] of the open run
    base = 0

    def close(val, length, start):
        if length >= CLIP_RUN and abs(val) >= CLIP_LEVEL:
            out["runs"] += 1
            out["samples"] += length
            out["longest"] = max(out["longest"], length)
            t = start / sample_rate
            out["first_s"] = t if out["first_s"] is None else min(out["first_s"], t)

    for a in chunks:
        for c in range(a.shape[1]):
            x = a[:, c]
            if not len(x):
                continue
            starts = np.concatenate(([0], np.flatnonzero(x[1:] != x[:-1]) + 1))
            lens = np.diff(np.concatenate((starts, [len(x)])))
            runs = [[float(x[i]), int(n), base + int(i)] for i, n in zip(starts, lens)]
            if c in carry and carry[c][0] == runs[0][0]:
                runs[0] = [runs[0][0], runs[0][1] + carry[c][1], carry[c][2]]
            elif c in carry:
                close(*carry[c])
            for r in runs[:-1]:
                close(*r)
            carry[c] = runs[-1]
        base += a.shape[0]
    for r in carry.values():
        close(*r)
    return out


def measure_clipping(path, channels, sample_rate, stream=0):
    """flat_runs of an audio stream, decoded to float by ffmpeg and read in chunks."""
    import numpy as np
    channels = max(int(channels or 0), 1)
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", _src(path),
           "-map", f"0:a:{stream}", "-f", "f32le", "-acodec", "pcm_f32le", "-"]
    step = CLIP_CHUNK_FRAMES * channels * 4

    def chunks(proc):
        pending = b""
        while True:
            buf = proc.stdout.read(step)
            if not buf:
                break
            pending += buf
            n = len(pending) // (channels * 4) * (channels * 4)
            if n:
                yield np.frombuffer(pending[:n], dtype="<f4").reshape(-1, channels)
                pending = pending[n:]
    errfile = tempfile.TemporaryFile()  # a pipe could fill and stall ffmpeg while stdout is read
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errfile)
    try:
        out = flat_runs(chunks(proc), sample_rate)
        proc.wait(timeout=READ_TIMEOUT_S)
        errfile.seek(0)
        err = errfile.read().decode("utf-8", "replace")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
        errfile.close()
    if proc.returncode != 0:
        raise CheckError(f"ffmpeg could not decode {os.path.basename(path)} for the clipping "
                         f"read: {err.strip()[-300:]}")
    return out


def window_level(path, from_end, length, stream=0, end=None):
    """Mean level in dB (ffmpeg volumedetect) of an audio stream over `length` seconds
    starting `from_end` seconds before `end`; None when ffmpeg ran and the window holds no
    audio. end: a time in seconds from the start of the container (the picture's last frame),
    or None for the end of the file, where -sseof counts back from the longest stream and
    so includes the audio's codec padding after the picture. Raises CheckError when ffmpeg
    fails."""
    seek = ["-sseof", f"-{from_end:g}"] if end is None else ["-ss", f"{max(end - from_end, 0):.3f}"]
    proc = _run([FFMPEG, "-hide_banner", "-nostats", "-nostdin", *seek,
                 "-t", f"{length:g}", "-i", _src(path), "-map", f"0:a:{stream}",
                 "-af", "volumedetect", "-f", "null", "-"], READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise CheckError(f"ffmpeg could not read the level of {os.path.basename(path)} "
                         f"{from_end:g} s from its end: {proc.stderr.strip()[-300:]}")
    m = re.search(r"mean_volume:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*dB", proc.stderr)
    return float(m.group(1)) if m else None


def luma_extremes(path, seconds, frames=LOG_FRAMES):
    """(lowest YMIN, highest YMAX) of the first video stream over `frames` frames spread across
    the file (ffmpeg signalstats), in the stream's own code values. seconds: the duration, or
    None to read one frame at the start. Raises CheckError when ffmpeg fails or reads nothing."""
    times = ([0.0] if not seconds else [seconds * (i + 0.5) / frames for i in range(frames)])
    lows, highs = [], []
    for t in times:
        proc = _run([FFMPEG, "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", _src(path),
                     "-map", "0:v:0", "-frames:v", "1", "-vf", "signalstats,metadata=print:file=-",
                     "-f", "null", "-"], READ_TIMEOUT_S)
        if proc.returncode != 0:
            raise CheckError(f"ffmpeg could not read a frame of {os.path.basename(path)}: "
                             f"{proc.stderr.strip()[-300:]}")
        lows += [int(v) for v in re.findall(r"signalstats\.YMIN=(\d+)", proc.stdout)]
        highs += [int(v) for v in re.findall(r"signalstats\.YMAX=(\d+)", proc.stdout)]
    if not lows or not highs:
        raise CheckError(f"ffmpeg read no luma from {os.path.basename(path)}")
    return min(lows), max(highs)


def log_flat_row(path, video, seconds):
    """The log_flat row: a log picture rendered without a conversion to Rec.709 carries the
    bt709 tags of the project it came from, and no tag read shows it (resolve-traps T30). FAIL
    when, across the sampled frames, no pixel gets near black (lowest YMIN above LOG_FLOOR of
    the span) and none gets near white (highest YMAX under LOG_CEIL). SKIP for a picture whose
    transfer tag names log, HLG or PQ, for non-YUV, and when the range cannot be told.
    shortcut: a look that is flat on purpose (haze, a held grey card) also fails; it reads five
    frames, so a log picture with one clipped highlight or black frame in them passes."""
    transfer = video.get("color_transfer")
    chroma, bits = pix_fmt_family(video.get("pix_fmt"))
    rng, _ = color_range(video)
    expected = (f"lowest black at or under {LOG_FLOOR:.2f}, or highest white at or over "
                f"{LOG_CEIL:.2f}, of the span")
    if transfer in FLAT_TRANSFERS:
        return _row("log_flat", None, f"transfer {transfer}", expected,
                    "a log, HLG or PQ transfer tag: a flat picture is expected")
    if chroma is None or rng is None:
        return _row("log_flat", None, "not read", expected, "not YUV, or range unknown")
    lo, hi = luma_extremes(path, seconds)
    black, white = ((0, (1 << bits) - 1) if rng == "pc"
                    else (16 << (bits - 8), 235 << (bits - 8)))
    f_lo, f_hi = (lo - black) / (white - black), (hi - black) / (white - black)
    flat = f_lo > LOG_FLOOR and f_hi < LOG_CEIL
    return _row("log_flat", not flat, f"lowest black {f_lo:.2f}, highest white {f_hi:.2f}",
                expected, "looks like a log picture rendered without a conversion to Rec.709"
                if flat else None)


def video_hash(path):
    """sha256 of the first video stream's packets (ffmpeg's hash muxer; streamhash lost its SHA256= line in 9.1):
    equal hashes mean the video stream is bit-identical."""
    proc = _run([FFMPEG, "-v", "error", "-nostdin", "-i", _src(path), "-map", "0:v:0",
                 "-c", "copy", "-f", "hash", "-hash", "sha256", "-"], READ_TIMEOUT_S)
    if proc.returncode != 0 or "SHA256=" not in proc.stdout:
        raise CheckError(f"ffmpeg could not hash the video of {path}: "
                         f"{proc.stderr.strip()[-300:]}")
    return proc.stdout.strip().split("SHA256=")[-1]


# ---------------------------------------------------------------------------
# Small parsers
# ---------------------------------------------------------------------------

def rate(text):
    """'24000/1001' -> Fraction, or None for 0/0 and the unreadable."""
    try:
        f = Fraction(str(text))
    except (ValueError, ZeroDivisionError):
        return None
    return f if f > 0 else None


def parse_fps(value):
    """A frame rate as given by a person ('23.976', '29.97', '25',
    '24000/1001') -> exact Fraction. Raises ValueError."""
    s = str(value).strip()
    s = NTSC.get(s, s)
    f = rate(s)
    if f is None:
        raise ValueError(f"cannot read {value!r} as a frame rate")
    return f


def fmt_rate(f):
    return "?" if f is None else (f"{f.numerator}/{f.denominator}" if f.denominator != 1
                                  else str(f.numerator)) + f" ({float(f):.3f} fps)"


def _num(value):
    """value as a float, or None when ffprobe gave N/A or nothing."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _video_stream(info):
    for s in info.get("streams") or []:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            return s
    return None


def video_start(info):
    """The first video stream's start_time in seconds (0 when ffprobe gives none)."""
    return _num((_video_stream(info) or {}).get("start_time")) or 0.0


def video_offset(info):
    """Seconds from the container's start (the format's start_time, the earliest stream's) to
    the first video stream's start: what ffmpeg's input -ss does not count."""
    return video_start(info) - (_num((info.get("format") or {}).get("start_time")) or 0.0)


def last_frame_end(path, info):
    """The end of the last video frame in seconds on the file's own clock (last packet's
    pts_time + duration_time, else + one frame at avg_frame_rate), or None when ffprobe reads
    no packet. Reads only the last 3 s of packets (-read_intervals), so it is cheap on a long
    file. Raises CheckError when ffprobe fails."""
    fmt = info.get("format") or {}
    total = _num(fmt.get("duration"))
    # shortcut: a file whose format duration is unknown is read from the start, slow when long
    seek = f"{max((_num(fmt.get('start_time')) or 0.0) + total - 3.0, 0):.3f}%" if total else "0%"
    proc = _run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "packet=pts_time,duration_time", "-read_intervals", seek, "-of", "csv=p=0",
                 _src(path)], READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise CheckError(f"ffprobe could not read the packets of {os.path.basename(path)}: "
                         f"{proc.stderr.strip()[-300:]}")
    fps = rate((_video_stream(info) or {}).get("avg_frame_rate"))
    end = None
    for line in proc.stdout.splitlines():
        pts, _, dur = line.partition(",")
        pts, dur = _num(pts), _num(dur.strip(","))
        if pts is None:
            continue
        e = pts + (dur if dur is not None else (float(1 / fps) if fps else 0.0))
        end = e if end is None else max(end, e)
    return end


def duration(info, path=None):
    """The video's duration in seconds from ffprobe's streams and format:
    the first video stream's own duration. Without one (an .mkv, say) the format's duration is
    the longest stream's and includes the audio's codec padding, so with `path` the last
    video frame's end (last_frame_end) less the stream's start stands in; without `path`, or
    when no packet reads, the format's. None when nothing reads."""
    d = _num((_video_stream(info) or {}).get("duration"))
    if d and d > 0:
        return d
    if path is not None and _video_stream(info) is not None:
        end = last_frame_end(path, info)
        if end is not None and end - video_start(info) > 0:
            return end - video_start(info)
    d = _num((info.get("format") or {}).get("duration"))
    return d if d and d > 0 else None


def cue_time_problems(cues, duration_s, slack=CAPTION_END_SLACK_S):
    """Why caption cues (start_s, end_s, text) do not sit inside a video of
    duration_s seconds, as a list: a cue that starts before 0, or ends more
    than `slack` after the video does. [] when duration_s is None."""
    if duration_s is None:
        return []
    problems = []
    early = [(n, c) for n, c in enumerate(cues, 1) if c[0] < 0]
    if early:
        n, c = early[0]
        problems.append(f"{len(early)} cue(s) start before 0 s (cue {n} at {c[0]:.3f} s)")
    late = [(n, c) for n, c in enumerate(cues, 1) if c[1] > duration_s + slack]
    if late:
        n, c = late[0]
        problems.append(f"{len(late)} cue(s) end after the video's {duration_s:.3f} s plus "
                        f"{slack:g} s (cue {n} runs {c[0]:.3f} s to {c[1]:.3f} s)")
    return problems


def pix_fmt_family(pix_fmt):
    """('420' | '422' | '444', bit depth) for a pix_fmt, (None, None) when
    unknown."""
    s = str(pix_fmt or "")
    m = re.fullmatch(r"yuva?j?(4[24][024])p(\d+)?(le|be)?", s)
    if m:
        return m.group(1), int(m.group(2) or 8)
    semi = {"nv12": ("420", 8), "nv21": ("420", 8), "p010le": ("420", 10),
            "p010be": ("420", 10), "nv16": ("422", 8), "p210le": ("422", 10),
            "nv24": ("444", 8), "p410le": ("444", 10)}
    return semi.get(s, (None, None))


def color_range(video):
    """(range, found) for a video stream: range is 'tv' (limited), 'pc'
    (full) or None when it cannot be told. A yuvj* pix_fmt is full range
    whatever the flag says (ffmpeg decodes a full-range flag to yuvj*). An
    unflagged YUV stream is limited range, which is how decoders read it
    (H.264 and H.265 default the full-range flag to 0), and ffprobe leaves
    the field out for such a file."""
    pix = str(video.get("pix_fmt") or "")
    flag = video.get("color_range")
    if flag in (None, "", "unknown"):
        flag = None
    if pix.startswith("yuvj"):
        return "pc", f"{flag or 'unflagged'}, {pix} (full range)"
    if flag in ("tv", "pc"):
        return flag, flag
    if flag is None and pix.startswith("yuv"):
        return "tv", "unflagged, so decoded as tv (limited)"
    return None, flag or "unflagged"


SRT_TIME = r"(\d{1,2}):(\d{2}):(\d{2}),(\d{3})"
SRT_LINE = re.compile(rf"^{SRT_TIME}\s*-->\s*{SRT_TIME}(?:\s.*)?$")


def parse_srt(text):
    """(cues, problems) for SubRip text. A cue is (start_s, end_s, text).
    Problems name what is malformed: a block without a timing line, a cue
    that ends before it starts, cues out of time order, no cues."""
    cues, problems = [], []
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    for n, block in enumerate(re.split(r"\n\s*\n", text.strip()), 1):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if re.fullmatch(r"\d+", lines[0].strip()):
            lines = lines[1:]
        m = SRT_LINE.match(lines[0].strip()) if lines else None
        if not m:
            problems.append(f"block {n}: no 'HH:MM:SS,mmm --> HH:MM:SS,mmm' timing line")
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        if end <= start:
            problems.append(f"block {n}: ends at {end:.3f}s, at or before its start "
                            f"{start:.3f}s")
        if cues and start < cues[-1][0]:
            problems.append(f"block {n}: starts at {start:.3f}s, before the cue above it")
        if len(lines) < 2:
            problems.append(f"block {n}: no caption text")
        cues.append((start, end, "\n".join(lines[1:])))
    if not cues and not problems:
        problems.append("no cues")
    return cues, problems


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def video_dims(path):
    """(width, height) of a file's first video stream, or None when ffprobe cannot read it
    (missing file, a BRAW file, no ffprobe)."""
    try:
        check_tools(ffmpeg=False)
        v = _video_stream(probe(path))
        return (int(v["width"]), int(v["height"])) if v else None
    except (ToolMissing, CheckError, KeyError, TypeError, ValueError):
        return None


def _row(name, ok, found, expected, note=None):
    status = SKIP if ok is None else (PASS if ok else FAIL)
    return {"check": name, "status": status, "found": found, "expected": expected,
            **({"note": note} if note else {})}


def _one_of(value, want):
    """want may be a value or a list of acceptable values."""
    return value in want if isinstance(want, (list, tuple)) else value == want


SHAPE_TOL = 0.01  # a file's display aspect within 1% of the shape it was built for


def _aspect_of(text):
    """'16:9' or '2.39:1' or '1.85' as a number; None when it is none of those."""
    try:
        a, _, b = str(text).partition(":")
        return float(a) / float(b or 1)
    except (ValueError, ZeroDivisionError):
        return None


def display_aspect(video):
    """A video stream's display aspect: width x sample aspect over height; None when the
    stream has no size."""
    w, h = video.get("width"), video.get("height")
    if not w or not h:
        return None
    sar = _aspect_of((video.get("sample_aspect_ratio") or "1:1").replace("N/A", "1:1")) or 1.0
    return w * sar / h


def shape_rows(video, size, manifest):
    """The shape row and, when the manifest's sources are anamorphic, the squeeze row.
    shape: the file's display aspect against the shape it was built for (`size`, else the
    manifest's method aspect); SKIP when neither is given. squeeze: FAIL when the file's
    aspect is the squeezed sensor aspect of an anamorphic source, the picture rendered
    without its desqueeze; SKIP when a source's size cannot be read."""
    got = display_aspect(video)
    found = f"{got:.3f}:1" if got else "unknown"
    want = (size[0] / size[1]) if size else None
    doc = None
    if manifest:
        try:
            with open(manifest, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            raise CheckError(f"cannot read the manifest {manifest}: {e}")
        if want is None:
            want = _aspect_of((doc.get("method") or {}).get("aspect"))
    rows = [_row("shape", None if want is None or got is None else abs(got / want - 1) <= SHAPE_TOL,
                 found, f"{want:.3f}:1" if want else "no shape given (pass size or a manifest)")]
    if doc is None:
        return rows
    from . import cutlist, squeeze as rpsqueeze
    sensors = {}
    try:
        for src in cutlist.sources(doc):
            f, _ = rpsqueeze.answer(src["path"])
            if f and f != 1:  # below 1: squeezed in the height, and still not the sensor's shape
                dims = video_dims(src["path"])
                sensors[os.path.basename(src["path"])] = dims and dims[0] / dims[1]
    except (rpsqueeze.SqueezeError, cutlist.CutlistError) as e:
        raise CheckError(str(e))
    if not sensors:
        return rows
    known = {n: a for n, a in sensors.items() if a}
    hit = [n for n, a in known.items() if got and abs(got / a - 1) <= SHAPE_TOL]
    if hit:
        rows.append(_row("squeeze", False, found, "not the squeezed sensor aspect",
                         f"the file is {known[hit[0]]:.3f}:1, the sensor shape of "
                         f"{hit[0]}, which is recorded anamorphic: it was rendered squeezed"))
    elif len(known) < len(sensors):
        rows.append(_row("squeeze", None, found, "not the squeezed sensor aspect",
                         "a source's size could not be read (offline or BRAW); not judged"))
    else:
        rows.append(_row("squeeze", True, found, "not the squeezed sensor aspect"))
    return rows


def check(path, dest, fps=None, size=None, as_name=None, loudness=True, folders=None,
          boxes=None, expect_fade=None, manifest=None):
    """Check path against the merged destination dest. fps: the timeline's
    frame rate to assert (any form parse_fps reads). size: (width, height)
    to assert when the destination renders at the timeline's size.
    as_name: judge the name and the sidecar as if the file were called
    this (a fixed file that is still beside its original). folders:
    {subfolder: destination key} from deliver.subfolders(config), so a file
    in another destination's folder fails. loudness=False
    skips the ffmpeg read. boxes: [(label, (x0, y0, x1, y1))] frame fractions
    of the captions and supers on screen, judged by the safe_zone row.
    manifest: the absolute path of the method manifest the file was built from; adds the
    shape row (display aspect against `size`, else the manifest's aspect) and, for anamorphic
    sources, the squeeze row (shape_rows). expect_fade: True adds the tail row for a destination that does not ask for it,
    False drops it, None follows the destination's tail_fade.
    Returns {file, destination, checks, counts,
    status}; raises ToolMissing or CheckError."""
    tail = dest.get("tail_fade")
    if tail is not None and not isinstance(tail, bool):
        raise CheckError(f"destination '{dest['key']}': tail_fade must be true or false "
                         f"(got {tail!r}).")
    want_tail = bool(tail) if expect_fade is None else bool(expect_fade)
    bt709 = ((dest.get("color") or {}).get("expect") or {}).get("color_primaries") == "bt709"
    need_ffmpeg = bt709 or loudness
    check_tools(ffmpeg=need_ffmpeg)
    if not os.path.isfile(path):
        raise CheckError(f"{path} is not a file.")
    info = probe(path)
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    audio = audios[0] if audios else None
    name = os.path.basename(as_name or path)
    rows = []

    # Name
    problems = deliver.name_problems(name, dest)
    rows.append(_row("name", not problems, name, f"the {dest['naming']} naming rule, "
                     f"{dest.get('aspect') or 'master'}, .{dest['format']}",
                     "; ".join(problems) or None))

    # Folder: which destination's subfolder the file sits in.
    parent = os.path.basename(os.path.dirname(os.path.abspath(path)))
    own = (dest.get("subfolder") or "").casefold()
    other = (folders or {}).get(parent.casefold())
    want_folder = (dest.get("subfolder") or "any") + "/"
    if own and parent.casefold() == own:
        rows.append(_row("folder", True, parent + "/", want_folder))
    elif other and other != dest["key"]:
        rows.append(_row("folder", False, parent + "/", want_folder,
                         f"this is the folder for '{other}'"))
    else:
        rows.append(_row("folder", None, parent + "/", want_folder,
                         "not in a destination folder"))

    # Container: mov and mp4 share ffprobe's format name; the brand differs.
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    brand = ((fmt.get("tags") or {}).get("major_brand") or "").strip()
    family = "mov" in str(fmt.get("format_name", "")).split(",")
    is_qt = brand == "qt"
    ok = family and ext == dest["format"] and (is_qt if dest["format"] == "mov" else not is_qt)
    rows.append(_row("container", ok, f".{ext}, brand '{brand or 'none'}'",
                     f".{dest['format']}" + (", QuickTime brand 'qt'" if dest["format"] == "mov"
                                             else ", an ISO brand (not 'qt')")))

    # Video
    exp = dest.get("expect") or {}
    if video is None:
        rows.append(_row("video_codec", False, "no video stream", exp.get("codec_name")))
    else:
        vc, prof = video.get("codec_name"), video.get("profile")
        ok = _one_of(vc, exp.get("codec_name")) if exp.get("codec_name") else None
        if exp.get("profile") and ok is not None:
            ok = ok and _one_of(prof, exp["profile"])
        rows.append(_row("video_codec", ok, f"{vc} ({prof or 'no profile'})",
                         f"{exp.get('codec_name')}" +
                         (f" ({exp['profile']})" if exp.get("profile") else "")))

        w, h = video.get("width"), video.get("height")
        if dest["resolution"] == "timeline":
            want = tuple(size) if size else None
            rows.append(_row("size", (w, h) == want if want else None, f"{w}x{h}",
                             f"{want[0]}x{want[1]}" if want else "the timeline's size",
                             None if want else "native timeline size; pass --size to assert"))
        else:
            want = (dest["resolution"]["width"], dest["resolution"]["height"])
            rows.append(_row("size", (w, h) == want, f"{w}x{h}", f"{want[0]}x{want[1]}"))

        r_rate, avg = rate(video.get("r_frame_rate")), rate(video.get("avg_frame_rate"))
        standard = [parse_fps(x) for x in dest.get("frame_rates") or []]
        if fps is not None:
            want = parse_fps(fps)
            rows.append(_row("fps", r_rate == want, fmt_rate(r_rate), fmt_rate(want)))
        else:
            rows.append(_row("fps", r_rate in standard if standard else None, fmt_rate(r_rate),
                             "a standard rate (pass --fps to assert the timeline's)"))
        # An average rate that cannot be read fails: nothing then shows the file is constant.
        steady = (None if r_rate is None else
                  False if avg is None else abs(avg - r_rate) / r_rate < Fraction(1, 1000))
        # WARN, never FAIL: the platforms' floor is advice until a conform ruling (platform-specs.md).
        floor = dest.get("min_fps")
        if floor is None or r_rate is None:
            rows.append(_row("fps_floor", None, fmt_rate(r_rate),
                             "no minimum on this destination" if floor is None
                             else f">= {fmt_rate(parse_fps(floor))}"))
        else:
            want = parse_fps(floor)
            rows.append(_row("fps_floor", True, fmt_rate(r_rate), f">= {fmt_rate(want)}")
                        if r_rate >= want else
                        dict(_row("fps_floor", False, fmt_rate(r_rate), f">= {fmt_rate(want)}"),
                             status=WARN))
        rows.append(_row("fps_constant", steady, fmt_rate(avg), f"within 0.1% of {fmt_rate(r_rate)}"))

        chroma, bits = pix_fmt_family(video.get("pix_fmt"))
        want_c, want_b = exp.get("pix_fmt_family"), exp.get("bit_depth")
        if want_c or want_b:
            ok = (not want_c or chroma == str(want_c)) and (not want_b or bits == int(want_b))
            rows.append(_row("pix_fmt", ok, f"{video.get('pix_fmt')} ({chroma or '?'}, "
                             f"{bits or '?'}-bit)",
                             f"{want_c or 'any'} chroma" + (f", {want_b}-bit" if want_b else "")))
        else:
            rows.append(_row("pix_fmt", None, video.get("pix_fmt"), "not fixed"))

        rows.append(_bitrate(video, exp))
        rows.extend(_limits(path, info, video, exp))
        rows.append(_safe_zone(w, h, boxes))
        rows.extend(shape_rows(video, size, manifest) if (size or manifest) else [])

        cexp = (dest.get("color") or {}).get("expect") or {}
        for key in ("color_primaries", "color_transfer", "color_space"):
            found = video.get(key) or "unset"
            want = cexp.get(key)
            rows.append(_row(key, None if want is None else _one_of(found, want), found,
                             want if want is not None else "not asserted",
                             None if want is not None else "reported only; see the open "
                             "question on the Gamma 2.4 transfer tag"))
        rng, found = color_range(video)
        want = cexp.get("color_range")
        rows.append(_row("color_range",
                         None if want is None or rng is None else _one_of(rng, want), found,
                         want if want is not None else "not asserted",
                         "range could not be told from the stream" if want is not None and
                         rng is None else None))
        if bt709:
            rows.append(log_flat_row(path, video, duration(info, path)))

    # Audio
    a = dest["audio"]
    if audio is None:
        rows.append(_row("audio_codec", False, "no audio stream", a["codec"]))
    else:
        ac = audio.get("codec_name")
        want = (list(PCM.get(int(a.get("bit_depth") or 24), ())) if a["codec"] == "lpcm"
                else ["aac"])
        rows.append(_row("audio_codec", ac in want, ac, " or ".join(want)))
        ch = audio.get("channels")
        rows.append(_row("audio_channels", None if a.get("channels") is None
                         else ch == a["channels"], ch,
                         a.get("channels") if a.get("channels") is not None else "not asserted"))
        sr = int(audio.get("sample_rate") or 0)
        rows.append(_row("audio_sample_rate", sr == int(a["sample_rate"]), sr, a["sample_rate"]))
        if a["codec"] == "lpcm":
            bd = int(audio.get("bits_per_raw_sample") or audio.get("bits_per_sample") or 0)
            rows.append(_row("audio_bit_depth", bd == int(a["bit_depth"]), bd, a["bit_depth"]))
        if len(audios) > 1:
            rows.append(_row("audio_streams", None, len(audios), 1,
                             "only the first audio stream is checked"))

    # Captions
    rows.append(_captions(path, name, dest, streams, duration(info, path)))

    # Loudness, true peak and clipping: the peak and the flat-top rows run for every
    # destination whenever the file is read, a client master included.
    loud = dest.get("loudness") or {}
    peak_max = peak_ceiling(dest)
    has_target = deliver.has_loudness_target(dest)
    m = None
    if audio is not None and loudness:
        m = measure_loudness(path)
    if not has_target:
        rows.append(_row("loudness", None, "not measured", "no target (unnormalized)"))
    elif not loudness:
        rows.append(_row("loudness", None, "not measured", f"{loud['integrated_lufs']} LUFS",
                         "skipped on request"))
    elif audio is None:
        rows.append(_row("loudness", False, "no audio stream", f"{loud['integrated_lufs']} LUFS"))
    else:
        target, tol = float(loud["integrated_lufs"]), float(loud["tolerance_lu"])
        i = m["integrated_lufs"]
        rows.append(_row("loudness", i is not None and abs(i - target) <= tol + 1e-9,
                         f"{i} LUFS", f"{target:g} LUFS +/- {tol:g} LU"))
    if m is not None:
        tp = m["true_peak_dbtp"]
        rows.append(_row("true_peak", tp is not None and tp <= peak_max + 1e-9,
                         f"{tp} dBTP", f"<= {peak_max:g} dBTP"))
        rows.append(_clipping_row(path, audio))
    elif has_target and loudness:
        pass  # no audio stream: the loudness row above already fails
    else:
        why = "no audio stream" if audio is None and loudness else "skipped on request"
        for name_ in ("true_peak", "clipping"):
            rows.append(_row(name_, None, "not measured", "see the loudness read", why))

    # Tail
    if want_tail:
        rows.append(_tail_row(path, duration(info, path), audio is not None, loudness,
                              video_offset(info)))

    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (PASS, FAIL, SKIP, WARN)}
    return {"file": os.path.abspath(path), "destination": dest["key"], "checks": rows,
            "counts": counts, "status": "fail" if counts[FAIL] else "pass",
            "tail_asserted": want_tail}


def _clipping_row(path, audio):
    """The clipping row (see CLIP_RUN): FAIL on any flat top in the first audio stream."""
    expect = (f"no run of {CLIP_RUN} or more identical samples at {CLIP_LEVEL * 100:g}% of "
              "full scale or above")
    try:
        r = measure_clipping(path, audio.get("channels"), int(audio.get("sample_rate") or 0) or 48000)
    except ImportError:
        return _row("clipping", None, "not measured", expect, "numpy is not installed")
    if not r["runs"]:
        return _row("clipping", True, "no flat tops", expect)
    return _row("clipping", False,
                f"{r['runs']} flat run(s), {r['samples']} samples, longest {r['longest']}, "
                f"first at {r['first_s']:.2f} s", expect)


def _tail_row(path, seconds, has_audio, loudness, offset=0.0):
    """The tail row: the TAIL_S seconds ending at the last video frame (`seconds`, the
    picture's duration, offset: seconds the video starts after the container, so the windows
    are cut from the picture's real end, wherever the stream starts) against the window TAIL_REF_FAR to TAIL_REF_NEAR seconds before that
    frame; PASS when the tail is at least TAIL_DROP_DB lower. The picture's end, not the
    file's, because the audio stream runs past the last frame by codec padding (AAC priming
    and whole frames), which reads as silence and would pass a bed that is still loud when the
    picture ends. Decoded audio length would need a full decode and still counts real sound
    after the picture, which no viewer sees."""
    expect = (f"the {TAIL_S * 1000:g} ms ending at the last video frame at least "
              f"{TAIL_DROP_DB:g} dB below the window {TAIL_REF_FAR:g} s to {TAIL_REF_NEAR:g} s "
              "before that frame")
    skip = (None if has_audio else "no audio stream",
            None if loudness else "loudness reading is off",
            None if seconds is not None and seconds >= TAIL_MIN_S
            else f"the file is under {TAIL_MIN_S:g} s")
    why = next((x for x in skip if x), None)
    if why:
        return _row("tail", None, "not measured", expect, why)
    tail = window_level(path, TAIL_S, TAIL_S, end=seconds + offset)
    if tail is None:  # the bed stops short of the picture: the case this row exists to catch
        return _row("tail", False, f"no audio in the {TAIL_S * 1000:g} ms ending at the last "
                    "video frame", expect)
    ref = window_level(path, TAIL_REF_FAR, TAIL_REF_FAR - TAIL_REF_NEAR, end=seconds + offset)
    if ref is None:
        return _row("tail", False, f"no audio {TAIL_REF_FAR:g} s to {TAIL_REF_NEAR:g} s "
                    "before the last video frame", expect)
    drop = 0.0 if ref == tail else ref - tail  # two silent windows are equal, not nan
    return _row("tail", drop >= TAIL_DROP_DB - 1e-9,
                f"last {TAIL_S * 1000:g} ms up to the last video frame {tail:g} dB, "
                f"window {ref:g} dB ({drop:.1f} dB lower)", expect)


def _kbps(video):
    bps = video.get("bit_rate")
    return int(bps) / 1000 if str(bps or "").isdigit() else None


def _bitrate(video, exp):
    """video_bitrate against expect.min_video_kbps, the platform's lowest
    recommended upload rate (YouTube's table). Under it is a WARN: a VBR
    render of a still picture may sit low on its own, but a render far under
    it means the Deliver page's bit rate did not take."""
    floor = exp.get("min_video_kbps")
    r_rate = rate(video.get("r_frame_rate"))
    if exp.get("min_video_kbps_hfr") is not None and r_rate and r_rate > 30:
        floor = exp["min_video_kbps_hfr"]  # YouTube's 48-60 fps band asks more than 24-30
    kbps = _kbps(video)
    if floor is None:
        return _row("video_bitrate", None, "not asserted" if kbps is None else f"{kbps:g} kbps",
                    "no floor", "this destination states no floor")
    if kbps is None:  # ffprobe omits it for some containers; not a reason to fail a file
        return _row("video_bitrate", None, "unreadable", f">= {float(floor):g} kbps",
                    "ffprobe gave no video bit_rate")
    row = _row("video_bitrate", kbps >= float(floor), f"{kbps:g} kbps", f">= {float(floor):g} kbps")
    return row if kbps >= float(floor) else dict(row, status=WARN)


def _limits(path, info, video, exp):
    """The ceilings a platform states for one upload route (Meta's Reels
    publishing spec, TikTok's three minutes): WARN over, PASS under, SKIP
    where the destination states none or the value cannot be read."""
    found = {"video_bitrate_max": (_kbps(video), "max_video_kbps", "kbps"),
             "file_size": (os.path.getsize(path) / 1e6, "max_file_mb", "MB"),
             "duration": (duration(info, path), "max_duration_s", "s")}
    r_rate = rate(video.get("r_frame_rate"))
    frame = float(1 / r_rate) if r_rate else 0.0  # a cut of exactly the limit may end a frame over
    rows = []
    for name, (value, key, unit) in found.items():
        limit = exp.get(key)
        if limit is None or value is None:
            rows.append(_row(name, None, "not read" if value is None else f"{value:.6g} {unit}",
                             "no limit" if limit is None else f"<= {limit:g} {unit}"))
        elif value <= float(limit) + (frame if key == "max_duration_s" else 0.0):
            rows.append(_row(name, True, f"{value:.6g} {unit}", f"<= {limit:g} {unit}"))
        else:
            rows.append(dict(_row(name, False, f"{value:.6g} {unit}", f"<= {limit:g} {unit}",
                                  "over the platform's stated limit for that upload route"),
                             status=WARN))
    return rows


def _safe_zone(w, h, boxes):
    """Every caption and super box inside the safe zone for the frame
    (rpresolve.safezone). Pixels are not read: the boxes come from the caller."""
    expected = "every caption and super box inside the safe zone"
    if boxes is None:  # an empty list is a caller saying nothing is on screen: a pass
        return _row("safe_zone", None, "no boxes given", expected,
                    "pass --boxes (captionlint and overlay-check report them)")
    if not (w and h):
        return _row("safe_zone", False, "frame size unreadable", expected)
    m = safezone.margins(w, h)
    out = [f"{label}: crosses {', '.join(sides)}" for label, box in boxes
           for sides in [safezone.outside(box, m)] if sides]
    return _row("safe_zone", not out, f"{len(boxes) - len(out)} of {len(boxes)} inside"
                + (f"; {'; '.join(out[:3])}" if out else ""),
                f"top {m[0]:g}, bottom {m[1]:g}, sides {m[2]:g} of the frame clear")


def add_rows(result, rows):
    """Append extra rows (the queued jobs' audio from audiostate.compare) to a
    check result and recount it."""
    result["checks"] += rows
    c = result["counts"] = {s: sum(1 for r in result["checks"] if r["status"] == s)
                            for s in (PASS, FAIL, SKIP, WARN)}
    result["status"] = "fail" if c[FAIL] else "pass"
    return result


def _captions(path, name, dest, streams, duration_s=None):
    folder = os.path.dirname(os.path.abspath(path))
    sidecar = deliver.sidecar_path(os.path.join(folder, name))
    subs = [s for s in streams if s.get("codec_type") == "subtitle"
            or str(s.get("codec_tag_string", "")).lower() in CAPTION_TAGS]
    sub_desc = ", ".join(f"#{s.get('index')} {s.get('codec_name') or s.get('codec_tag_string')}"
                         for s in subs)
    beside = [os.path.basename(p) for p in deliver.caption_files(os.path.join(folder, name))]
    if dest["captions"] == "sidecar":
        if not os.path.isfile(sidecar):
            ttml = [os.path.basename(p) for _, p in
                    deliver.resolve_sidecars(os.path.join(folder, name))]
            return _row("captions", False, "no sidecar" + (f" (found {', '.join(beside)})"
                                                           if beside else ""),
                        os.path.basename(sidecar),
                        f"Resolve wrote {', '.join(ttml)}, timed from the timeline's timecode; "
                        f"run deliver-captions on {name} to make {os.path.basename(sidecar)}"
                        if ttml else None)
        try:
            with open(sidecar, encoding="utf-8") as f:
                cues, problems = parse_srt(f.read())
        except (OSError, UnicodeDecodeError) as e:
            cues, problems = [], [f"unreadable: {e}"]
        problems += cue_time_problems(cues, duration_s)
        span = f", {cues[0][0]:.3f} s to {max(c[1] for c in cues):.3f} s" if cues else ""
        return _row("captions", not problems,
                    f"{os.path.basename(sidecar)}: {len(cues)} cue(s){span}" +
                    (f"; {'; '.join(problems[:3])}" if problems else ""),
                    "a parseable, non-empty, time-ordered .srt beside the file, every cue "
                    + (f"inside the video's {duration_s:.3f} s (+{CAPTION_END_SLACK_S:g} s)"
                       if duration_s is not None else "inside the video"),
                    None if duration_s is not None else
                    "the video's duration could not be read, so cue times were not checked")
    found = []
    if beside:
        found.append(f"caption file(s) {', '.join(beside)}")
    if subs:
        found.append(f"subtitle stream(s) {sub_desc}")
    return _row("captions", not found, "; ".join(found) or "no caption file, no subtitle stream",
                "no caption file beside it and no subtitle stream (" + dest["captions"] + ")",
                "burnt-in captions are not read from the picture" if dest["captions"] ==
                "burnin" else None)


def format_report(result):
    """The check as aligned text lines."""
    lines = [f"{result['file']}  ->  {result['destination']}"]
    for r in result["checks"]:
        lines.append(f"  {r['status']:<4}  {r['check']:<17} found {r['found']}  "
                     f"(expected {r['expected']})" + (f"  [{r['note']}]" if r.get("note") else ""))
    c = result["counts"]
    warn = f", {c[WARN]} warn" if c.get(WARN) else ""
    if result.get("tail_asserted") is False:  # above the summary, which stays the last line
        lines.append("tail not asserted: the ending was not checked "
                     "(--expect-fade, or tail_fade on the destination)")
    lines.append(f"deliver-check: {c[PASS]} pass, {c[FAIL]} fail{warn}, {c[SKIP]} skipped: "
                 f"{result['status'].upper()}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Release-ledger row stub
# ---------------------------------------------------------------------------

LEDGER_BLANKS = ("published_url", "publish_date", "approval")


def file_sha256(path):
    """sha256 of the file's bytes, read in chunks (a master is large)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ledger_row(result, sha256=None, now=None, approval=None):
    """A STUB release-ledger row (the ledger format is not fixed) for a
    check() result: key is the house file name, or None with key_reason when
    the name does not follow the rule (never a guess). Fields a person fills
    after publishing stay empty. Returns a dict; ledger_line() serialises it."""
    name = os.path.basename(result["file"])
    try:
        deliver.parse_name(name)
        key, reason = name, None
    except deliver.NameRuleError as e:
        key, reason = None, str(e)
    row = {"stub": True, "key": key, "key_reason": reason, "file": name,
           "destination": result["destination"], "check_status": result["status"],
           "counts": result["counts"], "sha256": sha256,
           "checked_at": now or time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    row.update({k: "" for k in LEDGER_BLANKS})
    if approval:  # the matched review-log line fills the blank
        row["approval"] = f"review-log {approval.get('ts', '')} {approval['review_sha256']}"
    return row


def ledger_line(row):
    return json.dumps(row, sort_keys=True) + "\n"


# ---------------------------------------------------------------------------
# Approval from the review log (opt-in, WARN only)
# ---------------------------------------------------------------------------

SHA_RE = re.compile(r"[0-9a-f]{64}")
APPROVING = ("approve", "go")


def find_approval(events, path, sha256=None):
    """(matched line or None, why not). events: tastedistill.read_events(log)[0].
    A line names the file when review_sha256 is a sha256 and either review_copy
    starts with the file's house stem plus an underscore (the name without
    aspect and extension) or review_sha256 is the file's own sha256 (a clip
    that names itself). A line with a damaged review_sha256 approves nothing,
    but a hold still withdraws from any file its review_copy names, by that
    stem or by the file's own name. The newest such line rules, so a later hold
    withdraws an approve. It counts when its choice is approve or go and, if the
    review copy sits beside the file, that copy's sha256 equals the logged one
    (a copy kept elsewhere is not re-read). B14 imports this."""
    name = os.path.basename(path)
    try:
        parts = deliver.parse_name(name)
        stem = (name[:-len(parts["aspect"]) - len(parts["ext"]) - 2] if "aspect" in parts
                else name.rsplit(".", 1)[0])
    except deliver.NameRuleError:
        stem = None
    sha256 = sha256 or file_sha256(path)
    newest = None
    for _, e in events:
        copy, sha = os.path.basename(str(e.get("review_copy") or "")), str(e.get("review_sha256") or "")
        by_stem = stem and copy.startswith(stem + "_")
        if SHA_RE.fullmatch(sha):
            names_it = by_stem or sha == sha256
        else:
            names_it = e.get("choice") not in APPROVING and (by_stem or copy == name)
        if names_it:
            newest = e
    if newest is None:
        return None, f"no line names {stem or name} with a review copy and sha256"
    if newest.get("choice") not in APPROVING:
        return None, f"newest line for this file is {newest.get('choice')!r}"
    copy, sha = os.path.basename(str(newest.get("review_copy") or "")), newest["review_sha256"]
    beside = os.path.join(os.path.dirname(os.path.abspath(path)), copy)
    if copy and os.path.isfile(beside) and file_sha256(beside) != sha:
        return None, f"sha mismatch: {copy} beside the file is not the sha256 logged ({sha[:12]})"
    return newest, None


def gate_events(events):
    """Only a gate answer can authorize release. Every other line is kept, so a
    hold or any later non-approving answer for the file still withdraws it."""
    return [(n, e) for n, e in events
            if e.get("choice") not in APPROVING
            or (e.get("step") == "gate" and e.get("question") in (None, "", "release"))]


def approval_row(path, review_log, sha256=None):
    """(row, matched line or None). SKIP without a log path; WARN otherwise
    when nothing matches or the log cannot be read; never FAIL."""
    expected = "a gate approve or go line with review_copy and review_sha256"
    if not review_log:
        return _row("approval", None, "not checked", "--review-log PATH"), None
    from rpresolve import tastedistill
    try:
        line, why = find_approval(gate_events(tastedistill.read_events(review_log)[0]), path, sha256)
    except OSError as e:
        line, why = None, f"log unreadable ({e.strerror})"
    if line:
        return _row("approval", True, f"{line['choice']} {line.get('ts', '')}", expected), line
    return {"check": "approval", "status": WARN, "found": why, "expected": expected}, None


EAR_STEP, EAR_QUESTION = "sound", "ear_check"


def ear_check_row(path, review_log=None, sha256=None):
    """The "ear_check" row (PRI-22). A named hand step: no code path
    here listens, so it never passes by machine. It reads WARN (owed) until a
    person has logged an approve or go line with step sound and question
    ear_check for this file (media-review-loop: review-log --step sound
    --question ear_check --review-copy FILE --choice approve); then it PASSes
    on that answer alone. A later hold withdraws it, as for the approval row.
    WARN, never FAIL, so it never changes the exit code."""
    expected = "the reviewer's ear check, logged: step sound, question ear_check, choice approve or go"
    owed = "owed: the reviewer has not logged an ear check for this file"
    if not review_log:
        return {"check": "ear_check", "status": WARN, "found": owed, "expected": expected,
                "note": "hand step; give --review-log PATH to read the answer"}
    from rpresolve import tastedistill
    try:
        sha256 = sha256 or file_sha256(path)
        events = [(n, e) for n, e in tastedistill.read_events(review_log)[0]
                  if e.get("step") == EAR_STEP and e.get("question") == EAR_QUESTION]
        line, why = find_approval(events, path, sha256)  # a hold on any version of the piece withdraws
        if line and line.get("review_sha256") != sha256:  # the exact bytes heard, not a sibling or an older render
            line, why = None, "the newest ear check heard other bytes than this file"
    except OSError as e:
        line, why = None, f"log unreadable ({e.strerror})"
    if line:
        return _row("ear_check", True, f"{line['choice']} {line.get('ts', '')}", expected)
    return {"check": "ear_check", "status": WARN, "found": f"{owed} ({why})",
            "expected": expected}


# ---------------------------------------------------------------------------
# Loudness fix
# ---------------------------------------------------------------------------

def fixed_path(path):
    stem, ext = os.path.splitext(path)
    return f"{stem}.loudfix{ext}"


def _loudnorm_json(text):
    i = text.rfind("{")
    j = text.rfind("}")
    if i < 0 or j < i:
        raise CheckError("loudnorm printed no measurement: " + text.strip()[-300:])
    try:
        return json.loads(text[i:j + 1])
    except ValueError as e:
        raise CheckError(f"loudnorm's measurement is unreadable: {e}")


def loudnorm_filter(target, tp, lra, measured=None):
    """The loudnorm filter string: measuring when measured is None, else
    the linear second pass with the first pass's values."""
    f = f"loudnorm=I={target:g}:TP={tp:g}:LRA={lra:g}"
    if measured:
        f += (f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
              f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
              f":offset={measured['target_offset']}:linear=true")
    return f + ":print_format=json"


def peak_ceiling(dest):
    """The destination's true-peak ceiling in dBTP; CheckError when an overlay made it unusable."""
    v = (dest.get("loudness") or {}).get("true_peak_max_dbtp", TRUE_PEAK_DEFAULT_DBTP)
    try:
        return float(v)
    except (TypeError, ValueError):
        raise CheckError(f"'{dest.get('key')}' true_peak_max_dbtp must be a number, not {v!r}.")


def fix_command(path, out, dest, has_data, measured, target, tp, lra):
    """The second-pass ffmpeg argv: every stream mapped and copied except
    the first audio stream, which is normalised and re-encoded to the
    destination's audio settings. An mp4 cannot carry a copied timecode
    (tmcd) data track, so there data streams are left out and the muxer
    writes the timecode again from the video stream's timecode tag. A mov
    carrying a chapter track cannot copy its text data stream either (ffmpeg
    stops with "Tag text incompatible"), so a mov leaves data streams out the
    same way; the chapters themselves are carried by -map_chapters."""
    a = dest["audio"]
    if a["codec"] == "lpcm":
        enc = ["-c:a:0", PCM[int(a["bit_depth"])][0]]
    else:
        enc = ["-c:a:0", "aac"] + (["-b:a:0", f"{int(a['bitrate_kbps'])}k"]
                                   if a.get("bitrate_kbps") else [])
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-n", "-i", _src(path), "-map", "0"]
    if dest["format"] in ("mp4", "mov") and has_data:
        cmd += ["-map", "-0:d", "-map_chapters", "0"]
    cmd += ["-c", "copy"] + enc
    cmd += ["-filter:a:0", loudnorm_filter(target, tp, lra, measured) +
            f",aresample={int(a['sample_rate'])}"]
    cmd += ["-map_metadata", "0"]
    if dest["format"] == "mp4" and (dest.get("resolve") or {}).get("NetworkOptimization"):
        cmd += ["-movflags", "+faststart"]
    return cmd + ["file:" + os.path.abspath(out)]


def move_to_trash(path, trash_root, stamp, label="deliver-loudfix"):
    """Move path into <trash_root>/<label>-<stamp>/ (a new folder each
    call) and return the new path. Across devices it copies, compares
    sizes, then removes the original."""
    base = os.path.join(trash_root, f"{label}-{stamp}")
    folder, n = base, 1
    while os.path.exists(folder):
        n += 1
        folder = f"{base}-{n}"
    os.makedirs(folder)
    dest = os.path.join(folder, os.path.basename(path))
    try:
        os.rename(path, dest)
    except OSError:
        shutil.copy2(path, dest)
        if os.path.getsize(dest) != os.path.getsize(path):
            raise CheckError(f"the copy of {path} in the Trash is incomplete; the original "
                             "was left in place.")
        os.unlink(path)
    return dest


def fix_loudness(path, dest, replace=False, fps=None, size=None, trash_root=None, now=None,
                 dry_run=False):
    """Two-pass loudnorm of the first audio stream to the destination's
    target, everything else copied. Writes <stem>.loudfix<ext> beside the
    original, checks it as if it had the original's name, and confirms the
    video stream is bit-identical. With replace, and only when all of that
    passed, the original goes to <trash_root>/deliver-loudfix-<timestamp>/
    and the fixed file takes its name. Returns {original, fixed, measured,
    result_loudnorm, check, video_identical, replaced, trashed, warnings,
    status}; raises ToolMissing or CheckError. dry_run runs every refusal
    and stops before any measuring or writing: {original, fixed, warnings,
    dry_run: True} (the MCP tool's plan)."""
    check_tools(ffmpeg=True)
    if not deliver.has_loudness_target(dest):
        raise CheckError(f"'{dest['key']}' has no loudness target (it is delivered "
                         "unnormalized); there is nothing to fix.")
    if not os.path.isfile(path):
        raise CheckError(f"{path} is not a file.")
    out = fixed_path(path)
    if os.path.lexists(out):
        raise CheckError(f"{out} already exists; nothing is overwritten. Move it away first.")
    pending = (dest["captions"] == "sidecar" and not os.path.isfile(deliver.sidecar_path(path))
               and deliver.resolve_sidecars(path))
    if pending and replace:
        raise CheckError(f"{os.path.basename(path)} has Resolve's caption sidecar "
                         f"({os.path.basename(pending[0][1])}) and no .srt yet, so the fixed "
                         "file's check would fail its captions row and nothing would be "
                         "replaced. Run deliver-captions on it first, then this.")
    info = probe(path)
    streams = info.get("streams") or []
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        raise CheckError(f"{path} has no audio stream.")
    has_data = any(s.get("codec_type") in ("data", "attachment") for s in streams)
    warnings = []
    if len(audios) > 1:
        warnings.append(f"{len(audios)} audio streams: only the first is normalised; the "
                        "others are copied as they are.")
    if pending:
        warnings.append("Resolve's caption sidecar has not been made into an .srt yet (run "
                        "deliver-captions on the original), so the check below fails its "
                        "captions row.")
    if dest["format"] in ("mp4", "mov") and has_data:
        warnings.append(f"data streams (such as a timecode track) are not copied into a "
                        f"{dest['format']}; ffmpeg writes the timecode track again from the "
                        "video stream's tag and carries the chapters.")

    if dry_run:
        return {"original": os.path.abspath(path), "fixed": os.path.abspath(out),
                "warnings": warnings, "dry_run": True}
    loud = dest["loudness"]
    target = float(loud["integrated_lufs"])
    tp = float(loud["true_peak_max_dbtp"]) - float(loud.get("fix_true_peak_margin_db") or 0)
    proc = _run([FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", _src(path),
                 "-map", "0:a:0", "-af", loudnorm_filter(target, tp, 11), "-f", "null", "-"],
                READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise CheckError(f"loudnorm could not measure {path}: {proc.stderr.strip()[-300:]}")
    measured = _loudnorm_json(proc.stderr)
    # linear mode needs a target range no lower than the source's
    lra = min(50.0, max(11.0, float(measured["input_lra"]) + 1.0))

    proc = _run(fix_command(path, out, dest, has_data, measured, target, tp, lra), READ_TIMEOUT_S)
    if proc.returncode != 0:
        if os.path.exists(out) and os.path.getsize(out) == 0:
            os.unlink(out)  # an empty file ffmpeg created and never wrote to
        left = " A partial file may remain there." if os.path.exists(out) else ""
        raise CheckError(f"ffmpeg could not write {out}: {proc.stderr.strip()[-400:]}{left}")
    second = _loudnorm_json(proc.stderr)
    if second.get("normalization_type") != "linear":
        warnings.append(f"loudnorm used {second.get('normalization_type')} mode: a linear gain "
                        "would have pushed the true peak over the limit, so it compressed the "
                        "peaks. Listen before delivering.")

    result = check(out, dest, fps=fps, size=size, as_name=os.path.basename(path))
    same = video_hash(path) == video_hash(out)
    passed = result["status"] == "pass" and same
    r = {"original": os.path.abspath(path), "fixed": os.path.abspath(out),
         "measured": measured, "result_loudnorm": second, "check": result,
         "video_identical": same, "replaced": False, "trashed": None,
         "warnings": warnings, "status": "pass" if passed else "fail"}
    if not same:
        warnings.append("the video stream differs from the original's; the fix is not used.")
    if replace and passed:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        try:
            r["trashed"] = move_to_trash(path, trash_root or os.path.expanduser("~/.Trash"),
                                         stamp)
        except OSError as e:
            raise CheckError(f"could not move {path} to the Trash ({e}); nothing was replaced. "
                             f"The fixed file is {out}.")
        try:
            os.rename(out, path)
        except OSError as e:
            raise CheckError(f"the original is now {r['trashed']}, but {out} could not take "
                             f"its name ({e}); rename it by hand.")
        r["fixed"], r["replaced"] = os.path.abspath(path), True
    elif replace:
        warnings.append("not replaced: the fixed file did not pass; the original is untouched.")
    return r

# ---------------------------------------------------------------------------
# Peak fix: the loudness step for a destination with no loudness target (a
# client master). Nothing is normalised; when the true peak is over the
# ceiling, the audio gain is lowered just enough to land under it, into the copy
# fixed_path() names (<stem>.loudfix<ext>), video copied, the original untouched.
# ---------------------------------------------------------------------------

PEAK_MARGIN_DB = 0.1  # under the ceiling, for the encoder's rounding


PEAK_METER_ROUND_DB = 0.05  # the meter prints one decimal: a printed value can be this much low


def _write_gain(path, out, dest, has_data, gain):
    """One ffmpeg pass of the gain into out. Returns the process."""
    cmd = fix_command(path, out, dest, has_data, None, 0, 0, 0)
    i = cmd.index("-filter:a:0") + 1
    cmd[i] = f"volume={gain:g}dB,aresample={int(dest['audio']['sample_rate'])}"
    return _run(cmd, READ_TIMEOUT_S)


def _peak_gain(limit, tp):
    # down, so never short; tp is as printed, so allow it to be PEAK_METER_ROUND_DB higher
    return math.floor((limit - PEAK_MARGIN_DB - tp - PEAK_METER_ROUND_DB) * 100) / 100


def fix_peak(path, dest, fps=None, size=None, dry_run=False):
    """Returns {original, fixed, true_peak_dbtp, ceiling_dbtp, gain_db, warnings, status,
    ...}. Under the ceiling: fixed None, nothing written, status "pass". Over it: writes
    the copy, measures it (a lossy encode can land above the gain's estimate: one more
    pass from the original with the overshoot added; still over, the copy is removed and
    CheckError raised), checks it as if it had the original's name, and compares the
    video stream; status "pass" or "fail". dry_run measures and stops before writing.
    Raises ToolMissing or CheckError; never overwrites (an existing copy is refused) and
    only ever deletes the copy this call wrote."""
    check_tools(ffmpeg=True)
    if deliver.has_loudness_target(dest):
        raise CheckError(f"'{dest['key']}' has a loudness target; use the loudness fix.")
    if not os.path.isfile(path):
        raise CheckError(f"{path} is not a file.")
    out = fixed_path(path)
    if os.path.lexists(out):
        raise CheckError(f"{out} already exists; nothing is overwritten. Move it away first.")
    streams = probe(path).get("streams") or []
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        raise CheckError(f"{path} has no audio stream.")
    has_data = any(s.get("codec_type") in ("data", "attachment") for s in streams)
    limit = peak_ceiling(dest)
    tp = measure_loudness(path)["true_peak_dbtp"]
    r = {"original": os.path.abspath(path), "true_peak_dbtp": tp, "ceiling_dbtp": limit,
         "fixed": None, "gain_db": 0.0, "warnings": [], "status": "pass"}
    for n in range(1, len(audios)):  # fail closed: only the first stream is ever lowered
        other = measure_loudness(path, stream=n)["true_peak_dbtp"]
        if other is None or other + PEAK_METER_ROUND_DB > limit:
            raise CheckError(f"audio stream {n + 1} has a true peak of {other} dBTP against the "
                                f"{limit:g} ceiling; only the first stream is lowered here. Lower "
                                "it in Resolve.")
    if len(audios) > 1:
        r["warnings"].append(f"{len(audios)} audio streams: only the first is lowered; the "
                             "others are under the ceiling and copied as they are.")
    if tp is None:
        raise CheckError(f"no true peak could be read from {path}.")
    if tp + PEAK_METER_ROUND_DB <= limit + 1e-9:  # equal at the meter's rounding counts as over
        r["nothing_to_fix"] = True
        return r
    r["gain_db"] = gain = _peak_gain(limit, tp)
    r["fixed"] = os.path.abspath(out)
    if dry_run:
        r["dry_run"] = True
        return r
    if int(audios[0].get("sample_rate") or 0) != int(dest["audio"]["sample_rate"]):
        r["warnings"].append(f"the audio is resampled from {audios[0].get('sample_rate')} Hz to "
                             f"{int(dest['audio']['sample_rate'])} Hz, the destination's rate.")
    if has_data:
        r["warnings"].append("data streams (a timecode track, chapter text) are not copied; ffmpeg "
                             "writes the timecode again from the video stream's tag and carries "
                             "the chapters.")
    try:
        for attempt in (1, 2):
            proc = _write_gain(path, out, dest, has_data, gain)
            if proc.returncode != 0:
                if os.path.exists(out) and os.path.getsize(out) == 0:
                    os.unlink(out)  # an empty file ffmpeg created and never wrote to
                left = f" A partial file may remain at {out}." if os.path.exists(out) else ""
                raise CheckError(f"ffmpeg could not write {out}: {proc.stderr.strip()[-400:]}{left}")
            got = measure_loudness(out)["true_peak_dbtp"]
            if got is not None and got + PEAK_METER_ROUND_DB <= limit + 1e-9:
                break
            os.unlink(out)  # this run's own copy: ffmpeg -n wrote it just now
            if attempt == 2 or got is None:
                raise CheckError(f"the lowered copy measured {got} dBTP against the {limit:g} "
                                    "ceiling; the copy was removed. Lower the audio in Resolve.")
            gain = r["gain_db"] = math.floor((gain - (got + PEAK_METER_ROUND_DB - limit) - PEAK_MARGIN_DB) * 100) / 100
            r["warnings"].append(f"the encoded copy landed at {got} dBTP; a second pass lowered "
                                 f"the gain to {gain:g} dB.")
    except CheckError:
        raise
    try:
        r["check"] = check(out, dest, fps=fps, size=size, as_name=os.path.basename(path))
        r["video_identical"] = video_hash(path) == video_hash(out)
    except Exception as e:  # a copy this run wrote must not be left unmentioned
        if os.path.exists(out):
            os.unlink(out)
        raise CheckError(f"{e} (the copy {out} was removed)")
    if not r["video_identical"]:
        r["warnings"].append("the video stream differs from the original's; the fix is not used.")
    r["status"] = "pass" if r["check"]["status"] == "pass" and r["video_identical"] else "fail"
    if r["status"] == "fail":
        r["warnings"].append(f"{out} failed its check and is not a delivery; it was kept to look at.")
    return r
