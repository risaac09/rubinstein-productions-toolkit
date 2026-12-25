"""
Tests for release-check. The folder holds synthetic bytes under house names, so
nothing here needs ffmpeg.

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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpresolve import cmd_release_check, releasecheck as rc  # noqa: E402

SLUGS = ("alpha-clip", "beta-clip")
NAMES = [f"SW999_Test_0{i}_{s}_9x16.mp4" for i, s in enumerate(SLUGS, 1)]


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.up = self.d / "upload"
        self.up.mkdir()
        self.data = {n: f"bytes of {n}".encode() for n in NAMES}
        for n, b in self.data.items():
            (self.up / n).write_bytes(b)
        self.sums()
        self.titles = {n: f"Placeholder title {i}" for i, n in enumerate(NAMES, 1)}
        self.log = self.d / "proj" / "review" / "events.jsonl"
        self.log.parent.mkdir(parents=True)
        self.log.write_text("".join(
            json.dumps({"ts": "2026-10-31T10:00:00Z", "project": "P-0001", "step": "gate",
                        "options": {}, "choice": "approve", "device": "desktop",
                        "review_copy": f"SW999_Test_0{i}_{s}_review.mp4",
                        "review_sha256": sha(b"copy%d" % i)}) + "\n"
            for i, s in enumerate(SLUGS, 1)))
        for n in NAMES:
            self.answer(n)
        self.stubs = self.d / "stubs.jsonl"
        self.write_stubs()

    def answer(self, name, choice="approve", heard=None, step="sound", question="ear_check"):
        with open(self.log, "a") as f:
            f.write(json.dumps({"ts": "2026-10-31T11:00:00Z", "project": "P-0001", "step": step, "question": question,
                                "options": {}, "choice": choice, "device": "desktop", "review_copy": name,
                                "review_sha256": heard or sha(self.data[name])}) + "\n")

    def sums(self):
        (self.up / "SHA256SUMS").write_text("".join(f"{sha(b)}  {n}\n" for n, b in self.data.items()))

    def write_stubs(self, **over):
        self.stubs.write_text("".join(
            json.dumps({"stub": True, "file": n, "check_status": "pass", "sha256": sha(b), **over}) + "\n"
            for n, b in self.data.items()))

    def run_check(self, log=True, stubs=True):
        t = self.d / "titles.tsv"
        t.write_text("file\ttitle\n" + "".join(f"{n}\t{v}\n" for n, v in self.titles.items()))
        return rc.check(self.up, rc.read_titles(t), self.log if log else None, self.stubs if stubs else None)

    def cell(self, name, col, **kw):
        rows = self.run_check(**kw)[0]
        return next(r for r in rows if r["file"] == name)["cells"][col]


class TestReleaseCheck(Case):
    def test_clean_folder_is_all_ready(self):
        rows, orphans, verdict, _ = self.run_check()
        self.assertEqual((verdict, orphans), ("READY", []))
        self.assertTrue(all(s == "PASS" for r in rows for s, _ in r["cells"].values()))

    def test_a_gate_approval_without_an_ear_check_blocks(self):
        gate = [ln for ln in self.log.read_text().splitlines() if '"gate"' in ln]
        self.log.write_text("\n".join(gate) + "\n")
        self.assertEqual(self.cell(NAMES[0], "approval")[0], "PASS")
        self.assertEqual(self.cell(NAMES[0], "ear_check")[0], "BLOCK")
        out = self.run_check()
        self.assertEqual(out[2], "BLOCKED")
        self.assertIn(f"{NAMES[0]}: ear_check: owed", rc.format_table(*out))

    def test_a_re_render_blocks_though_the_old_approval_still_matches(self):
        self.data[NAMES[0]] = b"rendered again"
        (self.up / NAMES[0]).write_bytes(self.data[NAMES[0]])
        self.sums()
        self.write_stubs()
        self.assertEqual(self.cell(NAMES[0], "approval")[0], "PASS")   # matched by name, the review copy is elsewhere
        self.assertEqual(self.cell(NAMES[0], "ear_check")[0], "BLOCK")
        self.assertEqual(self.run_check()[2], "BLOCKED")
        self.answer(NAMES[0])                                          # heard again, these bytes
        self.assertEqual(self.run_check()[2], "READY")

    def test_an_unreadable_evidence_line_blocks_and_is_named_not_quoted(self):
        good = self.log.read_text()
        self.answer(NAMES[0], choice="hold", step="gate", question="release")
        self.assertEqual(self.run_check()[2], "BLOCKED")          # the hold, whole
        self.log.write_text(self.log.read_text().rstrip("\n")[:-9])  # the same hold, cut short
        out = self.run_check()
        self.assertEqual(out[2], "BLOCKED")
        text = rc.format_table(*out)
        self.assertIn(f"review log line {len(good.splitlines()) + 1}: cannot be read", text)
        self.assertNotIn("review_sha256", text)
        self.assertTrue(all(s == "PASS" for r in out[0] for s, _ in r["cells"].values()))  # the table still tells the rest
        self.log.write_text(good)
        self.answer(NAMES[0], choice="hold", step="gate", question="release")
        raw = self.log.read_bytes()
        i = raw.rindex(NAMES[0].encode())
        self.log.write_bytes(raw[:i] + b"\xff" + raw[i + 1:])  # valid JSON but for one bad byte
        out = self.run_check()
        self.assertEqual(out[2], "BLOCKED")
        self.assertIn(f"review log line {len(good.splitlines()) + 1}: cannot be read", rc.format_table(*out))
        self.log.write_text(good + "\n")                          # corrected; a blank line is not evidence
        self.assertEqual(self.run_check()[2], "READY")
        fail = json.dumps({"stub": True, "file": NAMES[0], "check_status": "fail", "sha256": sha(self.data[NAMES[0]])})
        stubs = self.stubs.read_text()
        for bad in (fail[:-5], "[]", '{"check_status": "fail"}'):
            self.stubs.write_text(stubs + bad + "\n")
            out = self.run_check()
            self.assertEqual(out[2], "BLOCKED")
            self.assertIn("stubs.jsonl line 3: cannot be read", rc.format_table(*out))

    def test_a_later_ear_hold_blocks(self):
        self.answer(NAMES[0], choice="hold")
        self.assertEqual(self.cell(NAMES[0], "ear_check")[0], "BLOCK")

    def test_no_log_skips_the_ear_check(self):
        self.assertEqual(self.cell(NAMES[0], "ear_check", log=False)[0], "SKIP")

    def test_one_corrupted_byte_fails_sha(self):
        p = self.up / NAMES[0]
        p.write_bytes(p.read_bytes()[:-1] + b"X")
        self.assertEqual(self.cell(NAMES[0], "sha")[0], "FAIL")
        self.assertEqual(self.run_check()[2], "BLOCKED")

    def test_off_rule_name_fails(self):
        (self.up / "Final Cut.mp4").write_bytes(b"x")
        rows, _, verdict, _ = self.run_check()
        self.assertEqual(next(r for r in rows if r["file"] == "Final Cut.mp4")["cells"]["name"][0], "FAIL")
        self.assertEqual(verdict, "BLOCKED")

    def test_a_montage_name_passes_the_name_row(self):
        name = "Client_example-montage_9x16.mp4"
        (self.up / name).write_bytes(b"x")
        self.assertEqual(self.cell(name, "name")[0], "PASS")

    def test_title_of_61_characters_fails_and_60_passes(self):
        self.titles[NAMES[0]] = "t" * 61
        self.assertEqual(self.cell(NAMES[0], "title")[0], "FAIL")
        self.titles[NAMES[0]] = "t" * 60
        self.assertEqual(self.cell(NAMES[0], "title")[0], "PASS")

    def test_duplicate_title_fails_both(self):
        self.titles[NAMES[1]] = self.titles[NAMES[0]].upper()
        self.assertEqual([self.cell(n, "title")[0] for n in NAMES], ["FAIL", "FAIL"])

    def test_placeholder_fails_but_lower_case_brackets_pass(self):
        self.titles[NAMES[0]] = "Read it [SUBSTACK LINK]"
        self.assertIn("placeholder", self.cell(NAMES[0], "title")[1])
        self.titles[NAMES[0]] = "Read it [aside]"
        self.assertEqual(self.cell(NAMES[0], "title")[0], "PASS")

    def test_orphan_title_row_fails(self):
        self.titles["SW999_Test_09_gone_9x16.mp4"] = "Orphan"
        rows, orphans, verdict, _ = self.run_check()
        self.assertEqual((orphans, verdict), (["SW999_Test_09_gone_9x16.mp4"], "BLOCKED"))

    def test_sums_entry_with_no_file_blocks(self):
        (self.up / NAMES[1]).unlink()
        del self.titles[NAMES[1]]
        _, orphans, verdict, _ = self.run_check()
        self.assertEqual((orphans, verdict), ([f"{NAMES[1]} (SHA256SUMS)"], "BLOCKED"))

    def test_sums_binary_and_dot_slash_forms_parse(self):
        (self.up / "SHA256SUMS").write_text("".join(
            f"{sha(b)} *./{n}\r\n" if i else f"{sha(b)}  ./{n}\r\n"
            for i, (n, b) in enumerate(self.data.items())))
        self.assertEqual(self.cell(NAMES[0], "sha")[0], "PASS")
        self.assertEqual(self.cell(NAMES[1], "sha")[0], "PASS")

    def list_sidecar(self, body=b"1\n00:00:00,000 --> 00:00:01,000\nhi\n", listed=None):
        srt = NAMES[0][:-4] + ".srt"
        (self.up / srt).write_bytes(body)
        with open(self.up / "SHA256SUMS", "a") as f:
            f.write(f"{sha(body if listed is None else listed)}  {srt}\n")
        return srt

    def test_listed_sidecar_in_the_folder_is_not_an_orphan(self):
        srt = self.list_sidecar()
        rows, orphans, verdict, other = self.run_check()
        self.assertEqual((orphans, verdict, other), ([], "READY", []))
        self.assertNotIn(srt, rc.format_table(rows, orphans, verdict, other))

    def test_listed_sidecar_that_is_missing_still_blocks(self):
        srt = self.list_sidecar()
        (self.up / srt).unlink()
        _, orphans, verdict, _ = self.run_check()
        self.assertEqual((orphans, verdict), ([f"{srt} (SHA256SUMS)"], "BLOCKED"))

    def test_listed_sidecar_with_changed_bytes_blocks(self):
        srt = self.list_sidecar(listed=b"other bytes")
        out = self.run_check()
        self.assertEqual(out[2], "BLOCKED")
        self.assertIn(f"{srt}: does not match SHA256SUMS", rc.format_table(*out))

    def test_a_good_copy_in_a_subfolder_does_not_cover_a_changed_listed_file(self):
        body = b"cues"
        srt = self.list_sidecar(body=b"changed", listed=body)
        (self.up / "0").mkdir()          # sorts ahead of the top-level file
        (self.up / "0" / srt).write_bytes(body)
        self.assertEqual(self.run_check()[2], "BLOCKED")

    def test_listed_sidecar_one_folder_down_is_found(self):
        sub = self.up / "linkedin_9x16"
        sub.mkdir()
        for n in NAMES:
            (self.up / n).rename(sub / n)
        body = b"cues"
        (sub / "a.srt").write_bytes(body)
        (self.up / "SHA256SUMS").write_text("".join(f"{sha(b)}  linkedin_9x16/{n}\n" for n, b in self.data.items())
                                            + f"{sha(body)}  linkedin_9x16/a.srt\n")
        self.assertEqual(self.run_check()[1:3], ([], "READY"))

    def test_a_name_listed_twice_blocks_and_is_named(self):
        with open(self.up / "SHA256SUMS", "a") as f:
            f.write(f"{sha(b'later line')}  {NAMES[0]}\n")
        out = self.run_check()
        self.assertEqual(out[2], "BLOCKED")
        self.assertIn(f"{NAMES[0]}: listed twice in SHA256SUMS", rc.format_table(*out))
        self.sums()
        with open(self.up / "SHA256SUMS", "a") as f:   # the same sha twice, one with ./, is still two lines
            f.write(f"{sha(self.data[NAMES[0]])}  ./{NAMES[0]}\n")
        self.assertEqual(self.run_check()[2], "BLOCKED")

    def test_a_subfolder_video_with_its_own_line_does_not_cover_a_missing_bare_name(self):
        sub = self.up / "yt"
        sub.mkdir()
        (self.up / NAMES[0]).unlink()                      # listed by bare name, now gone
        (sub / NAMES[0]).write_bytes(b"other bytes")       # same name one folder down, with its own line
        with open(self.up / "SHA256SUMS", "a") as f:
            f.write(f"{sha(b'other bytes')}  yt/{NAMES[0]}\n")
        _, orphans, verdict, _ = self.run_check()
        self.assertEqual((orphans, verdict), ([f"{NAMES[0]} (SHA256SUMS)"], "BLOCKED"))

    def test_a_bare_name_still_covers_a_subfolder_video_with_no_line_of_its_own(self):
        sub = self.up / "linkedin_9x16"
        sub.mkdir()
        for n in NAMES:
            (self.up / n).rename(sub / n)                  # SHA256SUMS keeps the bare names
        self.assertEqual(self.run_check()[1:3], ([], "READY"))

    def test_other_files_are_listed_not_checked(self):
        (self.up / "extra.srt").write_text("x")
        self.assertIn("extra.srt: not checked", rc.format_table(*self.run_check()))

    def test_spaces_in_a_title_do_not_hide_a_duplicate(self):
        self.titles[NAMES[1]] = "Placeholder  title 1"
        self.assertEqual(self.cell(NAMES[0], "title")[0], "FAIL")

    def test_file_without_a_title_row_fails(self):
        del self.titles[NAMES[1]]
        self.assertEqual(self.cell(NAMES[1], "title")[0], "FAIL")

    def test_missing_approval_line_blocks(self):
        self.log.write_text("")
        self.assertEqual(self.cell(NAMES[0], "approval")[0], "BLOCK")
        self.assertEqual(self.run_check()[2], "BLOCKED")

    def test_later_hold_blocks(self):
        with open(self.log, "a") as f:
            f.write(json.dumps({"ts": "2026-10-31T11:00:00Z", "choice": "hold",
                                "review_copy": "SW999_Test_01_alpha-clip_review.mp4",
                                "review_sha256": sha(b"copy1")}) + "\n")
        self.assertEqual(self.cell(NAMES[0], "approval")[0], "BLOCK")

    def test_no_log_or_stubs_skips_without_blocking(self):
        rows, _, verdict, _ = self.run_check(log=False, stubs=False)
        self.assertEqual((rows[0]["cells"]["approval"][0], rows[0]["cells"]["stub"][0], verdict),
                         ("SKIP", "SKIP", "READY"))

    def test_an_ear_check_never_stands_in_for_the_gate_approval(self):
        lines = [json.loads(t) for t in self.log.read_text().splitlines()]
        gate = lines[0]
        ear = dict(gate, step="sound", question="ear_check", review_sha256=sha(self.data[NAMES[0]]))
        lines = [ln for ln in lines if ln["review_copy"] != NAMES[0]]   # the ear line under test is the only one for this file
        for sequence, expected in [
            ([ear], "BLOCKED"),
            ([dict(gate, step="grade")], "BLOCKED"),
            ([dict(gate, question="ear_check")], "BLOCKED"),
            ([gate, dict(gate, choice="hold"), ear], "BLOCKED"),
            ([ear, gate, dict(gate, choice="hold", review_sha256="abc123")], "BLOCKED"),   # a hold needs no sound sha256
            ([gate, ear, dict(ear, choice="hold", review_sha256=None)], "BLOCKED"),
            ([gate, dict(ear, choice="none")], "BLOCKED"),
            ([gate], "BLOCKED"),
            ([dict(ear, review_sha256=gate["review_sha256"]), gate], "BLOCKED"),   # heard the review copy, not the file
            ([ear, gate], "READY"),
            ([gate, dict(gate, choice="hold"), ear, gate], "READY"),
        ]:
            with self.subTest(sequence=sequence):
                self.log.write_text("".join(json.dumps(t) + "\n" for t in lines[1:] + sequence))
                self.assertEqual(self.run_check()[2], expected)

    def test_stub_checks(self):
        self.write_stubs(check_status="fail")
        self.assertEqual(self.cell(NAMES[0], "stub")[0], "FAIL")
        self.write_stubs(sha256="0" * 64)
        self.assertEqual(self.cell(NAMES[0], "stub")[1], "stub sha256 differs")
        self.stubs.write_text("")
        self.assertEqual(self.cell(NAMES[0], "stub")[0], "BLOCK")

    def test_missing_sums_file_fails_sha(self):
        (self.up / "SHA256SUMS").unlink()
        self.assertEqual(self.cell(NAMES[0], "sha")[0], "FAIL")

    def test_read_only_and_no_commands_in_output(self):
        before = sorted(p.name for p in self.up.iterdir())
        result = self.run_check()
        text = rc.format_table(*result)
        self.assertEqual(sorted(p.name for p in self.up.iterdir()), before)
        self.assertNotRegex(text, r"curl|upload |post ")
        self.assertIn(result[2], text)


class TestCommand(Case):
    def run_cmd(self, *extra):
        t = self.d / "titles.tsv"
        t.write_text("".join(f"{n}\t{v}\n" for n, v in self.titles.items()))
        p = argparse.ArgumentParser()
        cmd_release_check.add_arguments(p)
        args = p.parse_args([str(self.up), "--titles", str(t), "--review-log", str(self.log),
                             "--stubs", str(self.stubs), *extra])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_release_check.run(args)
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes_and_table(self):
        code, out, _ = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("READY"))
        self.log.write_text("")
        code, out, _ = self.run_cmd()
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("BLOCKED"))

    def test_out_inside_a_git_tree_is_refused(self):
        (self.d / "repo" / ".git").mkdir(parents=True)
        code, _, err = self.run_cmd("--out", str(self.d / "repo" / "t.md"))
        self.assertEqual(code, 2)
        self.assertIn("git working tree", err)

    def test_out_outside_git_writes_the_table(self):
        out = self.d / "table.md"
        self.assertEqual(self.run_cmd("--out", str(out))[0], 0)
        self.assertIn("READY", out.read_text())

    def test_binary_stub_file_exits_2(self):
        self.stubs.write_bytes(b"\xff\xfe\x00bad")
        self.assertEqual(self.run_cmd()[0], 2)

    def test_unreadable_titles_exits_2(self):
        p = argparse.ArgumentParser()
        cmd_release_check.add_arguments(p)
        args = p.parse_args([str(self.up), "--titles", str(self.d / "none.tsv")])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_release_check.run(args), 2)


class DestinationSubfolders(Case):
    def test_delivery_layout_one_folder_down_is_ready(self):
        sub = self.up / "linkedin_9x16"
        sub.mkdir()
        for n in NAMES:
            (self.up / n).rename(sub / n)
        (self.up / "SHA256SUMS").write_text("".join(f"{sha(b)}  linkedin_9x16/{n}\n" for n, b in self.data.items()))
        rows, orphans, verdict, other = self.run_check()
        self.assertEqual(sorted(r["file"] for r in rows), [f"linkedin_9x16/{n}" for n in NAMES])
        self.assertEqual((orphans, verdict, other), ([], "READY", []))

    def test_non_video_in_a_subfolder_is_reported(self):
        sub = self.up / "linkedin_9x16"
        sub.mkdir()
        (sub / "notes.txt").write_text("x")
        self.assertIn("linkedin_9x16/notes.txt", self.run_check()[3])


if __name__ == "__main__":
    unittest.main()
