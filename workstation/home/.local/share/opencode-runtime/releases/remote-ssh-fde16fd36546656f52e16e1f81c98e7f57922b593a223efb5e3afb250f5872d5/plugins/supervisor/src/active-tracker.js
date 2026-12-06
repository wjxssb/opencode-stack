import { readFileSync, statSync } from "node:fs"

// Shared /proc identity semantics. The supervisor core imports these so active
// tracking and exact cleanup never disagree about what "same process" means.
// A PID number alone is never identity; (pid, startTicks) is.
export function procIdentity(pid) {
  if (!Number.isSafeInteger(pid) || pid < 1) return { kind: "unknown", reason: "invalid-pid" }
  try {
    const raw = readFileSync(`/proc/${pid}/stat`, "utf8")
    const closeParen = raw.lastIndexOf(")")
    if (closeParen < 0) return { kind: "unknown", reason: "malformed-stat" }
    const fields = raw.slice(closeParen + 2).trim().split(/\s+/)
    return {
      kind: "present",
      pid,
      state: fields[0] ?? null,
      ppid: Number(fields[1]),
      startTicks: fields[19] ?? null,
    }
  } catch (error) {
    if (error?.code === "ENOENT") return { kind: "absent", pid }
    return { kind: "unknown", reason: error?.code ?? "proc-read-failed" }
  }
}

export function isHostDescendant(pid, hostPid) {
  const visited = new Set()
  let current = pid
  for (let depth = 0; depth < 32; depth += 1) {
    if (current === hostPid) return true
    if (!Number.isSafeInteger(current) || current < 1 || visited.has(current)) return false
    visited.add(current)
    const identity = procIdentity(current)
    if (identity.kind !== "present") return false
    current = identity.ppid
  }
  return false
}

const NONTERMINAL = new Set(["created", "starting", "running"])
const TERMINAL_LIKE = new Set(["completed", "failed", "cancelled", "timeout", "connection_lost", "unknown"])

// Consecutive unreadable-shellInfo reads required before captured-PID
// identity loss may promote a job to unknown. A single failed readback is
// never terminal: the next tick, event, or reconciler retry gets its chance.
// Transient host busyness must not end a healthy job.
export const UNREADABLE_PROMOTE_AFTER = 3

// Four-state liveness of a captured process, mirroring the Claude Code
// background-roster check (dead_pid / procstart_mismatch / zombie / live).
// "unverified" covers everything that cannot be decided from /proc: no
// captured PID, or a /proc read that failed for a reason other than ENOENT.
// A PID number alone never proves the original process is alive; when a
// captured startTicks exists it must match.
export function processLiveness({ pid = null, startTicks = null, identity = null } = {}) {
  if (!Number.isSafeInteger(pid) || pid < 1) return { state: "unverified", reason: "no-captured-pid" }
  if (!identity || identity.kind === "absent") return { state: "dead_pid", reason: "pid-absent" }
  if (identity.kind !== "present") return { state: "unverified", reason: identity.reason ?? "pid-identity-unverified" }
  if (startTicks !== null && startTicks !== undefined && identity.startTicks !== startTicks)
    return { state: "procstart_mismatch", reason: "pid-reused-with-different-starttime" }
  if (identity.state === "Z") return { state: "zombie", reason: "captured-process-zombie" }
  return { state: "live", reason: "pid-alive" }
}

// Output progress of a job whose host shell names an output file: size and time since
// the last write. A fact for the model, never a verdict: quiet output is not a stall.
export function outputProgress(file, now, stat = statSync) {
  if (typeof file !== "string" || !file) return { outputBytes: null, outputIdleMs: null }
  try {
    const st = stat(file)
    return { outputBytes: st.size, outputIdleMs: Math.max(0, Math.round(now - st.mtimeMs)) }
  } catch {
    return { outputBytes: null, outputIdleMs: null }
  }
}

// Liveness of a captured identity as reported to the model. A zombie or a recycled PID
// is never reported as alive.
function pidAliveOf(liveness) {
  return liveness.state === "live" ? true : liveness.state === "unverified" ? "unverified" : false
}

// Bounds for supervisor_wait. A waiter timeout never touches the process, so
// the cap only guarantees the model periodically regains control (AGENTS.md:
// waits must be cancellable AND bounded); re-waiting is cheap.
export const WAIT_DEFAULT_TIMEOUT_MS = 300_000
export const WAIT_MAX_TIMEOUT_MS = 1_800_000

export function resolveWaitTimeout(requested) {
  if (!Number.isFinite(requested) || requested <= 0)
    return { timeoutMs: WAIT_DEFAULT_TIMEOUT_MS, defaulted: true, clamped: false }
  if (requested > WAIT_MAX_TIMEOUT_MS) return { timeoutMs: WAIT_MAX_TIMEOUT_MS, defaulted: false, clamped: true }
  return { timeoutMs: Math.ceil(requested), defaulted: false, clamped: false }
}

// Durable (pid, startTicks) captured at launch, if the record carries one.
export function persistedProcessIdentity(attempt) {
  const identity = attempt?.facts?.process
  if (!identity || !Number.isSafeInteger(identity.pid) || typeof identity.startTicks !== "string") return null
  return { pid: identity.pid, startTicks: identity.startTicks }
}

// Shared execution-identity verdict (B1/B7): decides whether a captured
// native execution can be strictly proven gone WITHOUT knowing why it ended.
// A conclusive verdict never claims completed/failed/killed/timeout — the
// only permitted durable outcome downstream is unknown. PID reuse and zombie
// are conclusive; a living PID with matching identity is not; anything
// unverifiable (no captured PID, unreadable /proc) is not conclusive either.
export function classifyExecutionLoss(input = {}) {
  const { state, reason } = processLiveness(input)
  return { conclusive: state === "dead_pid" || state === "procstart_mismatch" || state === "zombie", reason }
}

function latestAttempt(job, attemptID) {
  return job.attempts.find((attempt) => attempt.attemptID === attemptID)
}

function terminalEventID(jobID, attemptID) {
  return `${jobID}:${attemptID}:terminal`
}

// Map native shell terminal info to the durable state machine. Only an exited
// shell with a finite exit code may become completed/failed. Every other
// outcome (timeout, killed, removed, unreadable) is unknown, never guessed.
function durableOutcome(info) {
  if (info && info.status === "exited" && Number.isSafeInteger(info.exit)) {
    return { to: info.exit === 0 ? "completed" : "failed", exitCode: info.exit, terminal: true }
  }
  return { to: "unknown", exitCode: null, terminal: false }
}

export function createActiveTracker({
  getRecord,
  transition,
  fetchShellInfo,
  readProc = procIdentity,
  statFile = statSync,
  clock = Date.now,
  onObserve = null,
} = {}) {
  if (typeof getRecord !== "function") throw new TypeError("active tracker requires getRecord(jobID)")
  if (typeof transition !== "function") throw new TypeError("active tracker requires transition(jobID, attemptID, input)")
  if (typeof fetchShellInfo !== "function") throw new TypeError("active tracker requires fetchShellInfo(shellID)")
  const tracked = new Map()

  const emit = (record) => {
    if (typeof onObserve === "function") {
      try {
        onObserve(record)
      } catch {}
    }
  }

  function progressFacts(entry, record, info) {
    const attempt = record ? latestAttempt(record, entry.attemptID) : null
    const startedAt = info?.time?.started ?? entry.startedAt ?? clock()
    const elapsedMs = Math.max(0, clock() - startedAt)
    // Prefer the identity captured at launch; the shell record's PID is only a
    // fallback, and without captured startTicks it cannot detect PID reuse.
    const pid = Number.isSafeInteger(entry.pid) && entry.pid >= 1 ? entry.pid : Number.isSafeInteger(info?.pid) ? info.pid : null
    let liveness = { state: "unverified", reason: "no-captured-pid" }
    let pidState = null
    if (pid !== null) {
      const identity = readProc(pid)
      liveness = processLiveness({ pid, startTicks: entry.startTicks ?? null, identity })
      if (identity.kind === "present") pidState = liveness.state === "procstart_mismatch" ? `${identity.state ?? "?"}+reused` : identity.state
    }
    const pidAlive = pidAliveOf(liveness)
    return {
      jobID: entry.jobID,
      attemptID: entry.attemptID,
      state: attempt?.state ?? "unknown",
      shellID: entry.shellID,
      exitCode: attempt?.facts?.exitCode ?? null,
      signal: attempt?.facts?.signal ?? null,
      handle: attempt?.facts?.handle ?? { kind: "native-shell", id: entry.shellID },
      terminationConfirmation: attempt?.facts?.terminationConfirmation ?? null,
      shellStatus: info?.status ?? entry.lastStatus ?? "unknown",
      shellExit: Number.isSafeInteger(info?.exit) ? info.exit : null,
      pid,
      pidAlive,
      pidState,
      liveness: liveness.state,
      diagnosticRefs: attempt?.facts?.diagnosticRefs ?? [],
      elapsedMs,
      ...outputProgress(info?.file ?? entry.lastInfo?.file, clock(), statFile),
      revision: record?.revision ?? entry.revision ?? null,
    }
  }

  function wake(entry, facts) {
    for (const waiter of [...entry.waiters]) {
      waiter.resolve(facts)
    }
    entry.waiters.clear()
  }

  function failWaiters(entry, error) {
    for (const waiter of [...entry.waiters]) {
      waiter.reject(error)
    }
    entry.waiters.clear()
  }

  function track({ jobID, attemptID, shellID, sessionID = null, revision = null, pid = null, startTicks = null, startedAt = null }) {
    if (typeof jobID !== "string" || !jobID) throw new TypeError("track requires jobID")
    if (typeof attemptID !== "string" || !attemptID) throw new TypeError("track requires attemptID")
    if (typeof shellID !== "string" || !shellID) throw new TypeError("track requires shellID")
    let entry = tracked.get(jobID)
    if (!entry) {
      entry = {
        jobID,
        attemptID,
        shellID,
        sessionID,
        revision,
        pid,
        startTicks,
        startedAt: Number.isFinite(startedAt) ? startedAt : clock(),
        lastStatus: "running",
        lastInfo: null,
        unreadableStreak: 0,
        waiters: new Set(),
      }
      tracked.set(jobID, entry)
    } else {
      // Same job re-tracked (e.g. progress repeated): keep waiters, refresh handle.
      entry.attemptID = attemptID
      entry.shellID = shellID
      if (sessionID) entry.sessionID = sessionID
      if (revision !== null) entry.revision = revision
      if (pid !== null) entry.pid = pid
      if (startTicks !== null) entry.startTicks = startTicks
    }
    return entry
  }

  function untrack(jobID) {
    tracked.delete(jobID)
  }

  // Adopt a durable running attempt that this tracker generation never saw
  // launch (plugin reload, host restart, reconciler discovery). Mirrors the
  // Claude Code roster orphan adoption: the durable (pid, startTicks) makes
  // silent-death detection work again instead of degrading to
  // no-captured-pid and parking waiters forever. Returns the entry, or null
  // when the record has nothing trackable.
  function adopt(record, { sessionID = null } = {}) {
    if (!record) return null
    const existing = tracked.get(record.jobID)
    if (existing) return existing
    const attempt = latestAttempt(record, record.currentAttemptID)
    const handle = attempt?.facts?.handle
    if (!attempt || !NONTERMINAL.has(attempt.state) || handle?.kind !== "native-shell" || typeof handle.id !== "string")
      return null
    const identity = persistedProcessIdentity(attempt)
    const createdAt = Date.parse(attempt.createdAt)
    return track({
      jobID: record.jobID,
      attemptID: attempt.attemptID,
      shellID: handle.id,
      sessionID,
      revision: record.revision,
      pid: identity?.pid ?? null,
      startTicks: identity?.startTicks ?? null,
      startedAt: Number.isFinite(createdAt) ? createdAt : null,
    })
  }

  // Wake waiters for a terminal record written through another path
  // (foreground nativeExecute completion). No store write here.
  async function noteTerminal(jobID) {
    const entry = tracked.get(jobID)
    if (!entry) return null
    const record = await getRecord(jobID)
    const attempt = record ? latestAttempt(record, entry.attemptID) : null
    if (!attempt || NONTERMINAL.has(attempt.state)) return null
    const facts = progressFacts(entry, record, entry.lastInfo)
    untrack(jobID)
    wake(entry, { timedOut: false, facts })
    return facts
  }

  // A shellInfo read succeeded: the record is readable again, so any
  // accumulated unreadable streak is dropped. Transient failures must not
  // combine across time into a premature unknown.
  function noteReadable(jobID) {
    const entry = tracked.get(jobID)
    if (entry) entry.unreadableStreak = 0
  }

  // Every shellInfo read (event, sweep, reconciler) takes a token when it starts.
  // A failed read counts toward the unreadable streak only if it started after
  // the last counted failure: reads that overlapped observed the same outage and
  // must not add up to UNREADABLE_PROMOTE_AFTER on their own.
  let readSeq = 0
  function beginRead() {
    readSeq += 1
    return readSeq
  }

  // Shared silent-death path (B1/B3/B7): the native shell record is currently
  // unreadable. Promote to unknown ONLY when (a) the streak reaches
  // UNREADABLE_PROMOTE_AFTER consecutive failures AND (b) the captured
  // (pid, startTicks) identity is conclusively gone/reused/zombie per
  // classifyExecutionLoss. A living PID with matching identity, or no
  // captured identity at all, keeps the job waiting — this never kills or
  // guesses a healthy long task. Returns { facts, promoted, reason } on
  // promotion, null otherwise. Never resolves completed/failed.
  async function assessUnreadable(jobID, error, readToken = null) {
    const entry = tracked.get(jobID)
    if (!entry) return null
    if (Number.isSafeInteger(readToken) && readToken <= (entry.unreadableMark ?? 0)) return null
    entry.unreadableMark = readSeq
    entry.unreadableStreak = (entry.unreadableStreak ?? 0) + 1
    const streak = entry.unreadableStreak
    if (streak < UNREADABLE_PROMOTE_AFTER) {
      emit({ phase: "active_readback_unreadable", jobID, streak, error: String(error?.message ?? error).slice(0, 256) })
      return null
    }
    let record
    try {
      record = await getRecord(jobID)
    } catch (readError) {
      emit({ phase: "active_readback_unreadable", jobID, streak, error: String(readError?.message ?? readError).slice(0, 256) })
      return null
    }
    const attempt = record ? latestAttempt(record, entry.attemptID) : null
    if (!attempt || !NONTERMINAL.has(attempt.state)) {
      return noteTerminal(jobID).then((facts) => (facts ? { facts, promoted: false, reason: "already-terminal" } : null))
    }
    const pid = entry.pid ?? entry.lastInfo?.pid ?? null
    const classification = classifyExecutionLoss({
      pid,
      startTicks: entry.startTicks ?? null,
      identity: Number.isSafeInteger(pid) && pid >= 1 ? readProc(pid) : null,
    })
    if (!classification.conclusive) {
      emit({ phase: "active_readback_unreadable", jobID, streak, reason: classification.reason })
      return null
    }
    let updated
    try {
      updated = await transition(entry.jobID, entry.attemptID, {
        expectedRevision: record.revision,
        to: "unknown",
        facts: {
          handle: { kind: "native-shell", id: entry.shellID },
          diagnosticRefs: [`active-tracker:shell-unreadable+${classification.reason}`],
        },
      })
    } catch (transitionError) {
      const message = transitionError instanceof Error ? transitionError.message : String(transitionError)
      if (/REVISION_CONFLICT|STALE_ATTEMPT/.test(message)) {
        const fresh = await getRecord(jobID).catch(() => null)
        const freshAttempt = fresh ? latestAttempt(fresh, entry.attemptID) : null
        if (freshAttempt && !NONTERMINAL.has(freshAttempt.state)) {
          const facts = progressFacts(entry, fresh, entry.lastInfo)
          untrack(jobID)
          wake(entry, { timedOut: false, facts })
          return { facts, promoted: false, reason: "already-terminal" }
        }
      }
      emit({ phase: "active_settle_error", jobID, error: String(message).slice(0, 512) })
      throw transitionError
    }
    const facts = progressFacts(entry, updated, entry.lastInfo)
    untrack(entry.jobID)
    wake(entry, { timedOut: false, facts })
    emit({ phase: "active_terminal", jobID, attemptID: entry.attemptID, state: "unknown" })
    return { facts, promoted: true, reason: classification.reason }
  }

  // Core readback: one authoritative shellInfo -> at most one durable
  // transition -> wake. Never converts uncertainty into failed/completed.
  async function settleFromShellInfo(jobID, info, reason = "active-readback") {
    const entry = tracked.get(jobID)
    if (!entry) return null
    if (info) {
      entry.lastInfo = info
      entry.lastStatus = info.status ?? entry.lastStatus
    }
    const record = await getRecord(jobID)
    if (!record) {
      untrack(jobID)
      failWaiters(entry, new Error(`active tracker: job record missing for ${jobID}`))
      return null
    }
    const attempt = latestAttempt(record, entry.attemptID)
    if (!attempt) {
      untrack(jobID)
      failWaiters(entry, new Error(`active tracker: attempt missing for ${jobID}`))
      return null
    }
    if (!NONTERMINAL.has(attempt.state)) {
      const facts = progressFacts(entry, record, info ?? entry.lastInfo)
      untrack(jobID)
      wake(entry, { timedOut: false, facts })
      return facts
    }
    if (!info || info.status === "running") {
      return { waiting: true, facts: progressFacts(entry, record, info ?? entry.lastInfo) }
    }
    const outcome = durableOutcome(info)
    const factsInput = {
      handle: { kind: "native-shell", id: entry.shellID },
      ...(outcome.terminal ? { exitCode: outcome.exitCode } : { diagnosticRefs: [`active-tracker:${reason}:${info.status}`] }),
    }
    const input = {
      expectedRevision: record.revision,
      to: outcome.to,
      facts: factsInput,
      ...(outcome.terminal ? { terminalEvent: { id: terminalEventID(jobID, entry.attemptID), deliveryState: "not_attempted" } } : {}),
    }
    let updated
    try {
      updated = await transition(jobID, entry.attemptID, input)
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      if (/REVISION_CONFLICT|STALE_ATTEMPT/.test(message)) {
        // Lost a race with another writer (e.g. context reconciliation):
        // reload; whoever won already woke or will wake.
        const fresh = await getRecord(jobID)
        const freshAttempt = fresh ? latestAttempt(fresh, entry.attemptID) : null
        if (freshAttempt && !NONTERMINAL.has(freshAttempt.state)) {
          const facts = progressFacts(entry, fresh, info)
          untrack(jobID)
          wake(entry, { timedOut: false, facts })
          return facts
        }
      }
      emit({ phase: "active_settle_error", jobID, error: String(message).slice(0, 512) })
      throw error
    }
    const facts = progressFacts(entry, updated, info)
    untrack(jobID)
    wake(entry, { timedOut: false, facts })
    emit({ phase: "active_terminal", jobID, attemptID: entry.attemptID, state: outcome.to })
    return facts
  }

  async function handleShellEvent(event) {
    if (!event || typeof event !== "object") return null
    const type = event.type ?? event.kind
    if (type !== "shell.exited" && type !== "shell.deleted") return null
    const shellID = event.id ?? event.shellID ?? event?.data?.id
    if (typeof shellID !== "string") return null
    const owners = [...tracked.values()].filter((entry) => entry.shellID === shellID)
    if (owners.length === 0) return null
    const results = []
    for (const entry of owners) {
      if (type === "shell.deleted") {
        // Removed before termination proof: unknown, never completed/failed.
        const record = await getRecord(entry.jobID)
        const attempt = record ? latestAttempt(record, entry.attemptID) : null
        if (attempt && NONTERMINAL.has(attempt.state)) {
          try {
            const updated = await transition(entry.jobID, entry.attemptID, {
              expectedRevision: record.revision,
              to: "unknown",
              facts: {
                handle: { kind: "native-shell", id: entry.shellID },
                diagnosticRefs: ["active-tracker:shell-deleted"],
              },
            })
            const facts = progressFacts(entry, updated, entry.lastInfo)
            untrack(entry.jobID)
            wake(entry, { timedOut: false, facts })
            results.push(facts)
          } catch (error) {
            emit({ phase: "active_settle_error", jobID: entry.jobID, error: String(error).slice(0, 512) })
          }
        } else {
          await noteTerminal(entry.jobID)
          results.push(null)
        }
        continue
      }
      const readToken = beginRead()
      try {
        const info = await fetchShellInfo(shellID)
        noteReadable(entry.jobID)
        results.push(await settleFromShellInfo(entry.jobID, info, "shell-exited-event"))
      } catch (error) {
        emit({ phase: "active_readback_error", jobID: entry.jobID, error: String(error).slice(0, 512) })
        // Event arrived but readback failed: shared silent-death assessment
        // decides promotion vs continued waiting. Waiters keep waiting
        // rather than receiving a guessed outcome.
        try {
          await assessUnreadable(entry.jobID, error, readToken)
        } catch {}
        results.push(null)
      }
    }
    return results
  }

  // Bounded sweep over tracked active jobs only. Never scans history.
  // Each shellInfo call should itself be bounded (caller passes a 2s-abort fetch).
  // Overlapping sweeps (a 1s timer vs. several 2s fetches) are coalesced so
  // one slow tick cannot double-count the unreadable streak or race itself.
  let sweep = null
  function pollActive() {
    if (sweep) return sweep
    sweep = sweepActive().finally(() => {
      sweep = null
    })
    return sweep
  }

  async function sweepActive() {
    const results = []
    for (const entry of [...tracked.values()]) {
      const readToken = beginRead()
      try {
        const info = await fetchShellInfo(entry.shellID)
        noteReadable(entry.jobID)
        results.push({ jobID: entry.jobID, facts: await settleFromShellInfo(entry.jobID, info, "active-poll") })
      } catch (error) {
        // Unreadable right now (host busy, record locked): shared
        // silent-death assessment decides promotion vs continued waiting.
        // A failed read alone is never promoted to a terminal state.
        let assessed = null
        try {
          assessed = await assessUnreadable(entry.jobID, error, readToken)
        } catch (assessError) {
          results.push({ jobID: entry.jobID, facts: null, error: String(assessError).slice(0, 256) })
          continue
        }
        results.push(assessed?.promoted
          ? { jobID: entry.jobID, facts: assessed.facts, promotedToUnknown: true, reason: assessed.reason }
          : { jobID: entry.jobID, facts: null, error: String(error).slice(0, 256) })
      }
    }
    return results
  }

  // Supervisor-aware wait. Resolves on durable state change. A timeout or
  // abort ends only the waiting, never the process, and never writes state.
  function wait(jobID, { timeoutMs = 0, signal = null } = {}) {
    const entry = tracked.get(jobID)
    return getRecord(jobID).then((record) => {
      const attempt = record ? latestAttempt(record, entry?.attemptID ?? record.currentAttemptID) : null
      const liveEntry = entry ?? (record
        ? {
          jobID,
          attemptID: attempt?.attemptID,
          shellID: attempt?.facts?.handle?.id ?? null,
          sessionID: null,
          revision: record.revision,
          startedAt: clock(),
          lastStatus: null,
          lastInfo: null,
          waiters: new Set(),
        }
        : null)
      if (!record || !attempt) throw new Error(`active tracker: unknown job ${jobID}`)
      if (!NONTERMINAL.has(attempt.state) || !liveEntry.shellID) {
        // Already terminal, or never had a native handle: answer from the
        // durable record immediately, no tracking needed. The captured identity is
        // still checked, so a process that outlived its terminal record shows up.
        const identity = persistedProcessIdentity(attempt)
        const liveness = identity
          ? processLiveness({ pid: identity.pid, startTicks: identity.startTicks, identity: readProc(identity.pid) })
          : { state: "unverified", reason: "no-captured-pid" }
        const facts = {
          jobID,
          attemptID: attempt.attemptID,
          state: attempt.state,
          shellID: attempt.facts?.handle?.id ?? null,
          exitCode: attempt.facts?.exitCode ?? null,
          signal: attempt.facts?.signal ?? null,
          handle: attempt.facts?.handle ?? null,
          terminationConfirmation: attempt.facts?.terminationConfirmation ?? null,
          shellStatus: liveEntry.lastStatus ?? "unknown",
          shellExit: null,
          pid: identity?.pid ?? null,
          pidAlive: pidAliveOf(liveness),
          pidState: null,
          liveness: liveness.state,
          diagnosticRefs: attempt.facts?.diagnosticRefs ?? [],
          elapsedMs: 0,
          revision: record.revision,
        }
        return { timedOut: false, facts }
      }
      const trackedEntry = entry ?? adopt(record) ?? track({
        jobID,
        attemptID: attempt.attemptID,
        shellID: liveEntry.shellID,
        revision: record.revision,
      })
      // Re-check after track: the job may have turned terminal between get and track.
      // Settle can win before this waiter registers; without this guard the
      // waiter would park on a detached entry forever.
      return new Promise((resolve, reject) => {
        const waiter = { resolve, reject, timer: null, settled: false }
        const cleanup = () => {
          trackedEntry.waiters.delete(waiter)
          if (waiter.timer) clearTimeout(waiter.timer)
          signal?.removeEventListener?.("abort", onAbort)
        }
        const onAbort = () => {
          if (waiter.settled) return
          waiter.settled = true
          cleanup()
          const abortError = new Error(`active tracker: wait aborted for ${jobID}`)
          abortError.code = "ECANCELLED"
          reject(abortError)
        }
        waiter.resolve = (value) => {
          if (waiter.settled) return
          waiter.settled = true
          cleanup()
          resolve(value)
        }
        waiter.reject = (error) => {
          if (waiter.settled) return
          waiter.settled = true
          cleanup()
          reject(error)
        }
        trackedEntry.waiters.add(waiter)
        if (signal) {
          if (signal.aborted) {
            onAbort()
            return
          }
          signal.addEventListener?.("abort", onAbort, { once: true })
        }
        if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
          waiter.timer = setTimeout(() => {
            if (waiter.settled) return
            waiter.settled = true
            cleanup()
            // Timeout ends waiting only. Read current facts without writing.
            getRecord(jobID).then(
              (current) => {
                const currentAttempt = current ? latestAttempt(current, trackedEntry.attemptID) : null
                resolve({
                  timedOut: true,
                  facts: progressFacts(trackedEntry, current, trackedEntry.lastInfo),
                  state: currentAttempt?.state ?? "unknown",
                })
              },
              (error) => reject(error),
            )
          }, timeoutMs)
          // NOTE: intentionally ref'd. An unref'd waiter timer would let the
          // event loop drain while an agent is still waiting, stranding the
          // waiter. The timer is always cleared on settle/abort/dispose.
        }
        // Settle may have persisted terminal state after our first read but
        // before this waiter registered. Re-read once; resolve immediately
        // instead of parking on a detached entry forever.
        getRecord(jobID).then(
          (current) => {
            if (waiter.settled) return
            const currentAttempt = current ? latestAttempt(current, trackedEntry.attemptID) : null
            if (currentAttempt && !NONTERMINAL.has(currentAttempt.state)) {
              waiter.settled = true
              cleanup()
              resolve({ timedOut: false, facts: progressFacts(trackedEntry, current, trackedEntry.lastInfo) })
            }
          },
          () => {},
        )
      })
    })
  }

  function dispose(reason = "tracker disposed") {
    const error = new Error(`active tracker: ${reason}`)
    error.code = "ETRACKERDISPOSED"
    for (const entry of [...tracked.values()]) {
      failWaiters(entry, error)
      tracked.delete(entry.jobID)
    }
  }

  return {
    track,
    adopt,
    untrack,
    beginRead,
    noteTerminal,
    noteReadable,
    assessUnreadable,
    settleFromShellInfo,
    handleShellEvent,
    pollActive,
    wait,
    dispose,
    progressFacts: async (jobID) => {
      const entry = tracked.get(jobID)
      if (!entry) return null
      const record = await getRecord(jobID)
      return progressFacts(entry, record, entry.lastInfo)
    },
    get trackedSize() {
      return tracked.size
    },
    get trackedIDs() {
      return [...tracked.keys()]
    },
  }
}
