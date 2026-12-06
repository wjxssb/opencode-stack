// Failure Governor: bounds how an agent may retry a failing Blender write. Per session and subgoal.
//
//   failure fingerprint = op kind + normalized error class/detail + targets + the targets' pre-edit state digest
//   (a content digest, not the revision counter: a reverted attempt leaves the scene in the same state, and a
//   monotonic revision would make every retry look new).
//
//   OK ──fail──▶ REFLECT ──same fingerprint again──▶ STRATEGY_INVALIDATED ──third failure of the class──▶ NEEDS_REPLAN
//    ▲             │ (next write must carry `reflection`)  │ (writes refused until an inspect / see / lookup /
//    │             │                                       │  revert / job-log happened after the failure)
//    └──success────┴───────────────────────────────────────┘
//   consecutive failed writes on one subgoal ≥ budget (default 4) ──▶ NEEDS_REPLAN; a second exhaustion after a
//   replan ──▶ NEEDS_HUMAN (no more writes for that subgoal until the user speaks again).
//   An operation whose outcome is unknown (connection lost, still running at its deadline) blocks every write of
//   the session until blender_job resolves it: a write is never re-sent blind.
import { createHash } from 'node:crypto'

export const DEFAULT_BUDGET = 4

const digest = (v) => createHash('sha256').update(JSON.stringify(v)).digest('hex').slice(0, 12)
const norm = (s) => String(s ?? '').replace(/0x[0-9a-f]+/gi, '0x').replace(/\b\d+(\.\d+)?\b/g, 'N').replace(/\s+/g, ' ').trim().slice(0, 200)

/** The class + detail of a failure, normalized so that cosmetic code changes do not make it look new. */
export function failureKey(error) {
  const code = error?.code || 'UNKNOWN'
  const d = error?.details || {}
  let detail
  switch (code) {
    case 'BPY_API_MISMATCH':
      detail = [d.type, d.missing, d.value, d.key].filter(Boolean).join('.') || norm(error.message)
      break
    case 'CONTEXT_INCORRECT':
      detail = [d.operator, d.context?.mode].filter(Boolean).join('@')
      break
    case 'OBJECT_NOT_FOUND':
      detail = d.name || d.key || norm(error.message)
      break
    case 'PYTHON_SYNTAX':
      detail = norm(error.message)
      break
    case 'VERIFY_REFUTED':
      detail = (d.refuted || []).map((r) => `${r.kind}:${r.object || r.path || ''}`).sort().join(',')
      break
    default:
      detail = [d.exception, norm(error.message), norm(d.root?.code)].filter(Boolean).join('|')
  }
  return { cls: code, detail }
}

export class Governor {
  constructor({ budget = DEFAULT_BUDGET } = {}) {
    this.budget = budget
    this.sessions = new Map()
  }

  session(sessionID) {
    let s = this.sessions.get(sessionID)
    if (!s) {
      s = { subgoals: new Map(), inFlight: new Map(), events: 0 }
      this.sessions.set(sessionID, s)
    }
    return s
  }

  subgoal(sessionID, name) {
    const s = this.session(sessionID)
    const key = String(name || 'default').slice(0, 80)
    let g = s.subgoals.get(key)
    if (!g) {
      g = { name: key, status: 'OK', attempts: 0, consecutive: 0, fp: {}, cls: {}, history: [], investigated: 0, replans: 0,
            lastFailure: null, failedPayloads: new Set() }
      s.subgoals.set(key, g)
    }
    return g
  }

  /** inspect / see / lookup / txn revert / job log: evidence gathered after a failure. */
  investigated(sessionID, kind) {
    const s = this.session(sessionID)
    s.events++
    for (const g of s.subgoals.values()) if (g.lastFailure) g.investigated++
  }

  /** User spoke again: NEEDS_HUMAN subgoals may be tried again (their counters start over). */
  userTurn(sessionID) {
    const s = this.session(sessionID)
    for (const g of s.subgoals.values()) {
      if (g.status === 'NEEDS_HUMAN') Object.assign(g, { status: 'OK', consecutive: 0, fp: {}, cls: {}, replans: 0, lastFailure: null, failedPayloads: new Set() })
    }
  }

  replan(sessionID, subgoal, plan) {
    const g = this.subgoal(sessionID, subgoal)
    if (g.status !== 'NEEDS_REPLAN') return { ok: false, status: g.status, why: 'replan is only needed (and accepted) after NEEDS_REPLAN' }
    if (!plan || String(plan).trim().length < 20) return { ok: false, status: g.status, why: 'give the new plan: what you will do differently and why (≥ 20 characters)' }
    Object.assign(g, { status: 'OK', consecutive: 0, fp: {}, cls: {}, lastFailure: null, investigated: 0 })
    g.replans++
    g.history.push({ t: Date.now(), event: 'replan', plan: String(plan).slice(0, 500) })
    return { ok: true, status: g.status, replans: g.replans }
  }

  /** Before a write: may it run? Returns null (yes) or a refusal {code, message, next_action, governor}. */
  check(sessionID, subgoal, args) {
    const s = this.session(sessionID)
    const g = this.subgoal(sessionID, subgoal)
    const view = this.view(g)
    if (s.inFlight.size) {
      const [opId, op] = [...s.inFlight.entries()][0]
      return { code: 'OPERATION_IN_FLIGHT', message: `operation ${opId} (${op.intent || op.tool}) has an unknown or running outcome`,
               next_action: `Resolve it first: blender_job {op:"status", operation_id:"${opId}"} (or "wait"). Never re-send a write whose outcome is unknown.`,
               governor: view, details: { operation_id: opId, since: op.since, state: op.state } }
    }
    if (g.status === 'NEEDS_HUMAN')
      return { code: 'NEEDS_HUMAN', message: `subgoal "${g.name}" exhausted its retry budget twice`, governor: view,
               next_action: 'Stop writing for this subgoal. Report what failed (with the evidence) and ask the user how to proceed.' }
    if (g.status === 'NEEDS_REPLAN')
      return { code: 'NEEDS_REPLAN', message: `subgoal "${g.name}" is blocked after ${g.consecutive} failed writes`, governor: view,
               next_action: 'Re-plan: blender_control {op:"replan", subgoal, plan} stating the new approach and why the old one failed; or change subgoal only if the goal itself changed.' }
    if (args?.payloadDigest && g.failedPayloads.has(args.payloadDigest))
      return { code: 'STRATEGY_INVALIDATED', message: 'this exact edit (same code/ops) already failed on this subgoal; it was not run again',
               governor: view, next_action: 'Change the approach (different API, ops instead of code, another order), or inspect/lookup first.' }
    if (g.status === 'STRATEGY_INVALIDATED' && g.investigated === 0)
      return { code: 'STRATEGY_INVALIDATED', message: `the same failure happened twice (${g.lastFailure?.cls}: ${g.lastFailure?.detail})`,
               governor: view,
               next_action: 'Do not try the same strategy again. First gather new evidence: blender_inspect the state it names, blender_lookup the real API, read the full log (blender_lookup kind:"log"), or revert; then change the approach.' }
    if (g.lastFailure && !args?.reflection)
      return { code: 'REFLECTION_REQUIRED', message: `the last write on "${g.name}" failed (${g.lastFailure.cls}); a retry must say what changes`,
               governor: view,
               next_action: 'Resend with reflection: {cause: "<why it failed>", evidence: "<what you checked>", change: "<what is different now>"}.' }
    return null
  }

  /** After a write. outcome: 'success' | 'failure' | 'pending' | 'refused' (gate refusals do not count). */
  record(sessionID, subgoal, { outcome, error, targets, preDigest, tool = 'edit', opId, payloadDigest }) {
    const g = this.subgoal(sessionID, subgoal)
    if (outcome === 'refused') return this.view(g)
    g.attempts++
    if (outcome === 'success' || outcome === 'pending') {
      Object.assign(g, { status: 'OK', consecutive: 0, lastFailure: null, investigated: 0 })
      g.history.push({ t: Date.now(), event: outcome, opId })
      return this.view(g)
    }
    const { cls, detail } = failureKey(error)
    const fingerprint = digest({ tool, cls, detail, targets: [...(targets || [])].sort(), pre: preDigest || null })
    g.fp[fingerprint] = (g.fp[fingerprint] || 0) + 1
    const classKey = `${cls}|${[...(targets || [])].sort().join(',')}`
    g.cls[classKey] = (g.cls[classKey] || 0) + 1
    g.consecutive++
    if (payloadDigest) g.failedPayloads.add(payloadDigest)
    g.lastFailure = { fingerprint, cls, detail, t: Date.now(), opId }
    g.investigated = 0
    g.history.push({ t: Date.now(), event: 'failure', fingerprint, cls, detail, opId })
    if (g.consecutive >= this.budget) g.status = g.replans >= 1 ? 'NEEDS_HUMAN' : 'NEEDS_REPLAN'
    else if (g.cls[classKey] >= 3) g.status = 'NEEDS_REPLAN'
    else if (g.fp[fingerprint] >= 2) g.status = 'STRATEGY_INVALIDATED'
    else g.status = 'REFLECT'
    return { ...this.view(g), fingerprint, same_failure_count: g.fp[fingerprint], same_class_count: g.cls[classKey] }
  }

  view(g) {
    return { subgoal: g.name, status: g.status, attempts: g.attempts, consecutive_failures: g.consecutive, budget: this.budget,
             replans: g.replans, last_failure: g.lastFailure ? { cls: g.lastFailure.cls, detail: g.lastFailure.detail } : null }
  }

  inFlight(sessionID) {
    return this.session(sessionID).inFlight
  }

  /** Durable form of one session (survives an OpenCode restart). */
  export(sessionID) {
    const s = this.session(sessionID)
    return {
      subgoals: [...s.subgoals.values()].map((g) => ({ ...g, failedPayloads: [...g.failedPayloads], history: g.history.slice(-20) })),
      inFlight: [...s.inFlight.entries()],
    }
  }

  import(sessionID, data) {
    const s = this.session(sessionID)
    for (const g of data?.subgoals || []) s.subgoals.set(g.name, { ...g, failedPayloads: new Set(g.failedPayloads || []) })
    for (const [k, v] of data?.inFlight || []) s.inFlight.set(k, v)
  }
}
