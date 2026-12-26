"""
rpresolve.qc: one FAIL-first table for a delivered file. Offline: ffprobe
and ffmpeg only, never Resolve. Stdlib only.

run() joins two sources into one row list:
    deliver_check   every row delivercheck.check() gives, when a destination
                    is named (loudness and true peak are read once, below)
    ffmpeg          one decode pass for blackdetect, freezedetect, scdet,
                    silencedetect and astats, one for ebur128

Rows:
    duration        against an expected duration, when given
    blackdetect     no black segment of THRESHOLDS["black_min_s"] or longer
    freezedetect    no frozen segment of freeze_min_s or longer
    scdet           the cut count; against a shot list the count must equal
                    its rows minus one (+/- scdet_tolerance), otherwise SKIP
    loudness        ebur128 integrated LUFS against the destination's target
                    and tolerance; SKIP with the value when there is none
    true_peak       ebur128 true peak at or under the destination's maximum,
                    else THRESHOLDS["true_peak_max_dbtp"]
    astats_peak     overall sample peak under astats_peak_max_db (clipping)
    astats_dc       overall DC offset under astats_dc_max
    silencedetect   no gap below silence_noise_db of silence_min_s or longer

Sound rows (VP-121). Every threshold is a working default, printed in the row
and set with --set; none is a standard. They are numbers, not listening:
    lra                 ebur128 loudness range, reported, never checked
    true_peak_per_cut   with cut times, each shot's true peak under the
                        ceiling of true_peak (the destination's, else
                        true_peak_max_dbtp); FAIL names the shot and its time
    silence_at_cut      with cut times, WARN where a 10 ms RMS envelope sits
                        under silence_cut_db across a cut for more than
                        silence_cut_frames frames
    speech_vs_rest      with --words, integrated loudness of the speech spans
                        (words joined across gaps under speech_join_s, then
                        padded speech_pad_s) against the rest; WARN when the
                        rest is louder than speech minus speech_rest_margin_lu
    voice_vs_bed        with --words, each speech span's momentary loudness
                        against the louder bed of the gaps that touch it: a
                        gap of at least voice_bed_gap_s read whole, a shorter
                        one by its interior median (0.1 s after the last
                        voice to 0.3 s before the next, 0.4 s or more left);
                        a span with neither side readable takes the nearest
                        long gap in time, walking outward. WARN names each span under bed +
                        voice_bed_margin_lu. SKIP (not measurable) when no
                        gap is that long. A span with no signal in its frames
                        WARNs as "no voice here: check the transcript timing".
                        Needs numpy; a bed that ducks under voice reads louder
                        in the gaps than it is, and music living only in gaps
                        too short to read can pass
    phone_proxy         the mix folded to mono and high-passed at
                        phone_hp_hz: its loudest short-term loudness against
                        the full mix's; WARN when it drops more than
                        phone_drop_lu
    stems_sum           with --stems, the stems summed against the mix:
                        integrated within stems_lu_tol LU, residual RMS under
                        stems_residual_db
Cut times come from a start column of the --shots CSV (start_s, start, in_s,
in, time_s, time or cut_s; the first shot's start is not a cut), else from
the scdet cuts of the file itself. WARN does not fail the table.

Offline rows (VP-23a, VP-20). Thresholds are working defaults, printed in the row:
    privacy            always on: the container and stream tags, WARN on a
                       location or GPS tag, a serial, an artist, author,
                       creator, owner or comment field, or a value holding a
                       home-folder path or an email address. Names the tags,
                       never the values. With --dest (a delivery) it also WARNs on a
                       camera's unique id tag or a camera-name tag (a label of
                       one or two characters, or a phone's Back or Front,
                       passes); a camera original or proxy keeps its own.
                       Metadata only; the frame pass at one
                       frame per second is a look, not this row
    blackdetect        black that starts within black_lead_start_s of the head
                       and lasts under black_lead_max_s is a fade-in: WARN
                       (decision 30). Longer leading black, or black anywhere
                       else, stays FAIL
    social_fps         on a social destination (aspect 9x16 or a key starting
                       "social"), the video frame rate against Instagram's
                       30 fps minimum (decision 14): WARN under
                       social_min_fps - social_fps_tol
    sha256             sha256 of the file, always reported; with --sha256 HEX
                       the hash must match (FAIL)
    safe_zone          on a social destination, frames sampled safe_frames
                       times; an edge that stays on the same pixel in every
                       usable frame is burned-in text or a logo, and WARN when
                       those edges fill more than safe_persist_frac of the top
                       safe_top, bottom safe_bottom or side safe_side margin.
                       A locked-off shot with a hard edge can trip it

Portrait renders (height over width) add four hook rows, WARN rather than
FAIL because the common hook rules are folklore; they read the same detect
pass, no extra decode:
    hook_open       frame 0 is not black, a fade or a still of hook_still_s+
    hook_sound      sound starts within hook_sound_s (no silence from 0)
    dead_tail       the last tail_s are not frozen or silent
    hook_caption    a sidecar <stem>.srt's first cue starts by hook_caption_s;
                    SKIP with no sidecar (burnt-in captions need OCR)

Tall (9:16) renders add two more WARN-only rows:
    hook_text       <stem>.hook.json beside the file or in review-srt/ (the
                    vertcut sidecar) covers frame 0; WARN when it does not,
                    SKIP with no sidecar
    speech_onset    first speech by speech_onset_s, or a hook covers frame 0;
                    onset from --words, else the leading silence of the
                    detect pass (silence_noise_db)

Opt-in rows (VP-20), each SKIP until its input is given, all offline, all
working defaults calibrated on 2026-11-14 against 39 renders and proxies (none
9:16, no handheld clip, no real two-recording pair). A read that fails in the
colour or stabiliser row is a WARN row that says why, never an error that
drops the table:
    sync               with sync_ref (--sync-ref FILE, the recording this
                       file's sound came from), rpresolve.sync's offset and
                       drift of this file against it over several windows
                       (a tenth of the file each, 4 to 30 s). The offset is
                       the one gate-ready number of the three rows (exact to
                       0.1 ms on real speech): FAIL over sync_fail_frames (one
                       frame at the file's rate), WARN over sync_warn_frames
                       (half a frame). Drift is reported as its own value
                       and ADVISORY: it WARNs when the file drifts more than
                       half a frame end to end and never fails; WARN too when
                       the sound does not match the reference
    colour             with colour (--colour), ADVISORY: one ffmpeg decode
                       of every frame at colour_fps (1.5 a second), the Y
                       plane of the active picture with constant dark
                       letterbox and pillarbox bars masked out. FAIL over
                       colour_fail_pct of the picture at hard clipping (Y 252
                       and up, or 4 and under) in any frame; WARN over
                       colour_warn_pct above legal white (Y 235) in any
                       frame. The share sitting exactly at Y 235 (highlights a
                       grade clamps at legal white) is reported in `found`,
                       advisory, never warned: no threshold is calibrated.
                       The low side is reported, never warned (a night
                       scene sits near Y 16). `found` counts the frames read.
                       SKIP for an RGB or full-range file
    stabiliser         with stabiliser (--stabiliser), ADVISORY and never a
                       gate: residual shake. Global translation between
                       consecutive frames of stab_bursts (12) short bursts,
                       read to a fraction of a pixel by phase correlation on
                       a small grey picture of the decoded picture's own
                       aspect, read in its four corners (median per axis) so
                       a subject moving in the middle is not shake; the jerk
                       is frame-to-frame change of that shift in pixels of a stab_width-wide picture. The row
                       is the worst burst's median jerk, WARN over
                       stab_jerk_px (0.3, about 1.8 px at 1080p). A
                       locked-off or panning shot reads smooth; a hand-held
                       shot the stabiliser missed reads high, but no
                       handheld set has been run. Resolve's own stabiliser
                       settings cannot be read, so this judges the render,
                       not the setting

Picture rows, opt-in with picture (--picture), each SKIP until asked, all
offline. All three are WARN-only and advisory, and every threshold is an
UNCALIBRATED working default: no set of renders has been run against them,
so a WARN is a prompt to look. They take their own decodes and leave the
colour row's read alone. A read that fails is a WARN row that says why:
    gamut              one decode of every frame at picture_fps (1.5 a
                       second) at 4:4:4, the file's own codes, bars masked
                       as the colour row masks them. The share of the active
                       picture whose R'G'B' (BT.709 limited-range decode,
                       not clipped) has a channel more than gamut_tol (5
                       percent) under 0 or over 1; WARN over gamut_warn_pct
                       (1 percent) in any frame. The tolerance and share
                       follow EBU R 103 as remembered, UNVERIFIED against
                       its text. Reported without a verdict: the share with
                       Cb or Cr outside 16 to 240, and Lab chroma C* at the
                       50th and 90th percentile (the median frame's). SKIP
                       for an RGB or full-range file, a matrix tag other
                       than bt709 (untagged reads as bt709), or a PQ, HLG,
                       linear or log transfer
    noise              from the same decode: noise in flat areas, a standard
                       deviation in 8-bit Y codes (measure.flat_noise), the
                       median over the frames that have a flat area; WARN
                       over noise_warn_codes (4). Spatial only. Fine texture
                       on a flat tone reads as noise, a clean graphic reads
                       as none, and a lossy encode smooths noise, so the
                       number describes the render and says little about the
                       camera. SKIP when no frame has a flat area, and where
                       gamut skips for RGB or full range
    flicker            ffmpeg signalstats on every frame at the file's own
                       rate: |mean Y minus the mean of its two neighbours|,
                       the median in each flicker_win_s (1 s) window, the
                       worst window reported; WARN over flicker_warn_codes
                       (1, in 8-bit codes). A fade or one cut reads 0. A
                       beat slower than about 2 Hz barely registers, banding
                       that leaves the frame mean alone does not, and bars
                       dilute the number. A pixel format whose name ends in
                       a bit count over 16 (rgb48be, rgba64le) is not read
                       and gets the WARN row: that count is bits a pixel,
                       and the scale of its codes is not known

File rows, always on for a file with a picture. They read what is in the file,
where the rows above trust its header (a file cut off after its header keeps
the full duration there, and passed every other row):
    frame_count        the video packets ffprobe can read, counted. With an
                       expected count (--frames N, the edit's) the two must be
                       equal. Without one, against the file's own duration x
                       its nominal frame rate, +/- 1: FAIL when the file
                       holds fewer or more, WARN when the count fits the
                       average rate instead, or the container keeps no frame
                       count (.mkv, .ts: its length is its timestamps'), which
                       is a variable-rate file or dropped frames; --frames
                       settles it. Without --frames one lost frame is inside
                       the +/- 1. A last packet cut in half still counts:
                       decode and complete catch that file
    decode             ffmpeg decodes one frame at the start and the middle,
                       and from the end the header claims to the last packet,
                       stopping at the first error; FAIL names the point
    complete           QuickTime and MP4 only: every top-level box ends inside
                       the file, so one byte missing from the end fails. SKIP
                       for another container (an .mkv or .ts cut short between
                       two frames agrees with itself; only --frames catches it)
    fresh              with a render start (--started, epoch seconds or ISO
                       8601), the file's modified time must not be before
                       it: an older file of the same name is not this
                       render. SKIP without one. It trusts this machine's
                       clock against the file's

The three checks, the framemd5 decode and its seek points are ported in part
from samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md), file
src/utils/render_check.py at commit 075e1cbc86a39b0735262b7474bed676a449a52a.
That code takes the frame count from the header, which passed a truncated
file when run here, so this one counts packets; its record of the file before
the render start (src/utils/render_start.py) is not ported, a start time
stands in. The complete row, -xerror and the decode to the last packet are
this toolkit's own.

A row is {check, status, found, expected, source[, note]}; status is PASS,
FAIL, WARN or SKIP. WARN sorts after FAIL, counts on its own and never
changes the result status (or the exit code).
"""

import csv
import datetime
import json
import math
import os
import re
import struct
import subprocess

from . import cutlist, deliver, delivercheck as dc, safezone

PASS, FAIL, SKIP = dc.PASS, dc.FAIL, dc.SKIP
WARN = "WARN"

# Every threshold the table uses; override one with --set KEY=VALUE.
THRESHOLDS = {
    "duration_tol_s": 0.1,          # render vs. expected duration
    "black_min_s": 0.5,             # blackdetect d=
    "black_pix_th": 0.10,           # blackdetect pix_th=
    "freeze_min_s": 2.0,            # freezedetect d=
    "freeze_noise_db": -60.0,       # freezedetect n=
    "scdet_threshold": 10.0,        # scdet t=; a frame scoring this or more is a cut
    "scdet_tolerance": 0,           # cuts allowed either side of the shot list
    "true_peak_max_dbtp": -1.5,     # when the destination has no maximum
    "astats_peak_max_db": -0.1,     # overall sample peak; above it is clipping
    "astats_dc_max": 0.01,          # |DC offset|, full scale = 1.0
    "silence_min_s": 0.5,           # silencedetect d=
    "silence_noise_db": -50.0,      # silencedetect n=
    # Sound rows (VP-121); every one a working default until loudness-specs.md exists.
    "silence_cut_db": -60.0,        # 10 ms RMS under this is silence at a cut
    "silence_cut_frames": 2.0,      # a silence over this many frames across a cut warns
    "speech_pad_s": 0.2,            # padding on each speech span
    "speech_join_s": 0.5,           # word gaps under this join into one span
    "speech_rest_margin_lu": 6.0,   # warn when rest > speech - this
    "voice_bed_margin_lu": 6.0,     # warn when a speech span is under its bed + this
    "voice_bed_min_s": 0.7,         # shorter spans have no clean momentary reading
    "voice_bed_gap_s": 1.5,         # only gaps at least this long give the bed (a short one holds a voice's tail)
    "phone_hp_hz": 300.0,           # phone proxy high-pass
    "phone_drop_lu": 8.0,           # warn when the proxy's short-term max drops more than this
    "stems_lu_tol": 0.1,            # stems sum vs mix, integrated
    "stems_residual_db": -50.0,     # residual (mix minus stems) RMS ceiling
    # Offline rows (VP-23a, VP-20); every one a working default.
    "black_lead_start_s": 0.1,      # black starting this close to the head is leading black
    "black_lead_max_s": 2.0,        # leading black shorter than this is a fade-in: WARN
    "social_min_fps": 30.0,         # Instagram's stated minimum (decision 14)
    "social_fps_tol": 0.05,         # so 29.97 passes
    "safe_frames": 8.0,             # frames sampled for the safe-zone row
    "safe_top": safezone.PORTRAIT["top"],        # unsafe margin, fraction of height, from the top
    "safe_bottom": safezone.PORTRAIT["bottom"],  # ... from the bottom
    "safe_side": safezone.PORTRAIT["side"],      # ... fraction of width, each side
    "safe_edge_grad": 60.0,         # gradient (0-255) that counts as an edge
    "safe_persist_frac": 0.004,     # persistent-edge share of a margin that warns
    "hook_still_s": 1.0,            # portrait: a still or freeze from 0 this long is a WARN
    "hook_sound_s": 0.5,            # portrait: silence from 0 past this is a WARN
    "tail_s": 0.7,                  # portrait: the last this-many seconds frozen or silent
    "hook_caption_s": 1.5,          # portrait: the first sidecar cue should start by here
    "speech_onset_s": 1.0,          # tall: first speech by here, or a hook covers frame 0
    "sync_fail_frames": 1.0,        # sync: FAIL when the offset is over this many frames at the file's rate
    "sync_warn_frames": 0.5,        # sync: WARN over this many frames of offset, or of drift over the file
    "colour_fps": 1.5,              # colour: frames read a second, over the whole file
    "colour_warn_pct": 1.0,         # colour: WARN when this share of the active picture is over Y 235 in any frame
    "colour_fail_pct": 0.1,         # colour: FAIL when this share is at Y 252 and up, or 4 and under, in any frame
    "stab_bursts": 12.0,            # stabiliser: bursts of consecutive frames sampled
    "stab_burst_frames": 12.0,      # stabiliser: frames per burst
    "stab_width": 320.0,            # stabiliser: width of the grey picture the shift is read on
    "stab_jerk_px": 0.3,            # stabiliser: WARN over the worst burst's median jerk, px of stab_width
    # Picture rows (--picture); every one an uncalibrated working default, WARN-only.
    "picture_fps": 1.5,             # gamut, noise: frames read a second, over the whole file
    "gamut_tol": 0.05,              # gamut: R'G'B' may leave 0..1 by this much (EBU R 103 as remembered, unverified)
    "gamut_warn_pct": 1.0,          # gamut: WARN when this share of the active picture is outside it in any frame
    "noise_warn_codes": 4.0,        # noise: WARN over this flat-area standard deviation, 8-bit Y codes
    "flicker_win_s": 1.0,           # flicker: the window whose median is taken
    "flicker_warn_codes": 1.0,      # flicker: WARN over the worst window's median, 8-bit codes of mean Y
}


def parse_overrides(pairs, base=None):
    """['black_min_s=1', ...] -> a copy of base (default THRESHOLDS) with those set.
    Raises ValueError on an unknown key or a non-number."""
    out = dict(base or THRESHOLDS)
    for p in pairs or []:
        key, eq, val = str(p).partition("=")
        if not eq or key not in out:  # base's keys, so captionlint shares this
            raise ValueError(f"--set wants KEY=VALUE with KEY one of: {', '.join(sorted(out))} "
                             f"(got {p!r})")
        try:
            out[key] = float(val)
        except ValueError:
            raise ValueError(f"--set {key}: {val!r} is not a number")
    return out


def shot_count(path):
    """Shots in a shot-list CSV: its non-empty rows after the header."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]
    except OSError as e:
        raise dc.CheckError(f"cannot read the shot list {path}: {e}")
    if len(rows) < 2:
        raise dc.CheckError(f"{path} has no shots (a header row, then one row per shot).")
    return len(rows) - 1


def _row(name, ok, found, expected, note=None):
    r = dc._row(name, ok, found, expected, note)
    r["source"] = "ffmpeg"
    return r


# ---------------------------------------------------------------------------
# Parsers (ffmpeg's log, on stderr)
# ---------------------------------------------------------------------------

def parse_black(text):
    """[(start, end, duration)] from blackdetect."""
    return [(float(a), float(b), float(c)) for a, b, c in re.findall(
        r"black_start:(\S+) black_end:(\S+) black_duration:(\S+)", text)]


def parse_freeze(text):
    """[(start, duration)] from freezedetect. A freeze that runs to the end
    of the file prints only its start (duration None)."""
    out, start = [], None
    for m in re.finditer(r"freeze_start: (\S+)|freeze_duration: (\S+)", text):
        if m.group(1) is not None:
            if start is not None:
                out.append((start, None))
            start = float(m.group(1))
        elif start is not None:
            out.append((start, float(m.group(2))))
            start = None
    if start is not None:
        out.append((start, None))
    return out


def parse_scdet(text, threshold):
    """[time] of every frame whose scdet score is at or over threshold."""
    return [float(t) for s, t in re.findall(
        r"lavfi\.scd\.score: (\S+), lavfi\.scd\.time: (\S+)", text) if float(s) >= threshold]


def parse_silence(text):
    """[(start, duration)] from silencedetect; a gap that runs to the end
    has a start and no end line, so its duration is None."""
    gaps, start = [], None
    for m in re.finditer(r"silence_start: (\S+)|silence_end: \S+ \| silence_duration: (\S+)", text):
        if m.group(1) is not None:
            start = float(m.group(1))
        elif start is not None:
            gaps.append((start, float(m.group(2))))
            start = None
    if start is not None:
        gaps.append((start, None))
    return gaps


def parse_astats(text):
    """{peak_db, dc} from astats' Overall block; None for what it did not print."""
    i = text.rfind("] Overall")
    body = text[i:] if i >= 0 else ""

    def grab(label):
        m = re.search(label + r": (-?(?:inf|\d+(?:\.\d+)?(?:e-?\d+)?))", body)
        return float(m.group(1)) if m else None
    return {"peak_db": grab("Peak level dB"), "dc": grab("DC offset")}


# ---------------------------------------------------------------------------
# Sound rows (VP-121)
# ---------------------------------------------------------------------------

START_COLUMNS = ("start_s", "start", "in_s", "in", "time_s", "time", "cut_s")
ENV_WIN_S = 0.01      # the silence_at_cut envelope: 10 ms RMS, finer than audio-report's 100 ms
ENV_HALF_S = 0.5      # audio read either side of a cut
WD = " (working default)"
SYNC_SLACK_MS = 0.01  # sync reads whole samples (0.125 ms at 8 kHz); a frame-exact offset is not over its frame
CALIBRATED = "calibrated 2026-11-14 on 39 renders and proxies"
STEMS_PAD_SAMPLES = 2048   # a stem or mix this much longer than the others is codec padding


def _ar():
    """audioreport, which imports numpy: only the sound rows load it, so the
    rest of the table runs where numpy is missing."""
    from . import audioreport
    return audioreport


def _srow(name, status, found, expected, note=None):
    return {"check": name, "status": status, "found": found, "expected": expected,
            "source": "ffmpeg", **({"note": note} if note else {})}


def _np():
    try:
        import numpy
        return numpy
    except ImportError:
        return None


def shot_cuts(path):
    """Cut times from the start column of a shot-list CSV (the first shot's
    start is not a cut), or None when it has no such column. Raises
    CheckError on a start that is not a number."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]
    except OSError as e:
        raise dc.CheckError(f"cannot read the shot list {path}: {e}")
    head = [c.strip().lower() for c in rows[0]] if rows else []
    col = next((head.index(n) for n in START_COLUMNS if n in head), None)
    if col is None:
        return None
    try:
        starts = [float(r[col]) for r in rows[1:]]
    except (ValueError, IndexError):
        raise dc.CheckError(f"{path}: the {head[col]} column holds a value that is not seconds.")
    return sorted(starts)[1:]


def speech_spans(words, pad, join):
    """[(start, end)] of speech: words joined across gaps under `join`, then
    each span padded by `pad` (spans that then touch merge)."""
    spans = []
    for w in sorted(words, key=lambda w: (w["start"], w["end"])):
        if spans and w["start"] - spans[-1][1] < join:
            spans[-1][1] = max(spans[-1][1], w["end"])
        else:
            spans.append([w["start"], w["end"]])
    out = []
    for s, e in spans:
        s, e = max(0.0, s - pad), e + pad
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [tuple(x) for x in out]


def _ebur(path, chain=""):
    """(summary, [(t, M, S)]) of ebur128 after an optional filter chain."""
    proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-v", "verbose",
                    "-i", dc._src(path), "-map", "0:a:0", "-af",
                    chain + "ebur128=peak=true:framelog=verbose", "-f", "null", "-"],
                   dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError(f"ffmpeg could not measure {path}: {proc.stderr.strip()[-300:]}")
    return dc.parse_ebur128(proc.stderr), _ar().parse_framelog(proc.stderr)


def _max_short_term(frames):
    finite = [s for _, _, s in frames if s > _ar().NO_READING_LUFS]
    return max(finite) if finite else None


def _pcm(np, path, rate, ch, start=None, dur=None):
    """The first audio stream as float32 (n, ch) at rate, folded to ch channels."""
    cmd = [dc.FFMPEG, "-v", "error", "-nostdin"]
    cmd += ["-ss", f"{start:.3f}"] if start else []
    cmd += ["-t", f"{dur:.3f}"] if dur is not None else []
    cmd += ["-i", dc._src(path), "-map", "0:a:0", "-f", "f32le", "-ar", str(rate),
            "-ac", str(ch), "-"]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError(f"ffmpeg could not decode {path}: "
                            f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    return np.frombuffer(proc.stdout, "<f4").reshape(-1, ch)


def _rate_ch(path):
    try:
        i = _ar().audio_stream(path)
    except _ar().ReportError as e:
        raise dc.CheckError(str(e))
    return i["sample_rate"], i["channels"]


def _sound_lra(m):
    lra = m["lra_lu"]
    return _srow("lra", SKIP, f"{lra} LU", "reported, not checked", "loudness range from ebur128")


def _sound_true_peak_per_cut(path, cuts, dur, ceiling, note):
    if cuts is None:
        return _srow("true_peak_per_cut", SKIP, "no cut times", "cuts from --shots or scdet")
    # Cut times are seconds from the start of this file; any at or past its end are dropped.
    cuts = [c for c in sorted(cuts) if c > 0 and (not dur or c < dur)]
    edges = [0.0] + cuts + [dur or None]  # an unreadable duration leaves the last shot open-ended
    over, worst, unread, measured = [], None, [], 0
    for n, (a, b) in enumerate(zip(edges, edges[1:]), 1):
        if b is not None and b - a < 0.01:
            continue
        try:
            tp = _ar().loudness(path, 0, a, b)[0]["true_peak_dbtp"]
        except _ar().ReportError:
            tp = None
        if tp is None:  # a read that returned no peak is as unmeasured as a failed one
            unread.append(n)
            continue
        measured += 1
        if worst is None or tp > worst:
            worst = tp
        if tp > ceiling + 1e-9:
            over.append(f"shot {n} ({_at(a)} to {_at(b) if b is not None else 'the end'}): {tp} dBTP")
    shown = "; ".join(over[:3]) + (f" and {len(over) - 3} more" if len(over) > 3 else "")
    gone = f"shot {', '.join(map(str, unread))} unreadable" if unread else ""
    expected = f"each shot <= {ceiling:g} dBTP"
    if over:
        return _srow("true_peak_per_cut", FAIL, shown + (f"; {gone}" if gone else ""), expected, note)
    if unread:  # nothing measured is a FAIL like an unreadable duration; some measured is a WARN
        found = gone if not measured else f"{measured} shots, worst {worst} dBTP; {gone}"
        return _srow("true_peak_per_cut", WARN if measured else FAIL, found, expected, note)
    return _srow("true_peak_per_cut", PASS, f"{measured} shots, worst {worst} dBTP", expected, note)


def _sound_silence_at_cut(np, path, cuts, th, fps):
    if cuts is None:
        return _srow("silence_at_cut", SKIP, "no cut times", "cuts from --shots or scdet")
    rate, ch = _rate_ch(path)
    limit = th["silence_cut_frames"] / fps
    win = max(1, int(round(rate * ENV_WIN_S)))
    hits = []
    for n, t in enumerate(sorted(cuts), 1):
        t0 = max(0.0, t - ENV_HALF_S)
        x = _pcm(np, path, rate, ch, t0, 2 * ENV_HALF_S)
        k = len(x) // win
        if not k:
            continue
        w = x[:k * win].reshape(k, win, ch).astype(np.float64)
        rms = np.sqrt((w ** 2).mean(axis=1)).max(axis=1)
        quiet = 20 * np.log10(np.maximum(rms, 1e-12)) < th["silence_cut_db"]
        i = int((t - t0) / ENV_WIN_S)
        if not (0 <= i < k and quiet[i]):
            continue
        lo = hi = i
        while lo > 0 and quiet[lo - 1]:
            lo -= 1
        while hi < k - 1 and quiet[hi + 1]:
            hi += 1
        length = (hi - lo + 1) * ENV_WIN_S
        if length > limit + 1e-9:
            hits.append(f"cut {n} at {_at(t)}: {length * 1000:.0f} ms under {th['silence_cut_db']:g} dBFS")
    shown = "; ".join(hits[:3]) + (f" and {len(hits) - 3} more" if len(hits) > 3 else "")
    return _srow("silence_at_cut", WARN if hits else PASS, shown if hits else "none",
                 f"no silence over {th['silence_cut_frames']:g} frames across a cut{WD}",
                 f"{ENV_WIN_S * 1000:g} ms RMS envelope, loudest channel, {fps:g} fps")


def load_words(path):
    """Word dicts from an mlx_whisper word-level JSON; raises CheckError."""
    try:
        return cutlist.load_words(path)
    except (OSError, json.JSONDecodeError) as e:
        raise dc.CheckError(f"cannot read the words file {path}: {e}")


def _masked_lufs(path, spans, inside):
    """Integrated LUFS of the stream with the spans kept (inside) or muted
    (not inside). The mute is digital silence, which ebur128's gate drops.
    shortcut: the spans ride in one filter argument, fine for hours of speech,
    not for tens of thousands of spans."""
    expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in spans)
    mute = f"not({expr})" if inside else expr
    summary, _ = _ebur(path, f"volume=0:enable='{mute}',")
    return summary["integrated_lufs"]


def _sound_speech_vs_rest(path, words, th):
    if words is None:
        return _srow("speech_vs_rest", SKIP, "no word file", "a word JSON (--words)")
    spans = speech_spans(words, th["speech_pad_s"], th["speech_join_s"])
    speech = _masked_lufs(path, spans, True)
    rest = _masked_lufs(path, spans, False)
    margin = th["speech_rest_margin_lu"]
    expected = f"rest <= speech - {margin:g} LU{WD}"
    found = f"speech {speech} LUFS, rest {rest} LUFS ({len(spans)} spans)"
    if speech is None or speech <= -70.0:
        return _srow("speech_vs_rest", SKIP, found, expected, "no speech loudness to compare")
    louder = rest is not None and rest > -70.0 and rest > speech - margin + 1e-9
    return _srow("speech_vs_rest", WARN if louder else PASS, found, expected,
                 f"words joined across gaps under {th['speech_join_s']:g}s, padded {th['speech_pad_s']:g}s")


VOICE_TAIL_S = 0.1  # a short gap is read from this long after the previous voice (its padding already holds 0.2 s)
ONSET_S = 0.3       # ... to this long before the next voice (a breath or onset comes ahead of its word)


def _sound_voice_vs_bed(frames, words, th):
    """PRI-22: per speech span, the voice against the room's bed. The
    momentary loudness (400 ms) of each span is its median over the frames
    wholly inside it. The bed is read on each side of the span from the gap
    that touches it: a gap of at least voice_bed_gap_s is read whole (its
    median); a shorter one by the median of its interior, from VOICE_TAIL_S
    after the previous voice to ONSET_S before the next, when 0.4 s or more
    remains. The span takes the louder bed of the sides that can be read. When
    neither side can, it takes the nearest gap of voice_bed_gap_s or more in
    time (the louder when two are equally near), walking outward past the
    unreadable ones. A span with no signal at all in its frames is named "no
    voice here: check the transcript timing" and WARNs. WARN names every span
    under the margin; SKIP when no gap is long enough to read.
    shortcut: a mix has no bed track, so a bed that ducks under the voice
    reads louder in the gaps than it is. Looser than the rule before this
    one in one case: music that lives only in gaps too short to read, on a
    span whose other side also cannot be read and which sits nearer a quiet
    long gap. Stems would give the bed itself."""
    margin = th["voice_bed_margin_lu"]
    expected = f"each speech span >= its bed + {margin:g} LU{WD}"
    if words is None:
        return _srow("voice_vs_bed", SKIP, "no word file", "a word JSON (--words)")
    floor, need, gap_min = _ar().NO_READING_LUFS, th["voice_bed_min_s"], th["voice_bed_gap_s"]

    def level(a, b):  # median M of the frames whose 400 ms window lies in [a, b]
        v = sorted(m for t, m, _ in frames if a + 0.4 <= t <= b and m > floor)
        return v[len(v) // 2] if len(v) >= max(3, int(need * 10) - 4) else None

    end = max((t for t, _, _ in frames), default=0.0)

    def silent(a, b):  # a span past the audio, or frames wholly inside [a, b] nine in ten no signal
        if a >= end:
            return True
        v = [m for t, m, _ in frames if a + 0.4 <= t <= b]
        return len(v) >= 3 and sum(m <= floor for m in v) >= 0.9 * len(v)

    spans = speech_spans(words, th["speech_pad_s"], th["speech_join_s"])
    edges = [0.0] + [x for sp in spans for x in sp] + [end]
    gaps = [(edges[i], edges[i + 1]) for i in range(0, len(edges) - 1, 2)]  # gap i precedes span i
    long_bed = [level(a, b) if b - a >= gap_min else None for a, b in gaps]
    beds = sorted(x for x in long_bed if x is not None)
    if not beds:
        return _srow("voice_vs_bed", SKIP, f"not measurable: no gap of {gap_min:g}s or more", expected,
                     f"the bed is read in gaps of at least {gap_min:g}s; a mix with no such room tone has none to read")
    longs = [j for j, x in enumerate(long_bed) if x is not None]

    def nearest(i):  # the bed of the long gap nearest span i in time, the louder on a tie
        def dist(j):  # gap j lies before span i when j <= i
            return spans[i][0] - gaps[j][1] if j <= i else gaps[j][0] - spans[i][1]
        d = min(dist(j) for j in longs)
        return max(long_bed[j] for j in longs if abs(dist(j) - d) < 1e-9)

    def side(j):  # the bed from gap j, the one that touches the span; None when it cannot be read
        if long_bed[j] is not None:
            return long_bed[j]
        a, b = gaps[j]
        if b - a - VOICE_TAIL_S - ONSET_S >= 0.4:
            return level(a + VOICE_TAIL_S, b - ONSET_S)
        return None

    bad, read, empty = [], 0, []
    for i, (a, b) in enumerate(spans):
        voice = level(a, b)
        if voice is None:
            if silent(a, b):
                empty.append(f"{_at(a)} to {_at(b)} no voice here: check the transcript timing")
            continue
        read += 1
        near = [x for x in (side(i), side(i + 1)) if x is not None]
        bed = max(near) if near else nearest(i)
        gap = round(voice - bed, 1)
        if gap < margin - 1e-9:
            bad.append(f"{_at(a)} to {_at(b)} voice {gap:+g} LU over its bed")
    if not read and not empty:
        return _srow("voice_vs_bed", SKIP, f"0 of {len(spans)} spans readable", expected,
                     f"each span needs {need:g}s of clean frames")
    found = "; ".join(bad[:5]) + (f"; +{len(bad) - 5} more" if len(bad) > 5 else "")
    found = "; ".join(x for x in (found, "; ".join(empty[:5]) + (f"; +{len(empty) - 5} more" if len(empty) > 5 else "")) if x) or f"{read} spans clear of their bed"
    return _srow("voice_vs_bed", WARN if bad or empty else PASS, found, expected,
                 f"{read} of {len(spans)} spans read, each against the louder bed of the gaps beside it, "
                 f"or the nearest of {len(beds)} gap(s) of {gap_min:g}s or more "
                 f"(file median {beds[(len(beds) - 1) // 2]:g} LUFS)")


def _sound_phone_proxy(path, full_frames, th):
    full = _max_short_term(full_frames)
    expected = f"drop <= {th['phone_drop_lu']:g} LU{WD}"
    note = f"mono, high-pass {th['phone_hp_hz']:g} Hz, max short-term"
    if full is None:
        return _srow("phone_proxy", SKIP, "shorter than 3 s", expected, note)
    _, frames = _ebur(path, f"aformat=channel_layouts=mono,highpass=f={th['phone_hp_hz']:g},")
    phone = _max_short_term(frames)
    phone_v = phone if phone is not None else _ar().NO_READING_LUFS
    drop = round(full - phone_v, 1)
    return _srow("phone_proxy", WARN if drop > th["phone_drop_lu"] + 1e-9 else PASS,
                 f"{drop:g} LU drop (mix {full} LUFS, phone {'none' if phone is None else phone})",
                 expected, note)


def _sound_stems_sum(np, path, stems, mix_lufs, th):
    if not stems:
        return _srow("stems_sum", SKIP, "no stems", "stems (--stems a.wav b.wav ...)")
    rate, ch = _rate_ch(path)
    # shortcut: the mix and every stem are held in memory (about 1.4 GB per hour of
    # stereo 48 kHz, doubled by the sum); chunk the read before checking a feature film.
    mix = _pcm(np, path, rate, ch)
    parts = [_pcm(np, s, rate, ch) for s in stems]
    n = min(len(mix), *(len(p) for p in parts))
    total = np.zeros((n, ch), dtype=np.float64)
    for p in parts:
        total += p[:n]
    cmd = [dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-f", "f32le", "-ar", str(rate),
           "-ac", str(ch), "-i", "-", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"]
    proc = subprocess.run(cmd, input=total.astype("<f4").tobytes(), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError("ffmpeg could not measure the stems sum: "
                            + proc.stderr.decode(errors="replace").strip()[-300:])
    summed = dc.parse_ebur128(proc.stderr.decode(errors="replace"))["integrated_lufs"]
    resid = float(np.sqrt(((mix[:n].astype(np.float64) - total) ** 2).mean())) if n else 0.0
    resid_db = round(20 * np.log10(resid), 1) if resid > 0 else -120.0
    diff = None if summed is None or mix_lufs is None else round(abs(summed - mix_lufs), 2)
    ok = diff is not None and diff <= th["stems_lu_tol"] + 1e-9 and resid_db <= th["stems_residual_db"]
    short = max(len(mix), *(len(p) for p in parts)) - n
    ok = ok and short <= STEMS_PAD_SAMPLES  # more than codec padding missing: not the same length
    return _srow("stems_sum", PASS if ok else FAIL,
                 f"sum {summed} LUFS vs mix {mix_lufs} LUFS (diff {diff} LU), residual {resid_db} dBFS",
                 f"diff <= {th['stems_lu_tol']:g} LU and residual <= {th['stems_residual_db']:g} dBFS{WD}",
                 f"{len(stems)} stems, residual is RMS" + (f", lengths differ by {short} samples" if short else ""))


def _sound_rows(path, m, frames, th, cuts, cuts_from, words, stems, ceiling, fps, dur):
    """The VP-121 rows for a file with audio. m: the loudness dict; frames: the
    ebur128 framelog from the same pass (None without numpy)."""
    np = _np()
    rows = [_sound_lra(m)]
    if np is None:  # audioreport, which these rows read, imports numpy
        return rows + [_srow(n, SKIP, "needs numpy", "numpy installed") for n in
                       ("true_peak_per_cut", "silence_at_cut", "speech_vs_rest", "voice_vs_bed",
                        "phone_proxy", "stems_sum")]
    rows.append(_sound_true_peak_per_cut(path, cuts, dur, ceiling, cuts_from))
    rows.append(_sound_silence_at_cut(np, path, cuts, th, fps))
    rows.append(_sound_speech_vs_rest(path, words, th))
    rows.append(_sound_voice_vs_bed(frames, words, th))
    rows.append(_sound_phone_proxy(path, frames, th))
    rows.append(_sound_stems_sum(np, path, stems, m["integrated_lufs"], th))
    return rows


def _at(seconds):
    return f"{seconds:.2f}s"


def _is_social(dest):
    return bool(dest) and (dest.get("aspect") == "9x16" or str(dest.get("key", "")).startswith("social"))


def _social_fps(streams, dest, th):
    expected = f">= {th['social_min_fps']:g} fps{WD}"
    if not _is_social(dest):
        return _srow("social_fps", SKIP, "not a social destination", expected, "give --dest social_9x16")
    r = next((dc.rate(s.get("avg_frame_rate")) for s in streams if s.get("codec_type") == "video"
              and dc.rate(s.get("avg_frame_rate"))), None)
    if r is None:
        return _srow("social_fps", SKIP, "no video frame rate", expected)
    fps = float(r)
    bad = fps < th["social_min_fps"] - th["social_fps_tol"]
    return _srow("social_fps", WARN if bad else PASS, f"{dc.fmt_rate(r)} fps", expected,
                 "Instagram states a 30 fps minimum; capture stays at the house rate, conform only if a post is rejected")


def _sha256_row(path, want):
    got = dc.file_sha256(path)
    if want is None:
        return _srow("sha256", SKIP, got, "reported (--sha256 HEX to assert)")
    ok = got == want.strip().lower()
    return _srow("sha256", PASS if ok else FAIL, got, want.strip().lower())


SAFE_W, SAFE_H = 270, 480


def _safe_zone(np, path, dest, th, dur, streams):
    expected = f"persistent edges <= {th['safe_persist_frac']:g} of each margin{WD}"
    if not _is_social(dest):
        return _srow("safe_zone", SKIP, "not a social destination", expected, "give --dest social_9x16")
    v = next((x for x in streams if x.get("codec_type") == "video"), None)
    if v is None or not dur:
        return _srow("safe_zone", SKIP, "no video", expected)
    if not safezone.tall(v.get("width") or 0, v.get("height") or 0):  # the margins are 9:16 numbers
        return _srow("safe_zone", SKIP, f"{v.get('width')}x{v.get('height')} is not 9:16 portrait", expected)
    if np is None:
        return _srow("safe_zone", SKIP, "needs numpy", expected)
    # shortcut: fps= decodes the whole file to sample frames; seek per sample for long renders.
    n = int(th["safe_frames"])
    proc = subprocess.run(
        [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-i", dc._src(path), "-map", "0:v:0",
         "-vf", f"fps={n}/{dur},scale={SAFE_W}:{SAFE_H}:flags=area,format=gray", "-frames:v", str(n),
         "-f", "rawvideo", "-"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError("ffmpeg could not sample frames: "
                            + proc.stderr.decode(errors="replace").strip()[-300:])
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    frames = raw[:len(raw) // (SAFE_W * SAFE_H) * SAFE_W * SAFE_H].reshape(-1, SAFE_H, SAFE_W)
    frames = [f.astype(np.int16) for f in frames if int(f.max()) - int(f.min()) >= 20]  # drop flat frames
    if len(frames) < 3:
        return _srow("safe_zone", SKIP, f"{len(frames)} usable frames", expected, "needs 3 non-flat frames")
    persist = None
    for f in frames:
        g = np.abs(np.diff(f, axis=1))[:-1, :] + np.abs(np.diff(f, axis=0))[:, :-1]
        e = g > th["safe_edge_grad"]
        persist = e if persist is None else persist & e
    top, bot = int(SAFE_H * th["safe_top"]), int(SAFE_H * (1 - th["safe_bottom"]))
    side = int(SAFE_W * th["safe_side"])
    w = persist.shape[1]
    bands = {"top": persist[:top], "bottom": persist[bot:], "left": persist[:, :side],
             "right": persist[:, w - side:]}
    frac = {k: (float(v.mean()) if v.size else 0.0) for k, v in bands.items()}
    over = [k for k, v in frac.items() if v > th["safe_persist_frac"]]
    return _srow("safe_zone", WARN if over else PASS,
                 ", ".join(f"{k} {v:.4f}" for k, v in frac.items()), expected,
                 f"{len(frames)} frames; margins top {th['safe_top']:g}, bottom {th['safe_bottom']:g}, "
                 f"sides {th['safe_side']:g}; working defaults wider than the pages' 150/400 or 90/330 px, VP-114 measures on a device" + (f"; over in {', '.join(over)}" if over else ""))


def _frame_rate(streams):
    """The first video stream's frame rate, or 25 when it has none."""
    from fractions import Fraction
    v = next((x for x in streams if x.get("codec_type") == "video"), {})
    try:
        r = float(Fraction(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0"))
    except (ValueError, ZeroDivisionError):
        r = 0.0
    return r if r > 0 else 25.0


def _sync_row(path, sync_ref, th, has_audio, streams=(), dur=None):
    fps = _frame_rate(streams)
    frame_ms = 1000.0 / fps
    expected = (f"offset within {th['sync_fail_frames']:g} frame ({th['sync_fail_frames'] * frame_ms:.1f} ms at "
                f"{fps:g} fps), WARN over {th['sync_warn_frames']:g}; drift over the file WARN over "
                f"{th['sync_warn_frames']:g} frame{WD}")
    if sync_ref is None:
        return _srow("sync", SKIP, "no reference", expected, "give --sync-ref FILE")
    if not has_audio:
        return _srow("sync", SKIP, "no audio stream", expected)
    if _np() is None:
        return _srow("sync", SKIP, "needs numpy", expected)
    from . import sync as rpsync
    # windows a tenth of the file long (4 to 30 s) give a head, a tail and at least two between
    window_s = min(rpsync.WINDOW_S, max(4.0, (dur or 0) / 10.0))
    try:
        r = rpsync.measure(sync_ref, path, fps=fps, window_s=window_s)
    except (rpsync.SyncError, OSError, ValueError) as e:  # a bad reference must not hide every other row
        return _srow("sync", WARN, "not measured", expected, str(e))
    if not r["match"]:
        return _srow("sync", WARN, "no match", expected,
                     "; ".join(r["reasons"][:2]) or "the sound does not line up with the reference")
    ms = r["offset_s"] * 1000
    drift = r.get("drift") or {}
    found = f"{ms:+.1f} ms ({ms / frame_ms:+.2f} frames)"
    if drift:
        found += f", drift {drift['over_overlap_ms']:+.1f} ms over {drift['span_s']:g} s"
    else:
        found += ", drift not measured"
    drifted = abs(drift.get("over_overlap_frames") or 0) > th["sync_warn_frames"] or bool(drift.get("exceeds"))
    note = (f"{len(r['windows'])} windows of {window_s:g} s; offset is gate-ready (exact to 0.1 ms on real "
            f"speech, {CALIBRATED}); drift is advisory, never fails, and needs a real two-recording pair "
            "to settle" + ("" if drift else f"; {r.get('drift_note', 'one window only')}"))
    if abs(ms) > th["sync_fail_frames"] * frame_ms + SYNC_SLACK_MS:
        status = FAIL
    elif abs(ms) > th["sync_warn_frames"] * frame_ms + SYNC_SLACK_MS or drifted:
        status = WARN
    else:
        status = PASS
    return _srow("sync", status, found, expected, note)


def _colour_row(path, colour, th, has_video):
    expected = (f"under {th['colour_fail_pct']:g}% of the active picture at hard clipping (Y 252 and up, "
                f"or 4 and under) in any frame, under {th['colour_warn_pct']:g}% above legal white "
                f"(Y 235){WD}")
    if not colour:
        return _srow("colour", SKIP, "not run", expected, "give --colour")
    if not has_video:
        return _srow("colour", SKIP, "no video stream", expected)
    if _np() is None:
        return _srow("colour", SKIP, "needs numpy", expected)
    from . import measure as rpmeasure
    try:
        tags = rpmeasure.probe(path)["tags"]
        if rpmeasure.is_rgb_source(tags.get("pix_fmt")) or tags.get("color_range") == "pc":
            return _srow("colour", SKIP, "legal range not applicable", expected,
                         "an RGB or full-range file has no 16-235 range to judge")
        m = rpmeasure.luma_pass(path, fps=th["colour_fps"])
    except (rpmeasure.MeasureError, OSError, ValueError, KeyError) as e:
        # a bad read must not discard the table: say why this row did not run
        return _srow("colour", WARN, "not read", expected, str(e))
    w = m["worst"]
    over = [d for d in m["per_frame"] if d["over_235_pct"] > th["colour_warn_pct"]]
    found = (f"worst frame {w['over_235_pct']:.2f}% over Y 235, {w['at_235_pct']:.2f}% exactly at Y 235, "
             f"hard clip {w['hard_high_pct']:.2f}% high "
             f"and {w['hard_low_pct']:.2f}% low; {m['frames']} frames read"
             + (f"; {w['bar_hot_px']} px over Y 235 inside the masked bars" if w["bar_hot_px"] else ""))
    note = (f"{m['frames']} frames at {m['fps']:g} a second, one pass; {len(over)} over {th['colour_warn_pct']:g}%"
            f"{', first at ' + _at(over[0]['t']) if over else ''}; low side reported, not warned: "
            f"worst frame {w['under_16_pct']:.1f}% under Y 16, Y {w['ymin']} to {w['ymax']}; "
            + (f"bars masked (top {m['bars'][0]}, bottom {m['bars'][1]}, left {m['bars'][2]}, "
               f"right {m['bars'][3]} px); " if any(m["bars"]) else "")
            + (f"{w['bar_hot_px']} px over Y 235 sit inside the masked bars; " if w["bar_hot_px"] else "")
            + f"advisory, {CALIBRATED}")
    bad = max(w["hard_high_pct"], w["hard_low_pct"]) > th["colour_fail_pct"]
    # a hot pixel hidden in a masked bar (subtitles at code 255) is never a clean pass
    return _srow("colour", FAIL if bad else WARN if over or w["bar_hot_px"] else PASS, found, expected, note)


PRIVATE_KEY = re.compile(r"location|gps|iso6709|serial|artist|author|creator|owner|comment", re.I)
# A camera's id is the body's, shared by every original and proxy it wrote: only a delivery should not hold it.
CAMERA_ID_KEY = re.compile(r"camera[\w. -]*(unique|uuid|uid|ident)|camera[ _.-]?id(?![a-z])", re.I)
CAMERA_NAME_KEY = re.compile(r"camera[ _.-]?name", re.I)  # a person's name goes here; a one-letter label (A, B) does not
LENS_FACING = {"back", "front"}  # a phone's camera.identifier names the lens, not the body
PRIVATE_VALUE = re.compile(r"(?:/Users/|/home/|/Volumes/|[A-Za-z]:\\Users\\)|[\w.+-]+@[\w-]+\.[\w.-]+")


def _privacy_row(info, delivery=False):
    """The metadata half of the privacy pass (VP-20). Reads the container and
    stream tags ffprobe already gave: a location or GPS tag, a serial number,
    an artist, author, creator, owner or comment field, a camera's unique id
    or its name (unless a label of one or two characters), or any tag whose value
    holds a home-folder path or an email address. Names the tags, never their
    values, so the report itself carries nothing private. The camera id and
    name rules apply to a delivery only (delivery: a destination was given); a
    camera original or proxy carries its body's id by design. WARN, never FAIL: a
    credit may be wanted. The frame pass at one frame per second is a look, not
    this row."""
    expected = "no location, serial, personal-name, path or email tag (working default list)"
    where = [("format", (info.get("format") or {}).get("tags") or {})]
    where += [(f"{s.get('codec_type', 'stream')} {s.get('index', '')}".strip(), s.get("tags") or {})
              for s in info.get("streams") or []]
    hits, read = [], 0
    for place, tags in where:
        for k, v in tags.items():
            read += 1
            v = str(v).strip()
            cam = delivery and (CAMERA_ID_KEY.search(k) and v.lower() not in LENS_FACING
                                or CAMERA_NAME_KEY.search(k) and len(v) > 2)
            if v and (PRIVATE_KEY.search(k) or PRIVATE_VALUE.search(v) or cam):
                hits.append(f"{place}: {k}")
    return _srow("privacy", WARN if hits else PASS,
                 "; ".join(hits[:6]) + (f"; +{len(hits) - 6} more" if len(hits) > 6 else "")
                 if hits else f"{read} tags read, none private", expected,
                 "metadata only (ffprobe tags, values not printed); the one-frame-per-second look "
                 "at the picture stays a person's"
                 + ("" if delivery else "; camera id and name rules apply to deliveries: pass --dest to check them"))


def parse_when(text):
    """A render start as epoch seconds: a number, or ISO 8601 ('2026-01-02T15:04:05', local time
    unless it carries an offset or a Z). Raises ValueError."""
    try:
        t = float(text)
        if math.isfinite(t):  # inf and nan fall through and are refused below
            return t
    except ValueError:
        pass
    try:
        return datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise ValueError(f"a render start wants epoch seconds or an ISO 8601 time, not {text!r}")


def _decode_problem(path, seek, to_end=False):
    """Why no frame decodes at `seek` seconds, or None: one frame, or with to_end every frame
    from there on, so a last packet cut in half is read. -xerror stops ffmpeg at a decoding
    error it would otherwise skip and exit 0. framemd5 prints one line per decoded frame, so
    silence is a failure too."""
    proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-ss", f"{seek:.6f}",
                    "-i", dc._src(path), "-map", "0:v:0"] + ([] if to_end else ["-frames:v", "1"])
                   + ["-f", "framemd5", "-"], dc.READ_TIMEOUT_S)
    if proc.returncode == 0 and any(ln and not ln.startswith("#") for ln in proc.stdout.splitlines()):
        return None
    return (proc.stderr.strip().splitlines() or ["no frame came out"])[0][:200]


def _cut_short(path):
    """For a QuickTime or MP4 file, what ends past the end of the file ('' when nothing does);
    None for another kind of file. A box says its own size, so a file cut short says so."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            head = f.read(16)
            n, kind = struct.unpack(">I4s", head[:8])
            if pos == 0 and kind not in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
                return None
            if n == 1 and len(head) == 16:
                n = struct.unpack(">Q", head[8:])[0]
            if n < 8:  # 0 runs to the end of the file; anything else this small is not a box
                break
            if pos + n > size:
                return f"the file ends {pos + n - size} bytes before its {kind.decode('latin-1')} box does"
            pos += n
    return ""


def _stamp(t):
    return datetime.datetime.fromtimestamp(t).isoformat(sep=" ", timespec="seconds")


def _file_rows(path, info, vid, expected_frames, started):
    """frame_count, decode, complete and fresh (see the module docstring)."""
    rows = []
    if not vid:
        rows += [_row(n, None, "no video stream", "-") for n in ("frame_count", "decode")]
    else:
        fps = dc.rate(vid.get("r_frame_rate")) or dc.rate(vid.get("avg_frame_rate"))
        dur = dc.duration(info, path)
        claimed = round(dur * fps) if dur and fps else None
        # shortcut: counts packets, one a frame for H.264, HEVC and ProRes; count decoded frames
        # (-count_frames) if a codec that splits a frame over packets shows up
        proc = dc._run([dc.FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=nb_read_packets", "-of", "default=nw=1:nk=1",
                        dc._src(path)], dc.READ_TIMEOUT_S)
        counted = next((int(x) for x in proc.stdout.split() if x.isdigit()), None)
        if counted is None:
            rows.append(_row("frame_count", False, "frames could not be counted: "
                             + (proc.stderr.strip()[-200:] or "no answer"), "a countable video stream"))
        elif expected_frames is not None:
            rows.append(_row("frame_count", counted == expected_frames, f"{counted} frames",
                             f"{expected_frames} frames (given)"))
        elif claimed is None:
            rows.append(_row("frame_count", None, f"{counted} frames", "an expected count (--frames)",
                             "no duration or frame rate to compare"))
        else:
            r = _row("frame_count", abs(counted - claimed) <= 1, f"{counted} frames",
                     f"{claimed} frames +/- 1 ({dur:.3f}s at {float(fps):g} fps)")
            avg = dc.rate(vid.get("avg_frame_rate"))
            if r["status"] == FAIL and avg and abs(counted - round(dur * avg)) <= 1:
                r.update(status=WARN, note="the count fits the average rate, not the nominal one: a "
                         "variable-rate file, or frames dropped; --frames N settles it")
            elif r["status"] == FAIL and not vid.get("nb_frames"):
                r.update(status=WARN, note="this container keeps no frame count and its length is its "
                         "timestamps': a variable-rate file, or frames dropped; --frames N settles it")
            rows.append(r)
        points = [("start", 0.0)]
        if claimed and claimed > 1:
            # Half a frame early, so rounding cannot skip past the frame; a length that comes
            # from duration x rate may be one frame too long.
            points += [("middle", max(0.0, float((claimed // 2 - 0.5) / fps))),
                       ("end", max(0.0, float((claimed - 2.5) / fps)))]
        bad = [f"{label}: {why}" for label, why in
               ((label, _decode_problem(path, t, label == "end")) for label, t in points) if why]
        rows.append(_row("decode", not bad, "; ".join(bad) or "a frame decodes at the "
                         + ", ".join(label for label, _ in points),
                         "a frame decodes at the start, middle and end"))
    short = _cut_short(path)
    rows.append(_row("complete", None if short is None else not short,
                     "not a QuickTime or MP4 file" if short is None else short or "every box ends inside the file",
                     "every box ends inside the file"))
    if started is None:
        rows.append(_row("fresh", None, "no render start", "a render start (--started)"))
    else:
        # shortcut: trusts this machine's clock against the file's modified time; if a file
        # server's clock is off, record the file's size and time before the render and compare
        m = os.path.getmtime(path)
        rows.append(_row("fresh", m >= started, f"written {_stamp(m)}",
                         f"not before the render start, {_stamp(started)}",
                         None if m >= started else "an older file of the same name, not this render"))
    return rows


def _parabola(lo, mid, hi):
    """Where a parabola through three neighbouring samples peaks, as an
    offset from the middle one (-0.5..0.5); 0 on a flat or upward fit."""
    d = lo - 2 * mid + hi
    return 0.5 * (lo - hi) / d if d < -1e-12 else 0.0


def _shift(np, a, b):
    """(dx, dy) translation of b against a in pixels, to a fraction of one:
    phase correlation on Hann-windowed pictures, the spectrum low-passed
    (sigma 0.05 cycles a pixel) so noise does not flatten the peak, and a
    parabola through the peak and its neighbours. Within 0.02 px on
    synthetic shifts up to 3 px."""
    h, w = a.shape
    win = np.outer(np.hanning(h), np.hanning(w))
    f = np.fft.fft2((a - a.mean()) * win) * np.conj(np.fft.fft2((b - b.mean()) * win))
    f = f / (np.abs(f) + 1e-9)
    f = f * np.exp(-(np.fft.fftfreq(w)[None, :] ** 2 + np.fft.fftfreq(h)[:, None] ** 2) / (2 * 0.05 ** 2))
    c = np.fft.ifft2(f).real
    y, x = np.unravel_index(int(c.argmax()), c.shape)
    dx = _parabola(c[y, (x - 1) % w], c[y, x], c[y, (x + 1) % w])
    dy = _parabola(c[(y - 1) % h, x], c[y, x], c[(y + 1) % h, x])
    return (x - w if x > w // 2 else x) + dx, (y - h if y > h // 2 else y) + dy


STAB_CORNER = 0.4  # each corner region is this share of the picture's width and height


def _corner_regions(h, w):
    rh, rw = int(h * STAB_CORNER), int(w * STAB_CORNER)
    return [(slice(y, y + rh), slice(x, x + rw)) for y in (0, h - rh) for x in (0, w - rw)]


def _texture(np, a):
    """Std of the picture averaged in 4x4 blocks: structure survives, sensor noise
    on a flat wall does not, so a flat corner reads as flat whatever its noise."""
    h, w = a.shape[0] // 4, a.shape[1] // 4
    return float(a[:h * 4, :w * 4].reshape(h, 4, w, 4).mean(axis=(1, 3)).std())


def _shift_corners(np, a, b, rs):
    """(dx, dy) of b against a, read in the regions rs and the median taken per
    axis: a subject that moves in the middle of the picture does not read as camera
    shake, and a shake that moves the whole picture still does."""
    return tuple(np.median(np.array([_shift(np, a[r], b[r]) for r in rs]), axis=0))


def _stab_row(np, path, stabiliser, th, dur, streams):
    expected = (f"worst burst's median jerk <= {th['stab_jerk_px']:g} px of {th['stab_width']:g} "
                f"(about {th['stab_jerk_px'] * 1920 / th['stab_width']:.1f} px at 1080p), advisory{WD}")
    if not stabiliser:
        return _srow("stabiliser", SKIP, "not run", expected, "give --stabiliser")
    v = next((x for x in streams if x.get("codec_type") == "video"), None)
    if v is None or not dur or not v.get("width") or not v.get("height"):
        return _srow("stabiliser", SKIP, "no video", expected)
    if np is None:
        return _srow("stabiliser", SKIP, "needs numpy", expected)
    from . import measure as rpmeasure
    try:
        pic = rpmeasure.probe(path)  # the decoded picture, Frame Cropping and rotation applied
        w = int(th["stab_width"])
        h = max(16, int(round(w * pic["height"] / pic["width"] / 2)) * 2)  # its aspect, not the stream's
        bursts, n = int(th["stab_bursts"]), int(th["stab_burst_frames"])
        jerks = []
        for i in range(bursts):
            t = max(0.0, (dur - 1.0) * (i + 0.5) / bursts)
            proc = subprocess.run(
                [dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{t:.3f}",
                 "-i", dc._src(path), "-map", "0:v:0", "-vf", f"scale={w}:{h}:flags=area,format=gray",
                 "-frames:v", str(n), "-f", "rawvideo", "-"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=dc.READ_TIMEOUT_S)
            if proc.returncode != 0:
                raise dc.CheckError("ffmpeg could not sample frames: "
                                    + proc.stderr.decode(errors="replace").strip()[-300:])
            fr = np.frombuffer(proc.stdout, dtype=np.uint8)
            fr = fr[:len(fr) // (w * h) * w * h].reshape(-1, h, w).astype(np.float64)
            if len(fr) < 4 or min(_texture(np, f) for f in fr) < 2.0:  # too short or flat to read
                continue
            # a corner with no texture of its own has nothing to measure: leave it out, and
            # with fewer than two left read the whole picture, never a zero from a flat wall
            rs = [r for r in _corner_regions(h, w) if min(_texture(np, f[r]) for f in fr) >= 2.0]
            shifts = np.array([_shift_corners(np, a, b, rs) if len(rs) >= 2 else _shift(np, a, b)
                               for a, b in zip(fr[:-1], fr[1:])])
            jerks.append(float(np.median(np.hypot(*np.diff(shifts, axis=0).T))))
    except (rpmeasure.MeasureError, dc.CheckError, subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        return _srow("stabiliser", WARN, "not read", expected, str(e))  # a bad read keeps the table
    if not jerks:
        return _srow("stabiliser", SKIP, "no usable burst", expected, "frames too few or flat")
    jerk = max(jerks)
    over = sum(1 for j in jerks if j > th["stab_jerk_px"])
    return _srow("stabiliser", WARN if jerk > th["stab_jerk_px"] else PASS, f"{jerk:.2f} px", expected,
                 f"{len(jerks)} bursts of {n} frames, {over} over; sub-pixel shifts on a {w}x{h} grey picture, read in its textured corners, or the whole picture when fewer than two have texture; "
                 f"advisory, never gates ({CALIBRATED}: 0.3 px flagged 8 of 39 files on the whole-picture read, not rerun on the corner read; no handheld set was run, so its "
                 "false-WARN rate on handheld shots is unmeasured); judges the render, not the stabiliser's settings")


UNCALIBRATED = "advisory, uncalibrated working default: no set of renders has been run against it"


def _picture_rows(path, picture, th, has_video, streams):
    """The gamut, noise and flicker rows (module docstring). No row here
    can FAIL. Gamut and noise share one decode; flicker has its own."""
    exp = {"gamut": f"under {th['gamut_warn_pct']:g}% of the active picture more than {th['gamut_tol'] * 100:g}% "
                    f"outside Rec.709 R'G'B' in any frame{WD}",
           "noise": f"flat-area noise <= {th['noise_warn_codes']:g} codes (8-bit Y){WD}",
           "flicker": f"worst {th['flicker_win_s']:g} s window's frame-to-frame flicker <= "
                      f"{th['flicker_warn_codes']:g} codes of mean Y (8-bit){WD}"}

    def every(names, status, found, note=None):
        return [_srow(n, status, found, exp[n], note) for n in names]
    if not picture:
        return every(exp, SKIP, "not run", "give --picture")
    if not has_video:
        return every(exp, SKIP, "no video stream")
    if _np() is None:
        return every(exp, SKIP, "needs numpy")
    from . import measure as rpmeasure
    errors = (rpmeasure.MeasureError, OSError, ValueError, KeyError)
    try:
        info = rpmeasure.probe(path)
    except errors as e:
        return every(exp, WARN, "not read", str(e))  # a bad read keeps the table
    tags, rows = info["tags"], []
    try:
        if rpmeasure.is_rgb_source(tags.get("pix_fmt")) or tags.get("color_range") == "pc":
            rows += every(("gamut", "noise"), SKIP, "legal range not applicable",
                          "read on limited-range Y'CbCr codes only")
        else:
            m = rpmeasure.picture_pass(path, fps=th["picture_fps"], tol=th["gamut_tol"])
            per = m["per_frame"]
            read = f"{m['frames']} frames at {m['fps']:g} a second, one pass"
            space, transfer = tags.get("color_space") or "unknown", tags.get("color_transfer") or ""
            if space not in ("bt709", "unknown") or transfer in rpmeasure.NOT_REC709:
                rows.append(_srow("gamut", SKIP, "not Rec.709", exp["gamut"],
                                  f"tagged matrix {space}, transfer {transfer or 'unknown'}: no Rec.709 gamut to judge"))
            else:
                worst = max(d["out_pct"] for d in per)
                over = [d for d in per if d["out_pct"] > th["gamut_warn_pct"]]
                mid = lambda k: sorted(d[k] for d in per)[len(per) // 2]  # noqa: E731
                rows.append(_srow(
                    "gamut", WARN if over else PASS,
                    f"worst frame {worst:.2f}% outside Rec.709, {max(d['chroma_illegal_pct'] for d in per):.2f}% "
                    f"with Cb or Cr outside 16-240; chroma C* {mid('chroma_p50'):.1f} median, "
                    f"{mid('chroma_p90'):.1f} at p90; {m['frames']} frames read", exp["gamut"],
                    f"{read}; {len(over)} over {th['gamut_warn_pct']:g}%"
                    f"{', first at ' + _at(over[0]['t']) if over else ''}; "
                    + ("matrix untagged, read as bt709; " if space == "unknown" else "")
                    + f"Cb, Cr limits and chroma are reported without a verdict; {UNCALIBRATED}"))
            noise = sorted(d["noise"] for d in per if d["noise"] is not None)
            if not noise:
                rows.append(_srow("noise", SKIP, "no flat area", exp["noise"], f"{read}; no frame has a flat area to read"))
            else:
                level = noise[len(noise) // 2]
                rows.append(_srow(
                    "noise", WARN if level > th["noise_warn_codes"] else PASS,
                    f"{level:.2f} codes, worst frame {noise[-1]:.2f}; {len(noise)} of {m['frames']} frames had a flat area",
                    exp["noise"], f"{read}; the median frame's noise in flat 8x8 tiles, spatial only: fine texture reads "
                    f"as noise, a clean graphic as none, and a lossy encode smooths it; {UNCALIBRATED}"))
    except errors as e:
        rows += every(("gamut", "noise"), WARN, "not read", str(e))
    try:
        fps = _frame_rate(streams)
        # shortcut: signalstats at full size under measure's 300 s limit, so a long 4K file reads
        # "not read"; give flicker its own small-picture decode when that shows up.
        depth = rpmeasure.bit_depth(tags["pix_fmt"])
        if depth > 16:  # a packed name ends in bits a pixel (rgb48be): scaled by it, any flicker reads 0
            raise rpmeasure.MeasureError(f"pixel format {tags['pix_fmt']}: the scale of its signalstats codes is "
                                         "not known, so flicker is not judged")
        frames = rpmeasure.signal_frames(path, depth, count=10 ** 9)
        if not frames:
            raise rpmeasure.MeasureError("ffmpeg signalstats returned no frames")
        due = int(info["stream_duration"] * fps)
        if len(frames) < due - 2:  # ffmpeg exits 0 on a file cut short, and signal_frames does not look
            raise rpmeasure.MeasureError(f"read {len(frames)} frames, {due} due: the file ends early")
        got = rpmeasure.flicker_level([f["yavg"] for f in frames], fps, th["flicker_win_s"])
        if got is None:
            rows.append(_srow("flicker", SKIP, "too few frames", exp["flicker"]))
        else:
            rows.append(_srow(
                "flicker", WARN if got[0] > th["flicker_warn_codes"] else PASS,
                f"{got[0]:.2f} codes in the window from {_at(got[1])}; {len(frames)} frames read", exp["flicker"],
                "every frame's mean Y against the mean of its two neighbours, the median per window: a fade or one "
                f"cut reads 0, a beat under about 2 Hz barely registers, bars dilute it; {UNCALIBRATED}"))
    except errors as e:
        rows += every(("flicker",), WARN, "not read", str(e))
    return rows


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

def _detect_pass(path, th, has_video, has_audio, portrait=False):
    """The ffmpeg log of one decode with every detector filter attached. A
    portrait render detects freezes and silences down to the hook thresholds;
    the plain rows filter back up to their own."""
    fd, sd = th["freeze_min_s"], th["silence_min_s"]
    if portrait:
        fd = min(fd, th["hook_still_s"], th["tail_s"])
        sd = min(sd, th["hook_sound_s"], th["tail_s"])
    cmd = [dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", dc._src(path)]
    if has_video:
        cmd += ["-map", "0:v:0", "-vf",
                f"blackdetect=d={th['black_min_s']}:pix_th={th['black_pix_th']},"
                f"freezedetect=n={th['freeze_noise_db']}dB:d={fd},"
                f"scdet=t={th['scdet_threshold']}"]
    if has_audio:
        cmd += ["-map", "0:a:0", "-af",
                f"silencedetect=n={th['silence_noise_db']}dB:d={sd},"
                "astats=measure_perchannel=none"]
    proc = dc._run(cmd + ["-f", "null", "-"], dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError(f"ffmpeg could not scan {path}: {proc.stderr.strip()[-300:]}")
    return proc.stderr


def _hook_row(name, ok, found, expected, note=None):
    r = _row(name, ok, found, expected, note)
    if r["status"] == FAIL:
        r["status"] = WARN
    return r


def _long(segs, min_s):
    """Segments (start, duration) of min_s or longer; None duration runs to the end."""
    return [(a, d) for a, d in segs if d is None or d >= min_s - 1e-9]


def _hook_rows(path, th, dur, black, frozen, gaps, has_video, has_audio):
    """The portrait hook rows from the detect pass's raw segments."""
    eps = 0.1  # a frame or two at reel frame rates
    rows = []
    if has_video:
        still = float(th["hook_still_s"])
        opens = [f"black from {_at(a)} for {_at(d)}" for a, _, d in black if a <= eps]
        opens += [f"still from {_gap(a, d)}" for a, d in frozen
                  if a <= eps and (d is None or d >= still - 1e-9)]
        rows.append(_hook_row("hook_open", not opens, "; ".join(opens) or "moving picture from 0",
                              f"no black or still of {still:g}s or more at 0"))
    if has_audio:
        snd = float(th["hook_sound_s"])
        late = [_gap(a, d) for a, d in gaps if a <= eps and (d is None or d > snd)]
        rows.append(_hook_row("hook_sound", not late, "; ".join(late) or "sound from 0",
                              f"sound within {snd:g}s of 0"))
    if dur:
        tail = float(th["tail_s"])
        dead = []
        for kind, segs in (("freeze", frozen), ("silence", gaps)):
            for a, d in segs:
                if a <= dur - tail + eps and (d is None or a + d >= dur - eps):
                    dead.append(f"{kind} from {_at(a)} to the end")
        rows.append(_hook_row("dead_tail", not dead, "; ".join(dead) or "live to the end",
                              f"last {tail:g}s not frozen or silent"))
    srt = os.path.splitext(path)[0] + ".srt"
    cap = float(th["hook_caption_s"])
    if not os.path.isfile(srt):
        rows.append(_hook_row("hook_caption", None, "no sidecar .srt", f"first cue by {cap:g}s",
                              "burnt-in captions cannot be read without OCR"))
    else:
        try:
            with open(srt, encoding="utf-8-sig") as f:
                cues, _ = dc.parse_srt(f.read())
        except (OSError, UnicodeDecodeError):
            cues = []
        first = cues[0][0] if cues else None
        rows.append(_hook_row("hook_caption", first is not None and first <= cap + 1e-9,
                              "no readable cue" if first is None else f"first cue at {_at(first)}",
                              f"first cue by {cap:g}s"))
    return rows


def _hook_sidecar(path):
    """The vertcut <stem>.hook.json beside the file or in review-srt/: (found, covers frame 0)."""
    d, stem = os.path.split(os.path.splitext(path)[0])
    for folder in (d, os.path.join(d, "review-srt")):
        p = os.path.join(folder, stem + ".hook.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    h = json.load(f)
                return True, float(h["start"]) <= 0.1 and float(h["end"]) > float(h["start"])
            except (OSError, ValueError, KeyError, TypeError):
                return True, False
    return False, False


def _tall_rows(path, th, gaps, words, has_audio, speech=True):
    """hook_text and speech_onset for a 9:16 render; WARN or SKIP, never FAIL."""
    found, covers = _hook_sidecar(path)
    rows = [_hook_row("hook_text", covers if found else None,
                      "hook covers frame 0" if covers else "sidecar does not cover frame 0" if found
                      else "no sidecar", "a hook.json from frame 0",
                      None if found else "vertcut --hook-text writes <stem>.hook.json")]
    if has_audio:
        lim = float(th["speech_onset_s"])
        if not speech and words is None:
            rows.append(_hook_row("speech_onset", None, "music-only edit (speech=false)",
                                  f"by {lim:g}s, or a hook from frame 0"))
            return rows
        if words is not None:
            onset = min((w["start"] for w in words), default=None)
        else:  # shortcut: a leading gap under hook_sound_s is not seen, so it counts as speech at 0
            lead = next(((a, d) for a, d in gaps if a <= 0.1), None)
            onset = 0.0 if lead is None else None if lead[1] is None else lead[0] + lead[1]
        ok = covers or (onset is not None and onset <= lim + 1e-9)
        rows.append(_hook_row("speech_onset", ok, "no speech" if onset is None else f"first {'speech' if words is not None else 'sound'} at {_at(onset)}",
                              f"by {lim:g}s, or a hook from frame 0"))
    return rows


def _gap(start, duration):
    return f"{_at(start)} for {_at(duration)}" if duration is not None else f"{_at(start)} to the end"


def _segments(name, found, th_s, what):
    """PASS when no segment was found; FAIL naming up to three."""
    shown = ", ".join(found[:3]) + (f" and {len(found) - 3} more" if len(found) > 3 else "")
    return _row(name, not found, shown if found else f"no {what}",
                f"no {what} of {th_s:g}s or longer")


def run(path, dest=None, config_folders=None, fps=None, size=None, expected_duration=None,
        shots=None, thresholds=None, shot_cut_times=None, words=None, stems=None,
        sha256=None, sync_ref=None, colour=False, stabiliser=False, speech=True, picture=False,
        expected_frames=None, started=None):
    """The QC table for path. dest: a merged destination (deliver.destination)
    or None to skip the deliver_check rows. shots: the expected shot count.
    shot_cut_times: cut times from the shot list (else the sound rows use
    the scdet cuts); words: load_words()'s list; stems: paths of stem files;
    sha256: the hash the file must have; sync_ref, colour and stabiliser
    turn on the sync, colour and stabiliser rows, and picture the gamut,
    noise and flicker rows; expected_frames is the frame count the file must
    hold and started the render's start in epoch seconds (see the module docstring).
    Returns {file, destination, checks, counts, status, thresholds}, FAIL
    rows first; raises dc.ToolMissing or dc.CheckError."""
    th = thresholds or THRESHOLDS
    dc.check_tools(ffmpeg=True)
    if not os.path.isfile(path):
        raise dc.CheckError(f"{path} is not a file.")
    info = dc.probe(path)
    streams = info.get("streams") or []
    has_video = any(s.get("codec_type") == "video"
                    and not (s.get("disposition") or {}).get("attached_pic") for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    vid = next((s for s in streams if s.get("codec_type") == "video"
                and not (s.get("disposition") or {}).get("attached_pic")), {})
    portrait = has_video and (vid.get("height") or 0) > (vid.get("width") or 0)
    rows = []
    if not (has_video or has_audio):
        rows.append(_row("streams", False, "no video or audio stream", "at least one"))

    if dest is not None:
        # Loudness is read once, below, from the same target.
        for r in dc.check(path, dest, fps=fps, size=size, loudness=False,
                          folders=config_folders)["checks"]:
            if r["check"] not in ("loudness", "true_peak", "safe_zone", "tail") and not (
                    r["check"] == "fps_floor" and _is_social(dest)):  # qc has its own safe_zone and social_fps
                rows.append({**r, "source": "deliver_check"})
    else:
        rows.append(dict(dc._row("deliver_check", None, "not run", "a destination (--dest)"),
                         source="deliver_check"))

    dur = dc.duration(info)
    if expected_duration is not None:
        tol = float(th["duration_tol_s"])
        rows.append(_row("duration", dur is not None and abs(dur - expected_duration) <= tol + 1e-9,
                         "unreadable" if dur is None else f"{dur:.3f}s",
                         f"{expected_duration:g}s +/- {tol:g}s"))

    rows += _file_rows(path, info, vid, expected_frames, started)
    log = _detect_pass(path, th, has_video, has_audio, portrait) if (has_video or has_audio) else ""
    scdet_cuts = None

    black, frozen, gaps = [], [], []
    if has_video:
        black = parse_black(log)
        lead = [b for b in black if b[0] <= th["black_lead_start_s"] and b[2] < th["black_lead_max_s"]]
        rest = [b for b in black if b not in lead]
        r = _segments("blackdetect", [f"{_at(a)} for {_at(d)}" for a, _, d in rest],
                      th["black_min_s"], "black")
        if lead and not rest:  # decision 30: a fade-in from black is a WARN, not a fault
            r.update(status=WARN, expected=f"no black of {th['black_min_s']:g}s or longer after the head", found=f"{_at(lead[0][0])} for {_at(lead[0][2])} at the head",
                     note=f"leading black under {th['black_lead_max_s']:g}s (fade-in){WD}")
        rows.append(r)
        frozen = parse_freeze(log)
        rows.append(_segments("freezedetect", [_gap(a, d) for a, d in _long(frozen, th["freeze_min_s"])],
                              th["freeze_min_s"], "freeze"))
        cuts = parse_scdet(log, th["scdet_threshold"])
        scdet_cuts = cuts
        if shots is None:
            rows.append(_row("scdet", None, f"{len(cuts)} cuts", "a shot list (--shots)",
                             "no shot list to compare"))
        else:
            tol = int(th["scdet_tolerance"])
            rows.append(_row("scdet", abs(len(cuts) - (shots - 1)) <= tol,
                             f"{len(cuts)} cuts", f"{shots - 1} cuts ({shots} shots)"
                             + (f" +/- {tol}" if tol else ""),
                             "cuts at " + ", ".join(_at(c) for c in cuts[:8]) if cuts else None))
    else:
        for n in ("blackdetect", "freezedetect", "scdet"):
            rows.append(_row(n, None, "no video stream", "-"))

    if has_audio:
        loud = (dest or {}).get("loudness") or {}
        # one full-file ebur128 pass feeds both the loudness rows and the phone proxy
        m, frames = (dc.measure_loudness(path), None) if _np() is None else _ebur(path)
        i, tp = m["integrated_lufs"], m["true_peak_dbtp"]
        if dest is not None and deliver.has_loudness_target(dest):
            target, tol = float(loud["integrated_lufs"]), float(loud["tolerance_lu"])
            rows.append(_row("loudness", i is not None and abs(i - target) <= tol + 1e-9,
                             f"{i} LUFS", f"{target:g} LUFS +/- {tol:g} LU"))
            tp_max = float(loud["true_peak_max_dbtp"])
        else:
            rows.append(_row("loudness", None, f"{i} LUFS", "no target (--dest)"))
            tp_max = float(th["true_peak_max_dbtp"])
        rows.append(_row("true_peak", tp is not None and tp <= tp_max + 1e-9,
                         f"{tp} dBTP", f"<= {tp_max:g} dBTP"))

        a = parse_astats(log)
        pk, dcoff = a["peak_db"], a["dc"]
        rows.append(_row("astats_peak", pk is not None and pk <= th["astats_peak_max_db"],
                         f"{pk} dBFS", f"<= {th['astats_peak_max_db']:g} dBFS"))
        rows.append(_row("astats_dc", dcoff is not None and abs(dcoff) <= th["astats_dc_max"],
                         f"{dcoff}", f"|DC| <= {th['astats_dc_max']:g}"))
        gaps = parse_silence(log)
        rows.append(_segments(
            "silencedetect",
            [_gap(s, d) for s, d in _long(gaps, th["silence_min_s"])],
            th["silence_min_s"], "silence"))
        sound_cuts, cuts_from = shot_cut_times, "cuts from the shot list"
        if sound_cuts is None:
            sound_cuts, cuts_from = scdet_cuts, "cuts from scdet"
        fr = next((dc.rate(s.get("avg_frame_rate")) for s in streams
                   if s.get("codec_type") == "video" and dc.rate(s.get("avg_frame_rate"))), None)
        rows += _sound_rows(path, m, frames, th, sound_cuts, cuts_from, words, stems, tp_max,
                            float(fr) if fr else 24.0, dur or 0.0)
    else:
        for n in ("loudness", "true_peak", "astats_peak", "astats_dc", "silencedetect", "lra",
                  "true_peak_per_cut", "silence_at_cut", "speech_vs_rest", "voice_vs_bed",
                  "phone_proxy", "stems_sum"):
            rows.append(_row(n, None, "no audio stream", "-"))

    rows.append(_social_fps(streams, dest, th))
    rows.append(_privacy_row(info, delivery=dest is not None))
    rows.append(_sha256_row(path, sha256))
    rows.append(_safe_zone(_np(), path, dest, th, dur, streams))
    rows.append(_sync_row(path, sync_ref, th, has_audio, streams, dur))
    rows.append(_colour_row(path, colour, th, has_video))
    rows.append(_stab_row(_np(), path, stabiliser, th, dur, streams))
    rows += _picture_rows(path, picture, th, has_video, streams)
    if portrait:
        rows += _hook_rows(path, th, dur, black, frozen, gaps, has_video, has_audio)
    if has_video and safezone.tall(vid.get("width") or 0, vid.get("height") or 0):
        rows += _tall_rows(path, th, gaps, words, has_audio, speech=speech)

    order = {FAIL: 0, WARN: 1, PASS: 2, SKIP: 3}
    rows.sort(key=lambda r: order[r["status"]])  # stable: each source keeps its own order
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (PASS, FAIL, WARN, SKIP)}
    return {"file": os.path.abspath(path), "destination": dest["key"] if dest else None,
            "checks": rows, "counts": counts, "status": "fail" if counts[FAIL] else "pass",
            "thresholds": th}


def format_report(result):
    """The table as aligned text lines, FAIL rows first."""
    lines = [f"{result['file']}  ->  {result['destination'] or '(no destination)'}"]
    for r in result["checks"]:
        lines.append(f"  {r['status']:<4}  {r['check']:<14} found {r['found']}  "
                     f"(expected {r['expected']})" + (f"  [{r['note']}]" if r.get("note") else ""))
    c = result["counts"]
    warn = f", {c[WARN]} warn" if c.get(WARN) else ""
    lines.append(f"qc: {c[PASS]} pass, {c[FAIL]} fail{warn}, {c[SKIP]} skipped: {result['status'].upper()}")
    return "\n".join(lines) + "\n"
