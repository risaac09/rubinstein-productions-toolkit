"""
Tests for the deliver-check approval row (--review-log). The check result is
stubbed as in test_deliver_ledger.py, so none of these need ffmpeg.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import argparse
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import cli, cmd_deliver_check, delivercheck as dc, reviewlog  # noqa: E402

NAME = "SW999_Test_01_example-clip_9x16.mp4"
COPY = "SW999_Test_01_example-clip_review.mp4"


def stub(path):
    return {"file": str(path), "destination": "youtube_16x9", "checks": [],
            "counts": {"PASS": 9, "FAIL": 0, "SKIP": 2}, "status": "pass"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class TestMontageStem(unittest.TestCase):
    """A montage name has no clip index: its stem is the client and slug, as a clip's is its
    name without aspect and extension. The first test fails on the old stem rule; the second is a
    guard that a longer slug stays another cut."""

    def find(self, name, copy):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / name
            path.write_bytes(b"deliverable")
            events = [(1, {"choice": "approve", "review_copy": copy,
                           "review_sha256": sha(b"review copy")})]
            return dc.find_approval(events, str(path))

    def test_the_review_copy_is_matched_by_the_client_and_slug(self):
        line, why = self.find("Client_example-montage_9x16.mp4",
                              "Client_example-montage_review.mp4")
        self.assertIsNotNone(line, why)

    def test_a_longer_slug_is_another_cut(self):
        line, why = self.find("Client_example-montage_9x16.mp4",
                              "Client_example-montage-v2_review.mp4")
        self.assertIsNone(line)


class TestMalformedSha(unittest.TestCase):
    """A hold that names the piece withdraws an approval whatever state its sha256 is in; an approval needs a sound one."""

    BAD = (sha(b"review copy")[:12], sha(b"review copy").upper(), sha(b"review copy") + " ", "", None)

    def find(self, *choices_and_shas):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / NAME
            path.write_bytes(b"deliverable")
            return dc.find_approval([(n, {"choice": c, "step": "gate", "review_copy": COPY, "review_sha256": s})
                                     for n, (c, s) in enumerate(choices_and_shas, 1)], str(path))

    def test_a_later_hold_withdraws(self):
        for bad in self.BAD:
            for answer in ("hold", None):
                with self.subTest(sha=bad, answer=answer):
                    line, why = self.find(("approve", sha(b"review copy")), (answer, bad))
                    self.assertIsNone(line)
                    self.assertIn(repr(answer), why)

    def test_a_master_that_is_its_own_review_copy_too(self):
        """Its name is not its stem plus an underscore. A damaged hold matches it by name; a sound line only by the file's own
        sha256, or two approved masters with one name in two folders would block each other."""
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "Client_example-film_master.mov"
            path.write_bytes(b"deliverable")
            line = {"step": "gate", "review_copy": path.name}
            approve = dict(line, choice="approve", review_sha256=sha(b"deliverable"))
            self.assertIsNotNone(dc.find_approval([(1, approve)], str(path))[0])
            for bad in self.BAD:
                with self.subTest(sha=bad):
                    self.assertIsNone(dc.find_approval([(1, approve), (2, dict(line, choice="hold", review_sha256=bad))], str(path))[0])
            for choice in ("approve", "hold"):
                twin = dict(line, choice=choice, review_sha256=sha(b"the other master"))
                self.assertIsNotNone(dc.find_approval([(1, approve), (2, twin)], str(path))[0], choice)

    def test_an_approval_after_it_stands(self):
        self.assertIsNotNone(self.find(("hold", "abc"), ("approve", sha(b"review copy")))[0])

    def test_an_approval_with_one_approves_nothing(self):
        for bad in self.BAD:
            with self.subTest(sha=bad):
                self.assertIsNone(self.find(("approve", bad))[0])
                self.assertIsNone(self.find(("hold", sha(b"review copy")), ("approve", bad))[0])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.f = self.d / "out" / NAME
        self.f.parent.mkdir()
        self.f.write_bytes(b"deliverable")
        self.copy = self.d / "review-copy" / COPY
        self.copy.parent.mkdir()
        self.copy.write_bytes(b"review copy")
        self.log = self.d / "proj" / "review" / "events.jsonl"

    def line(self, choice="approve", copy=COPY, review_sha=None, ts="2026-10-31T10:00:00Z"):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as fh:
            fh.write(json.dumps({"ts": ts, "project": "P-0001", "step": "gate", "options": {},
                                 "choice": choice, "device": "desktop", "review_copy": copy,
                                 "review_sha256": review_sha or sha(b"review copy")}) + "\n")

    def run_cmd(self, *extra):
        p = argparse.ArgumentParser()
        cmd_deliver_check.add_arguments(p)
        p.set_defaults(config=None)
        args = p.parse_args([str(self.f), "--dest", "youtube_16x9", *extra])
        out = io.StringIO()
        with mock.patch.object(dc, "check", return_value=stub(self.f)), contextlib.redirect_stdout(out):
            code = cmd_deliver_check.run(args)
        return code, out.getvalue()

    def row(self):
        return dc.approval_row(str(self.f), str(self.log), sha(b"deliverable"))[0]


class TestEarCheckRow(Case):
    """PRI-22: the ear check is a hand step. Nothing a machine writes passes it."""

    def ear(self, log=True, **kw):
        return dc.ear_check_row(str(self.f), str(self.log) if log else None, sha(b"deliverable"))

    def logline(self, step="sound", question="ear_check", choice="approve", copy=COPY, ts="2026-11-14T10:00:00Z", heard=None):
        heard = heard or sha(b"deliverable")
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as fh:
            fh.write(json.dumps({"ts": ts, "project": "P-0001", "step": step, "question": question,
                                 "options": {}, "choice": choice, "device": "desktop",
                                 "review_copy": copy, "review_sha256": heard}) + "\n")

    def test_owed_without_a_log(self):
        r = self.ear(log=False)
        self.assertEqual(r["status"], "WARN")
        self.assertIn("owed", r["found"])

    def test_owed_when_the_log_has_no_ear_line(self):
        self.line()                                # a gate approval is not an ear check
        self.logline(question="pace")              # nor is another sound answer
        self.assertEqual(self.ear()["status"], "WARN")

    def test_passes_only_on_a_logged_approve_for_the_file(self):
        self.logline()
        self.assertEqual(self.ear()["status"], "PASS")

    def test_a_later_hold_withdraws_it(self):
        self.logline()
        self.logline(choice="hold", ts="2026-11-14T11:00:00Z")
        self.assertEqual(self.ear()["status"], "WARN")

    def test_a_later_hold_on_a_sibling_aspect_withdraws_it(self):
        self.logline()
        self.logline(choice="hold", ts="2026-11-14T11:00:00Z", heard=sha(b"the 9x16 render"))
        self.assertEqual(self.ear()["status"], "WARN")

    def test_another_files_ear_check_does_not_count(self):
        self.logline(copy="SW999_Test_02_other_review.mp4", heard=sha(b"another file"))
        self.assertEqual(self.ear()["status"], "WARN")

    def test_a_sibling_aspect_was_not_heard(self):
        self.logline(heard=sha(b"the 16x9 render"))   # same house stem, other bytes
        r = self.ear()
        self.assertEqual(r["status"], "WARN")
        self.assertIn("owed", r["found"])

    def test_a_rewritten_deliverable_is_owed_again(self):
        self.logline()
        self.assertEqual(self.ear()["status"], "PASS")
        self.f.write_bytes(b"re-rendered with a new mix")
        r = dc.ear_check_row(str(self.f), str(self.log))  # sha read from the file itself
        self.assertEqual(r["status"], "WARN")

    def test_the_command_always_carries_the_row_and_stays_green(self):
        code, out = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertIn("ear_check", out)

    def test_the_mcp_tool_carries_the_owed_row_too(self):
        from rpresolve.mcp import schema, server
        from rpresolve.mcp.registry import ToolContext
        tool = server.build_registry().get("deliver_check")
        self.assertIn("review_log", tool.input_schema["properties"])
        args = {"file": str(self.f), "destination": "youtube_16x9", "loudness": False}
        with mock.patch.object(dc, "check", side_effect=lambda *a, **k: stub(self.f)):
            r = tool.handler(schema.with_defaults(tool.input_schema, args), ToolContext())
            self.assertEqual([c["status"] for c in r["checks"] if c["check"] == "ear_check"], ["WARN"])
            self.assertIn("ear_check is owed", r["summary"])
            self.logline(copy=COPY)
            r = tool.handler(schema.with_defaults(tool.input_schema, {**args, "review_log": str(self.log)}),
                             ToolContext())
        self.assertEqual([c["status"] for c in r["checks"] if c["check"] == "ear_check"], ["PASS"])

    def test_ear_check_is_a_review_log_question(self):
        self.assertIn("ear_check", reviewlog.QUESTIONS)


class TestApprovalRow(Case):
    def test_matching_line_passes(self):
        self.line()
        self.assertEqual(self.row()["status"], "PASS")

    def test_go_line_passes(self):
        self.line("go")
        self.assertEqual(self.row()["status"], "PASS")

    def test_sha_mismatch_with_copy_beside_the_file_warns(self):
        self.line(review_sha="0" * 64)
        (self.f.parent / COPY).write_bytes(b"review copy")
        r = self.row()
        self.assertEqual(r["status"], "WARN")
        self.assertIn("sha mismatch", r["found"])

    def test_copy_beside_the_file_with_the_logged_sha_passes(self):
        self.line()
        (self.f.parent / COPY).write_bytes(b"review copy")
        self.assertEqual(self.row()["status"], "PASS")

    def test_no_line_for_the_stem_warns(self):
        self.line(copy="SW999_Test_02_other_review.mp4")
        self.assertEqual(self.row()["status"], "WARN")

    def test_a_longer_slug_is_another_cut(self):
        self.line(copy="SW999_Test_01_example-clip-v2_review.mp4")
        self.assertEqual(self.row()["status"], "WARN")

    def test_a_newer_hold_on_another_copy_withdraws_the_approval(self):
        self.line()
        self.line("hold", copy="SW999_Test_01_example-clip_review2.mp4", review_sha="1" * 64,
                  ts="2026-10-31T11:00:00Z")
        self.assertEqual(self.row()["status"], "WARN")

    def test_line_without_ts_does_not_crash(self):
        self.line(ts="")
        self.assertEqual(self.row()["status"], "PASS")

    def test_later_hold_withdraws_the_approval(self):
        self.line()
        self.line("hold", ts="2026-10-31T11:00:00Z")
        r = self.row()
        self.assertEqual(r["status"], "WARN")
        self.assertIn("hold", r["found"])

    def test_clip_naming_its_own_sha_passes(self):
        self.line(copy="whatever.mp4", review_sha=sha(b"deliverable"))
        self.assertEqual(self.row()["status"], "PASS")

    def test_sound_on_exact_sha_without_a_copy_cannot_approve_release(self):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text(json.dumps({"ts": "2026-10-31T10:00:00Z", "step": "sound", "choice": "approve",
                                        "review_sha256": sha(b"deliverable")}) + "\n")
        self.assertEqual(self.row()["status"], "WARN")

    def test_missing_log_warns_and_no_flag_skips(self):
        self.assertEqual(dc.approval_row(str(self.f), str(self.log))[0]["status"], "WARN")
        self.assertEqual(dc.approval_row(str(self.f), None)[0]["status"], "SKIP")


class TestCommand(Case):
    def test_exit_code_is_unchanged_in_every_case(self):
        code, out = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertNotIn("approval", out)
        code, out = self.run_cmd("--review-log", str(self.log))  # no log yet
        self.assertEqual(code, 0)
        self.assertIn("WARN  approval", out)
        self.line()
        code, out = self.run_cmd("--review-log", str(self.log))
        self.assertEqual(code, 0)
        self.assertIn("PASS  approval", out)

    def test_ledger_row_carries_the_approval_reference(self):
        self.line()
        out = self.d / "row.jsonl"
        self.run_cmd("--review-log", str(self.log), "--ledger-row", str(out))
        self.assertIn(sha(b"review copy"), json.loads(out.read_text())["approval"])

    def test_ledger_approval_stays_blank_without_a_match(self):
        out = self.d / "row.jsonl"
        self.run_cmd("--review-log", str(self.log), "--ledger-row", str(out))
        self.assertEqual(json.loads(out.read_text())["approval"], "")

    def test_ledger_cannot_overwrite_the_review_log(self):
        self.line()
        before = self.log.read_bytes()
        with mock.patch("sys.stderr"):
            code, _ = self.run_cmd("--review-log", str(self.log), "--ledger-row", str(self.log))
        self.assertEqual(code, 1)
        self.assertEqual(self.log.read_bytes(), before)


class TestReviewCopy(Case):
    def test_append_records_the_copy_name_and_sha(self):
        line = reviewlog.append(str(self.d / "proj"), "P-0001", "gate", "desktop", "approve",
                                review_copy=str(self.copy))
        self.assertEqual((line["review_copy"], line["review_sha256"]), (COPY, sha(b"review copy")))
        self.assertEqual(self.row()["status"], "PASS")

    def test_review_copy_must_be_a_real_file(self):
        with self.assertRaises(reviewlog.Refused):
            reviewlog.append(str(self.d / "proj"), "P-0001", "gate", "desktop", "approve",
                             review_copy=str(self.d / "nope.mp4"))

    def test_hold_written_by_the_tool_withdraws_the_approval(self):
        for choice in ("approve", "hold"):
            reviewlog.append(str(self.d / "proj"), "P-0001", "gate", "desktop", choice,
                             review_copy=str(self.copy))
        self.assertEqual(self.row()["status"], "WARN")

    def test_gate_answer_naming_nothing_is_refused_and_writes_nothing(self):
        proj = str(self.d / "proj")
        reviewlog.append(proj, "P-0001", "gate", "desktop", "approve", review_copy=str(self.copy))
        before = self.log.read_bytes()
        for choice in ("hold", "none", "approve", "go"):
            with self.assertRaises(reviewlog.Refused):
                reviewlog.append(proj, "P-0001", "gate", "desktop", choice, reason="stop")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["review-log", "--dir", proj, "--project", "P-0001", "--step", "gate",
                             "--device", "desktop", "--choice", "hold"])
        self.assertEqual(code, 2)
        self.assertIn("--review-copy", err.getvalue())
        self.assertEqual(self.log.read_bytes(), before)
        reviewlog.append(proj, "P-0001", "look", "desktop", "hold")  # other steps keep their bare answers

    def test_packet_hold_warns_that_no_release_is_withdrawn(self):
        said = []
        reviewlog.append(str(self.d / "proj"), "P-0001", "gate", "desktop", "hold", warn=said.append,
                         inline_options=None, key=self.packet_key())
        self.assertIn("withdraws no release approval", said[0])

    def packet_key(self):
        sealed = self.d / "packet" / "sealed"
        sealed.mkdir(parents=True)
        (sealed.parent / "packet.json").write_text("{}")
        (sealed / "key.json").write_text(json.dumps({"labels": {"A": {"source": "a.mp4"}}}))
        return str(sealed.parent)

    def test_cli_flag_logs_the_copy(self):
        code = cli.main(["review-log", "--dir", str(self.d / "proj"), "--project", "P-0001", "--step", "gate",
                         "--device", "desktop", "--choice", "approve", "--review-copy", str(self.copy)])
        self.assertEqual(code, 0)
        self.assertEqual(self.row()["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
