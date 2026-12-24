"""
rpresolve.mcp.registry: tools and the context a handler runs in.

A Tool is a name, a description, an input JSON Schema, MCP annotations and
a handler(args, ctx) returning a dict. Handlers raise to fail; the protocol
turns any exception into an isError result.

A Tool may also name retired_args: arguments its schema no longer lists,
each with a message saying what to pass instead. The input schema forbids
unknown properties, so without the message a call that still passes one
would hear only "unknown property"; the protocol swaps in the message.
"""

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
         "openWorldHint": False}


class Cancelled(Exception):
    """The client cancelled the request; stop at the next safe point."""


class Tool:
    def __init__(self, name, description, input_schema, handler, title=None,
                 annotations=None, retired_args=None, output_schema=None):
        self.name = name
        self.title = title or name.replace("_", " ")
        self.description = description
        self.input_schema = input_schema
        self.handler = handler
        self.annotations = dict(annotations or READ)
        # {argument name: what to do instead}. Not part of the published schema.
        self.retired_args = dict(retired_args or {})
        self.output_schema = output_schema

    def explain_retired(self, problems, args):
        """problems (schema.validate's messages for args) with the generic
        "unknown property" line for each retired argument the call passed
        replaced by that argument's own message."""
        out = list(problems)
        for name, message in self.retired_args.items():
            generic = f"arguments: unknown property '{name}'"
            if name in args and generic in out:
                out[out.index(generic)] = f"arguments: '{name}' was removed. {message}"
        return out

    def describe(self, with_title=True, with_output_schema=False):
        d = {"name": self.name, "description": self.description,
             "inputSchema": self.input_schema, "annotations": dict(self.annotations)}
        if with_title:
            d["title"] = self.title
            d["annotations"]["title"] = self.title
        if with_output_schema and self.output_schema is not None:
            d["outputSchema"] = self.output_schema
        return d


class Registry:
    def __init__(self):
        self.tools = {}
        self._visible_filter = None

    def add(self, tool):
        if tool.name in self.tools:
            raise ValueError(f"tool '{tool.name}' registered twice")
        self.tools[tool.name] = tool
        return tool

    def get(self, name):
        return self.tools.get(name)

    def list(self):
        return list(self.tools.values())

    def set_visible_filter(self, fn):
        """Set a predicate(tool) -> bool controlling which tools appear in tools/list."""
        self._visible_filter = fn

    def list_visible(self):
        """Tools exposed by tools/list for the active profile; defaults to all registered tools."""
        tools = list(self.tools.values())
        if self._visible_filter is None:
            return tools
        return [t for t in tools if self._visible_filter(t)]


class ToolContext:
    """What a handler may use: the Resolve session, a cancellation check
    (raises Cancelled), and progress reporting."""

    def __init__(self, session=None, is_cancelled=None, send_progress=None, config=None):
        self.session = session
        self._is_cancelled = is_cancelled or (lambda: False)
        self._send_progress = send_progress
        self.config = config or {}

    def cancelled(self):
        return self._is_cancelled()

    def check_cancel(self):
        """Raise Cancelled if the client has cancelled; pass as check_cancel."""
        if self._is_cancelled():
            raise Cancelled("cancelled by the client")

    def progress(self, done, total=None, message=None):
        if self._send_progress:
            self._send_progress(done, total, message)
