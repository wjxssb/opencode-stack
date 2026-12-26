// Content-addressed store (CAS) for opaque bytes.
// Migration boundary: the facade talks to put/get/has; the backing layout can
// be swapped (e.g. for the Trace CAS) without touching callers.
import fs from 'node:fs/promises';
import path from 'node:path';
import { sha256Bytes, mkdirp, atomicWriteFile } from './util.js';

export class CasStore {
  constructor(root) {
    this.root = root;
  }

  _p(sha256) {
    if (!/^[0-9a-f]{64}$/.test(sha256)) throw new Error(`bad sha256: ${sha256}`);
    return path.join(this.root, `${sha256.slice(0, 2)}`, `${sha256.slice(2, 4)}`, sha256);
  }

  async put(data) {
    const sha = sha256Bytes(Buffer.isBuffer(data) ? data : Buffer.from(data));
    const target = this._p(sha);
    if (await this.has(sha)) return sha;
    await atomicWriteFile(target, Buffer.isBuffer(data) ? data : Buffer.from(data));
    return sha;
  }

  async get(sha256) {
    try {
      return await fs.readFile(this._p(sha256));
    } catch {
      return null;
    }
  }

  async has(sha256) {
    try {
      await fs.access(this._p(sha256));
      return true;
    } catch {
      return false;
    }
  }

  path(sha256) {
    return this._p(sha256);
  }
}
