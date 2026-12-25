"""
rpresolve.project: the chain that starts a project from a camera card, resumable.

State lives in `<work root>/<slug>/project.json`: the steps with their status, the card
folders by path, and what is still open. Every step is an existing command run as a
subprocess (`offload.sh`, `card`, `detect`, `sheets`, an indexer command from the config);
nothing is reimplemented. A step that writes does so only with apply; a dry run runs the
read-only commands and says what the rest would do. The chain stops at the first step that
needs a person and says what it needs in one line; running it again resumes.
"""

import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from . import card as rpcard
from . import paths as rppaths

HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCTION = os.path.dirname(HERE)
OFFLOAD = os.path.join(PRODUCTION, "offload.sh")
STATE = "project.json"
CONFIG_ENV = "RP_PIPELINE_CONFIG"
CONFIG_KEYS = ("landing_root", "work_root", "indexer", "offsite_remote", "sheets_root", "music_root")
# read by others (the indexer's own block, squeeze's no-lens setting); project must not refuse them
READ_ELSEWHERE = ("footage_index", "no_lens_squeeze")
SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

PER_CARD = ("identify", "index", "sheets")  # run once for every card of the project
STEPS = (("copy", "copy and verify"), ("identify", "identify camera, profile, lens"),
         ("ask", "open questions"), ("index", "index the card"),
         ("sheets", "whole-card contact sheets"), ("resolve", "Resolve project colour"),
         ("shotlist", "shot list, cut times, drafts, watch, pick"),
         ("build", "build the timeline"), ("deliver", "queue, deliver check, offsite"))

BUILD_NEXT = "project build SLUG [--piece NAME] [--manifest MANIFEST] [--name NAME] --apply"
# edit-methods.md, "The job, footage first": the command each hand step runs next.
NEXT = {
    "shotlist": "write the shot list, then: notes measure AUDIO --out notes.json; notes snap; "
                "shotlist compile LIST --cuts plan.json --out PLAN_DIR; drafts PLAN_DIR --out DIR; "
                "watch sheets DRAFT --cuts plan.json --out SHEETS",
    "build": "project answer SLUG [--piece NAME] --shape WxH --look LUT --destination KEY --name-part k=v ... "
             "--pick MANIFEST [--ledger DRAFTS] [--exclude LIST] --apply (once), then " + BUILD_NEXT,
    "deliver": "a person starts the render, then deliver_check on it, then offload.sh safe CARD REMOTE",
}
ANSWERS = (("shape", "delivery shape", "--shape WxH"), ("look", "look", "--look LUT"),
           ("destination", "destination", "--destination KEY --name-part client=X --name-part slug=Y"))


class ProjectError(ValueError):
    """A refusal; the message is one line."""


def run_cmd(cmd, cwd=None, env=None):
    """(returncode, stdout, stderr). Tests replace this module's RUN."""
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd or PRODUCTION,
                       env={**os.environ, **(env or {})})
    return r.returncode, r.stdout, r.stderr


RUN = run_cmd


def module(name, *args):
    return [sys.executable, "-m", f"rpresolve.cmd_{name}", *args]


def load_config(path=None, overrides=None):
    """The pipeline config: the file named by `path` or $RP_PIPELINE_CONFIG (none is fine),
    with command-line values over it. Returns a dict of CONFIG_KEYS (missing ones are None)."""
    path = path or os.environ.get(CONFIG_ENV)
    cfg = {}
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError) as e:
            raise ProjectError(f"{path}: cannot read the pipeline config ({e})")
        if not isinstance(cfg, dict):
            raise ProjectError(f"{path}: a pipeline config is a JSON object")
        strangers = sorted(k for k in cfg if k not in CONFIG_KEYS + READ_ELSEWHERE and not k.startswith("_"))
        if strangers:
            raise ProjectError(f"{path}: unknown key(s) {', '.join(strangers)} (known: {', '.join(CONFIG_KEYS + READ_ELSEWHERE)})")
    if path and "footage_index" in cfg:
        _check_indexer_settings(path)
    out = {k: cfg.get(k) for k in CONFIG_KEYS}
    out["_path"] = os.path.abspath(os.path.expanduser(path)) if path else None  # every child reads this same file
    out.update({k: v for k, v in (overrides or {}).items() if v})
    for k in ("landing_root", "work_root", "sheets_root", "music_root"):
        if out[k]:
            out[k] = os.path.abspath(os.path.expanduser(out[k]))
    return out


def _check_indexer_settings(path):
    """Refuse a config whose footage_index block (its settings, its roots) the indexer would refuse, before any step
    writes; the indexer would otherwise fail only after offload and detect had run."""
    try:
        from footage_index import config as fconfig, roots as froots
    except ImportError:  # shortcut: an indexer installed elsewhere checks its own block when it runs
        return
    try:
        froots.load(fconfig.load(path))
    except (OSError, ValueError) as e:
        raise ProjectError(f"{path}: footage_index: {e}")


def indexer_command(cfg):
    """(argv, env) of the configured indexer, or (None, {}). The config gives a list, a
    string, or {"argv": [...], "env": {...}}; paths may start with ~."""
    v = cfg.get("indexer")
    if not v:
        return None, {}
    env = {}
    if isinstance(v, dict):
        env, v = {k: os.path.expanduser(str(x)) for k, x in (v.get("env") or {}).items()}, v.get("argv")
    argv = v.split() if isinstance(v, str) else list(v or [])
    return ([os.path.expanduser(a) for a in argv] or None), env


# ---- the state file ----------------------------------------------------------

def state_path(cfg, slug):
    if not cfg["work_root"]:
        raise ProjectError("no work root: give --work-root or set work_root in the pipeline config")
    return os.path.join(cfg["work_root"], slug, STATE)


def review_log_path(cfg, slug):
    """The one review log of a project: <work root>/<slug>/review/events.jsonl, beside project.json."""
    if not SLUG.match(slug):
        raise ProjectError(f"{slug!r} is not a slug (lower-case words joined by hyphens)")
    return os.path.join(os.path.dirname(state_path(cfg, slug)), "review", "events.jsonl")


def new_state(slug):
    return {"schema": 1, "slug": slug, "cards": [], "open": [], "card_state": {},
            "steps": {k: {"status": "pending", "note": ""} for k, _ in STEPS}}


CARD_FIELDS = ("detect_review", "detect_corrupt", "open")


def _summarize_cards(st):
    """Keep the original flat lists readable. Two cards may have the same clip names."""
    rows = [st["card_state"].get(card, {}) for card in st["cards"]]
    for field in CARD_FIELDS:
        st[field] = [item for row in rows for item in row.get(field, [])]
    if all("open" in row for row in rows):
        st.pop("legacy_open", None)
    else:
        st["open"].extend(st.get("legacy_open", []))


def read_state(path, slug):
    if not os.path.isfile(path):
        return new_state(slug)
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        assert isinstance(st, dict) and isinstance(st.get("steps"), dict)
    except (OSError, ValueError, AssertionError):
        raise ProjectError(f"{path}: not a readable project state")
    for k, _ in STEPS:
        st["steps"].setdefault(k, {"status": "pending", "note": ""})
    if "card_state" not in st:
        # The old writer kept only the last detect run. Its results are attributable
        # for one card. With several, keep the warnings until each has been rescanned.
        st["card_state"] = {}
        if len(st["cards"]) == 1:
            st["card_state"][st["cards"][0]] = {k: st[k] for k in CARD_FIELDS if k in st}
            if st["steps"]["identify"]["status"] == "done":
                st.setdefault("card_done", {}).setdefault("identify", st["cards"][:])
        elif st["cards"]:
            st["legacy_open"] = st.get("open", [])
            for card in st["cards"]:
                st["card_state"][card] = {
                    k: [p for p in st.get(k, []) if p.startswith(card + os.sep)]
                    for k in ("detect_review", "detect_corrupt")}
            st.setdefault("card_done", {})["identify"] = []
    if isinstance(st.get("built", {}).get("timeline"), str):
        st["built"] = {"@legacy": st["built"]}  # the old writer didn't record which piece
    return st


def write_state(path, st):
    rpcard.refuse_git(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".project-", suffix=".part")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


# ---- the chain ---------------------------------------------------------------

BATCH = 10      # clips a detect run reads before a count line
HEARTBEAT = 30  # seconds between "still working" lines


def progress(msg):
    print(msg, file=sys.stderr, flush=True)


class Ticker:
    """A line to `tick` every HEARTBEAT seconds while a long command runs, with `what` and the
    seconds so far (and `count()` when it gives one)."""

    def __init__(self, tick, what, count=None, every=None):
        self.tick, self.what, self.count, self.every = tick, what, count, every or HEARTBEAT
        self.began, self.stop = time.monotonic(), threading.Event()
        self.thread = threading.Thread(target=self.beat, daemon=True)

    def beat(self):
        while not self.stop.wait(self.every):
            n = f", {self.count()}" if self.count else ""
            self.tick(f"  {self.what}: still working, {time.monotonic() - self.began:.0f} s{n}")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()


def inside_work_root(cfg, target):
    """X when `target` lies inside <work root>/X/ and X is a slug, else None."""
    root = cfg.get("work_root")
    if not root:
        return None
    rel = os.path.relpath(target, root)
    top = rel.split(os.sep)[0]
    return top if not rel.startswith("..") and rel != "." and os.sep in rel and SLUG.match(top) else None


class Stop(Exception):
    """The chain stops here; the message says what it needs."""


class Chain:
    def __init__(self, cfg, slug, apply, say=print, tick=progress):
        self.cfg, self.slug, self.apply, self.say, self.tick = cfg, slug, apply, say, tick
        self.path = state_path(cfg, slug)
        self.st = read_state(self.path, slug)
        self.card = None

    def save(self):
        if self.apply:
            write_state(self.path, self.st)

    def mark(self, key, status, note=""):
        self.st["steps"][key] = {"status": status, "note": note}
        if key in PER_CARD and status in ("done", "skipped") and self.card:
            held = self.st.setdefault("card_done", {}).setdefault(key, [])
            if self.card not in held:
                held.append(self.card)
        self.save()

    def add_card(self, card):
        """Hold a card; a new one makes the per-card steps pending again."""
        self.card = card
        if card not in self.st["cards"]:
            self.st["cards"].append(card)
            for k in PER_CARD + ("ask",):
                self.st["steps"][k] = {"status": "pending", "note": f"waiting on card {card}"}

    def done(self, key):
        """A per-card step is done for the card in hand; a state from before cards were tracked
        counts its done steps for the first card."""
        if key in PER_CARD:
            if key == "identify":
                return _identified(self.st, self.card)
            held = self.st.get("card_done", {}).get(key)
            if held is None and self.st["steps"][key]["status"] in ("done", "skipped"):
                held = self.st["cards"][:1]
            return self.card in (held or [])
        return self.st["steps"][key]["status"] in ("done", "skipped")

    def cmd(self, argv, writes=False, **kw):
        """Run a command. A writing one only with apply; otherwise say it would run."""
        text = " ".join(argv)
        if writes and not self.apply:
            self.say(f"  would run: {text}")
            return None
        if self.cfg.get("_path"):  # an explicit --config reaches the children too, over the indexer's own env
            kw["env"] = {**(kw.get("env") or {}), CONFIG_ENV: self.cfg["_path"]}
        with Ticker(self.tick, argv[2] if argv[1:2] == ["-m"] else os.path.basename(argv[0])):
            rc, out, err = RUN(argv, **kw)
        return rc, out, err


def _sheets_out(cfg, slug, what, card):
    # one folder a card: `sheets` refuses an -o folder that exists, so a second card needs its own
    return os.path.join(cfg["sheets_root"], slug, what, os.path.basename(card)) if cfg["sheets_root"] else None


def _volume_id(target):
    """The full card id `offload.sh id` gives a mounted card, and whether it is weak: with no volume UUID (a folder,
    a FAT volume with serial 0) it is file names and sizes only, which another card can share."""
    rc, out, err = RUN([OFFLOAD, "id", target])
    ids = dict(l.split(" ", 1) for l in out.splitlines() if " " in l)
    if rc != 0 or "card_id" not in ids:
        raise Stop(f"offload.sh id failed: {(err or out).strip()[-200:]}")
    return ids["card_id"], ids.get("volume_uuid", "none").strip("0-") in ("", "none")


def _prove_copy(card, card_id=None, after="nothing was copied or changed"):
    """Stop unless the copy at `card` is there, its record is sound (and is for card_id, all 12 characters: the folder name
    holds only 6), and its files are the ones SHA256SUMS and the record list. No hashing here: status rehashes every file
    before it says a card may be formatted."""
    try:
        if not os.path.isdir(card):
            raise Stop(f"{card} is recorded as copied but the folder is not there; {after}. "
                       "Mount or find the copy, or move its sidecars aside to copy the card again")
        c = rpcard.load(card, check_open=False)
        problems = (["no record or SHA256SUMS beside it"] if c["root"] != os.path.abspath(card) else
                    c["problems"] or rpcard.verify_sums(c, full=False))
        if not problems and card_id and c["record"]["card_id"] != card_id:
            problems = [f"it holds card {c['record']['card_id']}, not {card_id}"]
    except (rpcard.CardError, OSError, ValueError, TypeError, AttributeError, KeyError) as e:
        problems = [f"it cannot be read ({e})"]
    if problems:
        raise Stop(f"{card} cannot stand as this card's copy: {problems[0]}; {after}")


def step_copy(ch, target, cam):
    if target in ch.st["cards"]:
        _prove_copy(target)
        ch.add_card(target)
        ch.mark("copy", "done", "card " + target)
        return target
    if os.path.isfile(target + rpcard.RECORD):
        _prove_copy(target)
        ch.add_card(target)
        ch.mark("copy", "skipped", "a card folder with its record: not copied again")
        return target
    if ch.st["cards"] and not cam:  # a volume again, with no --cam: the resume of the copy made earlier
        cid, weak = _volume_id(target)
        if not weak:
            held = [c for c in ch.st["cards"] if os.path.basename(c).endswith("-" + cid[:6])] or ch.st["cards"][-1:]
            _prove_copy(held[-1], cid)
            ch.add_card(held[-1])
            ch.mark("copy", "done", "card " + ch.card)
            return ch.card
    if not cam:
        raise Stop("needs --cam CAM (2 to 12 of A-Z 0-9) to copy a card volume, or to compare one "
                   "with no volume UUID with its copy again")
    land = ch.cfg["landing_root"]
    if not land:
        raise Stop("needs a landing root (--landing, or landing_root in the pipeline config)")
    cid, weak = _volume_id(target)
    dest = os.path.join(land, f"{cam}-{cid[:6]}")
    if os.path.isfile(dest + rpcard.RECORD) and not weak:  # weak: `copy` compares the bytes first
        _prove_copy(dest, cid)
        ch.add_card(dest)
        ch.mark("copy", "done", "already copied to " + dest)
        return dest
    res = ch.cmd([OFFLOAD, "copy", target, land, "--cam", cam], writes=True)
    if res is None:
        raise Stop(f"dry run: the chain goes on from the copy at {dest} once --apply has run it")
    rc, out, err = res
    if rc != 0:
        raise Stop(f"offload.sh copy failed ({rc}): {(err or out).strip()[-200:]}")
    _prove_copy(dest, cid, after="the new copy is left as it is")
    ch.add_card(dest)
    ch.mark("copy", "done", "copied to " + dest)
    return dest


def _identified(st, card):
    row = st["card_state"].get(card, {})
    return all(isinstance(row.get(k), list) for k in ("detect_review", "detect_corrupt")) and (
        card in st.get("card_done", {}).get("identify", []))


def step_identify(ch, card):
    c = rpcard.load(card)
    if (c["record"] or {}).get("project") == ch.slug:
        ch.say("  project already recorded")
    else:
        rc, out, err = ch.cmd(module("card", "set", card, "--project", ch.slug, *(["--apply"] if ch.apply else [])))
        if rc != 0:
            raise Stop(f"card set --project failed: {(err or out).strip()[-200:]}")
        ch.say("  " + out.strip().replace("\n", "\n  "))
    files = [os.path.join(card, k["relpath"]) for k in c["clips"]] or [card]
    rows, done = [], 0
    with Ticker(ch.tick, "detect", lambda: f"{done} of {len(files)} clips"):
        for i in range(0, len(files), BATCH):
            rc, out, err = RUN(module("detect", *files[i:i + BATCH], "--json"))
            if rc not in (0, 2):
                raise Stop(f"detect failed: {(err or out).strip()[-200:]}")
            try:
                batch = json.loads(out)
            except ValueError:
                raise Stop("detect printed no JSON")
            if not isinstance(batch, list) or not batch or not all(
                    isinstance(r, dict) and r.get("profile") and isinstance(r.get("path"), str) for r in batch):
                raise Stop("detect returned no usable clip results")
            if c["clips"] and set(files[i:i + BATCH]) - {r["path"] for r in batch}:
                raise Stop("detect did not report every recorded clip")
            rows += batch
            done = min(i + BATCH, len(files))
            ch.tick(f"  detect: {done} of {len(files)} clips")
    review = sorted(r["path"] for r in rows if r.get("profile") in ("review", "corrupt"))
    ch.st["card_state"][card] = {
        "detect_review": review,
        "detect_corrupt": sorted(r["path"] for r in rows if r.get("profile") == "corrupt")}
    _summarize_cards(ch.st)
    ch.say(f"  detect: {len(rows)} clip(s), {len(review)} for review")
    ch.mark("identify", "done", f"{len(rows)} clips, {len(review)} for review")


def step_ask(ch, card):
    c = rpcard.load(card)
    squeeze = [o for o in c["open"] if o.startswith("squeeze ")]
    # a review row leaves open once a person recorded the clip's colour mode on the card
    row = ch.st["card_state"][card]
    corrupt = row["detect_corrupt"]  # stays open: no answer makes a corrupt file whole
    profile = [p for p in row["detect_review"] if p in corrupt
               or not (rpcard.clip_for(c, p)[0] and rpcard.profile_answer(c, rpcard.clip_for(c, p)[0]))]
    row["open"] = squeeze + [f"{'corrupt' if p in corrupt else 'profile'} {os.path.basename(p)}" for p in profile]
    _summarize_cards(ch.st)
    if not squeeze:
        pending = sum(o.startswith("squeeze ") for o in ch.st["open"])
        if pending:
            ch.mark("ask", "waiting", f"{pending} squeeze question(s) on other cards")
        else:
            reviews = sum(o.startswith("profile ") for o in ch.st["open"])
            ch.mark("ask", "done", "squeeze answered for every clip"
                    + (f"; {reviews} detect review row(s) listed in open: project answer {ch.slug} "
                       "--profile P [--clip ID ...] --apply" if reviews else ""))
        return
    names = [next((k["relpath"] for k in c["clips"] if k["clip_id"] == o[len("squeeze "):]), None) for o in squeeze]
    only = [os.path.join(card, n) for n in names if n]
    out = _sheets_out(ch.cfg, ch.slug, "questions", card)
    ch.say(f"  open: squeeze for {len(squeeze)} clip(s): " + ", ".join(o[len('squeeze '):] for o in squeeze[:6])
           + (" ..." if len(squeeze) > 6 else ""))
    if out and only:
        res = ch.cmd(module("sheets", card, "-o", out, *[a for p in only for a in ("--only", p)]), writes=True)
        if res and res[0] == 0:
            ch.say(f"  sheets of those clips: {out}")
    ch.mark("ask", "waiting", f"{len(squeeze)} clip(s) need a squeeze answer")
    raise Stop(f"needs a squeeze answer for {len(squeeze)} clip(s): "
               f"project answer {ch.slug} --squeeze F [--clip ID ...] --apply (1 is spherical)")


def step_index(ch, card):
    argv, env = indexer_command(ch.cfg)
    if not argv:
        ch.mark("index", "skipped", "no indexer configured")
        ch.say("  no indexer configured: skipped")
        return
    res = ch.cmd(argv + ["index", "--card", card], writes=True, env=env)
    if res is None:
        return
    rc, out, err = res
    if rc != 0:
        raise Stop(f"the indexer failed ({rc}): {(err or out).strip()[-200:]}")
    ch.mark("index", "done", "indexed")


def step_sheets(ch, card):
    out = _sheets_out(ch.cfg, ch.slug, "sheets", card)
    if not out:
        ch.mark("sheets", "skipped", "no sheets root configured")
        ch.say("  no sheets root: skipped")
        return
    res = ch.cmd(module("sheets", card, "-o", out), writes=True)
    if res is None:
        return
    rc, o, e = res
    if rc != 0:
        raise Stop(f"sheets failed ({rc}): {(e or o).strip()[-200:]}")
    ch.say("  " + o.strip())
    ch.mark("sheets", "done", out)


def resolve_call(slug):
    return json.dumps({"tool": "set_color_management", "project": "<the project's name in Resolve>",
                       "preset": "managed-dwg", "dry_run": True})


def step_resolve(ch):
    if ch.st["steps"]["resolve"]["status"] == "done":
        return
    ch.say("  a person creates the empty project in Resolve, then: " + resolve_call(ch.slug))
    ch.mark("resolve", "waiting", "waits on a person creating the project")
    raise Stop(f"needs a person to create the Resolve project, then run set_color_management; "
               f"project answer {ch.slug} --resolved --apply records it")


def start(cfg, target, slug, cam=None, apply=False, say=print, new_project=False, tick=progress):
    """Run the chain from `target` (a card volume, or a card folder with its record).
    The project is the folder `target` sits in under the work root, when it does: a different
    `slug` is refused unless new_project. Returns 0 when it reached the hand steps, 2 when it
    stopped for a person."""
    target = os.path.abspath(target).rstrip(os.sep)
    if not os.path.isdir(target):
        raise ProjectError(f"{target}: not a folder")
    here = inside_work_root(cfg, target)
    if here and slug and slug != here and not new_project:
        raise ProjectError(f"the card is in the work folder '{here}' but --project is '{slug}'; "
                           f"use --project {here}, or --new-project for a second project")
    slug = slug or here
    if not slug and os.path.isfile(target + rpcard.RECORD):
        slug = (rpcard.load(target)["record"] or {}).get("project")
    if not slug:
        raise ProjectError("needs a project slug: --project SLUG")
    if not SLUG.match(slug):
        raise ProjectError("a project is a slug: a-z, 0-9 and hyphens")
    ch = Chain(cfg, slug, apply, say, tick)
    say(f"project {slug} ({'apply' if apply else 'dry run'}), state {ch.path}")
    try:
        card = None
        for key, title in STEPS[:6]:
            if key in PER_CARD and ch.done(key):
                say(f"{key}: done")
                continue
            say(f"{key}: {title}")
            if key == "copy":
                card = step_copy(ch, target, cam)
            else:
                {"identify": step_identify, "ask": step_ask, "index": step_index,
                 "sheets": step_sheets, "resolve": lambda c, _card: step_resolve(c)}[key](ch, card)
        say("steps 7 and 8: the shot list is by hand; then project build (project status " + slug + ")")
        return 0
    except Stop as s:
        say(f"stopped: {s}")
        return 2


def _name_parts(pairs):
    """{"client": "X", "episode": 3} from ["client=X", "episode=3"]: episode and index are numbers."""
    out = {}
    for p in pairs:
        k, eq, v = p.partition("=")
        if not eq or not k or not v:
            raise ProjectError(f"--name-part {p!r}: use KEY=VALUE")
        out[k] = int(v) if k in ("episode", "index") and v.isdigit() else v
    return out


def _record(ch, key, value, say, where):
    """Record an answer once in `where` (the project's answers or one piece's), with who and
    when; a second one is refused, not overwritten."""
    held = where.get(key)
    if held:
        raise ProjectError(f"{key} is already recorded by {held['by']} at {held['at']}; "
                           f"edit {ch.path} by hand to change it")
    where[key] = {**value, "by": getpass.getuser(), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    ch.save()
    say(f"{key}: recorded" + ("" if ch.apply else " (dry run: not written)"))


def _answers(st, piece=None):
    """The answers a build of `piece` uses: the project's, with the piece's own over them."""
    if not piece:
        return st.get("answers", {})
    out = {**st.get("answers", {}), **st.get("pieces", {}).get(piece, {})}
    keep = (st.get("answers", {}).get("pick") or {}).get("exclude")
    if keep and out.get("pick") and not out["pick"].get("exclude"):
        out["pick"] = {**out["pick"], "exclude": keep}
    return out


def _pick(manifest, ledger, exclude, draft):
    """The picked manifest with its draft farm ledger and the exclude list, as absolute paths."""
    if not manifest:
        raise ProjectError("--ledger, --draft and --exclude go with --pick MANIFEST")
    out = {}
    for k, v in (("manifest", manifest), ("ledger", ledger), ("exclude", exclude)):
        if v:
            out[k] = os.path.abspath(os.path.expanduser(v))
            if not os.path.isfile(out[k]):
                raise ProjectError(f"--{'pick' if k == 'manifest' else k} {out[k]}: no such file")
    if draft:
        if not ledger:
            raise ProjectError("--draft names a plan in --ledger DRAFTS")
        out["draft"] = draft
    return out


def render_folder(cfg, slug, key, name=None, vertical=False):
    """Where the render of destination `key` goes, read as queue_render reads it (the resolve
    config with the $RPRESOLVE_CONFIG overlay): (target_dir to pass it or None when the
    destination's own is used, the folder the file lands in, why it would refuse or None, the
    file's path when `name` parts are given and fit). A destination with no target_dir takes
    <work root>/<slug>/renders; a state always has a work root (state_path)."""
    from . import deliver
    from .mcp.tools_offline import deliver_config
    try:
        dest = deliver.destination(deliver_config(), key)
        if vertical and dest.get("aspect") != "9x16":
            return None, None, f"'{key}' is not a 9:16 destination", None
        filename = deliver.name_for(dest, name) if name is not None else None
    except ValueError as e:  # DeliverError is one
        return None, None, str(e), None
    target = None if dest.get("target_dir") else os.path.join(os.path.abspath(cfg["work_root"]), slug, "renders")
    folder = deliver.output_folder(target or dest["target_dir"], dest)
    return target, folder, None, filename and os.path.join(folder, filename)


def _squeeze_held(card, clips):
    """Clip ids of a loaded card whose squeeze answer a `card set --squeeze` would replace:
    those named by id or file name, or with no --clip every clip without an answer of its own
    (all of them when each has its own: a default then changes nothing and is a second answer)."""
    own = ((card["answers"].get("squeeze") or {}).get("clips") or {})
    if clips:
        hit = [c for c in card["clips"] if c["clip_id"] in clips or os.path.basename(c["relpath"]) in clips]
    else:
        hit = [c for c in card["clips"] if c["clip_id"] not in own] or card["clips"]
    return [c["clip_id"] for c in hit if rpcard.squeeze_answer(card, c)[0] is not None]


def _squeeze_plan(st, clips, replace):
    """[(card, [name])] that `card set --squeeze` writes: each card with the named clips it holds,
    or with none named every card not already answered (no names then: the card's default), and
    with `replace` every card. Refused for a name no card holds, when nothing is left to answer,
    and, without `replace`, when an answer a card holds would change."""
    plan, seen, answered = [], set(), None
    for card in st["cards"]:
        c = rpcard.load(card)
        names = sorted(clips & {n for k in c["clips"] for n in (k["clip_id"], os.path.basename(k["relpath"]))})
        seen.update(names)
        if clips and not names:
            continue
        held = [] if replace else _squeeze_held(c, clips)
        if held:
            why = (f"{os.path.basename(card)}: squeeze is already answered for {len(held)} clip(s) "
                   f"({', '.join(held[:3])}{' ...' if len(held) > 3 else ''}); give --replace to change it")
            if clips or any(o.startswith("squeeze ") for o in c["open"]):
                raise ProjectError(why)
            answered = answered or why  # nothing open on this card: the answer is for another one
            continue
        plan.append((card, names))
    if clips - seen:
        raise ProjectError(f"no such clip on the project's cards: {', '.join(sorted(clips - seen))}")
    if not plan:
        raise ProjectError(answered)
    return plan


def _profile_plan(st, profile, clips, replace):
    """[(card, [clip_id])] that `card set --profile` writes: the detect review clips named (by
    id or file name), or with none named those without an answer (all of them when each has
    one). Refused for a clip detect pinned from its headers, a name no card holds, and, without
    `replace`, a clip that holds an answer."""
    if profile not in rpcard.PROFILES:
        raise ProjectError(rpcard.profile_problem(profile))
    plan, seen = [], set()
    for card in st["cards"]:
        c = rpcard.load(card)
        row = st["card_state"].get(card, {})
        corrupt = set(row.get("detect_corrupt", []))
        review = [p for p in row.get("detect_review", []) if p not in corrupt]
        asked = [k for k in (rpcard.clip_for(c, p)[0] for p in review) if k]
        if clips:
            hit = [k for k in c["clips"] if k["clip_id"] in clips or os.path.basename(k["relpath"]) in clips]
            seen |= {n for k in hit for n in (k["clip_id"], os.path.basename(k["relpath"]))}
            bad = [k["clip_id"] for k in hit if os.path.join(card, k["relpath"]) in corrupt]
            if bad:
                raise ProjectError(f"detect found {', '.join(bad[:3])} corrupt; a profile answer does not clear that")
            pinned = [k["clip_id"] for k in hit if k not in asked]
            if pinned:
                raise ProjectError(f"detect read the profile of {', '.join(pinned[:3])} from its headers; "
                                   "a person's answer never overwrites it")
        else:
            hit = [k for k in asked if rpcard.profile_answer(c, k) is None] or asked
        held = [k["clip_id"] for k in hit if rpcard.profile_answer(c, k) is not None]
        if held and not replace:
            raise ProjectError(f"{os.path.basename(card)}: profile is already answered for {len(held)} clip(s) "
                               f"({', '.join(held[:3])}{' ...' if len(held) > 3 else ''}); give --replace to change it")
        if hit:
            plan.append((card, [k["clip_id"] for k in hit]))
    strangers = sorted(set(clips) - seen)
    if strangers:
        raise ProjectError(f"no such clip on the project's cards: {', '.join(strangers)}")
    if not plan:
        raise ProjectError("no detect review clip to answer; run project start first")
    return plan


def _music_pick(cfg, key_dir, letter, start=None):
    """The pick of a `music candidates` packet: the key.json beside its excerpts says which
    track the letter stood for, relative to the music root; the answer holds its absolute path."""
    if not key_dir or not letter:
        raise ProjectError("a music pick needs both --music-key PACKET and --music-pick LETTER")
    try:
        with open(os.path.join(os.path.abspath(os.path.expanduser(key_dir)), "key.json"), encoding="utf-8") as f:
            key = json.load(f)
        o = key["options"][letter.upper()]
    except (OSError, ValueError, KeyError) as e:
        raise ProjectError(f"{key_dir}: no key.json with letter {letter} ({e})")
    if not cfg.get("music_root"):
        raise ProjectError("no music root: give music_root in the pipeline config")
    path = os.path.join(cfg["music_root"], o["path"])
    if not os.path.isfile(path):
        raise ProjectError(f"{path}: the picked track is not there")
    return {"path": path, "in": float(key.get("in", 0) if start is None else start), "letter": letter.upper()}


def _resolve_pin(name, unique_id, previous, replace):
    """An explicit name works offline. Otherwise capture the open project once, at answer time."""
    from . import api
    if name is None:
        if unique_id is not None:
            raise ProjectError("--resolve-project-id needs --resolve-project NAME")
        try:
            pin = api.ProjectPin(_session().project()[2])
        except api.ResolveAPIError as e:
            raise ProjectError(f"cannot pin Resolve ({e}), give --resolve-project NAME to record it offline")
        name, unique_id = pin.name, pin.unique_id
    if not isinstance(name, str) or not name.strip():
        raise ProjectError("--resolve-project needs a nonempty name")
    if unique_id is not None and (not isinstance(unique_id, str) or not unique_id.strip()):
        raise ProjectError("--resolve-project-id needs a nonempty id")
    if previous and previous["name"] == name and unique_id is None:
        return previous  # repeating the name must not weaken a pin
    if previous and not replace and (previous["name"] != name or
                                     (previous.get("id") and previous["id"] != unique_id)):
        raise ProjectError(f"Resolve project already pinned to {previous['name']!r}, give --replace to change it")
    return {"name": name, **({"id": unique_id} if unique_id else {})}


def answer(cfg, slug, apply, squeeze=None, clips=(), resolved=False, say=print,
           shape=None, look=None, destination=None, name_parts=(), music=None, pick=None, piece=None,
           replace=False, clear_music=False, profile=None, resolve_project=None, resolve_project_id=None):
    """Record an answer through `card set` (squeeze, or the colour mode of detect review clips), that the Resolve project is set up, or one of the
    build answers (shape, look, destination, music, the picked manifest) in the project state:
    the project's, or with `piece` that piece's own, which a build of it reads over the project's."""
    ch = Chain(cfg, slug, apply, say)
    if piece is not None and not SLUG.fullmatch(piece):
        raise ProjectError(f"--piece {piece!r}: a piece is a slug (lower-case words joined by hyphens)")
    pin = None
    if resolved or resolve_project is not None or resolve_project_id is not None:
        if piece or clear_music:
            raise ProjectError("record the Resolve project separately from --piece or --clear-music")
        pin = _resolve_pin(resolve_project, resolve_project_id, ch.st.get("resolve_project"), replace)
    where = ch.st.setdefault("pieces", {}).setdefault(piece, {}) if piece else ch.st.setdefault("answers", {})
    if clear_music:
        real = lambda m: m and not m.get("none")  # a piece's "no music" marker is not a pick
        inherited = bool(piece) and real(ch.st.get("answers", {}).get("music"))
        if not real(where.get("music")) and not (inherited and "music" not in where):
            raise ProjectError("no music pick is recorded" + (f" for piece {piece!r}" if piece else ""))
        where.pop("music", None)
        if inherited:  # an explicit "no music" for the piece, over the project's pick
            where["music"] = {"none": True, "by": getpass.getuser(), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        ch.save()
        say("music: pick cleared" + ("" if apply else " (dry run: not written)"))
        return 0
    held = [k for k, v in (("shape", shape), ("look", look), ("destination", destination), ("music", music),
                           ("pick", pick)) if v and k in where]
    if held:  # refuse before writing any of them
        raise ProjectError(f"{held[0]} is already recorded by {where[held[0]]['by']} at "
                           f"{where[held[0]]['at']}; edit {ch.path} by hand to change it")
    todo = []  # every answer checked before any is written, so a bad one leaves none half-recorded
    if shape:
        m = re.fullmatch(r"(\d+)x(\d+)", shape)
        if not m:
            raise ProjectError(f"--shape {shape!r}: use WIDTHxHEIGHT, such as 1920x1080")
        todo.append(("shape", {"width": int(m[1]), "height": int(m[2])}))
    if look:
        if look.strip().lower() == "none":
            todo.append(("look", {"none": True}))
        elif look.lower().endswith(".drx"):
            todo.append(("look", {"drx": look}))
        else:
            todo.append(("look", {"lut": look}))
    if destination:
        todo.append(("destination", {"key": destination, "name": _name_parts(name_parts)}))
    if music:
        todo.append(("music", _music_pick(cfg, *music)))
    if pick:
        todo.append(("pick", _pick(*pick)))
    if pin:
        if resolved:
            ch.st["steps"]["resolve"] = {"status": "done", "note": "project created and colour set by a person"}
        elif pin != ch.st.get("resolve_project"):
            ch.st["steps"]["resolve"] = {"status": "pending", "note": "confirm colour with --resolved"}
        ch.st["resolve_project"] = pin
    for key, value in todo:
        _record(ch, key, value, say, where)
    if pin:
        say(f"resolve: {pin['name']!r}" + ("" if apply else " (dry run: not written)"))
    if todo or (pin and squeeze is None and profile is None):
        if pin and not todo:
            ch.save()
        return 0
    if piece:
        raise ProjectError("--piece goes with the build answers (shape, look, destination, music, pick)")
    if not ch.st["cards"]:
        raise ProjectError(f"{slug}: no card in {ch.path}; run project start first")
    profiles = _profile_plan(ch.st, profile, set(clips), replace) if profile is not None else []
    for card, names in _squeeze_plan(ch.st, set(clips), replace) if squeeze is not None else ():
        rc, out, err = RUN(module("card", "set", card, "--squeeze", f"{squeeze:g}",
                                  *[a for n in names for a in ("--clip", n)], *(["--apply"] if apply else [])))
        say(out.strip() or err.strip())
        if rc != 0:
            return 1
    for card, ids in profiles:
        rc, out, err = RUN(module("card", "set", card, "--profile", profile, *[a for c in ids for a in ("--clip", c)],
                                  *(["--apply"] if apply else [])))
        say(out.strip() or err.strip())
        if rc != 0:
            return 1
    if profiles and apply:
        say(f"open is refreshed by the next run: project start {profiles[0][0]} --apply")
    if pin:
        ch.save()
    return 0


def unsafe_to_format(cards, detect_corrupt=()):
    """Return a refusal unless every local copy verifies now and has a current offsite proof."""
    if not cards:
        return "this project holds no card"
    if detect_corrupt:
        return f"detect flagged corrupt footage: {next(iter(detect_corrupt))}"
    for card in cards:
        try:
            c = rpcard.load(card, check_open=False)
            if c["root"] != os.path.abspath(card):
                return f"{card}: missing card folder or sidecars"
            if c["problems"]:
                return f"{card}: {c['problems'][0]}"
            if not c["offsite"]["ok"]:
                return f"no offsite.txt names {card}"
            if rpcard._record_newer(c["root"], c["offsite"]["checked_utc"]):
                return f"{card}: offsite record is stale or unreadable"
            listed = c["sums"]["files"]
            if not listed:
                return f"{card}: missing or empty SHA256SUMS"
            for clip in c["clips"]:
                for rel in (clip["relpath"], clip.get("proxy")):
                    if rel is not None and os.path.normpath(rel) not in listed:
                        return f"{card}: recorded clip {rel} missing from SHA256SUMS"
            problems = rpcard.verify_sums(c, full=True)
            if problems:
                return f"{card}: {problems[0]}"
        except (rpcard.CardError, OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError) as e:
            return f"{card} cannot be read ({e})"
    return ""


def _format_refusal(st):
    corrupt = list(st.get("detect_corrupt", []))
    for card in st["cards"]:
        if not _identified(st, card):
            return f"identify incomplete for {card}, run project start on that card with --apply"
        corrupt.extend(st["card_state"][card]["detect_corrupt"])
    corrupt.extend(o for o in st["open"] if o.startswith("corrupt "))
    return unsafe_to_format(st["cards"], corrupt)


def status(cfg, slug, say=print):
    """The nine steps with their state; for 7 to 9 the next command (none for 7 once a pick is
    recorded, only the build for 8 once its answers are); each answer as recorded and those still
    open; a recorded destination with no render folder; whether the card may be formatted (true
    only after checking detection, the current copies and their offsite records)."""
    ch = Chain(cfg, slug, False, say)
    if not os.path.isfile(ch.path):
        raise ProjectError(f"{slug}: no {ch.path}; run project start first")
    ans, pieces = ch.st.get("answers", {}), ch.st.get("pieces", {})
    levels = [ans] + [_answers(ch.st, p) for p in pieces]
    ready = any(all(k in a for k, _, _ in ANSWERS) for a in levels)
    for i, (key, title) in enumerate(STEPS, 1):
        s = ch.st["steps"][key]
        say(f"{i}. {title}: {s['status']}" + (f" ({s['note']})" if s["note"] else ""))
        if key in NEXT and s["status"] != "done" and not (key == "shotlist" and any("pick" in a for a in levels)):
            say(f"   next: {BUILD_NEXT if key == 'build' and ready else NEXT[key]}")
    for card in ch.st["cards"]:
        for o in ch.st["card_state"].get(card, {}).get("open", []):
            say(f"open: {o} ({card})")
    for o in ch.st.get("legacy_open", []):
        say(f"open: {o} (before per-card detection)")
    pin = ch.st.get("resolve_project")
    if pin:
        say(f"Resolve project: {pin['name']}" + (f" (id {pin['id']})" if pin.get("id") else ""))
    else:
        say(f"open: Resolve project: project answer {slug} --resolve-project NAME --apply")
    for piece, built in sorted(ch.st.get("built", {}).items()):
        say(f"built for {piece}: {built['timeline']}, job {built.get('job') or 'not queued'}")

    def shown(v):
        return json.dumps({k: x for k, x in v.items() if k not in ("by", "at")}) + f" ({v['by']}, {v['at']})"
    for key, v in ans.items():
        say(f"recorded: {key}: {shown(v)}")
    for p, held in sorted(pieces.items()):
        for key, v in held.items():
            say(f"recorded for piece {p}: {key}: {shown(v)}")
    for key, title, how in ANSWERS:  # open unless the project holds it or every piece does
        if key not in ans and not (pieces and all(key in held for held in pieces.values())):
            say(f"open: {title}: project answer {slug} {how} --apply")
    for key in sorted({a["destination"]["key"] for a in levels if "destination" in a}):
        _, folder, problem, _ = render_folder(cfg, slug, key)
        say(f"open: render folder: {problem}" if problem else f"render folder for '{key}': {folder}")
    why = _format_refusal(ch.st)
    say("may the card be formatted: " + (f"no, {why}" if why
        else "yes, every copy passed SHA256SUMS and has a current offsite record"))
    if not any("music" in a for a in levels) and cfg.get("music_root") \
            and os.path.isfile(os.path.join(cfg["music_root"], "library.json")):
        say(f"music (optional): python3 resolve_workflow.py music candidates {cfg['music_root']} --manifest M --out DIR; "
            f"then project answer {slug} --music-key DIR --music-pick LETTER --apply")
    return 0


# ---- the last stretch: a picked draft to a queued render --------------------

def call_tool(name, args):
    """Run one MCP tool's own handler in this process, args checked against its schema."""
    from .mcp import schema, server
    from .mcp.registry import ToolContext
    tool = server.build_registry().get(name)
    args = schema.with_defaults(tool.input_schema, args)
    problems = schema.validate(tool.input_schema, args)
    if problems:
        raise ProjectError(f"{name}: {'; '.join(problems)}")
    return tool.handler(args, ToolContext(session=_SESSION))


def _session():
    from .mcp.session import ResolveSession
    global _SESSION
    if _SESSION is None:
        _SESSION = ResolveSession()
    return _SESSION


_SESSION = None
CALL = call_tool


def _build_target(st):
    """Check the saved identity before any output. Keep that ID through every tool call."""
    from . import api
    pin = st.get("resolve_project")
    if not isinstance(pin, dict) or not isinstance(pin.get("name"), str) or not pin["name"].strip():
        raise ProjectError(f"no Resolve project pinned: project answer {st['slug']} --resolve-project NAME --apply")
    if "id" in pin and (not isinstance(pin["id"], str) or not pin["id"].strip()):
        raise ProjectError("invalid Resolve project id in project.json")
    try:
        live = _session().pin_for_write(pin["name"], pin.get("id"))[3]
    except api.ResolveAPIError as e:
        raise ProjectError(f"nothing was built: {e}")
    return {"project": pin["name"], "project_id": live.unique_id}


def build(cfg, slug, manifest=None, name=None, apply=False, say=print, piece=None):
    return build_dual(cfg, slug, manifest, name, apply, say, piece)


def build_dual(cfg, slug, manifest=None, name=None, apply=False, say=print, piece=None,
               vertical_destination=None, vertical_crops=None, vertical_name=None):
    """assemble_timeline, each of the manifest's effects, apply_grade with the recorded look,
    queue_render for the recorded destination: the tools' own handlers, in order, the first
    failure stops. The manifest is `manifest` or the recorded pick, whose ledger and exclude
    list go to the assemble; with `piece`, that piece's answers over the project's. Before
    anything, it refuses a destination queue_render would refuse for want of a folder (one with no
    target_dir takes <work root>/<slug>/renders, made on --apply), and a manifest with its own
    music when a music pick is recorded. A dry
    run prints every step's dry run (a step after the assemble that needs the timeline to exist
    says so); --apply runs each for real with the plan_sha of its own dry run."""
    ch = Chain(cfg, slug, apply, say)
    if piece is not None and not SLUG.fullmatch(piece):
        raise ProjectError(f"--piece {piece!r}: a piece is a slug (lower-case words joined by hyphens)")
    build_key = piece or "@project"
    if piece and piece not in ch.st.get("pieces", {}):
        raise ProjectError(f"no answers recorded for piece {piece!r}: project answer {slug} --piece {piece} ... --apply")
    ans = _answers(ch.st, piece)
    piece_flag = f" --piece {piece}" if piece else ""
    missing = [f"{t}: project answer {slug}{piece_flag} {h} --apply" for k, t, h in ANSWERS if k not in ans]
    if missing:
        raise ProjectError("not recorded, so nothing was built: " + "; ".join(missing))
    # Check both destinations before creating folders or changing Resolve. The
    # reserved suffix cannot collide with a user piece (slugs cannot contain @).
    master = name or piece or slug
    master = master if master.endswith(" [auto]") else master + " [auto]"
    outputs = [(build_key, master, ans)]
    if vertical_crops and not vertical_destination:
        raise ProjectError("--vertical-crops needs --vertical-dest")
    if vertical_destination:
        companion = vertical_name or master[:-len(" [auto]")] + " 9x16 [auto]"
        if not companion.endswith(" [auto]"):
            companion += " [auto]"
        if companion == master:
            raise ProjectError("the companion needs a different timeline name")
        if vertical_crops:
            vertical_crops = os.path.abspath(os.path.expanduser(vertical_crops))
            if not os.path.isfile(vertical_crops):
                raise ProjectError(f"missing reviewed crops: {vertical_crops}")
        portrait = {**ans, "shape": {"width": 1080, "height": 1920},
                    "destination": {**ans["destination"], "key": vertical_destination}}
        outputs.append((build_key + "@9x16", companion, portrait))

    folders, files = {}, set()
    for key, _, answers in outputs:
        d = answers["destination"]
        target, folder, problem, out_file = render_folder(cfg, slug, d["key"], d["name"], vertical=key != build_key)
        if problem:
            raise ProjectError(f"nothing was built: queue_render would refuse at the end: {problem}")
        if out_file in files:
            raise ProjectError("nothing was built: the two timelines render to the same file")
        files.add(out_file)
        folders[key] = (target, folder)
    for p in ch.st.get("pieces", {}):
        if p != piece and "destination" in _answers(ch.st, p):
            o = _answers(ch.st, p)["destination"]
            if render_folder(cfg, slug, o["key"], o["name"])[3] in files:
                raise ProjectError(f"nothing was built: piece {p!r} renders to the same file; "
                                   "give one of them other name parts")
    base = _build_target(ch.st)
    for target, _ in folders.values():
        if target and apply:
            try:
                os.makedirs(target, exist_ok=True)
            except OSError as e:
                raise ProjectError(f"nothing was built: cannot make the render folder {target} ({e})")
    pick = ans.get("pick") or {}
    manifest = manifest or pick.get("manifest")
    if not manifest:
        raise ProjectError(f"build needs --manifest PATH, or project answer {slug}{piece_flag} --pick MANIFEST --apply")
    manifest = os.path.abspath(os.path.expanduser(manifest))
    checks = {"exclude": pick["exclude"]} if pick.get("exclude") else {}
    if pick.get("ledger") and manifest == pick["manifest"]:  # a ledger belongs to its own manifest
        checks.update(ledger=pick["ledger"], **({"draft": pick["draft"]} if pick.get("draft") else {}))
    try:
        with open(manifest, encoding="utf-8") as f:
            doc = json.load(f)
        effects = doc.get("effects") or []
    except (OSError, ValueError) as e:
        raise ProjectError(f"{manifest}: cannot read the manifest ({e})")
    inject_music = False
    music = ans.get("music")
    music = None if music and music.get("none") else music
    if music:
        own = doc.get("music")
        if own and (os.path.abspath(str(own.get("path"))) != music["path"] or float(own.get("in") or 0) != float(music["in"])):
            raise ProjectError(
                f"nothing was built: the manifest has its own music ({os.path.basename(str(doc['music'].get('path')))}) "
                f"and a pick is recorded ({os.path.basename(music['path'])}); settle it once: remove the music "
                f"from the manifest (then the pick goes in), or clear the pick with "
                f"project answer {slug}{piece_flag} --clear-music --apply")
        elif not own:  # the picked manifest is never edited: build from a copy that holds the pick
            doc["music"] = {"path": music["path"], "in": music["in"]}
            inject_music = True

    def build_one(key, tl, answers, scratch, source_track):
        target, folder = folders[key]
        crop = key != build_key and vertical_crops
        source = manifest
        if inject_music and not crop:
            # Only validated piece slugs enter paths. Display names may contain slashes.
            root = scratch or os.path.join(os.path.dirname(ch.path), "builds")
            source = os.path.join(root, key, "build-manifest.json")
            write_state(source, doc)
            say(f"music: the recorded pick goes in as {source}")
        say(f"build {slug} ({'apply' if apply else 'dry run'}): '{tl}' in Resolve project '{base['project']}'")
        say(f"render folder: {folder}")

        def step(tool, args, after=False):
            try:
                r = CALL(tool, {**base, **args, "dry_run": True})
            except Exception as e:
                # only the missing timeline waits for the build; any other refusal (a render
                # destination with no folder) would stop --apply after the assemble, so say it now
                if after and not apply and re.search(r"no (such )?timeline", str(e)):
                    say(f"  {tool}: not checkable until '{tl}' is built ({e}); would run with {json.dumps(args)}")
                    return None
                raise ProjectError(f"{tool}: {e}")
            say(f"  {tool}: {r['summary']}")
            if tool == "vertical_apply" and not r.get("create"):
                raise ProjectError(f"companion timeline '{tl}' already exists, choose a new name")
            if not apply:
                return r
            try:
                r = CALL(tool, {**base, **args, "dry_run": False, "plan_sha": r["plan_sha"]})
            except Exception as e:
                raise ProjectError(f"{tool}: {e}")
            say(f"  {tool}: {r['summary']}")
            bad = [x for x in r.get("results", []) if not x.get("ok", True)]
            bad.extend(x for x in r.get("plate_results", []) if not x.get("ok"))
            mismatch = (r.get("duplicate") or {}).get("mismatches")
            if mismatch or r.get("problems") or r.get("leaks") or bad or r.get("exit_status", 0):
                raise ProjectError(f"{tool}: the run did not come out clean; stopped before the next step")
            return r

        if crop:
            # The duplicate already contains the master's music, effects and grade.
            step("vertical_apply", {"timeline": tl, "source_timeline": master,
                                    "track": source_track, "crops": crop}, after=True)
            track = source_track
            answers = {**answers, "look": None}
        else:
            sh = answers["shape"]
            r = step("assemble_timeline", {"manifest": source, "name": tl, "width": sh["width"],
                                           "height": sh["height"], **checks})
            tl = r["timeline"] if isinstance(r.get("timeline"), str) else tl
            track = r["plan"]["track"]
        built = {"timeline": tl}
        if apply:
            ch.st.setdefault("built", {})[key] = built
            ch.st["steps"]["deliver"] = {"status": "pending", "note": f"'{tl}' has no job yet"}
            ch.mark("build", "done", f"built '{tl}'")
        try:
            _rest(step, ch, answers, [] if crop else effects, built, track, apply, say, target)
        except ProjectError as e:
            if apply:
                raise ProjectError(f"{e}; '{tl}' is built and stays in Resolve: finish the remaining steps by "
                                   "hand or build again with a new --name")
            raise
        return track

    scratch = tempfile.mkdtemp(prefix="build-") if inject_music and not apply else None
    try:
        track = None
        for key, tl, answers in outputs:
            track = build_one(key, tl, answers, scratch, track)
        return 0
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def _grade_args(look_ans, tl, track):
    """apply_grade arguments for the recorded look: PowerGrade .drx (grade of record), LUT, or None."""
    if not look_ans or look_ans.get("none"):
        return None
    if look_ans.get("drx"):
        return {"timeline": tl, "track": track, "drx": {"path": look_ans["drx"]}, "overwrite": True}
    if look_ans.get("lut"):
        return {"timeline": tl, "track": track, "lut": {"path": look_ans["lut"]}}
    return None


def _rest(step, ch, ans, effects, built, track, apply, say, target=None):
    tl = built["timeline"]
    for e in effects:
        if e.get("placeholder"):
            say(f"  apply_effect: skipped placeholder {e['effect']} on span {e['span_index']} "
                "(supply your own text/params first)")
            continue
        step("apply_effect", {"timeline": tl, "effect": e["effect"], "track": track, "spans": [e["span_index"]],
                              **({"params": e["params"]} if e.get("params") else {})}, after=True)
    for t in sorted({1, track}):
        g_args = _grade_args(ans.get("look"), tl, t)
        if g_args:
            step("apply_grade", g_args, after=True)
    d = ans["destination"]
    args = {"timeline": tl, "destination": d["key"], "name": d["name"], **({"target_dir": target} if target else {})}
    if target and not apply and not os.path.isdir(target):  # queue_render wants the folder to exist; a dry run makes none
        say(f"  queue_render: not checkable until {target} is made on --apply; would run with {json.dumps(args)}")
        return
    r = step("queue_render", args, after=True)
    if apply:
        job = (r.get("job") or {}).get("JobId")
        built["job"] = job
        ch.mark("deliver", "queued", f"job {job}, waiting for a person to start the render")
        say("queued, not started: a person starts the render")
