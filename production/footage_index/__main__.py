"""footage_index: index a video archive and search it by description.

  python -m footage_index [--root DIR] index [--limit N] [--only PREFIX] [--lanes 6] [--retry-errors] [--card PATH]
  python -m footage_index rekey   [--apply]        # clip keys from the card records; dry run unless --apply
  python -m footage_index capture-times [--prefix P] [--apply]   # fill clips.captured_at from the files; dry run unless --apply
  python -m footage_index cameras                  # JSON: camera strings per card folder, writes nothing
  python -m footage_index embed   [--batch 32]
  python -m footage_index caption [--limit N] [--prefix PREFIX [--redo]]   # --redo replaces the captions under PREFIX: back the db up first
  python -m footage_index recaption-fts   # re-store captions (tag dedupe, FTS fields); no model
  python -m footage_index find "slow push-in on hands chopping herbs" [--include-client] [--fps-min 50]
                                  [--camera A7] [--project Outings] [--faces|--no-faces] [--limit 10] [--sheet DIR]
  python -m footage_index speech  TRANSCRIPT_DIR      # store the screened transcripts (see speech.py)
  python -m footage_index say     "words said" [--limit 10] [--include-client]
  python -m footage_index stats
  python -m footage_index shoot   Shoots/harvest-day [--refresh]
  python -m footage_index methods Shoots/harvest-day [--sheet DIR]
  python -m footage_index plan    punch-montage Shoots/harvest-day [--music PATH] [--swap SLOT [LETTER]]
  python -m footage_index plan    --variants 6 Shoots/harvest-day [--music PATH]
  python -m footage_index plan    punch-montage Shoots/river-walk --variants 4   # same method, different fills
  python -m footage_index plan    ... [--trim motion|centre] [--beats beats.json | --notes notes.json] [--state NAME] [--no-gate]
  python -m footage_index plan    METHOD PREFIX --variants 3 --avoid DIR   # DIR: another method's variants folder
  python -m footage_index gate    Shoots/river-walk [--json] [--sheet DIR] [--state NAME]
  python -m footage_index check   Shoots/river-walk PLAN_DIR [PLAN_DIR ...]   # exit 1 if a plan uses an excluded take or shot
  python -m footage_index check   Shoots/river-walk --shotlist FILE   # a hand-written shot list: exclude hits exit 1, gate flags warn
  python -m footage_index sheet   --prefix Shoots/river-walk --out DIR [--skip SUBSTR ...] [--per-clip 6] [--cols 8] [--rows 6] [--exclude FILE]   # default: the shoot's own exclude list
  python -m footage_index slots-sheet METHOD Shoots/river-walk [--state NAME]   # a lettered sheet per slot (10 slots or fewer)
  python -m footage_index compose     METHOD Shoots/river-walk PICKS.json       # {"1": "B", "2": "A"}: slot to letter
  python -m footage_index slots-sheet|compose|plan --swap ... [--variant v2 | --plan-dir PATH]   # act on a variants plan
  python -m footage_index story   Shoots/harvest-day [--state NAME] [--json]   # scenes, six story shapes, a mode, lettered options (every camera-original state unless --state)
  python -m footage_index story   Shoots/harvest-day --pick LETTER|SHAPE [--slots 8] [--music PATH] [--state NAME] [--trim motion|centre]
  python -m footage_index story   PREFIX [PREFIX ...] [--no-moves] ...   # several folders read as one shoot; --no-moves: joins without camera movement
"""
import argparse
import contextlib
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import config, roots as roots_mod, store

VIDEO = (".mov", ".mp4", ".m4v", ".mts", ".mxf", ".braw", ".avi", ".insv", ".mkv")
SKIP = tuple(config.get("skip_prefixes"))
STAGING = config.get("staging_prefix")
FILM = tuple(config.get("film_prefixes"))
MIN_BYTES = 5_000_000
SHRINK_MIN, SHRINK_SHARE = 20, 0.8  # a root with this many clips indexed that now finds under this share of them is refused
SOME_FAILED = 3  # index's exit status when it finished but could not sample some clips: they are errors, tried again next run
BLACK_LUMA = 0.03  # mean luma under this: no caption (the model gave black frames a shot size and mood tags)
LOG = config.get("log_file")


def log(msg):
    line = f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def _catalog_rows(path):
    """A line that is not path, bytes, mtime raises: a clip dropped here would read as a deleted one. Names the line number only."""
    n = 0
    with open(path, encoding="utf-8", errors="replace", newline="\n") as f:  # a Finder "Icon\r" file has a CR in its name
        for n, line in enumerate(f, 1):
            p = line.rstrip("\n").split("\t")
            try:
                row = p[0], int(p[1]), int(p[2]), p[3] if len(p) > 3 else ""
            except (IndexError, ValueError):
                raise ValueError(f"catalog line {n} is malformed") from None
            if not line.endswith("\n"):  # cut inside its last number a line still parses
                raise ValueError(f"catalog line {n} has no line end; the file may be cut short")
            yield row
    if not n:
        raise ValueError("the catalog is empty")


# folders no root's footage lives in; a catalog job skips the same ones
JUNK = {"#recycle", ".Trashes", ".Spotlight-V100", ".fseventsd", ".git", "node_modules", ".local-build", "ResolveCache"}


def _live_rows(root, errors=None, under=""):
    """A root with no catalog, or one folder in any root (under): walk it (read-only), skipping the folders the catalog skips and the root's own.
    A folder that cannot be listed or a video that cannot be read is appended to errors: the walk is then incomplete. Any other file is
    never looked at: a program at work beside the clips makes and removes its own. A link to a file is skipped, broken or not: its
    target is indexed where it lives, and a dead link is no sign of an unreadable share."""
    mount = root.mount
    for d, dirs, files in os.walk(os.path.join(mount, under), onerror=(errors.append if errors is not None else None)):
        rel_d = os.path.relpath(d, mount) + "/"
        rel_d = "" if rel_d == "./" else rel_d
        dirs[:] = [x for x in dirs if not (rel_d + x + "/").startswith(SKIP) and x not in JUNK
                   and not (root.skip_dirs and re.search(root.skip_dirs, x, re.I))
                   and (not root.include or any((rel_d + x + "/").startswith(i) or i.startswith(rel_d + x + "/") for i in root.include))]
        for n in files:
            if not n.lower().endswith(VIDEO) or n.startswith("._") or os.path.islink(os.path.join(d, n)):
                continue
            try:
                st = os.stat(os.path.join(d, n))
            except OSError as e:
                if errors is not None:
                    errors.append(e)
                continue
            if errors is not None and not os.access(os.path.join(d, n), os.R_OK):
                errors.append(PermissionError(n))  # stat works on a mode-000 file; a clip we cannot read is a gap
            yield os.path.relpath(os.path.join(d, n), mount), st.st_size, int(st.st_mtime), ""


def candidates(only=None, root=None, rows=None, errors=None):
    given = rows
    """Video rows of one root (paths inside it), non-staging copies first, a copy dropped only when its checksum matches a
    kept one of the same name and bytes. root None is the first root; a root with no catalog is walked live. Given rows
    (a card) are filtered by root's include and skip_dirs when root is given."""
    rows = []
    if given is None:
        root = root or roots_mod.load()[0]
    src = given if given is not None else _catalog_rows(root.catalog) if root.catalog else _live_rows(root, errors)
    for rel, size, mtime, sha in src:
        if not rel.lower().endswith(VIDEO) or rel.startswith(SKIP) or os.path.basename(rel).startswith("._"):
            continue
        if size < MIN_BYTES or (only and not rel.startswith(only)) or (root and not roots_mod.wanted(root, rel)):
            continue
        rows.append((rel, size, mtime, sha))
    # a "low res/" handoff beside its full-res original is the same take: index the original only
    full = {(os.path.dirname(r[0]), os.path.splitext(os.path.basename(r[0]))[0].lower()) for r in rows if "/low res/" not in r[0]}
    rows = [r for r in rows if "/low res/" not in r[0] or
            (os.path.dirname(r[0]).replace("/low res", ""), os.path.splitext(os.path.basename(r[0]))[0].lower()) not in full]
    rows.sort(key=lambda r: (bool(STAGING) and r[0].startswith(STAGING), r[0]))
    # a copy folds into the first one kept (non-staging first) only when both carry the same checksum: the same name and
    # byte count can hold different pictures, so an unhashed pair keeps both
    seen, out = {}, []
    for r in rows:
        k = (r[1], os.path.basename(r[0]).lower())
        if r[3] and r[3] in seen.get(k, ()):
            continue
        seen.setdefault(k, set()).add(r[3])
        out.append(r)
    return out


def _on_disk(relpath, rts):
    """Whether a stored clip's file is still there. Raises OSError when that cannot be told: os.path.exists answers False to a
    refused or failed read too, which would pass for a deletion."""
    err = None
    for p in roots_mod.local_paths(relpath, rts):
        try:
            os.stat(p)
            return True
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as e:
            err = e
    if err:
        raise err
    return False


def _same_file(rel, twin, rts):
    """True when two stored paths that differ only in letter case or Unicode form are one file: a rename on a disk that ignores case."""
    return any(os.path.exists(p) and os.path.exists(q) and os.path.samefile(p, q)
               for p, q in zip(roots_mod.local_paths(rel, rts), roots_mod.local_paths(twin, rts)))


VOLUMES = "/Volumes"  # where macOS mounts disks and shares


def _unmounted(mount):
    """True for a path under /Volumes whose top folder is an ordinary folder: what a dropped volume leaves behind."""
    p = os.path.realpath(mount)
    top = os.path.join(VOLUMES, os.path.relpath(p, VOLUMES).split(os.sep)[0])
    return p.startswith(VOLUMES + os.sep) and os.stat(top).st_dev == os.stat(VOLUMES).st_dev


def _mount_ids(rts):
    """Which folder each root's mount is now; another answer after the scan means the volume was swapped or dropped during it."""
    return [(os.stat(r.mount).st_dev, os.stat(r.mount).st_ino) for r in rts]


def _mount_problem(rts):
    """Why a root cannot be scanned now, or None. Asked before the scan and again after it: a volume that dropped in between
    answers "no such file" for everything on it, even when something is left in its mount folder."""
    req = config.get("required_folder")
    for r in rts:
        if not os.path.isdir(r.mount) or not os.listdir(r.mount):
            return f"{r.name}: {r.mount} is missing or empty (is the volume mounted?)"
        if _unmounted(r.mount):
            return f"{r.name}: {r.mount} is a folder left on this disk, not a mounted volume"
        if req and r is rts[0] and not os.path.isdir(os.path.join(r.mount, req)):
            return f"{r.name}: {r.mount} has no {req!r} folder; refusing to index (wrong mount?)"
    return None


def cmd_index(a):
    rts = roots_mod.load()
    if a.card:
        return _index_card(a, rts)
    for r in rts:
        if not r.mount:
            sys.exit(roots_mod.NO_ROOT)
    if why := _mount_problem(rts):
        sys.exit(why)
    ids = _mount_ids(rts)
    c = store.connect()
    if store.needs_migration(c):
        sys.exit("footage.db predates clip_key: run `python -m footage_index migrate` first")
    # a full walk of every root; --only narrows what is sampled, never what counts as present
    allrows, where, short = [], {}, []
    before = Counter(roots_mod.split(r[0], rts)[0].name for r in c.execute("SELECT relpath FROM clips"))
    for r in rts:
        errs = []
        try:
            found = candidates(root=r, errors=errs)
        except (OSError, ValueError) as e:
            short.append(f"{r.name}: " + (str(e) if isinstance(e, ValueError) else f"listing not read ({type(e).__name__})"))
            continue
        if not found and not r.catalog:
            sys.exit(f"{r.name}: nothing under {r.mount}; refusing to prune a live-walked root against an empty walk")
        if errs:  # an access error cannot establish that anything was deleted
            short.append(f"{r.name}: {len(errs)} folder(s) or file(s) could not be read")
        short += [f"{r.name}: its {inc!r} subtree is missing" for inc in r.include if not os.path.isdir(os.path.join(r.mount, inc))]
        if before[r.name] >= SHRINK_MIN and len(found) < SHRINK_SHARE * before[r.name] and not getattr(a, "allow_shrink", False):
            short.append(f"{r.name}: {len(found)} clip(s) found against {before[r.name]} indexed (rerun with --allow-shrink if that is a clean-up)")
        for rel, size, mtime, sha in found:
            q = roots_mod.qualify(r, rel, rts)
            allrows.append((q, size, mtime, sha))
            where[q] = (r, rel)
    present = {q for q, *_ in allrows}
    # a row the candidate rules no longer pick (a low res twin, a skipped folder), or that the listing missed, but whose file is
    # still there keeps its place and captions: only a file that is gone is re-pointed or pruned
    fold = lambda s: unicodedata.normalize("NFC", s).casefold()
    twins, held, unknown = {fold(q): q for q in present}, set(), 0
    for (rel,) in c.execute("SELECT relpath FROM clips").fetchall() if not short else ():
        if rel not in present:
            try:
                if _on_disk(rel, rts) and not (fold(rel) in twins and _same_file(rel, twins[fold(rel)], rts)):
                    held.add(rel)
            except OSError:
                unknown += 1
    if unknown:
        short.append(f"{unknown} indexed clip(s) could not be checked on disk")
    short += [f"{r.name}: its {inc!r} subtree went away during the scan" for r in rts for inc in r.include
              if not short and not os.path.isdir(os.path.join(r.mount, inc))]
    if why := _mount_problem(rts):
        short.append(why)
    elif _mount_ids(rts) != ids:
        short.append("a root's volume changed during the scan")
    if short:
        sys.exit("index: incomplete scan, nothing re-pointed or pruned: " + "; ".join(short))
    if a.retry_errors:  # a decode fix landed: give every error and undecodable clip another go
        n = c.execute("UPDATE clips SET status='new', error=NULL WHERE status IN ('error','undecodable')").rowcount
        c.commit()
        log(f"index: {n} error clip(s) reset for retry")
    log(f"index: re-pointed {store.repoint(c, present | held, [(q, s_, m, os.path.join(where[q][0].mount, where[q][1])) for q, s_, m, _ in allrows])} moved clip(s)")
    store.commit(c)
    todo = []
    for rel, size, mtime, _sha in allrows:
        if a.only and not rel.startswith(a.only):
            continue
        # size:mtime, not sha: a catalog may fill sha in over time and a key change would redo the clip
        cid, _changed = store.upsert_clip(c, rel, f"{size}:{mtime}", size, mtime, os.path.join(where[rel][0].mount, where[rel][1]),
                                          **dict(zip(("client", "project"), store.placement(rel))))
        if c.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] not in ("done", "undecodable"):
            todo.append((cid, rel))
    if not a.only:
        for r in c.execute("SELECT id, relpath FROM clips").fetchall():  # kept rows follow the current policy too
            if r["relpath"] in held:
                store.refresh_placement(c, r["id"], r["relpath"])
        log(f"index: pruned {store.prune(c, present | held)} clip(s) no longer under a root; {len(held)} kept (file still there, not a candidate)")
    store.commit(c)
    if _sample(c, todo, where, a):
        sys.exit(SOME_FAILED)


def _ollama_up():
    import urllib.request
    try:
        urllib.request.urlopen(config.get("ollama_url") + "/api/tags", timeout=3).read()
        return True
    except OSError:
        return False


def _index_card(a, rts):
    """index --card PATH: index, embed and caption one card folder under any root. No prune and no re-point: a card is
    added to, never subtracted from. Captions only when Ollama answers; the card is indexed and embedded either way."""
    path = os.path.abspath(os.path.expanduser(a.card))
    hit = next(((r, base) for r in rts for base in (r.mount, r.volume) if path == base or path.startswith(base + "/")), None)
    if not hit or not os.path.isdir(path):
        sys.exit(f"{a.card}: not a folder under a configured root ({', '.join(f'{r.name} {r.mount}' for r in rts)})")
    root, base = hit
    inner = os.path.relpath(path, base)
    prefix = "" if inner == "." else inner + "/"
    unread = []
    walked = list(_live_rows(root, unread, inner))
    c = store.connect()
    if store.needs_migration(c):
        sys.exit("footage.db predates clip_key: run `python -m footage_index migrate` first")
    where, todo = {}, []
    for rel, size, mtime, _sha in candidates(rows=walked, root=root):  # the root's include and skip_dirs, as weekly applies them
        q = roots_mod.qualify(root, rel, rts)
        where[q] = (root, rel)
        cid, _ = store.upsert_clip(c, q, f"{size}:{mtime}", size, mtime, os.path.join(root.mount, rel),
                                   **dict(zip(("client", "project"), store.placement(q))))
        if c.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] not in ("done", "undecodable"):
            todo.append((cid, q))
    store.commit(c)
    log(f"index --card: {len(where)} clip(s) under {path}, {len(todo)} new")
    errs = _sample(c, todo, where, a)
    qprefix = roots_mod.qualify(root, prefix, rts)
    gaps = _embed(argparse.Namespace(batch=32, prefix=qprefix))
    if _ollama_up():
        cmd_caption(argparse.Namespace(limit=None, every=3, prefix=qprefix))
    else:
        log(f"index --card: captions skipped, Ollama is not answering on {config.get('ollama_url')}; the card is indexed")
    if unread or errs or gaps:
        sys.exit("index --card: " + "; ".join([f"{len(unread)} folder(s) or file(s) could not be read"] * bool(unread)
                                              + [f"{errs} clip(s) could not be sampled, run it again to retry them"] * bool(errs)
                                              + [f"embedding incomplete, {gaps} shot(s) still without a vector"] * bool(gaps)))


def _sample(c, todo, where, a):
    """Sample each clip and store its shots; returns how many failed."""
    from . import sample
    todo = todo[: a.limit] if a.limit else todo
    log(f"index: {len(todo)} clip(s) to sample, {a.lanes} lanes")
    t0, done, errs = time.time(), 0, 0
    with ThreadPoolExecutor(a.lanes) as pool:
        futs = {pool.submit(sample.process, where[rel][0].mount, where[rel][1], cid): (cid, rel) for cid, rel in todo}
        for fut in as_completed(futs):
            cid, rel = futs[fut]
            try:
                meta, shots = fut.result()
                gone = meta.pop("undecodable", None)
                store.drop_shots(c, cid)
                for s in shots:
                    store.add_shot(c, cid, s["t"], s["t_in"], s["t_out"], s["thumb"], s["motion"], s["faces"],
                                   s["face_max"], s["luma"])
                store.set_clip(c, cid, status="done" if shots else "undecodable", error=None if shots else gone,
                               indexed_at=datetime.datetime.now().isoformat(timespec="seconds"), **meta)
                done += 1
            except Exception as e:  # one bad file never stops the run
                store.set_clip(c, cid, status="error", error=f"{type(e).__name__}: {e}"[:500])
                errs += 1
            store.commit(c)
            if (done + errs) % 25 == 0:
                log(f"index: {done + errs}/{len(todo)} ({errs} errors), {time.time() - t0:.0f}s")
    log(f"index: finished {done} ok, {errs} errors in {time.time() - t0:.0f}s; {store.stats(c)}")
    return errs


def _restore(bak, path):
    """Through SQLite, never by swapping the file: a reader in another process may have it open, and closing that connection
    would write the changes being undone back over a swapped file."""
    with contextlib.closing(sqlite3.connect(bak)) as src, contextlib.closing(sqlite3.connect(path, timeout=60)) as dst:
        src.backup(dst)


def cmd_migrate(a):
    """Add clip_key to an existing footage.db. Backs the file up first and restores it if the row counts move."""
    path = store.DB
    bak = f"{path}.bak-{a.date}"
    if os.path.exists(bak):
        sys.exit(f"{bak} exists; move it aside first")
    count = lambda c: {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("clips", "shots", "captions")}
    c = store.connect(readonly=True)
    before = count(c)
    c.close()
    src = sqlite3.connect(path)  # the online backup API, so a WAL file beside the db is carried into the copy
    dst = sqlite3.connect(bak)
    src.backup(dst)
    dst.close(); src.close()
    print(f"backup {bak}\nbefore {before}")
    c = store.connect()
    try:
        store.migrate(c)
        after = count(c)
    except Exception:
        c.close()
        _restore(bak, path)
        raise
    c.close()
    print(f"after  {after}")
    if after != before:
        _restore(bak, path)
        sys.exit(f"counts moved, restored {bak}")
    print("migrate: counts equal")


def _abspath_of(relpath):
    r, rel = roots_mod.split(relpath)
    return os.path.join(r.mount, rel) if os.path.isdir(r.mount) and os.listdir(r.mount) else None


def cmd_rekey(a):
    """Re-derive every clip's clip_key from the card records now beside the footage folders. Dry run unless --apply: it prints
    the counts and examples. --apply backs the db up first, changes only clips.clip_key, and restores the copy if the row
    counts of clips, shots, vectors or captions move."""
    c = store.connect(readonly=not a.apply)
    if store.needs_migration(c):
        sys.exit("footage.db predates clip_key: run `python -m footage_index migrate` first")
    plan = store.rekey_plan(c, _abspath_of)
    total = c.execute("SELECT count(*) FROM clips").fetchone()[0]
    form = lambda k: (k or "none").split(":", 1)[0]
    moves = {}
    for _id, _rel, old, new in plan:
        moves[f"{form(old)} -> {form(new)}"] = moves.get(f"{form(old)} -> {form(new)}", 0) + 1
    print(json.dumps({"clips": total, "would_change": len(plan), "unchanged_or_unreadable": total - len(plan), "by_form": moves,
                      "examples": [{"relpath": r, "old": o, "new": n} for _i, r, o, n in plan[:10]],
                      "applied": False if not a.apply else None}, indent=1))
    if not a.apply:
        print("dry run: nothing written; --apply to write")
        return
    bak = f"{store.DB}.bak-rekey-{a.date}"
    if os.path.exists(bak):
        sys.exit(f"{bak} exists; move it aside first")
    count = lambda: {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("clips", "shots", "vec_shots", "captions")}
    before = count()
    dst = sqlite3.connect(bak)
    with contextlib.closing(sqlite3.connect(store.DB)) as src:  # closed now: left to gc, it checkpoints its WAL onto a restore
        src.backup(dst)
    dst.close()
    print(f"backup {bak}\nbefore {before}")
    try:
        c.executemany("UPDATE clips SET clip_key=? WHERE id=?", [(new, i) for i, _r, _o, new in plan])
        c.commit()
        after = count()
    except Exception:
        c.close()
        _restore(bak, store.DB)
        raise
    print(f"after  {after}")
    if after != before:
        c.close()
        _restore(bak, store.DB)
        sys.exit(f"counts moved, restored {bak}")
    print(f"rekey: {len(plan)} clip key(s) updated, counts equal")


def cmd_capture_times(a):
    """Fill clips.captured_at and captured_from (sample.capture_time) for the clips that have none and whose file can be
    reached. Dry run unless --apply: it prints the counts by source and writes nothing. --apply backs the db up first,
    writes only those two columns, and restores the copy if the row counts of clips, shots or captions move. A second run
    finds nothing left to write (a file that gave no time is read again and still gives none)."""
    c = store.connect(readonly=not a.apply)
    try:
        _capture_times(a, c)
    finally:  # closed on every path: a connection left open holds the WAL a later restore would replace
        c.close()


def _capture_times(a, c):
    from . import sample, search
    prefix = search.shoot_prefix(a.prefix, c) if a.prefix else ""
    have = store.capture_times(c, prefix)
    todo = [(r["id"], p) for r in c.execute("SELECT id, relpath FROM clips WHERE substr(relpath, 1, ?) = ? ORDER BY id",
                                            (len(prefix), prefix)).fetchall()
            if r["id"] not in have and (p := _abspath_of(r["relpath"])) and os.path.exists(p)]
    total = c.execute("SELECT count(*) FROM clips WHERE substr(relpath, 1, ?) = ?", (len(prefix), prefix)).fetchone()[0]
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda x: sample.capture_time(x[1]), todo))
    plan = [(t, src, cid) for (cid, _p), (t, src) in zip(todo, got) if t is not None]
    by = {src: sum(1 for _t, s_, _c in plan if s_ == src) for src in ("container", "name")}
    bak = f"{store.DB}.bak-capture-times-{a.date}"
    if a.apply and plan and os.path.exists(bak):  # refused before the summary, so it never says applied over a refusal
        sys.exit(f"{bak} exists; move it aside first, or pass another --date")
    print(json.dumps({"clips": total, "already_set": len(have), "unreachable": total - len(have) - len(todo), **by,
                      "no_time_in_file": len(todo) - len(plan), "applied": bool(a.apply and plan)}, indent=1))
    if not a.apply:
        print("dry run: nothing written; --apply to write")
        return
    if not plan:
        print("capture-times: nothing to write")
        return
    count = lambda: {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("clips", "shots", "captions")}
    before = count()
    dst = sqlite3.connect(bak)
    with contextlib.closing(sqlite3.connect(store.DB)) as src:  # closed now: left to gc, it checkpoints its WAL onto a restore
        src.backup(dst)
    dst.close()
    print(f"backup {bak}\nbefore {before}")
    try:
        c.executemany("UPDATE clips SET captured_at=?, captured_from=? WHERE id=? AND captured_at IS NULL", plan)
        c.commit()
        after = count()
    except BaseException:  # Ctrl-C too: a half-applied run goes back to the backup
        c.close()
        _restore(bak, store.DB)
        raise
    print(f"after  {after}")
    if after != before:
        c.close()
        _restore(bak, store.DB)
        sys.exit(f"counts moved, restored {bak}")
    print(f"capture-times: {len(plan)} clip(s) updated, counts equal")


def _stretch(thumb, width, height):
    """How much wider than the coded picture a stored thumbnail is drawn (1.0 plain, 1.5 desqueezed 1.5x), or None."""
    from PIL import Image
    try:
        with Image.open(thumb) as im:
            tw, th = im.size
    except OSError:
        return None
    return (tw / th) * height / width if width and height and th else None


def cmd_refresh_squeeze(a):
    """Redraw thumbnails (and re-embed those shots) whose desqueeze no longer matches the card record's answer, and the
    reverse (a record of 1 over thumbnails drawn from a file tag). Keeps clips, shots, times and captions. Dry run unless
    --apply; --apply backs the db up to --backup first and restores it if the clip, shot or caption counts move."""
    from concurrent.futures import ThreadPoolExecutor
    from . import sample
    c = store.connect(readonly=not a.apply)
    clips = c.execute("SELECT id, relpath, profile, fps, width, height FROM clips WHERE status='done'").fetchall()
    thumbs = {r["clip_id"]: r["thumb"] for r in c.execute("SELECT clip_id, thumb FROM shots GROUP BY clip_id")}

    def look(r):
        p = _abspath_of(r["relpath"])
        if p is None or not os.path.exists(p):
            return r, "unreadable", None, None
        target = sample.desqueeze_factor(p) or 1.0
        w, h = (r["width"], r["height"]) if r["width"] else sample.braw_size(p) if p.lower().endswith(".braw") else (None, None)
        have = _stretch(thumbs.get(r["id"], ""), w, h)
        if have is None or not 0.9 <= have <= 2.3:  # no thumbnail, or a rotated source whose coded aspect says nothing
            return r, "skipped", target, have
        if abs(have / target - 1) <= 0.03:
            return r, "ok", target, have
        if target <= 1:  # redraw plain only what a file tag explains (thumbnails drawn at the tag): other stretch is not ours to touch
            tag = sample.file_tag_factor(p)
            return r, ("redraw" if tag and abs(have / tag - 1) <= 0.03 else "unexplained"), target, have
        return r, "redraw", target, have
    with ThreadPoolExecutor(8) as pool:
        seen = list(pool.map(look, clips))
    todo = [(r, t, h) for r, s, t, h in seen if s == "redraw"]
    tally = {}
    for _r, s, _t, _h in seen:
        tally[s] = tally.get(s, 0) + 1
    shots = {r["id"]: c.execute("SELECT id, t, thumb FROM shots WHERE clip_id=? ORDER BY t", (r["id"],)).fetchall() for r, _t, _h in todo}
    summary = {"clips_examined": len(seen), **tally,
               "to_desqueezed": sum(t > 1 for _r, t, _h in todo), "to_plain": sum(t <= 1 for _r, t, _h in todo),
               "shots_to_redraw": sum(len(v) for v in shots.values()),
               "examples": [{"relpath": r["relpath"], "target": t, "stored": round(h, 2)} for r, t, h in todo[:6]]}
    print(json.dumps(summary, indent=1))
    if not a.apply:
        print("dry run: nothing written; --apply to write")
        return
    if os.path.exists(a.backup):
        sys.exit(f"{a.backup} exists; move it aside first")
    count = lambda: {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("clips", "shots", "vec_shots", "captions")}
    before = count()
    dst = sqlite3.connect(a.backup)
    with contextlib.closing(sqlite3.connect(store.DB)) as src:  # closed now: left to gc, it checkpoints its WAL onto a restore
        src.backup(dst)
    dst.close()
    print(f"backup {a.backup}\nbefore {before}")
    from . import embed
    redrawn_clips = redrawn_shots = 0
    try:
        def draw(item):
            r, t, _h = item
            p = _abspath_of(r["relpath"])
            return r, sample.redraw(p, [(s["id"], s["t"], s["thumb"]) for s in shots[r["id"]]], r["profile"], r["fps"], t if t > 1 else None)
        with ThreadPoolExecutor(a.lanes) as pool:
            for r, ids in pool.map(draw, todo):
                paths = {s["id"]: s["thumb"] for s in shots[r["id"]]}
                for i in range(0, len(ids), 32):
                    chunk = ids[i:i + 32]
                    for sid, v in zip(chunk, embed.images([paths[x] for x in chunk])):
                        store.set_vector(c, sid, v)
                c.commit()
                redrawn_clips += bool(ids)
                redrawn_shots += len(ids)
        after = count()
    except BaseException:  # Ctrl-C too: a half-applied run goes back to the backup
        c.close()
        _restore(a.backup, store.DB)
        raise
    print(f"redrawn {redrawn_clips} clip(s), {redrawn_shots} shot(s); after {after}")
    if {k: after[k] for k in ("clips", "shots", "captions")} != {k: before[k] for k in ("clips", "shots", "captions")}:
        c.close()
        _restore(a.backup, store.DB)
        sys.exit(f"counts moved, restored {a.backup}")
    print("refresh-squeeze: counts equal")


def cmd_cameras(a):
    """JSON: per card folder, the distinct camera strings (exif Make and Model, as detect read them) the index holds for its
    clips. Writes nothing. A card folder is the one with a record beside it, else a <CAM>-<id6> folder name."""
    from . import cards
    c = store.connect(readonly=True)
    out, loose = {}, 0
    for r in c.execute("SELECT relpath, camera FROM clips WHERE camera IS NOT NULL AND camera != ''"):
        p = _abspath_of(r["relpath"])
        folder = cards.folder_of(p) if p else None
        if folder:
            root, rel = roots_mod.split(r["relpath"])
            name = roots_mod.qualify(root, os.path.relpath(folder, root.mount))
        else:
            parts = store.split_rel(r["relpath"]).split("/")
            i = next((i for i in range(len(parts) - 2, -1, -1) if store.CARD_DIR.match(parts[i])), None)
            if i is None:
                loose += 1
                continue
            name = "/".join(parts[:i + 1])
        out.setdefault(name, set()).add(r["camera"])
    print(json.dumps({"cards": {k: sorted(v) for k, v in sorted(out.items())}, "clips_not_in_a_card": loose}, indent=1))


def cmd_embed(a):
    if gaps := _embed(a):
        sys.exit(f"embed: incomplete, {gaps} shot(s) still without a vector")


def _embed(a):
    """Embed every shot that has no vector; returns how many still have none."""
    from . import embed
    c = store.connect()
    pre = getattr(a, "prefix", None)
    rows = c.execute("SELECT id, thumb FROM shots WHERE id NOT IN (SELECT shot_id FROM vec_shots)"
                     + (" AND clip_id IN (SELECT id FROM clips WHERE substr(relpath, 1, ?) = ?)" if pre else ""),
                     (len(pre), pre) if pre else ()).fetchall()
    log(f"embed: {len(rows)} shot(s)")
    t0, written, missing, unreadable, dropped = time.time(), 0, 0, 0, 0
    for i in range(0, len(rows), a.batch):
        batch = rows[i:i + a.batch]
        chunk = [r for r in batch if os.path.exists(r["thumb"])]
        missing += len(batch) - len(chunk)
        if not chunk:
            continue
        try:
            vecs = embed.images([r["thumb"] for r in chunk])
        except (OSError, SyntaxError):  # PIL's errors for a picture it cannot read: leave out that one, not the batch
            good = [r for r in chunk if embed.readable(r["thumb"])]
            if len(good) == len(chunk):
                raise
            unreadable += len(chunk) - len(good)
            if not good:
                continue
            chunk, vecs = good, embed.images([r["thumb"] for r in good])
        if len(vecs) != len(chunk):  # which picture got no vector is unknown, so none of the batch is stored
            dropped += len(chunk)
            continue
        for r, v in zip(chunk, vecs):
            store.set_vector(c, r["id"], v)
        c.commit()
        written += len(chunk)
    log(f"embed: done in {time.time() - t0:.0f}s; {len(rows)} asked, {written} written, {missing} without a thumbnail, "
        f"{unreadable} with an unreadable one, {dropped} in a short batch; {store.stats(c)}")
    return missing + unreadable + dropped


def cmd_caption(a):
    from . import caption
    c = store.connect()
    # every 3rd keyframe of a clip (about one per 12 s): Qwen-VL runs ~3-4 s a shot here, SigLIP covers the rest
    pre, redo = getattr(a, "prefix", None), getattr(a, "redo", False)
    if redo and not pre:
        sys.exit("caption --redo needs --prefix: it replaces every caption under that prefix")
    q = ("SELECT id, thumb, (SELECT relpath FROM clips WHERE clips.id = clip_id) AS relpath"
         " FROM (SELECT *, row_number() OVER (PARTITION BY clip_id ORDER BY t) - 1 AS n FROM shots)"
         f" WHERE n % {int(a.every)} = 0"
         f" AND (luma IS NULL OR luma >= {BLACK_LUMA})"  # a black frame gets no caption and no model call
         + ("" if redo else " AND id NOT IN (SELECT shot_id FROM captions)")
         + (" AND clip_id IN (SELECT id FROM clips WHERE substr(relpath, 1, ?) = ?)" if pre else "") + " ORDER BY clip_id, t")
    rows = c.execute(q + (f" LIMIT {int(a.limit)}" if a.limit else ""), (len(pre), pre) if pre else ()).fetchall()
    log(f"caption: {len(rows)} shot(s) with {caption.MODEL}")
    if rows:
        try:
            caption.check()
        except RuntimeError as e:
            sys.exit(f"caption: stopped before any frame was sent: {e}")
    t0, errs = time.time(), 0
    for n, r in enumerate(rows, 1):
        try:
            store.set_caption(c, r["id"], caption.caption(r["thumb"], film=r["relpath"].startswith(FILM)), caption.MODEL)
        except Exception as e:
            errs += 1
            # the type and HTTP status only: an exception's text can carry a media path
            log(f"caption: shot {r['id']} failed: {type(e).__name__}" + (f" {e.code}" if hasattr(e, "code") else ""))
        if n % 50 == 0:
            c.commit()
            log(f"caption: {n}/{len(rows)}, {(time.time() - t0) / n:.2f}s/shot")
    c.commit()
    log(f"caption: done, {errs} errors; {store.stats(c)}")
    if errs:  # a partial run is not a success: the wrapper must see it
        sys.exit(f"caption: {errs} of {len(rows)} shot(s) failed")


def cmd_recaption_fts(a):
    """Re-store every caption through set_caption (tag dedupe, current FTS fields); no model call."""
    c = store.connect()
    rows = c.execute("SELECT shot_id, data, model FROM captions").fetchall()
    for r in rows:
        store.set_caption(c, r["shot_id"], json.loads(r["data"]), r["model"])
    c.commit()
    log(f"recaption-fts: {len(rows)} caption(s) re-stored; {store.stats(c)}")


def _client_args(s):
    """Restricted (client) footage is out by default; --include-client asks for it. --no-client, the old opt-out, still parses."""
    s.add_argument("--include-client", dest="client", action="store_true", default=False)
    s.add_argument("--no-client", dest="client", action="store_false")


def cmd_find(a):
    from . import search
    c = store.connect(readonly=True)
    res = search.find(c, a.query, limit=a.limit, client=a.client, fps_min=a.fps_min, camera=a.camera,
                      project=a.project, faces=a.faces, moving=a.moving)
    for i, r in enumerate(res, 1):
        cap = r["caption"] or {}
        print(f"{i:2d}. {r['relpath']}  @{r['t_in']:.1f}-{r['t_out']:.1f}s  {r['camera'] or '?'} {r['profile'] or ''} "
              f"{(r['fps'] or 0):.0f}fps  score {r['score']}\n    {cap.get('subject', '')} | {cap.get('action', '')} | "
              f"{cap.get('shot_size', '')} {cap.get('camera_move', '')}\n    thumb {r['thumb']}")
    if a.json:
        print(json.dumps(res, indent=1, default=str))
    if a.sheet and res:
        subprocess.run([config.get("tools_python"), "-m", "rpstills", "absheet",
                        *[r["thumb"] for r in res[:9]], "--out", a.sheet, "--seed", str(int(time.time()) % 10000)],
                       cwd=config.PRODUCTION, check=True)
        with open(os.path.join(a.sheet, "results.json"), "w") as f:
            json.dump(res, f, indent=1, default=str)
        print(f"sheet: {a.sheet}/sheet.jpg (key sealed beside it)")


def cmd_speech(a):
    from . import speech
    c = store.connect()
    clips, segs, orphans, unscreened = speech.ingest(c, a.folder)
    c.commit()
    log(f"speech: {segs} segment(s) from {clips} clip(s); {orphans} transcript(s) match no indexed clip; "
        f"{unscreened} not screened, skipped")


def cmd_say(a):
    from . import speech
    for r in speech.say(store.connect(readonly=True), a.query, a.limit, a.client):
        print(f"{r['relpath']}  @{r['t_in']:.1f}-{r['t_out']:.1f}s  {r['text']}")


def cmd_shoot(a):
    from . import shoot
    p = shoot.profile(store.connect(), a.prefix, refresh=a.refresh)
    print(f"{p['prefix']}: {p['clips']} clips, {p['shots']} shots, {p['vectors']} vectors, {p['captions']} captions; "
          f"fps {p['fps_mix']}, moving {p['moving_share']:.0%}, faces {p['faces_share']:.0%}, dark {p['dark_share']:.0%}")
    for t, v in p["tags"].items():
        print(f"  {t:9s} {v['strength']:.2f}  {'; '.join(v['evidence'][:2])}")
    if a.json:
        print(json.dumps(p, indent=1))


def cmd_methods(a):
    from . import edit
    res = edit.rank(store.connect(), a.prefix)
    if not res["methods"]:
        sys.exit(f"no methods in {edit.METHODS}")
    for i, m in enumerate(res["methods"], 1):
        print(f"{i}. {m['id']}  {m['name']}  score {m['score']} (tags {m['tag_score']}, slots {m['slot_cover']:.0%})\n"
              f"   {m['summary']}")
        for t in m["thumbs"]:
            print(f"   slot {t['slot']} {t['role']}: sim {t['sim']}  {t['thumb']}")
    if a.sheet:
        letters = edit.method_sheet(res["methods"], a.sheet)
        print(f"sheet: {a.sheet}/sheet.jpg  " + ", ".join(f"{k}={v}" for k, v in sorted(letters.items())))


def cmd_gate(a):
    from . import edit, gate as G
    g = edit.build_gate(store.connect(readonly=True), a.prefix, a.state)
    s = g.summary()
    s["gate"] = G.counts(s)
    print(f"{s['prefix']}: {s['shots']} shots, {s['unique']} after one colour state and one copy per take, {s['passes']} pass (colour state {s['state']})")
    for why, n in s["rejects"].items():
        print(f"  {why:12s} {n}")
    for why, n in s["flags"].items():
        print(f"  flagged {why:12s} {n} (still pass, ranked lower)")
    if s["gate"]["warning"]:
        print(f"warning: {s['gate']['warning']}")
    for k, v in s["states"].items():
        print(f"  state {k}: {v['shots']} shots, {v['unique']} unique" + (f", {v['gated']} pass" if v["gated"] is not None else ""))
    if a.sheet:
        print("sheet:", g.sheet(os.path.join(a.sheet, "gate.jpg")))
    if a.json:
        print(json.dumps(s, indent=1))


def cmd_check(a):
    from . import edit
    if not a.plans and not a.shotlist:
        raise ValueError("give a PLAN_DIR, a --shotlist FILE, or both")
    c, bad, notes = store.connect(readonly=True), [], []
    if a.shotlist:
        bad, notes = edit.check_shotlist(c, a.prefix, a.shotlist)
        print("\n".join(f"warning: {w}" for w in notes))
        if bad:
            sys.exit("\n".join(bad) + f"\n{len(bad)} shot(s) use footage the exclude list rules out")
        print(f"{a.shotlist}: no excluded shots, {len(notes)} warning(s)")
    bad = edit.check(c, a.prefix, a.plans) if a.plans else []
    if bad:
        skipped = sum(b.endswith("not checked") for b in bad)  # a plan that could not be read is a line, not a span
        music = sum(": music " in b and not b.endswith("not checked") for b in bad)  # the music file: missing, unreadable or excluded
        sys.exit("\n".join(bad) + f"\n{len(bad) - skipped - music} span(s) use footage the exclude list rules out or open a window the previous shot cannot play under; "
                 f"{music} music file problem(s); {skipped} plan(s) not checked")
    if a.plans:
        print(f"{len(a.plans)} plan(s) clean against {edit.exclude_path(a.prefix)}")


def cmd_sheet(a):
    from . import sheet
    r = sheet.make(store.connect(readonly=True), a.prefix, a.out, skip=a.skip, per_clip=a.per_clip, cols=a.cols, rows=a.rows, exclude=a.exclude)
    for p in r["sheets"]:
        print(p)
    print(f"{r['clips']} clip(s), {r['cells']} cell(s), {len(r['sheets'])} sheet(s) in {a.out}; cells in {a.out}/sheets.json")


def _print_gate(k):
    """A gate's counts (gate.counts), as every command that applies the gate prints them."""
    from . import gate
    if k:
        print("\n".join(gate.tell(k)))


def _print_fills(fills, d, wrote):
    _print_gate(fills.get("gate"))
    for s in fills["slots"]:
        print(f"{s['slot']:2d}. {s['role']:14s} " + (f"{s['relpath']}  {s['in_s']:.2f}-{s['out_s']:.2f}s  sim {s['sim']}"
                                                   if s.get("path") else f"UNFILLED: {s['unfilled']}"))
    if fills.get("route"):
        print(f"cuts placed by the {fills['route']}" + (f"; {fills['cuts_on_onset']} of {len(fills['slots'])} on a played note"
                                                         if fills["route"] == "notes" else ""))
    print(f"wrote {wrote} to {d}")


def _plan_dir(a):
    """The plan folder --plan-dir or --variant names (None: the default <edits>/<shoot>-<method>/)."""
    from . import edit
    return edit.variant_dir(a.method, a.prefix, a.variant) if a.variant is not None else a.plan_dir


def cmd_slots_sheet(a):
    from . import edit
    r = edit.slots_sheet(store.connect(), edit.get_method(a.method), a.prefix, state=a.state, plan_dir=_plan_dir(a))
    for n, s in r["sheets"].items():
        print(f"slot {n}: {s['sheet']}  letters {', '.join(s['letters'])}")
    for n, why in r["skipped"].items():
        print(f"{why} (no sheet; the slot keeps its take)")
    print(f"{len(r['sheets'])} sheet(s) in {r['dir']}; answer with a picks file {{\"1\": \"B\", ...}} and compose")


def cmd_compose(a):
    from . import edit
    with open(a.picks) as f:
        picks = json.load(f)
    r = edit.compose(store.connect(), edit.get_method(a.method), a.prefix, picks, trim_mode=a.trim, state=a.state,
                     plan_dir=_plan_dir(a))
    _print_fills(r["fills"], r["dir"], r["wrote"])


def cmd_plan(a):
    from . import edit
    c = store.connect()
    kw = {"trim_mode": a.trim, "state": a.state, "gate": False if a.no_gate else None}
    if a.beats:
        with open(a.beats) as f:
            kw["beats"] = json.load(f)["beats_s"]
        kw["beat_start"] = a.beat_start
    if a.notes:
        if a.beats:
            sys.exit("--beats and --notes both given; a plan takes one of them")
        with open(a.notes) as f:
            kw["notes"] = json.load(f)
        kw["beat_start"] = a.beat_start
    if (a.variant is not None or a.plan_dir is not None) and (a.variants or not a.swap):
        sys.exit("--variant and --plan-dir pick the plan folder for --swap")
    if a.variants:
        if not a.variants.isdigit():  # bare --variants swallowed the prefix: N defaults to 6
            a.args.insert(0, a.variants); a.variants = "6"
        if len(a.args) not in (1, 2) or int(a.variants) < 1:
            sys.exit("plan --variants N <folder-prefix>  |  plan METHOD <folder-prefix> --variants N")
        if len(a.args) == 2:  # a method is named: hold it, vary only the fills
            vs, root, budget = edit.variants_within(c, edit.get_method(a.args[0]), a.args[1], int(a.variants), music=a.music,
                                            avoid=a.avoid or (), **kw)
            for v in vs:
                print(f"v{v['variant']} {v['method']:18s} theme {v['theme'] or '-':8s} score {v['score']}  {v['takes']} takes"
                      + (f", unfilled {v['unfilled']}" if v["unfilled"] else "")
                      + (f"\n    {v['plate_note']}" if v["plate_note"] else ""))
            _print_gate(vs[0].get("gate") if vs else None)
            if budget["short"]:
                print(f"take budget: {budget['gated_takes']} gated takes for {budget['need']:g} needed by {a.variants} variants; "
                      "fewer variants, or a reuse method, would fill")
            print(f"wrote {len(vs)} plans and variants.json to {root}")
            return
        vs, root = edit.variants(c, a.args[0], int(a.variants), music=a.music, **kw)
        for v in vs:
            print(f"v{v['variant']} {v['method']:18s} look {v['look'] or '-':14s} pace {v['pace']:<5} score {v['score']}  "
                  f"{v['takes']} takes" + (f", unfilled {v['unfilled']}" if v["unfilled"] else "") + f"\n    {'; '.join(v['reasons'])}"
                  + (f"\n    {v['plate_note']}" if v["plate_note"] else ""))
        _print_gate(vs[0].get("gate") if vs else None)
        print(f"wrote {len(vs)} plans and variants.json to {root}")
        return
    if len(a.args) != 2:
        sys.exit("plan <method-id> <folder-prefix>")
    a.method, a.prefix = a.args
    m = edit.get_method(a.method)
    if a.swap:
        if len(a.swap) > 2 or not a.swap[0].isdigit():
            sys.exit("--swap SLOT [LETTER]")
        r = edit.swap(c, m, a.prefix, int(a.swap[0]), a.swap[1] if len(a.swap) > 1 else None,
                      gate=kw["gate"], state=a.state, trim_mode=a.trim, plan_dir=_plan_dir(a))
        if "sheet" in r:
            print(f"sheet: {r['sheet']}  letters {', '.join(r['letters'])}; answer with --swap {a.swap[0]} LETTER")
            return
        fills, d, wrote = r["fills"], r["dir"], r["wrote"]
    else:
        fills, d, wrote = edit.plan(c, m, a.prefix, music=a.music, **kw)
    _print_fills(fills, d, wrote)


def cmd_story(a):
    """story PREFIX [PREFIX ...]: what the shoot's pictures could carry, and the lettered options. With --pick: the plan for
    one of them. Several prefixes are read as one shoot."""
    from . import gate as G, story
    if a.pick is not None:  # a plan writes the shoot's profile row, so its connection is read-write
        return _print_fills(*story.plan(store.connect(), a.prefix, a.pick, n=a.slots, music=a.music, state=a.state,
                                        trim_mode=a.trim, moves=a.moves))
    r = story.find(store.connect(readonly=True), a.prefix, a.state, moves=a.moves)
    states = ", ".join(f"{k} {n}" for k, n in r["states"].items())
    head, *rest = G.tell(r["gate"])
    print(f"{', '.join(r['prefixes'])}: {head} ({'colour states: ' + states if len(r['states']) > 1 else 'colour state ' + str(r['state'])})"
          + (f", clock {r['clock']}, {len(r['scenes'])} scenes" if r["clock"] else ""))
    if rest:
        print("\n".join(rest))
    if len(r["prefixes"]) > 1:
        for p, n in r["prefixes"].items():
            print(f"  {p} gave {n}")
    if r["note"]:
        print(r["note"])
    for s in r["scenes"]:
        mix, place = s["scale_mix"], s["words"]["setting"]
        print(f"  scene {s['n']:2d}: {len(s['takes'])} takes, {len(s['shots'])} shots; wide {mix['wide']}, medium {mix['medium']}, "
              f"close {mix['close']}" + (f"; captions say {place}" if place else ""))
    if r["thread"]:
        print(f"a recurring picture in {r['thread']['scenes']} of {r['thread']['of']} scenes: shots "
              + ", ".join(map(str, r["thread"]["shots"])))
    for name, v in r["shapes"].items():
        print(f"  {name:14s} {v['strength']:.2f}  {v['evidence'][0]}")
    if r["mode"]:
        print(f"mode {r['mode']['name']}, {r['mode']['slot_s']:g} s a slot: {'; '.join(r['mode']['evidence'])}")
    if r["moves"]:
        print(f"camera movement read on {r['moves']['measured']} of {r['moves']['of']} candidate shots"
              + ("" if r["moves"]["measured"] else " (files offline or unreadable): the joins go without it"))
    for o in r["options"]:
        print(f"{o['letter']}. {o['shape']:14s} {o['kind']:5s} {o['strength']:.2f}  {o['line']}\n   {o['sheet']}")
    for why in r["skipped"]:
        print(f"not offered: {why}")
    print(f"{len(r['options'])} option(s); sheets and story.json in {r['dir']}"
          + ("; plan one with --pick LETTER" if r["options"] else ""))
    if a.json:
        print(json.dumps(r, indent=1))


def cmd_narrate(a):
    """narrate find PIECE --prefix PREFIX | render PIECE | voice PIECE TAKE | manifest PIECE: written lines over footage."""
    from . import narrate
    if a.action == "find":
        if not a.prefix:
            raise ValueError("narrate find needs --prefix (the shoot to search)")
        beats = narrate.find(store.connect(readonly=True), a.piece, a.prefix, a.k, gate=a.gate, strict=a.strict_gate)
        _print_gate(beats[0]["gate"])
        print(("passes only (--strict-gate)" if beats[0]["strict"] else "passes first; a shot the gate failed follows them, marked GATE: reason")
              if beats[0]["gated"] else "not gated: every indexed shot of the shoot is a candidate")
        for b in beats:
            print(f"{b['beat']:2d}. {b['line'] or '(no words)'}" + (f"  [{b['relation']}]" if b.get("relation") else "") + "\n    "
                  + ("holds the shot before it" if b.get("hold") else "; ".join(
                      f"{'ABCDEFGH'[i]}{'*' if i == b['pick'] else ''} {os.path.basename(p['relpath'])} @{p['t']:.0f}s {p.get('scale') or ''}".rstrip()
                      for i, p in enumerate(b["candidates"])) or "no shot long enough"))
        bad = narrate.check(beats)
        print("\n".join(bad) if bad else "every beat has a shot")
        print(f"sheet and picks.json in {a.piece}; * is the pick, chosen with its neighbours in view. Set a beat's \"pick\" (0 is A) to change it, then narrate render")
    elif a.action == "voice":
        if not a.take:
            raise ValueError("narrate voice needs the recording: narrate voice PIECE TAKE")
        beats, bad = narrate.voice(a.piece, a.take, words=a.words)
        print("; ".join(f"{b['beat']} {narrate.hold_s(beats, i):g} s" for i, b in enumerate(beats)))
        print("\n".join(bad) if bad else "every shot is long enough for the read; narrate render to hear it")
    elif a.action == "manifest":
        r = narrate.manifest(a.piece, a.fps, a.music, aspect=a.aspect, overlays=a.overlays, font=a.font)
        dims = "1920 x 1080" if a.aspect == "16x9" else "1080 x 1920"
        print(f"{r['file']}: {r['spans']} spans, {r['seconds']} s" + (f", bed {r['bed']}" if r["bed"] else ", no bed")
              + (f", {r['overlays']} overlay(s)" if r["overlays"] else "")
              + ("" if r["validated"] else " (not validated: rpresolve is not importable here)")
              + f"\nbuild it with assemble_timeline at {dims}; the lines are in {r['captions']} for the editor's subtitle import")
    else:
        r = narrate.render(a.piece, a.tag, a.font, a.lut, music=a.music, size=a.size, place=a.place,
                           aspect=a.aspect, auto_crop=a.auto_crop)
        for b in r["beats"]:
            print(f"{b['beat']:2d}. {b['in']:5.1f}-{b['out']:5.1f} s  {b['file']}  " + (f"text {b['text']}, backing {b['backing']:.2f}{', blurred behind' if b['blurred'] else ''}" if b["line"] else "no words"))
        print(f"{r['file']}  {r['seconds']} s" + (", with the read" if r["voice"] else ", camera sound only") + (", music under it" if r["music"] else ""))


def _plan_opts(s):
    g = s.add_mutually_exclusive_group()
    g.add_argument("--variant", metavar="vK", help="act on that plan of <edits>/<shoot>-<method>-variants/ (as 'plan METHOD PREFIX --variants N' wrote it)")
    g.add_argument("--plan-dir", metavar="PATH", help="act on the plan in this folder (a variants folder, say) instead of <edits>/<shoot>-<method>/")


def main(argv=None):
    p = argparse.ArgumentParser(prog="footage_index")
    p.add_argument("--root", metavar="DIR", help="the footage folder, when no roots are configured (same as FOOTAGE_ROOT)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("index"); s.add_argument("--limit", type=int); s.add_argument("--only"); s.add_argument("--lanes", type=int, default=6); s.add_argument("--retry-errors", action="store_true"); s.add_argument("--card", metavar="PATH")
    s.add_argument("--allow-shrink", action="store_true", help="index: accept a root that finds far fewer clips than are indexed (a deliberate clean-up)")
    s = sub.add_parser("embed"); s.add_argument("--batch", type=int, default=32)
    s = sub.add_parser("caption"); s.add_argument("--limit", type=int); s.add_argument("--every", type=int, default=3)
    s.add_argument("--prefix", metavar="PREFIX"); s.add_argument("--redo", action="store_true")
    s = sub.add_parser("find"); s.add_argument("query"); s.add_argument("--limit", type=int, default=10)
    _client_args(s); s.add_argument("--fps-min", type=float); s.add_argument("--camera")
    s.add_argument("--project"); s.add_argument("--sheet"); s.add_argument("--json", action="store_true")
    s.add_argument("--faces", dest="faces", action="store_true", default=None); s.add_argument("--no-faces", dest="faces", action="store_false")
    s.add_argument("--moving", dest="moving", action="store_true", default=None); s.add_argument("--static", dest="moving", action="store_false")
    s = sub.add_parser("speech"); s.add_argument("folder")
    s = sub.add_parser("say"); s.add_argument("query"); s.add_argument("--limit", type=int, default=10); _client_args(s)
    sub.add_parser("stats")
    sub.add_parser("recaption-fts")
    sub.add_parser("cameras")
    s = sub.add_parser("refresh-squeeze"); s.add_argument("--apply", action="store_true"); s.add_argument("--lanes", type=int, default=4)
    s.add_argument("--backup", default=store.DB + ".bak-refresh-squeeze")
    s = sub.add_parser("rekey"); s.add_argument("--apply", action="store_true"); s.add_argument("--date", default=datetime.date.today().isoformat())
    s = sub.add_parser("capture-times"); s.add_argument("--prefix"); s.add_argument("--apply", action="store_true"); s.add_argument("--date", default=datetime.date.today().isoformat())
    s = sub.add_parser("migrate"); s.add_argument("--date", default=datetime.date.today().isoformat())
    s = sub.add_parser("shoot"); s.add_argument("prefix"); s.add_argument("--refresh", action="store_true"); s.add_argument("--json", action="store_true")
    s = sub.add_parser("methods"); s.add_argument("prefix"); s.add_argument("--sheet")
    s = sub.add_parser("plan"); s.add_argument("args", nargs="*", metavar="[METHOD] PREFIX"); s.add_argument("--music")
    s.add_argument("--variants", nargs="?", const="6", metavar="N", help="N distinct plans across methods, looks and pacing (6 is the usual)")
    s.add_argument("--swap", nargs="+", metavar="SLOT [LETTER]")
    s.add_argument("--trim", choices=["motion", "centre"], default="motion", help="in/out from the motion curve, or centred on the keyframe window")
    s.add_argument("--beats", help="JSON with beats_s: slots are counted in beats of the method's tempo and laid on this track")
    s.add_argument("--notes", help="notes.json (period, onsets, strength) instead of --beats: cuts on the grid move onto the strongest played note near them")
    s.add_argument("--beat-start", type=int, default=0, help="index of the track beat the edit starts on (with --beats or --notes)")
    s.add_argument("--state", help="colour state to edit in (default: the one with the most gated shots)")
    s.add_argument("--no-gate", action="store_true", help="fill from raw search results, no quality gate")
    s.add_argument("--avoid", action="append", metavar="DIR",
                   help="another method's variants folder on this shoot: its takes count as already used (repeatable)")
    _plan_opts(sub.choices["plan"])
    s = sub.add_parser("gate"); s.add_argument("prefix"); s.add_argument("--json", action="store_true")
    s.add_argument("--sheet", metavar="DIR"); s.add_argument("--state")
    s = sub.add_parser("check"); s.add_argument("prefix"); s.add_argument("plans", nargs="*", metavar="PLAN_DIR")
    s.add_argument("--shotlist", metavar="FILE", help='{"shots": [{"name", "source", "in"}]}: exclude hits fail, gate flags warn')
    s = sub.add_parser("sheet"); s.add_argument("--prefix", required=True); s.add_argument("--out", required=True)
    s.add_argument("--skip", action="append", default=[], metavar="SUBSTR"); s.add_argument("--exclude", metavar="FILE")
    s.add_argument("--per-clip", type=int, default=6); s.add_argument("--cols", type=int, default=8); s.add_argument("--rows", type=int, default=6)
    s = sub.add_parser("slots-sheet"); s.add_argument("method"); s.add_argument("prefix"); s.add_argument("--state"); _plan_opts(s)
    s = sub.add_parser("compose"); s.add_argument("method"); s.add_argument("prefix"); s.add_argument("picks", metavar="PICKS.json")
    s.add_argument("--trim", choices=["motion", "centre"], default="motion"); s.add_argument("--state"); _plan_opts(s)
    s = sub.add_parser("story"); s.add_argument("prefix", nargs="+", metavar="PREFIX"); s.add_argument("--state"); s.add_argument("--json", action="store_true")
    s.add_argument("--no-moves", dest="moves", action="store_false", help="leave camera movement out of the joins (no footage is decoded)")
    s.add_argument("--pick", metavar="LETTER|SHAPE", help="plan this option of the story (without it: find the options)")
    s.add_argument("--slots", type=int, default=8); s.add_argument("--music"); s.add_argument("--trim", choices=["motion", "centre"], default="motion")
    s = sub.add_parser("narrate"); s.add_argument("action", choices=["find", "render", "voice", "manifest"]); s.add_argument("piece", metavar="PIECE_DIR")
    s.add_argument("take", nargs="?", help="voice: a recording of the lines read aloud"); s.add_argument("--prefix", help="find: the shoot to search")
    s.add_argument("--k", type=int, default=3, help="find: candidates a beat"); s.add_argument("--tag", default="1", help="render: the draft's number")
    s.add_argument("--font", help="render: a .ttf for the lines"); s.add_argument("--lut", help="render: a .cube for every shot without its own")
    s.add_argument("--music", help="render, manifest: a track to lay under the piece"); s.add_argument("--fps", type=float, default=30, help="manifest: the timeline's frame rate"); s.add_argument("--size", type=int, help="render: type size in px (62)")
    s.add_argument("--place", action="store_true", help="render: put each line where its frame is calmest (high, centre or low)")
    s.add_argument("--aspect", choices=["9x16", "16x9"], default="9x16", help="render, manifest: frame aspect (default 9x16)")
    s.add_argument("--auto-crop", action="store_true", help="render: use macOS Vision saliency for 9x16 picks without manual x")
    s.add_argument("--overlays", action="store_true", help="manifest: render transparent PNG text cards and include them in manifest['overlays']")
    s.add_argument("--words", help="voice: word-level transcript JSON (Whisper/wordalign) for exact line alignment")
    s.add_argument("--no-gate", dest="gate", action="store_false", help="find: offer every shot unmarked, without reading the quality gate")
    s.add_argument("--strict-gate", action="store_true", help="find: offer only shots that pass the gate (the old behaviour)")
    a = p.parse_args(argv)
    if a.root:
        os.environ["FOOTAGE_ROOT"] = a.root
    if a.cmd == "stats":
        print(json.dumps(store.stats(store.connect(readonly=True)), indent=1))
    else:
        try:
            {"index": cmd_index, "embed": cmd_embed, "caption": cmd_caption, "recaption-fts": cmd_recaption_fts, "migrate": cmd_migrate, "rekey": cmd_rekey, "capture-times": cmd_capture_times, "refresh-squeeze": cmd_refresh_squeeze, "cameras": cmd_cameras, "find": cmd_find, "speech": cmd_speech, "say": cmd_say,
             "shoot": cmd_shoot, "methods": cmd_methods, "plan": cmd_plan, "gate": cmd_gate, "check": cmd_check, "sheet": cmd_sheet,
             "slots-sheet": cmd_slots_sheet, "compose": cmd_compose, "story": cmd_story, "narrate": cmd_narrate}[a.cmd](a)
        except ValueError as e:
            sys.exit(str(e))


if __name__ == "__main__":
    main()
