#!/usr/bin/env bun
// Memory v2 for other agents (Claude Code, Codex, any MCP client), read only: one writer (OpenCode's memory plugin), many readers
// (the user's design of 2026-11-30, "通过现有 MCP 服务以只读模式向 Claude Code / Windsurf / Codex 暴露统一记忆视图").
// MCP over stdio, newline-delimited JSON-RPC 2.0. The database is opened read only: nothing here can change the memory.
//
//   bun mcp.mjs [--data DIR] [--core FILE]   (OpenCode's own database, for what was removed from it: removed.mjs)

import { PLAN_SCHEMA, runPlan } from "./query.mjs"
import { Database } from "bun:sqlite"
import path from "node:path"
import { existsSync } from "node:fs"
import { Store, tombstoneKeyState } from "./store.mjs"
import { createRecall } from "./recall.mjs"
import { createRag, readToken } from "./rag.mjs"
import { block } from "./profile.mjs"
import { projectOf } from "./scope.mjs"
import { answerHeld, readerFor } from "./access.mjs"
import pkg from "./package.json" with { type: "json" }
import { DEFAULTS } from "./engine.mjs"
import { day, factView } from "./view.mjs"
import { createRemoved } from "./removed.mjs"
import { haveSession, reaches } from "./withdraw.mjs"
import { createHandOff, refusedHere } from "./handoff.mjs"

const argv = process.argv.slice(2)
const dataDir = argv.includes("--data") ? argv[argv.indexOf("--data") + 1] : DEFAULTS.dataDir
const coreFile = argv.includes("--core") ? argv[argv.indexOf("--core") + 1] : DEFAULTS.opencodeDB
const db = new Database(path.join(dataDir, "memory.db"), { readonly: true })
db.exec("PRAGMA busy_timeout=5000; PRAGMA query_only=1;")
const store = new Store(db)
// The host's session records, read only, for the folder of a conversation Memory has not summarised yet.
let sessionsDB = null
/** Pins found while exploring, by id, for quote: this process only (the memory database is read-only here). */
let explored = null
store.sessionFolder = (id) => {
  if (!existsSync(coreFile)) return null
  sessionsDB ??= new Database(coreFile, { readonly: true })
  return sessionsDB.query("SELECT directory FROM session_v2 WHERE id = ?").get(id)?.directory ?? null
}
// Read only: the key's state is read, never made (store.mjs tombstoneKeyState), and said in the replies when reading is paused.
const keyState = tombstoneKeyState(db, path.join(dataDir, "memory.db"))
Object.assign(store, { keyLost: keyState.keyLost, keyFile: keyState.keyFile, keyWhy: keyState.why })
const paused = () => (store.pausedReason() ? { paused: store.pausedReason() } : {})
let rag = null
try {
  if (existsSync(DEFAULTS.ragSocket)) rag = createRag({ socket: DEFAULTS.ragSocket, token: readToken(DEFAULTS.ragSettings) })
} catch {}
const allowSpecial = () => {
  try {
    return JSON.parse(store.get("allow_special") ?? "[]")
  } catch {
    return []
  }
}
const recall = createRecall({ store, rag, allowSpecial, boundary: () => mcpGate() })
/**
 * The reader of a call (access.mjs readerFor, the one factory). A stdio reader has no verified owner session: it gets the
 * same explicit-search tiers as an ordinary engineering reader, what its project allows, no private conversation, the
 * sections open now, and Core (read only) to read pinned support back. Every tool below asks it and nothing else.
 */
const readerOf = (project, withheld) => {
  if (!sessionsDB && existsSync(coreFile)) sessionsDB = new Database(coreFile, { readonly: true })
  return readerFor(store, { agent: "external", mode: "explicit", project, allowSpecial: allowSpecial(), core: sessionsDB ?? null, withheld })
}
/**
 * This process cannot ask Core what it withholds now (no screen, no view): a conversation is out for it while Core withholds
 * anything of it or of any conversation whose words it may hold (withdraw.mjs reaches), or while Memory has a withdrawal of one
 * of them not yet in Core; a fact that stands in such a conversation is out too, and nothing of either goes to its reranker or to
 * the client (130a 4). Without Core's file nothing is withheld by Core (there is no Core here), only what Memory's own withdrawals
 * wait on. Asked once per call (a set per call).
 */
// `fresh`: asked anew every time (no answer kept across a wait: a forget made while a request waited is seen; 131a 2). Without it,
// one answer per conversation for the length of one synchronous pass. Every withdrawal Core holds counts (a forget's row has no
// marks: they are written only once an erase took the words out of the transcript; 131a 1); a restore deletes the row.
function withheldNow({ fresh = false, asked = null } = {}) {
  if (!sessionsDB && existsSync(coreFile)) sessionsDB = new Database(coreFile, { readonly: true })
  if (!sessionsDB) {
    store.lineageOf = (s) => [s]
    return (s) => {
      const out = store.waitsIn(s)
      if (!out) asked?.add(s)
      return out
    }
  }
  const by = new Map()
  let held = null
  try {
    held = sessionsDB.query("SELECT 1 FROM session_withdrawal WHERE session_id = ? LIMIT 1")
  } catch {}
  store.lineageOf = (s) => [...reaches(sessionsDB, s)]
  store.there = (id) => haveSession(sessionsDB)(id)
  // (`asked`: the conversations let through, asked again before the answer goes)
  return (s) => {
    if (!fresh && by.has(s)) return by.get(s)
    let out = true
    try {
      out = store.waitsIn(s) || (!!held && [...reaches(sessionsDB, s)].some((r) => !!held.get(r)))
    } catch {}
    by.set(s, out)
    if (!out) asked?.add(s)
    return out
  }
}
// What this process hands out (its reranker's requests, its answers) goes through Core's hand-off protocol (handoff.mjs): admitted
// only while no withdrawal is being recorded anywhere, and the words have gone before one is (132a 2, 3). With no Core here
// there is no withdrawal of Core's to order with (Memory's own queue is read by the check).
const handOff = existsSync(coreFile) ? createHandOff(coreFile) : null
// The call being answered (calls are answered one after another): its lease on Memory's file (a deletion in Core since it began
// ends it) and its deadline. Every hand-off of it asks the lease inside the admitting transaction, with its other checks (133a 1),
// and waits for Core's lock only until the deadline (133a 4).
let calling = null
// `call`: the call the hand-off is of, bound when its words were taken (a request of a call given up meanwhile is checked under
// that call's lease and bound, never under a later call's; 134a 1)
const handedOut = (call, check, go) => {
  const checks = () => {
    if (call && !call.lease.live) throw refusedHere("something was deleted in OpenCode while this was answered; ask again")
    check()
  }
  if (!handOff) {
    if (call && Date.now() >= call.deadline) throw refusedHere("the call's time is up: nothing was handed out; ask again", "BUSY")
    return (checks(), go())
  }
  return handOff.send(checks, go, { deadline: call?.deadline })
}
// what the reranker is sent passes the same rule, asked anew inside the hand-off that writes the request (its transport fence),
// under the call the gate was taken for (a search takes it once, when its rows are bounded)
const mcpGate = () => {
  const w = withheldNow({ fresh: true })
  const call = calling
  return { admits: (s) => (w(s) ? null : "mcp"), view: null, screen: null, stable: null, handOff: (admissions, write) => handedOut(call, admissions, write) }
}
/** The conversations an answer was read from: asked again inside the hand-off that writes it to the client. */
const HELD = Symbol("held")
// the model's passages an answer hands out, asked again at its hand-off whether they name what the user took back (278a 2)
const PASSAGES = Symbol("passages")
/** Whether none of these model passages names what the user took back, as the file stands now; false when that cannot be told. */
const clearOfTakenBack = (chunks) => {
  try {
    return !chunks.some((c) => store.namesTakenBack(c))
  } catch {
    return false
  }
}
/** A call's bound, its answer's hand-off included: the 6 s its searches have (a free lock admits at once whenever asked). */
const CALL_MS = 6000

const TOOLS = [
  {
    name: "memory_search",
    description:
      "Search what is remembered about the user (from their OpenCode conversations): profile, preferences, habits, rules for how they want agents to work, decisions with reasons, and passages of the conversations themselves. Read only.",
    inputSchema: { type: "object", properties: { query: { type: "string" }, history: { type: "boolean" }, limit: { type: "integer", minimum: 1, maximum: 20 } }, required: ["query"] },
  },
  {
    name: "memory_query",
    description:
      "Look up what is remembered by exact conditions (ids, entity, project, kinds, a setting's key, time range on valid/recorded/occurred time, as_of, known_by, current or history, events in a period, or everything linked to one known point via target graph with walk.from a fact id, a name or kind:id). Returns the records that meet every condition and the plan as it ran. Read only.",
    inputSchema: PLAN_SCHEMA,
  },
  {
    name: "conversation_search",
    description: "Search the user's earlier OpenCode conversations (their messages and the assistant's replies with what it did), as they were said. Read only.",
    inputSchema: { type: "object", properties: { query: { type: "string" }, limit: { type: "integer", minimum: 1, maximum: 20 } }, required: ["query"] },
  },
  {
    name: "recent_chats",
    description: "The user's recent OpenCode conversations: date, title, one-line digest, topics. Read only.",
    inputSchema: { type: "object", properties: { limit: { type: "integer", minimum: 1, maximum: 30 } } },
  },
  {
    name: "context_evidence",
    description:
      "Exact evidence from the user's OpenCode conversations. lookup {node, query}: verified relations of a node (kind:id) with the exact words they rest on, " +
      "or, when there are none, places in conversations pinned to exact words (session, message, block, byte range, hash). quote {pin}: the words a stored pin covers, read again; fails once they changed or were erased. Read only.",
    inputSchema: {
      type: "object",
      properties: { op: { type: "string", enum: ["lookup", "quote"] }, node: { type: "string" }, query: { type: "string" }, pin: { type: "string" } },
      required: ["op"],
    },
  },
  {
    name: "memory_profile",
    description: "The user's profile as OpenCode's agents see it: their rules, who they are and what they prefer, and an index of recent conversations. Read it at the start of a task.",
    inputSchema: { type: "object", properties: {} },
  },
]

/**
 * A call's answer is handed to the client only while every conversation it was read from is still let through, asked anew once
 * the answer is made (nothing awaited after): a forget made while it was being made leaves nothing of it (131a 2).
 */
async function call(name, args) {
  let read = null
  const answer = await answerHeld(() => withheldNow({ fresh: true }), (asked) => ((read = asked), answerOf(name, args, asked)))
  if (!answer) return { error: "a conversation this answer was read from changed while it was made; ask again" }
  return Object.defineProperty(answer, HELD, { value: read, enumerable: false })
}

const withPassages = (answer, chunks) => Object.defineProperty(answer, PASSAGES, { value: chunks.filter((c) => c?.role === "assistant"), enumerable: false })

async function answerOf(name, args, asked) {
  // Bound by the MCP launcher. Query text and JSON-RPC arguments cannot change the project.
  const project = projectOf(argv.includes("--project-root") ? argv[argv.indexOf("--project-root") + 1] : process.cwd())
  const withheld = withheldNow({ asked })
  const reader = readerOf(project, withheld)
  if (name === "memory_search") {
    const [found, raw] = await Promise.all([
      // history as given, undefined when absent: the query's own words ("以前", "used to") then decide, as in the native tool
      // (Claude review on #73, round 2: `=== true` made it false always, so a question about the past never saw history).
      recall.search(String(args.query ?? ""), { reader, scopes: reader.scopes, history: typeof args.history === "boolean" ? args.history : undefined, limit: args.limit ?? 8, deadlineMs: 6000 }),
      recall.passages(String(args.query ?? ""), { reader, limit: 3, deadlineMs: 6000 }),
    ])
    // (the searches asked the reader before their limits; asked again on what is handed out)
    const handed = reader.take(raw.results, "passage", Infinity, (r) => r.chunk).filter((r) => r.relevance >= 0.3)
    return withPassages({
      facts: reader.take(found.results, "visible", Infinity, (r) => r.fact).map((r) => ({ ...factView(r.fact, reader.pending(r.fact)), relevance: Math.round(r.relevance * 100) / 100 })),
      passages: handed.map((r) => ({ at: day(r.chunk.at), who: r.chunk.role, text: r.chunk.text.slice(0, 700) })),
      ...paused(),
    }, handed.map((r) => r.chunk))
  }
  if (name === "memory_query") {
    try {
      // written relations are served only while their pins read back from Core (reader.relation)
      return { ...runPlan(store, args, { tz: process.env.OPENCODE_MEMORY_TZ || null, reader }), ...paused() }
    } catch (error) {
      if (error?.code === "BAD_PLAN") throw Object.assign(new Error(error.message), { code: -32602 })
      throw error
    }
  }
  if (name === "conversation_search") {
    const raw = await recall.passages(String(args.query ?? ""), { reader, limit: args.limit ?? 8, deadlineMs: 6000 })
    const handed = reader.take(raw.results, "passage", Infinity, (r) => r.chunk)
    return withPassages({ found: handed.map((r) => ({ session: r.chunk.session_id, at: day(r.chunk.at), who: r.chunk.role, text: r.chunk.text.slice(0, 700) })) }, handed.map((r) => r.chunk))
  }
  if (name === "recent_chats")
    return { chats: reader.pageSessions({ where: [], args: [] }, args.limit ?? 10, reader.summary).map((e) => ({ on: day(e.ended_at), title: e.title, digest: e.digest, topics: e.topics })) }
  if (name === "context_evidence") {
    explored ??= new Map()
    const { lookup } = await import("./explore.mjs")
    if (!existsSync(coreFile)) return { error: "the conversation store is not here" }
    // A stdio reader sees what the project allows and no private conversation; the sections the user closed apply to pinned
    // words too (reader.pinned), as in the plugin tool.
    const view = reader.pinned({ calls: false })
    const words = view.words
    // A pin found while exploring is kept in this reader process (the database is read-only here), so quote can name it as the
    // plugin's can (Codex round 26 on #101); the reader verifies it against Core again whenever it is quoted.
    if (args.op === "quote") {
      const id = String(args.pin ?? "")
      return words(store.pin(id) ?? explored.get(id)) ?? { error: "that pin no longer verifies, or it is not shown to this reader" }
    }
    if (args.op === "lookup") {
      const found = await lookup(store, sessionsDB, recall, { node: args.node ? String(args.node) : null, query: String(args.query ?? args.node ?? ""), reader })
      if (found.path === "fast")
        return { path: "fast", relations: view.relations(found.relations) }
      return {
        path: "explore",
        places: view.places(found.frontier).filter(reader.place).map((f) => ({
          pin: (explored.set(f.pin.id, f.pin), explored.size > 2000 && explored.delete(explored.keys().next().value), f.pin.id),
          text: f.text,
          at: { session: f.pin.session_id, message: f.pin.message_id, block: f.pin.block, start: f.pin.start, end: f.pin.end, sha256: f.pin.hash },
        })),
      }
    }
    throw Object.assign(new Error("op is lookup or quote"), { code: -32602 })
  }
  // through the same rule as every other answer (131a 3)
  if (name === "memory_profile") return { profile: block(store, { project, allowSpecial: allowSpecial(), habits: store.get("habits_line"), withheld }).text, ...paused() }
  throw Object.assign(new Error(`unknown tool ${name}`), { code: -32602 })
}

const removed = createRemoved(coreFile, { level: true })
const admit = () => {
  try {
    return store.readLease(removed)
  } catch {
    return null
  }
}

export async function handle(message) {
  const { id, method, params } = message
  if (method === "initialize")
    return { protocolVersion: params?.protocolVersion ?? "2025-06-18", capabilities: { tools: {} }, serverInfo: { name: "opencode-memory", version: pkg.version } }
  if (method === "ping") return {}
  if (method === "tools/list") return { tools: TOOLS }
  if (method === "tools/call") {
    // This program only reads the file: it cannot take out of it what was deleted. It gives Memory's words only while the file
    // says that a program which can has brought it up to date with what was removed from Core's database as that stands now
    // (store.mjs readLease, removed.mjs): asked before the call and again when its answer is handed over.
    const notReady = { content: [{ type: "text", text: "Memory is not ready: OpenCode is taking what was deleted out of its file. Go on without it; try again later if it matters." }], isError: true }
    const lease = admit()
    if (!lease) return notReady
    // the bound of the call, its hand-offs included
    calling = { lease, deadline: Date.now() + CALL_MS }
    try {
      const value = await call(params?.name, params?.arguments ?? {})
      return lease.live ? Object.defineProperty({ content: [{ type: "text", text: JSON.stringify(value) }] }, HELD, { value: { asked: value[HELD] ?? new Set(), passages: value[PASSAGES] ?? [], call: calling }, enumerable: false }) : notReady
    } catch (error) {
      if (error.code === -32602) throw error
      return lease.live ? { content: [{ type: "text", text: String(error?.message ?? error) }], isError: true } : notReady
    }
  }
  if (id === undefined) return undefined // a notification
  throw Object.assign(new Error(`method not found: ${method}`), { code: -32601 })
}

if (import.meta.main) {
  let buffer = ""
  // Each chunk's requests are answered in order; the end of input waits for what is still being answered (a client that
  // writes its requests and closes its end must still get every reply).
  let pending = Promise.resolve()
  process.stdin.setEncoding("utf8")
  process.stdin.on("data", (chunk) => {
    pending = pending.then(() => serve(chunk))
  })
  const serve = async (chunk) => {
    buffer += chunk
    let nl
    while ((nl = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, nl).trim()
      buffer = buffer.slice(nl + 1)
      if (!line) continue
      let message
      try {
        message = JSON.parse(line)
      } catch {
        process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } }) + "\n")
        continue
      }
      try {
        const result = await handle(message)
        if (message.id !== undefined && result !== undefined) await answer(message.id, result)
      } catch (error) {
        if (message.id !== undefined) process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: message.id, error: { code: error.code ?? -32603, message: String(error.message) } }) + "\n")
      }
    }
  }
  const written = (line) => new Promise((resolve, reject) => process.stdout.write(line, (error) => (error ? reject(error) : resolve())))
  // An answer read from conversations is written to the client inside a hand-off, its conversations asked once more there: a
  // withdrawal recorded from then on waits for it to have gone, one recorded before leaves nothing of it (132a 3).
  const answer = async (id, result) => {
    if (!result[HELD]) return written(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n")
    const { asked, passages, call } = result[HELD]
    try {
      await handedOut(
        call,
        () => {
          const now = withheldNow({ fresh: true })
          for (const s of asked) if (now(s)) throw refusedHere("a conversation this answer was read from changed while it was made; ask again")
          if (clearOfTakenBack(passages) === false) throw refusedHere("something this answer would hand out was taken back while it was made; ask again")
        },
        () => written(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n"),
      )
    } catch (error) {
      if (error?.code !== "WITHDRAWN" && error?.code !== "BUSY") throw error
      await written(JSON.stringify({ jsonrpc: "2.0", id, result: { content: [{ type: "text", text: String(error.message) }], isError: true } }) + "\n")
    }
  }
  process.stdin.on("end", async () => {
    await pending
    rag?.close()
    handOff?.close()
    db.close()
    process.exit(0)
  })
}
