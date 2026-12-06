// Candidate only: Native retains tool execution, permissions, models and host ownership.
// No production configuration or service is changed by importing this module.
import http from 'node:http'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { randomUUID } from 'node:crypto'
import { normalize, validateChoice, completion, chunk, parseModels, error, hash, capabilities } from './protocol.mjs'
import { createRuntime, makeAdmission, cliMain, mcpMain, abortReason } from './runtime.mjs'

const SOURCE = fileURLToPath(import.meta.url)
const json = (response, status, body) => { response.writeHead(status, { 'content-type': 'application/json' }); response.end(JSON.stringify(body)) }
function bodyOf(request, signal, maxBodyBytes) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0
    function cleanup() { request.removeListener('data', data); request.removeListener('end', end); request.removeListener('error', fail); signal.removeEventListener('abort', abort) }
    function fail(reason) { cleanup(); request.pause(); reject(reason) }
    const abort = () => fail(abortReason(signal))
    function data(chunk) { size += chunk.length; if (size > maxBodyBytes) return fail(error(413, 'request body exceeds gateway byte budget')); chunks.push(chunk) }
    function end() { cleanup(); try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))) } catch { reject(error(400, 'request body is not JSON')) } }
    if (signal.aborted) return abort()
    request.on('data', data); request.once('end', end); request.once('error', fail); signal.addEventListener('abort', abort, { once: true })
  })
}

export function createGateway({ runtime, catalogTTL = 15 * 60000, concurrency = 2, queue = 200, requestTimeoutMs = 600000, maxBodyBytes = 64 * 1024 ** 2, log = () => {} }) {
  if (!Number.isInteger(requestTimeoutMs) || requestTimeoutMs < 1 || requestTimeoutMs > 600000) throw new Error('FINITE_REQUEST_DEADLINE_REQUIRED')
  if (!Number.isInteger(maxBodyBytes) || maxBodyBytes < 1024 || maxBodyBytes > 64 * 1024 ** 2) throw new Error('BOUNDED_BODY_BUDGET_REQUIRED')
  const admission = makeAdmission(concurrency, queue)
  const held = []
  async function health() {
    const status = runtime.health ? await runtime.health() : { ready: true, quarantined: 0 }
    if (status.ready) { admission.resume(); for (const release of held.splice(0)) release() }
    else admission.failClosed()
    return status
  }
  let catalog = { models: [], revision: null, refreshed_at: null }, refresh
  async function refreshCatalog(signal) {
    // One finite runtime.catalog job serves all callers. A caller may stop waiting,
    // but only runtime's own deadline/custody lifecycle may end the shared job.
    if (!refresh) {
      const pending = Promise.resolve().then(() => runtime.catalog(new AbortController().signal)).then(text => {
        const models = parseModels(text)
        if (!models.length) throw error(503, 'AGY catalog contained no supported models', 'gateway_error')
        catalog = { models, revision: hash(JSON.stringify(models)), refreshed_at: new Date().toISOString(), at: Date.now() }
      })
      refresh = pending
      const clear = () => { if (refresh === pending) refresh = undefined }
      void pending.then(clear, clear)
    }
    const pending = refresh
    if (signal?.aborted) throw abortReason(signal)
    await new Promise((resolve, reject) => {
      const cleanup = () => signal?.removeEventListener('abort', abort)
      const abort = () => { cleanup(); reject(abortReason(signal)) }
      signal?.addEventListener('abort', abort, { once: true })
      pending.then(value => { cleanup(); resolve(value) }, failure => { cleanup(); reject(failure) })
    })
  }
  const catalogResponse = () => ({ object: 'list', revision: catalog.revision, data: catalog.models.map(m => ({ ...m, object: 'model', owned_by: 'antigravity' })) })
  const server = http.createServer(async (request, response) => {
    const abort = new AbortController()
    const timer = setTimeout(() => abort.abort(error(504, 'complete request deadline exceeded', 'timeout_error')), requestTimeoutMs)
    const finish = () => { clearTimeout(timer); if (!request.complete) request.destroy() }
    response.once('finish', finish)
    request.once('aborted', () => abort.abort())
    request.on('error', () => { if (!abort.signal.aborted) abort.abort() })
    response.once('close', () => { clearTimeout(timer); if (!response.writableFinished) abort.abort() })
    const url = new URL(request.url, 'http://gateway')
    try {
      const status = await health()
      if (request.method === 'GET' && ['/healthz', '/v1/healthz'].includes(url.pathname)) return json(response, status.ready ? 200 : 503, { ok: status.ready, ...admission.stats(), quarantined: status.quarantined, catalog: { revision: catalog.revision, refreshed_at: catalog.refreshed_at }, qualification: 'READ_DEPLOYMENT_RECEIPT' })
      if (!status.ready) throw error(503, 'request cleanup is unproven', 'custody_error')
      if (request.method === 'GET' && url.pathname === '/v1/capabilities') return json(response, 200, { ...capabilities, catalogRefresh: 'POST /v1/models/refresh' })
      if (request.method === 'GET' && ['/models', '/v1/models'].includes(url.pathname)) {
        if (!catalog.models.length || Date.now() - catalog.at > catalogTTL) await refreshCatalog(abort.signal)
        return json(response, 200, catalogResponse())
      }
      if (request.method === 'POST' && url.pathname === '/v1/models/refresh') {
        if (url.search || request.headers['transfer-encoding'] || (request.headers['content-length'] !== undefined && request.headers['content-length'] !== '0')) throw error(400, 'catalog refresh takes no body or query')
        await refreshCatalog(abort.signal)
        return json(response, 200, catalogResponse())
      }
      if (request.method !== 'POST' || !['/chat/completions', '/v1/chat/completions'].includes(url.pathname)) throw error(404, 'not found')
      const release = await admission.acquire(abort.signal)
      let keepSlot = false
      try {
        // Pause at admission before consuming or decoding a potentially large history.
        const input = normalize(await bodyOf(request, abort.signal, maxBodyBytes))
        if (!catalog.models.length || Date.now() - catalog.at > catalogTTL || !catalog.models.some(m => m.id === input.model)) await refreshCatalog(abort.signal)
        const model = catalog.models.find(m => m.id === input.model)
        if (!model) throw error(404, 'unknown AGY model ID')
        if (input.effort !== undefined && !model.variants.includes(input.effort)) throw error(400, 'effort is not in the current model catalog')
        const id = 'chatcmpl-agy-' + randomUUID()
        const open = () => {
          if (response.headersSent || response.destroyed) return
          response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache', connection: 'keep-alive' })
          response.write(chunk(id, input.model, { role: 'assistant', content: '' }))
        }
        const answer = await runtime.run(input, abort.signal, delta => { if (input.stream && !abort.signal.aborted) { open(); response.write(chunk(id, input.model, { content: delta })) } })
        if (!answer.drain) throw error(502, 'request tree drain was not proven', 'custody_error')
        validateChoice(input, answer)
        if (abort.signal.aborted) throw abortReason(abort.signal)
        if (!input.stream) return json(response, 200, completion(id, input.model, answer))
        open()
        if (answer.tool_calls) for (const [index, call] of answer.tool_calls.entries()) response.write(chunk(id, input.model, { tool_calls: [{ index, ...call }] }))
        response.write(chunk(id, input.model, {}, answer.tool_calls ? 'tool_calls' : 'stop'))
        if (input.includeUsage && answer.usage) response.write(`data: ${JSON.stringify({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model: input.model, choices: [], usage: answer.usage })}\n\n`)
        response.end('data: [DONE]\n\n')
      } catch (failure) {
        if (failure.custodyUnknown) { keepSlot = true; held.push(release); admission.failClosed() }
        throw failure
      } finally { if (!keepSlot) release() }
    } catch (failure) {
      // Never expose CLI stderr, credential paths/values or raw prompts to the caller.
      const status = failure.statusCode ?? 502, type = failure.type ?? 'gateway_error'
      const message = failure.statusCode ? failure.message : 'request adapter failed'
      log({ event: 'request_failed', status, type })
      if (status === 499 || response.destroyed) return
      const data = { error: { message, type, code: status } }
      if (response.headersSent) return response.end('data: ' + JSON.stringify(data) + '\n\n')
      json(response, status, data)
    }
  })
  server.requestTimeout = 30000
  return { server, stats: admission.stats }
}

async function main() {
  if (process.argv[2] === '--cli') return cliMain(path.resolve(process.argv[3]))
  if (process.argv[2] === '--mcp') return mcpMain(path.resolve(process.argv[3]))
  if (process.argv.length > 2) throw new Error('UNKNOWN_ADAPTER_MODE')
  const home = os.homedir(), state = process.env.AGY_NATIVE_STATE ?? path.join(home, '.local/state/agy-native-candidate')
  const binary = process.env.AGY_NATIVE_BIN ?? path.join(home, '.local/bin/agy')
  const token = path.join(home, '.gemini/antigravity-cli/antigravity-oauth-token')
  const runtime = createRuntime({ state, binary, token, source: SOURCE })
  const app = createGateway({ runtime, log: entry => console.error(JSON.stringify(entry)) })
  const host = process.env.AGY_NATIVE_HOST ?? '127.0.0.1', port = Number(process.env.AGY_NATIVE_PORT ?? 18201)
  if (!['127.0.0.1', '::1'].includes(host) || !Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('CANDIDATE_LOOPBACK_BIND_REQUIRED')
  app.server.listen(port, host)
}
if (process.argv[1] && path.resolve(process.argv[1]) === SOURCE) main().catch(() => { console.error('AGY_ADAPTER_FAILED'); process.exitCode = 1 })
