// Reviewer host-session lifecycle (P5).
//
// The durable ReviewerSession owns campaign continuity. The OpenCode/model
// conversation is replaceable transport. This module contains the narrow,
// testable lifecycle math and failure classification. It performs no I/O and
// never changes model routing.

export const HOST_LIFECYCLE_VERSION = 1;
export const HOST_ROTATION_REASONS = Object.freeze([
  // v2: every review round starts in a new host conversation, and so does its integrity pass
  "fresh-round",
  "fresh-pass",
  "context-pressure",
  "provider-context-overflow-recovery",
  "missing-host-session",
  "corrupt-host-session",
  "manual-reset",
]);
export const HOST_ROTATION_OUTCOMES = Object.freeze(["bound", "orphaned", "failed"]);
export const HOST_ROTATION_HISTORY_LIMIT = 20;
export const HOST_CHARS_PER_TOKEN = 4;
export const HOST_SOFT_PRESSURE_RATIO = 0.8;
export const HOST_MAX_SAFETY_MARGIN_TOKENS = 8192;
export const HOST_MIN_SAFETY_MARGIN_TOKENS = 1024;
export const HOST_SAFETY_MARGIN_RATIO = 0.02;

function isFiniteNonNegativeInteger(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

function cleanString(value) {
  return typeof value === "string" && value.length > 0 ? value : null;
}

export function parseHostModelRef(model) {
  if (typeof model !== "string" || model.length === 0) return null;
  const withoutVariant = model.includes("#") ? model.slice(0, model.indexOf("#")) : model;
  const slash = withoutVariant.indexOf("/");
  if (slash <= 0 || slash === withoutVariant.length - 1) return null;
  const providerID = withoutVariant.slice(0, slash);
  const id = withoutVariant.slice(slash + 1);
  if (!providerID || !id) return null;
  return { providerID, id };
}

export function findHostModelLimit(models, model) {
  const ref = typeof model === "object" && model !== null
    ? { providerID: model.providerID ?? model.providerId, id: model.id ?? model.modelID }
    : parseHostModelRef(model);
  if (!ref || !Array.isArray(models)) return null;
  const match = models.find(entry =>
    entry && typeof entry === "object" &&
    entry.providerID === ref.providerID &&
    entry.id === ref.id &&
    entry.limit && typeof entry.limit === "object");
  if (!match) return null;
  const context = Number.isSafeInteger(match.limit.context) && match.limit.context > 0
    ? match.limit.context
    : null;
  const output = Number.isSafeInteger(match.limit.output) && match.limit.output > 0
    ? match.limit.output
    : null;
  if (context === null) return null;
  return { context, output, source: "model-metadata" };
}

/** The inputs the host's catalog declares for a model ("text", "image", "pdf", "audio", "video"), or null when it does not say. */
export function findHostModelInputs(models, model) {
  const ref = typeof model === "object" && model !== null
    ? { providerID: model.providerID ?? model.providerId, id: model.id ?? model.modelID }
    : parseHostModelRef(model);
  if (!ref || !Array.isArray(models)) return null;
  const match = models.find(entry => entry && typeof entry === "object" && entry.providerID === ref.providerID && entry.id === ref.id);
  const inputs = match?.capabilities?.input;
  return Array.isArray(inputs) && inputs.every(input => typeof input === "string") ? inputs : null;
}

export function estimateTokensFromChars(chars, { charsPerToken = HOST_CHARS_PER_TOKEN } = {}) {
  const count = Number.isFinite(chars) && chars > 0 ? Math.ceil(chars) : 0;
  const ratio = Number.isFinite(charsPerToken) && charsPerToken > 0 ? charsPerToken : HOST_CHARS_PER_TOKEN;
  return Math.ceil(count / ratio);
}

export function defaultSafetyMarginTokens(contextLimitTokens) {
  if (!isFiniteNonNegativeInteger(contextLimitTokens) || contextLimitTokens === 0) return null;
  const scaled = Math.floor(contextLimitTokens * HOST_SAFETY_MARGIN_RATIO);
  return Math.min(HOST_MAX_SAFETY_MARGIN_TOKENS, Math.max(HOST_MIN_SAFETY_MARGIN_TOKENS, scaled));
}

export function assessHostPressure({
  contextLimitTokens = null,
  currentUsedTokens = null,
  nextPromptChars = 0,
  reservedOutputTokens = 0,
  safetyMarginTokens = null,
  softRatio = HOST_SOFT_PRESSURE_RATIO,
  charsPerToken = HOST_CHARS_PER_TOKEN,
} = {}) {
  const limit = isFiniteNonNegativeInteger(contextLimitTokens) ? contextLimitTokens : null;
  const used = isFiniteNonNegativeInteger(currentUsedTokens) ? currentUsedTokens : null;
  const reserved = isFiniteNonNegativeInteger(reservedOutputTokens) ? reservedOutputTokens : 0;
  const chars = Number.isFinite(nextPromptChars) && nextPromptChars > 0 ? Math.ceil(nextPromptChars) : 0;
  const estimatedNext = estimateTokensFromChars(chars, { charsPerToken });
  const safety = isFiniteNonNegativeInteger(safetyMarginTokens)
    ? safetyMarginTokens
    : defaultSafetyMarginTokens(limit ?? 0);

  if (limit === null || used === null || safety === null) {
    return {
      pressure: "unknown",
      recommendation: "unknown",
      contextLimitTokens: limit,
      currentUsedTokens: used,
      nextPromptChars: chars,
      estimatedNextTokens: estimatedNext,
      reservedOutputTokens: reserved,
      safetyMarginTokens: safety,
      projectedUsageTokens: null,
      softThresholdTokens: null,
    };
  }

  const projected = used + estimatedNext + reserved + safety;
  const ratio = Number.isFinite(softRatio) && softRatio > 0 && softRatio < 1 ? softRatio : HOST_SOFT_PRESSURE_RATIO;
  const soft = Math.floor(limit * ratio);
  const pressure = projected >= limit ? "critical" : projected >= soft ? "high" : "ok";
  return {
    pressure,
    recommendation: pressure === "ok" ? "reuse" : "rotate",
    contextLimitTokens: limit,
    currentUsedTokens: used,
    nextPromptChars: chars,
    estimatedNextTokens: estimatedNext,
    reservedOutputTokens: reserved,
    safetyMarginTokens: safety,
    projectedUsageTokens: projected,
    softThresholdTokens: soft,
  };
}

function failureText(value) {
  if (value instanceof Error) return `${value.name}: ${value.message}`;
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

// Core's own context failures, by their typed error (core/src/session/runner/llm.ts, session/compaction.ts): the
// request did not fit and context maintenance could not make it fit. Round 11 of ses_e3ba388 ended on
// compaction.acp-exhausted after 18 minutes and neither guard here recognised it, so nothing rotated or retried.
// The type is Core's, carried as a JSON key in the host error projection ({"type":"error","error":{"type":...}}),
// so prose that merely mentions one does not count.
export const CONTEXT_ERROR_TYPES = Object.freeze([
  "compaction.acp-exhausted",
  "compaction.acp-no-commit",
  "compaction.acp-unavailable",
  "compaction.acp-unfoldable",
  "compaction.failed",
]);
const CONTEXT_ERROR_TYPE = /"type"\s*:\s*"(compaction\.(?:acp-exhausted|acp-no-commit|acp-unavailable|acp-unfoldable|failed))"/;

/** The context failure a host error names: one of CONTEXT_ERROR_TYPES, "provider-overflow", or null. */
export function contextErrorOf(text) {
  const value = failureText(text);
  const typed = CONTEXT_ERROR_TYPE.exec(value);
  if (typed) return typed[1];
  return isProviderOverflowText(value) ? "provider-overflow" : null;
}

export function isContextOverflowText(text) {
  return contextErrorOf(text) !== null;
}

function isProviderOverflowText(text) {
  const value = failureText(text).toLowerCase();
  if (value.length === 0) return false;
  if (/status"?\s*:\s*"?429"?/.test(value)) return false;
  if (/rate.?limit|quota|usage limit exceeded/.test(value)) return false;
  if (/status"?\s*:\s*"?40[13]"?/.test(value)) return false;
  if (/forbidden|unauthorized|auth/.test(value)) return false;
  if (/status"?\s*:\s*"?500"?/.test(value)) return false;
  if (/internal (server )?error|bad gateway|service unavailable|gateway timeout/.test(value)) return false;
  if (/timed out|etimeout|etimedout|aborted|cancelled|canceled/.test(value)) return false;
  if (/context_length_exceeded|context-length-exceeded/.test(value)) return true;
  if (/maximum context (length|window)/.test(value)) {
    return /input_?tokens|prompt contains|reduce the length|too long|exceed|maximum/.test(value);
  }
  if (/prompt contains at least \d+ input tokens/.test(value)) return true;
  if (/provider\.invalid-request/.test(value)) {
    return /context|input_?tokens|maximum|too long|reduce the length/.test(value);
  }
  return false;
}

export function decideHostFailureAction({ executionState = null, cause = null, reason = null, alreadyRotated = false } = {}) {
  if (executionState === "timeout" || executionState === "cancelled") {
    return { action: "no-rotation", failureClass: executionState };
  }
  const text = failureText(reason ?? cause ?? "");
  const contextError = contextErrorOf(text);
  if (!contextError) {
    return { action: "no-rotation", failureClass: "non-context-provider-or-transport-error" };
  }
  if (alreadyRotated === true) {
    return { action: "fail", code: "REVIEW_CONTEXT_PACK_TOO_LARGE", failureClass: "single-review-pack-too-large" };
  }
  return {
    action: "rotate-and-retry",
    failureClass: contextError === "provider-overflow" ? "host-session-accumulation-or-pack-too-large" : `core-context-maintenance:${contextError}`,
  };
}

export function normalizeHostUsageAnchor(value) {
  if (!value || typeof value !== "object") return null;
  const inputTokens = isFiniteNonNegativeInteger(value.inputTokens) ? value.inputTokens : null;
  if (inputTokens === null) return null;
  return {
    inputTokens,
    at: cleanString(value.at) ?? new Date().toISOString(),
    source: cleanString(value.source) ?? "provider-cumulative",
  };
}

export function normalizeHostPressure(value) {
  if (!value || typeof value !== "object") return null;
  return {
    pressure: cleanString(value.pressure),
    recommendation: cleanString(value.recommendation),
    contextLimitTokens: isFiniteNonNegativeInteger(value.contextLimitTokens) ? value.contextLimitTokens : null,
    currentUsedTokens: isFiniteNonNegativeInteger(value.currentUsedTokens) ? value.currentUsedTokens : null,
    nextPromptChars: isFiniteNonNegativeInteger(value.nextPromptChars) ? value.nextPromptChars : 0,
    estimatedNextTokens: isFiniteNonNegativeInteger(value.estimatedNextTokens) ? value.estimatedNextTokens : 0,
    reservedOutputTokens: isFiniteNonNegativeInteger(value.reservedOutputTokens) ? value.reservedOutputTokens : 0,
    safetyMarginTokens: isFiniteNonNegativeInteger(value.safetyMarginTokens) ? value.safetyMarginTokens : null,
    projectedUsageTokens: isFiniteNonNegativeInteger(value.projectedUsageTokens) ? value.projectedUsageTokens : null,
    softThresholdTokens: isFiniteNonNegativeInteger(value.softThresholdTokens) ? value.softThresholdTokens : null,
    usageBasis: cleanString(value.usageBasis),
    limitSource: cleanString(value.limitSource),
    at: cleanString(value.at) ?? new Date().toISOString(),
  };
}

export function normalizeHostRotation(value) {
  if (!value || typeof value !== "object") return null;
  if (!HOST_ROTATION_REASONS.includes(value.reason)) return null;
  const from = cleanString(value.from);
  const to = cleanString(value.to);
  if (!from || !to || from === to) return null;
  const outcome = HOST_ROTATION_OUTCOMES.includes(value.outcome) ? value.outcome : "bound";
  return {
    from,
    to,
    reason: value.reason,
    outcome,
    at: cleanString(value.at) ?? new Date().toISOString(),
    reviewID: cleanString(value.reviewID),
    round: Number.isSafeInteger(value.round) ? value.round : null,
    model: cleanString(value.model),
    modelSource: cleanString(value.modelSource),
    usageBefore: isFiniteNonNegativeInteger(value.usageBefore) ? value.usageBefore : null,
    projectedUsage: isFiniteNonNegativeInteger(value.projectedUsage) ? value.projectedUsage : null,
    contextLimit: isFiniteNonNegativeInteger(value.contextLimit) ? value.contextLimit : null,
  };
}

export function normalizeHostLifecycle(value) {
  const source = value && typeof value === "object" ? value : {};
  const generation = Number.isSafeInteger(source.generation) && source.generation > 0 ? source.generation : 1;
  const rotations = Array.isArray(source.rotations)
    ? source.rotations.map(normalizeHostRotation).filter(Boolean).slice(-HOST_ROTATION_HISTORY_LIMIT)
    : [];
  return {
    version: HOST_LIFECYCLE_VERSION,
    status: source.status === "superseded" ? "superseded" : "active",
    generation,
    usageAnchor: normalizeHostUsageAnchor(source.usageAnchor),
    lastPressure: normalizeHostPressure(source.lastPressure),
    rotations,
  };
}
