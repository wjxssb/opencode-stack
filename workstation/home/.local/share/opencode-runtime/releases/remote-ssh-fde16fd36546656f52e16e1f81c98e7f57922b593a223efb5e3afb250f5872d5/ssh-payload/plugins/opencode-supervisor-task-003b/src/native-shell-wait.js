// supervisor_wait for plain native background shells (shell background=true without a
// supervisor template). The host already posts a completion notice for these; this is the
// blocking alternative to sleep/grep polling. It reads host facts only and never touches the
// process: a timeout or abort ends the waiting, not the command.

import { outputProgress, processLiveness, procIdentity, resolveWaitTimeout } from "./active-tracker.js"
import { boundedRead } from "./bounded-read.js"
import { attachNativeOutputSeal } from "./output-receipt.js"

export const NATIVE_SHELL_ID = /^sh_[0-9A-Za-z]+$/

const defaultSleep = (ms, signal) => new Promise((resolve) => {
  const finish = () => {
    clearTimeout(timer)
    signal?.removeEventListener?.("abort", finish)
    resolve()
  }
  const timer = setTimeout(finish, ms)
  signal?.addEventListener?.("abort", finish, { once: true })
  if (signal?.aborted) finish()
})

function checkAbort(signal, shellID) {
  if (!signal?.aborted) return
  const error = new Error(`native shell wait aborted for ${shellID}; the command was not terminated`)
  error.code = "ECANCELLED"
  throw error
}

function describe(info, extra = {}) {
  const parts = [`shell_id=${info.id}`, `status=${info.status}`]
  if (Number.isSafeInteger(info.exit)) parts.push(`exit_code=${info.exit}`)
  if (typeof info.signal === "string") parts.push(`signal=${info.signal}`)
  if (Number.isSafeInteger(info.pid)) parts.push(`pid=${info.pid}`)
  if (extra.pidAlive !== undefined) parts.push(`pid_alive=${extra.pidAlive}`, `liveness=${extra.liveness}`)
  if (extra.processIdentityVerified === false) parts.push("process_identity_verified=false", "identity_scope=pid-only")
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
    facts.processIdentityVerified = false
    facts.identityScope = "pid-only"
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

export async function waitNativeShell({ shellID, fetchInfo, timeoutMs = 0, signal = null, sessionID = null, pollMs = 1_000, sleep = defaultSleep, now = Date.now, readProc = procIdentity, statFile = undefined }) {
  const deadline = now() + resolveWaitTimeout(timeoutMs).timeoutMs
  let last = null
  const timeoutResult = (info) => {
    const facts = runningFacts(info, now(), readProc, statFile)
    return result(`Wait timed out; the command was NOT terminated by this wait. The host last reported it as running. ${describe(info, facts)}.${facts.processIdentityVerified === false ? " PID-only liveness does not exclude PID reuse or prove the original command is alive." : ""} Native completion remains owned by the host.`, {
      shellID, state: "running", waiterTimeout: true, file: info.file ?? null, outputSealGap: "OUTPUT_SEAL_WAITER_TIMEOUT", ...facts,
    })
  }
  while (true) {
    checkAbort(signal, shellID)
    if (last && now() >= deadline) return timeoutResult(last)
    let info
    try {
      // Bound the read itself, not just the delay between reads. Forward both
      // interruption and the remaining waiter budget to the native fetch.
      info = await boundedRead((readSignal) => fetchInfo(shellID, readSignal), {
        timeoutMs: Math.max(1, Math.ceil(deadline - now())), signal,
      })
    } catch (error) {
      checkAbort(signal, shellID)
      const message = String(error?.message ?? error).slice(0, 256)
      if (!/HTTP 404/.test(message)) {
        // A transient read failure is not an outcome; try again on the next tick.
        if (error?.code !== "EWAITTIMEOUT" && !signal?.aborted && now() < deadline) {
          await sleep(Math.min(pollMs, Math.max(0, deadline - now())), signal)
          checkAbort(signal, shellID)
          if (!signal?.aborted && now() < deadline) continue
        }
        // Out of time while the host is unreadable: only a 404 proves removal, so this
        // ends the waiting with the last known facts and claims nothing about the command.
        return result(
          `Wait timed out while the host could not be read (${message}); the command was NOT terminated by this wait and its current state is unverified.${last ? ` Last seen ${describe(last)}.` : ""} Native completion remains owned by the host.`,
          { shellID, state: "unverified", waiterTimeout: true, last, error: message },
        )
      }
      if (last) {
        return result(
          `Native shell ${shellID} is no longer readable from the host (last seen ${describe(last)}). Removal of the record does not establish whether the command terminated or why. Its output file may be gone; inspect any native completion notice for the outcome.`,
          { shellID, state: "removed", last, error: message },
        )
      }
      return result(
        `${shellID} is not a Supervisor job, and this OpenCode server has no native shell with that ID (${message}). It may have been removed, evicted after newer commands finished, or started before a server restart. The command outcome is unverified; look for a native <shell id="${shellID}"> notice in its originating session.`,
        { shellID, state: "not_found", error: message },
      )
    }
    checkAbort(signal, shellID)
    if (sessionID !== null && info?.metadata?.sessionID !== sessionID) {
      const error = new Error(`OWNER_MISMATCH: native shell ${shellID} was not started by this session`)
      error.code = "OWNER_MISMATCH"
      throw error
    }
    last = info
    if (info.status !== "running") {
      const progress = outputProgress(info.file, now(), statFile)
      return attachNativeOutputSeal(result(`Native shell settled. ${outcome(info)} ${describe(info, progress)}`, {
        shellID, state: info.status, exitCode: info.exit ?? null, signal: info.signal ?? null, file: info.file ?? null, ...progress,
      }), info, { shellID, sessionID })
    }
    if (now() >= deadline) return timeoutResult(info)
    await sleep(Math.min(pollMs, Math.max(0, deadline - now())), signal)
  }
}
