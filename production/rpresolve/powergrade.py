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
this run grabbed stays in the album, labelled, and the result says so: no tool here calls a
Delete* method (the write-path guard, test_mcp_writes), so take it out on screen, or export
it from the Gallery by hand.

A PowerGrade album is shared by every project in the database, so a .drp snapshot would not
hold it; nothing is snapshotted. The write only adds: one still, and the album when it is
new (the API has no call that deletes an album).
"""

import glob
import json
import os
import re

from rpresolve import api, grade, paths, snapshot
from rpresolve.workflows import Refused, _frames_to_timecode, plan_sha

PAGE = "color"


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
