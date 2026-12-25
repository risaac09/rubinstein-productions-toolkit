# The Resolve MCP server

**Status:** operational.

`resolve_mcp.py` is a Model Context Protocol server over stdio that lets an
MCP client (Claude Code here) drive DaVinci Resolve through the `rpresolve`
library beside it. It is the only way this toolkit writes to Resolve:
`resolve_workflow.py` keeps read-only and offline commands only (see
[The command-line script](#the-command-line-script)). The server is
standard-library Python, with no SDK and nothing to install, and runs on
macOS's `/usr/bin/python3` (3.9), where Resolve's scripting module, numpy and
OpenCV live.

Resolve is edited live by a person while the server runs. Everything below
follows from that: the server reads freely, writes only in addition to what
exists, shows a plan before any write, and puts the UI back the way it
found it.

## Register it

```bash
claude mcp add --scope user --transport stdio resolve \
  -e "RESOLVE_SCRIPT_API=/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting" \
  -e "RESOLVE_SCRIPT_LIB=/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so" \
  -- /usr/bin/python3 -X faulthandler /path/to/rubinstein-productions-toolkit/production/resolve_mcp.py
```

Point it at a checkout that stays current (a clone you pull, not a feature
branch). `claude mcp get resolve` should show it connected, and in a new
session `/mcp` lists it. Resolve does not need to be running for the server
to start: it connects on the first tool that needs Resolve, and reconnects
if Resolve was restarted. Resolve Studio's Preferences > System > General >
External scripting using must be set to Local.

Delivery destinations come from `production/resolve-config.json`. To lay a
private overlay over it (a destination's `target_dir` on a share, a changed
tolerance), keep the overlay outside any repository and add
`-e "RPRESOLVE_CONFIG=/path/outside/any/repo/deliver-overlay.json"` to the
registration. The overlay's `deliver` and `destinations` lie field by
field over `resolve-config.json`'s, so an edit there still holds under an
overlay that only adds a `target_dir`. A named overlay that is missing,
does not parse, or is not a JSON object stops the tool with an error; it
is never quietly replaced by the defaults.

An overlay that is derived from other records can go stale. Add
`-e "RPRESOLVE_OVERLAY_CHECK=<command and arguments>"` and `queue_render`
runs that command first (split on spaces and quotes, no shell, 30 seconds).
Exit 0 means fresh. Exit 1 refuses as stale, and any other exit, a command
that will not start or a timeout refuses as unverified; nothing is queued in
either case, dry runs included. Unset, it does nothing.

Whether the write tools sit on "ask" in Claude Code's permissions is the
operator's call: each dry-runs first, needs its plan_sha, journals every
run and never starts a delivery render (only `quick_export_review` in explicit
`personal_mode` starts a local review export on an ` [auto]` timeline;
`motion_deblur` renders one pool clip to a new file), so a dialog per write
adds little. Their results name media files, people and
transcript text, so treat anything they return as private.

## Tools

Start with `resolve_status`: it says which project is open, and every write
tool must name that project. There are 90 tools: 11 reads, 29 offline tools
(`deliver_captions` and `deliver_fix_loudness` write a file beside a render, `card_set` rewrites a card's
record, `music` writes blind audition excerpts for `candidates`, and `sheets` writes contact sheets to a local folder) and 50
writes.

**Profiles and upfront token budget.** By default (`RPRESOLVE_MCP_PROFILE=core`),
`tools/list` exposes 25 core tools (6 live Resolve reads including
`audio_state`, with `item_effects`, `job_status`, `list_still_albums`, `list_extras_packages` and `validate_dctl` in the full profile only, 5 high-frequency offline preflight tools `detect`,
`deliver_check`, `qc`, `balance`, `reframe_plan`, and 14 core Resolve writes),
keeping the combined `tools/list` and `instructions` payload under 40,000 bytes
(under 10,000 tokens). Set `RPRESOLVE_MCP_PROFILE=full` to list all 87
non-frozen tools. Frozen tools (`apply_effect`, `vertical_apply`, `perceive`)
stay hidden from `tools/list` unless `RPRESOLVE_MCP_FROZEN=1`. Every offline
CLI command in `resolve_workflow.py` remains intact regardless of MCP profile.

| Tool | Kind | What it does |
|---|---|---|
| `resolve_status` | read | Toolkit commit on disk and the commit the server loaded (`stale` when they differ: restart it), dirty flag, one line per mounted media volume, whether Resolve is reachable, the open project's name, unique id, Resolve Color Management settings (`colorScienceMode`, `colorSpaceTimeline`, `colorSpaceOutput`, `colorSpaceTimelineGamma`, `colorSpaceOutputGamma`, plus tone-mapping and 3D LUT interpolation keys when returned), timelines and render queue, and which helper tools are installed. More: [tool notes](resolve-traps.md#resolve_status). |
| `list_timelines` | read | Every timeline: index, name, unique id, frame rate, start and end frames, track counts, which is current, which end in ` [auto]`. |
| `timeline_items` | read | One timeline's items per track: timeline and source frames, media file, input colour space and data level, transform, and grade (version, colour group, nodes with labels, LUTs, tools, enabled state, colour and cache mode). More: [tool notes](resolve-traps.md#timeline_items). |
| `item_effects` | read | The effects on the items of one track of a timeline, per category (`fusion`, `ofx`, `audio`): id, name, enabled and 1-based index; with `catalog` true, the effects Resolve offers (`Resolve.GetEffectsList`), filtered by `name_contains` and `category`. Full profile only (T69). More: [tool notes](resolve-traps.md#item_effects). |
| `media_pool` | read | The folder tree (capped at 300 folders) and one folder's clips with their properties. |
| `render_queue_status` | read | Every render job with its status, whether a render is running, and the Deliver page's format and codec. |
| `job_status` | read | The jobs Resolve runs on after a call returned, one row per kind (`transcription`, `scene_cuts`, `smart_reframe`, `subtitles`, `slate`, `quick_export`): `status` is Resolve's own answer (`JobStatus`, `CompletionPercentage` and the rest), or null with a `reason` where it was not read. Full profile only; ran on 21.2.2 on 2026-12-25, with no such job under way (all six `Inactive`). More: [tool notes](resolve-traps.md#job_status). |
| `audio_state` | read | One timeline's audio state from Resolve (`rpresolve.audiostate`): audio tracks, items, `Audio*` properties, Voice Isolation, source audio mapping, Deliver format/codec, queued jobs' audio fields, loudness-meter settings, and what the API cannot read. |
| `list_still_albums` | read | The Gallery's still albums and PowerGrade albums: `kind`, `name` and how many `stills`, with the current album's name; with `album`, that album's still labels in order. `stills` is null where an album was not read. Full profile only; ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#list_still_albums). |
| `list_extras_packages` | read | The Extras packages Resolve offers on this computer (`Resolve.GetExtrasPackages`), the optional downloads, mostly AI models, that some functions need: `name`, `status` (Resolve's word), `progress`, `download_bytes`, `installed_bytes`, `description`. A list that cannot be read is an error. Needs Resolve running, no project. Full profile only; ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#list_extras_packages). |
| `validate_dctl` | read | Whether the source text of one `.dctl` file (absolute `path`, up to 1,000,000 bytes) passes `Resolve.ValidateDCTL` (Resolve 21.2), with Resolve's error text when it does not. A missing or failed call is an error, never `valid`. Needs Resolve running, no project. Full profile only. More: [tool notes](resolve-traps.md#validate_dctl). |
| `detect` | offline | Camera and picture profile per media file, with the proposed Input Color Space and Data Level. |
| `survey` | offline | The read-only survey of every project from Resolve's databases on disk (needs Python 3.14). |
| `measure` | offline | Luma (p1, p5, p50, p95, p99), clipping, legal range, highlight tail slope, shadow classes (readable, sculpted, lost), skin tone and per-face lighting ratio in stops in faces found by macOS Vision, and camera match for a video file, with the transfer named. More: [tool notes](resolve-traps.md#measure). |
| `endcheck` | offline | For each span in a cut manifest: does the out-point land in a pause, on the intended words, inside the approved text. |
| `selects` | offline | Proposed spans from a word-level transcript that stay inside an approved text. |
| `reframe_plan` | offline | A static crop per span for the 9:16, 1:1, 4:5 or 16:9 versions or the master shape (`aspects`; `master` needs `master_size`), or, with `items`, a framing plan for a timeline's clips that `reframe_apply` writes (see Framing below). More: [tool notes](resolve-traps.md#reframe_plan). |
| `deliver_check` | offline | A rendered file against its delivery destination (name, folder, container, codec, size, fps, pixel format, colour tags and the rest), one PASS, FAIL, SKIP or WARN row per rule. More: [tool notes](resolve-traps.md#deliver_check). |
| `deliver_fix_loudness` | offline, writes a file | The loudness fix beside its CLI command: a two-pass loudnorm of the render's first audio stream to the destination's target, video copied untouched, written as `<stem>.loudfix<ext>` beside the render and checked. More: [tool notes](resolve-traps.md#deliver_fix_loudness). |
| `deliver_captions` | offline, writes a file | Resolve's caption sidecar beside a render (`<stem>_<track>.ttml`, timed from the timeline's timecode) to the zero-based `<stem>.srt` a platform reads: the file's start timecode taken off, every cue checked against the video's length, the `.srt` read back, the TTML moved to the Trash. Dry run first. |
| `sync_measure` | offline | Where one recording sits against another from the sound both heard (a camera and a recorder, or two cameras): the offset in seconds and in frames with the half-frame residual of frame placement, clock drift (ms per minute, ppm, over the overlap, and the retime that would cancel it), and each window's normalized correlation and peak ratio. More: [tool notes](resolve-traps.md#sync_measure). |
| `trim_review` | offline | Long silences from the source audio, fillers, repeats and Whisper loops from the word JSON, as proposals (keep, tighten, cut-candidate) in a TSV. Over a cut manifest the times run along each clip. Nothing is cut. |
| `card_show` | offline | A copied card's record from any path in or beside the copy ([card-record.md](card-record.md)): schema 1 or 2, problems, clips with their in-card proxies, the squeeze answers (a legacy `squeeze.json` folded in), the SHA256SUMS and `offsite.txt` state, and what is still open. |
| `card_check` | offline | One card, or every card under a folder, against S1 to S5 (record, checksums, squeeze answer, offsite, folder name); one row per card naming each failing standard. More: [tool notes](resolve-traps.md#card_check). |
| `card_set` | offline, writes a file | Squeeze answers (whole card or named clips, by clip id or file name) and the project slug, written into a card's record. More: [tool notes](resolve-traps.md#card_set). |
| `sheets` | offline, writes files | Contact sheets of every video under a folder, desqueezed by the card's record, written to `out` (a local folder, not in a git tree, not under `/Volumes`). More: [tool notes](resolve-traps.md#sheets). |
| `shoot_table` | offline | One CSV row per clip of a shoot: camera, start, duration, fps, size, profile, lens and audio, with long-take, VFR, off-speed, weak-audio and unexpected-camera flags, a `clock_base` per row, a per-camera `camera_offset` for a clock set wrong, and a capture-audio audit (streams, noise floor, clipping, dead channel, dual mono, room tone). More: [tool notes](resolve-traps.md#shoot_table). |
| `qc` | offline | One FAIL-first QC table for a rendered file: black, freeze, scene cuts, loudness range, silence, phone-speaker proxy, sha256, and with `destination` deliver_check's rows (plus social fps and safe zone for a social one). More: [tool notes](resolve-traps.md#qc). |
| `pipeline_proof` | offline | A test render against a reference render: luma and chroma shift, range, level shift, PSNR, SSIM and VMAF (where ffmpeg has libvmaf), PASS or FAIL per row. Needs numpy. |
| `deliver_manifest` | offline | A delivery folder's `manifest.md` and `checksums.txt` as a preview, or with `verify` a re-check of `checksums.txt` against the files. Writes nothing; the CLI's `deliver-manifest` writes the two files. |
| `perceive` | offline | **Frozen.** One frame as scopes, a Lab palette and numbers (faces, skin, lighting ratio), with an optional reference, as a packet folder outside any repository. Needs numpy. |
| `balance` | offline | Per-shot exposure and white balance (`lutlab balance`): CDL values for `cdl_apply`, with `balance.json`, `.cc` and `.cube` files in a folder outside any repository. Reads whole clips. A CDL is right only on a node that sees its code space: the footage's own, or `cdl_space` `di` under DaVinci Wide Gamut Intermediate (white balance approximate there). Needs numpy and OpenCV. |
| `audio_report` | offline | Loudness over time, spectrogram, peaks, clipping, clicks, silences and octave balance of one audio stream: `audio-report.json` and two PNGs in a folder outside any repository, flags in the reply. Needs numpy. |
| `ograf_template_check` | offline | The installed OGraf templates against the toolkit's copies, by sha256: installed, missing or stale per file, with a restart notice when a file went in after Resolve started. Reads only; never copies. |
| `overlay_check` | offline | A graphic master rendered with alpha: tags, frame rate, clear and opaque frames, edge fringe and brand colour at named pixels, PASS, FAIL or SKIP per row. Needs numpy. |
| `edit_methods` | offline | The edit methods in `production/edit-methods/` (reusable social edit recipes, one timed slot per shot), each checked against the method format: id, fits tags, aspect, length, slot count; with `id` or `path`, one method in full or why it is not sound. See [edit-methods.md](edit-methods.md). |
| `notes` | offline | Cut on the notes a song plays. More: [tool notes](resolve-traps.md#notes). |
| `shotlist` | offline | A shot list written in story order. More: [tool notes](resolve-traps.md#shotlist). |
| `watch` | offline | The first, middle and last frame of every shot, read before review. `action` `sheets` draws them and `watch.json` into `out`; `ack` records the sheets were read, one note line per shot (`ack` and `status` also take a `sheets` footage folder, one line per clip); `status` says acked or why not (exit 1 when not). Needs ffmpeg, and Pillow for `sheets`. |
| `music` | offline | Query an indexed music library (`library.json`): `status` reports track/tag counts, `suggest` ranks tracks matching a manifest, edit method, BPM range, feel, genre or duration with absolute paths, and `candidates` writes blind level-matched `.m4a` excerpts and a sealed `key.json` outside any git tree. |
| `ingest` | write | Import media under camera bins and tag Input Color Space and Data Level, reading each tag back. Skips files already in the pool, and derived files (renders and exports), which are not tagged (live-tested 2026-11-11, [T30](resolve-traps.md)). |
| `cut` | write | Build `<prefix>_<clip> [auto]` timelines and their 9:16 and 1:1 versions (`aspects`, default 9:16) from a cut manifest, gated by endcheck. More: [tool notes](resolve-traps.md#cut). |
| `duplicate_timeline_auto` | write | Copy a timeline to a new ` [auto]` name and compare every item with the origin. |
| `set_current_timeline` | write | Make an ` [auto]` timeline the project's current one, read back, so the frame-reading tools (`get_image`, `perceive` on a render) can see it before its render. More: [tool notes](resolve-traps.md#set_current_timeline). |
| `set_color_management` | write | Set the colour-management Project Settings `ingest` needs (preset `managed` or `managed-dwg`) on the open project, each value read back. More: [tool notes](resolve-traps.md#set_color_management). |
| `settings_set` | write, changes the project or a timeline | Several settings in one `SetSettings` call, `scope` `project` or `timeline`, from `settings` (`{name: value}`, the names `GetSettings` lists), every one read back into `taken` or `not_taken`: Resolve applies them one by one and keeps what it took when another fails. Colour settings are refused (`set_color_management` sets a project's). A timeline that follows the project's settings needs `useCustomSettings` `1` with them. Full profile only; `scope` `timeline` ran on 21.2.2 on 2026-12-25, `scope` `project` is not run live yet. More: [tool notes](resolve-traps.md#settings_set). |
| `timeline_from_clips` | write | A new ` [auto]` timeline from media-pool clips one after another: the clips directly in a bin, or clips named by unique id, path or name, in name, path or given order (natural order, so P2 comes before P10). More: [tool notes](resolve-traps.md#timeline_from_clips). |
| `import_timeline` | write | An FCPXML file (what `rpresolve.interchange` and `reel` write) as a new ` [auto]` timeline through Resolve's `ImportTimelineFromFile`, its source clips imported into the bin open in Resolve. More: [tool notes](resolve-traps.md#import_timeline). |
| `apply_grade` | write, destructive | A LUT on one node, or a `.drx` still checked against its label manifest, on an ` [auto]` timeline's items. |
| `apply_effect` | write | **Frozen.** A Fusion macro from `production/fusion-macros/` ([fusion-macros.md](fusion-macros.md)) on items of one track of an ` [auto]` timeline, built tool by tool and read back. More: [tool notes](resolve-traps.md#apply_effect). |
| `assemble_timeline` | write | A method manifest ([edit-methods.md](edit-methods.md)) as a new ` [auto]` timeline at a given size, from clips at any frame rate, with its music on A1. More: [tool notes](resolve-traps.md#assemble_timeline). |
| `vertical_apply` | write, destructive | **Frozen.** The 9:16 finish of a method build, on a ` [auto]` timeline: when the target does not exist, the source timeline is duplicated to it and the copy set to 1080x1920. More: [tool notes](resolve-traps.md#vertical_apply). |
| `create_captions` | write | Resolve's auto captions on an ` [auto]` timeline that has no subtitle items, with characters per line and line breaks for its shape (`deliver.captions`), waited on through `GetCreateSubtitlesFromAudioStatus` (since 21.1.1 the call returns as the job starts; `job_status`, `error` and `previous_job` in the result), read back from the subtitle track. Blocks that read only `[BLANK_AUDIO]`, made by this run, are deleted (`blank_removed`). More: [tool notes](resolve-traps.md#create_captions). |
| `queue_render` | write | Queue one render job for a delivery destination, or one each for several with `destinations`, under the house file name; a render is never started. `flat_pass` and `disable_sizing` leave the grade, or sizing and output blanking, out of the job, and `check_size` refuses a size Resolve does not list (Resolve 21.2; the first two queued and read back on 21.2.2 on 2026-12-25, and that refusal is not run live yet). More: [tool notes](resolve-traps.md#queue_render). |
| `render_job_delete` | write, deletes a job | Delete one job from the render queue by its `job_id` (`Project.DeleteRenderJob`), never all of them. The dry run shows the job: timeline, folder, file and status. Refused while a render runs or when that cannot be read. The queue is read back. Exports a `.drp` first; whether that holds the queue is not known, so take it as final. Full profile only; ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#render_job_delete). |
| `sync` | write | Stack dual-system sound on a new ` [auto]` timeline: the reference on V1/A1, the other on A2 (or V2/A2) at the measured offset, every placement read back (start and source start exactly, length within a frame). More: [tool notes](resolve-traps.md#sync). |
| `link_proxies` | write, changes a clip's proxy link | Link each BRAW clip to its ProRes LT proxy in `~/Movies/RPProxies/<project>` and set the project to prefer proxies, each read back. More: [tool notes](resolve-traps.md#link_proxies). |
| `relink` | write, changes an offline clip | Point the open project's offline clips (File Path missing on disk) at files under `search_roots` that verify as the same take: start timecode, frame count (one frame of slack), resolution and frame rate must all be known and agree. More: [tool notes](resolve-traps.md#relink). |
| `clip_transcription` | write, changes a clip | Resolve's own transcription of one pool clip. `action` `transcribe` starts it with `MediaPoolItem.TranscribeAudio` and returns while it runs (`job_status` follows it); `export` writes a screened copy to `path`, Whisper-shaped with seconds and `Speaker 1`, `Speaker 2`, and returns ranges, kinds and counts, never text. No screen, no file. `transcribe` exports a `.drp` first. Full profile only; not run live yet. More: [tool notes](resolve-traps.md#clip_transcription). |
| `motion_deblur` | write, renders a file | Resolve's Motion Deblur on one pool clip (`MediaPoolItem.RemoveMotionBlur`), which renders a new file and adds a new pool clip. Every option is named in the call. The call takes no folder, so where the file lands is known only from the new clip, found by the pool before and after and checked on disk. The source file, its marks and properties and the other clips are read again. Exports a `.drp` first. Full profile only; not run live yet. More: [tool notes](resolve-traps.md#motion_deblur). |
| `clip_keywords` | write, changes a clip's metadata | Add theme keywords to pool clips and set their description where it is empty, from a TSV plan (`clip_id`, `keywords` separated by semicolons, `description`; check it offline with `resolve_workflow.py clip-keywords-check`). More: [tool notes](resolve-traps.md#clip_keywords). |
| `camera_bins` | write, moves pool clips | Sort the clips of one pool bin (`folder`, default the root) into a bin per camera, `<parent>/<camera>` (`parent` default `Source`, as `ingest` makes them). More: [tool notes](resolve-traps.md#camera_bins). |
| `retag_input_space` | write, changes a clip's input tags | Set the Input Color Space and Data Level of clips already in the pool to what `detect` reads from each clip's file, the tags `ingest` writes at import, for a pool imported before it or tagged wrong ([T30](resolve-traps.md)). More: [tool notes](resolve-traps.md#retag_input_space). |
| `stabilize` | write, changes an item | Call `TimelineItem.Stabilize()` on video items of one track (`track`, default 1) of an ` [auto]` timeline (another gets a WARNING and is snapshotted first); `items` picks item numbers from 1 (default all) and `max_items` keeps only the first N of them, so a sample can go first. More: [tool notes](resolve-traps.md#stabilize). |
| `camera_sound` | write | Each clip's own camera sound on A1 of an ` [auto]` timeline, under its picture on one video track, each placement read back against its picture. More: [tool notes](resolve-traps.md#camera_sound). |
| `reframe_apply` | write, changes an item | Set ZoomX, ZoomY, Pan and Tilt on the video items of one track of an ` [auto]` timeline from a framing plan (`reframe_plan` with `items`), each read back. More: [tool notes](resolve-traps.md#reframe_apply). |
| `transform_apply` | write, changes an item | Set Rotation Angle, Zoom (X and Y together), Pan and Tilt on named video items of one track of an ` [auto]` timeline from an explicit list (`items`: `index`, the raw track position as `timeline_items` gives it, and any of `rotation`, `zoom`, `pan`, `tilt`), each read back with the timeline current (T27). In a call of its own: `opacity`, `crop_left`, `crop_right`, `crop_top`, `crop_bottom`, `crop_softness`, `crop_retain`, `flip_x`, `flip_y`, `anchor_x`, `anchor_y`, `pitch`, `yaw` and `composite_mode`, all of an item's values in one `TimelineItem.SetProperties` (on 21.2.2 `anchor_y` read back as another number, which the result names). More: [tool notes](resolve-traps.md#transform_apply). |
| `cdl_apply` | write, changes an item | Set the ASC CDL of one node (`node`, from 1, default 1) on named items of one track from an explicit list (`items`: `index`, the raw track position, and any of `slope`, `offset`, `power` as three numbers and `saturation`), with `TimelineItem.SetCDL`, each read back with `GetCDL` (new in Resolve 21.2). More: [tool notes](resolve-traps.md#cdl_apply). |
| `copy_grade` | write, changes an item | Copy one item's grade (`source`) onto other items of its track (`targets`) with `TimelineItem.CopyGrades`, which copies the current node stack layer and replaces each target's graph; each target is read back against the source (graph and every node's CDL). More: [tool notes](resolve-traps.md#copy_grade). |
| `color_versions` | write, changes an item | One `action` on named items of one track, each read back: `add_version` (a local grade version `name`), `load_version` (make the local version `name` current), `rename_version` (the local version `name` becomes `new_name`), `select_take` (take `take`, from 1, of a take selector), `assign_group` (the project's existing colour group `group`), `remove_from_group` or `delete_version` (the local version `name`, never the current or the only one; a copy of the timeline is made first). `create_group` makes a new, empty colour group `group` in the project, and `delete_group` deletes one with its two shared grades and ungroups its clips, which the dry run counts per timeline (a `.drp` first); both take no timeline and no items. The two deletes ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#color_versions). |
| `node_set` | write, changes an item | One `action` on one existing colour node of named items of one video track, each read back from a fresh graph: `label` (`Graph.SetNodeLabel`), `enable` or `disable` (`SetNodeEnabled`), `color` (`SetNodeColor`; an empty string clears it) or `cache` (`SetNodeCacheMode`: `auto`, `off` or `on`). The node is named by `node` (from 1) or by `node_label`, its current label. It creates no node. Full profile only (T70). More: [tool notes](resolve-traps.md#node_set). |
| `auto_color` | write, changes an item | One `action` on the automatic colour of named items of one video track, each read back with `GetAutoColorEnabled` (Resolve 21.2): `apply` (`TimelineItem.ApplyAutoColor`; it replaces an auto colour the item has, and the plan says so), `enable` or `disable` (`SetAutoColorEnabled`) or `clear` (`ClearAutoColor`). The result says which frame each item was analysed at. Makes the timeline current for the write and puts the UI back. Full profile only; every action ran on 21.2.2 on 2026-12-25, on one item. More: [tool notes](resolve-traps.md#auto_color). |
| `magic_mask` | write, changes an item | Track (`track` with `mode` `F`, `B` or `BI`, `TimelineItem.CreateMagicMask`) or `regenerate` (`RegenerateMagicMask`) the Magic Mask a person has already drawn on named items of one video track. It draws nothing: without a stroke the call answers False (T21). Nothing reads a mask's track back, so the result gives the call's answer, `verified` is false, and a person must look. Full profile only; on 21.2.2 on 2026-12-25 both calls answered False on an item with no stroke, and neither is run live yet on a drawn mask. More: [tool notes](resolve-traps.md#magic_mask). |
| `output_blanking` | write, changes a timeline or an item | Black bars in pixels per side (`blanking`: `top`, `bottom`, `left`, `right`), each read back: `set_timeline` (`Timeline.SetOutputBlanking`), `set_items` (named items of one video track get their own, `TimelineItem.SetOutputBlanking`) or `follow_timeline` (the items use the timeline's again). Resolve counts the picture's edges from the top left corner, and the tool does that sum. Checked against the timeline's resolution. An item that uses the timeline's is a state of its own, apart from one that cannot be read. Makes the timeline current for the write and puts the UI back. Full profile only; ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#output_blanking). |
| `copy_attributes` | write, changes an item | Paste named `attributes` of one item (`source`, on `source_track`) onto other items (`targets` on `track`) of the same timeline with `TimelineItem.CopyAttributes`, the Edit page's Paste Attributes. Each target is read before and after and compared with the source, and the result says per attribute what was confirmed, what read the same before and what could not be read back. `colorCorrection` replaces the grade; effects may be added again on a second run. No `rippleSequence`, group names or audio attributes. Full profile only. More: [tool notes](resolve-traps.md#copy_attributes). |
| `clip_state` | write, changes an item | One `action` on named items of one video track, each read back: `color_cache` (`TimelineItem.SetColorOutputCache`, `cache` `enabled` or `disabled`) or `fusion_cache` (`SetFusionOutputCache`, `auto` as well), Resolve's render cache of the item's colour and Fusion output; `enable` or `disable` (`SetClipEnabled`), the item itself. A disabled clip is out of the picture and of every render, and the plan names each; linked sound that switches along is a leak, in `linked_changed`. The detail gives what was sent, Resolve's own answer and the word it was read as; an answer that is none of the words refuses. Makes the timeline current for the write and puts the UI back. Full profile only; every action ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#clip_state). |
| `item_effect_set` | write, changes an item | One `action` on named items of one video track, each read back through `TimelineItem.GetEffects`: `add` (`category` and `effect_id`, an id `Resolve.GetEffectsList` lists), `enable` or `disable` (by `effect_id`, or by `category` and 1-based `index`), `move` (to `to_index`) or `remove` (delete that one effect of each item, `TimelineItem.DeleteEffects`; a copy of the timeline is made first). An added effect has its default settings; its settings are a screen step. Separate from `apply_effect`. Makes the timeline current for the write and puts the UI back. Full profile only; `add`, `disable` and `remove` ran on 21.2.2 on 2026-12-25, `enable` and `move` are not run live yet (T69). More: [tool notes](resolve-traps.md#item_effect_set). |
| `export_frame` | write | One frame of a timeline (`frame`, 0-based from its start) to an image file with `Timeline.ExportFrame` (new in Resolve 21.2): the graded picture, or a region (`roi`: `x`, `y`, `width`, `height` as fractions of the frame; jpg and png only), capped to `max_dimension` on the long edge if given. With `compare` it writes an off and on pair in one call: the frame as it is, then with named colour nodes or one item effect switched off, then each switched back on. More: [tool notes](resolve-traps.md#export_frame). |
| `export_thumbnails` | write | Up to 100 frames of one source as one labelled grid image with `ExportThumbnails` (Resolve 21.2): a `timeline`, one `item` of it (raw position on `track`), or `clip`, a media pool clip whose cells are source frames with no timeline grade claimed. `frames` are 0-based offsets from the source's start, `labels` replace the offsets drawn over the cells, and `max_dimension` caps the whole sheet. Reports width, height, columns and rows. Changes nothing in the project. Full profile only; ran on 21.2.2 on 2026-12-25 for each of the three sources. More: [tool notes](resolve-traps.md#export_thumbnails). |
| `export_lut` | write | The grade of one timeline item (`item`, raw position on `track`) as a LUT file with `TimelineItem.ExportLUT`: `kind` is `cube17`, `cube33` (default), `cube65` or `panasonic_vlut`. A LUT holds no window and no spatial effect. A `.cube` is read back from disk and kept only when it states the size asked for and holds every row. Changes nothing in the project. Full profile only; all four kinds ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#export_lut). |
| `save_powergrade` | write | The grade of one video item saved as a PowerGrade. More: [tool notes](resolve-traps.md#save_powergrade). |
| `still_albums` | write, can delete stills | One `action` on the project's own still albums: `create` (`Gallery.CreateGalleryStillAlbum`, named `album`), `import` (`files`, saved stills, with `GalleryStillAlbum.ImportStills`), `grab_all` (one still per clip of `timeline`, `frame` `first` or `middle`, with `Timeline.GrabAllStills`) or `delete_stills` (`stills`, each by `index` and `label` as `list_still_albums` shows them, with `DeleteStills`). Every album is read before and after. Exports a `.drp` first and puts the current album, page, timeline and playhead back. Full profile only; every action ran on 21.2.2 on 2026-12-25. More: [tool notes](resolve-traps.md#still_albums). |
| `trim_review_markers` | write | The trim-review rows as markers (a colour per kind) on an ` [auto]` timeline (another gets a WARNING and is snapshotted first), mapped through the items that play the source, each read back; a frame that already holds a marker is refused. Adds markers only. |
| `smart_reframe` | write, changes an item | Run Resolve 21.1+ `TimelineItem.SmartReframe()` on video items of a track (with `GetSmartReframeStatus` polling); warns and snapshots first on a non-` [auto]` timeline. |
| `normalize_audio` | write, changes an item | Run Resolve 21.1+ `Timeline.NormalizeAudioLevel()` on audio items of a track and read back levels with `AnalyzeAudioLevels` where available; warns and snapshots first on a non-` [auto]` timeline. |
| `insert_generator` | write, can cut and move other items | One generator by `name` into a timeline at `frame` (0-based; the timeline's length is its end): `kind` `ofx`, `fusion` or `standard` (`Timeline.InsertOFXGeneratorIntoTimeline`, `InsertFusionGeneratorIntoTimeline`, `InsertGeneratorIntoTimeline`). A title ([T53](resolve-traps.md)) and a generator inserted this way split the item under the playhead and moved every later one, so the dry run counts what is at risk and the result lists every item that moved, was cut, is new or is gone. Full profile only; `standard` and `fusion` ran on 21.2.2 on 2026-12-25, and the one `ofx` name tried inserted nothing. More: [tool notes](resolve-traps.md#insert_generator). |
| `scene_cuts` | write, cuts items | Resolve's scene cut detection over a whole timeline (`Timeline.DetectSceneCuts`), which cuts its items at each scene change. The job is followed through `GetDetectSceneCutsStatus`, and `outcome` says complete only when the job was seen after the call. Items per track before and after. Full profile only; not run live yet. More: [tool notes](resolve-traps.md#scene_cuts). |
| `quick_export_review` | write (personal mode) | Render an ` [auto]` timeline with Resolve 21.1+ `Project.RenderWithQuickExport()` into a local folder outside git/iCloud; requires `personal_mode` and a new filename. Only installed local presets `H.264 Master`, `H.265 Master` and `ProRes 422 HQ` are allowed. Success requires completion and a nonempty output file. |
| `create_project` | write (personal mode) | Create a fresh Resolve project in `personal_mode` (requiring `confirm_switch_from` for any open project) and apply colour management (`managed-dwg`) and optional Project Settings preset / frame rate, read back. |
| `extras_package` | write, changes the application | Queue the `install` (`Resolve.InstallExtrasPackage`) or `uninstall` (`UninstallExtrasPackage`) of one Extras package by `name`. **An install is a download and needs a person's yes each time**: the dry run names the package and its size. An uninstall cancels a download under way. Both calls only queue, so the list is read again and `outcome` never calls a queued install done. No snapshot, since no project changes. Full profile only; neither call is run live yet, only dry runs. More: [tool notes](resolve-traps.md#extras_package). |

**Frozen since 2026-12-10:** `vertical_apply`, `apply_effect` and `perceive` here, lutlab's fitting (`decompose` and `fit-pairs`, [lutlab/README.md](lutlab/README.md#how-decompose-fits)) and `decon` ([edit-assist.md](edit-assist.md#decon)). No new work on them until a real project uses them; they keep working as written and keep their tests.

`production/rpresolve/grade.py` is a helper library, not a tool and not a
stub. It uses the standard library only and holds the LUT and `.drx`
apply-and-read-back code and the grade reader that `apply_grade` and
`timeline_items` use. It registers no MCP tool, and no `grade` or `match`
tool exists.

The offline tools never connect to Resolve. Every path they take must be
absolute, since the server's working directory is not the caller's.
`deliver_captions` writes `<stem>.srt` beside the render and moves
Resolve's `.ttml` to `~/.Trash/deliver-captions-<timestamp>/`, so it
keeps the write tools' plan-first contract below (dry run by default, the
real run only with its `plan_sha`, a journal line before and after) while
naming no project and taking no lock. It refuses inside any git working
tree and never overwrites an `.srt`.

## The rules the write tools keep

- **Name the project.** `project` must be the open project's exact name;
  `project_id`, when given, its unique id. The pin is re-checked before
  every change, so switching projects mid-run stops the write.
- **Plan first.** `dry_run` defaults to true and returns a `plan_sha`. A real
  run needs that `plan_sha` and is refused when the plan has changed since
  (files, media pool, items or grades differ).
- **An open squeeze leads the plan.** `ingest`, `assemble_timeline`, `cut`,
  `timeline_from_clips` and `vertical_apply` put one line in `warnings`, and
  at the head of the `summary`, for each copied card that has a clip whose
  squeeze nothing answers: no person's record, no BRAW tag, no lens with
  electronic contacts in the header, no `no_lens_squeeze` setting that
  covers it ([edit-methods.md](edit-methods.md), Anamorphic footage). The line names the card, the clips and the `card_set`
  call that answers them. Nothing is refused and no snapshot is taken: the
  clip is used as stored, so answer first and run the dry run again.
- **Warn and snapshot where the old guard refused (decision of 2026-12-10).**
  A write that reaches past what these tools made is no longer refused for
  that alone. Its dry run lists each such case in `warnings` and starts the
  `summary` with `WARNING: ...`; its real run takes a snapshot first.
  - A write onto a timeline whose name does not end ` [auto]` (`apply_grade`,
    `apply_effect`, `reframe_apply`, `transform_apply`, `stabilize`,
    `camera_sound`, `create_captions`, `trim_review_markers`, and
    `vertical_apply` onto a target that exists) first duplicates that
    timeline as `<name> [snapshot YYYY-MM-DD HHMMSS]` with
    `Timeline.DuplicateTimeline`. Resolve makes the copy current, so the
    timeline that was current is made current again and read back, and the
    copy's items per track are counted against the original's. The write then
    goes to the original.
  - A write that changes a pool clip or a project setting (`set_color_management`, `settings_set` with `scope` `project`,
    `relink`, `link_proxies`, `clip_keywords`, `clip_transcription` with `action` `transcribe`, `motion_deblur`, `camera_bins`, `retag_input_space`, `still_albums`, and `assemble_timeline` setting the
    Pixel Aspect Ratio of a clip already in the pool) first saves the open
    project and exports it with `ProjectManager.ExportProject` to
    `<project> YYYY-MM-DD HHMMSS.drp` (mode 0600) in `$RPRESOLVE_MCP_SNAPSHOTS`,
    else `snapshots/` beside the write journal
    (`~/Library/Logs/rpresolve-mcp/snapshots`). ExportProject writes the saved
    state, hence the save. The folder is refused inside `~/Desktop`,
    `~/Documents`, `~/Library/Mobile Documents` (iCloud) or any git working tree.
    Once the new `.drp` is verified the folder is pruned to the newest 20
    files of that name pattern (`snapshot.KEEP`); other files there are left
    alone. The record lists them in `pruned`; a prune that fails is reported
    in `prune_error` and never stops the write.
  - Each snapshot goes into the result's `snapshot` list and its summary, a
    `snapshot` journal line written before the write goes on, and the
    `finished` line. A snapshot that fails, or whose journal line cannot be
    written, stops the write: nothing is written.
  - `queue_render` and `set_current_timeline` on a timeline a person made warn
    and take no snapshot: neither changes the timeline. `extras_package` takes
    none either: it changes the application, which no project snapshot holds.
  - What the old exceptions do now. `set_color_management` warns on a project
    that has timelines or clips. `relink` with `online` true also plans an
    online clip that has another file verifying as the same take. In
    `assemble_timeline`, a clip holding another non-square Pixel Aspect Ratio is
    replaced with a warning, while it still reads what the dry run saw; a BRAW
    file with a person's squeeze record is set with a warning that Resolve also
    desqueezes it by its own tag (`PAR` accepts the factor as text, `1.5`, and
    `Square`; found on Resolve 21.2 on the sandbox, where `1.50` and a preset
    name such as `Cinemascope` were refused; on 21.2.1 `2` read back `Square`
    and `2.0` was taken, so a whole factor is written with its `.0`). `clip_keywords` appends keywords
    after a clip's own (kept byte for byte, duplicates skipped) and replaces
    another `Description` with a warning, while it still reads as it did at plan
    time; the prior keywords and description go into the journal (an `undo`
    line) and the result before the first write. `relink` journals every old
    path against its new one, so a relink can be undone by relinking back.
- **Still refused.** These are input checks or integrity, not policy: a project
  name or id that does not match the open project; a real run with no
  `plan_sha`, or one the plan no longer matches; the lock held elsewhere; an
  item index off the track or given twice, or an entry with nothing to set; a
  clip not found, offline or named by two clips (reported, never guessed); a
  relink file that does not verify as the same take (never on a name alone);
  starting a delivery render (`queue_render` queues only; only
  `quick_export_review` with explicit `personal_mode: true` starts a local
  review export on an ` [auto]` timeline); opening or closing a project, or
  creating one without `create_project` in explicit `personal_mode: true` with
  `confirm_switch_from`; a remote grade version (it is shared with every timeline using the
  clip); a graph that is not default unless `overwrite` is true; a new timeline
  whose name exists or does not end ` [auto]`; `camera_sound` onto an A1 that
  holds items; `create_captions` on a timeline that has subtitle items; a
  marker on a frame that holds one; a write while a render runs. After a real
  grade, framing or transform run, every item on other timelines (snapshots
  included) that uses the same media is compared with before, and any change
  is reported as a leak.
- **Settings the first custom write changes are reported, never corrected
  (opt-in guard).**
  `cut` and `sync` switch each new timeline to custom settings
  (`useCustomSettings` 1). A Blackmagic forum report (board 12, topic 212784;
  Windows and Linux, Resolve 20.3 to 21.1.1; none from a Mac) says that write
  also changes colour management, input and output scaling and the monitor
  format, and that some of those keys cannot be set back. The guard has not
  yet run against a live project, so what happens on this Mac is not known.
  **The guard is off by default.** It reads settings through
  `Timeline.GetSettings()` (else `GetSetting()` with no key), and
  `GetSettings()` on Resolve 21.1.1.10 is unconfirmed. A call that hangs
  inside Resolve cannot be caught by a try/except, so the guard makes no
  whole-settings read until someone turns it on. With it off, `cut` and `sync`
  make no `GetSettings()` call and no `GetSetting()` call without a key (they
  still read back single keys such as the frame rate and the input scaling),
  `settings_drift` is null on every timeline's entry,
  `settings_drift_rows` is empty and nothing is warned. To enable it, set
  `RPRESOLVE_SETTINGS_GUARD=on` in the MCP server's environment (`1`, `yes`
  and `true` also work; any other value, `off` included, leaves it off),
  then restart the server (with the Claude CLI, add
  `-e "RPRESOLVE_SETTINGS_GUARD=on"` to the registration, as for
  `RPRESOLVE_CONFIG` above). Make the first measurement on a scratch project,
  never a client project.
  With the guard on, each tool reads the timeline's settings before and
  after its writes and names any key that reads differently, apart from the
  ones it wrote on purpose (the custom flag, the frame rate, the size). The
  result carries it as `settings_drift` (on each timeline's entry) and
  `settings_drift_rows` (a list on the whole result), and the summary names
  it SETTINGS DRIFT. A 16:9 or a sync
  timeline is compared with itself before the write; a 9:16 or 1:1 with the
  16:9 it was copied from. Nothing is set back, and `exit_status` and `plan_sha`
  are the same with the guard on or off; a failure's message gains a short
  settings-drift clause when the guard is on and found drift. SETTINGS NOT CHECKED
  means the settings could not be read, or the last reading failed, so the
  comparison is missing or partial; the result's `notes` say why. Only keys
  that both readings hold are compared, so a few that exist only on a custom
  timeline are not seen.
- **Renders are queued, never started.** `queue_render` refuses a timeline whose
  name does not end `[auto]`, while a render runs and when the output file already exists. Resolve cannot read
  back the Deliver page's settings, so the tool puts back the format and
  codec and lists the fields it changed but cannot restore (target folder,
  name, size, video and audio on, and for a destination the frame rate,
  audio, colour tags, captions and Data Burn-in too). A destination job is
  queued in Single clip mode, read back first, and the mode is put back
  after; the result also lists the render settings the job takes from the
  Deliver page as it stands (`carried_over`).
- **Deliverables by destination.** `queue_render` takes a `destination`,
  with `name` and `target_dir`, and nothing else: the render presets, with
  their `preset`, `output_dir` and `custom_name` arguments, are gone, and a
  call that still passes one is refused before it runs, with a message that
  says to give a `destination`. It names
  the file by the house rule (a clip name, `<Client>_<slug>_master.mov`,
  or for a montage destination such as `social_9x16_music`
  `<Client>_<slug>_<aspect>.mp4`) and also refuses when a fixed-size
  destination gets a timeline of another shape (a 9:16 destination wants
  the 9:16 copy), when the folder sits under
  `/Volumes` with its share unmounted, when it is inside any git working
  tree, for a sidecar destination when a caption file under the file's
  stem (.srt, .vtt, .scc, .ttml or .xml, in any case) exists, when a queued
  job already writes the same file, and when captions are wanted but the
  timeline has no subtitle track. It only warns, and still queues, when a
  master or montage name's client differs from the client prefix of files
  already in the target folder or in any destination's subfolder of it
  (`Acme` beside `AcmeCo`): one project keeps one prefix (live-tested 2026-11-11: the warning compares prefixes case-sensitively, names up to three of the other-prefix files and this job's prefix, does not change the `plan_sha`, and the job is queued with `exit_status` 0). The file is written to `<target_dir>/<destination key>/` (for example `.../social_9x16_music/Client_slug_9x16.mp4`); the folder is made if missing and named in `made_folder`. The aspect in a montage name comes from the destination, so a name part called `aspect` is refused. A destination whose config `target_dir` is null (`social_9x16_music` ships that way) is refused with "no target folder" unless the call passes `target_dir` (a folder outside any git tree) or a config overlay sets it. Each Deliver field goes in its own `SetRenderSettings`
  call; if Resolve refuses a required one, nothing is queued. The result
  shows what Resolve's job list holds and names the fields it does not
  report. When the job list holds different values, the job is still in
  the queue: the summary says so and names the job to remove or check
  (only a run that queued nothing says FAILED); `deliver_check` on the rendered file covers those. See the
  Deliver section of `resolve-template-spec.md`.
- **Dual-system sound is placed, never retimed.** `sync` refuses a
  measurement that is not a match (and says which windows agree on which
  offset), places the other recording at the measured offset (the drift
  line at the overlap's midpoint) rounded to a frame, and reports when
  that rounding plus half the drift leaves either end of the overlap more
  than half a frame out, with the retime that would cancel the drift. `AutoSyncAudio` changes the clips it links, so it runs only on
  clips the same call imported into its own new bin, and its result is
  compared with the measured offset through a second ` [auto]` timeline.
- **Stabilization changes the item, and is not read back.** `stabilize`
  calls `TimelineItem.Stabilize()` on ` [auto]` timelines (another is
  snapshotted first, with a warning) and only on the
  items its dry run listed (`plan_sha` covers the timeline, the track, the
  item ids and their source frames; `max_items` shortens the list before it is
  hashed, so a sample and the full run have different plans). Each item's
  result is the bool `Stabilize()` returned plus its elapsed seconds. Nothing
  else is checked: stabilization does not show in `GetProperty`, so
  `verified` is false in every result and a True means only that Resolve said
  so. Judge a sample by eye before the rest. The stabilizer's mode, strength,
  smooth and zoom are whatever the item has on the Color page; the API cannot
  set them. The call is long and the Resolve lock is held throughout, so other
  Resolve tools wait and may report Resolve as busy. A cancel or an error
  between items stops there and the journal's finished line keeps the items
  done so far.
- **Markers only.** `trim_review_markers` adds markers to an ` [auto]`
  timeline (another is snapshotted first, with a warning) and reads each back; it never cuts, ripples, moves or deletes,
  and refuses a row whose frame already holds a marker.
- **The UI is put back.** `DuplicateTimeline` makes the copy current and
  `ApplyGradeFromDRX` opens the Color page; queueing makes the timeline
  current; `create_captions` makes the timeline current and opens the Edit
  page; `sync` and `timeline_from_clips` make each new timeline current to
  place clips on it (and, `sync` importing, opens its bin);
  `trim_review_markers` makes the timeline
  current while marking; `stabilize` makes the timeline current, opens the
  Color page and moves the playhead to each item. The current timeline, playhead, page and media
  pool folder are restored after each, and any restore problem is in the
  result.
- **One writer at a time.** Every Claude Code session starts its own server,
  so all Resolve access takes a lock at `~/Library/Caches/rpresolve/resolve.lock`,
  shared by every session's server. `resolve_status` waits up to 5 s,
  the other reads 10 s and writes 30 s, then report Resolve as busy.
- **A record of every write.** A real run writes a synced "started" line to
  `~/Library/Logs/rpresolve-mcp/writes.jsonl` (mode 0600) before touching
  Resolve and a "finished" line after, which names what was created and
  any timeline a failed build left behind (`left_behind`). If the started
  line cannot be written, the write does not happen.
- **Calls that are never made, and one place that writes.** A test scans the
  non-test `.py` files under `production/` (everything except the top-level
  `production/tests/`), the script and the launcher among them.
  It fails any file that names `LoadProject`, `CreateProject`, `SaveProject`,
  `StartRendering`, any `Delete*`, `eval`, `exec` or one of the other calls that
  close, import, restore, archive or export a project, as a name or a string.
  The audited exceptions (`ALLOWED_DELETES` in `tests/test_mcp_writes.py`)
  each hold inside a named function only: `rpresolve/snapshot.py` (`SaveProject` and
  `ExportProject` before a pool-clip or project-setting write),
  `rpresolve/resolve21.py` (`CreateProject` and `RenderWithQuickExport`, gated
  behind explicit `personal_mode: true`, with `confirm_switch_from` on project
  creation and local-only ` [auto]` review export), what `assemble_timeline` and
  `create_captions` clear out of their own run, the contract probe's scratch
  objects, and the five deletes a person can ask a write tool for:
  `DeleteEffects`, `DeleteVersionByName`, `DeleteColorGroup`, `DeleteStills`
  and `DeleteRenderJob`, each in a small function of its own.
- **A delete names one thing.** `item_effect_set` `remove`, `color_versions`
  `delete_version` and `delete_group`, `still_albums` `delete_stills` and
  `render_job_delete` take the thing by id, index or exact name, and none takes
  "all". The way back comes first: a copy of the timeline, an ` [auto]` one too,
  checked to hold the effect or version (a `.drp` as well when it does not), or
  a `.drp` for a group, stills and a render job. Only the newest 20 `.drp` files
  are kept, so copy one elsewhere to keep it longer. Afterwards the named thing must
  be gone and everything beside it must read as before.
  It also fails any file outside `production/rpresolve/` that names a call on
  its list of Resolve write calls (`ImportMedia`, `SetLUT`, `AddRenderJob`,
  `OpenPage`, `LoadRenderPreset`, `GrabStill`, `Quit` and the rest) or a name
  that starts with a change verb (Set, Add, Create, Import, Load, Save, Grab,
  Export, Convert, Render and the others). It is a name tripwire and nothing
  more: a call built at run time (a string assembled and passed to `getattr`)
  and a direct python import of Resolve's own module are not caught, and test
  files, the hand-run live harness `production/tests/live_mcp_sandbox.py`
  among them, are not scanned. The library and this server are the only code
  the scan allows those write calls in.

## The command-line script

`resolve_workflow.py` no longer writes to Resolve. A write goes through the
server above: the project is named and pinned, the plan is shown first, the
real run needs its `plan_sha`, every change is read back, and each real run
leaves a journal line. The script's write commands kept no journal, made the
dry run and the `plan_sha` optional, and several acted on whatever project or
timeline was current. `render --start` started every queued job and
`clear-queue` deleted every queued job, the ones the server had queued
included. They are retired, not hidden: running one exits 2 and says what to
use instead (the table below says the same), without connecting to Resolve.

| Retired command | Do this instead |
|---|---|
| `new-project` | For client projects, create the project by hand in Resolve, then run `set_color_management` (`managed` or `managed-dwg`) on that fresh project. For personal or scratch projects, `create_project` with explicit `personal_mode: true` and `confirm_switch_from` creates a fresh project, applies `managed-dwg` colour management (and optional Project Settings preset or frame rate), and reads every setting back. `ingest` refuses a project that is not DaVinci YRGB Color Managed, and makes its own camera bins and a Review bin; it does not make the old Audio, Selects, Timeline, Graphics and Exports tree. |
| `import-media` | `ingest`: media goes under camera bins in `parent` (default `Source`) and each clip's Input Color Space and Data Level are tagged from `detect`. There is no custom bin and no clip colour; `timeline_items` shows each item's input colour space. |
| `build-timeline` | No tool builds an intro and outro timeline: make it by hand. `cut`, `sync`, `duplicate_timeline_auto` and `timeline_from_clips` make ` [auto]` timelines; `timeline_from_clips` is the one for "these clips, in this order" (a test ladder, a camera comparison, a selects reel). |
| `add-subtitles`, `auto-subtitle`, `captions` | `create_captions` on an ` [auto]` timeline. An `.srt` cannot be placed by script on Resolve 21: use File > Import > Subtitle by hand. |
| `render`, `render-all`, `deliver-queue` | `queue_render` with a `destination`, a delivery destination in `resolve-config.json`, under the house file name. It queues the job and never starts it; a person starts the render on the Deliver page. `render-all` is one `queue_render` call with `destinations`. The four render presets `render` and `render-all` took (`youtube`, `linkedin`, `master`, `story`) no longer exist; the Deliver section of `resolve-template-spec.md` lists the destinations and their frame sizes. |
| `clear-queue` | `render_job_delete` takes one job out by its id. No tool clears the queue: do that on the Deliver page. |
| `apply-lut`, `apply-drx` | `apply_grade` on an ` [auto]` timeline. A `.drx` needs a label manifest beside it, a hand-written `<name>.json` holding `{"num_nodes": 3, "labels": ["CST IN", "", "CST OUT"], "enabled": [true, false, true]}`: the node count, the node labels and which nodes are switched on, as the graph should show them after the apply, so the result can be read back (any key may be left out; `enabled` is read with `GetNodeEnabled`, Resolve 21.2). The `--camera` filter by clip colour is gone; choose items by number with `items` (`timeline_items` lists them). |
| `open-page` | No tool of its own. `Resolve.OpenPage` exists; `stabilize`, `create_captions` and `apply_effect` (its retime fallback) switch pages themselves, and the command is otherwise left to a person: click the page tab in Resolve. |
| `export-project` | No tool. `ProjectManager.ExportProject(name, path)` is a documented call; the toolkit leaves it to a person by policy. Export the project by hand in Resolve: from the Project Manager, or with File > Export Project Archive. The command only wrote a project file to disk and changed nothing in Resolve; it is retired with the rest. |
| `ingest`, `cut`, `sync` | The tools of the same names. |
| `trim-review --markers` | `trim_review_markers`. |

The menu paths this table gives for creating and exporting a project
(Project Settings > Color Management > Color science, the Project Manager,
File > Export Project Archive) are written from memory and have not been
checked against a live Resolve; the labels may differ by version.

Still in the script: `python3 resolve_workflow.py --help` lists the commands,
one line each, and `<command> --help` gives a command's flags. Each command is
one module, `rpresolve/cmd_<name>.py` (the name with its hyphens as
underscores), whose docstring says what it does; from `production/` it also
runs alone as `python3 -m rpresolve.cmd_<name>`. The script finds the modules
at import, so a new command adds its module and its tests and edits no shared
file, this one included (`rpresolve/cli.py` says how).

- Read Resolve and change nothing (Resolve Studio must be running):
  `list-timelines`, `info`, `audio-state` and `fusion-dump export`.
- Every other command never connects to Resolve, except `fusion-dump export` below.

`fusion-dump` checks a Fusion node tree by a second route. `export` calls
`ExportFusionComp` on one timeline item (`--project`, `--project-id`,
`--timeline`, `--item`, optional `--track` and `--comp`) and writes only the
`.comp` file: it exits 2 when the open project's name or id differs, and refuses
an output inside any git tree. `parse` turns a `.comp` or `.setting` into a JSON
tree of nodes, links and modifiers, offline. `diff tree.json intended.json`
lists missing and extra nodes, type mismatches and missing and extra links, and
exits 1 when any exist. The tree shape is in `rpresolve/fusiondump.py`.

A command has an MCP tool when one of the same name with underscores is in
[Tools](#tools); `info` is covered by `resolve_status`, `list_timelines` and
`render_queue_status` together. A command with a tool keeps a few flags the
tool lacks: the script's `sync-measure` takes `--ref-stream` and
`--other-stream`, and its `survey` takes `--projects-dir`, `--metadata-cache`
and `--no-metadata-cache`, none of which the tools do.

`audio-state` reads one timeline's audio from Resolve and changes nothing: the
audio tracks (type, name, on or off, item count), each audio item's `Audio*`
properties (volume, Voice Isolation, Dialogue Leveler, as the item reports
them) and its source's audio mapping, the Deliver page's format, codec and
render mode, the audio codec, sample rate and bit depth of the render jobs
queued for that timeline, and the project's loudness-meter settings. `-o`
writes the JSON (refused inside any git tree). The report ends with what the
API cannot read: the mixer, clip and track EQ, Dynamics and effects, the AI
Music Remixer, the Deliver page's Audio tab and render range (written by
`SetRenderSettings`, never read back), and loudness itself. `deliver-check
--audio-state FILE`, and the `deliver_check` tool's `audio_state`, add rows
`job_audio_codec`, `job_audio_sample_rate` and `job_audio_bit_depth` that
compare the queued jobs with the destination (SKIP when no job reports a
field).

`queue_render` puts the Deliver page back through `rpresolve.renderguard`: the
format and codec, the render mode and the timeline's mark In and Out are read
before, set back (also when the queue raises) and read again, and a value that
did not come back is a warning. Resolve has no `GetRenderSettings`, so
`AudioSampleRate` and the `SelectAllFrames` render range cannot be read or put
back; the result's `render_guard.hand_reset` and the summary name them. The
guard also restores any touched key when a Resolve does answer
`GetRenderSettings` with a dict. The render options `FlatPass` and
`DisableSizingAndBlankingOutput` go to off after a job that set them, also when
the queue raises, and a warning says so; a job queued next would take them. It never starts a render.

`perceive --targets` also writes `targets.json` for a private reference library;
see `reference-library.md`.

`audio-report` measures one audio stream, whole or between `--start` and
`--end`, and writes `audio-report.json`, `loudness.png` (short-term and
momentary loudness over time, silences shaded, clips and clicks marked) and
`spectrogram.png` into the `-o` folder, which is refused inside any git
tree. The JSON holds integrated loudness, LRA and true peak (read as
`deliver_check` reads them), per-channel peak, RMS, crest factor, DC and
clip runs, clicks, silences, dropouts, stereo correlation and balance,
octave balance, and flags, each flag with its value, threshold and first
times; `--ref` adds a reference file's numbers and the difference.
`--dest` or `--target` sets the loudness target. Every threshold is a
working default, not a standard. It measures and does not listen: a clean
report does not mean a voice is clear, so a person still hears the hardest
passage as an A/B before a mix is called done.

`sting-sync` re-measures each hit of an intro's sound sting from the audio and
checks it against the lockup's picture keyframes: signed offsets in frames and
ms, FAIL first. It has no tool; exit 0 pass, 1 any FAIL, 2 an input missing or
breaking the contract.

To run a read-only command from a terminal, export the two variables the
registration above sets (`RESOLVE_SCRIPT_API` and `RESOLVE_SCRIPT_LIB`).
`rpresolve.api.connect` adds Resolve's `Scripting/Modules` folder to the
import path itself, so `PYTHONPATH` is needed only for a Resolve installed
somewhere else.

## Where output goes

Output files name media and words, so they are refused inside any git
working tree, not just this one. A result too long for one reply pages
with `offset` and `limit` and writes every row to
`~/Library/Caches/rpresolve/mcp` (or `$RPRESOLVE_MCP_OUT`); pass `out` to
choose the file.

## Scripting API audit

`resolve_status` compares Blackmagic's scripting `CHANGELOG.md` with
`SCRIPTING_AUDITED_DATE` and `SCRIPTING_AUDITED_VERSION` in
`rpresolve/mcp/tools_read.py`; set both after an audit. Last audited:
21.2.2 (changelog of 11 Dec 2026), read against the code on 2026-12-25. The
21.2.1 rows were first written on Resolve Studio 21.2.1.7, 2026-12-10. Each item
of the two changelogs, checked in `DaVinciResolveScript.pyi`, 21.2.2 first:

| Change | Here |
|---|---|
| `CompoundClip` object, from `GetCompoundClip` on a timeline item or a pool clip, with the inner tracks, items, markers, stills and edits | Unused: no tool builds or opens a compound clip. Only `contract-probe` looks for it, reads only. |
| Compound clips need `OpenInTimeline` before track and delete calls | Not used, as above. |
| `MediaPoolItem.SetClipProperty` applies custom FPS values | Used: `link_proxies` sets a clip no timeline uses to the rate it was filmed at (`FPS`), reads it back and says when it did not take. Whether a rate that failed before takes now is not run live. |
| `TimelineItem.SetClipEnabled` works inside a compound clip that is not open | Used: `clip_state` `enable` and `disable`, on the items of a timeline only, where it ran on 21.2.2. Inside a compound clip it is not run live. |
| `TimelineItem` marker calls count from the clip on stills, single frames and adjustment clips | Read only: `copy_attributes` compares `GetMarkers` of the source and the targets. `trim_review_markers` uses the timeline's own markers, which this does not touch. |
| Database APIs deprecated for Project Library APIs (`GetCurrentProjectLibrary`, `GetProjectLibraryList`, `SetCurrentProjectLibrary`) | Unused. The toolkit never switches databases or libraries, and no tool opens a saved project. Could add the library's name to `resolve_status`, for a project name held in two libraries. |
| `Get/SetLeftOffset`, `Get/SetRightOffset` now fail on items that are not media-backed | Used: `GetLeftOffset` is read in `timeline_items` and in `apply_effect`'s frame check, both through a safe call, so a Fusion comp, generator or adjustment clip now reads `left_offset` null. Nothing sets an offset. |
| `TimelineItem.DecomposeInPlace` | Unused, not needed: no tool builds compound clips. |
| `TimelineItem.SetStart`, `SetEnd` | `SetEnd` is used: `assemble_timeline` trims each overlay still to its planned length with it and reads the length back. `SetStart` is unused. A span one frame off its plan ("item 29 is 30 frames, planned 29") is still reported and not trimmed, and `trim_review` applies no trim. |
| `Folder.SetName` | Unused, not needed: bins are named when made. |
| `GetClipProperty` option `skipEmpty` | Unused, not needed. |
| Render settings `RenderAtSourceResolution`, `DisableSizingAndBlankingOutput`, `FlatPass` | `FlatPass` and `DisableSizingAndBlankingOutput` are used by `queue_render` (`flat_pass`, `disable_sizing`), read back from the job list and switched off on the Deliver page after the job, as a live run on 21.2.2 on 2026-12-25 showed; no such job has been rendered. `RenderAtSourceResolution` is unused: by the stub it works in Individual clips mode only, and a destination job is one file in Single clip mode. |
| Remote rendering workstations | Unused, not needed: one machine renders. |
| `ImportTimelineFromFile` option `setProjectSettings` (default True) | Used: `import_timeline` passes False, so a file cannot reset the open project's settings. Run live 2026-12-10: a 29.97 FCPXML imported into a 24 fps project, every clip read back. |
| `Timeline.GetSelectedClips` returns transitions | Used: `save_powergrade` grabs only when the one item asked for is what is selected on the video tracks. |
| `Project.GetTimelineFromUniqueId`, `Timeline.GetItemsByUniqueIds` | Unused, not needed: every tool finds a timeline by walking the list, by id or exact name, and refuses a name two timelines have; items go by track position. |
| `SetFades` changes are saved with the project | Unused. May explain T18 (a music fade that read back and did not render); `assemble_timeline` keeps baking the fade until a render shows `SetFades` working. |
| A conflicting timeline name no longer opens a modal dialog | Used: every builder calls `CreateEmptyTimeline` and refuses an existing name first, so this only removes a way to hang. |
| Fusion calls deferred while a save is in progress | Used: `apply_effect` and `vertical_apply` build comps, and a snapshot saves the project just before a write. |
| README audio-mapping offsets were swapped | Not used: `SetAudioMapping` here sets `track_mapping` only (T39). |

No older stub was kept, so none was diffed; each change above was found in the
21.2.2 stub, or, where it names no call, in the changelog alone.

What the stub offers and no tool calls (by name, so a name two classes share
counts as called when either is; `contract-probe` is left out). A test holds the
first column to the code:

| Not called | Why |
|---|---|
| Photo page: `GetPhotoAlbumCount`, `GetPhotoAlbumByIndex`, `GetCurrentPhotoAlbum`, `SetCurrentPhotoAlbum`, `GetPhotoAlbum`, `GetPhotoList`, `GetCurrentItem`, `DeletePhotos`, `GetRatings`, `SetRatings`, `CreateEmptyPhotoAlbum`, `CreatePhotoAlbumFromPhotos`, `DeletePhotoAlbums`, `AddToPhotoAlbum`, `GetPhotosInPhotoAlbum`, `GetPhotoQuickExportRenderPresets`, `SetPhotoRenderSettings`, `RenderPhotosWithQuickExport` | Stills go through `rpstills/`. |
| Compound and Fusion clips: `GetCompoundClip`, `OpenInTimeline`, `CreateCompoundClip`, `CreateFusionClip`, `DecomposeInPlace` | No tool builds one. |
| Projects and libraries: `LoadProject`, `CloseProject`, `DeleteProject`, `ImportProject`, `ArchiveProject`, `RestoreProject`, `CreateFolder`, `DeleteFolder`, `OpenFolder`, `GotoRootFolder`, `GotoParentFolder`, `GetFolderListInCurrentFolder`, `GetProjectLastModifiedTime`, `GetProjectAttributesInCurrentFolder`, `GetCurrentProjectLibrary`, `GetProjectLibraryList`, `SetCurrentProjectLibrary`, `LoadCloudProject`, `CreateCloudProject`, `ImportCloudProject`, `RestoreCloudProject` | Which project is open is a person's choice. |
| Render control: `StartRendering`, `StopRendering`, `DeleteAllRenderJobs`, `GetRemoteRenderingWorkstations`, `SetRenderJobRemoteWorkstation`, `GetRenderJobRemoteWorkstation` | A person starts renders, and a delete names one job. |
| Presets: `GetRenderPresetList`, `LoadRenderPreset`, `SaveAsNewRenderPreset`, `UpdateRenderPreset`, `DeleteRenderPreset`, `ImportRenderPreset`, `ExportRenderPreset`, `SetQuickExportEnabledForRenderPreset`, `GetProjectSettingsPresetList`, `SaveCurrentProjectSettingsAsNewPreset`, `UpdateProjectSettingsPreset`, `DeleteProjectSettingsPreset`, `ImportProjectSettingsPreset`, `ExportProjectSettingsPreset`, `GetBurnInPresetList`, `LoadBurnInPreset`, `DeleteBurnInPreset`, `ImportBurnInPreset`, `ExportBurnInPreset`, `GetFairlightPresets`, `ApplyFairlightPresetToCurrentTimeline`, `GetAudioRenderFormats`, `GetAudioRenderCodecs` | A delivery destination sets each field itself. |
| The application: `Quit`, `GetVersion`, `IsStudio`, `SetHighPriority`, `DisableBackgroundTasksForCurrentResolveSession`, `GetKeyframeMode`, `SetKeyframeMode`, `GetLayoutPresetList`, `LoadLayoutPreset`, `UpdateLayoutPreset`, `SaveLayoutPreset`, `DeleteLayoutPreset`, `ImportLayoutPreset`, `ExportLayoutPreset`, `GetKeyboardPresetList`, `GetCurrentKeyboardPreset`, `LoadKeyboardPreset`, `DeleteKeyboardPreset`, `ImportKeyboardPreset`, `ExportKeyboardPreset`, `GetUserPreferencesPresetList`, `LoadUserPreferencesPreset`, `SaveUserPreferencesPreset`, `DeleteUserPreferencesPreset`, `ImportUserPreferencesPreset`, `ExportUserPreferencesPreset` | The person's own setup. `GetVersionString` gives the version. |
| Media storage: `GetMediaStorage`, `GetMountedVolumeList`, `GetFileList`, `RevealInStorage`, `AddItemListToMediaPool`, `AddClipMattesToMediaPool`, `AddTimelineMattesToMediaPool`, `StartCloneMedia`, `StopCloneMedia`, `GetCloneStatus`, `SetCloneToolSettings` | `ingest` imports by path, and card copies are made outside Resolve. |
| Pool clips and bins: `SetName`, `GetMediaId`, `GetTimeline`, `GetParentFolder`, `GetIsFolderStale`, `RefreshFolders`, `ImportFolderFromFile`, `DeleteFolders`, `MoveFolders`, `DeleteTimelines`, `CreateTimelineFromClips`, `CreateStereoClip`, `CreateMulticamClip`, `SetSelectedClip`, `ExportMetadata`, `GetThirdPartyMetadata`, `SetThirdPartyMetadata`, `UnlinkClips`, `UnlinkProxyMedia`, `LinkFullResolutionMedia`, `ReplaceClip`, `ReplaceClipPreserveSubClip`, `MonitorGrowingFile`, `GetClipMatteList`, `GetTimelineMatteList`, `DeleteClipMattes` | Not asked for. `timeline_from_clips` appends clip by clip, so each length is checked. |
| Analysis and speech: `AnalyzeForIntellisearch`, `ResetIntellisearchAnalysis`, `AnalyzeForSlate`, `PerformAudioClassification`, `ClearAudioClassification`, `SetTranscription`, `ClearTranscription`, `GenerateSpeech` | Not asked for. |
| Moving and cutting items: `MoveItems`, `DeleteGaps`, `SetClipsLinked`, `AutoAlignClips`, `RippleDeleteSilence`, `SetStart`, `SetLeftOffset`, `SetRightOffset`, `GetRightOffset`, `GetPosition`, `SetPosition`, `ImportIntoTimeline`, `InsertTitleIntoTimeline`, `InsertFusionTitleIntoTimeline`, `InsertFusionCompositionIntoTimeline`, `InsertAudioToCurrentTrackAtPlayhead`, `PerformMulticamSmartSwitch`, `FlattenMulticam` | The tools build new timelines and leave a person's edit alone. A scripted title ripples (T53). |
| Tracks and timelines: `Export`, `SetTrackName`, `SetTrackEnable`, `SetTrackLock`, `GetIsTrackLocked`, `GetTrackTypeAndIndex`, `GetStartTimecode`, `SetStartTimecode`, `ConvertTimelineToStereo`, `AnalyzeDolbyVision`, `SetVoiceIsolationState`, `GetSourceAudioChannelMapping`, `SetSourceAudioChannelMapping` | Not asked for; `interchange` writes FCPXML and EDL offline. |
| Item details: `GetType`, `GetSourceStartTime`, `GetSourceEndTime`, `GetFades`, `SetFades`, `AddFlag`, `ClearFlags`, `SetClipColor`, `ClearClipColor`, `GetStereoConvergenceValues`, `GetStereoLeftFloatingWindowParams`, `GetStereoRightFloatingWindowParams`, `UpdateSidecar` | Not asked for; fades are baked (T18). |
| Markers by custom data and marker deletes: `GetMarkerByCustomData`, `GetMarkerCustomData`, `UpdateMarkerCustomData`, `DeleteMarkersByColor`, `DeleteMarkerAtFrame`, `DeleteMarkerByCustomData` | Markers are added only. |
| Takes and Fusion comps: `AddTake`, `GetTakeByIndex`, `DeleteTakeByIndex`, `FinalizeTake`, `GetFusionCompByIndex`, `GetFusionComp`, `ImportFusionComp`, `DeleteFusionCompByName` | `color_versions` selects a take; a comp is emptied and used again, since the delete failed (T9). |
| Colour: `ResetAllGrades`, `ResetAllNodeColors`, `ApplyArriCdlLut`, `EncryptDCTL`, `GetClipsInTimeline` | A reset wipes a grade with no name in the call; ARRI and DCTL encryption are not asked for; group members are read item by item. |
| Covered by another call: `ExportCurrentFrameAsStill`, `GetCurrentClipThumbnailImage`, `GetTimelineFromUniqueId`, `GetItemsByUniqueIds` | `ExportFrame`, `ExportThumbnails` and a walk of the timelines. |

`GetProperty`, `SetProperty`, `GetSetting` and `SetSetting` are deprecated in the
stub's README and still called where a tool writes one value and reads it back;
`transform_apply`'s newer keys and `settings_set` use the replacements.

Pan and Tilt were re-checked on 21.2.1 (10 Dec 2026) with the stock
`tilt-fixture` (9:16 at scale entire image to fit), set through
`transform_apply` and exported with `export_frame`: `tilt-check` confirmed
both, every marker within a pixel. `TILT_CONFIRMED` stays `True`.

## FCPXML import

What Resolve Studio 21.2.0.6 made of a hand-written FCPXML 1.10 file
through `ImportTimelineFromFile` (spike S0, 2026-11-07, two lavfi clips at
30000/1001, a click track, a ProRes 4444 clip with alpha), read back through
`GetItemListInTrack` and `GetProperty`:

| In the file | What Resolve placed | Read back |
|---|---|---|
| spine `asset-clip`s | V1 and A1 items at the file's record positions and lengths | yes |
| `<transition name="Cross Dissolve">` with its `effect` resource | a 15-frame item named Cross Dissolve on V1, no media-pool clip, `GetLeftOffset` None | yes: position, length and name |
| `<transition name="Dip to Color Dissolve">` | a Cross Dissolve (the name is not mapped) | placed as Cross Dissolve |
| `<adjust-transform scale="1.2 1.2"/>` | ZoomX and ZoomY 1.2 | yes |
| `<adjust-transform>` with a keyframed `scale` | ZoomX 1.0 (keyframes, if any, are invisible to `GetProperty`) | no |
| connected `asset-clip lane="1"` (video with alpha) | V2, at its record position | yes |
| connected `asset-clip lane="-1"` (audio only) | A2, at its record position | yes |
| `<timeMap>` retime | an item of the right length whose media path reads empty and `GetRightOffset` negative: broken | no |

So `import_timeline` checks clips, static scale and transitions, and
`rpresolve.interchange` writes only what the first six rows cover: cuts,
cross dissolves, a static scale per clip, and lanes. Dips, keyframed moves
and speed changes stay hand steps on the Edit page.

## Framing

Every crop the toolkit plans, for the master timeline shape or a platform
version, keeps the subject's whole head. The rules, in `rpresolve/reframe.py`:

- **The head is above the face box.** Vision's face box stops near the
  brows, so the head's top is taken `HEAD_ABOVE` (0.6) face heights above
  it, and the check covers the head, not only the face.
- **Room above the head.** The crop moves up, never down, until the median
  head has `HEADROOM` (0.65) face heights of room above it and no sample's
  head is cut. Both values are tunable constants. HEADROOM came from the editor's
  hand fixes on two standing performers (a 2026-10 festival shoot), so those
  two clips are its calibration, not its proof.
- **Do nothing when nothing is needed.** The master shape starts from
  centre fill (the shot as shot). When that already keeps every head with
  its room, the plan's `move` is `none` and `reframe_apply` writes nothing.
  Platform versions start centred on the face, as before.
- **Fallbacks say why.** A head that runs past the top of the picture (the
  subject at the sensor's edge), or a crop that cannot give the room the
  picture holds without losing the face below, is `fallback` with the
  reason. A shot the camera framed tight passes with a note: nothing above
  the head was there to keep.
- **Squeeze is read.** An anamorphic source is planned on its desqueezed
  picture (width × squeeze). The squeeze comes from the manifest's
  `squeeze`, the `squeeze` argument, then what `rpresolve.squeeze` answers:
  a person's record on the card, the file's tag (BRAW writes `anamorphic`),
  1 for a header that shows a lens with electronic contacts, or the
  owner's `no_lens_squeeze` factor for a header with no lens. A clip of
  a copied card with none of those is refused, naming the card and the
  `card_set` call that answers it. Footage that is not a card copy is
  planned as 1.0, and the summary starts with a WARNING saying it was
  assumed. The S5II container carries no squeeze flag, so record it.
  The transform for a squeezed clip assumes Resolve fits its desqueezed
  picture once the clip's Pixel Aspect Ratio is set. No live run has
  checked that yet, so `reframe_apply` warns on every squeezed item.
- **BRAW is judged on stills.** ffmpeg cannot decode BRAW. Give `stills`
  (any size of the source's shape: Resolve's exported frames, a proxy) and
  `src`, the size Resolve reads (6048x4032 for the Pyxis). A still of
  another shape is refused, and stills are never removed.
- **Zoom never goes below fill** unless `allow_bars` is set.
- **Scene reads, off by default.** With `scene` (CLI `--scene`) each sampled
  frame also gets [the scene reads](scene-model.md#scene-reads-rpresolvescene): saliency,
  sharpness and frame-to-frame motion. Depth is not used (no model is
  compiled; it stays `null`). Where a face is found its rule stands; the
  saliency centre only breaks a tie between faces of like size (the review
  note says so, and `speaker_x` still wins). Where no face is found, the crop
  is placed on the median saliency box with the same fit, check and fallbacks
  as a face (no head to keep), the crop's status is `scene` in place of `pass` (no face was seen: a
  person should look; a crop that lands as `fallback` or `bars` keeps that status), and the span is flagged for review: saliency is
  weaker evidence than a face, and a salient region wider than the crop is
  `manual`. Each span records `scene` (`subject` face or saliency, `centre`,
  `spread` as the centre's standard deviation over the frame, `sharpness`
  ratio, `motion`, `depth` null, `move_type`), and each crop that holds records
  `move_type` and `composition`: `headroom_px`, `left_px`, `right_px`,
  `lead_px` (room on the side the subject moves toward; null for a hold),
  `negative_space` (the share of the crop outside the median subject box) and
  `safe` (the share of samples inside the central 95% of the crop). Numbers
  describe and never fail a crop. The move type is `hold`, `pan` (the
  subject's centre drifts 4% of the frame across the span) or `track` (15%);
  a frame that barely changes (motion at or below 0.005) is a `hold`. The
  crop itself stays static: the type is a record for a person or a later
  step, not a move `reframe_apply` makes, and the thresholds are untested on
  real footage. The manifest copy and framing-plan entries carry the new
  fields beside the old ones; `reframe_apply` and `vertical_apply` ignore
  them. With no scene data the plan is the plan it was, byte for byte.

Hand framing. Framing goes through `reframe_plan` and `reframe_apply` even for
a shot with no face. `reframe_plan` with `items` takes `hand`: the absolute
path of a JSON file mapping an item number (1-based, in the order of `items`)
to a crop centre, `{"1": {"x": 0.4, "y": 0.5, "zoom": 1.15}, "3": 0.62}`. `x` is a share 0
to 1 of the displayed (desqueezed) source width, `y` an optional share of its
height (default the middle), `zoom` an optional multiplier on the fill scale
(1 to 4, default 1; give an item's current Zoom here, or `reframe_apply`
writes the fill scale over it, and the crop centre clamps for the zoomed
width); a bare number is `x`. Two keys for one item (`"1"` and `"01"`) are
refused. A hand entry wins: an item
with an entry gets a crop at that centre whatever the face result (pass,
fallback, bars, manual, no_face, scene), at the widest scale that fills the frame
(times `zoom`), clamped to the picture exactly as a face centre is: status
`hand`, `source` `hand`, a review line saying that there is no head, so the
headroom and whole-head check does not apply, and, when a face crop was
replaced, a line naming it (`face crop at x=... replaced by the hand
entry`). `hand` counts like `pass` for `reframe_apply`. An item with no entry
is unchanged. A share
outside 0 to 1, a zoom outside 1 to 4, an item number that does not exist, or
`hand` without `items`, is refused before any frame is read. An entry that
cannot be used (a picture with no area) is not dropped: the item's review
list says so. Not run against a real Resolve.

### Subject, rule and true resolution

Each crop now records a `framing` block, on the crop and in the plan entry. The
TSV carries it as the columns `subject`, `rule`, `shot`, `look`, `eye_line`,
`third_px`, `native_px`, `deliver`, `margin`, `max_zoom` and `edges`. The
module `rpresolve/framing_rules.py` holds the numbers; its docstring is the
spec.

- **Subject:** `face`, `saliency` (no face) or `hand` (a hand entry).
- **Rule:** `face centre` (the default framing, `centre`), `centred`, `look
  room`, `as shot` (the master shape), `saliency` or `hand`. Framing `rules`
  swaps the face-centre rule for `centred` (the eye line on the upper third),
  or for `look room` in a wide frame when the face is turned. The MCP argument
  is `framing` (`centre` or `rules`, default `centre`); the CLI flag is
  `--framing`. Either way a rule gives the crop's starting point, and the head
  and room checks above still decide where it lands (`eye_line` and `third_px`
  report where).
- **Require native:** the MCP argument `require_native` (boolean) and the CLI
  flag `--require-native` flag every crop below native resolution, not only
  the ones a zoom pushed below it.

**True resolution.** `native()` counts the file's own pixels under a crop and
divides by the deliverable: `margin` is the smaller of columns over width and
rows over height. A margin of 1 is exactly native, and below 1 the crop is
upscaled by `1 / margin`. `max_zoom` is the margin of the crop that just fills
the frame: the most you can zoom over fill and stay native. Without
`require_native`, a crop is flagged only when the source is native at fill and
the crop's zoom loses it. With it, every crop below native is flagged.

Deliverables: 9x16 is 2160x3840, 16x9 is 3840x2160, 1x1 is 2160x2160, 4x5 is
2160x2700, and master is the timeline's own size. For an anamorphic file the
columns are counted in the file's pixels: the desqueezed width divided by the
squeeze.

`framing_rules.limits()` computed these. The 16:9 and 9:16 columns give the
widest crop's file pixels and `max_zoom`.

| Body and mode | File | Squeeze | 16:9 crop (file px) | 16:9 max zoom | 9:16 crop (file px) | 9:16 max zoom |
|---|---|---|---|---|---|---|
| PYXIS 6K, 6K open gate | 6048x4032 | 1 | 6048x3402 | 1.575 | 2268x4032 | 1.05 |
| PYXIS 6K, open gate, 1.5x lens (2.25:1) | 6048x4032 | 1.5 | 4779x4032 | 1.244 | 1512x4032 | 0.7, below native |
| PYXIS 6K, anamorphic 6:5 | 4832x4032 | 1.5 | 4779x4032 | 1.244 | 1512x4032 | 0.7, below native |
| PYXIS 6K, anamorphic 6:5 | 4832x4032 | 2 | 3584x4032 | 0.933, below native | 1134x4032 | 0.525, below native |
| PYXIS 6K, 6K 16:9 | 6048x3408 | 1 | 6048x3402 | 1.575 | 1917x3408 | 0.887, below native |
| PYXIS 6K, 6K DCI 17:9 | 6048x3200 | 1 | 5689x3200 | 1.481 | 1800x3200 | 0.833, below native |
| S5II, 6K open gate (3:2) | 5952x3968 | 1 | 5952x3348 | 1.55 | 2232x3968 | 1.033 |
| S5II, open gate, 1.5x lens | 5952x3968 | 1.5 | 4703x3968 | 1.225 | 1488x3968 | 0.689, below native |
| S5II, 5.9K 16:9 | 5888x3312 | 1 | 5888x3312 | 1.533 | 1863x3312 | 0.863, below native |
| S5II, 6K 17:9 | 5952x3136 | 1 | 5575x3136 | 1.452 | 1764x3136 | 0.817, below native |

Sizes are from the manufacturers' spec pages: [Blackmagic PYXIS tech
specs](https://www.blackmagicdesign.com/products/blackmagicpyxis/techspecs) and
Panasonic's [S5II](https://help.na.panasonic.com/?p=415581) and
[S5IIX](https://help.na.panasonic.com/?p=415721) pages. Resolve reads the
PYXIS open gate as 6048x4032, matching the Blackmagic row. The PYXIS page lists
the 6:5 anamorphic size but no squeeze, so the 1.5x and 2x rows are examples of
a lens, not a camera setting. The S5II records no anamorphic mode of its own:
its desqueeze is a display aid only, so its files carry no squeeze tag. Record
the squeeze on the card (`card_set`), or give `squeeze` yourself.

**The framing rules, and how far to trust them.**

- **Eye line at about a third from the top.** A convention: one source puts 33%
  as the ideal and 28% as "a subtle lack of headroom" ([Wikipedia, Headroom
  (photographic framing)](https://en.wikipedia.org/wiki/Headroom_(photographic_framing))).
  It is not a measurement.
- **Look room on the third line.** The face centre goes on the third line
  away from where it looks, so two thirds of the frame lie in front of it.
  This is derived from the thirds. No source gave a number for look room.
- **Shot size** (ECU, CU, MCU, MS, MLS, FS, WS) comes from the head's share of
  the frame height, with cut points at 0.75, 0.42, 0.29, 0.20, 0.135 and 0.09.
  They are derived from body proportions (about 7.5 heads tall), not measured.
  The label describes a crop and never fails it.
- **`EYE_DROP`** (0.2 face heights from the top of Vision's box to the eyes) is
  an estimate.
- **Look direction** is Vision's yaw. Its sign is unconfirmed on a real frame
  (`LOOK_CONFIRMED` is `False`), so a look-room crop is flagged for a person.
- **Edges.** A second face cut by the crop's edge is flagged. So is an edge
  band (4% of the crop) at 1.6 times the crop's mean luma and at least 96 of
  255: a screen, a window, a lamp. These describe and never move a crop.
- **9:16 platform safe zones** are third-party figures and are not implemented.

Every framing choice still goes to a person through the review loop before
`reframe_apply`.

The order on a live project: `reframe_plan` with `items` (offline) writes
the framing plan, `duplicate_timeline_auto` makes the ` [auto]` copy, then
`reframe_apply` writes the plan onto it, dry run first.

## Check it against a live Resolve

`tests/live_mcp_sandbox.py` runs the reads, the refusals and every write
tool it is given material for against a sandbox project, dry run then real
run, and then checks that nothing that existed before changed. Its
docstring lists the arguments; a write tool whose argument is missing is
named as not run at the end, and `tests/test_live_harness_coverage.py`
pins that every registered write tool has a case. It refuses to run unless
the open project's name contains "Sandbox" and its unique id matches the
one you pass. A pass writes `live-pass.json` beside the write journal
(date, commit, the tools run, a hash of `tools_write.py`); `resolve_status`
reports that pass and warns when the write tools changed since, or when no
pass is on record. Run it by hand; CI runs the offline tests only.

`tests/live_kit.py OUT` writes synthetic material for every optional
argument into a new folder outside any git tree (lavfi clips with sound, a
sync pair, a cut manifest with words, an FCPXML, a method manifest, a framing
plan and a reviewed crops.json) and prints the harness command for it. The
harness takes the pool clips and bins it needs from what its own `ingest` and
`sync` steps import, so that one run reaches every write tool but
`set_color_management`, which needs a fresh, empty project no tool makes.
`tests/test_live_kit.py` builds the kit and checks that.

The record of past live runs is in [resolve-traps.md](resolve-traps.md#live-runs-moved-from-resolve-mcpmd-2026-12-11).
