// @bun
// src/capture-worker.js
import { parentPort, workerData } from "worker_threads";

// src/store.js
import * as fs5 from "fs/promises";
import { watch, constants as constants2 } from "fs";
import path5 from "path";
import os from "os";

// src/util.js
import { createHash, randomUUID } from "crypto";
import * as fs from "fs/promises";
import { constants } from "fs";
import path from "path";
var syncTimes = { file: [], directory: [] };
var syncCounts = { file: 0, directory: 0 };
var distribution = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  const at = (p) => sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))] : null;
  return { samples: sorted.length, p50: at(0.5), p95: at(0.95), p99: at(0.99) };
};
var storageTiming = () => ({
  file_fsync: { count: syncCounts.file, ...distribution(syncTimes.file) },
  directory_fsync: { count: syncCounts.directory, ...distribution(syncTimes.directory) },
  unit: "ms",
  scope: "util.atomic calls in this process, last 512 successful syncs per kind; excludes lock and admission-link syncs"
});
async function sync(handle, kind) {
  const started = performance.now();
  await handle.sync();
  syncCounts[kind]++;
  syncTimes[kind].push(performance.now() - started);
  if (syncTimes[kind].length > 512)
    syncTimes[kind].shift();
}
function stable(value) {
  const visit = (v) => {
    if (v === undefined)
      return null;
    if (v === null || typeof v !== "object")
      return v;
    if (v instanceof Error)
      return { name: v.name, message: v.message };
    if (Array.isArray(v))
      return v.map(visit);
    return Object.fromEntries(Object.keys(v).sort().filter((k) => v[k] !== undefined).map((k) => [k, visit(v[k])]));
  };
  return JSON.stringify(visit(value));
}
var hash = (value) => createHash("sha256").update(value).digest("hex");
var refPattern = /^(evt|blob)_[a-f0-9]{64}$/;
async function canonical(filename) {
  const absolute = path.resolve(filename);
  try {
    return await fs.realpath(absolute);
  } catch (error) {
    if (error.code !== "ENOENT")
      throw error;
    const parent = path.dirname(absolute);
    if (parent === absolute)
      return absolute;
    return path.join(await canonical(parent), path.basename(absolute));
  }
}
var durableDirectories = new Map;
var directoryProvision = new Map;
async function durableMkdir(directory) {
  directory = path.resolve(directory);
  if (directoryProvision.has(directory))
    return directoryProvision.get(directory);
  const work = (async () => {
    const prior = await fs.stat(directory).catch((error) => {
      if (error.code === "ENOENT")
        return null;
      throw error;
    });
    const key = prior && `${prior.dev}:${prior.ino}`;
    if (prior && !prior.isDirectory())
      throw new Error("Durable directory is not a directory");
    if (key && durableDirectories.get(directory) === key)
      return;
    const parent = path.dirname(directory);
    if (parent !== directory)
      await durableMkdir(parent);
    await fs.mkdir(directory, { mode: 448 }).catch((error) => {
      if (error.code !== "EEXIST")
        throw error;
    });
    const handle = await fs.open(directory, "r");
    let identity;
    try {
      const stat = await handle.stat();
      if (!stat.isDirectory())
        throw new Error("Durable directory changed");
      identity = `${stat.dev}:${stat.ino}`;
      await sync(handle, "directory");
    } finally {
      await handle.close();
    }
    if (parent !== directory) {
      const parentHandle = await fs.open(parent, "r");
      try {
        await sync(parentHandle, "directory");
      } finally {
        await parentHandle.close();
      }
    }
    durableDirectories.set(directory, identity);
  })();
  directoryProvision.set(directory, work);
  try {
    await work;
  } finally {
    directoryProvision.delete(directory);
  }
}
async function readBoundedFile(filename, maxBytes, expectedBytes) {
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 0)
    throw new Error("Invalid bounded file read");
  const handle = await fs.open(filename, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const stat = await handle.stat();
    const mismatch = () => Object.assign(new Error("Evidence file size mismatch"), { code: "ARTIFACT_MISMATCH" });
    if (!stat.isFile() || stat.size > maxBytes || expectedBytes !== undefined && stat.size !== expectedBytes)
      throw mismatch();
    const bytes = Buffer.alloc(stat.size);
    let offset = 0;
    while (offset < bytes.length) {
      const read = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!read.bytesRead)
        throw mismatch();
      offset += read.bytesRead;
    }
    if ((await handle.read(Buffer.alloc(1), 0, 1, offset)).bytesRead)
      throw mismatch();
    return bytes;
  } finally {
    await handle.close();
  }
}
async function atomic(filename, data, immutable = false) {
  await durableMkdir(path.dirname(filename));
  const temporary = `${filename}.${randomUUID()}.tmp`;
  let handle;
  try {
    handle = await fs.open(temporary, "wx", 384);
    await handle.writeFile(data);
    await sync(handle, "file");
    await handle.close();
    handle = null;
    if (immutable) {
      try {
        await fs.link(temporary, filename);
      } catch (error) {
        if (error.code !== "EEXIST")
          throw error;
        if (!Buffer.from(data).equals(await readBoundedFile(filename, Buffer.byteLength(data))))
          throw new Error("Immutable content mismatch");
      }
    } else
      await fs.rename(temporary, filename);
    const dir = await fs.open(path.dirname(filename), "r");
    try {
      await sync(dir, "directory");
    } finally {
      await dir.close();
    }
  } finally {
    await handle?.close();
    await fs.unlink(temporary).catch(() => {});
  }
}

// src/sequence.js
import path2 from "path";
import * as fs2 from "fs/promises";
var LOCK_RETRIES = 40;
var LOCK_RETRY_MS = 5;
var localLocks = new Map;

class SequenceAllocator {
  constructor(dir) {
    this.dir = dir;
  }
  statePath(sessionID) {
    return path2.join(this.dir, `${hash(sessionID)}.state`);
  }
  lockPath(sessionID) {
    return path2.join(this.dir, `${hash(sessionID)}.lock`);
  }
  async withLock(sessionID, fn) {
    const key = this.lockPath(sessionID);
    const prior = localLocks.get(key) ?? Promise.resolve();
    let release;
    const done = new Promise((resolve) => {
      release = resolve;
    });
    localLocks.set(key, done);
    await prior;
    try {
      return await this.withDiskLock(sessionID, fn);
    } finally {
      release();
      if (localLocks.get(key) === done)
        localLocks.delete(key);
    }
  }
  async withDiskLock(sessionID, fn) {
    await fs2.mkdir(this.dir, { recursive: true, mode: 448 });
    const lockPath = this.lockPath(sessionID);
    let handle = null;
    for (let i = 0;i < LOCK_RETRIES && !handle; i++) {
      try {
        handle = await fs2.open(lockPath, "wx", 384);
        const stat = await fs2.readFile("/proc/self/stat", "utf8");
        const boot = (await fs2.readFile("/proc/sys/kernel/random/boot_id", "utf8")).trim();
        await handle.writeFile(stable({ pid: process.pid, start: stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19], boot }));
        await handle.sync();
      } catch (error) {
        if (handle) {
          await handle.close().catch(() => {});
          handle = null;
          await fs2.unlink(lockPath).catch(() => {});
        }
        if (error?.code !== "EEXIST")
          throw error;
        let recoveryHandle;
        try {
          recoveryHandle = await fs2.open(`${lockPath}.recovery`, "wx", 384);
          const original = await fs2.readFile(lockPath, "utf8");
          const owner = JSON.parse(original);
          if (!Number.isInteger(owner.pid) || !owner.start || !owner.boot)
            throw new Error("unknown lock owner");
          let dead = false;
          try {
            const stat = await fs2.readFile(`/proc/${owner.pid}/stat`, "utf8");
            const boot = (await fs2.readFile("/proc/sys/kernel/random/boot_id", "utf8")).trim();
            dead = owner.start !== stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] || owner.boot !== boot;
          } catch (probe) {
            if (probe.code === "ENOENT")
              dead = true;
          }
          if (dead && await fs2.readFile(lockPath, "utf8") === original) {
            await fs2.unlink(lockPath).catch(() => {});
            continue;
          }
        } catch {} finally {
          if (recoveryHandle) {
            await recoveryHandle.close().catch(() => {});
            await fs2.unlink(`${lockPath}.recovery`).catch(() => {});
          }
        }
        await new Promise((resolve) => setTimeout(resolve, LOCK_RETRY_MS + Math.floor(Math.random() * 4)));
      }
    }
    if (!handle)
      throw new Error(`sequence lock timeout for session ${String(sessionID).slice(0, 40)}`);
    try {
      return await fn();
    } finally {
      await handle.close().catch(() => {});
      await fs2.unlink(lockPath).catch(() => {});
    }
  }
  async readState(sessionID) {
    try {
      return JSON.parse(await fs2.readFile(this.statePath(sessionID), "utf8"));
    } catch (error) {
      if (error?.code === "ENOENT")
        return { seq: 0, last_ref: null };
      throw error;
    }
  }
  async allocate(sessionID, build) {
    return this.withLock(sessionID, async () => {
      const state = await this.readState(sessionID);
      const seq = (Number(state?.seq) || 0) + 1;
      const previous = state?.last_ref ?? null;
      const built = await build(seq, previous);
      const ref = typeof built === "string" ? built : built.ref;
      await atomic(this.statePath(sessionID), stable({ seq, last_ref: ref }));
      return { seq, previous_event_ref: previous, ref, body: typeof built === "string" ? null : built.body };
    });
  }
  async watermark(sessionID) {
    const state = await this.readState(sessionID);
    return { seq: Number(state?.seq) || 0, last_ref: state?.last_ref ?? null };
  }
}

// src/coverage.js
class CoverageTracker {
  constructor(store) {
    this.store = store;
    this.markers = new Map;
    this.pending = new Set;
    this.retryQueue = [];
    this.lastSeq = new Map;
    this.observedSequences = new Map;
    this.sequenceChecks = new Map;
    this.seeding = true;
    this.counters = { dropped_total: 0, missed_watcher_total: 0 };
  }
  key(session, from, to, reason) {
    return `${session}:${from}:${to}:${reason}`;
  }
  noteGap({ session = null, from_seq = null, to_seq = null, reason, component = null }) {
    to_seq = to_seq ?? from_seq;
    const k = this.key(session, from_seq, to_seq, reason);
    const existing = this.markers.get(k);
    if (existing)
      return existing;
    const entry = {
      session,
      ranges: from_seq == null ? [] : [{ from: from_seq, to: to_seq }],
      reason,
      component,
      status: "pending_write",
      observed_at: Date.now()
    };
    this.markers.set(k, entry);
    this.#writeMarker(entry, k, null);
    return entry;
  }
  #markerPayload(entry, k, extra) {
    return {
      session: entry.session,
      reason: entry.reason,
      component: entry.component,
      status: "detected",
      ranges: entry.ranges.map((r) => ({ ...r })),
      unresolved_count: entry.ranges.reduce((n, r) => n + (r.to - r.from + 1), 0),
      observed_at: Date.now(),
      marker_key: k,
      semantics: "coverage evidence: known capture discontinuity as remaining ranges; partial recovery shrinks ranges; originals never rewritten",
      ...extra ?? {}
    };
  }
  #writeMarker(entry, k, extra) {
    const write = this.store.recordGap({ sessionID: entry.session }, this.#markerPayload(entry, k, extra), { session: entry.session ?? undefined }).then((event) => {
      entry.marker_ref = event.ref;
      if (entry.status === "pending_write")
        entry.status = "detected";
    }).catch(() => {
      entry.status = "pending_write";
      if (!this.retryQueue.includes(entry))
        this.retryQueue.push(entry);
    });
    this.pending.add(write);
    write.finally(() => this.pending.delete(write)).catch(() => {});
    return write;
  }
  async flushPending(attempts = 3) {
    for (let i = 0;i <= attempts; i++) {
      while (this.pending.size)
        await Promise.allSettled([...this.pending]);
      if (!this.retryQueue.length)
        return;
      const batch = this.retryQueue.splice(0);
      for (const entry of batch) {
        const k = this.key(entry.session, entry.ranges[0]?.from ?? null, entry.ranges.at(-1)?.to ?? null, entry.reason);
        if (this.markers.get(k)?.status === "detected")
          continue;
        await this.#writeMarker(entry, k, null).catch(() => {});
      }
      while (this.pending.size)
        await Promise.allSettled([...this.pending]);
    }
  }
  async noteReconciled(session, seq, awaited = true) {
    let first = null;
    for (const [k, entry] of this.markers) {
      if (entry.session !== session || !entry.ranges.length)
        continue;
      const idx = entry.ranges.findIndex((r) => seq >= r.from && seq <= r.to);
      if (idx < 0)
        continue;
      const range = entry.ranges[idx];
      const before = { ...range };
      if (seq === range.from && seq === range.to)
        entry.ranges.splice(idx, 1);
      else if (seq === range.from)
        range.from = seq + 1;
      else if (seq === range.to)
        range.to = seq - 1;
      else
        entry.ranges.splice(idx, 1, { from: range.from, to: seq - 1 }, { from: seq + 1, to: range.to });
      entry.status = entry.ranges.length ? "partially_reconciled" : "reconciled";
      const reconciledAll = entry.status === "reconciled";
      const write = this.store.record("trace.capture_gap", { sessionID: session }, {
        session,
        reason: entry.reason,
        component: entry.component,
        status: reconciledAll ? "reconciled" : "partially_reconciled",
        reconciles_seq: seq,
        recovered_range: before,
        remaining: entry.ranges.map((r) => ({ ...r })),
        marker_key: k,
        reconciles_marker: entry.marker_ref ?? null,
        observed_at: Date.now(),
        semantics: "reconciliation shrinks the remaining ranges; the original detected marker is preserved (forensic chronology)"
      }, { session }).then((event) => {
        entry.last_followup_ref = event.ref;
        return event;
      }).catch(() => {});
      if (awaited)
        await write.catch(() => {});
      else {
        this.pending.add(write);
        write.finally(() => this.pending.delete(write)).catch(() => {});
      }
      first ??= entry;
    }
    return first;
  }
  checkSequenceGap(session, from, to) {
    this.sequenceChecks.set(session, (this.sequenceChecks.get(session) ?? 0) + 1);
    const check = (async () => {
      let start = null;
      for (let seq = from;seq <= to; seq++) {
        const known = this.observedSequences.get(session)?.has(seq) || await this.store.admissions?.hasSequence(session, seq);
        if (!known && !this.observedSequences.get(session)?.has(seq))
          start ??= seq;
        else if (start !== null) {
          this.noteGap({ session, from_seq: start, to_seq: seq - 1, reason: "capture_gap", component: "sequence" });
          start = null;
        }
      }
      if (start !== null)
        this.noteGap({ session, from_seq: start, to_seq: to, reason: "capture_gap", component: "sequence" });
    })().catch((error) => this.store.warning("sequence_coverage", error));
    this.pending.add(check);
    check.finally(() => {
      this.pending.delete(check);
      const left = (this.sequenceChecks.get(session) ?? 1) - 1;
      if (left)
        this.sequenceChecks.set(session, left);
      else
        this.sequenceChecks.delete(session);
    }).catch(() => {});
  }
  ingestSeq(session, seq, type) {
    if (seq == null || !session)
      return;
    if (!this.observedSequences.has(session))
      this.observedSequences.set(session, new Set);
    this.observedSequences.get(session).add(seq);
    if (this.seeding)
      return;
    const last = this.lastSeq.get(session);
    const isMarker = type === "trace.capture_gap";
    if (last != null) {
      if (seq > last + 1 && !isMarker)
        this.checkSequenceGap(session, last + 1, seq - 1);
      else if (seq <= last && !isMarker)
        this.noteReconciled(session, seq, false);
    }
    if (seq > (this.lastSeq.get(session) ?? 0))
      this.lastSeq.set(session, seq);
  }
  async rebuild() {
    for (const entry of this.store.index.values()) {
      if (entry.seq != null && entry.sessionID) {
        if (entry.seq > (this.lastSeq.get(entry.sessionID) ?? 0))
          this.lastSeq.set(entry.sessionID, entry.seq);
      }
    }
    const followups = [];
    for (const entry of this.store.findEntriesAll({ type: "trace.capture_gap" })) {
      try {
        const data = JSON.parse((await this.store.readBlob(entry.payloadRef)).toString());
        const k = this.key(data.session, data.ranges?.[0]?.from ?? data.from_seq ?? null, data.ranges?.at(-1)?.to ?? data.to_seq ?? null, data.reason);
        if (data.status === "reconciled" || data.status === "partially_reconciled") {
          followups.push({ data, entry });
          continue;
        }
        if (!this.markers.has(k)) {
          const ranges = Array.isArray(data.ranges) && data.ranges.length ? data.ranges.map((r) => ({ ...r })) : data.from_seq != null ? [{ from: data.from_seq, to: data.to_seq ?? data.from_seq }] : [];
          this.markers.set(k, {
            session: data.session,
            ranges,
            reason: data.reason,
            component: data.component,
            status: "detected",
            marker_ref: entry.ref,
            observed_at: data.observed_at
          });
        }
      } catch {}
    }
    followups.sort((a, b) => (a.entry.seq ?? 0) - (b.entry.seq ?? 0) || (a.entry.at ?? 0) - (b.entry.at ?? 0));
    for (const { data } of followups) {
      let target = null;
      if (data.reconciles_marker) {
        target = [...this.markers.values()].find((m) => m.marker_ref === data.reconciles_marker) ?? null;
      }
      if (!target && data.marker_key)
        target = this.markers.get(data.marker_key) ?? null;
      if (!target)
        continue;
      if (Array.isArray(data.remaining))
        target.ranges = data.remaining.map((r) => ({ ...r }));
      target.status = target.ranges.length ? "partially_reconciled" : "reconciled";
    }
    this.seeding = false;
  }
  async reconcileWatcherGaps() {
    for (const [k, entry] of this.markers) {
      if (entry.reason !== "watcher_gap" || entry.status === "reconciled" || entry.ranges.length)
        continue;
      entry.status = "reconciled";
      try {
        const event = await this.store.record("trace.capture_gap", { sessionID: null }, {
          session: null,
          reason: entry.reason,
          component: entry.component,
          status: "reconciled",
          ranges: [],
          reconciles_marker: entry.marker_ref ?? null,
          observed_at: Date.now(),
          semantics: "full directory scan imported all unseen events; watcher loss fully recovered (original preserved)"
        });
        entry.last_followup_ref = event.ref ?? null;
      } catch {
        entry.status = "detected";
      }
    }
  }
  statusFor(session) {
    const summarize = (list) => {
      let known_gaps = 0, pending = 0, partial = 0, unresolved_seqs = 0;
      for (const m of list) {
        const unresolved = m.ranges.reduce((n, r) => n + (r.to - r.from + 1), 0);
        if (m.status === "pending_write")
          pending++;
        else if (m.ranges.length) {
          known_gaps++;
          unresolved_seqs += unresolved;
          if (m.status === "partially_reconciled")
            partial++;
        } else if (m.status === "detected") {
          known_gaps++;
          unresolved_seqs += 0;
        }
      }
      return { known_gaps, pending_writes: pending, partially_reconciled: partial, unresolved_seqs };
    };
    const own = [...this.markers.values()].filter((m) => m.session === session);
    const external = [...this.markers.values()].filter((m) => m.session !== session);
    const ownSum = summarize(own), extSum = summarize(external);
    ownSum.pending_sequence_checks = this.sequenceChecks.get(session) ?? 0;
    extSum.pending_sequence_checks = [...this.sequenceChecks].reduce((n, [sid, count]) => n + (sid === session ? 0 : count), 0);
    const ownBad = ownSum.known_gaps + ownSum.pending_writes + ownSum.pending_sequence_checks > 0;
    const extBad = extSum.known_gaps + extSum.pending_writes + extSum.pending_sequence_checks > 0;
    return {
      session,
      session_coverage: { status: ownBad ? "incomplete" : "complete", ...ownSum },
      workspace_global: {
        status: extBad ? "incomplete" : "complete",
        ...extSum,
        dropped_total: this.counters.dropped_total,
        missed_watcher_total: this.counters.missed_watcher_total
      },
      status: ownBad || extBad ? "incomplete" : "complete",
      meaning: "session_coverage is scoped to the queried session; workspace_global covers every known loss not scoped to it (other sessions + observer losses). incomplete means absence is NOT established."
    };
  }
  status() {
    let known = 0;
    let pending = 0;
    for (const m of this.markers.values()) {
      if (m.status === "pending_write")
        pending++;
      else if (m.ranges.length || m.status === "detected")
        known++;
    }
    return {
      status: known + pending + this.sequenceChecks.size > 0 ? "incomplete" : "complete",
      known_gaps: known,
      pending_writes: pending,
      pending_sequence_checks: [...this.sequenceChecks.values()].reduce((a, b) => a + b, 0),
      dropped_total: this.counters.dropped_total,
      missed_watcher_total: this.counters.missed_watcher_total,
      scoped: true,
      meaning: "workspace-level summary; use statusFor(session)/find(session=...) for session-scoped semantics"
    };
  }
}

// src/derived-index.js
import { DatabaseSync } from "node:sqlite";
import * as fs3 from "fs/promises";
import path3 from "path";
var SCHEMA_VERSION = 4;
var bindText = (value) => typeof value === "string" ? value : null;
var bindInteger = (value) => typeof value === "number" && Number.isFinite(value) ? Math.trunc(value) : null;
var firstStringPath = (entry) => {
  const candidates = [entry.source?.path, entry.source?.filePath, Array.isArray(entry.paths) ? entry.paths[0] : null];
  return candidates.find((value) => typeof value === "string") ?? null;
};
var indexRow = (entry) => ({
  ref: bindText(entry.ref),
  session: bindText(entry.sessionID),
  seq: bindInteger(entry.seq),
  at: bindInteger(entry.at),
  type: bindText(entry.type),
  tool: bindText(entry.tool),
  status: bindText(entry.status),
  path: firstStringPath(entry),
  caused_by: bindText(entry.causedBy),
  previous: bindText(entry.previous),
  parent: bindText(entry.parent),
  payload_ref: bindText(entry.payloadRef),
  json: JSON.stringify({ ...entry, hints: entry.hints ?? [] })
});
var searchableText = (entry) => expandCjk([entry.type ?? "", entry.tool ?? "", entry.status ?? "", ...entry.hints ?? []].join(" ").slice(0, 4000));
var CJK_RUN = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]+/gu;
var cjkBigrams = (run) => {
  const chars = [...run];
  const out = [];
  for (let i = 0;i + 1 < chars.length; i++)
    out.push(chars[i] + chars[i + 1]);
  return out;
};
var expandCjk = (text) => {
  const extra = [];
  for (const m of text.matchAll(CJK_RUN))
    if ([...m[0]].length >= 2)
      extra.push(cjkBigrams(m[0]).join(" "));
  return extra.length ? `${text}
${extra.join(" ")}` : text;
};
var quote = (s) => `"${s.replace(/"/g, '""')}"`;
var ftsQuery = (text) => {
  const words = [];
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    let rest = word;
    const parts = [];
    for (const m of word.matchAll(CJK_RUN)) {
      const chars = [...m[0]];
      parts.push(chars.length >= 2 ? quote(cjkBigrams(m[0]).join(" ")) : quote(m[0]));
      rest = rest.replace(m[0], " ");
    }
    for (const piece of rest.split(/\s+/))
      if (/[\p{L}\p{N}]/u.test(piece))
        parts.push(quote(piece));
    if (parts.length)
      words.push(parts.join(" "));
  }
  return words.join(" ");
};
var SCHEMA = `
CREATE TABLE IF NOT EXISTS events (
  ref TEXT PRIMARY KEY, session TEXT, seq INTEGER, at INTEGER, type TEXT,
  tool TEXT, status TEXT, path TEXT, caused_by TEXT, previous TEXT,
  parent TEXT, payload_ref TEXT, json TEXT);
CREATE INDEX IF NOT EXISTS ev_session ON events(session);
CREATE INDEX IF NOT EXISTS ev_type ON events(type);
CREATE INDEX IF NOT EXISTS ev_tool ON events(tool);
CREATE INDEX IF NOT EXISTS ev_caused ON events(caused_by);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(ref UNINDEXED, text);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
`;

class DerivedIndex {
  constructor(store, dir) {
    this.store = store;
    this.dir = dir;
    this.db = null;
    this.state = "closed";
    this.error = null;
    this.rebuilds = 0;
    this.persistedCount = 0;
    this.transactions = 0;
    this.busyErrors = 0;
    this.transactionTimes = [];
  }
  async open() {
    try {
      await fs3.mkdir(this.dir, { recursive: true, mode: 448 });
      this.db = new DatabaseSync(path3.join(this.dir, "index.db"));
      this.db.exec("PRAGMA busy_timeout = 2000");
      this.db.exec(SCHEMA);
      const version = this.db.prepare("SELECT v FROM meta WHERE k='schema_version'").get()?.v ?? null;
      this.persistedCount = Number(this.db.prepare("SELECT v FROM meta WHERE k='cas_count'").get()?.v ?? 0);
      this.staleVersion = version !== null && Number(version) !== SCHEMA_VERSION;
      const rowCount = Number(this.db.prepare("SELECT count(*) AS n FROM events").get().n);
      const ftsCount = Number(this.db.prepare("SELECT count(*) AS n FROM events_fts").get().n);
      if (rowCount !== this.persistedCount || ftsCount !== rowCount)
        this.staleVersion = true;
      this.state = "ready";
      return !this.staleVersion;
    } catch (error) {
      try {
        this.db?.close();
      } catch {}
      this.db = null;
      this.state = "error";
      this.error = String(error?.message ?? error).slice(0, 200);
      return false;
    }
  }
  upsert(entry) {
    if (!this.db || this.state === "error")
      return;
    const started = performance.now();
    try {
      const row = indexRow(entry);
      if (row.ref == null)
        return;
      const text = searchableText(entry);
      this.db.exec("BEGIN IMMEDIATE");
      const known = this.db.prepare("SELECT 1 FROM events WHERE ref = ?").get(row.ref);
      this.db.prepare("INSERT OR REPLACE INTO events (ref, session, seq, at, type, tool, status, path, caused_by, previous, parent, payload_ref, json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)").run(row.ref, row.session, row.seq, row.at, row.type, row.tool, row.status, row.path, row.caused_by, row.previous, row.parent, row.payload_ref, row.json);
      this.db.prepare("DELETE FROM events_fts WHERE ref = ?").run(row.ref);
      this.db.prepare("INSERT INTO events_fts (ref, text) VALUES (?,?)").run(row.ref, text);
      const count = this.persistedCount + (known ? 0 : 1);
      this.db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('cas_count', ?)").run(String(count));
      this.db.exec("COMMIT");
      this.persistedCount = count;
      this.transactions++;
    } catch (error) {
      if (/SQLITE_BUSY|database is locked/.test(String(error?.code ?? "") + " " + String(error?.message ?? "")))
        this.busyErrors++;
      try {
        this.db?.exec("ROLLBACK");
      } catch {}
      this.state = "error";
      this.error = String(error?.message ?? error).slice(0, 200);
      try {
        this.db?.close();
      } catch {}
      this.db = null;
    } finally {
      this.transactionTimes.push(performance.now() - started);
      if (this.transactionTimes.length > 512)
        this.transactionTimes.shift();
    }
  }
  async rebuild() {
    if (!this.db)
      return { rebuilt: false, reason: this.error ?? "index unavailable" };
    this.state = "rebuilding";
    try {
      const insert = this.db.prepare("INSERT OR REPLACE INTO events (ref, session, seq, at, type, tool, status, path, caused_by, previous, parent, payload_ref, json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)");
      const fts = this.db.prepare("INSERT OR REPLACE INTO events_fts (ref, text) VALUES (?,?)");
      this.db.exec("BEGIN");
      try {
        this.db.exec("DELETE FROM events; DELETE FROM events_fts;");
        let n = 0;
        for (const entry of this.store.index.values()) {
          const row = indexRow(entry);
          if (row.ref == null)
            continue;
          const text = searchableText(entry);
          insert.run(row.ref, row.session, row.seq, row.at, row.type, row.tool, row.status, row.path, row.caused_by, row.previous, row.parent, row.payload_ref, row.json);
          fts.run(row.ref, text);
          n++;
        }
        this.db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('cas_count', ?)").run(String(n));
        this.db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_version', ?)").run(String(SCHEMA_VERSION));
        this.db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('built_at', ?)").run(String(Date.now()));
        this.db.exec("COMMIT");
        this.state = "ready";
        this.error = null;
        this.rebuilds++;
        this.persistedCount = n;
        return { rebuilt: true, indexed: n, schema_version: SCHEMA_VERSION };
      } catch (error) {
        this.db.exec("ROLLBACK");
        throw error;
      }
    } catch (error) {
      this.state = "error";
      this.error = String(error?.message ?? error).slice(0, 200);
      return { rebuilt: false, reason: this.error };
    }
  }
  ftsCandidates(text, limit = 50) {
    if (!this.db || this.state !== "ready" || !text)
      return [];
    try {
      const query = ftsQuery(text);
      if (!query)
        return [];
      const refs = this.db.prepare("SELECT ref FROM events_fts WHERE events_fts MATCH ? ORDER BY rank LIMIT ?").all(query, limit).map((r) => r.ref);
      return [...new Set(refs)];
    } catch {
      return [];
    }
  }
  structured(filters = {}, limit = 50) {
    if (!this.db || this.state !== "ready")
      return [];
    const where = [], args = [];
    const bindable = (value) => typeof value === "string" || typeof value === "number" ? value : null;
    for (const [col, value] of [["session", filters.session], ["type", filters.type], ["tool", filters.tool], ["status", filters.status], ["caused_by", filters.caused_by], ["previous", filters.previous], ["parent", filters.parent]]) {
      const bound = bindable(value);
      if (bound != null) {
        where.push(`${col} = ?`);
        args.push(bound);
      }
    }
    if (typeof filters.path === "string" && filters.path) {
      where.push("path LIKE ?");
      args.push(`%${filters.path}%`);
    }
    if (!where.length)
      return [];
    const max = bindInteger(limit) ?? 50;
    try {
      return this.db.prepare(`SELECT ref FROM events WHERE ${where.join(" AND ")} LIMIT ?`).all(...args, max).map((r) => r.ref);
    } catch {
      return [];
    }
  }
  status() {
    const memory = this.store.index.size;
    const persisted = this.persistedCount ?? null;
    const times = [...this.transactionTimes].sort((a, b) => a - b);
    const at = (p) => times.length ? times[Math.min(times.length - 1, Math.floor(p * times.length))] : null;
    return {
      enabled: !!this.db,
      state: this.state,
      error: this.error,
      rebuilds: this.rebuilds,
      indexed_through: persisted,
      memory_events: memory,
      index_lag: persisted == null ? null : Math.max(0, memory - persisted),
      backend: "node:sqlite (FTS5)",
      transactions: this.transactions,
      busy_errors: this.busyErrors,
      busy_timeout_ms: 2000,
      transaction_ms: {
        p50: at(0.5),
        p95: at(0.95),
        p99: at(0.99),
        samples: times.length,
        meaning: "wall duration including any SQLite busy wait; wait is not separately attributed"
      },
      meaning: "derived mirror only; CAS is authoritative; FTS results are candidates, evidence via trace_expand"
    };
  }
  async close() {
    try {
      this.db?.close();
    } catch {}
    this.db = null;
    this.state = "closed";
  }
}

// src/admission.js
import * as fs4 from "fs/promises";
import path4 from "path";
import { randomUUID as randomUUID2 } from "crypto";

// src/canonical-envelope.js
var CANONICAL_CAPTURE_ENVELOPE_SCHEMA = 1;
var REF_FIELDS = [
  "event_ref",
  "payload_ref",
  "previous_event_ref",
  "caused_by",
  "candidate_binding",
  "claim_binding"
];
var REF_LIST_FIELDS = ["source_refs", "evidence_refs"];
function bad(what) {
  return new Error(`CanonicalCaptureEnvelopeV1: invalid ${what}`);
}
function assertCanonicalEnvelope(env) {
  if (!env || typeof env !== "object" || Array.isArray(env))
    throw bad("envelope (must be an object)");
  if (env.schema !== CANONICAL_CAPTURE_ENVELOPE_SCHEMA)
    throw bad("schema (must be 1)");
  for (const f of ["workspace_id", "session_id", "event_type", "event_ref", "idempotency_key"]) {
    if (typeof env[f] !== "string" || !env[f])
      throw bad(`${f} (must be a non-empty string)`);
  }
  if (!Number.isInteger(env.session_seq) || env.session_seq < 1)
    throw bad("session_seq (must be a positive integer)");
  if (typeof env.created_at !== "number" || !Number.isFinite(env.created_at))
    throw bad("created_at (must be a finite number)");
  for (const f of REF_FIELDS) {
    if (env[f] !== undefined && env[f] !== null && !refPattern.test(env[f]))
      throw bad(`${f} ${JSON.stringify(String(env[f]).slice(0, 40))} (must be a canonical evt_/blob_ ref)`);
  }
  for (const f of REF_LIST_FIELDS) {
    if (env[f] === undefined)
      continue;
    if (!Array.isArray(env[f]) || env[f].length > 16)
      throw bad(`${f} (must be an array of up to 16 refs)`);
    for (let i = 0;i < env[f].length; i++) {
      if (!refPattern.test(env[f][i]))
        throw bad(`${f}[${i}] ${JSON.stringify(String(env[f][i]).slice(0, 40))} (must be a canonical evt_/blob_ ref)`);
    }
  }
  const payload = env.payload;
  if (!payload || typeof payload !== "object")
    throw bad("payload (must be an object)");
  if (!refPattern.test(payload.ref) || typeof payload.sha256 !== "string" || typeof payload.bytes !== "number") {
    throw bad("payload.ref/sha256/bytes (must be canonical + coherent metadata)");
  }
  if (payload.sha256 !== payload.ref.slice(5))
    throw bad("payload.ref must match payload.sha256");
  if (Array.isArray(env.outputs)) {
    for (let i = 0;i < env.outputs.length; i++) {
      const o = env.outputs[i];
      if (!o || typeof o !== "object" || !refPattern.test(o.ref))
        throw bad(`outputs[${i}].ref (must be a canonical blob ref)`);
    }
  }
  if (Array.isArray(env.blobs)) {
    for (let i = 0;i < env.blobs.length; i++) {
      const b = env.blobs[i];
      if (!b || typeof b !== "object" || !refPattern.test(b.ref))
        throw bad(`blobs[${i}].ref (must be a canonical blob ref)`);
    }
  }
  return true;
}
function payloadIdentity(data) {
  const bytes = Buffer.from(stable(data), "utf8");
  const digest = hash(bytes);
  return { ref: `blob_${digest}`, sha256: digest, bytes: bytes.length, encoding: "json" };
}
function buildCanonicalEnvelope({ workspace_id, session_id, event_type, host, data, extra = {}, seq, previous_event_ref = null }) {
  const payload = payloadIdentity(data);
  const v1 = { schema: 1, workspaceID: workspace_id, type: event_type, host, payload: { ...payload }, ...extra };
  delete v1.payload.content;
  const body = { ...v1, event_schema: 2, session_seq: seq, ...previous_event_ref ? { previous_event_ref } : {} };
  const ref = `evt_${hash(stable(body))}`;
  const envelope = {
    schema: CANONICAL_CAPTURE_ENVELOPE_SCHEMA,
    workspace_id,
    session_id,
    session_seq: seq,
    ...previous_event_ref ? { previous_event_ref } : {},
    event_ref: ref,
    event_type,
    payload_ref: payload.ref,
    payload: { ref: payload.ref, sha256: payload.sha256, bytes: payload.bytes, encoding: payload.encoding },
    source_refs: [...extra.source_refs ?? []],
    evidence_refs: [...extra.evidence_refs ?? []],
    ...extra.caused_by ? { caused_by: extra.caused_by } : {},
    ...extra.candidate_binding ? { candidate_binding: extra.candidate_binding } : {},
    ...extra.claim_binding ? { claim_binding: extra.claim_binding } : {},
    ...Array.isArray(extra.outputs) ? { outputs: extra.outputs.map((o) => ({ ...o })) } : {},
    idempotency_key: `${session_id}:${seq}:${ref.slice(4, 16)}`,
    created_at: Date.now(),
    body,
    encoded: stable(data)
  };
  assertCanonicalEnvelope(envelope);
  return envelope;
}

// src/admission.js
function newOccurrence() {
  return `trace:${randomUUID2()}`;
}
function validateOccurrence(value) {
  if (typeof value !== "string" || !/^[A-Za-z0-9:._/-]{1,240}$/.test(value))
    throw new Error("Invalid Trace occurrence identity");
  return value;
}
async function readJSON(filename) {
  try {
    return JSON.parse(await fs4.readFile(filename, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT")
      return null;
    throw error;
  }
}
async function removeDurable(filename) {
  await fs4.unlink(filename).catch((error) => {
    if (error.code !== "ENOENT")
      throw error;
  });
  const directory = await fs4.open(path4.dirname(filename), "r");
  try {
    await directory.sync();
  } finally {
    await directory.close();
  }
}

class AdmissionJournal {
  constructor(store, options = {}) {
    this.store = store;
    this.root = path4.join(store.root, "admission");
    this.fault = options.admissionFault ?? (async () => {});
    this.recovery = { recovered: 0, incomplete: [], authority: "immutable event and source CAS; admission intent fixes occurrence identity" };
  }
  file(occurrence) {
    return path4.join(this.root, "accepted", `${hash(validateOccurrence(occurrence))}.json`);
  }
  pending(session) {
    return path4.join(this.root, "pending", `${hash(session)}.json`);
  }
  sequence(session, seq) {
    return path4.join(this.root, "sequence", hash(session), `${seq}.json`);
  }
  async linkSequence(record) {
    const target = this.sequence(record.session, record.envelope.session_seq);
    await fs4.mkdir(path4.dirname(target), { recursive: true, mode: 448 });
    try {
      await fs4.link(this.file(record.occurrence), target);
    } catch (error) {
      if (error.code !== "EEXIST")
        throw error;
      if (stable(await readJSON(target)) !== stable(record))
        throw new Error("Trace admission sequence locator conflict");
      return;
    }
    const directory = await fs4.open(path4.dirname(target), "r");
    try {
      await directory.sync();
    } finally {
      await directory.close();
    }
  }
  async hasSequence(session, seq) {
    const record = await readJSON(this.sequence(session, seq));
    if (!record)
      return false;
    this.validate(record);
    if (record.session !== session || record.envelope.session_seq !== seq)
      throw new Error("Trace sequence locator mismatch");
    return true;
  }
  async init() {
    for (const name of ["accepted", "pending"])
      await fs4.mkdir(path4.join(this.root, name), { recursive: true, mode: 448 });
    for (const name of await fs4.readdir(path4.join(this.root, "pending"))) {
      if (!/^[a-f0-9]{64}\.json$/.test(name))
        continue;
      const record = await readJSON(path4.join(this.root, "pending", name));
      if (!record)
        continue;
      if (name !== `${hash(record.session)}.json`)
        throw new Error("Trace pending intent filename mismatch");
      await this.store.sequences.withLock(record.session, () => this.reconcilePending(record.session));
    }
  }
  validate(record) {
    if (record?.schema !== 1 || record.workspace !== this.store.workspaceID || typeof record.session !== "string" || !record.session || !/^[a-f0-9]{64}$/.test(record.fingerprint ?? ""))
      throw new Error("Invalid Trace admission intent");
    validateOccurrence(record.occurrence);
    const env = record.envelope;
    assertCanonicalEnvelope(env);
    if (env.workspace_id !== record.workspace || env.session_id !== record.session || env.body.occurrence_id !== record.occurrence || env.ref !== env.event_ref || env.event_ref !== `evt_${hash(stable(env.body))}` || env.body.session_seq !== env.session_seq)
      throw new Error("Trace admission identity mismatch");
    return record;
  }
  async reconcilePending(session) {
    const record = await readJSON(this.pending(session));
    if (!record)
      return;
    this.validate(record);
    if (record.session !== session)
      throw new Error("Trace admission session mismatch");
    const state = await this.store.sequences.readState(session);
    const env = record.envelope;
    const prior = env.previous_event_ref ?? null;
    if (state.seq !== env.session_seq - 1 && state.seq !== env.session_seq)
      throw new Error("Trace admission sequence conflict");
    if (state.seq === env.session_seq - 1 && state.last_ref !== prior || state.seq === env.session_seq && state.last_ref !== env.event_ref)
      throw new Error("Trace admission predecessor conflict");
    await atomic(this.file(record.occurrence), stable(record), true);
    await this.fault("after-admission", record);
    await this.linkSequence(record);
    await atomic(this.store.sequences.statePath(session), stable({ seq: env.session_seq, last_ref: env.event_ref }));
    await this.fault("after-sequence", record);
    await removeDurable(this.pending(session));
  }
  async admit(job, occurrence = newOccurrence()) {
    validateOccurrence(occurrence);
    const session = job.host?.sessionID ?? "_workspace";
    const payload = await this.store.blob(job.data);
    for (const blob of job.blobs ?? []) {
      const content = Buffer.isBuffer(blob.content) ? blob.content : Buffer.from(blob.content ?? "", "utf8");
      if (hash(content) !== blob.sha256 || blob.ref !== `blob_${blob.sha256}`)
        throw new Error("Trace output source hash mismatch");
      await atomic(path4.join(this.store.root, "blobs", blob.sha256.slice(0, 2), blob.sha256), content, true);
    }
    const fingerprint = hash(stable({ type: job.type, host: job.host, payload, extra: job.extra ?? {} }));
    return this.store.sequences.withLock(session, async () => {
      await this.reconcilePending(session);
      const known = await readJSON(this.file(occurrence));
      if (known) {
        this.validate(known);
        const envelope = await this.materialize(known);
        const gapIdentity = (value) => stable({
          session: value.session,
          reason: value.reason,
          ranges: value.ranges,
          marker_key: value.marker_key,
          status: value.status
        });
        const sameGap = job.gapDedupe === true && job.type === "trace.capture_gap" && known.envelope.event_type === job.type && job.data.status === "detected" && gapIdentity(JSON.parse(envelope.encoded)) === gapIdentity(job.data);
        const retryExtra = { ...job.extra };
        if (job.type === "tool.after") {
          delete retryExtra.caused_by;
          if (known.envelope.caused_by)
            retryExtra.caused_by = known.envelope.caused_by;
        }
        const sameObservation = known.fingerprint === hash(stable({ type: job.type, host: job.host, payload, extra: retryExtra }));
        if (!sameObservation && !sameGap || known.session !== session)
          throw new Error("Trace occurrence reused for a different observation");
        return { envelope, replayed: true };
      }
      const previous = await this.store.sequences.readState(session);
      const built = buildCanonicalEnvelope({
        workspace_id: this.store.workspaceID,
        session_id: session,
        event_type: job.type,
        host: job.host ?? {},
        data: job.data,
        extra: { ...job.extra, occurrence_id: occurrence },
        seq: previous.seq + 1,
        previous_event_ref: previous.last_ref
      });
      const { encoded, ...metadata } = built;
      const record = {
        schema: 1,
        workspace: this.store.workspaceID,
        session,
        occurrence,
        fingerprint,
        envelope: { ...metadata, ref: built.event_ref, at: built.created_at, session }
      };
      this.validate(record);
      await this.fault("before-intent", record);
      await atomic(this.pending(session), stable(record));
      await this.fault("after-intent", record);
      await this.reconcilePending(session);
      return { envelope: { ...record.envelope, encoded }, replayed: false };
    });
  }
  async materialize(record) {
    this.validate(record);
    const env = record.envelope;
    const encoded = (await this.store.readBlob(env.payload.ref)).toString("utf8");
    if (hash(encoded) !== env.payload.sha256 || Buffer.byteLength(encoded) !== env.payload.bytes)
      throw new Error("Trace admission payload mismatch");
    for (const output of env.outputs ?? [])
      await this.store.readBlob(output.ref);
    return { ...env, encoded };
  }
  async recover() {
    const records = [];
    for (const filename of await fs4.readdir(path4.join(this.root, "accepted"))) {
      if (!/^[a-f0-9]{64}\.json$/.test(filename))
        continue;
      const record = await readJSON(path4.join(this.root, "accepted", filename));
      this.validate(record);
      if (filename !== `${hash(record.occurrence)}.json`)
        throw new Error("Trace admission filename mismatch");
      await this.linkSequence(record);
      records.push(record);
    }
    records.sort((a, b) => a.session.localeCompare(b.session) || a.envelope.session_seq - b.envelope.session_seq);
    for (const record of records) {
      const ref = record.envelope.event_ref;
      try {
        const existing = await this.store.readEvent(ref).catch((error) => {
          if (error.code === "ENOENT")
            return null;
          throw error;
        });
        const env = await this.materialize(record);
        if (existing)
          continue;
        await this.store.persistEnvelope(env);
        this.recovery.recovered++;
      } catch (error) {
        this.recovery.incomplete.push({
          occurrence: record.occurrence,
          ref,
          session: record.session,
          seq: record.envelope.session_seq,
          reason: error.code ?? "source-or-event-invalid"
        });
        this.store.warning("admission_recovery", error);
      }
    }
    return this.recovery;
  }
}

// src/snapshot-identity.js
function validSnapshotIdentity(value) {
  return value?.version === 1 && /^[a-f0-9]{64}$/.test(value.content_sha256 ?? "") && Number.isSafeInteger(value.snapshot_at) && value.snapshot_at >= 0 && Number.isSafeInteger(value.observed_at) && value.observed_at >= value.snapshot_at;
}

// src/store.js
var keep = (items, item, limit) => [...items.filter((x) => x.ref !== item.ref), item].sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref)).slice(-limit);
var HINT_READ_BYTES = 8192;
var HINT_MAX_STRINGS = 8;
var HINT_STRING_CAP = 200;
var own = (s) => JSON.parse(JSON.stringify(s));
function collectStrings(value, out) {
  if (out.length >= HINT_MAX_STRINGS)
    return;
  if (typeof value === "string") {
    if (value.trim())
      out.push(value.length > HINT_STRING_CAP ? value.slice(0, HINT_STRING_CAP) : value);
  } else if (Array.isArray(value)) {
    for (const v of value) {
      collectStrings(v, out);
      if (out.length >= HINT_MAX_STRINGS)
        return;
    }
  } else if (value && typeof value === "object") {
    for (const v of Object.values(value)) {
      collectStrings(v, out);
      if (out.length >= HINT_MAX_STRINGS)
        return;
    }
  }
}
function ioError(label, ref, error) {
  const code = error?.code ?? "IO_ERROR";
  const notFound = code === "ENOENT";
  const clean = new Error(notFound ? `${label} not found ${ref}` : `${label} unreadable ${ref}: ${code}`);
  clean.code = code;
  return clean;
}

class Store {
  constructor(workspace, root = path5.join(process.env.XDG_DATA_HOME || path5.join(os.homedir(), ".local", "share"), "opencode-trace"), warning = () => {}, options = {}) {
    this.workspace = workspace;
    this.base = root;
    this.warning = warning;
    this.sessions = new Map;
    this.seen = new Set;
    this.watchJobs = new Set;
    this.watchRefs = new Set;
    this.maxWatchJobs = 16;
    this.missedWatchEvents = 0;
    this.watchFactory = options.watch ?? watch;
    this.admissionOptions = options;
    this.watcherState = { mode: "initializing", error: null };
    this.terminalCalls = new Set;
    this.index = new Map;
    this.sequences = null;
    this.coverage = new CoverageTracker(this);
    this.derivedIndex = null;
    this.suppressDerivedWrites = false;
  }
  async init() {
    this.workspace = await canonical(this.workspace);
    this.workspaceID = hash(this.workspace);
    this.root = path5.join(this.base, "workspaces", this.workspaceID);
    for (const d of ["events", "blobs", "sessions", "recall", "intents", "state", "sequence"])
      await fs5.mkdir(path5.join(this.root, d), { recursive: true, mode: 448 });
    this.sequences = new SequenceAllocator(path5.join(this.root, "sequence"));
    this.admissions = new AdmissionJournal(this, this.admissionOptions);
    await this.admissions.init();
    await this.admissions.recover();
    const watcherFailed = (error) => {
      this.watcher?.close();
      this.watcher = null;
      this.watcherState = { mode: "reconcile_only", error: String(error?.code ?? error?.name ?? "watch_error") };
      this.warning("watch_unavailable", error);
    };
    try {
      this.watcher = this.watchFactory(path5.join(this.root, "events"), (_event, filename) => {
        if (!/^evt_[a-f0-9]{64}\.json$/.test(filename ?? ""))
          return;
        const ref = filename.slice(0, -5);
        if (this.seen.has(ref) || this.watchRefs.has(ref))
          return;
        if (this.watchJobs.size >= this.maxWatchJobs) {
          this.noteWatcherMiss();
          return;
        }
        this.watchRefs.add(ref);
        const job = this.readEvent(ref).then((e) => this.ingest(e)).catch((e) => this.warning("watch", e));
        this.watchJobs.add(job);
        job.finally(() => {
          this.watchJobs.delete(job);
          this.watchRefs.delete(ref);
        });
      });
      this.watcher.unref();
      this.watcher.on("error", watcherFailed);
      this.watcherState = { mode: "watch_and_reconcile", error: null };
    } catch (error) {
      watcherFailed(error);
    }
    const names = (await fs5.readdir(path5.join(this.root, "events"))).filter((x) => /^evt_[a-f0-9]{64}\.json$/.test(x));
    const recovered = [];
    for (const name of names) {
      try {
        recovered.push(await this.readEvent(name.slice(0, -5)));
      } catch (error) {
        this.warning("recovery", error);
      }
    }
    recovered.sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref));
    this.recovering = true;
    try {
      for (const event of recovered) {
        try {
          await this.ingest(event);
        } catch (error) {
          this.warning("recovery", error);
        }
      }
    } finally {
      this.recovering = false;
    }
    for (const sid of this.sessions.keys())
      await this.writeProjection(sid);
    await this.coverage.rebuild();
    this.derivedIndex = new DerivedIndex(this, path5.join(this.root, "derived"));
    if (await this.derivedIndex.open()) {
      if (this.derivedIndex.staleVersion || this.derivedIndex.persistedCount !== this.index.size)
        await this.derivedIndex.rebuild();
    } else {
      await this.derivedIndex.close();
      await fs5.rm(path5.join(this.root, "derived"), { recursive: true, force: true });
      this.derivedIndex = new DerivedIndex(this, path5.join(this.root, "derived"));
      if (await this.derivedIndex.open())
        await this.derivedIndex.rebuild();
    }
    await atomic(path5.join(this.root, "state", "schema.json"), stable({ schema: 1, workspace: this.workspace, workspaceID: this.workspaceID }));
    return this;
  }
  async close() {
    this.closed = true;
    this.watcher?.close();
    const settled = this.coverage?.flushPending(2).catch(() => {}) ?? Promise.resolve();
    const directory = this.reconcileDirectory;
    this.reconcileDirectory = null;
    await Promise.allSettled([settled, directory?.close().catch(() => {}), ...this.watchJobs]);
    await this.derivedIndex?.close();
  }
  async flush() {
    await Promise.allSettled([...this.watchJobs]);
  }
  async ingest(event) {
    let hostCreated = event.compact?.host_created_at;
    if (event.type === "compaction" && hostCreated === undefined) {
      const row = JSON.parse((await this.readBlob(event.payload.ref)).toString());
      hostCreated = Number.isFinite(row.time?.created) ? row.time.created : null;
    }
    this.reduce(event, hostCreated);
    await this.indexEvent(event);
    if (!this.recovering)
      await this.writeProjection(event.host?.sessionID);
  }
  async writeProjection(sid) {
    if (!sid || this.closed)
      return;
    try {
      await atomic(path5.join(this.root, "sessions", `${hash(sid)}.json`), stable(this.session(sid)));
    } catch (error) {
      this.warning("session_projection", error);
    }
  }
  async readPayloadHints(event) {
    try {
      const digest = event.payload?.ref?.slice(5);
      if (!/^[a-f0-9]{64}$/.test(digest ?? ""))
        return [];
      const secure = this.admissionOptions.secureReads === true;
      const handle = await fs5.open(path5.join(this.root, "blobs", digest.slice(0, 2), digest), secure ? constants2.O_RDONLY | constants2.O_NOFOLLOW | constants2.O_NONBLOCK : "r");
      try {
        if (secure) {
          const info = await handle.stat();
          if (!info.isFile() || info.nlink !== 1)
            throw new Error("Unprotected index hint source");
        }
        const chunk = Buffer.alloc(Math.min(HINT_READ_BYTES, event.payload.bytes ?? HINT_READ_BYTES));
        const { bytesRead } = await handle.read(chunk, 0, chunk.length, 0);
        const raw = chunk.subarray(0, bytesRead).toString("utf8");
        try {
          const parsed = JSON.parse(raw);
          const out = [];
          collectStrings(parsed, out);
          return out.map(own);
        } catch {
          const out = raw.match(/"([^"\\]{4,120})"/g) ?? [];
          return out.slice(0, HINT_MAX_STRINGS).map((s) => own(s.slice(1, -1)));
        }
      } finally {
        await handle.close();
      }
    } catch (error) {
      this.warning("index_hints", error);
      return [];
    }
  }
  async indexEvent(event) {
    const rels = [...new Set([
      ...event.note?.source_refs ?? [],
      ...event.note?.supersedes ?? [],
      ...event.note?.depends_on ?? [],
      ...event.intent?.related_refs ?? [],
      ...event.compact?.refs ?? [],
      ...(event.preimages ?? []).map((p) => p.ref)
    ].flat().filter((r) => typeof r === "string" && refPattern.test(r)))];
    const payloadHints = await this.readPayloadHints(event);
    let attempt = null, stepWorker = null;
    const structured = { "trace.message": ["source_refs"], "trace.step": ["result_ref", "worker_source_refs", "attempt_id"], "trace.step.result": ["source_refs", "binding_ref", "attempt_id"] }[event.type];
    if (structured && (event.payload?.bytes ?? 0) <= 65536) {
      try {
        const data = JSON.parse((await this.readBlob(event.payload.ref)).toString());
        for (const key of structured) {
          const v = data?.[key];
          if (typeof v === "string" && refPattern.test(v))
            rels.push(v);
          if (Array.isArray(v)) {
            for (const r of v)
              if (typeof r === "string" && refPattern.test(r))
                rels.push(r);
          }
        }
        attempt = typeof data?.attempt_id === "string" ? data.attempt_id : null;
        if (event.type === "trace.step.result")
          stepWorker = typeof data?.worker_session === "string" ? data.worker_session : null;
        if (event.type === "trace.step")
          stepWorker = typeof data?.sessionID === "string" ? data.sessionID : null;
      } catch (error) {
        this.warning(`index_${event.type}`, error);
      }
    }
    if (event.type === "coordination.advisory" && (event.payload?.bytes ?? 0) <= 65536) {
      try {
        const data = JSON.parse((await this.readBlob(event.payload.ref)).toString());
        for (const r of data?.source_refs ?? [])
          if (refPattern.test(r))
            rels.push(r);
      } catch (error) {
        this.warning("index_advisory", error);
      }
    }
    const entry = {
      ref: event.ref,
      at: event.at ?? 0,
      type: event.type,
      sessionID: event.host?.sessionID ?? null,
      messageID: event.host?.messageID ?? null,
      agent: event.host?.agent ?? null,
      tool: event.tool ?? null,
      status: event.status ?? null,
      callKey: event.callKey ?? null,
      callID: event.callID ?? null,
      sourceOperation: typeof event.source_operation_key === "string" ? event.source_operation_key : null,
      thread: typeof event.thread_id === "string" ? event.thread_id : null,
      mailID: typeof event.message_id === "string" ? event.message_id : null,
      plan: typeof event.plan_id === "string" ? event.plan_id : null,
      step: typeof event.step === "string" ? event.step : null,
      worker: typeof event.worker === "string" ? event.worker : stepWorker,
      attempt,
      recipients: Array.isArray(event.recipients) ? event.recipients.filter((r) => typeof r === "string") : null,
      recipient: typeof event.recipient === "string" ? event.recipient : null,
      replyTo: typeof event.reply_to === "string" ? event.reply_to : null,
      proposal: typeof event.proposal === "string" ? event.proposal : null,
      paths: Array.isArray(event.paths) ? event.paths : null,
      source: event.source && Object.keys(event.source).length ? event.source : null,
      payloadRef: event.payload?.ref ?? null,
      bytes: event.payload?.bytes ?? 0,
      outputs: (event.outputs ?? []).map((o) => ({ ref: o.ref, bytes: o.bytes ?? null })).filter((o) => typeof o.ref === "string"),
      seq: event.session_seq ?? null,
      previous: event.previous_event_ref ?? null,
      causedBy: event.caused_by ?? null,
      parent: event.parent_event_ref ?? null,
      rels: [...new Set(rels)],
      hints: payloadHints
    };
    this.index.set(event.ref, entry);
    if (!this.suppressDerivedWrites)
      this.derivedIndex?.upsert(entry);
  }
  matchesFilters(entry, f) {
    if (f.type && !(Array.isArray(f.type) ? f.type.includes(entry.type) : entry.type === f.type))
      return false;
    if (f.session && entry.sessionID !== f.session)
      return false;
    if (f.agent && entry.agent !== f.agent)
      return false;
    if (f.tool && entry.tool !== f.tool)
      return false;
    if (f.status && entry.status !== f.status)
      return false;
    if (f.callKey && entry.callKey !== f.callKey)
      return false;
    if (f.sourceOperation && entry.sourceOperation !== f.sourceOperation)
      return false;
    if (f.thread && entry.thread !== f.thread)
      return false;
    if (f.message && entry.mailID !== f.message)
      return false;
    if (f.plan && entry.plan !== f.plan)
      return false;
    if (f.step && entry.step !== f.step)
      return false;
    if (f.worker && entry.worker !== f.worker)
      return false;
    if (f.attempt && entry.attempt !== f.attempt)
      return false;
    if (f.mailParticipant && !(entry.sessionID === f.mailParticipant || (entry.recipients ?? []).includes(f.mailParticipant)))
      return false;
    if (f.recipient && !(entry.recipient === f.recipient || (entry.recipients ?? []).includes(f.recipient)))
      return false;
    if (f.reply_to && entry.replyTo !== f.reply_to)
      return false;
    if (f.proposal && entry.proposal !== f.proposal)
      return false;
    if (f.ref && entry.ref !== f.ref)
      return false;
    if (f.related && entry.ref !== f.related && !entry.rels.includes(f.related) && !(f.relatedMail && (entry.replyTo === f.relatedMail || entry.proposal === f.relatedMail)))
      return false;
    if (f.after != null && !(entry.at >= f.after))
      return false;
    if (f.before != null && !(entry.at <= f.before))
      return false;
    if (f.path) {
      const needle = f.path.toLowerCase();
      const hay = [...entry.paths ?? [], entry.source ? Object.values(entry.source).filter((v) => typeof v === "string") : []].flat().map((v) => v.toLowerCase());
      if (!hay.some((v) => v.includes(needle)))
        return false;
    }
    if (f.text) {
      const needle = f.text.toLowerCase();
      if (!entry.hints.some((h) => h.toLowerCase().includes(needle)))
        return false;
    }
    return true;
  }
  findEntries(filter, cursor = null, limit = 21) {
    const entries = [...this.index.values()].sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref));
    const out = [];
    for (const entry of entries) {
      if (cursor && (entry.at < cursor.at || entry.at === cursor.at && entry.ref.localeCompare(cursor.ref) <= 0))
        continue;
      if (!this.matchesFilters(entry, filter))
        continue;
      out.push(entry);
      if (out.length >= limit)
        break;
    }
    return out;
  }
  deepWindow(before, limit) {
    const entries = [...this.index.values()].sort((a, b) => b.at - a.at || b.ref.localeCompare(a.ref));
    const out = [];
    for (const entry of entries) {
      if (before && (entry.at > before.at || entry.at === before.at && entry.ref.localeCompare(before.ref) > 0))
        continue;
      out.push(entry);
      if (out.length >= limit)
        break;
    }
    return { window: out, reachedStart: out.length < limit };
  }
  findEntriesNewest(filter, limit = 64) {
    const entries = [...this.index.values()].sort((a, b) => b.at - a.at || b.ref.localeCompare(a.ref));
    const out = [];
    for (const entry of entries) {
      if (!this.matchesFilters(entry, filter))
        continue;
      out.push(entry);
      if (out.length >= limit)
        break;
    }
    return out.reverse();
  }
  findEntriesAll(filter) {
    return [...this.index.values()].sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref)).filter((entry) => this.matchesFilters(entry, filter));
  }
  mailEventRef(messageID) {
    if (typeof messageID !== "string")
      return null;
    for (const entry of this.index.values())
      if (entry.type === "trace.message" && entry.mailID === messageID)
        return entry.ref;
    return null;
  }
  async reconcile(limit = 64) {
    if (this.closed)
      return { scanned: 0, imported: 0 };
    if (!Number.isInteger(limit) || limit < 1 || limit > 128)
      throw new Error("Invalid reconcile batch");
    if (this.reconcileJob)
      return this.reconcileJob;
    const job = (async () => {
      if (!this.reconcileDirectory)
        this.reconcileDirectory = await fs5.opendir(path5.join(this.root, "events"));
      let scanned = 0, imported = 0;
      while (!this.closed && scanned < limit) {
        const entry = await this.reconcileDirectory.read();
        if (!entry) {
          await this.reconcileDirectory.close();
          this.reconcileDirectory = null;
          break;
        }
        scanned++;
        if (!/^evt_[a-f0-9]{64}\.json$/.test(entry.name))
          continue;
        const ref = entry.name.slice(0, -5);
        if (this.seen.has(ref))
          continue;
        try {
          await this.ingest(await this.readEvent(ref));
          imported++;
        } catch (error) {
          this.warning("reconcile", error);
        }
      }
      const scanComplete = !this.reconcileDirectory;
      if (scanComplete && !this.closed && !this.coverage.seeding)
        await this.coverage.reconcileWatcherGaps();
      return { scanned, imported, scan_complete: scanComplete, watcher: this.watcherState };
    })();
    this.reconcileJob = job;
    try {
      return await job;
    } finally {
      this.reconcileJob = null;
      if (this.closed && this.reconcileDirectory) {
        await this.reconcileDirectory.close().catch(() => {});
        this.reconcileDirectory = null;
      }
    }
  }
  async reconcileSnapshot() {
    if (this.closed)
      return;
    const names = await fs5.readdir(path5.join(this.root, "events"));
    for (const name of names) {
      if (!/^evt_[a-f0-9]{64}\.json$/.test(name))
        continue;
      const ref = name.slice(0, -5);
      if (!this.seen.has(ref))
        await this.ingest(await this.readEvent(ref));
    }
  }
  noteWatcherMiss() {
    this.missedWatchEvents++;
    this.coverage.counters.missed_watcher_total++;
    this.coverage.noteGap({ reason: "watcher_gap", component: "watcher" });
  }
  session(id) {
    if (!this.sessions.has(id))
      this.sessions.set(id, { sessionID: id, recent: [], notes: [], milestones: [], conflicts: [], intent_conflicts: [], pending: {}, compact: null, intent: null, lastActivity: 0 });
    const s = this.sessions.get(id);
    if (!s.milestones)
      s.milestones = [];
    return s;
  }
  async blob(value, encoding = "json") {
    const data = Buffer.from(encoding === "json" ? stable(value) : value);
    const digest = hash(data), ref = `blob_${digest}`;
    await atomic(path5.join(this.root, "blobs", digest.slice(0, 2), digest), data, true);
    return { ref, sha256: digest, bytes: data.length, encoding };
  }
  blobRef(value, encoding = "json") {
    const data = Buffer.from(encoding === "json" ? stable(value) : value, "utf8");
    const digest = hash(data);
    return { ref: `blob_${digest}`, sha256: digest, bytes: data.length, encoding, content: data };
  }
  async persistEnvelope(env) {
    await atomic(path5.join(this.root, "blobs", env.payload.sha256.slice(0, 2), env.payload.sha256), Buffer.from(env.encoded, "utf8"), true);
    for (const b of env.blobs ?? []) {
      const content = Buffer.isBuffer(b.content) ? b.content : Buffer.from(b.content ?? "", "utf8");
      if (hash(content) !== b.sha256 || `blob_${b.sha256}` !== b.ref) {
        throw new Error(`persistEnvelope: output blob content does not match claimed ref ${String(b.ref).slice(0, 15)}\u2026`);
      }
      await atomic(path5.join(this.root, "blobs", b.sha256.slice(0, 2), b.sha256), content, true);
    }
    for (const output of env.outputs ?? [])
      await this.readBlob(output.ref);
    let event = { ...env.body, ref: env.ref, at: env.at };
    const filename = path5.join(this.root, "events", `${env.ref}.json`);
    try {
      await atomic(filename, stable(event), true);
    } catch (writeError) {
      const existing = await this.readEvent(env.ref).catch(() => null);
      if (!existing)
        throw writeError;
      if (stable({ ...existing, at: undefined }) !== stable({ ...event, at: undefined }))
        throw writeError;
      event = existing;
    }
    await this.admissions?.fault("after-event", { envelope: env });
    await this.ingest(event);
    await this.admissions?.fault("after-index", { envelope: env });
    return event;
  }
  async drainCaptureLedgers(ledgerDir, generation) {
    let files = [];
    try {
      files = (await fs5.readdir(ledgerDir)).filter((f) => f.endsWith(".jsonl"));
    } catch (error) {
      if (error?.code === "ENOENT")
        return [];
      throw error;
    }
    const markers = [];
    const existingKeys = new Set;
    for (const row of this.findEntriesAll({ type: "trace.capture_gap" })) {
      try {
        const p = JSON.parse((await this.readBlob(row.payloadRef)).toString());
        if (p.marker_key)
          existingKeys.add(p.marker_key);
      } catch {}
    }
    for (const file of files) {
      const text = await fs5.readFile(path5.join(ledgerDir, file), "utf8").catch(() => "");
      for (const line of text.split(`
`)) {
        if (!line.trim())
          continue;
        let entry;
        try {
          entry = JSON.parse(line);
        } catch {
          continue;
        }
        if (!entry.session || !Number.isInteger(entry.from))
          continue;
        const to = entry.to ?? entry.from;
        const reason = "queue_overflow";
        const markerKey = `${entry.session}:${entry.from}:${to}:${reason}`;
        if (existingKeys.has(markerKey))
          continue;
        const marker = await this.recordGap({ sessionID: entry.session }, {
          session: entry.session,
          reason,
          component: "capture",
          status: "detected",
          ranges: [{ from: entry.from, to }],
          unresolved_count: to - entry.from + 1,
          lost_count: entry.count ?? 1,
          ledger_cause: entry.cause ?? null,
          ledger_generation: entry.generation ?? null,
          observed_at: entry.at ?? Date.now(),
          marker_key: markerKey,
          semantics: "bounded capture queue overflow / writer loss: exact sequence range recorded by the enqueue-side allocator; the durable ledger entry is the original loss evidence; marker_key identity prevents duplicate coverage markers for one logical loss"
        }, { session: entry.session }).catch(() => null);
        if (marker) {
          existingKeys.add(markerKey);
          markers.push(marker.ref);
        }
      }
      await fs5.rename(path5.join(ledgerDir, file), path5.join(ledgerDir, `${file}.gen${generation}.done`)).catch(() => {});
    }
    return markers;
  }
  async readBlob(ref, limits) {
    if (!limits && this.admissionOptions.secureReads)
      limits = { maxBytes: 256 * 1024 * 1024 };
    if (!/^blob_[a-f0-9]{64}$/.test(ref))
      throw new Error(`Invalid blob ref ${String(ref).slice(0, 80)}: expected blob_<64hex>`);
    const digest = ref.slice(5);
    let data;
    try {
      const filename = path5.join(this.root, "blobs", digest.slice(0, 2), digest);
      data = limits ? await readBoundedFile(filename, limits.maxBytes, limits.expectedBytes) : await fs5.readFile(filename);
    } catch (error) {
      if (error?.code)
        throw ioError("Blob", ref, error);
      throw error;
    }
    if (hash(data) !== digest)
      throw new Error("Blob hash mismatch");
    return data;
  }
  async readBlobRange(ref, start, length, { secure = this.admissionOptions.secureReads === true } = {}) {
    if (!/^blob_[a-f0-9]{64}$/.test(ref))
      throw new Error(`Invalid blob ref ${String(ref).slice(0, 80)}: expected blob_<64hex>`);
    if (!Number.isInteger(start) || start < 0 || !Number.isInteger(length) || length < 1)
      throw new Error("Invalid blob range");
    const digest = ref.slice(5);
    let handle;
    try {
      handle = await fs5.open(path5.join(this.root, "blobs", digest.slice(0, 2), digest), secure ? constants2.O_RDONLY | constants2.O_NOFOLLOW | constants2.O_NONBLOCK : "r");
    } catch (error) {
      if (error?.code)
        throw ioError("Blob", ref, error);
      throw error;
    }
    try {
      const before = await handle.stat(), { size } = before;
      if (secure && (!before.isFile() || before.nlink !== 1))
        throw new Error("Unprotected blob range source");
      const want = Math.min(length, Math.max(0, size - start));
      if (want <= 0)
        return { chunk: Buffer.alloc(0), size, read: 0 };
      const chunk = Buffer.alloc(want);
      const { bytesRead } = await handle.read(chunk, 0, want, start);
      if (secure) {
        const after = await handle.stat();
        if (before.dev !== after.dev || before.ino !== after.ino || before.size !== after.size || before.mtimeMs !== after.mtimeMs || before.ctimeMs !== after.ctimeMs || before.nlink !== after.nlink)
          throw new Error("Blob changed during range discovery");
      }
      return { chunk: chunk.subarray(0, bytesRead), size, read: bytesRead };
    } finally {
      await handle.close();
    }
  }
  async readEvent(ref, limits) {
    if (!limits && this.admissionOptions.secureReads)
      limits = { maxBytes: 1024 * 1024 };
    if (!/^evt_[a-f0-9]{64}$/.test(ref))
      throw new Error(`Invalid event ref ${String(ref).slice(0, 80)}: expected evt_<64hex>`);
    let event;
    try {
      const filename = path5.join(this.root, "events", `${ref}.json`);
      event = JSON.parse(limits ? (await readBoundedFile(filename, limits.maxBytes)).toString("utf8") : await fs5.readFile(filename, "utf8"));
    } catch (error) {
      if (error?.code)
        throw ioError("Event", ref, error);
      throw error;
    }
    const { at, ref: actual, ...body } = event;
    if (actual !== ref || `evt_${hash(stable(body))}` !== ref || body.workspaceID !== this.workspaceID || body.schema !== 1)
      throw new Error("Event integrity mismatch");
    return event;
  }
  async exists(ref) {
    if (!refPattern.test(ref))
      throw new Error(`Invalid source ref ${String(ref).slice(0, 80)}: expected evt_<64hex> or blob_<64hex>`);
    return ref.startsWith("evt_") ? this.readEvent(ref) : this.readBlob(ref);
  }
  async record(type, host, data, extra = {}, occurrence = newOccurrence()) {
    const { envelope } = await this.admissions.admit({ type, host, data, extra }, occurrence);
    return this.persistEnvelope(envelope);
  }
  async recordGap(host, data, extra = {}) {
    if (typeof data.marker_key !== "string" || data.status !== "detected")
      throw new Error("Invalid gap identity");
    const { envelope } = await this.admissions.admit({ type: "trace.capture_gap", host, data, extra, gapDedupe: true }, `gap:${hash(data.marker_key)}`);
    return this.persistEnvelope(envelope);
  }
  reduce(event, hostCreated = event.compact?.host_created_at) {
    if (this.seen.has(event.ref))
      return;
    this.seen.add(event.ref);
    const sid = event.host.sessionID;
    if (!sid)
      return;
    const s = this.session(sid), item = { ref: event.ref, type: event.type, at: event.at, tool: event.tool, status: event.status, source: event.source, outputs: event.outputs };
    if (event.type === "context.checkpoint" && validSnapshotIdentity(event.snapshot_identity) && (!validSnapshotIdentity(s.recallSnapshotIdentity) || event.snapshot_identity.observed_at >= s.recallSnapshotIdentity.observed_at)) {
      s.recallSnapshotIdentity = event.snapshot_identity;
    }
    s.recent = keep(s.recent, item, 32);
    if (event.type === "tool.after" && !event.tool?.startsWith("trace_"))
      s.recentTools = keep(s.recentTools ?? [], item, 32);
    if (!s.identityRef || event.at > s.lastActivity || event.at === s.lastActivity && event.ref.localeCompare(s.identityRef) > 0) {
      Object.assign(s, event.host);
      s.lastActivity = event.at;
      s.identityRef = event.ref;
    }
    if (event.type === "trace.note") {
      const noteItem = { ...item, ...event.note };
      s.notes = keep(s.notes, noteItem, 64);
      if (!s.milestones)
        s.milestones = [];
      const isMilestone = Boolean(event.note?.milestone || event.note?.supersedes?.length || ["decision", "unresolved", "baseline", "handoff", "correction", "blocker", "verification", "state_change"].includes(event.note?.kind));
      if (isMilestone) {
        if (!s.milestones.some((m) => m.ref === noteItem.ref)) {
          s.milestones.push(noteItem);
          s.milestones.sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref));
        }
        if (s.milestones.length > 256) {
          const allSuperseded = new Set(s.milestones.flatMap((m) => (m.supersedes ?? []).concat(m.milestone?.supersedes ?? [])));
          const unsuperseded = s.milestones.filter((m) => !allSuperseded.has(m.ref));
          const superseded = s.milestones.filter((m) => allSuperseded.has(m.ref)).slice(-32);
          s.milestones = [...unsuperseded, ...superseded].sort((a, b) => a.at - b.at || a.ref.localeCompare(b.ref));
        }
      }
    }
    if (event.type === "trace.intent") {
      const cur = s.intent;
      if (cur && cur.at === event.at && cur.ref !== event.ref) {
        const refs = [event.ref, cur.ref].sort();
        s.intent_conflicts = keep(s.intent_conflicts, { ref: refs.join("~"), at: event.at, refs }, 8);
      }
      if (!cur || event.at > cur.at || event.at === cur.at && event.ref.localeCompare(cur.ref) > 0)
        s.intent = { ...item, ...event.intent };
    }
    if (event.type === "tool.before") {
      if (!s.pending[event.callKey]?.terminal && !this.terminalCalls.has(event.callKey))
        s.pending[event.callKey] = { ...item, paths: event.paths, callKey: event.callKey };
    }
    if (event.type === "tool.after") {
      this.terminalCalls.add(event.callKey);
      s.pending[event.callKey] = { terminal: true, at: event.at };
    }
    const completed = Object.entries(s.pending).filter(([, v]) => v.terminal).sort((a, b) => b[1].at - a[1].at);
    for (const [key] of completed.slice(128))
      delete s.pending[key];
    if (event.type === "compaction") {
      const candidate = {
        ...item,
        ...event.compact,
        host_created_at: hostCreated ?? null,
        host_message_id: event.host.messageID ?? "",
        chronology_unknown: !Number.isFinite(hostCreated)
      };
      const a = candidate.host_created_at ?? -Infinity, b = s.compact?.host_created_at ?? -Infinity;
      if (!s.compact || a > b || a === b && candidate.host_message_id.localeCompare(s.compact.host_message_id) > 0)
        s.compact = candidate;
    }
    if (event.type === "tool.after" && event.tool === "review")
      s.reviews = keep(s.reviews ?? [], { ...item, callID: event.callID ?? null }, 4);
    if (event.type === "acp.block" && event.acp_block?.key) {
      const block = { ...event.acp_block, event_ref: event.ref, at: event.at };
      s.acpBlocks = [...(s.acpBlocks ?? []).filter((b) => b.key !== block.key), block].sort((x, y) => x.at - y.at || x.event_ref.localeCompare(y.event_ref)).slice(-32);
    }
    if (event.type === "session.lifecycle") {
      if (!s.observation || event.at > s.observation.at || event.at === s.observation.at && event.ref.localeCompare(s.observation.ref) > 0) {
        s.lifecycle = event.lifecycle;
        s.observation = { lifecycle: event.lifecycle, at: event.at, ref: event.ref, hostEventID: event.hostEventID ?? null };
      }
      if (event.lifecycle === "session.deleted")
        s.deleted = { ref: event.ref, at: event.at, hostEventID: event.hostEventID ?? null };
    }
    if (event.type === "coordination.advisory") {
      for (const peer of event.peers) {
        const target = this.session(peer);
        target.conflicts = keep(target.conflicts, { ...item, peers: event.peers, paths: event.paths, resources: event.resources }, 16);
      }
    }
    this.coverage.ingestSeq(sid, event.session_seq, event.type);
  }
  reconcileWatcherGaps() {
    this.coverage?.reconcileWatcherGaps?.();
  }
  async expand(ref, offset = 0, limit = 2048, metadataOnly = false) {
    if (!Number.isInteger(offset) || offset < 0 || !Number.isInteger(limit) || limit < 1 || limit > 24000)
      throw new Error("Invalid expansion range");
    if (typeof metadataOnly !== "boolean")
      throw new Error("Invalid metadata_only");
    if (typeof ref !== "string" || !refPattern.test(ref))
      throw new Error(`Invalid ref ${String(ref).slice(0, 80)}: expected evt_<64hex> or blob_<64hex>`);
    let event, data;
    if (ref.startsWith("evt_")) {
      event = await this.readEvent(ref);
      data = await this.readBlob(event.payload.ref);
    } else
      data = await this.readBlob(ref);
    const chunk = metadataOnly ? Buffer.alloc(0) : data.subarray(offset, offset + limit);
    const inlineRels = [
      event?.payload.ref,
      ...(event?.outputs ?? []).map((x) => x.ref),
      ...event?.note?.source_refs ?? [],
      ...event?.note?.supersedes ?? [],
      ...event?.note?.depends_on ?? [],
      ...event?.intent?.related_refs ?? [],
      ...event?.compact?.refs ?? [],
      ...(event?.preimages ?? []).map((p) => p.ref)
    ];
    const structured = { "trace.message": ["source_refs"], "trace.step": ["result_ref", "worker_source_refs"], "trace.step.result": ["source_refs", "binding_ref"] }[event?.type];
    if (structured && (event.payload?.bytes ?? Infinity) <= 65536) {
      try {
        const parsed = JSON.parse(data.toString());
        for (const key of structured) {
          const v = parsed?.[key];
          if (typeof v === "string" && refPattern.test(v))
            inlineRels.push(v);
          if (Array.isArray(v)) {
            for (const r of v)
              if (typeof r === "string" && refPattern.test(r))
                inlineRels.push(r);
          }
        }
      } catch (error) {
        this.warning("expand_structured_rels", error);
      }
    }
    if (event?.type === "coordination.advisory" && (event.payload?.bytes ?? Infinity) <= 65536) {
      try {
        for (const r of JSON.parse(data.toString())?.source_refs ?? [])
          if (refPattern.test(r))
            inlineRels.push(r);
      } catch (error) {
        this.warning("expand_advisory_rels", error);
      }
    }
    for (const id of [event?.reply_to, event?.proposal]) {
      const parentRef = this.mailEventRef(id);
      if (parentRef)
        inlineRels.push(parentRef);
    }
    let causal = null;
    if (event?.session_seq != null) {
      causal = {
        session_seq: event.session_seq,
        ...event.previous_event_ref ? { previous: event.previous_event_ref } : {},
        ...event.caused_by ? { caused_by: event.caused_by } : {},
        ...event.parent_event_ref ? { parent: event.parent_event_ref } : {}
      };
    }
    const children = [];
    if (ref.startsWith("evt_")) {
      for (const entry of this.index.values()) {
        if (children.length >= 16)
          break;
        if (entry.previous === ref || entry.causedBy === ref || entry.parent === ref)
          children.push(entry.ref);
      }
    }
    return {
      ref,
      payload_ref: event?.payload.ref ?? ref,
      sha256: hash(data),
      hash_verified: true,
      metadata_only: metadataOnly,
      offset,
      limit,
      returned_bytes: chunk.length,
      total_bytes: data.length,
      next_offset: offset + chunk.length < data.length ? offset + chunk.length : null,
      metadata: event ?? { sha256: hash(data), bytes: data.length },
      source: event?.source ?? null,
      related_refs: [...new Set(inlineRels.filter(Boolean))],
      ...causal ? { causal } : {},
      ...children.length ? { children } : {},
      text_blobs: event?.outputs ?? [],
      ...metadataOnly ? {} : { exact_utf8: chunk.toString("utf8"), exact_base64: chunk.toString("base64"), encoding: "utf8; base64 preserves page-boundary bytes" }
    };
  }
  async storageUsage() {
    const groups = {};
    async function walk(directory, group) {
      for (const entry of await fs5.readdir(directory, { withFileTypes: true })) {
        const filename = path5.join(directory, entry.name);
        if (entry.isDirectory())
          await walk(filename, group);
        else if (entry.isFile()) {
          const s = await fs5.stat(filename);
          group.objects++;
          group.bytes += s.size;
          group.allocated_file_bytes += s.blocks * 512;
        }
      }
    }
    for (const name of ["events", "blobs", "sessions", "recall", "intents", "state"]) {
      groups[name] = { objects: 0, bytes: 0, allocated_file_bytes: 0 };
      await walk(path5.join(this.root, name), groups[name]);
    }
    const disk = await fs5.statfs(this.root).catch(() => null);
    return {
      observed_at: Date.now(),
      consistency: "best_effort_snapshot; concurrent writes may change totals",
      total_bytes: Object.values(groups).reduce((n, g) => n + g.bytes, 0),
      object_count: Object.values(groups).reduce((n, g) => n + g.objects, 0),
      groups,
      filesystem_available_bytes: disk ? disk.bavail * disk.bsize : null,
      retention: "No automatic deletion or disk quota. File allocation excludes directory metadata."
    };
  }
}

// src/capture-worker.js
var post = (message) => parentPort.postMessage(message);
var noWatch = () => ({ on() {}, unref() {}, close() {} });
try {
  const store = await new Store(workerData.location, workerData.storeRoot, () => {}, { watch: noWatch }).init();
  post({ type: "ready", generation: workerData.generation });
  try {
    const markers = await store.drainCaptureLedgers(workerData.ledgerDir, workerData.generation);
    if (markers.length)
      post({ type: "ledgers-drained", markers, generation: workerData.generation });
  } catch (error) {
    post({ type: "ledger-error", error: String(error?.message ?? error) });
  }
  let writes = Promise.resolve();
  const handle = async (message) => {
    if (message.type === "shutdown") {
      await store.close();
      post({ type: "stopped", generation: workerData.generation });
      parentPort.close();
      return;
    }
    if (message.type === "ping") {
      post({ type: "pong", generation: workerData.generation });
      return;
    }
    if (message.type === "drain-ledgers") {
      try {
        const markers = await store.drainCaptureLedgers(workerData.ledgerDir, workerData.generation);
        post({ type: "ledgers-drained", markers, generation: workerData.generation });
      } catch (error) {
        post({ type: "ledger-error", error: String(error?.message ?? error) });
      }
      return;
    }
    if (message.type !== "envelopes")
      return;
    const started = Date.now();
    const persisted = {};
    let lastRef = null;
    for (const env of message.envelopes) {
      try {
        assertCanonicalEnvelope(env);
      } catch (error) {
        post({ type: "fatal", error: `poison envelope rejected: ${error.message}` });
        process.exitCode = 1;
        return;
      }
      const event = await store.persistEnvelope(env);
      persisted[event.host?.sessionID ?? "_"] = Math.max(persisted[event.host?.sessionID ?? "_"] ?? 0, event.session_seq ?? 0);
      lastRef = event.ref;
    }
    post({
      type: "ack",
      ids: message.envelopes.map((env) => env.env_id),
      persisted,
      indexed: message.envelopes.length,
      latencyMs: Date.now() - started,
      lastRef,
      generation: workerData.generation,
      storageTiming: storageTiming(),
      indexState: store.derivedIndex?.status() ?? null
    });
  };
  parentPort.on("message", (message) => {
    writes = writes.then(() => handle(message)).catch((error) => {
      post({ type: "fatal", error: String(error?.message ?? error) });
    });
  });
} catch (error) {
  post({ type: "fatal", error: String(error?.stack ?? error) });
  process.exitCode = 1;
}
