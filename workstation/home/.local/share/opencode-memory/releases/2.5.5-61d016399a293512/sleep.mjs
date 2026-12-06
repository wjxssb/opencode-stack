// Sleep-time work (the user's design of 2026-11-30, "异步休眠整合"): heavy reading done when nobody waits, never on the way of a
// request. It never makes a fact (that is extraction's, from the user's words); it closes facts that a newer one replaced, and
// proposes names that are one thing.

const DAY = 86_400_000
import { day } from "./view.mjs"
import { specialAllowed, factShown } from "./store.mjs"
import { words } from "./segment.mjs"

/** The sections the user opened, as the engine reads them. */
const openSections = (store) => {
  try {
    const value = JSON.parse(store.get("allow_special") ?? "[]")
    return Array.isArray(value) ? value : []
  } catch {
    return []
  }
}
/** Whether a fact may go to a model in sleep work: under the sections open now, as every reader (Claude review on #73, round
 *  2: the audit sent a closed health section's facts). */
const mayShow = (f, open) => factShown(f, open)

const AUDIT = `You check one user's memory for facts that no longer hold. You get groups of facts about the same thing (an entity), each with its date, kind, scope and the user's own words.
For each group, name every older fact that a newer one in the same group replaced: a changed setup, version of a choice, plan or preference, where both cannot be true now. Facts of different scopes, facts under different conditions, and facts that only add detail are not replaced.
Answer JSON only: {"replaced": [{"old": "<id>", "new": "<id>", "why": "<a few words>"}]}`

const AUDIT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["replaced"],
  properties: {
    replaced: {
      type: "array",
      items: { type: "object", additionalProperties: false, required: ["old", "new"], properties: { old: { type: "string" }, new: { type: "string" }, why: { type: "string" } } },
    },
  },
}

/**
 * Contradiction audit: entities with two or more facts in force, at least one of them recorded or changed since the last audit,
 * in groups of up to 12 entities per call. A replaced fact is superseded by the newer one (valid_until closed, kept as history).
 */
export async function auditContradictions(store, ask, { maxEntities = 120 } = {}) {
  // Where the last audit got to: (time, entity), oldest change first, so that a night with more groups than it can read
  // leaves the rest for the next one instead of marking them done (Codex on #73).
  const [atTime, atID] = String(store.get("audit_mark") ?? `${Number(store.get("audit_at") ?? 0)}:`).split(/:(.*)/s)
  const markTime = Number(atTime) || 0
  const markID = atID ?? ""
  const entities = store.db
    .query(
      `SELECT * FROM (SELECT fe.entity_id AS id, COUNT(*) AS n, MAX(f.updated_at) AS changed FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id
       WHERE f.status = 'active' GROUP BY fe.entity_id HAVING n >= 2) WHERE changed > ? OR (changed = ? AND id > ?) ORDER BY changed, id LIMIT ?`,
    )
    .all(markTime, markTime, markID, maxEntities)
  const report = { entities: entities.length, calls: 0, superseded: 0, refused: 0 }
  const open = openSections(store)
  const shown = (f) => ({ id: f.id, date: day(f.valid_from ?? f.recorded_at), kind: f.kind, scope: f.scope, ...(f.condition ? { condition: f.condition } : {}), text: f.text, said: f.evidence.slice(0, 2).map((x) => x.quote) })
  // An entity with more than twelve facts in force is read in parts, each beside its six newest (what replaces is newer):
  // no fact is left out of the audit because the first twelve filled the group (Codex on #73).
  const partsOf = (e) => {
    const stored = store.db.query("SELECT name FROM entities WHERE id = ?").get(e.id)?.name
    // A name that is itself sensitive goes as a placeholder (the id is made of the name too).
    const name = stored && specialAllowed(stored, open) ? stored : "(entity)"
    const facts = store.db
      .query(`SELECT f.id FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id WHERE fe.entity_id = ? AND f.status = 'active' ORDER BY COALESCE(f.valid_from, f.recorded_at), f.id`)
      .all(e.id)
      .map((r) => store.fact(r.id))
      .filter((f) => f && mayShow(f, open))
      .map(shown)
    // Fewer than two that may be read: nothing to compare.
    if (facts.length < 2) return []
    if (facts.length <= 12) return [{ entity: name, facts }]
    const newest = facts.slice(-6)
    const older = facts.slice(0, -6)
    const out = []
    for (let k = 0; k < older.length; k += 6) out.push({ entity: name, facts: [...older.slice(k, k + 6), ...newest] })
    return out
  }
  for (let i = 0; i < entities.length; i += 12) {
    const groups = entities.slice(i, i + 12).flatMap(partsOf)
    const last = entities[Math.min(i + 12, entities.length) - 1]
    if (!groups.length) {
      store.set("audit_mark", `${last.changed}:${last.id}`)
      continue
    }
    let answer
    try {
      answer = await ask({ purpose: "memory_audit", system: AUDIT, user: JSON.stringify(groups), schema: AUDIT_SCHEMA, maxTokens: 1500 })
      report.calls++
    } catch {
      // Not read: the mark stays before this page, which is read again next time.
      break
    }
    // Valid JSON without the list is no answer either (Claude review on #73, round 2: {"error": …} moved the mark past the
    // page, which was then never audited).
    if (!Array.isArray(answer?.replaced)) {
      report.failed = (report.failed ?? 0) + 1
      break
    }
    store.set("audit_mark", `${last.changed}:${last.id}`)
    // A chain (A → B, B → C) is applied oldest first, whatever order the answer gives it in (Codex on #73: newest-first left
    // A in force because B was no longer active when A → B came).
    const from = (id) => {
      const f = store.fact(id)
      return f ? (f.valid_from ?? f.recorded_at) : Infinity
    }
    const replaced = answer.replaced.slice().sort((x, y) => from(x.old) - from(y.old))
    for (const item of replaced) {
      const old = store.fact(item.old)
      const now = store.fact(item.new)
      // Only forward in time, only within one group's facts in force, never across scopes: a model's slip cannot close a newer fact.
      const together = groups.some((g) => g.facts.some((f) => f.id === item.old) && g.facts.some((f) => f.id === item.new))
      if (!old || !now || !together || old.status !== "active" || now.status !== "active" || old.scope !== now.scope || (old.condition ?? null) !== (now.condition ?? null) || (old.valid_from ?? old.recorded_at) >= (now.valid_from ?? now.recorded_at)) {
        report.refused++
        continue
      }
      // Placed on the old one's timeline: said again after the new one began, its later sightings stay in force (Codex on #73).
      store.replace(old.id, now.id, "audit")
      report.superseded++
    }
  }
  return report
}

const ALIASES = `You tidy the names in one user's memory. You get entity names (devices, models, programs, projects, places, people) with how often each occurs. Group the names that mean the very same thing (another language, a model number, a nickname, a short form): "Galaxy Watch 8" / "SM-L320" / "三星手表". Never group different versions or different things that are merely related.
Answer JSON only: {"groups": [{"canonical": "<the clearest name>", "names": ["…", "…"]}]}`

const ALIASES_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["groups"],
  properties: {
    groups: {
      type: "array",
      items: { type: "object", additionalProperties: false, required: ["canonical", "names"], properties: { canonical: { type: "string" }, names: { type: "array", items: { type: "string" } } } },
    },
  },
}

export function migrateSleep(db) {
  db.exec(`CREATE TABLE IF NOT EXISTS alias_proposals(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, keep TEXT NOT NULL,
    merge TEXT NOT NULL, names TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed', decided_at INTEGER);`)
}

/**
 * Alias discovery: entities recorded since the last run go to a model in batches, each fresh batch with the established names
 * most likely to be one with them (sharing a word, then the most used), so every fresh name meets the established ones however
 * many there are (Codex on #73: disjoint slices of 150 never put Galaxy Watch 8 beside SM-L320, and the mark moved on). Each
 * group it finds becomes a proposal (alias_proposals) that the user confirms (cli.mjs aliases --apply N) before the entities are
 * merged. Nothing is merged here. At most `maxCalls` calls a run; the mark moves only past the fresh names compared.
 */
export async function proposeAliases(store, ask, { since = Number(store.get("aliases_at") ?? 0), batch = 150, freshPerCall = 50, maxCalls = 8 } = {}) {
  const startedAt = Date.now()
  const created = new Map(store.db.query("SELECT id, created_at FROM entities WHERE created_at > ?").all(since).map((r) => [r.id, r.created_at]))
  const report = { fresh: created.size, proposals: 0 }
  if (!created.size) {
    store.set("aliases_at", startedAt)
    return report
  }
  // Only names that may be shown now: of an entity some fact in an open section is about, and not sensitive themselves
  // (Claude review on #73, round 2: a closed health section's drug names went to the model).
  const open = openSections(store)
  const marks = open.length ? open : [""]
  const all = store.db
    .query(
      `SELECT e.id, e.name, COUNT(f.id) AS n FROM entities e JOIN fact_entities fe ON fe.entity_id = e.id JOIN facts f ON f.id = fe.fact_id
       WHERE f.status NOT IN ('retracted', 'forgotten') AND (f.sensitivity != 'special' OR f.section IN (${marks.map(() => "?").join(",")}))
       GROUP BY e.id ORDER BY n DESC`,
    )
    .all(...marks)
    .filter((e) => specialAllowed(e.name, open))
  const byName = new Map(all.map((e) => [e.name, e]))
  // Fresh names oldest first, so the mark can stop after the last batch compared; the names not shown now are passed by, as before.
  const fresh = all.filter((e) => created.has(e.id)).sort((a, b) => created.get(a.id) - created.get(b.id) || (a.id < b.id ? -1 : 1))
  const tokens = new Map(all.map((e) => [e.id, new Set(words(e.name))]))
  const per = Math.max(1, Math.min(freshPerCall, Math.floor(batch / 3)))
  let done = 0
  let failed = false
  for (let i = 0; i < fresh.length && !failed; i += per) {
    if (i / per >= maxCalls) break
    const group = fresh.slice(i, i + per)
    const inGroup = new Set(group.map((e) => e.id))
    const shared = new Set(group.flatMap((e) => [...tokens.get(e.id)]))
    // Partners: every other name (established or fresh in another batch) that shares a word with the batch, then the most used.
    const others = all.filter((e) => !inGroup.has(e.id))
    const near = others.filter((e) => [...tokens.get(e.id)].some((w) => shared.has(w)))
    const nearIDs = new Set(near.map((e) => e.id))
    const partners = [...near, ...others.filter((e) => !nearIDs.has(e.id))].slice(0, batch - group.length)
    const names = [...group, ...partners]
    let answer
    try {
      answer = await ask({ purpose: "memory_aliases", system: ALIASES, user: JSON.stringify(names.map((e) => ({ name: e.name, n: e.n }))), schema: ALIASES_SCHEMA, maxTokens: 2000 })
    } catch {
      failed = true
      break
    }
    // An answer without its groups is a failed call too (Claude review on #73, round 2).
    if (!Array.isArray(answer?.groups)) {
      failed = true
      break
    }
    for (const found of answer.groups) {
      const members = [...new Set((found.names ?? []).concat(found.canonical ?? []))].map((n) => byName.get(n)).filter(Boolean)
      const ids = [...new Set(members.map((e) => e.id))]
      if (ids.length < 2) continue
      const keep = byName.get(found.canonical)?.id ?? members.sort((a, b) => b.n - a.n)[0].id
      for (const id of ids) {
        if (id === keep) continue
        const already = store.db.query("SELECT 1 FROM alias_proposals WHERE keep = ? AND merge = ? AND status = 'proposed'").get(keep, id)
        if (already) continue
        store.db.query("INSERT INTO alias_proposals(at, keep, merge, names) VALUES (?, ?, ?, ?)").run(Date.now(), keep, id, JSON.stringify(members.map((e) => e.name)))
        report.proposals++
      }
    }
    done = i + group.length
  }
  report.compared = done
  // A batch that failed, or one left for the next run, is read again then: the mark moves only past the fresh names compared
  // (Claude review on #73, round 2: a failed night marked its new names done for good). Names created in the same instant as
  // the first one left are compared again rather than skipped.
  if (failed) report.failed = true
  if (done >= fresh.length) {
    if (!failed) store.set("aliases_at", startedAt)
  } else if (done > 0) {
    store.set("aliases_at", Math.max(since, created.get(fresh[done].id) - 1))
  }
  return report
}

/** The user said yes to a proposal: its entities become one. */
export function applyAlias(store, n) {
  const row = store.db.query("SELECT * FROM alias_proposals WHERE n = ? AND status = 'proposed'").get(n)
  if (!row) return false
  const close = (reason) => store.db.query("UPDATE alias_proposals SET status = 'closed', reason = ?, decided_at = ? WHERE n = ?").run(reason, Date.now(), n)
  // A proposal outlived by its entity closes with the reason, never a failed foreign key (Claude review on #73, round 8).
  const exists = (id) => store.db.query("SELECT 1 FROM entities WHERE id = ?").get(id)
  if (row.keep === row.merge) return close("already one entity"), false
  if (!exists(row.keep) || !exists(row.merge)) return close("an entity of it is gone"), false
  store.db.transaction(() => {
    store.mergeEntities(row.keep, row.merge, "user")
    store.db.query("UPDATE alias_proposals SET status = 'applied', decided_at = ? WHERE n = ?").run(Date.now(), n)
    // The other proposals that named the merged entity name the one kept now; the same two the other way round are one already.
    store.db.query("UPDATE alias_proposals SET keep = ? WHERE keep = ? AND status = 'proposed'").run(row.keep, row.merge)
    store.db.query("UPDATE alias_proposals SET merge = ? WHERE merge = ? AND status = 'proposed'").run(row.keep, row.merge)
    store.db.query("UPDATE alias_proposals SET status = 'closed', reason = 'already one entity', decided_at = ? WHERE keep = merge AND status = 'proposed'").run(Date.now())
  })()
  return true
}

/** Whether now is a time for sleep work: the user's quiet hours (counted from their own messages), or a day since the last. */
export function quiet(store, at = Date.now()) {
  const hours = (() => {
    try {
      return JSON.parse(store.get("quiet_hours") ?? "[3,4,5,6,7]")
    } catch {
      return [3, 4, 5, 6, 7]
    }
  })()
  const last = Number(store.get("sleep_at") ?? 0)
  return (hours.includes(new Date(at).getHours()) && at - last > 20 * 3600_000) || at - last > 2 * DAY
}
