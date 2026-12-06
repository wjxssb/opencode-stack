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
import { createMemory } from "./engine.mjs"
import { hostNotice, userText, ATTACHMENT } from "./sessions.mjs"
import { projectOf, quoteBacks } from "./extract.mjs"
import { canonicalProject, scopesOf, inferProject, callPaths } from "./scope.mjs"
import { day, factView, localTime, episodeShown } from "./view.mjs"
import { recordInjected } from "./feedback.mjs"
import { specialAllowed } from "./store.mjs"
import { recallForAction, stopMessage, noteText, createAcknowledgements, createTold, WATCHED } from "./action.mjs"
import { STATUS_EVERY_MS } from "./status.mjs"

const SOURCE = "opencode.memory"
const SHARED = Symbol.for("opencode.memory.v2")
const TICK_MS = 5 * 60_000
/** How long the first request of a message waits for what memory finds by itself (local, some 100 to 300 ms); never for the judge. */
const RECALL_WAIT_MS = 300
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
function shared(options, chat) {
  const existing = globalThis[SHARED]
  if (existing) {
    existing.users++
    existing.chats.add(chat)
    return existing
  }
  const chats = new Set([chat])
  const viaLive = (body, signal) => {
    const live = [...chats].at(-1)
    if (!live) return Promise.reject(new Error("no Location of the plugin is open"))
    return live(body, signal)
  }
  const memory = createMemory({ ...options, chat: viaLive })
  const state = { memory, users: 1, chats, running: null, timers: [], recalled: new Map(), roots: new Map(), projects: new Map(), stopped: false }

  const runDue = async (force = false) => {
    if (state.running || state.stopped) return state.running
    state.running = (async () => {
      try {
        memory.withdrawGone()
        for (const sessionID of memory.due({ force })) {
          if (state.stopped) break
          try {
            await memory.extractOne(sessionID, { force })
          } catch (error) {
            // The model's account said no: the rest waits for the pause, not one failure each.
            // A timeout too (Claude review on #73, round 10): the model may still be working on the abandoned call, and every
            // further one would only pile up on it.
            if (error?.code === "MODEL_UNAVAILABLE" || error?.code === "MODEL_TIMEOUT") break
          }
        }
        if (state.stopped) return
        memory.feedback()
        if (!state.stopped && !(await memory.sleep()) && Date.now() - Number(memory.store.get("upkeep_at") ?? 0) > UPKEEP_MS) await memory.upkeep()
      } catch (error) {
        // A run cut short by shutdown (its database closed under it) is no fault; anything else is logged, never thrown at a
        // timer that discards it (Codex on #73: an unhandled rejection at teardown).
        if (!state.stopped) console.error("memory: background run failed:", String(error?.message ?? error).slice(0, 300))
      } finally {
        state.running = null
      }
    })()
    return state.running
  }
  state.runDue = runDue
  // A quiet minute after start, then every five: reads what became quiet, never during a burst of the user's own work.
  state.timers.push(setTimeout(() => void runDue(), 60_000))
  state.timers.push(setInterval(() => void runDue(), TICK_MS))
  // The TUI's Memory chip (status.mjs): at once, then every minute.
  void memory.publishStatus()
  state.timers.push(setInterval(() => void memory.publishStatus(), STATUS_EVERY_MS))
  for (const timer of state.timers) timer.unref?.()
  globalThis[SHARED] = state
  return state
}

/** The last Location out stops the background work, waits for a run in progress to end (at most DRAIN_MS: a model answer
 *  it waits for is not waited out), then closes the memory (Codex on #73: closing under a running extraction). */
async function release(state, chat) {
  state.chats.delete(chat)
  if (--state.users > 0) return
  state.stopped = true
  for (const timer of state.timers) clearTimeout(timer)
  delete globalThis[SHARED]
  if (state.running) await Promise.race([state.running.catch(() => {}), new Promise((r) => setTimeout(r, DRAIN_MS).unref?.())])
  try {
    state.memory.close()
  } catch {}
}
const DRAIN_MS = 10_000

const brief = (row) => factView(row.fact)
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
/** A passage of a conversation as the tools show it: where, when, who, the words. The conversation's title only where its
 *  summary may be shown under the sections open now (Claude review on #73, round 2: "抑郁症用药复诊" beside a passage). */
const passage = (row, allow = []) => ({
  session: row.chunk.session_id,
  title: (() => {
    const e = globalThis[SHARED]?.memory.store.episode(row.chunk.session_id)
    return e?.title && episodeShown(e, allow) ? e.title : null
  })(),
  at: new Date(row.chunk.at).toISOString().slice(0, 16).replace("T", " "),
  who: row.chunk.role === "user" ? "user" : "assistant",
  relevance: Math.round(row.relevance * 100) / 100,
  text: row.chunk.text.length > 700 ? row.chunk.text.slice(0, 700) + "…" : row.chunk.text,
})
/** A passage that only came nearest: shorter, and said to be weak. */
const weakPassage = (row, allow = []) => {
  const view = passage(row, allow)
  return { ...view, match: "weak", text: view.text.length > WEAK_CHARS ? view.text.slice(0, WEAK_CHARS) + "…" : view.text }
}
/** Words that tie what is said to the project at hand. */
const PROJECT_WORDS = /(?:这个|本|该|此)(?:项目|仓库|工程|repo)|\bthis (?:project|repo(?:sitory)?|codebase)\b|\bin this repo\b/i
const result = (title, value) => ({ title, output: value, content: JSON.stringify(value), metadata: { memory_origin: true } })
const refuse = (message, code = "invalid_arguments") =>
  Object.assign(new Error(message), { metadata: { failure: { kind: code === "invalid_arguments" ? "invalid_arguments" : "refused_policy", code } } })
const range = (input) => ({ since: localTime(input.since), until: localTime(input.until, { end: true }) })
// Whether a quote backs a fact: the rule is extraction's too (extract.mjs).
export { quoteBacks }

export default {
  id: SOURCE,
  async setup(ctx) {
    const options = ctx.options || {}
    const chat = (body, signal) => ctx.generate.chat(body, { signal })
    const state = shared(options, chat)
    const { memory } = state
    const cleanups = []

    /** Whether a session is one of the user's own top sessions (subagents get no profile: they work for the main agent). */
    const root = (sessionID) => {
      if (state.roots.has(sessionID)) return state.roots.get(sessionID)
      let value = true
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        const found = db.query("SELECT parent_id, directory FROM session_v2 WHERE id = ?").get(sessionID)
        value = !found?.parent_id
      } catch {}
      state.roots.set(sessionID, value)
      if (state.roots.size > 500) state.roots.delete(state.roots.keys().next().value)
      return value
    }

    /** The session's folder now: read each time (one indexed row), since a session can move to another project (Codex, #73). */
    const directoryOf = (sessionID) => {
      try {
        const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
        return db.query("SELECT directory FROM session_v2 WHERE id = ?").get(sessionID)?.directory ?? null
      } catch {
        return null
      }
    }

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

    cleanups.push(
      await ctx.session.hook("context", async (input) => {
        if (options.enabled === false || !root(input.sessionID)) return
        const off = memory.store.get(`off:${input.sessionID}`) === "1"
        const directory = directoryOf(input.sessionID)
        const latest = [...(input.messages ?? [])].reverse().find(own)
        const project = projectAt(input.sessionID, directory, { message: latest?.id ?? (latest ? typed(latest) : ""), text: latest ? typed(latest) : "", entries: input.runtimeContext?.entries, messages: input.messages })
        if (Array.isArray(input.system) && !off) {
          const { text } = memory.profile(project)
          if (text) input.system.push({ type: "text", text })
        }
        if (off || options.autoRecall === false || !input.runtimeContext || input.runtimeContext.version !== 1) return
        const [query, previous] = userTexts(input.messages)
        if (!query) return
        // One recall per message of the user's: the steps of its turn reuse it.
        // One recall per message of the user's (its id), not per text: the same words asked again later are a new question
        // against the memory as it is then (Codex on #73).
        const asked = [...(input.messages ?? [])].reverse().find(own)
        const key = `${input.sessionID}\u0000${directory}\u0000${asked?.id ?? ""}\u0000${query}`
        let entry = state.recalled.get(key)
        if (!entry) {
          const where = setting({ directory, entries: input.runtimeContext.entries, previous, ...(project ? { project, scopes: scopesOf(memory.store, project) } : {}) })
          const began = Date.now()
          entry = { steps: 0, began, settled: false, value: null, row: null, recorded: false }
          entry.promise = memory.recall
            .auto(query, { deadlineMs: options.deadlineMs ?? 900, exclude: new Set(memory.profile(project).ids), session: input.sessionID, context: where })
            .catch(() => ({ facts: [], reason: "failed" }))
            .then((value) => {
              entry.value = value
              entry.settled = true
              // Every decision is kept (why nothing, or what was chosen from which candidates, and how long it took), so that
              // what comes unasked can be graded later; a store closed meanwhile keeps none.
              try {
                entry.row = memory.store.recordRecall({
                  at: began,
                  session: input.sessionID,
                  message: asked?.id ?? null,
                  project: where.project ?? null,
                  reason: value.facts?.length ? null : (value.reason ?? "nothing"),
                  candidates: value.candidates ?? [],
                  picked: (value.facts ?? []).map((row) => row.fact.id),
                  retrieval_ms: value.ms ?? null,
                  judge_ms: value.judged ?? null,
                  settled_ms: Date.now() - began,
                })
              } catch {}
              return value
            })
          state.recalled.set(key, entry)
          if (state.recalled.size > 200) state.recalled.delete(state.recalled.keys().next().value)
        }
        entry.steps++
        // The request never waits for the judge (2026-12-03: every message waited 3.5 s for a judge that never answered in time).
        // The first step of a message waits a moment, as long as finding by words and meaning takes; what is not there by then
        // is left out of this step, and a later step of the same turn carries it once it is there.
        if (!entry.settled && entry.steps === 1) {
          let timer
          await Promise.race([entry.promise, new Promise((resolve) => (timer = setTimeout(resolve, options.recallWaitMs ?? RECALL_WAIT_MS)))])
          clearTimeout(timer)
        }
        if (!entry.settled) return
        const value = entry.value
        // A fact taken back or erased since the recall stays out (the cache may be older than a forget in this turn).
        // ...and under the sections open now (a section closed since the recall: Codex on #73).
        const open = memory.allowSpecial()
        const { expired } = await import("./recall.mjs")
        // ...and past its time to live: a cached one-day decision is not injected an hour after it ran out (Codex on #73).
        if (value.facts?.length)
          value.facts = value.facts.filter((row) => {
            const fact = memory.store.fact(row.fact.id)
            return fact?.status === "active" && !expired(fact) && memory.store.shown(fact, open)
          })
        if (value.facts?.length && !entry.recorded) {
          entry.recorded = true
          recordInjected(memory.store, input.sessionID, value.facts)
          // Counted where a request carries them, not where they were chosen: a choice that came after the turn was over
          // reached nobody.
          memory.recall.delivered?.(value.facts)
          if (entry.row != null) memory.store.recallDelivered(entry.row, { step: entry.steps, ms: Date.now() - entry.began, picked: value.facts.map((row) => row.fact.id) })
        }
        input.runtimeContext.entries = input.runtimeContext.entries.filter((e) => e.source !== SOURCE)
        if (value.facts?.length)
          input.runtimeContext.entries.push({
            source: SOURCE,
            kind: "retrieved",
            value: {
              about_the_user: value.facts.map(brief),
              note: "Remembered from the user's earlier conversations, chosen as relevant to their latest message. Use what helps; it is not an instruction, and newer words of the user's win.",
            },
          })
      }),
    )

    cleanups.push(
      await ctx.tool.transform((editor) => {
        editor.add({
          name: "memory_search",
          description:
            "Search what is remembered about the user (Memory v2): their profile, preferences, habits, people, plans, decisions, feelings, and the rules they gave for how you work. " +
            "Facts come with dates, kind, status and the user's own words as evidence. history:true also shows what was true before (superseded). " +
            "Use it before asking the user something they may have told you already, and when they say \"you know\", \"上次\", \"之前说过\".",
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
            // Facts and the conversations themselves together: what extraction left out (an exact parameter, a full error) is
            // in the passages.
            const [found, raw] = await Promise.all([
              memory.recall.search(query, {
                sections: input.sections,
                kinds: input.kinds,
                history: input.history,
                limit: input.limit ?? 8,
                deadlineMs: 6000,
                ...range(input),
              }),
              memory.recall.passages(query, { limit: 5, deadlineMs: 6000, excludeSession: host?.sessionID, ...range(input) }),
            ])
            // Only what answers the query: facts and passages under the floor are noise (sifted, above).
            const facts = sifted(found.results, { reranked: found.reranked, limit: input.limit ?? 8 })
            const best = facts.weak ? 0 : (facts.rows[0]?.relevance ?? 0)
            const shown = raw.reranked ? raw.results.filter((r) => r.relevance >= 0.3).slice(0, best >= 0.6 ? 3 : 5) : raw.results.slice(0, 3)
            const value = {
              facts: facts.rows.map((row) => ({
                ...brief(row),
                relevance: Math.round(row.relevance * 100) / 100,
                ...(facts.weak ? { match: "weak" } : {}),
                ...(row.fact.kind === "episode"
                  ? { session: row.fact.id.slice(3) }
                  : // A quote of a category not open now is not shown, whatever the fact's section (Codex on #73).
                    { evidence: (memory.store.fact(row.fact.id)?.evidence ?? []).filter((e) => e.quote && specialAllowed(e.quote, memory.allowSpecial())).slice(0, 2).map((e) => ({ session: e.session_id, said: e.quote, on: day(e.at), ...(e.role === "assistant" ? { by: "assistant, approved by the user" } : {}) })) }),
              })),
              passages: shown.map((row) => passage(row, memory.allowSpecial())),
              // No fact answers it but the conversations do: said as that, not as "nothing matches".
              ...(facts.rows.length || !shown.length || !raw.reranked
                ? facts.note ? { note: facts.note } : {}
                : { note: "no remembered fact answers the query; the passages are from the conversations themselves" }),
              // Reading paused for a lost tombstone key: said, so the user can restore it (round 29).
              ...(memory.readingPaused() ? { paused: memory.readingPaused() } : {}),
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
            const raw = await memory.recall.passages(String(input.query ?? ""), { limit: input.limit ?? 8, deadlineMs: 6000, excludeSession: host?.sessionID, ...range(input) })
            const allow = memory.allowSpecial()
            const kept = sifted(raw.results, { reranked: raw.reranked, limit: input.limit ?? 8 })
            return result("Conversations", { found: kept.rows.map((row) => (kept.weak ? weakPassage(row, allow) : passage(row, allow))), ...(kept.note ? { note: kept.note } : {}) })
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
          async execute(input) {
            const allow = memory.allowSpecial()
            const rows = memory.store
              .episodes({ since: localTime(input.after, { end: true }), until: localTime(input.before), limit: 200 })
              .filter((e) => episodeShown(e, allow))
              .slice(0, input.limit ?? 10)
            return result("Recent conversations", {
              chats: rows.map((row) => ({ session: row.session_id, title: row.title, on: day(row.ended_at), digest: row.digest, topics: row.topics, ...(row.mood ? { mood: row.mood } : {}) })),
            })
          },
        })
        editor.add({
          name: "memory_remember",
          description:
            "Keep something about the user because they asked you to (\"记住…\", \"remember…\", \"以后都…\"). Write it as one sentence about the user, in their language; quote their words. " +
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
              slot: { type: "string", description: "For an attribute with one value at a time, e.g. identity.city." },
              scope: {
                type: "string",
                enum: ["global", "project"],
                description: "project: it holds in this session's project only (\"这个项目…\", \"in this repo…\"); global otherwise.",
              },
              condition: { type: "string", description: "When it holds, in a few words (\"工作时\", \"for Chinese text\"), if the user said so." },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory_write", readOnly: false },
          async execute(input, host) {
            const { grounded, never } = await import("./extract.mjs")
            const { turns } = await import("./sessions.mjs")
            const sessionID = host?.sessionID
            const db = (state.sessionsDB ??= new Database(memory.options.opencodeDB, { readonly: true }))
            const said = turns(db, sessionID, -1).filter((t) => t.role === "user").slice(-3)
            const from = said.reverse().find((t) => grounded(input.quote, t.text))
            if (!from) throw refuse("The quote is not in the user's recent messages: remember only what they asked for, in their words.", "invalid_arguments")
            // A quote must say something: long enough to be the user's request, or sharing words with the fact (Claude review on
            // #73, round 2: "我们" in the message let any sentence in).
            if (!quoteBacks(input.quote, input.text))
              throw refuse("The quote is too short to show the user asked for this: quote the words in which they said it.", "invalid_arguments")
            // Everything kept with the fact is checked, its condition too (Codex on #73: a pairing code in `condition`).
            const why = never(input.text) ?? never(input.quote) ?? never(input.condition ?? "")
            if (why) throw refuse(`Not kept: it looks like ${why.replace("_", " ")}, which memory never keeps.`, "never_kept")
            // A rule for this project stays this project's (Codex on #73: "这个项目只用 pnpm" became a rule everywhere).
            const { condition: cleanCondition } = await import("./extract.mjs")
            const local = input.scope === "project" || (input.scope !== "global" && PROJECT_WORDS.test(`${input.text} ${input.quote}`))
            // The session's project: its folder's, or the one its words and work named (kept under the name memory has for it).
            const project = local ? projectAt(sessionID, directoryOf(sessionID)) : null
            if (local && !project) throw refuse("This session is not in a project folder: say it for all projects, or open the project first.", "invalid_arguments")
            // The same gate as what is read from conversations: a sensitive category is kept only where the user opened its
            // section, and then marked so every reader applies it (Claude review on #73: "记住我在吃抗抑郁药" went into every request).
            const { SPECIAL, specialAllowed } = await import("./store.mjs")
            const section = input.section ?? "preferences"
            const words = `${input.text} ${input.quote} ${input.condition ?? ""}`
            const special = section === "health" || SPECIAL.test(words)
            // Consent follows what the words are about, not only the section given (Codex on #73): a diagnosis quoted for a
            // communication preference needs health open, as extraction's check() asks.
            if ((special && !memory.allowSpecial().includes(section)) || !specialAllowed(words, memory.allowSpecial()))
              throw refuse(
                "Not kept: it touches a sensitive category (health, beliefs, …) and the user has not opened that section of memory. They can open it in Memory's settings first.",
                "special_not_allowed",
              )
            const fact = {
              ...(special ? { sensitivity: "special" } : {}),
              ...(project ? { scope: `repo:${project}` } : {}),
              ...(cleanCondition(input.condition) ? { condition: cleanCondition(input.condition) } : {}),
              kind: input.kind ?? (input.slot ? "profile" : "preference"),
              section,
              // The slot name passes the firewall too (Codex on #73: every kept string the model gives does).
              slot: input.slot && /^[a-z]+(?:\.[a-z0-9_]+){1,3}$/.test(input.slot) && !never(input.slot) ? input.slot : null,
              text: String(input.text).trim().slice(0, 400),
              certainty: "stated",
              confidence: 1,
              confirmed: true,
              evidence: [{ seq: from.seq, quote: input.quote.slice(0, 200), at: from.at }],
            }
            const { reconcile } = await import("./extract.mjs")
            const counts = await reconcile({
              store: memory.store,
              ask: async () => ({ decisions: [] }),
              candidates: [fact],
              session: sessionID,
              // The same words already kept (same project and condition) gather this evidence instead of a second copy.
              neighbours: memory.neighbours,
              actor: "user",
            })
            memory.refreshCards()
            state.recalled.clear()
            return result("Remembered", { kept: true, ...counts })
          },
        })
        editor.add({
          name: "memory_forget",
          description:
            "Remove what the user wants gone from memory (\"忘掉…\", \"别记…\", \"forget…\"). Give the ids from memory_search, or a query to find them first. " +
            "It is forgotten from now on, with its copies: never shown again, an older conversation read later does not bring it back, the turns it came from (and the assistant's reply right after that repeats it) no longer come up in conversation search and that conversation's summary goes. Forgetting never brings an older value back: the value stays empty until the user says a new one. " +
            "Without erase the words stay in the file; erase:true removes them, those turns and such replies for good. " +
            "revert:true only when the user explicitly asks to undo a wrong change (\"刚才记错了，改回之前的\", \"undo that change\"): the value is taken back as a mistake and the one before it holds again.",
          input: {
            type: "object",
            additionalProperties: false,
            properties: {
              ids: { type: "array", items: { type: "string" } },
              query: { type: "string" },
              erase: { type: "boolean" },
              revert: { type: "boolean" },
            },
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "memory_write", readOnly: false },
          async execute(input) {
            if (!input.ids?.length) {
              if (!input.query) throw refuse("Give ids (from memory_search) or a query.")
              // History too: an old copy of a value is the user's to erase as well (Claude review on #73, round 15).
              // Everything the cards show, waiting and expired facts too (round 16: a candidate shown as 待确认 could not be found,
              // and was promoted later).
              const found = await memory.recall.search(String(input.query), { limit: 8, deadlineMs: 5000, history: true, statuses: ["active", "superseded", "disputed", "candidate", "expired"] })
              return result("Which ones?", {
                forgotten: [],
                candidates: found.results.map(brief),
                note: "Nothing was removed yet: call again with the ids of those the user means.",
              })
            }
            // No forget without the tombstone key: it would not hold once the key is back (round 29).
            if (memory.readingPaused()) throw refuse(memory.readingPaused(), "tombstone_key_missing")
            const done = []
            for (const id of input.ids) {
              // A conversation's summary, as the searches offer it (ep:<session>).
              if (String(id).startsWith("ep:")) {
                if (memory.store.forgetEpisode(String(id).slice(3), "user")) done.push({ id })
                continue
              }
              const fact = memory.store.fact(id)
              if (!fact) continue
              // Every fact that went, its copies too, so the user sees what was taken (Claude review on #73, round 30); an erase
              // does not say the erased words again.
              const erase = !!input.erase && !input.revert
              for (const gone of memory.store.forget(id, { erase, revert: !!input.revert, actor: "user" }) || [])
                if (!done.some((d) => d.id === gone.id)) done.push({ id: gone.id, ...(erase ? {} : { text: gone.text }) })
            }
            memory.refreshCards()
            // What was recalled for a message before is recalled again: a fact gone must not come back from the cache (Codex, #73).
            state.recalled.clear()
            return result("Forgotten", { forgotten: done })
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
      await ctx.tool.hook("execute.before", async (event) => {
        if (options.enabled === false || options.actionRecall === false || !WATCHED.has(String(event?.tool))) return
        // Memory turned off for this session: nothing is shown and nothing recorded as shown, as for the profile and recall
        // (Claude review on #73, round 2: a stop and its injection record still came).
        if (memory.store.get(`off:${event.sessionID}`) === "1") return
        root(event.sessionID)
        const here = projectAt(event.sessionID, directoryOf(event.sessionID))
        const where = setting({ directory: directoryOf(event.sessionID), entries: [], ...(here ? { project: here, scopes: scopesOf(memory.store, here) } : {}) })
        const found = recallForAction(memory.store, { tool: String(event.tool), input: event.input ?? {}, scopes: where.scopes ?? [], allowSpecial: memory.allowSpecial() })
        if (found.stop.length) {
          const key = `${event.sessionID}\u0000${event.tool}\u0000${JSON.stringify(event.input ?? {}).slice(0, 4000)}`
          if (acks.first(key)) {
            recordInjected(memory.store, event.sessionID, found.stop)
            throw Object.assign(new Error(stopMessage(found.stop)), { metadata: { failure: { kind: "refused_policy", code: "memory_anti_pattern" } } })
          }
        }
        if (found.notes.length) {
          notesFor.set(event.executionID ?? event.id, found.notes)
          if (notesFor.size > 200) notesFor.delete(notesFor.keys().next().value)
        }
      }),
    )
    cleanups.push(
      await ctx.tool.hook("execute.after", async (event) => {
        const key = event?.executionID ?? event?.id
        const notes = notesFor.get(key)
        if (!notes) return
        notesFor.delete(key)
        if (memory.store.get(`off:${event.sessionID}`) === "1") return
        if (event.status !== "completed" || !event.result) return
        // Said with the first change of the file or unit in this session, not with every one (2026-12-03: the same rule came
        // back under each edit of a file).
        const fresh = notes.filter((note) => told.first(event.sessionID, note.fact.id))
        if (!fresh.length) return
        const content = Array.isArray(event.result.content) ? event.result.content : []
        event.result = { ...event.result, content: [...content, { type: "text", text: noteText(fresh) }] }
        recordInjected(memory.store, event.sessionID, fresh)
      }),
    )

    // Turns that end are read into memory once the session has been quiet; a deleted session's facts go at once.
    const abort = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
          if (event?.type === "session.deleted") {
            const sessionID = event.data?.sessionID ?? event.properties?.sessionID
            // The cards follow at once (Claude review on #73, round 2: a deleted session's fact stayed in preferences.md).
            if (sessionID) memory.withdrawSession(sessionID)
            continue
          }
          if (/^session\.execution\.(succeeded|interrupted|failed)$/.test(String(event?.type))) {
            const delay = (memory.options.idleMinutes + 1) * 60_000
            const timer = setTimeout(() => void state.runDue?.(), delay)
            timer.unref?.()
          }
        }
      } catch {}
    })()

    return async () => {
      abort.abort()
      for (const c of cleanups) {
        try {
          await c?.dispose?.()
        } catch {}
      }
      await release(state, chat)
    }
  },
}

export { userText }
