# footage_index

Find footage by description on your own machine: "slow push-in on hands chopping herbs", "seagull in flight", "forest floor with backpacks". Everything runs locally; nothing leaves it. It can be served to Claude Code as an MCP server, `footage-recall`.

It sits beside `rpresolve` in `production/` and imports it by package name (`rpresolve.detect`, `rpresolve.vision`, `rpresolve.card`, `rpresolve.methods`). Run it from `production/`.

## What it stores

Under `data_dir` (default `~/.local/share/footage-index`; nothing is written inside this repo):

- **clips:** path, size, mtime, camera, log profile and colour space (`rpresolve.detect`), fps, size, duration, codec, a `client` flag (see `restricted_prefix`), status.
- **shots:** one keyframe every ~4 s (3 to 40 per clip) with its in and out seconds, a 384 px thumbnail (log footage shown through a lutlab CST to Rec.709), a motion cue, face count and largest face (`rpresolve.vision`), mean luma.
- **vec_shots:** a SigLIP 2 image embedding per keyframe (`google/siglip2-base-patch16-384`, Apache-2.0; sqlite-vec, 768-d).
- **captions / fts_captions:** a JSON caption on every 3rd keyframe from Qwen2.5-VL 7B through Ollama on loopback (Apache-2.0): subject, setting, action, shot size, time of day, light, tags (deduped, capped at 12). Frames darker than a mean luma of 0.03 get no caption. FTS5 indexes the fields except "unknown" ones. `recaption-fts` re-stores every caption under the current rules without the model.

- **speech / fts_speech:** the kept segments of the screened transcripts `vertcut transcribe` writes (`speech FOLDER` reads them; withheld text is a label and is never stored), searched by `say "words"`, which leaves restricted clips out unless given `--include-client`, like `find`.

Search fuses SigLIP text-to-image similarity with FTS over captions (reciprocal rank), then filters.

## Install

```bash
python3 -m venv ~/.venvs/footage
~/.venvs/footage/bin/python -m pip install -r production/footage_index/requirements.txt
ollama pull qwen2.5vl:7b          # captions; Ollama on 127.0.0.1:11434
```

`rpresolve` needs ffmpeg and ffprobe (see the repo's `requirements.txt` for the paths it reads). The CST step runs lutlab; `tools_python` names the interpreter that has the packages `lutlab` and `rpstills` need (default: the one running the indexer).

To serve it to Claude Code (not done for you):

```bash
claude mcp add --scope user footage-recall \
  --env PYTHONPATH="/path/to/this-repo/production" --env RP_PIPELINE_CONFIG="/path/to/pipeline-config.json" \
  -- ~/.venvs/footage/bin/python -m footage_index.server
```

## Run on one folder, no configuration

```bash
cd production
P=~/.venvs/footage/bin/python
$P -m footage_index --root /Volumes/Footage index [--only Shoots/harvest-day] [--limit N]   # metadata + keyframes, 6 lanes
$P -m footage_index --root /Volumes/Footage embed                                              # SigLIP
$P -m footage_index --root /Volumes/Footage caption [--limit N] [--every 3]                    # slow; leave it overnight
$P -m footage_index find "rocky coastline with waves" --fps-min 50 --sheet /tmp/sheet
$P -m footage_index stats
```

`--root DIR` (or `FOOTAGE_ROOT`) must come before the command and names the one folder to walk. Paths are stored relative to it.

## Configuration

Settings come, highest first, from an environment variable, the `footage_index` section of the JSON file named by `RP_PIPELINE_CONFIG`, then the default. Every key can be set in the environment as `FOOTAGE_<KEY>` in capitals (a few older names are kept: `FOOTAGE_DB`, `FOOTAGE_THUMBS`, `FOOTAGE_EDITS`, `FOOTAGE_TASTE`, `FOOTAGE_EVENTS`, `FOOTAGE_METHODS`, `OLLAMA_HOST_URL`, `FOOTAGE_ROOTS`). An unknown key in the file is an error. `config.example.json` shows all of them with placeholder paths.

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `~/.local/share/footage-index` | database, thumbnails, log, edit plans |
| `db`, `thumbs`, `log_file`, `edits_dir` | under `data_dir` | each can move on its own |
| `cache_dir` | `~/.cache/footage-index` | CST cubes (lutlab will not write inside a git tree) |
| `roots` | `[]` | list of `{name, mount, volume, catalog, include, skip_dirs}`; empty means the one `--root` folder |
| `skip_prefixes` | `["#recycle/"]` | relpath prefixes never indexed |
| `staging_prefix` | `""` | folder whose copies lose to the same take elsewhere |
| `film_prefixes` | `[]` | relpath prefixes of scanned film; their frames are captioned with a hint to describe only what is clear. Matched against the stored relpath, which for a later root starts `Name:` |
| `derived_prefix` | `[]` | one prefix or a list: folders inside a root that hold renders, exports and review copies. A draft (gate, story, edit, narrate) never takes a clip under one as a source, gated or not, even when every camera shot fails: the slot stays empty. Read at query time, so stored rows follow the setting. Naming such a folder as the shoot is explicit access. Ordinary search is unchanged. The `derived` profile from `rpresolve.detect` is handled separately, by the gate's colour states |
| `restricted_prefix` | `""` | one prefix, or in the file a list of them (`["Restricted/", "Lite/Restricted/"]`): clips under any get `client=1`. Every search, similarity, speech and clip lookup, and every draft's candidates, leave them out unless asked with `--include-client` (`include_client` on the MCP tools), or unless a draft names a restricted folder as its shoot. Both the saved flag and the current setting are read at query time, so a stale 0 never lets a restricted path through. A prefix matches the path inside its root (`Active/`, never `Work:Active/`) from its start, so a copy of a restricted folder kept elsewhere needs its own entry. Each index run raises the flag on rows the setting now covers; it never lowers one, so lifting a restriction is a deliberate edit of the database |
| `required_folder` | `""` | a folder the first root must contain, or `index` refuses (a wrong-mount guard) |
| `review_log` | `""` | JSON-lines log of picks from past reviews, used to rank variants |
| `taste_profile` | `""` | Markdown file of look preferences, used to rank variants |
| `methods_dir` | `production/edit-methods` | method files |
| `tools_python` | the running interpreter | Python for `rpstills` and lutlab subprocesses |
| `ollama_url`, `vlm` | `http://127.0.0.1:11434`, `qwen2.5vl:7b` | captioner |
| `siglip`, `siglip_device` | `google/siglip2-base-patch16-384`, `""` (mps if present, else cpu) | embedder |
| `slot_floor` | `0.10` | SigLIP cosine a slot's best match must clear |

**Roots.** Each entry has a `name`, a `mount` (where this machine reads), an optional `volume` (the path Resolve and the plans name; default the mount, or `/Volumes/<name>` for a named root), an optional `catalog` (a tab-separated file of path, bytes, mtime; a root without one is walked live; a missing, empty, cut-off or malformed one stops `index` before anything changes), `include` (subtrees to keep) and `skip_dirs` (a case-insensitive regex that drops any folder it matches). The first root keeps bare relpaths; the others are stored `<name>:<path>`. Every configured root must be mounted or `index` stops.

## Moving folders, migration, card records

- **Clip key.** `clips.clip_key` survives a move: `card:<CAM>-<id6>/<stem>` when the clip sits in a card folder (from the record beside it, `rpresolve.card.load`, else the folder name), else `file:<bytes>:<lowercase name>`. A full `index` re-points a row whose path is gone to the one new path with the same key, keeping its shots, vectors and captions; only a key that matches nothing is pruned. Several candidates on either side are never guessed.
- **Failed stages:** `caption` checks that the configured model is on the endpoint before sending any frame, and stops with a nonzero exit when it is not. A run where any frame fails also exits nonzero after saving the others. Its log names shot ids and the error type, never a media path.
- **Root entries** are checked: an unknown key (a misspelt `include` would widen the root), an empty mount, a non-list `include` or a `skip_dirs` that is not a regular expression is refused. `project` checks the config's `footage_index` block before any step writes, and passes the config it loaded to every child process.
- **Copies and moves:** a same-name, same-size copy is dropped only when both carry the same checksum (catalog rows); an unhashed pair keeps both, since equal names and byte counts can hold different pictures. A move keyed only on bytes and name is re-pointed only after the duration probe confirms it. `index --card` applies the root's `include` and `skip_dirs` to each card path, as the weekly run does.
- **Links and junk folders:** the live walk skips links to files (broken ones too) and the folders a catalog skips: `#recycle`, `.Trashes`, `.Spotlight-V100`, `.fseventsd`, `.git`, `node_modules`, `.local-build`, `ResolveCache`.
- **Incomplete scans.** A full `index` re-points and prunes only after a complete scan. It exits nonzero, changing nothing, when a folder or video under a live-walked root cannot be read, when a root's `include` subtree is missing, or when a root with 20 or more indexed clips now finds fewer than 80% of them (`--allow-shrink` accepts a deliberate clean-up). A dropped shot's thumbnail is deleted only after the drop commits, and never while a shot still names the file.
- **Capture time.** `clips.captured_at` is when the take started, in seconds since the epoch, as the camera recorded it, and `clips.captured_from` says where it was read: `container` (the file's `creation_time` tag, through ffprobe) or `name` (a time the camera wrote into the file name: `DJI_YYYYMMDDHHMMSS_nnnn`, or `roll_MMDDHHMM_clip`, which has no year and takes the year of the file's mtime, the year before or the year after, whichever puts the take nearest it; digits that are no date give no time). A file ffprobe cannot read at all, or that times out, gets no capture time, not its name's, so a later `capture-times` reads it again. A file's mtime is not used as the time: a copy resets it. `index` stores both for every clip it samples. A read-write open adds the two columns to an older database; a read-only open of one still works, with no capture times. **`capture-times [--prefix P] [--apply]`** fills them for clips already indexed whose file can be reached; a dry run prints counts by source and writes nothing, and `--apply` backs the database up first, writes only clips that have none, and restores the backup if the clip, shot or caption counts move. A name's time is the camera's wall clock and a container's is UTC, so two cameras read from different sources can sit hours apart.
- **`rekey [--apply]`** re-derives every key from the records now on disk; a dry run prints counts and writes nothing. `--apply` backs the database up first and restores it if the counts move. **`migrate`** does the same for a database that predates `clip_key`; `index` refuses an unmigrated one.
- **`refresh-squeeze [--apply] [--backup PATH]`** compares each done clip's stored thumbnail stretch (thumbnail aspect over coded aspect; BRAW's size from `braw2ppm`) with its current squeeze answer. A clip whose answer is above 1 and whose thumbnails are plain (or drawn at a different factor) is redrawn desqueezed, in place, at the same keyframes, and its shots re-embedded; a clip recorded as 1 over thumbnails drawn at its 1.5x file tag is redrawn plain. Stretch that no answer explains is reported `unexplained` and left alone, as are sources whose aspect cannot be judged (rotated, no thumbnail: `skipped`). Captions, shots and times are never touched; `--apply` backs the db up and restores it if the clip, shot or caption counts move.
- **`index --card PATH`** indexes, embeds and captions one card folder under any root (no prune, no re-point). Without Ollama it says so, exits 0, and leaves the card indexed and embedded. It exits non-zero, after captioning, when a folder or video could not be read, a clip could not be sampled, or a shot is left without a vector.
- **`cameras`** prints the distinct camera strings per card folder as JSON; it writes nothing.
- **Decode route.** A keyframe tries hardware decode for 60 s, then software for 300 s. A clip that fails both routes on three keyframes in a row gets `status='undecodable'` and the last ffmpeg line in `error`; `index --retry-errors` tries again. A clip whose file is gone when a keyframe fails, or was gone for the probe, gets `status='error'` instead, and every run tries it again.
- **Squeezed footage.** `sample.desqueeze_factor(path)` above 1 stretches the width before the 384 px scale, so thumbnails and embeddings see the picture as shot.

Every phase resumes: a clip is resampled only when its key (sha256 when the catalog has it, else size and mtime) changes; `embed` and `caption` fill only what is missing. A full `index` exits 3 when it finished but could not sample some clips; any other nonzero exit means it stopped. `embed` counts the shots still without a vector and exits non-zero when there are any.

## Edit methods against a shoot

```bash
$P -m footage_index shoot   Shoots/harvest-day                 # context tags, 0-1 strength, evidence
$P -m footage_index methods Shoots/harvest-day [--sheet DIR]   # top 3 methods, 4 slot thumbnails each
$P -m footage_index plan    <method-id> Shoots/harvest-day [--music PATH]
$P -m footage_index plan    <method-id> Shoots/harvest-day --swap 4      # lettered sheet of slot 4's top 5
$P -m footage_index plan    <method-id> Shoots/harvest-day --swap 4 B    # put B in slot 4
$P -m footage_index plan    --variants [N] Shoots/harvest-day            # N drafts (6)
```

A shoot is a relpath prefix. `shoot` scores travel, event, outdoor, people, food, night, motion, portrait and nature from SigLIP text probes, faces, motion, luma, the fps mix and captions; profiles are cached in the database. Methods are the toolkit's `production/edit-methods/*.json`; a method scores 0.6 x its `fits` tags' mean strength + 0.4 x the share of its slots whose best in-shoot match clears `slot_floor`. `plan` fills each slot from the shoot's own vectors, never reuses a take unless `rules.reuse`, needs at least fps/speed for slow slots, trims to the slot's seconds centred on the keyframe window, and swaps a `low res/` handoff for its full-res sibling. A take with three or more transcribed words in the index is left out, because a method plan is picture only; `fills.json` lists it under `speech.left_out`, and says so when the shoot has no transcripts to tell by. It writes `fills.json`, and `manifest.json` through `rpresolve.methods.to_manifest`, to `<edits_dir>/<shoot>-<method>/`. Where a method id goes, `plan`, `slots-sheet`, `compose` and the `plan_edit` MCP tool also take the path to a method `.json`, such as a `decon recipe` of a reference video; the folder is named by that file's own `id`. Checked on a recipe of one finished 12-slot draft against the live index: 12 fills, `fills.json` and `manifest.json` written. `--variants N` writes N complete plans to `<edits_dir>/<shoot>-variants/vK-<method>/` plus a ranked `variants.json`; they differ in method, look, pacing and fills (no two share more than half their slots). Ranking adds 0.1 x the share of takes picked in the review log and 0.05 for a look that won in the taste profile or the log.

**Contact sheets.** `sheet --prefix PREFIX --out DIR [--skip SUBSTR ...] [--per-clip 6] [--cols 8] [--rows 6] [--exclude FILE]` tiles every clip under a prefix onto `DIR/sheet-NN.jpg`, each cell labelled with the clip's file stem, second, motion cue, source fps and the gate's flags (`soft`, `dark`, `blown`, `smear`). A take or shot in the exclude file gets a red border. `DIR/sheets.json` maps "sheet 3, row 2, col 5" to a source and a time. It reads the index only.

### Quality gate, trim, variants

`plan` fills only from shots that pass a per-shoot gate, computed from the stored thumbnails, motion, luma and vectors (nothing is written to the database). A shot is rejected, with one reason, only when it is `excluded`, `copy` (same take, same second, another folder), `other_state`, `dark` or `blown` (luma outside 0.10 to 0.90) or `mostly_black`. Four more rules are judged against the shoot's own spread, so they would fail a fixed share of any shoot however well it was shot; they flag a shot and never remove it: `soft` (Laplacian variance below the shoot's 35th percentile), `motion` (above the 92nd), `keeper` (SigLIP "good photo" minus the worst of four "bad photo" probes, z-scored, not above -0.3) and `sideways`. A flagged shot passes and has its own rows on the gate sheet. Two of the flags, `motion` and `keeper` (`PUSH` in `gate.py`), also act on an automatic pick: such a shot loses 1.0 from its base score and `plan` and `story` take it only when no other shot fits the slot, since a score penalty alone put a flagged shot in 69 of 594 slots on nine shoots. `soft` and `sideways` only label: an action camera is a little soft and is often mounted turned, and a blurred frame usually fails `keeper` as well, which is then the flag it carries. Before 2026-12-08 the four rejected, and the gate passed about a third of the unique shots of every shoot measured (25 shoots, 30 to 43 percent in 21 of them). The thresholds are constants at the top of `gate.py`, tuned on one shoot; read `gate --sheet` on every new shoot before trusting them. `gate PREFIX [--json] [--sheet DIR] [--state NAME]` shows it.

Every command that applies the gate says what it held back, in its printed output and in its result (`"gate"` in `fills.json`, in each `variants.json` entry, in `story.json` and on beat 1 of `picks.json`): `{"considered", "passed", "dropped": {reason: count}, "flagged": {flag: count}, "warning"}`, printed as `P of N shots pass the gate`, a `dropped:` line by reason, a `flagged, still offered:` line, and a `warning:` line. The warning comes when the frame rules (dark, blown, mostly black) pass under half the shots they judged, copies and other colour states aside; it says to read `gate PREFIX --sheet DIR` before trusting the passes. The thresholds are not retuned from these counts.

- **One colour state per plan.** Renders (exports, transcodes, handoff copies) are state `graded`, a proxy is `proxy`, anything else is `original:<camera>/<profile>/<colour space>`. A plan uses `--state` if given, else the state with the most gated shots.
- **Take identity.** The camera's own id in the file name, so copies in other folders are one take; a clip without one is grouped by `same_take`.
- **`<edits_dir>/<shoot>-exclude.json`**: `{"shots": [shot ids], "takes": [take ids or relpaths]}`. Listed shots and takes never pass. Any other key (except `why`, a note for a person) makes the gate raise, naming the file and key. `--no-gate` is the one opt-out.
- **`check PREFIX PLAN_DIR [...]`** reads each folder's `manifest.json` and exits 1, one line per span, when a span uses an excluded take or overlaps an excluded shot, or opens a `scale-window` or `crop-window` over a previous take with less than the window's plate left. A folder it cannot read is a `not checked` line. `check PREFIX --shotlist FILE` takes a hand-written `{"shots": [{"name", "source", "in", "out"}]}`. Run it on every plan folder before a draft or a build.
- **Trim.** In and out come from a motion curve around the keyframe (ffmpeg, 12 fps, 160 px wide). A burst centres on the highest motion peak under 0.07; a hold opens on the stillest frame. `--beats beats.json` or `--notes notes.json` lays slots on a beat grid. `--trim centre` forces the centred trim.
- **Per-slot sheets.** For methods of ten slots or fewer, `slots-sheet METHOD PREFIX` makes a lettered sheet per slot with its key sealed beside it, and `compose METHOD PREFIX PICKS.json` (`{"1": "B", "2": "A"}`) writes the chosen plan once. `--variant vK` or `--plan-dir PATH` acts on a variants plan.
- **Minors.** Each plan folder gets `minors.jpg`, every pick ordered by a SigLIP "young child" minus "adult" probe, for a person to read. The probe only ranks; it never clears a shot.

### Camera movement and screen direction

The stored motion cue is one number with no direction. `motion.shot(row)` reads about a second around a shot's keyframe (the trim curve's own decode, 160 x 90 grey at 12 fps) and returns the move in the method format's words, the way the picture moves, and the numbers behind both. It is a library call and nothing is stored in the database. `story` is its one user: `motion.direction_term(a, b)` is a term of the story's join score (see below).

```python
from footage_index import motion
a = motion.shot({"relpath": "Shoots/harvest-day/A001.mov", "duration": 12.0, "t": 6.0})
# {"move": "pan", "class": "pan", "direction": "left", "confidence": 0.75,
#  "pan": -0.20, "tilt": 0.0, "zoom": 0.0, "shake": 0.0002}
motion.direction_term(a, b)   # 1.0 the same direction, 0.0 opposed, 0.6 when either rests; None when either is unmeasured
```

- **How.** Each frame is matched to a key frame by phase correlation in numpy: a Hann window, the whitened spectrum under a Gaussian weight, and a Gaussian through the peak for the fraction of a pixel (0.03 px median error on synthetic shifts, against 0.15 px for a parabola on the bare peak). A 3 x 3 grid of half-frame tiles votes. The zoom is the median slope of tile shift on tile position, read across and down the frame and believed only when the two agree; the shift is the median of what is left. So a figure crossing a locked frame, or outweighing the wall behind it, does not move the reading. When fewer than five tiles agree (a whip pan, a picture with no texture) the whole picture's shift is used and the zoom is unknown.
- **Why tiles for the zoom.** On synthetic zooms of 0.5 to 5 percent between two frames the tile fit read the scale within 0.002. A log-polar correlation of the same frames was off by 0.004 to 0.02: at this size one of its radial bins is about 3 percent of scale.
- **Numbers.** `pan` and `tilt` are shares of the frame a second as the picture moves (right and down positive), `zoom` is log scale a second, `shake` is the RMS of each step's shift less its 5-step running mean as a share of the width, and `confidence` is the share of the picture that agreed.
- **Words.** The fastest of the moves that clear their own line names the shot: `pan` or `tilt` at 0.1 of the frame a second, a zoom at 0.04 (`push-in`; `forward` from 0.07, the camera travelling). A move that covers less than 1.5 times the shake each step is the hand, not a move: `handheld` when the shake reaches 0.0025, else `static`. The vocabulary has no pull and one tilt word, so `class` keeps `pull` and `tilt` apart from `move` (`static`, `tilt-up`), as `rpresolve.decon_moves` does. `direction` is the way the picture moves (`left`, `right`, `up`, `down`, `in`, `out`), so a camera panning right reads `left`.
- **None.** The file is offline, ffmpeg cannot read it (it has no BRAW decoder) or does not come back, or the confidence is under 0.4.
- **Cache.** `motion-cache/` beside the database holds the numbers before any threshold, so a changed constant needs no second decode.

Every constant is a starting value at the top of `motion.py`. What they were read on: 410 gated shots from nine of the author's shoots (phone, action camera, gimbal, mirrorless), two of the shoots used to set the constants and seven held back. A known pan of 0.2 of the frame a second and a known zoom of 0.14 a second, drawn on one real frame of each shot, came back with the right class and direction on all 410 (the pan within 0.001, the zoom within 0.008); a slower zoom of 0.048 on 403. Of the shots whose stored motion cue was under 0.005, all 38 read `static`. By eye, on three frames a shot with the class hidden: `static` 18 of 20, `handheld` 16 of 19, `pan` 19 of 25, and too few of the rest to give a rate (`tilt` 3 of 6, `forward` 8 of 15, `pull` 1 of 5, `push-in` 0 of 3), with the caution that three frames hide a slow zoom: a brute-force pixel alignment found the zoom real in one `push-in`, two `pull` and three `forward` shots the eye had called still.

Where it is wrong, and it reads the picture, never the camera:

- A camera following a runner reads the background sliding the other way, and often reads nothing: the confidence falls under 0.4 when subject and background split the frame (7 of 20 unread shots were plain pans to the eye).
- A zoom read during a pan is not to be trusted: 2 of 5 `pull` calls were fast pans with a subject in them.
- Water and wind put shake into a locked shot (waves behind a bird read `handheld`).
- A body-worn camera with arms or a paddle in frame reads as pans and tilts.
- A walk on a gimbal reads `forward` at any speed over 0.07, and a slow push-in and a slow walk are told apart by speed alone.
- Falling snow and BRAW were not tested: no sampled shot that could be decoded had snow in it, and ffmpeg reads no BRAW.

Cost on an Apple laptop: about 10 ms of numpy a shot, and the decode, 0.5 to 1.3 s a shot through the hardware decoder (eight shots, 4K and 6K) or 3 to 4 s for 6K HEVC in software. 22 percent of the sampled shots could not be read at all (11 percent BRAW, 10 percent files the index named that were no longer on disk).

## A cut profile from finished videos

```bash
$P -m footage_index.hand my-cuts /path/reel-a.mp4 /path/reel-a-vertical.mp4 /path/reel-b.mp4 \
   [--groups groups.json] [--source Shoots/harvest-day] [--no-vectors] [--backend scdet]
```

`hand.py` measures how finished pieces were cut and writes `<data_dir>/cut-profiles/<name>.json` (frames go beside it in `<name>/`; nothing is written to the database or this repo). Per piece it takes the cut list from `rpresolve.shots` as `decon recipe` runs it, then three frames a shot: the first and last frame clear of its cuts, and the middle.

- **Pacing.** `slot_s` is the median shot length per energy class (`quiet`, `even`, `kinetic`, from the share of shots that move), with how many groups, pieces and shots stand behind each; `first_x`, `last_x` and `close_x` are the first shot, the last shot and close shots as multiples of a piece's median; `min_shot_s` is the shortest shot and the 5th percentile; `pace` says whether pieces speed up and where the fastest run of five shots sits.
- **Joins.** For every cut, the frame before against the frame after on eye position, hue, luma, warmth, line, shot scale and the SigLIP vector. A number means something only against a null, so each term is compared with pairs of frames from the same piece taken at random (`join.random`) and taken two or three shots on (`join.near`): `alike` is the chance a real join is more alike than a null pair, with an interval over resampled groups, and `direction` is `alike`, `unlike` or `none` (`too few` under five groups, where the interval is narrower than the truth). A term whose interval holds 0.5 is not something the editor chooses joins on. `spans` gives the luma and warmth differences of real joins beside those of random pairs, and `scale_step` how often a cut holds the scale, moves one class, or two.
- **Groups.** Drafts, versions and reframes of one piece are one group (`--groups`, a JSON file of `{video path: label}`); a group counts once in every interval. A piece with fewer than three cuts is listed under `left_out`.
- **Source.** With `--source PREFIX`, each shot's middle frame is matched to the nearest keyframe of that shoot (renders under the prefix are never matched, since a finished piece is often indexed beside its footage). Each piece then gains `source`: how many of its picks the gate would have passed and why it would have refused the others, per measure the chance a picked take scores over an unpicked one, and whether the cut keeps capture order.

Three limits to read before using a profile. The dissolve pass calls slow handheld motion a dissolve; a dissolve whose two sides are the same picture is joined back into one shot, which needs the vectors, so `--no-vectors` reads cuts only. A cut between two frames of one take is counted as a jump and left out of the joins, and `drift` counts the shots whose first, middle and last frame are not one picture: a cut the detector missed (it misses some between handheld shots of one place) or a take that travels, so look at those before trusting the shot lengths. And a profile describes what was accepted: a piece drafted from an edit method and approved by a person repeats that method's slot lengths, so learn hand-cut pieces and machine drafts as two profiles and treat only the first as a taste.

## A story from silent footage

```bash
$P -m footage_index story Shoots/harvest-day [--state NAME] [--json]        # scenes, six shapes, a mode, lettered options
$P -m footage_index story Shoots/harvest-day --pick A [--slots 8] [--music PATH] [--state NAME] [--trim motion|centre]   # plan option A
$P -m footage_index story Shoots/harvest-day Cards/river-walk [--pick A]    # several folders, read as one shoot
$P -m footage_index story Shoots/harvest-day --no-moves                     # joins without camera movement: nothing is decoded
```

`story PREFIX` reads one shoot's pictures, with no speech, and reports which story shapes the footage could carry. It works on the shots that pass the gate in every camera-original colour state, each state gated against its own statistics, with one copy of each take; a proxy comes in only for a take that has no original, and a render (an export, a finished edit under the prefix) never does while the shoot has a camera original; a shoot with no original at all is read from what it has. Every shot left out is counted under a reason. The first line says how many shots each state gave. `--state NAME` keeps to one state, as `plan` does. It writes nothing to the database. Under 12 passing shots it tests nothing and says so, and a prefix that matches no clip is an error. `--json` adds the whole result as JSON.

- **Scenes.** Takes are put in order and split into scenes at a pause of 300 s or more that is longer than the shoot's median pause, or at a change of picture larger than the shoot's median change. The clock is `capture` when at least nine takes in ten have a stored capture time (run `capture-times` on an older index). Otherwise it is `file times`, the files' own times, when nine takes in ten have a camera original as their earliest copy and under 5 percent of takes start before the one before them ended: one camera cannot overlap itself, and files copied in one session do. Otherwise it is `names`: file-name order, pauses unknown. A scene of one take joins the neighbour it looks more like, and there are at most 24 scenes.
- **Six shapes,** each with a 0 to 1 strength and a sentence of evidence. Four are *found*: `journey` (the pictures drift steadily from scene to scene), `approach` (the framing moves from wide to close, or back), `day-arc` (the light rises to one scene and falls away, or the reverse) and `transformation` (a before and an after in light, colour, warmth or contrast). A found shape has strength only when at most 24 of 2000 shuffled scene orders do as well as the shoot's own order and its effect clears a floor. `day-arc` is not tested with clock `names`. Two are *built*: `return` (a late scene looks like an early one) and `parallel` (two kinds of picture take turns). The footage holds the material for a built shape and an editor would have to impose it; the shoot's order does not show it. `found` in the result is true only when a found shape has strength. A shape that could not be tested says why (`untested: 5 scenes, needs 6`).
- **Mode.** Energy is `quiet`, `even` or `kinetic`, from the share of moving shots and the median take length. It sets how long a slot runs: 3.5, 2.2 or 1.2 s, times 1.4 for the first and last slot and times 0.8 for a close shot. Tone is `warm`, `stark` or `plain`, from the thumbnails' colour. Tone is reported and changes nothing in the plan.
- **Options.** Lettered A, B and on: found shapes by strength, then built shapes of strength 0.5 or more, then `order`, the shoot in order with the best joins, which says so when no story shape was found. Each option has a one-line story and a strip of the shots it would use. Shapes that play the scenes in the same order can lay the same shots; an option that repeats a stronger one's cut is not offered and is listed under `skipped` as `same cut as A`. Two shots whose pictures are near-copies (cosine 0.93 or more) never score as a good join. A recurring picture seen in three or more scenes is reported as `thread`, for a person to look at; it never drives the order.
- **Several folders.** A project often sits in card folders that share no parent. `story PREFIX PREFIX ...` reads them as one shoot: one gate per colour state over all of them, one clock, one set of scenes. The first line names the folders and the lines under it say how many gated shots each gave (`prefixes` in the result, which a single folder has too). Every folder's exclude list holds over the whole pool. The output folders are named from the first prefix, the count and six hex digits of the whole list (`harvest-day-and-1-more-3f9a1c-story`), so two lists that start with the same folder do not write over each other, and `fills.json` names the first folder as `shoot` and all of them as `shoots`. Give `--pick` the same folders as the run that offered the letter. `check` and `plan --swap` still take one prefix: `check` judges a plan against that folder's exclude list, so run it once for each folder, and a swap draws candidates from the one folder it is given. Takes are told apart by the camera's id in the file name, as everywhere in the gate, so two cards whose counters overlap (`P1000001` on both) can lose shots as copies of each other: read the per-folder counts.
- **Camera movement in the joins.** How well one shot follows another is scored on eye position, shot scale, colour and line, and on the camera's movement where it can be read: two shots that move the same way join better than two that rest (0.6), and two that move opposite ways join worst. The term counts only when both shots were measured (`motion.shot`, above); an offline file, a raw file ffmpeg cannot decode or a low-confidence read drops it and the join is scored on the rest, exactly as before. Only the order search's candidates are decoded (the best shot of each scene's offered takes, a few dozen), once a run, four at a time, and the numbers are cached beside the database, so a second run decodes nothing. The line `camera movement read on N of M candidate shots` (`moves` in the result) says how far it got. Its weight, 0.13 of a join, is a starting value read on no shoot. A turn of direction never counts as a contrast at a scene boundary. In a plan, a slot's `move` is the measured word (`pan`, `forward`, ...) where the shot was measured, else `handheld` or `static` from the stored motion cue. `--no-moves` (`moves=False` in the library and the MCP tools) leaves all of it out.
- **Files.** `<edits_dir>/<shoot>-story/` gets `scene-NN.jpg` (up to six shots of each scene), `option-<letter>.jpg` (the option's picks in order) and `story.json` (the whole result, with each option's shot ids). A new run replaces the last run's sheets.
- **Pick and plan.** Read the sheets, then run `story PREFIX --pick LETTER` (a shape name works too). It writes a generated method, `story-<shape>`, and its plan to `<edits_dir>/<shoot>-story-<shape>/`: `method.json`, `fills.json`, `manifest.json` and `minors.jpg`. The plan has eight slots unless `--slots` says otherwise (four at least, and never more than the takes on offer), cuts only, no look and no beat grid. Each scene offers the best shot of its three best takes, or of more when that cannot fill the slots, so a shoot of one scene is still laid in order; no take is used twice. `fills.json` says `"state": "mixed"` when the cut draws on more than one colour state, and a swap on such a plan draws from the state `plan` would choose. A pick that was not offered exits 1 and names the options that were. `check` and the draft renderer take the folder as they take any plan, and `plan <that folder>/method.json PREFIX --swap N` swaps a slot.
- **MCP.** `find_story` and `plan_story` do the same from a Claude Code session; both take `prefix`, or `prefixes` (a list) for several folders, and `moves`. The agent reads the sheets and may rewrite an option's one-line story. A person picks the letter.

**Limits.** The constants at the top of `story.py` and `look.py` are starting values. The scene split, the clock's overlap bar, the near-copy bar and the tone, return, thread and scale-agreement values were moved after one read of ten real shoots; the rest have been read on none. Read the sheets before trusting a strength. The tool measures pictures and knows nothing of what they mean: a drift in the pictures may or may not be a change of place, and a rise in the light may or may not be the day passing. Shot scale comes from the captions, then from faces, then from a SigLIP size probe; where the probe agrees with under 60 percent of the captions or cannot tell sizes apart, `approach` is untested, and with fewer than ten captions the probe is unchecked and the evidence says so. Which way the subject moves is not read, and the camera's movement is read only as far as `motion.py` reads it (its limits are listed above): it weighs on the joins and never on a shape. The four order tests share a 5 percent false-alarm budget, and the test suite holds synthetic shoots with no structure to that rate. A person picks the option.

## Written lines over footage

`narrate` puts a short text on screen over shots from one shoot, a line a shot. A person chooses the words and writes a picture brief for each line; the tool does the searching, the timing, the text and the render. A piece is a folder holding `lines.md`, one beat a row, `LINE | PICTURE BRIEF | RELATION`:

```
The boats were pulled up above the line of the tide. | wide and low: boats on a beach
Nobody was in a hurry. | an empty road at noon | relay
- | gulls lifting off the water
Not even the weather. | =
```

A line of `-` is a shot with no words (3 s). A brief of `=` holds the previous shot under this line, so one long take can carry two lines. The relation is optional and is for the person writing: `anchor` (the line fixes what a loose picture means), `relay` (each supplies what the other lacks), `additive` (one adds to the other), `picture` (the picture carries the beat) or `literal: why` (the picture shows what the line names, which needs its reason). Makers of poetry films warn against the last: a brief that names a mood, a gesture or a contrast serves a line better than one that names its nouns.

```
$P -m footage_index narrate find pieces/sea --prefix Shoots/coast-trip [--k 3] [--no-gate]   # picks.json and sheet.jpg: candidates A, B, C a beat
$P -m footage_index narrate render pieces/sea [--tag 1] [--font F.ttf] [--lut L.cube] [--size 62] [--music M.wav] [--place]   # the 9:16 draft, a voice guide, an .srt, a check sheet
$P -m footage_index narrate voice pieces/sea take.wav                            # retime the beats to a read of the lines
$P -m footage_index narrate manifest pieces/sea [--fps 30] [--music M.wav]       # manifest.json for an editor timeline, captions.srt
```

- **find** searches the shoot once a brief and offers, a beat, up to k shots that pass the quality gate and then up to k it failed, each of those marked `GATE: reason` on the sheet and `"gated"` in `picks.json`, so the person choosing by eye sees what the gate withheld. The gate is read per camera (story's pool), so a second camera's shots are judged against their own and are not held back as another colour state. A shot on the shoot's exclude list is never offered. The default pick is a pass whenever the beat has one. `--strict-gate` (`strict_gate` in `narrate_find`) offers passes only; `--no-gate` does not read the gate and marks nothing. The counts print first. A clip too short for its line is not offered, and a clip that is one beat's first candidate is not offered to a later beat. It then sets each beat's pick with its neighbour in view (`*` in the listing and on the sheet): the best-ranked candidate, unless it repeats the last shot's scale, is nearly the same picture as the last shot, reuses a take, or opens the piece on something other than a wide. To change a shot, set that beat's `"pick"` in `picks.json` (0 is A).
- **Timing.** A line holds for its length at 13 characters a second (two seconds at least), plus 0.6 s, plus 0.7 s where it ends a sentence and 1.2 s after the last line.
- **render** refuses, naming the beat, when a take is used twice, a clip is shorter than its line needs, or the text will not fit the safe zone (270 px clear at the top, 670 at the bottom, 65 at the sides of 1080 x 1920). Each line is wrapped so no word sits alone on its last row, appears 0.3 s after the cut so the picture arrives first, and gets a dark band behind it, the width of the frame and feathered above and below, scaled to the brightness of the graded frame under it. Where that part of the frame is busy (a wide spread of brightness at three points of the hold), the frame is also blurred there. The sound is the camera's, levelled; `--music` lays a track under it, lower again under a read. `--size` sets the type size in pixels, and the rows and wrap follow. The lines are also written as an `.srt` with each beat's times. A pick may carry its own `"lut"` and `"full_range": true` (a log clip recorded full range), and `"x"` from 0 to 1 to place the 9:16 crop when the subject is off centre (0.5, the centre, when absent). A beat may carry `"text"`: `high`, `centre` or `low`, where its line sits in the safe zone, to keep words off the subject; `--place` puts every beat that does not say where its frame is calmest. The crop is not carried into the manifest: frame the timeline with the editor's own tools.
- **voice** finds the pauses in a recording of the lines read aloud. The longest pauses are taken as the line breaks, each cut falls in the middle of its pause, and the next render puts the read over the camera sound. Leave a clear pause between lines. Read only the lines: a shot with no words gets its three seconds of silence spliced into a copy of the take (`voice.wav` in the piece), so the read need not wait for it.
- **manifest** writes the piece as a cut manifest, a span a beat at the draft's own times, which the Resolve server's `assemble_timeline` builds as a 1080 x 1920 `[auto]` timeline with each shot's camera sound. A read (and music under it) is mixed to `bed.wav` and named as the bed; music alone is named as it is. The lines go to `captions.srt`, for the editor's own subtitle import. It grades nothing.
- **Read first.** Record the read before the picture is settled, and start it inside the first two seconds: speech early holds viewers better than words on screen do.
- **Limits.** The numbers are starting values from two pieces made by hand. The blur and patch thresholds are guesses: look at the check sheet. The pick order is greedy, first beat to last. It needs `ffmpeg` and `ffprobe` on the path. It does not choose the words, write the briefs or publish anything, The MCP server has the same four as `narrate_find`, `narrate_render`, `narrate_voice` and `narrate_manifest`.

## Scheduling

`run-weekly.sh` runs index, embed and caption in turn; schedule it with cron or launchd. It reads `FOOTAGE_PYTHON`, `FOOTAGE_LOG` and the configuration above.

## Tests

```bash
cd production && python -m pytest -q footage_index/tests
```

The tests build synthetic clips and stub the models; no footage, no GPU and no network. CI runs them.

## Privacy

Thumbnails, captions and the database describe your footage. Keep `data_dir` out of git, shared documents and cloud sessions. The captioner is told not to name people.
