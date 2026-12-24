"""
project: start a project from a camera card, resumable (production/project-start.md).

    project start CARD [--project SLUG] [--new-project] [--cam CAM] [--apply]
                                  copy and verify (a card volume), record the project, identify,
                                  list open questions, index, contact sheets, then the Resolve colour
                                  step; stops at the first step that needs a person; run it again to resume
    project answer SLUG --squeeze F [--clip ID]... [--replace] [--apply]
                                  record a squeeze answer through `card set`: on the card holding each
                                  --clip, or with none named on every card not already answered
    project answer SLUG [--resolved] [--resolve-project NAME [--resolve-project-id ID]] [--replace] [--apply]
                                  pin the project by name offline, or capture the open name and id
                                  with --resolved, which also confirms the colour setup
    project answer SLUG --profile P [--clip ID]... [--replace] [--apply]
                                  record the colour mode (Normal, D-Log M, HLG) of the clips detect
                                  sent to review, through `card set`; a clip detect pinned from its
                                  headers is refused, and one that holds an answer without --replace
    project answer SLUG [--piece NAME] [--shape WxH] [--look LUT] [--destination KEY --name-part K=V ...] [--apply]
                                  record the delivery shape, the look, the destination once each
                                  (who and when), in the project state; with --piece, for that piece
                                  only, over the project's (a second piece records what differs)
    project answer SLUG [--piece NAME] --pick MANIFEST [--ledger DRAFTS --draft PLAN] [--exclude LIST] [--apply]
                                  record the picked manifest once, with the draft farm's ledger and
                                  the exclude list that build passes to assemble_timeline
    project answer SLUG --music-key DIR --music-pick LETTER [--music-in SEC] [--apply]
                                  record the picked track of a `music candidates` packet; optional;
                                  build puts it in the manifest's music when the manifest has none
    project answer SLUG [--piece NAME] --clear-music [--apply]
                                  forget the recorded music pick, so a manifest's own music can stand
    project build SLUG [--piece NAME] [--manifest PATH] [--name NAME] [--apply]
                                  assemble_timeline at the recorded shape (the recorded pick unless
                                  --manifest), each manifest effect, apply_grade with the recorded
                                  look, queue_render for the recorded destination; refused first when
                                  a name part is missing, another piece renders to the same file, or the
                                  manifest has music other than the recorded pick (a destination with no
                                  target_dir renders to <work root>/<slug>/renders); a dry run prints one plan;
                                  connects to Resolve
    project status SLUG           the nine steps, the next command for steps 7 to 9, the answers as
                                  recorded, a destination with no render folder, and whether the card
                                  may be formatted

State is <work root>/<slug>/project.json. Paths come from the JSON file named by
$RP_PIPELINE_CONFIG (landing_root, work_root, indexer, offsite_remote, sheets_root;
project.example.json); each can be given on the command line instead. Every step that writes is
a dry run until --apply. A card inside <work root>/X/ belongs to project X; a different --project
is refused unless --new-project. Progress goes to stderr. Build checks the saved Resolve target.
Exit 0 done (including a status report that says no), 2 stopped for a person, 1 refused.
"""

import sys

from rpresolve import cli
from rpresolve import project as rpproject

NAME = "project"
HELP = "Start a project from a camera card, resume, answer questions, check status or build in Resolve"


def add_arguments(p):
    p.add_argument("action", choices=("start", "answer", "status", "build"))
    p.add_argument("target", help="start: a card volume or a card folder with its record; answer, status, build: the project slug")
    p.add_argument("--project", help="start: the project slug")
    p.add_argument("--new-project", action="store_true",
                   help="start: --project may differ from the work folder the card is in")
    p.add_argument("--cam", help="start: camera code for a card volume (2 to 12 of A-Z 0-9)")
    p.add_argument("--apply", action="store_true", help="write; without it the steps that write only say what they would do")
    p.add_argument("--squeeze", type=float, metavar="FACTOR", help="answer: the squeeze factor; 1 is spherical")
    p.add_argument("--clip", action="append", metavar="ID", help="answer: only this clip (repeatable)")
    p.add_argument("--resolved", action="store_true", help="answer: confirm colour setup and pin the open project unless named")
    p.add_argument("--resolve-project", metavar="NAME", help="answer: pin the Resolve project by name offline")
    p.add_argument("--resolve-project-id", metavar="ID", help="answer: also pin the unique id of --resolve-project")
    p.add_argument("--shape", metavar="WxH", help="answer: the delivery shape, such as 3840x1608")
    p.add_argument("--look", metavar="GRADE", help="answer: PowerGrade .drx (grade of record), LUT .cube, or 'none'")
    p.add_argument("--powergrade", metavar="DRX", help="answer: alias for --look with a PowerGrade .drx file")
    p.add_argument("--destination", metavar="KEY", help="answer: the delivery destination key")
    p.add_argument("--name-part", action="append", metavar="K=V",
                   help="answer: a naming field of the destination (client, slug, show, episode, guest, index); repeatable")
    p.add_argument("--music-key", metavar="DIR", help="answer: the folder of a `music candidates` packet (its key.json)")
    p.add_argument("--music-pick", metavar="LETTER", help="answer: the letter the person picked")
    p.add_argument("--music-in", type=float, metavar="SEC", help="answer: where in the track the music starts (default the packet's start)")
    p.add_argument("--clear-music", action="store_true", help="answer: forget the recorded music pick")
    p.add_argument("--profile", choices=rpproject.rpcard.PROFILES,
                   help="answer: the colour mode of the clips detect sent to review")
    p.add_argument("--replace", action="store_true", help="answer: replace an existing squeeze, profile or Resolve pin")
    p.add_argument("--piece", help="answer, build: the piece (a slug) whose own answers lie over the project's")
    p.add_argument("--pick", metavar="MANIFEST", help="answer: the picked manifest")
    p.add_argument("--ledger", metavar="DRAFTS", help="answer: with --pick, the draft farm's drafts.json for it")
    p.add_argument("--draft", metavar="PLAN", help="answer: with --ledger, the picked plan when it holds several")
    p.add_argument("--exclude", metavar="LIST", help="answer: with --pick, the exclude list (JSON with takes)")
    p.add_argument("--manifest", help="build: the manifest (default the recorded pick)")
    p.add_argument("--name", help="build: the new timeline's name (default the slug; ' [auto]' is added)")
    p.add_argument("--vertical-dest", metavar="KEY", help="build: also build and queue a 9:16 companion for this destination")
    p.add_argument("--vertical-crops", metavar="CROPS", help="build: reviewed crops.json for vertical_apply on the 9:16 companion")
    p.add_argument("--config", help="the pipeline config (default $RP_PIPELINE_CONFIG)")
    p.add_argument("--landing", help="where a copied card lands")
    p.add_argument("--work-root", help="where project folders live")
    p.add_argument("--sheets-root", help="where contact sheets are written (outside any git tree)")
    p.add_argument("--indexer", help="the indexer command, run with: index --card CARD")
    p.add_argument("--remote", help="the offsite rclone remote name")


def run(args):
    try:
        if args.action != "answer" and (args.resolved or args.resolve_project is not None or args.resolve_project_id is not None):
            raise rpproject.ProjectError("pin the Resolve target with project answer SLUG --resolve-project NAME --apply")
        cfg = rpproject.load_config(args.config, {"landing_root": args.landing, "work_root": args.work_root,
                                                   "sheets_root": args.sheets_root, "indexer": args.indexer,
                                                   "offsite_remote": args.remote})
        if args.action == "start":
            return rpproject.start(cfg, args.target, args.project, args.cam, args.apply,
                                   say=lambda m: print(m, flush=True), new_project=args.new_project)
        if args.action == "answer":
            return rpproject.answer(cfg, args.target, args.apply, args.squeeze, args.clip or (), args.resolved,
                                    shape=args.shape, look=args.powergrade or args.look, destination=args.destination,
                                    name_parts=args.name_part or (),
                                    music=(args.music_key, args.music_pick, args.music_in) if args.music_key or args.music_pick else None,
                                    pick=(args.pick, args.ledger, args.exclude, args.draft)
                                    if args.pick or args.ledger or args.exclude or args.draft else None,
                                    piece=args.piece, replace=args.replace, clear_music=args.clear_music,
                                    profile=args.profile, resolve_project=args.resolve_project,
                                    resolve_project_id=args.resolve_project_id)
        if args.action == "build":
            if args.vertical_dest or args.vertical_crops:
                return rpproject.build_dual(cfg, args.target, args.manifest, args.name, args.apply, piece=args.piece,
                                            vertical_destination=args.vertical_dest, vertical_crops=args.vertical_crops)
            return rpproject.build(cfg, args.target, args.manifest, args.name, args.apply, piece=args.piece)
        return rpproject.status(cfg, args.target)
    except (rpproject.ProjectError, rpproject.rpcard.CardError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    cli.script(__name__)
