import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {fileURLToPath} from 'node:url';
import {createHash} from 'node:crypto';
import {newTimeline, id, VisualError, checkAbort, assertOwner} from '../../core/contracts.js';
import {runProcess} from '../../core/process.js';

const WORKER = fileURLToPath(new URL('../../../worker/desktop/capture.py', import.meta.url));
const MANIFEST = new URL('./dependencies.json', import.meta.url);
const ACTIONS = new Set(['wait', 'set_text', 'insert_text', 'set_value', 'activate', 'scroll', 'focus_target']);
const ACTION_KEYS = new Set(['action', 'name', 'role', 'text', 'value', 'semantic_action', 'direction', 'amount', 'expected', 'postcondition', 'label', 'observe_ms', 'duration_ms']);
const running = new Map();
const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
function bounded(value, fallback, min, max, field) {
  const n = value ?? fallback;
  if (!Number.isInteger(n) || n < min || n > max) throw new VisualError('INVALID_INPUT', `${field} must be an integer in ${min}..${max}`);
  return n;
}
function string(value, field, max = 300) {
  if (typeof value !== 'string' || !value.length || value.length > max) throw new VisualError('INVALID_INPUT', `${field} must be nonempty bounded text`);
}
export function desktopLifecycle() { return {captures: running.size, workers: [...running.values()].filter(Boolean)}; }

export function validateDesktopSpec(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new VisualError('INVALID_INPUT', 'Desktop specification must be an object');
  const window = input.source?.window ?? input.window;
  if (!window || typeof window !== 'object' || Array.isArray(window)) throw new VisualError('WINDOW_SELECTOR_REQUIRED', 'Desktop requires an explicit exact window selector');
  for (const key of Object.keys(window)) if (!['title', 'app', 'pid', 'start_ticks'].includes(key)) throw new VisualError('INVALID_INPUT', `Unsupported window selector: ${key}`);
  string(window.title, 'window.title');
  if (window.app != null) string(window.app, 'window.app');
  if (window.pid != null) bounded(window.pid, null, 1, 2147483647, 'window.pid');
  if (window.start_ticks != null && !/^\d{1,24}$/.test(String(window.start_ticks))) throw new VisualError('INVALID_INPUT', 'window.start_ticks must be a process start tick value');
  const scenario = input.scenario ?? [];
  if (!Array.isArray(scenario) || scenario.length > 30) throw new VisualError('INVALID_INPUT', 'Desktop accepts at most 30 native semantic steps');
  for (const step of scenario) {
    if (!step || !ACTIONS.has(step.action)) throw new VisualError('INVALID_ACTION', 'Desktop scenarios require native semantic actions or bounded observation waits; raw input and stale visual proposals are not replayable');
    for (const key of Object.keys(step)) if (!ACTION_KEYS.has(key)) throw new VisualError('INVALID_INPUT', `Unsupported desktop step field: ${key}`);
    if (step.action === 'wait') bounded(step.duration_ms, null, 1, 15000, 'wait.duration_ms');
    else {
      if (!window.pid || window.start_ticks == null) throw new VisualError('WINDOW_IDENTITY_REQUIRED', 'Desktop mutations require explicit PID and start_ticks alongside the exact title');
      string(step.name, 'step.name');
      if (step.role != null) string(step.role, 'step.role', 80);
      if (['set_text', 'insert_text'].includes(step.action)) {
        if (typeof step.text !== 'string' || step.text.length > 4096) throw new VisualError('INVALID_INPUT', 'Native semantic text must be at most 4096 characters');
      } else if (!['set_value'].includes(step.action) && !step.expected && !step.postcondition) throw new VisualError('VERIFICATION_REQUIRED', 'Non-setter desktop actions require a native expected value or postcondition');
      if (JSON.stringify(step).length > 12000) throw new VisualError('INVALID_INPUT', 'Desktop step exceeds input budget');
    }
    if (step.observe_ms != null) bounded(step.observe_ms, null, 0, 15000, 'observe_ms');
    if (step.label != null) string(step.label, 'label', 100);
  }
  if (input.visual_goal != null) string(input.visual_goal, 'visual_goal', 8192);
  if (input.fallback_reason != null && !['no_semantics', 'opaque', 'incomplete', 'ambiguous'].includes(input.fallback_reason)) throw new VisualError('INVALID_INPUT', 'Invalid native grounding fallback reason');
  if (input.visual_target != null) { string(input.visual_target.name, 'visual_target.name'); if (input.visual_target.role != null) string(input.visual_target.role, 'visual_target.role', 80); }
  return {...input, source: {kind: 'desktop', window: {...window}}, scenario,
    timeout_ms: bounded(input.timeout_ms, 20000, 500, 60000, 'timeout_ms'),
    duration_ms: bounded(input.duration_ms, 0, 0, 50000, 'duration_ms'),
    max_frames: bounded(input.max_frames, 48, 2, 240, 'max_frames'),
    max_nodes: bounded(input.max_nodes, 150, 10, 400, 'max_nodes'),
    sample_interval_ms: bounded(input.sample_interval_ms, 250, 100, 5000, 'sample_interval_ms'),
    max_capture_bytes: bounded(input.max_capture_bytes, 64 * 1024 * 1024, 1024, 64 * 1024 * 1024, 'max_capture_bytes')};
}

export async function probeDesktopDependency() {
  const manifest = JSON.parse(await fs.readFile(MANIFEST, 'utf8'));
  let cli;
  try { cli = await fs.realpath(process.env.OVR_OCU_PATH ?? path.join(os.homedir(), '.local/bin/ocu')); }
  catch { throw new VisualError('DEPENDENCY_UNAVAILABLE', 'Existing pinned OCU executable is unavailable', 'recoverable'); }
  const root = path.dirname(cli);
  const sourceManifestBytes = await fs.readFile(path.join(root, 'integration-source.json'));
  if (sha256(sourceManifestBytes) !== manifest.integration_manifest_sha256) throw new VisualError('DEPENDENCY_VERSION', 'OCU native integration manifest differs from the qualified release', 'recoverable');
  const pinnedFiles = {...JSON.parse(sourceManifestBytes).files, ...manifest.files};
  for (const [filename, digest] of Object.entries(pinnedFiles)) {
    if (path.isAbsolute(filename) || filename.split('/').includes('..')) throw new VisualError('DEPENDENCY_VERSION', 'OCU native manifest contains an invalid path');
    let bytes; try { bytes = await fs.readFile(path.join(root, filename)); }
    catch { throw new VisualError('DEPENDENCY_UNAVAILABLE', `Pinned OCU file is missing: ${filename}`, 'recoverable'); }
    if (sha256(bytes) !== digest) throw new VisualError('DEPENDENCY_VERSION', `OCU dependency differs from qualified ${manifest.version}: ${filename}`, 'recoverable');
  }
  return {cli, version: manifest.version, files_verified: Object.keys(pinnedFiles).length, manifest_sha256: sha256(await fs.readFile(MANIFEST))};
}

function environment() {
  const env = {};
  for (const key of ['HOME', 'DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS', 'XDG_SESSION_TYPE', 'GTK_A11Y', 'NO_AT_BRIDGE']) {
    if (process.env[key] != null) env[key] = process.env[key];
  }
  if (!env.DISPLAY || !env.DBUS_SESSION_BUS_ADDRESS) throw new VisualError('DESKTOP_UNAVAILABLE', 'X11 display and authenticated session bus are required', 'recoverable');
  return env;
}

function bbox(node, shot) {
  const bounds = node.bounds;
  if (!bounds || !shot?.pixel_bounds) return null;
  const origin = shot.pixel_bounds;
  const b = {x: (bounds.x - origin.x) / shot.scale_x, y: (bounds.y - origin.y) / shot.scale_y,
    width: bounds.width / shot.scale_x, height: bounds.height / shot.scale_y};
  return Object.values(b).every(Number.isFinite) && b.width > 0 && b.height > 0 ? b : null;
}

async function ingest(receipt, directory, timeline, store) {
  timeline.actions = receipt.actions.map(action => ({id: id('ac'), ...action, ...(['running', 'uncertain'].includes(action.status) ? {status: 'failed', outcome: 'UNKNOWN', verification_status: 'incomplete'} : {})}));
  let previous = null;
  let stable = 0;
  let omittedEvents = 0, omittedSnapshots = 0, snapshotBytes = 0, eventBytes = 0;
  const event = (type, row, data, evidence) => {
    const record = {id: id('ev'), type, t_ms: row.t_ms, data, ...(evidence ? {evidence: [evidence]} : {})};
    const size = Buffer.byteLength(JSON.stringify(record));
    if (timeline.events.length >= 1000 || eventBytes + size > 512 * 1024) {omittedEvents++; return;}
    timeline.events.push(record); eventBytes += size;
  };
  for (const row of receipt.observations) {
    const observation = row.observation;
    const shot = observation.screenshot;
    const evidence = {id: id('ve'), timeline_id: timeline.id, t_ms: row.t_ms, method: 'native-ocu-observation', confidence: 1};
    let frame = null;
    if (row.image) {
      if (!/^frame-\d{3}\.png$/.test(row.image.file)) throw new VisualError('DESKTOP_RECEIPT_INVALID', 'Invalid native image filename');
      const image = await fs.readFile(path.join(directory, row.image.file));
      if (image.length !== row.image.bytes || sha256(image) !== row.image.sha256) throw new VisualError('DESKTOP_RECEIPT_INVALID', 'Native image content failed integrity verification');
      const artifact = await store.putArtifact(image, 'image/png');
      frame = {id: id('fr'), t_ms: row.t_ms, artifact, width: shot.image_width, height: shot.image_height,
        checkpoint: row.label, capture_mode: 'native-xcomposite', ...(row.action_index != null ? {action_id: timeline.actions[row.action_index].id} : {})};
      timeline.frames.push(frame);
      Object.assign(evidence, {frame_id: frame.id, artifact});
    }
    const tree = observation.tree ?? [];
    const elements = tree.map(node => ({id: id('ge'), bbox: bbox(node, shot), role: node.role ?? 'unknown', label: node.name ?? '', text: node.text ?? '',
      source: 'native-accessibility', confidence: 1, native_ref: {snapshot_id: observation.snapshot_id, ref: node.ref, valid_during_capture_only: true}, evidence_ref: evidence.id,
      ...(node.text_truncated ? {text_truncated: true} : {})}));
    // Persist native receipts as owner-scoped metadata. Session-local action tokens expire on controller exit.
    const snapshot = {id: id('sn'), t_ms: row.t_ms, checkpoint: row.label, evidence_ref: evidence.id,
      window: observation.window, windows: row.windows, process: row.process,
      focus: {active: observation.window?.active ?? observation.window?.platform?.active ?? null, changed_by_capture: false},
      cursor: {status: 'NOT_AVAILABLE', reason: 'Existing public MCP does not expose cursor position'},
      elements, accessibility: tree, truncated: Boolean(observation.truncated), screenshot: shot ?? null,
      grounding: observation.grounding_context ? {context: observation.grounding_context, actionability: 'expired-after-capture', method: 'native-fallback-context'} : null,
      visual_unavailable: observation.visual_unavailable ?? null};
    const bytes = Buffer.byteLength(JSON.stringify(snapshot));
    if (snapshotBytes + bytes <= 2 * 1024 * 1024) {timeline.snapshots.push(snapshot); snapshotBytes += bytes;} else omittedSnapshots++;
    timeline.evidence.push(evidence);
    if (observation.truncated) timeline.warnings.push({code: 'ACCESSIBILITY_TRUNCATED', t_ms: row.t_ms, message: 'Native tree is incomplete; no absent-element assertions are justified'});
    if (observation.grounding_context) event('visual_fallback_available', row, {reason: observation.grounding_context.fallback_reason, model_calls: 0}, evidence.id);
    if (previous) {
      const oldWindows = new Map(previous.windows.map(w => [w.window_id, w]));
      const newWindows = new Map(row.windows.map(w => [w.window_id, w]));
      for (const [wid, win] of newWindows) if (!oldWindows.has(wid)) event(/dialog|alert/.test(win.role ?? '') ? 'dialog_appeared' : 'window_opened', row, {window: win}, evidence.id);
      for (const [wid, win] of oldWindows) if (!newWindows.has(wid)) event('window_closed', row, {window: win}, evidence.id);
      const old = previous.observation;
      if (JSON.stringify(old.window) !== JSON.stringify(observation.window)) event('window_changed', row, {window: observation.window}, evidence.id);
      const oldTexts = new Set((old.tree ?? []).map(n => `${n.role}:${n.name}:${n.text ?? ''}`));
      for (const node of tree) {
        if (oldTexts.has(`${node.role}:${node.name}:${node.text ?? ''}`)) continue;
        const text = `${node.name ?? ''} ${node.text ?? ''}`.slice(0, 1200);
        const type = /loading|载入|加载/i.test(text) ? 'loading_observed' : /error|failed|错误|失败/i.test(text) ? 'error_text_observed' : /notification|alert|toast|statusbar/.test(node.role ?? '') ? 'notification_observed' : 'accessibility_changed';
        event(type, row, {role: node.role, text, method: 'native-tree-delta', assessment: 'OBSERVED_TEXT', task_failure_proven: false}, evidence.id);
      }
      if (row.image && previous.image) {
        if (row.image.sha256 !== previous.image.sha256) { stable = 0; event('visual_change', row, {method: 'exact-png-hash', animation_proven: false}, evidence.id); }
        else if (++stable === 2) event('visual_settle_sampled', row, {identical_samples: 3, guarantee: 'sampled frames only'}, evidence.id);
      }
    }
    previous = row;
  }
  timeline.warnings.push(...receipt.warnings);
  if (omittedEvents) timeline.warnings.push({code: 'EVENT_LIMIT', omitted: omittedEvents});
  if (omittedSnapshots) timeline.warnings.push({code: 'SNAPSHOT_METADATA_LIMIT', omitted: omittedSnapshots});
  if (receipt.omitted_frames) timeline.warnings.push({code: 'FRAME_LIMIT', omitted: receipt.omitted_frames, message: 'Requested observation samples exceeded the frame budget'});
  if (receipt.omitted_nodes) timeline.warnings.push({code: 'NODE_LIMIT', omitted: receipt.omitted_nodes});
  timeline.metrics = {...timeline.metrics, controller: receipt.controller, target_process: receipt.target_process,
    native_capabilities: receipt.doctor?.capabilities ?? {}, duration_ms: receipt.duration_ms ?? timeline.frames.at(-1)?.t_ms ?? 0,
    capture_bytes: receipt.capture_bytes ?? timeline.frames.reduce((sum, frame) => sum + frame.artifact.bytes, 0), resource_usage: receipt.resource_usage ?? {status: 'NOT_AVAILABLE_AFTER_HARD_CANCELLATION'},
    frames_captured: timeline.frames.length, native_observations: receipt.observations.length,
    model_calls: 0, replay_allowed: false, sampling: {mode: 'bounded-native-observations', interval_ms: timeline.source.sample_interval_ms},
    limitations: ['Sub-sample-duration UI transitions can be missed', 'Visual changes do not establish animation or task failure', 'Native refs expire when this owned OCU capture exits', 'Cursor unavailable in the existing public MCP']};
}

export async function captureDesktop(input, {store, owner, signal, progress = () => {}, desktopProxy, desktopProxyBinding, onOwnedSpawn} = {}) {
  const spec = validateDesktopSpec(input); assertOwner(owner); checkAbort(signal);
  if (typeof store?.putArtifact !== 'function') throw new VisualError('STORE_REQUIRED', 'An artifact store is required');
  if (desktopProxy) return (await import('./remote.js')).captureRemoteDesktop(spec, {store, owner, signal, progress, desktopProxy, desktopProxyBinding});
  const dependency = await probeDesktopDependency();
  const env = environment();
  const timeline = newTimeline({...spec.source, sample_interval_ms: spec.sample_interval_ms}, owner);
  timeline.metrics.dependency = dependency;
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'ovr-desktop-'));
  running.set(timeline.id, null);
  let error = null;
  let receipt = null;
  try {
    try { await progress('Capturing the exact desktop window through existing native OCU'); } catch { /* Progress is not a capture dependency. */ }
    await runProcess('/usr/bin/python3', ['-B', WORKER], {signal, timeoutMs: spec.timeout_ms + 3500, maxOutput: 65536, env,
      input: JSON.stringify({spec, directory, ...dependency}), onSpawn: pid => { running.set(timeline.id, pid); onOwnedSpawn?.(pid); }});
  } catch (failure) { error = failure; }
  try {
    try { receipt = JSON.parse(await fs.readFile(path.join(directory, 'receipt.json'), 'utf8')); }
    catch (failure) { if (!error) error = new VisualError('DESKTOP_RECEIPT_MISSING', 'Native capture produced no durable receipt', 'recoverable'); }
    if (receipt) {
      await ingest(receipt, directory, timeline, store);
      if (receipt.error && !error) error = new VisualError(receipt.error.code, receipt.error.message, 'recoverable');
      if (receipt.status !== 'completed' && !error) error = new VisualError('DESKTOP_INCOMPLETE', 'Native capture did not complete', 'recoverable');
    }
  } catch (failure) { error ??= failure; }
  finally { await fs.rm(directory, {recursive: true, force: true}); running.delete(timeline.id); }
  timeline.end_time = new Date().toISOString();
  if (error) {
    if (!(error instanceof VisualError)) error = new VisualError('DESKTOP_CAPTURE_FAILED', error.message, 'recoverable');
    timeline.metrics.capture_status = 'PARTIAL'; timeline.metrics.failure = error.toJSON(); timeline.metrics.replay_allowed = false;
    error.partial_timeline = timeline;
    throw error;
  }
  timeline.metrics.capture_status = 'COMPLETED';
  return timeline;
}
