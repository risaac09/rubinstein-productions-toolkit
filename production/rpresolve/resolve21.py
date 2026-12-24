"""
rpresolve.resolve21: guarded Resolve 21.1/21.2.1 write workflows:
- smart_reframe: TimelineItem.SmartReframe() with async status polling
- normalize_audio: Timeline.NormalizeAudioLevel() with AnalyzeAudioLevels read-back
- quick_export_review: Project.RenderWithQuickExport() gated strictly to personal [auto] drafts
- create_project: ProjectManager.CreateProject() gated strictly to personal mode + explicit switch confirmation
"""

import math
import os
import time

from . import api, colormgmt as cm, paths as rppaths, snapshot, workflows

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


def _poll_status(project, getter_name, check_cancel=None, timeout_s=300.0, poll_s=0.1):
    """Poll an async Resolve 21.1+ status getter if present, else return None."""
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
        if state in ("complete", "completed", "done", "failed", "cancelled", "canceled", "idle", "") or pct == 100:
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
