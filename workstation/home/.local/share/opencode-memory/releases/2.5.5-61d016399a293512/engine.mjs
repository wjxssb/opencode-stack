// One memory, used by the server plugin and the command line alike: it reads new conversations once they have been quiet for a
// while, keeps the profile current, and answers searches.

import os from "node:os"
import path from "node:path"
import { existsSync, readFileSync } from "node:fs"
import { open } from "./store.mjs"
import { createRag, readToken } from "./rag.mjs"
import { createRecall, embedMissing, embedChunks } from "./recall.mjs"
import { openSessions, changedSessions, session as sessionMeta, turns as readTurns, lastActivity, gone, activity, hasHumanAfter, runningAssistant, changedAssistants } from "./sessions.mjs"
import { createAsk, judgePick, memoryPick } from "./llm.mjs"
import { day, factView } from "./view.mjs"
import { createJudge } from "./judge.mjs"
import { extractSession, indexTurns } from "./extract.mjs"
import { block, writeCards, consolidate, habitLine, hourHabits } from "./profile.mjs"
import { settle } from "./feedback.mjs"
import { auditContradictions, proposeAliases, quiet } from "./sleep.mjs"
import { createRagWatch, statusOf, writeStatus, STATUS_FILE, PROBE_AFTER_MS } from "./status.mjs"

const H = os.homedir()
/** A failure that is the model provider's (its account, its load), never the session's. */
// Server errors and dropped connections too, in Core's words as well (round 13) (Claude review on #73, round 12: a provider's 15-minute run of 500s struck the first
// user turn of every part due, and three runs had it skipped for good).
export const UNAVAILABLE = /credit balance|insufficient[_ ]?(?:quota|credit|funds)|quota|rate[_ ]?limit|\b429\b|\b50[0234]\b|ServiceUnavailable|Internal Server Error|Bad Gateway|Gateway Timeout|overloaded|ECONNREFUSED|ECONNRESET|ENOTFOUND|socket hang up|fetch failed|response ended unexpectedly|Connection lost while reading|server had an error/i
const PAUSE_MS = 30 * 60_000
/** The judge's own bound (nobody waits for it). */
export const JUDGE_MS = 20_000
/** A model too slow to answer one user turn in time is slow for every session: reading waits this long (Claude review on #73, round 9). */
const SLOW_MS = 10 * 60_000
/** A session failed by timeouts gets one more try after this long, or as soon as another session was read (round 9). */
const RETRY_SLOW_MS = 24 * 3600_000
/**
 * A failure of the moment, never the session's (Claude review on #73, round 8: three of them marked a session failed for good):
 * the model's answer late (MODEL_TIMEOUT), no Location of the plugin open (Core restarting, a go-live), a write that lost a race
 * with an erase (a foreign key). Retried at the next run without counting an attempt.
 */
/** Timeouts in a row after which a session waits as failed: until the user writes there again, another session is read, or a day. */
const MAX_TIMEOUTS = 6
export const temporary = (error) =>
  error?.code === "MODEL_TIMEOUT" ||
  // The deadline's own words too: a failure recorded before this rule kept only its message.
  /no answer within \d+ ms|no Location of the plugin is open/.test(String(error?.message ?? error)) ||
  String(error?.code ?? "") === "SQLITE_CONSTRAINT_FOREIGNKEY" ||
  /FOREIGN KEY constraint failed/.test(String(error?.message ?? error))
/** The session's own problem (an unreadable answer, a write that fails): split, counted, and its turn skipped in the end. */
const ownFault = (error) => !temporary(error) && !UNAVAILABLE.test(String(error?.message ?? error)) && error?.code !== "NO_MEMORY_PIN"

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
  const o = { ...DEFAULTS, ...options }
  const store = open(path.join(o.dataDir, "memory.db"))
  // Two connections: what a request waits for (query embedding, reranking) never queues behind background embedding of
  // passages and facts, which has its own (Codex on #73: a recall waited behind a 20 s background batch).
  // Each made when the daemon's socket (and its token) is there, looked for again at most once a minute: a daemon started
  // after the memory is used from then on (Codex on #73: both stayed null for the server's life). Until then a call fails at
  // once, with no connect attempt, and every caller degrades as when the daemon is down.
  const lazyRag = (name) => {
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
      embed: (...args) => ragWatch.watch("embed", get()?.embed(...args) ?? absent(), { query: args[1] === "query" }),
      rerank: (...args) => ragWatch.watch("rerank", get()?.rerank(...args) ?? absent()),
      close: () => client?.close(),
    }
  }
  // What the TUI's Memory chip reads (status.mjs): every embed and rerank either connection makes.
  const ragWatch = createRagWatch()
  const rag = o.rag === false ? null : lazyRag()
  const ragBackground = o.rag === false ? null : lazyRag("opencode-memory-background")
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
  const recall = createRecall({ store, rag, allowSpecial, judge })
  let sessions = null
  const db = () => (sessions ??= openSessions(o.opencodeDB))

  /** Facts like this one, for reconciling: candidates and disputed ones too, so a pattern seen again gathers its evidence. */
  const neighbours = async (fact) => {
    // Facts only: a conversation's digest (ep:<session>) is no row that evidence could be added to (Codex on #73).
    const found = await recall.search(fact.text, { statuses: ["active", "candidate", "disputed"], limit: 6, deadlineMs: 4000, rerank: false, episodes: false })
    return found.results.filter((row) => row.fact.kind !== "episode" && !String(row.fact.id).startsWith("ep:")).map((row) => ({ id: row.fact.id, text: row.fact.text, recorded_at: row.fact.recorded_at, scope: row.fact.scope, condition: row.fact.condition ?? null, cosine: row.cosine }))
  }

  const profileCache = new Map()
  /** The block for requests (per project), rebuilt when the memory changed: stable otherwise, so the prompt stays cached. */
  function profile(project = null) {
    const stamp = store.db.query("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM facts").get()
    const episodes = store.db.query("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM episodes").get()
    const open = JSON.stringify(allowSpecial())
    // The cards follow the sections the user has open (Claude review on #73, round 2: a section closed stayed on its card until
    // the nightly upkeep). allow_special is set outside the plugin (settings, the database itself), so a change is noticed here,
    // where every request of a top session passes, against what the cards were last written under.
    if (store.get("cards_allow_special") !== open) refreshCards()
    const key = `${stamp.n}:${stamp.u}:${episodes.n}:${episodes.u}:${day(Date.now())}:${store.get("habits_line") ?? ""}:${open}`
    const held = profileCache.get(project)
    const at = Date.now()
    if (held?.key === key && at < held.until) return held
    // Held until the next time a fact shown stops being shown by itself (its TTL, a feeling's three days), not only until
    // the memory changes (Codex on #73: a one-day rule outlived its day in the cache).
    const until =
      store.db
        .query(
          `SELECT MIN(t) AS t FROM (
             SELECT COALESCE(valid_from, recorded_at) + ttl_days * 86400000 AS t FROM facts WHERE status = 'active' AND ttl_days IS NOT NULL
             UNION ALL SELECT COALESCE(valid_from, recorded_at) + ${3 * 86_400_000} FROM facts WHERE status = 'active' AND kind = 'emotion')
           WHERE t > ?`,
        )
        .get(at)?.t ?? Infinity
    const value = { key, until, ...block(store, { allowSpecial: allowSpecial(), habits: store.get("habits_line"), project, at }) }
    profileCache.set(project, value)
    if (profileCache.size > 50) profileCache.delete(profileCache.keys().next().value)
    return value
  }

  function refreshCards() {
    const open = allowSpecial()
    const written = writeCards(store, path.join(o.dataDir, "profile"), { allowSpecial: open, habits: store.get("habits_line") })
    store.set("cards_allow_special", JSON.stringify(open))
    return written
  }

  /** A session deleted in OpenCode: what memory knew only from it goes, from the cards too (Claude review on #73, round 2). */
  function withdrawSession(sessionID) {
    const report = store.withdrawSession(sessionID)
    if (report.withdrawn || report.demoted) refreshCards()
    return report
  }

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
  const UNTIL = (stop) => (stop == null ? {} : { beforeSeq: stop })

  /**
   * Finished assistant messages already read that Core changed since they were put into the cold layer (a row read while it
   * was running, by a reader before this check): their turn is written again as it is now. User turns are read once.
   */
  function rereadAnswers(sessionID, progress) {
    const marks = [progress?.indexed_at, progress?.extracted_at].filter((t) => t != null)
    if (!marks.length || (progress.seq ?? -1) < 0) return 0
    const since = Math.max(...marks)
    const seqs = changedAssistants(db(), sessionID, progress.seq, since)
    if (!seqs.length) return 0
    const from = db().query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user' AND seq < ?").get(sessionID, seqs[0])?.seq ?? -1
    const to = Math.min(progress.seq, db().query("SELECT MIN(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user' AND seq > ?").get(sessionID, seqs.at(-1))?.seq ?? Infinity)
    const again = readTurns(db(), sessionID, from, { assistantChars: Infinity, maxActions: Infinity, beforeSeq: to + 1 }).filter((t) => t.role === "assistant")
    store.dropAssistantTurns(sessionID, from, to)
    indexTurns(store, sessionID, again)
    store.setProgress(sessionID, { indexed_at: Date.now() })
    return again.length
  }

  /** Whether a model may read the user's conversations now: the user's Memory pick (or the one given), and no pause after the
   * model's account said no. */
  const pinned = () => Boolean(o.pick ?? memoryPick()) && Date.now() >= Number(store.get("paused_until") ?? 0)

  /**
   * One session's new turns into memory. A session with memory off (meta off:<session>) is still read: the flag governs what
   * memory shows in that session (profile, recall, action recall), not what is read from it; forgetting is memory_forget's
   * and deleting the session's (Claude review on #73, round 2: behaviour kept, said here).
   */
  async function extractOne(sessionID, { force = false } = {}) {
    if (!ask) throw new Error("no model to read conversations with")
    // No Memory model chosen: nothing is sent and nothing is marked as read (it is read once a model is chosen again).
    if (!pinned()) return null
    // The tombstone key is lost or wrong: what the user erased could not be told from an older conversation, so none is read
    // until the key is back (store.mjs tombstoneSecret; Claude review on #73, round 28). Nothing is marked as read.
    if (store.keyLost) return null
    if (!force && Date.now() < Number(store.get("slow_until") ?? 0)) return null
    const meta = sessionMeta(db(), sessionID)
    if (!meta || meta.parent_id) return null
    const progress = store.progress(sessionID)
    // Never past an assistant step still running: read up to it (Codex on #73).
    const stop = running(sessionID)
    // Uncut: the cold layer keeps every word and every action; the writer's prompt cuts what it shows the model by itself.
    const turns = readTurns(db(), sessionID, progress?.seq ?? -1, { assistantChars: Infinity, maxActions: Infinity, ...UNTIL(stop) })
    if (!turns.some((t) => t.role === "user")) {
      // Only the assistant went on (a long tool finished after the turn was read): into the cold layer, then past it.
      if (turns.length) {
        indexTurns(store, sessionID, turns)
        store.setProgress(sessionID, { seq: turns.at(-1).seq, indexed_at: Date.now() })
      }
      return null
    }
    const last = lastActivity(db(), sessionID)
    // A step still running is no quiet session, however long it has streamed or waited on a tool.
    if (!force && (stop != null || Date.now() - (last.at ?? 0) < o.idleMinutes * 60_000)) return null
    // Resumed after an earlier read: the assistant's last words before the cursor go along as context, so an approval now
    // ("好，就这样") finds the conclusion it approves (Codex on #73). Already in the cold layer; it moves no cursor.
    if ((progress?.seq ?? -1) >= 0 && turns[0]?.role === "user") {
      const from = db().query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user' AND seq <= ?").get(sessionID, progress.seq)?.seq
      const lead = readTurns(db(), sessionID, (from ?? 0) - 1, { assistantChars: Infinity, maxActions: Infinity })
        .filter((t) => t.role === "assistant" && t.seq <= progress.seq)
        .at(-1)
      if (lead) turns.unshift(lead)
    }
    // One reader per session at a time, across the server and the command line (Claude review on #73: two readers wrote
    // near-duplicates); a claim older than CLAIM_MS is a reader that died and is taken over.
    if (!store.claim(sessionID, CLAIM_MS)) return null
    // Read before the claim: another reader may have finished this session in between, and its cursor is the one that counts
    // (Claude review on #73, round 10: the same turns read twice). Left to the next run.
    if ((store.progress(sessionID)?.seq ?? -1) !== (progress?.seq ?? -1)) {
      store.unclaim(sessionID)
      return null
    }
    store.setProgress(sessionID, { status: "running" })
    try {
      const report = await extractSession({
        // Each part read moves the cursor: a later part's failure re-reads only what was not written yet. Progress means the
        // session is readable: its timeouts and attempts start again (Claude review on #73, round 9: a long backlog read part by
        // part on a slow model gained one timeout per run and was stopped part-way).
        onPart: (seq) => store.setProgress(sessionID, { seq, timeouts: 0, attempts: 0 }),
        ownFault,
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
        allowSpecial: allowSpecial(),
        embedNew: () => embedMissing(store, ragBackground, { max: 256 }),
        // What memory already knows that bears on this part of the conversation: its rules, and the facts it calls up.
        known: async (text) => {
          const found = await recall.search(text, { limit: 20, deadlineMs: 5000, episodes: false, hops: true })
          return found.results.map((r) => factView(r.fact))
        },
      })
      // Deleted while its read was waiting for the model: what the read wrote goes, and no progress is left (Codex on #73).
      if (!sessionMeta(db(), sessionID)) {
        store.withdrawSession(sessionID)
        store.unclaim(sessionID)
        return null
      }
      store.setProgress(sessionID, { seq: turns.at(-1).seq, last_at: last.at, extracted_at: Date.now(), status: "done", attempts: 0, error: null, failed_seq: null, failed_at: null, timeouts: 0, poison_seq: null, poison_count: 0 })
      // The model can read in time again: a session failed by timeouts gets one more try (round 9).
      store.set("read_ok_at", Date.now())
      store.log("extract", "session", null, { session: sessionID, ...report })
      store.unclaim(sessionID)
      return report
    } catch (error) {
      store.unclaim(sessionID)
      const message = String(error?.message ?? error)
      // As the parts read left it (onPart resets the counts), not as it was when the read began.
      const held = store.progress(sessionID) ?? {}
      // The model's account, not the session: no credit, a quota, an overloaded or unreachable provider. Nothing is held
      // against the session; all reading pauses for a while (2026-11-30: the Anthropic balance ran out mid-backfill and 93
      // sessions would have been marked failed for good after three attempts).
      if (UNAVAILABLE.test(message)) {
        store.setProgress(sessionID, { status: "pending", error: message.slice(0, 300) })
        store.set("paused_until", Date.now() + PAUSE_MS)
        throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE" })
      }
      // No Location open: every other session would fail the same way, so the run stops here (no pause: Core is back in moments).
      if (/no Location of the plugin is open/.test(message)) {
        store.setProgress(sessionID, { status: "pending", error: message.slice(0, 300) })
        throw Object.assign(error instanceof Error ? error : new Error(message), { code: "MODEL_UNAVAILABLE" })
      }
      if (temporary(error)) {
        // A timeout is the model's, not the session's, but not for ever: a session too big to read in time would cost a call
        // on every run. After MAX_TIMEOUTS it waits as failed (round 8 follow-up) until the user writes there again, another session
        // is read, or a day has passed (round 9; see due()).
        const timeout = error?.code === "MODEL_TIMEOUT"
        const timeouts = (held.timeouts ?? 0) + (timeout ? 1 : 0)
        // One user turn never answered in time, while the model reads other sessions in time between its tries: that turn is
        // the problem, not the model. It counts against the turn (maxAttempts, as for one that breaks the reader) and is cut
        // out a day later; a timeout while nothing else was read in time since the last one stays the model's (Claude review
        // on #73, round 10: such a turn cost a call and a 10-minute stop of all reading again and again).
        let poison = {}
        if (timeout && error?.batchUsers === 1 && error?.poisonSeq != null) {
          const same = held.poison_seq === error.poisonSeq
          const proven = Number(store.get("read_ok_at") ?? 0) > (held.timeout_at ?? 0)
          poison = { poison_seq: error.poisonSeq, poison_count: same ? (held.poison_count ?? 0) + (proven ? 1 : 0) : 1 }
        }
        const stop = timeouts >= MAX_TIMEOUTS || (poison.poison_count ?? 0) >= o.maxAttempts
        store.setProgress(sessionID, {
          status: stop ? "failed" : "pending",
          error: message.slice(0, 300),
          timeouts,
          ...(timeout ? { timeout_at: Date.now() } : {}),
          ...poison,
          ...(stop ? { failed_seq: turns.at(-1).seq, failed_at: Date.now() } : {}),
        })
        // One user turn not answered in time: every other session would time out too, so the run ends here and reading waits a
        // little, as for an unavailable model (Claude review on #73, round 9). Still counted above: a turn too long for the model
        // would otherwise stop all reading at every run.
        if (error?.code === "MODEL_TIMEOUT" && error?.batchUsers === 1) {
          store.set("slow_until", Date.now() + SLOW_MS)
          throw Object.assign(error, { code: "MODEL_UNAVAILABLE" })
        }
        throw error
      }
      const attempts = (held.attempts ?? 0) + 1
      // The user turn that broke the reader, and how often in a row: skipped once it has failed maxAttempts times (round 9).
      const poison = error?.poisonSeq != null ? { poison_seq: error.poisonSeq, poison_count: (held.poison_seq === error.poisonSeq ? (held.poison_count ?? 0) : 0) + 1 } : {}
      const failed = attempts >= o.maxAttempts
      // What the failed read had seen: newer words of the user's read it again (Claude review on #73, round 8).
      store.setProgress(sessionID, { status: failed ? "failed" : "pending", attempts, error: message.slice(0, 300), failed_seq: turns.at(-1).seq, ...(failed ? { failed_at: Date.now() } : {}), ...poison })
      throw error
    }
  }

  /** Sessions with new words of the user's, quiet for long enough (or all of them with `force`); memory off for a session
   *  does not keep it out (see extractOne). */
  function due({ force = false, since = 0 } = {}) {
    const out = []
    for (const meta of changedSessions(db(), since)) {
      let progress = store.progress(meta.id)
      if (progress?.status === "failed" && !force) {
        // Failed for good only until the user writes there again (Claude review on #73, round 8): words after the last turn the
        // failed read had seen give it its attempts back. A failure recorded before failed_seq existed is revived only when it
        // was one of the moment (a timeout, no Location, an erase's race), not a session that broke the reader three times.
        const revive = progress.failed_seq == null ? temporary({ message: progress.error }) : hasHumanAfter(db(), meta.id, progress.failed_seq)
        // Failed by timeouts: the model was slow, not the session wrong. One more try once another session was read since, or a
        // day later (Claude review on #73, round 9: a finished session was otherwise never read in full); one try, not six.
        // Not a turn that was never answered in time while others were (round 10): that one waits for the day and is skipped.
        const stuck = progress.poison_seq != null && (progress.poison_count ?? 0) >= o.maxAttempts
        const slow =
          !revive &&
          !stuck &&
          (progress.timeouts ?? 0) >= MAX_TIMEOUTS &&
          (Number(store.get("read_ok_at") ?? 0) > (progress.failed_at ?? 0) || Date.now() - (progress.failed_at ?? 0) >= RETRY_SLOW_MS)
        // Failed by one user turn that broke the reader maxAttempts times: a day later the rest is read, that turn skipped without
        // another call (round 9: the cursor stayed behind it until the user wrote there again).
        const poisoned = !revive && stuck && Date.now() - (progress.failed_at ?? 0) >= RETRY_SLOW_MS
        if (!revive && !slow && !poisoned) continue
        store.setProgress(meta.id, { status: "pending", attempts: 0, failed_seq: null, failed_at: null, timeouts: revive ? 0 : MAX_TIMEOUTS - 1 })
        progress = store.progress(meta.id)
      }
      // Answers read before Core finished them are read again as they are now (Codex on #73).
      if (rereadAnswers(meta.id, progress)) progress = store.progress(meta.id)
      const last = lastActivity(db(), meta.id)
      if ((last.seq ?? -1) <= (progress?.seq ?? -1)) continue
      // A step still running is no quiet session (Codex on #73), unless it has not moved for ABANDONED_MS.
      const stop = running(meta.id)
      if (!force && (stop != null || Date.now() - (last.at ?? 0) < o.idleMinutes * 60_000)) continue
      // Nothing of the user's since: noted as read, never sent to the model.
      if (!hasHumanAfter(db(), meta.id, progress?.seq ?? -1)) {
        // Nothing new of the user's: what the assistant added to a session already read still goes into the cold layer
        // before the cursor moves past it (Codex on #73); a session never read (no user words at all) is only noted. Never
        // past a step still running.
        const upTo = stop == null ? last.seq : Math.min(last.seq, stop - 1)
        if (upTo <= (progress?.seq ?? -1)) continue
        if (progress?.status === "done") {
          const added = readTurns(db(), meta.id, progress.seq, { assistantChars: Infinity, maxActions: Infinity, ...UNTIL(stop) })
          if (added.length) indexTurns(store, meta.id, added)
        }
        store.setProgress(meta.id, { seq: upTo, last_at: last.at, status: progress?.status === "done" ? "done" : "skipped", ...(progress?.status === "done" ? { indexed_at: Date.now() } : {}) })
        continue
      }
      out.push(meta.id)
    }
    return out
  }

  /** Sessions deleted from OpenCode: what memory knew only from them goes. */
  function withdrawGone() {
    const known = store.db.query("SELECT session_id FROM progress UNION SELECT session_id FROM evidence UNION SELECT session_id FROM chunks UNION SELECT session_id FROM episodes").all().map((r) => r.session_id)
    let withdrawn = 0
    const deleted = gone(db(), known)
    // Many at once scrub the file once, and the cards are written again once (Claude review on #73, round 2).
    for (const sessionID of deleted) {
      const r = store.withdrawSession(sessionID, "deletion", { scrub: false })
      withdrawn += r.withdrawn + (r.demoted ?? 0)
    }
    if (deleted.length) store.scrub()
    if (withdrawn) refreshCards()
    return withdrawn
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
      const all = readTurns(db(), meta.id, -1, { assistantChars: Infinity, maxActions: Infinity })
      if (!all.some((t) => t.role === "user")) continue
      indexTurns(store, meta.id, all)
      sessions++
    }
    return { sessions, vectors: await embedChunks(store, ragBackground) }
  }

  async function upkeep() {
    const report = consolidate(store)
    countHabits()
    report.vectors = await embedMissing(store, ragBackground)
    report.passage_vectors = await embedChunks(store, ragBackground)
    refreshCards()
    // The cold layer's full-text index merged once a night whatever its size: an erase merges it only while it is small
    // (store.scrub).
    store.scrub({ heavy: true })
    store.set("upkeep_at", Date.now())
    return report
  }

  /**
   * Writes the chip's status file (status.mjs); an embed probe first when no embedding was asked for in five minutes, on the
   * background connection so it never waits in front of a recall. Never throws: the chip reads a missing write as silence.
   */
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
        if (ragBackground && (!last || now - last.at > PROBE_AFTER_MS)) await ragBackground.embed(["memory status"], "query", 3000).catch(() => {})
        if (closed) return null
        const value = statusOf({ store, pick: (typeof o.pick === "function" ? o.pick() : o.pick) ?? memoryPick(), seen: ragWatch.seen, paused: store.pausedReason() })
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

  return {
    options: o,
    store,
    publishStatus,
    recall,
    rag,
    profile,
    refreshCards,
    withdrawSession,
    /** Why reading conversations is paused for the tombstone key (store.pausedReason), or null: for every reply that says
     *  what memory is doing (Claude review on #73, round 29: a lost key paused reading with no sign). */
    readingPaused: () => store.pausedReason(),
    extractOne,
    due,
    withdrawGone,
    neighbours,
    countHabits,
    indexAll,
    feedback,
    sleep,
    upkeep,
    allowSpecial,
    close() {
      closed = true
      rag?.close()
      ragBackground?.close()
      sessions?.close()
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
