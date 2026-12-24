"""
rpresolve.squeeze: the anamorphic squeeze of a card's clips, recorded once by a person.

Most cameras record an anamorphic picture squeezed, with square pixels and nothing in the file
that says so; an in-camera desqueeze is for the monitor only. So the factor cannot be detected.
It is written down when the card is copied, and everything after reads it from there.

The record is JSON beside a copied card, named like offload.sh's own sidecars:

    <parent>/<CAM>-<id6>/                   the card copy
    <parent>/<CAM>-<id6>.card.json          offload.sh's sidecar: this folder is a card
    <parent>/<CAM>-<id6>.squeeze.json       {"default": 1, "clips": {"P1040114.MOV": 1.5}}

`default` covers every clip the `clips` map does not name (file names, not paths). A factor
of 1 is a spherical lens: recording it is the answer "not anamorphic", which is what clears
the question for a card. A `squeeze.json` inside any folder works the same way for footage
that is not a card copy.

The factor is what the stored picture's width is multiplied by to reach its real shape. Above
1 the squeeze is across the width, the usual case. Below 1 it is in the height: the lens was
turned 90 degrees for a vertical frame, and the number is 1 over the lens's factor to four
places (a 1.5x lens turned is 0.6667, `in_height(1.5)`). One number keeps one meaning for
every reader, and a reader that predates it refuses the value as out of range instead of
stretching the picture the wrong way. No camera tags a turned lens, so only a person records it.

When a card has a record (`<CAM>-<id6>.card.json`, see rpresolve/card.py and production/card-record.md)
the answers are read from it by clip id, with a legacy squeeze.json folded in; this module's own
reading of squeeze.json stays for footage that is not a card copy.

A Blackmagic RAW file is the exception: the camera writes its anamorphic setting into the
file (`anamorphic` = "1.5x"), so a tagged clip answers for itself and `answer` reads it when
nobody has recorded anything. An empty tag is no answer: a lens the camera was not told about
may still be anamorphic. The tag is read with ffprobe.

A lens with electronic contacts is the other thing a file can show. Such a lens gives the
camera its name and the aperture it is set to, and both land in the header; an anamorphic
lens is nearly always a manual one with no contacts, which gives neither. So where nobody
recorded anything and there is no tag, a header that names a lens and carries the aperture it
reported (FNumber above 0) answers 1, and `answer` says the lens is where that came from. A
name alone is not enough: a camera writes a placeholder for no lens, and a name a person typed
into the camera for a manual lens comes with no aperture. A BRAW header carries a lens name and
no aperture, so a BRAW clip is never answered this way. A header with no lens data answers
nothing and the clip stays an open question. The frame's shape is never read as an answer:
4:3 and open gate are shot spherical too. A person's record always wins, which is how an
anamorphic lens that does have contacts is recorded. The header is read with exiftool; with
no exiftool nothing is answered from the lens.

The last source is the owner's word, given once for the footage still to come. A header that
names the camera's model and carries an aperture of 0 is a body that records what its lens
reports and got nothing: a manual lens. Whether that lens is anamorphic the file cannot say,
but an owner whose only manual lenses are anamorphics of one factor can, in the pipeline
config (the JSON file $RP_PIPELINE_CONFIG names):

    "no_lens_squeeze": {"factor": 1.5, "from": "2027-01-01"}

With it, such a clip shot on or after that day (by the header's own clock) answers the factor,
and `answer` says "no lens". There is no default: without the setting, or for a clip shot
before the day, the clip stays an open question, since the owner may have used other manual
lenses then. It never answers a BRAW file (an empty tag on a BRAW clip with no lens is how a
turned lens looks), a recorder's file or any header with no aperture field (the recorder
writes none whatever lens was mounted), a header that does not name its camera, or one whose
typed lens name states another factor. A camera's own proxy of a clip is never answered from
its header by either rule: its original is the clip that is asked. A lens
turned 90 degrees looks the same in the header as one that is not, so it is recorded by a
person, and the record wins.
"""

import datetime
import json
import math
import os
import re
import subprocess

INSIDE = "squeeze.json"
SUFFIX = ".squeeze.json"
CARD_SUFFIX = ".card.json"
MIN_FACTOR, MAX_FACTOR = 0.4, 2.5  # below 1: in the height, down to a 2.5x lens turned
CONFIG_ENV = "RP_PIPELINE_CONFIG"
NO_LENS_KEY = "no_lens_squeeze"


class SqueezeError(ValueError):
    """A record that cannot be read or written; the message is one line."""


def factor_problem(f):
    """Why f is not a squeeze factor, or None."""
    if isinstance(f, bool) or not isinstance(f, (int, float)) or not MIN_FACTOR <= f <= MAX_FACTOR:
        return (f"a squeeze factor is a number from {MIN_FACTOR:g} to {MAX_FACTOR:g} (1 is spherical; "
                "below 1 is a squeeze in the height, 1 over the lens's factor)")
    return None


def in_height(lens):
    """The factor to record for a lens of squeeze `lens` turned 90 degrees: 1 / lens, to four
    places (1.5 gives 0.6667, the Zoom X measured against a source frame in Resolve)."""
    return round(1 / lens, 4)


def said(f, axis="width"):
    """The factor to record for what a person said: f as it is (whole numbers as int), or
    in_height(f) when axis is 'height'. None stays None. Raises SqueezeError for an axis that
    does not fit the number."""
    if f is None:
        if axis == "height":
            raise SqueezeError("axis height says where a squeeze is: give the lens's factor too")
        return None
    if axis == "height":
        if isinstance(f, bool) or not isinstance(f, (int, float)) or not 1 < f <= MAX_FACTOR:
            raise SqueezeError(f"with axis height the factor is the lens's own, above 1 and at most {MAX_FACTOR:g}")
        return in_height(f)
    return int(f) if float(f).is_integer() else f


def said_line(f):
    """A recorded factor for a plan line: '1.5', or '0.6667 (1.5x in the height)'."""
    return f"{f:g}" if f >= 1 else f"{f:g} ({label(f)})"


def label(f):
    """A factor as a person says it: '1.5x', or '1.5x in the height' for one below 1."""
    return f"{f:g}x" if f >= 1 else f"{1 / f:.3g}x in the height"


def height_refusal(path, tool):
    """Why `tool` will not take a clip a person recorded as squeezed in the height, or None.
    For the readers that set one zoom for both axes: they name the clip and the way forward."""
    try:
        f = recorded(path)
    except SqueezeError as e:  # a record that cannot be read is not a pass
        return str(e)
    if f is None or f >= 1:
        return None
    return (f"{os.path.basename(path)} is recorded as squeezed {label(f)} (factor {f:g}): {tool} "
            "sets one zoom for both axes and does not carry a squeeze in the height yet. Build "
            "the manifest at the shape wanted with assemble_timeline, which sets Zoom X on the item")


def _ancestors(path):
    d = os.path.dirname(os.path.abspath(path))
    while True:
        yield d
        up = os.path.dirname(d)
        if up == d:
            return
        d = up


def card_root(path):
    """The card copy a media file sits in (the nearest folder with an offload.sh
    `<folder>.card.json` beside it), or None."""
    for d in _ancestors(path):
        if os.path.isfile(d + CARD_SUFFIX):
            return d
    return None


def record_path(path):
    """The nearest record that covers a media file, or None: `<folder>.squeeze.json`
    beside a folder, or `squeeze.json` inside one, the closest folder first."""
    for d in _ancestors(path):
        for p in (d + SUFFIX, os.path.join(d, INSIDE)):
            if os.path.isfile(p):
                return p
    return None


def load(record):
    """The record at a path, checked: {"default": f or None, "clips": {name: f}}."""
    try:
        with open(record, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as e:
        raise SqueezeError(f"{record}: cannot read the squeeze record ({e})")
    if not isinstance(doc, dict) or not isinstance(doc.get("clips", {}), dict):
        raise SqueezeError(f"{record}: a squeeze record is {{default, clips}}")
    out = {"default": doc.get("default"), "clips": dict(doc.get("clips") or {})}
    for who, f in [("default", out["default"])] + sorted(out["clips"].items()):
        if not (who == "default" and f is None) and factor_problem(f):
            raise SqueezeError(f"{record}: {who}: {factor_problem(f)}")
    return out


def factor(path):
    """The recorded squeeze of a media file: a float (1.0 is spherical), or None when
    no record covers it."""
    record = record_path(path)
    if not record:
        return None
    doc = load(record)
    f = doc["clips"].get(os.path.basename(path), doc["default"])
    return None if f is None else float(f)


def file_tag(path, ffprobe="ffprobe"):
    """The squeeze a Blackmagic RAW file states for itself, or None (not BRAW, no tag,
    an empty tag, or ffprobe could not read it)."""
    if not path.lower().endswith(".braw"):
        return None
    try:
        out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format_tags:stream_tags",
                              "-of", "json", path], capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out)
        tags = [(data.get("format") or {}).get("tags") or {}] + [s.get("tags") or {} for s in data.get("streams") or []]
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None
    for t in tags:  # any key naming it, any case, on the format or a stream: a body may write it its own way
        for k, v in t.items():
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*x?\s*", str(v), re.I) if "anamorphic" in k.lower() else None
            if m and float(m.group(1)) >= 1 and not factor_problem(float(m.group(1))):
                return float(m.group(1))
    return None


def headers(paths):
    """{path: exiftool's dict} for the files it could read, in one run; {} with no exiftool."""
    from . import detect  # lazy: only the lens rule needs it
    paths = [p for p in paths if os.path.isfile(p)]
    try:
        return detect.run_exiftool(paths) if paths else {}
    except detect.ToolMissing:
        return {}


# A lens name that is no proof of a spherical lens: it says anamorphic, or carries a factor (1.33x).
_NOT_SPHERICAL = re.compile(r"anamorph|\d\s*x\b", re.I)


def _stops(exif):
    """Every FNumber a header carries, as floats; [] when it has none or one cannot be read."""
    try:
        return [float(v) for k, v in (exif or {}).items() if k.rsplit(":", 1)[-1] == "FNumber"]
    except (TypeError, ValueError):
        return []


def lens_answer(path, exif=None):
    """1.0 when the file's header shows a lens with electronic contacts (it names the lens and
    every FNumber it carries is a number above 0: see the module text), else None. exif: the
    file's exiftool dict when the caller has read it already ({} for a file it could not read)."""
    from . import shoot_table  # lazy: it imports this module
    if exif is None:
        exif = headers([path]).get(path)
    name = shoot_table.lens(exif)
    stops = _stops(exif)
    reported = bool(stops) and all(0 < v < math.inf for v in stops)  # exiftool prints x/0 as inf
    if path.lower().endswith(".braw"):  # a BRAW file speaks through its own tag
        return None
    return 1.0 if name and reported and not _NOT_SPHERICAL.search(name) else None


def no_lens_setting():
    """(factor, first day) of the owner's no_lens_squeeze setting, or None when the pipeline
    config (the JSON file $RP_PIPELINE_CONFIG names) is not there or does not hold it. Raises
    SqueezeError for a setting that is there and cannot be used."""
    path = os.environ.get(CONFIG_ENV, "").strip()
    try:
        with open(path, encoding="utf-8") as fh:
            v = json.load(fh).get(NO_LENS_KEY)
    except (OSError, ValueError, AttributeError):
        return None  # no config; one that cannot be read is project.load_config's to refuse
    if v is None:
        return None
    try:
        f, day = v["factor"], datetime.date.fromisoformat(v["from"])
        if factor_problem(f) or f <= 1:  # below 1 is a turned lens: a person's answer
            raise ValueError(f)
    except (TypeError, KeyError, ValueError):
        raise SqueezeError(f"{path}: {NO_LENS_KEY} is {{\"factor\": the lens's factor, above 1 and at most "
                           f"{MAX_FACTOR:g}, \"from\": \"YYYY-MM-DD\"}}")
    return float(f), day


def no_lens_answer(path, exif):
    """The owner's factor for a clip whose header shows a camera body that got no aperture from
    its lens (it names its model and every FNumber it carries is 0), shot on or after the
    setting's first day by the header's own clock; else None. Never a BRAW file. See the module
    text. A setting that cannot be used answers nothing; open_lines and `squeeze show` say why."""
    from . import shoot_table  # lazy: it imports this module
    stops = _stops(exif)
    if path.lower().endswith(".braw") or not stops or any(stops) or not shoot_table._exif(exif, "Model"):
        return None
    try:
        setting = no_lens_setting()
    except SqueezeError:
        return None
    shot = shoot_table.parse_start(shoot_table._exif(exif, *shoot_table._START_TAGS))
    if not (setting and shot and shot.date() >= setting[1]):
        return None
    # a name typed into the camera that states another factor is a lens the setting does not cover
    said = re.search(r"(\d+(?:\.\d+)?)\s*x\b", shoot_table.lens(exif) or "", re.I)
    return None if said and float(said.group(1)) != setting[0] else setting[0]


def from_file(path, ffprobe="ffprobe", exif=None):
    """(factor, where) a media file gives for itself: a BRAW file's tag ("file tag"), else a
    lens with contacts ("lens", always 1.0), else the owner's setting for a header with no
    lens ("no lens"), else (None, None)."""
    f = file_tag(path, ffprobe)
    if f is not None:
        return f, "file tag"
    if exif is None:
        exif = headers([path]).get(path) or {}
    if lens_answer(path, exif) is not None:
        return 1.0, "lens"
    f = no_lens_answer(path, exif)
    return (f, "no lens") if f is not None else (None, None)


def record_factor(path):
    """The squeeze the card record gives a clip of a copied card (answers.squeeze by clip id,
    a legacy squeeze.json folded in; a clip's in-card proxy takes its original's answer), or
    None: no record, or no answer."""
    root = card_root(path)
    if not root:
        return None
    from . import card  # lazy: card imports this module
    c = card.loaded(root)
    sq = c["answers"].get("squeeze") or {}
    clip, _ = card.clip_for(c, path)
    f = (sq.get("clips") or {}).get(clip["clip_id"], sq.get("default")) if clip else sq.get("default")
    if f is not None and factor_problem(f):
        raise SqueezeError(f"{root}: {factor_problem(f)}")
    return None if f is None else float(f)


def recorded(path):
    """The factor a person recorded for a media file (the card record, else a squeeze.json
    beside or above the file), or None."""
    f = record_factor(path)
    return factor(path) if f is None else f


def answer(path, ffprobe="ffprobe", exif=None):
    """(factor, where) for a media file: a person's record first ("record": the card record,
    else a squeeze.json beside or above the file), else the file's own tag ("file tag"), else
    a lens with contacts in its header ("lens": 1.0), else the owner's setting for a header with
    no lens ("no lens"), else (None, None). exif as in lens_answer."""
    f = recorded(path)
    if f is not None:
        return f, "record"
    if card_root(path) and not asks_about(path):  # an in-card proxy: its original is asked, not its header
        return None, None
    return from_file(path, ffprobe, exif)


def asks_about(path):
    """True for a clip of a copied card the squeeze question is asked about: not loose
    footage, and not an in-card camera proxy (its original is asked)."""
    root = card_root(path)
    if root is None:
        return False
    from . import card
    return not card.clip_for(card.loaded(root), path)[1]


def unanswered(path, ffprobe="ffprobe"):
    """True for a clip of a copied card with no answer, recorded or in the file: the
    question "is this anamorphic?" is still open for it."""
    return asks_about(path) and answer(path, ffprobe)[0] is None


def open_lines(paths, ffprobe="ffprobe"):
    """One line per copied card that has a clip among `paths` with no squeeze answer: the
    card, its open clips and the call that answers them. A tool that places or sizes a clip
    puts these at the top of its plan. A record that cannot be read is a line too."""
    cards, lines, bare = {}, [], []
    for p in sorted(set(paths)):
        try:
            if asks_about(p) and recorded(p) is None:
                bare.append(p)
        except SqueezeError as e:
            lines.append(str(e))
    exif = headers(bare)  # one exiftool run for all of them
    for p in bare:
        if from_file(p, ffprobe, exif.get(p, {}))[0] is None:
            cards.setdefault(card_root(p), []).append(os.path.basename(p))
    for root, names in sorted(cards.items()):
        lines.append(f"squeeze unknown for {len(names)} clip(s) of the card {root} ("
                     + ", ".join(names[:4]) + (" ..." if len(names) > 4 else "")
                     + "): no record, no file tag, no lens with contacts and no setting that covers it, "
                     "so the picture is used as "
                     f"stored. Answer it with card_set (path {root}, squeeze 1 for a spherical "
                     "lens or the lens's factor, clips to name part of the card)")
    if cards:
        try:
            no_lens_setting()
        except SqueezeError as e:  # a setting that cannot be used may be why they are open
            lines.append(str(e))
    return list(dict.fromkeys(lines))


def picture_aspect(path, ffprobe="ffprobe"):
    """Width over height of the picture ffmpeg decodes from a file (its frame cropping
    applied), or None when ffprobe cannot say."""
    try:
        out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height:stream_side_data=crop_top,crop_bottom,crop_left,crop_right",
                              "-of", "json", path], capture_output=True, text=True, timeout=60).stdout
        st = json.loads(out)["streams"][0]
        crop = next((d for d in st.get("side_data_list") or [] if "crop_top" in d), {})
        w = int(st["width"]) - int(crop.get("crop_left", 0)) - int(crop.get("crop_right", 0))
        h = int(st["height"]) - int(crop.get("crop_top", 0)) - int(crop.get("crop_bottom", 0))
        return w / h if w > 0 and h > 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        return None


def remaining(f, source_aspect, drawn_aspect, slack=0.03):
    """The stretch still owed to the file that is drawn (a proxy) for a source squeezed f:
    a proxy made desqueezed already has the real shape, so nothing is owed. None when no
    stretch is needed. f below 1 (a squeeze in the height) is the same arithmetic."""
    if not f or f == 1:
        return None
    if source_aspect and drawn_aspect:
        f = f * source_aspect / drawn_aspect
    return None if abs(f - 1) <= slack else f


def write(folder, default=None, clips=None):
    """Write `<folder>.squeeze.json` beside a folder, merged over what is there (a new
    default replaces the old; named clips are added or replaced). Returns its path."""
    folder = os.path.abspath(folder).rstrip(os.sep)
    if not os.path.isdir(folder):
        raise SqueezeError(f"{folder}: not a folder")
    record = folder + SUFFIX
    doc = load(record) if os.path.isfile(record) else {"default": None, "clips": {}}
    for who, f in ([("default", default)] if default is not None else []) + sorted((clips or {}).items()):
        if factor_problem(f):
            raise SqueezeError(f"{who}: {factor_problem(f)}")
    if default is not None:
        doc["default"] = default
    doc["clips"].update(clips or {})
    with open(record, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return record
