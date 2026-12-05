# footage_index

Find footage by description on your own machine: "slow push-in on hands chopping herbs", "seagull in flight", "forest floor with backpacks". Everything runs locally; nothing leaves it. It can be served to Claude Code as an MCP server, `footage-recall`.

It sits beside `rpresolve` in `production/` and imports it by package name (`rpresolve.detect`, `rpresolve.vision`, `rpresolve.card`, `rpresolve.methods`). Run it from `production/`.

## What it stores

Under `data_dir` (default `~/.local/share/footage-index`; nothing is written inside this repo):

- **clips:** path, size, mtime, camera, log profile and colour space (`rpresolve.detect`), fps, size, duration, codec, a `client` flag (see `restricted_prefix`), status.
- **shots:** one keyframe every ~4 s (3 to 40 per clip) with its in and out seconds, a 384 px thumbnail (log footage shown through a lutlab CST to Rec.709), a motion cue, face count and largest face (`rpresolve.vision`), mean luma.
- **vec_shots:** a SigLIP 2 image embedding per keyframe (`google/siglip2-base-patch16-384`, Apache-2.0; sqlite-vec, 768-d).
- **captions / fts_captions:** a JSON caption on every 3rd keyframe from Qwen2.5-VL 7B through Ollama on loopback (Apache-2.0): subject, setting, action, shot size, time of day, light, tags (deduped, capped at 12). Frames darker than a mean luma of 0.03 get no caption. FTS5 indexes the fields except "unknown" ones. `recaption-fts` re-stores every caption under the current rules without the model.

- **speech / fts_speech:** the kept segments of the screened transcripts `vertcut transcribe` writes (`speech FOLDER` reads them; withheld text is a label and is never stored), searched by `say "words"`, which takes `--no-client` like `find`.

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
| `restricted_prefix` | `""` | one prefix, or in the file a list of them (`["Restricted/", "Lite/Restricted/"]`): clips under any get `client=1`; `find --no-client` leaves them out. A prefix matches from the start of the path, so a copy of a restricted folder kept elsewhere needs its own entry. The flag is set when a clip is first indexed, re-sampled or re-pointed; a row already in the database keeps the flag it has |
| `required_folder` | `""` | a folder the first root must contain, or `index` refuses (a wrong-mount guard) |
| `review_log` | `""` | JSON-lines log of picks from past reviews, used to rank variants |
| `taste_profile` | `""` | Markdown file of look preferences, used to rank variants |
| `methods_dir` | `production/edit-methods` | method files |
| `tools_python` | the running interpreter | Python for `rpstills` and lutlab subprocesses |
| `ollama_url`, `vlm` | `http://127.0.0.1:11434`, `qwen2.5vl:7b` | captioner |
| `siglip`, `siglip_device` | `google/siglip2-base-patch16-384`, `""` (mps if present, else cpu) | embedder |
| `slot_floor` | `0.10` | SigLIP cosine a slot's best match must clear |

**Roots.** Each entry has a `name`, a `mount` (where this machine reads), an optional `volume` (the path Resolve and the plans name; default the mount, or `/Volumes/<name>` for a named root), an optional `catalog` (a tab-separated file of path, bytes, mtime; a root without one is walked live), `include` (subtrees to keep) and `skip_dirs` (a case-insensitive regex that drops any folder it matches). The first root keeps bare relpaths; the others are stored `<name>:<path>`. Every configured root must be mounted or `index` stops.

## Moving folders, migration, card records

- **Clip key.** `clips.clip_key` survives a move: `card:<CAM>-<id6>/<stem>` when the clip sits in a card folder (from the record beside it, `rpresolve.card.load`, else the folder name), else `file:<bytes>:<lowercase name>`. A full `index` re-points a row whose path is gone to the one new path with the same key, keeping its shots, vectors and captions; only a key that matches nothing is pruned. Several candidates on either side are never guessed.
- **`rekey [--apply]`** re-derives every key from the records now on disk; a dry run prints counts and writes nothing. `--apply` backs the database up first and restores it if the counts move. **`migrate`** does the same for a database that predates `clip_key`; `index` refuses an unmigrated one.
- **`refresh-squeeze [--apply] [--backup PATH]`** compares each done clip's stored thumbnail stretch (thumbnail aspect over coded aspect; BRAW's size from `braw2ppm`) with its current squeeze answer. A clip whose answer is above 1 and whose thumbnails are plain (or drawn at a different factor) is redrawn desqueezed, in place, at the same keyframes, and its shots re-embedded; a clip recorded as 1 over thumbnails drawn at its 1.5x file tag is redrawn plain. Stretch that no answer explains is reported `unexplained` and left alone, as are sources whose aspect cannot be judged (rotated, no thumbnail: `skipped`). Captions, shots and times are never touched; `--apply` backs the db up and restores it if the clip, shot or caption counts move.
- **`index --card PATH`** indexes, embeds and captions one card folder under any root (no prune, no re-point). Without Ollama it says so, exits 0, and leaves the card indexed and embedded.
- **`cameras`** prints the distinct camera strings per card folder as JSON; it writes nothing.
- **Decode route.** A keyframe tries hardware decode for 60 s, then software for 300 s. A clip that fails both routes on three keyframes in a row gets `status='undecodable'` and the last ffmpeg line in `error`; `index --retry-errors` tries again.
- **Squeezed footage.** `sample.desqueeze_factor(path)` above 1 stretches the width before the 384 px scale, so thumbnails and embeddings see the picture as shot.

Every phase resumes: a clip is resampled only when its key (sha256 when the catalog has it, else size and mtime) changes; `embed` and `caption` fill only what is missing.

## Edit methods against a shoot

```bash
$P -m footage_index shoot   Shoots/harvest-day                 # context tags, 0-1 strength, evidence
$P -m footage_index methods Shoots/harvest-day [--sheet DIR]   # top 3 methods, 4 slot thumbnails each
$P -m footage_index plan    <method-id> Shoots/harvest-day [--music PATH]
$P -m footage_index plan    <method-id> Shoots/harvest-day --swap 4      # lettered sheet of slot 4's top 5
$P -m footage_index plan    <method-id> Shoots/harvest-day --swap 4 B    # put B in slot 4
$P -m footage_index plan    --variants [N] Shoots/harvest-day            # N drafts (6)
```

A shoot is a relpath prefix. `shoot` scores travel, event, outdoor, people, food, night, motion, portrait and nature from SigLIP text probes, faces, motion, luma, the fps mix and captions; profiles are cached in the database. Methods are the toolkit's `production/edit-methods/*.json`; a method scores 0.6 x its `fits` tags' mean strength + 0.4 x the share of its slots whose best in-shoot match clears `slot_floor`. `plan` fills each slot from the shoot's own vectors, never reuses a take unless `rules.reuse`, needs at least fps/speed for slow slots, trims to the slot's seconds centred on the keyframe window, and swaps a `low res/` handoff for its full-res sibling. It writes `fills.json`, and `manifest.json` through `rpresolve.methods.to_manifest`, to `<edits_dir>/<shoot>-<method>/`. Where a method id goes, `plan`, `slots-sheet`, `compose` and the `plan_edit` MCP tool also take the path to a method `.json`, such as a `decon recipe` of a reference video; the folder is named by that file's own `id`. Checked on a recipe of one finished 12-slot draft against the live index: 12 fills, `fills.json` and `manifest.json` written. `--variants N` writes N complete plans to `<edits_dir>/<shoot>-variants/vK-<method>/` plus a ranked `variants.json`; they differ in method, look, pacing and fills (no two share more than half their slots). Ranking adds 0.1 x the share of takes picked in the review log and 0.05 for a look that won in the taste profile or the log.

**Contact sheets.** `sheet --prefix PREFIX --out DIR [--skip SUBSTR ...] [--per-clip 6] [--cols 8] [--rows 6] [--exclude FILE]` tiles every clip under a prefix onto `DIR/sheet-NN.jpg`, each cell labelled with the clip's file stem, second, motion cue, source fps and the gate's flags (`soft`, `dark`, `blown`, `smear`). A take or shot in the exclude file gets a red border. `DIR/sheets.json` maps "sheet 3, row 2, col 5" to a source and a time. It reads the index only.

### Quality gate, trim, variants

`plan` fills only from shots that pass a per-shoot gate, computed from the stored thumbnails, motion, luma and vectors (nothing is written to the database). A shot is rejected, with one reason, when it is `excluded`, `dark` or `blown` (luma outside 0.10 to 0.90), `soft` (Laplacian variance below the shoot's 35th percentile), `motion` (above the 92nd), `keeper` (SigLIP "good photo" minus the worst of four "bad photo" probes, z-scored, not above -0.3) or `sideways`. Passing shots then lose to `other_state` and `copy` (same take, same second, another folder). The thresholds are constants at the top of `gate.py`, tuned on one shoot; read `gate --sheet` on every new shoot before trusting them. `gate PREFIX [--json] [--sheet DIR] [--state NAME]` shows it.

- **One colour state per plan.** Renders (exports, transcodes, handoff copies) are state `graded`, a proxy is `proxy`, anything else is `original:<camera>/<profile>/<colour space>`. A plan uses `--state` if given, else the state with the most gated shots.
- **Take identity.** The camera's own id in the file name, so copies in other folders are one take; a clip without one is grouped by `same_take`.
- **`<edits_dir>/<shoot>-exclude.json`**: `{"shots": [shot ids], "takes": [take ids or relpaths]}`. Listed shots and takes never pass. Any other key (except `why`, a note for a person) makes the gate raise, naming the file and key. `--no-gate` is the one opt-out.
- **`check PREFIX PLAN_DIR [...]`** reads each folder's `manifest.json` and exits 1, one line per span, when a span uses an excluded take or overlaps an excluded shot, or opens a `scale-window` or `crop-window` over a previous take with less than the window's plate left. A folder it cannot read is a `not checked` line. `check PREFIX --shotlist FILE` takes a hand-written `{"shots": [{"name", "source", "in", "out"}]}`. Run it on every plan folder before a draft or a build.
- **Trim.** In and out come from a motion curve around the keyframe (ffmpeg, 12 fps, 160 px wide). A burst centres on the highest motion peak under 0.07; a hold opens on the stillest frame. `--beats beats.json` or `--notes notes.json` lays slots on a beat grid. `--trim centre` forces the centred trim.
- **Per-slot sheets.** For methods of ten slots or fewer, `slots-sheet METHOD PREFIX` makes a lettered sheet per slot with its key sealed beside it, and `compose METHOD PREFIX PICKS.json` (`{"1": "B", "2": "A"}`) writes the chosen plan once. `--variant vK` or `--plan-dir PATH` acts on a variants plan.
- **Minors.** Each plan folder gets `minors.jpg`, every pick ordered by a SigLIP "young child" minus "adult" probe, for a person to read. The probe only ranks; it never clears a shot.

### Camera movement and screen direction

The stored motion cue is one number with no direction. `motion.shot(row)` reads about a second around a shot's keyframe (the trim curve's own decode, 160 x 90 grey at 12 fps) and returns the move in the method format's words, the way the picture moves, and the numbers behind both. It is a library call: nothing is stored in the database, no command or MCP tool uses it yet, and `motion.direction_term(a, b)` is ready to be a term of a join score.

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

## Scheduling

`run-weekly.sh` runs index, embed and caption in turn; schedule it with cron or launchd. It reads `FOOTAGE_PYTHON`, `FOOTAGE_LOG` and the configuration above.

## Tests

```bash
cd production && python -m pytest -q footage_index/tests
```

The tests build synthetic clips and stub the models; no footage, no GPU and no network. CI runs them.

## Privacy

Thumbnails, captions and the database describe your footage. Keep `data_dir` out of git, shared documents and cloud sessions. The captioner is told not to name people.
