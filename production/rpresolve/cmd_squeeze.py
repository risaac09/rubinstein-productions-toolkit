"""
squeeze: record and read the anamorphic squeeze of a card's clips.

A camera records an anamorphic picture squeezed and usually writes nothing that says so, so a
person answers once per card and the answer is kept beside the card copy
(`<CAM>-<id6>.squeeze.json`, see rpresolve/squeeze.py). shoot-table shows it, and the draft
farm desqueezes by it and refuses a card with no answer.

    squeeze show PATH...                       one line per clip: factor, where it came from, lens
    squeeze set FOLDER --factor 1              the whole card is spherical
    squeeze set FOLDER --factor 1.5            the whole card is 1.5x anamorphic
    squeeze set FOLDER --factor 0.6667 --clip A001.braw
                                               that clip's squeeze is in the height: a 1.5x lens
                                               turned 90 degrees, recorded as 1 / 1.5
    squeeze set FOLDER --factor 1.5 --manual-lens
                                               clips with no lens with contacts are 1.5x, the rest spherical
    squeeze set FOLDER --factor 1.5 --clip P1040114.MOV --clip P1040115.MOV

A clip whose header shows a lens with electronic contacts (its name and the aperture it
reported) answers 1 for itself (source `lens`): such a lens is spherical unless a person
records otherwise. Any other clip was shot on a lens with no contacts, which is how most
anamorphic lenses mount; that is a hint, never proof, so it stays unanswered and a person
decides, unless the owner's pipeline config says every manual lens used since a day is an
anamorphic of one factor (`"no_lens_squeeze": {"factor": 1.5, "from": "YYYY-MM-DD"}` in the
file $RP_PIPELINE_CONFIG names). A clip shot on or after that day by a camera that recorded an
aperture of 0 then answers that factor (source `no lens`); `show` prints the setting it read.
`--manual-lens` uses the lens test. Exit status of show: 0 when every clip is answered,
2 when a clip of a copied card is not.

A card with a record (`card.json` beside it, see `card`) keeps the answer in the record, by clip
id; `set` is then a dry run until --apply. A folder with no record gets `<folder>.squeeze.json`
as before. `show` reads the record, then that file, then a BRAW file's own tag, then the lens,
then that setting.
"""

import os
import sys

from rpresolve import card as rpcard
from rpresolve import cli
from rpresolve import detect as rpdetect
from rpresolve import shoot_table as rpshoot
from rpresolve import squeeze as rpsqueeze

NAME = "squeeze"
HELP = "Offline: record or read the anamorphic squeeze of a card's clips"


def add_arguments(p):
    p.add_argument("action", choices=("show", "set"))
    p.add_argument("paths", nargs="+", help="show: media files or folders; set: one folder (the card copy)")
    p.add_argument("--factor", type=float, help="set: the squeeze factor; 1 is spherical")
    p.add_argument("--clip", action="append", metavar="NAME",
                   help="set: only this clip, by file name (repeatable)")
    p.add_argument("--apply", action="store_true",
                   help="set: write the card's record (a card with a record is a dry run without it)")
    p.add_argument("--manual-lens", action="store_true",
                   help="set: the factor goes to clips that show no lens with contacts, 1 to the rest")


lens = rpshoot.lens


def rows(files, exif):
    """[{file, factor, source, lens}] for media files. source: record, file tag (a BRAW
    file's own), lens (one with contacts: 1), no lens (the owner's no_lens_squeeze setting for
    a header with no lens), unanswered (a card clip with no answer) or
    none (not on a card)."""
    out = []
    for f in files:
        fac, where = rpsqueeze.answer(f, exif=exif.get(f, {}))
        source = where or ("unanswered" if rpsqueeze.asks_about(f) else "none")
        out.append({"file": f, "factor": fac, "source": source, "lens": lens(exif.get(f))})
    return out


def _exif_for(files):
    return rpdetect.run_exiftool(files) if files else {}


def show(paths):
    files, missing = rpdetect.collect_files(paths)
    for m in missing:
        print(f"  [skip] Not found: {m}", file=sys.stderr)
    if not files:
        print("ERROR: no video files found", file=sys.stderr)
        return 1
    table = rows(files, _exif_for(files))
    for r in table:
        fac = "?" if r["factor"] is None else f"{r['factor']:g}"  # below 1: squeezed in the height
        print(f"{fac:>6}  {r['source']:<10}  {r['lens'] or '(no lens data)':<34}  {r['file']}")
    open_ = [r for r in table if r["source"] == "unanswered"]
    setting = rpsqueeze.no_lens_setting()  # a setting that cannot be used is an error here
    print(f"squeeze: {len(table)} clip(s), {len(open_)} unanswered"
          + (" (no lens with contacts in the header, so a person says what it was)" if open_ else "")
          + (f"; no_lens_squeeze {setting[0]:g} from {setting[1]}" if setting else "; no_lens_squeeze not set"),
          file=sys.stderr)
    return 2 if open_ else 0


def _sound_record(folder):
    """True when a card.json beside the folder is a sound record; an unsound one is said, and
    `set` falls back to squeeze.json (card check says what is wrong with the record)."""
    if not os.path.isfile(os.path.abspath(folder).rstrip(os.sep) + rpcard.RECORD):
        return False
    problems = rpcard.load(folder)["problems"]
    if problems:
        print(f"  [note] the card record is not sound ({problems[0]}); writing squeeze.json instead",
              file=sys.stderr)
    return not problems


def set_(folder, factor, clips, manual_lens, apply=False):
    if factor is None:
        print("ERROR: set wants --factor (1 is spherical)", file=sys.stderr)
        return 1
    factor = int(factor) if float(factor).is_integer() else factor
    has_record = _sound_record(folder)
    files, _ = rpdetect.collect_files([folder]) if (clips or manual_lens) else ([], [])
    here = {os.path.basename(f) for f in files}
    named = {os.path.basename(c): factor for c in clips or []}
    strangers = sorted(set(named) - here)
    if strangers:  # a mistyped name would be recorded and the real clip left open
        print(f"ERROR: no such clip in {folder}: {', '.join(strangers)}", file=sys.stderr)
        return 1
    default = None if (named or manual_lens) else factor
    if manual_lens:
        exif = _exif_for(files)
        unread = sorted(os.path.basename(f) for f in files if f not in exif)
        if unread:  # an unread clip has no lens data either: do not answer for it
            print(f"  [skip] metadata not read, left open: {', '.join(unread)}", file=sys.stderr)
        # the same test as the lens rule: a placeholder or a typed name is no lens with contacts
        named.update({os.path.basename(f): factor for f in files
                      if f in exif and rpsqueeze.lens_answer(f, exif[f]) is None})
        if not named:
            print("ERROR: every clip read in the folder shows a lens with contacts; nothing to mark", file=sys.stderr)
            return 1
        own = os.path.abspath(folder).rstrip(os.sep) + rpsqueeze.SUFFIX
        said = (rpcard.load(folder)["answers"].get("squeeze") or {}).get("default") if has_record \
            else (rpsqueeze.load(own)["default"] if os.path.isfile(own) else None)
        if said is None:
            default = 1  # the rest name their lens: spherical, unless this card's record says otherwise
    if has_record:  # the card's record is the one place the answer lives
        card = rpcard.load(folder)
        rec = rpcard.plan_set(card, default=default, clips=named)
        print(("" if apply else "would: ") + f"replace {card['root'] + rpcard.RECORD}: squeeze default "
              f"{rec['answers']['squeeze']['default']}, {len(rec['answers']['squeeze']['clips'])} clip(s) named")
        if not apply:
            print("dry run: nothing written; pass --apply")
        else:
            rpcard.write_record(card["root"], rec)
        return 0
    record = rpsqueeze.write(folder, default=default, clips=named)
    doc = rpsqueeze.load(record)
    print(f"Wrote {record}: default {doc['default']}, {len(doc['clips'])} clip(s) named")
    return 0


def run(args):
    """Never connects to Resolve. Exit status: 0 done, 2 when show finds an unanswered
    card clip, 1 on a usage error or a missing tool."""
    try:
        if args.action == "show":
            return show(args.paths)
        if len(args.paths) != 1:
            print("ERROR: set takes one folder", file=sys.stderr)
            return 1
        return set_(args.paths[0], args.factor, args.clip, args.manual_lens, args.apply)
    except (rpsqueeze.SqueezeError, rpcard.CardError, rpdetect.ToolMissing) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    cli.script(__name__)
