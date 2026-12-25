"""
assemble: a method manifest (methods.to_manifest) as a new ' [auto]' timeline, built
with MediaPool.AppendToTimeline.

import_timeline reads FCPXML, which carries one frame rate for source and record, so it
cannot place a 30 or 60 fps clip on a 24 fps timeline. This command can: every span is
appended as a clip info whose source frames are counted at the clip's own rate
(resolve-traps.md T1).

Offline, the command prints the plan: each span's file, its in point and its length in
timeline frames, and the music. `apply_assemble`, the work behind the MCP tool, is the
guarded write. It makes one new timeline and nothing else that could be mistaken for
someone's work: the clips it needs are imported into a bin named 'methods [auto]' (made
when missing), the timeline takes the project's frame rate (T2) and gets its own size
and fill-and-crop scaling, a span's static scale becomes the item's zoom, a source a person
recorded as squeezed in the height (a factor below 1, squeeze.py) gets that factor as its
item's Zoom X with Zoom Y left at the scale, and the
manifest's `music` {path, in} is cut by ffmpeg into a bed (musicbed.py: the in point and
the length of the picture plus the end black, a one second fade out baked into a 24-bit
48 kHz WAV) and the bed goes on A1 from the first frame. SetFades is not used: it reads back
and does not render (resolve-traps.md T18). A dissolve is added with
TimelineItem.AddTransition (Cross Dissolve, centred on the cut) and read back; any other
transition is listed under not_built. The manifest's `effects`, `method.ui_steps` and
`method.api_steps` are other tools' work, so every ui_step and api_step is listed under
not_built too: the dry run, the summary and the write journal then name what is still to do.
The one ui_step left out is the end black's, when the music bed or the silence file holds
that black: it is built here.
Everything placed is read back.

Windows over the outgoing shot (fusion-macros.md, "Transitions"). A scale-window or
crop-window leaves the picture around the window transparent, and on one track that is
black. The operator's rule is that the outgoing shot keeps playing under the window, so a
span that carries one of those effects in the manifest's `effects` gets a plate: the previous span's clip, counted on from its out point for as many frames as the
window needs (windowplate.py: 37 for scale-window, 26 for crop-window, never more than the
span), placed on V1 at the span's first frame with the previous span's static scale. Higher
tracks draw on top, so the montage then goes on V2 with every span in the order and
numbering it always had, and V1 holds only the plates. A manifest without such a span is
built on V1 alone, as before; the result's `track` says which. A plate needs the outgoing
source to run on past its out point: the plan refuses when ffprobe finds less, and says
so in the dry run. The first span has no shot before it; its window opens over black and
the plan lists that under not_built. apply_effect, apply_grade, vertical_apply and
reframe_apply all take `track`: pass the result's `track` for the montage, and grade V1
too, since the plates are picture.

Colour (resolve-traps.md T30). A clip with no Input Color Space tag keeps Rec.709, so a log
file imported here would render in log. The dry run therefore runs `detect` on every source
and lists, per file, the input colour space detect found and what the clip reads when it is
already in the 'methods [auto]' bin. The real run does what `ingest` does for its own imports
and no more: a clip this run imports (a new clip, even when the same file sits in another bin)
and detect can pin gets Input Color Space (and Data Level) through the checked write, on a
colour-managed project only. A clip that was in the pool before the run is never written, by
clip id; when detect calls it log and it reads Rec.709 the run reports a problem. A file detect
cannot pin gets a note and no tag.
"""

import json
import math
import os
import wave

from rpresolve import api, cli, cutlist, ledgercheck
from rpresolve import cut as rpcut
from rpresolve import colormgmt as cm
from rpresolve import detect as rpdetect
from rpresolve import ingest as rpingest
from rpresolve import delivercheck as dc
from rpresolve import methods, musicbed, transitions
from rpresolve import squeeze as rpsqueeze
from rpresolve import paths as rppaths
from rpresolve import snapshot, windowplate
from rpresolve.workflows import AUTO, Refused, _check, check_exclude, plan_sha

NAME = "assemble"
HELP = "Offline: print the timeline a method manifest would be assembled into"

BIN = "methods [auto]"
SIZE = (3840, 2160)
TOUCH_S = 0.02         # two spans of one file this close in time are one continuous take
# detect's spaces that are display video already; any other pinned space needs its input tag
DISPLAY_SPACES = {rpdetect.CS_REC709, rpdetect.CS_CAMERA_SDR, rpdetect.CS_SRGB}


def _black_frames(manifest, fps):
    end = str((manifest.get("method") or {}).get("end") or "")
    try:
        return int(round(float(end.split(":")[1]) * fps)) if end.startswith("black:") else 0
    except (IndexError, ValueError):
        return 0


def source_rate(paths):
    """The one whole frame rate, 30 at most, that every source's video runs at; else None
    (mixed, NTSC, slow-motion capture, or a file ffprobe cannot read)."""
    rates = set()
    for path in paths:
        try:
            dc.check_tools(ffmpeg=False)
            v = dc._video_stream(dc.probe(path))
        except (dc.ToolMissing, dc.CheckError):
            return None
        rates.add(dc.rate((v or {}).get("avg_frame_rate")))
    r = rates.pop() if len(rates) == 1 else None
    return int(r) if r and r.denominator == 1 and r <= 30 else None


def plan(manifest, exclude=None, fps=None, bed_dir=None):
    """The plan a manifest (a path or the dict) assembles into: {fps, spans: [{index,
    path, in, frames, scale, continues, window?, plate?}], frames, black_frames, music,
    track, not_built}. A span with a scale-window or crop-window after the first has
    `window` (the effect) and `plate` (frames of the outgoing shot it needs); `track` is
    the video track the montage goes on, 2 when any span has a plate, else 1.
    `exclude` (absolute path) is the operator's exclude list; `exclude` in the plan is its
    path, takes and hash, with `matches` empty (a match is refused), or None with
    `exclude_note` saying nothing was checked. not_built names every ui_step and api_step
    of the manifest's method but the end black's, when this tool holds that black: under
    music, or in a silence file, which needs a manifest path or `bed_dir` (silence_plan).
    Raises Refused on a manifest that does not validate or holds more than one clip, or
    names an excluded take (a span's source or the music)."""
    silence_home = isinstance(manifest, str) or bed_dir is not None
    if isinstance(manifest, str):
        try:
            with open(manifest, encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError) as e:
            raise Refused(f"cannot read the manifest: {e}")
    try:
        cutlist.validate_manifest(manifest, allow_no_speech=True)
    except cutlist.CutlistError as e:
        raise Refused(str(e))
    if len(manifest["clips"]) != 1:
        raise Refused("a method manifest holds one clip")
    ex = check_exclude(
        exclude,
        lambda takes: [f"span {i + 1} {os.path.basename(src)} ({take})"
                       for i, src, take in cutlist.exclude_matches(manifest, takes)]
        + [f"music {os.path.basename(src)} ({take})"
           for src, take in cutlist.exclude_music_matches(manifest, takes)],
        "the manifest")
    fps = float(fps or manifest["fps"])
    paths = {s["id"]: s["path"] for s in cutlist.sources(manifest)}
    spans, not_built, prev = [], [], None
    for i, span in enumerate(manifest["clips"][0]["spans"]):
        path = paths[span.get("source") or next(iter(paths))]
        n = cutlist.frame(span["out"], fps) - cutlist.frame(span["in"], fps)
        if n < 1:
            raise Refused(f"span {i} is shorter than a frame")
        row = {"index": i + 1, "path": path, "in": span["in"], "frames": n,
               "scale": span.get("scale"),
               "continues": bool(prev and prev[0] == path and abs(span["in"] - prev[1]) < TOUCH_S)}
        win = windowplate.window_effect(manifest.get("effects"), i)
        if win and i:
            row["window"], row["plate"] = win, windowplate.plate_frames(win, n)
        elif win:
            not_built.append(f"the {win} on item 1: no shot before it to open over, so it "
                             "opens over black")
        tr = span.get("transition")
        if tr and tr.get("type") == "dissolve" and i and int(tr.get("frames") or 0) > 0:
            row["transition"] = {"type": "Cross Dissolve", "frames": int(tr["frames"])}
        elif tr:
            not_built.append(f"the {tr.get('type')} into item {i + 1} "
                             f"({tr.get('frames')} frames): placed as a cut")
        spans.append(row)
        prev = (path, span["out"])
    not_built += [f"the {e['effect']} on item {e['span_index'] + 1}: placeholder effect "
                  "(replace placeholder with your own params before apply_effect)"
                  for e in manifest.get("effects") or [] if e.get("placeholder")]
    not_built += [f"the {e['effect']} into item {e['span_index'] + 1}: not built by this tool "
                  "(the draft farm draws it)" for e in manifest.get("effects") or []
                  if e.get("effect") in transitions.IDS]
    method = manifest.get("method") or {}
    black_held = _black_frames(manifest, fps) and (manifest.get("music") or silence_home)
    not_built += [f"{s.get('target')}: {s.get('control')} {s.get('value')}, screen step on "
                  f"{s.get('page')}" for s in method.get("ui_steps") or []
                  if not (black_held and s.get("panel") == methods.END_PANEL)]
    not_built += [f"{s.get('target')}: {s.get('tool')} {json.dumps(s.get('args'), sort_keys=True)}"
                  ", applied by API after the build" for s in method.get("api_steps") or []]
    not_built += cutlist.unbuilt_lines(manifest, "assemble_timeline", ("squeeze",),
                                       ("audio_lead", "audio_tail", "layer", "cutout"))
    total = sum(r["frames"] for r in spans)

    def at(f):  # frames are counted at the manifest's rate; a build at another rate keeps the time
        return cutlist.frame(int(f) / float(manifest["fps"]), fps)

    cutaways, end = [], 0
    for i, c in enumerate(manifest.get("cutaways") or []):
        f, n = at(c["frame"]), cutlist.frames(c, fps)
        if n < 1:
            raise Refused(f"cutaway {i + 1} is shorter than a frame")
        if f < end or f + n > total:
            raise Refused(f"cutaway {i + 1} lands on frames {f} to {f + n - 1} at {fps:g} fps, which "
                          f"overlaps the cutaway before it or runs past the {total} frames; pass "
                          f"fps {manifest['fps']:g} to build at the manifest's rate")
        cutaways.append({"index": i + 1, "path": c["path"], "in": float(c["in"]),
                         "frames": n, "frame": f})
        end = f + n
    overlays = [{"index": i + 1, "path": o["path"], "frame": at(o["frame"]),
                 "frames": max(1, at(int(o["frame"]) + int(o["frames"])) - at(o["frame"]))}
                for i, o in enumerate(manifest.get("overlays") or [])]
    overlays.sort(key=lambda r: (r["frame"], r["index"]))
    sfx = [{"index": i + 1, "path": s["path"], "frame": at(s["frame"])}
           for i, s in enumerate(manifest.get("sfx") or [])]
    sfx.sort(key=lambda r: (r["frame"], r["index"]))
    if ex:
        extra_hits = [f"cutaway {c['index']} {os.path.basename(c['path'])} ({t})"
                      for c in cutaways for t in cutlist.named_by(c["path"], ex["takes"])]
        extra_hits += [f"sfx {s['index']} {os.path.basename(s['path'])} ({t})"
                       for s in sfx for t in cutlist.named_by(s["path"], ex["takes"])]
        if extra_hits:
            raise Refused("excluded take(s) in the manifest: " + "; ".join(extra_hits))
    try:
        wide = {p: rpsqueeze.answer(p)
                for p in sorted(set(paths.values()) | {c["path"] for c in cutaways})}
    except rpsqueeze.SqueezeError as e:
        raise Refused(str(e))
    # Every anamorphic source; `set` is whether this tool writes its pixel aspect ratio: from a
    # person's record, or the owner's setting for a header with no lens. A BRAW file is written
    # with a warning (desqueeze_plan): Resolve desqueezes it by its own tag, so a PAR as well
    # may squeeze it twice.
    # A factor below 1 is a squeeze in the height. The clip's pixel aspect ratio has no setting
    # for that, so it is never written; each item of that source takes Zoom X = factor instead.
    squeeze = [{"path": p, "factor": f, "where": where,
                "set": f > 1 and where in ("record", "no lens")}
               for p, (f, where) in wide.items() if f and f != 1]
    for row in spans + cutaways:
        f = wide[row["path"]][0]
        if f and f < 1:
            row["zoom_x"] = f
    sound = manifest.get("camera_sound", False)
    if not isinstance(sound, bool):
        raise Refused("camera_sound is true or false")
    lufs = manifest.get("camera_sound_lufs")
    if lufs is not None:
        if not sound:
            raise Refused("camera_sound_lufs is the level of the camera sound bed: set camera_sound true")
        if isinstance(lufs, bool) or not isinstance(lufs, (int, float)) or not -70 <= lufs <= 0:
            raise Refused("camera_sound_lufs is a number from -70 to 0 (LUFS)")
    music = manifest.get("music")
    if music is not None and not (isinstance(music, dict) and os.path.isabs(str(music.get("path")))):
        raise Refused("music is {path (absolute), in}")
    gain = manifest.get("music_gain_db")
    if gain is not None:
        if not music:
            raise Refused("music_gain_db is the level of the music bed: set music")
        if isinstance(gain, bool) or not isinstance(gain, (int, float)) or not -40 <= gain <= 12:
            raise Refused("music_gain_db is a number from -40 to 12 (dB)")
    mlufs = manifest.get("music_lufs")
    if mlufs is not None:
        if not music:
            raise Refused("music_lufs is the level of the music bed: set music")
        if sound:
            raise Refused("music_lufs sets the music alone; with camera_sound the mix is "
                          "levelled by camera_sound_lufs and music_gain_db and checked as `mix`")
        if gain is not None:
            raise Refused("music_lufs and music_gain_db both set the bed's gain: give one")
        if isinstance(mlufs, bool) or not isinstance(mlufs, (int, float)) or not -40 <= mlufs <= -5:
            raise Refused("music_lufs is a number from -40 to -5 (LUFS)")
    fade = manifest.get("camera_sound_fade_s")
    if fade is not None:
        if not sound:
            raise Refused("camera_sound_fade_s fades the camera sound out: set camera_sound true")
        if (isinstance(fade, bool) or not isinstance(fade, (int, float)) or not 0 < fade <= 5
                or fade > spans[-1]["frames"] / fps / 2):
            raise Refused("camera_sound_fade_s is a number above 0 and at most 5 seconds, and at "
                          "most half the last shot")
    return {"fps": fps, "spans": spans, "frames": total,
            "black_frames": _black_frames(manifest, fps),
            "music": {"path": music["path"], "in": float(music.get("in") or 0)} if music else None,
            "track": 2 if any(r.get("plate") for r in spans) else 1,
            "cutaways": cutaways, "overlays": overlays, "sfx": sfx,
            "sound": sound, "sound_lufs": lufs, "music_gain_db": float(gain or 0),
            "music_lufs": mlufs, "sound_fade_s": fade, "squeeze": squeeze,
            "not_built": not_built, "exclude": ex,
            "exclude_note": cutlist.exclude_note(ex)}


def _clip_fps(clip, fallback):
    try:
        f = float(str(clip.GetClipProperty("FPS")).split()[0])
        return f if 1 < f < 1000 else fallback
    except (TypeError, ValueError, IndexError):
        return fallback


def _bin(media_pool, root, make):
    for f in root.GetSubFolderList() or []:
        if f.GetName() == BIN:
            return f
    return media_pool.AddSubFolder(root, BIN) if make else None


def _all_clips(root):
    """Every clip in the media pool, all bins."""
    stack = [root]
    while stack:
        folder = stack.pop()
        yield from folder.GetClipList() or []
        stack.extend(folder.GetSubFolderList() or [])


def _pool_paths(root):
    """The normalised File Path of every clip in the media pool, all bins."""
    return {rpingest.norm_path(p) for p in (c.GetClipProperty("File Path") for c in _all_clips(root))
            if p}


def _squeeze_set(p):
    return {s["path"]: s["factor"] for s in p["squeeze"] if s["set"]}


def _ready(clip, detected, data_level, factor):
    """True when a pool clip already reads what this run would write on a new import of its
    file, so the build can use it and write nothing on it."""
    def read(key):
        return str(clip.GetClipProperty(key) or "")
    par = read(PAR)
    return ((not detected or read("Input Color Space") == detected)
            and (not data_level or read("Data Level") == data_level)
            and (par == par_text(factor) if factor else par in ("", SQUARE)))


def reused_clips(root, colour, p):
    """{path: clip} for the colour rows marked 'reuse': the pool clip, in any bin, that
    already reads as wanted (ingest's, usually), so no second copy is imported."""
    rows = {rpingest.norm_path(r["path"]): r for r in colour["sources"] if r["action"] == "reuse"}
    found, squeeze = {}, _squeeze_set(p)
    for clip in _all_clips(root):
        row = rows.get(rpingest.norm_path(clip.GetClipProperty("File Path") or ""))
        if row and row["path"] not in found and _ready(clip, *row["wants"], squeeze.get(row["path"])):
            found[row["path"]] = clip
    return found


def _wrong(detected, current):
    """A problem line when detect pins a space that is not display video (log, HLG) and the
    clip reads Rec.709: the picture would render unconverted."""
    if (detected and detected not in DISPLAY_SPACES and detected != rpdetect.CS_CAMERA_RAW
            and str(current or "").startswith("Rec.709")):
        return (f"detect says '{detected}' and the clip reads '{current}'; it was in the pool "
                f"before this run, so it is left as it is. Set its Input Color Space in "
                f"Resolve or it renders without its input transform (T30)")
    return ""


def colour_plan(project, root, p):
    """Read-only: {managed, science, sources, notes}. One source row per picture file, in
    span order: {path, camera, profile, detected, data_level, in_pool, current, action,
    flag, note}. detected is detect's input colour space ('' when it cannot pin the file),
    in_pool whether the file is a clip anywhere in the pool, current what the clip the
    timeline will use reads (None when this run will import it). The build reuses a clip in
    the 'methods [auto]' bin, or one in any bin that already reads what it would write, and
    imports any other file as a new clip, so action is 'left' (in that bin before this run:
    never written), 'reuse' (a pool clip that already reads as wanted: never written), 'tag'
    (a new import detect can pin: the build writes it, even when the file also sits in
    another bin) or 'none' (nothing to write; the note says why)."""
    science = str(project.GetSetting("colorScienceMode") or "")
    managed = science.startswith("davinciYRGBColorManaged")
    paths = list(dict.fromkeys(r["path"] for r in p["spans"] + p["cutaways"]))
    notes, err = [], ""
    try:
        rows, _ = rpdetect.detect_paths(paths)
        rows = rpingest.with_answers(rows)
    except rpdetect.DetectError as e:
        rows, err = [], f"detect did not run: {e}"
        notes.append(err)
    folder = _bin(None, root, make=False)  # the build's own test: a File Path in this bin is reused
    in_bin = {c.GetClipProperty("File Path"): c for c in folder.GetClipList() or []} if folder else {}
    pool, squeeze = {}, _squeeze_set(p)
    for c in _all_clips(root):
        pool.setdefault(rpingest.norm_path(c.GetClipProperty("File Path") or ""), []).append(c)
    det = {rpingest.norm_path(r["path"]): r for r in rows}
    ent = {rpingest.norm_path(e["path"]): e
           for e in rpingest.plan_ingest(rows, list(in_bin), parent=BIN)}
    sources = []
    for path in paths:
        key = rpingest.norm_path(path)
        d, e, clip = det.get(key), ent.get(key), in_bin.get(path)
        row = {"path": path, "camera": (d or {}).get("camera", ""),
               "profile": (d or {}).get("profile", ""),
               "detected": (d or {}).get("input_color_space", ""),
               "data_level": rpingest.DATA_LEVELS.get((d or {}).get("data_level", ""), ""),
               "in_pool": key in pool,
               "current": str(clip.GetClipProperty("Input Color Space") or "") if clip else None,
               "action": "none", "flag": "", "note": ""}
        if clip is not None:
            row["action"] = "left"
            row["flag"] = _wrong(row["detected"], row["current"]) if managed else ""
        elif e is None:
            row["note"] = err or "detect gave no row for this file; not tagged"
        elif not managed:
            row["note"] = "project is not colour managed; nothing is written"
        elif e["action"] == rpingest.TAG:
            row["action"] = "tag"
            if row["in_pool"]:
                row["note"] = ("also in another bin; this run imports its own copy and tags "
                               "that one, the existing clip is not touched")
        else:
            row["note"] = e["reason"] + "; not tagged"
        if clip is None:
            tags = managed and e is not None and e["action"] == rpingest.TAG
            wants = (row["detected"], row["data_level"]) if tags else ("", "")
            ready = next((c for c in pool.get(key, []) if _ready(c, *wants, squeeze.get(path))), None)
            if ready is not None:
                row.update(action="reuse", wants=wants, note="" if tags else row["note"],
                           current=str(ready.GetClipProperty("Input Color Space") or ""))
        sources.append(row)
    if not managed:
        notes.append(f"colorScienceMode is '{science}': Input Color Space tags only take effect "
                     "under DaVinci YRGB Color Managed, so none is written")
    spaces = sorted({r["detected"] for r in sources if r["detected"]})
    if len(spaces) > 1:
        notes.append("the sources carry more than one input colour space ("
                     + "; ".join(spaces) + "): one edit uses one camera profile")
    notes.extend(f"{os.path.basename(r['path'])}: {r['note']}" for r in sources
                 if r["note"] and managed and not err)
    return {"managed": managed, "science": science, "sources": sources, "notes": notes}


def _video_seconds(path):
    """The picture's length in seconds (its video stream, else the container); None when
    ffprobe is missing or reads no length (a BRAW file, say)."""
    try:
        dc.check_tools(ffmpeg=False)
        info = dc.probe(path)
    except (dc.ToolMissing, dc.CheckError):
        return None
    streams = [x for x in info.get("streams") or [] if x.get("codec_type") == "video"]
    for d in [x.get("duration") for x in streams] + [(info.get("format") or {}).get("duration")]:
        try:
            if float(d) > 0:
                return float(d)
        except (TypeError, ValueError):
            pass
    return None


def plate_handles(p):
    """The plates the plan puts on V1, one row each: {into, window, frames, record, source,
    handle_s}. record is the frame (from the timeline's start) where the span and its plate
    begin; handle_s the seconds of the outgoing source after its out point, None when
    ffprobe cannot read the file (the read-back then catches a short plate). Raises Refused
    when a source ends inside its plate, the way the draft farm does."""
    rows, record = [], 0
    for prev, r in zip([None] + p["spans"], p["spans"]):
        if r.get("plate"):
            have = _video_seconds(prev["path"])
            row = {"into": r["index"], "window": r["window"], "frames": r["plate"],
                   "record": record, "source": os.path.basename(prev["path"]),
                   "handle_s": None}
            if have is not None:
                row["handle_s"] = round(have - (prev["in"] + prev["frames"] / p["fps"]), 3)
                if row["handle_s"] < r["plate"] / p["fps"] - 0.5 / p["fps"]:
                    raise Refused(
                        f"item {r['index']}: the {r['window']} opens over item {prev['index']} "
                        f"playing on for {r['plate']} frames, and {row['source']} has "
                        f"{max(row['handle_s'], 0):.2f} s after its out point "
                        f"({r['plate'] / p['fps']:.2f} s needed). Pick a later out point or "
                        "a longer take, or another effect.")
            rows.append(row)
        record += r["frames"]
    return rows


def bed_folder(manifest, bed_dir):
    """The absolute folder baked audio goes in: bed_dir, else beside the manifest file; refused
    when neither is known or the folder sits inside a git working tree (client audio)."""
    if bed_dir is None and isinstance(manifest, str):
        bed_dir = os.path.dirname(os.path.abspath(manifest))
    if not bed_dir or not os.path.isabs(bed_dir):
        raise Refused("the music is baked into a bed file: give bed_dir, an absolute folder "
                      "(the manifest has no file path to put it beside)")
    if rppaths.in_any_git_tree(bed_dir):
        raise Refused(f"bed_dir {bed_dir} is inside a git working tree. The bed is cut from "
                      "the client's music; write it outside any repository.")
    return bed_dir


def bed_plan(p, manifest, bed_dir, tl_fps):
    """The music bed this plan places on A1 (musicbed.spec), or None without music. The bed
    goes in bed_dir, else beside the manifest file; refused when neither is known, when
    the folder sits inside a git working tree (the bed is client audio), or when the music
    runs out before the bed does (ffprobe, so the dry run says it, not only the real run)."""
    if not p["music"]:
        return None
    bed_dir = bed_folder(manifest, bed_dir)
    try:
        bed = musicbed.spec(p["music"]["path"], p["music"]["in"],
                            round((p["frames"] + p["black_frames"]) / tl_fps, 4), bed_dir,
                            gain_db=p["music_gain_db"])
        if not os.path.isfile(bed["path"]):  # a bed already cut was long enough
            musicbed.check_source(bed["src"], bed["in"], bed["seconds"])
        return bed
    except musicbed.BedError as e:
        raise Refused(str(e))


def tail_plan(p, bed_dir, tl_fps):
    """The last shot's camera sound baked with its fade out (musicbed.spec), or None without
    camera_sound_fade_s. SetFades does not render (T18), so the fade is in a file that takes
    the last shot's place on A1: the first audio stream, the span's own range."""
    if not p["sound_fade_s"]:
        return None
    last = p["spans"][-1]
    try:
        return musicbed.spec(last["path"], last["in"], round(last["frames"] / tl_fps, 4),
                             bed_dir, fade=p["sound_fade_s"], tag="camtail")
    except musicbed.BedError as e:
        raise Refused(str(e))


def silence_plan(p, manifest, bed_dir, tl_fps):
    """The silent file that holds the manifest's end black, or None. A timeline ends at its
    last item, so without one the black is not rendered; a music bed already covers it.
    None too with nowhere to put it: a manifest passed as a dict, with no bed_dir."""
    if p["music"] or not p["black_frames"] or (bed_dir is None and not isinstance(manifest, str)):
        return None
    n = int(round(p["black_frames"] / tl_fps * 48000))
    return {"frames": p["black_frames"], "samples": n,
            "path": os.path.join(bed_folder(manifest, bed_dir), f"end-black-silence-{n}.wav")}


def _write_silence(row):
    if not os.path.isfile(row["path"]):
        os.makedirs(os.path.dirname(row["path"]), exist_ok=True)
        with rppaths.atomic_path(row["path"]) as tmp:
            with wave.open(tmp, "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(bytes(4 * row["samples"]))


def _end_black(tl, media_pool, clip, row, p, tl_fps, problems):
    """The silence from the picture's last frame for the end black's length, on A1, or A2
    under camera sound (the music's own track rule), read back."""
    first, track = int(tl.GetStartFrame()), 2 if p["sound"] else 1
    if track > 1 and not (tl.AddTrack("audio") and int(tl.GetTrackCount("audio") or 0) >= track):
        problems.append(f"the end black: could not add A{track}; a render stops short of it")
        return
    af = _clip_fps(clip, tl_fps)
    af = af if 20 < af < 70 else tl_fps
    media_pool.AppendToTimeline([{"mediaPoolItem": clip, "startFrame": 0,
                                  "endFrame": int(math.ceil(row["frames"] * af / tl_fps - 1e-6)),
                                  "mediaType": 2, "trackIndex": track,
                                  "recordFrame": first + p["frames"]}])
    items = tl.GetItemListInTrack("audio", track) or []
    end = first + p["frames"] + row["frames"]
    if len(items) != 1 or abs(int(tl.GetEndFrame()) - end) > 1:
        problems.append(f"the end black: the timeline ends at frame {int(tl.GetEndFrame()) - first}, "
                        f"planned {p['frames'] + row['frames']}; a render stops short of the black")


def _bake(bed, camera=False):
    """Make the bed file unless the same one (same name) is already there; 'baked' or
    'reused'. A failure is a refusal: nothing has gone into Resolve yet."""
    if os.path.isfile(bed["path"]):
        return "reused"
    try:
        musicbed.bake(bed["src"], bed["in"], bed["seconds"], bed["fade_s"], bed["path"],
                      gain_db=bed["gain_db"], max_frac=0.5 if camera else 0.25,
                      first_stream=camera)
    except musicbed.BedError as e:
        raise Refused(f"the music bed was not made, nothing was written to Resolve: {e}")
    return "baked"


def apply_assemble(resolve, project_name, name, manifest, width=SIZE[0], height=SIZE[1],
                   dry_run=True, project_id=None, expect_sha=None, check_cancel=None,
                   bed_dir=None, exclude=None, ledger=None, draft=None, override=None, fps=None):
    """Build the manifest as a new timeline `name` (must end ' [auto]'). Refused, writing
    nothing: a name that exists, a manifest whose fps is not the project's timeline rate
    (a scripted timeline takes the project's), a source or music file that is missing, a
    music bed that cannot be made or has no safe folder (bed_dir, see bed_plan), a window
    span whose outgoing source ends inside its plate (plate_handles). fps (a rate Resolve
    spells, 24 or 29.97) gives the new timeline its own frame rate, set while it is empty and
    read back, the project's left alone; it must be the manifest's rate. Omitted, the
    timeline takes the sources' rate when every source shares one whole rate of 30 or less
    (rate_note says so), else the project's (T2).
    Returns {project, timeline, rate, size, track, plan, colour, bed, plates, plan_sha,
    dry_run, created, items, audio, problems, left_behind, ui_restore_problems,
    exit_status}; track is the video track the montage is on (2 when plates are on V1),
    plates the plate rows (plate_handles, each with `placed` after a real run); bed is the music
    bed's spec and its result ('would bake', 'would reuse', then 'baked' or 'reused'), and
    the plan hash holds the spec; colour is colour_plan's rows (shown by the dry run,
    completed by the real one); exit_status 1 when a read-back
    differs or a clip that was in the pool is log by detect and reads Rec.709. A timeline that was made and is not right is left in place and
    named under left_behind: nothing is deleted. ledger (the absolute path of a drafts.json)
    and draft (the picked plan) check the manifest's effects against what the draft drew
    (ledgercheck): the dry run flags each one marked not_drawn, a real run refuses unless
    override names it, and a ledger that is not this manifest's is refused; `ledger` in the
    result is the report, and it is part of the plan hash."""
    from rpresolve import deliver
    if not name.endswith(AUTO):
        raise Refused(f"the timeline name must end with '{AUTO}' (got '{name}').")
    p = plan(manifest, exclude, bed_dir=bed_dir)
    rate_note = None
    if fps is None:
        own = source_rate(sorted({r["path"] for r in p["spans"]}))
        if own:
            if abs(own - p["fps"]) > 0.01:
                rate_note = (f"built at the sources' {own} fps; the manifest says {p['fps']:g} "
                             f"(pass fps {p['fps']:g} to keep it)")
                p = plan(manifest, exclude, fps=own, bed_dir=bed_dir)
            fps = own  # also when the manifest already says it and the project does not
    led = ledger and ledgercheck.load(ledger, draft)
    report = ledgercheck.check(led, ledgercheck.must_match(led, manifest), override)
    missing = sorted({r["path"] for r in p["spans"] if not os.path.isfile(r["path"])}
                     | {c["path"] for c in p["cutaways"] if not os.path.isfile(c["path"])}
                     | {o["path"] for o in p["overlays"] if not os.path.isfile(o["path"])}
                     | {s["path"] for s in p["sfx"] if not os.path.isfile(s["path"])}
                     | ({p["music"]["path"]} if p["music"]
                        and not os.path.isfile(p["music"]["path"]) else set()))
    if missing:
        raise Refused("not on this machine: " + ", ".join(os.path.basename(m) for m in missing))
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    media_pool, root = api.media_pool_root(project)
    count = int(project.GetTimelineCount() or 0)
    if any(project.GetTimelineByIndex(i).GetName() == name for i in range(1, count + 1)):
        raise Refused(f"a timeline named '{name}' already exists; nothing is overwritten.")
    rate = str(fps if fps is not None else project.GetSetting("timelineFrameRate") or "")
    tl_fps = deliver.exact_fps(rate)
    if fps is not None and not tl_fps:
        raise Refused(f"fps '{fps}' is not a frame rate.")
    if not tl_fps or abs(tl_fps - p["fps"]) > 0.01:
        who = f"fps is {rate}" if fps is not None else (
            f"the project's timelines run at '{rate}'; a scripted timeline takes the project's "
            "rate (pass fps to give the new one its own)")
        raise Refused(f"the manifest runs at {p['fps']:g} fps and {who}.")
    if fps is not None and not float(tl_fps).is_integer() and not _project_rate(project, tl_fps):
        # Live 2026-12-10 on 21.2.1: on a timeline of a 24 fps project SetSetting took every
        # whole rate (24, 25, 30, 48, 120) and refused every NTSC one (23.976, 29.97, 47.952,
        # 59.94, 119.88), however spelled, before any clip was placed (resolve-traps.md, T2).
        raise Refused(f"Resolve's scripting refuses a timeline frame rate of {rate} in a project "
                      f"that runs at {project.GetSetting('timelineFrameRate')}: only a whole rate "
                      "is taken. Build at 30 (or 24, 60), or make a 29.97 project by hand and "
                      "build there without fps.")
    colour = colour_plan(project, root, p)
    reused = reused_clips(root, colour, p)
    desqueeze = desqueeze_plan(root, p, reused)
    shape = shape_plan(p, width, height)
    level = sound_level(p)
    folder = _bin(None, root, make=False)
    streams = camera_streams(p, {*reused, *(c.GetClipProperty("File Path") for c in
                                            (folder.GetClipList() or [] if folder else []))}
                             ) if p["sound"] else []
    tl_colour = {k: str(project.GetSetting(k) or "") for k in cm.TIMELINE_COLOUR_KEYS}
    music_lvl = music_level(p, bed_plan(p, manifest, bed_dir, tl_fps)) if p["music_lufs"] is not None else None
    if music_lvl:
        p["music_gain_db"] = music_lvl["gain_db"]
    bed = bed_plan(p, manifest, bed_dir, tl_fps)
    tail = tail_plan(p, bed_folder(manifest, bed_dir), tl_fps) if p["sound_fade_s"] else None
    silence = silence_plan(p, manifest, bed_dir, tl_fps)
    mix = (mix_peak(p, bed, level, tail) if bed and p["sound"]
           else bed_peak(bed) if bed and p["music_gain_db"] > 0 else None)
    plates = plate_handles(p)
    sha = plan_sha("assemble", pin.unique_id, name, rate, width, height, p, colour, bed, plates,
                   report, tl_colour, desqueeze, level, tail, mix, music_lvl, silence,
                   fps is not None)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "timeline": name, "rate": rate,
           "rate_note": rate_note,
           "size": [width, height], "track": p["track"], "plan": p, "colour": colour,
           "timeline_colour": tl_colour, "desqueeze": desqueeze, "shape": shape,
           "camera_level": level, "camera_streams": streams, "music_level": music_lvl, "camera_tail": tail, "mix": mix, "plates": plates, "exclude": p["exclude"], "exclude_note": p["exclude_note"],
           "bed": bed and {**bed, "result": "would reuse" if os.path.isfile(bed["path"])
                           else "would bake"},
           "plan_sha": sha, "ledger": report,
           "dry_run": dry_run,
           "end_black": silence, "created": None, "items": [], "transitions": [], "audio": None, "camera_audio": [],
           "cutaways": [], "overlays": [], "sfx": [], "problems": [], "left_behind": None,
           "ui_restore_problems": [], "exit_status": 0,
           "policy_warnings": [r["warning"] for r in desqueeze if r["warning"]]
           + rpsqueeze.open_lines(r["path"] for r in p["spans"])}
    if dry_run:
        return out
    ledgercheck.refuse_unless_overridden(report)
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the manifest, the name, the "
                      "project's frame rate or a source's colour differ); run the dry run "
                      "again and review it")
    # A PAR written on a clip that was in the pool before this run changes a person's clip.
    if any(r["action"] != "already" and r["current"] is not None for r in desqueeze):
        snapshot.project(pm, project)
    if bed:
        out["bed"]["result"] = _bake(bed)
        if music_lvl:
            read_back_music(music_lvl, bed["path"])
    if tail:
        out["camera_tail"]["result"] = _bake(tail, camera=True)
    if silence:
        _write_silence(silence)
    snap = api.UISnapshot(resolve, project)
    with snap:
        project = pin.check(pm)
        _build(out, project, media_pool, root, name, p, tl_fps, width, height,
               _check(pin, pm, check_cancel), fps)
    out["ui_restore_problems"] = snap.problems
    if out["problems"] and out["created"]:
        out["left_behind"] = name
    out["exit_status"] = 1 if out["problems"] else 0
    return out


def _project_rate(project, tl_fps):
    """True when tl_fps is the project's own timeline rate (nothing to set)."""
    from rpresolve import deliver
    have = deliver.exact_fps(project.GetSetting("timelineFrameRate"))
    return have is not None and abs(have - tl_fps) < 0.01


def _build(out, project, media_pool, root, name, p, tl_fps, width, height, check, fps=None):
    folder = _bin(media_pool, root, make=True)
    if not folder or not media_pool.SetCurrentFolder(folder):
        raise api.WriteNotApplied(f"could not open the bin '{BIN}'")
    have = {**reused_clips(root, out["colour"], p),
            **{c.GetClipProperty("File Path"): c for c in folder.GetClipList() or []}}
    music = out["bed"]["path"] if p["music"] else None  # the baked bed, never the original
    tail = out["camera_tail"]["path"] if out["camera_tail"] else None
    want = sorted({r["path"] for r in p["spans"]}
                  | {c["path"] for c in p["cutaways"]}
                  | {o["path"] for o in p["overlays"]}
                  | {s["path"] for s in p["sfx"]}
                  | ({music} if music else set())
                  | ({tail} if tail else set())
                  | ({out["end_black"]["path"]} if out["end_black"] else set()))
    new = [x for x in want if x not in have]
    imported = set()
    before = {c.GetUniqueId() for c in _all_clips(root)} if new else set()
    if new:
        for c in media_pool.ImportMedia(new) or []:
            have[c.GetClipProperty("File Path")] = c
            imported.add(c.GetClipProperty("File Path"))
    gone = [os.path.basename(x) for x in want if x not in have]
    if gone:
        raise api.WriteNotApplied("not imported: " + ", ".join(gone))
    check()
    _colour(out, have, imported, before)
    _desqueeze(out, have)
    if p["sound"]:
        _remap(out, have, imported, before, p)
    tl = media_pool.CreateEmptyTimeline(name)
    if not tl or tl.GetName() != name:
        raise api.WriteNotApplied(f"CreateEmptyTimeline('{name}') failed")
    out["created"] = {"name": name, "unique_id": api._safe_call(tl, "GetUniqueId")}
    out["current_timeline_reset"] = 0
    problems = out["problems"]
    plain_check = check

    def check():
        """Every append lands on the project's current timeline, so before each one that
        must still be this run's: set back (and read back) when a person switched, else stop."""
        plain_check()
        def key(t):
            return (api._safe_call(t, "GetUniqueId") or api._safe_call(t, "GetName")) if t else None
        mine = key(tl)
        if key(project.GetCurrentTimeline()) == mine:
            return
        was = api._safe_call(project.GetCurrentTimeline(), "GetName")
        if project.SetCurrentTimeline(tl) and key(project.GetCurrentTimeline()) == mine:
            out["current_timeline_reset"] += 1
            return
        raise api.WriteNotApplied(f"the current timeline is '{was}', not '{name}', and could not "
                                  f"be set back; nothing was appended to '{was}'")
    try:
        # a timeline with custom settings holds its own colour spaces, so the project's are
        # copied across; a project that reads none of them has nothing to copy
        colour = [(k, v) for k, v in out["timeline_colour"].items() if v]
        from rpresolve import deliver
        if fps is not None and not _project_rate(project, tl_fps):
            # fixed once the timeline holds a clip (T2), so first, read back as a number
            tl.SetSetting("useCustomSettings", "1")
            tl.SetSetting("timelineFrameRate", str(fps))
            got = tl.GetSetting("timelineFrameRate")
            if deliver.fps_number(got) is None or abs(deliver.fps_number(got) - tl_fps) > 0.01:
                raise api.WriteNotApplied(f"timelineFrameRate: wrote {fps}, read back {got!r}; "
                                          f"LEFT BEHIND: '{name}' exists, empty; delete it "
                                          "before a re-run")
        for key, value in (("useCustomSettings", "1"), ("timelineResolutionWidth", str(width)),
                           ("timelineResolutionHeight", str(height)),
                           ("timelineInputResMismatchBehavior", "scaleToCrop"), *colour):
            if not tl.SetSetting(key, value) or str(tl.GetSetting(key)) != value:
                problems.append(f"timeline setting {key} reads '{tl.GetSetting(key)}', "
                                f"wanted '{value}'")
        if not project.SetCurrentTimeline(tl):
            raise api.WriteNotApplied(f"could not make '{name}' current to place clips on it")
        track = p["track"]
        if track > 1 and not (tl.AddTrack("video")
                              and int(tl.GetTrackCount("video") or 0) >= track):
            raise api.WriteNotApplied(f"could not add V{track} to '{name}', which the plates "
                                      "under the windows need")
        infos, ends, prev_end, record = [], [], None, int(tl.GetStartFrame())
        for r in p["spans"]:
            sf = _clip_fps(have[r["path"]], tl_fps)
            start = prev_end if r["continues"] and prev_end is not None else int(round(r["in"] * sf))
            prev_end = start + int(math.ceil(r["frames"] * sf / tl_fps - 1e-6))  # T1
            infos.append({"mediaPoolItem": have[r["path"]], "startFrame": start,
                          "endFrame": prev_end, "mediaType": 1, "trackIndex": track})
            if track > 1:  # a track above V1 is placed by frame, not appended
                infos[-1]["recordFrame"] = record
            ends.append((prev_end, sf))
            record += r["frames"]
        check()
        media_pool.AppendToTimeline(infos)
        items = tl.GetItemListInTrack("video", track) or []
        if len(items) != len(p["spans"]):
            problems.append(f"V{track} holds {len(items)} item(s), the plan {len(p['spans'])}")
        for r, it, info in zip(p["spans"], items, infos):
            row = {"index": r["index"], "name": it.GetName(), "frames": it.GetDuration(),
                   "source_start": api._safe_call(it, "GetSourceStartFrame")}
            if row["frames"] != r["frames"]:
                problems.append(f"item {r['index']} is {row['frames']} frames, planned {r['frames']}")
            if track > 1 and it.GetStart() != info["recordFrame"]:
                problems.append(f"item {r['index']} sits at frame {it.GetStart() - tl.GetStartFrame()}, "
                                f"planned {info['recordFrame'] - tl.GetStartFrame()}")
            row.update(_zoom(it, r["scale"], r.get("zoom_x"), problems, f"item {r['index']}"))
            row.update(_fill(it, have[r["path"]], p, r["path"], width, height, problems,
                             f"item {r['index']}"))
            out["items"].append(row)
        if p["sound"]:
            check()
            out["camera_audio"] = _camera_audio(tl, media_pool, p, infos, items, problems, out,
                                                have.get(tail), tl_fps)
            _camera_level(out, tl, p, problems)
        _plates(out, tl, media_pool, have, p, ends, tl_fps, check, width, height)
        for r in p["spans"]:  # centred on the cut, so it needs handles either side
            if r.get("transition") and len(items) >= r["index"]:
                want = r["transition"]["frames"]
                t = api._safe_call(items[r["index"] - 2], "AddTransition",
                                   {"type": r["transition"]["type"], "category": "simple",
                                    "position": "end", "alignment": "center", "duration": want})
                got = api._safe_call(t, "GetDuration") if t else None
                out["transitions"].append({"into": r["index"], "frames": got, "planned": want})
                if got != want:
                    problems.append(f"dissolve into item {r['index']}: AddTransition "
                                    f"{'failed (no handles?)' if t is None else f'made {got} frames, planned {want}'}")
        if p["music"]:
            check()
            out["audio"] = _music(tl, media_pool, have[music], p, tl_fps, problems,
                                  track=2 if p["sound"] else 1)
        if out["end_black"]:
            check()
            _end_black(tl, media_pool, have[out["end_black"]["path"]], out["end_black"], p,
                       tl_fps, problems)
        if p["cutaways"]:
            check()
            out["cutaways"] = _cutaways(tl, media_pool, have, p, tl_fps, width, height, problems)
        if p["overlays"]:
            check()
            out["overlays"] = _overlays(tl, media_pool, have, p, problems)
        if p["sfx"]:
            check()
            out["sfx"] = _sfx(tl, media_pool, have, p, tl_fps, out, problems)
    except api.ProjectChanged as e:
        problems.append(f"stopped, the open project changed: {e}")
    except api.ResolveAPIError as e:
        problems.append(f"{type(e).__name__}: {e}")


def _zoom(it, scale, zoom_x, problems, who):
    """Set an item's zoom through the checked write and return what was read back: a span's
    static scale on both axes, times zoom_x across the width for a source squeezed in the
    height (Zoom X 0.6667 with Zoom Y 1 measured right against a source frame on a 1080x1920
    fill timeline, 2026-11-24). An unequal zoom needs the link between the axes off first.
    Each axis is tried on its own and a write that does not land goes to problems under `who`.
    Nothing is written for a plain item."""
    if not scale and not zoom_x:
        return {}
    want = {"ZoomX": scale, "ZoomY": scale}
    if zoom_x:
        it.SetProperty("ZoomGang", False)  # proven by the unequal read-backs below
        want = {"ZoomX": round((scale or 1) * zoom_x, 4), "ZoomY": scale or 1}
    got = {}
    for k, v in want.items():
        try:
            got[k] = api.set_property_checked(it, k, v)
        except api.WriteNotApplied as e:
            problems.append(f"{who}: {e}")
    return got


def _fill(it, clip, p, path, width, height, problems, who):
    """A timeline that reads scaleToCrop still renders the project's input scaling (T12), so
    an item whose picture is another shape than the timeline, or cannot be read, gets its own
    Scaling Fill. Returns what was read back."""
    w, h = rpcut.parse_resolution(api._safe_call(clip, "GetClipProperty", "Resolution"))
    factor = next((s["factor"] for s in p["squeeze"] if s["path"] == path), 1)
    if w and h and abs(w * factor / h / (width / height) - 1) < 0.005:
        return {}
    try:
        return {"Scaling": api.set_property_checked(it, rpcut.ITEM_SCALING, rpcut.FILL)}
    except api.WriteNotApplied as e:
        problems.append(f"{who}: {e}")
        return {}


def _plates(out, tl, media_pool, have, p, ends, tl_fps, check, width, height):
    """The plates on V1: each window span's previous clip, from where that span's source
    stopped, at the window span's first frame, with the previous span's static scale. Read
    back: how many, where, how long, from which source frame."""
    problems, first = out["problems"], int(tl.GetStartFrame())
    infos = []
    for row in out["plates"]:
        k = row["into"] - 1
        prev_end, sf = ends[k - 1]
        infos.append({"mediaPoolItem": have[p["spans"][k - 1]["path"]], "startFrame": prev_end,
                      "endFrame": prev_end + int(math.ceil(row["frames"] * sf / tl_fps - 1e-6)),
                      "mediaType": 1, "trackIndex": 1, "recordFrame": first + row["record"]})
    if not infos:
        return
    check()
    media_pool.AppendToTimeline(infos)
    got = tl.GetItemListInTrack("video", 1) or []
    if len(got) != len(infos):
        problems.append(f"V1 holds {len(got)} plate(s), the plan {len(infos)}")
    for row, it, info in zip(out["plates"], got, infos):
        scale = p["spans"][row["into"] - 2]["scale"]
        row["placed"] = {"name": it.GetName(), "start": it.GetStart() - first,
                         "frames": it.GetDuration(),
                         "source_start": api._safe_call(it, "GetSourceStartFrame")}
        if (row["placed"]["start"], row["placed"]["frames"]) != (row["record"], row["frames"]):
            problems.append(f"the plate under item {row['into']} sits at frame "
                            f"{row['placed']['start']} for {row['placed']['frames']} frames, "
                            f"planned {row['record']} for {row['frames']}; the outgoing "
                            "source may be too short")
        # the plate is the outgoing shot counted on from its out point: a plate that starts
        # anywhere else (a held frame, the span's own footage) is the wrong picture
        got_src = row["placed"]["source_start"]
        if got_src is not None and got_src != info["startFrame"]:
            problems.append(f"the plate under item {row['into']} starts at source frame "
                            f"{got_src}, planned {info['startFrame']} (the outgoing shot's out point)")
        clip_of = api._safe_call(it, "GetMediaPoolItem")
        if clip_of is not None and api._safe_call(clip_of, "GetUniqueId") != \
                api._safe_call(info["mediaPoolItem"], "GetUniqueId"):
            problems.append(f"the plate under item {row['into']} is {it.GetName()}, not the "
                            "outgoing shot")
        _zoom(it, scale, p["spans"][row["into"] - 2].get("zoom_x"), problems,
              f"the plate under item {row['into']}")
        path = p["spans"][row["into"] - 2]["path"]
        _fill(it, have[path], p, path, width, height, problems,
              f"the plate under item {row['into']}")


PAR = "PAR"  # the clip property Clip Attributes' Pixel Aspect Ratio reads and writes
SQUARE = "Square"
CROP_NOTE = 0.05  # the share of the desqueezed picture a shape may crop before the dry run says so


def par_text(factor):
    """The value the PAR clip property takes for a squeeze factor ('1.5', '2.0'); read from a
    live Resolve 21.2 and 21.2.1 (sandbox), where 'Square' and a number as text are accepted,
    a whole number only with its '.0' ('2' reads back Square)."""
    return f"{factor:.1f}" if float(factor).is_integer() else f"{factor:g}"


def desqueeze_plan(root, p, reused=None):
    """One row per source this run sets a pixel aspect ratio on: {path, factor, par, current,
    action, warning}. current is what the clip in the 'methods [auto]' bin reads now (None
    when the run will import it); action 'set' (square, or not imported yet), 'already'
    (holds the wanted value) or 'replace' (holds another non-square value, replaced with a
    warning). A BRAW file is set with a warning too."""
    folder = _bin(None, root, make=False)
    in_bin = {c.GetClipProperty("File Path"): c for c in folder.GetClipList() or []} if folder else {}
    in_bin = {**(reused or {}), **in_bin}
    rows = []
    for r in p["squeeze"]:
        if not r["set"]:
            continue
        clip = in_bin.get(r["path"])
        now = str(clip.GetClipProperty(PAR) or "") if clip else None
        want = par_text(r["factor"])
        action = "already" if now == want else "set" if now in (None, "", SQUARE) else "replace"
        base = os.path.basename(r["path"])
        warn = [f"{base} reads Pixel Aspect Ratio '{now}'; it is replaced by {want}"
                ] if action == "replace" else []
        if action != "already" and r["path"].lower().endswith(".braw"):
            warn.append(f"{base} is a BRAW file, which Resolve desqueezes by its own tag; a PAR "
                        "of " + want + " as well may squeeze it twice")
        rows.append({"path": r["path"], "factor": r["factor"], "par": want, "current": now,
                     "action": action, "warning": "; ".join(warn) or None})
    return rows


def _desqueeze(out, have):
    """Before the timeline exists: set each planned clip's PAR through the checked write. A
    clip whose non-square value is not the one planned (it changed since the dry run) is a
    problem and is not written."""
    for row in out["desqueeze"]:
        clip, base = have[row["path"]], os.path.basename(row["path"])
        now = str(clip.GetClipProperty(PAR) or "")  # the plan may be older than the pool
        planned, row["current"] = row["current"], now
        if now == row["par"]:
            row["result"] = "already"
        elif now not in ("", SQUARE) and now != planned:
            row["result"] = f"left: reads '{now}'"
            out["problems"].append(f"pixel aspect ratio: {base} reads '{now}', not the '{planned}' "
                                   "the dry run saw; left as it is, dry run again")
        else:
            try:
                row["current"] = api.set_clip_property_checked(clip, PAR, row["par"])
                row["result"] = "set"
            except api.WriteNotApplied as e:
                row["result"] = f"FAILED: {e}"
                out["problems"].append(f"pixel aspect ratio: {base}: {e}")


def shape_plan(p, width, height):
    """Read-only: for each anamorphic source (a record's or a BRAW file's own tag), the
    desqueezed picture's aspect and what the timeline's shape crops of it (the build fills
    and crops). A row for each source: {source, picture, crop, fits, note}; crop is
    {axis, percent} when more than CROP_NOTE of the picture's width or height goes, and fits
    names the shape at the timeline's width that keeps all of it. A source whose size
    cannot be read gets a note and no judgement. Never chooses a shape."""
    rows = []
    for r in p["squeeze"]:
        base = os.path.basename(r["path"])
        dims = dc.video_dims(r["path"])
        if not dims:
            rows.append({"source": base, "picture": None, "crop": None, "fits": None,
                         "note": "size not read (ffprobe), shape not judged"})
            continue
        pic = dims[0] * r["factor"] / dims[1]
        shape = width / height
        row = {"source": base, "picture": f"{dims[0]}x{dims[1]} at {rpsqueeze.label(r['factor'])} = {pic:.2f}:1",
               "crop": None, "fits": None, "note": ""}
        if r["factor"] < 1 and shape > pic * 1.005:  # a gap under half a percent is rounding, not bars
            # Zoom X narrows the filled picture and Zoom Y stays 1, so a frame wider than the
            # real picture is not covered. Only the covered case was measured live.
            fill = max(width, height * dims[0] / dims[1])  # the stored picture's width after fill
            k = width / (r["factor"] * fill)
            row["bars"] = round(100 * (1 - 1 / k), 1)
            row["note"] = (f"the {width}x{height} shape ({shape:.2f}:1) is wider than the picture: "
                           f"Zoom X {r['factor']:g} leaves black on {row['bars']:g}% of the width, "
                           f"where a draft fills. To fill, set Zoom X {r['factor'] * k:.4g} and "
                           f"Zoom Y {k:.4g} by hand (arithmetic, not measured live)")
        elif shape > pic * (1 + 1e-9):
            row["crop"] = {"axis": "height", "percent": round(100 * (1 - pic / shape), 1)}
        elif shape < pic / (1 + 1e-9):
            row["crop"] = {"axis": "width", "percent": round(100 * (1 - shape / pic), 1)}
        if row["crop"] and row["crop"]["percent"] > 100 * CROP_NOTE:
            row["fits"] = f"{width}x{math.ceil(width / pic / 2 - 1e-9) * 2}"
            row["note"] = (f"the {width}x{height} shape ({shape:.2f}:1) crops "
                           f"{row['crop']['percent']:g}% of the desqueezed picture's "
                           f"{row['crop']['axis']}; {row['fits']} keeps all of it")
        rows.append(row)
    return rows


def _colour(out, have, imported, before):
    """Before the timeline exists: tag what this run imported and detect pinned, through the
    checked write ingest uses (Input Color Space, then Data Level), and report any clip that
    was already in the pool. A clip is written only when ImportMedia returned it in this run
    and its id is not in `before`, the ids in the pool ahead of the import; a row planned
    'tag' whose clip turns out to have been there is read and reported like any other."""
    problems = out["problems"]
    for row in out["colour"]["sources"]:
        clip, base = have[row["path"]], os.path.basename(row["path"])
        if row["action"] == "tag" and row["path"] in imported and clip.GetUniqueId() not in before:
            try:
                row["current"] = api.set_clip_property_checked(
                    clip, "Input Color Space", row["detected"])
                if row["data_level"]:
                    api.set_clip_property_checked(clip, "Data Level", row["data_level"])
                row["result"] = "tagged"
            except api.WriteNotApplied as e:
                row["result"] = f"FAILED: {e}"
                problems.append(f"colour: {base}: {e}")
        elif row["action"] in ("tag", "left", "reuse"):
            if row["action"] == "tag":
                row["result"] = "not written: the clip was already in the pool"
            row["current"] = str(clip.GetClipProperty("Input Color Space") or "")
            row["flag"] = _wrong(row["detected"], row["current"]) if out["colour"]["managed"] else ""
            if row["flag"]:
                problems.append(f"colour: {base}: {row['flag']}")


# The mapping that keeps what the delete fallback keeps, the first stream alone: track 1 of the
# clip's own mapping, copied as it reads (a four-mono source gives {"channel_idx": [1], "type":
# "mono"}; a stereo first stream keeps both channels), unmuted, with the other tracks dropped.
# README "Audio Mapping": SetAudioMapping may pass fewer tracks than the media has. The mono form
# is not yet proven on a live Resolve (the probe's Q2 proved stereo [1, 2]); the read-back decides.
FIRST_STREAM_ONLY = "track 1 of the clip's own mapping, alone"


def first_track_only(was):
    """The mapping to set from what GetAudioMapping read: track 1 only, unmuted; None when the
    read has no track 1."""
    tracks = api.audio_track_mapping(was)
    t1 = tracks.get("1") if isinstance(tracks, dict) else None  # a list is not a mapping
    return {"track_mapping": {"1": {**t1, "mute": False}}} if isinstance(t1, dict) else None


def camera_streams(p, in_bin=()):
    """One row per source file under camera sound: {source, streams_found, streams_used, action,
    mapping}. The build uses the first audio stream only (T36). action 'remap': the source has
    several streams and this run will import it, so its pool item is remapped to one track before
    the append (T39); 'fallback': it has several but is already in the bin, a pool item other
    timelines use and never remapped, so the extra tracks are deleted after the append; 'none':
    one stream or none; 'at build': ffprobe could not read the file (None found), the build reads
    the clip's own mapping."""
    rows = {}
    for r in p["spans"]:
        if r["path"] in rows:
            continue
        try:
            dc.check_tools(ffmpeg=False)
            audio = [x for x in dc.probe(r["path"]).get("streams") or []
                     if x.get("codec_type") == "audio"]
            n = len(audio)
            # one stream of more than two channels may be several mapping tracks in Resolve,
            # which the build reads (ffprobe counts streams, the build counts tracks)
            wide = any(int(x.get("channels") or 0) > 2 for x in audio)
        except (dc.ToolMissing, dc.CheckError):
            n, wide = None, False
        action = ("at build" if n is None or (n == 1 and wide) else "none" if n < 2
                  else "fallback" if r["path"] in in_bin else "remap")
        rows[r["path"]] = {"source": os.path.basename(r["path"]), "streams_found": n,
                           "streams_used": None if n is None else min(n, 1), "action": action,
                           "mapping": FIRST_STREAM_ONLY if action in ("remap", "at build") else None}
    return _group(list(rows.values()))


def _remap(out, have, imported, before, p):
    """Before the append (T39): a source this run imported that lists several audio tracks gets
    its first track alone (first_track_only), read back. It is the PAR exception's scope: SetAudioMapping
    changes the pool item for every timeline that uses it, so a clip that was in the pool is never
    touched; _spill deals with it. A refused or differing mapping is reported in camera_remap, the
    original mapping set back, and _spill runs as before."""
    out["camera_remap"] = rows = []
    for path in dict.fromkeys(r["path"] for r in p["spans"]):
        clip = have[path]
        if path not in imported or clip.GetUniqueId() in before:
            continue
        was = api._safe_call(clip, "GetAudioMapping")
        want = first_track_only(was)
        if api.audio_track_count(was) < 2:
            continue
        if want is None:
            rows.append({"source": os.path.basename(path), "tracks_before": api.audio_track_count(was),
                         "mapping": None, "result": "the clip's mapping cannot be read; the extra "
                         "tracks are deleted after the append"})
            continue
        row = {"source": os.path.basename(path), "tracks_before": api.audio_track_count(was),
               "mapping": want["track_mapping"]}
        rows.append(row)
        if api._safe_call(clip, "SetAudioMapping", json.dumps(want)) is not True:
            row["result"] = "refused: SetAudioMapping did not return True; the extra tracks are deleted after the append"
        elif api.audio_track_mapping(api._safe_call(clip, "GetAudioMapping")) != want["track_mapping"]:
            orig = api.audio_track_mapping(was)
            ok = api._safe_call(clip, "SetAudioMapping", json.dumps({"track_mapping": orig})) is True \
                and api.audio_track_mapping(api._safe_call(clip, "GetAudioMapping")) == orig
            if ok:
                row["result"] = "read back differs from what was set (put back); the extra tracks are deleted after the append"
            else:
                row["result"] = "read back differs from what was set and the original mapping was NOT put back"
                out["problems"].append(f"{row['source']}: the audio mapping was changed, did not read "
                                       "back, and the original could not be put back; check its "
                                       "audio mapping in the media pool")
        else:
            row["result"] = "remapped"


def _spill(tl, out, problems):
    """Resolve puts a source's second and later audio streams on A2, A3 ...; camera sound is
    A1 alone (T36), so those items go, then the tracks they emptied."""
    top = int(tl.GetTrackCount("audio") or 0)
    gone = out["camera_audio_extra_removed"] = 0
    for t in range(top, 1, -1):
        items = tl.GetItemListInTrack("audio", t) or []
        if items:
            if not api._safe_call(tl, "DeleteClips", items, False):
                problems.append(f"A{t} holds {len(items)} extra audio stream item(s) of the camera "
                                "sound and DeleteClips did not remove them")
                return
            gone += len(items)
            out["camera_audio_extra_removed"] = gone
        if not tl.GetItemListInTrack("audio", t):
            api._safe_call(tl, "DeleteTrack", "audio", t)


def _camera_audio(tl, media_pool, p, infos, items, problems, out, tail=None, tl_fps=None):
    """Each span's own camera sound on A1 under its picture: the same clip, the same source
    frames and the same record frame as the picture item (read from the item, so a montage
    on V2 and a plate-free V1 line up alike). Read back: how many, where, how long. A source
    with no audio places nothing and the count says so."""
    first = int(tl.GetStartFrame())
    audio = [{"mediaPoolItem": i["mediaPoolItem"], "startFrame": i["startFrame"],
              "endFrame": i["endFrame"], "mediaType": 2, "trackIndex": 1,
              "recordFrame": it.GetStart()} for i, it in zip(infos, items)]
    if tail is not None:  # the last shot's baked sound, its fade in the file (T18)
        af = _clip_fps(tail, tl_fps)
        af = af if 20 < af < 70 else tl_fps
        audio[-1] = {**audio[-1], "mediaPoolItem": tail, "startFrame": 0,
                     "endFrame": int(math.ceil(p["spans"][-1]["frames"] * af / tl_fps - 1e-6))}
    media_pool.AppendToTimeline(audio)
    _spill(tl, out, problems)
    got = tl.GetItemListInTrack("audio", 1) or []
    if len(got) != len(audio):
        problems.append(f"A1 holds {len(got)} camera sound item(s), the plan {len(audio)} "
                        "(a source with no audio places none)")
    rows = []
    # paired by position, so only when every item landed; a short count is already a problem
    for r, it, pic in zip(p["spans"], got if len(got) == len(audio) else [], items):
        row = {"index": r["index"], "name": it.GetName(), "start": it.GetStart() - first,
               "frames": it.GetDuration()}
        if (it.GetStart(), it.GetDuration()) != (pic.GetStart(), pic.GetDuration()):
            problems.append(f"camera sound {r['index']} sits at frame {row['start']} for "
                            f"{row['frames']} frames, its picture at {pic.GetStart() - first} "
                            f"for {pic.GetDuration()}")
        rows.append(row)
    return rows


def mix_peak(p, bed, level, tail=None):
    """{integrated_lufs, true_peak_dbtp, ceiling}: the camera sound ranges (first stream, the
    camera gain, the last shot's fade) summed with the bed (its in point, gain and fade), read
    by ffmpeg's ebur128 offline, as the two will be placed. Refused above PEAK_CEILING_DBTP,
    the rule the camera bed alone meets. Raises Refused when ffmpeg cannot read a file."""
    ins, chains = [], []
    for i, r in enumerate(p["spans"]):
        ins += ["-ss", f"{r['in']:.6f}", "-t", f"{r['frames'] / p['fps']:.6f}", "-i",
                dc._src(r["path"])]
        fade = ""
        if tail and i == len(p["spans"]) - 1:
            n = r["frames"] / p["fps"]
            fade = f",afade=t=out:st={n - tail['fade_s']:.4f}:d={tail['fade_s']:.4f}"
        chains.append(f"[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo{fade}[a{i}]")
    n = len(p["spans"])
    gain = level["gain_db"] if level else 0.0
    ins += ["-ss", f"{bed['in']:.4f}", "-t", f"{bed['seconds']:.4f}", "-i", dc._src(bed["src"])]
    graph = (";".join(chains) + ";" + "".join(f"[a{i}]" for i in range(n))
             + f"concat=n={n}:v=0:a=1,volume={gain:g}dB[cam];"
             # A2 is a mono track (AddTrack without a type): Resolve folds the stereo bed to mono
             # and pans it at -3 dB. The v4 master read -14.4 LUFS against -14.1 from this chain
             f"[{n}:a:0]aresample=48000,pan=mono|c0=0.5*c0+0.5*c1,volume=-3.0103dB,"
             "pan=stereo|c0=c0|c1=c0,"
             f"{musicbed.fade_filter(bed['seconds'], bed['fade_s'], bed['gain_db'])}[mus];"
             "[cam][mus]amix=inputs=2:duration=longest:normalize=0,"
             "ebur128=peak=true:framelog=quiet")
    try:
        dc.check_tools()
        proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", *ins,
                        "-filter_complex", graph, "-f", "null", "-"], dc.READ_TIMEOUT_S)
        if proc.returncode != 0:
            raise dc.CheckError(proc.stderr.strip()[-300:])
        m = dc.parse_ebur128(proc.stderr)
    except (dc.ToolMissing, dc.CheckError) as e:
        raise Refused(f"the mix could not be measured: {e}")
    tp = m["true_peak_dbtp"]
    if tp is None or tp > PEAK_CEILING_DBTP:
        raise Refused(f"the camera sound and the music bed together peak at {tp} dBTP, above the "
                      f"{PEAK_CEILING_DBTP:g} dBTP ceiling (integrated {m['integrated_lufs']} "
                      "LUFS). Lower music_gain_db and the camera sound by the same amount "
                      "(camera_sound_lufs) to keep the balance.")
    return {"integrated_lufs": m["integrated_lufs"], "true_peak_dbtp": tp,
            "ceiling": PEAK_CEILING_DBTP}


def _read_bed(bed):
    """{integrated_lufs, true_peak_dbtp} of the bed as bake() would write it: the span's source
    range, its gain and its fade, read by ffmpeg's ebur128. Raises Refused."""
    try:
        dc.check_tools()
        proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-ss", f"{bed['in']:.4f}",
                        "-t", f"{bed['seconds']:.4f}", "-i", dc._src(bed["src"]), "-af",
                        musicbed.fade_filter(bed["seconds"], bed["fade_s"], bed["gain_db"])
                        + ",ebur128=peak=true:framelog=quiet", "-f", "null", "-"], dc.READ_TIMEOUT_S)
        if proc.returncode != 0:
            raise dc.CheckError(proc.stderr.strip()[-300:])
        return dc.parse_ebur128(proc.stderr)
    except (dc.ToolMissing, dc.CheckError) as e:
        raise Refused(f"the music bed could not be measured: {e}")


def bed_peak(bed):
    """mix_peak for a bed alone: a music bed with a gain above 0 dB and no camera sound. The
    bed is a 24-bit PCM file, so a boost past full scale would be baked in as clipping."""
    m = _read_bed(bed)
    tp = m["true_peak_dbtp"]
    if tp is None or tp > PEAK_CEILING_DBTP:
        raise Refused(f"music_gain_db {bed['gain_db']:+g}: the bed peaks at {tp} dBTP, above the "
                      f"{PEAK_CEILING_DBTP:g} dBTP ceiling, and would be baked clipped. Lower it.")
    return {"integrated_lufs": m["integrated_lufs"], "true_peak_dbtp": tp,
            "ceiling": PEAK_CEILING_DBTP}


PEAK_CEILING_DBTP = -1.5  # the camera bed, after its gain, stays under this true peak
MUSIC_PEAK_CEILING_DBTP = -2.0  # delivery: the music bed, after music_lufs' gain
READ_BACK_TOLERANCE_LU = 0.5


def music_level(p, bed):
    """The one gain that puts the music bed (alone on A1) at the manifest's music_lufs, over
    the span used, with its fade: {target, measured_lufs, true_peak_before, gain_db,
    true_peak_after, ceiling}. Never limits: a gain that would put the true peak above
    MUSIC_PEAK_CEILING_DBTP is refused with the numbers, so the plan says so."""
    m = _read_bed({**bed, "gain_db": 0.0})
    i, tp = m["integrated_lufs"], m["true_peak_dbtp"]
    if i is None or i == float("-inf") or tp is None:
        raise Refused("music_lufs: the music is silent over the span used")
    gain = round(float(p["music_lufs"]) - i, 2)
    after = round(tp + gain, 2)
    if after > MUSIC_PEAK_CEILING_DBTP:
        raise Refused(f"music_lufs {p['music_lufs']:g}: the bed measures {i:g} LUFS with a true "
                      f"peak of {tp:g} dBTP, so {gain:+g} dB would put the peak at {after:g} dBTP, "
                      f"above the {MUSIC_PEAK_CEILING_DBTP:g} dBTP ceiling. Nothing is limited "
                      "silently: pick a flatter section of music, lower music_lufs, or limit it by hand.")
    return {"target": float(p["music_lufs"]), "measured_lufs": i, "true_peak_before": tp,
            "gain_db": gain, "true_peak_after": after, "ceiling": MUSIC_PEAK_CEILING_DBTP}


def read_back_music(level, path):
    """Measure the baked bed file and record it as level['read_back']. Refused, before
    anything goes into Resolve, when it is unreadable, misses the target by more than
    READ_BACK_TOLERANCE_LU or peaks above MUSIC_PEAK_CEILING_DBTP."""
    try:
        m = dc.measure_loudness(path)
    except (dc.ToolMissing, dc.CheckError) as e:
        raise Refused(f"the baked music bed could not be read back: {e}")
    level["read_back"] = {"integrated_lufs": m["integrated_lufs"],
                          "true_peak_dbtp": m["true_peak_dbtp"]}
    got = m["integrated_lufs"]
    if got is None or abs(got - level["target"]) > READ_BACK_TOLERANCE_LU \
            or (m["true_peak_dbtp"] or 0) > MUSIC_PEAK_CEILING_DBTP:
        raise Refused(f"the baked bed reads {got} LUFS / {m['true_peak_dbtp']} dBTP, target "
                      f"{level['target']:g} LUFS, {MUSIC_PEAK_CEILING_DBTP:g} dBTP max; nothing "
                      "was written to Resolve")


def measure_bed(p):
    """{integrated_lufs, true_peak_dbtp} of the camera sound exactly as placed: each span's
    source range (its in point, its frames at the timeline's rate) joined in order, read
    by ffmpeg's ebur128. Raises Refused when ffmpeg cannot read a span's audio."""
    ins, chains = [], []
    for i, r in enumerate(p["spans"]):
        ins += ["-ss", f"{r['in']:.6f}", "-t", f"{r['frames'] / p['fps']:.6f}", "-i",
                dc._src(r["path"])]
        # the first audio stream, the one the build keeps on A1 (T36): the others are removed
        chains.append(f"[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
    n = len(p["spans"])
    graph = (";".join(chains) + ";" + "".join(f"[a{i}]" for i in range(n))
             + f"concat=n={n}:v=0:a=1,ebur128=peak=true:framelog=quiet")
    try:
        dc.check_tools()
        proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", *ins,
                        "-filter_complex", graph, "-f", "null", "-"], dc.READ_TIMEOUT_S)
        if proc.returncode != 0:
            raise dc.CheckError(proc.stderr.strip()[-300:])
        return dc.parse_ebur128(proc.stderr)
    except (dc.ToolMissing, dc.CheckError) as e:
        raise Refused(f"camera_sound_lufs: the camera sound could not be measured: {e}")


def sound_level(p):
    """The one gain that puts the camera sound bed on the manifest's camera_sound_lufs, or
    None without one: {target, measured_lufs, gain_db, true_peak_before, true_peak_after,
    ceiling}. Refused when the gain would put the true peak above PEAK_CEILING_DBTP (a
    bed that would clip) or the sound is silent."""
    if p["sound_lufs"] is None:
        return None
    m = measure_bed(p)
    i, tp = m["integrated_lufs"], m["true_peak_dbtp"]
    if i is None or i == float("-inf") or tp is None:
        raise Refused("camera_sound_lufs: the camera sound is silent over the spans used")
    gain = round(float(p["sound_lufs"]) - i, 2)
    after = round(tp + gain, 2)
    if after > PEAK_CEILING_DBTP:
        raise Refused(f"camera_sound_lufs {p['sound_lufs']:g}: the bed measures {i:g} LUFS with a "
                      f"true peak of {tp:g} dBTP, so {gain:+g} dB would put the peak at {after:g} "
                      f"dBTP, above the {PEAK_CEILING_DBTP:g} dBTP ceiling. Lower the target or "
                      "limit the loudest shot.")
    return {"target": p["sound_lufs"], "measured_lufs": i, "gain_db": gain,
            "true_peak_before": tp, "true_peak_after": after, "ceiling": PEAK_CEILING_DBTP,
            "applied": 0}


def _camera_level(out, tl, p, problems):
    """One AudioVolume (dB) on every camera item of A1, read back. An item that does not take
    it is a problem and the gain is named in not_built for a person to set."""
    level = out["camera_level"]
    if not level:
        return
    items = tl.GetItemListInTrack("audio", 1) or []
    if len(items) != len(p["spans"]):
        problems.append("camera sound level not set: A1 does not hold one item per span")
        return
    failed = []
    for it in items:
        try:
            api.set_property_checked(it, "AudioVolume", level["gain_db"])
        except api.WriteNotApplied as e:
            failed.append(str(e))
    level["applied"] = len(items) - len(failed)
    if failed:
        problems.append(f"camera sound level: {len(failed)} of {len(items)} item(s) did not take "
                        f"AudioVolume {level['gain_db']:+g} dB ({failed[0]})")
        p["not_built"].append(f"the camera sound level: set {level['gain_db']:+g} dB on A1 by hand "
                              f"(measured {level['measured_lufs']:g} LUFS, target {level['target']:g})")


def _group(rows):
    """Rows identical but for their path (or source name) as one row with `count` and
    `files`; a row that differs from every other stays a full row."""
    groups = {}
    for row in rows:
        key = json.dumps({k: v for k, v in row.items() if k not in ("path", "source")},
                         sort_keys=True, default=str)
        groups.setdefault(key, []).append(row)
    out = []
    for same in groups.values():
        if len(same) == 1:
            out.append(same[0])
            continue
        names = [os.path.basename(r.get("path") or r.get("source")) for r in same]
        out.append({**{k: v for k, v in same[0].items() if k not in ("path", "source")},
                    "count": len(same), "files": names})
    return out


def compact(r):
    """A shorter copy of an apply_assemble result for a tool to return: the per-file lists
    (colour sources, desqueeze, plan squeeze, shape) grouped by _group. Every key stays;
    only identical rows merge. The plan_sha is computed from the full rows."""
    return {**r, "colour": {**r["colour"], "sources": _group(r["colour"]["sources"])},
            "desqueeze": _group(r["desqueeze"]), "shape": _group(r["shape"]),
            "plan": {**r["plan"], "squeeze": _group(r["plan"]["squeeze"])}}


def once(lines, names):
    """Each distinct line once, with a count: lines that differ only by a file name in
    `names` ('14 sources: ...' with the name read as 'each'). Order of first sight."""
    seen = {}
    for line in lines:
        key = line
        for n in sorted(names, key=len, reverse=True):
            key = key.replace(n, "<file>")
        seen.setdefault(key, [line, 0])[1] += 1
    return [line if n == 1 else f"{n} sources: {key.replace('<file>', 'each')}"
            for key, (line, n) in seen.items()]


def _music(tl, media_pool, clip, p, tl_fps, problems, track=1):
    """The baked bed on A<track> (A1, or A2 under camera sound) from the first frame, as long
    as the picture plus the end black.
    Its in point and fade are in the file, so there is no SetFades here (T18)."""
    total = p["frames"] + p["black_frames"]
    af = _clip_fps(clip, tl_fps)
    af = af if 20 < af < 70 else tl_fps  # an audio file's FPS property is often empty
    if track > 1 and not (tl.AddTrack("audio") and int(tl.GetTrackCount("audio") or 0) >= track):
        problems.append(f"could not add A{track} for the music under the camera sound")
        return None
    media_pool.AppendToTimeline([{"mediaPoolItem": clip, "startFrame": 0,
                                  "endFrame": int(math.ceil(total * af / tl_fps - 1e-6)),
                                  "mediaType": 2, "trackIndex": track,
                                  "recordFrame": tl.GetStartFrame()}])
    items = tl.GetItemListInTrack("audio", track) or []
    if len(items) != 1:
        problems.append(f"A{track} holds {len(items)} item(s), expected the music alone")
        return None
    it = items[0]
    row = {"name": it.GetName(), "start": it.GetStart() - tl.GetStartFrame(),
           "frames": it.GetDuration()}
    if row["start"] != 0 or abs(row["frames"] - total) > 1:
        problems.append(f"the music sits at frame {row['start']} for {row['frames']} frames, "
                        f"planned 0 for {total}")
    return row


def _ensure_track(tl, kind, target, problems, label):
    while int(tl.GetTrackCount(kind) or 0) < target:
        if not tl.AddTrack(kind):
            problems.append(f"could not add {kind[0].upper()}{target} for {label}")
            return False
    return int(tl.GetTrackCount(kind) or 0) >= target


def _sound(tl):
    """Each audio track's items as (start, length, name), A1 first."""
    return [[(it.GetStart(), it.GetDuration(), it.GetName())
             for it in tl.GetItemListInTrack("audio", t) or []]
            for t in range(1, int(tl.GetTrackCount("audio") or 0) + 1)]


def _cutaways(tl, media_pool, have, p, tl_fps, width, height, problems):
    """Place B-roll cutaways on the video track directly above the montage (V2, or V3 with plates),
    picture only, read back by count, record frame, duration, source frame and clip. The audio
    tracks must read the same after the append; an item it brought (linked audio) is a problem and
    stays, since the write guard allows no delete here (tests/test_mcp_writes.py)."""
    cut_track = p["track"] + 1
    if not _ensure_track(tl, "video", cut_track, problems, "cutaways"):
        return []
    first = int(tl.GetStartFrame())
    infos = []
    for c in p["cutaways"]:
        clip = have[c["path"]]
        sf = _clip_fps(clip, tl_fps)
        st = int(round(c["in"] * sf))
        en = st + int(math.ceil(c["frames"] * sf / tl_fps - 1e-6))
        infos.append({"mediaPoolItem": clip, "startFrame": st, "endFrame": en,
                      "mediaType": 1, "trackIndex": cut_track, "recordFrame": first + c["frame"]})
    before = _sound(tl)
    media_pool.AppendToTimeline(infos)
    after = _sound(tl)
    if after != before:
        problems.append(f"the cutaways' append changed the audio: {len(after)} audio track(s) "
                        f"holding {[len(x) for x in after]} item(s), planned {len(before)} holding "
                        f"{[len(x) for x in before]}. A cutaway's sound is never used: delete "
                        "the items it brought, and any track they made, by hand")
    got = tl.GetItemListInTrack("video", cut_track) or []
    if len(got) != len(infos):
        problems.append(f"V{cut_track} holds {len(got)} cutaway(s), the plan {len(infos)}")
    rows = []
    for c, it, info in zip(p["cutaways"], got, infos):
        row = {"index": c["index"], "track": cut_track, "name": it.GetName(),
               "start": it.GetStart() - first, "frames": it.GetDuration(),
               "source_start": api._safe_call(it, "GetSourceStartFrame")}
        if (row["start"], row["frames"]) != (c["frame"], c["frames"]):
            problems.append(f"cutaway {c['index']} sits at frame {row['start']} for {row['frames']} "
                            f"frames, planned {c['frame']} for {c['frames']}")
        if row["source_start"] not in (None, info["startFrame"]):
            problems.append(f"cutaway {c['index']} starts at source frame {row['source_start']}, "
                            f"planned {info['startFrame']} (its in point)")
        clip_of = api._safe_call(it, "GetMediaPoolItem")
        if clip_of is not None and api._safe_call(clip_of, "GetUniqueId") != \
                api._safe_call(info["mediaPoolItem"], "GetUniqueId"):
            problems.append(f"cutaway {c['index']} is {it.GetName()}, not {os.path.basename(c['path'])}")
        row.update(_zoom(it, None, c.get("zoom_x"), problems, f"cutaway {c['index']}"))
        row.update(_fill(it, have[c["path"]], p, c["path"], width, height, problems,
                         f"cutaway {c['index']}"))
        rows.append(row)
    return rows


def _overlays(tl, media_pool, have, p, problems):
    """Place PNG/still overlays (flash frames, beat titles, narrate cards) on the top video track.
    Resolve inserts still images at its default still duration (ignoring endFrame), so each
    overlay is appended in order and trimmed to its exact frame count via TimelineItem.SetEnd."""
    ov_track = p["track"] + (2 if p["cutaways"] else 1)
    if not _ensure_track(tl, "video", ov_track, problems, "overlays"):
        return []
    first = int(tl.GetStartFrame())
    for o in p["overlays"]:
        rec_start = first + o["frame"]
        appended = media_pool.AppendToTimeline([{
            "mediaPoolItem": have[o["path"]], "startFrame": 0, "endFrame": o["frames"],
            "mediaType": 1, "trackIndex": ov_track, "recordFrame": rec_start,
        }]) or []
        if appended and appended[0].GetDuration() != o["frames"]:
            api._safe_call(appended[0], "SetEnd", rec_start + o["frames"])
    got = tl.GetItemListInTrack("video", ov_track) or []
    if len(got) != len(p["overlays"]):
        problems.append(f"V{ov_track} holds {len(got)} overlay(s), the plan {len(p['overlays'])}")
    rows = []
    for o, it in zip(p["overlays"], got):
        row = {"index": o["index"], "track": ov_track, "name": it.GetName(),
               "start": it.GetStart() - first, "frames": it.GetDuration()}
        if (row["start"], row["frames"]) != (o["frame"], o["frames"]):
            problems.append(f"overlay {o['index']} sits at frame {row['start']} for {row['frames']} "
                            f"frames, planned {o['frame']} for {o['frames']}")
        rows.append(row)
    return rows


def _sfx_frames(clip, path, tl_fps):
    raw = api._safe_call(clip, "GetClipProperty", "Frames")
    try:
        if raw and int(str(raw).strip()) > 0:
            return int(str(raw).strip())
    except ValueError:
        pass
    try:
        sec = musicbed.source_seconds(path)
        if sec and sec > 0:
            af = _clip_fps(clip, tl_fps)
            af = af if 20 < af < 70 else tl_fps
            return max(1, int(math.ceil(sec * af - 1e-6)))
    except musicbed.BedError:
        pass
    return max(1, int(round(tl_fps)))


def _sfx(tl, media_pool, have, p, tl_fps, out, problems):
    """Place effect sound files on the audio track after camera sound and music/end-black."""
    sfx_track = 1 + int(bool(p["sound"])) + int(bool(p["music"] or out["end_black"]))
    if not _ensure_track(tl, "audio", sfx_track, problems, "sfx"):
        return []
    first = int(tl.GetStartFrame())
    infos = []
    for s in p["sfx"]:
        clip = have[s["path"]]
        end = _sfx_frames(clip, s["path"], tl_fps)
        infos.append({"mediaPoolItem": clip, "startFrame": 0, "endFrame": end,
                      "mediaType": 2, "trackIndex": sfx_track, "recordFrame": first + s["frame"]})
    media_pool.AppendToTimeline(infos)
    got = tl.GetItemListInTrack("audio", sfx_track) or []
    if len(got) != len(infos):
        problems.append(f"A{sfx_track} holds {len(got)} sfx item(s), the plan {len(infos)}")
    rows = []
    for s, it in zip(p["sfx"], got):
        row = {"index": s["index"], "track": sfx_track, "name": it.GetName(),
               "start": it.GetStart() - first, "frames": it.GetDuration()}
        if row["start"] != s["frame"]:
            problems.append(f"sfx {s['index']} sits at frame {row['start']}, planned {s['frame']}")
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

def add_arguments(p):
    p.add_argument("manifest", help="a method manifest (methods.to_manifest), as JSON")
    p.add_argument("--exclude", help="the operator's exclude list (JSON with `takes`); a "
                   "manifest naming an excluded take is refused")


def run(args):
    try:
        p = plan(os.path.abspath(args.manifest),
                 args.exclude and os.path.abspath(args.exclude))
    except Refused as e:
        print(f"assemble: {e}")
        return 2
    for line in rpsqueeze.open_lines(r["path"] for r in p["spans"]):
        print("WARNING: " + line)
    for r in p["spans"]:
        win = f"  {r['window']}, {r['plate']} f of #{r['index'] - 1} playing on" if r.get("plate") else ""
        print(f"#{r['index']:<3} {r['frames']:>4} f  in {r['in']:9.3f} s"
              f"{'  scale ' + format(r['scale'], 'g') if r['scale'] else ''}"
              f"{'  Zoom X ' + format(r['zoom_x'], 'g') + ' (squeezed in the height)' if r.get('zoom_x') else ''}"
              f"{'  (same take, continued)' if r['continues'] else ''}{win}  "
              f"{os.path.basename(r['path'])}")
    if p["track"] > 1:
        print(f"the montage goes on V{p['track']}; V1 holds a plate under each window span")
    print(f"{len(p['spans'])} item(s), {p['frames']} frames at {p['fps']:g} fps, then "
          f"{p['black_frames']} of black" + (
              f"; music from {p['music']['in']:.2f} s, baked with a "
              f"{musicbed.fade_for((p['frames'] + p['black_frames']) / p['fps']):g} s fade out"
              if p["music"] else "; no music"))
    for line in p["not_built"]:
        print("not built: " + line)
    if p["exclude"]:
        print(f"exclude list {p['exclude']['path']}: {len(p['exclude']['takes'])} take(s), none in "
              "the manifest or its music" + (f"; {p['exclude']['not_checked']}" if p["exclude"]["not_checked"] else ""))
    else:
        print(p["exclude_note"])
    return 0


if __name__ == "__main__":
    cli.script(__name__)
