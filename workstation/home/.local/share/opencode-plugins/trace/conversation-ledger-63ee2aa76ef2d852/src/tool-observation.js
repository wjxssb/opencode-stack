// A host completion attests a returned call, never the success of the user's task.
// Only whole structured results supply business status; prose stays evidence.
const object = value => {
  if (typeof value === 'string' && value.length <= 2 * 1024 * 1024) {
    try { value = JSON.parse(value); } catch { return null; }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
};
const text = value => typeof value === 'string' && value.trim() ? value.trim().slice(0, 600) : null;
const incomplete = new Set(['partial', 'pending', 'running', 'queued', 'starting', 'unknown', 'verifying', 'unresolved', 'unsupported', 'not_proven', 'not_tested', 'unavailable']);
const failed = new Set(['denied', 'rejected', 'reverted', 'refuted', 'needs_human', 'failed', 'failure', 'error', 'timeout', 'timed_out', 'cancelled', 'canceled', 'killed']);

export function toolObservation(event) {
  const receipt = event.result?.metadata?.operation_feedback ?? event.error?.metadata?.operation_feedback;
  if (receipt?.schema === 1 && receipt.authority === 'host_observed_tool_report') return {
    ...receipt, authority: 'host_observed_tool_report', task_success: 'NOT_PROVEN',
    independent_corroboration: false,
  };
  const parts = Array.isArray(event.result?.content) ? event.result.content
    : typeof event.result?.content === 'string' ? [{ type: 'text', text: event.result.content }] : [];
  const joined = parts.filter(part => part?.type === 'text').map(part => part.text).join('\n');
  const value = object(event.result?.output) ?? object(joined) ?? object(event.error?.message)
    ?? object(event.error?.metadata?.mcp?.returned?.structured);
  const status = text(value?.operation_feedback?.state ?? value?.state ?? value?.status ?? value?.outcome?.status ?? value?.verdict ?? value?.assessment);
  const normalized = status?.toLowerCase();
  const reportedError = typeof value?.error === 'string' ? text(value.error)
    : text(value?.error?.message ?? value?.error?.code);
  const exit = value?.exit_code ?? value?.exitCode ?? value?.exit ?? event.result?.metadata?.exit;
  const failure = event.status === 'error' || event.error != null || value?.isError === true || value?.ok === false
    || reportedError != null || failed.has(normalized) || (typeof exit === 'number' && exit !== 0);
  const assessment = normalized === 'denied' ? 'NOT_EXECUTED' : normalized === 'partial' ? 'PARTIAL' : failure ? 'NOT_PROVEN'
    : incomplete.has(normalized) ? (normalized === 'partial' ? 'PARTIAL' : 'NOT_PROVEN') : 'CALL_COMPLETED';
  return {
    schema: 1, authority: 'tool_reported', host_status: event.status ?? 'unknown',
    reported_status: status, assessment,
    code: text(value?.code ?? value?.error?.code
      ?? (typeof value?.error === 'string' && /^[A-Z][A-Z0-9_]{1,100}$/.test(value.error) ? value.error : null)
      ?? event.error?.type),
    reason: text(value?.reason ?? value?.outcome?.reason ?? reportedError ?? event.error?.message)
      ?? (status ? `Tool reported ${status}.` : 'No structured task outcome was reported.'),
    task_success: 'NOT_PROVEN',
    ...(value?.historical_readback === true || event.result?.metadata?.mcp?.tool === 'evidence.get'
      ? { independent_corroboration: false } : {}),
  };
}

export function annotateToolResult(event) {
  const observation = toolObservation(event);
  if (event.result) event.result.metadata = { ...event.result.metadata, tool_observation: observation };
  if (event.error && typeof event.error === 'object') event.error.metadata = { ...event.error.metadata, tool_observation: observation };
  return observation;
}

export function outputValues(event) {
  if (event.input?.redacted === true && event.input?.reason === 'sensitive-file-payload') return [];
  const values = [];
  if (event.result?.output !== undefined) values.push(event.result.output);
  const content = event.result?.content;
  if (typeof content === 'string') values.push(content);
  for (const part of Array.isArray(content) ? content : []) if (part?.type === 'text' && typeof part.text === 'string') values.push(part.text);
  if (event.error !== undefined) values.push(event.error);
  return [...new Set(values.map(value => typeof value === 'string' ? value : JSON.stringify(value)))].filter(value => value !== undefined);
}

// A host-side reference is added after persistence. Same-object observation
// replay must hash the original fact again, without its own derived reference.
export function withoutEvidence(event) {
  const metadata = value => {
    if (value?.trace_evidence?.observer !== 'opencode-trace') return value;
    const { trace_evidence, ...original } = value;
    return original;
  };
  return { ...event,
    ...(event.result ? { result: { ...event.result, metadata: metadata(event.result.metadata) } } : {}),
    ...(event.error && typeof event.error === 'object' ? { error: { ...event.error, metadata: metadata(event.error.metadata) } } : {}),
  };
}
