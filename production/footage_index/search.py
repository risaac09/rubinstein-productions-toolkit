"""Hybrid search: SigLIP text-to-image KNN fused (reciprocal rank) with FTS5 over captions, then filters."""
import json
import re

import numpy as np
import sqlite_vec

from . import embed, store

RRF_K = 60
POOL = 300


STOP = set("the and with for from into onto that this then than are was were has have its out off one two any all "
           "same shot shots clip take frame".split())


def _fts_query(q):
    # stopwords would match nearly every caption and hand rank 0 to whatever happens to be captioned
    words = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 2 and w not in STOP]
    return " OR ".join(f'"{w}"' for w in words)


TWIN_COS = 0.97  # copies of one take (export, low-res handoff, render) embed almost identically


def shoot_prefix(p, c=None):
    """A shoot folder as a relpath prefix ending in '/', so 'Outings/Harbor' never takes in 'Outings/Harbor Loop'.
    With c, a prefix that no clip starts with is tried under the one top-level folder named 'Volume:First' for
    its first segment, so 'Active/test-shoot' finds 'Work:Active/test-shoot/...'."""
    p = p.strip("/") + "/"
    if c is None or c.execute("SELECT 1 FROM clips WHERE substr(relpath, 1, ?) = ? LIMIT 1", (len(p), p)).fetchone():
        return p
    first = p.split("/", 1)[0]
    tops = {r[0] for r in c.execute("SELECT DISTINCT substr(relpath, 1, instr(relpath, '/') - 1) FROM clips "
                                    "WHERE relpath LIKE '%:%/%'")}
    hit = [t for t in tops if t.rpartition(":")[2] == first]
    return t + p[len(first):] if len(hit) == 1 and (t := hit[0]) else p


def prefix_shots(c, prefix, client=False, cols="s.id"):
    """(rows of cols, n x DIM matrix) for every embedded shot under a relpath prefix (or any of a tuple of them) that
    store.visible lets through (restricted clips only when client is True or the prefix names restricted folders). One SELECT, so
    a row, its permission and its embedding always come from the same state of the database."""
    where, args = store.under(prefix)
    vw, va = store.visible(scope=prefix, client=client)
    rows = c.execute(f"SELECT {cols}, v.embedding FROM shots s JOIN clips cl ON cl.id = s.clip_id "
                     f"JOIN vec_shots v ON v.shot_id = s.id WHERE {where} AND {vw}", args + va).fetchall()
    m = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]) if rows else np.zeros((0, store.DIM), np.float32)
    return rows, m


def prefix_vectors(c, prefix, client=False):
    """(shot ids, matrix) of prefix_shots. Kept for the next call only on the same connection, with the same policy and no
    write by anyone since: the search for each slot of one plan reuses it, another request never does."""
    if c.in_transaction:  # a rollback would not show in total_changes
        rows, m = prefix_shots(c, prefix, client)
        return [r["id"] for r in rows], m
    # read before the SELECT: a write landing between them makes the entry miss next time
    key = (c.execute("PRAGMA data_version").fetchone()[0], c.total_changes, store.under(prefix), store.visible(scope=prefix, client=client))
    if c.last and c.last[0] == key:
        return c.last[1]
    rows, m = prefix_shots(c, prefix, client)
    out = [r["id"] for r in rows], m
    c.last = key, out
    return out


def text_weight(n_cap, n_shot):
    """The text match's weight in the rank fusion: the share of shots that have a caption. Only a
    captioned shot can gain from the text match, so its edge over an uncaptioned shot that looks
    as good is held to the chance a shot has a caption at all: at full coverage text counts as
    much as vision, at a third of the shots it counts a third (VP-206; the old weight,
    min(1, 3 * share), was already 1.0 at a third and let any caption outrank equal pictures)."""
    return n_cap / max(n_shot, 1)


def find(c, query, limit=10, client=False, fps_min=None, camera=None, project=None, faces=None,
         moving=None, max_per_clip=2, vector=None, exclude=(), prefix=None, exclude_clips=(), sources_only=False):
    """exclude drops shot ids; exclude_clips drops clips by relpath. prefix scores every shot under that relpath
    prefix directly (one shoot), not a KNN pool of the whole index. Restricted clips (store.visible) are left out unless
    client is True or prefix names restricted folders. Each result's sim is its SigLIP cosine to the
    query (None for a caption-only hit). sources_only (draft candidates) keeps camera sources only (store.source)."""
    ranks, sims = {}, {}
    pool = POOL * 10  # the visibility filter (and any other) runs after ranking, so draw a deeper pool first
    v = embed.text(query) if vector is None else vector
    if prefix is not None:
        ids, m = prefix_vectors(c, prefix, client)
        cos = m @ np.asarray(v, np.float32) if ids else []
        hits = sorted(zip(ids, cos), key=lambda x: -x[1])[:POOL * 10]  # deep: exclusions and per-clip caps run later
    else:
        # vec0 distance is L2; on unit vectors cosine = 1 - d^2 / 2
        hits = [(r[0], 1 - r[1] ** 2 / 2) for r in c.execute(
            "SELECT shot_id, distance FROM vec_shots WHERE embedding MATCH ? AND k = ?",
            (sqlite_vec.serialize_float32(list(v)), pool))]
    for i, (sid, sim) in enumerate(hits):
        ranks[sid] = ranks.get(sid, 0) + 1 / (RRF_K + i)
        sims[sid] = float(sim)
    fq = _fts_query(query)
    if fq:
        n_cap, n_shot = c.execute("SELECT (SELECT count(*) FROM captions), (SELECT count(*) FROM shots)").fetchone()
        w = text_weight(n_cap, n_shot)
        for i, r in enumerate(c.execute("SELECT rowid FROM fts_captions WHERE fts_captions MATCH ? ORDER BY rank LIMIT ?",
                                        (fq, pool))):
            ranks[r[0]] = ranks.get(r[0], 0) + w / (RRF_K + i)
    for x in exclude:
        ranks.pop(x, None)
    if not ranks:
        return []
    where, args = ["s.id IN (%s)" % ",".join("?" * len(ranks))], list(ranks)
    vw, va = store.visible(scope=prefix, client=client)
    where.append(vw); args += va
    if sources_only:
        sw, sa = store.source(scope=prefix)
        where.append(sw); args += sa
    if fps_min:
        where.append("cl.fps >= ?"); args.append(fps_min)
    if camera:
        where.append("cl.camera LIKE ?"); args.append(f"%{camera}%")
    if project:
        where.append("cl.relpath LIKE ?"); args.append(f"%{project}%")
    if prefix is not None:
        where.append("substr(cl.relpath, 1, ?) = ?"); args += [len(prefix), prefix]
    if faces is not None:
        where.append("COALESCE(s.faces,0) > 0" if faces else "COALESCE(s.faces,0) = 0")
    if moving is not None:
        where.append("COALESCE(s.motion,0) >= 0.02" if moving else "COALESCE(s.motion,0) < 0.02")
    rows = c.execute(f"""SELECT s.id, s.t, s.t_in, s.t_out, s.thumb, s.motion, s.faces, s.clip_id, cl.relpath, cl.camera,
                         cl.profile, cl.fps, cl.duration, cl.client, cap.data AS caption
                         FROM shots s JOIN clips cl ON cl.id = s.clip_id LEFT JOIN captions cap ON cap.shot_id = s.id
                         WHERE {' AND '.join(where)}""", args).fetchall()
    vecs = {sid: np.frombuffer(e, dtype=np.float32) for sid, e in c.execute(
        "SELECT shot_id, embedding FROM vec_shots WHERE shot_id IN (%s)" % ",".join("?" * len(rows)), [r["id"] for r in rows])}
    out, per_clip, kept = [], {}, []
    for r in sorted(rows, key=lambda r: -ranks[r["id"]]):
        if per_clip.get(r["relpath"], 0) >= max_per_clip or r["relpath"] in exclude_clips:
            continue
        v = vecs.get(r["id"])
        if v is not None and any(float(v @ k) > TWIN_COS for k in kept):
            continue  # same picture as a better-ranked result: a copy of the same take
        if v is not None:
            kept.append(v)
        per_clip[r["relpath"]] = per_clip.get(r["relpath"], 0) + 1
        d = dict(r)
        d["score"] = round(ranks[r["id"]], 5)
        d["sim"] = round(sims[r["id"]], 4) if r["id"] in sims else None
        d["caption"] = json.loads(d["caption"]) if d["caption"] else None
        out.append(d)
        if len(out) >= limit:
            break
    return out


def similar(c, shot_id, **kw):
    """Shots that look like shot_id. A restricted seed gives nothing unless client=True, so its picture cannot steer a search."""
    vw, va = store.visible(client=kw.get("client", False))
    if not c.execute(f"SELECT 1 FROM shots s JOIN clips cl ON cl.id = s.clip_id WHERE s.id = ? AND {vw}", [shot_id, *va]).fetchone():
        return []
    row = c.execute("SELECT embedding FROM vec_shots WHERE shot_id = ?", (shot_id,)).fetchone()
    if not row:
        return []
    return find(c, "", vector=np.frombuffer(row[0], dtype=np.float32), exclude=(shot_id,), **kw)
