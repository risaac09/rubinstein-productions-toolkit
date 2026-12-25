"""
The resolve-media-lane skill names only tools and modules that exist.

Every backticked name in its "MCP tools" section must be a tool in
build_registry() (and every registry tool must be named there); every
cmd_<name> it mentions must be production/rpresolve/cmd_<name>.py. Its
secondaries check and the route doc it points at (color-page-tools.md) name
no tool the registry lacks, outside the doc's section for planned tools.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROD = HERE.parent
sys.path.insert(0, str(PROD))

SKILL = PROD / "skills" / "resolve-media-lane" / "SKILL.md"
ROUTES = PROD / "color-page-tools.md"
CHECK = "Secondaries check (every grade, every title, every build plan)"
# Backticked snake_case words in the check and the route doc that are parameters,
# actions, manifest keys or another server's tool, never a tool of this server.
NOT_TOOLS = {"add_version", "assign_group", "create_group", "cdl_space", "describe_grade", "load_version",
             "plan_sha", "ui_steps"}

try:
    from rpresolve.mcp.server import build_registry
    REGISTRY = build_registry()
except ImportError:  # something absent here: skip, do not fail
    REGISTRY = None


def section(text, heading):
    m = re.search(r"^## %s\n(.*?)(?=^## |\Z)" % re.escape(heading), text, re.S | re.M)
    return m.group(1) if m else ""


class ResolveSkill(unittest.TestCase):
    def setUp(self):
        self.text = SKILL.read_text(encoding="utf-8")

    def test_frontmatter(self):
        m = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", self.text)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), SKILL.parent.name)

    def test_secondaries_check(self):
        body = section(self.text, CHECK)
        self.assertEqual(re.findall(r"^(\d)\. ", body, re.M), [str(n) for n in range(1, 8)])
        self.assertIn("window", body)
        self.assertIn("Magic Mask", body)
        self.assertIn("ui_steps", body)
        self.assertIn("](../../color-page-tools.md)", body)  # the check names the route doc
        self.assertTrue(ROUTES.is_file())
        self.assertIn("T52", body)  # a re-tracked mask is not judged on an exported frame
        self.assertIn("secondaries check", self.text.split("---")[1])  # the description triggers it

    def test_cmd_modules_exist(self):
        mods = set(re.findall(r"`(cmd_\w+)`", self.text))
        self.assertTrue(mods)
        for mod in mods:
            self.assertTrue((PROD / "rpresolve" / (mod + ".py")).is_file(), mod)

    @unittest.skipIf(REGISTRY is None, "rpresolve.mcp.server not importable here")
    def test_mcp_tools_match_registry(self):
        body = section(self.text, "MCP tools")
        self.assertTrue(body, "MCP tools section missing")
        lines = [l for l in body.splitlines() if re.match(r"(Reads|Offline|Writes)\b", l)]
        self.assertEqual(len(lines), 3)
        named = set(re.findall(r"`([a-z_]+)`", "\n".join(lines)))
        registered = {t.name for t in REGISTRY.list()}
        self.assertEqual(named - registered, set(), "named but not registered")
        self.assertEqual(registered - named, set(), "registered but not named")

    @unittest.skipIf(REGISTRY is None, "rpresolve.mcp.server not importable here")
    def test_routes_name_only_registered_tools(self):
        doc = ROUTES.read_text(encoding="utf-8")
        planned = section(doc, "Planned tools, not built")
        self.assertTrue(planned, "planned section missing")
        registered = {t.name for t in REGISTRY.list()}
        snake = r"`([a-z]+(?:_[a-z]+)+)`"
        for where, text in (("route doc", doc.replace(planned, "")),
                            ("secondaries check", section(self.text, CHECK))):
            named = set(re.findall(snake, text)) - NOT_TOOLS
            self.assertEqual(named - registered, set(), where + ": named but not registered")
        # a tool that lands leaves the planned section and gets its routes
        self.assertEqual(set(re.findall(snake, planned)) & registered, set(), "registered, still planned")


if __name__ == "__main__":
    unittest.main()
