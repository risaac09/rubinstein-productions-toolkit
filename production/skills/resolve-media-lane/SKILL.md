---
name: resolve-media-lane
description: 'Route media-lane work (stills, colour, edit, sound, card offload, DaVinci Resolve) to the right tool in this toolkit and keep its safety rules, and run the secondaries check on every grade and every title. Use for "develop these RAWs", "build a LUT or a shot-match", "grade this", "balance the shots", "add a title", "build the timeline", "mix this dialogue", "export an EDL or FCPXML", "offload this card", any Resolve MCP tool call, and any Color page, Fusion, window, qualifier, mask or tracking work. Not for generated video or for client sends.'
---

# Resolve media lane

Pick the tool, run it the safe way, point at the doc. This skill does not restate the docs: when a flag or a number matters, open the doc named below. Paths are relative to the toolkit's `production/` folder.

## Secondaries check (every grade, every title, every build plan)

Answer these before a grade is called done, a title is placed or a build plan is shown. Write the answers into the build log, and put them beside the candidates when a choice goes to review. Read [color-page-tools.md](../../color-page-tools.md) before answering: it names the route for each tool.

Per shot:
1. Does part of the frame need its own exposure or colour (a face under, a sky clipped, a lamp of another colour)? Yes or no, and why. If yes, name a window shape or a qualifier, on its own node after the correction node.
2. Does that area move, or will the shot be repositioned or reframed after masking (`reframe_apply`, `vertical_apply`, an Edit-page transform)? If it moves, track the window forward and back, or use Magic Mask for a person or object. If it will be reframed, mask in Fusion, since a Color-page window follows the frame, not the subject (`resolve-traps.md`, T47; tutorial claim, not yet measured here). Say which, and why.
3. Should the look stay off skin or off the sky? If yes, key the look node, or use a layer mixer with the matte.
4. Would one ResolveFX do it better (vignette, glow, grain, Film Look Creator, noise reduction, deflicker)? Name it, or write none, and give its route from `color-page-tools.md`.

Per title:

5. Should the title sit behind the subject (a matte title with Magic Mask)?
6. Should it stick to a surface (Tracker or Planar Tracker)?
7. Does it have a motion spec that passes `python3 -m rpresolve.motionlint SPEC.json`?

A "no" with a reason is a full answer; a missing answer fails the check. The scripting API creates no colour-page node, window or qualifier (`resolve-traps.md`, "Things that cost time to find"), and Magic Mask needs strokes drawn on screen (`resolve-traps.md`, T21 and T35), so every "yes" is a screen step: write it as a `ui_steps` entry in the manifest (`edit-methods.md`) and do it by computer use, one batch at a time, with a read-back (`describe_grade`, or a frame at full size). Judge every read-back on a frame exported from the timeline (`export_frame`), never on a stale preview, with one exception: after a Magic Mask stroke or re-track, judge in the Fusion viewer or on a frame of a real render, because `export_frame` returned the old matte there (`resolve-traps.md`, T52). A grade or comp built once on screen is saved as a `.drx`, `.comp` or `.setting` and reapplied by API (`resolve-traps.md`, T19, T45, T46): a `.drx` with a tracked window goes in mode 1 or 2, and a Magic Mask never travels, so draw it again per clip.

## Route the task

| The task | Tool | Read |
|---|---|---|
| Copy a camera card and prove the copy | `offload.sh` (`id`, `copy`, `safe`) | the header of `offload.sh` |
| RAW stills: develop, finish, audit, A/B sheet | `python -m rpstills` | `rpstills-develop.md`, `rpstills-finish.md`, `rpstills-audit.md` |
| Colour: camera log to a working space, per-shot balance, looks, an iPad LUT pack | `python -m lutlab` (`cst`, `balance`, `shot-match`, `pack`) | `lutlab/README.md`, `lutlab-cst.md`, `lutlab-balance.md` |
| Sound: room tone, ducking, metrics, a mix | `rpresolve.roomtone`, `duckplan`, `dxmetrics`, `mixbuild` | `sound-assist.md`, `media-lane-quickstart.md` |
| Cut files for another editor (EDL, FCPXML, OTIO) | `rpresolve.interchange` | `interchange.md`, `manifest.md` |
| Edit assists and checks (word snap, word align, shots, beats, captions lint, pacing, best take) | `rpresolve.wordsnap`, `wordalign`, `shots`, `beats`, `captionlint`, `pacing`, `besttake` | `edit-assist.md`, `besttake.md` |
| Color page tools and effects: which to reach for, and which have an API route | the Resolve MCP tools below, or computer use | `color-page-tools.md` |
| Anything inside DaVinci Resolve | the Resolve MCP tools below | `resolve-mcp.md` |
| A colour, cut or mix choice that needs a person's eye or ear | stop and use the review loop | `media-review-loop.md` |

A copy-paste first run, then the whole lane in order and what stays a hand step: `media-lane-quickstart.md` ("The lane in one page" at its end).

Read-only checks also run as `resolve_workflow.py` commands, one module each in `production/rpresolve/`: `cmd_detect`, `cmd_measure`, `cmd_endcheck`, `cmd_selects`, `cmd_deliver_check`, `cmd_qc`, `cmd_pacing`, `cmd_besttake`, `cmd_captionlint`, `cmd_interchange`. List them with `resolve_workflow.py --help`.

## MCP tools

Call `resolve_status` first; Resolve is edited live by a person, so never assume which project is open.

Reads, which change nothing: `resolve_status`, `list_timelines`, `timeline_items`, `item_effects`, `media_pool`, `render_queue_status`, `job_status`, `audio_state`, `list_still_albums`, `list_extras_packages`, `validate_dctl`.

Offline, which never connect to Resolve and take absolute paths: `detect`, `survey`, `measure`, `endcheck`, `selects`, `reframe_plan`, `deliver_check`, `deliver_captions`, `deliver_fix_loudness`, `card_show`, `card_check`, `card_set`, `sheets`, `sync_measure`, `trim_review`, `shoot_table`, `qc`, `pipeline_proof`, `deliver_manifest`, `perceive`, `audio_report`, `overlay_check`, `ograf_template_check`, `edit_methods`, `balance`, `notes`, `shotlist`, `watch`, `music`.

Writes, each a dry run first: `ingest`, `set_color_management`, `settings_set`, `timeline_from_clips`, `camera_sound`, `import_timeline`, `assemble_timeline`, `duplicate_timeline_auto`, `set_current_timeline`, `cut`, `apply_grade`, `apply_effect`, `create_captions`, `queue_render`, `sync`, `relink`, `link_proxies`, `stabilize`, `reframe_apply`, `transform_apply`, `vertical_apply`, `trim_review_markers`, `clip_keywords`, `clip_transcription`, `motion_deblur`, `camera_bins`, `retag_input_space`, `cdl_apply`, `copy_grade`, `color_versions`, `node_set`, `auto_color`, `magic_mask`, `output_blanking`, `copy_attributes`, `clip_state`, `item_effect_set`, `export_frame`, `export_thumbnails`, `export_lut`, `save_powergrade`, `still_albums`, `smart_reframe`, `normalize_audio`, `create_project`, `quick_export_review`, `extras_package`, `insert_generator`, `scene_cuts`, `render_job_delete`.

Which to reach for:

- New project: a person makes it; `set_color_management`, then `ingest`. Clips already in the pool: `camera_bins` sorts a bin into a bin per camera; `retag_input_space` sets Input Color Space and Data Level from `detect` on a clip imported before `ingest` or tagged wrong (pass `clips` for just that one; a graded clip is a WARNING, since its look changes with its input).
- Read a whole edit: the `resolve-native` MCP's `describe_timeline` reads every track, item range, transition, marker, speed and fade in one call, without opening the timeline. Use `timeline_items` when a write needs this toolkit's raw track indexes; its reply is cut at about 83 rows.
- Know the footage before touching it: `detect`, `measure`, `sync_measure`.
- Build a timeline: `timeline_from_clips` for an ordered pull, `cut` for a manifest, `duplicate_timeline_auto` for a safe copy, `sync` for dual-system sound.
- Grade and frame: `apply_grade`, `node_set` to label, switch off or on, colour or cache a node that already exists (it creates none), `reframe_plan` then `reframe_apply`, `transform_apply` for a clip filmed sideways or upside down (check each on a rendered frame) and, in a call of its own, for opacity, crop, flip, anchor point, pitch, yaw and composite mode, `clip_state` to switch a clip off or on (off, it is in no render) or to set its render cache, `stabilize` on a sample first.
- Step 0 before `queue_render`: if the server runs with `RPRESOLVE_OVERLAY_CHECK`, a stale overlay refuses the queue; rebuild the overlay with the tool that wrote it, then retry.
- Captions and delivery: `create_captions`, `queue_render` (`destinations` queues one job each for several; `flat_pass` and `disable_sizing` are for a reference render without the grade or the framing), then after a person renders, `deliver_captions`, `deliver_fix_loudness` and `deliver_check` (its `ear_check` row stays owed until the reviewer logs it).
- Resolve's transcription of a pool clip: `clip_transcription` `transcribe`, wait with `job_status`, then `export`. Read the exported file through the tools that take a transcript; the result itself never shows text.
- A blurred clip: `motion_deblur` renders it to a new file and a new pool clip; the plan names every option, the result says where the file landed. A failed run may have rendered anyway, so look before a retry.
- A generator on a timeline: `insert_generator`, best at the end of the timeline, since an insert can split and move other items; read `changed` in the result. Cut a long export at its scene changes: `duplicate_timeline_auto`, then `scene_cuts` on the copy.
- Take one thing out again: `item_effect_set` `remove`, `color_versions` `delete_version` or `delete_group`, `still_albums` `delete_stills`, `render_job_delete`. Each deletes what the call names and never "all". Read the dry run to the person first when these tools did not make the thing.
- Trim review: `trim_review`, then `trim_review_markers`.
- Offline clips: `relink`.
- A function that needs an Extras package (an AI model): `list_extras_packages`, then the dry run of `extras_package`. An install is a download: show a person the package and its size and wait for their yes, each time.

## Safety rules (the server enforces them; do not argue with them)

1. **Dry run, then `plan_sha`.** Every write defaults to a dry run. Show the plan, then run for real with the `plan_sha` it returned. A changed plan is refused.
2. **Name the project.** For personal project creation, name the new project and confirm the current project before switching. For other writes, `project` must match the open project exactly, so switching projects mid-run stops the write.
3. **Warn, snapshot, then write.** A write that reaches past what these tools made (a timeline not ending ` [auto]`, a project that is not fresh, a clip's other description or pixel aspect ratio, an online clip with `relink`'s `online`) is not refused for that alone: its dry run starts the summary with `WARNING`, so show those lines to the person before the real run. The real run duplicates the timeline as `<name> [snapshot <date time>]`, or exports the project as a `.drp`, before it writes, and writes nothing when the snapshot fails. `resolve-mcp.md` has the details.
4. **A person starts delivery renders.** In personal mode only, `quick_export_review` can render a local review file from a timeline ending in ` [auto]`. A timeline that is not `[auto]` is queued with a warning.
5. **Outputs never go inside a git repository.** Most tools here refuse such a folder (`media-lane-quickstart.md`, "The lane in one page", lists which); give every one an output path outside any clone.
6. **Tool results stay private.** They name media, people and transcripts. Never paste them into a commit, a pull request, an issue or anything public.
7. **Numbers are not taste.** No tool here is an ear or eye check; hand those decisions to `media-review-loop.md`.

## When it fails

Read the reason the tool printed before retrying. A refusal (a git-tree output, a stale `plan_sha`, a wrong project name) is the rule working: fix the input, never route around it.
