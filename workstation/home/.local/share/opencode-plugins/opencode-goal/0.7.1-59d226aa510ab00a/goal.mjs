// A goal's own logic, free of OpenCode: what a goal says, what a turn reported, and what comes next.
//
// 2026-11-19: a goal is a state of a session, not an agent. `/goal <finish line>` attaches one to the session the user
// is in (build keeps its tools, prompt, model and continuations). In five days of the separate "goal" agent nobody picked
// it once, while 10 of 22 build sessions ran past 40 steps: the long work was already in build.
//
// 2026-12-22: without a goal a session keeps a task ledger, and it is the host that says when one is due. Left to the model
// it was kept in 10 of 89 sessions that needed none, and in 1 of the 8 that did (compressed, or the user back with what
// was still wrong), mostly in one call at the very end; and once kept, nothing said that it was behind.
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
 * then continues as it did before. Any other call may say that its outcome comes later (metadata.awaits: what it waits for), in a
 * message of the host that names the call (metadata.call): OpenCode's own new version starts once no turn runs, which it never
 * would under a goal that keeps the session at work.
 */
export function openBackground(messages) {
  const open = new Map()
  for (const m of Array.isArray(messages) ? messages : []) {
    const role = roleOf(m)
    if (role === "synthetic") {
      const meta = m?.metadata ?? m?.data?.metadata ?? {}
      if (meta.source === "shell" && typeof meta.shellID === "string") open.delete(meta.shellID)
      if (meta.source === "subagent" && typeof meta.childID === "string") open.delete(meta.childID)
      if (typeof meta.call === "string") open.delete(meta.call)
      continue
    }
    if (role !== "assistant") continue
    for (const part of partsOf(m)) {
      if (part?.type !== "tool" && part?.type !== "tool-call") continue
      const input = part.state?.input ?? part.input ?? {}
      if (part.name === "shell_stop" && typeof input.shellID === "string") open.delete(input.shellID)
      if (part.name === "subagent_stop" && typeof input.sessionID === "string") open.delete(input.sessionID)
      const awaits = part.state?.metadata?.awaits
      if (typeof awaits === "string" && awaits && typeof part.id === "string") open.set(part.id, awaits.slice(0, 120))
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
  // A state without a budget (a ledger, or one written wrong) never runs on: fail closed (2026-12-06 review)
  if (!Number.isFinite(state.maxTurns) || !Number.isFinite(state.maxMinutes)) return { action: "stop", reason: "no_budget", reported, stalls: 0 }
  const elapsed = elapsedMinutes(state, now)
  const stalls = turn.tools === 0 && !["met", "blocked", "waiting"].includes(reported?.status) ? (state.stalls ?? 0) + 1 : 0
  if (elapsed >= state.maxMinutes) return { action: "stop", reason: "time", reported, stalls }
  if (reported?.status === "met") {
    const checkpoints = state.checkpoint?.milestones ?? []
    if (checkpoints.some((item) => item.status !== "passed" || !item.evidence?.trim()))
      return { action: "continue", reason: "unfinished_milestones", reported, stalls }
    // W4: evidence that the session's own records contradict, or whose words were withdrawn since, does not pass it
    if (checkpoints.some((item) => item.check === "contradicted" || item.check === "withdrawn"))
      return { action: "continue", reason: "evidence_contradicted", reported, stalls }
    if ((state.checkpoint?.defects ?? []).some((d) => d.status === "open" || d.status === "fixed"))
      return { action: "continue", reason: "open_defects", reported, stalls }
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
 * The states in which a goal's progress can still be recorded. A goal that is paused, stopped by itself or waiting for
 * the user's confirmation is not being worked on by the harness, but the user goes on talking to the agent about it
 * ("check that again"), and what that turn finds belongs in the checkpoint: withholding the tool then made every such
 * turn end in a refused call (2026-11-20, "Tool is not available for this request: goal_checkpoint").
 */
const RECORDS = ["active", "paused", "stopped", "review", "ledger"]
export const recordable = (state) => Boolean(state && RECORDS.includes(state.status))

/** Why goal_checkpoint is not among a request's tools, for the refusal Core words when a model calls it anyway. */
export const withheldReason = "a subagent reports to the session that called it; that session keeps the ledger"

/**
 * What every main session is told about its ledger. The same words before there is one and after, so its first record
 * changes nothing in the prompt. That one is due, or behind, is said in the data frame (runtime), at the message it is about;
 * what to do then stands here, because in the frame a request for a tool is data (Core's runtime-context policy).
 */
const LEDGER_RULES = [
  "# Task ledger",
  "goal_checkpoint keeps outside the conversation what a task must not lose: milestones and what showed them, defects, what",
  "failed, what the user rejected, the next action. A question or a short task needs none. Begin one when the user comes back",
  "with what is still wrong, or when earlier messages have become a summary. The opencode-goal entry of the runtime context",
  "holds it and says under `unrecorded` what came after the last record:",
  "- `compressed`: earlier messages are only a summary now. Record in this step where the task stands, also when there is no",
  "  ledger yet: what is done and what showed it, what is left, each reported defect with its state, each rejected design.",
  "- `user_messages`: how many the user wrote since, this one included. When one says that something is wrong or still wrong,",
  "  rejects a design or changes what is wanted, record that in this step. Otherwise there is nothing to record.",
  "- `escalation`: do what it says.",
  "Send the record beside the step's other tool calls; the user need not hear of it. A defect is recorded open; a fix is",
  "`fixed` until re-measured, then `verified`; still wrong: the same id open again. Ending with one open, tell the user which.",
].join("\n")

/** What a goal adds above it: the finish line and how a turn ends, or that it rests. */
function goalRules(state) {
  if (!recordable(state) || state.status === "ledger") return null
  if (state.status !== "active") {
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
    "Keep a few observable milestones in the ledger. Call goal_checkpoint when one changes, not every turn, with only the",
    "milestones that changed: {id, status, evidence} updates a recorded one, the others stay. A milestone is passed when its",
    "actual result was compared with its acceptance condition, not when a file exists.",
    "When several approaches are plausible and independent, try them in parallel (subagent calls sent together, each in",
    "its own git worktree when they edit code), measure each the same way and record them as candidates: the ledger",
    "says which ones no other candidate beats on every measure. Repeating a failed command is not progress.",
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

/**
 * The rules a main session works under, one part of its system prompt. Stable for as long as the goal's words, check and
 * budget are (the prompt prefix stays cached); progress travels in the request-only data frame, see runtime().
 */
export const rules = (state) => [goalRules(state), LEDGER_RULES].filter(Boolean).join("\n\n")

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

/** An open or merely fixed defect is still to be dealt with; a verified one, or one that stays with its reason, is not. */
const unsettled = (d) => d.status === "open" || d.status === "fixed"

/** Evidence as the frame carries it: enough to say what showed it. All of it is in the record and in the call that recorded it. */
const brief = (item) => (item.evidence?.length > 400 ? { ...item, evidence: item.evidence.slice(0, 400) + "…" } : item)

/** The ledger as the model sees it: open defects in full, closed ones by id, the latest tries, every rejection. */
export function ledgerView(cp) {
  if (!cp) return undefined
  const defects = cp.defects ?? []
  const open = defects.filter(unsettled)
  const closed = defects.filter((d) => !unsettled(d))
  return {
    // relation ids and when an entry was made are the host's bookkeeping, not the model's
    ...(cp.milestones?.length ? { milestones: cp.milestones.map(({ relations: _r, ...m }) => brief(m)) } : {}),
    ...(open.length ? { defects_open: open.map(brief) } : {}),
    ...(closed.length ? { defects_closed: closed.map((d) => `${d.id} (${d.status})`) } : {}),
    ...(cp.tried?.length ? { tried: cp.tried.slice(-6).map(({ at: _at, ...t }) => t) } : {}),
    ...(cp.rejected?.length ? { rejected_by_user: cp.rejected.map(({ at: _at, ...r }) => r) } : {}),
    ...(cp.compared ? { compared: cp.compared } : {}),
    next: cp.next,
  }
}

/** A ledger in a few words: how many milestones passed, and what is still to be dealt with. */
export function tally(cp) {
  const count = (list, status) => (list ?? []).filter((item) => item.status === status).length
  const open = count(cp.defects, "open"), fixed = count(cp.defects, "fixed")
  return [
    cp.milestones?.length ? `${count(cp.milestones, "passed")} of ${cp.milestones.length} milestones passed` : "",
    open ? `${open} ${open === 1 ? "defect" : "defects"} open` : "",
    fixed ? `${fixed} fixed but not re-measured` : "",
  ].filter(Boolean).join(", ") || "noted"
}

/**
 * How far the diagnosis has to go, from the record alone (no model): a defect that came back after a fix, a milestone
 * whose verification failed again, checks that keep failing. Level 3: the problem is probably not a parameter — check
 * what you perceive and measure. Level 4-5: stop tuning; change the tool, the method or the representation, record what
 * failed, and have an independent check. Null while nothing repeats.
 */
export function escalation(state) {
  const cp = state?.checkpoint ?? {}
  const back = (cp.defects ?? []).filter((d) => d.status === "open" && (d.reopened ?? 0) >= 1)
  const failing = (cp.milestones ?? []).filter((m) => m.status === "failed" && (m.attempts ?? 0) >= 2)
  const checks = state?.checkFails ?? 0
  const worst = Math.max(0, ...back.map((d) => d.reopened ?? 0), ...failing.map((m) => (m.attempts ?? 0) - 1), checks >= 2 ? checks - 1 : 0)
  if (!worst) return null
  const which = [...back.map((d) => `defect ${d.id} came back ${d.reopened}×`), ...failing.map((m) => `milestone ${m.id} failed ${m.attempts}×`),
                 ...(checks >= 2 ? [`the check failed ${checks}× in a row`] : [])].join("; ")
  if (worst === 1)
    return { level: 3, why: which, do: "Not a parameter problem until shown otherwise. Before the next fix: measure the defect instead of eyeballing it (qa tools: scene_audit, image_measure, media_motion; read with compare), look from the views/times you have not looked at, and say whether the acceptance condition itself is right. Record the failed attempt in tried." }
  return { level: worst >= 3 ? 5 : 4, why: which, do: "Stop adjusting the same thing. Record in tried what failed and why, then change the approach: another tool or algorithm (an object API instead of the mouse, measured geometry instead of a look), another representation (remove or rebuild the part instead of adding to it), or another problem statement. If it hinges on taste, ask the user. Before reporting it fixed, have it checked independently (a subagent given only the goal, the acceptance condition and the artefact paths, not your reasoning)." }
}

/** What Core keeps with the session and lowers to the user's role without marking it as its own: a compaction's checkpoint, a move, a command the user ran. */
const HOSTS = /^(?:<conversation-checkpoint>|The working directory has been changed to |The following shell command was executed by the user:)/

/**
 * How many messages the user wrote after the last record, read from the request's own messages (LLM messages). A call that was
 * refused recorded nothing. Without a record: after the first message, which is the task itself.
 */
export function saidSince(messages) {
  let said = 0
  for (const m of [...messages].reverse()) {
    if (m.role === "tool" && m.content.some((part) => part.name === "goal_checkpoint" && part.result?.type !== "error")) return said
    // A message the user wrote has the id it is kept under; what Core writes for one request (the environment, a fold's summary) has none.
    if (m.role !== "user" || !m.id || m.metadata?.["opencode.synthetic"] === true) continue
    if (!HOSTS.test(m.content.find((part) => part.type === "text")?.text ?? "")) said++
  }
  return Math.max(0, said - 1)
}

/** Working minutes left, rounded up to a tenth of the budget: each new minute was a new frame, half of all frame text of a goal. */
const minutesLeft = (state, now) => {
  const tenth = state.maxMinutes / 10
  return Math.round(Math.ceil(Math.max(0, state.maxMinutes - elapsedMinutes(state, now)) / tenth) * tenth)
}

/**
 * What changes as the work goes on, for the request-only data frame: never part of the cached prompt or of history.
 *
 * Core states an entry where it changes and not again, so a ledger lies further back with every request, and one that was two
 * days behind read like a new one (2026-12-20). `unrecorded` changes with each message of the user's and each compression
 * after the last record: it brings the ledger to mind beside the message that may concern it, in one line. A session without
 * a ledger is told of a compression only. How often the user wrote is before the model's eyes there, and said as a count it
 * was puzzled over (2026-12-22, the local model: 15,800 characters of thought in one small task) and no ledger came of it.
 *
 * An entry that is not there means "as before": a goal that was finished or cleared is said to be, or it stays standing.
 */
export function runtime(state, now = Date.now(), said = 0) {
  // A cleared goal or ledger, or one another session took over, leaves nothing here.
  const mine = state && !["cleared", "moved"].includes(state.status) ? state : undefined
  const ledger = ledgerView(mine?.checkpoint)
  const unrecorded = { ...(ledger && said ? { user_messages: said } : {}), ...(state?.compressed ? { compressed: state.compressed } : {}) }
  const late = Object.keys(unrecorded).length ? { unrecorded } : {}
  const esc = recordable(state) ? escalation(state) : null
  const up = esc ? { escalation: esc } : {}
  if (state?.status === "active")
    return {
      turn: `${(state.turns ?? 0) + 1}/${state.maxTurns}`,
      minutes_left: minutesLeft(state, now),
      last_status: state.last ? `${state.last.status}${state.last.note ? ` — ${state.last.note}` : ""}` : "none yet",
      checkpoint: ledger ?? "none recorded: define milestones with goal_checkpoint",
      ...late,
      ...up,
      ...referenceLine(state),
      ...(state.checkChanged?.length ? { check_files_changed_since_set: state.checkChanged } : {}),
    }
  const material = recordable(mine) ? referenceLine(mine) : {}
  if (!ledger && !late.unrecorded && !material.references && !state?.frame) return null
  // A goal at rest is not being worked on, but the milestones' ids and states are there, so an update can name them.
  if (mine && mine.status !== "ledger") return { state: mine.status, ...(ledger ? { checkpoint: ledger } : {}), ...late, ...up, ...material }
  return { task_ledger: ledger ?? "none", ...late, ...up }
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
    decision.reason === "evidence_contradicted" ? "A passed milestone's evidence states a value this session's own records give to something else, or its words were withdrawn (check in goal_checkpoint). Re-measure it and record what the output actually shows." : "",
    decision.reason === "open_defects" ? "Defects are still open or fixed-but-not-re-measured. Re-measure each fixed one and mark it verified (with evidence), or keep working." : "",
    (() => { const e = escalation(state); return e ? `Escalation level ${e.level} (${e.why}): ${e.do}` : "" })(),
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
    no_budget: [`◎ Goal stopped · no budget recorded`, `[goal] Stopped: this goal has no turn or time budget recorded, so it is not continued. /goal edit with a budget sets one.`],
  }[outcome] ?? [`◎ Goal stopped`, `[goal] Stopped (${outcome}).`]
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
  if (state?.status === "ledger" && state.checkpoint) {
    const cp = state.checkpoint
    const open = (cp.defects ?? []).filter((d) => d.status === "open").length
    return { description: "◎ No goal set · task ledger kept", text: `[goal] No goal is set in this session. /goal <finish line> sets one (it takes over the task ledger: ${(cp.milestones ?? []).length} milestones, ${open} open defects).` }
  }
  if (!state || state.status === "ledger") return { description: "◎ No goal set", text: "[goal] No goal is set in this session. /goal <finish line> sets one." }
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
 * The user may accept a goal that awaits their confirmation, and one at rest (paused or stopped) whose every milestone
 * is recorded as passed. Accepting is the user's word, not a check: the goal is done as "accepted", never "verified".
 */
export function acceptable(state) {
  if (!state) return false
  if (state.status === "review") return true
  const milestones = state.checkpoint?.milestones ?? []
  return ["paused", "stopped"].includes(state.status) && milestones.length > 0 && milestones.every((item) => item.status === "passed")
}

/**
 * The goal as a sidebar draws it: plain values only, no sentence the model would read. `state` says what is going on in
 * one word; `actions` are what a person may do from here, in the order they are offered. Null without a goal worth
 * showing (never set, cleared, or moved to another session).
 *
 * A ledger is drawn too: three of eleven ended with defects open, and nobody told the user (45 days to 2026-12-22). It is
 * worth a place while something in it is left; with nothing left, until the user's next message (`said`: how many of their
 * messages came after its last record).
 */
export function sidebarView(state, now = Date.now(), said = 0) {
  if (!state || state.status === "cleared" || state.status === "moved") return null
  const waiting = state.status === "active" && Boolean(state.waiting && !state.waiting.wokeAt)
  // Evidence rides along for the dialog a click opens; the sidebar's own rows are the title and the mark.
  const evidence = (item) => (item.evidence ? { evidence: String(item.evidence).slice(0, 600) } : {})
  const milestones = (state.checkpoint?.milestones ?? []).map((item) => ({ id: item.id, title: item.title, status: item.status, ...evidence(item) }))
  const defects = (state.checkpoint?.defects ?? []).filter(unsettled).map((item) => ({ id: item.id, title: item.symptom, status: item.status, ...(item.reopened ? { reopened: item.reopened } : {}), ...evidence(item) }))
  const record = {
    milestones,
    passed: milestones.filter((item) => item.status === "passed").length,
    ...(defects.length ? { defects } : {}),
    ...(state.checkpoint?.next ? { next: state.checkpoint.next } : {}),
  }
  if (state.status === "ledger") {
    const left = defects.length > 0 || record.passed < milestones.length
    if (!left && (said || !milestones.length)) return null
    return { state: "ledger", condition: "", turns: 0, maxTurns: 0, minutes: 0, maxMinutes: 0, ...record, ...(said ? { since: said } : {}), actions: ["clear"], rev: state.rev ?? 0 }
  }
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
    ...record,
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

/**
 * Defects merge by id like milestones. status: open → fixed (a fix was made, not yet re-measured) → verified (re-measured
 * with evidence) | wontfix (with the reason as evidence). A fixed or verified defect set open again counts as came back
 * (reopened), which is what escalation reads.
 */
export function mergeDefects(before, sent) {
  if (sent === undefined) return before
  if (!Array.isArray(sent)) throw new Error("defects is a list of {id, symptom, status, evidence}.")
  const map = new Map(before.map((d) => [d.id, d]))
  for (const item of sent) {
    const id = typeof item?.id === "string" ? item.id.trim() : ""
    if (!id) throw new Error("Each defect needs an id.")
    const had = map.get(id)
    for (const k of ["symptom", "evidence", "where"]) if (item[k] !== undefined && typeof item[k] !== "string") throw new Error(`Defect ${JSON.stringify(id)}: ${k} is text.`)
    const symptom = item.symptom?.trim() ? String(item.symptom).slice(0, 500) : had?.symptom
    if (!symptom) throw new Error(`Defect ${JSON.stringify(id)} is new, so it needs its symptom (what is wrong, where, seen how).`)
    const status = item.status ?? had?.status ?? "open"
    if (!["open", "fixed", "verified", "wontfix"].includes(status)) throw new Error(`Defect ${JSON.stringify(id)}: status is open, fixed, verified or wontfix.`)
    const evidence = item.evidence?.trim() ? String(item.evidence).slice(0, 1500) : had && status === had.status ? had.evidence : undefined
    if ((status === "verified" || status === "wontfix") && !evidence) throw new Error(`Defect ${JSON.stringify(id)} is ${status}, so it needs evidence: the measurement or look that shows it (or why it stays).`)
    const reopened = (had?.reopened ?? 0) + (status === "open" && had && ["fixed", "verified"].includes(had.status) ? 1 : 0)
    const refs = Array.isArray(item.refs) ? item.refs.slice(0, 8).map((r) => String(r).slice(0, 300)) : had?.refs
    const where = item.where ? String(item.where).slice(0, 300) : had?.where
    const by = item.found_by ?? had?.found_by
    map.set(id, { id, symptom, status, ...(where ? { where } : {}), ...(by ? { found_by: by } : {}), ...(evidence ? { evidence } : {}), ...(reopened ? { reopened } : {}), ...(refs?.length ? { refs } : {}) })
  }
  const all = [...map.values()]
  if (all.length > 24) {
    // closed ones go first: an open defect is never dropped
    const closed = all.filter((d) => d.status === "verified" || d.status === "wontfix")
    const drop = new Set(closed.slice(0, all.length - 24).map((d) => d.id))
    return all.filter((d) => !drop.has(d.id))
  }
  return all
}

/** A ledger for a session without /goal: the same record and frame, no continuation, no budget. */
export function newLedger(sid, now = Date.now()) {
  return { schema: "opencode.goal/v1", sessionID: sid, status: "ledger", condition: "", started: now, turns: 0, history: [] }
}

/** Agent-reported progress, never an independent acceptance signal. */
export function checkpoint(state, input, now = Date.now()) {
  if (!recordable(state)) throw new Error(state?.status === "done" ? "This session's goal is finished: there is nothing left to record." : "No goal in this session. /goal <finish line> sets one.")
  if (typeof input.next !== "string" || !input.next.trim()) throw new Error("A concrete next action is required (text).")
  if (input.milestones !== undefined && !Array.isArray(input.milestones)) throw new Error("milestones is a list of {id, title, status, evidence}.")
  for (const item of input.milestones ?? []) {
    if (!item || typeof item !== "object") throw new Error("Each milestone is an object {id, title, status, evidence}.")
    for (const k of ["id", "title", "evidence", "status"]) if (item[k] !== undefined && typeof item[k] !== "string") throw new Error(`Milestone field ${k} is text.`)
  }
  for (const k of ["tried", "rejected", "defects"]) for (const item of Array.isArray(input[k]) ? input[k] : []) if (!item || typeof item !== "object") throw new Error(`Each ${k} entry is an object.`)
  for (const c of Array.isArray(input.candidates) ? input.candidates : []) if (!c || typeof c.id !== "string") throw new Error("Each candidate needs a text id and its measured metrics.")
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
    // One that is new and already settled comes with its evidence: that says what it was (2026-12-25, a finished piece of work recorded in one call).
    const title = item.title?.trim() ? item.title : had?.title ?? (["passed", "failed"].includes(item.status) && item.evidence?.trim() ? id : undefined)
    if (!title) throw new Error(`Milestone ${JSON.stringify(id)} is new, so it needs a title: its acceptance condition in a few words.${before.size ? ` Recorded ids: ${[...before.keys()].join(", ")}.` : ""}`)
    const status = item.status ?? had?.status ?? "pending"
    if (!["pending", "in_progress", "passed", "failed"].includes(status)) throw new Error(`Milestone ${JSON.stringify(id)}: status is pending, in_progress, passed or failed.`)
    const evidence = item.evidence?.trim() ? item.evidence : had && status === had.status ? had.evidence : undefined
    if (status === "passed" && !evidence?.trim()) throw new Error(`Milestone ${JSON.stringify(id)} is passed, so it needs evidence: what was compared with its acceptance condition.`)
    // a verification that failed counts; one that fails again after another try counts again
    // a failure counts when the milestone becomes failed, or is failed again with other evidence (a resend of the same
    // record is not a new failure: 2026-12-06 review)
    const newFailure = status === "failed" && (had?.status !== "failed" || (item.evidence?.trim() && item.evidence.trim() !== String(had.evidence ?? "").trim()))
    const attempts = (had?.attempts ?? 0) + (newFailure ? 1 : 0)
    const refs = Array.isArray(item.refs) ? item.refs.slice(0, 8).map((r) => String(r).slice(0, 300)) : had?.refs
    changed.set(id, { id, title, status, ...(evidence ? { evidence } : {}), ...(attempts ? { attempts } : {}), ...(refs?.length ? { refs } : {}) })
  }
  const remove = new Set(Array.isArray(input.remove) ? input.remove : [])
  for (const id of remove) if (!before.has(id)) throw new Error(`Cannot remove ${JSON.stringify(id)}: no milestone has that id. Recorded ids: ${[...before.keys()].join(", ") || "none"}.`)
  const milestones = [
    ...[...before.values()].filter((item) => !remove.has(item.id)).map((item) => changed.get(item.id) ?? item),
    ...[...changed.values()].filter((item) => !before.has(item.id)),
  ]
  for (const k of ["tried", "rejected"]) if (input[k] !== undefined && !Array.isArray(input[k])) throw new Error(`${k} is a list.`)
  const defects = mergeDefects(state.checkpoint?.defects ?? [], input.defects)
  const tried = [...(state.checkpoint?.tried ?? []), ...(input.tried ?? []).map((t) => ({ approach: String(t.approach ?? "").slice(0, 400), result: String(t.result ?? "").slice(0, 400), ...(t.defect ? { defect: String(t.defect) } : {}), at: now }))]
    .filter((t) => t.approach).slice(-12)
  const rejected = [...(state.checkpoint?.rejected ?? []), ...(input.rejected ?? []).map((r) => ({ design: String(r.design ?? "").slice(0, 400), ...(r.quote ? { quote: String(r.quote).slice(0, 300) } : {}), at: now }))]
    .filter((r) => r.design).slice(-16)
  if (!milestones.length && !defects.length && !tried.length && !rejected.length) throw new Error("Record at least one observable milestone ({id, title}) or a defect.")
  // A conversation goes on to other work: what was passed long ago makes room for what is new, the oldest first, never one this call names.
  for (let at = 0; milestones.length > 12 && at < milestones.length;)
    if (milestones[at].status === "passed" && !changed.has(milestones[at].id)) milestones.splice(at, 1)
    else at++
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
  const { compressed: _late, ...rest } = state
  return { ...rest, checkpoint: {
    milestones,
    ...(defects.length ? { defects } : {}), ...(tried.length ? { tried } : {}), ...(rejected.length ? { rejected } : {}),
    next: input.next, at: now, source: "agent-reported",
    ...(compared ? { compared } : state.checkpoint?.compared ? { compared: state.checkpoint.compared } : {}),
  } }
}
