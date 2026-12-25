"""
rpresolve.interchange: one clip of a cut manifest (see cutlist.py) as a file
another editor imports: a CMX 3600 EDL, FCPXML 1.10 or OpenTimelineIO JSON.
Offline and stdlib only. ffprobe reads the source when it is on this
machine; nothing touches Resolve.

Run from production/:
    python3 -m rpresolve.interchange MANIFEST --format edl|fcpxml|otio --out FILE
        [--clip NAME] [--fps 30000/1001] [--media-root DIR] [--title T]

The clip's spans are laid end to end on one timeline, the same timeline cut
builds in a running Resolve. --clip names the clip when the manifest holds
more than one. A "speech": false manifest is read too: nothing here checks
words.

Time:
    - a span covers source frames [frame(in), frame(out)) (cutlist.frame,
      rounding half up), counted at the manifest's own fps number (29.97)
      when it matches the rate, exactly as cut counts them, else at the
      rate. Everything after that is whole frames, so a timeline of any
      length ends exactly where its spans add up, and an FCPXML time is
      always a whole number of frame durations. A span that starts before
      the source's first frame or runs past its last is refused
    - the rate is --fps, else the manifest's fps, else the source's. 23.976,
      29.97 and 59.94 are read as 24000/1001, 30000/1001 and 60000/1001, and
      so is a probed rate such as 2997/100. A source probed at a different
      rate is refused, since these files carry one rate for source and record
    - the source's start timecode (ffprobe's timecode tag) offsets every
      source time, so EDL source timecodes, the FCPXML asset start and the
      OTIO available range match the camera's own timecode, hours wrapping
      at 24 as a time-of-day clock does. A source with no tag starts at
      00:00:00:00
    - the record side starts at RECORD_START
    - drop-frame at 30000/1001 and 60000/1001 unless the source's timecode
      is non-drop (':' before the frames); non-drop at every other rate. A
      drop-frame (';') timecode at any other rate (119.88) is refused

Split edits: a span may carry "audio_lead" (seconds its sound starts before
its picture: a J cut) or "audio_tail" (seconds its sound runs past its
picture: an L cut). The neighbouring span's sound gives way by the same
amount, as a rolling edit leaves it, so the sound stays one unbroken run as
long as the picture. A J cut on the first span, an L cut on the last, or a
J and an L meeting at one edit are refused.

Formats:
    edl     CMX 3600: TITLE and FCM lines, then a V event per span and, when
            the source has sound, an AA event per span with its own times
            (sorted by record in), 8-character reels from the file name, a
            "* FROM CLIP NAME:" line after every event; more than
            EDL_MAX_EVENTS events is refused
    fcpxml  FCPXML 1.10: one format, one asset with a media-rep, a project
            whose spine holds an asset-clip per span; split edits as
            audioStart and audioDuration on the asset-clip
    otio    OpenTimelineIO JSON (Timeline.1, Stack.1, Track.1, Clip.2,
            ExternalReference.1, TimeRange.1, RationalTime.1): a video track
            and, when the source has sound, an audio track

--media-root DIR writes the media URL as DIR/<file name>, for media that
sits elsewhere on the machine that imports the file. The source is still
probed at its manifest path; when it is not on this machine its timecode,
size and sound are assumed (DEFAULT_SIZE, DEFAULT_AUDIO, 00:00:00:00) and
the summary says so.

The output names client media, so it is refused inside any git working tree,
and refused when --out is the manifest or a file it names. It is written
to a temporary file that then replaces --out.

Reel fields (production/reel.md), FCPXML only; EDL and OTIO warn that they
drop them: a span's "transition" ({type: dissolve, frames}: a Cross
Dissolve centred on the cut into it, refused without source handles),
"scale" (a static zoom, written as an adjust-transform) and "layer"
({path}: a clip with alpha on the lane above the span); the manifest's
"music" ({path, in}: a bed on the lane below, from record 0). Not handled:
other transitions, speed changes, reframes, captions, markers and split edits
across a change of source. See production/interchange.md.

Cutaways (production/manifest.md): B-roll over the spans, picture only, at its
frame and from its in point. FCPXML writes a connected clip on lane 1 with
srcEnable="video" (a span's layer then takes lane 2), OTIO a V2 track; an EDL
has one video track, so it leaves them out and says so.
"""

import argparse
import json
import math
import os
import posixpath
import sys
import xml.etree.ElementTree as ET
from fractions import Fraction
from urllib.parse import quote

from . import captions, cutlist, detect, paths, relink
from . import delivercheck as dc
from .workflows import _frames_to_timecode

FORMATS = ("edl", "fcpxml", "otio")
FCPXML_VERSION = "1.10"
RECORD_START = "01:00:00:00"
EDL_MAX_EVENTS = 999  # CMX 3600's three-digit event number
RATE_TOLERANCE = Fraction(1, 100)  # fps: a probed source this close to the rate runs at it
NTSC_TOLERANCE = Fraction(1, 1000)  # fps: 29.97 and friends read as n*1000/1001
DEFAULT_SIZE = (1920, 1080)
DEFAULT_AUDIO = {"streams": 1, "channels": 2, "rate": 48000}
COLOR_SPACE = "1-1-1 (Rec. 709)"
# The one transition Resolve 21.2 imports by name from FCPXML (resolve-mcp.md, FCPXML import)
DISSOLVE = "Cross Dissolve"
DISSOLVE_UID = "FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"
REEL_FIELDS = "transitions, scales, layers and music"


class InterchangeError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Rate and timecode
# ---------------------------------------------------------------------------

def parse_rate(value):
    """An exact frame rate from 25, '29.97', 23.976 or '30000/1001'; a
    decimal within NTSC_TOLERANCE of n*1000/1001 is read as that."""
    try:
        r = dc.parse_fps(str(value).strip())
    except ValueError as e:
        raise InterchangeError(str(e))
    ntsc = Fraction(round(r * Fraction(1001, 1000)) * 1000, 1001)
    return ntsc if r.denominator != 1 and abs(r - ntsc) < NTSC_TOLERANCE else r


def fmt_rate(rate):
    return str(rate.numerator) if rate.denominator == 1 else f"{rate.numerator}/{rate.denominator}"


def timecode(frames, rate, drop):
    """The label of a frame count: HH:MM:SS:FF, or HH:MM:SS;FF drop-frame.
    Hours wrap at 24, as a time-of-day camera clock does past midnight (a
    drop-frame day is 144 whole ten-minute blocks, so the rest is unchanged)."""
    hh, rest = _frames_to_timecode(frames, rate, drop).split(":", 1)
    return f"{int(hh) % 24:02d}:{rest}"


def tc_frames(tc, rate):
    """Frames from 00:00:00:00 to a timecode (';' counted as drop-frame)."""
    try:
        return int(captions.parse_timecode(tc, rate) * rate)
    except captions.CaptionError as e:
        raise InterchangeError(str(e))


def fcp_time(frames, rate):
    """FCPXML rational seconds for a frame count: '5s' when whole, else over
    the frame duration's denominator ('90090/30000s' at 30000/1001)."""
    secs = Fraction(frames) / rate
    if secs.denominator == 1:
        return f"{secs.numerator}s"
    fd = 1 / rate
    return f"{frames * fd.numerator}/{fd.denominator}s"


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

def probe(path):
    """What a timeline needs from the source file: {rate, tc, frames, size,
    audio}. Raises InterchangeError when ffprobe cannot read it."""
    try:
        info, err = detect.run_ffprobe(path)
    except detect.ToolMissing as e:
        raise InterchangeError(f"cannot probe {path}: {e} (set RPRESOLVE_FFPROBE)")
    if info is None:
        raise InterchangeError(f"ffprobe cannot read {path}: {err}")
    tc, _ = captions.file_start(info)
    facts = relink.probe_facts(info, tc)
    if facts["kind"] != "video":
        raise InterchangeError(f"{path} has no picture")
    audio = [s for s in info.get("streams") or [] if s.get("codec_type") == "audio"]
    r = captions.file_rate(info)  # `-r 29.97` files probe as 2997/100: snap like --fps
    return {"rate": parse_rate(r) if r else None, "tc": tc, "frames": facts["frames"],
            "size": facts["resolution"],
            "audio": {"streams": len(audio), "channels": int(audio[0].get("channels") or 2),
                      "rate": int(audio[0].get("sample_rate") or 48000)} if audio else None}


def reel(name):
    """An 8-character CMX reel from a file name: letters, digits and _."""
    stem = os.path.splitext(name)[0].upper()
    return "".join(c for c in stem if c.isascii() and (c.isalnum() or c == "_"))[:8] or "AX"


def _one_line(text):
    return " ".join(str(text).split())


# ---------------------------------------------------------------------------
# The timeline every writer reads
# ---------------------------------------------------------------------------

def _split_frames(span, key, rate, where):
    v = span.get(key, 0)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise InterchangeError(f"{where}: {key} must be finite seconds at or above 0, not {v!r}")
    return cutlist.frame(v, rate)


def timeline(manifest, clip=None, fps=None, media=None, media_root=None, title=None):
    """One clip of a validated manifest as whole frames: {title, clip, rate,
    drop, record_start, source, events, frames, warnings}. media is probe()'s
    result, or None when the source is not on this machine. Each event holds
    picture (v_in, v_out) and sound (a_in, a_out) in source frames from the
    file's first frame, and rec_in, rec_out, a_rec_in, a_rec_out in record
    frames from RECORD_START."""
    clips = manifest["clips"]
    if clip is None:
        if len(clips) != 1:
            raise InterchangeError(f"the manifest holds {len(clips)} clips "
                                   f"({', '.join(c['name'] for c in clips)}); name one with --clip")
        c = clips[0]
    else:
        c = next((x for x in clips if x["name"] == clip), None)
        if c is None:
            raise InterchangeError(f"no clip named {clip!r} in the manifest "
                                   f"({', '.join(x['name'] for x in clips)})")
    srcs = cutlist.sources(manifest)
    ids = {cutlist.source_for(manifest, s)["id"] for s in c["spans"]}
    used = [s for s in srcs if s["id"] in ids]
    if media is None:
        media = {}
    elif "rate" in media:  # one probe stands for the one source
        if len(used) != 1:
            raise InterchangeError(f"media is one probe and the clip plays from {len(used)} sources")
        media = {used[0]["id"]: media}
    probes = {s["id"]: media.get(s["id"]) for s in used}
    rates = [m["rate"] for m in probes.values() if m and m["rate"]]
    if fps is not None:
        rate = parse_rate(fps)
    elif manifest.get("fps"):
        rate = parse_rate(manifest["fps"])
    elif rates:
        rate = rates[0]
    else:
        raise InterchangeError("the manifest names no fps and the source was not probed; pass --fps")
    for s in used:
        m = probes[s["id"]]
        if m and m["rate"] and abs(m["rate"] - rate) > RATE_TOLERANCE:
            raise InterchangeError(f"the source {os.path.basename(s['path'])} runs at "
                                   f"{fmt_rate(m['rate'])} fps but the "
                                   f"timeline would run at {fmt_rate(rate)}; these files carry "
                                   "one rate (pass --fps to match the source)")
    if rates:
        rate = rates[0]
    # cut counts span frames at the manifest's own number (29.97, not 30000/1001); match it
    fr = manifest.get("fps")
    fr = fr if type(fr) in (int, float) and abs(fr - rate) < NTSC_TOLERANCE else rate

    warnings, by_id, reels = [], {}, set()
    for s in used:
        path, m = s["path"], probes[s["id"]]
        name = os.path.basename(path)
        probed = m is not None
        if not probed:
            m = {"rate": None, "tc": None, "frames": None, "size": DEFAULT_SIZE,
                 "audio": dict(DEFAULT_AUDIO)}
            warnings.append(f"{name} is not on this machine, so it was not probed: its timecode is "
                            f"taken as 00:00:00:00, its size as {DEFAULT_SIZE[0]}x{DEFAULT_SIZE[1]} "
                            "and its sound as one stereo stream. Check source times against the "
                            "camera's timecode before trusting a conform")
        tc = m["tc"]
        if tc and ";" in tc and rate not in captions.DROP_FRAME:
            raise InterchangeError(f"{name}: its timecode {tc} is drop-frame at {fmt_rate(rate)} fps; "
                                   "drop-frame is counted only at 29.97 and 59.94, so this source "
                                   "is not supported (119.88 fps camera files write such timecode)")
        if media_root:
            if not media_root.startswith("/"):
                raise InterchangeError(f"--media-root {media_root} is not absolute; a file URL needs "
                                       "a path from /")
            url_path = posixpath.join(media_root, name)
        else:
            url_path = os.path.abspath(path)
        rl = base = reel(name)
        n = 0
        while rl in reels:  # two files may share their first eight characters
            n += 1
            rl = base[:8 - len(str(n))] + str(n)
        reels.add(rl)
        by_id[s["id"]] = {"id": s["id"], "path": path, "name": name, "reel": rl,
                          "url": "file://" + quote(url_path), "tc": tc,
                          "drop": rate in captions.DROP_FRAME and (tc is None or ";" in tc),
                          "start": tc_frames(tc, rate) if tc else 0, "frames": m["frames"],
                          "size": m["size"] or DEFAULT_SIZE, "audio": m["audio"],
                          "probed": probed}
    first = next(iter(by_id.values()))
    drop = first["drop"]
    if any(s["drop"] != drop for s in by_id.values()):
        raise InterchangeError("the sources mix drop-frame and non-drop-frame timecode; one "
                               "timeline counts one way")
    if len({tuple(s["size"]) for s in by_id.values()}) > 1:
        warnings.append("the sources differ in picture size; the timeline takes "
                        f"{first['size'][0]}x{first['size'][1]} from {first['name']}")
    record_start = tc_frames(RECORD_START[:-3] + (";" if drop else ":") + RECORD_START[-2:], rate)

    events = []
    for i, s in enumerate(c["spans"], 1):
        where = f"{c['name']} span {i}"
        if not (math.isfinite(s["in"]) and math.isfinite(s["out"])):
            raise InterchangeError(f"{where}: in and out must be finite seconds, not "
                                   f"{s['in']!r}-{s['out']!r}")
        v_in, v_out = cutlist.frame(s["in"], fr), cutlist.frame(s["out"], fr)
        if v_out <= v_in:
            raise InterchangeError(f"{where}: {s['in']}-{s['out']} s holds no whole frame at "
                                   f"{fmt_rate(rate)} fps")
        events.append({"src": cutlist.source_for(manifest, s)["id"], "v_in": v_in, "v_out": v_out,
                       "lead": _split_frames(s, "audio_lead", fr, where),
                       "tail": _split_frames(s, "audio_tail", fr, where)})
    n = len(events)
    cutlist.check_split_sources(c["spans"], f"{c['name']} ")
    rec = 0
    for k, e in enumerate(events):
        where = f"{c['name']} span {k + 1}"
        src = by_id[e["src"]]
        if (e["lead"] or e["tail"]) and not src["audio"]:
            raise InterchangeError(f"{c['name']}: a split edit needs sound and {src['name']} has none")
        if e["lead"] and k == 0:
            raise InterchangeError(f"{where}: audio_lead (a J cut) needs a span before it")
        if e["tail"] and k == n - 1:
            raise InterchangeError(f"{where}: audio_tail (an L cut) needs a span after it")
        prev_tail = events[k - 1]["tail"] if k else 0
        next_lead = events[k + 1]["lead"] if k + 1 < n else 0
        if e["lead"] and prev_tail:
            raise InterchangeError(f"{where}: its audio_lead meets span {k}'s audio_tail at one "
                                   "edit; keep one")
        e["rec_in"], e["rec_out"] = rec, rec + e["v_out"] - e["v_in"]
        e["a_in"] = e["v_in"] - e["lead"] + prev_tail
        e["a_out"] = e["v_out"] + e["tail"] - next_lead
        e["a_rec_in"] = rec - e["lead"] + prev_tail
        e["a_rec_out"] = e["rec_out"] + e["tail"] - next_lead
        rec = e["rec_out"]
        if e["a_out"] <= e["a_in"]:
            raise InterchangeError(f"{where}: the split edits around it leave it no sound")
        if min(e["v_in"], e["a_in"]) < 0:
            raise InterchangeError(f"{where} starts before the first frame of {src['name']}")
        if src["frames"] and max(e["v_out"], e["a_out"]) > src["frames"]:
            raise InterchangeError(f"{where} runs past the end of {src['name']} "
                                   f"({src['frames']} frames)")
    for sid, src in by_id.items():
        src["frames"] = src["frames"] or max(max(e["v_out"], e["a_out"])
                                            for e in events if e["src"] == sid)
    extras = _extras(c, manifest, events, by_id, rec, rate, fr, media_root, warnings)
    return {"title": _one_line(title or c["name"]), "clip": c["name"], "rate": rate, "drop": drop,
            "record_start": record_start, "source": first, "sources": by_id, "events": events,
            "frames": rec, "warnings": warnings,
            "cutaways": _cutaways(manifest, rec, rate, fr, media_root, warnings), **extras}


def _cutaways(manifest, total, rate, fr, media_root, warnings):
    """The manifest's cutaways: {path, name, url, rate, tc, start, src_in, frames, size, audio,
    rec_in, rec_out}. start, src_in and frames count at the file's own rate, rec_in and rec_out
    at the timeline's. A file not on this machine is taken to run at the timeline's rate from
    00:00:00:00, and a warning says so."""
    out, probes, end = [], {}, 0
    for k, c in enumerate(manifest.get("cutaways") or [], 1):
        path, name = c["path"], os.path.basename(c["path"])
        if path not in probes:
            probes[path] = probe(path) if os.path.isfile(path) else None
            if probes[path] is None:
                warnings.append(f"{name} is not on this machine, so it was not probed: its rate is "
                                "taken as the timeline's and its timecode as 00:00:00:00")
        m = probes[path] or {"rate": None, "tc": None, "frames": None, "size": None, "audio": None}
        own, tc = m["rate"] or rate, m["tc"]
        if tc and ";" in tc and own not in captions.DROP_FRAME:
            raise InterchangeError(f"{name}: its timecode {tc} is drop-frame at {fmt_rate(own)} fps; "
                                   "drop-frame is counted only at 29.97 and 59.94")
        # a build at another rate than the manifest's keeps the frame at its time
        rec_in = cutlist.frame(c["frame"] / float(manifest["fps"]), fr)
        n = cutlist.frames(c, fr)
        if n < 1 or rec_in < end or rec_in + n > total:
            raise InterchangeError(f"cutaway {k} lands on frames {rec_in} to {rec_in + n - 1} at "
                                   f"{fmt_rate(rate)} fps, which overlaps the cutaway before it or "
                                   f"runs past the {total} frames")
        src_in = cutlist.frame(c["in"], own)
        src_out = src_in + math.ceil(n * own / rate)
        if m["frames"] and src_out > m["frames"]:
            raise InterchangeError(f"cutaway {k} runs past the end of {name} ({m['frames']} frames)")
        url = posixpath.join(media_root, name) if media_root else os.path.abspath(path)
        out.append({"path": path, "name": name, "url": "file://" + quote(url), "rate": own,
                    "tc": tc, "start": tc_frames(tc, own) if tc else 0, "src_in": src_in,
                    "frames": m["frames"] or src_out, "size": m["size"] or DEFAULT_SIZE,
                    "audio": m["audio"], "rec_in": rec_in, "rec_out": rec_in + n})
        end = rec_in + n
    return out


def _extras(c, manifest, events, by_id, total, rate, fr, media_root, warnings):
    """The optional reel fields (production/reel.md): per span `transition`
    ({type: cut|dissolve, frames}: the join into that span, centred on the
    cut), `scale` (a static zoom), `layer` ({path}: a clip with alpha laid
    over the span on the lane above it); per manifest `music` ({path, in}:
    a sound file on the lane below, from record 0). Each event gains
    transition, scale and layer (None when absent); the timeline gains music
    (None when absent) and lanes, the clips the lanes reference. A dissolve
    needs half its frames of handle in the source on both sides of the cut,
    else it is refused."""
    lanes = {}

    def lane_file(path, what, video, audio):
        """video and audio are what the lane expects of the file, used when it
        cannot be probed (a music bed has sound, a layer has picture)."""
        if path in lanes:
            return lanes[path]
        if not isinstance(path, str) or not os.path.isabs(path):
            raise InterchangeError(f"{what}: path must be absolute, not {path!r}")
        p = probe_any(path) if os.path.isfile(path) else None
        name = os.path.basename(path)
        if p is None:
            warnings.append(f"{name} is not on this machine, so it was not probed; its length is "
                            "taken from the span it covers")
        url_path = posixpath.join(media_root, name) if media_root else os.path.abspath(path)
        lanes[path] = {"path": path, "name": name, "url": "file://" + quote(url_path),
                       "frames": None if p is None else cutlist.frame(p["seconds"], fr),
                       "video": video if p is None else p["video"],
                       "audio": audio if p is None else p["audio"], "probed": p is not None}
        return lanes[path]

    for k, (s, e) in enumerate(zip(c["spans"], events)):
        where = f"{c['name']} span {k + 1}"
        e["transition"] = e["scale"] = e["layer"] = None
        tr = s.get("transition")
        if tr and tr.get("type", "cut") != "cut":
            if tr.get("type") != "dissolve":
                raise InterchangeError(f"{where}: transition type {tr.get('type')!r} is not cut or "
                                       "dissolve (Resolve imports a Dip to Color as a dissolve)")
            n = tr.get("frames")
            if not isinstance(n, int) or n < 2:
                raise InterchangeError(f"{where}: a dissolve needs whole frames, 2 or more")
            if k == 0:
                raise InterchangeError(f"{where}: a transition needs a span before it")
            half = (n + 1) // 2
            prev = events[k - 1]
            src_prev, src = by_id[prev["src"]], by_id[e["src"]]
            if min(prev["v_out"] - prev["v_in"], e["v_out"] - e["v_in"]) < half:
                raise InterchangeError(f"{where}: a {n}-frame dissolve needs {half} frames in "
                                       "each span it joins; one is shorter")
            if e["v_in"] - half < 0:
                raise InterchangeError(f"{where}: a {n}-frame dissolve needs {half} frames of "
                                       f"handle before {s['in']} s and {src['name']} has none")
            if src_prev["frames"] and prev["v_out"] + half > src_prev["frames"]:
                raise InterchangeError(f"{where}: a {n}-frame dissolve needs {half} frames of "
                                       f"handle after span {k} and {src_prev['name']} ends first")
            e["transition"] = {"type": "dissolve", "frames": n, "rec_in": e["rec_in"] - half}
        sc = s.get("scale")
        if sc is not None:
            if not isinstance(sc, (int, float)) or not 0.1 <= sc <= 10:
                raise InterchangeError(f"{where}: scale must be a number from 0.1 to 10")
            if abs(sc - 1) > 1e-9:
                e["scale"] = float(sc)
        ly = s.get("layer")
        if ly:
            f = lane_file(ly.get("path"), f"{where} layer", video=True, audio=False)
            if f["video"] is False:
                raise InterchangeError(f"{where}: layer {f['name']} has no picture")
            span_len = e["v_out"] - e["v_in"]
            e["layer"] = {"path": f["path"], "frames": min(span_len, f["frames"] or span_len)}
    music = None
    mu = manifest.get("music")
    if mu:
        f = lane_file(mu.get("path"), "music", video=False, audio=True)
        if f["audio"] is False:
            raise InterchangeError(f"music {f['name']} has no sound")
        m_in_s = mu.get("in", 0)
        if not isinstance(m_in_s, (int, float)) or not math.isfinite(m_in_s) or m_in_s < 0:
            raise InterchangeError("music: in must be 0 or more seconds")
        m_in = cutlist.frame(m_in_s, fr)
        length = total if f["frames"] is None else min(total, f["frames"] - m_in)
        if length <= 0:
            raise InterchangeError(f"music {f['name']}: in of {mu.get('in')} s leaves no sound")
        music = {"path": f["path"], "in": m_in, "frames": length}
    return {"music": music, "lanes": lanes}


def probe_any(path):
    """{seconds, video, audio} of any media file: what a lane needs."""
    try:
        info, err = detect.run_ffprobe(path)
    except detect.ToolMissing as e:
        raise InterchangeError(f"cannot probe {path}: {e} (set RPRESOLVE_FFPROBE)")
    if info is None:
        raise InterchangeError(f"ffprobe cannot read {path}: {err}")
    kinds = {s.get("codec_type") for s in info.get("streams") or []}
    try:
        seconds = float((info.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        raise InterchangeError(f"ffprobe gives no duration for {path}")
    return {"seconds": seconds, "video": "video" in kinds, "audio": "audio" in kinds}


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

def _reel_fields_dropped(tl, fmt):
    """A warning when the timeline carries reel fields this format cannot hold."""
    note = (f"{fmt} carries none of the reel fields ({REEL_FIELDS}); the cuts are written "
            "without them. Write fcpxml to keep them")
    if note not in tl["warnings"] and (
            tl.get("music") or any(e.get("transition") or e.get("scale") or e.get("layer")
                                   for e in tl["events"])):
        tl["warnings"].append(note)


def edl(tl):
    """CMX 3600 text."""
    _reel_fields_dropped(tl, "edl")
    note = "edl has one video track, so the cutaways are left out; write fcpxml or otio to keep them"
    if tl["cutaways"] and note not in tl["warnings"]:
        tl["warnings"].append(note)
    rate, drop = tl["rate"], tl["drop"]
    r0 = tl["record_start"]
    rows = []
    for e in tl["events"]:
        sid = e["src"]
        rows.append((e["rec_in"], 0, "V", e["v_in"], e["v_out"], e["rec_in"], e["rec_out"], sid))
        if tl["sources"][sid]["audio"]:
            rows.append((e["a_rec_in"], 1, "AA", e["a_in"], e["a_out"], e["a_rec_in"],
                         e["a_rec_out"], sid))
    if len(rows) > EDL_MAX_EVENTS:
        raise InterchangeError(f"this cut needs {len(rows)} EDL events and CMX 3600 holds "
                               f"{EDL_MAX_EVENTS}; write fcpxml or otio")
    rows.sort()
    out = [f"TITLE: {tl['title']}", "FCM: " + ("DROP FRAME" if drop else "NON-DROP FRAME"), ""]
    for n, (_, _, ch, a, b, ra, rb, sid) in enumerate(rows, 1):
        src = tl["sources"][sid]
        s0 = src["start"]
        tcs = " ".join(timecode(f, rate, drop) for f in (s0 + a, s0 + b, r0 + ra, r0 + rb))
        out.append(f"{n:03d}  {src['reel']:<8} {ch:<5} C        {tcs}")
        out.append(f"* FROM CLIP NAME: {_one_line(src['name'])}")
    return "\n".join(out) + "\n"


def fcpxml(tl):
    """FCPXML 1.10 text."""
    rate, src = tl["rate"], tl["source"]
    r0 = tl["record_start"]
    t = lambda f: fcp_time(f, rate)
    tc_format = "DF" if tl["drop"] else "NDF"
    root = ET.Element("fcpxml", version=FCPXML_VERSION)
    res = ET.SubElement(root, "resources")
    w, h = src["size"]
    ET.SubElement(res, "format", id="r1", frameDuration=t(1), width=str(w), height=str(h),
                  colorSpace=COLOR_SPACE)
    ref = {}
    for n, (sid, s) in enumerate(tl["sources"].items(), 2):
        ref[sid] = f"r{n}"
        asset = {"id": ref[sid], "name": s["name"], "start": t(s["start"]),
                 "duration": t(s["frames"]), "hasVideo": "1", "format": "r1",
                 "hasAudio": "1" if s["audio"] else "0"}
        if s["audio"]:
            asset.update(audioSources=str(s["audio"]["streams"]),
                         audioChannels=str(s["audio"]["channels"]),
                         audioRate=str(s["audio"]["rate"]))
        ET.SubElement(ET.SubElement(res, "asset", asset), "media-rep", kind="original-media",
                      src=s["url"])
    lane_ref = {}
    for path, f in tl.get("lanes", {}).items():
        lane_ref[path] = f"r{len(ref) + len(lane_ref) + 2}"
        asset = {"id": lane_ref[path], "name": f["name"], "start": "0s",
                 "hasVideo": "0" if f["video"] is False else "1",
                 "hasAudio": "0" if f["audio"] is False else "1"}
        if f["frames"] is not None:
            asset["duration"] = t(f["frames"])
        if asset["hasVideo"] == "1":
            asset["format"] = "r1"
        ET.SubElement(ET.SubElement(res, "asset", asset), "media-rep", kind="original-media",
                      src=f["url"])
    broll = {}  # cutaway path -> asset id
    for c in tl["cutaways"]:
        if c["path"] in broll:
            continue
        same = next((sid for sid, s in tl["sources"].items() if s["path"] == c["path"]), None)
        if same is not None:  # B-roll from a file the spans play: one asset
            broll[c["path"]] = ref[same]
            continue
        fmt = "r1"
        if c["rate"] != rate or tuple(c["size"]) != (w, h):
            fmt = f"r{len(res) + 1}"
            ET.SubElement(res, "format", id=fmt, frameDuration=fcp_time(1, c["rate"]),
                          width=str(c["size"][0]), height=str(c["size"][1]), colorSpace=COLOR_SPACE)
        broll[c["path"]] = f"r{len(res) + 1}"
        frames = max(x["frames"] for x in tl["cutaways"] if x["path"] == c["path"])
        asset = {"id": broll[c["path"]], "name": c["name"], "start": fcp_time(c["start"], c["rate"]),
                 "duration": fcp_time(frames, c["rate"]), "hasVideo": "1", "format": fmt,
                 "hasAudio": "1" if c["audio"] else "0"}
        if c["audio"]:
            asset.update(audioSources=str(c["audio"]["streams"]),
                         audioChannels=str(c["audio"]["channels"]),
                         audioRate=str(c["audio"]["rate"]))
        ET.SubElement(ET.SubElement(res, "asset", asset), "media-rep", kind="original-media",
                      src=c["url"])
    dissolve = None
    if any(e.get("transition") for e in tl["events"]):
        dissolve = f"r{len(res) + 1}"
        ET.SubElement(res, "effect", id=dissolve, name=DISSOLVE, uid=DISSOLVE_UID)
    event = ET.SubElement(ET.SubElement(root, "library"), "event", name=tl["title"])
    seq = ET.SubElement(ET.SubElement(event, "project", name=tl["title"]), "sequence", format="r1",
                        duration=t(tl["frames"]), tcStart=t(r0), tcFormat=tc_format,
                        audioLayout="stereo", audioRate="48k")
    spine = ET.SubElement(seq, "spine")
    for k, e in enumerate(tl["events"]):
        s = tl["sources"][e["src"]]
        s0 = s["start"]
        tr = e.get("transition")
        if tr:
            ET.SubElement(ET.SubElement(spine, "transition", name=DISSOLVE,
                                        offset=t(r0 + tr["rec_in"]), duration=t(tr["frames"])),
                          "filter-video", ref=dissolve, name=DISSOLVE)
        clip = {"ref": ref[e["src"]], "name": s["name"], "offset": t(r0 + e["rec_in"]),
                "start": t(s0 + e["v_in"]), "duration": t(e["v_out"] - e["v_in"]),
                "tcFormat": tc_format}
        if (e["a_in"], e["a_out"]) != (e["v_in"], e["v_out"]):
            clip.update(audioStart=t(s0 + e["a_in"]), audioDuration=t(e["a_out"] - e["a_in"]))
        el = ET.SubElement(spine, "asset-clip", clip)
        if e.get("scale"):  # before the connected clips, as the DTD orders them
            ET.SubElement(el, "adjust-transform", scale=f"{e['scale']:g} {e['scale']:g}")
        # a connected clip's offset counts from its parent's `start`
        local = s0 + e["v_in"]
        music = tl.get("music")
        if k == 0 and music:
            f = tl["lanes"][music["path"]]
            ET.SubElement(el, "asset-clip", ref=lane_ref[music["path"]], name=f["name"], lane="-1",
                          offset=t(local), start=t(music["in"]), duration=t(music["frames"]))
        if e.get("layer"):
            f = tl["lanes"][e["layer"]["path"]]
            ET.SubElement(el, "asset-clip", ref=lane_ref[e["layer"]["path"]], name=f["name"],
                          lane="2" if tl["cutaways"] else "1", offset=t(local), start="0s",
                          duration=t(e["layer"]["frames"]))
        for c in tl["cutaways"]:  # anchored to the span it starts over, and may run past it
            if e["rec_in"] <= c["rec_in"] < e["rec_out"]:
                ET.SubElement(el, "asset-clip", ref=broll[c["path"]], name=c["name"], lane="1",
                              offset=t(local + c["rec_in"] - e["rec_in"]),
                              start=fcp_time(c["start"] + c["src_in"], c["rate"]),
                              duration=t(c["rec_out"] - c["rec_in"]), srcEnable="video")
    ET.indent(root)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n\n'
            + ET.tostring(root, encoding="unicode") + "\n")


def otio(tl):
    """OpenTimelineIO JSON text."""
    _reel_fields_dropped(tl, "otio")
    rate = float(tl["rate"])
    have = [bool(s["audio"]) for s in tl["sources"].values()]
    if any(have) and not all(have):
        raise InterchangeError("some sources have sound and some have none; OTIO's audio track "
                               "would not line up. Write fcpxml or edl")

    def rt(f, r=rate):
        return {"OTIO_SCHEMA": "RationalTime.1", "rate": r, "value": float(f)}

    def tr(a, d, r=rate):
        return {"OTIO_SCHEMA": "TimeRange.1", "duration": rt(d, r), "start_time": rt(a, r)}

    def media_clip(name, url, used, available):
        ref = {"OTIO_SCHEMA": "ExternalReference.1", "metadata": {}, "name": name,
               "available_range": available, "available_image_bounds": None, "target_url": url}
        return {"OTIO_SCHEMA": "Clip.2", "metadata": {}, "name": name,
                "source_range": used, "effects": [], "markers": [], "enabled": True,
                "media_references": {"DEFAULT_MEDIA": ref},
                "active_media_reference_key": "DEFAULT_MEDIA"}

    def clip(e, a, b):
        src = tl["sources"][e["src"]]
        s0 = src["start"]
        return media_clip(src["name"], src["url"], tr(s0 + a, b - a), tr(s0, src["frames"]))

    def cutaway_track():
        kids, at = [], 0
        for c in tl["cutaways"]:
            if c["rec_in"] > at:
                kids.append({"OTIO_SCHEMA": "Gap.1", "metadata": {}, "name": "",
                             "source_range": tr(0, c["rec_in"] - at), "effects": [],
                             "markers": [], "enabled": True})
            own = float(c["rate"])  # a cutaway's ranges count in its file's own frames
            length = (c["rec_out"] - c["rec_in"]) * c["rate"] / tl["rate"]
            kids.append(media_clip(c["name"], c["url"], tr(c["start"] + c["src_in"], length, own),
                                   tr(c["start"], c["frames"], own)))
            at = c["rec_out"]
        return track("V2", "Video", kids)

    def track(name, kind, children):
        return {"OTIO_SCHEMA": "Track.1", "metadata": {}, "name": name, "source_range": None,
                "effects": [], "markers": [], "enabled": True, "children": children, "kind": kind}

    tracks = [track("V1", "Video", [clip(e, e["v_in"], e["v_out"]) for e in tl["events"]])]
    if tl["cutaways"]:
        tracks.append(cutaway_track())
    if all(have):
        tracks.append(track("A1", "Audio", [clip(e, e["a_in"], e["a_out"]) for e in tl["events"]]))
    doc = {"OTIO_SCHEMA": "Timeline.1", "metadata": {}, "name": tl["title"],
           "global_start_time": rt(tl["record_start"]),
           "tracks": {"OTIO_SCHEMA": "Stack.1", "metadata": {}, "name": "tracks",
                      "source_range": None, "effects": [], "markers": [], "enabled": True,
                      "children": tracks}}
    return json.dumps(doc, indent=2) + "\n"


WRITERS = {"edl": edl, "fcpxml": fcpxml, "otio": otio}


# ---------------------------------------------------------------------------
# Build, report, command line
# ---------------------------------------------------------------------------

def build(manifest, fmt, clip=None, fps=None, media_root=None, title=None):
    """(text, report) for one clip of a validated manifest. The source is
    probed when it is on this machine."""
    if fmt not in WRITERS:
        raise InterchangeError(f"format {fmt!r} is not one of {', '.join(FORMATS)}")
    media = {s["id"]: probe(s["path"]) if os.path.isfile(s["path"]) else None
             for s in cutlist.sources(manifest)}
    tl = timeline(manifest, clip=clip, fps=fps, media=media, media_root=media_root, title=title)
    return WRITERS[fmt](tl), report(tl, fmt)


def report(tl, fmt):
    """The parameters and totals of a written timeline."""
    src, rate = tl["source"], tl["rate"]
    return {"format": fmt, "clip": tl["clip"], "title": tl["title"], "fps": fmt_rate(rate),
            "drop_frame": tl["drop"], "record_start": timecode(tl["record_start"], rate, tl["drop"]),
            "source": src["name"], "url": src["url"], "probed": src["probed"],
            "sources": [s["name"] for s in tl["sources"].values()],
            "source_tc": timecode(src["start"], rate, tl["drop"]), "size": list(src["size"]),
            "audio": src["audio"], "spans": len(tl["events"]), "frames": tl["frames"],
            "seconds": round(float(tl["frames"] / rate), 3),
            "split_edits": sum(1 for e in tl["events"] if e["lead"] or e["tail"]),
            "transitions": sum(1 for e in tl["events"] if e.get("transition")),
            "scaled": sum(1 for e in tl["events"] if e.get("scale")),
            "layers": sum(1 for e in tl["events"] if e.get("layer")),
            "music": os.path.basename(tl["music"]["path"]) if tl.get("music") else None,
            "cutaways": 0 if fmt == "edl" else len(tl["cutaways"]),  # what the file holds
            "warnings": list(tl["warnings"])}


def summary(rep):
    """One line."""
    return (f"{rep['format']} {rep['title']}: {rep['spans']} span(s), {rep['frames']} frames "
            f"({rep['seconds']} s) at {rep['fps']}{' DF' if rep['drop_frame'] else ''}, source TC "
            f"{rep['source_tc']}{'' if rep['probed'] else ' (assumed)'}, "
            f"{rep['split_edits']} split edit(s)" +
            (f", {rep['cutaways']} cutaway(s)" if rep["cutaways"] else "") +
            (f", {rep['transitions']} dissolve(s), {rep['scaled']} scaled, {rep['layers']} "
             f"layer(s), music {rep['music'] or 'none'}"
             if rep["transitions"] or rep["scaled"] or rep["layers"] or rep["music"] else ""))


def add_arguments(p):
    p.add_argument("manifest", help="a cut manifest (see rpresolve/cutlist.py)")
    p.add_argument("--format", required=True, choices=FORMATS)
    p.add_argument("--out", required=True, help="the file to write, outside any git working tree")
    p.add_argument("--clip", help="the manifest clip to write (needed when it holds more than one)")
    p.add_argument("--fps", help="frame rate: 30000/1001, 29.97, 25 (default: the manifest's)")
    p.add_argument("--media-root", help="the folder the media URL names, on the machine that "
                                        "imports the file (default: the manifest's source folder)")
    p.add_argument("--title", help="the timeline's name (default: the clip's name)")


def run(args):
    try:
        problem = paths.out_problem(args.out, any_git_tree=True)
        if problem:
            raise paths.OutputRefused(problem)
        manifest = cutlist.load_manifest(args.manifest, allow_no_speech=True)
        named = ([("manifest", args.manifest)]  # every file the manifest names
                 + [(what, s.get(key)) for s in cutlist.sources(manifest) for key, what in
                    (("path", "source"), ("words", "words file"), ("approved_text", "approved text"))]
                 + [(what, x.get("path")) for key, what in
                    (("cutaways", "cutaway file"), ("overlays", "overlay file"), ("sfx", "sfx file"))
                    for x in manifest.get(key) or [] if isinstance(x, dict)]
                 + [("music file", (manifest.get("music") or {}).get("path"))]
                 + [("layer file", (s.get("layer") or {}).get("path"))
                    for c in manifest["clips"] for s in c["spans"]])
        for label, p in named:
            if isinstance(p, str) and p and (os.path.realpath(args.out) == os.path.realpath(p) or (
                    os.path.exists(args.out) and os.path.exists(p) and os.path.samefile(args.out, p))):
                raise paths.OutputRefused(f"--out {args.out} is the {label}; write the "
                                          f"{args.format} elsewhere")
        text, rep = build(manifest, args.format, clip=args.clip, fps=args.fps,
                          media_root=args.media_root, title=args.title)
        from resolve_survey import write_report  # atomic: temp file, then replace
        write_report(args.out, text)  # a hard link into a git tree keeps its old content
    except (OSError, ValueError) as e:  # InterchangeError, CutlistError, OutputRefused, bad JSON
        print(f"interchange: {e}", file=sys.stderr)
        return 2
    for w in rep["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    print(f"{summary(rep)} -> {args.out}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m rpresolve.interchange",
                                description=__doc__.split("\n\n")[0])
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
