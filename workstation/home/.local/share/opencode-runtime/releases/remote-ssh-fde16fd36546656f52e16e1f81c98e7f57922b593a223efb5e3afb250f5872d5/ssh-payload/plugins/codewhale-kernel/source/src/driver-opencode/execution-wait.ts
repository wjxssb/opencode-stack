import type { ExecutionWait } from "../core/types.ts"

// Native shell defaults to 120 s; zero disables its command timeout. Supervisor
// uses 5 min / 30 min. An unbounded shell gets a fixed observation cap, clearly
// distinct from a process deadline, and is probed if silent after it expires.
export const SHELL_DEFAULT_MS = 120_000
export const SHELL_OBSERVATION_MS = 900_000
export const SUPERVISOR_DEFAULT_MS = 300_000
export const SUPERVISOR_MAX_MS = 1_800_000
export const EXECUTION_SETTLE_MS = 5_000
// SuperTask may drain a cancelled child after its waiter expires. This is only
// an observation allowance; it never changes the child's execution deadline.
export const SUPERTASK_DRAIN_MS = 30_000

export function executionWait(id: string, name: string, input: any, startedAt: number, metadata?: any): ExecutionWait | undefined {
  if (!Number.isFinite(startedAt) || startedAt <= 0) return
  const declared = metadata?.kernelWait
  const managedWait = name === "supervisor_wait" || name === "supertask_wait"
  const settle = EXECUTION_SETTLE_MS + (name === "supertask_wait" ? SUPERTASK_DRAIN_MS : 0)
  if (managedWait && declared?.version === 1 && declared.kind === name &&
      Number.isFinite(declared.startedAt) && declared.startedAt > 0 &&
      Number.isFinite(declared.deadline) && declared.deadline > declared.startedAt)
    return { id, name, startedAt: Math.min(startedAt, declared.startedAt),
      deadline: Math.min(declared.deadline, declared.startedAt + SUPERVISOR_MAX_MS) + settle, source: "runtime-budget" }
  if (managedWait) {
    const timeout = Number.isFinite(input?.timeout) && input.timeout > 0
      ? Math.min(Math.ceil(input.timeout), SUPERVISOR_MAX_MS) : SUPERVISOR_DEFAULT_MS
    return { id, name, startedAt, deadline: startedAt + timeout + settle, source: "tool-budget" }
  }
  if (name !== "shell" || input?.background === true) return
  const timeout = input?.timeout === undefined ? SHELL_DEFAULT_MS : input.timeout
  if (!Number.isFinite(timeout) || timeout < 0) return
  return { id, name, startedAt, deadline: startedAt + (timeout || SHELL_OBSERVATION_MS) + EXECUTION_SETTLE_MS,
    source: timeout === 0 ? "observation-cap" : "tool-budget" }
}

export interface ExecutionCall {
  id: string
  name: string
  input?: unknown
  startedAt?: number
  wait?: ExecutionWait
}

/** Restore only host-recorded running calls, anchored to time.ran, never reload time. */
export function executionCalls(sessionID: string, context: unknown): Map<string, ExecutionCall> {
  const result = new Map<string, ExecutionCall>()
  for (const message of Array.isArray(context) ? context : []) for (const part of Array.isArray(message?.content) ? message.content : []) {
    if (part?.type !== "tool" || part.state?.status !== "running" || typeof part.id !== "string") continue
    const name = part.name ?? part.tool ?? ""
    const startedAt = part.time?.ran
    const input = part.state.input
    result.set(part.id, { id: part.id, name, input, startedAt,
      wait: executionWait(`${sessionID}:${part.id}`, name, input, startedAt, part.state.metadata) })
  }
  return result
}
