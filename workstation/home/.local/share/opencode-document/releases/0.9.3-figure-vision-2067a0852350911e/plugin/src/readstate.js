// Unchanged re-reads (v2; Claude Code parity: Read answers "file unchanged
// since last read" instead of resending content the model already has —
// readFileState dedup, cleared on compaction).
//
// A re-read is answered with a short stub only when ALL of these hold:
//   - same session, same document bytes (sha256), same request (view, range,
//     query, locator, cursor, tier, limit, token budget)
//   - the earlier result was complete (nothing pending in the background)
//   - that earlier result is still in the model's context: its result id
//     (dr-<16 hex>) appears in the messages the host sent on the LATEST
//     request of this session (session `context` hook). Compaction, ACP
//     compression or pruning removes it from those messages, so the stub is
//     never sent for content the model no longer sees; lifecycle events
//     (compaction started / compacted / context compressed) clear the
//     session eagerly as well.
// Without a context observation (hosts without the hook, tests) nothing is
// ever deduplicated.
import crypto from 'node:crypto';

const visible = new Map(); // sessionID -> Set(result ids in the latest request)
const reads = new Map(); // sessionID -> Map(key -> {id, at})
const MAX_SESSIONS = 256;
const ID_RE = /dr-[0-9a-f]{16}/g;

export function newResultId() {
  return `dr-${crypto.randomBytes(8).toString('hex')}`;
}

function bounded(map, key, value) {
  map.delete(key);
  map.set(key, value);
  if (map.size > MAX_SESSIONS) map.delete(map.keys().next().value);
}

/** Session `context` hook sink (read-only): which result ids the model sees. */
export function observeContext(event) {
  const sid = event?.sessionID;
  if (typeof sid !== 'string' || !Array.isArray(event.messages)) return;
  const ids = new Set();
  for (const m of event.messages) {
    if (m?.role !== 'tool') continue; // results only: an id quoted by the model proves nothing
    let text;
    try { text = JSON.stringify(m.content ?? m); } catch { continue; }
    for (const id of text.match(ID_RE) ?? []) ids.add(id);
  }
  bounded(visible, sid, ids);
}

const CLEARING = new Set(['session.compaction.started', 'session.compacted', 'session.compaction.ended', 'session.context.compressed', 'session.deleted']);

/** Host event sink: compaction-like events forget the session. */
export function observeEvent(event) {
  if (!CLEARING.has(event?.type)) return;
  const data = event.properties ?? event.data ?? {};
  const sid = data.sessionID ?? data.info?.id;
  if (typeof sid !== 'string') return;
  visible.delete(sid);
  reads.delete(sid);
}

export function requestKey(parts) {
  return crypto.createHash('sha256').update(JSON.stringify(parts)).digest('hex');
}

/** The earlier result id when the same read is still in the model's context. */
export function unchanged(sessionID, key) {
  if (typeof sessionID !== 'string') return null;
  const hit = reads.get(sessionID)?.get(key);
  if (!hit) return null;
  return visible.get(sessionID)?.has(hit.id) ? hit.id : null;
}

export function remember(sessionID, key, id) {
  if (typeof sessionID !== 'string') return;
  const m = reads.get(sessionID) ?? new Map();
  m.set(key, { id, at: Date.now() });
  if (m.size > 1024) m.delete(m.keys().next().value);
  bounded(reads, sessionID, m);
}

// test seam
export function _resetReadState() { visible.clear(); reads.clear(); }
