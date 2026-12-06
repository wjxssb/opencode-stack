// Bridge client: one persistent TCP connection to the Blender add-on, NDJSON frames, multiplexed request ids.
//
// Never retries a request on its own. A request whose connection drops or that is still running at its deadline
// comes back with its operation id and state (RUNNING / UNKNOWN), never as "failed": the orchestrator asks
// op_status before anything is sent again, so a write is never executed twice.
import net from 'node:net'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { randomUUID } from 'node:crypto'

export const DEFAULT_PORT = 9880

export function defaultTokenFile() {
  return process.env.OBB_TOKEN_FILE || path.join(process.env.OBB_STATE_DIR || path.join(os.homedir(), '.local/state/opencode-blender'), 'token')
}

export const newOperationId = () => `op-${randomUUID().replace(/-/g, '').slice(0, 16)}`

export class BridgeError extends Error {
  constructor(code, message, details) {
    super(message)
    this.code = code
    this.details = details
  }
}

export class BridgeClient {
  constructor({ host = '127.0.0.1', port = DEFAULT_PORT, tokenFile = defaultTokenFile(), client = 'opencode-blender', connectTimeoutMs = 3000 } = {}) {
    Object.assign(this, { host, port, tokenFile, client, connectTimeoutMs })
    this.socket = null
    this.connecting = null
    this.pending = new Map()
    this.seq = 0
    this.buffer = ''
    this.hello = null
    this.lastError = null
    this.connects = 0
  }

  get connected() {
    return !!this.socket && !this.socket.destroyed && !!this.hello
  }

  async connect() {
    if (this.connected) return this.hello
    if (this.connecting) return this.connecting
    this.connecting = this._connect().finally(() => { this.connecting = null })
    return this.connecting
  }

  async _connect() {
    let token
    try {
      token = fs.readFileSync(this.tokenFile, 'utf8').trim()
    } catch (e) {
      throw new BridgeError('ADDON_DISCONNECTED', `no bridge token at ${this.tokenFile} (the add-on has never run as this user)`, { tokenFile: this.tokenFile })
    }
    const socket = await new Promise((resolve, reject) => {
      const s = net.connect({ host: this.host, port: this.port })
      const timer = setTimeout(() => { s.destroy(); reject(new BridgeError('ADDON_DISCONNECTED', `connect to ${this.host}:${this.port} timed out`)) }, this.connectTimeoutMs)
      s.once('connect', () => { clearTimeout(timer); resolve(s) })
      s.once('error', (e) => { clearTimeout(timer); reject(new BridgeError('ADDON_DISCONNECTED', `cannot reach the Blender bridge on ${this.host}:${this.port}: ${e.code || e.message}`, { errno: e.code })) })
    })
    socket.setNoDelay(true)
    socket.setEncoding('utf8')
    this.socket = socket
    this.buffer = ''
    socket.on('data', (chunk) => this._onData(chunk))
    socket.on('close', () => this._onClose())
    socket.on('error', (e) => { this.lastError = e.message })
    this.connects++
    const r = await this._send('hello', { token, client: this.client }, {})
    if (!r.ok) {
      socket.destroy()
      throw new BridgeError('PROTOCOL_ERROR', r.error?.message || 'hello refused', r.error)
    }
    this.hello = r.result
    return this.hello
  }

  _onData(chunk) {
    this.buffer += chunk
    let i
    while ((i = this.buffer.indexOf('\n')) >= 0) {
      const line = this.buffer.slice(0, i)
      this.buffer = this.buffer.slice(i + 1)
      if (!line.trim()) continue
      let msg
      try {
        msg = JSON.parse(line)
      } catch {
        this.lastError = 'bad frame from add-on'
        continue
      }
      const p = this.pending.get(msg.id)
      if (p) {
        this.pending.delete(msg.id)
        p.resolve(msg)
      }
    }
  }

  _onClose() {
    this.socket = null
    this.hello = null
    for (const [, p] of this.pending) p.resolve({ ok: false, transport: 'closed', operation_id: p.operationId,
      error: { code: 'ADDON_DISCONNECTED', message: 'connection to Blender closed while the request was in flight' } })
    this.pending.clear()
  }

  _send(op, params, { operationId, deadlineMs }) {
    const id = `r${++this.seq}`
    const msg = { v: 1, type: 'request', id, op, params: params || {} }
    if (operationId) msg.operation_id = operationId
    if (deadlineMs !== undefined && deadlineMs !== null) msg.deadline_ms = deadlineMs
    // The socket can close between connect() and this write: nothing was sent, so say so instead of throwing.
    if (!this.socket || this.socket.destroyed) return Promise.resolve({ ok: false, transport: 'connect', operation_id: operationId,
      error: { code: 'ADDON_DISCONNECTED', message: 'the connection to Blender closed before the request was sent; nothing ran' } })
    return new Promise((resolve) => {
      this.pending.set(id, { resolve, operationId })
      this.socket.write(JSON.stringify(msg) + '\n')
    })
  }

  /** One request. Resolves with the add-on's response object (ok / error / pending); never rejects for Blender-side
   *  errors. A transport failure resolves {ok:false, transport, error:{code:'ADDON_DISCONNECTED'}}. */
  async request(op, params = {}, { operationId, deadlineMs } = {}) {
    try {
      await this.connect()
    } catch (e) {
      return { ok: false, transport: 'connect', error: { code: e.code || 'ADDON_DISCONNECTED', message: e.message, details: e.details } }
    }
    const t0 = performance.now()
    const r = await this._send(op, params, { operationId, deadlineMs })
    r._ms = Math.round((performance.now() - t0) * 100) / 100
    return r
  }

  close() {
    if (this.socket) this.socket.destroy()
    this.socket = null
    this.hello = null
  }
}

/** Probe a TCP port quickly (diagnosis: is anything listening there?). */
export function probePort(port, host = '127.0.0.1', timeoutMs = 300) {
  return new Promise((resolve) => {
    const s = net.connect({ host, port })
    const done = (v) => { clearTimeout(t); s.destroy(); resolve(v) }
    const t = setTimeout(() => done(false), timeoutMs)
    s.once('connect', () => done(true))
    s.once('error', () => done(false))
  })
}
