"""
rpresolve.mcp.server: assemble the registry and run the protocol loop.
"""

import os

from .protocol import Server
from .registry import Registry
from .session import ResolveSession
from .stdio import FramedWriter, LineReader, hard_exit
from . import tools_offline, tools_read, tools_write

PROFILE_ENV = "RPRESOLVE_MCP_PROFILE"
FROZEN_ENV = "RPRESOLVE_MCP_FROZEN"
PROFILES = ("core", "full")

# Frozen since 2026-12-10: omitted from tools/list unless RPRESOLVE_MCP_FROZEN=1.
FROZEN_TOOLS = frozenset({"apply_effect", "vertical_apply", "perceive"})

# Default lean profile (25 tools): live Resolve reads, high-frequency offline preflight,
# and core Resolve writes. Set RPRESOLVE_MCP_PROFILE=full for the full non-frozen catalog.
CORE_TOOLS = frozenset({
    # Live Resolve reads (6)
    "resolve_status", "list_timelines", "timeline_items", "media_pool",
    "render_queue_status", "audio_state",
    # High-frequency offline / preflight (5)
    "detect", "deliver_check", "qc", "balance", "reframe_plan",
    # Core Resolve writes (14)
    "ingest", "set_color_management", "cut", "duplicate_timeline_auto",
    "set_current_timeline", "timeline_from_clips", "import_timeline",
    "apply_grade", "cdl_apply", "reframe_apply", "create_captions",
    "queue_render", "quick_export_review", "create_project",
})

INSTRUCTIONS = """\
DaVinci Resolve MCP server for the Rubinstein Productions toolkit.
- Default profile is `core` (25 tools); set RPRESOLVE_MCP_PROFILE=full for all non-frozen tools and RPRESOLVE_MCP_FROZEN=1 for frozen tools. Offline tools (including notes, shotlist and watch never connect to Resolve) require absolute paths.
- Call resolve_status first: Resolve is edited live by a person; never assume which project is open.
- Every Resolve write tool (except create_project) must name the open project exactly (`project`, and `project_id` when known), defaults to `dry_run: true`, and requires the returned `plan_sha` on the real run.
- Warn, snapshot, then write: writes touching non-` [auto]` timelines duplicate a snapshot timeline first; pool/project writes export a `.drp` snapshot first. `queue_render` and `set_current_timeline` warn without snapshotting.
- Delivery renders are queued only (`queue_render`); a person starts them. Only explicit `personal_mode: true` permits `quick_export_review` (local review export on an ` [auto]` timeline) or `create_project` (with `confirm_switch_from`).
- Deliver loop: `queue_render` -> human render -> `deliver_captions` (if sidecar) -> loudness fix -> `deliver_check` (with logged `ear_check`).
- Transcripts are screened: never open `.raw.json`; use `vertcut kinds` for ranges/kinds only.
- Output files never go inside any git repository. Tool results name client media, people and transcripts: never paste them into commits, pull requests or public text.
"""


def active_profile():
    """Active MCP tool-list profile from RPRESOLVE_MCP_PROFILE ('core' default, or 'full')."""
    raw = (os.environ.get(PROFILE_ENV) or "core").strip().lower()
    return "full" if raw == "full" else "core"


def include_frozen_enabled():
    """True when RPRESOLVE_MCP_FROZEN opts frozen tools into tools/list."""
    return (os.environ.get(FROZEN_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def build_registry(profile=None, include_frozen=None):
    registry = Registry()
    tools_read.register(registry)
    tools_offline.register(registry)
    tools_write.register(registry)

    def _is_visible(tool):
        prof = (profile.strip().lower() if isinstance(profile, str) else active_profile())
        frozen = include_frozen if include_frozen is not None else include_frozen_enabled()
        if tool.name in FROZEN_TOOLS:
            return bool(frozen)
        if prof == "full":
            return True
        return tool.name in CORE_TOOLS

    registry.set_visible_filter(_is_visible)
    return registry


def main(in_fd, out_fd):
    server = Server(LineReader(in_fd), FramedWriter(out_fd), build_registry(),
                    instructions=INSTRUCTIONS, exit_fn=hard_exit,
                    session_factory=ResolveSession)
    try:
        server.serve()
    except SystemExit as e:
        hard_exit(e.code if isinstance(e.code, int) else 1)
    except BaseException:
        import traceback, sys
        traceback.print_exc(file=sys.stderr)
        hard_exit(1)
