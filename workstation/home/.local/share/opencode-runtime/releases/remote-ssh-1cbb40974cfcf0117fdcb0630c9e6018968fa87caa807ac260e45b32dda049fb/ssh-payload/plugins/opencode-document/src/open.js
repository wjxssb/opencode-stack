// Path safety + verified document open (plan §4.7).
//
//   requested path (relative -> resolved against locationDir)
//   -> isSecretPath(requested)  AND  isSecretPath(realpath)
//   -> realpath -> /proc /sys /dev rejected -> must be a regular file
//   -> open(O_RDONLY|O_NOFOLLOW) on the realpath -> fstat on the fd
//   -> size cap (default 200 MB; checked from the fd stat, before any read)
//
// The fd is the single trusted byte source: routeDocument stages from it,
// and every secondary pass (format sniff, office structure, rendering) opens
// a fresh O_NOFOLLOW fd on the same validated realpath.
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import { DocError } from './util.js';

const HOME = os.homedir();
export const DEFAULT_MAX_BYTES = 200 * 1024 * 1024;

// Secret-path rules — behaviorally identical to
// current/plugins/safety-guard/server.js isSecretPath() (tests/open.test.js
// pins the rule table and cross-checks the real implementation when it is
// present on this host).
export function isSecretPath(rawPath) {
  if (!rawPath || typeof rawPath !== 'string') return false;
  const clean = rawPath.trim().replace(/^['"]|['"]$/g, '');
  const norm = path.resolve(clean.replace(/^~(?=$|\/)/, HOME)).replace(/\\/g, '/');
  const base = path.posix.basename(norm);

  if (/\.(?:example|sample|template|test|dist)$/i.test(base)) return false;
  if (/(?:^|\/)(?:fixtures|tests?|__tests__|examples?|docs?)\//i.test(norm)) return false;

  if (/(?:^|\/)\.ssh\/(?:id_[a-zA-Z0-9_.-]+|[^/\s]+_key)(?:\.|$)/i.test(norm) && !norm.endsWith('.pub')) return true;
  if (/(?:^|\/)\.gnupg\/private-keys-v1\.d(?:\/|$)/i.test(norm)) return true;
  if (/(?:^|\/)\.aws\/credentials(?:\/|$)/i.test(norm)) return true;
  if (/(?:^|\/)\.config\/gcloud\/.*credentials.*/i.test(norm)) return true;
  if (/(?:^|\/)(?:\.netrc|\.git-credentials|\.pypirc)$/i.test(norm)) return true;
  if (/(?:^|\/)opencode\/(?:auth|mcp-auth)\.json$/i.test(norm)) return true;
  if (/(?:^|\/)\.docker\/config\.json$/i.test(norm)) return true;
  if (/\.(?:pem|key)$/i.test(base)) return true;
  if (/^\.env(?:\.(?:local|production|prod|secret))?$/i.test(base)) return true;
  return false;
}

const FORBIDDEN_ROOTS = ['/proc', '/sys', '/dev'];

function forbiddenRoot(p) {
  for (const r of FORBIDDEN_ROOTS) {
    if (p === r || p.startsWith(r + '/')) return r;
  }
  return null;
}

function kindOf(st) {
  if (st.isDirectory()) return 'directory';
  if (st.isFIFO()) return 'fifo';
  if (st.isSocket()) return 'socket';
  if (st.isBlockDevice()) return 'block-device';
  if (st.isCharacterDevice()) return 'character-device';
  return 'symlink-resolved-non-file';
}

/**
 * Validate + open a document for reading.
 * @param {string} requested  user-provided path (absolute or relative)
 * @param {object} [opts]
 * @param {string} [opts.locationDir]  directory relative paths resolve against
 * @param {number} [opts.maxBytes]     size cap (default 200 MB)
 * @returns {Promise<{fd:number, st:object, realpath:string, filename:string}>}
 */
export async function openDocument(requested, { locationDir = process.cwd(), maxBytes = DEFAULT_MAX_BYTES } = {}) {
  if (typeof requested !== 'string' || !requested.trim()) {
    throw new DocError('NOT_FOUND', 'path is required');
  }
  const raw = requested.trim();
  const withHome = raw.replace(/^~(?=$|\/)/, HOME);
  if (isSecretPath(withHome)) {
    throw new DocError('SECRET_PATH', `secret path is not readable: ${path.basename(withHome)}`);
  }
  const abs = path.isAbsolute(withHome) ? withHome : path.resolve(locationDir, withHome);
  let realpath;
  try {
    realpath = await fsp.realpath(abs);
  } catch (err) {
    if (err.code === 'ENOENT') throw new DocError('NOT_FOUND', `file does not exist: ${abs}`);
    throw new DocError('UNREADABLE', `cannot resolve path: ${String(err.message).slice(0, 200)}`);
  }
  if (isSecretPath(realpath)) {
    throw new DocError('SECRET_PATH', `secret path is not readable: ${path.basename(realpath)}`);
  }
  const forbidden = forbiddenRoot(realpath);
  if (forbidden) {
    throw new DocError('NOT_REGULAR', `path under ${forbidden} is not a document`);
  }
  let st;
  try {
    st = await fsp.stat(realpath);
  } catch (err) {
    throw new DocError('UNREADABLE', `cannot stat: ${String(err.message).slice(0, 200)}`);
  }
  if (!st.isFile()) {
    throw new DocError('NOT_REGULAR', `not a regular file (${kindOf(st)}): ${realpath}`);
  }
  let fd;
  try {
    fd = await fsp.open(realpath, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  } catch (err) {
    throw new DocError('UNREADABLE', `cannot open: ${String(err.message).slice(0, 200)}`);
  }
  try {
    st = await fd.stat();
  } catch (err) {
    await fd.close().catch(() => {});
    throw new DocError('UNREADABLE', `cannot fstat: ${String(err.message).slice(0, 200)}`);
  }
  if (!st.isFile()) {
    await fd.close().catch(() => {});
    throw new DocError('NOT_REGULAR', `not a regular file (${kindOf(st)}): ${realpath}`);
  }
  if (st.size > maxBytes) {
    await fd.close().catch(() => {});
    throw new DocError('TOO_LARGE', `${st.size} bytes exceeds limit ${maxBytes}`);
  }
  return { fd, st, realpath, filename: path.basename(realpath) };
}

// Fresh read-only fd on an already-validated realpath (secondary passes:
// format sniff, office structure, rendering).
export async function openRealpath(realpath) {
  const fd = await fsp.open(realpath, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  const st = await fd.stat();
  if (!st.isFile()) {
    await fd.close().catch(() => {});
    throw new DocError('NOT_REGULAR', `not a regular file: ${realpath}`);
  }
  return { fd, st };
}
