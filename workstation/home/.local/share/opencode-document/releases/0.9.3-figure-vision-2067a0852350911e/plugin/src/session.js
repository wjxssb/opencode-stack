// DocSession (v2): one opened, validated document for the duration of a
// tool call or a background task.
//
// sha256(): from the path index when (realpath, dev, ino, size, mtime,
//   ctime) is unchanged since the bytes were last hashed — no read at all;
//   otherwise stage() computes it from the staged copy.
// stage(): copies the bytes once from the validated O_NOFOLLOW fd into the
//   session's job scratch (the sandbox only ever sees that copy) and hashes
//   them in the same pass. Called only when some work needs the bytes, so a
//   fully cached read never copies or hashes the file.
// close(): closes the fd if it was never consumed and removes the scratch.
import { stageInput, cleanupJob } from './runner.js';
import { lookupPathIndex, recordPathIndex } from './cache.js';
import { jobPaths } from './paths.js';
import { DocError, checkCancelled } from './util.js';

export class DocSession {
  /**
   * @param {object} prepared  openDocument()+detectFormat() result: {fd, st, realpath, filename, format}
   * @param {object} [o] {jobId, progress, expectSha256}
   */
  constructor(prepared, o = {}) {
    this.prepared = prepared;
    this.format = prepared.format;
    this.filename = prepared.filename;
    this.realpath = prepared.realpath;
    this.st = prepared.st;
    this.jobId = o.jobId ?? `doc-${Date.now().toString(36)}-${Math.random().toString(16).slice(2, 6)}`;
    this.progress = typeof o.progress === 'function' ? o.progress : () => {};
    this.expectSha256 = o.expectSha256 ?? null;
    this.signal = o.signal;
    this.warnings = [];
    this._sha = null;
    this._stage = null;
    this._fdConsumed = false;
  }

  get ext() { return `.${this.format.ext}`; }

  async sha256() {
    checkCancelled(this.signal);
    if (this._sha) return this._sha;
    const hit = await lookupPathIndex(this.realpath, this.st);
    if (hit?.sha256) {
      this._sha = hit.sha256;
      return this._sha;
    }
    await this.stage();
    return this._sha;
  }

  /** @returns {Promise<{work: string, staged: string, bytes: number, sha256: string}>} */
  stage() {
    checkCancelled(this.signal);
    if (!this._stage) this._stage = this._doStage();
    return this._stage;
  }

  async _doStage() {
    this.progress('staging input');
    this._fdConsumed = true;
    const info = await stageInput(this.jobId, this.prepared.fd, this.ext);
    if (info.bytes !== this.st.size) {
      throw new DocError('UNREADABLE', 'file changed between validation and staging');
    }
    if (this._sha && this._sha !== info.sha256) {
      this.warnings.push('path-index hash mismatch; using staged-bytes hash');
    }
    if (this.expectSha256 && info.sha256 !== this.expectSha256) {
      throw new DocError('UNREADABLE', 'file content changed since the task started');
    }
    this._sha = info.sha256;
    await recordPathIndex(this.realpath, { ...this.st, size: info.bytes }, info.sha256, { filename: this.filename });
    return { ...info, work: jobPaths(this.jobId).work };
  }

  get staged() { return this._stage != null; }

  async close() {
    if (!this._fdConsumed) {
      try { await this.prepared.fd.close(); } catch { /* already closed */ }
    }
    await cleanupJob(this.jobId).catch(() => {});
  }
}
