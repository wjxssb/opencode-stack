import { ACCEPTED_VERDICTS } from "./decision.js";

// Review execution state (R5.3.1).
//
// The mechanical execution outcome of a review request is a SEPARATE
// dimension from the Reviewer LLM's verdict (user directive 2026-09-11):
//
//   executionState            meaning
//   ------------------------  -------------------------------------------
//   "disabled"                Review was OFF; nothing ran, nothing was
//                             dispatched, no tokens were consumed.
//   "completed"               The Reviewer LLM ran to completion and
//                             returned a parseable verdict.
//   "timeout"                 The Reviewer run exceeded its time budget.
//   "error"                   Provider/transport/malformed-response
//                             failure; no valid verdict exists.
//   "cancelled"               The request was cancelled before completion
//                             (reserved; no cancellation path yet).
//
// `verdict` (looks_good | changes_requested | needs_context) is non-null
// ONLY when executionState === "completed". A disabled, timed-out, or
// failed execution MUST NOT masquerade as `needs_context`: that verdict is
// reserved for a Reviewer that actually ran, examined the material, and
// judged the evidence insufficient.

/** The closed set of mechanical execution states. */
export const EXECUTION_STATES = Object.freeze([
  "disabled",
  "completed",
  "timeout",
  "error",
  "cancelled",
]);

const STATE_SET = new Set(EXECUTION_STATES);

/**
 * Normalize a value to a valid execution state.
 *
 * @param {unknown} value
 * @returns {string | null} the canonical state, or null when invalid
 */
export function normalizeExecutionState(value) {
  return typeof value === "string" && STATE_SET.has(value) ? value : null;
}

/**
 * Derive the execution state from a legacy-shaped decision/result object
 * (tests, revived disks, older callers): `executionState` wins; then the
 * presence of a validated `verdict` implies "completed"; a `disabled` flag
 * implies "disabled".
 *
 * @param {object} decision
 * @returns {string}
 */
export function executionStateOf(decision) {
  if (decision && typeof decision === "object") {
    const explicit = normalizeExecutionState(decision.executionState);
    if (explicit) return explicit;
    if (decision.disabled === true) return "disabled";
    if (
      ACCEPTED_VERDICTS.has(decision.verdict)
    ) {
      return "completed";
    }
  }
  return "error";
}

/** True when a result carries a real Reviewer LLM verdict. */
export function hasVerdict(result) {
  return (
    executionStateOf(result) === "completed" &&
    ACCEPTED_VERDICTS.has(result?.verdict)
  );
}
