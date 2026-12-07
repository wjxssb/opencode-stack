// Shared utilities for the opencode-document backend.
// Node builtins only; no external dependencies.
import crypto from 'node:crypto';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { spawn } from 'node:child_process';

export function sha256Bytes(data) {
  return crypto.createHash('sha256').update(data).digest('hex');
}

export async function sha256File(file) {
  const hash = crypto.createHash('sha256');
  const stream = fs.createReadStream(file);
  for await (const chunk of stream) hash.update(chunk);
  return hash.digest('hex');
}

export function newJobId(prefix = 'doc') {
  return `${prefix}-${Date.now().toString(36)}-${crypto.randomBytes(4).toString('hex')}`;
}

export function nowIso() {
  return new Date().toISOString();
}

export async function mkdirp(dir) {
  await fsp.mkdir(dir, { recursive: true });
}

// Write atomically: write to <dir>/.<name>.<pid>.<rand>.tmp then rename over
// target. The random part keeps two concurrent writes of the same target in
// one process (e.g. two tool calls caching the same page) from sharing a tmp.
export async function atomicWriteFile(target, data) {
  await mkdirp(path.dirname(target));
  const tmp = path.join(path.dirname(target), `.${path.basename(target)}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`);
  await fsp.writeFile(tmp, data);
  await fsp.rename(tmp, target);
}

export async function atomicWriteJson(target, obj) {
  await atomicWriteFile(target, JSON.stringify(obj, null, 2) + '\n');
}

export async function readJson(file, fallback = null) {
  try {
    return JSON.parse(await fsp.readFile(file, 'utf8'));
  } catch {
    return fallback;
  }
}

export class DocError extends Error {
  constructor(code, message, extra = {}) {
    super(message);
    this.code = code;
    this.extra = extra;
  }
}

export function checkCancelled(signal) {
  if (signal?.aborted) throw new DocError('CANCELLED', 'Document operation cancelled');
}

// Only used with children spawned into their own process group below.
export function killChild(child) {
  if (!child.pid) return;
  try { process.kill(-child.pid, 'SIGKILL'); }
  catch { try { child.kill('SIGKILL'); } catch { /* already gone */ } }
}

// Exit/timeout results remain structured; cancellation rejects only after
// the owned child has closed, so callers can safely release its scratch.
export function runChild(cmd, args, opts = {}) {
  const { timeoutMs = 30000, env, cwd, input, maxBuffer = 4 * 1024 * 1024, signal } = opts;
  return new Promise((resolve, reject) => {
    checkCancelled(signal);
    const child = spawn(cmd, args, {
      env: env ?? process.env,
      cwd,
      detached: process.platform !== 'win32',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    let cancelled = false;
    let settled = false;
    const timer = timeoutMs > 0
      ? setTimeout(() => {
          timedOut = true;
          killChild(child);
        }, timeoutMs)
      : null;
    child.stdout.on('data', (d) => { stdout += d; if (stdout.length > maxBuffer) child.stdout.destroy(); });
    child.stderr.on('data', (d) => { stderr += d; if (stderr.length > maxBuffer) child.stderr.destroy(); });
    if (input != null) child.stdin.end(input);
    else child.stdin.end();
    const finish = () => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      if (cancelled) { reject(new DocError('CANCELLED', 'Document operation cancelled', { pid: child.pid })); return; }
      resolve({ code: child.exitCode ?? (timedOut ? 137 : -1), stdout, stderr, timedOut, pid: child.pid });
    };
    const onAbort = () => { if (!settled) { cancelled = true; killChild(child); } };
    child.on('error', (err) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      if (cancelled) { reject(new DocError('CANCELLED', 'Document operation cancelled', { pid: child.pid })); return; }
      resolve({ code: -1, stdout, stderr, timedOut, spawnError: String(err), pid: child.pid });
    });
    child.on('close', finish);
    signal?.addEventListener('abort', onAbort, { once: true });
    if (signal?.aborted) onAbort();
  });
}

// Append to a log file with a soft byte cap (truncate-oldest by keeping the
// last MAX bytes on rotation).
export async function appendLog(file, text, { maxBytes = 50 * 1024 * 1024 } = {}) {
  await mkdirp(path.dirname(file));
  try {
    const st = await fsp.stat(file);
    if (st.size + text.length > maxBytes) {
      const fd = await fsp.open(file, 'r+');
      try {
        const keep = Buffer.alloc(Math.min(st.size, maxBytes >> 1));
        await fd.read(keep, 0, keep.length, st.size - keep.length);
        await fd.truncate(keep.length);
        await fd.write(keep, 0, keep.length, 0);
        await fd.write(text, 0, text.length, keep.length);
      } finally {
        await fd.close();
      }
      return;
    }
  } catch { /* missing file: fall through */ }
  await fsp.appendFile(file, text);
}

// Read a metric from a cgroup file if present; returns null when absent.
export async function readCgroupNumber(cgroupDir, file) {
  try {
    const raw = await fsp.readFile(path.join(cgroupDir, file), 'utf8');
    const m = raw.match(/^\s*(\d+)/);
    return m ? Number(m[1]) : null;
  } catch {
    return null;
  }
}

export async function readCgroupCpuStat(cgroupDir) {
  // cpu.stat naming differs by kernel:
  //   legacy: "usage_user N" / "usage_system N" (nanoseconds)
  //   modern: "user_usec N"  / "system_usec N"  (microseconds)
  try {
    const raw = await fsp.readFile(path.join(cgroupDir, 'cpu.stat'), 'utf8');
    const legacyUser = raw.match(/usage_user\s+(\d+)/)?.[1];
    const legacySys = raw.match(/usage_system\s+(\d+)/)?.[1];
    if (legacyUser != null || legacySys != null) {
      return {
        userSec: Number(legacyUser ?? 0) / 1e9,
        sysSec: Number(legacySys ?? 0) / 1e9,
      };
    }
    const modernUser = raw.match(/user_usec\s+(\d+)/)?.[1];
    const modernSys = raw.match(/system_usec\s+(\d+)/)?.[1];
    if (modernUser != null || modernSys != null) {
      return {
        userSec: Number(modernUser ?? 0) / 1e6,
        sysSec: Number(modernSys ?? 0) / 1e6,
      };
    }
    return null;
  } catch {
    return null;
  }
}

// Single-pass stage: stream from an already-opened fd, hash and copy to the
// job scratch simultaneously (one read). The staged bytes are exactly the
// bytes the hash describes.
export function streamCopyAndHashFd(fd, destPath) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256');
    const out = fs.createWriteStream(destPath);
    let bytes = 0;
    const src = fs.createReadStream(null, { fd, autoClose: true, highWaterMark: 1024 * 1024 });
    src.on('data', (chunk) => {
      bytes += chunk.length;
      hash.update(chunk);
      if (!out.write(chunk)) src.pause();
    });
    out.on('drain', () => src.resume());
    const done = (err) => {
      if (err) return reject(err);
      try { out.end(); } catch (e) { return reject(e); }
    };
    src.on('end', () => done(null));
    src.on('error', done);
    out.on('error', done);
    out.on('finish', () => {
      if (out.closed) return resolve({ sha256: hash.digest('hex'), bytes });
      out.close(() => resolve({ sha256: hash.digest('hex'), bytes }));
    });
  });
}

// Page-range parsing. Accepted specs: 'all' | 'N' | 'N-M' | 'N-M,P,rQ-rR'.
// Pages are 1-based absolute (UI numbering); `arg` is the canonical
// mineru-kit -p string for exactly the parsed pages.
export function parsePageRange(spec, pageCount) {
  if (pageCount == null || pageCount < 1) throw new DocError('INVALID_RANGE', 'unknown page count');
  if (!spec || spec === 'all') {
    return { pages: Array.from({ length: pageCount }, (_, i) => i + 1), arg: null };
  }
  const parts = String(spec).split(',').map((s) => s.trim()).filter(Boolean);
  if (!parts.length) throw new DocError('INVALID_RANGE', `empty range: ${spec}`);
  const pages = [];
  for (const part of parts) {
    let m = part.match(/^r?(\d+)(?:-(?:r?)(\d+))?$/);
    if (!m) throw new DocError('INVALID_RANGE', `bad range part: ${part}`);
    const rev = part.startsWith('r');
    const a = rev ? pageCount - Number(m[1]) + 1 : Number(m[1]);
    const b = rev ? (m[2] != null ? pageCount - Number(m[2]) + 1 : a) : (m[2] != null ? Number(m[2]) : a);
    if (a < 1 || b < 1 || a > pageCount || b > pageCount) {
      throw new DocError('INVALID_RANGE', `page out of bounds in: ${part} (document has ${pageCount} pages)`);
    }
    if (a > b) throw new DocError('INVALID_RANGE', `reversed range: ${part}`);
    for (let p = a; p <= b; p++) pages.push(p);
  }
  const sorted = [...new Set(pages)].sort((x, y) => x - y);
  return { pages: sorted, arg: serializePages(sorted) };
}

// Coalesce sorted 1-based pages into a mineru -p string: [1,2,3,5,8,9,10] -> '1-3,5,8-10'
export function serializePages(pages) {
  if (!pages.length) return null;
  const parts = [];
  let s = pages[0], p = pages[0];
  for (let i = 1; i < pages.length; i++) {
    if (pages[i] === p + 1) { p = pages[i]; continue; }
    parts.push(s === p ? String(s) : `${s}-${p}`);
    s = p = pages[i];
  }
  parts.push(s === p ? String(s) : `${s}-${p}`);
  return parts.join(',');
}

// UTF-8 byte-length-aware truncation: returns {text, truncated, bytes}.
export function truncateToBytes(text, maxBytes) {
  const buf = Buffer.from(text, 'utf8');
  if (buf.length <= maxBytes) return { text, truncated: false, bytes: buf.length };
  // walk back to a char boundary
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end--;
  return { text: buf.subarray(0, end).toString('utf8'), truncated: true, bytes: end };
}
