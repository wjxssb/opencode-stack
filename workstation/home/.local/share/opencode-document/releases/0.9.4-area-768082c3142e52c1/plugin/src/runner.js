// Parse job runner: staged input -> systemd resource scope -> bwrap ->
// mineru-kit parse. Records argv, env whitelist, timings, cgroup metrics,
// exit code and an output manifest per job.
//
// Resource shell: `systemd-run --user --scope` (CPUWeight=20, MemoryMax=12G,
// TasksMax=512). When systemd-run is unavailable, degrades to
// nice/ionice/prlimit and records a warning. Resource limits are
// downgradable; bwrap isolation is not.
import { spawn } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import { jobPaths } from './paths.js';
import { buildParseInvocation } from './sandbox.js';
import { remoteBasic, remoteEnabled } from './remote.js';
import {
  mkdirp, atomicWriteJson, appendLog, nowIso, sha256File,
  readCgroupNumber, readCgroupCpuStat, runChild, DocError,
  streamCopyAndHashFd, readJson, checkCancelled, killChild,
} from './util.js';

// Test hooks: per-tier timeout overrides (milliseconds), off by default.
// The suite uses these to exercise the kill/timeout path without waiting
// 90/180 s.
const envTimeoutMs = (name, dflt) => {
  const v = process.env[name];
  return v !== undefined && v !== '' ? Number(v) : dflt;
};
export const TIMEOUTS_MS = {
  flash: envTimeoutMs('OPENCODE_DOCUMENT_FLASH_TIMEOUT_MS', 90_000),
  basic: envTimeoutMs('OPENCODE_DOCUMENT_BASIC_TIMEOUT_MS', 180_000),
};

// ---- test-hook guard ----------------------------------------------------------
// OPENCODE_DOCUMENT_FAKE_MINERU is a test-only hook (it replaces the venv
// mineru-kit with a deterministic stub). In production it must stay inert even
// if the variable leaks into the environment: it is honored ONLY when
// OPENCODE_DOCUMENT_ROOT is explicitly set to a location under the system temp
// dir (the hermetic test layout). Otherwise the hook is ignored, a warning is
// pushed into the job record, and getTestHookWarning() exposes it so
// document_status can surface it.
function fakeMineruGuardOk() {
  const root = process.env.OPENCODE_DOCUMENT_ROOT;
  if (!root) return false;
  const tmp = os.tmpdir().replace(/\/+$/, '');
  const real = path.resolve(root);
  return real === tmp || real.startsWith(tmp + path.sep);
}
let testHookWarning = null;
export function getTestHookWarning() {
  return testHookWarning;
}
export function resolveFakeMineru() {
  const hook = process.env.OPENCODE_DOCUMENT_FAKE_MINERU;
  if (!hook) {
    testHookWarning = null;
    return { fake: null, warning: null };
  }
  if (!fakeMineruGuardOk()) {
    const warning = 'test hook OPENCODE_DOCUMENT_FAKE_MINERU ignored: OPENCODE_DOCUMENT_ROOT must be set under the system temp dir';
    testHookWarning = warning;
    return { fake: null, warning };
  }
  testHookWarning = null;
  return { fake: hook, warning: null };
}
const SCOPE_PROPS = ['-p', 'CPUWeight=20', '-p', 'MemoryMax=12G', '-p', 'TasksMax=512'];
const POLL_MS = 500;

let scopeCache = null;
// T2: injectable systemd adapter — EVERY systemd interaction (scope launch,
// show, stop, kill, reset-failed, list-units probes) goes through this single
// choke point. Default = runChild. Tests inject a fake via
// setSystemctlAdapter(); a fake that executes the systemd-run payload
// directly enables hermetic end-to-end tests without real scopes.
let systemdCtl = null;
export function setSystemctlAdapter(fn) { systemdCtl = typeof fn === 'function' ? fn : null; }
export function systemctlRun(cmd, args, opts) {
  return systemdCtl ? systemdCtl(cmd, args, opts) : runChild(cmd, args, opts);
}
function sysctl(cmd, args, opts) {
  return systemctlRun(cmd, args, opts);
}

export async function scopeAvailable() {
  if (scopeCache != null) return scopeCache;
  // unique probe unit: a hardcoded name collides with its own stuck
  // instance (systemd 255 keeps empty scopes loaded), which would pin
  // scopeCache to false forever and silently drop the resource shell
  const probeUnit = `opencode-doc-probe-${crypto.randomBytes(3).toString('hex')}.scope`;
  const probe = await sysctl('systemd-run',
    ['--user', '--scope', '--unit', probeUnit, 'true'], { timeoutMs: 5000 });
  scopeCache = !probe.spawnError && probe.code === 0;
  // best-effort cleanup: the probe scope may linger (255 quirk); the sweep
  // clears opencode-doc-* stragglers at the next load anyway
  void sysctl('systemctl', ['--user', 'stop', '--no-block', probeUnit], { timeoutMs: 5000 }).catch(() => {});
  return scopeCache;
}

// Unique per RUN, not per job: one job runs several parse invocations
// (flash, then basic, plus retries). A systemd transient scope unit is NOT
// auto-unloaded after its command exits (measured 2026-09-24: the unit stays
// "active (running)" with 0 tasks and its fragment persists under
// /run/user/$UID/systemd/transient/), so reusing one unit name for the very
// next invocation fails with "Unit X was already loaded or has a fragment
// file". Each run therefore gets its own unit; stopScope() unloads it again
// after the run so nothing accumulates in the user session.
export function scopeUnitName(jobId) {
  // 'opencode-doc-' namespace: the sweep matches ONLY units in this
  // namespace (plus a legacy pattern for pre-rename stragglers), so any
  // other user's doc-* units can never be touched.
  const short = jobId.startsWith('doc-') ? jobId.slice(4) : jobId;
  return `opencode-doc-${short}-${crypto.randomBytes(2).toString('hex')}.scope`;
}

async function resolveCgroupDir(unit) {
  const r = await sysctl('systemctl', ['--user', 'show', unit, '-p', 'ControlGroup', '--value'], { timeoutMs: 3000 });
  if (r.code !== 0 || !r.stdout.trim()) return null;
  return path.join('/sys/fs/cgroup', r.stdout.trim());
}

// Poll cgroup metrics while the job runs; returns {memoryPeakBytes, cpuUserSec, cpuSysSec}.
function pollMetrics(unit) {
  const metrics = { cgroupDir: null, memoryPeakBytes: null, cpuUserSec: 0, cpuSysSec: 0, samples: 0 };
  const timer = setInterval(async () => {
    try {
      if (!metrics.cgroupDir) metrics.cgroupDir = await resolveCgroupDir(unit);
      if (!metrics.cgroupDir) return;
      const peak = await readCgroupNumber(metrics.cgroupDir, 'memory.peak');
      if (peak != null) metrics.memoryPeakBytes = Math.max(metrics.memoryPeakBytes ?? 0, peak);
      const cpu = await readCgroupCpuStat(metrics.cgroupDir);
      if (cpu) {
        metrics.cpuUserSec = Math.max(metrics.cpuUserSec, cpu.userSec);
        metrics.cpuSysSec = Math.max(metrics.cpuSysSec, cpu.sysSec);
      }
      metrics.samples += 1;
    } catch { /* transient cgroup read failure: keep polling */ }
  }, POLL_MS);
  return {
    stop: () => clearInterval(timer),
    get: () => metrics,
  };
}

async function killScope(unit) {
  await sysctl('systemctl', ['--user', 'kill', unit], { timeoutMs: 5000 });
  await new Promise((r) => setTimeout(r, 2000));
  await sysctl('systemctl', ['--user', 'kill', '--signal=SIGKILL', unit], { timeoutMs: 5000 });
}

// A cancelled launch wrapper is not proof that its systemd payload stopped.
// Check the private per-run marker and invocation before touching this unit.
export async function cancelScope(unit, description) {
  const unknown = (reason) => ({ status: 'UNKNOWN', scope_unit: unit, reason });
  if (!/^opencode-doc-[A-Za-z0-9_-]+-[a-f0-9]{4}\.scope$/.test(unit) || !description?.startsWith('opencode-document:')) return unknown('INVALID_SCOPE_IDENTITY');
  const inspect = async () => {
    const result = await sysctl('systemctl', ['--user', 'show', unit, '--property=LoadState,Description,InvocationID,TasksCurrent'], { timeoutMs: 3000 });
    const fields = Object.fromEntries(String(result.stdout ?? '').split('\n').filter((line) => line.includes('=')).map((line) => [line.slice(0, line.indexOf('=')), line.slice(line.indexOf('=') + 1)]));
    return { result, fields };
  };
  try {
    const before = await inspect();
    if (before.fields.LoadState === 'not-found' && !before.result.spawnError && !before.result.timedOut) return { status: 'STOP_CONFIRMED', scope_unit: unit, reason: 'SCOPE_ABSENT' };
    if (before.result.code !== 0 || before.result.timedOut) return unknown('SCOPE_QUERY_FAILED');
    if (before.fields.Description !== description) return { status: 'OWNER_MISMATCH', scope_unit: unit, reason: 'DESCRIPTION_MISMATCH' };
    const invocation = before.fields.InvocationID;
    if (!/^[a-f0-9]{32}$/.test(invocation ?? '')) return unknown('INVOCATION_UNVERIFIED');
    const killed = await sysctl('systemctl', ['--user', 'kill', '--signal=SIGKILL', unit], { timeoutMs: 3000 });
    for (let attempt = 0; attempt < 8; attempt++) {
      const after = await inspect();
      if (after.fields.LoadState === 'not-found' && !after.result.spawnError && !after.result.timedOut) return { status: 'STOP_CONFIRMED', scope_unit: unit, invocation_id: invocation, reason: 'SCOPE_ABSENT' };
      if (after.result.code !== 0 || after.result.timedOut) return unknown('SCOPE_QUERY_FAILED');
      if (after.fields.Description !== description || after.fields.InvocationID !== invocation) return unknown('SCOPE_IDENTITY_CHANGED');
      if (after.fields.TasksCurrent === '0') {
        const stopped = await sysctl('systemctl', ['--user', 'stop', '--no-block', unit], { timeoutMs: 3000 });
        return { status: 'STOP_CONFIRMED', scope_unit: unit, invocation_id: invocation, tasks_current: 0, scope_unload: stopped.code === 0 && !stopped.timedOut ? 'REQUESTED' : 'UNKNOWN' };
      }
      if (killed.code !== 0 || killed.timedOut) return unknown('SCOPE_KILL_FAILED');
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    return unknown('SCOPE_NOT_DRAINED');
  } catch { return unknown('SCOPE_CLEANUP_FAILED'); }
}

// Unload a finished scope unit (best effort). Transient scope units do not
// auto-unload after their command exits (measured 2026-09-24): the unit stays
// "active (running)" with 0 tasks and its fragment persists under
// /run/user/$UID/systemd/transient/, which would block any later unit with the
// same name. stopScope() after each run keeps the user session clean.
export async function stopScope(unit) {
  try {
    await sysctl('systemctl', ['--user', 'stop', unit], { timeoutMs: 5000 });
  } catch {
    /* best effort: the unique per-run name means no collision even if this fails */
  }
}

export function runOnce(cmd, args, env, { timeoutMs, onExit, onTimeout, onCancel, logFile, signal }) {
  return new Promise((resolve) => {
    if (signal?.aborted) { resolve({ code: -1, timedOut: false, cancelled: true, pid: null, logWriteFailed: null }); return; }
    let settled = false;
    let timedOut = false;
    let cancelled = false;
    let cancelCleanup;
    let cancelWork = Promise.resolve();
    const child = spawn(cmd, args, { env, detached: process.platform !== 'win32', stdio: ['ignore', 'pipe', 'pipe'] });
    const timer = setTimeout(() => {
      if (settled) return;
      timedOut = true;
      onTimeout?.(child);
    }, timeoutMs);
    // All log writes are chained onto logChain; runOnce resolves only after
    // the chain completes (all three exit paths go through finish), so the
    // job log is fully readable the moment the caller resumes. Write
    // failures are NOT swallowed: they surface as log_write_failed in the
    // job record (visible in document_status).
    let logChain = Promise.resolve();
    let logWriteFailed = null;
    const append = (chunk) => {
      if (!logFile) return; // the author launch passes no logFile
      logChain = logChain.then(async () => {
        try {
          await appendLog(logFile, chunk ?? '');
        } catch (e) {
          logWriteFailed = `log_write_failed: ${e?.message ?? e}`.slice(0, 200);
        }
      });
    };
    append(''); // create the job log up front — it exists from job start (T1)
    const drain = (stream) => {
      let acc = '';
      stream.on('data', (d) => {
        acc += d;
        if (acc.length > 1_000_000) { append(acc); acc = ''; }
      });
      stream.on('close', () => { append(acc); acc = ''; });
    };
    drain(child.stdout);
    drain(child.stderr);
    const finish = (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      onExit?.(code, timedOut);
      void Promise.all([logChain, cancelWork]).then(() => resolve({ code: code ?? -1, timedOut, cancelled, ...(cancelCleanup ? { cancelCleanup } : {}), pid: child.pid, logWriteFailed }));
    };
    const onAbort = () => {
      if (settled || cancelled) return;
      cancelled = true;
      // systemd owns the parse payload separately from the launch wrapper;
      // await the caller's exact scope cancellation as well as child close.
      cancelWork = Promise.resolve().then(() => onCancel?.(child)).then((result) => { cancelCleanup = result; }, () => { cancelCleanup = { status: 'UNKNOWN', reason: 'CANCEL_CLEANUP_FAILED' }; });
      killChild(child);
    };
    child.on('error', (err) => finish(-1, `spawn error: ${err.message}`));
    child.on('close', (code) => finish(code));
    signal?.addEventListener('abort', onAbort, { once: true });
    if (signal?.aborted) onAbort();
  });
}

/**
 * Stage a document into the job scratch from an already-opened fd, hashing
 * the bytes in the same single pass (plan §4.4). The staged copy is what the
 * sandbox parses, so the hash always matches the parsed bytes.
 * Returns { staged, sha256, bytes }.
 */
export async function stageInput(jobId, fd, ext) {
  const p = jobPaths(jobId);
  await mkdirp(p.inDir);
  await mkdirp(p.outDir);
  await mkdirp(p.locks);
  const staged = path.join(p.inDir, `input${ext}`);
  const { sha256, bytes } = await streamCopyAndHashFd(fd, staged);
  return { staged, sha256, bytes };
}

/**
 * Run one parse job on an already-staged input.
 * The staged file must exist at <job work>/in/input<ext> (via stageInput).
 * tier: 'flash' | 'basic'. pages: e.g. '1-5,8' or null/undefined (all).
 * ocrMode: 'txt' | 'auto' | 'ocr' (always explicit; see sandbox.js).
 */
export async function runParseJob({ jobId, ext, tier, pages, ocrMode, signal }) {
  checkCancelled(signal);
  if (!['flash', 'basic'].includes(tier)) throw new DocError('INVALID_TIER', `tier must be flash|basic, got ${tier}`);
  const timeoutMs = TIMEOUTS_MS[tier];
  const p = jobPaths(jobId);
  const warnings = [];
  const startedAt = nowIso();

  // Test hook (guarded, see resolveFakeMineru): honored only in hermetic test
  // layouts (data root under the system temp dir); ignored + warned otherwise.
  const { fake: fakeMineru, warning: hookWarning } = resolveFakeMineru();
  if (hookWarning) warnings.push(hookWarning);
  if (fakeMineru) {
    await fs.copyFile(fakeMineru, path.join(p.work, 'fake-mineru.py'));
  }

  await mkdirp(p.locks);
  const staged = path.join(p.inDir, `input${ext}`);
  await fs.access(staged); // throws if the caller skipped staging
  // One job may run several parse invocations against the SAME staged input
  // (flash, then basic, plus retries); the staged file therefore persists
  // across runs and is removed with the whole job scratch by cleanupJob.
  // Each run still gets a clean output dir so output_manifest reflects only
  // this run and a failed run cannot serve stale output to the caller.
  await fs.rm(p.outDir, { recursive: true, force: true });
  await mkdirp(p.outDir);

  // Basic is an AI/OCR path and must not silently fall back to the local CPU
  // model. The hermetic fake is retained only for existing isolated tests.
  if ((tier === 'basic' || (tier === 'flash' && ext.toLowerCase() === '.pdf')) && !fakeMineru) {
    // Nothing is put in its place silently, so the refusal says what can still be asked for.
    const without = ext.toLowerCase() === '.pdf'
      ? 'Without it: view:"image" shows the pages, and document_search, document_locate and document_cite use the text the PDF itself holds.'
      : 'Without it: read shows the picture.';
    if (!remoteEnabled()) throw new DocError('REMOTE_UNAVAILABLE', `V100 document parser is disabled; OCR was not run. ${without}`, { job: jobId, remote_code: 'DISABLED' });
    const tRemote = Date.now();
    const remote = await remoteBasic({ staged, pages, outDir: p.outDir, signal, jobId, mode: 'ocr' });
    if (remote.ok) {
      const outputManifest = [];
      for (const entry of await fs.readdir(p.outDir, { withFileTypes: true })) {
        if (!entry.isFile()) continue;
        const f = path.join(p.outDir, entry.name);
        outputManifest.push({ rel: entry.name, bytes: (await fs.stat(f)).size, sha256: await sha256File(f) });
      }
      const prev = await readJson(p.jobRecord, null);
      const history = prev ? [...(Array.isArray(prev.history) ? prev.history : []), prev].map(({ history: _n, ...run }) => run) : [];
      const record = {
        job: jobId, tier, ocr_mode: ocrMode, pages: pages ?? 'all', engine: 'opencode-rag', compute_device:'v100', quality_profile:'full', parser: remote.parser,
        remote_job: remote.remote_job, source_sha256: remote.sha256,
        started_at: startedAt, finished_at: nowIso(), duration_ms: Date.now() - tRemote, exit_code: 0, timed_out: false, cancelled: false,
        output_dir: p.outDir, output_manifest: outputManifest, warnings, history,
      };
      await atomicWriteJson(p.jobRecord, record);
      return { job: jobId, ok: true, exitCode: 0, timedOut: false, outputDir: p.outDir, record };
    }
    if (remote.code === 'CANCELLED' || signal?.aborted) throw new DocError('CANCELLED', 'Document parse cancelled', { job: jobId });
    throw new DocError('REMOTE_UNAVAILABLE', `V100 document parser unavailable (${remote.code}); OCR was not run. ${without}`, { job: jobId, remote_code: remote.code });
  }

  if (!fakeMineru) await fs.copyFile(fileURLToPath(new URL('../scripts/native_document.py',import.meta.url)),path.join(p.work,'native_document.py'));
  const invocation = buildParseInvocation({
    hostWork: p.work, locks: p.locks, tier, pages, ocrMode,
    inputSbx: `/work/in/input${ext}`,
    fakeMineru: fakeMineru ? '/work/fake-mineru.py' : null,
  });
  const useScope = await scopeAvailable();
  if (!useScope) {
    warnings.push('resource shell degraded: systemd-run unavailable (using nice/ionice/prlimit)');
  }

  let args;
  let cmd;
  const unit = scopeUnitName(jobId);
  const description = `opencode-document:${jobId}:${crypto.randomBytes(8).toString('hex')}`;
  if (useScope) {
    cmd = 'systemd-run';
    args = ['--user', '--scope', '--unit', unit, '--description', description, ...SCOPE_PROPS,
      'nice', '-n', '10', invocation.cmd, ...invocation.args];
  } else {
    cmd = invocation.cmd;
    args = invocation.args;
    warnings.push('no resource scope: bwrap run without CPU weight cap');
  }

  const metricsPoller = useScope ? pollMetrics(unit) : null;
  const tStart = Date.now();
  const launchOpts = {
    timeoutMs,
    signal,
    logFile: p.logFile,
    onCancel: () => useScope ? cancelScope(unit, description) : undefined,
    onTimeout: (child) => {
      if (useScope) void killScope(unit).catch(() => {});
      else {
        killChild(child);
      }
    },
  };
  // T2: the scope launch goes through the injectable adapter; the default
  // adapter spawns systemd-run for real, while tests inject an adapter that
  // executes the payload directly (no scope wrapper).
  const result = (cmd === 'systemd-run' && systemdCtl)
    ? await systemdCtl(cmd, args, { env: process.env, ...launchOpts })
    : await runOnce(cmd, args, process.env, launchOpts);
  metricsPoller?.stop();
  if (useScope && !result.cancelled) await stopScope(unit);
  if (result.cancelCleanup && result.cancelCleanup.status !== 'STOP_CONFIRMED') warnings.push(`cancelled: owned scope stop ${result.cancelCleanup.status} (${result.cancelCleanup.reason})`);
  if (result.logWriteFailed) warnings.push(result.logWriteFailed);
  const durationMs = Date.now() - tStart;
  const finishedAt = nowIso();

  const outputManifest = [];
  try {
    const entries = await fs.readdir(p.outDir, { withFileTypes: true });
    for (const entry of entries) {
      if (!entry.isFile()) continue;
      const f = path.join(p.outDir, entry.name);
      const st = await fs.stat(f);
      outputManifest.push({ rel: entry.name, bytes: st.size, sha256: await sha256File(f) });
    }
  } catch { /* no output */ }

  // One record file per job, not per run: a job that parses twice (flash,
  // then basic) keeps every earlier run in `history`; top-level fields
  // mirror the latest run (backward-compatible shape).
  const prevRecord = await readJson(p.jobRecord, null);
  // Each invocation appears once. Keeping prevRecord.history inside every historical run makes the JSON double
  // on each retry (a 9-page bisected failure exhausted V8's string limit). Also flatten the prior on-disk shape
  // on the next write, without rewriting any unrelated job record.
  const history = prevRecord
    ? [...(Array.isArray(prevRecord.history) ? prevRecord.history : []), prevRecord]
      .map(({ history: _nested, ...run }) => run)
    : [];
  const record = {
    job: jobId,
    engine:fakeMineru ? 'fixture' : 'docvortex-native',compute_device:fakeMineru ? 'fixture' : 'local_deterministic',quality_profile:'full',
    tier,
    ocr_mode: ocrMode,
    pages: pages ?? 'all',
    resource_shell: useScope ? 'systemd-scope' : 'fallback',
    scope_unit: useScope ? unit : null,
    argv: [cmd, ...args],
    env: invocation.env,
    started_at: startedAt,
    finished_at: finishedAt,
    duration_ms: durationMs,
    exit_code: result.code,
    timed_out: result.timedOut,
    cancelled: result.cancelled === true,
    ...(result.cancelCleanup ? { cancel_cleanup: result.cancelCleanup } : {}),
    timeout_ms: timeoutMs,
    memory_peak_bytes: metricsPoller?.get().memoryPeakBytes ?? null,
    cpu_user_sec: metricsPoller?.get().cpuUserSec ?? null,
    cpu_sys_sec: metricsPoller?.get().cpuSysSec ?? null,
    cgroup_samples: metricsPoller?.get().samples ?? 0,
    output_dir: p.outDir,
    output_manifest: outputManifest,
    warnings,
    history,
  };
  await atomicWriteJson(p.jobRecord, record);
  if (result.cancelled || signal?.aborted) throw new DocError('CANCELLED', result.cancelCleanup && result.cancelCleanup.status !== 'STOP_CONFIRMED' ? 'Document parse cancelled; owned scope stop could not be confirmed' : 'Document parse cancelled', { job: jobId, ...(result.cancelCleanup ? { cancel_cleanup: result.cancelCleanup } : {}) });
  return {
    job: jobId,
    ok: result.code === 0 && !result.timedOut,
    exitCode: result.code,
    timedOut: result.timedOut,
    outputDir: p.outDir,
    record,
  };
}

// Remove a finished job's scratch (staged input included; the caller is
// responsible for ingesting outputs into CAS before calling). The router
// calls this from a finally block so every exit path is covered.
export async function cleanupJob(jobId) {
  const p = jobPaths(jobId);
  await fs.rm(p.dir, { recursive: true, force: true }).catch(() => {});
}

// Scope units owned by THIS plugin: the current namespace
// (opencode-doc-*.scope) plus a legacy pattern matching pre-rename job
// scopes; only *.scope units matching one of these exact shapes are ever
// considered for sweeping.
const SWEEP_OWN_RE = /^opencode-doc-[a-z0-9-]+\.scope$/;
const SWEEP_LEGACY_RE = /^doc-muf[a-z0-9]+-[0-9a-f]{4}\.scope$/;

// Plugin-load sweep (session-restart safety). Transient scope units do not
// auto-unload after their command exits (measured 2026-09-24), so a crashed
// or restarted session can leave our scopes loaded with 0 tasks. Stop ONLY
// units matching SWEEP_OWN_RE or SWEEP_LEGACY_RE whose TasksCurrent is
// exactly 0; live job scopes (TasksCurrent > 0) and foreign units
// (doc-foo.service, doc-x.timer, any other namespace) are never touched.
export async function sweepStaleScopes(run = runChild) {
  const stopped = [];
  const resetFailed = [];
  let warning = null;
  const r = await run('systemctl', ['--user', 'list-units', '--all', '--plain', '--no-legend'], { timeoutMs: 10000 });
  if (r.code !== 0) {
    return { stopped, resetFailed, warning: `scope sweep: list-units rc=${r.code}` };
  }
  for (const line of r.stdout.split('\n')) {
    const unit = line.trim().split(/\s+/)[0];
    if (!(SWEEP_OWN_RE.test(unit) || SWEEP_LEGACY_RE.test(unit))) continue;
    const t = await run('systemctl', ['--user', 'show', unit, '--property', 'TasksCurrent,ActiveState,SubState', '--value'], { timeoutMs: 5000 });
    if (t.code !== 0) continue; // vanished between listing and show — nothing to do
    const [tasks, active, sub] = t.stdout.trim().split('\n');
    if (active === 'failed' || sub === 'failed') {
      // failed transient scopes persist until reset-failed (measured: a
      // stop-job timeout left doc-neg-h8pkpc.scope failed for 1h18m); they
      // hold no live tasks — clear the state without a stop
      const rf = await run('systemctl', ['--user', 'reset-failed', unit], { timeoutMs: 5000 });
      if (rf.code === 0) resetFailed.push(unit);
      continue;
    }
    if (Number(tasks) !== 0) continue; // live scope (or unparseable) — never touch
    // async stop: a stuck scope (cgroup-empty notification lost — measured)
    // makes a blocking stop hang for the 90 s job timeout; requesting it
    // without blocking keeps the sweep fast, and any failed state is cleared
    // by the reset-failed pass on the next load
    const s = await run('systemctl', ['--user', 'stop', '--no-block', unit], { timeoutMs: 5000 });
    if (s.code === 0) stopped.push(unit);
  }
  return { stopped, resetFailed, warning };
}
