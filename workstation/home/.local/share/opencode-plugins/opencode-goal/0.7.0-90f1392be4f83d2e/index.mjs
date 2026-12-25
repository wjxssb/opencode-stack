// opencode-goal: a goal attached to a session. `/goal <finish line>` in any primary session (build) makes it work turn
// after turn until the finish line is verified, the agent is blocked on the user, or a budget runs out. The session
// keeps its agent, tools, prompt and model: a goal is a state, not a mode.
//
// What the plugin does, and nothing else:
//   /goal <finish line> | /goal | /goal pause | /goal resume [ses_…] | /goal edit | /goal confirm | /goal clear
//   in every main session: the goal_checkpoint tool keeps a task ledger, with or without /goal (milestones, defects, tries,
//   rejections; escalation from the record); its rules, and a goal's, are in the system prompt (stable text), the ledger
//   itself and what came after its last record in the request's data frame; a subagent sees its caller's task read-only
//   after every finished turn of such a session: read the turn's GOAL_STATUS line, run the goal's check command when
//   the agent reports met, then continue (a synthetic message that resumes the session), wait for background work,
//   finish, pause or stop
// State: one JSON file per session under ~/.local/state/opencode-goal/sessions (mode 0600). No model of its own, no
// network; the check command is the user's own words and runs in the directory the goal was set in.
import { groundMilestone, recheckMilestones } from "./evidence.mjs"
import { dropSession, loggedSessions, purgeLog, purgeState } from "./purge.mjs"
import { spawn } from "node:child_process"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { createHash, randomUUID } from "node:crypto"
import { DEFAULTS, acceptable, attachments, checkpoint, ledgerView, escalation, newLedger, referenceText, saidSince, tally, elapsedMinutes, closing, command, continuation, decide, parseGoal, recordable, referencesOf, rules, runtime, status, withheldReason, workTurn, sidebarView } from "./goal.mjs"

const STATE = process.env.OPENCODE_GOAL_STATE || path.join(os.homedir(), ".local/state/opencode-goal")
const SESSIONS = path.join(STATE, "sessions")
const LOCKS = path.join(STATE, "locks")
const LOG = path.join(STATE, "goal.log")
const unwrap = (v) => v?.data ?? v
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function log(event, fields = {}) {
  if (fields.sessionID && gone.has(fields.sessionID)) return
  try {
    fs.mkdirSync(STATE, { recursive: true, mode: 0o700 })
    const line = JSON.stringify({ at: new Date().toISOString(), event, ...fields }) + "\n"
    const size = fs.existsSync(LOG) ? fs.statSync(LOG).size : 0
    if (size > 4 * 1024 * 1024) fs.renameSync(LOG, LOG + ".1")   // bounded: two files of 4 MiB at most
    fs.appendFileSync(LOG, line, { mode: 0o600 })
  } catch {}
}

const file = (sid) => path.join(SESSIONS, `${String(sid).replace(/[^A-Za-z0-9_-]/g, "_")}.json`)

export function readState(sid) {
  try {
    return JSON.parse(fs.readFileSync(file(sid), "utf8"))
  } catch {
    return null
  }
}

export function writeState(sid, state) {
  return writeStateFile(sid, state)
}

/** Sessions the user deleted: a turn end or a command still being handled writes nothing of them again. */
const gone = new Set()

/** The user's messages since a session's last record, as its latest request had them: the sidebar asks without a request of its own. */
const saidIn = new Map()

function writeStateFile(sid, state) {
  if (gone.has(sid)) return state
  fs.mkdirSync(SESSIONS, { recursive: true, mode: 0o700 })
  const tmp = `${file(sid)}.${process.pid}.tmp`
  fs.writeFileSync(tmp, JSON.stringify(state, null, 1) + "\n", { mode: 0o600 })
  fs.renameSync(tmp, file(sid))
  return state
}

/** When a process started, in clock ticks since boot: with its pid it names one process, even after the pid is reused. */
function procStart(pid) {
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8")
    return stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19]
  } catch {
    return undefined
  }
}
const SELF = { pid: process.pid, started: procStart(process.pid) }
const lockDir = (key) => path.join(LOCKS, String(key).replace(/[^A-Za-z0-9_.-]/g, "_"))

/**
 * One plugin instance runs per OpenCode location; one of them handles a given turn end (the one that makes its lock).
 * The lock names its owner process. A lock whose owner is gone was abandoned mid-way (the server exited during a
 * long check, before the state said the turn end was handled): the next claimant takes it over, so a restart can
 * finish what the old process started. Nothing is duplicated: the abandoned run never wrote its result.
 */
function claim(key) {
  const dir = lockDir(key)
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      fs.mkdirSync(LOCKS, { recursive: true, mode: 0o700 })
      fs.mkdirSync(dir)
      fs.writeFileSync(path.join(dir, "owner"), JSON.stringify(SELF), { mode: 0o600 })
      return true
    } catch {
      let owner = null
      try {
        owner = JSON.parse(fs.readFileSync(path.join(dir, "owner"), "utf8"))
      } catch {}
      let age = 0
      try {
        age = Date.now() - fs.statSync(dir).mtimeMs
      } catch {}
      // No owner yet: another instance is between making the lock and signing it. An unsigned lock that stays is abandoned.
      const gone = owner ? procStart(owner.pid) === undefined || String(procStart(owner.pid)) !== String(owner.started) : age > 5000
      if (attempt === 0 && gone) {
        fs.rmSync(dir, { recursive: true, force: true })
        continue
      }
      return false
    }
  }
  return false
}

function release(key) {
  try {
    fs.rmSync(lockDir(key), { recursive: true, force: true })
  } catch {}
}

function sweepLocks(now = Date.now()) {
  try {
    for (const name of fs.readdirSync(LOCKS)) {
      const p = path.join(LOCKS, name)
      if (now - fs.statSync(p).mtimeMs > 6 * 3600_000) fs.rmSync(p, { recursive: true, force: true })
    }
  } catch {}
}

/** The goal's check, run by the plugin (never by the model): exit code and the end of its output. */
export function runCheck(cmd, cwd, timeoutSec = DEFAULTS.checkTimeoutSec) {
  return new Promise((resolve) => {
    let out = ""
    let timedOut = false
    // OPENCODE_GOAL_CHECK=1 tells a check script that the harness runs it (not the agent trying it out).
    const child = spawn("bash", ["-lc", cmd], { cwd, stdio: ["ignore", "pipe", "pipe"], detached: true,
                                               env: { ...process.env, OPENCODE_GOAL_CHECK: "1" } })
    const keep = (chunk) => {
      out = (out + chunk.toString()).slice(-4000)
    }
    child.stdout.on("data", keep)
    child.stderr.on("data", keep)
    const timer = setTimeout(() => {
      timedOut = true
      try {
        process.kill(-child.pid, "SIGTERM")
      } catch {}
      setTimeout(() => {
        try {
          process.kill(-child.pid, "SIGKILL")
        } catch {}
      }, 5000).unref?.()
    }, timeoutSec * 1000)
    child.on("error", (error) => {
      clearTimeout(timer)
      resolve({ code: 127, timedOut, tail: String(error.message).slice(-4000) })
    })
    child.on("close", (code) => {
      clearTimeout(timer)
      resolve({ code: timedOut ? 124 : code ?? 1, timedOut, tail: out.trim().split("\n").slice(-40).join("\n") })
    })
  })
}

// `explicit`: the user asked for this turn (a /goal command). The automatic ones stand down for a session whose last
// turn was interrupted or failed (Core does not wake it for them); what the user asks for must wake it.
async function note(ctx, sid, message, resume = message.resume ?? false, kind = resume ? "continue" : "note", nonce, explicit = false) {
  await ctx.session.synthetic({
    sessionID: sid,
    text: message.text,
    description: message.description,
    metadata: { "opencode.goal": { kind, ...(nonce ? { nonce } : {}) } },
    delivery: "queue",
    resume,
    ...(resume && !explicit ? { resumePolicy: "unless-interrupted" } : {}),
  })
}

/**
 * A message the goal owes its session after a turn end (the continuation, or how the goal ended). It is written
 * into the state before it is sent: if the send fails, or the process exits in between, the turn end is already
 * marked handled and nothing would ever continue the goal. flush() makes up for it.
 */
async function post(ctx, sid, message, resume = message.resume ?? false) {
  const nonce = randomUUID()
  const state = readState(sid)
  if (state) writeState(sid, { ...state, pending: { nonce, text: message.text, description: message.description, resume } })
  await note(ctx, sid, message, resume, undefined, nonce)
  settle(sid, nonce)
}

function settle(sid, nonce) {
  const now = readState(sid)
  if (now?.pending?.nonce !== nonce) return
  delete now.pending
  writeState(sid, now)
}

/** Send a message the goal still owes, unless the transcript shows it arrived. Call only while the session is idle. */
export async function flush(ctx, sid, deps = {}) {
  const pending = readState(sid)?.pending
  if (!pending) return false
  const messages = deps.messages ?? (async () => unwrap(await ctx.session.context({ sessionID: sid })))
  const list = await messages()
  // A command that ran while the transcript loaded voided the message, or replaced it.
  if (readState(sid)?.pending?.nonce !== pending.nonce) return false
  const arrived = (Array.isArray(list) ? list : []).some((m) => (m?.metadata ?? m?.data?.metadata)?.["opencode.goal"]?.nonce === pending.nonce)
  // A goal the user cleared, or that moved to another session, owes this one nothing any more.
  const voided = ["cleared", "moved"].includes(readState(sid)?.status)
  if (!arrived && !voided) await note(ctx, sid, pending, pending.resume, undefined, pending.nonce)
  settle(sid, pending.nonce)
  log("pending_sent", { sessionID: sid, arrived })
  return true
}

const created = (m) => Number(m?.time?.created?.epochMillis ?? m?.time?.created)

/**
 * goal_checkpoint's arguments. Milestones are merged by id (goal.checkpoint): only `id` is required of each, because a
 * recorded milestone keeps whatever the call leaves out. What a new one needs (a title) is said by the tool, by id.
 */
export const checkpointInput = { type: "object", properties: {
          milestones: { type: "array", maxItems: 12, description: "The milestones that are new or changed, merged by id into the recorded list. Others stay as they are.", items: { type: "object", properties: {
            id: { type: "string", minLength: 1, maxLength: 80 },
            title: { type: "string", minLength: 1, maxLength: 500, description: "The acceptance condition in a few words. Needed for a new id; left out, a recorded milestone keeps its title." },
            status: { type: "string", enum: ["pending", "in_progress", "passed", "failed"], description: "Left out: pending for a new milestone, unchanged for one already recorded. failed: its verification failed (counted)." },
            evidence: { type: "string", maxLength: 2000, description: "Needed when status is passed: what was compared with the acceptance condition." },
            refs: { type: "array", maxItems: 8, items: { type: "string" }, description: "Where the evidence is: file paths, media: handles, check output, Trace receipts." },
          }, required: ["id"], additionalProperties: false } },
          defects: { type: "array", maxItems: 12, description: "Defects that are new or changed, merged by id. Record every defect the user, a check or a measurement reports.", items: { type: "object", properties: {
            id: { type: "string", minLength: 1, maxLength: 80 },
            symptom: { type: "string", maxLength: 500, description: "What is wrong, where, seen how. Needed for a new id." },
            status: { type: "string", enum: ["open", "fixed", "verified", "wontfix"], description: "open → fixed (changed, not re-measured) → verified (re-measured, with evidence). Set open again when it is still wrong: that counts as came back." },
            where: { type: "string", maxLength: 300, description: "File:line, object, region, timestamp." },
            found_by: { type: "string", enum: ["user", "check", "measurement", "look", "subagent"] },
            evidence: { type: "string", maxLength: 1500 }, refs: { type: "array", maxItems: 8, items: { type: "string" } },
          }, required: ["id"], additionalProperties: false } },
          tried: { type: "array", maxItems: 6, description: "Approaches that did not work, so they are not repeated after compaction.", items: { type: "object", properties: {
            approach: { type: "string", maxLength: 400 }, result: { type: "string", maxLength: 400 }, defect: { type: "string", maxLength: 80 } }, required: ["approach", "result"], additionalProperties: false } },
          rejected: { type: "array", maxItems: 6, description: "Designs or choices the user rejected (their words in quote): never bring them back.", items: { type: "object", properties: {
            design: { type: "string", maxLength: 400 }, quote: { type: "string", maxLength: 300 } }, required: ["design"], additionalProperties: false } },
          remove: { type: "array", maxItems: 12, items: { type: "string" }, description: "IDs of recorded milestones to drop from the plan." },
          next: { type: "string", minLength: 1, maxLength: 1000 },
          candidates: { type: "array", minItems: 2, maxItems: 12, description: "Alternatives measured the same way, e.g. parallel attempts.", items: { type: "object", properties: {
            id: { type: "string", minLength: 1, maxLength: 80 }, summary: { type: "string", maxLength: 300 },
            metrics: { type: "object", additionalProperties: { type: "number" } },
          }, required: ["id", "metrics"], additionalProperties: false } },
          objectives: { type: "object", description: "For each metric name: \"min\" or \"max\".", additionalProperties: { type: "string", enum: ["min", "max"] } },
        }, required: ["next"], additionalProperties: false }

export function newState(sid, goal, now = Date.now(), directory) {
  return { schema: "opencode.goal/v1", sessionID: sid, ...goal, stallTurns: DEFAULTS.stallTurns, started: now, turns: 0,
           stalls: 0, pausedMs: 0, status: "active", history: [],
           ...(directory ? { directory, checkFiles: checkFiles(goal.checks ?? [], directory) } : {}) }
}

const sha = (file) => createHash("sha256").update(fs.readFileSync(file)).digest("hex")

/**
 * The files a check command names (a script, a test file), with their content hashes when the goal is set. The agent's
 * shell can edit them like any file; a check that changed during the work is said to have, and the user confirms.
 */
export function checkFiles(checks, directory) {
  const found = {}
  for (const cmd of checks) {
    for (const word of String(cmd).split(/[\s;|&()<>"'`=]+/).filter(Boolean)) {
      if (Object.keys(found).length >= 20) break
      const file = path.resolve(directory, word.replace(/^~(?=\/)/, os.homedir()))
      try {
        const info = fs.statSync(file)
        if (info.isFile() && info.size <= 1024 * 1024 && !file.startsWith("/usr/") && !file.startsWith("/bin/")) found[file] = sha(file)
      } catch {}
    }
  }
  return found
}

function changedCheckFiles(state) {
  return Object.entries(state.checkFiles ?? {}).filter(([file, was]) => {
    try {
      return sha(file) !== was
    } catch {
      return true
    }
  }).map(([file]) => file)
}

function remember(state, entry) {
  state.history = [...(state.history ?? []), { at: Date.now(), ...entry }].slice(-30)
  return state
}

/**
 * After a finished turn of a session with an active goal. `outcome` is how the turn ended. Idempotent per turn end:
 * the session's own idle time names the turn end, so the event stream, a catch-up after a missed event and another
 * location's plugin instance cannot handle the same one twice.
 */
export async function afterTurn(ctx, sid, outcome, deps = {}) {
  let state = readState(sid)
  // A goal that ended still owes its closing message if that was never sent.
  if (state && state.status !== "active" && state.pending) return (await flush(ctx, sid, deps)) ? { action: "none", reason: "resent" } : null
  if (!state || state.status !== "active") return null
  const get = deps.get ?? (async () => unwrap(await ctx.session.get({ sessionID: sid })))
  const session = await get().catch(() => null)
  const idle = session?.time?.idle === undefined ? undefined : String(session.time.idle?.epochMillis ?? session.time.idle)
  const key = `${sid}.${idle}`
  if (idle !== undefined) {
    // Handled, but its message may not have got out: that is the one thing left to do for this turn end.
    if (state.handled === idle) return (await flush(ctx, sid, deps)) ? { action: "none", reason: "resent" } : null
    if (!claim(key)) return null
    state = readState(sid)
    if (!state || state.status !== "active" || state.handled === idle) return null
    state.handled = idle
  }
  try {
    const result = await handleTurn(ctx, sid, state, session, outcome, deps)
    if (result?.reason !== "goal_changed") return result
    // A command changed the goal while this run waited (for the transcript, or for a check): pause, clear, edit,
    // take-over. Nothing of this run was written.
    // The turn end is given back; a goal that is still active (an edit) handles it again, with the goal as it is now.
    if (idle !== undefined) release(key)
    return readState(sid)?.status === "active" && !deps.again ? afterTurn(ctx, sid, outcome, { ...deps, again: true }) : result
  } catch (error) {
    // The turn end stays claimable unless the state already says it was handled.
    if (idle !== undefined && readState(sid)?.handled !== idle) release(key)
    throw error
  }
}

async function handleTurn(ctx, sid, state, session, outcome, deps) {
  const messages = deps.messages ?? (async () => unwrap(await ctx.session.context({ sessionID: sid })))
  const check = deps.check ?? runCheck
  // What a command did to the goal since this run read it: a newer revision, or a goal that is no longer active.
  const changed = () => {
    const now = readState(sid)
    return !now || now.status !== "active" || (now.rev ?? 0) !== (state.rev ?? 0)
  }
  outcome = outcome ?? session?.outcome ?? "succeeded"
  // The wait is over when the agent worked again (Core's notice woke the session, or the user did) or the turn did not
  // succeed: waiting time is not working time. A /goal answer is neither: the background work is still running.
  // The wait ends when work began again, not when that work finished: the execution's start as the event loop saw
  // it, else the first message after the wait began, else now.
  const endWait = (list = []) => {
    if (!state.waiting) return
    const since = state.waiting.since
    const first = list.map(created).filter((at) => Number.isFinite(at) && at > since).sort((a, b) => a - b)[0]
    state.pausedMs = (state.pausedMs ?? 0) + Math.max(0, (state.waiting.wokeAt ?? first ?? Date.now()) - since)
    delete state.waiting
  }
  if (outcome !== "succeeded") {
    endWait()
    state.status = "paused"
    state.pausedAt = Date.now()
    writeState(sid, remember(state, { event: outcome }))
    await post(ctx, sid, closing(state, outcome === "interrupted" ? "interrupted" : "failed"))
    return { action: "pause", reason: outcome }
  }
  const transcript = await messages().catch(() => [])
  // Reading the transcript takes time too: a command that ran meanwhile (clear, pause, edit, take-over) owns the goal now.
  if (changed()) return { action: "none", reason: "goal_changed" }
  const turn = workTurn(transcript)
  // The short turn that answered /goal is not work toward the goal: it costs no budget and continues nothing. But an
  // answer queued while the agent was working ends in the same idle as that work: the work turn before it is then
  // still undecided (its start is not the one handled last) and is decided now, so the loop does not stop on a
  // status question.
  if (turn.answered && (turn.boundary === undefined || turn.boundary === state.boundary)) {
    if (state.waiting) delete state.waiting.wokeAt                  // the answer was not the work the goal waits for
    writeState(sid, state)
    return { action: "none", reason: "answer" }
  }
  endWait(Array.isArray(transcript) ? transcript : [])
  if (turn.boundary !== undefined) state.boundary = turn.boundary
  state.turns += 1
  const decision = decide(state, turn)
  state.stalls = decision.stalls
  state.last = decision.reported ? { ...decision.reported, at: Date.now() } : { status: "none", note: "", at: Date.now() }
  let checkResult = null
  if (decision.action === "verify") {
    const cwd = state.directory || session?.location?.directory || session?.directory || ctx.location?.directory || os.homedir()
    const checks = state.checks?.length ? state.checks : [state.check]
    const results = []
    for (const command of checks) {
      const remaining = Math.floor((state.maxMinutes - elapsedMinutes(state)) * 60)
      if (remaining <= 0) { results.push({ code: 124, timedOut: true, tail: "Goal time budget exhausted" }); break }
      const result = await check(command, cwd, Math.min(DEFAULTS.checkTimeoutSec, remaining))
      // A check can run for minutes; the user may have paused, cleared, edited or moved the goal meanwhile.
      if (changed()) return { action: "none", reason: "goal_changed" }
      results.push(result)
      if (result.code !== 0) break
    }
    checkResult = results.find((result) => result.code !== 0) ?? results.at(-1)
    state.checkResults = results
    state.checkFails = checkResult.code === 0 ? 0 : (state.checkFails ?? 0) + 1
    remember(state, { event: "check", code: checkResult.code, timedOut: checkResult.timedOut })
    if (checkResult.code === 0) {
      const changed = changedCheckFiles(state)
      if (changed.length) {
        state.status = "review"
        state.pausedAt = Date.now()
        state.verified = false
        state.checkChanged = changed
        writeState(sid, remember(state, { event: "review", reason: "check_changed", files: changed.length }))
        await post(ctx, sid, closing(state, "changed"))
        return { action: "review", reason: "check_changed" }
      }
      state.status = "done"
      state.verified = true
      writeState(sid, remember(state, { event: "done", verified: true }))
      await post(ctx, sid, closing(state, "verified"))
      return { action: "done", verified: true }
    }
    decision.action = state.turns >= state.maxTurns || elapsedMinutes(state) >= state.maxMinutes ? "stop" : "continue"
    decision.reason = elapsedMinutes(state) >= state.maxMinutes ? "time" : "turns"
  }
  if (decision.action === "review") {
    state.status = "review"
    state.pausedAt = Date.now()
    state.verified = false
    writeState(sid, remember(state, { event: "review", verified: false }))
    await post(ctx, sid, closing(state, "claimed"))
    return decision
  }
  if (decision.action === "wait") {
    // Nothing is sent: the background work's own end notice resumes the session, and that turn's end comes back here.
    state.waiting = { since: Date.now(), on: decision.on }
    writeState(sid, remember(state, { event: "waiting", on: decision.on }))
    return decision
  }
  if (decision.action === "pause") {
    state.status = "paused"
    state.pausedAt = Date.now()
    writeState(sid, remember(state, { event: "blocked", note: decision.reported?.note }))
    await post(ctx, sid, closing(state, "blocked"))
    return decision
  }
  if (decision.action === "stop") {
    state.status = "stopped"
    state.pausedAt = Date.now()
    writeState(sid, remember(state, { event: "stopped", reason: decision.reason }))
    await post(ctx, sid, closing(state, decision.reason))
    return decision
  }
  // Missing evidence is also bounded: reporting met cannot bypass turn limits.
  if (state.turns >= state.maxTurns) {
    state.status = "stopped"
    state.pausedAt = Date.now()
    writeState(sid, remember(state, { event: "stopped", reason: "turns" }))
    await post(ctx, sid, closing(state, "turns"))
    return { action: "stop", reason: "turns" }
  }
  const message = continuation(state, decision, checkResult && checkResult.code !== 0 ? checkResult : null)
  writeState(sid, remember(state, { event: "continue", turn: state.turns, status: state.last.status }))
  await post(ctx, sid, message, true)
  return decision
}

/**
 * What the sidebar asks and does (Core's Goal section, tui/src/feature-plugins/sidebar/goal.tsx). `view` reads the state
 * file: no model call, no message. `act` is the command of the same name without the one-line answer turn; resume keeps
 * its message, because that message is what starts the work again.
 */
export const GOAL_RPC = {
  id: "opencode-goal",
  // None published, but the host reads the map when it registers the definition.
  events: {},
  methods: {
    view: {
      input: { type: "object", required: ["sessionID"], additionalProperties: false, properties: { sessionID: { type: "string", minLength: 1, maxLength: 200 } } },
      output: { type: "object", required: ["goal"], properties: { goal: { type: ["object", "null"] } } },
    },
    act: {
      input: { type: "object", required: ["sessionID", "op"], additionalProperties: false, properties: {
        sessionID: { type: "string", minLength: 1, maxLength: 200 }, op: { enum: ["pause", "resume", "clear", "confirm"] } } },
      output: { type: "object", required: ["goal"], properties: { goal: { type: ["object", "null"] }, refused: { type: "string" } } },
    },
  },
}

export function rpcHandlers(ctx) {
  return {
    // async: the host's adapter awaits what a handler returns.
    view: async ({ sessionID }) => ({ goal: sidebarView(readState(sessionID), Date.now(), saidIn.get(sessionID)) }),
    act: async ({ sessionID, op }) => {
      const before = sidebarView(readState(sessionID))
      // Only what the view offered: a click on a button that is no longer there (the state moved on) changes nothing.
      if (!before?.actions.includes(op)) return { goal: before, refused: "not_offered" }
      await onCommand(ctx, { sessionID, prompt: { text: op }, quiet: op !== "resume" })
      return { goal: sidebarView(readState(sessionID)) }
    },
  }
}

export async function onCommandForTest(ctx, input) {
  return onCommand(ctx, input)
}

/** The goal of another session, by its id: only an exact id or a unique prefix of one names it. */
function otherState(id) {
  const exact = readState(id)
  if (exact) return exact
  try {
    const names = fs.readdirSync(SESSIONS).filter((name) => name.endsWith(".json") && name.startsWith(id))
    return names.length === 1 ? readState(names[0].slice(0, -5)) : null
  } catch {
    return null
  }
}

async function onCommand(ctx, input) {
  const sid = input.sessionID
  const args = input.prompt?.text ?? ""
  const op = command(args)
  const state = readState(sid)
  // Every change a command makes is a new revision of the goal: a turn end being handled at that moment (its check
  // may be running) sees it and stands down instead of writing its older copy back.
  // A message the goal still owed from before (a continuation that could not be sent) is void: the command decides
  // what happens next, and a cleared or paused goal must not be continued by an old message at the next catch-up.
  const writeState = (id, next) => writeStateFile(id, { ...next, pending: undefined, rev: (readState(id)?.rev ?? next.rev ?? 0) + 1 })
  // A note that does not resume waits unseen in the inbox: each answer to a command is one short turn the user sees.
  // It is tagged as an answer, so it spends no goal budget and continues nothing (the goal's own loop goes on by itself).
  // From the sidebar (input.quiet) the person has just clicked and sees the result there: no turn is spent on saying it.
  const tell = (message) => input.quiet ? undefined : note(ctx, sid, {
    ...message,
    text: `${message.text}\nTell the user this in one line; do not start any work and do not write a GOAL_STATUS line.`,
  }, true, "answer", undefined, true)
  if (op.op === "status") return tell(status(state))
  if (op.op === "clear") {
    if (state) writeState(sid, remember({ ...state, status: "cleared", waiting: undefined, compressed: undefined }, { event: "cleared" }))
    return tell(closing(state ?? newState(sid, parseGoal("")), "cleared"))
  }
  if (op.op === "pause") {
    if (!state || state.status !== "active") return tell(status(state))
    writeState(sid, remember({ ...state, status: "paused", pausedAt: state.waiting?.since ?? Date.now(), waiting: undefined }, { event: "paused" }))
    return tell({ description: "◎ Goal paused", text: "[goal] Paused by the user. /goal resume continues it." })
  }
  if (op.op === "confirm") {
    if (!acceptable(state)) return tell(status(state))
    writeState(sid, remember({ ...state, status: "done", acceptedBy: "user", verified: false, waiting: undefined }, { event: "user_accepted" }))
    return tell({ description: "◎ Goal accepted", text: "[goal] Accepted by the user. Completion is user-confirmed, not an independent command check." })
  }
  if (op.op === "edit") {
    if (!state || state.status === "ledger") return tell(status(state))
    const goal = parseGoal(op.goal, { ...DEFAULTS, maxTurns: state.maxTurns, maxMinutes: state.maxMinutes })
    const directory = state.directory
    // Files attached to the edit replace the goal's references; an edit without attachments keeps them.
    const edited = referencesOf(attachments(input.prompt).files)
    writeState(sid, remember({ ...state, ...goal, ...(edited.length ? { references: edited } : {}), checkpoint: undefined, checkResults: undefined, checkChanged: undefined, checkFails: undefined, verified: false,
      ...(directory ? { checkFiles: checkFiles(goal.checks ?? [], directory) } : {}) }, { event: "edited" }))
    // An active goal goes on with the revised objective: the edit is its next turn's start. An answer here would
    // end a turn that continues nothing (and a continuation the goal still owed for the old objective is void).
    const attachedEdit = attachments(input.prompt)
    // Files attached to the edit reach the model with the edit itself (a note cannot carry them): it continues the goal.
    if (state.status === "active" && (attachedEdit.files || attachedEdit.agents || attachedEdit.skills))
      return ctx.session.prompt({
        sessionID: sid,
        text: `[goal] Objective/checks updated by the user; used turns and time are retained.${edited.length ? ` Attached with the edit: ${edited.map(referenceText).join(", ")}.` : ""} Continue toward the goal as it is now: ${goal.condition.slice(0, 600)}`,
        ...attachedEdit,
        metadata: { ...(input.metadata ?? {}), "opencode.goal": { kind: "edit" } },
        delivery: input.delivery,
      })
    if (state.status === "active")
      return note(ctx, sid, { description: "◎ Goal updated", text: `[goal] Objective/checks updated by the user; used turns and time are retained. Continue toward the goal as it is now: ${goal.condition.slice(0, 600)}` }, true, "continue", undefined, true)
    return tell({ description: "◎ Goal updated", text: `[goal] Objective/checks updated. Used turns and time are retained; status is unchanged. /goal resume continues a paused goal.${edited.some((ref) => ref.pasted) ? " Pasted attachments of this edit are kept by name only: attach them again when the goal is worked on, or save them as files." : ""}` })
  }
  if (op.op === "resume") {
    // Another session's goal: this session takes it over, with its milestones, evidence and used budget. The source
    // is marked moved, so two sessions never work one goal.
    const taking = Boolean(op.from && op.from !== sid)
    // Both states are read and written without a wait between: a source that finished a turn, spent its budget, recorded
    // a checkpoint or was taken by another session meanwhile is seen as it is, not as it was.
    const mine = readState(sid)
    const source = taking ? otherState(op.from) : null
    if (taking) {
      if (!source || ["done", "cleared", "moved", "ledger"].includes(source.status))
        return tell({ description: "◎ No goal to take over", text: `[goal] Session ${op.from} has no unfinished goal${source?.status === "moved" ? ` any more (session ${source.movedTo} took it over)` : ""}.` })
      if (mine?.status === "active")
        return tell({ description: "◎ This session already has a goal", text: "[goal] This session has an active goal. /goal clear it first, then take the other one over." })
    }
    const from = source ?? mine
    if (!from || !(source ? true : ["paused", "stopped", "review"].includes(from.status))) return tell(status(mine))
    if (!Number.isFinite(from.maxTurns) || !Number.isFinite(from.maxMinutes) || from.turns >= from.maxTurns || elapsedMinutes(from) >= from.maxMinutes)
      return tell({ description: "◎ Goal budget exhausted", text: "[goal] Budget exhausted. /goal edit <objective and larger explicit budget> can extend it; resume does not reset usage." })
    const now = Date.now()
    const stoppedAt = from.pausedAt ?? from.waiting?.since ?? (source ? now : undefined)
    const resumed = { ...from, sessionID: sid, status: "active", stalls: 0, handled: undefined, waiting: undefined,
      pausedMs: (from.pausedMs ?? 0) + (stoppedAt ? now - stoppedAt : 0), pausedAt: undefined,
      ...(source ? { movedFrom: source.sessionID } : {}) }
    if (source) writeState(source.sessionID, remember({ ...source, status: "moved", movedTo: sid, waiting: undefined }, { event: "moved", to: sid }))
    writeState(sid, remember(resumed, { event: source ? "taken_over" : "resumed", ...(source ? { from: source.sessionID } : {}) }))
    const where = source && resumed.directory ? ` It was set in ${resumed.directory}; its check runs there.` : ""
    return note(ctx, sid, { description: source ? "◎ Goal taken over" : "◎ Goal resumed",
      text: `[goal] ${source ? `Taken over from session ${source.sessionID}.${where}` : "Resumed."} Continue toward the goal: ${resumed.condition}` }, true, "continue", undefined, true)
  }
  const goal = op.goal
  const session = unwrap(await ctx.session.get({ sessionID: sid }).catch(() => null))
  if (session?.parentID)
    return tell({ description: "◎ No goal in a subagent", text: "[goal] A goal belongs to the session the user works in, not to a subagent." })
  const directory = session?.location?.directory || session?.directory || (ctx.location?.directory ? String(ctx.location.directory) : undefined)
  // What the user attached to /goal (a reference picture, a spec, a data file) goes with the goal's first message, and
  // the goal keeps where it is: the request frame names it on every turn, after compaction and after a take-over, so
  // the agent can look at it again. Only the reference travels each turn, never the bytes.
  const attached = attachments(input.prompt)
  const references = referencesOf(attached.files)
  // A ledger kept before the goal was set (milestones, defects, tries, rejections) becomes the goal's checkpoint.
  const ledger = readState(sid)
  const carried = ledger?.status === "ledger" && ledger.checkpoint ? { checkpoint: ledger.checkpoint } : {}
  writeState(sid, remember({ ...newState(sid, goal, Date.now(), directory), ...carried, ...(references.length ? { references } : {}) }, { event: "set" }))
  log("goal_set", { sessionID: sid, check: Boolean(goal.check), maxTurns: goal.maxTurns, maxMinutes: goal.maxMinutes, references: references.length })
  await ctx.session.prompt({
    sessionID: sid,
    text: [`Goal: ${goal.condition}`, goal.check ? `Check: ${goal.check}` : "", `Budget: ${goal.maxTurns} turns, ${goal.maxMinutes} minutes.`,
           references.length ? `Attached with the goal: ${references.map((ref) => ref.path ?? ref.name).join(", ")}` : "",
           "Start now; end every turn with a GOAL_STATUS line."].filter(Boolean).join("\n"),
    ...attached,
    metadata: { ...(input.metadata ?? {}), "opencode.goal": { kind: "set" } },
    delivery: input.delivery,
  })
}

/** Take what the user had erased from these sessions (default: from any) out of the goal's own files (purge.mjs). */
export async function purgeErased(ctx, sids) {
  if (typeof ctx.withdrawal?.purged !== "function") return
  for (const sid of sids ?? (await ctx.withdrawal.purged())) {
    try {
      const changed = await purgeState(ctx.withdrawal, sid, { read: readState, write: writeStateFile })
      await purgeLog(ctx.withdrawal, sid, [LOG, LOG + ".1"])
      if (changed) log("erased_words_taken_out", { sessionID: sid })
    } catch (error) {
      log("purge_failed", { sessionID: sid, error: String(error?.message ?? error).slice(0, 200) })
    }
  }
}

/**
 * Take out the sessions the user deleted: `sid` now, and those Core says this plugin has not taken out yet (deleted while it
 * was off); then Core is told, so the user is not told that something of them is left here.
 */
export async function takeDeleted(ctx, sid, every = false) {
  const drop = (id) => {
    gone.add(id)
    if (gone.size > 5000) gone.delete(gone.values().next().value)
    dropSession(id, { record: file(id), logs: [LOG, LOG + ".1"] })
  }
  try {
    if (sid) drop(sid)
    if (typeof ctx.withdrawal?.deleted !== "function") return
    // when it starts, those it had taken out too: its files may have been put back from a copy
    const ids = await ctx.withdrawal.deleted(every)
    const logged = every ? loggedSessions([LOG, LOG + ".1"]) : null
    for (const id of ids) if (!logged || logged.has(id) || fs.existsSync(file(id))) drop(id)
    if (ids.length) await ctx.withdrawal.taken(ids)
  } catch (error) {
    log("deleted_session_not_taken_out", { error: String(error?.message ?? error).slice(0, 200) })
  }
}

/**
 * Catch up on turn ends the event stream did not deliver (it is volatile: a reconnect, a restart between turns).
 * For every active goal: wait until its session is idle, then handle the turn end if nobody has. Of every folder: after
 * a restart only those somebody looks at are loaded, and a goal left in another one would stand still until it is opened.
 * Which instance does it does not matter (claim).
 */
const catching = new Set()
export async function reconcile(ctx, run) {
  let names = []
  try {
    names = fs.readdirSync(SESSIONS).filter((name) => name.endsWith(".json"))
  } catch {}
  for (const name of names) {
    const state = readState(name.slice(0, -5))
    if (!state || !state.sessionID || (state.status !== "active" && !state.pending)) continue
    if (catching.has(state.sessionID)) continue
    catching.add(state.sessionID)
    ;(async () => {
      await ctx.session.wait({ sessionID: state.sessionID })
      const session = unwrap(await ctx.session.get({ sessionID: state.sessionID }))
      const idle = session?.time?.idle === undefined ? undefined : String(session.time.idle?.epochMillis ?? session.time.idle)
      const now = readState(state.sessionID)
      if (!now || (!now.pending && (idle === undefined || now.status !== "active" || now.handled === idle))) return
      await run(state.sessionID, undefined, "reconcile")
    })().catch((error) => log("reconcile_failed", { sessionID: state.sessionID, error: String(error?.message ?? error).slice(0, 200) }))
      .finally(() => catching.delete(state.sessionID))
  }
}

export default {
  id: "opencode-goal",
  async setup(ctx) {
    const here = ctx.location?.directory ? String(ctx.location.directory) : undefined
    const disposables = []
    const reg = async (fn) => {
      try {
        disposables.push(await fn())
      } catch (error) {
        log("register_failed", { error: String(error?.message ?? error).slice(0, 200) })
      }
    }
    if (typeof ctx.rpc?.register === "function") await reg(() => ctx.rpc.register(GOAL_RPC, rpcHandlers(ctx)))
    await reg(() => ctx.command.transform((editor) => {
      editor.add({
        name: "goal",
        description: "Set a goal and keep working until it is verified, blocked or out of budget (no argument shows status; pause, resume, edit, confirm, clear)",
        execute: (input) => onCommand(ctx, input),
      })
    }))
    // Whether a session is a subagent's, asked once per session (a session's parent never changes).
    const parents = new Map()
    // undefined = could not be asked (not cached: asked again next time); null = a main session; else the parent's id
    const parentOf = async (sid) => {
      if (parents.has(sid)) return parents.get(sid)
      const session = unwrap(await ctx.session.get({ sessionID: sid }).catch(() => null))
      const parent = session ? (session.parentID ?? null) : undefined
      if (parent !== undefined) parents.set(sid, parent)
      if (parents.size > 2000) parents.delete(parents.keys().next().value)
      return parent
    }
    // This Core gives a request its data frame: the ledger is there in full, and a record's result need not repeat it.
    let framed = false
    // The conversation was folded: what was said and found after the last record is only in a summary from here on.
    const folded = async (sid) => {
      if (await parentOf(sid) !== null) return
      const state = readState(sid) ?? newLedger(sid)
      writeState(sid, { ...state, compressed: (state.compressed ?? 0) + 1 })
    }
    await reg(() => ctx.session.hook("context", async (event) => {
      const parent = await parentOf(event.sessionID)
      const state = readState(event.sessionID)
      // The tool is offered in every main session (a ledger starts with its first record); a subagent reports to its caller
      // instead. A session whose parent could not be asked is not offered it this time (a subagent taken for a main session
      // would start a ledger of its own: 2026-12-06 review 2).
      if (parent !== null && event.tools && "goal_checkpoint" in event.tools) {
        delete event.tools.goal_checkpoint
        if (event.withheld) event.withheld.goal_checkpoint = parent === undefined
          ? "this session could not be checked this turn (subagent or not); it is offered again next turn"
          : withheldReason
      }
      // rules and frame only where the tool is: a main session that was checked (2026-12-06 review 3)
      if (parent === null) event.system.push({ type: "text", text: rules(state), metadata: { stands: "opencode-goal" } })
      // Progress changes every turn; in the system prompt it would re-evaluate the whole prompt on each checkpoint.
      if (parent === null && event.runtimeContext?.version === 1 && Array.isArray(event.runtimeContext.entries)) {
        framed = true
        const said = saidSince(event.messages)
        saidIn.delete(event.sessionID)
        saidIn.set(event.sessionID, said)
        if (saidIn.size > 2000) saidIn.delete(saidIn.keys().next().value)
        const frame = runtime(state, Date.now(), said)
        if (frame) event.runtimeContext.entries.push({ source: "opencode-goal", kind: "state", value: frame })
        if (frame && state && !state.frame) writeState(event.sessionID, { ...state, frame: true })
      }
      // A subagent works for its caller's task: it sees the caller's goal and ledger read-only (acceptance, open defects,
      // what failed, what the user rejected), so its report and the caller's record do not drift apart.
      if (parent && event.runtimeContext?.version === 1 && Array.isArray(event.runtimeContext.entries)) {
        const ps = readState(parent)
        if (ps && ps.checkpoint && !["cleared", "moved"].includes(ps.status)) {
          const view = ledgerView(ps.checkpoint)
          // Core's runtime context takes kind "state" or "retrieved" only (2026-12-06: "caller-ledger" made every such
          // subagent fail before it ran; found by the agent-level test). The caller's ledger is state, named inside.
          event.runtimeContext.entries.push({ source: "opencode-goal", kind: "state", value: { caller_ledger: {
            // The task as the user defined it, not the caller's own findings: a subagent asked to check the work must
            // reach its own conclusions (2026-12-06 S12: shown the caller's suspected defects, the "independent" check
            // used them as hints). What the caller wants examined goes in its brief.
            note: "The task the session that called you works on, as the user defined it (read-only): its goal, acceptance conditions and what the user rejected. The caller's own findings are deliberately not shown. Report what you find with its evidence; the caller records it.",
            ...(ps.condition ? { goal: ps.condition.slice(0, 1200) } : {}),
            ...(view.milestones ? { acceptance: view.milestones.map((m) => `${m.id}: ${m.title}`) } : {}),
            ...(view.rejected_by_user ? { rejected_by_user: view.rejected_by_user } : {}),
            ...(ps.references?.length ? { references: ps.references.map(referenceText) } : {}),
          } } })
        }
      }
    }))
    const stop = new AbortController()
    const busy = new Set()
    // A turn end that arrives while an earlier one is still being handled (its check can run for minutes, and the
    // user may type meanwhile) is not dropped: it is handled right after, from the session's own record.
    const queued = new Set()
    const run = (sid, outcome, via) => {
      if (busy.has(sid)) {
        queued.add(sid)
        return
      }
      busy.add(sid)
      afterTurn(ctx, sid, outcome)
        .then((result) => result && log("turn", { sessionID: sid, outcome, via, action: result.action, reason: result.reason }))
        .catch((error) => log("turn_failed", { sessionID: sid, error: String(error?.message ?? error).slice(0, 300) }))
        .finally(() => {
          busy.delete(sid)
          if (queued.delete(sid)) run(sid, undefined, "queued")
        })
    }
    ;(async () => {
      let delay = 250
      while (!stop.signal.aborted) {
        try {
          const events = ctx.event.subscribe({ signal: stop.signal })
          // Whatever ended while nobody listened (before this plugin loaded, or between two subscriptions).
          reconcile(ctx, run).catch(() => {})
          purgeErased(ctx).catch(() => {})
          void takeDeleted(ctx, undefined, true)
          for await (const event of events) {
            delay = 250
            const type = event?.type ?? ""
            if (type === "session.content.purged") {
              const gone = (event.properties ?? event.data ?? {}).sessionID
              if (gone) purgeErased(ctx, [gone]).catch(() => {})
              continue
            }
            if (type === "session.deleted") {
              const data = event.properties ?? event.data ?? {}
              const deleted = data.sessionID ?? data.info?.id
              if (deleted) void takeDeleted(ctx, deleted)
              continue
            }
            if (type === "session.created" || type === "session.forked") {
              const data = event.properties ?? event.data ?? {}
              gone.delete(data.sessionID ?? data.info?.id) // one that came back under its id (an import)
              continue
            }
            const fold = type === "session.context.compressed" || type === "session.compaction.ended"
            if (!fold && !type.startsWith("session.execution.")) continue
            const data = event.properties ?? event.data ?? {}
            const sid = data.sessionID
            if (!sid) continue
            const there = event?.location?.directory
            if (here && typeof there === "string" && there !== here) continue
            if (fold) {
              await folded(sid)
              continue
            }
            const outcome = type.slice("session.execution.".length)
            const state = readState(sid)
            if (!state || state.status !== "active") continue
            if (outcome === "started") {
              // A waiting goal's session runs again: from here on it is working time (a /goal answer undoes this at its end).
              if (state.waiting && !state.waiting.wokeAt) writeState(sid, { ...state, waiting: { ...state.waiting, wokeAt: Date.now() } })
              continue
            }
            if (!["succeeded", "interrupted", "failed"].includes(outcome)) continue
            run(sid, outcome, "event")
          }
        } catch (error) {
          if (stop.signal.aborted) break
          log("events_failed", { error: String(error?.message ?? error).slice(0, 200) })
        }
        await sleep(delay)
        delay = Math.min(delay * 2, 10_000)
      }
    })()
    await reg(() => ctx.tool.transform((editor) => {
      editor.add({
        name: "goal_checkpoint",
        description: "The task's ledger, with or without /goal: acceptance milestones (with evidence when passed, failed when a verification fails), defects (open → fixed → verified; reopened when still wrong), approaches tried that failed, designs the user rejected, and the next action. It survives compaction; subagents see the task (goal, acceptance, rejections) read-only. Merge by id: send only what changed. Record a defect as soon as the user, a check or a measurement reports one. Optionally compare measured candidates. Cannot change the goal, its check or budgets, or accept the goal.",
        input: checkpointInput,
        output: { type: "object", additionalProperties: true },
        options: { codemode: false, permission: "goal_checkpoint" },
        async execute(input, host) {
          const parent = await parentOf(host.sessionID)
          if (parent === undefined) throw new Error("This session could not be checked just now; call goal_checkpoint again.")
          if (parent !== null)
            throw new Error("goal_checkpoint is for the session the user works in; a subagent reports what it found to its caller, which records it.")
          const had = readState(host.sessionID)
          // After a finished goal the work often goes on (the user finds what the check did not): its record carries on
          // as a ledger. A cleared or moved goal leaves nothing to carry.
          const base = had && !["done", "cleared", "moved"].includes(had.status) ? had
            : { ...newLedger(host.sessionID), ...(had?.status === "done" && had.checkpoint ? { checkpoint: had.checkpoint, after: { goal: had.condition, verified: had.verified !== false } } : {}) }
          const state = checkpoint(base, input)
          // W4: passed milestones whose evidence changed are grounded by Core in this session's records (evidence.mjs);
          // ones grounded before are rechecked: words withdrawn or changed since no longer back them
          const sentIds = new Set((input.milestones ?? []).map((m) => String(m?.id ?? "").trim()))
          const before = new Map((base.checkpoint?.milestones ?? []).map((m) => [m.id, m]))
          for (const m of state.checkpoint.milestones) {
            const was = before.get(m.id)
            if (m.status !== "passed") {
              delete m.check, delete m.grounded, delete m.misbound, delete m.relations
              continue
            }
            if (sentIds.has(m.id) && (was?.status !== "passed" || was?.evidence !== m.evidence)) Object.assign(m, { check: undefined, grounded: undefined, misbound: undefined, relations: undefined }, await groundMilestone(ctx.evidence, host.sessionID, m))
            else if (was) for (const k of ["check", "grounded", "misbound", "relations"]) if (was[k] !== undefined && m[k] === undefined) m[k] = was[k]
            for (const k of ["check", "grounded", "misbound", "relations"]) if (m[k] === undefined) delete m[k]
          }
          for (const id of await recheckMilestones(ctx.evidence, state.checkpoint.milestones)) {
            const m = state.checkpoint.milestones.find((x) => x.id === id)
            if (m) m.check = "withdrawn"
          }
          writeState(host.sessionID, remember(state, { event: "checkpoint", passed: state.checkpoint.milestones.filter((item) => item.status === "passed").length,
            open: (state.checkpoint.defects ?? []).filter((d) => d.status === "open").length }))
          saidIn.delete(host.sessionID)
          const esc = escalation(state)
          const out = { ...ledgerView(state.checkpoint), ...(esc ? { escalation: esc } : {}) }
          return { title: state.status === "ledger" ? "Task ledger" : "Goal checkpoint", output: out,
            content: framed ? `Recorded: ${tally(state.checkpoint)}. The ledger as it is now is in the opencode-goal entry of the runtime context.` : JSON.stringify(out) }
        },
      })
    }))
    sweepLocks()
    return async () => {
      stop.abort()
      for (const d of disposables.reverse()) {
        try {
          if (typeof d === "function") await d()
          else await d?.dispose?.()
        } catch {}
      }
    }
  },
}
