"""~/.venvs/rp-tools/bin/python -m lutlab <command> ...   (run from production/)

  decompose <lut.cube> --in SPACE --out-space r709|srgb [--out DIR] [--name NAME] [--overwrite]
        fit the look model to a LUT: params.json, <name>.residual.cube, report.md, plots
  build <params.json> [--delta LOOK.json] [--cube OUT.cube] [--size 65|33|N] [--in SPACE|--camera C]
        [--no-residual] [--hald OUT.png] [--hald-level L] [--overwrite]
        rebuild a LUT and/or a Hald CLUT from parameters, optionally with a look delta on top
  looks <base params.json> [--deltas DIR|FILE ...] --camera pyxis,s5ii,rcm [--size 65|33|N] [--monitor] [--out DIR]
        bake every look delta on the base for every camera: "<look> [<Camera>].cube"; rcm is DaVinci
        Intermediate in and out, for a node in a Resolve Color Managed project; --monitor also writes
        a 33-point 0..1 copy per camera look as <CC><LLLL>.cube (8 characters at most), never for rcm
  port <lut> --from SPACE (--to SPACE | --camera C) [--size 65|33] [--ev 0] [--monitor] [--out DIR]
        re-address a LUT made for one log to another (exact; no model)
  diff <a> <b> --in SPACE [--out-space r709]
        Delta E 2000 between two LUTs on natural colours, overall and by hue
  apply <lut ...> --frame F [--frame F ...] [--width 960] [--out DIR]
  apply <lut> --video IN.mov [--out DIR]
        preview: graded stills and a contact sheet, or an H.264 clip via ffmpeg
  verify-render SOURCE RENDER LUT --t SECONDS [--render-t S] [--out-space r709] [--render-in SPACE] [--margin 0.10]
        Delta E 2000 between a Resolve render and the source frame run through the LUT
  frames CLIP --t S [--t S ...] [--width 1280] [--rotate 0|90|180|270] [--out DIR]
        stills from a clip as 16-bit PNGs, read the way verify-render reads it: inputs for apply
        (.braw clips decode as Film Gen 5 through lutlab/braw/braw2ppm)
  library [--scan] [--list] [--space S] [--dupes] [--out DIR]
        registry of the LUTs in Resolve's LUT folders: input-space guess, copies
  cst --from vlog|bmdfilm5|logc3|logc4|di|lin709 --to di|r709|srgb [--size 65|33] [--out DIR] [--overwrite]
        a colour space transform as <from>-to-<to>-<N>.cube: no tone or gamut mapping, numpy only
  lutstats check LUT --from SPACE --to SPACE [--interp tetrahedral|trilinear]
  lutstats roundtrip --from SPACE --to SPACE [--size 65|33] [--interp tetrahedral|trilinear]
        Delta E 2000 (mean, p99, max) of a LUT against the exact transform, or there and back through two
  pack --camera s5ii,gh7,rcm [--base PARAMS.json [--looks DIR|FILE ...]] [--size 33|65] [--date YYYYMMDD] [--out DIR]
        rp-luts-<date>.zip for Resolve (iPad too): cst/, looks/ (with --base), check/cast-magenta.cube,
        README.txt, SHA256SUMS; numpy only without --base
  fit-pairs --raw A.RW2 --jpg A.JPG [--raw B.RW2 --jpg B.JPG ...] [--out DIR] [--name NAME]
  fit-pairs --src log.tif --dst graded.tif --in SPACE --out-space r709 [--out DIR] [--name NAME]
        fit the same model from image pairs (RAW + camera JPEG, or source + graded frame)
  balance SHOT [SHOT ...] (--camera C | --space S) [--frames 8] [--neutral-box X0 Y0 X1 Y1] [--face X Y W H]
        [--wb-from SHOT|FILE.json:SHOT] [--target-lab L a b | --targets FILE.json] [--hero SHOT] [--out DIR] [--name NAME]
        per-shot exposure and white balance for video (a clip or a folder of frames): the cheek's L* and a neutral's
        a*, b* onto the target, skin hue left alone; balance.json (rows and a set table), balance.md, and per shot
        NAME.cc (ASC CDL in the camera's code values) and NAME.cube
  curve SHOT [SHOT ...] --in SPACE [--work di] [--frames 5] [--cap 1.6] [--mode rgb|luma] [--size 33|65] [--out DIR] [--name NAME]
        one guarded S-curve per shot in the working space, pivot at the shot's median: curve.json, curve.md and,
        for each shot that takes a curve, NAME.curve.cube and five control points for a hand-drawn curve
  shot-match --ref REF --src SRC [--space srgb] [--min-corr 0.8] [--size 65|33] [--out DIR] [--name NAME] [--overwrite]
  transfer --ref REF --src SRC [--space srgb] [--stages reinhard,mkl,ot] [--size 65|33] [--out DIR] [--name NAME] [--overwrite]
        match SRC to REF, two frames of the same content: NAME.cc (ASC CDL), NAME.cube (CDL + 17-point residual),
        NAME-residual.cube, NAME.report.md with Delta E 2000 before and after. A pair that is not the same content is refused

Spaces: vlog, bmdfilm5, logc3, logc4, di, r709, srgb, lin709. Cameras: s5ii (vlog),
gh7 (vlog), pyxis (bmdfilm5). LUT inputs read .cube and Resolve .dat. Output goes to --out or
$LUTLAB_OUT/<name>; never inside a git work tree or an iCloud folder.
"""

import argparse
import json
import re
import sys
from pathlib import Path

# pipeline pulls in scipy and Pillow: imported where used, so cst, lutstats and pack run on numpy alone
from . import balance, cst, curve, guard, lutstats, pack, spaces

LOOKS_DIR = Path(__file__).resolve().parent.parent / "lutlab-looks"


def _in_space(ap, a):
    if getattr(a, "camera", None):
        if a.in_space:
            ap.error("give --in or --camera, not both")
        return spaces.target(a.camera)[0]
    return a.in_space


def main(argv=None):
    ap = argparse.ArgumentParser(prog="lutlab", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("decompose")
    p.add_argument("lut")
    p.add_argument("--in", dest="in_space", required=True)
    p.add_argument("--out-space", default="r709")
    p.add_argument("--out")
    p.add_argument("--name")
    p.add_argument("--overwrite", action="store_true", help="replace an existing params.json (and its hand edits)")
    p = sub.add_parser("build")
    p.add_argument("params")
    p.add_argument("--delta")
    p.add_argument("--cube")
    p.add_argument("--size", type=int, default=cst.DEFAULT_SIZE)
    p.add_argument("--in", dest="in_space")
    p.add_argument("--camera")
    p.add_argument("--out-encoding", help="re-encode the finished picture into this space's code values (e.g. di)")
    p.add_argument("--no-residual", action="store_true")
    p.add_argument("--hald")
    p.add_argument("--hald-level", type=int, default=8)
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("fit-pairs")
    p.add_argument("--raw", action="append", default=[])
    p.add_argument("--jpg", action="append", default=[])
    p.add_argument("--src", action="append", default=[])
    p.add_argument("--dst", action="append", default=[])
    p.add_argument("--in", dest="in_space")
    p.add_argument("--out-space", default="srgb")
    p.add_argument("--out")
    p.add_argument("--name", default="pairs")
    p = sub.add_parser("shot-match")
    p.add_argument("--ref", required=True)
    p.add_argument("--src", required=True)
    p.add_argument("--space", default="srgb")
    p.add_argument("--min-corr", type=float, default=0.8)
    p.add_argument("--size", type=int, default=cst.DEFAULT_SIZE)
    p.add_argument("--out")
    p.add_argument("--name", default="shot-match")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("transfer")
    p.add_argument("--ref", required=True)
    p.add_argument("--src", required=True)
    p.add_argument("--space", default="srgb")
    p.add_argument("--stages", default="reinhard,mkl,ot")
    p.add_argument("--size", type=int, default=cst.DEFAULT_SIZE)
    p.add_argument("--out")
    p.add_argument("--name", default="transfer")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("looks")
    p.add_argument("base")
    p.add_argument("--deltas", nargs="+", default=[str(LOOKS_DIR)])
    p.add_argument("--camera", default="pyxis,s5ii")
    p.add_argument("--size", type=int, default=cst.DEFAULT_SIZE)
    p.add_argument("--monitor", action="store_true",
                   help="also write a 33-point copy clipped to 0..1 per camera look, named for an 8-character card limit (not rcm)")
    p.add_argument("--out")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("port")
    p.add_argument("lut")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst")
    p.add_argument("--camera")
    p.add_argument("--size", type=int, default=cst.DEFAULT_SIZE)
    p.add_argument("--ev", type=float, default=0.0, help="exposure offset in stops applied before the LUT")
    p.add_argument("--out-encoding", help="re-encode the LUT's finished picture into this space's code values (--to rcm sets di)")
    p.add_argument("--lut-out", default="r709", help="the space the LUT's own output is in (default r709)")
    p.add_argument("--monitor", action="store_true", help="also write a 33-point copy clipped to 0..1 for in-camera use")
    p.add_argument("--name")
    p.add_argument("--out")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("diff")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--in", dest="in_space", required=True)
    p.add_argument("--out-space", default="r709")
    p = sub.add_parser("apply")
    p.add_argument("luts", nargs="+")
    p.add_argument("--frame", action="append", default=[])
    p.add_argument("--video")
    p.add_argument("--width", type=int, default=960)
    p.add_argument("--out")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("verify-render")
    p.add_argument("source")
    p.add_argument("render")
    p.add_argument("lut")
    p.add_argument("--t", type=float, required=True, help="seconds into the source")
    p.add_argument("--render-t", type=float, help="seconds into the render (default: same as --t)")
    p.add_argument("--out-space", default="r709")
    p.add_argument("--render-in", help="space the render's code values are in, if not --out-space (e.g. di)")
    p.add_argument("--margin", type=float, default=0.10, help="fraction of the picture trimmed on every side")
    p = sub.add_parser("frames")
    p.add_argument("clip")
    p.add_argument("--t", type=float, action="append", required=True, help="seconds into the clip")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--rotate", type=int, default=0, choices=(0, 90, 180, 270), help="clockwise, for a clip ffmpeg did not rotate")
    p.add_argument("--out")
    p.add_argument("--overwrite", action="store_true")
    p = sub.add_parser("library")
    p.add_argument("--scan", action="store_true", help="rescan Resolve's LUT folders (default when no registry yet)")
    p.add_argument("--list", action="store_true")
    p.add_argument("--space")
    p.add_argument("--dupes", action="store_true")
    p.add_argument("--out")
    cst.add_arguments(sub.add_parser("cst", help="colour space transform LUT"))
    lutstats.add_arguments(sub.add_parser("lutstats", help="Delta E 2000 of a LUT or a round trip"))
    pack.add_arguments(sub.add_parser("pack", help="zip of LUTs for Resolve, iPad too"))
    balance.add_arguments(sub.add_parser("balance", help="per-shot exposure and white balance, a CDL out"))
    curve.add_arguments(sub.add_parser("curve", help="one guarded S-curve per shot: control points and a cube"))
    a = ap.parse_args(argv)
    name = a.name if a.cmd in ("port", "decompose", "shot-match", "transfer") else None   # these name files out/NAME...
    if name and any(c in name for c in "\r\n\0"):   # a line break would write a second header line into the .cube
        ap.error(f"--name {name!r} holds a line break or NUL")
    if name and (Path(name).name != name or name in (".", "..")):   # a path there would leave the checked --out
        ap.error(f"--name {name!r} is a file name, not a path")

    if a.cmd == "balance":
        return balance.run(a, ap)
    if a.cmd in ("cst", "curve", "lutstats", "pack"):
        return {"cst": cst, "curve": curve, "lutstats": lutstats, "pack": pack}[a.cmd].run(a)
    if a.cmd in ("decompose", "build", "looks"):
        from . import pipeline
    if a.cmd == "decompose":
        name = a.name or Path(a.lut).stem
        out = guard.out_dir(a.out, name)
        p = pipeline.decompose(a.lut, a.in_space, a.out_space, out, name, a.overwrite)
        fe = p["fit_error"]["natural colours"]
        print(f"{out}/report.md  dE2000 median tone {fe['tone']['median']} -> full {fe['full']['median']} "
              f"(p95 {fe['full']['p95']}); rebuild max |d| {p['source']['rebuild_max_abs_error']:.2e}")
    elif a.cmd == "build":
        if not (a.cube or a.hald):
            ap.error("build needs --cube and/or --hald")
        for f in (a.cube, a.hald):
            if f:
                guard.check_out_dir(Path(f).expanduser().resolve().parent)
        for f in pipeline.build(a.params, a.cube, a.size, _in_space(ap, a), not a.no_residual, a.hald, a.hald_level,
                                a.overwrite, a.delta, a.out_encoding or (spaces.target(a.camera)[2] if a.camera else None)):
            print(f)
    elif a.cmd == "looks":
        out = guard.out_dir(a.out, "looks")
        deltas = []
        for d in a.deltas:
            deltas += sorted(str(x) for x in Path(d).glob("*.json")) if Path(d).is_dir() else [d]
        cams = [c.strip() for c in a.camera.split(",") if c.strip()]
        if a.monitor and "rcm" in [c.lower() for c in cams]:
            if all(c.lower() == "rcm" for c in cams):
                ap.error("--monitor is for cameras; rcm is for a Resolve node and no camera loads it")
            print("--monitor skips rcm: that set is for a Resolve node, not a camera", file=sys.stderr)
        for f in pipeline.looks(a.base, deltas, cams, out, a.size, a.overwrite, monitor=a.monitor):
            print(f)
    elif a.cmd == "port":
        from . import cube, port
        if bool(a.dst) == bool(a.camera):
            ap.error("give --to SPACE or --camera NAME")
        src = spaces.check_space(a.src)
        enc = a.out_encoding
        if a.dst and a.dst.lower() == "rcm":
            _, label, enc = spaces.RCM
            dst = "di"
        else:
            dst, label = (spaces.camera(a.camera) if a.camera else (spaces.check_space(a.dst), a.dst))
            if enc:
                label += f" out {enc}"
        if enc:
            spaces.check_space(enc)
            spaces.check_space(a.lut_out)
            if a.monitor:
                ap.error("--monitor is for cameras; rcm is for a Resolve node and no camera loads it")
        lut = cube.read_cube(a.lut)
        # keep a Finder copy's suffix ("Look.CUBE 2" -> "Look 2") so it never collides with "Look.CUBE"
        name = a.name or re.sub(r"\.(cube|dat)( \d+)?$", r"\2", Path(a.lut).name, flags=re.I)
        out = guard.out_dir(a.out, "ported")
        table, share = port.port_table(lut, src, dst, a.size, a.ev)
        if enc:
            table = port.reencode(table, a.lut_out, enc)
        path = out / f"{name} [{label}].cube"
        print(cube.write_cube(str(path), table, f"{name} [{label}] from {src}", overwrite=a.overwrite))
        if enc:
            print(f"output encoding: {enc} (LUT output read as {a.lut_out})")
        if a.monitor:
            mt = port.monitor_copy(table, a.size, lambda n: port.port_table(lut, src, dst, n, a.ev)[0])
            print(cube.write_cube(str(out / f"{name} [{label} monitor].cube"), mt,
                                  f"{name} [{label} monitor]", overwrite=a.overwrite))
        print(f"natural colours outside the source LUT's domain (clamped): {share:.1%}")
    elif a.cmd == "diff":
        from . import cube, port
        r = port.diff(cube.read_cube(a.a), cube.read_cube(a.b), spaces.check_space(a.in_space), a.out_space)
        print(json.dumps(r, indent=1))
    elif a.cmd == "apply":
        from . import apply
        out = guard.out_dir(a.out, "preview")
        if a.video:
            if len(a.luts) != 1:
                ap.error("--video takes one LUT")
            dst = out / f"{Path(a.video).stem} - {Path(a.luts[0]).stem}.mp4"
            files = apply.video(a.luts[0], a.video, str(dst), a.overwrite)
        elif a.frame:
            files = apply.stills(a.luts, a.frame, out, a.width, a.overwrite)
        else:
            ap.error("give --frame F (one or more) or --video V")
        for f in files:
            print(f)
    elif a.cmd == "verify-render":
        from . import verify
        print(json.dumps(verify.verify(a.source, a.render, a.lut, a.t, a.render_t, a.out_space, a.margin,
                                    render_in=a.render_in), indent=1))
    elif a.cmd == "frames":
        from . import verify
        for f in verify.grab(a.clip, a.t, guard.out_dir(a.out, "frames"), a.width, a.rotate, a.overwrite):
            print(f)
    elif a.cmd == "library":
        from . import library
        out = guard.out_dir(a.out, "library")
        reg = Path(out) / "registry.json"
        if a.scan or not reg.exists():
            skipped = []
            entries = library.scan(overrides=library.load_overrides(out), problems=skipped)
            for path, why in skipped:
                print(f"skipped {path}: {why}", file=sys.stderr)
            print(library.write(entries, out), f"({len(entries)} LUTs)")
        else:
            entries = json.loads(reg.read_text())["entries"]
        if a.dupes:
            for g in library.duplicate_groups(entries):
                print("\n  ".join(["same bytes:"] + g))
        if a.list or a.space:
            rows = [e for e in entries if not a.space or (e["space"] or e["guess"]) == a.space]
            for e in sorted(rows, key=lambda e: (e["guess"], e["rel"].lower())):
                cp = f"  (+{len(e['copies'])} copies)" if e["copies"] else ""
                print(f"{e['space'] or e['guess']:<14} {e['lattice']:>3}  {e['rel']}{cp}")
    elif a.cmd == "shot-match":
        from . import shotmatch
        out = guard.out_dir(a.out, a.name)
        try:
            m = shotmatch.match(a.src, a.ref, a.space, a.min_corr)
        except shotmatch.Refused as e:
            print(f"shot-match: refused: {e}", file=sys.stderr)
            return 2
        for f in shotmatch.write(m, out, a.name, a.src, a.ref, a.size, a.overwrite):
            print(f)
        e = m["errors"]
        print(f"held-out dE2000 median {e['before']['held-out']['median']} -> {e['match']['held-out']['median']} "
              f"(CDL alone {e['cdl']['held-out']['median']})")
    elif a.cmd == "transfer":
        from . import transfer
        if a.out:
            transfer.refuse_resolve(a.out)
        out = guard.out_dir(a.out, a.name)
        try:
            res = transfer.transfer(a.src, a.ref, a.space, [t for t in a.stages.split(",") if t], a.size)
        except (transfer.Refused, ValueError) as e:
            print(f"transfer: refused: {e}", file=sys.stderr)
            return 2
        try:
            written = transfer.write(res, out, a.name, a.src, a.ref, a.overwrite)
        except FileExistsError as e:
            print(f"transfer: refused: {e} already exists (--overwrite replaces it)", file=sys.stderr)
            return 2
        for f in written:
            print(f)
        first, last = res["rows"][0]["held_out"], [r for r in res["rows"] if r["applied"]][-1]["held_out"]
        print(f"held-out sliced W2 {first['sliced_w2']} -> {last['sliced_w2']} Lab units "
              f"({', '.join(r['stage'] + (' kept' if r['applied'] else ' skipped') for r in res['rows'][1:])})")
    elif a.cmd == "fit-pairs":
        from . import pairs
        out = guard.out_dir(a.out, a.name)
        if a.raw or a.jpg:
            if len(a.raw) != len(a.jpg):
                ap.error("give one --jpg for every --raw")
            p = pairs.fit_raw_jpeg(list(zip(a.raw, a.jpg)), out, a.name)
        else:
            if len(a.src) != len(a.dst) or not a.src or not a.in_space:
                ap.error("give --src/--dst pairs and --in")
            p = pairs.fit_frames(list(zip(a.src, a.dst)), a.in_space, a.out_space, out, a.name)
        fe = p["fit_error"]
        print(f"{out}/report.md  held-out dE2000 median {fe['held-out pixels']['full']['median']} "
              f"(p95 {fe['held-out pixels']['full']['p95']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
