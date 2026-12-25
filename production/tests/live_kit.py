#!/usr/bin/python3
"""
Synthetic material for the live harness, so one run of live_mcp_sandbox.py
reaches every write tool but set_color_management. Offline: nothing here
touches Resolve. Then it prints the harness command line.

    /usr/bin/python3 production/tests/live_kit.py OUT \\
        [--project NAME] [--project-id ID] [--timeline NAME] [--lut CUBE]

OUT must not exist yet and must sit outside any git tree. Build a fresh kit
for each run: ingest skips a file already in the pool. What it writes, from
ffmpeg's lavfi sources and the toolkit's own offline steps:

    ingest/          three 1920x1080 24 fps clips with sound. Each carries the
                     handler name OBS writes, so detect pins it (rule 10,
                     Rec.709) rather than calling it ffmpeg output (rule 0a),
                     which ingest would skip. Clip a's sound is tone "words".
                     On a Mac a fourth, "speech", holds two sentences spoken by
                     the system voice (say), for clip_transcription
    cut/             words.json (those words' times, Whisper-shaped),
                     approved.md and a cut manifest of two spans of clip a
                     (cutlist.build_manifest), passed through endcheck here
    sync/            a camera clip and a recorder WAV that heard one pink-noise
                     bed, the recorder starting 2.5 s (60 frames) later,
                     measured with sync.measure here
    method/          a three-slot 16:9 method filled with the three clips, and
                     its manifest (methods.to_manifest) for assemble_timeline
    kit.fcpxml       that manifest through rpresolve.interchange
    framing.json     reframe.plan_items on the method timeline's items, for
                     3840x2160 at scaleToCrop (what assemble_timeline makes),
                     each framed by hand at zoom 1.2
    vertical/        crops.json for the same items through `vertical plan`,
                     `draft` and `review` (the preview is drawn, then marked)
    renders/         an empty folder for --render-dir

The harness takes --bin, --camera-bins, --silent-timeline and --retag from
what its own ingest and sync steps import, so the command names no pool clip.
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpresolve import cutlist, detect, interchange, methods, paths, reframe  # noqa: E402

HARNESS = HERE / "live_mcp_sandbox.py"
WORKFLOW = HERE.parent / "resolve_workflow.py"
FPS = 24
SIZE = "1920x1080"
CLIP = "kit"  # the cut manifest's one clip
METHOD_SIZE = [3840, 2160]  # assemble_timeline's default width and height
HAND = (0.4, 1.2)  # the hand framing: x share and zoom on the fill scale
SYNC_OFFSET_S = 2.5
# Clip a's "speech": one tone per word, at known times, two sentences.
SENTENCES = (("Morning", "light", "reaches", "the", "harbour", "wall"),
             ("Boats", "return", "before", "evening", "tide"))
SPOKEN = ("The boats left the harbour before the light came up. "
          "Nobody on the wall was in a hurry this morning.")
LEAD_S, WORD_S, GAP_S, SENTENCE_GAP_S = 0.8, 0.36, 0.14, 0.9


def names(out, stamp):
    """Every path the kit writes that the command names."""
    out = Path(out)
    return {"ingest": out / "ingest", "clips": [out / "ingest" / f"kit{stamp}-{x}.mov" for x in "abc"],
            "speech": out / "ingest" / f"kit{stamp}-speech.mov", "cam": out / "sync" / f"kit{stamp}-cam.mov", "rec": out / "sync" / f"kit{stamp}-rec.wav",
            "manifest": out / "cut" / "manifest.json", "method": out / "method" / "manifest.json",
            "fcpxml": out / "kit.fcpxml", "framing": out / "framing.json",
            "crops": out / "vertical" / "crops.json", "renders": out / "renders"}


def command(out, stamp, project="RP Automation Sandbox", project_id="<the sandbox unique id>",
            timeline="<an existing timeline with speech, to copy>",
            lut="<a .cube, absolute or in the LUT folder>"):
    """The harness command line for a kit in out, as a list."""
    n = names(out, stamp)
    return ["/usr/bin/python3", str(HARNESS), "--project", project, "--project-id", project_id,
            "--timeline", timeline, "--lut", lut, "--render-dir", str(n["renders"]),
            "--ingest", str(n["ingest"]), "--manifest", str(n["manifest"]), "--clip", CLIP,
            "--fcpxml", str(n["fcpxml"]), "--method-manifest", str(n["method"]),
            "--reframe-plan", str(n["framing"]), "--crops", str(n["crops"]),
            "--sync", str(n["cam"]), str(n["rec"]), "--stabilize", "--captions", "--powergrade"]


def word_times():
    """[(word, start, end)] of clip a's tones, and the out-point of each sentence."""
    t, words, outs = LEAD_S, [], []
    for sentence in SENTENCES:
        for w in sentence:
            words.append((w, round(t, 3), round(t + WORD_S, 3)))
            t += WORD_S + GAP_S
        t += SENTENCE_GAP_S - GAP_S
        outs.append(round(words[-1][2] + SENTENCE_GAP_S / 2, 3))
    return words, outs


def whisper(words):
    """A Whisper-shaped words JSON, one segment per sentence."""
    segs, i = [], 0
    for n, sentence in enumerate(SENTENCES):
        ws = words[i:i + len(sentence)]
        i += len(sentence)
        text = " " + " ".join(w for w, _, _ in ws) + "."
        segs.append({"id": n, "seek": 0, "start": ws[0][1], "end": ws[-1][2], "text": text,
                     "tokens": list(range(1, len(ws) + 2)), "temperature": 0.0,
                     "avg_logprob": -0.2, "compression_ratio": 1.1, "no_speech_prob": 0.01,
                     "words": [{"word": " " + w, "start": a, "end": b, "probability": 0.95}
                               for w, a, b in ws]})
    return {"text": "".join(s["text"] for s in segs), "language": "en", "segments": segs}


def ffmpeg(*args, cwd=None):
    subprocess.run([cutlist.FFMPEG, "-v", "error", "-y", *args], check=True,
                   stdin=subprocess.DEVNULL, cwd=cwd)


def camera_clip(path, video, audio, seconds, stamp, cwd=None):
    """An H.264 and AAC .mov with the OBS handler name, its own stamp in the
    title so no two kits hash alike (cut finds its source by sha256)."""
    ffmpeg("-f", "lavfi", "-i", f"{video}=size={SIZE}:rate={FPS}:duration={seconds}",
           "-f", "lavfi", "-i", audio, "-map", "0:v", "-map", "1:a", "-t", str(seconds),
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-ar", "48000", "-fflags", "+bitexact", "-metadata", f"title=kit {stamp}",
           "-metadata:s:v", "handler_name=OBS Video Handler", str(path), cwd=cwd)


def bed(start, seconds):
    """The pink-noise bed both sync files heard, from `start` for `seconds`."""
    return (f"anoisesrc=color=pink:seed=42:amplitude=0.3:sample_rate=48000:duration=20,"
            f"atrim=start={start}:duration={seconds},asetpts=N/SR/TB")


def write_json(path, data):
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def workflow(*args):
    p = subprocess.run([sys.executable, str(WORKFLOW), *map(str, args)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
    if p.returncode:
        raise SystemExit(f"resolve_workflow.py {' '.join(map(str, args[:2]))} failed:\n{p.stdout}")


def build(out, stamp):
    """Write the kit into out (which must not exist) and check it. Returns names(out, stamp)."""
    out = Path(out).resolve()
    if out.exists():
        raise SystemExit(f"{out} exists; give a folder that does not exist yet")
    problem = paths.out_problem(str(out / "x"), any_git_tree=True)
    if problem:
        raise SystemExit(problem)
    n = names(out, stamp)
    for d in ("ingest", "sync", "cut", "method", "renders"):
        (out / d).mkdir(parents=True)

    words, outs = word_times()
    gate = "+".join(f"between(t,{a},{b})" for _, a, b in words)
    a, b, c = n["clips"]
    camera_clip(a, "testsrc2", f"sine=frequency=220:sample_rate=48000,volume='{gate}':eval=frame", 9, stamp)
    camera_clip(b, "smptehdbars", "sine=frequency=330:sample_rate=48000,volume=0.1", 6, stamp)
    camera_clip(c, "testsrc", "anoisesrc=color=brown:seed=7:amplitude=0.2:sample_rate=48000", 6, stamp)
    if shutil.which("say"):
        voice = out / "voice.aiff"
        subprocess.run(["say", "-o", str(voice), SPOKEN], check=True, stdin=subprocess.DEVNULL)
        camera_clip(n["speech"], "testsrc2", f"amovie={voice.name},aresample=48000,apad", 9, stamp,
                    cwd=out)
        voice.unlink()
    camera_clip(n["cam"], "testsrc2", bed(0, 12), 12, stamp)
    ffmpeg("-f", "lavfi", "-i", bed(SYNC_OFFSET_S, 16), "-c:a", "pcm_s24le", str(n["rec"]))

    write_json(out / "cut" / "words.json", whisper(words))
    (out / "cut" / "approved.md").write_text(
        "\n".join(" ".join(s) + "." for s in SENTENCES) + "\n", encoding="utf-8")
    spans = [(0.5, outs[0]), (outs[0] + 0.2, outs[1])]
    write_json(n["manifest"], cutlist.build_manifest(
        {CLIP: spans}, str(a), FPS, str(out / "cut" / "words.json"),
        str(out / "cut" / "approved.md"), reframe={"face_x": 960}))

    slot = {"seconds": 2.0, "query": "any test pattern", "move": "static", "speed": 1.0,
            "transition_out": {"type": "cut", "frames": 0}, "effect": None, "scale": None,
            "text": None}
    method = {"edit_method": 1, "id": "kit-ladder", "name": "Kit ladder",
              "summary": "Three test clips, two seconds each, cut end to end.",
              "fits": ["people"], "aspect": "16:9", "fps": FPS, "length_s": 6.0, "bpm": None,
              "look": None, "rules": {"reuse": False, "min_shot_s": 0.5, "snap_to_beat": False,
                                      "end": None},
              "slots": [dict(slot, role=r) for r in ("establishing", "detail", "place")]}
    write_json(out / "method" / "method.json", method)
    m = methods.to_manifest(methods.load(str(out / "method" / "method.json")),
                            [{"source_path": str(p), "in": 0.5, "out": 3.0} for p in (a, b, c)])
    write_json(n["method"], m)
    text, _rep = interchange.build(m, "fcpxml", title="kit")
    n["fcpxml"].write_text(text, encoding="utf-8")

    path_of = {s["id"]: s["path"] for s in m["sources"]}
    items = [{"name": os.path.basename(path_of[s["source"]]), "path": path_of[s["source"]],
              "in": s["in"], "out": s["out"]} for s in m["clips"][0]["spans"]]
    plan = reframe.plan_items(items, aspect=reframe.MASTER, master_size=METHOD_SIZE,
                              scaling=reframe.SCALE_TO_CROP,
                              hand={i: (HAND[0], None, HAND[1]) for i in range(1, len(items) + 1)},
                              # test patterns have no face and hand framing wins anyway; this
                              # also keeps the macOS Vision helper out of a Linux build
                              detect=lambda paths: {p: [] for p in paths})
    write_json(n["framing"], plan)
    write_json(out / "items.json", [dict(it, zoom=1.0) for it in items])
    workflow("vertical", "plan", out / "items.json", "--out", out / "vertical")
    workflow("vertical", "draft", n["crops"])
    workflow("vertical", "review", n["crops"])

    check(n, plan)
    return n


def check(n, plan):
    """What each write tool will need of the kit, measured offline. Raises SystemExit."""
    problems = []
    rows, _missing = detect.detect_paths(
        [str(p) for p in n["clips"] + [n["cam"], n["speech"]] if p.exists()])
    problems += [f"detect does not pin {os.path.basename(r['path'])}: {r['note']}"
                 for r in rows if r["rule"] != "10"]
    m = cutlist.load_manifest(str(n["manifest"]))
    problems += [f"endcheck span {r['span']}: {r['reason']}" for r in cutlist.endcheck(m)
                 if not r["ok"]]
    problems += [f"framing: {i['name']} has no crop ({i['status']})" for i in plan["items"]
                 if i["entry"].get("x") is None]
    with open(n["crops"], encoding="utf-8") as f:
        if not json.load(f).get("reviewed"):
            problems.append("crops.json is not marked reviewed")
    try:
        from rpresolve import sync
    except ImportError as e:  # numpy; /usr/bin/python3 on the Mac has it
        problems.append(f"sync pair not measured: {e}")
    else:
        r = sync.measure(str(n["cam"]), str(n["rec"]))
        if not r["match"] or abs(r["offset_s"] - SYNC_OFFSET_S) > 0.5 / FPS:
            problems.append(f"sync pair measures offset {r['offset_s']} s, match {r['match']}, "
                            f"{'; '.join(r.get('reasons') or [])}")
    if problems:
        raise SystemExit("the kit failed its own check:\n  " + "\n  ".join(problems))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", help="a folder that does not exist yet, outside any git tree")
    for flag in ("--project", "--project-id", "--timeline", "--lut"):
        ap.add_argument(flag, help="filled into the printed command (default: a placeholder)")
    a = ap.parse_args(argv)
    stamp = time.strftime("%y%m%d%H%M%S")
    build(a.out, stamp)
    given = {k: v for k, v in (("project", a.project), ("project_id", a.project_id),
                               ("timeline", a.timeline), ("lut", a.lut)) if v}
    print(f"Wrote the kit to {Path(a.out).resolve()}. crops.json is marked reviewed by the kit: "
          "its preview and sheet are test patterns, there to look at.\n"
          "--powergrade waits for a person to click item 1 on the Color page; drop it to run "
          "unattended. --captions needs speech on --timeline. Run with Resolve open on the "
          "sandbox:\n")
    print(" ".join(shlex.quote(x) for x in command(Path(a.out).resolve(), stamp, **given)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
