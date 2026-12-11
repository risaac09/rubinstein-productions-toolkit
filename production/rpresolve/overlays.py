"""
rpresolve.overlays: still pictures laid over the edit at given timeline frames, and the two
kinds dense short edits use: a white flash frame on a cut, and a title built a piece at a
time on the beat (edit-methods.md, "Overlays and effect sounds").

A manifest's `overlays` is a list of {path, frame, frames}: an absolute PNG made at the
frame's shape (alpha kept, scaled to the frame), the timeline frame it starts on (0 is the
first frame of the first span) and how many frames it holds. The draft farm draws them on
the finished draft. assemble_timeline lists them under not_built until a live run in
Resolve proves the placement.

    python3 -m rpresolve.overlays flash OUT.png --size 1080x1920
    python3 -m rpresolve.overlays title OUT_DIR --pieces "2|20|202|2026" --size 1080x1920
        [--sub "|||IN 100 PHOTOS"] [--font FILE.ttf] [--height 0.2] [--flip]

`title` writes OUT_DIR/title-01.png ... one per piece, each the whole title so far: the main
text centred with its capital height `--height` of the frame height (narrowed to fit 90% of
the width), and the matching `--sub` line under it at a third of that. With `--flip` each
card is opaque, white on black and black on white in turn; without it the card is clear with
white text over a soft shadow. Pillow draws it; without --font it uses Pillow's own sans.
Placing the cards on beats is the planner's job: one entry per card, its frame the beat's.
"""

import argparse
import json
import os
import subprocess
import sys

KEYS = ("path", "frame", "frames")


class OverlayError(Exception):
    pass


def _whole(x, low):
    return isinstance(x, int) and not isinstance(x, bool) and x >= low


def entries(m, total=None):
    """The manifest's overlays, checked: [] when it has none. total, the draft's frame count,
    also refuses an overlay that runs past the end."""
    items = m.get("overlays") or []
    if not isinstance(items, list):
        raise OverlayError("overlays is a list of {path, frame, frames}")
    for i, o in enumerate(items, 1):
        if not isinstance(o, dict) or set(o) - set(KEYS):
            raise OverlayError(f"overlay {i}: only {', '.join(KEYS)}")
        if not (isinstance(o.get("path"), str) and os.path.isabs(o["path"])):
            raise OverlayError(f"overlay {i}: path must be an absolute .png path")
        if not os.path.isfile(o["path"]):
            raise OverlayError(f"overlay {i}: {o['path']} not found")
        if not (_whole(o.get("frame"), 0) and _whole(o.get("frames"), 1)):
            raise OverlayError(f"overlay {i}: frame is a whole number from 0, frames from 1")
        if total is not None and o["frame"] + o["frames"] > total:
            raise OverlayError(f"overlay {i}: frames {o['frame']} to {o['frame'] + o['frames'] - 1} "
                               f"run past the edit's {total} frames")
    return items


def size(text):
    try:
        w, h = (int(x) for x in text.lower().split("x"))
    except ValueError:
        raise OverlayError(f"--size {text!r}: WIDTHxHEIGHT, e.g. 1080x1920")
    if w < 2 or h < 2:
        raise OverlayError(f"--size {text!r}: too small")
    return w, h


def flash(out, w, h):
    """A white, opaque PNG of the frame's size at out."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=white:s={w}x{h},format=rgb24",
                        "-frames:v", "1", out], capture_output=True, text=True)
    if r.returncode != 0:
        raise OverlayError(f"flash: {r.stderr.strip()[-300:]}")
    return out


def _font(path, px):
    from PIL import ImageFont
    if path:
        return ImageFont.truetype(path, px)
    return ImageFont.load_default(px)


def _fit(draw, text, font_path, cap, max_w):
    """A font whose capital H is about cap pixels high, narrowed until text fits max_w."""
    probe = _font(font_path, 200)
    b = draw.textbbox((0, 0), "H", font=probe)
    px = max(4, int(200 * cap / max(1, b[3] - b[1])))
    while px > 4:
        f = _font(font_path, px)
        b = draw.textbbox((0, 0), text, font=f)
        if b[2] - b[0] <= max_w:
            return f
        px = int(px * 0.92)
    return _font(font_path, 4)


def _centred(draw, text, font, cx, cy, fill, shadow=None):
    b = draw.textbbox((0, 0), text, font=font)
    x, y = cx - (b[0] + b[2]) / 2, cy - (b[1] + b[3]) / 2
    if shadow:
        off = max(2, (b[3] - b[1]) // 25)
        draw.text((x + off, y + off), text, font=font, fill=shadow)
    draw.text((x, y), text, font=font, fill=fill)


def title(out_dir, pieces, w, h, sub=None, font=None, height=0.2, flip=False):
    """One PNG per piece (each the whole title so far) in out_dir; returns their paths."""
    from PIL import Image, ImageDraw
    if not pieces or not all(isinstance(p, str) for p in pieces):
        raise OverlayError("title: give one or more pieces")
    if not 0.02 <= height <= 0.5:
        raise OverlayError("title: --height is a share of the frame height from 0.02 to 0.5")
    sub = list(sub or [])
    if len(sub) > len(pieces):
        raise OverlayError("title: more --sub lines than pieces")
    sub += [""] * (len(pieces) - len(sub))
    os.makedirs(out_dir, exist_ok=True)
    scratch = ImageDraw.Draw(Image.new("RGBA", (w, h)))
    widest = max(pieces, key=len) or "H"
    main_f = _fit(scratch, widest, font, height * h, 0.9 * w)
    longest_sub = max(sub, key=len)
    sub_f = _fit(scratch, longest_sub or "H", font, height * h / 3, 0.9 * w)
    out = []
    for k, (text, line) in enumerate(zip(pieces, sub)):
        if flip:
            bg, fg = ((255, 255, 255, 255), (0, 0, 0, 255)) if k % 2 == 0 else ((0, 0, 0, 255), (255, 255, 255, 255))
            shadow = None
        else:
            bg, fg, shadow = (0, 0, 0, 0), (255, 255, 255, 255), (0, 0, 0, 140)
        img = Image.new("RGBA", (w, h), bg)
        d = ImageDraw.Draw(img)
        if text:
            _centred(d, text, main_f, w / 2, h * 0.47, fg, shadow)
        if line:
            _centred(d, line, sub_f, w / 2, h * (0.47 + height * 0.85), fg, shadow)
        p = os.path.join(out_dir, f"title-{k + 1:02d}.png")
        img.save(p)
        out.append(p)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m rpresolve.overlays", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    f = sub.add_parser("flash", help="a white PNG of the frame's size")
    f.add_argument("out")
    f.add_argument("--size", required=True)
    t = sub.add_parser("title", help="one PNG per piece of a title built on the beat")
    t.add_argument("out_dir")
    t.add_argument("--pieces", required=True, help='pieces separated by |, e.g. "2|20|202|2026"')
    t.add_argument("--sub", help="the line under each piece, separated by |")
    t.add_argument("--size", required=True)
    t.add_argument("--font")
    t.add_argument("--height", type=float, default=0.2)
    t.add_argument("--flip", action="store_true")
    a = ap.parse_args(argv)
    try:
        w, h = size(a.size)
        if a.action == "flash":
            print(flash(a.out, w, h))
        else:
            paths = title(a.out_dir, a.pieces.split("|"), w, h, a.sub.split("|") if a.sub else None,
                          a.font, a.height, a.flip)
            print(json.dumps(paths, indent=1))
    except (OverlayError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
