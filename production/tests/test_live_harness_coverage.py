"""
Every registered write tool has a case in the live harness, and resolve_status
reports the harness's last pass.

The harness (live_mcp_sandbox.py) cannot run in CI; this pins that each write
tool in build_registry() is called by it, the way test_mcp_doc_count pins the
tool count, and covers the stamp reader with a stamp in a temp folder.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import api  # noqa: E402
from rpresolve.mcp import server, tools_read  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402

HARNESS = HERE / "live_mcp_sandbox.py"


def write_tools():
    return {n for n, t in server.build_registry().tools.items()
            if not t.annotations["readOnlyHint"]
            and "project" in t.input_schema.get("properties", {})}


class TestEveryWriteToolHasACase(unittest.TestCase):
    def test_each_write_tool_is_called(self):
        called = set(re.findall(r'c\.(?:both|tool)\("(\w+)"', HARNESS.read_text(encoding="utf-8")))
        missing = sorted(write_tools() - called)
        self.assertEqual(missing, [], f"write tools with no case in {HARNESS.name}: {missing}")


class Session:
    def get(self):
        raise api.ResolveAPIError("down")


class TestLivePassStamp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"RPRESOLVE_MCP_JOURNAL":
                                                os.path.join(self.dir.name, "writes.jsonl")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def stamp(self, **over):
        s = {"date": "2026-12-10 10:00:00+0000", "commit": "abc1234",
             "passed": ["apply_grade", "cut"], "skipped": [],
             "write_tools_sha256": tools_read.write_tools_hash()}
        s.update(over)
        with open(tools_read.live_pass_path(), "w", encoding="utf-8") as f:
            json.dump(s, f)

    def status(self):
        with mock.patch.object(tools_read, "_git", lambda *a: None):
            return tools_read.resolve_status({}, ToolContext(session=Session()))

    def test_the_stamp_sits_beside_the_journal(self):
        self.assertEqual(tools_read.live_pass_path(), os.path.join(self.dir.name, "live-pass.json"))

    def test_no_stamp_warns(self):
        r = self.status()
        self.assertIsNone(r["live_pass"])
        self.assertIn("no pass on record", r["summary"])

    def test_a_current_stamp_names_the_pass(self):
        self.stamp()
        r = self.status()
        self.assertFalse(r["live_pass"]["stale"])
        self.assertIn("live harness passed 2026-12-10 10:00:00+0000 at abc1234 (2 write tools run)",
                      r["summary"])
        self.assertNotIn("changed since", r["summary"])

    def test_changed_write_tools_warn(self):
        self.stamp(write_tools_sha256="0" * 64)
        r = self.status()
        self.assertTrue(r["live_pass"]["stale"])
        self.assertIn("the write tools changed since that pass", r["summary"])

    def test_skipped_tools_are_named(self):
        self.stamp(skipped=["sync", "relink"])
        self.assertIn("2 never run live: sync, relink", self.status()["summary"])

    def test_a_broken_stamp_reads_as_none(self):
        with open(tools_read.live_pass_path(), "w") as f:
            f.write("{not json")
        self.assertIsNone(tools_read.live_pass())


if __name__ == "__main__":
    unittest.main()
