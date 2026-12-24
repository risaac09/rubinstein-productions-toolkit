"""sqlite store: clips, sampled shots, SigLIP vectors (sqlite-vec), captions (FTS5)."""
import json
import os
import re
import sqlite3
import subprocess

import sqlite_vec

from . import cards, config, roots

DB = config.get("db")
DIM = 768

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS clips(
  id INTEGER PRIMARY KEY, relpath TEXT UNIQUE NOT NULL, key TEXT NOT NULL, clip_key TEXT,
  bytes INTEGER, mtime INTEGER, client INTEGER NOT NULL DEFAULT 0, project TEXT,
  camera TEXT, profile TEXT, color_space TEXT, fps REAL, width INTEGER, height INTEGER,
  duration REAL, codec TEXT, status TEXT NOT NULL DEFAULT 'new', error TEXT, indexed_at TEXT,
  captured_at REAL, captured_from TEXT);
CREATE TABLE IF NOT EXISTS shots(
  id INTEGER PRIMARY KEY, clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  t REAL NOT NULL, t_in REAL NOT NULL, t_out REAL NOT NULL, thumb TEXT NOT NULL,
  motion REAL, faces INTEGER, face_max REAL, luma REAL, UNIQUE(clip_id, t));
CREATE VIRTUAL TABLE IF NOT EXISTS vec_shots USING vec0(shot_id INTEGER PRIMARY KEY, embedding float[{DIM}]);
CREATE TABLE IF NOT EXISTS captions(shot_id INTEGER PRIMARY KEY, data TEXT NOT NULL, model TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_captions USING fts5(text, tags);
CREATE TABLE IF NOT EXISTS speech(
  id INTEGER PRIMARY KEY, clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  t_in REAL NOT NULL, t_out REAL NOT NULL, text TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_speech USING fts5(text);
"""


# The toolkit's rpresolve.sidecar.card_key rule, copied (a test holds the two equal): <card folder>/<stem>, the card
# folder being the nearest folder named <CAM>-<id6>. Anything else gets a content key: bytes and lowercase file name.
CARD_DIR = re.compile(r"^[A-Za-z0-9]+-[0-9a-f]{6}$")


def split_rel(relpath):
    """The path inside its root, from a stored relpath ('Extra:shoots/x' -> 'shoots/x')."""
    return roots.split(relpath)[1]


def clip_key(relpath, bytes_, abspath=None):
    """Stable across a move: the card record's clip id when a record sits beside the clip's card folder (abspath given), else
    the card id from a <CAM>-<id6> folder name, else bytes and lowercase name."""
    cid = cards.clip_id(abspath) if abspath else None
    if cid:
        return f"card:{cid}"
    parts = os.path.normpath(split_rel(relpath)).split(os.sep)
    for i in range(len(parts) - 2, -1, -1):
        if CARD_DIR.match(parts[i]):
            return f"card:{parts[i]}/{os.path.splitext(parts[-1])[0]}"
    return f"file:{bytes_}:{parts[-1].lower()}"


def _prefixes(key):
    v = config.get(key)
    return [p for p in ([v] if isinstance(v, str) else v or []) if p]


def restricted_prefixes():
    """The restricted_prefix setting as a list of non-empty prefixes, matched against the path inside a root."""
    return _prefixes("restricted_prefix")


def derived_prefixes():
    """The derived_prefix setting: folders (inside a root) that hold renders, exports and review copies, never camera sources."""
    return _prefixes("derived_prefix")


def derived(relpath, scope=None):
    """True for a clip under derived_prefix (a render, export or review copy), unless scope names a derived folder."""
    return not _inside(scope, derived_prefixes()) and any(split_rel(relpath).startswith(p) for p in derived_prefixes())


def placement(relpath):
    """(client flag, project) from where a clip sits: restricted when under the restricted_prefix setting, one prefix or a
    list of them (never, when it is empty); the project is the second path component, else the whole path."""
    rel = split_rel(relpath)
    under = any(rel.startswith(p) for p in restricted_prefixes())
    return int(under), relpath.split("/")[1] if "/" in relpath else relpath


def restricted(relpath, flag=0):
    """True when a stored clip is restricted now: its saved flag, or its path under the current restricted_prefix. Read at
    query time, so a flag saved before the setting changed (a stale 0) never admits a restricted path."""
    return bool(flag) or bool(placement(relpath)[0])


def explicit(scope):
    """True when a requested relpath prefix, or every one of a tuple of them, lies inside a restricted prefix: naming a
    restricted folder is the explicit request that lets its clips through. A broader or mixed scope is not."""
    return _inside(scope, restricted_prefixes())


def _inside(scope, prefixes):
    ps = [scope] if isinstance(scope, str) else list(scope or ())
    return bool(ps) and all(any(split_rel(p).startswith(r) for r in prefixes) for p in ps)


def _path_test(col, prefixes):
    """(SQL "col starts with any prefix" over every root, its arguments); ("", []) with no prefixes."""
    conds, args = [], []
    names = [r.name for r in roots.load()[1:]]
    for p in prefixes:
        for q in [p] + [f"{n}:{p}" for n in names]:
            conds.append(f"substr({col}, 1, ?) = ?"); args += [len(q), q]
    return " OR ".join(conds), args


def source(col="cl.relpath", scope=None):
    """(SQL condition, its arguments) leaving out clips under derived_prefix, for draft candidates. Read at query time, so
    stored rows follow the current setting. A scope inside a derived folder is the explicit request that lets them through.
    The 'derived' profile is not tested here: the gate's colour states already keep a render out beside camera originals."""
    test, args = _path_test(col, derived_prefixes())
    if not test or _inside(scope, derived_prefixes()):
        return "1", []
    return f"NOT ({test})", args


def visible(col="cl.relpath", flag="cl.client", scope=None, client=False):
    """(SQL condition, its arguments) keeping only clips that are not restricted, by the saved flag and by the current path
    policy, unless client is True or scope names restricted folders explicitly (see explicit). The path test covers every
    root: a bare relpath for the default root, "<name>:<path>" for the others (roots.qualify)."""
    if client or explicit(scope):
        return "1", []
    test, args = _path_test(col, restricted_prefixes())
    return f"({flag} = 0" + (f" AND NOT ({test}))" if test else ")"), args


def refresh_placement(c, cid, relpath):
    """Bring a kept row's flag and project in line with the current policy without touching its analysis. A flag is only ever
    raised here: a row that was restricted stays so (the clear is withheld; returns True) until someone clears it on purpose."""
    row = c.execute("SELECT client FROM clips WHERE id=?", (cid,)).fetchone()
    flag, project = placement(relpath)
    held = bool(row and row[0] and not flag)
    c.execute("UPDATE clips SET client=?, project=? WHERE id=?", (int(flag or held), project, cid))
    return held


def under(prefix, col="cl.relpath"):
    """(SQL condition, its arguments) for the rows whose col starts with a relpath prefix, or with any of a tuple of them."""
    ps = [prefix] if isinstance(prefix, str) else list(prefix)
    return "(" + " OR ".join(f"substr({col}, 1, ?) = ?" for _ in ps) + ")", [x for p in ps for x in (len(p), p)]


def needs_migration(c):
    return "clip_key" not in {r[1] for r in c.execute("PRAGMA table_info(clips)")}


def migrate(c):
    """Add clips.clip_key and fill it from relpath and bytes (no disk read). Idempotent; touches no shots, vectors or captions."""
    if needs_migration(c):
        c.execute("ALTER TABLE clips ADD COLUMN clip_key TEXT")
    for r in c.execute("SELECT id, relpath, bytes FROM clips WHERE clip_key IS NULL").fetchall():
        c.execute("UPDATE clips SET clip_key=? WHERE id=?", (clip_key(r["relpath"], r["bytes"]), r["id"]))
    c.execute("CREATE INDEX IF NOT EXISTS clips_clip_key ON clips(clip_key)")
    c.commit()


CAPTURE_COLS = {"captured_at": "REAL", "captured_from": "TEXT"}  # when the take started (seconds since the epoch, as the
# camera recorded it) and where that was read: "container" or "name" (sample.capture_time)


def add_capture_columns(c):
    """Add the two capture-time columns to a clips table that predates them. Idempotent; touches no other data."""
    have = {r[1] for r in c.execute("PRAGMA table_info(clips)")}
    for col, kind in CAPTURE_COLS.items():
        if col not in have:
            c.execute(f"ALTER TABLE clips ADD COLUMN {col} {kind}")


def capture_times(c, prefix=""):
    """{clip id: (captured_at, captured_from)} for the clips under a relpath prefix (or any of a tuple) that have a capture time. Every read of
    the two columns goes through here: a database opened read-only before a read-write connect added them has none, and
    gives {}."""
    if not set(CAPTURE_COLS) <= {r[1] for r in c.execute("PRAGMA table_info(clips)")}:
        return {}
    where, args = under(prefix, "relpath")
    return {r[0]: (r[1], r[2]) for r in c.execute("SELECT id, captured_at, captured_from FROM clips WHERE captured_at IS NOT NULL "
                                                  f"AND {where}", args)}


def rekey_plan(c, abspath_of):
    """[(clip id, relpath, old clip_key, new clip_key)] for every clip whose key would change now. abspath_of(relpath) is the
    file's path on this machine, or None when its root is not mounted; a clip whose file is gone keeps its key."""
    out = []
    for r in c.execute("SELECT id, relpath, bytes, clip_key FROM clips ORDER BY id").fetchall():
        p = abspath_of(r["relpath"])
        if p is None or not os.path.exists(p):
            continue
        new = clip_key(r["relpath"], r["bytes"], p)
        if new != r["clip_key"]:
            out.append((r["id"], r["relpath"], r["clip_key"], new))
    return out


def duration_of(path):
    """Seconds by ffprobe, or None when the file cannot be read."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=60).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def repoint(c, present, found):
    """A clip that moved keeps its row, shots, vectors and captions. present: every relpath seen this run; found:
    [(relpath, bytes, mtime, abspath or None)] for the same. A stored row whose path is gone and whose clip_key matches
    exactly one new path is re-pointed; several on either side are left to prune and a fresh index. When both sides know a
    duration they must agree to 0.1 s, and a key of bytes and name alone (no card record or card folder) needs that
    duration check to have run. Returns the number moved."""
    db = {r["relpath"] for r in c.execute("SELECT relpath FROM clips")}
    gone, new = {}, {}
    for r in c.execute("SELECT id, relpath, clip_key, duration FROM clips"):
        if r["relpath"] not in present:
            gone.setdefault(r["clip_key"], []).append(r)
    for rel, size, mtime, abspath in found:
        if rel not in db:
            new.setdefault(clip_key(rel, size, abspath), []).append((rel, size, mtime, abspath))
    moved = 0
    for k, olds in gone.items():
        if k is None or len(olds) != 1 or len(new.get(k, ())) != 1:
            continue
        rel, size, mtime, abspath = new[k][0]
        d = duration_of(abspath) if abspath and olds[0]["duration"] else None
        if d is not None and abs(d - olds[0]["duration"]) > 0.1:
            continue
        if d is None and k.startswith("file:"):  # bytes and a name alone are no identity: unprobed, it is indexed afresh
            continue
        c.execute("UPDATE clips SET relpath=?, bytes=?, mtime=?, key=?, clip_key=? WHERE id=?",
                  (rel, size, mtime, f"{size}:{mtime}", k, olds[0]["id"]))
        refresh_placement(c, olds[0]["id"], rel)  # a move into an open folder keeps a restriction it had
        moved += 1
    return moved


class Connection(sqlite3.Connection):
    """last: search.prefix_vectors' one kept entry, which goes when the connection does."""
    last = None


def connect(path=DB, readonly=False):
    """readonly opens the file as it is: no schema, no WAL pragma, nothing written (safe beside a running indexer)."""
    if readonly:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"no footage index at {path} (nothing was created)")
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60, factory=Connection)
    else:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        c = sqlite3.connect(path, timeout=60, factory=Connection)
    c.enable_load_extension(True)
    sqlite_vec.load(c)
    c.enable_load_extension(False)
    c.row_factory = sqlite3.Row
    if readonly:
        return c
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(SCHEMA)
    add_capture_columns(c)
    return c


def upsert_clip(c, relpath, key, bytes_, mtime, abspath=None, **meta):
    """Insert or refresh a clip row. A changed key resets it to 'new' and drops its shots."""
    row = c.execute("SELECT id, key FROM clips WHERE relpath=?", (relpath,)).fetchone()
    if row and row["key"] == key:
        if "client" in meta:  # an unchanged file still follows the current policy; its shots and captions stay
            refresh_placement(c, row["id"], relpath)
        return row["id"], False
    if row:
        drop_shots(c, row["id"])
        drop_speech(c, row["id"])
        c.execute("UPDATE clips SET key=?, clip_key=?, bytes=?, mtime=?, status='new', error=NULL WHERE id=?",
                  (key, clip_key(relpath, bytes_, abspath), bytes_, mtime, row["id"]))
        cid = row["id"]
    else:
        cid = c.execute("INSERT INTO clips(relpath, key, clip_key, bytes, mtime) VALUES (?,?,?,?,?)",
                        (relpath, key, clip_key(relpath, bytes_, abspath), bytes_, mtime)).lastrowid
    place = "client" in meta
    meta = {k: v for k, v in meta.items() if k not in ("client", "project")} if (place and row) else meta
    if meta:
        set_clip(c, cid, **meta)
    if place and row:  # a changed file at a restricted row keeps its flag; the policy can raise it, never quietly lower it
        refresh_placement(c, cid, relpath)
    return cid, True


def set_clip(c, cid, **meta):
    cols = ", ".join(f"{k}=?" for k in meta)
    c.execute(f"UPDATE clips SET {cols} WHERE id=?", (*meta.values(), cid))


_trash = {}  # id(connection) -> thumbnail paths of shots dropped since its last commit (see commit)


def commit(c):
    """Commit, then delete the thumbnails of the shots that commit dropped, unless a shot still names the file (a re-sample
    writes the same names). A thumbnail is never removed while the rows that point at it can still roll back."""
    c.commit()
    paths = set(_trash.pop(id(c), ()))
    if paths:
        q = ",".join("?" * len(paths))
        paths -= {r[0] for r in c.execute(f"SELECT thumb FROM shots WHERE thumb IN ({q})", list(paths))}
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


def rollback(c):
    c.rollback()
    _trash.pop(id(c), None)


def drop_shots(c, cid):
    """Drop a clip's shots, vectors and captions. Their thumbnails go at the next store.commit(c), not before."""
    rows = c.execute("SELECT id, thumb FROM shots WHERE clip_id=?", (cid,)).fetchall()
    for sid, thumb in rows:
        if thumb:
            _trash.setdefault(id(c), []).append(thumb)
        c.execute("DELETE FROM vec_shots WHERE shot_id=?", (sid,))
        c.execute("DELETE FROM captions WHERE shot_id=?", (sid,))
        c.execute("DELETE FROM fts_captions WHERE rowid=?", (sid,))
    c.execute("DELETE FROM shots WHERE clip_id=?", (cid,))


def drop_speech(c, cid):
    c.execute("DELETE FROM fts_speech WHERE rowid IN (SELECT id FROM speech WHERE clip_id=?)", (cid,))
    c.execute("DELETE FROM speech WHERE clip_id=?", (cid,))


def prune(c, keep_relpaths):
    """Drop clips no longer under a root (moved or deleted), with their shots and thumbnails."""
    gone = [r for r in c.execute("SELECT id, relpath FROM clips") if r["relpath"] not in keep_relpaths]
    for r in gone:
        drop_shots(c, r["id"])
        drop_speech(c, r["id"])
        c.execute("DELETE FROM clips WHERE id=?", (r["id"],))
    return len(gone)


def add_shot(c, cid, t, t_in, t_out, thumb, motion=None, faces=None, face_max=None, luma=None):
    return c.execute("INSERT OR REPLACE INTO shots(clip_id,t,t_in,t_out,thumb,motion,faces,face_max,luma)"
                     " VALUES (?,?,?,?,?,?,?,?,?)",
                     (cid, t, t_in, t_out, thumb, motion, faces, face_max, luma)).lastrowid


def set_vector(c, sid, vec):
    c.execute("DELETE FROM vec_shots WHERE shot_id=?", (sid,))
    c.execute("INSERT INTO vec_shots(shot_id, embedding) VALUES (?, ?)", (sid, sqlite_vec.serialize_float32(list(vec))))


FTS_FIELDS = ("subject", "setting", "action", "shot_size", "time_of_day", "light")  # lens_feel, camera_move: near-constant
FILLER = ("unknown", "cannot determine", "not specified", "unspecified", "n/a")


def clean_tags(tags):
    """Lowercase, drop blanks, dedupe in order, cap at 12; deduping first so a looped tag can't fill the cap."""
    if isinstance(tags, str):
        tags = tags.split(",")
    return list(dict.fromkeys(s for s in (str(t).strip().lower() for t in tags or []) if s))[:12]


def set_caption(c, sid, data, model):
    data = {**data, "tags": clean_tags(data.get("tags"))}
    c.execute("INSERT OR REPLACE INTO captions(shot_id, data, model) VALUES (?,?,?)", (sid, json.dumps(data), model))
    vals = (str(data.get(k) or "").strip() for k in FTS_FIELDS)
    text = " ".join(v for v in vals if v and not any(f in v.lower() for f in FILLER))
    c.execute("DELETE FROM fts_captions WHERE rowid=?", (sid,))
    c.execute("INSERT INTO fts_captions(rowid, text, tags) VALUES (?,?,?)", (sid, text, " ".join(data.get("tags") or [])))


def stats(c):
    q = lambda s: c.execute(s).fetchone()[0]
    return {"clips": q("SELECT count(*) FROM clips"),
            "clips_done": q("SELECT count(*) FROM clips WHERE status='done'"),
            "clips_error": q("SELECT count(*) FROM clips WHERE status='error'"),
            "clips_undecodable": q("SELECT count(*) FROM clips WHERE status='undecodable'"),
            "shots": q("SELECT count(*) FROM shots"),
            "vectors": q("SELECT count(*) FROM vec_shots"),
            "captions": q("SELECT count(*) FROM captions")}
