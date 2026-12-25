// W4: Memory's relations live in the one network Core holds (core session/relation.ts), under its one lifecycle.
//
// Memory keeps its links table (recall walks it), but a relation that went through the lifecycle (relations.mjs: proposed
// with a claim) is no longer Memory's alone to move: every change of its state is queued by a trigger, in the writer's own
// transaction, and replayed into Core through the plugin evidence API:
//   propose / support  → ctx.evidence.relate on the Core pins its Memory pins were sent as (pin-sync.mjs, flushed first)
//   verify             → ctx.evidence.moveRelation VERIFIED with what Memory verified it with (terms or a judge's quote,
//                        links.verify_basis): Core checks it again against the words as Core holds them
//   activate, dispute, supersede, stale, revoke → the same move in Core
// And back: Core's verdict caps Memory's. A relation Core will not verify, or that Core has moved out of the network (the
// user withdrew its words, they changed, the session went), leaves Memory's active network too, through relations.mjs, so
// what depends on it is re-examined. Nothing here asks a model; a send that fails stays queued.

import * as R from "./relations.mjs"
import { corePinsOf } from "./pin-sync.mjs"
import { noteDeletions } from "./store.mjs"

const LIVE = new Set(["SUPPORTED", "VERIFIED", "ACTIVE"])
const AFTER_VERIFIED = new Set(["VERIFIED", "ACTIVE", "DISPUTED", "SUPERSEDED"])

export function ensureRelationSync(db) {
  const cols = new Set(db.query("PRAGMA table_info(links)").all().map((c) => c.name))
  if (!cols.has("verify_basis")) {
    db.exec("ALTER TABLE links ADD COLUMN verify_basis TEXT")
    noteDeletions(db) // it holds quoted words: a change of it is noted in the file like any other (store.mjs open)
  }
  db.exec(`
    CREATE TABLE IF NOT EXISTS core_relations(n INTEGER PRIMARY KEY, core_id TEXT, state TEXT, at INTEGER, outcome TEXT);
    -- v counts changes: a flush clears only the change it replayed, never one made while it ran (same millisecond included)
    CREATE TABLE IF NOT EXISTS core_relation_dirty(n INTEGER PRIMARY KEY, at INTEGER NOT NULL, v INTEGER NOT NULL DEFAULT 1);
    -- relations Memory dropped (the question or the words they came from went) that Core was told of, or was being told of when
    -- this stopped: by their two ends, which are known before Core answers
    CREATE TABLE IF NOT EXISTS core_relation_gone(src TEXT, rel TEXT, dst TEXT, PRIMARY KEY (src, rel, dst));
    -- the same, by Core's own id of the relation: no word of its ends is kept to say which (96a 1)
    CREATE TABLE IF NOT EXISTS core_relation_revoke(core_id TEXT PRIMARY KEY);
    CREATE TRIGGER IF NOT EXISTS links_core_state AFTER UPDATE OF state ON links WHEN NEW.claim IS NOT NULL AND NEW.state IS NOT NULL BEGIN
      INSERT INTO core_relation_dirty(n, at, v) VALUES (NEW.n, CAST(unixepoch('subsec') * 1000 AS INTEGER), 1)
        ON CONFLICT(n) DO UPDATE SET at = excluded.at, v = core_relation_dirty.v + 1;
    END;
  `)
  const done = db.query("SELECT value FROM meta WHERE key = 'core_relation_backfill'").get()
  if (!done)
    db.transaction(() => {
      db.exec(`INSERT OR IGNORE INTO core_relation_dirty(n, at) SELECT n, CAST(unixepoch('subsec') * 1000 AS INTEGER) FROM links WHERE claim IS NOT NULL AND state IS NOT NULL`)
      db.query("INSERT OR REPLACE INTO meta(key, value) VALUES ('core_relation_backfill', ?)").run(String(Date.now()))
    })()
}

const words = (l) => {
  try {
    return JSON.parse(l.verify_basis ?? "null")
  } catch {
    return null
  }
}

/**
 * Replay queued relations into Core. A relation whose pins are not in Core yet (still queued in pin-sync) waits. Returns
 * {sent, capped, waiting, failed}: capped = relations Core would not take as far as Memory had, moved out of Memory's network.
 */
export async function flushRelations(store, evidence, { limit = 200 } = {}) {
  const db = store.db
  const waiting = () => db.query("SELECT COUNT(*) AS n FROM core_relation_dirty").get().n
  if (typeof evidence?.relate !== "function") return { sent: 0, capped: 0, failed: 0, waiting: waiting() }
  const rows = db.query("SELECT n, v FROM core_relation_dirty ORDER BY at LIMIT ?").all(limit)
  let sent = 0,
    capped = 0,
    failed = 0
  const clear = db.query("DELETE FROM core_relation_dirty WHERE n = ? AND v = ?")
  const record = db.query("INSERT OR REPLACE INTO core_relations(n, core_id, state, at, outcome) VALUES (?, ?, ?, ?, ?)")
  for (const { n, v: seen } of rows) {
    const l = R.get(store, n)
    if (!l || !l.claim || !l.state) {
      clear.run(n, seen)
      continue
    }
    const pins = corePinsOf(db, `link:${n}`)
    const local = db.query("SELECT COUNT(*) AS n FROM pin_refs WHERE owner = ?").get(`link:${n}`).n
    if (local && !pins.length) continue // its pins are still on their way to Core
    try {
      db.query("INSERT OR IGNORE INTO core_relations(n, at, outcome) VALUES (?, ?, 'sending')").run(n, Date.now())
      const id = db.query("SELECT core_id FROM core_relations WHERE n = ?").get(n)?.core_id ?? null
      const outcome = await replay(store, evidence, l, [...new Set(pins)], id)
      if (R.get(store, n)) record.run(n, outcome.id ?? null, outcome.state ?? null, Date.now(), outcome.note)
      if (outcome.cap) {
        cap(store, n, outcome.cap)
        capped++
      }
      clear.run(n, seen)
      sent++
    } catch (error) {
      // what was recorded of it stays; why this try failed is kept beside it
      db.query("INSERT INTO core_relations(n, at, outcome) VALUES (?1, ?2, ?3) ON CONFLICT(n) DO UPDATE SET at = ?2, outcome = ?3").run(n, Date.now(), `failed: ${String(error?.message ?? error).slice(0, 160)}`)
      failed++
    }
  }
  // a revoke queued for an id a relation Memory keeps now has taken again (the same ends, newly supported) is not sent (97a 3)
  const kept = store.keptRelationIDs()
  if (typeof evidence.moveRelation === "function")
    for (const { core_id } of db.query("SELECT core_id FROM core_relation_revoke LIMIT ?").all(limit))
      try {
        if (kept.has(core_id)) {
          db.query("DELETE FROM core_relation_revoke WHERE core_id = ?").run(core_id)
          continue
        }
        const m = await evidence.moveRelation({ id: core_id, to: "REVOKED", reason: "memory: no longer kept" })
        // one Core has no more, already revoked, or of another component's: nothing to do
        if (m?.error && !["no-relation", "not-yours", "bad-transition"].includes(m.error)) throw new Error(m.reason ?? m.error)
        db.query("DELETE FROM core_relation_revoke WHERE core_id = ?").run(core_id)
      } catch {
        failed++
      }
  if (typeof evidence.moveRelation === "function" && typeof evidence.relations === "function")
    for (const { src, rel, dst } of db.query("SELECT src, rel, dst FROM core_relation_gone LIMIT ?").all(limit))
      try {
        // found again since, it is the same relation there; one Core has no more, or of another component's, it refuses to move
        if (!R.between(store, src, rel, dst))
          for (const r of (await evidence.relations({ node: src })) ?? [])
            if (r.kind === rel && r.dst === dst && r.src === src && r.state !== "REVOKED") await evidence.moveRelation({ id: r.id, to: "REVOKED", reason: "memory: no longer kept" })
        db.query("DELETE FROM core_relation_gone WHERE src = ? AND rel = ? AND dst = ?").run(src, rel, dst)
      } catch {
        failed++
      }
  return { sent, capped, failed, waiting: waiting() }
}

/** Bring Core's copy to Memory's state, as far as Core's checks allow. */
async function replay(store, evidence, l, pins, id) {
  const target = l.state
  // On its way out, or backed by nothing: only moved where Core has it. Proposed again to be moved, it was a candidate there with
  // a claim whose words might have been taken back since, and that no conversation's deletion could reach (2026-12-13).
  if (["STALE", "REVOKED"].includes(target) || !pins.length) {
    const held = id ? (await evidence.relations({ ids: [id] }))?.[0] : null
    if (!held) return { id: null, state: null, note: "not in Core" }
    if (target === "CANDIDATE" || held.state === target || (target === "STALE" && !LIVE.has(held.state))) return { id, state: held.state, note: "as Core has it" }
    const m = await evidence.moveRelation({ id, to: target === "REVOKED" ? "REVOKED" : "STALE", reason: "memory: its words no longer read back" })
    return { id, state: m?.relation?.state ?? held.state, note: m?.error ? `refused:${m.error}` : target.toLowerCase() }
  }
  const r = await evidence.relate({ src: l.src, kind: l.rel, dst: l.dst, claim: l.claim, pins })
  if (r?.error) return { note: `refused:${r.error}`, cap: LIVE.has(target) ? "STALE" : null }
  let rel = r.relation
  const step = async (to, extra = {}) => {
    if (rel.state === to) return true
    const m = await evidence.moveRelation({ id: rel.id, to, ...extra })
    if (m?.error) return m
    rel = m.relation
    return true
  }
  if (AFTER_VERIFIED.has(target) && rel.state !== "ACTIVE") {
    const basis = words(l) ?? {}
    const m = await step("VERIFIED", { terms: basis.terms, quote: basis.quote })
    if (m !== true) return { id: rel.id, state: rel.state, note: `not verified in Core: ${m.reason ?? m.error}`, cap: m.error === "not-yours" ? null : "STALE" } // another component proposed the same first: its state is followed (pullRelations), not held against Memory's own checks
  }
  if (target === "ACTIVE" || target === "SUPERSEDED") await step("ACTIVE")
  if (target === "SUPERSEDED" || target === "DISPUTED") await step(target)
  return { id: rel.id, state: rel.state, note: rel.state === target ? "in step" : `core ${rel.state}` }
}

/** Memory follows Core's verdict: out of its active network (dependents re-examined), never further in. */
function cap(store, n, to) {
  const l = R.get(store, n)
  if (!l || !LIVE.has(l.state)) return
  if (to === "REVOKED") R.revoke(store, n, "core")
  else R.markStale(store, n)
}

/**
 * Read back what Core holds for the relations Memory sent: Core moves one whose pins no longer read back to STALE as it
 * reads it, so the user's withdrawal, a changed message or a deleted session reaches Memory's network on the next turn.
 */
export async function pullRelations(store, evidence, { limit = 500 } = {}) {
  if (typeof evidence?.relations !== "function") return { left: 0 }
  const db = store.db
  // a part at a time, from where the last one ended: each is reached, however many there are
  const of = db.query("SELECT c.n, c.core_id FROM core_relations c JOIN links l ON l.n = c.n WHERE c.core_id IS NOT NULL AND l.state IN ('SUPPORTED', 'VERIFIED', 'ACTIVE') AND c.n > ? ORDER BY c.n LIMIT ?")
  const from = Number(store.get("core_relation_cursor") ?? 0)
  let mine = of.all(from, limit)
  if (!mine.length && from) mine = of.all(0, limit)
  store.set("core_relation_cursor", String(mine.length === limit ? mine.at(-1).n : 0))
  if (!mine.length) return { left: 0 }
  const byID = new Map(mine.map((r) => [r.core_id, r.n]))
  const rows = await evidence.relations({ ids: [...byID.keys()] })
  let left = 0
  const found = new Set()
  for (const rel of rows ?? []) {
    found.add(rel.id)
    if (LIVE.has(rel.state)) continue
    cap(store, byID.get(rel.id), rel.state === "REVOKED" ? "REVOKED" : "STALE")
    db.query("UPDATE core_relations SET state = ?, at = ?, outcome = ? WHERE n = ?").run(rel.state, Date.now(), `core moved it: ${rel.reason ?? ""}`, byID.get(rel.id))
    left++
  }
  // Core no longer has it at all (its session went, or it was never recorded): not in the network either
  for (const [id, n] of byID)
    if (!found.has(id)) {
      cap(store, n, "STALE")
      left++
    }
  return { left }
}
