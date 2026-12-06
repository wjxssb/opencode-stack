// The Reviewer's side of the host's role handoff (core session/handoff.ts): what the worker acts on, not the
// Reviewer's working notes. Its expanded view carries Thought and raw tool logs, 50 KB at the median, and all of that
// went into the worker's context on every round. The full text is still saved, and the TUI reads metadata.

const WORKER_TEXT_MAX_BYTES = 8 * 1024;
const LIST_MAX = 24;
const FINDING_MAX_CHARS = 400;

const bytes = (text) => Buffer.byteLength(text);

const clip = (text, limit) => {
  if (bytes(text) <= limit) return text;
  return Buffer.from(text).subarray(0, limit).toString("utf8").replace(/\uFFFD$/, "");
};

const indented = (text) => String(text).split("\n").map((line) => `  ${line}`);

const toolName = (tool) => String(tool?.name ?? tool?.tool ?? "tool").replace(/^\$\s*/, "");
const toolStatus = (tool) => tool?.status ?? tool?.state?.status;
const toolInput = (tool) => tool?.input ?? tool?.state?.input;

/** What the Reviewer opened: a path or URL per tool call, so the worker can follow the evidence behind a finding. */
function opened(tools) {
  const refs = new Map();
  for (const tool of Array.isArray(tools) ? tools : []) {
    const input = toolInput(tool);
    if (!input || typeof input !== "object") continue;
    const ref = [input.url, input.path, input.filePath, input.file, input.pattern].find(
      (value) => typeof value === "string" && value.length > 0,
    );
    if (!ref || refs.has(ref)) continue;
    refs.set(ref, { ref, via: toolName(tool), status: toolStatus(tool) });
  }
  return [...refs.values()].slice(0, LIST_MAX);
}

/**
 * The review as the worker reads it. The verdict and what to change always fit; anything cut stays in the saved file.
 *
 * @param {object} projection review projection (or the result metadata, which has the same fields)
 * @param {{file?: string, bytes?: number}} [full] where the complete expanded view was saved
 */
export function workerText(projection = {}, full = {}) {
  const tail = [];
  if (full.file) {
    tail.push("", `Full review (${full.bytes ?? "?"} bytes: Thought, checks, raw tool log): ${full.file}`);
    tail.push("Read it only if a finding needs more than this.");
  }
  const lines = [String(projection.title ?? "Review"), "", "Conclusion"];
  const phrases = { looks_good: "✓ Looks good", changes_requested: "✗ Changes requested", needs_context: "? Needs more context",
    max_iterations_reached: "■ Review limit reached: the open findings go to the user" };
  // v2: the findings and what closes the review, as the projection rendered them (open blockers first, so they fit).
  const structured = projection.structured ?? projection.projection?.structured ?? null;
  if (structured?.outcome && structured.outcome !== projection.verdict && phrases[structured.outcome]) lines.push(`  ${phrases[structured.outcome]}`);
  lines.push(`  ${phrases[projection.verdict] ?? "(no verdict)"}`);
  if (projection.reason) lines.push(...indented(projection.reason));
  if (structured?.text) lines.push(structured.text);
  if (projection.feedback) lines.push("", "Recommended changes", ...indented(projection.feedback));
  if (structured?.next) lines.push(structured.next);
  if (projection.completionState) {
    lines.push("", "Completion Gate", `  gate: ${projection.completionState} -> task status: ${projection.taskStatus ?? "INCOMPLETE"}`);
  }
  if (projection.stale === true) lines.push("", "Stale: the workspace changed during this review, or its freshness could not be verified.");
  const gaps = Array.isArray(projection.coverageGaps) ? projection.coverageGaps.filter(Boolean) : [];
  if (gaps.length > 0) lines.push("", "Coverage gaps", ...gaps.map((gap) => `  - ${gap}`));
  const sources = opened(projection.tools);
  if (sources.length > 0) lines.push("", "Opened", ...sources.map((item) => `  - ${item.via} ${item.ref}`));
  if (projection.reviewID) lines.push("", `Review ${projection.reviewID} · round ${projection.round ?? "?"}`);
  const body = lines.join("\n");
  const room = WORKER_TEXT_MAX_BYTES - bytes(tail.join("\n"));
  const shown = bytes(body) > room ? `${clip(body, room - 16)}\n[…shortened]` : body;
  return `${shown}${tail.join("\n")}`;
}

/** status per the role-handoff schema, from the review's completion gate and execution state. */
function statusOf(metadata) {
  const state = metadata.executionState ?? "completed";
  if (state === "cancelled") return "cancelled";
  if (state !== "completed") return "failed";
  if (metadata.verdict === "looks_good") return "completed";
  // At the review limit the next move is the user's, as it is when evidence is missing.
  if (metadata.outcome === "max_iterations_reached") return "blocked";
  return metadata.verdict === "needs_context" ? "blocked" : "partial";
}

/** Host-derived handoff for one review round: the same shape a subagent's run returns (schema role-handoff/v1). */
export function roleHandoff(metadata = {}, full = {}) {
  const tools = Array.isArray(metadata.tools) ? metadata.tools : [];
  const byTool = {};
  const failed = {};
  for (const tool of tools) {
    const name = toolName(tool);
    byTool[name] = (byTool[name] ?? 0) + 1;
    if (toolStatus(tool) === "error" || tool?.error || tool?.state?.error) failed[name] = (failed[name] ?? 0) + 1;
  }
  // v2: the open findings by id; a round without them (v1, or an answer that listed none) keeps the feedback's lines.
  const structured = Array.isArray(metadata.review_v2?.findings) ? metadata.review_v2.findings : null;
  const findings = structured && structured.length > 0
    ? structured.filter((finding) => finding.status === "open" || finding.status === "regressed").slice(0, LIST_MAX)
      .map((finding) => `${finding.id} [${finding.severity}, ${finding.status}] ${finding.title}${finding.where ? ` — ${finding.where}` : ""}`.slice(0, FINDING_MAX_CHARS))
    : typeof metadata.feedback === "string"
      ? metadata.feedback.split("\n").map((line) => line.trim()).filter(Boolean).slice(0, LIST_MAX).map((line) => line.slice(0, FINDING_MAX_CHARS))
      : [];
  const gaps = Array.isArray(metadata.coverageGaps) ? metadata.coverageGaps.filter(Boolean).slice(0, LIST_MAX) : [];
  const limit = metadata.outcome === "max_iterations_reached";
  const boundary = metadata.boundary ?? {};
  // Core takes tool metadata as JSON values only: a field a result does not carry is left out, never undefined.
  return jsonOnly({
    schema: "opencode.role-handoff/v1",
    role: "review",
    status: statusOf(metadata),
    goal: metadata.focus ?? metadata.why ?? "Review the worker's checkpoint",
    actions: { calls: tools.length, by_tool: byTool, failed },
    outcome: [metadata.outcome ?? metadata.verdict, metadata.reason].filter(Boolean).join(": "),
    ...(full.file ? { outcome_full: full.file } : {}),
    findings,
    blocking: limit ? ["the review limit is reached: the user decides how to proceed with the open findings", ...gaps]
      : metadata.verdict === "needs_context" ? [metadata.reason, ...gaps].filter(Boolean) : gaps,
    evidence: opened(tools).map((item) => ({
      state: item.status === "error" ? "FAILED" : "READ",
      via: item.via,
      ...(/^https?:/.test(item.ref) ? { url: item.ref } : { path: item.ref }),
    })),
    replay: {
      session: boundary.reviewerSessionID,
      review_id: metadata.reviewID ?? boundary.reviewID,
      round: metadata.round ?? boundary.round,
      git_head: boundary.gitHead,
    },
    ...(metadata.completionState ? { next_action: `gate ${metadata.completionState}: task status ${metadata.taskStatus ?? "INCOMPLETE"}` } : {}),
  });
}

/** A value as JSON has it: undefined members left out (Core: "Expected JSON value" for a reused result, 2026-11-12). */
function jsonOnly(value) {
  return JSON.parse(JSON.stringify(value));
}
