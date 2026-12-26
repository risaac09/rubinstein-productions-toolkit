"""
cut-sheet: one picture of every cut in a rendered file, to read before anyone watches it.

    cut-sheet VIDEO --out SHEET.jpg [--cuts SRC] [--cols 2] [--width 320]

One strip per cut: the frame 1.5 s before it, the last frame before it, the first frame
after it and the frame 1.5 s after, over 3 s of the file's own sound as a waveform (square
root scale, so quiet sound still shows). A red line marks the cut on both rows. Each strip
carries the cut's number, its time in seconds and its frame, in a small pixel font (digits
only: ffmpeg's drawtext is not in every build). The strips are tiled into one sheet a film.

Read it for a flash or a black frame at the cut (the two middle frames), a jump the edit
did not mean, a spike or a hole in the waveform at the line (a pop, a clipped word), and a
title or caption cut short. The sheet shows; it judges nothing and returns no verdict.

SRC is what `watch sheets` takes: a JSON with cut_times (seconds) or cut_frames, or a comma
list of seconds. A value at 0 or at the end is a shot boundary, not a cut, and is dropped.
Without --cuts the cuts are the file's own scdet cuts at qc's threshold, which misses a
dissolve and can read a flash as a cut.

Reads the video, writes only --out (.jpg or .png, through a temp file). Refuses to write
over the video or the cuts file under any name, or inside a git working tree. One ffmpeg
at a time. Standard library, ffmpeg and ffprobe. Exit 2 on a refusal, 1 when no sheet
could be made: also when one cut gives no picture (a file cut short), so a sheet always
holds one strip for every cut it names.

Method after browser-use/video-use (MIT; THIRD_PARTY.md), the self-evaluation step of its
SKILL.md and helpers/timeline_view.py at commit 43cfc566833548093455c9d4a46bd69913b7e552:
look at the rendered output, not the sources, 1.5 s either side of every cut, as a
filmstrip over a waveform. No code is taken from it.
"""

import json
import math
import os
import shutil
import sys
import tempfile

from rpresolve import cli

NAME = "cut-sheet"
HELP = "Offline: one sheet a film, frames and waveform either side of every cut"
SIDE_S = 1.5
# 3x5 pixel glyphs, rows top to bottom
FONT = {"0": "111101101101111", "1": "010110010010111", "2": "111001111100111",
        "3": "111001111001111", "4": "101101111001001", "5": "111100111001111",
        "6": "111100111101111", "7": "111001010010010", "8": "111101111101111",
        "9": "111101111001111", ".": "000000000000010", " ": "000000000000000"}


def add_arguments(p):
    p.add_argument("video")
    p.add_argument("--out", required=True, help="The sheet to write, .jpg or .png")
    p.add_argument("--cuts", help="JSON with cut_times or cut_frames, or a comma list of seconds "
                   "(default: the file's own scdet cuts)")
    p.add_argument("--cols", type=int, default=2, help="Strips across the sheet")
    p.add_argument("--width", type=int, default=320, help="Width of one frame on the sheet, pixels")


def label_pgm(text, width, path, scale=4):
    """Write `text` (digits, dot, space) as a grey PGM `width` wide; what does not fit is left off."""
    h = 5 * scale + 8
    px = bytearray(width * h)
    for i, ch in enumerate(text):
        x = 8 + i * 4 * scale
        if x + 3 * scale > width:
            break
        for n, bit in enumerate(FONT[ch]):
            if bit == "1":
                x0, y0 = x + (n % 3) * scale, 4 + (n // 3) * scale
                for y in range(y0, y0 + scale):
                    px[y * width + x0:y * width + x0 + scale] = b"\xff" * scale
    with open(path, "wb") as f:
        f.write(b"P5 %d %d 255\n" % (width, h) + bytes(px))


def cut_frames(src, fps, total):
    """Cut frames from a JSON file (cut_frames or cut_times) or a comma list of seconds:
    sorted, without repeats, and without the boundaries at 0 and at the end."""
    try:
        if os.path.isfile(src):
            with open(src, encoding="utf-8") as f:
                doc = json.load(f)
            cuts = ([int(x) for x in doc["cut_frames"]] if "cut_frames" in doc
                    else [round(float(x) * fps) for x in doc["cut_times"]])
        else:
            cuts = [round(float(x) * fps) for x in src.split(",")]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"--cuts {src!r}: need cut_frames, cut_times or a comma list of seconds ({e})")
    return sorted({c for c in cuts if 0 < c < total})


def _ffmpeg(dc, args):
    proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y"] + args, dc.READ_TIMEOUT_S)
    if proc.returncode != 0:
        raise dc.CheckError(f"ffmpeg could not draw the sheet: {proc.stderr.strip()[-300:]}")


def make(video, out, cuts_src=None, cols=2, width=320):
    """Write the sheet for `video` to `out`. Returns {out, cuts (frames), fps, audio}.
    Raises paths.OutputRefused, ValueError, dc.ToolMissing or dc.CheckError."""
    from rpresolve import delivercheck as dc, paths, qc, shots
    if cols < 1 or width < 16:
        raise ValueError("--cols must be at least 1 and --width at least 16")
    for p in [video] + ([cuts_src] if cuts_src and os.path.isfile(cuts_src) else []):
        # realpath, then samefile: a link, or a name that differs only in case, is the same file
        if os.path.realpath(out) == os.path.realpath(p) or (
                os.path.exists(out) and os.path.exists(p) and os.path.samefile(out, p)):
            raise paths.OutputRefused(f"--out {out} is an input ({p}); write the sheet elsewhere")
    ext = os.path.splitext(out)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png"):
        raise paths.OutputRefused(f"--out {out}: the sheet is a .jpg or a .png")
    problem = paths.out_problem(out)
    if problem:
        raise paths.OutputRefused(problem)
    dc.check_tools(ffmpeg=True)
    if not os.path.isfile(video):
        raise dc.CheckError(f"{video} is not a file.")
    info = dc.probe(video)
    vid = dc._video_stream(info)
    if vid is None:
        raise dc.CheckError(f"{video} has no video stream.")
    # shortcut: r_frame_rate is the nominal rate; on a variable-rate file the frames named are near, not exact
    fps = dc.rate(vid.get("r_frame_rate")) or dc.rate(vid.get("avg_frame_rate"))
    dur = dc.duration(info, video)
    if not fps or not dur:
        raise dc.CheckError(f"{video} has no readable frame rate or duration.")
    fps = float(fps)
    total = round(dur * fps)
    audio = any(s.get("codec_type") == "audio" for s in info.get("streams") or [])
    src = dc._src(video)
    if cuts_src:
        cuts = cut_frames(cuts_src, fps, total)
    else:
        th = qc.THRESHOLDS["scdet_threshold"]
        proc = dc._run([dc.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", src, "-map", "0:v:0",
                        "-vf", shots.scdet_filter(th), "-f", "null", "-"], dc.READ_TIMEOUT_S)
        if proc.returncode != 0:
            raise dc.CheckError(f"ffmpeg could not scan {video}: {proc.stderr.strip()[-300:]}")
        cuts = sorted({c for c in (round(t * fps) for t in qc.parse_scdet(proc.stderr, th)) if 0 < c < total})
    if not cuts:
        raise dc.CheckError(f"no cuts in {video}: nothing to draw (give --cuts if the edit has some).")
    tw = width // 2 * 2
    far = round(SIDE_S * fps)
    with tempfile.TemporaryDirectory() as work:
        for i, c in enumerate(cuts, 1):
            label = os.path.join(work, f"label-{i:05d}.pgm")
            label_pgm(f"{i:02d}  {c / fps:.2f}  {c}", tw * 4, label)
            args = []
            for f in (c - far, c - 1, c, c + far):
                # half a frame early: accurate seek lands on the first frame at or after the time
                args += ["-ss", f"{max(0.0, (min(max(f, 0), total - 1) - 0.5) / fps):.6f}", "-i", src]
            # setparams: some masters carry a reserved transfer tag, which newer swscale refuses to convert
            graph = "".join(f"[{k}:v:0]setparams=color_trc=bt709,scale={tw}:-2,setsar=1,format=rgb24[f{k}];"
                            for k in range(4))
            graph += "[f0][f1][f2][f3]hstack=4,drawbox=x=iw/2-1:y=0:w=3:h=ih:color=red:t=fill[row];"
            if audio:
                a0 = max(0.0, c / fps - SIDE_S)
                x = min(round((c / fps - a0) / (2 * SIDE_S) * tw * 4), tw * 4 - 3)
                args += ["-ss", f"{a0:.6f}", "-t", f"{2 * SIDE_S}", "-i", src]
                graph += (f"[4:a:0]apad=whole_dur={2 * SIDE_S},showwavespic=s={tw * 4}x{tw // 4 * 2}:"
                          f"split_channels=0:scale=sqrt:colors=white,format=rgb24,"
                          f"drawbox=x={x}:y=0:w=3:h=ih:color=red:t=fill[wav];")
            n = 5 if audio else 4
            graph += f"[{n}:v:0]format=rgb24[lab];[lab][row]" + ("[wav]vstack=3" if audio else "vstack=2") + "[out]"
            strip = os.path.join(work, f"strip-{i:05d}.png")
            _ffmpeg(dc, args + ["-i", label, "-filter_complex", graph, "-map", "[out]", "-frames:v", "1", strip])
            if not os.path.isfile(strip):  # ffmpeg exits 0 when a seek lands past the last frame it can read
                raise dc.CheckError(f"no picture came out for cut {i} at frame {c} ({c / fps:.2f} s): "
                                    f"{video} may be cut short there. No sheet written.")
        sheet = os.path.join(work, "sheet" + ext)
        # shortcut: one sheet a film; a JPEG stops at 65535 px, so a film with hundreds of cuts wants more --cols
        try:
            _ffmpeg(dc, ["-framerate", "1", "-i", os.path.join(work, "strip-%05d.png"), "-vf",
                         f"tile={cols}x{math.ceil(len(cuts) / cols)}:padding=10:margin=10:color=0x303030",
                         "-frames:v", "1", "-q:v", "3", sheet])
        except dc.CheckError as e:
            raise dc.CheckError(f"{e}" + ("" if ext == ".png" else "\nIf the sheet is over 65535 pixels a "
                                "side it is too big for a .jpg: change --cols or write a .png."))
        os.makedirs(os.path.dirname(os.path.realpath(out)), exist_ok=True)
        with paths.atomic_path(out) as tmp:
            shutil.copyfile(sheet, tmp)
    return {"out": os.path.abspath(out), "cuts": cuts, "fps": fps, "audio": audio}


def run(args):
    from rpresolve import delivercheck as dc, paths
    try:
        r = make(args.video, args.out, args.cuts, args.cols, args.width)
    except (paths.OutputRefused, ValueError, dc.ToolMissing) as e:
        print(f"cut-sheet: {e}", file=sys.stderr)
        return 2
    except (dc.CheckError, OSError) as e:
        print(f"cut-sheet: {e}", file=sys.stderr)
        return 1
    print(f"cut-sheet: {len(r['cuts'])} cuts at frames {', '.join(str(c) for c in r['cuts'])}"
          + ("" if r["audio"] else " (no audio stream: frames only)") + f" -> {r['out']}")
    return 0


if __name__ == "__main__":
    cli.script(__name__)
