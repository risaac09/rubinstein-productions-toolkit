# Cut manifest: versions 1 and 2

> **Status:** operational, version 2 added 2026-10-22. Version 1 is read forever; nothing rewrites a version 1 file.

A cut manifest is the JSON file `cut`, `endcheck`, `trim_review`, `reframe_plan`, `pacing` and `interchange` share. It names the footage, the frame rate and, per clip, the spans that play in order. The code is `rpresolve/cutlist.py`.

## Version 1

`"version": 1`, or no `version` at all.

| Field | Meaning |
|---|---|
| `source_path`, `source_sha256` | the one source file and its SHA-256 |
| `fps` | the cut's frame rate (a number; 29.97 is counted as 29.97) |
| `words` | an mlx_whisper word JSON for the source |
| `approved_text` | what every clip may say |
| `clips[].name`, `clips[].spans[]` | spans `{in, out, end_words?, source_text?, reframe?}`, seconds in the source, `[in, out)` |
| `clips[].reframe` | `{face_x, scale?}` for the whole clip |
| `speech: false` | footage with no spoken words; only `source_path` and `clips` are needed |

Spans must run forward and not overlap.

## Version 2

`"version": 2`. Three changes: several sources, spans in any order, approved text optional.

| Field | Meaning |
|---|---|
| `sources` | non-empty list of `{id, path, sha256, words, approved_text?}`. `id` is unique and `[a-z0-9_-]+`. `sha256` and `words` are required unless `speech` is `false`, which needs only `path` |
| `fps`, `speech`, `squeeze`, `reframe_plan`, `clips` | as in version 1 (`squeeze` is for the whole manifest) |
| `clips[].spans[].source` | the id of the source the span plays from. Optional when there is one source |
| `overlays`, `sfx` | optional: PNGs over the edit and sounds under it, in timeline frames ([edit-methods.md](edit-methods.md#overlays-and-effect-sounds)) |
| `clips[].spans[].reuse` | `true` allows a span to overlap an earlier span of the same clip and source |
| `cutaways` | optional: B-roll laid on the track above a talking clip ([Cutaways](#cutaways)) |

`source_path`, `source_sha256`, `words` and `approved_text` do not appear at the top of a version 2 file; the loader refuses them. Spans play in list order, so they can run back and forth through a source. Two spans of one clip that overlap in one source are refused unless the later one says `reuse`: that is nearly always a slip. A source with no `approved_text` has no claim gate: `endcheck` still checks the end word and the clean cut, and reports the text verdict `none` (ok, and never counted as a pass).

## Reading either version

Tools never read `source_path` directly. `cutlist.sources(m)` returns `[{id, path, sha256, words, approved_text}]` for either version (a version 1 manifest is one source, id `main`), `cutlist.source_for(m, span)` the source a span plays from, and `cutlist.single_source(m, "tool")` the only source or a refusal.

| Tool | Sources |
|---|---|
| `endcheck` | several; rows gain `source` |
| `trim_review` (TSV and MCP) | several; a version 2 TSV gains a last column, `source` (a version 1 TSV is unchanged) |
| `cut` | several; one 16:9 `[auto]` timeline per clip, each item placed from its own source's media-pool clip. The 9:16 and 1:1 versions are not built for a clip over several sources (named `unreframed`; pass `make_9x16` false for 16:9 only) |
| `interchange` (EDL, FCPXML, OTIO) | several; one asset per source, events in span order |
| `pacing` | several; each span reads its own source's words file (`--words` is refused) |
| `trim_review_markers`, `reframe_plan` | one; a manifest with more is refused naming the tool |

A split edit (`audio_lead`, `audio_tail`) at a change of source is refused by `interchange` and `pacing`: the sound would come from two files. Cut on the picture there.

## Cutaways

`cutaways` puts B-roll over a talking shot: the A-roll's spans stay on their track and keep playing their own sound on A1, and each cutaway covers only the picture, on the track above (V2, or V3 when window plates put the spans on V2). The cutaway's own sound is not used.

| Field | Meaning |
|---|---|
| `path` | the B-roll file, an absolute path (not a source id: B-roll needs no words or sha256) |
| `in`, `out` | seconds in that file, `[in, out)`, counted in frames as a span is |
| `frame` | the timeline frame it starts on; 0 is the first frame of the first span |

`cutlist.validate_manifest` checks them wherever a manifest is read: the manifest has one clip and an `fps`, each entry holds a whole frame, the entries are listed in timeline order, none overlaps another (one track) and none runs past the clip's last frame. A version 1 manifest may carry them too.

`cutaway-plan` writes them ([below](#planning-cutaways)), the draft farm draws them ([edit-methods.md](edit-methods.md#drafts)), and `assemble_timeline` builds them in Resolve: each goes on the track above the montage, picture only, from its file's `in`, at its `frame`, and is read back for source, start and length. The file is imported, colour-tagged and desqueezed like a span's source, and checked against the exclude list. The audio tracks must read the same after the append; any audio it brings is a problem, left in place for a person to delete. A build at another rate than the manifest's keeps each `frame` at its time, and refuses a cutaway that then overlaps the one before or runs past the spans. `cut` puts them on V2 of each 16:9 the same way, from files that are already in the media pool (import them first: it tags and desqueezes nothing), and a 9:16 or 1:1 version fills the frame with each, centre-cropped. `interchange` writes them to FCPXML and OTIO; an EDL has one video track and leaves them out with a warning ([interchange.md](interchange.md#cutaways)). Neither has been tried in a running Resolve yet.

A tool that moves the spans would leave each cutaway on other words, so `trim-apply` and `reel plan` refuse a manifest that carries `cutaways`, before any work, saying how many. Trim the manifest without cutaways, then run `cutaway-plan` again on the result. Tools that keep the spans as they are (`manifestup`, `reframe_plan`) carry the cutaways through unchanged.

### Planning cutaways

```sh
python3 resolve_workflow.py cutaway-plan MANIFEST PICKS.json --out PLAN_DIR
    [--pause 0.25] [--min-hold 1.5] [--max-move 2] [--aspect 16:9]
```

`MANIFEST` is the talking clip: one clip, with word times for each source. `PICKS.json` is a list of `{path, in, out, at}`: a B-roll file, the stretch of it to show, and `at`, the second on the talking clip's timeline where it should start. Picks are placed in the order given. For each, the planner:

- maps the words to the timeline (a word belongs to the span that holds its midpoint) and finds the pauses: gaps between words of at least `--pause` seconds (default 0.25), and the gap after the last word;
- cuts in and out at the middle frame of a pause, so neither cut falls inside a word. Word times drift by a couple of tenths of a second; a cutaway cuts only the picture, so that is close enough here;
- never starts before the first line ends: the first sentence, as `cutlist.sentences` reads it (end punctuation, or a silence over 0.6 s);
- holds at least `--min-hold` seconds (default 1.5) and at most the pick's own length, ending at the latest pause that fits, so the pick is trimmed only from its end;
- starts within `--max-move` seconds (default 2) of `at`, at the nearest pause that leaves room, clear of the cutaways already placed.

A pick that cannot fit is refused by number and file name, with the reason, and left out; the exit status is then 1. `PLAN_DIR` gets `manifest.json` (the input with `cutaways` set, replacing any it had), `method.json` (a plain method, so the draft farm reads the folder) and `cutaways.json` (the settings, each placed cutaway with the words it covers and how far it moved from `at`, and each refused pick). `PLAN_DIR` inside any git tree is refused, and so is a `PLAN_DIR` whose files would overwrite the manifest or the picks.

## Converting

```sh
python3 -m rpresolve.manifestup OLD.json --out NEW.json
```

Writes the same cut as version 2: one source `main`, every span, clip and reframe as it was. Never in place; refused when `--out` exists, is the input, or lies inside a git working tree. There is no way back to version 1. From Python: `cutlist.to_v2(m)`, or `cutlist.build_manifest(..., version=2)`.

## Not yet

Reframing from several sources; a different `squeeze` or frame rate per source.
