// A goal's own logic, free of OpenCode: what a goal says, what a turn reported, and what comes next.
//
// 2026-11-19: a goal is a state of a session, not an agent. `/goal <finish line>` attaches one to the session the user
// is in (build keeps its tools, prompt, model and continuations); nothing is injected and no tool is offered while a
// session has no goal. In five days of the separate "goal" agent nobody picked it once, while 10 of 22 build sessions
// ran past 40 steps: the long work was already in build.
//
// Borrowed (2026-11-14, the user: 「借鉴claude和codex和geminie的架构 ... 然后一个goal」):
// - Claude Code /goal: a standing condition checked after every turn; the doer never decides alone that it is done.
// - Codex /goal: one objective, one stopping condition, the commands that prove progress, pause / resume / clear.
// - The goal-contract pattern: a measurable end state, a check the agent cannot edit, constraints, a turn bound.
// Here the check is a command the user wrote into the goal, run by the plugin itself (never by the model) once the
// agent reports the goal met; without one, "met" is the agent's claim and is said to be one.

export const DEFAULTS = Object.freeze({ maxTurns: 25, maxMinutes: 240, stallTurns: 3, checkTimeoutSec: 900 })

const CHECK_LINE = /^\s*(?:[-*]\s*)?(?:check|verify|检查命令|验证命令|验收命令)\s*[:：]\s*(.+?)\s*$/gim
const TURNS = /(?:max(?:imum)?|at most|最多|上限|不超过)\s*(\d{1,3})\s*(?:turns?|rounds?|轮|次)/i
const TIME = /(?:within|in at most|限时|最多|不超过|budget)\s*(\d{1,4})\s*(h|hours?|小时|m|mins?|minutes?|分钟)/i

/** A goal as the user wrote it: the condition, an optional check command, optional budgets. */
export function parseGoal(raw, defaults = DEFAULTS) {
  const text = String(raw ?? "").trim()
  const checks = [...text.matchAll(CHECK_LINE)].map((match) => match[1].replace(/^`+|`+$/g, "").trim()).filter(Boolean)
  const check = checks[0] || null
  const turns = TURNS.exec(text)
  const time = TIME.exec(text)
  const minutes = time ? Number(time[1]) * (/^(h|hours?|小时)$/i.test(time[2]) ? 60 : 1) : defaults.maxMinutes
  return {
    condition: text.slice(0, 4000),
    check,
    checks: [...new Set(checks)],
    maxTurns: Math.min(Math.max(turns ? Number(turns[1]) : defaults.maxTurns, 1), 200),
    maxMinutes: Math.min(Math.max(minutes, 5), 24 * 60),
  }
}

const STATUS = /GOAL_STATUS\s*[:：]\s*(met|not[_ -]?met|blocked|waiting|done|完成|已完成|未完成|受阻|阻塞|等待)\s*(?:[—–:：-]+\s*)?(.*)$/im

/** The status line a goal turn ends with, or null when the turn gave none. */
export function parseStatus(text) {
  const lines = String(text ?? "").split("\n").map((l) => l.trim()).filter(Boolean)
  for (const line of lines.reverse()) {
    const m = STATUS.exec(line)
    if (!m) continue
    const word = m[1].toLowerCase()
    const status = /^(met|done|完成|已完成)$/.test(word) ? "met" : /^(blocked|受阻|阻塞)$/.test(word) ? "blocked"
      : /^(waiting|等待)$/.test(word) ? "waiting" : "not_met"
    return { status, note: m[2].trim().slice(0, 500) }
  }
  return null
}

const roleOf = (m) => m?.type ?? m?.role ?? m?.info?.role ?? m?.data?.type
const partsOf = (m) => {
  const parts = m?.content ?? m?.parts ?? m?.data?.content ?? []
  return Array.isArray(parts) ? parts : []
}
const goalTag = (m) => m?.metadata?.["opencode.goal"] ?? m?.data?.metadata?.["opencode.goal"]

/**
 * Background work the session started and has not heard the end of, read from the transcript: a shell moved or
 * launched into the background, a background subagent. Core reports each one's end as a synthetic message
 * (metadata.source "shell" / "subagent") that wakes the session, so a goal with such work open can wait for that
 * message instead of being nudged every turn. A start that compaction summarized away is simply not seen: the goal
 * then continues as it did before.
 */
export function openBackground(messages) {
  const open = new Map()
  for (const m of Array.isArray(messages) ? messages : []) {
    const role = roleOf(m)
    if (role === "synthetic") {
      const meta = m?.metadata ?? m?.data?.metadata ?? {}
      if (meta.source === "shell" && typeof meta.shellID === "string") open.delete(meta.shellID)
      if (meta.source === "subagent" && typeof meta.childID === "string") open.delete(meta.childID)
      continue
    }
    if (role !== "assistant") continue
    for (const part of partsOf(m)) {
      if (part?.type !== "tool" && part?.type !== "tool-call") continue
      const input = part.state?.input ?? part.input ?? {}
      if (part.name === "shell_stop" && typeof input.shellID === "string") open.delete(input.shellID)
      if (part.name === "subagent_stop" && typeof input.sessionID === "string") open.delete(input.sessionID)
      if (part.name !== "shell" && part.name !== "subagent") continue
      const said = JSON.stringify(part.state ?? part.output ?? "")
      const shell = /\(shell ID: (sh_[A-Za-z0-9_-]+)\)/.exec(said)
      if (part.name === "shell" && shell) open.set(shell[1], `shell ${shell[1]}`)
      const child = /working in the background \(sessionID: (ses_[A-Za-z0-9_-]+)\)/.exec(said)
      if (part.name === "subagent" && child) open.set(child[1], `subagent ${child[1]}`)
    }
  }
  return [...open.values()]
}

/** The last assistant text and the number of tool calls in a run of messages (the goal's own bookkeeping tool aside). */
function said(messages) {
  let text = ""
  let tools = 0
  for (const m of messages) {
    if (roleOf(m) !== "assistant") continue
    for (const part of partsOf(m)) {
      if (part?.type === "text" && typeof part.text === "string") text = part.text
      if ((part?.type === "tool" || part?.type === "tool-call") && part.name !== "goal_checkpoint") tools++
    }
  }
  return { text, tools }
}

/**
 * What one finished turn looked like, from the session's messages: the last assistant text, its tool calls, what
 * started it and the background work still open. A turn starts at the user's message or at one of this plugin's own
 * messages; Core's notices that arrive mid-turn (a background command's end) do not split it.
 */
export function lastTurn(messages) {
  const list = Array.isArray(messages) ? messages : []
  let start = list.length
  while (start > 0 && roleOf(list[start - 1]) !== "user" && !(roleOf(list[start - 1]) === "synthetic" && goalTag(list[start - 1]))) start--
  const { text, tools } = said(list.slice(start))
  return { text, tools, startedBy: start > 0 ? goalTag(list[start - 1])?.kind ?? "user" : "user",
           ...(start > 0 && list[start - 1]?.id !== undefined ? { boundary: String(list[start - 1].id) } : {}), waitingOn: openBackground(list) }
}

/**
 * The last turn that worked toward the goal. A `/goal` answer queued while the agent was working is consumed in the
 * same busy period, so the session goes idle once for both: the work turn then sits before the answer and is the one
 * to decide on. `answered` says such an answer came after it.
 */
export function workTurn(messages) {
  let list = Array.isArray(messages) ? messages : []
  const waitingOn = openBackground(list)
  let turn = lastTurn(list)
  let answered = false
  while (turn.startedBy === "answer") {
    let at = list.length
    while (at > 0 && !(roleOf(list[at - 1]) === "synthetic" && goalTag(list[at - 1])?.kind === "answer")) at--
    // The answer's own reply is what follows it up to the next message that is not the assistant's. Anything after
    // that (Core's notice that a background command or subagent ended, which wakes a waiting goal) began real work.
    const after = list.slice(at)
    const wake = after.findIndex((m) => roleOf(m) !== "assistant")
    if (wake >= 0) {
      const boundary = after[wake]?.id
      // `answered`: a later answer-only turn was skipped to get here, so this work may already be decided.
      return { ...said(after.slice(wake + 1)), startedBy: "notice", ...(boundary !== undefined ? { boundary: String(boundary) } : {}), waitingOn, answered }
    }
    answered = true
    list = list.slice(0, Math.max(0, at - 1))
    turn = lastTurn(list)
  }
  return { ...turn, waitingOn, answered }
}

/**
 * The next step after a finished turn.
 *   done      the check passed (verified) or the agent reported met with no check (claimed)
 *   verify    the agent reported met and there is a check to run first
 *   pause     blocked on the user
 *   wait      the agent has nothing to do until background work it started reports back; Core's notice wakes it
 *   stop      a budget ran out or the agent stalled
 *   continue  another turn
 */
export function decide(state, turn, now = Date.now(), defaults = DEFAULTS) {
  const reported = parseStatus(turn.text)
  const elapsed = elapsedMinutes(state, now)
  const stalls = turn.tools === 0 && !["met", "blocked", "waiting"].includes(reported?.status) ? (state.stalls ?? 0) + 1 : 0
  if (elapsed >= state.maxMinutes) return { action: "stop", reason: "time", reported, stalls }
  if (reported?.status === "met") {
    const checkpoints = state.checkpoint?.milestones ?? []
    if (checkpoints.some((item) => item.status !== "passed" || !item.evidence?.trim()))
      return { action: "continue", reason: "unfinished_milestones", reported, stalls }
    if (state.check) return { action: "verify", reported, stalls }
    if (!checkpoints.length) return { action: "continue", reason: "needs_evidence", reported, stalls }
    return { action: "review", verified: false, reported, stalls }
  }
  if (reported?.status === "blocked") return { action: "pause", reason: "blocked", reported, stalls }
  if (reported?.status === "waiting") {
    // Waiting is believed only while something is really running; a wait on nothing would stall the goal for good.
    // The turn allowance holds for a wait too: each wait is followed by a woken turn, and a goal that keeps starting
    // background work and waiting would otherwise never reach its limit.
    if (turn.waitingOn?.length)
      return (state.turns ?? 0) >= state.maxTurns
        ? { action: "stop", reason: "turns", reported, stalls: 0 }
        : { action: "wait", on: turn.waitingOn, reported, stalls: 0 }
    return (state.turns ?? 0) >= state.maxTurns
      ? { action: "stop", reason: "turns", reported, stalls }
      : { action: "continue", reason: "nothing_running", reported, stalls }
  }
  if (stalls >= (state.stallTurns ?? defaults.stallTurns))
    return { action: "stop", reason: "stalled", reported, stalls }
  if ((state.turns ?? 0) >= state.maxTurns) return { action: "stop", reason: "turns", reported, stalls }
  return { action: "continue", reported, stalls }
}

/**
 * The rules a session with a goal works under, added to its system prompt. Stable for as long as the goal's words,
 * check and budget are (the prompt prefix stays cached); progress travels in the request-only data frame, see
 * runtime(). A session with no goal, or whose goal is done or cleared, gets nothing.
 */
/**
 * The states in which a goal's progress can still be recorded. A goal that is paused, stopped by itself or waiting for
 * the user's confirmation is not being worked on by the harness, but the user goes on talking to the agent about it
 * ("check that again"), and what that turn finds belongs in the checkpoint: withholding the tool then made every such
 * turn end in a refused call (2026-11-20, "Tool is not available for this request: goal_checkpoint").
 */
const RECORDS = ["active", "paused", "stopped", "review"]
export const recordable = (state) => Boolean(state && RECORDS.includes(state.status))

/** Why goal_checkpoint is not among a request's tools, for the refusal Core words when a model calls it anyway. */
export const withheldReason = (state) =>
  state?.status === "done" ? "this session's goal is finished" : "this session has no goal; /goal <finish line> sets one"

export function rules(state) {
  if (!state || ["done", "cleared", "moved"].includes(state.status)) return null
  if (["stopped", "paused", "review"].includes(state.status)) {
    const word = { stopped: "stopped", paused: "paused", review: "awaiting the user's confirmation" }[state.status]
    return [
      "# Goal",
      `The goal "${state.condition.slice(0, 300)}" is ${word}. Do not keep working toward it on your own and do not write a`,
      "GOAL_STATUS line. Answer the user's messages normally; /goal resume continues it.",
      "If what you do for the user changes a milestone, goal_checkpoint still records it (send only what changed).",
    ].join("\n")
  }
  return [
    "# Goal",
    "The user set a standing goal for this session. Work toward it across turns: after each turn the harness continues",
    "you until the goal is verified, you are blocked on the user, or a budget runs out.",
    "",
    `GOAL: ${state.condition}`,
    state.check ? `CHECK: \`${state.check}\` — the harness runs this itself when you report the goal met; it must exit 0. Do not edit what it runs.` : "CHECK: none given — verify with your own tools; the user confirms the result.",
    `BUDGET: ${state.maxTurns} turns, ${state.maxMinutes} minutes of work.`,
    "",
    "Keep the finish line and constraints fixed while changing tactics. Record a baseline before changing things.",
    "goal_checkpoint keeps a few observable milestones, the evidence for each passed one and the next action; it survives",
    "compaction and a later session. Call it when a milestone changes, not every turn, with only the milestones that",
    "changed: {id, status, evidence} updates a recorded one, the others stay. A milestone is passed when its",
    "actual result was compared with its acceptance condition, not when a file exists.",
    "When several approaches are plausible and independent, try them in parallel (subagent calls sent together, each in",
    "its own git worktree when they edit code), measure each the same way and record them as candidates: the tool",
    "returns which ones no other candidate beats on every measure. Repeating a failed command is not progress.",
    "End every turn with exactly one status line, as its last line:",
    "  GOAL_STATUS: met — <the evidence from this turn>",
    "  GOAL_STATUS: not_met — <what is left and your next step>",
    "  GOAL_STATUS: waiting — <the background command or subagent you wait for; the harness wakes you when it ends>",
    "  GOAL_STATUS: blocked — <what only the user can do or decide>",
    "Report blocked only for what truly needs the user; what needs their explicit word without a goal still needs it",
    "(purchases, sending, publishing, deleting, restarting services). A turn with no tool call is a stall; three in a",
    "row end the goal. Keep each turn's text short.",
  ].join("\n")
}

const MAX_REFERENCES = 12

/** The attachments of a /goal command, in the shape a prompt takes them: files, agents and skills, only those given. A file's
 * mention (offsets into the typed "/goal …" text) is left out: it does not point into the goal's own message. */
export function attachments(prompt) {
  const list = (value) => (Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [])
  const files = list(prompt?.files).filter((file) => typeof file.uri === "string" && file.uri).map(({ mention: _mention, ...file }) => file)
  const agents = list(prompt?.agents).map(({ mention: _mention, ...agent }) => agent)
  const skills = list(prompt?.skills).map(({ mention: _mention, ...skill }) => skill)
  return { ...(files.length ? { files } : {}), ...(agents.length ? { agents } : {}), ...(skills.length ? { skills } : {}) }
}

/** A local file URI's path, or undefined: another host's file (file://host/…) is not one this machine can read. */
const localPath = (uri) => {
  try {
    const url = new URL(uri)
    if (url.protocol !== "file:" || (url.hostname && url.hostname !== "localhost")) return undefined
    return decodeURIComponent(url.pathname)
  } catch {
    return undefined
  }
}

/**
 * What is kept with the goal of each attached file: a local file's path (it can be read again), or only its name for
 * anything else. A pasted picture comes as a data: URI (megabytes of base64) and a link may carry credentials: neither
 * is kept, written to the state file or put in a turn's frame (2026-12-05 review).
 */
export function referencesOf(files = []) {
  return files.slice(0, MAX_REFERENCES).map((file) => {
    const path = localPath(file.uri)
    const name = typeof file.name === "string" && file.name ? file.name.slice(0, 200) : undefined
    return path ? { path, ...(name ? { name } : {}) } : { name: name ?? "attached file", pasted: true }
  })
}

/** How a reference is named to the model: the path to read again, or the name of what only came with the first message. */
export const referenceText = (ref) =>
  ref.path ?? `${ref.name ?? "attached file"} (came only with the message it was attached to; no file to read again)`

const referenceLine = (state) =>
  state.references?.length
    ? {
        references: {
          given_with_goal: state.references.map(referenceText),
          use: "The user's own material for this goal. Look at it again whenever a detail matters (read it; for a picture read with grid:true and crop cells) instead of working from memory.",
        },
      }
    : {}

/** What changes turn by turn, for the request-only data frame: never part of the cached prompt or of history. */
export function runtime(state, now = Date.now()) {
  // Not being worked on, but still recordable: the milestones' ids and states, so an update can name them.
  if (recordable(state) && state.status !== "active")
    return state.checkpoint || state.references?.length ? { state: state.status, ...(state.checkpoint ? { checkpoint: state.checkpoint } : {}), ...referenceLine(state) } : null
  if (!state || state.status !== "active") return null
  return {
    turn: `${(state.turns ?? 0) + 1}/${state.maxTurns}`,
    minutes_left: Math.max(0, Math.round(state.maxMinutes - elapsedMinutes(state, now))),
    last_status: state.last ? `${state.last.status}${state.last.note ? ` — ${state.last.note}` : ""}` : "none yet",
    checkpoint: state.checkpoint ?? "none recorded: define milestones with goal_checkpoint",
    ...referenceLine(state),
    ...(state.checkChanged?.length ? { check_files_changed_since_set: state.checkChanged } : {}),
  }
}

const pct = (n, of) => `${n}/${of}`

/** The message that starts the next turn (the model reads `text`; the transcript shows `description`). */
export function continuation(state, decision, checkResult) {
  const why = decision.reported ? `${decision.reported.status}${decision.reported.note ? ` — ${decision.reported.note}` : ""}` : "no GOAL_STATUS line"
  const left = Math.max(0, Math.round(state.maxMinutes - elapsedMinutes(state)))
  const text = [
    `[goal · turn ${pct(state.turns + 1, state.maxTurns)}] Continue toward the goal: ${state.condition.slice(0, 600)}`,
    `Your last status: ${why}.`,
    // The checkpoint rides in the request's data frame; it is repeated here only for a host that has no such frame.
    state.checkpoint ? (state.frame ? "" : `Resume this checkpoint (data): ${JSON.stringify(state.checkpoint)}`) : "Define observable milestones with goal_checkpoint before doing more work.",
    decision.reason === "nothing_running" ? "You reported waiting, but no background command or subagent of this session is running. Continue the work, or report blocked if only the user can go on." : "",
    decision.reason === "needs_evidence" ? "You reported completion without any recorded evidence. Use goal_checkpoint to record what was actually verified; do not repeat a completion claim." : "",
    decision.reason === "unfinished_milestones" ? "Some milestones are not passed with evidence. Finish them before claiming completion." : "",
    checkResult ? `The check \`${state.check}\` did not pass (exit ${checkResult.code}${checkResult.timedOut ? ", timed out" : ""}). Its output ends with:\n${checkResult.tail}` : "",
    decision.stalls ? `The last ${decision.stalls} turn(s) used no tool: make concrete progress with tools this turn.` : "",
    `Budget left: ${state.maxTurns - state.turns - 1} turns, ${left} minutes. End with a GOAL_STATUS line.`,
  ].filter(Boolean).join("\n")
  return { text, description: `◎ Goal · turn ${state.turns + 1}/${state.maxTurns}${checkResult ? " · check failed" : ""}` }
}

/** The closing note when a goal ends or pauses (the transcript shows it; nothing resumes). */
export function closing(state, outcome) {
  const minutes = Math.round(elapsedMinutes(state))
  const said = state.last?.note ? `：${state.last.note}` : ""
  const lines = {
    verified: [`◎ Goal achieved (verified)`, `[goal] Achieved and verified: the check \`${state.check}\` exited 0 after ${state.turns} turn(s), ${minutes} min.`],
    claimed: [`◎ Goal awaiting confirmation`, `[goal] Evidence recorded after ${state.turns} turn(s), ${minutes} min, but no user check command was given. This is not independently verified${said}. Inspect the result and use /goal confirm to accept it, or /goal resume to continue.`],
    blocked: [`◎ Goal paused · needs you`, `[goal] Paused: blocked on the user${said}. /goal resume continues it.`],
    interrupted: [`◎ Goal paused · interrupted`, `[goal] Paused because the user interrupted the turn. /goal resume continues it.`],
    failed: [`◎ Goal paused · the turn failed`, `[goal] Paused: the turn failed. /goal resume continues it.`],
    changed: [`◎ Goal awaiting confirmation · its check changed`, `[goal] The check \`${state.check}\` exited 0 after ${state.turns} turn(s), ${minutes} min, but files it runs changed after the goal was set: ${(state.checkChanged ?? []).join(", ")}. A check edited during the work proves nothing by itself. Inspect the change and use /goal confirm to accept, or /goal resume to continue.`],
    stalled: [`◎ Goal stopped · ${state.stallTurns ?? DEFAULTS.stallTurns} turns without a tool call`, `[goal] Stopped: ${state.stallTurns ?? DEFAULTS.stallTurns} turns in a row made no tool call.`],
    turns: [`◎ Goal stopped · ${state.maxTurns} turns used`, `[goal] Stopped: the budget of ${state.maxTurns} turns is used up${said}.`],
    time: [`◎ Goal stopped · ${state.maxMinutes} minutes used`, `[goal] Stopped: the time budget of ${state.maxMinutes} minutes is used up${said}.`],
    cleared: [`◎ Goal cleared`, `[goal] Cleared by the user.`],
  }[outcome]
  // A goal that ended gets one short closing turn, so the user sees how it ended where they read (a note that does not
  // resume waits in the inbox, unseen, until their next message). Pauses need none: the user is there already.
  const wrapUp = ["verified", "claimed", "changed", "stalled", "turns", "time"].includes(outcome)
  return {
    description: lines[0],
    text: wrapUp ? `${lines[1]}\nTell the user in one or two lines how the goal ended and what shows it; do not start new work and do not write a GOAL_STATUS line.` : lines[1],
    resume: wrapUp,
  }
}

/** /goal's arguments: a subcommand, or a new goal. */
export function command(args) {
  const text = String(args ?? "").trim()
  const word = text.toLowerCase()
  if (!text || word === "status" || word === "状态") return { op: "status" }
  if (["clear", "stop", "off", "reset", "none", "cancel", "清除", "取消", "停止"].includes(word)) return { op: "clear" }
  if (["pause", "暂停"].includes(word)) return { op: "pause" }
  if (["resume", "continue", "继续", "恢复"].includes(word)) return { op: "resume" }
  // A goal of another session, by its session id: this session takes it over with its milestones and used budget.
  const other = /^(?:resume|continue|继续|恢复)\s+(ses_[A-Za-z0-9_-]+)$/i.exec(text)
  if (other) return { op: "resume", from: other[1] }
  if (["confirm", "accept", "确认完成", "验收通过"].includes(word)) return { op: "confirm" }
  if (/^edit\s+/i.test(text)) return { op: "edit", goal: text.replace(/^edit\s+/i, "") }
  return { op: "set", goal: parseGoal(text) }
}

/** One line of status for /goal with no arguments. */
export function status(state, now = Date.now()) {
  if (!state) return { description: "◎ No goal set", text: "[goal] No goal is set in this session. /goal <finish line> sets one." }
  const minutes = Math.round(elapsedMinutes(state, now))
  const waiting = state.status === "active" && state.waiting ? ` · waiting for ${state.waiting.on.join(", ")}` : ""
  const description = `◎ Goal ${state.status}${waiting} · ${state.turns}/${state.maxTurns} turns · ${minutes}/${state.maxMinutes} min`
  const text = [`[goal] ${state.status}${waiting}: ${state.condition.slice(0, 300)}`,
    state.check ? `check: ${state.check}` : "check: none",
    `turns ${state.turns}/${state.maxTurns}, ${minutes}/${state.maxMinutes} active min`,
    state.checkpoint ? `milestones ${state.checkpoint.milestones.filter((item) => item.status === "passed").length}/${state.checkpoint.milestones.length}; next: ${state.checkpoint.next}` : "milestones: not recorded",
    state.last ? `last: ${state.last.status}${state.last.note ? ` — ${state.last.note}` : ""}` : ""].filter(Boolean).join("\n")
  return { description, text }
}

/**
 * The goal as a sidebar draws it: plain values only, no sentence the model would read. `state` says what is going on in
 * one word; `actions` are what a person may do from here, in the order they are offered. Null without a goal worth
 * showing (never set, cleared, or moved to another session).
 */
/**
 * The user may accept a goal that awaits their confirmation, and one at rest (paused or stopped) whose every milestone
 * is recorded as passed. Accepting is the user's word, not a check: the goal is done as "accepted", never "verified".
 */
export function acceptable(state) {
  if (!state) return false
  if (state.status === "review") return true
  const milestones = state.checkpoint?.milestones ?? []
  return ["paused", "stopped"].includes(state.status) && milestones.length > 0 && milestones.every((item) => item.status === "passed")
}

export function sidebarView(state, now = Date.now()) {
  if (!state || state.status === "cleared" || state.status === "moved") return null
  const waiting = state.status === "active" && Boolean(state.waiting && !state.waiting.wokeAt)
  // Evidence rides along for the dialog a click opens; the sidebar's own rows are the title and the mark.
  const milestones = (state.checkpoint?.milestones ?? []).map((item) => ({ id: item.id, title: item.title, status: item.status, ...(item.evidence ? { evidence: String(item.evidence).slice(0, 600) } : {}) }))
  const used = Math.round(elapsedMinutes(state, now))
  // What /goal resume itself requires: budget left. A goal without it can only be cleared (or edited by command).
  const exhausted = (state.turns ?? 0) >= state.maxTurns || elapsedMinutes(state, now) >= state.maxMinutes
  const again = exhausted ? [] : ["resume"]
  return {
    state: waiting ? "waiting" : state.status,
    condition: state.condition,
    turns: state.turns ?? 0,
    maxTurns: state.maxTurns,
    minutes: used,
    maxMinutes: state.maxMinutes,
    ...(waiting ? { waitingOn: state.waiting.on.length } : {}),
    milestones,
    passed: milestones.filter((item) => item.status === "passed").length,
    ...(state.checkpoint?.next ? { next: state.checkpoint.next } : {}),
    checks: (state.checks ?? (state.check ? [state.check] : [])).length,
    ...(state.status === "done" ? { verified: state.verified !== false && state.acceptedBy !== "user", acceptedBy: state.acceptedBy ?? "check" } : {}),
    ...(state.last?.note ? { note: String(state.last.note).slice(0, 200) } : {}),
    ...(exhausted && state.status !== "done" ? { exhausted: true } : {}),
    // Paused because the agent said only the user can go on: the sidebar says "needs you", and why.
    ...(state.status === "paused" && state.last?.status === "blocked" ? { blocked: true } : {}),
    actions: state.status === "active" ? ["pause", "clear"]
      // A goal at rest whose every milestone is passed is, as far as its record goes, finished: accepting it is offered
      // first (the agent often reports "blocked — delivered, awaiting your confirmation" instead of "met").
      : state.status === "paused" || state.status === "stopped" ? [...(acceptable(state) ? ["confirm"] : []), ...again, "clear"]
      : state.status === "review" ? ["confirm", ...again, "clear"] : ["clear"],
    rev: state.rev ?? 0,
  }
}

/** Pausing and waiting for background work do not spend active-time budget; resuming never gives back used turns. */
export function elapsedMinutes(state, now = Date.now()) {
  const end = state.pausedAt ?? now
  // A wait lasts from when the agent stopped for its background work until it worked again (wokeAt), or until now.
  if (state.waiting) return Math.max(0, end - state.started - (state.pausedMs ?? 0) - Math.max(0, Math.min(end, state.waiting.wokeAt ?? end) - state.waiting.since)) / 60000
  return Math.max(0, end - state.started - (state.pausedMs ?? 0)) / 60000
}

/**
 * Which candidates no other candidate beats: one is dominated when another is at least as good on every measure and
 * strictly better on one. Measures a candidate lacks count as worst. With one measure this is simply the best; with
 * several it keeps every real trade-off and drops the rest, so nothing is ranked by an invented score.
 */
export function pareto(candidates, objectives) {
  const names = Object.keys(objectives ?? {})
  const value = (c, name) => {
    const v = c.metrics?.[name]
    const n = typeof v === "number" && Number.isFinite(v) ? v : objectives[name] === "max" ? -Infinity : Infinity
    return objectives[name] === "max" ? -n : n   // smaller is better from here on
  }
  const beats = (a, b) => names.every((n) => value(a, n) <= value(b, n)) && names.some((n) => value(a, n) < value(b, n))
  const dominated = []
  const frontier = []
  for (const c of candidates) {
    const by = candidates.find((other) => other !== c && beats(other, c))
    if (by) dominated.push({ id: c.id, by: by.id })
    else frontier.push(c.id)
  }
  return { frontier, dominated }
}

/** Agent-reported progress, never an independent acceptance signal. */
export function checkpoint(state, input, now = Date.now()) {
  if (!recordable(state)) throw new Error(state?.status === "done" ? "This session's goal is finished: there is nothing left to record." : "No goal in this session. /goal <finish line> sets one.")
  if (!input.next?.trim()) throw new Error("A concrete next action is required.")
  const sent = input.milestones ?? []
  if (!Array.isArray(sent)) throw new Error("milestones is a list of {id, title, status, evidence}.")
  // The list is merged by id into what is recorded, in the recorded order with new ones after: a call says what changed and
  // nothing else. Models update the one milestone they finished and leave out its title (2026-11-20: {id, status, evidence}
  // was refused for the missing title; before that a status left out refused a whole plan). So a known id needs nothing
  // but what changed: title, status and evidence it does not send stay as they were. A new id needs its title and starts
  // pending. A milestone is dropped only by naming it in `remove`.
  const before = new Map((state.checkpoint?.milestones ?? []).map((item) => [item.id, item]))
  const ids = new Set()
  const changed = new Map()
  for (const item of sent) {
    const id = typeof item?.id === "string" ? item.id.trim() : ""
    if (!id) throw new Error("Each milestone needs an id.")
    if (ids.has(id)) throw new Error(`Milestone ${JSON.stringify(id)} is listed twice. IDs are unique.`)
    ids.add(id)
    const had = before.get(id)
    const title = item.title?.trim() ? item.title : had?.title
    if (!title) throw new Error(`Milestone ${JSON.stringify(id)} is new, so it needs a title: its acceptance condition in a few words.${before.size ? ` Recorded ids: ${[...before.keys()].join(", ")}.` : ""}`)
    const status = item.status ?? had?.status ?? "pending"
    if (!["pending", "in_progress", "passed"].includes(status)) throw new Error(`Milestone ${JSON.stringify(id)}: status is pending, in_progress or passed.`)
    const evidence = item.evidence?.trim() ? item.evidence : had && status === had.status ? had.evidence : undefined
    if (status === "passed" && !evidence?.trim()) throw new Error(`Milestone ${JSON.stringify(id)} is passed, so it needs evidence: what was compared with its acceptance condition.`)
    changed.set(id, { id, title, status, ...(evidence ? { evidence } : {}) })
  }
  const remove = new Set(Array.isArray(input.remove) ? input.remove : [])
  for (const id of remove) if (!before.has(id)) throw new Error(`Cannot remove ${JSON.stringify(id)}: no milestone has that id. Recorded ids: ${[...before.keys()].join(", ") || "none"}.`)
  const milestones = [
    ...[...before.values()].filter((item) => !remove.has(item.id)).map((item) => changed.get(item.id) ?? item),
    ...[...changed.values()].filter((item) => !before.has(item.id)),
  ]
  if (!milestones.length) throw new Error("Record at least one observable milestone: {id, title}.")
  if (milestones.length > 12) throw new Error(`That makes ${milestones.length} milestones; keep at most 12. Drop finished detail with remove: [ids].`)
  let compared
  if (input.candidates !== undefined || input.objectives !== undefined) {
    const objectives = input.objectives ?? {}
    const names = Object.keys(objectives)
    if (!Array.isArray(input.candidates) || input.candidates.length < 2 || input.candidates.length > 12 || !names.length || names.length > 6
        || names.some((n) => !["min", "max"].includes(objectives[n])))
      throw new Error("Comparing needs 2 to 12 candidates and 1 to 6 objectives, each \"min\" or \"max\".")
    const seen = new Set()
    for (const c of input.candidates) {
      if (!c.id?.trim() || seen.has(c.id) || !c.metrics || typeof c.metrics !== "object")
        throw new Error("Each candidate needs a unique id and its measured metrics.")
      seen.add(c.id)
    }
    const candidates = input.candidates.map((c) => ({ id: c.id, ...(c.summary ? { summary: String(c.summary).slice(0, 300) } : {}),
      metrics: Object.fromEntries(names.filter((n) => typeof c.metrics[n] === "number" && Number.isFinite(c.metrics[n])).map((n) => [n, c.metrics[n]])) }))
    compared = { objectives, candidates, ...pareto(candidates, objectives) }
  }
  return { ...state, checkpoint: {
    milestones,
    next: input.next, at: now, source: "agent-reported",
    ...(compared ? { compared } : state.checkpoint?.compared ? { compared: state.checkpoint.compared } : {}),
  } }
}
