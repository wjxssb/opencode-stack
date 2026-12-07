import net from "node:net"
import { randomUUID } from "node:crypto"
import { hostname } from "node:os"
import { readFileSync } from "node:fs"
import type { Command } from "./core/commands.ts"
import type { Runtime } from "./core/types.ts"
import { LineDecoder, PROTOCOL_VERSION, encode, type Frame, type Method, type Push, type Response } from "./protocol.ts"

export class KernelRequestError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly data?: Record<string, unknown>,
  ) {
    super(message)
  }
}

export interface ClientOptions {
  socketPath: string
  role: "driver" | "operator"
  driver?: string
  runtime?: Runtime
  /** Runtimes this driver can start sessions for. */
  spawns?: Runtime[]
  /** Keep reconnecting with backoff (drivers); operators fail fast. */
  reconnect?: boolean
  heartbeatMs?: number
  requestTimeoutMs?: number
  onPush?: (push: Push) => void
  /** Called after every (re)connect + hello, e.g. to re-register actors. */
  onReady?: (hello: Record<string, unknown>) => void | Promise<void>
  onState?: (state: "connected" | "disconnected") => void
}

/** Linux process start time (clock ticks since boot) guards against PID reuse. */
export function procStart(pid = process.pid): string {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8")
    return stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] ?? "0"
  } catch {
    return "0"
  }
}

/**
 * Bidirectional control-channel client. Requests are answered by id; kernel pushes
 * (outbox directives, event streams) arrive on the same socket at any time.
 */
export class KernelClient {
  private socket: net.Socket | null = null
  private nextId = 1
  private pending = new Map<number, { resolve: (v: unknown) => void; reject: (e: Error) => void; timer: ReturnType<typeof setTimeout> }>()
  private heartbeat: ReturnType<typeof setInterval> | null = null
  private closed = false
  private backoff = 250
  private ready: Promise<void> | null = null
  private connecting: Promise<void> | null = null
  private protocolReady = false
  connected = false

  constructor(readonly options: ClientOptions) {}

  start(): Promise<void> {
    this.closed = false
    return this.beginConnect()
  }

  private beginConnect(): Promise<void> {
    if (this.connecting) return this.connecting
    if (this.protocolReady) return Promise.resolve()
    const pending = this.connectLoop().finally(() => {
      if (this.connecting === pending) this.connecting = null
    })
    this.connecting = pending
    this.ready = pending
    return pending
  }

  private async connectLoop(): Promise<void> {
    for (;;) {
      if (this.closed) return
      try {
        await this.connectOnce()
        this.backoff = 250
        return
      } catch (err) {
        if (this.closed) return
        if (!this.options.reconnect) throw err
        await new Promise((r) => setTimeout(r, this.backoff))
        this.backoff = Math.min(this.backoff * 2, 5_000)
      }
    }
  }

  private connectOnce(): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      const socket = net.connect(this.options.socketPath)
      // Own the transport while connect is pending too. Otherwise a hot-reloaded
      // sidebar can close before the connect callback and leave an orphan client.
      this.socket = socket
      const decoder = new LineDecoder()
      let settled = false
      socket.setEncoding("utf8")
      socket.once("error", (err) => {
        if (!settled) {
          settled = true
          reject(err)
        }
      })
      socket.on("data", (chunk: string) => {
        decoder.push(chunk, (line) => this.onFrame(JSON.parse(line) as Frame, socket))
      })
      socket.on("close", () => {
        this.onClose(socket)
        // onReady may itself be awaiting an idempotent command. Release the
        // connection loop immediately so that command can use a new connection.
        if (!settled) {
          settled = true
          reject(new KernelRequestError("DISCONNECTED", "connection closed before registration completed"))
        }
      })
      socket.once("connect", async () => {
        if (this.closed || this.socket !== socket) { socket.destroy(); return }
        this.connected = true
        try {
          const hello = (await this.request("hello", {
            protocol: PROTOCOL_VERSION,
            role: this.options.role,
            driver: this.options.driver ?? `operator-${process.pid}`,
            runtime: this.options.runtime ?? "sim",
            pid: process.pid,
            procStart: procStart(),
            host: hostname(),
            spawns: this.options.spawns ?? [],
          })) as Record<string, unknown>
          if (this.closed || this.socket !== socket) throw new KernelRequestError("CLOSED", "kernel client was closed")
          this.protocolReady = true
          if (this.options.role === "driver") {
            // A lease can expire while the transport stays open (for example after
            // the host event loop pauses). Heartbeats alone do not reattach the
            // durable driver; observe its detach and repeat hello + onReady.
            await this.request("subscribe")
            const every = this.options.heartbeatMs ?? 5_000
            let pending = false
            this.heartbeat = setInterval(() => {
              if (pending || this.socket !== socket) return
              pending = true
              void this.request("heartbeat").catch(() => {
                // Fence an old timeout: it must never tear down a replacement.
                if (this.socket === socket) socket.destroy()
              }).finally(() => { pending = false })
            }, every)
          }
          this.options.onState?.("connected")
          if (this.closed || this.socket !== socket) throw new KernelRequestError("CLOSED", "kernel client was closed")
          await this.options.onReady?.(hello)
          if (this.socket !== socket || !this.protocolReady) throw new KernelRequestError("DISCONNECTED", "connection closed during driver registration")
          settled = true
          resolve()
        } catch (err) {
          settled = true
          socket.destroy()
          reject(err as Error)
        }
      })
    })
  }

  private onClose(socket: net.Socket) {
    if (this.socket !== socket) return
    this.socket = null
    this.connected = false
    this.protocolReady = false
    if (this.heartbeat) clearInterval(this.heartbeat)
    this.heartbeat = null
    for (const [, p] of this.pending) {
      clearTimeout(p.timer)
      p.reject(new KernelRequestError("DISCONNECTED", "kernel connection closed"))
    }
    this.pending.clear()
    this.options.onState?.("disconnected")
    if (!this.closed && this.options.reconnect) void this.beginConnect().catch(() => {})
  }

  private onFrame(frame: Frame, socket: net.Socket) {
    if (this.socket !== socket) return
    if ("push" in frame) {
      if (this.options.role === "driver" && frame.push === "events" && frame.events.some((event: any) =>
        event?.type === "driver.detached" && event.driver === (this.options.driver ?? `operator-${process.pid}`))) socket.destroy()
      this.options.onPush?.(frame)
      return
    }
    if (!("ok" in frame)) return
    const res = frame as Response
    const p = this.pending.get(res.id)
    if (!p) return
    this.pending.delete(res.id)
    clearTimeout(p.timer)
    if (res.ok) p.resolve(res.result)
    else p.reject(new KernelRequestError(res.error?.code ?? "ERROR", res.error?.message ?? "error", res.error?.data))
  }

  request(method: Method, params?: unknown): Promise<unknown> {
    const socket = this.socket
    if (!socket) return Promise.reject(new KernelRequestError("DISCONNECTED", "not connected to the kernel"))
    const id = this.nextId++
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new KernelRequestError("TIMEOUT", `${method} timed out`))
      }, this.options.requestTimeoutMs ?? 15_000)
      this.pending.set(id, { resolve, reject, timer })
      socket.write(encode({ id, method, params }))
    })
  }

  /** Wait for the current connection attempt (drivers reconnect in the background). */
  async whenReady() {
    await this.ready
  }

  async command(cmd: Command, commandId = `op1:${randomUUID()}`) {
    if (typeof commandId !== "string" || commandId.length === 0 || commandId.length > 512)
      throw new KernelRequestError("BAD_COMMAND_ID", "command identity must be a nonempty string of at most 512 characters")
    // Capture the wire value once. Caller mutation during a reconnect must never
    // change the admitted operation. Optional undefined fields retain wire semantics.
    const params: { cmd: Command; commandId: string } = JSON.parse(JSON.stringify({ cmd, commandId }))
    const timeout = this.options.requestTimeoutMs ?? 15_000
    let failure: KernelRequestError | undefined
    let transmitted = false
    let uncertain = false
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        if (this.closed) throw new KernelRequestError("CLOSED", "kernel client was closed")
        if (!this.protocolReady) {
          void this.beginConnect().catch(() => {})
          const deadline = performance.now() + timeout
          while (!this.protocolReady && !this.closed && performance.now() < deadline)
            await new Promise<void>((resolve) => setTimeout(resolve, Math.min(25, Math.max(1, deadline - performance.now()))))
          if (this.closed) throw new KernelRequestError("CLOSED", "kernel client was closed")
          if (!this.protocolReady) throw new KernelRequestError("DISCONNECTED", "kernel did not reconnect before command deadline")
        }
        transmitted = true
        return await this.request("command", params) as Record<string, any>
      } catch (error) {
        if (!(error instanceof KernelRequestError)) throw error
        uncertain ||= transmitted && (error.code === "DISCONNECTED" || error.code === "TIMEOUT")
        failure = new KernelRequestError(error.code, error.message, { ...error.data, commandId, outcome_unknown: uncertain })
        if (error.code !== "DISCONNECTED" && error.code !== "TIMEOUT") throw failure
      }
    }
    throw failure!
  }

  query(params: Record<string, unknown>) {
    return this.request("query", params)
  }

  close() {
    this.closed = true
    this.connected = false
    this.protocolReady = false
    if (this.heartbeat) clearInterval(this.heartbeat)
    this.socket?.destroy()
  }
}
