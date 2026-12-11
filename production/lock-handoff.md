# Lock handoff folder (VP-145)

> **Status:** draft, 2026-11-21. The checker exists: `python3 resolve_workflow.py lock-check <folder>` (`rpresolve/cmd_lock_check.py`, tests in `tests/test_lock_check.py`). Proposed 2026-10-20. The paper-edit validator (`rpresolve/cmd_paper_edit.py`, VP-131 offline half) reads the `paper-edit.tsv` shape and writes a version 2 manifest. Held until the toolkit freeze lifts on 2026-11-01. Gate G6 of the card-to-delivery pipeline.

When a cut is locked, picture stops moving and three lanes start reading it: colour, sound and titles. They read one folder, written once, so none of them invents its own export. This page says what the folder holds, how each file is named and checksummed, and what counts as a change after lock. Two tools sit either side of the lock and are described near the end: the build diff, which checks a built timeline against its manifest, and the review notes ledger, which turns client markers into numbered notes. The checker that enforces it is `lock-check` (`rpresolve/cmd_lock_check.py`); the acceptance test is stated at the end so the spec and the checker agree.

## One folder per lock version

```
<project-slug>_lock_v01/
  lock.json
  SHA256SUMS
  timeline.otio
  timeline.edl
  paper-edit.tsv
  markers.tsv
  cue-sheet.tsv
  consent-list.tsv
  sound-handoff.json
  guide.mov            (optional)
```

- The folder name is the project slug, `_lock_v`, and a two-digit version. It never sits inside a git working tree.
- Every file name is fixed. A lane reads a file by name, never by searching.
- `SHA256SUMS` is in `sha256sum` format (lowercase hex, two spaces, file name) and covers every other file in the folder, `lock.json` included. `lock.json` also records each file's hash, so a reader can check one file without the sums file.
- A file with nothing to say is still written, header only, so a missing file always means a broken folder.

## The files

| File | What it is | Read by |
|---|---|---|
| `lock.json` | The manifest: version, timeline facts, the items hash, each file's hash. Schema below | every reader, first (carries file 6, the items hash) |
| `timeline.otio` | The locked timeline as OpenTimelineIO JSON, with clip names and source clip ids in the clip metadata | grade, sound (file 1) |
| `timeline.edl` | The same cut as a CMX 3600 EDL, video track 1 (V1 only; other tracks are in the OTIO), frame-accurate timecode at the timeline's rate | grade (file 1) |
| `paper-edit.tsv` | The final paper edit: one row per kept span, in order. Columns `order`, `clip_id`, `source_in`, `source_out`, `beat`, `note`. Times are source timecode | grade, titles (file 2) |
| `markers.tsv` | Every timeline marker, in the schema of [the cue, marker and sync contract](cue-marker-sync.md#the-marker-tsv) | sound (file 3) |
| `cue-sheet.tsv` | Music and sound cues as placed: `cue_id`, `kind`, `title`, `timeline_frame`, `duration_frames`, `source`, `licence_row`. `licence_row` names the row in the [licence register](licence-register.md) | file 4; sound's own addition |
| `consent-list.tsv` | The list the approver ticks before lock: `subject`, `kind` (child, close face, on-screen name, cover song, unreleased performer), `timeline_frame`, `release_ref`, `approved` (`yes` or `no`), `approved_by`, `approved_on` | grade (file 5); a row with `approved` not `yes` blocks lock |
| `sound-handoff.json` | Sound's fields: track layout, stems plan, frame rate, start timecode. Schema below | sound, its own addition |
| `guide.mov` | A low-resolution guide render of the locked picture, burned-in timecode, for sound to work against. Optional, but if present it is hashed like the rest | sound, with files 1 and 3 |

Times in the TSVs are timeline frames counted from zero, or source timecode where the column says so. Nothing is typed twice: a value that exists in `timeline.otio` (duration, frame rate, start timecode) appears in `lock.json` as a copy the checker compares, never as a second source.

## `lock.json`

```json
{
  "schema": {"name": "shared.lock-handoff", "version": 1},
  "project": "example-slug",
  "lock_version": 1,
  "locked_at": "2026-11-02T15:00:00Z",
  "timeline": {
    "name": "example-slug_v12",
    "fps": "24000/1001",
    "start_timecode": "01:00:00:00",
    "duration_frames": 4320
  },
  "items_sha256": "<64 hex>",
  "files": {
    "timeline.otio": "<64 hex>",
    "timeline.edl": "<64 hex>"
  }
}
```

`files` lists every file in the folder except `lock.json` and `SHA256SUMS`. `locked_at` is ISO 8601 UTC.

### The items hash

`items_sha256` is the SHA-256 of the timeline's item list, so a change to the picture shows up even when someone re-exports the other files by hand. Build the list from the Resolve `timeline_items` read, one object per video item:

```
{"track": 1, "index": 3, "name": "...", "record_in": 240, "record_out": 312,
 "clip_id": "S5II-a1b2c3/P1000110", "source_in": 1200, "source_out": 1272}
```

`record_*` and `source_*` are frames, `clip_id` follows the [sidecar envelope](https://github.com/risaac09/rubinstein-productions-toolkit/pull/223) rule (`<card folder>/<stem>`). Sort by `track`, then `record_in`; serialise as JSON with sorted keys and no spaces; hash the UTF-8 bytes. Audio items are not in the hash: sound's own edits after lock do not move picture.

## `sound-handoff.json`

```json
{
  "schema": {"name": "sound.handoff", "version": 1},
  "timeline": "example-slug_v12",
  "fps": "24000/1001",
  "start_timecode": "01:00:00:00",
  "duration_frames": 4320,
  "track_layout": [{"track": "A1", "role": "dialogue"}, {"track": "A2", "role": "music"}],
  "stems_plan": ["dialogue", "music", "effects"]
}
```

`timeline`, `fps`, `start_timecode` and `duration_frames` must equal the same fields in `lock.json`. Markers are not repeated here; they are in `markers.tsv`. A 5.1 layout is out of scope for v1.

## What changes after lock

Locked means the folder is read-only. Any change to picture after lock, however small, makes a new folder: version 02, with every file re-emitted, not only the one that changed. The old folder stays. A change that touches only sound or titles (a new cue, a corrected marker note) is also a new version, so a reader holding v01 can tell it is stale by the folder name alone.

## The checker's job (acceptance)

`lock-check` is the checker. It passes a complete folder and fails, with the first mismatch named, on each of:

- a missing file, or a file not in `SHA256SUMS` or `lock.json`;
- a hash that does not match the bytes;
- `duration_frames` that disagrees between `lock.json`, `timeline.otio`, the last record-out in `timeline.edl` and `sound-handoff.json`; a duration that moved by one frame fails;
- `items_sha256` that does not match the items rebuilt from `timeline.otio`;
- a `consent-list.tsv` row whose `approved` is not `yes`;
- a `markers.tsv` that fails the marker schema.

## Before lock: the build diff

*draft 2026-11-21. `python3 -m rpresolve.build_diff` compares a cut manifest with a saved `timeline_items` read and prints one table. It is offline and tested on made-up items only; it has not been run against a live Resolve build yet.*

`cut`, `assemble_timeline`, `import_timeline` and `timeline_from_clips` each read their own build back while it is made. None of them checks a timeline afterwards, offline, against the manifest. This does, so a timeline that was moved by hand, or built by an agent, can be checked from its saved read.

### Usage

Run from `production/`:

```
python3 -m rpresolve.build_diff --manifest MANIFEST.json --items ITEMS.json [--clip NAME]
```

- `MANIFEST.json` is a cut manifest, loaded by `cutlist.load_manifest`. `--clip` names the clip when the manifest holds more than one.
- `ITEMS.json` is saved `timeline_items` output: one result, a list of results (one with `track_type` video, one with audio), or several files given to `--items`. Pages are stitched in order; a `next_offset` with no page after it is a FAIL.
- Exit 0 when no row FAILs, 1 on any FAIL, 2 on a usage error or input it cannot read. Nothing is written.

### The plan

The clip's spans laid end to end on V1 from the timeline's start frame, as `cut` lays them. Frames are counted as `cut` counts them: `cutlist.frames` at the manifest's own fps number, rounding half up. A span plays source frames from `frame(in)` for `frame(out) - frame(in)` frames, and an item must hold that start and length exactly. The source end is not compared; the length gives it.

### The table

FAIL rows first, then WARN. A WARN is something the tool could not compare (a missing file path, a transition item); it is counted in the last line ("N rows not compared") and does not change the exit code.

| Row | FAIL when |
|---|---|
| `pages` | a page that a `next_offset` promises is missing |
| `frame rate` | the timeline's rate (read by `deliver.exact_fps`, so `29.97 DF` works) is unreadable or differs from the manifest's by more than 0.01 |
| `item count` | V1 holds a different number of clip items than the plan has spans |
| `span N` | no item starts at the span's record frame, or its length, source start or full media path differs, or it is disabled |
| `gaps`, `overlaps` | V1 items leave frames uncovered or cover them twice; the plan has neither |
| `audio under video` | a placed video item's audio is not where the plan puts it (record range, source start, A1) |
| `extra items` | a V1 item matched no span, or anything sits on V2 and above, a title or solid included |

Sound is placed as `interchange` places it: `audio_lead` and `audio_tail` move the sound's start and end in record and source frames, and the neighbouring span's sound gives way. `cut` ignores both fields, so a `cut` timeline from a manifest that carries them FAILs with "not built".

### Limits

- A manifest holds one frame rate, so there is no per-source rate to compare.
- Sound is planned unless the manifest sets `camera_sound` to false.
- Audio source starts are compared in the same frames as the picture's; not yet checked against a live build.
- Audio items under no video item (a music bed) are not judged.

## After lock: the review notes ledger

*draft, 2026-11-21.*

A client's review comments arrive as timeline markers (Resolve's Blackmagic Cloud Presentations and its frame-accurate review tools put them there). This tool turns each round of markers into numbered notes in a ledger, closes them against the cut that fixed them, and prints the change list. Offline, standard library only, no Resolve connection.

The input is the marker TSV of [the cue, marker and sync contract](cue-marker-sync.md#the-marker-tsv). Cut names follow this page (`<project-slug>_v12`). The ledger names the client's notes, so it is refused inside any git working tree.

### The three commands

Run from `production/`:

```
python3 -m rpresolve.review_notes add --markers MARKERS.tsv --cut CUT --ledger LEDGER.tsv
python3 -m rpresolve.review_notes resolve --ledger LEDGER.tsv --note N-001 --in CUT
python3 -m rpresolve.review_notes resolve --ledger LEDGER.tsv --note N-001 --wontfix --reason TEXT
python3 -m rpresolve.review_notes report --ledger LEDGER.tsv [--rounds-allowed N]
```

- `add` appends one round. The first `add` is round 1, each later one adds 1. If every marker in the file is already in the ledger for that cut (the same file added twice), `add` refuses and writes nothing. If only some are, it adds the new ones as the next round, and prints how many were already present with their existing note ids: a client may repeat a note in a later round. If every marker already sits in the ledger under a different cut name, it adds as usual and prints a warning, in case the cut name has a typo. A marker file with a header and no rows adds nothing and does not count as a round.
- `resolve` closes one open note as `done` in a cut, or as `wontfix` with a reason. A note that is already closed is refused.
- `report` prints a Markdown change list by round, open notes first, with open, done and wontfix counts per round. With `--rounds-allowed` it adds a plain line, and says so when the rounds are used up. It never fails on that.

`add` and `resolve` take an exclusive lock on the ledger's folder for the whole read, change and write, so parallel runs lose nothing and ids stay unique. After writing, they re-read the ledger and report success only if the rows are there. A busy lock that does not clear in 10 seconds is a named error, exit 1.

Bad input is a named error and exit 1. `--help` and unknown flags print usage and exit 2.

### The ledger

A TSV with a header, one row per note. Ids are never reused or renumbered; a duplicate id (a hand edit) makes every command refuse until it is fixed.

| Column | Meaning |
|---|---|
| `note_id` | `N-001` upward |
| `round` | 1 for the first `add`, then 2, 3 |
| `cut` | the cut the note was made against |
| `timeline_frame` | the marker's `frame` |
| `timecode` | the marker's `timecode`, copied. Its shape is always checked (`HH:MM:SS:FF` or `HH:MM:SS;FF`, minutes and seconds under 60, frames under the nominal rate). A `;` timecode must be a real drop-frame label (29.97 or 59.94 only; the dropped labels such as `00:01:00;00` are refused) and must equal `frame`, counted by the interchange tool's converter. A `:` timecode is checked against `frame` only at an integer rate; at a fractional rate the frame is the authority and the arithmetic is skipped |
| `text` | the marker `name`, then ` | ` and its `note` when there is one |
| `status` | `open`, `done` or `wontfix` |
| `resolved_in` | the cut that addressed a `done` note, else empty |
| `reason` | why a `wontfix` note was declined, else empty |

The TSV holds the client's text raw: a note starting with `=`, `+`, `-` or `@` is stored as written, so a spreadsheet may run it as a formula. The Markdown report escapes such text with a backslash.

The marker schema carries no author, so the ledger has no author column.

Duplicate detection compares text with surrounding whitespace stripped and inner runs of whitespace collapsed, and keeps case exact; the stored text is exactly as given.

The lock uses `flock`, which a network share may not support; the tool then reports the ledger as busy. Keep the ledger on a local disk.

Every change rewrites the ledger through a temporary file and an atomic rename.

## Open

- The readers column follows the craft lanes index: grade reads the timeline files (OTIO plus EDL), the paper edit and the consent list; sound reads the timeline files and the markers plus a guide render; titles read the paper edit. `sound-handoff.json` and the cue sheet are sound's own additions to the folder.
- The marker colour per lane is not fixed here; a lane proposes one and the operator signs it.
