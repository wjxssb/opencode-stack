#!/usr/bin/env python3
"""CPU-only native-frame thumbnail analysis, never a codec or provider client."""
import json, math, os, resource, sys
resource.setrlimit(resource.RLIMIT_CPU, (25, 26))
resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
from PIL import Image, ImageChops, ImageStat
req = json.load(sys.stdin)
if req.get('operation') == 'dimensions':
    paths = req.get('paths', [])
    if not (1 <= len(paths) <= 240): raise ValueError('Invalid dimension batch')
    result=[]
    for filename in paths:
        if not os.path.isabs(filename) or os.stat(filename).st_size > 16*1024*1024: raise ValueError('Invalid rendered image')
        with Image.open(filename) as im:
            if im.width*im.height > 50000000: raise ValueError('Image dimension budget exceeded')
            result.append({'width':im.width,'height':im.height})
    print(json.dumps(result));sys.exit(0)
width, height = req['width'], req['height']
pts = req['pts_ms']
if not (1 <= len(pts) <= 3600 and width == 160 and height == 90):
    raise ValueError('Invalid bounded thumbnail input')
if os.stat(req['path']).st_size != len(pts) * width * height:
    raise ValueError('Decoded thumbnail count differs from PTS frame count')
records, segments, scene_changes, candidates = [], [], [], {}
intervals = {'static': 2000, 'small_motion': 200, 'high_motion': 67, 'uncertain': 100, 'scene_change': 0}
def retain(index, reason, priority):
    row = candidates.setdefault(index, {'index': index, 't_ms': pts[index], 'reasons': [], 'priority': 0})
    if reason not in row['reasons']: row['reasons'].append(reason)
    row['priority'] = max(row['priority'], priority)
retain(0, 'first', 1000)
retain(len(pts)-1, 'last', 1000)
last_selected, previous, previous_kind, segment = 0, None, 'static', None
with open(req['path'], 'rb') as stream:
    for index, t_ms in enumerate(pts):
        frame = Image.frombytes('L', (width, height), stream.read(width*height))
        if previous is None:
            previous = frame
            continue
        delta = ImageChops.difference(previous, frame)
        mean = ImageStat.Stat(delta).mean[0] / 255
        mask = delta.point(lambda value: 255 if value > 14 else 0)
        changed = mask.histogram()[255]
        ratio = changed/(width*height)
        box = mask.getbbox()
        roi = None if box is None else {'x': round(box[0]*req['display_width']/width, 3), 'y': round(box[1]*req['display_height']/height, 3), 'width': round((box[2]-box[0])*req['display_width']/width, 3), 'height': round((box[3]-box[1])*req['display_height']/height, 3)}
        kind = 'scene_change' if ratio > .65 and mean > .12 else 'static' if changed == 0 and mean < .002 else 'uncertain' if ratio < .0015 or (changed == 0 and mean >= .002) else 'small_motion' if ratio <= .03 else 'high_motion'
        row = {'from_index': index-1, 'to_index': index, 'start_ms': pts[index-1], 'end_ms': t_ms, 'kind': kind, 'change_ratio': round(ratio, 7), 'mean_luma_delta': round(mean, 7), 'changed_pixels': changed, 'bbox': roi}
        records.append(row)
        if kind == 'scene_change':
            scene_changes.append(row)
            retain(index-1, 'scene_before', 950)
            retain(index, 'scene_after', 950)
        if kind != previous_kind:
            retain(index-1, 'motion_boundary_before', 900)
            retain(index, 'motion_boundary_after', 900)
        if kind != 'static' and previous_kind == 'static':
            retain(index, 'important_event', 960)
        if t_ms-pts[last_selected] >= intervals[kind]:
            retain(index, 'adaptive_'+kind, 100 + min(ratio, .6)*100)
            last_selected = index
        if segment is None or segment['kind'] != kind:
            if segment: segments.append(segment)
            segment = {'kind': kind, 'start_ms': pts[index-1], 'end_ms': t_ms, 'from_index': index-1, 'to_index': index, 'peak_change_ratio': round(ratio, 7), 'bbox': roi, 'transitions': 1}
        else:
            segment['end_ms'], segment['to_index'] = t_ms, index
            segment['transitions'] += 1
            if ratio > segment['peak_change_ratio']:
                segment['peak_change_ratio'], segment['bbox'] = round(ratio, 7), roi
        previous, previous_kind = frame, kind
if segment: segments.append(segment)
ranked = sorted(candidates.values(), key=lambda r: (-r['priority'], r['index']))
selected = sorted(ranked[:req['max_frames']], key=lambda r:r['index'])
important = [r for r in candidates.values() if r['priority'] >= 900]
selected_ids = {r['index'] for r in selected}
print(json.dumps({'selected': selected, 'segments': segments[:256], 'scene_changes': scene_changes[:128], 'transitions': records[:3600], 'metrics': {'method':'bounded_native_pts_adaptive_luma_v1', 'native_frames_analyzed':len(pts), 'selected_frames':len(selected), 'candidate_frames':len(candidates), 'frame_reduction_ratio':round(1-len(selected)/len(pts), 7), 'important_event_candidates':len(important), 'important_event_retained':sum(r['index'] in selected_ids for r in important), 'important_event_retention':round(sum(r['index'] in selected_ids for r in important)/max(1,len(important)), 7), 'segments_omitted':max(0,len(segments)-256), 'scene_changes_omitted':max(0,len(scene_changes)-128), 'static_transitions':sum(r['kind']=='static' for r in records), 'small_motion_transitions':sum(r['kind']=='small_motion' for r in records), 'high_motion_transitions':sum(r['kind']=='high_motion' for r in records), 'uncertain_transitions':sum(r['kind']=='uncertain' for r in records), 'sample_intervals_ms':intervals}}))
