# Fairlight Template Specification

**Status:** canonical spec for DaVinci Resolve Studio Fairlight (FlexBus).

This document defines the track layout, FlexBus routing, Chain FX presets, conservative AI limits, and stem handoff rules for finishing mixes in DaVinci Resolve Studio Fairlight. Every session runs at 48 kHz, 24-bit PCM (`pcm_s24le`).

## Track Layout

Build every Fairlight timeline on 12 standard tracks routed into four stereo sub-buses.

| Tracks | Name | Format | Sub-Bus | Purpose |
|---|---|---|---|---|
| `A1` to `A4` | `DX 1` to `DX 4` | Mono | `DX` | Production dialogue: boom, lavaliers, and multi-speaker mics |
| `A5` | `VO` | Mono | `DX` | Narration and studio voiceover |
| `A6` to `A7` | `AMB 1` to `AMB 2` | Stereo | `AMB` | Room tone, location ambience, and continuous silence beds |
| `A8` to `A10` | `SFX 1` to `SFX 3` | Stereo | `SFX` | Hard effects, transitions, and spot sound design |
| `A11` to `A12` | `MX 1` to `MX 2` | Stereo | `MX` | Score, licensed music beds, and stings |

Keep each source role on its assigned track range so the mixer can solo, duck, or export stems without rewiring a project.

## FlexBus Routing Topology

Enable FlexBus in Project Settings, Fairlight before laying tracks. Route every track into its role sub-bus, fold the non-dialogue buses into `M&E`, and sum `DX` plus `M&E` into `PrintMaster`.

```text
A1-A4 (DX, Mono)  ---+
                     +--> [DX Bus (Stereo)] -------------------------+
A5    (VO, Mono)  ---+        | (sidechain key send to MX)           |
                              v                                      +--> [PrintMaster (Stereo)]
A6-A7 (AMB, Stereo) ---> [AMB Bus (Stereo)] ---+                     |       - True-Peak Limiter (-1.5 dBTP)
A8-A10 (SFX, Stereo) --> [SFX Bus (Stereo)] ---+--> [M&E Bus (Stereo)]       - BS.1770-5 Loudness Meter
A11-A12 (MX, Stereo) --> [MX Bus (Stereo)]  ---+
```

| Bus | Format | Receives From | Sends To | Export Stem |
|---|---|---|---|---|
| `DX` | Stereo | `A1` to `A5` | `PrintMaster`, sidechain key on `MX` | `DX` (48 kHz 24-bit WAV) |
| `AMB` | Stereo | `A6` to `A7` | `M&E` | Optional `AMB` stem |
| `SFX` | Stereo | `A8` to `A10` | `M&E` | Optional `SFX` stem |
| `MX` | Stereo | `A11` to `A12` | `M&E` | Optional `MX` stem |
| `M&E` | Stereo | `AMB`, `SFX`, `MX` | `PrintMaster` | `M&E` (48 kHz 24-bit WAV) |
| `PrintMaster` | Stereo | `DX`, `M&E` | Monitor and Deliver | `PrintMaster` (48 kHz 24-bit WAV) |

`DX` never feeds `M&E`. Keeping dialogue isolated from `M&E` preserves a clean Music and Effects stem for dubbing, captions review, and alternate-language cuts.

## PrintMaster Metering and Delivery Targets

Place two metering and protection stages last on `PrintMaster`, after all bus processing and fader automation:

1. **True-Peak Brickwall Limiter:** ceiling `-1.5 dBTP` (`4x` oversampled true-peak detection, release `80` to `150 ms`). Keep routine peak reduction at or under `2 dB`. If the limiter works harder than `2 dB` continuously, lower track or sub-bus gain upstream. Setting the ceiling at `-1.5 dBTP` leaves headroom for inter-sample peak overshoot introduced by AAC and Opus streaming encoders.
2. **Loudness Meter:** set to ITU-R BS.1770-5 (or BS.1770-4 where a Resolve release exposes 1770-4). Measure integrated loudness across the full program and verify true peak stays at or below `-1.5 dBTP`.

| Delivery Target | Integrated Loudness | True-Peak Ceiling | Typical LRA |
|---|---|---|---|
| YouTube and short-form social (`social_9x16`, `youtube_16x9`) | `-14.0 LUFS` (`+/- 1.0 LU`) | `-1.5 dBTP` | `6` to `11 LU` |
| LinkedIn and spoken-word podcast (`linkedin_9x16`) | `-16.0 LUFS` (`+/- 1.0 LU`) | `-1.5 dBTP` | `6` to `11 LU` |
| Broadcast EBU R128 | `-23.0 LUFS` (`+/- 0.5 LU`) | `-1.0 dBTP` (or `-1.5 dBTP`) | `5` to `15 LU` |
| Broadcast ATSC A/85 | `-24.0 LKFS` (`+/- 1.0 LU`) | `-2.0 dBTP` | `5` to `15 LU` |

## Chain FX Presets

Stage clip gain first on every track so normal speech sits around `-18` to `-12 dBFS` RMS before plugins engage. Save each preset below in Fairlight Presets Library so operators can recall a known starting point and adjust by ear.

### Dialogue Tracks (`A1` to `A4`, `A5`)

1. **High-Pass Filter (Fairlight Track EQ):** `80 Hz` (`18` to `24 dB/oct`) to clear rumble and handling noise. Raise to `100 Hz` for thin lavaliers; lower to `65 Hz` for deep voices.
2. **Subtractive EQ (Fairlight Track EQ):** surgical cuts (`-2` to `-4 dB`, narrow Q) for room resonance (`180` to `350 Hz`) or mic boxiness (`400` to `600 Hz`).
3. **De-Esser (Fairlight FX):** `6` to `8 kHz` band, maximum `3` to `4 dB` gain reduction so sibilants stay natural.
4. **Dynamics Compressor (Fairlight Track Dynamics):** ratio `2:1` to `3:1`, attack `10` to `20 ms`, release `80` to `120 ms`, knee soft, target `2` to `4 dB` gain reduction on normal speech peaks.

### Sub-Bus Presets

- **`DX` Sub-Bus:** gentle bus compressor (`1.5:1` to `2:1`, `1` to `2 dB` GR) to sit multiple speakers together, plus an optional `1 dB` shelf around `3` to `5 kHz` when clarity lags on small speakers. Route a pre-fader or post-fader send from `DX` to the sidechain input of the `MX` bus compressor.
- **`AMB` Sub-Bus:** high-pass at `60` to `100 Hz`, gentle `-1.5 dB` dip across `1` to `3 kHz` to clear space for speech. Extend room tone uninterrupted under every pause and `story:hold-silence` anchor so edits never drop to digital zero.
- **`SFX` Sub-Bus:** high-pass at `40` to `60 Hz` (bypass on intentional sub hits), subtle peak limiting to keep sudden impacts controlled before `M&E`.
- **`MX` Sub-Bus:** high-pass at `40 Hz`, gentle `-2 dB` dip across `1` to `3 kHz` where vocals sit, and a `DX`-keyed sidechain compressor (`2:1`, `2` to `4 dB` GR, slow release `250` to `400 ms`). A slow release prevents music from surging into brief breaths or co-regulatory pauses.
- **`PrintMaster` Bus:** optional light cohesion compressor (`1.5:1`, `<= 1.5 dB` GR) followed by the `-1.5 dBTP` true-peak limiter and BS.1770-5 meter.

## Conservative Resolve Studio AI Caps

Resolve Studio includes neural audio processors that can damage room acoustics and human pauses when pushed hard. Apply these strict upper limits and audition transitions into silence on headphones before committing.

| Resolve Studio AI Tool | Hard Cap | Rule |
|---|---|---|
| **Voice Isolation** | `<= 30%` (typical `15%` to `25%`) | Leave off on clean studio dialogue. Above `30%`, neural gating strips room tone, clips breath tails, and introduces metallic pumping around silences. Always run continuous room tone on `A6` (`AMB`) underneath when active. |
| **Dialogue Leveler** | Off on final mixes | Use clip gain, volume automation, and Fairlight Track Dynamics on finished mixes. If enabled during a rough assembly check, bypass it before mixing. |
| **Fairlight Noise Reduction** | `<= 6` to `9 dB` reduction | Prefer manual learn-mode Noise Reduction over aggressive AI isolation for steady HVAC hum or fan noise. Verify no chirping artifacts appear at phrase endings. |
| **Music Remixer** | Solo-checked only | Verify stem-separation artifacts in solo on headphones. Clear any remixed stem edits against the project's music license before client delivery. |

## Fairlight vs `rpresolve.mixbuild` Boundary

Fairlight and the offline `rpresolve.mixbuild` pipeline have distinct roles. Operators never swap one for the other.

| Job | Owner | Why |
|---|---|---|
| Client deliverables and final narrative or documentary mixes | **Fairlight (Resolve)** | Requires continuous room-tone beds, manual automation, ear-checked dynamics, and clean `DX` / `M&E` / `PrintMaster` stem exports. |
| Co-regulatory and facilitated documentary pacing (`facilitated_doc`) | **Fairlight (Resolve)** | Preserves breath tails, silence continuity, and dynamic range by ear. |
| Deterministic A/B preset auditions (`preset-ab`) and offline drafts | **`rpresolve.mixbuild` / `drafts.py`** | Produces reproducible, loudness-matched offline review files outside Resolve with 24-bit intermediates and `level=disabled` true-peak limiting. |
| Offline two-pass loudness checks and delivery verification | **`rpresolve.loudness` / `delivercheck.py`** | Measures integrated LUFS, LRA, and true peak consistently across exported files before handoff. |

Every finished mix requires a real-time human `ear_check` sign-off on speakers and headphones before export. See [`sound-spotting-template.md`](sound-spotting-template.md) for the spotting sheet and sign-off checklist.
