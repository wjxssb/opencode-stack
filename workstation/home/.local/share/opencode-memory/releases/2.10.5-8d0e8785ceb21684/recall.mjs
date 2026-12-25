import { createHash } from "node:crypto"
// Finding what is known. Words (BM25 over segmented text) and meaning (Qwen3 embeddings) each give their best 40; reciprocal rank
// fusion joins them; the cross-encoder (Qwen3 reranker) orders the best 20 by how well each answers the query. A fact reaches the
// model unasked only above a calibrated threshold (precision over volume: an empty recall is better than a vague one); asked
// through the tool, the best ones come with their scores, dates, status and evidence.

import { match, words } from "./segment.mjs"
import { cosine, EMBEDDER } from "./rag.mjs"
import { entityToken, namesProject, sourcesIn } from "./store.mjs"
import { expired } from "./store.mjs"
import { readerFor, isReader, factIdsOfEntities } from "./access.mjs"
import { HOST, hostHere, namedScope } from "./scope.mjs"
import { redact } from "./extract.mjs"
import { ofTurn } from "./sessions.mjs"
/** The user's words a reading stands on in conversation `s` (withdrawal.screen's `from`): sourcesIn. */
export const fromOf = (fact, s) => sourcesIn(fact?.evidence, s)
import { DEFAULT_TZ, windowRelation } from "./temporal.mjs"
import {
  DEFAULT_RANK_WEIGHTS,
  CHAT_BUDGET,
  ENG_BUDGET,
  isChatAgent,
  isPureAck,
  classifyIntent,
  expandShortTurnQuery,
  expandCompanionTerms,
  extractQueryExclusions,
  parseTemporalQuery,
  temporalMatchScore,
  formatDateWithPrecision,
  queryAffectCandidates,
  queryThreadCandidates,
  asksRecentOverview,
  queryReflectionCandidates,
  formatRecallExplanation,
  allowsExactAddressQuery,
  sanitizeTrace,
  resolveEventAnchoredWindow,
  classifyTemporalMode,
  describeWindow,
  timelineInWindow,
} from "./companion.mjs"
import { scoreFollowupCandidates } from "./followup.mjs"
import { runPlan } from "./query.mjs"

const RRF_K = 60
/** What a rerank needs: 60 to 170 ms for twenty, 350 in the slowest tenth (2026-12-08 to 12-22). */
const RERANK_MS = 300
const DAY = 86_400_000
// The sigmoid of the reranker's logit a fact needs to come unasked. Calibrated on the user's own messages (every candidate
// judged; evidence/eval of the work package): before 2026-11-01, 0.98 with at most three gives 0.94 precision (0.8: 0.90);
// after it, 0.90 (0.8: 0.74). Precision over volume: a fact put in that does not fit is worse than none.
export const AUTO_THRESHOLD = 0.98
const AUTO_MAX = 3
const AUTO_CHARS = 1100
// How fast a kind of memory loses weight with age (half-life in days; a rule does not): the user's formula of 2026-11-30,
// S = S_rerank · exp(-λ·Δt) · (1 + α·scope + β·entity) · U.
// Typed decay (the user's figures of 2026-11-30): a rule or an anti-pattern never fades; who the user is and what they like and
// do, a year; how a project or a setup is built, some 45 days; what happened, 60; a feeling, a week.
const PERSONAL = new Set(["identity", "communication", "preferences", "habits", "relationships", "type", "emotional"])
export function halfLife(fact) {
  if (fact.kind === "emotion") return 7
  if (fact.memory_type === "procedural" || fact.kind === "anti_pattern" || fact.kind === "feedback") return Infinity
  if (fact.memory_type === "episodic") return 60
  if (PERSONAL.has(fact.section)) return 365
  return 45
}
const lambda = (fact) => Math.LN2 / halfLife(fact)
/** Scope affinity: the project at hand counts more, another project's facts much less, everything global as it is. */
export function scopeAffinity(fact, scopes = []) {
  if (!fact.scope?.startsWith("repo:")) return 1
  if (!scopes.length) return 0.7
  return scopes.includes(fact.scope) ? 1.3 : 0.35
}
/** The query asks how it was before, or why it changed: superseded facts come along then (and only then). */
export const HISTORY = /以前|之前|当时|曾经|原来|过去|最早|为什么(?:改|换|不用|放弃|删)|改之前|历史|演变|沿革|used to|previously|\bbefore\b|history|why did|what was/i
/** How much past use speaks for a fact: followed when put in raises it, said to be wrong lowers it; within [0.5, 1.2]. */
export const utility = (fact) => Math.max(0.5, Math.min(1.2, (1 + (fact.used ?? 0)) / (1 + (fact.used ?? 0) + 2 * (fact.contradicted ?? 0)) + 0.05 * Math.log1p(fact.used ?? 0)))
// Unasked, a fact must also stand out: the best one at least this far above the fourth (a query that scores many facts
// alike is too general to say anything about).
export const GAP = 0.35
export const JUDGE_GAP = 0.25
/** Short words, acknowledgements and continuations ask nothing of memory: no search at all. */
const SKIP = /^(?:好的?|好吧|行吧?|嗯+|对|是的?|可以|继续|继续吧|ok(?:ay)?|yes|no|thanks?|谢谢|收到|go|上线|合并吧?|看看日志|看日志|看下日志|你看看|再试(?:一次)?|试试|然后呢|还有呢)[。.!！?？\s]*$/i
const MIN_CHARS = 12
const FILLER = new Set(["这个", "那个", "一下", "一点", "看看", "帮我", "我们", "现在", "然后", "还是", "可以", "什么", "怎么", "为什么", "问题", "please", "can", "you", "the", "this", "that", "what", "how"])
const sigmoid = (x) => 1 / (1 + Math.exp(-x))

// Expired (any fact with ttl_days past them) is defined beside the store, which needs it too (promotion and replacement).
export { expired }

/** With the listwise judge, retrieval only shortlists: candidates over this bar go to it (no model call below it). */
export const COARSE = 0.5
const SHORTLIST = 8

export function createRecall({ store, rag, allowSpecial = () => [], judge = null, host = HOST, engineeringPrivateAccess = false, boundary = () => null }) {
  const namesTakenBack = takenBackOf(store)
  const stillMine = (fence, chunks) => stillClear(fence, chunks, namesTakenBack)
  /**
   * The reranker is a model too: what it is sent passes the one boundary of what goes to a model from here (bounded: admitted,
   * screened as Core would hand it on now, the request written inside Core's own transaction; 129a 1). A row that cannot be sent
   * as it is (a fact Core withholds any word of, a conversation not admitted) is not sent, and ranks last.
   */
  /**
   * What a search hands on (to a reranker, to whoever asked, to a model's prompt) passes here first: rows of a conversation not
   * admitted are dropped, a fact Core withholds any word of is dropped (it goes whole or not at all), a passage goes as Core
   * hands it on now. `sources`: every conversation the result was made from, with the admission and Core view it was judged by,
   * joined with those of the query (options.sources) — the fence of any later hand-off of it to a model (130a 1).
   */
  const handOn = async (rows, sessionsOf, textOf, whole, given, ofRow = null) => {
    const g = boundary?.()
    if (!g) return { rows, texts: rows.map(textOf), sources: given ?? null, gate: null }
    let prepared
    try {
      prepared = await bounded(rows, { sessionsOf, textOf, gate: g, skip: new Set(), whole, ofRow })
    } catch {
      // nothing can be told of what Core withholds now (no Core open, a view that moved): nothing is handed on
      return { rows: [], texts: [], sources: given ?? null, gate: g }
    }
    return { rows: prepared.rows, texts: prepared.texts, sources: joinSources(given, prepared.sources), gate: g }
  }
  const transport = (h) => (h.gate && h.sources ? fenceOver(h.gate, h.sources) : null)
  // A reading goes whole or not at all, each of its fields screened, with the user's words it stands on in each conversation
  // (withdrawal.screen's `from`): a statement of it that is one they kept, as they said it, is theirs (166a 2: "I own the red
  // mountain bicycle" kept beside the erased blue one was left out of every search)
  const wholeFact = ({ fact }) => fact
  const factFrom = ({ fact }, s) => fromOf(fact, s)
  const factSessions = (fact) => (fact.kind === "episode" && String(fact.id).startsWith("ep:") ? [String(fact.id).slice(3)] : store.factSessions(fact.id))
  let cache = null // {stamp, rows}
  const qvecCache = new Map() // normalized query -> Float32Array (eliminates duplicate embed calls in parallel/sequential stages)
  const vectors = () => {
    // Every insert, update and delete of a vector moves vectors_rev (triggers in store.mjs): a count and a highest rowid could
    // stay the same across an erase and a new embedding (Codex on #73).
    const stamp = store.db.query("SELECT (SELECT value FROM meta WHERE key = 'vectors_rev') AS rev, COUNT(*) AS n FROM vectors").get()
    const key = `${stamp.rev ?? 0}:${stamp.n}`
    if (!cache || cache.key !== key) cache = { key, rows: store.allVectors(EMBEDDER) }
    return cache.rows
  }

  /**
   * The reader of a request (access.mjs): the one its entry point built (options.reader), else one made here from the parts
   * the caller passed (access, agent, how it asks, the as-of time) and the sections open now. Every function below asks it.
   */
  const readerOf = (options = {}, more = {}) =>
    isReader(options.reader)
      ? options.reader
      : readerFor(store, { access: options.access ?? null, asOf: options.asOfMs, allowSpecial: allowSpecial(), ...more })

  /** A conversation's summary as a search result: what it was about, when (it answers "why did we", "when did we"). */
  function episodeFact(sessionID, reader) {
    const e = store.episode(sessionID)
    if (!e?.digest || !reader.summary(e)) return null
    const text = `${e.title ? e.title + "：" : ""}${e.digest}${e.chain ? ` — ${e.chain}` : ""}${e.topics?.length ? `（${e.topics.join("、")}）` : ""}`
    return {
      id: `ep:${sessionID}`,
      kind: "episode",
      section: "work",
      text,
      status: "active",
      recorded_at: e.ended_at ?? e.updated_at,
      valid_from: e.ended_at ?? e.updated_at,
      started_at: e.started_at ?? null,
      ended_at: e.ended_at ?? null,
      event_start_at: e.started_at ?? e.ended_at ?? null,
      event_end_at: e.ended_at ?? e.started_at ?? null,
      memory_type: "episodic",
      scope: "global",
      sensitivity: "normal",
      entities: [],
      confirmed: false,
      evidence: [],
    }
  }

  // `fence`: a query made of conversations' words (extraction's own search) is sent only while they may be handed on (130a 3)
  async function embedQuery(query, ms, fence = null) {
    if (!rag) return null
    const key = String(query ?? "").trim().slice(0, 1500)
    if (qvecCache.has(key)) return qvecCache.get(key)
    const p = rag
      .embed([query], "query", ms, fence)
      .then(([vec]) => {
        if (!vec) qvecCache.delete(key)
        return vec ?? null
      })
      .catch(() => {
        qvecCache.delete(key)
        return null
      })
    qvecCache.set(key, p)
    if (qvecCache.size > 64) qvecCache.delete(qvecCache.keys().next().value)
    return p
  }

  /**
   * search(query, options) → [{fact, score, rerank, cosine}] best first.
   * options: kinds, sections, since, until (ms), history (superseded too), limit, deadlineMs, rerank (default true), statuses.
   */
  async function search(query, options = {}) {
    const started = performance.now()
    const left = () => (options.deadlineMs ?? 5000) - (performance.now() - started)
    // The entities the query names, by any of their names: every other name of them widens the words, and their facts and
    // those one relation away are a route of their own.
    const chatMode = options.companionRetrieval !== false && isChatAgent(options.agent)
    const lexicalQuery = chatMode ? expandCompanionTerms(query) : query
    const excludeTerms = chatMode ? extractQueryExclusions(query) : new Set()
    const named = store.entitiesIn(lexicalQuery)
    const ids = named.map((e) => e.id)
    const baseLex = match(lexicalQuery)
    const widened = ids.length ? `${baseLex}${baseLex ? " OR " : ""}${ids.map((id) => `"${entityToken(id)}"`).join(" OR ")}` : baseLex
    const history = options.history ?? HISTORY.test(query)
    const includeExpiredEmotions = Boolean(chatMode && options.isEmotion && history)
    const statuses = options.statuses ?? (history ? (includeExpiredEmotions ? ["active", "superseded", "disputed", "expired"] : ["active", "superseded", "disputed"]) : ["active", "disputed"])
    // What this request's reader may see decides every candidate below, before any limit (access.mjs).
    const reader = readerOf(options)
    const at = reader.now()
    const temporal = options.temporal ?? (chatMode ? parseTemporalQuery(query, { nowMs: at, tz: options.tz ?? DEFAULT_TZ() }) : null)
    const allowExact = allowsExactAddressQuery(query)
    // Whether a fact may come back at all, decided before any limit: matches of another section, kind, status or time
    // would otherwise fill the top 40 and leave nothing (Codex on #73).
    const facts = new Map()
    const factOf = (id) => {
      if (!facts.has(id)) facts.set(id, id.startsWith("ep:") ? episodeFact(id.slice(3), reader) : store.fact(id))
      return facts.get(id)
    }
    const explicitExpiredRequested = Boolean(options.statuses?.includes("expired"))
    // What the search itself asks of a fact (status, kind, section, dates); whether the reader may see it is the reader's.
    const wanted = (fact) =>
      statuses.includes(fact.status) &&
      (fact.status !== "expired" || explicitExpiredRequested || (includeExpiredEmotions && (fact.section === "emotional" || fact.kind === "emotion"))) &&
      (allowExact || (fact.inject_default !== 0 && fact.location_tier !== "exact_address")) &&
      (options.episodes !== false || fact.kind !== "episode") &&
      (!options.kinds?.length || options.kinds.includes(fact.kind)) &&
      (!options.sections?.length || options.sections.includes(fact.section)) &&
      (history || !reader.lapsed(fact)) &&
      // By when it holds from, the date every reader shows (Claude review on #73, round 2: the dates filtered on when it was
      // written down, so "since November" missed what the user said in November and read in December, and the reverse).
      (!options.since || (fact.valid_from ?? fact.recorded_at ?? 0) >= options.since) &&
      (!options.until || (fact.valid_from ?? fact.recorded_at ?? 0) < options.until)
    const eligible = (id) => {
      const fact = factOf(id)
      // The reader: its project, its tiers, its section and everything it carries (condition, detail, quotes) under the
      // sections open now (Codex on #73), not withdrawn, and as memory stood at the as-of time.
      return !!fact && wanted(fact) && reader.visible(fact)
    }
    const firstEligible = (list, n) => {
      const out = []
      for (const row of list) {
        if (out.length >= n) break
        if (eligible(row.id)) out.push(row)
      }
      return out
    }
    const lexical = firstEligible(store.lexical(widened, 400), 40)
    const hops = options.hops === false ? [] : firstEligible(store.hop(ids, at, 120), 30)
    // The conversations of the asked time: those that ended inside the window first, then the day either side. Newest-first over
    // the padded window alone let a busy today fill every place when "昨天" was asked (M2 eval rt_02, rt_08: yesterday's
    // digests, which held the answers, never came back).
    // (Each list is cut after the reader admitted its rows: a conversation it may not see takes no place.)
    const episodesIn = (since, until, most) =>
      reader.pageSessions({ where: ["ended_at >= ?", "COALESCE(started_at, ended_at) < ?"], args: [since, until] }, most, (e) => eligible(`ep:${e.session_id}`))
    const windowEpisodes =
      options.episodes === false || temporal?.event_start_at == null || temporal?.event_end_at == null
        ? []
        : [
            ...episodesIn(temporal.event_start_at, Math.min(at + 1, temporal.event_end_at + 1), 12),
            ...episodesIn(temporal.event_start_at - DAY, Math.min(at + 1, temporal.event_end_at + DAY), 12),
          ].map((e) => ({
            session_id: e.session_id,
            score: 1,
            inWindow: e.ended_at >= temporal.event_start_at && (e.started_at ?? e.ended_at) <= temporal.event_end_at,
          }))
    const episodes = options.episodes === false
      ? []
      : [
          ...store.searchEpisodes(match(lexicalQuery), 40).filter((row) => eligible(`ep:${row.session_id}`)).slice(0, 8),
          ...windowEpisodes,
        ].filter((row, idx, arr) => arr.findIndex((x) => x.session_id === row.session_id) === idx && eligible(`ep:${row.session_id}`))
    // M2 temporal window fallback: bring in SQLite facts overlapping [event_start_at, event_end_at] even if keyword/vector missed them
    // (the reader pages through them: each is admitted before it counts toward the twenty)
    const paged = (found) => found.map((fact) => (facts.set(fact.id, fact), { id: fact.id }))
    const temporalRows =
      temporal?.event_start_at != null && temporal?.event_end_at != null
        ? paged(reader.pageFacts(
            {
              where: [`(f.occurred_at BETWEEN ?1 AND ?2 OR (f.event_start_at IS NOT NULL AND f.event_start_at <= ?2 AND f.event_end_at >= ?1)
                        OR (f.valid_from BETWEEN ?1 AND ?2))`],
              args: [temporal.event_start_at - DAY, temporal.event_end_at + DAY],
              order: "COALESCE(f.occurred_at, f.valid_from, f.recorded_at) DESC",
            },
            20,
            wanted,
          ))
        : []
    const exactAddrRows = allowExact
      ? paged(reader.pageFacts({ where: ["(f.location_tier = 'exact_address' OR f.slot = 'identity.address')", "f.location_consent = 1"] }, 5, wanted))
      : []
    const queryFence = boundary?.() && options.sources ? fenceOver(boundary(), options.sources) : null
    const ranks = !!rag && options.rerank !== false
    // The rerank's time is kept back: a query's vector that comes late costs what meaning alone would have found, not the ranking of
    // what words and names did (16 days to 2026-12-22: a third of the unasked recalls ended unranked, the vector having used it all).
    const qvec = options.qvec === undefined ? await embedQuery(query, Math.max(200, Math.min(2000, left() - (ranks ? RERANK_MS : 0))), queryFence) : options.qvec
    let dense = []
    if (qvec) {
      dense = firstEligible(
        vectors()
          .map((row) => ({ id: row.id, score: cosine(qvec, row.vec) }))
          .sort((a, b) => b.score - a.score),
        40,
      )
    }
    const fused = new Map()
    lexical.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    dense.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    hops.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + (row.hops === 0 ? 1 : 0.5) / (RRF_K + rank + 1)))
    episodes.forEach((row, rank) => fused.set(`ep:${row.session_id}`, (fused.get(`ep:${row.session_id}`) ?? 0) + 1 / (RRF_K + rank + 1)))
    temporalRows.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + (chatMode ? 1.2 : 0.4) / (RRF_K + rank + 1)))
    exactAddrRows.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1.1 / (RRF_K + rank + 1)))
    const entityFacts = new Set(factIdsOfEntities(store, ids))
    const cosines = new Map(dense.map((row) => [row.id, row.score]))
    const ranked = [...fused.entries()].filter(([id]) => eligible(id)).sort((a, b) => b[1] - a[1])
    // The three best conversation digests go on past the cut: one route each, they sink under facts that several routes
    // (and in chat the time window) find, and only the reranker can tell which of them the question is about.
    // So do up to six that ended inside an asked time window: the time, not the words, is what ties them to the question.
    const WINDOW_EPISODES = 6
    const inWindow = new Set(windowEpisodes.filter((e) => e.inWindow).map((e) => `ep:${e.session_id}`))
    const top = ranked.slice(0, 30)
    const rest = ranked.slice(30)
    const isEp = ([id]) => id.startsWith("ep:")
    const best = rest.filter(isEp).slice(0, Math.max(0, 3 - top.filter(isEp).length))
    const timed = rest.filter(([id]) => inWindow.has(id) && !best.some(([b]) => b === id)).slice(0, Math.max(0, WINDOW_EPISODES - top.filter(([id]) => inWindow.has(id)).length))
    // Chat only: engineering keeps v2.5.5's ranking (its head of 20 holds the digests it needs; reserving more put digests
    // over facts v2.5.5 ranked first — eng_regression_v25_vs_m2: 22 digests in the top 5 of 20 queries against 7).
    const lateEpisodes = chatMode ? [...best, ...timed] : []
    let rows = [...ranked.slice(0, 30), ...lateEpisodes].map(([id, rrf]) => ({ fact: factOf(id), rrf, cosine: cosines.get(id) ?? null }))
    const factText = ({ fact }) => (fact.condition ? `${fact.text}（${fact.condition}）` : fact.text)
    // a fact is screened whole, every field of it any consumer is handed (detail, scope, its quotes...): one Core withholds a word
    // of anywhere is not handed on at all (131a 6)
    const handed = await handOn(rows, ({ fact }) => factSessions(fact), wholeFact, true, options.sources, factFrom)
    rows = handed.rows
    const screenedText = new Map(handed.rows.map((r) => [r, factText(r)]))
    let reranked = false
    // Why there is no rerank, when there is none (2026-12-05: every miss was logged "no_reranker" while the reranker answered in
    // 150 ms; the query's embedding had taken the whole deadline): "embed_late" (no query vector in time, the time then too
    // short), "no_time", or the reranker's own code.
    let unranked = null
    if (ranks && rows.length && left() > 120) {
      // 20 as in v2.5.5 when there is time (M2 eval 2026-12-07: a head of 14/10 dropped every conversation digest — one RRF
      // route each, so ranked 15th–20th — before the reranker could see it, in build and chat alike). The best digests of the
      // episode route get a place in the head whatever their RRF rank: the reranker, not the route count, decides.
      const headLimit = options.rerankTop ?? (left() < 600 ? 14 : 20)
      const head = rows.slice(0, headLimit)
      const tail = rows.slice(headLimit)
      const reserved = tail.filter(({ fact }) => fact.kind === "episode").slice(0, Math.max(0, 3 - head.filter(({ fact }) => fact.kind === "episode").length))
      const timedRows = tail.filter((r) => inWindow.has(r.fact.id) && !reserved.includes(r)).slice(0, Math.max(0, WINDOW_EPISODES - head.filter(({ fact }) => inWindow.has(fact.id)).length))
      if (chatMode) head.push(...reserved, ...timedRows)
      try {
        const scores = await rag.rerank(query, head.map((r) => screenedText.get(r).slice(0, 320)), Math.max(150, Math.floor(left())), transport(handed))
        head.forEach((row, i) => (row.rerank = scores[i]))
        rows = head
        reranked = true
      } catch (error) {
        unranked = `rerank_${String(error?.code ?? "error").toLowerCase()}`.slice(0, 40)
      }
    } else if (ranks && (rows.length || !qvec)) unranked = qvec ? "no_time" : "embed_late"
    const max = Math.max(...rows.map((r) => r.rrf), 1e-9)
    const w = { ...DEFAULT_RANK_WEIGHTS, ...(options.weights ?? {}) }
    for (const row of rows) {
      const relevance = reranked ? sigmoid(row.rerank) : (row.rrf / max) * 0.5
      const age = Math.max(0, (at - (row.fact.occurred_at ?? row.fact.valid_from ?? row.fact.recorded_at)) / DAY)
      const decay = Math.exp(-lambda(row.fact) * age)
      const entity = entityFacts.has(row.fact.id) ? 1 : 0
      if (chatMode) {
        // M2.5 Chat-mode hybrid scoring: balances semantic match, temporal window hit, validity, credibility, explicit vs observed
        const tMatch = temporalMatchScore(row.fact, temporal)
        const stateVal =
          row.fact.status === "active"
            ? 1
            : row.fact.status === "superseded"
              ? (history ? 0.55 : 0.1)
              : row.fact.status === "expired"
                ? (includeExpiredEmotions ? 0.65 : 0.05)
                : row.fact.status === "disputed"
                  ? 0.5
                  : 0.3
        const cred = row.fact.provenance === "user_asserted" ? 1 : row.fact.provenance === "user_ratified" ? 0.85 : 0.45
        const explicitScore = row.fact.certainty === "stated" ? 1 : 0.35
        const imp = utility(row.fact) * (row.fact.confirmed ? 1.05 : 1)
        const recencyCont = Math.exp(-age / 30)
        // Only grant entity topicality when the candidate actually matches semantically or temporally (prevents rel=0.00 NIC/device side-facts from winning)
        const strongEntity = entity === 1 && (!reranked || relevance >= 0.05 || tMatch >= 0.5)
        const isPersonalOutcome =
          row.fact.kind === "episode" ||
          row.fact.section === "preferences" ||
          row.fact.section === "communication" ||
          (options.isEmotion && (row.fact.section === "emotional" || row.fact.kind === "emotion" || row.fact.kind === "anti_pattern"))
        const topical = (reranked && relevance >= 0.5) || strongEntity || (row.fact.kind === "episode" && tMatch >= 0.8)
        const workFlag = row.fact.scope?.startsWith("repo:") || row.fact.kind === "anti_pattern" || (row.fact.section === "work" && row.fact.kind !== "episode")
        const domainPenalty =
          !options.mentionsEngineering && !topical && workFlag
            ? options.isAuto
              ? 0.25
              : isPersonalOutcome && reranked && relevance >= 0.3
                ? 0.8
                : row.fact.kind === "episode" && !row.fact.scope?.startsWith("repo:")
                  ? 1
                  : 0.4
            : 1
        const priorGate = !reranked ? 1 : topical ? 1 : relevance < 0.06 && tMatch < 0.5 ? 0.12 : 0.22 + 0.78 * Math.min(1, relevance / 0.35)
        const fLower = row.fact.text.toLowerCase()
        const exclPenalty = excludeTerms.size && [...excludeTerms].some((term) => fLower.includes(term)) && relevance < 0.5 ? 0.45 : 1
        const hybridFactor =
          w.semantic * relevance +
          priorGate *
            (w.temporalMatch * (tMatch || 0.25 * decay) +
              w.stateValidity * stateVal +
              w.sourceCredibility * cred +
              w.explicitOverObserved * explicitScore +
              w.importanceUtility * Math.min(1, imp / 1.2) +
              w.recencyContinuity * recencyCont)
        row.score = hybridFactor * (1 + 0.1 * (strongEntity ? 1 : 0)) * scopeAffinity(row.fact, options.scopes) * domainPenalty * exclPenalty * (0.4 + 0.6 * decay)
        row.temporalMatch = tMatch
        row.entityMatch = strongEntity
      } else {
        row.score =
          relevance * decay * scopeAffinity(row.fact, options.scopes) * (1 + 0.1 * entity) * utility(row.fact) * (row.fact.confirmed ? 1.05 : 1) * (row.fact.status === "disputed" ? 0.8 : 1)
      }
      row.relevance = relevance
      row.decay = decay
    }
    rows.sort((a, b) => b.score - a.score)
    // Near-identical facts once: the better one stands for both. Only where both hold alike: the same words under another
    // condition or in another project are another fact (Codex on #73).
    const key = (fact) => `${fact.text}\u0000${fact.condition ?? ""}\u0000${fact.scope ?? "global"}`
    const out = []
    for (const row of rows) {
      if (out.some((kept) => key(kept.fact) === key(row.fact))) continue
      out.push(row)
      if (out.length >= (options.limit ?? 8)) break
    }
    return { results: out, sources: handed.sources, reranked, unranked, history, lexical: lexical.length, dense: dense.length, hops: hops.length, episodes: episodes.length, entities: named, ms: Math.round(performance.now() - started) }
  }

  /**
   * What goes along with a request unasked. Three gates, all needed: the reranker's score of the fact (AUTO_THRESHOLD), the gap
   * between the best and the fourth (GAP: a vague query scores many alike), and the fact being in force and not only from this
   * conversation. Short acknowledgements are not searched at all. The query is the user's words in their setting: the project,
   * the panel tab in front, the previous message (a "把超时改长点" means nothing alone).
   * Time: `deadlineMs` bounds retrieval; the listwise judge has its own, longer bound (createJudge's timeoutMs), and a judge
   * that does not answer in time puts nothing in. Nobody waits for this: the request that asks goes on without it after a
   * moment and a later step of the same turn takes what was found (server.mjs; 2026-12-03: every one of the first five live
   * judge calls ran out its 3.5 s with the user's request waiting behind it, and nothing was ever put in).
   * The answer also says what was looked at, for the record of decisions: `candidates` [{id, relevance}] (the shortlist),
   * `ms` (retrieval), `judged` (the judge's time). What was put into a request is counted by `delivered`, not here.
   */
  /**
   * Unified M2 Companion Retrieval API (`retrieve()`):
   * Agent/Session Policy -> Intent Classification -> Short-turn Completion -> Temporal Normalization ->
   * Candidate Retrieval -> Privacy Filtering -> Temporal/State Reconciliation -> Hybrid Ranking -> Budget Allocation.
   */
  async function retrieve(query, options = {}) {
    const started = performance.now()
    const rawQuery = String(query ?? "").trim()
    const agent = options.agent ?? "build"
    const chatMode = options.companionRetrieval !== false && isChatAgent(agent)
    const privateAccess = options.privateAccess ?? engineeringPrivateAccess
    // The request's reader (access.mjs): who asks and how, its project, the sections open now, the as-of time. Facts,
    // passages, feelings, threads, reflections, follow-ups and the timeline all ask it, each before its own limit.
    const reader = readerOf(options, { agent, mode: options.isAuto ? "auto" : "explicit", privateAccess })
    const allowSpecialList = reader.allowSpecial
    const nowMs = Number.isFinite(options.asOfMs) ? options.asOfMs : Date.now()
    const tz = options.tz ?? DEFAULT_TZ()
    const recentTurns = Array.isArray(options.recentTurns) ? options.recentTurns : []

    if (!rawQuery) {
      return { items: [], facts: [], affects: [], threads: [], passages: [], noEvidence: true, pureAck: false, trace: sanitizeTrace({ agent, ms: { total: 0 } }) }
    }

    // Short pure acknowledgements in Chat mode do not trigger expensive full-library RAG scans
    const exp = expandShortTurnQuery(rawQuery, recentTurns, { agent })
    if (exp.pureAck) {
      return {
        items: [],
        facts: [],
        affects: [],
        threads: [],
        passages: [],
        noEvidence: true,
        pureAck: true,
        trace: sanitizeTrace({ agent, pureAck: true, intents: ["uncertain"], ms: { total: Math.round(performance.now() - started) } }),
      }
    }

    const effectiveQuery = exp.query || rawQuery
    const intentInfo = classifyIntent(effectiveQuery, { recentTurns, agent })
    // M4 Temporal State Engine: the window (calendar, rolling, explicit, or anchored on a known event), then how the question asks
    // about time. The window is computed here, never by the model.
    let temporal = parseTemporalQuery(effectiveQuery, { nowMs, tz })
    if (!temporal.resolved_from) temporal = resolveEventAnchoredWindow(store, effectiveQuery, { nowMs, tz, reader }) ?? temporal
    if (temporal.resolved_from && !temporal.vague && !intentInfo.intents.includes("temporal")) intentInfo.intents.push("temporal")
    const temporalMode = classifyTemporalMode(rawQuery, temporal, { intents: intentInfo.intents })
    if ((temporalMode === "state" || temporalMode === "as_of") && !intentInfo.intents.includes("thread")) intentInfo.intents.push("thread")
    // A window asked about is a filter, not a hint: nothing from outside it comes in by similarity (adjacent evidence is labelled).
    const strictWindow = !!temporal.resolved_from && !temporal.vague && ["temporal", "timeline", "hybrid"].includes(temporalMode)
    // As of a time: what was true then (valid then), as known now.
    const asOfPoint = temporalMode === "as_of" && temporal.resolved_from ? Math.min(nowMs, (temporal.end_exclusive ?? temporal.event_end_at + 1) - 1) : null
    const structuredLocal = options.isAuto && ["state", "as_of", "timeline"].includes(temporalMode)
    const deadlineMs = options.deadlineMs ?? 900
    const left = () => Math.max(80, deadlineMs - (performance.now() - started))

    // Single shared query embedding across search + passages (latency optimization)
    const tEmbed0 = performance.now()
    const qvec = structuredLocal ? null : await embedQuery(effectiveQuery, Math.min(450, left()))
    const embedMs = Math.round(performance.now() - tEmbed0)

    const wantHistory = options.history ?? (HISTORY.test(rawQuery) || (chatMode && intentInfo.intents.some((intent) => ["cross_session", "temporal", "emotion"].includes(intent))))
    const explicitOverview = asksRecentOverview(rawQuery)
    const emotionalRecall = intentInfo.intents.includes("emotion") && (!options.isAuto || intentInfo.intents.includes("cross_session") || strictWindow)
    // Unasked, the user's own agent is not handed the private tier either, unless the turn is about feelings, an overview or
    // a structured time question: a narrower reader for the facts of this request.
    const factReader = chatMode && options.isAuto && !structuredLocal && !explicitOverview && !emotionalRecall ? reader.restrict({ tiers: ["shared", "life"] }) : reader
    const searchOpts = {
      ...options,
      reader: factReader,
      qvec,
      rerank: structuredLocal ? false : options.rerank,
      temporal,
      mentionsEngineering: intentInfo.mentionsEngineering,
      isEmotion: intentInfo.intents.includes("emotion"),
      history: wantHistory,
      deadlineMs: left(),
      limit: options.limit ?? 8,
    }

    const tCand0 = performance.now()
    const affects = chatMode && (emotionalRecall || explicitOverview || (!options.isAuto && intentInfo.intents.includes("recent")))
      ? queryAffectCandidates(store, { query: effectiveQuery, intents: intentInfo.intents, temporal, asOfMs: options.asOfMs ?? null, allowSpecial: allowSpecialList, tz, agent, reader })
      : []
    const threads = chatMode
      ? queryThreadCandidates(store, { query: effectiveQuery, intents: intentInfo.intents, temporal, asOfMs: options.asOfMs ?? null, allowSpecial: allowSpecialList, tz, agent, reader })
      : []
    const reflections =
      chatMode &&
      (!options.isAuto ||
        intentInfo.intents.includes("recent") ||
        intentInfo.intents.includes("cross_session") ||
        /(?:梳理|总结|反思|变化|偏好|冲突|这周|本周)/.test(rawQuery))
        ? queryReflectionCandidates(store, { query: effectiveQuery, intents: intentInfo.intents, asOfMs: options.asOfMs ?? null, allowSpecial: allowSpecialList, tz, agent, reader })
        : []
    const followup =
      chatMode && options.includeFollowup !== false && options.followupPolicy !== "off"
        ? scoreFollowupCandidates(store, {
            query: rawQuery,
            recentTurns,
            intents: intentInfo.intents,
            agent,
            policy: options.followupPolicy ?? null,
            allowSpecial: allowSpecialList,
            asOfMs: options.asOfMs ?? null,
            tz,
            sessionID: options.sessionID ?? options.excludeSession ?? null,
            maxCandidates: 1,
            reader,
          })
        : { policy: options.followupPolicy ?? "off", candidates: [], skippedReason: "disabled" }

    const needPassages = options.includePassages !== false && left() > 140
    const pLimit = options.passageLimit ?? 4
    const pSince = temporal.event_start_at ?? options.since ?? null
    const pUntil = Number.isFinite(options.asOfMs)
      ? Math.min(options.asOfMs + 1, temporal.event_end_at ? temporal.event_end_at + 1 : options.asOfMs + 1)
      : temporal.event_end_at
        ? temporal.event_end_at + 1
        : options.until ?? null
    const [factSearch, primaryPassages] = await Promise.all([
      search(effectiveQuery, searchOpts),
      needPassages
        ? passages(effectiveQuery, {
            limit: pLimit,
            deadlineMs: left(),
            qvec,
            excludeSession: options.excludeSession ?? null,
            since: pSince,
            until: pUntil,
            asOfMs: options.asOfMs,
            diversifySessions: chatMode,
            reader,
            excludeTerms: chatMode ? extractQueryExclusions(effectiveQuery) : null,
            rerank: options.rerank,
          })
        : Promise.resolve({ results: [], reranked: false, ms: 0 }),
    ])
    // Soft +/-1d boundary backfill ONLY when strict day-window yielded < 2 decent passages (protects midnight boundary sessions)
    let passageSearch = primaryPassages
    const strongPrimaryPassages = (primaryPassages.results ?? []).filter((r) => (r.relevance ?? 0) >= 0.25)
    if (needPassages && temporal.event_start_at != null && temporal.date_precision === "day" && strongPrimaryPassages.length < 2 && left() > 180) {
      const fbUntil = Number.isFinite(options.asOfMs) ? Math.min(options.asOfMs + 1, temporal.event_end_at + DAY) : temporal.event_end_at + DAY
      const fb = await passages(effectiveQuery, {
        limit: pLimit,
        deadlineMs: left(),
        qvec,
        excludeSession: options.excludeSession ?? null,
        since: temporal.event_start_at - DAY,
        until: fbUntil,
        asOfMs: options.asOfMs,
        diversifySessions: chatMode,
        reader,
        excludeTerms: chatMode ? extractQueryExclusions(effectiveQuery) : null,
        rerank: options.rerank,
      })
      const seenChunks = new Set((primaryPassages.results ?? []).map((r) => r.chunk.id))
      const merged = [...(primaryPassages.results ?? []), ...(fb.results ?? []).filter((r) => !seenChunks.has(r.chunk.id))]
      merged.sort((a, b) => b.relevance - a.relevance)
      passageSearch = { results: merged.slice(0, pLimit), reranked: primaryPassages.reranked || fb.reranked, ms: primaryPassages.ms + fb.ms }
    }
    const candMs = Math.round(performance.now() - tCand0)

    // Filter facts against Chat domain policy & privacy post-check
    const filteredReasons = {}
    const bumpFilter = (k) => { filteredReasons[k] = (filteredReasons[k] ?? 0) + 1 }
    const allowExact = allowsExactAddressQuery(rawQuery)
    const factsOut = []
    for (const row of factSearch.results) {
      const f = row.fact
      if (chatMode && !intentInfo.mentionsEngineering && (f.scope?.startsWith("repo:") || (f.section === "work" && f.kind !== "episode"))) {
        // Keep engineering/work facts in explicit queries when they genuinely match named project, entity, date window, or personal outcome,
        // while keeping auto-recall strictly isolated (`isAuto` -> false).
        const isRepo = f.scope?.startsWith("repo:")
        const projectNamed = isRepo && namesProject(effectiveQuery, f.scope.slice(5))
        const personalOutcome = f.section === "preferences" || (intentInfo.intents.includes("emotion") && f.kind === "anti_pattern")
        const strongMatch = options.isAuto
          ? false
          : projectNamed ||
            row.entityMatch ||
            (row.temporalMatch ?? 0) >= 0.8 ||
            (factSearch.reranked && row.relevance >= (personalOutcome ? 0.35 : 0.5)) ||
            (!isRepo && row.relevance >= 0.38)
        if (!strongMatch) {
          bumpFilter("engineering_domain")
          continue
        }
      }
      if (!allowExact && (f.inject_default === 0 || f.location_tier === "exact_address")) {
        bumpFilter("exact_address_blocked")
        continue
      }
      // (the search asked the same reader before its limit; asked again here, on the row as it is handed out)
      if (!factReader.visible(f)) {
        bumpFilter("not_shown_to_reader")
        continue
      }
      if (strictWindow) {
        const rel = windowRelation(f, temporal)
        if (rel === "out") {
          bumpFilter("outside_time_window")
          continue
        }
        row.windowRelation = rel
      } else if (asOfPoint != null) {
        // Valid at that time: begun by then and not yet ended (a value replaced later still counts then).
        const from = f.valid_from ?? f.event_start_at ?? f.recorded_at
        if (from != null && from > asOfPoint) {
          bumpFilter("not_yet_valid_at_as_of")
          continue
        }
        if (f.valid_to != null && f.valid_to <= asOfPoint) {
          bumpFilter("no_longer_valid_at_as_of")
          continue
        }
        row.windowRelation = "valid_at"
      }
      factsOut.push(row)
    }
    // An engineering agent gets only its tiers (ADR-001): shared unasked, shared + life when it searched itself; the user's own
    // agent, unasked, no private tier (factReader above). The reader applied them inside the search, before its limit.

    // The window applies to feelings and threads too: a feeling of another day, a thread with no event in the window, stay out.
    if (strictWindow) {
      for (let i = affects.length - 1; i >= 0; i--) {
        const rel = windowRelation(affects[i].record, temporal)
        if (rel === "out") {
          affects.splice(i, 1)
          bumpFilter("outside_time_window")
        } else affects[i].windowRelation = rel
      }
      for (let i = threads.length - 1; i >= 0; i--) {
        const rels = store.threadEvents(threads[i].thread.thread_id, { asOfMs: options.asOfMs ?? null, includeSuperseded: true }).map((e) => windowRelation(e, temporal))
        if (!rels.includes("in") && !rels.includes("adjacent")) {
          threads.splice(i, 1)
          bumpFilter("outside_time_window")
        } else threads[i].windowRelation = rels.includes("in") ? "in" : "adjacent"
      }
    }

    // Merge into unified, budget-bounded companion items (threads/affects boosted on matching intents)
    const unified = []
    const windowText = describeWindow(temporal, tz)
    if ((chatMode || temporalMode !== "semantic") && windowText && temporalMode !== "semantic") {
      unified.push({
        id: "time:window",
        kind: "temporal_context",
        priority: 2,
        relevance: 1,
        text: `[时间解析·${temporalMode}] 问题所指时间=${windowText}${strictWindow ? "；仅以下窗口内证据可作答，标「邻近」的在窗口外" : ""}${asOfPoint != null ? "；按当时有效的状态回答" : ""}`,
        raw: { temporal, mode: temporalMode },
      })
    }
    if ((temporalMode === "timeline" || temporalMode === "temporal") && strictWindow) {
      const tl = timelineInWindow(store, temporal, {
        tz,
        chat: chatMode,
        reader,
        asOfMs: options.asOfMs ?? null,
        // what the reader may see is the reader's; this only keeps a chat about life free of project facts nobody asked about
        allowFact: (f) => !chatMode || !(f.scope?.startsWith("repo:")) || intentInfo.mentionsEngineering,
      })
      if (tl?.rows.length) {
        unified.push({
          id: "time:timeline",
          kind: "timeline",
          priority: 1.5,
          relevance: 1,
          text: redact(`[时间线 ${windowText}，共 ${tl.total} 条，按时间]\n${tl.rows.map((r) => `- ${r.text}`).join("\n")}`),
          raw: tl,
        })
      } else if (tl) {
        unified.push({ id: "time:timeline", kind: "timeline", priority: 1.5, relevance: 1, text: `[时间线 ${windowText}] 记忆里这段时间没有记录（不要编造）`, raw: tl })
      }
    }
    for (const af of affects) {
      const boost = intentInfo.intents.includes("emotion") ? 0.35 : 0.1
      unified.push({
        id: af.id,
        kind: "affect",
        priority: af.score + boost,
        relevance: af.relevance,
        text: redact(`[情绪·${af.explicit ? "明确" : "不确定观察"} ${af.dateLabel ?? ""}] ${af.record.emotion}${af.record.cause ? `（原因：${af.record.cause}）` : ""} —— 原话：「${af.record.evidence_quote}」${af.uncertaintyNote ? ` [${af.uncertaintyNote}]` : ""}`),
        raw: af,
      })
    }
    for (const th of threads) {
      const boost = intentInfo.intents.includes("thread") || intentInfo.intents.includes("cross_session") ? 0.35 : 0.12
      const histStr = th.thread.status !== "unknown" && th.history.length
        ? `；历史演变：${th.history.slice(-2).map((h) => `${h.occurred ?? ""} ${h.state}[已取代]`).join(" → ")}`
        : ""
      const moodStr = th.linkedAffects?.length
        ? `；关联情绪：${th.linkedAffects.slice(0, 2).map((a) => `${a.emotion}[${a.evidence_type === "explicit" ? "明确" : "不确定观察"}]`).join("、")}`
        : ""
      // The fold (temporal.mjs): current status with when it became so, corrections, a contradiction pending; as of a past time
      // too when asked ("当时").
      const cutoff = Number.isFinite(options.asOfMs) ? options.asOfMs : null
      const st = store.threadState?.(th.thread.thread_id, { nowMs, validAt: cutoff, knownAt: cutoff, staleDays: 14 })
      const since = th.thread.status === "unknown" ? null : st?.chain?.at(-1)?.valid_from
      const stateBits = []
      if (since != null) stateBits.push(`自${formatDateWithPrecision({ occurred_at: since, date_precision: st.head?.date_precision }, tz)}起有效`)
      if (st?.corrected?.length) stateBits.push(`已更正${st.corrected.length}条旧说法`)
      const pend = (st?.pending ?? []).filter((p) => !p.settled_by)
      if (pend.length) stateBits.push(`待确认矛盾：${pend.map((p) => (p.kind === "conflicting_end" ? `结局冲突(${[].concat(p.to).join("/")})` : p.kind === "progress_after_end" ? "结束后又有进展" : "推断的变化")).join("、")}`)
      let asOfStr = ""
      if (asOfPoint != null) {
        const then = store.threadState?.(th.thread.thread_id, { validAt: asOfPoint, knownAt: cutoff, nowMs })
        const knownThen = store.threadState?.(th.thread.thread_id, { validAt: asOfPoint, knownAt: asOfPoint, nowMs })
        const d = formatDateWithPrecision({ occurred_at: asOfPoint }, tz)
        asOfStr = then?.status === "unknown"
          ? `；截至${d}的记录有冲突，当时的状态无法确认`
          : then?.head
            ? `；截至${d}的状态=${then.status}「${then.head.state ?? then.head.summary}」${knownThen?.status && knownThen.status !== then.status ? `（当时记忆中记为${knownThen.status}，之后才得知）` : ""}`
            : `；截至${d}这件事还没有记录`
      }
      const conflictingSources = th.conflictingEvidence.map((source) => `依据会话 ${source.session_id}「${source.quote.slice(0, 55)}」`)
      const uncertainty = [...stateBits, ...conflictingSources].join("；")
      const stateDetail = th.thread.status === "unknown"
        ? `当前状态无法确认${uncertainty ? `（${uncertainty}）` : ""}`
        : `当前状态=${th.thread.current_state}（${th.dateLabel ?? ""}，${th.head.date_precision && th.head.date_precision !== "day" ? `${th.head.date_precision}精度，` : ""}依据会话 ${th.head.session_id ?? "?"}「${th.head.evidence_quote}」${stateBits.length ? `；${stateBits.join("；")}` : ""}）`
      unified.push({
        id: th.id,
        kind: "thread",
        priority: th.score + boost + (temporalMode === "state" || temporalMode === "as_of" ? 0.3 : 0),
        relevance: th.relevance,
        text: redact(`[生活线程·${th.thread.status}${th.windowRelation === "adjacent" ? "·邻近窗口外" : ""} | ${th.thread.thread_id}] ${th.thread.topic}：${stateDetail}${asOfStr}${histStr}${moodStr}${th.uncertaintyNote ? ` [${th.uncertaintyNote}]` : ""}`),
        raw: th,
      })
    }
    for (const rf of reflections.slice(0, 1)) {
      unified.push({
        id: rf.id,
        kind: "reflection",
        priority: Math.min(0.68, rf.score),
        relevance: rf.relevance,
        text: redact(`[衍生反思·非原话 ${rf.reflection.week_key ?? ""}|依据 ${rf.derived_from.slice(0, 2).join(",")}] ${rf.reflection.summary.slice(0, 140)}`),
        raw: rf,
      })
    }
    for (const fu of (followup.candidates ?? []).slice(0, 1)) {
      const alreadyThread = threads.some((t) => t.thread.thread_id === fu.thread_id || t.thread.id === fu.thread_id)
      unified.push({
        id: fu.id,
        kind: "followup_hint",
        priority: alreadyThread ? 0.56 + fu.score * 0.15 : 0.62 + fu.score * 0.25,
        relevance: fu.score,
        text: redact(fu.text),
        raw: fu,
      })
    }
    for (const row of factsOut) {
      const f = row.fact
      const dt = formatDateWithPrecision(f, tz)
      unified.push({
        id: f.id,
        kind: "fact",
        priority: row.score + (row.temporalMatch ? 0.2 : 0),
        relevance: row.relevance,
        text: redact(`[${f.section}/${f.kind}${dt ? ` ${dt}` : ""}${f.date_precision && !["day", "unknown"].includes(f.date_precision) ? `·${f.date_precision}精度` : ""}${f.status === "superseded" ? "·历史" : ""}${row.windowRelation === "adjacent" ? "·邻近窗口外" : ""}] ${f.text}`),
        raw: row,
      })
    }
    unified.sort((a, b) => b.priority - a.priority)

    const budget = chatMode ? CHAT_BUDGET : ENG_BUDGET
    const maxItems = options.maxItems ?? (options.isAuto && chatMode ? CHAT_BUDGET.autoMaxItems : chatMode ? 6 : 5)
    const maxBudget = options.maxChars ?? (options.isAuto && chatMode ? 840 : budget.autoChars)
    const singleMax = options.isAuto && chatMode ? 360 : budget.singleItemMaxChars
    const selected = []
    let usedChars = 0
    for (const item of unified) {
      if (selected.length >= maxItems) break
      const clipped = item.text.length > singleMax ? item.text.slice(0, singleMax - 1) + "…" : item.text
      if (usedChars + clipped.length > maxBudget && selected.length > 0) break
      if (!reader.openSpecial(clipped)) {
        bumpFilter("post_special_redacted")
        continue
      }
      selected.push({ ...item, text: clipped })
      usedChars += clipped.length
    }

    // (passages() asked the same reader before its limit; asked again on what is handed out)
    const passagesOut = reader.take(passageSearch.results ?? [], "passage", Infinity, (r) => r.chunk)
    const explanations = selected.map((it) => formatRecallExplanation(it, tz))
    const noEvidence = selected.length === 0 && passagesOut.length === 0
    const trace = sanitizeTrace({
      agent,
      intents: intentInfo.intents,
      expanded: exp.expanded,
      temporal,
      temporalMode,
      followupPolicy: followup.policy,
      followupSkipped: followup.skippedReason ?? null,
      counts: { facts: factsOut.length, affects: affects.length, threads: threads.length, reflections: reflections.length, followups: followup.candidates?.length ?? 0, passages: passagesOut.length, selected: selected.length },
      filteredReasons,
      selectedIds: selected.map((s) => s.id),
      explanations,
      budgetChars: usedChars,
      ms: { total: Math.round(performance.now() - started), embed: embedMs, candidates: candMs, search: factSearch.ms, passages: passageSearch.ms ?? 0 },
    })

    return {
      items: selected,
      facts: factsOut,
      affects,
      threads,
      reflections,
      followup,
      passages: passagesOut,
      explanations,
      reranked: factSearch.reranked || !!passageSearch.reranked,
      intents: intentInfo.intents,
      expanded: exp,
      temporal,
      temporalMode,
      noEvidence,
      pureAck: false,
      trace,
    }
  }

  async function auto(query, { deadlineMs = 800, exclude = new Set(), session, context = {}, agent = null, recentTurns = [], asOfMs = undefined, tz = DEFAULT_TZ(), companionRetrieval = true, includeFollowup = true } = {}) {
    const text = String(query ?? "").trim()
    if (!text) return { facts: [], reason: "skipped" }

    // Chat Agent policy: remove < 12 char blind skip, expand short turns over last 3 turns, keep pure ack guard
    if (companionRetrieval !== false && isChatAgent(agent)) {
      if (isPureAck(text)) return { facts: [], reason: "skipped_pure_ack" }
      const ret = await retrieve(text, {
        agent,
        reader: readerFor(store, { agent, mode: "auto", privateAccess: engineeringPrivateAccess, project: context.project, allowSpecial: allowSpecial(), asOf: asOfMs }),
        recentTurns,
        asOfMs,
        tz,
        deadlineMs,
        excludeSession: session,
        includePassages: false,
        includeFollowup,
        companionRetrieval,
        isAuto: true,
      })
      if (ret.pureAck) return { facts: [], reason: "skipped_pure_ack", trace: ret.trace }
      const freshFacts = ret.facts.filter(
        (row) =>
          row.fact.status === "active" &&
          !row.fact.valid_to &&
          !row.fact.revalidate &&
          !store.pendingFor(row.fact.id) &&
          !exclude.has(row.fact.id) &&
          !(session && store.evidenceSessions(row.fact.id).every((s) => s === session)),
      )
      const structured = ["state", "as_of", "timeline"].includes(ret.temporalMode)
      const companionItems = ret.items.filter((it) => {
        if (exclude.has(it.id)) return false
        if (it.kind === "affect" || it.kind === "thread") return it.relevance >= 0.30 || structured
        if (it.kind === "reflection") return it.relevance >= 0.42
        if (it.kind === "followup_hint") return true
        return it.relevance >= 0.52 || (!ret.reranked && it.priority >= 0.5)
      })
      const topScore = companionItems[0]?.relevance ?? freshFacts[0]?.relevance ?? 0
      const hasStructuredHit = companionItems.some(
        (it) => it.kind === "affect" || it.kind === "thread" || it.kind === "followup_hint" || it.raw?.temporalMatch > 0,
      )
      if (!companionItems.length || (!ret.reranked && !hasStructuredHit && topScore < 0.35)) {
        return { facts: [], items: [], reason: ret.reranked ? "below_threshold" : "no_evidence", ms: ret.trace.ms.total, trace: ret.trace }
      }
      return {
        facts: freshFacts.slice(0, CHAT_BUDGET.autoMaxItems),
        items: companionItems.slice(0, CHAT_BUDGET.autoMaxItems),
        reason: null,
        ms: ret.trace.ms.total,
        trace: ret.trace,
      }
    }

    if (text.length < MIN_CHARS || SKIP.test(text)) return { facts: [], reason: "skipped" }
    // What the conversation in front of the agent already covers needs nothing from memory: no entity of the memory's is named,
    // and every word that carries meaning is in the previous message or the panel tab.
    if (!store.entitiesIn(text).length && (context.previous || context.tab)) {
      const live = new Set(words(`${context.previous ?? ""} ${context.tab ?? ""}`))
      const own = words(text).filter((w) => w.length >= 2 && !FILLER.has(w))
      if (own.length && own.every((w) => live.has(w))) return { facts: [], reason: "covered_by_context" }
    }
    const setting = [context.project, context.tab, context.previous ? String(context.previous).slice(0, 160) : null].filter(Boolean).join(" · ")
    const asked = setting ? `${setting}\n${text.slice(0, 1800)}` : text.slice(0, 2000)
    // A fact of one project is never put into another project's conversation (nor into one about no project, unless the
    // project is named in it).
    const here = (context.scopes ?? []).filter((s) => s.startsWith("repo:"))
    // Named as a word of its own, not as part of another (Claude review on #73, round 2: "api" in "更 rapid 一点").
    const named = (scope) => namedScope(asked, scope)
    const eligible = (f) =>
      f.status === "active" &&
      !f.valid_to &&
      !f.revalidate &&
      !store.pendingFor(f.id) &&
      (!f.scope?.startsWith("repo:") || here.includes(f.scope) || named(f.scope)) &&
      // Nor a fact about another machine, unless the message names it.
      hostHere(store, f, asked, host)
    // Nothing asked: an engineering agent gets only the shared tier (ADR-001), whatever the reranker thinks of the rest, and
    // only what is in force here (`eligible`). Both are this request's reader (access.mjs), asked inside the search and the
    // exact lookup before their limits: a fact it may not be given takes no place among the twelve.
    const reader = readerFor(store, { agent: agent ?? "build", mode: "auto", allowSpecial: allowSpecial(), narrow: (rows) => rows.filter((row) => eligible(row.fact ?? row)) })
    const allowedNow = (rows) => rows.filter((row) => reader.visible(row.fact ?? row))
    let found = await search(asked, { deadlineMs, limit: 12, scopes: context.scopes, episodes: false, reader })
    if (!found.reranked) {
      // No reranker (the V100 daemon away, busy or slow): what is in force about the things the message names, by exact lookup,
      // instead of nothing (A-6, 2026-12-11: exact lookup found more of the right facts than the reranked search on a polluted
      // store). The same filters below apply; only the score thresholds do not, as there are no scores.
      const names = store.entitiesIn(asked)
      if (!names.length) return { facts: [], reason: found.unranked ?? "no_reranker", ms: found.ms }
      const ids = new Set()
      // the 12 per thing count facts this conversation may be given: another project's newer facts do not use them up
      // (Codex round 19 on #101). This lookup never opened a special section (it ran without any): kept so, the narrower.
      const exact = reader.restrict({ allowSpecial: [] })
      for (const e of names) for (const f of runPlan(store, { entity: e.shown, limit: 12 }, { reader: exact }).facts) ids.add(f.id)
      const exactRows = [...ids].map((id) => ({ fact: store.fact(id), relevance: 1 })).filter((row) => row.fact)
      // through the same boundary as the search's own results (130a 1)
      const handed = await handOn(exactRows, ({ fact }) => factSessions(fact), wholeFact, true, null, factFrom)
      found = { ...found, exact: true, results: handed.rows, sources: handed.sources }
    }
    const live = allowedNow(found.results)
    const fresh = live.filter((row) => !(session && store.evidenceSessions(row.fact.id).every((s) => s === session)))
    if (found.exact) {
      // Exact lookup: the values the user set first, then the rest, newest first (runPlan's order), within the same budget.
      const facts = []
      let chars = 0
      for (const row of [...fresh].sort((a, b) => Number(!!b.fact.slot?.startsWith("value.")) - Number(!!a.fact.slot?.startsWith("value.")))) {
        if (exclude.has(row.fact.id) || chars + row.fact.text.length > AUTO_CHARS) continue
        facts.push(row)
        chars += row.fact.text.length
        if (facts.length >= AUTO_MAX) break
      }
      return { facts, reason: facts.length ? null : "no_reranker", exact: true, ms: found.ms }
    }
    const ordered = [...fresh].sort((a, b) => b.relevance - a.relevance)
    const scored = (row) => ({ id: row.fact.id, relevance: Math.round(row.relevance * 1000) / 1000 })
    const top = ordered[0]?.relevance ?? 0
    const fourth = ordered[3]?.relevance ?? 0
    if (judge) {
      // Anti-patterns first: a way that failed before is what the agent most needs to know before it tries it again.
      const shortlist = ordered
        .filter((row) => row.relevance >= COARSE && !exclude.has(row.fact.id))
        .sort((a, b) => Number(b.fact.kind === "anti_pattern") - Number(a.fact.kind === "anti_pattern") || b.relevance - a.relevance)
        .slice(0, SHORTLIST)
      const looked = shortlist.map(scored)
      if (!shortlist.length) return { facts: [], reason: "below_threshold", ms: found.ms, candidates: ordered.slice(0, 3).map(scored) }
      // A flat line of scores means nothing hits: the judge is not asked (unless an anti-pattern is among them).
      const fifth = ordered[4]?.relevance ?? 0
      if (top - fifth < JUDGE_GAP && !shortlist.some((row) => row.fact.kind === "anti_pattern")) return { facts: [], reason: "no_gap", ms: found.ms, candidates: looked }
      let verdict
      const asked = performance.now()
      try {
        // the judge's prompt is made of these facts: sent only while every conversation they stand in may still be handed on
        const g = boundary?.()
        verdict = await judge({ query: text, context, candidates: shortlist, hold: g && found.sources ? holdOver(g, found.sources) : null })
      } catch (error) {
        return { facts: [], reason: String(error?.message ?? "judge_failed").slice(0, 40), ms: found.ms, judged: Math.round(performance.now() - asked), candidates: looked }
      }
      const facts = verdict.ids.map((id) => shortlist.find((row) => row.fact.id === id)).filter(Boolean)
      return { facts, reason: facts.length ? null : "judge_none", judged: verdict.ms, ms: found.ms, shortlist: shortlist.length, candidates: looked }
    }
    const looked = ordered.slice(0, SHORTLIST).map(scored)
    if (top < AUTO_THRESHOLD) return { facts: [], reason: "below_threshold", ms: found.ms, candidates: looked.slice(0, 3) }
    if (top - fourth < GAP) return { facts: [], reason: "no_gap", ms: found.ms, candidates: looked }
    const facts = []
    let chars = 0
    for (const row of ordered) {
      if (row.relevance < AUTO_THRESHOLD || exclude.has(row.fact.id)) continue
      if (row.relevance < fourth + GAP) break
      if (chars + row.fact.text.length > AUTO_CHARS) break
      facts.push(row)
      chars += row.fact.text.length
      if (facts.length >= AUTO_MAX) break
    }
    return { facts, reason: facts.length ? null : "below_threshold", ms: found.ms, candidates: looked }
  }

  /** Facts that a request carried unasked: counted on the fact (injected), once per recall that reached a request. */
  function delivered(rows) {
    const at = Date.now()
    for (const row of rows ?? []) store.db.query("UPDATE facts SET injected = injected + 1, last_recalled = ? WHERE id = ?").run(at, row.fact.id)
  }

  let matrix = null
  const chunkMatrix = () => {
    // Keyed on the revision every insert, update and delete moves (Claude review on #73, round 3: count and largest id stayed
    // the same when one vector went and another came); count and id still for a file written without the triggers.
    const stamp = store.db.query("SELECT COUNT(*) AS n, MAX(chunk_id) AS m FROM chunk_vectors").get()
    const key = `${store.get("chunk_vectors_rev")}:${stamp.n}:${stamp.m}`
    if (!matrix || matrix.key !== key) matrix = { key, ...store.chunkMatrix(EMBEDDER) }
    return matrix
  }

  /**
   * The cold layer: passages of the user's conversations as they were said, by words (with every name of the entities the query
   * names) and by meaning (an exact scan over all passage vectors), fused and reranked. [{chunk, relevance}].
   */
  async function passages(query, options = {}) {
    const started = performance.now()
    const left = () => (options.deadlineMs ?? 5000) - (performance.now() - started)
    const lexicalQuery = options.diversifySessions ? expandCompanionTerms(query) : query
    const named = store.entitiesIn(lexicalQuery)
    const where = { since: options.since ?? null, until: options.until ?? null, excludeSession: options.excludeSession ?? null }
    // The request's reader (access.mjs) admits a passage: its conversation (project, privacy), the sections open now, not a
    // turn a retracted fact came from (Claude review on #73, round 2), said by the as-of time. The rest is what was asked.
    const reader = readerOf(options)
    const eligible = (chunk) =>
      chunk &&
      reader.passage(chunk) &&
      (!where.since || chunk.at >= where.since) &&
      (!where.until || chunk.at < where.until) &&
      (!where.excludeSession || chunk.session_id !== where.excludeSession)
    // What may be returned (closed sections included) is decided before the shortlists, as for facts (Codex on #73).
    const lexical = store
      .lexicalChunks(match(`${lexicalQuery} ${store.namesOf(named.map((e) => e.id)).join(" ")}`), 400, where)
      .filter((row) => eligible(store.chunk(row.id)))
      .slice(0, 40)
    const queryFence = boundary?.() && options.sources ? fenceOver(boundary(), options.sources) : null
    const qvec = options.qvec === undefined ? await embedQuery(query, Math.max(200, Math.min(2000, left())), queryFence) : options.qvec
    let dense = []
    if (qvec) {
      // Pre-filter chunk IDs by date window in 1 SQLite query so narrow windows ("昨天") never probe store.chunk() 13k times
      const windowIds =
        where.since != null || where.until != null
          ? new Set(reader.passageIdsBetween(where.since, where.until))
          : null
      const m = chunkMatrix()
      if (m.dim === qvec.length) {
        const scores = new Float32Array(m.ids.length)
        for (let j = 0; j < m.ids.length; j++) {
          if (windowIds && !windowIds.has(m.ids[j])) {
            scores[j] = -1e9
            continue
          }
          let dot = 0
          const base = j * m.dim
          for (let i = 0; i < m.dim; i++) dot += qvec[i] * m.data[base + i]
          scores[j] = dot * m.scales[j]
        }
        const order = [...scores.keys()].filter((j) => scores[j] > -1e8).sort((a, b) => scores[b] - scores[a])
        for (const j of order) {
          if (dense.length >= 40) break
          if (eligible(store.chunk(m.ids[j]))) dense.push({ id: m.ids[j], score: scores[j] })
        }
      }
    }
    const fused = new Map()
    lexical.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    dense.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    if (where.since != null && where.until != null && fused.size < 20) {
      // Lower weight (0.25) than lexical/dense matches so FTS keyword hits never get evicted by untargeted turns from the same day
      try {
        const timed = reader.pagePassages({ where: ["role = 'user'", "at >= ?", "at < ?"], args: [where.since, where.until] }, 20, eligible)
        timed.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 0.25 / (RRF_K + rank + 1)))
      } catch {}
    }
    const excl = options.excludeTerms
    let rows = [...fused.entries()]
      .map(([id, rrf]) => ({ chunk: store.chunk(id), rrf }))
      .filter(({ chunk }) => eligible(chunk))
      .map((row) => {
        if (!excl?.size) return row
        const lower = row.chunk.text.toLowerCase()
        return [...excl].some((term) => lower.includes(term)) ? { ...row, rrf: row.rrf * 0.45 } : row
      })
      .sort((a, b) => b.rrf - a.rrf)
      .slice(0, 24)
    // as Core hands each passage on now: the reranker, and whoever asked, get that (130a 1, 4)
    const handed = await handOn(rows, ({ chunk }) => [chunk.session_id], ({ chunk }) => chunk.text, false, options.sources, ({ chunk }) => ofTurn(chunk))
    // what the user took back while this was asked: told again at each hand-off, as Memory stands then (277a 2)
    const fresh = (list) => list.filter(({ chunk }) => !namesTakenBack(chunk))
    rows = fresh(handed.rows.map((row, i) => (handed.texts[i] === row.chunk.text ? row : { ...row, chunk: { ...row.chunk, text: handed.texts[i] } })))
    let reranked = false
    if (rag && options.rerank !== false && rows.length && left() > 120) {
      const headLimit = options.rerankTop ?? (left() < 550 ? 8 : 12)
      const head = rows.slice(0, headLimit)
      const capChars = options.rerankChars ?? 550
      try {
        const scores = await rag.rerank(query, head.map(({ chunk }) => chunk.text.slice(0, capChars)), Math.max(150, Math.floor(left())), stillMine(transport(handed), head.map(({ chunk }) => chunk)))
        head.forEach((row, i) => (row.relevance = sigmoid(scores[i])))
        rows = head
        reranked = true
      } catch {}
    }
    const max = Math.max(...rows.map((r) => r.rrf), 1e-9)
    for (const row of rows) {
      if (row.relevance === undefined) row.relevance = (row.rrf / max) * 0.5
      if (excl?.size) {
        const lower = row.chunk.text.toLowerCase()
        if ([...excl].some((term) => lower.includes(term))) row.relevance *= 0.45
      }
    }
    // nothing is awaited from here to the return: what is returned is told as Memory stands as it goes
    rows = fresh(rows)
    rows.sort((a, b) => b.relevance - a.relevance)
    const lim = options.limit ?? 5
    if (options.diversifySessions && rows.length > 2) {
      const perSess = new Map()
      const diversified = []
      const deferred = []
      for (const r of rows) {
        const c = perSess.get(r.chunk.session_id) ?? 0
        if (c < 2) {
          perSess.set(r.chunk.session_id, c + 1)
          diversified.push(r)
        } else deferred.push(r)
      }
      return { results: [...diversified, ...deferred].slice(0, lim), sources: handed.sources, reranked, ms: Math.round(performance.now() - started) }
    }
    return { results: rows.slice(0, lim), sources: handed.sources, reranked, ms: Math.round(performance.now() - started) }
  }

  /**
   * The facts of `ids` as they may be handed to a model now, through the same boundary as a search's results (each screened whole;
   * one Core withholds a word of is left out), and the sources they stand in joined with `options.sources`: what a prompt made of
   * stored facts (reconciliation's "existing") is built from, never the rows reloaded unchecked (132a 1).
   */
  async function vouch(ids, options = {}) {
    const rows = [...new Set(ids)].map((id) => ({ fact: store.fact(id) })).filter((r) => r.fact)
    const handed = await handOn(rows, ({ fact }) => factSessions(fact), wholeFact, true, options.sources ?? null, factFrom)
    return { facts: handed.rows.map((r) => r.fact), sources: handed.sources }
  }

  return { search, retrieve, auto, delivered, vectors, passages, vouch }
}

/** Fills in vectors for passages of the cold layer that have none. */
/**
 * The one boundary of what goes to the embedding model (127a 1, 2): `gate` is the engine's — `admits(session)` (its admission:
 * null while a withdrawal that bears on the conversation's words has not reached Core), `view(session)` (Core's stamp of what
 * it withholds of it) and `screen(session, texts)` (the texts as Core would hand them to a model now). Rows of a conversation not
 * admitted are left out (`skip`), the rest go on; each text is screened by every conversation it stands in, and `whole` rows (a
 * fact) whose screen changes anything are left out, while a passage goes as screened. `fence()` is asked by the transport right
 * before the request is written, and again before the vectors are kept: anything moved, nothing goes or is kept.
 */
const digest = (text) => createHash("sha256").update(String(text)).digest("hex").slice(0, 32)
/**
 * Whether a model's passage names an identifier of what the user took back, as Memory stands now (store.namesTakenBack); one
 * that cannot be told is held back (277a 4). Set per store by recall and the embedder.
 */
const takenBackOf = (store) => (chunk) => {
  if (chunk?.role !== "assistant" || typeof store?.namesTakenBack !== "function") return false
  try {
    return store.namesTakenBack(chunk)
  } catch {
    return true
  }
}
/**
 * A transport's fence that also asks, as the request is written (inside Core's commit, nothing awaited after), whether a passage
 * of it names what the user took back meanwhile: then nothing goes (277a 1, 2).
 */
const stillClear = (fence, chunks, names) => {
  const check = () => {
    if (chunks.some(names)) throw MOVED()
  }
  if (!fence) return async (write) => (check(), write?.())
  return (write) => fence(write ? () => (check(), write()) : undefined)
}
const MOVED = () => Object.assign(new Error("what this was screened under moved"), { code: "WITHDRAWN" })
// `ofRow(r)`: the user's message a passage is part of (withdrawal.screen's `of`), screened as that message is (165a 3)
export async function bounded(rows, { sessionsOf, textOf, gate, skip, skipRow = null, whole = false, ofRow = null }) {
  if (!gate) return { rows, texts: rows.map(textOf), fence: async (write) => write?.() }
  const at = new Map(), seen = new Map()
  for (const r of rows) for (const s of sessionsOf(r)) if (!at.has(s)) at.set(s, gate.admits(s))
  for (const [s, a] of at) if (a === null) skip.add(s)
  let kept = rows.filter((r) => sessionsOf(r).every((s) => at.get(s) !== null))
  if (gate.view) for (const s of at.keys()) if (at.get(s) !== null) seen.set(s, await gate.view(s))
  const texts = new Map(kept.map((r) => [r, textOf(r)]))
  if (gate.screen)
    for (const s of seen.size ? seen.keys() : [...at.keys()].filter((k) => at.get(k) !== null)) {
      const mine = kept.filter((r) => sessionsOf(r).includes(s))
      if (!mine.length) continue
      const out = ofRow ? await gate.screen(s, mine.map((r) => texts.get(r)), undefined, mine.map((r) => ofRow(r, s))) : await gate.screen(s, mine.map((r) => texts.get(r)))
      mine.forEach((r, i) => {
        const was = texts.get(r)
        if (out[i] === was || (typeof was !== "string" && JSON.stringify(out[i]) === JSON.stringify(was))) return
        if (whole) texts.delete(r)
        else texts.set(r, out[i])
      })
    }
  for (const r of kept) if (!texts.has(r)) skipRow?.(r)
  kept = kept.filter((r) => texts.has(r))
  const sources = { at: new Map([...at].filter(([, a]) => a !== null)), seen }
  return { rows: kept, texts: kept.map((r) => texts.get(r)), fence: fenceOver(gate, sources), sources }
}

/**
 * What a model request made of these sources is handed off under (llm.mjs ask's `hold`): Core's stamp of each conversation, as
 * it was judged (only where Core's views are told), and Memory's own admission of each, synchronous (throws WITHDRAWN when one
 * moved); `check`: the same, asked from here, for a host that cannot check it at its hand-off.
 */
export function holdOver(gate, { at, seen }) {
  const admit = () => {
    for (const [s, a] of at) if (gate.admits(s) !== a) throw MOVED()
  }
  const stamps = gate.view ? Object.fromEntries([...at.keys()].map((s) => [s, seen.get(s) ?? ""])) : {}
  return { stamps, admit, check: () => fenceOver(gate, { at, seen })(() => {}) }
}

/** Two sets of sources as one: a conversation in both keeps what it was first judged by (a later difference is a move). */
export function joinSources(a, b) {
  if (!a) return b ?? null
  if (!b) return a
  const at = new Map(a.at), seen = new Map(a.seen)
  for (const [s, t] of b.at) if (!at.has(s)) at.set(s, t)
  for (const [s, v] of b.seen) if (!seen.has(s)) seen.set(s, v)
  return { at, seen }
}

/**
 * The one last word before anything made of conversations' words goes to a model (an embedding, a rerank, a prompt):
 * `fence(write)`. Core's views first (they are waited for), then every admission, with nothing awaited after: a withdrawal
 * queued while a view was asked for is seen (128a 1). The views are then held all at once, inside Core's own write transaction
 * (gate.stable: no change of what Core withholds, from any process, can land meanwhile), the admissions asked there, and
 * `write` run there, synchronously (129a 2); a Core with views and no such commit lets nothing through.
 */
export function fenceOver(gate, { at, seen }) {
  const admissions = () => {
    for (const [s, a] of at) if (gate.admits(s) !== a) throw MOVED()
  }
  return async (write) => {
    if (gate.view) for (const s of at.keys()) if ((await gate.view(s)) !== seen.get(s)) throw MOVED()
    admissions()
    if (!write) return
    // a process that is not Core (MCP): its write goes through Core's hand-off protocol, admissions asked inside it (132a 3)
    if (typeof gate.handOff === "function") return gate.handOff(admissions, write)
    if (!gate.view) return write()
    if (typeof gate.stable !== "function") throw Object.assign(new Error("Core offers no stable commit: nothing is sent"), { code: "UNFENCED", fenced: true })
    const r = await gate.stable(Object.fromEntries([...at.keys()].map((s) => [s, seen.get(s)])), () => (admissions(), write()))
    if (r === undefined || r === null) throw Object.assign(new Error("Core offers no stable commit: nothing is sent"), { code: "UNFENCED", fenced: true })
    if (!r.held) throw MOVED()
    if ("error" in r) throw r.error
    return r.value
  }
}

/** How long one call for the vectors of passages or facts may take. */
const PASSAGES_MS = 20_000

/**
 * How many texts go to the embedding service at once: what comes back in time. On the CPU 64 passages took 32 to 98 s and a call
 * waits 20: from 2026-12-04 to 12-22 the first 64 were sent every night, given up and sent again the night after, and no passage
 * got a vector. A call that outlives its time is made again with half as many texts; one that took less than a quarter of its
 * time may be followed by one with twice as many.
 */
function portion(most) {
  let size = Math.min(8, most)
  return {
    get size() {
      return size
    },
    kept(ms, limit) {
      if (ms * 4 < limit) size = Math.min(most, size * 2)
    },
    /** Whether fewer texts may still make it. */
    late(error) {
      if (size === 1 || (error?.code !== "TIMEOUT" && error?.code !== "DEADLINE")) return false
      size = Math.floor(size / 2)
      return true
    },
  }
}

/**
 * Fills in vectors for passages of the cold layer that have none: as Core would hand them to a model now. `budgetMs`: no further
 * call after that; `sweep` false: the vectors there are not looked at again (the nightly pass does).
 */
export async function embedChunks(store, rag, { batch = 64, max = 50_000, gate = null, budgetMs = Infinity, sweep = true, stop = () => false } = {}) {
  if (!rag) return 0
  const until = performance.now() + budgetMs
  const size = portion(batch)
  let done = 0
  const skip = new Set()
  // Every vector keeps the digest of the words it was made from (128a 3). A conversation whose view Core changed since its vectors
  // were last looked at (or whose view cannot be told) has them screened again, and each not made from what Core would hand on
  // now is made again: a forget made after a vector, a forget taken back, and a vector of unknown words (one made before digests
  // were kept) alike (129a 3).
  if (sweep && gate?.screen)
    for (const s of store.vectoredSessions()) {
      if (gate.admits(s) === null) continue
      let v = null
      try {
        v = gate.view ? await gate.view(s) : null
      } catch {
        break
      }
      if (v !== null && store.get(`vecview:${s}`) === v) continue
      let ok = true
      for (let page = store.sessionVectors(s, batch), last = 0; page.length; page = store.sessionVectors(s, batch, last)) {
        last = page.at(-1).id
        let now
        try {
          now = await bounded(page, { sessionsOf: (r) => [r.session_id], textOf: (r) => r.text, gate, skip: new Set(), ofRow: ofTurn })
        } catch {
          ok = false
          break
        }
        if (now.rows.length < page.length) ok = false
        now.rows.forEach((r, i) => digest(now.texts[i]) !== r.shown && store.dropChunkVector(r.id))
      }
      if (ok && v !== null) store.set(`vecview:${s}`, v)
    }
  // a model's passage naming what the user took back goes to no embedding model while it stands so (277a 1): left unembedded,
  // for a later pass once it is restored; a pass goes on past it in passage order, so none behind it waits on it (278a 3)
  const names = takenBackOf(store)
  let after = null
  while (done < max && performance.now() < until && !stop()) {
    const from = after
    const found = store.unembeddedChunks(EMBEDDER, size.size, [...skip], after)
    if (!found.length) break
    after = found.at(-1).id
    const clear = found.filter((r) => !names(r))
    if (!clear.length) continue
    let prepared
    try {
      prepared = await bounded(clear, { sessionsOf: (r) => [r.session_id], textOf: (r) => r.text, gate, skip, ofRow: ofTurn })
    } catch {
      break
    }
    const { rows, texts } = prepared
    if (!rows.length) continue
    const fence = stillClear(prepared.fence, rows.map((r, i) => ({ ...r, text: texts[i] })), names)
    let vecs
    const began = performance.now()
    try {
      await fence()
      vecs = await rag.embed(texts, "passage", PASSAGES_MS, fence)
      size.kept(performance.now() - began, PASSAGES_MS)
      // kept only under the view they were screened under, committed inside Core's stable commit: moved while they were embedded,
      // not kept and made again later; and no vector of an older view lands behind a sweep of a newer one (130a 5). A passage erased
      // while it was being embedded (an erase takes the assistant's restatement too, Claude review on #73, round 3) is skipped,
      // not a failed batch.
      await fence(() => store.db.transaction(() => rows.forEach((row, i) => store.chunk(row.id) && store.setChunkVector(row.id, EMBEDDER, vecs[i], digest(texts[i]))))())
    } catch (error) {
      if (!size.late(error)) break
      after = from
      continue
    }
    done += rows.length
  }
  return done
}

/** Fills in vectors for facts that have none (in the background, while the daemon answers). */
export async function embedMissing(store, rag, { batch = 64, max = 2048, gate = null } = {}) {
  if (!rag) return 0
  const size = portion(batch)
  let done = 0
  const skip = new Set(), held = new Set()
  while (done < max) {
    const found = store.unembedded(EMBEDDER, size.size, [...skip])
    if (!found.length) break
    // a fact goes out only while every conversation it stands in (its evidence, standing or held) is admitted and lets all of
    // its words through (126a 1, 127a 1)
    let prepared
    try {
      prepared = await bounded(found, { sessionsOf: (r) => r.sessions ?? [], textOf: (r) => (r.condition ? `${r.text}（${r.condition}）` : r.text), gate, skip: held, skipRow: (r) => skip.add(r.id), whole: true, ofRow: (r, s) => fromOf(store.fact(r.id), s) })
    } catch {
      break
    }
    const { rows, texts, fence } = prepared
    for (const r of found) if (!rows.includes(r)) skip.add(r.id)
    if (!rows.length) continue
    let vecs
    const began = performance.now()
    try {
      await fence()
      vecs = await rag.embed(texts, "passage", PASSAGES_MS, fence)
      size.kept(performance.now() - began, PASSAGES_MS)
      // A fact erased while it was being embedded is skipped, not a failed batch (Claude review on #73, round 8), as in
      // embedChunks; kept inside Core's stable commit, under the views it was screened under (130a 5)
      await fence(() => store.db.transaction(() => rows.forEach((row, i) => store.fact(row.id) && store.setVector(row.id, EMBEDDER, vecs[i])))())
    } catch (error) {
      if (!size.late(error)) break
      continue
    }
    done += rows.length
  }
  return done
}
