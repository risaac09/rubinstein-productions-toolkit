"""
The live harness's material kit (live_kit.py): its command reaches every
registered write tool outside the documented dry runs, and the kit it builds passes
its own offline check (detect pins the clips, endcheck passes the cut, the
sync pair measures its offset, the framing has a crop per item, crops.json
is reviewed). Nothing here touches Resolve.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import live_kit  # noqa: E402
import live_mcp_sandbox as harness  # noqa: E402
from rpresolve import cutlist  # noqa: E402
from test_live_harness_coverage import write_tools  # noqa: E402


class TestKitCommand(unittest.TestCase):
    def args(self):
        return harness.parser().parse_args(live_kit.command("/kit", "t")[2:])

    def test_the_command_reaches_every_write_tool_except_the_dry_runs(self):
        real = harness.cases(self.args())
        self.assertFalse(real.intersection(harness.NEVER))
        self.assertEqual(real | set(harness.NEVER), write_tools())

    def test_what_never_runs_says_why(self):
        self.assertEqual(set(harness.NEVER), {"set_color_management", "smart_reframe", "normalize_audio",
                                              "create_project", "quick_export_review", "extras_package"})
        self.assertTrue(all(reason.strip() for reason in harness.NEVER.values()))
        self.assertIn("fresh, empty project", harness.NEVER["set_color_management"])
        self.assertIn("a person's yes", harness.NEVER["extras_package"])

    def test_no_pool_argument_is_needed(self):
        a = self.args()
        self.assertEqual([a.bin, a.camera_bins, a.silent_timeline, a.retag], [None] * 4)

    def test_the_minimal_command_runs_only_the_every_run_tools(self):
        a = harness.parser().parse_args(["--project", "P Sandbox", "--project-id", "x",
                                         "--timeline", "t", "--lut", "l"])
        self.assertEqual(harness.cases(a), harness.EVERY_RUN)

    def test_every_run_names_registered_write_tools(self):
        self.assertLessEqual(harness.EVERY_RUN | set(harness.NEVER), write_tools())


def _missing():
    if not (shutil.which(cutlist.FFMPEG) and shutil.which(live_kit.detect.FFPROBE)):
        return "the kit is made with ffmpeg"
    if not os.access(live_kit.detect.EXIFTOOL, os.X_OK):
        return "the kit's clips are checked with detect, which reads them with exiftool"
    if importlib.util.find_spec("numpy") is None:
        return "the kit's sync pair is measured with numpy"
    return None


@unittest.skipIf(_missing(), _missing() or "")
class TestKitBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "kit"
        cls.n = live_kit.build(cls.out, "t")  # raises SystemExit when its own check fails

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_every_file_the_command_names_exists(self):
        a = harness.parser().parse_args(live_kit.command(self.out.resolve(), "t")[2:])
        for p in (a.ingest, a.manifest, a.fcpxml, a.method_manifest, a.reframe_plan, a.crops,
                  a.render_dir, *a.sync):
            self.assertTrue(Path(p).exists(), p)

    def test_the_framing_plan_fits_the_method_timeline(self):
        plan = json.loads(self.n["framing"].read_text())
        self.assertEqual((plan["out"], plan["scaling"]), (live_kit.METHOD_SIZE, "scaleToCrop"))
        self.assertEqual({i["move"] for i in plan["items"]}, {"zoom+pan"})

    def test_crops_name_the_method_timeline_items(self):
        crops = json.loads(self.n["crops"].read_text())
        method = json.loads(self.n["method"].read_text())
        self.assertTrue(crops["reviewed"])
        self.assertEqual([c["path"] for c in crops["items"]],
                         [s["path"] for s in method["sources"]])

    def test_a_second_build_into_the_same_folder_is_refused(self):
        with self.assertRaises(SystemExit):
            live_kit.build(self.out, "u")


if __name__ == "__main__":
    unittest.main()
