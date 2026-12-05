"""narrate: written lines over footage. A person writes the lines and a picture brief for each; this finds
candidate shots, renders a vertical draft with each line on screen, and retimes the cut to a read of the lines.

A piece is a folder. lines.md holds one beat a row, `LINE | PICTURE BRIEF`. find writes picks.json (candidates
per beat, "pick" chooses one) and sheet.jpg. render writes the draft, a voice guide and a check sheet. voice
reads a recording of the lines and sets each beat's seconds from its pauses.

The constants are starting values from two hand-made pieces. Nothing here chooses words or briefs.
"""
import json
import os
import re
import subprocess
import textwrap

from PIL import Image, ImageDraw, ImageFilter, ImageFont

CPS = 13.0        # characters a second a viewer reads comfortably
MIN_S = 2.0       # no line is on screen for less
BREATH_S = 0.6    # after every line
SENTENCE_S = 0.7  # more after a line that ends a sentence
LAST_S = 1.2      # more after the last line
W, H = 1080, 1920
SAFE = {"top": 270, "bottom": 670, "side": 65}  # where platform furniture leaves a 9:16 frame clear
FONT_PX, ROW_PX, WRAP = 62, 80, 24
SILENCE_DB, SILENCE_S = -35, 0.3


def parse_lines(text):
    """`LINE | BRIEF` rows; blank rows, # headings and markdown table rules are skipped."""
    beats = []
    for row in text.splitlines():
        row = row.strip().strip("|").strip()
        if not row or row.startswith("#") or set(row) <= set("-| :"):
            continue
        if "|" not in row:
            raise ValueError(f"no picture brief on this row (want LINE | BRIEF): {row}")
        line, brief = (x.strip() for x in row.split("|", 1))
        if not line or not brief:
            raise ValueError(f"an empty line or brief: {row}")
        beats.append({"beat": len(beats) + 1, "line": line, "brief": brief})
    if not beats:
        raise ValueError("no lines found")
    return beats


def read_s(line):
    return max(MIN_S, len(line) / CPS)


def seconds(line, last=False):
    """How long a line's shot holds: reading time, a breath, more at a sentence end or the end."""
    return round(read_s(line) + BREATH_S + (LAST_S if last else SENTENCE_S if line.rstrip()[-1:] in ".!?" else 0), 2)


def wrap(line, width=WRAP):
    """The narrowest wrap that keeps the row count, so no word sits alone on the last row."""
    best = textwrap.wrap(line, width)
    for w in range(width - 1, 9, -1):
        rows = textwrap.wrap(line, w)
        if len(rows) != len(best):
            break
        best = rows
    return best


def set_size(px):
    """Type size in pixels on the 1080-wide frame; the row height and the wrap width follow it."""
    global FONT_PX, ROW_PX, WRAP
    if not 30 <= px <= 140:
        raise ValueError("type size is 30 to 140 px")
    FONT_PX, ROW_PX, WRAP = int(px), round(px * 80 / 62), max(10, round(24 * 62 / px))


def passing(c, prefix):
    """Ids of the shoot's shots that pass the quality gate, or None where the gate cannot read this shoot."""
    from . import gate
    try:
        g = gate.load(c, prefix)
    except ValueError:
        return None
    return {r["id"] for r, ok in zip(g.rows, g.ok) if ok and r}


def candidates(c, beats, prefix, k=3, find=None, ok=None):
    """k candidate shots per beat from one shoot. A clip too short for its line is not offered, and a clip
    that is some earlier beat's first candidate is not offered again. ok: shot ids to keep to (the gate's passes)."""
    if find is None:
        from . import search
        find = search.find
    used = set()
    for i, b in enumerate(beats):
        need = seconds(b["line"], last=i == len(beats) - 1)
        b["candidates"] = [{"shot": r["id"], "relpath": r["relpath"], "t": r["t"], "duration": r["duration"], "thumb": r["thumb"]}
                           for r in find(c, b["brief"], limit=k * 12, prefix=prefix, max_per_clip=1, exclude_clips=tuple(used))
                           if (r["duration"] or 0) >= need + 0.2 and (ok is None or r["id"] in ok)][:k]
        b["pick"] = 0
        if b["candidates"]:
            used.add(b["candidates"][0]["relpath"])
    return beats


def chosen(beat):
    if not beat.get("candidates"):
        return None
    if not 0 <= beat.get("pick", 0) < len(beat["candidates"]):
        raise ValueError(f"beat {beat['beat']}: pick {beat['pick']} is not one of its {len(beat['candidates'])} candidates")
    return beat["candidates"][beat.get("pick", 0)]


def check(beats):
    """Every reason these picks cannot be rendered, in words. Empty means go."""
    bad, seen = [], {}
    for i, b in enumerate(beats):
        p, n = chosen(b), b["beat"]
        if p is None:
            bad.append(f"beat {n}: no shot long enough was found for it")
            continue
        if p["relpath"] in seen:
            bad.append(f"beat {n}: the same take as beat {seen[p['relpath']]} ({p['relpath']})")
        seen[p["relpath"]] = n
        hold = b.get("seconds") or seconds(b["line"], last=i == len(beats) - 1)
        if (p["duration"] or 0) < hold + 0.2:
            bad.append(f"beat {n}: the clip runs {p['duration'] or 0:.1f} s and the line needs {hold:.1f} s")
        if hold < read_s(b["line"]) - 0.05:
            bad.append(f"beat {n}: {hold:.1f} s is less than the {read_s(b['line']):.1f} s the line takes to read")
        rows = wrap(b["line"])
        if len(rows) * ROW_PX > H - SAFE["top"] - SAFE["bottom"]:
            bad.append(f"beat {n}: {len(rows)} rows of text do not fit the safe zone; split the line")
    return bad


def text_box(rows):
    y0 = (SAFE["top"] + H - SAFE["bottom"]) // 2 - len(rows) * ROW_PX // 2
    return SAFE["side"], y0 - 30, W - SAFE["side"], y0 + len(rows) * ROW_PX + 30


def backing(luma):
    """How dark the patch behind the text is, from the mean brightness (0 to 255) of the frame under it."""
    return max(0.0, min(0.6, (luma - 50) / 150))


def card(line, luma, font_path=None):
    """The line as a transparent 1080 x 1920 picture: white type, a soft shadow, a dark patch scaled to the frame."""
    font = ImageFont.truetype(font_path, FONT_PX) if font_path else ImageFont.load_default(FONT_PX)
    rows = wrap(line)
    box = text_box(rows)
    back = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(back).rounded_rectangle(box, 40, fill=(0, 0, 0, int(backing(luma) * 255)))
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(shadow)
    xs = []
    for i, row in enumerate(rows):
        w = d.textlength(row, font=font)
        if w > W - 2 * SAFE["side"]:
            raise ValueError(f"this row is wider than the safe zone: {row}")
        xs.append((W - w) / 2)
        d.text((xs[i], box[1] + 30 + i * ROW_PX + 3), row, font=font, fill=(0, 0, 0, 150))
    im = Image.alpha_composite(back.filter(ImageFilter.GaussianBlur(40)), shadow.filter(ImageFilter.GaussianBlur(4)))
    d = ImageDraw.Draw(im)
    for i, row in enumerate(rows):
        d.text((xs[i], box[1] + 30 + i * ROW_PX), row, font=font, fill=(255, 255, 255, 255))
    return im


def windows(speech, n, total):
    """n windows covering 0 to total from the spans of speech in a read: the n - 1 longest pauses are the line
    breaks, and each cut falls in the middle of its pause."""
    speech = sorted(speech)
    if len(speech) < n:
        raise ValueError(f"the recording has {len(speech)} stretch(es) of speech for {n} lines; leave a clear pause between lines")
    gaps = sorted(range(len(speech) - 1), key=lambda i: speech[i][1] - speech[i + 1][0])[:n - 1]
    cuts = [0.0] + sorted((speech[i][1] + speech[i + 1][0]) / 2 for i in gaps) + [total]
    return [(round(a, 2), round(b, 2)) for a, b in zip(cuts, cuts[1:])]


def speech_spans(silences, total):
    """The complement of the silent spans."""
    out, t = [], 0.0
    for a, b in sorted(silences):
        if a - t > 0.05:
            out.append((t, a))
        t = max(t, b)
    if total - t > 0.05:
        out.append((t, total))
    return out


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise ValueError(f"{cmd[0]} failed: {r.stderr.strip()[-300:]}")
    return r


def _probe(path):
    j = json.loads(_run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", path]).stdout)
    return float(j["format"]["duration"]), any(s.get("codec_type") == "audio" for s in j["streams"])


def _load(piece):
    path = os.path.join(piece, "picks.json")
    if not os.path.exists(path):
        raise ValueError(f"no picks.json in {piece}; run narrate find first")
    with open(path) as f:
        return json.load(f)


def _save(piece, beats):
    with open(os.path.join(piece, "picks.json"), "w") as f:
        json.dump(beats, f, indent=1, ensure_ascii=False)


def find(c, piece, prefix, k=3, finder=None, gate=True):
    """lines.md to picks.json and sheet.jpg (a row a beat, candidates A, B, C). Only shots that pass the quality gate
    are offered, unless gate is false or the gate cannot read the shoot; beat 1's "gated" says which."""
    ok = passing(c, prefix) if gate else None
    with open(os.path.join(piece, "lines.md")) as f:
        beats = candidates(c, parse_lines(f.read()), prefix, k, finder, ok)
    beats[0]["gated"] = ok is not None
    _save(piece, beats)
    sheet = Image.new("RGB", (k * 324, len(beats) * 204), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    for r, b in enumerate(beats):
        for i, p in enumerate(b["candidates"]):
            if p["thumb"] and os.path.exists(p["thumb"]):
                im = Image.open(p["thumb"]).convert("RGB")
                im.thumbnail((320, 180))
                sheet.paste(im, (i * 324, r * 204 + 20))
            d.text((i * 324 + 4, r * 204 + 4), f"{b['beat']}{'ABCDEFGH'[i]}  {os.path.basename(p['relpath'])} @{p['t']:.0f}s", fill=(255, 255, 255))
    sheet.save(os.path.join(piece, "sheet.jpg"), quality=88)
    return beats


def voice(piece, take):
    """Set each beat's seconds from the pauses in a read of the lines, and note the take for the render."""
    beats = _load(piece)
    total, has_a = _probe(take)
    if not has_a:
        raise ValueError(f"{take} has no audio")
    err = _run(["ffmpeg", "-hide_banner", "-i", take, "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_S}", "-f", "null", "-"]).stderr
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", err)]
    spans = windows(speech_spans(list(zip(starts, ends + [total] * (len(starts) - len(ends)))), total), len(beats), total)
    for b, (a, z) in zip(beats, spans):
        b["seconds"] = round(z - a, 2)
    beats[0]["voice"] = os.path.abspath(take)
    bad = check(beats)
    _save(piece, beats)
    return beats, bad


def render(piece, tag="1", font=None, lut=None, resolve=None, music=None, size=None):
    """The draft: each beat's shot held for its seconds, cropped to 9:16, its line on screen; then a voice guide and
    a check sheet with one frame a beat. A pick's own "lut" and "full_range" win over the arguments."""
    if resolve is None:
        from . import roots
        resolve = roots.local_paths
    if size:
        set_size(size)
    if music and not os.path.exists(music):
        raise ValueError(f"no music file at {music}")
    beats = _load(piece)
    bad = check(beats)
    if bad:
        raise ValueError("not rendered:\n  " + "\n  ".join(bad))
    work = os.path.join(piece, "work")
    os.makedirs(work, exist_ok=True)
    segs, guide, t0 = [], [], 0.0
    for i, b in enumerate(beats):
        p, n = chosen(b), b["beat"]
        path = next((x for x in resolve(p["relpath"]) if os.path.exists(x)), None)
        if path is None:
            raise ValueError(f"beat {n}: {p['relpath']} is not readable on this machine")
        dur, has_a = _probe(path)
        seg = b.get("seconds") or seconds(b["line"], last=i == len(beats) - 1)
        if dur < seg + 0.1:
            raise ValueError(f"beat {n}: the file runs {dur:.1f} s and the line needs {seg:.1f} s")
        ss = max(0.0, min(p["t"] - seg / 2, dur - seg - 0.05))
        cube = p.get("lut") or lut
        grade = ("scale=in_range=full:out_range=tv," if p.get("full_range") else "") + (f"lut3d='{cube}'," if cube else "")
        frame = os.path.join(work, "frame.png")
        _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{ss + seg / 2:.3f}", "-i", path, "-frames:v", "1",
              "-vf", f"{grade}crop='min(iw,ih*9/16)':ih,scale={W}:{H}", frame])
        luma = sum(Image.open(frame).convert("L").crop(text_box(wrap(b["line"]))).resize((32, 32)).tobytes()) / 1024
        png = os.path.join(work, f"text{n:02d}.png")
        card(b["line"], luma, font).save(png)
        out = os.path.join(work, f"seg{n:02d}.mp4")
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{ss:.3f}", "-t", f"{seg:.3f}", "-i", path, "-loop", "1", "-t", f"{seg:.3f}", "-i", png]
        if not has_a:
            cmd += ["-f", "lavfi", "-t", f"{seg:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        fc = (f"[0:v]{grade}crop='min(iw,ih*9/16)':ih,scale={W}:{H}:flags=lanczos,fps=30[v];"
              f"[1:v]format=rgba,fade=in:st=0:d=0.3:alpha=1,fade=out:st={seg - 0.35:.2f}:d=0.35:alpha=1[t];[v][t]overlay,format=yuv420p[o]")
        _run(cmd + ["-filter_complex", fc, "-map", "[o]", "-map", "0:a:0" if has_a else "2:a:0",
                    "-af", f"aresample=48000,afade=t=in:d=0.15,afade=t=out:st={seg - 0.2:.2f}:d=0.2", "-ac", "2", "-t", f"{seg:.3f}",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-color_primaries", "bt709", "-color_trc", "bt709",
                    "-colorspace", "bt709", "-c:a", "aac", "-b:a", "256k", out])
        segs.append(out)
        guide.append((n, round(t0, 1), round(t0 + seg, 1), b["line"], round(luma), os.path.basename(p["relpath"])))
        t0 += seg
    with open(os.path.join(work, "list.txt"), "w") as f:
        f.write("".join(f"file '{os.path.basename(s)}'\n" for s in segs))
    name = re.sub(r"[^A-Za-z0-9]+", "-", os.path.basename(os.path.abspath(piece))).strip("-") or "piece"
    final = os.path.join(piece, f"{name}_draft{tag}_9x16.mp4")
    take = beats[0].get("voice")
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", os.path.join(work, "list.txt")]
    mix, ins = [f"[0:a]volume={-14 if take else 0}dB[a0]"], ["[a0]"]  # camera sound drops under a read
    for src, db in ((take, 0), (music, -20 if take else -12)):
        if src:
            cmd += ["-i", src]
            k = len(ins)
            mix.append(f"[{k}:a]aresample=48000,volume={db}dB" + (f",afade=t=out:st={max(0.0, t0 - 1.5):.2f}:d=1.5" if src is music else "") + f"[a{k}]")
            ins.append(f"[a{k}]")
    cmd += ["-filter_complex", ";".join(mix) + f";{''.join(ins)}amix=inputs={len(ins)}:duration=first:normalize=0,loudnorm=I=-16:TP=-2:LRA=11[a]",
            "-map", "0:v", "-map", "[a]"]
    _run(cmd + ["-c:v", "copy", "-ar", "48000", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", final])
    with open(os.path.join(piece, f"voice-guide-draft{tag}.md"), "w") as f:
        f.write("# Voice guide: read each line inside its window\n\n| # | In | Out | Line |\n|---|---|---|---|\n"
                + "".join(f"| {n} | {a} | {z} | {line} |\n" for n, a, z, line, _, _ in guide))
    stamp = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d},{int(round(t % 1 * 1000)) % 1000:03d}"
    with open(os.path.join(piece, f"captions-draft{tag}.srt"), "w") as f:  # the lines as a sidecar, for a platform's own captions
        f.write("".join(f"{n}\n{stamp(a)} --> {stamp(z)}\n{line}\n\n" for n, a, z, line, _, _ in guide))
    sheet = Image.new("RGB", (270 * len(guide), 480))
    for i, (_, a, z, *_rest) in enumerate(guide):
        _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{(a + z) / 2:.2f}", "-i", final, "-frames:v", "1", "-vf", "scale=270:480", frame])
        sheet.paste(Image.open(frame), (270 * i, 0))
    sheet.save(os.path.join(piece, f"check-draft{tag}.jpg"), quality=85)
    return {"file": final, "seconds": round(t0, 1), "voice": bool(take), "music": bool(music),
            "beats": [{"beat": n, "in": a, "out": z, "file": src, "luma": luma, "backing": round(backing(luma), 2)} for n, a, z, _, luma, src in guide]}
