"""
Tests for the MCP write tools (rpresolve.mcp.tools_write) and the write
journal: the dry-run-then-plan_sha contract, journalling, refusals that
write nothing, and a static write-path guard over the non-test .py files
under production/ (everything except the top-level production/tests/
directory). The scan fails any file that names LoadProject, CreateProject,
SaveProject, StartRendering, a Delete* outside the functions ALLOWED_DELETES names, eval or exec (or the other calls
that open, create, export or close a project), and any file outside
rpresolve/ (the library and the MCP server) that names a call on its list of
Resolve write calls or one that starts with a change verb (Set, Add, Load,
Save, Export and the rest). It is a name tripwire. A call built at run time
and a direct python import of Resolve are not caught, and test files,
including the hand-run live harness live_mcp_sandbox.py, are not scanned.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import ast
import builtins
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PRODUCTION = HERE.parent
sys.path.insert(0, str(PRODUCTION))
sys.path.insert(0, str(HERE))

from rpresolve import api, cutlist, workflows  # noqa: E402
from rpresolve.mcp import journal, schema, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402
from test_ingest import FakeProject, FakeResolve, row  # noqa: E402
from test_workflows import FakeCutFolder, FakeCutItem, FakeCutProject  # noqa: E402

REG = server.build_registry()


class Session:
    def __init__(self, project):
        self.resolve = FakeResolve(project)

    def get(self):
        return self.resolve


def call(name, args, project):
    tool = REG.get(name)
    args = schema.coerce(tool.input_schema, args)
    errors = schema.validate(tool.input_schema, args)
    if errors:
        raise AssertionError(errors)
    return tool.handler(schema.with_defaults(tool.input_schema, args),
                        ToolContext(session=Session(project)))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.journal = os.path.join(self.dir, "logs", "writes.jsonl")
        env = mock.patch.dict(os.environ, {"RPRESOLVE_MCP_JOURNAL": self.journal,
                                           "RPRESOLVE_LOCK": os.path.join(self.dir, "lock"),
                                           "RPRESOLVE_MCP_OUT": os.path.join(self.dir, "out")})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def events(self):
        if not os.path.exists(self.journal):
            return []
        with open(self.journal) as f:
            return [json.loads(line) for line in f]


class TestRegistry(unittest.TestCase):
    def test_write_tools_are_marked_as_writes(self):
        for name in ("ingest", "cut", "set_color_management", "timeline_from_clips"):
            tool = REG.get(name)
            self.assertFalse(tool.annotations["readOnlyHint"], name)
            self.assertIn("project", tool.input_schema["required"])
            self.assertTrue(tool.input_schema["properties"]["dry_run"]["default"])


class TestIngest(Base):
    ROWS = [row("/media/card/a.mov"), row("/media/card/b.mov")]

    def run_tool(self, fake, **args):
        with mock.patch("rpresolve.mcp.tools_write.rpdetect.detect_paths",
                        return_value=(self.ROWS, ["/media/gone"])):
            return call("ingest", {"project": "Sandbox", "paths": ["/media/card"], **args},
                        fake)

    def test_dry_run_then_real_run_with_its_plan_sha(self):
        project = FakeProject()
        dry = self.run_tool(project)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([r["result"] for r in dry["results"]], ["planned", "planned"])
        self.assertIn(dry["plan_sha"], dry["summary"])
        self.assertEqual(dry["missing"], ["/media/gone"])
        self.assertNotIn("plan", dry)
        self.assertEqual(dry["results"][0]["camera"], "Panasonic DC-GH7")
        self.assertIn("reason", dry["results"][0])
        self.assertEqual((project.pool.imports, self.events()), ([], []))

        real = self.run_tool(project, dry_run=False, plan_sha=dry["plan_sha"], limit=1)
        self.assertEqual(real["results"][0]["result"], "tagged")
        self.assertEqual((real["total"], real["next_offset"]), (2, 1))
        self.assertEqual(real["exit_status"], 0)
        ev = self.events()
        self.assertEqual([e["event"] for e in ev], ["started", "finished"])
        self.assertEqual(ev[0]["id"], real["journal"]["id"])
        self.assertEqual(ev[0]["project"], {"name": "Sandbox", "id": None})
        self.assertEqual(ev[1]["status"], "ok")
        self.assertEqual(os.stat(self.journal).st_mode & 0o777, 0o600)

    def test_a_real_run_needs_a_plan_sha(self):
        project = FakeProject()
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            self.run_tool(project, dry_run=False)
        self.assertEqual((project.pool.imports, self.events()), ([], []))

    def test_a_stale_plan_sha_is_refused_and_journalled(self):
        project = FakeProject()
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            self.run_tool(project, dry_run=False, plan_sha="0" * 64)
        self.assertEqual(project.pool.imports, [])
        ev = self.events()
        self.assertEqual([(e["event"], e.get("status")) for e in ev],
                         [("started", None), ("finished", "error")])
        self.assertIn("plan changed", ev[1]["summary"])

    def test_wrong_project_writes_nothing(self):
        project = FakeProject()
        dry = self.run_tool(project)
        with self.assertRaises(api.ProjectChanged):
            self.run_tool(project, project="Other", dry_run=False, plan_sha=dry["plan_sha"])
        with self.assertRaises(api.ProjectChanged):
            self.run_tool(project, project_id="wrong")
        self.assertEqual(project.pool.imports, [])

    def test_no_journal_no_write(self):
        project = FakeProject()
        dry = self.run_tool(project)
        os.makedirs(os.path.dirname(self.journal))
        with open(self.journal, "w"):
            pass
        os.chmod(self.journal, 0o400)
        try:
            with self.assertRaises(journal.JournalError):
                self.run_tool(project, dry_run=False, plan_sha=dry["plan_sha"])
        finally:
            os.chmod(self.journal, 0o600)
        self.assertEqual(project.pool.imports, [])

    def test_busy_lock_writes_and_journals_nothing(self):
        project = FakeProject()
        dry = self.run_tool(project)
        with mock.patch("rpresolve.mcp.tools_write.WRITE_LOCK_WAIT", 0.2):
            with api.ResolveLock(timeout=1):
                with self.assertRaises(api.ResolveBusy):
                    self.run_tool(project, dry_run=False, plan_sha=dry["plan_sha"])
        self.assertEqual((project.pool.imports, self.events()), ([], []))

    def test_nothing_to_do_says_so(self):
        project = FakeProject()
        dry = self.run_tool(project)
        self.run_tool(project, dry_run=False, plan_sha=dry["plan_sha"])
        again = self.run_tool(project)
        self.assertTrue(again["summary"].endswith("Nothing to do."), again["summary"])

    def test_paths_must_be_absolute(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            call("ingest", {"project": "Sandbox", "paths": ["card"]}, FakeProject())

    def test_a_project_without_colour_management_is_refused_and_nothing_is_written(self):
        project = FakeProject(mode="davinciYRGB")
        with self.assertRaisesRegex(workflows.Refused, "Color Managed"):
            self.run_tool(project)
        with self.assertRaisesRegex(workflows.Refused, "Color Managed"):
            self.run_tool(project, dry_run=False, plan_sha="0" * 64)
        self.assertEqual((project.pool.imports, project.pool.created), ([], []))


class TestCut(Base):
    def manifest(self):
        src = os.path.join(self.dir, "source.bin")
        with open(src, "wb") as f:
            f.write(b"media")
        words = os.path.join(self.dir, "w.json")
        with open(words, "w") as f:
            json.dump({"segments": [{"words": [{"word": "hello", "start": 1.0, "end": 1.5},
                                               {"word": "world.", "start": 1.6, "end": 2.0}]}]}, f)
        approved = os.path.join(self.dir, "a.md")
        with open(approved, "w") as f:
            f.write("Hello world.")
        m = cutlist.build_manifest({"hi": [(0.9, 2.1)]}, src, 25, words, approved,
                                   reframe={"face_x": 270})
        path = os.path.join(self.dir, "m.json")
        with open(path, "w") as f:
            json.dump(m, f)
        return path, src

    def test_dry_run_plans_and_real_run_needs_the_sha(self):
        manifest, src = self.manifest()
        project = FakeCutProject(FakeCutFolder([FakeCutItem(src)]))
        r = call("cut", {"project": "Sandbox", "manifest": manifest, "prefix": "T",
                         "audio": False}, project)
        self.assertEqual(r["would_create"], ["T_hi [auto]", "T_hi_9x16 [auto]"])
        self.assertIn("would create 2 timeline(s) in 'Sandbox'", r["summary"])
        self.assertIn(r["plan_sha"], r["summary"])
        self.assertEqual(self.events(), [])
        with self.assertRaisesRegex(workflows.Refused, "plan_sha"):
            call("cut", {"project": "Sandbox", "manifest": manifest, "dry_run": False}, project)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("cut", {"project": "Sandbox", "manifest": manifest, "prefix": "T",
                         "audio": False, "dry_run": False, "plan_sha": "0" * 64}, project)
        self.assertEqual([e["event"] for e in self.events()], ["started", "finished"])

    def test_prefix_is_validated(self):
        manifest, _ = self.manifest()
        with self.assertRaises(AssertionError):
            call("cut", {"project": "Sandbox", "manifest": manifest, "prefix": "a b"}, None)

    def listed(self, doc):
        p = os.path.join(self.dir, "exclude.json")
        with open(p, "w") as f:
            json.dump(doc, f)
        return p

    def test_a_span_source_on_the_exclude_list_refuses_both_runs_and_writes_nothing(self):
        manifest, src = self.manifest()
        project = FakeCutProject(FakeCutFolder([FakeCutItem(src)]))
        for take in ("SOURCE", "source.bin", f"{os.path.basename(self.dir)}/source.bin"):
            ex = self.listed({"takes": [take]})
            for extra in ({}, {"dry_run": False, "plan_sha": "0" * 64}):
                with self.assertRaisesRegex(workflows.Refused,
                                            r"excluded take\(s\) in the manifest: hi span 1 source\.bin"):
                    call("cut", {"project": "Sandbox", "manifest": manifest, "prefix": "T",
                                 "audio": False, "exclude": ex, **extra}, project)
        self.assertEqual(self.events(), [])

    def test_the_exclude_list_is_checked_before_endcheck(self):
        manifest, src = self.manifest()
        project = FakeCutProject(FakeCutFolder([FakeCutItem(src)]))
        with open(manifest) as f:
            m = json.load(f)
        m["clips"][0]["spans"][0]["end_words"] = "not what is said"
        with open(manifest, "w") as f:
            json.dump(m, f)
        with self.assertRaisesRegex(workflows.Refused, "excluded take"):
            call("cut", {"project": "Sandbox", "manifest": manifest, "audio": False,
                         "exclude": self.listed({"takes": ["source"]})}, project)

    def test_a_clean_list_is_carried_and_the_plan_sha_follows_it(self):
        manifest, src = self.manifest()
        project = FakeCutProject(FakeCutFolder([FakeCutItem(src)]))
        args = {"project": "Sandbox", "manifest": manifest, "prefix": "T", "audio": False}
        none = call("cut", args, project)
        a = call("cut", {**args, "exclude": self.listed({"takes": ["x"]})}, project)
        b = call("cut", {**args, "exclude": self.listed({"takes": ["y"]})}, project)
        self.assertEqual((a["exclude"]["takes"], a["exclude"]["matches"], a["exclude_note"]),
                         (["x"], [], None))
        self.assertNotIn("no exclude list given", a["summary"])
        self.assertEqual(len({none["plan_sha"], a["plan_sha"], b["plan_sha"]}), 3)
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call("cut", {**args, "exclude": self.listed({"takes": ["x"]}), "dry_run": False,
                         "plan_sha": b["plan_sha"]}, project)

    def test_a_cut_with_no_list_says_nothing_was_checked(self):
        manifest, src = self.manifest()
        project = FakeCutProject(FakeCutFolder([FakeCutItem(src)]))
        r = call("cut", {"project": "Sandbox", "manifest": manifest, "prefix": "T",
                         "audio": False}, project)
        self.assertIsNone(r["exclude"])
        self.assertIn("no exclude list given", r["exclude_note"])
        self.assertIn("no exclude list given: nothing was checked for excluded takes", r["summary"])

    def test_the_exclude_path_must_be_absolute_and_name_takes(self):
        manifest, _ = self.manifest()
        with self.assertRaisesRegex(ValueError, "exclude must be an absolute path"):
            call("cut", {"project": "Sandbox", "manifest": manifest, "exclude": "ex.json"}, None)
        with self.assertRaisesRegex(workflows.Refused, "`takes`"):
            call("cut", {"project": "Sandbox", "manifest": manifest, "audio": False,
                         "exclude": self.listed({"shots": ["s1"]})}, None)


# The write-path guard. api.py's rules put every Resolve write behind one layer, the
# library (production/rpresolve/) that the MCP server calls: a pinned project, a plan the
# caller confirms, a read-back, the UI put back, a journal line. This scan fails the build if
# a non-test file outside that layer names a call on the lists below, or if any scanned file,
# the layer included, names a call api.py rules out. It reads names, so it is a tripwire for
# a call written out in source, not a sandbox: a call built at run time (a string assembled
# and passed to getattr) and a direct python import of Resolve's own module get past it, and
# test files, the hand-run live harness live_mcp_sandbox.py among them, are not scanned.

# Never, in any scanned file: opening, creating, closing, importing, restoring, archiving,
# saving or exporting a project is a human decision made in Resolve (api.py rule 2; the one
# save-and-export is the snapshot, in ALLOWED_DELETES below); starting
# a render is the person's step; a Delete* call only in the functions ALLOWED_DELETES names; no
# eval or exec.
FORBIDDEN = {"LoadProject", "CreateProject", "SaveProject", "StartRendering", "eval", "exec",
             "DeleteProject", "ImportProject", "CloseProject", "RestoreProject",
             "ArchiveProject", "ExportProject"}

# Calls that change the open project, its media pool, timelines, grades, render queue and
# settings, that set render, burn-in or layout presets, grab or export stills and timelines,
# switch pages or quit Resolve. Only the layer may make them; everything else under production/
# is read-only or offline. The explicit names are those the layer calls today plus the other
# calls of this kind that Resolve's API has; WRITE_VERB is the same idea by prefix, so a
# change the layer does not use yet is caught too. Quit has no second word, so it is named.
WRITE_CALLS = {"AddMarker", "AddRenderJob", "AddSubFolder", "AddTrack", "AppendToTimeline",
               "ApplyGradeFromDRX", "AutoSyncAudio", "ConvertTimelineToStereo",
               "CreateEmptyTimeline", "CreateSubtitlesFromAudio", "DetectSceneCuts",
               "DuplicateTimeline",
               "Export", "ExportCurrentFrameAsStill", "ExportTimeline", "GrabAllStills",
               "GrabStill", "ImportMedia", "LoadBurnInPreset", "LoadLayoutPreset",
               "LoadRenderPreset", "OpenPage", "Quit", "RefreshLUTList", "RenderLUT",
               "SaveAsNewRenderPreset", "SaveLayoutPreset", "SetClipColor", "SetClipProperty",
               "SetCurrentFolder", "SetCurrentRenderFormatAndCodec", "SetCurrentRenderMode",
               "SetCurrentTimecode", "SetCurrentTimeline", "SetEnd", "SetLUT", "SetProperty",
               "SetRenderSettings", "SetSetting", "Stabilize"}
WRITE_VERB = re.compile(r"^(?:Set|Add|Create|Import|Append|Insert|Apply|Duplicate|Open|Start|"
                        r"Stop|Move|Replace|Relink|Link|Unlink|Clear|Update|Remove|Reset|"
                        r"Load|Save|Grab|Export|Convert|Render)[A-Z]")

WRITE_LAYER = "rpresolve"
# The one directory that is not scanned: production/tests/. A tests/ directory anywhere else,
# under rpresolve/ for one, is scanned like any other.
TEST_DIR = "tests"


# The exceptions to "no Delete* anywhere". Each holds inside the named top-level functions only.
# The first (2026-11-14): assemble_timeline removes the audio items Resolve spills onto A2 and up
# when a source has several streams (T36), and the tracks they empty. They are items its own run
# just appended to the timeline it just created.
# The exemption holds inside the named functions only, so a delete anywhere else in the file (a
# MediaPool.DeleteClips, a delete on a person's timeline) still fails the guard.
ALLOWED_DELETES = {"rpresolve/cmd_assemble.py": (("_spill",), {"DeleteClips", "DeleteTrack"}),
                   # contract-probe's --sandbox-checks half (off unless config names a sandbox
                   # project): creates, deletes and starts nothing but rp-probe- objects, and
                   # names these calls to test the walls. Never run yet; needs the repo owner's explicit yes.
                   "rpresolve/cmd_contract_probe.py": (
                       ("q1", "q9", "q12", "_scratch_timeline", "s_q1", "s_q12", "s_r7"),
                       {"CloseProject", "CreateProject", "DeleteProject", "LoadProject",
                        "SaveProject", "StartRendering", "DeleteEffects",
                        "DeleteFusionCompByName", "DeleteTimelines", "DeleteColorGroup"}),
                   # The write guard's project snapshot (Isaac, 2026-12-10): a write that changes a
                   # pool clip or a project setting exports the open project to a .drp first.
                   # ExportProject writes the saved state, so it saves first. Inside project() only.
                   "rpresolve/snapshot.py": (("project",), {"SaveProject", "ExportProject"}),
                   # create_captions removes the [BLANK_AUDIO] blocks its own run made (Isaac,
                   # 2026-12-12); it refuses a timeline that already has subtitle items.
                   "rpresolve/workflows.py": (("_drop_blank_captions",), {"DeleteClips"}),
                   # create_project (personal/scratch mode only) is restricted
                   # to personal_mode=True + explicit confirm_switch_from + non-existing project name.
                   "rpresolve/resolve21.py": (("create_project",), {"CreateProject"}),
                   # The deletes of the write tools (2026-12-25), one small function per call. Each
                   # is reached only by a plan that names one thing: item_effect_set remove,
                   # color_versions delete_version and delete_group, still_albums delete_stills,
                   # render_job_delete. A copy or a .drp is made first and the rest is read back.
                   "rpresolve/effects.py": (("_delete_effects",), {"DeleteEffects"}),
                   "rpresolve/gradewrite.py": (("_delete_version", "_delete_group"),
                                               {"DeleteVersionByName", "DeleteColorGroup"}),
                   "rpresolve/powergrade.py": (("_delete_stills",), {"DeleteStills"}),
                   "rpresolve/render.py": (("_delete_render_job",), {"DeleteRenderJob"})}


def allowed_lines(path, funcs):
    """The line numbers of the top-level functions `funcs` in the file (none when absent)."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
    return {n for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in funcs
            for n in range(node.lineno, node.end_lineno + 1)}


def _names(path):
    """(line, name) for every attribute, name or string constant in the file."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        name = (node.attr if isinstance(node, ast.Attribute) else
                node.id if isinstance(node, ast.Name) else
                node.value if isinstance(node, ast.Constant) and isinstance(node.value, str)
                else None)
        if name:
            yield node.lineno, name


def forbidden_uses(path):
    """(line, name) for every attribute, name or string constant in the file
    that is a forbidden call: FORBIDDEN, or any Delete* method."""
    return [(line, name) for line, name in _names(path)
            if name in FORBIDDEN or (name.startswith("Delete") and name.isidentifier())]


def write_uses(path):
    """(line, name) for every name in the file that is a write call: WRITE_CALLS, or a
    CamelCase name that starts with one of Resolve's change verbs (a Python builtin such as
    ImportError is not one)."""
    return [(line, name) for line, name in _names(path)
            if name in WRITE_CALLS or (name.isidentifier() and WRITE_VERB.match(name)
                                       and not hasattr(builtins, name))]


def production_files(root):
    """Every .py under root except those in the top-level tests/ directory: the library,
    the MCP server, the scripts."""
    return sorted(f for f in Path(root).rglob("*.py")
                  if f.relative_to(root).parts[0] != TEST_DIR and "__pycache__" not in f.parts)


def scan_production(root):
    """{relative path: [(line, name)]} for every file that breaks the guard: a forbidden call
    anywhere, or a write call outside the write layer (root/rpresolve/)."""
    found = {}
    for f in production_files(root):
        rel = f.relative_to(root)
        funcs, ok = ALLOWED_DELETES.get(rel.as_posix(), ((), ()))
        lines = allowed_lines(f, funcs) if funcs else set()
        hits = [h for h in forbidden_uses(f) if not (h[1] in ok and h[0] in lines)]
        if rel.parts[0] != WRITE_LAYER:
            hits += write_uses(f)
        if hits:
            found[str(rel)] = sorted(set(hits))
    return found


class TestForbiddenCalls(unittest.TestCase):
    def test_no_file_under_production_breaks_the_write_path_guard(self):
        files = {str(f.relative_to(PRODUCTION)) for f in production_files(PRODUCTION)}
        # The glob must not quietly shrink: the script, the launcher and the survey are
        # scanned like the library is.
        self.assertGreater(len(files), 30)
        for must in ("resolve_workflow.py", "resolve_mcp.py", "resolve_survey.py",
                     "rpresolve/api.py", "rpresolve/workflows.py", "rpresolve/mcp/tools_write.py"):
            self.assertIn(must, files)
        self.assertEqual(scan_production(PRODUCTION), {})

    def test_the_layer_does_make_the_write_calls(self):
        # The guard is not vacuous: the sanctioned layer names real write calls.
        layer = [f for f in production_files(PRODUCTION)
                 if f.relative_to(PRODUCTION).parts[0] == WRITE_LAYER]
        named = {name for f in layer for _, name in write_uses(f)}
        self.assertTrue({"ImportMedia", "AddRenderJob", "SetLUT", "AddMarker",
                         "CreateEmptyTimeline", "DuplicateTimeline"} <= named, named)

    def test_the_scan_catches_each_form(self):
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write("pm.LoadProject('x')\nt.DeleteClips([])\n_safe_call(p, 'StartRendering')\n"
                    "eval('1')\n'''Never call LoadProject.'''\npm.ExportProject(n, p)\n"
                    "pm.CloseProject(p)\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual([n for _, n in sorted(forbidden_uses(f.name))],
                         ["LoadProject", "DeleteClips", "StartRendering", "eval",
                          "ExportProject", "CloseProject"])

    def test_the_assemble_delete_exemption_holds_inside_spill_only(self):
        # The spill removal is the one delete allowed; the same names anywhere else in
        # cmd_assemble.py (a pool delete, a delete on another timeline) still fail.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "rpresolve").mkdir()
            (root / "rpresolve" / "cmd_assemble.py").write_text(
                "def _spill(tl):\n    _safe_call(tl, 'DeleteClips', [], False)\n"
                "    _safe_call(tl, 'DeleteTrack', 'audio', 2)\n\n\n"
                "def other(media_pool):\n    media_pool.DeleteClips([])\n", encoding="utf-8")
            found = scan_production(root)
        self.assertEqual(found, {"rpresolve/cmd_assemble.py": [(7, "DeleteClips")]})

    def test_each_write_tools_delete_is_allowed_in_its_own_function_only(self):
        # Every function named exists and holds its call, and the same call beside it fails.
        for rel in ("effects", "gradewrite", "powergrade", "render"):
            funcs, calls = ALLOWED_DELETES[f"rpresolve/{rel}.py"]
            source = PRODUCTION / "rpresolve" / f"{rel}.py"
            lines = allowed_lines(source, funcs)
            self.assertEqual({n for line, n in forbidden_uses(source) if line in lines}, calls)
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as d:
                (Path(d) / "rpresolve").mkdir()
                (Path(d) / "rpresolve" / f"{rel}.py").write_text(
                    "".join(f"def other_{n}(x):\n    x.{n}()\n" for n in sorted(calls)),
                    encoding="utf-8")
                found = scan_production(Path(d))
                self.assertEqual({n for _, n in found[f"rpresolve/{rel}.py"]}, calls)

    def test_the_guard_fails_a_write_in_any_script_and_names_it(self):
        # A scratch tree shaped like production/: a write call in the legacy script, in the
        # launcher or in a new script fails the guard; the same call in the layer passes; test
        # code is not scanned. The script gets no exemption.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "rpresolve" / "mcp").mkdir(parents=True)
            (root / "tests").mkdir()
            files = {
                "resolve_workflow.py": "pm.CreateProject(name)\npm.SaveProject()\n",
                "resolve_mcp.py": "project.StartRendering()\n",
                "new_tool.py": "pool.ImportMedia(files)\nitem.SetClipColor('Blue')\n"
                               "project.DeleteAllRenderJobs()\nresolve.OpenPage('color')\n",
                "survey_helper.py": "project.GetName()\nraise ImportError('x')\n",
                "rpresolve/ok.py": "pool.ImportMedia(files)\ntimeline.SetSetting('k', 'v')\n",
                "rpresolve/mcp/bad.py": "project.DeleteAllRenderJobs()\npm.ExportProject(n, p)\n",
                "tests/test_fake.py": "pm.CreateProject('x')\n",
            }
            for rel, text in files.items():
                (root / rel).write_text(text, encoding="utf-8")
            found = scan_production(root)
        self.assertEqual(found, {
            "resolve_workflow.py": [(1, "CreateProject"), (2, "SaveProject")],
            "resolve_mcp.py": [(1, "StartRendering")],
            "new_tool.py": [(1, "ImportMedia"), (2, "SetClipColor"), (3, "DeleteAllRenderJobs"),
                            (4, "OpenPage")],
            "rpresolve/mcp/bad.py": [(1, "DeleteAllRenderJobs"), (2, "ExportProject")],
        })

    def test_a_write_verb_the_layer_does_not_use_yet_is_caught_outside_it(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "script.py").write_text("tl.InsertGeneratorIntoTimeline('x')\n"
                                            "pool.RelinkClips(c, p)\n", encoding="utf-8")
            found = scan_production(root)
        self.assertEqual(found, {"script.py": [(1, "InsertGeneratorIntoTimeline"),
                                               (2, "RelinkClips")]})

    def test_the_verbs_added_later_are_caught_outside_the_layer_by_prefix(self):
        # Names that are on no list: the prefix alone catches them outside rpresolve/.
        for name in ("LoadSomethingNew", "SaveSomethingNew", "GrabSomethingNew",
                     "ExportSomethingNew", "ConvertSomethingNew", "RenderSomethingNew"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                (root / "rpresolve").mkdir()
                (root / "script.py").write_text(f"x.{name}()\n", encoding="utf-8")
                (root / "rpresolve" / "lib.py").write_text(f"x.{name}()\n", encoding="utf-8")
                self.assertEqual(scan_production(root), {"script.py": [(1, name)]})

    # Calls that changed Resolve and that no earlier version of the guard listed.
    NEWLY_COVERED = ("LoadRenderPreset", "SaveAsNewRenderPreset", "LoadBurnInPreset",
                     "LoadLayoutPreset", "SaveLayoutPreset", "Quit", "ConvertTimelineToStereo",
                     "GrabStill", "GrabAllStills", "ExportCurrentFrameAsStill",
                     "ExportTimeline", "RenderLUT", "Export")

    def test_each_newly_covered_call_fails_outside_the_layer_and_passes_inside_it(self):
        for name in self.NEWLY_COVERED:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                (root / "rpresolve").mkdir()
                (root / "script.py").write_text(f"resolve.{name}()\n", encoding="utf-8")
                (root / "rpresolve" / "lib.py").write_text(f"resolve.{name}()\n",
                                                           encoding="utf-8")
                self.assertEqual(scan_production(root), {"script.py": [(1, name)]})

    def test_the_read_calls_the_kept_commands_make_are_not_flagged(self):
        reads = ("GetProjectManager", "GetCurrentProject", "GetProjectListInCurrentFolder",
                 "GetCurrentTimeline", "GetTimelineCount", "GetTimelineByIndex", "GetName",
                 "GetStartFrame", "GetEndFrame", "GetTrackCount", "GetSetting",
                 "GetRenderFormats", "GetRenderCodecs", "GetRenderJobList", "GetItemListInTrack",
                 "GetClipList", "GetSubFolderList", "GetMarkers", "GetUniqueId")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "script.py").write_text("".join(f"x.{name}()\n" for name in reads) +
                                            "raise ImportError('x')\n", encoding="utf-8")
            self.assertEqual(scan_production(root), {})

    def test_only_the_top_level_tests_directory_is_skipped(self):
        # production/tests/ holds the tests and the hand-run live harness: not scanned. A tests/
        # directory anywhere else, under rpresolve/ or beside a new script, is scanned.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for sub in ("tests", "rpresolve/tests", "rpresolve/mcp/tests", "tools/tests"):
                (root / sub).mkdir(parents=True)
            (root / "tests" / "test_a.py").write_text("pm.CreateProject('x')\n", encoding="utf-8")
            (root / "tests" / "live.py").write_text("p.DeleteRenderJob(j)\n", encoding="utf-8")
            (root / "rpresolve" / "tests" / "evil.py").write_text(
                "pm.CreateProject('x')\nproject.StartRendering()\n", encoding="utf-8")
            (root / "rpresolve" / "mcp" / "tests" / "evil.py").write_text(
                "p.DeleteRenderJob(j)\n", encoding="utf-8")
            (root / "tools" / "tests" / "evil.py").write_text("pool.ImportMedia(f)\n",
                                                                encoding="utf-8")
            files = {str(f.relative_to(root)) for f in production_files(root)}
            found = scan_production(root)
        self.assertEqual(files, {"rpresolve/tests/evil.py", "rpresolve/mcp/tests/evil.py",
                                 "tools/tests/evil.py"})
        self.assertEqual(found, {
            "rpresolve/tests/evil.py": [(1, "CreateProject"), (2, "StartRendering")],
            "rpresolve/mcp/tests/evil.py": [(1, "DeleteRenderJob")],
            "tools/tests/evil.py": [(1, "ImportMedia")],
        })


if __name__ == "__main__":
    unittest.main()
