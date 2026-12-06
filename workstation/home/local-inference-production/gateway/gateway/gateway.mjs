import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { randomUUID, createHash } from 'node:crypto';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import { StringDecoder } from 'node:string_decoder';
import { prepareMedia } from './images.mjs';

const exec = promisify(execFile);
export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const HOP = new Set(['connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
  'te', 'trailer', 'transfer-encoding', 'upgrade']);
export class GatewayError extends Error {
  constructor(code, status = 503, detail = '') { super(detail ? `${code}: ${detail}` : code); this.code = code; this.status = status; this.detail = detail; }
}
const POLICY_REASONS = new Set(['gaming_mode_active', 'systemd_condition_blocked']);
function policyPause(reason) {
  if (!POLICY_REASONS.has(reason)) throw new Error('invalid_policy_reason');
  const error = new GatewayError('model_temporarily_unavailable', 503, reason);
  error.policyPause = true; error.retryAfter = 5;
  return error;
}
function isPolicyPause(error) {
  return error instanceof GatewayError && error.code === 'model_temporarily_unavailable'
    && error.policyPause === true && POLICY_REASONS.has(error.detail);
}
export function atomicJSON(filename, value) {
  const temporary = `${filename}.${randomUUID()}.tmp`;
  const fd = fs.openSync(temporary, 'wx', 0o600);
  try { fs.writeFileSync(fd, JSON.stringify(value, null, 2) + '\n'); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  fs.renameSync(temporary, filename);
  const dir = fs.openSync(path.dirname(filename), 'r');
  try { fs.fsyncSync(dir); } finally { fs.closeSync(dir); }
}
function readJSON(filename) {
  try { return JSON.parse(fs.readFileSync(filename, 'utf8')); } catch { return null; }
}
export function verifyBless(bless, live) {
  if (!bless || typeof bless !== 'object') return 'bless_unreadable';
  for (const key of ['manifest_sha', 'image_id', 'driver', 'gpus']) {
    const a = key === 'gpus' ? [...(bless[key] ?? [])].sort() : bless[key] ?? null;
    const b = key === 'gpus' ? [...(live[key] ?? [])].sort() : live[key] ?? null;
    if (JSON.stringify(a) !== JSON.stringify(b)) return `bless_mismatch:${key}`;
  }
  return null;
}
export function treeStats(dir, fileCap = 1000000) {
  let files = 0, bytes = 0, truncated = false;
  const walk = d => {
    for (const entry of fs.readdirSync(d, { withFileTypes: true })) {
      const full = path.join(d, entry.name);
      if (entry.isDirectory()) { walk(full); }
      else if (entry.isFile()) {
        if (++files > fileCap) { truncated = true; return; }
        try { bytes += fs.statSync(full).size; } catch { /* Racy listings stay approximate. */ }
      }
      if (truncated) return;
    }
  };
  try { walk(dir); } catch { return null; }
  return { files, bytes, truncated };
}
export function newestDirAfter(runsDir, startedAt) {
  let best = null;
  try {
    for (const entry of fs.readdirSync(runsDir)) {
      const full = path.join(runsDir, entry);
      let st;
      try { st = fs.statSync(full); } catch { continue; }
      if (!st.isDirectory() || st.mtimeMs <= startedAt - 2000) continue;
      try { fs.accessSync(path.join(full, 'intent.json')); } catch { continue; }
      if (!best || st.mtimeMs > best.mtimeMs) best = { dir: full, mtimeMs: st.mtimeMs };
    }
  } catch { return null; }
  return best?.dir ?? null;
}
export function logger(root = ROOT) {
  const filename = path.join(root, 'logs/gateway.log');
  return (event, fields = {}) => {
    try {
      if (fs.existsSync(filename) && fs.statSync(filename).size > 10 * 1024 * 1024) {
        for (let i = 2; i >= 1; i--) if (fs.existsSync(`${filename}.${i}`))
          fs.renameSync(`${filename}.${i}`, `${filename}.${i + 1}`);
        fs.renameSync(filename, `${filename}.1`);
      }
      fs.appendFileSync(filename, JSON.stringify({ timestamp: new Date().toISOString(), event, ...fields }) + '\n', { mode: 0o600 });
    } catch { process.stderr.write('gateway_log_write_failed\n'); }
  };
}
export function cleanHeaders(source) {
  const excluded = new Set([...HOP, ...String(source.connection ?? '').toLowerCase().split(',').map(x => x.trim())]);
  return Object.fromEntries(Object.entries(source).filter(([k]) => !excluded.has(k.toLowerCase())));
}

export function resolveModel(config, requested) {
  if (typeof requested !== 'string') return null;
  if (Object.hasOwn(config.models, requested)) return requested;
  const aliases = config.aliases ?? {};
  if (Object.hasOwn(aliases, requested)) {
    const canonical = aliases[requested];
    return typeof canonical === 'string' && Object.hasOwn(config.models, canonical) ? canonical : null;
  }
  return Object.keys(config.models).find(key => config.models[key].alias === requested) ?? null;
}

export function validateConfig(config) {
  if (!config || config.host !== '127.0.0.1' || !config.models ||
      !Object.hasOwn(config.models, config.defaultModel)) throw new Error('invalid_config');
  if (config.singleBackend && Object.values(config.models).filter(m => m.enabled !== false).length !== 1)
    throw new Error('single_backend_required');
  for (const [alias, canonical] of Object.entries(config.aliases ?? {})) {
    if (Object.hasOwn(config.models, alias) || typeof canonical !== 'string' ||
        !Object.hasOwn(config.models, canonical)) throw new Error('invalid_model_alias');
    if (Object.entries(config.models).some(([key, model]) => model.alias === alias && key !== canonical))
      throw new Error('ambiguous_model_alias');
  }
}

// Locate only the top-level model value. Keep every other byte, including image
// data, tool definitions, nested model keys and number spellings, unchanged.
export function parseBody(raw, config) {
  const text = raw.toString('utf8');
  let value;
  try { value = JSON.parse(text); } catch { throw new GatewayError('invalid_json', 400); }
  if (!value || Array.isArray(value) || typeof value !== 'object' || typeof value.model !== 'string')
    throw new GatewayError('model_required', 400);
  let i = 1, spans = [];
  const white = () => { while (/\s/.test(text[i] ?? '') && i < text.length) i++; };
  const stringEnd = start => {
    let j = start + 1;
    while (j < text.length) { if (text[j] === '\\') j += 2; else if (text[j++] === '"') return j; }
    throw new GatewayError('invalid_json', 400);
  };
  i = text.indexOf('{') + 1;
  while (i < text.length) {
    white(); if (text[i] === '}') break;
    const endKey = stringEnd(i), key = JSON.parse(text.slice(i, endKey)); i = endKey;
    white(); i++; white(); const start = i;
    let depth = 0;
    for (; i < text.length; i++) {
      const c = text[i];
      if (c === '"') { i = stringEnd(i) - 1; continue; }
      if (c === '[' || c === '{') depth++;
      else if (c === ']' || c === '}') { if (depth === 0) break; depth--; }
      else if (c === ',' && depth === 0) break;
    }
    if (key === 'model') { let end = i; while (/\s/.test(text[end - 1])) end--; spans.push([start, end]); }
    if (text[i] === ',') i++; else break;
  }
  if (spans.length !== 1) throw new GatewayError('ambiguous_model', 400);
  const publicModel = resolveModel(config, value.model);
  if (!publicModel) throw new GatewayError('model_not_found', 404);
  const alias = config.models[publicModel].alias;
  const [start, end] = spans[0];
  return { publicModel, requestedModel: value.model, body: alias === value.model ? raw :
    Buffer.from(text.slice(0, start) + JSON.stringify(alias) + text.slice(end)) };
}
// P2-C request-level prefix-cache telemetry (campaign 2026-09-21).
// Operational only: log rows + optional /v1/cache-telemetry readback; NEVER
// injected into prompts, tool schemas or agent instructions. Counters are
// cumulative vLLM metrics; deltas over an observation window are APPROXIMATE
// when concurrent requests overlap — attribution is always labeled
// 'approximate' (never exact), per mission §17 concurrency honesty.
async function sampleCacheMetrics(m) {
  try {
    const text = await smallGet(m.metricsPort ?? m.port, '/metrics', false);
    const q = /vllm:prefix_cache_queries_total\{[^}]*\}\s+([0-9.e+]+)/.exec(text);
    const h = /vllm:prefix_cache_hits_total\{[^}]*\}\s+([0-9.e+]+)/.exec(text);
    return { q: q ? Number(q[1]) : null, h: h ? Number(h[1]) : null };
  } catch { return { q: null, h: null }; }
}
function cacheObservation(before, after) {
  if (!before || !after || before.q == null || after.q == null) return { cache_query_delta: null, cache_hit_delta: null, reuse_ratio: null };
  const qd = Math.max(0, after.q - before.q), hd = Math.max(0, after.h - before.h);
  return { cache_query_delta: qd, cache_hit_delta: hd, reuse_ratio: qd > 0 ? hd / qd : null,
    attribution: 'approximate', observation_window_cache_delta: true };
}
// Exact per-request prefix-cache attribution for OpenAI usage. vLLM here does not
// report prompt_tokens_details and serves one sequence at a time (max-num-seqs 1),
// so the delta of its cumulative cached-token counter belongs to one request only
// when the gateway dispatched no other request while it was in flight. Any other
// case forwards usage unchanged; an approximate value is never reported as usage.
export async function sampleCachedTokens(m) {
  try {
    const text = await smallGet(m.metricsPort ?? m.port, '/metrics', false);
    const match = /vllm:prompt_tokens_cached_total\{[^}]*\}\s+([0-9.e+]+)/.exec(text);
    return match ? Number(match[1]) : null;
  } catch { return null; }
}
/** The usage object of one SSE `data:` event, or undefined for any other event. */
export function sseUsage(event) {
  const line = event.split(/\r?\n/).find(row => row.startsWith('data: {'));
  if (!line || !line.includes('"usage"')) return;
  try {
    const usage = JSON.parse(line.slice(6)).usage;
    return usage && typeof usage.prompt_tokens === 'number' ? usage : undefined;
  } catch { return; }
}
/** Adds cached_tokens to that event's usage unless the backend already reported it. */
export function withCachedTokens(event, cached) {
  const rows = event.split(/(?<=\n)/), index = rows.findIndex(row => row.startsWith('data: {'));
  const body = JSON.parse(rows[index].slice(6).trimEnd()), usage = body.usage;
  if (!(Number.isInteger(cached) && cached >= 0 && cached <= usage.prompt_tokens) ||
    typeof usage.prompt_tokens_details?.cached_tokens === 'number') return event;
  usage.prompt_tokens_details = { ...(usage.prompt_tokens_details ?? {}), cached_tokens: cached };
  rows[index] = 'data: ' + JSON.stringify(body) + rows[index].slice(rows[index].trimEnd().length);
  return rows.join('');
}
async function smallGet(port, endpoint, json = true) {
  return new Promise((resolve, reject) => {
    const req = http.get({ host: '127.0.0.1', port, path: endpoint, agent: false,
      headers: { 'accept-encoding': 'identity' } }, res => {
      const parts = []; let size = 0;
      res.on('data', piece => { size += piece.length; if (size > 4 * 1024 * 1024) res.destroy(); else parts.push(piece); });
      res.on('error', reject);
      res.on('end', () => {
        if (res.statusCode !== 200) return reject(new GatewayError('backend_not_ready'));
        try { const body = Buffer.concat(parts).toString(); resolve(json ? JSON.parse(body) : body); }
        catch { reject(new GatewayError('backend_invalid_response')); }
      });
    });
    req.setTimeout(3000, () => req.destroy(new GatewayError('backend_probe_timeout')));
    req.on('error', reject);
  });
}
async function smallPost(port, endpoint, payload, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const data = typeof payload === 'string' ? payload : JSON.stringify(payload);
    const req = http.request({
      host: '127.0.0.1', port, path: endpoint, method: 'POST', agent: false,
      headers: {
        'content-type': 'application/json',
        'content-length': Buffer.byteLength(data),
        'accept-encoding': 'identity',
      }
    }, res => {
      const parts = [];
      res.on('data', piece => parts.push(piece));
      res.on('error', reject);
      res.on('end', () => {
        const body = Buffer.concat(parts).toString();
        if (res.statusCode < 200 || res.statusCode >= 300) {
          return reject(new GatewayError('inference_smoke_failed', 503, `HTTP ${res.statusCode}: ${body.slice(0, 200)}`));
        }
        resolve(body);
      });
    });
    req.setTimeout(timeoutMs, () => req.destroy(new GatewayError('inference_smoke_timeout')));
    req.on('error', reject);
    req.write(data);
    req.end();
  });
}
function pidIdentity(pid) {
  if (!pid || pid < 2) return null;
  try { const raw = fs.readFileSync(`/proc/${pid}/stat`, 'utf8'); return { pid, ticks: raw.slice(raw.lastIndexOf(')') + 2).split(' ')[19] }; }
  catch { return null; }
}
export class SystemHost {
  constructor(config, log, root = ROOT) { this.config = config; this.log = log; this.root = root; }
  async unit(service) {
    const { stdout } = await exec('/usr/bin/systemctl', ['--user', 'show', service, '-p', 'MainPID', '-p', 'ActiveState', '-p', 'SubState', '-p', 'LoadState', '-p', 'ConditionResult', '-p', 'ConditionTimestampMonotonic', '-p', 'Job'], { timeout: 10000 });
    return Object.fromEntries(stdout.trim().split('\n').map(line => { const k = line.indexOf('='); return [line.slice(0, k), line.slice(k + 1)]; }));
  }
  async loadedConditions(service) {
    // systemctl renders this structured property as "[unprintable]". Query
    // systemd's loaded unit, rather than trusting a possibly stale disk drop-in.
    try {
      const options = { timeout: 10000, maxBuffer: 65536 };
      const unit = JSON.parse((await exec('/usr/bin/busctl', ['--user', '--json=short', 'call',
        'org.freedesktop.systemd1', '/org/freedesktop/systemd1', 'org.freedesktop.systemd1.Manager', 'GetUnit', 's', service], options)).stdout);
      const object = unit.type === 'o' && unit.data?.length === 1 && unit.data[0];
      if (typeof object !== 'string' || !/^\/org\/freedesktop\/systemd1\/unit\/[A-Za-z0-9_]+$/.test(object)) throw new Error('invalid_unit_object');
      const value = JSON.parse((await exec('/usr/bin/busctl', ['--user', '--json=short', 'get-property',
        'org.freedesktop.systemd1', object, 'org.freedesktop.systemd1.Unit', 'Conditions'], options)).stdout);
      if (value.type !== 'a(sbbsi)' || !Array.isArray(value.data) || !value.data.every(row => Array.isArray(row)
        && row.length === 5 && typeof row[0] === 'string' && typeof row[1] === 'boolean'
        && typeof row[2] === 'boolean' && typeof row[3] === 'string' && Number.isInteger(row[4]))) throw new Error('invalid_conditions');
      return value.data;
    } catch {
      // Unknown observation must not authorize draining or releasing a backend.
      // Keep its ordinary failure/cooldown semantics, and never emit raw paths.
      throw new GatewayError('lifecycle_operation_failed', 503, 'systemd_condition_observation_unavailable');
    }
  }
  async policyPause(model) {
    const conditions = await this.loadedConditions(this.config.models[model].service);
    const runtime = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`;
    if (!path.isAbsolute(runtime)) throw new GatewayError('lifecycle_operation_failed', 503, 'systemd_condition_observation_unavailable');
    const marker = path.join(runtime, 'gpu-mode.gaming');
    // A mandatory (non-trigger) negative existence condition is false right
    // now if its exact marker exists. Other/stale conditions are not guessed.
    if (!conditions.some(([name, trigger, negate, parameter]) => name === 'ConditionPathExists'
      && trigger === false && negate === true && parameter === marker)) return null;
    try { fs.statSync(marker); }
    catch (error) {
      if (error.code === 'ENOENT' || error.code === 'ENOTDIR') return null;
      throw new GatewayError('lifecycle_operation_failed', 503, 'systemd_condition_observation_unavailable');
    }
    return policyPause('gaming_mode_active');
  }
  async startUnit(service) {
    await exec('/usr/bin/systemctl', ['--user', 'start', '--no-block', service], { timeout: 10000 });
  }
  live(unit) { return !['inactive', 'failed'].includes(unit.ActiveState); }
  async ready(model) {
    const m = this.config.models[model], unit = await this.unit(m.service);
    if (unit.ActiveState !== 'active' || Number(unit.MainPID) < 2) return null;
    try {
      await smallGet(m.port, '/health', false);
      const models = await smallGet(m.port, '/v1/models');
      if (!models.data?.some(entry => entry.id === m.alias)) throw new GatewayError('model_identity_mismatch');
      return { pid: Number(unit.MainPID), identity: m.alias };
    } catch (error) { if (error.code === 'model_identity_mismatch') throw error; return null; }
  }
  async busy(model) {
    if (!model) return false;
    const m = this.config.models[model];
    const unit = await this.unit(m.service);
    if (!this.live(unit)) return false;
    try {
      if (m.engine === 'llama.cpp') return (await smallGet(m.port, '/slots')).some(s => s.is_processing);
      if (m.engine === 'ninfer') return ((await smallGet(m.port, '/v1/load')).requests?.admitted ?? 1) > 0;
      const metrics = await smallGet(m.metricsPort ?? m.port, '/metrics', false);
      const rows = metrics.split('\n').filter(row => /^vllm:num_requests_(running|waiting)(\{|\s)/.test(row));
      if (rows.length === 0) throw new Error('missing_activity_metrics');
      return rows.some(row => Number(row.trim().split(/\s+/).at(-1)) > 0);
    } catch { return true; } // Unobservable live work is never treated as idle.
  }
  async gpu() {
    const { stdout } = await exec('/usr/bin/nvidia-smi', ['--query-gpu=index,uuid,memory.used,memory.total', '--format=csv,noheader,nounits'], { timeout: 15000 });
    const rows = stdout.trim().split('\n').map(row => { const [index, uuid, used, total] = row.split(',').map(x => x.trim());
      return { index: Number(index), uuid, used_mib: Number(used), total_mib: Number(total) }; });
    if (rows.length !== 2 || rows.some(r => !Number.isFinite(r.used_mib))) throw new GatewayError('gpu_observation_failed');
    const apps = await exec('/usr/bin/nvidia-smi', ['--query-compute-apps=pid,gpu_uuid', '--format=csv,noheader,nounits'], { timeout: 15000 });
    const pids = [...new Set(apps.stdout.trim().split('\n').map(row => Number(row.split(',')[0].trim())).filter(n => n > 1))];
    return { gpus: rows, compute_pids: pids };
  }
  async stop(model, requestID) {
    const m = this.config.models[model], before = await this.unit(m.service);
    const identity = pidIdentity(Number(before.MainPID));
    if (this.live(before)) {
      await exec('/usr/bin/systemctl', ['--user', 'stop', '--no-block', m.service], { timeout: 10000 });
      const deadline = Date.now() + this.config.stopTimeoutMs;
      while (this.live(await this.unit(m.service))) {
        if (Date.now() >= deadline) throw new GatewayError('old_model_stop_timeout');
        await delay(500);
      }
    }
    if (identity && pidIdentity(identity.pid)?.ticks === identity.ticks) throw new GatewayError('old_model_pid_still_alive');
    this.log('old_service_stopped', { request_id: requestID, model, service: m.service, old_pid: identity?.pid ?? 0 });
  }
  async hardwareGate() {
    try {
      const { stdout } = await exec('/usr/bin/python3', ['-B', '-I', '/home/frank/local-inference-production/scripts/hardware.py'], { timeout: 30000 });
      const until = Number(JSON.parse(stdout).restart_app_not_before_epoch ?? 0) * 1000;
      if (until > Date.now()) { await delay(Math.min(30000, until - Date.now())); await this.hardwareGate(); }
    }
    catch { throw new GatewayError('hardware_recovery_blocked'); }
  }
  async releaseGate(requestID) {
    await this.hardwareGate();
    const filename = path.join(this.root, 'state/gpu-baseline.json');
    const boot = fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim();
    const deadline = Date.now() + this.config.releaseTimeoutMs;
    while (true) {
      const units = await Promise.all(Object.values(this.config.models).filter(m => m.enabled !== false).map(m => this.unit(m.service)));
      if (units.some(u => this.live(u))) throw new GatewayError('other_model_still_running');
      const observed = await this.gpu(); let baseline = readJSON(filename);
      if (observed.compute_pids.length === 0) {
        if (!baseline || baseline.boot_id !== boot) {
          if (observed.gpus.every(g => g.used_mib < 1024)) {
            baseline = { boot_id: boot, gpus: observed.gpus, updated_at: new Date().toISOString() };
            atomicJSON(filename, baseline);
          }
        }
        if (baseline?.boot_id === boot && observed.gpus.every(g => {
          const prior = baseline.gpus.find(x => x.uuid === g.uuid);
          return prior && g.used_mib <= prior.used_mib + this.config.vramToleranceMiB;
        })) {
          await exec('/usr/bin/python3', ['-B', '-I', '/home/frank/local-inference-production/scripts/lease-free.py'], { timeout: 10000 });
          this.log('vram_released', { request_id: requestID, lease_free: true, ...observed }); return observed;
        }
      }
      if (Date.now() >= deadline) throw new GatewayError('vram_release_timeout');
      await delay(500);
    }
  }
  async blessFingerprint(seed) {
    const shaFile = file => createHash('sha256').update(fs.readFileSync(file)).digest('hex');
    const [manifest_sha, imageOut, gpuOut] = await Promise.all([
      (async () => shaFile(seed.manifestFile))(),
      exec('/usr/bin/docker', ['inspect', '--format', '{{.Id}}', seed.image], { timeout: 15000 }).then(r => r.stdout.trim(), () => null),
      exec('/usr/bin/nvidia-smi', ['--query-gpu=uuid,driver_version', '--format=csv,noheader,nounits'], { timeout: 15000 }).then(r => r.stdout.trim(), () => null),
    ]);
    if (!manifest_sha || !imageOut || !gpuOut) throw new GatewayError('fingerprint_unavailable');
    const rows = gpuOut.split('\n').map(line => line.split(',').map(x => x.trim())).filter(r => r.length === 2 && r[0]);
    if (rows.length === 0 || rows.some(r => !r[1])) throw new GatewayError('fingerprint_unavailable');
    return { manifest_sha, image_id: imageOut, driver: rows[0][1], gpus: rows.map(r => r[0]).sort() };
  }
  // Warm-cache seeding: a blessed prior boot's /cache (triton/autotune/cuda)
  // is copied into the fresh per-run cache dir before warmup reads it.
  // Provenance must match exactly or the boot proceeds cold. Never throws:
  // any failure degrades to today's cold behavior with a logged reason.
  async seedCache(model, requestID, startedAt) {
    const seed = this.config.models[model]?.cacheSeed;
    if (!seed?.blessedDir || !seed?.runsDir) return;
    const t0 = Date.now(), timeoutMs = seed.timeoutMs ?? 90000;
    const skip = reason => this.log('cache_seed_skipped', { request_id: requestID, model, reason, elapsed_ms: Date.now() - t0 });
    try {
      const bless = JSON.parse(fs.readFileSync(path.join(seed.blessedDir, 'bless.json'), 'utf8'));
      const mismatch = verifyBless(bless, await this.blessFingerprint(seed));
      if (mismatch) return skip(mismatch);
      const tree = path.join(seed.blessedDir, 'tree');
      const dirWaitMs = seed.dirWaitMs ?? 45000;
      let runDir = null;
      while (Date.now() - t0 < Math.min(dirWaitMs, timeoutMs)) {
        runDir = newestDirAfter(seed.runsDir, startedAt);
        if (runDir) break;
        await delay(500);
      }
      if (!runDir) return skip('run_dir_not_found');
      const cacheDir = path.join(runDir, 'cache');
      const fresh = treeStats(cacheDir, (seed.freshMaxFiles ?? 16) + 1);
      if (!fresh) return skip('cache_unreadable');
      if (fresh.files > (seed.freshMaxFiles ?? 16)) return skip('cache_not_fresh');
      const staging = `${cacheDir}.seed.${randomUUID()}`;
      let skippedSpecial = 0;
      // Runtime sockets/fifos/symlinks must never be seeded: cpSync throws
      // on sockets, and such files are meaningless across boots anyway.
      fs.cpSync(tree, staging, { recursive: true, preserveTimestamps: true, filter: from => {
        try {
          const st = fs.lstatSync(from);
          if (st.isDirectory() || st.isFile()) return true;
          skippedSpecial++;
          return false;
        } catch { skippedSpecial++; return false; }
      } });
      const stats = treeStats(staging) ?? { files: 0, bytes: 0 };
      try {
        for (const entry of fs.readdirSync(staging)) {
          if (!fs.existsSync(path.join(cacheDir, entry))) fs.renameSync(path.join(staging, entry), path.join(cacheDir, entry));
        }
        this.log('cache_seeded', { request_id: requestID, model, files: stats.files, bytes: stats.bytes, skipped_special: skippedSpecial, elapsed_ms: Date.now() - t0 });
      } finally { fs.rmSync(staging, { recursive: true, force: true }); }
    } catch (error) { skip(error?.code ?? error?.message ?? 'seed_failed'); }
  }
  async start(model, requestID) {
    for (const [other, m] of Object.entries(this.config.models)) if (other !== model && m.enabled !== false && this.live(await this.unit(m.service)))
      throw new GatewayError('other_model_still_running');
    const m = this.config.models[model];
    const paused = await this.policyPause(model);
    if (paused) throw paused;
    await this.hardwareGate();
    // Disabled inactive units may be garbage-collected between show and
    // reset-failed. Only failed units require resetting the start limit.
    if ((await this.unit(m.service)).ActiveState === 'failed')
      await exec('/usr/bin/systemctl', ['--user', 'reset-failed', m.service], { timeout: 10000 });
    const beforeStart = await this.unit(m.service);
    const previousConditionAt = BigInt(beforeStart.ConditionTimestampMonotonic || '0');
    const conditionStartAt = process.hrtime.bigint() / 1000n;
    const serviceStartAt = Date.now();
    await this.startUnit(m.service);
    this.log('new_service_start', { request_id: requestID, model, service: m.service });
    const deadline = Date.now() + this.config.startupTimeoutMs;
    const loopStarted = Date.now();
    // Warming backends may answer the port before the expected model id
    // appears; tolerate that only inside a bounded grace window so a truly
    // wrong backend still fails fast instead of burning the full deadline.
    const identityGraceMs = this.config.startupIdentityGraceMs ?? 120000;
    let identityPendingLogged = false, polls = 0, seeded = false;
    while (Date.now() < deadline) {
      const u = await this.unit(m.service);
      const conditionAt = BigInt(u.ConditionTimestampMonotonic || '0');
      if (u.LoadState === 'loaded' && u.ActiveState === 'inactive' && u.MainPID === '0' && u.ConditionResult === 'no'
        && conditionAt > previousConditionAt && conditionAt >= conditionStartAt) {
        const currentPause = await this.policyPause(model);
        throw currentPause ?? policyPause('systemd_condition_blocked');
      }
      // --no-block can return before the queued start has evaluated conditions.
      // Await a visible job/new evaluation rather than treating stale state as
      // refusal. Never extend the existing startup deadline.
      if (u.ActiveState === 'inactive' && conditionAt <= previousConditionAt
        && (/^[1-9]\d*(?:\s|$)/.test(u.Job ?? '') || Date.now() - loopStarted < 1000)) {
        await delay(Math.min(100, Math.max(1, deadline - Date.now())));
        continue;
      }
      if (!seeded && !['inactive', 'failed'].includes(u.ActiveState)) {
        seeded = true;
        await this.seedCache(model, requestID, serviceStartAt);
      }
      let ready = null, readyError = null, seenUnit = null;
      try { ready = await this.ready(model); }
      catch (error) {
        // A warming backend may serve its port before the expected model id
        // appears. That is "not ready yet", never a reason to kill a healthy
        // startup mid-load. Only a truly wrong backend is fatal, and that is
        // re-checked on every poll until the bounded deadline expires.
        if (error?.code !== 'model_identity_mismatch' || Date.now() - loopStarted >= identityGraceMs) throw error;
        readyError = error.code;
        if (!identityPendingLogged) {
          identityPendingLogged = true;
          this.log('backend_identity_pending', { request_id: requestID, model, service: m.service });
        }
      }
      if (ready) {
        await this.smokeInference(model, requestID);
        return ready;
      }
      seenUnit = `${u.ActiveState}/${u.SubState}/${u.MainPID}`;
      if (['failed', 'inactive'].includes(u.ActiveState)) {
        this.log('startup_unit_inactive', { request_id: requestID, model, service: m.service,
          unit: seenUnit, polls, ready_error: readyError });
        throw await this.startError(m.service);
      }
      if (++polls % 10 === 0)
        this.log('startup_poll', { request_id: requestID, model, unit: seenUnit, ready_error: readyError });
      await delay(1000);
    }
    throw await this.startError(m.service);
  }
  async smokeInference(model, requestID) {
    const m = this.config.models[model];
    if (!m || !m.port) return;
    const payload = {
      model: m.alias ?? model,
      messages: [{ role: 'user', content: 'ping' }],
      max_tokens: 1,
      temperature: 0,
    };
    try {
      await smallPost(m.port, '/v1/chat/completions', payload, 30000);
      this.log('inference_smoke_pass', { request_id: requestID, model, status: 'healthy' });
    } catch (err) {
      this.log('inference_smoke_fail', { request_id: requestID, model, error: err.message });
      throw err instanceof GatewayError ? err : new GatewayError('inference_smoke_failed', 503, err.message);
    }
  }
  async startError(service) {
    let detail = 'Backend did not become ready within the startup deadline';
    try {
      const { stdout } = await exec('/usr/bin/journalctl', ['--user', '-u', service, '--since', '-2min', '-n', '60', '--no-pager', '-o', 'cat'], { timeout: 5000 });
      detail = stdout.split('\n').filter(s => /GPU_ADMISSION_REFUSED|AUTO_RECOVERY_(BLOCKED|STOP)|REFUSED:|Failed with result|Main process exited/.test(s)).slice(-3).join(' | ').slice(0, 1000) || detail;
    } catch { /* Preserve the original startup failure if journal is unavailable. */ }
    return new GatewayError('target_model_start_failed', 503, detail);
  }
}

// One FIFO admission pump owns every transition. A pending other-model request
// closes admission for newer current-model requests until the switch is done.
export class SwitchManager {
  constructor(config, host, log = () => {}, root = ROOT) {
    this.config = config; this.host = host; this.log = log; this.root = root;
    this.activeModel = null; this.state = 'starting'; this.pendingModel = null;
    this.leases = new Map(); this.queue = []; this.pumping = false; this.closed = false;
    this.switchCount = 0; this.lastError = null;
    this.desiredModel = null; this.failures = new Map(); this.recoveryAttempts = [];
  }
  get activeRequests() { return this.leases.size; }
  acquire(model, requestID = randomUUID(), signal, kind = 'chat') {
    model = resolveModel(this.config, model);
    if (!model) return Promise.reject(new GatewayError('model_not_found', 404));
    if (this.config.models[model].enabled === false) return Promise.reject(new GatewayError('model_temporarily_unavailable', 503, this.config.models[model].disabledReason));
    if (this.closed) return Promise.reject(new GatewayError('gateway_stopping'));
    if (signal?.aborted) return Promise.reject(new GatewayError('client_disconnected', 499));
    if (this.queue.length >= 256) return Promise.reject(new GatewayError('request_queue_full'));
    if (kind !== 'recovery') {
      this.desiredModel = model;
      atomicJSON(path.join(this.root, 'state/desired-model.json'), { model, updated_at: new Date().toISOString() });
    }
    return new Promise((resolve, reject) => {
      this.queue.push({ model, requestID, signal, kind, resolve, reject });
      void this.pump();
    });
  }
  // Selection is record-only: choosing a model in /models only remembers the
  // last choice (desired-model.json). It never queues a lifecycle, never
  // starts/stops a backend, and never disturbs in-flight chat leases.
  // Only a real chat/completion request (acquire kind 'chat') may trigger
  // the one serialized backend switch it needs.
  recordSelection(model, requestID = randomUUID()) {
    model = resolveModel(this.config, model);
    if (!model) throw new GatewayError('model_not_found', 404);
    if (this.config.models[model].enabled === false)
      throw new GatewayError('model_temporarily_unavailable', 503, this.config.models[model].disabledReason);
    this.desiredModel = model;
    atomicJSON(path.join(this.root, 'state/desired-model.json'), { model, updated_at: new Date().toISOString() });
    this.log('selection_recorded', { request_id: requestID, model, active_model: this.activeModel });
    return model;
  }
  async idle(oldModel, timeoutMs = this.config.drainTimeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (this.activeRequests || await this.host.busy(oldModel)) {
      if (Date.now() >= deadline) throw new GatewayError('model_switch_timeout');
      await delay(Math.min(200, this.config.drainTimeoutMs));
    }
  }
  persist(model, ready) {
    const m = this.config.models[model];
    atomicJSON(path.join(this.root, 'state/active-model.json'), {
      model, service: m.service, backend: `http://127.0.0.1:${m.port}`, pid: ready.pid,
      updated_at: new Date().toISOString(), boot_id: fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim(),
    });
  }
  async ensure(model, requestID) {
    const ready = await this.host.ready(model);
    const others = await Promise.all(Object.entries(this.config.models).filter(([k, m]) => k !== model && m.enabled !== false).map(async ([key, m]) =>
      ({ key, live: this.host.live(await this.host.unit(m.service)) })));
    if (ready && !others.some(x => x.live)) {
      if (this.activeModel !== model || this.state !== 'ready') this.persist(model, ready);
      this.activeModel = model; this.state = 'ready'; this.lastError = null; this.failures.delete(model); return;
    }
    const paused = await this.host.policyPause?.(model);
    if (paused) throw paused;
    const failed = this.failures.get(model);
    if (failed && Date.now() < failed.retryAt) {
      const error = new GatewayError('model_recovery_cooldown', 503, failed.detail);
      error.retryAfter = Math.max(1, Math.ceil((failed.retryAt - Date.now()) / 1000));
      throw error;
    }
    const started = Date.now(), previous = this.activeModel;
    this.pendingModel = model; this.state = 'draining';
    this.log('switch_start', { request_id: requestID, requested_model: model, current_model: previous, active_requests: this.activeRequests });
    await this.idle(previous);
    // After gateway process loss, observe the real old backend's work as well.
    for (const { key, live } of others) if (live && key !== previous) await this.idle(key);
    if (model !== previous && this.host.live(await this.host.unit(this.config.models[model].service)))
      await this.idle(model, this.config.startupTimeoutMs);
    // An owned startup can finish while idle() waits for readable metrics.
    const admitted = await this.host.ready(model);
    const otherLive = await Promise.all(Object.entries(this.config.models)
      .filter(([key, m]) => key !== model && m.enabled !== false)
      .map(async ([, m]) => this.host.live(await this.host.unit(m.service))));
    if (admitted && !otherLive.some(Boolean)) {
      this.activeModel = model; this.persist(model, admitted); this.state = 'ready';
      this.lastError = null; this.failures.delete(model);
      this.log('existing_startup_adopted', { model, pid: admitted.pid });
      return;
    }
    const afterDrainPause = await this.host.policyPause?.(model);
    if (afterDrainPause) throw afterDrainPause;
    this.state = 'stopping';
    for (const [key, m] of Object.entries(this.config.models)) if (m.enabled !== false) await this.host.stop(key, requestID);
    this.activeModel = null;
    const beforeReleasePause = await this.host.policyPause?.(model);
    if (beforeReleasePause) throw beforeReleasePause;
    this.state = 'releasing'; await this.host.releaseGate(requestID);
    this.state = 'starting';
    let result;
    try { result = await this.host.start(model, requestID); }
    catch (error) {
      // A proven condition refusal started no backend. Do not turn policy
      // pause into cleanup/fallback lifecycle work or erase prior failures.
      if (isPolicyPause(error)) throw error;
      // A timed-out startup must not remain a hidden second lifecycle owner.
      let cleaned = false;
      try { await this.host.stop(model, requestID); cleaned = true; }
      catch (cleanup) { this.log('startup_cleanup_failed', { model, code: cleanup.code ?? 'cleanup_failed' }); }
      const fallback = model !== this.config.defaultModel ? this.config.defaultModel : previous;
      if (!this.config.singleBackend && cleaned && fallback && fallback !== model) {
        try {
          await this.host.releaseGate(requestID);
          const restored = await this.host.start(fallback, requestID);
          this.activeModel = fallback; this.persist(fallback, restored);
          this.desiredModel = fallback;
          atomicJSON(path.join(this.root, 'state/desired-model.json'), { model: fallback, updated_at: new Date().toISOString() });
          this.log('previous_model_restored', { model: fallback, failed_model: model, pid: restored.pid });
        } catch (rollback) {
          this.log('previous_model_restore_failed', { model: previous, code: rollback.code ?? 'restore_failed' });
          try { await this.host.stop(fallback, requestID); }
          catch (cleanup) { this.log('rollback_cleanup_failed', { model: previous, code: cleanup.code ?? 'cleanup_failed' }); }
        }
      }
      throw error instanceof GatewayError ? error : new GatewayError('target_model_start_failed');
    }
    this.activeModel = model; this.persist(model, result); this.state = 'ready';
    this.lastError = null; this.failures.delete(model); this.switchCount++;
    this.log('health_ready', { request_id: requestID, model, previous_model: previous,
      pid: result.pid, duration_ms: Date.now() - started, switch_count: this.switchCount });
  }
  async pump() {
    if (this.pumping) return; this.pumping = true;
    try {
      while (this.queue.length) {
        const first = this.queue[0];
        if (first.signal?.aborted || this.closed) {
          this.queue.shift().reject(new GatewayError('client_disconnected', 499)); continue;
        }
        // Newer selection events supersede older queued selections: only the
        // newest pending selection may own a lifecycle, earlier ones resolve as
        // no-ops. Chat requests are never dropped and keep their FIFO position.
        if (first.kind === 'selection') {
          let lastSelection = -1;
          for (let i = 0; i < this.queue.length; i++) if (this.queue[i].kind === 'selection') lastSelection = i;
          for (let i = 0; i < lastSelection; i++) {
            const item = this.queue.shift();
            if (item.kind !== 'selection') { this.queue.unshift(item); break; }
            this.log('selection_superseded', { request_id: item.requestID, model: item.model });
            item.resolve({ model: item.model, release: () => {} });
          }
          if (this.queue[0] !== first) continue;
        }
        try {
          await this.ensure(first.model, first.requestID);
          while (this.queue[0]?.model === first.model) {
            const item = this.queue.shift();
            if (item.signal?.aborted) { item.reject(new GatewayError('client_disconnected', 499)); continue; }
            const lease = randomUUID(); this.leases.set(lease, item.model);
            item.resolve({ model: item.model, release: () => { this.leases.delete(lease); } });
          }
        } catch (error) {
          const e = error instanceof GatewayError ? error : new GatewayError('lifecycle_operation_failed');
          if (!isPolicyPause(e) && !['model_recovery_cooldown', 'model_switch_timeout', 'client_disconnected', 'hardware_recovery_blocked'].includes(e.code)) {
            const count = (this.failures.get(first.model)?.count ?? 0) + 1;
            const seconds = Math.max(30, Math.min(300, 30 * 2 ** Math.min(count - 1, 4)));
            this.failures.set(first.model, { count, retryAt: Date.now() + seconds * 1000, detail: e.message });
            e.retryAfter = seconds;
          } else if (e.code === 'hardware_recovery_blocked') {
            e.retryAfter = 5;
          }
          this.lastError = e.code; this.state = this.activeModel ? 'ready' : (this.failures.size > 0 || isPolicyPause(e) ? 'degraded' : 'ready');
          this.log('switch_error', { request_id: first.requestID, requested_model: first.model, current_model: this.activeModel, code: e.code, detail: e.detail, retry_after: e.retryAfter });
          while (this.queue[0]?.model === first.model) this.queue.shift().reject(e);
        } finally { this.pendingModel = null; }
      }
    } finally { this.pumping = false; }
  }
  async restore() {
    const saved = readJSON(path.join(this.root, 'state/desired-model.json')) ?? readJSON(path.join(this.root, 'state/active-model.json'));
    const selected = resolveModel(this.config, saved?.model);
    const model = !this.config.startupDefault && selected && this.config.models[selected].enabled !== false ? selected : this.config.defaultModel;
    this.log('restore_requested', { model });
    const lease = await this.acquire(model, `restore-${randomUUID()}`); lease.release();
  }
  async recover() {
    if (this.closed || this.pumping || this.queue.length || this.activeRequests || !this.desiredModel) return;
    // A healthy resident backend is never switched by selection drift alone:
    // selections only record desire, and only a real chat request may trigger
    // a switch. Recovery acts solely when the active backend is gone/unready.
    if (this.activeModel && this.state === 'ready') {
      try { if (await this.host.ready(this.activeModel)) return; }
      catch { /* An identity error also means unhealthy: fall through. */ }
    }
    const model = this.desiredModel;
    const failure = this.failures.get(model);
    if (Date.now() < (failure?.retryAt ?? 0)) return;
    if (await this.host.ready(model) && this.activeModel === model && this.state === 'ready') return;
    // Do not interrupt useful work on a restored backend.
    if (this.activeModel && await this.host.busy(this.activeModel)) return;
    if (this.desiredModel !== model || this.closed || this.pumping || this.queue.length || this.activeRequests) return;
    const paused = await this.host.policyPause?.(model);
    if (paused) throw paused;
    if (this.desiredModel !== model || this.closed || this.pumping || this.queue.length || this.activeRequests) return;
    this.recoveryAttempts = this.recoveryAttempts.filter(x => Date.now() - x.at < (this.config.automaticRecoveryWindowMs ?? 300000));
    if (this.recoveryAttempts.filter(x => x.model === model).length >= (this.config.maxAutomaticRecoveries ?? 3)) return;
    this.recoveryAttempts.push({ model, at: Date.now() });
    try {
      const lease = await this.acquire(model, `recovery-${randomUUID()}`, undefined, 'recovery');
      lease.release();
    } catch (err) {
      if (err?.code === 'hardware_recovery_blocked' || isPolicyPause(err)) {
        this.recoveryAttempts.pop();
      }
      throw err;
    }
  }
  async status() {
    const model = this.activeModel, m = this.config.models[model];
    const ready = model ? await this.host.ready(model).catch(() => null) : null;
    const services = Object.fromEntries(await Promise.all(Object.entries(this.config.models).map(async ([k, v]) => [k, v.enabled === false ? { MainPID: "0", ActiveState: "inactive", SubState: "disabled" } : await this.host.unit(v.service)])));
    const model_states = {};
    for (const [key, v] of Object.entries(this.config.models)) {
      if (v.enabled === false) {
        model_states[key] = { state: 'disabled', reason: v.disabledReason, service: v.service };
        continue;
      }
      const failed = this.failures.get(key);
      const u = services[key];
      if (key === model && ready) {
        model_states[key] = { state: 'ready', pid: ready.pid, port: v.port, service: v.service, error: null };
      } else if (failed && Date.now() < failed.retryAt) {
        model_states[key] = { state: 'unavailable', error: failed.detail, retryAt: failed.retryAt, service: v.service };
      } else if (u?.ActiveState === 'active') {
        model_states[key] = { state: 'running', service: v.service, error: null };
      } else {
        model_states[key] = { state: 'inactive', service: v.service, error: null };
      }
    }
    const effectiveState = this.state === 'ready' && !ready && model ? 'unhealthy' : this.state;
    return {
      active_model: model,
      state: effectiveState,
      gateway_state: effectiveState === 'ready' ? 'healthy' : (effectiveState === 'degraded' ? 'degraded' : 'unhealthy'),
      model_states,
      backend: m ? `http://127.0.0.1:${m.port}` : null, service: m?.service ?? null,
      pid: ready?.pid ?? 0, gateway_pid: process.pid, active_requests: this.activeRequests,
      pending_model: this.pendingModel, queued_requests: this.queue.length, switch_count: this.switchCount,
      desired_model: this.desiredModel, recovery: Object.fromEntries(this.failures),
      last_error: this.lastError, services, ...(await this.host.gpu().catch(error => ({ gpus: [], compute_pids: [], gpu_observation_error: error.code ?? 'unavailable' }))), hardware_recovery: readJSON(path.join(this.root, 'state/recovery-status.json'))
    };
  }
}
async function requestBody(req) {
  const parts = []; let length = 0;
  for await (const piece of req) {
    length += piece.length;
    if (length > 64 * 1024 * 1024) throw new GatewayError('request_too_large', 413);
    parts.push(piece);
  }
  return Buffer.concat(parts);
}
function sendJSON(res, status, value, requestID, retryAfter = 5) {
  if (res.destroyed) return;
  res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store',
    'x-request-id': requestID, ...(status === 503 ? { 'retry-after': String(retryAfter) } : {}) });
  res.end(JSON.stringify(value));
}
async function write(res, piece) {
  if (res.destroyed) throw new GatewayError('client_disconnected', 499);
  if (res.write(piece)) return;
  await new Promise((resolve, reject) => {
    const cleanup = () => { res.off('drain', drained); res.off('close', closed); };
    const drained = () => { cleanup(); resolve(); };
    const closed = () => { cleanup(); reject(new GatewayError('client_disconnected', 499)); };
    res.once('drain', drained); res.once('close', closed);
  });
}
/** Bound concurrent media preprocessing across requests and cancel queued/running work when a client disconnects. */
export function createMediaAdmitter(maxConcurrent = 2, maxQueued = 16) {
  const limit = Math.max(1, Number(maxConcurrent) || 1);
  const queueCap = Math.max(0, Number(maxQueued) || 0);
  let active = 0;
  const waitQueue = [];
  const drain = () => {
    while (active < limit && waitQueue.length) {
      const next = waitQueue.shift();
      next.cleanup();
      if (next.signal?.aborted) {
        next.reject(new GatewayError('client_disconnected', 499));
        continue;
      }
      active++;
      next.resolve(() => { active = Math.max(0, active - 1); drain(); });
    }
  };
  return async function admit(signal, fn) {
    if (signal?.aborted) throw new GatewayError('client_disconnected', 499);
    const release = await new Promise((resolve, reject) => {
      if (active < limit) {
        active++;
        resolve(() => { active = Math.max(0, active - 1); drain(); });
        return;
      }
      if (waitQueue.length >= queueCap) {
        reject(new GatewayError('media_queue_full', 503));
        return;
      }
      const onAbort = () => {
        const idx = waitQueue.indexOf(entry);
        if (idx >= 0) waitQueue.splice(idx, 1);
        entry.cleanup();
        reject(new GatewayError('client_disconnected', 499));
      };
      const entry = {
        signal,
        resolve,
        reject,
        cleanup: () => signal?.removeEventListener('abort', onAbort),
      };
      signal?.addEventListener('abort', onAbort, { once: true });
      waitQueue.push(entry);
    });
    try {
      if (signal?.aborted) throw new GatewayError('client_disconnected', 499);
      return await fn(signal);
    } finally {
      release();
    }
  };
}

export function createGateway(config, manager, log = () => {}, mediaPrepare = prepareMedia) {
  const admitMedia = createMediaAdmitter(config.mediaConcurrency ?? 2, config.mediaQueueLimit ?? 16);
  const selectionEvents = new Map();
  // P2-C: request-level cache telemetry as a NON-BLOCKING periodic window
  // sampler. In-path sampling caused a mid-relay stream interruption in
  // production, so attribution is window-based by design: deltas of the
  // cumulative vLLM prefix-cache counters between two samples, labeled
  // attribution='approximate' (concurrent requests overlap; never labeled
  // exact). Operational only — never injected into prompts/schemas.
  let cacheWindowPrev = null;
  const cacheWindowTimer = setInterval(() => {
    (async () => {
      // Sample every enabled model's metrics endpoint (the same /metrics
      // path the existing health-check code uses); attribution stays window-based.
      const m = Object.values(config.models).find(mm => mm && mm.enabled !== false);
      if (!m) return;
      const now = await sampleCacheMetrics(m);
      if (cacheWindowPrev) {
        log('cache_observation', { window: '30s', ...(cacheObservation(cacheWindowPrev, now)),
          active_model: manager.currentModel ?? null,
          note: 'operational telemetry only; cumulative counters; deltas approximate under concurrent requests' });
      }
      cacheWindowPrev = now;
    })().catch(() => { /* sampling is best-effort; never affects serving */ });
  }, 30000);
  if (cacheWindowTimer.unref) cacheWindowTimer.unref();
  let dispatches = 0, inFlight = 0;
  const server = http.createServer(async (req, res) => {
    const requestID = randomUUID(), endpoint = req.url?.split('?')[0];
    const abort = new AbortController(); let upstream, upstreamResponse, lease, dispatched = false;
    const cancel = () => { if (!res.writableFinished) { abort.abort(); upstream?.destroy(); upstreamResponse?.destroy(); } };
    req.on('aborted', cancel); req.on('error', cancel); res.on('close', cancel); res.on('error', cancel);
    try {
      if (req.method === 'GET' && ['/v1/models', '/models'].includes(endpoint)) {
        const ids = [...Object.keys(config.models), ...Object.keys(config.aliases ?? {})];
        return sendJSON(res, 200, { object: 'list', data: ids.map(id => {
          const canonical = resolveModel(config, id), m = config.models[canonical];
          return { id, object: 'model', created: 0, owned_by: 'local', name: m.name,
            canonical_backend: canonical, checkpoint: m.checkpoint, available: m.enabled !== false, unavailable_reason: m.disabledReason };
        }) }, requestID);
      }
      if (req.method === 'GET' && ['/health', '/switch/status'].includes(endpoint)) {
        const status = await manager.status();
        const isHealthy = status.state === 'ready' || status.state === 'degraded';
        return sendJSON(res, endpoint === '/health' && !isHealthy ? 503 : 200, status, requestID);
      }
      if (req.method !== 'POST' || !(endpoint === '/switch' || endpoint === '/completion' || endpoint.startsWith('/v1/')))
        throw new GatewayError('endpoint_not_supported', 404);
      if (req.headers['content-encoding'] && req.headers['content-encoding'] !== 'identity')
        throw new GatewayError('compressed_request_not_supported', 415);
      if (!/^application\/json\b/i.test(req.headers['content-type'] ?? ''))
        throw new GatewayError('json_content_type_required', 415);
      if (endpoint === '/switch' && req.headers.origin && ![`http://127.0.0.1:${config.port}`, `http://localhost:${config.port}`].includes(req.headers.origin))
        throw new GatewayError('control_origin_denied', 403);
      const parsed = parseBody(await requestBody(req), config);
      const bodyHash = createHash('sha256').update(parsed.body).digest('hex');
      log('request', { request_id: requestID, method: req.method, path: endpoint,
        requested_model: parsed.requestedModel, public_model: parsed.publicModel,
        body_sha256: bodyHash, current_model: manager.activeModel });
      if (endpoint === '/switch' && req.headers['x-model-selection-event']) {
        const eventID = req.headers['x-model-selection-event'];
        if (typeof eventID !== 'string' || !/^evt_[A-Za-z0-9_-]{1,160}$/.test(eventID))
          throw new GatewayError('invalid_selection_event', 400);
        const seen = selectionEvents.get(eventID);
        if (seen && seen !== parsed.publicModel) throw new GatewayError('selection_event_conflict', 409);
        // Record-only: remember the last selection for the next real request.
        // Never queues a lifecycle, never touches backends, never disturbs
        // in-flight chat leases. Rapid reselection can never storm the GPU.
        manager.recordSelection(parsed.publicModel, requestID);
        selectionEvents.set(eventID, parsed.publicModel);
        if (selectionEvents.size > 1024) selectionEvents.delete(selectionEvents.keys().next().value);
        log(seen ? 'selection_coalesced' : 'selection_admitted', { request_id: requestID, event_id: eventID, model: parsed.publicModel });
        return sendJSON(res, 200, await manager.status(), requestID);
      }
      // Plain /switch is also selection-only: it records intent and reports
      // status. Only real inference requests below may trigger a switch.
      if (endpoint === '/switch') {
        manager.recordSelection(parsed.publicModel, requestID);
        return sendJSON(res, 200, await manager.status(), requestID);
      }
      const targetModel = config.models[parsed.publicModel];
      if (!targetModel) throw new GatewayError('model_not_found', 404);
      if (targetModel.enabled === false)
        throw new GatewayError('model_temporarily_unavailable', 503, targetModel.disabledReason);
      if (manager.closed) throw new GatewayError('gateway_stopping');
      if (endpoint === '/v1/chat/completions' && targetModel.prepareMedia !== false &&
          (mediaPrepare !== prepareMedia || parsed.body.includes('"video_url"') || parsed.body.includes('"image_url"'))) {
        parsed.body = await admitMedia(abort.signal, async signal => {
          try {
            return await mediaPrepare(parsed.body, undefined, undefined, { signal });
          } catch (err) {
            if (signal?.aborted || err?.name === 'AbortError' || err?.code === 'ABORT_ERR')
              throw new GatewayError('client_disconnected', 499);
            throw err;
          }
        });
      }
      let ticket = 0, cachedBefore = null;
      for (let attempt = 0; attempt < 2; attempt++) {
        lease = await manager.acquire(parsed.publicModel, requestID, abort.signal);
        if (abort.signal.aborted) throw new GatewayError('client_disconnected', 499);
        const m = config.models[parsed.publicModel], headers = cleanHeaders(req.headers);
        headers.host = `127.0.0.1:${m.port}`; headers['content-length'] = parsed.body.length;
        // Wire evidence: one line per actual upstream dispatch, so a repeated
        // prefill can be attributed to an OpenCode retry (new request_id, same
        // body_sha256) vs a gateway replay (same request_id, attempt 1) vs the
        // backend itself. No prompt content is logged, only the hash.
        log('upstream_dispatch', { request_id: requestID, model: parsed.publicModel,
          attempt, body_sha256: bodyHash, backend_port: m.port });
        if (!dispatched) { dispatched = true; inFlight++; }
        ticket = ++dispatches;
        cachedBefore = inFlight === 1 ? await sampleCachedTokens(m) : null;
        let connected = false;
        try {
          upstreamResponse = await new Promise((resolve, reject) => {
            upstream = http.request({ host: '127.0.0.1', port: m.port, path: req.url,
              method: req.method, headers, agent: false }, resolve);
            const timer = setTimeout(() => upstream.destroy(new GatewayError('backend_connect_timeout')), 5000);
            upstream.on('socket', socket => socket.once('connect', () => { connected = true; clearTimeout(timer); }));
            upstream.on('error', reject); upstream.on('close', () => clearTimeout(timer));
            upstream.end(parsed.body);
          });
          break;
        } catch (error) {
          lease.release(); lease = null;
          // ECONNREFUSED before connect is the only automatically replayable case.
          if (attempt === 0 && !connected && error.code === 'ECONNREFUSED' && !abort.signal.aborted) {
            log('unsent_request_recovery', { request_id: requestID, model: parsed.publicModel }); continue;
          }
          throw new GatewayError(connected ? 'backend_request_interrupted' : 'target_model_start_failed', connected ? 502 : 503);
        }
      }
      const headers = cleanHeaders(upstreamResponse.headers); headers['x-request-id'] = requestID;
      res.writeHead(upstreamResponse.statusCode, headers); res.flushHeaders();
      let bytes = 0, first = true;
      // Only the final usage event and what follows it are held until the upstream ends;
      // every other event is relayed as it arrives.
      const attributable = cachedBefore !== null && /^text\/event-stream\b/i.test(upstreamResponse.headers['content-type'] ?? '');
      const decoder = new StringDecoder('utf8'), held = [];
      let pending = '';
      for await (const piece of upstreamResponse) {
        bytes += piece.length;
        if (first) { first = false; log('proxy_first_chunk', { request_id: requestID, model: parsed.publicModel }); }
        if (!attributable) { await write(res, piece); continue; }
        pending += decoder.write(piece);
        let boundary;
        while ((boundary = /\r?\n\r?\n/.exec(pending))) {
          const event = pending.slice(0, boundary.index + boundary[0].length);
          pending = pending.slice(event.length);
          if (held.length || sseUsage(event)) held.push(event); else await write(res, event);
        }
      }
      if (!upstreamResponse.complete) throw new GatewayError('backend_stream_interrupted', 502);
      if (attributable) {
        pending += decoder.end();
        const usageAt = held.findIndex(event => sseUsage(event));
        const cachedAfter = usageAt >= 0 && ticket === dispatches ? await sampleCachedTokens(config.models[parsed.publicModel]) : null;
        // Another dispatch during this request makes the counter delta ambiguous.
        const exact = cachedAfter !== null && ticket === dispatches;
        if (exact) held[usageAt] = withCachedTokens(held[usageAt], cachedAfter - cachedBefore);
        if (usageAt >= 0) log('cache_attribution', { request_id: requestID, model: parsed.publicModel, exact,
          ...(exact ? { cached_tokens: cachedAfter - cachedBefore, prompt_tokens: sseUsage(held[usageAt]).prompt_tokens } : {}) });
        for (const event of held) await write(res, event);
        if (pending) await write(res, pending);
      }
      res.end(); log('proxy_complete', { request_id: requestID, model: parsed.publicModel, status: upstreamResponse.statusCode, bytes });
    } catch (error) {
      const e = error instanceof GatewayError ? error : new GatewayError('backend_stream_interrupted', 502);
      log('proxy_error', { request_id: requestID, code: e.code, status: e.status, headers_sent: res.headersSent });
      if (res.headersSent) res.destroy();
      else sendJSON(res, e.status, { error: { message: e.message, type: 'server_error', code: e.code, request_id: requestID } }, requestID, e.retryAfter ?? 5);
    } finally {
      if (dispatched) inFlight--;
      upstream?.destroy(); upstreamResponse?.destroy(); lease?.release();
    }
  });
  server.requestTimeout = 0; server.headersTimeout = 60000; server.keepAliveTimeout = 5000;
  return server;
}
async function main() {
  const config = readJSON(path.join(ROOT, 'gateway/config.json'));
  validateConfig(config);
  // The launcher uses flock --no-fork; verify that this exact process owns it.
  const inode = fs.statSync(path.join(ROOT, 'state/gateway.lock')).ino;
  const owned = fs.readFileSync('/proc/locks', 'utf8').split('\n').some(row => {
    const fields = row.trim().split(/\s+/);
    return fields[1] === 'FLOCK' && fields[3] === 'WRITE' && Number(fields[4]) === process.pid && fields[5]?.endsWith(`:${inode}`);
  });
  if (!owned) throw new Error('launch_with_scripts_start_gateway');
  const log = logger(), host = new SystemHost(config, log), manager = new SwitchManager(config, host, log);
  const server = createGateway(config, manager, log);
  // Retry the requested backend even if a client has exhausted its retries.
  const recoveryTimer = setInterval(() => {
    manager.recover().catch(error => log('automatic_recovery_wait', { code: error.code, detail: error.detail }));
  }, 5000);
  recoveryTimer.unref();
  server.listen(config.port, config.host, () => {
    log('gateway_listening', { pid: process.pid, port: config.port,
      source_sha256: createHash('sha256').update(fs.readFileSync(fileURLToPath(import.meta.url))).digest('hex') });
    manager.restore().catch(error => log('restore_failed', { code: error.code ?? 'restore_failed' }));
  });
  server.on('error', error => { log('listener_error', { code: error.code }); process.exitCode = 1; });
  let stopping = false;
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => {
    if (stopping) return; stopping = true; manager.closed = true;
    clearInterval(recoveryTimer);
    log('gateway_draining', { active_requests: manager.activeRequests });
    server.close(async () => {
      while (manager.pumping || manager.activeRequests) await delay(100);
      log('gateway_stopped'); process.exit(0);
    });
    server.closeIdleConnections();
  });
}
if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) main().catch(error => {
  process.stderr.write(`${error.code ?? error.message}\n`); process.exitCode = 1;
});
