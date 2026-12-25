"""
rpresolve.cliptranscript: Resolve's own transcription of a media pool clip, behind the MCP tool
clip_transcription. Two steps:

- transcribe: MediaPoolItem.TranscribeAudio on one clip. By Blackmagic's changelog the call is
  non-blocking, so this starts the job and never says it is done (job_status follows it).
- export: MediaPoolItem.GetTranscription, screened and written to a file in the Whisper shape
  cutlist.load_words, wordsnap and pacing read.

The transcript is never returned, logged or named in an error. It is held in memory, screened by
rpresolve.guard.screen against the clip's own sound (Resolve gives none of the numbers Whisper
does, so without the sound there would be no screen worth the name), and only the screened copy
is written. A failed screen writes nothing. A detected speaker is a person's name, so the file and
the result say Speaker 1, Speaker 2, numbered in the order they first speak.

The times Resolve gives are timecodes of the clip. They become seconds from the clip's first
frame with its frame rate, Start TC and Drop frame properties, and one that falls outside the clip
refuses the export: the timecodes are then not what the stub says they are.

Neither call is run live.
"""

import json
import os
import re
import time
from fractions import Fraction

from . import api, captions, deliver, guard, resolve21, snapshot
from .framewrite import _new_files
from .retag import _pick
from .workflows import Refused, _walk_bins, plan_sha

SILENCE = "(...)"  # the stub: the text of a pause
IDLE = ("inactive", "complete", "cancelled", "failed")  # JobStatus words with no job running
SETTLE_READS, SETTLE_S = 6, 0.5  # reads of the job after a start, and the wait between them
# Project settings a transcription follows; reported in the plan.
SETTINGS = ("transcriptionLanguage", "transcriptionExtendedLanguageSupport", "speakerDetection")


def _open(resolve, project_name, project_id, clip):
    """(pm, project, pin, the pool clip, {name, unique_id, bin, type}) for one file-backed clip."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    picked, missed = _pick(list(_walk_bins(api.media_pool_root(project)[1])), [clip])
    if missed:
        raise Refused(f"media pool clip '{clip}': {missed[0]['reason']}")
    where, item = picked[0]
    about = {"name": item.GetName(), "unique_id": item.GetUniqueId(), "bin": where,
             "type": str(item.GetClipProperty("Type") or "")}
    if not item.GetClipProperty("File Path"):
        raise Refused(f"'{about['name']}' is not a file-backed clip "
                      f"({about['type'] or 'no type'}); only a clip with a file is transcribed here")
    return pm, project, pin, item, about


def _held(item, uid):
    """The clip's transcription as Resolve answers it, or None when it has none. Refused when it
    could not be read, which is not the same as none."""
    fn = getattr(item, "GetTranscription", None)
    if not callable(fn):
        raise Refused("this build has no MediaPoolItem.GetTranscription")
    try:
        got = fn()
    except Exception as e:  # its message may quote the transcript
        raise Refused(f"GetTranscription failed ({type(e).__name__}); whether the clip has a "
                      "transcription is unknown") from None
    if got is None and api._safe_call(item, "GetUniqueId") != uid:
        raise Refused("the clip stopped answering, so whether it has a transcription is unknown")
    if got is not None and (not isinstance(got, dict) or
                            not isinstance(got.get("segments") or [], (list, tuple))):
        raise Refused("GetTranscription answered something that is not a transcription")
    return got if got and got.get("segments") else None


def _job(project):
    """The state of Resolve's transcription job, lower case. Refused when it cannot be read or a
    job is running: the transcription of a clip may be about to change."""
    job = resolve21.read_job(project, "transcription")
    if job["status"] is None:
        raise Refused(f"whether a transcription is running is unknown: {job['reason']}")
    state = resolve21._job_state(job["status"])
    if state not in IDLE:
        raise Refused(f"Resolve is transcribing ({job['status']['JobStatus']}); wait until "
                      "job_status shows it is over")
    return state


def transcribe(resolve, project_name, clip, speakers=None, overwrite=False, dry_run=False,
               project_id=None, expect_sha=None, check_cancel=None):
    """Start Resolve's transcription of one pool clip. speakers True or False turns speaker
    detection on or off for the call; None leaves it to the project's setting. A clip that has
    a transcription is refused without `overwrite`: the new one replaces it, corrections made
    by hand as well. A real run exports the project as a .drp first.

    `outcome` is read from Resolve after the call, whose own answer is `returned`: 'running'
    (the job reads active), 'present' (none is running and the clip's transcription is new),
    'unconfirmed' (the call said True and neither shows; exit 2) or 'not started' (exit 1)."""
    pm, project, pin, item, about = _open(resolve, project_name, project_id, clip)
    if not callable(getattr(item, "TranscribeAudio", None)):
        raise Refused("this build has no MediaPoolItem.TranscribeAudio")
    held = _held(item, about["unique_id"])
    if held and not overwrite:
        raise Refused(f"'{about['name']}' has a transcription, and a new one replaces it with any "
                      "correction made by hand; pass overwrite true, or export the one it has")
    _job(project)
    before = held and plan_sha(held)
    settings = {k: api._safe_call(project, "GetSetting", k) for k in SETTINGS}
    sha = plan_sha("clip_transcription", "transcribe", pin.unique_id, about, before, speakers,
                   overwrite, settings)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": "transcribe",
           "clip": about, "speaker_detection": speakers, "project_settings": settings,
           "replaces": bool(held), "outcome": None, "returned": None, "job": None,
           "policy_warnings": [f"'{about['name']}' has a transcription, which this replaces"]
           if held else [], "ui_restore_problems": [], "plan_sha": sha, "dry_run": dry_run,
           "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")
    if check_cancel:
        check_cancel()
    pin.check(pm)
    snapshot.project(pm, project)
    pin.check(pm)
    snap = api.UISnapshot(resolve, project)
    with snap:
        try:
            out["returned"] = (item.TranscribeAudio() if speakers is None
                               else item.TranscribeAudio(speakers))
        except Exception as e:
            out["returned"] = type(e).__name__
        out["outcome"] = "unconfirmed" if out["returned"] is True else "not started"
        for n in range(SETTLE_READS):
            if n:
                time.sleep(SETTLE_S)
            job = resolve21.read_job(project, "transcription")
            out["job"] = job["status"]
            if job["status"] is None:
                continue
            if resolve21._job_state(job["status"]) not in IDLE:
                out["outcome"] = "running"
                break
            try:
                now = _held(item, about["unique_id"])
            except Refused:
                continue
            if now and plan_sha(now) != before:
                out["outcome"] = "present"
                break
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = {"unconfirmed": 2, "not started": 1}.get(out["outcome"], 0)
    return out


def _clock(item):
    """(seconds, length, report): `seconds` turns a timecode of the clip into Fraction seconds
    from its first frame, `length` is the clip's in seconds. Refused where the clip's
    properties leave the count open. The messages quote the clip's properties and never a
    value out of the transcript."""
    props = item.GetClipProperty() or {}
    fps, start = deliver.exact_fps(props.get("FPS")), str(props.get("Start TC") or "")
    try:
        frames = int(props.get("Frames"))
    except (TypeError, ValueError):
        frames = 0
    if not fps or frames <= 0 or not start:
        raise Refused("the clip reads no frame rate, length or start timecode (FPS, Frames, "
                      "Start TC), so its timecodes cannot be turned into seconds")
    rate = Fraction(fps).limit_denominator(1001)
    drop = str(props.get("Drop frame"))
    can_drop = rate in captions.DROP_FRAME
    if can_drop and drop not in ("0", "1"):
        raise Refused(f"the clip runs at {float(rate):.3f} fps and its Drop frame property reads "
                      f"'{drop}', so its timecodes can be read two ways, 3.6 s an hour apart")
    drops = can_drop and drop == "1"

    def count(tc):
        tc = str(tc).strip()
        if ";" in tc and not drops:
            raise captions.CaptionError("a drop-frame timecode in a clip that is not drop frame")
        return captions.parse_timecode(tc[:-3] + ";" + tc[-2:] if drops else tc, rate)

    try:
        zero = count(start)
    except captions.CaptionError:
        raise Refused(f"the clip's Start TC '{start}' does not fit {float(rate):.3f} fps"
                      f"{' drop frame' if drops else ''}") from None
    return (lambda tc: count(tc) - zero), frames / rate, {
        "fps": float(rate), "start_timecode": start, "drop_frame": drops,
        "seconds": round(float(frames / rate), 3)}


def _shape(held, seconds, length, frame):
    """Resolve's transcription as a Whisper-shaped dict: times in seconds, pauses dropped,
    speakers numbered. Raises on anything out of order or outside the clip."""
    names, segments, last = {}, [], 0
    for s in held.get("segments"):
        a, b = seconds(s["start"]), seconds(s["end"])
        words = [(w["text"].strip(), seconds(w["start"]), seconds(w["end"]))
                 for w in s.get("words") or [] if w["text"].strip() not in ("", SILENCE)]
        if not last <= a <= b <= length + frame or any(
                not a - frame <= x <= y <= b + frame for _, x, y in words):
            raise Refused("a time in the transcription is outside the clip or out of order, so its "
                          "timecodes are not counted as this tool counts them")
        last = a
        # One text for the screen and the file, so nothing is kept that was not screened.
        text = " ".join(str(s.get("text") or "").replace(SILENCE, " ").split()) or \
            " ".join(w for w, _, _ in words)
        if not text:
            continue
        segments.append({"id": len(segments), "start": float(a), "end": float(b), "text": text,
                         "words": [{"word": w, "start": float(x), "end": float(y)}
                                   for w, x, y in words]})
        who = s.get("speaker")
        if isinstance(who, str) and who.strip():
            segments[-1]["speaker"] = names.setdefault(who.strip(), f"Speaker {len(names) + 1}")
    if not segments:
        raise Refused("the transcription holds no words")
    data = {"segments": segments}
    if re.fullmatch(r"[A-Za-z]{2,3}([-_][A-Za-z]{2,4})?", str(held.get("language") or "")):
        data["language"] = held["language"]
    return data


def _own_sound(item, name):
    """Refuse a clip whose transcription may come from another file than its own."""
    try:
        linked = json.loads(item.GetAudioMapping())["linked_audio"]
    except Exception:
        raise Refused("the clip's audio mapping could not be read, so which file's sound was "
                      "transcribed is unknown") from None
    if linked:
        raise Refused(f"'{name}' has sound linked from another file, which its transcription "
                      "may come from; the screen for singing listens to the clip's own file")


def export(resolve, project_name, clip, path, dry_run=False, project_id=None, expect_sha=None,
           check_cancel=None):
    """Screen the clip's transcription and write the screened copy to `path`, a new .json
    outside every git tree and iCloud, mode 0600. The dry run screens as well, so it shows the
    ranges and what is withheld. Returns ranges, kinds, speaker numbers and counts, never text.
    The file is read back through guard.load, which decides `written`."""
    pm, project, pin, item, about = _open(resolve, project_name, project_id, clip)
    path = os.path.expanduser(path)
    _new_files(path, (".json",), [path], "a transcript")
    if path.lower().endswith((".raw.json", ".kinds.json")):
        raise Refused("a .raw.json is an unscreened transcript and a .kinds.json a sidecar by "
                      "vertcut's naming; give the file another name")
    media = item.GetClipProperty("File Path")
    if not os.path.isfile(media):
        raise Refused(f"'{about['name']}' is offline, so its sound cannot be screened for singing")
    _own_sound(item, about["name"])
    _job(project)
    held = _held(item, about["unique_id"])
    if not held:
        raise Refused(f"'{about['name']}' has no transcription; run action transcribe first")
    seconds, length, clock = _clock(item)
    if check_cancel:
        check_cancel()
    try:
        data = _shape(held, seconds, length, 1 / Fraction(clock["fps"]))
        safe, report = guard.screen(data, media, float(length))
    except (Refused, guard.GuardError) as e:
        raise Refused(f"no transcript was written: {e}") from None
    except Exception as e:  # its message may quote the transcript
        raise Refused("no transcript was written: the transcription could not be read or "
                      f"screened ({type(e).__name__})") from None
    safe["transcribe"] = {"backend": "resolve", **clock}
    speakers = {}
    for r in report["ranges"]:
        if r["speaker"]:
            who = speakers.setdefault(r["speaker"], {"segments": 0, "seconds": 0.0})
            who["segments"] += r["segments"]
            who["seconds"] = round(who["seconds"] + r["end"] - r["start"], 3)
    sha = plan_sha("clip_transcription", "export", pin.unique_id, about, plan_sha(held), clock,
                   media, os.path.getsize(media), path)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": "export", "clip": about,
           "path": path, "written": False, "clock": clock, "language": data.get("language"),
           **report, "speakers": speakers, "ui_restore_problems": [], "plan_sha": sha,
           "dry_run": dry_run, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the clip's transcription is part of it); "
                      "run the dry run again")
    if check_cancel:
        check_cancel()
    pin.check(pm)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over a file
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(safe, f, ensure_ascii=False, indent=1)
            f.write("\n")
        back = guard.load(path)[0]
        out["written"] = (back["segments"], back["safety"]["counts"]) == \
            (safe["segments"], safe["safety"]["counts"])
    except (OSError, ValueError, KeyError) as e:
        out["error"] = f"the file could not be written or read back ({type(e).__name__})"
    finally:
        if not out["written"]:
            os.remove(path)  # this run's own: O_EXCL made it
    if not out["written"]:
        out.setdefault("error", "the file did not read back as the screened transcript")
        out["exit_status"] = 1
    return out
