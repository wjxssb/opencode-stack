// Qualification is explicit per provider/model/variant. Missing identity,
// options or host capability always retains the original system projection.
export function usesRequestData(event, { contextDelivery, contextDataModels } = {}) {
  const model = event.model;
  return contextDelivery === 'request-data-v1' && Array.isArray(event.contextData)
    && typeof model?.providerID === 'string' && typeof model?.id === 'string'
    && typeof model?.variant === 'string' && model.variant.length > 0
    && Array.isArray(contextDataModels) && contextDataModels.some(ref =>
      ref?.providerID === model.providerID && ref?.id === model.id && ref?.variant === model.variant);
}

export function usesRuntimeContext(event, { contextDelivery } = {}) {
  return contextDelivery === 'runtime-context-v1' && event.runtimeContext?.version === 1
    && Array.isArray(event.runtimeContext.entries);
}

// 2026-12-04 (user: Trace context on demand): nothing is put into a request; the ledger keeps capturing and the
// model reads it only through its tools (trace_status, trace_find, trace_receipt, trace_reference).
export function onDemand({ contextDelivery } = {}) {
  return contextDelivery === 'on-demand';
}
