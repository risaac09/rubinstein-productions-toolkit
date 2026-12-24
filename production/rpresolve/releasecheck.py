"""
release-check: one READY or BLOCKED table over an upload folder. Read-only.

Per video file in the folder, flat or one destination subfolder deep (the delivery
layout <folder>/<destination key>/<files>; SHA256SUMS is the only other file read):
  sha       the file matches its SHA256SUMS line (manifest.sha256)
  name      the house rule (deliver.parse_name)
  stub      a ledger stub (deliver-check --ledger-row) says pass for this sha256
  approval  a gate approve or go line in the review log names it
            (delivercheck.find_approval); SKIP without a log
  ear_check the reviewer's logged ear check names this file's exact bytes
            (delivercheck.ear_check_row), so a re-render is owed again; SKIP without a log
  title     60 characters or fewer, unique, no [UPPER CASE] placeholder, and
            a row for the file in the titles TSV (file<TAB>title)
A title row for a file that is not in the folder is an orphan and FAILs.
A FAIL or a missing approval, ear check or stub BLOCKs; a SKIP does not.
A line of the review log or the stubs that cannot be read BLOCKs, named by number and never
quoted: it may be the hold that withdraws an approval. Nothing is deleted; whoever keeps that
file corrects the line in place, or gives a log that holds this release's own lines.
"""

import json
import os
import re

from rpresolve import deliver, delivercheck as dc, manifest as mf

SUMS = "SHA256SUMS"
TITLE_MAX = 60
PLACEHOLDER = re.compile(r"\[[A-Z][A-Z0-9 _-]*\]")
COLUMNS = ("sha", "name", "stub", "approval", "ear_check", "title")


class ReleaseError(RuntimeError):
    """An input cannot be read."""


def read_sums(folder, twice=None):
    """{file name: sha256} from SHA256SUMS ('<sha256>  <name>'); {} when absent.
    twice: a list that gets each name the file lists more than once."""
    path = os.path.join(folder, SUMS)
    out = {}
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    h, _, name = line.rstrip("\r\n").partition(" ")
                    name = name[1:] if name[:1] in (" ", "*") else name
                    if mf.SHA_RE.fullmatch(h.lower()):
                        name = name[2:] if name.startswith("./") else name
                        if name in out and twice is not None and name not in twice:
                            twice.append(name)
                        out[name] = h.lower()
    except (OSError, ValueError) as e:
        raise ReleaseError(f"cannot read {path}: {getattr(e, 'strerror', None) or 'not UTF-8 text'}")
    return out


def read_titles(path):
    """[(file, title)] from a TSV; blank, # and a leading 'file' header skipped."""
    try:
        with open(path, encoding="utf-8") as f:
            rows = [ln.rstrip("\r\n").split("\t", 1) for ln in f if ln.strip() and not ln.startswith("#")]
    except (OSError, ValueError) as e:
        raise ReleaseError(f"cannot read {path}: {getattr(e, 'strerror', None) or 'not UTF-8 text'}")
    if rows and rows[0][0].strip().lower() == "file":
        rows = rows[1:]
    return [(r[0].strip(), r[1].strip() if len(r) > 1 else "") for r in rows]


TWICE = " (SHA256SUMS, listed twice)"   # one name on two lines: neither is trusted
BROKEN = " (malformed)"  # a line of supplied evidence that cannot be read
DIFFERS = " (SHA256SUMS, sha differs)"  # a listed non-video file whose bytes changed


def read_stubs(path, bad=None):
    """{file name: last stub read} from a JSONL file or a folder of them (name order).
    bad: a list that gets "<file> line <n>" for each line that is not a stub."""
    out = {}
    try:
        files = ([os.path.join(path, n) for n in sorted(os.listdir(path))]
                 if os.path.isdir(path) else [path])
        files = [p for p in files if os.path.isfile(p) and not os.path.basename(p).startswith(".")]
        for p in files:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):
                        row = None
                    if isinstance(row, dict) and isinstance(row.get("file"), str):
                        out[row["file"]] = row
                    elif bad is not None:
                        bad.append(f"{os.path.basename(p)} line {n}")
    except (OSError, ValueError) as e:
        raise ReleaseError(f"cannot read {path}: {getattr(e, 'strerror', None) or 'not UTF-8 text'}")
    return out


def _title_problem(title, count):
    if not title:
        return "empty title"
    if len(title) > TITLE_MAX:
        return f"{len(title)} characters (max {TITLE_MAX})"
    m = PLACEHOLDER.search(title)
    if m:
        return f"placeholder {m.group(0)}"
    if count > 1:
        return "duplicate title"
    return None


def _videos(folder):
    """(video paths relative to folder, other entries): files at the top level and one
    destination subfolder down; anything else is reported, not checked."""
    names, other = [], []
    for n in sorted(os.listdir(folder)):
        p = os.path.join(folder, n)
        if n.startswith(".") or n == SUMS:
            continue
        if os.path.isdir(p):
            for m in sorted(os.listdir(p)):
                if m.startswith("."):
                    continue
                rel = f"{n}/{m}"
                is_video = os.path.isfile(os.path.join(p, m)) and os.path.splitext(m)[1].lower() in mf.VIDEO_EXTS
                (names if is_video else other).append(rel)
        elif os.path.splitext(n)[1].lower() in mf.VIDEO_EXTS:
            names.append(n)
        else:
            other.append(n)
    return names, other


def check(folder, titles, review_log=None, stubs=None):
    """(rows, orphans, verdict, other). rows: [{file, cells: {column: (status, note)}}]
    with status PASS, FAIL, BLOCK or SKIP; orphans: title or SHA256SUMS entries with no file, and unreadable evidence lines; other: files not checked."""
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise ReleaseError(f"{folder} is not a folder")
    names, other = _videos(folder)
    twice, broken = [], []
    sums, stub_rows = read_sums(folder, twice), (read_stubs(stubs, broken) if stubs else None)
    events = None
    if review_log:
        from rpresolve import tastedistill
        try:
            lines = []
            events = dc.gate_events(tastedistill.read_events(review_log, lines)[0])
            broken += [f"review log line {n}" for n in lines]
        except OSError as e:
            raise ReleaseError(f"cannot read {review_log}: {e.strerror}")
    by_file = {}
    for n, t in titles:
        by_file.setdefault(n, []).append(" ".join(t.split()))
    seen = {}
    for ts in by_file.values():
        for t in ts:
            seen[t.casefold()] = seen.get(t.casefold(), 0) + 1
    rows, used = [], set()   # used: the SHA256SUMS lines a video in the folder answered to
    for name in names:
        path, base = os.path.join(folder, name), os.path.basename(name)
        try:
            actual, cells = mf.sha256(path), {}
        except OSError as e:
            raise ReleaseError(f"cannot read {path}: {e.strerror}")
        key = name if name in sums else base   # its own path first; a bare name only when it has no line of its own
        want = sums.get(key)
        used.add(key)
        cells["sha"] = (("FAIL", "no SHA256SUMS file or line") if want is None else
                        ("PASS", "") if want == actual else ("FAIL", "does not match SHA256SUMS"))
        try:
            deliver.parse_name(base)
            cells["name"] = ("PASS", "")
        except deliver.NameRuleError as e:
            cells["name"] = ("FAIL", str(e))
        if stub_rows is None:
            cells["stub"] = ("SKIP", "--stubs not given")
        else:
            s = stub_rows.get(base)
            cells["stub"] = (("BLOCK", "no ledger stub") if s is None else
                             ("FAIL", "stub is not a pass") if s.get("check_status") != "pass" else
                             ("FAIL", "stub sha256 differs") if s.get("sha256") != actual else ("PASS", ""))
        if events is None:
            cells["approval"] = cells["ear_check"] = ("SKIP", "--review-log not given")
        else:
            line, why = dc.find_approval(events, path, actual)
            cells["approval"] = ("PASS", line.get("ts", "")) if line else ("BLOCK", why)
            ear = dc.ear_check_row(path, review_log, actual)
            cells["ear_check"] = ("PASS" if ear["status"] == dc.PASS else "BLOCK", ear["found"])
        ts = by_file.get(base)
        if not ts:
            cells["title"] = ("FAIL", "no title row")
        else:
            bad = [p for p in (_title_problem(t, seen[t.casefold()]) for t in ts) if p]
            if len(ts) > 1:
                bad.append("two title rows")
            cells["title"] = ("FAIL", "; ".join(bad)) if bad else ("PASS", "")
        rows.append({"file": name, "cells": cells})
    bases = {os.path.basename(n) for n in names}
    orphans = sorted(n for n in by_file if n not in bases)
    # A listed file that is not a video (a caption sidecar) is in the folder when _videos saw it:
    # its sha is checked like a video's. Only a listed file that is truly absent is gone.
    gone, differs = [], []
    for n in sorted(n for n in sums if n not in used):
        # the listed path itself when it is there; else every file of that name one folder down, all of which must match
        found = [o for o in other if o == n] or [o for o in other if os.path.basename(o) == n]
        found = [o for o in found if os.path.isfile(os.path.join(folder, o))]
        if not found:
            gone.append(n)
            continue
        try:
            ok = all(mf.sha256(os.path.join(folder, o)) == sums[n] for o in found)
        except OSError as e:
            raise ReleaseError(f"cannot read {n}: {e.strerror}")
        other = [o for o in other if o not in found]  # checked now, so not reported as unchecked
        if not ok:
            differs.append(n)
    states = {s for r in rows for s, _ in r["cells"].values()}
    verdict = ("READY" if rows and not orphans and not gone and not differs and not twice and not broken
               and not states & {"FAIL", "BLOCK"} else "BLOCKED")
    return rows, orphans + [f"{n} (SHA256SUMS)" for n in gone] + [n + DIFFERS for n in differs] + [n + TWICE for n in sorted(twice)] + [n + BROKEN for n in broken], verdict, other


def format_table(rows, orphans, verdict, other=()):
    lines = ["| file | " + " | ".join(COLUMNS) + " | verdict |", "|---|" + "---|" * (len(COLUMNS) + 1)]
    notes = []
    for r in rows:
        c = r["cells"]
        bad = any(s in ("FAIL", "BLOCK") for s, _ in c.values())
        lines.append(f"| {r['file']} | " + " | ".join(c[k][0] for k in COLUMNS)
                     + f" | {'BLOCKED' if bad else 'READY'} |")
        notes += [f"{r['file']}: {k}: {c[k][1]}" for k in COLUMNS if c[k][0] in ("FAIL", "BLOCK") and c[k][1]]
    notes += [f"{n}: listed but not in the folder (orphan)" for n in orphans if not n.endswith((DIFFERS, TWICE, BROKEN))]
    notes += [f"{n[:-len(BROKEN)]}: cannot be read; correct it in place, it may hold a later answer" for n in orphans if n.endswith(BROKEN)]
    notes += [f"{n[:-len(TWICE)]}: listed twice in SHA256SUMS" for n in orphans if n.endswith(TWICE)]
    notes += [f"{n[:-len(DIFFERS)]}: does not match SHA256SUMS" for n in orphans if n.endswith(DIFFERS)]
    notes += [f"{n}: not checked (not an mp4 or mov)" for n in other]
    if not rows:
        notes.append("no mp4 or mov files in the folder")
    return "\n".join(lines + [""] + notes + ["", verdict]) + "\n"
