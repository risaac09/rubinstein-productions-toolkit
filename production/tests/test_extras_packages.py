"""
Tests for list_extras_packages and extras_package (rpresolve.resolve21), through the MCP server
against the shared Resolve fakes: a list that cannot be read is an error and never "none"; an
install names the package, its download size and that a person must agree; both calls only queue,
so the list read afterwards says what happened and a queued install is never called installed.

GetExtrasPackages ran on Resolve Studio 21.2.2 on 2026-12-25 and gave the fields the fakes give, every
package installed. The install and uninstall calls are the stub's and are not run live.

Run: /usr/bin/python3 -m unittest tests.test_extras_packages
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import REG, call  # noqa: E402
from rpresolve import api, resolve21, workflows  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402

LIST, TOOL = "list_extras_packages", "extras_package"


class EResolve(rf.Resolve):
    """A Resolve with the stub's Extras calls. `after` is what happens to the statuses with a
    call, on_call what it answers."""

    after, answer = None, True

    def __init__(self, project):
        super().__init__(project)
        self.status = {"Slate": "installed", "Speech": "notInstalled", "Faces": "downloading",
                       "Voices": "installing", "Languages": "notInstalled"}

    def GetExtrasPackages(self):
        return [{"name": n, "description": n + " model", "status": s, "progress": 0.25,
                 "downloadSize": 1500000000, "installedSize": 2000000}
                for n, s in self.status.items()]

    def _queue(self, call, name):
        rf.CALLS.append(("Resolve", call, (name,)))
        self.status.update(self.after or {})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def InstallExtrasPackage(self, name): return self._queue("InstallExtrasPackage", name)
    def UninstallExtrasPackage(self, name): return self._queue("UninstallExtrasPackage", name)


class Base(tpt.Base):
    def setUp(self):
        super().setUp()
        self.resolve = EResolve(self.project)
        pause = mock.patch.object(resolve21, "EXTRAS_WAIT_S", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def queued(self): return [c[1:] for c in rf.CALLS if "ExtrasPackage" in c[1]]

    def dry(self, action, name): return call(TOOL, {"action": action, "name": name}, self.resolve)

    def real(self, action, name):
        return self.run_tool(TOOL, {"action": action, "name": name})[1]


class TestList(Base):
    def read(self):
        return REG.get(LIST).handler({}, ToolContext(session=rf.Session(self.resolve)))

    def test_every_package_is_listed_as_resolve_gives_it(self):
        r = self.read()
        self.assertEqual((r["total"], r["rows"][1]), (5, {
            "name": "Speech", "status": "notInstalled", "progress": 0.25,
            "download_bytes": 1500000000, "installed_bytes": 2000000,
            "description": "Speech model"}))
        for part in ("1 installed (Slate)", "Speech, 1.50 GB to download",
                     "1 downloading (Faces, progress 0.25)"):
            self.assertIn(part, r["summary"])
        self.assertEqual(rf.CALLS, [])

    def test_a_list_that_was_not_read_is_an_error_and_an_empty_one_is_not(self):
        def dies():
            raise RuntimeError("gone")
        for answer, why in ((None, "no Resolve.GetExtrasPackages"), (dies, "RuntimeError: gone"),
                            (lambda: None, "no list"), (lambda: [{"name": "x"}], "no list"),
                            (lambda: [{"name": "", "status": "installed"}], "no list")):
            self.resolve.GetExtrasPackages = answer
            with self.assertRaisesRegex(api.ResolveAPIError, why):
                self.read()
            with self.assertRaisesRegex(api.ResolveAPIError, why):
                self.dry("install", "Speech")
        self.resolve.GetExtrasPackages = lambda: []
        self.assertEqual(self.read()["summary"], "0 Extras package(s): none")


class TestInstall(Base):
    def test_the_dry_run_names_the_size_and_asks_for_a_person(self):
        r = self.dry("install", "Speech")
        self.assertEqual((self.queued(), self.journal(), r["outcome"]), ([], [], None))
        for part in ("'Speech', 1.50 GB", "ASK A PERSON FIRST"):
            self.assertIn(part, r["summary"])
        self.assertIn("downloads 1.50 GB from the internet", r["warnings"][0])
        self.assertIn("A person must say yes", r["warnings"][0])
        self.assertIn("depends on", r["warnings"][1])
        for unknown in (None, 0, "big"):
            self.assertEqual(resolve21.size_text(unknown), "a size Resolve does not give")

    def test_a_queued_install_is_never_called_installed(self):
        for now in ("downloading", "installing"):
            self.resolve.status["Speech"], self.resolve.after = "notInstalled", {"Speech": now}
            r = self.real("install", "Speech")
            self.assertEqual((r["outcome"], r["status_now"], r["progress_now"], r["returned"],
                              r["exit_status"], r["leaks"]), ("queued", now, 0.25, True, 0, []))
            self.assertIn("NOT installed yet", r["summary"])
        self.assertEqual(self.queued(), [("InstallExtrasPackage", ("Speech",))] * 2)
        self.assertEqual(self.journal(), ["started", "finished"] * 2)
        self.assertNotIn("ExportProject", self.names())
        self.resolve.status["Speech"], self.resolve.after = "notInstalled", {"Speech": "installed"}
        r = self.real("install", "Speech")
        self.assertEqual((r["outcome"], r["exit_status"]), ("installed", 0))

    def test_the_list_decides_and_not_the_answer(self):
        r = self.real("install", "Speech")  # says True, and nothing shows
        self.assertEqual((r["outcome"], r["exit_status"]), ("unconfirmed", 2))
        self.assertIn("NOT CONFIRMED", r["summary"])
        for answer in (False, None, RuntimeError("offline")):
            self.resolve.answer = answer
            r = self.real("install", "Speech")
            self.assertEqual((r["outcome"], r["exit_status"]), ("not started", 1))
        self.assertIn("RuntimeError: offline", r["summary"])
        self.resolve.after = {"Speech": "downloading"}
        r = self.real("install", "Speech")
        self.assertEqual((r["outcome"], r["exit_status"]), ("queued", 0))

    def test_a_list_lost_after_the_call_is_not_a_failure_to_start(self):
        reads, answers = [], self.resolve.GetExtrasPackages

        def once_lost():
            reads.append(1)
            return answers() if len(reads) < 3 else None  # the dry run and the plan, then nothing
        self.resolve.GetExtrasPackages, self.resolve.answer = once_lost, False
        r = self.real("install", "Speech")
        self.assertEqual((r["outcome"], r["exit_status"], r["also_changed"]),
                         ("unconfirmed", 2, []))
        self.assertIn("answered no list", r["summary"])

    def test_the_list_is_read_until_it_shows_the_change(self):
        reads, answers = [], self.resolve.GetExtrasPackages

        def late():
            reads.append(1)
            if len(reads) == 5:
                self.resolve.status["Speech"] = "downloading"
            return answers()
        self.resolve.GetExtrasPackages = late
        self.assertEqual((self.real("install", "Speech")["outcome"], len(reads)), ("queued", 5))

    def test_what_comes_with_it_is_told_and_another_change_is_a_leak(self):
        self.resolve.after = {"Speech": "downloading", "Languages": "downloading",
                              "Faces": "installed"}
        r = self.real("install", "Speech")
        self.assertEqual((r["also_changed"], r["leaks"], r["exit_status"]), (
            [{"name": "Faces", "was": "downloading", "now": "installed"},
             {"name": "Languages", "was": "notInstalled", "now": "downloading"}], [], 0))
        self.assertIn("Languages went from notInstalled to downloading", r["summary"])
        self.resolve.status.update(Speech="notInstalled")
        self.resolve.after = {"Speech": "downloading", "Slate": "notInstalled"}
        r = self.real("install", "Speech")
        self.assertEqual((r["leaks"], r["exit_status"]), (["Slate"], 1))
        self.assertIn("NOT ASKED FOR: Slate", r["summary"])


class TestUninstall(Base):
    def test_a_removal_is_read_back_or_not_confirmed(self):
        dry = self.dry("uninstall", "Slate")
        self.assertIn("for every project", dry["warnings"][0])
        self.assertNotIn("DOWNLOADING", dry["summary"])
        r = self.real("uninstall", "Slate")  # queued, still reads installed
        self.assertEqual((r["outcome"], r["exit_status"]), ("unconfirmed", 2))
        self.resolve.after = {"Slate": "notInstalled"}
        r = self.real("uninstall", "Slate")
        self.assertEqual((r["outcome"], r["exit_status"]), ("not installed", 0))
        self.assertEqual(self.queued(), [("UninstallExtrasPackage", ("Slate",))] * 2)
        self.resolve.status["Slate"] = "installed"
        self.resolve.after = {"Slate": "notInstalled", "Speech": "downloading"}
        self.assertEqual(self.real("uninstall", "Slate")["leaks"], ["Speech"])

    def test_an_uninstall_during_a_download_says_it_cancels_it(self):
        dry = self.dry("uninstall", "Faces")
        self.assertIn("this cancels the download", dry["summary"])
        self.assertIn("CANCELS THE DOWNLOAD", dry["warnings"][0])

    def test_refusals(self):
        for action, name, why in (("install", "Gone", "no Extras package 'Gone'; .*'Slate'"),
                                  ("install", "slate", "no Extras package"),
                                  ("install", "Slate", "reads installed"),
                                  ("install", "Faces", "reads downloading"),
                                  ("install", "Voices", "reads installing"),
                                  ("uninstall", "Speech", "reads notInstalled"),
                                  ("uninstall", "Voices", "reads installing")):
            with self.assertRaisesRegex(workflows.Refused, why):
                self.dry(action, name)
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call(TOOL, {"action": "install", "name": "Speech", "dry_run": False}, self.resolve)
        with self.assertRaises(api.ProjectChanged):
            call(TOOL, {"action": "install", "name": "Speech", "project": "Other"}, self.resolve)
        twice = self.resolve.GetExtrasPackages() * 2
        self.resolve.GetExtrasPackages = lambda: twice
        with self.assertRaisesRegex(workflows.Refused, "2 packages are named"):
            self.dry("install", "Speech")
        self.assertEqual(self.queued(), [])

    def test_another_package_action_size_or_status_makes_the_plan_stale(self):
        dry = self.dry("install", "Speech")

        def stale(action="install", name="Speech"):
            with self.assertRaisesRegex(workflows.Refused, "plan changed"):
                call(TOOL, {"action": action, "name": name, "dry_run": False,
                            "plan_sha": dry["plan_sha"]}, self.resolve)
        stale(name="Languages")
        stale("uninstall", "Slate")
        bigger = [{**p, "downloadSize": 9e9} for p in self.resolve.GetExtrasPackages()]
        with mock.patch.object(self.resolve, "GetExtrasPackages", lambda: bigger, create=True):
            stale()
        dry = self.dry("uninstall", "Faces")  # a download to cancel, which has ended since
        self.resolve.status["Faces"] = "installed"
        stale("uninstall", "Faces")
        self.assertEqual(self.queued(), [])

    def test_it_is_marked_as_destructive_and_as_reaching_the_internet(self):
        marks = REG.get(TOOL).annotations
        self.assertTrue(marks["destructiveHint"] and marks["openWorldHint"])
        self.assertIn("get their yes", REG.get(TOOL).description)


if __name__ == "__main__":
    unittest.main()
