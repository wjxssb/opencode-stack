// The Blender orchestrator: one implementation of the ten tools for every entry (OpenCode plugin, MCP adapter).
//
// Blender owns the facts (revisions, fingerprints, checkpoints, predicates, gates); this layer owns what is about
// the agent and its session: the Failure Governor, which frames a session's model already has, the complexity
// gate, operation ids and their recovery, the evidence ledger, compact output and the rolling session state.
import { execFile, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { BridgeClient, newOperationId, probePort, DEFAULT_PORT, defaultTokenFile } from './bridge.mjs'
import { Governor, DEFAULT_BUDGET } from './governor.mjs'
import { FrameLedger } from './frames.mjs'
import { Ledger, defaultLedgerRoot } from './ledger.mjs'
import { JobManager } from './jobs.mjs'
import { HELP, TOOLS } from './tools.mjs'
import { normalizeArgs } from './normalize.mjs'
import { traceOf } from './trace.mjs'

export const VERSION = '1.8.0'
const WAIT_MS = 60_000           // how long one tool call waits for Blender before answering RUNNING (a yield, not a failure)
const LAUNCH_WAIT_MS = 90_000    // a cold Blender start with add-ons and shader compilation; the bridge listens once registered
export const GUI_UNIT = 'opencode-blender-gui'  // the transient user unit a launched Blender runs in (outside opencode.service)
// Captures in MATERIAL / RENDERED shading compile EEVEE shaders on first use and are slow on software GL (llvmpipe:
// 20–43 s per 560 px frame, measured); the main thread is blocked for the draw either way, so waiting inside the call
// costs nothing and saves the model a round trip through blender_job wait.
const SLOW_CAPTURE_WAIT_MS = 150_000
const JOB_WAIT_MS = 600_000          // a headless job never blocks Blender: one call may wait for it up to 10 min (progress reported)
const AUDIT_GUI_BUDGET_S = 5         // main-thread seconds for blender_audit on the changed objects (the whole scene goes headless)
const TRACKED = 400                  // object names remembered per session (changed by its edits)
const SLOW_SHADING = new Set(['MATERIAL', 'RENDERED'])
const SOFT_LINES = 20            // the user's limit for "a simple edit": more needs a justification
const HARD_INLINE_LINES = 200    // beyond this, code goes into a file (script_path + sha256), never inline
const BUSY_ABSORB_MS = 3_000     // a main-thread block shorter than this is waited out instead of reported
const GATE_CODES = new Set(['STALE_CONTEXT', 'STALE_TARGET', 'HUMAN_ACTIVE', 'LEASED', 'AI_PAUSED', 'RENDER_BUSY',
  'MAIN_THREAD_BUSY', 'PENDING_EDIT', 'SNAPSHOT_FAILED'])
// The bridge write that IS each tool's change: once Blender answered it, that answer is the tool's outcome. (A job's
// checkpoint only prepares the job, so a job that then fails to start is an error, not an answered change.)
const PRIMARY_WRITE = { blender_edit: 'edit', blender_txn: 'txn', blender_history: 'history', blender_verify: 'txn' }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const sha = (v) => createHash('sha256').update(typeof v === 'string' ? v : JSON.stringify(v)).digest('hex')

export function logicalLines(code) {
  return String(code || '').split('\n').filter((l) => l.trim() && !l.trim().startsWith('#')).length
}

function unsafeReadPredicate(value) {
  const predicates = Array.isArray(value) ? value : value ? [value] : []
  return predicates.some(p => p && typeof p === 'object' && (p.kind === 'expr' || 'expr' in p || 'datablock' in p))
}

/** What an edit does AND what it checks: changed verify predicates make a different edit (an identical re-send
 *  with corrected expectations was refused as "the same edit" on 2026-10-22). */
export function payloadDigest(args) {
  const checks = { verify: args.verify || null, on_refuted: args.on_refuted || null }
  if (args.ops) return sha({ ops: args.ops, code: args.code || null, ...checks }).slice(0, 16)
  if (args.code) return sha({ code: String(args.code).split('\n').map((l) => l.replace(/#.*$/, '').trim()).filter(Boolean).join('\n'), ...checks }).slice(0, 16)
  if (args.script_path) return sha({ script: `${args.script_path}@${args.script_sha256 || ''}`, ...checks }).slice(0, 16)
  return null
}

export class BlenderRuntime {
  constructor(options = {}) {
    this.options = options
    this.bridge = options.bridge || new BridgeClient({ host: options.host || '127.0.0.1', port: Number(options.port || process.env.OBB_PORT || DEFAULT_PORT),
                                                       tokenFile: options.tokenFile, client: options.client || 'opencode-blender' })
    this.governor = new Governor({ budget: options.budget || DEFAULT_BUDGET })
    this.frames = new FrameLedger()
    this.ledger = new Ledger({ root: options.ledgerRoot || defaultLedgerRoot() })
    this.jobs = new JobManager({ root: this.ledger.root, blender: options.blender, scope: options.jobScope ?? true })
    this.waitMs = options.waitMs || WAIT_MS
    this.slowWaitMs = options.slowCaptureWaitMs || SLOW_CAPTURE_WAIT_MS
    this.sessions = new Map()
    this.lookupCache = new Map()
    this.legacyPort = Number(options.legacyPort || 9876)
    this.pendingReads = new Map()  // operation_id → { sessionID, tool, finish(r) } for reads that outlived their wait
    this.jobWaitMs = options.jobWaitMs || JOB_WAIT_MS
    // sessionID → the write request of the call in progress: what was sent, its operation id and, once Blender answered,
    // that answer. A failure in this layer after the answer must not turn a known outcome into an unknown one.
    this.writes = new Map()
    this.launchWaitMs = options.launchWaitMs || LAUNCH_WAIT_MS
  }

  session(id) {
    let s = this.sessions.get(id)
    if (!s) {
      s = { used: false, header: null, revision: null, contextRevision: null, instance: null, digests: {}, pending: null,
            lastAccepted: null, lastVerification: null, lastFailure: null, rollback: null, goal: null, calls: 0,
            changed: [], sinceRender: [], lastRender: null, lastAudit: null, auditPending: {}, acceptedFindings: {} }
      this.sessions.set(id, s)
      this.restore(id, s)
    }
    return s
  }

  /** Session state survives an OpenCode restart (the conversation does): runtime fields, governor, delivered frames. */
  stateFile(id) {
    return path.join(this.ledger.root, 'sessions', `${String(id).replace(/[^A-Za-z0-9_.-]/g, '_').slice(0, 120)}.json`)
  }

  restore(id, s) {
    try {
      const data = JSON.parse(fs.readFileSync(this.stateFile(id), 'utf8'))
      Object.assign(s, data.session || {})
      for (const [k, v] of Object.entries({ changed: [], sinceRender: [], auditPending: {}, acceptedFindings: {} })) if (!s[k]) s[k] = v
      this.governor.import(id, data.governor)
      this.frames.import(id, data.frames)
    } catch {}
  }

  persist(id) {
    const s = this.sessions.get(id)
    if (!s || !s.used) return
    const file = this.stateFile(id)
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
    const tmp = `${file}.${process.pid}.tmp`
    fs.writeFileSync(tmp, JSON.stringify({ session: s, governor: this.governor.export(id), frames: this.frames.export(id) }), { mode: 0o600 })
    fs.renameSync(tmp, file)
  }

  // ------------------------------------------------------------------ plumbing

  async rpc(op, params, sessionID, { operationId, write = false, waitMs } = {}) {
    const started = Date.now()
    const deadline = started + (waitMs || this.waitMs)
    const opId = write ? operationId || newOperationId() : operationId
    const sent = write ? this.noteWrite(sessionID, op, opId) : null
    for (;;) {
      const r = await this.bridge.request(op, { ...params, session: sessionID }, { operationId: opId, deadlineMs: Math.max(500, deadline - Date.now()) })
      // Refused before it was queued because the main thread is blocked: nothing ran, so asking again is safe. Only a
      // short hiccup is absorbed here; a render (RENDER_BUSY) or a long block goes back to the model at once, with
      // blender_job wait_idle as the explicit way to wait.
      if (!r.ok && r.state === 'REFUSED' && r.error?.code === 'MAIN_THREAD_BUSY' && Date.now() < Math.min(deadline - 400, started + BUSY_ABSORB_MS)) {
        await sleep(250)
        continue
      }
      const out = r.transport === 'closed' && opId ? await this.recover(opId, sessionID, r) : { ...r, operation_id: r.operation_id || opId }
      // Definitive = Blender answered with an outcome (or the request never left this process); RUNNING/UNKNOWN are not.
      if (sent) Object.assign(sent, { definitive: !out.pending && out.state !== 'UNKNOWN', out })
      return out
    }
  }

  /** Record a write request of the call in progress before it is sent (see `writes`). */
  noteWrite(sessionID, op, operationId) {
    const rec = { op, operation_id: operationId || null, definitive: false, out: null }
    const list = (this.writes ||= new Map()).get(sessionID)
    if (list) list.push(rec)
    else this.writes.set(sessionID, [rec])
    return rec
  }

  /** This layer threw while handling a call. When Blender had already answered the call's own write, that answer is the
   *  outcome: return it plainly instead of letting the caller record an unknown outcome (2026-11-07: a reply formatter
   *  crashed after Blender ACCEPTED a txn, and every later edit was refused as "unknown"). Otherwise the error carries
   *  the operation id that was sent, or says that nothing was sent, so an unknown outcome can always be resolved. */
  afterHostError(sessionID, tool, e) {
    const err = e instanceof Error ? e : new Error(String(e))
    const why = `${err.name}: ${err.message}`
    const sent = this.writes?.get(sessionID) || []
    try {
      this.ledger.append(sessionID, { tool, host_error: why, stack: String(err.stack || '').split('\n').slice(1, 5).map((l) => l.trim()).join(' | '),
                                      writes: sent.map((w) => ({ op: w.op, operation_id: w.operation_id, definitive: w.definitive })) })
    } catch {}
    if (!sent.length) {
      err.not_sent = true
      throw err
    }
    const own = sent.find((w) => w.op === PRIMARY_WRITE[tool])
    if (!own?.definitive) {
      err.operation_id = (own || sent[sent.length - 1]).operation_id
      throw err
    }
    const r = own.out
    if (r.ok) {
      const v = r.result && typeof r.result === 'object' ? r.result : {}
      const state = v.state ?? v.txn?.state ?? 'RETURNED'
      return ok(`${tool}: Blender answered ${state}${v.txn?.txn_id ? ` for ${v.txn.txn_id}` : ''} (operation ${own.operation_id})` +
                `${v.header ? ` · now ${header(v.header)}` : ''}. OpenCode could not lay out the rest of that answer (${why}); ` +
                'the state above is Blender\'s own, so nothing needs repeating.', { ...v, operation_id: own.operation_id, host_error: why })
    }
    const code = r.error?.code || 'ERROR'
    return fail(`${tool}: ${r.transport === 'connect' ? 'not sent' : 'Blender answered'} ${code}${r.error?.message ? ` — ${r.error.message}` : ''} (operation ${own.operation_id}). ` +
                `OpenCode could not lay out the rest (${why}).${r.error?.next_action ? `\nnext: ${r.error.next_action}` : ''}`,
                r.error || { code, message: why }, { state: r.state || 'ERROR', operation_id: own.operation_id, host_error: why })
  }

  /** The connection dropped while `opId` was in flight: ask Blender what became of it before anything else. */
  async recover(opId, sessionID, original) {
    for (let i = 0; i < 3; i++) {
      await sleep(200 * (i + 1))
      const st = await this.bridge.request('op_wait', { operation_id: opId, deadline_ms: Math.max(500, this.waitMs / 2) })
      if (!st.ok) continue
      const v = st.result
      if (v.state === 'SUCCEEDED') return { ok: true, result: v.result, operation_id: opId, recovered: true, state: v.state }
      if (v.state === 'FAILED') return { ok: false, error: v.error, operation_id: opId, recovered: true, state: v.state }
      if (v.state === 'UNKNOWN') return { ok: false, operation_id: opId, state: 'UNKNOWN',
        error: { code: 'TIMEOUT_UNKNOWN', message: 'The operation is absent from the current journal; it may have run before pruning or an application restart.',
          next_action: 'Do not replay. Inspect current state and retained checkpoints before deciding how to recover.' } }
      return { ok: true, pending: true, operation_id: opId, state: v.state, result: { state: v.state, operation_id: opId } }
    }
    return { ok: false, operation_id: opId, state: 'UNKNOWN',
             error: { code: 'TIMEOUT_UNKNOWN', message: `lost contact with Blender while ${opId} was in flight; its outcome is unknown`,
                      next_action: `Do NOT re-send. When Blender is reachable, check blender_job {op:"status", operation_id:"${opId}"}.` } }
  }

  touch(sessionID, header) {
    const s = this.session(sessionID)
    s.used = true
    s.calls++
    if (header) {
      s.header = header
      s.revision = header.scene_revision ?? s.revision
      s.contextRevision = header.context_revision ?? s.contextRevision
      s.instance = header.instance ?? s.instance
    }
    return s
  }

  async diagnose(sessionID) {
    const bridgeUp = await probePort(this.bridge.port)
    const legacyUp = await probePort(this.legacyPort)
    if (bridgeUp) return { reachable: true }
    const reopen = legacyUp ? [] : this.recoveryCandidates(sessionID)
    return {
      reachable: false,
      why: legacyUp
        ? `Blender is running with only the legacy "MCP for Blender" add-on (port ${this.legacyPort}); the OpenCode Blender Bridge add-on is not enabled.`
        : `Nothing listens on port ${this.bridge.port}: Blender is not running, or the OpenCode Blender Bridge add-on is disabled.`,
      next_action: legacyUp
        ? 'Enable the configured OpenCode Blender Bridge in Blender (Preferences → Add-ons), then inspect again through this tool surface.'
        : 'Start it with blender_control {op:"launch"} (add file:"/abs/path/scene.blend" to open a scene). It opens the Blender ' +
          'window with the bridge and returns once the bridge answers; do not start Blender from a shell.' +
          (reopen.length ? ` To continue the earlier scene: file:"${reopen[0].path}" (${reopen[0].kind}).` : ''),
      ...(reopen.length ? { reopen } : {}),
    }
  }

  /** Files an earlier scene can be reopened from once Blender is gone: the session's saved .blend, then Blender's own
   *  autosaves and quit.blend, newest first (2026-11-07: the wings lost with a killed Blender were in its autosave,
   *  and nothing said so). Names and times only; nothing is opened. */
  recoveryCandidates(sessionID) {
    const out = []
    const file = this.sessions.get(sessionID)?.header?.file
    const stat = (p) => { try { return fs.statSync(p) } catch { return null } }
    const seen = stat(file)
    if (seen?.isFile()) out.push({ kind: 'the scene file', path: file, modified: seen.mtime.toISOString() })
    const autosaves = []
    // Blender autosaves to its temporary directory: TMPDIR, else /tmp (an explicit autosaveDir replaces both)
    const dirs = this.options.autosaveDir ? [this.options.autosaveDir] : [process.env.TMPDIR, os.tmpdir(), '/tmp']
    for (const dir of new Set(dirs.filter(Boolean))) {
      let names = []
      try { names = fs.readdirSync(dir) } catch { continue }
      for (const name of names) {
        if (!/_autosave\.blend$|^quit\.blend$/.test(name)) continue
        const p = path.join(dir, name), st = stat(p)
        if (st?.isFile() && Date.now() - st.mtimeMs < 7 * 86_400_000)
          autosaves.push({ kind: name === 'quit.blend' ? 'Blender\'s last-session save' : 'a Blender autosave', path: p, modified: st.mtime.toISOString(), at: st.mtimeMs })
      }
    }
    autosaves.sort((a, b) => b.at - a.at)
    return [...out, ...autosaves.slice(0, 3).map(({ at, ...rest }) => rest)]
  }

  // ------------------------------------------------------------------ dispatch

  async call(tool, args = {}, ctx = {}) {
    const sessionID = ctx.sessionID || 'default'
    const t0 = Date.now()
    this.currentCall = ctx.callID ? { id: ctx.callID, message: ctx.messageID || null } : null
    // which journal step and Trace span this call is (lib/trace.mjs): recorded with every step the call makes
    this.currentTrace = traceOf({ ...ctx, sessionID: ctx.sessionID })
    this.writes ||= new Map()  // a runtime built without the constructor (tests) gets it here
    this.writes.set(sessionID, [])
    try {
      args = normalizeArgs(tool, args || {}).input  // the same repairs for every door (the plugin's coerce runs them earlier)
    } catch (e) {
      return this.afterHostError(sessionID, tool, e)  // nothing was sent: rethrown as not sent
    }
    // Liveness for the host (kernel stall detection, MCP progress): while a call waits on Blender, report what
    // Blender is actually doing (client-thread status, no main-thread work), never a synthetic heartbeat.
    const ownProgress = (tool === 'blender_job' && (args.job_id || args.op === 'start')) || (tool === 'blender_audit' && (args.scope === 'all' || args.job_id || args.image))
    const timer = ctx.progress && !ownProgress ? setInterval(async () => {
      const st = this.bridge.connected ? await this.bridge.request('status', {}) : null
      const v = st?.ok ? st.result : null
      if (v) ctx.progress({ message: v.main?.our_op ? `Blender running ${v.main.our_op.op} for ${v.main.our_op.running_s}s` :
                                    v.render?.active ? 'Blender is rendering' : v.activity?.human_active ? 'waiting for the user to finish in Blender' :
                                    `Blender ${v.main?.stalled_s > 0.5 ? `main thread blocked ${v.main.stalled_s}s` : 'working'}`,
                             scene_revision: v.scene_revision })
    }, 2000) : null
    let res
    try {
      switch (tool) {
        case 'blender_inspect': return (res = await this.inspect(sessionID, args))
        case 'blender_see': return (res = this.observeTip(sessionID, await this.see(sessionID, args)))
        case 'blender_edit': return (res = await this.edit(sessionID, args, ctx))
        case 'blender_verify': return (res = await this.withTargetNote(sessionID, await this.verifyWithTargets(sessionID, args)))
        case 'blender_txn': return (res = await this.txn(sessionID, args))
        case 'blender_history': return (res = await this.history(sessionID, args, ctx))
        case 'blender_job': return (res = await this.job(sessionID, args, ctx))
        case 'blender_control': return (res = await this.control(sessionID, args))
        case 'blender_lookup': return (res = await this.lookup(sessionID, args))
        case 'blender_audit': return (res = await this.audit(sessionID, args, ctx))
        case 'blender_target': return (res = await this.target(sessionID, args, ctx))
        default: return fail(`unknown tool ${tool}`, { code: 'VALIDATION_FAILED' })
      }
    } catch (e) {
      return (res = this.afterHostError(sessionID, tool, e))
    } finally {
      if (timer) clearInterval(timer)
      this.writes?.delete(sessionID)  // its answers can hold frames; only the call in progress needs them
      this.lastCall = { tool, ms: Date.now() - t0 }
      const s = this.sessions.get(sessionID)
      if (s) s.previous = { tool, state: res?.structured?.state ?? res?.structured?.txn?.state ?? res?.structured?.verdict ?? null, observed: !!args.observe, at: Date.now() }
      try { this.persist(sessionID) } catch {}
    }
  }

  /** A look right after an unobserved accepted edit costs the model a turn that `observe` saves: say so where it
   *  happens (twice per session at most; bench iterate run: 5 edit/look pairs took 10 turns). */
  observeTip(sessionID, res) {
    const s = this.sessions.get(sessionID)
    const p = s?.previous
    if (!res?.ok || !p || p.tool !== 'blender_edit' || p.state !== 'ACCEPTED' || p.observed || Date.now() - p.at > 600_000 || (s.observeTips || 0) >= 2) return res
    s.observeTips = (s.observeTips || 0) + 1
    return { ...res, text: `${res.text}\ntip: blender_edit returns these views with the edit itself — observe:{views:[...]} — one turn instead of two.` }
  }

  async errorResult(sessionID, r, title) {
    const e = r.error || { code: 'PROTOCOL_ERROR', message: 'no response' }
    const diag = e.code === 'ADDON_DISCONNECTED' ? await this.diagnose(sessionID) : null
    const valid = e.details?.valid ? ` · valid: ${JSON.stringify(e.details.valid)}` : ''
    const closest = e.details?.closest ? ` · closest: ${JSON.stringify(e.details.closest)}` : ''
    const next = e.next_action || diag?.next_action
    return fail(`${title}: ${e.code} — ${e.message}${valid}${closest}${diag ? `\n${diag.why}` : ''}${next ? `\nnext: ${next}` : ''}`, e,
                { ...(diag ? { diagnosis: diag } : {}), state: r.state || 'ERROR', operation_id: r.operation_id || null })
  }

  // ------------------------------------------------------------------ inspect

  async inspect(sessionID, args) {
    const what = String(args.what || 'capsule').toLowerCase()
    if (what === 'python' || args.code || args.script_path) return fail('Native Python belongs in a checkpointed edit with verification; inspection does not execute scripts.',
      { code: 'READ_SCRIPT_REQUIRES_EDIT', next_action: 'Use inspect object/mesh/render or lookup for facts; use edit code + verify for native scripts.' }, { state: 'REJECTED' })
    const op = what === 'python' ? 'exec_read' : what === 'capsule' ? 'capsule' : 'inspect'
    const params = what === 'capsule' ? { targets: args.targets } : { ...args, what }
    return this.inspectResult(sessionID, what, await this.rpc(op, params, sessionID))
  }

  inspectResult(sessionID, what, r) {
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_inspect', (r2) => this.inspectResult(sessionID, what, r2))
    if (!r.ok) return this.errorResult(sessionID, r, 'inspect failed')
    const v = r.result
    const header = v.header || (what === 'capsule' ? pick(v, ['scene_revision', 'context_revision', 'instance', 'mode', 'blend_file', 'dirty']) : null)
    const s = this.touch(sessionID, header ? { ...header, scene_revision: v.scene_revision ?? header.scene_revision, context_revision: v.context_revision ?? header.context_revision } : null)
    if (what === 'capsule' && v.targets) for (const t of v.targets) if (t.digest) s.digests[t.name] = t.digest
    if (what === 'object' && v.objects) for (const t of v.objects) if (t.digest) s.digests[t.name] = t.digest
    this.governor.investigated(sessionID, 'inspect')
    if (what === 'python' && v.full_stdout) v.log = this.ledger.saveLog(v.full_stdout)
    delete v.full_stdout
    let text = renderInspect(what, v)
    if (what === 'capsule') {
      // the goals of this scene are part of what the scene is: every session that looks sees them
      const T = this.loadTargets(this.knownFile(sessionID) || v.blend_file)
      const ts = Object.values(T.targets)
      if (ts.length) text += `\nvisual targets (blender_target compare measures the model against them):\n${ts.map(targetLine).join('\n')}`
    }
    return ok(text, v)
  }

  // ------------------------------------------------------------------ see

  async see(sessionID, args) {
    const views = [...(args.views || []), ...(args.custom_views || []).map((c) => ({ kind: 'custom', ...c }))]
    const params = { views: views.length ? views : ['viewport'], targets: args.targets, max_size: args.max_size, shading: args.shading,
                     overlays: args.overlays, isolate: args.isolate }
    const slow = SLOW_SHADING.has(String(args.shading || '').toUpperCase())
    return this.seeResult(sessionID, args, params, await this.rpc('see', params, sessionID, { waitMs: slow ? this.slowWaitMs : undefined }))
  }

  seeResult(sessionID, args, params, r) {
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_see', (r2) => this.seeResult(sessionID, args, params, r2))
    if (!r.ok) return this.errorResult(sessionID, r, 'see failed')
    this.touch(sessionID, { scene_revision: r.result.scene_revision, context_revision: r.result.context_revision, instance: r.result.instance })
    this.governor.investigated(sessionID, 'see')
    return this.deliverFrames(sessionID, r.result, params, !!args.force, 'Blender views')
  }

  deliverFrames(sessionID, res, params, force, title, prefix = []) {
    const lines = [...prefix]
    const images = []
    const observations = []
    const captured = res.images || []
    captured.forEach((im, i) => {
      const view = params.views?.[i] ?? im.name ?? 'viewport'
      const png = Buffer.from(im.png_b64, 'base64')
      const decision = this.frames.admit(sessionID, im, { view, params, sceneRevision: res.scene_revision, force })
      const o = decision.observation
      const where = `${im.name} ${describeView(im.view)}`
      const warn = (im.empty ? ' · EMPTY FRAME (nothing visible: check from/look_at or targets)' : '') + framingNotes(im)
      if (decision.deliver) {
        this.ledger.saveFrame(png, im.png_sha256)
        images.push({ data: png, mime: 'image/png', name: `${o.id}-${im.name}.png` })
        lines.push(`${o.id}: ${where} · rev ${res.scene_revision} · ${im.width}×${im.height} · frame ${im.frame_hash.slice(0, 8)} · ` +
                   `coverage ${(im.coverage * 100).toFixed(1)}% · in frame: ${im.in_frame.join(', ') || 'none'}${warn}`)
      } else {
        lines.push(`FRAME_UNCHANGED ${where}: pixel-identical to ${o.id} (rev ${o.scene_revision}) you already have — not re-sent. ` +
                   `${decision.revisionChanged ? 'The scene changed since, but not visibly from this view. ' : ''}` +
                   'Use that image, change the view, check numbers, or force:true.')
      }
      observations.push({ id: o.id, attachment: decision.deliver ? 'included' : 'deduplicated', frame_hash: im.frame_hash, scene_revision: res.scene_revision,
                          view: im.view, name: im.name, png_sha256: im.png_sha256, view_matrix: im.view_matrix,
                          projection: im.projection, coverage: im.coverage, in_frame: im.in_frame, size: [im.width, im.height] })
    })
    return ok([title ? `${title} (rev ${res.scene_revision})` : null, ...lines].filter(Boolean).join('\n'),
              { scene_revision: res.scene_revision, observations }, images)
  }

  // ------------------------------------------------------------------ edit

  async edit(sessionID, args, ctx = {}) {
    // A person took over the agent's Blender window (the bar on the agent screen): no edit until they hand it back.
    const control = guiControl(this.guiSession || path.join(os.homedir(), '.local/state/opencode-blender/gui', this.options.launchUnit || GUI_UNIT))
    if (control && control.mode && control.mode !== 'agent')
      return fail(`USER_TOOK_OVER: ${control.mode === 'paused' ? 'the agent is paused' : `a person is working in the Blender window${control.by ? ` (${control.by})` : ''}`}; nothing was changed.`,
                  { code: 'USER_TOOK_OVER', next_action: 'Wait for them to hand control back on the Agent 屏幕 bar, or ask them in the chat; look (model_see) without editing meanwhile.' },
                  { state: 'REJECTED', control: control.mode })
    const s = this.session(sessionID)
    const subgoal = String(args.subgoal || args.intent || 'default').slice(0, 80)
    const targets = args.targets || []
    const digest = payloadDigest(args)
    const refusal = this.governor.check(sessionID, subgoal, { reflection: args.reflection, payloadDigest: digest })
    if (refusal) {
      this.ledger.append(sessionID, { tool: 'blender_edit', subgoal, intent: args.intent, state: 'REFUSED_BY_GOVERNOR', error: refusal })
      return fail(renderRefusal(refusal), refusal)
    }
    const gate = this.complexityGate(args)
    if (gate) {
      this.ledger.append(sessionID, { tool: 'blender_edit', subgoal, intent: args.intent, state: 'REFUSED', error: gate })
      return fail(renderRefusal(gate), gate)
    }
    s.goal = { subgoal, intent: args.intent, targets }
    const params = pick(args, ['subgoal', 'intent', 'expected_scene_revision', 'expected_context_revision', 'targets', 'expected_target_digests',
                               'ops', 'code', 'script_path', 'script_sha256', 'risk', 'verify', 'on_refuted', 'uses_selection', 'deadline_s'])
    // Frames of the result come back with every edit unless the caller says observe:false (or the plugin option
    // defaultObserve is false): the add-on picks the views (camera + close-up, material shading) when none are given.
    if (args.observe === false || (args.observe === undefined && this.options.defaultObserve === false)) params.observe = false
    else if (args.observe && typeof args.observe === 'object') params.observe = normalizeObserve(args.observe)
    else if (this.options.defaultObserve && typeof this.options.defaultObserve === 'object') params.observe = normalizeObserve(this.options.defaultObserve)
    if (s.instance) params.expected_instance = s.instance  // a revision from an earlier Blender process never matches
    if (this.currentTrace) params.trace = this.currentTrace   // the step's scene diff is recorded under the call's trace and span
    // Findings this session accepted as intended (with a reason) do not hold a later edit pending unless they grew.
    // Older add-ons ignore the field.
    const accepted = Object.entries(s.acceptedFindings || {}).filter(([, a]) => typeof a?.value === 'number').map(([key, a]) => ({ key, value: a.value }))
    if (accepted.length) params.accepted_findings = accepted.slice(-64)
    // pairs earlier edits left apart: re-measured after this one, so the structure signal says what stands, not only what this edit did
    const watch = Object.values(s.detachedOpen || {}).map((f) => f.objects)
    if (watch.length) params.watch_pairs = watch.slice(0, 64)
    const started = Date.now()
    // a capture in material/rendered shading may compile shaders first (seconds on a GPU, 20–43 s on llvmpipe)
    const slowObserve = params.observe !== false && !(params.observe && !SLOW_SHADING.has(String(params.observe.shading || 'MATERIAL').toUpperCase()))
    const waitMs = slowObserve ? this.slowWaitMs : undefined
    let r = await this.rpc('edit', params, sessionID, { write: true, waitMs })
    // The user is working in Blender: wait for them (evidence: the add-on's activity), then try with a new op id.
    for (let waited = 0; r.ok && r.result?.state === 'REJECTED' && r.result.error?.code === 'HUMAN_ACTIVE' && Date.now() - started < this.waitMs; waited++) {
      await this.waitIdle(sessionID, Math.min(this.waitMs - (Date.now() - started), 8000))
      r = await this.rpc('edit', params, sessionID, { write: true, waitMs })
    }
    if (r.pending) {
      this.governor.inFlight(sessionID).set(r.operation_id, { tool: 'blender_edit', intent: args.intent, subgoal, since: Date.now(), state: r.state, args })
      return pendingResult(r, 'edit')
    }
    if (!r.ok) {
      if (r.state === 'UNKNOWN') this.governor.inFlight(sessionID).set(r.operation_id, { tool: 'blender_edit', intent: args.intent, subgoal, since: Date.now(), state: 'UNKNOWN', args })
      this.ledger.append(sessionID, { tool: 'blender_edit', op_id: r.operation_id, subgoal, intent: args.intent, state: r.state || 'ERROR', error: r.error })
      return this.errorResult(sessionID, r, 'edit not applied')
    }
    return this.finishEdit(sessionID, args, subgoal, digest, r.operation_id, r.result, Date.now() - started)
  }

  async finishEdit(sessionID, args, subgoal, digest, opId, e, ms) {
    const s = this.touch(sessionID, e.header)
    const targets = args.targets || []
    const preDigest = sha(e.pre_digests || {}).slice(0, 12)
    let outcome
    let error = e.error
    if (e.state === 'ACCEPTED') outcome = 'success'
    else if (e.state === 'VERIFYING') outcome = 'pending'
    else if (e.state === 'REJECTED') outcome = 'refused'  // nothing ran: the error says what to fix, no retry ritual
    else {
      outcome = 'failure'
      if (!error && e.verification?.verdict === 'REFUTED') {
        const refuted = (e.verification.results || []).filter((x) => x.verdict === 'REFUTED')
        const onlyYours = refuted.every((x) => x.source === 'yours')
        error = { code: 'VERIFY_REFUTED',
                  message: onlyYours ? 'only your own checks refuted the result (the ops themselves ran as asked)' : 'verification refuted the result',
                  details: { refuted, ...(onlyYours ? { hint: 'compare each ✗ with its actual value: if the expectation was a guess (exact counts after a ' +
                                                              'boolean / bevel / subdivide), use a range (verts_min, faces_min, …) or leave it out' } : {}) } }
      }
    }
    const gov = this.governor.record(sessionID, subgoal, { outcome, error, targets, preDigest, opId, payloadDigest: digest })
    if (e.state === 'NEEDS_HUMAN') Object.assign(this.governor.subgoal(sessionID, subgoal), { status: 'NEEDS_HUMAN' })
    let autoRollback = null
    if (gov.status === 'NEEDS_REPLAN' && s.pending && s.pending.subgoal === subgoal) {
      autoRollback = await this.rpc('txn', { op: 'revert', txn: s.pending.txn, reason: 'third failure of the same class: governor rollback' }, sessionID)
      if (autoRollback.pending) this.pendingWrite(sessionID, autoRollback, 'blender_txn', { op: 'revert', txn: s.pending.txn })
      s.pending = null
    }
    if (e.state === 'ACCEPTED') {
      s.lastAccepted = { txn: e.txn, intent: args.intent, revision: e.revision_after, step: e.step ?? null }
      s.rollback = { txn: e.txn, snapshot: e.snapshot?.path || null, undo: !!e.undo_step, step: e.step ?? null }
      if (s.pending?.txn === e.txn) s.pending = null
    }
    if (e.step) s.lastStep = { step: e.step, state: e.state, revision: e.revision_after ?? null }
    if (e.state === 'VERIFYING') s.pending = { txn: e.txn, intent: args.intent, subgoal, revision: e.revision_after, kept: !!e.kept, step: e.step ?? null,
                                               audit: !!e.kept?.audit }
    if (e.changed && ['ACCEPTED', 'VERIFYING'].includes(e.state)) this.track(s, [...(e.created || []), ...(e.changed_targets || []), ...(e.touched_objects || [])], e.deleted || [])
    if (e.kept?.audit && e.state === 'VERIFYING') s.auditPending[e.txn] = { intent: args.intent, step: e.step ?? null, errors: (e.kept.findings || []).length }
    for (const r of e.resolved_pending || []) {
      delete s.auditPending[r.txn]
      if (s.pending?.txn === r.txn) s.pending = e.state === 'VERIFYING' ? s.pending : null
    }
    if (e.audit) s.lastAudit = { kind: 'edit', txn: e.txn, revision: e.revision_after, errors: e.audit.errors ?? 0, caused: e.audit.caused ?? 0,
                                 warnings: e.audit.warnings ?? 0, at: Date.now() }
    if (e.verification) s.lastVerification = { txn: e.txn, verdict: e.verification.verdict, revision: e.revision_after }
    if (outcome === 'failure') s.lastFailure = { code: error?.code, message: error?.message, subgoal, txn: e.txn }
    for (const [name, f] of Object.entries(e.post || {})) if (f?.digest) s.digests[name] = f.digest
    const logRef = e.log ? this.ledger.saveLog(e.log) : null
    let frames = null
    if (e.observe) {
      const spec = args.observe && typeof args.observe === 'object' ? args.observe : {}
      frames = this.deliverFrames(sessionID, e.observe, { views: spec.views, targets: spec.targets, max_size: spec.max_size, shading: spec.shading }, false, null)
    }
    this.ledger.append(sessionID, {
      tool: 'blender_edit', call: this.currentCall, trace: this.currentTrace || null, op_id: opId, txn: e.txn, step: e.step ?? null, subgoal, intent: args.intent, state: e.state, level: e.level,
      snapshot_sha256: e.snapshot_sha256 || null, touched: e.scene_diff?.touched || null, uids: e.uids || null,
      rev_before: e.revision_before ?? args.expected_scene_revision, rev_after: e.revision_after ?? e.header?.scene_revision,
      targets, mutation: args.ops ? { ops: args.ops } : { code_sha256: args.code ? sha(args.code) : null, script: args.script_path || null,
                                                           lines: logicalLines(args.code) },
      verification: e.verification ? { verdict: e.verification.verdict, results: (e.verification.results || []).map((x) => ({ kind: x.kind, object: x.object, verdict: x.verdict })) } : null,
      evidence: frames ? frames.structured.observations.map((o) => ({ id: o.id, frame: o.frame_hash, png: o.png_sha256, view: o.name, rev: o.scene_revision })) : [],
      kept: e.kept || null, notes: e.notes || null, observe_error: e.observe_error || null,
      audit: auditBrief(e.audit), resolved_pending: e.resolved_pending?.length ? e.resolved_pending : null,
      fingerprints: { pre: e.pre_digests || null, post: Object.fromEntries(Object.entries(e.post || {}).map(([k, f]) => [k, f?.digest || null])) },
      changed: e.changed, created: e.created, deleted: e.deleted, duration_ms: ms, exec_ms: e.exec_ms,
      error: error || null, rollback: { snapshot: e.snapshot?.path || null, undo_step: !!e.undo_step, revert: e.revert || null },
      governor: gov, log: logRef,
    })
    const text = renderEdit(e, { governor: gov, logRef, autoRollback, error })
    const structured = { state: e.state, txn: e.txn, step: e.step ?? null, operation_id: opId, level: e.level, scene_revision: e.revision_after ?? e.header?.scene_revision,
                         verification: e.verification?.verdict || null, kept: e.kept || null, governor: gov, error: error || null, log: logRef,
                         ...(e.uids ? { uids: e.uids } : {}),
                         ...(e.snapshot_sha256 ? { snapshot_sha256: e.snapshot_sha256 } : {}), ...(e.scene_diff ? { scene_diff: boundedDiff(e.scene_diff) } : {}),
                         ...(this.currentTrace ? { trace: this.currentTrace } : {}),
                         audit: auditBrief(e.audit), resolved_pending: e.resolved_pending || [],
                         ...(e.audit?.structure?.measured ? { acceptance: [structureSignal(this.sessions.get(sessionID)?.header?.file, e, this.openDetached(sessionID, e))] } : {}) }
    if (frames) return ok(`${text}\n${frames.text}`, { ...structured, observations: frames.structured.observations }, frames.images)
    return ['REJECTED', 'REVERTED', 'NEEDS_HUMAN'].includes(e.state) ? fail(text, error, structured) : ok(text, structured)
  }

  /**
   * The pairs that came apart in this session's edits and are still apart: this edit's new ones, plus earlier ones the bridge re-measured (args.watch_pairs)
   * and found still apart. A pair touching again, or accepted with a reason (blender_txn accept), is closed.
   */
  openDetached(sessionID, e) {
    const s = this.sessions.get(sessionID)
    if (!s) return e.audit?.detached || []
    const open = new Map(Object.entries(s.detachedOpen || {}))
    for (const pair of e.audit?.watched?.rejoined || []) open.delete(pair.join('|'))
    for (const f of e.audit?.watched?.apart || []) if (open.has(f.objects.join('|'))) open.set(f.objects.join('|'), { ...open.get(f.objects.join('|')), gap: f.gap })
    for (const f of e.audit?.detached || []) open.set(f.objects.join('|'), { objects: f.objects, gap: f.gap, say: f.say, key: f.key })
    for (const [k, f] of open) if (s.acceptedFindings?.[f.key]) open.delete(k)
    s.detachedOpen = Object.fromEntries(open)
    return [...open.values()]
  }

  complexityGate(args) {
    if (unsafeReadPredicate(args.verify)) return { code: 'EXECUTABLE_VERIFICATION_REFUSED',
      message: 'Verification must not execute Python expressions or eval datablock selectors. Use named-object measurement predicates; native scripts belong in edit code.' }
    if (args.code && args.script_path)
      return { code: 'VALIDATION_FAILED', message: 'give code or script_path, not both (ops may accompany either: they run first)' }
    if (!args.ops && !args.code && !args.script_path)
      return { code: 'VALIDATION_FAILED', message: 'nothing to do: give ops, code or script_path' }
    const code = String(args.code || '')
    if (/bpy\.ops\.render\.(render|opengl)\s*\(|\.bake\s*\(|bpy\.ops\.object\.bake/.test(code))
      return { code: 'COMPLEXITY_GATE', message: 'renders and bakes do not run in the GUI channel (they block Blender, the user and every tool)',
               next_action: 'Use blender_job {op:"start", kind:"render", ...} (a headless copy; the image comes back), or blender_see for a viewport look.' }
    if (args.code) {
      const n = logicalLines(args.code)
      if (n > HARD_INLINE_LINES)
        return { code: 'COMPLEXITY_GATE', message: `${n} lines of inline code`, next_action: `Write the script to a workspace file, check it, and pass script_path + script_sha256 (inline code is limited to ${HARD_INLINE_LINES} lines).` }
      if (n > SOFT_LINES && !(args.justification && String(args.justification).trim().length >= 15))
        return { code: 'COMPLEXITY_GATE', message: `${n} lines of code for one edit`,
                 next_action: `Use ops (create/transform/set/material/modifier…) or a smaller edit; if code is really needed, add justification: why ops cannot express it (soft limit ${SOFT_LINES} lines).` }
    }
    if (args.script_path) {
      let src
      try {
        src = fs.readFileSync(args.script_path)
      } catch (e) {
        return { code: 'IO_PATH', message: `cannot read ${args.script_path}: ${e.code || e.message}` }
      }
      const actual = createHash('sha256').update(src).digest('hex')
      if (!args.script_sha256) return { code: 'VALIDATION_FAILED', message: `script_sha256 is required with script_path (current: ${actual})` }
      if (args.script_sha256 !== actual) return { code: 'STALE_FILE', message: `${args.script_path} changed since you read it`, details: { expected: args.script_sha256, actual },
                                                   next_action: 'Re-read the file before running it.' }
    }
    return null
  }

  /** Whether a request of ours is running or queued in Blender right now (client-thread status: no main-thread work).
   *  Read-only: the session's revision and instance stay as the model last saw them. */
  async liveQuiet() {
    const st = await this.bridge.request('status', {})
    if (!st.ok) return null
    const v = st.result || {}
    const ours = v.main?.our_op || null
    const queued = Number(v.queue) || 0
    const quiescent = !ours && !queued
    return { facts: { quiescent, scene_revision: v.scene_revision ?? null, instance: v.instance ?? this.bridge.hello?.instance ?? null, queue: queued, our_op: ours },
             line: quiescent ? `has nothing of ours queued or running (rev ${v.scene_revision})`
                             : ours ? `is running ${ours.op} (${ours.operation_id}, ${ours.running_s}s)` : `has ${queued} request(s) queued` }
  }

  async waitIdle(sessionID, ms) {
    const deadline = Date.now() + ms
    let st
    while (Date.now() < deadline) {
      st = await this.bridge.request('status', {})
      if (!st.ok) return st
      const v = st.result
      if (!v.activity?.human_active && !v.render?.active && (v.main?.stalled_s ?? 0) < 0.5 && !v.main?.our_op) return st
      await sleep(300)
    }
    return st
  }

  // ------------------------------------------------------------------ verify / txn

  /** matches_target predicates are measured here (a silhouette compare), the rest go to Blender as before. A FAIL
   *  refutes the call, a visual verdict included: "looks like the reference" does not outvote the measurement. */
  async verifyWithTargets(sessionID, args) {
    const tp = (args.predicates || []).filter((p) => p?.kind === 'matches_target')
    if (!tp.length) return this.verify(sessionID, args)
    const file = await this.sceneFile(sessionID)
    const T = this.loadTargets(file)
    const lines = []
    let refuted = false
    const images = []
    const acceptance = []
    for (const p of tp) {
      const t = T.targets[p.target]
      if (!t) return fail(`matches_target: no target ${p.target} (blender_target list)`, { code: 'VALIDATION_FAILED' }, { state: 'REJECTED' })
      if (p.min_iou != null) t.min_iou = p.min_iou
      this.saveTargets(file, T)
      const c = await this.target(sessionID, { op: 'compare', name: p.target })
      if (!c.ok) return c
      const r = c.structured.results?.[0]
      refuted ||= !r?.pass
      lines.push(`matches_target ${p.target}: ${r?.pass ? 'SUPPORTED' : 'REFUTED'} (IoU ${r?.iou ?? '?'} vs ${t.min_iou})`)
      images.push(...c.images)
      acceptance.push(...(c.structured.acceptance || []))
      lines.push(c.text)
    }
    const rest = (args.predicates || []).filter((p) => p?.kind !== 'matches_target')
    if (refuted) {
      if (args.visual_verdict) lines.push('the visual verdict was not applied: the measured comparison with the reference fails')
      return { ...fail(lines.join('\n'), { code: 'VERIFY_REFUTED' }, { verdict: 'REFUTED', targets: tp.map((p) => p.target), acceptance }), images }
    }
    if (!rest.length && !args.visual_verdict) return ok(lines.join('\n'), { verdict: 'SUPPORTED', targets: tp.map((p) => p.target), acceptance }, images)
    const r = await this.verify(sessionID, { ...args, predicates: rest })
    return { ...r, text: `${lines.join('\n')}\n${r.text}`, structured: { ...r.structured, acceptance }, images: [...images, ...(r.images || [])] }
  }

  /** Every verify result in a scene with visual targets says where each target stands, so a visual verdict can not be
   *  mistaken for the measured match. */
  withTargetNote(sessionID, res) {
    try {
      const T = this.loadTargets(this.knownFile(sessionID))
      const ts = Object.values(T.targets)
      if (!ts.length || !res) return res
      const rev = this.sessions.get(sessionID)?.header?.scene_revision
      const note = ts.map((t) => `${t.name}: ${t.last ? `IoU ${t.last.iou} ${t.last.pass ? 'PASS' : 'FAIL'} at rev ${t.last.scene_revision}${rev != null && rev !== t.last.scene_revision ? ` (scene now rev ${rev}: compare again)` : ''}` : 'never compared'}`)
      return { ...res, text: `${res.text}\nvisual targets — ${note.join(' · ')}` }
    } catch { return res }
  }

  async verify(sessionID, args) {
    if (unsafeReadPredicate(args.predicates)) return fail('Verification accepts measured predicates, not executable expressions or eval datablock selectors.',
      { code: 'EXECUTABLE_VERIFICATION_REFUSED', next_action: 'Use exists/bbox/mesh/location/material/prop/count on named objects; native scripts belong in edit code + verify.' }, { state: 'REJECTED' })
    const s = this.session(sessionID)
    if (args.visual_verdict) {
      const vv = args.visual_verdict
      const obs = this.frames.get(sessionID, vv.observation_id)
      if (!obs) return fail(`unknown observation ${vv.observation_id}: give the id of a frame you received (obs-N)`, { code: 'VALIDATION_FAILED' })
      const verdict = String(vv.verdict || '').toUpperCase()
      const txnId = args.txn || s.pending?.txn
      if (!txnId) return fail('no pending edit to judge; give txn', { code: 'VALIDATION_FAILED' })
      // predicates given with the verdict run first (2026-10-22: they were ignored and the accept refused three times)
      if (args.predicates?.length) {
        const r = await this.rpc('verify', { predicates: args.predicates, txn: txnId }, sessionID)
        if (!r.ok || r.pending) return r.pending ? this.pendingRead(sessionID, r, 'blender_verify', (r2) => this.verifyResult(sessionID, args, r2))
                                                 : this.errorResult(sessionID, r, 'verify failed')
        const pre = this.verifyResult(sessionID, args, r)
        if (r.result.txn?.state === 'ACCEPTED' && verdict === 'SUPPORTED')
          this.ledger.append(sessionID, { tool: 'blender_verify', txn: txnId, visual: { ...vv, frame: obs.frame_hash, rev: obs.scene_revision }, state: 'ACCEPTED' })
        if (r.result.verdict === 'REFUTED' || r.result.txn?.state === 'ACCEPTED' || verdict !== 'SUPPORTED')
          return r.result.verdict === 'REFUTED' ? fail(`${pre.text}\nthe visual verdict was not applied: a predicate is REFUTED`, { code: 'VERIFY_REFUTED' }, pre.structured)
                                                : verdict === 'SUPPORTED' ? pre : this.verify(sessionID, { txn: txnId, visual_verdict: vv })
      }
      if (verdict === 'REFUTED') {
        const gov = this.governor.record(sessionID, s.pending?.subgoal || 'default', { outcome: 'failure', opId: txnId,
          error: { code: 'VISUAL_MISMATCH', message: vv.reason || 'visual check refuted', details: { observation: vv.observation_id } } })
        this.ledger.append(sessionID, { tool: 'blender_verify', txn: txnId, visual: { ...vv, frame: obs.frame_hash, rev: obs.scene_revision }, governor: gov })
        return fail(`VISUAL_MISMATCH recorded for ${txnId} (${vv.reason || 'no reason'}). Revert it (blender_txn revert) or fix it with a different approach.`,
                    { code: 'VISUAL_MISMATCH' }, { governor: gov })
      }
      // an accept changes which edits are kept: it gets an operation id like every write, so its outcome can be looked up
      const r = await this.rpc('txn', { op: 'accept', txn: txnId, visual_verdicts: [{ verdict: 'SUPPORTED', scene_revision: obs.scene_revision,
                                                                                        observation_id: obs.id, frame_hash: obs.frame_hash, reason: vv.reason }] },
                               sessionID, { write: true })
      if (r.pending) return this.pendingWrite(sessionID, r, 'blender_txn', { op: 'accept', txn: txnId })
      if (!r.ok) return this.errorResult(sessionID, r, 'accept refused')
      if (r.result.txn?.state === 'ACCEPTED') {
        s.lastAccepted = { txn: txnId, intent: r.result.txn.intent, revision: r.result.txn.revision_after }
        s.pending = null
        this.governor.record(sessionID, r.result.txn.subgoal || 'default', { outcome: 'success', opId: txnId })
      }
      this.ledger.append(sessionID, { tool: 'blender_verify', txn: txnId, visual: { ...vv, frame: obs.frame_hash, rev: obs.scene_revision }, state: r.result.txn?.state })
      return ok(`${txnId}: ${r.result.txn?.state} (visual verdict on ${obs.id}, frame of rev ${obs.scene_revision})`, r.result)
    }
    return this.verifyResult(sessionID, args, await this.rpc('verify', { predicates: args.predicates || [], txn: args.txn || undefined }, sessionID))
  }

  verifyResult(sessionID, args, r) {
    const s = this.session(sessionID)
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_verify', (r2) => this.verifyResult(sessionID, args, r2))
    if (!r.ok) return this.errorResult(sessionID, r, 'verify failed')
    const v = r.result
    this.touch(sessionID, v.header)
    if (v.txn?.state === 'ACCEPTED') {
      s.lastAccepted = { txn: v.txn.txn_id, revision: v.header?.scene_revision }
      if (s.pending?.txn === v.txn.txn_id) {
        this.governor.record(sessionID, s.pending.subgoal, { outcome: 'success', opId: v.txn.txn_id })
        s.pending = null
      }
    }
    s.lastVerification = { txn: v.txn?.txn_id || null, verdict: v.verdict, revision: v.header?.scene_revision }
    this.ledger.append(sessionID, { tool: 'blender_verify', txn: v.txn?.txn_id || null, verdict: v.verdict,
                                    results: (v.results || []).map((x) => ({ kind: x.kind, object: x.object, verdict: x.verdict })) })
    return ok(renderVerification(v), v)
  }

  async txn(sessionID, args) {
    const s = this.session(sessionID)
    const write = ['revert', 'checkpoint', 'accept'].includes(args.op)
    const r = await this.rpc('txn', { op: args.op, txn: args.txn || undefined, reason: args.reason }, sessionID, { write })
    if (r.pending) {
      return write ? this.pendingWrite(sessionID, r, 'blender_txn', { op: args.op, txn: args.txn })
                   : this.pendingRead(sessionID, r, 'blender_txn', (r2) => r2.ok ? ok(renderTxn(args.op, r2.result), r2.result) : this.errorResult(sessionID, r2, `txn ${args.op} failed`))
    }
    if (!r.ok) return this.errorResult(sessionID, r, `txn ${args.op} failed`)
    const v = r.result
    this.touch(sessionID, v.header)
    if (args.op === 'revert') {
      this.governor.investigated(sessionID, 'revert')
      if (v.txn?.state === 'REVERTED' && s.pending?.txn === v.txn.txn_id) s.pending = null
      if (v.txn?.state === 'REVERTED') delete s.auditPending[v.txn.txn_id]
      this.ledger.append(sessionID, { tool: 'blender_txn', op: 'revert', txn: v.txn?.txn_id, state: v.txn?.state, revert: v.revert, reason: args.reason })
    }
    if (args.op === 'accept' && v.txn?.state === 'ACCEPTED') {
      delete s.auditPending[v.txn.txn_id]
      if (s.pending?.txn === v.txn.txn_id) s.pending = null
      // the measured size goes with the acceptance: later edits are not held for this finding unless it grows (bridge side)
      for (const f of v.accepted_despite?.audit || []) s.acceptedFindings[f.key] = { reason: v.accepted_despite.reason, txn: v.txn.txn_id, say: f.say,
                                                                                   kind: f.kind || null, value: findingValue(f) }
      this.ledger.append(sessionID, { tool: 'blender_txn', op: 'accept', txn: v.txn.txn_id, state: v.txn.state, reason: args.reason || null,
                                      accepted_despite: v.accepted_despite || null, audit_now: v.audit_now ? auditBrief(v.audit_now) : null })
    }
    return ok(renderTxn(args.op, v), v)
  }

  // ------------------------------------------------------------------ jobs / control / lookup

  async job(sessionID, args, ctx = {}) {
    const op = String(args.op || 'status')
    if (op === 'status' || op === 'wait') {
      if (args.operation_id) {
        const r = await this.bridge.request(op === 'wait' ? 'op_wait' : 'op_status', { operation_id: args.operation_id, deadline_ms: op === 'wait' ? Math.min(this.waitMs, (args.wait_s || 20) * 1000) : undefined })
        if (!r.ok) return this.errorResult(sessionID, r, 'status unavailable')
        const v = r.result
        const read = this.pendingReads.get(args.operation_id)
        if (read && (v.state === 'SUCCEEDED' || v.state === 'FAILED')) {
          // a read that outlived its wait: answer with what that tool would have returned (frames, facts, verdicts)
          this.pendingReads.delete(args.operation_id)
          this.governor.inFlight(sessionID).delete(args.operation_id)
          return read.finish(v.state === 'SUCCEEDED' ? { ok: true, result: v.result, operation_id: args.operation_id }
                                                     : { ok: false, error: v.error, operation_id: args.operation_id, state: 'FAILED' })
        }
        const flight = this.governor.inFlight(sessionID).get(args.operation_id)
        if (flight && ['SUCCEEDED', 'FAILED', 'UNKNOWN'].includes(v.state)) {
          this.governor.inFlight(sessionID).delete(args.operation_id)
          if (v.state === 'SUCCEEDED' && flight.tool === 'blender_edit' && v.result?.txn)
            return this.finishEdit(sessionID, flight.args, flight.subgoal, payloadDigest(flight.args), args.operation_id, v.result, Date.now() - flight.since)
          if (v.state === 'SUCCEEDED' && flight.tool === 'blender_history') return this.historyWrite(sessionID, flight.args?.op, flight.args || {}, v.result)
          if (v.state === 'SUCCEEDED' && flight.tool === 'blender_txn') {
            this.touch(sessionID, v.result?.header)
            const st = this.session(sessionID)
            if (flight.args?.op === 'revert' && v.result?.txn?.state === 'REVERTED' && st.pending?.txn === v.result.txn.txn_id) st.pending = null
            return ok(renderTxn(flight.args?.op, v.result), v.result)
          }
        }
        if (v.state !== 'UNKNOWN') return ok(`operation ${args.operation_id}: ${v.state}`, v)
        // Not in Blender's journal (never received, or from before a restart or pruning). Whether it can still act is
        // answered by what Blender is doing now; whether it ran is answered by the scene itself.
        const live = await this.liveQuiet()
        return ok(`operation ${args.operation_id}: not in this Blender's journal (${v.why || 'never received, or from before a restart'})` +
                  `${live ? ` · ${live.line}` : ''}`, { ...v, ...(live ? live.facts : { quiescent: false }) })
      }
      if (args.job_id) {
        let job = this.jobs.get(args.job_id)
        if (!job) return fail(`unknown job ${args.job_id}`, { code: 'VALIDATION_FAILED' })
        if (op === 'wait') job = await this.waitJob(args.job_id, args.wait_s === undefined ? 600 : Number(args.wait_s) || 20, ctx)
        return this.jobResult(sessionID, job)
      }
      if (op === 'wait') return fail('give operation_id or job_id', { code: 'VALIDATION_FAILED' })
      // status with no id: is anything of ours queued or running in Blender right now?
      const live = await this.liveQuiet()
      if (!live) return this.errorResult(sessionID, { error: { code: 'ADDON_DISCONNECTED', message: 'Blender does not answer' } }, 'Blender unreachable')
      return ok(`Blender ${live.line}`, { state: live.facts.quiescent ? 'IDLE' : 'BUSY', ...live.facts })
    }
    if (op === 'wait_idle') {
      const st = await this.waitIdle(sessionID, Math.min(this.waitMs, (args.wait_s || 20) * 1000))
      if (!st?.ok) return this.errorResult(sessionID, st || {}, 'Blender unreachable')
      const v = st.result
      const idle = !v.activity?.human_active && !v.render?.active && (v.main?.stalled_s ?? 0) < 0.5 && !v.main?.our_op
      return ok(`Blender ${idle ? 'is idle' : 'is still busy'} · rev ${v.scene_revision} · activity ${v.activity?.state} · render ${v.render?.active ? 'running' : 'no'} · main thread ${v.main?.our_op ? `running ${v.main.our_op.op} ${v.main.our_op.running_s}s` : v.main?.stalled_s > 0.5 ? `blocked ${v.main.stalled_s}s` : 'free'}`,
                { ...v, state: idle ? 'IDLE' : 'BUSY', quiescent: !v.main?.our_op && !(v.queue > 0) })
    }
    if (op === 'log' && args.job_id) {
      const job = this.jobs.get(args.job_id)
      if (!job) return fail(`unknown job ${args.job_id}`, { code: 'VALIDATION_FAILED' })
      this.governor.investigated(sessionID, 'job-log')
      return ok(this.jobs.tail(job, 6000), { job: job.id })
    }
    if (op === 'cancel' && args.job_id) {
      const job = this.jobs.cancel(args.job_id)
      return job ? ok(`job ${job.id}: cancel requested (state ${job.state})`, { job: job.id }) : fail(`unknown job ${args.job_id}`, { code: 'VALIDATION_FAILED' })
    }
    if (op === 'start') {
      const kind = String(args.kind || '')
      if (!['render', 'script', 'audit', 'export', 'validate', 'snapshot', 'identify'].includes(kind)) return fail('kind must be render, script, audit, export, validate, snapshot or identify', { code: 'VALIDATION_FAILED' })
      if (kind === 'script' && !args.code && !args.script_path) return fail('script jobs need code or script_path', { code: 'VALIDATION_FAILED' })
      if (kind === 'validate' && !args.package) return fail('validate jobs need package: the Geometry Package directory', { code: 'VALIDATION_FAILED' })
      // identify is the one job that may write the file it opens: only a .blend the caller names, never the copy a
      // job takes of the live scene (uids written there would stay in the copy), and not the file the GUI has open
      // (its next save would write the scene it holds, without them)
      if (kind === 'identify' && !args.blend) return fail('identify jobs need blend: the saved .blend whose objects get an opencode_uid', { code: 'VALIDATION_FAILED' })
      if (kind === 'identify' && args.save === true && path.resolve(args.blend) === this.session(sessionID).header?.file) {
        return fail(`${path.resolve(args.blend)} is open in Blender: a save from this job would be overwritten by the next save there. ` +
                    'Run identify without save to see what it would write, or on the file once Blender has closed it.', { code: 'VALIDATION_FAILED' })
      }
      // the scene a job reads: the live scene saved now, a saved .blend given as `blend` (a history step, a checkpoint),
      // or for validate the package's own scene.blend; only the first needs the GUI
      const given = kind === 'validate' ? path.join(path.resolve(args.package), 'scene.blend') : args.blend ? path.resolve(args.blend) : null
      if (given && !fs.existsSync(given)) return fail(`no scene file at ${given}`, { code: 'VALIDATION_FAILED' })
      let blend = given
      let rev = null
      if (!given) {
        const cp = await this.rpc('txn', { op: 'checkpoint' }, sessionID, { write: true })
        if (cp.pending) {
          this.pendingWrite(sessionID, cp, 'blender_txn', { op: 'checkpoint' })
          return fail(`saving the copy for the job is still ${cp.state} (operation ${cp.operation_id}); the job did not start. ` +
                      `Wait for it with blender_job {op:"wait", operation_id:"${cp.operation_id}"}, then start the job again.`,
                      { code: 'TIMEOUT_UNKNOWN', operation_id: cp.operation_id })
        }
        if (!cp.ok) return this.errorResult(sessionID, cp, 'could not save a copy for the job')
        blend = cp.result.snapshot.path
        rev = cp.result.header?.scene_revision
      }
      const code = args.script_path ? fs.readFileSync(args.script_path, 'utf8') : args.code
      const s = this.session(sessionID)
      const spec = pick(args, kind === 'export' ? ['frames', 'resolution', 'out', 'label', 'resume', 'threads', 'preview']
                              : kind === 'snapshot' ? ['frames', 'resolution', 'out']
                              : kind === 'identify' ? ['save']
                                                : ['frame', 'engine', 'samples', 'resolution', 'output', 'targets', 'image', 'max_crops'])
      if (kind === 'export') spec.history = { revision: rev, scene: blend, file: s.header?.file || null }
      if (kind === 'validate') spec.root = path.resolve(args.package)
      if (kind === 'render' || kind === 'audit') {
        // what the render is checked for: the objects changed since the last render (or given), against that render
        spec.focus = (args.focus?.length ? args.focus : s.sinceRender).slice(0, 40)
        if (args.previous || s.lastRender?.path) spec.previous = args.previous || s.lastRender.path
      }
      const job = this.jobs.start({ kind, blend, code, spec, rev })
      this.ledger.append(sessionID, { tool: 'blender_job', op: 'start', job: job.id, kind, blend, rev, focus: spec.focus || null })
      const waitS = args.wait_s === undefined || args.wait_s === null ? (kind === 'script' ? 0 : 600) : Math.max(0, Number(args.wait_s) || 0)
      if (waitS > 0) return this.jobResult(sessionID, await this.waitJob(job.id, waitS, ctx))
      return ok(`job ${job.id} started (${kind}) on a copy of the scene at rev ${rev} (${blend}). ` +
                `It runs in a separate headless Blender; the GUI stays free. Its result (image, audit, crops): blender_job {op:"wait", job_id:"${job.id}", wait_s: 600}. ` +
                'Do not poll the output file from a shell or open it with a file tool: that image has no audit and is downscaled.', { job: job.id, blend })
    }
    return fail(`unknown job op '${op}'`, { code: 'VALIDATION_FAILED', details: { valid: ['status', 'wait', 'wait_idle', 'start', 'log', 'cancel'] } })
  }

  /** Wait for a headless job up to `waitS` seconds, reporting its progress to the host (liveness from the job). */
  async waitJob(jobId, waitS, ctx = {}) {
    let job = this.jobs.get(jobId)
    const deadline = Date.now() + Math.min(this.jobWaitMs, Math.max(1, Number(waitS) || 20) * 1000)
    while (job && job.state === 'RUNNING' && Date.now() < deadline) {
      job = await this.jobs.wait(jobId, Math.min(3000, deadline - Date.now()))
      if (ctx.progress && job?.state === 'RUNNING') {
        const ev = this.jobs.evidence(job)
        try { ctx.progress({ message: `job ${job.id} ${job.kind}: ${ev.progress || `${ev.running_s}s, cpu ${ev.cpu_s ?? '?'}s`}` }) } catch {}
      }
    }
    return job
  }

  /** A file the job wrote → an observation of this session (deduped like every frame), or null. */
  admitFile(sessionID, file, { name, view, rev, mime }) {
    let data
    try { data = fs.readFileSync(file) } catch { return null }
    const sha256 = createHash('sha256').update(data).digest('hex')
    const im = { frame_hash: sha256.slice(0, 32), png_sha256: sha256, view, name, width: view?.width ?? null, height: view?.height ?? null, png_bytes: data.length }
    const d = this.frames.admit(sessionID, im, { view: name, params: {}, sceneRevision: rev, force: false })
    if (d.deliver) this.ledger.saveFrame(data, sha256, mime === 'image/jpeg' ? 'jpg' : 'png')
    return { id: d.observation.id, deliver: d.deliver, data, mime: mime || 'image/png', sha256, name }
  }

  jobResult(sessionID, job) {
    const s = this.session(sessionID)
    const ev = this.jobs.evidence(job)
    const lines = [`job ${job.id} (${job.kind}): ${job.state} · ${ev.running_s}s · cpu ${ev.cpu_s ?? '?'}s · ${ev.progress || 'no progress line yet'}`]
    const images = []
    const evidence = []
    const audit = job.state === 'SUCCEEDED' || job.state === 'FAILED' ? this.jobs.audit(job) : null
    const rev = job.rev ?? null
    const attach = (file, meta) => {
      const a = this.admitFile(sessionID, file, { ...meta, rev })
      if (!a) return null
      evidence.push({ id: a.id, png: a.sha256, view: meta.name, rev, mime: a.mime })
      if (a.deliver) images.push({ data: a.data, mime: a.mime, name: `${a.id}-${meta.name}.${a.mime === 'image/jpeg' ? 'jpg' : 'png'}` })
      return a
    }
    const r = audit?.render
    if (job.state === 'SUCCEEDED' && job.kind === 'render' && job.output && fs.existsSync(job.output)) {
      const ov = r?.overview
      const a = ov?.path ? attach(ov.path, { name: 'render', mime: 'image/jpeg', view: { kind: 'render', width: ov.width, height: ov.height } })
                         : attach(job.output, { name: 'render', mime: 'image/png', view: { kind: 'render' } })
      lines.push(`render: ${job.output}${r?.size ? ` (${r.size[0]}×${r.size[1]})` : ''} · ${a ? `${a.id}${a.deliver ? '' : ' (pixel-identical to a frame you have)'}` : 'image not readable'}` +
                 `${ov ? ` — overview ×${ov.scale}; boxes: red = error crop, yellow = black spot, cyan = what changed` : ''}`)
      s.lastRender = { path: job.output, job: job.id, size: r?.size || null, rev }
      if (!job.reported) s.sinceRender = (s.sinceRender || []).filter((n) => !(job.spec?.focus || []).includes(n))
    }
    if (r) lines.push(...renderAuditText(r, s.acceptedFindings, (im) => attach(im.path, { name: im.name, mime: 'image/png', view: im.view })))
    if (audit?.geometry) lines.push(...renderGeometryAudit(audit.geometry, s.acceptedFindings, 'whole-scene audit (headless copy)'))
    const pkg = job.kind === 'export' || job.kind === 'validate' ? this.packageResult(job, attach) : null
    if (pkg) lines.push(...pkg.lines)
    if (job.kind === 'snapshot' || job.kind === 'identify') lines.push(...identityText(job, this.jobs.geopack(job)))
    if (['render', 'audit'].includes(job.kind) && job.state === 'SUCCEEDED' && !audit) lines.push(`no audit came back (see blender_job {op:"log", job_id:"${job.id}"})`)
    if (job.state === 'FAILED') lines.push(`log tail:\n${this.jobs.tail(job, 1500)}`)
    if (job.state === 'RUNNING') lines.push(`still running: blender_job {op:"wait", job_id:"${job.id}", wait_s: 600} waits for it (up to 600 s per call).`)
    const errors = (r?.errors || 0) + (audit?.geometry?.errors || 0)
    if (audit) s.lastAudit = { kind: job.kind, job: job.id, revision: rev, errors, open: openErrors([...(r?.findings || []), ...(audit.geometry?.findings || [])], s.acceptedFindings).length, at: Date.now() }
    if (!job.reported && job.state !== 'RUNNING') {
      job.reported = true
      this.ledger.append(sessionID, { tool: 'blender_job', op: 'result', job: job.id, kind: job.kind, state: job.state, rev, output: job.output ?? null,
                                      audit: audit ? { render: r ? auditBrief(r) : null, geometry: audit.geometry ? auditBrief(audit.geometry) : null } : null, evidence })
    }
    return ok(lines.join('\n'), { job: job.id, kind: job.kind, state: job.state, evidence: ev, output: job.output ?? null, result: job.result ?? null,
                                   exit: job.exit ?? null, running_s: ev.running_s, audit: audit ? { render: r ? auditBrief(r) : null, geometry: audit.geometry ? auditBrief(audit.geometry) : null } : null,
                                   observations: evidence, ...(pkg ? { package: pkg.package, acceptance: [pkg.acceptance] } : {}) }, images)
  }

  /**
   * A Geometry Package job in words, with its contact sheet as an observation and its validation as an acceptance signal
   * (deliverables/acceptance-protocol.md). Writing the package (the job's state) and the package passing its validation
   * are separate facts: a SUCCEEDED export whose validation failed is not a usable package.
   */
  packageResult(job, attach) {
    const root = job.output
    const out = this.jobs.geopack(job)
    const report = job.kind === 'validate' ? out : readJSON(path.join(root || '', 'validation', 'report.json'))
    const manifest = readJSON(path.join(root || '', 'manifest.json'))
    const lines = []
    if (manifest) {
      const fr = manifest.frames
      lines.push(`Geometry Package: ${root} · frames ${fr.start}-${fr.end} (${fr.count} at ${fr.fps} fps) · ${manifest.resolution.join('×')} · ` +
                 `${manifest.files.length} files with sha256 · channels ${Object.keys(manifest.channels).join(', ')}`)
      const mc = manifest.channels.motion.convention
      if (mc?.measured) lines.push(`motion: to previous = ${readingText(mc.to_previous)}, to next = ${readingText(mc.to_next)} (OpenCV pixels; ${mc.source})`)
      if (out?.cpu_only) lines.push(`ran on the CPU: GL ${out.cpu_only.gl_renderer || '?'}, CUDA_VISIBLE_DEVICES="${out.cpu_only.CUDA_VISIBLE_DEVICES}", ` +
                                    `NVIDIA libraries mapped ${out.cpu_only.nvidia_libraries_mapped?.length ?? '?'}`)
      if (out?.seconds) lines.push(`took ${out.seconds}s (${Object.entries(out.stages || {}).map(([k, v]) => `${k.replace(/_s$/, '')} ${v}s`).join(', ')})` +
                                   `${out.resumed ? ` · resumed, ${out.reused.length} frame stages reused` : ''}`)
      const sheet = manifest.previews?.contact_sheet && path.join(root, manifest.previews.contact_sheet)
      if (sheet && fs.existsSync(sheet)) {
        const a = attach(sheet, { name: 'contact_sheet', mime: 'image/png', view: { kind: 'contact_sheet' } })
        if (a) lines.push(`contact sheet ${a.id}: first, middle and last frame × clay, depth, normal, object id, motion`)
      }
    } else if (job.state !== 'RUNNING') {
      lines.push(`no package manifest at ${root}${job.result?.error ? ` · ${job.result.error}` : ''}`)
    }
    if (report) {
      lines.push(report.pass ? `validation PASS: ${report.checks.length} checks against the files and the scene (frames ${report.coverage.frames.join(', ')})`
                             : `validation FAIL: ${report.failed.join(', ') || (report.coverage?.complete ? '?' : 'coverage incomplete')} — do not hand this package to a model`)
    }
    const name = manifest?.label || path.basename(root || 'package')
    const acceptance = {
      key: `blender_geopack:${name}#validation`, modality: 'model', state: root, pass: report ? !!report.pass : null,
      summary: report ? (report.pass ? `${report.checks.length} package checks pass` : `failed: ${report.failed.slice(0, 6).join(', ')}`) : 'not validated',
      measure: { metric: 'failed_checks', value: report ? report.failed.length : null, threshold: 0, comparator: '<=' },
      coverage: { complete: !!report?.coverage?.complete, checked: report?.checks?.length ?? null },
      findings: (report?.checks || []).filter((c) => !c.pass).slice(0, 8).map((c) => ({ where: c.check, what: JSON.stringify(c).slice(0, 300), severity: 'error' })),
    }
    return { lines, acceptance, package: manifest ? { root, frames: manifest.frames, resolution: manifest.resolution, validation: report ? { pass: report.pass, failed: report.failed } : null } : null }
  }

  // ------------------------------------------------------------------ audit (blender_audit)

  // ---------------------------------------------------------------- visual targets
  // A reference picture as a goal that is kept and measured against, not a memory of having looked at it. 2026-11-08:
  // a Space Shuttle was modelled "after" a NASA three-view; the drawing left the model's input under the image budget
  // and the model then called a fuselage a third as tall as the drawing's "highly consistent". Targets live with the
  // .blend file (any session sees them), every compare shows the reference again next to the model's exact silhouette,
  // and the verdict is a number.

  targetFile(file) {
    const dir = path.join(this.ledger.root, 'targets')
    fs.mkdirSync(path.join(dir, 'refs'), { recursive: true, mode: 0o700 })
    return path.join(dir, `${createHash('sha256').update(file || 'unsaved').digest('hex').slice(0, 16)}.json`)
  }

  knownFile(sessionID) {
    const h = this.sessions.get(sessionID)?.header
    return h?.file || h?.blend_file || null
  }

  async sceneFile(sessionID) {
    const known = this.knownFile(sessionID)
    if (known) return known
    const r = await this.rpc('capsule', {}, sessionID)
    return r.ok ? (r.result.blend_file || r.result.header?.file || null) : null
  }

  loadTargets(file) {
    try { return JSON.parse(fs.readFileSync(this.targetFile(file), 'utf8')) } catch { return { file, targets: {} } }
  }

  saveTargets(file, T) {
    const p = this.targetFile(file)
    fs.writeFileSync(`${p}.tmp`, JSON.stringify(T, null, 1), { mode: 0o600 })
    fs.renameSync(`${p}.tmp`, p)
  }

  // -E -B, not -I: numpy lives in the user's site-packages (isolated mode hides it; measured 2026-11-08); the script
  // is this release's own read-only file, so the script-directory path entry -I guards against is ours.
  py(cmd, req) {
    const dir = path.join(this.ledger.root, 'targets', 'tmp')
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    const reqPath = path.join(dir, `${cmd}-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}.json`)
    fs.writeFileSync(reqPath, JSON.stringify(req))
    return new Promise((resolve) => execFile('/usr/bin/python3', ['-E', '-B', TARGET_PY, cmd, reqPath], { timeout: 120_000, maxBuffer: 8 << 20 },
      (err, stdout, stderr) => {
        try { fs.unlinkSync(reqPath) } catch {}
        try { resolve(JSON.parse(String(stdout).trim().split('\n').pop())) } catch {
          resolve({ ok: false, error: 'TARGET_TOOL_FAILED', message: `${err?.message || ''} ${String(stderr).slice(-600)}`.trim() })
        }
      }))
  }

  async target(sessionID, args, ctx = {}) {
    const op = args.op || 'list'
    const file = await this.sceneFile(sessionID)
    const T = this.loadTargets(file)
    const refs = path.join(this.ledger.root, 'targets', 'refs')
    if (op === 'list') {
      const names = Object.keys(T.targets)
      if (!names.length) return ok(`No visual targets for ${file || 'this unsaved scene'}. blender_target {op:"set", name, image, view, objects} makes a reference picture a measured goal.`, { targets: [] })
      return ok([`visual targets of ${file || 'this unsaved scene'}:`, ...names.map((n) => targetLine(T.targets[n]))].join('\n'), { targets: Object.values(T.targets) })
    }
    if (op === 'remove') {
      if (!T.targets[args.name]) return fail(`no target ${args.name}`, { code: 'VALIDATION_FAILED' })
      delete T.targets[args.name]
      this.saveTargets(file, T)
      this.ledger.append(sessionID, { tool: 'blender_target', op, name: args.name, file })
      return ok(`target ${args.name} removed`, { name: args.name })
    }
    if (op === 'set') {
      const name = String(args.name || '')
      if (!/^[\w.-]{1,40}$/.test(name)) return fail('name: 1–40 letters, digits, _ . -', { code: 'VALIDATION_FAILED' })
      if (!TARGET_VIEWS.includes(args.view)) return fail(`view must be one of ${TARGET_VIEWS.join(', ')}: the axis the reference looks along`, { code: 'VALIDATION_FAILED' })
      const src = String(args.image || '')
      if (!path.isAbsolute(src) || !fs.existsSync(src)) return fail(`image ${src}: give the absolute path of a local picture (download a web image first)`, { code: 'VALIDATION_FAILED' })
      const bytes = fs.readFileSync(src)
      const sha = createHash('sha256').update(bytes).digest('hex')
      const copy = path.join(refs, `${sha.slice(0, 20)}${path.extname(src).toLowerCase() || '.png'}`)
      if (!fs.existsSync(copy)) fs.writeFileSync(copy, bytes, { mode: 0o600 })
      const tag = createHash('sha256').update(JSON.stringify([sha, args.crop, args.flip_x, args.threshold, args.keep, args.erase])).digest('hex').slice(0, 12)
      const ex = await this.py('extract', { image: copy, crop: args.crop, erase: args.erase, flip_x: !!args.flip_x, threshold: args.threshold, keep: args.keep,
                                           mask_out: path.join(refs, `${tag}-mask.png`), preview_out: path.join(refs, `${tag}-preview.png`) })
      if (!ex.ok) return fail(`reference not usable: ${ex.message || ex.error}`, { code: ex.error || 'TARGET_EXTRACT_FAILED',
        next_action: 'Give crop [x, y, w, h] around one view of the subject, or threshold (lower for a subject close in colour to its background).' })
      T.targets[name] = { name, view: args.view, image: copy, source: src, image_sha256: sha, crop: args.crop || null, flip_x: !!args.flip_x,
                          threshold: args.threshold ?? null, keep: args.keep || 'largest', erase: args.erase || null, objects: args.objects || [], real_length_m: args.real_length_m ?? null,
                          min_iou: args.min_iou ?? TARGET_MIN_IOU, mask: ex.mask, preview: ex.preview, extract: { aspect: ex.aspect, threshold: ex.threshold, fill: ex.fill },
                          created: new Date().toISOString(), last: null }
      this.saveTargets(file, T)
      this.ledger.append(sessionID, { tool: 'blender_target', op, name, file, view: args.view, image_sha256: sha, objects: args.objects || [] })
      return ok(`target ${name} (goal key ${targetKey(file, name)}): reference ${path.basename(src)} looks along ${args.view}; silhouette read with aspect ${ex.aspect} (length:height); ` +
                `${ex.components_dropped ? `${ex.components_dropped} separate marks (labels, arrows) dropped, ` : ''}hairlines and leader lines removed, outline filled. ` +
                'Orientation and mirroring are found by compare itself. ' +
                'CHECK the picture: the green edge must follow the subject only (no labels or arrows); if not, set it again with crop / threshold. ' +
                `Then blender_target {op:"compare", name:"${name}"} measures the model against it (pass: IoU ≥ ${T.targets[name].min_iou}).`,
                { target: T.targets[name], acceptance: [{ key: targetKey(file, name), pass: null, declares: true,
                  summary: `goal set: ${args.view} silhouette of ${path.basename(src)} must match (IoU ≥ ${T.targets[name].min_iou})`,
                  subject: (args.objects || []).join(', ').slice(0, 200) || null,
                  reference: { media: [copy, ex.preview], label: `${path.basename(src)}${args.crop ? ` crop ${args.crop.join(',')}` : ''} (${args.view})` } }] },
                [{ data: fs.readFileSync(ex.preview), mime: 'image/png', name: `target-${name}-reference.png`, role: 'reference' }])
    }
    if (op === 'compare') {
      const names = args.name ? [args.name] : Object.keys(T.targets)
      if (!names.length) return fail('no visual targets: set one first', { code: 'VALIDATION_FAILED' })
      const lines = []
      const images = []
      const results = []
      const missing = []  // asked for but not measured: never part of an "all match" (2026-11-08: an unknown name was)
      for (const n of names) {
        const t = T.targets[n]
        if (!t) { lines.push(`no target ${n} (targets: ${Object.keys(T.targets).join(', ') || 'none'})`); missing.push(n); continue }
        const objects = args.objects?.length ? args.objects : t.objects
        const r = await this.rpc('silhouette', { view: t.view, targets: objects, size: 1024 }, sessionID)
        if (!r.ok && /unknown op '?silhouette/.test(r.error?.message || '')) {
          // the open Blender loaded an add-on from before targets (it keeps it until it restarts)
          return fail('The open Blender runs an add-on older than this plugin: it cannot draw silhouettes yet.', { code: 'ADDON_TOO_OLD',
            next_action: 'Save the scene, then model_control {op:"launch", file:<the .blend>} after the user closes Blender (or ask the user to restart it); targets stay set.' })
        }
        if (!r.ok) return this.errorResult(sessionID, r, `silhouette for ${n} failed`)
        const v = r.result
        const tmp = path.join(this.ledger.root, 'targets', 'tmp')
        fs.mkdirSync(tmp, { recursive: true })
        const mm = path.join(tmp, `${n}-rev${v.scene_revision}-${v.mask_sha256.slice(0, 10)}.png`)
        fs.writeFileSync(mm, Buffer.from(v.mask_png_b64, 'base64'))
        const out = path.join(tmp, `${n}-rev${v.scene_revision}-overlay.png`)
        const c = await this.py('compare', { ref_mask: t.mask, ref_preview: t.preview, model_mask: mm, overlay_out: out, name: n, view: t.view,
                                            real_length_m: t.real_length_m, meters_per_px: v.meters_per_px, pixel_to_world: v.pixel_to_world })
        if (!c.ok) { lines.push(`${n}: ${c.message || c.error}`); missing.push(n); continue }
        const pass = c.iou >= t.min_iou
        t.last = { scene_revision: v.scene_revision, iou: c.iou, pass, aspect_ratio_error: c.aspect_ratio_error, scale_error: c.scale_error ?? null,
                   issues: c.issues, at: new Date().toISOString(), objects }
        results.push({ name: n, ...t.last, mirrored: c.mirrored, quarter_turns: c.quarter_turns ?? 0, model_length_m: c.model_length_m ?? null,
                       overlay: c.overlay, stations: c.stations || null })
        lines.push(`[${targetKey(file, n)}] ${n} (${t.view}, ${objects.length ? objects.join(', ').slice(0, 120) : 'all visible geometry'}) rev ${v.scene_revision}: IoU ${c.iou.toFixed(3)} ` +
                   `(${pass ? 'PASS' : 'FAIL'}, needs ${t.min_iou}) · length:height model ${c.model_aspect} vs reference ${c.ref_aspect} ` +
                   `(${c.aspect_ratio_error >= 0 ? '+' : ''}${(c.aspect_ratio_error * 100).toFixed(0)}%)` +
                   (c.scale_error != null ? ` · length ${c.model_length_m} m vs ${t.real_length_m} m (${(c.scale_error * 100).toFixed(0)}%)` : '') +
                   (c.quarter_turns || c.mirrored ? ` · orientation found automatically: model turned ${(c.quarter_turns || 0) * 90}°${c.mirrored ? ', mirrored' : ''}` : ''))
        for (const i of c.issues || []) lines.push(`   - ${i}`)
        if (c.stations?.length) {
          // the reference's outline in this scene's coordinates: what to build to
          const st = c.stations
          lines.push(`   reference outline in scene coordinates (${st[0].along} position: reference ${st[0].height_axis} bottom…top | model):`)
          lines.push('   ' + st.map((x) => `${st[0].along}${x.position}: ${x.reference ? `${x.reference[0]}…${x.reference[1]}` : '—'} | ${x.model ? `${x.model[0]}…${x.model[1]}` : '—'}`).join(' · '))
        }
        if (images.length < 3) images.push({ data: fs.readFileSync(c.overlay), mime: 'image/png', name: `compare-${n}-rev${v.scene_revision}.png` })
      }
      this.saveTargets(file, T)
      this.ledger.append(sessionID, { tool: 'blender_target', op, file, results })
      const failed = results.filter((x) => !x.pass)
      if (failed.length) lines.push(`NOT matching yet: ${failed.map((x) => x.name).join(', ')}. Change the geometry where the lines above say, then compare again; ` +
                                    'do not describe the model as matching the reference while this fails.')
      if (missing.length) lines.push(`NOT measured: ${missing.join(', ')} — no verdict for ${missing.length === 1 ? 'it' : 'them'}.`)
      if (!failed.length && !missing.length) lines.push(`All ${results.length} target(s) match within their thresholds.`)
      const all = !failed.length && !missing.length && results.length > 0
      // the same verdicts as acceptance signals (deliverables/acceptance-protocol.md): Trace binds them to goals
      const acceptance = [
        ...results.map((x) => ({ key: targetKey(file, x.name), pass: x.pass, subject: x.objects?.join(', ').slice(0, 200) || null,
          summary: `IoU ${x.iou} ${x.pass ? '≥' : '<'} ${T.targets[x.name].min_iou}${x.issues?.[0] ? `; ${x.issues[0]}` : ''}`,
          measure: { metric: 'iou', value: x.iou, threshold: T.targets[x.name].min_iou, comparator: '>=' }, state: `scene rev ${x.scene_revision}`,
          evidence: { media: x.overlay ? [x.overlay] : [] }, diff: { media: x.overlay ? [x.overlay] : [] }, modality: 'model',
          // protocol v1.1: the differences themselves, kept by Trace with each measurement
          findings: (x.issues || []).slice(0, 8).map((what) => ({ where: what.split(':')[0], what, severity: 'error' })),
          reference: { media: [T.targets[x.name].image], label: T.targets[x.name].source } })),
        ...missing.map((n) => ({ key: targetKey(file, n), pass: null, summary: `not measured: ${n}` }))]
      return ok(lines.join('\n'), { results, missing, all_match: all, acceptance }, images)
    }
    return fail(`op must be set, compare, list or remove`, { code: 'VALIDATION_FAILED' })
  }

  /**
   * Quality gates (gates.py): the live scene through the bridge, or a saved .blend in a separate headless Blender. Each gate comes back as an acceptance
   * signal bound to the scene snapshot it measured, so the execution kernel and Trace judge a stage as they judge any measurement.
   */
  async gates(sessionID, args, ctx = {}) {
    const names = Array.isArray(args.gates) && args.gates.length ? args.gates : undefined
    let spec = args.spec && typeof args.spec === 'object' ? args.spec : undefined
    if (!spec && args.spec_path) {
      try {
        spec = JSON.parse(fs.readFileSync(args.spec_path, 'utf8'))
      } catch (e) {
        return fail(`cannot read the gate spec ${args.spec_path}: ${e.code || e.message}`, { code: 'IO_PATH' })
      }
    }
    if (args.stage) spec = { ...(spec || {}), stage: String(args.stage) }
    this.governor.investigated(sessionID, 'audit')
    if (args.blend) {
      const blend = path.resolve(args.blend)
      if (!fs.existsSync(blend)) return fail(`no scene file at ${blend}`, { code: 'VALIDATION_FAILED' })
      let job = this.jobs.start({ kind: 'gates', blend, spec: { spec: spec || {}, gates: names } })
      job = await this.waitJob(job.id, args.wait_s ?? 600, ctx)
      const v = this.jobs.engine(job)
      if (job.state !== 'SUCCEEDED' || !v) return fail(`quality gates on ${blend}: the headless job ${job.id} ${job.state}${job.result?.error ? ` — ${job.result.error}` : ''}\n${this.jobs.tail(job, 1200)}`,
                                                        { code: 'JOB_FAILED', details: { job: job.id } }, { job: job.id, state: job.state })
      return this.gatesResult(sessionID, { ...v, job: job.id })
    }
    const r = await this.rpc('gates', { spec, gates: names }, sessionID, { waitMs: this.slowWaitMs })
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_audit', (r2) => r2.ok ? this.gatesResult(sessionID, r2.result) : this.errorResult(sessionID, r2, 'quality gates failed'))
    if (!r.ok) return this.errorResult(sessionID, r, 'quality gates failed')
    return this.gatesResult(sessionID, r.result)
  }

  gatesResult(sessionID, v) {
    const s = this.session(sessionID)
    if (v.header) this.touch(sessionID, v.header)
    s.lastGates = { pass: v.pass, failed: v.failed, stage: v.stage, snapshot: v.scene_snapshot, revision: v.scene_revision ?? null, at: Date.now() }
    this.ledger.append(sessionID, { tool: 'blender_audit', kind: 'gates', call: this.currentCall, trace: this.currentTrace || null, scene: v.scene, stage: v.stage,
                                    snapshot: v.scene_snapshot, pass: v.pass, failed: v.failed, blend: v.job ? v.blend : null, job: v.job || null,
                                    gates: v.gates.map((g) => ({ gate: g.gate, pass: g.pass, failed: g.failed, checks: g.checks.length,
                                                                 objects: [...new Set(g.checks.filter((c) => c.pass === false).flatMap((c) => c.objects))].slice(0, 32) })) })
    const failing = v.gates.flatMap((g) => g.checks.filter((c) => c.pass !== true).map((c) => ({ gate: g.gate, ...c })))
    return ok(renderGates(v), { verdict: v.pass === true ? 'PASS' : v.pass === false ? 'FAIL' : 'INCOMPLETE', pass: v.pass, scene: v.scene, stage: v.stage,
                                scene_snapshot: v.scene_snapshot, scene_revision: v.scene_revision ?? null, frame: v.frame, failed: v.failed,
                                gates: v.gates.map((g) => ({ gate: g.gate, pass: g.pass, coverage: g.coverage, checks: g.checks.length, failed: g.failed })),
                                failing: failing.slice(0, 40), ...(v.job ? { job: v.job, blend: v.blend } : {}), acceptance: v.signals })
  }

  async audit(sessionID, args, ctx = {}) {
    if (args.gates !== undefined || args.spec || args.spec_path) return this.gates(sessionID, args, ctx)
    const s = this.session(sessionID)
    this.touch(sessionID, null)
    this.governor.investigated(sessionID, 'audit')
    if (args.job_id) {
      let job = this.jobs.get(args.job_id)
      if (!job) return fail(`unknown job ${args.job_id}`, { code: 'VALIDATION_FAILED' })
      if (job.state === 'RUNNING') job = await this.waitJob(job.id, args.wait_s ?? 600, ctx)
      if (job.state === 'SUCCEEDED' && this.jobs.audit(job)) return this.jobResult(sessionID, job)
      if (job.state !== 'SUCCEEDED' || job.kind !== 'render') return this.jobResult(sessionID, job)
      // a render from before audits existed: audit its image on the copy it rendered
      return this.job(sessionID, { op: 'start', kind: 'audit', image: job.output, focus: args.targets, wait_s: args.wait_s }, ctx)
    }
    const scope = args.scope || (args.targets?.length ? 'targets' : 'changed')
    if (scope === 'all' || args.image) {
      return this.job(sessionID, { op: 'start', kind: 'audit', targets: scope === 'all' ? undefined : (args.targets?.length ? args.targets : s.changed),
                                   image: args.image, focus: args.targets, previous: args.previous, max_crops: args.max_crops, wait_s: args.wait_s }, ctx)
    }
    const targets = scope === 'targets' ? (args.targets || []) : s.changed
    if (!targets.length) return ok(scope === 'changed' ? 'No object was changed by an edit of this session yet: blender_audit {scope:"all"} audits the whole scene, ' +
                                                         'or {scope:"targets", targets:[…]} the objects you name.' : 'give targets', { scope, checked: [] })
    const r = await this.rpc('audit', { kind: 'geometry', targets: targets.slice(0, 200), budget_s: AUDIT_GUI_BUDGET_S }, sessionID)
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_audit', (r2) => r2.ok ? this.auditResult(sessionID, scope, r2.result) : this.errorResult(sessionID, r2, 'audit failed'))
    if (!r.ok) return this.errorResult(sessionID, r, 'audit failed')
    return this.auditResult(sessionID, scope, r.result)
  }

  auditResult(sessionID, scope, v) {
    const s = this.session(sessionID)
    this.touch(sessionID, v.header)
    for (const p of v.resolved_pending || []) {
      delete s.auditPending[p.txn]
      if (s.pending?.txn === p.txn) s.pending = null
    }
    const lines = renderGeometryAudit(v, s.acceptedFindings, `audit of ${scope === 'changed' ? `the ${v.checked?.length ?? 0} object(s) your edits changed` : 'the given objects'}`)
    for (const p of v.resolved_pending || []) lines.push(`edit ${p.txn} (${p.intent || ''}) ACCEPTED: its audit findings are gone`)
    if (v.truncated) lines.push('the time budget ran out before every object was checked: blender_audit {scope:"all"} audits the whole scene headless')
    const open = openErrors(v.findings, s.acceptedFindings)
    s.lastAudit = { kind: scope, revision: v.header?.scene_revision ?? null, errors: v.errors, open: open.length, at: Date.now() }
    this.ledger.append(sessionID, { tool: 'blender_audit', scope, rev: v.header?.scene_revision ?? null, audit: auditBrief(v), resolved_pending: v.resolved_pending || null })
    return ok(lines.join('\n'), { scope, verdict: auditVerdict(v, open), audit: auditBrief(v), open_errors: open.map((f) => f.key) })
  }

  /** Remember the objects this session's edits changed (for blender_audit scope "changed" and a render's focus). */
  track(s, names, deleted = []) {
    const gone = new Set(deleted)
    for (const key of ['changed', 'sinceRender']) {
      const list = (s[key] || []).filter((n) => !gone.has(n))
      for (const n of names) if (n && !gone.has(n) && !list.includes(n)) list.push(n)
      s[key] = list.slice(-TRACKED)
    }
  }

  // ------------------------------------------------------------------ history (steps, checkpoints, restore)

  async history(sessionID, args, ctx = {}) {
    const op = String(args.op || 'list')
    const s = this.session(sessionID)
    if (op === 'restore' || op === 'checkpoint') {
      if (this.options.mode === 'read') return fail(`blender_history ${op} changes the scene; this session is read-only`, { code: 'VALIDATION_FAILED' })
      if (op === 'restore' && args.step === undefined) return fail('restore needs step (from blender_history list)', { code: 'VALIDATION_FAILED' })
      const refusal = op === 'restore' ? this.governor.check(sessionID, 'restore', { reflection: { cause: 'restore', evidence: 'history', change: 'restore' } }) : null
      if (refusal && refusal.code === 'OPERATION_IN_FLIGHT') return fail(renderRefusal(refusal), refusal)
      const params = { op, step: args.step, reason: args.reason, label: args.label, subgoal: 'restore',
                       expected_scene_revision: args.expected_scene_revision, ...(this.currentTrace ? { trace: this.currentTrace } : {}) }
      if (args.observe !== undefined) params.observe = args.observe && typeof args.observe === 'object' ? normalizeObserve(args.observe) : !!args.observe
      if (s.instance && op === 'restore') params.expected_instance = s.instance
      const r = await this.rpc('history', params, sessionID, { write: true, waitMs: this.slowWaitMs })
      if (r.pending) return this.pendingWrite(sessionID, r, 'blender_history', { op, step: args.step, label: args.label, reason: args.reason })
      if (!r.ok) return this.errorResult(sessionID, r, `history ${op} failed`)
      return this.historyWrite(sessionID, op, args, r.result)
    }
    if (op === 'check') return this.historyCheck(sessionID, args, ctx)
    const r = await this.rpc('history', { op, step: args.step, from: args.from, to: args.to, limit: args.limit, inventory: args.inventory }, sessionID)
    if (r.pending) return this.pendingRead(sessionID, r, 'blender_history', (r2) => r2.ok ? this.historyRead(sessionID, op, args, r2.result) : this.errorResult(sessionID, r2, `history ${op} failed`))
    if (!r.ok) return this.errorResult(sessionID, r, `history ${op} failed`)
    return this.historyRead(sessionID, op, args, r.result)
  }

  /**
   * The consistency check of a step's recorded scene diff: Blender names the step's two checkpoint files and what it recorded, a separate headless
   * Blender opens both, reads them again and recomputes the diff (scene_state.check_steps). The live scene is not touched and nothing is saved.
   */
  async historyCheck(sessionID, args, ctx = {}) {
    if (args.step === undefined) return fail('check needs step (from blender_history list)', { code: 'VALIDATION_FAILED' })
    const r = await this.rpc('history', { op: 'check_plan', step: args.step }, sessionID)
    if (r.pending) return pendingResult(r, 'history check')
    if (!r.ok) return this.errorResult(sessionID, r, 'history check failed')
    const plan = r.result
    this.touch(sessionID, plan.header)
    let job = this.jobs.start({ kind: 'diff_check', blend: plan.to_blend, spec: pick(plan, ['from_blend', 'to_blend', 'recorded', 'snapshots', 'origin_dir']) })
    job = await this.waitJob(job.id, 300, ctx)
    const v = this.jobs.engine(job)
    if (job.state !== 'SUCCEEDED' || !v) return fail(`history check of step ${plan.step}: the headless job ${job.id} ${job.state}${job.result?.error ? ` — ${job.result.error}` : ''}\n${this.jobs.tail(job, 1200)}`,
                                                      { code: 'JOB_FAILED', details: { job: job.id } }, { job: job.id, state: job.state })
    this.ledger.append(sessionID, { tool: 'blender_history', op: 'check', step: plan.step, base: plan.diff_base, consistent: v.consistent, problems: v.problems, job: job.id })
    const text = v.consistent
      ? `step ${plan.step}: CONSISTENT — its recorded scene diff (from step ${plan.diff_base}) equals the diff recomputed from the two checkpoint files, and both files read back as the snapshots recorded (${v.to.snapshot_sha256.slice(0, 12)}).`
      : `step ${plan.step}: INCONSISTENT — ${v.problems.map((p) => `${p.what}${p.fields ? ` (${[].concat(p.fields).slice(0, 8).join(', ')})` : ''}`).join('; ')}. ` +
        'The record and the files disagree: trust the files (blender_history restore brings a checkpoint back) and re-inspect before building on this step.'
    return ok(text, { step: plan.step, diff_base: plan.diff_base, consistent: v.consistent, problems: v.problems, job: job.id,
                      acceptance: [{ key: `blender_scene_diff:step${plan.step}`, modality: 'model', state: `scene:${v.to.snapshot_sha256.slice(0, 12)}`, pass: v.consistent,
                                     summary: v.consistent ? 'the recorded diff equals the diff recomputed from the checkpoint files' : 'the recorded diff differs from the files',
                                     measure: { metric: 'differing_fields', value: v.problems.reduce((n, p) => n + ([].concat(p.fields || [1]).length), 0), threshold: 0, comparator: '<=' },
                                     coverage: { complete: true, checked: 2 }, findings: v.problems.slice(0, 8).map((p) => ({ where: `step ${plan.step}`, what: p.what, severity: 'error' })) }] })
  }

  /** The result of a history write (restore / checkpoint), also when it arrived late through blender_job wait. */
  historyWrite(sessionID, op, args, v) {
    const s = this.session(sessionID)
    this.touch(sessionID, v.header)
    {
      if (op === 'checkpoint') {
        this.ledger.append(sessionID, { tool: 'blender_history', op, step: v.step, checkpoint: v.checkpoint?.path || null, label: args.label })
        s.lastStep = { step: v.step, state: 'ACCEPTED', revision: v.header?.scene_revision ?? null }
        return ok(`step ${v.step} saved (${args.label || 'checkpoint'}): ${v.checkpoint?.path} · ${v.checkpoint?.bytes} bytes · ${v.objects} objects`, v)
      }
      // a restore is reported like an edit: state, revisions, verification, frames
      s.digests = {}  // every object is new after a restore
      if (v.state === 'ACCEPTED') {
        s.lastAccepted = { txn: v.txn, intent: `restore step ${v.restored_step}`, revision: v.revision_after, step: v.step }
        s.rollback = { txn: v.txn, snapshot: null, undo: !!v.undo_step, step: v.pre_step }
        s.pending = null
      } else if (v.state === 'VERIFYING') {
        s.pending = { txn: v.txn, intent: `restore step ${v.restored_step}`, subgoal: 'restore', revision: v.revision_after, step: v.step }
      }
      if (v.step) s.lastStep = { step: v.step, state: v.state, revision: v.revision_after ?? null }
      if (v.state === 'NEEDS_HUMAN') s.lastFailure = { code: v.error?.code, message: v.error?.message, subgoal: 'restore', txn: v.txn }
      let frames = null
      if (v.observe) frames = this.deliverFrames(sessionID, v.observe, {}, false, null)
      this.ledger.append(sessionID, { tool: 'blender_history', op, txn: v.txn, step: v.step ?? null, restored_step: v.restored_step, pre_step: v.pre_step,
                                      state: v.state, rev_before: v.revision_before, rev_after: v.revision_after, reason: args.reason,
                                      verification: v.verification ? { verdict: v.verification.verdict } : null, replaced: v.replaced || null,
                                      evidence: frames ? frames.structured.observations.map((o) => ({ id: o.id, frame: o.frame_hash, png: o.png_sha256, view: o.name, rev: o.scene_revision })) : [],
                                      error: v.error || null })
      const text = renderRestore(v)
      const structured = { state: v.state, txn: v.txn, step: v.step ?? null, restored_step: v.restored_step, pre_step: v.pre_step,
                           scene_revision: v.revision_after ?? v.header?.scene_revision, verification: v.verification?.verdict || null, error: v.error || null }
      if (['REJECTED', 'NEEDS_HUMAN'].includes(v.state)) return fail(text, v.error, structured)
      if (frames) return ok(`${text}\n${frames.text}`, { ...structured, observations: frames.structured.observations }, frames.images)
      return ok(text, structured)
    }
  }

  historyRead(sessionID, op, args, v) {
    this.touch(sessionID, v.header)
    this.governor.investigated(sessionID, 'history')
    if (op === 'show') {
      const row = v.txn ? this.ledger.findTxn(v.txn) : null
      if (row?.mutation) v.mutation = row.mutation
      if (row?.kept) v.kept = row.kept
      if (row?.notes) v.notes = row.notes
      const images = []
      const frames = []
      for (const ev of row?.evidence || []) {
        const png = ev.png ? this.ledger.readFrame(ev.png) : null
        frames.push({ id: ev.id, view: ev.view || null, rev: ev.rev, available: !!png })
        if (png && args.frames !== false && images.length < 4) images.push({ data: png, mime: ev.mime || 'image/png', name: `step-${v.step}-${ev.view || ev.id}.${ev.mime === 'image/jpeg' ? 'jpg' : 'png'}` })
      }
      v.frames = frames
      return ok(renderStep(v), v, images)
    }
    if (op === 'diff') return ok(renderDiff(v), v)
    return ok(renderSteps(v), v)
  }

  async control(sessionID, args) {
    const op = String(args.op || 'health')
    if (op === 'health') {
      const r = await this.bridge.request('status', {})
      if (!r.ok) {
        const diagnosis = await this.diagnose(sessionID)
        return ok(`Blender bridge unreachable: ${diagnosis.why}\nnext: ${diagnosis.next_action}`, { connected: false, diagnosis })
      }
      const v = r.result
      this.touch(sessionID, { scene_revision: v.scene_revision, context_revision: v.context_revision })
      return ok(`Blender bridge connected (add-on ${this.bridge.hello?.addon}, Blender ${this.bridge.hello?.blender}) · rev ${v.scene_revision} · ` +
                `activity ${v.activity?.state} · paused ${v.paused} · render ${v.render?.active ? 'running' : 'no'} · lease ${v.lease ? v.lease.session : 'free'} · ` +
                `main ${v.main?.our_op ? `busy (${v.main.our_op.op})` : v.main?.stalled_s > 0.5 ? `blocked ${v.main.stalled_s}s` : 'free'}`, v)
    }
    if (op === 'launch') return this.launch(sessionID, args)
    if (op === 'lease_release') {
      const sent = this.noteWrite(sessionID, 'lease_release', null)
      const r = await this.bridge.request('lease_release', { session: sessionID })
      Object.assign(sent, { definitive: true, out: r })
      return r.ok ? ok(`lease released: ${r.result.released}`, r.result) : this.errorResult(sessionID, r, 'lease release failed')
    }
    if (op === 'pause') {
      const sent = this.noteWrite(sessionID, 'pause', null)
      const r = await this.bridge.request('pause', {})
      Object.assign(sent, { definitive: true, out: r })
      return r.ok ? ok('AI writes paused in Blender. Only the user can resume (OpenCode panel in Blender).', r.result) : this.errorResult(sessionID, r, 'pause failed')
    }
    if (op === 'replan') {
      const res = this.governor.replan(sessionID, args.subgoal, args.plan)
      this.ledger.append(sessionID, { tool: 'blender_control', op: 'replan', subgoal: args.subgoal, plan: args.plan, result: res })
      return res.ok ? ok(`replan accepted for "${args.subgoal}"; writes allowed again (replans: ${res.replans}).`, res) : fail(`replan refused: ${res.why}`, { code: 'VALIDATION_FAILED' }, res)
    }
    if (op === 'governor') {
      const g = this.governor.session(sessionID)
      return ok(JSON.stringify([...g.subgoals.values()].map((x) => this.governor.view(x))), { subgoals: [...g.subgoals.values()].map((x) => this.governor.view(x)) })
    }
    return fail(`unknown control op '${op}'`, { code: 'VALIDATION_FAILED', details: { valid: ['health', 'launch', 'lease_release', 'pause', 'replan', 'governor'] } })
  }

  /** Start the transient unit; resolves with systemd-run's exit code and stderr. */
  startUnit(argv) {
    return new Promise((resolve) => {
      let err = ''
      const child = spawn('systemd-run', argv, { stdio: ['ignore', 'ignore', 'pipe'] })
      child.stderr.on('data', (d) => { err += d })
      child.on('error', (e) => resolve({ code: -1, err: e.message }))
      child.on('exit', (code) => resolve({ code, err: err.trim() }))
    })
  }

  /** Open the Blender window with the bridge, as its own user unit: it outlives OpenCode restarts and shell cleanup
   *  (2026-11-07: a Blender started from a background shell lived in opencode.service and was killed with that shell,
   *  losing unsaved work). Never a second instance: an answering bridge or a running Blender GUI is reported instead. */
  async launch(sessionID, args) {
    const file = args.file ? String(args.file) : null
    if (file && !(path.isAbsolute(file) && /\.blend\d*$/i.test(file) && fs.existsSync(file)))
      return fail(`file must be an existing .blend given by absolute path: ${file}`, { code: 'VALIDATION_FAILED',
        next_action: 'Give the absolute path of a .blend (model_history list shows checkpoints), or launch without file for a new scene.' })
    if (await probePort(this.bridge.port)) {
      const h = await this.control(sessionID, { op: 'health' })
      return { ...h, text: `Blender is already running with the bridge; nothing was started.${file ? ' To open that file, ask the user or save first: a running scene is never replaced from here.' : ''}\n${h.text}` }
    }
    const procRoot = this.options.procRoot || '/proc'
    const unit = this.options.launchUnit || GUI_UNIT
    // On the agent screen the agent's Blender is its own: a Blender the user has open on their desktop (or another test's) is not this one and does not
    // stop it from starting (2026-11-09: the agent's Blender kept taking the user's desktop). On the user's display, one Blender at a time, as before.
    const agentScreen = this.options.launchDisplay !== 'user' && guiHost(this.options.guiHost) && launchDisplayEnv(this.options.launchDisplay).DISPLAY === AGENT_DISPLAY.DISPLAY
    const running = runningBlenderGUI(procRoot).filter((pid) => !agentScreen || inUnit(pid, unit, procRoot))
    const starting = running.filter((pid) => inUnit(pid, unit, procRoot))  // launched a moment ago, bridge not up yet: wait for it
    if (running.length && !starting.length)
      return fail(`Blender is already running (pid ${running.join(', ')}) but its bridge does not answer on port ${this.bridge.port}; nothing was started.`,
                  { code: 'BRIDGE_NOT_ENABLED', next_action: 'Ask the user to enable the OpenCode Blender Bridge add-on in that window (Preferences → Add-ons), or to close it; a second Blender would split the work.' },
                  { state: 'REJECTED', pids: running })
    if (!starting.length) {
      const blender = this.options.blender || process.env.OBB_BLENDER || path.join(os.homedir(), '.local/bin/blender')
      // the bridge it starts must be the one this runtime talks to: same port, same token file
      const extra = { ...(this.bridge.port !== DEFAULT_PORT ? { OBB_PORT: this.bridge.port } : {}),
                      ...(this.bridge.tokenFile !== defaultTokenFile() ? { OBB_TOKEN_FILE: this.bridge.tokenFile } : {}), ...(this.options.launchEnv || {}) }
      // On the agent screen, through the GUI host every agent app uses (capkit gui_host): Blender gets a nested screen of its own as one window there,
      // titled "Blender · <session>", with the bar a person takes over or hands back with; edits read that control state first.
      const host = this.options.launchDisplay === 'user' ? null : guiHost(this.options.guiHost)
      const env = launchDisplayEnv(this.options.launchDisplay)
      const hosted = host && env.DISPLAY === AGENT_DISPLAY.DISPLAY
      if (hosted) this.guiSession = path.join(os.homedir(), '.local/state/opencode-blender/gui', unit)
      const app = hosted ? ['/usr/bin/python3', '-B', host, '--session', this.guiSession, '--display', String(freeDisplay()), '--host-display', AGENT_DISPLAY.DISPLAY,
                            '--host-xauthority', AGENT_DISPLAY.XAUTHORITY, '--width', '1920', '--height', '1080', '--scale', '1',
                            '--title', `Blender · ${String(sessionID || 'agent').slice(-8)}`, '--', blender] : null
      const started = await this.startUnit(hosted ? launchArgv(app[0], file, env, { unit, extra, argv: app.slice(1) }) : launchArgv(blender, file, env, { unit, extra }))
      // "already exists/loaded": a launch from a moment ago is still starting; wait for it instead of starting another
      if (started.code !== 0 && !/already (exists|loaded|active)/i.test(started.err))
        return fail(`could not start Blender: systemd-run exited ${started.code}${started.err ? `: ${started.err.slice(0, 300)}` : ''}`,
                    { code: 'LAUNCH_FAILED', next_action: 'Ask the user to start Blender; nothing was started.' }, { state: 'NOT_EXECUTED' })
    }
    const begun = Date.now()
    const deadline = begun + this.launchWaitMs
    while (Date.now() < deadline && !(await probePort(this.bridge.port))) {
      await sleep(500)
      // a Blender that exits during startup (no display, a crash) does not get a 90 s wait
      if (Date.now() - begun > 5000 && !runningBlenderGUI(procRoot).some((pid) => inUnit(pid, unit, procRoot)) && !(await probePort(this.bridge.port)))
        return fail(`Blender exited while starting; nothing is running. Its log: journalctl --user -u ${unit} -n 50`,
                    { code: 'LAUNCH_FAILED', next_action: 'Read that log, or ask the user to start Blender.' }, { state: 'NOT_EXECUTED', unit })
    }
    if (!(await probePort(this.bridge.port)))
      return ok(`Blender was started (unit ${unit}) but its bridge did not answer within ${Math.round(this.launchWaitMs / 1000)} s. ` +
                `Check again with blender_control {op:"health"} in a moment; its log: journalctl --user -u ${unit}. Do not start another one.`,
                { state: 'STARTING', unit })
    const h = await this.control(sessionID, { op: 'health' })
    this.ledger.append(sessionID, { tool: 'blender_control', op: 'launch', unit, file, waited: starting.length ? starting : null })
    return { ...h, text: `Blender started (its own unit ${unit}: it keeps running when OpenCode restarts; the user closes it like any window)` +
                         `${file ? ` with ${file}` : ''}.\n${h.text}\nnext: blender_inspect for the scene and its revision.` }
  }

  async lookup(sessionID, args) {
    const kind = String(args.kind || 'auto').toLowerCase()
    const q = String(args.query || '').trim()
    if (kind === 'help') {
      const key = q.toLowerCase()
      const text = HELP[key] || [HELP.overview, `ops: ${HELP.ops}`, `predicates: ${HELP.predicates}`, `errors: ${HELP.errors}`, HELP.levels].join('\n')
      return ok(text, { help: key || 'all' })
    }
    if (kind === 'log') {
      const text = this.ledger.readLog(q)
      this.governor.investigated(sessionID, 'log')
      return text === null ? fail(`no log ${q}`, { code: 'VALIDATION_FAILED' }) : ok(text, { log: q })
    }
    const key = `${this.bridge.hello?.blender || '?'}|${kind}|${q}`
    let v = this.lookupCache.get(key)
    if (!v) {
      const r = await this.rpc('lookup', { query: q, kind }, sessionID)
      if (r.pending) return this.pendingRead(sessionID, r, 'blender_lookup', (r2) => r2.ok ? ok(renderLookup(r2.result), r2.result) : this.errorResult(sessionID, r2, 'lookup failed'))
      if (!r.ok) return this.errorResult(sessionID, r, 'lookup failed')
      v = r.result
      this.lookupCache.set(key, v)
    }
    this.session(sessionID).used = true
    this.governor.investigated(sessionID, 'lookup')
    return ok(renderLookup(v), v)
  }

  // ------------------------------------------------------------------ rolling state (runtime context)

  /** A write outlived its wait: it keeps running in Blender, so every further write of the session waits for it
   *  (OPERATION_IN_FLIGHT) until blender_job status/wait resolves it. Never re-sent. */
  pendingWrite(sessionID, r, tool, args) {
    this.governor.inFlight(sessionID).set(r.operation_id, { tool, since: Date.now(), state: r.state, args, subgoal: args?.subgoal || 'default' })
    return pendingResult(r, tool)
  }

  /** A read-only call outlived its wait: keep how to render its answer, so blender_job wait returns that answer. */
  pendingRead(sessionID, r, tool, finish) {
    for (const [id, p] of this.pendingReads) if (Date.now() - p.since > 3_600_000) this.pendingReads.delete(id)
    this.pendingReads.set(r.operation_id, { sessionID, tool, since: Date.now(), finish })
    return ok(`${tool} still ${r.state} in Blender (operation ${r.operation_id}); it is read-only and keeps running ` +
              '(a first capture in material/rendered shading compiles shaders). ' +
              `Next: blender_job {op:"wait", operation_id:"${r.operation_id}"} returns its result.`,
              { pending: true, operation_id: r.operation_id, state: r.state })
  }

  async contextValue(sessionID) {
    const s = this.sessions.get(sessionID)
    if (!s || !s.used) return null
    const st = this.bridge.connected ? await this.bridge.request('status', {}) : null
    const live = st?.ok ? st.result : null
    const g = this.governor.session(sessionID)
    const gov = [...g.subgoals.values()].filter((x) => x.status !== 'OK').map((x) => this.governor.view(x))
    return {
      blender: {
        connected: !!live,
        scene_revision: live?.scene_revision ?? s.revision,
        context_revision: live?.context_revision ?? s.contextRevision,
        changed_since_your_last_look: live && s.revision !== null && live.scene_revision !== s.revision
          ? `scene revision ${s.revision} → ${live.scene_revision}: re-inspect before writing` : null,
        file: live?.file ?? s.header?.file ?? null,
        dirty: live?.dirty ?? null,
        mode: s.header?.mode ?? null,
        active: s.header?.active ?? null,
        activity: live?.activity?.state ?? null,
        paused: live?.paused ?? null,
        goal: s.goal,
        last_accepted_edit: s.lastAccepted && { ...s.lastAccepted, stale: !!live && s.lastAccepted.revision !== live.scene_revision },
        pending_edit: s.pending,
        // Evidence is bound to the revision it was taken at: after any later change it no longer proves the present.
        last_verification: s.lastVerification && { ...s.lastVerification, stale: !!live && s.lastVerification.revision !== live.scene_revision },
        last_failure: s.lastFailure,
        rollback: s.rollback,
        last_step: s.lastStep || null,
        last_audit: s.lastAudit && { ...s.lastAudit, stale: !!live && s.lastAudit.revision !== null && s.lastAudit.revision !== live.scene_revision },
        edits_pending_for_audit: Object.keys(s.auditPending || {}).length ? s.auditPending : null,
        changed_since_last_render: s.sinceRender?.length ? s.sinceRender.slice(0, 12) : null,
        governor: gov.length ? gov : null,
        unknown_operations: [...g.inFlight.keys()],
        frames: this.frames.stats(sessionID),
      },
    }
  }
}

// ------------------------------------------------------------------ results & rendering

const TARGET_PY = fileURLToPath(new URL('./target_compare.py', import.meta.url))
const TARGET_VIEWS = ['front', 'back', 'left', 'right', 'top', 'bottom']
const TARGET_MIN_IOU = 0.85

const targetKey = (file, name) => `blender_target:${path.basename(file || 'unsaved')}#${name}`

function targetLine(t) {
  const l = t.last
  return `- ${t.name}: ${t.view} view of ${path.basename(t.source || t.image)}${t.objects?.length ? ` · objects ${t.objects.join(', ').slice(0, 80)}` : ''} · ` +
    (l ? `last compare rev ${l.scene_revision}: IoU ${l.iou} ${l.pass ? 'PASS' : 'FAIL'}` : 'never compared') + ` (needs ${t.min_iou})`
}

function ok(text, structured = {}, images = []) {
  return { ok: true, text, structured, images }
}

function fail(text, error, structured = {}) {
  return { ok: false, text, structured: { ...structured, error }, images: [] }
}

function pendingResult(r, what = 'operation') {
  return ok(`${what} still ${r.state} in Blender (operation ${r.operation_id}). It keeps running; do NOT re-send it. ` +
            `Next: blender_job {op:"wait", operation_id:"${r.operation_id}"}.`, { pending: true, operation_id: r.operation_id, state: r.state })
}

function pick(o, keys) {
  return Object.fromEntries(keys.filter((k) => o[k] !== undefined && o[k] !== null).map((k) => [k, o[k]]))
}

function readJSON(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'))
  } catch {
    return null
  }
}

/** A snapshot or identify job in words: what was read or written, and what a uid taken from a name means. */
function identityText(job, out) {
  if (!out) return job.state === 'RUNNING' ? [] : [`no ${job.kind} receipt${job.result?.error ? ` · ${job.result.error}` : ''}`]
  if (job.kind === 'snapshot') {
    const by = out.identity?.by_source || {}
    return [`scene snapshot: ${out.snapshot} · snapshot_sha256 ${out.snapshot_sha256} · frames ${out.frames.join('-')} · ${out.resolution.join('×')} · nothing rendered`,
            `${out.objects} objects: ${by.property ?? 0} with their own opencode_uid, ${by.name ?? 0} known by a uid derived from the name` +
            `${by.name ? ' (a rename changes those; model_job {kind:"identify", blend, save:true} writes lasting uids into a saved .blend)' : ''}`]
  }
  const n = out.assigned.length
  const skipped = out.skipped.length ? ` · ${out.skipped.length} skipped (${out.skipped[0].why})` : ''
  if (out.saved) {
    return [`identify: ${n} object(s) got an opencode_uid in ${out.blend} (${out.kept} already had one${skipped}) · written and read back`,
            `backup of the file as it was: ${out.backup} (sha256 ${out.sha256.before.slice(0, 12)}…); now ${out.sha256.after.slice(0, 12)}…`,
            ...(out.note ? [out.note] : [])]
  }
  return [`identify (${out.dry_run ? 'dry run, ' : ''}nothing written): ${n} object(s) of ${out.blend} ${out.dry_run ? 'would get' : 'need'} an opencode_uid, ` +
          `${out.kept} already have one${skipped}${out.converts ? ` · ${out.converts}` : ''}`]
}

/** A measured Vector-pass reading as the displacement it gives in OpenCV pixels: "(+X, -Y)". */
function readingText(r) {
  if (!r?.pair) return 'not measured'
  return `(${r.sign_x < 0 ? '-' : '+'}${r.pair[0]}, ${r.sign_y < 0 ? '-' : '+'}${r.pair[1]})`
}

/** The size the add-on compares a finding by (its `_value`): penetration depth, overlap area or gap. */
function findingValue(f) {
  const v = Number(f?.depth || f?.area_cm2 || f?.gap || 0)
  return Number.isFinite(v) ? v : 0
}

export const AGENT_DISPLAY = { DISPLAY: process.env.OPENCODE_AGENT_DISPLAY || ':418', XAUTHORITY: path.join(os.homedir(), '.local/state/opencode-browser-private-display/Xauthority') }

/**
 * Where the agent's Blender window goes. By default the agent screen (the private X screen the agents' browsers, GIMP and Kdenlive run on, shown to the
 * user in the one "Agent 屏幕" view where a person can click in and help), so it never takes the user's desktop, mouse or keyboard (user 2026-11-09:
 * "比如每次blender都占用"). `launchDisplay: "user"` keeps the old place, this process's own display; so does an agent screen that is not running.
 */
export function launchDisplayEnv(choice = 'agent', env = process.env, exists = fs.existsSync) {
  if (choice === 'user') return env
  const n = AGENT_DISPLAY.DISPLAY.replace(/^:/, '').split('.')[0]
  if (!exists(`/tmp/.X11-unix/X${n}`) || !exists(AGENT_DISPLAY.XAUTHORITY)) return env
  const { WAYLAND_DISPLAY: _w, XDG_SESSION_TYPE: _t, ...rest } = env
  return { ...rest, ...AGENT_DISPLAY, XDG_SESSION_TYPE: 'x11' }
}

/** systemd-run arguments for the Blender window: a transient user service, so Blender belongs to neither the OpenCode
 *  service nor a shell. The display comes from this process when it has one (else the user manager's environment). */
export function launchArgv(blender, file, env = process.env, { unit = GUI_UNIT, extra = {}, argv = [] } = {}) {
  const display = ['DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'XDG_SESSION_TYPE'].filter((k) => env[k]).map((k) => `--setenv=${k}=${env[k]}`)
  const more = Object.entries(extra).filter(([, v]) => v !== undefined && v !== null && v !== '').map(([k, v]) => `--setenv=${k}=${v}`)
  return ['--user', `--unit=${unit}`, '--collect', '--quiet', `--working-directory=${os.homedir()}`, ...display, ...more, '--', blender, ...argv, ...(file ? [file] : [])]
}

/** The GUI host every agent app runs under (capkit gui_host.py): the configured one, else the newest capability-kernel release's. */
export function guiHost(configured, root = path.join(os.homedir(), '.local/share/opencode-capability-kernel/releases')) {
  if (configured) return fs.existsSync(configured) ? configured : null
  try {
    const found = fs.readdirSync(root).map((r) => path.join(root, r, 'capkit/gui_host.py')).filter((f) => fs.existsSync(f))
    return found.sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0] || null
  } catch { return null }
}

/** A free X display number for a nested screen (the range capkit uses). */
export function freeDisplay(exists = fs.existsSync) {
  for (let n = 460; n < 520; n++) if (!exists(`/tmp/.X11-unix/X${n}`) && !exists(`/tmp/.X${n}-lock`)) return n
  throw new Error('no free X display number')
}

/** Who controls the agent's Blender window, from its GUI host's control state: "agent", "human" or "paused". Undefined when it has none, or when the host
 *  that wrote it is gone (a window closed long ago holds nothing back). */
export function guiControl(sessionDir, alive = (pid) => fs.existsSync(`/proc/${pid}`)) {
  if (!sessionDir) return undefined
  try {
    const gui = JSON.parse(fs.readFileSync(path.join(sessionDir, 'gui.json'), 'utf8'))
    if (!gui?.host_pid || !alive(gui.host_pid)) return undefined
    return JSON.parse(fs.readFileSync(path.join(sessionDir, 'control.json'), 'utf8'))
  } catch { return undefined }
}

/** Pids of this user's interactive Blender processes (headless `-b` jobs excluded). */
export function runningBlenderGUI(procRoot = '/proc') {
  const uid = process.getuid?.()
  const out = []
  let entries = []
  try { entries = fs.readdirSync(procRoot) } catch { return out }
  for (const pid of entries) {
    if (!/^\d+$/.test(pid)) continue
    try {
      if (uid !== undefined && fs.statSync(`${procRoot}/${pid}`).uid !== uid) continue
      const argv = fs.readFileSync(`${procRoot}/${pid}/cmdline`, 'utf8').split('\0').filter(Boolean)
      if (!argv.length || path.basename(argv[0]) !== 'blender') continue
      if (argv.some((a) => a === '-b' || a === '--background')) continue
      out.push(Number(pid))
    } catch {}
  }
  return out
}

/** Whether pid runs in the given transient user unit (a Blender this tool launched and that may still be starting). */
export function inUnit(pid, unit, procRoot = '/proc') {
  try { return fs.readFileSync(`${procRoot}/${pid}/cgroup`, 'utf8').includes(`/${unit}.service`) } catch { return false }
}

function normalizeObserve(o) {
  if (o === true) return {}
  const views = [...(o.views || []), ...(o.custom_views || []).map((c) => ({ kind: 'custom', ...c }))]
  return { ...pick(o, ['targets', 'max_size', 'shading']), ...(views.length ? { views } : {}) }
}

function framingNotes(im) {
  const notes = []
  if (im.cutaway?.length) notes.push(`cut away for this close-up: ${im.cutaway.slice(0, 6).join(', ')} (between the eye and the targets)`)
  if (im.fallback) notes.push(`${im.fallback.why}: this is the ${im.view?.kind || 'other'} view with the targets drawn alone`)
  if (im.useless) notes.push('UNUSABLE: one flat colour from every side tried — check the targets are visible')
  if (!im.fallback && !im.useless && im.flat > 0.92 && im.view?.kind !== 'viewport') notes.push(`${Math.round(im.flat * 100)}% one flat colour`)
  if (im.isolated) {
    const enc = Object.entries(im.isolated.encloses || {})
    notes.push(enc.length ? `isolated: hid ${enc.map(([o, ts]) => `${o} (its bounds enclose ${ts.join(', ')})`).join('; ')} for this capture only`
                          : `isolated: ${im.isolated.hidden_count} other object(s) hidden for this capture only`)
  }
  for (const [t, by] of Object.entries(im.occluders || {})) notes.push(`${t} may be behind ${by.join(', ')} (isolate:true draws targets alone)`)
  return notes.length ? ` · ${notes.join(' · ')}` : ''
}

function describeView(v = {}) {
  if (v.kind === 'viewport') return '(user viewport)'
  if (v.kind === 'roi' && v.of === 'camera') return `(scene camera zoomed ×${v.zoom} onto ${(v.targets || []).slice(0, 4).join(', ')}${(v.targets || []).length > 4 ? ' …' : ''})`
  if (v.kind === 'roi') return `(render crop ${JSON.stringify(v.rect)}${v.label ? ` · ${v.label}` : ''})`
  if (v.kind === 'render') return '(the render)'
  if (v.kind === 'camera') return `(camera ${v.camera})`
  return `(${v.ortho ? 'ortho' : 'persp'}${v.lens ? ` ${v.lens}mm` : ''}, from ${JSON.stringify(v.from)} → ${JSON.stringify(v.look_at)})`
}

function header(h) {
  if (!h) return ''
  return `rev ${h.scene_revision}${h.context_revision !== undefined ? `/ctx ${h.context_revision}` : ''} · ${h.mode} · active ${h.active ?? '—'} · ${h.activity}`
}

function renderRefusal(r) {
  const g = r.governor ? ` · governor: ${r.governor.subgoal} ${r.governor.status} (${r.governor.consecutive_failures}/${r.governor.budget} failed)` : ''
  return `REFUSED ${r.code}: ${r.message}${g}\nnext: ${r.next_action || ''}`
}

function verdictLine(x) {
  const mark = x.verdict === 'SUPPORTED' ? '✓' : x.verdict === 'REFUTED' ? '✗' : '?'
  const what = x.kind === 'prop' ? `${x.object || ''}.${x.path}` : x.kind === 'expr' ? x.expr : `${x.object || ''}${x.support ? ` on ${x.support}` : ''}`
  const actual = x.verdict === 'SUPPORTED' ? '' : ` (actual ${JSON.stringify(x.actual ?? x.error ?? null)?.slice(0, 160)}${x.expected !== undefined ? `, expected ${JSON.stringify(x.expected)}` : x.min !== undefined || x.max !== undefined ? `, range ${x.min ?? '…'}–${x.max ?? '…'}` : ''})`
  const by = x.kind === 'count' && x.verdict === 'REFUTED' && x.by_type ? ` · by type ${JSON.stringify(x.by_type)}` : ''
  return `${mark} ${x.kind} ${what}${actual}${by}${x.verdict === 'REFUTED' && x.source === 'yours' ? ' · your check' : ''}`
}

function renderVerification(v) {
  const lines = [`verification ${v.verdict}${v.txn ? ` · ${v.txn.txn_id} → ${v.txn.state}` : ''}${v.note ? ` · ${v.note}` : ''}`]
  for (const x of v.results || []) lines.push(`  ${verdictLine(x)}`)
  if (v.verdict === 'UNRESOLVED') lines.push('  UNRESOLVED is not success: add checkable predicates or a visual verdict.')
  return lines.join('\n')
}

function renderEdit(e, { governor, logRef, autoRollback, error }) {
  const lines = []
  const flow = (e.transitions || []).map(([s]) => s).join('→')
  lines.push(`Blender edit ${e.state} · txn ${e.txn}${e.level ? ` · level ${e.level}` : ''} · ${e.revision_before !== undefined ? `rev ${e.revision_before}→${e.revision_after ?? e.header?.scene_revision}` : header(e.header)}`)
  if (flow) lines.push(flow)
  if (error) {
    lines.push(`${error.code}: ${error.message}`)
    const d = error.details || {}
    const facts = pick(d, ['valid', 'closest', 'hint', 'context', 'root', 'expected', 'actual', 'changed_since', 'holder', 'modal', 'type', 'missing', 'key', 'operator', 'targets'])
    if (facts.changed_since) facts.changed_since = facts.changed_since.map((c) => `rev ${c.scene_revision} ${c.cause}${c.ids ? `: ${c.ids.map((i) => `${i[0]} ${i[1]}${i[3] ? `[${i[3]}]` : ''}`).slice(0, 6).join(', ')}` : ''}`)
    if (Object.keys(facts).length) lines.push(`facts: ${JSON.stringify(facts).slice(0, 1200)}`)
    if (d.capsule) lines.push(`current: ${header({ ...d.capsule, active: d.capsule.active_object, activity: d.capsule.activity?.state })}`)
    if (d.stdout) lines.push(`stdout (tail): ${String(d.stdout).slice(-600)}`)
    if (error.next_action) lines.push(`next: ${error.next_action}`)
  }
  if (e.revert) lines.push(`revert: ${e.revert.ok ? 'restored the checkpoint exactly (fingerprints match)' : `NOT exact — ${e.revert.why || JSON.stringify(e.revert)}`}`)
  if (e.kept) {
    lines.push(`KEPT, pending: ${e.kept.why}.`)
    if (e.kept.refuted) lines.push('  next: if your expectation was wrong → blender_verify {txn, predicates: <corrected>} or blender_txn {op:"accept", txn, reason}; ' +
               'if the scene is wrong → blender_txn {op:"revert", txn}, or accept and fix forward with a new edit. Look at the frames below first.')
    if (e.kept.audit) lines.push('  next: fix what the audit found with your next edit (this pending edit does not block it; it is accepted when the fix ' +
               'clears the findings), or blender_txn {op:"accept", txn, reason} if it is intended. Do not call the work done while it is pending.')
  }
  for (const n of e.notes || []) lines.push(`note: ${n}`)
  if (e.state === 'ACCEPTED' || e.state === 'VERIFYING') {
    const made = e.uids?.created || {}
    const ch = [...(e.created || []).map((n) => `${n} (created${made[n] ? `, uid ${made[n]}` : ''})`), ...(e.deleted || []).map((n) => `${n} (deleted)`),
                ...(e.changed_targets || []).filter((n) => !(e.created || []).includes(n)),
                ...(e.created_data || []).map(([kind, n]) => `${kind} ${n} (new)`)]
    // the raw depsgraph list only when nothing better is known (code edits without targets): objects whose geometry or
    // transform moved; it never lists objects that merely got a shading re-evaluation
    const fallback = (e.touched_objects || []).filter((n) => !ch.includes(n)).slice(0, 8)
    lines.push(`changed: ${[...ch, ...(ch.length ? [] : fallback)].join(', ') || (e.changed ? 'scene data (no object geometry/transform; see blender_inspect changes)' : 'nothing')}` +
               `${e.undo_step ? ' · one undo step for the user' : ''}${e.snapshot ? ` · checkpoint ${e.snapshot.path}` : ''}` +
               `${e.step ? ` · history step ${e.step}${e.step_checkpoint ? ' (checkpoint saved)' : e.step_error ? ` (checkpoint NOT saved: ${e.step_error})` : ''}` : ''}`)
    for (const [name, f] of Object.entries(e.post || {})) {
      if (!f) continue
      lines.push(`  ${name}: ${f.type}${typeof f.uid === 'string' ? ` uid ${f.uid}` : ''} at ${JSON.stringify(f.world_location)} dims ${JSON.stringify(f.dimensions)}${f.mesh ? ` · ${f.mesh.verts}v/${f.mesh.faces}f` : ''} · digest ${f.digest}`)
    }
  }
  lines.push(...opLines(e.results))
  if (e.scene_diff) lines.push(...diffLines(e.scene_diff, 12))
  if (e.verification) lines.push(renderVerification(e.verification))
  if (e.audit) lines.push(...renderEditAudit(e.audit))
  for (const r of e.resolved_pending || []) lines.push(`✓ earlier edit ${r.txn} (${r.intent || ''}) ACCEPTED: this edit cleared its audit findings (${r.findings_were.slice(0, 2).join('; ')})`)
  if (e.state === 'VERIFYING' && !e.kept) lines.push('PENDING: not done until verified — blender_verify {txn, predicates} or a visual verdict on a frame of this revision.')
  if (e.observe_error) lines.push(`no frames: ${e.observe_error.code} — ${e.observe_error.message}`)
  if (e.run?.stdout) lines.push(`stdout${e.run.stdout_truncated ? ' (tail)' : ''}: ${e.run.stdout.slice(-1200)}`)
  if (e.run?.result !== undefined && e.run?.result !== null) lines.push(`result: ${JSON.stringify(e.run.result).slice(0, 800)}`)
  if (logRef) lines.push(`full log: ${logRef}`)
  if (autoRollback) lines.push(`governor rollback of the pending edit: ${autoRollback.ok ? autoRollback.result?.txn?.state : autoRollback.error?.code}`)
  if (governor && governor.status !== 'OK') lines.push(`governor: "${governor.subgoal}" ${governor.status} · ${governor.consecutive_failures}/${governor.budget} failed in a row${governor.same_failure_count > 1 ? ` · same failure ×${governor.same_failure_count}` : ''}${governor.status === 'REFLECT' ? ' · a retry must include reflection {cause, evidence, change}' : ''}`)
  lines.push(`now: ${header(e.header)}`)
  return lines.join('\n')
}

function renderTxn(op, v) {
  if (op === 'list') return (v.txns || []).map((t) => `${t.txn_id} ${t.state} L${t.level ?? '?'} rev ${t.revision_before}→${t.revision_after ?? '?'}${t.step ? ` step ${t.step}` : ''} ${t.intent || ''}`).join('\n') || 'no transactions'
  if (op === 'checkpoint') return `checkpoint saved: ${v.snapshot?.path} (${v.snapshot?.bytes} bytes, ${v.snapshot?.ms} ms)${v.step ? ` · history step ${v.step}` : ''}`
  const t = v.txn || {}
  const lines = [`${t.txn_id}: ${t.state}${v.already ? ` (already ${v.already})` : ''} · L${t.level ?? '?'} · rev ${t.revision_before}→${t.revision_after ?? '?'} · ${t.intent || ''}`]
  if (v.revert) lines.push(`revert: ${v.revert.ok ? 'exact (fingerprints match the checkpoint)' : `not possible: ${v.revert.why || JSON.stringify(v.revert)}`}`)
  if (v.accepted_despite) {
    // either part may be absent: an accept can be for refuted checks, for audit findings, or both
    const refuted = v.accepted_despite.refuted?.length || 0
    const audit = (v.accepted_despite.audit || []).map((f) => f.say).filter(Boolean)
    const why = [refuted ? `${refuted} of your checks had refuted` : null,
                 audit.length ? `kept as intended: ${audit.slice(0, 2).join('; ')}${audit.length > 2 ? ` (+${audit.length - 2} more)` : ''}` : null].filter(Boolean)
    lines.push(`accepted with your reason on record${why.length ? ` (${why.join('; ')})` : ''}: ${v.accepted_despite.reason || ''}`)
    if (audit.length) lines.push('later edits are not held for these findings again unless they get worse')
  }
  if (t.verification) lines.push(renderVerification(t.verification))
  lines.push(`now: ${header(v.header)}`)
  return lines.join('\n')
}

const hhmmss = (t) => (t ? new Date(t * 1000).toTimeString().slice(0, 8) : '--:--:--')

function renderSteps(v) {
  const lines = [`history: ${v.total} step(s), newest first · rev now ${v.scene_revision} · ${v.file || 'unsaved file'}`]
  for (const st of v.steps || []) {
    const what = st.kind === 'edit' ? `${st.state} L${st.level ?? '?'}` : st.kind === 'restore' ? `RESTORE of step ${st.restored_step} ${st.state}` : st.kind
    const delta = [st.created?.length ? `+${st.created.length}` : null, st.deleted?.length ? `-${st.deleted.length}` : null,
                   st.changed_targets?.length ? `~${st.changed_targets.length}` : null].filter(Boolean).join(' ')
    lines.push(`#${st.step} ${hhmmss(st.t)} ${what} rev ${st.rev_before ?? '?'}→${st.rev_after ?? '?'} · ${(st.intent || st.label || '').slice(0, 90)}` +
               `${delta ? ` · ${delta} objects` : ''} (${st.objects} total) · checkpoint ${st.checkpoint ? '✓' : st.pruned ? 'pruned' : '—'}` +
               `${st.this_process ? '' : ' · earlier Blender process'}${st.this_file ? '' : ` · file ${st.file || 'unsaved'}`}`)
    if (st.user_changes_after) lines.push(`    then the user changed the scene: ${st.user_changes_after.revisions} revision(s) ${hhmmss(st.user_changes_after.first_t)}–${hhmmss(st.user_changes_after.last_t)} (${st.user_changes_after.causes.join(', ')})`)
  }
  lines.push('show {step} for details and its frames · diff {from, to} · restore {step, expected_scene_revision, reason} brings a state back exactly.')
  return lines.join('\n')
}

function renderStep(v) {
  const lines = [`step ${v.step} · ${hhmmss(v.t)} · ${v.kind} ${v.state}${v.level ? ` L${v.level}` : ''} · rev ${v.rev_before ?? '?'}→${v.rev_after ?? '?'} · ${v.intent || v.label || ''}`,
                 `checkpoint: ${v.checkpoint ? `${v.checkpoint_bytes} bytes` : v.pruned ? 'pruned' : 'none'} · ${v.objects} objects, ${v.materials} materials · txn ${v.txn || '—'}${v.this_process ? '' : ' · earlier Blender process'}`]
  if (v.created?.length) lines.push(`created: ${v.created.join(', ')}`)
  if (v.deleted?.length) lines.push(`deleted: ${v.deleted.join(', ')}`)
  if (v.changed_targets?.length) lines.push(`changed: ${v.changed_targets.join(', ')}`)
  if (v.mutation?.ops) lines.push(`ops (${v.mutation.ops.length}): ${JSON.stringify(v.mutation.ops.slice(0, 12))}${v.mutation.ops.length > 12 ? ' …' : ''}`.slice(0, 1800))
  else if (v.mutation) lines.push(`code: ${v.mutation.lines ?? '?'} lines${v.mutation.script ? ` (${v.mutation.script})` : ''} sha ${v.mutation.code_sha256 || '—'}`)
  if (v.verification) lines.push(renderVerification(v.verification))
  if (v.kept) lines.push(`kept pending at the time: ${v.kept.why}`)
  if (v.audit) lines.push(...renderEditAudit(v.audit))
  if (v.audit_resolved_by) lines.push(`its audit findings were cleared by ${v.audit_resolved_by}`)
  for (const n of v.notes || []) lines.push(`note: ${n}`)
  const d = v.diff_from_previous
  if (v.scene_diff) lines.push(...diffLines(v.scene_diff, 16))
  else if (d) lines.push(`vs previous step: +${d.counts.added} added${d.added.length ? ` (${d.added.slice(0, 10).join(', ')})` : ''}, -${d.counts.removed} removed${d.removed.length ? ` (${d.removed.slice(0, 10).join(', ')})` : ''}, ~${d.counts.changed} changed${d.changed.length ? ` (${d.changed.slice(0, 10).map((c) => `${c.name}: ${c.what.join('/')}`).join('; ')})` : ''}`)
  if (v.trace_id || v.span_id) lines.push(`trace ${v.trace_id || '—'} · span ${v.span_id || '—'} · operation ${v.operation_id || '—'} · snapshot ${v.snapshot_sha256 ? v.snapshot_sha256.slice(0, 12) : '—'}`)
  if (v.error) lines.push(`error: ${v.error.code} — ${v.error.message}`)
  if (v.frames?.length) lines.push(`frames taken at this step: ${v.frames.map((f) => `${f.id} ${f.view || ''}${f.available ? '' : ' (no longer stored)'}`).join(', ')}${v.frames.some((f) => f.available) ? ' — attached' : ''}`)
  lines.push(`now: ${header(v.header)}`)
  return lines.join('\n')
}

function renderDiff(v) {
  const lines = [`diff step ${v.from} → ${v.to}: +${v.counts.added} added, -${v.counts.removed} removed, ~${v.counts.changed} changed`]
  if (v.scene_diff) {
    lines.push(...diffLines(v.scene_diff, 40))
    for (const st of (v.steps_between || []).slice(0, 24)) lines.push(`  step ${st.step} ${st.kind} ${st.state} · txn ${st.txn || '—'}${st.span_id ? ` · span ${st.span_id}` : ''} · ${st.intent || ''}${st.touched ? ` · touched ${st.touched.length}` : ''}`)
  } else {
    if (v.added.length) lines.push(`added: ${v.added.slice(0, 40).join(', ')}${v.added.length > 40 ? ' …' : ''}`)
    if (v.removed.length) lines.push(`removed: ${v.removed.slice(0, 40).join(', ')}${v.removed.length > 40 ? ' …' : ''}`)
    for (const c of v.changed.slice(0, 40)) lines.push(`  ~ ${c.name}: ${c.what.join(', ')} · ${JSON.stringify(c.before).slice(0, 120)} → ${JSON.stringify(c.after).slice(0, 120)}`)
    if (v.scene_diff_missing) lines.push(`(by name only: ${v.scene_diff_missing})`)
  }
  lines.push(`now: ${header(v.header)}`)
  return lines.join('\n')
}

/** Quality gates as text: per gate its verdict, and every check that does not hold with its measure, the objects by uid, and the op that would repair it. */
export function renderGates(v) {
  const word = (p) => (p === true ? 'PASS' : p === false ? 'FAIL' : 'NOT FULLY MEASURED')
  const lines = [`quality gates: ${word(v.pass)} · scene ${v.scene} · stage ${v.stage} · snapshot ${String(v.scene_snapshot).slice(0, 12)}` +
                 `${v.scene_revision != null ? ` · rev ${v.scene_revision}` : ''} · frame ${v.frame}${v.frames ? ` (frames ${v.frames.join('–')})` : ''}` +
                 `${v.job ? ` · headless on ${v.blend}` : ''}`]
  for (const g of v.gates) {
    const bad = g.checks.filter((c) => c.pass !== true)
    lines.push(`${g.pass === true ? '✓' : g.pass === false ? '✗' : '⚠'} ${g.gate}: ${g.pass === true ? `${g.checks.length} check(s) hold` : `${bad.length} of ${g.checks.length} check(s) do not hold`}` +
               `${(g.notes || []).length ? ` · ${g.notes.join('; ')}` : ''}`)
    for (const c of bad.slice(0, 16)) {
      const m = c.measure || {}
      lines.push(`   ${c.pass === false ? '✗' : '?'} ${c.key} [${m.metric} ${JSON.stringify(m.value)} ${m.comparator} ${JSON.stringify(m.threshold)}]` +
                 `${c.objects?.length ? ` · objects ${c.objects.join(', ')}` : ''} · ${c.say || ''}`)
      if (c.repair) lines.push(`     repair: ${JSON.stringify(c.repair)}`)
    }
    if (bad.length > 16) lines.push(`   … ${bad.length - 16} more (structured result: failing)`)
  }
  lines.push(v.pass === true ? 'Every gate holds for this snapshot of the scene: a later change needs the gates again.'
    : 'Repair what the failing checks name, and only that (a repair op is a suggestion: ops in blender_edit), then run the same gates again; ' +
      'blender_history diff shows what a repair touched.')
  return lines.join('\n')
}

const n3 = (x) => +Number(x).toFixed(3)
const v3 = (a) => (Array.isArray(a) ? JSON.stringify(a.map(n3)) : JSON.stringify(a))

/** What the typed scene ops did, one line each with the numbers they computed (the ops of before are told by `changed:` and their checks). */
export function opLines(results = []) {
  const lines = []
  for (const r of results || []) {
    if (!r || typeof r !== 'object') continue
    if (r.camera) lines.push(`  camera ${r.camera} (uid ${r.uid})${r.created ? ' created' : ''}: at ${v3(r.location)} looking ${v3(r.forward)}${r.looks_at ? ` at ${v3(r.looks_at)}` : ''}` +
                             `${r.framed ? ` · frames ${r.framed.join(', ')} from ${n3(r.distance)} m` : ''} · lens ${n3(r.lens_mm)} mm${r.fov_deg ? ` (fov ${r.fov_deg.map(n3).join('×')}°)` : ''}` +
                             ` · clip ${v3(r.clip)}${r.active ? ' · the scene camera' : ''}${r.keyed_at != null ? ` · keyed at frame ${r.keyed_at}` : ''}`)
    else if (r.keyframed) lines.push(`  keyframes on ${r.keyframed} ${r.path}: frame(s) ${(r.frames || []).join(', ') || '—'}${r.removed ? ` · removed ${r.removed.join(', ')}` : ''} · ${r.channels} channel(s)${r.range ? ` over f${r.range.join('–')}` : ''}`)
    else if (r.follows) lines.push(`  ${r.follows} follows ${r.path}${r.path_created ? ' (made)' : ''} (uid ${r.path_uid}) over frames ${r.frames.join('–')}${r.length_m != null ? ` · ${n3(r.length_m)} m at ${n3(r.speed_m_per_frame)} m/frame` : ''}${r.looks_at ? ` · looks at ${r.looks_at}` : ''}`)
    else if (r.constraint) lines.push(`  constraint ${r.constraint} [${r.type}] on ${r.on}${r.target ? ` → ${r.target}` : ''}${r.enabled === false ? ' (off)' : ''}${r.valid === false ? ' · INVALID' : ''}`)
    else if (r.constraint_removed) lines.push(`  constraint(s) removed from ${r.on}: ${r.constraint_removed.join(', ')}`)
    else if (r.collection) lines.push(`  collection ${r.collection}: ${r.action} ${(r.objects || []).map((o) => o.name).join(', ') || '—'} · holds ${r.holds}`)
    else if (r.collection_removed) lines.push(`  collection ${r.collection_removed} removed`)
    else if (r.joined) lines.push(`  joined into ${r.joined} (uid ${r.uid}): ${r.absorbed.join(', ')}${r.verts != null ? ` · ${r.verts} verts` : ''}`)
    else if (r.separated) lines.push(`  separated ${r.separated} by ${r.by}: ${r.parts.length ? r.parts.map((p) => `${p.name} (uid ${p.uid})`).join(', ') : 'one piece, nothing to separate'}`)
    else if (r.duplicated) lines.push(`  duplicated ${r.duplicated}: ${r.copies.map((p) => `${p.name} (uid ${p.uid})`).join(', ')}${r.linked ? ' · linked data' : ''}`)
    else if (r.character) lines.push(`  character ${r.character} (uid ${r.uid}): ${n3(r.height)} m tall on ${v3(r.location)}, front ${v3(r.forward)} (its ${r.forward_axis}) · ${r.bones.length} bones, ${r.parts.length} parts named ${r.character}.<bone>`)
    else if (r.faced) lines.push(`  ${r.faced} turned ${n3(r.turned_deg)}° to face ${r.toward ?? v3(r.point ?? r.direction)}${r.keyed_at != null ? ` · keyed at frame ${r.keyed_at}` : ''}`)
  }
  return lines
}

function renderAnimation(v) {
  const lines = [`animation · rev ${v.scene_revision} · frames ${v.frames.start}–${v.frames.end} @ ${v.frames.fps} fps (now ${v.frames.current}) · ${v.total} animated or constrained object(s), showing ${v.shown}`]
  for (const o of v.objects || []) {
    lines.push(`${o.name} (uid ${o.uid}, ${o.type})${o.constraints.length ? ` · constraints ${o.constraints.map((c) => `${c.name}[${c.type}]${c.target ? `→${c.target}` : ''}${c.enabled ? '' : ' off'}${c.valid === false ? ' INVALID' : ''}`).join(', ')}` : ''}`)
    for (const c of o.animation?.channels || []) {
      const keys = (c.keyframes || []).slice(0, 12).map((k) => (k[0] === '…' ? `… ${k[1]} more …` : `f${n3(k[0])}=${n3(k[1])}${k[2] && k[2] !== 'BEZIER' ? k[2][0] : ''}`))
      lines.push(`  ${c.owner === 'object' ? '' : `${c.owner}.`}${c.path}[${c.index}]: ${c.keys} key(s)${c.frame_range ? ` f${c.frame_range.join('–')}` : ''} · ${keys.join(' ')}${c.keys > 12 ? ' …' : ''}`)
    }
    for (const d of o.animation?.drivers || []) lines.push(`  driver ${d.path}[${d.index}] = ${d.expression}`)
  }
  if (!(v.objects || []).length) lines.push('nothing is keyframed, driven or constrained')
  lines.push('keys are f<frame>=<value> (L linear, C constant; otherwise Bezier). Set keys with ops: keyframe / path_follow.')
  return lines.join('\n')
}

function renderCamera(v) {
  const c = v.camera
  if (!c) return v.note || 'no camera'
  const lines = [`camera ${c.name} (uid ${c.uid})${c.active ? ' · the scene camera' : ' · NOT the scene camera'} · rev ${v.scene_revision} · frame ${v.frame}`,
                 `${c.type} · lens ${n3(c.lens_mm)} mm${c.fov_deg ? ` · fov ${c.fov_deg.map(n3).join('×')}°` : ` · ortho scale ${n3(c.ortho_scale)}`} · sensor ${c.sensor_mm.map(n3).join('×')} mm (${c.sensor_fit}) · clip ${v3(c.clip)} · picture ${c.resolution.join('×')}`,
                 `at ${v3(c.location)} looking ${v3(c.forward)} (rotation° ${v3(c.rotation_deg)})` +
                 `${c.constraints.length ? ` · driven by ${c.constraints.map((x) => `${x.type}${x.target ? `→${x.target}` : ''}${x.enabled ? '' : ' off'}`).join(', ')}` : ''}` +
                 `${c.animation ? ` · ${c.animation.keyframes} keyframe(s)` : ''}`]
  for (const f of v.framed || []) {
    const cut = f.outside ? ` — cut: ${Object.entries(f.outside).map(([k, n]) => `${k} ${n}`).join(', ')}` : ''
    lines.push(`  ${f.name} (uid ${String(f.uid).slice(0, 12)}): ${Math.round(f.in_frame * 100)}% in frame${cut}${f.depth ? ` · ${n3(f.depth[0])}–${n3(f.depth[1])} m away` : ''}`)
  }
  lines.push('Aim and frame with ops: camera {look_at | frame_objects, lens | fov_deg, clip}; check with verify in_frame / aims_at.')
  return lines.join('\n')
}

/** A scene diff as an edit's result carries it: whole while it is small; for an edit that reached many objects, what it reached and the counts
 *  (the step keeps the whole diff: blender_history show {step}). */
export function boundedDiff(d, limit = 60) {
  if (!d || (d.touched?.length ?? 0) <= limit) return d
  const { objects, values, names, ...rest } = d
  return { ...rest, truncated: { objects: Object.keys(objects || {}).length, values: Object.keys(values || {}).length,
                                 note: 'more than 60 objects: per-object changes are in the step (blender_history show {step})' } }
}

/** An opencode.scene-diff/2 as text: one line per object the change reached, uid first, with how much it moved. */
export function diffLines(d, limit = 24) {
  if (!d) return []
  const name = (uid) => `${d.names?.[uid] ?? '?'} (${String(uid).slice(0, 12)})`
  const link = d.link || {}
  const lines = [`scene diff${link.from_step != null ? ` from step ${link.from_step}` : ''}: +${d.added.length} added, -${d.removed.length} removed, ` +
                 `~${Object.keys(d.objects || {}).length} changed · touched ${d.touched?.length ?? 0} uid(s)` +
                 `${link.txn ? ` · txn ${link.txn}` : ''}${link.span_id ? ` · span ${link.span_id}` : ''}${link.trace_id ? ` · trace ${link.trace_id.slice(0, 12)}` : ''}`]
  if (d.added.length) lines.push(`  added: ${d.added.slice(0, limit).map(name).join(', ')}${d.added.length > limit ? ' …' : ''}`)
  if (d.removed.length) lines.push(`  removed: ${d.removed.slice(0, limit).map(name).join(', ')}${d.removed.length > limit ? ' …' : ''}`)
  for (const r of (d.renamed || []).slice(0, limit)) lines.push(`  renamed: ${r.from} → ${r.to} (${String(r.uid).slice(0, 12)})`)
  for (const [uid, o] of Object.entries(d.objects || {}).slice(0, limit)) {
    const v = d.values?.[uid] || {}
    const parts = []
    if (v.translation) parts.push(`moved ${n3(v.translation.distance)} m to ${JSON.stringify(v.translation.to.map(n3))}`)
    if (v.rotation) parts.push(`turned ${n3(v.rotation.angle_deg)}°`)
    if (v.scale) parts.push(`scale ${JSON.stringify(v.scale.from.map(n3))} → ${JSON.stringify(v.scale.to.map(n3))}`)
    if (v.parent) parts.push(`parent ${v.parent.from ? name(v.parent.from) : '—'} → ${v.parent.to ? name(v.parent.to) : '—'}`)
    for (const key of ['modifiers', 'constraints']) {
      const m = v[key]
      if (m) parts.push(`${key} ${[...m.added.map((x) => `+${x}`), ...m.removed.map((x) => `-${x}`), ...m.changed.map((x) => `~${x}`), ...(m.reordered ? ['reordered'] : [])].join(' ')}`)
    }
    if (v.keyframes) parts.push(`keyframes ${v.keyframes.from ? `${v.keyframes.from.count} (f${v.keyframes.from.frame_range?.join('–')})` : 'none'} → ${v.keyframes.to ? `${v.keyframes.to.count} (f${v.keyframes.to.frame_range?.join('–')})` : 'none'}`)
    if (v.hidden) parts.push('visibility')
    const rest = (o.changes || []).filter((c) => !['transform', 'animation', 'modifiers', 'constraints', 'keyframes', 'reparented', 'renamed'].includes(c) || !parts.length)
    lines.push(`  ~ ${name(uid)}: ${[...parts, ...(rest.length ? [rest.join('/')] : [])].join(' · ')}`)
  }
  if (Object.keys(d.objects || {}).length > limit) lines.push(`  … ${Object.keys(d.objects).length - limit} more (structured result: scene_diff.objects / values)`)
  const c = d.camera_values
  if (c) lines.push(`  camera${c.from_uid !== c.to_uid ? ` switched ${c.from_uid ? name(c.from_uid) : '—'} → ${c.to_uid ? name(c.to_uid) : '—'}` : ''}: ` +
                    [...Object.entries(c.changed || {}).map(([k, x]) => `${k} ${JSON.stringify(x.from)} → ${JSON.stringify(x.to)}`),
                     ...(c.pose ? [`moved ${n3(c.pose.translation.distance)} m, turned ${n3(c.pose.rotation.angle_deg)}°`] : [])].join(' · '))
  const r = d.render?.changed
  if (r && Object.keys(r).length) lines.push(`  render settings: ${Object.entries(r).slice(0, 12).map(([k, x]) => `${k} ${JSON.stringify(x.from)} → ${JSON.stringify(x.to)}`).join(' · ')}`)
  if (d.frame) lines.push(`  frame ${d.frame.from} → ${d.frame.to}`)
  if (d.lights || d.world) lines.push(`  ${[d.lights ? 'lights changed' : null, d.world ? 'world changed' : null].filter(Boolean).join(' · ')}`)
  if (d.external) lines.push(`  external files: ${JSON.stringify(d.external).slice(0, 300)}`)
  return lines
}

function renderRestore(v) {
  const lines = [`Blender restore of step ${v.restored_step}: ${v.state} · txn ${v.txn} · rev ${v.revision_before ?? '?'}→${v.revision_after ?? v.header?.scene_revision}`]
  if (v.error) {
    lines.push(`${v.error.code}: ${v.error.message}`)
    if (v.error.next_action) lines.push(`next: ${v.error.next_action}`)
    if (v.next_action) lines.push(`next: ${v.next_action}`)
  }
  if (v.pre_step) lines.push(`the state before this restore is step ${v.pre_step} (restore it to undo this restore); this restore is step ${v.step}${v.undo_step ? ' · one undo step for the user' : ''}`)
  if (v.replaced) lines.push(`replaced: ${Object.entries(v.replaced.removed || {}).map(([k, n]) => `${n} ${k}`).join(', ') || 'nothing'} → appended ${Object.entries(v.replaced.appended || {}).map(([k, n]) => `${n} ${k}`).join(', ')} · scene ${v.replaced.scene}`)
  if (v.verification) {
    const r = v.verification.results?.[0] || {}
    lines.push(`verification ${v.verification.verdict}: inventory ${r.verdict === 'SUPPORTED' ? 'identical to the step (' + r.objects + ' objects)' : `differs — ${JSON.stringify(r.diff?.counts || r)}`.slice(0, 400)}`)
    if (r.diff && r.verdict !== 'SUPPORTED') lines.push(`  ${['added', 'removed', 'changed'].map((k) => `${k}: ${(r.diff[k] || []).slice(0, 8).map((x) => x.name || x).join(', ') || '—'}`).join(' · ')}`)
  }
  lines.push('earlier edits can no longer be reverted one by one (their checkpoints describe a replaced state); history is the way back. Re-inspect before writing: every object is new.')
  lines.push(`now: ${header(v.header)}`)
  return lines.join('\n')
}

function renderInspect(what, v) {
  if (what === 'capsule') {
    const lines = [`Blender ${v.blender} · rev ${v.scene_revision}/ctx ${v.context_revision} · ${v.blend_file || 'unsaved file'}${v.dirty ? ' (unsaved changes)' : ''} · scene ${v.scene} · ${v.mode}`,
                   `active ${v.active_object ?? '—'} · selected [${(v.selected || []).join(', ')}]${v.selected_count > (v.selected || []).length ? ` +${v.selected_count - v.selected.length}` : ''} · collection ${v.active_collection} · camera ${v.camera ?? '—'} · frame ${v.frame}`,
                   `render ${v.render?.engine} ${v.render?.resolution?.slice(0, 2).join('×')}${v.render?.busy ? ' (rendering)' : ''} · activity ${v.activity?.state}${v.activity?.paused ? ' · AI WRITES PAUSED' : ''}`]
    if (v.selected_sub_elements) lines.push(`edit-mode selection: ${JSON.stringify(v.selected_sub_elements)}`)
    if (v.identity) lines.push(`identity: ${v.identity.assigned} object(s) got their uid now, in memory (nothing was saved; a save of the file keeps them)`)
    if (v.objects) lines.push(`objects (${v.object_count}): ${v.objects.map((o) => `${o.name}[${o.type.toLowerCase()}]${typeof o.uid === 'string' ? ` uid ${o.uid.slice(0, 12)}` : ''} ${JSON.stringify(o.at)}`).join(' · ')}`)
    else if (v.object_types) lines.push(`objects (${v.object_count}) by type: ${JSON.stringify(v.object_types)} — use what:"objects" with query/type`)
    for (const t of v.targets || []) {
      if (t.missing) { lines.push(`target ${t.name}: MISSING (closest: ${(t.closest || []).join(', ') || 'none'})`); continue }
      lines.push(`target ${t.name} (uid ${t.uid}, ${t.type}): loc ${JSON.stringify(t.location)} rot° ${JSON.stringify(t.rotation_deg)} scale ${JSON.stringify(t.scale)} · ` +
                 `bbox ${JSON.stringify(t.bbox_min)}–${JSON.stringify(t.bbox_max)} · dims ${JSON.stringify(t.dimensions)}${t.mesh ? ` · ${t.mesh.verts}v/${t.mesh.edges}e/${t.mesh.faces}f` : ''} · ` +
                 `materials ${JSON.stringify(t.materials)} · modifiers ${JSON.stringify((t.modifiers || []).map((m) => m.type))} · parent ${t.parent ?? '—'} · digest ${t.digest}`)
    }
    lines.push('Writes: pass expected_scene_revision ' + v.scene_revision + (v.targets?.length ? ' and expected_target_digests from above.' : '.'))
    return lines.join('\n')
  }
  if (what === 'graph') return renderGraph(v)
  if (what === 'animation') return renderAnimation(v)
  if (what === 'camera') return renderCamera(v)
  if (what === 'python') {
    return [`read-only python · rev ${v.scene_revision}${v.mutated ? ' · WARNING: it changed the scene (revision bumped)' : ''}`,
            v.stdout ? `stdout${v.stdout_truncated ? ' (tail)' : ''}:\n${v.stdout}` : 'no output', v.result !== null && v.result !== undefined ? `result: ${JSON.stringify(v.result).slice(0, 1500)}` : null,
            v.log && v.stdout_truncated ? `full output: ${v.log}` : null].filter(Boolean).join('\n')
  }
  return JSON.stringify(v, null, 0).slice(0, 6000)
}

/** The scene graph as text: one line per object with its uid and what the row holds; the full rows (world matrix, digests,
 *  channel lists) are in the structured result. */
export function renderGraph(v) {
  const name = new Map((v.objects || []).map((o) => [o.uid, o.name]))
  const short = (uid) => name.get(uid) || String(uid).slice(0, 12)
  const lines = [`scene graph · rev ${v.scene_revision ?? '?'} · scene ${v.scene} · ${v.object_count} object(s) ${JSON.stringify(v.by_type || {})}` +
                 ` · showing ${v.shown ?? v.objects?.length ?? 0} of ${v.total ?? v.object_count} from ${v.offset ?? 0}` +
                 ` · camera ${v.camera_uid ? short(v.camera_uid) : '—'} · frames ${v.frames?.start}–${v.frames?.end} @ ${v.frames?.fps} fps (now ${v.frames?.current})`]
  for (const o of v.objects || []) {
    const a = o.animation
    const parts = [`${o.uid} ${o.name} [${o.semantic_type}]`, `at ${JSON.stringify(o.location?.map((x) => +x.toFixed(3)))} dims ${JSON.stringify(o.dimensions?.map((x) => +x.toFixed(3)))}`]
    if (o.parent_uid) parts.push(`parent ${o.parent}${o.parent_bone ? ` (bone ${o.parent_bone})` : ''}`)
    if (o.children?.length) parts.push(`children ${o.children.length}`)
    if (o.modifiers?.length) parts.push(`modifiers ${o.modifiers.map((m) => m.type).join(',')}`)
    if (o.constraints?.length) parts.push(`constraints ${o.constraints.map((c) => `${c.type}${c.target ? `→${c.target}` : ''}${c.enabled ? '' : ' (off)'}${c.valid === false ? ' (INVALID)' : ''}`).join(', ')}`)
    if (a) parts.push(`animation ${a.keyframes} key(s)${a.frame_range ? ` f${a.frame_range[0]}–${a.frame_range[1]}` : ''} on ${[...new Set(a.channels.map((c) => c.path))].slice(0, 4).join(',') || (a.drivers?.length ? 'drivers' : 'nla')}`)
    if (o.depends_on?.length) parts.push(`depends on ${o.depends_on.map(short).slice(0, 6).join(', ')}`)
    if (o.uid_source === 'name') parts.push('uid from its name (linked object)')
    if (o.created_by) parts.push(`made by step ${o.created_by.step}`)
    if (o.modified_by?.length) parts.push(`changed by step ${o.modified_by.map((m) => m.step).slice(-4).join(', ')}`)
    lines.push(parts.join(' · '))
  }
  if ((v.shown ?? 0) < (v.total ?? 0)) lines.push(`more: blender_inspect {what:"graph", offset:${(v.offset ?? 0) + (v.shown ?? 0)}} · one object in full: {what:"graph", targets:["<uid or name>"]}`)
  lines.push('Use the uid in ops and predicates: {uid:"…"} finds the object whatever it is called now.')
  return lines.join('\n')
}

function renderLookup(v) {
  if (v.property) return `${v.type}.${v.property.identifier}: ${JSON.stringify(v.property)}`
  if (v.found === false) return `${v.query}: not in Blender ${v.blender}. ${v.note || ''} closest: ${JSON.stringify(v.closest || v.hits || [])}`
  if (v.node) return `${v.node} (${v.label}) inputs: ${v.inputs.map((s) => `${s.name}:${s.type}`).join(', ')} · outputs: ${v.outputs.map((s) => s.name).join(', ')} · properties: ${v.properties.map((p) => p.identifier).join(', ')}`
  if (v.operator) return v.exists ? `bpy.ops.${v.operator}: ${v.description} · poll now: ${v.poll_now} · poll in 3D View: ${v.poll_in_3d_view} · context ${JSON.stringify(v.context)} · props: ${v.properties.map((p) => p.identifier).join(', ')}` : `bpy.ops.${v.operator} does not exist; closest: ${(v.closest || []).join(', ')}`
  if (v.items) return `${v.property}: ${v.items.join(', ')} (current ${v.current})`
  if (v.hits) return `search '${v.query}': ${v.hits.map((h) => `${h.kind}:${h.name}`).join(', ')}`
  if (v.properties) return `${v.type}${v.base ? ` (base ${v.base})` : ''}: ${v.properties.map((p) => `${p.identifier}:${p.type}${p.items ? `[${p.items.slice(0, 8).join('|')}]` : ''}`).join(', ')}${v.properties_total > v.properties.length ? ` … (+${v.properties_total - v.properties.length})` : ''}`
  return JSON.stringify(v).slice(0, 4000)
}

// ------------------------------------------------------------------ audit rendering

const MARK = { error: '✗', warn: '⚠' }

/**
 * The scene's structure after an edit, in the acceptance protocol, so the execution kernel and Trace judge it as they judge any measurement: parts that
 * touched before and do not now fail it (a later edit that breaks this after an earlier pass is a regression the kernel holds open), an audit that ran
 * out of budget covers less than asked (unverifiable, never a pass). Blender measures; whether that blocks is the kernel's call.
 */
function structureSignal(file, e, open = []) {
  const a = e.audit || {}
  const detached = open
  const complete = !a.truncated && !a.error && a.structure?.complete !== false
  return {
    key: `blender_structure:${path.basename(file || 'unsaved')}#contacts`, modality: 'model', state: `scene rev ${e.revision_after ?? e.header?.scene_revision ?? '?'}`,
    pass: detached.length ? false : complete ? true : null,
    summary: detached.length ? `${detached.length} pair(s) that touched before this edit are apart: ${detached.slice(0, 3).map((f) => f.objects.join(' ↔ ')).join(', ')}`
      : complete ? 'every pair that touched before this edit still touches' : 'the structure audit did not finish: not measured',
    measure: { metric: 'detached_pairs', value: detached.length, threshold: 0, comparator: '<=' },
    coverage: { complete, checked: a.checked?.length ?? null },
    findings: detached.slice(0, 8).map((f) => ({ where: f.objects.join(' ↔ '), what: f.say || `${f.objects.join(' and ')} are apart (they touched before)`, severity: 'error', measure: { metric: 'gap_m', value: f.gap } })),
  }
}

function auditBrief(a) {
  if (!a) return null
  return { errors: a.errors ?? 0, warnings: a.warnings ?? 0, caused: a.caused ?? null, preexisting: a.preexisting ?? null,
           fixed: a.fixed?.length ? a.fixed.map((f) => f.say).slice(0, 8) : null, truncated: a.truncated || null, ms: a.ms ?? null,
           checked: a.checked?.length ?? null, error: a.error || null,
           findings: (a.findings || []).slice(0, 16).map((f) => ({ kind: f.kind, severity: f.severity, objects: f.objects, status: f.status || null, say: f.say, key: f.key })) }
}

function openErrors(findings = [], accepted = {}) {
  return findings.filter((f) => f.severity === 'error' && !accepted[f.key])
}

function auditVerdict(a, open) {
  if (open.length) return 'FAIL'
  if (a.truncated || a.unchecked?.length || a.missing?.length || a.error) return 'INCOMPLETE'
  return 'PASS'
}

// pre-existing, pre-existing (involves no object this edit changed), accepted earlier: not caused by the edit at hand
const notCaused = (f) => /^(pre-existing|accepted earlier)/.test(f.status || '')

function findingLine(f, accepted = {}) {
  const acc = accepted[f.key]
  const settled = acc || f.status === 'accepted earlier'  // accepted with a reason: a note, not an error mark
  const tag = !f.status ? '' : notCaused(f) ? `${f.status} ` : `${f.status.toUpperCase()} `
  return `  ${settled ? '·' : MARK[f.severity] || '·'} ${tag}${f.say}${acc ? ` — accepted earlier: ${acc.reason}` : ''}`
}

function renderEditAudit(a) {
  if (a.skipped) return []
  if (a.error) return [`audit failed: ${a.error} (blender_audit {scope:"changed"} retries)`]
  const f = a.findings || []
  const acceptedN = f.filter((x) => x.severity === 'error' && x.status === 'accepted earlier').length
  const head = [`audit (measured: what this edit changed vs the scene, ${a.ms ?? '?'} ms):`,
                a.caused ? `✗ ${a.caused} error(s) caused by this edit` : '✓ no error caused by this edit',
                a.preexisting ? `${a.preexisting} pre-existing error(s)${acceptedN ? ` (${acceptedN} accepted earlier)` : ''}` : null,
                a.warnings ? `⚠ ${a.warnings} warning(s)` : null,
                a.fixed?.length ? `✓ fixed ${a.fixed.length}` : null].filter(Boolean)
  const lines = [head.join(' · ')]
  const caused = f.filter((x) => x.severity === 'error' && !notCaused(x))
  const pre = f.filter((x) => x.severity === 'error' && notCaused(x))
  const warns = f.filter((x) => x.severity === 'warn')
  for (const x of caused.slice(0, 6)) lines.push(findingLine(x))
  for (const x of pre.slice(0, 3)) lines.push(findingLine(x))
  if (pre.length > 3) lines.push(`  … ${pre.length - 3} more pre-existing (blender_audit {scope:"changed"})`)
  for (const x of warns.slice(0, 3)) lines.push(findingLine(x))
  if (warns.length > 3) lines.push(`  … ${warns.length - 3} more warning(s)`)
  for (const x of (a.fixed || []).slice(0, 4)) lines.push(`  ✓ fixed: ${x.say || x}`)
  if (a.truncated) lines.push('  (time budget ran out: not every changed object was checked — blender_audit {scope:"all"})')
  return lines
}

function renderGeometryAudit(a, accepted = {}, title = 'audit') {
  const open = openErrors(a.findings, accepted)
  const acceptedN = (a.findings || []).filter((f) => f.severity === 'error' && accepted[f.key]).length
  const lines = [`${title}: ${auditVerdict(a, open)} · ${open.length} open error(s)${acceptedN ? ` · ${acceptedN} accepted with a reason` : ''} · ` +
                 `${a.warnings ?? 0} warning(s) · checked ${a.checked?.length ?? 0} of ${a.objects ?? '?'} object(s)` +
                 `${a.joints ? ` · ${a.joints} joints and ${a.merges || 0} same-material overlaps not counted` : ''} · ${a.ms ?? '?'} ms`]
  if (a.ground) lines.push(`  ground: ${a.ground.name} (top z=${a.ground.z})`)
  const errs = (a.findings || []).filter((f) => f.severity === 'error')
  for (const f of errs.slice(0, 14)) lines.push(findingLine(f, accepted))
  if (errs.length > 14) lines.push(`  … ${errs.length - 14} more error(s)`)
  const warns = (a.findings || []).filter((f) => f.severity === 'warn')
  for (const f of warns.slice(0, 5)) lines.push(findingLine(f, accepted))
  if (warns.length > 5) lines.push(`  … ${warns.length - 5} more warning(s) (${[...new Set(warns.slice(5).map((f) => f.kind))].join(', ')})`)
  if (a.missing?.length) lines.push(`  not found / not visible: ${a.missing.slice(0, 10).join(', ')}`)
  if (open.length) lines.push('  every open error: fix it with an edit, or blender_txn accept {txn, reason} for the edit that made it (a reason says why it is intended)')
  return lines
}

function renderAuditText(r, accepted = {}, attach) {
  const lines = []
  const open = openErrors(r.findings, accepted)
  const spots = r.dark?.clusters || []
  lines.push(`render audit (measured on the rendered copy): ${open.length ? `✗ ${open.length} open error(s)` : '✓ no open error'} · ⚠ ${r.warnings ?? 0} warning(s) · ` +
             `${spots.length} near-black area(s) (${r.dark?.pixels ?? 0} px)${r.dark?.note ? ` · ${r.dark.note}` : ''} · ${r.ms ?? '?'} ms`)
  const crops = []
  for (const im of r.crops || []) {
    const a = attach ? attach(im) : null
    crops.push({ im, a })
  }
  const cropOf = (key) => crops.find((c) => c.im.finding === key)
  for (const f of (r.findings || []).filter((x) => x.severity === 'error').slice(0, 12)) {
    const c = cropOf(f.key)
    lines.push(`${findingLine(f, accepted)}${c?.a ? ` [${c.a.id}]` : ''}`)
  }
  const nErr = (r.findings || []).filter((x) => x.severity === 'error').length
  if (nErr > 12) lines.push(`  … ${nErr - 12} more error(s): blender_audit {scope:"all"} lists the whole scene`)
  for (const f of (r.findings || []).filter((x) => x.severity === 'warn').slice(0, 4)) lines.push(findingLine(f, accepted))
  const shadows = spots.filter((c) => c.cause === 'cavity' || c.cause === 'dark material')
  if (shadows.length) lines.push(`  dark but explained (not defects): ${shadows.slice(0, 4).map((c) => `${c.object} ${c.cause === 'cavity' ? `in the shadow of ${c.other}` : '(dark material)'} ${c.pixels} px`).join('; ')}`)
  if (crops.length) lines.push(`  crops (native resolution): ${crops.map(({ im, a }) => `${a ? a.id : '?'} ${im.name}${im.view?.label ? ` (${im.view.label})` : ''}`).join(' · ')}`)
  const d = r.diff
  if (d && !d.error) lines.push(`  vs the previous render: ${(d.changed_share * 100).toFixed(1)}% of pixels changed${d.regions?.length ? `, largest at x ${d.regions[0].x.join('–')} y ${d.regions[0].y.join('–')}` : ''}`)
  for (const n of r.notes || []) lines.push(`  note: ${n}`)
  return lines
}

export { TOOLS }
