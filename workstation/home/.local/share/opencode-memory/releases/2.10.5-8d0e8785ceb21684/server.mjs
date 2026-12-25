// OpenCode Memory v2 (2026-11-30). The user: "记忆系统不好用 … 不只是工作上的记忆，还有用户个人画像、情绪画像、习惯画像、类型画像
// … 能够做更全面的 chat … 准确率非常低，召回率也不准确 … 借鉴 Claude 或者 Codex 的记忆模式 … 召回快、准、占用小".
//
// - Every request of a top session carries the user's profile and the last week's conversations (<user_memory>, some 700 + 150
//   tokens, the same text until the memory changes, so the prompt stays cached).
// - Each new message of the user's brings, unasked, the few facts that answer it well enough (reranked, above a threshold), as
//   request-only data, never as part of the conversation.
// - memory_search, conversation_search, recent_chats find more; memory_remember and memory_forget change it on the user's word.
// - Conversations are read into memory once they have been quiet for a while (engine.mjs), by the user's Memory pick.
//
// Setup runs once per Location; the worker that reads conversations is one for the whole server (a shared object), so that it
// does not run once per folder.

import { Database } from "bun:sqlite"
import { createMemory, DEFAULTS } from "./engine.mjs"
import { AsyncLocalStorage } from "node:async_hooks"
import { hostNotice, userText, ATTACHMENT, isolatedReads, limitedRules } from "./sessions.mjs"
import { projectOf, quoteBacks } from "./extract.mjs"
import { canonicalProject, scopesOf, inferProject, callPaths } from "./scope.mjs"
import { day, factView, localTime, wallClock } from "./view.mjs"
import { recordInjected } from "./feedback.mjs"
import { guiProcedure, guiScope } from "./gui-procedure.mjs"
import { cuProcedure, procedureKind } from "./cu-procedure.mjs"
import { recallForAction, stopMessage, noteText, createAcknowledgements, createTold, WATCHED } from "./action.mjs"
import { createWorkingView } from "./working.mjs"
import { STATUS_EVERY_MS } from "./status.mjs"
import { asksRecentOverview, isChatAgent } from "./companion.mjs"
import { recordFollowupDelivery } from "./followup.mjs"
import { readerFor } from "./access.mjs"
import { PLAN_SCHEMA, runPlan } from "./query.mjs"
import { assertWritableInTest, testGuardOn } from "./guard.mjs"
import { createEraseApart } from "./erase-apart.mjs"
import { answerMark, answerOf, coreReaders, inventoryReceipts, recoverForget, resolveWorking, runForget } from "./forget-plan.mjs"
import { catchUpWithdrawn, purgeErased, CORE_NOTICES } from "./purge.mjs"
import { randomUUID, createHash } from "node:crypto"
import { GIVE_UP_MS, RETRY_MS, WAIT_MS, behind, createReady, fileBusy, kept, receipt, receiptOf, beforeHandover, told as toldAnyway, within } from "./ready.mjs"
import { awaited, freely, sourceRemoved, unhurried } from "./removed.mjs"
import { separateValues } from "./split.mjs"
import { CORE_ORIGIN, notCaughtUp, processStart } from "./store.mjs"
import { advanceWatchesPaged, applyRereadsPaged, copiesIn, flushWithdrawals, forkCopiesOf, holdsLine, publishPaged, saidIn, undelivered } from "./withdraw.mjs"
import { flushPins } from "./pin-sync.mjs"
import { flushRelations, pullRelations } from "./relation-sync.mjs"
import { createChangeFollower, createElementNotes, createOrientation, registerUegTools } from "./ueg-tools.mjs"
import { createFinder } from "./find.mjs"
import { atWork, createWorkContext } from "./orchestrate.mjs"
import { appendFileSync, mkdirSync as makeDir, renameSync as moveFile, statSync } from "node:fs"
import os from "node:os"
import nodePath from "node:path"

const SOURCE = CORE_ORIGIN
const WORK_SOURCE = "opencode.workspace"
const SHARED = Symbol.for("opencode.memory.v2")
const TICK_MS = 5 * 60_000
// how often, at most, Memory takes stock of Core's view of every conversation it reads from, when Core changed (112a 1)
const VIEWS_MS = 60_000
/**
 * How long the first request of a message waits for what memory finds by itself: until the search is over (it takes 350 to 650 ms
 * on a quiet machine, its own limit is 900). With 300 ms, two of 102 finds came with the first request, 64 later in the turn and 36
 * never, their turn having one step (16 days to 2026-12-22). A judge still at work then is not waited for.
 */
const RECALL_WAIT_MS = 1_000
const UPKEEP_MS = 24 * 3600_000

// A skill attached to a turn rides in it as a "<skill_content …>" text before the user's words (Core): it is no word of the
// user's, and filled the recall query (Claude review on #73, round 20).
const SKILL = /<skill_content\b[\s\S]*?(?:<\/skill_content>|$)\s*/g
// The TUI's attachment labels are no words of the user's either (ATTACHMENT, sessions.mjs; Claude review on #73, round 22).
const textOf = (value) => {
  if (typeof value === "string") return value.replace(SKILL, "").replace(ATTACHMENT, "")
  if (Array.isArray(value)) return value.map(textOf).filter(Boolean).join("\n")
  if (!value || typeof value !== "object") return ""
  if (value.type && !["text", "user"].includes(value.type) && !value.role) return ""
  return textOf(value.text ?? value.content ?? value.parts ?? value.prompt)
}

/** Core's own messages: it marks them `opencode.synthetic` (session/runner/to-llm-message.ts), never `synthetic` (Claude review
 *  on #73, round 19: a goal run's per-turn notice was recalled for as the user's latest message, a model call each turn). */
const synthetic = (m) => m?.metadata?.["opencode.synthetic"] === true || m?.metadata?.synthetic === true
/**
 * What the user typed for a message: a command's turn stores the instructions it expanded into as its text, the user's words
 * being its arguments (`opencode.command`, `opencode.command.arguments`), or the command itself when they typed none; as
 * Core's Command.typed reads them (Claude review on #73, round 20: /review's instructions were the recall query).
 */
const typed = (m) => {
  const name = m?.metadata?.["opencode.command"]
  if (typeof name !== "string" || !name) return textOf(m)
  const words = m.metadata["opencode.command.arguments"]
  return typeof words === "string" && words.trim() ? words.trim() : `/${name}`
}
/** A user message of the user's own: not Core's notice, and with words of the user's (a turn of only an attached skill or
 *  an image is no question to recall for: Claude review on #73, round 21, it became the recall key while the query was the
 *  previous message, a fresh recall for the old question). */
/** What the user is told when a message went whole (withdraw.mjs accounted; DELETION.md limit 22). */
const WHOLE_NOTE = "Part of a message was to be taken back, but which part could not be told: the memory's quote did not hold all it said, or the message had been changed by another withdrawal at the same words before Memory could hand it on. The whole message was taken back from the conversation instead, the words the user had kept in it too. Memory still holds what the user kept. Tell the user so."
const own = (m) => m?.role === "user" && !synthetic(m) && !hostNotice(typed(m)) && Boolean(typed(m).trim())
/** The user's own messages in a request, latest first: user messages that are not Core's notices. */
export function userTexts(messages) {
  return (Array.isArray(messages) ? messages : [])
    .filter(own)
    .map((m) => typed(m).trim())
    .filter(Boolean)
    .reverse()
}
/** The user's latest own words in a request. */
export const latestUserText = (messages) => userTexts(messages)[0] ?? ""

/** The panel tab in front, as the workbench tells it in a request. */
const frontTab = (entries) => (entries ?? []).find((e) => e?.source === "opencode.workbench")?.value?.glance?.in_front
/** Where the user is: the project (the session's folder, or `project` when it was read from what the session works on, with
 *  the `scopes` its facts are kept under), the panel tab in front, what they said just before. */
export function setting({ directory, entries, previous, project: given, scopes }) {
  const front = frontTab(entries)
  const project = given ?? projectOf(directory) ?? undefined
  return {
    ...(project ? { project, scopes: scopes?.length ? scopes : [`repo:${project}`] } : {}),
    ...(front?.title ? { tab: `${front.title}${front.page ? ` p${front.page}` : ""}` } : {}),
    ...(previous ? { previous } : {}),
  }
}

/**
 * One memory for the whole server. Every Location that loads the plugin lends its model callback; calls go through the one
 * registered last that is still there (a closed Location's callback is refused by Core: Codex on #73).
 */
function shared(options, chat, withdrawal) {
  const existing = globalThis[SHARED]
  if (existing) {
    // A second Location may share this worker only when its session evidence and memory belong to the same authority.
    const active = existing.memory.options
    const file = (opts) => nodePath.resolve(opts.dbPath ?? nodePath.join(opts.dataDir ?? DEFAULTS.dataDir, "memory.db"))
    if (file(options) !== file(active) || nodePath.resolve(options.opencodeDB ?? DEFAULTS.opencodeDB) !== nodePath.resolve(active.opencodeDB))
      throw new Error("Memory authority differs from the database and sessions already bound to this Core process")
    existing.users++
    existing.chats.set(chat, withdrawal)
    return existing
  }
  const chats = new Map([[chat, withdrawal]])
  // One gate for this process. What was removed from Core's database shuts it, by that alone (removed.mjs): so every program that
  // has the file keeps its own, and none depends on being told by another. While it is shut nothing Memory has ready is kept for
  // later, and no write waits long for whoever has the file (the wait holds every request of this process).
  const gate = createReady({
    waitMs: options.readyWaitMs, retryMs: options.readyRetryMs, giveUpMs: options.readyGiveUpMs,
    removed: () => memory.removed(),
    standing: () => memory.store.standing(),
    turned: (open, word) => {
      if (state.stopped) return
      state.recalled.clear()
      memory.store.patience(open ? undefined : (options.openBusyMs ?? OPEN_BUSY_MS))
      if (open) said(word)
      // The initial heartbeat can predate catch-up. Recheck once when the host first admits
      // work, after that heartbeat settles, without delaying a user request or opening a gate.
      if (open && firstStatus) {
        const initial = firstStatus
        firstStatus = null
        void initial.then(() => memory.publishStatus())
      }
    },
  })
  const viaLive = (body, signal, hold) => {
    const live = [...chats.keys()].at(-1)
    if (!live) return Promise.reject(new Error("no Location of the plugin is open"))
    if (!gate.open) return Promise.reject(new Error("Memory is not ready: nothing of it goes to a model yet"))
    return live(body, signal, hold)
  }
  // a request's `hold` is checked by Core at its hand-off (withdrawal.chat, Session.handOff)
  viaLive.honorsReady = true
  viaLive.hasModel = (ref) => [...chats.keys()].at(-1)?.hasModel(ref) ?? false
  const unscreened = () => Object.assign(new Error("no open Location of Core screens this: nothing goes on unscreened"), { code: "WITHDRAWN", fenced: true })
  // The withdrawal domain of the Location that answers now: null for a Core with none (it withholds nothing: there is nothing to
  // screen and no view to move); no Location open at all (the last one closed under background work): nothing can be told, and
  // nothing goes on (128a 2)
  const domainNow = () => {
    if (!chats.size) throw unscreened()
    return [...chats.values()].at(-1) ?? null
  }
  // A conversation read for its facts goes to a model like any request: as Core would hand it out now, without what the user
  // took back (2026-12-13: an erased name was sent again 15 s later, out of other conversations that had repeated it).
  // Without a Core that screens (the last Location closed under background work, or one that cannot), nothing is screened as
  // given: the work is given up, to be done again (WITHDRAWN), never let through unscreened (128a 2)
  const screen = async (sessionID, values, only, of) => {
    const domain = domainNow()
    if (domain === null) return values
    if (typeof domain.screen !== "function") throw unscreened()
    return of ? domain.screen(sessionID, values, only, of) : domain.screen(sessionID, values, only)
  }
  // Before Memory's file is written anew on another thread the gate is shut, and it opens when all that is to be out of the file
  // is out again (setup: catchUp), not when the worker ends: what was deleted or erased meanwhile could not be written.
  const hold = () => gate.shut()
  // the file is told under which of Core's words this program has caught up: for who only reads it (mcp.mjs). A write that fails is
  // made again with the next upkeep.
  const said = (word) => {
    try {
      memory.store.caughtUp(word)
    } catch {}
  }
  // a write waits for another program less long than a request may wait for Memory
  const patientMs = options.patientMs ?? Math.floor(((options.readyWaitMs ?? WAIT_MS) * 2) / 3)
  // Nobody has caught up on this file as far as this program knows (it may be an older Memory's, or put back from a copy): who only
  // reads it (mcp.mjs) waits for a program that has, from before this one opens it. A file that is another's just now: come back
  // later (setup).
  notCaughtUp(options.dbPath ?? nodePath.join(options.dataDir ?? DEFAULTS.dataDir, "memory.db"), { busyMs: options.openBusyMs ?? OPEN_BUSY_MS })
  // Core's stamp of what it withholds of a conversation: its passages are made again when it changes (84a 2)
  const stamp = async (sessionID, only) => {
    // no Location open: no view of Core's can be told, and none is taken as empty (128a 2)
    const domain = domainNow()
    if (domain === null) return ""
    return typeof domain.stamp === "function" ? domain.stamp(sessionID, only) : undefined
  }
  // a commit of Memory's made inside Core's own write transaction, only while Core's stamps are those given (116a); a Core without
  // it: nothing is committed (undefined: purge.mjs underViews refuses, the work stays pending; 117a 4)
  const stable = async (stamps, commit, only) => {
    if (!chats.size) return undefined
    const domain = [...chats.values()].at(-1) ?? null
    // a Core with no withdrawals: no view of it can move, the commit stands as it is
    if (domain === null) {
      if (Object.values(stamps).some((v) => v !== "")) return { held: false }
      try {
        return { held: true, value: commit() }
      } catch (error) {
        return { held: true, error }
      }
    }
    return typeof domain.stable === "function" ? domain.stable(stamps, commit, only) : undefined
  }
  // what Memory queues for Core, written as Core records a withdrawal (Core's withdrawal.withdrawing; 132a 2, 133a 2): no Location
  // open, nothing can be ordered with Core's hand-offs and nothing is written (given up, to be done again); a Core without
  // withdrawals (null) or without withdrawing (an older one) hands off nothing under a hold (chat), and it is written as it is
  const withdrawing = async (commit) => {
    const domain = domainNow()
    return typeof domain?.withdrawing === "function" ? domain.withdrawing(commit) : commit()
  }
  const memory = createMemory({ ...options, chat: viaLive, recoveryAvailable: () => gate.open && chats.size > 0, screen, stamp, stable, hold, withdrawing, openBusyMs: options.openBusyMs ?? OPEN_BUSY_MS, patientMs })
  try {
    // until the gate opens (`turned`), no write waits long for another program that has the file
    memory.store.patience(options.openBusyMs ?? OPEN_BUSY_MS)
  } catch (error) {
    memory.close()
    throw error
  }
  const state = { memory, gate, working: createWorkingView(), users: 1, chats, senders: new Map(), running: null, timers: [], recalled: new Map(), reviews: new Map(), asked: new Map(), roots: new Map(), projects: new Map(), atWork: new Set(), stopped: false, lastRequestAt: 0,
    // this Memory: whose a forget's receipt is (store.ownerGone; 264a 1)
    owner: { pid: process.pid, instance: randomUUID(), start: processStart(process.pid) } }

  // A withdrawal made in Core (a row new or changed, whoever made it): what this file holds of its words is taken out at the next
  // pass, not at the next start or `erase --apply`; that is also how a passage written from a screen taken a moment before such a
  // withdrawal, by another process, goes (81a 4). Until then Core withholds it from every model, Memory's answers included.
  let caught = null, coreRO = null, viewsAt = { version: null, at: 0 }
  // one catch-up at a time, whoever asks (a pass, the view timer, a purge): each judges from what the one before wrote
  const oneAtATime = (fn) => {
    const run = (state.catching ?? Promise.resolve()).then(fn, fn)
    state.catching = run.catch(() => {})
    return run
  }
  state.oneCatchUp = oneAtATime
  const catchUp = () => oneAtATime(catchUpNow)
  // A partial erase can remove a sibling quote's pin after the view timer
  // already ran. Recheck the committed view after delivery without waiting for
  // the next minute tick or holding the withdrawal transaction open.
  state.afterErase = () => oneAtATime(() => catchUpNow(true))
  const catchUpNow = async (repair = false) => {
    const domain = [...chats.values()].at(-1)
    if (typeof domain?.screen !== "function" || typeof memory.withdrawalsNow !== "function") return
    try {
      const now = memory.withdrawalsNow()
      // a pass not finished (pending) is gone on with whatever the set is now (90a 4)
      coreRO ??= new Database(memory.options.opencodeDB, { readonly: true })
      // Core changed since the views were last taken stock of, a while ago: a conversation's view may follow a recall or a plugin
      // source recorded meanwhile, with no withdrawal new (112a 1)
      const version = coreRO.query("PRAGMA data_version").get()?.data_version ?? null
      const views = repair === true || (version !== viewsAt.version && Date.now() - viewsAt.at >= (options.viewsMs ?? VIEWS_MS / 2))
      if (now !== caught || views || memory.store.catchUpPending?.().length || memory.store.rereadsUnscreened?.().length) {
        const behind = await catchUpWithdrawn(memory.store, coreRO, { screen, stamp, stable }, { views })
        if (views) viewsAt = { version, at: Date.now() }
        caught = now
        if (behind.facts) memory.refreshCards()
      }
      // the passages of every conversation whose withdrawals in Core are not those they were made under (82a 4, 5)
      await memory.rewithhold?.()
    } catch (error) {
      console.error("memory: what Core took back was not taken out of the file yet; tried again at the next pass:", String(error?.message ?? error).slice(0, 200))
    }
  }
  const runDue = async (force = false) => {
    if (state.running || state.stopped) return state.running
    state.running = (async () => {
      try {
        if (!(await gate.ready())) return
        if (gate.open) said(gate.word)
        memory.clearDue()
        memory.withdrawGone()
        // re-reads a forget asked for that waited on a reader of the session (store.applyRereads), a few at a time (271a 3)
        await advanceWatchesPaged(memory.store)
        await applyRereadsPaged(memory.store)
        await catchUp()
        for (const sessionID of await memory.due({ force })) {
          if (state.stopped || !gate.open) break
          try {
            await memory.extractOne(sessionID, { force })
          } catch (error) {
            // The model's account said no: the rest waits for the pause, not one failure each.
            // A timeout too (Claude review on #73, round 10): the model may still be working on the abandoned call, and every
            // further one would only pile up on it.
            if (error?.code === "MODEL_UNAVAILABLE" || error?.code === "MODEL_TIMEOUT") break
          }
        }
        // summaries cleared for part of what they said, written anew from all of their conversation (121a 2, 3)
        if (!state.stopped && gate.open) await memory.rebuildEpisodes?.().catch(() => {})
        await catchUp()
        if (state.stopped) return
        // what was just learnt is in the one registry before anyone asks for it, not with the next message
        void [...state.senders.values()].at(-1)?.()
        memory.feedback()
        if (!state.stopped && !(await memory.sleep()) && Date.now() - Number(memory.store.get("upkeep_at") ?? 0) > UPKEEP_MS) await memory.upkeep()
        if (!state.stopped) await memory.embedPassages()
        // M3: consolidation and the weekly reflection (no model call), when due and the user has been idle (engine.mjs).
        if (!state.stopped) await memory.companionMaintenance({ idleMs: Date.now() - (state.lastRequestAt ?? 0), force })
      } catch (error) {
        // A run cut short by shutdown (its database closed under it) is no fault; anything else is logged, never thrown at a
        // timer that discards it (Codex on #73: an unhandled rejection at teardown).
        if (!state.stopped && !sourceRemoved(error)) console.error("memory: background run failed:", String(error?.message ?? error).slice(0, 300))
      } finally {
        state.running = null
      }
    })()
    return state.running
  }
  state.runDue = runDue
  // A quiet minute after start, then every five: reads what became quiet, never during a burst of the user's own work.
  state.timers.push(setTimeout(() => void runDue(), options.firstRunMs ?? 60_000))
  state.timers.push(setInterval(() => void runDue(), options.tickMs ?? TICK_MS))
  // Core's views taken stock of on their own clock, a pass of reading going on or not: a view changed by a recall or a plugin source
  // (no withdrawal new) is judged within about VIEWS_MS of the change once a catch-up already going on has finished (113a 4,
  // 114a 5: one catch-up at a time, a long one is not cut short). That bound is on Memory's own copy only: what Core withholds it
  // withholds from every model at the moment it hands anything out, Memory's answers and its own requests included.
  state.timers.push(setInterval(() => void (!state.stopped && catchUp()), options.viewsMs ?? VIEWS_MS / 2))
  // The TUI's Memory chip (status.mjs): at once, then every minute.
  let firstStatus = memory.publishStatus()
  if (options.localModelRecovery !== true) firstStatus = null
  state.timers.push(setInterval(() => void memory.publishStatus(), STATUS_EVERY_MS))
  for (const timer of state.timers) timer.unref?.()
  globalThis[SHARED] = state
  return state
}

/** The last Location out stops the background work, waits for a run in progress to end (at most DRAIN_MS: a model answer
 *  it waits for is not waited out), then closes the memory (Codex on #73: closing under a running extraction). */
async function release(state, chat) {
  state.chats.delete(chat)
  state.senders.delete(chat)
  if (--state.users > 0) return
  state.stopped = true
  state.gate.stop()
  for (const timer of state.timers) clearTimeout(timer)
  delete globalThis[SHARED]
  if (state.running) await Promise.race([state.running.catch(() => {}), new Promise((r) => setTimeout(r, DRAIN_MS).unref?.())])
  // a forget being worked out ends first (its transaction is written whole or not at all), then its worker
  if (state.forgets) await Promise.race([state.forgets, new Promise((r) => setTimeout(r, state.drainMs ?? DRAIN_MS).unref?.())])
  clearTimeout(state.cardsTimer)
  try {
    const stopped = state.apart?.close({ permanent: true })
    if (stopped) await Promise.race([stopped, new Promise((r) => setTimeout(r, state.drainMs ?? DRAIN_MS).unref?.())])
  } catch {}
  // a forget whose worker was ended just now is answered before the file is closed: its receipt stays for the next start (263a 3)
  if (state.forgets) await Promise.race([state.forgets, new Promise((r) => setTimeout(r, state.drainMs ?? DRAIN_MS).unref?.())])
  try {
    state.memory.close()
  } catch {}
}
const DRAIN_MS = 10_000
/** How often forgets' receipts are taken stock of (inventory). */
const RECEIPTS_MS = 60_000
/** The most ids one memory_forget call names, and the longest id (258a 2): what the request thread handles is bounded. */
const IDS_MAX = 64
const ID_CHARS = 256
/** How long opening Memory's file may hold this process for another that is writing it; then setup comes back later. */
const OPEN_BUSY_MS = 250

// `seen(candidate)`: whether the reader may be shown a pending correction itself (store.pendingShown).
// `reader` (access.mjs): the request's reader, for the correction waiting to replace the fact, shown only when the reader may
// see the correction itself; without one (a list's map index included) no pending correction is named.
const brief = (row, reader) => factView(row.fact, typeof reader?.pending === "function" ? reader.pending(row.fact) : null)
// What a search hands the agent (2026-12-03, the first day of live use: a conversation search returned 16 passages of which 13 had
// relevance 0, some 8,700 characters that said nothing; a memory search returned eight facts all at 0). The reranker's score is how
// well a hit answers the query: hits at or over STRONG are given; when none is, the two nearest over WEAK are given short and
// marked weak, with a note that nothing answers the query well; under WEAK nothing is given at all. Without the reranker's
// scores (it did not answer) nothing can be judged: the best few by words and meaning are given, and the result says so.
export const STRONG = 0.25
export const WEAK = 0.03
const WEAK_MOST = 2
const WEAK_CHARS = 300
export function sifted(rows, { reranked, limit, unranked = 5 }) {
  if (!reranked) return { rows: rows.slice(0, Math.min(limit, unranked)), weak: false, note: rows.length ? "ranked by words and meaning only (the reranker did not answer): judge each hit yourself" : "nothing matches these words" }
  const strong = rows.filter((row) => row.relevance >= STRONG).slice(0, limit)
  if (strong.length) return { rows: strong, weak: false }
  const weak = rows.filter((row) => row.relevance >= WEAK).slice(0, WEAK_MOST)
  return weak.length
    ? { rows: weak, weak: true, note: "nothing answers the query well; these are only the nearest and may be about something else. Other words (a name, a file name, a date range) may find it." }
    : { rows: [], weak: false, note: "nothing matches: no earlier conversation or fact is about this, as far as these words go. Other words (a name, a file name, a date range) may find it." }
}
/** A passage of a conversation as the tools show it: where, when, who, the words. The conversation's title only where the
 *  request's reader may be shown its summary under the sections open now (Claude review on #73, round 2: "抑郁症用药复诊"
 *  beside a passage). */
const passage = (row, reader) => ({
  session: row.chunk.session_id,
  title: (() => {
    const e = globalThis[SHARED]?.memory.store.episode(row.chunk.session_id)
    return e?.title && reader.summary(e) ? e.title : null
  })(),
  at: wallClock(row.chunk.at),
  who: row.chunk.role === "user" ? "user" : "assistant",
  relevance: Math.round(row.relevance * 100) / 100,
  text: row.chunk.text.length > 700 ? row.chunk.text.slice(0, 700) + "…" : row.chunk.text,
})
/** A passage that only came nearest: shorter, and said to be weak. */
const weakPassage = (row, reader) => {
  const view = passage(row, reader)
  return { ...view, match: "weak", text: view.text.length > WEAK_CHARS ? view.text.slice(0, WEAK_CHARS) + "…" : view.text }
}
/** Words that tie what is said to the project at hand. */
const PROJECT_WORDS = /(?:这个|本|该|此)(?:项目|仓库|工程|repo)|\bthis (?:project|repo(?:sitory)?|codebase)\b|\bin this repo\b/i
/** `handed`: the conversations what is told here was said in, for the host alone (store.originsOf). */
const result = (title, value, from = null, known = null) => {
  // `known`: worked out already, where what is told was made (memory_forget: in its worker, bounded; 260a 2)
  let sources = known ?? []
  if (!known) try { sources = globalThis[SHARED]?.memory.store.originsOf(from ?? value) ?? [] } catch { /* told without them */ }
  return { title, output: value, content: JSON.stringify(value), metadata: { memory_origin: true, ...(sources.length ? { handed: { sources } } : {}) } }
}
const refuse = (message, code = "invalid_arguments") =>
  Object.assign(new Error(message), { metadata: { failure: { kind: code === "invalid_arguments" ? "invalid_arguments" : "refused_policy", code } } })
const range = (input) => ({ since: localTime(input.since), until: localTime(input.until, { end: true }) })
// Whether a quote backs a fact: the rule is extraction's too (extract.mjs).
export { quoteBacks }

/** One prompt for every session (chat and build are one, the user 2026-12-08: "做一个通的 prompt 通用的"): how to talk and
 *  how to use memory, whatever the turn is. It and the host's whole system prompt are the same on every request (a stable prefix). */
const GENERAL_PROMPT =
  "你是用户的通用助手：聊天时自然、简洁；要动手做事时照常使用全部工具，并遵守工程规范。回忆过去的事时，只以用户原话和可靠的记忆证据作答。记录缺失就如实说明；记忆是当时的记录：用户现在说的与记录不同，就是变了，以现在说的为准，照做。记录之间互相冲突或标记待确认时说明不确定，不选择其中一方当作事实。区分用户明确表达的情绪和观察。用户本轮没有提到的私人事项不要主动追问，除非收到适度跟进线索。"

/** Every request's route, one row (session, message, spec, memory, why, sizes; never the words): what code decided can be read
 *  back and a misroute found. Kept to about 2 MB (one older file); a failure to write never touches the request. */
const ROUTE_LOG = nodePath.join(process.env.XDG_STATE_HOME || nodePath.join(os.homedir(), ".local/state"), "opencode-memory/routes.jsonl")
function noteRoute(file, row) {
  if (!file) return
  try {
    assertWritableInTest(file, "route log")
    makeDir(nodePath.dirname(file), { recursive: true, mode: 0o700 })
    try {
      if (statSync(file).size > 1_000_000) moveFile(file, file + ".1")
    } catch {}
    appendFileSync(file, JSON.stringify(row) + "\n", { mode: 0o600 })
  } catch {}
}
const chars = (list) => (Array.isArray(list) ? list.reduce((n, x) => n + String(typeof x === "string" ? x : x?.text ?? "").length, 0) : 0)

export default {
  id: SOURCE,
  /**
   * Another OpenCode may have Memory's file just now (it writes it anew after an erase, for as long as that takes): opening it
   * would hold this whole process. Then this host goes on without Memory, and it is set up as soon as the file is free
   * (12-14 review 20).
   */
  async setup(ctx) {
    try {
      return await boot(ctx)
    } catch (error) {
      if (!fileBusy(error)) throw error
    }
    let gone = false, dispose = null
    const every = ctx.options?.readyRetryMs ?? RETRY_MS
    void (async () => {
      for (let tries = 1; !gone; tries++) {
        await new Promise((r) => setTimeout(r, Math.min(every, 500 * tries)))
        if (gone) return
        try {
          dispose = await boot(ctx)
          if (gone) await dispose()
          return
        } catch (error) {
          if (!fileBusy(error)) return void console.error("memory: not set up:", String(error?.message ?? error).slice(0, 200))
        }
      }
    })()
    return async () => {
      gone = true
      await dispose?.()
    }
  },
}

async function boot(ctx) {
  const options = ctx.options || {}
  // A prompt with a `hold` goes through Core's withdrawal.chat, which checks it at the request's very hand-off, with no withdrawal
  // recorded until it has gone (130a 2, 131a 4); a Core with a withdrawal domain but without that sends none. A Core with no
  // withdrawals at all holds nothing back: the hold (Memory's own admissions) is checked right before the call.
  const chat = (body, signal, hold) =>
    !hold
      ? ctx.generate.chat(body, { signal })
      : typeof ctx.withdrawal?.chat === "function"
        ? ctx.withdrawal.chat(body, { stamps: hold.stamps, admit: hold.admit }, { signal })
        : !ctx.withdrawal
          ? hold.check().then(() => ctx.generate.chat(body, { signal }))
          : Promise.reject(Object.assign(new Error("this Core cannot hold a request at its hand-off: nothing is sent"), { code: "UNFENCED", fenced: true }))
  chat.hasModel = async (ref) => {
    const models = await ctx.model?.list()
    return models?.data?.some((m) => m.providerID === ref.providerID && m.id === ref.id) === true
  }
  const state = shared(options, chat, ctx.withdrawal)
  const undo = []
  try {
    return await plug(ctx, options, chat, state, undo)
  } catch (error) {
    for (const c of undo) {
      try {
        await c?.dispose?.()
      } catch {}
    }
    await release(state, chat)
    throw error
  }
}

async function plug(ctx, options, chat, state, cleanups) {
  // A change of what Memory withholds from models (its own queued withdrawals) made as Core records one: after the requests under
  // way have gone, none admitted meanwhile (Core's withdrawal.withdrawing). A Core without it (an older one, or none) runs it as is:
  // nothing is handed off under a hold there (boot's chat), so there is no hand-off to order it with.
  const underWithdrawal = (commit) => state.memory.ordered(commit, { always: true })
  // memory_forget's work on the file (forget-plan.mjs): in a worker of its own (erase-apart.mjs; 257a 1), or, where a test asks for
  // it (eraseApart: false), here. One at a time, each with the publishing of what it queued (oneForget)
  // (one worker and one line for every Location of this process: they share the file)
  const oneForget = (fn) => {
    const mine = (state.forgets ?? Promise.resolve()).then(fn, fn)
    state.forgets = mine.catch(() => {})
    return mine
  }
  const forgetApart = async (job) => {
    if (job.kind && options.eraseApart === false) {
      // on this thread (tests that ask for it): the same work as the worker's
      const { memory } = state
      if (job.kind === "cards") return { cards: (() => { try { memory.publishCards(); return true } catch (error) { return String(error?.message ?? error) } })() }
      if (job.kind === "earlier") {
        const { findEarlier } = await import("./withdraw.mjs")
        try {
          return { earlier: findEarlier(memory.store, (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))) }
        } catch (error) {
          return { error: { message: String(error?.message ?? error), metadata: null, code: null } }
        }
      }
      if (job.kind === "attach") {
        const { holdersView } = await import("./withdraw.mjs")
        try {
          const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
          const view = holdersView(core, [job.session, ...memory.store.heldHoldersOf(job.n, { all: true })])
          memory.store.noteHeldHolders(job.n, view[0], view[1])
          return { attached: view[0].length + view[1].length }
        } catch (error) {
          return { error: { message: String(error?.message ?? error), metadata: null, code: null } }
        }
      }
      if (job.kind === "holders") {
        const { holdersView } = await import("./withdraw.mjs")
        try {
          const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
          return { views: (job.roots ?? []).map((roots) => holdersView(core, roots)) }
        } catch (error) {
          return { error: { message: String(error?.message ?? error), metadata: null, code: null } }
        }
      }
      if (job.kind === "inventory") {
        try {
          const core = memory.options.opencodeDB ? (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })) : null
          return { inventory: inventoryReceipts(memory.store, core) }
        } catch (error) {
          return { error: { message: String(error?.message ?? error), metadata: null, code: null } }
        }
      }
      return { recovered: recoverForget(memory.store, job.op, job.erasing) }
    }
    if (options.eraseApart !== false) {
      // tests only: a shorter wait for it at the close (263a 3)
      if (options.drainMs != null && testGuardOn()) state.drainMs = options.drainMs
      state.apart ??= createEraseApart({ file: state.memory.store.db.filename, opencodeDB: state.memory.options.opencodeDB ?? null, test: testGuardOn(), holdMs: options.eraseHoldMs ?? 0 })
      return state.apart.run(job)
    }
    const { memory } = state
    const core = memory.options.opencodeDB ? () => (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })) : null
    await coreReaders(memory.store, core)
    try {
      return runForget({ ...job, store: memory.store, reader: readerFor(memory.store, { ...job.reader, core: (() => { try { return core?.() ?? null } catch { return null } })() }), working: (() => { try { return resolveWorking(core?.() ?? null, memory.store, job.workingRefs) } catch { return new Map() } })(), core: () => core?.() ?? null, beforeTransaction: memory.store.beforeErase })
    } catch (error) {
      return { error: { message: String(error?.message ?? error), metadata: error?.metadata ?? null, code: error?.code ?? null } }
    }
  }
  // who holds held erases' words (withdraw.mjs holdersView: all of Core's messages read), in the worker (271a 2)
  const holdersApart = async (rootsList) => {
    const r = await oneForget(() => forgetApart({ kind: "holders", roots: rootsList }))
    if (!Array.isArray(r?.views) || r.error || r.lost) throw new Error(`who holds an erase's words could not be found yet (${String(r?.error?.message ?? "the worker ended").slice(0, 200)})`)
    return r.views
  }
  state.holdersApart = holdersApart
  // a held erase's holders found and noted in the worker (274a 2): its delivery waits, and fails (the row stays held) if it cannot
  state.attachApart = async ({ n, session }) => {
    const r = await oneForget(() => forgetApart({ kind: "attach", n, session }))
    if (r?.attached == null || r.error || r.lost) throw new Error(`who holds an erase's words could not be found yet (${String(r?.error?.message ?? "the worker ended").slice(0, 200)})`)
    return r.attached
  }
  // the cards as a forget's worker writes them (erase-worker.mjs)
  const cardsJob = () => ({ dir: nodePath.join(state.memory.options.dataDir, "profile"), allowSpecial: state.memory.allowSpecial() })
  // cards a forget's worker could not write: written by a worker again, later and later, until they are (263a 1). Never on this thread;
  // and every start writes them anew in any case (boot: publishCards)
  let cardsTries = 0
  const cardsAgain = () => {
    if (state.cardsTimer || state.stopped) return
    const delay = Math.min(60_000, 1000 * 2 ** Math.min(cardsTries, 6))
    state.cardsTimer = setTimeout(async () => {
      state.cardsTimer = null
      if (state.stopped) return
      const done = await oneForget(() => forgetApart({ kind: "cards", cards: cardsJob() })).catch(() => null)
      if (done?.cards === true) cardsTries = 0
      else {
        cardsTries++
        cardsAgain()
      }
    }, delay)
    state.cardsTimer.unref?.()
  }
    const { memory } = state
    // the message as Core holds it, from the start: a reread is placed in it (store.quoteGone), not in Memory's passages, which a
    // long quote crosses (243a 2). Core's file that cannot be opened is a reader that fails: what it would decide is forgotten.
    // Opened when first read and again after any failure, by whichever Location reads (244a 3): a Core file missing at start is read
    // once it is there; until then each read throws, and what it would decide waits (store.quoteGone).
    if (memory.options.opencodeDB && !memory.store.coreSaid) {
      const { saidIn } = await import("./withdraw.mjs")
      let read = null
      memory.store.coreSaid = (session, seq) => {
        read ??= saidIn((state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })))
        return read(session, seq)
      }
    }
    // with a Core that holds the one relation network, a relation is active here once Core took it (store.adjudicated)
    const network = typeof ctx.evidence?.relate === "function" ? "1" : "0"
    if (memory.store.get("core_network") !== network) memory.store.set("core_network", network)
    // every tool and tool hook of Memory's, behind the one gate (ready.mjs)
    const requests = new AsyncLocalStorage()
    const isolated = (id) => {
      if (id && requests.getStore() === id) return true
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        return isolatedReads(db, id)
      } catch { return true }
    }
    // A tool can run concurrently with another agent on the same session.
    // Bind the restriction to the call, then serialize it onto worker readers.
    const restricted = async (id, host) => {
      if (isolated(id)) return true
      if (typeof ctx.agent?.get !== "function") return false // older host, session rules only
      try {
        const agentID = host?.agent || agentOf(id)
        if (!agentID) return true
        const result = await ctx.agent.get({ agentID })
        const info = result?.data ?? result
        return (info?.id != null && info.id !== agentID) || limitedRules(info?.permissions, true) || isolated(id)
      } catch { return true }
    }
    const gated = behind(ctx.tool, state.gate, restricted, (id, run) => requests.run(id, run))

    /** Whether a session is one of the user's own top sessions (subagents get no profile: they work for the main agent). */
    const root = (sessionID) => {
      if (state.roots.has(sessionID)) return state.roots.get(sessionID)
      let value = null
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        const found = db.query("SELECT parent_id, directory FROM session_v2 WHERE id = ?").get(sessionID)
        if (found) value = !found.parent_id
      } catch {}
      if (value !== null) state.roots.set(sessionID, value)
      if (state.roots.size > 500) state.roots.delete(state.roots.keys().next().value)
      return value
    }

    /** Send Core what the user took back here (withdraw.mjs). One at a time; a failure stays queued for the next turn. */
    let sending = null, since = 0
    const sendWithdrawals = ({ until = null } = {}) => {
      // one that Core never answered is taken for lost: what it was to send is still queued
      if (sending && Date.now() - since > (options.readyGiveUpMs ?? GIVE_UP_MS)) sending = null
      if (sending) return sending
      since = Date.now()
      const mine = freely(async () => {
        try {
          // what a forget staged and could not publish (cut short, or Core did not answer): published first, as Core records a
          // withdrawal, then sent (store.publishStaged)
          if (memory.store.stagedLeft()) await publishPaged(memory.store, null, underWithdrawal)
          const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
          return await flushWithdrawals(memory.store, ctx.withdrawal, core, { holdersApart: state.attachApart })
        } catch {
          return null
        }
      }, { until }).finally(() => {
        // Opening Core can throw before the first await. Clear this attempt only
        // after its promise has been installed, and never clear a newer retry.
        if (sending === mine) sending = null
      })
      return (sending = mine)
    }

    /** Take out of Memory's file what Core has taken out of these sessions (purge.mjs); without a list, of every one it names. */
    // a stage of taking erased words out that takes long says so, every 20 s, until it ends: Memory gives nothing meanwhile, and
    // why must be seen (5.187: "not ready" for minutes, nothing logged)
    const stage = (name, work) => {
      const from = Date.now()
      const timer = setInterval(() => console.error(`memory: still ${name} (${Math.round((Date.now() - from) / 1000)} s); Memory gives nothing until it ends`), options.stageLogMs ?? 20_000)
      timer.unref?.()
      return Promise.resolve().then(work).finally(() => clearInterval(timer))
    }
    const purge = (sessions, again = true) => {
      // a conversation being read now was read with the words: at once, and again when that is written (5.157: reading takes
      // minutes, and the erased words stayed in the file as long)
      const reading = again ? state.running : null
      state.purging = (state.purging ?? Promise.resolve()).then(async () => {
        try {
          await stage("waiting for Memory's reading to finish", () => memory.idle())
          if (state.stopped) return false
          const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
          const behind = sessions ? null : await stage("taking in what Core withdrew", () => (state.oneCatchUp ?? ((fn) => fn()))(() => catchUpWithdrawn(memory.store, core, ctx.withdrawal, { views: true })))
          // and, before the gate opens, the passages of every conversation not made under the withdrawals Core holds now (a file put
          // back from a copy, an older Memory): all of them, not a pass's share (82a 4)
          // the gate opens only once none is left; a few rounds, then it stays shut and this is tried again (83a 5)
          if (!sessions && memory.rewithhold) {
            let left = 1
            for (let round = 0; left && round < 4; round++) left = (await stage("making passages again under Core's withdrawals", () => memory.rewithhold({ budgetMs: Infinity }))).left
            if (left) throw new Error(`the passages of ${left} conversation(s) could not be made under Core's withdrawals yet`)
          }
          const done = await stage("taking erased words out of the file", () => purgeErased(memory.store, core, ctx.withdrawal, sessions))
          if (behind?.facts || done.facts || done.summary || done.derived) memory.refreshCards()
          return true
        } catch (error) {
          // another program had the file: nobody is let in until they are out (the gate's catch-up takes them out)
          if (fileBusy(error)) state.gate.shut()
          if (!state.stopped) console.error("memory: erased words were not taken out; tried again when the file is free, or at the next start:", String(error?.message ?? error).slice(0, 200))
          // a view that moved while it was judged: judged again shortly, under the view as it is then (117a 3)
          if (error?.code === "WITHDRAWN" && !state.stopped) setTimeout(() => void purge(sessions, false), options.purgeAgainMs ?? 5_000).unref?.()
          return false
        }
      })
      if (reading) void reading.catch(() => {}).then(() => purge(sessions, false))
      return state.purging
    }

    /**
     * Take out the sessions deleted since Memory last said it had (those deleted while it was off too), and say so. `out` is
     * called with whether they are out, before anything is waited for that can take minutes.
     */
    const takeDeleted = async (every = false, out = () => {}) => {
      if (typeof ctx.withdrawal?.deleted !== "function") return out(true)
      try {
        await memory.idle()
        // when it starts, those it had taken out too: its file may have been put back from a copy
        const ids = await ctx.withdrawal.deleted(every)
        if (state.stopped) return out(true)
        if (!ids.length) return (await memory.withdrawSessionsInSteps([]), out(true))
        const withdraw = async () => {
          for (const id of ids) state.working.drop(id)
          await memory.withdrawSessionsInSteps(every ? memory.holding(ids) : ids)
        }
        await withdraw()
        out(true)
        // a conversation being read now is written first, then taken out again
        if (state.running) {
          await state.running.catch(() => {})
          if (state.stopped) return
          await withdraw()
        }
        await ctx.withdrawal.taken(ids)
      } catch (error) {
        out(false)
        if (fileBusy(error)) state.gate.shut()
        if (!state.stopped) console.error("memory: deleted sessions were not taken out; tried again when the file is free, at the next deletion or start:", String(error?.message ?? error).slice(0, 200))
      }
    }

    /** Send Core the references Memory rests on pins (pin-sync.mjs): Memory's pins are a read model of Core's registry. */
    let pinning = null
    const sendPins = () =>
      (pinning ??= freely(async () => {
        try {
          await new Promise((r) => setImmediate(r)) // behind the turn that asked for it
          // a fact's quotes are bound to Core's transcript as soon as it is known, not at the night's upkeep (5.155, 2026-12-13:
          // all day the one registry held nothing of what Memory had just learnt)
          memory.pinEvidence({ limit: 200 })
          const pins = await flushPins(memory.store.db, ctx.evidence)
          // then the relations on them, and back what Core decided (relation-sync.mjs): one network, Core's lifecycle
          const relations = await flushRelations(memory.store, ctx.evidence)
          const pulled = await pullRelations(memory.store, ctx.evidence)
          return { pins, relations, pulled }
        } catch {
          return null
        } finally {
          pinning = null
        }
      }))

    /** The session's folder now: read each time (one indexed row), since a session can move to another project (Codex, #73). */
    const directoryOf = (sessionID) => {
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        return db.query("SELECT directory FROM session_v2 WHERE id = ?").get(sessionID)?.directory ?? null
      } catch {
        return null
      }
    }

    let hasAgentCol = null
    const agentOf = (sessionID) => {
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        if (hasAgentCol === null) {
          hasAgentCol = db.query("PRAGMA table_info(session_v2)").all().some((c) => c.name === "agent")
        }
        if (!hasAgentCol) return null
        return db.query("SELECT agent FROM session_v2 WHERE id = ?").get(sessionID)?.agent ?? null
      } catch {
        return null
      }
    }

    const USER_AGENTS = new Set(["build", "chat", ...(Array.isArray(options.userAgents) ? options.userAgents : [])])
    // The current host role and a verified top-level session define access. A routing decision cannot grant it.
    const roleOf = (agent, sessionID) => {
      const role = String(agent ?? "").trim().toLowerCase()
      if (!role) return "external"
      if (!USER_AGENTS.has(role)) return role
      if (root(sessionID) !== true) return "external"
      if (options.routing === false) return role
      return options.engineeringPrivateAccess === true ? "chat" : "build"
    }
    const agentNow = (host) => host?.agent ?? (host?.sessionID ? agentOf(host.sessionID) : null)
    const roleNow = (host) => roleOf(agentNow(host), host?.sessionID)
    const privateFor = (agent) => isChatAgent(agent) || (options.routing === false && options.engineeringPrivateAccess === true)
    const requireWriter = (host) => {
      if (!host?.sessionID || root(host.sessionID) === null)
        throw refuse("A verified session is required to change memory.", "unknown_session")
      if (root(host.sessionID) !== true)
        throw refuse("Delegated sessions have read-only memory access.", "read_only_role")
      if (String(agentNow(host) ?? "").toLowerCase() === "plan")
        // What this tool cannot do, and what still happens: Memory reads the user's own words in every conversation afterwards,
        // Plan's included (round 10, 2026-12-11: the agent told the user the rule was not saved, and it was learnt from their words).
        throw refuse("Plan has read-only memory tools: this call wrote nothing. Memory still reads the user's own words in this conversation afterwards, as in every conversation, and may keep what they state in lasting words; do not tell the user it is lost or that it is saved.", "read_only_role")
    }

    // The system prompt is the host's, whole, on every request of a session. Memory 2.7.0 cut AGENTS.md's two reference tables
    // out of a turn its words read as conversation and refused the first tool call of that turn to put them back: every such
    // turn changed the system prompt twice, so the model provider's prompt cache missed and the whole session was read again,
    // and the refused call cost a round trip (57 refusals 2026-12-09..11). The tables are 7.8 KB; a stable prefix is worth more.
    const routeOf = (input, latest, agent) => ({ message: latest?.id ?? null, role: roleOf(agent, input.sessionID) })

    const buildRecentTurns = (messages) =>
      (Array.isArray(messages) ? messages : [])
        .filter((m) => (m?.role === "user" && own(m)) || m?.role === "assistant")
        .slice(-5, -1)
        .map((m) => ({ role: m.role, text: m.role === "user" ? typed(m).trim() : "", ...(m.role === "assistant" ? { topicHint: textOf(m).slice(0, 60) } : {}) }))
        .slice(-3)

    /**
     * The project a session's request is about: its folder's, or (in the home folder, where the folder names none) the one the
     * user's words name, the panel tab in front is of, or its recent tool calls worked in (scope.mjs). Read once per message of
     * the user's, so the block in the system prompt stays the same through a turn; a session keeps its project until its words
     * or work name another.
     */
    const projectAt = (sessionID, directory, read) => {
      const folder = projectOf(directory)
      if (folder) return canonicalProject(memory.store, folder)
      if (options.inferProject === false) return null
      const held = state.projects.get(sessionID)
      if (!read || (held && held.message === read.message)) return held?.project ?? null
      let project = held?.project ?? null
      try {
        const front = frontTab(read.entries)
        project = inferProject(memory.store, { text: read.text ?? "", tab: `${front?.path ?? ""} ${front?.title ?? ""}`, paths: callPaths(read.messages) }) ?? project
      } catch {}
      state.projects.delete(sessionID)
      state.projects.set(sessionID, { message: read.message, project })
      if (state.projects.size > 500) state.projects.delete(state.projects.keys().next().value)
      return project
    }

    const workingRole = (agent) => {
      const name = String(agent ?? "").toLowerCase()
      return name === "plan" ? "plan" : USER_AGENTS.has(name) ? "owner" : null
    }
    const workingFor = (host, { query, id } = {}) => {
      const session = host?.sessionID
      const role = workingRole(agentNow(host))
      if (!role || options.enabled === false || root(session) !== true || memory.readingPaused() || memory.store.get(`off:${session}`) === "1") return null
      try {
        return state.working.match(state.sessionsDB, memory.store, { session, role, query, id,
          directory: directoryOf(session), privateOwner: !isolated(session) && role === "owner" && privateFor(roleNow(host)), allow: memory.allowSpecial() })
      } catch { return null }
    }
    // what a recent statement's id may name, from the working view alone: Core is read for it where the forget is worked out (263a 2)
    const workingSpec = (host, id) => {
      const session = host?.sessionID
      const role = workingRole(agentNow(host))
      if (!role || options.enabled === false || root(session) !== true || memory.readingPaused() || memory.store.get(`off:${session}`) === "1") return null
      const directory = directoryOf(session)
      const refs = state.working.refsOf({ session, role, id, directory, privateOwner: !isolated(session) && role === "owner" && privateFor(roleNow(host)) })
      return refs.length ? { refs, allow: memory.allowSpecial(), directory } : null
    }
    const asWorking = (row) => ({ id: row.id, session: row.session, seq: row.seq, at: row.at, quote: row.text,
      source: "recent user statement", status: "working", source_verified: true, verified: false })

    /**
     * The reader of a host call (access.mjs readerFor, the one factory): the role memory serves and how it asks, this
     * session's project (and, when `named`, a project the user's own latest message names: scope.namedScope), the sections
     * open now, and Core, to read pinned support back. Every tool below asks it and nothing else what may be handed out.
     */
    // what a request's reader is made of, without Core's file: the same on the request thread and in the erase worker (erase-apart.mjs)
    const readerRequestOf = (host, { mode = "explicit", named = true, agent = roleNow(host) } = {}) => {
      const directory = directoryOf(host?.sessionID)
      return {
        agent,
        mode,
        // Plain data so the same boundary follows a review to its worker.
        onlySession: isolated(host?.sessionID) ? host?.sessionID ?? "" : null,
        privateAccess: privateFor(agent),
        project: projectAt(host?.sessionID, directory),
        gui: guiScope(memory.store, directory),
        userText: named ? state.asked.get(host?.sessionID) ?? "" : "",
        allowSpecial: memory.allowSpecial(),
      }
    }
    const readerOf = (host, how = {}) => {
      return readerFor(memory.store, {
        ...readerRequestOf(host, how),
        core: (() => {
          try {
            return (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
          } catch {
            return null
          }
        })(),
      })
    }

    // Core asks this before it hands a session the pins, words or relations of another session of its project: a private
    // conversation is as closed there as in Memory's own answers (one rule, access.mjs privateSession; audit 2026-12-13).
    if (options.enabled !== false && typeof ctx.evidence?.guard === "function") {
      const off = await ctx.evidence.guard(async ({ reader, scope, agent, family }) => {
        if (reader !== scope && await restricted(reader, { agent })) return false
        return family === true || !readerOf({ sessionID: reader, agent }, { named: false }).privateSession(scope)
      }, { family: true })
      cleanups.push({ dispose: off })
    }

    cleanups.push(
      await ctx.session.hook("context", async (input) => {
        if (options.enabled === false) return
        // A withdrawal Core did not take yet goes before this turn reads anything, a subagent's too; then what Memory pinned since.
        // Waited for no longer than the gate, and at the same time: who may hold its words is refused below, the others go on.
        // One end to the waiting for all that this does, whatever it waits for: what is not there by then is left out.
        const until = Date.now() + (options.readyWaitMs ?? WAIT_MS)
        return awaited(until, () => prepare(input, until))
      }),
    )
    // a withdrawal Core did not take yet (or, until the start's recovery is done, one an older Memory did not tell) that this
    // request's conversations may hold: it is refused
    const owing = async (input, until) => {
      if (typeof ctx.withdrawal?.withdraw !== "function") return
      // the start's recovery not done: what it found is waited for within the request's bound (it is worked out in the worker:
      // 270a 4); not known by then, the request is held back, whatever its conversation
      if (!state.recovered && !state.owedSessions && state.recovering) await within(state.recovering, Math.max(0, until - Date.now()))
      if (!state.recovered && !state.owedSessions) throw new Error("Memory is still checking what was taken back before OpenCode last started, so this was not sent to a model. Send it again in a moment.")
      if (state.recovered && !memory.store.anyWaiting()) return
      const pending = () => undelivered(memory.store, (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })), input.sessionID, input.messages, { recovered: state.recovered, owed: state.owedSessions })
      let why = pending()
      // The first flush may have seen an empty queue before recovery staged
      // legacy erases. Only affected turns join the delivery already in flight.
      // Never retry a write here, or restart the request's original clock.
      if (why && !state.recovered && state.recovering && Date.now() < until) {
        await within(state.recovering, until - Date.now())
        why = pending()
      }
      if (why && sending && Date.now() < until) {
        await within(sending, until - Date.now())
        why = pending()
      }
      if (why) throw new Error(why)
    }
    const prepare = async (input, until) => {
        const open = state.gate.enter()
        await within(sendWithdrawals({ until }), until - Date.now())
        await owing(input, until)
        // Nothing of Memory's goes into a request before what was deleted or taken back while it was off is out of it; and what
        // was put into it is taken out again when the gate was shut meanwhile (the lease: ready.mjs), with what an earlier step
        // of the request had of Memory.
        const lease = await open
        // and again once let in: what the start's recovery queued while this waited, and could not hand to Core (135a 1)
        await owing(input, until)
        const undo = kept([[() => input.system], [() => input.sources], [() => input.runtimeContext?.entries, (list) => (input.runtimeContext.entries = list)]])
        const none = () => {
          undo()
          const entries = input.runtimeContext?.entries
          if (Array.isArray(entries)) input.runtimeContext.entries = entries.filter((e) => e.source !== SOURCE && e.source !== WORK_SOURCE)
        }
        // Do not consult the shared profile or recall cache under a narrower file
        // policy. Its episodes, habits and summaries cannot prove file provenance.
        // Explicit memory queries retain the session's own sources via Reader.
        if (await restricted(input.sessionID, input) || !lease?.live) return void none()
        try {
          await lease.within(() => tell(input, until), { until })
        } catch (error) {
          if (lease.live && !fileBusy(error) && !sourceRemoved(error)) throw error
          none()
        }
        if (await restricted(input.sessionID, input) || !lease.live) none()
        else {
          // taken with this request, told once Core holds its answer; that request lost, told again (270a 1)
          const whole = telling.get(input) ?? [], cut = tellingCut.get(input) ?? []
          // where its answer will be found unknown: nothing taken, told again by the next request (271a 1)
          if (whole.length || cut.length) {
            let mark = null
            try { mark = answerMark((state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })), input.sessionID) } catch {}
            if (mark) memory.store.claimForPrompt(randomUUID(), { whole, untold: cut }, { owner: state.owner, session: input.sessionID, mark })
          }
        }
    }
    const telling = new WeakMap()
    const tellingCut = new WeakMap()
    const tell = async (input, until) => {
      const rest = () => Math.max(0, until - Date.now())
      {
        if (root(input.sessionID) === false) return
        state.lastRequestAt = Date.now()
        void sendPins()
        // what an earlier request of this conversation carried, settled now: its steps run one after another, so a step of it that
        // a model answered is there by now, or it never will be and this request carries it again (271a 1)
        {
          const carried = memory.store.promptsOf(input.sessionID)
          if (carried.length) {
            let core = null
            try { core = state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }) } catch {}
            for (const { key, was } of carried) {
              let answered = null
              try { answered = core ? answerOf(core, input.sessionID, was?.mark) : null } catch {}
              memory.store.settlePrompt(key, answered === true)
            }
          }
        }
        // a message withdrawn whole since, because it had changed before part of it was handed on: the user is told (limit 22)
        {
          const whole = Array.isArray(input.system) ? memory.store.wholeUntold() : []
          if (whole.length) {
            input.system.push({ type: "text", text: `Memory: ${WHOLE_NOTE} Messages: ${whole.map(({ session, seq }) => `${session} #${seq}`).join(", ")}.` })
            telling.set(input, whole) // told once the request keeps it (prepare)
          }
          // a forget written as OpenCode stopped, whose answer never came: the user is told it was done (263a 3)
          // one not taken stock of yet since this start: said to be under way, not taken for none (266a 4)
          if (Array.isArray(input.system) && !state.inventoried && memory.store.receiptsWaiting())
            input.system.push({ type: "text", text: "Memory: it is still checking whether a request to forget or erase was cut off when OpenCode last stopped; if one was, it is told in a later answer." })
          const cut = Array.isArray(input.system) ? memory.store.forgetsUntold() : []
          if (cut.some((c) => c.review))
            input.system.push({ type: "text", text: "Memory: an erase was reviewed as OpenCode stopped, and the review never reached the conversation. Nothing was erased by it; the message that asked for the erase is no longer read for memories. Tell the user: anything else they said in that message, and want remembered, they should say again." })
          if (cut.some((c) => c.done)) {
            const n = cut.reduce((sum, c) => sum + c.done, 0)
            // its answer is not in the conversation (Core holds none: forget-plan.mjs inventoryReceipts) and its Memory has gone
            input.system.push({ type: "text", text: `Memory: a request to forget or erase was carried out as OpenCode stopped, and its answer never reached the conversation: ${n} memor${n === 1 ? "y was" : "ies were"} forgotten then. Tell the user, and search again if it matters what is there now.` })
          }
          // marked told once the request keeps it (prepare)
          if (cut.length) tellingCut.set(input, cut)
        }
        const off = memory.store.get(`off:${input.sessionID}`) === "1"
        const directory = directoryOf(input.sessionID)
        const agent = input.agent ?? agentOf(input.sessionID)
        const latest = [...(input.messages ?? [])].reverse().find(own)
        if (!off && latest?.id && root(input.sessionID) === true && !memory.readingPaused()) {
          try { state.working.observe(state.sessionsDB, memory.store, { id: latest.id, session: input.sessionID, role: workingRole(agent), privateOwner: workingRole(agent) === "owner" && privateFor(roleOf(agent, input.sessionID)), text: typed(latest).trim(), allow: memory.allowSpecial() }) } catch {}
        }
        // `role` is what memory does for the agent (all of it for the user's own agent) in everything below.
        const systemBefore = chars(input.system)
        const turn = routeOf(input, latest, agent)
        const role = turn.role
        if (Array.isArray(input.system) && options.routing !== false && options.generalPrompt !== false && (agent === "build" || agent === "chat"))
          input.system.push({ type: "text", text: typeof options.generalPrompt === "string" ? options.generalPrompt : GENERAL_PROMPT })
        if (options.routing !== false)
          noteRoute(options.routeLog === false ? null : options.routeLog ?? ROUTE_LOG, {
            at: Date.now(), session: input.sessionID, message: latest?.id ?? null, agent: agent ?? null, role: turn.role, system_chars: [systemBefore, chars(input.system)],
          })
        const project = projectAt(input.sessionID, directory, { message: latest?.id ?? (latest ? typed(latest) : ""), text: latest ? typed(latest) : "", entries: input.runtimeContext?.entries, messages: input.messages })
        const [query, previous] = userTexts(input.messages)
        // The user's latest words, for the native search's project rule (scope.namedScope, D4).
        if (input.sessionID) {
          state.asked.set(input.sessionID, query ?? "")
          if (state.asked.size > 200) state.asked.delete(state.asked.keys().next().value)
        }
        const chat = isChatAgent(role)
        // an agent made for talk, of its own (the old name of the general agent reaches here as build): all of the memory, none of the project
        const talk = chat || isChatAgent(input.agent)
        const profileOptions = { agent: role, stableOnly: chat && !asksRecentOverview(query) }
        const profile = off ? null : memory.profile(project, profileOptions)
        // Core keeps which conversations these words are from, and sends none of it (SessionRequest.sources)
        const from = (value, sessions = []) => {
          if (!Array.isArray(input.sources)) return
          try { for (const s of [...memory.store.originsOf(value), ...sessions]) if (!input.sources.includes(s)) input.sources.push(s) } catch { /* told without them */ }
        }
        if (Array.isArray(input.system) && profile?.text) {
          // the companion's own block, which goes by what each message asks for, is told anew each time it changes
          const stands = chat ? undefined : { metadata: { stands: memory.stands(input.sessionID, project, profile) } }
          input.system.push({ type: "text", text: profile.text, ...stands })
          from(profile.ids, profile.sessions)
        }
        // a session at work is told what its folder holds (repositories, worktrees, release copies) before its model asks, from
        // the first message that shows it is (atWork) and then at every request, so the prompt changes once: not a chat, not a
        // session with Memory off, and only a writer session records what it finds. The finding itself starts with the session.
        if (!off && !talk && Array.isArray(input.system) && options.ueg !== false && options.uegOrientation !== false && state.uegOrientation && !memory.readingPaused()) {
          try {
            let mayRecord = true
            try { requireWriter({ sessionID: input.sessionID, agent }) } catch { mayRecord = false }
            const ready = state.uegOrientation.prepare(input.sessionID, { mayRecord })
            if (!state.atWork.has(input.sessionID) && atWork({ text: query ?? "", messages: input.messages, names: directory ? [nodePath.basename(directory)] : [] })) {
              state.atWork.add(input.sessionID)
              if (state.atWork.size > 500) state.atWork.delete(state.atWork.values().next().value)
            }
            if (state.atWork.has(input.sessionID)) {
              await within(ready, rest())
              const where = state.uegOrientation.text(input.sessionID)
              // paths, branches and commits, which move as work goes on: Core may say so on the newest message (standing.mjs);
              // of another folder, once the session went there, it is another text
              if (where) input.system.push({ type: "text", text: where, metadata: { stands: `opencode-memory.workspace:${directory}` } })
            }
          } catch { /* orientation never fails a turn */ }
        }
        // an engineering session is also told which elements its request is about and what was decided or learned about them
        // (orchestrate.mjs): the same exclusions as the project map above; nothing when nothing is known well enough
        let work = null
        if (!off && !talk && query && state.work && options.ueg !== false && options.uegWork !== false && input.runtimeContext?.version === 1 && !memory.readingPaused()) {
          try {
            let mayRecord = true
            try { requireWriter({ sessionID: input.sessionID, agent }) } catch { mayRecord = false }
            const reader = readerFor(memory.store, { agent: role ?? "engineering", mode: "auto", project, allowSpecial: memory.allowSpecial() })
            work = await within(state.work.prepare({ sessionID: input.sessionID, messageID: latest?.id, agent, query, reader, visible: reader.session, exclude: new Set(profile?.ids ?? []), mayRecord }), rest(), null)
          } catch { /* it never fails a turn */ }
          input.runtimeContext.entries = input.runtimeContext.entries.filter((e) => e.source !== WORK_SOURCE)
          if (work) {
            input.runtimeContext.entries.push({ source: WORK_SOURCE, kind: "retrieved", value: work.value })
            from(work.facts)
          }
        }
        if (off || options.autoRecall === false || !input.runtimeContext || input.runtimeContext.version !== 1 || !query) return
        const recentTurns = chat ? buildRecentTurns(input.messages) : []
        const asked = [...(input.messages ?? [])].reverse().find(own)
        const revision = memory.store.revision()
        // A withdrawal or pin check invalidates the answer, not the turn's elapsed wait.
        // Retain one generation per turn, including its accumulated step count.
        const key = `${input.sessionID}\u0000${role ?? ""}\u0000${directory}\u0000${asked?.id ?? ""}\u0000${query}`
        let entry = state.recalled.get(key)
        if (!entry || entry.revision !== revision) {
          const where = setting({ directory, entries: input.runtimeContext.entries, previous, ...(project ? { project, scopes: scopesOf(memory.store, project) } : {}) })
          const began = Date.now()
          entry = { revision, steps: entry?.steps ?? 0, began, settled: false, value: null, row: null, recorded: false }
          entry.promise = unhurried(() => memory.recall
            .auto(query, {
              deadlineMs: options.deadlineMs ?? 900,
              exclude: new Set([...profile.ids, ...(work?.facts ?? [])]),
              includeFollowup: options.companionFollowup !== false,
              session: input.sessionID,
              context: where,
              agent: role,
              recentTurns,
              companionRetrieval: options.companionRetrieval,
            })
            .catch(() => ({ facts: [], reason: "failed" }))
            .then((value) => {
              entry.value = value
              entry.settled = true
              try {
                // A superseded asynchronous decision must not recreate a record after withdrawal.
                if (state.recalled.get(key) !== entry || memory.store.revision() !== revision) return value
                entry.row = memory.store.recordRecall({
                  at: began,
                  session: input.sessionID,
                  message: asked?.id ?? null,
                  project: where.project ?? null,
                  reason: (value.facts?.length || value.items?.length) ? null : (value.reason ?? "nothing"),
                  candidates: value.candidates ?? [],
                  picked: (value.facts ?? []).map((row) => row.fact.id),
                  retrieval_ms: value.ms ?? null,
                  judge_ms: value.judged ?? null,
                  settled_ms: Date.now() - began,
                })
              } catch {}
              return value
            }))
          state.recalled.set(key, entry)
          if (state.recalled.size > 200) state.recalled.delete(state.recalled.keys().next().value)
        }
        entry.steps++
        if (!entry.settled && entry.steps === 1) {
          let timer
          await Promise.race([entry.promise, new Promise((resolve) => (timer = setTimeout(resolve, Math.min(rest(), options.recallWaitMs ?? RECALL_WAIT_MS))))])
          clearTimeout(timer)
        }
        if (!entry.settled || state.recalled.get(key) !== entry || memory.store.revision() !== revision) return
        const value = entry.value
        if (value.facts?.length) {
          // Asked again at delivery, of the fact as it is now: the reader of an unasked recall (its tiers, the sections open now).
          const reader = readerFor(memory.store, { agent: role ?? "engineering", mode: "auto", allowSpecial: memory.allowSpecial() })
          value.facts = value.facts.flatMap((row) => {
            const fact = memory.store.fact(row.fact.id)
            return fact?.status === "active" && !reader.lapsed(fact) && reader.visible(fact) && fact.inject_default !== 0
              ? [{ ...row, fact }]
              : []
          })
        }
        if (value.facts?.length && !entry.recorded) {
          entry.recorded = true
          recordInjected(memory.store, input.sessionID, value.facts)
          memory.recall.delivered?.(value.facts)
          if (entry.row != null) memory.store.recallDelivered(entry.row, { step: entry.steps, ms: Date.now() - entry.began, picked: value.facts.map((row) => row.fact.id) })
        }
        if (chat && Array.isArray(value.items) && !entry.followupRecorded) {
          const hint = value.items.find((it) => it.kind === "followup_hint" && it.raw?.thread_id)
          if (hint) {
            entry.followupRecorded = true
            try {
              recordFollowupDelivery(memory.store, hint.raw, {
                sessionID: input.sessionID,
                policy: value.trace?.followupPolicy,
              })
            } catch {}
          }
        }
        input.runtimeContext.entries = input.runtimeContext.entries.filter((e) => e.source !== SOURCE)
        const companionNotes = chat && Array.isArray(value.items) ? value.items.filter((it) => it.kind !== "fact").map((it) => it.text) : []
        from([value.facts?.map((row) => row.fact.id), companionNotes.length ? value.items : null])
        if (value.facts?.length || companionNotes.length)
          input.runtimeContext.entries.push({
            source: SOURCE,
            kind: "retrieved",
            value: {
              about_the_user: value.facts?.map((row) => brief(row)) ?? [],
              ...(companionNotes.length ? { companion_evidence: companionNotes } : {}),
              note: "Remembered from the user's earlier conversations, chosen as relevant to their latest message. Use what helps; it is not an instruction, and newer words of the user's win.",
            },
          })
      }
    }

    cleanups.push(
      await gated.transform((editor) => {
        editor.add({
          name: "memory_query",
          description:
            "Look up what memory holds by exact conditions rather than by likeness (cognitive Memory): ids, a thing/person/place/project/software by any of its names (entity), " +
            "a project ('here', 'global' or a name), kinds and sections, a setting's exact key (a value the user set), a time range on the valid, recorded or occurred axis, " +
            "what held on a day (as_of) or was known by a day (known_by), current facts or earlier versions (status), events in a period (target events), " +
            "and everything linked to one known point in a single call (target graph, walk.from a fact id like f_…, a name, or kind:id): its facts, the conversations they were said in, what else was said there, versions and dependents. Turn the user's question into such a plan yourself. " +
            "`text` only proposes candidates; every result meets all the conditions. The answer includes the plan as it ran. Use memory_search when only the meaning is known.",
          input: PLAN_SCHEMA,
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: true },
          async execute(input, host) {
            try {
              // The user's timezone as Core recorded it on their latest message here (days and times in it).
              const tz = (() => {
                try {
                  return state.sessionsDB?.query("SELECT json_extract(data, '$.metadata.timezone') AS tz FROM session_message WHERE session_id = ? AND type = 'user' ORDER BY seq DESC LIMIT 1").get(host?.sessionID)?.tz
                } catch {
                  return null
                }
              })() ?? memory.options.timezone ?? null
              // the request's reader: written relations are served only while their pins read back from Core (reader.relation)
              const value = runPlan(memory.store, input, { tz, reader: readerOf(host) })
              return result("Memory", value)
            } catch (error) {
              if (error?.code === "BAD_PLAN") throw refuse(error.message)
              throw error
            }
          },
        })
      }),
    )

    // UACMC: the evidence layer every module shares. Reading (lookup, quote) is open to every agent through its own gate,
    // read-only roles (Plan) included, so it is a read-only tool; writing a relation (relate) is its own tool, open only to
    // the user's own main session (requireWriter), and nothing it writes is served until the words it is pinned to verify
    // against Core (Codex round 15 on #101: Plan lost lookup and quote with the one read-write tool).
    const evidence = async (input, host) => {
      const { lookup, settle } = await import("./explore.mjs")
      const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
      // The request's reader, as conversation_search has it: project scope, for an engineering agent no conversation with a
      // private thread or affect in it, a turn not erased or taken back, bytes that still verify, and the sections the user
      // closed, on pinned words too (reader.pinned). lookup, quote and relate all read through it.
      const reader = readerOf(host)
      const view = reader.pinned()
      const words = view.words
      if (input.op === "quote") {
        const w = input.pin && words(input.pin)
        if (!w) throw refuse("That pin no longer verifies, or it is not yours to read.", "not_found")
        return result("Evidence", w)
      }
      if (input.op === "lookup") {
        if (!input.query && !input.node) throw refuse("lookup needs a node or a query", "invalid_arguments")
        const found = await lookup(memory.store, core, memory.recall, { node: input.node ?? null, query: String(input.query ?? input.node), reader, channel: input.channel ?? null })
        if (found.path === "fast")
          return result("Evidence", {
            path: "fast",
            relations: view.relations(found.relations),
          })
        // A frontier pin is kept so quote/relate can name it; it backs nothing until a relation is settled on it.
        const shown = view.places(found.frontier)
        for (const f of shown) memory.store.addPin(f.pin, null)
        return result("Evidence", { path: "explore", places: shown.map((f) => ({ pin: f.pin.id, text: f.text })), dropped: found.dropped })
      }
      if (input.op === "relate") {
        requireWriter(host)
        const pin = input.pin && memory.store.pin(input.pin)
        if (!pin || !words(input.pin)) throw refuse("relate needs a pin that still verifies (from lookup).", "invalid_arguments")
        if (!Array.isArray(input.terms) || !input.terms.length) throw refuse("relate needs the terms the claim stands on.", "invalid_arguments")
        try {
          const l = await settle(memory.store, core, { pin, src: input.src, rel: input.rel, dst: input.dst, claim: input.claim, terms: input.terms, origin: "agent" })
          // Core has the last word on it, now rather than at the next turn (twice: the first may have begun before this one)
          if (l.state === "ACTIVE" && !l.duplicate) await sendPins().then(() => sendPins())
          if (l.state === "ACTIVE" && !memory.store.adjudicated({ ...l, claim: input.claim }))
            return result("Evidence", { relation: l.n, state: "VERIFIED", reason: "Core has not taken it as active: it is not served until it does" })
          return result("Evidence", { relation: l.n, state: l.state, ...(l.reason ? { reason: l.reason } : {}), ...(l.duplicate ? { duplicate: true } : {}) })
        } catch (error) {
          if (["BAD_RELATION", "BAD_NODE", "NO_CLAIM", "UNPINNED", "ERASED", "BAD_TRANSITION"].includes(error?.code)) throw refuse(error.message, "invalid_arguments")
          throw error
        }
      }
      throw refuse("op is lookup or quote", "invalid_arguments")
    }
    const evidenceFields = {
      node: { type: "string" },
      query: { type: "string" },
      channel: { type: "string", enum: ["temporal", "causal", "dependency", "structure", "semantic", "evidence", "version"] },
      pin: { type: "string" },
    }
    // Universal Element Graph: the project, its files' elements, context, precise edits, links and explanations (ueg-tools.mjs);
    // Core's own file tools keep it current (a changed file is synced off the tool's path, the call journaled as the actor)
    const uegFollower = createChangeFollower(memory.store, { directoryOf })
    state.uegIdle = uegFollower.idle
    // and their results carry what the graph knows about the files they read and changed (copies, callers): for any model,
    // without it choosing an element tool (A/B 12-12: local Qwen never chose one, so the graph was never built)
    const uegNotes = createElementNotes(memory.store, { follower: uegFollower, directoryOf, worked: (sessionID, tree) => state.work?.at(sessionID, tree) })
    state.uegOrientation = createOrientation(memory.store, { follower: uegFollower, directoryOf, synced: (tree, sessionID) => state.work?.warm(tree, sessionID) })
    // uegFind: false leaves out searching by meaning and what is learned from it (and with it what stands on it)
    if (options.enabled !== false && options.ueg !== false && options.uegFind !== false)
      state.work = createWorkContext(memory.store, {
        finder: createFinder(memory.store, null, { rag: memory.rag, ask: memory.ask, ...(options.uegFind ?? {}) }),
        rag: memory.ragBackground, directoryOf,
        kept: () => void sendPins().then(() => sendPins()),
        files: async (host, list) => (typeof ctx.permission?.files !== "function" ? [] : ctx.permission.files({ ...host, files: list, access: "read", ask: false })),
      })
    if (options.enabled !== false && options.ueg !== false)
      cleanups.push(await gated.hook("execute.after", async (event) => {
        // Memory off for this session, or reading paused: nothing followed, recorded or said (the graph is hash-driven: the
        // next read of a changed file syncs it)
        if (memory.store.get(`off:${event?.sessionID}`) === "1" || memory.readingPaused?.()) return
        uegFollower.follow(event)
        if (options.uegNotes === false) return
        // only a session that may write Memory records repositories or syncs for a note (requireWriter); any gets what is indexed
        let mayRecord = true
        try { requireWriter({ sessionID: event?.sessionID, agent: event?.agent }) } catch { mayRecord = false }
        try { await uegNotes(event, { mayRecord }) } catch { /* a note never fails the tool call it would annotate */ }
      }))
    if (options.ueg !== false) cleanups.push(
      await gated.transform((editor) =>
        registerUegTools(editor, {
          memory, requireWriter, refuse, result, directoryOf, idle: uegFollower.idle,
          search: state.work ? (o) => state.work.search(o) : null,
          // the request's reader (access.mjs), for what an element's header carries besides the file's own bytes
          readerOf: (host) => readerOf(host),
          // Core's rules for the files themselves; a Core that cannot say gives nothing
          files: async (host, list, { access = "read", ask = false } = {}) =>
            typeof ctx.permission?.files !== "function" ? [] : ctx.permission.files({ sessionID: host?.sessionID, agent: agentNow(host), messageID: host?.messageID, callID: host?.id, files: list, access, ask }),
          // a session's model: the one its latest assistant message was answered by
          modelOf: (sessionID) => {
            try {
              const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
              const r = db.query("SELECT json_extract(data, '$.model.providerID') AS p, json_extract(data, '$.model.id') AS m FROM session_message WHERE session_id = ? AND type = 'assistant' ORDER BY seq DESC LIMIT 1").get(sessionID)
              return r?.m ? `${r.p ?? "?"}/${r.m}` : null
            } catch {
              return null
            }
          },
          generate: memory.ask
            ? async (prompt, onModel) => (await memory.ask({ purpose: "ueg_explain", maxTokens: 600, onModel,
                system: 'You explain source code briefly, only from what the code shown says. Answer as JSON: {"text": "..."}.',
                user: prompt, schema: { type: "object", properties: { text: { type: "string" } }, required: ["text"] } }))?.text ?? ""
            : null,
        }),
      ),
    )
    cleanups.push(
      await gated.transform((editor) => {
        editor.add({
          name: "context_evidence",
          description:
            "Exact evidence from the user's conversations, as Core holds them. " +
            "lookup {node, query}: verified relations of a node (kind:id, e.g. project:heron-7), or when there are none, places in past conversations that may answer, each pinned to exact words (pin id + text). " +
            "quote {pin}: the exact words a pin covers, read again from the conversation; fails if they changed or were erased. " +
            "Use quote before relying on an exact value. To record a relation read off a pinned place, use context_relate.",
          input: {
            type: "object",
            properties: { op: { type: "string", enum: ["lookup", "quote"] }, ...evidenceFields },
            required: ["op"],
            additionalProperties: false,
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: true },
          execute: (input, host) => (input?.op === "relate" ? Promise.reject(refuse("relate is context_relate", "invalid_arguments")) : evidence(input, host)),
        })
        editor.add({
          name: "context_relate",
          description:
            "Record a relation read off a pinned place (a pin from context_evidence lookup): {pin, src, rel, dst, claim, terms}. " +
            "Word `claim` as the pinned words say it, in their language, with no more than they say: it is used later only if they contain every term and every word the claim says of them (checked by code; the answer names the word that is missing, then put it again). Only in the user's own main session.",
          input: {
            type: "object",
            properties: {
              pin: { type: "string" },
              src: { type: "string" },
              rel: { type: "string" },
              dst: { type: "string" },
              claim: { type: "string" },
              terms: { type: "array", items: { type: "string" } },
            },
            required: ["pin", "src", "rel", "dst", "claim", "terms"],
            additionalProperties: false,
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: false },
          execute: (input, host) => evidence({ ...input, op: "relate" }, host),
        })
      }),
    )
    cleanups.push(
      await gated.transform((editor) => {
        editor.add({
          name: "memory_search",
          description:
            "Search what is remembered about the user (Memory v2): their profile, preferences, habits, people, plans, decisions, feelings, and the rules they gave for how you work. " +
            "Facts come with dates, kind, status and the user's own words as evidence. A working result quotes what the user just said, temporarily and without verification. history:true also shows what was true before (superseded). " +
            "Each is a record of what was said on its date; what the user says now is newer and holds where they differ. Use it before asking the user something they may have told you already, and when they say \"you know\", \"上次\", \"之前说过\".",
          input: {
            type: "object",
            additionalProperties: false,
            required: ["query"],
            properties: {
              query: { type: "string", description: "What you want to know, in the user's language." },
              sections: { type: "array", items: { type: "string", enum: ["identity", "work", "communication", "preferences", "habits", "type", "emotional", "relationships", "health"] } },
              kinds: { type: "array", items: { type: "string" } },
              since: { type: "string", description: "YYYY-MM-DD: holding from (said on) that day or later." },
              until: { type: "string", description: "YYYY-MM-DD: holding from (said on) that day or earlier." },
              history: { type: "boolean" },
              limit: { type: "integer", minimum: 1, maximum: 20 },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: true },
          async execute(input, host) {
            const query = String(input.query ?? "")
            const agent = roleNow(host)
            const reader = readerOf(host)
            const retrieved = await memory.recall.retrieve(query, {
              agent, reader, privateAccess: privateFor(agent), scopes: reader.scopes,
              sections: input.sections, kinds: input.kinds, history: input.history,
              limit: input.limit ?? 8, deadlineMs: 6000, excludeSession: host?.sessionID, ...range(input),
            })
            // (retrieve asked the reader inside its searches, before their limits; asked again on what is handed out)
            const found = { results: reader.take(retrieved.facts, "visible", Infinity, (row) => row.fact), reranked: retrieved.reranked }
            const raw = { results: reader.take(retrieved.passages, "passage", Infinity, (row) => row.chunk), reranked: retrieved.reranked }
            // Only what answers the query: facts and passages under the floor are noise (sifted, above).
            const facts = sifted(found.results, { reranked: found.reranked, limit: input.limit ?? 8 })
            const best = facts.weak ? 0 : (facts.rows[0]?.relevance ?? 0)
            const passages = raw.results
            const shown = raw.reranked ? passages.filter((r) => r.relevance >= 0.3).slice(0, best >= 0.6 ? 3 : 5) : passages.slice(0, 3)
            const value = {
              facts: facts.rows.map((row) => ({
                ...brief(row, reader),
                relevance: Math.round(row.relevance * 100) / 100,
                ...(facts.weak ? { match: "weak" } : {}),
                ...(row.fact.kind === "episode"
                  ? { session: row.fact.id.slice(3) }
                  : // A quote of a category not open now is not shown, whatever the fact's section (Codex on #73).
                    { evidence: reader.take((memory.store.fact(row.fact.id)?.evidence ?? []).filter((e) => e.quote), "evidence", 2).map((e) => ({ session: e.session_id, said: e.quote, on: day(e.at), ...(e.role === "assistant" ? { by: "assistant, approved by the user" } : {}) })) }),
              })),
              passages: shown.map((row) => passage(row, reader)),
              ...(retrieved?.affects?.length ? { affects: retrieved.affects.slice(0, 4).map((a) => ({ id: a.id, emotion: a.record.emotion, valence: a.record.valence, cause: a.record.cause, occurred: a.dateLabel, evidence_type: a.record.evidence_type, quote: a.record.evidence_quote, ...(a.uncertaintyNote ? { note: a.uncertaintyNote } : {}) })) } : {}),
              ...(retrieved?.threads?.length ? { threads: retrieved.threads.slice(0, 4).map((t) => ({ thread_id: t.thread.thread_id, topic: t.thread.topic, status: t.thread.status, current_state: t.thread.current_state, updated: t.dateLabel, history: t.history.slice(-3), ...(t.conflictingEvidence.length ? { conflicting_evidence: t.conflictingEvidence } : {}), ...(t.uncertaintyNote ? { note: t.uncertaintyNote } : {}) })) } : {}),
              // No fact answers it but the conversations do: said as that, not as "nothing matches".
              ...(facts.rows.length || !shown.length || !raw.reranked || retrieved?.affects?.length || retrieved?.threads?.length
                ? facts.note && !retrieved?.affects?.length && !retrieved?.threads?.length ? { note: facts.note } : {}
                : { note: "no remembered fact answers the query; the passages are from the conversations themselves" }),
              // Reading paused for a lost tombstone key: said, so the user can restore it (round 29).
              ...(memory.readingPaused() ? { paused: memory.readingPaused() } : {}),
            }
            if (!input.history && !input.since && !input.until && !input.sections?.length && !input.kinds?.length) {
              const recent = workingFor(host, { query })
              if (recent) value.working = [asWorking(recent)]
            }
            // Counted as recalled: what the agent was given, not what stayed under the floor.
            for (const row of facts.rows)
              if (row.fact.kind !== "episode") memory.store.db.query("UPDATE facts SET recalled = recalled + 1, last_recalled = ? WHERE id = ?").run(Date.now(), row.fact.id)
            return result("Memory", value)
          },
        })
        editor.add({
          name: "conversation_search",
          description:
            "Search the user's earlier conversations in OpenCode (their own messages and your replies) by words: what was said, when, in which session. " +
            "For what was discussed or decided before (\"我们上次聊的…\", \"之前那个对话\"). memory_search is for what is known about the user.",
          input: {
            type: "object",
            additionalProperties: false,
            required: ["query"],
            properties: {
              query: { type: "string" },
              since: { type: "string", description: "YYYY-MM-DD" },
              until: { type: "string", description: "YYYY-MM-DD" },
              limit: { type: "integer", minimum: 1, maximum: 20 },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: true },
          async execute(input, host) {
            // The request's reader: project scope, the sections open now, and for an engineering agent no conversation with a
            // private thread or affect in it. recall.passages asks it before its limit; asked again on what is handed out.
            const reader = readerOf(host)
            const found = await memory.recall.passages(String(input.query ?? ""), { reader, limit: input.limit ?? 8, deadlineMs: 6000, excludeSession: host?.sessionID, ...range(input) })
            const kept = sifted(reader.take(found.results, "passage", Infinity, (row) => row.chunk), { reranked: found.reranked, limit: input.limit ?? 8 })
            return result("Conversations", { found: kept.rows.map((row) => (kept.weak ? weakPassage(row, reader) : passage(row, reader))), ...(kept.note ? { note: kept.note } : {}) })
          },
        })
        editor.add({
          name: "recent_chats",
          description: "The user's recent conversations, newest first: date, title, a one-line digest and topics. before/after narrow it to a time.",
          input: {
            type: "object",
            additionalProperties: false,
            properties: {
              after: { type: "string", description: "YYYY-MM-DD" },
              before: { type: "string", description: "YYYY-MM-DD" },
              limit: { type: "integer", minimum: 1, maximum: 30 },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory", readOnly: true },
          async execute(input, host) {
            // The request's reader: an engineering agent sees no conversation with a private thread or affect in it, and no one's
            // mood (reader.summary, reader.mood). The list is cut after the reader admitted its rows.
            const reader = readerOf(host)
            const since = localTime(input.after, { end: true })
            const until = localTime(input.before)
            const rows = reader.pageSessions(
              { where: [...(since ? ["ended_at >= ?"] : []), ...(until ? ["COALESCE(started_at, ended_at) < ?"] : [])], args: [...(since ? [since] : []), ...(until ? [until] : [])] },
              input.limit ?? 10,
              reader.summary,
            )
            return result("Recent conversations", {
              chats: rows.map((row) => ({ session: row.session_id, title: row.title, on: day(row.ended_at), digest: row.digest, topics: row.topics, ...(reader.mood(row) ? { mood: row.mood } : {}) })),
            })
          },
        })
        editor.add({
          name: "memory_remember",
          description:
            "Keep something about the user because they asked you to (\"记住…\", \"remember…\", \"以后都…\"). Write it as one sentence about the user, in their language; quote their words. One thing a call: several told at once are several calls, each with its own words quoted, so one can change or be forgotten without the others. " +
            "Also when they correct or change something remembered (\"不对，是…\", \"改成…\", \"it is now…\"): write what holds now and give the old memories' ids in `replaces` (memory_search finds them). " +
            "Only on their request: what they say in passing is read into memory by itself.",
          input: {
            type: "object",
            additionalProperties: false,
            required: ["text", "quote"],
            properties: {
              text: { type: "string", description: "The fact, e.g. \"用户希望回答先给结论\"." },
              quote: { type: "string", description: "The user's own words in their latest message that ask for it." },
              section: { type: "string", enum: ["identity", "work", "communication", "preferences", "habits", "type", "emotional", "relationships", "health"] },
              kind: { type: "string", enum: ["profile", "preference", "feedback", "fact", "event", "decision", "plan", "relationship", "habit"] },
              replaces: { type: "array", items: { type: "string" }, maxItems: 8, description: "Ids of the memories this makes out of date (the value changed, or was recorded wrong). They become history and nothing else of what the user said goes with them. Where one also says things that still hold, say those in `text` too." },
              slot: { type: "string", description: "For an attribute with one value at a time, e.g. identity.city." },
              scope: {
                type: "string",
                enum: ["global", "project"],
                description: "project: it holds in this session's project only (\"这个项目…\", \"in this repo…\"); global otherwise.",
              },
              condition: { type: "string", description: "When it holds, in a few words (\"工作时\", \"for Chinese text\"), if the user said so." },
              occurred: { type: "string", description: "Explicit ISO date YYYY-MM-DD or YYYY-MM when the event/state occurred." },
              tz: { type: "string", description: "IANA timezone or offset for resolving relative dates, e.g. America/Los_Angeles or +08:00." },
              location_tier: { type: "string", enum: ["region", "temporary", "exact_address"] },
              consent: { type: "boolean", description: "Explicit user consent required before persisting an exact address." },
              purpose: { type: "string", description: "Declared purpose when persisting a sensitive exact address." },
              thread_topic: { type: "string", description: "Optional life-event thread topic this updates." },
              thread_state: { type: "string", description: "Optional new state label on that thread." },
              thread_transition: { type: "string", enum: ["opened", "progress", "completed", "superseded", "cancelled", "note"] },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory_write", readOnly: false },
          async execute(input, host) {
            requireWriter(host)
            const { cutQuote, exactly, grounded, never, enrichFactM1 } = await import("./extract.mjs")
            const { addressRetentionRequested, retentionDenied, turns } = await import("./sessions.mjs")
            const sessionID = host?.sessionID
            const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
            const said = turns(db, sessionID, -1).filter((t) => t.role === "user").slice(-3)
            const from = said.reverse().find((t) => grounded(input.quote, t.text))
            if (!from) throw refuse("The quote is not in the user's recent messages: remember only what they asked for, in their words.", "invalid_arguments")
            if (retentionDenied(from.text) || memory.store.workingIgnored(sessionID, from.seq))
              throw refuse("The speaker limited or withdrew this source. A new user statement is required to keep it.", "source_withdrawn")
            // Core's notice where the user took words back is no word of theirs: never kept as a memory, nor counted as a quote (the
            // 5.201 run kept "[withdrawn: the user erased this]" three times)
            const notices = (t) => CORE_NOTICES.some((n) => String(t ?? "").includes(n))
            if (notices(input.text) || notices(input.condition))
              throw refuse("That holds Core's notice of words the user took back, not anything they said: keep only their own words, without it.", "invalid_arguments")
            if (!String(CORE_NOTICES.reduce((q, n) => q.split(n).join(" "), String(input.quote ?? ""))).replace(/[\s\p{P}]+/gu, ""))
              throw refuse("Those words were taken back by the user; nothing of them is kept.", "source_withdrawn")
            // A quote must say something: long enough to be the user's request, or sharing words with the fact (Claude review on
            // #73, round 2: "我们" in the message let any sentence in). Said what is wrong: a long quote in another language than
            // the memory backs nothing by its words (the 5.201 run: an English quote, a Chinese memory, "too short" three times)
            if (!quoteBacks(input.quote, input.text))
              throw refuse(
                quoteBacks(input.quote, input.quote) && String(input.quote ?? "").replace(/[\s\p{P}]+/gu, "").length >= 8
                  ? "The memory's text shares no words with the quote: write it in the user's own words, in the language of the quote (\"The user collects stamps\" for \"I collect stamps\")."
                  : "The quote is too short to show the user asked for this: quote the words in which they said it.",
                "invalid_arguments",
              )
            // Everything kept with the fact is checked, its condition too (Codex on #73: a pairing code in `condition`).
            const why = never(input.text) ?? never(input.quote) ?? never(input.condition ?? "")
            if (why) throw refuse(`Not kept: it looks like ${why.replace("_", " ")}, which memory never keeps.`, "never_kept")
            if (separateValues(input.quote) || separateValues(input.text))
              throw refuse("Nothing was kept. Record each statement separately with memory_remember. For each one use only its own clause as quote, not the full message.", "separate_statements")
            // What Core would take out of it as erased words is not written to be taken out again unseen: said in the very message
            // that asked for an erase, it is that message's words, which Core cannot tell from the request (the 5.183 run: "remember,
            // quoting me: I collect stamps" beside the go-ahead to erase the memory that said it, kept, then gone with the apply).
            // Said again in a message of its own after the erase, it stands there and is kept. Screened as made from the words of the
            // message the quote is in (Core's `of`): said after the request was reviewed, in the message that confirms it too, it is
            // the user's own and stands (the 0c9a79e run: "red is …, the code is …" said again after a whole-message erase was
            // refused, screened as loose words against the erased message's marks); said in the request itself, it goes with it.
            if (sessionID) {
              const asked = [input.text, input.condition ?? ""]
              const of = asked.map(() => ({ from: [{ seq: from.seq, quote: String(input.quote) }] }))
              const shown = memory.options.screen ? await memory.options.screen(sessionID, asked, "erase", of) : asked
              if (shown.some((v, i) => v !== asked[i]))
                throw refuse("Not kept: these words go with what the user just had erased. Tell the user so, and ask them to say what is to stay again in a message of its own; it is remembered from that message.", "erased_with_it")
            }
            // What it replaces: facts this session could forget (reader.mayForget: its project and tiers), in force or waiting, with
            // the copies of each. The new one takes their place: where it is not said otherwise, their section, kind, project and slot.
            const reader = readerOf(host, { named: false }), old = []
            for (const id of new Set(input.replaces ?? [])) {
              const was = memory.store.fact(id)
              if (!was || !reader.mayForget(was) || !["active", "candidate", "disputed"].includes(was.status))
                throw refuse(`Nothing was kept: ${id} is no memory in force that this session may change. Take the ids from memory_search (facts, "f_…").`, "not_found")
              old.push(was)
            }
            const replaces = [...new Set(old.flatMap((was) => [was, ...memory.store.copiesOf(was).filter(reader.mayForget)]).filter((f) => ["active", "candidate", "disputed"].includes(f.status)).map((f) => f.id))]
            const was = (key) => (old.length && old.every((f) => f[key] === old[0][key]) ? old[0][key] : undefined)
            // A rule for this project stays this project's (Codex on #73: "这个项目只用 pnpm" became a rule everywhere).
            const { condition: cleanCondition } = await import("./extract.mjs")
            const local = input.scope === "project" || (input.scope !== "global" && String(was("scope") ?? "").startsWith("repo:")) || (input.scope !== "global" && PROJECT_WORDS.test(`${input.text} ${input.quote}`))
            // The session's project: its folder's, or the one its words and work named (kept under the name memory has for it).
            const project = local ? projectAt(sessionID, directoryOf(sessionID)) : null
            if (local && !project) throw refuse("This session is not in a project folder: say it for all projects, or open the project first.", "invalid_arguments")
            // The same gate as what is read from conversations: a sensitive category is kept only where the user opened its
            // section, and then marked so every reader applies it (Claude review on #73: "记住我在吃抗抑郁药" went into every request).
            const { SPECIAL, specialAllowed } = await import("./store.mjs")
            const section = input.section ?? was("section") ?? "preferences"
            const words = `${input.text} ${input.quote} ${input.condition ?? ""}`
            const special = section === "health" || SPECIAL.test(words)
            // Consent follows what the words are about, not only the section given (Codex on #73): a diagnosis quoted for a
            // communication preference needs health open, as extraction's check() asks.
            if ((special && !memory.allowSpecial().includes(section)) || !specialAllowed(words, memory.allowSpecial()))
              throw refuse(
                "Not kept: it touches a sensitive category (health, beliefs, …) and the user has not opened that section of memory. They can open it in Memory's settings first.",
                "special_not_allowed",
              )
            const rawFact = {
              ...(special ? { sensitivity: "special" } : {}),
              ...(project ? { scope: `repo:${project}` } : {}),
              ...(cleanCondition(input.condition) ? { condition: cleanCondition(input.condition) } : {}),
              kind: input.kind ?? was("kind") ?? (input.slot ? "profile" : "preference"),
              section,
              // The slot name passes the firewall too (Codex on #73: every kept string the model gives does).
              slot: input.slot && /^[a-z]+(?:\.[a-z0-9_]+){1,3}$/.test(input.slot) && !never(input.slot) ? input.slot : (was("slot") ?? null),
              text: String(input.text).trim().slice(0, 400),
              certainty: "stated",
              confidence: 1,
              confirmed: true,
              ...(input.occurred ? { occurred: input.occurred } : {}),
              ...(input.location_tier ? { location_tier: input.location_tier } : {}),
              ...(input.thread_topic ? { thread_topic: input.thread_topic, thread_state: input.thread_state ?? null, thread_transition: input.thread_transition ?? "progress" } : {}),
              evidence: [{ seq: from.seq, source_message_id: from.id ?? null, ...cutQuote(exactly(input.quote, from.text), 200), at: from.at, ...(from.tz || input.tz ? { tz: input.tz ?? from.tz } : {}) }],
            }
            const enriched = enrichFactM1(rawFact, {
              tz: input.tz ?? from.tz ?? null,
              provenance: "user_asserted",
              consent: input.consent === true && said.some((t) => t.seq >= from.seq && addressRetentionRequested(t.text) &&
                (t.seq === from.seq || /地址|住址|address/i.test(t.text))),
              purpose: typeof input.purpose === "string" && input.purpose.trim() ? input.purpose.trim() : null,
              source: "memory_remember",
            })
            if (enriched.blocked) {
              throw refuse("Not kept: exact street or home addresses require explicit consent and declared purpose.", "exact_address_requires_consent")
            }
            const fact = enriched.fact
            const { reconcile } = await import("./extract.mjs")
            const counts = await reconcile({
              replaces,
              may: reader.mayForget,
              store: memory.store,
              ask: async () => ({ decisions: [] }),
              candidates: [fact],
              session: sessionID,
              // The same words already kept (same project and condition) gather this evidence instead of a second copy.
              neighbours: memory.neighbours,
              actor: "user",
            }).catch((error) => {
              if (error?.code !== "NOT_THEIRS") throw error
              throw refuse("Nothing was kept: this takes the place of a memory that this conversation may not change. Memory reads the user's own words here afterwards and settles it by itself; or they say it in a chat.", "not_this_session")
            })
            memory.publishCards()
            state.recalled.clear()
            const { id, replaced, ...tally } = counts
            return receipt(result("Remembered", { kept: true, ...tally, ...(replaced?.length ? { replaced: replaced.map((was) => ({ id: was, text: memory.store.fact(was)?.text })), note: "What was replaced is history. If it also said something that still holds, remember that as well." } : {}) }),
              result("Remembered", { kept: true, ...tally }, []))
          },
        })
        editor.add({
          name: "memory_forget",
          description:
            "Remove what the user wants gone from memory (\"忘掉…\", \"别记…\", \"forget…\"): it takes back the words themselves, with the message they were said in. Not for a value that changed or was wrong: that is memory_remember with `replaces`. Give the ids from memory_search, or a query to find them first. " +
            "It is forgotten from now on, with its copies: never shown again, an older conversation read later does not bring it back, the turns it came from (and the assistant's reply right after that repeats it) no longer come up in conversation search and that conversation's summary goes. Forgetting never brings an older value back: the value stays empty until the user says a new one. " +
            "Without erase the words stay in the file; erase:true removes them, those turns and such replies for good. " +
            "Choose only IDs supported by the specific statement requested. If a record combines it with other statements, look for a narrower ID. Never confirm collateral removal. If no precise ID exists, stop and explain the scope to the user. " +
            "revert:true only when the user explicitly asks to undo a wrong change (\"刚才记错了，改回之前的\", \"undo that change\"): the value is taken back as a mistake and the one before it holds again. " +
            "held + resolve, only on the user's own decision when a request was refused because of a held erase (\"held #N\"): an erase whose message changed after its review, decided \"keep\" (nothing more of that erase is taken back: its words stay where they still are, in the message and its copies) or \"whole\" (each changed message goes whole); or one an older Memory made whose message is gone and whose copies cannot be told, decided \"keep\" (otherwise it is done once the user deleted the conversations that may hold it).",
          input: {
            type: "object",
            additionalProperties: false,
            required: ["why"],
            properties: {
              why: { type: "string", enum: ["unwanted", "changed"], description: "unwanted: the user does not want it remembered (or, with revert, wants a change undone). changed: they gave a corrected or new value to hold in its place. Something that no longer holds, with nothing named in its place (\"I no longer use it\"), is unwanted." },
              ids: { type: "array", items: { type: "string", maxLength: ID_CHARS }, maxItems: IDS_MAX },
              query: { type: "string" },
              erase: { type: "boolean" },
              confirm: { type: "string", description: "With erase: the review_token the first call gave, once the memory's words were told to the user from it; the same ids." },
              revert: { type: "boolean" },
              held: { type: "integer", description: "The N of a refusal's \"held #N\", with resolve: only as the user decides." },
              resolve: { type: "string", enum: ["keep", "whole"], description: "With held: keep, nothing more of it is taken back, its words stay where they still are; whole (only for a held erase whose message changed after its review), each changed message goes whole." },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory_write", readOnly: false },
          async execute(input, host) {
            // The request's reader, of this session's project only (not a project the message names): what it may find, and
            // what it may take back (reader.mayForget: project and tiers).
            const reader = readerOf(host, { named: false })
            // A held erase (an older Memory's, with no exact place: withdraw.mjs deliver), decided by the user (139a 2)
            if (input.held !== undefined) {
              requireWriter(host)
              // decided before (a retry, or after a failure past the decision): what was said then, again (213a 1)
              const core = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
              // The in-process store does not own the erase worker's fork lookup.
              // Query Core even when no withdrawal receipt exists yet.
              const copies = copiesIn(core, (s, q) => memory.store.heardOf(s, q))
              const visible = (n, before, how = input.resolve) => {
                const current = readerOf(host, { named: false })
                if (!memory.store.heldVisible(n, current, before, copies, how)) throw refuse("There is no such held erase to decide.", "not_found")
              }
              visible(input.held)
              const tell = (n, how, decided, mine = false) => {
                visible(n, decided.receipt, decided.resolved)
                const now = memory.store.withdrawalState(n)
                const before = decided.receipt ?? { messages: [], withdrawals: 0, rows: [] }
                const already = before.messages.length ? ` Taken back before this decision, of this erase: ${before.messages.length} message(s)${before.unresolved ? ", and copies in forks that could not be told" : ""}; those stay taken back.` : before.unresolved ? " Copies in forks that could not be told may have been taken back before this decision." : ""
                const told = (!mine || decided.resolved !== how ? `It was decided before: ${decided.resolved}.` : how === "whole" ? "Each changed message goes whole." : "Nothing more of this erase is taken back: its words stay where they still are.") + already
                return result(told, { held: n, resolved: decided.resolved, done: now.sent, outcome: now.outcome, taken_before: before })
              }
              const decided = memory.store.heldDecision(input.held)
              if (decided && reader.session(decided.session_id)) return tell(input.held, input.resolve, decided)
              const held = memory.store.withdrawalState(input.held)
              if (input.resolve !== "keep" && !(held?.changed && input.resolve === "whole"))
                throw refuse(held?.changed ? "A changed erase is decided keep or whole." : "An older Memory's held erase is decided keep; otherwise it is done once the conversations that may hold it are deleted.", "invalid_arguments")
              // only one of a conversation this session may see
              if (!held?.held || !reader.session(held.session_id)) throw refuse("There is no such held erase to decide.", "not_found")
              if (held.resolved) return result(`It was decided before: ${held.resolved}.`, { held: input.held, resolved: held.resolved, done: held.sent, outcome: held.outcome })
              held.n = input.held
              // what was decided is what the row says: another decision may have come first (140a 3)
              // decided in Core's hold, and what of the same erase Core holds read in it: no record of it is half done meanwhile, and
              // one Core stopped in the middle of stands as a pending note it completes; one it never recorded is not said (211a 2)
              // what Core holds of the erase, this row's own included, is read first: where it cannot be read, nothing is decided and
              // the user is told so (212a 1, 2)
              // the decision and its receipt are one write: after it, whatever fails, it is said as decided (213a 1)
              let mine = true
              try {
                mine = await memory.ordered(() => memory.store.db.transaction(() => {
                  if (reader.onlySession == null && isolated(host.sessionID))
                    throw refuse("Read access changed before this decision.", "memory_access_changed")
                  const before = memory.store.takenIn(held.n, holdsLine(core), forkCopiesOf(core, (s, q) => memory.store.heardOf(s, q)))
                  visible(held.n, before)
                  return memory.store.resolveHeld(held.n, input.resolve, before)
                }).immediate(), { always: true })
              } catch (error) {
                if (error?.metadata?.failure) throw error
                if (!memory.store.heldDecision(held.n)) throw refuse(`Nothing was decided: what of this erase Core already took back could not be read (${error?.message ?? error}). Try again.`, "unavailable")
              }
              await sendWithdrawals().catch(() => {})
              const now = memory.store.heldDecision(held.n)
              if (!now) throw refuse("Nothing was decided. Try again.", "unavailable")
              return tell(held.n, input.resolve, now, mine)
            }
            // the ids of one call, bounded before anything is done with them on this thread (258a 2)
            if (Array.isArray(input.ids) && (input.ids.length > IDS_MAX || input.ids.some((id) => String(id).length > ID_CHARS)))
              throw refuse(`Nothing was removed: give at most ${IDS_MAX} ids in one call, as memory_search gives them; forget the rest in another call.`, "invalid_arguments")
            if (!input.ids?.length) {
              if (!input.query) throw refuse("Give ids (from memory_search) or a query.")
              // History too: an old copy of a value is the user's to erase as well (Claude review on #73, round 15).
              // Everything the cards show, waiting and expired facts too (round 16: a candidate shown as 待确认 could not be found,
              // and was promoted later).
              const found = await memory.recall.search(String(input.query), { reader, limit: 8, deadlineMs: 5000, history: true, statuses: ["active", "superseded", "disputed", "candidate", "expired"] })
              const recent = workingFor(host, { query: String(input.query) })
              return result("Which ones?", {
                forgotten: [],
                candidates: [...reader.take(found.results, "visible", Infinity, (row) => row.fact).map((row) => brief(row)), ...(recent ? [asWorking(recent)] : [])],
                note: "Nothing was removed yet: call again with the ids of those the user means.",
              })
            }
            requireWriter(host)
            if (input.why === "changed" && !input.revert)
              throw refuse("Nothing was removed. A forget takes back the user's words, and everything else they said in that message goes out of reach with them. If the user named a value that holds now in its place, call memory_remember with it and these ids in `replaces`. If they asked to forget it and named nothing in its place, call memory_forget again with why: \"unwanted\".", "use_replaces")
            // No forget without the tombstone key: it would not hold once the key is back (round 29).
            if (memory.readingPaused()) throw refuse(memory.readingPaused(), "tombstone_key_missing")
            if (input.revert && input.ids.some((id) => String(id).startsWith("working:")))
              throw refuse("This recent quote has no durable version to undo. A forget can withdraw the quote.", "invalid_arguments")
            // An erase of a memory: what it says, what goes with it and what else stays, before anything goes. After the erase its
            // words are out of every request, this one's next too, so they cannot be told from its result (177a 5). The erase is
            // of what was reviewed: the same ids, each as it was then, with the same readings going with it, in the same
            // conversation, checked again where it is done (179a 4); anything else is reviewed again (178a 3).
            // The review and the forget itself are worked out away from this thread (forget-plan.mjs, erase-apart.mjs; 257a 1): this
            // thread keeps serving every other request meanwhile, and nothing of it waits for the clock.
            const erasing = !!input.erase && !input.revert
            // the user's turn now, and the review the confirmation answers: an erase is asked for when it is first reviewed, and what the
            // user says after that (in the turn that confirms it: "go ahead; red is …, keep it") is said after it, theirs (5.190 run)
            const turnNow = () => (host?.sessionID ? { session: host.sessionID, seq: (() => { try { return memory.store.userTurnNow?.(host.sessionID) ?? null } catch { return null } })() } : null)
            const entry = erasing && input.confirm ? state.reviews.get(String(input.confirm)) : undefined
            // carried on only for the same erase: the same ids in the same conversation (189a 2: another memory's token gave a new
            // request the old one's time and turn)
            const ids = JSON.stringify([...input.ids].map(String).sort())
            const same = entry && entry.session === (host?.sessionID ?? null) && entry.ids === ids
            // the confirmation of a review, its ids corrected (one mistyped, one added), goes on with that erase: it was asked when that
            // review was, in its request (the 0c9a79e run: reviewed anew in the turn that said again what stays, that turn was taken
            // for the request and its words went with the erase). Only by that review's own token: a call without one is a request of
            // its own, marked where it is asked (207a 2: an abandoned review gave a later request its turn); and another memory's
            // token is too (189a 2)
            const own = new Set(input.ids.map(String))
            const kept = (id) => memory.store.factThere(id)
            const before = !same && erasing && entry && entry.session === (host?.sessionID ?? null) && JSON.parse(entry.ids).some((id) => own.has(id) && kept(id)) ? entry : undefined
            const askedAt = same ? { at: entry.at, turn: entry.turn } : before ? { at: before.at, turn: before.turn } : { at: Date.now(), turn: turnNow() }
            const reviewed = entry?.bound
            if (erasing && input.confirm) state.reviews.delete(String(input.confirm))
            // the recent statements named, as this conversation holds them now
            // one forget at a time, its withdrawals published before the next is worked out: a publish never waits for another's work
            const worked = await oneForget(async () => {
              // Re-evaluate after queueing. Never widen the admission decision.
              if (!isolated(host?.sessionID) && await restricted(host?.sessionID, host))
                throw new Error("Read access changed before the request. Nothing was removed.")
              const workingRefs = input.ids.filter((id) => String(id).startsWith("working:")).map((id) => [String(id), workingSpec(host, String(id))]).filter(([, spec]) => spec)
              // its name: what it stages and its receipt are found by it; in flight until answered (store.untellForgets)
              const op = randomUUID()
              ;(state.inFlight ??= new Set()).add(op)
              let out = await forgetApart({ reader: readerRequestOf(host, { named: false }), input, sessionID: host?.sessionID ?? null, workingRefs, askedAt, reviewed, op, owner: state.owner, endAfter: options.eraseEndAfter === true, holdAfterMs: options.eraseHoldAfterMs ?? 0,
                // the cards are written anew where the forget is (its worker), as engine.mjs refreshCards writes them
                cards: options.eraseApart === false ? null : cardsJob() })
              // its worker ended before it answered: done if its receipt was written (with it, in its transaction), else nothing was
              // (258a 1)
              if (out.lost) {
                // read where the forget is worked out (a new worker), never on this thread (263a 2); as Memory stops, not read at all:
                // its receipt stays, and is told at the next start (263a 3). Never "nothing was changed" unless no receipt was read
                const unknown = () => ({ error: { message: "Whether the forget was written could not be read now: it may have been. What it did is told at the next start; search again later.", metadata: { failure: { kind: "refused_policy", code: "erase_outcome_unknown" } }, code: "erase_outcome_unknown" } })
                if (state.stopped) out = unknown()
                else {
                  // tests only: what another connection does between the worker's end and the reading of its receipt
                  if (typeof options.beforeRecover === "function" && testGuardOn()) await options.beforeRecover(memory.store)
                  const rec = await forgetApart({ kind: "recover", op, erasing, cards: options.eraseApart === false ? null : cardsJob() })
                  out = rec.lost || rec.error ? unknown()
                    : rec.recovered ? { ...rec.recovered, cards: rec.cards }
                    : { error: { ...out.error, message: `${out.error.message}; nothing was changed`, code: "erase_not_plannable" } }
                }
              }
              if (out.review || out.error) return { out, op }
              // what is kept in memory only is let go once the forget is written
              for (const session of out.dropping) state.working.drop(session)
              if (out.later) memory.store.later?.()
              // what it queued for Core, published as Core records a withdrawal: after every request under way has gone, none
              // admitted meanwhile (132a 2, 133a 2). Until then it was never sent, and held back what Memory reads of those words.
              let unpublished = null
              try { await publishPaged(memory.store, out.staged, underWithdrawal) } catch (error) { unpublished = error }
              // its receipt is taken away once the answer is made (below): until then a failure leaves it to be found (262a 3)
              return { out, unpublished, op }
            })
            const { out, unpublished, op } = worked
            // not answered as done: what its receipt holds, if any, is told at the next start (store.untellForgets)
            if (out.error || out.review) state.inFlight?.delete(worked.op ?? null)
            if (out.error) {
              const error = Object.assign(new Error(out.error.message), out.error.metadata ? { metadata: out.error.metadata } : {}, out.error.code ? { code: out.error.code } : {})
              // it may have been written: said so whether or not Memory is still open (264a 2)
              throw out.error.code === "erase_outcome_unknown" ? toldAnyway(error) : error
            }
            if (out.review) {
              const { bound, ...told } = out.review
              // from now on the turn that asks for it is not read for memories, confirmed or not (5.198 run): marked once the review
              // came back, before it is told (259a 2: marked by a worker that ended before answering, nothing was said of it)
              // with its own receipt: kept until Core holds this answer; lost, the user is told the turn is set apart (266a 2)
              memory.store.markRequestTurn(askedAt.turn, { op, owner: state.owner, session: host?.sessionID ?? null })
              const token = randomUUID()
              state.reviews.set(token, { bound, session: host?.sessionID ?? null, ids, ...askedAt })
              while (state.reviews.size > 64) state.reviews.delete(state.reviews.keys().next().value)
              // Memory closed meanwhile: the review is not handed out, and what was done is said, without a word of Memory (260a 1)
              const handed = receipt(result("Not erased yet", { ...told, review_token: token }, null, out.sources ?? []),
                result("Not erased yet", {
                  forgotten: [],
                  review_not_handed: true,
                  note: "Nothing was erased, and the review could not be handed over: Memory or its read access changed while it was made. The message that asked for the erase is no longer read for memories. Ask for the erase again in a moment.",
                }, null, []))
              // its name in the answer: Core holding it retires the review's receipt (inventory)
              for (const a of [handed, receiptOf(handed)]) if (a?.metadata) a.metadata.forget_op = op
              state.inFlight?.delete(op)
              return handed
            }
            // what follows the forget never replaces what is told of it: a failure here tells the forget by its ids (262a 3)
            let answer
            try {
              const { done, stale, missing } = out
              const besides = new Map(out.besides)
              // the cards: written by its worker; here only where it ran on this thread, or its worker could not (later, as any change's)
              // — a failure never undoes what was written, nor what is told of it (262a 3)
              let cardsLater = false
              if (done.length && out.cards !== true) {
                try {
                  if (options.eraseApart === false) memory.publishCards()
                  else cardsLater = true
                } catch { cardsLater = true }
                if (cardsLater) cardsAgain()
              }
              // What was recalled for a message before is recalled again: a fact gone must not come back from the cache (Codex, #73).
              state.recalled.clear()
              // Core stops handing it to a model too (ACP originals, Trace evidence): L3 Stage A. One that fails is sent again
              let delivered = null
              try { delivered = await sendWithdrawals() } catch { delivered = null }
              for (const d of done) besides.delete(d.id)
              // one changed since it was written of (a worker lost before it answered): named, not told as it is now (260a 3)
              const left = [...besides].map(([id, text]) => (typeof text === "string" ? { id, text } : { id, changed: true }))
              // what went with what was asked: told as such, for the user to say again what was to stay (180a 4)
              const withIt = done.filter((d) => !input.ids.includes(d.id)).map((d) => d.id)
              // what Core has not taken yet: kept out of every request until it has, and sent again (sendWithdrawals)
              const unsent = done.length ? (delivered?.waiting ?? memory.store.waitingWithdrawals()) : 0
              const erased = done.length && input.erase && !input.revert
              if (erased && delivered?.sent && !state.stopped) void state.afterErase?.()
              const open = erased ? memory.store.unfinished() : null
              // what came of it, the same whether or not Memory's words may still go with it
              const title = done.length ? "Forgotten" : "Nothing was forgotten"
              const rest = [...stale, ...missing.map((m) => m.id)]
              const outcome = {
                ...(open ? { in_the_file: open } : {}),
                // the profile cards still show it until they are written again, in a moment (262a 3)
                ...(cardsLater && done.length ? { cards_later: true, cards_note: "Memory's profile cards still list it until they are written again, in a moment; nothing else of it is used." } : {}),
                // what it queued for Core could not be published as Core records a withdrawal: it is, at the next sending (sendWithdrawals)
                ...(unpublished && done.length ? { not_yet_asked: true, not_yet_asked_note: "Memory has forgotten it, but Core has not been asked yet to take the user's words back from the conversation: it is asked again in a moment. Tell the user so; do not say it is gone from the conversation." } : {}),
                ...(unsent ? { not_yet_in_the_conversation: unsent, not_yet_note: `Memory has forgotten it, but the conversation still holds the user's words in ${unsent} place(s): Core has not confirmed taking them back yet. Until it has, no request of a conversation that holds them is sent to a model, and they are sent to Core again. Tell the user so; do not say it is gone from the conversation.` } : {}),
                ...(withIt.length ? { went_with: withIt, went_with_note: "These went with it: the same value read again, or a reading of nothing but the words taken back. Tell the user, and ask them to say again, in a message of their own, what should stay." } : {}),
                ...(rest.length ? { unavailable: rest, unavailable_note: "Nothing was removed for these: they are gone already, expired, or not this session's to forget. Search again for what is there now." } : {}),
              }
              answer = receipt(result(title, { forgotten: done, ...outcome, ...(erased ? { scope: "What the user said is erased, with what repeats it. A command's recorded output or a file that states the same by itself is a record of its own and stays findable; deleting that conversation removes it. Do not promise more than this." } : {}), ...(left.length ? { still_kept: left, still_kept_note: "Kept from the same words of the user's. Forget these too if they say what the user took back; otherwise leave them." } : {}) }, null, out.sources ?? []),
                result(title, { forgotten: done.map(({ id }) => ({ id })), ...outcome, note: "This is what was done. What was kept is named by id only, and whether more was kept from the same words is not said: Memory is busy clearing its file. Search again later if it matters." }, null, []))
            } catch (error) {
              const ids = (out.done ?? []).map(({ id }) => ({ id }))
              answer = receipt(result(ids.length ? "Forgotten" : "Nothing was forgotten", { forgotten: ids, unfinished: true, note: `This is what was done. What should have followed it could not be finished now (${String(error?.message ?? error).slice(0, 200)}): it is at the next start, or the next change. Search again later if it matters.` }, null, out.sources ?? []),
                result(ids.length ? "Forgotten" : "Nothing was forgotten", { forgotten: ids, unfinished: true, note: "This is what was done. What should have followed it could not be finished now." }, null, []))
            }
            // answered: its receipt stays until Core holds the answer, which carries its name (forget_op); taken stock of in a worker
            // (inventory), and told at a later start if its Memory went without it (264a 3, 265a 1)
            if (op) for (const a of [answer, receiptOf(answer)]) if (a?.metadata) a.metadata.forget_op = op
            // Claim pending notices only after the last asynchronous policy
            // check. A limited answer leaves them for an authorized reader.
            if (op) beforeHandover(answer, () => {
              try {
                const rows = memory.store.claimWhole(op, state.owner, host?.sessionID ?? null)
                if (!rows.length) return
                for (const part of [answer, receiptOf(answer)]) {
                  part.output.whole_message = rows.map(({ session, seq, kind }) => ({ session, seq, kind }))
                  part.output.whole_message_note = WHOLE_NOTE
                  part.content = JSON.stringify(part.output)
                }
              } catch { /* unsuccessful claim stays untold; never replay the write */ }
            })
            state.inFlight?.delete(op)
            return answer
          },
        })
      }),
    )

    // Before a change or a command that changes something: what failed before with the same parameter, or with two of its names,
    // stops it once; the user's rules about what it changes, and a failed approach it only comes near, come with its answer,
    // once in a session. A call that only reads gets nothing (action.mjs).
    const acks = createAcknowledgements()
    const told = createTold()
    const notesFor = new Map()
    cleanups.push(
      await gated.hook("execute.before", async (event, lease) => {
        if (options.enabled === false || options.actionRecall === false || !WATCHED.has(String(event?.tool))) return
        // Memory turned off for this session: nothing is shown and nothing recorded as shown, as for the profile and recall
        // (Claude review on #73, round 2: a stop and its injection record still came).
        if ((await restricted(event.sessionID, event)) || memory.store.get(`off:${event.sessionID}`) === "1") return
        root(event.sessionID)
        const here = projectAt(event.sessionID, directoryOf(event.sessionID))
        const where = setting({ directory: directoryOf(event.sessionID), entries: [], ...(here ? { project: here, scopes: scopesOf(memory.store, here) } : {}) })
        // The reader of an unasked recall (access.mjs): the sections open now and, for an engineering agent, the shared tier only.
        const found = recallForAction(memory.store, {
          tool: String(event.tool),
          input: event.input ?? {},
          scopes: where.scopes ?? [],
          reader: readerFor(memory.store, { agent: roleNow({ sessionID: event.sessionID, agent: event.agent }), mode: "auto", allowSpecial: memory.allowSpecial() }),
        })
        if (found.stop.length) {
          const key = `${event.sessionID}\u0000${event.tool}\u0000${JSON.stringify(event.input ?? {}).slice(0, 4000)}`
          if (acks.first(key)) {
            recordInjected(memory.store, event.sessionID, found.stop)
            const text = stopMessage(found.stop)
            throw Object.assign(new Error(text), { metadata: { failure: { kind: "refused_policy", code: "memory_anti_pattern" }, handed: { sources: memory.store.originsOf(found.stop.map((item) => item.fact?.id)), text } } })
          }
        }
        if (found.notes.length) {
          notesFor.set(event.executionID ?? event.id, { notes: found.notes, lease })
          if (notesFor.size > 200) notesFor.delete(notesFor.keys().next().value)
        }
      }),
    )
    cleanups.push(
      await gated.hook("execute.after", async (event) => {
        const navigation = ["appsandbox_sandbox_screenshot", "appsandbox_sandbox_click"].includes(String(event.tool)) &&
          event.result?.metadata?.mcp?._meta?.["opencode.cu.navigation.v1"]
        const procedure = String(event.tool).startsWith("appsandbox_sandbox_") && procedureKind(event)
        if (options.enabled !== false && options.cuProcedures !== false && (navigation || procedure) && !(await restricted(event.sessionID, event)) &&
            memory.store.get(`off:${event.sessionID}`) !== "1" && !memory.readingPaused()) {
          try {
            const directory = directoryOf(event.sessionID)
            // Unknown Native identities and sessions with an unknown message cannot create a durable observation.
            const msg = state.sessionsDB?.query(
              "SELECT m.seq, s.parent_id FROM session_message m JOIN session_v2 s ON s.id=m.session_id WHERE m.session_id=? AND m.id=? AND m.type='assistant'"
            ).get(event.sessionID, event.messageID)
            if (directory && msg) {
              const agent = event.agent ?? agentOf(event.sessionID)
              const write = (agent === "build" || agent === "chat") && event.readOnly !== true && !msg.parent_id
              const hint = navigation ? guiProcedure(memory.store, event, { directory, seq: msg.seq, write }) : null
              if (hint && event.result.output && typeof event.result.output === "object" && !Array.isArray(event.result.output)) {
                event.result = { ...event.result, output: { ...event.result.output, navigation_hint: hint },
                  content: [...(event.result.content ?? []), { type: "text", text: JSON.stringify({ navigation_hint: hint }) }] }
              }
              // Verified procedures (cognitive Memory, B-4/B-5): learnt, checked or recalled through the same gate.
              const learnt = procedure ? cuProcedure(memory.store, event, { directory, seq: msg.seq, write }) : null
              if (learnt && event.result.output && typeof event.result.output === "object" && !Array.isArray(event.result.output)) {
                event.result = { ...event.result, output: { ...event.result.output, ...learnt },
                  content: [...(event.result.content ?? []), { type: "text", text: JSON.stringify(learnt) }] }
              }
            }
          } catch { /* An unavailable memory store cannot turn an already completed GUI action into a failed input. */ }
        }
        const key = event?.executionID ?? event?.id
        const { notes, lease: found } = notesFor.get(key) ?? {}
        if (!notes) return
        notesFor.delete(key)
        if (!found.live) return // found before the gate was shut: not what Memory has now
        if ((await restricted(event.sessionID, event)) || memory.store.get(`off:${event.sessionID}`) === "1") return
        if (event.status !== "completed" || !event.result) return
        // Said with the first change of the file or unit in this session, not with every one (2026-12-03: the same rule came
        // back under each edit of a file).
        const fresh = notes.filter((note) => told.first(event.sessionID, note.fact.id))
        if (!fresh.length) return
        const content = Array.isArray(event.result.content) ? event.result.content : []
        const text = noteText(fresh)
        event.result = { ...event.result, content: [...content, { type: "text", text }], metadata: { ...event.result.metadata, handed: { sources: memory.store.originsOf(fresh.map((note) => note.fact.id)), text } } }
        recordInjected(memory.store, event.sessionID, fresh)
      }),
    )

    /** The answer a turn ended with may name the code its question was about (orchestrate.mjs answered). */
    const answered = (sessionID) => {
      if (!sessionID || !state.work || !state.gate.open || memory.store.get(`off:${sessionID}`) === "1" || memory.readingPaused?.()) return
      try {
        memory.sourced(() => {
          state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true })
          const rows = state.sessionsDB.query("SELECT id, type, data FROM session_message WHERE session_id = ? AND type IN ('user', 'assistant') AND seq >= (SELECT MAX(seq) FROM session_message WHERE session_id = ? AND type = 'user') ORDER BY seq").all(sessionID, sessionID)
          if (rows[0]?.type !== "user") return
          const agent = rows.length > 1 ? JSON.parse(rows.at(-1).data).agent : undefined
          requireWriter({ sessionID, agent })
          const text = rows.slice(1).flatMap((r) => (JSON.parse(r.data).content ?? []).filter((p) => p.type === "text").map((p) => p.text)).join("\n")
          void state.work.answered({ sessionID, messageID: rows[0].id, agent, text }).catch(() => {})
        })
      } catch { /* a session that may not write, or is gone: nothing is kept */ }
    }

    // Turns that end are read into memory once the session has been quiet; a deleted session's facts go at once.
    const abort = new AbortController()
    cleanups.push({ dispose: () => abort.abort() })
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
          if (event?.type === "session.deleted") {
            const sessionID = event.data?.sessionID ?? event.properties?.sessionID
            // The cards follow at once (Claude review on #73, round 2: a deleted session's fact stayed in preferences.md).
            if (sessionID) {
              state.gate.shut() // before anything that may wait for the file; what is let in next has the session taken out
              state.working.drop(sessionID)
              try {
                // while the file is written anew nothing can be written to it
                if (!memory.away) memory.withdrawSession(sessionID)
              } catch { /* another program had the file: the catch-up takes it out */ }
              void takeDeleted()
            }
            continue
          }
          if (event?.type === "session.content.purged") {
            const sessionID = event.data?.sessionID ?? event.properties?.sessionID
            if (sessionID) {
              state.gate.shut()
              void purge([sessionID])
            }
            continue
          }
          if (/^session\.execution\.(succeeded|interrupted|failed)$/.test(String(event?.type))) {
            const delay = (memory.options.idleMinutes + 1) * 60_000
            const timer = setTimeout(() => void state.runDue?.(), delay)
            timer.unref?.()
            if (String(event.type).endsWith("succeeded") && options.uegWork !== false) answered(event.data?.sessionID ?? event.properties?.sessionID)
          }
        }
      } catch {}
    })()
    state.senders.set(chat, sendPins)
    try {
      // the cards are files of their own: a stop between an erase and their writing, or an older Memory or a copy put back, leaves
      // them with words the store no longer has
      memory.publishCards()
    } catch (error) {
      console.error("memory: the profile cards were not written:", String(error?.message ?? error).slice(0, 200))
    }
    void sendWithdrawals().then(() => sendPins())
    // what was deleted, then what was taken back or erased: one Location does it for all of them
    // Then the file is cleared of them (engine.mjs clearFile), and of what an older Memory or another program left in it. The same
    // again whenever the gate is shut later (something was removed in Core; the file was written anew after an erase; something could
    // not be taken out). It opens the gate when nothing was removed and nobody shut it while it ran (ready.mjs).
    const takeOut = async () => (await new Promise((done) => void takeDeleted(true, done))) && (typeof ctx.withdrawal?.screen !== "function" || (await purge()) === true)
    // What an older Memory took back and did not tell Core (before 2.10, or one running after a rollback) is queued for Core, as Core
    // records a withdrawal (133a 2), before the gate opens: until it is, Memory gives nothing, and the catch-up is tried again (134a
    // 2). Read again from the file each time (what is told already is not queued twice): nothing to keep in between.
    // forgets' receipts taken stock of, in a worker (forget-plan.mjs inventoryReceipts): at each catch-up and every RECEIPTS_MS, so one
    // passed over while its Memory was there, or whose stock-taking failed, is taken again (264a 4, 265a 2)
    const inventory = () => {
      if (state.inventorying || state.stopped) return state.inventorying
      state.inventorying = oneForget(() => forgetApart({ kind: "inventory", ...(options.inventoryPauseMs && testGuardOn() ? { pauseMs: options.inventoryPauseMs } : {}) }))
        .then((r) => {
          if (r?.error || r?.lost || r?.inventory?.unknown) console.error("memory: forgets' receipts not taken stock of yet; tried again:", String(r?.error?.message ?? (r?.lost ? "the worker ended" : "Core could not be read")).slice(0, 200))
          else if (r?.inventory) state.inventoried = true
          return r
        }, () => null)
        .finally(() => (state.inventorying = null))
      return state.inventorying
    }
    state.inventory = inventory
    state.timers.push(setInterval(() => void inventory(), options.receiptsMs ?? RECEIPTS_MS))
    state.timers.at(-1).unref?.()
    const recoverEarlier = () => (state.recovering = recoverEarlierOnce())
    const recoverEarlierOnce = async () => {
      // a forget's receipt left by a process that ended: a forget whose answer never came, told to the user (store.untellForgets;
      // 263a 3). Once, at the start, whatever Core can take
      // in a worker, not waited for: until it has been done once since this start, a request with a receipt left says one is under
      // way, never as though there were none (266a 4)
      void inventory()
      if (state.recovered || typeof ctx.withdrawal?.withdraw !== "function") return true
      try {
        // and what a forget staged before this start and did not publish (the process ended between: store.publishStaged)
        const staged = await publishPaged(memory.store, null, (fn) => memory.ordered(fn, { always: true }))
        // what an older Memory did not tell, and who holds an erase's words: worked out and queued staged in the worker, in one
        // transaction (272a 4, 273a 4); then published a few at a time as Core records a withdrawal (273a 5). None possible (one
        // probe each): nothing to work out. Staged, each holds its conversations back from the moment it is written
        let queued = staged
        if (memory.store.anyEarlier()) {
          const r = await oneForget(() => forgetApart({ kind: "earlier" }))
          if (!r?.earlier || r.error || r.lost) throw new Error(String(r?.error?.message ?? "the worker ended"))
          // written: every conversation it concerns is held by its staged rows, asked by key at admission (undelivered)
          state.owedSessions = () => false
          queued += await publishPaged(memory.store, null, (fn) => memory.ordered(fn, { always: true }))
        }
        state.recovered = true
        if (queued) void sendWithdrawals()
        return true
      } catch (error) {
        console.error("memory: what was taken back earlier is not queued for Core yet; tried again:", String(error?.message ?? error).slice(0, 200))
        return false
      }
    }
    const catchUp = async () => {
      // the file may be written anew on another thread just now (that shut the gate): until it ends no write waits for it at all
      await stage("waiting for Memory's reading to finish", () => memory.idle())
      if (!(await recoverEarlier())) return false
      if (!(await stage("taking deleted and erased words out", () => takeOut()))) return false
      await memory.clearFile()
      return true
    }
    // writes go on waiting briefly until the gate opens (`turned`)
    void state.gate.begin(catchUp)

    return async () => {
      abort.abort()
      for (const c of cleanups) {
        try {
          await c?.dispose?.()
        } catch {}
      }
      await release(state, chat)
    }
}

export { userText }
