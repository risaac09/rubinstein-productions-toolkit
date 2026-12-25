#!/usr/bin/python3
"""
Live check of the Resolve MCP server against a sandbox project. Run by
hand with Resolve open on the sandbox; CI never runs it.

    /usr/bin/python3 production/tests/live_mcp_sandbox.py \\
        --project "RP Automation Sandbox" --project-id <unique id> \\
        --timeline "<an existing timeline to copy>" \\
        --lut "<a .cube, absolute or relative to Resolve's LUT folder>" \\
        [--drx <.drx with its .json label manifest beside it; an "enabled" list is checked too>] \\
        [--render-dir <existing folder outside any git repo; client_master jobs are queued for it>] \\
        [--ingest <camera files, a file or a folder, not yet in the pool; clip_keywords tags one and
                   clip_transcription transcribes one, best a clip with "speech" in its name;
                   motion_deblur renders one to a new file, which stays>] \\
        [--manifest <cut manifest> --clip <clip name>; trim_review_markers marks the cut] [--captions] \\
        [--bin <a media-pool bin of video clips; timeline_from_clips builds from it, and scene_cuts
                cuts a copy of that timeline>] \\
        [--fcpxml <an FCPXML file for import_timeline>] \\
        [--stabilize] [--reframe-plan <framing plan from reframe_plan>] \\
        [--crops <reviewed crops.json; vertical_apply builds a 9:16 copy>] \\
        [--method-manifest <method manifest for assemble_timeline>] \\
        [--sync <camera file> <recorder file>; sync imports both into a bin of its own] \\
        [--silent-timeline <a timeline whose A1 is empty; camera_sound fills a copy's A1>] \\
        [--camera-bins <a bin whose clips are sorted into camera bins under a new parent>] \\
        [--relink-root <folder relink searches; default an empty temp folder>] \\
        [--retag <a pool clip's unique id; retag_input_space sets its input tags from detect>] \\
        [--powergrade]

production/tests/live_kit.py writes synthetic material for every optional
argument above and prints this command with it. Pool clips and bins exist
only after an import, so the harness takes them from its own: --bin and
--camera-bins default to the bin --ingest filled (camera_bins runs after
timeline_from_clips, as it moves those clips), --silent-timeline to the
timeline timeline_from_clips built (picture only, A1 empty), and --retag to
the camera file --sync imported (ingest already tagged its own clips). With
--method-manifest, --reframe-plan and --crops are for the timeline
assemble_timeline builds (vertical_apply copies it first, before
reframe_apply moves its items); without it, for the copy of --timeline.
The tools in NEVER get dry runs only. The harness keeps the current project
open and avoids rendering or analyzing its contents for a new mix or crop. The one
file it has Resolve render is motion_deblur's, from a clip of its own ingest.

It refuses unless the open project's name contains "Sandbox" and its
unique id is --project-id. It snapshots every timeline (items, frames and
grade fingerprints), every pool clip's properties, the UI, the render
queue and the Deliver format; then drives the server over stdio through
the reads, the refusals (a non-[auto] grade, the wrong project, a stale
plan_sha) and every write tool it has material for, dry run then real run
with the plan_sha the dry run returned. A write tool whose material is not
given (the optional arguments above) is listed as not run at the end; the
unit test test_live_harness_coverage.py pins that every registered write
tool has a case here. Last, it deletes the render jobs it queued (and
the empty folder their destination made) and checks that nothing that
existed before changed and that the UI is where it was. New timelines are
named "MCP live <time> ... [auto]" and stay in the sandbox, as does the still
album "MCP live <time> stills", emptied at the end, and the copies a delete
makes first ("MCP live <time> [auto] [snapshot <date time>]"). The version,
the colour group and the effect the run adds are deleted again by the tools
under test, with one of its stills and one of its render jobs; --camera-bins
moves that bin's clips, which stay moved, and --retag sets that clip's Input
Color Space and Data Level from detect, which stay set. With --captions it also runs
create_captions on the copy (Resolve transcribes it, about as long as the
timeline runs); the copy must have audio and no subtitle items.
With --powergrade it also runs save_powergrade, which needs a person: the
harness makes the copy current and waits for item 1 to be clicked on the
Color page with the Gallery panel open (no call selects a clip or opens the
panel, T49). It makes the PowerGrade album "MCP live harness" on the first
run and deletes its own still from it at the end; the album stays, empty.

A pass writes a stamp (date, commit, the write tools run for real, the ones
not run, a hash of tools_write.py) to live-pass.json beside the write
journal; resolve_status reports it and warns when the write tools changed
since. Exit 0 when every check passes, 1 otherwise.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import api, grade  # noqa: E402
from rpresolve.mcp import tools_read  # noqa: E402

SERVER = HERE.parent / "resolve_mcp.py"
# Counters Resolve updates itself when a new timeline uses a clip.
VOLATILE_CLIP_PROPS = {"Usage"}
# What retag_input_space may change on the one clip --retag names.
RETAG_PROPS = {"Input Color Space", "Data Level"}
# The PowerGrade album save_powergrade writes to; made on the first run, emptied after each.
PG_ALBUM = "MCP live harness"
TRANSCRIBE_WAIT = 180  # seconds the transcription of one short clip may take
SELECT_WAIT = 300  # seconds a person has to click the item save_powergrade grabs
FAILS = []
# Write tools every run calls with no material of its own (copy_grade and copy_attributes need
# two items on V1).
EVERY_RUN = {"duplicate_timeline_auto", "apply_grade", "set_current_timeline", "transform_apply",
             "cdl_apply", "copy_grade", "color_versions", "node_set", "auto_color",
             "magic_mask", "output_blanking", "copy_attributes", "clip_state",
             "item_effect_set", "export_frame",
             "export_thumbnails", "export_lut", "still_albums", "apply_effect", "settings_set",
             "insert_generator",
             "link_proxies", "relink"}
# Write tools no material makes runnable here, and why.
NEVER = {"set_color_management": "it needs a fresh, empty project and the sandbox holds work",
         "normalize_audio": "this check only plans normalization on the copy, which can be silent",
         "smart_reframe": "this check only plans reframing and does not start asynchronous analysis",
         "create_project": "personal-mode project creation switches away from the sandbox; dry run only here",
         "quick_export_review": "personal-mode quick export starts a render; dry run only in the non-rendering sandbox harness",
         "extras_package": "it downloads to or removes from the application itself, and each install "
                           "needs a person's yes; the list and a dry run only"}


def cases(a):
    """The write tools a run with these arguments calls for real, decided from the arguments
    alone: what every run calls, and each tool whose material is given or comes from the run's
    own imports (see the module docstring)."""
    have = {"ingest": a.ingest, "clip_keywords": a.ingest, "clip_transcription": a.ingest,
            "motion_deblur": a.ingest,
            "timeline_from_clips": a.bin or a.ingest, "camera_bins": a.camera_bins or a.ingest,
            "camera_sound": a.silent_timeline or a.bin or a.ingest,
            "scene_cuts": a.bin or a.ingest,
            "sync": a.sync, "retag_input_space": a.retag or a.sync,
            "import_timeline": a.fcpxml, "assemble_timeline": a.method_manifest,
            "reframe_apply": a.reframe_plan, "vertical_apply": a.crops,
            "cut": a.manifest and a.clip, "trim_review_markers": a.manifest and a.clip,
            "stabilize": a.stabilize, "create_captions": a.captions,
            "queue_render": a.render_dir, "render_job_delete": a.render_dir,
            "save_powergrade": a.powergrade}
    return EVERY_RUN | {t for t, v in have.items() if v}


def check(ok, what):
    print(("  ok    " if ok else "  FAIL  ") + what)
    if not ok:
        FAILS.append(what)
    return ok


def items_ok(err, r):
    """A per-item write: every item read back, nothing leaked elsewhere."""
    return (not err and bool(r.get("results")) and all(x["ok"] for x in r["results"])
            and r.get("leaks", []) == [])


def nothing_to_do(err, r):
    """A pool write with nothing to change on this sandbox (no BRAW, no offline clip)
    is not a failure; it is listed as not run."""
    s = r.get("summary", "").lower()
    return err and ("nothing" in s or "no braw" in s or " 0 of 0" in s)


class Client:
    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.n = 0
        self.real_ok = set()  # write tools whose real run returned without error
        self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "live_mcp_sandbox", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def rpc(self, method, params):
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("the server exited")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def write_tools(self):
        """The registered write tools, as test_mcp_doc_count counts them."""
        tools = self.rpc("tools/list", {})["result"]["tools"]
        return {t["name"] for t in tools
                if not (t.get("annotations") or {}).get("readOnlyHint")
                and "project" in (t.get("inputSchema") or {}).get("properties", {})}

    # The tool's own name is positional and called tool_name, because a tool's
    # arguments may themselves include "name" (queue_render's file-name parts).
    def tool(self, tool_name, **args):
        r = self.rpc("tools/call", {"name": tool_name, "arguments": args})["result"]
        body = r.get("structuredContent") or {"summary": r["content"][0]["text"][:300]}
        real = args.get("dry_run", True) is False
        print(f"  {tool_name}{' (real)' if real else ''}: "
              f"{'ERROR ' if r['isError'] else ''}{body.get('summary', '')[:600]}")
        if real and not r["isError"]:
            self.real_ok.add(tool_name)
        return r["isError"], body

    def both(self, tool_name, **args):
        err, dry = self.tool(tool_name, **args)
        if err or "plan_sha" not in dry:
            return err, dry
        return self.tool(tool_name, **args, dry_run=False, plan_sha=dry["plan_sha"])

    def close(self):
        self.proc.stdin.close()
        return self.proc.wait(timeout=60)


def snapshot(project):
    """Everything a write must leave alone, keyed by unique id."""
    timelines = {}
    for i in range(1, int(project.GetTimelineCount() or 0) + 1):
        tl = project.GetTimelineByIndex(i)
        items = {}
        for kind in ("video", "audio"):
            for t in range(1, int(tl.GetTrackCount(kind) or 0) + 1):
                for n, it in enumerate(tl.GetItemListInTrack(kind, t) or [], 1):
                    g = it.GetNodeGraph() if kind == "video" else None
                    items[f"{kind}{t}#{n}"] = (it.GetStart(), it.GetEnd(),
                                               it.GetSourceStartFrame(), it.GetSourceEndFrame(),
                                               grade.graph_fingerprint(g) if g else None)
        timelines[tl.GetUniqueId()] = (tl.GetName(), items)
    clips = {}

    def walk(folder):
        for c in folder.GetClipList() or []:
            clips[c.GetUniqueId()] = c.GetClipProperty()
        for f in folder.GetSubFolderList() or []:
            walk(f)
    walk(project.GetMediaPool().GetRootFolder())
    return {"timelines": timelines, "clips": clips,
            "jobs": [j["JobId"] for j in project.GetRenderJobList() or []],
            "format": project.GetCurrentRenderFormatAndCodec()}


def filler_words(manifest, clip):
    """A Whisper-shaped words JSON with one filler, "um", at the middle of the
    clip's first span, so trim_review_markers has one row to write."""
    with open(manifest, encoding="utf-8") as f:
        m = json.load(f)
    span = next(c for c in m["clips"] if c["name"] == clip)["spans"][0]
    mid = (span["in"] + span["out"]) / 2
    word = {"word": " um", "start": round(mid - 0.15, 2), "end": round(mid + 0.15, 2),
            "probability": 0.95}
    return {"text": " um", "language": "en",
            "segments": [{"id": 0, "seek": 0, "start": word["start"], "end": word["end"],
                          "text": " um", "tokens": [1], "temperature": 0.0, "avg_logprob": -0.2,
                          "compression_ratio": 1.1, "no_speech_prob": 0.01, "words": [word]}]}


def selected_alone(resolve, timeline, index):
    """True when item `index` of V1 on `timeline` is the one clip selected there."""
    with api.ResolveLock():
        _pm, project = api.current_project(resolve)
        tl = next((t for t in (project.GetTimelineByIndex(i)
                               for i in range(1, int(project.GetTimelineCount() or 0) + 1))
                   if t.GetName() == timeline), None)
        items = (tl.GetItemListInTrack("video", 1) or []) if tl else []
        video = {x.GetUniqueId() for t in range(1, int(tl.GetTrackCount("video") or 0) + 1)
                 for x in tl.GetItemListInTrack("video", t) or []} if tl else set()
        # linked audio and transitions selected with the clip do not count, as in powergrade._selected
        sel = [u for u in (x.GetUniqueId() for x in tl.GetSelectedClips() or []) if u in video] if tl else []
        return len(items) >= index and sel == [items[index - 1].GetUniqueId()]


def powergrade_case(c, P, resolve, dup_name, stamp, tmp, v1_items, ui0):
    """Item 1 of the copy holds the LUT and the CDL by now. GrabStill takes the clip selected
    on the Color page and no call selects one (T49), so a person clicks it: the copy is made
    current and the harness waits. Then save it as a PowerGrade and apply the exported .drx
    to item 2 through apply_grade, which reads it back against the manifest save_powergrade
    wrote. The timeline and page are put back after."""
    err, r = c.both("set_current_timeline", **P, timeline=dup_name)
    previous = r.get("previous_unique_id")
    print(f"  ACTION: open the Gallery panel on the Color page and click item 1 of "
          f"'{dup_name}', alone. Waiting up to {SELECT_WAIT} s.", flush=True)
    deadline = time.monotonic() + SELECT_WAIT
    while not selected_alone(resolve, dup_name, 1) and time.monotonic() < deadline:
        time.sleep(2)
    picked = selected_alone(resolve, dup_name, 1)
    check(picked, "item 1 of the copy was selected on screen for save_powergrade")
    if picked:
        err, r = c.both("save_powergrade", **P, timeline=dup_name, item=1,
                        name=f"MCP live {stamp}", album=PG_ALBUM, out_dir=tmp)
        check(not err and r.get("ok"), "save_powergrade grabbed, labelled and exported item 1's "
              "grade with its manifest")
        if not err and r.get("ok") and v1_items >= 2:
            err, r = c.both("apply_grade", **P, timeline=dup_name, items=[2],
                            drx={"path": r["drx"]}, overwrite=True)
            check(not err and r["results"][0]["ok"] and r["leaks"] == [],
                  "the saved PowerGrade's .drx applied to item 2 and read back against its manifest")
    if previous:
        c.both("set_current_timeline", **P, restore_to=previous)
    with api.ResolveLock():
        if resolve.GetCurrentPage() != ui0[0]:
            resolve.OpenPage(ui0[0])


def transcription_case(c, P, names, tmp):
    """Resolve's transcription of a clip this run imported: started, followed with job_status
    until no job is active, exported, then once more with speaker detection over the first. A
    clip with no speech has nothing to export, which is only allowed when the kit made no
    speech clip. Prints states, kinds and counts; the transcript is only in the temp folder."""
    speech = next((n for n in names if "speech" in n), None)
    clip = speech or names[0]
    for n, more in enumerate(({}, {"speaker_detection": True, "overwrite": True})):
        err, r = c.both("clip_transcription", **P, action="transcribe", clip=clip, **more)
        if not check(not err and r.get("outcome") in ("running", "present", "unconfirmed"),
                     f"clip_transcription started on an ingested clip {more} (answered "
                     f"{r.get('returned')}, outcome {r.get('outcome')}, job {r.get('job')})"):
            return
        state, deadline = None, time.monotonic() + TRANSCRIBE_WAIT
        while time.monotonic() < deadline:
            err, r = c.tool("job_status", **P, kinds=["transcription"])
            state = ((r.get("rows") or [{}])[0].get("status") or {}).get("JobStatus")
            if err or state in (None, "Inactive", "Complete", "Cancelled", "Failed"):
                break
            time.sleep(2)
        check(state in ("Inactive", "Complete"), f"the transcription ended (job {state})")
        path = os.path.join(tmp, f"transcript-{n}.json")
        err, r = c.both("clip_transcription", **P, action="export", clip=clip, path=path)
        check(not err and r.get("written") and os.path.exists(path) and bool(r.get("ranges"))
              if speech else (not err and r.get("written")) or
              (err and "no transcription" in r.get("summary", "")),
              f"clip_transcription exported the screened transcript (counts {r.get('counts')}, "
              f"speakers {r.get('speakers')}, clock {r.get('clock')})")


def deblur_case(c, P, name, stamp):
    """Motion Deblur of a clip this run imported, whole and without extreme mode. It renders a
    file wherever Resolve puts it, which the printed path shows; nothing here removes it."""
    err, r = c.both("motion_deblur", **P, clip=name, file_name=f"mcplive-{stamp}-deblur",
                    format="mov", codec="H264", extreme=False, use_marks=False,
                    source_resolution=True)
    check(not err and r.get("exit_status") == 0 and len(r.get("new_clips") or []) == 1,
          f"motion_deblur rendered an ingested clip to a new one in {r.get('seconds')} s "
          f"(answered {r.get('returned')}, new {r.get('new_clips')}, source {r.get('source')}, "
          f"problems {r.get('problems')}, look {r.get('review')})")


def generator_case(c, P, dup_name, stamp):
    """insert_generator on a copy of the run's own: a standard generator at its end, where nothing
    can move, then in its middle, where T53 says other items are split and moved. An OFX and a
    Fusion name are tried too: no call lists the names, so one Resolve does not know may insert
    nothing, and then nothing else may have changed either."""
    name = f"MCP live {stamp} insert [auto]"
    err, r = c.both("duplicate_timeline_auto", **P, timeline=dup_name, new_name=name)
    if not check(not err and r.get("mismatches") == [], "a copy for insert_generator was made"):
        return
    err, r = c.tool("insert_generator", **P, timeline=name, kind="standard", name="Solid Color",
                    frame=10 ** 9)
    check(err and "frame is from 0 to" in r.get("summary", ""),
          "insert_generator refuses a frame past the end and names the length")
    end = int((re.findall(r"frame is from 0 to (\d+)", r.get("summary", "")) or [0])[0])
    for kind, generator, frame in (("standard", "Solid Color", end),
                                   ("standard", "Solid Color", min(10, end)),
                                   ("ofx", "Color Generator", 0), ("fusion", "Noise Gradient", 0)):
        err, r = c.both("insert_generator", **P, timeline=name, kind=kind, name=generator,
                        frame=frame)
        known = kind == "standard"
        check(not err and r.get("leaks") == [] and (
            r.get("exit_status") in ((0,) if frame == end else (0, 2)) if known or r.get("inserted")
            else r.get("changed") == []),
            f"insert_generator {kind} '{generator}' at {frame} (answered {r.get('returned')}, "
            f"inserted {r.get('inserted')}, changed {r.get('changed_counts')})")


def scene_cuts_case(c, P, built, stamp):
    """scene_cuts on a copy of the timeline timeline_from_clips built from the run's own bin."""
    name = f"MCP live {stamp} scenes [auto]"
    err, r = c.both("duplicate_timeline_auto", **P, timeline=built, new_name=name)
    if not check(not err and r.get("mismatches") == [], "a copy for scene_cuts was made"):
        return
    err, r = c.both("scene_cuts", **P, timeline=name)
    check(not err and r.get("outcome") == "complete" and r.get("exit_status") == 0,
          f"scene_cuts ran to its end (outcome {r.get('outcome')}, answered {r.get('returned')}, "
          f"job before {r.get('job_before')}, after {r.get('job')}, counts {r.get('counts')})")


def stamp_pass(path, passed, skipped):
    """Record the pass beside the write journal, for resolve_status."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": time.strftime("%Y-%m-%d %H:%M:%S%z"),
                   "commit": tools_read._git("rev-parse", "--short", "HEAD"),
                   "passed": passed, "skipped": skipped,
                   "write_tools_sha256": tools_read.write_tools_hash()}, f, indent=1)
        f.write("\n")


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--project", required=True)
    ap.add_argument("--project-id", required=True)
    ap.add_argument("--timeline", required=True)
    ap.add_argument("--lut", required=True)
    ap.add_argument("--drx")
    ap.add_argument("--render-dir")
    ap.add_argument("--ingest", help="camera files not yet in the pool, a file or a folder")
    ap.add_argument("--manifest")
    ap.add_argument("--clip")
    ap.add_argument("--bin", help="a media-pool bin of video clips for timeline_from_clips "
                    "(default: the bin --ingest filled)")
    ap.add_argument("--fcpxml", help="an FCPXML file for import_timeline (its media must exist)")
    ap.add_argument("--captions", action="store_true",
                    help="Also run create_captions on the copy")
    ap.add_argument("--stabilize", action="store_true",
                    help="Also run stabilize on the copy's first item (slow on a large item)")
    ap.add_argument("--reframe-plan", help="a framing plan JSON from reframe_plan, for V1 of the "
                    "--method-manifest timeline, else of the copy")
    ap.add_argument("--crops", help="a reviewed crops.json; vertical_apply builds a 9:16 copy of the "
                    "--method-manifest timeline, else of the copy")
    ap.add_argument("--method-manifest", help="a method manifest JSON for assemble_timeline")
    ap.add_argument("--sync", nargs=2, metavar=("REFERENCE", "OTHER"),
                    help="a camera file and a recorder file; sync imports both into a new bin")
    ap.add_argument("--silent-timeline", help="a timeline whose A1 is empty; camera_sound fills a copy "
                    "(default: the one timeline_from_clips built)")
    ap.add_argument("--camera-bins", help="a bin whose clips camera_bins sorts under a new parent "
                    "(default: the bin --ingest filled)")
    ap.add_argument("--retag", help="a pool clip's unique id; retag_input_space sets its Input "
                    "Color Space and Data Level from detect (the only change to a clip that existed; "
                    "default: the camera file --sync imported)")
    ap.add_argument("--powergrade", action="store_true",
                    help="Also run save_powergrade; the harness waits for a person to click item 1 "
                    "of the copy on the Color page, with the Gallery panel open")
    ap.add_argument("--relink-root", help="a folder relink searches (default: an empty temp folder)")
    return ap


def main():
    a = parser().parse_args()
    if "Sandbox" not in a.project:
        print("REFUSED: --project must be a sandbox (its name contains 'Sandbox').")
        return 1
    if a.sync and not all(os.path.isabs(p) and os.path.isfile(p) for p in a.sync):
        print("REFUSED: --sync takes two files, absolute paths; sync imports them itself.")
        return 1
    todo = cases(a)

    resolve = api.connect()
    with api.ResolveLock():
        pm, project = api.current_project(resolve)
        if project.GetName() != a.project or project.GetUniqueId() != a.project_id:
            print(f"REFUSED: the open project is '{project.GetName()}' "
                  f"({project.GetUniqueId()}), not the sandbox named.")
            return 1
        ui0 = (resolve.GetCurrentPage(), project.GetCurrentTimeline().GetUniqueId())
        before = snapshot(project)
    print(f"Snapshot: {len(before['timelines'])} timelines, {len(before['clips'])} clips, "
          f"{len(before['jobs'])} render jobs, UI {ui0[0]}")

    stamp = time.strftime("%H%M%S")
    dup_name = f"MCP live {stamp} [auto]"
    still_album = f"MCP live {stamp} stills"
    P = {"project": a.project, "project_id": a.project_id}
    tmp = tempfile.mkdtemp(prefix="mcp-live-")
    c = Client()
    writes = c.write_tools()
    job_ids, made_folder = [], None
    retagged = set()  # clip ids whose RETAG_PROPS may change
    try:
        print("Reads")
        err, st = c.tool("resolve_status")
        check(not err and st["project"]["unique_id"] == a.project_id, "resolve_status names the sandbox")
        # Page it: a reply over the server's size cap comes back as text, not structured.
        rows, off, total, err = [], 0, None, False
        while not err and (total is None or off < total):
            err, r = c.tool("list_timelines", **P, limit=50, offset=off)
            total = r.get("total", 0) if not err else 0
            rows += r.get("rows", [])
            off += 50
        check(not err and total == len(before["timelines"]) == len(rows),
              "list_timelines counts every timeline")
        plain = next((t["name"] for t in rows if not t["auto"]), None)
        err, r = c.tool("timeline_items", **P, timeline=a.timeline, track=1, grades=False)
        check(not err and r["total"] > 0, "timeline_items reads the origin")
        v1_items = r.get("total", 0)
        v1_media = ((r.get("rows") or [{}])[0].get("media") or {}).get("unique_id")
        check(not c.tool("media_pool", **P, depth=1)[0], "media_pool")
        check(not c.tool("render_queue_status", **P)[0], "render_queue_status")
        err, r = c.tool("job_status", **P)
        check(not err and len(r["rows"]) == 6 and all(x["status"] for x in r["rows"]),
              f"job_status reads all six kinds of background job ({(r or {}).get('rows')})")

        # The Extras packages: the list, and dry runs only of the write (see NEVER).
        err, r = c.tool("list_extras_packages")
        extras = {x["name"]: x["status"] for x in r.get("rows") or []}
        check(not err and set(extras.values()) <= {"installed", "downloading", "installing",
                                                   "notInstalled"},
              f"list_extras_packages reads the packages in the stub's words ({r.get('rows')})")
        for action, status in (("install", "notInstalled"), ("uninstall", "installed")):
            name = next((n for n, s in extras.items() if s == status), None)
            if name is None:
                print(f"  skip  extras_package {action}: no package reads {status}")
                continue
            err, r = c.tool("extras_package", **P, action=action, name=name, dry_run=True)
            check(not err and bool(r.get("plan_sha")) and
                  bool((r.get("package") or {}).get("download_bytes")),
                  f"extras_package planned the {action} of '{name}' with its download size")
        err, r = c.tool("extras_package", **P, action="install", name="no such package",
                        dry_run=True)
        check(err and "no Extras package" in r.get("summary", ""),
              "extras_package refuses a name the list lacks")

        # ValidateDCTL on a source that should pass and one that should not.
        for name, source, valid in (
                # laid out as Blackmagic's own samples are: with the whole body on one line
                # 21.2.2 said that the function has no return value
                ("good", "__DEVICE__ float3 transform(int p_Width, int p_Height, int p_X, "
                 "int p_Y, float p_R, float p_G, float p_B)\n{\n    const float r = p_R;\n\n"
                 "    return make_float3(r, p_G, p_B);\n}\n", True),
                ("bad", "__DEVICE__ float3 transform(int p_Width) { return nothing\n", False)):
            dctl = os.path.join(tmp, f"{name}.dctl")
            with open(dctl, "w", encoding="utf-8") as f:
                f.write(source)
            err, r = c.tool("validate_dctl", path=dctl)
            check(not err and r.get("valid") is valid,
                  f"validate_dctl calls the {name} source {'valid' if valid else 'not valid'} "
                  f"({(r.get('error') or '').strip()})")

        print("Refusals")
        if plain:
            err, r = c.tool("apply_grade", **P, timeline=plain, lut={"path": a.lut}, overwrite=True)
            check(not err and r["summary"].startswith("WARNING") and "snapshot" in r["summary"],
                  "apply_grade on a timeline that is not [auto] warns and plans a snapshot (dry run)")
        err, r = c.tool("duplicate_timeline_auto", project="Some Other Project",
                        timeline=a.timeline, new_name=dup_name)
        check(err, "a write naming another project is refused")
        err, r = c.tool("duplicate_timeline_auto", **P, timeline=a.timeline, new_name=dup_name,
                        dry_run=False, plan_sha="0" * 64)
        check(err and "plan changed" in r["summary"], "a stale plan_sha is refused")

        # The sandbox holds work, so set_color_management must refuse it (or have nothing to do,
        # when it is already managed). Either way it writes nothing.
        err, r = c.tool("set_color_management", **P)
        check(err and "not a fresh project" in r["summary"] or
              not err and not r.get("would_change"),
              "set_color_management refuses a project that holds work, or has nothing to set")

        print("Writes")
        err, r = c.both("duplicate_timeline_auto", **P, timeline=a.timeline, new_name=dup_name)
        check(not err and r.get("mismatches") == [], "duplicate matches its origin")
        err, r = c.both("apply_grade", **P, timeline=dup_name, items=[1], lut={"path": a.lut})
        check(not err and r["results"][0]["ok"] and r["leaks"] == [], "LUT applied, read back, no leak")
        if a.drx and v1_items >= 2:
            err, r = c.both("apply_grade", **P, timeline=dup_name, items=[2], drx={"path": a.drx})
            check(not err and r["results"][0]["ok"] and r["leaks"] == [],
                  ".drx applied, labels read back, no leak")
            # The node enabled state (GetNodeEnabled, 21.2) reads back per node; where the
            # manifest names it, apply_grade has checked it and timeline_items must agree.
            with open(os.path.splitext(a.drx)[0] + ".json", encoding="utf-8") as f:
                want_on = json.load(f).get("enabled")
            err, r = c.tool("timeline_items", **P, timeline=dup_name, track=1, grades=True,
                            limit=2)
            nodes = ((r.get("rows") or [{}, {}])[1].get("grade") or {}).get("nodes") or []
            on = [n.get("enabled") for n in nodes]
            check(not err and nodes and all(isinstance(x, bool) for x in on)
                  and (want_on is None or on == [bool(x) for x in want_on]),
                  f"timeline_items reads each node's enabled state ({on})")
        elif a.drx:
            print("  skip  .drx: the timeline has one item on V1 (the LUT took it)")

        print("Writes on the copy")
        err, r = c.both("set_current_timeline", **P, timeline=dup_name)
        check(not err and r["target"]["name"] == dup_name, "set_current_timeline made the copy current")
        if not err and r.get("previous_unique_id"):
            was = r["previous"]
            err, r = c.both("set_current_timeline", **P, restore_to=r["previous_unique_id"])
            check(not err and r["target"]["name"] == was, "set_current_timeline put the previous one back")
        err, r = c.both("transform_apply", **P, timeline=dup_name, items=[{"index": 1, "zoom": 1.01}])
        check(items_ok(err, r), "transform_apply set a zoom, read back, no leak")
        # Its other keys, all in one SetProperties on item 1 of the copy, then neutral again so
        # the exports below see a plain picture. `returned` and `also_changed` are printed.
        for what, values in (
                ("other", {"opacity": 80, "crop_left": 10, "crop_right": 12.5, "crop_top": 4,
                           "crop_bottom": 6, "crop_softness": 5, "crop_retain": True,
                           "flip_x": True, "flip_y": True, "anchor_x": 20,
                           "pitch": 0.1, "yaw": -0.1, "composite_mode": "screen"}),
                # On 21.2.2 an anchor_y of -30 among the values above read back as -25.3125
                # (T72). Alone and twice as large, it shows whether that is a fixed ratio. Either
                # answer passes when the tool names it.
                ("anchor_y -30", {"anchor_y": -30}), ("anchor_y -60", {"anchor_y": -60}),
                ("neutral", {"opacity": 100, "crop_left": 0, "crop_right": 0, "crop_top": 0,
                             "crop_bottom": 0, "crop_softness": 0, "crop_retain": False,
                             "flip_x": False, "flip_y": False, "anchor_x": 0, "anchor_y": 0,
                             "pitch": 0, "yaw": 0, "composite_mode": "normal"})):
            err, r = c.both("transform_apply", **P, timeline=dup_name,
                            items=[{"index": 1, **values}])
            d = ((r.get("results") or [{}])[0].get("detail")) or {}
            named = (what.startswith("anchor_y") and not err and r.get("leaks") == []
                     and isinstance(d, dict) and d.get("returned") is True
                     and list(d.get("differs") or {}) == ["AnchorPointY"]
                     and not d.get("also_changed"))
            check(items_ok(err, r) or named, f"transform_apply set {what} "
                  f"{'or named what it reads' if 'anchor' in what else 'values of its SetProperties keys, read back'}"
                  f", no leak ({d})")
        err, r = c.both("cdl_apply", **P, timeline=dup_name, items=[{"index": 1, "saturation": 0.9}])
        check(items_ok(err, r), "cdl_apply set a saturation, read back, no leak")
        if "save_powergrade" in todo:
            powergrade_case(c, P, resolve, dup_name, stamp, tmp, v1_items, ui0)
        if v1_items >= 2:
            err, r = c.both("copy_grade", **P, timeline=dup_name, source=1, targets=[2], overwrite=True)
            check(items_ok(err, r), "copy_grade copied item 1's grade to item 2, read back, no leak")
        else:
            print("  skip  copy_grade: the timeline has one item on V1")
        version, group = f"MCP live {stamp}", f"MCP live {stamp}"
        err, r = c.tool("timeline_items", **P, timeline=dup_name, track=1, grades=True, limit=1)
        held = ((r.get("rows") or [{}])[0].get("grade") or {}).get("version") or {}
        first_version = held.get("name") if held.get("type") == "local" else None
        err, r = c.both("color_versions", **P, timeline=dup_name, action="add_version", items=[1],
                        name=version)
        check(items_ok(err, r), "color_versions added a version, read back, no leak")
        # rename_version, then the version taken out again, then the group actions on a group of
        # the run's own, deleted with item 1 in it. Whether AddVersion makes the new version
        # current is not known, so the one item 1 had before is loaded first where it is not.
        err, r = c.both("color_versions", **P, timeline=dup_name, action="rename_version",
                        items=[1], name=version, new_name=version + " b")
        check(items_ok(err, r), "color_versions renamed the version, read back, no leak")
        version += " b"
        err, r = c.tool("color_versions", **P, timeline=dup_name, action="load_version", items=[1],
                        name=version)
        print(f"  item 1's current version after add and rename: "
              f"{[t['current'] for t in (r.get('targets') or r.get('unchanged') or [])]}")
        if first_version:
            err, r = c.both("color_versions", **P, timeline=dup_name, action="load_version",
                            items=[1], name=first_version)
            check(not err and r.get("exit_status") == 0, "color_versions loaded item 1's first "
                  "version again, or it was current")
            err, r = c.both("color_versions", **P, timeline=dup_name, action="delete_version",
                            items=[1], name=version)
            check(items_ok(err, r) and version not in r["results"][0]["detail"]["read_back"],
                  "color_versions deleted the run's own version, the others stay, no leak "
                  f"({r.get('way_back')}; {(r.get('results') or [{}])[0].get('detail')})")
        else:
            print("  skip  delete_version: item 1's version before the run's was not read")
        err, r = c.both("color_versions", **P, action="create_group", group=group)
        check(not err and r.get("exit_status") == 0,
              "color_versions created a colour group of the run's own")
        for action, more in (("assign_group", {"group": group}), ("remove_from_group", {})):
            err, r = c.both("color_versions", **P, timeline=dup_name, action=action, items=[1],
                            **more)
            check(items_ok(err, r), f"color_versions {action} on item 1, read back, no leak")
        c.both("color_versions", **P, timeline=dup_name, action="assign_group", items=[1],
               group=group)
        err, r = c.both("color_versions", **P, action="delete_group", group=group)
        check(items_ok(err, r) and r.get("clips") == 1 and group not in r["groups"],
              f"color_versions deleted the run's own group with item 1 in it ({r.get('clips')} "
              f"clip(s), {r.get('pre_clip_nodes')} and {r.get('post_clip_nodes')} shared nodes, "
              f"leaks {r.get('leaks')}, {(r.get('results') or [{}])[0].get('detail')})")
        # The node setters (T70), on node 1 of item 1 of the copy: a label, off, a colour and
        # a cache mode, which timeline_items must then show; then on again, named by the label.
        node_label = f"MCP live {stamp}"
        for action, more in (("label", {"label": node_label}), ("disable", {}),
                             ("color", {"color": "Teal"}), ("cache", {"cache": "on"})):
            err, r = c.both("node_set", **P, timeline=dup_name, action=action, items=[1],
                            node=1, **more)
            check(items_ok(err, r), f"node_set {action} on node 1, read back, no leak")
        err, r = c.tool("timeline_items", **P, timeline=dup_name, track=1, grades=True, limit=1)
        n1 = (((r.get("rows") or [{}])[0].get("grade") or {}).get("nodes") or [{}])[0]
        check(not err and [n1.get(k) for k in ("label", "enabled", "color", "cache")]
              == [node_label, False, "Teal", "on"],
              f"timeline_items reads the node's label, state, colour and cache mode ({n1})")
        err, r = c.both("node_set", **P, timeline=dup_name, action="enable", items=[1],
                        node_label=node_label)
        check(items_ok(err, r), "node_set enabled the node named by its label, read back")
        # Auto colour on item 1 of the copy: applied twice (the second replaces the first and
        # must say so in its plan), off, on, and cleared, so the copy ends with none.
        for n, action in enumerate(("apply", "apply", "disable", "enable", "clear")):
            err, r = c.both("auto_color", **P, timeline=dup_name, action=action, items=[1])
            check(items_ok(err, r) and any("already has auto colour" in w
                                           for w in r.get("warnings") or []) == (n == 1),
                  f"auto_color {action} on item 1, read back, no leak "
                  f"({[x['detail'] for x in (r or {}).get('results') or []]})")
        # Magic Mask on item 1 of the copy. The run cannot draw a stroke, so with no mask in the
        # node list a track must answer False (T21) and be reported as that, never as verified.
        # What the calls answer on a mask the copied timeline brought along, and what
        # regenerate answers without one, is printed and only held to be reported as it came.
        for action, more in (("track", {"mode": "F"}), ("regenerate", {})):
            err, r = c.both("magic_mask", **P, timeline=dup_name, action=action, items=[1], **more)
            row = ((r or {}).get("results") or [{}])[0]
            said, drawn = (row.get("detail") or {}).get("returned"), (row.get("detail")
                                                                      or {}).get("mask_nodes")
            check(not err and r.get("verified") is False and r.get("leaks") == []
                  and isinstance(said, bool) and row.get("ok") is said
                  and (said is False or bool(drawn) or action == "regenerate"),
                  f"magic_mask {action} reported the call's own answer, unverified, no leak "
                  f"(answered {said}, mask nodes {drawn})")
        # Output blanking on the copy: the timeline's, then item 1's own, then item 1 back on the
        # timeline's, then the timeline's as it was. Resolve is sent the picture's edges, since
        # an untouched timeline read Bottom 2160 and Right 3840 on 21.2.2 (T71); this shows
        # whether the setters count that way too.
        bars, was = {"top": 4, "bottom": 6, "left": 0, "right": 0}, None
        for action, more in (("set_timeline", {"blanking": bars}),
                             ("set_items", {"blanking": {**bars, "left": 2}, "items": [1]}),
                             ("follow_timeline", {"items": [1]}), ("set_timeline", None)):
            if more is None:
                if not was:
                    break
                more = {"blanking": {k.lower(): int(v) for k, v in was.items()}}
            err, r = c.both("output_blanking", **P, timeline=dup_name, action=action, **more)
            was = was or r.get("timeline_blanking")
            check(items_ok(err, r), f"output_blanking {action}, read back, no leak (planned from "
                  f"{r.get('timeline_blanking')} at {r.get('resolution')}: "
                  f"{[x['detail'] for x in r.get('results') or []]})")
        # The effects calls (T69): the first of Resolve's own effects in the OFX catalog (its id
        # starts "Resolve FX/"; a third-party plug-in may be listed first) goes on item 1 of
        # the copy with its default settings, is disabled, and both are read with item_effects.
        # The copy is not the current timeline here, which AddEffect needs: the tool sees to it.
        fx, offset = None, 0
        while not fx and offset is not None:  # name_contains sees names only, so page the ids
            err, r = c.tool("item_effects", **P, catalog=True, category="ofx", offset=offset)
            fx = next((e for e in r.get("rows") or []
                       if str(e["id"]).startswith("Resolve FX/")), None)
            offset = r.get("next_offset")
        check(not err, "item_effects lists the OFX effects Resolve offers")
        if fx:
            err, r = c.both("item_effect_set", **P, timeline=dup_name, action="add", items=[1],
                            category="ofx", effect_id=fx["id"])
            check(items_ok(err, r), f"item_effect_set added '{fx['name']}', read back, no leak")
            err, r = c.both("item_effect_set", **P, timeline=dup_name, action="disable",
                            items=[1], effect_id=fx["id"])
            check(items_ok(err, r), "item_effect_set disabled it, read back, no leak")
            err, r = c.tool("item_effects", **P, timeline=dup_name, category="ofx", limit=1)
            on_item = ((r.get("rows") or [{}])[0].get("effects") or {}).get("ofx") or []
            check(not err and any(e["id"] == fx["id"] and e["enabled"] is False
                                  and isinstance(e["index"], int) for e in on_item),
                  f"item_effects reads it on item 1, disabled, with an index ({on_item})")
        else:
            print("  skip  item_effect_set: no 'Resolve FX/' id in the OFX catalog")
        # CopyAttributes from item 1 of the copy (zoomed, graded and with the effect by now) to
        # item 2. The effects are pasted twice: the details show whether a paste replaces the
        # effects the target has or adds to them.
        if v1_items >= 2:
            pastes = [["scaleX", "scaleY", "position", "opacity"],
                      ["colorCorrection"]] + [["videoPlugins"]] * 2 * bool(fx)
            for names in pastes:
                err, r = c.both("copy_attributes", **P, timeline=dup_name, source=1, targets=[2],
                                attributes=names)
                check(items_ok(err, r), f"copy_attributes pasted {', '.join(names)}, no leak "
                      f"({[x['detail'] for x in (r or {}).get('results') or []]})")
            # A clip colour goes from the item that has one to the other; a source with none is
            # refused, since 21.2.2 left the target's as it was (T73).
            for source, target in ((1, 2), (2, 1)):
                err, r = c.tool("copy_attributes", **P, timeline=dup_name, source=source,
                                targets=[target], attributes=["clipColor"])
                if err:
                    check("has no clip colour" in r.get("summary", ""),
                          f"copy_attributes refuses the clip colour item {source} does not have")
                    continue
                err, r = c.both("copy_attributes", **P, timeline=dup_name, source=source,
                                targets=[target], attributes=["clipColor"])
                check(items_ok(err, r) or not err and bool(r.get("unchanged")),
                      f"copy_attributes pasted item {source}'s clip colour, no leak "
                      f"({[x['detail'] for x in (r or {}).get('results') or []]})")
                break
        else:
            print("  skip  copy_attributes: the timeline has one item on V1")
        if fx:  # the run's own effect comes off item 1 again
            err, r = c.both("item_effect_set", **P, timeline=dup_name, action="remove", items=[1],
                            effect_id=fx["id"])
            check(items_ok(err, r), f"item_effect_set removed '{fx['name']}' from item 1, the rest "
                  f"of the item as before, no leak ({r.get('way_back')}; "
                  f"{(r.get('results') or [{}])[0].get('detail')})")
        frame_path = os.path.join(tmp, "frame.jpg")
        err, r = c.both("export_frame", **P, timeline=dup_name, path=frame_path, max_dimension=640)
        check(not err and r.get("written") and os.path.exists(frame_path), "export_frame wrote a still")
        # The off and on pair: node 1 of item 1 carries the saturation cdl_apply set, so the
        # two frames should differ, as they did on Resolve Studio 21.2.2; an identical pair is
        # refused by the tool and fails here.
        err, r = c.both("export_frame", **P, timeline=dup_name, max_dimension=640,
                        path=os.path.join(tmp, "pair.jpg"), compare={"item": 1, "nodes": [1]})
        check(not err and r.get("written") and items_ok(err, r)
              and all(os.path.exists(p) for p in r["paths"].values()),
              "export_frame compare wrote an off and on pair that differ and put node 1 back "
              f"({(r or {}).get('error')})")
        # ExportThumbnails on each of its three classes, into the temp folder. It is called
        # with another timeline current, as ExportFrame is above.
        sources = [("timeline", {"timeline": dup_name, "frames": [0, 1, 2]}),
                   ("item", {"timeline": dup_name, "item": 1, "frames": [0],
                             "labels": ["MCP live"]})]
        if v1_media:
            sources.append(("clip", {"clip": v1_media, "frames": [0]}))
        else:
            print("  skip  export_thumbnails of a pool clip: item 1 of V1 plays none")
        for kind, source in sources:
            sheet = os.path.join(tmp, f"sheet-{kind}.jpg")
            err, r = c.both("export_thumbnails", **P, path=sheet, max_dimension=960, **source)
            check(not err and r.get("exit_status") == 0 and os.path.exists(sheet)
                  and (r["columns"] or 0) * (r["rows"] or 0) >= len(source["frames"])
                  and 0 < max(r["width"] or 0, r["height"] or 0) <= 960,
                  f"export_thumbnails wrote a grid from a {kind}, within the size asked "
                  f"({(r or {}).get('error')})")
        # Item 1's grade as each kind of LUT, into the temp folder; the tool reads a .cube back.
        for kind, name in (("cube17", "17.cube"), ("cube33", "33.cube"), ("cube65", "65.cube"),
                           ("panasonic_vlut", "panasonic.vlt")):
            lut_path = os.path.join(tmp, name)
            err, r = c.both("export_lut", **P, timeline=dup_name, item=1, kind=kind,
                            path=lut_path)
            check(not err and r.get("exit_status") == 0 and os.path.exists(lut_path),
                  f"export_lut wrote item 1's grade as {kind} ({(r or {}).get('error')})")
        # A still album of the run's own: made, one saved still imported (the frame exported
        # above, and the .drx when one is given), then a still of every clip of the copy
        # grabbed. Its stills come out again at the end; the empty album stays, since the API
        # has no call that deletes one.
        stills_in = [p for p in (frame_path, a.drx) if p and os.path.exists(p)]
        err, r = c.both("still_albums", **P, action="create", album=still_album)
        if check(not err and r.get("exit_status") == 0, "still_albums made an album and read "
                 f"it back ({[x['detail'] for x in (r or {}).get('results') or []]})"):
            for f in stills_in:
                err, r = c.both("still_albums", **P, action="import", album=still_album, files=[f])
                check(not err and r.get("exit_status") == 0, "still_albums imported a saved "
                      f"{os.path.splitext(f)[1]} still, no other album changed "
                      f"({[x['detail'] for x in (r or {}).get('results') or []]})")
            err, r = c.both("still_albums", **P, action="grab_all", album=still_album,
                            timeline=dup_name, frame="middle")
            check(not err and r.get("exit_status") in (0, 2) and r["results"][0]["ok"],
                  f"still_albums grabbed a still per clip ({(r or {}).get('clips')} clips: "
                  f"{[x['detail'] for x in (r or {}).get('results') or []]})")
            err, r = c.tool("list_still_albums", **P, album=still_album)
            check(not err and len(r["rows"]) == 1 and r["rows"][0]["kind"] == "still"
                  and (r["rows"][0]["stills"] or 0) > len(stills_in),
                  f"list_still_albums reads the album's stills ({r.get('rows')})")
            labels = ((r.get("rows") or [{}])[0].get("labels")) or []
            if labels:  # one of the run's own stills; the rest go at the end
                err, r = c.both("still_albums", **P, action="delete_stills", album=still_album,
                                stills=[{"index": 1, "label": labels[0] or ""}])
                check(not err and r.get("exit_status") == 0, "still_albums deleted one still of "
                      "the run's own album, no other album changed "
                      f"({[x['detail'] for x in (r or {}).get('results') or []]})")
        err, r = c.both("apply_effect", **P, timeline=dup_name, effect="dip-to-black", items=[1])
        check(items_ok(err, r), "apply_effect added the dip-to-black comp and read it back")
        # The render cache of item 1 of the copy (it holds the comp above by now), each word in
        # turn, ending on the ones a new item has. 21.2.2 refused the stub's bool and words
        # (T74), so the constants' numbers are sent now; when Resolve refuses those too, the tool
        # must say so, and the line below shows it. An item that reads as asked writes nothing.
        for action, word in (("color_cache", "enabled"), ("color_cache", "disabled"),
                             ("fusion_cache", "enabled"), ("fusion_cache", "disabled"),
                             ("fusion_cache", "auto")):
            err, r = c.both("clip_state", **P, timeline=dup_name, action=action, items=[1],
                            cache=word)
            no = "RESOLVE REFUSED" in r.get("summary", "")
            check(items_ok(err, r) or not err and (bool(r.get("unchanged"))
                                                   or no and r.get("leaks") == []),
                  f"clip_state {action} {word} on item 1, "
                  f"{'REFUSED BY RESOLVE and said so' if no else 'read back'}, no leak "
                  f"({[x['detail'] for x in (r or {}).get('results') or []]})")
        # Item 1 of the copy off, then on again. Its linked sound must not follow: when it does,
        # the run fails here and linked_changed says so.
        for action in ("disable", "enable"):
            err, r = c.both("clip_state", **P, timeline=dup_name, action=action, items=[1])
            check(items_ok(err, r) and r.get("linked_changed") == [],
                  f"clip_state {action} on item 1, read back, no other item of the copy switched "
                  f"(leaks {r.get('leaks')}, linked {r.get('linked_changed')}, "
                  f"{[x['detail'] for x in (r or {}).get('results') or []]})")
        # Settings on a second copy, so the framing cases below keep the size and scaling their
        # plans were made for. The scaling goes to each of two values, so one of the two runs is
        # a change; the last run gives one good and one bad value, and must name the bad one and
        # report on both (README.md does not say whether one after the bad one is still applied,
        # so which way the good one went is printed). The project's own settings existed before: a dry
        # run only.
        settings_tl = f"MCP live {stamp} settings [auto]"
        err, r = c.both("duplicate_timeline_auto", **P, timeline=dup_name, new_name=settings_tl)
        if check(not err and r.get("mismatches") == [], "a copy for settings_set was made"):
            scaling = "timelineInputResMismatchBehavior"
            for values in ({"useCustomSettings": "1", scaling: "scaleToFit"},
                           {scaling: "scaleToCrop", "timelineResolutionWidth": 1280,
                            "timelineResolutionHeight": 720}):
                err, r = c.both("settings_set", **P, scope="timeline", timeline=settings_tl,
                                settings=values)
                check(not err and r.get("not_taken") == [] and r.get("leaks") == []
                      and r.get("exit_status") in (0, 2),
                      f"settings_set {values} on the copy, read back, nothing else changed "
                      f"elsewhere (answered {r.get('returned')}, also changed "
                      f"{r.get('also_changed')})")
            bad = "timelineOutputResMismatchBehavior"
            err, r = c.both("settings_set", **P, scope="timeline", timeline=settings_tl,
                            settings={scaling: "scaleToFit", bad: "no such value"})
            taken, lost = r.get("taken") or [], r.get("not_taken") or []
            check(not err and bad in lost and sorted(taken + lost) == sorted([scaling, bad])
                  and r.get("exit_status") == 1,
                  "settings_set named the bad value; the good one was "
                  f"{'taken' if scaling in taken else 'NOT taken'} "
                  f"(answered {r.get('returned')}, {r.get('results')})")
        err, r = c.tool("settings_set", **P, scope="project",
                        settings={"timelineSaveThumbsInProject": "1"})
        check(not err and bool(r.get("plan_sha")), "settings_set planned a project setting")
        err, r = c.tool("settings_set", **P, scope="project",
                        settings={"colorScienceMode": "davinciYRGB"})
        check(err and "set_color_management" in r.get("summary", ""),
              "settings_set refuses a colour setting and names set_color_management")
        generator_case(c, P, dup_name, stamp)
        if "stabilize" in todo:
            err, r = c.both("stabilize", **P, timeline=dup_name, items=[1], max_items=1)
            check(not err and r["results"] and r["results"][0]["ok"], "stabilize returned True on item 1")

        print("Writes on the pool and project")
        err, r = c.both("link_proxies", **P)
        check(not err or nothing_to_do(err, r), "link_proxies ran, or had no BRAW clip to link")
        err, r = c.both("relink", **P, search_roots=[a.relink_root or tmp])
        check(not err or nothing_to_do(err, r), "relink ran, or had no offline clip to relink")
        ingested = []  # the files ingest imported, with the bin each went to
        if "ingest" in todo:
            err, r = c.both("ingest", **P, paths=[a.ingest], parent=f"MCP live {stamp} ingest")
            check(not err and r["exit_status"] in (0, 2), "ingest ran")
            ingested = [x for x in r.get("results") or [] if x["result"] in ("imported", "tagged")]
            if ingested:
                plan = os.path.join(tmp, "keywords.tsv")
                with open(plan, "w", encoding="utf-8") as f:
                    f.write(f"clip_id\tkeywords\n{os.path.basename(ingested[0]['path'])}\tmcplive\n")
                err, r = c.both("clip_keywords", **P, plan=plan)
                check(not err and r["problems"] == [], "clip_keywords tagged an ingested clip and read it back")
                transcription_case(c, P, [os.path.basename(x["path"]) for x in ingested], tmp)
            else:
                print("  skip  clip_keywords, clip_transcription, motion_deblur and what uses ingest's clips: ingest imported nothing "
                      "(already in the pool? build a fresh kit)")
        own_bin = ingested[0]["bin"] if ingested else None
        ladder = None  # the picture-only timeline timeline_from_clips builds
        if "timeline_from_clips" in todo and (a.bin or own_bin):
            tl_name = f"MCP live {stamp} ladder [auto]"
            err, r = c.both("timeline_from_clips", **P, name=tl_name, bin=a.bin or own_bin)
            if check(not err and r["problems"] == [] and r["created"] and
                     all(i["ok"] for i in r["items"]),
                     "timeline_from_clips built the bin in order and read every item back"):
                ladder = tl_name
            check(not r.get("ui_restore_problems"), "its UI (timeline, playhead, page) was put back")
        if "scene_cuts" in todo and ladder:
            scene_cuts_case(c, P, ladder, stamp)
        if "camera_sound" in todo and (a.silent_timeline or ladder):
            tl_name = f"MCP live {stamp} sound [auto]"
            err, r = c.both("duplicate_timeline_auto", **P, timeline=a.silent_timeline or ladder,
                            new_name=tl_name)
            check(not err and r.get("mismatches") == [], "the silent copy matches its origin")
            err, r = c.both("camera_sound", **P, timeline=tl_name)
            check(not err and r["placed"] and r["problems"] == [],
                  "camera_sound placed each clip's sound on A1 and read it back")
        if "camera_bins" in todo and (a.camera_bins or own_bin):
            err, r = c.both("camera_bins", **P, folder=a.camera_bins or own_bin,
                            parent=f"MCP live {stamp} cameras")
            check(not err and r["problems"] == [], "camera_bins sorted the bin and read each move back")
        if ingested:  # after the cases above, which take every clip of the ingest's bin
            deblur_case(c, P, os.path.basename(ingested[0]["path"]), stamp)
        if "queue_render" in todo:
            deliver = {**P, "timeline": dup_name, "destination": "client_master",
                       "target_dir": a.render_dir}
            # The render options first, then a plain job, which must not have caught them from
            # the Deliver page. The size check is a dry run: whether Resolve lists a timeline's
            # own size is not known, so its answer is printed and only held to be a real one.
            err, r = c.tool("queue_render", **deliver, check_size=True,
                            name={"client": "McpLive", "slug": f"size-{stamp}"})
            check(not err or "is not among the" in r.get("summary", ""),
                  "queue_render check_size read Resolve's list of sizes")
            err, r = c.both("queue_render", **deliver, flat_pass="on", disable_sizing=True,
                            name={"client": "McpLive", "slug": f"flat-{stamp}"})
            job = r.get("job") or {}
            job_ids += [job["JobId"]] if job.get("JobId") else []
            made_folder = r.get("made_folder")
            check(not err and job and r["readback_problems"] == [] and not any(
                "COULD NOT" in w for w in r["warnings"]),
                "queue_render flat pass and no sizing queued, read back and switched off again "
                f"(FlatPass {job.get('FlatPass')!r}, DisableSizingAndBlankingOutput "
                f"{job.get('DisableSizingAndBlankingOutput')!r})")
            err, r = c.both("queue_render", **deliver,
                            name={"client": "McpLive", "slug": f"live-{stamp}"})
            job = r.get("job") or {}
            job_ids += [job["JobId"]] if job.get("JobId") else []
            made_folder = made_folder or r.get("made_folder")
            check(not err and job and r["readback_problems"] == [], "render queued and read back")
            check(not job.get("FlatPass") and not job.get("DisableSizingAndBlankingOutput"),
                  "the job after a flat one is graded and framed "
                  f"(FlatPass {job.get('FlatPass')!r}, DisableSizingAndBlankingOutput "
                  f"{job.get('DisableSizingAndBlankingOutput')!r})")
            restore = [w for w in r.get("warnings", []) if "back to" in w or "stays" in w]
            if not (before["format"] or {}).get("codec"):  # unreadable before: the guard says so
                restore = [w for w in restore if "codec read empty" not in w
                           and "had no format set before" not in w]
            check(not restore, "Deliver format and render mode put back without warnings")
            if job_ids:  # the first of the run's own jobs, by the tool; the rest go at the end
                err, r = c.both("render_job_delete", **P, job_id=job_ids[0])
                if check(not err and r.get("exit_status") == 0,
                         f"render_job_delete took the run's own job out and no other (leaks "
                         f"{r.get('leaks')}, {(r.get('results') or [{}])[0].get('detail')})"):
                    job_ids.pop(0)
        if "import_timeline" in todo:
            tl_name = f"MCP live {stamp} fcpxml [auto]"
            err, r = c.both("import_timeline", **P, name=tl_name, file=a.fcpxml)
            check(not err and r["problems"] == [] and r["created"] and
                  all(i["ok"] for i in r["items"]),
                  "import_timeline imported the file and read every video clip back in place")
            check(not r.get("ui_restore_problems"), "its UI (timeline, playhead, page) was put back")
        framed = dup_name  # the timeline --reframe-plan and --crops were made for
        if "assemble_timeline" in todo:
            framed = f"MCP live {stamp} method [auto]"
            err, r = c.both("assemble_timeline", **P, name=framed, manifest=a.method_manifest)
            if not check(not err and r.get("created") and r.get("problems") == [],
                         "assemble_timeline built the method timeline and read it back"):
                framed = None
        # vertical_apply first: it refuses items whose zoom is not crops.json's, which reframe_apply changes.
        if "vertical_apply" in todo and framed:
            tl_name = f"MCP live {stamp} 9x16 [auto]"
            err, r = c.both("vertical_apply", **P, timeline=tl_name, source_timeline=framed,
                            crops=a.crops)
            both_rows = (r.get("results") or []) + (r.get("plate_results") or [])
            check(not err and both_rows and all(x["ok"] for x in both_rows),
                  "vertical_apply built the 9:16 copy and read every framing back")
        if "reframe_apply" in todo and framed:
            err, r = c.both("reframe_apply", **P, timeline=framed, plan=a.reframe_plan)
            check(items_ok(err, r), "reframe_apply wrote the plan, read back, no leak")
        sync_bin = f"MCP live {stamp} sync"
        if "sync" in todo:
            tl_name = f"MCP live {stamp} sync [auto]"
            err, r = c.both("sync", **P, reference=a.sync[0], other=a.sync[1], name=tl_name,
                            bin=sync_bin)
            placements = (r.get("built") or {}).get("placements") or []
            check(not err and placements and all(p["ok"] for p in placements) and r["problems"] == [],
                  "sync stacked the pair at the measured offset and read each placement back")
        # A clip ingest did not import, so detect's tags are not on it yet.
        retag = ({"clips": [a.retag]} if a.retag else
                 {"folder": sync_bin, "clips": [os.path.basename(a.sync[0])]}
                 if "sync" in c.real_ok else None)
        if "retag_input_space" in todo and retag:
            err, r = c.both("retag_input_space", **P, **retag)
            rows = r.get("results") or []
            retagged.update(x["id"] for x in rows if x.get("id"))
            check(not err and r.get("problems") == [] and
                  [x["result"] for x in rows] in (["retagged"], ["already tagged"]),
                  "retag_input_space set the clip's input tags from detect and read them back")
        if "create_captions" in todo:
            err, r = c.both("create_captions", **P, timeline=dup_name)
            check(not err and r.get("items", 0) > 0 and not r.get("ui_restore_problems"),
                  "captions made, read back from the subtitle track, UI put back")
        if "cut" in todo:
            err, r = c.both("cut", **P, manifest=a.manifest, clips=[a.clip],
                            prefix=f"MCPlive{stamp}")
            check(not err and r["created"], "cut built its timelines")
            if not err and r["created"]:
                # Clean read speech has no filler or long silence, so the review would plan
                # no marker. A words file of the harness's own, one "um" in the middle of the
                # clip's first span, holds one filler row by construction (silences off).
                words = os.path.join(tmp, "words.json")
                with open(words, "w", encoding="utf-8") as f:
                    json.dump(filler_words(a.manifest, a.clip), f)
                err, r = c.both("trim_review_markers", **P, timeline=r["created"][0],
                                manifest=a.manifest, words=words, audio=False)
                check(not err and r["results"] and all(x["ok"] for x in r["results"]),
                      "trim_review_markers added each marker to the cut and read it back")
        err, r = c.tool("smart_reframe", **P, timeline=dup_name, max_items=1, dry_run=True)
        check(not err and bool(r.get("plan_sha")), "smart_reframe dry run planned on the copy")
        err, r = c.tool("normalize_audio", **P, timeline=dup_name, dry_run=True)
        silent = err and "audio track 1" in r.get("summary", "") and "has no items" in r.get("summary", "")
        check((not err and bool(r.get("plan_sha"))) or silent, "normalize_audio planned or the copy is silent")
        err, r = c.tool("quick_export_review", **P, timeline=dup_name, target_dir=tmp,
                        custom_name=f"quick_{stamp}", personal_mode=True, dry_run=True)
        check(not err and bool(r.get("plan_sha")), "quick_export_review personal-mode dry run planned")
        err, r = c.tool("create_project", project=f"MCP live personal {stamp}",
                        confirm_switch_from=a.project, personal_mode=True, dry_run=True)
        check(not err and bool(r.get("plan_sha")), "create_project personal-mode dry run planned")
    finally:
        code = c.close()
        shutil.rmtree(tmp, ignore_errors=True)
        # Always take the test jobs back out, even when a later step raised.
        with api.ResolveLock():
            pm, project = api.current_project(resolve)
            if job_ids:
                rendering = project.IsRenderingInProgress()
                check(not rendering, "no render was started")
                if not rendering:
                    check(all([project.DeleteRenderJob(j) for j in job_ids]),
                          f"the {len(job_ids)} test render job(s) were deleted")
            if made_folder:
                # The folder the destination made for the job; empty, as nothing rendered.
                try:
                    os.rmdir(made_folder)
                except OSError:
                    pass
        # The run's own still album is emptied; every still in it is this run's.
        with api.ResolveLock():
            pm, project = api.current_project(resolve)
            gallery = project.GetGallery()
            for album in (gallery.GetGalleryStillAlbums() if gallery else None) or []:
                if gallery.GetAlbumName(album) == still_album and album.GetStills():
                    check(bool(album.DeleteStills(album.GetStills())),
                          "the run's stills were deleted from its own album")
        # The harness's own stills come back out of its PowerGrade album, which every
        # project shares; the album stays (the API cannot delete one), empty.
        with api.ResolveLock():
            pm, project = api.current_project(resolve)
            gallery = project.GetGallery() if a.powergrade else None
            for album in (gallery.GetGalleryPowerGradeAlbums() if gallery else None) or []:
                if gallery.GetAlbumName(album) == PG_ALBUM:
                    ours = [s for s in album.GetStills() or []
                            if album.GetLabel(s) == f"MCP live {stamp}"]
                    if ours:
                        check(bool(album.DeleteStills(ours)),
                              "the harness's PowerGrade still was deleted")
    check(code == 0, "the server exited cleanly")

    with api.ResolveLock():
        pm, project = api.current_project(resolve)
        after = snapshot(project)
        ui1 = (resolve.GetCurrentPage(), project.GetCurrentTimeline().GetUniqueId())

    print("Nothing that existed changed")
    changed = [f"{v[0]}" for k, v in before["timelines"].items() if after["timelines"].get(k) != v]
    check(not changed, "every pre-existing timeline is unchanged" +
          (f" (changed: {', '.join(changed)})" if changed else ""))
    new = [after["timelines"][k][0] for k in after["timelines"] if k not in before["timelines"]]
    # A delete copies its [auto] timeline first: those copies are the run's too, by name.
    check(all(n.endswith(" [auto]") or n.startswith(f"MCP live {stamp}") and "[snapshot " in n
              for n in new), f"every new timeline is [auto] or a snapshot of one ({len(new)} new)")
    changed = {}
    for k, v in before["clips"].items():
        now = after["clips"].get(k) or {}
        keys = sorted(key for key in set(v) | set(now)
                      if key not in VOLATILE_CLIP_PROPS and v.get(key) != now.get(key)
                      and not (k in retagged and key in RETAG_PROPS))
        if keys:
            changed[v.get("Clip Name") or k] = keys
    check(not changed, "every pre-existing clip's properties are unchanged" +
          (f" (changed: {changed})" if changed else ""))
    check(after["jobs"] == before["jobs"], "the render queue is as it was")
    was = before["format"] or {}
    if was.get("codec"):
        check(after["format"] == before["format"], "the Deliver format and codec are as they were")
    elif was.get("format") not in (None, "", "unknown"):
        check((after["format"] or {}).get("format") == was["format"],
              "the Deliver format is as it was (its codec read empty before, so cannot be compared)")
    else:
        print(f"  skip  the Deliver format read {was!r} before, so nothing can be compared")
    check(ui1 == ui0, "the page and current timeline are as they were")

    passed, skipped = sorted(c.real_ok & writes), sorted(writes - c.real_ok)
    print(f"\nWrite tools run for real: {len(passed)} of {len(writes)}"
          + (f"; not run: {', '.join(skipped)}" if skipped else ""))
    for t in skipped:
        print(f"  {t}: " + (NEVER.get(t) or ("no material given (production/tests/live_kit.py "
                                            "writes it)" if t not in todo else
                                            "its material was given, but an earlier step it "
                                            "needs failed, or it did (see above)")))
    if not FAILS:
        stamp_pass(tools_read.live_pass_path(), passed, skipped)
        print(f"Stamped {tools_read.live_pass_path()}")
    print(f"\n{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failed check(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    status = 1
    try:
        status = main()
    except BaseException:
        # os._exit below skips the interpreter's own traceback print, so
        # print it here or the run ends silent with exit 1.
        import traceback
        traceback.print_exc()
        print("FAIL: the harness stopped on the exception above", flush=True)
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(status)
