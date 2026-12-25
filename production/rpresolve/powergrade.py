"""
powergrade: the work behind the MCP tool save_powergrade. It does by script the end of a
grade build that was done on screen until 2026-12-11: grab a still of one timeline item's
grade into a named PowerGrade album, label it, export its .drx, and write beside it the
{num_nodes, labels, enabled} manifest apply_grade reads a .drx back against.

Calls (Resolve 21.2.1, DaVinciResolveScript.pyi): Project.GetGallery,
Gallery.GetGalleryPowerGradeAlbums, CreateGalleryPowerGradeAlbum, GetAlbumName, SetAlbumName,
GetCurrentStillAlbum, SetCurrentStillAlbum; Timeline.GrabStill ("from the current video
clip"); GalleryStillAlbum.GetStills, GetLabel, SetLabel, ExportStills.

GrabStill takes the clip selected on the Color page, not the item under the playhead (T49 in
resolve-traps.md, measured twice), and the API can read the selection (Timeline.GetSelectedClips)
but not set it. So the item must be the one clip selected on its timeline: the dry run says
when it is not, and the real run refuses to grab until a person clicks it on screen.

What the scripting API cannot do stays a screen step: it has no call that adds, deletes or
connects a node, and none that sets a Color Space Transform's boxes or any other OFX
parameter (the Graph class offers labels, colours, LUTs, cache mode, enabled state and
ApplyGradeFromDRX, nothing more). Build the grade on screen, or offline as a .drx; this
tool saves what the item holds.

ExportStills returns False and writes nothing unless the Gallery panel is open on the Color
page, and no call opens it (measured by samuelgursky/davinci-resolve-mcp, CHANGELOG
"ExportStills needs the Gallery panel open"; MIT, THIRD_PARTY.md). When it fails, the still
this run grabbed stays in the album, labelled, and the result says so: save_powergrade deletes
nothing, so take it out on screen, or export it from the Gallery by hand.

A PowerGrade album is shared by every project in the database, so a .drp snapshot would not
hold it; nothing is snapshotted. The write only adds: one still, and the album when it is
new (the API has no call that deletes an album).

still_albums is the write tool for the project's own still albums, and read_albums the read
behind list_still_albums: make an album (Gallery.CreateGalleryStillAlbum, SetAlbumName),
import saved stills into one (GalleryStillAlbum.ImportStills) or grab a still of every clip of
a timeline into one (Timeline.GrabAllStills). Still albums belong to the project, so the .drp
snapshot comes first. A still has no id the API can read, so what changed is read as the
number of stills and their labels, in every album, before and after. delete_stills takes stills
out of a still album (GalleryStillAlbum.DeleteStills), each named by its place and its label; a
PowerGrade album is not touched, since every project shares it. All of these calls ran and read
back on Resolve Studio 21.2.2 on 2026-12-25: the grabbed stills landed in the album
SetCurrentStillAlbum named. ImportStills and GrabAllStills are made with the Color page open;
whether they need it, or the Gallery panel as ExportStills does, is not known.
"""

import contextlib
import glob
import json
import os
import re
from collections import Counter

from rpresolve import api, framewrite, grade, gradewrite, paths, snapshot
from rpresolve.workflows import Refused, _frames_to_timecode, plan_sha

PAGE = "color"
# still_albums: action -> the inputs it needs beside the album
STILL_ACTIONS = {"create": (), "import": ("files",), "grab_all": ("timeline",),
                 "delete_stills": ("stills",)}
STILL_FRAMES = {"first": 1, "middle": 2}  # GrabAllStills' stillFrameSource
# The formats README.txt lists for ExportStills; nothing says which of them ImportStills takes.
STILL_FILES = (".drx", ".dpx", ".cin", ".tif", ".tiff", ".jpg", ".jpeg", ".png", ".ppm", ".bmp",
               ".xpm")


def _album(gallery, name):
    """The PowerGrade album named `name`, or None. Two with the name are refused."""
    hits = [a for a in gallery.GetGalleryPowerGradeAlbums() or []
            if gallery.GetAlbumName(a) == name]
    if len(hits) > 1:
        raise Refused(f"{len(hits)} PowerGrade albums are named '{name}'; rename one on screen")
    return hits[0] if hits else None


def _timecode(tl, frame):
    raw = str(api._safe_call(tl, "GetSetting", "timelineFrameRate") or "")
    m = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)", raw)
    if not m:
        raise Refused(f"the frame rate of '{tl.GetName()}' could not be read ({raw!r}), so the "
                      "playhead cannot be put on the item.")
    drop = (str(api._safe_call(tl, "GetSetting", "timelineDropFrameTimecode")) == "1"
            or "DF" in raw.upper())
    return _frames_to_timecode(frame, float(m.group(1)), drop)


def _selected(tl):
    """Selected video items: a clip's linked audio and transitions selected with it do not count."""
    video = {api._safe_call(x, "GetUniqueId")
             for t in range(1, int(api._safe_call(tl, "GetTrackCount", "video") or 0) + 1)
             for x in api._safe_call(tl, "GetItemListInTrack", "video", t) or []}
    picked = (api._safe_call(c, "GetUniqueId") for c in api._safe_call(tl, "GetSelectedClips") or [])
    return [u for u in picked if u in video]


def manifest_of(g):
    """The apply_grade manifest of a read_grade result."""
    man = {"num_nodes": g["num_nodes"], "labels": [n["label"] for n in g["nodes"]]}
    enabled = [n["enabled"] for n in g["nodes"]]
    if all(isinstance(e, bool) for e in enabled):  # a build without GetNodeEnabled reads None
        man["enabled"] = enabled
    return man


def save_powergrade(resolve, project_name, timeline, item, name, album, out_dir, track=1,
                    dry_run=False, project_id=None, expect_sha=None):
    """Save the grade of video item `item` (raw track position on V`track`) of `timeline` as a
    PowerGrade labelled `name` in the PowerGrade album `album` (made when missing), export it
    to `out_dir`/`name`_<still number>.drx and write `name`_<still number>.json beside it.
    Returns {project, timeline, item, album, name, manifest, files, ok, detail,
    ui_restore_problems, warnings, plan_sha, dry_run, exit_status}."""
    if not name.strip() or "/" in name or name.startswith("."):
        raise Refused("name is the still's label and the file prefix: not empty, no '/', "
                      "not starting with '.'")
    out_dir = os.path.expanduser(out_dir)
    if not os.path.isabs(out_dir) or not os.path.isdir(out_dir):
        raise Refused(f"out_dir must be an existing absolute folder, not {out_dir!r}")
    problem = snapshot._folder_problem(out_dir) or paths.out_problem(
        os.path.join(out_dir, name + ".json"))
    if problem:
        raise Refused(problem)
    taken = sorted(glob.glob(os.path.join(glob.escape(out_dir), glob.escape(name) + "_*")))
    if taken:
        raise Refused(f"{taken[0]} exists; an export is never written beside or over "
                      f"another one of the same name ({len(taken)} file(s))")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl_name}' has {tracks} video track(s).")
    items = tl.GetItemListInTrack("video", track) or []
    if not 1 <= item <= len(items):
        raise Refused(f"no item {item} on V{track} ({len(items)} item(s)).")
    it = items[item - 1]
    g = grade.read_grade(it)
    if not g or grade.is_default_graph(g["fingerprint"]):
        raise Refused(f"item {item} {it.GetName()} holds no grade to save "
                      f"({'no node graph' if not g else 'its graph is default'})")
    gallery = project.GetGallery()
    if not gallery:
        raise Refused("the project has no gallery the API can read")
    pg = _album(gallery, album)
    if pg is not None and any(pg.GetLabel(s) == name for s in pg.GetStills() or []):
        raise Refused(f"a still labelled '{name}' is already in the PowerGrade album '{album}'; "
                      "pick another name")
    warnings = [f"PowerGrade album '{album}' does not exist; it will be made (the API "
                "cannot delete an album)" if pg is None else
                f"adds a still to the PowerGrade album '{album}', which every project in "
                "the database shares; no snapshot can hold it, and the write only adds"]
    if _selected(tl) != [it.GetUniqueId()]:
        warnings.append(f"T49: GrabStill takes the clip selected on the Color page and the "
                        f"API cannot select one. Click item {item} {it.GetName()} of "
                        f"'{tl_name}' on the Color page, alone, before the real run; it "
                        "refuses to grab otherwise")
    manifest = manifest_of(g)
    sha = plan_sha("save_powergrade", pin.unique_id, tl_id, track, item, it.GetName(),
                   g["fingerprint"], name, album, pg is None, out_dir)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl_id, "track": track},
           "item": {"index": item, "name": it.GetName()}, "album": album,
           "album_exists": pg is not None, "name": name, "manifest": manifest, "files": [],
           "ok": False, "detail": None, "ui_restore_problems": [], "warnings": warnings,
           "plan_sha": sha, "dry_run": dry_run, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the item, its grade or the album "
                      "differ); run the dry run again and review it")
    pin.check(pm)
    tc = _timecode(tl, it.GetStart())
    playhead = api._safe_call(tl, "GetCurrentTimecode")
    snap = api.UISnapshot(resolve, project)
    with snap:
        out["ok"], out["detail"] = _grab_and_export(resolve, project, gallery, tl, it, tc, pg,
                                                    album, name, out_dir, manifest, out)
        if api._safe_call(tl, "GetCurrentTimecode") != playhead and playhead and \
                not api._safe_call(tl, "SetCurrentTimecode", playhead):
            snap.problems.append(f"could not put the playhead of '{tl_name}' back to {playhead}")
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 0 if out["ok"] and not snap.problems else 1
    return out


def _grab_and_export(resolve, project, gallery, tl, it, tc, pg, album, name, out_dir,
                     manifest, out):
    """The real run inside the UI snapshot. Returns (ok, detail)."""
    if not project.SetCurrentTimeline(tl) or api._safe_call(
            project.GetCurrentTimeline(), "GetUniqueId") != tl.GetUniqueId():
        return False, f"could not make '{tl.GetName()}' current"
    if resolve.GetCurrentPage() != PAGE and not (resolve.OpenPage(PAGE)
                                                and resolve.GetCurrentPage() == PAGE):
        return False, "could not open the Color page, where a still is grabbed"
    tl.SetCurrentTimecode(tc)  # shows the item in the viewer; the grab follows the selection
    if _selected(tl) != [it.GetUniqueId()]:
        return False, (f"item {out['item']['index']} is not the one clip selected on "
                       f"'{tl.GetName()}' (T49: GrabStill takes the selected clip, and the API "
                       "cannot select one). Click it on the Color page and rerun; nothing was "
                       "grabbed")
    was = gallery.GetCurrentStillAlbum()  # before a new album can become current
    if pg is None:
        pg = gallery.CreateGalleryPowerGradeAlbum()
        if not pg or not gallery.SetAlbumName(pg, album) or gallery.GetAlbumName(pg) != album:
            return False, f"could not make the PowerGrade album '{album}'"
        out["album_made"] = True
    count = len(pg.GetStills() or [])
    if not gallery.SetCurrentStillAlbum(pg):
        return False, f"could not make '{album}' the current album, so nothing was grabbed"
    try:
        still = tl.GrabStill()
    finally:
        if was is not None:
            gallery.SetCurrentStillAlbum(was)
    if not still:
        return False, "GrabStill returned nothing"
    if len(pg.GetStills() or []) != count + 1:
        where = gallery.GetAlbumName(was) if was is not None else "another album"
        return False, (f"GrabStill did not add the still to '{album}'; look for it in "
                       f"'{where}' and take it out on screen")
    if not pg.SetLabel(still, name) or pg.GetLabel(still) != name:
        return False, (f"could not label the still '{name}'; it is in '{album}' unlabelled: "
                       "take it out on screen")
    exported = bool(pg.ExportStills([still], out_dir, name, "drx"))
    drx = sorted(glob.glob(os.path.join(glob.escape(out_dir), glob.escape(name) + "_*.drx")))
    out["files"] = sorted(glob.glob(os.path.join(glob.escape(out_dir), glob.escape(name) + "_*")))
    if not exported or len(drx) != 1:
        return False, (f"ExportStills {'returned False' if not exported else f'wrote {len(drx)} .drx'}"
                       f". It writes only while the Gallery panel is open on the Color page "
                       f"(no call opens it). The PowerGrade '{name}' is saved in '{album}': "
                       "export it from the Gallery by hand, or take it out on screen, open the "
                       "panel and rerun.")
    man_path = os.path.splitext(drx[0])[0] + ".json"
    with paths.atomic_path(man_path) as tmp:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f)
    out["files"].append(man_path)
    out["drx"], out["manifest_path"] = drx[0], man_path
    return True, (f"PowerGrade '{name}' in '{album}' ({manifest['num_nodes']} node(s)), "
                  f"exported to {drx[0]} with its manifest")


def read_albums(gallery, labels=True):
    """[{kind, name, stills, labels, album}] of every still album and then every PowerGrade
    album, in the gallery's order: kind is still or powergrade, stills how many it holds,
    labels their labels (None with labels False). stills and labels are None where GetStills
    answered no list: the album was not read, and may hold stills. album is the handle. Refused
    when a list of albums could not be read."""
    out = []
    for kind, call in (("still", "GetGalleryStillAlbums"),
                       ("powergrade", "GetGalleryPowerGradeAlbums")):
        albums = api._safe_call(gallery, call)
        if not isinstance(albums, (list, tuple)):
            raise Refused(f"the {kind} albums could not be read ({call} answered no list)")
        for a in albums:
            stills = api._safe_call(a, "GetStills")
            read = isinstance(stills, (list, tuple))
            out.append({"kind": kind, "name": api._safe_call(gallery, "GetAlbumName", a),
                        "stills": len(stills) if read else None,
                        "labels": ([api._safe_call(a, "GetLabel", s) for s in stills]
                                   if read and labels else None), "album": a})
    return out


def _still_album(rows, name):
    """The one still album named `name` of read_albums' rows, None when there is none. Two
    with the name, or one whose stills cannot be read, are refused."""
    hits = [r for r in rows if (r["kind"], r["name"]) == ("still", name)]
    if len(hits) > 1:
        raise Refused(f"{len(hits)} still albums are named '{name}'; rename one on screen")
    if hits and hits[0]["labels"] is None:
        raise Refused(f"the stills of '{name}' could not be read (GetStills answered no list), "
                      "so what a write adds to it could not be read back")
    return hits[0] if hits else None


def _still_files(files):
    """[(path, size, mtime)] of the files to import."""
    out, stems = [], set()
    for p in files:
        stem, ext = os.path.splitext(p)
        if not os.path.isabs(p) or ext.lower() not in STILL_FILES:
            raise Refused(f"{p}: files are absolute paths to saved stills "
                          f"({', '.join(STILL_FILES)})")
        if not os.path.isfile(p):
            raise Refused(f"{p} is not a file")
        if stem in stems:
            raise Refused(f"{stem} is given twice: an exported still is a .drx and an image of "
                          "the same name, so give one of the two")
        stems.add(stem)
        st = os.stat(p)
        out.append((p, st.st_size, st.st_mtime_ns))
    return out


def _album_keys(rows):
    """What a write could change in the albums, hashable and in order."""
    return [(r["kind"], r["name"], None if r["labels"] is None else tuple(r["labels"]))
            for r in rows]


def _delete_stills(album, wanted):
    """The one place stills are deleted: the stills of the still album handle `album` that
    `wanted`, [{index, label}], names, and only when each has that label there now."""
    stills = album.GetStills() or []
    chosen = [stills[w["index"] - 1] for w in wanted if w["index"] <= len(stills)]
    if [album.GetLabel(s) for s in chosen] != [w["label"] for w in wanted]:
        return "not called: the stills at these places have other labels now"
    return album.DeleteStills(chosen)


def _named_stills(stills, target):
    """`stills` in album order, checked against the labels of `target` (a read_albums row)."""
    labels = target["labels"]
    if len({s["index"] for s in stills}) != len(stills):
        raise Refused("stills names a place more than once")
    for s in stills:
        held = labels[s["index"] - 1] if s["index"] <= len(labels) else None
        if held is None or held != s["label"]:
            raise Refused(f"still {s['index']} of '{target['name']}' " + (
                f"is labelled '{held}', not '{s['label']}'" if held is not None else
                f"is not there or reads no label ({len(labels)} still(s))")
                + "; list_still_albums with album lists the labels in order")
    return sorted(({"index": s["index"], "label": s["label"]} for s in stills),
                  key=lambda s: s["index"])


def still_albums(resolve, project_name, action, album, files=None, timeline=None, frame=None,
                 stills=None, dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """One of: create (a new, empty still album named `album`), import (`files`, saved stills, into
    the still album `album`), grab_all (one still of every clip of `timeline`, at its first or
    middle `frame`, into `album`) and delete_stills (`stills`, [{index, label}], index from 1 in
    the album's order, taken out of `album`). `album` is an exact name; every action but create
    needs it to exist. Every album is read before and after through the gallery anew, and that read
    decides ok; the calls' own answers are `returned`. A still or PowerGrade album other than
    `album` that changed is a leak. exit_status 2 says grab_all added another number of stills than
    the timeline has clips. The project is exported as a .drp first, and the current album, page,
    timeline and playhead are put back."""
    if action not in STILL_ACTIONS:
        raise Refused(f"action must be one of {', '.join(STILL_ACTIONS)}")
    for key, value in (("files", files), ("timeline", timeline), ("stills", stills)):
        if (key in STILL_ACTIONS[action]) != bool(value):
            raise Refused(f"{action} takes {'no ' if value else ''}{key}")
    if frame and action != "grab_all":
        raise Refused(f"{action} takes no frame")
    if album != album.strip() or not album:
        raise Refused("album is the album's exact name, with no space at either end")
    frame = (frame or "first") if action == "grab_all" else None
    stats = _still_files(files or [])
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    gallery = project.GetGallery()
    if not gallery:
        raise Refused("the project has no gallery the API can read")
    rows = read_albums(gallery)
    target = _still_album(rows, album)
    if (target is None) != (action == "create"):
        raise Refused(f"the project already has a still album '{album}'" if target else
                      f"no still album is named '{album}' (list_still_albums shows them; "
                      "action create makes one)")
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": action, "album": album,
           "stills": target and target["stills"], "results": [], "leaks": [], "warnings": [],
           "ui_restore_problems": [], "policy_warnings": [], "dry_run": dry_run,
           "exit_status": 0}
    tl, items, clips = None, [], 0
    if action == "create":
        out["warnings"].append("the API cannot delete an album: taking it out is a screen step")
    elif action == "import":
        out["files"] = [p for p, _, _ in stats]
    elif action == "delete_stills":
        out["deletes"] = _named_stills(stills, target)
        twins = [s["index"] for s in out["deletes"] if target["labels"].count(s["label"]) > 1]
        if twins:
            out["warnings"].append(f"another still of '{album}' has the label of still(s) {twins}, "
                                   "so the labels read back cannot tell which of them went")
        out["warnings"].append(f"deletes {len(stills)} of the {target['stills']} still(s) of "
                               f"'{album}', each with the grade it holds; the real run exports "
                               "the project with its stills as a .drp first, the way back")
    else:
        _, tl = api.find_timeline(project, timeline)
        tl_name = tl.GetName()
        tracks = range(1, int(tl.GetTrackCount("video") or 0) + 1)
        items = [[t, it.GetName(), it.GetStart(), it.GetEnd()] for t in tracks
                 for it in tl.GetItemListInTrack("video", t) or []]
        by_track = {t: len(api.clip_items(tl, t)) for t in tracks}
        clips = sum(by_track.values())
        if not clips:
            raise Refused(f"'{tl_name}' has no video clip to grab a still of")
        out.update(frame=frame, clips=clips, timeline={
            "name": tl_name, "unique_id": tl.GetUniqueId(), "clips_per_track": by_track})
        if not tl_name.endswith(snapshot.AUTO):
            out["policy_warnings"].append(
                f"'{tl_name}' is not an [auto] timeline; the stills are grabbed from it, it is "
                "not changed, and a real run exports the project as a .drp first")
    adds = clips or len(stats)
    if adds:
        out["warnings"].append(f"adds {'about ' if clips else ''}{adds} still(s) to '{album}'; "
                               "delete_stills takes one out again, by its place and label")
    unread = [f"{r['kind']} album '{r['name']}'" for r in rows if r["labels"] is None]
    if unread:
        out["warnings"].append(f"not read, so a change there would not be seen: "
                               f"{', '.join(unread)}")
    sha = out["plan_sha"] = plan_sha(
        "still_albums", pin.unique_id, action, album, stats, frame,
        tl and tl.GetUniqueId(), items, _album_keys(rows), out.get("deletes"))
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the albums, the files or the timeline "
                      "differ); run the dry run again and review it")
    snapshot.project(pm, project)
    playhead = api._safe_call(tl, "GetCurrentTimecode")
    snap = api.UISnapshot(resolve, project)
    with snap, (api.timeline_current(resolve, project, tl) if tl
                else contextlib.nullcontext()):
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        if action != "create" and not gradewrite._on_page(resolve, PAGE):
            raise Refused("the Color page could not be opened, so nothing was written")
        gallery = project.GetGallery()
        before = read_albums(gallery)
        if _album_keys(before) != _album_keys(rows):
            raise Refused("the albums read differently from the plan now, so nothing was written; "
                          "open the Color page and run the dry run again")
        said = _still_write(gallery, tl, action, _still_album(before, album), out)
        if tl:
            framewrite._playhead_back(tl, playhead, out)
        try:
            after = read_albums(project.GetGallery())
        except Refused:
            after = None
    out["ui_restore_problems"] += snap.problems
    ok, detail = _still_judge(action, album, before, after, len(stats), out)
    detail["returned"] = said
    out["results"] = [{"name": album, "ok": ok, "detail": detail}]
    failed = not ok or out["leaks"] or out["ui_restore_problems"]
    out["exit_status"] = 1 if failed else 2 if clips and detail["added"] != clips else 0
    return out


def _still_write(gallery, tl, action, target, out):
    """The one call of still_albums on `target` (a read_albums row, None for create), and the
    current album put back. Returns what each call answered; nothing here decides whether it
    took."""
    album = out["album"]
    was = api._safe_call(gallery, "GetCurrentStillAlbum")
    was_name = api._safe_call(gallery, "GetAlbumName", was) if was else None
    said = {}
    try:
        if action == "create":
            made = gallery.CreateGalleryStillAlbum()
            said["CreateGalleryStillAlbum"] = bool(made)
            if made:
                said["SetAlbumName"] = gallery.SetAlbumName(made, album)
        else:
            into = target["album"]
            if action == "import":
                said["ImportStills"] = into.ImportStills(list(out["files"]))
            elif action == "delete_stills":
                said["delete"] = _delete_stills(into, out["deletes"])
            else:
                said["SetCurrentStillAlbum"] = gallery.SetCurrentStillAlbum(into)
                if gallery.GetAlbumName(gallery.GetCurrentStillAlbum()) == album:
                    got = tl.GrabAllStills(STILL_FRAMES[out["frame"]])
                    said["GrabAllStills"] = len(got) if isinstance(got, (list, tuple)) else got
                else:
                    said["not_written"] = f"'{album}' could not be made the current album"
    except Exception as e:
        said["error"] = f"{type(e).__name__}: {e}"
    if was:
        api._safe_call(gallery, "SetCurrentStillAlbum", was)
        if api._safe_call(gallery, "GetAlbumName", api._safe_call(
                gallery, "GetCurrentStillAlbum")) != was_name:
            out["ui_restore_problems"].append(
                f"could not make '{was_name}' the current album again")
    elif action == "grab_all":
        out["ui_restore_problems"].append(
            "the current album could not be read, so it was not put back")
    return said


def _still_judge(action, album, before, after, files, out):
    """(ok, detail) of a still_albums run from every album before and after; fills leaks."""
    if after is None:
        return False, {"added": None, "problem": "the albums could not be read back; look in the "
                                                 "Gallery before any retry"}
    was, now = Counter(_album_keys(before)), Counter(_album_keys(after))
    other = [k for k in (was - now) + (now - was) if k[:2] != ("still", album)]
    new = [r for r in after if (r["kind"], r["name"]) == ("still", album)]
    if action == "create":
        ok, detail = len(new) == 1, {"stills": [r["stills"] for r in new]}
        left = [k for k in other if not ok and k in now - was and k[0] == "still"]
        if left:
            detail["left_behind"] = [k[1] for k in left]
            other = [k for k in other if k not in left]
    else:
        old = next(r for r in before if (r["kind"], r["name"]) == ("still", album))
        labels = new[0]["labels"] if len(new) == 1 else None
        added = None if labels is None else len(labels) - len(old["labels"])
        kept = Counter(old["labels"]) - Counter(s["label"] for s in out.get("deletes", ()))
        lost = labels is not None and bool(kept - Counter(labels))
        detail = {"stills_before": old["stills"], "added": added,
                  "stills_after": None if labels is None else len(labels)}
        ok = bool(added) and not lost and added > 0 and (action != "import" or added == files)
        if lost:
            detail["problem"] = "a still nobody named is gone or has another label"
        if action == "delete_stills":
            ok = labels is not None and Counter(labels) == kept
        elif not ok and added != 0:
            detail["before_any_retry"] = ("stills were or may have been added; look at the album "
                                          "first, since a retry adds them again")
    out["leaks"] = sorted({f"{k[0]} album '{k[1]}'" for k in other})
    return ok, detail
