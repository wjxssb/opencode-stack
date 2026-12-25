// Retention for the working-ledger store, `<store>/working-v1/<sha256(workspace)>/<sha256(conversation)>/` (2026-11-10 audit: 2.0 GB,
// growing about 0.12 GB a day, nothing ever removed; Core deleting a session leaves its ledger behind). A conversation's ledger goes
// as a whole directory, by three rules, oldest first, never one written to within `keepDays`:
//   deleted  Core no longer has the session, and the ledger has been idle `deletedDays`;
//   age      the ledger has been idle `days`, whatever Core holds;
//   cap      the store is still over `maxBytes`: the longest idle go until it is not.
// Idle is the newest mtime among the files the ledger's writer writes. Read-only openers leave empty -wal and -shm files (1,632 of
// them on 2026-11-10) whose mtimes say nothing about the conversation, so those are not counted, and no ledger is opened here: a
// session is known to Core when the sha256 of one of its session ids names the directory. When Core's database cannot be read,
// the deleted rule does nothing. A removed ledger is first renamed out of the way, so Trace never opens half of one.
import fs from 'node:fs/promises';
import path from 'node:path';
import { createHash, randomBytes } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

export const RETENTION_DEFAULTS = Object.freeze({ days: 30, deletedDays: 2, keepDays: 3, maxBytes: 3 * 1024 ** 3, limit: 256 });
const DAY = 86400000;
const HEX = /^[a-f0-9]{64}$/;
const TRASH = /^\.trash-[a-f0-9]{64}-[a-f0-9]{8}$/;
const sha = text => createHash('sha256').update(text).digest('hex');

/** The sha256 of every session id Core's database holds, or null when it cannot say (no file, no table, unreadable). */
export function coreSessions(file) {
  if (!file) return null;
  let db;
  try {
    db = new DatabaseSync(file, { readOnly: true });
    db.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=200;');
    const tables = new Set(db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('session','session_v2')").all().map(x => x.name));
    if (!tables.has('session_v2')) return null;
    const ids = db.prepare(['session_v2', ...(tables.has('session') ? ['session'] : [])].map(t => `SELECT id FROM ${t}`).join(' UNION ')).all();
    return new Set(ids.map(x => sha(String(x.id))));
  } catch { return null; }
  finally { try { db?.close(); } catch {} }
}

async function measure(dir) {
  let bytes = 0, newest = 0;
  const walk = async at => {
    for (const entry of await fs.readdir(at, { withFileTypes: true })) {
      const file = path.join(at, entry.name);
      if (entry.isDirectory()) { await walk(file); continue; }
      if (!entry.isFile()) continue;
      const stat = await fs.lstat(file).catch(() => null);
      if (!stat) continue;
      bytes += stat.size;
      if (entry.name.endsWith('-shm') || (entry.name.endsWith('-wal') && stat.size === 0) || entry.name.endsWith('.tmp')) continue;
      newest = Math.max(newest, stat.mtimeMs);
    }
  };
  await walk(dir);
  return { bytes, newest };
}

/**
 * What retention would remove from `storeRoot` (the working-v1 directory), and why. `sessions`: coreSessions() of Core's database.
 * `open`: ledger directory names a running Trace holds open, never removed. Reads only directory entries and file metadata.
 */
export async function planRetention(storeRoot, { now = Date.now(), sessions = null, open = new Set(), ...given } = {}) {
  const policy = { ...RETENTION_DEFAULTS, ...Object.fromEntries(Object.entries(given).filter(([k, v]) => k in RETENTION_DEFAULTS && Number.isFinite(v))) };
  const ledgers = [], trash = [];
  let workspaces = [];
  try { workspaces = (await fs.readdir(storeRoot, { withFileTypes: true })).filter(x => x.isDirectory() && HEX.test(x.name)).map(x => x.name); }
  catch (error) { if (error.code === 'ENOENT') return { policy, ledgers: 0, bytes: 0, remove: [], trash, sessions_known: sessions !== null, over_cap_recent: false }; throw error; }
  for (const workspace of workspaces) {
    const base = path.join(storeRoot, workspace);
    for (const entry of await fs.readdir(base, { withFileTypes: true }).catch(() => [])) {
      if (entry.isDirectory() && TRASH.test(entry.name)) { trash.push(path.join(base, entry.name)); continue; }
      if (!entry.isDirectory() || !HEX.test(entry.name)) continue;
      const dir = path.join(base, entry.name), { bytes, newest } = await measure(dir).catch(() => ({ bytes: 0, newest: now }));
      ledgers.push({ workspace, ledger: entry.name, dir, bytes, idle_days: Math.max(0, (now - (newest || now)) / DAY), known: sessions ? sessions.has(entry.name) : null });
    }
  }
  const total = ledgers.reduce((n, x) => n + x.bytes, 0);
  const eligible = x => !open.has(x.ledger) && x.idle_days >= policy.keepDays;
  const remove = new Map();
  for (const x of ledgers.filter(eligible)) {
    if (x.known === false && x.idle_days >= policy.deletedDays) remove.set(x.dir, { ...x, rule: 'deleted' });
    else if (x.idle_days >= policy.days) remove.set(x.dir, { ...x, rule: 'age' });
  }
  let kept = total - [...remove.values()].reduce((n, x) => n + x.bytes, 0);
  for (const x of ledgers.filter(x => eligible(x) && !remove.has(x.dir)).sort((a, b) => b.idle_days - a.idle_days)) {
    if (kept <= policy.maxBytes) break;
    remove.set(x.dir, { ...x, rule: 'cap' }); kept -= x.bytes;
  }
  const order = [...remove.values()].sort((a, b) => (a.rule === 'deleted' ? 0 : 1) - (b.rule === 'deleted' ? 0 : 1) || b.idle_days - a.idle_days);
  return { policy, ledgers: ledgers.length, bytes: total, remove: order, trash, sessions_known: sessions !== null,
    after_bytes: kept, over_cap_recent: kept > policy.maxBytes };
}

/** Remove what a plan names, at most `limit` ledgers. Each is renamed aside first, then deleted with its open-work entry. */
export async function applyRetention(plan, { limit = plan.policy?.limit ?? RETENTION_DEFAULTS.limit, open = new Set() } = {}) {
  const done = { removed: 0, bytes: 0, by_rule: {}, failed: 0, trash_cleared: 0 };
  for (const dir of plan.trash) { try { await fs.rm(dir, { recursive: true, force: true }); done.trash_cleared++; } catch { done.failed++; } }
  for (const x of plan.remove.slice(0, limit)) {
    if (open.has(x.ledger)) continue;
    const aside = path.join(path.dirname(x.dir), `.trash-${x.ledger}-${randomBytes(4).toString('hex')}`);
    try { await fs.rename(x.dir, aside); } catch { done.failed++; continue; }
    try { await fs.rm(aside, { recursive: true, force: true }); } catch { done.failed++; }
    await fs.rm(path.join(path.dirname(x.dir), 'open', `${x.ledger}.json`), { force: true }).catch(() => {});
    done.removed++; done.bytes += x.bytes; done.by_rule[x.rule] = (done.by_rule[x.rule] ?? 0) + 1;
  }
  return done;
}

/** One summary line of a plan or a sweep, without session ids or paths below the workspace. */
export function retentionSummary(plan, done) {
  const by = {};
  for (const x of plan.remove) { by[x.rule] = by[x.rule] ?? { ledgers: 0, bytes: 0 }; by[x.rule].ledgers++; by[x.rule].bytes += x.bytes; }
  return { policy: plan.policy, ledgers: plan.ledgers, bytes: plan.bytes, sessions_known: plan.sessions_known, planned: by,
    after_bytes: plan.after_bytes, over_cap_recent: plan.over_cap_recent, ...(done ? { applied: done } : {}) };
}

/**
 * One sweep for a running Trace: at most once per `intervalHours` per store (the stamp file says when the last one ran, whichever
 * plugin instance ran it), never while another is running (an exclusive lock file, taken over after an hour).
 */
export async function sweepStore(storeRoot, { coreDatabase, open = new Set(), intervalHours = 24, now = Date.now(), ...policy } = {}) {
  const stamp = path.join(storeRoot, 'retention.json'), lock = path.join(storeRoot, 'retention.lock');
  const last = await fs.readFile(stamp, 'utf8').then(JSON.parse).catch(() => null);
  if (last && now - Date.parse(last.at) < intervalHours * 3600000) return { skipped: 'RECENT_SWEEP', last: last.at };
  let handle;
  try { handle = await fs.open(lock, 'wx', 0o600); }
  catch (error) {
    if (error.code !== 'EEXIST') throw error;
    const held = await fs.stat(lock).catch(() => null);
    if (held && Date.now() - held.mtimeMs < 3600000) return { skipped: 'SWEEP_RUNNING' };
    await fs.rm(lock, { force: true });
    handle = await fs.open(lock, 'wx', 0o600);
  }
  try {
    const plan = await planRetention(storeRoot, { now, open, sessions: coreSessions(coreDatabase), ...policy });
    const done = await applyRetention(plan, { open });
    const summary = { at: new Date(now).toISOString(), ...retentionSummary(plan, done) };
    const temporary = `${stamp}.${process.pid}.tmp`;
    await fs.writeFile(temporary, JSON.stringify(summary), { mode: 0o600 });
    await fs.rename(temporary, stamp);
    await fs.appendFile(path.join(storeRoot, 'retention.jsonl'), JSON.stringify(summary) + '\n', { mode: 0o600 });
    return summary;
  } finally { await handle.close(); await fs.rm(lock, { force: true }); }
}
