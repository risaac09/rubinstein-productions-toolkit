"""
rpresolve.reviewlog: append one decoded answer to <project>/review/events.jsonl.
Standard library only. The line shape is the one production/media-review-loop.md
("Recording the answers") describes and rpresolve.tastedistill reads.

The key is what `rpstills absheet` writes (DIR.key/key.json, beside the sheet
folder) or `rpresolve.mixbuild ab` writes (DIR/sealed/key.json). Its letters
decode into `options`, and `stimulus` is the sha256 of the sheet (sheet.jpg) or
the packet (packet.json) the reviewer saw. A question no tool sealed gives its
letters inline instead (parse_options): the letter is logged and decoded, and the
line has no stimulus. Append-only: the existing bytes are never touched.
"""

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime

from rpresolve.tastedistill import NON_LABEL, RATINGS  # the reader's own sets

STEPS = ("triage", "look", "grade", "edit", "sound", "gate")
DEVICES = ("desktop", "phone", "ipad", "remote", "unknown")  # remote: answered over Remote Control
PROJECT_RE = re.compile(r"^[A-Z]+-[0-9]+$")

# Question keys the taste profile groups by. The reel keys come from the reel
# fields in story-options.md; a key outside this list is logged with a WARN.
QUESTIONS = ("warmth", "skin", "contrast", "pace", "music_level",
             "reel_option", "opening", "hook_text", "crop_x", "caption_style", "ending", "tempo",
             "speed", "transform", "exposure", "stabilizer", "squeeze", "ear_check")


class Refused(ValueError):
    """An answer that must not be logged."""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_key(path):
    """(options, stimulus sha256, noise_type) from a key.json, or from the sheet
    folder or packet folder that has one. Raises Refused."""
    p = os.path.abspath(path)
    if os.path.isdir(p):
        for cand in (p + ".key", os.path.join(p, "sealed")):
            if os.path.isfile(os.path.join(cand, "key.json")):
                p = os.path.join(cand, "key.json")
                break
        else:
            raise Refused(f"no key.json for {path} (looked in {path}.key and {path}/sealed)")
    try:
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        options = {str(k): os.path.basename(v["source"]) for k, v in doc["labels"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Refused(f"{path} is not an absheet or mixbuild key: {e}")
    if not options:
        raise Refused(f"{p} holds no labels")
    here = os.path.dirname(p)
    if os.path.basename(here) == "sealed":  # mixbuild: the packet is the stimulus
        stim = os.path.join(os.path.dirname(here), "packet.json")
    else:  # absheet: DIR.key/key.json, the sheet in DIR
        sheet = (doc.get("sheet") or {}).get("file", "sheet.jpg")
        stim = os.path.join(here[:-4] if here.endswith(".key") else here, sheet)
    if not os.path.isfile(stim):
        raise Refused(f"{stim} not found: the key's sheet or packet must sit where its tool wrote it")
    return options, _sha256(stim), doc.get("noise_type")


def parse_options(items):
    """{label: what it stood for} from LABEL=TEXT strings. Raises Refused."""
    options = {}
    for item in items:
        label, sep, text = item.partition("=")
        if not sep or not label.strip() or not text.strip():
            raise Refused(f"--option wants LABEL=TEXT (got {item!r})")
        if label in options:
            raise Refused(f"--option gives label {label!r} twice")
        options[label] = text
    return options


def _existing_ts(log):
    out = set()
    if os.path.exists(log):
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(e, dict) and e.get("ts"):
                    out.add(str(e["ts"]))
    return out


def _utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _parse_ts(text):
    """An ISO time ('2026-11-24T14:59:00Z' or with an offset) as epoch seconds; Refused if not one."""
    try:
        d = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        raise Refused(f"time {text!r} is not ISO 8601, e.g. 2026-11-24T14:59:00Z")
    if d.tzinfo is None:
        raise Refused(f"time {text!r} has no zone; end it with Z or an offset")
    return d.timestamp()


EVENTS_FILENAME = "events.jsonl"
TELEMETRY_FILENAME = "publish-telemetry.jsonl"


def is_review_event(row):
    """True for a human review event row (excludes publish-telemetry rows)."""
    if not isinstance(row, dict):
        return False
    if row.get("record_type") == "publish_telemetry":
        return False
    return bool(row.get("step") in STEPS or row.get("choice") is not None or row.get("reason"))


def append(project_dir, project, step, device, choice=None, reason=None, key=None, question=None,
           noise_type=None, repeat_of=None, warn=None, review_copy=None, inline_options=None, log_path=None,
           shown=None, allow_private_ledger=False):
    """Validate and append one line; returns the line (a dict). Raises Refused.
    inline_options: {label: text} for a lettered question no key was sealed for.
    review_copy: the review-copy file an approve, go or hold line is about; the
    line records its name and sha256 (what deliver-check --review-log reads,
    so a later hold withdraws an earlier approve).
    shown: when the stimulus reached the reviewer (ISO time); logged as shown_ts,
    so minutes() can sum the reviewer's time from the log instead of an estimate.
    allow_private_ledger: permit appending lightweight JSONL inside a private git-synced
    review folder while still refusing this public repository and non-JSONL files."""
    from rpresolve import paths
    warn = warn or (lambda m: print("WARN: " + m, file=sys.stderr))
    if not PROJECT_RE.fullmatch(project or ""):
        raise Refused(f"project id {project!r} must look like P-0001 (letters, a hyphen, digits); no names")
    if step not in STEPS:
        raise Refused(f"step {step!r} is not one of {', '.join(STEPS)}")
    if device not in DEVICES:
        raise Refused(f"device {device!r} is not one of {', '.join(DEVICES)}")
    if choice is None and not reason:
        raise Refused("give a choice, a reason, or both")
    if review_copy and not os.path.isfile(review_copy):
        raise Refused(f"review copy {review_copy} is not a file")
    if key is not None and inline_options:
        raise Refused("give a key or inline options, not both")
    if step == "gate" and choice is not None and not review_copy and key is None:
        # release-check matches a hold to a file by its review copy; a bare one would withdraw nothing
        raise Refused(f"a gate {choice} must say what it is about: --review-copy FILE (the release gate) or "
                      "--key DIR (a gate packet). Without one it withdraws and approves nothing; nothing was written")
    if step == "gate" and choice is not None and choice not in ("approve", "go") and not review_copy:
        warn(f"this {choice} answers the gate packet only; it withdraws no release approval. "
             "To withdraw one, log it again with --review-copy FILE")
    options, stimulus, key_noise = (inline_options or {}, None, None) if key is None else load_key(key)
    if choice is not None:
        ok = choice in options or choice in NON_LABEL or (not options and choice in RATINGS)
        if not ok:
            raise Refused(f"choice {choice!r} is not a label of the key ({', '.join(sorted(options)) or 'no key given'}), "
                          f"one of {', '.join(NON_LABEL)}" + ("" if options else ", or a rating 1 to 5"))
    if question and question not in QUESTIONS:
        warn(f"question {question!r} is outside the vocabulary ({', '.join(QUESTIONS)})")
    log = log_path or os.path.join(os.path.abspath(project_dir), "review", EVENTS_FILENAME)
    if allow_private_ledger and not log.lower().endswith(".jsonl"):
        raise Refused(f"private ledger path must end with .jsonl (got {log!r})")
    problem = paths.out_problem(log, any_git_tree=not allow_private_ledger)
    if problem:
        raise Refused(problem)
    seen = _existing_ts(log)
    if repeat_of and repeat_of not in seen:
        raise Refused(f"--repeat-of {repeat_of}: no line in {log} has that ts")
    t = time.time()
    shown_t = None if shown is None else _parse_ts(shown)
    if shown_t is not None and shown_t > t:
        raise Refused(f"--shown {shown} is later than now")
    while _utc(t) in seen:  # ts names a line for repeat_of, so it stays unique
        t += 1
    line = {"ts": _utc(t), "project": project, "step": step, "options": options, "choice": choice,
            "reason": reason, "device": device}
    for k, v in (("question", question), ("noise_type", noise_type or key_noise),
                 ("stimulus", stimulus), ("repeat_of", repeat_of),
                 ("shown_ts", shown_t is not None and _utc(shown_t)),
                 ("review_copy", review_copy and os.path.basename(review_copy)),
                 ("review_sha256", review_copy and _sha256(review_copy))):
        if v:
            line[k] = v
    try:
        json.dumps(line, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:  # argv bytes that are not UTF-8 arrive as lone surrogates
        raise Refused("a field of the line (the reason, for one) is not valid UTF-8; nothing was written")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    fd = os.open(log, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        lead = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""  # a torn last line stays its own line
        os.write(fd, lead + (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return line


def minutes(log):
    """The reviewer's time from a log: per line with shown_ts, answer ts minus shown_ts.
    shortcut: a card left open while the reviewer was away counts in full; read `longest` before trusting the sum."""
    cards, untimed, total, longest = 0, 0, 0.0, None
    with open(log, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(e, dict) or not e.get("ts"):
                continue
            if not e.get("shown_ts"):
                untimed += 1
                continue
            try:
                secs = _parse_ts(e["ts"]) - _parse_ts(e["shown_ts"])
            except Refused:
                untimed += 1
                continue
            cards += 1
            total += max(secs, 0.0)
            if longest is None or secs > longest[1]:
                longest = (e.get("step"), secs)
    return {"cards": cards, "minutes": round(total / 60, 1), "untimed": untimed,
            "longest": longest and {"step": longest[0], "minutes": round(longest[1] / 60, 1)}}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "minutes":
        sys.exit("usage: python3 -m rpresolve.reviewlog minutes <project>/review/events.jsonl")
    print(json.dumps(minutes(sys.argv[2])))
