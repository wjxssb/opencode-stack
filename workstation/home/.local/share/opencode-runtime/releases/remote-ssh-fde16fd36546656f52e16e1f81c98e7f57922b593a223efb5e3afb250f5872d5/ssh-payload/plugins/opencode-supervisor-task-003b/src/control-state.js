import { randomUUID, createHash } from "node:crypto"

/**
 * Mechanical, single-record job/attempt state only. This module does not launch
 * work, dispatch terminal events, or provide cross-process exclusion. A host
 * adapter must capture the trusted owner when constructing this controller and
 * must provide one exclusive writer before using the record as authority.
 */

export const CONTROL_STATE_LIMITS = Object.freeze({
  maxAttempts: 8,
  maxPageSize: 50,
  defaultPageSize: 20,
  maxRecordBytes: 64 * 1024,
  maxDiagnosticRefs: 4,
  maxObservations: 16,
})

export const CONTROL_STATE_STORAGE_PREFIX = "opencode-supervisor/v1/jobs/"

const STATES = new Set([
  "created",
  "starting",
  "running",
  "completed",
  "failed",
  "cancelled",
  "timeout",
  "connection_lost",
  "unknown",
])
const TERMINAL_STATES = new Set(["completed", "failed", "cancelled", "timeout"])
const DELIVERY_STATES = new Set(["not_attempted", "pending", "admitted", "uncertain"])
const DELIVERY_TRANSITIONS = Object.freeze({
  not_attempted: new Set(["pending", "uncertain"]),
  pending: new Set(["admitted", "uncertain"]),
  uncertain: new Set(["admitted"]),
  admitted: new Set(),
})
const TRANSITIONS = Object.freeze({
  created: new Set(["starting", "unknown"]),
  starting: new Set([
    "running",
    "completed",
    "failed",
    "cancelled",
    "timeout",
    "connection_lost",
    "unknown",
  ]),
  running: new Set([
    "completed",
    "failed",
    "cancelled",
    "timeout",
    "connection_lost",
    "unknown",
  ]),
  connection_lost: new Set(["running", "completed", "failed", "cancelled", "timeout", "unknown"]),
  unknown: new Set(["running", "completed", "failed", "cancelled", "timeout", "connection_lost"]),
  completed: new Set(),
  failed: new Set(),
  cancelled: new Set(),
  timeout: new Set(),
})

export class ControlStateError extends Error {
  constructor(code, message, details = {}, cause) {
    super(message, cause === undefined ? undefined : { cause })
    this.name = "ControlStateError"
    this.code = code
    this.details = details
  }
}

function reject(code, message, details = {}) {
  throw new ControlStateError(code, message, details)
}

function isPlainObject(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false
  const prototype = Object.getPrototypeOf(value)
  return prototype === Object.prototype || prototype === null
}

function requireObject(value, label) {
  if (!isPlainObject(value)) reject("INVALID_ARGUMENT", `${label} must be a plain object`, { field: label })
  return value
}

function assertOnlyKeys(value, allowed, label, required = []) {
  requireObject(value, label)
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) reject("INVALID_ARGUMENT", `${label} contains an unsupported field`, { field: key })
  }
  for (const key of required) {
    if (!Object.hasOwn(value, key)) reject("INVALID_ARGUMENT", `${label}.${key} is required`, { field: `${label}.${key}` })
  }
}

function boundedString(value, label, max = 512) {
  if (typeof value !== "string" || value.trim().length === 0 || value.length > max)
    reject("INVALID_ARGUMENT", `${label} must be a non-empty string no longer than ${max}`, { field: label })
  return value
}

function validTimestamp(value, label) {
  const timestamp = boundedString(value, label, 64)
  if (!Number.isFinite(Date.parse(timestamp))) reject("INVALID_ARGUMENT", `${label} must be a parseable timestamp`, { field: label })
  return timestamp
}

function normalizeJson(value, label, depth = 0, seen = new Set()) {
  if (depth > 8) reject("INVALID_ARGUMENT", `${label} exceeds the maximum nesting depth`)
  if (value === null || typeof value === "string" || typeof value === "boolean") {
    if (typeof value === "string" && value.length > 4096)
      reject("INVALID_ARGUMENT", `${label} contains an oversized string`)
    return value
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) reject("INVALID_ARGUMENT", `${label} contains a non-finite number`)
    return value
  }
  if (typeof value !== "object") reject("INVALID_ARGUMENT", `${label} must contain only JSON values`)
  if (seen.has(value)) reject("INVALID_ARGUMENT", `${label} must not be cyclic`)
  seen.add(value)
  let normalized
  if (Array.isArray(value)) {
    if (value.length > 64) reject("INVALID_ARGUMENT", `${label} contains too many items`)
    normalized = value.map((entry, index) => normalizeJson(entry, `${label}[${index}]`, depth + 1, seen))
  } else {
    requireObject(value, label)
    const keys = Object.keys(value).sort()
    if (keys.length > 64) reject("INVALID_ARGUMENT", `${label} contains too many fields`)
    normalized = {}
    for (const key of keys) {
      if (key === "__proto__" || key === "constructor" || key === "prototype")
        reject("INVALID_ARGUMENT", `${label} contains a prohibited key`, { field: key })
      normalized[key] = normalizeJson(value[key], `${label}.${key}`, depth + 1, seen)
    }
  }
  seen.delete(value)
  return normalized
}

function jsonClone(value) {
  return JSON.parse(JSON.stringify(value))
}

function canonicalJson(value) {
  return JSON.stringify(normalizeJson(value, "value"))
}

function equalJson(left, right) {
  return canonicalJson(left) === canonicalJson(right)
}

function normalizeOwner(value) {
  assertOnlyKeys(value, new Set(["sessionID", "location"]), "owner", ["sessionID", "location"])
  const sessionID = boundedString(value.sessionID, "owner.sessionID", 256)
  const location = normalizeJson(value.location, "owner.location")
  if (!isPlainObject(location) || typeof location.directory !== "string" || location.directory.trim().length === 0)
    reject("INVALID_ARGUMENT", "owner.location.directory is required", { field: "owner.location.directory" })
  return { sessionID, location }
}

function normalizeTemplate(value) {
  assertOnlyKeys(value, new Set(["id", "version"]), "template", ["id", "version"])
  return {
    id: boundedString(value.id, "template.id", 128),
    version: boundedString(value.version, "template.version", 64),
  }
}

function normalizeSourceCall(value, owner) {
  assertOnlyKeys(value, new Set(["sessionID", "agent", "messageID", "callID"]), "sourceCall", [
    "sessionID",
    "agent",
    "messageID",
    "callID",
  ])
  const sourceCall = {
    sessionID: boundedString(value.sessionID, "sourceCall.sessionID", 256),
    agent: boundedString(value.agent, "sourceCall.agent", 128),
    messageID: boundedString(value.messageID, "sourceCall.messageID", 256),
    callID: boundedString(value.callID, "sourceCall.callID", 256),
  }
  if (sourceCall.sessionID !== owner.sessionID)
    reject("OWNER_MISMATCH", "sourceCall.sessionID must match the captured host owner", { field: "sourceCall.sessionID" })
  return sourceCall
}

function normalizeHandle(value, label = "facts.handle") {
  if (value === null) return null
  assertOnlyKeys(value, new Set(["kind", "id"]), label, ["kind", "id"])
  return {
    kind: boundedString(value.kind, `${label}.kind`, 64),
    id: boundedString(value.id, `${label}.id`, 512),
  }
}

function normalizeTerminationConfirmation(value, label = "facts.terminationConfirmation") {
  if (value === null) return null
  assertOnlyKeys(value, new Set(["id", "observedAt", "evidenceRef"]), label, ["id", "observedAt"])
  const confirmation = {
    id: boundedString(value.id, `${label}.id`, 256),
    observedAt: validTimestamp(value.observedAt, `${label}.observedAt`),
  }
  if (value.evidenceRef !== undefined)
    confirmation.evidenceRef = boundedString(value.evidenceRef, `${label}.evidenceRef`, 512)
  return confirmation
}

function normalizeDiagnosticRefs(value, label = "facts.diagnosticRefs") {
  if (!Array.isArray(value) || value.length > CONTROL_STATE_LIMITS.maxDiagnosticRefs)
    reject("INVALID_ARGUMENT", `${label} must be an array of at most ${CONTROL_STATE_LIMITS.maxDiagnosticRefs} references`)
  const refs = value.map((reference, index) => boundedString(reference, `${label}[${index}]`, 512))
  return [...new Set(refs)]
}

// Captured local process identity (pid, /proc starttime ticks). Optional and
// absent on records written before it existed; once observed it is immutable
// like every other fact, so a later writer can never re-point a job at a
// recycled PID. It is identity only, never evidence of exit or cause.
function normalizeProcessIdentity(value, label = "facts.process") {
  if (value === null) return null
  assertOnlyKeys(value, new Set(["pid", "startTicks"]), label, ["pid", "startTicks"])
  if (!Number.isSafeInteger(value.pid) || value.pid < 1)
    reject("INVALID_ARGUMENT", `${label}.pid must be a positive integer`, { field: `${label}.pid` })
  const startTicks = boundedString(value.startTicks, `${label}.startTicks`, 32)
  if (!/^\d+$/.test(startTicks))
    reject("INVALID_ARGUMENT", `${label}.startTicks must be a decimal tick count`, { field: `${label}.startTicks` })
  return { pid: value.pid, startTicks }
}

function emptyFacts() {
  return {
    exitCode: null,
    signal: null,
    handle: null,
    terminationConfirmation: null,
    diagnosticRefs: [],
  }
}

function normalizeFactsInput(value, { terminal }) {
  const facts = value === undefined ? {} : value
  assertOnlyKeys(
    facts,
    new Set(["exitCode", "signal", "handle", "terminationConfirmation", "diagnosticRefs", "process"]),
    "facts",
  )
  const result = {}
  if (Object.hasOwn(facts, "exitCode")) {
    if (!terminal) reject("INVALID_ARGUMENT", "exitCode is accepted only with a terminal state")
    if (facts.exitCode !== null && !Number.isSafeInteger(facts.exitCode))
      reject("INVALID_ARGUMENT", "facts.exitCode must be an integer or null")
    result.exitCode = facts.exitCode
  }
  if (Object.hasOwn(facts, "signal")) {
    if (!terminal) reject("INVALID_ARGUMENT", "signal is accepted only with a terminal state")
    result.signal = facts.signal === null ? null : boundedString(facts.signal, "facts.signal", 64)
  }
  if (Object.hasOwn(facts, "handle")) result.handle = normalizeHandle(facts.handle)
  if (Object.hasOwn(facts, "process")) result.process = normalizeProcessIdentity(facts.process)
  if (Object.hasOwn(facts, "terminationConfirmation")) {
    if (!terminal) reject("INVALID_ARGUMENT", "terminationConfirmation is accepted only with a terminal state")
    result.terminationConfirmation = normalizeTerminationConfirmation(facts.terminationConfirmation)
  }
  if (Object.hasOwn(facts, "diagnosticRefs")) result.diagnosticRefs = normalizeDiagnosticRefs(facts.diagnosticRefs)
  return result
}

function mergeFacts(current, input, { terminal }) {
  const normalized = normalizeFactsInput(input, { terminal })
  const merged = jsonClone(current)
  for (const key of ["exitCode", "signal", "handle", "terminationConfirmation", "process"]) {
    if (!Object.hasOwn(normalized, key)) continue
    const incoming = normalized[key]
    const present = current[key] ?? null
    if (present !== null && incoming !== null && !equalJson(present, incoming))
      reject("FACT_CONFLICT", `facts.${key} cannot replace an observed fact`, { field: key })
    if (present !== null && incoming === null) continue
    if (present === null && incoming !== null) merged[key] = incoming
    if (key === "exitCode" && present === null && Object.hasOwn(normalized, key)) merged[key] = incoming
  }
  if (Object.hasOwn(normalized, "diagnosticRefs")) {
    const combined = [...new Set([...current.diagnosticRefs, ...normalized.diagnosticRefs])]
    if (combined.length > CONTROL_STATE_LIMITS.maxDiagnosticRefs)
      reject("RECORD_LIMIT", "attempt has reached the diagnostic reference limit")
    merged.diagnosticRefs = combined
  }
  if (terminal && !Object.hasOwn(normalized, "exitCode"))
    reject("INVALID_ARGUMENT", "terminal facts must include exitCode as an integer or null")
  return merged
}

function terminalOutcomeProblem(state, facts) {
  if (state === "completed" && ((facts.exitCode !== null && facts.exitCode !== 0) || facts.signal !== null))
    return {
      message: "completed cannot carry a nonzero exit code or termination signal",
      details: { state, exitCode: facts.exitCode, signal: facts.signal },
    }
  if (state === "failed" && facts.exitCode === 0 && facts.signal === null)
    return {
      message: "failed with exit code zero requires an explicit failure signal",
      details: { state, exitCode: facts.exitCode, signal: facts.signal },
    }
  return null
}

function validateTerminalOutcome(state, facts) {
  const problem = terminalOutcomeProblem(state, facts)
  if (problem) reject("CONTRADICTORY_TERMINAL_FACTS", problem.message, problem.details)
}

function normalizeTerminalEvent(value) {
  assertOnlyKeys(value, new Set(["id", "deliveryState"]), "terminalEvent", ["id", "deliveryState"])
  const id = boundedString(value.id, "terminalEvent.id", 256)
  if (!DELIVERY_STATES.has(value.deliveryState))
    reject("INVALID_ARGUMENT", "terminalEvent.deliveryState is invalid", { field: "terminalEvent.deliveryState" })
  return { id, deliveryState: value.deliveryState }
}

function normalizeObservation(value) {
  assertOnlyKeys(value, new Set(["kind", "observedAt", "reference"]), "observation", ["kind", "observedAt"])
  if (value.kind !== "no_progress")
    reject("INVALID_ARGUMENT", "the only supported observation kind is no_progress", { field: "observation.kind" })
  const observation = { kind: "no_progress", observedAt: validTimestamp(value.observedAt, "observation.observedAt") }
  if (value.reference !== undefined)
    observation.reference = boundedString(value.reference, "observation.reference", 512)
  return observation
}

function now() {
  return new Date().toISOString()
}

function newId(prefix) {
  return `${prefix}_${randomUUID().replaceAll("-", "")}`
}

function validateRevision(value) {
  if (!Number.isSafeInteger(value) || value < 1)
    reject("INVALID_ARGUMENT", "expectedRevision must be a positive integer", { field: "expectedRevision" })
  return value
}

function validateJobID(value) {
  if (typeof value !== "string" || !/^job_[a-f0-9]{32}$/.test(value))
    reject("INVALID_ARGUMENT", "jobID is invalid", { field: "jobID" })
  return value
}

function validateAttemptID(value) {
  if (typeof value !== "string" || !/^att_[a-f0-9]{32}$/.test(value))
    reject("INVALID_ARGUMENT", "attemptID is invalid", { field: "attemptID" })
  return value
}

function storedIssue(message, details = {}) {
  throw new ControlStateError("CORRUPT_RECORD", message, details)
}

function assertStoredKeys(value, allowed, required, label) {
  if (!isPlainObject(value)) storedIssue(`${label} must be an object`)
  for (const key of Object.keys(value)) if (!allowed.has(key)) storedIssue(`${label} has an unsupported field`, { field: key })
  for (const key of required) if (!Object.hasOwn(value, key)) storedIssue(`${label}.${key} is missing`, { field: `${label}.${key}` })
}

function storedString(value, label, max = 512) {
  if (typeof value !== "string" || value.trim().length === 0 || value.length > max)
    storedIssue(`${label} is invalid`, { field: label })
  return value
}

function storedTimestamp(value, label) {
  const timestamp = storedString(value, label, 64)
  if (!Number.isFinite(Date.parse(timestamp))) storedIssue(`${label} is invalid`, { field: label })
  return timestamp
}

function validateStoredLocation(value) {
  let location
  try {
    location = normalizeJson(value, "job.owner.location")
  } catch {
    storedIssue("job.owner.location is outside the bounded JSON contract")
  }
  if (
    !isPlainObject(location) ||
    typeof location.directory !== "string" ||
    location.directory.trim().length === 0
  )
    storedIssue("job.owner.location.directory is invalid")
}

function validateStoredSize(value) {
  let serialized
  try {
    serialized = JSON.stringify(value)
  } catch {
    storedIssue("job record is not JSON serializable")
  }
  if (typeof serialized !== "string") storedIssue("job record is not JSON serializable")
  const bytes = Buffer.byteLength(serialized, "utf8")
  if (bytes > CONTROL_STATE_LIMITS.maxRecordBytes)
    storedIssue("job record exceeds the persisted byte limit", {
      bytes,
      max: CONTROL_STATE_LIMITS.maxRecordBytes,
    })
}

function validateStoredFacts(value, label) {
  const required = ["exitCode", "signal", "handle", "terminationConfirmation", "diagnosticRefs"]
  assertStoredKeys(value, new Set([...required, "process"]), required, label)
  if (value.exitCode !== null && !Number.isSafeInteger(value.exitCode)) storedIssue(`${label}.exitCode is invalid`)
  if (value.signal !== null && (typeof value.signal !== "string" || value.signal.trim().length === 0 || value.signal.length > 64))
    storedIssue(`${label}.signal is invalid`)
  if (value.handle !== null) {
    assertStoredKeys(value.handle, new Set(["kind", "id"]), ["kind", "id"], `${label}.handle`)
    storedString(value.handle.kind, `${label}.handle.kind`, 64)
    storedString(value.handle.id, `${label}.handle.id`)
  }
  if (value.process !== undefined && value.process !== null) {
    assertStoredKeys(value.process, new Set(["pid", "startTicks"]), ["pid", "startTicks"], `${label}.process`)
    if (!Number.isSafeInteger(value.process.pid) || value.process.pid < 1) storedIssue(`${label}.process.pid is invalid`)
    storedString(value.process.startTicks, `${label}.process.startTicks`, 32)
    if (!/^\d+$/.test(value.process.startTicks)) storedIssue(`${label}.process.startTicks is invalid`)
  }
  if (value.terminationConfirmation !== null) {
    assertStoredKeys(
      value.terminationConfirmation,
      new Set(["id", "observedAt", "evidenceRef"]),
      ["id", "observedAt"],
      `${label}.terminationConfirmation`,
    )
    storedString(value.terminationConfirmation.id, `${label}.terminationConfirmation.id`, 256)
    storedTimestamp(value.terminationConfirmation.observedAt, `${label}.terminationConfirmation.observedAt`)
    if (value.terminationConfirmation.evidenceRef !== undefined)
      storedString(value.terminationConfirmation.evidenceRef, `${label}.terminationConfirmation.evidenceRef`, 512)
  }
  if (!Array.isArray(value.diagnosticRefs) || value.diagnosticRefs.length > CONTROL_STATE_LIMITS.maxDiagnosticRefs)
    storedIssue(`${label}.diagnosticRefs is invalid`)
  for (const [index, ref] of value.diagnosticRefs.entries()) storedString(ref, `${label}.diagnosticRefs[${index}]`, 512)
}

function validateStoredRecord(value, jobID) {
  validateStoredSize(value)
  assertStoredKeys(
    value,
    new Set([
      "schemaVersion",
      "jobID",
      "owner",
      "template",
      "sourceCall",
      "createdAt",
      "updatedAt",
      "revision",
      "currentAttemptID",
      "attempts",
    ]),
    ["schemaVersion", "jobID", "owner", "template", "sourceCall", "createdAt", "updatedAt", "revision", "currentAttemptID", "attempts"],
    "job",
  )
  if (value.schemaVersion !== 1) storedIssue("job.schemaVersion is unsupported", { schemaVersion: value.schemaVersion })
  if (value.jobID !== jobID) storedIssue("job key does not match jobID")
  if (!/^job_[a-f0-9]{32}$/.test(value.jobID)) storedIssue("job.jobID is invalid")
  if (!Number.isSafeInteger(value.revision) || value.revision < 1) storedIssue("job.revision is invalid")
  storedTimestamp(value.createdAt, "job.createdAt")
  storedTimestamp(value.updatedAt, "job.updatedAt")
  assertStoredKeys(value.owner, new Set(["sessionID", "location"]), ["sessionID", "location"], "job.owner")
  storedString(value.owner.sessionID, "job.owner.sessionID", 256)
  validateStoredLocation(value.owner.location)
  assertStoredKeys(value.template, new Set(["id", "version"]), ["id", "version"], "job.template")
  storedString(value.template.id, "job.template.id", 128)
  storedString(value.template.version, "job.template.version", 64)
  assertStoredKeys(
    value.sourceCall,
    new Set(["sessionID", "agent", "messageID", "callID"]),
    ["sessionID", "agent", "messageID", "callID"],
    "job.sourceCall",
  )
  for (const field of ["sessionID", "agent", "messageID", "callID"])
    storedString(value.sourceCall[field], `job.sourceCall.${field}`, field === "agent" ? 128 : 256)
  if (value.sourceCall.sessionID !== value.owner.sessionID) storedIssue("job source session does not match owner")
  if (!Array.isArray(value.attempts) || value.attempts.length === 0 || value.attempts.length > CONTROL_STATE_LIMITS.maxAttempts)
    storedIssue("job.attempts is invalid")
  const attemptIDs = new Set()
  let previousIndex = 0
  for (const [position, attempt] of value.attempts.entries()) {
    const label = `job.attempts[${position}]`
    assertStoredKeys(
      attempt,
      new Set(["attemptID", "index", "state", "createdAt", "updatedAt", "facts", "terminalEvent", "observations"]),
      ["attemptID", "index", "state", "createdAt", "updatedAt", "facts", "terminalEvent", "observations"],
      label,
    )
    if (!/^att_[a-f0-9]{32}$/.test(attempt.attemptID)) storedIssue(`${label}.attemptID is invalid`)
    if (attemptIDs.has(attempt.attemptID)) storedIssue(`${label}.attemptID is duplicated`)
    attemptIDs.add(attempt.attemptID)
    if (!Number.isSafeInteger(attempt.index) || attempt.index !== previousIndex + 1)
      storedIssue(`${label}.index is invalid`)
    previousIndex = attempt.index
    if (!STATES.has(attempt.state)) storedIssue(`${label}.state is invalid`)
    storedTimestamp(attempt.createdAt, `${label}.createdAt`)
    storedTimestamp(attempt.updatedAt, `${label}.updatedAt`)
    validateStoredFacts(attempt.facts, `${label}.facts`)
    const terminal = TERMINAL_STATES.has(attempt.state)
    if (position < value.attempts.length - 1 && !terminal)
      storedIssue(`${label} must be terminal before a later attempt can exist`)
    if (!terminal && (
      attempt.facts.exitCode !== null ||
      attempt.facts.signal !== null ||
      attempt.facts.terminationConfirmation !== null
    ))
      storedIssue(`${label} has terminal facts while its state is nonterminal`)
    if (terminal) {
      assertStoredKeys(attempt.terminalEvent, new Set(["id", "deliveryState"]), ["id", "deliveryState"], `${label}.terminalEvent`)
      storedString(attempt.terminalEvent.id, `${label}.terminalEvent.id`, 256)
      if (!DELIVERY_STATES.has(attempt.terminalEvent.deliveryState)) storedIssue(`${label}.terminalEvent.deliveryState is invalid`)
      const outcomeProblem = terminalOutcomeProblem(attempt.state, attempt.facts)
      if (outcomeProblem) storedIssue(`${label} ${outcomeProblem.message}`, outcomeProblem.details)
      if ((attempt.state === "cancelled" || attempt.state === "timeout") && attempt.facts.terminationConfirmation === null)
        storedIssue(`${label} requires termination confirmation`)
    } else if (attempt.terminalEvent !== null) {
      storedIssue(`${label}.terminalEvent must be null for a nonterminal state`)
    }
    if (!Array.isArray(attempt.observations) || attempt.observations.length > CONTROL_STATE_LIMITS.maxObservations)
      storedIssue(`${label}.observations is invalid`)
    for (const [observationIndex, observation] of attempt.observations.entries()) {
      const observationLabel = `${label}.observations[${observationIndex}]`
      assertStoredKeys(observation, new Set(["kind", "observedAt", "reference"]), ["kind", "observedAt"], observationLabel)
      if (observation.kind !== "no_progress") storedIssue(`${observationLabel}.kind is invalid`)
      storedTimestamp(observation.observedAt, `${observationLabel}.observedAt`)
      if (observation.reference !== undefined) storedString(observation.reference, `${observationLabel}.reference`, 512)
    }
  }
  const latest = value.attempts.at(-1)
  if (value.currentAttemptID !== latest.attemptID) storedIssue("job.currentAttemptID must identify the final attempt")
  return value
}

function deliveryCanAdvance(from, to) {
  return from === to || DELIVERY_TRANSITIONS[from]?.has(to) === true
}

function isTerminal(state) {
  return TERMINAL_STATES.has(state)
}

function scanContractIssue(message, details = {}) {
  reject("STORAGE_CONTRACT_ERROR", message, details)
}

function storedJobKey(key, label) {
  if (typeof key !== "string" || !key.startsWith(CONTROL_STATE_STORAGE_PREFIX))
    scanContractIssue(`${label} is outside the requested storage prefix`)
  const jobID = key.slice(CONTROL_STATE_STORAGE_PREFIX.length)
  if (!/^job_[a-f0-9]{32}$/.test(jobID)) scanContractIssue(`${label} is not a valid control-state key`)
  if (key !== `${CONTROL_STATE_STORAGE_PREFIX}${jobID}`) scanContractIssue(`${label} is not canonical`)
  return jobID
}

function validateScanPage(page, { limit, after }) {
  if (!isPlainObject(page) || !Array.isArray(page.entries))
    scanContractIssue("storage.scan returned an invalid page")
  if (page.entries.length > limit)
    scanContractIssue("storage.scan returned more entries than requested", { returned: page.entries.length, limit })

  const decodedEntries = []
  let previous = after
  for (const [index, entry] of page.entries.entries()) {
    if (!isPlainObject(entry) || typeof entry.key !== "string")
      scanContractIssue("storage.scan returned an invalid entry", { index })
    const jobID = storedJobKey(entry.key, `storage.scan.entries[${index}].key`)
    if (previous !== undefined && entry.key <= previous)
      scanContractIssue("storage.scan keys must be unique, strictly ordered, and after the cursor", {
        index,
        previous,
        key: entry.key,
      })
    decodedEntries.push({ entry, jobID })
    previous = entry.key
  }

  if (page.next !== undefined) {
    if (typeof page.next !== "string" || page.next.trim().length === 0 || page.next.length > 2048)
      scanContractIssue("storage.scan next cursor must be a bounded nonempty string")
    storedJobKey(page.next, "storage.scan.next")
    if (decodedEntries.length === 0)
      scanContractIssue("storage.scan cannot advance an empty page")
    const lastKey = decodedEntries.at(-1).entry.key
    if (page.next !== lastKey)
      scanContractIssue("storage.scan next cursor must equal the last returned key", { next: page.next, lastKey })
    if (after !== undefined && page.next <= after)
      scanContractIssue("storage.scan next cursor did not advance", { after, next: page.next })
  }

  return decodedEntries
}

class ControlStateController {
  #storage
  #owner
  #ownerKey
  #locks = new Map()

  constructor(storage, owner) {
    this.#storage = storage
    this.#owner = normalizeOwner(owner)
    this.#ownerKey = canonicalJson(this.#owner)
  }

  async create({ template, sourceCall }) {
    const normalizedTemplate = normalizeTemplate(template)
    const normalizedSource = normalizeSourceCall(sourceCall, this.#owner)
    const createdAt = now()
    const jobID = newId("job")
    const attempt = {
      attemptID: newId("att"),
      index: 1,
      state: "created",
      createdAt,
      updatedAt: createdAt,
      facts: emptyFacts(),
      terminalEvent: null,
      observations: [],
    }
    const job = {
      schemaVersion: 1,
      jobID,
      owner: jsonClone(this.#owner),
      template: normalizedTemplate,
      sourceCall: normalizedSource,
      createdAt,
      updatedAt: createdAt,
      revision: 1,
      currentAttemptID: attempt.attemptID,
      attempts: [attempt],
    }
    const key = this.#key(jobID)
    const existing = await this.#storageGet(key, jobID)
    if (existing !== undefined) reject("ID_COLLISION", "generated jobID already exists", { jobID })
    await this.#storageSet(key, job)
    return jsonClone(job)
  }

  async get(jobID) {
    validateJobID(jobID)
    return this.#withJobLock(jobID, async () => jsonClone(await this.#load(jobID)))
  }

  async current(jobID) {
    validateJobID(jobID)
    return this.#withJobLock(jobID, async () => {
      const job = await this.#load(jobID)
      const attempt = job.attempts.at(-1)
      return { jobID: job.jobID, revision: job.revision, attempt: jsonClone(attempt) }
    })
  }

  async newAttempt(jobID, { expectedRevision } = {}) {
    validateJobID(jobID)
    validateRevision(expectedRevision)
    return this.#withJobLock(jobID, async () => {
      const job = await this.#load(jobID)
      this.#checkRevision(job, expectedRevision)
      const previous = job.attempts.at(-1)
      if (!isTerminal(previous.state))
        reject("ATTEMPT_NOT_TERMINAL", "a new attempt requires the current attempt to be terminal", {
          jobID,
          attemptID: previous.attemptID,
          state: previous.state,
        })
      if ((previous.state === "cancelled" || previous.state === "timeout") && !previous.facts.terminationConfirmation)
        reject("TERMINATION_UNCONFIRMED", "cancelled or timeout attempts require explicit termination confirmation")
      if (job.attempts.length >= CONTROL_STATE_LIMITS.maxAttempts)
        reject("ATTEMPT_LIMIT", "job reached the immutable attempt history limit", { limit: CONTROL_STATE_LIMITS.maxAttempts })
      const createdAt = now()
      const attempt = {
        attemptID: newId("att"),
        index: job.attempts.length + 1,
        state: "created",
        createdAt,
        updatedAt: createdAt,
        facts: emptyFacts(),
        terminalEvent: null,
        observations: [],
      }
      const next = {
        ...job,
        updatedAt: createdAt,
        revision: job.revision + 1,
        currentAttemptID: attempt.attemptID,
        attempts: [...job.attempts, attempt],
      }
      await this.#storageSet(this.#key(jobID), next)
      return jsonClone(next)
    })
  }

  async transition(jobID, attemptID, input = {}) {
    validateJobID(jobID)
    validateAttemptID(attemptID)
    assertOnlyKeys(input, new Set(["expectedRevision", "to", "facts", "terminalEvent", "observation"]), "transition", [
      "expectedRevision",
      "to",
    ])
    validateRevision(input.expectedRevision)
    if (!STATES.has(input.to)) reject("INVALID_ARGUMENT", "transition.to is not a supported mechanical state")

    return this.#withJobLock(jobID, async () => {
      const job = await this.#load(jobID)
      this.#checkRevision(job, input.expectedRevision)
      const current = job.attempts.find((attempt) => attempt.attemptID === attemptID)
      if (!current) reject("ATTEMPT_NOT_FOUND", "attemptID is not present in this job", { jobID, attemptID })
      if (current.attemptID !== job.currentAttemptID)
        reject("STALE_ATTEMPT", "an older attempt cannot change the current job state", { jobID, attemptID })

      if (isTerminal(current.state))
        return this.#transitionTerminal(job, current, input)

      if (input.to === current.state) {
        if (input.terminalEvent !== undefined || input.facts !== undefined)
          reject("INVALID_ARGUMENT", "same-state observations cannot alter attempt facts or terminal delivery")
        if (current.state !== "starting" && current.state !== "running")
          reject("INVALID_OBSERVATION", "no_progress observations are supported only while starting or running")
        const observation = normalizeObservation(input.observation)
        if (current.observations.some((existing) => equalJson(existing, observation))) return jsonClone(job)
        if (current.observations.length >= CONTROL_STATE_LIMITS.maxObservations)
          reject("RECORD_LIMIT", "attempt reached the observation limit", { limit: CONTROL_STATE_LIMITS.maxObservations })
        const updatedAt = now()
        const next = this.#replaceAttempt(job, current, {
          ...current,
          updatedAt,
          observations: [...current.observations, observation],
        }, updatedAt)
        await this.#storageSet(this.#key(jobID), next)
        return jsonClone(next)
      }

      if (!TRANSITIONS[current.state]?.has(input.to))
        reject("ILLEGAL_TRANSITION", `transition ${current.state} -> ${input.to} is not allowed`, {
          jobID,
          attemptID,
          from: current.state,
          to: input.to,
        })
      if (input.observation !== undefined)
        reject("INVALID_ARGUMENT", "observation must use a same-state transition")

      const terminal = isTerminal(input.to)
      const facts = mergeFacts(current.facts, input.facts, { terminal })
      let terminalEvent = null
      if (terminal) {
        validateTerminalOutcome(input.to, facts)
        if (input.to === "cancelled" || input.to === "timeout") {
          if (!facts.terminationConfirmation)
            reject("TERMINATION_UNCONFIRMED", `${input.to} requires explicit termination confirmation before it can be terminal`)
        }
        terminalEvent = normalizeTerminalEvent(input.terminalEvent)
      } else if (input.terminalEvent !== undefined) {
        reject("INVALID_ARGUMENT", "terminalEvent is accepted only with a terminal state")
      }

      const updatedAt = now()
      const nextAttempt = { ...current, state: input.to, updatedAt, facts, terminalEvent }
      const next = this.#replaceAttempt(job, current, nextAttempt, updatedAt)
      await this.#storageSet(this.#key(jobID), next)
      return jsonClone(next)
    })
  }

  async list({ after, limit = CONTROL_STATE_LIMITS.defaultPageSize } = {}) {
    if (after !== undefined) boundedString(after, "after", 2048)
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > CONTROL_STATE_LIMITS.maxPageSize)
      reject("INVALID_LIMIT", `limit must be an integer from 1 to ${CONTROL_STATE_LIMITS.maxPageSize}`, {
        limit,
        max: CONTROL_STATE_LIMITS.maxPageSize,
      })
    const options = { prefix: CONTROL_STATE_STORAGE_PREFIX, limit }
    if (after !== undefined) options.after = after
    let page
    try {
      page = await this.#storage.scan(options)
    } catch (cause) {
      throw new ControlStateError("STORAGE_SCAN_FAILED", "storage scan failed", {}, cause)
    }
    const entries = []
    const validatedEntries = validateScanPage(page, { limit, after })
    for (const { entry, jobID } of validatedEntries) {
      const job = this.#decode(entry.value, jobID)
      if (entry.key !== this.#key(jobID)) reject("CORRUPT_RECORD", "storage key does not match job identity", { jobID })
      if (canonicalJson(job.owner) === this.#ownerKey) entries.push(jsonClone(job))
    }
    const result = { entries }
    if (page.next !== undefined) result.next = page.next
    return result
  }

  #key(jobID) {
    return `${CONTROL_STATE_STORAGE_PREFIX}${jobID}`
  }

  #checkRevision(job, expectedRevision) {
    if (job.revision !== expectedRevision)
      reject("REVISION_CONFLICT", "expectedRevision does not match the stored revision", {
        jobID: job.jobID,
        expectedRevision,
        actualRevision: job.revision,
      })
  }

  #replaceAttempt(job, current, replacement, updatedAt) {
    return {
      ...job,
      updatedAt,
      revision: job.revision + 1,
      attempts: job.attempts.map((attempt) => (attempt.attemptID === current.attemptID ? replacement : attempt)),
    }
  }

  async #transitionTerminal(job, current, input) {
    if (input.to !== current.state)
      reject("IMMUTABLE_TERMINAL", "terminal attempt state and facts cannot be replaced", {
        jobID: job.jobID,
        attemptID: current.attemptID,
        state: current.state,
      })
    if (input.observation !== undefined)
      reject("IMMUTABLE_TERMINAL", "terminal attempts do not accept later observations")
    const facts = mergeFacts(current.facts, input.facts, { terminal: true })
    const event = normalizeTerminalEvent(input.terminalEvent)
    if (!equalJson(facts, current.facts) || event.id !== current.terminalEvent.id)
      reject("CONFLICTING_TERMINAL", "duplicate terminal input conflicts with retained terminal facts", {
        jobID: job.jobID,
        attemptID: current.attemptID,
        eventID: current.terminalEvent.id,
      })
    if (event.deliveryState === current.terminalEvent.deliveryState) return jsonClone(job)
    if (!deliveryCanAdvance(current.terminalEvent.deliveryState, event.deliveryState))
      reject("ILLEGAL_DELIVERY_TRANSITION", "terminal delivery state cannot move backwards or conflict", {
        from: current.terminalEvent.deliveryState,
        to: event.deliveryState,
      })
    const updatedAt = now()
    const nextAttempt = { ...current, updatedAt, terminalEvent: { ...current.terminalEvent, deliveryState: event.deliveryState } }
    const next = this.#replaceAttempt(job, current, nextAttempt, updatedAt)
    await this.#storageSet(this.#key(job.jobID), next)
    return jsonClone(next)
  }

  #decode(raw, jobID) {
    let job
    try {
      job = validateStoredRecord(raw, jobID)
    } catch (error) {
      if (error instanceof ControlStateError && error.code === "CORRUPT_RECORD") throw error
      throw new ControlStateError("CORRUPT_RECORD", "stored job record failed schema validation", { jobID }, error)
    }
    return job
  }

  async #load(jobID) {
    const key = this.#key(jobID)
    const raw = await this.#storageGet(key, jobID)
    if (raw === undefined) reject("NOT_FOUND", "job record does not exist", { jobID })
    const job = this.#decode(raw, jobID)
    if (canonicalJson(job.owner) !== this.#ownerKey)
      reject("OWNER_MISMATCH", "job is bound to a different host session or location", { jobID })
    return jsonClone(job)
  }

  async #storageGet(key, jobID) {
    try {
      return await this.#storage.get(key)
    } catch (cause) {
      throw new ControlStateError("STORAGE_READ_FAILED", "storage get failed", { jobID }, cause)
    }
  }

  async #storageSet(key, job) {
    const serialized = JSON.stringify(job)
    const bytes = Buffer.byteLength(serialized, "utf8")
    if (bytes > CONTROL_STATE_LIMITS.maxRecordBytes)
      reject("RECORD_LIMIT", "job record exceeds the persisted byte limit", {
        bytes,
        max: CONTROL_STATE_LIMITS.maxRecordBytes,
      })
    try {
      await this.#storage.set(key, jsonClone(job))
    } catch (cause) {
      throw new ControlStateError(
        "WRITE_UNCERTAIN",
        "storage set rejected; the caller must reload the job before deciding what persisted",
        { jobID: job.jobID, revision: job.revision, currentAttemptID: job.currentAttemptID },
        cause,
      )
    }
  }

  async #withJobLock(jobID, operation) {
    const previous = this.#locks.get(jobID) ?? Promise.resolve()
    let release
    const gate = new Promise((resolve) => {
      release = resolve
    })
    const tail = previous.then(() => gate)
    this.#locks.set(jobID, tail)
    await previous
    try {
      return await operation()
    } finally {
      release()
      if (this.#locks.get(jobID) === tail) this.#locks.delete(jobID)
    }
  }
}

export function createControlState({ storage, owner } = {}) {
  if (
    storage === null ||
    (typeof storage !== "object" && typeof storage !== "function") ||
    typeof storage.get !== "function" ||
    typeof storage.set !== "function" ||
    typeof storage.scan !== "function"
  )
    reject("INVALID_ARGUMENT", "storage must implement Promise get, set, and scan")
  return new ControlStateController(storage, owner)
}

export const CONTROL_STATE_DOCUMENTATION = Object.freeze({
  persistence: "Each job and its bounded attempts live in one schema-versioned record written with one storage.set per mutation.",
  ownership: "Owner is captured by the host adapter when creating the controller; public methods do not accept owner fields.",
  concurrency: "Per-job locks and expected revisions serialize one controller only. The storage contract has no CAS; cross-process exclusive ownership is not provided.",
  recovery: "Starting, running, connection_lost, and unknown attempts are never retried here. Cancelled and timeout attempts require explicit termination confirmation before newAttempt.",
  delivery: "Terminal events retain a stable event ID and a bounded delivery state. This module does not dispatch events or claim exactly-once execution.",
  scanPagination: "The injected adapter uses lexicographic storage-key cursors: entries are strictly ordered after `after`, and a supplied `next` equals the final returned key. Native OpenCode KV compatibility remains unverified.",
})
