// What the user said, read from OpenCode's own database (read only). Only the user's own words count as what they said: a
// message typed in OpenCode's terminal window (metadata "opencode.interactive" client "tui") of a top session. Subagents,
// reviewers, probes, controllers and scripts (`opencode run`) write user-role messages too; they are not the user (2026-11-30
// audit: half of Engineering Memory's "user statements" were other agents' prompts, and it stored "User is a subagent…").

import { Database } from "bun:sqlite"
import { classifyLocation } from "./temporal.mjs"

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
/** A speaker may limit this utterance to the present exchange. Later, separately authorized statements remain independent. */
// A direct withdrawal is a control instruction even before the first tool or review.
// It can decline retention or block a downgrade. It never authorizes a deletion.
export function permanentErasureRequested(text) {
  const line = String(text ?? "").trimStart().slice(0, 512)
  const en = line.match(/^(?:(?:please|can you|could you|would you)\s+)?(?:erase(?:\s+for good)?|permanently (?:delete|remove|forget|erase)|(?:delete|remove|forget) for good)\s+/i)
  if (en) {
    const object = line.slice(en[0].length)
    return /^(?:what I (?:said|told|shared|mentioned)|(?:my|the|this|that|all)\s+(?:memor(?:y|ies)|facts?|records?|personal (?:information|data))\b)/i.test(object)
      || /\b(?:from (?:your )?memory|(?:the|this|that|whole) memory of|memory_forget\b[^.!?\n]{0,48}\berase\s*[:=]?\s*true)\b/i.test(object)
  }
  const zh = line.replace(/^(?:请(?:你|帮我)?|麻烦(?:你)?|帮我)?\s*/, "")
  return /^(?:永久|彻底|完全)(?:删除|清除|抹去|擦除|忘掉|忘记)(?:我(?:之前|刚刚|刚才|曾经)?(?:说过|说的|提过|告诉)|[^。！？\n]{0,80}(?:记忆|个人信息))/.test(zh)
    || /^(?:把|将)[^。！？\n]{0,80}(?:记忆|个人信息)\s*(?:永久|彻底|完全)(?:删除|清除|抹去|擦除|忘掉|忘记)/.test(zh)
}

export const retentionDenied = (text) => permanentErasureRequested(text) || /(?:不要|别|无需|不用)(?:把.{0,20})?(?:记住|记入记忆|写入记忆|加入记忆)|(?:不要|别)(?:记录|保存|存档)(?:这段对话|这条消息|我的个人信息)|不留记录|仅限本次(?:对话|会话)|\b(?:do not|don't|never) remember (?:this|that|what)|\b(?:do not|don't) (?:record|save|retain|store) (?:this (?:conversation|message)|(?:this|that) (?:in|to) (?:your )?memory)|\boff the record\b/i.test(String(text ?? ""))
/** Permission for precision belongs to the verified speaker of these words, never to a field supplied by a model. */
export const addressRetentionRequested = (text) => !retentionDenied(text) && /(?:^|[，,。.!]\s*)(?:(?:请|麻烦|帮我|请帮我|请你)\s*)?(?:记住|记下|牢记|保存|留存|保留)|(?:我同意|我允许)(?:你|将|把|保存|记住)|(?:^|[.!?,]\s*)(?:(?:please|can you|could you|would you)\s+)?(?:remember|save|store|keep)\s+(?:that|this|my|the|our|it)\b|\bI (?:consent|give permission) to (?:saving|storing|retaining)\b/i.test(String(text ?? ""))


// Free-form digests and model answers have session provenance, not an exhaustive
// file manifest. A session with a narrower read policy cannot inherit them from
// an unrestricted session. This is an isolation signal, never a grant to read a
// file. Core still authorizes individual UEG reads. Re-read on each handoff.
export function isolatedReads(db, id) {
  const columns = db.query("PRAGMA table_info(session_v2)").all()
  if (!columns.length) return true
  if (!columns.some((c) => c.name === "permission")) return false
  const row = db.query("SELECT permission FROM session_v2 WHERE id = ?").get(id)
  if (!row) return true
  if (row.permission == null) return false
  return limitedRules(json(row.permission))
}

// Core includes these prompts in the default Build role. Session overrides
// are always checked separately, even when the active agent is unrestricted.
export function limitedRules(rules, role = false) {
  if (role && !rules?.some?.((r) => r?.action === "*" && r.resource === "*" && r.effect === "allow")) return true
  if (!Array.isArray(rules)) return true
  return rules.some((r) => {
    if (!r || typeof r.action !== "string" || typeof r.resource !== "string") return true
    if (r.effect === "allow") return false
    if (role && r.effect === "ask" && ((r.action === "external_directory" && r.resource === "*") ||
        (r.action === "read" && ["*.env", "*.env.*"].includes(r.resource)))) return false
    // Core uses * and ? in action names. Match only the two file gates, so
    // an unrelated restriction such as web_* does not disable the profile.
    if (!r.action || r.action.length > 128) return true
    const action = new RegExp("^" + r.action.replace(/[^a-zA-Z0-9_*?]/g, "#").replace(/\*+/g, ".*").replaceAll("?", ".") + "$")
    return action.test("read") || action.test("external_directory")
  })
}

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
/** A sentence the user spoke in Live (C's bridge: metadata "opencode.live" kind "speech"): their words as a recogniser heard
 *  them. A microphone also hears other people and a recogniser mishears ("红色方块" → "魔兽方块"), so what rests only on heard
 *  words waits as a candidate until the user confirms it (extract.mjs, gate "heard"). */
export const spoken = (data) => data?.metadata?.["opencode.live"]?.kind === "speech"
const heardBy = (data) => {
  const asr = data?.metadata?.["opencode.live"]?.asr
  return { tier: typeof asr?.tier === "string" ? asr.tier : null, model: typeof asr?.model === "string" ? asr.model.slice(0, 60) : null }
}

const clip = (text, n) => {
  const t = String(text ?? "").replace(/\s+/g, " ").trim()
  return t.length > n ? t.slice(0, n - 1) + "…" : t
}
const first = (value) => (typeof value === "string" ? value : Array.isArray(value) ? first(value[0]) : value && typeof value === "object" ? first(Object.values(value).find((v) => typeof v === "string") ?? "") : "")

const recallAction = /^(?:memory_|trace_|goal_|checkpoint|conversation_search$|recent_chats$|context_evidence$|search_context$|decompress$|compress$)/i
/** A tool as a program names it is its server and its own name with a dot between. */
const looksBack = (name) => recallAction.test(String(name).replaceAll(".", "_"))

/** What a call says of itself in one line, whatever tool it was (Core, tool/did.ts): what was done and, after " → ", what came of it. */
const DID = "opencode.did"
/** On a user's message: what they did in the side panel themselves since the one before, in lines of the same kind (Core, workbench/trail.ts). */
const TRAIL = "opencode.trail"
const MAX_DID = 360
/** Of a program's calls: how it began and what it came to. */
const PROGRAM_ENDS = 5
/**
 * What a program (Code Mode) did, by its calls: each says itself in one line, as a call of its own does. Every tool of a connected server is called in one
 * unless its owner says otherwise, so without these a mail sent or a page filled in through a tool added later left nothing here. Its source, its answer
 * and its errors are never read: a program can fail before it recorded a call, and one that looked something up can have said it again to another tool,
 * so one with a look back among its calls, or with calls it no longer lists, leaves nothing at all.
 */
const programActions = (meta) => {
  const calls = Array.isArray(meta?.toolCalls) ? meta.toolCalls : []
  if (meta?.toolCallsOmitted) return []
  const said = calls.filter((call) => typeof call?.tool === "string" && typeof call.did === "string" && call.did.trim())
  // One cut off with its program did not fail: whether it was done nobody knows.
  const ended = (call) => (call.status === "completed" ? "" : typeof call.error === "string" && call.error.startsWith("interrupted") ? " … cut off" : " ✗")
  const lines = said.map((call) => `${call.tool}: ${clip(call.did, MAX_DID)}${ended(call)}`)
  if (lines.length <= 2 * PROGRAM_ENDS) return lines
  return [...lines.slice(0, PROGRAM_ENDS), `… ${lines.length - 2 * PROGRAM_ENDS} more calls`, ...lines.slice(-PROGRAM_ENDS)]
}
/** Theirs, among what was done: no tool's line, so it is never taken for one (explore.mjs pinAction). */
const trailOf = (data) => {
  const lines = data?.metadata?.[TRAIL]
  return Array.isArray(lines) ? lines.filter((line) => typeof line === "string" && line.trim()).map((line) => `the user in the side panel: ${clip(line, MAX_DID)}`) : []
}

/**
 * A notice of the host's that work beside the conversation has ended, by the same line (Core, session/subagent-completion.ts): what a child did stands in
 * its own session, which is not read, so a mail it sent from the background left nothing here.
 */
const endedOf = (data) => {
  const line = data?.metadata?.[DID]
  if (typeof line !== "string" || !line.trim()) return []
  const { source, state } = data.metadata
  return [`${typeof source === "string" ? source : "in the background"}: ${clip(line, MAX_DID)}${state === undefined || state === "completed" ? "" : " ✗"}`]
}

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
    // A lookup can quote a withdrawn value even when it returned no matches.
    if (looksBack(name)) continue
    const meta = part.state?.metadata
    if ([meta?.toolCalls, meta?.calls].some(calls => calls && JSON.stringify(calls).split('"').some(looksBack))) continue
    if (name === "execute") {
      out.push(...programActions(meta))
      continue
    }
    let what
    if (typeof meta?.[DID] === "string" && meta[DID].trim()) what = clip(meta[DID], MAX_DID)
    else if (name === "shell" || name === "bash") what = clip(input.command, 200)
    else if (["read", "edit", "write", "multiedit"].includes(name)) what = clip(input.path ?? input.filePath, 160)
    else if (name === "webfetch" || name === "web_open") what = clip(input.url, 160)
    else if (name === "grep" || name === "glob") what = clip(`${input.pattern ?? ""} ${input.path ?? ""}`, 160)
    else if (name === "question") what = clip(JSON.stringify(input.questions ?? input).slice(0, 300), 200)
    else what = clip(first(input), 120)
    const failed = part.state?.status === "error" || part.state?.error
    // Core keeps an error with its kind; what it says is its message.
    const why = part.state?.error?.message ?? part.state?.error ?? ""
    const error = failed ? clip(typeof why === "string" ? why : JSON.stringify(why), 140) : ""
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

/** What a user message asked, or null when it is none of the user's (the host's notices, another program's prompt, nothing said). */
const asked = (data) => {
  if (!human(data) && !spoken(data)) return null
  const text = userText(data).trim()
  return !text || hostNotice(text) ? null : text
}

/** The seq of the user's own last turn before `seq` (null: there is none): where the reply standing at `seq` begins. */
export function askedBefore(db, sessionID, seq) {
  return priorRequest(db, sessionID, seq)?.seq ?? null
}

function priorRequest(db, sessionID, seq) {
  for (let at = seq; ; ) {
    const row = db.query("SELECT seq, data FROM session_message WHERE session_id = ? AND type = 'user' AND seq < ? ORDER BY seq DESC LIMIT 1").get(sessionID, at)
    if (!row) return null
    const data = json(row.data)
    const text = data && asked(data)
    if (text) return { seq: row.seq, text }
    at = row.seq
  }
}

/**
 * The conversation after `afterSeq`: the user's own messages, and the assistant's words between them (one entry per user turn,
 * the assistant's messages of that turn joined). [{seq, role, at, text, through}]. `through`: the last message an entry was made
 * of; a reply that ends in tool calls has its words at `seq` and has been read `through` a later one.
 */
/** The user's message a turn or passage is the text of (withdrawal.screen's `of`): its sequence; none for a reply. */
export const ofTurn = (t) => (t?.role === "user" && Number.isInteger(t.seq) ? t.seq : undefined)

/** A turn as it is sent to Core's screen: its text and what it did, one record. */
export const forScreen = (t) => ({ text: t.text, actions: t.actions ?? [] })
const ERASED = "[withdrawn: the user erased this]"
/**
 * A turn as Core's screen handed it back (`out`, what `forScreen` sent). A record that says a withdrawn statement across its fields
 * comes back withheld whole, its shape kept and its fields gone ({"[withdrawn: …]": ""}), and an older Core's as its notice alone:
 * the turn is then that notice, and did nothing that can be told. Never a turn without text (the 5.195 run: indexTurns threw on it
 * at every pass, the purge never ended, and Memory stayed shut).
 */
export function fromScreen(t, out) {
  const notice = typeof out === "string" ? out : Object.keys(out ?? {}).find((k) => k.startsWith("[")) ?? ERASED
  const text = typeof out?.text === "string" ? out.text : notice
  return { ...t, text, ...(t.actions ? { actions: Array.isArray(out?.actions) ? out.actions : [] } : {}) }
}

export function turns(db, sessionID, afterSeq = -1, { assistantChars = 6000, maxActions = 40, beforeSeq = Number.MAX_SAFE_INTEGER } = {}) {
  const rows = db
    .query(`SELECT id, seq, type, time_created AS at, data FROM session_message WHERE session_id = ? AND seq > ? AND seq < ?
      AND (type IN ('user', 'assistant') OR (type = 'synthetic' AND json_extract(data, '$.metadata."${DID}"') IS NOT NULL)) ORDER BY seq`)
    .all(sessionID, afterSeq, beforeSeq)
  const out = []
  let reply = null
  let request
  // What the user did in the side panel before they said something stands with the reply to it, as something done: never in
  // their own turn, which holds their words and nothing else (what is quoted, forgotten or erased of it is what they said).
  let trail = []
  const flush = () => {
    if (reply && (reply.text.trim() || reply.actions.length)) {
      out.push({ ...reply, text: reply.text.trim().slice(-assistantChars), actions: [...reply.actions, ...trail].slice(-maxActions) })
      trail = []
    }
    reply = null
  }
  for (const row of rows) {
    const data = json(row.data)
    if (!data) continue
    if (row.type === "synthetic") {
      // It stands with the reply it came into; before one, with the one that goes on from it.
      if (reply) reply = { ...reply, through: row.seq, actions: [...reply.actions, ...endedOf(data)] }
      else trail = [...trail, ...endedOf(data)].slice(-8)
      continue
    }
    if (row.type === "user") {
      const text = asked(data)
      if (text === null) continue
      request = { seq: row.seq, text }
      const heard = !human(data)
      flush()
      trail = [...trail, ...trailOf(data)].slice(-8)
      const tz = typeof data?.metadata?.timezone === "string" ? data.metadata.timezone : null
      out.push({ id: row.id ?? null, seq: row.seq, through: row.seq, role: "user", at: row.at, ...(tz ? { tz } : {}), ...(heard ? { heard: heardBy(data) } : {}), text })
    } else {
      const text = assistantText(data)
      const did = actions(data)
      if (!text && !did.length) continue
      const model = data?.model?.id ? `${data.model.providerID ?? ""}/${data.model.id}` : null
      // The assistant's words and actions of a turn, all of them (the conclusion comes at the end; the cut keeps it).
      // A caller may detach this reply or resume inside it. Keep provenance, never the original quote.
      if (request === undefined) request = priorRequest(db, sessionID, row.seq)
      if (!request) continue
      reply = reply
        ? { ...reply, id: row.id ?? reply.id ?? null, seq: text ? row.seq : reply.seq, through: row.seq, at: row.at, text: text ? `${reply.text}\n${text}` : reply.text, actions: [...reply.actions, ...did], model: model ?? reply.model }
        : { id: row.id ?? null, seq: row.seq, through: row.seq, role: "assistant", at: row.at, text, actions: did, model,
            firstSeq: row.seq, replyTo: request.seq,
            originDenied: retentionDenied(request.text) || classifyLocation(request.text).tier === "exact_address" }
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
       AND (json_extract(data, '$.metadata."opencode.interactive".client') = 'tui'
            OR json_extract(data, '$.metadata."opencode.live".kind') = 'speech') LIMIT 1`,
    )
    .get(sessionID, afterSeq)
}

/** A tool result may arrive between two completed steps. The user request stays open throughout
 * that chain, including the gap before the next assistant row exists. Preserve the start time of
 * the latest step for abandoned-work recovery. Older steps without finish keep their old meaning. */
export function runningAssistant(db, sessionID) {
  const row = db.query(`SELECT type, seq, time_created AS at, time_updated AS updated,
      json_extract(data,'$.time') AS time, json_extract(data,'$.time.completed') AS completed,
      json_extract(data,'$.error') AS error, json_extract(data,'$.finish') AS finish
      FROM session_message WHERE session_id=? AND type IN ('assistant','idle') ORDER BY seq DESC LIMIT 1`).get(sessionID)
  if (!row || row.type === "idle" || row.error != null) return null
  const tool = row.finish === "tool-calls"
  if (!tool && (row.time == null || row.completed != null)) return null
  const request = db.query(`SELECT type, seq FROM session_message WHERE session_id=? AND seq<? AND type IN ('user','idle') ORDER BY seq DESC LIMIT 1`).get(sessionID,row.seq)
  const chain = request?.type === "user" && (tool || db.query(`SELECT 1 FROM session_message WHERE session_id=? AND seq>? AND seq<? AND type='assistant'
      AND json_extract(data,'$.finish')='tool-calls' LIMIT 1`).get(sessionID,request.seq,row.seq))
  return { seq: chain ? request.seq : row.seq, at: row.at, updated: row.updated }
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
