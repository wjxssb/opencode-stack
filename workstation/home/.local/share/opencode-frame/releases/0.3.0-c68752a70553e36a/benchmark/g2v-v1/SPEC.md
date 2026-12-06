# Geometry-to-Video Benchmark, version 1.0.0

Date: 2026-11-09. Suite: `suite.json` (`opencode.g2v-benchmark/1`). Runner: `ops/g2v_benchmark.py`. Tests: `tests/test_benchmark.py`.

## What it is for

No video model is installed, and none will be until one follows 3D control well enough. This benchmark is how "well enough" is decided: a
candidate model renders the suite's shots from their Geometry Packages, and its video is measured against the geometry it was given.

It is a measuring tool. It starts no model and uses no GPU (FFmpeg software decoding and the temporal verifier, on the CPU). Nothing in this
directory is a video model's result: the reference levels below come from Blender's own frames, from the image model's single frames, from the
frame renderer and from a held still picture, and each is labelled as what it is.

## What is measured

A candidate is a video file or a directory of frames. It is brought to the scene's verifier size and measured by `framerender.verify` against the
scene's Geometry Package (depth, normals, object ids, motion vectors, camera).

Hard check, before anything else: the frame count, the frame rate and the aspect ratio are the shot's.

Judged areas (each is CONSISTENT or lists its findings with frame numbers and evidence pictures):

| Area | What is compared | Finding kinds |
|---|---|---|
| `geometry_preservation` | the picture's edges and silhouettes against the geometry's, frame by frame | GEOMETRY_MISMATCH, MODEL_FAILURE |
| `camera_trajectory` | the whole-frame shift that would line a frame up better with its geometry | CAMERA_MISMATCH |
| `object_identity` | each deforming object's colour over the shot, and its surface against what the shot first showed of it | IDENTITY_DRIFT |
| `appearance_consistency` | flicker and drift after the geometry's motion is taken out; surfaces that come back changed | TEMPORAL_FLICKER, TEXTURE_DRIFT, INPAINT_FAILURE |
| `occlusion` | what was uncovered must be new picture, not the old one left standing | OCCLUSION_ERROR |

Reported areas (measured, not judged, because no model has given a level to judge against):

| Area | Given by | What is reported |
|---|---|---|
| `local_regeneration` | `--regen PATH --region F0 F1 X0 Y0 X1 Y1` | change inside the region, change outside it, the seam around it |
| `repeatability` | `--repeat PATH` (a second output of the same task and seed) | how far the two outputs differ, beside the flicker one output shows |
| `resources` | `--receipt FILE [--devices FILE]` (the worker receipt) | device, time, peak memory, whether it fits the device's budget |

There is no single score. Each area stands for itself, and a model is taken into production on the areas its use needs.

Not measured at all: facial identity (no face model is installed), what the picture means (people, objects, style: a vision review), audio.

## Scenes: a reusable data set

Both shots are made by one script in the Blender plugin repository (branch `geopack`), then exported by the `geometry.export` capability
(Blender headless, CPU). The suite holds each scene's command, the `.blend` hash and the package's manifest hash.

| Scene | Shot | What it exercises |
|---|---|---|
| `walk` | a rigged white-model character walks across a room to its open door; the camera trucks slowly sideways; a pillar passes between them | camera path, a deforming character, occlusion, disocclusion, static surfaces seen throughout |
| `turn` | the character turns on the spot and steps aside; the right arm crosses the chest; the camera trucks a little the other way | a surface never seen before, self-occlusion, disocclusion |

```
blender -b --factory-startup --python ops/geopack_scene.py -- --out scene.blend --frames 72 --size 1280 720 --shot walk|turn
```

72 frames at 24 fps, 1280x720, measured at 640x360 (`verifier_scale` 2). A package built again from the generator has another manifest hash,
because the manifest names its source file; every result says whether it was measured on the suite's own package (`matches_suite`).

## Where the thresholds come from

No threshold here was chosen. All of them are in `framerender/baseline.json`, measured on `walk` at 640x360 over 72 frames from two sequences:

- the clay sequence (Blender's own shaded frames of the geometry): consistent by construction;
- 72 frames generated one by one on the V100 by the image model (FLUX 3 Image Klein, `flux3-image-klein-int8-convrot`), each from its own
  clay frame: real model output with no mechanism over time, so inconsistent in time.

`verify.thresholds_from` puts each threshold over time between the consistent sequence's worst frame and the inconsistent one's median, and
each threshold against the geometry from the generated frames' own spread. The suite records the values and this origin.

**Calibration per scene.** A threshold measured on one scene can be wrong on another. Every scene's first reference is its own clay sequence;
a check that the clay sequence trips is *not calibrated* on that scene (clay follows the geometry exactly, so the threshold is what failed).
Its findings are still counted and shown under `not_calibrated`, and they do not enter the verdict. Measured in this version:

- `walk`: every check is calibrated (its clay sequence trips none).
- `turn`: `TEXTURE_DRIFT/surface_texture` is not calibrated. The clay sequence reaches 0.03871 against the threshold 0.0265 measured on `walk` (1 finding).

A check becomes calibrated on a scene when a threshold for it is measured there (an entry under `thresholds.<scene>` in a later suite version),
which needs an inconsistent generated sequence of that scene as well as the consistent one.

## Reference levels (measured 2026-11-09, CPU)

What the suite holds for comparison. None is a video model's output.

Verdict per area, with the number of findings that count and the frames they are in (`ok` = CONSISTENT).

| Scene | Reference | Kind | geometry | camera | identity | appearance | occlusion |
|---|---|---|---|---|---|---|---|
| `walk` | `clay` | reference | ok | ok | ok | ok | ok |
| `walk` | `per-frame-image-model` | reference | ok | ok | 2 in 2 frames | 293 in 71 frames | 24 in 24 frames |
| `walk` | `reprojected-anchors` | reference | 53 in 53 frames | ok | 2 in 2 frames | 60 in 12 frames | 1 in 1 frames |
| `walk` | `reprojected-repaired` | reference | 2 in 2 frames | ok | 2 in 1 frames | 28 in 9 frames | ok |
| `walk` | `still-keyframe` | fixture | 59 in 59 frames | ok | 2 in 2 frames | 255 in 71 frames | 11 in 11 frames |
| `turn` | `clay` | reference | ok | ok | ok | ok (+1 not calibrated) | ok |

Key metrics behind them (640x360, 72 frames):

| Scene | Reference | edge lift 3px (median) | silhouette (median) | shift px (p95) | colour drift (max) | flicker (median) | flicker (max) | drift (median) | ghost share (max) |
|---|---|---|---|---|---|---|---|---|---|
| `walk` | `clay` | 0.63915 | 0.9658 | 0.0 | 0.00345 | 0.00129 | 0.00145 | 0.00156 | 0.2445 |
| `walk` | `per-frame-image-model` | 0.3339 | 0.73125 | 9.8725 | 0.04476 | 0.02538 | 0.07226 | 0.05117 | 0.9848 |
| `walk` | `reprojected-anchors` | 0.0524 | 0.55545 | 11.9135 | 0.03674 | 0.00333 | 0.06837 | 0.03538 | 1.0 |
| `walk` | `reprojected-repaired` | 0.2634 | 0.88555 | 8.027 | 0.08281 | 0.0012 | 0.15996 | 0.00185 | 0.6552 |
| `walk` | `still-keyframe` | 0.0128 | 0.3344 | 11.18 | 0.0652 | 0.01998 | 0.02107 | 0.0547 | 1.0 |
| `turn` | `clay` | 0.62005 | 0.92555 | 0.0 | 0.00091 | 0.0013 | 0.00162 | 0.00222 | 0.0795 |

What each reference is:

- `walk` / `clay` (reference): the clay sequence: Blender's own shaded frames of the geometry, consistent by construction (the level a sequence that follows the geometry exactly reaches). Result: `../../../../evidence/vnext/benchmark/walk/clay/benchmark.json`.
- `walk` / `per-frame-image-model` (reference): 72 frames generated one by one on the V100 by the image model (FLUX 3 Image Klein, mode A), each from its own clay frame: real model output, no temporal mechanism at all (what a video model must beat over time). Result: `../../../../evidence/vnext/benchmark/walk/per-frame-image-model/benchmark.json`.
- `walk` / `reprojected-anchors` (reference): mode B: anchors generated on the V100, the frames between carried by the geometry (CPU reprojection), holes filled; a renderer's output, not a video model's. Result: `../../../../evidence/vnext/benchmark/walk/reprojected-anchors/benchmark.json`.
- `walk` / `reprojected-repaired` (reference): mode D: anchors, bidirectional propagation and verified repairs; a renderer's output, not a video model's. Result: `../../../../evidence/vnext/benchmark/walk/reprojected-repaired/benchmark.json`.
- `walk` / `still-keyframe` (fixture): one generated keyframe held for 72 frames: what the fixture backend returns as a video (a negative control: nothing moves). Result: `../../../../evidence/vnext/benchmark/walk/still-keyframe/benchmark.json`.
- `turn` / `clay` (reference): the clay sequence of turn: consistent by construction. Result: `../../../../evidence/vnext/benchmark/turn/clay/benchmark.json`.

How to read them:

- `clay` is the ceiling: a sequence that follows the geometry exactly.
- `per-frame-image-model` is what a video model must beat over time: every frame is real model output and follows its geometry, and the
  sequence flickers and drifts because nothing ties the frames together.
- `reprojected-anchors` and `reprojected-repaired` are the frame renderer's modes B and D on the same shot: steadier between anchors, with
  their own faults at anchor changes and in filled holes. They are a renderer's output.
- `still-keyframe` is the negative control: one picture held for 72 frames, which is what the fixture backend returns as a "video". It fails
  geometry (59 frames), appearance and occlusion. It does **not** fail `camera_trajectory`: a camera finding needs a frame that is displaced
  further than the generated frames were (`shift_px` 11.8725), lines up better by more than they did when moved (`shift_gain` 0.13489), and
  then sits on the geometry. A held still never lines up, whatever the move (gain p95 0.05513), so its frames are geometry findings.
  `camera_trajectory` therefore finds a picture that is right and displaced; a camera path that was not followed at all is found under
  `geometry_preservation`. `ok` in the camera column is not, alone, evidence that a path was followed (see Limits).

## Running a candidate

```
PY=<blender>/4.5/python/bin/python3.11      # the interpreter that has OpenImageIO and numpy
$PY ops/g2v_benchmark.py measure benchmark/g2v-v1/suite.json walk CANDIDATE.mp4 OUT/ --label "<model, settings>" \
      [--repeat SECOND.mp4] [--regen REGENERATED.mp4 --region F0 F1 X0 Y0 X1 Y1] [--receipt RECEIPT.json --devices devices.json]
$PY ops/g2v_benchmark.py show benchmark/g2v-v1/suite.json
```

`OUT/benchmark.json` (`opencode.g2v-benchmark-result/1`) holds the hard check, every area with its metrics, findings, worst frames, evidence
pictures and the reference levels beside them, and the verifier's full report. Exit status: 0 when the hard check passes and every judged
area is CONSISTENT, 1 with findings or a failed hard check, 2 when the measurement was refused (no such scene, no package, not a video).

A candidate's result cannot be written into the suite. `reference` takes only results measured as `--kind reference` or `fixture`.

## When a first real model exists

1. It joins as a backend (`video-backends.json`, `devices.json`); its rows appear as UNVERIFIED (see `runtime/video-interface.json`, `joining`).
2. It renders `walk` and `turn` from their packages through the registry; the worker receipts go in with `--receipt`.
3. A second run with the same seed gives `repeatability`; a regenerated region gives `local_regeneration`.
4. Those first measurements are the baseline for the three reported areas. A rule for them, and scene thresholds for `turn`, come in a
   suite version 1.1 or 2.0 from those numbers, not before.
5. Production use is decided area by area against the reference levels above, and recorded with `registry.record_verified`.

## Limits

- Thresholds were measured on `walk` only, at 640x360. On `turn` they are the same numbers applied to another shot of the same room; the
  calibration rule above removes the checks that provably do not carry over, and says nothing about checks that might be too loose there.
- `turn` has no generated reference: only its clay sequence. No image-model frames of `turn` were generated for this version.
- `camera_trajectory` alone does not separate a held still from a correct camera (above): it must be read together with
  `geometry_preservation`. The suite has no fast camera move, and no sequence with a known wrong camera path was measured.
- Two scenes, one room, one white-model character, 3 seconds each. No hair, cloth, liquids, transparent or reflective surfaces, crowds or cuts.
- The benchmark sees frames only. A fault that leaves the frames plausible (a model that ignores the prompt, a wrong person with stable
  colours) is not found here. `object_identity` is colour and surface stability, not recognition.
- The scene packages are kept in this work package's `tmp/` and are rebuilt from the generator on another machine; the results then carry
  `matches_suite: false` until a suite version records the new hashes.
- Versioning: a new scene, reference or reported metric raises the minor version; a changed threshold or a changed meaning of an area raises
  the major version, and results of different major versions are not compared.
