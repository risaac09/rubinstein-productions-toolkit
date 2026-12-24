"""
rpresolve.snapshot: the copy a write takes before it changes something these
tools did not make. Stdlib only.

The write guard warns instead of refusing when a write reaches outside an
' [auto]' timeline (a timeline a person made, a pool clip's metadata, a
project setting). A real run of such a write first takes a snapshot, and a
snapshot that fails stops the write (SnapshotFailed, nothing written):

- timeline(project, tl): Timeline.DuplicateTimeline as
  '<name> [snapshot YYYY-MM-DD HHMMSS]'. Resolve makes the copy current, so
  the timeline that was current before is made current again and read back.
- project(pm, project): ProjectManager.SaveProject, then ExportProject of
  the open project to '<project> YYYY-MM-DD HHMMSS.drp' in folder().
  ExportProject writes the saved state, hence the save first. Once the new
  .drp is verified, the folder is pruned to the newest KEEP files this module
  wrote (its own '<name> <stamp>[ N].drp' pattern; anything else in the folder
  is left alone). The record lists them in 'pruned'; a prune that fails never
  fails the write and is reported in 'prune_error'.

Every snapshot taken inside recording() is handed to its callback (the MCP
server journals it before the write goes on).
"""

import contextlib
import os
import re
import time

from . import api

AUTO = " [auto]"
KEEP = 20  # .drp snapshots kept in folder(); older ones this module wrote are pruned
_OURS = re.compile(r"^.+ (\d{4}-\d\d-\d\d \d{6})(?: (\d+))?\.drp$")
_RECORDERS = []
# Folders a snapshot never goes in: iCloud syncs them.
_ICLOUD = ("~/Desktop", "~/Documents", "~/Library/Mobile Documents")


class SnapshotFailed(api.ResolveAPIError):
    """The snapshot could not be taken; the write did not happen."""


def not_auto(name, what="it"):
    """[warning] when the timeline `name` is not an [auto] timeline, else []."""
    if name.endswith(AUTO):
        return []
    return [f"'{name}' is not an [auto] timeline; a real run snapshots it first "
            f"('{name} [snapshot <date time>]') and then writes {what} to it"]


@contextlib.contextmanager
def recording(on_taken):
    """Call on_taken(record) for each snapshot taken inside the block."""
    _RECORDERS.append(on_taken)
    try:
        yield
    finally:
        _RECORDERS.remove(on_taken)


def _taken(record):
    for f in list(_RECORDERS):
        f(record)
    return record


def _stamp():
    return time.strftime("%Y-%m-%d %H%M%S")


def _free(stem, end, used):
    """stem + end, or with ' 2', ' 3'... before end when that is used (two runs in a second)."""
    n, name = 1, stem + end
    while used(name):
        n += 1
        name = f"{stem} {n}{end}"
    return name


def _counts(tl):
    return {k: [len(tl.GetItemListInTrack(k, i) or [])
                for i in range(1, int(tl.GetTrackCount(k) or 0) + 1)]
            for k in ("video", "audio")}


def timeline(project, tl):
    """Duplicate tl as '<name> [snapshot <stamp>]', put back the current timeline, and
    check the copy holds as many items per track. Returns the record."""
    original = tl.GetName()
    taken = {project.GetTimelineByIndex(i).GetName()
             for i in range(1, int(project.GetTimelineCount() or 0) + 1)}
    name = _free(f"{original} [snapshot {_stamp()}", "]", taken.__contains__)
    before = project.GetCurrentTimeline()
    try:
        copy = tl.DuplicateTimeline(name)
    except Exception as e:
        raise SnapshotFailed(f"could not snapshot '{original}' ({type(e).__name__}: {e}); "
                             "nothing was written")
    if not copy:
        raise SnapshotFailed(f"could not snapshot '{original}' (DuplicateTimeline returned "
                             "nothing); nothing was written")
    back = before or tl
    ok = project.SetCurrentTimeline(back)
    now = project.GetCurrentTimeline()
    if not ok or now is None or now.GetUniqueId() != back.GetUniqueId():
        raise SnapshotFailed(f"the snapshot '{name}' was made but '{back.GetName()}' could not "
                             "be made current again; nothing was written")
    if copy.GetName() != name or _counts(copy) != _counts(tl):
        raise SnapshotFailed(f"the snapshot '{copy.GetName()}' does not read back as a copy of "
                             f"'{original}'; nothing was written")
    return _taken({"kind": "timeline", "of": original, "name": name,
                   "unique_id": copy.GetUniqueId()})


def folder():
    """$RPRESOLVE_MCP_SNAPSHOTS, else 'snapshots' beside the write journal."""
    from .mcp import journal
    return os.environ.get("RPRESOLVE_MCP_SNAPSHOTS") or os.path.join(
        os.path.dirname(journal.path()), "snapshots")


def _folder_problem(d):
    from .paths import in_any_git_tree
    real = os.path.realpath(d)
    for bad in _ICLOUD:
        root = os.path.realpath(os.path.expanduser(bad))
        if real == root or real.startswith(root + os.sep):
            return f"{d} is in {bad}, which iCloud syncs"
    if in_any_git_tree(d):
        return f"{d} is inside a git working tree, and a .drp names client media"
    return None


def _prune(d, keep_path):
    """Remove this module's .drp files in d beyond the newest KEEP, never keep_path.
    Returns (pruned paths, error or None); raises nothing."""
    pruned, error = [], None
    try:
        ours = sorted(((m.group(1), int(m.group(2) or 1)), f)
                      for f in os.listdir(d) for m in [_OURS.match(f)] if m)
        for _, f in ours[:max(0, len(ours) - KEEP)]:
            path = os.path.join(d, f)
            if path == keep_path:
                continue
            os.remove(path)
            pruned.append(path)
    except OSError as e:
        error = f"pruning {d} stopped: {e}"
    return pruned, error


def project(pm, project):
    """Save the open project and export it to a .drp in folder(). Returns the record."""
    d = folder()
    problem = _folder_problem(d)
    if problem:
        raise SnapshotFailed(f"no snapshot: {problem}; set RPRESOLVE_MCP_SNAPSHOTS. "
                             "Nothing was written")
    name = project.GetName()
    path = _free(os.path.join(d, f"{re.sub(r'[^A-Za-z0-9._ -]+', '_', name)} {_stamp()}"),
                 ".drp", os.path.exists)
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    except OSError as e:
        raise SnapshotFailed(f"cannot make the snapshot folder {d} ({e}); nothing was written")
    if os.path.exists(path):
        raise SnapshotFailed(f"{path} exists; a snapshot is never written over. Nothing was "
                             "written")
    if not pm.SaveProject():
        raise SnapshotFailed(f"SaveProject failed, so '{name}' was not exported; nothing was "
                             "written")
    if not pm.ExportProject(name, path) or not os.path.isfile(path) or not os.path.getsize(path):
        raise SnapshotFailed(f"ExportProject of '{name}' to {path} failed; nothing was written")
    os.chmod(path, 0o600)
    record = {"kind": "project", "of": name, "path": path}
    record["pruned"], error = _prune(d, path)
    if error:
        record["prune_error"] = error
    return _taken(record)
