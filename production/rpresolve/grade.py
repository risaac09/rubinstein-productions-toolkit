"""
rpresolve.grade: put grades on timeline items and read them back through
the item's node Graph (Resolve 21). Stdlib only.

A .drx replaces the item's whole node graph, and the scripting API cannot
create nodes, so a LUT can only go on a node that already exists. Every
apply reads the graph back: setters return True even when a modal dialog
swallowed the write.
"""

import os


def _path_under(path, root, follow_links=True):
    """True if `path` sits inside directory `root`. Both are realpath'd by
    default; with follow_links=False only abspath'd, so a symlink placed
    inside `root` still counts as inside it."""
    norm = os.path.realpath if follow_links else os.path.abspath
    path, root = norm(path), norm(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def lut_paths_match(requested, reported, lut_roots=()):
    """Decide whether Graph.GetLUT's `reported` value names the LUT that
    was requested. Resolve may report the absolute path or a path relative
    to one of its LUT folders, so accept any of:
      - both paths equal after os.path.realpath
      - `reported` equals `requested` made relative to a LUT root
      - `reported` is relative and matches the trailing path components of
        `requested`, only when `requested` sits under none of `lut_roots`
        (a LUT root this function was not told about)
    """
    if not reported:
        return False
    req_real = os.path.realpath(requested)
    rep_norm = os.path.normpath(str(reported).replace("\\", "/"))
    if os.path.isabs(rep_norm):
        return os.path.realpath(rep_norm) == req_real

    rep_norm = rep_norm.lstrip("/")
    known_root = False
    req_abs = os.path.abspath(requested)
    for root in lut_roots or ():
        # A symlink inside the root is scanned under its in-root path, so
        # try the unresolved path as well as the realpath.
        for req, norm in ((req_abs, os.path.abspath), (req_real, os.path.realpath)):
            if _path_under(req, root, follow_links=(norm is os.path.realpath)):
                known_root = True
                if os.path.relpath(req, norm(root)) == rep_norm:
                    return True
    if known_root:
        # Under a known root the exact root-relative path is the only
        # match; a shorter tail could name a same-named LUT elsewhere.
        return False
    req_parts = req_real.split(os.sep)
    rep_parts = rep_norm.split("/")
    return len(rep_parts) <= len(req_parts) and req_parts[-len(rep_parts):] == rep_parts


def apply_lut_to_item(item, node_index, lut_path, lut_roots=()):
    """Set a LUT on one node of one timeline item through its Graph and
    read it back. Returns (ok, detail)."""
    graph = item.GetNodeGraph()
    if not graph:
        return (False, "no node graph (is this a video clip?)")
    num_nodes = graph.GetNumNodes() or 0
    if node_index > num_nodes:
        return (False, f"only has {num_nodes} node(s); the scripting API cannot create node {node_index}. "
                       "Add the node in the Color page first, then re-run.")
    before, group_before = graph_fingerprint(graph), group_fingerprints(item)
    if not graph.SetLUT(node_index, lut_path):
        return (False, "SetLUT returned False (is the LUT in a folder Resolve has scanned?)")
    moved = changed_graphs(item, group_before)
    if moved:
        return (False, _landed_elsewhere(moved, graph_fingerprint(graph) != before))
    reported = graph.GetLUT(node_index)
    if not lut_paths_match(lut_path, reported, lut_roots):
        return (False, f"read back LUT {reported!r} on node {node_index}, not the requested file")
    return (True, f"node {node_index} LUT = {reported}" + _graphs_note(group_before))


def graph_fingerprint(graph):
    """What the scripting API can read of a node graph: per node its label,
    LUT, tool list (where the build has GetToolsInNode) and enabled state
    (where it has GetNodeEnabled, 21.2; None before). Used to tell
    an applied grade from a no-op, since a .drx stores its node graph in an
    opaque binary blob that cannot be compared against directly."""
    count = int(graph.GetNumNodes() or 0)
    tools = getattr(graph, "GetToolsInNode", None)
    enabled = getattr(graph, "GetNodeEnabled", None)
    nodes = []
    for i in range(1, count + 1):
        node_tools = tools(i) if tools else None
        on = enabled(i) if enabled else None
        nodes.append((graph.GetNodeLabel(i) or "", graph.GetLUT(i) or "",
                      tuple(node_tools) if isinstance(node_tools, (list, tuple)) else node_tools,
                      on if isinstance(on, bool) else None))
    return tuple(nodes)


def apply_drx_to_item(item, drx_path, grade_mode):
    """Apply a .drx grade to one timeline item through its Graph, then read
    back a fresh Graph (the grade replaces the old one). The setter returns
    True even when a modal dialog swallows the write, so a graph that reads
    back identical to before the call counts as not applied. Returns
    (ok, detail)."""
    graph = item.GetNodeGraph()
    if not graph:
        return (False, "no node graph (is this a video clip?)")
    before, group_before = graph_fingerprint(graph), group_fingerprints(item)
    if not graph.ApplyGradeFromDRX(drx_path, grade_mode):
        return (False, "ApplyGradeFromDRX returned False")
    after_graph = item.GetNodeGraph() or graph
    after = graph_fingerprint(after_graph)
    moved = changed_graphs(item, group_before)
    if moved:
        return (False, _landed_elsewhere(moved, after != before))
    if not after:
        return (False, "grade reported applied but the node graph reads back empty")
    if after == before:
        return (False, f"node graph unchanged after apply ({len(after)} node(s), same labels/LUTs); "
                       "a modal dialog may have swallowed the write, or the clip already carried "
                       "this grade. Check it in the Color page.")
    return (True, f"{len(after)} node(s) after grade (was {len(before)})" + _graphs_note(group_before))


def group_fingerprints(item):
    """{name: fingerprint} of the colour group graphs an item's grade can land in instead of
    its own, 'group pre-clip' and 'group post-clip' (T67); empty when the item is in no
    group or the build lacks the calls."""
    get = getattr(item, "GetColorGroup", None)
    group = get() if get else None
    out = {}
    for name, call in (("group pre-clip", "GetPreClipNodeGraph"),
                       ("group post-clip", "GetPostClipNodeGraph")):
        read = getattr(group, call, None) if group else None
        graph = read() if read else None
        if graph:
            out[name] = graph_fingerprint(graph)
    return out


def changed_graphs(item, before):
    """The group graphs whose fingerprint differs from `before` (group_fingerprints)."""
    after = group_fingerprints(item)
    return [n for n in sorted(set(before) | set(after)) if before.get(n) != after.get(n)]


def _landed_elsewhere(moved, clip_changed=False):
    return (f"the grade changed the colour group's {' and '.join(moved)} graph"
            + ("" if len(moved) == 1 else "s")
            + (" as well as the clip's" if clip_changed else " and not the clip's")
            + " (T67): nothing here targets a group graph. Take the clip out of the group, or "
            "grade the group on screen; check the group's grade in the Color page.")


def _graphs_note(group_before):
    return "; group graphs unchanged" if group_before else ""


def apply_drx_to_items(items, drx_path, grade_mode):
    return [(item.GetName(), *apply_drx_to_item(item, drx_path, grade_mode)) for item in items]


CACHE_MODES = {-1: "auto", 0: "off", 1: "on"}  # resolve.CACHE_AUTO_ENABLED, _DISABLED, _ENABLED


def node_state(graph, i):
    """(color, cache) of node i: the colour name from Graph.GetNodeColor ('' for none) and
    'auto', 'off' or 'on' from GetNodeCacheMode (another value is given as read). Each is
    None where the build lacks the call or it fails. Neither is in the fingerprint."""
    out = []
    for call in ("GetNodeColor", "GetNodeCacheMode"):
        get = getattr(graph, call, None)
        try:
            out.append(get(i) if get else None)
        except Exception:
            out.append(None)
    return out[0], CACHE_MODES.get(out[1], out[1])


def read_grade(item):
    """What the API can read of an item's grade: {version, color_group,
    num_nodes, nodes: [{index, label, lut, tools, enabled, color, cache}],
    fingerprint}. tools is None where the build returns None (a node still at
    default); enabled is None where the build has no GetNodeEnabled; color and
    cache are as node_state reads them."""
    graph = item.GetNodeGraph()
    if not graph:
        return None
    fp = graph_fingerprint(graph)
    nodes = [{"index": i, "label": label, "lut": lut,
              "tools": list(tools) if isinstance(tools, tuple) else tools, "enabled": on,
              **dict(zip(("color", "cache"), node_state(graph, i)))}
             for i, (label, lut, tools, on) in enumerate(fp, 1)]
    group = getattr(item, "GetColorGroup", None)
    group = group() if group else None
    return {"version": item_version(item),
            "color_group": group.GetName() if group else None,
            "num_nodes": len(fp), "nodes": nodes, "fingerprint": fp}


def is_default_graph(fp):
    """True for a graph a script can overwrite without losing work: at most
    one node, unlabelled, with no LUT, no tools, and not switched off (a
    disabled node is someone's choice)."""
    return len(fp) <= 1 and all(not label and not lut and not tools and False not in rest
                                for label, lut, tools, *rest in fp)


def item_version(item):
    """{name, type} of the item's current grade version ("local" or
    "remote"), or None when the build has no GetCurrentVersion."""
    get = getattr(item, "GetCurrentVersion", None)
    if not get:
        return None
    v = get() or {}
    kind = v.get("versionType")
    return {"name": v.get("versionName"),
            "type": {0: "local", 1: "remote"}.get(kind, kind)}
