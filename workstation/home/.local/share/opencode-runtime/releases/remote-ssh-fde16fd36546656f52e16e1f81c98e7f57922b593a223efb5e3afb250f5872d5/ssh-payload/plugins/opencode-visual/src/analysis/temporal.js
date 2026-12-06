function intersectionArea(a, b) {
  return Math.max(0, Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x))
    * Math.max(0, Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y));
}

function animationWindows(timeline) {
  const active = new Map(), windows = [], end = timeline.frames.at(-1)?.t_ms ?? 0;
  for (const event of [...(timeline.events ?? [])].sort((a, b) => a.t_ms - b.t_ms)) {
    const target = event.data?.target;
    if (!target) continue;
    const key = JSON.stringify([target, event.data?.name ?? '']);
    if (['transitionrun', 'animationstart'].includes(event.type)) active.set(key, { start_ms: event.t_ms, end_ms: end, target, event });
    if (['transitionend', 'transitioncancel', 'animationend', 'animationcancel'].includes(event.type) && active.has(key)) {
      const value = active.get(key); value.end_ms = event.t_ms; windows.push(value); active.delete(key);
    }
  }
  windows.push(...active.values());
  return windows.map(window => {
    const boxes = (timeline.snapshots ?? []).flatMap(snapshot =>
      (snapshot.elements ?? []).filter(element => element.selector === window.target && element.visible && element.bbox)
        .map(element => element.bbox));
    // The changed pixels include both the vacated and newly occupied regions.
    if (boxes.length) {
      const x = Math.min(...boxes.map(box => box.x)), y = Math.min(...boxes.map(box => box.y));
      const right = Math.max(...boxes.map(box => box.x + box.width)), bottom = Math.max(...boxes.map(box => box.y + box.height));
      return { ...window, boxes: [{ x, y, width: right - x, height: bottom - y }] };
    }
    return { ...window, boxes };
  });
}

/** Distances describe sampled pixels, not animation quality or perceptual intent. */
export function temporalSummary(timeline, pixels, ledger) {
  const frames = timeline.frames;
  const byID = new Map(frames.map(frame => [frame.id, frame]));
  const pairs = pixels.pairs.map(pair => ({ ...pair,
    start_ms: byID.get(pair.from_frame_id).t_ms,
    end_ms: byID.get(pair.to_frame_id).t_ms,
    delta_ms: byID.get(pair.to_frame_id).t_ms - byID.get(pair.from_frame_id).t_ms,
  }));
  const animationRegions = animationWindows(timeline);
  const retained = new Map();
  const retain = (frame, reason, priority = 0) => {
    if (!frame) return;
    const existing = retained.get(frame.id);
    if (existing) { if (!existing.reasons.includes(reason)) existing.reasons.push(reason); existing.priority = Math.max(existing.priority, priority); }
    else retained.set(frame.id, { frame, reasons: [reason], priority });
  };
  retain(frames[0], 'first', 100);
  retain(frames.at(-1), 'last', 100);
  for (const frame of frames) if (frame.checkpoint) retain(frame, 'checkpoint', 90);
  let lastRetained = frames[0], motion = null;
  const segments = [];
  for (const pair of pairs) {
    const frame = byID.get(pair.to_frame_id), prior = byID.get(pair.from_frame_id);
    if (frame.action_id !== prior.action_id) retain(frame, 'action_boundary', 80);
    // A small control can move visibly while occupying far below 0.2% of a large
    // viewport. Lower the pixel-area gate only when runtime timing and a target
    // rectangle independently corroborate the location of the changed pixels.
    const correlated = pair.bbox && pair.changed_pixels >= 8 && pair.strong_changed_pixels >= 4
      && pair.change_ratio >= .00005 ? animationRegions.filter(region =>
        pair.end_ms >= region.start_ms && pair.start_ms <= region.end_ms
        && region.boxes.some(box => intersectionArea(pair.bbox, box) >= pair.bbox.width * pair.bbox.height * .5)) : [];
    const changed = pair.change_ratio > .002 || pair.dimension_changed || correlated.length > 0;
    pair.motion_detection = pair.dimension_changed ? 'geometry_change' : pair.change_ratio > .002 ? 'global_pixel_ratio'
      : correlated.length ? 'animation_target_pixel_change' : null;
    if (correlated.length) pair.animation_targets = [...new Set(correlated.map(region => region.target))];
    if (changed) {
      if (!motion) motion = { start_ms: pair.start_ms, end_ms: pair.end_ms, frame_ids: [prior.id], changes: [], action_ids: new Set(), animation_events: new Map(), methods: new Set() };
      motion.end_ms = pair.end_ms; motion.frame_ids.push(frame.id); motion.changes.push(pair.change_ratio);
      motion.methods.add(pair.motion_detection);
      for (const region of correlated) motion.animation_events.set(region.event.id, region.event);
      if (prior.action_id) motion.action_ids.add(prior.action_id);
      if (frame.action_id) motion.action_ids.add(frame.action_id);
    } else if (motion) { segments.push(motion); motion = null; }
    if (pair.change_ratio > .01 || pair.dimension_changed || correlated.length) {
      retain(frame, correlated.length ? 'animation_target_pixel_change' : pair.change_ratio > .35 ? 'large_pixel_change' : 'pixel_change', pair.change_ratio * 50 + (correlated.length ? 2 : 0));
      lastRetained = frame;
    } else if (frame.t_ms - lastRetained.t_ms >= 1200) {
      retain(frame, 'time_coverage', 1); lastRetained = frame;
    }
  }
  if (motion) segments.push(motion);
  // Hard context budget. Full frames remain addressable in the timeline store.
  const keyframes = [...retained.values()].sort((a, b) => b.priority - a.priority || a.frame.t_ms - b.frame.t_ms)
    .slice(0, 32).sort((a, b) => a.frame.t_ms - b.frame.t_ms)
    .map(({ frame, reasons }) => ({ frame_id: frame.id, t_ms: frame.t_ms, artifact: frame.artifact,
      evidence_id: ledger.add(frame), reasons }));
  const motionSegments = segments.map(segment => ({
    kind: 'observed_frame_change', start_ms: segment.start_ms, end_ms: segment.end_ms,
    duration_ms: segment.end_ms - segment.start_ms, frame_ids: segment.frame_ids,
    action_ids: [...segment.action_ids], sample_count: segment.frame_ids.length,
    detection_methods: [...segment.methods],
    peak_change_ratio: Math.max(...segment.changes),
    mean_change_ratio: segment.changes.reduce((a, b) => a + b, 0) / segment.changes.length,
    evidence: [...new Set([ledger.add(byID.get(segment.frame_ids[0])), ledger.add(byID.get(segment.frame_ids.at(-1))),
      ...[...segment.animation_events.values()].map(event => ledger.add(event))])],
  }));
  return { keyframes, motion_segments: motionSegments, metrics: { ...pixels.worker,
    frames_analyzed: frames.length, retained_keyframes: keyframes.length,
    dropped_keyframe_candidates: Math.max(0, retained.size - keyframes.length),
    sampled_duration_ms: frames.length > 1 ? frames.at(-1).t_ms - frames[0].t_ms : 0,
    observed_motion_ms: motionSegments.reduce((sum, segment) => sum + segment.duration_ms, 0),
    small_motion_gate: { minimum_changed_thumbnail_pixels: 8, minimum_strong_thumbnail_pixels: 4,
      minimum_change_ratio: .00005, strong_channel_delta: 48, requires: 'animation timing plus target bbox overlap >= 50%' },
    transitions: pairs,
    limitations: ['Metrics use RGB thumbnails, not full-resolution SSIM.',
      'Intervals between captured frames may contain unobserved changes; sampled motion does not prove FPS or jank.'],
  } };
}
