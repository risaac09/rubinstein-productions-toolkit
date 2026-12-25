"""
rpresolve.render: queue a render job for a delivery destination, and read
it back, or delete one job by its id. Never starts rendering: that stays a
person's decision.

Resolve can set render settings but not read them (there is no
GetRenderSettings), so queueing overwrites the project's current Deliver
page settings; only the format and codec can be read and put back. The
job itself is read back from GetRenderJobList, which reports some of the
fields set here and not others; the ones it does not report are listed as
unverified, and the rendered file is checked instead (delivercheck).
"""

import os

from . import api

# queue_render's flat_pass values and the 21.2 stub's constants for them. 'on' read back as 2 on 21.2.2.
FLAT_PASS = {"off": "FLAT_PASS_OFF", "clip_settings": "FLAT_PASS_WITH_CLIP_SETTINGS",
             "on": "FLAT_PASS_ALWAYS_ON"}
# The 21.2 render settings no destination sets. The third works in Individual clips mode only,
# by the stub, and a destination job is a Single clip, so no option sets it.
OPTION_KEYS = ("FlatPass", "DisableSizingAndBlankingOutput", "RenderAtSourceResolution")


def options(resolve, flat_pass=None, disable_sizing=None):
    """The SetRenderSettings keys for queue_render's options, {} for none given. Raises
    ResolveAPIError when the build lacks the flat pass constants, or counts off as anything
    but 0, which is what renderguard puts back."""
    out = {}
    if flat_pass is not None:
        value = getattr(resolve, FLAT_PASS[flat_pass], None)
        if value is None or getattr(resolve, FLAT_PASS["off"], None) != 0:
            raise api.ResolveAPIError("this build has no resolve.FLAT_PASS_* constants as the "
                                      "21.2 stub lists them; nothing was queued")
        out["FlatPass"] = int(value)
    if disable_sizing is not None:
        out["DisableSizingAndBlankingOutput"] = disable_sizing
    return out


def option_problems(job, opts):
    """What a queued job reports differently from `opts`. A key it does not report is not a
    problem here; the queue lists it as unverified."""
    return [f"{k}: queued {job[k]!r}, expected {v!r}" for k, v in opts.items()
            if job.get(k) is not None and not _same(k, job[k], v)]


def option_warnings(opts):
    out = []
    if opts.get("FlatPass"):
        out.append("FlatPass is on for this job: by its name the grade is left out, for "
                   + ("the clips flagged for it" if opts["FlatPass"] == 1 else "every clip")
                   + ". The file name does not say so (put it in the slug), and deliver_check may "
                     "fail its log_flat row")
    if opts.get("DisableSizingAndBlankingOutput"):
        out.append("DisableSizingAndBlankingOutput is on for this job: by its name sizing "
                   "(zoom, pan, crops) and output blanking are left out, so a reframed picture is not the one on the "
                   "timeline")
    return out


def size_problem(project, dest, width, height):
    """Why width x height is not a size Resolve lists for the destination's format and codec
    (Project.GetRenderResolutions), or None. A list that cannot be read is a reason too."""
    _, codec, matched = pick_codec(dest["codec"], dest.get("codec_fallbacks"),
                                   project.GetRenderCodecs(dest["format"]) or {})
    where = f"{dest['format']}/{codec if matched else dest['codec']}"
    try:
        listed = {(int(r["Width"]), int(r["Height"]))
                  for r in project.GetRenderResolutions(dest["format"], codec)} if matched else ()
    except Exception:  # a build without the call answers None, which is not a list either
        listed = ()
    if not listed:
        return (f"the size {width}x{height} could not be checked: GetRenderResolutions gave no "
                f"sizes for {where}")
    if (width, height) not in listed:
        return (f"{width}x{height} is not among the {len(listed)} sizes Resolve lists for {where}. "
                "The list may leave out custom sizes; queue without check_size when this one is "
                "meant")
    return None


def pick_codec(preferred_name, fallback_names, codecs_dict):
    """Given GetRenderCodecs()'s {description: name} dict, find the best
    match for a desired codec NAME (the dict's values, not its keys; the
    value side is what SetCurrentRenderFormatAndCodec expects).

    Returns (description, name, matched) where matched is False if we fell
    back to "first available" rather than finding what was asked for.
    """
    if not codecs_dict:
        return (None, None, False)

    by_name = {name: desc for desc, name in codecs_dict.items()}

    if preferred_name in by_name:
        return (by_name[preferred_name], preferred_name, True)

    for fallback in fallback_names or []:
        if fallback in by_name:
            return (by_name[fallback], fallback, True)

    first_desc, first_name = next(iter(codecs_dict.items()))
    return (first_desc, first_name, False)


def queue_destination_job(project, dest, steps):
    """Queue one job for the current timeline from a delivery destination
    (rpresolve.deliver) and its SetRenderSettings steps (render_steps).
    Sets the format and codec, the render mode to Single clip (one file,
    under the name the steps set), then each step in order, and reads the
    mode back before AddRenderJob. When the mode does not read back as
    Single clip or a required step is refused, nothing is queued. Returns
    {job_id, error, warnings, codec, refused_required, refused_optional}.
    Prints nothing."""
    out = {"job_id": None, "error": None, "warnings": [], "codec": None,
           "refused_required": [], "refused_optional": []}
    codecs = project.GetRenderCodecs(dest["format"]) or {}
    desc, codec_name, matched = pick_codec(dest["codec"], dest.get("codec_fallbacks"), codecs)
    out["codec"] = {"requested": dest["codec"], "used": codec_name, "description": desc,
                    "matched": matched}
    if not codec_name:
        formats = sorted((ext, name) for name, ext in (project.GetRenderFormats() or {}).items())
        offered = ", ".join(f"{ext} ({name})" for ext, name in formats) or "none"
        out["error"] = (f"No codecs available for format '{dest['format']}'; Resolve offers "
                        f"{offered}. Nothing was queued.")
        return out
    if not matched:
        out["error"] = (f"codec '{dest['codec']}' (or a fallback: "
                        f"{', '.join(dest.get('codec_fallbacks') or []) or 'none'}) is not "
                        f"offered for '{dest['format']}'; Resolve offers "
                        f"{', '.join(sorted(codecs.values()))}. Nothing was queued.")
        return out
    codec_ok = project.SetCurrentRenderFormatAndCodec(dest["format"], codec_name)
    actual = project.GetCurrentRenderFormatAndCodec() or {}
    if not codec_ok or actual.get("codec") != codec_name or actual.get("format") != dest["format"]:
        out["error"] = (f"could not set the Deliver format/codec to {dest['format']}/"
                        f"{codec_name}; Resolve reports {actual}. Nothing was queued.")
        return out
    from .deliver import SINGLE_CLIP
    if not project.SetCurrentRenderMode(SINGLE_CLIP):
        out["error"] = ("Resolve refused the render mode Single clip "
                        f"(SetCurrentRenderMode({SINGLE_CLIP})). Nothing was queued.")
        return out
    for step in steps:
        if not project.SetRenderSettings(step["settings"]):
            keys = ", ".join(f"{k}={v!r}" for k, v in step["settings"].items())
            (out["refused_required"] if step["required"] else out["refused_optional"]).append(keys)
    for keys in out["refused_optional"]:
        out["warnings"].append(f"Resolve refused {keys}; the job is queued without it.")
    if out["refused_required"]:
        out["error"] = ("Resolve refused " + "; ".join(out["refused_required"]) +
                        ". Nothing was queued; the Deliver page keeps the settings that did "
                        "take.")
        return out
    mode = project.GetCurrentRenderMode()
    if mode != SINGLE_CLIP:
        out["error"] = (f"the render mode reads back as {mode!r} after Single clip "
                        f"({SINGLE_CLIP}) was set; a job in Individual clips mode writes files "
                        "under names nothing here checked. Nothing was queued.")
        return out
    out["job_id"] = project.AddRenderJob() or None
    # The job holds its own range; the page goes back to Entire Timeline for the next person.
    project.SetRenderSettings({"SelectAllFrames": True})
    if not out["job_id"]:
        out["error"] = f"AddRenderJob failed for {dest['name']}"
    return out


def queued_outputs(project):
    """The real paths every job in the render queue writes to."""
    out = set()
    for job in project.GetRenderJobList() or []:
        folder, name = job.get("TargetDir"), job.get("OutputFilename")
        if folder and name:
            out.add(os.path.realpath(os.path.join(str(folder), str(name))))
    return out


def unreported_jobs(project):
    """JobIds of queued jobs that do not report TargetDir and OutputFilename,
    which queued_outputs() cannot see: a clash with them goes unchecked."""
    return [job.get("JobId") for job in project.GetRenderJobList() or []
            if not (job.get("TargetDir") and job.get("OutputFilename"))]


def readback_report(job, exact, loose):
    """Compare a queued job with what was asked for. exact: fields whose
    mismatch fails the queue (paths, names, numbers). loose: fields where
    Resolve may word the same value differently (codec names), each wanting
    one of several spellings; a mismatch there is a warning. Returns
    (problems, warnings, unverified): unverified lists the fields the job
    does not report at all."""
    problems, warnings, unverified = [], [], []
    for key, value in exact.items():
        got = job.get(key)
        if got is None:
            unverified.append(key)
        elif not _same(key, got, value):
            problems.append(f"{key}: queued {got!r}, expected {value!r}")
    for key, values in loose.items():
        got = job.get(key)
        if got is None:
            unverified.append(key)
        elif str(got).casefold() not in {str(v).casefold() for v in values if v}:
            warnings.append(f"{key}: Resolve reports {got!r}, asked for {values[0]!r}; check "
                            "the Deliver page before rendering.")
    return problems, warnings, unverified


def list_jobs(project):
    """GetRenderJobList with each job's status merged in."""
    jobs = []
    for job in project.GetRenderJobList() or []:
        job = dict(job)
        jid = job.get("JobId")
        status = (project.GetRenderJobStatus(jid) or {}) if jid else {}
        job["JobStatus"] = status.get("JobStatus")
        job["CompletionPercentage"] = status.get("CompletionPercentage")
        job["Error"] = status.get("Error")
        jobs.append(job)
    return jobs


def _same(key, got, want):
    """Compare a queued job field with what was asked for, allowing for
    Resolve's own normalisation: folders by resolved path (a trailing slash
    or symlink is the same folder), numbers as numbers, and a frame rate
    within 0.01% whatever its wording ("23.976023", "29.97 DF"; how
    GetRenderJobList writes it is unverified)."""
    if key == "TargetDir":
        norm = lambda p: os.path.realpath(str(p).rstrip("/") or "/")
        return norm(got) == norm(want)
    if key == "FrameRate":
        from .deliver import fps_number
        a, b = fps_number(got), fps_number(want)
        return a is not None and b is not None and abs(a - b) <= 1e-4 * b
    try:
        return float(got) == float(want)
    except (TypeError, ValueError):
        return str(got) == str(want)


def _delete_render_job(project, job_id):
    """The one place a render job is deleted: the one job with this id."""
    return project.DeleteRenderJob(job_id)


def _queue(project):
    """The render queue as a list of dicts, each with a JobId. Raises Refused where it was not
    read: an empty list is an empty queue, any other answer is not."""
    from .workflows import Refused
    jobs = project.GetRenderJobList()
    if not isinstance(jobs, (list, tuple)) or any(
            not isinstance(j, dict) or not j.get("JobId") for j in jobs):
        raise Refused("the render queue could not be read (GetRenderJobList answered no list, or "
                      "a job with no JobId)")
    return [dict(j) for j in jobs]


def delete_job(resolve, project_name, job_id, dry_run=False, project_id=None, check_cancel=None,
               expect_sha=None):
    """Delete the one render job `job_id` (Project.DeleteRenderJob). The plan holds the job as
    Resolve lists it, its status and the rest of the queue. The project is exported as a .drp
    first; whether a .drp holds the render queue is not known, so `job` keeps the settings a
    person would need to queue it again. Refused: a render in progress or not readable, a queue
    that cannot be read, an id it does not hold. The queue read back decides: the job is off it,
    and every other is on it, in order and with the same settings."""
    from . import snapshot
    from .workflows import Refused, plan_sha
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)

    def not_rendering():
        if api._safe_call(project, "IsRenderingInProgress") is not False:
            raise Refused("a render is running in Resolve, or whether one is could not be read; "
                          "no job is deleted while one runs")

    not_rendering()
    jobs = _queue(project)
    hits = [j for j in jobs if j["JobId"] == job_id]
    if len(hits) != 1:
        raise Refused(f"the render queue has {len(hits) or 'no'} job(s) with the id '{job_id}' "
                      f"among its {len(jobs)}; render_queue_status lists them")
    status = (api._safe_call(project, "GetRenderJobStatus", job_id) or {}).get("JobStatus")
    sha = plan_sha("render_job_delete", pin.unique_id, job_id, status, jobs)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "job": {**hits[0],
                                                                       "JobStatus": status},
           "jobs_before": len(jobs), "jobs_after": None, "results": [], "leaks": [],
           "warnings": ["the queue does not say who made a job, so a person may have; the stub "
                        "speaks of the job alone, so a file it rendered should stay. The real run "
                        "exports the project as a .drp first; whether that holds the render queue "
                        "is not known, so take the deletion as final and keep `job`"],
           "ui_restore_problems": [], "plan_sha": sha, "dry_run": dry_run, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run (the job or the queue differs); run the "
                      "dry run again")
    snapshot.project(pm, project)
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        not_rendering()
        if _queue(project) != jobs:
            raise Refused("the render queue changed since the plan, so nothing was deleted; run "
                          "the dry run again")
        try:
            said = _delete_render_job(project, job_id)
        except Exception as e:
            said = f"{type(e).__name__}: {e}"
        try:
            after = _queue(project)
        except Exception:
            after = None
    out["ui_restore_problems"] = snap.problems

    def settings(job):  # the display name may be a running number
        return {k: v for k, v in job.items() if k != "RenderJobName"}

    gone = after is not None and all(j["JobId"] != job_id for j in after)
    if after is not None:
        out["jobs_after"] = len(after)
        kept = [settings(j) for j in after if j["JobId"] != job_id]
        want = [settings(j) for j in jobs if j["JobId"] != job_id]
        if kept != want:
            out["leaks"] = [j["JobId"] for j in want if j not in kept] or ["the queue's order"]
    out["results"] = [{"name": job_id, "ok": gone, "detail": {
        "listed": None if after is None else not gone, "returned": said}}]
    out["exit_status"] = 0 if gone and not out["leaks"] and not snap.problems else 1
    return out
