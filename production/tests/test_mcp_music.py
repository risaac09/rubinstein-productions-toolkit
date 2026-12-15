"""Tests for the offline `music` MCP tool (status, suggest, blind candidates)."""

import json
import math
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import paths as rppaths  # noqa: E402
from rpresolve.mcp import schema, server  # noqa: E402
from rpresolve.mcp.registry import ToolContext  # noqa: E402


REG = server.build_registry()


def call(args):
    tool = REG.get("music")
    args = schema.with_defaults(tool.input_schema, args)
    errors = schema.validate(tool.input_schema, args)
    if errors:
        raise AssertionError(errors)
    return tool.handler(args, ToolContext())


def _tone(path, freq, seconds=5.0, sr=8000):
    """Write a valid 16-bit stereo PCM WAV with stdlib only (no ffmpeg required in setUp)."""
    n = int(sr * seconds)
    buf = bytearray(n * 4)
    step = 2.0 * math.pi * freq / sr
    for i in range(n):
        v = int(12000 * math.sin(step * i))
        struct.pack_into("<hh", buf, i * 4, v, v)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf)


class TestMusicMCP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "music")
        os.makedirs(self.root)
        self.a = os.path.join(self.root, "ambient_snow.wav")
        self.b = os.path.join(self.root, "driving_pulse.wav")
        _tone(self.a, 220, 6.0)
        _tone(self.b, 440, 6.0)
        lib = {
            "tracks": {
                "aaa111": {
                    "path": "ambient_snow.wav", "artist": "Nord", "title": "Snowfall",
                    "duration_s": 120.0, "bpm": 82.0, "steady": True, "steady_share": 0.95,
                    "lufs": -16.0, "genre": "ambient", "feel": ["calm", "winter"],
                },
                "bbb222": {
                    "path": "driving_pulse.wav", "artist": "Kino", "title": "Stride",
                    "duration_s": 95.0, "bpm": 124.0, "steady": True, "steady_share": 0.98,
                    "lufs": -11.0, "genre": "electronic", "feel": ["driving"],
                },
            },
            "playlists": ["feel-calm"],
        }
        with open(os.path.join(self.root, "library.json"), "w", encoding="utf-8") as f:
            json.dump(lib, f)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_reads_counts_and_config_default(self):
        cfg = os.path.join(self.tmp.name, "pipeline.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"music_root": self.root}, f)
        with mock.patch.dict(os.environ, {"RP_PIPELINE_CONFIG": cfg}):
            res = call({"action": "status"})
        self.assertEqual(res["counts"]["tracks"], 2)
        self.assertEqual(res["counts"]["with_feel"], 2)
        self.assertEqual(res["root"], os.path.abspath(self.root))

    def test_suggest_filters_by_bpm_feel_genre_and_returns_abs_path(self):
        res = call({"action": "suggest", "dir": self.root, "bpm": [75, 90], "feel": ["winter"], "genre": "amb"})
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["tracks"][0]["path"], "ambient_snow.wav")
        self.assertEqual(res["tracks"][0]["abs_path"], os.path.join(self.root, "ambient_snow.wav"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg missing")
    def test_candidates_writes_blind_excerpts_and_refuses_git_tree(self):
        out = os.path.join(self.tmp.name, "excerpts")
        res = call({"action": "candidates", "dir": self.root, "bpm": [70, 140],
                    "out": out, "seconds": 2.0, "limit": 2, "seed": 7})
        self.assertEqual(res["letters"], ["A", "B"])
        self.assertTrue(os.path.isfile(os.path.join(out, "A.m4a")))
        self.assertTrue(os.path.isfile(os.path.join(out, "B.m4a")))
        self.assertTrue(os.path.isfile(res["key_path"]))
        self.assertNotIn("ambient_snow.wav", res["summary"])
        self.assertNotIn("driving_pulse.wav", res["summary"])
        with self.assertRaises(rppaths.OutputRefused):
            call({"action": "candidates", "dir": self.root, "bpm": [70, 140],
                  "out": str(HERE / "bad-out"), "seconds": 2.0})


if __name__ == "__main__":
    unittest.main()
