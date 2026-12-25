"""
gradewrite: the grade writes behind the MCP tools cdl_apply, copy_grade, color_versions,
node_set, auto_color and magic_mask, on items of one video track. Each plans first (plan_sha), refuses bad input, reads every
write back (but for magic_mask, whose track nothing reads) and compares the grades of every other item using the same media, on other
timelines and on this track, before and after (a change there is a leak). A timeline whose
name does not end ' [auto]' is warned and snapshotted first (rpresolve.snapshot).

color_versions deletes two things, each by its exact name: a local grade version that is neither
the item's current nor its last (TimelineItem.DeleteVersionByName) and a colour group
(Project.DeleteColorGroup), which by the stub ungroups its clips, so its two shared grades are
gone. A copy that holds the thing is made first: _way_back for a version, a .drp for a group.
Both deletes ran and read back on Resolve Studio 21.2.2 on 2026-12-25.

Ported in part from samuelgursky/davinci-resolve-mcp (MIT; THIRD_PARTY.md), file
src/server.py and src/utils/cdl.py at commit 1cd70e4543062e90c0bba04710f67ca0a72b95c5:
- SetCDL takes every value as text ("1.0 1.0 1.0"), as Resolve's README example does
  (normalize_cdl_payload); keys are matched in any case (canonicalize_cdl_keys).
- NodeIndex is 1-based and is checked against the item's node graph first, since a
  missing node makes SetCDL return False with no reason (_cdl_node_preflight).
- CopyGrades copies the current node stack layer onto every target in one call and
  replaces the targets' whole graph (_safe_copy_grade).
- Versions are named, type 0 local and 1 remote; takes are 1-based; a colour group is
  found by name in Project.GetColorGroupsList (timeline_item_color, timeline_item_takes).
The plan, guard, journal and read-back are this toolkit's, and so are color_versions'
create_group, remove_from_group and rename_version (Project.AddColorGroup,
TimelineItem.RemoveFromColorGroup and RenameVersionByName; they ran and read back on Resolve
Studio 21.2.2 on 2026-12-25). auto_color's calls (TimelineItem.ApplyAutoColor,
SetAutoColorEnabled, GetAutoColorEnabled and ClearAutoColor, 21.2) ran and read back there too;
which frame an apply analysed was not checked, so that rule is the stub's. magic_mask's
TimelineItem.CreateMagicMask (T21) and RegenerateMagicMask answered False on an item nobody had
drawn on; neither is run live on a drawn mask.
"""

import contextlib

from rpresolve import api, grade, snapshot
from rpresolve.workflows import Refused, _media_id, _shared_items, plan_sha

CDL_KEYS = ("slope", "offset", "power")
IDENTITY = {"slope": [1.0, 1.0, 1.0], "offset": [0.0, 0.0, 0.0], "power": [1.0, 1.0, 1.0],
            "saturation": 1.0}
TOLERANCE = 1e-3
# color_versions: action -> the inputs it needs
ACTIONS = {"add_version": ("name",), "load_version": ("name",), "select_take": ("take",),
           "assign_group": ("group",), "create_group": ("group",), "remove_from_group": (),
           "rename_version": ("name", "new_name"), "delete_version": ("name",),
           "delete_group": ("group",)}
# node_set: action -> (the Graph setter, the read_grade node key it changes)
NODE_ACTIONS = {"label": ("SetNodeLabel", "label"), "enable": ("SetNodeEnabled", "enabled"),
                "disable": ("SetNodeEnabled", "enabled"), "color": ("SetNodeColor", "color"),
                "cache": ("SetNodeCacheMode", "cache")}
# NodeColor in the 21.2 stub; an empty string clears the colour.
NODE_COLORS = ("Orange", "Apricot", "Yellow", "Lime", "Olive", "Green", "Teal", "Navy", "Blue",
               "Purple", "Violet", "Pink", "Tan", "Beige", "Brown", "Chocolate", "")
# auto_color: action -> the state _auto_color must then read
AUTO_COLOR = {"apply": "enabled", "enable": "enabled", "disable": "disabled", "clear": "none"}
# magic_mask: the modes of TimelineItem.CreateMagicMask
MASK_MODES = {"F": "forward", "B": "backward", "BI": "both ways"}
MASK_NOTE = ("the call's answer is the only evidence: no scripting call reads a mask's track back, "
             "so a person must look at the mask over the whole clip")


def _floats(v, n):
    parts = v.split() if isinstance(v, str) else list(v) if isinstance(v, (list, tuple)) else [v]
    if len(parts) != n:
        raise ValueError(v)
    return [float(p) for p in parts]


def cdl_norm(cdl):
    """{slope, offset, power, saturation} as floats from a CDL dict as Resolve gives or
    takes it (keys in any case, values as text, lists or numbers); None when unreadable."""
    if not isinstance(cdl, dict):
        return None
    c = {str(k).lower(): v for k, v in cdl.items()}
    try:
        out = {k: _floats(c[k], 3) for k in CDL_KEYS}
        out["saturation"] = _floats(c["saturation"], 1)[0]
    except (KeyError, TypeError, ValueError):
        return None
    return out


def cdl_payload(node, cdl):
    """The SetCDL map, every value as text (Resolve's README example)."""
    return {"NodeIndex": str(node),
            **{k.title(): " ".join(f"{x:g}" for x in cdl[k]) for k in CDL_KEYS},
            "Saturation": f"{cdl['saturation']:g}"}


def same_cdl(a, b):
    if not a or not b:
        return False
    return all(abs(x - y) <= TOLERANCE for k in CDL_KEYS for x, y in zip(a[k], b[k])) and \
        abs(a["saturation"] - b["saturation"]) <= TOLERANCE


def read_cdl(item, node):
    """The node's CDL (TimelineItem.GetCDL, new in Resolve 21.2), or None."""
    get = getattr(item, "GetCDL", None)
    try:
        return cdl_norm(get(node)) if get else None
    except Exception:
        return None


def _sig(item):
    """What a grade leak would change: the graph, version, group and each node's CDL."""
    g = grade.read_grade(item)
    if not g:
        return None
    return (g["fingerprint"], repr(g["version"]), g["color_group"],
            tuple(repr(read_cdl(item, n)) for n in range(1, g["num_nodes"] + 1)))


def _open(resolve, project_name, project_id, timeline, track, indexes, what):
    """pm, project, pin, tl, the track's items; refuses a track or index that is not there
    or an index given twice."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline)
    tracks = int(tl.GetTrackCount("video") or 0)
    if not 1 <= track <= tracks:
        raise Refused(f"'{tl.GetName()}' has {tracks} video track(s).")
    all_items = tl.GetItemListInTrack("video", track) or []
    if not indexes:
        raise Refused(f"no items: name at least one item for {what}")
    twice = sorted({n for n in indexes if indexes.count(n) > 1})
    if twice:
        raise Refused(f"item(s) {twice} given more than once; give each item once")
    bad = [n for n in indexes if not 1 <= n <= len(all_items)]
    if bad:
        raise Refused(f"no item(s) {bad} on V{track} ({len(all_items)} item(s)).")
    return pm, project, pin, tl, all_items


def _out(pin, tl, track, targets, unchanged, warnings, sha, dry_run, policy):
    return {"project": {"name": pin.name, "id": pin.unique_id},
            "timeline": {"name": tl.GetName(), "unique_id": tl.GetUniqueId(), "track": track,
                         "other_tracks": api.other_video_tracks(tl, track)},
            "targets": [{k: v for k, v in t.items() if k != "media_id"} for t in targets],
            "unchanged": [{k: v for k, v in t.items() if k != "media_id"} for t in unchanged],
            "results": [], "leaks": [], "warnings": warnings, "plan_sha": sha,
            "dry_run": dry_run, "exit_status": 0, "policy_warnings": policy}


def _recheck(resolve, project, tl, out, holds):
    """Before a real run on a timeline that is not current: the items the plan left out as already
    in the asked state are read again with it current, since a read elsewhere may be wrong (T69).
    holds(item, row) says whether one still is; a row with no index is the timeline's own. Refused
    when one is not."""
    if not out["unchanged"] or \
            api._timeline_key(project.GetCurrentTimeline())[0] == tl.GetUniqueId():
        return
    snap = api.UISnapshot(resolve, project)
    with snap, api.timeline_current(resolve, project, tl):
        items = tl.GetItemListInTrack("video", out["timeline"].get("track", 1)) or []
        lost = [f"#{r['index']} {r['name']}" if "index" in r else f"'{r['name']}'"
                for r in out["unchanged"]
                if r.get("index", 0) > len(items)
                or not holds(items[r["index"] - 1] if "index" in r else tl, r)]
    out["ui_restore_problems"] = snap.problems
    if lost:
        raise Refused(f"with '{tl.GetName()}' current {', '.join(lost)} no longer reads as in the "
                      "asked state, as the plan had it, so nothing was written; make the timeline "
                      "current and run the dry run again")


def _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy, one,
           sig=_sig, regroup=False, current=False):
    """Snapshot when policy says so, then call one(item, target) -> (ok, detail) per target
    under the UI snapshot, and fill results, leaks and exit_status. sig(item) is what a leak
    would change on a watched item (rpresolve.effects passes the effect lists). regroup is a
    write that moves the item between colour groups: the group graphs it reads differ by
    design, so the T67 check is left out. current is a write that needs `tl` to be the current
    timeline (T69): it is made current for the block, and the items are fetched again there."""
    if policy:
        snapshot.timeline(project, tl)
    tl_name, tl_id = tl.GetName(), tl.GetUniqueId()
    shared = _shared_items(project, tl_id, {t["media_id"] for t in targets if t["media_id"]})
    hit = {t["index"] for t in targets}
    rest = [(f"{tl_name} V{out['timeline']['track']} #{n}", it)
            for n, it in enumerate(all_items, 1) if n not in hit]
    watched = shared + rest
    before = [sig(it) for _, it in watched]
    snap = api.UISnapshot(resolve, project)
    with snap, (api.timeline_current(resolve, project, tl) if current
                else contextlib.nullcontext()):
        if current:
            planned = [(it.GetName(), it.GetStart()) for it in all_items]
            all_items = tl.GetItemListInTrack("video", out["timeline"]["track"]) or []
            if [(it.GetName(), it.GetStart()) for it in all_items] != planned:
                raise Refused(f"the items of '{tl_name}' changed since the plan; run the dry "
                              "run again")
        for t in targets:
            if check_cancel:
                check_cancel()
            pin.check(pm)
            item = all_items[t["index"] - 1]
            group_before = grade.group_fingerprints(item)
            ok, detail = one(item, t)
            moved = [] if regroup else grade.changed_graphs(item, group_before)
            if moved:  # the group's graph is shared by every clip in it (T67)
                ok, detail = False, (f"the colour group's {' and '.join(moved)} graph changed "
                                     f"(T67); {detail}")
            out["results"].append({"index": t["index"], "name": t["name"], "ok": ok,
                                   "detail": detail})
    out["leaks"] = [label for (label, it), b in zip(watched, before) if sig(it) != b]
    out["ui_restore_problems"] = out.get("ui_restore_problems", []) + snap.problems
    failed = any(not r["ok"] for r in out["results"]) or out["leaks"]
    out["exit_status"] = 1 if failed else 0
    return out


def _way_back(resolve, pm, project, tl, out, read):
    """Before a delete on the items of out["targets"]: duplicate `tl`, an ' [auto]' one too, and
    compare read(item) on the copy with the original, each read with its timeline current. Where
    the copy does not read the same, the project is exported as a .drp as well, which holds
    everything. Returns the sentence that says which of the two holds the deleted thing."""
    was = api._timeline_key(project.GetCurrentTimeline())
    record = snapshot.timeline(project, tl)
    _, copy = api.find_timeline(project, record["unique_id"])

    def held(which):
        with api.timeline_current(resolve, project, which):
            items = which.GetItemListInTrack("video", out["timeline"]["track"]) or []
            return [read(items[t["index"] - 1]) for t in out["targets"]]

    same = held(copy) == held(tl)
    if api._timeline_key(project.GetCurrentTimeline()) != was:
        raise snapshot.SnapshotFailed(f"'{was[1]}' could not be made current again after the "
                                      "snapshot; nothing was deleted")
    if same:
        return f"the timeline copy '{record['name']}' holds it"
    return (f"the timeline copy '{record['name']}' does not read as holding it, so the project was "
            f"exported too: {snapshot.project(pm, project)['path']}")


WAY_BACK = ("the real run duplicates the timeline first, also an [auto] one, and checks that the "
            "copy holds what is deleted; where it does not, the project is exported as a .drp too")


def cdl_apply(resolve, project_name, timeline, items, track=1, dry_run=False, project_id=None,
              check_cancel=None, expect_sha=None):
    """Set the ASC CDL (slope, offset and power as three numbers each, saturation as one) of
    one node of named items, from an explicit list of {index, node, slope, offset, power,
    saturation} (index the raw track position from 1, node from 1, default 1), and read each
    back with GetCDL. A value left out keeps the node's own, which needs GetCDL. Refused: an
    item with no node graph, a node past the graph's count, a grade version that is remote
    (shared with every timeline using the clip), an entry with nothing to set. An entry the
    node already carries writes nothing; a node whose CDL is not neutral is replaced with a
    warning, and its old values stay in the result."""
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            [e["index"] for e in items], "the CDL")
    policy = snapshot.not_auto(tl.GetName(), "the CDL")
    targets, unchanged, warnings = [], [], []
    for e in sorted(items, key=lambda e: e["index"]):
        n, node = e["index"], int(e.get("node") or 1)
        it = all_items[n - 1]
        given = {k: e[k] for k in (*CDL_KEYS, "saturation") if e.get(k) is not None}
        if not given:
            raise Refused(f"item {n}: nothing to set (give slope, offset, power or saturation)")
        g = grade.read_grade(it)
        if not g:
            raise Refused(f"item {n}: it has no node graph")
        if node > g["num_nodes"]:
            raise Refused(f"item {n} has {g['num_nodes']} node(s); the API cannot add node "
                          f"{node} (NodeIndex is from 1)")
        if (g.get("version") or {}).get("type") == "remote":
            raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                          "using the clip")
        now = read_cdl(it, node)
        if now is None and len(given) < 4:
            raise Refused(f"item {n}: give slope, offset, power and saturation; this build "
                          "cannot read the node's CDL to keep the rest")
        want = {k: [float(x) for x in given[k]] if k in CDL_KEYS else float(given[k])
                for k in given}
        want = {**(now or IDENTITY), **want}
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it), "node": node,
               "cdl": want, "current": now}
        if same_cdl(now, want):
            row["why"] = "the node already carries this CDL"
            unchanged.append(row)
            continue
        if now is not None and not same_cdl(now, IDENTITY):
            warnings.append(f"#{n} {row['name']}: node {node}'s CDL is not neutral and is "
                            "replaced (current keeps it)")
        targets.append(row)
    sha = plan_sha("cdl_apply", pin.unique_id, tl.GetUniqueId(), track,
                   [(t["index"], t["name"], t["node"], t["cdl"], t["current"]) for t in targets])
    out = _out(pin, tl, track, targets, unchanged, warnings, sha, dry_run, policy)
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the CDL plan changed since the dry run; run the dry run again")

    def one(it, t):
        if not it.SetCDL(cdl_payload(t["node"], t["cdl"])):
            return False, "SetCDL returned False (a still or generator item takes no CDL)"
        back = read_cdl(it, t["node"])
        if back is None:
            return False, "SetCDL returned True but GetCDL could not read the node back"
        return same_cdl(back, t["cdl"]), {"read_back": back}

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel,
                  policy, one)


def copy_grade(resolve, project_name, timeline, source, targets, track=1, overwrite=False,
               dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """Copy the grade of item `source` onto items `targets` of the same video track
    (TimelineItem.CopyGrades: the current node stack layer, replacing the targets' graph),
    and read each target back against the source: the graph and every node's CDL. Refused:
    a source in the targets, a source with no node graph, a target whose grade version is
    remote, a target whose graph is not default unless overwrite is true."""
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            [source, *targets], "copy_grade")
    policy = snapshot.not_auto(tl.GetName(), "the copied grade")
    src = all_items[source - 1]
    sg = grade.read_grade(src)
    if not sg:
        raise Refused(f"source item {source} has no node graph")
    rows, warnings = [], []
    for n in sorted(targets):
        it = all_items[n - 1]
        g = grade.read_grade(it)
        if not g:
            raise Refused(f"item {n}: it has no node graph")
        if (g.get("version") or {}).get("type") == "remote":
            raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                          "using the clip")
        if not grade.is_default_graph(g["fingerprint"]):
            if not overwrite:
                raise Refused(f"item {n}: its graph is not default ({g['num_nodes']} node(s)); "
                              "pass overwrite true to replace it")
            warnings.append(f"#{n} {it.GetName()}: its graph ({g['num_nodes']} node(s)) is "
                            "replaced")
        rows.append({"index": n, "name": it.GetName(), "media_id": _media_id(it),
                     "fingerprint": g["fingerprint"]})
    want = _sig(src)
    sha = plan_sha("copy_grade", pin.unique_id, tl.GetUniqueId(), track, source, want,
                   [(t["index"], t["name"], t["fingerprint"]) for t in rows], overwrite)
    out = _out(pin, tl, track, [{k: v for k, v in t.items() if k != "fingerprint"}
                                for t in rows], [], warnings, sha, dry_run, policy)
    out["source"] = {"index": source, "name": src.GetName(), "num_nodes": sg["num_nodes"]}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the copy plan changed since the dry run; run the dry run again")
    if policy:
        snapshot.timeline(project, tl)
    policy = []  # the snapshot is taken; _write must not take another
    items = [all_items[t["index"] - 1] for t in rows]
    copied = []

    def one(it, t):
        if not copied:
            pin.check(pm)
            copied.append(bool(src.CopyGrades(items)))
        if not copied[0]:
            return False, "CopyGrades returned False"
        g, sg_now = grade.read_grade(it), grade.read_grade(src)
        if not g or g["fingerprint"] != sg_now["fingerprint"]:
            return False, "the target's graph does not read back as the source's"
        bad = [n for n in range(1, sg_now["num_nodes"] + 1)
               if read_cdl(src, n) is not None and not same_cdl(read_cdl(it, n),
                                                                 read_cdl(src, n))]
        return (not bad), (f"node(s) {bad} read a different CDL" if bad else "read back")

    return _write(resolve, project, pm, pin, tl, all_items, rows, out, check_cancel, policy,
                  one)


def _groups(project):
    return {g.GetName(): g for g in (project.GetColorGroupsList() or [])}


def _create_group(resolve, project_name, project_id, group, dry_run, expect_sha):
    """color_versions' create_group: a new, empty colour group in the project, read back
    from Project.GetColorGroupsList. That list decides exit_status; whether AddColorGroup
    answered with a group is `returned`. It changes no timeline, so nothing is snapshotted."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    have = sorted(_groups(project))
    if group in have:
        raise Refused(f"the project already has a colour group '{group}'")
    sha = plan_sha("color_versions", pin.unique_id, "create_group", group, have)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": "create_group",
           "group": group, "groups": have, "plan_sha": sha, "dry_run": dry_run,
           "exit_status": 0, "ui_restore_problems": []}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    snap = api.UISnapshot(resolve, project)
    with snap:
        pin.check(pm)
        out["returned"] = bool(project.AddColorGroup(group))
    out["groups"] = sorted(_groups(project))
    out["exit_status"] = 0 if group in out["groups"] else 1
    out["ui_restore_problems"] = snap.problems
    return out


def _delete_group(project, group):
    """The one place a colour group is deleted: the ColorGroup handle `group`."""
    return project.DeleteColorGroup(group)


def _delete_version(item, name):
    """The one place a grade version is deleted: the item's local version `name`."""
    return item.DeleteVersionByName(name, 0)


def _grouped(project):
    """{unique id: (place, timeline name, item, its group's name or None)} of every video item of
    every timeline."""
    out = {}
    for i in range(1, int(project.GetTimelineCount() or 0) + 1):
        tl = project.GetTimelineByIndex(i)
        for t in range(1, int(tl.GetTrackCount("video") or 0) + 1):
            for n, it in enumerate(tl.GetItemListInTrack("video", t) or [], 1):
                g = it.GetColorGroup()
                out[it.GetUniqueId()] = (f"{tl.GetName()} V{t} #{n}", tl.GetName(), it,
                                         g.GetName() if g else None)
    return out


def _group_graphs(project):
    """[(name, pre-clip fingerprint, post-clip fingerprint)] of the project's colour groups; a
    fingerprint is None where the graph was not read."""
    out = []
    for g in project.GetColorGroupsList() or []:
        graphs = [api._safe_call(g, call) for call in ("GetPreClipNodeGraph",
                                                       "GetPostClipNodeGraph")]
        out.append((g.GetName(), *(x and grade.graph_fingerprint(x) for x in graphs)))
    return sorted(out, key=lambda r: r[0])


def _own_grade(item):
    """_sig without the group's name, which a deleted group takes with it by design."""
    sig = _sig(item)
    return sig and (sig[0], sig[1], sig[3])


def _group_delete(resolve, project_name, project_id, group, dry_run, check_cancel, expect_sha):
    """color_versions' delete_group: delete the project's colour group `group`. The plan counts
    the clips it ungroups per timeline and the nodes of the two shared grades that go with it. The
    project is exported as a .drp first. Read back: the group is off the list and every other one
    is on it with its graphs as before, no former member is in a group, every other item is in the
    group it was in, and the former members' own grades read as before."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    graphs = _group_graphs(project)
    mine = [r for r in graphs if r[0] == group]
    if len(mine) != 1:
        raise Refused(f"the project has {len(mine) or 'no'} colour group(s) '{group}' (it has: "
                      f"{', '.join(r[0] for r in graphs) or 'none'})")
    before = _grouped(project)
    members = {u: r for u, r in before.items() if r[3] == group}
    counts = {}
    for _, tl_name, _, _ in members.values():
        counts[tl_name] = counts.get(tl_name, 0) + 1
    nodes = dict(zip(("pre_clip_nodes", "post_clip_nodes"),
                     (None if fp is None else len(fp) for fp in mine[0][1:])))
    own = {u: _own_grade(r[2]) for u, r in members.items()}
    dark = {"clips": sum(g is None for g in own.values()),
            "groups": sum(None in r[1:] for r in graphs if r[0] != group)}
    unread = [f"the grades of {dark['clips']} of its clip(s) and of {dark['groups']} other "
              "group(s) do not read, so a change there would not be seen"] if any(
                  dark.values()) else []
    sha = plan_sha("color_versions", pin.unique_id, "delete_group", group, graphs,
                   counts, own)
    theirs = sorted(n for n in counts if not n.endswith(snapshot.AUTO))
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": "delete_group",
           "group": group, "groups": [r[0] for r in graphs], "clips": len(members),
           "clips_by_timeline": counts, **nodes, "grades_not_read": dark,
           "results": [], "leaks": [],
           "warnings": ["the group's pre-clip and post-clip grades are deleted with it and its "
                        "clips keep only their own; photos of the Photo page in the group are not "
                        "counted. The real run exports the project as a .drp first, the way back",
                        *unread],
           "policy_warnings": [
               "clips on timelines that are not [auto] lose the group's grade: "
               f"{', '.join(repr(n) for n in theirs[:5])}"
               + (f" and {len(theirs) - 5} more" if len(theirs) > 5 else "")] if theirs else [],
           "plan_sha": sha, "dry_run": dry_run, "exit_status": 0, "ui_restore_problems": []}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the groups, their clips or a grade "
                      "differ); run the dry run again")
    snapshot.project(pm, project)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        try:
            said = _delete_group(project, _groups(project)[group])
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
    out["ui_restore_problems"] = snap.problems
    try:
        left, after = _group_graphs(project), _grouped(project)
    except Exception as e:  # the delete has been called: say so instead of raising
        out["results"] = [{"name": group, "ok": False, "detail": {
            "returned": said, "unread": f"the groups could not be read back "
                                        f"({type(e).__name__}: {e}); look in Resolve"}}]
        out["exit_status"] = 1
        return out
    out["groups"] = [r[0] for r in left]
    still = [r[0] for u, r in after.items() if u in members and r[3] is not None]
    gone = group not in out["groups"]
    out["leaks"] = (
        [f"colour group '{r[0]}'" for r in graphs if r[0] != group and r not in left]
        + [r[0] for u, r in before.items() if u not in members
           and (u not in after or after[u][3] != r[3])]
        + [f"{members[u][0]} (its own grade)" for u, was in own.items()
           if u not in after or _own_grade(after[u][2]) != was])
    out["results"] = [{"name": group, "ok": gone and not still,
                       "detail": {"listed": not gone, "still_grouped": still, "returned": said}}]
    failed = not gone or still or out["leaks"] or snap.problems
    out["exit_status"] = 1 if failed else 0
    return out


def _versions(item):
    """(the local version names, the remote ones), each sorted."""
    return tuple(sorted(item.GetVersionNameList(kind) or []) for kind in (0, 1))


def _may_be_current(cur, name):
    """Whether the local version `name` is the current version `cur` (grade.item_version), or
    could be, since `cur` was not read in full."""
    return not cur.get("name") or (cur["name"] == name and cur.get("type") != "remote")


def _version_delete(it, t, name):
    """(ok, detail) of deleting the local version `name` of one item: the names left are the
    others, and the current version, its grade and the remote versions read as before."""
    local, remote = _versions(it)
    now = grade.item_version(it) or {}
    if (local, now.get("name")) != (t["versions"], t["current"]) or _may_be_current(now, name):
        return False, {"read_back": local, "returned": None, "not_written":
                       "the item's versions read differently from the plan, so nothing was "
                       "deleted; run the dry run again"}
    before = _sig(it)
    try:
        said = _delete_version(it, name)
    except Exception as e:
        said = f"{type(e).__name__}: {e}"
    left, remote_left = _versions(it)
    same = (_sig(it), remote_left) == (before, remote)
    return left == [v for v in local if v != name] and same, {
        "read_back": left, "returned": said, "rest_unchanged": same}


def color_versions(resolve, project_name, timeline, action, items, track=1, name=None,
                   take=None, group=None, new_name=None, dry_run=False, project_id=None,
                   check_cancel=None, expect_sha=None):
    """One of: add_version (a new local grade version `name` on each item), load_version (make the
    item's local version `name` current), rename_version (the item's local version `name` becomes
    `new_name`), select_take (take `take`, from 1, of a take selector), assign_group (put the item
    in the project's existing colour group `group`), remove_from_group (take the item out of its
    colour group), create_group (a new, empty colour group `group` in the project; it takes no
    timeline and no items), delete_version (the item's local version `name`; the timeline is made
    current), delete_group (_group_delete; no timeline and no items). Each is read back. Refused: a
    missing name, new_name, take or group; a version the item does not have; a new_name the item
    already has; an item that is not a take selector or a take past its count; a group the project
    does not have, or for create_group one it has; for delete_version the item's current version,
    its last one, or a current one that is not read. Versions are local only: a remote one is
    shared with every timeline using the clip. An item already in the asked state writes
    nothing."""
    if action not in ACTIONS:
        raise Refused(f"action must be one of {', '.join(ACTIONS)}")
    given = {"name": name, "take": take, "group": group, "new_name": new_name}
    missing = [k for k in ACTIONS[action] if given[k] in (None, "")]
    if missing:
        raise Refused(f"{action} needs {' and '.join(missing)}")
    if action == "create_group":
        if items:
            raise Refused("create_group takes no items; assign_group puts items in the group")
        return _create_group(resolve, project_name, project_id, group, dry_run, expect_sha)
    if action == "delete_group":
        if items or timeline:
            raise Refused("delete_group takes no timeline and no items: it deletes the group for "
                          "the whole project; remove_from_group takes single items out")
        return _group_delete(resolve, project_name, project_id, group, dry_run, check_cancel,
                             expect_sha)
    if not timeline:
        raise Refused(f"{action} needs timeline")
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            list(items or []), action)
    policy = snapshot.not_auto(tl.GetName(), f"{action.replace('_', ' ')}")
    groups = _groups(project) if action == "assign_group" else {}
    if action == "assign_group" and group not in groups:
        raise Refused(f"the project has no colour group '{group}' (it has: "
                      f"{', '.join(sorted(groups)) or 'none'}); make it with create_group first")
    in_group = group if action == "assign_group" else None  # the group each item ends in
    targets, unchanged = [], []
    for n in sorted(items):
        it = all_items[n - 1]
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it)}
        if action in ("add_version", "load_version", "rename_version", "delete_version"):
            have = list(it.GetVersionNameList(0) or [])
            cur = grade.item_version(it) or {}
            row["current"] = cur.get("name")
            if action == "add_version":
                done = name in have
            elif action == "rename_version" and name not in have and new_name in have:
                done = True
            elif name not in have:
                raise Refused(f"item {n} has no local version '{name}' (it has: "
                              f"{', '.join(have) or 'none'})")
            elif action == "delete_version":
                row["versions"] = _versions(it)[0]
                if _may_be_current(cur, name):
                    raise Refused(f"item {n}: '{name}' is its current version, or which one is "
                                  "could not be read; load another version first")
                if len(have) < 2 or have.count(name) != 1:
                    raise Refused(f"item {n}: '{name}' is its only local version, or two have the "
                                  "name")
                done = False
            elif action == "rename_version":
                if new_name in have:
                    raise Refused(f"item {n} already has a local version '{new_name}'")
                done = False
            else:
                done = cur.get("name") == name and cur.get("type") == "local"
        elif action == "select_take":
            count = int(it.GetTakesCount() or 0)
            if not count:
                raise Refused(f"item {n} is not a take selector")
            if not 1 <= take <= count:
                raise Refused(f"item {n} has {count} take(s); take is from 1")
            row["current"] = it.GetSelectedTakeIndex()
            done = row["current"] == take
        else:
            g = it.GetColorGroup()
            row["current"] = g.GetName() if g else None
            done = row["current"] == in_group
        (unchanged if done else targets).append(row)
    sha = plan_sha("color_versions", pin.unique_id, tl.GetUniqueId(), track, action,
                   [given[k] for k in ACTIONS[action]],
                   [(t["index"], t["name"], t["current"], t.get("versions")) for t in targets])
    deletes = action == "delete_version"
    out = _out(pin, tl, track, targets, unchanged,
               [f"the grade in version '{name}' is deleted with it; {WAY_BACK}"] if deletes else [],
               sha, dry_run, policy)
    out["action"] = action
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")

    if deletes:
        out["way_back"] = _way_back(resolve, pm, project, tl, out, _versions)
        return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, [],
                      lambda it, t: _version_delete(it, t, name),
                      sig=lambda it: (_sig(it), _versions(it)), current=True)

    def one(it, t):
        if action == "add_version":
            ok = it.AddVersion(name, 0) and name in (it.GetVersionNameList(0) or [])
            return bool(ok), "added and listed" if ok else "AddVersion did not list the version"
        if action == "load_version":
            ok = it.LoadVersionByName(name, 0)
            now = grade.item_version(it) or {}
            return bool(ok) and now.get("name") == name, {"read_back": now}
        if action == "rename_version":
            ok = it.RenameVersionByName(name, new_name, 0)
            now = list(it.GetVersionNameList(0) or [])
            return bool(ok) and new_name in now and name not in now, {"read_back": now}
        if action == "select_take":
            ok = it.SelectTakeByIndex(take)
            now = it.GetSelectedTakeIndex()
            return bool(ok) and now == take, {"read_back": now}
        ok = (it.AssignToColorGroup(groups[group]) if action == "assign_group"
              else it.RemoveFromColorGroup())
        g = it.GetColorGroup()
        now = g.GetName() if g else None
        return bool(ok) and now == in_group, {"read_back": now}

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy,
                  one, regroup=action in ("assign_group", "remove_from_group"))


def _node_sig(item):
    """_sig plus each node's colour and cache mode, which the fingerprint leaves out."""
    graph = item.GetNodeGraph()
    return _sig(item), graph and [grade.node_state(graph, i)
                                  for i in range(1, int(graph.GetNumNodes() or 0) + 1)]


def _node(it, n, node, node_label):
    """(the grade read of item n, the index of the node named by `node`, from 1, or by its
    label `node_label`). Refused: no node graph, a remote grade version, an index past the
    graph's count, a label that matches no node or more than one."""
    g = grade.read_grade(it)
    if not g:
        raise Refused(f"item {n}: it has no node graph")
    if (g.get("version") or {}).get("type") == "remote":
        raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                      "using the clip")
    if node_label is None:
        if not 1 <= node <= g["num_nodes"]:
            raise Refused(f"item {n} has {g['num_nodes']} node(s); the API cannot add node "
                          f"{node} (node is from 1)")
        return g, node
    hits = [x["index"] for x in g["nodes"] if x["label"] == node_label]
    if len(hits) != 1:
        raise Refused(f"item {n}: {len(hits)} of its {g['num_nodes']} node(s) are "
                      f"labelled '{node_label}'; " + ("name one by node" if hits else
                                                      "timeline_items lists the labels"))
    return g, hits[0]


def _node_write(it, setter, node, value, key, want):
    """Call the Graph setter on one node and read `key` back from a fresh graph:
    (ok, detail). The read decides ok, also when the setter answers nothing or raises (T70);
    what the setter answered is in the detail as `returned`. node_set
    uses it, and so does export_frame's compare (framewrite)."""
    graph = it.GetNodeGraph()
    if not graph:
        return False, "the item has no node graph"
    try:
        said = getattr(graph, setter)(node, value)
    except Exception as e:
        said = f"{type(e).__name__}: {e}"
    back = grade.read_grade(it) or {"nodes": []}
    got = [x[key] for x in back["nodes"] if x["index"] == node]
    return got == [want], {"read_back": got[0] if got else None, "returned": said}


def node_set(resolve, project_name, timeline, action, items, track=1, node=None,
             node_label=None, label=None, color=None, cache=None, dry_run=False,
             project_id=None, check_cancel=None, expect_sha=None):
    """One of, on one existing node of each named item of one video track: label (the node's
    label becomes `label`, Graph.SetNodeLabel), enable or disable (SetNodeEnabled), color
    (SetNodeColor to `color`, a NODE_COLORS name, '' for none), cache (SetNodeCacheMode to
    `cache`: auto, off or on). The node is `node` (from 1) or the one node labelled
    `node_label` on each item. Each write is read back from a fresh graph, and that read
    decides ok (the setter's answer is `returned` in the detail). Refused: both or
    neither of node and node_label, a value the action does not take or lacks, an item with
    no node graph, a node past the graph's count (the API creates no node), a label that
    matches no node or more than one, a remote grade version. An item whose node is already
    in the asked state writes nothing."""
    if action not in NODE_ACTIONS:
        raise Refused(f"action must be one of {', '.join(NODE_ACTIONS)}")
    setter, key = NODE_ACTIONS[action]
    if (node is None) == (node_label is None):
        raise Refused("name the node by node (from 1) or by node_label, one of the two")
    values = {"label": label, "color": color, "cache": cache}
    takes = action if action in values else None
    if (takes and values[takes] is None) or any(v is not None for k, v in values.items()
                                                if k != takes):
        raise Refused(f"{action} takes " + (f"{takes} and no other value" if takes
                                            else "no label, color or cache"))
    want = values[takes] if takes else action == "enable"
    if action == "color" and want not in NODE_COLORS:
        raise Refused(f"color must be one of {', '.join(NODE_COLORS[:-1])}, or '' for none")
    modes = {v: k for k, v in grade.CACHE_MODES.items()}
    if action == "cache" and want not in modes:
        raise Refused(f"cache must be one of {', '.join(modes)}")
    value = modes[want] if action == "cache" else want
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            list(items), f"node {action}")
    policy = snapshot.not_auto(tl.GetName(), "the node change")
    targets, unchanged = [], []
    for n in sorted(items):
        it = all_items[n - 1]
        g, i = _node(it, n, node, node_label)
        now = g["nodes"][i - 1]
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it), "node": i,
               "node_label": now["label"], "current": now[key]}
        if now[key] == want:
            unchanged.append({**row, "why": f"node {i} is already in this state"})
        else:
            targets.append(row)
    sha = plan_sha("node_set", pin.unique_id, tl.GetUniqueId(), track, action, want,
                   [(t["index"], t["name"], t["node"], t["current"]) for t in targets])
    out = _out(pin, tl, track, targets, unchanged, [], sha, dry_run, policy)
    out["action"] = action
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy,
                  lambda it, t: _node_write(it, setter, t["node"], value, key, want),
                  sig=_node_sig)


def _auto_color(item):
    """'enabled' or 'disabled' as TimelineItem.GetAutoColorEnabled answers True or False,
    'none' for the None it answers when the item has no auto colour, and 'unread' when the
    build lacks the call, it raised, it answered something else, or the item answers nothing
    at all any more (a lost Resolve gives None to every call)."""
    get = getattr(item, "GetAutoColorEnabled", None)
    try:
        got = get() if get else "missing"
    except Exception:
        got = "failed"
    if got is None and api._safe_call(item, "GetUniqueId"):
        return "none"
    return {True: "enabled", False: "disabled"}[got] if isinstance(got, bool) else "unread"


def _frame_rule(tl, item):
    """The frame ApplyAutoColor analyses for `item` by the stub's rule: the playhead's when
    the item is the timeline's current one, else the item's first."""
    cur = api._safe_call(tl, "GetCurrentVideoItem")
    if not cur:
        return "unknown: GetCurrentVideoItem answered no item"
    if api._safe_call(cur, "GetUniqueId") == item.GetUniqueId():
        return f"the playhead's, {api._safe_call(tl, 'GetCurrentTimecode')}"
    return "the first of the item"


def auto_color(resolve, project_name, timeline, action, items, track=1, dry_run=False,
               project_id=None, check_cancel=None, expect_sha=None):
    """One of, on named items of one video track: apply (TimelineItem.ApplyAutoColor, which
    analyses one frame and replaces an auto colour the item has), enable or disable
    (SetAutoColorEnabled on the auto colour the item has), clear (ClearAutoColor). Each is
    read back with GetAutoColorEnabled, and that read decides ok; the call's own answer is
    `returned` in the detail. A replaced auto colour that was enabled reads the same before
    and after, so there the call must answer True as well. The timeline is made current for
    the write, so that the stub's frame rule is known: the item under the playhead is
    analysed at the playhead frame, every other at its first (`analysed_frame` in the
    detail); the playhead is part of apply's plan. Refused: an item with no node graph, a
    remote grade version, a state that cannot be read, enable or disable on an item with no
    auto colour. An item already in the asked state writes nothing, but for apply."""
    if action not in AUTO_COLOR:
        raise Refused(f"action must be one of {', '.join(AUTO_COLOR)}")
    want = AUTO_COLOR[action]
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            list(items), f"auto colour {action}")
    policy = snapshot.not_auto(tl.GetName(), "the auto colour change")
    targets, unchanged, warnings = [], [], []
    for n in sorted(items):
        it = all_items[n - 1]
        g = grade.read_grade(it)
        if not g:
            raise Refused(f"item {n}: it has no node graph")
        if (g.get("version") or {}).get("type") == "remote":
            raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                          "using the clip")
        now = _auto_color(it)
        if now == "unread":
            raise Refused(f"item {n}: this build does not read its auto colour "
                          "(GetAutoColorEnabled is missing or failed), so no change to it can "
                          "be planned or read back")
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it), "current": now}
        if action in ("enable", "disable") and now == "none":
            raise Refused(f"item {n} has no auto colour to {action}; apply makes one")
        if action != "apply" and now == want:
            unchanged.append({**row, "why": "it has no auto colour" if want == "none"
                              else f"its auto colour is already {want}"})
            continue
        if action == "apply" and now != "none":
            warnings.append(f"#{n} {row['name']}: it already has auto colour ({now}), which "
                            "apply replaces")
        targets.append(row)
    playhead = api._safe_call(tl, "GetCurrentTimecode") if action == "apply" else None
    sha = plan_sha("auto_color", pin.unique_id, tl.GetUniqueId(), track, action, playhead,
                   [(t["index"], t["name"], t["current"]) for t in targets])
    out = _out(pin, tl, track, targets, unchanged, warnings, sha, dry_run, policy)
    out["action"] = action
    if action == "apply":
        out["playhead"] = playhead
    if not dry_run:
        _recheck(resolve, project, tl, out, lambda it, r: _auto_color(it) == want)
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")

    def one(it, t):
        now = _auto_color(it)
        if now != t["current"]:
            return False, {"read_back": now, "returned": None, "not_written":
                           f"with '{tl.GetName()}' current the item's auto colour reads "
                           f"{now}, and the plan read {t['current']}, so nothing was changed; "
                           "make the timeline current and run the dry run again"}
        frame = {"analysed_frame": _frame_rule(tl, it)} if action == "apply" else {}
        try:
            said = (it.ApplyAutoColor() if action == "apply" else
                    it.ClearAutoColor() if action == "clear" else
                    it.SetAutoColorEnabled(action == "enable"))
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        back = _auto_color(it)
        ok = back == want
        if ok and now == want and said is not True:  # a replaced one: the read cannot tell
            ok = False
            frame["unsure"] = ("the item had an enabled auto colour before too, and the call "
                               "did not answer True, so whether it was replaced is unknown")
        return ok, {"read_back": back, "returned": said, **frame}

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy,
                  one, sig=lambda it: (_node_sig(it), _auto_color(it)), current=True)


def _on_page(resolve, *pages):
    """Whether one of `pages` is the open page, the first of them opened when none is. For use
    inside a UISnapshot, which puts the page back."""
    if api._safe_call(resolve, "GetCurrentPage") in pages:
        return True
    api._safe_call(resolve, "OpenPage", pages[0])
    return api._safe_call(resolve, "GetCurrentPage") == pages[0]


def magic_mask(resolve, project_name, timeline, action, items, track=1, mode=None,
               dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """One of, on named items of one video track: track (TimelineItem.CreateMagicMask in `mode`,
    a MASK_MODES key) or regenerate (RegenerateMagicMask). Neither draws: a person draws the
    mask on screen first, and without a stroke CreateMagicMask answered False (T21).

    Nothing is read back, since no call reads a mask's track. `ok` is that the call answered
    True, `verified` is false and `note` says who must look. `mask_nodes` are the nodes whose
    tools list a Magic Mask. That shows the node has the tool; an empty mask is listed too
    (T19), so it says nothing of a stroke or a track, and an item that lists none is warned.
    The real run makes the timeline current and opens the Color page, neither of them known to
    be needed. The timeline's playhead is part of the plan, since whether a track starts from
    it is not known. Refused: a mode the action does not take or lacks, an item with no node
    graph, a remote grade version."""
    if action not in ("track", "regenerate"):
        raise Refused("action must be track or regenerate")
    if mode not in (MASK_MODES if action == "track" else (None,)):
        raise Refused(f"track needs mode, one of {', '.join(MASK_MODES)}; regenerate takes none")
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            list(items), f"magic mask {action}")
    policy = snapshot.not_auto(tl.GetName(), "the tracked mask")
    targets, warnings = [], []
    for n in sorted(items):
        it = all_items[n - 1]
        g = grade.read_grade(it)
        if not g:
            raise Refused(f"item {n}: it has no node graph")
        if (g.get("version") or {}).get("type") == "remote":
            raise Refused(f"item {n}: its grade version is remote, shared with every timeline "
                          "using the clip")
        nodes = [x["index"] for x in g["nodes"]
                 if any("magic mask" in str(t).lower() for t in x["tools"] or [])]
        if not nodes:
            warnings.append(f"#{n} {it.GetName()}: no node of its graph lists a Magic Mask, and "
                            "CreateMagicMask answers False where nobody has drawn one (T21); a "
                            "person draws the stroke on the Color page first")
        targets.append({"index": n, "name": it.GetName(), "media_id": _media_id(it),
                        "mask_nodes": nodes, "fingerprint": g["fingerprint"]})
    playhead = api._safe_call(tl, "GetCurrentTimecode")
    sha = plan_sha("magic_mask", pin.unique_id, tl.GetUniqueId(), track, action, mode, playhead,
                   [(t["index"], t["name"], t["mask_nodes"], t["fingerprint"]) for t in targets])
    out = _out(pin, tl, track, [{k: v for k, v in t.items() if k != "fingerprint"}
                                for t in targets], [], warnings, sha, dry_run, policy)
    out.update(action=action, mode=mode, playhead=playhead, verified=False, note=MASK_NOTE)
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")

    def one(it, t):
        if not _on_page(resolve, "color"):
            return False, {"returned": None, "not_called": "the Color page could not be opened"}
        try:
            said = it.CreateMagicMask(mode) if action == "track" else it.RegenerateMagicMask()
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        return said is True, {"returned": said, "mask_nodes": t["mask_nodes"]}

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy,
                  one, current=True)
