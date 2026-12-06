#!/usr/bin/env node
// MCP entry for the same Blender runtime (stdio, JSON-RPC 2.0, one message per line). Same ten tools, same
// orchestrator, same add-on: MCP and the OpenCode plugin are two doors to one set of Blender semantics.
// Session identity: OpenCode sends _meta["ai.opencode/sessionID"]; other clients get one session per process.
import readline from 'node:readline'
import { VERSION } from '../lib/runtime.mjs'
import { createModelingRuntime } from '../lib/kernel.mjs'

const runtime = await createModelingRuntime({ backend: process.env.OC_MODEL_BACKEND || 'blender', adapterModule: process.env.OC_MODEL_ADAPTER, client: 'opencode-blender-mcp', port: process.env.OBB_PORT, tokenFile: process.env.OBB_TOKEN_FILE,
                                     ledgerRoot: process.env.OBB_LEDGER_ROOT })
const TOOLS = runtime.tools
const fallbackSession = `mcp-${process.pid}`
const INSTRUCTIONS = `Live modeling backend ${runtime.descriptor.id} (${runtime.descriptor.representation}, native language ${runtime.descriptor.nativeLanguage}). ` +
  'Start with model_inspect for capabilities and revision. Use the selected backend schemas; Blender ops/bpy do not transfer to other applications. ' +
  'Follow operation_feedback: UNKNOWN/RUNNING/VERIFYING is not acceptance. Inspect actual measurements and current-revision images before dependent changes. ' +
  'Attachments do not prove perception. Never replay uncertain writes; recover the original operation_id.'

function send(msg) {
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...msg }) + '\n')
}

function toContent(res) {
  return [{ type: 'text', text: res.text },
          ...(res.images || []).map((im) => ({ type: 'image', data: im.data.toString('base64'), mimeType: im.mime,
                                                 ...(im.role ? { _meta: { 'ai.opencode/role': im.role } } : {}) }))]
}

async function handle(msg) {
  const { id, method, params = {} } = msg
  if (method === 'initialize') {
    return send({ id, result: { protocolVersion: params.protocolVersion || '2025-06-18', capabilities: { tools: { listChanged: false } },
                                serverInfo: { name: 'opencode-modeling', version: VERSION }, instructions: INSTRUCTIONS } })
  }
  if (method === 'notifications/initialized' || method?.startsWith('notifications/')) return
  if (method === 'ping') return send({ id, result: {} })
  if (method === 'tools/list') {
    return send({ id, result: { tools: TOOLS.map((t) => ({ name: t.name, description: t.description, inputSchema: t.input })) } })
  }
  if (method === 'tools/call') {
    const meta = params._meta || {}
    const sessionID = meta['ai.opencode/sessionID'] || fallbackSession
    const token = meta.progressToken
    let n = 0
    const progress = token !== undefined ? (u) => send({ method: 'notifications/progress', params: { progressToken: token, progress: ++n, message: u.message } }) : null
    try {
      // Core sends the calling step's W3C trace context with every MCP call: a step's scene diff is recorded under it
      const res = await runtime.call(params.name, params.arguments || {}, { sessionID, progress, traceparent: meta.traceparent, callID: meta['ai.opencode/callID'] })
      return send({ id, result: { content: toContent(res), isError: !res.ok, structuredContent: JSON.parse(JSON.stringify(res.structured)) } })
    } catch (e) {
      return send({ id, result: { content: [{ type: 'text', text: `bridge error: ${e?.message || e}` }], isError: true } })
    }
  }
  if (id !== undefined) send({ id, error: { code: -32601, message: `method not found: ${method}` } })
}

const rl = readline.createInterface({ input: process.stdin })
rl.on('line', (line) => {
  if (!line.trim()) return
  let msg
  try {
    msg = JSON.parse(line)
  } catch {
    return send({ id: null, error: { code: -32700, message: 'parse error' } })
  }
  handle(msg).catch((e) => send({ id: msg.id, error: { code: -32603, message: String(e?.message || e) } }))
})
rl.on('close', () => {
  runtime.close()
  process.exit(0)
})
