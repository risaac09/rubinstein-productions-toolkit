"""
rpresolve.mcp.server: assemble the registry and run the protocol loop.
"""

from .protocol import Server
from .registry import Registry
from .session import ResolveSession
from .stdio import FramedWriter, LineReader, hard_exit
from . import tools_offline, tools_read, tools_write

INSTRUCTIONS = """\
Tools for DaVinci Resolve through the Rubinstein Productions toolkit.
- card_show, card_check, sheets and card_set (which writes only a card's record: squeeze answers and the project) never connect to Resolve; paths must be absolute.
- music, detect, survey, measure, endcheck, selects, reframe_plan, deliver_check, deliver_captions, sync_measure, trim_review, shoot_table, qc, pipeline_proof, deliver_manifest, perceive, audio_report, overlay_check, ograf_template_check, balance, notes, shotlist and watch never connect to Resolve; paths must be absolute.
- Footage-first edits go: sheets, shot list, notes, draft, watch, pick, build.
- Before any Resolve tool, call resolve_status. Resolve is edited live by a person: never assume which project is open.
- Except for create_project, every write tool must name the open project exactly (project, and project_id when you have it).
- Write tools default to a dry run. Show the plan, then run for real with the plan_sha it returned.
- Warn, snapshot, then write: a write that reaches past what these tools made is not refused for that alone. Its dry run lists each case in warnings and starts the summary with WARNING; show those to the person. A real run onto a timeline whose name does not end " [auto]" first duplicates it as "<name> [snapshot YYYY-MM-DD HHMMSS]" (the current timeline is put back); a real run that changes a pool clip or a project setting (set_color_management, relink, link_proxies, clip_keywords, camera_bins, retag_input_space, assemble_timeline's Pixel Aspect Ratio on a clip already in the pool) first saves the project and exports a .drp to the snapshot folder. A failed snapshot stops the write. The result's snapshot names what was taken. queue_render and set_current_timeline warn and take none: they change no timeline. Still refused: a project name or id that does not match, a missing or stale plan_sha, an index off the track or given twice, nothing to set, a clip not found, offline or ambiguous (reported, never guessed), a relink file that does not verify as the same take (never on a name alone; online clips only with online true), a remote grade version, a non-default graph without overwrite, a new timeline that exists or does not end " [auto]". A person starts delivery renders. Only personal_mode permits quick_export_review to start a local review render or create_project to create a fresh personal project with explicit switch confirmation.
- Deliverables: queue_render with a destination names the file by the house rule; with destinations it queues one job each for several (a master and the web files) under one plan_sha. After the operator renders it: deliver_captions for a sidecar destination (Resolve's .ttml to a zero-based .srt), the loudness fix, then deliver_check.
- Captions: create_captions transcribes an [auto] timeline with line lengths for its shape; queue a captioned destination after it. Its dry run warns where a source's kinds sidecar says the audio is sung or music: Resolve's captions cannot skip it, so relabel or delete those caption blocks by hand.
- Transcripts are screened: text withheld as singing, music or a hallucination is a [label] with no words. Never open a .raw.json; to look at a clip, run `vertcut kinds`, which prints kinds and time ranges only.
- Dual-system sound: sync_measure first; sync stacks the pair on a new [auto] timeline at that offset. Drift is reported, never corrected; a multicam clip stays a hand step.
- Reframes: reframe_plan writes a copy of the manifest with a crop per span, checked against the face on sampled frames; cut builds the 9:16 and 1:1 versions from that copy (aspects). A version with no crop is named unreframed and not built.
- Framing: reframe_plan with items (a timeline's clips, with stills for BRAW) writes a framing plan for one shape, the master timeline's own included; every crop keeps the whole head with room above it, and an item that centre fill already frames says move none. reframe_apply writes that plan onto an [auto] timeline whose size and input scaling match it.
- Method edits: assemble_timeline builds a method manifest as a new [auto] timeline from clips at any frame rate, with its music on A1; apply_effect adds each entry of the manifest's effects; vertical_apply finishes a reviewed copy at 9:16.
- Project setup: a person makes the project in Resolve; set_color_management then sets its colour science (best on a fresh, empty project; any other gets a warning and a .drp snapshot), and ingest tags the media. camera_bins sorts clips already in the pool into <parent>/<camera> bins from their camera metadata (detect where it is empty), additive, with a .drp snapshot first. retag_input_space sets Input Color Space and Data Level on clips already in the pool from detect (a review or corrupt row needs a person; offline and BRAW clips are not touched; a graded clip is a WARNING), with a .drp snapshot first.
- Looking at a build: set_current_timeline makes a named timeline current (another than [auto] with a warning) (frame-reading tools render only the current one) and returns previous; restore_to puts the operator's own back.
- Ordered timelines: timeline_from_clips builds a new [auto] timeline from the clips in a bin, or named clips, in name, path or given order; picture only, every item read back.
- Stabilization: stabilize calls Resolve's Stabilize() on items of a timeline (an [auto] one, or another after a snapshot); it reports what Stabilize() returned and cannot verify the effect (not visible through GetProperty). Stabilize a sample first (max_items).
- Edit methods: edit_methods lists the recipes; methods.to_manifest turns one and the clips chosen for its slots into a manifest for interchange and import_timeline; apply_effect then puts each listed Fusion macro on its clip of the [auto] timeline (a dissolve is not counted) as a new comp, read back. Three macros need a person's eye before delivery (fusion-macros.md).
- Colour and stills: cdl_apply sets one node's CDL and reads it back with GetCDL; copy_grade copies one item's grade onto others of its track (a target graph that is not default needs overwrite); color_versions adds or loads a local grade version, selects a take or puts items in an existing colour group; export_frame writes a timeline frame or region to an image file (nothing in the project changes); text over a clip goes through apply_effect's text-word macro, never Resolve's title insert, which ripples the timeline. All four plan first, and on a timeline a person made they warn and snapshot it first.
- Trim review proposes and deletes nothing: trim_review writes the TSV, trim_review_markers marks a timeline.
- Output files never go inside a git repository.
- Tool results name client media, people and transcripts. Never paste them into commits, pull requests or anything public.
"""


def build_registry():
    registry = Registry()
    tools_read.register(registry)
    tools_offline.register(registry)
    tools_write.register(registry)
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
