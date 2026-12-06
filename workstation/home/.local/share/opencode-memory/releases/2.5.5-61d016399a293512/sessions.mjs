// What the user said, read from OpenCode's own database (read only). Only the user's own words count as what they said: a
// message typed in OpenCode's terminal window (metadata "opencode.interactive" client "tui") of a top session. Subagents,
// reviewers, probes, controllers and scripts (`opencode run`) write user-role messages too; they are not the user (2026-11-30
// audit: half of Engineering Memory's "user statements" were other agents' prompts, and it stored "User is a subagent…").

import { Database } from "bun:sqlite"

// Core's own notices lowered to the user role (inbox items, recovery and continuation prompts, shell output the user ran):
// never the user's words. Kept in step with the engineering memory plugin's filter.
const HOST_NOTICE = new RegExp(
  "^\\s*(?:<(?:system-reminder|shell|subagent|kernel-message|document-index|conversation-checkpoint)[\\s>]|" +
    "\\[repeat-guard\\] |\\{\"source\":\"supertask\"|Instructions from: /|The host still holds these user requests as unfinished|The host still records unfinished user requests|" +
    "The following shell command was executed by the user:|The working directory has been changed to |" +
    "OpenCode (?:is recovering|has requested recovery|detected) |The server restarted while you were working\\.|" +
    "The previous response was interrupted\\.|Continue if you have next steps, or stop and ask for clarification|" +
    // Round 19: moving work to the background, paused recovery, a process that outlived a restart, the goal plugin's notes.
    "User requested that active blocking work be moved to the background\\.|Automatic recovery was paused because |" +
    "The command's process \\(pid |\\[goal[ ·\\]]|OpenCode detected an incomplete response|OpenCode detected a false context-exhaustion claim)",
)
export const hostNotice = (text) => HOST_NOTICE.test(String(text ?? ""))

export function openSessions(file) {
  const db = new Database(file, { readonly: true })
  db.exec("PRAGMA busy_timeout=5000; PRAGMA query_only=1;")
  return db
}

const json = (text) => {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/**
 * The text a user message carries: what was typed, or for a command's turn (its text is the instructions the command expanded
 * into) the user's words after the command, or the command itself when they typed none. Core keeps them as two flat keys,
 * "opencode.command" and "opencode.command.arguments", read as its Command.typed reads them (Claude review on #73, round 20);
 * the older {name, arguments} shape is still read.
 */
// The TUI's labels for what was pasted into the prompt ("[Image 1] ", "[PDF 2]", "[File 3]": tui/src/prompt/attachment.ts): no
// words of the user's (Claude review on #73, rounds 22-23: "[Image 3]" became a quote, and "[Image 2] 好，按这个改" failed the
// approval check). Shared with server.mjs.
export const ATTACHMENT = /\[(?:Image|PDF|File) \d+\]\s*/g
export function userText(data) {
  const typed = typeof data?.text === "string" ? data.text.replace(ATTACHMENT, "") : ""
  const command = data?.metadata?.["opencode.command"]
  if (typeof command === "string" && command) {
    const words = data.metadata["opencode.command.arguments"]
    return typeof words === "string" && words.trim() ? words.trim() : `/${command}`
  }
  const args = typeof command?.arguments === "string" ? command.arguments : ""
  if (command?.name && (!typed.trim() || typed.trim().startsWith("/"))) return `/${command.name}${args ? " " + args : ""}`
  return typed
}

export const human = (data) => data?.metadata?.["opencode.interactive"]?.client === "tui"

const clip = (text, n) => {
  const t = String(text ?? "").replace(/\s+/g, " ").trim()
  return t.length > n ? t.slice(0, n - 1) + "…" : t
}
const first = (value) => (typeof value === "string" ? value : Array.isArray(value) ? first(value[0]) : value && typeof value === "object" ? first(Object.values(value).find((v) => typeof v === "string") ?? "") : "")

/**
 * What an assistant message did, one line per tool call: the command, the file read or changed, the page fetched, the
 * question asked, and whether it failed (with the error's first words). The facts of a turn are often only here: which file,
 * which command, which version a command printed.
 */
export function actions(data) {
  const parts = Array.isArray(data?.content) ? data.content : []
  const out = []
  for (const part of parts) {
    if (part?.type !== "tool") continue
    const input = part.state?.input ?? {}
    const name = String(part.name ?? "tool")
    let what
    if (name === "shell" || name === "bash") what = clip(input.command, 200)
    else if (["read", "edit", "write", "multiedit"].includes(name)) what = clip(input.path ?? input.filePath, 160)
    else if (name === "webfetch" || name === "web_open") what = clip(input.url, 160)
    else if (name === "grep" || name === "glob") what = clip(`${input.pattern ?? ""} ${input.path ?? ""}`, 160)
    else if (name === "question") what = clip(JSON.stringify(input.questions ?? input).slice(0, 300), 200)
    else what = clip(first(input), 120)
    const failed = part.state?.status === "error" || part.state?.error
    const error = failed ? clip(typeof part.state?.error === "string" ? part.state.error : JSON.stringify(part.state?.error ?? ""), 140) : ""
    // A short head of what a command printed: versions, sizes, results are often in its first line.
    const printed = (c) => (typeof c === "string" ? c : Array.isArray(c) ? c.map((x) => (typeof x === "string" ? x : typeof x?.text === "string" ? x.text : "")).join(" ") : typeof c?.text === "string" ? c.text : "")
    const said = !failed && (name === "shell" || name === "bash") ? clip(printed(part.state?.content), 100) : ""
    out.push(`${name}: ${what}${failed ? ` ✗ ${error}` : said ? ` → ${said}` : ""}`)
  }
  return out
}

/** What an assistant message said in words (its text parts; reasoning and tool calls are left out). */
export function assistantText(data) {
  const parts = Array.isArray(data?.content) ? data.content : []
  return parts
    .filter((part) => part?.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n")
    .trim()
}

/** Top sessions with a message of the user's newer than `since` (ms): [{id, title, directory, created, updated}]. */
export function changedSessions(db, since = 0) {
  return db
    .query(
      `SELECT s.id, s.title, s.directory, s.time_created AS created, s.time_updated AS updated FROM session_v2 s
       WHERE s.parent_id IS NULL AND s.id IN (SELECT DISTINCT session_id FROM session_message WHERE time_created > ? AND type = 'user')
       ORDER BY s.time_updated`,
    )
    .all(since)
}

export function session(db, sessionID) {
  return db.query("SELECT id, title, directory, parent_id, time_created AS created, time_updated AS updated FROM session_v2 WHERE id = ?").get(sessionID) ?? null
}

/**
 * The conversation after `afterSeq`: the user's own messages, and the assistant's words between them (one entry per user turn,
 * the assistant's messages of that turn joined). [{seq, role, at, text}]
 */
export function turns(db, sessionID, afterSeq = -1, { assistantChars = 6000, maxActions = 40, beforeSeq = Number.MAX_SAFE_INTEGER } = {}) {
  const rows = db
    .query("SELECT seq, type, time_created AS at, data FROM session_message WHERE session_id = ? AND seq > ? AND seq < ? AND type IN ('user', 'assistant') ORDER BY seq")
    .all(sessionID, afterSeq, beforeSeq)
  const out = []
  let reply = null
  const flush = () => {
    if (reply && (reply.text.trim() || reply.actions.length))
      out.push({ ...reply, text: reply.text.trim().slice(-assistantChars), actions: reply.actions.slice(-maxActions) })
    reply = null
  }
  for (const row of rows) {
    const data = json(row.data)
    if (!data) continue
    if (row.type === "user") {
      if (!human(data)) continue
      const text = userText(data).trim()
      if (!text || hostNotice(text)) continue
      flush()
      out.push({ seq: row.seq, role: "user", at: row.at, text })
    } else {
      const text = assistantText(data)
      const did = actions(data)
      if (!text && !did.length) continue
      const model = data?.model?.id ? `${data.model.providerID ?? ""}/${data.model.id}` : null
      // The assistant's words and actions of a turn, all of them (the conclusion comes at the end; the cut keeps it).
      reply = reply
        ? { ...reply, seq: text ? row.seq : reply.seq, at: row.at, text: text ? `${reply.text}\n${text}` : reply.text, actions: [...reply.actions, ...did], model: model ?? reply.model }
        : { seq: row.seq, role: "assistant", at: row.at, text, actions: did, model }
    }
  }
  flush()
  return out
}

/** Whether the user typed anything in this session after `afterSeq` (a cheap test before reading it). */
export function hasHumanAfter(db, sessionID, afterSeq = -1) {
  return !!db
    .query(
      `SELECT 1 FROM session_message WHERE session_id = ? AND type = 'user' AND seq > ?
       AND json_extract(data, '$.metadata."opencode.interactive".client') = 'tui' LIMIT 1`,
    )
    .get(sessionID, afterSeq)
}

/**
 * The session's latest assistant message when it is still running (Core sets time.completed when a step ends, see Core's
 * session/projector.ts; an error ends it too): {seq, at, updated}, or null. Core writes the finished answer into the same row,
 * so nothing may be read past it until then (Codex on #73).
 */
export function runningAssistant(db, sessionID) {
  const row = db
    .query(
      `SELECT seq, time_created AS at, time_updated AS updated, json_extract(data, '$.time') AS time, json_extract(data, '$.time.completed') AS completed,
         json_extract(data, '$.error') AS error FROM session_message WHERE session_id = ? AND type = 'assistant' ORDER BY seq DESC LIMIT 1`,
    )
    .get(sessionID)
  return row && row.time != null && row.completed == null && row.error == null ? { seq: row.seq, at: row.at, updated: row.updated } : null
}

/** Finished assistant messages up to a seq that Core changed after `since` (ms): their seqs, oldest first. */
export function changedAssistants(db, sessionID, upToSeq, since) {
  return db
    .query(
      `SELECT seq FROM session_message WHERE session_id = ? AND type = 'assistant' AND seq <= ? AND time_updated > ?
         AND (json_extract(data, '$.time') IS NULL OR json_extract(data, '$.time.completed') IS NOT NULL OR json_extract(data, '$.error') IS NOT NULL) ORDER BY seq`,
    )
    .all(sessionID, upToSeq, since)
    .map((r) => r.seq)
}

/** The newest message of a session (any role): when it was last active. */
export function lastActivity(db, sessionID) {
  return db.query("SELECT MAX(time_created) AS at, MAX(seq) AS seq FROM session_message WHERE session_id = ?").get(sessionID) ?? { at: null, seq: null }
}

/** Sessions that no longer exist among those given. */
export function gone(db, sessionIDs) {
  const there = new Set()
  for (let i = 0; i < sessionIDs.length; i += 500) {
    const slice = sessionIDs.slice(i, i + 500)
    for (const row of db.query(`SELECT id FROM session_v2 WHERE id IN (${slice.map(() => "?").join(",")})`).all(...slice)) there.add(row.id)
  }
  return sessionIDs.filter((id) => !there.has(id))
}

/** When the user's messages came, by hour of day and weekday (local time): the habits that are counted, never guessed. */
export function activity(db, since = 0) {
  const rows = db
    .query(
      `SELECT m.time_created AS at, m.data FROM session_message m JOIN session_v2 s ON s.id = m.session_id
       WHERE m.type = 'user' AND s.parent_id IS NULL AND m.time_created > ?`,
    )
    .all(since)
  const hours = new Array(24).fill(0)
  const days = new Array(7).fill(0)
  let messages = 0
  let chars = 0
  for (const row of rows) {
    const data = json(row.data)
    if (!human(data)) continue
    const text = userText(data)
    if (hostNotice(text)) continue
    const date = new Date(row.at)
    hours[date.getHours()]++
    days[date.getDay()]++
    messages++
    chars += text.length
  }
  return { hours, days, messages, chars }
}
