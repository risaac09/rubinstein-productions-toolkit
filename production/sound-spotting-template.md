# Sound Spotting & Sonic Arc Template

One-page working sheet for spotting a locked or near-locked cut before Fairlight mixing. Fill in the header, map the sonic arc, lock every `story:hold-silence` anchor first, then log cues and complete the `ear_check` sign-off.

## 1. Project Header

| Field | Value |
|---|---|
| **Project ID / Title** | |
| **Cut Version & FPS** | e.g. `v03` @ `23.976` (`24000/1001`) |
| **Editorial Profile** | `facilitated_doc` / `social_reel` / `narrative` |
| **Delivery Loudness Target** | e.g. `-14.0 LUFS` (YouTube/social) or `-16.0 LUFS` (LinkedIn/podcast) |
| **True-Peak Ceiling** | `-1.5 dBTP` |
| **Spotting Date & Spotter** | |

## 2. Sonic Arc Map

Sketch how density, ambience, and music move across the piece before placing individual cues. Leave music absent wherever bare room tone carries the moment better.

| Act / Section | TC In - TC Out | Dynamic Register | Music Role (`absent` / `bed` / `swell` / `exit`) | Ambience Floor (`A6-A7`) | Notes |
|---|---|---|---|---|---|
| Opening | `00:00:00:00` - | | | | |
| Turn / Middle | | | | | |
| Climax / Core | | | | | |
| Resolution | | | | | |

## 3. `story:hold-silence` Anchors

Log every intentional pause, breath, or co-regulatory silence that must stay intact through editing and mixing. Copy these rows into `markers.tsv` with the `story:hold-silence` prefix (see [`cue-marker-sync.md`](cue-marker-sync.md)): `rpresolve.trimreview` skips any silence overlapping a `story:hold-silence` span so automated trim proposals never suggest cutting them.

| Marker Name | TC In | TC Out | Duration (s) | Editorial Purpose | Ambience Floor Note (`A6-A7`) |
|---|---|---|---|---|---|
| `story:hold-silence: ` | | | | | Continuous room tone, no music swell |
| `story:hold-silence: ` | | | | | |
| `story:hold-silence: ` | | | | | |

## 4. Spotting & Cue Sheet

Use lane prefixes from [`cue-marker-sync.md`](cue-marker-sync.md) (`story:`, `snd:`, `fx:`) and track assignments from [`fairlight-template-spec.md`](fairlight-template-spec.md) (`A1-A4` DX, `A5` VO, `A6-A7` AMB, `A8-A10` SFX, `A11-A12` MX).

| Cue ID | Marker Name | TC / Frame | Track | Type (`DX` / `AMB` / `SFX` / `MX`) | Action & Level Intent | `intended_offset_ms` |
|---|---|---|---|---|---|---|
| `C01` | `snd:` | | | | | `0` |
| `C02` | `snd:` | | | | | `0` |
| `C03` | `snd:` | | | | | `0` |
| `C04` | `snd:` | | | | | `0` |

## 5. `ear_check` Sign-Off

Complete a full real-time playback pass after mixing in Fairlight. No automated loudness check replaces a human listen.

- [ ] **Full real-time listen:** played start to finish without scrubbing, checking pacing and transitions.
- [ ] **`story:hold-silence` integrity:** every anchored silence holds clean, continuous room tone with no Voice Isolation pumping or abrupt gate drops.
- [ ] **Speech intelligibility:** dialogue reads clearly on studio monitors, headphones, and a small phone or laptop speaker.
- [ ] **Mono fold-down check:** summed to mono with no hollow vocal phasing or disappearing music elements.
- [ ] **Sync check:** hard hits and dialogue sit inside EBU R37 (`+40 / -60 ms` end-to-end) or tighter project sync limits.
- [ ] **Loudness and ceiling verified:** PrintMaster integrated LUFS matches target, true peak `<= -1.5 dBTP`, and `DX` plus `M&E` stems export cleanly at 48 kHz 24-bit PCM.

| Field | Value |
|---|---|
| **Reviewer** | |
| **Playback Systems Checked** | e.g. nearfield monitors + closed-back headphones + phone speaker |
| **Date** | |
| **Verdict** | `approve` / `revise` |
| **Revision Notes** | |
