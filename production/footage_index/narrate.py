"""narrate: written lines over footage. A person writes the lines and a picture brief for each; this finds
candidate shots, orders the picks as a run, renders a vertical draft with each line on screen, retimes the cut to
a read of the lines, and writes a cut manifest an editor timeline can be built from.

A piece is a folder. lines.md holds one beat a row, `LINE | PICTURE BRIEF | RELATION` (the relation is optional).
A line of `-` is a shot with no words. A brief of `=` holds the previous shot under this line. find writes
picks.json (candidates per beat, "pick" chooses one) and sheet.jpg. render writes the draft, a voice guide, an
.srt and a check sheet. voice sets each beat's seconds from the pauses in a recording of the lines. manifest
writes manifest.json for rpresolve's assemble_timeline.

The constants are starting values from two hand-made pieces. Nothing here chooses words or briefs.
"""
import json
import os
import re
import subprocess
import textwrap

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

CPS = 13.0        # characters a second a viewer reads comfortably
MIN_S = 2.0       # no line is on screen for less
BREATH_S = 0.6    # after every line
SENTENCE_S = 0.7  # more after a line that ends a sentence
LAST_S = 1.2      # more after the last line
SILENT_S = 3.0    # a shot with no words
TEXT_IN_S = 0.3   # the picture arrives before the words
W, H = 1080, 1920
SAFE = {"top": 270, "bottom": 670, "side": 65}  # where platform furniture leaves a 9:16 frame clear
FONT_PX, ROW_PX, WRAP = 62, 80, 24
ASPECTS = ("9x16", "16x9")
SAFE_16X9 = {"top": 90, "bottom": 130, "side": 140}
FONT_16X9, ROW_16X9, WRAP_16X9 = 52, 68, 44
SILENCE_DB, SILENCE_S = -35, 0.3
TEXTURE_SD = 38   # brightness spread (0 to 255) under the text past which the frame is blurred there
BAND_FEATHER = 55  # px the band behind the text fades over, above and below
DUP_COS = 0.9     # two shots this alike do not sit side by side
# how a line and its picture relate: the line fixes what a loose picture means; each supplies what the other
# lacks; one adds to the other; the picture carries the beat; or the picture shows what the line names
RELATIONS = ("anchor", "relay", "additive", "picture", "literal")


def parse_lines(text):
    """`LINE | BRIEF | RELATION` rows; blank rows, # headings and markdown table rules are skipped."""
    beats = []
    for row in text.splitlines():
        row = row.strip().strip("|").strip()
        if not row or row.startswith("#") or set(row) <= set("-| :"):
            continue
        cells = [x.strip() for x in row.split("|")]
        if len(cells) < 2 or len(cells) > 3 or not cells[0] or not cells[1]:
            raise ValueError(f"want LINE | BRIEF, or LINE | BRIEF | RELATION: {row}")
        b = {"beat": len(beats) + 1, "line": "" if cells[0] == "-" else cells[0], "brief": cells[1]}
        if cells[1] == "=":
            if not beats or not b["line"]:
                raise ValueError(f"a brief of = holds the previous shot under a line, so it needs both: {row}")
            b["hold"] = True
        if len(cells) == 3 and cells[2]:
            name, _, why = (x.strip() for x in cells[2].partition(":"))
            if name not in RELATIONS:
                raise ValueError(f"the relation is one of {', '.join(RELATIONS)}: {row}")
            if name == "literal" and not why:
                raise ValueError(f"a literal picture needs its reason (literal: why): {row}")
            b["relation"] = name
            if why:
                b["why"] = why
        beats.append(b)
    if not beats:
        raise ValueError("no lines found")
    return beats


def read_s(line):
    return max(MIN_S, len(line) / CPS) if line else 0.0


def seconds(line, last=False):
    """How long a line's shot holds: reading time, a breath, more at a sentence end or the end."""
    if not line:
        return SILENT_S
    return round(read_s(line) + BREATH_S + (LAST_S if last else SENTENCE_S if line.rstrip()[-1:] in ".!?" else 0), 2)


def hold_s(beats, i):
    return beats[i].get("seconds") or seconds(beats[i]["line"], last=i == len(beats) - 1)


def run_s(beats, i):
    """A beat's seconds plus those of the beats after it that hold its shot."""
    j = i + 1
    while j < len(beats) and beats[j].get("hold"):
        j += 1
    return round(sum(hold_s(beats, k) for k in range(i, j)), 2)


def _geom(aspect="9x16"):
    """(w, h, safe, font_px, row_px, wrap_chars) for 9x16 or 16x9."""
    if aspect == "9x16":
        return W, H, SAFE, FONT_PX, ROW_PX, WRAP
    if aspect == "16x9":
        scale = FONT_PX / 62.0
        fpx = round(FONT_16X9 * scale)
        rpx = round(fpx * ROW_16X9 / FONT_16X9)
        wch = max(16, round(WRAP_16X9 * FONT_16X9 / fpx))
        return 1920, 1080, SAFE_16X9, fpx, rpx, wch
    raise ValueError(f"aspect is one of {', '.join(ASPECTS)}, not {aspect!r}")


def wrap(line, width=None, aspect="9x16"):
    """The narrowest wrap that keeps the row count, so no word sits alone on the last row."""
    width = width or _geom(aspect)[5]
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


def gate_reasons(c, prefix):
    """({shot id: None if it passes, else the gate's reason}, gate.counts) for the shoot, or (None, None) where the gate
    cannot read it. Read through story's Pool, so each camera is judged against its own shots and a second camera is not
    dropped whole as another colour state."""
    from . import gate, story
    try:
        g = story.Pool(c, prefix)
    except ValueError:
        return None, None
    return {r["id"]: why for r, why in zip(g.rows, g.reason) if r}, gate.counts(g.summary())


def _scale(caption):
    s = str((caption or {}).get("shot_size") or "").lower()
    return next((k for k in ("wide", "medium", "close") if s.startswith(k)), None)


def candidates(c, beats, prefix, k=3, find=None, reasons=None, strict=False):
    """k candidate shots per beat from one shoot, then up to k the gate failed, each marked "gated" with its reason so a
    person reading the sheet sees what the gate withheld. A clip too short for its line (and the lines that hold it) is not
    offered, and a clip that is some earlier beat's first candidate is not offered again. reasons: {shot id: None or the
    gate's reason}; a shot outside it, or on the person's own exclude list, is never offered, and strict offers passes only."""
    if find is None:
        from . import search
        find = search.find
    used = set()
    for i, b in enumerate(beats):
        b["candidates"], b["pick"] = [], 0
        if b.get("hold"):
            continue
        need, ok, held = run_s(beats, i), [], []
        for r in find(c, b["brief"], limit=k * 12, prefix=prefix, max_per_clip=1, exclude_clips=tuple(used), sources_only=True):
            why = None if reasons is None else reasons.get(r["id"], "excluded")
            if (r["duration"] or 0) < need + 0.2 or why == "excluded" or (why and strict):
                continue
            (held if why else ok).append({"shot": r["id"], "relpath": r["relpath"], "t": r["t"], "duration": r["duration"],
                                          "thumb": r["thumb"], "scale": _scale(r.get("caption")), "gated": why})
        b["candidates"] = (ok[:k] + held[:k])[:len(LETTERS)]
        if b["candidates"]:
            used.add(b["candidates"][0]["relpath"])
    return beats


def sequence(beats, vectors=None):
    """Set each beat's pick with its neighbour in view: the best-ranked candidate, unless it repeats the last shot's
    scale, is nearly the same picture as the last shot, is a take already used, or opens the piece on something
    other than a wide. Greedy, first beat to last. vectors: {shot id: unit embedding}; without them only scale is read."""
    vectors, prev, taken = vectors or {}, None, set()
    for b in beats:
        if not b.get("candidates"):
            continue

        def cost(ip):
            i, p = ip
            a, z = vectors.get(p["shot"]), vectors.get(prev["shot"]) if prev else None
            return (i + (1e6 if p["relpath"] in taken else 0) + (1e3 if p.get("gated") else 0)
                    + (2 if prev and p.get("scale") and p["scale"] == prev.get("scale") else 0)
                    + (4 if a is not None and z is not None and float(a @ z) > DUP_COS else 0)
                    + (2 if prev is None and p.get("scale") not in (None, "wide") else 0))
        b["pick"], prev = min(enumerate(b["candidates"]), key=cost)
        taken.add(prev["relpath"])
    return beats


def chosen(beat):
    if not beat.get("candidates"):
        return None
    if not 0 <= beat.get("pick", 0) < len(beat["candidates"]):
        raise ValueError(f"beat {beat['beat']}: pick {beat['pick']} is not one of its {len(beat['candidates'])} candidates")
    return beat["candidates"][beat.get("pick", 0)]


def check(beats, aspect="9x16"):
    """Every reason these picks cannot be rendered, in words. Empty means go."""
    _, h, safe, _, row_px, _ = _geom(aspect)
    bad, seen = [], {}
    for i, b in enumerate(beats):
        n, hold = b["beat"], hold_s(beats, i)
        if b["line"]:
            if hold < read_s(b["line"]) - 0.05:
                bad.append(f"beat {n}: {hold:.1f} s is less than the {read_s(b['line']):.1f} s the line takes to read")
            if len(wrap(b["line"], aspect=aspect)) * row_px > h - safe["top"] - safe["bottom"]:
                bad.append(f"beat {n}: {len(wrap(b['line'], aspect=aspect))} rows of text do not fit the safe zone; split the line")
        if b.get("hold"):
            if i == 0:
                bad.append("beat 1: there is no shot before it to hold")
            continue
        p = chosen(b)
        if p is None:
            bad.append(f"beat {n}: no shot long enough was found for it")
            continue
        if p["relpath"] in seen:
            bad.append(f"beat {n}: the same take as beat {seen[p['relpath']]} ({p['relpath']})")
        seen[p["relpath"]] = n
        if (p["duration"] or 0) < run_s(beats, i) + 0.2:
            bad.append(f"beat {n}: the clip runs {p['duration'] or 0:.1f} s and the line needs {run_s(beats, i):.1f} s")
    return bad


LETTERS = "ABCDEFGH"  # candidates a beat, at most
PLACES = ("high", "centre", "low")  # where in the safe zone a line sits


def text_box(rows, where="centre", aspect="9x16"):
    if where not in PLACES:
        raise ValueError(f"a beat's text is one of {', '.join(PLACES)}, not {where!r}")
    w, h, safe, _, row_px, _ = _geom(aspect)
    pad = 24 if aspect == "16x9" else 40
    tall, top, bottom = len(rows) * row_px, safe["top"] + pad, h - safe["bottom"] - pad
    y0 = {"high": top, "centre": (top + bottom - tall) // 2, "low": bottom - tall}[where]
    return safe["side"], y0 - 30, w - safe["side"], y0 + len(rows) * row_px + 30


def _band(box, w=W):
    return -200, box[1] - 40, w + 200, box[3] + 40


def crop(p, aspect="9x16"):
    """The aspect crop of a pick: centred, or placed by its "x" (0 keeps the left edge, 1 the right)."""
    x = p.get("x", 0.5)
    if not isinstance(x, (int, float)) or isinstance(x, bool) or not 0 <= x <= 1:
        raise ValueError(f"a pick's x is a number from 0 (left) to 1 (right), not {x!r}")
    if aspect == "16x9":
        return f"crop='min(iw,ih*16/9)':'min(ih,iw*9/16)':'(iw-ow)*{x}':'(ih-oh)/2'"
    if aspect == "9x16":
        return f"crop='min(iw,ih*9/16)':ih:'(iw-ow)*{x}':0"
    raise ValueError(f"aspect is one of {', '.join(ASPECTS)}, not {aspect!r}")


def saliency_x(image_path):
    """Horizontal attention centre (0..1) from macOS Vision saliency via rpresolve.scene, else None."""
    if not image_path or not os.path.isfile(image_path):
        return None
    try:
        from rpresolve import scene as rpscene
        res = rpscene.saliency(image_path)
    except Exception:
        return None
    boxes = (res or {}).get("attention") or (res or {}).get("objectness") or []
    if not boxes:
        return None
    cx = sum((b["x"] + b["w"] / 2.0) * max(b["w"] * b["h"], 1e-6) for b in boxes)
    wt = sum(max(b["w"] * b["h"], 1e-6) for b in boxes)
    return round(min(max(cx / wt, 0.0), 1.0), 4) if wt > 0 else None


def backing(luma):
    """How dark the patch behind the text is, from the mean brightness (0 to 255) of the frame under it."""
    return max(0.0, min(0.6, (luma - 50) / 150))


def card(line, luma, font_path=None, floor=0.0, where="centre", aspect="9x16"):
    """The line as a transparent frame picture: white type, a soft shadow, a dark patch scaled to the frame."""
    w, h, safe, font_px, row_px, _ = _geom(aspect)
    font = ImageFont.truetype(font_path, font_px) if font_path else ImageFont.load_default(font_px)
    rows = wrap(line, aspect=aspect)
    box = text_box(rows, where, aspect=aspect)
    back = Image.new("RGBA", (w, h), (0, 0, 0, 0))  # a band the width of the frame, so only its top and bottom feather
    ImageDraw.Draw(back).rectangle(_band(box, w), fill=(0, 0, 0, int(max(floor, backing(luma)) * 255)))
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(shadow)
    xs = []
    for i, row in enumerate(rows):
        tw = d.textlength(row, font=font)
        if tw > w - 2 * safe["side"]:
            raise ValueError(f"this row is wider than the safe zone: {row}")
        xs.append((w - tw) / 2)
        d.text((xs[i], box[1] + 30 + i * row_px + 3), row, font=font, fill=(0, 0, 0, 150))
    im = Image.alpha_composite(back.filter(ImageFilter.GaussianBlur(BAND_FEATHER)), shadow.filter(ImageFilter.GaussianBlur(4)))
    d = ImageDraw.Draw(im)
    for i, row in enumerate(rows):
        d.text((xs[i], box[1] + 30 + i * row_px), row, font=font, fill=(255, 255, 255, 255))
    return im


def blur_mask(line, where="centre", aspect="9x16"):
    """White where the frame is blurred behind the text, feathered to black."""
    w, h, _, _, _, _ = _geom(aspect)
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rectangle(_band(text_box(wrap(line, aspect=aspect), where, aspect=aspect), w), fill=255)
    return m.filter(ImageFilter.GaussianBlur(BAND_FEATHER)).convert("RGB")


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


def _vectors(c, beats):
    import numpy as np
    ids = [p["shot"] for b in beats for p in b["candidates"]]
    try:
        return {s: np.frombuffer(e, dtype=np.float32) for s, e in c.execute(
            "SELECT shot_id, embedding FROM vec_shots WHERE shot_id IN (%s)" % ",".join("?" * len(ids)), ids)} if ids else {}
    except Exception:  # an index with no vectors still gets the scale rule
        return {}


def find(c, piece, prefix, k=3, finder=None, gate=True, strict=False):
    """lines.md to picks.json and sheet.jpg (a row a beat: the gate's passes first, then the shots it failed, marked with
    the reason), the picks set by sequence(). gate false, or a shoot the gate cannot read, offers every shot unmarked;
    strict offers passes only. Beat 1's "gated" says whether the gate was read and "gate" holds its counts (gate.counts)."""
    reasons, counts = gate_reasons(c, prefix) if gate else (None, None)
    with open(os.path.join(piece, "lines.md")) as f:
        beats = candidates(c, parse_lines(f.read()), prefix, k, finder, reasons, strict)
    sequence(beats, _vectors(c, beats) if finder is None else None)
    beats[0]["gated"], beats[0]["gate"], beats[0]["strict"] = reasons is not None, counts, bool(strict and reasons is not None)
    _save(piece, beats)
    cols = max([k] + [len(b["candidates"]) for b in beats])
    sheet = Image.new("RGB", (cols * 324, len(beats) * 204), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    for r, b in enumerate(beats):
        for i, p in enumerate(b["candidates"]):
            if p["thumb"] and os.path.exists(p["thumb"]):
                im = Image.open(p["thumb"]).convert("RGB")
                im.thumbnail((320, 180))
                sheet.paste(im, (i * 324, r * 204 + 20))
            d.text((i * 324 + 4, r * 204 + 4), f"{b['beat']}{LETTERS[i]}{' *' if i == b['pick'] else ''}  {os.path.basename(p['relpath'])} @{p['t']:.0f}s"
                   + (f"  GATE: {p['gated']}" if p.get("gated") else ""),
                   fill=(255, 255, 255))
    sheet.save(os.path.join(piece, "sheet.jpg"), quality=88)
    return beats


def _norm_tokens(text):
    return re.findall(r"[a-z0-9']+", text.lower())


def align_windows(lines, words, total):
    """Map spoken lines onto word-level timestamps [{word, start, end}], placing each cut at the
    midpoint of the pause between the last word of line i and the first word of line i + 1.
    Returns [(a, b), ...] or raises ValueError when the transcript cannot cover the lines."""
    stream = [(tok, float(w["start"]), float(w["end"]))
              for w in words
              for tok in _norm_tokens(str(w.get("word") or ""))]
    if not stream:
        raise ValueError("transcript has no timed words for alignment")
    spans, pos = [], 0
    for line in lines:
        need = _norm_tokens(line)
        if not need:
            raise ValueError("spoken line has no words to align")
        best_i = None
        # Search forward for the first word of the line within a reasonable lookahead.
        for i in range(pos, len(stream)):
            if stream[i][0] == need[0]:
                best_i = i
                break
        if best_i is None:
            raise ValueError(f"could not align line starting with {need[0]!r} in transcript")
        end_i = best_i
        k = 1
        j = best_i + 1
        while k < len(need) and j < len(stream):
            if stream[j][0] == need[k]:
                end_i = j
                k += 1
            j += 1
        spans.append((stream[best_i][1], stream[end_i][2]))
        pos = end_i + 1
    cuts = [0.0] + [(spans[i][1] + spans[i + 1][0]) / 2.0 for i in range(len(spans) - 1)] + [total]
    return [(round(a, 2), round(b, 2)) for a, b in zip(cuts, cuts[1:])]


def voice(piece, take, words=None):
    """Set each beat's seconds from a read of the lines, and note the take for the render.
    When `words` (a word-level transcript JSON path or list) is given, cuts land on the exact
    word boundaries between lines; otherwise falls back to ffmpeg silencedetect pauses."""
    beats = _load(piece)
    said = [b for b in beats if b["line"]]
    total, has_a = _probe(take)
    if not has_a:
        raise ValueError(f"{take} has no audio")
    if words is not None:
        if isinstance(words, str):
            with open(words, encoding="utf-8") as f:
                raw = json.load(f)
            wlist = raw["words"] if isinstance(raw, dict) and "words" in raw else raw
        else:
            wlist = words
        spans = align_windows([b["line"] for b in said], wlist, total)
    else:
        err = _run(["ffmpeg", "-hide_banner", "-i", take, "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_S}", "-f", "null", "-"]).stderr
        starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
        ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", err)]
        spans = windows(speech_spans(list(zip(starts, ends + [total] * (len(starts) - len(ends)))), total), len(said), total)
    for b, (a, z) in zip(said, spans):
        b["seconds"] = round(z - a, 2)
    take = os.path.abspath(take)
    if len(said) < len(beats):  # the read has no pause for a wordless shot: splice the shot's silence into a copy of the take
        cut, parts = iter(spans), []
        for i, b in enumerate(beats):
            parts.append("[0:a]atrim={}:{},asetpts=N/SR/TB".format(*next(cut)) if b["line"] else f"anullsrc=r=48000:cl=stereo,atrim=0:{hold_s(beats, i)}")
            parts[-1] += f",aresample=48000,aformat=channel_layouts=stereo[p{i}]"
        out = os.path.join(os.path.abspath(piece), "voice.wav")
        _run(["ffmpeg", "-v", "error", "-y", "-i", take, "-filter_complex",
              ";".join(parts) + ";" + "".join(f"[p{i}]" for i in range(len(beats))) + f"concat=n={len(beats)}:v=0:a=1[a]", "-map", "[a]", out])
        take = out
    beats[0]["voice"] = take
    bad = check(beats)
    _save(piece, beats)
    return beats, bad


def _spans(beats, resolve, aspect="9x16"):
    """One {beat, pick, path, ss, seg, has_a} a beat: where in which file it plays. A held beat carries on from where
    the beat before it stopped."""
    if resolve is None:
        from . import roots
        resolve = roots.local_paths
    bad = check(beats, aspect=aspect)
    if bad:
        raise ValueError("not built:\n  " + "\n  ".join(bad))
    out = []
    for i, b in enumerate(beats):
        seg = hold_s(beats, i)
        if b.get("hold"):
            last = out[-1]
            out.append({**last, "beat": b, "ss": round(last["ss"] + last["seg"], 3), "seg": seg})
            continue
        p = chosen(b)
        path = next((x for x in resolve(p["relpath"]) if os.path.exists(x)), None)
        if path is None:
            raise ValueError(f"beat {b['beat']}: {p['relpath']} is not readable on this machine")
        dur, has_a = _probe(path)
        run = run_s(beats, i)
        if dur < run + 0.1:
            raise ValueError(f"beat {b['beat']}: the file runs {dur:.1f} s and the line needs {run:.1f} s")
        out.append({"beat": b, "pick": p, "path": path, "ss": round(max(0.0, min(p["t"] - run / 2, dur - run - 0.05)), 3), "seg": seg, "has_a": has_a})
    return out


def _name(piece):
    return re.sub(r"[^A-Za-z0-9]+", "-", os.path.basename(os.path.abspath(piece))).strip("-") or "piece"


def _srt(path, cues):
    stamp = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d},{int(round(t % 1 * 1000)) % 1000:03d}"
    with open(path, "w") as f:
        f.write("".join(f"{k}\n{stamp(a)} --> {stamp(z)}\n{line}\n\n" for k, (a, z, line) in enumerate(cues, 1)))


def _mix(inputs, out_args, t_end, bed_db, duck_voice=False):
    """ffmpeg arguments that mix input 0's sound (at bed_db) with the (path, dB, fade) sources after it.
    When duck_voice is True and two inputs are given (voice + music), sidechain-ducks music under speech."""
    cmd, parts, ins = [], [f"[0:a]volume={bed_db}dB[a0]"], ["[a0]"]
    if duck_voice and len(inputs) == 2:
        (v_src, v_db, _), (m_src, m_db, m_fade) = inputs
        cmd += ["-i", v_src, "-i", m_src]
        parts.append(f"[1:a]aresample=48000,volume={v_db}dB,asplit=2[vk][vm]")
        fade = f",afade=t=out:st={max(0.0, t_end - 1.5):.2f}:d=1.5" if m_fade else ""
        parts.append(f"[2:a]aresample=48000,volume={m_db}dB{fade}[mraw]")
        parts.append("[mraw][vk]sidechaincompress=threshold=0.02:ratio=6:attack=40:release=350[md]")
        ins = ["[a0]", "[vm]", "[md]"]
        return cmd + ["-filter_complex", ";".join(parts) + f";{''.join(ins)}amix=inputs=3:duration=first:normalize=0,loudnorm=I=-16:TP=-2:LRA=11[a]",
                      "-map", "[a]"] + out_args
    for src, db, fade in inputs:
        cmd += ["-i", src]
        k = len(ins)
        parts.append(f"[{k}:a]aresample=48000,volume={db}dB" + (f",afade=t=out:st={max(0.0, t_end - 1.5):.2f}:d=1.5" if fade else "") + f"[a{k}]")
        ins.append(f"[a{k}]")
    return cmd + ["-filter_complex", ";".join(parts) + f";{''.join(ins)}amix=inputs={len(ins)}:duration=first:normalize=0,loudnorm=I=-16:TP=-2:LRA=11[a]",
                  "-map", "[a]"] + out_args


def render(piece, tag="1", font=None, lut=None, resolve=None, music=None, size=None, place=False,
           aspect="9x16", auto_crop=False):
    """The draft: each beat's shot held for its seconds, cropped to aspect (9x16 or 16x9), its line on screen a moment
    after the cut; then a voice guide, an .srt and a check sheet with one frame a beat. Where the frame under a line is
    busy it is blurred there. A pick's own "lut" and "full_range" win over the arguments, and its "x" (0 to 1) places
    the crop (auto_crop uses macOS Vision saliency when x is omitted). A beat's "text" (high, centre, low) places its
    line; with place, a beat that does not say goes where the frame is calmest."""
    w, h, _, _, _, _ = _geom(aspect)
    if size:
        set_size(size)
        w, h, _, _, _, _ = _geom(aspect)
    if music and not os.path.exists(music):
        raise ValueError(f"no music file at {music}")
    beats = _load(piece)
    spans = _spans(beats, resolve, aspect=aspect)
    work = os.path.join(piece, "work")
    os.makedirs(work, exist_ok=True)
    frame = os.path.join(work, "frame.png")
    segs, guide, t0 = [], [], 0.0
    for s in spans:
        b, p, path, ss, seg = s["beat"], dict(s["pick"]), s["path"], s["ss"], s["seg"]
        n, line = b["beat"], b["line"]
        if auto_crop and aspect == "9x16" and "x" not in p:
            sx = saliency_x(p.get("thumb"))
            if sx is not None:
                p["x"] = sx
        cube = p.get("lut") or lut
        grade = ("scale=in_range=full:out_range=tv," if p.get("full_range") else "") + (f"lut3d='{cube}'," if cube else "")
        luma = sd = 0.0
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{ss:.3f}", "-t", f"{seg:.3f}", "-i", path]
        fc, last = [f"[0:v]{grade}{crop(p, aspect=aspect)},scale={w}:{h}:flags=lanczos,fps=30,format=gbrp[v0]"], "v0"
        where = b.get("text", "centre")
        if line:
            stats = {pl: [0.0, 0.0] for pl in (PLACES if place and "text" not in b else (where,))}
            for at in (0.15, 0.5, 0.85):  # the whole hold, not one frame
                _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{ss + seg * at:.3f}", "-i", path, "-frames:v", "1",
                      "-vf", f"{grade}{crop(p, aspect=aspect)},scale={w}:{h}", frame])
                grey = Image.open(frame).convert("L")
                for pl, v in stats.items():
                    st = ImageStat.Stat(grey.crop(text_box(wrap(line, aspect=aspect), pl, aspect=aspect)))
                    v[0], v[1] = max(v[0], st.mean[0]), max(v[1], st.stddev[0])
            where = min(stats, key=lambda pl: (stats[pl][1], pl != "centre"))  # the calmest place; the centre on a tie
            luma, sd = stats[where]
            png = os.path.join(work, f"text{n:02d}.png")
            card(line, luma, font, floor=0.25 if sd > TEXTURE_SD else 0.0, where=where, aspect=aspect).save(png)
            cmd += ["-loop", "1", "-t", f"{seg:.3f}", "-i", png]
            if sd > TEXTURE_SD:
                mask = os.path.join(work, f"mask{n:02d}.png")
                blur_mask(line, where, aspect=aspect).save(mask)
                cmd += ["-loop", "1", "-t", f"{seg:.3f}", "-i", mask]
                fc.append(f"[v0]split[sa][sb];[sb]gblur=sigma=14[bl];[2:v]fps=30,format=gbrp[m];[sa][bl][m]maskedmerge[v1]")
                last = "v1"
            fc.append(f"[1:v]format=rgba,fade=in:st={TEXT_IN_S}:d=0.3:alpha=1,fade=out:st={seg - 0.35:.2f}:d=0.35:alpha=1[t];[{last}][t]overlay,format=yuv420p[o]")
        else:
            fc.append(f"[{last}]format=yuv420p[o]")
        amap = "0:a:0"
        if not s["has_a"]:
            amap = f"{cmd.count('-i')}:a:0"
            cmd += ["-f", "lavfi", "-t", f"{seg:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        out = os.path.join(work, f"seg{n:02d}.mp4")
        _run(cmd + ["-filter_complex", ";".join(fc), "-map", "[o]", "-map", amap,
                    "-af", f"aresample=48000,afade=t=in:d=0.15,afade=t=out:st={seg - 0.2:.2f}:d=0.2", "-ac", "2", "-t", f"{seg:.3f}",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-color_primaries", "bt709", "-color_trc", "bt709",
                    "-colorspace", "bt709", "-c:a", "aac", "-b:a", "256k", out])
        segs.append(out)
        guide.append({"beat": n, "in": round(t0, 1), "out": round(t0 + seg, 1), "line": line, "file": os.path.basename(path),
                      "x": p.get("x", 0.5), "luma": round(luma), "texture": round(sd),
                      "backing": round(max(0.25 if sd > TEXTURE_SD else 0, backing(luma)), 2) if line else 0,
                      "blurred": sd > TEXTURE_SD, "text": where if line else None})
        t0 += seg
    with open(os.path.join(work, "list.txt"), "w") as f:
        f.write("".join(f"file '{os.path.basename(x)}'\n" for x in segs))
    final = os.path.join(piece, f"{_name(piece)}_draft{tag}_{aspect}.mp4")
    take = beats[0].get("voice")
    extra = [(take, 0, False)] * bool(take) + [(music, -12, True)] * bool(music)  # sidechain ducks music under voice
    _run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", os.path.join(work, "list.txt")]
         + _mix(extra, ["-map", "0:v", "-c:v", "copy", "-ar", "48000", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", final],
                t0, -14 if take else 0, duck_voice=bool(take and music)))
    said = [g for g in guide if g["line"]]
    with open(os.path.join(piece, f"voice-guide-draft{tag}.md"), "w") as f:
        f.write("# Voice guide: read each line inside its window\n\n| # | In | Out | Line |\n|---|---|---|---|\n"
                + "".join(f"| {g['beat']} | {g['in']} | {g['out']} | {g['line']} |\n" for g in said))
    _srt(os.path.join(piece, f"captions-draft{tag}.srt"), [(g["in"], g["out"], g["line"]) for g in said])
    tw, th = (480, 270) if aspect == "16x9" else (270, 480)
    sheet = Image.new("RGB", (tw * len(guide), th))
    for i, g in enumerate(guide):
        _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{(g['in'] + g['out']) / 2:.2f}", "-i", final, "-frames:v", "1", "-vf", f"scale={tw}:{th}", frame])
        sheet.paste(Image.open(frame), (tw * i, 0))
    sheet.save(os.path.join(piece, f"check-draft{tag}.jpg"), quality=85)
    return {"file": final, "aspect": aspect, "size": [w, h], "seconds": round(t0, 1), "voice": bool(take), "music": bool(music), "beats": guide}


def manifest(piece, fps=30, music=None, resolve=None, aspect="9x16", overlays=False, font=None):
    """manifest.json: the piece as a cut manifest (version 2, no speech), a span a beat with the times the draft uses,
    for rpresolve's assemble_timeline to build as an editor timeline (1080x1920 or 1920x1080). A read, and music under
    it (sidechain-ducked), are mixed to bed.wav and named as the manifest's music; music alone is named as it is. The
    lines go beside it as captions.srt. For 9x16, writes crops.json carrying each beat's x; with overlays=True, renders
    transparent PNG text cards and embeds them in manifest['overlays']."""
    _geom(aspect)
    if music and not os.path.exists(music):
        raise ValueError(f"no music file at {music}")
    beats = _load(piece)
    spans = _spans(beats, resolve, aspect=aspect)
    ids, cues, overlay_rows, crop_items, t0, f0 = {}, [], [], [], 0.0, 0
    ov_dir = os.path.join(os.path.abspath(piece), f"overlays-{aspect}")
    if overlays:
        os.makedirs(ov_dir, exist_ok=True)
    for idx, s in enumerate(spans, 1):
        ids.setdefault(s["path"], f"s{len(ids) + 1}")
        n_frames = max(1, round((s["ss"] + s["seg"]) * fps) - round(s["ss"] * fps))
        if s["beat"]["line"]:
            cues.append((t0, t0 + s["seg"], s["beat"]["line"]))
            if overlays:
                png = os.path.join(ov_dir, f"beat_{idx:02d}.png")
                where = s["beat"].get("text", "centre")
                card(s["beat"]["line"], 180, font_path=font, floor=0.25, where=where, aspect=aspect).save(png)
                pad_in = min(round(TEXT_IN_S * fps), max(0, n_frames - 2))
                overlay_rows.append({"path": png, "frame": f0 + pad_in, "frames": max(1, n_frames - pad_in)})
        crop_items.append({"index": idx, "name": f"beat {s['beat']['beat']}", "path": s["path"],
                           "in": s["ss"], "out": round(s["ss"] + s["seg"], 3),
                           "cx": float(s["pick"].get("x", 0.5)), "how": "hand" if "x" in s["pick"] else "edge",
                           "status": "hand" if "x" in s["pick"] else "edge", "reason": "", "zoom": 1.0, "speed": 1.0})
        t0 += s["seg"]
        f0 += n_frames
    m = {"version": 2, "speech": False, "fps": fps, "camera_sound": True, "sources": [{"id": i, "path": p} for p, i in ids.items()],
         "clips": [{"name": _name(piece), "spans": [{"source": ids[s["path"]], "in": s["ss"], "out": round(s["ss"] + s["seg"], 3)} for s in spans]}]}
    if overlay_rows:
        m["overlays"] = overlay_rows
    take, bed = beats[0].get("voice"), music
    if take:
        bed = os.path.join(os.path.abspath(piece), "bed.wav")
        if music:
            _run(["ffmpeg", "-v", "error", "-y", "-i", take, "-i", music,
                  "-filter_complex",
                  f"[0:a]aresample=48000,asplit=2[vk][vm];"
                  f"[1:a]aresample=48000,volume=-12dB,afade=t=out:st={max(0.0, t0 - 1.5):.2f}:d=1.5[mraw];"
                  f"[mraw][vk]sidechaincompress=threshold=0.02:ratio=6:attack=40:release=350[md];"
                  f"[vm][md]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-16:TP=-2:LRA=11[a]",
                  "-map", "[a]", "-ar", "48000", bed])
        else:
            _run(["ffmpeg", "-v", "error", "-y", "-i", take] + _mix([], ["-ar", "48000", bed], t0, 0))
    if bed:
        m["music"] = {"path": os.path.abspath(bed), "in": 0.0}
    try:
        from rpresolve import cutlist
    except ImportError:
        cutlist = None
    if cutlist:
        try:
            cutlist.validate_manifest(m, allow_no_speech=True)
        except cutlist.CutlistError as e:
            raise ValueError(f"the manifest does not validate: {e}")
    out_name = "manifest.json" if aspect == "9x16" else f"manifest-{aspect}.json"
    out = os.path.join(piece, out_name)
    with open(out, "w") as f:
        json.dump(m, f, indent=1)
    crops_out = None
    if aspect == "9x16":
        crops_out = os.path.join(piece, "crops.json")
        with open(crops_out, "w") as f:
            json.dump({"aspect": "9x16", "reviewed": False, "items": crop_items}, f, indent=1)
    _srt(os.path.join(piece, "captions.srt"), cues)
    return {"file": out, "aspect": aspect, "spans": len(spans), "seconds": round(t0, 2),
            "bed": m.get("music", {}).get("path"), "validated": bool(cutlist),
            "captions": os.path.join(piece, "captions.srt"), "crops": crops_out,
            "overlays": len(overlay_rows)}
