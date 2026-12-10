"""
rpresolve.snapshot against the shared Resolve fakes: a timeline snapshot is a named copy with the
current timeline put back, a project snapshot is a saved .drp outside iCloud and any git tree, and
every failure raises SnapshotFailed so the write that asked for it does not happen. Through the MCP
server: a write on a timeline a person made warns in its dry run and snapshots before its real run.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
from rpresolve import snapshot  # noqa: E402
from test_mcp_writes2 import Base, call  # noqa: E402

STAMP = r"\d{4}-\d\d-\d\d \d{6}"


class TestTimelineSnapshot(Base):
    def test_the_copy_is_named_and_the_current_timeline_is_put_back(self):
        rec = snapshot.timeline(self.project, self.origin)
        self.assertRegex(rec["name"], rf"^Edit \[snapshot {STAMP}\]$")
        copy = next(t for t in self.project.timelines if t.uid == rec["unique_id"])
        self.assertEqual(copy.name, rec["name"])
        self.assertIs(self.project.current, self.here)  # DuplicateTimeline made the copy current

    def test_two_in_one_second_get_distinct_names(self):
        with mock.patch.object(snapshot, "_stamp", lambda: "2026-12-10 120000"):
            a = snapshot.timeline(self.project, self.origin)
            b = snapshot.timeline(self.project, self.origin)
        self.assertEqual((a["name"], b["name"]), ("Edit [snapshot 2026-12-10 120000]",
                                                  "Edit [snapshot 2026-12-10 120000 2]"))

    def test_no_current_timeline_leaves_the_original_current(self):
        self.project.current = None
        snapshot.timeline(self.project, self.origin)
        self.assertIs(self.project.current, self.origin)

    def test_a_current_timeline_that_cannot_be_put_back_fails(self):
        with mock.patch.object(rf.Project, "SetCurrentTimeline", lambda p, tl: False):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "could not be made current again"):
                snapshot.timeline(self.project, self.origin)

    def test_a_copy_that_does_not_match_fails(self):
        real = rf.Timeline.DuplicateTimeline

        def short(tl, name=None):
            dup = real(tl, name)
            dup.tracks["video"][0].pop()
            return dup
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", short):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "does not read back as a copy"):
                snapshot.timeline(self.project, self.origin)


class TestProjectSnapshot(Base):
    def setUp(self):
        super().setUp()
        rf.set_env(self, "RPRESOLVE_MCP_SNAPSHOTS", os.path.join(self.dir, "snaps"))

    def test_it_saves_then_exports_a_private_drp(self):
        rec = snapshot.project(self.resolve.pm, self.project)
        self.assertRegex(os.path.basename(rec["path"]), rf"^RP Automation Sandbox {STAMP}\.drp$")
        self.assertEqual(json.loads(Path(rec["path"]).read_text())["project"], self.project.name)
        self.assertEqual(oct(os.stat(rec["path"]).st_mode & 0o777), "0o600")
        names = [c[1] for c in rf.CALLS]
        self.assertEqual(names, ["SaveProject", "ExportProject"])

    def test_the_default_folder_sits_beside_the_journal(self):
        rf.set_env(self, "RPRESOLVE_MCP_SNAPSHOTS", None)
        self.assertEqual(snapshot.folder(), os.path.join(self.dir, "snapshots"))

    def test_a_failed_save_or_export_fails(self):
        self.resolve.pm.save_fails = True
        with self.assertRaisesRegex(snapshot.SnapshotFailed, "SaveProject failed"):
            snapshot.project(self.resolve.pm, self.project)
        self.resolve.pm.save_fails, self.resolve.pm.export_fails = False, True
        with self.assertRaisesRegex(snapshot.SnapshotFailed, "ExportProject"):
            snapshot.project(self.resolve.pm, self.project)

    def test_icloud_and_git_folders_are_refused_before_anything_is_called(self):
        home = os.path.expanduser("~")
        for bad in (os.path.join(home, "Documents", "snaps"),
                    os.path.join(home, "Library", "Mobile Documents", "x")):
            rf.set_env(self, "RPRESOLVE_MCP_SNAPSHOTS", bad)
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "iCloud"):
                snapshot.project(self.resolve.pm, self.project)
        os.makedirs(os.path.join(self.dir, "repo", ".git"))
        rf.set_env(self, "RPRESOLVE_MCP_SNAPSHOTS", os.path.join(self.dir, "repo", "snaps"))
        with self.assertRaisesRegex(snapshot.SnapshotFailed, "git working tree"):
            snapshot.project(self.resolve.pm, self.project)
        self.assertEqual(rf.CALLS, [])


class TestThroughTheServer(Base):
    """transform_apply on 'Edit', a timeline a person made."""

    ARGS = {"timeline": "Edit", "items": [{"index": 1, "rotation": 90, "zoom": 1.8}]}

    def test_the_dry_run_warns_and_writes_nothing(self):
        dry = call("transform_apply", self.ARGS, self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto] timeline; a "
                                                  "real run snapshots it first"), dry["summary"])
        self.assertIn("is not an [auto] timeline", dry["warnings"][-1])
        self.assertEqual(rf.mutating_calls(), [])

    def test_the_snapshot_comes_before_the_write_and_is_journalled(self):
        dry = call("transform_apply", self.ARGS, self.resolve)
        real = call("transform_apply", {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        (rec,) = real["snapshot"]
        copy = next(t for t in self.project.timelines if t.uid == rec["unique_id"])
        self.assertEqual(copy.tracks["video"][0][0].props.get("RotationAngle"), None)  # as it was
        self.assertEqual(self.origin.tracks["video"][0][0].props["RotationAngle"], 90)
        names = [c[1] for c in rf.CALLS]
        self.assertLess(names.index("DuplicateTimeline"), names.index("SetProperty"))
        self.assertIn(f"SNAPSHOT taken first: timeline '{rec['name']}'", real["summary"])
        self.assertEqual(real["leaks"], [])
        self.assertIs(self.project.current, self.here)
        with open(os.environ["RPRESOLVE_MCP_JOURNAL"]) as f:
            lines = [json.loads(x) for x in f]
        self.assertEqual([x["event"] for x in lines], ["started", "snapshot", "finished"])
        self.assertEqual(lines[1]["detail"], rec)
        self.assertEqual(lines[2]["detail"]["snapshot"], [rec])

    def test_a_failed_snapshot_writes_nothing(self):
        dry = call("transform_apply", self.ARGS, self.resolve)
        with mock.patch.object(rf.Timeline, "DuplicateTimeline", lambda tl, name=None: None):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("transform_apply", {**self.ARGS, "dry_run": False, "plan_sha": dry["plan_sha"]},
                     self.resolve)
        self.assertNotIn("SetProperty", [c[1] for c in rf.CALLS])
        self.assertNotIn("RotationAngle", self.origin.tracks["video"][0][0].props)
        self.assertEqual(self.journal(), ["started", "finished"])

    def test_an_auto_timeline_takes_no_snapshot(self):
        self.make_auto()
        args = {**self.ARGS, "timeline": "Edit [auto]"}
        dry = call("transform_apply", args, self.resolve)
        self.assertNotIn("WARNING", dry["summary"])
        real = call("transform_apply", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                    self.resolve)
        self.assertNotIn("snapshot", real)
        self.assertFalse([t for t in self.project.timelines if "[snapshot" in t.name])


if __name__ == "__main__":
    unittest.main()
