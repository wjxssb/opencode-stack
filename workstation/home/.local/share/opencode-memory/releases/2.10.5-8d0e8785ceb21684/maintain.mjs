// The maintenance pass: today's gates over the facts already in force. Opening the store only adds columns, so what an earlier
// build let in stayed in for good (2026-12-03: 49 of 452 facts in force rested on a quote that says nothing of them). Nothing is
// deleted: a fact that fails a gate is made a candidate again (told to nobody, listed on the cards as waiting), with the gate
// that failed kept on it, every change in the store's log under one run, and `undo` puts a run back. The dry run changes nothing.

import { volatile, never, ratifies, backs, carried, contentOf, quoteBacks, RATIFY_MS, lasting, sentenceAround, daysOf } from "./extract.mjs"
import { expired } from "./store.mjs"
import { scopeGroups } from "./scope.mjs"
import { ATTACHMENT } from "./sessions.mjs"

const ACTOR = "maintenance"

/** A turn as the cold layer keeps it: {text, role, at}, or null when it is not there (erased, never indexed). */
function turnOf(store, sessionID, seq) {
  if (seq === null || seq === undefined) return null
  const rows = store.db.query(`SELECT text, role, at FROM chunks WHERE session_id = ? AND seq = ? AND ${store.admittedPassage("chunks")} ORDER BY part`).all(sessionID, seq)
  return rows.length ? { seq, role: rows[0].role, at: rows[0].at, text: rows.map((r) => r.text).join("\n") } : null
}
/** The turn right before one, as far as the cold layer knows. */
function turnBefore(store, sessionID, seq) {
  const row = store.db.query("SELECT MAX(seq) AS seq FROM chunks WHERE session_id = ? AND seq < ?").get(sessionID, seq)
  return row?.seq == null ? null : turnOf(store, sessionID, row.seq)
}
const inTime = (before, reply) => typeof before?.at !== "number" || typeof reply?.at !== "number" || reply.at - before.at <= RATIFY_MS

/**
 * Which gate a fact in force fails today, or null: {gate, why} | {relabel: "user_ratified", evidence} | null.
 * `unchecked` (returned as {unchecked}) when its turns are no longer in the cold layer and its quotes alone do not settle it.
 */
export function gateOf(store, fact) {
  const said = contentOf(fact)
  if (fact.kind !== "anti_pattern" && volatile(fact.text)) return { gate: "volatile" }
  const quotes = fact.evidence.map((e) => ({ ...e, quote: String(e.quote ?? "").replace(ATTACHMENT, "").trim() }))
  if (never(fact.text) || quotes.some((e) => e.quote && never(e.quote))) return { gate: "never_kept" }
  const users = quotes.filter((e) => e.role !== "assistant" && e.quote)
  let missing = false
  const backed = users.some((e) => {
    const turn = turnOf(store, e.session_id, e.seq)
    if (!turn) missing = true
    // Without the turn only the quote itself can say it.
    return turn ? backs(e.quote, turn.text, said) : backs(e.quote, e.quote, said)
  })
  if (backed) return lastingGate(store, fact, users)
  // Not the user's own words: what they approved, then. The assistant's quoted words (or, with none quoted, its turn right
  // before the user's) must say the fact, and the user's reply right after must be a plain approval in time.
  const told = quotes.filter((e) => e.role === "assistant" && e.quote)
  for (const e of users) {
    const reply = turnOf(store, e.session_id, e.seq)
    const before = reply ? turnBefore(store, e.session_id, e.seq) : null
    if (!reply || !before || before.role !== "assistant") continue
    const quoted = told.find((a) => a.session_id === e.session_id && a.seq === before.seq)
    const says = quoted ? backs(quoted.quote, before.text, said) : carried(said, before.text.slice(-4000), 0.4)
    if (says && ratifies(reply.text) && inTime(before, reply)) {
      const waits = lastingGate(store, fact, users, quoted ? sentenceAround(before.text, quoted.quote) : "")
      return waits ?? (fact.provenance === "user_ratified" ? null : { relabel: "user_ratified", session: e.session_id, before, reply })
    }
  }
  if (missing && !users.some((e) => turnOf(store, e.session_id, e.seq))) return { unchecked: true }
  return { gate: fact.provenance === "user_ratified" ? "not_ratified" : "unbacked" }
}

/** Whether a fact that is grounded lasts (extract.mjs `lasting`), by the sentences its quotes stand in: {gate} or null. A habit
 *  or a rule seen in enough conversations since has shown that it does. */
function lastingGate(store, fact, users, more = "") {
  const words = [...users.map((e) => sentenceAround(turnOf(store, e.session_id, e.seq)?.text ?? e.quote, e.quote)), more].join("\n")
  const gate = lasting(fact, words)
  if (!gate) return null
  if (gate !== "one_time" && store.sightings(fact.id, fact).enough) return null
  return { gate }
}

/**
 * The pass. `apply: false` (the default) only counts. Returns {run, checked, demoted: {gate: n}, by_kind, relabelled, kept_back}.
 * Facts the user confirmed themselves (memory_remember) are not touched; nor is a fact with history behind it (something it
 * replaced): taking it out of force would leave its timeline open, so it is counted for a look by hand.
 */
export function maintain(store, { apply = false, at = Date.now() } = {}) {
  const run = `m${at.toString(36)}`
  const report = { run, applied: apply, checked: 0, demoted: {}, by_kind: {}, relabelled: 0, given_an_end: { event: 0, plan: 0, already_past_it: 0 }, kept_back: { confirmed_by_user: 0, has_history: 0, turns_gone: 0 }, ids: [] }
  const facts = store.facts({ status: ["active"] })
  const work = () => {
    for (const row of facts) {
      const fact = store.fact(row.id)
      if (fact.confirmed) {
        report.kept_back.confirmed_by_user++
        continue
      }
      report.checked++
      const found = gateOf(store, fact)
      // An event or a plan with no end gets one (told as current for so long, then history: the nightly upkeep expires it).
      const days = !found?.gate && fact.ttl_days == null ? daysOf(fact) : undefined
      if (days) {
        report.given_an_end[fact.kind]++
        if (expired({ ...fact, ttl_days: days }, at)) report.given_an_end.already_past_it++
        if (apply) store.update(fact.id, { ttl_days: days }, ACTOR, "end")
      }
      if (!found) continue
      if (found.unchecked) {
        report.kept_back.turns_gone++
        continue
      }
      if (found.relabel) {
        report.relabelled++
        if (apply) {
          store.update(fact.id, { provenance: found.relabel }, ACTOR, "relabel")
          store.addEvidence(fact.id, { session_id: found.session, seq: found.before.seq, role: "assistant", quote: found.before.text.slice(-200), at: found.before.at })
        }
        continue
      }
      if (store.db.query("SELECT 1 FROM facts WHERE superseded_by = ? LIMIT 1").get(fact.id)) {
        report.kept_back.has_history++
        continue
      }
      report.demoted[found.gate] = (report.demoted[found.gate] ?? 0) + 1
      report.by_kind[fact.kind] = (report.by_kind[fact.kind] ?? 0) + 1
      report.ids.push(fact.id)
      if (apply) store.update(fact.id, { status: "candidate", gate: found.gate, ...(["unbacked", "not_ratified"].includes(found.gate) ? { provenance: "unverified" } : {}) }, ACTOR, "demote")
    }
    if (apply) store.log(ACTOR, "run", null, { run, at, demoted: report.demoted, relabelled: report.relabelled })
  }
  // Project names that are one project under two names: read as one already (scope.mjs); proposed here, never rewritten.
  const seen = new Set()
  report.scope_names = []
  for (const group of scopeGroups(store).values()) {
    if (group.names.length < 2 || seen.has(group.canonical)) continue
    seen.add(group.canonical)
    report.scope_names.push({ keep: group.canonical, also: Object.fromEntries(group.names.filter((n) => n !== group.canonical).map((n) => [n, group.facts[n]])), facts_to_rename: group.names.filter((n) => n !== group.canonical).reduce((sum, n) => sum + group.facts[n], 0) })
  }
  if (apply) store.db.transaction(work)()
  else work()
  return report
}

/** Puts a run back (the latest one when none is named): every fact it made a candidate that still waits behind that gate is as it was. */
export function undo(store, { run = null } = {}) {
  const runs = store.db.query("SELECT n, detail FROM log WHERE actor = ? AND op = 'run' ORDER BY n").all(ACTOR).map((r) => ({ n: r.n, ...JSON.parse(r.detail) }))
  const target = run ? runs.find((r) => r.run === run) : runs.at(-1)
  if (!target) return { run, restored: 0 }
  const earlier = runs.filter((r) => r.n < target.n).at(-1)?.n ?? 0
  let restored = 0
  store.db.transaction(() => {
    for (const row of store.db.query("SELECT fact_id, op, detail FROM log WHERE actor = ? AND op IN ('demote', 'relabel', 'end') AND n > ? AND n < ? ORDER BY n DESC").all(ACTOR, earlier, target.n)) {
      const { before, after } = JSON.parse(row.detail ?? "{}")
      const fact = store.fact(row.fact_id)
      if (!fact || !before) continue
      // Only what the run left as it made it: a fact the user confirmed or forgot since is theirs.
      if (Object.entries(after ?? {}).some(([k, v]) => fact[k] !== v)) continue
      store.update(fact.id, before, ACTOR, "undo")
      restored++
    }
    store.log(ACTOR, "undo", null, { run: target.run, restored })
  })()
  return { run: target.run, restored }
}

export { quoteBacks }
