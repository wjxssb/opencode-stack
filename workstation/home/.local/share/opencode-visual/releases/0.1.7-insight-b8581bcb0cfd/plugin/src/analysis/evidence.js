import { createHash } from 'node:crypto';

export function stableId(prefix, ...parts) {
  return `${prefix}_${createHash('sha256').update(JSON.stringify(parts)).digest('hex').slice(0, 32)}`;
}

export function actionScopes(timeline) {
  const occurrences = new Map();
  return new Map((timeline.actions ?? []).map((action, index) => {
    const step = timeline.source?.scenario?.[index] ?? {};
    const semantic = JSON.stringify([action.action ?? action.type ?? action.kind ?? step.action,
      action.selector ?? action.target ?? step.selector ?? { role: step.role, name: step.name },
      action.checkpoint ?? step.label ?? '', action.key ?? step.key ?? '', action.url ?? step.url ?? '',
      action.value ?? step.value ?? null, step.width ?? null, step.height ?? null]);
    const occurrence = (occurrences.get(semantic) ?? 0) + 1;
    occurrences.set(semantic, occurrence);
    // Do not echo filled text or other action values into public comparison keys.
    return [action.id, `action:${stableId('semantic', semantic).slice(9)}:${occurrence}`];
  }));
}

export function scopeOf(record, scopes) {
  if (/^action-\d+$/.test(record.checkpoint ?? '') && scopes.has(record.action_id)) return scopes.get(record.action_id);
  if (record.checkpoint) return `checkpoint:${record.checkpoint}`;
  return scopes.get(record.action_id) ?? 'capture';
}

export function makeLedger(timeline) {
  const values = new Map((timeline.evidence ?? []).map(value => [value.id, value]));
  const frames = timeline.frames ?? [];
  const add = (record, extras = {}) => {
    const frame = record.artifact ? record : frames.reduce((closest, candidate) =>
      !closest || Math.abs(candidate.t_ms - record.t_ms) < Math.abs(closest.t_ms - record.t_ms) ? candidate : closest, null);
    const event = (timeline.events ?? []).find(candidate => candidate === record || candidate.id === record.id);
    const value = { id: '', timeline_id: timeline.id, t_ms: record.t_ms ?? frame?.t_ms ?? 0,
      ...(frame ? { frame_id: frame.id, artifact: frame.artifact } : {}),
      ...(event ? { event_id: event.id } : {}),
      ...(record.action_id ? { action_id: record.action_id } : frame?.action_id ? { action_id: frame.action_id } : {}),
      ...extras };
    value.id = stableId('ve', timeline.id, value.frame_id, value.event_id, value.t_ms, value.bbox, value.action_id);
    values.set(value.id, value);
    return value.id;
  };
  return { add, values: () => [...values.values()] };
}
