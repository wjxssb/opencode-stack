// Finding what is known. Words (BM25 over segmented text) and meaning (Qwen3 embeddings) each give their best 40; reciprocal rank
// fusion joins them; the cross-encoder (Qwen3 reranker) orders the best 20 by how well each answers the query. A fact reaches the
// model unasked only above a calibrated threshold (precision over volume: an empty recall is better than a vague one); asked
// through the tool, the best ones come with their scores, dates, status and evidence.

import { match, words } from "./segment.mjs"
import { cosine, EMBEDDER } from "./rag.mjs"
import { entityToken, namesProject } from "./store.mjs"
import { episodeShown } from "./view.mjs"
import { specialAllowed, expired } from "./store.mjs"
import { HOST, hostHere } from "./scope.mjs"

const RRF_K = 60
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

export function createRecall({ store, rag, allowSpecial = () => [], judge = null, host = HOST }) {
  let cache = null // {stamp, rows}
  const vectors = () => {
    // Every insert, update and delete of a vector moves vectors_rev (triggers in store.mjs): a count and a highest rowid could
    // stay the same across an erase and a new embedding (Codex on #73).
    const stamp = store.db.query("SELECT (SELECT value FROM meta WHERE key = 'vectors_rev') AS rev, COUNT(*) AS n FROM vectors").get()
    const key = `${stamp.rev ?? 0}:${stamp.n}`
    if (!cache || cache.key !== key) cache = { key, rows: store.allVectors(EMBEDDER) }
    return cache.rows
  }

  /** A conversation's summary as a search result: what it was about, when (it answers "why did we", "when did we"). */
  function episodeFact(sessionID) {
    const e = store.episode(sessionID)
    if (!e?.digest || !episodeShown(e, allowSpecial())) return null
    const text = `${e.title ? e.title + "：" : ""}${e.digest}${e.chain ? ` — ${e.chain}` : ""}${e.topics?.length ? `（${e.topics.join("、")}）` : ""}`
    return { id: `ep:${sessionID}`, kind: "episode", section: "work", text, status: "active", recorded_at: e.ended_at ?? e.updated_at, valid_from: e.ended_at ?? e.updated_at, memory_type: "episodic", scope: "global", sensitivity: "normal", entities: [], confirmed: false, evidence: [] }
  }

  async function embedQuery(query, ms) {
    if (!rag) return null
    try {
      const [vec] = await rag.embed([query], "query", ms)
      return vec
    } catch {
      return null
    }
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
    const named = store.entitiesIn(query)
    const ids = named.map((e) => e.id)
    const widened = ids.length ? `${match(query)}${match(query) ? " OR " : ""}${ids.map((id) => `"${entityToken(id)}"`).join(" OR ")}` : match(query)
    const history = options.history ?? HISTORY.test(query)
    const statuses = options.statuses ?? (history ? ["active", "superseded", "disputed"] : ["active", "disputed"])
    const allowed = new Set(allowSpecial())
    const at = Date.now()
    // Whether a fact may come back at all, decided before any limit: matches of another section, kind, status or time
    // would otherwise fill the top 40 and leave nothing (Codex on #73).
    const facts = new Map()
    const factOf = (id) => {
      if (!facts.has(id)) facts.set(id, id.startsWith("ep:") ? episodeFact(id.slice(3)) : store.fact(id))
      return facts.get(id)
    }
    const eligible = (id) => {
      const fact = factOf(id)
      return (
        !!fact &&
        statuses.includes(fact.status) &&
        (options.episodes !== false || fact.kind !== "episode") &&
        (!options.kinds?.length || options.kinds.includes(fact.kind)) &&
        (!options.sections?.length || options.sections.includes(fact.section)) &&
        // Its section and everything it carries (condition, detail, quotes) under the sections open now (Codex on #73).
        store.shown(fact, [...allowed]) &&
        (history || !expired(fact, at)) &&
        // By when it holds from, the date every reader shows (Claude review on #73, round 2: the dates filtered on when it was
        // written down, so "since November" missed what the user said in November and read in December, and the reverse).
        (!options.since || (fact.valid_from ?? fact.recorded_at ?? 0) >= options.since) &&
        (!options.until || (fact.valid_from ?? fact.recorded_at ?? 0) < options.until)
      )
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
    const hops = options.hops === false ? [] : firstEligible(store.hop(ids, Date.now(), 120), 30)
    const episodes = options.episodes === false ? [] : store.searchEpisodes(match(query), 8).filter((row) => eligible(`ep:${row.session_id}`))
    const qvec = await embedQuery(query, Math.max(200, Math.min(2000, left())))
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
    const entityFacts = new Set(ids.length ? store.db.query(`SELECT fact_id FROM fact_entities WHERE entity_id IN (${ids.map(() => "?").join(",")})`).all(...ids).map((r) => r.fact_id) : [])
    const cosines = new Map(dense.map((row) => [row.id, row.score]))
    let rows = [...fused.entries()]
      .filter(([id]) => eligible(id))
      .sort((a, b) => b[1] - a[1])
      .slice(0, 30)
      .map(([id, rrf]) => ({ fact: factOf(id), rrf, cosine: cosines.get(id) ?? null }))
    let reranked = false
    // Why there is no rerank, when there is none (2026-12-05: every miss was logged "no_reranker" while the reranker answered in
    // 150 ms; the query's embedding had taken the whole deadline): "embed_late" (no query vector in time, the time then too
    // short), "no_time", or the reranker's own code.
    let unranked = null
    if (rag && options.rerank !== false && rows.length && left() > 120) {
      const head = rows.slice(0, 20)
      try {
        const scores = await rag.rerank(query, head.map(({ fact }) => (fact.condition ? `${fact.text}（${fact.condition}）` : fact.text)), Math.max(150, Math.floor(left())))
        head.forEach((row, i) => (row.rerank = scores[i]))
        rows = head
        reranked = true
      } catch (error) {
        unranked = `rerank_${String(error?.code ?? "error").toLowerCase()}`.slice(0, 40)
      }
    } else if (rag && options.rerank !== false && rows.length) unranked = qvec ? "no_time" : "embed_late"
    const max = Math.max(...rows.map((r) => r.rrf), 1e-9)
    for (const row of rows) {
      const relevance = reranked ? sigmoid(row.rerank) : (row.rrf / max) * 0.5
      const age = Math.max(0, (at - (row.fact.valid_from ?? row.fact.recorded_at)) / DAY)
      const decay = Math.exp(-lambda(row.fact) * age)
      const entity = entityFacts.has(row.fact.id) ? 1 : 0
      row.score =
        relevance * decay * scopeAffinity(row.fact, options.scopes) * (1 + 0.1 * entity) * utility(row.fact) * (row.fact.confirmed ? 1.05 : 1) * (row.fact.status === "disputed" ? 0.8 : 1)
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
    return { results: out, reranked, unranked, history, lexical: lexical.length, dense: dense.length, hops: hops.length, episodes: episodes.length, entities: named, ms: Math.round(performance.now() - started) }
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
  async function auto(query, { deadlineMs = 800, exclude = new Set(), session, context = {} } = {}) {
    const text = String(query ?? "").trim()
    if (!text || text.length < MIN_CHARS || SKIP.test(text)) return { facts: [], reason: "skipped" }
    // What the conversation in front of the agent already covers needs nothing from memory: no entity of the memory's is named,
    // and every word that carries meaning is in the previous message or the panel tab.
    if (!store.entitiesIn(text).length && (context.previous || context.tab)) {
      const live = new Set(words(`${context.previous ?? ""} ${context.tab ?? ""}`))
      const own = words(text).filter((w) => w.length >= 2 && !FILLER.has(w))
      if (own.length && own.every((w) => live.has(w))) return { facts: [], reason: "covered_by_context" }
    }
    const setting = [context.project, context.tab, context.previous ? String(context.previous).slice(0, 160) : null].filter(Boolean).join(" · ")
    const asked = setting ? `${setting}\n${text.slice(0, 1800)}` : text.slice(0, 2000)
    const found = await search(asked, { deadlineMs, limit: 12, scopes: context.scopes, episodes: false })
    if (!found.reranked) return { facts: [], reason: found.unranked ?? "no_reranker", ms: found.ms }
    // A fact of one project is never put into another project's conversation (nor into one about no project, unless the
    // project is named in it).
    const here = (context.scopes ?? []).filter((s) => s.startsWith("repo:"))
    // Named as a word of its own, not as part of another (Claude review on #73, round 2: "api" in "更 rapid 一点").
    const named = (scope) => scope.startsWith("repo:") && namesProject(asked, scope.slice(5))
    const live = found.results.filter(
      (row) =>
        row.fact.status === "active" &&
        !row.fact.valid_to &&
        (!row.fact.scope?.startsWith("repo:") || here.includes(row.fact.scope) || named(row.fact.scope)) &&
        // Nor a fact about another machine, unless the message names it.
        hostHere(store, row.fact, asked, host),
    )
    const fresh = live.filter((row) => !(session && store.evidenceSessions(row.fact.id).every((s) => s === session)))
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
        verdict = await judge({ query: text, context, candidates: shortlist })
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
    const named = store.entitiesIn(query)
    const where = { since: options.since ?? null, until: options.until ?? null, excludeSession: options.excludeSession ?? null }
    const open = allowSpecial()
    // A turn a retracted fact came from is not returned (Claude review on #73, round 2).
    const eligible = (chunk) =>
      chunk && specialAllowed(chunk.text, open) && !store.turnHidden(chunk.session_id, chunk.seq, chunk.id) && (!where.since || chunk.at >= where.since) && (!where.until || chunk.at < where.until) && (!where.excludeSession || chunk.session_id !== where.excludeSession)
    // What may be returned (closed sections included) is decided before the shortlists, as for facts (Codex on #73).
    const lexical = store
      .lexicalChunks(match(`${query} ${store.namesOf(named.map((e) => e.id)).join(" ")}`), 400, where)
      .filter((row) => eligible(store.chunk(row.id)))
      .slice(0, 40)
    const qvec = options.qvec ?? (await embedQuery(query, Math.max(200, Math.min(2000, left()))))
    let dense = []
    if (qvec) {
      const m = chunkMatrix()
      if (m.dim === qvec.length) {
        const scores = new Float32Array(m.ids.length)
        for (let j = 0; j < m.ids.length; j++) {
          let dot = 0
          const base = j * m.dim
          for (let i = 0; i < m.dim; i++) dot += qvec[i] * m.data[base + i]
          scores[j] = dot * m.scales[j]
        }
        const order = [...scores.keys()].sort((a, b) => scores[b] - scores[a])
        for (const j of order) {
          if (dense.length >= 40) break
          if (eligible(store.chunk(m.ids[j]))) dense.push({ id: m.ids[j], score: scores[j] })
        }
      }
    }
    const fused = new Map()
    lexical.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    dense.forEach((row, rank) => fused.set(row.id, (fused.get(row.id) ?? 0) + 1 / (RRF_K + rank + 1)))
    let rows = [...fused.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 24)
      .map(([id, rrf]) => ({ chunk: store.chunk(id), rrf }))
      .filter(({ chunk }) => eligible(chunk))
    let reranked = false
    if (rag && options.rerank !== false && rows.length && left() > 120) {
      const head = rows.slice(0, 16)
      try {
        const scores = await rag.rerank(query, head.map(({ chunk }) => chunk.text.slice(0, 1500)), Math.max(150, Math.floor(left())))
        head.forEach((row, i) => (row.relevance = sigmoid(scores[i])))
        rows = head
        reranked = true
      } catch {}
    }
    const max = Math.max(...rows.map((r) => r.rrf), 1e-9)
    for (const row of rows) if (row.relevance === undefined) row.relevance = (row.rrf / max) * 0.5
    rows.sort((a, b) => b.relevance - a.relevance)
    return { results: rows.slice(0, options.limit ?? 5), reranked, ms: Math.round(performance.now() - started) }
  }

  return { search, auto, delivered, vectors, passages }
}

/** Fills in vectors for passages of the cold layer that have none. */
export async function embedChunks(store, rag, { batch = 64, max = 50_000 } = {}) {
  if (!rag) return 0
  let done = 0
  while (done < max) {
    const rows = store.unembeddedChunks(EMBEDDER, batch)
    if (!rows.length) break
    let vecs
    try {
      vecs = await rag.embed(rows.map((r) => r.text), "passage", 20_000)
    } catch {
      break
    }
    // A passage erased while it was being embedded (an erase takes the assistant's restatement too, Claude review on #73,
    // round 3) is skipped, not a failed batch.
    store.db.transaction(() => rows.forEach((row, i) => store.chunk(row.id) && store.setChunkVector(row.id, EMBEDDER, vecs[i])))()
    done += rows.length
  }
  return done
}

/** Fills in vectors for facts that have none (in the background, while the daemon answers). */
export async function embedMissing(store, rag, { batch = 64, max = 2048 } = {}) {
  if (!rag) return 0
  let done = 0
  while (done < max) {
    const rows = store.unembedded(EMBEDDER, batch)
    if (!rows.length) break
    let vecs
    try {
      vecs = await rag.embed(rows.map((r) => (r.condition ? `${r.text}（${r.condition}）` : r.text)), "passage", 15_000)
    } catch {
      break
    }
    // A fact erased while it was being embedded is skipped, not a failed batch (Claude review on #73, round 8), as in embedChunks.
    const there = store.db.query("SELECT 1 FROM facts WHERE id = ?")
    store.db.transaction(() => rows.forEach((row, i) => there.get(row.id) && store.setVector(row.id, EMBEDDER, vecs[i])))()
    done += rows.length
  }
  return done
}
