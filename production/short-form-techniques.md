# Short-form techniques: hand recipes

> **Status:** draft 2026-12-01. Collected from short tutorial and demo videos (links kept private). The built-in feature names were checked against the Resolve 21 manual. No recipe here has been run in Resolve or seen rendered. Values read off a video are starting points.

Reach for what Resolve ships before a macro, a bought preset or a plugin. None of these is a [fusion macro](fusion-macros.md) or an [edit method](edit-methods.md) yet. Each is a screen step on a copy of the timeline, and [the secondaries check](skills/resolve-media-lane/SKILL.md) applies to the grades and titles.

## Built into Resolve

**Split screens.** Use the Video Collage Resolve FX instead of a bought split-screen preset. Stack the clips on separate tracks. For a simple layout, apply it to the top clip, choose Create Background, and size each clip underneath into its rectangle. For tiles that place the clips for you, put the background clip at the bottom, apply the effect to a layer above it and choose Create Tile.

**Classic Stabilizer.** Color page, Tracker palette set to Stabilizer, option menu, Classic Stabilizer. Tick the axes (Pan, Tilt, Zoom, Rotate) before analysing, because they limit the data the track records. Leave Zoom off when the shot has no zoom or push. Track forward, then press Stabilize. Cloud Tracker finds its own points. Point Tracker takes crosshairs you place, which helps when moving people pull the cloud. The `stabilize` MCP tool takes no settings ([T37](resolve-traps.md)), and nobody has tested whether its call respects this mode, so treat Classic as a hand step.

**RGB Mixer relight.** Add a node after the grade and set its composite mode to Luminosity (right-click the node). In the RGB Mixer, turn on each channel's Auto Normalize. In the Red output, lower the Red slider: warm areas darken while cool areas lift. The mix keys off colour, so look at skin first and key it out if it moves too far.

**Publish a Fusion setting.** Right-click a parameter and choose Publish, then right-click the second parameter and pick the first from Connect To. The two now move together. To send an object along a drawn line: publish the Polygon's animation polyline, give a Transform's Center a Path modifier, connect that path's polyline to the published one, and keyframe Displacement from 0 to 1.

## Gap text

A small word sits over a big one, with a clear gap cut around the small word.

1. Add a Text+ title for the big word and open it on the Fusion page. The title's own Text+ node is `Template`.
2. Add a second Text+ (`Text1`) for the small word, often in a script face.
3. `Text1` into ErodeDilate. Raise Amount until the gap looks right (the video showed values up to about 0.005, Lock X/Y on).
4. ErodeDilate into a Bitmap mask. Set Channel to Alpha and tick Invert.
5. Connect the Bitmap mask to the effect mask input of `Template`.
6. Merge `Text1` (foreground) over `Template` (background) into MediaOut.

Keep it as a Power Bin item for reuse.

## White-matte flashes

These share one move: a matte (Magic Mask or a drawn shape) shows a white version of part of a picture for a frame or a few, then the picture itself. Magic Mask needs strokes on screen ([T21](resolve-traps.md), [T35](resolve-traps.md)). The `exposure-flash` macro is a different effect: it brightens the whole frame and falls over 12 frames.

**Scan flash.** On the Fusion page, track the subject with Magic Mask. Feed its white output into BrightnessContrast and raise Brightness all the way. Limit the result with a narrow rectangle mask about the subject's height. Start the rectangle outside the subject and key its Center in steps: move a little further in, hold a frame, move again, about six reveals across the subject. End the Fusion clip where the scan ends and let the untouched shot play after it.

**Film strip flash.** Translated from a CapCut tutorial, so frame counts follow that edit's frame rate, which the video did not state. Outgoing shot on V1, incoming shot above it, starting where the effect begins.

| Stage | Length | Incoming picture shown |
|---|---|---|
| 1 | 7 frames | the masked subject only |
| 2 | 6 frames | subject plus the bottom third |
| 3 | 6 frames | subject plus the bottom two thirds |
| 4 | to the end | the whole frame |

The first frame of each stage is pushed to white (in the tutorial, the White slider and the curve both to maximum).

**Variants read off demo frames only.** No tutorial came with these, so the steps are guesses at the build and the timing is approximate.

- Puzzle reveal: irregular polygon pieces of the incoming shot appear over a white frame, a few at a time, full picture after about 0.9 s.
- Brush reveal: brush-shaped patches of the incoming shot appear over the outgoing one for about 0.4 s.
- Object reveal: objects cut from the incoming shot pop in one at a time over the outgoing one.
- Box flash: a small rectangle shows another picture for a few frames.
- Flicker on a subject: the moving subject turns solid white for a moment mid-shot, then returns.
- Lamp blink: single lamps in a sign turn a solid colour for a few frames, one after another.
- Grid transition: the frame splits into a 3 by 3 grid and tiles switch to the incoming shot in groups over about 0.5 s.
- Strip cut-out: vertical strips of the incoming shot appear one at a time over under a second, then the whole frame. `crop-window` is the nearest macro, with one window instead of several.

## Vortex transition

The tutorial uses a paid third-party warp plugin. Fusion ships a Vortex node; this swap has not been tried, so expect to tune it by eye.

1. FastNoise into a Transform. At the transition point, key Size and Aspect; at the transition's end, key both to 0.
2. Add Coordinate Space. The video picks the second Shape option, and the manual lists Polar to Rectangular second.
3. Add Vortex in place of the plugin's warp and raise its angle until the rings smear into a spiral.
4. Add Luma Keyer to key out the black. This is the transition matte.
5. Use the matte as the mask of the merge that brings in the incoming shot.
6. On that merge, hold Blend at 0 before the transition and set it to 1 one frame later.

The tutorial's noise settings were not legible. Its extra colour fringing, zoom and shake are optional.
