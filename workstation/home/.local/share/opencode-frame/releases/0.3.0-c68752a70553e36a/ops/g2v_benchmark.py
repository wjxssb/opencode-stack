#!/usr/bin/env python3
"""Geometry-to-Video Benchmark, version 1: what a video is measured on before a video model is taken into production
(2026-11-09, the user: "创建版本化的 Geometry-to-Video Benchmark 规范 … 质量阈值通过实测基线建立，不要凭空设定质量百分比").

  <blender python> ops/g2v_benchmark.py measure SUITE.json SCENE CANDIDATE OUT [--label TEXT] [--kind candidate|reference|fixture]
                       [--package DIR] [--repeat PATH] [--regen PATH --region F0 F1 X0 Y0 X1 Y1] [--receipt FILE] [--devices FILE]
  <blender python> ops/g2v_benchmark.py reference SUITE.json SCENE NAME RESULT.json [--what TEXT]
  <blender python> ops/g2v_benchmark.py clay SUITE.json SCENE OUT_DIR [--package DIR]
  <blender python> ops/g2v_benchmark.py show SUITE.json

CANDIDATE is a video file, or a directory of its frames (PNG, in order). It is brought to the scene's verifier size on
the CPU (FFmpeg software scaling, never a GPU), measured against the scene's Geometry Package by the temporal verifier
(framerender.verify), and reported area by area:

  geometry_preservation    the picture's edges and silhouettes against the geometry's, frame by frame
  camera_trajectory        the whole-frame shift that would line a frame up better: a camera that left its path
  object_identity          each deforming object's colour over the shot, and its surface against what the shot first showed
                           of it (no face model is installed: facial identity is not measured, and the result says so)
  appearance_consistency   flicker and drift after the geometry's motion is taken out; surfaces that come back changed
  occlusion                what was uncovered must be new picture, not the old one left standing
  local_regeneration       --regen: the same sequence with one region made again; what changed outside it, the seam around it
  repeatability            --repeat: a second output of the same task and seed; how far the two differ
  resources                --receipt: the worker receipt's device, time and memory against the device's budget

Nothing is scored as one number. An area is judged only where the suite holds thresholds measured on reference
sequences (the scene's clay sequence, consistent by construction; frames generated one by one, inconsistent in time):
a judged area is CONSISTENT (no finding) or lists its findings. A check that the scene's own clay sequence trips is
not calibrated on that scene (clay follows the geometry exactly, so the threshold is what is wrong there): its
findings are listed under `not_calibrated` and do not count. The other areas are measured and reported beside the
reference levels the suite holds; they get a rule when a first real model gives a baseline. `reference` puts a
measured result into the suite as a reference level; nothing else writes numbers there. `clay` writes a scene's clay
sequence (Blender's own shaded frames of the geometry) at the verifier's size: every scene's first reference, the
level a sequence that follows the geometry exactly reaches.

This is a measuring tool: it starts no model and no GPU work. A fixture's or a renderer's frames measured here are
reference levels, not a video model's results, and are labelled so.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender import verify as V  # noqa: E402
from framerender.imageio import read, write  # noqa: E402
from framerender.measures import dilate, luminance, sobel  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.reproject import Engine  # noqa: E402

SCHEMA, RESULT = 'opencode.g2v-benchmark/1', 'opencode.g2v-benchmark-result/1'
VIDEO = ('.mp4', '.mov', '.mkv', '.webm', '.avi')
# area -> the verifier's finding kinds that belong to it, and where its numbers are in the verifier's summary
AREAS = {
    'geometry_preservation': (('GEOMETRY_MISMATCH', 'MODEL_FAILURE'),
                              {'lift_3px_p10': ('geometry', 'lift_3px_p10'), 'lift_3px_median': ('geometry', 'lift_3px_median'),
                               'lift_3px_min': ('geometry', 'lift_3px_min'), 'silhouette_p10': ('geometry', 'silhouette_p10'),
                               'silhouette_median': ('geometry', 'silhouette_median'), 'unusable_frames': ('model', 'unusable_frames')}),
    'camera_trajectory': (('CAMERA_MISMATCH',),
                          {'shift_px_p95': ('geometry', 'shift_px_p95'), 'shift_px_max': ('geometry', 'shift_px_max'),
                           'shift_gain_p95': ('geometry', 'shift_gain_p95')}),
    'object_identity': (('IDENTITY_DRIFT',),
                        {'colour_drift_max': ('identity', 'max'), 'colour_drift_median': ('identity', 'median'), 'face': ('identity', 'face')}),
    'appearance_consistency': (('TEMPORAL_FLICKER', 'TEXTURE_DRIFT', 'INPAINT_FAILURE'),
                               {'flicker_median': ('flicker', 'median'), 'flicker_p95': ('flicker', 'p95'), 'flicker_max': ('flicker', 'max'),
                                'brightness_max': ('flicker', 'brightness_max'), 'drift_median': ('drift', 'median'), 'drift_max': ('drift', 'max'),
                                'detail_ratio_min': ('drift', 'detail_ratio_min'), 'surface_chroma_max': ('surface', 'chroma_max'),
                                'surface_texture_max': ('surface', 'texture_max'), 'surface_error_median': ('surface', 'error_median')}),
    'occlusion': (('OCCLUSION_ERROR',), {'ghost_share_max': ('occlusion', 'ghost_share_max'), 'edge_recall_3px_median': ('occlusion', 'edge_recall_3px_median')}),
}
UNJUDGED = {
    'local_regeneration': 'measured and reported: no model has been asked to regenerate a region of a video here yet, so there is no level to judge against',
    'repeatability': 'measured and reported: a model states whether it is deterministic for a seed; identical outputs are a fact, a spread is compared '
                     'with the flicker a single output shows',
    'resources': 'a fact, not a quality: the peak memory fits the device\'s budget or it does not (ResourcePolicy decides); time is reported',
}


class Refused(Exception):
    pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def run(cmd, timeout=1800):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=timeout, env={**os.environ, 'CUDA_VISIBLE_DEVICES': ''})
    if p.returncode != 0:
        raise Refused(f'{cmd[0]} exit {p.returncode}: {p.stderr.strip()[-400:]}')
    return p.stdout


def frames_of(path, out, size):
    """The candidate as frame pictures at the verifier's size: [paths], what it was (probe)."""
    width, height = size
    path = os.path.abspath(path)
    if os.path.isdir(path):
        names = sorted(n for n in os.listdir(path) if n.lower().endswith('.png'))
        if not names:
            raise Refused(f'{path} holds no PNG frames')
        first = read(os.path.join(path, names[0]), 3)
        probe = {'kind': 'frames', 'path': path, 'frames': len(names), 'size': [first.shape[1], first.shape[0]], 'fps': None,
                 'sha256': hashlib.sha256('\n'.join(f'{n} {sha256_file(os.path.join(path, n))}' for n in names).encode()).hexdigest()}
        if probe['size'] == [width, height]:
            return [os.path.join(path, n) for n in names], {**probe, 'resized': False}
        source = ['-pattern_type', 'glob', '-i', os.path.join(path, '*.png')]
    elif path.lower().endswith(VIDEO) and os.path.isfile(path):
        info = json.loads(run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames', '-show_entries',
                               'stream=codec_name,width,height,r_frame_rate,nb_read_frames', '-of', 'json', path]))['streams'][0]
        rate = [float(x) for x in info['r_frame_rate'].split('/')]
        probe = {'kind': 'video', 'path': path, 'frames': int(info['nb_read_frames']), 'size': [info['width'], info['height']],
                 'fps': round(rate[0] / (rate[1] if len(rate) > 1 and rate[1] else 1), 3), 'codec': info['codec_name'], 'sha256': sha256_file(path)}
        source = ['-i', path]
    else:
        raise Refused(f'{path}: a video file ({", ".join(VIDEO)}) or a directory of PNG frames')
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(out)
    scale = [] if probe['size'] == [width, height] else ['-vf', f'scale={width}:{height}:flags=lanczos']
    run(['ffmpeg', '-v', 'error', '-nostdin', *source, *scale, '-fps_mode', 'passthrough', '-start_number', '1', os.path.join(out, 'frame_%06d.png')])
    names = sorted(os.listdir(out))
    return [os.path.join(out, n) for n in names], {**probe, 'resized': bool(scale), 'decoded': len(names)}


def dig(d, keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def load_suite(path):
    suite = json.load(open(path))
    if suite.get('schema') != SCHEMA:
        raise Refused(f'{path}: not a {SCHEMA} suite')
    return suite


def scene_of(suite, name, package=None, base='.'):
    scene = (suite.get('scenes') or {}).get(name)
    if not scene:
        raise Refused(f'the suite has no scene {name}; it has {sorted(suite.get("scenes") or {})}')
    root = package or os.path.join(base, scene['package']['path'])            # a relative path is beside the suite
    if not os.path.isfile(os.path.join(root, 'manifest.json')):
        raise Refused(f'scene {name}: no Geometry Package at {root}; build it with the scene\'s generator ({scene.get("generator")}) and pass --package')
    have = sha256_file(os.path.join(root, 'manifest.json'))
    return scene, root, {'path': os.path.abspath(root), 'manifest_sha256': have, 'matches_suite': have == scene['package'].get('manifest_sha256')}


def check_of(finding):
    return f'{finding["kind"]}/{finding.get("metric") or "-"}'


def uncalibrated(references):
    """The checks the scene's clay sequence trips: clay is the geometry itself, so there the threshold is what fails."""
    clay = (references or {}).get('clay') or {}
    return {check: n for body in (clay.get('areas') or {}).values() for check, n in (body.get('checks') or {}).items() if n}


def judged_areas(report, thresholds, loose=()):
    out, findings = {}, report.get('findings') or []
    for area, (kinds, metrics) in AREAS.items():
        every = [x for x in findings if x['kind'] in kinds]
        mine = [x for x in every if check_of(x) not in loose]
        body = {'metrics': {name: dig(report['summary'], keys) for name, keys in metrics.items()}, 'judged': bool(thresholds)}
        if thresholds:
            # `findings` and `checks` count everything measured; the verdict, the frames and the worst ones leave out what is not calibrated here
            body.update(verdict='CONSISTENT' if not mine else 'FINDINGS', findings={k: sum(1 for x in every if x['kind'] == k) for k in kinds},
                        checks={c: sum(1 for x in every if check_of(x) == c) for c in sorted({check_of(x) for x in every})},
                        frames_with_findings=len({x['frame'] for x in mine}),
                        worst=[{k: x.get(k) for k in ('kind', 'frame', 'metric', 'value', 'threshold', 'detail', 'evidence')} for x in mine[:3]])
            mine_loose = sorted({c for c in loose if c.split('/')[0] in kinds})
            if mine_loose:
                body['not_calibrated'] = {c: {'findings': sum(1 for x in every if check_of(x) == c), 'clay_findings': loose[c],
                                              'why': 'the scene\'s clay sequence, consistent by construction, trips this check: its threshold was measured on '
                                                     'another scene and does not hold here, so its findings do not count'} for c in mine_loose}
        else:
            body['why_not_judged'] = 'the suite holds no thresholds for this scene: measured only'
        if area == 'object_identity':
            body['objects'] = {name: {k: o.get(k) for k in ('max', 'median', 'frame_of_max')} for name, o in (dig(report['summary'], ('identity', 'objects')) or {}).items()}
            body['surface'] = {name: {k: o.get(k) for k in ('error_max', 'error_median', 'error_frame')}
                               for name, o in (dig(report['summary'], ('surface', 'objects')) or {}).items() if o.get('character')}
        out[area] = body
    return out


def regeneration(before, after, region, frames):
    """Two sequences that should differ only inside region (f0, f1, x0, y0, x1, y1; frames and pixels of the verifier)."""
    f0, f1, x0, y0, x1, y1 = region
    rows, level = [], 1.5 / 255
    for i, f in enumerate(frames):
        if i >= len(before) or i >= len(after):
            break
        a, b = read(before[i], 3), read(after[i], 3)
        if a.shape != b.shape:
            raise Refused(f'--regen: frame {f} is {b.shape[1]}x{b.shape[0]}, the candidate\'s is {a.shape[1]}x{a.shape[0]}')
        diff = np.abs(a - b).max(axis=2)
        inside = np.zeros(diff.shape, bool)
        if f0 <= f <= f1:
            inside[y0:y1, x0:x1] = True
        row = {'frame': f, 'in_region': bool(inside.any()), 'outside_changed_share': round(float((diff[~inside] > level).mean()), 5),
               'outside_max': round(float(diff[~inside].max()), 5)}
        if inside.any():
            ring = dilate(inside, 2) & dilate(~inside, 2)                # two pixels to each side of the region's border
            edge_a, edge_b = sobel(luminance(a)), sobel(luminance(b))
            row.update(inside_changed_share=round(float((diff[inside] > level).mean()), 5), inside_mean=round(float(diff[inside].mean()), 5),
                       seam_ratio=round(float(edge_b[ring].mean() / max(edge_a[ring].mean(), 1e-6)), 4))
        rows.append(row)
    inside_rows = [r for r in rows if r['in_region']]
    if not inside_rows:
        raise Refused(f'--region: frames {f0}..{f1} are not frames of the scene')
    return {'region': {'frames': [f0, f1], 'box': [x0, y0, x1, y1]}, 'frames_compared': len(rows),
            'metrics': {'outside_changed_share_max': max(r['outside_changed_share'] for r in rows), 'outside_max': max(r['outside_max'] for r in rows),
                        'frames_changed_outside': sum(1 for r in rows if r['outside_changed_share'] > 0),
                        'inside_changed_share_min': min(r['inside_changed_share'] for r in inside_rows),
                        'inside_mean_median': round(float(np.median([r['inside_mean'] for r in inside_rows])), 5),
                        'seam_ratio_max': max(r['seam_ratio'] for r in inside_rows)},
            'facts': {'outside_untouched': all(r['outside_changed_share'] == 0 for r in rows), 'inside_changed': all(r['inside_changed_share'] > 0 for r in inside_rows)},
            'changed_level': f'a pixel counts as changed above {round(level, 5)} (1.5/255) in any colour channel',
            'judged': False, 'why_not_judged': UNJUDGED['local_regeneration'], 'per_frame': rows}


def repeatability(first, second, probes):
    rows = []
    for a_path, b_path in zip(first, second):
        a, b = read(a_path, 3), read(b_path, 3)
        if a.shape != b.shape:
            raise Refused('--repeat: the two outputs have different sizes')
        diff = np.abs(a - b)
        rows.append((float(diff.mean()), float(diff.max()), bool((diff == 0).all())))
    return {'frames_compared': len(rows), 'frame_counts': [len(first), len(second)],
            'metrics': {'difference_median': round(float(np.median([r[0] for r in rows])), 6), 'difference_max_frame_mean': round(max(r[0] for r in rows), 6),
                        'difference_max_pixel': round(max(r[1] for r in rows), 6), 'identical_frames': sum(1 for r in rows if r[2])},
            'facts': {'identical_files': probes[0]['sha256'] == probes[1]['sha256'], 'identical_pictures': all(r[2] for r in rows) and len(first) == len(second)},
            'judged': False, 'why_not_judged': UNJUDGED['repeatability']}


def resources(receipt_path, devices_path):
    receipt = json.load(open(receipt_path))
    measures, device = receipt.get('measures') or {}, receipt.get('device')
    uuid = device.get('uuid') if isinstance(device, dict) else device
    peak = next((measures[k] for k in ('vram_peak_mib', 'peak_vram_mib', 'vram_mib') if measures.get(k) is not None), None)
    body = {'receipt': os.path.abspath(receipt_path), 'receipt_sha256': sha256_file(receipt_path), 'state': receipt.get('state'), 'label': receipt.get('label'),
            'model': (receipt.get('model') or {}).get('name'), 'device': device,
            'metrics': {'vram_peak_mib': peak, 'seconds': measures.get('seconds') or measures.get('wall_s'), 'frames': measures.get('frames') or measures.get('frame_count')},
            'judged': False, 'why_not_judged': UNJUDGED['resources']}
    if body['metrics']['seconds'] and body['metrics']['frames']:
        body['metrics']['seconds_per_frame'] = round(body['metrics']['seconds'] / body['metrics']['frames'], 3)
    if devices_path and uuid:
        listed = json.load(open(devices_path))
        row = next((d for d in listed.get('devices') or [] if d.get('uuid') == uuid), None)
        body['facts'] = ({'device_known': False} if not row else
                         {'device_known': True, 'role': row.get('role'), 'reserved': bool(row.get('reserved')), 'budget_mib': row.get('budget_mib'),
                          'fits_budget': None if peak is None or row.get('budget_mib') is None else bool(peak <= row['budget_mib'])})
    return body


def measure(a):
    suite = load_suite(a.suite)
    scene, root, package = scene_of(suite, a.scene, a.package, os.path.dirname(os.path.abspath(a.suite)))
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    pkg = Package(root, scale=int(scene['package'].get('verifier_scale', 1)), cache_frames=12)
    size, t0 = (pkg.width, pkg.height), time.time()
    paths, probe = frames_of(a.candidate, os.path.join(out, 'candidate-frames'), size)
    expect = {'frames': len(pkg.frames), 'fps': pkg.fps, 'aspect': round(pkg.full_width / pkg.full_height, 4)}
    hard = {'frames': probe['frames'], 'expected_frames': expect['frames'], 'fps': probe['fps'], 'expected_fps': expect['fps'],
            'aspect': round(probe['size'][0] / probe['size'][1], 4), 'expected_aspect': expect['aspect']}
    hard['pass'] = bool(hard['frames'] == hard['expected_frames'] and (hard['fps'] is None or abs(hard['fps'] - hard['expected_fps']) < 0.01)
                        and abs(hard['aspect'] - hard['expected_aspect']) < 0.01)
    thresholds = (suite.get('thresholds') or {}).get(a.scene) or (suite.get('thresholds') or {}).get('default')
    T = thresholds['values'] if thresholds else None
    pictures = {f: read(p, 3) for f, p in zip(pkg.frames, paths)}       # frame for frame, in order; a missing tail is in `hard`
    report = V.verify_pictures(pkg, pictures, os.path.join(out, 'verify'), T or {}, Engine(pkg), label=a.label or os.path.basename(a.candidate),
                               log=lambda *m: print(*m, flush=True))
    references = (suite.get('references') or {}).get(a.scene) or {}
    areas = judged_areas(report, T, uncalibrated(references))
    extra_probe = None
    if a.regen:
        if not a.region:
            raise Refused('--regen needs --region F0 F1 X0 Y0 X1 Y1')
        again, extra_probe = frames_of(a.regen, os.path.join(out, 'regen-frames'), size)
        areas['local_regeneration'] = {**regeneration(paths, again, a.region, pkg.frames), 'regenerated': extra_probe}
    else:
        areas['local_regeneration'] = {'measured': False, 'judged': False, 'why': 'no regenerated sequence was given (--regen with --region)'}
    if a.repeat:
        second, second_probe = frames_of(a.repeat, os.path.join(out, 'repeat-frames'), size)
        areas['repeatability'] = {**repeatability(paths, second, (probe, second_probe)), 'second': second_probe}
    else:
        areas['repeatability'] = {'measured': False, 'judged': False, 'why': 'no second output of the same task and seed was given (--repeat)'}
    areas['resources'] = resources(a.receipt, a.devices) if a.receipt else {'measured': False, 'judged': False, 'why': 'no worker receipt was given (--receipt)'}
    for area, body in areas.items():
        if body.get('metrics'):
            body['references'] = {name: (ref.get('areas') or {}).get(area) for name, ref in references.items() if (ref.get('areas') or {}).get(area)}
    judged = [k for k, b in areas.items() if b.get('judged')]
    result = {'schema': RESULT, 'benchmark': {'schema': suite['schema'], 'version': suite['version'], 'suite': os.path.abspath(a.suite), 'suite_sha256': sha256_file(a.suite)},
              'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'label': a.label or os.path.basename(a.candidate), 'kind': a.kind,
              'what_this_is': {'candidate': 'the output of a video model under test', 'reference': 'a reference sequence, not a video model\'s output',
                               'fixture': 'FIXTURE: a pipeline test picture, not a model\'s output'}[a.kind],
              'scene': {'id': a.scene, 'exercises': scene.get('exercises'), 'package': package, 'verifier_size': list(size), 'frames': len(pkg.frames), 'fps': pkg.fps},
              'candidate': probe, 'hard': hard,
              'thresholds': None if not thresholds else {'from': thresholds.get('from'), 'measured_on': thresholds.get('measured_on'), 'values': T},
              'areas': areas,
              'verdict': {'hard': 'PASS' if hard['pass'] else 'FAIL', **{k: areas[k].get('verdict') for k in judged},
                          'not_judged': {k: b.get('why_not_judged') or b.get('why') for k, b in areas.items() if not b.get('judged')},
                          **({'not_calibrated': {k: sorted(b['not_calibrated']) for k, b in areas.items() if b.get('not_calibrated')}}
                             if any(b.get('not_calibrated') for b in areas.values()) else {}),
                          'no_single_score': 'each area stands for itself; a model is taken into production on the areas its use needs'},
              'verifier_report': report['path'], 'seconds': round(time.time() - t0, 1), 'device': 'cpu',
              'not_measured': ['facial identity (no face model is installed)', 'the meaning of the picture (people, objects, style): a vision review, not this tool',
                               'audio']}
    path = os.path.join(out, 'benchmark.json')
    json.dump(result, open(path + '.tmp', 'w'), indent=1, ensure_ascii=False, default=str)
    os.replace(path + '.tmp', path)
    print(json.dumps({'result': path, 'verdict': result['verdict'], 'seconds': result['seconds']}, indent=1, ensure_ascii=False), flush=True)
    return 0 if hard['pass'] and all(areas[k].get('verdict') == 'CONSISTENT' for k in judged) else 1


def clay(a):
    suite = load_suite(a.suite)
    scene, root, package = scene_of(suite, a.scene, a.package, os.path.dirname(os.path.abspath(a.suite)))
    pkg = Package(root, scale=int(scene['package'].get('verifier_scale', 1)), cache_frames=2)
    os.makedirs(a.out, exist_ok=True)
    for i, f in enumerate(pkg.frames, 1):
        write(os.path.join(a.out, f'frame_{i:06d}.png'), pkg.clay(f))
    print(json.dumps({'scene': a.scene, 'frames': len(pkg.frames), 'size': [pkg.width, pkg.height], 'out': os.path.abspath(a.out), 'package': package}), flush=True)
    return 0


def reference(a):
    """A measured result becomes a reference level of its scene in the suite: the metrics of each area, and where they came from."""
    suite, result = load_suite(a.suite), json.load(open(a.result))
    if result.get('schema') != RESULT or result['scene']['id'] != a.scene:
        raise Refused(f'{a.result}: not a benchmark result of scene {a.scene}')
    if result['kind'] == 'candidate':
        raise Refused('a candidate\'s result is not a reference level: measure it with --kind reference or fixture when that is what it is')
    areas = {k: {'metrics': b['metrics'], **({k: b[k] for k in ('verdict', 'findings', 'checks', 'frames_with_findings', 'not_calibrated') if k in b} if b.get('judged') else {}),
                 **({'facts': b['facts']} if b.get('facts') else {})} for k, b in result['areas'].items() if b.get('metrics')}
    suite.setdefault('references', {}).setdefault(a.scene, {})[a.name] = {
        'what': a.what or result['what_this_is'], 'kind': result['kind'], 'label': result['label'], 'result': os.path.relpath(os.path.abspath(a.result), os.path.dirname(os.path.abspath(a.suite))),
        'result_sha256': sha256_file(a.result), 'candidate_sha256': result['candidate']['sha256'], 'measured_at': result['at'],
        'package_manifest_sha256': result['scene']['package']['manifest_sha256'], 'hard': result['hard'], 'areas': areas}
    json.dump(suite, open(a.suite + '.tmp', 'w'), indent=1, ensure_ascii=False)
    os.replace(a.suite + '.tmp', a.suite)
    print(json.dumps({'suite': a.suite, 'scene': a.scene, 'reference': a.name, 'areas': sorted(areas)}), flush=True)
    return 0


def show(a):
    suite = load_suite(a.suite)
    print(f'{suite["schema"]} version {suite["version"]}')
    for name, scene in suite['scenes'].items():
        print(f'\nscene {name}: {scene["package"]["frames"]} frames at {scene["package"]["fps"]} fps, {scene["package"]["resolution"]}; {"; ".join(scene["exercises"])}')
        references = (suite.get('references') or {}).get(name) or {}
        loose = uncalibrated(references)
        if loose:
            print(f'  not calibrated on this scene (its clay sequence trips them; their findings do not count): {", ".join(sorted(loose))}')
        for ref, body in references.items():
            print(f'  reference {ref} ({body["kind"]}): {body["what"]}')
            for area, b in body['areas'].items():
                apart = sum(n for c, n in (b.get('checks') or {}).items() if c in loose)
                count = sum((b.get('findings') or {}).values()) - apart
                judged = (f'{"FINDINGS" if count else "CONSISTENT"} {count} finding(s)' + (f' (+{apart} not calibrated)' if apart else '')) if b.get('verdict') else 'not judged'
                print(f'    {area:24s} {judged:44s} ' + ' '.join(f'{k}={v}' for k, v in b['metrics'].items() if isinstance(v, (int, float))))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    m = sub.add_parser('measure')
    m.add_argument('suite'), m.add_argument('scene'), m.add_argument('candidate'), m.add_argument('out')
    m.add_argument('--label')
    m.add_argument('--kind', default='candidate', choices=['candidate', 'reference', 'fixture'])
    m.add_argument('--package')
    m.add_argument('--repeat')
    m.add_argument('--regen')
    m.add_argument('--region', type=int, nargs=6, metavar=('F0', 'F1', 'X0', 'Y0', 'X1', 'Y1'))
    m.add_argument('--receipt')
    m.add_argument('--devices')
    r = sub.add_parser('reference')
    r.add_argument('suite'), r.add_argument('scene'), r.add_argument('name'), r.add_argument('result')
    r.add_argument('--what')
    c = sub.add_parser('clay')
    c.add_argument('suite'), c.add_argument('scene'), c.add_argument('out')
    c.add_argument('--package')
    s = sub.add_parser('show')
    s.add_argument('suite')
    a = ap.parse_args()
    try:
        return {'measure': measure, 'reference': reference, 'clay': clay, 'show': show}[a.cmd](a)
    except Refused as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), flush=True)
        return 2


if __name__ == '__main__':
    sys.exit(main())
