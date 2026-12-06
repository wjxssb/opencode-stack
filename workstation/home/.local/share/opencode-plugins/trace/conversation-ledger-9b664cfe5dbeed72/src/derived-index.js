// Phase D: persistent, disposable, rebuildable derived search index.
//
// CAS remains the ONLY authority. This SQLite index is a derived mirror of
// the in-memory ingested index: deleting it is always safe, and `rebuild()`
// recreates it from the authoritative in-memory state (itself rebuilt from
// CAS at startup). Any index failure degrades to memory-only operation —
// CAS reads and trace_expand never depend on it.
//
// Schema: `events` (structured fields) + `events_fts` (FTS5 over searchable
// text) + `meta` (rebuild watermark). FTS results are DISCOVERY candidates;
// verified evidence always goes through trace_expand (hash-checked bytes).
import { DatabaseSync } from 'node:sqlite';
import * as fs from 'node:fs/promises';
import path from 'node:path';

// bump when the projection (columns/FTS shape) changes -> rebuild (4: CJK bigram expansion;
// 5: an FTS row's rowid is its events.id, so replacing a ref's document is a rowid lookup)
const SCHEMA_VERSION = 5;

// Startup repair runs in committed slices of at most SLICE_MS of synchronous SQLite work, with an
// event-loop turn (setImmediate, not a microtask) between slices, so the host keeps serving I/O
// and timers while a large mirror is repaired. Measured 2026-10-07 on the production index
// (237,568 rows, Bun 1.4.2): the former single-transaction rebuild held the host event loop for
// 12.95 s when six events were missing, and replacing one FTS document by its UNINDEXED ref column
// scanned the whole FTS table (62-152 ms per write).
const SLICE_MS = 16;
const SCAN_PAGE = 2048;
const nextTurn = () => new Promise(resolve => setImmediate(resolve));

// node:sqlite bind contract: a bindable value is exactly null, string, number,
// bigint or Buffer. `undefined` and any object/array are REJECTED and — inside
// a transactional rebuild — reject one row poisons the whole rebuild. Every
// column therefore passes through a narrow normalizer; nothing unvalidated
// reaches StatementSync.run/.get/.all.
const bindText = value => (typeof value === 'string' ? value : null);
const bindInteger = value => (typeof value === 'number' && Number.isFinite(value) ? Math.trunc(value) : null);

// path column semantics: accept ONLY a primitive string. The first candidate
// that IS a string wins; otherwise NULL. Never String(object) — "[object
// Object]" would create garbage searchable paths. (Production defect
// 2026-09-21: an event with paths: [] made `paths[0]` undefined, and the
// `??` chain handed `undefined` — not null — to the bind.)
const firstStringPath = entry => {
  const candidates = [entry.source?.path, entry.source?.filePath, Array.isArray(entry.paths) ? entry.paths[0] : null];
  return candidates.find(value => typeof value === 'string') ?? null;
};

// One canonical row mapper for every events-table write (upsert + rebuild).
const indexRow = entry => ({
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
  json: JSON.stringify({ ...entry, hints: entry.hints ?? [] }),
});
const searchableText = entry => expandCjk([entry.type ?? '', entry.tool ?? '', entry.status ?? '', ...(entry.hints ?? [])].join(' ').slice(0, 4000));

// CJK recall (schema 4). FTS5's default unicode61 tokenizer keeps a run of
// CJK characters as ONE token, so a two-character word inside a longer run
// ("退磁" in "交流退磁方法") never matches; the trigram tokenizer needs >= 3
// characters and most Chinese words have 2. Measured on the production
// index (103,492 events): see docs/CJK-SEARCH.md. The indexed text keeps
// the original (Latin tokens unchanged) and appends each CJK run's character
// bigrams; queries turn each CJK run into the adjacent bigram phrase.
const CJK_RUN = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]+/gu;
const cjkBigrams = run => {
  const chars = [...run];
  const out = [];
  for (let i = 0; i + 1 < chars.length; i++) out.push(chars[i] + chars[i + 1]);
  return out;
};
export const expandCjk = text => {
  const extra = [];
  for (const m of text.matchAll(CJK_RUN)) if ([...m[0]].length >= 2) extra.push(cjkBigrams(m[0]).join(' '));
  return extra.length ? `${text}\n${extra.join(' ')}` : text;
};
const quote = s => `"${s.replace(/"/g, '""')}"`;
/** Free text -> FTS5 query: every whitespace word must match (implicit AND);
 *  CJK parts become adjacent-bigram phrases, other parts plain phrases. */
export const ftsQuery = text => {
  const words = [];
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    let rest = word;
    const parts = [];
    for (const m of word.matchAll(CJK_RUN)) {
      const chars = [...m[0]];
      parts.push(chars.length >= 2 ? quote(cjkBigrams(m[0]).join(' ')) : quote(m[0]));
      rest = rest.replace(m[0], ' ');
    }
    for (const piece of rest.split(/\s+/)) if (/[\p{L}\p{N}]/u.test(piece)) parts.push(quote(piece));
    if (parts.length) words.push(parts.join(' '));
  }
  return words.join(' ');
};

const SCHEMA = `
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, session TEXT, seq INTEGER, at INTEGER, type TEXT,
  tool TEXT, status TEXT, path TEXT, caused_by TEXT, previous TEXT,
  parent TEXT, payload_ref TEXT, json TEXT);
CREATE INDEX IF NOT EXISTS ev_session ON events(session);
CREATE INDEX IF NOT EXISTS ev_type ON events(type);
CREATE INDEX IF NOT EXISTS ev_tool ON events(tool);
CREATE INDEX IF NOT EXISTS ev_caused ON events(caused_by);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(ref UNINDEXED, text);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
`;

const COLUMNS = ['session', 'seq', 'at', 'type', 'tool', 'status', 'path', 'caused_by', 'previous', 'parent', 'payload_ref', 'json'];
const values = row => COLUMNS.map(column => row[column]);
const busy = error => /SQLITE_BUSY|database is locked/.test(String(error?.code ?? '') + ' ' + String(error?.message ?? ''));

export class DerivedIndex {
  constructor(store, dir) {
    this.store = store;
    this.dir = dir;
    this.db = null;
    this.state = 'closed';          // closed | ready | error | rebuilding
    this.error = null;
    this.rebuilds = 0;
    this.persistedCount = 0;        // watermark: rows mirrored from CAS
    this.transactions = 0; this.busyErrors = 0; this.transactionTimes = [];
    this.job = null;                // the one running reconcile/rebuild
    this.repair = null;             // { kind, phase, done, total } while a job runs
    this.closing = false;
    this.statements = null;
  }

  async open() {
    try {
      await fs.mkdir(this.dir, { recursive: true, mode: 0o700 });
      this.closing = false;
      this.db = new DatabaseSync(path.join(this.dir, 'index.db'));
      // Phase G soak advisory: the host (read-mostly) and the capture writer
      // (single writer) share this DB; a busy timeout turns rare lock
      // contention into a short wait instead of an immediate SQLITE_BUSY.
      this.db.exec('PRAGMA busy_timeout = 2000');
      this.db.exec(SCHEMA);
      let version = this.db.prepare("SELECT v FROM meta WHERE k='schema_version'").get()?.v ?? null;
      this.persistedCount = Number(this.db.prepare("SELECT v FROM meta WHERE k='cas_count'").get()?.v ?? 0);
      const rowCount = Number(this.db.prepare('SELECT count(*) AS n FROM events').get().n);
      // One docsize row per FTS document; count(*) on the FTS table itself reads every document (70 ms at 237k rows).
      const ftsCount = Number(this.db.prepare('SELECT count(*) AS n FROM events_fts_docsize').get().n);
      // A new, empty mirror is stamped now, so a fill interrupted later is still a known layout: every committed
      // slice keeps events, FTS and cas_count equal, and the next open reconciles the remainder.
      if (version === null && rowCount === 0 && ftsCount === 0) {
        this.db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_version', ?)").run(String(SCHEMA_VERSION));
        version = String(SCHEMA_VERSION);
      }
      this.staleVersion = Number(version) !== SCHEMA_VERSION;
      if (rowCount !== this.persistedCount || ftsCount !== rowCount) this.staleVersion = true;
      this.state = 'ready';
      return !this.staleVersion;
    } catch (error) {
      try { this.db?.close(); } catch {}
      this.db = null; this.state = 'error'; this.error = String(error?.message ?? error).slice(0, 200);
      return false;
    }
  }

  #prepared() {
    if (this.statements?.db === this.db) return this.statements;
    const db = this.db;
    this.statements = {
      db,
      find: db.prepare('SELECT id FROM events WHERE ref = ?'),
      insert: db.prepare(`INSERT INTO events (ref, ${COLUMNS.join(', ')}) VALUES (?${', ?'.repeat(COLUMNS.length)})`),
      update: db.prepare(`UPDATE events SET ${COLUMNS.map(column => `${column} = ?`).join(', ')} WHERE id = ?`),
      remove: db.prepare('DELETE FROM events WHERE id = ?'),
      ftsInsert: db.prepare('INSERT INTO events_fts (rowid, ref, text) VALUES (?,?,?)'),
      ftsRemove: db.prepare('DELETE FROM events_fts WHERE rowid = ?'),
      count: db.prepare("SELECT v FROM meta WHERE k='cas_count'"),
      setCount: db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('cas_count', ?)"),
      page: db.prepare('SELECT id, ref FROM events WHERE id > ? ORDER BY id LIMIT ?'),
    };
    return this.statements;
  }

  /** One transaction over `work(statements, count) -> count`. cas_count is read inside the transaction, so it stays
   *  exact when another connection (the capture worker) writes the same file. */
  #transaction(work) {
    const s = this.#prepared();
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const count = work(s, Number(s.count.get()?.v ?? 0));
      s.setCount.run(String(count));
      this.db.exec('COMMIT');
      this.persistedCount = count;
    } catch (error) {
      try { this.db?.exec('ROLLBACK'); } catch {}
      throw error;
    }
  }

  /** Writes one entry: a known ref keeps its id and replaces its row and FTS document (one logical FTS row per ref);
   *  a new ref is inserted. Returns the updated unique-ref count. */
  #write(s, entry, count) {
    const row = indexRow(entry);
    if (row.ref == null) return count; // refless entry cannot be indexed, never poisons a batch
    const known = s.find.get(row.ref);
    let id;
    if (known) {
      id = known.id;
      s.update.run(...values(row), id);
      s.ftsRemove.run(id);
    } else {
      id = s.insert.run(row.ref, ...values(row)).lastInsertRowid;
      count++;
    }
    s.ftsInsert.run(id, row.ref, searchableText(entry));
    return count;
  }

  #fail(error) {
    if (busy(error)) this.busyErrors++;
    this.state = 'error'; this.error = String(error?.message ?? error).slice(0, 200);
    try { this.db?.close(); } catch {}
    this.db = null; this.statements = null; // degrade honestly; memory index remains authoritative for queries
  }

  /** Write-through upsert from store.indexEvent. Degrades to memory-only. */
  upsert(entry) {
    if (!this.db || this.state === 'error') return;
    const started = performance.now();
    try {
      this.#transaction((s, count) => this.#write(s, entry, count));
      this.transactions++;
    } catch (error) {
      this.#fail(error);
    } finally {
      this.transactionTimes.push(performance.now() - started);
      if (this.transactionTimes.length > 512) this.transactionTimes.shift();
    }
  }

  /** Makes the mirror hold exactly the in-memory index's refs: writes the missing ones and removes rows memory does
   *  not have. Entries are immutable per ref, so present rows are kept. Queries stay available (rows are always a
   *  committed subset of the authoritative index). */
  reconcile() { return this.#run('reconcile'); }

  /** Full rebuild from the authoritative in-memory index (itself from CAS). Queries return nothing until it ends. */
  rebuild() { return this.#run('rebuild'); }

  #run(kind) {
    if (this.job) return this.job; // single flight: a second caller shares the running job
    if (!this.db) return Promise.resolve({ rebuilt: false, reason: this.error ?? 'index unavailable' });
    const job = this.#sync(kind).finally(() => { this.job = null; this.repair = null; });
    this.job = job;
    return job;
  }

  async #sync(kind) {
    const db = this.db;
    const full = kind === 'rebuild';
    if (full) this.state = 'rebuilding';
    const stopped = () => this.closing || this.db !== db;
    const aborted = () => ({ rebuilt: false, reason: this.db === db && !this.closing ? 'index unavailable' : 'closed during repair' });
    try {
      // Scan: ids of rows to remove, and the refs already mirrored. Upserts that land between pages are memory refs,
      // so the scan can only see them as present.
      this.repair = { kind, phase: 'scan', done: 0, total: null };
      const remove = [], present = new Set();
      for (let after = 0, more = true; more;) {
        const started = performance.now();
        while (more && performance.now() - started < SLICE_MS) {
          const rows = this.#prepared().page.all(after, SCAN_PAGE);
          for (const row of rows) {
            if (full || !this.store.index.has(row.ref)) remove.push(row);
            else present.add(row.ref);
          }
          this.repair.done += rows.length;
          more = rows.length === SCAN_PAGE;
          if (rows.length) after = rows.at(-1).id;
        }
        if (more) { await nextTurn(); if (stopped()) return aborted(); }
      }
      // A reconcile removes only rows whose authoritative event file is gone. A row for an event this process has not
      // ingested yet (another process's writer mirrored it first) stays.
      if (!full) {
        const root = this.store.root;
        const kept = await Promise.all(remove.map(row => root
          ? fs.access(path.join(root, 'events', `${row.ref}.json`)).then(() => true, () => false)
          : false));
        if (stopped()) return aborted();
        for (let i = remove.length - 1; i >= 0; i--) if (kept[i]) remove.splice(i, 1);
      }
      this.repair = { kind, phase: 'remove', done: 0, total: remove.length };
      for (let i = 0; i < remove.length;) {
        const started = performance.now();
        this.#transaction((s, count) => {
          for (; i < remove.length && performance.now() - started < SLICE_MS; i++) {
            count -= Number(s.remove.run(remove[i].id).changes);
            s.ftsRemove.run(remove[i].id);
          }
          return count;
        });
        this.repair.done = i;
        if (i < remove.length) { await nextTurn(); if (stopped()) return aborted(); }
      }
      // Write: memory entries the scan did not find. A Map iterator also visits entries ingested during the yields;
      // writing one that an upsert already mirrored replaces it in place.
      const missing = this.store.index.size - present.size;
      this.repair = { kind, phase: 'write', done: 0, total: missing };
      const entries = this.store.index.values();
      for (let next = entries.next(); !next.done;) {
        const started = performance.now();
        this.#transaction((s, count) => {
          for (; !next.done && performance.now() - started < SLICE_MS; next = entries.next()) {
            if (present.has(next.value.ref)) continue;
            count = this.#write(s, next.value, count);
            this.repair.done++;
          }
          return count;
        });
        if (!next.done) { await nextTurn(); if (stopped()) return aborted(); }
      }
      // Verified inside one transaction, so a concurrent writer on another connection cannot fake a mismatch.
      let rows;
      this.#transaction((_, count) => {
        rows = Number(db.prepare('SELECT count(*) AS n FROM events').get().n);
        const documents = Number(db.prepare('SELECT count(*) AS n FROM events_fts_docsize').get().n);
        if (rows !== count || documents !== rows) throw new Error(`derived mirror inconsistent after ${kind}: events=${rows} fts=${documents} cas_count=${count}`);
        db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_version', ?)").run(String(SCHEMA_VERSION));
        db.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES ('built_at', ?)").run(String(Date.now()));
        return count;
      });
      this.state = 'ready'; this.error = null;
      if (full) { this.rebuilds++; return { rebuilt: true, indexed: rows, schema_version: SCHEMA_VERSION }; }
      return { reconciled: true, indexed: rows, written: this.repair.done, removed: remove.length, schema_version: SCHEMA_VERSION };
    } catch (error) {
      if (this.db === db) this.#fail(error);
      return { rebuilt: false, reason: this.error ?? String(error?.message ?? error).slice(0, 200) };
    }
  }

  /**
   * FTS candidate refs for free text. Discovery only — never evidence.
   * Returns refs whose indexed text matches; callers must still verify
   * through trace_expand for proof.
   */
  ftsCandidates(text, limit = 50) {
    if (!this.db || this.state !== 'ready' || !text) return [];
    try {
      const query = ftsQuery(text);
      if (!query) return [];
      // bm25-ranked (FTS5 `rank`); one row per ref is maintained by upsert/rebuild
      const refs = this.db.prepare('SELECT ref FROM events_fts WHERE events_fts MATCH ? ORDER BY rank LIMIT ?').all(query, limit).map(r => r.ref);
      return [...new Set(refs)];
    } catch { return []; }
  }

  /** Structured candidate refs (path/tool/session/causal filters). */
  structured(filters = {}, limit = 50) {
    if (!this.db || this.state !== 'ready') return [];
    const where = [], args = [];
    // Query filters are never persisted data: normalize to SQLite-bindable
    // primitives (string/number) and ignore anything else rather than letting
    // an object/array reach a bind and flip the whole index to error.
    const bindable = value => (typeof value === 'string' || typeof value === 'number' ? value : null);
    for (const [col, value] of [['session', filters.session], ['type', filters.type], ['tool', filters.tool], ['status', filters.status], ['caused_by', filters.caused_by], ['previous', filters.previous], ['parent', filters.parent]]) {
      const bound = bindable(value);
      if (bound != null) { where.push(`${col} = ?`); args.push(bound); }
    }
    if (typeof filters.path === 'string' && filters.path) { where.push('path LIKE ?'); args.push(`%${filters.path}%`); }
    if (!where.length) return [];
    const max = bindInteger(limit) ?? 50;
    try {
      return this.db.prepare(`SELECT ref FROM events WHERE ${where.join(' AND ')} LIMIT ?`).all(...args, max).map(r => r.ref);
    } catch { return []; }
  }

  status() {
    // A writer-only store (T4 capture worker) holds no in-memory index: report no memory count, not 0.
    const memory = this.store.writerOnly ? null : this.store.index.size;
    // Last-known mirror watermark (in-memory, survives db handle loss) so a
    // suppressed/failing writer still reports honest lag instead of null.
    const persisted = this.persistedCount ?? null;
    const times = [...this.transactionTimes].sort((a, b) => a - b);
    const at = p => times.length ? times[Math.min(times.length - 1, Math.floor(p * times.length))] : null;
    return {
      enabled: !!this.db, state: this.state, error: this.error, rebuilds: this.rebuilds,
      repair: this.repair ? { ...this.repair } : null,
      indexed_through: persisted, memory_events: memory,
      index_lag: persisted == null || memory == null ? null : Math.max(0, memory - persisted),
      mode: this.store.writerOnly ? 'writer_only' : 'full',
      backend: 'node:sqlite (FTS5)',
      transactions: this.transactions, busy_errors: this.busyErrors, busy_timeout_ms: 2000,
      transaction_ms: { p50: at(.5), p95: at(.95), p99: at(.99), samples: times.length,
        meaning: 'wall duration including any SQLite busy wait; wait is not separately attributed' },
      meaning: 'derived mirror only; CAS is authoritative; FTS results are candidates, evidence via trace_expand',
    };
  }

  /** Stops a running repair at its next slice boundary (its committed slices stay valid), then closes. */
  async close() {
    this.closing = true;
    await this.job;
    try { this.db?.close(); } catch {}
    this.db = null; this.statements = null; this.state = 'closed';
  }
}
