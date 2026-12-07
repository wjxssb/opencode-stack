import { realpathSync } from "node:fs"
import { isAbsolute } from "node:path"
import { Cause, Effect, Schema, Stream } from "effect"
import { discover, headers, hostInfo } from "./host-contract.js"
import { createControlState } from "./control-state.js"
import { procIdentity, isHostDescendant, createActiveTracker, processLiveness, resolveWaitTimeout, WAIT_MAX_TIMEOUT_MS } from "./active-tracker.js"
import { acquireLocationLease, acquireRun, closeLocationLease, releaseRun, runDurable, registerLocationRetirement } from "./location-lease.js"
import { beginSupervisorContext, appendSupervisorContext } from "./context-delivery.js"
import { NATIVE_SHELL_ID, waitNativeShell } from "./native-shell-wait.js"
import { boundedRead } from "./bounded-read.js"
import { createOutputView, describeUnseen, HOST_TOOL_OUTPUT_MAX_BYTES } from "./output-view.js"
import { attachFreshNativeOutputSeal } from "./output-receipt.js"
const cleanupDeadlineMs = 2_000
const activePollMs = 1_000
const cleanupPollMs = 40
const apiTimeoutMs = 2_000
const contextPageSize = 50
const contextMaxActiveJobs = 4

function normalizedError(error) {
  return error instanceof Error ? error : new Error(String(error))
}

function errorText(error) {
  if (error && typeof error === "object" && typeof error.code === "string")
    return `${error.code}: ${error.message ?? String(error)}`
  return error instanceof Error ? error.message : String(error)
}

function requireLocalLinuxLocation(directory) {
  if (process.platform !== "linux") throw new Error("supervised process execution requires a local Linux host")
  if (typeof directory !== "string" || !isAbsolute(directory))
    throw new Error("supervised process execution requires an absolute local location")
  realpathSync(directory)
}

async function ownEndpoint() {
  const endpoint = await discover()
  if (!endpoint) throw new Error("the public service discovery API found no healthy host")
  const body = await hostInfo(endpoint, apiTimeoutMs)
  if (body?.pid !== process.pid) throw new Error("public host health PID does not match this plugin process")
  return endpoint
}

function scopedURL(endpoint, location, path) {
  const url = new URL(path, endpoint.url)
  url.searchParams.set("location[directory]", location.directory)
  return url
}

async function shellInfo(endpoint, location, shellID, signal = null) {
  return boundedRead(async (readSignal) => {
    const response = await fetch(scopedURL(endpoint, location, `/api/shell/${encodeURIComponent(shellID)}`), {
      headers: headers(endpoint), signal: readSignal,
    })
    if (!response.ok) throw new Error(`public shell.get returned HTTP ${response.status}`)
    const body = await response.json()
    const info = body?.data ?? body
    if (info?.id !== shellID) throw new Error("public shell.get returned a different shell ID")
    return info
  }, { timeoutMs: apiTimeoutMs, signal, timeoutCode: "EREADTIMEOUT" })
}

async function removeShell(endpoint, location, shellID) {
  const response = await fetch(scopedURL(endpoint, location, `/api/shell/${encodeURIComponent(shellID)}`), {
    method: "DELETE",
    headers: headers(endpoint),
    signal: AbortSignal.timeout(apiTimeoutMs),
  })
  return { status: response.status, ok: response.status === 204 || response.status === 404 }
}

async function waitForCapturedProcess(pid, startTicks, hostChildVerified) {
  if (!hostChildVerified || typeof startTicks !== "string" || startTicks.length === 0) {
    return { confirmed: false, hostChildVerified, final: procIdentity(pid), reason: "local-process-identity-unverified" }
  }

  const deadline = Date.now() + cleanupDeadlineMs
  while (true) {
    const current = procIdentity(pid)
    // Same four-state verdict as active tracking and silent-death promotion.
    const liveness = processLiveness({ pid, startTicks, identity: current })
    if (liveness.state === "dead_pid" || liveness.state === "procstart_mismatch" || liveness.state === "zombie")
      return { confirmed: true, hostChildVerified, final: current, reason: liveness.reason }
    if (liveness.state === "unverified" || Date.now() >= deadline)
      return { confirmed: false, hostChildVerified, final: current, reason: current.reason ?? "cleanup-deadline" }
    await new Promise((resolve) => setTimeout(resolve, cleanupPollMs))
  }
}

async function cleanupExactShell(endpoint, location, shellID, initialInfo) {
  let info = initialInfo
  let infoError = null
  if (!info) {
    try {
      info = await shellInfo(endpoint, location, shellID)
    } catch (error) {
      infoError = errorText(error)
    }
  }

  const pid = Number.isSafeInteger(info?.pid) ? info.pid : null
  const before = pid === null ? { kind: "unknown", reason: "shell-info-has-no-pid" } : procIdentity(pid)
  const hostChildVerified =
    pid !== null &&
    before.kind === "present" &&
    process.platform === "linux" &&
    isHostDescendant(pid, process.pid)
  const startTicks = hostChildVerified && typeof before.startTicks === "string" ? before.startTicks : null
  const removal = await removeShell(endpoint, location, shellID).catch((error) => ({
    status: null,
    ok: false,
    error: errorText(error),
  }))
  let processEvidence = { confirmed: false, hostChildVerified, final: before, reason: "local-process-identity-unverified" }
  if (pid !== null && startTicks !== null && removal.ok)
    processEvidence = await waitForCapturedProcess(pid, startTicks, hostChildVerified)

  return {
    shellID,
    shellInfo: info ? { status: info.status, pid } : null,
    shellInfoError: infoError,
    removal,
    process: processEvidence,
  }
}

function statePromise(storageEffectApi) {
  return {
    get: (key) => Effect.runPromise(storageEffectApi.get(key)),
    set: (key, value) => Effect.runPromise(storageEffectApi.set(key, value)),
    scan: (options) => Effect.runPromise(storageEffectApi.scan(options)),
  }
}

function promiseEffect(run) {
  return Effect.tryPromise({ try: run, catch: normalizedError })
}

function terminalEvent(jobID, attemptID) {
  return { id: `${jobID}:${attemptID}:terminal`, deliveryState: "not_attempted" }
}

function resultWithFacts(result, facts) {
  const note = `Supervisor job_id=${facts.jobID} attempt_id=${facts.attemptID} state=${facts.state} native_shell_id=${facts.shellID ?? "unknown"}`
  let content
  if (typeof result.content === "string") content = `${result.content}\n\n${note}`
  else content = [...(Array.isArray(result.content) ? result.content : []), { type: "text", text: note }]
  return {
    ...result,
    content,
    metadata: {
      ...(result.metadata ?? {}),
      supervisor: facts,
    },
  }
}

function latestAttempt(job, attemptID) {
  return job.attempts.find((attempt) => attempt.attemptID === attemptID)
}

async function reloadAfterUncertainWrite(controller, jobID) {
  try {
    return { record: await controller.get(jobID), error: null }
  } catch (error) {
    return { record: undefined, error: errorText(error) }
  }
}

export function createNativeShellSupervisor({ storageForContext = (context) => context.storage, observe, contextDelivery, contextDataModels } = {}) {
  return {
    id: "opencode-supervisor-task-003b",
    effect(context) {
      return Effect.gen(function* () {
        const location = context.location
        const delivery = {
          contextDelivery: contextDelivery ?? context.options?.contextDelivery,
          contextDataModels: contextDataModels ?? context.options?.contextDataModels,
        }
        const directory = location?.directory
        requireLocalLinuxLocation(directory)
        const pluginEndpoint = yield* promiseEffect(ownEndpoint)
        const outputView = createOutputView()
        // Appends what the command printed since this session last looked: a synchronous, size-bounded read of the
        // host's capture file, so the wait still ends on its deadline. A read failure is reported and never changes
        // the wait's facts.
        const withUnseenOutput = (result, { sessionID, shellID, limit, file }) => {
          if (typeof shellID !== "string" || !NATIVE_SHELL_ID.test(shellID) || typeof file !== "string" || !file) return result
          let view
          try { view = outputView.unseen({ sessionID, shellID, file, limit }) }
          catch (error) { view = { error: String(error?.code ?? error?.message ?? error).slice(0, 160) } }
          const section = describeUnseen(view, { file })
          if (!section) return result
          const [first, ...rest] = result.content
          return {
            ...result,
            content: [{ ...first, text: `${first.text}\n\n${section}` }, ...rest],
            metadata: { ...result.metadata, supervisor: { ...result.metadata?.supervisor,
              ...(!result.metadata?.outputReceipt && (view.error || view.skipped > 0)
                ? { outputSealGap: result.metadata?.supervisor?.outputSealGap ?? "OUTPUT_SEAL_HIDDEN_OUTPUT" } : {}),
              output: view.error ? { error: view.error } : { from: view.from, cursor: view.cursor, size: view.size, skipped: view.skipped } } },
          }
        }

        const locationKey = realpathSync(directory)
        if (location?.workspaceID !== undefined)
          return yield* Effect.die(new Error("workspace-backed locations are unsupported for local process identity checks"))
        const ownerLocation = Object.fromEntries(Object.entries(location).filter(([, value]) => value !== undefined))
        let lease
        try {
          lease = acquireLocationLease(locationKey)
        } catch (error) {
          return yield* Effect.die(error)
        }
        const controllers = new Map()
        yield* Effect.addFinalizer(() =>
          Effect.sync(() => {
            closeLocationLease(lease)
          }),
        )

        const storageApi = storageForContext(context)
        if (!storageApi || typeof storageApi.get !== "function" || typeof storageApi.set !== "function" || typeof storageApi.scan !== "function")
          return yield* Effect.die(new Error("Supervisor requires the public plugin KV get/set/scan API"))

        function controllerFor(sessionID) {
          let controller = controllers.get(sessionID)
          if (!controller) {
            controller = createControlState({
              storage: statePromise(storageApi),
              owner: { sessionID, location: ownerLocation },
            })
            controllers.set(sessionID, controller)
          }
          return controller
        }

        const trackerSessionHint = new Map()
        // Layer 1 — active lifecycle tracking. One tracker per location lease,
        // same control-state authority as Layer-2 reconciliation. The tracker
        // holds no second state format: every terminal write goes through the
        // owning session controller with expectedRevision.
        const tracker = createActiveTracker({
          getRecord: async (jobID) => {
            // Records are session-owned; find the owning controller by scan.
            // Tracked entries remember their session, prefer it first.
            const entrySession = trackerSessionHint.get(jobID)
            if (entrySession) {
              try {
                return await controllerFor(entrySession).get(jobID)
              } catch {}
            }
            for (const controller of controllers.values()) {
              try {
                return await controller.get(jobID)
              } catch {}
            }
            throw new Error(`active tracker: job record not found: ${jobID}`)
          },
          transition: async (jobID, attemptID, input) => {
            const entrySession = trackerSessionHint.get(jobID)
            const hinted = entrySession ? controllerFor(entrySession) : null
            const targets = [...controllers.values()]
            if (hinted && !targets.includes(hinted)) targets.unshift(hinted)
            let lastError = null
            for (const controller of targets) {
              try {
                return await controller.transition(jobID, attemptID, input)
              } catch (error) {
                lastError = error
                const message = errorText(error)
                if (/OWNER_MISMATCH|NOT_FOUND|ATTEMPT_NOT_FOUND/.test(message)) continue
                throw error
              }
            }
            throw lastError ?? new Error(`active tracker: no owning controller for ${jobID}`)
          },
          fetchShellInfo: (shellID, signal) => shellInfo(pluginEndpoint, location, shellID, signal),
          onObserve: (record) => {
            if (observe) {
              try {
                observe({ ...record, location })
              } catch {}
            }
          },
        })
        yield* Effect.addFinalizer(() =>
          Effect.sync(() => {
            tracker.dispose("supervisor scope closed")
          }),
        )

        // Authoritative wake path: shell.exited / shell.deleted are server
        // events visible on the plugin event stream. Subscribe-first, then
        // read back the retained handle (event alone can race completion).
        // Best-effort: if the host hides events, the bounded poller below
        // plus Layer-2 reconciliation remain the fallback.
        yield* Effect.ignore(Effect.gen(function* () {
          const stream = context?.event?.subscribe?.()
          if (!stream || typeof stream.pipe !== "function") return
          yield* stream.pipe(
            Stream.filter((event) => event?.type === "shell.exited" || event?.type === "shell.deleted"),
            Stream.runForEach((event) =>
              promiseEffect(() => runDurable(lease, () => tracker.handleShellEvent(event)).then(() => undefined)).pipe(
                Effect.catchAll(() => Effect.void),
              ),
            ),
            Effect.forkScoped,
          )
        }))

        // Fallback sweep over tracked active jobs only (never full history).
        // Single 1s timer per location; no-op while nothing is tracked.
        const activePoller = setInterval(() => {
          if (tracker.trackedSize === 0) return
          void runDurable(lease, () => tracker.pollActive()).catch(() => {})
        }, activePollMs)
        activePoller.unref?.()
        registerLocationRetirement(lease, {
          isIdle: () => tracker.trackedSize === 0,
          retire: () => {
            closeLocationLease(lease)
            clearInterval(activePoller)
            tracker.dispose("idle supervisor generation replaced")
          },
        })
        yield* Effect.addFinalizer(() =>
          Effect.sync(() => {
            clearInterval(activePoller)
          }),
        )

        const contextText = (event, text, state) => {
          appendSupervisorContext(event, text, delivery, state)
        }

        async function reconcileBackgroundSession(sessionID) {
          const controller = controllerFor(sessionID)
          const page = await controller.list({ limit: contextPageSize })
          const candidates = page.entries.flatMap((job) => {
            const attempt = job.attempts.find((item) => item.attemptID === job.currentAttemptID)
            return attempt && (attempt.state === "starting" || attempt.state === "running")
              ? [{ job, attempt }]
              : []
          })
          const selected = candidates.slice(0, contextMaxActiveJobs)
          const shellCounts = new Map()
          for (const { attempt } of candidates) {
            const handle = attempt.facts.handle
            if (handle?.kind === "native-shell" && typeof handle.id === "string")
              shellCounts.set(handle.id, (shellCounts.get(handle.id) ?? 0) + 1)
          }

          const summaries = await Promise.all(selected.map(async ({ job, attempt }) => {
            const controllerForSession = controller
            const handle = attempt.facts.handle?.kind === "native-shell" && typeof attempt.facts.handle.id === "string"
              ? attempt.facts.handle
              : null
            let nativeStatus = "unverified"
            let readToken = null
            let nativeExit = null
            let diagnostic = null
            try {
              if (!handle) {
                diagnostic = "context-missing-native-shell-handle"
                const record = await controllerForSession.get(job.jobID)
                const persisted = record?.attempts.find((item) => item.attemptID === attempt.attemptID)
                if (!persisted) throw new Error("persisted attempt readback is missing")
                return {
                  jobID: job.jobID,
                  attemptID: attempt.attemptID,
                  shellID: null,
                  nativeStatus,
                  nativeExit,
                  state: persisted.state,
                  exitCode: persisted.facts.exitCode,
                  revision: record.revision,
                  terminalDelivery: persisted.terminalEvent?.deliveryState ?? null,
                  record,
                  diagnostic,
                  readbackConfirmed: true,
                }
              } else if ((shellCounts.get(handle.id) ?? 0) !== 1) {
                diagnostic = "context-ambiguous-native-shell-handle"
              } else {
                // Adopt running work this plugin generation did not launch
                // (reload/restart) so the 1s active sweep and the silent-death
                // path below both see its durable (pid, startTicks).
                if (!trackerSessionHint.has(job.jobID)) trackerSessionHint.set(job.jobID, sessionID)
                tracker.adopt(job, { sessionID })
                readToken = tracker.beginRead()
                const info = await shellInfo(pluginEndpoint, location, handle.id)
                tracker.noteReadable(job.jobID)
                nativeStatus = typeof info.status === "string" ? info.status : "unverified"
                nativeExit = Number.isSafeInteger(info.exit) ? info.exit : null
                if (info.status === "running") {
                  if (attempt.state === "starting") {
                    await controllerForSession.transition(job.jobID, attempt.attemptID, {
                      expectedRevision: job.revision,
                      to: "running",
                      facts: { handle },
                    })
                  }
                } else if (info.status === "exited" && nativeExit !== null) {
                  const state = nativeExit === 0 ? "completed" : "failed"
                  await controllerForSession.transition(job.jobID, attempt.attemptID, {
                    expectedRevision: job.revision,
                    to: state,
                    facts: { exitCode: nativeExit, handle },
                    terminalEvent: terminalEvent(job.jobID, attempt.attemptID),
                  })
                  await tracker.noteTerminal(job.jobID).catch(() => null)
                } else {
                  diagnostic = "context-native-termination-unconfirmed"
                }
              }

              if (diagnostic) {
                await controllerForSession.transition(job.jobID, attempt.attemptID, {
                  expectedRevision: job.revision,
                  to: "unknown",
                  facts: {
                    ...(handle ? { handle } : {}),
                    diagnosticRefs: [diagnostic, ...(["killed", "timeout", "exited"].includes(nativeStatus) ? [`active-tracker:context-readback:${nativeStatus}`] : [])],
                  },
                })
                await tracker.noteTerminal(job.jobID).catch(() => null)
              }

              const record = await controllerForSession.get(job.jobID)
              const persisted = record?.attempts.find((item) => item.attemptID === attempt.attemptID)
              if (!persisted) throw new Error("persisted attempt readback is missing")
              return {
                jobID: job.jobID,
                attemptID: attempt.attemptID,
                shellID: persisted.facts.handle?.id ?? handle?.id ?? null,
                nativeStatus,
                nativeExit,
                state: persisted.state,
                exitCode: persisted.facts.exitCode,
                revision: record.revision,
                terminalDelivery: persisted.terminalEvent?.deliveryState ?? null,
                record,
                diagnostic,
                readbackConfirmed: true,
              }
            } catch (error) {
              // B7: same silent-death assessment as the active tracker path.
              // Only promotes to unknown when the captured (pid, startTicks)
              // identity is conclusively gone; a living or uncaptured PID
              // keeps the current state. Never guesses completed/failed.
              let assessed = null
              try {
                assessed = await tracker.assessUnreadable(job.jobID, error, readToken)
              } catch { assessed = null }
              if (assessed?.promoted) {
                const reread = await controllerForSession.get(job.jobID).catch(() => null)
                const persisted = reread?.attempts.find((item) => item.attemptID === attempt.attemptID)
                return {
                  jobID: job.jobID,
                  attemptID: attempt.attemptID,
                  shellID: persisted?.facts?.handle?.id ?? handle?.id ?? null,
                  nativeStatus: "unavailable",
                  nativeExit: null,
                  state: persisted?.state ?? "unknown",
                  exitCode: persisted?.facts?.exitCode ?? null,
                  revision: reread?.revision ?? null,
                  terminalDelivery: persisted?.terminalEvent?.deliveryState ?? null,
                  record: reread,
                  diagnostic: `shell-unreadable+${assessed.reason}`,
                  readbackConfirmed: true,
                  error: null,
                }
              }
              return {
                jobID: job.jobID,
                attemptID: attempt.attemptID,
                shellID: handle?.id ?? null,
                nativeStatus,
                nativeExit,
                state: "unverified",
                exitCode: null,
                revision: null,
                terminalDelivery: null,
                record: null,
                diagnostic: diagnostic ?? "context-reconciliation-failed",
                readbackConfirmed: false,
                error: errorText(error).slice(0, 512),
              }
            }
          }))

          const incomplete = page.next !== undefined
            || candidates.length > selected.length
            || summaries.some((item) => !item.readbackConfirmed || item.diagnostic !== null)
          const lines = summaries.map((item) =>
            `job_id=${item.jobID} attempt_id=${item.attemptID} persisted_state=${item.state} native_shell_id=${item.shellID ?? "unknown"} native_status=${item.nativeStatus} exit_code=${item.exitCode ?? "unknown"} readback_revision=${item.revision ?? "unknown"} terminal_delivery=${item.terminalDelivery ?? "unknown"}${item.diagnostic ? ` diagnostic=${item.diagnostic}` : ""}${item.error ? ` error=${item.error}` : ""}`,
          )
          const note = lines.length
            ? `Supervisor background reconciliation${incomplete ? " incomplete" : ""}: ${lines.join("; ")}${incomplete ? "; reconciliation was bounded and may be incomplete" : ""}`
            : incomplete
              ? "Supervisor background reconciliation incomplete: more owned records remain beyond the bounded scan."
              : null
          return { summaries, incomplete, note }
        }

        yield* context.session.hook("context", (event) =>
          Effect.gen(function* () {
            beginSupervisorContext(event, delivery)
            const acquired = yield* Effect.exit(Effect.sync(() => acquireRun(lease)))
            if (acquired._tag === "Failure") {
              if (Cause.hasInterrupts(acquired.cause)) return yield* Effect.failCause(acquired.cause)
              contextText(event, `Supervisor background reconciliation incomplete: location lease unavailable (${errorText(Cause.squash(acquired.cause))}).`)
              return
            }
            yield* Effect.gen(function* () {
              const result = yield* Effect.exit(
                promiseEffect(() => runDurable(lease, () => reconcileBackgroundSession(event.sessionID)))
                  .pipe(Effect.timeout(5_000)),
              )
              if (result._tag === "Failure") {
                if (Cause.hasInterrupts(result.cause)) return yield* Effect.failCause(result.cause)
                const error = errorText(Cause.squash(result.cause)).slice(0, 512)
                contextText(event, `Supervisor background reconciliation incomplete: ${error}.`)
                if (observe) yield* Effect.sync(() => observe({ phase: "background_context_error", error }))
                return
              }

              const reconciliation = result.value
              for (const summary of reconciliation.summaries) {
                if (observe) yield* Effect.sync(() => observe({
                  phase: "background_context_readback",
                  jobID: summary.jobID,
                  attemptID: summary.attemptID,
                  shellID: summary.shellID,
                  facts: {
                    state: summary.state,
                    exitCode: summary.exitCode,
                    nativeStatus: summary.nativeStatus,
                    nativeExit: summary.nativeExit,
                    readbackRevision: summary.revision,
                    terminalDelivery: summary.terminalDelivery,
                    readbackConfirmed: summary.readbackConfirmed,
                    diagnostic: summary.diagnostic,
                  },
                  record: summary.record,
                  error: summary.error ?? null,
                }))
              }
              contextText(event, reconciliation.note, {
                status: reconciliation.incomplete ? "incomplete" : "observed",
                incomplete: reconciliation.incomplete,
                scan: { pageSize: contextPageSize, maxActiveJobs: contextMaxActiveJobs },
                jobs: reconciliation.summaries.map(({ record, ...summary }) => summary),
              })
            }).pipe(Effect.ensuring(Effect.sync(() => releaseRun(lease))))
          }),
        )

        yield* context.tool.transform((editor) => {
          const native = editor.get("shell")
          if (!native) throw new Error("native shell tool is unavailable")
          const nativeExecute = native.execute
          const nativeInputDocument = Schema.toJsonSchemaDocument(native.input)
          const nativeInputSchema = {
            ...nativeInputDocument.schema,
            ...(Object.keys(nativeInputDocument.definitions ?? {}).length === 0
              ? {}
              : { $defs: { ...(nativeInputDocument.schema.$defs ?? {}), ...nativeInputDocument.definitions } }),
          }
          if (nativeInputSchema.type !== "object" || !nativeInputSchema.properties || typeof nativeInputSchema.properties !== "object")
            throw new Error("native shell public JSON Schema conversion did not produce an object input schema")
          const supervisorSchema = {
            type: "object",
            description: "Select durable process tracking while preserving native shell authorization.",
            properties: {
              template: {
                type: "string",
                enum: ["process"],
                description: "Select the native shell process supervision template for its foreground or background mode.",
              },
              job_id: {
                type: "string",
                description: "Reuse a failed job ID for one new attempt after reviewing its failure. Never reuse a running or unknown job.",
              },
            },
            required: ["template"],
            additionalProperties: false,
          }
          editor.update("shell", (tool) => {
            tool.input = {
              ...nativeInputSchema,
              properties: {
                ...nativeInputSchema.properties,
                supervisor: supervisorSchema,
              },
            }
            tool.description = `${tool.description} Optional supervisor control tracks foreground or explicitly background work durably while preserving native shell authorization. For durable background work: start with supervisor {template process}, then wait with the supervisor_wait tool instead of sleep/ps polling; inspect the wait result, then decide retry/cancel. A finite local or SSH monitor must set the native shell timeout as its command deadline; supervisor_wait.timeout only bounds one wait. SSH completion reports the local SSH channel, not proof that detached remote work stopped. Output silence alone does not establish a hang. Prefer a captured PID/start identity or completion sentinel to broad pgrep -f checks, which may match the monitor itself. Avoid a final tail pipeline while monitoring: it buffers live output and can hide failure; native shell already retains/truncates output. For noninteractive SSH use BatchMode, connection/keepalive limits, and an explicit remote command deadline where needed; ConnectTimeout bounds connection setup only.`
            tool.execute = (input, toolContext) => {
              if (input?.supervisor === undefined) return nativeExecute(input, toolContext)
              return Effect.gen(function* () {
                yield* Effect.sync(() => acquireRun(lease))
                return yield* Effect.gen(function* () {
                if (input.supervisor?.template !== "process")
                  return yield* Effect.fail(new Error("unsupported Supervisor template"))
                const endpoint = yield* promiseEffect(ownEndpoint)
                const controller = controllerFor(toolContext.sessionID)
                const sourceCall = {
                  sessionID: toolContext.sessionID,
                  agent: toolContext.agent,
                  messageID: toolContext.messageID,
                  callID: toolContext.id,
                }
                let prelaunchJobID
                let prelaunchAttemptID
                const admission = yield* Effect.exit(promiseEffect(() => runDurable(lease, async () => {
                  let job
                  if (input.supervisor.job_id === undefined) {
                    job = await controller.create({
                      template: { id: "process", version: "1" },
                      sourceCall,
                    })
                  } else {
                    const existing = await controller.get(input.supervisor.job_id)
                    const previous = existing.attempts.at(-1)
                    if (previous?.state !== "failed") throw new Error(`job ${existing.jobID} is not a failed job eligible for this retry`)
                    job = await controller.newAttempt(existing.jobID, { expectedRevision: existing.revision })
                  }
                  const attempt = job.attempts.at(-1)
                  prelaunchJobID = job.jobID
                  prelaunchAttemptID = attempt.attemptID
                  try {
                    job = await controller.transition(job.jobID, attempt.attemptID, {
                      expectedRevision: job.revision,
                      to: "starting",
                    })
                  } catch (error) {
                    const reload = await reloadAfterUncertainWrite(controller, job.jobID)
                    const current = reload.record
                    const currentAttempt = current && latestAttempt(current, attempt.attemptID)
                    let recoveryError = reload.error ? `state_read=${reload.error}` : null
                    if (current && ["created", "starting"].includes(currentAttempt?.state)) {
                      try {
                        await controller.transition(job.jobID, attempt.attemptID, {
                          expectedRevision: current.revision,
                          to: "unknown",
                          facts: { diagnosticRefs: ["prelaunch-start-write-uncertain"] },
                        })
                      } catch (recoveryWriteError) {
                        recoveryError = `state_write=${errorText(recoveryWriteError)}`
                      }
                    }
                    throw new Error(`${errorText(error)}${recoveryError ? `; recovery=${recoveryError}` : ""}`)
                  }
                  return { job, attempt }
                })))
                if (admission._tag === "Failure") {
                  const why = errorText(Cause.squash(admission.cause))
                  return yield* Effect.fail(new Error(`Supervisor prelaunch admission failed; no native shell call was started${prelaunchJobID ? `; job_id=${prelaunchJobID}; attempt_id=${prelaunchAttemptID}` : ""}: ${why}`))
                }
                let { job } = admission.value
                const { attempt } = admission.value
                trackerSessionHint.set(job.jobID, toolContext.sessionID)

                if (observe) yield* Effect.sync(() => observe({
                  phase: "starting_persisted",
                  owner: { sessionID: toolContext.sessionID, location },
                  sourceCall,
                  job,
                  attemptID: attempt.attemptID,
                }))

                let shellID
                let spawnedInfo
                let processPid = null
                let processStartTicks = null
                const cleanupAndMarkUnknown = async (causeMessage) => {
                  const cleanup = shellID === undefined
                    ? { shellID: null, removal: null, process: { confirmed: false, reason: "no-native-shell-id" } }
                    : await cleanupExactShell(endpoint, location, shellID, spawnedInfo)
                  const reload = await reloadAfterUncertainWrite(controller, job.jobID)
                  let observed = reload.record
                  if (reload.error) cleanup.stateReadError = reload.error
                  if (observed) {
                    let current = latestAttempt(observed, attempt.attemptID)
                    if (current && ["starting", "running"].includes(current.state)) {
                      try {
                        observed = await controller.transition(job.jobID, attempt.attemptID, {
                          expectedRevision: observed.revision,
                          to: "unknown",
                          facts: {
                            ...(shellID === undefined ? {} : { handle: { kind: "native-shell", id: shellID } }),
                            diagnosticRefs: [`progress-cleanup:${cleanup.process?.confirmed ? "confirmed" : "uncertain"}`],
                          },
                        })
                        current = latestAttempt(observed, attempt.attemptID)
                      } catch (error) {
                        cleanup.recordWriteError = errorText(error)
                      }
                    }
                  }
                  if (observe) observe({
                    phase: "progress_cleanup",
                    jobID: job.jobID,
                    attemptID: attempt.attemptID,
                    shellID: shellID ?? null,
                    processPid,
                    processStartTicks,
                    cleanup,
                    record: observed ?? null,
                    error: causeMessage,
                  })
                  try {
                    trackerSessionHint.set(job.jobID, toolContext.sessionID)
                    await tracker.noteTerminal(job.jobID)
                  } catch {}
                  const certainty = cleanup.process?.confirmed ? "confirmed" : "uncertain"
                  return new Error(`Supervisor progress failed; exact-shell cleanup=${certainty}; job_id=${job.jobID}; attempt_id=${attempt.attemptID}; shell_id=${shellID ?? "unknown"}; cause=${causeMessage}${cleanup.stateReadError ? `; state_read=${cleanup.stateReadError}` : ""}${cleanup.recordWriteError ? `; state_write=${cleanup.recordWriteError}` : ""}`)
                }

                const progress = (update) => {
                  if (typeof update?.shellID !== "string") return toolContext.progress(update)
                  shellID = update.shellID
                  const progressEffect = Effect.gen(function* () {
                    spawnedInfo = yield* promiseEffect(() => shellInfo(endpoint, location, shellID))
                    if (Number.isSafeInteger(spawnedInfo.pid)) {
                      const identity = procIdentity(spawnedInfo.pid)
                      if (identity.kind === "present" && isHostDescendant(spawnedInfo.pid, process.pid)) {
                        processPid = identity.pid
                        processStartTicks = identity.startTicks
                      }
                    }
                    // Persist the captured identity with the handle so a later
                    // plugin generation can still prove silent death after a
                    // reload instead of degrading to no-captured-pid.
                    const processFact = processPid !== null && typeof processStartTicks === "string"
                      ? { process: { pid: processPid, startTicks: processStartTicks } }
                      : {}
                    const observed = yield* promiseEffect(() => runDurable(lease, () => controller.transition(job.jobID, attempt.attemptID, {
                      expectedRevision: job.revision,
                      to: "running",
                      facts: { handle: { kind: "native-shell", id: shellID }, ...processFact },
                    })))
                    job = observed
                    trackerSessionHint.set(job.jobID, toolContext.sessionID)
                    yield* Effect.sync(() => tracker.track({
                      jobID: job.jobID,
                      attemptID: attempt.attemptID,
                      shellID,
                      sessionID: toolContext.sessionID,
                      revision: observed.revision,
                      pid: processPid,
                      startTicks: processStartTicks,
                    }))
                    if (observe) yield* Effect.sync(() => observe({
                      phase: "running_persisted",
                      jobID: job.jobID,
                      attemptID: attempt.attemptID,
                      shellID,
                      shell: spawnedInfo,
                      processPid,
                      processStartTicks,
                      job,
                    }))
                    yield* toolContext.progress(update)
                  })
                  return progressEffect.pipe(
                    Effect.catchCause((cause) => {
                      if (Cause.hasInterrupts(cause)) return Effect.failCause(cause)
                      return Effect.gen(function* () {
                        const recovery = yield* Effect.exit(promiseEffect(() => runDurable(
                          lease,
                          () => cleanupAndMarkUnknown(errorText(Cause.squash(cause))),
                        )))
                        if (recovery._tag === "Failure" && observe) yield* Effect.sync(() => observe({
                          phase: "progress_cleanup_failure",
                          jobID: job.jobID,
                          attemptID: attempt.attemptID,
                          shellID: shellID ?? null,
                          error: errorText(Cause.squash(recovery.cause)),
                        }))
                        if (Cause.hasDies(cause) || Cause.hasInterrupts(cause))
                          return yield* Effect.failCause(cause)
                        const failure = recovery._tag === "Success"
                          ? recovery.value
                          : new Error(`Supervisor progress failed; job_id=${job.jobID}; attempt_id=${attempt.attemptID}; shell_id=${shellID ?? "unknown"}; cleanup=failed; cause=${errorText(Cause.squash(cause))}; cleanup_error=${errorText(Cause.squash(recovery.cause))}`)
                        return yield* Effect.fail(failure)
                      })
                    }),
                    Effect.onInterrupt(() =>
                      promiseEffect(() =>
                        runDurable(lease, () => cleanupAndMarkUnknown("native progress interrupted before Job start")),
                      ).pipe(Effect.ignore),
                    ),
                  )
                }

                const { supervisor: _supervisor, ...nativeInput } = input
                const nativeContext = { ...toolContext, progress }
                if (observe) yield* Effect.sync(() => observe({
                  phase: "native_dispatch",
                  sourceCall,
                  jobID: job.jobID,
                  attemptID: attempt.attemptID,
                  native_input: Object.fromEntries(Object.entries(nativeInput).map(([key, value]) => [
                    key,
                    typeof value === "symbol" ? { type: "symbol", description: value.description ?? null } : value,
                  ])),
                  native_input_types: Object.fromEntries(Object.entries(nativeInput).map(([key, value]) => [key, typeof value])),
                }))
                const nativeExit = yield* Effect.exit(nativeExecute(nativeInput, nativeContext).pipe(
                  Effect.onInterrupt(() =>
                    promiseEffect(() =>
                      runDurable(lease, () => cleanupAndMarkUnknown("native shell execution interrupted")),
                    ).pipe(Effect.ignore),
                  ),
                ))
                if (nativeExit._tag === "Failure") {
                  const cause = nativeExit.cause
                  if (Cause.hasInterrupts(cause)) return yield* Effect.failCause(cause)
                  const nativeError = Cause.squash(cause)
                  const underlyingError = nativeError && typeof nativeError === "object"
                    && nativeError.error && typeof nativeError.error === "object"
                    ? nativeError.error
                    : null
                  const diagnosticError = underlyingError ?? nativeError
                  const boundedString = (value) => typeof value === "string" ? value.slice(0, 2048) : null
                  const diagnosticResources = Array.isArray(diagnosticError?.resources)
                    && diagnosticError.resources.every((item) => typeof item === "string")
                    ? diagnosticError.resources.slice(0, 16).map((item) => item.slice(0, 2048))
                    : null
                  let nativeCleanup = null
                  let stateRecord = null
                  let stateFailure = null
                  if (observe) yield* Effect.sync(() => observe({
                    phase: "native_execution_error",
                    sourceCall,
                    jobID: job.jobID,
                    attemptID: attempt.attemptID,
                    shellID: shellID ?? null,
                    native_input_types: Object.fromEntries(Object.entries(nativeInput).map(([key, value]) => [key, typeof value])),
                    error: {
                      name: boundedString(nativeError?.name ?? typeof nativeError),
                      tag: boundedString(nativeError?._tag ?? null),
                      message: boundedString(errorText(nativeError)),
                      underlying: underlyingError ? {
                        name: boundedString(underlyingError?.name ?? typeof underlyingError),
                        tag: boundedString(underlyingError?._tag ?? null),
                        message: boundedString(errorText(underlyingError)),
                        permission: boundedString(diagnosticError?.permission),
                        resources: diagnosticResources,
                        reason: boundedString(diagnosticError?.reason),
                      } : null,
                      permission: boundedString(diagnosticError?.permission),
                      resources: diagnosticResources,
                      reason: boundedString(diagnosticError?.reason),
                      stack: nativeError instanceof Error ? boundedString(nativeError.stack ?? null) : null,
                    },
                    cause_has_dies: Cause.hasDies(cause),
                    cause_has_interrupts: Cause.hasInterrupts(cause),
                  }))
                  if (shellID !== undefined) {
                    const cleanupExit = yield* Effect.exit(promiseEffect(() => runDurable(lease, async () => {
                      const reload = await reloadAfterUncertainWrite(controller, job.jobID)
                      if (reload.error) throw new Error(`state reload failed: ${reload.error}`)
                      const current = reload.record
                      const state = current && latestAttempt(current, attempt.attemptID)?.state
                      if (current && ["starting", "running"].includes(state)) {
                        const cleanup = await cleanupExactShell(endpoint, location, shellID, spawnedInfo)
                        await controller.transition(job.jobID, attempt.attemptID, {
                          expectedRevision: current.revision,
                          to: "unknown",
                          facts: { handle: { kind: "native-shell", id: shellID }, diagnosticRefs: [`native-error-cleanup:${cleanup.process.confirmed ? "confirmed" : "uncertain"}`] },
                        })
                        return { cleanup, record: await controller.get(job.jobID) }
                      }
                      return { cleanup: null, record: current ?? null }
                    })))
                    if (cleanupExit._tag === "Success") {
                      nativeCleanup = cleanupExit.value.cleanup
                      stateRecord = cleanupExit.value.record
                      if (observe) yield* Effect.sync(() => observe({ phase: "native_error_cleanup", jobID: job.jobID, attemptID: attempt.attemptID, shellID, cleanup: nativeCleanup, record: stateRecord }))
                    } else {
                      stateFailure = errorText(Cause.squash(cleanupExit.cause))
                      if (observe) yield* Effect.sync(() => observe({
                        phase: "native_error_cleanup_failure",
                        jobID: job.jobID,
                        attemptID: attempt.attemptID,
                        shellID,
                        error: stateFailure,
                      }))
                    }
                  } else {
                    const uncertainWrite = yield* Effect.exit(promiseEffect(() => runDurable(lease, async () => {
                      const reload = await reloadAfterUncertainWrite(controller, job.jobID)
                      if (reload.error) throw new Error(`state reload failed: ${reload.error}`)
                      const current = reload.record
                      if (!current) return null
                      const state = latestAttempt(current, attempt.attemptID)?.state
                      if (["starting", "running"].includes(state)) {
                        await controller.transition(job.jobID, attempt.attemptID, {
                          expectedRevision: current.revision,
                          to: "unknown",
                          facts: { diagnosticRefs: ["native-error-without-shell-handle"] },
                        })
                        return await controller.get(job.jobID)
                      }
                      return current
                    })))
                    if (uncertainWrite._tag === "Success") {
                      stateRecord = uncertainWrite.value
                      if (observe) yield* Effect.sync(() => observe({ phase: "native_error_state", jobID: job.jobID, attemptID: attempt.attemptID, record: stateRecord }))
                    } else {
                      stateFailure = errorText(Cause.squash(uncertainWrite.cause))
                    }
                    if (uncertainWrite._tag === "Failure" && observe)
                      yield* Effect.sync(() => observe({
                        phase: "native_error_state_failure",
                        jobID: job.jobID,
                        attemptID: attempt.attemptID,
                        error: stateFailure,
                      }))
                  }
                  if (Cause.hasDies(cause)) return yield* Effect.failCause(cause)
                  yield* promiseEffect(() => runDurable(lease, () => tracker.noteTerminal(job.jobID)).catch(() => null))
                  const state = stateRecord && latestAttempt(stateRecord, attempt.attemptID)?.state
                  const cleanupCertainty = nativeCleanup?.process?.confirmed === true
                    ? "confirmed"
                    : shellID === undefined
                      ? "no-handle-unknown"
                      : "uncertain"
                  const supervisorError = new Error(`Supervisor native shell failed; job_id=${job.jobID}; attempt_id=${attempt.attemptID}; shell_id=${shellID ?? "unknown"}; state=${state ?? "unknown"}; cleanup=${cleanupCertainty}; cause=${errorText(nativeError)}${stateFailure ? `; state_cleanup_error=${stateFailure}` : ""}`)
                  return yield* Effect.fail(supervisorError)
                }
                const result = nativeExit.value

                const output = result?.output
                const exitCode = Number.isSafeInteger(output?.exit) ? output.exit : null
                let state = "unknown"
                let finalJob = yield* promiseEffect(() => runDurable(lease, () => controller.get(job.jobID)))
                const currentAttempt = finalJob && latestAttempt(finalJob, attempt.attemptID)
                if (output?.status === "running") {
                  state = currentAttempt?.state ?? "running"
                } else if (output?.timeout === true) {
                  state = "unknown"
                  if (currentAttempt && currentAttempt.state === "running") {
                    finalJob = yield* promiseEffect(() => runDurable(lease, () => controller.transition(job.jobID, attempt.attemptID, {
                      expectedRevision: finalJob.revision,
                      to: "unknown",
                      facts: {
                        ...(shellID === undefined ? {} : { handle: { kind: "native-shell", id: shellID } }),
                        diagnosticRefs: ["native-timeout-termination-unverified"],
                      },
                    })))
                  }
                } else if (exitCode !== null) {
                  state = exitCode === 0 ? "completed" : "failed"
                  const terminalWrite = yield* Effect.exit(promiseEffect(() => runDurable(lease, () => controller.transition(job.jobID, attempt.attemptID, {
                      expectedRevision: finalJob?.revision ?? job.revision,
                      to: state,
                      facts: {
                        exitCode,
                        ...(shellID === undefined ? {} : { handle: { kind: "native-shell", id: shellID } }),
                      },
                      terminalEvent: terminalEvent(job.jobID, attempt.attemptID),
                    }))))
                  if (terminalWrite._tag === "Success") finalJob = terminalWrite.value
                  else {
                    const error = Cause.squash(terminalWrite.cause)
                    const persistedRead = yield* Effect.exit(promiseEffect(() => runDurable(lease, () => controller.get(job.jobID))))
                    if (persistedRead._tag === "Failure") {
                      const reloadError = errorText(Cause.squash(persistedRead.cause))
                      return yield* Effect.fail(new Error(`native shell exited ${exitCode}, but Supervisor terminal-write verification also failed for job_id=${job.jobID} attempt_id=${attempt.attemptID}: terminal_write=${errorText(error)}; reload=${reloadError}`))
                    }
                    const persisted = persistedRead.value
                    const actualState = persisted && latestAttempt(persisted, attempt.attemptID)?.state
                    if (actualState === state) finalJob = persisted
                    else {
                      if (persisted && ["starting", "running"].includes(actualState)) {
                        const unknownWrite = yield* Effect.exit(promiseEffect(() => runDurable(lease, () => controller.transition(job.jobID, attempt.attemptID, {
                          expectedRevision: persisted.revision,
                          to: "unknown",
                          facts: {
                            ...(shellID === undefined ? {} : { handle: { kind: "native-shell", id: shellID } }),
                            diagnosticRefs: [`terminal-write-uncertain:${exitCode}`],
                          },
                        }))))
                        if (unknownWrite._tag === "Success") finalJob = unknownWrite.value
                      }
                      return yield* Effect.fail(new Error(`native shell exited ${exitCode}, but Supervisor terminal persistence is uncertain for job_id=${job.jobID} attempt_id=${attempt.attemptID}: ${errorText(error)}`))
                    }
                  }
                } else if (currentAttempt && ["starting", "running"].includes(currentAttempt.state)) {
                  const unknownWrite = yield* Effect.exit(promiseEffect(() => runDurable(lease, () => controller.transition(job.jobID, attempt.attemptID, {
                    expectedRevision: finalJob.revision,
                    to: "unknown",
                    facts: {
                      ...(shellID === undefined ? {} : { handle: { kind: "native-shell", id: shellID } }),
                      diagnosticRefs: ["native-result-without-exit-code", ...(["killed", "timeout", "exited"].includes(output?.status) ? [`active-tracker:native-result:${output.status}`] : [])],
                    },
                  }))))
                  if (unknownWrite._tag === "Success") finalJob = unknownWrite.value
                  else {
                    const writeError = errorText(Cause.squash(unknownWrite.cause))
                    const persistedRead = yield* Effect.exit(promiseEffect(() => runDurable(lease, () => controller.get(job.jobID))))
                    if (persistedRead._tag === "Failure") {
                      return yield* Effect.fail(new Error(`native shell returned no finite exit code; Supervisor unknown-state write and verification failed for job_id=${job.jobID} attempt_id=${attempt.attemptID}: state_write=${writeError}; reload=${errorText(Cause.squash(persistedRead.cause))}`))
                    }
                    const persisted = persistedRead.value
                    if (latestAttempt(persisted, attempt.attemptID)?.state === "unknown") finalJob = persisted
                    else return yield* Effect.fail(new Error(`native shell returned no finite exit code; Supervisor result is uncertain for job_id=${job.jobID} attempt_id=${attempt.attemptID}: state_write=${writeError}`))
                  }
                }

                yield* promiseEffect(() => runDurable(lease, () => tracker.noteTerminal(job.jobID)).catch(() => null))
                const latest = finalJob && latestAttempt(finalJob, attempt.attemptID)
                const facts = {
                  jobID: job.jobID,
                  attemptID: attempt.attemptID,
                  state: latest?.state ?? state,
                  shellID: shellID ?? output?.shellID ?? null,
                  exitCode,
                }
                if (observe) yield* Effect.sync(() => observe({
                  phase: "native_result",
                  sourceCall,
                  facts,
                  result,
                  record: finalJob ?? null,
                  processPid,
                  processStartTicks,
                }))
                return resultWithFacts(result, facts)
                }).pipe(Effect.ensuring(Effect.sync(() => releaseRun(lease))))
              })
            }
          })
          editor.add({
            name: "supervisor_wait",
            description: `Wait for a durable supervised job state change (completed/failed/timeout/cancelled/connection_lost/unknown). Woken by native shell completion; a timeout or abort ends only the waiting, never the process, and never fabricates termination. Replaces sleep/ps/grep polling and chained short sleeps for supervisor jobs. Also accepts the sh_ shell ID of a plain background shell and blocks until it exits, is killed or its record disappears, returning observed exit code or signal and the output file. Every result also includes what the command printed since this session's last look (newest part when long, carriage-return progress shown as a terminal shows it; output_bytes sets how much), so read it before running another tail or ssh check. A missing record does not establish process termination; native completion notices remain owned by the host. Use native shell_stop with the exact shell ID to stop owned work; interrupting this wait does not stop or pause it. OS process pause/resume is not implemented. Output silence is not proof of a hang; SSH channel exit does not establish detached remote completion. Every wait is bounded (default ${resolveWaitTimeout(0).timeoutMs} ms, max ${WAIT_MAX_TIMEOUT_MS} ms); on a waiter timeout inspect the returned facts and call supervisor_wait again to keep waiting.`,
            input: Schema.Struct({
              job_id: Schema.String.annotate({ description: "Durable job ID returned by a supervised shell start, or the sh_ shell ID of a plain background shell." }),
              timeout: Schema.optional(Schema.Number).annotate({ description: "Waiter timeout in milliseconds. 0 or omitted uses the default bound; larger values are capped at the maximum. A waiter timeout does not terminate the process." }),
              output_bytes: Schema.optional(Schema.Number).annotate({ description: `Most bytes of new output to include: what the command printed since this session's last look, newest part kept. Default and maximum ${HOST_TOOL_OUTPUT_MAX_BYTES} (the host tool-output limit); 0 includes facts only.` }),
            }),
            options: { codemode: false },
            execute: (input, toolContext) => {
              const jobID = input?.job_id
              const bound = resolveWaitTimeout(input?.timeout)
              if (typeof jobID !== "string" || !jobID) return Effect.fail(new Error("supervisor_wait requires job_id"))
              if (typeof toolContext?.sessionID !== "string" || !toolContext.sessionID)
                return Effect.fail(new Error("supervisor_wait requires the native caller session identity"))
              const aborter = new AbortController()
              let deadline = 0
              const remaining = () => Math.max(1, deadline - Date.now())
              const publishWait = Effect.suspend(() => {
                const startedAt = Date.now()
                deadline = startedAt + bound.timeoutMs
                return toolContext.progress({ kernelWait: { version: 1, kind: "supervisor_wait", startedAt, deadline } })
              }).pipe(Effect.as(true), Effect.timeoutOrElse({ duration: bound.timeoutMs, orElse: () => Effect.succeed(false) }))
              const afterPublication = (effect) => publishWait.pipe(Effect.flatMap((published) => {
                if (published && Date.now() < deadline) return effect
                return Effect.succeed({
                  content: [{ type: "text", text: `Supervisor wait timed out before observation started; this wait did NOT terminate the command. job_id=${jobID} state=unverified. Retry supervisor_wait to observe the outcome.` }],
                  metadata: { supervisor: { ...(NATIVE_SHELL_ID.test(jobID) ? { native: true, shellID: jobID } : { jobID }), state: "unverified", recordVerified: false,
                    waiterTimeout: true, waiterTimeoutMs: bound.timeoutMs, waiterTimeoutClamped: bound.clamped, waitPhase: "progress-publication" } },
                })
              }), Effect.onInterrupt(() => Effect.sync(() => aborter.abort())))
              const outputLimit = Number.isFinite(input?.output_bytes) ? Math.max(0, Math.floor(input.output_bytes)) : undefined
              if (NATIVE_SHELL_ID.test(jobID))
                return afterPublication(promiseEffect(() => waitNativeShell({
                  shellID: jobID,
                  fetchInfo: (shellID, signal) => shellInfo(pluginEndpoint, location, shellID, signal),
                  timeoutMs: remaining(),
                  signal: aborter.signal,
                  sessionID: toolContext.sessionID,
                  pollMs: activePollMs,
                }).then((result) => {
                  // Only a shell this session was shown to own; not_found/removed records have no output left.
                  const state = result.metadata?.supervisor?.state
                  if (state === "not_found" || state === "removed") return result
                  return withUnseenOutput(result, { sessionID: toolContext.sessionID, shellID: jobID, limit: outputLimit,
                    file: result.metadata?.supervisor?.file ?? result.metadata?.supervisor?.last?.file ?? null })
                })))
              // Validate using the caller's complete immutable owner, including
              // location, before installing a shared routing hint. A rejected
              // foreign lookup must not poison the owner's first post-reload wait.
              const waitEffect = promiseEffect(() =>
                tracker.wait(jobID, {
                  timeoutMs: remaining(), signal: aborter.signal, sessionID: toolContext.sessionID,
                  readRecord: () => controllerFor(toolContext.sessionID).get(jobID),
                  onAuthorized: () => trackerSessionHint.set(jobID, toolContext.sessionID),
                }).then(async ({ timedOut, facts, state }) => {
                  const descriptor = [
                    `job_id=${facts.jobID}`,
                    `attempt_id=${facts.attemptID}`,
                    `state=${facts.state}`,
                    `shell_id=${facts.shellID ?? "unknown"}`,
                    `exit_code=${facts.exitCode ?? "unknown"}`,
                    `shell_status=${facts.shellStatus ?? "unknown"}`,
                    `pid=${facts.pid ?? "unknown"}`,
                    `pid_alive=${facts.pidAlive}`,
                    `liveness=${facts.liveness ?? "unverified"}`,
                    `process_identity_verified=${facts.processIdentityVerified === true}`,
                    ...(facts.recordFresh === false ? ["record_fresh=false"] : []),
                    `elapsed_ms=${facts.elapsedMs ?? "unknown"}`,
                    ...(Number.isSafeInteger(facts.outputBytes) ? [`output_bytes=${facts.outputBytes}`, `output_idle_ms=${facts.outputIdleMs}`] : []),
                    ...(facts.diagnosticRefs?.length ? [`diagnostics=${facts.diagnosticRefs.join(",")}`] : []),
                    ...(timedOut ? [`waiter_timeout=true`, `waited_ms=${bound.timeoutMs}`] : []),
                    ...(bound.clamped ? [`timeout_clamped_to=${bound.timeoutMs}`] : []),
                  ].join(" ")
                  // Facts only: a live captured process after settlement is reported, never killed.
                  const outlived = !timedOut && facts.pidAlive === true && facts.processIdentityVerified === true
                    ? ` The captured process pid=${facts.pid} (same start time) is still alive after the job settled; it may be orphaned and still holding resources.`
                    : ""
                  const text = timedOut
                    ? `Supervisor wait timed out; this wait did NOT terminate the process. Current command outcome is unverified; listed durable facts are the last authorized observation. ${descriptor}. To keep waiting, call supervisor_wait again with the same job_id.`
                    : facts.state === "unknown"
                      ? `Supervisor job settled as unknown: termination cause/exit were not observed; do not assume success or failure, and do not auto-replay non-idempotent work. ${descriptor}${outlived}`
                      : `Supervisor job settled. ${descriptor}${outlived}`
                  const result = {
                    content: [{ type: "text", text }],
                    metadata: { supervisor: { ...facts, waiterTimeout: timedOut, waiterState: state ?? facts.state, waiterTimeoutMs: bound.timeoutMs, waiterTimeoutClamped: bound.clamped } },
                  }
                  const sealed = await attachFreshNativeOutputSeal(result, { sessionID: toolContext.sessionID, shellID: facts.shellID,
                    waiterTimeout: timedOut || Date.now() >= deadline, signal: aborter.signal,
                    fetchInfo: (shellID, signal) => boundedRead((readSignal) => shellInfo(pluginEndpoint, location, shellID, readSignal), {
                      timeoutMs: Math.min(apiTimeoutMs, remaining()), signal,
                    }) })
                  return withUnseenOutput(sealed, { sessionID: toolContext.sessionID, shellID: facts.shellID, limit: outputLimit, file: facts.outputFile })
                }),
              )
              return afterPublication(waitEffect)
            },
          })
        })
        yield* context.tool.reload()
      })
    },
  }
}
