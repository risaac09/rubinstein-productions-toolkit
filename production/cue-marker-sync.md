# Cue, marker and sync contract (VP-146)

> **Status:** draft, partly implemented: sting-sync (`rpresolve/stingsync.py`) enforces the sync sign, window, `intended_offset_ms` and 3-frame amendment; `rpresolve/trimreview.py` reads `story:hold-silence` spans from `markers.tsv`. The sync limits in [the sync window](#the-sync-window) are grounded in ITU-R BT.1359-1, EBU R37 and ATSC IS-191.

Three lanes put marks on one timeline and two of them judge audio against picture. This page is the one set of rules they share: how markers are named so no lane overwrites another's, which way an offset is signed, how far a cue may sit from its picture event, and which files a check reads.

## The marker TSV

`markers.tsv` has a header row and one row per marker, tab separated, UTF-8, no quoting. A tab or newline inside a field is not allowed.

| Column | Rule |
|---|---|
| `frame` | Integer timeline frame, counted from zero at the timeline start |
| `timecode` | `HH:MM:SS:FF` at the timeline rate, a copy of `frame` for people |
| `duration_frames` | Integer, 1 or more |
| `name` | Starts with a lane prefix and a colon, then free text: `story:hook ends`, `story:hold-silence`, `snd:sting hit`, `fx:lockup` |
| `colour` | The Resolve marker colour name |
| `note` | Free text, may be empty |
| `fps` | The timeline rate as a fraction, for example `24000/1001`, the same on every row |

`frame` and `timecode` must agree at the rate in `fps`. Rows are sorted by `frame`, then `name`.

### Lane prefixes

| Prefix | Lane |
|---|---|
| `story:` | editing and narrative (including `story:hold-silence` spans protected by `rpresolve.trimreview`) |
| `snd:` | sound |
| `fx:` | Fusion and motion |

A lane writes, edits and deletes only the markers carrying its own prefix. It reads the others and never changes them. A marker with no prefix belongs to a person: no tool touches it. A tool that writes markers to a timeline adds only its own prefix; one that removes its markers matches on the prefix, never on colour. A lane keeps its own colour so a person can tell them apart on the timeline; which colour each lane takes is unset: a lane proposes one and the operator signs it.

## The sync sign

One rule for every lane, matching the sign convention of ITU-R BT.1359-1:

```
offset_ms = picture_ms - audio_ms
```

- **Positive means sound leads**: the audio event comes before its picture event.
- **Negative means sound lags**: the audio comes after the picture.
- Zero is on the frame.

Frames convert at the timeline rate: one frame at 24000/1001 is 41.7 ms. A report gives the signed offset in milliseconds and in frames, and says which way it points in words ("sound leads by 41.5 ms"), so a reader never has to remember the sign.

ITU-R BT.1359-1 defines positive offset as sound leading picture and establishes that human viewers detect early sound sooner than late sound, which is why every broadcast tolerance is tighter on the lead side than on the lag side. A fixture or report written with the opposite sign (audio minus picture) is rewritten to match.

## The sync window

Primary-source broadcast audio-video timing standards define the reference windows below (positive = sound leads picture, negative = sound lags picture):

| Standard | Scope | Sound Leads (+) | Sound Lags (-) |
|---|---|---|---|
| **ITU-R BT.1359-1** (*Relative Timing of Sound and Vision for Broadcasting*, 1998) | Threshold of detectability | `+45 ms` | `-125 ms` |
| **ITU-R BT.1359-1** | Threshold of acceptability | `+90 ms` | `-185 ms` |
| **EBU R37** (*The relative timing of the sound and vision components of a television signal*, 2007) | Single production or transmission stage | `+5 ms` | `-15 ms` |
| **EBU R37** | End-to-end delivery to the viewer | `+40 ms` | `-60 ms` |
| **ATSC IS-191** (*Relative Timing of Sound and Vision for Broadcast Operations*, 2003) | Broadcast operating window | `+15 ms` | `-45 ms` |

### Default check enforcement

`rpresolve/stingsync.py` enforces EBU R37's end-to-end viewer window by default:

| Check | Default | Reference |
|---|---|---|
| Sound leading picture | fail above `+40 ms` | EBU R37 end-to-end (`+40 ms`), inside ITU-R BT.1359-1 detectability (`+45 ms`) |
| Sound lagging picture | fail beyond `-60 ms` | EBU R37 end-to-end (`-60 ms`), well inside ITU-R BT.1359-1 detectability (`-125 ms`) |
| Onset detection tolerance | `1 ms` | House measurement tolerance between declared and re-measured audio onset |

A one-frame lead at 24000/1001 (`+41.7 ms`) fails the `+40 ms` default; that is the intended result, not a rounding bug. For broadcast handoffs requiring ATSC IS-191 (`+15 / -45 ms`) or EBU R37 single-stage (`+5 / -15 ms`) limits, pass narrower `lead_ms` and `lag_ms` bounds explicitly to `stingsync.check()`.

### `intended_offset_ms`

When a person chooses a lead or lag on purpose (a hit placed one frame early for feel), the cue file records it as `intended_offset_ms` together with who chose it and when. The check then judges the deviation, `offset_ms - intended_offset_ms`, against the window. A cue with no `intended_offset_ms` is judged against zero. The field is never inferred and never set by a tool on its own.

### The 3-frame amendment

A cue placed early or late on purpose lands off its picture keyframe. A hit cue therefore matches the nearest picture keyframe within 3 frames, and the offset is measured against that keyframe's time. Two conditions go with it:

1. A cue with no keyframe inside the window fails. It is never matched to a farther one.
2. The window must stay under half the smallest gap between keyframes in the file, so one cue cannot match two keyframes. A file whose keyframes sit 6 frames apart or closer fails the check instead of matching ambiguously.

## The files a check reads

Checks read files, never typed values.

- `cues.json`, written by the sound lane: each cue carries `cue_id`, `kind` (`hit`, `riser`, `tail`), `measured_from`, `onset_ms`, `wav_start_frame`, `fps`, and `intended_offset_ms` when set. `onset_ms` is measured from the audio by onset detection, never typed.
- `lockup.json`, written by the Fusion lane: `lockup_frame` and `keyframes` (frames), `fps`.
- Both are at timeline zero and the same `fps`; a pair with different rates is refused.

Picture timing wins. When the two disagree beyond the window, sound is adapted, not picture.

## Fixtures the check must pass

- A hit 2 frames late and a hit 2 frames early each report an offset with the sign this page gives (early positive, late negative), and the early one is flagged against the lead limit, the late one against the lag limit, each only when it exceeds it.
- A cue with `intended_offset_ms` of one frame early passes when its measured offset matches it, and fails when it drifts past the window from it.
- A cue with no keyframe within 3 frames fails; a keyframe pair 6 frames apart or closer fails the file.
- A typed offset in place of a measured onset is refused.

## Open

- Marker colour per lane is unset.
