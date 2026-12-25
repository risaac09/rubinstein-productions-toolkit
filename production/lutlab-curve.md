# lutlab curve

**Status:** operational. Tested on rendered Rec.709 pictures only; see [Limits](#limits).

One contrast S-curve per shot, chosen by measurement: the pivot sits at the shot's median, and the strength is the most the shot accepts before a guardrail breaks. A shot that accepts none is left alone. The output is a `.cube` for a node and five control points for a hand-drawn curve.

```bash
cd production
~/.venvs/rp-tools/bin/python -m lutlab curve SHOT [SHOT ...] --in r709 [--work di] [--frames 5] \
    [--cap 1.6] [--mode luma|rgb] [--size 33|65] --out DIR [--name NAME] [--overwrite]
```

Output goes to `--out` or `$LUTLAB_OUT/<name>`: `curve.json`, `curve.md` (the table below, one row per shot) and `<shot>.curve.cube` for every shot that takes a curve. Like everything in lutlab, it refuses a git work tree and the iCloud folders, and never replaces a file without `--overwrite`.

## Input

- A shot is a video file holding one shot, or a folder of frames (PNG, TIFF, JPEG). Cut a multi-shot file into folders first with `lutlab frames CLIP --t S ...`.
- `--in` is the code space of the frames as given. `--work` is the space the curve acts in, DaVinci Intermediate by default: the space a node sees in a Resolve Color Managed project with a DaVinci WG/Intermediate timeline.
- `--frames N` samples N frames through the middle 80% of a clip, which keeps dissolves at either end out of the measurement.
- Letterbox and pillarbox bars are cropped before measuring. A black frame is skipped; a shot of only black frames is refused.

## The method

1. **Measure in the working space.** Each frame is converted to the working space's code values. In DaVinci Intermediate, a display-range picture occupies 0 to 0.514 of the curve graph, and 18% grey sits at 0.336. A curve drawn across the whole 0 to 1 graph puts its shoulder above display white, where the picture never goes.
2. **Fix black and display white.** The curve runs from 0 to display white (0.514 in `di`, 1.0 in a display space). Values above white pass unchanged.
3. **Pivot at the shot's median.** The median luminance code over all sampled frames, kept between 8% and 90% of the range. A pivot at mid grey darkens any shot whose median sits below grey.
4. **Search the strength.** `k` is the slope at the pivot. The command tries 1.05, 1.10 and so on up to `--cap`, and keeps the largest `k` that every sampled frame accepts under the guardrails. One curve per shot, so the grade does not change between frames.
5. **Leave it alone at k = 1.00.** No cube is written, and the row says which guardrail stopped the search.

`--mode luma`, the default, curves the luminance and keeps the RGB ratios; chroma and hue stay within 0.1. `--mode rgb` curves each channel, as a ganged curve in a grading tool does; it adds chroma (16% on average in the test set) and shifts hue slightly. Both give the same contrast. Which looks right is a choice for the eye; luma is the default because it changes one thing.

## The guardrails

Each is measured on the frame with the curve against the same frame without it, in CIELAB after conversion to the display.

| Name in the report | The curve is refused when | Why |
|---|---|---|
| `clip` | crushed (L\* under 2) plus clipped (L\* over 98) pixels rise by more than 1.0 percentage point | detail is gone |
| `entropy` | the entropy of the L\* histogram falls by more than 0.02 bits | tones were merged |
| `slope` | the curve's mean slope over the frame's pixels is under 1.0 | most pixels sit in the toe and shoulder, so the shot lost contrast overall |
| `shadows`, `highlights` | local contrast in the shadows (L\* under 25) or highlights (L\* over 75) falls under 0.85 of the source | the ends went flat |
| `median` | the median L\* moves by more than 1.5 | exposure changed |
| `hue` | the chroma-weighted hue shift passes 3 degrees | colours turned (`rgb` mode) |

The numbers are constants at the top of `lutlab/curve.py`. They were set by reading eight shots and then held for the test below; treat them as starting points.

## Using the result in Resolve

- **Cube:** put `<shot>.curve.cube` on a node of that clip. It is working space in, working space out, so it belongs in a colour managed project whose timeline space is `--work`.
- **By hand:** a ganged curve drawn through the points is the `rgb` result. The luminance curve alone should be the nearest hand route to `luma`; that has not been measured, so use the cube when the mode matters. The row lists five points as `input, output` in working code values: toe, pivot, shoulder, display white pinned, and one on the diagonal above white. In the Custom Curves graph, input is the horizontal axis as a fraction of its width. An editor's spline through the points is close to the curve, not equal to it; the cube is exact.

## Why an S-curve, and why guarded

- **The slope budget.** A monotonic curve with fixed ends has a mean slope of exactly 1. An S-curve moves slope from the ends to the middle. It helps only when the pixels sit in the middle, which is what the `slope` guardrail measures.
- **The histogram link.** The mapping that spreads tones most evenly is the image's own cumulative histogram. For a one-humped histogram that is an S, so an S-curve is a restrained histogram equalisation. A silhouette has two humps, and an S pivoted between them stretches the empty valley and squeezes both humps.
- **Vision and film.** Photoreceptor response is a sigmoid in log intensity (the Naka-Rushton equation), and film's density against log exposure has the same shape ([tone reproduction](https://en.wikipedia.org/wiki/Tone_reproduction)).
- **The viewing surround.** Viewers prefer a system gamma above 1 on a display, more in a dark surround than a light one (Bartleson and Breneman, 1967), which puts a mid slope of 1.15 to 1.3 in the expected range.
- **A fixed S does not fit every image**, which the test below shows on real pictures.

## What it was tested on

156 frames sampled every 1.5 seconds from eight finished short films, after dropping black frames: night streets, sunsets and silhouettes, interiors, snow, forest daylight, faces, letterboxed frames. A frame passes when every guardrail holds.

| Way of choosing the curve | Frames passing | Mid-tone contrast |
|---|---|---|
| Fixed k 1.3, pivot at mid grey | 7% | 1.16 |
| Fixed k 1.3, pivot at the median | 32% | 1.17 |
| k set to reach a target RMS contrast of 23 L\* | 76% | 1.10 |
| Partial histogram equalisation, 25% | 40% | 1.07 |
| Largest k inside the guardrails, pivot at mid grey | 60% | 1.11 |
| Largest k inside the guardrails, pivot at the median (this command) | 100% by construction | 1.19 on the shots it curves |

The first five rows come from a prototype that curved Rec.709-primaries channels; the shipped command works in the working space's own primaries. The fixed curves fail mostly on clipping, and the grey pivot also moves the median by 3 L\* on average. Partial equalisation moves the median by 2.3 L\* on average and lifts dark scenes, which changes what the shot was.

With the shipped command on the same frames: 26% are left alone (mostly low-key, high-contrast frames), the median k is 1.20, and 13% reach the cap of 1.6. On the frames it curves, RMS contrast goes from 20.4 to 23.7 L\* and clipping rises by 0.64 points. The search stops on `clip` in about two thirds of frames.

Neither the median nor the RMS contrast of a frame predicts its k (correlations of 0.39 and -0.39), so the search needs the picture; it cannot be read off a scope.

Per-frame answers inside one shot agree: in 15 of 19 shots sampled at five frames each, k varied by 0.10 or less. In the other four the picture changed within the shot, which is why the command takes one k for the whole shot, from frames away from its ends.

## Limits

- **Display-range pictures only.** A shot with data above display white in the working space is refused; tone-map it first. The method has not been run on camera-original, scene-referred footage.
- **The cube has not been checked inside Resolve.** The curve model was checked against a Resolve export of a hand-drawn curve (the measured slopes matched the placed points), and the cube matches the function at its nodes.
- **Skin is not measured separately.** The hue guardrail is frame-wide. Look at faces in `rgb` mode.
- **One test set.** The thresholds and the numbers above come from one maker's pictures.
- **Numbers are not taste.** The guardrails say a curve did no measurable harm. Whether the shot looks right goes to the [review loop](media-review-loop.md).
