"""
Tests for save_powergrade (rpresolve.powergrade) through the MCP server against the shared
Resolve fakes plus a gallery: dry run then plan_sha, the still grabbed into the named
PowerGrade album and labelled, the .drx exported with its manifest beside it, the album and
UI put back, the journal; a missing album made; an export the closed Gallery panel refuses
reported with the still left where it is; an item that is not the one selected clip (T49)
grabbing nothing; the refusals.

Run: /usr/bin/python3 -m unittest tests.test_save_powergrade
"""

import glob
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
from test_reframe_apply import call  # noqa: E402
from rpresolve import workflows  # noqa: E402


class Album:
    def __init__(self, gallery): self.gallery, self.stills, self.labels = gallery, [], {}
    def GetStills(self): return list(self.stills)
    def GetLabel(self, s): return self.labels.get(s, "")

    def SetLabel(self, s, label):
        self.labels[s] = label
        return True

    def ExportStills(self, stills, folder, prefix, fmt):
        if not self.gallery.panel_open:  # Resolve: False, nothing written
            return False
        for s in stills:
            n = self.stills.index(s) + 1
            for ext in (".drx", ".dpx"):
                Path(folder, f"{prefix}_1.4.{n}{ext}").write_bytes(b"still")
        return True


class Gallery:
    def __init__(self):
        self.panel_open = True
        self.stills_album = Album(self)
        self.current = self.stills_album
        self.names = {self.stills_album: "Stills 1"}
        self.powergrade = []

    def add_powergrade(self, name):
        a = Album(self)
        self.powergrade.append(a)
        self.names[a] = name
        return a

    def GetGalleryPowerGradeAlbums(self): return list(self.powergrade)
    def GetAlbumName(self, a): return self.names.get(a)

    def SetAlbumName(self, a, name):
        self.names[a] = name
        return True

    def CreateGalleryPowerGradeAlbum(self): return self.add_powergrade("PowerGrade 2")
    def GetCurrentStillAlbum(self): return self.current

    def SetCurrentStillAlbum(self, a):
        self.current = a
        return True


class PTimeline(rf.Timeline):
    def GetSelectedClips(self): return list(self.selected)

    def GrabStill(self):
        rf.CALLS.append(("Timeline", "GrabStill", ()))
        still = object()
        self.gallery.current.stills.append(still)
        return still


GRADED = [("RCM back to V-Log", "", ["OFX: Color Space Transform"]), ("EXP", "", ["Primary"]),
          ("", "", None)]


class Base(unittest.TestCase):
    def setUp(self):
        rf.CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.journal_path = os.path.join(self.dir, "writes.jsonl")
        env = mock.patch.dict(os.environ, {"RPRESOLVE_MCP_JOURNAL": self.journal_path,
                                           "RPRESOLVE_LOCK": os.path.join(self.dir, "lock")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.dir, "grades")
        os.mkdir(self.out)
        self.item = rf.Item("A001", 86400, 86500, rf.Clip("A001", "clip-a"), nodes=GRADED)
        self.item.graph.GetNodeEnabled = lambda i: i != 3
        self.plain = rf.Item("B001", 86500, 86600, rf.Clip("B001", "clip-b"))
        self.look = PTimeline("Look [auto]", "tl-look", 25.0, 86400, 86600,
                              {"video": [[self.item, self.plain]], "audio": [[]]})
        self.look.selected = [self.item]
        self.look.playhead = "01:00:03:00"
        self.gallery = self.look.gallery = Gallery()
        self.album = self.gallery.add_powergrade("Universal and VLog")
        self.edit = rf.Timeline("Edit", "tl-edit", 25.0, 86400, 86500, {"video": [[]], "audio": [[]]})
        self.project = rf.Project(timelines=[self.look, self.edit], current=self.edit)
        self.project.GetGallery = lambda: self.gallery
        self.resolve = rf.Resolve(self.project)

    def args(self, **kw):
        return {"timeline": "Look [auto]", "item": 1, "name": "Low Contrast Accurate RCM",
                "album": "Universal and VLog", "out_dir": self.out, **kw}

    def run_tool(self, args):
        dry = call("save_powergrade", args, self.resolve)
        return dry, call("save_powergrade", {**args, "dry_run": False, "plan_sha": dry["plan_sha"]},
                         self.resolve)

    def journal(self):
        with open(self.journal_path) as f:
            return [json.loads(line)["event"] for line in f]


class TestSavePowergrade(Base):
    def test_grabs_labels_exports_and_writes_the_manifest(self):
        dry, real = self.run_tool(self.args())
        self.assertTrue(dry["summary"].startswith("WARNING"))
        self.assertIn("every project in the database shares", dry["summary"])
        self.assertEqual(dry["manifest"], {"num_nodes": 3,
                                           "labels": ["RCM back to V-Log", "EXP", ""],
                                           "enabled": [True, True, False]})
        self.assertTrue(real["ok"], real["detail"])
        self.assertEqual(len(self.album.stills), 1)
        self.assertEqual(self.album.GetLabel(self.album.stills[0]), "Low Contrast Accurate RCM")
        drx = os.path.join(self.out, "Low Contrast Accurate RCM_1.4.1.drx")
        self.assertEqual(real["drx"], drx)
        with open(os.path.splitext(drx)[0] + ".json", encoding="utf-8") as f:
            self.assertEqual(json.load(f), dry["manifest"])
        # the album, page, current timeline and the target's playhead are put back
        self.assertIs(self.gallery.current, self.gallery.stills_album)
        self.assertEqual(self.resolve.page, "edit")
        self.assertIs(self.project.current, self.edit)
        self.assertEqual(self.look.playhead, "01:00:03:00")
        self.assertEqual((real["exit_status"], self.journal()), (0, ["started", "finished"]))
        self.assertEqual(self.gallery.stills_album.stills, [])

    def test_a_missing_album_is_made_and_named(self):
        dry, real = self.run_tool(self.args(album="House grades"))
        self.assertIn("will be made", dry["summary"])
        self.assertTrue(real["ok"], real["detail"])
        made = [a for a in self.gallery.powergrade if self.gallery.names[a] == "House grades"]
        self.assertEqual(len(made), 1)
        self.assertEqual(len(made[0].stills), 1)

    def test_a_closed_gallery_panel_fails_and_says_where_the_still_is(self):
        self.gallery.panel_open = False
        _, real = self.run_tool(self.args())
        self.assertFalse(real["ok"])
        self.assertIn("Gallery panel", real["detail"])
        self.assertIn("saved in 'Universal and VLog'", real["detail"])
        self.assertEqual(len(self.album.stills), 1)  # nothing here deletes
        self.assertEqual(glob.glob(os.path.join(self.out, "*")), [])
        self.assertEqual(real["exit_status"], 1)

    def test_an_item_not_selected_alone_grabs_nothing(self):
        # T49: GrabStill takes the selected clip; the API cannot select one.
        for selected in ([], [self.plain], [self.item, self.plain]):
            self.look.selected = selected
            dry, real = self.run_tool(self.args())
            self.assertIn("T49", dry["summary"])
            self.assertFalse(real["ok"])
            self.assertIn("not the one clip selected", real["detail"])
        self.assertNotIn("GrabStill", [c[1] for c in rf.CALLS])
        self.assertEqual(self.album.stills, [])

    def test_linked_audio_selected_with_the_clip_still_grabs(self):
        # linked selection puts the clip's audio item in GetSelectedClips too
        audio = rf.Item("A001", 86400, 86500, rf.Clip("A001", "clip-a"))
        self.look.tracks["audio"][0].append(audio)
        self.look.selected = [self.item, audio]
        _, real = self.run_tool(self.args())
        self.assertTrue(real["ok"], real["detail"])
        self.assertEqual(len(self.album.stills), 1)

    def test_a_new_album_that_becomes_current_is_still_put_back(self):
        make = self.gallery.CreateGalleryPowerGradeAlbum

        def make_and_select():
            a = make()
            self.gallery.current = a  # as Resolve may do with a new album
            return a
        self.gallery.CreateGalleryPowerGradeAlbum = make_and_select
        _, real = self.run_tool(self.args(album="House grades"))
        self.assertTrue(real["ok"], real["detail"])
        self.assertIs(self.gallery.current, self.gallery.stills_album)

    def test_no_enabled_list_when_the_build_cannot_read_it(self):
        self.item.graph.GetNodeEnabled = lambda i: None
        dry, real = self.run_tool(self.args())
        self.assertNotIn("enabled", dry["manifest"])
        self.assertTrue(real["ok"], real["detail"])
        with open(os.path.splitext(real["drx"])[0] + ".json", encoding="utf-8") as f:
            self.assertNotIn("enabled", json.load(f))

    def test_refusals(self):
        Path(self.out, "Taken_1.1.1.drx").write_bytes(b"x")
        self.album.stills.append("old")
        self.album.labels["old"] = "Old"
        cases = [(self.args(item=2), "no grade to save"),
                 (self.args(name="Taken"), "never written"),
                 (self.args(name="Old"), "already in the PowerGrade album"),
                 (self.args(name="a/b"), "no '/'"),
                 (self.args(out_dir=os.path.join(self.dir, "none")), "existing absolute folder"),
                 (self.args(item=3), "no item 3")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("save_powergrade", args, self.resolve)
        self.assertNotIn("GrabStill", [c[1] for c in rf.CALLS])

    def test_a_grade_changed_after_the_dry_run_is_refused(self):
        dry = call("save_powergrade", self.args(), self.resolve)
        self.item.graph.nodes[1] = ("EXP 2", "", ["Primary"])
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("save_powergrade", {**self.args(), "dry_run": False, "plan_sha": dry["plan_sha"]},
                 self.resolve)


if __name__ == "__main__":
    unittest.main()
