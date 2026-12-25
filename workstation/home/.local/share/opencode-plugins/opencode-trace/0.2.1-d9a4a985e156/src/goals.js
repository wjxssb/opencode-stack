// Verifiable goals: the consumer side of the acceptance protocol (v1). A tool states in its structured result
// whether a named check is met; Trace keeps one goal node per check key, recites the open ones every request and
// refuses to close the ledger over them.
//
// The status taxonomy is PASS | FAIL | UNMEASURED | STALE. It changes ONLY from a host-observed tool result that
// carries an `acceptance` array (claims.js: prose can only ever be CLAIMED; host measurement is evidence). A note may
// add a goal as text and attach the check key that will measure it; such a goal is UNMEASURED until that tool reports.
//
// Status rules, per signal for key K (kept deliberately simple):
//   pass true / false        -> PASS / FAIL; the signal's `state` becomes the goal's measured_state.
//   pass null, declares true -> UNMEASURED: the goal itself was (re)defined, so an earlier measurement is history.
//   pass null, otherwise     -> the tool could not measure. A prior PASS/FAIL whose measured_state equals this
//                               signal's state still stands; any other prior measurement becomes STALE.
//   sibling rule             -> keys share a scope when they agree up to their last '#'
//                               (blender_target:shuttle.blend#side and ...#planform). A signal with a `state` makes
//                               every sibling PASS/FAIL measured at a different state STALE: the work it measured has
//                               changed since.
import { claimFromProse } from './claims.js';

export const GOAL_LIMITS = Object.freeze({ goals: 32, signalsPerResult: 16, mediaPerSignal: 2, mediaPerResult: 8, history: 8, flags: 4,
  findings: 8, measurementsPerGoal: 16, recitedFindings: 2,
  reciteBytes: 1200, reciteOpen: 8, references: 4, keyChars: 200, titleChars: 80, summaryChars: 240, waiverChars: 300, noteGoals: 8 });
export const GOAL_STATUSES = Object.freeze(['PASS', 'FAIL', 'UNMEASURED', 'STALE']);
export const OPEN_STATUSES = Object.freeze(new Set(['FAIL', 'UNMEASURED', 'STALE']));
export const isOpen = goal => OPEN_STATUSES.has(goal?.status);
// Tools whose structured output carries text the model wrote or a tool echoed (a Code Mode script's return value, a
// subagent's reply, a shell's stdout, a file's bytes): an `acceptance` there is not a measurement. Code Mode's inner
// calls reach execute.after under their own names and are read there.
export const ACCEPTANCE_IGNORED_TOOLS = Object.freeze(new Set(['execute', 'task', 'batch', 'bash', 'shell', 'read', 'grep', 'glob',
  'list', 'ls', 'webfetch', 'websearch', 'write', 'edit', 'multiedit', 'patch', 'apply_patch', 'question', 'todowrite', 'todoread']));

const COMPARATORS = new Set(['>=', '>', '<=', '<', '==', '!=']);
export const MODALITIES = Object.freeze(new Set(['image', 'video', 'audio', 'text', 'model']));
const NEGATED = { '>=': '<', '>': '<=', '<=': '>', '<': '>=', '==': '!=', '!=': '==' };
const CONTROL = /[\u0000-\u001f\u007f]/;
const one = (value, max) => String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, max);
const elide = (value, max) => { const text = one(value, Infinity), head = Math.floor(max / 3);
  return text.length <= max ? text : `${text.slice(0, head)}…${text.slice(head + 1 - max)}`; };
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const optionalText = (entry, field, max, dropped) => {
  if (entry[field] === undefined || entry[field] === null) return undefined;
  if (typeof entry[field] !== 'string' || !entry[field].trim()) { dropped.push(field); return undefined; }
  return one(entry[field], max);
};
export const goalScope = key => { const at = key.lastIndexOf('#'); return at > 0 ? key.slice(0, at) : null; };
export const defaultTitle = key => { const at = key.lastIndexOf('#'); return elide(at >= 0 && at < key.length - 1 ? key.slice(at + 1) : key, 48); };
export const validGoalKey = key => typeof key === 'string' && key.trim().length > 0 && key.length <= GOAL_LIMITS.keyChars && !CONTROL.test(key);

/** Where a tool result carries `acceptance`: a plugin tool's (or an MCP tool's structuredContent, which Core hands on
 * as) `output`, or the structuredContent of an MCP error result. Strings are never parsed: text is not a signal. */
export function acceptanceOf(event) {
  const output = event?.result?.output;
  if (isObject(output) && output.acceptance !== undefined) return { list: output.acceptance, from: 'output' };
  const structured = event?.error?.metadata?.mcp?.returned?.structured;
  if (isObject(structured) && structured.acceptance !== undefined) return { list: structured.acceptance, from: 'mcp_error_structured' };
  return null;
}

function mediaList(value, dropped, field) {
  if (value === undefined || value === null) return [];
  const list = isObject(value) ? value.media : undefined;
  if (list === undefined) return [];
  if (!Array.isArray(list)) { dropped.push(field); return []; }
  const out = [];
  for (const item of list) {
    let file = typeof item === 'string' ? item.trim() : null;
    if (file?.startsWith('file://')) { try { file = decodeURI(file.slice(7)); } catch { file = null; } }
    if (!file || !file.startsWith('/') || CONTROL.test(file) || file.length > 1024) { dropped.push(field); continue; }
    if (!out.includes(file)) out.push(file);
  }
  if (out.length > GOAL_LIMITS.mediaPerSignal) dropped.push(`${field}:over_${GOAL_LIMITS.mediaPerSignal}`);
  return out.slice(0, GOAL_LIMITS.mediaPerSignal);
}

function measureOf(m, dropped, field) {
  if (m === undefined || m === null) return undefined;
  const ok = isObject(m) && typeof m.metric === 'string' && m.metric.trim() && Number.isFinite(m.value)
    && (m.threshold === undefined || m.threshold === null || Number.isFinite(m.threshold))
    && (m.comparator === undefined || m.comparator === null || COMPARATORS.has(m.comparator));
  if (!ok) { dropped.push(field); return undefined; }
  return { metric: one(m.metric, 40), value: m.value,
    ...(Number.isFinite(m.threshold) ? { threshold: m.threshold } : {}), ...(COMPARATORS.has(m.comparator) ? { comparator: m.comparator } : {}) };
}

// v1.1 findings: what differs and where, most important first, written by the measuring tool.
function findingsOf(list, dropped) {
  if (list === undefined || list === null) return undefined;
  if (!Array.isArray(list)) { dropped.push('findings'); return undefined; }
  const out = [];
  for (const f of list) {
    if (!isObject(f) || typeof f.what !== 'string' || !f.what.trim()) { dropped.push('findings'); continue; }
    if (out.length >= GOAL_LIMITS.findings) { dropped.push(`findings:over_${GOAL_LIMITS.findings}`); break; }
    const local = [];
    const finding = Object.fromEntries(Object.entries({ what: one(f.what, 240), where: optionalText(f, 'where', 120, local),
      severity: optionalText(f, 'severity', 16, local), measure: measureOf(f.measure, local, 'measure') }).filter(([, v]) => v !== undefined));
    if (local.length) dropped.push(...local.map(x => `findings.${x}`));
    out.push(finding);
  }
  return out.length ? out : undefined;
}

/** Shape check. An entry without a valid key or pass is ignored whole; a malformed optional field is dropped (and
 * named) while the measurement itself still counts: losing a FAIL to a bad label would hide the failure. */
export function parseAcceptance(list) {
  const signals = [], ignored = [];
  if (!Array.isArray(list)) return { signals, ignored: [{ index: null, reason: 'acceptance is not an array' }] };
  list.forEach((entry, index) => {
    if (index >= GOAL_LIMITS.signalsPerResult) { ignored.push({ index, reason: `over ${GOAL_LIMITS.signalsPerResult} entries per result` }); return; }
    if (!isObject(entry)) { ignored.push({ index, reason: 'entry is not an object' }); return; }
    if (!validGoalKey(entry.key)) { ignored.push({ index, reason: `key must be a string of 1-${GOAL_LIMITS.keyChars} characters without control characters` }); return; }
    if (!(entry.pass === true || entry.pass === false || entry.pass === null)) { ignored.push({ index, key: elide(entry.key, 80), reason: 'pass must be true, false or null' }); return; }
    const dropped = [];
    const measure = measureOf(entry.measure, dropped, 'measure');
    if (entry.declares !== undefined && typeof entry.declares !== 'boolean') dropped.push('declares');
    const signal = { key: entry.key.trim(), pass: entry.pass, declares: entry.declares === true,
      title: optionalText(entry, 'title', GOAL_LIMITS.titleChars, dropped),
      summary: optionalText(entry, 'summary', GOAL_LIMITS.summaryChars, dropped),
      subject: optionalText(entry, 'subject', 160, dropped), state: optionalText(entry, 'state', 120, dropped),
      measure, evidence_media: mediaList(entry.evidence, dropped, 'evidence.media'),
      reference_media: mediaList(entry.reference, dropped, 'reference.media'),
      reference_label: isObject(entry.reference) ? optionalText(entry.reference, 'label', 120, dropped) : undefined,
      diff_media: mediaList(entry.diff, dropped, 'diff.media'), findings: findingsOf(entry.findings, dropped),
      modality: entry.modality === undefined || entry.modality === null ? undefined : MODALITIES.has(entry.modality) ? entry.modality : (dropped.push('modality'), undefined) };
    if (entry.diff !== undefined && entry.diff !== null && !isObject(entry.diff)) dropped.push('diff');
    if (entry.evidence !== undefined && entry.evidence !== null && !isObject(entry.evidence)) dropped.push('evidence');
    if (entry.reference !== undefined && entry.reference !== null && !isObject(entry.reference)) dropped.push('reference');
    signals.push(Object.fromEntries(Object.entries({ ...signal, ...(dropped.length ? { dropped: [...new Set(dropped)] } : {}) }).filter(([, v]) => v !== undefined)));
  });
  return { signals, ignored };
}

const historyEntry = node => Object.fromEntries(Object.entries({ status: node.status, citation: node.citation ?? null,
  state: node.measured_state ?? node.state, at: node.updated_at,
  finding: node.findings?.length ? findingText(node.findings[0], 80) : undefined, findings: node.findings?.length > 1 ? node.findings.length : undefined })
  .filter(([, v]) => v !== undefined));
export const findingText = (f, max = 60) => elide(`${f.where ? `${f.where}: ` : ''}${f.what}`, max);
const withHistory = (node, prior) => ({ ...node, history: [...(prior?.history ?? []), historyEntry(node)].slice(-GOAL_LIMITS.history) });
const measurementOf = goal => Object.fromEntries(Object.entries({ status: goal.status, citation: goal.citation, measure: goal.measure,
  measured_state: goal.measured_state, at: goal.measured_at }).filter(([, v]) => v !== undefined && v !== null));
const clearTransient = ({ waiver, stale_reason, ...rest }) => rest;

/**
 * The next node for key K after one tool signal. `media` holds the stored copies of the signal's media files
 * ({reference:[], evidence:[]}, each item {path, ref, sha256, size, handle?} or {path, available:false, reason}).
 */
export function nextGoal(prior, signal, { citation, tool, at, media = {} }) {
  const base = clearTransient(prior ?? { key: signal.key, created_at: at, history: [] });
  const node = { ...base, key: signal.key, source: prior?.source === 'reference' ? 'reference' : prior?.source === 'note' || prior?.source === 'note+tool' ? 'note+tool' : 'tool',
    tool, title: signal.title ?? prior?.title ?? defaultTitle(signal.key),
    title_source: signal.title ? 'tool' : prior?.title_source ?? 'key', state: signal.state, updated_at: at };
  if (signal.subject !== undefined) node.subject = signal.subject;
  if (signal.reference_media?.length || signal.reference_label) {
    const kept = media.reference?.length ? media.reference : prior?.reference?.media ?? [];
    node.reference = { ...(signal.reference_label ?? prior?.reference?.label ? { label: signal.reference_label ?? prior.reference.label } : {}), media: kept, set_by: citation };
  }
  if (signal.modality !== undefined) node.modality = signal.modality;
  if (signal.pass === true || signal.pass === false) {
    // A goal registered with a threshold (trace_reference) holds the tool to it: a pass the tool granted under a looser
    // threshold of its own is a FAIL of the registered goal. The measured value is still the tool's.
    const target = prior?.target, m = signal.measure;
    const unmet = signal.pass && Number.isFinite(target?.threshold) && Number.isFinite(m?.value) && (!target.metric || target.metric.toLowerCase() === m.metric.toLowerCase())
      && !meets(m.value, target.threshold, target.comparator ?? '>=');
    Object.assign(node, { status: signal.pass && !unmet ? 'PASS' : 'FAIL', citation, measured_at: at, summary: signal.summary ?? null,
      measure: signal.measure ?? null, evidence: media.evidence ?? [], findings: signal.findings ?? [], diff: media.diff ?? [] });
    if (unmet) node.target_unmet = `tool reported pass, but ${m.metric} ${number(m.value)} does not meet the registered ${target.comparator ?? '>='}${number(target.threshold)}`;
    else delete node.target_unmet;
    if (signal.state !== undefined) node.measured_state = signal.state; else delete node.measured_state;
    delete node.last_measurement;
  } else if (signal.declares) {
    if (prior && ['PASS', 'FAIL'].includes(prior.status)) node.last_measurement = measurementOf(prior);
    Object.assign(node, { status: 'UNMEASURED', citation, declared_by: citation, summary: signal.summary ?? prior?.summary ?? null, measure: null });
    delete node.measured_state; delete node.evidence; delete node.findings; delete node.diff; delete node.target_unmet;
  } else if (prior && ['PASS', 'FAIL'].includes(prior.status) && signal.state !== undefined && signal.state === prior.measured_state) {
    // Could not measure again, but the work is still the state the last measurement was about: that result stands.
    node.status = prior.status; node.last_attempt = { citation, at, summary: signal.summary ?? null };
  } else if (prior && ['PASS', 'FAIL', 'STALE'].includes(prior.status)) {
    if (prior.status !== 'STALE') node.last_measurement = measurementOf(prior);
    Object.assign(node, { status: 'STALE', citation, summary: signal.summary ?? null,
      stale_reason: `${tool} could not measure${signal.state !== undefined ? ` at ${signal.state}` : ''}; the last measurement no longer stands` });
  } else Object.assign(node, { status: 'UNMEASURED', citation, summary: signal.summary ?? prior?.summary ?? null });
  if (node.state === undefined) delete node.state;
  return withHistory(node, prior);
}

/** A sibling whose measurement was about another state of the same work. */
export function staleSibling(goal, signal, { citation, tool, at }) {
  if (goal.key === signal.key || signal.state === undefined || !['PASS', 'FAIL'].includes(goal.status)) return null;
  if (goal.measured_state === undefined || goal.measured_state === signal.state || goalScope(goal.key) !== goalScope(signal.key) || !goalScope(goal.key)) return null;
  const node = { ...clearTransient(goal), last_measurement: measurementOf(goal), status: 'STALE', citation, updated_at: at,
    stale_reason: `${tool} reported ${signal.state} (${citation}); last measured at ${goal.measured_state}` };
  return withHistory(node, goal);
}

/** A goal a note adds: text only, UNMEASURED, optionally bound to the check key a tool will report under. */
export function noteGoal(prior, { title, key }, { at, citation }) {
  if (prior) return { ...prior, ...(prior.title_source === 'tool' ? {} : { title: one(title, GOAL_LIMITS.titleChars), title_source: 'note' }),
    source: prior.source === 'tool' ? 'note+tool' : prior.source, updated_at: at };
  return withHistory({ key, title: one(title, GOAL_LIMITS.titleChars), title_source: 'note', source: 'note', status: 'UNMEASURED',
    citation: null, ...(citation ? { declared_by_note: citation } : {}), check_bound: !key.startsWith('note:'), summary: null,
    created_at: at, updated_at: at }, null);
}

const number = v => Number.isInteger(v) ? String(v) : String(Number(v.toPrecision(4)));
const meets = (value, threshold, comparator) => ({ '>=': value >= threshold, '>': value > threshold, '<=': value <= threshold,
  '<': value < threshold, '==': value === threshold, '!=': value !== threshold })[comparator] ?? false;
export function measureText(m, status) {
  if (!m) return '';
  const value = `${m.metric} ${number(m.value)}`;
  if (m.threshold === undefined) return value;
  const comparator = m.comparator ?? '>=';
  return `${value}${status === 'FAIL' ? NEGATED[comparator] : comparator}${number(m.threshold)}`;
}
const ORDER = { FAIL: 0, STALE: 1, UNMEASURED: 2, PASS: 3 };
export const sortGoals = goals => [...goals].sort((a, b) => ORDER[a.status] - ORDER[b.status] || (a.seq ?? 0) - (b.seq ?? 0));

function names(goals) {
  const counts = new Map();
  for (const g of goals) counts.set(g.title, (counts.get(g.title) ?? 0) + 1);
  return new Map(goals.map(g => [g.key, counts.get(g.title) > 1 ? elide(g.key, 48) : elide(g.title ?? defaultTitle(g.key), 40)]));
}

function reciteOne(g, name, findings = GOAL_LIMITS.recitedFindings) {
  const cite = g.citation ? ` (${g.citation})` : '';
  const waived = g.waiver ? ' waived' : '';
  if (g.status === 'PASS') return `${name} PASS${cite}`;
  if (g.status === 'FAIL') { const m = measureText(g.measure, 'FAIL') || one(g.summary, 60);
    const top = (g.findings ?? []).slice(0, findings).map(f => findingText(f));
    return `${name} FAIL${m ? ` ${m}` : ''}${cite}${waived}${top.length ? ` [${top.join('; ')}${g.findings.length > top.length ? `; +${g.findings.length - top.length}` : ''}]` : ''}`; }
  if (g.status === 'STALE') { const was = g.last_measurement;
    return `${name} STALE${was ? ` (was ${was.status}${was.citation ? ` ${was.citation}` : ''}${was.measured_state ? ` @${elide(was.measured_state, 24)}` : ''})` : cite}${waived}`; }
  if (g.source === 'reference') return `${name} UNMEASURED (measure with key ${g.key})${waived}`;
  return `${name} UNMEASURED${g.source === 'note' ? g.check_bound ? ' (note; awaiting check)' : ' (note; no check)' : cite}${waived}`;
}

/** The compact line recited every request: open goals first (FAIL, STALE, UNMEASURED), then passes, bounded. */
export function reciteGoals(goals, { asOf, limitBytes = GOAL_LIMITS.reciteBytes, open: openLimit = GOAL_LIMITS.reciteOpen } = {}) {
  if (!goals.length) return null;
  const sorted = sortGoals(goals), label = names(sorted);
  const opened = sorted.filter(isOpen), passed = sorted.filter(g => g.status === 'PASS');
  const head = opened.length ? `open ${opened.length}/${sorted.length}${asOf ? ` as of ${asOf}` : ''}: ` : `all ${sorted.length} PASS: `;
  let findings = GOAL_LIMITS.recitedFindings;
  const build = (shownOpen, passForm) => {
    const parts = shownOpen.map(g => reciteOne(g, label.get(g.key), findings));
    if (opened.length > shownOpen.length) parts.push(`+${opened.length - shownOpen.length} open (trace_status)`);
    if (passed.length) parts.push(...(passForm === 'each' ? passed.map(g => reciteOne(g, label.get(g.key))) : [`${passed.length} PASS (trace_status)`]));
    return head + parts.join(' · ');
  };
  let shown = opened.slice(0, openLimit), line = build(shown, 'each');
  // Over the bound, findings shrink first (2, then 1, then none), then passes become a count, then open goals a count.
  while (Buffer.byteLength(line) > limitBytes && findings > 0) { findings--; line = build(shown, 'each'); }
  if (Buffer.byteLength(line) > limitBytes) { findings = GOAL_LIMITS.recitedFindings; line = build(shown, 'count'); }
  while (Buffer.byteLength(line) > limitBytes && findings > 0) { findings--; line = build(shown, 'count'); }
  while (Buffer.byteLength(line) > limitBytes && shown.length > 1) { shown = shown.slice(0, -1); line = build(shown, 'count'); }
  return Buffer.byteLength(line) > limitBytes ? `${line.slice(0, limitBytes - 40)}… (trace_status)` : line;
}

/** Media handles of open goals' references, for the frame: reachable by handle, at most `limit`. */
export function referenceHandles(goals, limit = GOAL_LIMITS.references) {
  const out = {}, label = names(sortGoals(goals));
  let n = 0;
  for (const g of sortGoals(goals).filter(isOpen)) {
    const media = (g.reference?.media ?? []).filter(x => x.available !== false && (x.handle || x.ref));
    if (!media.length) continue;
    if (n >= limit) break;
    const handles = media.slice(0, Math.max(1, limit - n)).map(x => x.handle ?? `evidence:${x.ref.slice(9, 21)}`);
    n += handles.length;
    out[label.get(g.key)] = `${handles.join(' ')}${g.reference.label ? ` — ${elide(g.reference.label, 60)}` : ''}`;
  }
  return Object.keys(out).length ? out : undefined;
}

export const mediaHandleOf = x => x.handle ?? (x.ref ? `evidence:${x.ref.slice(9, 21)}` : x.reason ?? 'unavailable');
/** A goal as the status/read path shows it: every status with the result that set it. */
export function goalView(g, { history = false } = {}) {
  return Object.fromEntries(Object.entries({ key: g.key, title: g.title, status: g.status, source: g.source, tool: g.tool,
    summary: g.summary ?? undefined, measure: g.measure ?? undefined, measure_text: measureText(g.measure, g.status) || undefined,
    citation: g.citation ?? undefined, state: g.state, measured_state: g.measured_state, stale_reason: g.stale_reason,
    last_measurement: g.last_measurement, subject: g.subject,
    reference: g.reference ? { label: g.reference.label, set_by: g.reference.set_by,
      media: (g.reference.media ?? []).map(x => Object.fromEntries(Object.entries({ handle: x.handle, ref: x.ref ? `evidence:${x.ref.slice(9, 21)}` : undefined,
        path: x.path, available: x.available === false ? false : undefined, reason: x.reason }).filter(([, v]) => v !== undefined))) } : undefined,
    evidence: g.evidence?.length ? g.evidence.map(mediaHandleOf) : undefined,
    findings: g.findings?.length ? g.findings : undefined, diff: g.diff?.length ? g.diff.map(mediaHandleOf) : undefined,
    modality: g.modality, target: g.target, target_unmet: g.target_unmet, aliases: g.aliases,
    waiver: g.waiver, measured_at: g.measured_at, updated_at: g.updated_at, created_at: g.created_at,
    ...(history ? { history: g.history } : {}) }).filter(([, v]) => v !== undefined && v !== null));
}

/**
 * The completion gate. Every open goal (FAIL, UNMEASURED, STALE) needs a waiver {key, reason} in this call.
 * Returns what is unwaived, which waivers apply, and waivers that name no goal or a goal that is not open.
 */
export function gateGoals(goals, waivers = []) {
  const byKey = new Map(goals.map(g => [g.key, g])), given = new Map();
  const invalid = [];
  for (const w of Array.isArray(waivers) ? waivers : []) {
    if (!isObject(w) || !validGoalKey(w.key) || typeof w.reason !== 'string' || !w.reason.trim()) { invalid.push('waivers need {key, reason} with a non-empty reason'); continue; }
    if (!byKey.has(w.key)) { invalid.push(`no goal has key ${elide(w.key, 80)}`); continue; }
    given.set(w.key, one(w.reason, GOAL_LIMITS.waiverChars));
  }
  const open = sortGoals(goals).filter(isOpen);
  return { open, invalid, unwaived: open.filter(g => !given.has(g.key)),
    waived: open.filter(g => given.has(g.key)).map(g => ({ key: g.key, reason: given.get(g.key), status: g.status, citation: g.citation ?? null })),
    unused: [...given.keys()].filter(key => !isOpen(byKey.get(key))) };
}

// Wording that says the work is finished. Only a reply that ended its turn (no tool call after it) is checked.
const DONE = /\b(?:done|complete[ds]?|finished|accomplished|all set|matches|match(?:es)? the|consistent with|meets? (?:the|all)|succeeded)\b|完成|已完成|做好了|一致|符合|吻合/i;
/** The reply that ended the previous turn, when it says the work is done: the assistant message right before the
 * latest user message, with text and no tool call. */
export function declaredDone(messages) {
  const list = Array.isArray(messages) ? messages : [];
  const role = m => m?.role ?? m?.info?.role;
  const user = list.findLastIndex(m => role(m) === 'user');
  const reply = user > 0 ? list[user - 1] : null;
  if (role(reply) !== 'assistant') return null;
  const parts = Array.isArray(reply.content) ? reply.content : Array.isArray(reply.parts) ? reply.parts : typeof reply.content === 'string' ? [{ type: 'text', text: reply.content }] : [];
  if (parts.some(p => ['tool-call', 'tool'].includes(p?.type))) return null;
  const text = parts.filter(p => p?.type === 'text' && typeof p.text === 'string').map(p => p.text).join('\n').trim();
  if (!text || !DONE.test(text)) return null;
  return { message_id: typeof reply.id === 'string' ? reply.id : reply.info?.id ?? null, text };
}

/** "Work declared done while goals are open": the reply's completion is a CLAIMED record (claims.js), never verified. */
export function declaredDoneFlag({ message_id, text }, open, at) {
  const claim = claimFromProse({ subject: 'work declared done', text: one(text, 200) });
  const label = names(open);
  return { message_id, at, claim_status: claim.status, excerpt: claim.evidence.text,
    open: open.slice(0, 8).map(g => `${label.get(g.key)} ${g.status}`),
    meaning: `A reply said the work is done while ${open.length} goal(s) were open; that completion is ${claim.status}, not verified.` };
}

/** One measurement as kept in the goal's measurement history (findings, diff and evidence media in full). */
export function measurementRecord(signal, node, { citation, tool, at, media = {} }) {
  return Object.fromEntries(Object.entries({ key: node.key, citation, tool, at, pass: signal.pass, status: node.status,
    declares: signal.declares || undefined, summary: signal.summary, measure: signal.measure, state: signal.state, modality: signal.modality,
    findings: signal.findings, diff: media.diff?.length ? media.diff : undefined, evidence: media.evidence?.length ? media.evidence : undefined,
    target_unmet: node.target_unmet }).filter(([, v]) => v !== undefined && v !== null));
}
export const measurementView = m => ({ ...m, ...(m.diff ? { diff: m.diff.map(mediaHandleOf) } : {}), ...(m.evidence ? { evidence: m.evidence.map(mediaHandleOf) } : {}) });
