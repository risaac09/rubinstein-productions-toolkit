"""
Tests for still_albums and list_still_albums (rpresolve.powergrade), through the MCP server
against the shared Resolve fakes plus a gallery: albums are listed without a write; an album is
made, stills are imported into one, grabbed from a timeline into one and deleted by place and
label, each after a .drp
snapshot and read back from every album; the current album and the UI are put back; a partial
import, a grab of another number of stills, a still lost and another album that changed are
all said; an album that cannot be read is kept apart from an empty one.

The calls ran on Resolve Studio 21.2.2 on 2026-12-25: a whole import, a grab of every clip and a
delete added and took what the fakes do, though Resolve labels an imported still without the file's
extension. The partial ones are not seen live.

Run: /usr/bin/python3 -m unittest tests.test_still_albums
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from test_save_powergrade import Album, Gallery  # noqa: E402
from rpresolve import api, powergrade, snapshot, workflows  # noqa: E402

WRITES = ("CreateGalleryStillAlbum", "SetAlbumName", "ImportStills", "GrabAllStills")


class SAlbum(Album):
    def add(self, label):
        still = object()
        self.stills.append(still)
        self.labels[still] = label

    def ImportStills(self, paths):
        rf.CALLS.append(("Album", "ImportStills", tuple(paths)))
        for p in paths:
            self.add(os.path.basename(p))
        return True


    def DeleteStills(self, stills):
        rf.CALLS.append(("Album", "DeleteStills", tuple(self.labels[s] for s in stills)))
        self.stills = [s for s in self.stills if s not in stills]
        return True


class SGallery(Gallery):
    """The gallery with its still albums; a new one becomes the current album."""

    def __init__(self):
        super().__init__()
        self.still_albums = []
        self.current = self.add_still("Stills 1")

    def add_still(self, name):
        a = SAlbum(self)
        self.still_albums.append(a)
        self.names[a] = name
        return a

    def GetGalleryStillAlbums(self): return list(self.still_albums)

    def CreateGalleryStillAlbum(self):
        rf.CALLS.append(("Gallery", "CreateGalleryStillAlbum", ()))
        self.current = self.add_still("Stills 2")
        return self.current

    def SetAlbumName(self, a, name):
        rf.CALLS.append(("Gallery", "SetAlbumName", (name,)))
        return super().SetAlbumName(a, name)


class STimeline(tpt.GTimeline):
    def GrabAllStills(self, source):
        page, current = self.project.resolve.page, self.project.current
        rf.CALLS.append(("Timeline", "GrabAllStills", (source, page, current.name)))
        self.playhead = "00:00:00:01"
        gallery, before = self.project.GetGallery(), len(self.project.GetGallery().current.stills)
        for track in self.tracks["video"]:
            for it in track:
                gallery.current.add(it.name)
        return gallery.current.stills[before:]


class Base(tpt.Base):
    def setUp(self):
        with mock.patch.object(tpt, "GTimeline", STimeline):
            super().setUp()
        self.gallery = SGallery()
        self.refs = self.gallery.add_still("Refs")
        self.refs.add("ref one")
        self.pg = self.gallery.add_powergrade("Shared looks")
        self.pg.stills.append("pg")
        self.project.GetGallery = lambda: self.gallery
        self.files = []
        for name in ("a.drx", "b.PNG"):
            self.files.append(os.path.join(self.dir, name))
            Path(self.files[-1]).write_bytes(b"still")

    def writes(self): return [c[1] for c in rf.CALLS if c[1] in WRITES]

    def args(self, action, album="Refs", **kw):
        return {"action": action, "album": album, **kw}

    def labels(self, album): return [album.GetLabel(s) for s in album.GetStills()]


class TestList(Base):
    def test_every_album_is_listed_and_one_with_its_labels(self):
        got = call("list_still_albums", {}, self.resolve)
        self.assertEqual([(r["kind"], r["name"], r["stills"]) for r in got["rows"]],
                         [("still", "Stills 1", 0), ("still", "Refs", 1),
                          ("powergrade", "Shared looks", 1)])
        self.assertEqual((got["current_album"], "labels" in got["rows"][0]), ("Stills 1", False))
        got = call("list_still_albums", {"album": "Refs"}, self.resolve)
        self.assertEqual(got["rows"], [{"kind": "still", "name": "Refs", "stills": 1,
                                        "labels": ["ref one"]}])
        with self.assertRaisesRegex(ValueError, "no still or PowerGrade album"):
            call("list_still_albums", {"album": "Gone"}, self.resolve)
        self.assertEqual((rf.mutating_calls(), self.journal()), ([], []))

    def test_an_unread_album_or_list_is_not_an_empty_one(self):
        self.refs.GetStills = lambda: None
        got = call("list_still_albums", {}, self.resolve)
        self.assertEqual([r["stills"] for r in got["rows"]], [0, None, 1])
        self.assertIn("1 NOT READ", got["summary"])
        self.gallery.GetGalleryPowerGradeAlbums = lambda: None
        with self.assertRaisesRegex(api.ResolveAPIError, "powergrade albums could not be read"):
            call("list_still_albums", {}, self.resolve)


class TestCreate(Base):
    def test_an_album_is_made_named_and_read_back(self):
        dry, real = self.run_tool("still_albums", self.args("create", "Night looks"))
        self.assertIn("cannot delete an album", dry["summary"])
        self.assertEqual(real["results"], [{"name": "Night looks", "ok": True, "detail": {
            "stills": [0], "returned": {"CreateGalleryStillAlbum": True, "SetAlbumName": True}}}])
        self.assertEqual((real["leaks"], real["ui_restore_problems"], real["exit_status"]),
                         ([], [], 0))
        self.assertEqual(self.gallery.names[self.gallery.current], "Stills 1")
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])
        self.assertLess(self.names().index("ExportProject"),
                        self.names().index("CreateGalleryStillAlbum"))
        with self.assertRaisesRegex(workflows.Refused, "already has a still album"):
            call("still_albums", self.args("create", "Night looks"), self.resolve)

    def test_a_name_that_did_not_take_leaves_an_album_and_says_so(self):
        self.gallery.SetAlbumName = lambda a, name: True
        _, real = self.run_tool("still_albums", self.args("create", "Night looks"))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"], real["leaks"]),
                         (False, 1, []))
        self.assertEqual(real["results"][0]["detail"]["left_behind"], ["Stills 2"])
        self.assertIn("LEFT BEHIND", real["summary"])

    def test_the_read_decides_over_the_calls_answer(self):
        takes = self.gallery.SetAlbumName
        self.gallery.SetAlbumName = lambda a, name: takes(a, name) and None
        _, real = self.run_tool("still_albums", self.args("create", "Night looks"))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))
        self.gallery.CreateGalleryStillAlbum = lambda: None
        _, real = self.run_tool("still_albums", self.args("create", "Other"))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))


class TestDeleteStills(Base):
    def setUp(self):
        super().setUp()
        for label in ("two", "two", ""):
            self.refs.add(label)  # after "ref one"

    def args(self, *stills, **kw):
        return {"action": "delete_stills", "album": "Refs",
                "stills": [{"index": i, "label": label} for i, label in stills], **kw}

    def deleted(self): return [c[2] for c in rf.CALLS if c[1] == "DeleteStills"]

    def test_the_named_stills_go_after_a_project_export(self):
        dry, real = self.run_tool("still_albums", self.args((4, ""), (1, "ref one")))
        self.assertIn("would DELETE #1 'ref one', #4 '' from 'Refs'", dry["summary"])
        self.assertIn("deletes 2 of the 4 still(s)", dry["summary"])
        self.assertEqual((self.deleted(), self.labels(self.refs)), ([("ref one", "")],
                                                                    ["two", "two"]))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["added"],
                          real["leaks"], real["exit_status"]), (True, -2, [], 0))
        self.assertIn("did DELETE", real["summary"])
        self.assertIn(": 2 still(s) gone, 2 left", real["summary"])
        names = self.names()
        self.assertLess(names.index("ExportProject"), names.index("DeleteStills"))
        self.assertEqual(self.gallery.names[self.gallery.current], "Stills 1")
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_a_label_another_still_has_too_is_warned(self):
        dry, real = self.run_tool("still_albums", self.args((3, "two")))
        self.assertTrue(any("cannot tell which of them went" in w for w in dry["warnings"]))
        self.assertEqual((self.labels(self.refs), real["exit_status"]),
                         (["ref one", "two", ""], 0))

    def test_refusals(self):
        for args, why in ((self.args((1, "two")), "is labelled 'ref one', not 'two'"),
                          (self.args((5, "")), "is not there"),
                          (self.args((2, "two"), (2, "two")), "more than once"),
                          ({**self.args((1, "ref one")), "album": "Gone"}, "no still album"),
                          ({**self.args((1, "ref one")), "album": "Shared looks"},
                           "no still album"),
                          ({"action": "delete_stills", "album": "Refs"}, "takes stills"),
                          ({**self.args((1, "ref one")), "action": "create", "album": "New"},
                           "takes no stills")):
            with self.assertRaisesRegex(workflows.Refused, why):
                call("still_albums", args, self.resolve)
        dry = call("still_albums", self.args((1, "ref one")), self.resolve)
        self.refs.add("late")
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("still_albums", self.args((1, "ref one"), dry_run=False,
                                           plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual(self.deleted(), [])

    def test_a_still_that_stays_another_that_goes_and_another_album_fail(self):
        deletes = SAlbum.DeleteStills

        def run(answer):
            with mock.patch.object(SAlbum, "DeleteStills", answer):
                return self.run_tool("still_albums", self.args((1, "ref one")))[1]
        real = run(lambda a, stills: True)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("FAILED to DELETE", real["summary"])

        def strays(a, stills):
            self.pg.stills.clear()
            return deletes(a, stills)
        real = run(strays)
        self.assertEqual((real["results"][0]["ok"], real["leaks"], real["exit_status"]),
                         (True, ["powergrade album 'Shared looks'"], 1))
        self.refs.stills.clear()
        for label in ("ref one", "two", "three"):
            self.refs.add(label)
        real = run(lambda a, stills: deletes(a, a.stills[:2]))
        self.assertIn("a still nobody named is gone", real["summary"])
        self.assertEqual(real["exit_status"], 1)

    def test_an_album_whose_order_changed_right_before_the_call_is_left_alone(self):
        self.refs.stills.reverse()
        said = powergrade._delete_stills(self.refs, [{"index": 1, "label": "ref one"}])
        self.assertTrue(said.startswith("not called"))
        self.assertEqual((self.deleted(), len(self.refs.stills)), ([], 4))


class TestImport(Base):
    def test_files_land_in_the_album_on_the_color_page(self):
        dry = call("still_albums", self.args("import", files=self.files), self.resolve)
        self.assertEqual((self.writes(), dry["stills"], dry["files"]), ([], 1, self.files))
        self.assertIn("adds 2 still(s) to 'Refs'", dry["summary"])
        real = call("still_albums", self.args("import", files=self.files, dry_run=False,
                                              plan_sha=dry["plan_sha"]), self.resolve)
        self.assertEqual(real["results"][0]["detail"],
                         {"stills_before": 1, "added": 2, "stills_after": 3,
                          "returned": {"ImportStills": True}})
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))
        self.assertEqual(self.labels(self.refs), ["ref one", "a.drx", "b.PNG"])
        self.assertEqual([c[2][0] for c in rf.CALLS if c[1] == "OpenPage"], ["color", "edit"])
        self.assertEqual(real["snapshot"][0]["kind"], "project")

    def test_a_partial_import_a_lost_still_or_another_album_fails(self):
        def partly(paths):
            self.refs.add("a.drx")
            return True
        with mock.patch.object(self.refs, "ImportStills", partly, create=True):
            _, real = self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertEqual((real["results"][0]["detail"]["added"], real["exit_status"]), (1, 1))
        self.assertIn("a retry adds them again", real["summary"])

        def swaps(paths):
            self.refs.stills.clear()
            for p in range(4):
                self.refs.add("new")
            return True
        with mock.patch.object(self.refs, "ImportStills", swaps, create=True):
            _, real = self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertEqual((real["results"][0]["ok"], real["results"][0]["detail"]["added"]),
                         (False, 2))
        self.assertIn("is gone", real["summary"])

        def strays(paths):
            self.pg.stills.append("stray")
            return SAlbum.ImportStills(self.refs, paths)
        with mock.patch.object(self.refs, "ImportStills", strays, create=True):
            _, real = self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertEqual((real["results"][0]["ok"], real["leaks"], real["exit_status"]),
                         (True, ["powergrade album 'Shared looks'"], 1))
        self.assertIn("ANOTHER ALBUM CHANGED", real["summary"])

    def test_a_call_that_dies_or_an_album_that_no_longer_reads_is_said(self):
        def dies(paths):
            raise RuntimeError("gone")
        with mock.patch.object(self.refs, "ImportStills", dies, create=True):
            _, real = self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertIn("RuntimeError: gone", real["summary"])
        self.assertEqual(real["exit_status"], 1)

        def blinds(paths):
            self.gallery.GetGalleryStillAlbums = lambda: None
            return True
        with mock.patch.object(self.refs, "ImportStills", blinds, create=True):
            _, real = self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertIn("COULD NOT BE READ BACK", real["summary"])
        self.assertEqual(real["exit_status"], 1)

    def test_refusals(self):
        odd = os.path.join(self.dir, "a.mov")
        Path(odd).write_bytes(b"x")
        twin = os.path.join(self.dir, "a.dpx")
        Path(twin).write_bytes(b"x")
        self.gallery.add_still("Twice")
        self.gallery.add_still("Twice")
        cases = [(self.args("import"), "takes files"),
                 (self.args("import", files=self.files, timeline="Look [auto]"),
                  "takes no timeline"),
                 (self.args("import", files=self.files, frame="first"), "takes no frame"),
                 (self.args("create", "X", files=self.files), "takes no files"),
                 (self.args("create", " X"), "no space"),
                 (self.args("grab_all"), "takes timeline"),
                 (self.args("import", files=[odd]), "saved stills"),
                 (self.args("import", files=[self.files[0] + "x.drx"]), "is not a file"),
                 (self.args("import", files=[self.files[0], twin]), "given twice"),
                 (self.args("import", "Gone", files=self.files), "no still album is named"),
                 (self.args("import", "Shared looks", files=self.files), "no still album"),
                 (self.args("import", "Twice", files=self.files), "2 still albums"),
                 (self.args("import", files=self.files, dry_run=False), "plan_sha")]
        for args, why in cases:
            with self.assertRaisesRegex(workflows.Refused, why):
                call("still_albums", args, self.resolve)
        with self.assertRaisesRegex(ValueError, "absolute"):
            call("still_albums", self.args("import", files=["a.drx"]), self.resolve)
        self.refs.GetStills = lambda: None
        with self.assertRaisesRegex(workflows.Refused, "stills of 'Refs' could not be read"):
            call("still_albums", self.args("import", files=self.files), self.resolve)
        self.assertEqual(self.writes(), [])

    def test_a_failed_snapshot_or_a_stale_plan_writes_nothing(self):
        dry = call("still_albums", self.args("import", files=self.files), self.resolve)
        real = self.args("import", files=self.files, dry_run=False, plan_sha=dry["plan_sha"])
        with mock.patch.object(self.resolve.pm, "export_fails", True):
            with self.assertRaisesRegex(snapshot.SnapshotFailed, "nothing was written"):
                call("still_albums", real, self.resolve)
        Path(self.files[0]).write_bytes(b"another still")
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("still_albums", real, self.resolve)
        self.assertEqual(self.writes(), [])

    def test_albums_that_read_differently_on_the_color_page_are_not_written(self):
        self.gallery.GetGalleryPowerGradeAlbums = lambda: (
            [self.pg] if self.resolve.page == "color" else [])
        with self.assertRaisesRegex(workflows.Refused, "read differently"):
            self.run_tool("still_albums", self.args("import", files=self.files))
        self.assertEqual((self.writes(), self.resolve.page), ([], "edit"))


class TestGrabAll(Base):
    GRAB = {"timeline": "Look [auto]"}

    def test_a_still_of_every_clip_and_everything_put_back(self):
        self.look.playhead = "01:00:05:00"
        dry, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertEqual((dry["clips"], dry["frame"], dry["timeline"]["clips_per_track"]),
                         (3, "first", {1: 3}))
        self.assertEqual([c[2] for c in rf.CALLS if c[1] == "GrabAllStills"],
                         [(1, "color", "Look [auto]")])
        self.assertEqual(real["results"][0]["detail"]["returned"],
                         {"SetCurrentStillAlbum": True, "GrabAllStills": 3})
        self.assertEqual((real["results"][0]["detail"]["added"], real["exit_status"]), (3, 0))
        self.assertEqual(self.labels(self.refs), ["ref one", "A001", "B001", "A001"])
        self.assertEqual((self.gallery.names[self.gallery.current], self.project.current,
                          self.resolve.page, self.look.playhead),
                         ("Stills 1", self.edit, "edit", "01:00:05:00"))
        rf.CALLS.clear()
        self.run_tool("still_albums", self.args("grab_all", frame="middle", **self.GRAB))
        self.assertEqual([c[2][0] for c in rf.CALLS if c[1] == "GrabAllStills"], [2])

    def test_another_number_of_stills_is_marked_for_review(self):
        self.look.GrabAllStills = lambda source: self.refs.add("only one") or [1]
        _, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 2))
        self.assertIn("the timeline has 3 clip(s): look at the album", real["summary"])
        self.look.GrabAllStills = lambda source: []
        _, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))

    def test_nothing_is_grabbed_unless_the_album_is_current(self):
        self.gallery.SetCurrentStillAlbum = lambda a: True
        _, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertIn("could not be made the current album", real["summary"])
        self.assertEqual((self.writes(), real["exit_status"]), ([], 1))

    def test_a_current_album_that_does_not_come_back_is_said(self):
        takes = self.gallery.SetCurrentStillAlbum
        self.gallery.SetCurrentStillAlbum = lambda a: a is self.refs and takes(a)
        _, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertEqual((real["ui_restore_problems"], real["exit_status"]),
                         (["could not make 'Stills 1' the current album again"], 1))

    def test_a_page_that_does_not_come_back_or_another_frame_is_said(self):
        opens = self.resolve.OpenPage
        self.resolve.OpenPage = lambda page: page == "color" and opens(page)
        _, real = self.run_tool("still_albums", self.args("grab_all", **self.GRAB))
        self.assertEqual((real["ui_restore_problems"], real["exit_status"]),
                         (["could not reopen page 'edit'"], 1))
        dry = call("still_albums", self.args("grab_all", **self.GRAB), self.resolve)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("still_albums", self.args("grab_all", frame="middle", dry_run=False,
                                           plan_sha=dry["plan_sha"], **self.GRAB), self.resolve)

    def test_a_timeline_a_person_made_is_warned_and_an_empty_one_refused(self):
        dry = call("still_albums", self.args("grab_all", timeline="Edit"), self.resolve)
        self.assertTrue(dry["summary"].startswith("WARNING: 'Edit' is not an [auto]"))
        self.look.tracks["video"] = [[]]
        with self.assertRaisesRegex(workflows.Refused, "no video clip"):
            call("still_albums", self.args("grab_all", **self.GRAB), self.resolve)


if __name__ == "__main__":
    unittest.main()
