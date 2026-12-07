// Wire protocol: newline-delimited JSON over a Unix socket. Both directions are
// live for the whole connection: requests/responses plus kernel pushes.
import { homedir } from "node:os"
import { join } from "node:path"
import type { Command } from "./core/commands.ts"
import type { ExecutionWait, Message, OutboxItem, Runtime } from "./core/types.ts"

export const PROTOCOL_VERSION = 1

export type Method =
  | "hello"
  | "heartbeat"
  | "command"
  | "progress"
  | "probe_result"
  | "query"
  | "subscribe"
  | "canonical.command"
  | "canonical.query"

export interface HelloParams {
  protocol: number
  role: "driver" | "operator"
  driver: string
  runtime: Runtime
  pid: number
  procStart: string
  host: string
  /** Runtimes this driver can start sessions for. */
  spawns?: Runtime[]
}

export interface ProgressEvent {
  actor: string
  kind: "progress" | "tool.start" | "tool.end" | "external.start" | "external.end" | "execution.snapshot"
  /** Reconciliation never refreshes lastProgressAt or extends an existing deadline. */
  executions?: ExecutionWait[]
  pendingPrompts?: string[]
}

export type QueryParams =
  | { what: "status"; actor?: string; scope?: "tree" | "global" }
  | { what: "actor"; actor: string }
  | { what: "events"; limit?: number; type?: string }
  | { what: "claim_check"; actor: string; path: string }
  | { what: "inbox"; actor: string; limit?: number }
  | { what: "sent"; actor: string; limit?: number }
  | { what: "graph" }
  | { what: "reattach"; runtime: string; host: string }

export interface Request {
  id: number
  method: Method
  params?: unknown
}

export interface Response {
  id: number
  ok: boolean
  result?: unknown
  error?: { code: string; message: string; data?: Record<string, unknown> }
}

export type Push =
  | { push: "outbox"; item: OutboxItem; message: Message | null }
  | { push: "events"; events: unknown[]; revision: number }

export type Frame = Request | Response | Push

export interface CommandParams {
  commandId?: string
  cmd: Command
}

export function paths(env: Record<string, string | undefined> = process.env) {
  const runtimeDir = env.XDG_RUNTIME_DIR ?? join("/tmp", `cwk-${process.getuid?.() ?? "user"}`)
  const stateDir = env.CWK_STATE_DIR ?? join(env.XDG_STATE_HOME ?? join(homedir(), ".local", "state"), "cwk")
  return {
    socket: env.CWK_SOCKET ?? join(runtimeDir, "cwk", "kernel.sock"),
    stateDir,
    ledger: join(stateDir, "ledger.sqlite3"),
    policy: env.CWK_POLICY ?? join(env.XDG_CONFIG_HOME ?? join(homedir(), ".config"), "cwk", "policy.json"),
  }
}

/** Incremental NDJSON decoder tolerant of partial chunks. */
export class LineDecoder {
  private buf = ""
  push(chunk: string, onLine: (line: string) => void) {
    this.buf += chunk
    let nl = this.buf.indexOf("\n")
    while (nl >= 0) {
      const line = this.buf.slice(0, nl).trim()
      this.buf = this.buf.slice(nl + 1)
      if (line) onLine(line)
      nl = this.buf.indexOf("\n")
    }
    if (this.buf.length > 16 * 1024 * 1024) throw new Error("frame exceeds 16 MiB")
  }
}

export function encode(frame: Frame): string {
  return `${JSON.stringify(frame)}\n`
}
