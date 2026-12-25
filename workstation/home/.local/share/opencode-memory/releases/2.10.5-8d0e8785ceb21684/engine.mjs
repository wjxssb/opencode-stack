// One memory, used by the server plugin and the command line alike: it reads new conversations once they have been quiet for a
// while, keeps the profile current, and answers searches.

import { createHash } from "node:crypto"
import os from "node:os"
import path from "node:path"
import { existsSync, readFileSync } from "node:fs"
import { open, LEASE_MS, LEASE_RENEW_MS } from "./store.mjs"
import { createRag, readToken } from "./rag.mjs"
import { pinPending } from "./pin-registry.mjs"
import { refresh as refreshRelations } from "./relations.mjs"
import { createRecall, embedMissing, embedChunks, joinSources } from "./recall.mjs"
import { openSessions, changedSessions, session as sessionMeta, turns as readTurns, lastActivity, gone, activity, hasHumanAfter, runningAssistant, changedAssistants, askedBefore, ofTurn } from "./sessions.mjs"
import { createAsk, judgePick, memoryPick, classifyModelError, errorLine } from "./llm.mjs"
import { day, factView } from "./view.mjs"
import { createJudge } from "./judge.mjs"
import { extractSession, fencedOut, indexTurns, summarize } from "./extract.mjs"
import { underViews } from "./purge.mjs"
import { haveSession, reaches } from "./withdraw.mjs"
import { rederive, rederiveOld, screenTurns } from "./project.mjs"
import { block, writeCards, consolidate, habitLine, hourHabits } from "./profile.mjs"
import { createStanding } from "./standing.mjs"
import { settle } from "./feedback.mjs"
import { auditContradictions, proposeAliases, quiet } from "./sleep.mjs"
import { breather, fileBusy } from "./ready.mjs"
import { createRemoved, freely, sourceRemoved, under } from "./removed.mjs"
import { rewriteApart } from "./rewrite.mjs"
import { createRecovery } from "./model-recovery.mjs"
import { createRagWatch, statusOf, writeStatus, STATUS_FILE, PROBE_AFTER_MS } from "./status.mjs"
import { createRecentSummaryCache, isChatAgent } from "./companion.mjs"
import { DEFAULT_TZ } from "./temporal.mjs"
import { runConsolidation, runWeeklyReflection, explainReflection } from "./consolidation.mjs"

const H = os.homedir()
/** A failure that is the model provider's (its account, its load), never the session's. */
// Server errors and dropped connections too, in Core's words as well (round 13) (Claude review on #73, round 12: a provider's 15-minute run of 500s struck the first
// user turn of every part due, and three runs had it skipped for good).
export const UNAVAILABLE = /credit balance|insufficient[_ ]?(?:quota|credit|funds)|quota|rate[_ ]?limit|\b429\b|\b50[0234]\b|ServiceUnavailable|Internal Server Error|Bad Gateway|Gateway Timeout|overloaded|ECONNREFUSED|ECONNRESET|ENOTFOUND|socket hang up|fetch failed|response ended unexpectedly|Connection lost while reading|server had an error|gateway_stopping|gaming_mode_active|model_temporarily_unavailable/i
const PAUSE_MS = 30 * 60_000
/** The judge's own bound (nobody waits for it). */
export const JUDGE_MS = 20_000
/** A model too slow to answer one user turn in time is slow for every session: reading waits this long (Claude review on #73, round 9). */
const SLOW_MS = 10 * 60_000
/** A session failed by timeouts gets one more try after this long, or as soon as another session was read (round 9). */
const RETRY_SLOW_MS = 24 * 3600_000
/**
 * A failure of the moment, never the session's (Claude review on #73, round 8: three of them marked a session failed for good):
 * the model's answer late (MODEL_TIMEOUT, AbortError), no Location of the plugin open (Core restarting, a go-live), a write
 * that lost a race with an erase (a foreign key). Retried with bounded backoff without counting an attempt.
 */
/** Timeouts in a row after which a session waits as failed: until the user writes there again, another session is read, or a day. */
const MAX_TIMEOUTS = 6
export const temporary = (error) => {
  const kind = classifyModelError(error).kind
  if (kind === "model_timeout" || kind === "sqlite_fk" || kind === "no_location") return true
  const msg = String(error?.message ?? error ?? "")
  return (
    error?.code === "MODEL_TIMEOUT" ||
    /no answer within \d+ ms|no Location of the plugin is open|operation was aborted|AbortError/i.test(msg) ||
    String(error?.code ?? "") === "SQLITE_CONSTRAINT_FOREIGNKEY" ||
    /FOREIGN KEY constraint failed/.test(msg)
  )
}
/** The session's own problem (an unreadable answer, a write that fails): split, counted, and its turn skipped in the end. */
export const ownFault = (error) => {
  const info = classifyModelError(error)
  if (info.quotaStop || info.globalPause || info.permanent || info.temporary || info.schemaIncompatible) return false
  return !fencedOut(error) && !temporary(error) && !UNAVAILABLE.test(String(error?.message ?? error)) && error?.code !== "NO_MEMORY_PIN" && error?.code !== "LEASE_LOST"
}

/** Bounded exponential backoff with jitter (±25%). */
export function backoffDelayMs(attempt, { baseMs = 60_000, maxMs = 15 * 60_000, rng = Math.random } = {}) {
  const n = Math.max(0, Number(attempt) || 0)
  const exp = Math.min(maxMs, baseMs * 2 ** Math.min(10, n))
  const factor = 0.75 + 0.5 * Math.min(1, Math.max(0, rng()))
  return Math.max(1, Math.round(exp * factor))
}

export const DEFAULTS = {
  dataDir: path.join(H, ".local/share/opencode-memory"),
  opencodeDB: path.join(H, ".local/share/opencode/opencode.db"),
  ragSocket: path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 1000}`, "opencode-rag/rag.sock"),
  ragSettings: path.join(H, ".local/share/engmem-local/lane-releases/models-v100-dense-531270121129/settings.json"),
  idleMinutes: 15,
  maxAttempts: 3,
}

/** How long a reader may hold a session before another may take it over (a whole session at the local model: minutes). */
const CLAIM_MS = 60 * 60_000

export function createMemory(options = {}) {
  let store = null
  try {
    return build(options, (opened) => (store = opened))
  } catch (error) {
    try {
      store?.close()
    } catch {}
    throw error
  }
}

function build(options, opened) {
  const o = { ...DEFAULTS, ...options }
  // An explicit dbPath is the database; its folder holds the rest (profile cards, status) unless dataDir is given too.
  // Without this, a caller passing only dbPath opened the user's live memory.db (M3 handover: a test wrote reflections there).
  if (options.dbPath && !options.dataDir) o.dataDir = path.dirname(options.dbPath)
  // `openBusyMs`: how long the opening waits for another program that has the file (store.mjs open)
  const store = open(o.dbPath ?? path.join(o.dataDir, "memory.db"), { ...(o.openBusyMs == null ? {} : { busyMs: o.openBusyMs }), ...(o.patientMs == null ? {} : { patientMs: o.patientMs }) })
  opened(store)
  if (o.coldBlocks) store.coldBlocks = o.coldBlocks
  if (o.rewriteBytes) store.rewriteBytes = o.rewriteBytes
  // The wire protocol serializes calls. A CPU query must never queue behind a GPU
  // rerank, a batch of passages, or a diagnostic request.
  // Each made when the daemon's socket (and its token) is there, looked for again at most once a minute: a daemon started
  // after the memory is used from then on (Codex on #73: both stayed null for the server's life). Until then a call fails at
  // once, with no connect attempt, and every caller degrades as when the daemon is down.
  const lazyRag = (name, role = "query") => {
    let client = null
    let looked = 0
    const get = () => {
      if (client) return client
      const at = Date.now()
      if (looked && at - looked < (o.ragRecheckMs ?? 60_000)) return null
      looked = at
      if (!existsSync(o.ragSocket)) return null
      try {
        client = createRag({ socket: o.ragSocket, token: o.ragToken ?? readToken(o.ragSettings, o.ragTokenFile), ...(name ? { name } : {}) })
      } catch {
        client = null
      }
      return client
    }
    const absent = () => Promise.reject(Object.assign(new Error("rag socket absent"), { code: "UNREACHABLE" }))
    return {
      embed: (...args) => ragWatch.watch("embed", get()?.embed(...args) ?? absent(), { query: args[1] === "query", background: role === "background", probe: role === "probe" }),
      rerank: (...args) => ragWatch.watch("rerank", get()?.rerank(...args) ?? absent()),
      close: () => client?.close(),
    }
  }
  // The Memory chip follows interactive queries and recovery probes only.
  const ragWatch = createRagWatch()
  const queries = lazyRag()
  const ranking = lazyRag("opencode-memory-rerank")
  const rag = o.rag === false ? null : {
    embed: queries.embed, rerank: ranking.rerank,
    close() { queries.close(); ranking.close() },
  }
  const ragBackground = o.rag === false ? null : lazyRag("opencode-memory-background", "background")
  const probe = o.rag === false ? null : lazyRag("opencode-memory-probe", "probe")
  const allowSpecial = () => {
    try {
      return JSON.parse(store.get("allow_special") ?? "[]")
    } catch {
      return []
    }
  }
  const ask = o.chat ? createAsk({ chat: o.chat, store, pick: o.pick, ...(o.askTimeoutMs ? { timeoutMs: o.askTimeoutMs } : {}) }) : null
  // The judge of what goes in unasked: a fast model without thinking (Haiku answers in about half a second).
  // It follows the user's Memory pick (without thinking): with no pick, no model reads anything and nothing is put in unasked.
  // No request waits for it (server.mjs): its bound is its own, long enough for a local model that is busy with the user's
  // own request, short enough to reach a later step of the same turn.
  const judgeMs = o.judgeTimeoutMs ?? JUDGE_MS
  const judge = o.chat && o.judge !== false ? createJudge(createAsk({ chat: o.chat, store, pick: o.judgeModel ?? (() => judgePick()), timeoutMs: judgeMs + 1500 }), { timeoutMs: judgeMs }) : null
  // what recall's reranker is sent passes the same boundary as what is embedded (embedGate; 129a 1)
  const recall = createRecall({ store, rag, allowSpecial, judge, engineeringPrivateAccess: o.engineeringPrivateAccess === true, boundary: () => embedGate })
  const recentSummary = createRecentSummaryCache(store)
  let sessions = null
  const db = () => (sessions ??= openSessions(o.opencodeDB))
  /** Where Core's database stands in what was removed from it (removed.mjs). */
  const removed = createRemoved(o.opencodeDB)
  /** `fn`, which reads sessions now and writes what comes of it later: nothing is written once something was removed since. */
  const sourced = (fn) => under(removed, removed(), fn)
  store.sessionFolder = (id) => db().query("SELECT directory FROM session_v2 WHERE id = ?").get(id)?.directory ?? null
  // The user turn being answered now in a session: its newest user message (a forget records it, store.forget's `during`).
  store.userTurnNow = (id) => db().query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user'").get(id)?.seq ?? null

  /** Facts like this one, for reconciling: candidates and disputed ones too, so a pattern seen again gathers its evidence. */
  // `near` (extraction's): the sources the query is made of, and where those of what is found are added (131a 5, 7)
  const neighbours = async (fact, near = null) => {
    // Facts only: a conversation's digest (ep:<session>) is no row that evidence could be added to (Codex on #73).
    const found = await recall.search(fact.text, { statuses: ["active", "candidate", "disputed"], limit: 6, deadlineMs: 4000, rerank: false, episodes: false, sources: near?.sources ?? undefined })
    if (near) near.sources = joinSources(near.sources, found.sources ?? null)
    return found.results.filter((row) => row.fact.kind !== "episode" && !String(row.fact.id).startsWith("ep:")).map((row) => ({ id: row.fact.id, text: row.fact.text, recorded_at: row.fact.recorded_at, scope: row.fact.scope, condition: row.fact.condition ?? null, cosine: row.cosine }))
  }

  // the facts a reconciling prompt carries, screened as one snapshot, their sources joined with the part's (132a 1)
  const vouch = async (ids, near = null) => {
    const got = await recall.vouch(ids, { sources: near?.sources ?? null })
    if (near) near.sources = got.sources ?? near.sources
    return got.facts
  }

  const profileCache = new Map()
  /** The block for requests (per agent & project), rebuilt when memory changes: stable otherwise, so prompt stays cached. */
  function profile(project = null, { agent = null, at = Date.now(), tz = DEFAULT_TZ(), stableOnly = false } = {}) {
    const stamp = store.db.query("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM facts").get()
    const episodes = store.db.query("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM episodes").get()
    const aStamp = store.has("affect") ? store.db.query("SELECT MAX(updated_at) AS u FROM affect").get()?.u ?? 0 : 0
    const tStamp = store.has("threads") ? store.db.query("SELECT MAX(updated_at) AS u FROM threads").get()?.u ?? 0 : 0
    const open = JSON.stringify(allowSpecial())
    if (store.get("cards_allow_special") !== open) refreshCards()
    const mode = isChatAgent(agent) && o.companionRetrieval !== false ? "chat" : "default"
    const key = `${store.revision()}:${mode}:${stamp.n}:${stamp.u}:${episodes.n}:${episodes.u}:${aStamp}:${tStamp}:${day(at)}:${store.get("habits_line") ?? ""}:${open}`
    const cacheKey = `${mode}:${stableOnly}:${project ?? ""}`
    const held = profileCache.get(cacheKey)
    if (held?.key === key && at < held.until) return held
    const until =
      store.db
        .query(
          `SELECT MIN(t) AS t FROM (
             SELECT COALESCE(valid_from, recorded_at) + ttl_days * 86400000 AS t FROM facts WHERE status = 'active' AND ttl_days IS NOT NULL
             UNION ALL SELECT COALESCE(valid_from, recorded_at) + ${3 * 86_400_000} FROM facts WHERE status = 'active' AND kind = 'emotion')
           WHERE t > ?`,
        )
        .get(at)?.t ?? Infinity
    const summaryText = mode === "chat" && !stableOnly ? recentSummary({ allowSpecial: allowSpecial(), agent, at, tz, project }).text : ""
    const value = { key, taken: store.takenOut(), until, ...block(store, { allowSpecial: allowSpecial(), habits: store.get("habits_line"), project, at, agent: mode === "chat" ? "chat" : null, recentSummary: summaryText, stableOnly }) }
    profileCache.set(cacheKey, value)
    if (profileCache.size > 50) profileCache.delete(profileCache.keys().next().value)
    return value
  }

  /** For how long a block of `profile`'s may stay in a conversation's prompt (standing.mjs). */
  const stands = createStanding(store, { open: allowSpecial, removed })

  /**
   * The cards are a copy of Memory's words outside its file, so they are read from it and put in their place as one piece, with the
   * lock of the file held: a deletion by any program is either in them already or comes after, and whoever made it writes them
   * again (12-14 review 24: words read before a deletion were put back beside it after). A flow of work that may write nothing
   * any more (removed.mjs `under`) writes no card either: it is asked once the lock is held.
   */
  function refreshCards() {
    return store.immediateTx(() => {
      const open = allowSpecial()
      store.set("cards_allow_special", JSON.stringify(open))
      return writeCards(store, path.join(o.dataDir, "profile"), { allowSpecial: open, habits: store.get("habits_line") })
    })
  }

  /** The cards written now, or as soon as the file is free: who changed Memory is not failed for them, the change is made. */
  let cardsLater = null
  function publishCards() {
    try {
      refreshCards()
    } catch (error) {
      if (!fileBusy(error) && !sourceRemoved(error)) throw error
      cardsLater ??= setTimeout(() => {
        cardsLater = null
        if (!closed) freely(publishCards)
      }, 1000)
      cardsLater.unref?.()
    }
  }

  /** A session deleted in OpenCode: what memory knew only from it goes, from the cards too (Claude review on #73, round 2). */
  function withdrawSession(sessionID) {
    const report = store.withdrawSession(sessionID)
    if (report.withdrawn || report.demoted) refreshCards()
    return report
  }

  /** The same for several at once: the file is scrubbed and the cards are written once. */
  function withdrawSessions(sessionIDs) {
    let withdrawn = 0
    for (const sessionID of sessionIDs) {
      const r = store.withdrawSession(sessionID, "deletion", { scrub: false })
      withdrawn += r.withdrawn + (r.demoted ?? 0)
    }
    if (sessionIDs.length) store.scrub()
    if (withdrawn) refreshCards()
    return withdrawn
  }

  /** The same, letting others in between: many may have been deleted while Memory was off. Ends when the file is clear of them. */
  async function withdrawSessionsInSteps(sessionIDs) {
    const breathe = breather()
    for (const sessionID of sessionIDs) {
      store.withdrawSession(sessionID, "deletion", { scrub: false })
      await breathe()
    }
    // whatever was taken out: a program that stopped between a deletion and its cards left the words in them
    refreshCards()
    await clearFile()
  }

  /**
   * The one place that clears the file of deleted words: what is left to clear is noted in the file itself (store.mjs open: by
   * every deletion, whoever makes it; a stop leaves the note), and each deletion changes the note, so one that comes while the
   * index is merged has it merged again. Throws when another program keeps it from it: they are not out yet, whoever asked tries
   * again. Nothing here holds the process long: the index is merged in steps, and a file too large to be written anew in a
   * moment is written anew on another thread (rewrite.mjs), never on this one; `hold` is told before, so that everyone is kept out
   * of Memory until it is done (ready.mjs shut), and no write of this thread waits for it. `once`: also when nothing is noted (the
   * night's upkeep).
   */
  const OTHERS_REWRITE_MS = 50
  let clearing = null
  const pass = () => (clearing ??= clearOnce().finally(() => (clearing = null)))
  async function clearFile({ once = false } = {}) {
    // between two passes, and while another program is at it, timers and requests have their turn: a small file's pass never waits
    const turn = (ms) => new Promise((done) => setTimeout(done, ms))
    if (once && !store.left() && !store.rewriteDue) await pass()
    while (!closed && (store.left() || store.rewriteDue || store.beingRewritten)) {
      if (store.left() || store.rewriteDue) await pass().then(() => turn(0))
      else await turn(OTHERS_REWRITE_MS)
    }
  }
  async function clearOnce() {
    const note = store.left()
    await store.mergeCold(breather())
    const state = store.tidy({ merged: true })
    if (state.done) {
      if (store.large()) await rewriteElsewhere(state)
      else store.rewriteHere(state)
    }
    if (!store.settle(state)) throw new Error("the deleted words are out of the tables, but not yet out of the file: another program was at it")
    if (note) store.cleared(note)
  }
  async function rewriteElsewhere(state) {
    // nobody is let in here until all of it is done and whoever keeps the gate has caught up (server.mjs): what a request of this
    // program would write fails meanwhile. Other programs go on reading: what is gone is out of the tables before this begins,
    // and what is deleted meanwhile moves Core's word, which each of them looks at before it hands anything over (removed.mjs).
    o.hold?.()
    // and said in the file, for every other program that reads it (store.mjs standing)
    try {
      store.beginRewrite(state)
    } catch {
      state.done = false
      return
    }
    // the file is the worker's until it ends: a write of this thread would only wait for it, holding the process, so none waits
    // at all (it fails at once, and whoever made it tries again after: `idle`)
    const was = store.patience(0)
    const run = (o.rewriteApart ?? rewriteApart)(store.db.filename, { journalMs: Math.min(was, 500), word: state.due })
    away = run
    try {
      const got = await run
      away = null
      if (!closed && got?.ok) state.anew = true
      else {
        state.done = false
        if (got?.none && !closed && !noWorker) console.error("memory: its file could not be written anew on another thread; it gives nothing until that works:", (noWorker = String(got.error)))
      }
    } finally {
      away = null
      if (!closed) {
        store.patience(was)
        store.endRewrite(state)
      }
    }
  }
  let noWorker = null
  /** Ends when the file is not being written anew elsewhere: before that, nothing can be written to it. */
  let away = null
  const idle = async () => {
    while (away) await away.then(() => {}, () => {})
  }
  // an erase whose index is too large to merge while everyone waits, or whose file is too large to write anew while they do, or
  // that another program kept from clearing: right after it
  let waiting = null
  const clearSoon = (ms) => {
    waiting ??= setTimeout(() => {
      waiting = null
      if (!closed) clearFile().catch(() => closed || clearSoon(15_000))
    }, ms)
    waiting.unref?.()
  }
  // not part of the work that asked for it (removed.mjs `under`): it only takes out
  store.later = () => freely(() => clearSoon(0))

  /**
   * The seq reading stops before: the session's assistant step still running (a long stream or tool wait looks quiet), unless
   * it has not moved for ABANDONED_MS, or null. Core writes its finished answer into the same row, at the same seq, so a cursor
   * moved past it would never see the answer (Codex on #73).
   */
  const ABANDONED_MS = o.abandonedMs ?? 6 * 3600_000
  const running = (sessionID) => {
    const row = runningAssistant(db(), sessionID)
    return row && Date.now() - (row.updated ?? row.at ?? 0) < ABANDONED_MS ? row.seq : null
  }
  // Bind the upper limit and the open step to one SQLite snapshot. Do not hold it across a model call.
  const boundary = (id) => db().transaction(() => {
    const last = lastActivity(db(), id)
    const stop = running(id)
    return { last, stop, beforeSeq: Math.min((last.seq ?? -1) + 1, stop ?? Infinity) }
  })()

  /**
   * New turns into the cold layer. A reply that went on after it was read is one reply: it is written again whole, as a read from
   * the start would have it (project.mjs), not as a second piece under a position of its own.
   */
  // Every write of the cold layer is from turns as Core would hand them to a model now (screened), never from the record as it
  // is (77a 2: the scheduler kept a reply that said again what the user had erased elsewhere, Core already withholding it). The
  // screening waits; the write that follows does not: `toKeep` and `toRederive` return it, to be made under the caller's fence.
  // The write is refused (WITHDRAWN) if withdrawals moved after the screen was asked for (78a 4).
  // Each write goes through store.coldWrite under Core's stamp of the conversation taken before its screen (82a 4, 84a 2).
  /**
   * The one admission of every reader and writer of a conversation's words (readSession, rebuildEpisodes, toKeep, toRederive,
   * rederiveOld): where withdrawals stand, or null while one that bears on its words has not reached Core (store.waitsIn, over
   * the reach a request of it is held by). Taken before anything of it is read, and asked again before each screen goes on, each
   * model or embedding call and each write: any change, a new withdrawal or a source that brings a waiting one into its reach,
   * ends the work (123a 3, 124a 2, 125a 1, 2).
   */
  const admission = (sessionID) => {
    const at = withdrawalsNow()
    return store.waitsIn(sessionID) ? null : at
  }
  // what goes to the embedding model passes the same admission, as Core would hand it to a model now (recall.mjs bounded; 127a 1)
  const embedGate = {
    admits: (sessionID) => admission(sessionID),
    view: o.stamp ? (sessionID) => viewNow(sessionID) : null,
    screen: o.screen ? (sessionID, texts, only, of) => o.screen(sessionID, texts, undefined, of) : null,
    stable: o.stable ?? null,
  }
  const admit = (sessionID, at) => {
    if (at === null || admission(sessionID) !== at) throw withdrawnSince()
  }
  async function toKeep(sessionID, turns, admitted = undefined) {
    const at = admitted ?? admission(sessionID)
    admit(sessionID, at)
    const pre = await stampOf(sessionID)
    const shown = await screened(sessionID, turns)
    const again = turns[0]?.role === "assistant" ? await toRederive(sessionID, askedBefore(db(), sessionID, turns[0].seq) ?? 0, at) : null
    return () => {
      admit(sessionID, at)
      store.coldWrite(sessionID, pre, () => {
        indexTurns(store, sessionID, shown)
        again?.()
      })
    }
  }
  async function toRederive(sessionID, from, at = admission(sessionID), stamp = undefined) {
    admit(sessionID, at)
    const pre = stamp ?? (await stampOf(sessionID))
    const shown = await screened(sessionID, readTurns(db(), sessionID, from - 1, { assistantChars: Infinity, maxActions: Infinity }))
    // each kept passage, as Core's erasures leave it: one a reply held back keeps is dropped if they change it (83a 4)
    const rows = store.passageTexts(sessionID)
    const out = o.screen && rows.length ? await o.screen(sessionID, rows.map((r) => r.text), "erase", rows.map(ofTurn)) : null
    const checked = out ? new Map(rows.map((r, i) => [r.id, out[i] === r.text])) : null
    return () => {
      admit(sessionID, at)
      return store.coldWrite(sessionID, pre, () => rederive(store, db(), sessionID, { from, shown, checked }), { full: from <= 0 ? (out) => !out?.held : false })
    }
  }

  /**
   * What Core withholds of a conversation's erasures now, as a stamp (Core's own digest of its screen: forks, subagents, recall
   * results, sources, what it was told; 84a 2). An older Core without one: Memory's digest of the withdrawal rows of its forks and
   * the conversations it is a subagent of (withheldOf).
   */
  async function stampOf(sessionID) {
    // the count of writes first: one that goes in while Core is asked makes this write's stamp "?" (85a 1)
    const gen = store.withheldGen(sessionID), at = withdrawalsNow()
    const s = o.stamp ? await o.stamp(sessionID, "erase") : undefined
    // `at`: where withdrawals stood before Core was asked; the write is refused if they moved before it commits (88a 5)
    return { stamp: typeof s === "string" ? s : withheldOf(sessionID), gen, at }
  }
  store.stampOf = stampOf
  store.withdrawalsNow = () => withdrawalsNow()
  // What Memory queues for Core (a forget, an assistant's restatement of erased words, what an older Memory did not tell): written
  // as Core records a withdrawal (its withdrawal.withdrawing: once no request admitted before is still being handed off, none
  // admitted until the write ends; 132a 2, 133a 2). Without it (no Core, an older one), as it is.
  if (o.withdrawing) store.requireOrdered = true
  // `commit` is tried first as it is: one that queues nothing (most writes of the cold layer) keeps no request back; one that
  // would queue is refused before anything of it is written (its transaction) and made again under Core's withdrawing. `always`:
  // a commit that queues by its nature, or is not one transaction (a forget's).
  const ordered = async (commit, { always = false } = {}) => {
    if (!o.withdrawing) return store.ordering(commit)
    if (!always)
      try {
        return commit()
      } catch (error) {
        if (error?.code !== "UNORDERED") throw error
      }
    return o.withdrawing(() => store.ordering(commit))
  }
  /**
   * Core's stamp of all it withholds of a conversation now (its whole view: every kind of withdrawal, and all the view follows:
   * forks, recall results, plugin sources, subagents, what it was told), asked again only when Core's database changed; null with
   * a Core that gives none. What was screened under one stamp is not sent to a model nor written under another (113a 1, 2).
   */
  const views = new Map()
  async function viewNow(sessionID) {
    if (!o.stamp) return null
    let version
    try {
      version = db().query("PRAGMA data_version").get()?.data_version
    } catch {}
    const was = views.get(sessionID)
    if (was && version !== undefined && was.version === version) return was.stamp
    const s = (await o.stamp(sessionID)) ?? ""
    views.delete(sessionID)
    views.set(sessionID, { version, stamp: s })
    if (views.size > 256) views.delete(views.keys().next().value)
    return s
  }
  store.viewNow = viewNow

  /**
   * Conversations whose passages were made under another stamp than Core gives them now are made again whole, from the words as
   * Core keeps them (only erasures out: a forget can be restored), for at most `budgetMs` (82a 4, 5). Every conversation with
   * passages or a stamp is asked, those marked "?" first, then on from where the last pass stopped, whether it has passages left
   * or not (84a 4); asked again once Core changed. {sessions, left}: `left`, those not known to stand under Core's stamp now.
   */
  let swept = null
  async function rewithhold({ budgetMs = 2000 } = {}) {
    const version = (() => {
      try {
        return db().query("PRAGMA data_version").get()?.data_version ?? null
      } catch {
        return null
      }
    })()
    const rows = store.stamped(store.get("rewithhold:after") ?? "")
    // skipped only if neither Core nor any write of passages moved since a pass that left nothing (88a 5: a write that went in
    // after that pass is looked at)
    const writes = store.withheldWrites()
    if (version !== null && swept && version === swept.version && writes === swept.writes && !rows.some((r) => r.stamp === "?")) return { sessions: 0, left: 0 }
    const until = performance.now() + budgetMs
    let sessions = 0, left = 0, asked = 0
    // Each conversation is checked, and checked again if a write went into it after it was (its count of writes moved) or it was
    // not listed yet when the pass began (87a 3: a first write under an old screen while the pass went on); a few rounds.
    const checked = new Map()
    let todo = rows
    for (let round = 0; todo.length && round < 5; round++) {
      left = 0
      for (const { id } of todo) {
        if (asked && performance.now() >= until) {
          left++
          continue
        }
        asked++
        const now = await stampOf(id)
        store.set("rewithhold:after", id)
        // the stamp as it stands now, not as listed: a write may have gone in while Core was asked (86a 3)
        if (store.withheldStamp(id) === now.stamp) {
          checked.set(id, now.gen)
          continue
        }
        try {
          if (!sessionMeta(db(), id)) store.coldWrite(id, now, () => {}, { full: true })
          else {
            ;(await toRederive(id, 0, undefined, now))()
            sessions++
          }
          checked.set(id, store.withheldGen(id))
          if (store.withheldStamp(id) !== now.stamp) left++ // a reply held back, or another write went in meanwhile
        } catch (error) {
          // a withdrawal came in while it was screened: not done (83a 5)
          if (error?.code !== "WITHDRAWN") throw error
          left++
        }
      }
      if (left) break
      todo = store.stamped().filter((r) => !checked.has(r.id) || checked.get(r.id) !== store.withheldGen(r.id))
      left = todo.length
    }
    // done only if nothing was marked to be made again meanwhile, by this pass or another writer (86a 3)
    left = Math.max(left, store.stamped().filter((r) => r.stamp === "?").length)
    if (!left) swept = { version, writes: store.withheldWrites() }
    return { sessions, left }
  }

  /**
   * Finished assistant messages already read that Core changed since they were put into the cold layer (a row read while it
   * was running, by a reader before this check): their turn is written again as it is now. User turns are read once.
   */
  async function rereadAnswers(sessionID, progress) {
    const marks = [progress?.indexed_at, progress?.extracted_at].filter((t) => t != null)
    if (!marks.length || (progress.seq ?? -1) < 0) return 0
    const since = Math.max(...marks)
    const seqs = changedAssistants(db(), sessionID, progress.seq, since)
    if (!seqs.length) return 0
    ;(await toRederive(sessionID, askedBefore(db(), sessionID, seqs[0]) ?? 0))()
    store.setProgress(sessionID, { indexed_at: Date.now() })
    return seqs.length
  }

  const now = o.now ?? Date.now
  const rng = o.rng ?? Math.random
  const currentPick = () => typeof o.pick === "function" ? o.pick() : o.pick === undefined ? memoryPick() : o.pick
  const clearPause = () => {
    store.unset("paused_until")
    store.unset("paused_reason")
    store.unset("paused_model")
    store.unset("global_backoff")
  }
  const resumeQuota = () => {
    if (store.get("paused_reason") === "quota_exhausted") clearPause()
    store.db.query("UPDATE progress SET status = 'pending', next_try_at = NULL, defer_reason = NULL WHERE defer_reason = 'quota_exhausted'").run()
  }

  /** Whether a model may read the user's conversations now: the user's Memory pick (or the one given), and no active pause/quota-stop. */
  const pinned = () => {
    const pick = currentPick()
    if (!pick) return false
    if (store.get("paused_reason") === "quota_exhausted") {
      if (store.get("paused_model") === pick) return false
      // User switched controls.json to a different model: clear paid-quota stop automatically and wake deferred sessions.
      resumeQuota()
    }
    return now() >= Number(store.get("paused_until") ?? 0)
  }

  /**
   * One session's new turns into memory. A session with memory off (meta off:<session>) is still read: the flag governs what
   * memory shows in that session (profile, recall, action recall), not what is read from it; forgetting is memory_forget's
   * and deleting the session's (Claude review on #73, round 2: behaviour kept, said here).
   */
  /** Turns as Core would hand them to a model now (o.screen), the same rule extraction reads by (extract.mjs). */
  function screened(sessionID, turns) {
    return screenTurns(o.screen, sessionID, turns)
  }

  /**
   * Where withdrawals stand now: Core's (session_withdrawal: rows and their marks) and Memory's own (tombstones, queued
   * withdrawals, erased turns and passages). A screen taken before it moved is stale: what is read or written from it is given up
   * (code WITHDRAWN) and done again (78a 1, 2, 4). Extraction never moves it itself.
   */
  // Core's part is a digest of every withdrawal row, all of its columns: a kind changed in place (a retract made an erase), a
  // span moved, a row gone, all move it (79a 2: counts and lengths stayed the same). Made again only when the database changed
  // since (PRAGMA data_version: another connection committed).
  // every row of Core's withdrawals, in one order whatever columns this Core has (an older one has no spans)
  const coreWithdrawals = () => db().query("SELECT * FROM session_withdrawal").all().map((r) => [JSON.stringify(r), r]).sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0)).map((x) => x[1])
  let seen = { version: null, digest: "-" }
  function withdrawalsNow() {
    let core = "-"
    try {
      const version = db().query("PRAGMA data_version").get()?.data_version
      if (version !== seen.version || version === undefined) {
        const rows = coreWithdrawals()
        seen = { version, digest: createHash("sha256").update(JSON.stringify(rows)).digest("hex") }
      }
      core = seen.digest
    } catch {}
    const s = store.db.query("SELECT (SELECT COALESCE(MAX(n), 0) FROM tombstones) AS t, (SELECT COALESCE(MAX(n), 0) FROM core_withdrawals) AS w, (SELECT COUNT(*) FROM erased_turns) AS e, (SELECT COUNT(*) FROM erased_passages) AS p").get()
    return `${core}/${s.t}:${s.w}:${s.e}:${s.p}`
  }
  /**
   * The digest of the withdrawals Core applies to a conversation, from the same places Core's screen takes them (core
   * session/screen.ts `own`, `family`, `told`): every conversation of its fork family, either way (a withdrawal in a sibling's
   * copy holds in this one too: 83a 2), what holds for the conversation it is a subagent of, in turn, and what it was told of
   * others (session-told/). Wider than Core's reach (fork boundaries are not counted): a change there only makes it again.
   * "" for none. Core's rows and lineage are read again only when its database changed.
   */
  let lineage = { version: null, rows: new Map(), forks: new Map(), parent: new Map() }
  function freshLineage() {
    const version = db().query("PRAGMA data_version").get()?.data_version
    if (version !== lineage.version || version === undefined) {
      const rows = new Map(), forks = new Map(), parent = new Map()
      // a Core without its own withdrawals still has its lineage (store.lineageOf)
      let none = false
      try {
        for (const r of coreWithdrawals()) rows.set(r.session_id, [...(rows.get(r.session_id) ?? []), r])
      } catch {
        none = true
      }
      const link = (a, b) => (forks.set(a, [...(forks.get(a) ?? []), b]), forks.set(b, [...(forks.get(b) ?? []), a]))
      try {
        for (const r of db().query("SELECT id, fork_session_id AS f FROM session_v2 WHERE fork_session_id IS NOT NULL").all()) link(r.id, r.f)
      } catch { /* a Core before forks */ }
      try {
        for (const r of db().query("SELECT id, parent_id AS p FROM session_v2 WHERE parent_id IS NOT NULL").all()) parent.set(r.id, r.p)
      } catch { /* no subagents */ }
      lineage = { version, rows, forks, parent, none }
    }
  }
  /** The conversations whose withdrawals Core applies to this one: it, the ones it is a subagent of, and every fork of them. */
  function reachOf(sessionID) {
    const reach = new Set(), chain = []
    for (let s = sessionID; s && !chain.includes(s); s = lineage.parent.get(s)) {
      chain.push(s)
      for (const queue = [s]; queue.length; ) {
        const at = queue.shift()
        if (reach.has(at)) continue
        reach.add(at)
        queue.push(...(lineage.forks.get(at) ?? []))
      }
    }
    return { reach, chain }
  }
  function withheldOf(sessionID) {
    try {
      freshLineage()
    } catch {
      return ""
    }
    if (lineage.none) return ""
    const told = (id) => {
      try {
        return db().query("SELECT value FROM kv WHERE key = ?").get(`session-told/${id}`)?.value ?? null
      } catch {
        return null
      }
    }
    const { reach, chain } = reachOf(sessionID)
    const said = chain.map((id) => ({ id, told: told(id) }))
    const mine = [...reach].sort().flatMap((s) => lineage.rows.get(s) ?? [])
    if (!mine.length && said.every((x) => x.told === null)) return ""
    return createHash("sha256").update(JSON.stringify([mine, said])).digest("hex")
  }
  store.withheldOf = withheldOf
  // what a read of a conversation is admitted under (store.waitsIn): every conversation whose words it may hold, as a request of
  // it is (withdraw.mjs reaches: forks, subagents, recalled conversations, plugin sources, and theirs in turn; 123a 1, 124a 1)
  // read again only when Core's database changed
  const reached = new Map()
  store.lineageOf = (sessionID) => {
    let version
    try {
      version = db().query("PRAGMA data_version").get()?.data_version
    } catch {}
    const was = reached.get(sessionID)
    if (was && version !== undefined && was.version === version) return was.reach
    const reach = [...reaches(db(), sessionID)]
    reached.delete(sessionID)
    reached.set(sessionID, { version, reach })
    if (reached.size > 256) reached.delete(reached.keys().next().value)
    return reach
  }
  // whether a conversation is there in Core (a held erase holds back a reach to one that is not: withdraw.mjs heldBlocks)
  store.there = (id) => haveSession(db())(id)

  const withdrawnSince = () => Object.assign(new Error("a withdrawal came in while this was screened: screened again later"), { code: "WITHDRAWN" })

  /**
   * The summaries to be written anew (store.summaryGoes): each conversation whose obligations wait on no withdrawal now is
   * summarized from all of it as Core holds it, by one reader at a time (its claim and lease, as a read's), and the summary is
   * written with the obligations it settles, in one transaction (121a 2, 3). A conversation being read now waits.
   */
  async function rebuildEpisodes() {
    let done = 0
    if (!ask || store.keyLost) return done
    for (const { session: sessionID, entries } of store.episodesToRebuild()) {
      // admitted as a read is (readSession): where withdrawals stand taken first, then asked again, and held to (123a 3)
      const admitted = admission(sessionID)
      if (admitted === null) continue
      const meta = sessionMeta(db(), sessionID)
      if (!meta) {
        store.episodeRebuilt(sessionID, entries)
        continue
      }
      if (running(sessionID) != null || !store.claim(sessionID, CLAIM_MS)) continue
      const holder = store.claimHolder(sessionID)
      const standing = admitted, gen = store.progress(sessionID)?.gen ?? 0
      const word = removed()
      // Core's view of the conversation before anything of it is screened: the summary is made under it alone and written only
      // inside Core's write transaction while it still holds (122a 5); a Core with views but no such commit writes none (UNFENCED)
      let seen = null
      let lost = false
      const lease = setInterval(() => {
        try {
          if (!store.renewClaim(sessionID, holder)) lost = true
        } catch {}
      }, LEASE_RENEW_MS)
      lease.unref?.()
      const fence = () => {
        if (lost || !store.holdsClaim(sessionID, holder, LEASE_MS - LEASE_RENEW_MS)) throw Object.assign(new Error(`summary lease on ${sessionID} lost`), { code: "LEASE_LOST" })
        if (admission(sessionID) !== standing) throw withdrawnSince()
        if ((store.progress(sessionID)?.gen ?? 0) !== gen) throw Object.assign(new Error(`the cursor of ${sessionID} was moved back`), { code: "REWOUND" })
      }
      try {
        if (o.stamp) seen = (await o.stamp(sessionID)) ?? ""
        const range = boundary(sessionID)
        if (range.stop != null) continue
        const turns = readTurns(db(), sessionID, -1, { assistantChars: Infinity, maxActions: Infinity, beforeSeq: range.beforeSeq })
        const { row, settled } = await summarize({ store, ask, meta, turns, screen: o.screen ?? null, withdrawals: () => admission(sessionID), standing, view: o.stamp ? () => o.stamp(sessionID) : null, seen, fence, allowSpecial: allowSpecial(), gate: embedGate })
        const write = () =>
          under(removed, word, () =>
            store.immediateTx(() => {
              fence()
              if (store.waitsIn(sessionID)) throw withdrawnSince()
              if (row) store.setEpisode(row)
              if (settled) store.episodeRebuilt(sessionID, entries)
              else store.episodeRebuildLater(sessionID, entries)
            }),
          )
        if (o.stamp) await underViews({ stable: o.stable }, { [sessionID]: seen }, write)
        else write()
        if (settled) done++
      } catch (error) {
        // given up, not done: the obligation stays and is tried at the next pass
        if (!fencedOut(error) && !sourceRemoved(error) && !["LEASE_LOST", "REWOUND", "WITHDRAWN"].includes(error?.code)) store.log("extract", "summary_failed", null, { session: sessionID, error: errorLine(error) })
      } finally {
        clearInterval(lease)
        store.unclaim(sessionID, holder)
      }
    }
    return done
  }

  async function extractOne(sessionID, { force = false } = {}) {
    if (!ask) throw new Error("no model to read conversations with")
    // On force=true (e.g. direct retry/CLI), still honor an explicit quota_exhausted stop for the same paid model unless cleared.
    if (!pinned() && !(force && store.get("paused_reason") !== "quota_exhausted" && Boolean(currentPick()))) return null
    // The tombstone key is lost or wrong: what the user erased could not be told from an older conversation, so none is read
    // until the key is back (store.mjs tombstoneSecret; Claude review on #73, round 28). Nothing is marked as read.
    if (store.keyLost) return null
    if (!force && now() < Number(store.get("slow_until") ?? 0)) return null
    // what is read from here on is written only while Core has removed nothing since (removed.mjs)
    const word = removed()
    const kept = (fn) => under(removed, word, fn)
    const meta = sessionMeta(db(), sessionID)
    if (!meta || meta.parent_id) return null
    const progress = store.progress(sessionID)
    // every cursor write of this read is of this generation: moved back since (a re-read), it writes nothing (store.setProgress)
    const gen = progress?.gen ?? 0
    if (!force && progress?.defer_reason && progress.next_try_at != null && now() < progress.next_try_at) return null
    // Nothing of a conversation is read while a withdrawal that bears on its words has not reached Core: Core would hand those
    // words on as they were (122a 1, 123a 1, 2). It is read once Core holds it. Where withdrawals stand is taken before that is
    // asked, and the whole read holds to it: one queued after the check is a change, and the read is given up (123a 3).
    const admitted = admission(sessionID)
    if (admitted === null) return null
    // Never past an assistant step still running: read up to it (Codex on #73).
    const { last, stop, beforeSeq } = boundary(sessionID)
    // Uncut: the cold layer keeps every word and every action; the writer's prompt cuts what it shows the model by itself.
    const turns = readTurns(db(), sessionID, progress?.seq ?? -1, { assistantChars: Infinity, maxActions: Infinity, beforeSeq })
    if (!turns.some((t) => t.role === "user")) {
      // Only the assistant went on (a long tool finished after the turn was read): into the cold layer, then past it.
      if (turns.length) {
        try {
          // as Core would hand them to a model now: without what the user took back (76a 1)
          const write = await toKeep(sessionID, turns, admitted)
          await ordered(() =>
            kept(() => {
              write()
              store.setProgress(sessionID, { seq: turns.at(-1).through, indexed_at: now() }, { gen })
            }),
          )
        } catch (error) {
          if (!sourceRemoved(error) && error?.code !== "REWOUND" && error?.code !== "WITHDRAWN") throw error
        }
      }
      return null
    }
    // A step still running is no quiet session, however long it has streamed or waited on a tool.
    if (!force && (stop != null || now() - (last.at ?? 0) < o.idleMinutes * 60_000)) return null
    const continued = (progress?.seq ?? -1) >= 0 && turns[0].role === "assistant" ? turns[0] : null
    // Resumed after an earlier read: the assistant's last words before the cursor go along as context, so an approval now
    // ("好，就这样") finds the conclusion it approves (Codex on #73). Already in the cold layer; it moves no cursor.
    if ((progress?.seq ?? -1) >= 0 && turns[0]?.role === "user") {
      const from = db().query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user' AND seq <= ?").get(sessionID, progress.seq)?.seq
      const lead = readTurns(db(), sessionID, (from ?? 0) - 1, { assistantChars: Infinity, maxActions: Infinity, beforeSeq })
        .filter((t) => t.role === "assistant" && t.seq <= progress.seq)
        .at(-1)
      if (lead) turns.unshift(lead)
    }
    // One reader per session at a time, across the server and the command line (Claude review on #73: two readers wrote
    // near-duplicates); a claim older than CLAIM_MS is a reader that died and is taken over.
    if (!store.claim(sessionID, CLAIM_MS)) return null
    const holder = store.claimHolder(sessionID)
    // Read before the claim: another reader may have finished this session in between, and its cursor is the one that counts
    // (Claude review on #73, round 10: the same turns read twice). Left to the next run.
    if ((store.progress(sessionID)?.seq ?? -1) !== (progress?.seq ?? -1) || (store.progress(sessionID)?.gen ?? 0) !== gen) {
      store.unclaim(sessionID, holder)
      return null
    }
    const isRetry = (progress?.backoff_count ?? 0) > 0 || (progress?.attempts ?? 0) > 0 || (progress?.timeouts ?? 0) > 0 || Boolean(progress?.defer_reason)
    store.bumpMetric("attempted")
    if (isRetry) store.bumpMetric("retried")
    store.setProgress(sessionID, { status: "running" })
    // The claim is a lease, renewed while this read lasts: a reader that is gone (killed with Core) frees the session within
    // LEASE_MS instead of CLAIM_MS, and no process id is trusted to say so (release review of 8947236).
    // A renewal that finds the claim taken, or a read that stalled past its lease (suspended, stopped, a busy database), ends the
    // read at its next write: fence() is called after every wait and before the writes that follow it, with a margin of one
    // renewal, so a successor can never take the session while this reader still writes (release re-review of ff9ce17).
    let lost = false
    const standing = admitted
    const lease = setInterval(() => {
      try {
        if (!store.renewClaim(sessionID, holder)) lost = true
      } catch {}
    }, LEASE_RENEW_MS)
    lease.unref?.()
    const fence = () => {
      if (lost || !store.holdsClaim(sessionID, holder, LEASE_MS - LEASE_RENEW_MS)) {
        lost = true
        throw Object.assign(new Error(`reading lease on ${sessionID} lost: another reader may have it`), { code: "LEASE_LOST" })
      }
      // a withdrawal since this read began (Core's, or a forget here): what it read and was answered is not written; it is read
      // again under the withdrawals as they stand then (78a 2)
      if (admission(sessionID) !== standing) {
        lost = true
        throw withdrawnSince()
      }
      // moved back to be read again since this read began: what it read is not written (76a 4)
      if ((store.progress(sessionID)?.gen ?? 0) !== gen) {
        lost = true
        throw Object.assign(new Error(`the cursor of ${sessionID} was moved back to read it again`), { code: "REWOUND" })
      }
    }
    try {
      // what was forgotten here is judged against Core's messages: one that cannot be read now waits before the model is asked,
      // not after (246a 3: asked again and again while it stayed unreadable)
      store.coreReadable?.(sessionID)
      const report = await kept(() => extractSession({
        // Each part read moves the cursor: a later part's failure re-reads only what was not written yet. Progress means the
        // session is readable: its timeouts and attempts start again (Claude review on #73, round 9: a long backlog read part by
        // part on a slow model gained one timeout per run and was stopped part-way).
        onPart: (seq) => fence() ?? store.setProgress(sessionID, { seq, timeouts: 0, attempts: 0, backoff_count: 0, next_try_at: null, defer_reason: null, failure_kind: null }, { gen }),
        ownFault,
        fence,
        poison: progress?.poison_seq != null ? { seq: progress.poison_seq, count: progress.poison_count ?? 0 } : null,
        maxAttempts: o.maxAttempts,
        // After timeouts a session is read in smaller parts (half per timeout, down to an eighth), so a part too big for a slow
        // model is not sent whole again and again; a part read in time resets it (round 9 follow-up).
        scale: 1 / 2 ** Math.min(3, progress?.timeouts ?? 0),
        // At the smallest size, a part that still times out is split down to the user turn that does (round 11).
        splitTimeouts: (progress?.timeouts ?? 0) >= 3,
        store,
        ask,
        meta,
        turns,
        neighbours,
        vouch,
        ordered,
        allowSpecial: allowSpecial(),
        screen: o.screen ?? null,
        withdrawals: () => admission(sessionID),
        view: o.stamp ? () => viewNow(sessionID) : null,
        standing,
        embedNew: () => embedMissing(store, ragBackground, { max: 256, gate: embedGate }),
        // What memory already knows that bears on this part of the conversation: its rules, and the facts it calls up.
        // the query is this conversation's words (`sources`: its admission and view), and the facts go into its request: both
        // through recall's one boundary, and the facts' own conversations into the request's hand-off fence (130a 1, 3)
        known: async (text, sources) => {
          const found = await recall.search(text, { limit: 20, deadlineMs: 5000, episodes: false, hops: true, sources })
          return { facts: found.results.map((r) => factView(r.fact)), sources: found.sources ?? null }
        },
        gate: embedGate,
      }))
      fence()
      // Deleted while its read was waiting for the model: what the read wrote goes, and no progress is left (Codex on #73).
      if (!sessionMeta(db(), sessionID)) {
        store.withdrawSession(sessionID)
        clearInterval(lease)
        store.unclaim(sessionID, holder)
        return null
      }
      if (continued) {
        const write = await toRederive(sessionID, askedBefore(db(), sessionID, continued.seq) ?? 0, standing)
        kept(write)
      }
      kept(() => store.setProgress(sessionID, {
        seq: turns.at(-1).through,
        last_at: last.at,
        extracted_at: now(),
        status: "done",
        attempts: 0,
        error: null,
        failed_seq: null,
        failed_at: null,
        timeouts: 0,
        poison_seq: null,
        poison_count: 0,
        next_try_at: null,
        defer_reason: null,
        failure_kind: null,
        backoff_count: 0,
      }, { gen }))
      clearPause()
      store.bumpMetric("succeeded")
      // The model can read in time again: a session failed by timeouts gets one more try (round 9).
      store.set("read_ok_at", now())
      store.unset(`suspect:${sessionID}`)
      store.log("extract", "session", null, { session: sessionID, ...report })
      clearInterval(lease)
      store.unclaim(sessionID, holder)
      return report
    } catch (error) {
      // Still this reader's (checked before letting it go), or another reader's now: then its progress is that reader's to write,
      // and nothing is held against anyone, whatever ended this read.
      // A withdrawal or a re-read since this read began: what ended it is of a read that no longer counts, and nothing of it, its
      // failure included, is written (86a 1)
      const stale = admission(sessionID) !== standing || (store.progress(sessionID)?.gen ?? 0) !== gen
      const ours = !stale && error?.code !== "LEASE_LOST" && error?.code !== "REWOUND" && error?.code !== "WITHDRAWN" && !lost && store.holdsClaim(sessionID, holder, LEASE_MS - LEASE_RENEW_MS)
      clearInterval(lease)
      store.unclaim(sessionID, holder)
      if (!ours) {
        store.log("extract", "diag", null, { session: sessionID, kind: stale ? "withdrawn_meanwhile" : "lease_lost" })
        return null
      }
      // Core's message could not be read to decide what was forgotten (store.quoteGone, fenced): nothing was decided and nothing is
      // held against the session; it is read again in a while, from where its last part ended (245a 3)
      if (error?.code === "CORE_UNREADABLE") {
        store.setProgress(sessionID, { status: "pending", defer_reason: "core_unreadable", next_try_at: now() + (o.backoffBaseMs ?? 30_000) })
        store.bumpMetric("deferred")
        store.log("extract", "diag", null, { session: sessionID, kind: "core_unreadable" })
        return null
      }
      // Something was deleted or erased in Core while it was read: nothing is held against the session, and it is read again from
      // where its last part ended, from what is there then.
      if (sourceRemoved(error)) {
        if (sessionMeta(db(), sessionID)) store.setProgress(sessionID, { status: progress?.status ?? "pending" })
        else withdrawSession(sessionID)
        store.log("extract", "diag", null, { session: sessionID, kind: "source_removed" })
        return null
      }
      const message = String(error?.message ?? error)
      const info = classifyModelError(error)
      // As the parts read left it (onPart resets the counts), not as it was when the read began.
      const held = store.progress(sessionID) ?? {}

      // 1. Paid quota / credit exhausted: hard-stop retries for this model until user switches pick or clears pause.
      if (info.quotaStop) {
        store.setProgress(sessionID, {
          status: "pending",
          defer_reason: "quota_exhausted",
          failure_kind: info.kind,
          error: errorLine(error).slice(0, 300),
          next_try_at: null,
        })
        store.set("paused_reason", "quota_exhausted")
        store.set("paused_model", currentPick() ?? "")
        store.set("paused_until", String(Number.MAX_SAFE_INTEGER))
        store.bumpMetric("deferred")
        throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE", failureKind: info.kind })
      }

      // 2. Permanent auth/config error: do not poison the session; surface clearly.
      if (info.permanent) {
        store.setProgress(sessionID, { status: "pending", defer_reason: info.kind, failure_kind: info.kind, error: errorLine(error).slice(0, 300) })
        store.bumpMetric("deferred")
        throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE", failureKind: info.kind })
      }

      // A suspect error (a cut stream, a 503 known only by its words) is the provider's the first time. When it comes again for
      // this session after another session read fine since, the model works and this session is what breaks it: charged as
      // its own fault below, so one prompt that makes the server abort cannot pause reading for everyone again and again
      // (release review of 8947236).
      const suspectAt = Number(store.get(`suspect:${sessionID}`) ?? 0)
      const charged = info.suspect && suspectAt > now() - 60 * 60_000 && Number(store.get("read_ok_at") ?? 0) > suspectAt
      if (info.suspect && !charged) store.set(`suspect:${sessionID}`, String(now()))

      // 3. Global/provider temporary outage (gateway_stopping, gaming_mode_active, transient 5xx/429, no Location):
      //    Never counts against session attempts or poison_seq; defers safely with bounded exponential backoff + jitter.
      if (!charged && (info.globalPause || UNAVAILABLE.test(message))) {
        const gCount = Number(store.get("global_backoff") ?? 0)
        const delay = info.kind === "no_location"
          ? backoffDelayMs(gCount, { baseMs: o.backoffBaseMs ?? 5_000, maxMs: o.backoffMaxMs ?? 60_000, rng })
          : backoffDelayMs(gCount, { baseMs: o.backoffBaseMs ?? 60_000, maxMs: o.backoffMaxMs ?? 15 * 60_000, rng })
        const nextTry = now() + delay
        store.set("global_backoff", String(gCount + 1))
        store.set("paused_reason", info.deferReason ?? "model_unavailable")
        store.set("paused_until", String(nextTry))
        store.setProgress(sessionID, {
          status: "pending",
          defer_reason: info.deferReason ?? "model_unavailable",
          failure_kind: info.kind,
          backoff_count: (held.backoff_count ?? 0) + 1,
          next_try_at: nextTry,
          error: errorLine(error).slice(0, 300),
        })
        store.bumpMetric("deferred")
        throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE", failureKind: info.kind })
      }

      // 4. Temporary timeout / AbortError / DB FK race: bounded backoff, split-and-recover, never counted as ownFault.
      if (!charged && temporary(error)) {
        const timeout = info.kind === "model_timeout" || error?.code === "MODEL_TIMEOUT"
        const timeouts = (held.timeouts ?? 0) + (timeout ? 1 : 0)
        let poison = {}
        if (timeout && error?.batchUsers === 1 && error?.poisonSeq != null) {
          const same = held.poison_seq === error.poisonSeq
          const proven = Number(store.get("read_ok_at") ?? 0) > (held.timeout_at ?? 0)
          poison = { poison_seq: error.poisonSeq, poison_count: same ? (held.poison_count ?? 0) + (proven ? 1 : 0) : 1 }
        }
        const stop = timeouts >= MAX_TIMEOUTS || (poison.poison_count ?? 0) >= o.maxAttempts
        const bCount = (held.backoff_count ?? 0) + 1
        const delay = backoffDelayMs(bCount - 1, { baseMs: o.backoffBaseMs ?? 30_000, maxMs: o.backoffMaxMs ?? 15 * 60_000, rng })
        store.setProgress(sessionID, {
          status: stop ? "failed" : "pending",
          defer_reason: stop ? null : (info.deferReason ?? "timeout"),
          failure_kind: info.kind,
          backoff_count: bCount,
          next_try_at: !stop && o.backoffOnTimeout ? now() + delay : null,
          error: errorLine(error).slice(0, 300),
          timeouts,
          ...(timeout ? { timeout_at: now() } : {}),
          ...poison,
          ...(stop ? { failed_seq: turns.at(-1).seq, failed_at: now() } : {}),
        })
        store.bumpMetric(stop ? "failed" : "deferred")
        if (timeout && error?.batchUsers === 1) {
          store.set("slow_until", now() + SLOW_MS)
          throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE", failureKind: info.kind })
        }
        throw error
      }

      // 5. Session/content ownFault (e.g. unrecoverable non-JSON after constrained repair & batch split):
      //    Preserve raw diagnostic preview, apply exponential backoff, poison only offending turn after maxAttempts.
      const attempts = (held.attempts ?? 0) + 1
      const bCount = (held.backoff_count ?? 0) + 1
      const poison = error?.poisonSeq != null ? { poison_seq: error.poisonSeq, poison_count: (held.poison_seq === error.poisonSeq ? (held.poison_count ?? 0) : 0) + 1 } : {}
      const failed = attempts >= o.maxAttempts
      const delay = backoffDelayMs(bCount - 1, { baseMs: o.backoffBaseMs ?? 30_000, maxMs: o.backoffMaxMs ?? 15 * 60_000, rng })
      store.log("extract", "diag", null, {
        session: sessionID,
        kind: info.kind,
        seq: error?.poisonSeq ?? null,
        attempts,
        preview: errorLine(error).slice(0, 200),
      })
      store.setProgress(sessionID, {
        status: failed ? "failed" : "pending",
        defer_reason: failed ? null : info.kind,
        failure_kind: info.kind,
        attempts,
        backoff_count: bCount,
        next_try_at: failed ? null : now() + delay,
        error: errorLine(error).slice(0, 400),
        failed_seq: turns.at(-1).seq,
        ...(failed ? { failed_at: now() } : {}),
        ...poison,
      })
      store.bumpMetric(failed ? "failed" : "deferred")
      throw error
    }
  }

  /** Sessions with new words of the user's, quiet for long enough (or all of them with `force`); memory off for a session
   *  does not keep it out (see extractOne). */
  async function due({ force = false, since = 0 } = {}) {
    const out = []
    for (const meta of changedSessions(db(), since)) {
      let progress = store.progress(meta.id)
      if (!force && progress?.defer_reason && progress.next_try_at != null && now() < progress.next_try_at) continue
      if (!force && progress?.defer_reason === "quota_exhausted" && store.get("paused_reason") === "quota_exhausted" && store.get("paused_model") === currentPick()) continue
      if (progress?.status === "failed" && !force) {
        const revive = progress.failed_seq == null ? temporary({ message: progress.error }) : hasHumanAfter(db(), meta.id, progress.failed_seq)
        const stuck = progress.poison_seq != null && (progress.poison_count ?? 0) >= o.maxAttempts
        const slow =
          !revive &&
          !stuck &&
          (progress.timeouts ?? 0) >= MAX_TIMEOUTS &&
          (Number(store.get("read_ok_at") ?? 0) > (progress.failed_at ?? 0) || now() - (progress.failed_at ?? 0) >= RETRY_SLOW_MS)
        const poisoned = !revive && stuck && now() - (progress.failed_at ?? 0) >= RETRY_SLOW_MS
        if (!revive && !slow && !poisoned) continue
        store.setProgress(meta.id, { status: "pending", attempts: 0, failed_seq: null, failed_at: null, next_try_at: null, defer_reason: null, timeouts: revive ? 0 : MAX_TIMEOUTS - 1 })
        progress = store.progress(meta.id)
      }
      // Answers read before Core finished them are read again as they are now (Codex on #73).
      try {
        if (await rereadAnswers(meta.id, progress)) progress = store.progress(meta.id)
      } catch (error) {
        if (error?.code !== "WITHDRAWN") throw error
        continue
      }
      const { last, stop, beforeSeq } = boundary(meta.id)
      if ((last.seq ?? -1) <= (progress?.seq ?? -1)) continue
      // A step still running is no quiet session (Codex on #73), unless it has not moved for ABANDONED_MS.
      if (!force && (stop != null || now() - (last.at ?? 0) < o.idleMinutes * 60_000)) continue
      // Nothing of the user's since: noted as read, never sent to the model.
      if (!hasHumanAfter(db(), meta.id, progress?.seq ?? -1)) {
        const upTo = stop == null ? last.seq : Math.min(last.seq, stop - 1)
        if (upTo <= (progress?.seq ?? -1)) continue
        if (progress?.status === "done") {
          const added = readTurns(db(), meta.id, progress.seq, { assistantChars: Infinity, maxActions: Infinity, beforeSeq })
          try {
            if (added.length) {
              const write = await toKeep(meta.id, added)
              await ordered(write)
            }
          } catch (error) {
            if (error?.code !== "WITHDRAWN") throw error
            continue
          }
        }
        try {
          store.setProgress(meta.id, { seq: upTo, last_at: last.at, status: progress?.status === "done" ? "done" : "skipped", ...(progress?.status === "done" ? { indexed_at: now() } : {}) }, { gen: progress?.gen ?? 0 })
        } catch (error) {
          if (error?.code !== "REWOUND") throw error
        }
        continue
      }
      if (!progress || progress.status === "done" || progress.status === "skipped") store.bumpMetric("enqueued")
      out.push(meta.id)
    }
    return out
  }

  /**
   * Builds (and optionally re-queues / replays) a historical failure recovery plan for the last `sinceDays` days:
   * - deferred / failed / pending sessions in progress
   * - turns previously skipped due to transient gateway/gaming/abort misclassifications (`log.op = 'skip'`)
   * - recent sessions whose episode digest is missing (`digest IS NULL`)
   * Respects quota_exhausted stop so paid calls are never triggered silently.
   */
  function recoverBacklog({ sinceDays = 7, apply = false } = {}) {
    const cutoff = sinceDays === Infinity ? 0 : now() - sinceDays * 86_400_000
    const broken = store.db
      .query("SELECT session_id, seq, status, defer_reason, failure_kind, error FROM progress WHERE status IN ('deferred', 'failed', 'pending') AND COALESCE(last_at, extracted_at, 0) >= ?")
      .all(cutoff)
    const missingDigest = store.db
      .query("SELECT session_id, title, ended_at FROM episodes WHERE digest IS NULL AND COALESCE(ended_at, started_at, 0) >= ?")
      .all(cutoff)
    const skipped = store.db
      .query("SELECT at, detail FROM log WHERE op = 'skip' AND at >= ?")
      .all(cutoff)
      .map((r) => {
        try {
          return JSON.parse(r.detail || "{}")
        } catch {
          return {}
        }
      })
      .filter((d) => d.session && d.seq != null)

    const sessionIDs = new Set([
      ...broken.map((r) => r.session_id),
      ...missingDigest.map((r) => r.session_id),
      ...skipped.map((d) => d.session),
    ])

    if (apply) {
      for (const sid of sessionIDs) {
        const cur = store.progress(sid)
        const minSkippedSeq = skipped.filter((d) => d.session === sid).reduce((m, d) => Math.min(m, d.seq), Infinity)
        const resetSeq = Number.isFinite(minSkippedSeq) ? Math.min(cur?.seq ?? -1, minSkippedSeq - 1) : (cur?.seq ?? -1)
        const replayFrom = missingDigest.some((e) => e.session_id === sid) && !broken.some((b) => b.session_id === sid) ? -1 : resetSeq
        store.setProgress(sid, {
          seq: replayFrom,
          status: "pending",
          attempts: 0,
          timeouts: 0,
          backoff_count: 0,
          next_try_at: null,
          defer_reason: null,
          failure_kind: null,
          failed_seq: null,
          failed_at: null,
          poison_seq: null,
          poison_count: 0,
          error: null,
        })
        store.bumpMetric("enqueued")
      }
    }

    return {
      since_days: sinceDays,
      broken_progress: broken.length,
      missing_digest: missingDigest.length,
      skipped_turns: skipped.length,
      sessions: [...sessionIDs],
      applied: apply,
      quota_stopped: store.get("paused_reason") === "quota_exhausted",
    }
  }

  /** Sessions deleted from OpenCode: what memory knew only from them goes. */
  // (a pin on a piece of a file has the file's id where others have their session's: taken for a deleted session, all that was
  // learned of the file went at the next upkeep, 2026-12-13)
  const knownSessions = () => store.db.query(`${store.has("ueg_concepts") ? "SELECT session_id FROM ueg_concepts WHERE session_id IS NOT NULL UNION " : ""}SELECT session_id FROM injections UNION SELECT session_id FROM progress UNION SELECT session_id FROM evidence UNION SELECT session_id FROM chunks UNION SELECT session_id FROM episodes UNION SELECT session_id FROM pins WHERE kind NOT IN ('element', 'region')`).all().map((r) => r.session_id).concat([...store.heldSessions()]) // known only by what Core holds back of it, too (100a 3)
  /** Which of these it still holds something of. */
  const holding = (sessionIDs) => {
    const known = new Set(knownSessions())
    return sessionIDs.filter((id) => known.has(id))
  }
  function withdrawGone() {
    store.settleErasedPins()
    return withdrawSessions(gone(db(), knownSessions()))
  }

  /** The counted habits (hours, weekdays), once a day. */
  function countHabits() {
    const counted = activity(db(), Date.now() - 90 * 86_400_000)
    const line = habitLine(counted)
    // The user's quiet hours (when they almost never write): sleep work runs then. Counted as the line counts them, and not
    // before there are enough messages to tell (MIN_HABIT_MESSAGES, QUIET_PER_HOUR: Claude review on #73, rounds 17–18). What
    // can no longer be told goes, rather than a line counted from a few messages standing for ever (round 18).
    const hours = hourHabits(counted)
    if (line) store.set("habits_line", line)
    else store.unset("habits_line")
    if (hours?.quiet.length) store.set("quiet_hours", JSON.stringify(hours.quiet))
    else store.unset("quiet_hours")
    return line
  }

  /** What became of facts put in unasked (background, from the session database). */
  function feedback() {
    return settle(store, db())
  }

  /** Sleep work: the contradiction audit and alias proposals (model calls), then the nightly upkeep. */
  async function sleep({ force = false } = {}) {
    if (!force && !quiet(store)) return null
    const report = {}
    if (ask && pinned()) {
      report.audit = await auditContradictions(store, ask)
      report.aliases = await proposeAliases(store, ask)
    }
    report.upkeep = await upkeep()
    store.set("sleep_at", Date.now())
    return report
  }

  /** The cold layer for every session of the user's (no model needed): whole turns, passages, their vectors. */
  async function indexAll({ since = 0 } = {}) {
    let sessions = 0
    for (const meta of changedSessions(db(), since)) {
      const all = readTurns(db(), meta.id, -1, { assistantChars: Infinity, maxActions: Infinity, beforeSeq: boundary(meta.id).beforeSeq })
      if (!all.some((t) => t.role === "user")) continue
      try {
        const write = await toKeep(meta.id, all)
        await ordered(write)
      } catch (error) {
        if (error?.code !== "WITHDRAWN") throw error
        continue
      }
      sessions++
    }
    return { sessions, vectors: await embedChunks(store, ragBackground, { gate: embedGate }) }
  }

  /**
   * Vectors for the passages that have none, some at every background pass while the machine has room (the embedding service runs
   * on its processor), none while the user plays, from the batch after the game began: a conversation is found by what it meant
   * within minutes of being read, not after the night.
   */
  const passagesMs = o.passagesMs ?? 120_000
  async function embedPassages({ at = now() } = {}) {
    if (!ragBackground || playing(at) || loaded()) return 0
    return embedChunks(store, ragBackground, { gate: embedGate, sweep: false, budgetMs: passagesMs, stop: () => playing(now()) })
  }

  async function upkeep() {
    const report = consolidate(store)
    // passages that older rules made are made again by the present ones (project.mjs), a part a night
    report.rederived = await rederiveOld(store, db(), { budgetMs: o.rederiveMs ?? 5000, screen: screened, current: admission })
    countHabits()
    report.vectors = await embedMissing(store, ragBackground, { gate: embedGate })
    report.passage_vectors = await embedChunks(store, ragBackground, { gate: embedGate, budgetMs: passagesMs })
    // UACMC: every quote a fact rests on becomes a pin into Core's transcript, checked there (pin-registry.mjs).
    report.pins = pinPending(store, db(), { limit: 2000 })
    // Relations whose pinned words changed or went leave the active network (relations.mjs refresh).
    report.relations = refreshRelations(store, db())
    refreshCards()
    // Once a night the file is cleared whatever was noted (clearFile); one too large for this thread only of what is noted.
    await freely(() => clearFile({ once: !store.large() })).catch(() => closed || clearSoon(15_000))
    store.set("upkeep_at", Date.now())
    return report
  }

  /**
   * Writes the chip's status file (status.mjs); an embed probe first when no embedding was asked for in five minutes, on the
   * background connection so it never waits in front of a recall. Never throws: the chip reads a missing write as silence.
   */
  const recovery = o.localModelRecovery === true && o.chat
    ? createRecovery({ store, chat: o.chat, select: currentPick, now, health: o.recoveryHealth, available: o.recoveryAvailable })
    : null
  let writing = null
  let closed = false
  function publishStatus({ now = Date.now() } = {}) {
    if (o.statusFile === false || closed) return Promise.resolve(null)
    if (writing) return writing
    // Cleared by .finally, which always runs after this assignment: a `finally` inside the async body ran within the call when
    // nothing was awaited (no probe due), before the assignment, and the settled promise then answered every later call
    // (Codex on #81: the live file froze at its second write).
    writing = (async () => {
      try {
        const last = ragWatch.seen.embed
        if (probe && (!last?.ok || now - last.at > PROBE_AFTER_MS)) {
          // Recovery has to fit the automatic recall budget. A cold startup
          // gets one warm-up interval before there is any query history.
          await probe.embed(["memory status"], "query", last ? 450 : 3000).catch(() => {})
        }
        if (closed) return null
        // A missing gateway or a busy database must never suppress the normal heartbeat.
        const proof = recovery ? await recovery.observe(currentPick()).catch(() => null) : null
        if (closed) return null
        const pick = currentPick()
        const value = statusOf({ store, pick, seen: ragWatch.seen, paused: store.pausedReason(),
          recovery: proof && recovery.valid(proof, pick) ? proof : null })
        writeStatus(o.statusFile ?? STATUS_FILE, value)
        return value
      } catch (error) {
        console.error("memory: status not written:", String(error?.message ?? error).slice(0, 200))
        return null
      }
    })().finally(() => {
      writing = null
    })
    return writing
  }

  async function consolidateM3({ at = now(), tz = o.timezone ?? DEFAULT_TZ(), staleDays = 14, includeWeeklyReflection = false, force = false, useLlm = false } = {}) {
    return runConsolidation(store, {
      ask: useLlm ? ask : null,
      at,
      tz,
      staleDays,
      includeWeeklyReflection,
      force,
    })
  }

  /**
   * M3 background maintenance, run by the plugin's background tick (server.mjs runDue) after extraction and sleep work, never on
   * a request's way. Deterministic: no model is called (no local model started, no paid API), so it is consolidation (Level 2),
   * stale-thread marking, affect↔thread links and the weekly reflection (incremental: its source hash makes an unchanged week a
   * no-op; a fact corrected or forgotten invalidates the reflections made from it, store.invalidateReflectionsForSource).
   * Due when facts changed since the last good run (MAINT_MIN_NEW or more), or a day has passed; at most once an hour; a failure
   * backs off (5 min doubling, at most 6 h). Deferred, with the reason kept, in gaming mode, while reading is paused, under CPU or
   * memory pressure, or while the user is active (idleMs from the caller). Off with options.companionMaintenance === false or
   * meta companion.maintenance = "off". State in meta m3.maint (JSON), read by companionStatus() and cli.mjs.
   */
  const MAINT_KEY = "m3.maint"
  const MAINT_MIN_NEW = 3
  const MAINT_MIN_GAP_MS = 3600_000
  const MAINT_DAY_MS = 24 * 3600_000
  const MAINT_IDLE_MS = 90_000
  const maintState = () => {
    try {
      return JSON.parse(store.get(MAINT_KEY) ?? "{}") ?? {}
    } catch {
      return {}
    }
  }
  const maintEnabled = () => o.companionMaintenance !== false && store.get("companion.maintenance") !== "off"
  let maintRunning = null
  // Gaming mode is reported by the model gateway (its errors say gaming_mode_active): the model's last answer in the ledger, if
  // within half an hour and a gaming refusal, means the user is playing; maintenance waits rather than take CPU from the game.
  function gamingNow(at) {
    if (!store.has("ledger")) return false
    const r = store.db.query("SELECT ok, error, at FROM ledger ORDER BY at DESC LIMIT 1").get()
    return !!r && !r.ok && at - Number(r.at) < 30 * 60_000 && /gaming_mode_active/i.test(String(r.error ?? ""))
  }
  const playing = (at) => store.get("gaming_mode_active") === "1" || gamingNow(at)
  const loaded = () => os.loadavg()[0] > (os.cpus()?.length || 1) * 0.9

  async function companionMaintenance({ at = now(), force = false, idleMs = Infinity, tz = o.timezone ?? DEFAULT_TZ() } = {}) {
    if (maintRunning) return { skipped: true, reason: "running" }
    const s = maintState()
    const save = (patch) => store.set(MAINT_KEY, JSON.stringify({ ...maintState(), ...patch }))
    const defer = (reason) => {
      save({ last_deferred_at: at, last_deferred_reason: reason })
      return { skipped: true, reason }
    }
    if (!maintEnabled()) return { skipped: true, reason: "disabled" }
    if (store.pausedReason?.()) return defer("reading_paused")
    if (playing(at)) return defer("gaming_mode_active")
    if (!force) {
      if (Number.isFinite(s.next_after) && at < s.next_after) return { skipped: true, reason: "backoff" }
      if (Number.isFinite(s.last_ok_at) && at - s.last_ok_at < MAINT_MIN_GAP_MS) return { skipped: true, reason: "too_soon" }
      const fresh = store.db.query("SELECT COUNT(*) AS n FROM facts WHERE updated_at > ?").get(Number(s.fact_mark ?? 0)).n
      const stale = !Number.isFinite(s.last_ok_at) || at - s.last_ok_at >= MAINT_DAY_MS
      if (fresh < MAINT_MIN_NEW && !stale) return { skipped: true, reason: "nothing_due", fresh }
      if (idleMs < (o.maintIdleMs ?? MAINT_IDLE_MS)) return defer("user_active")
      if (o.maintResourceCheck !== false) {
        if (loaded()) return defer("cpu_busy")
        if (os.freemem() < 512 * 1024 * 1024) return defer("memory_low")
      }
    }
    const mark = store.db.query("SELECT MAX(updated_at) AS m FROM facts").get().m ?? 0
    save({ last_attempt_at: at })
    maintRunning = (async () => {
      const t0 = Date.now()
      try {
        const r = await runConsolidation(store, { ask: null, at, tz, includeWeeklyReflection: true, force: false, measure: false })
        const summary = {
          ms: Date.now() - t0,
          superseded_duplicates: r.level2.supersededDuplicates,
          stale_threads: r.level2.staleThreadsMarked,
          affects_linked: r.level2.affectsLinked,
          reflection: r.reflection
            ? { skipped: !!r.reflection.skipped, reason: r.reflection.reason ?? null, created: r.reflection.created_count ?? 0, invalidated: r.reflection.invalidated_count ?? 0, week: r.reflection.weekKey ?? r.reflection.week_key ?? null }
            : null,
        }
        save({ last_ok_at: at, fact_mark: mark, failures: 0, next_after: null, last_error: null, last_report: summary, runs: (maintState().runs ?? 0) + 1 })
        return { skipped: false, ...summary }
      } catch (error) {
        const failures = (maintState().failures ?? 0) + 1
        save({ failures, last_error: errorLine(error).slice(0, 300), next_after: at + Math.min(6 * 3600_000, 5 * 60_000 * 2 ** (failures - 1)) })
        return { skipped: false, failed: true, error: errorLine(error).slice(0, 300) }
      }
    })().finally(() => {
      maintRunning = null
    })
    return maintRunning
  }

  /** What the maintenance did last, and whether it is on: for cli.mjs and checks. */
  function companionStatus() {
    return {
      enabled: maintEnabled(),
      followup_policy: store.get("companion.followup_policy") ?? "contextual",
      state: maintState(),
      reflections_active: store.has("reflections") ? store.db.query("SELECT COUNT(*) AS n FROM reflections WHERE status = 'active'").get().n : 0,
      threads_open: store.has("threads") ? store.db.query("SELECT COUNT(*) AS n FROM threads WHERE status IN ('open','in_progress','stale')").get().n : 0,
    }
  }

  async function weeklyReflection({ at = now(), tz = o.timezone ?? DEFAULT_TZ(), weekKey = null, windowDays = 7, force = false, useLlm = false } = {}) {
    return runWeeklyReflection(store, {
      ask: useLlm ? ask : null,
      at,
      tz,
      weekKey,
      windowDays,
      force,
    })
  }

  return {
    options: o,
    store,
    ordered,
    // the Memory model's ask (JSON answers), for explanations the UEG tools make on demand; null when no chat is given
    ask: ask ?? null,
    publishStatus,
    recall,
    recentSummary,
    rag,
    // the second connection: work behind the turn never stands in a recall's way
    ragBackground,
    profile,
    stands,
    refreshCards,
    publishCards,
    withdrawSession,
    withdrawSessions,
    holding,
    withdrawSessionsInSteps,
    clearFile,
    /** A file another program left to be written anew (its erase, on a file too large for it): done from here, now. */
    clearDue: () => void (store.rewriteDue && clearSoon(0)),
    idle,
    /** Whether the file is being written anew on another thread just now: nothing can be written to it. */
    get away() {
      return away !== null
    },
    /** Why reading conversations is paused for the tombstone key (store.pausedReason), or null: for every reply that says
     *  what memory is doing (Claude review on #73, round 29: a lost key paused reading with no sign). */
    readingPaused: () => store.pausedReason(),
    extractOne,
    rebuildEpisodes,
    removed,
    sourced,
    /** UACMC: pin the evidence not pinned yet (bounded); returns the counts by outcome. */
    pinEvidence: (opts) => pinPending(store, db(), opts),
    due: (opts) => sourced(() => due(opts)),
    recoverBacklog,
    resumeQuota,
    metrics: () => store.extractMetrics(),
    withdrawGone,
    neighbours,
    // work that reads conversations, or facts made from them, and writes what comes of it after a wait
    countHabits: () => sourced(() => countHabits()),
    indexAll: (opts) => sourced(() => indexAll(opts)),
    withdrawalsNow,
    // the one admission of every reader and writer of a conversation's words (embedding included)
    admission,
    embedGate,
    rewithhold,
    feedback: () => sourced(() => feedback()),
    sleep: (opts) => sourced(() => sleep(opts)),
    upkeep: () => sourced(() => upkeep()),
    embedPassages: (options) => sourced(() => embedPassages(options)),
    consolidateM3: (opts) => sourced(() => consolidateM3(opts)),
    weeklyReflection: (opts) => sourced(() => weeklyReflection(opts)),
    companionMaintenance: (opts) => sourced(() => companionMaintenance(opts)),
    companionStatus,
    explainReflection: (id) => explainReflection(store, id),
    allowSpecial,
    close() {
      closed = true
      recovery?.close()
      rag?.close()
      ragBackground?.close()
      probe?.close()
      sessions?.close()
      removed.close()
      store.close()
    },
  }
}

export function readJSON(file, fallback) {
  try {
    return JSON.parse(readFileSync(file, "utf8"))
  } catch {
    return fallback
  }
}
