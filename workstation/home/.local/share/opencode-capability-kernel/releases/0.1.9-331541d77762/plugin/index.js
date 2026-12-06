// OpenCode capability kernel: lets the agent see what it can do, create what it lacks, test it in a sandbox, switch
// it on without restarting OpenCode, and fall back when it misbehaves.
//
// The registry, builds, sandboxed tests and records live in capctl (capkit/capctl.py); this plugin does the parts
// that need the running host: one MCP registration that publishes every active capability as a server, the
// transactional swap (drain → replace → verify connected with exactly the expected tools → commit, else revert), live
// introspection, and a per-capability circuit breaker fed by tool results.
//
// options: { root, capctl, python, defaultRoots: [...], readRoots: [...], breaker: {failures, windowMs}, verifyTimeoutMs,
//            disclosure: 'progressive' | 'always', intent: { <capability id>: <regular expression source> } }
import { execFile } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
// Fallback for servers that do not say whose fault a refusal is (capkit puts it in structuredContent.error.fault)
const CALLER_CODES = /^(INVALID_ARGUMENT|NO_AUDIO|NO_VIDEO|ARG_MISSING|PARAM_KEYFRAMES|PATH_|FILE_NOT_FOUND|DOC_|LAYER_|TRACK_|CLIP_|NO_CLIP_AT|OVERLAP|RANGE_INVALID|EFFECT_|COMPOSITION_|HUMAN_IN_CONTROL|GUI_UNSAVED|NOT_GUI|EXT|KIND_INVALID|PARAM_|SPLIT_EDGE|NOTHING_TO_DO|UNKNOWN_TOOL|CANCELLED)/

// A capability's tools are left out of a session's request until the session asks for the capability. Each one has
// 20 to 30 tool definitions, sent in full in every request of every session (2026-11-10: gimp 8,942 tokens, kdenlive
// 9,030, media-compare 3,158), and most sessions edit neither images nor video. A capability without a pattern here
// or in options.intent is always offered.
const INTENT = {
  gimp: /\bgimp\b|\.xcf\b|photoshop|(edit|retouch|touch up|crop|resize|annotate)\w* (\w+ ){0,3}(image|photo|picture|screenshot|poster|diagram)|image[- ]edit|修图|改图|p图|抠图|图层|图像编辑|图片编辑|编辑图片|编辑图像|裁剪图|海报|加水印/i,
  kdenlive: /kdenlive|\bmlt\b|(edit|cut|trim|splice)\w* (\w+ ){0,3}(video|footage|clip)|video[- ]edit|剪辑|剪视频|视频编辑|编辑视频|加字幕|转场|时间线/i,
  'media-compare': /media-compare|compar\w* (\w+ ){0,3}(images?|pictures?|photos?|videos?|audio|recordings?|renders?)|\b(ssim|psnr)\b|(对比|比较|比对).{0,6}(图片|图像|照片|视频|音频|画面)/i,
}
// What the host writes into a user turn is not the person asking (its environment note names tools in every session).
const HOST_TEXT = /<system-reminder>[\s\S]*?<\/system-reminder>/g
const INTENT_LOOKBACK = 3

/** Whose fault a failed call is, as the server stated it: 'caller', 'state', 'capability', or undefined. */
export function faultOf(e) {
  const error = e?.error?.metadata?.mcp?.returned?.structured?.error  // where Core puts an MCP error result (tool/mcp.ts)
  const fault = error && typeof error === 'object' ? error.fault : undefined
  return ['caller', 'state', 'capability'].includes(fault) ? fault : undefined
}

/** Whether one of the person's last few turns asks for something `pattern` describes. */
export function asksFor(messages, pattern) {
  let seen = 0
  for (let i = (messages?.length ?? 0) - 1; i >= 0 && seen < INTENT_LOOKBACK; i--) {
    const m = messages[i]
    if (m?.role !== 'user') continue
    const texts = (m.content || []).filter((part) => part?.type === 'text').map((part) => (part.text || '').replace(HOST_TEXT, ''))
    if (!texts.some((text) => text.trim())) continue
    seen++
    if (texts.some((text) => pattern.test(text))) return true
  }
  return false
}

function jsonSafe(v) {
  try { return JSON.parse(JSON.stringify(v ?? {})) } catch { return {} }
}

function result(structured, text) {
  return { output: jsonSafe(structured), content: [{ type: 'text', text }], metadata: { capability_kernel: true, ok: structured?.ok !== false } }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

export default {
  id: 'opencode-capability-kernel',
  async setup(ctx) {
    const o = ctx.options ?? {}
    const python = o.python || '/usr/bin/python3'
    const capctl = o.capctl || path.join(HERE, '..', 'capkit', 'capctl.py')
    // readRoots: more folders capabilities may take inputs from, on top of capctl's list of the other tools' output folders
    const env = { ...process.env, ...(o.root ? { OPENCODE_CAP_ROOT: o.root } : {}),
      ...(Array.isArray(o.readRoots) ? { OPENCODE_CAP_EXTRA_READ_ROOTS: JSON.stringify(o.readRoots) } : {}) }
    const breakerLimit = o.breaker?.failures ?? 3
    const verifyTimeoutMs = o.verifyTimeoutMs ?? 60000
    const disposables = []
    const inflight = new Map() // server -> count
    const consecutive = new Map() // capability -> consecutive capability failures
    const tripped = new Map() // capability -> note for the next result
    const lastAutoRollback = new Map() // capability -> time of the breaker's last rollback
    const tripping = new Set() // capabilities whose breaker is acting now (parallel failures must trip it once)
    const callVersion = new Map() // tool call id -> capability version that served it
    let desired = {} // capability id -> { version, config, expected_tools }
    const disclosure = o.disclosure || 'progressive'
    const asked = new Map() // session -> capabilities whose tools it has asked for
    const ask = (sessionID, id) => { if (sessionID) (asked.get(sessionID) ?? asked.set(sessionID, new Set()).get(sessionID)).add(id) }
    // a tool named in a turn asks for its capability too (a delegated task that says "use gimp_image_open")
    const intentOf = (id) => {
      const source = o.intent?.[id] ?? INTENT[id]?.source
      return source ? new RegExp(`${source}|\\b${id.replace(/[^a-zA-Z0-9]/g, '.')}_[a-z]`, 'i') : undefined
    }
    let serializer = Promise.resolve()

    const run = (args, timeout = 900000) => new Promise((resolve) => {
      execFile(python, ['-B', capctl, ...args], { env, timeout, maxBuffer: 32 * 1024 * 1024 }, (err, stdout, stderr) => {
        try { resolve(JSON.parse(String(stdout).trim().split('\n').pop())) } catch {
          resolve({ ok: false, error: { code: 'CAPCTL_FAILED', message: `${err?.message || ''} ${String(stderr).slice(-800)}`.trim() } })
        }
      })
    })
    // One registry change at a time (activation, rollback, quarantine): they replace servers.
    const exclusive = (fn) => { const p = serializer.then(fn, fn); serializer = p.catch(() => {}); return p }

    const one = (x, n) => String(x ?? '').replace(/\s+/g, ' ').trim().slice(0, n)
    const when = (t) => (t ? new Date(t * 1000).toISOString().slice(0, 16).replace('T', ' ') + 'Z' : '—')
    const detail = (c) => {
      const out = [`  description: ${one(c.description, 300)}`]
      const p = c.permissions || {}
      out.push(`  permissions: profile ${p.profile || 'generated'}, roots ${(p.roots || []).join(', ') || '—'}${p.network ? ', network' : ''}${p.units ? ', units' : ''}${p.gui ? ', gui' : ''}`)
      if (c.quarantine_reason) out.push(`  quarantined: ${one(c.quarantine_reason, 400)}`)
      if (c.withheld) out.push(`  NOT SERVED: ${c.withheld.version} needs approval for ${(c.withheld.needs_approval_for || []).join(', ')} (capability_escalate asks the user)`)
      const vers = Object.entries(c.versions || {}).sort((a, b) => (b[1].built || 0) - (a[1].built || 0))
      out.push(`  versions (newest first, ${vers.length}):`)
      for (const [v, x] of vers.slice(0, 8)) out.push(`    ${v}${v === c.active ? ' [ACTIVE]' : ''} ${x.status}, built ${when(x.built)}${x.activated ? `, activated ${when(x.activated)}` : ''}`
        + `${x.test ? `, tests ${x.test.ok === false ? 'FAILED' : 'passed'}` : ''}${x.tripped ? `, TRIPPED ${when(x.tripped.at)}: ${one(x.tripped.reason, 160)}` : ''}${x.git ? `, git ${String(x.git).slice(0, 7)}` : ''}`)
      if (vers.length > 8) out.push(`    … ${vers.length - 8} older`)
      if (c.last_failures?.length) out.push(`  last failures:`, ...c.last_failures.map((f) => `    ${when(f.at)} ${f.version || ''} ${one(failureText(f), 220)}${f.counted === false ? ' (not counted: served by a replaced version)' : ''}`))
      if (c.fixes?.length) out.push(`  fixes:`, ...c.fixes.map((f) => `    ${when(f.at)} ${f.version || f.commit || ''}: ${one(f.text, 600)}${f.test ? ` | test: ${one(f.test, 200)}` : ''}`))
      if (c.lessons?.length) out.push(`  lessons:`, ...c.lessons.map((l) => `    ${when(l.at)}: ${one(l.text, 500)}`))
      return out
    }
    // build/test/activation failures carry a summary, tool-call failures a code and message
    const failureText = (f) => f?.summary || (f?.message && f?.code && String(f.message).startsWith(f.code) ? f.message : [f?.code, f?.message].filter(Boolean).join(': ')) || JSON.stringify(f ?? null)
    const loadDesired = async () => {
      const d = await run(['desired'])
      desired = d.ok ? Object.fromEntries(Object.entries(d.servers).map(([k, v]) => [k, v])) : {}
      // A capability that is not served leaves a line in the service log: on 2026-11-21 gimp was gone after a restart
      // and nothing said why.
      if (!d.ok) console.error(`[capability-kernel] no capability is served: ${d.error?.code || 'CAPCTL_FAILED'}: ${one(d.error?.message, 300)}`)
      for (const [id, w] of Object.entries(d.withheld || {}))
        console.error(`[capability-kernel] ${id} ${w.version} is not served: it needs approval for ${(w.needs_approval_for || []).join(', ')}`)
      return d
    }
    await loadDesired()
    const reg = async (fn) => { try { disposables.push(await fn()) } catch (e) { console.error(`[capability-kernel] ${e?.message || e}`) } }
    await reg(() => ctx.mcp.transform((editor) => {
      for (const [id, s] of Object.entries(desired)) editor.set(id, s.config)
    }))

    const mcpStatus = async (name) => {
      try {
        const l = await ctx.mcp.list()
        return (l?.data || []).find((s) => s.name === name)?.status ?? null
      } catch (e) { return { status: 'unknown', error: String(e?.message || e) } }
    }
    const toolNames = async () => {
      try { return (await ctx.tool.list()).map((t) => t.id) } catch { return [] }
    }
    const verify = async (id, expected) => {
      const t0 = Date.now()
      let status = null, have = []
      while (Date.now() - t0 < verifyTimeoutMs) {
        status = await mcpStatus(id)
        if (status?.status === 'connected') {
          have = (await toolNames()).filter((n) => n.startsWith(`${id}_`)).sort()
          if (JSON.stringify(have) === JSON.stringify([...expected].sort())) return { ok: true, status, tools: have, ms: Date.now() - t0 }
        }
        if (status?.status === 'failed') break
        await sleep(400)
      }
      return { ok: false, status, tools: have, expected, ms: Date.now() - t0 }
    }
    const drain = async (id, ms = 60000) => {
      const t0 = Date.now()
      while ((inflight.get(id) || 0) > 0 && Date.now() - t0 < ms) await sleep(250)
      return (inflight.get(id) || 0) === 0
    }

    // Prepared → Validated → Staged (capctl test, already done) → Activated → Health verified → Committed; any
    // failure after the swap puts the previous version back and checks that it came back.
    const activate = (id, version, why = 'activate') => exclusive(async () => {
      const steps = []
      const existing = await toolNames()
      const plan = await run(['plan', '--id', id, ...(version ? ['--version', version] : []), '--existing-tools', JSON.stringify(existing)])
      steps.push({ step: 'validated', ok: plan.ok, detail: plan.ok ? { version: plan.version, tier: plan.tier, ...(plan.warning ? { warning: plan.warning } : {}) } : plan.error })
      if (!plan.ok) return { ok: false, id, steps, error: plan.error, next_action: plan.next_action }
      if (!(await drain(id))) {
        steps.push({ step: 'drain', ok: false })
        return { ok: false, id, steps, error: { code: 'BUSY', message: `${id} still has calls in flight; try again when they finish` } }
      }
      const previous = desired[id]
      desired = { ...desired, [id]: { version: plan.version, config: plan.config, expected_tools: plan.expected_tools } }
      await ctx.mcp.reload()
      steps.push({ step: 'activated', ok: true, previous: previous?.version ?? null })
      const v = await verify(id, plan.expected_tools)
      steps.push({ step: 'health_verified', ...v })
      if (v.ok) {
        const c = await run(['commit', '--id', id, '--version', plan.version, '--evidence', JSON.stringify({ why, verify: v })])
        steps.push({ step: 'committed', ok: c.ok })
        consecutive.set(id, 0)
        return { ok: true, id, version: plan.version, previous: previous?.version ?? null, steps, tools: v.tools }
      }
      // revert
      desired = { ...desired }
      if (previous) desired[id] = previous; else delete desired[id]
      await ctx.mcp.reload()
      const back = previous ? await verify(id, previous.expected_tools) : { ok: true, removed: true }
      steps.push({ step: 'reverted', ...back })
      await run(['fail', '--id', id, '--version', plan.version, '--reason', `not healthy after swap: ${JSON.stringify(v).slice(0, 600)}`])
      return { ok: false, id, version: plan.version, steps, error: { code: 'ACTIVATION_FAILED', message: `${id} ${plan.version} did not come up healthy; ${previous ? `previous ${previous.version} restored` : 'removed'}` } }
    })

    const deactivate = (id, op, reason) => exclusive(async () => {
      const r = await run(['control', '--id', id, '--op', op, ...(reason ? ['--reason', reason] : [])])
      if (!r.ok) return r
      await loadDesired()
      await ctx.mcp.reload()
      const st = await mcpStatus(id)
      return { ...r, live_status: st, tools_left: (await toolNames()).filter((n) => n.startsWith(`${id}_`)) }
    })

    const ownerOf = (tool) => Object.keys(desired).find((id) => tool.startsWith(`${id}_`))

    const TOOLS = [
      {
        name: 'capability_inspect',
        description: 'What OpenCode can do right now, from the live runtime (not from memory): every MCP server and its status, which tools each provides, '
          + 'every capability in the capability registry with versions, permissions, side effects, test results, last failures, fixes and lessons, '
          + 'and whether a change reloads live or needs a restart. With query, searches tool names/descriptions and capabilities for a need — use it '
          + 'before creating a capability, to find out whether one already exists.'
          + (disclosure === 'progressive' && Object.keys(desired).some((id) => intentOf(id))
            ? ` The tools of these capabilities are sent only once a session asks for them: ${Object.keys(desired).filter((id) => intentOf(id)).join(', ')}. `
              + 'Calling this with id loads that capability\'s tools from your next step.'
            : ''),
        input: { type: 'object', additionalProperties: false, properties: { id: { type: 'string' }, query: { type: 'string', maxLength: 200 }, live: { type: 'boolean' } } },
        async execute(input, host) {
          const loads = disclosure === 'progressive' && input.id && desired[input.id] && intentOf(input.id) && !asked.get(host?.sessionID)?.has(input.id)
          if (loads) ask(host?.sessionID, input.id)
          const reg = await run(['inspect', ...(input.id ? ['--id', input.id] : [])])
          let servers = []
          try { servers = (await ctx.mcp.list())?.data || [] } catch {}
          const tools = await ctx.tool.list().catch(() => [])
          const byServer = {}
          for (const t of tools) {
            const s = servers.find((x) => t.id.startsWith(`${x.name.replace(/[^a-zA-Z0-9_-]/g, '_')}_`))
            const k = s ? s.name : 'builtin/plugin'
            ;(byServer[k] ||= []).push(t.id)
          }
          const live = servers.map((s) => ({ server: s.name, status: s.status?.status, error: s.status?.error, tools: (byServer[s.name] || []).length,
            capability: desired[s.name] ? { version: desired[s.name].version } : undefined }))
          let matches
          if (input.query) {
            const words = input.query.toLowerCase().split(/[\s,，、]+/).filter((w) => w.length > 1)
            const score = (s) => words.reduce((n, w) => n + (s.toLowerCase().includes(w) ? 1 : 0), 0)
            matches = tools.map((t) => ({ tool: t.id, score: score(`${t.id} ${t.description || ''}`), description: String(t.description || '').slice(0, 160) }))
              .filter((m) => m.score > 0).sort((a, b) => b.score - a.score).slice(0, 15)
          }
          const out = {
            ok: true, capabilities: reg.capabilities, registry_ledger: reg.ledger,
            live_servers: input.live === false ? undefined : live, tool_count: tools.length,
            builtin_or_plugin_tools: (byServer['builtin/plugin'] || []).length,
            breaker: Object.fromEntries([...consecutive].map(([k, v]) => [k, { consecutive_failures: v, limit: breakerLimit, tripped: tripped.get(k) }])),
            reload_classes: { capability: 'hot: MCP server swap, no restart', plugin_config: 'hot: config file reload re-activates changed plugins', core_binary: 'restart: ocsvc update with the user\'s authorization' },
            ...(matches ? { query: input.query, matches, gap: matches.length === 0 } : {}),
          }
          const byState = live.reduce((a, s) => ((a[s.status || 'unknown'] ||= []).push(s.server), a), {})
          const lines = [`${tools.length} tools; MCP servers in this workspace: ${Object.entries(byState).map(([k, v]) => `${k}: ${v.join(', ')}`).join('; ') || 'none'}; `
            + (input.id ? `showing capability ${input.id} (of all registered capabilities; omit id to list them all)` : `${reg.capabilities?.length ?? 0} registered capabilities`)]
          if (byState.pending?.length) lines.push('pending = starting in this workspace (OpenCode starts servers per workspace); look again in a few seconds')
          for (const s of live.filter((x) => x.status === 'failed')) lines.push(`FAILED ${s.server}: ${s.error}`)
          // the model reads only this text: the id view must carry what the registry knows (versions, failures, fixes,
          // lessons), and a query must narrow the list (2026-11-08: the model fell back to reading registry.json by shell)
          const words = (input.query || '').toLowerCase().split(/[\s,，、]+/).filter((w) => w.length > 1)
          const hay = (c) => [c.id, c.description, c.tools.join(' '), ...(c.fixes || []).map((f) => f.text), ...(c.lessons || []).map((l) => l.text)].join(' ').toLowerCase()
          const caps = reg.capabilities || []
          const shown = input.id || !words.length ? caps : caps.filter((c) => words.some((w) => hay(c).includes(w)))
          for (const c of shown) lines.push(`- ${c.id}: ${c.state}${c.withheld ? ' but NOT SERVED (needs approval)' : ''}, active ${c.active || '—'}, tools ${c.tools.join(', ') || '—'}${c.last_failures?.length ? `; last failure: ${one(failureText(c.last_failures.at(-1)), 160)}` : ''}`
            + `${c.fixes?.length ? `; ${c.fixes.length} fix record(s)` : ''}${c.lessons?.length ? `; ${c.lessons.length} lesson(s)` : ''}`)
          if (words.length && !input.id && shown.length < caps.length) lines.push(`(other capabilities: ${caps.filter((c) => !shown.includes(c)).map((c) => c.id).join(', ') || '—'})`)
          if (input.id) for (const c of shown) lines.push(...detail(c))
          for (const [k, v] of tripped) lines.push(`BREAKER ${k}: ${v}`)
          if (matches) lines.push(matches.length ? `matches for "${input.query}": ${matches.slice(0, 8).map((m) => m.tool).join(', ')}` : `no tool matches "${input.query}": this looks like a capability gap`)
          if (loads) lines.push(`The ${input.id}_* tools are in your tool list from your next step.`)
          return result({ ...out, ...(loads ? { tools_loaded: input.id } : {}) }, lines.join('\n'))
        },
      },
      {
        name: 'capability_create',
        description: 'Start a new capability (an MCP server the agent writes, Python, run in a sandbox): give id, description, the tools with JSON input '
          + 'schemas, smoke test cases [{tool, arguments, expect: {isError, text_contains, structured, files_exist}}] ("{rand}" in arguments becomes a '
          + 'random hex), and the writable roots it needs. Creates an editable draft (git) with server.py, capability.json and tests; implement the '
          + 'tools with your file tools, then capability_build_test. Check capability_inspect query first so you do not duplicate an existing tool.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'description', 'tools'], properties: {
          id: { type: 'string', pattern: '^[a-z][a-z0-9-]{1,40}$' }, description: { type: 'string', maxLength: 2000 },
          tools: { type: 'array', minItems: 1, maxItems: 30, items: { type: 'object', required: ['name', 'description'], properties: {
            name: { type: 'string', pattern: '^[a-z][a-z0-9_]{1,60}$' }, description: { type: 'string' }, input_schema: { type: 'object' } } } },
          smoke: { type: 'array', items: { type: 'object' } }, roots: { type: 'array', items: { type: 'string' } },
          version: { type: 'string', pattern: '^\\d+\\.\\d+\\.\\d+$' }, side_effects: { type: 'array', items: { type: 'string' } }, force: { type: 'boolean' } } },
        async execute(input) {
          const spec = { description: input.description, tools: input.tools, smoke: input.smoke || [], roots: input.roots, version: input.version, side_effects: input.side_effects }
          const r = await run(['scaffold', '--id', input.id, '--spec', JSON.stringify(spec), ...(input.force ? ['--force'] : [])])
          return result(r, r.ok ? `draft ${r.draft}: ${r.files.join(', ')}\n${r.next}` : `${r.error.code}: ${r.error.message}`)
        },
      },
      {
        name: 'capability_build_test',
        description: 'Build the draft into an immutable, hashed version and test it in its sandbox: syntax, unit tests, server start, the tool list '
          + 'against capability.json, every smoke case and the health check. Only a version whose exact bytes passed can be activated.',
        input: { type: 'object', additionalProperties: false, required: ['id'], properties: { id: { type: 'string' } } },
        async execute(input) {
          const b = await run(['build', '--id', input.id])
          if (!b.ok) return result(b, `build refused: ${b.error.code}: ${b.error.message}`)
          const t = await run(['test', '--id', input.id, '--version', b.version])
          const lines = [`built ${b.version} (${b.files ?? '?'} files, tier ${b.tier?.tier ?? '?'}${b.tier?.escalations?.length ? ' ' + b.tier.escalations.join(',') : ''}); tests ${t.ok ? 'PASSED' : 'FAILED'}`]
          if (t.unit && typeof t.unit === 'object') lines.push(`unit: ${t.unit.ok ? 'ok' : 'FAILED rc ' + t.unit.rc + ': ' + String(t.unit.tail).slice(-600)}`)
          if (t.tools_match === false) lines.push(`tool list differs: ${JSON.stringify(t.tools_diff)}`)
          for (const s of t.smoke || []) lines.push(`smoke ${s.name} (${s.tool}): ${s.ok ? 'ok' : 'FAILED ' + s.errors.join('; ')} — ${String(s.text).slice(0, 300)}`)
          if (t.error) lines.push(`error ${t.error.code}: ${t.error.message}`)
          lines.push(`report ${t.report}`)
          return result({ ok: t.ok, build: b, test: t }, lines.join('\n'))
        },
      },
      {
        name: 'capability_activate',
        description: 'Switch a tested version on without restarting OpenCode: waits for its calls in flight, swaps the server, verifies it connects '
          + 'with exactly the expected tools, commits; if not healthy the previous version is restored. Its tools appear as <id>_<tool> from the next step.',
        input: { type: 'object', additionalProperties: false, required: ['id'], properties: { id: { type: 'string' }, version: { type: 'string' } } },
        async execute(input) {
          const r = await activate(input.id, input.version)
          const lines = [r.ok ? `ACTIVE ${input.id} ${r.version} (previous ${r.previous || 'none'}); tools: ${r.tools.join(', ')}` : `NOT ACTIVATED: ${r.error?.code}: ${r.error?.message}`]
          for (const s of r.steps || []) lines.push(`- ${s.step}: ${s.ok === false ? 'FAILED' : 'ok'}${s.ms ? ` ${s.ms} ms` : ''}${s.status?.error ? ' ' + s.status.error : ''}${s.detail?.warning ? ' WARNING ' + s.detail.warning : ''}`)
          if (r.next_action) lines.push(`Next: ${r.next_action}`)
          return result(r, lines.join('\n'))
        },
      },
      {
        name: 'capability_control',
        description: 'disable / enable / rollback (to the last version that was active, or version) / quarantine / unquarantine / pin / unpin a capability. '
          + 'Disable and quarantine remove its server and tools live; rollback re-verifies the older version.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'op'], properties: {
          id: { type: 'string' }, op: { type: 'string', enum: ['disable', 'enable', 'rollback', 'quarantine', 'unquarantine', 'pin', 'unpin'] },
          version: { type: 'string' }, reason: { type: 'string', maxLength: 500 } } },
        async execute(input) {
          if (input.op === 'rollback') {
            const t = await run(['control', '--id', input.id, '--op', 'rollback_target', ...(input.version ? ['--version', input.version] : [])])
            if (!t.ok) return result(t, `${t.error.code}: ${t.error.message}`)
            const r = await activate(input.id, t.target, 'rollback')
            return result(r, r.ok ? `rolled back ${input.id} to ${r.version}` : `rollback failed: ${r.error?.message}`)
          }
          if (['pin', 'unpin'].includes(input.op)) {
            const r = await run(['control', '--id', input.id, '--op', input.op, ...(input.version ? ['--version', input.version] : [])])
            return result(r, r.ok ? `${input.op} ${input.id}` : `${r.error.code}: ${r.error.message}`)
          }
          if (input.op === 'enable' || input.op === 'unquarantine') {
            // choose first, then change state, and put the state back if activation fails: the result must match what
            // runs (2026-11-08: "unquarantine failed" was reported while the tripped version came back on the next reload)
            const t = await run(['control', '--id', input.id, '--op', 'resume_target', ...(input.version ? ['--version', input.version] : [])])
            if (!t.ok) return result(t, `${input.op} not done: ${t.error.code}: ${t.error.message}`)
            const r = await run(['control', '--id', input.id, '--op', input.op])
            if (!r.ok) return result(r, `${r.error.code}: ${r.error.message}`)
            const a = await activate(input.id, t.target, input.op)
            if (!a.ok) {
              const back = t.state === 'quarantined' ? ['--op', 'quarantine', '--reason', t.reason || 'restored after a failed unquarantine'] : ['--op', 'disable']
              await run(['control', '--id', input.id, ...back])
              await loadDesired()
              await ctx.mcp.reload()
              return result(a, `${input.op} failed, state left ${t.state}: ${a.error?.code || ''} ${a.error?.message || ''}`.trim())
            }
            return result(a, `${input.op}: ${input.id} ${a.version} active${t.warning ? ` (WARNING ${t.warning})` : ''}`)
          }
          const r = await deactivate(input.id, input.op, input.reason)
          return result(r, r.ok ? `${input.op} ${input.id}: server ${r.live_status ? r.live_status.status : 'removed'}, tools left ${r.tools_left.length}` : `${r.error.code}: ${r.error.message}`)
        },
      },
      {
        name: 'capability_record',
        description: 'Keep what was learned with the capability it concerns: kind lesson (a verified behaviour of an application or API), fix '
          + '(what was wrong, the commit or version that fixed it, the test that proves it) or failure. Shown by capability_inspect next time.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'kind', 'text'], properties: {
          id: { type: 'string' }, kind: { type: 'string', enum: ['lesson', 'fix', 'failure'] }, text: { type: 'string', maxLength: 4000 },
          version: { type: 'string' }, commit: { type: 'string' }, test: { type: 'string' }, evidence: { type: 'array', items: { type: 'string' } } } },
        async execute(input, host) {
          const rec = { kind: input.kind, text: input.text, version: input.version, commit: input.commit, test: input.test, evidence: input.evidence,
            session: host?.sessionID, call: host?.id }
          const r = await run(['record', '--id', input.id, '--record', JSON.stringify(rec)])
          return result(r, r.ok ? `recorded ${input.kind} for ${input.id}` : `${r.error.code}: ${r.error.message}`)
        },
      },
      {
        name: 'capability_escalate',
        description: 'Ask the user to approve a capability version that needs more than the automatic tier (network, starting services or GUI '
          + 'windows, roots outside the work area). The host asks the user; activation of such a version is refused without this approval.',
        permission: 'capability_escalate',
        input: { type: 'object', additionalProperties: false, required: ['id', 'version', 'escalations', 'reason'], properties: {
          id: { type: 'string' }, version: { type: 'string' }, escalations: { type: 'array', items: { type: 'string' } }, reason: { type: 'string', maxLength: 1000 } } },
        async execute(input, host) {
          const r = await run(['record', '--id', input.id, '--record', JSON.stringify({ kind: 'approval', version: input.version, escalations: input.escalations,
            reason: input.reason, session: host?.sessionID, call: host?.id, approved_via: 'host permission capability_escalate' })])
          return result(r, r.ok ? `approval recorded for ${input.id} ${input.version}: ${input.escalations.join(', ')}` : `${r.error.code}: ${r.error.message}`)
        },
      },
    ]

    await reg(() => ctx.tool.transform((editor) => {
      for (const t of TOOLS) {
        editor.add({ name: t.name, description: t.description, input: t.input, output: { type: 'object', additionalProperties: true },
          options: { codemode: false, permission: t.permission || t.name }, execute: (input, host) => t.execute(input ?? {}, host) })
      }
    }))

    // Until a session asks for a capability, its tools are not in that session's request. A session that has used
    // one keeps it: taking tools away mid-session would only rewrite the model's cached prompt again.
    if (disclosure === 'progressive') await reg(() => ctx.session.hook('context', async (e) => {
      if (!e?.tools) return
      for (const id of Object.keys(desired)) {
        if (asked.get(e.sessionID)?.has(id)) continue
        const pattern = intentOf(id)
        if (!pattern) continue
        if (asksFor(e.messages, pattern)) { ask(e.sessionID, id); continue }
        for (const name of Object.keys(e.tools)) if (name.startsWith(`${id}_`)) delete e.tools[name]
      }
    }))

    await reg(() => ctx.tool.hook('execute.before', (e) => {
      const id = ownerOf(e?.tool || '')
      if (!id) return
      ask(e.sessionID, id)
      inflight.set(id, (inflight.get(id) || 0) + 1)
      if (e.id) callVersion.set(e.id, desired[id]?.version)
    }))
    await reg(() => ctx.tool.hook('execute.after', async (e) => {
      const id = ownerOf(e?.tool || '')
      if (!id) return
      inflight.set(id, Math.max(0, (inflight.get(id) || 1) - 1))
      const servedBy = e.id && callVersion.has(e.id) ? callVersion.get(e.id) : desired[id]?.version
      if (e.id) callVersion.delete(e.id)
      if (e.status === 'completed' && !e.result?.metadata?.mcp?.isError) { consecutive.set(id, 0); return }
      const message = String(e.error?.message ?? (e.result?.content || []).map((c) => c.text || '').join(' ')).slice(0, 600)
      // Core rejects malformed arguments before the server sees the call: the caller's mistake, not the capability's
      const code = (message.match(/^([A-Z][A-Z0-9_]{2,})\b/) || [])[1] || (/^Invalid arguments for tool/i.test(message) ? 'INVALID_ARGUMENT'
        : e.error?.metadata?.mcp?.lost ? 'TRANSPORT_LOST' : 'UNCLASSIFIED')
      // Every error counts except the caller's own mistakes and refusals working as designed: a generated capability
      // names its own error codes, so a fixed list of "failure" codes would never trip the breaker for it. A capkit
      // server states the fault itself; the code list only covers servers that do not.
      const fault = faultOf(e)
      if (fault === 'caller' || fault === 'state') return
      if (!fault && CALLER_CODES.test(code)) return
      // a call that started on a version the breaker (or anyone) has since replaced says nothing about the current one
      const current = servedBy === desired[id]?.version && !tripping.has(id)
      const n = current ? (consecutive.get(id) || 0) + 1 : 0
      if (current) consecutive.set(id, n)
      await run(['record', '--id', id, '--record', JSON.stringify({ kind: 'failure', tool: e.tool, code, message, version: servedBy,
        session: e.sessionID, call: e.id, execution: e.executionID, ...(current ? {} : { counted: false }) })])
      if (current && n >= breakerLimit && !tripping.has(id)) {
        tripping.add(id)
        try {
        // circuit opens: go back to the last verified version, at most once an hour (if the cause is outside the code,
        // the older version fails the same way and the two must not swap back and forth), else quarantine
        const recent = Date.now() - (lastAutoRollback.get(id) || 0) < 3600_000
        await run(['control', '--id', id, '--op', 'trip', '--version', servedBy, '--reason', `${n} consecutive failures, last ${code}: ${message.slice(0, 300)}`])
        const t = recent ? { ok: false } : await run(['control', '--id', id, '--op', 'rollback_target'])
        let r, rollback
        if (t.ok) {
          lastAutoRollback.set(id, Date.now())
          r = await activate(id, t.target, `breaker: ${n} consecutive failures, last ${code}`)
          rollback = r.ok ? `rolled back to ${t.target}` : `rollback to ${t.target} refused: ${r.error?.code || 'FAILED'} ${r.error?.message || ''}`.trim()
        } else {
          rollback = recent ? 'an automatic rollback already happened within the hour' : `no rollback: ${t.error?.code || ''} ${t.error?.message || ''}`.trim()
        }
        if (!r?.ok) r = await deactivate(id, 'quarantine', `${n} consecutive failures, last ${code}: ${message.slice(0, 200)} (${rollback.slice(0, 300)})`)
        tripped.set(id, t.ok && r.ok && r.version ? `${rollback} after ${n} failures (last ${code})` : `quarantined after ${n} failures (last ${code}; ${rollback.slice(0, 300)})`)
        consecutive.set(id, 0)
        } finally { tripping.delete(id) }
      }
    }))

    return async () => {
      for (const d of disposables.reverse()) {
        try { if (typeof d === 'function') await d(); else await d?.dispose?.() } catch {}
      }
    }
  },
}
