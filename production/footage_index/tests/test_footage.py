"""Synthetic clip -> sample -> store -> search, no network volume and no models (vectors are made by hand)."""
import calendar
import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))  # production/, which holds footage_index and rpresolve
TMP = tempfile.mkdtemp()
os.environ["FOOTAGE_DB"] = os.path.join(TMP, "f.db")
os.environ["FOOTAGE_THUMBS"] = os.path.join(TMP, "thumbs")
os.environ["FOOTAGE_RESTRICTED_PREFIX"] = "Restricted/"
os.environ["FOOTAGE_ROOTS"] = json.dumps([["Main", "/mnt/main"]])  # tests that name roots override it
os.environ.pop("RP_PIPELINE_CONFIG", None)

from footage_index import sample, search, store  # noqa: E402


def make_clip(path):
    # 3 s red, 3 s green, 3 s blue: three visibly different scenes
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=640x360:d=3",
                    "-f", "lavfi", "-i", "color=green:s=640x360:d=3", "-f", "lavfi", "-i", "color=blue:s=640x360:d=3",
                    "-filter_complex", "[0][1][2]concat=n=3:v=1", "-r", "24", path], check=True)


def test_sample_times():
    assert len(sample.sample_times(9.0)) == 3
    assert len(sample.sample_times(400.0)) == 40
    t = sample.sample_times(12.0)
    assert t[0] == (2.0, 0.0, 4.0) and t[-1][2] == 12.0


def test_end_to_end(real_toolkit):
    root = os.path.join(TMP, "root")
    os.makedirs(os.path.join(root, "Misc"), exist_ok=True)
    make_clip(os.path.join(root, "Misc", "rgb.mp4"))
    meta, shots = sample.process(root, "Misc/rgb.mp4", 1)
    assert round(meta["duration"]) == 9 and len(shots) == 3
    reds = [np.asarray(__import__("PIL.Image", fromlist=["Image"]).open(s["thumb"]).convert("RGB")).mean((0, 1)) for s in shots]
    assert reds[0][0] > 150 and reds[1][1] > 80 and reds[2][2] > 150  # each thumb is its scene
    store_search_cascade(os.environ["FOOTAGE_DB"], meta, shots)


def test_store_search_cascade():
    # the half of test_end_to_end that needs no rpresolve, so CI keeps it: hand-made shots stand in for sample.process
    shots = [{"t": 1.5 + 3 * i, "t_in": 3.0 * i, "t_out": 3.0 * (i + 1), "thumb": f"/nonexistent-{i}.jpg"} for i in range(3)]
    store_search_cascade(os.path.join(TMP, "cascade.db"), {"duration": 9.0}, shots)


def test_text_weight_is_the_caption_share():
    assert search.text_weight(0, 0) == 0.0
    assert abs(search.text_weight(36, 100) - 0.36) < 1e-9  # the old weight was already 1.0 here
    assert search.text_weight(100, 100) == 1.0


def test_a_caption_does_not_outrank_a_better_picture_at_low_coverage():
    # 60 shots, a third captioned. Shot 0 is the nearest picture with no caption; shot 50 is far down
    # the vision ranking but its caption matches the words. At a third coverage the old weight (1.0)
    # put shot 50 first; the share (1/3) keeps the best picture first.
    c = store.connect(os.path.join(TMP, "vp206.db"))
    cid, _ = store.upsert_clip(c, "Misc/w.mp4", "k1", 1, 1, client=0, project="Misc", duration=180.0)
    ids = [store.add_shot(c, cid, 1.5 + 3 * i, 3.0 * i, 3.0 * (i + 1), f"/nonexistent-{i}.jpg") for i in range(60)]
    basis = np.eye(store.DIM, dtype=np.float32)
    for i, sid in enumerate(ids):
        a = 1 - 0.01 * i
        store.set_vector(c, sid, a * basis[0] + np.sqrt(1 - a * a) * basis[i + 1])
    for i in range(30, 50):  # the other captions say something else
        store.set_caption(c, ids[i], {"subject": "kettle", "setting": "kitchen", "tags": ["kettle"]}, "test")
    store.set_caption(c, ids[50], {"subject": "runner", "setting": "track", "tags": ["runner"]}, "test")
    c.commit()
    hits = search.find(c, "runner on a track", vector=basis[0], limit=3, max_per_clip=60)
    assert hits[0]["id"] == ids[0]
    assert ids[50] in [h["id"] for h in search.find(c, "runner on a track", vector=basis[0], limit=10, max_per_clip=60)]
    c.close()


def store_search_cascade(db, meta, shots):
    c = store.connect(db)
    cid, changed = store.upsert_clip(c, "Misc/rgb.mp4", "k1", 1, 1, client=0, project="Misc", **meta)
    assert changed and store.upsert_clip(c, "Misc/rgb.mp4", "k1", 1, 1)[1] is False
    ids = [store.add_shot(c, cid, s["t"], s["t_in"], s["t_out"], s["thumb"]) for s in shots]
    basis = np.eye(store.DIM, dtype=np.float32)
    for i, sid in enumerate(ids):
        store.set_vector(c, sid, basis[i])
    store.set_caption(c, ids[2], {"subject": "blue sky", "setting": "ocean", "tags": ["blue", "water"]}, "test")
    c.commit()

    hit = search.find(c, "", vector=basis[1], limit=1)
    assert hit[0]["id"] == ids[1]  # vector search finds the green shot
    hit = search.find(c, "ocean water", vector=basis[0], limit=3, max_per_clip=3)
    captioned = [h for h in hit if h["id"] == ids[2]]
    assert captioned and captioned[0]["caption"]["setting"] == "ocean"  # FTS reached the captioned shot
    assert search.find(c, "ocean", vector=basis[0], limit=1)[0]["id"] in (ids[0], ids[2])
    # a changed key drops the old shots
    store.upsert_clip(c, "Misc/rgb.mp4", "k2", 1, 1)
    assert store.stats(c)["shots"] == 0 and store.stats(c)["vectors"] == 0 and store.stats(c)["captions"] == 0
    c.commit(); c.close()


def test_caption_tags_and_fts_fields():
    from footage_index.store import clean_tags
    assert clean_tags(["ear", "Ear", " ear ", "hair", ""] * 5) == ["ear", "hair"]
    assert clean_tags("ear, hair") == ["ear", "hair"]
    assert len(clean_tags([str(i) for i in range(20)])) == 12
    c = store.connect(os.path.join(TMP, "captions.db"))
    cid, _ = store.upsert_clip(c, "Misc/C/a.mov", "kcap", 1, 1, project="C")
    sid = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/c.jpg")
    store.set_caption(c, sid, {"subject": "dog", "setting": "beach", "camera_move": "static", "lens_feel": "normal",
                               "time_of_day": "unknown", "light": "indoor lighting, cannot determine", "tags": ["ear", "ear", "ear", "sand"]}, "test")
    match = lambda q: c.execute("SELECT count(*) FROM fts_captions WHERE fts_captions MATCH ?", (q,)).fetchone()[0]
    assert match('"beach"') == 1 and match('"static" OR "normal" OR "unknown" OR "determine"') == 0
    assert json.loads(c.execute("SELECT data FROM captions WHERE shot_id=?", (sid,)).fetchone()[0])["tags"] == ["ear", "sand"]
    assert c.execute("SELECT tags FROM fts_captions WHERE rowid=?", (sid,)).fetchone()[0] == "ear sand"
    c.close()


def test_a_missing_caption_model_or_a_failed_frame_ends_the_run_nonzero(monkeypatch, tmp_path):
    from footage_index import __main__ as cli, caption

    def reply(body):
        class R:
            __enter__ = lambda s: s
            __exit__ = lambda s, *a: None
            read = lambda s: json.dumps(body).encode()
        return R()
    monkeypatch.setattr(caption.urllib.request, "urlopen", lambda url, timeout: reply({"models": [{"name": "other:1b"}]}))
    with pytest.raises(RuntimeError, match="not on the caption endpoint"):
        caption.check()
    monkeypatch.setattr(caption.urllib.request, "urlopen", lambda url, timeout: reply({"models": [{"name": caption.MODEL}]}))
    caption.check()

    def down(url, timeout):
        raise OSError("refused")
    monkeypatch.setattr(caption.urllib.request, "urlopen", down)
    with pytest.raises(RuntimeError, match="did not answer"):
        caption.check()

    monkeypatch.setattr(store, "connect", functools.partial(store.connect, str(tmp_path / "cap.db")))
    monkeypatch.setattr(cli, "LOG", str(tmp_path / "log"))
    c = store.connect()
    for k in range(3):
        cid, _ = store.upsert_clip(c, f"Shoot/secret-{k}.mov", f"Shoot/secret-{k}.mov", 1, 1)
        store.add_shot(c, cid, 1.0, 0.0, 2.0, f"/media/Shoot/secret-{k}.jpg", luma=0.5)
    c.commit(); c.close()
    sent = []
    monkeypatch.setattr(caption, "caption", lambda t, film=False: sent.append(t))
    with pytest.raises(SystemExit) as e:  # the model is missing: no frame goes out, and the stage fails
        cli.main(["caption"])
    assert e.value.code and "before any frame" in str(e.value.code) and sent == []

    def flaky(t, film=False):
        if "secret-1" in t:
            raise FileNotFoundError(2, "No such file", t)
        return {"subject": "x"}
    monkeypatch.setattr(caption, "check", lambda: None)
    monkeypatch.setattr(caption, "caption", flaky)
    with pytest.raises(SystemExit) as e:  # one frame failed: the run says so with a nonzero exit
        cli.main(["caption"])
    assert "1 of 3" in str(e.value.code)
    assert "secret" not in open(tmp_path / "log").read()  # no media path in the log


def test_caption_film_hint_and_redo(monkeypatch, tmp_path):
    from footage_index import __main__ as cli, caption
    thumb = tmp_path / "t.jpg"
    thumb.write_bytes(b"jpg")
    sent = []

    class Reply:
        __enter__ = lambda s: s
        __exit__ = lambda s, *a: None
        read = lambda s: json.dumps({"message": {"content": json.dumps({"subject": "lawn", "tags": ["grass"]})}}).encode()
    monkeypatch.setattr(caption.urllib.request, "urlopen", lambda req, timeout: sent.append(json.loads(req.data)) or Reply())
    caption.caption(str(thumb))
    caption.caption(str(thumb), film=True)
    assert [caption.FILM_HINT in m["messages"][0]["content"] for m in sent] == [False, True]

    monkeypatch.setattr(store, "connect", functools.partial(store.connect, str(tmp_path / "cap.db")))
    monkeypatch.setattr(cli, "LOG", str(tmp_path / "log"))
    monkeypatch.setattr(cli, "FILM", ("Film/",))
    calls = []
    monkeypatch.setattr(caption, "caption", lambda t, film=False: calls.append((t, film)) or {"subject": "new"})
    monkeypatch.setattr(caption, "check", lambda: None)
    c = store.connect()
    for rel in ("Film/reel.mp4", "Film-Other/a.mov", "Digital/b.mov"):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1)
        store.set_caption(c, store.add_shot(c, cid, 1.0, 0.0, 2.0, f"/{rel}.jpg", luma=0.5), {"subject": "old"}, "m")
    c.commit(); c.close()
    cli.main(["caption", "--prefix", "Film/"])
    assert calls == []  # already captioned and no --redo: no model call
    cli.main(["caption", "--prefix", "Film/", "--redo"])
    assert calls == [("/Film/reel.mp4.jpg", True)]  # only under the prefix, with the hint
    with pytest.raises(SystemExit):
        cli.main(["caption", "--redo"])  # --redo without --prefix would redo the whole index


def _visible_lab(db):
    """A restricted clip whose saved flag is a stale 0, a properly flagged one, and a personal control, all on one picture."""
    c = store.connect(db)
    v = np.zeros(store.DIM, dtype=np.float32); v[5] = 1
    ids = {}
    for rel, flag in (("Restricted/X/stale.mov", 0), ("Restricted/X/flagged.mov", 1), ("Misc/P/ok.mov", 0)):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=flag, project="X", duration=60.0, status="done")
        w = v.copy(); w[6] = len(ids) * 0.5  # alike, but not so alike that search folds them as copies of one take
        sid = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg")
        store.set_vector(c, sid, w / np.linalg.norm(w))
        c.execute("INSERT INTO speech(clip_id, t_in, t_out, text) VALUES (?,?,?,?)", (cid, 0.0, 1.0, "heron lands"))
        c.execute("INSERT INTO fts_speech(rowid, text) VALUES (last_insert_rowid(), 'heron lands')")
        ids[rel] = sid
    c.commit()
    return c, v, ids


def test_restricted_clips_stay_out_by_default_even_with_a_stale_flag():
    from footage_index import narrate, speech
    c, v, ids = _visible_lab(os.path.join(TMP, "visible.db"))
    rels = lambda hits: {h["relpath"] for h in hits}
    for hits in (search.find(c, "", vector=v, limit=10), search.find(c, "", vector=v, limit=10, client=False)):
        assert rels(hits) == {"Misc/P/ok.mov"}  # the stale 0 is caught by the path, and the control stays
    assert search.similar(c, ids["Restricted/X/stale.mov"]) == []  # a restricted seed steers nothing
    assert rels(search.similar(c, ids["Misc/P/ok.mov"], limit=10)) == set()  # nor turns up as a neighbour
    assert {r["relpath"] for r in speech.say(c, "heron")} == {"Misc/P/ok.mov"}
    assert set(search.prefix_vectors(c, "")[0]) == {ids["Misc/P/ok.mov"]}  # a broad draft pool holds the control only
    beats = narrate.candidates(c, [{"brief": "x", "seconds": 1}], "", k=3, find=lambda cc, q, **k: search.find(cc, "", vector=v, **k))
    assert {x["relpath"] for x in beats[0]["candidates"]} == {"Misc/P/ok.mov"}
    # explicit access: asking for it, or naming the restricted folder as the shoot
    assert rels(search.find(c, "", vector=v, limit=10, client=True)) == set(ids)
    assert rels(search.find(c, "", vector=v, limit=10, prefix="Restricted/X/")) == {"Restricted/X/stale.mov", "Restricted/X/flagged.mov"}
    assert {r["relpath"] for r in speech.say(c, "heron", client=True)} == set(ids)
    c.close()


def test_a_warm_vector_read_equals_a_cold_one_after_any_change(monkeypatch, tmp_path):
    """Each change keeps the clip count and the prefix, so only the content says the warm copy is stale."""
    from footage_index import gate
    db = str(tmp_path / "warm.db")
    c, other = store.connect(db), store.connect(db)  # a long-lived reader, and the indexer beside it
    monkeypatch.setattr(embed, "text", fake_text)
    basis, ids = np.eye(store.DIM, dtype=np.float32), {}
    for k, rel in enumerate(("Mix/A/a.mov", "Mix/B/b.mov")):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=k, project="Mix", duration=60.0, status="done")
        ids[rel] = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg", luma=0.5)
        store.set_vector(c, ids[rel], basis[k])
    c.commit()
    a, b = ids["Mix/A/a.mov"], ids["Mix/B/b.mov"]

    def warm(want):
        got, m = search.prefix_vectors(c, "Mix/")
        cold, cold_m = search.prefix_shots(store.connect(db), "Mix/")
        assert got == [r["id"] for r in cold] == want and np.array_equal(m, cold_m)
        g = gate.Gate(c, "Mix/")
        assert [r["id"] for r in g.rows] == want and np.array_equal(g.V, cold_m) and "embedding" not in g.rows[0]
        return m
    first = warm([a])
    assert search.prefix_vectors(c, "Mix/")[1] is search.prefix_vectors(c, "Mix/")[1]  # nothing changed: reused in one request
    assert search.prefix_vectors(other, "Mix/")[1] is not search.prefix_vectors(c, "Mix/")[1]  # never by another one
    warm([a])
    other.execute("UPDATE clips SET client = 1 - client"); other.commit()  # the two trade places, from another process
    warm([b])
    c.execute("UPDATE clips SET client = 1 - client"); c.commit()  # and back, on the reader's own connection
    warm([a])
    store.set_vector(other, a, basis[9]); other.commit()  # an embedding replaced under the same id
    assert not np.array_equal(warm([a]), first)
    c.execute("UPDATE clips SET client = 1 - client")
    assert search.prefix_vectors(c, "Mix/")[0] == [b]
    c.rollback()  # a change taken back
    warm([a])
    c.execute("UPDATE clips SET client = 0"); c.commit()
    for prefix, want in (("Mix/A/", [b]), ("Mix/B/", [a])):  # one rule each time, another folder
        monkeypatch.setenv("FOOTAGE_RESTRICTED_PREFIX", prefix)
        warm(want)
    assert search.prefix_vectors(c, "Mix/B/")[0] == [b]  # named on purpose: let through
    assert search.prefix_vectors(c, "Mix/", client=True)[0] == [a, b]
    warm([a])  # and that access does not carry over
    c.close(); other.close()
    os.remove(db)  # another database at the same path
    c = store.connect(db)
    cid, _ = store.upsert_clip(c, "Mix/A/new.mov", "n", 1, 1, client=0, project="Mix", duration=60.0, status="done")
    store.set_vector(c, store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg", luma=0.5), basis[3]); c.commit()
    assert np.array_equal(search.prefix_vectors(c, "Mix/")[1], basis[3:4])


def test_a_restore_holds_while_a_reader_has_the_database_open(monkeypatch, tmp_path):
    """A server's connection stays open across a rolled-back change; closing it must not bring the change back."""
    from footage_index import __main__ as cli
    db, bak = str(tmp_path / "r.db"), str(tmp_path / "r.bak")
    c = store.connect(db)
    cid, _ = store.upsert_clip(c, "Mix/good.mov", "k", 1, 1, client=0, project="Mix", duration=60.0, status="done")
    store.set_vector(c, store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg", luma=0.5), np.eye(store.DIM, dtype=np.float32)[0])
    c.commit(); c.close(); shutil.copyfile(db, bak)

    reader = store.connect(db)
    names = lambda c: [r["relpath"] for r in search.prefix_shots(c, "Mix/", cols="cl.relpath")[0]]
    assert names(reader) == ["Mix/good.mov"]
    m = store.connect(db)
    m.execute("UPDATE clips SET relpath = 'Mix/bad.mov'"); m.commit(); m.close()
    assert names(reader) == ["Mix/bad.mov"]
    cli._restore(bak, db)
    assert names(reader) == ["Mix/good.mov"]
    reader.close()
    c = store.connect(db)
    assert names(c) == ["Mix/good.mov"] and c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.close()


def test_a_plan_is_not_rewritten_with_a_clip_that_became_restricted(shoot, monkeypatch, tmp_path):
    c, _ids = shoot
    _swap_setup(monkeypatch, tmp_path)
    rel = c.execute("SELECT relpath FROM clips WHERE relpath LIKE ? LIMIT 1", (SH + "%",)).fetchone()[0]
    d = edit.out_dir(METHOD["id"], SH)
    fills = {"slots": [{"slot": 1}, {"slot": 2, "relpath": rel}, {"slot": 3}, {"slot": 4}]}
    json.dump(fills, open(os.path.join(d, "fills.json"), "w"))
    monkeypatch.setattr(edit, "_fill_pick", lambda *a: ({"relpath": "x"}, {"slot": 4}))
    monkeypatch.setattr(edit, "_write", lambda *a: "written")
    both = lambda: [edit.swap(c, METHOD, SH, 4, letter="A")["wrote"], edit.compose(c, METHOD, SH, {"4": "A"})["wrote"]]
    assert both() == ["written", "written"]
    c.execute("UPDATE clips SET client = 1 WHERE relpath = ?", (rel,)); c.commit()
    try:
        for go in (lambda: edit.swap(c, METHOD, SH, 4, letter="A"), lambda: edit.compose(c, METHOD, SH, {"4": "A"})):
            with pytest.raises(ValueError, match=r"slot\(s\) 2: the take is restricted now"):
                go()
    finally:
        c.execute("UPDATE clips SET client = 0 WHERE relpath = ?", (rel,)); c.commit()


def test_a_thumbnail_redrawn_in_place_is_measured_again(tmp_path):
    from PIL import Image
    from footage_index import gate
    t = str(tmp_path / "t.jpg")
    Image.new("RGB", (32, 32), "white").save(t); os.utime(t, (1, 1))
    assert gate._sharp_cached(t)[1] == 0
    Image.new("RGB", (32, 32), "black").save(t); os.utime(t, (2, 2))
    assert gate._sharp_cached(t)[1] == 1


def test_a_running_process_follows_an_edited_config_file(monkeypatch, tmp_path):
    from footage_index import config
    f = tmp_path / "c.json"
    monkeypatch.delenv("FOOTAGE_RESTRICTED_PREFIX")
    monkeypatch.setenv("RP_PIPELINE_CONFIG", str(f))
    for prefix in ("AAA/", "BBB/"):  # same length, so not the size alone
        tmp = tmp_path / "new"; tmp.write_text(json.dumps({"footage_index": {"restricted_prefix": prefix}})); os.replace(tmp, f)
        assert config.get("restricted_prefix") == prefix and store.restricted(prefix + "x.mov")


def test_a_running_process_follows_an_edited_roots_file(monkeypatch, tmp_path):
    f = tmp_path / "roots.json"
    monkeypatch.setenv("FOOTAGE_ROOTS", str(f))
    for names in (["Main"], ["Main", "Extra"]):
        f.write_text(json.dumps([[n, f"/mnt/{n}"] for n in names]))
        assert [r.name for r in roots_mod.load()] == names


def test_a_contact_sheet_leaves_restricted_clips_out_unless_named(tmp_path):
    from footage_index import sheet
    c, _v, ids = _visible_lab(str(tmp_path / "sheet.db"))
    on = lambda prefix: {r["relpath"] for r in (sheet.make(c, prefix, str(tmp_path / "o")), json.load(open(tmp_path / "o/sheets.json")))[1]}
    c.execute("UPDATE clips SET relpath = 'All/' || relpath"); c.commit()
    assert on("All/") == {"All/Misc/P/ok.mov", "All/Restricted/X/stale.mov"}  # the flag alone, outside the restricted path
    c.execute("UPDATE clips SET relpath = substr(relpath, 5)"); c.commit()
    assert on("Restricted/X") == {"Restricted/X/stale.mov", "Restricted/X/flagged.mov"}
    c.close()


def test_a_profile_covers_only_the_clips_a_pick_can_come_from(monkeypatch, tmp_path):
    from footage_index import edit, shoot
    basis = np.eye(store.DIM, dtype=np.float32)
    monkeypatch.setitem(shoot._probe, "m", (basis[:len(shoot.TAGS)], np.arange(len(shoot.TAGS))))
    monkeypatch.setattr(embed, "text", lambda q: basis[4])
    monkeypatch.setattr(edit, "gated_takes", lambda c, p: None)
    methods = edit.load_methods(os.path.join(HERE, "fixtures", "edit-methods"))
    c = store.connect(str(tmp_path / "prof.db"))

    def clip(rel, flag, fps, faces, k, vector=True):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=flag, project="Mix", fps=fps, duration=20.0, status="done")
        sid = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg", motion=0.0, faces=faces, face_max=0.2 * faces, luma=0.5)
        if vector:
            store.set_vector(c, sid, _unit(basis[k] + basis[20 + sid]))
        store.set_caption(c, sid, {"subject": "crowd" if faces else "plate"}, "m")
        c.commit()
    clip("Mix/open/a.mov", 0, 24, 0, 4)
    clip("Mix/open/unembedded.mov", 0, 30, 0, 4, vector=False)
    alone, ranked = shoot.profile(c, "Mix"), edit.rank(c, "Mix", methods, top=None)
    assert (alone["clips"], alone["vectors"], alone["captions"], alone["fps_mix"]) == (2, 1, 2, {"24": 1, "30": 1})
    clip("Mix/client/b.mov", 1, 60, 1, 3)
    assert shoot.profile(c, "Mix") == shoot.profile(c, "Mix", refresh=True) == alone  # kept and recomputed
    assert edit.rank(c, "Mix", methods, top=None) == ranked
    c.execute("UPDATE clips SET client = 1 - client WHERE relpath != 'Mix/open/unembedded.mov'"); c.commit()
    swapped = shoot.profile(c, "Mix")  # the counts are the same, the clips are not
    assert swapped["fps_mix"] == {"30": 1, "60": 1} and swapped["faces_share"] == 0.5 and swapped["clips"] == 2
    monkeypatch.setenv("FOOTAGE_RESTRICTED_PREFIX", "Mix/client/")
    assert shoot.profile(c, "Mix/client")["fps_mix"] == {"60": 1}  # naming the folder is still consent
    c.close()


def test_a_render_under_derived_prefix_never_wins_a_slot(monkeypatch):
    """A mixed shoot: camera takes that all fail the gate (dark) and a bright render in its Renders folder. The render is
    never a candidate, gated or not, and the slot stays empty; naming the Renders folder is explicit access."""
    from footage_index import edit, narrate
    monkeypatch.setenv("FOOTAGE_DERIVED_PREFIX", "Mix/Renders/")
    monkeypatch.setattr(embed, "text", fake_text)
    c = store.connect(os.path.join(TMP, "derived.db"))
    v = np.zeros(store.DIM, dtype=np.float32); v[7] = 1
    for k, rel in enumerate(("Mix/A001.mov", "Mix/A002.mov", "Mix/Renders/cut.mov", "Mix/Renders/review.mov")):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=0, project="Mix", duration=60.0, status="done", profile="")
        w = v.copy(); w[8 + k] = 1  # alike in the query, unlike each other: not folded as copies
        sid = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg", luma=0.01 if "Renders" not in rel else 0.5)
        store.set_vector(c, sid, w / np.linalg.norm(w))
    c.commit()
    g = edit.build_gate(c, "Mix/")
    why = {r["relpath"]: g.reason[i] for i, r in enumerate(g.rows)}
    assert why == {"Mix/A001.mov": "dark", "Mix/A002.mov": "dark", "Mix/Renders/cut.mov": "derived", "Mix/Renders/review.mov": "derived"}
    assert not g.ok.any()  # every camera shot failed, and no render steps in: the slot stays empty
    slot = {"query": "", "speed": 1}
    assert edit.candidates(c, {}, slot, "Mix/", gate=g, seconds=1) == []
    rels = {r["relpath"] for r in edit.candidates(c, {}, slot, "Mix/", seconds=1, limit=10)}
    assert rels and not any("Renders" in r for r in rels)  # ungated: camera takes only
    reasons, _ = narrate.gate_reasons(c, "Mix/")
    beats = narrate.candidates(c, [{"brief": "x", "seconds": 1}], "Mix/", k=3, reasons=reasons,
                               find=lambda cc, q, **k: search.find(cc, "", vector=v, **k))
    assert {x["relpath"] for x in beats[0]["candidates"]} == {"Mix/A001.mov", "Mix/A002.mov"}  # held, dark; no render
    assert {r["relpath"] for r in search.find(c, "", vector=v, limit=10, prefix="Mix/Renders/", sources_only=True)} == \
        {"Mix/Renders/cut.mov", "Mix/Renders/review.mov"}  # named on purpose
    assert edit.build_gate(c, "Mix/Renders/").reason.count("derived") == 0
    assert len(search.find(c, "", vector=v, limit=10)) == 4  # ordinary search is unchanged
    c.close()


def test_the_path_test_covers_every_root(monkeypatch):
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([["Main", "/mnt/main"], ["Other", "/mnt/other"]]))
    c = store.connect(os.path.join(TMP, "roots-visible.db"))
    for rel in ("Other:Restricted/a.mov", "Other:Misc/b.mov", "Restricted/c.mov", "Misc/Restricted/d.mov"):
        store.upsert_clip(c, rel, rel, 1, 1, client=0, project="x")
    vw, va = store.visible(col="relpath", flag="client")
    assert sorted(r[0] for r in c.execute(f"SELECT relpath FROM clips WHERE {vw}", va)) == ["Misc/Restricted/d.mov", "Other:Misc/b.mov"]
    assert store.explicit("Other:Restricted/") and not store.explicit("Other:") and not store.explicit(("Restricted/", "Misc/"))


def test_reclassifying_keeps_analysis_and_never_clears_quietly():
    c = store.connect(os.path.join(TMP, "reclass.db"))
    cid, _ = store.upsert_clip(c, "Restricted/X/a.mov", "k1", 1, 1, client=0, project="X", status="done")  # saved as open
    sid = store.add_shot(c, cid, 1.0, 0.0, 2.0, "/nonexistent.jpg")
    store.set_vector(c, sid, np.ones(store.DIM, np.float32) / np.sqrt(store.DIM)); store.set_caption(c, sid, {"subject": "a"}, "m")
    c.execute("UPDATE clips SET client=0 WHERE id=?", (cid,))  # the stale 0 an older run left
    assert store.upsert_clip(c, "Restricted/X/a.mov", "k1", 1, 1, client=0, project="X") == (cid, False)
    row = c.execute("SELECT client, status FROM clips WHERE id=?", (cid,)).fetchone()
    assert (row["client"], row["status"]) == (1, "done")  # raised in place, not resampled
    assert store.stats(c)["vectors"] >= 1 and c.execute("SELECT count(*) FROM captions WHERE shot_id=?", (sid,)).fetchone()[0] == 1
    # a move into an open folder keeps the flag (re-pointed rows go through refresh_placement)
    c.execute("UPDATE clips SET relpath='Misc/a.mov' WHERE id=?", (cid,))
    assert store.refresh_placement(c, cid, "Misc/a.mov") is True
    assert c.execute("SELECT client FROM clips WHERE id=?", (cid,)).fetchone()[0] == 1
    # a changed file at a flagged row keeps its flag as well
    store.upsert_clip(c, "Misc/a.mov", "k2", 2, 2, client=0, project="Misc")
    assert c.execute("SELECT client FROM clips WHERE id=?", (cid,)).fetchone()[0] == 1
    c.close()


def _fresh(code, env):
    """Run code in a new interpreter (settings are cached per process), with stand-ins for the mcp and torch packages CI lacks.
    A stand-in is used only where the real module is missing, as in conftest."""
    stub = ("import sys, types\nfor n in ('mcp', 'mcp.server', 'mcp.server.fastmcp', 'torch'): sys.modules.setdefault(n, types.ModuleType(n))\n"
            "sys.modules['torch'].no_grad = lambda: (lambda f: f)\n"
            "class F:\n def __init__(s, *a): pass\n def tool(s): return lambda f: f\n def run(s): pass\n"
            "sys.modules['mcp.server.fastmcp'].FastMCP = F\n")
    return subprocess.run([sys.executable, "-c", stub + code], capture_output=True, text=True,
                          cwd=os.path.dirname(os.path.dirname(HERE)), env={**os.environ, **env})


def test_lookup_tools_in_a_fresh_process(tmp_path):
    db = str(tmp_path / "lookup.db")
    c, v, ids = _visible_lab(db); c.close()
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"footage_index": {"restricted_prefix": ["Restricted/"]}}))
    env = {"FOOTAGE_DB": db, "RP_PIPELINE_CONFIG": str(cfg), "FOOTAGE_RESTRICTED_PREFIX": ""}
    r = _fresh("from footage_index import server\n"
               "print(sorted(x['relpath'] for x in server.get_clip('.mov')))\n"
               f"print(server.similar_to({ids['Restricted/X/stale.mov']}))\n"
               "print(server.footage_stats()['clips'])\n"
               "print(len(server.get_clip('stale', include_client=True)))", env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split("\n")[:4] == ["['Misc/P/ok.mov']", "[]", "3", "1"]
    missing = tmp_path / "none" / "footage.db"
    r = _fresh("from footage_index import server\nserver.get_clip('x')", {**env, "FOOTAGE_DB": str(missing)})
    assert r.returncode != 0 and "no footage index" in r.stderr
    assert not missing.parent.exists()  # the failed lookup created nothing


def test_twins_and_self():
    c = store.connect(os.environ["FOOTAGE_DB"])
    v = np.zeros(store.DIM, dtype=np.float32); v[7] = 1
    a, _ = store.upsert_clip(c, "Misc/T/take.mov", "ka", 1, 1, project="T")
    b, _ = store.upsert_clip(c, "Misc/T/low res/take.mp4", "kb", 1, 1, project="T")
    sa = store.add_shot(c, a, 2.0, 0.0, 4.0, "/x.jpg"); sb = store.add_shot(c, b, 2.0, 0.0, 4.0, "/y.jpg")
    store.set_vector(c, sa, v); store.set_vector(c, sb, v); c.commit()
    hits = [h["id"] for h in search.find(c, "", vector=v, limit=5) if h["id"] in (sa, sb)]
    assert len(hits) == 1  # two copies of one take fold to one result
    assert sa not in [h["id"] for h in search.similar(c, sa, limit=5)]  # a shot is not its own neighbour
    c.close()


def test_restricted_prefix_is_one_prefix_or_a_list(monkeypatch, tmp_path):
    assert store.placement("Restricted/X/a.mov") == (1, "X")
    assert store.placement("Lite/Restricted/X/a.mov")[0] == 0  # a prefix matches from the start of the path only
    one, none = tmp_path / "list.json", tmp_path / "none.json"
    one.write_text(json.dumps({"footage_index": {"restricted_prefix": ["Restricted/", "Lite/Restricted/"]}}))
    none.write_text(json.dumps({"footage_index": {"restricted_prefix": []}}))
    monkeypatch.delenv("FOOTAGE_RESTRICTED_PREFIX")
    monkeypatch.setenv("RP_PIPELINE_CONFIG", str(one))
    assert [store.placement(p)[0] for p in ("Restricted/X/a.mov", "Lite/Restricted/X/a.mov", "Lite/Other/a.mov", "Outings/Restricted/a.mov")] == [1, 1, 0, 0]
    monkeypatch.setenv("RP_PIPELINE_CONFIG", str(none))
    assert store.placement("Restricted/X/a.mov")[0] == 0


def test_low_res_sibling_skipped(tmp_path=None):
    from footage_index import __main__ as cli
    tsv = os.path.join(TMP, "index.tsv")
    with open(tsv, "w") as f:
        f.write("Restricted/X/a.mov\t9000000\t1\t\nRestricted/X/low res/a.mp4\t6000000\t1\t\nRestricted/X/low res/only.mp4\t6000000\t1\t\n")
    assert [r[0] for r in cli.candidates(rows=list(cli._catalog_rows(tsv)))] == ["Restricted/X/a.mov", "Restricted/X/low res/only.mp4"]


def _unit(v):
    return (v / np.linalg.norm(v)).astype(np.float32)


def test_shoot_methods_plan(monkeypatch):
    from footage_index import edit, embed, shoot
    basis = np.eye(store.DIM, dtype=np.float32)
    tag = {t: basis[i] for i, t in enumerate(shoot.TAGS)}
    monkeypatch.setitem(shoot._probe, "m", (np.stack([tag[t] for t in shoot.TAGS]), np.arange(len(shoot.TAGS))))
    queries = {"a plate of food": tag["food"], "a mountain landscape": tag["nature"]}
    monkeypatch.setattr(embed, "text", lambda q: queries[q])
    monkeypatch.setattr(edit, "EDITS", os.path.join(TMP, "edits"))
    monkeypatch.setattr(edit, "TOOLKIT", os.path.join(TMP, "no-toolkit"))
    c = store.connect(os.path.join(TMP, "shoots.db"))

    def clip(rel, dur, fps, vecs, faces=0):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=int(rel.startswith("Restricted/")), project=rel.split("/")[1],
                                   fps=fps, duration=dur, status="done")
        for k, v in enumerate(vecs):
            sid = store.add_shot(c, cid, 2.0 + 4 * k, 4.0 * k, 4.0 * k + 4, f"/x/{cid}-{k}.jpg", motion=0.0,
                                 faces=faces, face_max=0.0, luma=0.5)
            store.set_vector(c, sid, v)

    rng = np.random.default_rng(1)
    noise = lambda: rng.normal(0, 0.02, store.DIM).astype(np.float32)
    dinner = "Misc/Outings/Dinner"
    # the low-res handoff is the best food match; its full-res sibling (same length, its stem in the name) must win
    clip(f"{dinner}/low res/P1900001_plate.mp4", 10.0, 24, [_unit(tag["food"] * 1.0 + noise())] * 2, faces=1)
    clip(f"{dinner}/P1900001.MOV", 10.0, 24, [_unit(tag["food"] * 0.97 + noise() + basis[40] * 0.2)] * 2, faces=1)
    takes = {}
    for i, dur in enumerate((11.0, 12.0, 13.0)):
        takes[i] = [_unit(tag["food"] * (0.9 - 0.1 * i) + noise() + basis[50 + i] * 0.3)] * 2
        clip(f"{dinner}/P190000{i + 2}.MOV", dur, 60 if i == 2 else 24, takes[i], faces=1)
    # a renamed render of P1900003 (same length, same picture): another copy of a used take, never a second take
    clip(f"{dinner}/render/V1-0003_P1900003.mov", 12.0, 24, takes[1], faces=1)
    for i in range(4):
        clip(f"Restricted/Hike/C{i}.MP4", 20.0 + i, 30, [_unit(tag["nature"] + noise() + basis[60 + i] * 0.3)] * 3)
    for i in range(6):
        clip(f"Misc/Other/O{i}.MP4", 30.0 + i, 30, [_unit(basis[100 + i] + noise())] * 3)
    c.commit()

    a, b = shoot.profile(c, dinner), shoot.profile(c, "Restricted/Hike")
    assert a["tags"]["food"]["strength"] > 0.5 > b["tags"]["food"]["strength"]
    assert b["tags"]["nature"]["strength"] > 0.5 > a["tags"]["nature"]["strength"]
    assert a["tags"]["people"]["strength"] > b["tags"]["people"]["strength"]
    assert a["tags"]["travel"]["evidence"] and a["fps_mix"] == {"24": 5, "60": 1}
    assert shoot.profile(c, dinner) == a  # served from the cache table
    assert shoot.profile(c, "Misc/Outings/Din")["shots"] == 0  # a prefix never takes in sibling folders

    methods = edit.load_methods(os.path.join(HERE, "fixtures", "edit-methods"))
    monkeypatch.setattr(edit, "gated_takes", lambda c, p: None)  # this fixture has no gate probes: budget 1.0
    assert edit.rank(c, dinner, methods)["methods"][0]["id"] == "dinner-test"
    top_b = edit.rank(c, "Restricted/Hike", methods)["methods"]
    assert top_b[0]["id"] == "hike-test" and top_b[0]["slot_cover"] == 1.0 and len(top_b[0]["thumbs"]) == 2
    # The take budget: a shoot with one gated take for a method of several no-reuse slots scores that share of itself.
    full = edit.rank(c, "Restricted/Hike", methods, top=None)["methods"]
    monkeypatch.setattr(edit, "gated_takes", lambda c, p: 1)
    short = {x["id"]: x for x in edit.rank(c, "Restricted/Hike", methods, top=None)["methods"]}
    for x in full:
        n = len(next(m for m in methods if m["id"] == x["id"])["slots"])
        assert short[x["id"]]["take_budget"] == round(min(1.0, 1 / n), 3)
        assert abs(short[x["id"]]["score"] - x["score"] / x["take_budget"] * min(1.0, 1 / n)) < 0.002
    # three variants sharing at most half their slots need twice the takes of one
    assert edit.take_need({"slots": [0] * 30}, 3) == 60 and edit.take_need({"slots": [0] * 30, "rules": {"reuse": True}}) == 15
    assert edit.rank(c, "Restricted/Hike", methods, top=None, variants=3)["methods"][0]["take_budget"] < 1.0

    m = next(x for x in methods if x["id"] == "dinner-test")
    fills, d, wrote = edit.plan(c, m, dinner, music="/tmp/song.wav", gate=False)
    slots = fills["slots"]
    assert all(s["path"] for s in slots) and "fills.json only" in wrote
    takes = [s["relpath"] for s in slots]
    assert len(set(takes)) == 3 and not any("low res" in t for t in takes)  # no reuse, full-res preferred
    assert slots[0]["relpath"] == f"{dinner}/P1900001.MOV" and slots[0]["low_res"]
    assert slots[2]["fps"] == 60  # half speed needs a high-frame-rate take
    for s, slot in zip(slots, m["slots"]):
        assert abs((s["out_s"] - s["in_s"]) - slot["seconds"]) < 1e-6
        assert s["in_s"] >= 0 and s["out_s"] <= 13.0
    assert json.load(open(os.path.join(d, "fills.json")))["music"] == "/tmp/song.wav"
    # a recipe path takes a method id's place: the same slot count, fills.json under the recipe's own id
    rec = dict(m, id="recipe-dinner", name="Recipe dinner")
    rpath = os.path.join(TMP, "recipe-dinner.json")
    with open(rpath, "w") as fh:
        json.dump(rec, fh)
    got = edit.get_method(rpath)
    assert got["id"] == "recipe-dinner"
    rfills, rd, _ = edit.plan(c, got, dinner, gate=False)
    assert len(rfills["slots"]) == len(m["slots"]) and rd.endswith("-recipe-dinner")
    assert len(json.load(open(os.path.join(rd, "fills.json")))["slots"]) == len(m["slots"])
    for bad in ({"edit_method": 1, "id": "x"}, [1]):
        with open(rpath, "w") as fh:
            json.dump(bad, fh)
        with pytest.raises(ValueError):
            edit.get_method(rpath)
    assert not any("V1-0003" in t for t in takes) or not any(t.endswith("P1900003.MOV") for t in takes)
    v1, p3, p2 = (c.execute("SELECT id FROM clips WHERE relpath LIKE ?", (f"%{x}",)).fetchone()[0]
                  for x in ("V1-0003_P1900003.mov", "/P1900003.MOV", "/P1900002.MOV"))
    assert edit.same_take(c, v1, p3) and not edit.same_take(c, v1, p2)
    # a slow slot on a shoot with no high-frame-rate take still fills, flagged fps_short
    hike = next(x for x in methods if x["id"] == "hike-test")
    slow = {**hike, "slots": [{**hike["slots"][0], "speed": 0.5}]}
    f = edit.plan(c, slow, "Restricted/Hike", gate=False)[0]["slots"][0]
    assert f["path"] and f["fps_short"] and f["fps"] == 30
    # all takes used once: with reuse off, a fourth slot of the same query finds only the one take left
    m4 = {**m, "slots": m["slots"][:2] * 2}
    takes4 = [s.get("relpath") for s in edit.plan(c, m4, dinner, gate=False)[0]["slots"]]
    assert len([t for t in takes4 if t]) == len({t for t in takes4 if t})
    assert not ({f"{dinner}/P1900003.MOV", f"{dinner}/render/V1-0003_P1900003.mov"} <= set(takes4))  # one take, two copies
    assert edit.trim({"duration": 3.0, "t_in": 0.0, "t_out": 3.0}, 2) == (0.5, 2.5)
    assert edit.trim({"duration": 10.0, "t_in": 8.0, "t_out": 10.0}, 3) == (7.0, 10.0)
    c.close()


def test_variants(monkeypatch):
    from footage_index import edit
    c = store.connect(os.path.join(TMP, "shoots.db"))  # the two-shoot index test_shoot_methods_plan built
    looks = os.path.join(TMP, "looks"); os.makedirs(looks, exist_ok=True)
    for lk in ("kiki", "her", "bleach"):
        open(os.path.join(looks, lk + ".json"), "w").write("{}")
    taste = os.path.join(TMP, "taste.md"); open(taste, "w").write("Kiki 130 over Her 70.\nRP Neutral over Bleach.")
    events = os.path.join(TMP, "events.jsonl")
    with open(events, "w") as f:
        f.write(json.dumps({"options": {"A": "Misc/Outings/Dinner/low res/P1900002_dish.mp4@3.0", "B": "x/y.mov@1"},
                            "choice": "A"}) + "\nnot json\n")
    for k, v in {"LOOKS": looks, "TASTE": taste, "EVENTS": events, "EDITS": os.path.join(TMP, "edits"),
                 "TOOLKIT": os.path.join(TMP, "no-toolkit")}.items():
        monkeypatch.setattr(edit, k, v)
    from footage_index import embed
    basis = np.eye(store.DIM, dtype=np.float32)
    monkeypatch.setattr(embed, "text", lambda q: basis[4] if "food" in q else basis[8])  # food, nature (TAGS order)
    methods = edit.load_methods(os.path.join(HERE, "fixtures", "edit-methods"))
    vs, root = edit.variants(c, "Misc/Outings/Dinner", 4, methods=methods, gate=False)
    assert len(vs) == 4 and os.path.exists(os.path.join(root, "variants.json"))
    plans = {}
    for v in vs:
        f = json.load(open(os.path.join(v["dir"], "fills.json")))
        m = json.load(open(os.path.join(v["dir"], "method.json")))
        plans[v["variant"]] = ({s["relpath"] for s in f["slots"] if s.get("path")}, len(m["slots"]))
        for s, slot in zip(f["slots"], m["slots"]):  # fills follow the paced method's lengths
            assert not s.get("path") or abs((s["out_s"] - s["in_s"]) - slot["seconds"]) < 1e-6
    ids = sorted(plans)
    for i in ids:
        for j in ids:
            if i < j:
                # shared takes never pass half of either plan's slots
                assert len(plans[i][0] & plans[j][0]) <= min(plans[i][1], plans[j][1]) // 2
    assert len({(v["method"], v["look"]) for v in vs}) == 4 and len({v["pace"] for v in vs}) > 1
    assert "kiki" in {v["look"] for v in vs}  # won in the profile, so offered first after the methods' own looks
    assert edit.taste(["kiki", "her", "bleach"])[1] == {"kiki"}  # a look after "over" lost
    assert any("picked before in review" in r for v in vs for r in v["reasons"])
    c.close()


# ---- gate, trim, within-method variants: synthetic shoot, probes stubbed, no models and no network volume ----
import pytest  # noqa: E402
from PIL import Image  # noqa: E402

from footage_index import edit, embed, trim  # noqa: E402
from footage_index import gate as G  # noqa: E402

_dims = {}


def fake_text(q):
    """Every distinct probe or query is its own axis (300 and up), so similarities are exact."""
    _dims.setdefault(q, 300 + len(_dims))
    v = np.zeros(store.DIM, np.float32); v[_dims[q]] = 1
    return v


SH = "Misc/Gate"


@pytest.fixture
def shoot(monkeypatch):
    monkeypatch.setattr(embed, "text", fake_text)
    monkeypatch.setattr(sys.modules[__name__], "_dims", {})  # axes are handed out in order of first use; role-fit z rides on that order
    for k, v in {"_pv": {}, "_sharp": {}, "PROBE_CACHE": None}.items():
        monkeypatch.setattr(G, k, v)
    monkeypatch.setattr(edit, "EDITS", os.path.join(TMP, "gedits"))
    monkeypatch.setattr(edit, "TOOLKIT", os.path.join(TMP, "no-toolkit"))
    c = store.connect(os.path.join(TMP, f"gate-{len(os.listdir(TMP))}.db"))
    rng, ids, n = np.random.default_rng(3), {}, [0]
    P = fake_text

    def add(rel, kind, amp, vec_parts, luma=0.5, motion=0.01, state="graded", dur=12.0, label=None, thumb=None):
        n[0] += 1
        if thumb is None:
            thumb = os.path.join(TMP, f"gt{n[0]}-{len(os.listdir(TMP))}.jpg")
            arr = (0.5 + amp * (rng.random((54, 96)) - 0.5)) if amp else np.tile(np.linspace(0.45, 0.55, 96), (54, 1))
            Image.fromarray((arr * 255).astype(np.uint8)).save(thumb)
        prof = dict(camera="DaVinci Resolve render", profile="derived") if state == "graded" else \
            dict(camera="Cam", profile="V-Log", color_space="VG")
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=0, fps=24, duration=dur, status="done", **prof)
        sid = store.add_shot(c, cid, 6.0, 4.0, 8.0, thumb, motion=motion, faces=0, face_max=0.0, luma=luma)
        v = sum(w * (basis[x] if isinstance(x, int) else P(x)) for x, w in vec_parts) + rng.normal(0, 0.02, store.DIM)
        store.set_vector(c, sid, _unit(v))
        ids.setdefault(label or kind, []).append(sid)
        return sid, thumb, v

    basis = np.eye(store.DIM, dtype=np.float32)
    place = iter(range(0, 250))
    plain = lambda: [(G.GOOD, 0.6), (next(place), 0.8)]
    for i in range(36):
        parts = plain() + ([(edit.THEMES["feast"], 0.5)] if i % 2 == 0 else [])
        add(f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov", "ok", 0.30 + 0.01 * i, parts)
    for i in range(8):
        add(f"{SH}/g/blur_P{2000000 + i}.mov", "blur", 0, [(G.BAD[0], 0.6), (next(place), 0.8)])
    for i in range(2):
        add(f"{SH}/g/dark_P{3000000 + i}.mov", "dark", 0.5, plain(), luma=0.02)
        add(f"{SH}/g/blown_P{3100000 + i}.mov", "blown", 0.5, plain(), luma=0.97)
    for i in range(3):
        add(f"{SH}/g/side_P{3200000 + i}.mov", "side", 0.95, [(G.GOOD, 0.6), (G.SIDE, 0.9), (next(place), 0.8)])
        add(f"{SH}/g/smear_P{3300000 + i}.mov", "smear", 0.95, plain(), motion=0.9)
    for i in range(2):
        add(f"{SH}/g/keeper_P{3400000 + i}.mov", "keeper", 0.95, [(G.BAD[1], 0.9), (G.GOOD, 0.1), (next(place), 0.8)])
    door = os.path.join(TMP, f"door-{len(os.listdir(TMP))}.jpg")  # shot through a doorway: sharp, bright enough, 60% black
    arr = 0.5 + 0.5 * (rng.random((54, 96)) - 0.5)
    arr[:, 38:] = 0.0
    Image.fromarray((arr * 255).astype(np.uint8)).save(door)
    add(f"{SH}/g/door_P3500000.mov", "door", 0, plain(), thumb=door)
    for i in range(8):
        add(f"{SH}/o/orig_P{4000000 + i}.mov", "orig", 0.5, plain(), state="original")
    # an ok take again in another folder, low res: a copy at the same second
    v0 = c.execute("SELECT s.thumb, v.embedding FROM shots s JOIN vec_shots v ON v.shot_id = s.id WHERE s.id = ?",
                   (ids["ok"][30],)).fetchone()
    add(f"{SH}/copy/low res/x_P1900030.mp4", "copy", 0, [], thumb=v0[0])
    store.set_vector(c, ids["copy"][0], np.frombuffer(v0[1], np.float32))
    # two takes of one place, both strong on a query: near-duplicates that must not both be picked
    for k in range(2):
        add(f"{SH}/g/dup{k}_P{5000000 + k}.mov", "dup", 0.9, [(G.GOOD, 0.6), (240, 0.8), ("qdup", 0.9)])
    c.commit()
    return c, ids


def test_gate_reasons_and_states(shoot):
    c, ids = shoot
    g = G.load(c, SH)
    why = {g.rows[i]["id"]: g.reason[i] for i in range(g.n)}
    flag = {g.rows[i]["id"]: g.flag[i] for i in range(g.n)}
    for kind, reason in (("dark", "dark"), ("blown", "blown"), ("orig", "other_state"), ("copy", "copy"), ("door", "mostly_black")):
        assert {why[s] for s in ids[kind]} == {reason} and {flag[s] for s in ids[kind]} == {None}, kind
    # judged against the shoot's own spread: these pass, flagged and ranked under every unflagged shot's own score
    # a blurred shot fails the keeper probe as well as the sharpness cut, and keeper is the flag that acts, so it is named
    for kind, f in (("blur", "keeper"), ("side", "sideways"), ("smear", "motion"), ("keeper", "keeper")):
        assert {why[s] for s in ids[kind]} == {None} and {flag[s] for s in ids[kind]} == {f}, kind
    i = next(i for i in range(g.n) if g.flag[i] == "keeper")
    assert g.base[i] == pytest.approx(g.keeper[i] + G.SHARP_W * g.sharp_z[i] - G.FLAG_PEN)
    i = next(i for i in range(g.n) if g.flag[i] == "soft")  # a label only: no penalty
    assert g.base[i] == pytest.approx(g.keeper[i] + G.SHARP_W * g.sharp_z[i])
    assert g.state == "graded" and g.summary()["passes"] == int(g.ok.sum()) > 10
    k = G.counts(g.summary())
    assert k["considered"] == g.n and k["passed"] == int(g.ok.sum()) and sum(k["dropped"].values()) == g.n - k["passed"]
    assert "soft" not in k["dropped"] and k["flagged"]["keeper"] >= len(ids["blur"]) and k["flagged"]["soft"] and k["flagged"] == g.summary()["flags"]
    assert G.tell(k)[0] == f"{k['passed']} of {g.n} shots pass the gate" and G.tell(k)[2].startswith("flagged, still offered: ")
    st = g.states
    assert set(st) == {"graded", "original:Cam/V-Log/VG"} and st["original:Cam/V-Log/VG"] == {"shots": 8, "unique": 8, "gated": None}
    assert st["graded"]["unique"] == st["graded"]["shots"] - 1 and st["graded"]["gated"] == int(g.ok.sum())  # the copy is not in the population
    assert why[ids["ok"][30]] is None  # the copy lost, not the take
    assert G.load(c, SH, state="original:Cam/V-Log/VG").state.startswith("original")
    with pytest.raises(ValueError):
        G.load(c, SH, state="nope")
    assert g.sheet(os.path.join(TMP, "gate-sheet.jpg")) and os.path.exists(os.path.join(TMP, "gate-sheet.jpg"))
    ex = G.load(c, SH, exclude={"shots": [ids["ok"][20]], "takes": ["P1900021"]})
    r = {ex.rows[i]["id"]: ex.reason[i] for i in range(ex.n)}
    assert r[ids["ok"][20]] == "excluded" and r[ids["ok"][21]] == "excluded"
    # an excluded shot takes the take's other copy at that second with it
    ex = G.load(c, SH, exclude={"shots": [ids["ok"][30]]})
    r = {ex.rows[i]["id"]: ex.reason[i] for i in range(ex.n)}
    assert r[ids["ok"][30]] == "excluded" and r[ids["copy"][0]] == "excluded"


METHOD = {"id": "m-test", "fps": 30, "rules": {}, "slots": [
    {"role": "establishing wide", "seconds": 2.0, "query": "qa", "move": "static", "speed": 1},
    {"role": "close on hands detail", "seconds": 1.5, "query": "qb", "move": "push", "speed": 1},
    {"role": "burst", "seconds": 0.4, "query": "qdup", "move": "static", "speed": 1},
    {"role": "payoff", "seconds": 1.0, "query": "qdup", "move": "static", "speed": 1}]}


def test_plan_notes_snap(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    g = G.load(c, SH)
    # METHOD runs at the default 120 bpm: on a 0.5 s period the grid cuts fall at 2.0, 3.5, 4.0 and 5.0 s
    notes = {"period": 0.5, "bpm": 120.0, "onsets": [2.04, 2.1, 3.6, 4.9], "strength": [2.0, 4.0, 1.0, 2.0]}
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g, trim_mode="centre", notes=notes)
    assert [s["cut_s"] for s in f["slots"]] == [2.1, 3.5, 4.0, 4.9]  # strongest in window; 1.0 is under the floor; none near 4.0
    assert [round(s["seconds"], 3) for s in f["slots"]] == [2.1, 1.4, 0.5, 0.9]
    assert f["route"] == "notes" and f["cuts_on_onset"] == 2
    beats = [round(0.5 * k, 3) for k in range(0, 40)]
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g, trim_mode="centre", beats=beats)
    assert f["route"] == "grid" and "cuts_on_onset" not in f
    with pytest.raises(ValueError, match="both"):
        edit.fill_slots(c, METHOD, SH + "/", gate=g, beats=beats, notes=notes)
    bf, nf = tmp_path / "b.json", tmp_path / "n.json"
    bf.write_text(json.dumps({"beats_s": beats})); nf.write_text(json.dumps(notes))
    from footage_index import __main__ as cli
    with pytest.raises(SystemExit):
        cli.main(["plan", "m-test", SH, "--beats", str(bf), "--notes", str(nf)])


def test_pace_for_notes():
    m = {"rules": {"snap_to_beat": True}, "bpm": [100, 140]}
    assert [edit.pace_for(m, k) for k in range(3)] == [1.0, round(120 / 140, 3), round(120 / 100, 3)]  # no file: as before
    assert [edit.pace_for(m, k, 60 / 130) for k in range(3)] == [1.0, round(130 / 140, 3), round(130 / 100, 3)]
    assert edit.pace_for({"rules": {}, "bpm": [100, 140]}, 1, 0.4) == 0.85  # no flag, no change


def test_gate_counts_warn_when_the_frame_rules_drop_most_shots():
    s = lambda rej, passes, flags=None: {"shots": 100, "passes": passes, "rejects": rej, "flags": flags or {}}
    # a second camera and copies are structure, not a verdict on the pictures: 30 of the 30 judged pass
    assert G.counts(s({"other_state": 60, "copy": 10}, 30))["warning"] is None
    k = G.counts(s({"dark": 50, "copy": 20}, 30, {"soft": 9}))  # 30 of the 80 the frame rules judged
    assert "under half the shots the frame rules judged pass (30 of 80)" in k["warning"] and "--sheet" in k["warning"]
    assert G.tell(k) == ["30 of 100 shots pass the gate", "dropped: dark 50, copy 20", "flagged, still offered: soft 9",
                         "warning: " + k["warning"]]
    assert G.counts({"shots": 5, "passes": 5, "rejects": {}})["flagged"] == {}  # a summary from before flags existed


def test_plan_gated_one_state_exclusions_diversity(shoot, monkeypatch):
    c, ids = shoot
    g = G.load(c, SH, exclude={"takes": ["P1900005"]})
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g)
    assert f["gate"] == G.counts(g.summary())  # the plan says what the gate held back
    ok = {g.rows[i]["id"] for i in range(g.n) if g.ok[i]}
    picks = [s for s in f["slots"] if s.get("path")]
    assert len(picks) == 4 and all(s["shot_id"] in ok for s in picks)
    assert {s["state"] for s in picks} == {"graded"} and f["state"] == "graded"  # one colour state
    assert len({s["take"] for s in picks}) == 4  # the copy of P1900030 and its original are one take
    assert "P1900005" not in {s["take"] for s in picks}
    # a flagged shot comes after every unflagged one that fits, whatever its score; with nothing else left it still fills
    # a shot flagged motion or keeper comes after every other one that fits, whatever its score; soft and sideways only
    # label, so such a shot is picked when its score wins; with nothing else left a pushed shot still fills
    pushed = np.array([x in G.PUSH for x in g.flag])
    label = np.array([x in ("soft", "sideways") for x in g.flag])
    by_id = {g.rows[i]["id"]: g.flag[i] for i in range(g.n)}
    g.base = g.base + 100.0 * pushed
    again = [s for s in edit.fill_slots(c, METHOD, SH + "/", gate=g)["slots"] if s.get("path")]
    assert pushed.any() and len(again) == 4 and not any(by_id[s["shot_id"]] in G.PUSH for s in again)
    g.base = g.base + 1000.0 * label
    again = [s for s in edit.fill_slots(c, METHOD, SH + "/", gate=g)["slots"] if s.get("path")]
    assert label.any() and any(by_id[s["shot_id"]] in ("soft", "sideways") for s in again)
    g.flag = ["keeper"] * g.n
    assert len([s for s in edit.fill_slots(c, METHOD, SH + "/", gate=g)["slots"] if s.get("path")]) == 4
    g = G.load(c, SH, exclude={"takes": ["P1900005"]})
    vs = [fake_text("x")] and [np.frombuffer(c.execute("SELECT embedding FROM vec_shots WHERE shot_id=?", (s["shot_id"],)).fetchone()[0], np.float32) for s in picks]
    assert all(float(a @ b) < edit.MAX_COS for i, a in enumerate(vs) for b in vs[:i])  # the dup place is used once
    o = edit.fill_slots(c, METHOD, SH + "/", gate=G.load(c, SH, state="original:Cam/V-Log/VG"))
    assert all(s["relpath"].startswith(f"{SH}/o/") for s in o["slots"] if s.get("path"))
    # a nameless take (no camera id) falls back to edit.same_take: two copies of one picture, same length
    c2 = store.connect(os.path.join(TMP, "nameless.db"))
    v = _unit(np.random.default_rng(1).normal(size=store.DIM)).astype(np.float32)
    for rel in ("a/x.mov", "b/y.mov"):
        cid, _ = store.upsert_clip(c2, f"N/{rel}", rel, 1, 1, fps=24, duration=5.0)
        store.set_vector(c2, store.add_shot(c2, cid, 2.0, 0, 4, "/none.jpg"), v)
    k = G.take_keys(c2, {1: ("N/a/x.mov", 5.0), 2: ("N/b/y.mov", 5.0)})
    assert k[1] == k[2]


def test_a_take_with_speech_is_left_out_of_a_method_plan(shoot):
    from footage_index import edit
    c, _ = shoot
    first = edit.fill_slots(c, METHOD, SH + "/", gate=G.load(c, SH), trim_mode="centre")
    assert first["speech"]["left_out"] == [] and "transcribed" in first["speech"]["note"]
    rel = first["slots"][0]["relpath"]
    cid = c.execute("SELECT id FROM clips WHERE relpath=?", (rel,)).fetchone()[0]
    add = "INSERT INTO speech(clip_id, t_in, t_out, text) VALUES (?,0,1,?)"
    c.execute(add, (cid, "um"))
    assert edit.talking(c, SH + "/") == set()  # a stray word is not a talking take
    c.execute(add, (cid, "so here we are"))
    again = edit.fill_slots(c, METHOD, SH + "/", gate=G.load(c, SH), trim_mode="centre")
    assert again["speech"] == {"left_out": [rel]} and rel not in [s.get("relpath") for s in again["slots"]]
    c.rollback()


def test_plan_trim_and_beats(shoot, monkeypatch):
    c, _ = shoot
    calls = []
    monkeypatch.setattr(trim, "span", lambda r, length, handle=0.0: calls.append(length) or (1.0, 1.0 + length, "stub curve"))
    g = G.load(c, SH)
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g)
    assert len(calls) == 4 and f["slots"][0]["trim"] == "stub curve" and f["slots"][0]["in_s"] == 1.0
    calls.clear()
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g, trim_mode="centre")  # the centred trim stays reachable
    assert not calls and f["slots"][0]["trim"].startswith("centred") and f["slots"][0]["in_s"] == 5.0
    beats = [round(0.5 * k, 3) for k in range(1, 40)]
    f = edit.fill_slots(c, METHOD, SH + "/", gate=g, beats=beats)
    half = {round(0.25 * k, 3) for k in range(2, 80)}  # beats and half beats
    for s in f["slots"]:
        assert s["cut_s"] in half and abs((s["out_s"] - s["in_s"]) - s["seconds"]) < 1e-6
    assert f["music_in_s"] == 0.5 and edit.fill_slots(c, METHOD, SH + "/", gate=g, beats=beats, beat_start=8)["music_in_s"] == 4.5
    # a "same take" slot keeps in = the previous out
    m = {**METHOD, "slots": [METHOD["slots"][0], {**METHOD["slots"][3], "query": "same take, punch in"}]}
    s0, s1 = edit.fill_slots(c, m, SH + "/", gate=g)["slots"]
    assert s1["relpath"] == s0["relpath"] and s1["in_s"] == s0["out_s"] and "previous take" in s1["trim"]


def test_fill_slots_asks_again_when_every_candidate_is_taken(monkeypatch):
    from footage_index import edit

    def one(c, method, slot, prefix, used=(), **kw):  # the variety rule left a single candidate
        rel = "x/free.mov" if "x/held.mov" in used else "x/held.mov"
        return [{"relpath": rel, "duration": 10.0, "t": 5.0, "t_in": 4.0, "t_out": 6.0, "id": 1, "sim": 0.1, "thumb": "", "fps": 24}]

    monkeypatch.setattr(edit, "candidates", one)
    monkeypatch.setattr(edit, "talking", lambda c, prefix: set())
    m = {"id": "m", "slots": [{"role": "r", "query": "q", "seconds": 1.0}]}
    f = edit.fill_slots(None, m, "x", others=[({"x/held.mov"}, 1)], trim_mode="centre")
    assert f["slots"][0]["relpath"] == "x/free.mov"


def test_variants_within_method(shoot, tmp_path=None):
    c, _ = shoot
    m = {**METHOD, "slots": METHOD["slots"][:3]}
    vs, root, budget = edit.variants_within(c, m, SH, 3)
    assert len(vs) == 3 and {v["method"] for v in vs} == {"m-test"} and "feast" in {v["theme"] for v in vs}
    # three no-reuse variants of 3 slots, each sharing at most half with the others, need 3 * (1 + 1) = 6 takes
    assert budget["need"] == 6 and budget["short"] == (budget["gated_takes"] < 6)
    assert json.load(open(os.path.join(root, "variants.json")))["budget"] == budget
    plans = {}
    for v in vs:
        f = json.load(open(os.path.join(v["dir"], "fills.json")))
        assert f["slots"] and json.load(open(os.path.join(v["dir"], "method.json")))["id"] == "m-test"
        assert os.path.exists(os.path.join(v["dir"], "minors.jpg"))  # every pick, child-like first, for a person to read
        assert all(s["kid"] is not None for s in f["slots"] if s.get("path"))
        plans[v["variant"]] = {s["relpath"] for s in f["slots"] if s.get("path")}
    assert len({frozenset(p) for p in plans.values()}) == 3
    assert all(len(plans[i] & plans[j]) <= 1 for i in plans for j in plans if i < j)
    # a second method on the same shoot, told what the first one used, does not open on the same takes
    vs2, _, _ = edit.variants_within(c, {**m, "id": "m-test-2"}, SH, 1, avoid=[root])
    f2 = json.load(open(os.path.join(vs2[0]["dir"], "fills.json")))
    assert {s["relpath"] for s in f2["slots"] if s.get("path")} != plans[1]


def _exclude(monkeypatch, tmp_path, body):
    """Point the edits folder at tmp_path and write the shoot's exclude file there (body: a dict, or any JSON value)."""
    monkeypatch.setattr(edit, "EDITS", str(tmp_path))
    with open(edit.exclude_path(SH), "w") as f:
        json.dump(body, f)


def test_build_gate_reads_the_exclude_file(shoot, monkeypatch, tmp_path):
    c, ids = shoot
    monkeypatch.setattr(edit, "EDITS", str(tmp_path))
    why = lambda g: {g.rows[i]["id"]: g.reason[i] for i in range(g.n)}
    assert "excluded" not in why(edit.build_gate(c, SH)).values()  # no file, nothing excluded
    _exclude(monkeypatch, tmp_path, {"takes": ["P1900005"], "shots": [ids["ok"][7]], "why": {"P1900005": "a minor"}, "ask_owner": []})
    r = why(edit.build_gate(c, SH))
    assert r[ids["ok"][5]] == r[ids["ok"][7]] == "excluded" and r[ids["ok"][6]] != "excluded"


def test_exclude_file_with_an_unread_key_is_refused(shoot, monkeypatch, tmp_path):
    c, ids = shoot
    _exclude(monkeypatch, tmp_path, {"why": {"P1900005": "a minor"}, "exclude": ["P1900005"]})  # a key the gate does not read
    with pytest.raises(ValueError, match=r"gate-exclude\.json: unknown key 'exclude'"):
        edit.build_gate(c, SH)
    _exclude(monkeypatch, tmp_path, {"takes": "P1900005"})  # a string would be read one letter at a time
    with pytest.raises(ValueError, match="'takes' must be a list"):
        edit.build_gate(c, SH)
    _exclude(monkeypatch, tmp_path, ["P1900005"])
    with pytest.raises(ValueError, match="expected an object"):
        edit.build_gate(c, SH)
    with open(edit.exclude_path(SH), "w") as f:
        f.write("{")
    with pytest.raises(ValueError, match="not valid JSON"):
        edit.build_gate(c, SH)


def _swap_setup(monkeypatch, tmp_path, **fills):
    """Point the edits folder at tmp_path, give METHOD a fills.json (extra keys, such as state, ride along), and stub the
    sheet maker. Returns the list the thumbs of each sheet are appended to."""
    sheets = []
    monkeypatch.setattr(edit, "_absheet", lambda paths, out, title=None: sheets.append(list(paths)) or {"labels": {"A": 1, "B": 2}})
    monkeypatch.setattr(edit, "EDITS", str(tmp_path))
    os.makedirs(edit.out_dir(METHOD["id"], SH), exist_ok=True)
    with open(os.path.join(edit.out_dir(METHOD["id"], SH), "fills.json"), "w") as f:
        json.dump({"slots": [{"slot": n} for n in range(1, 5)], **fills}, f)
    return sheets


def _thumbs(c, like):
    return {r[0] for r in c.execute("SELECT s.thumb FROM shots s JOIN clips cl ON cl.id = s.clip_id WHERE cl.relpath LIKE ?", (like,))}


def test_swap_does_not_offer_an_excluded_take(shoot, monkeypatch, tmp_path):
    c, ids = shoot
    sheets = _swap_setup(monkeypatch, tmp_path)
    dup = {c.execute("SELECT thumb FROM shots WHERE id = ?", (i,)).fetchone()[0] for i in ids["dup"]}  # best match for slot 4's query
    edit.swap(c, METHOD, SH, 4, gate=False)  # the ungated path still works, and offers a dup take
    assert dup & set(sheets[-1])
    edit.swap(c, METHOD, SH, 4)  # control: the default is the gate, and with no exclude list it still offers a dup take
    assert dup & set(sheets[-1])
    _exclude(monkeypatch, tmp_path, {"takes": ["P5000000", "P5000001"]})
    r = edit.swap(c, METHOD, SH, 4)  # the list now applies to the same call
    assert r["letters"] == ["A", "B"] and sheets[-1] and not dup & set(sheets[-1])
    edit.swap(c, METHOD, SH, 4, gate=False)  # and gate=False still opts out of it
    assert dup & set(sheets[-1])


def test_swap_draws_from_the_state_the_plan_was_made_with(shoot, monkeypatch, tmp_path):
    """Slot 2: the one slot with two free takes in the original state, as well as in the graded one."""
    c, _ = shoot
    graded, original = _thumbs(c, f"{SH}/g/%") | _thumbs(c, f"{SH}/copy/%"), _thumbs(c, f"{SH}/o/%")
    sheets = _swap_setup(monkeypatch, tmp_path)
    edit.swap(c, METHOD, SH, 2)  # fills.json names no state: the gate's own pick, graded
    assert sheets[-1] and set(sheets[-1]) <= graded
    edit.swap(c, METHOD, SH, 2, state="original:Cam/V-Log/VG")  # an explicit state wins
    assert sheets[-1] and set(sheets[-1]) <= original
    sheets = _swap_setup(monkeypatch, tmp_path, state="original:Cam/V-Log/VG")  # a plan made with --state original
    edit.swap(c, METHOD, SH, 2)
    assert sheets[-1] and set(sheets[-1]) <= original
    edit.swap(c, METHOD, SH, 2, state="graded")
    assert sheets[-1] and set(sheets[-1]) <= graded


def _manifest(d, spans, root="/Volumes/Main"):
    """A hand-built v2 manifest, no fills.json: spans is [(relpath, in, out)]."""
    os.makedirs(d, exist_ok=True)
    ids = {r: f"s{k + 1}" for k, r in enumerate(dict.fromkeys(r for r, _, _ in spans))}
    m = {"version": 2, "speech": False, "fps": 24, "sources": [{"id": i, "path": f"{root}/{r}"} for r, i in ids.items()],
         "clips": [{"name": "m-test", "spans": [{"source": ids[r], "in": a, "out": b} for r, a, b in spans]}]}
    with open(os.path.join(d, "manifest.json"), "w") as f:
        json.dump(m, f)
    return str(d)


def test_check_fails_a_manifest_that_names_excluded_footage(shoot, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, ids = shoot
    ok = lambda i: f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov"
    clean = _manifest(tmp_path / "clean", [(ok(1), 1.0, 3.0), (ok(2), 0.0, 2.0)])
    monkeypatch.setattr(edit, "EDITS", str(tmp_path))
    with pytest.raises(ValueError, match="no exclude list"):  # a mistyped shoot cannot pass by finding nothing to check
        edit.check(c, SH, [clean])
    _exclude(monkeypatch, tmp_path, {"takes": ["P1900005", ok(9)], "shots": [ids["ok"][7], ids["ok"][30]]})
    copy = f"{SH}/copy/low res/x_P1900030.mp4"  # a low-res copy of ok 30: the shot's exclusion takes it along
    take = _manifest(tmp_path / "take", [(ok(1), 1, 3), (ok(5), 9, 11), (ok(9), 0, 2)])  # 9 to 11 s is past the take's only keyframe window
    shot = _manifest(tmp_path / "shot", [(ok(7), 5, 6), (ok(7), 8, 10), (copy, 3, 5)])
    away = _manifest(tmp_path / "away", [(f"{SH}/z/not-indexed_P1900005.mov", 0, 2)], root="/mnt/other")
    assert edit.check(c, SH, [clean]) == []
    t = edit.check(c, SH, [take])
    assert len(t) == 2 and "span 2" in t[0] and "excluded take P1900005" in t[0] and f"excluded take {ok(9)}" in t[1] and "span 3" in t[1]
    s = edit.check(c, SH, [shot])
    assert len(s) == 2 and "span 1" in s[0] and str(ids["ok"][7]) in s[0] and "span 3" in s[1] and str(ids["copy"][0]) in s[1]  # 8 to 10 s clears the window
    assert len(edit.check(c, SH, [away])) == 1  # not in the index: found by the take id in the file name
    assert len(edit.check(c, SH, [clean, take, shot, away])) == 5
    nowhere = edit.check(c, SH, [str(tmp_path / "nowhere"), take])  # a plan that cannot be read is a line, and the rest still run
    assert len(nowhere) == 3 and "cannot read manifest.json" in nowhere[0] and "span 2" in nowhere[1]
    with open(os.path.join(clean, "manifest.json"), "w") as f:
        json.dump({"sources": [], "clips": []}, f)
    assert "no spans" in edit.check(c, SH, [clean])[0]
    # a hand-built manifest that is malformed is a line naming its plan, and the plans after it still run
    bad = {"unknown source": {"sources": [], "clips": [{"spans": [{"source": "s9", "in": 0, "out": 1}]}]},
           "no in/out": {"sources": [{"id": "s1", "path": f"/V/{ok(1)}"}], "clips": [{"spans": [{"source": "s1", "start": 0, "end": 1}]}]},
           "not an object": []}
    dirs = []
    for name, body in bad.items():
        dirs.append(str(tmp_path / name.replace(" ", "-").replace("/", "-")))
        os.makedirs(dirs[-1])
        with open(os.path.join(dirs[-1], "manifest.json"), "w") as f:
            json.dump(body, f)
    m = edit.check(c, SH, dirs + [take])
    assert len(m) == 3 + 2 and all("malformed manifest" in x and x.endswith("not checked") and d in x for x, d in zip(m, dirs))
    assert "span 2" in m[3]
    # the CLI exits non-zero naming the spans, and prints a one-line pass for clean plans
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    with pytest.raises(SystemExit) as e:
        cli.main(["check", SH, take, shot])
    assert "span 2" in str(e.value) and "4 span(s) use footage" in str(e.value) and "0 plan(s) not checked" in str(e.value)
    with pytest.raises(SystemExit) as e:  # plans that could not be read are counted apart from spans
        cli.main(["check", SH, take, str(tmp_path / "nowhere"), dirs[0]])
    assert "2 span(s) use footage" in str(e.value) and "2 plan(s) not checked" in str(e.value)
    ok_plan = _manifest(tmp_path / "ok", [(ok(1), 1.0, 3.0)])
    cli.main(["check", SH, ok_plan])
    assert "1 plan(s) clean" in capsys.readouterr().out


def test_plan_swap_defaults_to_the_gate(shoot, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, ids = shoot
    sheets = _swap_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    monkeypatch.setattr(edit, "get_method", lambda mid: METHOD)
    dup = {c.execute("SELECT thumb FROM shots WHERE id = ?", (i,)).fetchone()[0] for i in ids["dup"]}
    original = _thumbs(c, f"{SH}/o/%")
    cli.main(["plan", "m-test", SH, "--swap", "4"])  # control: no exclude list, the gate still offers a dup take
    assert dup & set(sheets[-1])
    _exclude(monkeypatch, tmp_path, {"takes": ["P5000000", "P5000001"]})
    cli.main(["plan", "m-test", SH, "--swap", "4"])  # the exclude list applies without a flag
    assert sheets[-1] and not dup & set(sheets[-1])
    cli.main(["plan", "m-test", SH, "--swap", "4", "--no-gate"])  # --no-gate opts out
    assert dup & set(sheets[-1])
    cli.main(["plan", "m-test", SH, "--swap", "2", "--state", "original:Cam/V-Log/VG"])  # --state reaches the gate
    assert sheets[-1] and set(sheets[-1]) <= original
    assert "sheet:" in capsys.readouterr().out


@pytest.fixture
def composed(shoot, monkeypatch, tmp_path):
    """The synthetic shoot with METHOD planned (centred trims) under tmp_path, a toolkit stand-in that writes a manifest, and a
    sheet maker that seals each key as rpstills.absheet does (<out>.key/key.json). Its letters run backwards from the input
    order, so a test cannot pass by reading a letter as a position. Returns (c, sheets, fills, d): sheets[slot] is {letter:
    thumb} in candidate order, kept for the test only; no command prints it."""
    # These tests need slots 2 and 4 to share a free take among their five candidates. They were written around a pool
    # where the shoot's soft third stood behind the rest, so they keep that here; the default (G.PUSH) has its own test.
    monkeypatch.setattr(G, "PUSH", ("motion", "keeper", "soft", "sideways"))
    import types
    c, _ = shoot
    sheets = {}

    def absheet(paths, out, title=None):
        labels = {k: {"source": os.path.abspath(p)} for k, p in zip("ABCDEFGHI"[:len(paths)][::-1], paths)}
        os.makedirs(out + ".key", exist_ok=True)
        with open(out + ".key/key.json", "w") as f:
            json.dump({"labels": labels}, f)
        sheets[int(title.split()[1])] = {k: v["source"] for k, v in labels.items()}
        return {"labels": labels}

    def to_manifest(method, picks):
        return {"sources": [{"id": f"s{k}", "path": x["source_path"]} for k, x in enumerate(picks, 1)],
                "clips": [{"name": method["id"], "spans": [{"source": f"s{k}", "in": x["in"], "out": x["out"]}
                                                           for k, x in enumerate(picks, 1)]}]}

    toolkit = types.ModuleType("rpresolve")
    toolkit.methods = types.SimpleNamespace(to_manifest=to_manifest)
    monkeypatch.setitem(sys.modules, "rpresolve", toolkit)
    monkeypatch.setattr(edit, "_absheet", absheet)
    monkeypatch.setattr(edit, "EDITS", str(tmp_path))
    fills, d, wrote = edit.plan(c, METHOD, SH, trim_mode="centre")
    assert wrote == "fills.json and manifest.json"
    return c, sheets, fills, d


def _take_of(c, thumb):
    g = edit.build_gate(c, SH)
    return next(g.take[i] for i in range(g.n) if os.path.abspath(g.rows[i]["thumb"]) == thumb)


def _read(d, name):
    with open(os.path.join(d, name)) as f:
        return f.read()


def test_slots_sheet_makes_a_sealed_sheet_per_slot(composed):
    c, sheets, fills, d = composed
    r = edit.slots_sheet(c, METHOD, SH)
    assert r["dir"] == d and sorted(r["sheets"]) == [1, 2, 3, 4] and not r["skipped"]
    for n, s in r["sheets"].items():
        assert s["sheet"] == os.path.join(d, f"swap-{n}", "sheet.jpg") and s["letters"] == sorted(sheets[n])
        assert os.path.exists(os.path.join(d, f"swap-{n}.key", "key.json"))
        mine = {_take_of(c, t) for t in sheets[n].values()}
        assert not mine & {f["take"] for f in fills["slots"] if f["slot"] != n}  # the plan's other takes are not offered
    # the key stays in its sealed files: nothing the call returns names a take
    blob = json.dumps(r)
    assert not any(t in blob for ts in sheets.values() for t in ts.values())
    assert not any(t in blob for f in fills["slots"] for t in (f["relpath"], f["take"]))
    # a slot with fewer than two free takes gets no sheet, keeps its take, and the others still run
    short = {**METHOD, "id": "m-skip", "slots": [METHOD["slots"][0], {**METHOD["slots"][1], "seconds": 99.0}]}
    edit.plan(c, short, SH, trim_mode="centre")
    r = edit.slots_sheet(c, short, SH)
    assert sorted(r["sheets"]) == [1] and list(r["skipped"]) == [2] and "nothing to choose between" in r["skipped"][2]
    with pytest.raises(ValueError, match="slot 2: no sheet"):
        edit.compose(c, short, SH, {"2": "A"})


def test_compose_applies_one_pick_per_slot(composed):
    c, sheets, fills, d = composed
    edit.slots_sheet(c, METHOD, SH)
    letter = lambda n, k: list(sheets[n])[k]  # the k-th candidate's letter on slot n's sheet
    assert len(sheets[4]) == 5
    # Slot 4's last candidate is a candidate only while slot 2 still holds its take: once slot 2 is swapped, that take is freed,
    # ranks higher on slot 4, and pushes it out of the top five. Applied one swap at a time, the second pick is refused.
    picks = {"2": letter(2, 1), "4": letter(4, 4)}
    plan_before = {n: _read(d, n) for n in ("fills.json", "manifest.json")}
    edit.swap(c, METHOD, SH, 2, letter(2, 1), trim_mode="centre")
    with pytest.raises(ValueError, match="no longer a free candidate"):
        edit.swap(c, METHOD, SH, 4, letter(4, 4), trim_mode="centre")
    for n, text in plan_before.items():
        with open(os.path.join(d, n), "w") as f:
            f.write(text)
    r = edit.compose(c, METHOD, SH, {"2": picks["2"].lower(), "4": picks["4"]}, trim_mode="centre")  # the same two picks (one in lower case), read against the plan the sheets were made from
    new = r["fills"]["slots"]
    assert r["wrote"] == "fills.json and manifest.json" and r["dir"] == d
    assert new[1]["thumb"] == list(sheets[2].values())[1] and new[3]["thumb"] == list(sheets[4].values())[4]
    assert new[1]["take"] != fills["slots"][1]["take"] and new[3]["take"] != fills["slots"][3]["take"]
    assert new[0] == fills["slots"][0] and new[2] == fills["slots"][2]  # slots with no pick keep their take
    assert json.loads(_read(d, "fills.json")) == r["fills"] and r["fills"]["state"] == fills["state"]
    spans = json.loads(_read(d, "manifest.json"))["clips"][0]["spans"]  # the manifest follows the picks
    srcs = {x["id"]: x["path"] for x in json.loads(_read(d, "manifest.json"))["sources"]}
    assert [srcs[sp["source"]] for sp in spans] == [f["path"] for f in new]
    assert [(sp["in"], sp["out"]) for sp in spans] == [(f["in_s"], f["out_s"]) for f in new]


def test_compose_refuses_and_writes_nothing(composed, monkeypatch, tmp_path):
    c, sheets, fills, d = composed
    edit.slots_sheet(c, METHOD, SH)
    letter = lambda n, k: list(sheets[n])[k]
    snap = lambda: {n: _read(d, n) for n in ("fills.json", "manifest.json")}
    before = snap()

    def refused(picks, why):
        with pytest.raises(ValueError, match=why):
            edit.compose(c, METHOD, SH, picks, trim_mode="centre")
        assert snap() == before

    shared = next(t for t in sheets[2].values() if t in sheets[4].values())  # one take on two slots' sheets
    refused({"2": next(k for k, t in sheets[2].items() if t == shared), "4": next(k for k, t in sheets[4].items() if t == shared)},
            "slots 2 and 4 picked the same take")
    refused({"1": "Z"}, "slot 1: no letter Z on that sheet")
    refused({"9": "A"}, "the method has slots 1 to 4")
    for bad in ({}, {"x": "A"}, ["A"], {"1": "A", "01": "B"}):
        refused(bad, "picks: expected")
    # a take the exclude list rules out after the sheet was made: refused, and the good pick beside it is not written either
    _exclude(monkeypatch, tmp_path, {"takes": [_take_of(c, list(sheets[2].values())[1])]})
    refused({"1": letter(1, 1), "2": letter(2, 1)}, "slot 2 .: that take is on the shoot's exclude list")
    assert edit.compose(c, METHOD, SH, {"1": letter(1, 1)}, trim_mode="centre")["fills"]["slots"][0]["thumb"] == list(sheets[1].values())[1]
    shutil.rmtree(os.path.join(d, "swap-3.key"))
    before = snap()
    refused({"3": "A"}, "slot 3: no sheet")


def test_slots_sheet_applies_the_exclude_list(composed, monkeypatch, tmp_path):
    c, sheets, fills, d = composed
    edit.slots_sheet(c, METHOD, SH)
    gone = _take_of(c, list(sheets[2].values())[1])
    assert gone in {_take_of(c, t) for s in sheets.values() for t in s.values()}  # control: with no list it is offered
    _exclude(monkeypatch, tmp_path, {"takes": [gone]})
    assert sorted(edit.slots_sheet(c, METHOD, SH)["sheets"]) == [1, 2, 3, 4]
    assert gone not in {_take_of(c, t) for s in sheets.values() for t in s.values()}  # now on no sheet
    edit.slots_sheet(c, METHOD, SH, gate=False)  # and gate=False still opts out of it
    assert gone in {_take_of(c, t) for s in sheets.values() for t in s.values()}


def test_compose_judges_a_take_not_a_file(composed, monkeypatch):
    """Slot 4's pick is another file of the take picked on slot 2: one take, so picking both is picking it twice."""
    c, sheets, fills, d = composed
    edit.slots_sheet(c, METHOD, SH)
    l2, l4 = list(sheets[2])[1], next(k for k, t in sheets[4].items() if t not in sheets[2].values())
    take2, thumb4, real = _take_of(c, sheets[2][l2]), sheets[4][l4], edit._slot_cands

    def cands(*a):
        return [{**r, "take": take2} if os.path.abspath(r["thumb"]) == thumb4 else r for r in real(*a)]

    monkeypatch.setattr(edit, "_slot_cands", cands)
    before = {n: _read(d, n) for n in ("fills.json", "manifest.json")}
    with pytest.raises(ValueError, match="slots 2 and 4 picked the same take"):
        edit.compose(c, METHOD, SH, {"2": l2, "4": l4}, trim_mode="centre")
    assert {n: _read(d, n) for n in before} == before


def test_compose_allows_one_take_twice_when_the_method_reuses(composed):
    c, sheets, _, _ = composed
    rm = {**METHOD, "id": "m-reuse", "rules": {"reuse": True}}
    edit.plan(c, rm, SH, trim_mode="centre")
    edit.slots_sheet(c, rm, SH)
    shared = next(t for t in sheets[2].values() if t in sheets[4].values())
    letter = lambda n: next(k for k, t in sheets[n].items() if t == shared)
    r = edit.compose(c, rm, SH, {"2": letter(2), "4": letter(4)}, trim_mode="centre")
    assert r["fills"]["slots"][1]["take"] == r["fills"]["slots"][3]["take"] == _take_of(c, shared)


def test_slots_sheet_and_compose_follow_the_plans_colour_state(composed, monkeypatch):
    """The gate is built once per call, from the state given, else the plan's (the synthetic shoot has too few original takes
    to sheet a whole method from, so this watches the state the gate is asked for; test_swap_draws_from_the_state... shows the
    state decides the takes)."""
    c, sheets, fills, d = composed
    state, own, real, seen = "original:Cam/V-Log/VG", fills["state"], edit.build_gate, []
    monkeypatch.setattr(edit, "build_gate", lambda c_, prefix, st=None: seen.append(st) or real(c_, prefix, st))
    assert own and own != state
    edit.slots_sheet(c, METHOD, SH)
    assert seen == [own]  # none given: the plan's
    edit.slots_sheet(c, METHOD, SH, state=state)
    assert seen[1:] == [state]  # an explicit state wins
    edit.slots_sheet(c, METHOD, SH)  # the plan's sheets again
    edit.compose(c, METHOD, SH, {"1": list(sheets[1])[1]}, trim_mode="centre")
    assert seen[-1] == own
    with pytest.raises(ValueError, match="no longer a free candidate"):  # the original state has no such take for slot 1
        edit.compose(c, METHOD, SH, {"1": list(sheets[1])[1]}, trim_mode="centre", state=state)
    assert seen[-1] == state and len(seen) == 5


def test_compose_trims_as_asked(composed, monkeypatch):
    c, sheets, _, _ = composed
    edit.slots_sheet(c, METHOD, SH)
    calls = []
    monkeypatch.setattr(trim, "span", lambda r, length, handle=0.0: calls.append(length) or (1.0, 1.0 + length, "stub curve"))
    k = list(sheets[2])[1]
    s = edit.compose(c, METHOD, SH, {"2": k}, trim_mode="centre")["fills"]["slots"][1]
    assert not calls and s["trim"].startswith("centred") and s["in_s"] != 1.0  # --trim centre never reads the curve
    s = edit.compose(c, METHOD, SH, {"2": k})["fills"]["slots"][1]  # motion is the default
    assert calls == [1.5] and s["trim"] == "stub curve" and (s["in_s"], s["out_s"]) == (1.0, 2.5)


def test_swap_and_compose_keep_the_beat_laid_cut(composed, monkeypatch):
    """A plan made with --beats has slot lengths and music cuts off the nominal; a pick takes the slot's, not the method's."""
    c, sheets, _, d = composed
    beats = [round(0.5 * k, 3) for k in range(1, 40)]
    nominal = [edit.slot_seconds(METHOD, s) for s in METHOD["slots"]]
    plan = edit.plan(c, METHOD, SH, trim_mode="centre", beats=beats)[0]["slots"]
    assert [s["seconds"] for s in plan] != nominal and all(s["cut_s"] for s in plan)
    asked, real = [], edit.candidates
    monkeypatch.setattr(edit, "candidates", lambda *a, **k: asked.append(k.get("seconds")) or real(*a, **k))
    edit.slots_sheet(c, METHOD, SH)
    assert asked == [s["seconds"] for s in plan]  # a take must fit the length the plan laid
    kept = lambda f, old: (f["seconds"], f["cut_s"]) == (old["seconds"], old["cut_s"]) and f["thumb"] != old["thumb"] \
        and abs(f["out_s"] - f["in_s"] - f["seconds"]) < 1e-6
    other = lambda n: next(k for k, t in sheets[n].items() if t != os.path.abspath(plan[n - 1]["thumb"]))  # a take the plan does not hold
    assert kept(edit.swap(c, METHOD, SH, 3, other(3), trim_mode="centre")["fills"]["slots"][2], plan[2])
    edit.plan(c, METHOD, SH, trim_mode="centre", beats=beats)  # start again from the beat-laid plan
    edit.slots_sheet(c, METHOD, SH)
    t3 = _take_of(c, sheets[3][other(3)])
    l2 = next(k for k, t in sheets[2].items() if t != os.path.abspath(plan[1]["thumb"]) and _take_of(c, t) != t3)
    new = edit.compose(c, METHOD, SH, {"2": l2, "3": other(3)}, trim_mode="centre")["fills"]["slots"]
    assert kept(new[1], plan[1]) and kept(new[2], plan[2]) and new[0] == plan[0] and new[3] == plan[3]
    seconds = [f["seconds"] for f in new]
    assert [s["seconds"] for s in json.loads(_read(d, "method.json"))["slots"]] == seconds  # method.json follows the plan's cuts
    spans = json.loads(_read(d, "manifest.json"))["clips"][0]["spans"]
    assert [round(sp["out"] - sp["in"], 6) for sp in spans] == seconds  # and so does the manifest


def test_per_slot_sheets_are_for_short_methods(composed):
    c, _, _, _ = composed
    long = {**METHOD, "id": "m-long", "slots": (METHOD["slots"] * 3)[:11]}
    edit._short({**METHOD, "slots": (METHOD["slots"] * 3)[:10]})  # ten is allowed
    for call in (lambda: edit.slots_sheet(c, long, SH), lambda: edit.compose(c, long, SH, {"1": "A"})):
        with pytest.raises(ValueError, match="m-long has 11 slots; per-slot sheets are for 10 or fewer"):
            call()
    with pytest.raises(ValueError, match="no plan at"):
        edit.slots_sheet(c, {**METHOD, "id": "m-unplanned"}, SH)


def test_cli_slots_sheet_and_compose(composed, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, sheets, fills, d = composed
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    monkeypatch.setattr(edit, "get_method", lambda mid: METHOD)
    cli.main(["slots-sheet", "m-test", SH])
    out = capsys.readouterr().out
    assert "slot 4:" in out and "letters" in out and "4 sheet(s)" in out
    assert not any(t in out for ts in sheets.values() for t in ts.values())  # the key is not printed
    picks = tmp_path / "picks.json"
    picks.write_text(json.dumps({"1": list(sheets[1])[1]}))
    cli.main(["compose", "m-test", SH, str(picks), "--trim", "centre"])
    assert "wrote fills.json and manifest.json" in capsys.readouterr().out
    assert json.loads(_read(d, "fills.json"))["slots"][0]["thumb"] == list(sheets[1].values())[1]
    _exclude(monkeypatch, tmp_path, {"takes": [_take_of(c, list(sheets[2].values())[1])]})
    picks.write_text(json.dumps({"2": list(sheets[2])[1]}))
    with pytest.raises(SystemExit, match="exclude list"):
        cli.main(["compose", "m-test", SH, str(picks), "--trim", "centre"])


def _variant(d, name="v2-top", method=None):
    """Move the plan folder d under <edits>/<shoot>-<method>-variants/<name>/, as plan --variants writes it, so the plain
    <edits>/<shoot>-<method>/ no longer exists."""
    root = os.path.join(edit.EDITS, f"{edit.slug(SH)}-{(method or METHOD)['id']}-variants")
    os.makedirs(root, exist_ok=True)
    return shutil.move(d, os.path.join(root, name))


def test_swap_sheet_and_compose_act_on_a_variants_folder(composed, monkeypatch, tmp_path):
    c, sheets, fills, d = composed
    v = _variant(d)
    with pytest.raises(ValueError, match="no plan at"):  # the old resolution is still the default
        edit.slots_sheet(c, METHOD, SH)
    r = edit.slots_sheet(c, METHOD, SH, plan_dir=v)
    assert r["dir"] == v and sorted(r["sheets"]) == [1, 2, 3, 4] and os.path.exists(os.path.join(v, "swap-3.key", "key.json"))
    assert not os.path.exists(d)
    letter = lambda n, k: list(sheets[n])[k]
    new = edit.compose(c, METHOD, SH, {"1": letter(1, 1)}, trim_mode="centre", plan_dir=v)
    assert new["dir"] == v and new["fills"]["slots"][0]["thumb"] == list(sheets[1].values())[1]
    assert json.loads(_read(v, "fills.json")) == new["fills"] and "manifest.json" in new["wrote"]
    assert edit.swap(c, METHOD, SH, 2, letter(2, 1), trim_mode="centre", plan_dir=v)["dir"] == v
    assert not os.path.exists(d)  # nothing was written to the plain folder
    # the exclude list applies in a variants folder as it does in a plain one
    _exclude(monkeypatch, tmp_path, {"takes": [_take_of(c, list(sheets[3].values())[1])]})
    with pytest.raises(ValueError, match="exclude list"):
        edit.compose(c, METHOD, SH, {"3": letter(3, 1)}, trim_mode="centre", plan_dir=v)
    with pytest.raises(ValueError, match="holds a plan of other-method"):  # a variants folder of another method
        with open(os.path.join(v, "fills.json"), "w") as f:
            json.dump({**fills, "method": "other-method"}, f)
        edit.slots_sheet(c, METHOD, SH, plan_dir=v)


def test_variant_dir_resolves_vk_under_the_method_variants_folder(composed):
    c, sheets, fills, d = composed
    v1, v10 = _variant(d, "v1-top"), os.path.join(os.path.dirname(d), f"{edit.slug(SH)}-{METHOD['id']}-variants", "v10-night")
    os.makedirs(v10)
    assert edit.variant_dir(METHOD["id"], SH, "v1") == v1  # v1 does not take in v10
    assert edit.variant_dir(METHOD["id"], SH, "v10") == v10 and edit.variant_dir(METHOD["id"], SH, "v1-top") == v1
    with pytest.raises(ValueError, match=r"no variant 'v2'.*v1-top, v10-night"):
        edit.variant_dir(METHOD["id"], SH, "v2")
    with pytest.raises(ValueError, match="no variant 'v1'"):
        edit.variant_dir("m-none", SH, "v1")
    os.makedirs(os.path.join(os.path.dirname(v1), "v1-dusk"))
    with pytest.raises(ValueError, match="several variant 'v1'"):
        edit.variant_dir(METHOD["id"], SH, "v1")


def test_variant_dir_ignores_backups_and_files(composed):
    c, sheets, fills, d = composed
    v1 = _variant(d, "v1-top")
    root = os.path.dirname(v1)
    shutil.copytree(v1, v1 + ".bak-old")  # the real variants folders hold dated backups of a plan
    for stray in ("variants.json", "variants.json.bak-old", "v1-notes"):
        open(os.path.join(root, stray), "w").close()
    assert edit.variant_dir(METHOD["id"], SH, "v1") == v1 and edit.variant_dir(METHOD["id"], SH, "v1-top") == v1
    with pytest.raises(ValueError) as e:
        edit.variant_dir(METHOD["id"], SH, "v2")
    assert "v1-top.bak-old" in str(e.value) and "variants.json" not in str(e.value) and "v1-notes" not in str(e.value)


def test_cli_variant_and_plan_dir(composed, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, sheets, fills, d = composed
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    monkeypatch.setattr(edit, "get_method", lambda mid: METHOD)
    v = _variant(d, "v3-top")
    cli.main(["slots-sheet", "m-test", SH, "--variant", "v3"])
    assert "4 sheet(s)" in capsys.readouterr().out
    assert os.path.exists(os.path.join(v, "swap-1.key", "key.json"))
    picks = tmp_path / "picks.json"
    picks.write_text(json.dumps({"1": list(sheets[1])[1]}))
    cli.main(["compose", "m-test", SH, str(picks), "--trim", "centre", "--plan-dir", v])
    assert f"to {v}" in capsys.readouterr().out
    cli.main(["plan", "m-test", SH, "--swap", "2", "--variant", "v3"])
    assert "sheet:" in capsys.readouterr().out and os.path.exists(os.path.join(v, "swap-2.key", "key.json"))
    for argv, why in ((["plan", "m-test", SH, "--variant", "v3"], "--variant and --plan-dir pick the plan folder for --swap"),
                      (["compose", "m-test", SH, str(picks), "--variant", "v9"], "no variant 'v9'"),
                      (["slots-sheet", "m-test", SH, "--plan-dir", str(tmp_path / "nowhere")], "no plan at")):
        with pytest.raises(SystemExit, match=why):
            cli.main(argv)
    with pytest.raises(SystemExit):  # one or the other
        cli.main(["slots-sheet", "m-test", SH, "--variant", "v3", "--plan-dir", v])
    # an empty value never falls back to the default folder; a file is not a plan
    (tmp_path / "afile").write_text("x")
    for argv, why in ((["slots-sheet", "m-test", SH, "--variant", ""], "no variant ''"),
                      (["slots-sheet", "m-test", SH, "--plan-dir", ""], "empty plan folder"),
                      (["plan", "m-test", SH, "--swap", "1", "--plan-dir", ""], "empty plan folder"),
                      (["slots-sheet", "m-test", SH, "--plan-dir", str(tmp_path / "afile")], "no plan at"),
                      # plan --variants builds plans; the picker flags are for --swap only
                      (["plan", "m-test", SH, "--variants", "2", "--variant", "v3"], "pick the plan folder for --swap"),
                      (["plan", "m-test", SH, "--variants", "2", "--plan-dir", v], "pick the plan folder for --swap"),
                      (["plan", "m-test", SH, "--variants", "2", "--swap", "1", "--variant", "v3"], "pick the plan folder for --swap")):
        with pytest.raises(SystemExit, match=why):
            cli.main(argv)


def test_check_covers_the_manifests_music_file(shoot, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, ids = shoot
    ok = lambda i: f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov"
    song = tmp_path / "Night Drive.wav"
    song.write_bytes(b"x")
    locked = tmp_path / "locked.wav"
    locked.write_bytes(b"x")
    locked.chmod(0)
    _exclude(monkeypatch, tmp_path, {"takes": ["P1900005"]})

    def plan(name, music):
        d = _manifest(tmp_path / name, [(ok(1), 1.0, 3.0)])
        with open(os.path.join(d, "manifest.json")) as f:
            m = json.load(f)
        if music is not None:
            m["music"] = music
        with open(os.path.join(d, "manifest.json"), "w") as f:
            json.dump(m, f)
        return d

    assert edit.check(c, SH, [plan("none", None), plan("fine", {"path": str(song), "in": 0.0})]) == []
    gone = edit.check(c, SH, [plan("gone", {"path": str(tmp_path / "missing.wav"), "in": 0})])
    assert len(gone) == 1 and "music" in gone[0] and "missing.wav: not on this machine" in gone[0]
    if os.geteuid() != 0:
        assert "not readable" in edit.check(c, SH, [plan("locked", {"path": str(locked), "in": 0})])[0]
    # an exclude list that names the music file, by stem, basename or path suffix, ignoring case
    for take in ("night drive", "NIGHT DRIVE.WAV", f"{tmp_path.name}/Night Drive"):
        _exclude(monkeypatch, tmp_path, {"takes": [take]})
        hit = edit.check(c, SH, [plan("hit", {"path": str(song), "in": 0})])
        assert len(hit) == 1 and f"excluded take {take}" in hit[0] and "Night Drive.wav" in hit[0]
    _exclude(monkeypatch, tmp_path, {"takes": ["P1900005"]})
    odd = edit.check(c, SH, [plan("odd", "song.wav"), plan("odd2", {"in": 0})])
    assert len(odd) == 2 and all("music has no path" in x and x.endswith("not checked") for x in odd)
    # only the path is read, as the toolkit's exclude_music_matches does: "in" may be missing
    assert edit.check(c, SH, [plan("noin", {"path": str(song)})]) == []
    # the spans and the music are both reported, and the CLI counts the music apart from the spans
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    both = _manifest(tmp_path / "both", [(ok(5), 0.0, 2.0)])
    with open(os.path.join(both, "manifest.json")) as f:
        m = json.load(f)
    m["music"] = {"path": str(tmp_path / "missing.wav"), "in": 0}
    with open(os.path.join(both, "manifest.json"), "w") as f:
        json.dump(m, f)
    with pytest.raises(SystemExit) as e:
        cli.main(["check", SH, both])
    assert "1 span(s) use footage" in str(e.value) and "1 music file problem(s)" in str(e.value) and "0 plan(s) not checked" in str(e.value)
    locked.chmod(0o600)


def test_trim_rules():
    ts = np.arange(1, 121) / trim.FPS   # 10 s of curve
    still = np.full(len(ts), 0.01)
    peak = still.copy(); peak[(ts > 3.9) & (ts < 4.1)] = 0.05; peak[(ts > 6.0) & (ts < 6.3)] = 0.6
    a, b, why = trim.choose(ts, peak, 3.0, 0.25, 10.0)
    assert abs((a + b) / 2 - 4.0) < 0.1 and "peak" in why  # the subject's apex, not the camera whip at 6 s
    whip = np.full(len(ts), 0.3); whip[(ts > 5.0) & (ts < 5.2)] = 0.1
    a, b, why = trim.choose(ts, whip, 3.0, 0.25, 10.0)
    assert abs((a + b) / 2 - 5.1) < 0.15 and "least smeared" in why  # a window all over the cap takes its stillest frame
    move = still.copy(); move[(ts > 0.3) & (ts <= 4)] = 0.3; move[(ts > 6.2) & (ts < 6.8)] = 0.3
    a, b, why = trim.choose(ts, move, 3.0, 1.5, 10.0)
    assert a >= 3.99 and b <= 6.2 and "settled" in why  # opens after the move, ends before the next smear
    edge = still.copy(); edge[ts < 0.3] = 0.9
    a, b, _ = trim.choose(ts, edge, 0.1, 0.5, 10.0)
    assert a >= trim.EDGE
    late = still.copy(); late[ts > 9.9] = 0.9
    a, b, _ = trim.choose(ts, late, 9.9, 0.5, 10.0)
    assert b <= 10.0 - trim.EDGE
    with pytest.raises(ValueError):
        trim.choose(ts, still, 1.0, 9.8, 10.0)  # no room for 0.2 s margins
    beats = [0.5 * k for k in range(1, 20)]
    assert trim.beat_units(0.25, 120) == 0.5 and trim.beat_units(0.2, 150) == 0.5 and trim.beat_units(4.0, 120) == 8
    assert trim.beat_units(0.05, 120) == 0.5  # never under half a beat
    with pytest.raises(ValueError, match="at least two"):
        trim.fit_grid([1.0], 120)
    assert trim.fit_grid(beats, 120) == beats and trim.fit_grid(beats, 70) == beats[::2] and len(trim.fit_grid(beats, 230)) == 2 * len(beats) - 1
    assert trim.beat_time(beats, 1.5) == 1.25 and trim.beat_time(beats, -1) == 0.0 and trim.beat_time(beats, 19) == 10.0
    assert trim.continue_span(4.0, 1.0, 10.0)[:2] == (4.0, 5.0) and trim.continue_span(9.5, 1.0, 10.0) is None


def test_trim_curve_from_video(monkeypatch):
    path = os.path.join(TMP, "still-then-moving.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=gray:s=320x180:d=3:r=24",
                    "-f", "lavfi", "-i", "testsrc2=s=320x180:d=3:r=24", "-filter_complex", "[0][1]concat=n=2:v=1", path], check=True)
    ts, m = trim.curve(path, 0.0, 6.0)
    assert m[ts < 2.8].max() < 0.01 < m[ts > 3.3].mean()
    monkeypatch.setattr(trim, "ROOTS", [TMP])
    a, b, why = trim.span({"relpath": "still-then-moving.mp4", "duration": 6.0, "t": 3.0}, 1.0)
    assert b <= 3.1 and "settled" in why  # a hold on the still half, not the moving one


def test_role_names_the_probe_before_the_query():
    """A face slot reads the face probe even when its query says 'wide'; a role no row names reads its query."""
    from footage_index import edit as E, gate as G

    class Fake:
        n, motion_z = 3, np.zeros(3)

        def zt(self, text):
            return {G.SIZES["close"]: np.array([2.0, 0.0, -1.0]), G.SIZES["wide"]: np.array([-1.0, 0.0, 2.0]),
                    G.SUBJECTS["figure"]: np.array([0.0, 2.0, 0.0])}.get(text, np.zeros(3))

    fit, z = E.role_fit(Fake(), {"role": "face", "query": "a person in front of a wide place"})
    assert z.argmax() == 0 and fit[0] == E.ROLE_W * 2.0
    assert E.role_fit(Fake(), {"role": "figure", "query": "one person small in a wide view"})[1].argmax() == 1
    assert E.role_fit(Fake(), {"role": "b-roll", "query": "a wide view of the valley"})[1].argmax() == 2
    assert E.role_fit(Fake(), {"role": "b-roll", "query": "nothing a row names"})[1] is None
    # A face slot also wants a detected face, while one is left; other roles do not.
    Fake.face = np.array([0.0, 0.05, 0.05])
    every = np.ones(3, bool)
    assert E.role_mask(Fake(), {"role": "face"}, z, every).tolist() == [True, False, False]  # floor first, face has none left
    assert E.role_mask(Fake(), {"role": "face"}, None, every).tolist() == [False, True, True]
    assert E.role_mask(Fake(), {"role": "figure"}, None, every).all()


def test_trim_hold_penalises_mid_pan(monkeypatch):
    ts = np.arange(1, 121) / trim.FPS   # 10 s of curve
    pan = np.full(len(ts), 0.01); pan[(ts > 4.5) & (ts < 5.5)] = 0.15   # a pan right at the keyframe, inside any hold there
    a, b, _ = trim.choose(ts, pan, 5.0, 3.0, 10.0)
    assert not ((ts > a + trim.SETTLE_S) & (ts < b - trim.SETTLE_S) & (pan > 0.1)).any()   # the still window beats the mid-pan one
    monkeypatch.setattr(trim, "MID_W", 0.0)
    a0, b0, _ = trim.choose(ts, pan, 5.0, 3.0, 10.0)
    assert ((ts > a0 + trim.SETTLE_S) & (ts < b0 - trim.SETTLE_S) & (pan > 0.1)).any()    # without the penalty the pan window wins
    monkeypatch.undo()
    # busy handheld everywhere, except one stretch that is still inside and shakes only at its edges: edge motion does not lose
    m = np.full(len(ts), 0.06)
    m[(ts > 3.3) & (ts <= 4.7)] = 0.01
    m[(ts > 3.0) & (ts <= 3.3)] = 0.09; m[(ts > 4.7) & (ts <= 5.0)] = 0.09
    a, b, _ = trim.choose(ts, m, 4.0, 2.0, 10.0)
    assert 3.0 <= a <= 3.4   # lands on the still stretch, edge motion and all, not on the busy 0.06 elsewhere


PLATE = lambda effect, seconds, fps=24: trim.plate_need(effect, seconds, fps)


def test_plate_constants_match_the_toolkit_and_need_includes_margin():
    assert trim.PLATE_FRAMES == {"scale-window": 37, "crop-window": 26}  # windowplate.PLATE_FRAMES in the toolkit
    assert abs(PLATE("scale-window", 4.0) - (37 / 24 + trim.PLATE_MARGIN)) < 1e-9
    assert abs(PLATE("crop-window", 4.0) - (26 / 24 + trim.PLATE_MARGIN)) < 1e-9
    assert abs(PLATE("crop-window", 0.25) - (6 / 24 + trim.PLATE_MARGIN)) < 1e-9  # a short span never gets to full frame: its own frames
    assert PLATE("zoom-push", 4.0) == 0.0 and PLATE(None, 4.0) == 0.0
    w = {**METHOD, "fps": 24, "slots": [METHOD["slots"][0], {**METHOD["slots"][1], "effect": "scale-window"}]}
    assert edit._handle(w, 1) == PLATE("scale-window", 1.5) and edit._handle(w, 0) == 0.0 and edit._handle(w, 2) == 0.0


def test_trim_leaves_the_window_handle():
    ts = np.arange(1, 121) / trim.FPS
    still = np.full(len(ts), 0.01)
    h = PLATE("scale-window", 3.0)  # 1.64 s
    a, b, _ = trim.choose(ts, still, 9.5, 1.0, 10.0)
    assert b > 10.0 - h  # without a handle the hold runs to the 0.2 s edge, the case the draft farm refused
    a, b, _ = trim.choose(ts, still, 9.5, 1.0, 10.0, h)
    assert b <= 10.0 - h + 1e-9 and abs((b - a) - 1.0) < 1e-6
    a, b, _ = trim.choose(ts, still, 9.5, 0.25, 10.0, h)  # a burst keeps it too
    assert b <= 10.0 - h + 1e-9
    with pytest.raises(ValueError):
        trim.choose(ts, still, 1.0, 8.5, 10.0, h)  # the take cannot give both the slot and the plate
    assert trim.continue_span(7.6, 1.0, 10.0) and trim.continue_span(7.6, 1.0, 10.0, h) is None


def test_fills_leave_the_window_handle(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    seen = []
    monkeypatch.setattr(trim, "span", lambda r, length, handle=0.0: seen.append((length, handle)) or (1.0, 1.0 + length, "stub"))
    w = {**METHOD, "fps": 24, "slots": [METHOD["slots"][0], {**METHOD["slots"][1], "effect": "scale-window"},
                                        {**METHOD["slots"][3], "effect": "crop-window"}]}
    f = edit.fill_slots(c, w, SH + "/", gate=G.load(c, SH))
    assert [h for _, h in seen] == [PLATE("scale-window", 1.5), PLATE("crop-window", 1.0), 0.0]
    assert not any(s.get("plate_short") for s in f["slots"])
    # centred trim leaves it too, and a take that cannot give it is marked
    r = {"duration": 6.0, "t_in": 5.0, "t_out": 6.0, "t": 5.5}
    h = PLATE("scale-window", 1.5)
    assert edit.trim(r, 1.0)[1] == 6.0 and edit.trim(r, 1.0, h)[1] <= 6.0 - h + 1e-9
    base = {"id": 1, "thumb": "t", "sim": 0, "fps": 30, "relpath": "x.mov", "t": 5.2}
    ok = edit.fill(w, w["slots"][0], 1, {**base, **r}, None, 1.0, h)
    assert "plate_short" not in ok and ok["out_s"] <= 6.0 - h + 1e-9
    short = edit.fill(w, w["slots"][0], 1, {**base, "duration": 1.2, "t_in": 0.0, "t_out": 1.2}, None, 1.0, h)
    assert "plate plus 0.1s margin" in short["plate_short"] and "refuses below the plate" in short["plate_short"]
    nolen = edit.fill(w, w["slots"][0], 1, {**base, "duration": None, "t_in": 0.0, "t_out": 1.2}, (0.0, 1.0, "x"), 1.0, h)
    assert "plate_short" not in nolen  # no length in the index: nothing to compare, so no false mark
    note = edit._write(w, {"slots": [short], "shoot": SH, "method": w["id"]}, str(tmp_path / "short"))
    assert "slot(s) 1 leave less than the window plate plus 0.1s margin" in note and "only below the plate itself" in note


def test_swap_candidates_and_picks_keep_the_handle(shoot, monkeypatch):
    c, _ = shoot
    w = {**METHOD, "fps": 24, "slots": [METHOD["slots"][0], {**METHOD["slots"][1], "effect": "scale-window"}]}
    seen = []
    monkeypatch.setattr(edit, "candidates", lambda c, m, s, p, **kw: seen.append(kw["seconds"]) or [])
    edit._slot_cands(c, w, 1, SH, {"slots": [{"slot": 1, "seconds": 2.0}, {"slot": 2, "seconds": 1.5}]}, False)
    assert seen == [2.0 + PLATE("scale-window", 1.5)]


def _with_effects(d, effects, fps=24):
    path = os.path.join(d, "manifest.json")
    m = json.load(open(path))
    m["fps"], m["effects"] = fps, [{"span_index": i, "effect": e} for i, e in effects]
    json.dump(m, open(path, "w"))
    return d


def test_check_fails_a_window_the_previous_shot_cannot_play_under(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    ok = lambda i: f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov"  # 12 s takes
    _exclude(monkeypatch, tmp_path, {})
    build = lambda name, out, effect, span_s=2.0: _with_effects(
        _manifest(tmp_path / name, [(ok(1), out - 2, out), (ok(2), 0.0, span_s)]), [(1, effect)])
    # scale-window: 37 frames = 1.54 s; the draft farm's test is 0.02 s under that
    assert edit.check(c, SH, [build("fine", 10.0, "scale-window")]) == []  # 2.0 s left
    assert edit.check(c, SH, [build("edge", 10.45, "scale-window")]) == []  # 1.55 s left
    line, = edit.check(c, SH, [build("tight", 11.0, "scale-window")])  # 1.0 s left: the case the farm refused
    assert "span 2 scale-window" in line and "1.00s after its out point" in line and "needs 1.54s" in line
    assert edit.check(c, SH, [build("crop-ok", 10.9, "crop-window")]) == []  # 26 frames = 1.08 s, 1.1 s left
    assert len(edit.check(c, SH, [build("crop-bad", 11.1, "crop-window")])) == 1
    assert edit.check(c, SH, [build("short-span", 11.6, "crop-window", 0.25)]) == []  # a 6-frame span needs only 6 frames
    assert edit.check(c, SH, [_with_effects(_manifest(tmp_path / "none", [(ok(1), 9.0, 11.0), (ok(2), 0.0, 2.0)]), [(1, "zoom-push")])]) == []
    assert edit.check(c, SH, [build("a", 11.0, "scale-window"), build("fine", 10.0, "scale-window")]) == [line.replace("tight", "a")]


def test_check_names_the_unfilled_slots_of_a_fills_only_plan(shoot, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, _ = shoot
    _exclude(monkeypatch, tmp_path, {})
    d = tmp_path / "short-plan"
    os.makedirs(d)
    json.dump({"slots": [{"slot": 1, "path": "/x"}, {"slot": 2, "path": None, "unfilled": "no unused take long enough"},
                         {"slot": 3, "path": None, "unfilled": "x"}]}, open(d / "fills.json", "w"))
    line, = edit.check(c, SH, [str(d)])
    assert "slot(s) 2, 3 unfilled" in line and "not a complete plan" in line and line.endswith("not checked")
    with pytest.raises(SystemExit) as e:  # non-zero, and counted as a plan not checked
        cli.main(["check", SH, str(d)])
    assert "slot(s) 2, 3 unfilled" in str(e.value) and "1 plan(s) not checked" in str(e.value)
    os.remove(d / "fills.json")
    assert "cannot read manifest.json" in edit.check(c, SH, [str(d)])[0]  # no fills.json: the old message


def test_rerun_into_a_fixed_folder_cannot_leave_a_stale_manifest_that_passes(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    _exclude(monkeypatch, tmp_path, {})
    ok = lambda i: f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov"
    d = _manifest(tmp_path / "plan", [(ok(1), 0.0, 2.0), (ok(2), 0.0, 2.0)])
    assert edit.check(c, SH, [d]) == []  # an old complete plan
    json.dump({"slots": [{"slot": 1, "path": "/x", "seconds": 2.0}, {"slot": 2, "path": None, "unfilled": "x", "seconds": 2.0}]},
              open(os.path.join(d, "fills.json"), "w"))  # the new run left slot 2 unfilled but the manifest is still here
    line, = edit.check(c, SH, [d])
    assert "slot(s) 2 unfilled" in line and line.endswith("not checked")
    # the planner removes it: a fills-only write deletes the manifest of the run before
    w = {**METHOD, "slots": METHOD["slots"][:2]}
    fills = {"fills": 1, "method": w["id"], "shoot": SH, "slots": [{"slot": 1, "role": "r", "seconds": 2.0, "path": "/x"},
                                                                    {"slot": 2, "role": "r", "seconds": 1.5, "path": None}]}
    assert "fills.json only" in edit._write_files(w, fills, d)
    assert not os.path.exists(os.path.join(d, "manifest.json")) and os.path.exists(os.path.join(d, "fills.json"))
    # a manifest of another size than fills.json's slots is stale too, with every slot filled
    d2 = _manifest(tmp_path / "plan2", [(ok(1), 0.0, 2.0), (ok(2), 0.0, 2.0)])
    json.dump({"slots": [{"slot": n, "path": "/x"} for n in (1, 2, 3)]}, open(os.path.join(d2, "fills.json"), "w"))
    line, = edit.check(c, SH, [d2])
    assert "2 spans but fills.json has 3 slots" in line and line.endswith("not checked")
    json.dump({"slots": [{"slot": n, "path": "/x"} for n in (1, 2)]}, open(os.path.join(d2, "fills.json"), "w"))
    assert edit.check(c, SH, [d2]) == []


def test_check_rounds_the_out_frame_like_the_draft_farm(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    ok = lambda i: f"{SH}/g/clip-{i:03d}_P{1900000 + i}.mov"
    _exclude(monkeypatch, tmp_path, {})
    c.execute("UPDATE clips SET duration = 11.51 WHERE relpath = ?", (ok(1),))
    build = lambda name, dur: (c.execute("UPDATE clips SET duration = ? WHERE relpath = ?", (dur, ok(1))),
                               _with_effects(_manifest(tmp_path / name, [(ok(1), 7.98333, 9.98333), (ok(2), 0.0, 2.0)]),
                                             [(1, "scale-window")]))[1]
    # out 9.98333 s is frame 240 at 24 fps (10.0 s): the farm sees 1.51 s left of 1.5208 needed and refuses; unrounded it is 1.527
    line, = edit.check(c, SH, [build("farm-refuses", 11.51)])
    assert "span 2 scale-window" in line and "1.51s after its out point" in line
    assert edit.check(c, SH, [build("clear", 11.54)]) == []  # 1.54 s left after frame 240


def test_variants_print_the_plate_note(shoot, monkeypatch, tmp_path, capsys):
    from footage_index import __main__ as cli
    c, _ = shoot
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    v = {"variant": 1, "dir": "d", "method": "m-test", "theme": None, "look": None, "pace": "x", "score": 1.0, "takes": 3,
         "unfilled": [], "reasons": ["r"], "plate_note": "slot(s) 2 leave less than the window plate plus 0.1s margin"}
    monkeypatch.setattr(edit, "get_method", lambda mid: METHOD)
    monkeypatch.setattr(edit, "variants_within", lambda *a, **k: ([v], "root", {"short": False}))
    monkeypatch.setattr(edit, "variants", lambda *a, **k: ([v], "root"))
    cli.main(["plan", "m-test", SH, "--variants", "1"])
    cli.main(["plan", "--variants", "1", SH])
    out = capsys.readouterr().out
    assert out.count("slot(s) 2 leave less than the window plate") == 2


def test_candidates_need_a_keyframe_the_handle_leaves_reachable(shoot):
    c, _ = shoot
    c.execute("UPDATE shots SET t = 11.8, t_in = 11.0, t_out = 12.0")  # 12 s takes, keyframe near the end
    g = G.load(c, SH)
    slot = METHOD["slots"][0]
    h = PLATE("scale-window", 3.0)  # 1.64 s
    run = lambda handle, gate: edit.candidates(c, METHOD, slot, SH + "/", limit=5, gate=gate, seconds=2.0 + handle, handle=handle,
                                               ctx={"need": 2.0 + handle})
    assert run(0.0, g)  # without a handle the take is a candidate
    assert run(h, g) == [] and run(h, None) == []  # trim.choose would end the hold by 12 - 1.64 and lose the keyframe at 11.8
    c.execute("UPDATE shots SET t = 10.0")
    assert run(h, G.load(c, SH)) and run(h, None)  # a keyframe before the handle stays reachable


def test_plan_with_too_few_takes_is_caught_by_check(shoot, monkeypatch, tmp_path):
    c, _ = shoot
    _exclude(monkeypatch, tmp_path, {})
    big = {**METHOD, "id": "m-big", "slots": [{**METHOD["slots"][0], "query": "qa"}] * 60}
    fills, d, wrote = edit.plan(c, big, SH, trim_mode="centre")
    empty = [s["slot"] for s in fills["slots"] if not s.get("path")]
    assert empty and "unfilled" in wrote
    line, = edit.check(c, SH, [d])
    assert f"slot(s) {', '.join(map(str, empty))} unfilled" in line


def test_plate_frames_equal_the_toolkits(real_toolkit):
    from rpresolve import windowplate
    assert trim.PLATE_FRAMES == windowplate.PLATE_FRAMES


# ---- contact sheets and the shot-list check ----
from footage_index import sheet  # noqa: E402

SS = "Misc/Sheet"


@pytest.fixture
def lot(tmp_path):
    """Three clips under SS (one in a 'Low Res' folder), 10 shots each; clip b is 4:3 solid green, the rest 16:9 noise."""
    c, rng = store.connect(str(tmp_path / "s.db")), np.random.default_rng(1)
    ids = {}
    for rel, size, luma in [("b/B_P1900002.mov", (160, 120), 0.5), ("a/A_P1900001.mov", (384, 216), 0.5),
                            ("a/Low Res/C_P1900003.mov", (384, 216), 0.5), ("a/D_P1900004.mov", (384, 216), 0.02)]:
        cid, _ = store.upsert_clip(c, f"{SS}/{rel}", rel, 1, 1, client=0, fps=25, duration=40.0, status="done")
        for k in range(10):
            th = str(tmp_path / f"{cid}-{k}.jpg")
            if "B_" in rel:
                Image.new("RGB", size, (0, 200, 0)).save(th)
            else:
                Image.fromarray(rng.integers(0, 255, (size[1], size[0], 3), dtype=np.uint8)).save(th)
            ids[(rel, k)] = store.add_shot(c, cid, 2.0 + 4 * k, 0, 4, th, motion=0.01 * k, faces=0, face_max=0.0, luma=luma)
    c.commit()
    return c, ids, tmp_path


def test_sheet_selects_orders_and_skips(lot):
    c, ids, tmp = lot
    r = sheet.make(c, SS, str(tmp / "o"), skip=["LOW res"], per_clip=3, cols=4, rows=2)
    cells = json.load(open(tmp / "o" / "sheets.json"))
    assert (r["clips"], r["cells"], len(r["sheets"])) == (3, 9, 2)
    order = [x["relpath"] for x in cells[::3]]
    assert order == sorted(order) and not any("Low Res" in x["relpath"] for x in cells)
    assert [x["second"] for x in cells[:3]] == [2.0, 18.0, 38.0]  # first, middle, last of ten (index 4.5 rounds to 4)
    assert (cells[3]["sheet"], cells[3]["row"], cells[3]["col"]) == (1, 1, 4) and cells[8]["sheet"] == 2 and cells[8]["row"] == 1
    assert cells[0]["path"] == "/Volumes/Main/" + cells[0]["relpath"] and cells[0]["fps"] == 25


def test_sheet_keeps_aspect_and_flags(lot):
    c, ids, tmp = lot
    sheet.make(c, SS, str(tmp / "o"), skip=["low res"], per_clip=1)
    cells = json.load(open(tmp / "o" / "sheets.json"))
    im = np.asarray(Image.open(tmp / "o" / "sheet-01.jpg").convert("RGB")).astype(int)
    k = [x["relpath"].endswith("B_P1900002.mov") for x in cells].index(True)
    x0 = k * sheet.IMG_W
    green = (im[:sheet.IMG_H, x0:x0 + sheet.IMG_W, 1] > 150) & (im[:sheet.IMG_H, x0:x0 + sheet.IMG_W, 0] < 80)
    ys, xs = np.nonzero(green)
    w, h = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
    assert abs(w / h - 4 / 3) < 0.03 and h >= sheet.IMG_H - 2  # fits the height, letterboxed at the sides, not stretched
    assert "dark" in next(x for x in cells if x["relpath"].endswith("D_P1900004.mov"))["flags"]


def test_sheet_marks_an_excluded_take(lot):
    c, ids, tmp = lot
    ex = tmp / "ex.json"
    ex.write_text(json.dumps({"takes": ["P1900002"], "why": "note"}))
    sheet.make(c, SS, str(tmp / "o"), skip=["low res"], per_clip=2, exclude=str(ex))
    cells = json.load(open(tmp / "o" / "sheets.json"))
    assert {x["relpath"].rsplit("/", 1)[-1] for x in cells if "excluded" in x["flags"]} == {"B_P1900002.mov"}
    im = np.asarray(Image.open(tmp / "o" / "sheet-01.jpg").convert("RGB")).astype(int)
    k = [x["relpath"].endswith("B_P1900002.mov") for x in cells].index(True)
    assert im[60, k * sheet.IMG_W + 1].tolist()[0] > 150 and im[60, k * sheet.IMG_W + 1].tolist()[1] < 90  # red border
    with pytest.raises(ValueError, match="no exclude file"):
        sheet.make(c, SS, str(tmp / "o"), exclude=str(tmp / "nope.json"))


def test_check_shotlist(lot, monkeypatch, capsys):
    from footage_index import __main__ as cli
    c, ids, tmp = lot
    monkeypatch.setattr(edit, "EDITS", str(tmp))
    with open(edit.exclude_path(SS), "w") as f:
        json.dump({"takes": ["P1900002"]}, f)
    mk = lambda *shots: str(tmp / "sl.json") if json.dump({"shots": list(shots)}, open(tmp / "sl.json", "w")) is None else None
    good = {"name": "ok", "source": f"/Volumes/Main/{SS}/a/A_P1900001.mov", "in": 10}
    bad = {"name": "gone", "source": f"/mnt/x/{SS}/b/B_P1900002.mov", "in": 5}
    dark = {"name": "dim", "source": f"/Volumes/Main/{SS}/a/D_P1900004.mov", "in": 9}
    away = {"name": "away", "source": f"/Volumes/Main/{SS}/z/not-here.mov", "in": 1}
    errs, warns = edit.check_shotlist(c, SS, mk(good, bad, dark, away))
    assert len(errs) == 1 and errs[0].startswith("gone:") and "excluded take P1900002" in errs[0]
    assert any(w.startswith("dim:") and "dark" in w for w in warns) and any(w.startswith("away:") and "not in the index" in w for w in warns)
    assert not any(w.startswith("ok:") for w in warns)
    c.execute("UPDATE shots SET t_in=20, t_out=24 WHERE clip_id=(SELECT id FROM clips WHERE relpath LIKE '%A_P1900001%') AND t=22")
    c.commit()
    with open(edit.exclude_path(SS), "w") as f:
        json.dump({"shots": [ids[("a/A_P1900001.mov", 5)]]}, f)
    before = {"name": "runs-in", "source": f"/Volumes/Main/{SS}/a/A_P1900001.mov", "in": 18}  # no out: starts 2s before the window
    assert len(edit.check_shotlist(c, SS, mk(before))[0]) == 1 and "overlaps excluded shot" in edit.check_shotlist(c, SS, mk(before))[0][0]
    assert not edit.check_shotlist(c, SS, mk({**before, "out": 19}))[0]  # an out that stops short is clear
    with pytest.raises(ValueError, match="expected"):
        edit.check_shotlist(c, SS, mk({**before, "out": 17}))
    with open(edit.exclude_path(SS), "w") as f:
        json.dump({"takes": ["P1900002"]}, f)
    monkeypatch.setattr(store, "connect", lambda *a, **k: c)
    with pytest.raises(SystemExit) as e:  # warnings do not change the exit code; an excluded shot does
        cli.main(["check", SS, "--shotlist", mk(good, bad)])
    assert "1 shot(s) use footage" in str(e.value)
    cli.main(["check", SS, "--shotlist", mk(good, dark, away)])
    assert "no excluded shots, 2 warning(s)" in capsys.readouterr().out
    with pytest.raises(ValueError, match="expected"):
        edit.check_shotlist(c, SS, mk({"name": "x"}))


def test_snap_keeps_a_cut_off_a_note_the_previous_cut_took():
    from footage_index import edit
    notes = {"period": 0.5, "onsets": [1.1], "strength": [3.0]}
    assert edit.snap_to_onset(1.0, notes) == (1.1, True) and edit.snap_to_onset(1.2, notes) == (1.1, True)
    with pytest.raises(ValueError):
        edit.check_notes({"onsets": [], "strength": []})


# ---- stable clip key, configurable roots, migration ----
import functools  # noqa: E402
import sqlite3  # noqa: E402

from footage_index import roots as roots_mod  # noqa: E402


def test_clip_key_card_and_content():
    k = store.clip_key("Restricted/X/CAMB-a1b2c3/DCIM/100_CAMA/P1900001.MOV", 5)
    assert k == "card:CAMB-a1b2c3/P1900001"
    assert store.clip_key("Extra:Restricted/Y/CAMB-a1b2c3/P1900001.mov", 9) == k  # root and folder depth do not matter
    assert store.clip_key("Outings/A/Clip.MOV", 7) == store.clip_key("Elsewhere/clip.mov", 7) == "file:7:clip.mov"
    assert store.clip_key("Outings/a.mov", 7) != store.clip_key("Outings/a.mov", 8)


def test_clip_key_matches_the_toolkit(real_toolkit):
    from rpresolve import sidecar
    for p in ["Restricted/X/CAMB-a1b2c3/DCIM/100_CAMA/P1900001.MOV", "Outings/A/100_CAMA/a.mov"]:
        if "CAMB-" in p:
            assert store.clip_key(p, 1) == "card:" + sidecar.card_key(p)


def test_roots_config(monkeypatch, tmp_path):
    monkeypatch.delenv("FOOTAGE_ROOTS")
    monkeypatch.delenv("FOOTAGE_ROOT", raising=False)
    assert roots_mod.load()[0].mount == "" and roots_mod.local_paths("a/b.mov") == []  # nothing configured: database-only commands still work
    monkeypatch.setenv("FOOTAGE_ROOT", str(tmp_path))
    d = roots_mod.load()
    assert [r.name for r in d] == ["Footage"] and roots_mod.volume_path("a/b.mov") == f"{tmp_path}/a/b.mov"
    assert d[0].catalog is None and roots_mod.local_paths("a/b.mov")[0] == f"{tmp_path}/a/b.mov"
    monkeypatch.delenv("FOOTAGE_ROOT")
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([["Main", "/m/a"], ["Extra", "/m/x"]]))
    r = roots_mod.load()
    assert roots_mod.qualify(r[0], "a/b.mov", r) == "a/b.mov" and roots_mod.qualify(r[1], "a/b.mov", r) == "Extra:a/b.mov"
    assert roots_mod.split("Extra:a/b.mov", r) == (r[1], "a/b.mov") and roots_mod.split("a/b.mov", r) == (r[0], "a/b.mov")
    assert roots_mod.volume_path("Extra:a/b.mov") == "/Volumes/Extra/a/b.mov"
    assert store.split_rel("Foo:bar/x.mov") == "Foo:bar/x.mov" and store.split_rel("Extra:a/x.mov") == "a/x.mov"
    f = tmp_path / "roots.json"
    f.write_text(json.dumps([{"name": "Extra", "mount": "/m/x", "volume": "/Volumes/X2"}]))
    monkeypatch.setenv("FOOTAGE_ROOTS", str(f))
    assert roots_mod.load()[0].volume == "/Volumes/X2"
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([["A:b", "/m"]]))
    with pytest.raises(ValueError):
        roots_mod.load()


PROCESS = sample.process  # the real one: idx stubs it


@pytest.fixture
def idx(monkeypatch, tmp_path):
    """A live-walked root in tmp, a private db, sample.process stubbed to one fake shot per clip."""
    from footage_index import __main__ as cli
    mount = tmp_path / "mnt"
    mount.mkdir()
    db = str(tmp_path / "i.db")
    monkeypatch.setattr(store, "DB", db)
    monkeypatch.setattr(store, "connect", functools.partial(store.connect, db))
    monkeypatch.setattr(cli, "LOG", str(tmp_path / "log"))
    monkeypatch.setattr(cli, "MIN_BYTES", 1)
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([{"name": "Extra", "mount": str(mount)}]))
    monkeypatch.setattr(sample, "process", lambda root, rel, cid: (
        {"duration": 9.0}, [{"t": 1.0, "t_in": 0.0, "t_out": 2.0, "thumb": f"/nonexistent-{cid}.jpg", "motion": 0, "faces": 0,
                              "face_max": 0, "luma": 0.5}]))
    def run(*argv):
        cli.main(["index", *argv])
    return mount, db, run


def _put(mount, rel, n):
    p = mount / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)


def _counts(db):
    c = sqlite3.connect(db)
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("clips", "shots", "captions")}


def test_moved_folder_keeps_shots_and_captions(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "Restricted/Old/CAMB-a1b2c3/DCIM/P1900001.MOV", 100)   # a card clip
    _put(mount, "Outings/Old/loose.mov", 200)                         # a content-keyed clip
    _put(mount, "Outings/Gone/bye.mov", 300)
    run()
    c = store.connect()
    ids = {r["relpath"]: r["id"] for r in c.execute("SELECT id, relpath FROM clips")}
    for sid in [r[0] for r in c.execute("SELECT id FROM shots")]:
        store.set_caption(c, sid, {"subject": "hands"}, "m")
    c.commit(); c.close()
    before = _counts(db)
    assert before == {"clips": 3, "shots": 3, "captions": 3}
    held = store.connect().execute("SELECT duration FROM clips WHERE relpath='Outings/Old/loose.mov'").fetchone()[0]
    monkeypatch.setattr(store, "duration_of", lambda p: held)  # the probe confirms the content-keyed clip (test bytes do not play)
    os.rename(mount / "Restricted/Old", mount / "Restricted/New")
    os.rename(mount / "Outings/Old", mount / "Outings/Newer")
    os.remove(mount / "Outings/Gone/bye.mov")
    run()
    c = store.connect()
    rows = {r["relpath"]: r["id"] for r in c.execute("SELECT id, relpath FROM clips")}
    assert sorted(rows) == sorted(["Restricted/New/CAMB-a1b2c3/DCIM/P1900001.MOV", "Outings/Newer/loose.mov"])
    assert rows["Restricted/New/CAMB-a1b2c3/DCIM/P1900001.MOV"] == ids["Restricted/Old/CAMB-a1b2c3/DCIM/P1900001.MOV"]
    assert rows["Outings/Newer/loose.mov"] == ids["Outings/Old/loose.mov"]
    assert _counts(db) == {"clips": 2, "shots": 2, "captions": 2}  # the key that matched nothing was pruned, no more
    assert {r["status"] for r in c.execute("SELECT status FROM clips")} == {"done"}
    assert [(r["client"], r["project"]) for r in c.execute("SELECT client, project FROM clips WHERE relpath LIKE 'Restricted/%'")] == [(1, "New")]


def test_a_name_and_size_match_that_cannot_be_probed_is_not_re_pointed(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "Outings/Old/loose.mov", 200)
    run()
    c = store.connect(); c.execute("UPDATE clips SET duration=12.0"); c.commit()
    cid = c.execute("SELECT id FROM clips").fetchone()[0]; c.close()
    monkeypatch.setattr(store, "duration_of", lambda p: None)  # an unmounted volume, an unreadable file
    os.rename(mount / "Outings/Old", mount / "Outings/Newer")
    run()
    rows = store.connect().execute("SELECT id, relpath FROM clips").fetchall()
    assert [r["relpath"] for r in rows] == ["Outings/Newer/loose.mov"] and rows[0]["id"] != cid


def test_an_unverified_twin_is_kept_and_never_guessed_as_the_moved_clip(idx):
    mount, db, run = idx
    _put(mount, "A/a.mov", 50)
    run()
    cid = store.connect().execute("SELECT id FROM clips").fetchone()[0]
    os.rename(mount / "A", mount / "B")
    _put(mount, "C/a.mov", 50)  # same bytes and name, no checksum: it may be another picture, so both are kept
    run()
    rows = store.connect().execute("SELECT id, relpath FROM clips ORDER BY relpath").fetchall()
    assert [r["relpath"] for r in rows] == ["B/a.mov", "C/a.mov"]
    assert cid not in [r["id"] for r in rows]  # two equal candidates: neither inherits the old analysis by guess


def test_second_root_is_qualified(idx, monkeypatch, tmp_path):
    mount, db, run = idx
    other = tmp_path / "w"
    other.mkdir()
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([["Extra", str(mount)], ["Other", str(other)]]))
    _put(mount, "a/one.mov", 10)
    (other / "z").mkdir()
    (other / "z" / "two.mov").write_bytes(b"y" * 20)
    run()
    assert sorted(r["relpath"] for r in store.connect().execute("SELECT relpath FROM clips")) == ["Other:z/two.mov", "a/one.mov"]


def test_migrate_old_database(idx, monkeypatch, capsys):
    mount, db, run = idx
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE clips(id INTEGER PRIMARY KEY, relpath TEXT UNIQUE NOT NULL, key TEXT NOT NULL, bytes INTEGER, "
                    "mtime INTEGER, client INTEGER NOT NULL DEFAULT 0, project TEXT, camera TEXT, profile TEXT, color_space TEXT, "
                    "fps REAL, width INTEGER, height INTEGER, duration REAL, codec TEXT, status TEXT NOT NULL DEFAULT 'new', "
                    "error TEXT, indexed_at TEXT);"
                    "CREATE TABLE shots(id INTEGER PRIMARY KEY, clip_id INTEGER NOT NULL, t REAL NOT NULL, t_in REAL NOT NULL, "
                    "t_out REAL NOT NULL, thumb TEXT NOT NULL, motion REAL, faces INTEGER, face_max REAL, luma REAL);"
                    "CREATE TABLE captions(shot_id INTEGER PRIMARY KEY, data TEXT NOT NULL, model TEXT NOT NULL);"
                    "INSERT INTO clips(relpath,key,bytes) VALUES ('Outings/a.mov','1:1',7),('C/CAMB-a1b2c3/p.mov','1:1',9);"
                    "INSERT INTO shots(clip_id,t,t_in,t_out,thumb) VALUES (1,1,0,2,'x');"
                    "INSERT INTO captions VALUES (1,'{}','m');")
    c.commit(); c.close()
    from footage_index import __main__ as cli
    with pytest.raises(SystemExit):
        run()  # refuses an unmigrated db
    cli.main(["migrate", "--date", "t"])
    assert os.path.exists(db + ".bak-t") and "counts equal" in capsys.readouterr().out
    keys = [r[0] for r in sqlite3.connect(db).execute("SELECT clip_key FROM clips ORDER BY id")]
    assert keys == ["file:7:a.mov", "card:CAMB-a1b2c3/p"] and _counts(db) == {"clips": 2, "shots": 1, "captions": 1}
    cli.main(["migrate", "--date", "t2"])  # idempotent


# ---- index repairs: decode fallback, undecodable, retry, caption fields, black frames, desqueeze, Work root ----
def test_grab_falls_back_to_software_and_remembers(monkeypatch):
    calls = []

    def fake(hw, path, t, out, vf, timeout):
        calls.append(hw)
        return (False, "hw failed") if hw else (True, "")
    monkeypatch.setattr(sample, "_ffmpeg_frame", fake)
    st = {}
    assert sample.grab("p", 1.0, "o", "vf", None, [], st) and calls == [True, False]
    assert sample.grab("p", 2.0, "o", "vf", None, [], st) and calls == [True, False, False]  # no second hardware try


def test_undecodable_clip_gets_a_status_and_a_reason(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "a/bad.mov", 10)
    _put(mount, "a/good.mov", 20)
    ok = sample.process
    monkeypatch.setattr(sample, "process", lambda root, rel, cid: (
        ({"duration": 9.0, "undecodable": "moov atom not found"}, []) if rel.endswith("bad.mov") else ok(root, rel, cid)))
    run()
    c = store.connect()
    got = {r["relpath"]: (r["status"], r["error"]) for r in c.execute("SELECT relpath, status, error FROM clips")}
    assert got == {"a/bad.mov": ("undecodable", "moov atom not found"), "a/good.mov": ("done", None)}
    assert store.stats(c)["clips_undecodable"] == 1 and store.stats(c)["clips_error"] == 0
    seen = []
    monkeypatch.setattr(sample, "process", lambda root, rel, cid: seen.append(rel) or ({"duration": 9.0}, []))
    run()
    assert seen == []  # undecodable is not retried every week
    run("--retry-errors")
    assert seen == ["a/bad.mov"]


@pytest.mark.parametrize("got", [0, 2])  # gone before its first keyframe, or after two of them
def test_a_clip_whose_file_goes_away_is_an_error_and_is_sampled_whole_next_time(idx, monkeypatch, tmp_path, got):
    """A share that drops, or a folder moved since the listing: never an undecodable clip, nor a finished one with the shots so far."""
    from footage_index import __main__ as cli
    mount, db, run = idx
    monkeypatch.setattr(sample, "process", PROCESS)
    monkeypatch.setattr(sample, "THUMBS", str(tmp_path / "thumbs"))
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: None)
    monkeypatch.setattr(sample, "capture_time", lambda p: (None, None))
    monkeypatch.setattr(sample, "probe", lambda p: {"codec": "h264", "width": 1, "height": 1, "fps": 24.0, "duration": 20.0})
    monkeypatch.setattr(sample, "detect", types.SimpleNamespace(detect_paths=lambda ps: ([{}], [])))
    monkeypatch.setattr(sample, "vision", types.SimpleNamespace(face_boxes=lambda t: {}))
    away, frames = tmp_path / "away.mov", []

    def grab(path, t, out, *a):
        if path.endswith("bad.mov"):
            return False  # there, and no decoder reads it
        if path.endswith("late.mov") and len(frames) == got and not away.exists():
            os.rename(path, away)
        if not os.path.exists(path):
            return False
        frames.extend([t] * path.endswith("late.mov") * ("-next" not in out))
        Image.new("L", (160, 90)).save(out)
        return True
    monkeypatch.setattr(sample, "grab", grab)
    for n, rel in enumerate(("a/bad.mov", "a/good.mov", "a/late.mov")):
        _put(mount, rel, 10 + n)
    state = lambda: {r[0]: tuple(r)[1:] for r in store.connect().execute(
        "SELECT relpath, status, (SELECT count(*) FROM shots WHERE clip_id = clips.id) FROM clips")}
    with pytest.raises(SystemExit) as e:
        run()
    assert e.value.code == cli.SOME_FAILED and state() == {"a/bad.mov": ("undecodable", 0), "a/good.mov": ("done", 5), "a/late.mov": ("error", 0)}
    os.rename(away, mount / "a/late.mov")
    away.touch()  # it stays this time
    run()
    assert state()["a/late.mov"] == ("done", 5)
    _put(mount, "a/blip.mov", 20)  # away only while it is probed: ffprobe says nothing, the first keyframe decodes
    monkeypatch.setattr(sample, "probe", lambda p: {"codec": None, "width": None, "height": None, "fps": None, "duration": None})
    with pytest.raises(SystemExit) as e:
        run()
    assert e.value.code == cli.SOME_FAILED and state()["a/blip.mov"] == ("error", 0)


def test_caption_schema_drops_the_two_constant_fields():
    from footage_index import caption
    assert "lens_feel" not in caption.FIELDS and "camera_move" not in caption.FIELDS
    assert "lens_feel" not in caption.PROMPT and "camera_move" not in caption.PROMPT


def test_caption_skips_black_frames(monkeypatch):
    from footage_index import __main__ as cli, caption
    db = os.path.join(TMP, "black.db")
    c = store.connect(db)
    cid = c.execute("INSERT INTO clips(relpath,key) VALUES ('x.mov','k')").lastrowid
    for i, luma in enumerate([0.01, 0.5, 0.5, 0.01]):  # every 3rd shot (n 0 and 3) is the captioning candidate
        store.add_shot(c, cid, float(i), 0, 1, f"/t{i}.jpg", luma=luma)
    c.commit(); c.close()
    seen = []
    monkeypatch.setattr(store, "connect", functools.partial(store.connect, db))
    monkeypatch.setattr(cli, "LOG", os.path.join(TMP, "l"))
    monkeypatch.setattr(caption, "caption", lambda thumb: seen.append(thumb) or {"subject": "s"})
    cli.main(["caption"])
    assert seen == []  # both candidates are black: no model call


def test_desqueeze_stretches_before_the_scale(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: 1.33)
    monkeypatch.setattr(sample, "probe", lambda p: {"codec": "h264", "width": 1, "height": 1, "fps": 24.0, "duration": 1.0})
    monkeypatch.setattr(sample, "detect", types.SimpleNamespace(detect_paths=lambda ps: ([{}], [])), raising=False)
    monkeypatch.setattr(sample, "vision", types.SimpleNamespace(face_boxes=lambda t: {}), raising=False)
    monkeypatch.setattr(sample, "THUMBS", os.path.join(TMP, "dq"))
    monkeypatch.setattr(sample, "grab", lambda path, t, out, vf, fps=None, why=None, state=None: seen.setdefault("vf", vf) and False)
    _put(tmp_path, "a.mov", 1)
    meta, shots = sample.process(str(tmp_path), "a.mov", 1)
    assert seen["vf"] == "scale=trunc(iw*1.33/2)*2:ih,scale=384:-2" and shots == [] and meta["undecodable"] == "no frames"


def test_work_root_is_limited_and_skips_prep_folders(monkeypatch, tmp_path):
    from footage_index import __main__ as cli
    for rel in ["Current/Shoot/a.mov", "Current/Shoot/renders/r.mov", "Current/Shoot/BMD-1/Proxy/p.mov", "Current/prep/x.mov",
                "Current/Cache/c.mov", "Trials/t.mov", "Cache/z.mov", "Current/Shoot/#recycle/g.mov"]:
        _put(tmp_path, rel, 10)
    monkeypatch.setattr(cli, "MIN_BYTES", 1)
    w = roots_mod.Root("Extra", str(tmp_path), "/Volumes/Extra", None, ("Current/",), "render|cache|proxy|proxies|prep")
    assert [r[0] for r in cli.candidates(root=w)] == ["Current/Shoot/a.mov"]


def test_prune_keeps_a_row_whose_file_is_still_there(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "a/keep.mov", 10)
    _put(mount, "a/gone.mov", 20)
    _put(mount, "a/other.mov", 30)
    run()
    c = store.connect()
    for sid in [r[0] for r in c.execute("SELECT id FROM shots WHERE clip_id=(SELECT id FROM clips WHERE relpath='a/keep.mov')")]:
        store.set_caption(c, sid, {"subject": "s"}, "m")
    c.commit(); c.close()
    from footage_index import __main__ as cli
    os.remove(mount / "a/gone.mov")
    orig = cli.candidates
    # the candidate rules stop picking keep.mov (as the low res rule did) but the file is on disk
    monkeypatch.setattr(cli, "candidates", lambda only=None, root=None, errors=None: [r for r in orig(only, root, errors=errors) if "keep" not in r[0]])
    run()
    assert [r["relpath"] for r in store.connect().execute("SELECT relpath FROM clips")] == ["a/keep.mov", "a/other.mov"]
    assert _counts(db)["captions"] == 1


def _analysed(c, tmp_path):
    """Give every clip a real thumbnail file, a vector, a caption and a speech row; returns {relpath: thumb path}."""
    thumbs = {}
    for cid, rel in c.execute("SELECT id, relpath FROM clips").fetchall():
        t = tmp_path / "thumbs" / f"{cid}.jpg"; t.parent.mkdir(exist_ok=True); t.write_bytes(b"jpg")
        sid = c.execute("SELECT id FROM shots WHERE clip_id=?", (cid,)).fetchone()[0]
        c.execute("UPDATE shots SET thumb=? WHERE id=?", (str(t), sid))
        store.set_vector(c, sid, np.ones(store.DIM, np.float32) / np.sqrt(store.DIM))
        store.set_caption(c, sid, {"subject": "heron"}, "m")
        spk = c.execute("INSERT INTO speech(clip_id, t_in, t_out, text) VALUES (?,0,1,'heron lands')", (cid,)).lastrowid
        c.execute("INSERT INTO fts_speech(rowid, text) VALUES (?, 'heron lands')", (spk,))
        thumbs[rel] = str(t)
    c.commit()
    return thumbs


def _everything(db):
    c = sqlite3.connect(db)
    q = lambda t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
    out = {t: q(t) for t in ("clips", "shots", "captions", "speech", "fts_captions", "fts_speech")}
    out["paths"] = sorted(r[0] for r in c.execute("SELECT relpath FROM clips"))
    c.close()
    return out


def test_another_programs_passing_file_does_not_stop_the_index(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "edit/a.mov", 10); _put(mount, "edit/render.tmp", 1); _put(mount, "edit/._a.mov", 1)
    real = os.stat

    def stat(p, *a, **k):
        if str(p).endswith(("render.tmp", "._a.mov")):
            raise FileNotFoundError(2, "gone since the folder was listed", str(p))
        return real(p, *a, **k)
    monkeypatch.setattr(os, "stat", stat)
    run()
    assert [r["relpath"] for r in store.connect().execute("SELECT relpath FROM clips")] == ["edit/a.mov"]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a folder whatever its mode")
def test_an_unreadable_subtree_stops_the_run_before_anything_is_pruned(idx, tmp_path):
    mount, db, run = idx
    _put(mount, "open/a.mov", 10); _put(mount, "locked/b.mov", 20); _put(mount, "locked/c.mov", 30)
    run()
    thumbs = _analysed(store.connect(), tmp_path)
    before = _everything(db)
    os.chmod(mount / "locked", 0)
    try:
        with pytest.raises(SystemExit) as e:
            run()
    finally:
        os.chmod(mount / "locked", 0o755)
    assert e.value.code and "could not be read" in str(e.value.code)  # a nonzero exit, naming no path
    assert _everything(db) == before and all(os.path.exists(t) for t in thumbs.values())
    c = store.connect()  # search and speech still find the clips in the locked folder
    assert c.execute("SELECT count(*) FROM vec_shots").fetchone()[0] == 3
    assert c.execute("SELECT count(*) FROM fts_speech WHERE fts_speech MATCH 'heron'").fetchone()[0] == 3
    c.close()
    os.chmod(mount / "locked/b.mov", 0)  # the folder lists, but one clip cannot be opened: also a gap
    try:
        with pytest.raises(SystemExit) as e:
            run()
    finally:
        os.chmod(mount / "locked/b.mov", 0o644)
    assert e.value.code and "could not be read" in str(e.value.code) and _everything(db) == before
    os.remove(mount / "locked/c.mov")  # truly removed, with the folder readable again: pruned, thumbnail and all
    run()
    assert _everything(db)["paths"] == ["locked/b.mov", "open/a.mov"]
    assert not os.path.exists(thumbs["locked/c.mov"]) and os.path.exists(thumbs["locked/b.mov"])


def test_a_catalog_that_cannot_be_trusted_changes_nothing(idx, monkeypatch, tmp_path):
    """One row short of the truth is far under the shrink guard, so each case must be caught by what it is."""
    from footage_index import __main__ as cli
    mount, db, run = idx
    tsv = tmp_path / "index.tsv"
    names = [f"S/{k:02}.mov" for k in range(30)]
    for k, n in enumerate(names):
        _put(mount, n, 10 + k)
    lines = [f"{n}\t{10 + k}\t1\t\n" for k, n in enumerate(names)]
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([{"name": "Extra", "mount": str(mount), "catalog": str(tsv)}]))
    monkeypatch.setattr(store, "duration_of", lambda p: 9.0)
    lines.append("S/Icon\r\t0\t1\t\n")  # Finder's folder icon: a carriage return inside a name is one line
    tsv.write_text("".join(lines), newline="\n"); run()
    thumbs = _analysed(store.connect(), tmp_path)
    before = _everything(db)
    same = lambda: _everything(db) == before and all(os.path.exists(t) for t in thumbs.values())

    def refused(why):
        with pytest.raises(SystemExit) as e:
            run()
        assert why in str(e.value.code) and "S/" not in str(e.value.code) and same()
    for bad in ("S/07.mov\t17\n", "S/07.mov\n", "\n", "S/07.mov\tx\t1\t\n", "S/07.mov\t17\t\t\n"):
        tsv.write_text("".join(lines[:7] + [bad] + lines[8:]))
        refused("catalog line 8 is malformed")
    tsv.write_text("".join(lines[:-1] + ["S/99.mov\t39\t1"])); refused("line 31 has no line end")
    tsv.write_text(""); refused("the catalog is empty")
    tsv.unlink(); refused("listing not read (FileNotFoundError)")

    tsv.write_text("".join(lines[:7] + lines[8:]))  # a clip left out of the listing, still on disk
    run(); assert same()
    os.makedirs(mount / "T"); shutil.copy2(mount / names[7], mount / "T/07.mov")  # and a copy of it listed: no move
    tsv.write_text("".join(lines[:7] + lines[8:] + ["T/07.mov\t17\t1\t\n"]))
    run(); assert _everything(db)["paths"] == sorted(names + ["T/07.mov"]) and os.path.exists(thumbs[names[7]])
    before = _everything(db)

    real, gone = os.stat, str(mount / names[7])
    def stat(p, *a_, **k):
        if p == gone:
            raise PermissionError(13, "Permission denied", p)
        return real(p, *a_, **k)
    monkeypatch.setattr(cli.os, "stat", stat)
    refused("1 indexed clip(s) could not be checked on disk")
    monkeypatch.setattr(cli.os, "stat", real)

    listing, calls = os.listdir, []
    monkeypatch.setattr(cli.os, "listdir", lambda p: listing(p) if p != str(mount) or calls.append(1) or len(calls) == 1 else [])
    refused("is missing or empty")
    monkeypatch.setattr(cli.os, "listdir", listing)
    monkeypatch.setenv("FOOTAGE_REQUIRED_FOLDER", "S")  # a stub with something left in it is still the wrong mount
    pick = cli.candidates
    def drop(*a_, **k):
        found = pick(*a_, **k)
        os.rename(mount / "S", tmp_path / "S-away")
        return found
    monkeypatch.setattr(cli, "candidates", drop)
    refused("has no 'S' folder")
    os.rename(tmp_path / "S-away", mount / "S")
    monkeypatch.delenv("FOOTAGE_REQUIRED_FOLDER")
    def swap(*a_, **k):  # the volume drops and its mount folder, with something left in it, answers instead
        found = pick(*a_, **k)
        os.rename(mount, tmp_path / "away"); _put(mount, "S/00.mov", 10)
        return found
    monkeypatch.setattr(cli, "candidates", swap)
    refused("volume changed during the scan")
    shutil.rmtree(mount); os.rename(tmp_path / "away", mount)
    monkeypatch.setattr(cli, "candidates", pick)
    monkeypatch.setattr(cli, "VOLUMES", os.path.realpath(tmp_path))  # the same folder before the run: nothing is mounted there
    refused("not a mounted volume")
    monkeypatch.setattr(cli, "VOLUMES", "/Volumes")

    os.remove(gone); run()  # really gone, from a listing that reads clean: pruned
    assert _everything(db)["paths"] == sorted(set(names) - {names[7]} | {"T/07.mov"}) and not os.path.exists(thumbs[names[7]])


def test_a_rename_of_letter_case_only_keeps_the_analysis(idx, monkeypatch, tmp_path):
    """On a disk that ignores case the old path still answers; elsewhere it is an ordinary move."""
    mount, db, run = idx
    monkeypatch.setattr(store, "duration_of", lambda p: 9.0)
    _put(mount, "S/x/a.mov", 10); _put(mount, "S/x/b.mov", 11)
    run()
    _analysed(store.connect(), tmp_path)
    os.rename(mount / "S/x", mount / "S/tmp"); os.rename(mount / "S/tmp", mount / "S/X")
    run()
    after = _everything(db)
    assert after["paths"] == ["S/X/a.mov", "S/X/b.mov"] and after["captions"] == 2


def test_embed_reports_every_shot_left_without_a_vector(idx, monkeypatch, tmp_path):
    from footage_index import __main__ as cli
    mount, db, run = idx
    for k in range(4):
        _put(mount, f"S/{k}.mov", 10 + k)
    run()
    c = store.connect()
    for sid, in c.execute("SELECT id FROM shots").fetchall():
        t = tmp_path / f"{sid}.jpg"; t.write_bytes(b"jpg")
        c.execute("UPDATE shots SET thumb=? WHERE id=?", (str(t), sid))
    c.commit()
    n = lambda: c.execute("SELECT count(*) FROM vec_shots").fetchone()[0]
    full = lambda paths: np.ones((len(paths), store.DIM), np.float32)
    monkeypatch.setattr(embed, "images", lambda paths: full(paths)[:-1])
    with pytest.raises(SystemExit) as e:
        cli.main(["embed", "--batch", "4"])
    assert "4 shot(s) still without a vector" in str(e.value.code) and n() == 0  # none paired by guess
    monkeypatch.setattr(embed, "images", full)
    os.remove(tmp_path / "1.jpg")
    with pytest.raises(SystemExit) as e:
        cli.main(["embed"])
    assert "1 shot(s) still" in str(e.value.code) and n() == 3
    assert "4 asked, 3 written, 1 without a thumbnail, 0 with an unreadable one, 0 in a short batch" in (tmp_path / "log").read_text()
    (tmp_path / "1.jpg").write_bytes(b"cut")
    c.execute("DELETE FROM vec_shots"); c.commit()
    ok = lambda p: open(p, "rb").read() == b"jpg"
    def strict(paths):
        if not all(map(ok, paths)):
            raise OSError("image file is truncated")
        return full(paths)
    monkeypatch.setattr(embed, "images", strict); monkeypatch.setattr(embed, "readable", ok)
    for size, left in (("1", 3), ("4", 3)):  # one bad picture costs its own vector only, alone in a batch or among others
        c.execute("DELETE FROM vec_shots"); c.commit()
        with pytest.raises(SystemExit) as e:
            cli.main(["embed", "--batch", size])
        assert "1 shot(s) still" in str(e.value.code) and n() == left
    (tmp_path / "1.jpg").write_bytes(b"jpg")
    cli.main(["embed"]); assert n() == 4
    c.close()


def test_links_and_junk_folders_are_not_footage_and_do_not_stop_the_run(idx, tmp_path):
    from footage_index import __main__ as cli
    mount, db, run = idx
    _put(mount, "S/a.mov", 10)
    for j in sorted(cli.JUNK):
        _put(mount, f"S/{j}/j.mov", 20)
    outside = tmp_path / "out.mov"
    outside.write_bytes(b"x" * 30)
    os.symlink(mount / "S/a.mov", mount / "S/again.mov")
    os.symlink(outside, mount / "S/elsewhere.mov")
    os.symlink(tmp_path / "gone.mov", mount / "S/dead.mov")
    run()  # a dead link once read as an unreadable file and stopped every run
    assert _everything(db)["paths"] == ["S/a.mov"]
    _put(mount, "S/b.mov", 40)
    run()
    os.rename(mount / "S/a.mov", tmp_path / "moved.mov")
    os.symlink(tmp_path / "moved.mov", mount / "S/a.mov")
    run()  # an indexed clip that became a working link keeps its analysis
    assert _everything(db)["paths"] == ["S/a.mov", "S/b.mov"]


def test_a_missing_include_subtree_or_a_big_shrink_stops_the_run(idx, monkeypatch, tmp_path):
    from footage_index import __main__ as cli
    mount, db, run = idx
    for k in range(cli.SHRINK_MIN):
        _put(mount, f"Current/s/{k}.mov", 10 + k)
    run()
    before = _everything(db)
    for k in range(cli.SHRINK_MIN // 2):
        os.remove(mount / f"Current/s/{k}.mov")
    with pytest.raises(SystemExit) as e:
        run()
    assert "--allow-shrink" in str(e.value.code) and _everything(db) == before
    run("--allow-shrink")  # a deliberate clean-up says so
    assert len(_everything(db)["paths"]) == cli.SHRINK_MIN - cli.SHRINK_MIN // 2
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([{"name": "Extra", "mount": str(mount), "include": ["Current/", "Gone/"]}]))
    before = _everything(db)
    with pytest.raises(SystemExit) as e:
        run()
    assert "'Gone/' subtree is missing" in str(e.value.code) and _everything(db) == before


def test_thumbnails_go_only_when_the_drop_commits(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    cid, _ = store.upsert_clip(c, "x/a.mov", "k", 1, 1)
    keep, gone = tmp_path / "keep.jpg", tmp_path / "gone.jpg"
    for k, t in enumerate((keep, gone)):
        t.write_bytes(b"jpg")
        store.add_shot(c, cid, float(k), 0.0, 1.0, str(t))
    c.commit()
    store.drop_shots(c, cid)
    store.rollback(c)  # interrupted: the rows come back, so must the files
    assert keep.exists() and gone.exists() and c.execute("SELECT count(*) FROM shots").fetchone()[0] == 2
    store.drop_shots(c, cid)
    c.close()  # interrupted by the process ending: sqlite rolls back, nothing was deleted
    c = store.connect(str(tmp_path / "t.db"))
    assert keep.exists() and gone.exists() and c.execute("SELECT count(*) FROM shots").fetchone()[0] == 2
    store.drop_shots(c, cid)
    store.add_shot(c, cid, 9.0, 0.0, 1.0, str(keep))  # a re-sample writes the same file name
    store.commit(c)
    assert keep.exists() and not gone.exists()


# ---- the index reads the card record: clip ids, rekey, index --card, cameras ----
from footage_index import cards  # noqa: E402


def _record(mount, folder, cam="CAMA", cid="d4e5f61234ab", clips=None):
    """A card record beside the folder, as offload.sh writes it (schema 1: seven keys), plus an optional schema-2 clips list."""
    rec = {"card_id": cid, "listing_hash": "0" * 64, "volume_uuid": None, "cam": cam, "files": 1, "bytes": 1, "offloaded_utc": "2025-01-01T00:00:00Z"}
    if clips is not None:
        rec.update(schema={"name": "card.record", "version": 2}, origin="retrofit", shoot={}, project=None, answers={}, clips=clips, history=[])
    (mount / (folder + ".card.json")).write_text(json.dumps(rec))


def test_record_names_a_clip_whatever_the_folder_is_called(tmp_path):
    cards.clear()
    _put(tmp_path, "Old Shoot/DCIM/100_CAMA/P1900001.MOV", 10)
    p = str(tmp_path / "Old Shoot/DCIM/100_CAMA/P1900001.MOV")
    assert cards.clip_id(p) is None and store.clip_key("Old Shoot/DCIM/100_CAMA/P1900001.MOV", 10, p) == "file:10:p1900001.mov"
    _record(tmp_path, "Old Shoot")
    cards.clear()
    assert cards.clip_id(p) == "CAMA-d4e5f6/P1900001"
    assert store.clip_key("Old Shoot/DCIM/100_CAMA/P1900001.MOV", 10, p) == "card:CAMA-d4e5f6/P1900001"
    # a schema 2 record's own clip list wins
    _record(tmp_path, "Old Shoot", clips=[{"clip_id": "CAMA-d4e5f6/Renamed", "relpath": "DCIM/100_CAMA/P1900001.MOV", "proxy": None}])
    cards.clear()
    assert cards.clip_id(p) == "CAMA-d4e5f6/Renamed"


def test_record_clip_id_matches_the_toolkit(real_toolkit, tmp_path):
    from rpresolve import sidecar
    cards.clear()
    _put(tmp_path, "Old Shoot/DCIM/P1900002.MOV", 10)
    _record(tmp_path, "Old Shoot")
    p = str(tmp_path / "Old Shoot/DCIM/P1900002.MOV")
    assert cards.clip_id(p) == sidecar.card_key(p)


def test_rekey_dry_run_then_apply_keeps_shots_and_captions(idx, capsys):
    mount, db, run = idx
    from footage_index import __main__ as cli
    cards.clear()
    _put(mount, "Old Shoot/DCIM/P1900001.MOV", 100)
    _put(mount, "Loose/x.mov", 50)
    run()
    c = store.connect()
    for sid in [r[0] for r in c.execute("SELECT id FROM shots")]:
        store.set_caption(c, sid, {"subject": "s"}, "m")
    c.commit(); c.close()
    before = _counts(db)
    _record(mount, "Old Shoot")  # the record appears beside the old folder
    cards.clear()
    cli.main(["rekey"])
    out = capsys.readouterr().out
    assert '"would_change": 1' in out and "file -> card" in out and "dry run" in out
    assert [r[0] for r in sqlite3.connect(db).execute("SELECT clip_key FROM clips ORDER BY relpath")] == ["file:50:x.mov", "file:100:p1900001.mov"]
    cli.main(["rekey", "--apply", "--date", "t"])
    assert "counts equal" in capsys.readouterr().out and os.path.exists(db + ".bak-rekey-t")
    assert [r[0] for r in sqlite3.connect(db).execute("SELECT clip_key FROM clips ORDER BY relpath")] == ["file:50:x.mov", "card:CAMA-d4e5f6/P1900001"]
    assert _counts(db) == before
    cli.main(["rekey"])
    assert '"would_change": 0' in capsys.readouterr().out


def test_card_and_weekly_intake_agree_and_unverified_twins_both_survive(idx, monkeypatch, tmp_path):
    from footage_index import __main__ as cli
    mount, db, run = idx
    monkeypatch.setenv("FOOTAGE_ROOTS", json.dumps([{"name": "Extra", "mount": str(mount), "include": ["Current/"],
                                                     "skip_dirs": "render|proxy"}]))
    monkeypatch.setattr(cli, "_ollama_up", lambda: False)
    monkeypatch.setattr(cli, "_embed", lambda a: 0)  # the fixture's thumbnails are names only
    monkeypatch.setenv("FOOTAGE_RESTRICTED_PREFIX", "Current/Restricted/")
    for rel in ("Current/Restricted/S/CAMA-a1b2c3/a.mov", "Current/S/CAMB-d4e5f6/b.mov", "Current/S/render/out.mov",
                "Current/S/CAMB-d4e5f6/proxy/b.mov", "Elsewhere/c.mov"):
        _put(mount, rel, 40)
    weekly_rows = cli.candidates(root=cli.roots_mod.load()[0])
    cli.main(["index", "--card", str(mount / "Current")])  # the card path, under the same root
    c = store.connect()
    card = {r["relpath"]: r["client"] for r in c.execute("SELECT relpath, client FROM clips")}
    assert card == {"Current/Restricted/S/CAMA-a1b2c3/a.mov": 1, "Current/S/CAMB-d4e5f6/b.mov": 0}
    assert sorted(card) == sorted(r[0] for r in weekly_rows)  # same paths, same excluded folders
    assert {r: store.placement(r)[0] for r in card} == card  # same restriction status as the weekly placement
    c.close()

    rows = [("Lite/S/a.mov", 40, 1, ""),                 # the only copy sits in staging: kept
            ("S/x.mov", 50, 1, "aa"), ("Lite/S/x.mov", 50, 1, "aa"),  # verified twin: the permanent copy wins
            ("S/y.mov", 60, 1, "bb"), ("T/y.mov", 60, 1, "cc"),        # same name and bytes, different contents
            ("S/z.mov", 70, 1, ""), ("T/z.mov", 70, 1, "")]            # unhashed: both kept
    monkeypatch.setattr(cli, "STAGING", "Lite/")
    got = sorted(r[0] for r in cli.candidates(rows=rows))
    assert got == ["Lite/S/a.mov", "S/x.mov", "S/y.mov", "S/z.mov", "T/y.mov", "T/z.mov"]


def test_index_card_indexes_one_folder_and_skips_captions_without_ollama(idx, monkeypatch, capsys):
    mount, db, run = idx
    from footage_index import __main__ as cli
    _put(mount, "Other/a.mov", 10)
    _put(mount, "Card1/DCIM/b.mov", 20)
    _put(mount, "Card1/DCIM/c.mov", 30)
    run("--only", "Other")
    monkeypatch.setattr(cli, "_ollama_up", lambda: False)
    monkeypatch.setattr(cli, "_embed", lambda a: 0)  # the fixture's thumbnails are names only
    cli.main(["index", "--card", str(mount / "Card1")])
    rels = sorted(r["relpath"] for r in store.connect().execute("SELECT relpath FROM clips"))
    assert rels == ["Card1/DCIM/b.mov", "Card1/DCIM/c.mov", "Other/a.mov"]
    assert "captions skipped" in open(cli.LOG).read()
    monkeypatch.setattr(cli, "_embed", lambda a: 2)
    with pytest.raises(SystemExit) as e:
        cli.main(["index", "--card", str(mount / "Card1")])
    assert "embedding incomplete, 2 shot(s)" in str(e.value.code)
    monkeypatch.setattr(cli, "_embed", lambda a: 0)
    _put(mount, "Card1/DCIM/d.mov", 40)
    monkeypatch.setattr(sample, "process", lambda *a: 1 / 0)
    with pytest.raises(SystemExit) as e:
        cli.main(["index", "--card", str(mount / "Card1")])
    assert "1 clip(s) could not be sampled" in str(e.value.code)
    with pytest.raises(SystemExit):
        cli.main(["index", "--card", "/nonexistent/folder"])


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a folder whatever its mode")
def test_index_card_says_when_part_of_the_card_could_not_be_read(idx, monkeypatch):
    mount, db, run = idx
    from footage_index import __main__ as cli
    _put(mount, "Card1/DCIM/b.mov", 20); _put(mount, "Card1/locked/c.mov", 30)
    monkeypatch.setattr(cli, "_ollama_up", lambda: False)
    monkeypatch.setattr(cli, "_embed", lambda a: 0)
    os.chmod(mount / "Card1/locked", 0)
    try:
        with pytest.raises(SystemExit) as e:
            cli.main(["index", "--card", str(mount / "Card1")])
    finally:
        os.chmod(mount / "Card1/locked", 0o755)
    assert "1 folder(s) or file(s) could not be read" in str(e.value.code)
    assert [r["relpath"] for r in store.connect().execute("SELECT relpath FROM clips")] == ["Card1/DCIM/b.mov"]
    monkeypatch.setattr(cli.roots_mod, "load", lambda real=cli.roots_mod.load: [r._replace(skip_dirs="^locked$") for r in real()])
    os.chmod(mount / "Card1/locked", 0)
    try:
        cli.main(["index", "--card", str(mount / "Card1")])  # a folder the root skips is no gap, read or not
    finally:
        os.chmod(mount / "Card1/locked", 0o755)


def test_cameras_lists_distinct_strings_per_card(idx, capsys):
    mount, db, run = idx
    from footage_index import __main__ as cli
    cards.clear()
    for rel in ["Old Shoot/a.mov", "Old Shoot/b.mov", "CAMB-abcdef/c.mov", "Loose/d.mov"]:
        _put(mount, rel, 10 + len(rel))
    _record(mount, "Old Shoot")
    cards.clear()
    run()
    c = store.connect()
    for rel, cam in [("Old Shoot/a.mov", "Maker CAM-A"), ("Old Shoot/b.mov", "Maker CAM-AX"), ("CAMB-abcdef/c.mov", "Maker CAM-B"),
                     ("Loose/d.mov", "GoPro HERO")]:
        c.execute("UPDATE clips SET camera=? WHERE relpath=?", (cam, rel))
    c.commit(); c.close()
    capsys.readouterr()
    snap = lambda: sqlite3.connect(db).execute("SELECT group_concat(relpath || clip_key || ifnull(camera, '')) FROM clips").fetchone()
    before = snap()
    cli.main(["cameras"])
    got = json.loads(capsys.readouterr().out)
    assert got == {"cards": {"Old Shoot": ["Maker CAM-A", "Maker CAM-AX"], "CAMB-abcdef": ["Maker CAM-B"]}, "clips_not_in_a_card": 1}
    assert snap() == before  # writes nothing


def test_refresh_squeeze_redraws_and_reembeds_without_touching_captions(idx, monkeypatch, capsys):
    from PIL import Image
    from footage_index import __main__ as cli
    mount, db, run = idx
    make_clip(str(mount / "a.mp4"))
    c = store.connect()
    cid = c.execute("INSERT INTO clips(relpath,key,clip_key,status,width,height,fps,duration) VALUES ('a.mp4','k','file:1:a.mp4','done',640,360,24,9)").lastrowid
    thumb = os.path.join(TMP, "refresh-a.jpg")
    Image.new("RGB", (384, 216)).save(thumb)  # plain 16:9
    sid = store.add_shot(c, cid, 1.5, 0, 3, thumb, luma=0.5)
    store.set_vector(c, sid, [0.0] * 768)
    store.set_caption(c, sid, {"subject": "kept"}, "m")
    c.commit(); c.close()
    from footage_index import embed
    monkeypatch.setattr(embed, "images", lambda paths: [[1.0] + [0.0] * 767 for _ in paths])
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: 1.5)
    cli.main(["refresh-squeeze"])
    out = capsys.readouterr().out
    assert '"redraw": 1' in out and '"to_desqueezed": 1' in out and "dry run" in out
    assert Image.open(thumb).size == (384, 216)  # dry run wrote nothing
    before = _counts(db)
    cli.main(["refresh-squeeze", "--apply", "--backup", db + ".bak-d"])
    assert "counts equal" in capsys.readouterr().out and os.path.exists(db + ".bak-d")
    w, h = Image.open(thumb).size
    assert abs(w / h - 640 * 1.5 / 360) < 0.05  # drawn desqueezed 1.5x
    assert _counts(db) == before
    c = store.connect()
    assert c.execute("SELECT data FROM captions").fetchone()[0] == '{"subject": "kept", "tags": []}'
    assert c.execute("SELECT count(*) FROM vec_shots WHERE shot_id=?", (sid,)).fetchone()[0] == 1
    # the reverse: a record of 1 over thumbnails drawn at a 1.5x file tag redraws plain; unexplained stretch is left alone
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: None)
    monkeypatch.setattr(sample, "file_tag_factor", lambda p: 1.5)
    cli.main(["refresh-squeeze", "--apply", "--backup", db + ".bak-e"])
    assert abs(Image.open(thumb).size[0] / Image.open(thumb).size[1] - 640 / 360) < 0.05
    monkeypatch.setattr(sample, "file_tag_factor", lambda p: None)
    Image.new("RGB", (384, 190)).save(thumb)  # 1.14x, no tag explains it
    capsys.readouterr()
    cli.main(["refresh-squeeze"])
    assert '"unexplained": 1' in capsys.readouterr().out


def test_refresh_squeeze_ctrl_c_restores_the_backup_and_leaves_no_temp(idx, monkeypatch):
    from PIL import Image
    from footage_index import __main__ as cli, embed
    mount, db, run = idx
    c = store.connect()
    sids = []
    for name in ("a", "b"):
        make_clip(str(mount / f"{name}.mp4"))
        cid = c.execute("INSERT INTO clips(relpath,key,clip_key,status,width,height,fps,duration) VALUES (?,?,?,'done',640,360,24,9)",
                        (f"{name}.mp4", name, f"file:1:{name}.mp4")).lastrowid
        thumb = os.path.join(TMP, f"refresh-int-{name}.jpg")
        Image.new("RGB", (384, 216)).save(thumb)
        sids.append(store.add_shot(c, cid, 1.5, 0, 3, thumb, luma=0.5))
        store.set_vector(c, sids[-1], [0.0] * 768)
    c.commit(); c.close()
    calls = []

    def images(paths):  # the first clip embeds and commits, the second is interrupted
        calls.append(paths)
        if len(calls) > 1:
            raise KeyboardInterrupt
        return [[1.0] + [0.0] * 767 for _ in paths]
    monkeypatch.setattr(embed, "images", images)
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: 1.5)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["refresh-squeeze", "--apply", "--lanes", "1", "--backup", db + ".bak-int"])
    c = store.connect()
    assert c.execute("SELECT count(*) FROM vec_shots WHERE embedding = ?",
                     (store.sqlite_vec.serialize_float32([0.0] * 768),)).fetchone()[0] == 2  # the backup came back
    assert not any(f.endswith(".new.jpg") for f in os.listdir(TMP))


def test_speech_ingest_and_say(tmp_path):
    from footage_index import speech
    c = store.connect(str(tmp_path / "s.db"))
    cid, _ = store.upsert_clip(c, "Shoots/day/a1.mov", "k", 1, 1)
    d = tmp_path / "t" / "pool" / "Shoots" / "day"
    d.mkdir(parents=True)
    segs = [{"start": 1.0, "end": 2.5, "text": " the heron's lands softly"}, {"start": 3.0, "end": 4.0, "text": "[singing]"},
            {"start": 5.0, "end": 6.0, "text": "lyrics", "redacted": True}]
    (d / "a1.json").write_text(json.dumps({"safety": {"version": 1}, "segments": segs}))
    (d / "b1.json").write_text(json.dumps({"segments": [{"start": 0, "end": 1, "text": "unscreened words"}]}))
    cid_b, _ = store.upsert_clip(c, "Shoots/day/b1.mov", "kb", 1, 1)
    (d / "a1.raw.json").write_text(json.dumps({"segments": [{"start": 0, "end": 1, "text": "never read"}]}))
    (d / "gone.json").write_text(json.dumps({"segments": segs}))
    assert speech.ingest(c, str(tmp_path / "t")) == (1, 1, 1, 1)
    assert speech.ingest(c, str(tmp_path / "t")) == (1, 1, 1, 1)  # a second read replaces, not adds
    assert [(r["relpath"], r["t_in"]) for r in speech.say(c, "Heron, lands")] == [("Shoots/day/a1.mov", 1.0)]
    assert speech.say(c, "heron's lands")[0]["t_in"] == 1.0 and speech.say(c, "heron", client=False)
    assert speech.say(c, "lyrics") == speech.say(c, "never read") == speech.say(c, "") == []
    assert speech.say(c, "unscreened words") == []  # a transcript with no screening block is never stored
    store.prune(c, set())
    assert c.execute("SELECT count(*) FROM speech").fetchone()[0] == 0


def test_a_shoot_prefix_without_its_volume_name_finds_the_shoot():
    from footage_index import search, shoot
    c = store.connect(os.path.join(TMP, "volume-prefix.db"))
    for rel in ("Work:Active/test-shoot/a.mp4", "Work:Active/test-shoot-2/b.mp4", "Misc/Active/c.mp4"):
        cid, _ = store.upsert_clip(c, rel, rel, 1, 1, client=0, project="x", fps=24, duration=5.0, status="done")
        store.add_shot(c, cid, 2.0, 0.0, 4.0, f"/x/{cid}.jpg", motion=0.0, faces=0, face_max=0.0, luma=0.5)
    c.commit()
    assert search.shoot_prefix("Active/test-shoot", c) == "Work:Active/test-shoot/"
    assert search.shoot_prefix("Work:Active/test-shoot", c) == "Work:Active/test-shoot/"
    assert search.shoot_prefix("Active/nothing", c) == "Work:Active/nothing/"  # no clips either way
    assert shoot.profile(c, "Active/test-shoot")["clips"] == 1
    store.upsert_clip(c, "Other:Active/d.mp4", "d", 1, 1, client=0, project="x", fps=24, duration=5.0, status="done")
    assert search.shoot_prefix("Active/d", c) == "Active/d/"  # two volumes named Active: no guess


# ---- capture times: the reader, the two columns, the capture-times command ----

def test_capture_time_from_the_container(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg and ffprobe")
    make = lambda name, *meta: subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=gray:s=64x36:d=1:r=24", *meta,
                                               str(tmp_path / name)], check=True) and str(tmp_path / name)
    stamped = make("DJI_20200101000000_0001_D.mp4", "-metadata", "creation_time=2026-03-04T05:06:07Z")
    assert sample.capture_time(stamped) == (calendar.timegm((2026, 3, 4, 5, 6, 7)), "container")  # the container outranks the name
    assert sample.capture_time(make("plain.mp4")) == (None, None)  # ffmpeg writes no creation_time unless told to
    assert sample.capture_time(make("DJI_20260304050607_0002_D.mp4")) == (calendar.timegm((2026, 3, 4, 5, 6, 7)), "name")
    unset = make("clock-never-set.mp4", "-metadata", "creation_time=1970-01-01T00:00:00Z")
    assert sample.capture_time(unset) == (None, None)
    assert sample.capture_time(str(tmp_path / "gone.mp4")) == (None, None)


def test_capture_time_from_a_file_name(tmp_path):
    at = lambda *ymdhms: float(calendar.timegm(ymdhms))
    assert sample.name_time("DJI_20260304050607_0002_D.MP4") == at(2026, 3, 4, 5, 6, 7)
    assert sample.name_time("DJI_20261340050607_0002_D.MP4") is None  # digits that are no date
    # roll_MMDDHHMM_clip has no year: it takes the year of the file's mtime
    june = at(2026, 6, 20, 12, 0, 0)
    assert sample.name_time("A001_06181530_C004.braw", june) == at(2026, 6, 18, 15, 30, 0)
    assert sample.name_time("a001_06181530_c004_proxy.mp4", june) == at(2026, 6, 18, 15, 30, 0)
    assert sample.name_time("A001_06181530_C004.braw") is None  # no mtime, no year
    # ... or the year before, when that would put the take after the file was last written (shot in December, copied in January)
    assert sample.name_time("A001_12301530_C004.braw", at(2027, 1, 3, 9, 0, 0)) == at(2026, 12, 30, 15, 30, 0)
    assert sample.name_time("A001_06201900_C004.braw", june) == at(2026, 6, 20, 19, 0, 0)  # a camera clock a few hours ahead is the same day
    for counter in ("P1000123.MOV", "IMG_1234.MOV", "clip-20260304.mov", "A001_C004.braw"):  # take ids that carry no time
        assert sample.name_time(counter, june) is None
    # a take in the first hours of 1 January on a clock east of UTC, written before midnight UTC: the year after the mtime's
    assert sample.name_time("A001_01010130_C004.braw", at(2026, 12, 31, 22, 0, 0)) == at(2027, 1, 1, 1, 30, 0)
    # digits that are no date or no time of day give nothing, in either form
    for bad in ("DJI_20260232050607_0001_D.MP4", "DJI_20260304250607_0001_D.MP4", "DJI_20260304059907_0001_D.MP4",
                "DJI_20260304050699_0001_D.MP4", "DJI_20260229050607_0001_D.MP4"):  # day 32, hour 25, minute 99, second 99, 29 Feb 2026
        assert sample.name_time(bad) is None, bad
    for bad in ("A001_02300000_C001.braw", "A001_06182500_C004.braw", "A001_06181599_C004.braw", "A001_13011530_C004.braw"):
        assert sample.name_time(bad, june) is None, bad
    assert sample.name_time("A001_02291200_C001.braw", at(2026, 3, 2, 0, 0, 0)) is None            # no 29 February near 2026
    assert sample.name_time("A001_02291200_C001.braw", at(2024, 3, 2, 0, 0, 0)) == at(2024, 2, 29, 12, 0, 0)


def test_a_failed_probe_gives_no_time_and_only_a_tagless_file_falls_to_its_name(tmp_path, monkeypatch):
    june = float(calendar.timegm((2026, 6, 20, 12, 0, 0)))
    p = tmp_path / "A001_06181530_C004.braw"
    p.write_bytes(b"x")
    os.utime(p, (june, june))
    ran = lambda code, out: lambda *a, **k: types.SimpleNamespace(returncode=code, stdout=out)
    monkeypatch.setattr(sample.subprocess, "run", ran(0, '{"format": {}, "streams": [{}]}'))  # ffprobe read it: no creation tag
    assert sample.capture_time(str(p)) == (float(calendar.timegm((2026, 6, 18, 15, 30, 0))), "name")
    # ffprobe failed, hung, was not there or said nothing readable: no time, so a later capture-times run reads the file
    # again (a name's wall-clock time beside its siblings' container times would sit hours off and never be corrected)
    def raises(e):
        def run(*a, **k):
            raise e
        return run
    for run in (ran(1, ""), ran(0, "not json"), raises(subprocess.TimeoutExpired("ffprobe", 120)), raises(FileNotFoundError("ffprobe"))):
        monkeypatch.setattr(sample.subprocess, "run", run)
        assert sample.capture_time(str(p)) == (None, None)


def test_process_returns_the_capture_time(monkeypatch, tmp_path):
    monkeypatch.setattr(sample, "desqueeze_factor", lambda p: None)
    monkeypatch.setattr(sample, "probe", lambda p: {"codec": "h264", "width": 1, "height": 1, "fps": 24.0, "duration": 1.0})
    monkeypatch.setattr(sample, "detect", types.SimpleNamespace(detect_paths=lambda ps: ([{}], [])), raising=False)
    monkeypatch.setattr(sample, "vision", types.SimpleNamespace(face_boxes=lambda t: {}), raising=False)
    monkeypatch.setattr(sample, "THUMBS", os.path.join(TMP, "ct"))
    monkeypatch.setattr(sample, "grab", lambda *a, **k: False)
    monkeypatch.setattr(sample, "capture_time", lambda p: (1234.5, "container") if p.endswith("/a.mov") else (None, None))
    _put(tmp_path, "a.mov", 1); _put(tmp_path, "b.mov", 1)
    meta, _ = sample.process(str(tmp_path), "a.mov", 1)
    assert (meta["captured_at"], meta["captured_from"]) == (1234.5, "container")
    meta, _ = sample.process(str(tmp_path), "b.mov", 1)
    assert (meta["captured_at"], meta["captured_from"]) == (None, None)


def test_capture_columns_are_added_on_connect_and_tolerated_when_absent(tmp_path):
    db = str(tmp_path / "old.db")
    c = store.connect(db)
    cid, _ = store.upsert_clip(c, "Shoots/harvest-day/a.mov", "k", 1, 5, duration=9.0)
    c.execute("ALTER TABLE clips DROP COLUMN captured_at")  # a database from before the two columns
    c.execute("ALTER TABLE clips DROP COLUMN captured_from")
    c.commit(); c.close()
    cols = lambda c: {r[1] for r in c.execute("PRAGMA table_info(clips)")}
    ro = store.connect(db, readonly=True)
    assert not {"captured_at", "captured_from"} & cols(ro) and store.capture_times(ro) == {}  # read-only: nothing added, nothing breaks
    ro.close()
    for _ in range(2):  # a read-write connect adds them, once
        c = store.connect(db)
        assert {"captured_at", "captured_from"} <= cols(c)
        assert [tuple(r) for r in c.execute("SELECT relpath, mtime, duration, captured_at, captured_from FROM clips")] == \
            [("Shoots/harvest-day/a.mov", 5, 9.0, None, None)]
        c.close()
    c = store.connect(db)
    assert store.capture_times(c) == {}  # the columns are there and empty
    store.set_clip(c, cid, captured_at=77.5, captured_from="name")
    store.upsert_clip(c, "Shoots/river-walk/b.mov", "k", 1, 5, captured_at=99.0, captured_from="container")
    assert store.capture_times(c) == {cid: (77.5, "name"), cid + 1: (99.0, "container")}
    assert store.capture_times(c, "Shoots/harvest-day/") == {cid: (77.5, "name")}


def test_index_stores_the_capture_time(idx, monkeypatch):
    mount, db, run = idx
    _put(mount, "Shoots/a.mov", 10)
    monkeypatch.setattr(sample, "process", lambda root, rel, cid: ({"duration": 9.0, "captured_at": 1234.5, "captured_from": "container"}, []))
    run()
    assert store.capture_times(store.connect()) == {1: (1234.5, "container")}


def test_capture_times_dry_run_then_apply(idx, capsys, monkeypatch):
    mount, db, run = idx
    from footage_index import __main__ as cli
    _put(mount, "Shoots/harvest-day/DJI_20260304050607_0001_D.MP4", 100)   # a time in the name
    _put(mount, "Shoots/harvest-day/A001_01020304_C001.mov", 100)          # ... and one with no year
    _put(mount, "Shoots/harvest-day/P1000001.MOV", 100)                    # a counter: no time anywhere (the bytes are no container)
    _put(mount, "Shoots/river-walk/DJI_20260305050607_0002_D.MP4", 100)
    run()   # the fixture's stand-in for sampling returns no capture time, as an index built before the columns
    monkeypatch.setattr(sample, "_creation_stamps", lambda p: [])  # as if ffprobe read each file and found no tag
    c = store.connect()
    for sid in [r[0] for r in c.execute("SELECT id FROM shots")]:
        store.set_caption(c, sid, {"subject": "s"}, "m")
    c.execute("INSERT INTO clips(relpath, key) VALUES ('Shoots/harvest-day/DJI_20260304050607_0009_D.MP4', 'k')")  # its file is gone
    c.commit(); c.close()
    before = _counts(db)
    got = lambda: dict(sqlite3.connect(db).execute("SELECT relpath, captured_from FROM clips WHERE captured_at IS NOT NULL"))
    capsys.readouterr()
    cli.main(["capture-times"])
    out = capsys.readouterr().out
    assert json.loads(out[:out.index("}") + 1]) == {"clips": 5, "already_set": 0, "unreachable": 1, "container": 0, "name": 3,
                                                    "no_time_in_file": 1, "applied": False}
    assert "dry run: nothing written" in out and got() == {} and not [f for f in os.listdir(os.path.dirname(db)) if ".bak-" in f]
    cli.main(["capture-times", "--prefix", "Shoots/harvest-day", "--apply", "--date", "t"])
    out = capsys.readouterr().out
    assert '"clips": 4' in out and '"name": 2' in out and "capture-times: 2 clip(s) updated, counts equal" in out
    assert os.path.exists(db + ".bak-capture-times-t") and _counts(db) == before
    assert got() == {"Shoots/harvest-day/DJI_20260304050607_0001_D.MP4": "name", "Shoots/harvest-day/A001_01020304_C001.mov": "name"}
    at = sqlite3.connect(db).execute("SELECT captured_at FROM clips WHERE relpath LIKE '%0001_D.MP4'").fetchone()[0]
    assert at == calendar.timegm((2026, 3, 4, 5, 6, 7))
    # the same run again: nothing left under that prefix, so no backup is asked for and nothing is written
    cli.main(["capture-times", "--prefix", "Shoots/harvest-day", "--apply", "--date", "t"])
    out = capsys.readouterr().out
    assert '"already_set": 2' in out and '"name": 0' in out and "capture-times: nothing to write" in out
    # the rest of the index; a value already stored is never overwritten
    c = store.connect()
    c.execute("UPDATE clips SET captured_at = 5.0, captured_from = 'container' WHERE relpath LIKE '%A001_01020304_C001.mov'")
    c.commit(); c.close()
    with pytest.raises(SystemExit, match="bak-capture-times-t exists; move it aside first"):  # a backup is never written over
        cli.main(["capture-times", "--apply", "--date", "t"])
    assert len(got()) == 2
    cli.main(["capture-times", "--apply", "--date", "t2"])
    assert "1 clip(s) updated, counts equal" in capsys.readouterr().out and len(got()) == 3 and _counts(db) == before
    assert sqlite3.connect(db).execute("SELECT captured_at FROM clips WHERE relpath LIKE '%A001_01020304_C001.mov'").fetchone()[0] == 5.0
    # counts that move during the write: the backup is put back
    c = store.connect()
    c.execute("UPDATE clips SET captured_at = NULL, captured_from = NULL")
    c.commit(); c.close()
    gc.collect()  # this test's own unclosed read connections: one alive across a restore would keep the WAL index it replaces
    real = sqlite3.Connection.executemany
    class Leaky(sqlite3.Connection):
        def executemany(self, sql, rows):
            self.execute("DELETE FROM captions")
            return real(self, sql, rows)
    connect = store.connect
    def leaky(*a, **k):
        c = connect(*a, **k)
        c.close()
        c = sqlite3.connect(db, factory=Leaky)
        c.row_factory = sqlite3.Row
        return c
    monkeypatch.setattr(store, "connect", leaky)
    with pytest.raises(SystemExit, match="counts moved, restored"):
        cli.main(["capture-times", "--apply", "--date", "t3"])
    assert _counts(db) == before and got() == {}
