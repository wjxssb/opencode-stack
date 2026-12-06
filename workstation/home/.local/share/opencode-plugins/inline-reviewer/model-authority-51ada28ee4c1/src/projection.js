// Review Projection (R3, reworked R5.3.1).
//
// The review's DISPLAY state is a separate dimension from tool execution
// status. The projection is the rendering model for the inline "Reviewing"
// block in the main transcript.
//
// R5.3.1 semantics: mechanical execution states never masquerade as LLM
// verdicts. The collapsed line and the expanded view are driven by
// `executionState`:
//
//   disabled  → "◆ Review disabled"                     (muted)
//   timeout   → "◆ Review timed out · <model> · <dur>"  (warning)
//   error     → "◆ Review unavailable · <model>"        (error)
//   cancelled → "◆ Review cancelled"                    (muted)
//   completed → "◆ Reviewing · <model> · <dur> <symbol>"
//
// The expanded view is human-first with three layers:
//   1. glance line (the collapsed header)
//   2. human review: Thought / Checked / Conclusion / Recommended changes
//   3. forensic evidence: ▸ Evidence / raw tool details (exact inputs and
//      outputs, round boundary, review ID, git HEAD, coverage gaps)
//
// The projection carries display data only. It never invents content:
// sections without real data are omitted; missing values render as explicit
// placeholders.

import {
  formatCheckedLines,
  normalizeToolInvocation,
} from "./tool-presentation.js";
import { executionStateOf } from "./execution-state.js";

/**
 * Format a millisecond duration as a short seconds string (one decimal).
 *
 * @param {number} [ms] duration in milliseconds
 * @returns {string} e.g. `1234` → `"1.2s"`, `500` → `"0.5s"`
 */
export function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "0.0s";
  return `${(ms / 1000).toFixed(1)}s`;
}

/**
 * Map a display verdict to its symbol. Mechanical execution states have no
 * verdict symbol (R5.3.1): they render dedicated state lines instead.
 *
 * @param {string} [verdict] `looks_good` | `changes_requested` | `needs_context`
 * @returns {string} `✓` | `✗` | `?` | `""`
 */
export function verdictSymbol(verdict) {
  switch (verdict) {
    case "looks_good":
      return "✓";
    case "changes_requested":
      return "✗";
    case "needs_context":
      return "?";
    default:
      return "";
  }
}

/** Human phrase for a completed verdict. */
export function verdictPhrase(verdict) {
  switch (verdict) {
    case "looks_good":
      return "Looks good";
    case "changes_requested":
      return "Changes requested";
    case "needs_context":
      return "Needs more context";
    default:
      return "";
  }
}

function modelRefOf(model) {
  return typeof model === "string" && model.length > 0 ? model : "unknown";
}

/**
 * Render the single-line collapsed header.
 *
 * @param {object} [input]
 * @param {string} [input.model] reviewer model ref for this round
 * @param {number} [input.durationMs] round duration in milliseconds
 * @param {string} [input.verdict] display verdict (`completed` only)
 * @param {boolean} [input.disabled] legacy flag: the request was served by
 *   the OFF switch (maps to executionState "disabled")
 * @param {string} [input.executionState] R5.3.1 mechanical execution state
 * @returns {string}
 */
export function formatCompactHeader({ model, durationMs, verdict, disabled, executionState } = {}) {
  const state =
    typeof executionState === "string" && executionState.length > 0
      ? executionState
      : disabled === true
        ? "disabled"
        : "completed";
  const duration = formatDuration(durationMs);
  switch (state) {
    case "disabled":
      return "Review · off";
    case "timeout":
      return "Review · timeout";
    case "error":
      return "Review · error";
    case "cancelled":
      return "Review · cancelled";
    default:
      return duration ? `Review · ${duration}` : "Review";
  }
}

function renderRawToolBlock(tools) {
  const lines = [];
  for (const entry of tools) {
    const invocation = normalizeToolInvocation(entry);
    const inputText =
      invocation.input === null || invocation.input === undefined
        ? "(not provided)"
        : typeof invocation.input === "string"
          ? invocation.input
          : safeJson(invocation.input);
    const cleanName = invocation.name.replace(/^\$\s*/, "");
    const header = `$ ${cleanName} · ${invocation.status}`;
    lines.push(header);
    lines.push(`  input: ${indentBlock(inputText)}`);
    if (invocation.error) lines.push(`  error: ${indentBlock(invocation.error)}`);
    if (invocation.output) lines.push(`  output: ${indentBlock(invocation.output)}`);
  }
  return lines;
}

function safeJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function indentBlock(text) {
  const value = String(text);
  if (value.includes("\n")) return `\n    ${value.split("\n").join("\n    ")}`;
  return value;
}

/**
 * Render the in-place expanded multi-line view of a review projection.
 *
 * Layer 2 (human review):
 *   Thought        — real reviewer reasoning, when the provider exposes it
 *   Checked        — mechanical human-readable tool lines
 *   Conclusion     — verdict phrase + the reviewer's own reason
 *   Recommended changes — the reviewer's feedback, verbatim
 * Layer 3 (forensic evidence):
 *   ▸ Evidence / raw tool details — exact inputs and outputs
 *   scope/refs — round boundary, review ID, git HEAD, drift, coverage gaps
 *
 * @param {object} projection output of {@link buildReviewProjection} (or a
 *   partial object with the same fields)
 * @returns {string}
 */
export function formatExpandedView(projection = {}) {
  const lines = [];

  const model = modelRefOf(projection.model);
  const state = executionStateOf(projection);
  const duration =
    typeof projection.duration === "string" && projection.duration.length > 0
      ? projection.duration
      : formatDuration(Number.isFinite(projection.durationMs) ? projection.durationMs : 0);
  const verdict =
    typeof projection.verdict === "string" && projection.verdict.length > 0 ? projection.verdict : null;
  const header =
    typeof projection.title === "string" && projection.title.length > 0
      ? projection.title
      : formatCompactHeader({
          model,
          durationMs: Number.isFinite(projection.durationMs) ? projection.durationMs : 0,
          verdict,
          executionState: state,
        });
  lines.push(header.replace(/^◆\s*/, "◆ "));

  if (state !== "completed") {
    // Mechanical states: one human sentence, no verdict theater.
    if (typeof projection.reason === "string" && projection.reason.length > 0) {
      lines.push("", projection.reason);
    }
    lines.push("", "▸ Evidence / raw details");
    lines.push(`  state: ${state}`);
    if (projection.cause) lines.push(`  cause: ${projection.cause}`);
    if (projection.reviewID) lines.push(`  reviewID: ${projection.reviewID}`);
    return lines.join("\n");
  }

  // --- Thought ------------------------------------------------------------
  if (typeof projection.reasoning === "string" && projection.reasoning.length > 0) {
    lines.push("", "Thought");
    for (const line of projection.reasoning.split("\n")) lines.push(`  ${line}`);
  }

  // --- Checked ------------------------------------------------------------
  const checked = formatCheckedLines(
    Array.isArray(projection.tools) ? projection.tools : [],
  );
  if (checked.length > 0) {
    lines.push("", "Checked");
    for (const line of checked) lines.push(`  ${line}`);
  }

  // --- Conclusion -----------------------------------------------------------
  lines.push("", "Conclusion");
  const phrase = verdictPhrase(verdict);
  const symbol = verdictSymbol(verdict);
  lines.push(`  ${symbol ? `${symbol} ` : ""}${phrase || "(no verdict)"}`.trimEnd());
  if (typeof projection.reason === "string" && projection.reason.length > 0) {
    for (const line of projection.reason.split("\n")) lines.push(`  ${line}`);
  }

  // --- Recommended changes ---------------------------------------------------
  if (typeof projection.feedback === "string" && projection.feedback.length > 0) {
    lines.push("", "Recommended changes");
    for (const line of projection.feedback.split("\n")) lines.push(`  ${line}`);
  }

  // --- Completion Gate --------------------------------------------------------
  if (projection.completionState) {
    lines.push("", "Completion Gate");
    lines.push(`  gate: ${projection.completionState} -> task status: ${projection.taskStatus ?? "INCOMPLETE"}`);
  }

  // --- Layer 3: forensic evidence --------------------------------------------
  lines.push("", "▸ Evidence / raw tool details");
  const round = Number.isFinite(projection.round) ? projection.round : 0;
  const reviewID =
    typeof projection.reviewID === "string" && projection.reviewID.length > 0 ? projection.reviewID : "(none)";
  const head =
    projection.boundary && typeof projection.boundary.gitHead === "string" && projection.boundary.gitHead.length > 0
      ? projection.boundary.gitHead
      : null;
  lines.push(`  Round ${round} · reviewID: ${reviewID} · commit: ${head ?? "(unresolved)"}`);
  if (projection.stale === true) {
    lines.push("  ⚠ workspace changed during review or freshness could not be verified (stale checkpoint)");
  }
  if (typeof projection.focus === "string" && projection.focus.length > 0) {
    lines.push(`  focus: ${projection.focus}`);
  }
  if (Array.isArray(projection.questions) && projection.questions.length > 0) {
    lines.push("  worker questions:");
    for (const question of projection.questions) lines.push(`  - ${question}`);
  }
  if (Array.isArray(projection.claims) && projection.claims.length > 0) {
    lines.push("  claims to verify:");
    for (const claim of projection.claims) lines.push(`  - ${claim}`);
  }
  const rawTools = Array.isArray(projection.tools) ? projection.tools : [];
  if (rawTools.length > 0) {
    for (const rawLine of renderRawToolBlock(rawTools)) lines.push(`  ${rawLine}`);
  }
  const gaps = Array.isArray(projection.coverageGaps)
    ? projection.coverageGaps.filter((g) => typeof g === "string" && g.length > 0)
    : [];
  if (gaps.length > 0) {
    lines.push("  Coverage gaps:");
    for (const gap of gaps) lines.push(`  - ${gap}`);
  }

  return lines.join("\n");
}

/**
 * Assemble the review projection object for one review round.
 *
 * The result carries everything the inline renderer needs — `title` (compact
 * header), `symbol`, `duration`, `expandedText` — plus the round metadata
 * (reviewID, round, model, executionState, verdict, reason, stale flag,
 * boundary) and the optional display extras (feedback, focus, reasoning,
 * tools, coverageGaps).
 *
 * R5.3.1: `executionState` drives the mechanical display states; `verdict`
 * is null unless the reviewer completed. The model recorded here is the one
 * this round actually executed with: later model hot-switches never
 * rewrite it.
 *
 * @param {object} [input]
 * @param {string | null} [input.reviewID] review ID for this round
 * @param {number} [input.round] review round number (0 = no round recorded,
 *   e.g. a disabled request)
 * @param {string | null} [input.model] reviewer model ref actually executed
 * @param {string} [input.executionState] disabled | completed | timeout |
 *   error | cancelled (derived when absent)
 * @param {string} [input.verdict] display verdict (completed only)
 * @param {string} [input.reason] reviewer reason
 * @param {string} [input.feedback] targeted advice for the worker
 * @param {number} [input.durationMs] round duration in milliseconds
 * @param {boolean} [input.stale] git HEAD drifted since the previous review
 * @param {object | null} [input.boundary] context-pack boundary snapshot
 * @param {string[] | string} [input.tools] investigation tool trace
 * @param {string} [input.reasoning] publicly exposed reviewer reasoning
 * @param {boolean} [input.disabled] legacy: the request was served by the
 *   OFF switch (equivalent to executionState "disabled")
 * @param {string} [input.focus] audit focus
 * @param {string[]} [input.coverageGaps] coverage gaps for this round
 * @returns {object} projection
 */
export function buildReviewProjection(input = {}) {
  const {
    reviewID = null,
    round = 1,
    model = null,
    executionState,
    verdict,
    reason = "",
    feedback,
    durationMs = 0,
    stale = false,
    boundary = null,
    tools,
    reasoning,
    disabled = false,
    focus,
    handoff,
    questions,
    claims,
    coverageGaps,
    timeline,
  } = input;

  const state = executionStateOf({
    executionState: normalizeState(executionState, disabled),
    disabled,
    verdict,
  });
  const isDisabled = state === "disabled";
  const modelRef = modelRefOf(model);
  const verdictRef =
    state === "completed" && typeof verdict === "string" && verdict.length > 0
      ? verdict
      : null;
  const symbol = verdictSymbol(verdictRef);

  const projection = {
    title: formatCompactHeader({
      model: modelRef,
      durationMs,
      verdict: verdictRef,
      executionState: state,
    }),
    executionState: state,
    symbol,
    duration: formatDuration(durationMs),
    reviewID: typeof reviewID === "string" && reviewID.length > 0 ? reviewID : null,
    round: round === null ? null : Number.isFinite(round) ? round : 0,
    model: modelRef,
    verdict: verdictRef,
    reason: typeof reason === "string" ? reason : "",
    stale: stale === true,
    disabled: isDisabled,
    boundary: boundary && typeof boundary === "object" && !Array.isArray(boundary) ? boundary : null,
  };
  if (input?.completionState) projection.completionState = input.completionState;
  if (input?.taskStatus) projection.taskStatus = input.taskStatus;
  if (typeof feedback === "string" && feedback.length > 0) projection.feedback = feedback;
  if (typeof focus === "string" && focus.length > 0) projection.focus = focus;
  // Forensic-only inputs (R5.3.2 §3): never rendered in the default layers,
  // surfaced through the Evidence/raw details view.
  if (typeof handoff === "string" && handoff.length > 0) projection.handoff = handoff;
  if (Array.isArray(questions)) {
    const cleanedQuestions = questions.filter((q) => typeof q === "string" && q.length > 0);
    if (cleanedQuestions.length > 0) projection.questions = cleanedQuestions;
  }
  if (Array.isArray(claims)) {
    const cleanedClaims = claims.filter((c) => typeof c === "string" && c.length > 0);
    if (cleanedClaims.length > 0) projection.claims = cleanedClaims;
  }
  if (typeof reasoning === "string" && reasoning.length > 0) projection.reasoning = reasoning;
  else if (Array.isArray(reasoning)) {
    const joined = reasoning.filter((r) => typeof r === "string" && r.length > 0).join("\n");
    if (joined.length > 0) projection.reasoning = joined;
  }
  if (Array.isArray(tools)) {
    const cleaned = tools.filter((t) => (typeof t === "string" && t.length > 0) || (t && typeof t === "object"));
    if (cleaned.length > 0) {
      projection.tools = cleaned;
      // Mechanical human-readable "Checked" lines (R5.3.1 §12): one source
      // of truth shared by the expanded text and the TUI renderer.
      const checked = formatCheckedLines(cleaned);
      if (checked.length > 0) projection.checkedLines = checked;
    }
  } else if (typeof tools === "string" && tools.length > 0) {
    projection.tools = tools;
  }
  if (Array.isArray(coverageGaps)) {
    const cleaned = coverageGaps.filter((g) => typeof g === "string" && g.length > 0);
    if (cleaned.length > 0) projection.coverageGaps = cleaned;
  }
  if (Array.isArray(input.timeline) && input.timeline.length > 0) {
    projection.timeline = input.timeline;
  }

  projection.expandedText = formatExpandedView(projection);
  return projection;
}

function normalizeState(executionState, disabled) {
  if (typeof executionState === "string" && executionState.length > 0) return executionState;
  return disabled === true ? "disabled" : undefined;
}
