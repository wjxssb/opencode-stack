// Read only preselected protected source files; no caller-selected paths or
// producer authority. Host composition must first observe the exact completed
// guardian/check and protect this root from every model-capable process.
import { constants, openSync, closeSync, fstatSync, readSync } from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { ReviewerEvidenceError } from './evidence-producer.js';
const digest = bytes => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
const fail = message => { throw new ReviewerEvidenceError('REVIEWER_SOURCE_UNAVAILABLE', message); };
function directory(root) {
  if (typeof root !== 'string' || !path.isAbsolute(root) || path.normalize(root) !== root || root.includes('\0')) fail('A canonical protected source root is required');
  let fd = openSync('/', constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try {
    for (const part of root.split('/').filter(Boolean)) {
      const next = openSync(`/proc/self/fd/${fd}/${part}`, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
      closeSync(fd); fd = next;
    }
    const st = fstatSync(fd);
    if (!st.isDirectory() || st.uid !== process.getuid() || (st.mode & 0o077)) fail('Source root must be private and host-owned');
    return fd;
  } catch (error) { closeSync(fd); throw error; }
}
function read(fd, name, maximum) {
  if (!/^[a-zA-Z0-9_.-]{1,128}$/.test(name) || name === '.' || name === '..' || !Number.isSafeInteger(maximum) || maximum < 0 || maximum > 64 * 1024 * 1024) fail('A fixed bounded source leaf is required');
  const file = openSync(`/proc/self/fd/${fd}/${name}`, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const before = fstatSync(file);
    if (!before.isFile() || before.uid !== process.getuid() || before.nlink !== 1 || (before.mode & 0o077) || before.size > maximum) fail('Source leaf is not private, finite and unaliased');
    const bytes = Buffer.alloc(before.size); let offset = 0;
    while (offset < bytes.length) { const n = readSync(file, bytes, offset, bytes.length - offset, offset); if (!n) fail('Source shortened during read'); offset += n; }
    if (readSync(file, Buffer.alloc(1), 0, 1, offset)) fail('Source grew during read');
    const after = fstatSync(file);
    if (['ino', 'dev', 'size', 'mtimeMs', 'ctimeMs', 'nlink'].some(key => after[key] !== before[key])) fail('Source identity changed during read');
    return bytes;
  } finally { closeSync(file); }
}
export function readProtectedReviewResult({ directory: root, file = 'stdout.log', maxBytes = 1024 * 1024, expectedDigest } = {}) {
  const fd = directory(root);
  try {
    const bytes = read(fd, file, maxBytes);
    if (expectedDigest !== undefined && digest(bytes) !== expectedDigest) fail('Source result differs from its protected observation');
    return bytes;
  } finally { closeSync(fd); }
}
export function readProtectedCheckSource({ root, sourceOperation } = {}) {
  if (typeof sourceOperation !== 'string' || !sourceOperation || sourceOperation.length > 1024) fail('Exact check source operation required');
  const rootFD = directory(root); let fd;
  try {
    const leaf = createHash('sha256').update(sourceOperation).digest('hex');
    fd = openSync(`/proc/self/fd/${rootFD}/${leaf}`, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
    const info = fstatSync(fd);
    if (info.uid !== process.getuid() || (info.mode & 0o077)) fail('Check source directory is not protected');
    const manifest = JSON.parse(read(fd, 'source.json', 64 * 1024));
    if (manifest.schema !== 'reviewer.evidence-source/v1' || manifest.sourceOperation !== sourceOperation) fail('Check source identity mismatch');
    const nativeReceiptBytes = read(fd, 'receipt.json', 1024 * 1024);
    if (nativeReceiptBytes.length !== manifest.receipt_bytes || digest(nativeReceiptBytes) !== manifest.receipt_digest) fail('Check receipt bytes mismatch');
    const streams = {};
    for (const role of ['stdout', 'stderr']) {
      const bytes = read(fd, `${role}.bin`, 64 * 1024 * 1024), facts = manifest.streams?.[role];
      if (bytes.length !== facts?.captured_bytes || digest(bytes) !== facts?.captured_sha256) fail('Check stream bytes mismatch');
      streams[role] = { ...facts, bytes };
    }
    return { sourceOperation, nativeReceiptBytes, nativeReceipt: JSON.parse(nativeReceiptBytes), launch: manifest.launch, streams };
  } finally { if (fd !== undefined) closeSync(fd); closeSync(rootFD); }
}
