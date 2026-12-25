"""
rpresolve.resolve21: guarded Resolve 21.1/21.2.1 write workflows:
- smart_reframe: TimelineItem.SmartReframe() with async status polling
- normalize_audio: Timeline.NormalizeAudioLevel() with AnalyzeAudioLevels read-back
- quick_export_review: Project.RenderWithQuickExport() gated strictly to personal [auto] drafts
- create_project: ProjectManager.CreateProject() gated strictly to personal mode + explicit switch confirmation
- settings_set: Project.SetSettings() and Timeline.SetSettings(), several settings in one call, each
  read back. By Blackmagic's README the settings are applied one by one, useCustomSettings first, and a
  False answer keeps what was applied before it. Timeline.SetSettings did so on 21.2.2 on
  2026-12-25: beside a bad value the good one was kept. Project.SetSettings is not run live. Writes
  of one key stay with api.set_setting_checked, and colour management with set_color_management.
- motion_deblur: MediaPoolItem.RemoveMotionBlur() on one pool clip, which renders a new file and
  adds a new pool clip. Not run live. The stub names no output folder, so the new clip is found by
  reading the pool before and after, and its file by that clip's File Path.
- extras_package: Resolve.InstallExtrasPackage() and UninstallExtrasPackage(), one package of the
  Extras Download Manager. By the stub both only queue. The packages are the application's and no
  project's. GetExtrasPackages ran on 21.2.2 on 2026-12-25; the two writes are not run live.
"""

import contextlib
import math
import os
import re
import time

from . import api, colormgmt as cm, paths as rppaths, settingsguard, snapshot, workflows
from .relink import nfc
from .retag import _pick

# Resolve lists online destinations alongside the local Quick Export presets.
LOCAL_REVIEW_PRESETS = ("H.264 Master", "H.265 Master", "ProRes 422 HQ")
_REFRAMED_SHAS = set()  # replay guard like stabilize


def _check_timeline_policy(tl_name):
    if not tl_name.endswith(workflows.AUTO):
        return [f"timeline '{tl_name}' does not end '{workflows.AUTO}'; a snapshot will be taken before writing"]
    return []


def _snapshot_if_needed(project, tl, tl_name):
    if not tl_name.endswith(workflows.AUTO):
        snapshot.timeline(project, tl)


def _select_items(tl, track_type, track, items=None, max_items=None):
    raw = tl.GetItemListInTrack(track_type, track) or []
    if not raw:
        raise workflows.Refused(f"{track_type} track {track} of '{tl.GetName()}' has no items")
    if items is not None:
        if len(set(items)) != len(items):
            raise workflows.Refused("items lists an index more than once")
        bad = [i for i in items if i < 1 or i > len(raw)]
        if bad:
            raise workflows.Refused(f"item index out of range on {track_type} track {track}: {bad} (1..{len(raw)})")
        chosen = [(i, raw[i - 1]) for i in items]
    else:
        chosen = list(enumerate(raw, 1))
    if max_items is not None:
        chosen = chosen[:max_items]
    return chosen


def _job_state(status):
    if not isinstance(status, dict):
        return ""
    state = str(status.get("JobStatus") or status.get("status") or "").strip().lower()
    # Resolve Studio 21.2.1 returns "Render Complete" without a percentage.
    return state[7:] if state.startswith("render ") else state


# The calls that report a job Resolve runs on after the scripting call returned, by the kind
# the job_status tool names. By the 21.2 stub each answers a dict with a JobStatus.
JOB_CALLS = {"transcription": "GetTranscribeAudioStatus",
             "scene_cuts": "GetDetectSceneCutsStatus",
             "smart_reframe": "GetSmartReframeStatus",
             "subtitles": "GetCreateSubtitlesFromAudioStatus",
             "slate": "GetAnalyzeForSlateStatus",
             "quick_export": "GetRenderWithQuickExportStatus"}


def read_job(project, kind):
    """{kind, call, status, reason}: `status` is the call's answer as it came, or None with
    the `reason` when the build lacks the call, it raised, or its answer names no JobStatus.
    None is never 'Inactive': a job may be running."""
    name = JOB_CALLS[kind]
    row = {"kind": kind, "call": name, "status": None, "reason": None}
    fn = getattr(project, name, None)
    if not callable(fn):
        row["reason"] = f"this build has no Project.{name}"
        return row
    try:
        got = fn()
    except Exception as e:
        row["reason"] = f"{name} failed ({type(e).__name__}: {e})"
        return row
    if isinstance(got, dict) and isinstance(got.get("JobStatus"), str) and got["JobStatus"].strip():
        row["status"] = dict(got)
    else:
        row["reason"] = (f"{name} answered " + ("nothing" if got is None else
                         f"a {type(got).__name__}") + " with no JobStatus")
    return row


def _poll_status(project, getter_name, check_cancel=None, timeout_s=300.0, poll_s=0.1, ends=()):
    """Poll an async Resolve 21.1+ status getter if present, else return None. ends are further
    states, in lower case, that end the wait."""
    fn = getattr(project, getter_name, None)
    if not callable(fn):
        return None
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        if check_cancel:
            check_cancel()
        st = api._safe_call(project, getter_name)
        if not isinstance(st, dict):
            return last
        last = st
        state = _job_state(st)
        pct = st.get("CompletionPercentage")
        if state in ("complete", "completed", "done", "failed", "cancelled", "canceled", "idle", "",
                     *ends) or pct == 100:
            return st
        time.sleep(poll_s)
    return last


def _settle_timeline(project, tl, attempts=4, pause_s=0.5, check_cancel=None):
    """Verify Resolve accepts SetCurrentTimeline after an async UI job (e.g. SmartReframe)."""
    for attempt in range(attempts):
        if check_cancel:
            check_cancel()
        if project.SetCurrentTimeline(tl):
            return True
        if attempt + 1 < attempts:
            time.sleep(pause_s)
    return False


def smart_reframe(resolve, project_name, timeline_name, track=1, items=None, max_items=None,
                  dry_run=True, project_id=None, expect_sha=None, check_cancel=None):
    """Run Resolve 21.1+ TimelineItem.SmartReframe() on video items of a timeline."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline_name)
    tl_name = tl.GetName()
    chosen = _select_items(tl, "video", track, items=items, max_items=max_items)
    rows = [{"index": idx, "name": it.GetName(),
             "start": int(it.GetStart()), "duration": int(it.GetDuration()),
             "source_start": api._safe_call(it, "GetSourceStartFrame")}
            for idx, it in chosen]
    policy_warnings = _check_timeline_policy(tl_name)
    sha = workflows.plan_sha("smart_reframe", pin.unique_id, tl.GetUniqueId(), track, rows)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl.GetUniqueId(), "track": track},
           "targets": rows, "plan_sha": sha, "dry_run": dry_run,
           "policy_warnings": policy_warnings, "results": [], "failed_items": [],
           "problems": [], "ui_restore_problems": [], "exit_status": 0}
    if dry_run:
        out["summary"] = (f"DRY RUN: would run SmartReframe on {len(rows)} item(s) of "
                          f"'{tl_name}' V{track} (plan_sha {sha})")
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run; run the dry run again")
    if sha in _REFRAMED_SHAS:
        raise workflows.Refused("this smart_reframe plan already ran; run a fresh dry run first")
    _snapshot_if_needed(project, tl, tl_name)
    snap = api.UISnapshot(resolve, project)
    with snap:
        pin.check(pm)
        api._safe_call(resolve, "OpenPage", "edit")
        if not project.SetCurrentTimeline(tl):
            raise api.WriteNotApplied(f"could not make '{tl_name}' current for SmartReframe")
        for (idx, it), row in zip(chosen, rows):
            if check_cancel:
                check_cancel()
            pin.check(pm)
            t0 = time.monotonic()
            ok = bool(api._safe_call(it, "SmartReframe"))
            st = _poll_status(project, "GetSmartReframeStatus", check_cancel=check_cancel) if ok else None
            elapsed = round(time.monotonic() - t0, 3)
            res = {"index": idx, "name": row["name"], "ok": ok, "elapsed_s": elapsed, "status": st}
            if not ok:
                out["failed_items"].append(idx)
                out["problems"].append(f"item {idx} ({row['name']}): SmartReframe returned False")
            out["results"].append(res)
        if any(r["ok"] for r in out["results"]):
            if not _settle_timeline(project, tl, check_cancel=check_cancel):
                out["problems"].append(
                    f"Resolve did not release timeline focus on '{tl_name}' after SmartReframe")
    _REFRAMED_SHAS.add(sha)
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if out["problems"] else 0
    ok_n = sum(1 for r in out["results"] if r["ok"])
    tail = (f"; failed items {out['failed_items']} (pass to reframe_apply or vertical_apply for fallback)"
            if out["failed_items"] else "")
    out["summary"] = f"SmartReframe ran on {ok_n} of {len(rows)} item(s) of '{tl_name}' V{track}{tail}"
    return out


def smart_reframe_fallback(resolve, project_name, timeline_name, smart_result, plan,
                           track=1, allow_bars=False, dry_run=True, project_id=None,
                           expect_sha=None, check_cancel=None):
    """Apply reframe_apply only to items where smart_reframe returned False."""
    failed = list((smart_result or {}).get("failed_items") or [])
    if not failed:
        return {"skipped": True, "failed_items": [], "dry_run": dry_run, "exit_status": 0,
                "summary": "SmartReframe had no failed items; fallback reframe_apply not needed"}
    return workflows.reframe_apply(
        resolve, project_name, timeline_name, plan, track=track, items=failed,
        allow_bars=allow_bars, dry_run=dry_run, project_id=project_id,
        check_cancel=check_cancel, expect_sha=expect_sha,
    )


PEAK_NORMALIZE_MODES = ("Sample Peak Program", "True Peak")
LOUDNESS_TOLERANCE_SINGLE_LU = 3.0
LOUDNESS_TOLERANCE_RELATIVE_LU = 8.0


def _finite_metric(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def normalize_audio(resolve, project_name, timeline_name, track=1, items=None,
                    normalization_mode="ITU-R BS.1770-4", target_level=-14.0,
                    set_level_mode="relative", true_peak=-1.5,
                    dry_run=True, project_id=None, expect_sha=None, check_cancel=None):
    """Run Resolve 21.1+ Timeline.NormalizeAudioLevel() on audio items of a track.

    Resolve's NormalizeAudioLevel applies clip gain only and does not accept a brickwall
    true-peak limiter option; `true_peak` (when not None) is therefore NOT sent in
    NormalizeAudioOptions, and is enforced as a read-back ceiling check against
    AnalyzeAudioLevels()["TruePeak"]."""
    if not _finite_metric(target_level):
        raise workflows.Refused(f"target_level must be a finite number, got {target_level!r}")
    true_peak_ceiling = None
    if true_peak is not None:
        if not _finite_metric(true_peak) or not (-24.0 <= float(true_peak) <= 0.0):
            raise workflows.Refused(f"true_peak must be a finite number in -24..0 dBTP, got {true_peak!r}")
        true_peak_ceiling = float(true_peak)
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    _, tl = api.find_timeline(project, timeline_name)
    tl_name = tl.GetName()
    chosen = _select_items(tl, "audio", track, items=items)
    modes = api._safe_call(tl, "GetNormalizeAudioModes")
    if isinstance(modes, list) and modes and normalization_mode not in modes:
        raise workflows.Refused(f"normalization_mode {normalization_mode!r} not in {modes}")
    rows = [{"index": idx, "name": it.GetName(),
             "start": int(it.GetStart()), "duration": int(it.GetDuration())}
            for idx, it in chosen]
    policy_warnings = _check_timeline_policy(tl_name)
    is_peak_mode = normalization_mode in PEAK_NORMALIZE_MODES
    level_key = "targetLevel" if is_peak_mode else "targetLoudness"
    # Keep opts strictly aligned with the keys actually passed to Resolve's NormalizeAudioLevel.
    opts = {"normalizationMode": normalization_mode, level_key: float(target_level),
            "setLevelMode": set_level_mode}
    sha = workflows.plan_sha("normalize_audio", pin.unique_id, tl.GetUniqueId(), track, rows, opts,
                             true_peak_ceiling)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl_name, "unique_id": tl.GetUniqueId(), "track": track},
           "options": opts, "true_peak_ceiling_dbtp": true_peak_ceiling,
           "targets": rows, "plan_sha": sha, "dry_run": dry_run,
           "policy_warnings": policy_warnings, "results": [], "problems": [],
           "ui_restore_problems": [], "exit_status": 0}
    if dry_run:
        tp_note = f", verify TruePeak <= {true_peak_ceiling:g} dBTP" if true_peak_ceiling is not None else ""
        out["summary"] = (f"DRY RUN: would normalize {len(rows)} audio item(s) on '{tl_name}' A{track} "
                          f"to {target_level:g} ({normalization_mode}, {set_level_mode}{tp_note}; plan_sha {sha})")
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run; run the dry run again")
    _snapshot_if_needed(project, tl, tl_name)
    snap = api.UISnapshot(resolve, project)
    with snap:
        pin.check(pm)
        if check_cancel:
            check_cancel()
        if not project.SetCurrentTimeline(tl):
            raise api.WriteNotApplied(f"could not make '{tl_name}' current for NormalizeAudioLevel")
        resolve_mode = getattr(resolve, "NORMALIZE_AUDIO_SET_LEVEL_INDEPENDENT"
                               if set_level_mode == "independent" else "NORMALIZE_AUDIO_SET_LEVEL_RELATIVE",
                               set_level_mode)
        # DaVinciResolveScript.pyi NormalizeAudioOptions: targetLevel is dBFS (peak modes);
        # targetLoudness is LKFS (loudness modes). Sending targetLevel to a loudness mode
        # causes Resolve 21.2 to normalize peak to that number (dropping a mix by ~13 dB).
        api_opts = {"normalizationMode": normalization_mode, level_key: float(target_level),
                    "setLevelMode": resolve_mode}
        ok = bool(api._safe_call(tl, "NormalizeAudioLevel", [it for _, it in chosen], api_opts))
        if not ok:
            out["problems"].append(f"NormalizeAudioLevel returned False on '{tl_name}' A{track}")
        tol = (LOUDNESS_TOLERANCE_SINGLE_LU
               if set_level_mode == "independent" or len(chosen) == 1
               else LOUDNESS_TOLERANCE_RELATIVE_LU)
        for (idx, it), row in zip(chosen, rows):
            levels = api._safe_call(it, "AnalyzeAudioLevels", normalization_mode) if ok else None
            if ok and isinstance(levels, dict):
                if not is_peak_mode:
                    integ = levels.get("Integrated")
                    if _finite_metric(integ):
                        if integ < float(target_level) - tol:
                            out["problems"].append(
                                f"item {idx} ({row['name']}): Integrated {integ:.1f} LUFS is more than "
                                f"{tol:g} LU below target {target_level:g} LUFS after normalize"
                            )
                        elif integ > float(target_level) + tol:
                            out["problems"].append(
                                f"item {idx} ({row['name']}): Integrated {integ:.1f} LUFS is more than "
                                f"{tol:g} LU above target {target_level:g} LUFS after normalize"
                            )
                tp = levels.get("TruePeak") if "TruePeak" in levels else levels.get("True Peak")
                if true_peak_ceiling is not None and _finite_metric(tp) and tp > true_peak_ceiling + 1e-6:
                    out["problems"].append(
                        f"item {idx} ({row['name']}): TruePeak {tp:.1f} dBTP exceeds ceiling "
                        f"{true_peak_ceiling:g} dBTP after normalize"
                    )
            out["results"].append({"index": idx, "name": row["name"], "ok": ok, "levels": levels})
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if out["problems"] else 0
    out["summary"] = (f"normalized {len(rows)} audio item(s) on '{tl_name}' A{track} to "
                      f"{target_level:g} ({normalization_mode})" if not out["problems"]
                      else f"FAILED normalizing '{tl_name}' A{track}: {out['problems'][0]}")
    return out


def quick_export_review(resolve, project_name, timeline_name, target_dir, custom_name,
                        preset="H.264 Master", personal_mode=False,
                        dry_run=True, project_id=None, expect_sha=None, check_cancel=None):
    """Render a personal/review [auto] timeline via Resolve 21.1+ Project.RenderWithQuickExport().
    Strictly refused unless personal_mode is True, timeline ends with ' [auto]', target_dir is
    outside git/iCloud, and output file does not already exist."""
    if not personal_mode:
        raise workflows.Refused("quick_export_review is restricted to personal_mode=True; "
                                "for client deliveries use queue_render and start renders in Resolve")
    if preset not in LOCAL_REVIEW_PRESETS:
        raise workflows.Refused("choose a local review preset: " + ", ".join(LOCAL_REVIEW_PRESETS))
    if not timeline_name.endswith(workflows.AUTO):
        raise workflows.Refused(f"quick_export_review only renders '{workflows.AUTO}' timelines "
                                f"(got '{timeline_name}')")
    if not os.path.isabs(target_dir):
        raise workflows.Refused("target_dir must be an absolute path")
    if not custom_name.strip() or custom_name in (".", "..") or os.path.basename(custom_name) != custom_name:
        raise workflows.Refused("custom_name must be a filename stem inside target_dir")
    problem = rppaths.out_problem(os.path.join(target_dir, custom_name), any_git_tree=True)
    if problem:
        raise workflows.Refused(problem)
    if not os.path.isdir(target_dir):
        raise workflows.Refused(f"target_dir {target_dir} does not exist")
    candidates = [os.path.join(target_dir, custom_name + ext) for ext in (".mp4", ".mov", "")]
    for cand in candidates:
        if os.path.lexists(cand):
            raise workflows.Refused(f"output file already exists: {cand}; nothing is overwritten")
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    if api._safe_call(project, "IsRenderingInProgress"):
        raise workflows.Refused("a render is already running in Resolve")
    _, tl = api.find_timeline(project, timeline_name)
    presets = api._safe_call(project, "GetQuickExportRenderPresets")
    if not isinstance(presets, list) or preset not in presets:
        raise workflows.Refused(f"Resolve did not list the local review preset {preset!r}")
    info = {"TargetDir": target_dir, "CustomName": custom_name}
    sha = workflows.plan_sha("quick_export_review", pin.unique_id, tl.GetUniqueId(), preset, info)
    out = {"project": {"name": pin.name, "id": pin.unique_id},
           "timeline": {"name": tl.GetName(), "unique_id": tl.GetUniqueId()},
           "preset": preset, "settings": info, "personal_mode": True,
           "plan_sha": sha, "dry_run": dry_run, "status": None, "problems": [],
           "ui_restore_problems": [], "exit_status": 0}
    if dry_run:
        out["summary"] = (f"DRY RUN: would Quick Export '{tl.GetName()}' with preset '{preset}' "
                          f"into {target_dir}/{custom_name} (personal_mode; plan_sha {sha})")
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run; run the dry run again")
    snap = api.UISnapshot(resolve, project)
    with snap:
        pin.check(pm)
        if check_cancel:
            check_cancel()
        if not project.SetCurrentTimeline(tl):
            raise api.WriteNotApplied(f"could not make '{tl.GetName()}' current for Quick Export")
        res = api._safe_call(project, "RenderWithQuickExport", preset, info)
        if not res:
            out["problems"].append(f"RenderWithQuickExport('{preset}') returned {res!r}")
        else:
            st = _poll_status(project, "GetRenderWithQuickExportStatus", check_cancel=check_cancel)
            out["status"] = st or res
            if _job_state(out["status"]) not in ("complete", "completed", "done"):
                out["problems"].append(f"Quick Export did not confirm completion: {out['status']}")
            else:
                files = [p for p in candidates if os.path.isfile(p) and os.path.getsize(p) > 0]
                if len(files) != 1:
                    out["problems"].append("Quick Export did not produce one nonempty review file")
                else:
                    out["output_path"] = files[0]
    out["ui_restore_problems"] = snap.problems
    out["exit_status"] = 1 if out["problems"] else 0
    out["summary"] = (f"Quick Export complete for '{tl.GetName()}' ({preset}) in {target_dir}"
                      if not out["problems"] else f"Quick Export FAILED: {out['problems'][0]}")
    return out


def create_project(resolve, project_name, confirm_switch_from=None, color_preset="managed-dwg",
                   settings_preset=None, fps=None, personal_mode=False,
                   dry_run=True, expect_sha=None, check_cancel=None):
    """Create a fresh Resolve project in personal_mode and configure colour management / preset.
    Refuses without personal_mode=True, if the project name already exists, or if another project
    is open without confirm_switch_from matching its exact name."""
    if not personal_mode:
        raise workflows.Refused("create_project is restricted to personal_mode=True; "
                                "create client projects by hand in Resolve")
    if color_preset and color_preset not in cm.PRESETS:
        raise workflows.Refused(f"unknown color_preset {color_preset!r}; choose from {sorted(cm.PRESETS)}")
    pm = resolve.GetProjectManager()
    if not pm:
        raise api.ResolveAPIError("GetProjectManager returned None")
    current = api._safe_call(pm, "GetCurrentProject")
    cur_name = api._safe_call(current, "GetName") if current else None
    if cur_name and confirm_switch_from != cur_name:
        raise workflows.Refused(f"project '{cur_name}' is open; pass confirm_switch_from='{cur_name}' "
                                "to confirm switching away to a new personal project")
    existing = api._safe_call(pm, "GetProjectListInCurrentFolder") or []
    if project_name in existing:
        raise workflows.Refused(f"project '{project_name}' already exists; nothing is overwritten")
    keys = list(cm.PRESETS[color_preset]) if color_preset else []
    if fps is not None:
        keys.append(("timelineFrameRate", str(fps)))
    sha = workflows.plan_sha("create_project", project_name, cur_name, color_preset, settings_preset, str(fps))
    out = {"project": {"name": project_name, "id": None}, "switched_from": cur_name,
           "color_preset": color_preset, "settings_preset": settings_preset, "fps": fps,
           "personal_mode": True, "plan_sha": sha, "dry_run": dry_run,
           "settings_applied": [], "problems": [], "exit_status": 0}
    if dry_run:
        out["summary"] = (f"DRY RUN: would create personal project '{project_name}' "
                          f"(switching from '{cur_name or 'none'}'), color_preset={color_preset}, "
                          f"settings_preset={settings_preset}, fps={fps} (plan_sha {sha})")
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run; run the dry run again")
    if check_cancel:
        check_cancel()
    created = pm.CreateProject(project_name)
    if not created or api._safe_call(created, "GetName") != project_name:
        raise api.WriteNotApplied(f"CreateProject('{project_name}') failed")
    out["project"]["id"] = api._safe_call(created, "GetUniqueId")
    if settings_preset:
        if not api._safe_call(created, "SetProjectSettingsPreset", settings_preset):
            out["problems"].append(f"SetProjectSettingsPreset('{settings_preset}') returned False")
    for k, v in keys:
        ok = bool(created.SetSetting(k, v))
        got = str(created.GetSetting(k) or "")
        matches = got == v
        if k == "timelineFrameRate" and not matches:
            try:
                matches = float(got) == float(v)
            except ValueError:
                matches = False
        out["settings_applied"].append({"key": k, "wanted": v, "got": got, "ok": ok and matches})
        if not (ok and matches):
            out["problems"].append(f"setting {k}: wanted '{v}', read back '{got}'")
    if color_preset:
        out["problems"].extend(cm.final_drift(created, cm.PRESETS[color_preset]))
    out["exit_status"] = 1 if out["problems"] else 0
    out["summary"] = (f"created personal project '{project_name}' with {len(out['settings_applied'])} setting(s)"
                      if not out["problems"] else f"created '{project_name}' with problems: {out['problems'][0]}")
    return out


# settings_set's refusals: settings that change how a grade already made renders, among them the
# number of node stack layers a grade can use.
COLOUR_SETTING = re.compile(
    r"^(color(?!Gallery|Version|Keyframe)|aces|rcm|hdr|inputDRT|outputDRT|useInverseDRT|"
    r"useCATransform|useColorSpace|use203|isAutoColor|separateColor|timelineWorkingLuminance|"
    r"graphicsWhiteLevel|imageResizingGamma|disableFusionToneMapping|lut|3dLut|nodeStackLayers|"
    r"limitBroadcastSafe)",
    re.IGNORECASE)
# The 21.2 stub's TimelineSettings less useCustomSettings and the colour settings. A timeline that
# follows its project reads as the project, whose keys do not say which a timeline has.
TIMELINE_KEYS = (
    "timelineResolutionWidth", "timelineResolutionHeight", "timelinePixelAspectRatio",
    "timelineInputResMismatchBehavior", "timelineFrameRate", "timelineDropFrameTimecode",
    "timelineInterlaceProcessing", "timelineOutputResMatchTimelineRes",
    "timelineOutputResolutionWidth", "timelineOutputResolutionHeight",
    "timelineOutputPixelAspectRatio", "timelineOutputResMismatchBehavior", "superScale",
    "videoMonitorFormat", "videoMonitorUse444SDI", "videoMonitorUseLevelA",
    "videoMonitorUseStereoSDI", "videoMonitorSDIConfiguration", "videoDataLevels",
    "videoDataLevelsRetainSubblockAndSuperWhiteData", "videoMonitorBitDepth",
    "videoMonitorScaling", "videoMonitorUseHDROverHDMI",
    "videoMonitorUseMatrixOverrideFor422SDI", "videoMonitorMatrixOverrideFor422SDI")
CUSTOM, RATE, DROP = settingsguard.FLAG, "timelineFrameRate", "timelineDropFrameTimecode"


def _custom(tl, settings=None):
    """'1' when the timeline has settings of its own, '0' when it follows the project's, None
    when that was not read. GetSettings gives the project's in the second case."""
    flag = (settings or {}).get(CUSTOM)
    flag = str(api._safe_call(tl, "GetSetting", CUSTOM) if flag is None else flag)
    return flag if flag in ("0", "1") else None


def _setting(key, value):
    """The value to send: text, as README.md has every setting but superScale (a number)."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise workflows.Refused(f"{key}: a setting is text or a number, such as '1' for on (got "
                                f"{value!r})")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if key == "superScale":
        if not re.fullmatch(r"[0-9]", str(value)):
            raise workflows.Refused("superScale: 0 (auto), 1 (none), 2, 3 or 4")
        return int(value)
    return str(value)


def _reads(key, want, got, asked):
    """Whether the settings `got` hold `want` for `key`. A frame rate is set as '29.97 DF' and
    reads as a number, with the drop frame in a setting of its own."""
    if got.get(key) is None:
        return False
    if key != RATE:
        return settingsguard._same(str(got[key]), str(want))
    rate, drop = (re.sub(r"\s*DF$", "", str(want), flags=re.IGNORECASE),
                  str(want).upper().endswith("DF"))
    same = settingsguard._same(re.sub(r"\s*DF$", "", str(got[key]), flags=re.IGNORECASE), rate)
    if DROP in asked or not (drop or rate.startswith(("29.97", "59.94"))):
        return same
    return same and drop == (str(got.get(DROP)) == "1" or str(got[key]).upper().endswith("DF"))


def settings_set(resolve, project_name, scope, settings, timeline=None, dry_run=False,
                 project_id=None, check_cancel=None, expect_sha=None):
    """Set several settings of the open project (`scope` project) or of `timeline` (`scope`
    timeline) in one SetSettings call, and read every one back through GetSettings. The keys
    Resolve took are `taken` and the others `not_taken`: a partial write is kept by Resolve and
    is not undone here. A setting nobody asked for that changed is in `also_changed`, apart from
    those that follow an asked one (the output size while it matches the timeline's, the playback
    frame rate); other timelines, and for a timeline the project, that changed are leaks.
    exit_status: 1 when a key was not taken, a colour setting changed or something leaked, 2 when
    only other settings changed.

    Refused: a colour setting (COLOUR_SETTING), a key GetSettings does not list, a setting of a
    timeline that follows the project's settings unless useCustomSettings '1' is given with it,
    other keys beside useCustomSettings '0', and that '0' itself when the timeline's colour
    settings are not the project's or the project lists no value to compare one with."""
    if scope not in ("project", "timeline"):
        raise workflows.Refused("scope must be project or timeline")
    if (scope == "timeline") != bool(timeline):
        raise workflows.Refused(f"scope {scope} takes " +
                                ("no timeline" if timeline else "the timeline's name or id"))
    if not settings:
        raise workflows.Refused("settings is empty: name at least one setting and its value")
    colour = sorted(k for k in settings if COLOUR_SETTING.match(k))
    if colour:
        raise workflows.Refused(
            f"{', '.join(colour)}: a colour setting changes how every grade made under it renders, "
            "so it is not set here. set_color_management sets a project's colour management, with "
            "a warning when the project holds work; the rest is a screen step")
    asked = {k: _setting(k, v) for k, v in settings.items()}
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    tl = api.find_timeline(project, timeline)[1] if timeline else None
    where = f"'{tl.GetName()}'" if tl else f"the project '{pin.name}'"
    now, _, why = settingsguard.snapshot(tl or project)
    if now is None:
        raise workflows.Refused(f"the settings of {where} could not be read ({why})")
    custom, expected, warnings, moves = None, set(asked), [], []
    if tl:
        custom = _custom(tl, now)
        if custom is None:
            raise workflows.Refused(f"whether {where} has settings of its own could not be read "
                                    f"({CUSTOM})")
        now[CUSTOM] = custom
        goes = asked.get(CUSTOM, custom)
        if goes not in ("0", "1"):
            raise workflows.Refused(f"{CUSTOM} is '0' or '1'")
        if goes == "0" and set(asked) != {CUSTOM}:
            raise workflows.Refused(
                f"{where} would follow the project's settings, and a timeline's settings can only "
                f"be changed while {CUSTOM} is '1': give it with them, or {CUSTOM} '0' alone")
        if goes == "0" and custom == "1":
            theirs, _, why = settingsguard.snapshot(project)
            if theirs is None:
                raise workflows.Refused(f"the project's settings could not be read ({why})")
            alone = sorted(k for k in now if COLOUR_SETTING.match(k) and k not in theirs)
            if alone:
                raise workflows.Refused(
                    f"{', '.join(alone)} of {where}: the project's settings do not list these, so "
                    "whether following the project would change how its grades render cannot be "
                    "told; do it on screen")
            moves = settingsguard.compare(now, theirs, (CUSTOM,))["changed"]
            bad = [r["key"] for r in moves if COLOUR_SETTING.match(r["key"])]
            if bad:
                raise workflows.Refused(
                    f"{', '.join(bad)} of {where} are not the project's, so following the "
                    "project would change how its grades render; do it on screen")
            expected |= {r["key"] for r in moves}
            warnings += [f"{r['key']} of {where} goes from '{r['before']}' to the project's "
                         f"'{r['after']}'" for r in moves]
    unknown = sorted(k for k in asked if k not in now or
                     custom == "0" and k != CUSTOM and k not in TIMELINE_KEYS)
    if unknown:
        raise workflows.Refused(f"{where} has no setting {', '.join(unknown)} (GetSettings lists "
                                "what it has)")
    if RATE in asked:
        expected |= {"timelinePlaybackFrameRate", DROP}
    plan = [{"key": k, "now": now[k], "wanted": v,
             "action": "keep" if _reads(k, v, now, asked) else "set"} for k, v in asked.items()]
    todo = {r["key"]: r["wanted"] for r in plan if r["action"] == "set"}
    others = [t for t in (project.GetTimelineByIndex(i)
                          for i in range(1, int(project.GetTimelineCount() or 0) + 1))
              if not tl or t.GetUniqueId() != tl.GetUniqueId()]
    if tl:
        policy = snapshot.not_auto(tl.GetName(), "the settings") if todo else []
    else:
        follow = sum(_custom(t) != "1" for t in others)
        policy = [f"{follow} timeline(s) of '{pin.name}' do not read as having settings of their "
                  "own and change with the project's"] if follow and todo else []
    sha = workflows.plan_sha("settings_set", pin.unique_id, scope, tl and tl.GetUniqueId(), plan,
                             moves, policy)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "scope": scope,
           "timeline": tl and {"name": tl.GetName(), "unique_id": tl.GetUniqueId()},
           "plan": plan, "would_change": list(todo), "taken": [], "not_taken": [],
           "also_changed": [], "results": [], "leaks": [], "returned": None,
           "warnings": warnings, "plan_sha": sha, "dry_run": dry_run,
           "ui_restore_problems": [], "exit_status": 0, "policy_warnings": policy}
    if dry_run or not todo:
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run (a setting, a value or "
                                "what changes with it differs); run the dry run again and "
                                "review it")
    if not tl:
        snapshot.project(pm, project)
    elif policy:
        snapshot.timeline(project, tl)
    watched = [(f"'{t.GetName()}'", t) for t in others if tl or _custom(t) == "1"]
    watched += [("the project", project)] if tl else []
    before = [settingsguard.snapshot(x)[0] for _, x in watched]
    snap = api.UISnapshot(resolve, project)
    with snap, (api.timeline_current(resolve, project, tl) if tl else contextlib.nullcontext()):
        if check_cancel:
            check_cancel()
        project = pin.check(pm)
        held = settingsguard.snapshot(tl or project)[0] or {}
        if tl:
            held[CUSTOM] = _custom(tl, held)
        if any(held.get(k) != now[k] for k in asked):
            raise workflows.Refused(f"the settings of {where} read differently now, so nothing "
                                    "was set; run the dry run again")
        try:
            out["returned"] = (tl or project).SetSettings(dict(todo))
        except Exception as e:
            out["returned"] = f"{type(e).__name__}: {e}"
        fresh = api.find_timeline(project, tl.GetUniqueId())[1] if tl else project
        after = settingsguard.snapshot(fresh)[0] or {}
        if tl:
            after[CUSTOM] = _custom(fresh, after)
    out["ui_restore_problems"] = snap.problems
    for k, v in asked.items():
        ok = _reads(k, v, after, asked)
        out["results"].append({"name": k, "ok": ok, "detail": {
            "was": now[k], "wanted": v, "read_back": after.get(k)}})
        if k in todo or not ok:
            out["taken" if ok else "not_taken"].append(k)
    if {"timelineResolutionWidth", "timelineResolutionHeight"} & set(asked) and \
            str(after.get(settingsguard.OUTPUT_MATCH, "1")) != "0":
        expected |= set(settingsguard.OUTPUT_SIZE)
    out["also_changed"] = settingsguard.compare(now, after, expected)["changed"]
    new = sorted(k for k in after if COLOUR_SETTING.match(k) and k not in now)
    if new:
        out["warnings"].append(f"{', '.join(new)}: {where} lists these only since the write, so "
                               "whether a colour setting changed there is not known")
    for (label, x), was in zip(watched, before):
        back = settingsguard.snapshot(x)[0]
        if was is None:
            out["warnings"].append(f"the settings of {label} could not be read, so a change there "
                                   "would not be seen")
        elif back is None or settingsguard.compare(was, back)["changed"]:
            out["leaks"].append(label)
    bad = any(COLOUR_SETTING.match(r["key"]) for r in out["also_changed"])
    out["exit_status"] = (1 if out["not_taken"] or out["leaks"] or bad else
                          2 if out["also_changed"] else 0)
    return out


SOURCE_TOKEN = "%{Source Name}"  # the one token the stub shows in DeblurOptions.FileName
DEBLUR_SETTLE_S = 2.0  # between two looks at the size of the new file
DEBLUR_PROPS = ("Resolution", "FPS", "Frames", "Video Codec")


def _pool_clips(project):
    """{unique id: (clip, [bin, name, file path])} of every clip in the media pool."""
    return {c.GetUniqueId(): (c, [b, c.GetName(), str(c.GetClipProperty("File Path") or "")])
            for b, c in workflows._walk_bins(api.media_pool_root(project)[1])}


def _file_state(path):
    """[size, modification time in ns], None when the file cannot be read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _deblur_name(file_name, about, clips):
    """Refused unless `file_name` is a plain name that no pool clip and no file beside the source
    has: where Resolve writes, and whether it writes over a file there, is not known."""
    if re.search(r"[/\\:]", file_name) or file_name.startswith(".") or not file_name.strip():
        raise workflows.Refused("file_name is a name without a folder: the call takes no folder")
    source = os.path.basename(about["path"])
    names = {file_name.replace(SOURCE_TOKEN, x) for n in (about["name"], source)
             for x in (n, os.path.splitext(n)[0])}
    if any("%" in n for n in names):
        raise workflows.Refused(f"file_name may hold {SOURCE_TOKEN} and no other %: the stub "
                                "shows no other token")
    try:
        beside = os.listdir(os.path.dirname(about["path"]))
    except OSError as e:
        raise workflows.Refused(f"the folder of '{about['name']}' cannot be listed ({e})")
    taken = {nfc(x).lower() for n in [*beside, *(row[1] for _, row in clips.values())]
             for x in (n, os.path.splitext(n)[0])}
    hit = sorted(n for n in names if nfc(n).lower() in taken)
    if hit:
        raise workflows.Refused(f"'{hit[0]}' is the name of a pool clip or of a file beside the "
                                "source; whether Resolve would write over a file is not known, so "
                                "give a new file_name")


def _new_clip_row(uid, clip, row, before):
    """(the new clip as a dict, what is wrong with it, what a person should look at)."""
    where, name, path = row
    out = {"name": name, "unique_id": uid, "bin": where, "path": path, "bytes": None,
           **{k: clip.GetClipProperty(k) for k in DEBLUR_PROPS}}
    if path and path in [r[2] for _, r in before.values()]:
        return out, [f"'{name}' plays {path}, which a clip of the pool played before"], []
    first = _file_state(path) if path else None
    if not first or not first[0]:
        return out, [f"'{name}' has no file on disk with anything in it (File Path '{path}')"], []
    time.sleep(DEBLUR_SETTLE_S)
    out["bytes"] = (_file_state(path) or [0])[0]
    return out, [], ([] if out["bytes"] == first[0] else
                     [f"the file of '{name}' is still changing size, so its render is not done"])


def motion_deblur(resolve, project_name, clip, file_name, format, codec, extreme, use_marks,
                  source_resolution, more_gpu_memory=False, encoding_profile=None, encoder=None,
                  dry_run=False, project_id=None, check_cancel=None, expect_sha=None):
    """Render one media pool clip through Resolve's Motion Deblur to a new file, which Resolve
    adds to the pool as a new clip (MediaPoolItem.RemoveMotionBlur). Every option is sent, so
    none is left to a default. A real run exports the project as a .drp first.

    The pool read before and after decides: `new_clips` are the clips that were not there, each
    with its file on disk. The source's size, modification time, marks and properties are read
    before and after too, and so are every other clip's bin, name and file (`leaks`).
    exit_status: 1 when no new clip shows, its file is missing or empty, the source file changed
    or could not be read again, or another clip changed; 2 when a person should look (more than
    one new clip, a file still growing, another frame count than asked, a changed source
    property). A run is not idempotent: each renders another file."""
    pm, project, pin = api.pin_for_write(resolve, project_name, project_id)
    before = _pool_clips(project)
    picked, missed = _pick([(row[0], c) for c, row in before.values()], [clip])
    if missed:
        raise workflows.Refused(f"media pool clip '{clip}': {missed[0]['reason']}")
    item = picked[0][1]
    where, name, path = before[item.GetUniqueId()][1]
    about = {"name": name, "unique_id": item.GetUniqueId(), "bin": where, "path": path,
             "type": str(item.GetClipProperty("Type") or ""),
             **{k: item.GetClipProperty(k) for k in DEBLUR_PROPS}}
    if not callable(getattr(item, "RemoveMotionBlur", None)):
        raise workflows.Refused("this build has no MediaPoolItem.RemoveMotionBlur")
    if not path or "video" not in about["type"].lower():
        raise workflows.Refused(f"'{name}' is not a video clip with a file (type "
                                f"'{about['type']}')")
    file_now = _file_state(path)
    if not file_now:
        raise workflows.Refused(f"'{name}' is offline: {path} cannot be read")
    family = re.sub(r"[^a-z0-9]", "", codec.lower())
    if encoding_profile and family not in ("h264", "h265"):
        raise workflows.Refused("encoding_profile is for H.264 and H.265 only, by the stub")
    if encoder and family != "h265":
        raise workflows.Refused("encoder is for H.265 only, by the stub")
    _deblur_name(file_name, about, before)
    if api._safe_call(project, "IsRenderingInProgress") is not False:
        raise workflows.Refused("a render is running in Resolve, or whether one is could not be "
                                "read")
    options = {"FileName": file_name, "Format": format, "Codec": codec,
               "UseExtremeMode": extreme, "UseMarkInMarkOut": use_marks,
               "RenderAtSourceRes": source_resolution, "UseMoreGpuMemory": more_gpu_memory,
               **({"EncodingProfile": encoding_profile} if encoding_profile else {}),
               **({"Encoder": encoder} if encoder else {})}
    marks = api._safe_call(item, "GetMarkInOut")
    warnings = ["where Resolve writes the new file is not known: the call takes no folder and the "
                "stub names none. The run reports the path it finds",
                "it can take a long time, and once the call has begun a cancel does not stop it. "
                "Whether the call returns before the render is done is not known"]
    listed = api._safe_call(project, "GetRenderCodecs", format)
    if isinstance(listed, dict) and codec not in listed.values():
        warnings.append(f"Resolve's render codecs for '{format}' do not name '{codec}' (they are "
                        f"{', '.join(sorted(map(str, listed.values()))) or 'none'}); whether Motion "
                        "Deblur takes the same names is not known")
    sha = workflows.plan_sha("motion_deblur", pin.unique_id, about, file_now, marks, options)
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "clip": about, "options": options,
           "marks": marks, "new_clips": [], "created": [], "source": None, "leaks": [],
           "problems": [], "review": [], "returned": None, "seconds": None, "warnings": warnings,
           "ui_restore_problems": [], "plan_sha": sha, "dry_run": dry_run, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run; run the dry run again")
    if check_cancel:
        check_cancel()
    pin.check(pm)
    snapshot.project(pm, project)
    props = dict(item.GetClipProperty() or {})
    snap = api.UISnapshot(resolve, project)
    with snap:
        if check_cancel:
            check_cancel()
        pin.check(pm)
        start = time.monotonic()
        try:
            got = item.RemoveMotionBlur(dict(options))
            uid = api._safe_call(got, "GetUniqueId")
            out["returned"] = ({"name": api._safe_call(got, "GetName"), "unique_id": uid} if uid
                               else got if isinstance(got, (bool, str)) else got and repr(got))
        except Exception as e:
            out["returned"] = f"{type(e).__name__}: {e}"
        out["seconds"] = round(time.monotonic() - start, 1)
    out["ui_restore_problems"] = snap.problems
    retry = (f"a file named after '{file_name}' may have been written all the same: look for it, "
             "and at the pool, before any retry, since each run renders another")
    problems, review = out["problems"], out["review"]
    try:
        after = _pool_clips(pin.check(pm))
    except Exception as e:
        problems.append(f"the media pool could not be read after the call ({type(e).__name__}: "
                        f"{e}); {retry}")
        out["exit_status"] = 1
        return out
    new = [u for u in after if u not in before]
    for u in new:
        row, wrong, look = _new_clip_row(u, *after[u], before)
        out["new_clips"].append(row)
        out["created"].append(f"{row['name']} ({row['path']})")
        problems += wrong
        review += look
        if not use_marks and str(row["Frames"]) != str(about["Frames"]):
            review.append(f"'{row['name']}' has {row['Frames'] or 'no'} frames and the source "
                          f"{about['Frames'] or 'none'}, though the whole clip was asked for")
    if not new:
        problems.append(f"no new clip is in the media pool; {retry}")
    if len(new) > 1:
        review.append(f"{len(new)} clips are new in the pool; one call should add one")
    busy = api._safe_call(project, "IsRenderingInProgress")
    if new and busy is not False:
        review.append(("Resolve still renders" if busy else
                       "whether Resolve still renders could not be read") +
                      ", so the new file may not be done")
    file_after, now = _file_state(path), dict(api._safe_call(item, "GetClipProperty") or {})
    out["source"] = {
        "file_same": file_after and file_after == file_now,  # null: not read
        "properties_changed": sorted(k for k in {**props, **now} if props.get(k) != now.get(k)),
        "marks_same": api._safe_call(item, "GetMarkInOut") == marks}
    if not out["source"]["file_same"]:
        problems.append(f"the source file {path} " + (
            "CHANGED (its size or modification time)" if file_after else
            "could not be read again, so whether it changed is unknown"))
    if out["source"]["properties_changed"] or not out["source"]["marks_same"]:
        review.append("the source clip's properties or marks read differently now")
    out["leaks"] = [f"{row[0]}/{row[1]}" for u, (_, row) in before.items()
                    if (after.get(u) or (None, None))[1] != row]
    out["exit_status"] = 1 if problems or out["leaks"] else 2 if review else 0
    return out


EXTRAS_READS, EXTRAS_WAIT_S = 6, 0.5  # reads of the list after a call, and the wait between them


def read_extras(resolve):
    """[{name, status, progress, download_bytes, installed_bytes, description}] as
    Resolve.GetExtrasPackages lists them; status is Resolve's word (by the stub installed,
    downloading, installing or notInstalled). Raises where the list or a package's name or
    status was not read, which is not the same as no packages."""
    fn = getattr(resolve, "GetExtrasPackages", None)
    if not callable(fn):
        raise api.ResolveAPIError("this build has no Resolve.GetExtrasPackages")
    try:
        got = fn()
    except Exception as e:
        raise api.ResolveAPIError(f"GetExtrasPackages failed ({type(e).__name__}: {e})") from None
    if not isinstance(got, (list, tuple)) or not all(
            isinstance(p, dict) and isinstance(p.get(k), str) and p[k]
            for p in got for k in ("name", "status")):
        raise api.ResolveAPIError("GetExtrasPackages answered no list of packages with a name and "
                                  "a status, so which are installed is unknown")
    return [{"name": p["name"], "status": p["status"], "progress": p.get("progress"),
             "download_bytes": p.get("downloadSize"), "installed_bytes": p.get("installedSize"),
             "description": p.get("description")} for p in got]


def size_text(n):
    """A size for a person; None and 0 are not a size anybody should agree to."""
    if isinstance(n, bool) or not isinstance(n, (int, float)) or n <= 0:
        return "a size Resolve does not give"
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def extras_package(resolve, project_name, action, name, dry_run=False, project_id=None,
                   check_cancel=None, expect_sha=None):
    """Queue the install or the uninstall of one Extras package, by its exact name in
    read_extras. Both calls only queue, so the list is read again for a few seconds and
    `outcome` is what it shows: 'queued' (install: it reads downloading or installing),
    'installed' or 'not installed' (it reads so already), 'unconfirmed' (the call answered True
    and the list shows nothing yet, or the package could not be read; exit_status 2) or 'not
    started' (1).
    The call's own answer is `returned`.

    Other packages are compared too: `also_changed`. By README.md an install brings the
    packages it depends on, so there another package may start; any other change is a leak.
    Refused: a name the list lacks or has twice, an install of a package that is installed or on
    its way, an uninstall of one that is not installed or is being installed. An uninstall
    during a download cancels it, by the stub, and the plan says so. It changes the application
    and no project, so there is no snapshot."""
    if action not in ("install", "uninstall"):
        raise workflows.Refused("action must be install or uninstall")
    pm, _project, pin = api.pin_for_write(resolve, project_name, project_id)
    rows = read_extras(resolve)
    found = [r for r in rows if r["name"] == name]
    if len(found) != 1:
        raise workflows.Refused(
            f"{len(found)} packages are named '{name}'" if found else
            f"no Extras package '{name}'; Resolve lists: "
            + (", ".join(f"'{r['name']}'" for r in rows) or "none"))
    package, status = found[0], found[0]["status"]
    wanted = ("notInstalled",) if action == "install" else ("installed", "downloading")
    if status not in wanted:
        raise workflows.Refused(f"'{name}' reads {status}, so there is nothing to {action} now; "
                                f"{action} takes a package that reads {' or '.join(wanted)}")
    setter = "InstallExtrasPackage" if action == "install" else "UninstallExtrasPackage"
    if not callable(getattr(resolve, setter, None)):
        raise workflows.Refused(f"this build has no Resolve.{setter}")
    if action == "install":
        warnings = [f"this downloads {size_text(package['download_bytes'])} from the internet onto "
                    f"this computer; installed it takes {size_text(package['installed_bytes'])}. A "
                    "person must say yes to this package and this size before the real run",
                    "packages it depends on are downloaded as well (README.md), and their size is "
                    "not in that number; Resolve does not say which they are"]
    else:
        warnings = ["this removes the package from the application, for every project; Resolve's "
                    "functions that need it stop working until it is downloaded again "
                    f"({size_text(package['download_bytes'])})"]
        if status == "downloading":
            warnings.insert(0, "it is downloading now, and an uninstall CANCELS THE DOWNLOAD")
    sha = workflows.plan_sha("extras_package", pin.unique_id, action, name, status,
                             package["download_bytes"], package["installed_bytes"])
    out = {"project": {"name": pin.name, "id": pin.unique_id}, "action": action,
           "package": package, "outcome": None, "returned": None, "status_now": None,
           "progress_now": None, "also_changed": [], "leaks": [], "warnings": warnings,
           "ui_restore_problems": [], "plan_sha": sha, "dry_run": dry_run, "exit_status": 0}
    if dry_run:
        return out
    if expect_sha and expect_sha != sha:
        raise workflows.Refused("the plan changed since the dry run (the package's status or size "
                                "differs); run the dry run again")
    if check_cancel:
        check_cancel()
    pin.check(pm)
    try:
        out["returned"] = getattr(resolve, setter)(name)
    except Exception as e:
        out["returned"] = f"{type(e).__name__}: {e}"
    now = {}
    for n in range(EXTRAS_READS):
        if n:
            time.sleep(EXTRAS_WAIT_S)
        try:
            now = {r["name"]: r for r in read_extras(resolve)}
        except api.ResolveAPIError as e:
            out["unread"], now = str(e), {}
            continue
        out.pop("unread", None)
        if now.get(name, package)["status"] != status:
            break
    row = now.get(name) or {}
    out["status_now"], out["progress_now"] = row.get("status"), row.get("progress")
    shows = ({"downloading": "queued", "installing": "queued", "installed": "installed"}
             if action == "install" else {"notInstalled": "not installed"})
    out["outcome"] = shows.get(row.get("status")) or (
        "not started" if row and out["returned"] is not True else "unconfirmed")
    for r in rows if now else []:
        after = (now.get(r["name"]) or {}).get("status")
        if r["name"] == name or after == r["status"]:
            continue
        out["also_changed"].append({"name": r["name"], "was": r["status"], "now": after})
        on_its_way = r["status"] in ("downloading", "installing")
        if after is None or not (on_its_way or
                                 action == "install" and r["status"] == "notInstalled"):
            out["leaks"].append(r["name"])
    out["exit_status"] = (1 if out["outcome"] == "not started" or out["leaks"] else
                          2 if out["outcome"] == "unconfirmed" else 0)
    return out
