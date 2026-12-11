# The card record

**Status:** operational (schema 2, `card` command). Code: `production/rpresolve/card.py`, `cmd_card.py`; the clip id rule is in `sidecar.py`.

A copied camera card is a folder with its proofs and answers beside it. One loader, `rpresolve.card.load(path)`, takes any path in or beside the copy and returns the record, the proofs and what is still open. Consumers call it; none parses the files itself.

```
<parent>/<folder>/              the card copy
<parent>/<folder>.card.json     the record
<parent>/<folder>.SHA256SUMS    one sha256 per file (offload.sh)
<parent>/<folder>.offsite.txt   written by `offload.sh safe` once an offsite copy verifies
<parent>/<folder>.squeeze.json  legacy squeeze answers, read as answers.squeeze
```

A SHA256SUMS is read as it is and never rewritten: a leading `./` on a path (repeated too) and a `*` binary-mode mark before it are ignored, so older files that `shasum -c` accepts verify here too.

A folder with a `.card.json` or `.SHA256SUMS` beside it is a card whatever it is called. Old folders keep their names and the record carries the id; `sidecar.card_key` names their clips `<cam>-<first 6 of card_id>/<stem>`.

## Schema 2

`offload.sh` writes schema 1: seven keys, no `schema` field. Schema 2 keeps those seven unchanged and adds seven more.

| Key | Type | Rule |
|---|---|---|
| `card_id`, `listing_hash`, `volume_uuid`, `cam`, `files`, `bytes`, `offloaded_utc` | as offload.sh writes them | `card_id` is 12 hex, `listing_hash` 64 hex, `volume_uuid` a string or null |
| `schema` | `{name, version}` | exactly `{"name": "card.record", "version": 2}` |
| `origin` | string | `offload` or `retrofit`. A retrofit has `volume_uuid` null and its id from the listing hash (`card_id` is the first 12 hex of `listing_hash`) |
| `shoot` | `{first_utc, last_utc, days, cameras, source}` | `first_utc`, `last_utc` and `days` are each original media file's own capture time (stills included), as the camera wrote it: the key names say UTC, but the zone is the camera's clock, with none applied. `cameras` is the sorted distinct `Make Model` strings. `source` is `capture`, or `file-times` when no media file yields a capture time and file write times (the copy time on a copied card) stand in; it is optional, so records written before it still validate. See below for where the capture time comes from |
| `project` | slug or null | `a-z`, `0-9`, hyphens |
| `answers` | object | only what a person said. `answers.squeeze` is `{default, clips, by, at}`: `default` covers clips `clips` does not name, `clips` maps a clip id to a factor (1 is spherical). The factor is what the stored picture's width is multiplied by to reach its real shape, from 0.4 to 2.5. Below 1 the squeeze is in the height (a lens turned 90 degrees) and the number is 1 over the lens's factor to four places: a 1.5x lens turned is 0.6667, and `card set --squeeze 1.5 --axis height` records that. A BRAW file's own tag still answers for itself and is never copied in, and so does a header that shows a lens with electronic contacts (it names the lens and carries the aperture the lens reported, FNumber above 0): that clip answers 1 (`rpresolve/squeeze.py`). Last comes the owner's own word for footage still to come: with `"no_lens_squeeze": {"factor": 1.5, "from": "YYYY-MM-DD"}` in the pipeline config (the JSON file `RP_PIPELINE_CONFIG` names), a clip shot on or after that day whose header names its camera and carries an aperture of 0 answers that factor. It has no default and never answers a BRAW file or a header with no aperture field. A person's answer stands over all three. `answers.profile` has the same shape and holds a colour mode, one of `Normal`, `D-Log M` or `HLG`: what a person said for a clip `detect` sent to review because its headers do not say (DJI, rule 7). It never stands over a profile `detect` read from the headers. Ingest and `assemble_timeline` read it for a review clip: `Normal` is tagged `Rec.709 Gamma 2.4`, `HLG` `Rec.2100 HLG`, and `D-Log M` goes untagged into its camera bin, since Resolve 21.2 has no D-Log M input colour space (it is graded through a D-Log M to Rec.709 LUT) |
| `clips` | list of `{clip_id, relpath, proxy}` | originals only. An in-card camera proxy (a video under any folder named `Proxy`, any case, anywhere in the card, whose stem equals that of an original outside every `Proxy` folder) is the `proxy` of that original, never a clip of its own; when several originals share the stem, the one beside the `Proxy` folder wins. A proxy with no such original stays out of `clips`, and `card check` and `card show` report it as a note, which fails nothing. `clip_id` is `<cam>-<id6>/<stem>`, unique in the card |
| `history` | list of `{at, event, ...}` | `card mv` appends `{event: "moved", from, to}` |

An optional `note` string is allowed (two early retrofits carry one). Any other top-level key fails validation. A reader of a record whose `schema.version` is above 2 reports it and judges nothing else.

Schema 1 loads as is: its clips are derived from SHA256SUMS (or the folder), its answers are empty or the legacy `squeeze.json` folded in (file names turned into clip ids), and `card set` or `card mv` upgrade it to schema 2 in place.

### Where `shoot` comes from

Per original media file (every video that is not a proxy, and every still: JPEG, HEIC, PNG, TIFF, DNG and the common raw types), the first of: exiftool's `CreationDate` (QuickTime keys, local time with its zone, which is dropped), `DateTimeOriginal` (stills, and Panasonic and Sony video), `CreateDate`, `MediaCreateDate`, `TrackCreateDate`; else, for a video, ffprobe's `creation_time`. exiftool is used when it is installed (`RPRESOLVE_EXIFTOOL` or on `PATH`), ffprobe is the fallback, and a missing tool contributes nothing. The camera string is exiftool's `Make` and `Model`. These are the tags `detect` and `shoot-table` already read. `card set PATH --refresh-shoot [--apply]` recomputes `shoot` for a record written earlier and changes no other key. A refresh never swaps a real shoot for file times or for nothing: when no media file yields a capture time and the record's `shoot` is not itself `file-times` (or the card has no media), the old `shoot` is kept, and the dry run says so.

## The standards

`card check` answers "is this card to standard":

| | Standard | Fails when |
|---|---|---|
| S1 | a record beside the folder | none, unreadable, or `validate` finds a problem |
| S2 | a SHA256SUMS that verifies | missing, a file differs, is missing or is not listed, or the record's `files` or `bytes` disagree (`--quick` skips the hashing) |
| S3 | a squeeze answer for every clip | a clip has no recorded answer, is not a BRAW file with its own tag, its header shows no lens with electronic contacts, and no `no_lens_squeeze` setting covers it |
| S4 | an `offsite.txt` | missing, or it does not name this card, a remote and a time. A `card.json` newer than its `checked_utc` is not an S4 failure (`safe` verifies the media folder, not the record): `card show` lists it as open, to copy the record offsite again |
| S5 | the folder named `<CAM>-<id6>` | the name differs from the record's `cam` and `card_id` |

```
PASS  CAMA-012345  S1 S2 S3 S4 S5
FAIL  sub/OLD-NAME  S3 S4 S5: S3 squeeze CAMA-012345/AAA0001 (+1 more); S4 no offsite.txt ...
```

One line per card, exit 1 on any failure. Give it one card or a root; a root checks every card under it, skipping NAS and OS trash folders (`#recycle`, `@Recycle`, `.Trashes`, `.Trash-*`), where a replaced `card.json` waits and would count as a second card.

## Commands

```
card show PATH
card check PATH... [--quick] [--depth N]
card init --retrofit FOLDER --cam CAM [--apply]
card set PATH [--squeeze F [--axis height]] [--profile P] [--clip ID|NAME]... [--project SLUG] [--apply]
card mv PATH DEST_PARENT [--quick] [--apply]
```

Every writing subcommand is a dry run until `--apply` and refuses to write inside any git tree. None deletes. `init` creates a SHA256SUMS and a record and never overwrites either: an existing SHA256SUMS must verify and is kept. `set` and `mv` replace `card.json` atomically, keeping every key it had; the other sidecars are never rewritten. `mv` renames the folder and its sidecars on one volume (a move across volumes is a copy and a delete, which this command does not do), verifies by hash, undoes the move if it does not verify, then appends to `history`.
