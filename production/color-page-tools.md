# Color page tools: which one, and by which route

> **Status:** draft 2026-12-25. What each tool is for, and every page number, comes from the DaVinci Resolve 21.1 Reference Manual; nothing is quoted from it. The routes name this toolkit's MCP tools ([resolve-mcp.md](resolve-mcp.md)). Every tool named in a route is in that server's tool list. Tools that are planned and not built are named only under [Planned tools, not built](#planned-tools-not-built), and nothing under [Not tested yet](#not-tested-yet) is run live. What was measured live is in [resolve-traps.md](resolve-traps.md) under its trap number.

A lookup table for the [secondaries check](skills/resolve-media-lane/SKILL.md). Find the tool, see when it earns its place, take the cheapest route that works, and check the result on a frame. For how a control behaves, open the manual at the page given.

## Choose a route

Take the first that does the job.

1. **An API tool.** `cdl_apply`, `apply_grade`, `copy_grade`, `color_versions`, `save_powergrade`, `export_frame`, `stabilize`, `transform_apply`. Every write is a dry run first, then the real run with its `plan_sha`.
2. **A saved file applied by API.** Build it once on screen, save it with `save_powergrade` (a `.drx` and its manifest), and reapply it with `apply_grade`. A full-frame result with no key and no window can be baked into a LUT and put on a node with `apply_grade`.
3. **A screen step.** Write it as a `ui_steps` entry ([edit-methods.md](edit-methods.md)) and do it by computer use, one batch at a time, with a read-back.

The scripting API adds no node, window or qualifier ([resolve-traps.md](resolve-traps.md), "Things that cost time to find"), a Magic Mask needs strokes drawn on screen (T21), and no tool here adds a Resolve FX effect to a clip or switches a node. So route 1 reaches the CDL of a node that exists, a LUT on a node, a whole grade, versions and groups. Anything drawn, tuned, switched or added as an effect is route 2 or 3.

`apply_grade` and `cdl_apply` are in the server's default tool list. Most of the others need `RPRESOLVE_MCP_PROFILE=full` ([resolve-mcp.md](resolve-mcp.md)). If the running server does not list a tool named here, treat its rows as screen steps.

## Standing rules

1. **Correction before look, on separate nodes.** Exposure and balance sit on their own nodes ahead of the look, so either can change without rebuilding the other (manual p. 3041, 3408).
2. **Judge on an exported frame.** Run `export_frame` after the write and measure or look at that file. The viewer and a thumbnail can each be older than the grade (manual p. 3106, 3118-3119), and a grabbed still can be of another clip (T49). One exception: after a Magic Mask stroke or re-track, `export_frame` returned the old matte, so judge that in the Fusion viewer or on a frame of a real render (T52, measured on a Fusion Magic Mask; the Color page's is not measured).
3. **One decision per message for taste.** A choice between looks or strengths goes to a person through [media-review-loop.md](media-review-loop.md), one question at a time. A number from a frame check is evidence for that choice and never the choice.

## How to read the tables

- **Route.** A tool name in backticks is the MCP tool that does it. "`.drx`" is route 2: build on screen once, `save_powergrade`, then `apply_grade`. "Screen" is route 3 on each clip.
- **Effects.** Every effect is a screen step today: a `secondaries` entry of kind `resolvefx` becomes its `ui_steps` entry ([edit-methods.md](edit-methods.md)). "On a node" in a route marks an effect that needs a key, a second input or a set place among the nodes.
- **Check on a frame.** Each check compares frames from `export_frame`, before and after the change, except a Magic Mask matte (standing rule 2). Percentiles (P5, P50) are of luma unless the row says otherwise.
- **(Studio)** marks a tool the manual lists as Studio only.
- **Manual** is the page range in the 21.1 Reference Manual.

## Primaries and tone

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Primaries wheels (Lift, Gamma, Gain) | A cast, a wrong white balance, or shots lit differently that must match. The base correction before any isolation. | `balance`, then `cdl_apply` for slope, offset, power and saturation, only on a node that sees the CDL's code space ([code space](#a-cdl-and-its-code-space)). Wheels, contrast and temperature: screen, `.drx`. | On a patch that should be neutral, the spread of mean R, G and B falls, for example under 2 percent. | 3142-3150 |
| Primaries Log wheels | A fix or tint that must stay in the shadows, mids or highlights, mostly on log footage. | Screen, `.drx` | The change sits in the targeted third of the range and a ramp shows no inversion. | 3152-3156 |
| HDR palette | Wide-latitude footage; highlights or shadows shaped with no curve or key; the same control response across cameras under colour management. | Screen, `.drx` | Of P1, P50 and P99 only the targeted one moves 5 percent or more. Mean chroma holds within about 5 percent after an exposure-only move. | 242, 3055, 3143, 3155, 3160-3164 |
| RGB Mixer | A damaged channel; a two-tone look; a custom black and white. | Screen, `.drx` | The target hue shifts while a neutral patch keeps R, G and B within 2 percent. | 3055, 3183-3186 |
| Camera Raw palette | ISO, exposure or white balance fixed at the decode of a raw clip. | Screen only (Decode Using: Clip) | Against the default decode, the share of clipped pixels (99.5 percent and up) or crushed pixels drops. | 3055, 3135-3138, 3153 |
| Camera Raw project settings | One decode for a whole raw shoot before grading starts. | Screen (Project Settings) | After a project-wide change, only a clip without its own decode moves. | 3136-3138 |
| White balance eyedropper | A cast, with something truly white in frame. | Prefer `balance`, then `cdl_apply`, which leaves numbers on a node, under the same [code space](#a-cdl-and-its-code-space) condition. The eyedropper is a screen step and its result shows in no Primaries control. | The sampled patch has R, G and B within about 2 percent. | 3127 |
| Pick Black Point | Milky blacks, or a cast in the shadows. | Screen | P0.5 drops to between 0 and 3 percent with under 0.5 percent of pixels at 0, and the patch is neutral. | 3127-3128 |
| Chromatic Adaptation | A white balance change where both colour temperatures are known. | Screen | On a grey patch, R/G and B/G come within 1 to 2 percent of 1.0. | 3541-3542 |
| Color Space Transform | A project that is not colour managed, or a clip left out of colour management. | Project settings: `set_color_management`. The node: screen, `.drx`. | A grey card and a chart land on the expected values, with clipped pixels near zero. | 225, 238, 249, 3543-3544 |
| Keyframe Editor | Exposure or balance that drifts inside one take. | Screen only | The value at the middle keyframe lies between the first and the last. | 3057, 3061, 3453-3456, 3458 |

## Curves and hue tools

Every row here is screen, `.drx`. A curve with no key and no window can also be baked into a LUT and applied with `apply_grade`.

| Tool | Reach for it when | Check on a frame | Manual |
|---|---|---|---|
| Curves palette | A contrast shape finer than the wheels give, or one colour changed smoothly without a key. | Pixels outside the targeted tone, hue or saturation band move less than about 1 code value in 255. | 3036-3037, 3040, 3147, 3153, 3190, 3196 |
| Custom curves | A gentle S-curve on a flat shot; cool shadows and warm highlights; the low mids of a dark face. | P5 falls and P95 rises with P50 within 2 percent. | 3193-3197 |
| Soft Clip | Windows or sky that look harsh after a contrast boost; crushed shadows that need a gentler toe. | The share of pixels at maximum code drops while median luma holds within 1 percent. | 3198-3201 |
| Hue and saturation curves (the family) | Something that keys badly, such as moving foliage; a broad, natural colour change. | Hue, saturation and luma move in the target box and stay within 1 percent in a control box. | 3202-3204 |
| Hue vs. Hue | A cyan sky that should be bluer; a garment of another colour. | Median hue in the target moves by the planned angle and skin hue moves under 1 degree. | 3204 |
| Hue vs. Sat | Drawing the eye to one element, or calming a loud one. | Mean chroma in the target changes by the planned percent; other hues stay under 1 percent. | 3204-3205 |
| Hue vs. Lum | A deeper blue sky; a loud jacket darkened. | Median luma of the target moves as planned and its noise grows less than about 10 percent. | 3205 |
| Lum vs. Sat | Colourful shadows; over-saturated highlights. | Chroma below 20 percent luma drops as planned while midtone chroma holds within 2 percent. | 3205-3206 |
| Sat vs. Sat | A vibrance lift on a dull shot; only the most saturated objects pulled back. | Chroma P99 falls, or P25 rises, while the other holds within 3 percent. | 3206-3207 |
| Sat vs. Lum | Film-like density, where saturated colours go darker. | Median luma of the most saturated tenth drops; pale pixels stay within 1 percent. | 3207-3208 |
| ColorSlice | Rich sky and water with warm skin in one node; a secondary where a key would be noisy. | Chroma of a saturated patch rises while its luma falls or holds, with no flicker from frame to frame. | 3210-3215 |
| Color Warper | A recolour that curves would need two passes for. | The target box moves as planned and pinned colours change under 1 percent. | 3217, 3221-3223 |
| Chroma Warp | A deeper sky and yellower grass; skin held while a look moves the rest. | The sampled object's hue reaches the target and stays there after a later exposure change. | 3217-3221 |

## Isolation: windows, qualifiers, Magic Mask, depth

Each of these belongs on its own node after the correction node. Each is a screen step.

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Qualifier palette | A part of the picture with its own colour or lightness needs its own grade, and it has a clean range to key. | Screen. Key from the cleanest image upstream of the look. | After an exaggerated correction, at least 95 percent of target pixels change and under 1 percent of the rest. | 3038-3039, 3041-3042, 3239-3241 |
| 3D qualifier | A shirt, a sky, skin: a volume of colour sampled with strokes. Weak at luma-only keys. | Screen. Survives a `.drx` in mode 1 or 2 (T19). | The matte covers over 95 percent of the subject and under 1 percent outside, steady from frame to frame. | 3241-3245, 3256-3257 |
| HSL qualifier | The 3D key disappoints; a hue-only key under uneven exposure; a saturation-only key. | Screen. Through a `.drx`: not tested. | Through the key, a large hue turn shifts the target over 30 degrees and the rest under 2 degrees. | 3241, 3247-3249, 3253-3254 |
| Luma qualifier | Highlights warmed or shadows cooled; heavily compressed footage where a colour key is noisy. | Screen. Through a `.drx`: not tested. | The change shows below the luma limit and stays under 0.5 levels above the limit plus softness. | 3241-3242, 3255-3256 |
| Power Windows (the palette) | A face lifted, a distraction darkened, the eye led to one place. | Screen. Shape and track survive a `.drx` in mode 1 or 2 (T19). A window follows the frame through a reframe (T47, not measured). | Mean luma moves inside the window and stays within 0.5 levels outside its soft edge, on the first, middle and last frames. | 3037, 3056, 3266-3270 |
| Circular window | A face in any shot size; a soft oval of emphasis. | As Power Windows | Median face luma rises by the target while the corners change under 0.5 levels. | 3268-3269, 3272-3273 |
| Linear window | A doorway, a screen, a tabletop, a wall. | As Power Windows | Across each edge the transition is as wide as the softness, and the far side is unchanged. | 3269, 3272-3273 |
| Gradient window | A sky darkened or cooled fast; a falloff across one side. | As Power Windows | Row means ramp smoothly from the full change to under 0.5 levels past the transition. | 3270, 3272-3273 |
| Curve window | An irregular shape: a car, a skyline, a patch of light. The first pen shape on a node is its default window (T56). | As Power Windows | The difference covers over 95 percent of the object and under 1 percent outside the soft edge. | 3270, 3273-3274 |
| Magic Mask (Studio) | A person or object that no colour range separates: skin against wood, beige on beige, a subject who walks through frame. | Screen, on every clip. It never travels in a `.drx` (T19, T21). | Judged in the viewer or on a frame of a real render, since `export_frame` can return the matte from before a re-track (T52): on the first, middle and last frames the matte covers at least 95 percent of the subject and under 2 percent of the background. | 3281-3287, 3292 |
| Depth Map (Studio) | Foreground and background graded apart; fine edges such as fur; haze kept to the background. | Screen, on a node, with the node set to use the effect's alpha. Through a `.drx`: not tested. A subject who moves in depth leaves the band (T51). | The matte is near 1.0 on the subject and under 0.1 on the far background. | 3609-3611 |
| External matte (as a key, or an EXT MATTE node) | A matte made outside these palettes already exists. | Screen | The change is above 1 code value where the matte is white and near zero where it is black. | 3238-3239, 3268, 3421-3424 |
| Key palette inverts | Everything except the keyed subject gets the grade; a combined key flipped as one shape. | Screen | The matte before and after Output Invert sums to white at every pixel. | 3263 |
| Outside node | The subject one way and the surroundings another, from one matte. | Screen, `.drx` | Its difference is near zero inside the matte and present outside, with no halo at the edge. | 3263, 3417-3418, 3423, 3435 |
| Alpha Output | A keyed clip shows a lower track through it. The node must be wired to the output (T57). | Screen | With alpha exported, the keyed-out area is under 2 percent opaque and the subject over 98 percent. | 3390, 3427, 3446-3449 |
| Alpha Matte Shrink and Grow (Studio) | A key with a fringe to choke, holes to close or an edge to expand. | Screen, on a node | Matte area changes the intended way and the edge moves by about the radius. | 3577 |

## Tracking and stabilizing

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Window tracking (Tracker palette, Window mode) | A window must stay on a moving subject, or stick to a surface through a camera move. | Screen. The track survives a `.drx` in mode 1 or 2 and is dropped in mode 0 (T19, T45). Through `copy_grade`: not tested. | At the start, middle and end the subject stays at least 90 percent inside the window. | 3266, 3277, 3279, 3308-3315 |
| Stabilizer (Tracker palette, Stabilizer mode) | Handheld jitter; a shot that should look locked; a walking shot to calm. | `stabilize`, on a sample first. The tool does not verify the effect. Mode, cropping and smoothing: screen. | A fixed background point moves less from frame to frame than in the source, with no black edges. | 3308, 3312, 3502-3504 |
| IntelliTrack point tracker (Studio) | The subject passes briefly behind something, or the point tracker drifts. | Screen | After the occlusion the effect's centre is within 1 percent of frame width of the feature. | 3496 |
| Transform (Resolve FX) | An image pinned into a screen; a move that needs motion blur; a perspective change. | Plain position, zoom and rotation: `transform_apply`. The effect: screen. | Known points land within 2 px of their targets, with no black edge pixels unless wanted. | 3721-3723 |

## Noise, sharpness and texture

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Noise reduction (Motion Effects palette) (Studio) | Low-light or high-ISO footage; a grade that lifted noise into view. | Screen, on its own first node. Through a `.drx`: not tested. | Standard deviation in a flat patch falls 30 percent or more and a textured area keeps 90 percent of its local contrast. | 3055-3056, 3513 |
| Noise Reduction (Resolve FX) (Studio) | The same job where an effect is wanted. | Screen | As above. | 3644-3648 |
| Motion blur (palette, or Resolve FX) (Studio) | Fast-shutter footage that strobes. | Screen | A moving edge widens along the motion and static areas are unchanged. | 3513, 3681 |
| Blur palette: Blur | A background softened or a face hidden, inside a window. | Screen, `.drx` | Laplacian variance drops inside the window and holds outside. | 3042, 3056, 3520-3521 |
| Blur palette: Sharpen | Slightly soft focus; eyes or product detail. | Screen, `.drx` | Laplacian variance on the detail rises and flat-patch noise rises under 5 percent. | 3521-3522 |
| Blur palette: Mist | A diffusion-filter softness; harsh digital skin. | Screen, `.drx` | Fine detail falls a little, large edges stay, and luma rises a few points around highlights. | 3522-3523 |
| Gaussian Blur | A soft background or sign; a matte feathered. | Screen. A region: on a node. | Laplacian variance falls inside the matte and holds outside. | 3536 |
| Mosaic Blur | A face, plate or screen that must be hidden. | Screen, on a node with a tracked window | On every sampled frame the matte covers the whole face. | 3538 |
| Sharpen (Studio) | A slightly soft landscape or texture; eyes and hair without pores. | Screen | Laplacian variance in the target rises 20 to 50 percent and flat-area noise rises under 10 percent. | 3654 |
| Sharpen Edges (Studio) | Mild soft focus on noisy footage, where global sharpening would lift grain. | Screen | Edge gradients rise, flat areas change under 5 percent, and no halo shows. | 3655 |
| Soften and Sharpen (Studio) | Blemishes and wrinkles on a close face, with eyes and hair kept crisp. | Screen. On one face: on a node. | In a cheek patch mid-band contrast drops 30 percent or more and the finest band holds within 10 percent. | 3656 |
| UltraSharpen (Studio) | Slightly missed focus on a talking shot; a low-resolution clip. | Screen. A matte to limit it: on a node. | Laplacian variance on face and hair rises and the background holds within 10 percent. | 3657 |
| Contrast Pop (Studio) | Gritty local contrast on buildings, metal or landscape, in one tonal range. | Screen | Local contrast rises inside the chosen luma band and stays flat outside. | 3546 |
| Texture Pop (Studio) | Texture softened or brought out by detail size and tonal range. | Screen | Band-pass energy at the targeted scale changes as planned and mean luma and chroma hold within 1 percent. | 3691-3693 |
| Beauty (Studio) | A close face with no makeup; a complexion softened without a plastic look. | Screen, on a node behind a skin key | In the skin zone, fine local contrast drops 20 to 40 percent, eye and lip edges hold within 5 percent, and nothing outside the matte moves. | 3603 |
| Face Refinement (Studio) | A talking shot that needs gentle work on skin, eyes or face light. | Screen, with its face analysis | Across the clip the difference stays on the face and pixels outside change under 0.5 percent. | 3615-3618 |
| Detail Recovery (Studio) | Texture lost to noise reduction, softening or a hard look. | Screen, on a node: it takes two inputs | Fine detail in the zone rises toward the source's and median luma holds within 1 percent. | 3687-3688 |

## Light and lens effects

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Vignette | Attention held on a face; an edge falloff. | Screen | Corner luma falls by the planned percent, smoothly, with the centre unchanged. | 3568 |
| Glow | Neon and lamps that should bloom; a dreamy look. | Screen | Luma rises in a ring around sources, clipped pixels grow under 1 percent, and shadow median holds within 1 IRE. | 3590-3591 |
| Aperture Diffraction (Studio) | Street lamps or headlights at night that should star; glints on water or metal. | Screen | The change gathers around highlights and shadow median moves under 1 IRE. | 3585-3586 |
| Cinematic Haze | A wide shot that needs depth; an interior that wanted a haze machine. | Screen. Check its depth map first. | Far-zone blacks rise and far contrast falls 30 percent or more, while the near subject changes under 10 percent. | 3587-3590 |
| Relight (Studio) | A missing key light; light matched to another shot. | Screen, on a node: it makes a matte that the node then grades | The lit side rises by the target with a smooth gradient and the masked-out background changes under 0.5 percent. | 3625-3632 |
| CineFocus (Studio) | Deep-focus footage that needs subject separation; a rack focus made in post. | Screen | Subject sharpness holds within 10 percent, the background drops 50 percent or more, and no halo rings the subject. | 3529-3532 |
| Defocus Background | A busy background behind a talking shot. | Screen, on a node: it needs a key from a mask, window or qualifier | Background sharpness drops 60 percent or more and the face changes under 5 percent. | 3662-3664 |
| Sky Replacement | A washed-out sky; skies matched across days. | Screen, on a node: it needs a sky key, and a track on a moving camera | Inside the matte the sky reaches its target, the ground changes under 1 code value, and no bright halo sits at the edge. | 3670-3676 |
| Lens Distortion (Studio) | Barrel distortion from a wide or action camera; a vintage lens feel. | Screen | A straight line near the frame edge sags toward zero pixels, with no black corners. | 3737 |
| Lens Correction (Studio) | Bent door frames or horizons. | Screen | The bow of a known straight line falls below 2 px. | 3499 |

## Film look and finishing

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| LUT on a node | The look, late in the tree, with corrections ahead of it. | `apply_grade` with `lut`. The node must exist, and adjustments in the same node act before the LUT. | Clipped pixels and P99 before and after trimming what feeds the LUT. | 3482-3483 |
| Film Look Creator (Studio) | One coherent film look on any camera, as a base. | Screen. As a node in a template: `.drx`, not tested. | On a ramp and a chart, the tone curve and chroma against bypass, with no clipping beyond the source. | 3560-3561 |
| Film Grain (Studio) | Texture that unifies mixed cameras; a picture that looks too clean. | Screen. In a template: `.drx`, not tested. | In flat shadow, mid and highlight patches, the frame-to-frame deviation rises by the planned amount. | 3559 |
| Halation (Studio) | Night lights, candles, neon; hard light on water or white cloth. | Screen. In a template: `.drx`, not tested. | The difference gathers around bright edges, red above blue, and is near zero in dark flat areas. | 3565-3567 |
| Split Tone | Shadows and highlights tinted with opposing hues while greys stay neutral. | Screen | Shadow and highlight hues reach the chosen angles and neutral patches keep near-zero chroma. | 3567-3568 |
| DCTL (Studio) | A look or tool written as a script. | Screen. A new file needs a restart of Resolve before it is listed. | A grey ramp through it matches the formula within 1 code value. | 3547 |
| Blanking Fill | A narrow or tall clip inside a wider frame, where black bars intrude. | Screen | Dark pixels in the former bars fall to about zero and the picture area is unchanged away from the blend. | 3659-3662 |
| Adjustment clip | One trim or look over a section of the cut, on top of the clip grades. | Screen | With its track off, frames outside its range differ by 0. | 3375-3376 |
| Timeline grade | One change over the whole programme. | Screen. A `.drx` goes onto a clip graph only. | Frames from unrelated clips all shift the same way. | 3362, 3378-3379 |

## Repair

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Deflicker (Studio) | A timelapse that jumps; flickering lamps; a screen with rolling bars. Rapid variation only. | Screen | Over 30 or more frames, the frame-to-frame deviation of the zone's mean luma falls 70 percent or more. | 3640-3641 |
| Color Stabilizer (Studio) | Auto exposure or auto white balance that pumps inside a shot. | Screen, with its reference frame and analysis. Place it ahead of any grade. | Mean luma and the R/G and B/G ratios of a static region vary under about 1 to 2 percent across the clip. | 3545-3546 |
| Deband (Studio) | A banded sky or wall in 8-bit or heavily compressed footage. | Screen, on a node behind a mask, since without one it softens every edge | Across the gradient the largest luma step is 1 code value or less and detail outside holds within 1 percent. | 3639 |
| Chromatic Aberration Removal (Studio) | Colour fringes on high-contrast edges near the corners. | Screen; the correction is manual | Chroma within a few pixels of the edge falls 50 percent or more and flat areas hold within 2 percent. | 3635-3636 |
| Patch Replacer (Studio) | A wall fixture, logo or piece of litter to paint out. | Screen; tracked on a moving shot | The patch matches its surrounding ring within about 5 percent on several frames, with no change elsewhere. | 3651-3652 |
| Dehaze (Studio) | Smog or haze washing out a distant view. | Screen | In the far zone P1 drops and local contrast rises, and a near zone changes much less. | 3547 |

## Nodes, versions and gallery

| Tool | Reach for it when | Route | Check on a frame | Manual |
|---|---|---|---|---|
| Node Editor and Corrector nodes | Any grade with more than one step. One decision a node, so each can be switched and revised. | No API call adds or connects a node. Build on screen, `save_powergrade`, then `apply_grade` with `drx`. Switching a node on or off is a screen step. | With one node off, only its intended change goes. | 3041, 3053, 3385, 3388-3389, 3408 |
| Parallel Mixer | Several secondaries keyed from the same clean image, blended equally. | Screen, `.drx` | With each branch off in turn, the difference stays inside that branch's matte. | 3408, 3411-3412, 3415, 3435 |
| Layer Mixer | One isolation that must win over the rest, such as natural skin over a strong look. | Screen, `.drx` | Inside the skin matte, hue is within 2 degrees of the priority node's. Outside, it matches the look. | 3041, 3052, 3408, 3413-3414, 3435 |
| Custom Mixer | A dial between two grades, or a blend by channel. | Screen, on its own node | At blend 0 the frame matches input 1, at 1 it matches input 2, at 0.5 the channel means are halfway. | 3607-3608 |
| Shared node | One correction that must ripple to every clip that carries it. | Screen. Through a `.drx`: not tested. | Edit it: every instance moves and a clip without it differs by 0. | 3373-3375 |
| Copying a grade | One setup across many takes. | `copy_grade`, item to item on one track | Source and target frames of the same subject match. | 3040, 3054 |
| Versions | Alternate looks of one shot kept side by side. | `color_versions` (`add_version`, `load_version`) | Each version's frame differs from the others as intended. | 3040, 3054 |
| Groups | All clips of a scene, a camera or a subject share a treatment. | `color_versions` (`assign_group`) into a group that exists. Making the group: screen. A `.drx` can land in the group's graph (T67). | Change the group grade: every member moves and a non-member differs by 0. | 3377-3378, 3380 |
| Gallery stills | A hero grade kept as the match reference for a scene. | The picture: `export_frame`. The grade: `save_powergrade`, with the clip selected on screen first (T49). | A skin or neutral patch on the matched frame is within about 2 percent of the reference. | 3039-3040, 3050, 3060, 3084-3086, 3332-3333, 3341 |
| PowerGrade albums | A base node tree or a look reused across projects. | `save_powergrade` writes the still, the `.drx` and its manifest. `apply_grade` reapplies it. | Applied to one reference clip in two projects, the exported frames match. | 3342 |
| Effects panel | An effect is wanted on a shot. | Screen. Where the effect sits among the nodes changes the result. | With the effect off and on, the difference is in the intended zone and near zero outside. | 3047, 3049, 3408 |

## Scopes

Scopes and viewer modes are for looking, on screen. The route for a decision is the same in every row: `export_frame`, then measure the file offline. No row here changes the grade.

| Tool | Reach for it when | Measure on the exported frame | Manual |
|---|---|---|---|
| Video scopes | Exposure, balance, matching and delivery limits. | No pixel outside the delivery limits. | 3043-3044, 3057, 3091-3093, 3095, 3101-3102 |
| Waveform | Black and white points; clipped highlights; steady skin luminance. | P0.1 and P99.9, and the percent of clipped pixels. | 3097, 3103 |
| Parade | White balance from neutrals; shot-to-shot matching. | R, G and B means of a neutral patch within a few codes, in shadow and in highlight. | 3098, 3102 |
| Vectorscope | Skin hue; a cast; saturation across cameras. | Mean hue angle and saturation of a skin patch. | 3098-3099, 3103 |
| Viewer and viewer modes | Sampling a colour, drawing a window, judging frame by frame. | The exported frame matches the same frame of the render within 1 to 2 codes. | 3047-3049, 3063-3065, 3075-3076 |
| Highlight view | Seeing what a key or a node touches. | The node-off against node-on difference covers the intended region and nothing else. | 3065-3066, 3072, 3085 |
| Image wipe | A shot matched to a hero still or to another angle. | Luma and chroma means of the same region on both frames, within about 2 to 3 percent. | 3084-3086, 3367, 3380-3381 |
| Split screen | A scene checked for consistency; a choice between versions. | Median luma and mean chroma of each shot, tabulated, within tolerance. | 3087-3090, 3132 |
| Thumbnail timeline | Stepping through a grade; spotting an ungraded shot. | One frame a clip: the count equals the clip count and no graded clip equals its source. | 3053-3054, 3106 |
| Lightbox | Consistency across a whole programme. | A contact sheet of one frame a clip, with outliers from their scene flagged. | 3118-3119 |

## A CDL and its code space

A CDL from `balance` is right only on a node that sees the code space it was solved in: the footage's own, or `cdl_space` `di` on a node that works in DaVinci Intermediate, such as node 3 of the standard tree below ([resolve-mcp.md](resolve-mcp.md), `balance`). `cdl_apply` reads its write back exactly on any node, so a clean read-back does not show a wrong space.

The `WB` node of the PowerGrades of record grades a camera LUT's Rec.709 picture, which is neither. Do not write a `balance` CDL there. Use the steps in [resolve-template-spec.md](resolve-template-spec.md) ("White balance by script"): measure an exported frame, solve, cap each offset, and run two passes.

## Planned tools, not built

Three tools would move rows above off the screen route. None is in the server, so no plan names one, and every route above is the one that works today.

- `item_effects` would read which effects the running Resolve offers and which a clip carries.
- `item_effect_set` would add one to a clip with `TimelineItem.AddEffect`.
- `node_set` would switch a node that exists on or off.

What follows is read from the scripting stub and the manual. None of it is run live.

- An effect added through `AddEffect` sits on the timeline item, with its default settings.
- It is not a colour node. It has no place in the node tree, so correction before look does not order it, and whether it renders before or after the clip's grade is not known. An effect whose place matters (Color Stabilizer ahead of the grade, grain and halation on `TEX`) stays on a node.
- It cannot be limited by a window or a qualifier on a node. An effect that needs a key (Defocus Background, Sky Replacement, Deband on one area, a blur on one face) goes on a node, on screen.
- The stub shows no call that sets an effect's parameters. An effect that does nothing useful at its defaults needs a screen step for its settings.
- A Studio effect needs Resolve Studio.

So the candidates are whole-frame effects whose defaults are acceptable and whose place among the nodes does not matter, such as Vignette, Glow, Dehaze, Deflicker, Split Tone or a whole-frame Gaussian Blur.

A method's `secondaries` entry of kind `resolvefx` is built as a `ui_steps` entry on the OpenFX palette ([edit-methods.md](edit-methods.md)). That stays the route for an effect in a manifest when the tool exists, until the code that fills the manifest changes, so that no effect goes on twice.

When a tool lands, it needs one run on a sandbox project before a plan relies on it:

- **Each effect through `AddEffect`.** Does the add return true, does a read list it, does an exported frame change, and does it render before or after the clip's grade.
- **A node switched by API.** Switch a node, export a frame, and confirm it differs from the one before.

## A standard node tree

The tree is the eleven labelled nodes of [resolve-template-spec.md](resolve-template-spec.md) ("Node structure"), serial, with exact labels. No API call adds a node, so the whole tree is built once on screen and travels as a `.drx`. The API then fills two nodes. Switching a node on or off is a screen step.

| # | Label | For | Filled by |
|---|---|---|---|
| 1 | `NR` | Noise reduction, saved off | Screen, and switched on there for a clip that needs it. Through a `.drx`: not tested. |
| 2 | `EXP` | Exposure, by offset | Screen |
| 3 | `WB` | White balance and shot balance | `cdl_apply` on node 3, from a measured `export_frame` |
| 4 | `CON` | Contrast on luminance, pivot at 18 percent grey | Built in the `.drx`. Its composite mode through a `.drx`: not tested. |
| 5 | `SAT` | Saturation and density | Built in the `.drx`, adjusted on screen |
| 6 | `SKIN` | Skin qualifier, saved off | Built in the `.drx`, adjusted and switched on on screen |
| 7 | `WIN` | Windows, tracker, depth; saved off | Screen, and switched on there. A Magic Mask is drawn on every clip. |
| 8 | `LOOK` | One look, the same file on every clip | `apply_grade` with `lut.node` 8 and `overwrite` true |
| 9 | `TEX` | Halation and grain | Built in the `.drx`. Effects through a `.drx`: not tested. |
| 10 | `CST OUT` | Tail, empty in a colour-managed project | Nothing |
| 11 | `LUT` | Tail, empty in a colour-managed project | Nothing |

**The manifest.** `save_powergrade` writes it beside the `.drx` with the same stem, and `apply_grade` refuses a `.drx` without it. For this tree it reads:

```json
{"num_nodes": 11,
 "labels": ["NR", "EXP", "WB", "CON", "SAT", "SKIN", "WIN", "LOOK", "TEX", "CST OUT", "LUT"],
 "enabled": [false, true, true, true, true, false, false, true, true, true, true]}
```

The `enabled` values are an example with `NR`, `SKIN` and `WIN` saved off. Keep the file `save_powergrade` wrote from the built tree and do not edit it by hand. The read-back compares node count, labels and on or off state. It does not see a LUT, a tool, a CDL value, a window or a composite mode, so a frame is still the proof.

**The flow.**

1. Build the tree once on screen, on one clip.
2. `save_powergrade`. The clip must be the one selected on the Color page, with the Gallery panel open (T49, and the `save_powergrade` tool notes).
3. `apply_grade` with `drx` and `overwrite` true. Leave `drx.mode` at 0, the default, for a template with no tracked window: a track made on the template's clip means nothing on another clip. Pass `drx.mode` 1 or 2 only for a grade whose tracked window must survive (T45); mode 0 drops the track, and a mode 1 or 2 apply onto a clip with a different start frame is not tested (T19).
4. `apply_grade` with `lut.node` 8 and `overwrite` true, for the look.
5. `export_frame`, measure, then `cdl_apply` on node 3.
6. `export_frame` again and judge that frame.

`cdl_apply` and `apply_grade` address a node by number and never by label. On a grade with another numbering, such as the PowerGrades of record in the spec, read the node number off that grade's own manifest, and check [the code space](#a-cdl-and-its-code-space) before a CDL goes on it.

## Not tested yet

Each of these needs one run on a sandbox project before a plan relies on it. Until then the screen route is the one to plan.

- **Noise reduction and effects through a `.drx`.** Save a tree whose `NR` node holds noise reduction and whose `TEX` node holds halation and grain, apply it to another clip, and compare exported frames with the source clip's. The same for a Depth Map node.
- **A tracked window through `copy_grade`.** Track a window, copy the grade to a second take, and check on frames at the start, middle and end whether the window follows. A copy made before tracking kept a still window (T57).
- **A Color-page Magic Mask in a frame export.** Re-track one, run `export_frame`, and compare it with a frame of a real render (T52 measured a Fusion mask only).
- **Windows against reframing.** Mask one clip with a Color-page window, reframe an `[auto]` copy with `reframe_apply`, and see whether the window stays on the subject (T47).
- **A node toggle in a frame export.** Switch a node off on screen, run `export_frame`, and confirm the frame differs from the one before. Every "node off and on" check in this file waits on it.

The spec's own open points sit beside these: a node's composite mode, a compound node and its Key Output Gain through a `.drx` ([resolve-template-spec.md](resolve-template-spec.md), "Open spikes"), and a mode 1 or 2 apply onto a clip with a different start frame (T19).
