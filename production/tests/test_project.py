"""
Tests for `project` (rpresolve/project.py): the resumable chain from a card to the Resolve
step, on a synthetic card folder. The card commands run for real; offload.sh, detect, the
indexer and sheets are stubbed, so the test shows the order, what stops the chain, what a dry
run writes (nothing), and that a second run resumes.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import contextlib
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import paths as rppaths  # noqa: E402
from rpresolve import project  # noqa: E402


class Chain(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="project-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        # load_config(None, ...) reads $RP_PIPELINE_CONFIG: a machine that has one set (work_root,
        # indexer) must not change what these tests see.
        env = mock.patch.dict(os.environ)
        env.start()
        os.environ.pop(project.CONFIG_ENV, None)
        self.addCleanup(env.stop)
        self.card = os.path.join(self.dir, "land", "CAMA-000000")
        os.makedirs(os.path.join(self.card, "DCIM"))
        for n in ("A001.mov", "A002.mov"):
            Path(self.card, "DCIM", n).write_bytes(b"x" * 10)
        real = project.run_cmd
        real([sys.executable, "-m", "rpresolve.cmd_card", "init", "--retrofit", self.card,
              "--cam", "CAMA", "--apply"])
        self.calls, self.ticks = [], []
        self.profiles = {}
        self.cfg = project.load_config(None, {
            "work_root": os.path.join(self.dir, "work"), "sheets_root": os.path.join(self.dir, "sheets"),
            "indexer": "indexer-bin --flag"})
        os.makedirs(self.cfg["work_root"])
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(project, "RUN", self.fake).start()

    def record(self):
        with open(self.card + ".card.json", encoding="utf-8") as f:
            return json.load(f)

    def state(self):
        with open(os.path.join(self.cfg["work_root"], "demo", "project.json"), encoding="utf-8") as f:
            return json.load(f)

    def fake(self, argv, **kw):
        self.calls.append(argv)
        if "rpresolve.cmd_card" in argv:
            return project.run_cmd(argv, **kw)
        if "rpresolve.cmd_detect" in argv:
            return 2, json.dumps([{"path": p, "profile": self.profiles.get(
                p, "review" if p.endswith("A002.mov") else "ok")} for p in argv[3:-1]]), ""
        if "rpresolve.cmd_sheets" in argv:
            return 0, "6 cell(s) from 2 clip(s) on 1 sheet(s)", ""
        return 0, "", ""

    def go(self, *a, **kw):
        out = []
        rc = project.start(self.cfg, kw.pop("card", self.card), kw.pop("slug", "demo"), say=out.append,
                           tick=self.ticks.append, **kw)
        return rc, "\n".join(out)

    def ran(self, name):
        return [c for c in self.calls if any(name in a for a in c)]

    def test_dry_run_writes_nothing_and_stops_for_the_squeeze_answer(self):
        rc, out = self.go()
        self.assertEqual(rc, 2)
        self.assertIn("needs a squeeze answer for 2 clip(s)", out)
        self.assertFalse(os.path.exists(os.path.join(self.cfg["work_root"], "demo")))
        self.assertFalse(os.path.exists(self.cfg["sheets_root"]))
        self.assertIn("would run:", out)
        self.assertEqual(self.ran("indexer-bin"), [])  # stopped before the index
        self.assertIsNone(self.record().get("project"))

    def test_apply_then_answer_then_resume_to_the_resolve_step(self):
        rc, out = self.go(apply=True)
        self.assertEqual(rc, 2)
        with open(os.path.join(self.cfg["work_root"], "demo", "project.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["steps"]["ask"]["status"], "waiting")
        self.assertEqual(len(st["open"]), 3)  # two squeeze, one detect review
        sheets = self.ran("rpresolve.cmd_sheets")[0]
        self.assertEqual(sheets.count("--only"), 2)
        self.assertEqual(self.record()["project"], "demo")
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.0, (), False, say=lambda m: None), 0)
        rc, out = self.go(apply=True)
        self.assertEqual(rc, 2)
        self.assertIn("needs a person to create the Resolve project", out)
        self.assertIn("managed-dwg", out)
        self.assertEqual(self.ran("indexer-bin")[0][-3:], ["index", "--card", self.card])
        self.assertEqual(len(self.ran("rpresolve.cmd_detect")), 1)  # identify is done: not run again
        project.answer(self.cfg, "demo", True, resolved=True, resolve_project="Demo", say=lambda m: None)
        rc, out = self.go(apply=True)
        self.assertEqual(rc, 0)
        self.assertIn("the shot list is by hand; then project build", out)
        lines = []
        project.status(self.cfg, "demo", say=lines.append)
        text = "\n".join(lines)
        self.assertIn("6. Resolve project colour: done", text)
        self.assertIn("7. shot list, cut times, drafts, watch, pick: pending", text)
        self.assertIn("next: write the shot list", text)
        self.assertIn("may the card be formatted: no, no offsite.txt names", text)

    def test_a_second_squeeze_answer_is_refused_unless_replace(self):
        self.go(apply=True)
        quiet = lambda m: None  # noqa: E731
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.0, (), False, say=quiet), 0)
        for clips in ((), ("A001.mov",)):
            with self.assertRaisesRegex(project.ProjectError, r"already answered for \d clip\(s\).*--replace"):
                project.answer(self.cfg, "demo", False, 1.5, clips, False, say=quiet)
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.5, ("A001.mov",), False, say=quiet,
                                        replace=True), 0)
        self.assertEqual(list(self.record()["answers"]["squeeze"]["clips"].values()), [1.5])
        project.answer(self.cfg, "demo", True, 1.5, ("A002.mov",), False, say=quiet, replace=True)
        with self.assertRaisesRegex(project.ProjectError, "already answered for 2 clip"):  # each has its own
            project.answer(self.cfg, "demo", False, 2.0, (), False, say=quiet)

    def test_a_profile_answer_clears_the_detect_review_row(self):
        quiet = lambda m: None  # noqa: E731
        self.go(apply=True)
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.0, (), False, say=quiet), 0)
        self.assertEqual(project.answer(self.cfg, "demo", False, profile="D-Log M", say=quiet), 0)  # dry run
        self.assertNotIn("profile", self.record()["answers"])
        self.go(apply=True)
        self.assertIn("profile A002.mov", self.state()["open"])
        self.assertEqual(project.answer(self.cfg, "demo", True, profile="D-Log M", say=quiet), 0)
        self.assertEqual(list(self.record()["answers"]["profile"]["clips"].values()), ["D-Log M"])
        self.assertIsNone(self.record()["answers"]["profile"]["default"])  # A001 was pinned by detect: no default
        self.go(apply=True)
        self.assertEqual(self.state()["open"], [])

    def test_a_profile_answer_never_covers_a_pinned_clip_and_a_second_needs_replace(self):
        quiet = lambda m: None  # noqa: E731
        self.go(apply=True)
        with self.assertRaisesRegex(project.ProjectError, "from its headers"):
            project.answer(self.cfg, "demo", True, profile="Normal", clips=("A001.mov",), say=quiet)
        with self.assertRaisesRegex(project.ProjectError, "no such clip"):
            project.answer(self.cfg, "demo", True, profile="Normal", clips=("NOPE.mov",), say=quiet)
        with self.assertRaisesRegex(project.ProjectError, "is not one of"):
            project.answer(self.cfg, "demo", True, profile="Log", say=quiet)
        self.assertEqual(project.answer(self.cfg, "demo", True, profile="Normal", clips=("A002.mov",), say=quiet), 0)
        for clips in ((), ("A002.mov",)):
            with self.assertRaisesRegex(project.ProjectError, r"profile is already answered for 1 clip.*--replace"):
                project.answer(self.cfg, "demo", True, profile="D-Log M", clips=clips, say=quiet)
        self.assertEqual(list(self.record()["answers"]["profile"]["clips"].values()), ["Normal"])
        self.assertEqual(project.answer(self.cfg, "demo", True, profile="D-Log M", say=quiet, replace=True), 0)
        self.assertEqual(list(self.record()["answers"]["profile"]["clips"].values()), ["D-Log M"])

    def test_a_corrupt_clip_stays_open_and_takes_no_profile(self):
        quiet = lambda m: None  # noqa: E731
        real = self.fake

        def corrupt(argv, **kw):
            if "rpresolve.cmd_detect" in argv:
                self.calls.append(argv)
                return 2, json.dumps([{"path": os.path.join(self.card, "DCIM", "A001.mov"), "profile": "review"},
                                      {"path": os.path.join(self.card, "DCIM", "A002.mov"), "profile": "corrupt"}]), ""
            return real(argv, **kw)
        mock.patch.object(project, "RUN", corrupt).start()
        self.go(apply=True)
        project.answer(self.cfg, "demo", True, 1.0, (), False, say=quiet)
        with self.assertRaisesRegex(project.ProjectError, "corrupt"):
            project.answer(self.cfg, "demo", True, profile="HLG", clips=("A002.mov",), say=quiet)
        self.assertEqual(project.answer(self.cfg, "demo", True, profile="HLG", say=quiet), 0)
        self.assertEqual(len(self.record()["answers"]["profile"]["clips"]), 1)  # A001 only
        self.go(apply=True)
        self.assertEqual(self.state()["open"], ["corrupt A002.mov"])

    def test_without_an_indexer_or_sheets_root_the_steps_are_skipped(self):
        self.cfg.update(indexer=None, sheets_root=None)
        subprocess.run([sys.executable, "-m", "rpresolve.cmd_card", "set", self.card, "--squeeze", "1",
                        "--apply"], cwd=project.PRODUCTION, check=True, capture_output=True)
        rc, out = self.go(apply=True)
        self.assertIn("no indexer configured: skipped", out)
        self.assertIn("no sheets root: skipped", out)

    def test_a_card_volume_needs_cam_and_a_dry_run_stops_after_naming_the_copy(self):
        vol = os.path.join(self.dir, "vol")
        os.makedirs(vol)
        self.cfg["landing_root"] = os.path.join(self.dir, "land")

        def fake(argv, **kw):
            self.calls.append(argv)
            return 0, "card_id 0123456789ab\nfiles 1\n", ""
        mock.patch.object(project, "RUN", fake).start()
        out = []
        self.assertEqual(project.start(self.cfg, vol, "demo", say=out.append), 2)
        self.assertIn("needs --cam", "\n".join(out))
        out = []
        self.assertEqual(project.start(self.cfg, vol, "demo", cam="CAMA", say=out.append), 2)
        self.assertIn("would run:", "\n".join(out))
        self.assertIn("CAMA-012345", "\n".join(out))
        self.assertEqual(self.ran("copy"), [])

    def test_a_card_id_of_names_and_sizes_alone_never_takes_a_copy_unread(self):
        """A folder, or a volume with serial 0: `offload.sh copy` has to compare the bytes before a copy stands for it."""
        vol = os.path.join(self.dir, "vol")
        os.makedirs(vol)
        self.cfg["landing_root"] = os.path.dirname(self.card)
        cid = self.record()["card_id"]
        dest = os.path.join(self.dir, "land", "CAMA-" + cid[:6])
        for suf in ("", ".card.json", ".SHA256SUMS"):
            os.rename(self.card + suf, dest + suf)
        uuid = ["11111111-2222-3333-4444-555555555555"]

        def fake(argv, **kw):
            if argv[1:2] == ["id"]:
                return 0, f"card_id {cid}\nvolume_uuid {uuid[0]}\n", ""
            if argv[1:2] == ["copy"]:
                self.calls.append(argv)
                return 2, "", "offload: the file names and sizes of the copy but not its bytes"
            return self.fake(argv, **kw)
        mock.patch.object(project, "RUN", fake).start()
        self.go(apply=True, card=vol, cam="CAMA")  # a real volume UUID: taken without a re-read
        self.assertEqual((self.state()["cards"], self.ran("copy")), ([dest], []))
        for n, weak in enumerate(("none", "00000000-0000-0000-0000-000000000000"), 1):
            uuid[0] = weak
            rc, out = self.go(apply=True, card=vol)
            self.assertIn("needs --cam", out)
            rc, out = self.go(apply=True, card=vol, cam="CAMA")
            self.assertEqual((rc, len(self.ran("copy"))), (2, n))
            self.assertIn("not its bytes", out)

    def test_a_resume_needs_the_copy_itself_not_only_its_record(self):
        """The five shortcuts past a copy: only a folder that is there, for this very card, with every listed file, is taken."""
        vol = os.path.join(self.dir, "vol")
        os.makedirs(vol)
        self.cfg["landing_root"] = os.path.dirname(self.card)
        cid = self.record()["card_id"]
        dest = os.path.join(self.dir, "land", "CAMA-" + cid[:6])
        for suf in ("", ".card.json", ".SHA256SUMS"):
            os.rename(self.card + suf, dest + suf)
        ids = [cid]

        def fake(argv, **kw):
            if argv[1:2] == ["id"]:
                return 0, f"card_id {ids[0]}\nvolume_uuid 11111111-2222-3333-4444-555555555555\nfiles 2\n", ""
            return self.fake(argv, **kw)
        mock.patch.object(project, "RUN", fake).start()

        def go(want, **kw):
            before = sorted(str(p) for p in Path(self.dir, "land").rglob("*"))
            rc, out = self.go(apply=True, **{"card": vol, **kw})
            self.assertEqual(rc, 2)
            self.assertIn(want, out)
            self.assertEqual(self.ran("copy"), [])
            self.assertEqual(sorted(str(p) for p in Path(self.dir, "land").rglob("*")), before)
            path = os.path.join(self.cfg["work_root"], "demo", "project.json")
            return self.state() if os.path.isfile(path) else None

        with open(os.path.join(self.dir, "icon.SHA256SUMS"), "w", newline="") as f:
            f.write("a" * 64 + "  DCIM/Icon\r\n")  # Finder's folder icon has a carriage return in its name
        sums = project.rpcard.read_sums(os.path.join(self.dir, "icon"))
        self.assertEqual((list(sums["files"]), sums["bad"]), (["DCIM/Icon\r"], []))

        away = os.path.join(self.dir, "away")
        os.rename(dest, away)  # an orphan record
        self.assertIsNone(go("the folder is not there", cam="CAMA"))
        os.rename(away, dest)
        ids[0] = cid[:6] + "ffffff" if cid[6:] != "ffffff" else cid[:6] + "000000"  # another card, same short id
        self.assertIsNone(go(f"it holds card {cid}", cam="CAMA"))
        ids[0] = cid
        clip = os.path.join(dest, "DCIM", "A001.mov")
        os.rename(clip, away)  # a manifest member is gone
        self.assertIsNone(go("1 file(s) listed but missing", cam="CAMA"))
        self.assertIsNone(go("1 file(s) listed but missing", card=dest))
        os.rename(away, clip)

        st = go("needs a squeeze answer", cam="CAMA")  # sound: taken without a copy
        self.assertEqual((st["cards"], st["steps"]["copy"]["status"]), ([dest], "done"))
        go("needs a squeeze answer")  # the volume again with no --cam: found by its id
        ids[0] = "abcdef012345"
        go(f"it holds card {cid}")  # another card in the reader is not the last one copied
        ids[0] = cid
        os.rename(dest, away)
        go("the folder is not there")  # the saved destination went stale
        os.rename(away, dest)
        os.rename(clip, away)
        go("1 file(s) listed but missing", card=dest)  # the saved card itself
        os.rename(away, clip)

    def test_refusals(self):
        with self.assertRaisesRegex(project.ProjectError, "needs a project slug"):
            project.start(self.cfg, self.card, None, say=print)
        with self.assertRaisesRegex(project.ProjectError, "a project is a slug"):
            project.start(self.cfg, self.card, "Bad Slug", say=print)
        with self.assertRaisesRegex(project.ProjectError, "no work root"):
            project.start(project.load_config(None, {}), self.card, "demo", say=print)

    def card_in_work(self, folder):
        card = os.path.join(self.cfg["work_root"], folder, "CAMA-000000")
        os.makedirs(os.path.join(card, "DCIM"))
        Path(card, "DCIM", "B001.mov").write_bytes(b"y" * 10)
        project.run_cmd([sys.executable, "-m", "rpresolve.cmd_card", "init", "--retrofit", card,
                         "--cam", "CAMA", "--apply"])
        return card

    def test_the_work_folder_is_the_project(self):
        card = self.card_in_work("sample-shoot")
        rc, out = self.go(card=card, slug=None)
        self.assertIn("project sample-shoot (dry run)", out)
        with self.assertRaisesRegex(project.ProjectError,
                                    r"in the work folder 'sample-shoot' but --project is 'other'"):
            self.go(card=card, slug="other")
        rc, out = self.go(card=card, slug="other", new_project=True)
        self.assertIn("project other (dry run)", out)
        self.go(card=card, slug="sample-shoot")  # the same slug is fine
        self.assertEqual(project.inside_work_root(self.cfg, self.card), None)  # the landing root is not
        self.assertEqual(project.inside_work_root(self.cfg, self.cfg["work_root"]), None)

    def test_a_card_outside_the_work_root_still_needs_the_slug(self):
        with self.assertRaisesRegex(project.ProjectError, "needs a project slug"):
            self.go(slug=None)

    def test_progress_lines_count_clips_and_beat_while_a_command_runs(self):
        with mock.patch.object(project, "BATCH", 1):
            self.go()
        self.assertIn("  detect: 1 of 2 clips", self.ticks)
        self.assertIn("  detect: 2 of 2 clips", self.ticks)
        slow = mock.Mock(side_effect=lambda argv, **kw: (__import__("time").sleep(0.35), (0, "", ""))[1])
        with mock.patch.object(project, "RUN", slow), mock.patch.object(project, "HEARTBEAT", 0.1):
            ch = project.Chain(self.cfg, "demo", True, tick=self.ticks.append)
            ch.cmd(["x", "-m", "rpresolve.cmd_sheets"], writes=True)
        self.assertTrue(any("cmd_sheets: still working" in t for t in self.ticks))

    def test_a_second_start_does_not_repeat_card_set_or_detect(self):
        self.go(apply=True)
        sets = len(self.ran("rpresolve.cmd_card"))
        detects = len(self.ran("rpresolve.cmd_detect"))
        self.go(apply=True)
        self.assertEqual((len(self.ran("rpresolve.cmd_card")), len(self.ran("rpresolve.cmd_detect"))),
                         (sets, detects))

    def _new_card(self, name, *clips):
        """Another card, with its own clips and nothing answered."""
        card = os.path.join(self.dir, "land", name)
        os.makedirs(os.path.join(card, "DCIM"))
        for n in clips:
            Path(card, "DCIM", n).write_bytes(b"y" * 10)
        project.run_cmd([sys.executable, "-m", "rpresolve.cmd_card", "init", "--retrofit", card,
                         "--cam", "CAMA", "--apply"])
        return card

    def test_a_squeeze_answer_reaches_a_second_card_and_leaves_the_first(self):
        quiet = lambda m: None  # noqa: E731

        def squeeze(card):
            with open(card + ".card.json", encoding="utf-8") as f:
                return json.load(f)["answers"]["squeeze"]
        self.go(apply=True)
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.0, (), False, say=quiet), 0)
        other = self._new_card("CAMA-222222", "B001.mov", "B002.mov")
        self.go(apply=True, card=other)  # added: its two clips have no answer
        self.assertEqual(project.answer(self.cfg, "demo", True, 1.5, (), False, say=quiet), 0)
        self.assertEqual(squeeze(other)["default"], 1.5)
        self.assertEqual((squeeze(self.card)["default"], squeeze(self.card)["clips"]), (1.0, {}))
        with self.assertRaisesRegex(project.ProjectError, "already answered"):  # nothing left open
            project.answer(self.cfg, "demo", True, 2.0, (), False, say=quiet)
        # a clip only the second card holds is answered there, not looked for on the first
        self.assertEqual(project.answer(self.cfg, "demo", True, 2.0, ("B001.mov",), False, say=quiet,
                                        replace=True), 0)
        self.assertEqual(list(squeeze(other)["clips"].values()), [2.0])
        with self.assertRaisesRegex(project.ProjectError, "no such clip"):
            project.answer(self.cfg, "demo", True, 2.0, ("NOPE.mov",), False, say=quiet)

    def test_a_second_card_draws_its_sheets_beside_the_firsts(self):
        real, drawn = self.fake, []

        def sheets(argv, **kw):  # the real command refuses an -o folder that exists (paths.out_problem)
            if "rpresolve.cmd_sheets" not in argv:
                return real(argv, **kw)
            out = argv[argv.index("-o") + 1]
            problem = rppaths.out_problem(out)
            if problem:
                return 1, "", "ERROR: " + problem
            os.makedirs(out)
            drawn.append(out)
            return 0, "6 cell(s)", ""
        mock.patch.object(project, "RUN", sheets).start()
        self.go(apply=True)
        project.answer(self.cfg, "demo", True, 1.0, (), False, say=lambda m: None)
        self.go(apply=True)  # the first card: questions, then sheets
        other = self._new_card("CAMA-222222", "B001.mov")
        _, asked = self.go(apply=True, card=other)
        self.assertIn("sheets of those clips:", asked)
        project.run_cmd(project.module("card", "set", other, "--squeeze", "1", "--apply"))
        _, out = self.go(apply=True, card=other)
        self.assertNotIn("sheets failed", out)
        self.assertEqual(self.state()["card_done"]["sheets"], [self.card, other])
        self.assertEqual(len(set(drawn)), 4)

    def test_a_second_card_is_added_and_gets_its_own_identify_index_and_sheets(self):
        self.go(apply=True)
        project.answer(self.cfg, "demo", True, 1.0, (), False, say=lambda m: None)
        self.go(apply=True)  # the first card runs through index and sheets
        other = self._second_card()
        before = {n: len(self.ran(n)) for n in ("rpresolve.cmd_detect", "rpresolve.cmd_sheets", "indexer-bin")}
        _, out = self.go(apply=True, card=other)
        with open(os.path.join(self.cfg["work_root"], "demo", "project.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["cards"], [self.card, other])
        self.assertNotIn("identify: done", out)
        for n, was in before.items():
            self.assertGreater(len(self.ran(n)), was, n)
        self.assertTrue(any(other in c for c in self.ran("indexer-bin")))
        self.assertEqual(st["card_done"]["identify"], [self.card, other])
        calls = len(self.calls)  # the first card again: every per-card step is done for it
        self.go(apply=True, card=self.card)
        self.assertEqual(len(self.ran("rpresolve.cmd_detect")), before["rpresolve.cmd_detect"] + 1)
        self.assertNotIn(self.card, [c[-1] for c in self.calls[calls:] if "indexer-bin" in c])

    def _formattable(self, *cards):
        """Run status over a started project holding `cards`; True when it says the card may be formatted."""
        self.go(apply=True)
        path = os.path.join(self.cfg["work_root"], "demo", "project.json")
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        st["cards"] = list(cards)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        lines = []
        project.status(self.cfg, "demo", say=lines.append)
        line = [x for x in lines if x.startswith("may the card be formatted")][0]
        return line.startswith("may the card be formatted: yes")

    def _offsite(self, card, utc=None):
        # a check time after the record was written; not far future: card._record_newer distrusts that
        utc = utc or (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(card + ".card.json", encoding="utf-8") as f:
            cid = json.load(f)["card_id"]
        Path(card + ".offsite.txt").write_text(f"card_id {cid}\nremote b2:bucket\nchecked_utc {utc}\n")

    def _second_card(self):
        other = self.card.replace("CAMA-000000", "CAMA-111111")
        shutil.copytree(self.card, other)
        for ext in (".card.json", ".SHA256SUMS"):
            if os.path.exists(self.card + ext):
                shutil.copy(self.card + ext, other + ext)
        return other

    def format_line(self):
        lines = []
        self.assertEqual(project.status(self.cfg, "demo", say=lines.append), 0)
        return next(line for line in lines if line.startswith("may the card be formatted:"))

    def test_status_rehashes_a_proved_copy_and_refuses_changes_loss_and_unreadable_media(self):
        self.go(apply=True)
        self._offsite(self.card)
        clip = Path(self.card, "DCIM", "A001.mov")
        self.assertIn(": yes", self.format_line())
        with mock.patch.object(project.rpcard, "sha256_file", side_effect=PermissionError("read denied")):
            self.assertIn("no, ", self.format_line())
        with mock.patch("os.scandir", side_effect=PermissionError("folder denied")):
            self.assertIn("folder denied", self.format_line())
        clip.write_bytes(b"y" * clip.stat().st_size)
        self.assertIn("differ from SHA256SUMS", self.format_line())
        clip.unlink()
        self.assertIn("listed but missing", self.format_line())

    def test_status_refuses_missing_empty_or_malformed_sums_and_invalid_record(self):
        self.go(apply=True)
        self._offsite(self.card)
        sums = Path(self.card + ".SHA256SUMS")
        original = sums.read_bytes()
        sums.unlink()
        self.assertIn(": no,", self.format_line())
        for data in (b"", original + b"bad line\n"):
            sums.write_bytes(data)
            self.assertIn(": no,", self.format_line())
        sums.write_bytes(original)
        rec = self.record()
        rec["cam"] = "!"
        Path(self.card + ".card.json").write_text(json.dumps(rec))
        self.assertIn("cam must be", self.format_line())
        rec["clips"] = [None]
        Path(self.card + ".card.json").write_text(json.dumps(rec))
        self.assertIn(": no,", self.format_line())

    def test_an_earlier_card_is_rechecked_even_when_the_last_card_is_clean(self):
        other = self._second_card()
        self.go(apply=True)
        self._offsite(self.card)
        self.assertEqual(project.run_cmd(project.module("card", "set", other, "--squeeze", "1", "--apply"))[0], 0)
        self.go(card=other, apply=True)
        self._offsite(other)
        self.assertEqual(self.state()["steps"]["ask"]["status"], "waiting")
        self.assertIn(": yes", self.format_line())
        Path(self.card, "DCIM", "A002.mov").unlink()
        self.assertIn("listed but missing", self.format_line())

    def test_detect_must_finish_before_status_can_say_yes(self):
        real = self.fake

        def incomplete(argv, **kw):
            if "rpresolve.cmd_detect" in argv:
                return 0, json.dumps([{"path": argv[3], "profile": "ok"}]), ""
            return real(argv, **kw)

        with mock.patch.object(project, "RUN", incomplete):
            self.assertIn("did not report every", self.go(apply=True)[1])
        self._offsite(self.card)
        self.assertIn("no, identify incomplete", self.format_line())
        self.go(apply=True)
        self.assertIn(": yes", self.format_line())

    def test_second_card_and_resuming_either_card_keep_first_cards_corruption_and_questions(self):
        other = self._second_card()
        bad = os.path.join(self.card, "DCIM", "A001.mov")
        self.profiles[bad] = "corrupt"
        self.profiles[os.path.join(other, "DCIM", "A002.mov")] = "ok"
        self.go(apply=True)
        first = self.state()["open"]
        self._offsite(self.card)
        self.assertIn("corrupt", self.format_line())
        for card in (other, self.card, other):
            self.go(card=card, apply=True)
            self._offsite(other)
            st = self.state()
            self.assertEqual(st["card_state"][self.card]["open"], first)
            self.assertEqual(st["card_state"][other]["detect_review"], [])
            self.assertEqual(st["detect_corrupt"], [bad])
            self.assertIn("profile A002.mov", st["open"])
            self.assertIn("corrupt A001.mov", st["open"])
            self.assertEqual(sum(q.startswith("squeeze ") for q in st["open"]), 4)
            self.assertIn(bad, self.format_line())
        with self.assertRaisesRegex(project.ProjectError, "corrupt"):
            project.answer(self.cfg, "demo", True, profile="HLG", clips=("A001.mov",))
        project.answer(self.cfg, "demo", True, profile="Normal", say=lambda m: None)
        self.go(apply=True)
        self.assertNotIn("profile A002.mov", self.state()["open"])
        self.assertIn("corrupt A001.mov", self.state()["open"])
        self.assertNotIn("profile", project.rpcard.load(other)["answers"])

    def test_legacy_detection_is_preserved_for_one_card_and_rechecked_for_several(self):
        other = self._second_card()
        self.profiles[os.path.join(self.card, "DCIM", "A001.mov")] = "corrupt"
        self.go(apply=True)
        self._offsite(self.card)
        path = project.state_path(self.cfg, "demo")
        st = self.state()
        del st["card_state"]
        project.write_state(path, st)
        self.assertIn("corrupt", self.format_line())
        self.go(card=other, apply=True)
        self.assertIn("corrupt A001.mov", self.state()["open"])
        st = self.state()
        st.update(st.pop("card_state")[other])  # simulate a last-card-only project file
        project.write_state(path, st)
        self._offsite(other)
        self.assertIn("no, identify incomplete", self.format_line())
        self.go(card=other, apply=True)
        self.assertIn("no, identify incomplete", self.format_line())
        self.go(apply=True)
        self.assertIn("corrupt", self.format_line())
        self.assertNotIn("legacy_open", self.state())

    def test_status_formats_only_when_every_card_is_safe(self):
        self._offsite(self.card)
        self.assertTrue(self._formattable(self.card))

    def test_status_refuses_format_without_offsite_or_cards(self):
        self.assertFalse(self._formattable(self.card))
        self.assertFalse(self._formattable())

    def test_status_refuses_format_when_the_record_is_stale(self):
        self._offsite(self.card, "2001-01-01T00:00:00Z")  # the record was written after this check
        self.assertFalse(self._formattable(self.card))

    def test_status_refuses_format_when_any_card_fails_not_just_the_last(self):
        other = self._second_card()
        self._offsite(self.card)
        for order in ((self.card, other), (other, self.card)):  # the unsafe one first, then last
            self.assertFalse(self._formattable(*order))

    def test_status_refuses_format_for_an_unreadable_card(self):
        self._offsite(self.card)
        self.assertFalse(self._formattable(self.card, self.card + "-missing"))

    def test_config_error_lists_the_footage_index_key(self):
        p = os.path.join(self.dir, "c.json")
        Path(p).write_text(json.dumps({"work_roots": "/w"}))
        with self.assertRaisesRegex(project.ProjectError, "footage_index"):
            project.load_config(p)

    def test_an_explicit_config_is_checked_before_writes_and_reaches_every_child(self):
        # the environment outranks the file (FOOTAGE_ROOTS); other suites in this run set it
        mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith("FOOTAGE_")}, clear=True).start()
        p = os.path.join(self.dir, "c.json")
        bad = {"work_root": self.dir, "footage_index": {"roots": [{"name": "Work", "mount": "~/w", "includes": ["Active/"]}]}}
        Path(p).write_text(json.dumps(bad))
        with self.assertRaisesRegex(project.ProjectError, "unknown key.*includes"):  # a typo would widen the root
            project.load_config(p)
        bad["footage_index"]["roots"][0] = {"name": "Work", "mount": "~/w", "skip_dirs": "("}
        Path(p).write_text(json.dumps(bad))
        with self.assertRaisesRegex(project.ProjectError, "skip_dirs"):
            project.load_config(p)
        Path(p).write_text(json.dumps({"work_root": self.dir, "footage_index": {"roots": [{"name": "Work", "mount": "~/w"}]}}))
        cfg = project.load_config(p)
        seen = []
        with mock.patch.object(project, "RUN", lambda argv, **kw: seen.append(kw.get("env")) or (0, "", "")):
            project.Chain(cfg, "demo", apply=True, say=lambda *a: None).cmd(["/bin/true"], env={"P": "1", project.CONFIG_ENV: "/elsewhere"})
        self.assertEqual(seen, [{"P": "1", project.CONFIG_ENV: os.path.abspath(p)}])

    def test_status_of_an_unknown_project_is_refused(self):
        with self.assertRaisesRegex(project.ProjectError, "run project start first"):
            project.status(self.cfg, "nothing", say=print)

    def test_config_file(self):
        p = os.path.join(self.dir, "c.json")
        Path(p).write_text(json.dumps({"work_root": "/w", "indexer": {"argv": ["~/x", "-m", "y"], "env": {"P": "~/z"}}}))
        cfg = project.load_config(p, {"sheets_root": "/s"})
        self.assertEqual((cfg["work_root"], cfg["sheets_root"], cfg["landing_root"]), ("/w", "/s", None))
        argv, env = project.indexer_command(cfg)
        self.assertEqual(argv[1:], ["-m", "y"])
        self.assertTrue(argv[0].startswith("/") and env["P"].startswith("/"))
        Path(p).write_text(json.dumps({"work_roots": "/w"}))
        with self.assertRaisesRegex(project.ProjectError, "unknown key"):
            project.load_config(p)
        Path(p).write_text(json.dumps({"work_root": "/w", "no_lens_squeeze": {"factor": 1.5, "from": "2030-01-02"}}))
        self.assertEqual(project.load_config(p)["work_root"], "/w")  # squeeze reads that key; project lets it be

    def test_the_example_config_loads(self):
        cfg = project.load_config(str(HERE.parent / "project.example.json"))
        self.assertTrue(cfg["work_root"])


class Build(unittest.TestCase):
    """The last stretch: three recorded answers, then one build that calls each tool in order."""

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="project-build-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = project.load_config(None, {"work_root": self.dir})
        self.manifest = os.path.join(self.dir, "m.json")
        Path(self.manifest).write_text(json.dumps({"effects": [
            {"span_index": 3, "effect": "zoom-push", "params": {"x": 1}}]}))
        self.calls, self.exist = [], False
        self.addCleanup(mock.patch.stopall)
        # the destination's render folder, as queue_render reads it: an overlay outside the repo
        overlay = os.path.join(self.dir, "overlay.json")
        Path(overlay).write_text(json.dumps({"destinations": {"client_master": {"target_dir": self.dir}}}))
        mock.patch.dict(os.environ, {"RPRESOLVE_CONFIG": overlay}).start()
        mock.patch.object(project, "CALL", self.fake).start()
        from rpresolve.mcp.session import ResolveSession
        self.resolve = mock.Mock()
        self.live = self.resolve.GetProjectManager.return_value.GetCurrentProject.return_value
        self.live.GetName.return_value = "Demo Project"
        self.live.GetUniqueId.return_value = "id-1"
        mock.patch.dict(os.environ, {"RPRESOLVE_MCP_NO_RESOLVE": "0"}).start()
        mock.patch.object(project, "_SESSION", ResolveSession(connect=lambda: self.resolve)).start()
        self.path = Path(project.state_path(self.cfg, "demo"))
        self.out = []

    def fake(self, tool, args):
        self.calls.append((tool, args))
        if tool != "assemble_timeline" and not (self.exist or any(c[0] == "assemble_timeline" and not c[1]["dry_run"]
                                                                   for c in self.calls)):
            raise ValueError("no such timeline")
        if args["dry_run"] is False and args.get("plan_sha") != "sha-" + tool:
            raise AssertionError("real run without its own plan_sha")
        r = {"summary": f"{tool} summary", "plan_sha": "sha-" + tool, "results": [{"ok": True}]}
        if tool == "assemble_timeline":
            r.update(timeline=args["name"], plan={"track": 2}, problems=[])
        if tool == "queue_render":
            r.update(job={"JobId": "j1"}, exit_status=0)
        return r

    def answer(self, **kw):
        project.answer(self.cfg, "demo", True, say=self.out.append, **kw)

    def answers(self):
        self.answer(shape="3840x1608", resolve_project="Demo Project")
        self.answer(look="/luts/look.cube")
        self.answer(destination="client_master", name_parts=["client=Acme", "slug=demo-cut"])

    def build(self, apply=False, manifest="given", piece=None):
        self.out.clear()
        project.build(self.cfg, "demo", self.manifest if manifest == "given" else manifest, apply=apply,
                      say=self.out.append, piece=piece)
        return "\n".join(self.out)

    def status(self):
        out = []
        project.status(self.cfg, "demo", say=out.append)
        return "\n".join(out)

    def renders(self):
        return os.path.join(self.dir, "demo", "renders")

    def test_resolved_captures_the_live_project_and_rejects_a_same_name_different_id(self):
        self.answer(resolved=True)
        self.answers()  # repeating the name must keep the id
        st = json.loads(self.path.read_text())
        self.assertEqual(st["resolve_project"], {"name": "Demo Project", "id": "id-1"})
        self.assertEqual(st["steps"]["resolve"]["status"], "done")
        self.live.GetUniqueId.return_value = "another"
        for apply in (False, True):
            with self.assertRaisesRegex(project.ProjectError, "expected id-1"):
                self.build(apply=apply)
        self.assertEqual(self.calls, [])
        self.assertEqual(st, json.loads(self.path.read_text()))

    def test_wrong_name_stops_before_a_folder_music_copy_or_tool_call(self):
        self.answers()
        packet, _ = self.packet()
        self.answer(music=(packet, "B", None))
        os.environ.pop("RPRESOLVE_CONFIG")
        self.live.GetName.return_value = "Unrelated"
        with self.assertRaisesRegex(project.ProjectError, "Unrelated.*expected 'Demo Project'"):
            self.build(apply=True)
        self.assertFalse(os.path.exists(self.renders()))
        self.assertFalse((self.path.parent / "builds").exists())
        self.assertEqual(self.calls, [])

    def test_offline_pin_dry_run_replace_and_unpinned_legacy_build(self):
        with mock.patch.dict(os.environ, {"RPRESOLVE_MCP_NO_RESOLVE": "1"}):
            with self.assertRaisesRegex(project.ProjectError, "--resolve-project"):
                self.answer(resolved=True)
            with self.assertRaisesRegex(project.ProjectError, "nonempty"):
                self.answer(resolve_project="   ")
            with self.assertRaisesRegex(project.ProjectError, "needs --resolve-project"):
                self.answer(resolve_project_id="id-1")
            project.answer(self.cfg, "demo", False, resolve_project="Other", say=self.out.append)
            self.assertFalse(self.path.exists())
            self.answer(resolve_project="Other")
            with self.assertRaisesRegex(project.ProjectError, "--replace"):
                self.answer(resolve_project="Demo Project")
            self.answer(resolve_project="Demo Project", resolve_project_id="id-1", replace=True)
            self.answers()
            self.assertIn("Demo Project (id id-1)", self.status())
        st = json.loads(self.path.read_text())
        del st["resolve_project"]
        self.path.write_text(json.dumps(st))
        with self.assertRaisesRegex(project.ProjectError, "--resolve-project"):
            self.build(apply=True)
        self.assertEqual(self.calls, [])
        self.resolve.GetProjectManager.assert_not_called()

    def test_cli_explicit_name_and_id_are_recorded_only_by_answer(self):
        env = {project.CONFIG_ENV: "", "RPRESOLVE_MCP_NO_RESOLVE": "1"}
        args = ["demo", "--work-root", self.dir, "--resolve-project", "Demo Project",
                "--resolve-project-id", "id-1", "--apply"]
        for action, rc in (("answer", 0), ("build", 1)):
            got, _, err = project.run_cmd(project.module("project", action, *args), env=env)
            self.assertEqual(got, rc, err)
            if rc:
                self.assertIn("pin the Resolve target with project answer", err)
        self.assertEqual(json.loads(self.path.read_text())["resolve_project"], {"name": "Demo Project", "id": "id-1"})

    def test_two_pieces_keep_separate_manifests_timelines_and_jobs_even_on_a_failed_rebuild(self):
        self.answers()
        packet, _ = self.packet()
        for piece, shape, start in (("horizontal", "1920x1080", 1), ("vertical", "1080x1920", 9)):
            self.answer(piece=piece, shape=shape, music=(packet, "B", start),
                        destination="client_master", name_parts=["client=Acme", "slug=" + piece])

        def queue(tool, args):
            r = self.fake(tool, args)
            if tool == "queue_render":
                r["job"]["JobId"] = args["name"]["slug"] + "-job"
            return r

        with mock.patch.object(project, "CALL", queue):
            for piece in ("horizontal", "vertical"):
                self.build(piece=piece, apply=True)
        built = json.loads(self.path.read_text())["built"]
        sent = [a["manifest"] for t, a in self.calls if t == "assemble_timeline" and not a["dry_run"]]
        for i, piece in enumerate(("horizontal", "vertical")):
            self.assertEqual(built[piece], {"timeline": piece + " [auto]", "job": piece + "-job"})
            self.assertEqual(Path(sent[i]), self.path.parent / "builds" / piece / "build-manifest.json")
            self.assertEqual(json.loads(Path(sent[i]).read_text())["music"]["in"], (1, 9)[i])
            self.assertIn(piece + "-job", self.status())

        def fail(tool, args):
            if tool == "queue_render":
                raise ValueError("queue failed")
            return self.fake(tool, args)

        with mock.patch.object(project, "CALL", fail), self.assertRaisesRegex(project.ProjectError, "queue failed"):
            self.build(piece="vertical", apply=True)
        after = json.loads(self.path.read_text())["built"]
        self.assertEqual(after["horizontal"], built["horizontal"])
        self.assertEqual(after["vertical"], {"timeline": "vertical [auto]"})
        self.assertIn("vertical [auto], job not queued", self.status())

    def test_dual_preserves_music_checks_effects_and_each_job(self):
        self.answers()
        ledger, exclude = self.picked()
        packet, _ = self.packet()
        self.answer(piece="teaser", music=(packet, "B", 7))

        def queue(tool, args):
            r = self.fake(tool, args)
            if tool == "queue_render":
                r["job"]["JobId"] = args["destination"] + "-job"
            return r

        with mock.patch.object(project, "CALL", queue):
            project.build_dual(self.cfg, "demo", piece="teaser", vertical_destination="social_9x16_music",
                               apply=True, say=self.out.append)
        built = json.loads(self.path.read_text())["built"]
        real = [(t, a) for t, a in self.calls if not a["dry_run"]]
        self.assertEqual({a["project_id"] for t, a in real}, {"id-1"})
        self.assertEqual([t for t, a in real].count("apply_effect"), 2)
        assembled = [a for t, a in real if t == "assemble_timeline"]
        self.assertEqual([(a["width"], a["height"]) for a in assembled], [(3840, 1608), (1080, 1920)])
        for i, key in enumerate(("teaser", "teaser@9x16")):
            a = assembled[i]
            self.assertEqual((a["ledger"], a["exclude"]), (ledger, exclude))
            path = self.path.parent / "builds" / key / "build-manifest.json"
            self.assertEqual(Path(a["manifest"]), path)
            self.assertEqual(json.loads(path.read_text())["music"]["in"], 7)
            self.assertEqual(built[key], {"timeline": a["name"],
                                         "job": ("client_master-job", "social_9x16_music-job")[i]})
        self.assertNotIn("music", json.loads(Path(self.manifest).read_text()))
        self.assertIn("social_9x16_music-job", self.status())

    def test_dual_checks_vertical_before_any_resolve_write(self):
        self.answers()
        for dest, crops in (("unknown", None), ("client_master", None), ("social_9x16_music", "absent"),
                            (None, "absent")):
            with self.subTest(dest=dest), self.assertRaises(project.ProjectError):
                project.build_dual(self.cfg, "demo", self.manifest, apply=True, say=self.out.append,
                                   vertical_destination=dest, vertical_crops=crops)
        self.assertFalse(self.calls)
        self.assertNotIn("built", json.loads(self.path.read_text()))

    def test_dual_crops_duplicate_the_montage_and_preserve_master_on_companion_queue_failure(self):
        self.answers()
        crops = self.path.parent / "crops.json"
        crops.write_text("{}")

        def apply(tool, args):
            r = self.fake(tool, args)
            if tool == "vertical_apply":
                r["create"] = True
            if tool == "queue_render" and args["destination"] == "social_9x16_music":
                raise ValueError("queue failed")
            return r

        with mock.patch.object(project, "CALL", apply), self.assertRaisesRegex(project.ProjectError, "queue failed"):
            project.build_dual(self.cfg, "demo", self.manifest, apply=True, say=self.out.append,
                               vertical_destination="social_9x16_music", vertical_crops=str(crops))
        built = json.loads(self.path.read_text())["built"]
        self.assertEqual(built["@project"], {"timeline": "demo [auto]", "job": "j1"})
        self.assertEqual(built["@project@9x16"], {"timeline": "demo 9x16 [auto]"})
        real = [(t, a) for t, a in self.calls if not a["dry_run"]]
        self.assertEqual([t for t, a in real].count("apply_effect"), 1)
        self.assertEqual(real[-1][0], "vertical_apply")
        self.assertEqual(real[-1][1]["track"], 2)
        self.assertEqual(real[-1][1]["source_timeline"], "demo [auto]")

    def test_unscoped_legacy_build_survives_and_piece_paths_are_validated(self):
        self.answers()
        st = json.loads(self.path.read_text())
        st["built"] = {"timeline": "old", "job": "old-id"}
        st["pieces"] = {"../escape": {}}
        self.path.write_text(json.dumps(st))
        with self.assertRaisesRegex(project.ProjectError, "a piece is a slug"):
            self.build(piece="../escape", apply=True)
        del st["pieces"]
        self.path.write_text(json.dumps(st))
        self.build(apply=True)
        built = json.loads(self.path.read_text())["built"]
        self.assertEqual(built["@legacy"], st["built"])
        self.assertEqual(built["@project"], {"timeline": "demo [auto]", "job": "j1"})

    def test_a_destination_with_no_target_dir_renders_under_the_work_root(self):
        self.answers()
        os.environ.pop("RPRESOLVE_CONFIG")
        text = self.build()
        want = self.renders()
        self.assertIn(f"render folder: {os.path.join(want, 'client_master')}", text)
        self.assertFalse(os.path.exists(want))  # a dry run makes nothing
        self.assertIn(f"{os.path.join(want, 'client_master')}", self.status())
        self.assertEqual([t for t, _ in self.calls], ["assemble_timeline", "apply_effect", "apply_grade", "apply_grade"])
        self.assertIn("not checkable until", text)
        self.build(apply=True)
        self.assertTrue(os.path.isdir(want))
        self.assertEqual(self.calls[-1][1]["target_dir"], want)

    def test_a_configured_target_dir_wins(self):
        self.answers()
        text = self.build(apply=True)
        self.assertIn(f"render folder: {os.path.join(self.dir, 'client_master')}", text)
        self.assertNotIn("target_dir", self.calls[-1][1])
        self.assertFalse(os.path.exists(self.renders()))

    def test_bad_name_parts_are_refused_before_any_step(self):
        self.answer(shape="3840x1608")
        self.answer(look="/luts/look.cube")
        self.answer(destination="client_master", name_parts=["client=Acme"])
        os.environ.pop("RPRESOLVE_CONFIG")  # the default folder skips queue_render in a dry run
        for apply in (False, True):
            with self.assertRaisesRegex(project.ProjectError, "nothing was built.*missing slug"):
                self.build(apply=apply)
        self.assertEqual(self.calls, [])

    def test_the_render_folder_is_made_before_the_assemble_and_a_file_in_its_way_stops_it(self):
        self.answers()
        os.environ.pop("RPRESOLVE_CONFIG")
        self.build(apply=True)
        self.assertTrue(os.path.isdir(self.renders()))
        self.calls.clear()
        shutil.rmtree(self.renders())
        Path(self.renders()).write_text("a file")
        with self.assertRaisesRegex(project.ProjectError, "nothing was built: cannot make the render folder"):
            self.build(apply=True)
        self.assertEqual(self.calls, [])

    def test_two_pieces_that_render_to_one_file_are_refused(self):
        self.answers()
        self.answer(piece="second-cut", destination="client_master", name_parts=["client=Acme", "slug=demo-cut"])
        with self.assertRaisesRegex(project.ProjectError, "piece 'second-cut' renders to the same file"):
            self.build()
        self.assertEqual(self.calls, [])

    def picked(self):
        ledger, exclude = os.path.join(self.dir, "drafts.json"), os.path.join(self.dir, "exclude.json")
        Path(ledger).write_text("{}")
        Path(exclude).write_text("{}")
        self.answer(pick=(self.manifest, ledger, exclude, "plan-b"))
        return ledger, exclude

    def test_the_build_reads_the_pick_with_its_ledger_and_exclude_list(self):
        self.answers()
        with self.assertRaisesRegex(project.ProjectError, "--pick MANIFEST"):
            self.build(manifest=None)
        with self.assertRaisesRegex(project.ProjectError, "go with --pick"):
            self.answer(pick=(None, self.manifest, None, None))
        ledger, exclude = self.picked()
        self.build(manifest=None)
        sent = self.calls[0][1]
        self.assertEqual((sent["manifest"], sent["ledger"], sent["draft"], sent["exclude"]),
                         (self.manifest, ledger, "plan-b", exclude))
        other = os.path.join(self.dir, "other.json")
        Path(other).write_text(json.dumps({"effects": []}))
        self.calls.clear()
        self.build(manifest=other)  # another manifest: the exclude list holds, the pick's ledger does not
        self.assertEqual(self.calls[0][1]["exclude"], exclude)
        self.assertNotIn("ledger", self.calls[0][1])
        with self.assertRaisesRegex(project.ProjectError, "already recorded"):
            self.answer(pick=(other, None, None, None))

    def test_a_second_piece_records_only_what_differs(self):
        self.answers()
        self.answer(piece="second-cut", destination="client_master", name_parts=["client=Acme", "slug=second-cut"])
        with self.assertRaisesRegex(project.ProjectError, "already recorded"):
            self.answer(piece="second-cut", destination="client_master", name_parts=["client=Acme"])
        self.build(apply=True, piece="second-cut")
        real = [(t, a) for t, a in self.calls if not a["dry_run"]]
        self.assertEqual(real[0][1]["width"], 3840)  # the project's shape
        self.assertEqual(real[0][1]["name"], "second-cut [auto]")
        self.assertEqual(real[-1][1]["name"], {"client": "Acme", "slug": "second-cut"})
        self.assertIn("recorded for piece second-cut: destination", self.status())
        with self.assertRaisesRegex(project.ProjectError, "no answers recorded for piece 'third'"):
            self.build(piece="third")

    def test_status_shows_answers_as_recorded_and_stops_asking_for_them(self):
        pk, root = self.packet()
        Path(root, "library.json").write_text("{}")
        self.answer(shape="3840x1608")
        self.assertIn("project answer SLUG", self.status())
        self.assertIn("music (optional)", self.status())
        self.answer(look="/luts/look.cube")
        self.answer(destination="client_master", name_parts=["client=Acme", "slug=demo-cut"])
        self.answer(music=(pk, "B", None), resolve_project="Demo Project")
        text = self.status()
        self.assertIn('recorded: shape: {"width": 3840, "height": 1608}', text)
        self.assertNotIn("open: ", text)
        self.assertNotIn("project answer SLUG", text)  # step 8 now names only the build
        self.assertIn("next: project build SLUG", text)
        self.assertNotIn("music (optional)", text)
        self.assertIn("next: write the shot list", text)
        self.answer(pick=(self.manifest, None, None, None))
        self.assertNotIn("next: write the shot list", self.status())  # the pick ends step 7's hand work

    def test_refuses_naming_what_is_missing(self):
        self.answer(shape="3840x1608")
        with self.assertRaisesRegex(project.ProjectError, "look.*destination"):
            self.build()
        self.assertEqual(self.calls, [])

    def test_an_answer_is_recorded_once_with_who_and_when(self):
        self.answers()
        st = json.load(open(os.path.join(self.dir, "demo", "project.json")))
        self.assertEqual(st["answers"]["shape"]["width"], 3840)
        self.assertEqual(st["answers"]["destination"]["name"], {"client": "Acme", "slug": "demo-cut"})
        self.assertTrue(st["answers"]["look"]["by"] and st["answers"]["look"]["at"])
        with self.assertRaisesRegex(project.ProjectError, "already recorded"):
            self.answer(shape="1920x1080")

    def test_a_bad_answer_records_none_of_the_others(self):
        with self.assertRaisesRegex(project.ProjectError, "KEY=VALUE"):
            self.answer(shape="3840x1608", destination="client_master", name_parts=["client"])
        state = os.path.join(self.dir, "demo", "project.json")
        self.assertFalse(os.path.exists(state) and "answers" in json.load(open(state)))
        self.answer(shape="3840x1608", destination="client_master", name_parts=["client=Acme"])

    def test_status_lists_open_answers(self):
        self.answer(shape="3840x1608")
        out = []
        project.status(self.cfg, "demo", say=out.append)
        text = "\n".join(out)
        self.assertIn("open: look", text)
        self.assertIn("open: destination", text)
        self.assertNotIn("open: delivery shape", text)

    def test_dry_run_prints_one_plan_and_writes_nothing(self):
        self.answers()
        before = open(os.path.join(self.dir, "demo", "project.json")).read()
        text = self.build()
        self.assertIn("assemble_timeline summary", text)
        self.assertIn("not checkable until 'demo [auto]' is built", text)
        self.assertTrue(all(c[1]["dry_run"] for c in self.calls))
        self.assertEqual(open(os.path.join(self.dir, "demo", "project.json")).read(), before)

    def test_apply_runs_in_order_each_with_its_own_sha_and_records_the_job(self):
        self.answers()
        self.build(apply=True)
        for _, args in self.calls:
            self.assertEqual((args["project"], args["project_id"]), ("Demo Project", "id-1"))
        real = [(t, a) for t, a in self.calls if not a["dry_run"]]
        self.assertEqual([t for t, _ in real], ["assemble_timeline", "apply_effect", "apply_grade",
                                                "apply_grade", "queue_render"])
        self.assertEqual(real[0][1]["width"], 3840)
        self.assertEqual(real[1][1]["spans"], [3])
        self.assertEqual([a["track"] for t, a in real if t == "apply_grade"], [1, 2])
        self.assertEqual(real[-1][1]["name"], {"client": "Acme", "slug": "demo-cut"})
        out = []
        project.status(self.cfg, "demo", say=out.append)
        self.assertTrue(any(l.startswith("9. ") and "queued" in l and "waiting for a person" in l for l in out))

    def packet(self, letter="B"):
        """A music root with one track and a candidates packet whose letter B stands for it."""
        root = os.path.join(self.dir, "lib")
        os.makedirs(os.path.join(root, "a"))
        Path(root, "a", "tone one.wav").write_bytes(b"x")
        pk = os.path.join(self.dir, "pk")
        os.makedirs(pk)
        Path(pk, "key.json").write_text(json.dumps({"in": 4, "options": {"B": {"path": "a/tone one.wav"}}}))
        self.cfg["music_root"] = root
        return pk, root

    def test_a_music_pick_goes_into_a_copy_of_the_manifest(self):
        self.answers()
        pk, root = self.packet()
        self.answer(music=(pk, "b", None))
        st = json.load(open(os.path.join(self.dir, "demo", "project.json")))
        self.assertEqual(st["answers"]["music"]["path"], os.path.join(root, "a", "tone one.wav"))
        self.assertEqual(st["answers"]["music"]["in"], 4.0)
        with self.assertRaisesRegex(project.ProjectError, "already recorded"):
            self.answer(music=(pk, "B", None))
        text = self.build(apply=True)
        sent = self.calls[0][1]["manifest"]
        self.assertEqual(sent, os.path.join(self.dir, "demo", "builds", "@project", "build-manifest.json"))
        self.assertEqual(json.load(open(sent))["music"], {"path": os.path.join(root, "a", "tone one.wav"), "in": 4.0})
        self.assertNotIn("music", json.load(open(self.manifest)))  # the picked manifest is untouched
        self.assertIn("music:", text)

    def test_a_manifest_with_its_own_music_and_a_pick_is_refused(self):
        self.answers()
        pk, _ = self.packet()
        self.answer(music=(pk, "B", None))
        Path(self.manifest).write_text(json.dumps({"music": {"path": "/m/own.wav", "in": 0}}))
        for apply in (False, True):
            with self.assertRaisesRegex(project.ProjectError, r"own\.wav.*tone one\.wav.*--clear-music"):
                self.build(apply=apply)
        self.assertEqual(self.calls, [])
        self.answer(clear_music=True)
        self.assertEqual(self.calls, [])
        self.assertNotIn("music", json.load(open(os.path.join(self.dir, "demo", "project.json")))["answers"])
        self.build()
        self.assertEqual(self.calls[0][1]["manifest"], self.manifest)  # the manifest's own music stands

    def test_a_piece_clears_the_projects_pick_for_itself_only(self):
        self.answers()
        pk, _ = self.packet()
        self.answer(music=(pk, "B", None))
        self.answer(piece="second-cut", destination="client_master", name_parts=["client=Acme", "slug=second-cut"])
        Path(self.manifest).write_text(json.dumps({"music": {"path": "/m/own.wav", "in": 0}}))
        with self.assertRaisesRegex(project.ProjectError, r"project answer demo --piece second-cut --clear-music"):
            self.build(piece="second-cut")
        self.answer(piece="second-cut", clear_music=True)
        self.build(piece="second-cut")  # the manifest's own music stands for the piece
        self.assertEqual(self.calls[0][1]["manifest"], self.manifest)
        st = json.load(open(os.path.join(self.dir, "demo", "project.json")))
        self.assertIn("music", st["answers"])  # the project's pick is untouched

    def test_a_manifest_whose_music_is_the_pick_goes_ahead(self):
        self.answers()
        pk, root = self.packet()
        self.answer(music=(pk, "B", None))
        Path(self.manifest).write_text(json.dumps({"music": {"path": os.path.join(root, "a", "tone one.wav"), "in": 4}}))
        text = self.build()
        self.assertEqual(self.calls[0][1]["manifest"], self.manifest)
        self.assertNotIn("recorded pick goes in", text)

    def test_a_pieces_own_pick_keeps_the_projects_exclude_list(self):
        self.answers()
        ledger, exclude = self.picked()
        self.answer(piece="second-cut", destination="client_master", name_parts=["client=Acme", "slug=second-cut"])
        self.answer(piece="second-cut", pick=(self.manifest, None, None, None))
        self.build(piece="second-cut")
        self.assertEqual(self.calls[0][1]["exclude"], exclude)
        self.assertNotIn("ledger", self.calls[0][1])

    def test_clearing_a_pick_that_is_not_recorded_is_refused(self):
        with self.assertRaisesRegex(project.ProjectError, "no music pick"):
            self.answer(clear_music=True)

    def test_a_music_key_without_a_letter_is_refused(self):
        pk, _ = self.packet()
        with self.assertRaisesRegex(project.ProjectError, "needs both"):
            self.answer(music=(pk, None, None))

    def test_a_dry_run_build_leaves_no_file_beside_the_state(self):
        self.answers()
        pk, _ = self.packet()
        self.answer(music=(pk, "B", None))
        self.build()
        self.assertFalse(os.path.exists(os.path.join(self.dir, "demo", "builds")))
        self.assertFalse(os.path.exists(os.path.dirname(self.calls[0][1]["manifest"])))  # temp copy removed

    def test_a_letter_the_packet_does_not_hold_is_refused(self):
        pk, _ = self.packet()
        with self.assertRaisesRegex(project.ProjectError, "no key.json with letter C"):
            self.answer(music=(pk, "C", None))

    def test_a_dry_run_refusal_other_than_the_missing_timeline_is_reported(self):
        self.answers()
        orig = self.fake

        def no_folder(tool, args):
            if tool == "queue_render":
                raise ValueError("no target folder: give one")
            return orig(tool, args)
        mock.patch.object(project, "CALL", no_folder).start()
        with self.assertRaisesRegex(project.ProjectError, "queue_render: no target folder"):
            self.build()

    def test_first_failure_stops(self):
        self.answers()
        orig = self.fake

        def boom(tool, args):
            if tool == "apply_effect":
                raise ValueError("refused")
            return orig(tool, args)
        mock.patch.object(project, "CALL", boom).start()
        with self.assertRaisesRegex(project.ProjectError, "apply_effect: refused"):
            self.build(apply=True)
        self.assertNotIn("queue_render", [c[0] for c in self.calls])


if __name__ == "__main__":
    unittest.main()
