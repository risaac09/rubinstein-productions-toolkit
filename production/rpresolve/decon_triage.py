"""
rpresolve.decon_triage: classify public reference videos before recipe compilation (`decon triage`).
Offline by default; reads picture, shots, screen/viewport structure, audio hits/swells, macOS Vision
titles (with portrait HUD and viewport masking), and optional yt-dlp sidecar metadata to route each
reference into one of four archetypes:

    A  montage         Camera-footage visual edit driven by rhythm, pacing, and music.
                       Route: compile to blueprint / edit-method and score via compatibility gate.
    B  narrative       Spoken or text-hook driven reel (talking head, voiceover + B-roll, captions).
                       Route: extract hook/cutaway cadence to pair with vault writing and narrate.
    C  vfx_trick       Motion-graphics, transition, speed-ramp, flash, or kinetic-text showcase.
                       Route: extract one reusable OGraf template, Fusion macro, or SFX primitive.
    D  tutorial_grade  Screen recording, Resolve/app tutorial, or color-grading before/after study.
                       Route: lutlab look study or short-form-techniques note; skip edit-method cloning.

Optional `--vlm gemini` enrichment calls the `gemini-api` CLI (`store: false`) strictly on public
reference study files (never client or private NAS footage).
"""

import glob
import json
import os
import re
import shutil
import statistics
import subprocess
from datetime import datetime, timezone

from . import decon, decon_effects, decon_fetch, decon_sound, decon_titles, delivercheck as dc, paths, shots

ARCHETYPES = ("A", "B", "C", "D")
LABELS = {
    "A": "montage",
    "B": "narrative",
    "C": "vfx_trick",
    "D": "tutorial_grade",
}
ROUTES = {
    "A": "blueprint_montage",
    "B": "narrative_hook_pattern",
    "C": "extract_motion_or_sfx_primitive",
    "D": "look_or_technique_study_skip_recipe",
}

BURST_MAX_S = 0.65
HOOK_WINDOW_S = 2.0
UI_RATIO_SCREEN = 0.45
VLM_MAX_BYTES = 14 * 1024 * 1024   # gemini-api inline -i cap (~14 MB)
VLM_DEFAULT_MODEL = "gemini-4-hydrogen"

# Metadata keyword cues (matched case-insensitively against title + description + tags + uploader)
_KW_D = (
    "davinci", "resolve", "color grading", "colour grading", "colorgrade", "powergrade",
    "lut", "luts", "node tree", "tutorial", "how to edit", "before and after", "before/after",
    "raw vs", "log to rec709", "rec709", "premiere pro", "workflow", "settings", "resolvedtools",
    "huecraft", "grading", "film emulation", "halation",
    "timeline reveal", "timeline breakdown", "timeline tuesdays", "editing timeline",
    "my timeline", "timeline for", "editing process",
    "github", "github repos", "open source", "opensource", "screen recording", "blender",
    "plugin", "plugins", "capcut template", "templatecapcut", "code mode", "cloudflare",
)
_KW_C = (
    "transition", "transitions", "vfx", "after effects", "fusion", "motion graphics",
    "motionpulse", "speed ramp", "match cut", "whip pan", "kinetic", "typography", "masking",
    "clone effect", "capcut", "edit trick", "editing trick", "shake", "glitch", "3d camera",
    "thexxlab", "keyframe", "rotoscope",
)
_KW_B = (
    "hook", "storytelling", "lesson", "advice", "framework", "mistake", "stop doing",
    "here is why", "here's why", "script", "podcast", "interview", "ai agent", "claude",
    "chatgpt", "automation", "business", "marketing", "client", "agency", "nicksaraev",
    "chase_ai",
)
_KW_A = (
    "hiking", "hike", "trail", "mountain", "cinematic", "travel", "montage", "running",
    "runner", "marathon", "vlog", "broll", "b-roll", "35mm", "anamorphic", "lumix", "sony",
    "fujifilm", "morning", "winter", "snow", "nature", "adventure", "visuals", "filmmaking",
    "short film", "day in the life", "scoobafiles",
)

_VLM_SCHEMA = {
    "type": "object",
    "properties": {
        "archetype": {"type": "string", "enum": ["A", "B", "C", "D"]},
        "archetype_reason": {"type": "string"},
        "hook_0_2s": {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "visual_hook": {"type": "string"},
                "text_hook": {"type": "string"},
                "audio_hook": {"type": "string"},
            },
            "required": ["type", "visual_hook", "text_hook", "audio_hook"],
        },
        "pacing_arc": {"type": "array", "items": {"type": "string"}},
        "sound_events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "time_s": {"type": "number"},
                    "kind": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["time_s", "kind", "note"],
            },
        },
        "transferable_primitives": {"type": "array", "items": {"type": "string"}},
        "shoot_requirements": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "archetype", "archetype_reason", "hook_0_2s", "pacing_arc",
        "sound_events", "transferable_primitives", "shoot_requirements",
    ],
}

_VLM_PROMPT = (
    "Analyze this short-form public reference video as a senior film editor. "
    "Classify it into one archetype: "
    "A = camera-footage montage driven by rhythm/music/shot sequence; "
    "B = spoken or text-hook narrative reel (talking head, voiceover+B-roll, sustained captions); "
    "C = VFX/motion-graphics/CapCut transition or speed-ramp trick showcase; "
    "D = screen recording, editing/Resolve tutorial, or color-grading before/after demo. "
    "Identify the 0-2s hook (visual, text, audio), high-level pacing arc phases, notable sound events "
    "(whooshes, risers, hits, bass drops, speech, music drops with timestamps), what editorial primitives "
    "transfer cleanly to completely different footage, and what a shoot must contain for this shape to work."
)


def load_meta(video):
    """Read sibling <stem>.ref.json and/or <stem>.info.json beside video when present."""
    stem = os.path.splitext(video)[0]
    meta = {}
    for suffix in (".info.json", ".ref.json"):
        p = stem + suffix
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    meta.update(data)
            except (OSError, ValueError):
                continue
    tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
    return {
        "id": str(meta.get("id") or os.path.splitext(os.path.basename(video))[0]),
        "url": meta.get("url") or meta.get("webpage_url"),
        "uploader": meta.get("uploader") or meta.get("channel") or meta.get("creator"),
        "title": meta.get("title"),
        "description": (meta.get("description") or "")[:600] or None,
        "tags": [str(t) for t in tags[:25]],
    }


def _meta_blob(meta):
    parts = [meta.get("uploader") or "", meta.get("title") or "", meta.get("description") or "",
             " ".join(meta.get("tags") or ())]
    return " ".join(parts).lower()


def _keyword_hits(blob, words):
    hits = []
    for w in words:
        if " " in w or "/" in w or "_" in w or "-" in w:
            if w in blob:
                hits.append(w)
        elif re.search(r"\b" + re.escape(w) + r"\b", blob):
            hits.append(w)
    return hits


def pacing(report):
    """Summarize shot timing, burst density, opening hold, and 3-phase arc from a shots.build report."""
    shot_list = report.get("shots") or []
    durs = [float(s["duration"]) for s in shot_list if s.get("duration") is not None]
    dur_s = float(report.get("duration_s") or sum(durs) or 0.0)
    n = len(durs)
    cuts = max(0, n - 1)
    cuts_per_min = round(cuts * 60.0 / dur_s, 1) if dur_s > 0 else 0.0
    med = round(statistics.median(durs), 3) if durs else 0.0
    mean = statistics.fmean(durs) if durs else 0.0
    cv = round(statistics.pstdev(durs) / mean, 3) if n > 1 and mean > 0 else 0.0
    burst_shots = sum(1 for d in durs if d <= BURST_MAX_S)
    runs, cur = 0, 0
    for d in durs:
        if d <= BURST_MAX_S:
            cur += 1
            if cur == 3:
                runs += 1
        else:
            cur = 0
    phases = []
    if n >= 3:
        thirds = [durs[:max(1, n // 3)], durs[max(1, n // 3):max(2, (2 * n) // 3)], durs[max(2, (2 * n) // 3):]]
        for seg in thirds:
            m = statistics.fmean(seg) if seg else 0.0
            phases.append("burst" if m <= 0.7 else "even" if m <= 2.2 else "hold")
    elif durs:
        phases = ["hold" if med > 2.2 else "even"]
    return {
        "shot_count": n,
        "cuts": cuts,
        "duration_s": round(dur_s, 3),
        "fps": report.get("fps"),
        "cuts_per_min": cuts_per_min,
        "median_shot_s": med,
        "min_shot_s": round(min(durs), 3) if durs else 0.0,
        "max_shot_s": round(max(durs), 3) if durs else 0.0,
        "cv": cv,
        "opening_shot_s": round(durs[0], 3) if durs else 0.0,
        "burst_shots": burst_shots,
        "burst_runs": runs,
        "phases": phases,
    }


def _span_shares(sound_map, duration_s):
    out = {"speech": 0.0, "music": 0.0, "sung": 0.0}
    if not sound_map or not duration_s:
        return out
    for s in sound_map.get("spans") or ():
        k = s.get("kind")
        if k in out:
            out[k] += max(0.0, float(s["end_s"]) - float(s["start_s"]))
    return {k: round(min(1.0, v / duration_s), 3) for k, v in out.items()}


def classify(signals):
    """Deterministic A/B/C/D archetype classifier from extracted triage signals.
    Returns {archetype, label, confidence, scores, reasons, route, compatible_with_decon_recipe}."""
    scores = {k: 0.0 for k in ARCHETYPES}
    reasons = {k: [] for k in ARCHETYPES}

    pac = signals.get("pacing") or {}
    scr = signals.get("screen") or {}
    vp = signals.get("viewport")
    eff = signals.get("effects") or {}
    tit = signals.get("titles") or {}
    snd = signals.get("sound") or {}
    meta = signals.get("meta") or {}

    shot_count = pac.get("shot_count", 0)
    dur_s = pac.get("duration_s", 0.0)
    cpm = pac.get("cuts_per_min", 0.0)
    med_s = pac.get("median_shot_s", 0.0)
    burst_runs = pac.get("burst_runs", 0)
    flashes = eff.get("flashes", 0)
    ramps = eff.get("ramps", 0)
    ui_count = tit.get("ui_count", 0)
    ui_ratio = tit.get("ui_ratio", 0.0)
    caption_count = tit.get("caption_count", 0)
    title_count = tit.get("title_count", 0)
    hook_titles = tit.get("hook_titles") or []
    anim_kinetic = tit.get("kinetic_count", 0)
    shares = snd.get("span_shares") or {}
    speech_share = shares.get("speech", 0.0)
    music_share = shares.get("music", 0.0)
    hit_share = snd.get("hit_share") or 0.0
    swell_hits = snd.get("swell_hits_count", 0)
    swell_share = snd.get("swell_share") or 0.0
    has_transcript_kinds = bool(snd.get("spans_from") and not str(snd.get("spans_from")).startswith("vertcut kinds"))

    blob = _meta_blob(meta)
    kw_d = _keyword_hits(blob, _KW_D)
    kw_c = _keyword_hits(blob, _KW_C)
    kw_b = _keyword_hits(blob, _KW_B)
    kw_a = _keyword_hits(blob, _KW_A)

    # --- Type D: Tutorial / Screen Recording / Color Grading ---
    heavy_ui_screen = ui_ratio >= 0.55 and ui_count >= 40
    still_ui_screen = ui_ratio >= UI_RATIO_SCREEN and ui_count >= 25 and scr.get("still", 0.0) >= 0.65
    if scr.get("looks_like_screen"):
        scores["D"] += 3.2
        reasons["D"].append(f"screen-recording motion signature ({scr.get('holds_per_min')}/min holds, {scr.get('still'):.0%} still)")
    if vp is not None:
        scores["D"] += 2.6
        reasons["D"].append(f"static app chrome around active preview box ({vp['area']:.0%} area, {vp['static_outer']:.0%} static outer)")
    if ui_ratio >= UI_RATIO_SCREEN and ui_count >= 5:
        scores["D"] += 2.0
        reasons["D"].append(f"high interface text ratio ({ui_count} ui lines, {ui_ratio:.0%})")
    if heavy_ui_screen:
        scores["D"] += 2.4
        reasons["D"].append(f"overwhelming app/editor UI chrome ({ui_count} ui lines, {ui_ratio:.0%})")
    elif still_ui_screen:
        scores["D"] += 1.6
        reasons["D"].append(f"still screen presentation with heavy UI ({ui_count} ui lines, {scr.get('still', 0.0):.0%} still)")
    elif ui_ratio >= 0.50 and kw_d:
        scores["D"] += 1.4
        reasons["D"].append(f"tutorial/timeline metadata paired with high UI ratio ({ui_ratio:.0%})")
    if kw_d:
        pts = min(3.2, 1.8 + 0.7 * (len(kw_d) - 1))
        scores["D"] += pts
        reasons["D"].append("tutorial/grading metadata: " + ", ".join(kw_d[:4]))
    if shot_count <= 3 and (scr.get("still", 0.0) >= 0.65 or kw_d):
        scores["D"] += 1.0
        reasons["D"].append(f"low cut count ({shot_count} shots) with high frame stillness")

    # --- Type B: Spoken / Text-Hook Narrative ---
    if caption_count >= 3:
        # In overwhelmingly UI-heavy screen recordings (e.g. Resolve timeline reveals),
        # centered clip labels mimic captions; discount caption credit there.
        cap_pts = 0.8 if (heavy_ui_screen or still_ui_screen) else 2.6
        scores["B"] += cap_pts
        reasons["B"].append(f"sustained centred caption band ({caption_count} captions)")
    if speech_share >= 0.45:
        if has_transcript_kinds or caption_count >= 2 or med_s >= 2.0 or kw_b:
            scores["B"] += 1.8
            reasons["B"].append(f"speech-led audio ({speech_share:.0%})")
        else:
            scores["B"] += 0.6
            reasons["B"].append(f"audio-only speech proposal ({speech_share:.0%}, unverified)")
    if hook_titles and med_s >= 1.4 and ui_ratio < UI_RATIO_SCREEN:
        scores["B"] += 1.0
        reasons["B"].append(f"opening text hook within {HOOK_WINDOW_S:g}s")
    if kw_b and not (heavy_ui_screen or still_ui_screen or scr.get("looks_like_screen")):
        pts = min(2.4, 1.4 + 0.5 * (len(kw_b) - 1))
        scores["B"] += pts
        reasons["B"].append("narrative/hook metadata: " + ", ".join(kw_b[:4]))

    # --- Type C: VFX / Motion-Graphics / CapCut Trick ---
    speech_led = speech_share >= 0.60 and caption_count >= 3
    if flashes >= 2 or ramps >= 2 or (flashes >= 1 and ramps >= 1):
        scores["C"] += 2.0
        reasons["C"].append(f"effect-heavy shots ({flashes} flashes, {ramps} ramps)")
    if not speech_led and (swell_hits >= 2 or swell_share >= 0.30):
        scores["C"] += 1.2
        reasons["C"].append(f"transition sound swells ({swell_hits} at cuts)")
    if burst_runs >= 1 and (dur_s <= 25.0 or flashes >= 1 or ramps >= 1):
        scores["C"] += 1.4
        reasons["C"].append(f"rapid burst run(s) ({burst_runs}) in {dur_s:.1f}s clip")
    if anim_kinetic >= 3 and caption_count < 3:
        scores["C"] += 1.2
        reasons["C"].append(f"kinetic word/slide typography ({anim_kinetic} animated titles)")
    if kw_c:
        pts = min(3.0, 1.8 + 0.6 * (len(kw_c) - 1))
        scores["C"] += pts
        reasons["C"].append("vfx/motion metadata: " + ", ".join(kw_c[:4]))

    # --- Type A: Pure Camera / Pacing Montage ---
    is_screen = bool(scr.get("looks_like_screen") or vp is not None)
    heavy_ui = ui_ratio >= 0.35 and ui_count >= 4
    if not is_screen and not heavy_ui and shot_count >= 4:
        scores["A"] += 2.0
        reasons["A"].append(f"full-frame multi-shot camera edit ({shot_count} shots, low UI text)")
    if 4 <= shot_count <= 90 and 0.3 <= med_s <= 4.5 and cpm >= 10.0 and not is_screen:
        scores["A"] += 1.4
        reasons["A"].append(f"montage pacing ({cpm} cuts/min, median {med_s:.2f}s)")
    if not is_screen and (hit_share >= 0.25 or music_share >= 0.40 or swell_share >= 0.15):
        scores["A"] += 1.0
        reasons["A"].append(f"music/rhythm cueing (hits {hit_share:.0%}, swells {swell_share:.0%})")
    if kw_a:
        pts = min(2.4, 1.4 + 0.5 * (len(kw_a) - 1))
        scores["A"] += pts
        reasons["A"].append("cinematic/montage metadata: " + ", ".join(kw_a[:4]))

    # Fallback when very sparse signals exist (e.g. silent short camera clip with 2-3 shots)
    if max(scores.values()) == 0.0:
        scores["A"] = 0.5
        reasons["A"].append("default camera clip fallback (no screen, narrative, or VFX signals)")

    ranked = sorted(ARCHETYPES, key=lambda k: (-scores[k], ARCHETYPES.index(k)))
    top, runner = ranked[0], ranked[1]
    margin = scores[top] - scores[runner]
    total = sum(scores.values()) or 1.0
    conf = round(min(0.98, max(0.35, 0.45 + 0.35 * (margin / max(scores[top], 1.0)) + 0.2 * (scores[top] / total))), 2)
    return {
        "archetype": top,
        "label": LABELS[top],
        "confidence": conf,
        "scores": {k: round(scores[k], 2) for k in ARCHETYPES},
        "reasons": reasons[top],
        "runner_up": {"archetype": runner, "label": LABELS[runner], "score": round(scores[runner], 2)},
        "route": ROUTES[top],
        "compatible_with_decon_recipe": top in ("A", "B"),
    }


def enrich_vlm(video, backend="gemini", model=VLM_DEFAULT_MODEL):
    """Optionally enrich a public reference video with structured multimodal analysis via `gemini-api` CLI.
    Always sets store=false. Returns {used, backend, model, result|reason}."""
    if not backend or backend == "none":
        return {"used": False, "backend": "none", "reason": "offline mode"}
    if backend != "gemini":
        return {"used": False, "backend": backend, "reason": f"unsupported vlm backend: {backend}"}
    exe = shutil.which("gemini-api")
    if not exe:
        return {"used": False, "backend": "gemini", "reason": "gemini-api CLI not installed on PATH"}
    size = os.path.getsize(video)
    if size > VLM_MAX_BYTES:
        return {"used": False, "backend": "gemini",
                "reason": f"file is {size / (1024 * 1024):.1f} MB (exceeds {VLM_MAX_BYTES // (1024 * 1024)} MB inline cap)"}
    body = json.dumps({
        "response_format": {"type": "text", "mime_type": "application/json", "schema": _VLM_SCHEMA},
        "store": False,
    })
    cmd = [exe, "analyze", _VLM_PROMPT, "-i", video, "-m", model, "--no-interactive", "--body", body]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"used": False, "backend": "gemini", "reason": f"gemini-api call failed: {type(e).__name__}"}
    if proc.returncode != 0:
        return {"used": False, "backend": "gemini",
                "reason": f"gemini-api exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-240:]}"}
    raw = proc.stdout.strip()
    try:
        parsed = json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return {"used": False, "backend": "gemini", "reason": "gemini-api returned non-JSON output"}
        try:
            parsed = json.loads(m.group(0))
        except ValueError:
            return {"used": False, "backend": "gemini", "reason": "gemini-api JSON parse error"}
    return {"used": True, "backend": "gemini", "model": model, "result": parsed}


def triage(video, backend="scdet", dissolves=True, read_titles=True, read_sound=True,
           kinds=None, viewport=None, vlm="none", vlm_model=VLM_DEFAULT_MODEL):
    """Run full reference triage on one video file and return the triage dict."""
    if not os.path.isfile(video):
        raise ValueError(f"reference video not found: {video}")
    w, h = decon._dims(video)
    aspect = "9:16" if h > w else "16:9" if w > h else "1:1"
    meta = load_meta(video)
    report = shots.build(video, dissolves=dissolves, backend=backend, adaptive=True)
    pac = pacing(report)
    eff_raw = decon_effects.detect(report, video, screen=False)
    scr = eff_raw["screen"]

    vp = decon_titles.parse_viewport(viewport, (w, h)) if isinstance(viewport, str) else viewport
    vp_source = "explicit" if vp is not None else "none"
    if vp is None:
        vp = decon_titles.estimate_viewport(video, report["duration_s"], (w, h))
        if vp is not None:
            vp_source = "estimated"

    platform_hud = h > w
    tit_summary = {"read": False, "reason": "disabled", "ui_count": 0, "title_count": 0,
                   "caption_count": 0, "ui_ratio": 0.0, "kinetic_count": 0, "hook_titles": [], "kept": []}
    if read_titles:
        try:
            fps = report.get("fps")
            nframes = round(report["duration_s"] * fps) if fps else 0
            t_stats = {}
            kept = decon_titles.detect(video, fps, nframes, (w, h), min_h=0.0, drop_ui=True,
                                       viewport=vp, platform_hud=platform_hud, fast=True, stats=t_stats)
            ui_count = t_stats.get("ui_tracks", 0)
            caps = [t for t in kept if t.get("role") == "caption"]
            titles = [t for t in kept if t.get("role") == "title"]
            kinetic = [t for t in kept if t.get("animation") in ("word", "slide")]
            hooks = [t["text"] for t in kept if t["in_s"] <= HOOK_WINDOW_S]
            total = ui_count + len(kept)
            tit_summary = {
                "read": True,
                "platform_hud_masked": platform_hud,
                "viewport_applied": vp is not None,
                "total_detected": total,
                "ui_count": ui_count,
                "title_count": len(titles),
                "caption_count": len(caps),
                "ui_ratio": round(ui_count / total, 3) if total else 0.0,
                "kinetic_count": len(kinetic),
                "hook_titles": hooks[:5],
                "kept": kept,
            }
        except decon_titles.TitlesUnavailable as e:
            tit_summary["reason"] = str(e)

    snd_summary = {"read": False, "reason": "disabled"}
    if read_sound:
        try:
            sm = decon_sound.build(video, report, kinds=kinds)
            snd_summary = {
                "read": True,
                "integrated_lufs": sm["integrated_lufs"],
                "lra_lu": sm["lra_lu"],
                "onsets": sm["onsets"],
                "hits_count": len(sm["hits"]),
                "hit_share": sm["hit_share"],
                "swells_count": len(sm["swells"]),
                "swell_hits_count": len(sm["swell_hits"]),
                "swell_share": sm["swell_share"],
                "swells": sm["swells"][:20],
                "swell_hits": sm["swell_hits"],
                "spans_from": sm["spans_from"],
                "span_shares": _span_shares(sm, report["duration_s"]),
            }
        except decon_sound.SoundError as e:
            snd_summary = {"read": False, "reason": str(e)}

    signals = {
        "meta": meta,
        "pacing": pac,
        "screen": scr,
        "viewport": vp,
        "effects": {
            "flashes": len(eff_raw["flashes"]),
            "ramps": len(eff_raw["ramps"]),
            "freezes": len(eff_raw["freezes"]),
        },
        "titles": tit_summary,
        "sound": snd_summary,
    }
    verdict = classify(signals)
    vlm_info = enrich_vlm(video, backend=vlm, model=vlm_model)
    if vlm_info.get("used") and isinstance(vlm_info.get("result"), dict):
        v_arch = vlm_info["result"].get("archetype")
        if v_arch in ARCHETYPES:
            verdict["vlm_archetype"] = v_arch
            verdict["vlm_agrees"] = (v_arch == verdict["archetype"])

    return {
        "triage_version": 1,
        "triaged_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "file": os.path.basename(video),
        "width": w,
        "height": h,
        "aspect": aspect,
        "meta": meta,
        "verdict": verdict,
        "pacing": pac,
        "screen": scr,
        "viewport": vp,
        "viewport_source": vp_source,
        "effects": signals["effects"],
        "titles": tit_summary,
        "sound": snd_summary,
        "vlm": vlm_info,
    }


def find_fetched_media(fetch_dir, url):
    """Reuse an already-fetched video in fetch_dir whose <id>.ref.json matches url or its numeric TikTok id."""
    if not os.path.isdir(fetch_dir):
        return None
    m = re.search(r"/video/(\d+)", url)
    want_id = m.group(1) if m else None
    if want_id:
        ref = os.path.join(fetch_dir, want_id + ".ref.json")
        if os.path.isfile(ref):
            try:
                with open(ref, encoding="utf-8") as f:
                    rec = json.load(f)
                media = os.path.join(fetch_dir, rec.get("file") or "")
                if os.path.isfile(media):
                    return media
            except (OSError, ValueError):
                pass
    for ref in sorted(glob.glob(os.path.join(fetch_dir, "*.ref.json"))):
        try:
            with open(ref, encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if rec.get("url") == url:
            media = os.path.join(fetch_dir, rec.get("file") or "")
            if os.path.isfile(media):
                return media
    return None


def triage_batch(urls, fetch_dir, out_dir, yt_dlp=None, backend="scdet", dissolves=True,
                 read_titles=True, read_sound=True, vlm="none", vlm_model=VLM_DEFAULT_MODEL):
    """Fetch (or reuse) a list of public reference URLs into fetch_dir, triage each into out_dir,
    deduplicate by canonical video id, and write shelf-index.json."""
    for d in (fetch_dir, out_dir):
        problem = paths.out_problem(os.path.join(d, "x.json"), any_git_tree=True)
        if problem:
            raise paths.OutputRefused(problem)
    os.makedirs(fetch_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    seen_ids, items, errors = set(), [], []
    for raw in urls:
        url = raw.strip()
        if not url or url.startswith("#"):
            continue
        try:
            media = find_fetched_media(fetch_dir, url)
            if media is None:
                rec = decon_fetch.fetch(url, fetch_dir, yt_dlp=yt_dlp)
                media = os.path.join(fetch_dir, rec["file"])
            vid = os.path.splitext(os.path.basename(media))[0]
            if vid in seen_ids:
                continue
            seen_ids.add(vid)
            doc = triage(media, backend=backend, dissolves=dissolves, read_titles=read_titles,
                         read_sound=read_sound, vlm=vlm, vlm_model=vlm_model)
            out_path = os.path.join(out_dir, f"{vid}.triage.json")
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=1)
            items.append({
                "id": vid,
                "url": doc["meta"].get("url") or url,
                "uploader": doc["meta"].get("uploader"),
                "title": doc["meta"].get("title"),
                "archetype": doc["verdict"]["archetype"],
                "label": doc["verdict"]["label"],
                "confidence": doc["verdict"]["confidence"],
                "route": doc["verdict"]["route"],
                "shots": doc["pacing"]["shot_count"],
                "duration_s": doc["pacing"]["duration_s"],
                "ui_count": doc["titles"].get("ui_count", 0),
                "kept_titles": len(doc["titles"].get("kept") or ()),
                "swells": doc["sound"].get("swells_count", 0) if doc["sound"].get("read") else 0,
                "swell_hits": doc["sound"].get("swell_hits_count", 0) if doc["sound"].get("read") else 0,
                "triage_file": os.path.basename(out_path),
            })
        except Exception as e:
            errors.append({"url": url, "error": str(e)})
    by_type = {k: [x["id"] for x in items if x["archetype"] == k] for k in ARCHETYPES}
    shelf = {
        "shelf_version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total": len(items),
        "counts": {k: len(v) for k, v in by_type.items()},
        "by_archetype": by_type,
        "items": items,
        "errors": errors,
    }
    index_path = os.path.join(out_dir, "shelf-index.json")
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(shelf, f, indent=1)
    return shelf


def summary(doc):
    v = doc["verdict"]
    p = doc["pacing"]
    t = doc["titles"]
    s = doc["sound"]
    t_str = (f"{t.get('title_count', 0)} title(s), {t.get('caption_count', 0)} caption(s), "
             f"{t.get('ui_count', 0)} ui masked" if t.get("read") else f"titles skipped ({t.get('reason')})")
    s_str = (f"{s.get('hits_count', 0)} cut hit(s), {s.get('swells_count', 0)} swell(s) "
             f"({s.get('swell_hits_count', 0)} at cuts)" if s.get("read") else f"sound skipped ({s.get('reason')})")
    vp_str = f", viewport {doc['viewport_source']}" if doc.get("viewport") else ""
    why = "; ".join(v["reasons"][:3])
    return (f"triage {doc['file']}: Type {v['archetype']} ({v['label']}, conf {v['confidence']:.2f}) -> {v['route']}\n"
            f"  picture: {p['shot_count']} shots in {p['duration_s']}s ({p['cuts_per_min']}/min, "
            f"med {p['median_shot_s']}s, phases {'->'.join(p['phases'])}{vp_str})\n"
            f"  titles:  {t_str}\n"
            f"  sound:   {s_str}\n"
            f"  why:     {why}")
