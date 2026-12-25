// Where an over-budget evidence reference reads its original: Core's own record of a settled tool call, or a media file.
// Read-only, and only by exact identity when a reference is bound or asked for. It never writes, lists conversations,
// or searches across a transcript: at most one conversation's assistant rows, when a receipt has no message id.
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs/promises';
import { existsSync, constants as fsConstants } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { hash, stable } from './util.js';
import { isSensitiveFilePath } from './file-privacy.js';
import { archivedNames, mediaArchiveDirectory, MEDIA_FILE_MAX_BYTES } from './media-files.js';

/** Mirrors Core: OPENCODE_DB, else <opencode data root>/opencode.db. */
export function nativeDatabase(env = process.env) {
  const data = env.OPENCODE_DATA_ROOT ?? path.join(env.XDG_DATA_HOME || path.join(os.homedir(), '.local', 'share'), 'opencode');
  const file = env.OPENCODE_DB ?? 'opencode.db';
  return file === ':memory:' ? null : path.isAbsolute(file) ? file : path.join(data, file);
}

const GONE = { status: 'gone' }, UNAVAILABLE = { status: 'unavailable' };
// One conversation's effect rows in Core's obligation log, by its (session_id, seq) index.
// The tool parts with one call id in one stored message, by the message's primary key; json_quote keeps each field JSON.
export const CORE_PARTS_QUERY = `SELECT json_extract(part.value,'$.name') AS name, json_extract(part.value,'$.state.status') AS status,
  json_quote(json_extract(part.value,'$.state.input')) AS input, json_quote(json_extract(part.value,'$.state.error')) AS error,
  coalesce(json_extract(part.value,'$.state.metadata.native_execution_id'),json_extract(part.value,'$.state.error.metadata.native_execution_id')) AS native_id,
  CASE WHEN length(json_extract(part.value,'$.state.content'))<=262144 THEN json_quote(json_extract(part.value,'$.state.content')) END AS content
  FROM session_message, json_each(session_message.data,'$.content') AS part
  WHERE session_message.id=? AND session_message.session_id=? AND json_extract(part.value,'$.type')='tool' AND json_extract(part.value,'$.id')=?`;
export const CORE_EFFECTS_QUERY = "SELECT subject, status, actor, cause, reason, related, seq, time_created FROM session_obligation_log WHERE session_id=? AND kind='effect' ORDER BY seq, id";
// Which bytes of a settled tool call a reference means. Core rewrites a result after the tool hooks run (notes, normalized
// images, printed JSON), so these come from the record itself, never from what the hook saw.
export function partBytes(part, location, expected) {
  const state = part?.state, enclosing = (part?.name ?? part?.tool) !== location.tool ? part?.name ?? part?.tool : undefined;
  if (!state || !['completed', 'error'].includes(state.status)) return { status: 'pending' };
  const content = typeof state.content === 'string' ? [{ type: 'text', text: state.content }] : Array.isArray(state.content) ? state.content : [];
  if (location.part === 'file') {
    const files = content.filter(x => x?.type === 'file' && typeof x.uri === 'string').map(x => ({ mime: x.mime, base64: /^data:[^,]*;base64,(.*)$/s.exec(x.uri)?.[1] }))
      .filter(x => x.base64 !== undefined).map(x => ({ mime: x.mime, bytes: Buffer.from(x.base64, 'base64') }));
    // Position means nothing in a call that encloses this one: only its own bytes will do there.
    const file = files.find(x => expected && hash(x.bytes) === expected) ?? (enclosing ? undefined : files[location.index ?? 0]);
    return file ? { status: 'found', bytes: file.bytes, mime: file.mime, ...(enclosing ? { enclosing } : {}) } : GONE;
  }
  const bytes = Buffer.from(state.status === 'error' ? stable(state.error ?? null) : content.filter(x => x?.type === 'text' && typeof x.text === 'string').map(x => x.text).join('\n'));
  const metadata = state.metadata ?? state.error?.metadata ?? {};
  return { status: 'found', bytes, ...(enclosing ? { enclosing } : {}), ...(metadata.truncated === true ? { native_truncated: true } : {}),
    ...(typeof metadata.outputPath === 'string' ? { output_path: metadata.outputPath } : {}) };
}

export function nativeRecords({ file = nativeDatabase() } = {}) {
  // `memo` keeps one pass from reparsing a large message once per attachment.
  const readNative = (location, expected, memo) => {
    if (!file || !existsSync(file)) return UNAVAILABLE;
    const key = `${location.session_id}\0${location.message_id ?? location.call_id}`;
    let content = memo?.get(key), db;
    try {
      if (!content) {
        db = new DatabaseSync(file, { readOnly: true }); db.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=50;');
        const rows = location.message_id
          ? db.prepare('SELECT data FROM session_message WHERE id=? AND session_id=?').all(location.message_id, location.session_id)
          : db.prepare("SELECT data FROM session_message WHERE session_id=? AND type='assistant' AND instr(data,?)>0 LIMIT 8").all(location.session_id, JSON.stringify(location.call_id));
        content = rows.flatMap(row => JSON.parse(row.data).content ?? []);
        memo?.set(key, content);
      }
      // A tool called from inside Code Mode shares the id of its execute call and has no record of its own: Core keeps
      // what the code returned. That record is the one to point at, and the reader is told it encloses this call.
      const parts = content.filter(p => p?.type === 'tool' && p.id === location.call_id);
      const own = parts.filter(p => (p.name ?? p.tool) === location.tool);
      return own.length === 1 ? partBytes(own[0], location, expected) : parts.length === 1 ? partBytes(parts[0], location, expected) : GONE;
    } catch { return UNAVAILABLE; } finally { try { db?.close(); } catch {} }
  };
  // A media file: Core's content-addressed archive holds it under its hash; the named path may since hold other bytes.
  const readFile = async (location, expected, directory = mediaArchiveDirectory()) => {
    try {
      const name = (await archivedNames(directory)).find(x => x.startsWith(`${expected}.`));
      if (name) { const bytes = await fs.readFile(path.join(directory, name)); if (hash(bytes) === expected) return { status: 'found', bytes }; }
    } catch { /* the named path is the other place it can be */ }
    if (isSensitiveFilePath(location.path)) return GONE;
    try {
      const real = await fs.realpath(location.path);
      if (isSensitiveFilePath(real)) return GONE;
      const handle = await fs.open(real, fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK);
      try { const info = await handle.stat(); return info.isFile() && info.size <= MEDIA_FILE_MAX_BYTES ? { status: 'found', bytes: await handle.readFile() } : GONE; }
      finally { await handle.close(); }
    } catch (error) { return ['ENOENT', 'ENOTDIR', 'ELOOP'].includes(error?.code) ? GONE : UNAVAILABLE; }
  };
  // One read-only connection to Core's database for the two reads below, opened on first use and kept: under Bun a closed
  // connection that ran a statement is only released by a full GC, so a connection per read would pile up.
  let shared;
  const core = () => {
    if (!file || !existsSync(file)) return null;
    if (!shared) { shared = new DatabaseSync(file, { readOnly: true }); shared.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=50;'); }
    return shared;
  };
  const failed = () => { try { shared?.close(); } catch {} shared = undefined; return UNAVAILABLE; };
  // Core's own record of tool calls whose external effects were unknown (an interruption), and of their reconciliation
  // (obligation_resolve effects, or the host): one conversation's kind='effect' rows of session_obligation_log, read by
  // its session index. Core never publishes these to plugins, so this read is the only way Trace sees them. Core 5.53
  // writes {status:'unknown', actor:'host', cause:'tool_interrupted', subject:<call id>, related:<tool>} when it stops a
  // call (once per call id), then {status:'reconciled', subject:<call id>} for each reconciliation. recorded_at is when
  // Core stopped the call: a call that began after it is another call under a repeated id.
  const effects = sessionID => {
    try {
      const db = core();
      if (!db) return UNAVAILABLE;
      const bySubject = new Map();
      for (const row of db.prepare(CORE_EFFECTS_QUERY).all(sessionID)) {
        const entry = bySubject.get(row.subject) ?? { subject: row.subject, recorded: row.status, recorded_at: row.time_created, tool: row.related ?? null, reconciled: null };
        if (row.status === 'reconciled') entry.reconciled = { actor: row.actor, cause: row.cause, reason: row.reason ?? null, seq: row.seq,
          at: new Date(row.time_created).toISOString() };
        bySubject.set(row.subject, entry);
      }
      return { status: 'found', effects: bySubject };
    } catch { return failed(); }
  };
  // The tool parts of stored messages that pending calls name, by primary key: what finalize reconciles against. Core
  // 5.53's plugin session API has no message reader (packages/plugin/src/promise/adapter.ts), so without this read
  // reconcilePending checked nothing (2026-11-11: checked 0, unresolved 2). A message row can hold tens of megabytes of
  // tool results: SQLite picks the named parts and their small fields, and content over 256 KiB stays unread.
  const messages = (sessionID, wanted) => {
    try {
      const db = core();
      if (!db) return UNAVAILABLE;
      const read = db.prepare(CORE_PARTS_QUERY), exists = db.prepare('SELECT 1 AS found FROM session_message WHERE id=? AND session_id=?'), found = new Map();
      const json = text => (text === null ? null : JSON.parse(text)) ?? undefined;
      for (const [id, calls] of wanted) {
        if (!exists.get(id, sessionID)) continue;
        const content = [];
        for (const call of calls) for (const row of read.all(id, sessionID, call)) {
          const error = json(row.error);
          content.push({ type: 'tool', id: call, name: row.name, state: { status: row.status, input: json(row.input), ...(error === undefined ? {} : { error }),
            ...(row.native_id ? { metadata: { native_execution_id: row.native_id } } : {}), ...(json(row.content) === undefined ? {} : { content: json(row.content) }) } });
        }
        found.set(id, { id, sessionID, content });
      }
      return { status: 'found', messages: found };
    } catch { return failed(); }
  };
  return { readNative, effects, messages, read: async (location, expected) => location.store === 'file' ? readFile(location, expected) : readNative(location, expected) };
}
