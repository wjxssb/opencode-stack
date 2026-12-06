// Which call of which run a Blender operation belongs to, so a step's scene diff maps to the journal row and the
// Trace span of the tool call that caused it.
//
// What Core gives a tool (measured 2026-11-12 on Core's source, execution/journal.ts and mcp/client.ts):
//   an MCP call      _meta.traceparent, a W3C trace context "00-<trace 32 hex>-<span 16 hex>-01"
//   a plugin tool    no traceparent: the host context carries sessionID, the call id and the message id only
// Core makes both ids from what a plugin tool does get:
//   step id  = "step_" + sha256(sessionID + "\0" + callID)[:24]        span id = the first 16 hex of that hash
//   trace id = sha256(run)[:32], run = the session's parent session for a subagent, else the session itself
// So for a plugin tool the span id is exact, and the trace id is exact for a session that is its own run. A subagent's
// run is its parent session, which a plugin is not told: there the derived trace id is the subagent session's own, and
// `source: "derived"` says the ids were computed here, not received.
import { createHash } from 'node:crypto'

const sha = (s) => createHash('sha256').update(s).digest('hex')
const TRACEPARENT = /^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$/

export function traceOf(ctx = {}) {
  const given = typeof ctx.traceparent === 'string' ? ctx.traceparent.trim().toLowerCase().match(TRACEPARENT) : null
  const ids = { call_id: ctx.callID || null, message_id: ctx.messageID || null }
  if (given) return { trace_id: given[1], span_id: given[2], ...ids, source: 'traceparent' }
  if (!ctx.sessionID || !ctx.callID) return ids.call_id || ids.message_id ? { ...ids, source: 'call' } : null
  const step = sha(`${ctx.sessionID}\0${ctx.callID}`).slice(0, 24)
  return { trace_id: sha(String(ctx.sessionID)).slice(0, 32), span_id: step.slice(0, 16), step_id: `step_${step}`, ...ids, source: 'derived' }
}
