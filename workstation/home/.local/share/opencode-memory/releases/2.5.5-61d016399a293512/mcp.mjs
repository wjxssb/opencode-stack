#!/usr/bin/env bun
// Memory v2 for other agents (Claude Code, Codex, any MCP client), read only: one writer (OpenCode's memory plugin), many readers
// (the user's design of 2026-11-30, "通过现有 MCP 服务以只读模式向 Claude Code / Windsurf / Codex 暴露统一记忆视图").
// MCP over stdio, newline-delimited JSON-RPC 2.0. The database is opened read only: nothing here can change the memory.
//
//   bun mcp.mjs [--data DIR]

import { Database } from "bun:sqlite"
import path from "node:path"
import { existsSync } from "node:fs"
import { Store, tombstoneKeyState } from "./store.mjs"
import { createRecall } from "./recall.mjs"
import { createRag, readToken } from "./rag.mjs"
import { block } from "./profile.mjs"
import { DEFAULTS } from "./engine.mjs"
import { day, factView, episodeShown } from "./view.mjs"

const argv = process.argv.slice(2)
const dataDir = argv.includes("--data") ? argv[argv.indexOf("--data") + 1] : DEFAULTS.dataDir
const db = new Database(path.join(dataDir, "memory.db"), { readonly: true })
db.exec("PRAGMA busy_timeout=5000; PRAGMA query_only=1;")
const store = new Store(db)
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
const recall = createRecall({ store, rag, allowSpecial })

const TOOLS = [
  {
    name: "memory_search",
    description:
      "Search what is remembered about the user (from their OpenCode conversations): profile, preferences, habits, rules for how they want agents to work, decisions with reasons, and passages of the conversations themselves. Read only.",
    inputSchema: { type: "object", properties: { query: { type: "string" }, history: { type: "boolean" }, limit: { type: "integer", minimum: 1, maximum: 20 } }, required: ["query"] },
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
    name: "memory_profile",
    description: "The user's profile as OpenCode's agents see it: their rules, who they are and what they prefer, and an index of recent conversations. Read it at the start of a task.",
    inputSchema: { type: "object", properties: {} },
  },
]

async function call(name, args) {
  if (name === "memory_search") {
    const [found, raw] = await Promise.all([
      // history as given, undefined when absent: the query's own words ("以前", "used to") then decide, as in the native tool
      // (Claude review on #73, round 2: `=== true` made it false always, so a question about the past never saw history).
      recall.search(String(args.query ?? ""), { history: typeof args.history === "boolean" ? args.history : undefined, limit: args.limit ?? 8, deadlineMs: 6000 }),
      recall.passages(String(args.query ?? ""), { limit: 3, deadlineMs: 6000 }),
    ])
    return {
      facts: found.results.map((r) => ({ ...factView(r.fact), relevance: Math.round(r.relevance * 100) / 100 })),
      passages: raw.results.filter((r) => r.relevance >= 0.3).map((r) => ({ at: day(r.chunk.at), who: r.chunk.role, text: r.chunk.text.slice(0, 700) })),
      ...paused(),
    }
  }
  if (name === "conversation_search") {
    const raw = await recall.passages(String(args.query ?? ""), { limit: args.limit ?? 8, deadlineMs: 6000 })
    return { found: raw.results.map((r) => ({ session: r.chunk.session_id, at: day(r.chunk.at), who: r.chunk.role, text: r.chunk.text.slice(0, 700) })) }
  }
  if (name === "recent_chats")
    return { chats: store.episodes({ limit: 200 }).filter((e) => episodeShown(e, allowSpecial())).slice(0, args.limit ?? 10).map((e) => ({ on: day(e.ended_at), title: e.title, digest: e.digest, topics: e.topics })) }
  if (name === "memory_profile") return { profile: block(store, { allowSpecial: allowSpecial(), habits: store.get("habits_line") }).text, ...paused() }
  throw Object.assign(new Error(`unknown tool ${name}`), { code: -32602 })
}

export async function handle(message) {
  const { id, method, params } = message
  if (method === "initialize")
    return { protocolVersion: params?.protocolVersion ?? "2025-06-18", capabilities: { tools: {} }, serverInfo: { name: "opencode-memory", version: "2.5.0" } }
  if (method === "ping") return {}
  if (method === "tools/list") return { tools: TOOLS }
  if (method === "tools/call") {
    try {
      const value = await call(params?.name, params?.arguments ?? {})
      return { content: [{ type: "text", text: JSON.stringify(value) }] }
    } catch (error) {
      if (error.code === -32602) throw error
      return { content: [{ type: "text", text: String(error?.message ?? error) }], isError: true }
    }
  }
  if (id === undefined) return undefined // a notification
  throw Object.assign(new Error(`method not found: ${method}`), { code: -32601 })
}

if (import.meta.main) {
  let buffer = ""
  process.stdin.setEncoding("utf8")
  process.stdin.on("data", async (chunk) => {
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
        if (message.id !== undefined && result !== undefined) process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: message.id, result }) + "\n")
      } catch (error) {
        if (message.id !== undefined) process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: message.id, error: { code: error.code ?? -32603, message: String(error.message) } }) + "\n")
      }
    }
  })
  process.stdin.on("end", () => {
    rag?.close()
    db.close()
    process.exit(0)
  })
}
