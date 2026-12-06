// Backend-neutral operation kernel. No second queue, ledger or transaction store:
// state and recovery remain owned by the selected application's adapter.
import path from 'node:path'
import { pathToFileURL } from 'node:url'
export { descriptor as BLENDER } from '../adapters/blender.mjs'

const error = (code, message, extra = {}) => ({ ok: false, text: `${code}: ${message}`, structured: { state: 'REJECTED', code, reason: message, next_action: message, error: { code, message }, ...extra } })
// The exact call that resolves an unknown outcome. Without a recorded id, the application's own report that nothing of
// ours is queued or running settles it (model_job status/wait_idle): a gate nothing can clear is a dead session.
const unknownNext = (fb, app) => fb?.operation_id
  ? `Check it first: model_job {op:"status", operation_id:"${fb.operation_id}"} (read-only). Do not repeat the change before that.`
  : `No operation id was recorded for it. Run model_job {op:"status"}: once ${app} reports nothing of ours queued or running, this clears; ` +
    'then inspect the scene before repeating any change.'
const hostMessage = (e) => `${e?.name && e.name !== 'Error' ? `${e.name}: ` : ''}${e?.message ?? e}`
const appName = (d) => d.name || `${d.id.charAt(0).toUpperCase()}${d.id.slice(1)}`
const mutation = (verb, a) => verb === 'edit' || verb === 'txn' && ['accept', 'revert', 'checkpoint'].includes(a.op)
  || verb === 'history' && ['restore', 'checkpoint'].includes(a.op) || verb === 'control' && ['pause', 'lease_release'].includes(a.op)
const required = ['revision', 'checkpoint', 'operationRecovery', 'measurements', 'frames']

export class ModelingKernel {
  constructor(adapter, descriptor, tools) {
    if (descriptor?.schema !== 1 || !/^[a-z][a-z0-9-]{1,60}$/.test(descriptor.id || '')) throw new Error('Invalid modeling adapter descriptor')
    for (const method of ['call', 'session', 'persist', 'contextValue']) if (typeof adapter?.[method] !== 'function') throw new Error(`Adapter missing ${method}`)
    if (!Array.isArray(tools) || tools.some(t => !/^model_[a-z_]+$/.test(t.name)) || new Set(tools.map(t => t.name)).size !== tools.length) throw new Error('Invalid or duplicate modeling tool names')
    this.adapter = adapter
    this.descriptor = descriptor
    this.tools = tools
    this.activeWrites = new WeakSet()
  }
  get sessions() { return this.adapter.sessions }
  get bridge() { return this.adapter.bridge }
  get governor() { return this.adapter.governor }
  get ledger() { return this.adapter.ledger }
  async contextValue(id) {
    const value = await this.adapter.contextValue(id)
    const report = this.adapter.session(id).operationFeedback || null
    return { ...value, operation_feedback: report,
      task_acceptance: report?.dependent_write_allowed === false ? 'NOT_PROVEN' : 'REQUIRES_TASK_EVIDENCE',
      ...(report?.dependent_write_allowed === false ? { next_action: 'Resolve this operation feedback before dependent changes or a completion claim.' } : {}) }
  }
  close() { return this.adapter.close?.() ?? this.adapter.bridge?.close() }

  async call(tool, args = {}, ctx = {}) {
    if (!this.tools.some(t => t.name === tool)) return error('UNSUPPORTED_OPERATION', `The selected ${this.descriptor.id} adapter does not expose ${tool}.`)
    const verb = tool.slice(6), id = ctx.sessionID || 'default'
    const session = this.adapter.session(id)
    const prior = session.operationFeedback
    const write = mutation(verb, args)
    if (write && prior?.needs_visual_review && !(verb === 'txn' && args.op === 'revert')) return error('VISUAL_FEEDBACK_REQUIRED',
      'Inspect a returned frame of the current revision, then use model_verify visual_verdict with observation_id, verdict and reason before another change.')
    // Unknown writes must be resolved by their operation id; reading a new revision alone
    // cannot attest whether the original operation was applied.
    if (write && prior?.state === 'UNKNOWN') return error('OPERATION_OUTCOME_UNKNOWN',
      `An earlier change${prior.operation_id ? ` (${prior.operation_id})` : ''} has an unknown outcome. ${unknownNext(prior, appName(this.descriptor))}`, { operation_feedback: prior })
    if (write && ['RUNNING', 'QUEUED'].includes(prior?.state)) return error('OPERATION_IN_FLIGHT', 'Use model_job with the original operation_id before another change.')
    if (verb === 'edit' && ['VERIFYING', 'REFUTED', 'NEEDS_HUMAN'].includes(prior?.state) && !['cause', 'evidence', 'change'].every(k => typeof args.reflection?.[k] === 'string' && args.reflection[k].trim())) return error('PENDING_FEEDBACK', 'Resolve the preceding verification, or supply reflection {cause,evidence,change} for a corrective edit.')
    if (write && required.some(k => this.descriptor.capabilities?.[k] !== true)) return error('BACKEND_CAPABILITY_MISSING',
      'This adapter cannot supply the required revision, checkpoint, recovery, measurements and frames contract. Use inspect; writes are disabled.')
    // One adapter call at a time per session. This uses the existing session record, not a new scheduler.
    if (write && this.activeWrites.has(session)) return error('OPERATION_IN_FLIGHT', 'Wait for the preceding operation feedback before writing again.')
    if (write) this.activeWrites.add(session)
    const started = Date.now()
    try {
      // The application already verified this edit's measurements. The remaining
      // gate is the model's explicit visual acknowledgement, recorded in the same ledger.
      if (verb === 'verify' && prior?.needs_visual_review && this.descriptor.visualReview === 'kernel_ack' && args.visual_verdict) {
        const inspected = await this.adapter.call('model_inspect', {}, ctx)
        if (!inspected.ok || ['UNKNOWN', 'RUNNING', 'QUEUED'].includes(inspected.structured?.state)) return error('CURRENT_STATE_UNAVAILABLE', 'Inspect current application state before reviewing retained pixels.')
        if (args.predicates?.length) {
          const checked = await this.adapter.call('model_verify', { predicates: args.predicates }, ctx)
          if (!checked.ok || checked.structured?.verdict !== 'SUPPORTED') {
            session.operationFeedback = { ...prior, state: 'REFUTED', needs_visual_review: false, dependent_write_allowed: false }
            this.adapter.persist(id)
            return { ...checked, structured: { ...checked.structured, operation_feedback: session.operationFeedback } }
          }
        }
        const vv = args.visual_verdict
        const frame = prior.frames?.find(f => f.id === vv.observation_id)
        if (!frame || prior.instance !== session.instance || frame.revision !== session.revision || prior.revision !== session.revision || !String(vv.reason || '').trim()) return error('STALE_VISUAL_EVIDENCE', 'Use model_see for the current revision and cite that observation with a reason.')
        if (!['SUPPORTED', 'REFUTED'].includes(vv.verdict)) return error('INVALID_VISUAL_VERDICT', 'Use SUPPORTED or REFUTED with the observed evidence and a reason.')
        if (vv.verdict !== 'SUPPORTED') {
          const report = { ...prior, state: 'REFUTED', needs_visual_review: false, dependent_write_allowed: false }
          session.operationFeedback = report
          this.adapter.ledger.append(id, { tool: 'model_verify', visual_review: vv, operation_feedback: report })
          this.adapter.persist(id)
          return error('VISUAL_MISMATCH', 'Revert or make a corrective edit with reflection explaining the observed mismatch.', { operation_feedback: report })
        }
        const report = { ...prior, state: 'ACCEPTED', needs_visual_review: false, dependent_write_allowed: true,
          visual_review: { observation_id: vv.observation_id, reason: vv.reason, authority: 'model_reported', perception: 'NOT_INDEPENDENTLY_PROVEN' } }
        session.operationFeedback = report
        this.adapter.ledger.append(id, { tool: 'model_verify', operation_feedback: report })
        this.adapter.persist(id)
        return { ok: true, text: 'ACCEPTED: application measurements verified and current-revision visual review recorded.', structured: { state: 'ACCEPTED', operation_feedback: report } }
      }
      const result = await this.adapter.call(tool, args, ctx)
      const data = result.structured || {}
      const state = data.state || data.txn?.state || (data.verdict === 'UNRESOLVED' ? 'VERIFYING' : data.verdict === 'REFUTED' ? 'REFUTED' : result.ok ? 'RETURNED' : 'ERROR')
      const blocked = ['UNKNOWN', 'RUNNING', 'QUEUED', 'VERIFYING', 'REFUTED', 'NEEDS_HUMAN'].includes(state)
      const report = { schema: 1, backend: this.descriptor.id, representation: this.descriptor.representation,
        operation_id: data.operation_id || null, call_id: ctx.callID || null, operation: verb, mutation: write,
        instance: session.instance || data.header?.instance || null,
        revision: data.scene_revision ?? data.header?.scene_revision ?? session.revision ?? null,
        state, verification: data.verification || data.verdict || null, audit: data.audit || null,
        checkpoint: data.step ?? data.txn?.step ?? null,
        frames: (data.observations || []).map(o => ({ id: o.id, revision: o.scene_revision, sha256: o.png_sha256 || o.frame_hash })),
        media_stage: 'attached_by_adapter', model_perception: 'NOT_PROVEN',
        dependent_write_allowed: !blocked, duration_ms: Date.now() - started }
      if ((write || verb === 'verify') && ['ACCEPTED', 'RESTORED', 'REVERTED'].includes(state) && this.descriptor.visualReview === 'kernel_ack') {
        report.application_state = state
        report.state = 'VERIFYING'
        report.needs_visual_review = true
        report.dependent_write_allowed = false
        if (!report.frames.length && prior?.revision === report.revision) report.frames = prior.frames || []
      }
      if (verb === 'verify' && prior?.needs_visual_review && this.descriptor.visualReview === 'kernel_ack') {
        report.state = data.verdict === 'REFUTED' ? 'REFUTED' : 'VERIFYING'
        report.needs_visual_review = data.verdict !== 'REFUTED'
        report.dependent_write_allowed = false
        report.frames = prior.frames || []
        report.application_state = prior.application_state
      }
      if (verb === 'see' && prior?.needs_visual_review && report.revision === prior.revision) {
        session.operationFeedback = { ...prior, frames: report.frames }
      }
      // A read-only health/lookup call cannot clear an uncertain mutation.
      const resolvesPrior = verb === 'job' && args.operation_id && args.operation_id === prior?.operation_id && !blocked && state !== 'ERROR'
      // Nor can it vouch for one; but when the operation cannot be looked up (no id was recorded, or its id is absent
      // from the application's journal after a restart or pruning) and the application reports nothing of ours queued
      // or running, it can no longer act. Whether it ran is in the document itself, so the next step is an inspect.
      const settles = verb === 'job' && prior?.state === 'UNKNOWN' && !args.job_id && result.ok && data.quiescent === true
        && (prior.operation_id ? args.operation_id === prior.operation_id && state === 'UNKNOWN' : !args.operation_id)
      if (settles) Object.assign(report, { state: 'SETTLED', dependent_write_allowed: true,
        settled: { operation_id: prior.operation_id || null, host_error: prior.host_error || null,
                   how: prior.operation_id ? 'absent from the application journal; nothing of ours queued or running' : 'no id recorded; nothing of ours queued or running' } })
      const verificationUpdate = verb === 'verify' && prior && prior.revision === report.revision
        && ['ACCEPTED', 'VERIFYING', 'REFUTED', 'UNKNOWN', 'NEEDS_HUMAN'].includes(report.state)
      if (verificationUpdate && !report.operation_id) report.operation_id = prior.operation_id
      const notApplied = ['REJECTED', 'REFUSED', 'NOT_EXECUTED'].includes(state)
      if (notApplied && prior?.dependent_write_allowed === false) report.dependent_write_allowed = false
      if (write && !notApplied || resolvesPrior || verificationUpdate || settles) session.operationFeedback = report
      // The outcome is known whether or not it reaches the disk; a failed save must not turn it into an unknown one.
      let saved = true
      try { this.adapter.persist(id) } catch { saved = false }
      const structured = { ...data, operation_feedback: report, backend: this.descriptor }
      const decorated = { ...result, text: `${result.text}\nfeedback: ${report.state}; backend=${this.descriptor.id}; revision=${report.revision}; ${!report.dependent_write_allowed ? 'inspect/verify/recover before dependent changes' : 'inspect the returned evidence before the next change'}` +
        `${settles ? `\nsettled: the earlier change${prior.operation_id ? ` ${prior.operation_id}` : ''} can no longer act. Whether it ran shows in the scene: model_inspect before repeating it.` : ''}` +
        `${saved ? '' : '\nnote: this session\'s modeling state could not be saved to disk; it holds until OpenCode restarts.'}`, structured }
      return decorated
    } catch (e) {
      const msg = hostMessage(e)
      // Nothing left this process: the application was never asked, so nothing is uncertain and no gate is set.
      if (write && e?.not_sent) return error('NOT_EXECUTED',
        `${tool} failed inside OpenCode before anything was sent to ${appName(this.descriptor)} (${msg}). Nothing changed; continue from your last result.`, { state: 'NOT_EXECUTED' })
      if (write) {
        session.operationFeedback = { schema: 1, backend: this.descriptor.id, state: 'UNKNOWN', operation_id: e?.operation_id || null, operation: verb,
                                      call_id: ctx.callID || null, instance: session.instance ?? null, revision: session.revision ?? null,
                                      dependent_write_allowed: false, host_error: msg }
        try { this.adapter.persist(id) } catch {}
      }
      return error(write ? 'OPERATION_OUTCOME_UNKNOWN' : 'ADAPTER_ERROR', write
        ? `${tool} was sent to ${appName(this.descriptor)}, but OpenCode failed before its outcome was known (${msg}). ${unknownNext(session.operationFeedback, appName(this.descriptor))}`
        : `${tool} failed inside OpenCode (${msg}). It is a read: nothing changed.`,
        write ? { state: 'UNKNOWN', operation_feedback: session.operationFeedback } : {})
    } finally { if (write) this.activeWrites.delete(session) }
  }
}

export async function createModelingRuntime(options = {}) {
  let module
  if (!options.backend || options.backend === 'blender') module = await import('../adapters/blender.mjs')
  else if (options.backend === 'openscad') module = await import('../adapters/openscad.mjs')
  else {
    // Adapter selection is trusted host configuration, never a model-supplied tool argument.
    if (!options.adapterModule || !path.isAbsolute(options.adapterModule)) throw new Error('An absolute adapterModule is required for an external modeling backend')
    module = await import(pathToFileURL(options.adapterModule).href)
  }
  const adapter = await module.createAdapter(options)
  if (module.descriptor?.id !== (options.backend || 'blender')) throw new Error('Configured backend does not match adapter identity')
  return new ModelingKernel(adapter, module.descriptor, module.tools)
}
