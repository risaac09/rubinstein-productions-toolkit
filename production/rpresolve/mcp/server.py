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
- detect, survey, measure, endcheck, selects, reframe_plan, deliver_check, deliver_captions, sync_measure, trim_review, shoot_table, qc, pipeline_proof, deliver_manifest, perceive, audio_report, overlay_check, ograf_template_check, notes, shotlist and watch never connect to Resolve; paths must be absolute.
- Footage-first edits go: sheets, shot list, notes, draft, watch, pick, build.
- Before any Resolve tool, call resolve_status. Resolve is edited live by a person: never assume which project is open.
- Every write tool must name the open project exactly (project, and project_id when you have it).
- Write tools default to a dry run. Show the plan, then run for real with the plan_sha it returned.
- Additive only: nothing that existed before is modified; grades go only onto timelines whose name ends " [auto]"; renders are queued, never started, and only for those timelines. There are seven exceptions. One is set_color_management, which sets colour science on a fresh project (no timeline, no clip) and refuses any other. The other is relink, which points a clip that is offline at plan time at a file that verifies as the same take (timecode, frames, resolution and frame rate; never on a name alone, never an online clip, never a still). The third is stabilize, which runs the stabilizer on items, only on [auto] timelines. The fourth is reframe_apply, which sets Zoom, Pan and Tilt on items, only on [auto] timelines; transform_apply sets Rotation Angle, Zoom, Pan and Tilt from an explicit per-item list on the same terms (a clip filmed sideways or upside down); vertical_apply does the same for a 9:16 copy (Scaling, Pan, Tilt and the centres of its rp-fx comps). The fifth is link_proxies, which links a BRAW clip to its proxy and sets the project to prefer proxies. The sixth is assemble_timeline, which sets a pool clip's Pixel Aspect Ratio (PAR, nothing else) to the squeeze a person recorded for its card, only on a clip that reads Square or is imported by that run, never on a BRAW file, with read-back; a clip that already holds another non-square value is reported and left alone. The seventh is clip_keywords, which appends keywords after a pool clip's existing ones and sets its Description only where that is empty, with read-back; another description is reported and left alone. Nothing else of the clip is touched, and a clip not found, offline or ambiguous is reported, never guessed.
- Deliverables: queue_render with a destination names the file by the house rule. After the operator renders it: deliver_captions for a sidecar destination (Resolve's .ttml to a zero-based .srt), the loudness fix, then deliver_check.
- Captions: create_captions transcribes an [auto] timeline with line lengths for its shape; queue a captioned destination after it. Its dry run warns where a source's kinds sidecar says the audio is sung or music: Resolve's captions cannot skip it, so relabel or delete those caption blocks by hand.
- Transcripts are screened: text withheld as singing, music or a hallucination is a [label] with no words. Never open a .raw.json; to look at a clip, run `vertcut kinds`, which prints kinds and time ranges only.
- Dual-system sound: sync_measure first; sync stacks the pair on a new [auto] timeline at that offset. Drift is reported, never corrected; a multicam clip stays a hand step.
- Reframes: reframe_plan writes a copy of the manifest with a crop per span, checked against the face on sampled frames; cut builds the 9:16 and 1:1 versions from that copy (aspects). A version with no crop is named unreframed and not built.
- Framing: reframe_plan with items (a timeline's clips, with stills for BRAW) writes a framing plan for one shape, the master timeline's own included; every crop keeps the whole head with room above it, and an item that centre fill already frames says move none. reframe_apply writes that plan onto an [auto] timeline whose size and input scaling match it.
- Method edits: assemble_timeline builds a method manifest as a new [auto] timeline from clips at any frame rate, with its music on A1; apply_effect adds each entry of the manifest's effects; vertical_apply finishes a reviewed copy at 9:16.
- Project setup: a person makes the project in Resolve; set_color_management then sets its colour science (a fresh, empty project only), and ingest tags the media.
- Looking at a build: set_current_timeline makes a named [auto] timeline current (frame-reading tools render only the current one) and returns previous; restore_to puts the operator's own back.
- Ordered timelines: timeline_from_clips builds a new [auto] timeline from the clips in a bin, or named clips, in name, path or given order; picture only, every item read back.
- Stabilization: stabilize calls Resolve's Stabilize() on items of an [auto] timeline only; it reports what Stabilize() returned and cannot verify the effect (not visible through GetProperty). Stabilize a sample first (max_items).
- Edit methods: edit_methods lists the recipes; methods.to_manifest turns one and the clips chosen for its slots into a manifest for interchange and import_timeline; apply_effect then puts each listed Fusion macro on its clip of the [auto] timeline (a dissolve is not counted) as a new comp, read back. Three macros need a person's eye before delivery (fusion-macros.md).
- Trim review proposes and deletes nothing: trim_review writes the TSV, trim_review_markers marks an [auto] timeline.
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
