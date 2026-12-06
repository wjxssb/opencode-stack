// OpenCode Blender plugin: the eleven model_* tools as native tools over the direct bridge, the rolling Blender
// state as a runtime-context entry, and progressive disclosure (a session that neither asked about Blender nor touched
// it only sees model_inspect, so the other schemas cost nothing there).
//
// options: { port, host, tokenFile, ledgerRoot, budget, waitMs, mode: "default" | "read" | "shadow",
//            disclosure: "progressive" | "all", sceneStateRoot | sceneLoopConfig (the scene loop's files to guard) }
//   mode "shadow": no model tools; only observes (ledger) — rollout stage 1. "read": inspect/see/lookup/verify only.
//   observerAgents: agent names that see and verify everything but never change the scene (delegated reviewers,
//            research, debuggers): model_edit, model_txn revert/accept/checkpoint and model_control
//            pause/lease_release are refused for them with the read-only route to use instead.
import { createHash } from 'node:crypto'
import { createModelingRuntime } from '../lib/kernel.mjs'
import { normalizeArgs } from '../lib/normalize.mjs'
import { sceneGuardRefusal, stateRootOf } from '../lib/scene_guard.mjs'

const READ_TOOLS = new Set(['model_inspect', 'model_see', 'model_lookup', 'model_verify', 'model_control', 'model_job', 'model_history', 'model_audit', 'model_target'])
const ENTRY_TOOL = 'model_inspect'
// What an observer agent may not do: each entry names the read-only route the refusal points to.
const OBSERVER_REFUSED = {
  model_edit: () => 'model_edit changes the scene',
  model_target: (input) => (['set', 'remove'].includes(input?.op) ? `model_target ${input.op} changes the scene's visual goals` : null),
  model_verify: input => input?.visual_verdict || input?.txn ? 'model_verify with a transaction or visual verdict can settle a writer transaction' : null,
  model_job: input => input?.op === 'cancel' || input?.op === 'start' && input?.kind === 'script' ? 'model_job changes job state or executes a script'
    : input?.op === 'start' && input?.kind === 'export' && input?.out ? 'model_job export into a directory you name writes outside the plugin\'s own package store'
    : input?.op === 'start' && input?.kind === 'snapshot' && input?.out ? 'model_job snapshot into a file you name writes outside the plugin\'s own job store'
    : input?.op === 'start' && input?.kind === 'identify' && input?.save ? 'model_job identify with save writes a .blend' : null,
  model_txn: (input) => (['status', 'list'].includes(input?.op) ? null : `model_txn ${input?.op ?? '(no op)'} changes which edits are kept`),
  model_control: (input) => (['pause', 'lease_release'].includes(input?.op) ? `model_control ${input.op} changes who may write` : null),
  model_history: (input) => (['restore', 'checkpoint'].includes(input?.op) ? `model_history ${input.op} changes the scene` : null),
}

export function observerRefusal(agents, event) {
  if (!agents.has(event?.agent)) return null
  const why = OBSERVER_REFUSED[event?.tool]?.(event?.input)
  return why ? `${why}; agent "${event.agent}" observes and verifies without changing the scene (the main agent is the single writer). ` +
    'Use model_inspect / model_see / model_verify / model_txn {op:"status"|"list"} / model_job, and report the change you would make as a finding.' : null
}
const ENTRY_DESCRIPTION = 'Live modeling application: read the configured backend, capabilities, revision, objects and selection. ' +
  'Call this first for modeling: it switches on the remaining model tools (see / edit / verify / txn / job / ' +
  'audit / history / control / lookup) from your next step.'
// A recent user message about Blender discloses the whole set from the first step: hiding tools the task obviously
// needs made the model spend its first step searching for them (bench new-crate-r1: 3k reasoning tokens, 85 s).
// Tool names count too: a delegated task that says "verify with model_see" is about Blender, and `\bblender\b`
// never matched it (`_` is a word character), so the subagent saw only model_inspect (2026-10-20 parity audit).
const BLENDER_INTENT = /blender|solidworks|freecad|cadquery|model_|建模|\.blend\b|\bbpy\b/i
const INTENT_LOOKBACK = 3

// What the host writes into a user turn is not the person asking. Its environment note names Blender and model_history
// in every session, so every session counted as a Blender one and all the tools were always sent (2026-11-10).
const HOST_TEXT = /<system-reminder>[\s\S]*?<\/system-reminder>/g

export function asksAboutBlender(messages) {
  let seen = 0
  for (let i = (messages?.length ?? 0) - 1; i >= 0 && seen < INTENT_LOOKBACK; i--) {
    const m = messages[i]
    if (m?.role !== 'user') continue
    const texts = (m.content || []).filter((part) => part?.type === 'text').map((part) => (part.text || '').replace(HOST_TEXT, ''))
    if (!texts.some((text) => text.trim())) continue      // a turn that is only host text is not one of the person's
    seen++
    if (texts.some((text) => BLENDER_INTENT.test(text))) return true
  }
  return false
}

// The host validates `output` as JSON: an `undefined` property (a job's result before it finished, 2026-10-22:
// "Tool returned a non-JSON value") must never reach it, so the structured part is JSON-normalized here.
export function jsonSafe(v) {
  try {
    return JSON.parse(JSON.stringify(v ?? {}, (k, x) => (typeof x === 'bigint' ? Number(x) : Number.isNaN(x) ? null : x)))
  } catch {
    return {}
  }
}

function toToolResult(res) {
  const content = [{ type: 'text', text: res.text }]
  // role "reference": a goal picture the host's image budget keeps longest (an older host ignores the field)
  for (const im of res.images || []) content.push({ type: 'file', uri: `data:${im.mime};base64,${im.data.toString('base64')}`, mime: im.mime, name: im.name,
                                                    ...(im.role ? { role: im.role } : {}) })
  return { output: jsonSafe(res.structured), content, metadata: { opencode_blender: true, ok: res.ok, error_code: res.structured?.error?.code ?? null } }
}

function coerce(name) {
  // The host's repair seam: the same normalization the runtime applies for every door (lib/normalize.mjs), surfaced
  // here so the host can tell the model what was repaired.
  return (raw) => {
    if (!raw || typeof raw !== 'object') return null
    const n = normalizeArgs(name, raw)
    if (!n.notes.length) return null
    return { input: n.input, shapeClass: `${name}_repair`, note: n.notes.join('; ') }
  }
}

export default {
  id: 'opencode-blender',
  async setup(ctx) {
    const options = ctx.options ?? {}
    const mode = options.mode || 'default'
    const disclosure = options.disclosure || 'progressive'
    const runtime = await createModelingRuntime({ ...options, client: 'opencode-plugin' })
    const TOOLS = runtime.tools
    const TOOL_NAMES = TOOLS.map(t => t.name)
    const disposables = []
    const shadowSeen = new Map()
    const observers = new Set(Array.isArray(options.observerAgents) ? options.observerAgents : [])
    const intent = new Set()
    const register = async (name, fn) => {
      try { disposables.push(await fn()) } catch (e) { console.error(`[opencode-blender] register ${name}: ${e?.message || e}`) }
    }
    if (mode !== 'shadow') {
      await register('tools', () => ctx.tool.transform((editor) => {
        for (const t of TOOLS) {
          if (mode === 'read' && !READ_TOOLS.has(t.name)) continue
          editor.add({
            name: t.name,
            description: t.description,
            input: t.input,
            output: { type: 'object', additionalProperties: true },
            options: { codemode: false, permission: t.name },
            coerce: runtime.descriptor.id === 'blender' ? coerce(t.name.replace(/^model_/, 'blender_')) : undefined,
            async execute(input, host) {
              // Calling any Blender tool is intent: even a failed inspect (Blender closed, add-on off) must leave
              // model_control health and the rest visible on the next step, so the model can diagnose and recover.
              if (host?.sessionID) intent.add(host.sessionID)
              const res = await runtime.call(t.name, structuredClone(input ?? {}), {
                sessionID: host.sessionID,
                callID: host.id,
                messageID: host.messageID,
                progress: host.progress ? (u) => { host.progress(u).catch(() => {}) } : null,
              })
              return toToolResult(res)
            },
          })
        }
      }))
    }
    await register('context', () => ctx.session.hook('context', async (e) => {
      const used = runtime.sessions.get(e.sessionID)?.used
      if (!used && !intent.has(e.sessionID) && asksAboutBlender(e.messages)) intent.add(e.sessionID)
      if (mode !== 'shadow' && disclosure === 'progressive' && !used && !intent.has(e.sessionID) && e.tools) {
        for (const name of TOOL_NAMES) if (name !== ENTRY_TOOL) delete e.tools[name]
        if (e.tools[ENTRY_TOOL]) e.tools[ENTRY_TOOL] = { ...e.tools[ENTRY_TOOL], description: ENTRY_DESCRIPTION }
      }
      if (used && e.runtimeContext?.version === 1 && Array.isArray(e.runtimeContext.entries)) {
        try {
          const value = await runtime.contextValue(e.sessionID)
          if (value) e.runtimeContext.entries.push({ source: 'opencode-modeling', kind: 'state', value })
        } catch (err) {
          e.runtimeContext.entries.push({ source: 'opencode-modeling', kind: 'state', value: { blender: { connected: false, error: String(err?.message || err).slice(0, 200) } } })
        }
      }
    }))
    if (observers.size) {
      await register('observer-guard', () => ctx.tool.hook('execute.before', (e) => {
        const refusal = observerRefusal(observers, e)
        if (refusal) throw new Error(refusal)
      }))
    }
    // the scene loop's files: refused to tool calls that name them (options.sceneStateRoot, or scene-loop.json's state_root)
    const sceneRoot = stateRootOf(options)
    if (sceneRoot) {
      await register('scene-guard', () => ctx.tool.hook('execute.before', (e) => {
        const why = sceneGuardRefusal(sceneRoot, e?.tool, e?.input)
        if (why) throw new Error(why)
      }))
    }
    if (mode === 'read') {
      await register('read-mode-guard', () => ctx.tool.hook('execute.before', e => {
        if (!TOOL_NAMES.includes(e?.tool)) return
        const why = OBSERVER_REFUSED[e.tool]?.(e.input)
        if (why || (runtime.descriptor.id !== 'blender' && e.tool === 'model_verify'))
          throw new Error(`${why || 'This backend verification can settle a transaction'}; modeling mode is read. Use inspect/see/audit for observation.`)
      }))
    }
    // Shadow (all modes): record what the legacy blender-mcp path does in real sessions — calls, errors and repeated
    // pictures — so the rollout decision rests on production traffic, not only on benchmarks. Observation only.
    await register('legacy-shadow', () => ctx.tool.hook('execute.after', (e) => {
      try {
        if (e.tool !== 'execute' || e.status !== 'completed') return
        const calls = (e.result?.metadata?.toolCalls || []).filter((c) => String(c.tool).startsWith('blender-mcp.'))
        if (!calls.length) return
        const images = (e.result?.content || []).filter((c) => c.type === 'file' && String(c.uri || '').startsWith('data:image'))
        const hashes = images.map((c) => createHash('sha256').update(String(c.uri)).digest('hex').slice(0, 16))
        const seen = shadowSeen.get(e.sessionID) || new Set()
        const repeats = hashes.filter((h) => seen.has(h)).length
        hashes.forEach((h) => seen.add(h))
        shadowSeen.set(e.sessionID, seen)
        const text = (e.result?.content || []).filter((c) => c.type === 'text').map((c) => c.text).join('\n')
        runtime.ledger.append(e.sessionID, { tool: 'legacy:blender-mcp', call: { id: e.id, message: e.messageID }, calls: calls.map((c) => ({ tool: c.tool, status: c.status })),
                                             images: hashes.length, repeated_images: repeats, error_text: /Error executing code|Communication error|Traceback/.test(text) ? text.slice(0, 300) : null })
      } catch {}
    }))
    await register('prompt', () => ctx.session.hook('prompt', (e) => {
      if (e?.sessionID) runtime.governor?.userTurn(e.sessionID)
    }))
    return async () => {
      for (const d of disposables.reverse()) {
        try { if (typeof d === 'function') await d(); else await d?.dispose?.() } catch {}
      }
      runtime.close()
    }
  },
}
