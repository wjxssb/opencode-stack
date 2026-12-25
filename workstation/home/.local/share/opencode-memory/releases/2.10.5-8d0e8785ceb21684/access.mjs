// The one read boundary of Memory (W1, 2026-12-12).
//
// Every way stored words reach a reader (the profile block, automatic recall, memory_search, memory_query, conversation
// search, recent chats, context evidence, the companion's notes, the MCP server, action recall) asks ONE object what that
// reader may see: a Reader, built once per request by readerFor(). Nothing else decides. Before this module each read path
// composed the gates itself, per kind of output (query.mjs gate(), privacy.mjs filters, explore.mjs evidenceView, view.mjs
// episodeShown, store.shown, summaryAllowed, the known_by checks of every serializer), and each new output had to remember
// each of them: 53 of 109 review findings were one of them missing somewhere.
//
// What a reader is made of (createReader's `spec`):
//   who      agent, mode ("auto": nothing was asked; "explicit": the agent searched; "profile": the block every request
//            carries), privateAccess (the user opened the private tier to engineering agents)
//   where    access: the project access object of scope.mjs (.fact/.session/.thread/.reflection/.scopes)
//   sections allowSpecial: the special sections the user has open now
//   time     knownBy (only what memory had learnt before it), asOf (TTL, validity and "said by then"; default now)
//   core     Core's database, to read pinned support back
// The time section is a property of the reader: no serializer passes a cutoff along.
//
// Gates (each one a named function below, each with a mutation check in test/access-boundary.test.mjs):
//   project    the session's project (access.*)
//   private    the three tiers of ADR-001 for an engineering reader; a "closed" reader (engineering, no private access)
//              gets nothing of a private conversation, no life thread, no affect
//   sections   store.shown / summaryAllowed under the sections open now
//   withdrawn  forgotten, retracted, erased or hidden rows
//   knownBy    the knowledge cutoff
//   asOf       TTL and validity at the reader's time
//   established  a candidate or disputed fact is no node, version, bridge or relation end
//   limit      lists are filtered before they are cut (take, pageFacts, pageEvents, pageSessions)
//
// Policy moved here unchanged from: privacy.mjs (tiers, privateLinks, chunk/session filters), query.mjs (gate, edgeSeen,
// nodeSeen, learntBy, shape's known/TTL/evidence/version/pending checks, visibleRows), explore.mjs (evidenceView),
// view.mjs (episodeShown). Where two sites disagreed the stricter one is kept; ACCESS-BOUNDARY.md lists each.

import { GONE, expired, summaryAllowed, specialAllowed, aliasKey } from "./store.mjs"
import * as R from "./relations.mjs"
import * as P from "./pins.mjs"
import { projectAccess } from "./scope.mjs"
import { visibleAsOf } from "./temporal.mjs"

// ───────────────────────────────────────────────────────────── who

/** The user's own companion agent: no engineering filter applies to it. */
export function isChatAgent(agent) {
  return String(agent ?? "").trim().toLowerCase() === "chat"
}

// ───────────────────────────────────────────────────────────── tiers (ADR-001, moved from privacy.mjs)
//
// Three tiers of what memory holds, as an engineering agent sees it:
//   shared  — ordinary personal facts, preferences, habits, identity, devices, work: injected unasked and found by search.
//   life    — life events and plans outside work, relationships, personality (section type), `personal` sensitivity: kept out
//             of automatic recall; the curated profile block may carry them as before (it never carries the private tier);
//             returned to an explicit search (a relevant request of the agent's own).
//   private — emotions (and emotional/health sections), `special` sensitivity, and whatever belongs to a private life thread or
//             an affect record: the fact linked by fact_id, or said in the same turn (session, seq) as a thread event or affect.
//             A work fact (section work, or of a code project: repo scope) said in a turn that only an affect marks stays work:
//             the feeling is private, the work said with it is not (the person's decision, 2026-12-16: a restatement said
//             with some irritation hid the project's codes from Build). Only where it is established apart from the feeling:
//             its own quote there shares no words with the feeling's quote, and its text names neither (218a 1: "CI is broken
//             and I feel terrified of my boss", read as one work fact, went whole to Build), compared as the extractor grounds
//             quotes (219a 1). A fact's text is the extractor's wording: one that says the feeling in other words than the
//             user's quote and the feeling's name is not told from it here (deliverables/DELETION.md limit 74).
//             Never given to an engineering agent, unless the user opened it in the plugin options (engineeringPrivateAccess).

export const TIERS = ["shared", "life", "private"]
const PRIVATE_SECTIONS = new Set(["emotional", "health"])
const LIFE_SECTIONS = new Set(["relationships", "type"])
const LIFE_KINDS = new Set(["event", "plan", "relationship", "emotion"])
const WORK_CATEGORIES = ["project", "work", "task", "engineering", "code", "coding", "bug", "release", "job"]

/** Whether a thread is work: one about a code project (repo scope) or of a work category. Every other thread is a life thread
 *  (the rule privateLinks marks sessions by). */
export function workThread(thread) {
  return !!thread && (String(thread.scope ?? "").startsWith("repo:") || WORK_CATEGORIES.includes(String(thread.category ?? "").toLowerCase()))
}

/** The private links of the memory now: fact ids, turns and sessions that carry a life thread or an affect. Cached on a stamp. */
export function privateLinks(store) {
  const has = (t) => (typeof store.has === "function" ? store.has(t) : true)
  const tables = ["thread_events", "affect"].filter(has).filter((t) => t !== "thread_events" || has("threads"))
  const where = (table) => table === "affect" ? " WHERE status != 'retracted'" : ""
  const stamp = store.revision() + "|" + tables
    .map((t) => {
      const r = store.db.query(`SELECT COUNT(*) AS n, MAX(recorded_at) AS m FROM ${t}${where(t)}`).get()
      return `${t}:${r.n}:${r.m}`
    })
    .join("|")
  const cached = store.__privacyLinks
  if (cached && cached.stamp === stamp) return cached
  const facts = new Set()
  const turns = new Set()
  const affectTurns = new Map() // turns only an affect marks, with what each feeling there was read from: private, but for the work said apart
  const sessions = new Set()
  for (const t of tables) {
    // Retracted affect is gone for everyone; a thread event of any status still marks its turn as part of a private thread.
    // A thread is private when it is a life thread: one about a code project (repo scope) or of a work category is work, and
    // its turns stay work (scratch run 2026-12-10: "Canary-K 报告规则", a work correction, hid the whole correction from
    // Build because every thread counted as a life thread). Affect records always count.
    const rows = t === "thread_events"
      ? store.db.query(`SELECT e.fact_id, e.session_id, e.seq FROM thread_events e LEFT JOIN threads th ON th.thread_id = e.thread_id
          WHERE th.thread_id IS NULL OR NOT (COALESCE(th.scope, '') LIKE 'repo:%' OR lower(COALESCE(th.category, '')) IN (${WORK_CATEGORIES.map(() => "?").join(",")}))`).all(...WORK_CATEGORIES)
      : store.db.query(`SELECT fact_id, session_id, seq${t === "affect" ? ", evidence_quote, emotion, quote_whole" : ""} FROM ${t}${where(t)}`).all()
    for (const r of rows) {
      if (r.fact_id) facts.add(r.fact_id)
      if (r.session_id) {
        sessions.add(r.session_id)
        const k = `${r.session_id}\u0000${r.seq}`
        if (r.seq == null) continue
        if (t !== "affect") turns.add(k)
        else affectTurns.set(k, [...(affectTurns.get(k) ?? []), { quote: String(r.evidence_quote ?? ""), emotion: String(r.emotion ?? ""), whole: r.quote_whole === 1 }])
      }
    }
  }
  for (const k of turns) affectTurns.delete(k)
  const value = { stamp, facts, turns, affectTurns, sessions }
  store.__privacyLinks = value
  return value
}

/**
 * Whether a work fact said in a turn stands apart from a feeling read there: both quotes are words of that one message, so they
 * share a place in it only where one holds the other, or one ends as the other begins; apart, neither shares a character there.
 * Its text and condition name neither the feeling's quote nor the feeling. A quote missing either way is not apart (218a 1).
 */
// Read as the extractor grounds a quote in its message (extract.mjs normal): case, width, spacing and quotation marks aside, so
// a quote kept before its words were kept exactly is compared as it was matched (219a 1). Folding keeps an overlap an overlap.
const fold = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[\s　]+/g, "").replace(/[“”"'‘’`「」『』]/g, "")
// Only whole quotes, as stored (extract.mjs cutQuote; evidence.whole, affect.quote_whole): what was cut off one may be where the
// two share a place; one stored before that was said, or cut, is not apart (220a 1, 221a 1)
const apart = (fact, e, feeling) => {
  if (!(e?.whole === 1 || e?.whole === true) || !feeling.whole) return false
  const quote = e.quote
  const a = fold(quote), b = fold(feeling.quote)
  if (a.length < 2 || b.length < 2 || a.includes(b) || b.includes(a)) return false
  for (let n = 1; n < Math.min(a.length, b.length); n++) if (a.endsWith(b.slice(0, n)) || b.endsWith(a.slice(0, n))) return false
  const said = fold(`${fact.text ?? ""}\n${fact.condition ?? ""}`), emotion = fold(feeling.emotion)
  return !said.includes(b) && !(emotion && said.includes(emotion))
}

/** A fact's tier for an engineering agent (see above). `links` from privateLinks(store). */
export function engineeringTier(fact, links, evidence = fact?.evidence) {
  if (!fact) return "private"
  if (fact.kind === "episode") {
    const session = String(fact.id ?? "").replace(/^ep:/, "")
    return links.sessions.has(session) ? "private" : "shared"
  }
  if (fact.location_tier === "exact_address" || fact.kind === "emotion" || PRIVATE_SECTIONS.has(fact.section) || fact.sensitivity === "special") return "private"
  if (links.facts.has(fact.id)) return "private"
  const work = (fact.section === "work" || String(fact.scope ?? "").startsWith("repo:")) && fact.sensitivity !== "personal" && !LIFE_SECTIONS.has(fact.section)
  for (const e of evidence ?? []) {
    if (!e?.session_id) continue
    const k = `${e.session_id}\u0000${e.seq}`
    if (links.turns.has(k)) return "private"
    const feelings = links.affectTurns?.get(k)
    if (feelings && !(work && feelings.every((f) => apart(fact, e, f)))) return "private"
  }
  if (fact.sensitivity === "personal" || LIFE_SECTIONS.has(fact.section)) return "life"
  if (LIFE_KINDS.has(fact.kind) && fact.section !== "work" && !String(fact.scope ?? "").startsWith("repo:")) return "life"
  return "shared"
}

/**
 * What an agent may get, by how it asks: "auto" (automatic recall, action recall: nothing asked), "explicit" (a search the
 * agent made) or "profile" (the curated block: shared and life, never private, whatever the options say). Returns null for
 * the Chat agent (no engineering filter applies).
 */
export function allowedTiers(agent, mode, { privateAccess = false } = {}) {
  if (isChatAgent(agent)) return null
  if (mode === "auto") return new Set(["shared"])
  if (mode === "profile") return new Set(["shared", "life"])
  return new Set(privateAccess ? ["shared", "life", "private"] : ["shared", "life"])
}

// ───────────────────────────────────────────────────────────── SQL conditions a plan may put on rows the reader then admits
//
// These name protected tables only inside a condition; the rows themselves are read by reader.pageFacts / pageEvents /
// pageSessions, which admit each one before it counts toward a limit.

const marks = (n) => Array.from({ length: n }, () => "?").join(",")
export const cond = {
  /** A fact whose TTL has run out is no longer in force, whether or not maintenance has marked it expired yet (store.mjs
   *  expired(): Codex round 7 on #101). One argument: the time it is asked at. */
  lapsed: "(f.ttl_days IS NOT NULL AND ? - COALESCE(f.valid_from, f.recorded_at) > f.ttl_days * 86400000)",
  /** f was replaced by a fact memory learnt at or after the argument. */
  replacedSince: "(f.superseded_by IS NOT NULL AND (SELECT r.recorded_at FROM facts r WHERE r.id = f.superseded_by) >= ?)",
  /** f is linked to one of n entities. */
  ofEntities: (n) => `f.id IN (SELECT fact_id FROM fact_entities WHERE entity_id IN (${marks(n)}))`,
  /** f matches a full-text expression. */
  fullText: "f.id IN (SELECT fact_id FROM facts_fts WHERE facts_fts MATCH ?)",
  /** never what was forgotten or taken back */
  notGone: { sql: `f.status NOT IN (${marks(GONE.length)})`, args: [...GONE] },
  /** thread events never shown: taken back or forgotten */
  eventNotGone: "e.status NOT IN ('retracted', 'forgotten')",
}

/** The ids of the entities a name is an active alias of (ids only: no stored words leave here). */
export function entityIdsNamed(store, name) {
  return store.db.query("SELECT DISTINCT entity_id FROM entity_aliases WHERE alias = ? AND status = 'active'").all(aliasKey(name)).map((r) => r.entity_id)
}

/** The ids of the facts linked to any of these entities (ids only). */
export function factIdsOfEntities(store, ids) {
  return ids.length ? store.db.query(`SELECT fact_id FROM fact_entities WHERE entity_id IN (${marks(ids.length)})`).all(...ids).map((r) => r.fact_id) : []
}

/** When each kind of record last changed (times only): a cache key for what a reader was shown. */
export function changeStamp(store) {
  const max = (table) => (typeof store.has === "function" && !store.has(table) ? 0 : store.db.query(`SELECT MAX(updated_at) AS u FROM ${table}`).get()?.u ?? 0)
  return ["facts", "affect", "threads", "reflections"].map(max).join(":")
}

/** How many conversations each fact was said in by `at`, and when last (counts and times only): Map fact id → {n, last}. */
export function evidenceCounts(store, { at = null, ids = null } = {}) {
  const rows = ids
    ? (ids.length ? store.db.query(`SELECT fact_id, COUNT(DISTINCT session_id) AS n, MAX(at) AS last FROM evidence WHERE fact_id IN (${marks(ids.length)}) GROUP BY fact_id`).all(...ids) : [])
    : store.db.query("SELECT fact_id, COUNT(DISTINCT session_id) AS n, MAX(at) AS last FROM evidence WHERE COALESCE(at, 0) <= ? GROUP BY fact_id").all(at ?? Date.now())
  return new Map(rows.map((r) => [r.fact_id, { n: r.n, last: r.last }]))
}

/** Whether a full-text expression is one the index accepts. */
export function fullTextValid(store, expression) {
  try {
    store.db.query("SELECT 1 FROM facts_fts WHERE facts_fts MATCH ? LIMIT 1").get(expression)
    return true
  } catch {
    return false
  }
}

// ───────────────────────────────────────────────────────────── the reader

const READER = Symbol.for("opencode-memory.reader")
export const isReader = (x) => !!x && x[READER] === true

/** The kinds reader.take() and reader.admit() know: one admit function per kind of row a reader can receive. */
export const KINDS = ["fact", "visible", "version", "evidence", "passage", "session", "summary", "thread", "event", "affect", "reflection", "relation", "edge", "node", "pin", "text", "header", "elementRelation"]

const said = (e) => (typeof e === "string" ? e : e?.quote ?? e?.said ?? e?.text)
const listOf = (v) => (typeof v === "function" ? v() : v) ?? []

/**
 * A reader: what one request may see. Built once per request (readerFor); see the top of the file for `spec`.
 * No agent given (tests, internal upkeep that filters itself): no tier and no private-conversation rule applies, exactly as
 * query.mjs gate() behaved without context.reader; every other gate still does.
 */
export function createReader(store, spec = {}) {
  const agent = spec.agent ?? null
  const mode = spec.mode ?? "explicit"
  const chat = isChatAgent(agent)
  const privateAccess = !!spec.privateAccess
  const access = spec.access ?? null
  const allow = [...listOf(spec.allowSpecial)]
  const knownBy = Number.isFinite(spec.knownBy) ? spec.knownBy : null
  const asOf = Number.isFinite(spec.asOf) ? spec.asOf : null
  const core = spec.core ?? null
  const narrow = spec.narrow ?? null
  // A reader that cannot ask Core what it withholds now (the MCP reader, in a process of its own): every conversation Core or
  // Memory may withhold anything of is out for it, and every fact that stands in one; nothing it hands on is unscreened (130a 4)
  const withheld = typeof spec.withheld === "function" ? spec.withheld : null
  const now = () => asOf ?? Date.now()
  // closed: an engineering reader without private access. It gets nothing of a private conversation (privateLinks: one with a
  // life-thread event or affect), no life thread, and no affect (Codex on #100; review G1).
  const closed = agent != null && !chat && !privateAccess
  // The tiers this reader's mode allows (null: every tier), cut further by spec.tiers (restrict()).
  const base = agent != null ? allowedTiers(agent, mode, { privateAccess }) : null
  const cap = spec.tiers ? new Set(spec.tiers) : null
  const tiers = base && cap ? new Set([...base].filter((t) => cap.has(t))) : base ?? cap
  const links = () => privateLinks(store)

  // ── gate: sections. Free text of no section: not an exact address, nothing of a special category not open now.
  const open = (...texts) => texts.every((t) => !t || summaryAllowed(String(t), allow))
  const text = (t) => (open(t) ? t : null)
  /** Only the special categories (health, beliefs, …): for words whose address, if any, has its own consent rule (a fact's
   *  quote, a line built from a fact already admitted). */
  const openSpecial = (t) => specialAllowed(t, allow)

  // ── gate: knowledge cutoff. `at`: when memory learnt the row; unknown counts as known (as learntBy did).
  const known = (at) => knownBy == null || at == null || at < knownBy
  // a row that must carry its time to be known (a fact's version, a correction, a summary): unknown counts as not known
  const knownStrict = (at) => knownBy == null || (at ?? Infinity) < knownBy

  // ── gate: as-of. TTL at the reader's time; "said by then" for passages and records.
  const lapsed = (f) => expired(f, now())
  const by = (at) => asOf == null || at == null || at <= asOf

  // ── gate: project
  // Intersect, never replace, the normal project and privacy gates. Multi-
  // session summaries cannot be separated after the fact. A source-less or
  // partly foreign fact is not proven local, including during erase review.
  const only = spec.onlySession
  const local = (f) => {
    if (only == null) return true
    if (!only || !f?.id) return false
    if (String(f.id).startsWith("ep:")) return f.id === `ep:${only}`
    const ids = store.factSessions(f.id)
    return ids.length > 0 && ids.every((id) => id === only)
  }
  const inProject = {
    fact: (f) => local(f) && (!access || access.fact(f)),
    session: (id) => (only == null || (!!only && id === only)) && (!access || access.session(id)),
    thread: (id) => only == null && (!access || access.thread(id)),
    reflection: (row) => only == null && (!access || access.reflection(row)),
  }

  // ── gate: private tiers
  const tierOf = (f) => engineeringTier(f, links(), f?.evidence ?? (f?.id && f.kind !== "episode" ? store.fact(f.id)?.evidence : []))
  const inTier = (f) => !tiers || tiers.has(tierOf(f))
  const privateSession = (id) => closed && links().sessions.has(id)

  // ── gate: withdrawn
  const gone = (f) => GONE.includes(f.status)

  // ── facts
  // seen: this reader may see it at all (project, sections, tiers, not withdrawn); visible: and it stood at the reader's
  // as-of time; fact: and it was established. A candidate extraction withheld (unbacked, heard, not ratified) or a disputed
  // fact is no node, bridge, version or relation end in any output (Codex rounds 22-23 on #101); only a pending correction is
  // shown as such, through `visible` (pending()).
  const seen = (f) => admitted(f, false)
  const admitted = (f, inventory) =>
    !!f && !gone(f) && inProject.fact(f) && store.shown(f, allow, { inventory }) && inTier(f) && (!narrow || narrow([f]).length > 0) &&
    (!withheld || !(String(f.id).startsWith("ep:") ? [String(f.id).slice(3)] : store.factSessions(f.id)).some(withheld))
  /** As memory stood at the reader's as-of time: recorded, and happened, by then (temporal.mjs visibleAsOf). */
  const standing = (f) => asOf == null || visibleAsOf(f, asOf)
  // (and learnt before the reader's known_by: a plan's own known_by condition asks the same of the rows it selects)
  const visible = (f) => seen(f) && standing(f) && known(f.recorded_at)
  // Erase review must account for *all* retained IDs, including an unresolved source.
  // Apply the ordinary privacy, project, withdrawal and time gates before naming even its ID.
  const keptForReview = (f) => {
    if (!admitted(f, true) || !standing(f) || !known(f.recorded_at)) return null
    return { id: f.id, text: visible(f) ? f.text : "[source unverified]" }
  }
  const established = (f) => !["candidate", "disputed"].includes(f.status)
  const fact = (f) => visible(f) && established(f)

  // ── conversations
  const session = (id) => !!id && inProject.session(id) && !privateSession(id) && !(withheld && withheld(id))
  /** A passage of a conversation as it was said: its conversation, the sections open now, not from a turn taken back, and
   *  said by the reader's time. */
  // a model's passage naming an identifier of what the user took back is held back with it, as Memory stands when it is asked
  // (store.namesTakenBack); one that cannot be told is held back (277a 4)
  const namesTakenBack = (chunk) => {
    if (chunk?.role !== "assistant" || typeof store.namesTakenBack !== "function") return false
    try {
      return store.namesTakenBack(chunk)
    } catch {
      return true
    }
  }
  const passage = (chunk) => !!chunk && session(chunk.session_id) && open(chunk.text) && !store.turnHidden(chunk.session_id, chunk.seq, chunk.id ?? null) &&
    !namesTakenBack(chunk) && known(chunk.at) && by(chunk.at)
  /** A conversation's summary (title, digest, chain, mood, topics): the conversation itself, every part of the summary under
   *  the sections open now (a summary kept while health was open is not shown once it is closed; Codex on #73), and written
   *  before known_by. */
  const summary = (e) => !!e && session(e.session_id) && summaryOpen(e) && knownStrict(e.updated_at)
  const summaryOpen = (e) => [e.title, e.digest, e.chain, e.mood, ...(typeof e.topics === "string" ? safeList(e.topics) : e.topics ?? [])].every((t) => !t || open(t))
  /** A conversation's mood: the summary, and only for the user's own agent or where the private tier is open. */
  const mood = (e) => summary(e) && !!e.mood && (chat || privateAccess || agent == null)

  // ── threads, events, affect, reflections
  const threadRow = (id) => store.db.query("SELECT thread_id, scope, category, topic, current_state, current_summary, first_seen_at FROM threads WHERE thread_id = ?").get(id)
  // A thread or event is held to the sections the user has open by its own words, not only through a fact it may name:
  // extraction writes them apart from facts (Codex round 12 on #101, P1: a diagnosis came back as a standalone event).
  const thread = (id) => {
    if (!inProject.thread(id)) return false
    const row = threadRow(id)
    return (!closed || workThread(row)) && (!row || (open(row.topic, row.current_state, row.current_summary) && known(row.first_seen_at)))
  }
  const event = (row) => !!row && !["retracted", "forgotten"].includes(row.status) && thread(row.thread_id) && session(row.session_id) &&
    open(row.summary, row.evidence_quote, row.state) && (!row.fact_id || linked(store.fact(row.fact_id))) && known(row.recorded_at) && by(row.recorded_at)
  // the fact an event names: seen and established (not held to the as-of time: the event's own time is)
  const linked = (f) => seen(f) && established(f)
  // An affect record is private by kind: only a reader that may see private conversations, and that conversation.
  const affect = (row) => !!row && !closed && row.status !== "retracted" && row.status !== "forgotten" && session(row.session_id) &&
    open(row.emotion, row.cause, row.context, row.evidence_quote) && known(row.recorded_at) && by(row.recorded_at)
  const reflection = (row) => !!row && !closed && inProject.reflection(row) && open(row.title, row.summary) && known(row.generated_at) && by(row.generated_at)

  // ── written relations (links rows)
  // Shown only while what it says and the words it stands on are in sections the user has open (Codex round 10 on #101, P1: a
  // USES insulin edge backed by a diagnosis after health was closed), and, when it rests on pins, only while one that can
  // verify still reads back from Core as pinned, as lookup() serves it (Codex round 10: a deleted message's edge stayed
  // "verified"). No Core given: a pinned relation is left out. Nothing is written here: refresh() retires it at upkeep.
  const checked = new Map()
  const written = (n) => {
    if (!checked.has(n)) {
      const row = store.db.query("SELECT * FROM links WHERE n = ?").get(n)
      let ok = !!row && JSON.parse(row.sessions ?? "[]").every((id) => session(id)) && known(row.recorded_at)
      if (ok) {
        const texts = [row.claim, ...JSON.parse(row.evidence ?? "[]").map(said)]
        if (row.state || store.pinsOf(`link:${n}`).length) {
          const support = core ? R.supportIntact(store, core, n) : { intact: false, spans: [] }
          ok = support.intact
          texts.push(...support.spans.map((x) => x.text))
        }
        ok = ok && texts.filter((t) => typeof t === "string" && t).every((t) => open(t))
      }
      checked.set(n, ok)
    }
    return checked.get(n)
  }
  /** A written relation as the graph and memory_query list it: its conversations, its words, its support (written()). */
  const relation = (l) => !!l && l.n != null && written(l.n)

  // ── nodes and edges of the graph
  const split = (name) => {
    const at = String(name).indexOf(":")
    return [String(name).slice(0, at), String(name).slice(at + 1)]
  }
  const one = (sql, id) => store.db.query(sql).get(id)
  /** known_by for a node: one memory learnt after the cutoff is not known yet (Codex round 15 on #101). */
  const learnt = (name) => {
    if (knownBy == null) return true
    const [kind, id] = split(name)
    if (kind === "fact") return known(one("SELECT recorded_at AS t FROM facts WHERE id = ?", id)?.t)
    if (kind === "event") return known(one("SELECT recorded_at AS t FROM thread_events WHERE id = ?", id)?.t)
    if (kind === "thread") return known(one("SELECT first_seen_at AS t FROM threads WHERE thread_id = ?", id)?.t)
    if (kind === "affect") return known(one("SELECT recorded_at AS t FROM affect WHERE id = ?", id)?.t)
    if (kind === "session") return known(one("SELECT COALESCE(started_at, ended_at) AS t FROM episodes WHERE session_id = ?", id)?.t)
    if (kind === "entity") return known(one("SELECT created_at AS t FROM entities WHERE id = ?", id)?.t)
    return true
  }
  /** Whether a node (a relation's end, a node the graph reached) is the reader's to see; kinds memory keeps no record for are. */
  const node = (name) => {
    if (!learnt(name)) return false
    const [kind, id] = split(name)
    if (kind === "fact") return fact(store.fact(id))
    if (kind === "session") return session(id)
    if (kind === "event") return event(one("SELECT * FROM thread_events WHERE id = ?", id))
    if (kind === "thread") return thread(id)
    if (kind === "affect") {
      const a = one("SELECT session_id, status, recorded_at FROM affect WHERE id = ?", id)
      return !closed && !!a && a.status !== "retracted" && session(a.session_id)
    }
    return true
  }
  /**
   * Whether what a relation stands on is the reader's to see. One a fact gave (an entity relation derived from it, `via`) only
   * when the reader sees that fact (review G2: 小雅 was named through 「小雅 helps_with Canary-K」 of a hidden relationships
   * fact); a written one (links row `n`) only when the reader sees every conversation it stands in, as relations.active()
   * asks, and its words (written()). And known_by: the relation itself and the record it was derived from learnt by then.
   */
  const edge = (l) => {
    if (!l) return false
    if (!(known(l.recorded_at) && (!l.via || learnt(String(l.via))))) return false
    if (l.via) return String(l.via).startsWith("fact:") && fact(store.fact(String(l.via).slice(5)))
    if (l.n == null) return true
    return written(l.n)
  }
  /** The relations of `node` this reader may be shown: the relation and both of its ends. */
  const linksOf = (name) => store.linksOf(name).filter((l) => edge(l) && node(l.src) && node(l.dst))
  /** The graph reached from `from`, only over edges and nodes this reader may take (store.walk's `pass`). */
  const walk = (from, { rels = null, depth = 2, limit = 80 } = {}) =>
    store.walk(from, { rels, depth, limit, pass: (l, other) => edge({ via: l.via, n: l.n, recorded_at: l.recorded_at }) && node(other) })
  /** An entity's name (a node the walk reached through edges the reader may take). */
  const entityName = (id) => one("SELECT name FROM entities WHERE id = ?", id)?.name ?? null

  // ── the element graph (UEG): what a file element's header carries besides the file's own bytes
  const UEG_NODE = /^(?:el|art):/
  const sessionsOf = (l) => (Array.isArray(l.sessions) ? l.sessions : safeList(l.sessions))
  /**
   * A relation of a file element as the element's header lists it, in whatever state (only ACTIVE ones hold; the rest are
   * shown as what they are). One between file elements that stands only in source files (its conversations are artifacts,
   * `art:`) is the files' own record, the bytes the element tools read anyway. Any other (a claim about the world that
   * touches an element, a conversation's words behind it) is a written relation like every other: written().
   */
  const elementRelation = (l) => !!l && known(l.recorded_at) &&
    ((UEG_NODE.test(l.src ?? "") && UEG_NODE.test(l.dst ?? "") && sessionsOf(l).every((id) => String(id).startsWith("art:"))) || (l.n != null && written(l.n)))
  /** The relations touching a file element that this reader may be shown (headers.mjs). */
  const elementRelations = (element) =>
    store.db.query("SELECT n, src, rel, dst, state, claim, sessions, recorded_at FROM links WHERE src = ? OR dst = ?").all(element, element).filter(elementRelation)
  /**
   * An inferred header part (a model's or an agent's words about an element's bytes, headers.mjs): written before known_by.
   * Its words are about source bytes the element tools hand out themselves, so the sections do not apply to it (unchanged).
   */
  const header = (h) => !!h && knownStrict(h.created_at)

  // ── what a fact comes with
  /** The words a fact rests on that this reader may be quoted: its conversation, said before known_by and by the reader's
   *  time, and (whatever the fact's section) not of a category closed now (Codex on #73). */
  const evidence = (e) => !!e && (!e.fact_id || store.backedQuote(e)) && session(e.session_id) && known(e.at) && by(e.at) && (!e.quote || openSpecial(e.quote))
  /** A fact as it stood for this reader's known_by: a replacement memory learnt after the cutoff is not known yet (Codex
   *  round 11 on #101), and one whose TTL ran out only after the cutoff was still in force then (round 36). */
  const asKnown = (f) => {
    if (!f || knownBy == null) return f
    if (f.superseded_by && !knownStrict(store.fact(f.superseded_by)?.recorded_at)) f = { ...f, status: "active", superseded_by: null, valid_to: null }
    if (f.status === "expired" && f.ttl_days != null && !expired(f, knownBy)) f = { ...f, status: "active" }
    return f
  }
  /** The correction waiting to replace a fact, when the reader may see the correction itself and it was recorded before
   *  known_by (Codex rounds 16 and 19 on #101): {id, text, gate} or null. */
  const pending = (f) => (f && (f.status ?? "active") === "active" ? store.pendingShown(f.id, (c) => knownStrict(c?.recorded_at) && visible(c)) : null)
  /**
   * Whether this reader may take a fact, or a feeling, back (memory_forget): its project and its tiers. Not the sections: a
   * fact of a section closed now is still the user's to forget, and a fact already withdrawn can be erased.
   */
  const mayForget = (f) => !!f && inProject.fact(f) && inTier(f)
  const mayForgetAffect = (id) => {
    const a = one("SELECT session_id FROM affect WHERE id = ?", id)
    return !closed && !!a && inProject.session(a.session_id)
  }
  /** A version of a fact's chain: established, visible, learnt before known_by. chainFrom walks forgotten and retracted rows
   *  to keep the timeline whole; none of them is shown (Codex on #100). */
  const version = (v) => !!v && v.status !== "candidate" && fact(v) && knownStrict(v.recorded_at)
  const versions = (f) => store.chainFrom(f.id).filter((v) => v.id !== f.id && version(v))

  // ── pinned words (context_evidence)
  /**
   * The words a pin covers, read again from Core: only a pin of a conversation the reader may see, on a turn not erased or
   * taken back, whose bytes still verify. {pin, session, text, standing, call?}; null otherwise. The sections are applied by
   * pinWords and pinned() (a closed span hides the relation it backs, it is not merely left out).
   */
  const pinRead = (pin) => {
    if (typeof pin === "string") pin = store.pin(pin)
    if (!pin || !core || !session(pin.session_id) || !store.pinnable(pin.session_id, pin.seq)) return null
    const bytes = P.read(core, pin)
    if (P.verify(pin, bytes).state !== "valid") return null
    const standingOf = R.standing(pin.block)
    // A tool's recorded result names its call: the one Trace keeps the receipt of.
    return { pin: pin.id, session: pin.session_id, text: P.spanText(pin, bytes), standing: standingOf, ...(standingOf === "tool" ? { call: pin.block.slice(5, -4) } : {}) }
  }
  /**
   * What context_evidence hands out under the sections the user has open now (Codex round 9 on #101, P1): a pin kept while
   * health was open is not quoted once it is closed, and a relation whose claim or any of its evidence is closed is not
   * admitted to the fast path. `read(pin)` gives the verified words ({text, ...}) or null (default: pinRead); `pinsOf(l)` a
   * relation's pins (default: the store's). `calls: false`: a tool result's words without the id of its call (the stdio
   * reader, which has no Trace to look it up in).
   */
  const pinned = ({ read: readPin = pinRead, pinsOf = (l) => store.pinsOf(`link:${l.n}`), calls = true } = {}) => {
    const read = calls ? readPin : (pin) => {
      const w = readPin(pin)
      if (!w) return w
      const { call, ...rest } = w
      return rest
    }
    const words = (pin) => {
      const w = read(pin)
      return w && open(w.text) ? w : null
    }
    const shown = (l) => {
      const ev = pinsOf(l).map(read).filter(Boolean)
      // and the words the relation was written with (links.evidence), as written() holds them
      const quotes = (Array.isArray(l.evidence) ? l.evidence : safeList(l.evidence)).map(said).filter((t) => typeof t === "string" && t)
      return open(l.claim) && ev.every((e) => open(e.text)) && quotes.every((t) => open(t)) ? ev : null
    }
    const relations = (list) =>
      list.flatMap((l) => {
        const ev = shown(l)
        return ev ? [{ src: l.src, rel: l.rel, dst: l.dst, claim: l.claim, verifier: l.verifier, evidence: ev }] : []
      })
    // lookup's admission of a relation: the same test, before the fast path is chosen (Codex round 28 on #101)
    const admits = (l) => shown(l) != null
    const places = (frontier) => frontier.filter((f) => open(f.text))
    return { open, words, relations, places, admits }
  }
  const pinWords = (pin) => pinned().words(pin)
  /** Whether a pin may back anything for this reader: its conversation, and a turn not erased or taken back. */
  const pinnable = (pin) => !!pin && session(pin.session_id) && store.pinnable(pin.session_id, pin.seq)
  /** A place exploration found ({pin, text}): its conversation and its words. */
  const place = (f) => !!f && !!f.pin && session(f.pin.session_id) && open(f.text)

  // ── lists: filter before limiting
  const admits = { fact, visible, version, evidence, passage, session, summary, thread, event, affect, reflection, relation, edge, node, pin: (p) => pinWords(p) != null, text: open, header, elementRelation }
  const admit = (kind, row) => {
    const f = admits[kind]
    if (!f) throw new Error(`access: no such kind of row: ${kind}`)
    return f(row)
  }
  /**
   * The first `limit` rows of `rows` this reader may see. `of(row)` gives the stored row a list item carries (a search
   * result's `.fact` or `.chunk`). Rows the reader may not see never use up a place.
   */
  const take = (rows, kind, limit = Infinity, of = (row) => row) => {
    const out = []
    for (const row of rows ?? []) {
      if (out.length >= limit) break
      if (admit(kind, of(row))) out.push(row)
    }
    return out
  }
  /**
   * Rows of `sql` (ordered, without LIMIT) that `keep` lets this reader see, read a page at a time until `want` of them are
   * found or the rows run out. A plain LIMIT before the reader's filters let rows it may not see (another project's, a
   * private conversation's) take every place and hide the ones it may (Codex on #101).
   */
  const paged = (sql, args, want, keep, { maxRows = 20_000 } = {}) => {
    const page = Math.max(want, 50)
    const out = []
    for (let offset = 0; offset < maxRows && out.length < want; offset += page) {
      const rows = store.db.query(`${sql} LIMIT ? OFFSET ?`).all(...args, page, offset)
      out.push(...keep(rows))
      if (rows.length < page) break
    }
    return out
  }
  /** Facts meeting `where` (conditions on facts f), newest first (or by `order`), that this reader may see and `also(f)`
   *  keeps: up to `want`. */
  const pageFacts = ({ where, args = [], order = "COALESCE(f.valid_from, f.recorded_at) DESC" }, want, also = null) =>
    paged(`SELECT f.id FROM facts f WHERE ${where.join(" AND ")} ORDER BY ${order}`, args, want, (rows) =>
      rows.map((r) => store.fact(r.id)).filter((f) => visible(f) && (!also || also(f))))
  /** Whether any fact meets a condition at all (a plan's `text`: "no fact has these words"). */
  const anyFact = (sql, args) => !!store.db.query(`SELECT 1 FROM facts f WHERE ${sql} LIMIT 1`).get(...args)
  /** Thread events (e, with their thread t) meeting `where`, oldest first, that this reader may see: up to `want`. */
  const pageEvents = ({ where, args }, want) =>
    paged(`SELECT e.*, t.topic, t.scope, t.status AS thread_status, t.current_state FROM thread_events e JOIN threads t ON t.thread_id = e.thread_id
      WHERE ${where.join(" AND ")} ORDER BY e.occurred_at ASC`, args, want, (rows) => rows.filter(event))
  /** Summarised conversations meeting `where`, newest first, whose existence this reader may know and `also(e)` keeps. */
  const pageSessions = ({ where, args }, want, also = null) =>
    paged(`SELECT * FROM episodes WHERE ${["digest IS NOT NULL", ...where].join(" AND ")} ORDER BY ended_at DESC`, args, want, (rows) =>
      rows.map((e) => ({ ...e, topics: safeList(e.topics) })).filter((e) => session(e.session_id) && knownStrict(e.updated_at) && (!also || also(e))))
  /** Whether what a text said may still be told: the facts it told, the topics it named, the conversations it summed up. */
  const tells = ({ ids = [], names = [], sessions = [] }) => {
    const told = (id) => visible(store.fact(id))
    const naming = store.db.query("SELECT fe.fact_id AS id FROM fact_entities fe JOIN entities e ON e.id = fe.entity_id WHERE e.name = ?")
    const summed = (id) => {
      const e = store.episode(id)
      return !!e?.digest && summary(e)
    }
    return [...ids].every(told) && [...names].every((name) => openSpecial(name) && naming.all(name).some((row) => told(row.id))) && [...sessions].every(summed)
  }
  /**
   * The names of the things this reader's facts are about, most named first: counted only over active facts the reader may
   * see (and `also(fact id)` keeps), and only names that may be shown (Codex on #73: a closed health section's entity still
   * showed as a topic; F-1 soak 2026-12-11: another project's owners were named). [{name, n}].
   */
  const topics = (most, also = null) => {
    const counts = new Map()
    const ok = new Map()
    const rows = store.db.query(`SELECT e.id AS entity, e.name, f.id FROM fact_entities fe JOIN entities e ON e.id = fe.entity_id JOIN facts f ON f.id = fe.fact_id
      WHERE f.status = 'active'`).all()
    for (const row of rows) {
      if (!ok.has(row.id)) ok.set(row.id, (!also || also(row.id)) && visible(store.fact(row.id)))
      if (!ok.get(row.id)) continue
      const held = counts.get(row.entity) ?? { name: row.name, n: 0 }
      held.n++
      counts.set(row.entity, held)
    }
    return [...counts.values()].sort((a, b) => b.n - a.n || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)).filter((t) => openSpecial(t.name)).slice(0, most)
  }
  /** Affect records meeting `where`, oldest first, that this reader may see: up to `want`. */
  const pageAffects = ({ where, args = [] }, want) =>
    paged(`SELECT * FROM affect WHERE ${where.join(" AND ")} ORDER BY occurred_at ASC`, args, want, (rows) => rows.filter(affect))
  /** Passages meeting `where` (conditions on chunks), newest first, that this reader may see and `also(chunk)` keeps. */
  const pagePassages = ({ where, args = [] }, want, also = null) =>
    paged(`SELECT * FROM chunks WHERE ${where.join(" AND ")} ORDER BY at DESC`, args, want, (rows) => rows.filter((c) => passage(c) && (!also || also(c))))
  /** The ids of the passages said in a time window (ids only: each is admitted by passage() before it is used). */
  const passageIdsBetween = (since, until) =>
    store.db.query("SELECT id FROM chunks WHERE (? IS NULL OR at >= ?) AND (? IS NULL OR at < ?)").all(since, since, until, until).map((r) => r.id)
  /** Whether a conversation holds anything of these project scopes (a fact said there, a thread event): a plan's `project`. */
  const sessionInScopes = (id, scopes) => {
    const m = marks(scopes.length)
    return !!store.db.query(`SELECT 1 FROM evidence v JOIN facts f ON f.id = v.fact_id WHERE v.session_id = ? AND f.scope IN (${m})
        UNION SELECT 1 FROM thread_events x JOIN threads t ON t.thread_id = x.thread_id WHERE x.session_id = ? AND t.scope IN (${m}) LIMIT 1`)
      .get(id, ...scopes, id, ...scopes)
  }

  /**
   * A narrower reader for part of the same request: sections intersected, tiers intersected, the earlier of the cutoffs, and
   * `narrow` added. It can only take away.
   */
  const restrict = ({ allowSpecial = null, tiers: only = null, narrow: more = null, knownBy: k = null, asOf: a = null } = {}) =>
    createReader(store, {
      ...spec,
      allowSpecial: allowSpecial ? allow.filter((s) => allowSpecial.includes(s)) : allow,
      tiers: only ? (tiers ? [...tiers].filter((t) => only.includes(t)) : only) : tiers ? [...tiers] : null,
      narrow: more ? (rows) => more(narrow ? narrow(rows) : rows) : narrow,
      knownBy: [knownBy, k].filter((x) => Number.isFinite(x)).reduce((m, x) => Math.min(m, x), Infinity),
      asOf: [asOf, a].filter((x) => Number.isFinite(x)).reduce((m, x) => Math.min(m, x), Infinity),
    })

  return {
    [READER]: true,
    // who and when (read-only)
    agent, mode, chat, closed, privateAccess, onlySession: only, allowSpecial: Object.freeze([...allow]), knownBy, asOf, scopes: access?.scopes ?? [], core,
    now,
    // facts
    fact, visible, keptForReview, standing, inTier, tierOf, lapsed, asKnown, pending, version, versions, evidence, mayForget, mayForgetAffect,
    // conversations
    session, privateSession, passage, summary, summaryOpen, mood,
    // threads and what hangs on them
    thread, event, affect, reflection,
    // relations and the graph
    relation, edge, node, linksOf, walk, entityName,
    // the element graph
    header, elementRelation, elementRelations,
    // pinned words
    pinned, pinWords, pinnable, place,
    // free text
    open, openSpecial, text,
    // lists
    admit, take, pageFacts, anyFact, pageEvents, pageSessions, pageAffects, pagePassages, passageIdsBetween, sessionInScopes, topics, tells,
    restrict,
  }
}

const safeList = (text) => {
  try {
    return JSON.parse(text || "[]")
  } catch {
    return []
  }
}

// ───────────────────────────────────────────────────────────── the one factory

/**
 * The reader of a request. Every entry point (a plugin tool call, an MCP call, recall at turn start, the companion's and
 * the profile's injection) builds its reader here, so who/where/sections/time are composed in one place.
 *
 * `request`:
 *   reader         a Reader already built for this request: returned as it is (inner functions take the same object);
 *                  or the legacy {agent, mode, privateAccess} of query.mjs runPlan's context
 *   agent, mode | isAuto, privateAccess
 *   access         a project access object, or `project` (+ `gui`, `userText`) to build one (scope.mjs projectAccess)
 *   allowSpecial   array, or a function giving it
 *   knownBy, asOf | asOfMs
 *   core           Core's database
 *   filter         legacy runPlan context.filter: a function narrowing a list of facts (it can only take away)
 */
/**
 * An answer made by a reader that cannot be held to Core's commits (MCP: another process): `make(asked)` makes it, its `withheld`
 * adding to `asked` each conversation it let through; once made (nothing awaited after), each is asked again by `fresh()` (a
 * predicate asked anew, nothing kept) and one withheld now leaves nothing of the answer (131a 2). Null when it may not go.
 */
export async function answerHeld(fresh, make) {
  const asked = new Set()
  const answer = await make(asked)
  const now = fresh()
  for (const s of asked) if (now(s)) return null
  return answer
}

export function readerFor(store, request = {}) {
  if (isReader(request)) return request
  if (isReader(request.reader)) return request.reader
  const who = request.reader && typeof request.reader === "object" ? request.reader : {}
  const agent = request.agent ?? who.agent ?? null
  return createReader(store, {
    agent,
    mode: request.mode ?? who.mode ?? (request.isAuto ? "auto" : "explicit"),
    privateAccess: request.privateAccess ?? who.privateAccess ?? false,
    access: request.access ?? ("project" in request ? projectAccess(store, request.project, request.gui ?? null, request.userText ? { userText: request.userText } : {}) : null),
    allowSpecial: request.allowSpecial ?? [],
    knownBy: request.knownBy ?? null,
    asOf: request.asOf ?? request.asOfMs ?? null,
    core: request.core ?? null,
    narrow: request.filter ?? request.narrow ?? null,
    tiers: request.tiers ?? null,
    withheld: request.withheld ?? null,
    onlySession: request.onlySession ?? null,
  })
}
