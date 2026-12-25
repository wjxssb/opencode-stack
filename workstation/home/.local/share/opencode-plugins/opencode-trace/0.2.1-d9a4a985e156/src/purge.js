import { receiptProjection, projectDigest, isRecall } from './util.js';
// W5: what the user had erased is taken out of Trace's own files too. Core takes the raw words out of the transcript when the
// user runs `opencode session erase --apply`, and says which sessions (withdrawal.purged, the event session.content.purged).
// A ledger repeats the conversation (the objective, notes, tool inputs, kept payloads): each statement that says the erased
// words again is replaced by Core's mark, and a kept payload that says them is deleted (its entry stays and says why).
// A forget can be restored, so its words are only withheld (withdrawals.js); an erase alone reaches the disk. A record that
// a tool made of the world by itself is not the user's words: Core's screen leaves it.
import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { isUtf8 } from 'node:buffer';
import { randomBytes } from 'node:crypto';
import { hash, stable } from './util.js';
import { publishOpenWork } from './earlier.js';

export const ERASED = 'ERASED_BY_USER';
const JSON_TABLES = [['ledger', 'id', 'json'], ['calls', 'call_key', 'envelope'], ['receipts', 'seq', 'json'], ['checkpoints', 'id', 'json'],
  ['evidence', 'ref', 'json'], ['goals', 'key', 'json'], ['goal_measurements', 'id', 'json'], ['refs', 'id', 'json'], ['meta', 'key', 'value']];
// The ledger's own numbers are nobody's words, whatever they are equal to.
const OWN = /(?:^|_)(?:at|seq|size|bytes|revision|order|offset|limit|attempts?|count|version|schema|ms|pid|tokens?|receipt|duration)$/i;
const keepOwn = (before, after, key = 'count') => {
  if (typeof before === 'number') return OWN.test(key) ? before : after;
  if (Array.isArray(before) && Array.isArray(after)) return after.map((v, i) => keepOwn(before[i], v, key));
  if (before && after && typeof before === 'object' && typeof after === 'object') return Object.fromEntries(Object.entries(after).map(([k, v]) => [k, keepOwn(before[k], v, k)]));
  return after;
};
const parsed = text => { try { return JSON.parse(text); } catch { return text; } };
const BATCH = 200;
// An older version of a row stays readable in the file's free space until the file is rewritten: noted in the ledger until it
// was, so a purge cut off here is finished by the next one.
const DUE = 'rewrite_due';
const rewriteDue = db => db.prepare('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)').run(DUE, '1');
function rewrite(ledger) {
  const { db } = ledger;
  if (!db.prepare('SELECT 1 FROM meta WHERE key=?').get(DUE)) return true;
  try {
    const files = [db, ...(ledger.coldDb || existsSync(path.join(ledger.root, 'evidence.sqlite')) ? [ledger.cold()] : [])];
    for (const each of files) each.exec('VACUUM');
    // While another connection reads, the new pages stay in the journal and the old ones in the file. SQLite says so in the
    // answer, not with an error (12-13: a ledger taken for rewritten held an erased name until the next start).
    const emptied = each => Number(each.prepare('PRAGMA wal_checkpoint(TRUNCATE)').get()?.busy ?? 0) === 0;
    if (!files.every(emptied)) return false;
    db.prepare('DELETE FROM meta WHERE key=?').run(DUE);
    emptied(db);
    return true;
  } catch { return false; } // someone reads it: the note stays
}

/** Take the erased words out of one open ledger. screen(values) → the values as Core leaves them. Returns what changed. */
export async function purgeLedger(ledger, screen) {
  const { db } = ledger, done = { rows: 0, payloads: 0 };
  db.exec('PRAGMA secure_delete=ON');
  // Retire bytes before removing the receipts that establish ownership. A
  // crash between the two is safe: reads check ownership and retries are idempotent.
  const refs = new Set();
  for (const {json} of db.prepare('SELECT json FROM receipts').iterate()) {
    const row=JSON.parse(json);
    if(isRecall(row.tool))for(const e of row.evidence_refs??[])refs.add(e?.ref??e);
  }
  for(const {ref,json} of db.prepare("SELECT ref,json FROM evidence WHERE json_extract(json,'$.holds')='reference'").iterate())
    if(isRecall(JSON.parse(json).location?.tool))refs.add(ref);
  for (const ref of refs) {
    if(typeof ref!=='string')continue;
    const found=db.prepare('SELECT json FROM evidence WHERE ref=?').get(ref);
    if(!found)continue;
    const item=JSON.parse(found.json), origin=ledger.recallEvidence(ref);
    if(!origin.recall||item.reason===ERASED&&!item.summary&&!item.location)continue;
    rewriteDue(db);
    if(origin.exclusive&&item.holds!=='reference'){
      if(!/^[a-f0-9]{64}$/.test(item.sha256))throw new Error('EVIDENCE_HASH_INVALID');
      if(item.storage==='inline_cold'){
        const cold=ledger.cold();cold.exec('PRAGMA secure_delete=ON');
        cold.prepare('DELETE FROM payloads WHERE hash=?').run(item.sha256);
      }else await fs.rm(path.join(ledger.root,'blobs',item.sha256.slice(0,2),item.sha256),{force:true});
    }
    const next=origin.exclusive?{ref,sha256:item.sha256,size:item.size,available:false,reason:ERASED}
      :{...item,summary:'Independent tool evidence'};
    if(!db.prepare('UPDATE evidence SET json=? WHERE ref=? AND json=?').run(stable(next),ref,found.json).changes)
      throw new Error('EVIDENCE_CHANGED_DURING_PURGE');
    done.rows++;
    if(origin.exclusive)done.payloads++;
  }
  for (const [table, key, column] of JSON_TABLES) {
    const rows = db.prepare(`SELECT ${key} AS k, ${column} AS v FROM ${table}`).all();
    for (let i = 0; i < rows.length; i += BATCH) {
      const part = rows.slice(i, i + BATCH), before = part.map(r => parsed(r.v));
      const out = await screen(before);
      ledger.tx(() => part.forEach((row, n) => {
        const screened = keepOwn(before[n], out[n]);
        const next = table==='receipts' ? receiptProjection(screened) : table==='meta' && row.k==='final_digest' ? projectDigest(screened) : screened;
        if (stable(next) === stable(before[n])) return;
        rewriteDue(db);
        // written meanwhile: its turn comes with the next pass (purgeSession)
        done.rows += Number(db.prepare(`UPDATE ${table} SET ${column}=? WHERE ${key}=? AND ${column}=?`).run(typeof before[n] === 'string' ? next : stable(next), row.k, row.v).changes) || 0;
      }));
    }
  }
  // a goal is named by its key, in the agent's words: one that says them goes, with what was measured under it
  const keys = db.prepare('SELECT key FROM goals UNION SELECT key FROM goal_measurements').all().map(r => r.key);
  const named = await screen(keys);
  ledger.tx(() => keys.forEach((key, n) => {
    if (named[n] === key) return;
    rewriteDue(db);
    for (const table of ['goals', 'goal_measurements']) done.rows += Number(db.prepare(`DELETE FROM ${table} WHERE key=?`).run(key).changes) || 0;
  }));
  for (const { ref, json } of db.prepare('SELECT ref,json FROM evidence').all()) {
    const item = JSON.parse(json);
    if (item.holds === 'reference' || item.available === false) continue;
    const bytes = await ledger.evidenceBytes(ref).catch(() => null);
    if (!bytes || !isUtf8(bytes)) continue;
    const text = bytes.toString('utf8'), value = parsed(text);
    const [whole, inside] = await screen([text, value]);
    if (whole === text && stable(inside) === stable(value)) continue;
    if (item.storage === 'inline_cold') { const cold = ledger.cold(); cold.exec('PRAGMA secure_delete=ON'); cold.prepare('DELETE FROM payloads WHERE hash=?').run(item.sha256); }
    else await fs.rm(path.join(ledger.root, 'blobs', item.sha256.slice(0, 2), item.sha256), { force: true });
    ledger.tx(() => rewriteDue(db) && db.prepare('UPDATE evidence SET json=? WHERE ref=?').run(stable({ ...item, available: false, reason: ERASED }), ref));
    done.payloads++;
  }
  if (done.rows || done.payloads) publishOpenWork(ledger.root, db);
  return done;
}

/**
 * The same for a session's ledger in this workspace, when it has one. Again until a pass changes nothing; then its files are
 * rewritten when a row changed, or when Core says the words were taken out just now (`now`: a row replaced long ago may have
 * said them). `due`: a reader kept the files from being rewritten; it is to be asked again.
 */
export async function purgeSession(trace, sid, { now = false } = {}) {
  const api = trace.ctx?.withdrawal;
  if (typeof api?.purged !== 'function' || !existsSync(path.join(trace.root, hash(sid), 'ledger.sqlite'))) return null;
  const total = { rows: 0, payloads: 0 };
  if (now) rewriteDue(trace.ledger(sid).db);
  for (let pass = 0; pass < 5; pass++) {
    const done = await purgeLedger(trace.ledger(sid), values => api.screen(sid, values, 'erase'));
    if (!done.rows && !done.payloads) {
      let written = rewrite(trace.ledger(sid));
      for (let wait = 50; !written && wait < 2000; wait *= 2) { await new Promise(r => setTimeout(r, wait)); written = rewrite(trace.ledger(sid)); }
      return written ? total : { ...total, due: true };
    }
    total.rows += done.rows; total.payloads += done.payloads;
  }
  throw new Error('PURGE_UNSETTLED');
}

/** What is left of a session's ledger that was put aside and not removed yet: a stop in between, or another instance at it. */
const asides = async (root, id) => (await fs.readdir(root).catch(error => { if (error.code === 'ENOENT') return []; throw error; }))
  .filter(name => name.startsWith(`.trash-${id}-`)).map(name => path.join(root, name));

/**
 * A session the user deleted: its ledger goes with it, now. One deleted while Trace was not running: takeDeleted. Returns only
 * when nothing of it is left in this workspace, also what an earlier start had put aside and was stopped before removing
 * (12-13 review: such a ledger was acknowledged as gone, and stayed where retention is off).
 */
export async function dropSession(trace, sid, root = trace.root) {
  const id = hash(sid), dir = path.join(root, id);
  let had = false;
  if (existsSync(dir)) {
    // aside first, so nothing opens half of one
    try { await fs.rename(dir, path.join(root, `.trash-${id}-${randomBytes(4).toString('hex')}`)); had = true; }
    catch (error) { if (error.code !== 'ENOENT') throw error; } // another instance took it
  }
  await fs.rm(path.join(root, 'open', `${id}.json`), { force: true });
  for (const aside of await asides(root, id)) { await fs.rm(aside, { recursive: true, force: true }); had = true; }
  return had;
}

/**
 * The deleted sessions Core says Trace has not taken out yet: their ledgers go from every workspace of the store, then Core is
 * told. `every` (at start): those it had taken out too, as its files may have been put back from a copy. One a call still holds here goes when the call lets go (release), and is asked for again.
 */
export async function takeDeleted(trace, every = false) {
  const api = trace.ctx?.withdrawal;
  if (typeof api?.deleted !== 'function') return { taken: 0, held: 0 };
  const ids = await api.deleted(every), done = [], store = path.dirname(trace.root);
  if (!ids.length) return { taken: 0, held: 0 };
  const workspaces = (await fs.readdir(store, { withFileTypes: true }).catch(() => [])).filter(x => x.isDirectory() && /^[0-9a-f]{64}$/.test(x.name)).map(x => path.join(store, x.name));
  // each workspace is listed once: hundreds of deleted sessions, most of them in none
  const names = async dir => (await fs.readdir(dir).catch(error => { if (error.code === 'ENOENT') return []; throw error; }));
  const there = new Map();
  for (const root of workspaces) there.set(root, new Set([...await names(root), ...(await names(path.join(root, 'open'))).map(n => n.replace(/\.json$/, ''))].map(n => n.replace(/^\.trash-([0-9a-f]{64})-.*$/, '$1'))));
  for (const sid of ids) {
    trace.sessionGone(sid);
    if (trace.pins.get(sid)) continue;
    for (const root of workspaces) if (there.get(root).has(hash(sid))) await dropSession(trace, sid, root);
    done.push(sid);
  }
  if (done.length) await api.taken(done);
  return { taken: done.length, held: ids.length - done.length };
}
