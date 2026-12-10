"""
Tests for the MCP server core (rpresolve.mcp): the JSON-RPC and MCP
protocol over real pipes, argument validation, stdio isolation, and the
server end to end as a subprocess with Resolve access disabled. Stdlib only;
no Resolve needed, so these also run in CI.

Run: /usr/bin/python3 -m unittest discover production/tests -v
"""

import json
import os
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve.mcp import protocol, schema, tools_read  # noqa: E402
from rpresolve.mcp.registry import READ, Registry, Tool, ToolContext  # noqa: E402
from rpresolve.mcp.stdio import FramedWriter, LineReader  # noqa: E402

SERVER = HERE.parent / "resolve_mcp.py"
OBJ = {"type": "object", "properties": {}, "additionalProperties": False}


class Harness:
    """A Server on two pipes, run in a thread; send() and recv() speak to it."""

    def __init__(self, registry):
        self.req_r, self.req_w = os.pipe()
        self.resp_r, self.resp_w = os.pipe()
        self.exit_codes = []
        self.server = protocol.Server(LineReader(self.req_r), FramedWriter(self.resp_w),
                                      registry, instructions="be careful",
                                      exit_fn=self.exit_codes.append)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.buf = b""

    def _run(self):
        try:
            self.server.serve()
        except SystemExit:
            pass

    def send(self, msg):
        data = msg if isinstance(msg, bytes) else json.dumps(msg).encode()
        os.write(self.req_w, data + b"\n")

    def recv(self, timeout=5.0):
        deadline = time.time() + timeout
        while b"\n" not in self.buf:
            if time.time() > deadline:
                raise AssertionError("no response")
            import select
            r, _, _ = select.select([self.resp_r], [], [], 0.1)
            if r:
                self.buf += os.read(self.resp_r, 65536)
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def nothing(self, wait=0.3):
        import select
        r, _, _ = select.select([self.resp_r], [], [], wait)
        return not r and b"\n" not in self.buf

    def close(self):
        os.close(self.req_w)
        self.thread.join(5)


def init(h, version="2025-06-18"):
    h.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}})
    r = h.recv()
    h.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return r


def registry(extra=()):
    reg = Registry()
    gate = threading.Event()

    def echo(args, ctx):
        return {"summary": "echo", "args": args}

    def slow(args, ctx):
        gate.wait(5)
        return {"summary": "slow", "cancelled": ctx.cancelled()}

    def boom(args, ctx):
        raise ValueError("nope")

    def bye(args, ctx):
        sys.exit(3)

    def chatty(args, ctx):
        print("hello from a tool")
        return {"summary": "chatty"}

    def big(args, ctx):
        return {"summary": "big", "rows": ["x" * 100] * 1000, "plan_sha": "f" * 64, "problems": ["p"]}

    def typed(args, ctx):
        return {"summary": "typed", "n_type": type(args["n"]).__name__}

    reg.add(Tool("echo", "echo", {"type": "object", "properties": {
        "n": {"type": "integer", "minimum": 1, "default": 1}, "s": {"type": "string"}},
        "required": ["s"], "additionalProperties": False}, echo, annotations=READ))
    reg.add(Tool("slow", "slow", OBJ, slow))
    reg.add(Tool("boom", "boom", OBJ, boom))
    reg.add(Tool("bye", "bye", OBJ, bye))
    reg.add(Tool("chatty", "chatty", OBJ, chatty))
    reg.add(Tool("big", "big", OBJ, big))
    reg.add(Tool("typed", "typed", {"type": "object", "properties": {"n": {"type": "integer"}},
                                    "additionalProperties": False}, typed))
    return reg, gate


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.reg, self.gate = registry()
        self.h = Harness(self.reg)

    def tearDown(self):
        self.gate.set()
        try:
            self.h.close()
        except OSError:
            pass

    def test_initialize_negotiates(self):
        r = init(self.h, "2025-06-18")["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertEqual(r["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(r["instructions"], "be careful")
        self.assertIn("title", r["serverInfo"])
        self.assertTrue(self.h.nothing())  # initialized is a notification: no reply

    def test_unknown_version_gets_the_latest(self):
        r = init(self.h, "1999-01-01")["result"]
        self.assertEqual(r["protocolVersion"], protocol.SUPPORTED[0])

    def test_old_version_has_no_structured_content(self):
        init(self.h, "2024-11-05")
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "echo", "arguments": {"s": "x"}}})
        r = self.h.recv()["result"]
        self.assertNotIn("structuredContent", r)
        self.assertEqual(json.loads(r["content"][0]["text"])["args"], {"s": "x", "n": 1})

    def test_tools_list_and_call(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in self.h.recv()["result"]["tools"]}
        self.assertEqual(set(tools), {"echo", "slow", "boom", "bye", "chatty", "big", "typed"})
        self.assertTrue(tools["echo"]["annotations"]["readOnlyHint"])
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "echo", "arguments": {"s": "hi", "n": 2}}})
        r = self.h.recv()["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(r["structuredContent"]["args"], {"s": "hi", "n": 2})

    def test_errors(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "nope"})
        self.assertEqual(self.h.recv()["error"]["code"], protocol.METHOD_NOT_FOUND)
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "missing", "arguments": {}}})
        self.assertEqual(self.h.recv()["error"]["code"], protocol.INVALID_PARAMS)
        self.h.send(b"{not json")
        r = self.h.recv()
        self.assertEqual((r["id"], r["error"]["code"]), (None, protocol.PARSE_ERROR))
        self.h.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "echo", "arguments": {"n": 0, "extra": 1}}})
        r = self.h.recv()["result"]
        self.assertTrue(r["isError"])
        text = r["content"][0]["text"]
        self.assertIn("missing required 's'", text)
        self.assertIn("unknown property 'extra'", text)
        self.assertIn("below the minimum", text)

    def test_tool_failures_are_results_and_the_server_lives(self):
        init(self.h)
        for rid, name in ((1, "boom"), (2, "bye")):
            self.h.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                         "params": {"name": name, "arguments": {}}})
            r = self.h.recv()["result"]
            self.assertTrue(r["isError"], name)
        self.h.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(self.h.recv(), {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_prints_are_captured_not_sent(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "chatty", "arguments": {}}})
        r = self.h.recv()["result"]
        self.assertEqual(r["structuredContent"]["log"], "hello from a tool\n")

    def test_ping_answers_while_a_tool_runs(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "slow", "arguments": {}}})
        time.sleep(0.2)
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(self.h.recv()["id"], 2)
        self.gate.set()
        self.assertEqual(self.h.recv()["id"], 1)

    def test_cancellation(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "slow", "arguments": {}}})
        time.sleep(0.2)
        # queued behind the running call, then cancelled: dropped, never run
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "echo", "arguments": {"s": "x"}}})
        self.h.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": 2, "reason": "test"}})
        # the running call is cancelled too: it gets no response
        self.h.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": 1}})
        time.sleep(0.2)
        self.gate.set()
        self.h.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(self.h.recv()["id"], 3)
        self.assertTrue(self.h.nothing(0.5))

    def test_batches_only_under_2025_03_26(self):
        init(self.h, "2025-06-18")
        self.h.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        self.assertEqual(self.h.recv()["error"]["code"], protocol.INVALID_REQUEST)

    def test_a_batch_gets_one_array_reply(self):
        init(self.h, "2025-03-26")
        self.h.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "echo", "arguments": {"s": "b"}}}])
        reply = self.h.recv()
        self.assertIsInstance(reply, list)
        self.assertEqual([r["id"] for r in reply], [1, 2])

    def test_oversized_results_drop_the_structured_copy(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "big", "arguments": {}}})
        r = self.h.recv()["result"]
        self.assertNotIn("structuredContent", r)
        self.assertIn("truncated;", r["content"][0]["text"])
        self.assertLess(len(r["content"][0]["text"]), protocol.MAX_TEXT + 400)

    def test_a_cut_result_keeps_plan_sha_and_problems_up_front(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "big", "arguments": {}}})
        text = self.h.recv()["result"]["content"][0]["text"]
        head = json.loads(text[:text.index("\n... [")])
        self.assertEqual(head, {"summary": "big", "plan_sha": "f" * 64, "problems": ["p"]})

    def test_whole_floats_arrive_as_integers(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "typed", "arguments": {"n": 2.0}}})
        self.assertEqual(self.h.recv()["result"]["structuredContent"]["n_type"], "int")

    def test_malformed_input_gets_an_error_and_the_server_keeps_serving(self):
        init(self.h)
        ok = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
              "params": {"name": "echo", "arguments": {}}}
        for raw, code in [
                (b"not json", protocol.PARSE_ERROR),
                (b"[1, 2]", protocol.INVALID_REQUEST),  # a batch, refused under 2025-06-18
                (b"42", protocol.INVALID_REQUEST),
                (b'"hi"', protocol.INVALID_REQUEST),
                (b'{"id": 1, "method": "ping"}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": [1], "method": "ping"}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": null, "method": "ping"}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": 1, "method": ["ping"]}', protocol.INVALID_REQUEST),
                (b'{"jsonrpc": "2.0", "id": 1, "method": {"a": 1}}', protocol.INVALID_REQUEST)]:
            with self.subTest(raw=raw):
                self.h.send(raw)
                self.assertEqual(self.h.recv()["error"]["code"], code)
                self.h.send(ok)
                self.assertEqual(self.h.recv()["id"], 9)

    def test_a_request_without_a_method_is_refused_and_a_response_is_ignored(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1})
        self.assertEqual(self.h.recv()["error"]["code"], protocol.INVALID_REQUEST)
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": None})
        self.assertEqual(self.h.recv()["error"]["code"], protocol.INVALID_REQUEST)
        self.h.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "x"}})
        self.assertTrue(self.h.nothing())

    def test_params_may_be_omitted_or_null(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": None})
        self.assertIn("tools", self.h.recv()["result"])
        self.assertTrue(self.h.server.initialized)  # the notification carried no params

    def test_a_bad_params_shape_gets_invalid_params(self):
        init(self.h)
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1]})
        self.assertEqual(self.h.recv()["error"]["code"], protocol.INVALID_PARAMS)
        self.h.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(self.h.recv()["id"], 2)

    def test_malformed_notifications_get_no_reply_and_do_not_stop_the_server(self):
        init(self.h)
        for params in ([1, 2], "x", 5, {"requestId": [1]}, {"requestId": {"a": 1}},
                       {"requestId": True}, {"requestId": None}):
            self.h.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params})
        self.h.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": [1]})
        self.assertTrue(self.h.nothing())
        self.h.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(self.h.recv()["id"], 3)

    def test_a_malformed_batch_member_is_answered_inside_the_batch(self):
        init(self.h, "2025-03-26")
        self.h.send([{"jsonrpc": "2.0", "id": [1], "method": "ping"}, 7,
                     {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                     {"jsonrpc": "2.0", "method": ["x"]}])
        r = self.h.recv()
        self.assertEqual([m.get("error", {}).get("code") for m in r],
                         [protocol.INVALID_REQUEST, protocol.INVALID_REQUEST, None,
                          protocol.INVALID_REQUEST])
        self.assertEqual(r[2]["id"], 2)

    def test_eof_exits_zero(self):
        init(self.h)
        self.h.close()
        self.assertEqual(self.h.exit_codes, [0])


class TestRetiredArguments(unittest.TestCase):
    """A schema that forbids unknown properties would answer an argument a
    tool has dropped with "unknown property"; retired_args says what to pass."""

    SCHEMA = {"type": "object", "required": ["new"], "additionalProperties": False,
              "properties": {"new": {"type": "string"}}}

    def setUp(self):
        reg = Registry()
        reg.add(Tool("moved", "moved", self.SCHEMA, lambda args, ctx: {"summary": "ran"},
                     retired_args={"old": "Pass 'new' instead."}))
        self.h = Harness(reg)
        init(self.h)

    def tearDown(self):
        try:
            self.h.close()
        except OSError:
            pass

    def call(self, arguments):
        self.h.send({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                     "params": {"name": "moved", "arguments": arguments}})
        return self.h.recv()["result"]

    def test_a_retired_argument_is_told_what_replaced_it(self):
        r = self.call({"new": "x", "old": "y"})
        self.assertTrue(r["isError"])
        errors = json.loads(r["content"][0]["text"])["errors"]
        self.assertEqual(errors, ["arguments: 'old' was removed. Pass 'new' instead."])

    def test_other_unknown_arguments_keep_the_generic_message(self):
        r = self.call({"new": "x", "old": "y", "other": 1})
        errors = json.loads(r["content"][0]["text"])["errors"]
        self.assertEqual(errors, ["arguments: 'old' was removed. Pass 'new' instead.",
                                  "arguments: unknown property 'other'"])

    def test_the_schema_a_client_sees_does_not_list_it(self):
        self.h.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool = self.h.recv()["result"]["tools"][0]
        self.assertEqual(tool["inputSchema"], self.SCHEMA)
        self.assertNotIn("old", json.dumps(tool))

    def test_a_valid_call_is_untouched(self):
        r = self.call({"new": "x"})
        self.assertFalse(r["isError"])
        self.assertEqual(r["structuredContent"]["summary"], "ran")


class TestSchema(unittest.TestCase):
    S = {"type": "object", "required": ["paths"], "additionalProperties": False, "properties": {
        "paths": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
        "mode": {"type": "string", "enum": ["a", "b"]},
        "n": {"type": "integer", "minimum": 1, "maximum": 5},
        "name": {"type": "string", "pattern": r" \[auto\]$"}}}

    def test_valid_and_invalid(self):
        self.assertEqual(schema.validate(self.S, {"paths": ["/x"], "n": 3, "name": "T [auto]"}), [])
        errs = schema.validate(self.S, {"paths": [], "mode": "c", "n": 9, "name": "T", "z": 1})
        self.assertEqual(len(errs), 5, errs)
        self.assertTrue(schema.validate(self.S, {"paths": [""]}))
        self.assertTrue(schema.validate(self.S, {"paths": ["/x"], "n": True}))  # bool is no integer
        self.assertEqual(schema.validate(self.S, {"paths": ["/x"], "n": 2.0}), [])
        self.assertEqual(schema.with_defaults({"properties": {"k": {"default": 4}}}, {}), {"k": 4})


class TestSchemaKeywords(unittest.TestCase):
    """One passing and one failing case per keyword the tool schemas use."""

    def check(self, sch, good, bad):
        self.assertEqual(schema.validate(sch, good), [], good)
        self.assertTrue(schema.validate(sch, bad), bad)

    def test_types(self):
        self.check({"type": "integer"}, 3, 3.5)
        self.check({"type": "integer"}, 3, True)  # bool is not an integer
        self.check({"type": "number"}, 2.5, False)
        self.check({"type": "number"}, 2, "2")
        self.check({"type": "string"}, "a", 1)
        self.check({"type": "boolean"}, True, 1)
        self.check({"type": "array"}, [], {})
        self.check({"type": "object"}, {}, [])
        self.check({"type": ["string", "null"]}, None, 1)

    def test_enum_does_not_confuse_bool_and_int(self):
        self.check({"enum": [1, "a"]}, 1, True)
        self.check({"enum": [True]}, True, 1)

    def test_pattern_is_a_search_and_a_closing_dollar_is_the_end(self):
        self.check({"type": "string", "pattern": r"^SW\d+$"}, "SW1", "SW1\n")
        self.check({"type": "string", "pattern": r" \[auto\]$"}, "T [auto]", "T [auto]\n")
        self.check({"type": "string", "pattern": r"[a-z]+"}, "1abc1", "123")

    def test_minlength(self):
        self.check({"type": "string", "minLength": 2}, "ab", "a")

    def test_array_keywords(self):
        self.check({"type": "array", "minItems": 1}, [1], [])
        self.check({"type": "array", "maxItems": 1}, [1], [1, 2])
        self.check({"type": "array", "uniqueItems": True}, [1, 2], [1, 1])
        self.check({"type": "array", "uniqueItems": True}, [1, True], [{"a": 1}, {"a": 1}])
        self.check({"type": "array", "items": {"type": "integer"}}, [1], [1, "x"])

    def test_minimum_maximum_and_non_finite(self):
        self.check({"type": "number", "minimum": 1}, 1, 0.5)
        self.check({"type": "number", "maximum": 5}, 5, 5.1)
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertTrue(schema.validate({"type": "number", "minimum": 0, "maximum": 5}, bad))
            self.assertTrue(schema.validate({"type": "number"}, bad))

    def test_required_and_additional_properties(self):
        s = {"type": "object", "required": ["a"], "additionalProperties": False,
             "properties": {"a": {"type": "integer"}}}
        self.check(s, {"a": 1}, {})
        self.check(s, {"a": 1}, {"a": 1, "b": 2})
        self.check({"type": "object", "properties": {"a": {}}}, {"a": 1, "b": 2}, [])  # open by default
        self.check(s, {"a": 1}, {"a": True})

    def test_nested_items_and_properties(self):
        s = {"type": "object", "properties": {"rows": {"type": "array", "items": {
            "type": "object", "required": ["n"], "properties": {
                "n": {"type": "integer", "minimum": 0}}}}}}
        self.check(s, {"rows": [{"n": 1}]}, {"rows": [{"n": 1}, {"n": -1}]})
        self.check(s, {"rows": [{"n": 1}]}, {"rows": [{}]})

    def test_coerce_reaches_into_arrays_and_objects(self):
        s = {"type": "object", "properties": {
            "a": {"type": "array", "items": {"type": "integer"}},
            "o": {"type": "object", "properties": {"n": {"type": "integer"}}},
            "x": {"type": "number"}}}
        out = schema.coerce(s, {"a": [2.0, 3], "o": {"n": 4.0}, "x": 1.0, "free": 5.0})
        self.assertEqual(out, {"a": [2, 3], "o": {"n": 4}, "x": 1.0, "free": 5.0})
        self.assertTrue(all(type(v) is int for v in out["a"]))
        self.assertIs(type(out["o"]["n"]), int)
        self.assertIs(type(out["x"]), float)
        self.assertIs(type(schema.coerce({"type": ["integer", "null"]}, 3.0)), int)


class TestStdioIsolation(unittest.TestCase):
    def test_noise_never_reaches_the_protocol(self):
        p = subprocess.Popen([sys.executable, str(HERE / "mcp_noisy_server.py")],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "noisy", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"}]
        out, err = p.communicate(b"".join(json.dumps(r).encode() + b"\n" for r in reqs), timeout=30)
        lines = [json.loads(l) for l in out.decode().splitlines()]  # every line is JSON
        by_id = {m["id"]: m for m in lines}
        self.assertEqual(set(by_id), {1, 2, 3})  # the ping after cat still arrived
        self.assertEqual(by_id[2]["result"]["structuredContent"]["cat_read"], "")
        self.assertIn(b"native write to fd 1", err)
        self.assertIn(b"child stdout", err)
        self.assertEqual(p.returncode, 0)


class TestServerInfo(unittest.TestCase):
    """resolve_status: the commit loaded at start against the commit on disk."""

    A, B = "abc1234" + "0" * 33, "def5678" + "0" * 33  # full SHAs
    A2 = "abc1234e" + "1" * 32  # another commit whose first seven digits are A's

    def info(self, loaded, disk, short=7):
        """loaded and disk are full SHAs (None: git failed); git now prints `short` digits."""
        def git(*a):
            if a == ("rev-parse", "HEAD"):
                return disk
            return disk and disk[:short] if a == ("rev-parse", "--short", "HEAD") else None
        with mock.patch.object(tools_read, "LOADED_COMMIT", loaded and loaded[:7]), \
                mock.patch.object(tools_read, "LOADED_SHA", loaded), \
                mock.patch.object(tools_read, "_git", git):
            return tools_read._server_info()

    def test_same_commit_is_not_stale(self):
        i = self.info(self.A, self.A)
        self.assertEqual((i["loaded_commit"], i["commit"], i["stale"]), ("abc1234",) * 2 + (False,))

    def test_a_different_commit_on_disk_is_stale(self):
        i = self.info(self.A, self.B)
        self.assertEqual((i["loaded_commit"], i["commit"], i["stale"]),
                         ("abc1234", "def5678", True))

    def test_a_longer_short_sha_compares_the_full_commit(self):
        self.assertFalse(self.info(self.A, self.A, short=8)["stale"])  # git grew the abbreviation
        self.assertTrue(self.info(self.A, self.A2, short=8)["stale"])  # abc1234e is not abc1234

    def test_no_git_is_unknown_not_fresh(self):
        self.assertIsNone(self.info(None, None)["stale"])
        self.assertIsNone(self.info(None, self.A)["stale"])  # git failed at start
        self.assertIsNone(self.info(self.A, None)["stale"])

    def test_the_summary_says_staleness_cannot_be_judged(self):
        class Session:
            def get(self):
                from rpresolve import api
                raise api.ResolveAPIError("down")
        with mock.patch.object(tools_read, "LOADED_SHA", None), \
                mock.patch.object(tools_read, "_git", lambda *a: None):
            r = tools_read.resolve_status({}, ToolContext(session=Session()))
        self.assertIsNone(r["server"]["stale"])
        self.assertIn("staleness cannot be judged", r["summary"])

    def test_mounts_name_each_volume_but_the_boot_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(tools_read._mounts(d), ["none"])
            os.symlink("/", os.path.join(d, "Boot"))
            self.assertEqual(tools_read._mounts(d), ["none"])
            os.mkdir(os.path.join(d, "Media"))
            self.assertEqual(tools_read._mounts(d), ["Media mounted"])
        self.assertEqual(tools_read._mounts("/no/such/volumes"), ["none"])


class TestScriptingChangelog(unittest.TestCase):
    """resolve_status: Blackmagic's dated scripting changelog against the toolkit's audit."""

    def scripting(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "CHANGELOG.md")
            if text is not None:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            with mock.patch.object(tools_read, "SCRIPTING_CHANGELOG", path):
                return tools_read._scripting_info()

    def doc(self, date, version="21.3"):
        return f"# DaVinci Resolve Scripting API Changelog\n\n*Last Updated: {date}*\n\n## {version}\n- x\n"

    def test_a_newer_date_is_changed(self):
        s = self.scripting(self.doc("5 Dec 2026", "21.3"))
        self.assertTrue(s["changed"])
        self.assertEqual((s["last_updated"], s["newest_version"]), ("5 Dec 2026", "21.3"))
        self.assertEqual((s["audited_date"], s["audited_version"]),
                         (tools_read.SCRIPTING_AUDITED_DATE, tools_read.SCRIPTING_AUDITED_VERSION))

    def test_a_newer_version_is_changed_even_when_the_date_does_not_read(self):
        for date in ("5 Sept 2026", "November 5, 2026", "2026-11-05", "5th November 2026"):
            self.assertTrue(self.scripting(self.doc(date, "21.3"))["changed"], date)
        undated = "# DaVinci Resolve Scripting API Changelog\n\n## 21.3\n- x\n"
        self.assertTrue(self.scripting(undated)["changed"])

    def test_the_same_or_an_older_date_is_unchanged(self):
        same = self.doc(tools_read.SCRIPTING_AUDITED_DATE, tools_read.SCRIPTING_AUDITED_VERSION)
        self.assertIs(self.scripting(same)["changed"], False)
        self.assertIs(self.scripting(self.doc("1 Jan 2026", tools_read.SCRIPTING_AUDITED_VERSION))["changed"], False)

    def test_a_full_month_name_parses(self):
        self.assertTrue(self.scripting(self.doc("5 December 2026"))["changed"])
        self.assertIs(self.scripting(self.doc("5 November 2026", "21.2"))["changed"], True)
        self.assertIs(self.scripting(self.doc("1 January 2026", tools_read.SCRIPTING_AUDITED_VERSION))["changed"], False)

    def test_a_new_version_heading_is_changed_on_the_audited_date(self):
        self.assertTrue(self.scripting(self.doc(tools_read.SCRIPTING_AUDITED_DATE, "21.3"))["changed"])
        self.assertIs(self.scripting(self.doc(tools_read.SCRIPTING_AUDITED_DATE,
                                              tools_read.SCRIPTING_AUDITED_VERSION))["changed"], False)

    def test_an_unreadable_date_says_so_in_the_summary(self):
        class Session:
            def get(self):
                from rpresolve import api
                raise api.ResolveAPIError("down")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "CHANGELOG.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.doc("5 Sept 2026", tools_read.SCRIPTING_AUDITED_VERSION))
            with mock.patch.object(tools_read, "SCRIPTING_CHANGELOG", path):
                r = tools_read.resolve_status({}, ToolContext(session=Session()))
        self.assertIsNone(r["scripting"]["changed"])
        self.assertIn("scripting changelog date could not be read", r["summary"])

    def test_a_missing_file_cannot_be_judged(self):
        self.assertIsNone(self.scripting(None)["changed"])

    def test_a_malformed_file_cannot_be_judged(self):
        self.assertIsNone(self.scripting("nothing useful\n")["changed"])
        self.assertIsNone(self.scripting(self.doc("someday", tools_read.SCRIPTING_AUDITED_VERSION))["changed"])

    def test_the_summary_names_both_dates_only_when_changed(self):
        class Session:
            def get(self):
                from rpresolve import api
                raise api.ResolveAPIError("down")
        for date, expect in (("5 Dec 2026", True), ("4 Nov 2026", False)):
            version = "21.3" if expect else tools_read.SCRIPTING_AUDITED_VERSION
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "CHANGELOG.md")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.doc(date, version))
                with mock.patch.object(tools_read, "SCRIPTING_CHANGELOG", path):
                    r = tools_read.resolve_status({}, ToolContext(session=Session()))
            self.assertEqual("scripting changelog" in r["summary"], expect)
            if expect:
                self.assertIn("5 Dec 2026", r["summary"])
                self.assertIn(tools_read.SCRIPTING_AUDITED_DATE, r["summary"])


class TestEndToEnd(unittest.TestCase):
    def test_server_without_resolve(self):
        env = dict(os.environ, RPRESOLVE_MCP_NO_RESOLVE="1")
        p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "resolve_status", "arguments": {}}}]
        out, err = p.communicate(b"".join(json.dumps(r).encode() + b"\n" for r in reqs), timeout=60)
        by_id = {m["id"]: m for m in (json.loads(l) for l in out.decode().splitlines())}
        self.assertEqual(p.returncode, 0, err.decode()[-500:])
        self.assertIn("resolve_status", [t["name"] for t in by_id[2]["result"]["tools"]])
        status = by_id[3]["result"]["structuredContent"]
        self.assertFalse(status["resolve"]["connected"])
        self.assertIn("server", status)


if __name__ == "__main__":
    unittest.main()
