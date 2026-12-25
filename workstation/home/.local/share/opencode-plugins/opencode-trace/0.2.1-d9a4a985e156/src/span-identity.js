// Which run and step of Core's execution journal a receipt is the evidence of (packages/core/src/execution/journal.ts).
// The journal names a step `step_` + the first 24 hex of sha256(session \0 call), its W3C span the first 16 hex of the same
// hash, and its trace the first 32 hex of sha256(parent session ?? session). Checked on the live journal 2026-11-10: 3,698 of
// 3,698 steps, 992 of 992 CodeMode inner calls' parent steps. A CodeMode inner call is journalled as call `<outer>#<index>`,
// but the tool hooks name only the outer call, so its own span is the host's when the event carries one (traceparent, stepID)
// and otherwise one Trace makes, unique to the call and parented to the execute step. `source` says which.
import { createHash } from 'node:crypto';

const sha = text => createHash('sha256').update(text).digest('hex');
const TRACEPARENT = /^00-([a-f0-9]{32})-([a-f0-9]{16})-[a-f0-9]{2}$/;
const STEP = /^step_[a-f0-9]{24}$/;
// CodeMode's execute dispatches inner calls under its own call id; subagent calls run in a session of their own.
export const CARRIER_TOOLS = Object.freeze(new Set(['execute']));

export const journalStep = (sessionID, callID) => `step_${sha(`${sessionID}\0${callID}`).slice(0, 24)}`;
export const journalSpan = (sessionID, callID) => sha(`${sessionID}\0${callID}`).slice(0, 16);
export const journalTrace = run => sha(run).slice(0, 32);

/**
 * The identity of one tool call. `run`: the journal's run session (the parent session, or this one), when known.
 * `carrier`: the call id of the execute this call runs inside, when it is a CodeMode inner call.
 */
export function spanIdentity(event, { run, carrier } = {}) {
  const sessionID = event?.sessionID, callID = event?.id;
  if (typeof sessionID !== 'string' || !sessionID || typeof callID !== 'string' || !callID) return undefined;
  const host = typeof event.traceparent === 'string' ? TRACEPARENT.exec(event.traceparent) : null;
  const parent = carrier ? { parent_span_id: journalSpan(sessionID, carrier), parent_step_id: journalStep(sessionID, carrier) } : {};
  const trace = host ? host[1] : typeof run === 'string' && run ? journalTrace(run) : undefined;
  if (host) return { ...(trace ? { trace_id: trace } : {}), span_id: host[2], ...(STEP.test(event.stepID ?? '') ? { step_id: event.stepID } : {}), ...parent, source: 'core_event' };
  if (carrier) {
    // Unique per call: the host's execution id is a fresh UUID for every dispatch, inner ones included.
    const unique = typeof event.executionID === 'string' && event.executionID ? event.executionID : `${event.tool ?? ''}\0${event.messageID ?? ''}`;
    return { ...(trace ? { trace_id: trace } : {}), span_id: sha(`opencode-trace/inner-span/v1\0${sessionID}\0${unique}`).slice(0, 16), ...parent, source: 'trace_minted' };
  }
  return { ...(trace ? { trace_id: trace } : {}), span_id: journalSpan(sessionID, callID), step_id: journalStep(sessionID, callID), source: 'journal_formula' };
}

/** The same identity once the run is known (it is looked up after the call was admitted). */
export const withRun = (identity, run) => identity && !identity.trace_id && typeof run === 'string' && run ? { trace_id: journalTrace(run), ...identity } : identity;
