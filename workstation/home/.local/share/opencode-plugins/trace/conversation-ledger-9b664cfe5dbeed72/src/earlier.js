// Earlier work in the same workspace: what other conversations here left open (goals that FAIL, are UNMEASURED or STALE, with
// their measure and findings) and the references they measured against, with their anchors. Goal state has one owner, Trace; a new
// conversation continuing the same work sees it at its start instead of starting blind (2026-11-09: "目标 差距 对比就能一直不遗忘").
// Each ledger publishes what it leaves open as one small file, `<workspace>/open/<its directory>.json`, when its goals, references
// or anchors change, and removes the file when nothing is left open. A conversation reads that directory, which is usually absent,
// never its siblings' databases (2026-11-10 audit: every request in a conversation without goals listed all 1,283 sibling ledgers
// of /home/frank, 8-11 ms, and opened up to 12 of them).
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import path from 'node:path';

export const EARLIER_LIMITS = Object.freeze({ conversations: 3, inspect: 12, days: 14, goals: 6, references: 4, anchors: 4, findings: 2, reciteBytes: 900, fileBytes: 64 * 1024 });
const OPEN = new Set(['FAIL', 'UNMEASURED', 'STALE']);
const ENTRY = /^[a-f0-9]{64}\.json$/;
const one = (value, max) => { const text = String(value ?? '').replace(/\s+/g, ' ').trim(); return text.length <= max ? text : `${text.slice(0, max - 1)}…`; };
const rows = (db, sql) => { try { return db.prepare(sql).all().map(r => JSON.parse(r.json)); } catch { return []; } };

export const openDirectory = ledgerRoot => path.join(path.dirname(ledgerRoot), 'open');
export const openEntry = ledgerRoot => path.join(openDirectory(ledgerRoot), `${path.basename(ledgerRoot)}.json`);

/** What one ledger (its open database) leaves open, or null when it leaves nothing. */
export function openWorkOf(db) {
  const state = JSON.parse(db.prepare('SELECT json FROM ledger LIMIT 1').get()?.json ?? 'null');
  if (!state?.conversation_id) return null;
  const goals = rows(db, 'SELECT json FROM goals ORDER BY seq DESC').filter(g => OPEN.has(g.status)).slice(0, EARLIER_LIMITS.goals)
    .map(g => ({ key: g.key, status: g.status, ...(g.title ? { title: one(g.title, 80) } : {}), ...(g.summary ? { summary: one(g.summary, 160) } : {}),
      ...(g.measure ? { measure: g.measure } : {}), ...(g.target ? { target: g.target } : {}),
      ...(g.findings?.length ? { findings: g.findings.slice(0, EARLIER_LIMITS.findings).map(f => ({ where: one(f.where, 80), what: one(f.what, 140) })) } : {}) }));
  const references = rows(db, 'SELECT json FROM refs ORDER BY seq DESC').filter(r => !r.removed_at)
    .filter(r => (r.anchors ?? []).some(a => !a.removed_at) || goals.some(g => g.key === r.handle || g.key.startsWith(`${r.handle}#`)))
    .slice(0, EARLIER_LIMITS.references)
    .map(r => ({ ref: r.handle, kind: r.kind, title: one(r.title, 60), ...(r.media ? { media: r.media } : {}),
      anchors: (r.anchors ?? []).filter(a => !a.removed_at).slice(-EARLIER_LIMITS.anchors).map(a => ({ key: `${r.handle}#${a.fragment}`, note: one(a.note, 100), ...(a.media ? { media: a.media } : {}) })) }));
  if (!goals.length && !references.length) return null;
  return { session: state.conversation_id, goals, references };
}

/** Publish this ledger's open work, or withdraw it when nothing is open. The entry is derived: the next change rewrites it. */
export function publishOpenWork(ledgerRoot, db) {
  const file = openEntry(ledgerRoot), left = openWorkOf(db);
  if (!left) { try { unlinkSync(file); } catch {} return null; }
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.${process.pid}.tmp`;
  writeFileSync(temporary, JSON.stringify({ ...left, at: new Date().toISOString() }), { mode: 0o600 });
  renameSync(temporary, file);
  return left;
}

/** The newest few other conversations of `ledgerRoot`'s workspace that left something open, from the open-work entries. */
export function earlierWork(ledgerRoot, { now = Date.now(), limits = EARLIER_LIMITS } = {}) {
  const dir = openDirectory(ledgerRoot), own = path.basename(openEntry(ledgerRoot));
  let names = [];
  try { names = readdirSync(dir); } catch { return []; }
  const since = now - limits.days * 86400000;
  const candidates = names.filter(n => n !== own && ENTRY.test(n)).flatMap(n => {
    const file = path.join(dir, n);
    try { const s = statSync(file); return s.mtimeMs >= since && s.size <= limits.fileBytes ? [{ file, at: s.mtimeMs, ledger: path.join(path.dirname(ledgerRoot), n.slice(0, 64), 'ledger.sqlite') }] : []; }
    catch { return []; }
  }).sort((a, b) => b.at - a.at).slice(0, limits.inspect);
  const out = [];
  for (const c of candidates) {
    // An entry whose ledger is gone (retention removed it) names nothing that can be adopted.
    if (!existsSync(c.ledger)) continue;
    try {
      const left = JSON.parse(readFileSync(c.file, 'utf8'));
      if (typeof left?.session === 'string' && Array.isArray(left.goals) && Array.isArray(left.references))
        out.push({ session: left.session, goals: left.goals, references: left.references, at: new Date(c.at).toISOString() });
    } catch {}
    if (out.length >= limits.conversations) break;
  }
  return out;
}

/** One bounded line: per earlier conversation, its open goals and its references' anchors, so the agent can adopt them or replay it. */
export function reciteEarlier(earlier, limitBytes = EARLIER_LIMITS.reciteBytes) {
  if (!earlier?.length) return null;
  const part = e => `${e.session} (${e.at.slice(0, 16)}Z): ` + [
    ...e.goals.map(g => `${g.key} ${g.status}${g.measure?.value !== undefined ? ` ${g.measure.metric ?? ''} ${g.measure.value}` : ''}${g.findings?.[0] ? ` — ${g.findings[0].where}: ${g.findings[0].what}` : ''}`),
    ...e.references.flatMap(r => r.anchors.map(a => `${a.key} "${a.note}"`)),
  ].join('; ');
  let shown = earlier.length, line = earlier.map(part).join(' | ');
  while (Buffer.byteLength(line) > limitBytes && shown > 1) { shown--; line = earlier.slice(0, shown).map(part).join(' | '); }
  return Buffer.byteLength(line) > limitBytes ? `${line.slice(0, limitBytes - 40)}… (trace_status earlier)` : line;
}
