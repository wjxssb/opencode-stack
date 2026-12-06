// Host-owned exact bytes and durable custody. No canonical acceptance decision.
import * as fs from 'node:fs/promises';
import { readFileSync, constants } from 'node:fs';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';

const hash = value => createHash('sha256').update(value).digest('hex');
const identity = value => `sha256:${hash(value)}`;
export const DEFAULT_CAPTURE_BYTES = 8 * 1024 * 1024;

export function byteCollector(maxBytes = DEFAULT_CAPTURE_BYTES, tailBytes = 48 * 1024) {
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 0 || maxBytes > 64 * 1024 * 1024) throw new TypeError('Invalid byte capture limit');
  if (!Number.isSafeInteger(tailBytes) || tailBytes < 0 || tailBytes > 64 * 1024 * 1024) throw new TypeError('Invalid display byte limit');
  const chunks = []; const digest = createHash('sha256');
  let observed = 0, captured = 0, tail = Buffer.alloc(0), ended = false, failed = false;
  return {
    push(chunk) {
      if (!(chunk instanceof Uint8Array)) { failed = true; return; }
      const bytes = Buffer.from(chunk); observed += bytes.length; digest.update(bytes);
      const retain = Math.min(maxBytes - captured, bytes.length);
      if (retain > 0) { chunks.push(Buffer.from(bytes.subarray(0, retain))); captured += retain; }
      tail = tailBytes ? Buffer.from(Buffer.concat([tail, bytes]).subarray(-tailBytes)) : Buffer.alloc(0);
    },
    end() { ended = true; },
    error() { failed = true; },
    finish() {
      const bytes = Buffer.concat(chunks);
      return { bytes, tail: tail.toString('utf8'), observed_bytes: observed, captured_bytes: captured,
        observed_sha256: `sha256:${digest.digest('hex')}`, captured_sha256: identity(bytes),
        complete: ended && !failed && captured === observed,
        reasons: [...(!ended ? ['stream_not_ended'] : []), ...(failed ? ['stream_error'] : []), ...(captured < observed ? ['capture_limit'] : [])] };
    },
  };
}

export function launchObservation(child, invocation, cwd, spawnedAt) {
  let processIdentity = null;
  if (child.pid) try {
    const stat = readFileSync(`/proc/${child.pid}/stat`, 'utf8');
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
    processIdentity = { boot_id: readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim(), start_ticks: fields[19], pgid: Number(fields[2]) };
  } catch { /* An exited/unsupported process has explicitly unavailable identity. */ }
  return { schema: 'reviewer.launch/v1', source: 'node-child-process.spawn',
    topology: 'direct', status_scope: 'launched-sandbox-process', executable: invocation.binary,
    argv: [invocation.binary, ...invocation.args], cwd, pid: child.pid ?? null,
    process_identity: processIdentity, identity_unavailable: processIdentity ? null : 'process_unreadable',
    spawned_at: spawnedAt, inner_process_observed: false };
}

const syncedDirectories = new Map();
const directoryProvision = new Map();
async function durableDirectory(directory) {
  directory = path.resolve(directory);
  if (directoryProvision.has(directory)) return directoryProvision.get(directory);
  const work = (async () => {
    const prior = await fs.lstat(directory).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
    if (prior && !prior.isDirectory()) throw new Error('Evidence directory must be a real directory');
    if (prior && syncedDirectories.get(directory) === `${prior.dev}:${prior.ino}`) return;
    const parent = path.dirname(directory);
    if (parent !== directory) await durableDirectory(parent);
    await fs.mkdir(directory, { mode: 0o700 }).catch(error => { if (error.code !== 'EEXIST') throw error; });
    const handle = await fs.open(directory, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
    let identity;
    try { const stat = await handle.stat(); identity = `${stat.dev}:${stat.ino}`; await handle.sync(); }
    finally { await handle.close(); }
    if (parent !== directory) {
      const handle = await fs.open(parent, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
      try { await handle.sync(); } finally { await handle.close(); }
    }
    syncedDirectories.set(directory, identity);
  })();
  directoryProvision.set(directory, work);
  try { await work; } finally { directoryProvision.delete(directory); }
}

// Private spool leaves are finite regular files, never followed links. The host
// must protect parent directories; this is not same-UID producer authentication.
async function readBounded(filename, maxBytes) {
  const handle = await fs.open(filename, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > maxBytes) throw new Error('Evidence file exceeds its byte budget');
    const bytes = Buffer.alloc(stat.size);
    let offset = 0;
    while (offset < bytes.length) {
      const read = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!read.bytesRead) throw new Error('Evidence file shortened');
      offset += read.bytesRead;
    }
    if ((await handle.read(Buffer.alloc(1), 0, 1, offset)).bytesRead) throw new Error('Evidence file grew');
    return bytes;
  } finally { await handle.close(); }
}
const METADATA_LIMIT = 64 * 1024;
const RECEIPT_LIMIT = 1024 * 1024;
const STREAM_LIMIT = 64 * 1024 * 1024;

async function immutable(filename, bytes) {
  await durableDirectory(path.dirname(filename));
  let handle;
  const temporary = `${filename}.${randomUUID()}.tmp`;
  try {
    handle = await fs.open(temporary, 'wx', 0o600); await handle.writeFile(bytes); await handle.sync(); await handle.close(); handle = null;
    try { await fs.link(temporary, filename); }
    catch (error) { if (error.code !== 'EEXIST') throw error; if (!(await readBounded(filename, bytes.length)).equals(bytes)) throw new Error('Evidence operation content conflict'); }
    const directory = await fs.open(path.dirname(filename), 'r'); try { await directory.sync(); } finally { await directory.close(); }
  } finally { await handle?.close(); await fs.unlink(temporary).catch(() => {}); }
}

const metadata = stream => ({ observed_bytes: stream.observed_bytes, captured_bytes: stream.captured_bytes,
  observed_sha256: stream.observed_sha256, captured_sha256: stream.captured_sha256, complete: stream.complete, reasons: stream.reasons });

/** A bounded host spool for an injected trusted sink; retries never re-execute checks. */
export function createCheckEvidenceCapture({ root, sink, maxPendingBytes = 64 * 1024 * 1024, sinkTimeoutMs = 5000 } = {}) {
  const enabled = typeof sink === 'function';
  if (enabled && (!path.isAbsolute(root ?? '') || !Number.isSafeInteger(maxPendingBytes) || maxPendingBytes < 1 || !Number.isSafeInteger(sinkTimeoutMs) || sinkTimeoutMs < 1 || sinkTimeoutMs > 60000)) throw new TypeError('Evidence capture requires a private absolute spool, finite quota and bounded sink timeout');
  const base = enabled ? path.resolve(root) : null;
  let admission = Promise.resolve();
  const serializeAdmission = async action => {
    const previous = admission; let release;
    admission = new Promise(resolve => { release = resolve; });
    await previous;
    try { return await action(); } finally { release(); }
  };
  const sourcePath = operation => {
    if (typeof operation !== 'string' || !operation || operation.length > 1024) throw new TypeError('Invalid evidence source operation');
    return path.join(base, hash(operation));
  };
  async function usage() {
    let bytes = 0;
    for (const entry of await fs.readdir(base, { withFileTypes: true }).catch(error => { if (error.code === 'ENOENT') return []; throw error; })) {
      if (!entry.isDirectory() || !/^[a-f0-9]{64}$/.test(entry.name)) continue;
      for (const name of ['stdout.bin', 'stderr.bin', 'receipt.json', 'source.json', 'ack.json']) {
        const stat = await fs.lstat(path.join(base, entry.name, name)).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
        if (stat && !stat.isFile()) throw new Error('Evidence spool leaf must be regular');
        bytes += stat?.size ?? 0;
      }
    }
    return bytes;
  }
  const validateAck = (ack, manifest) => {
    const matches = (artifact, digest, bytes) => artifact?.artifact_id === digest && artifact.bytes === bytes && typeof artifact.locator === 'string' && artifact.locator.length > 0 &&
      /^sha256:[a-f0-9]{64}$/.test(artifact.retention_ref ?? '') && ack.retentionRefs.includes(artifact.retention_ref);
    if (ack?.status !== 'durable' || !Array.isArray(ack.retentionRefs) || ack.retentionRefs.some(ref => !/^sha256:[a-f0-9]{64}$/.test(ref)) ||
        !matches(ack.receiptArtifact, manifest.receipt_digest, manifest.receipt_bytes) || !Array.isArray(ack.outputArtifacts) ||
        !['stdout', 'stderr'].every(role => ack.outputArtifacts.some(artifact => artifact.role === role && matches(artifact, manifest.streams[role].captured_sha256, manifest.streams[role].captured_bytes))))
      throw new Error('Evidence sink did not acknowledge exact bytes and durable custody');
    const serialized = JSON.stringify(ack);
    if (Buffer.byteLength(serialized) > METADATA_LIMIT) throw new Error('Evidence acknowledgement exceeds budget');
    return JSON.parse(serialized);
  };
  async function deliver(directory) {
    const manifestBytes = await readBounded(path.join(directory, 'source.json'), METADATA_LIMIT);
    const manifest = JSON.parse(manifestBytes.toString('utf8'));
    if (manifest.schema !== 'reviewer.evidence-source/v1' || sourcePath(manifest.sourceOperation) !== directory) throw new Error('Evidence source manifest mismatch');
    const cleanup = async () => {
      // Only after all three byte artifacts have exact, retained sink ACKs.
      // A prior ACK may survive a crash before cleanup. Preserve any changed
      // residual payload instead of deleting bytes that the ACK did not cover.
      for (const [name, expected, count, limit] of [
        ['receipt.json', manifest.receipt_digest, manifest.receipt_bytes, RECEIPT_LIMIT],
        ...['stdout', 'stderr'].map(role => [`${role}.bin`, manifest.streams[role].captured_sha256, manifest.streams[role].captured_bytes, STREAM_LIMIT]),
      ]) {
        const bytes = await readBounded(path.join(directory, name), limit).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
        if (bytes && (identity(bytes) !== expected || bytes.length !== count)) throw new Error('Residual evidence payload differs from acknowledged bytes');
      }
      for (const name of ['stdout.bin', 'stderr.bin', 'receipt.json']) await fs.unlink(path.join(directory, name)).catch(error => { if (error.code !== 'ENOENT') throw error; });
      const handle = await fs.open(directory, 'r'); try { await handle.sync(); } finally { await handle.close(); }
    };
    const prior = await readBounded(path.join(directory, 'ack.json'), METADATA_LIMIT).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
    if (prior) { const ack = validateAck(JSON.parse(prior), manifest); await cleanup(); return ack; }
    const receiptBytes = await readBounded(path.join(directory, 'receipt.json'), RECEIPT_LIMIT);
    if (identity(receiptBytes) !== manifest.receipt_digest || receiptBytes.length !== manifest.receipt_bytes) throw new Error('Evidence source receipt mismatch');
    const streams = {};
    for (const role of ['stdout', 'stderr']) {
      const bytes = await readBounded(path.join(directory, `${role}.bin`), STREAM_LIMIT);
      const facts = manifest.streams[role];
      if (identity(bytes) !== facts.captured_sha256 || bytes.length !== facts.captured_bytes) throw new Error('Evidence source bytes mismatch');
      streams[role] = { ...facts, bytes };
    }
    let timer;
    const delivery = new AbortController();
    let response;
    try {
      response = await Promise.race([Promise.resolve().then(() => sink({ sourceOperation: manifest.sourceOperation, nativeReceipt: JSON.parse(receiptBytes.toString('utf8')),
        nativeReceiptBytes: Buffer.from(receiptBytes), launch: manifest.launch, streams }, { signal: delivery.signal })), new Promise((_, reject) => {
        timer = setTimeout(() => { const error = Object.assign(new Error('Evidence sink acknowledgement timed out'), { code: 'EVIDENCE_TIMEOUT' }); delivery.abort(error); reject(error); }, sinkTimeoutMs);
      })]);
    } finally { clearTimeout(timer); delivery.abort(new Error('Evidence delivery ended')); }
    const ack = validateAck(response, manifest);
    const ackBytes = Buffer.from(JSON.stringify(ack));
    await serializeAdmission(async () => {
      const existing = await readBounded(path.join(directory, 'ack.json'), METADATA_LIMIT).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
      if (!existing && await usage() + ackBytes.length > maxPendingBytes) throw Object.assign(new Error('Evidence spool quota reached'), { code: 'EVIDENCE_QUOTA' });
      await immutable(path.join(directory, 'ack.json'), ackBytes);
    });
    await cleanup();
    return ack;
  }
  return {
    enabled, root: base,
    async capture({ sourceOperation, nativeReceipt, launch, streams }) {
      if (!enabled) return { status: 'not-configured', canonical_evidence: 'unavailable' };
      const directory = sourcePath(sourceOperation);
      const receiptBytes = Buffer.from(JSON.stringify(nativeReceipt));
      const manifest = { schema: 'reviewer.evidence-source/v1', sourceOperation, receipt_digest: identity(receiptBytes), receipt_bytes: receiptBytes.length, launch,
        streams: { stdout: metadata(streams.stdout), stderr: metadata(streams.stderr) } };
      try {
        const existing = await readBounded(path.join(directory, 'source.json'), METADATA_LIMIT).then(bytes => bytes.toString('utf8')).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
        if (existing && existing !== JSON.stringify(manifest)) throw new Error('Evidence source operation content conflict');
        if (existing && await fs.stat(path.join(directory, 'ack.json')).catch(() => null)) {
          return { status: 'durable', canonical_evidence: 'not-admitted', source_operation: sourceOperation, acknowledgement: await deliver(directory) };
        }
        await serializeAdmission(async () => {
          const entries = [
            ['stdout.bin', streams.stdout.bytes, STREAM_LIMIT], ['stderr.bin', streams.stderr.bytes, STREAM_LIMIT],
            ['receipt.json', receiptBytes, RECEIPT_LIMIT], ['source.json', Buffer.from(JSON.stringify(manifest)), METADATA_LIMIT],
          ];
          let additional = 0;
          for (const [name, bytes, limit] of entries) {
            if (!(bytes instanceof Uint8Array) || bytes.length > limit) throw new Error('Evidence source exceeds byte budget');
            const existing = await readBounded(path.join(directory, name), limit).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
            if (existing && !existing.equals(bytes)) throw new Error('Evidence source operation content conflict');
            if (!existing) additional += bytes.length;
          }
          // Existing partial directories are normal after interruption; they
          // reserve only the bytes actually present and never bypass quota.
          if (await usage() + additional > maxPendingBytes)
            throw Object.assign(new Error('Evidence spool quota reached'), { code: 'EVIDENCE_QUOTA' });
          for (const [name, bytes] of entries) await immutable(path.join(directory, name), bytes);
        });
        const acknowledgement = await deliver(directory);
        return { status: 'durable', canonical_evidence: 'not-admitted', source_operation: sourceOperation, acknowledgement };
      } catch (error) {
        return { status: 'unavailable', canonical_evidence: 'unavailable', source_operation: sourceOperation,
          reason: error?.code === 'EVIDENCE_QUOTA' ? 'spool-quota' : error?.code === 'EVIDENCE_TIMEOUT' ? 'sink-timeout' : 'capture-or-sink-failed',
          source_retained: !!(await fs.stat(path.join(directory, 'source.json')).catch(() => null)) };
      }
    },
    async retry(sourceOperation) {
      if (!enabled) return { status: 'not-configured', canonical_evidence: 'unavailable' };
      const acknowledgement = await deliver(sourcePath(sourceOperation));
      return { status: 'durable', canonical_evidence: 'not-admitted', source_operation: sourceOperation, acknowledgement };
    },
  };
}
