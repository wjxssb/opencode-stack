// supervisor_wait for plain native background shells (shell background=true without a
// supervisor template). The host already posts a completion notice for these; this is the
// blocking alternative to sleep/grep polling. It reads host facts only and never touches the
// process: a timeout or abort ends the waiting, not the command.

import { outputProgress, processLiveness, procIdentity } from "./active-tracker.js"

export const NATIVE_SHELL_ID = /^sh_[0-9A-Za-z]+$/

const defaultSleep = (ms, signal) => new Promise((resolve) => {
  const timer = setTimeout(resolve, ms)
  signal?.addEventListener?.("abort", () => { clearTimeout(timer); resolve() }, { once: true })
})

function describe(info, extra = {}) {
  const parts = [`shell_id=${info.id}`, `status=${info.status}`]
  if (Number.isSafeInteger(info.exit)) parts.push(`exit_code=${info.exit}`)
  if (typeof info.signal === "string") parts.push(`signal=${info.signal}`)
  if (Number.isSafeInteger(info.pid)) parts.push(`pid=${info.pid}`)
  if (extra.pidAlive !== undefined) parts.push(`pid_alive=${extra.pidAlive}`, `liveness=${extra.liveness}`)
  if (typeof info.file === "string") parts.push(`output_file=${info.file}`)
  if (Number.isSafeInteger(extra.outputBytes)) parts.push(`output_bytes=${extra.outputBytes}`, `output_idle_ms=${extra.outputIdleMs}`)
  return parts.join(" ")
}

// Facts for a still-running shell at waiter timeout: is its PID alive (no captured start
// time here, so PID reuse is not excluded), and when did its output last grow.
function runningFacts(info, now, readProc, statFile) {
  const facts = { ...outputProgress(info.file, now, statFile) }
  if (Number.isSafeInteger(info.pid)) {
    const liveness = processLiveness({ pid: info.pid, identity: readProc(info.pid) })
    facts.liveness = liveness.state
    facts.pidAlive = liveness.state === "live" ? true : liveness.state === "unverified" ? "unverified" : false
  }
  return facts
}

function outcome(info) {
  if (info.status === "timeout") return "The command hit its timeout and was stopped."
  if (Number.isSafeInteger(info.exit)) return `The command exited with code ${info.exit}.`
  if (typeof info.signal === "string") return `The command was terminated by signal ${info.signal}; no exit code exists.`
  if (info.status === "killed") return "The command was killed before it exited."
  return "The command ended without a recorded exit code or signal."
}

function result(text, facts) {
  return { content: [{ type: "text", text }], metadata: { supervisor: { native: true, ...facts } } }
}

export async function waitNativeShell({ shellID, fetchInfo, timeoutMs = 0, signal = null, pollMs = 1_000, sleep = defaultSleep, now = Date.now, readProc = procIdentity, statFile = undefined }) {
  const deadline = timeoutMs > 0 ? now() + timeoutMs : Infinity
  let last = null
  while (true) {
    let info
    try {
      info = await fetchInfo(shellID)
    } catch (error) {
      const message = String(error?.message ?? error).slice(0, 256)
      if (!/HTTP 404/.test(message)) {
        // A transient read failure is not an outcome; try again on the next tick.
        if (!signal?.aborted && now() < deadline) {
          await sleep(pollMs, signal)
          if (!signal?.aborted && now() < deadline) continue
        }
        // Out of time while the host is unreadable: only a 404 proves removal, so this
        // ends the waiting with the last known facts and claims nothing about the command.
        return result(
          `Wait timed out while the host could not be read (${message}); the command was NOT terminated and its state is unverified.${last ? ` Last seen ${describe(last)}.` : ""} You will also be notified automatically when it finishes.`,
          { shellID, state: "unverified", waiterTimeout: true, last, error: message },
        )
      }
      if (last) {
        return result(
          `Native shell ${shellID} was removed from the host while it was running (last seen ${describe(last)}). It was killed or cleaned up before any exit was recorded; its output file may be gone. The host posts its own notice to the session.`,
          { shellID, state: "removed", last, error: message },
        )
      }
      return result(
        `${shellID} is not a Supervisor job, and this OpenCode server has no native shell with that ID (${message}). It may have been removed, evicted after newer commands finished, or started before a server restart. Every background shell gets a completion or restart notice in this session: look for <shell id="${shellID}"> there instead of polling.`,
        { shellID, state: "not_found", error: message },
      )
    }
    last = info
    if (info.status !== "running") {
      const progress = outputProgress(info.file, now(), statFile)
      return result(`Native shell settled. ${outcome(info)} ${describe(info, progress)}`, {
        shellID, state: info.status, exitCode: info.exit ?? null, signal: info.signal ?? null, file: info.file ?? null, ...progress,
      })
    }
    if (signal?.aborted || now() >= deadline) {
      const facts = runningFacts(info, now(), readProc, statFile)
      return result(`Wait timed out; the command was NOT terminated and is still running. ${describe(info, facts)}. You will also be notified automatically when it finishes.`, {
        shellID, state: "running", waiterTimeout: true, ...facts,
      })
    }
    await sleep(Math.min(pollMs, Math.max(0, deadline - now())), signal)
  }
}
