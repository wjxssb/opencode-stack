// Reviewer v3.4 (2026-11-12). The user, via the audit session: 「主要是review的显示ui，要审美，要高级优雅」. One object,
// `metadata.display` (schema 1), holds what a renderer needs for a review's one-line row and its details card. The
// field names are agreed with the Core session, which draws both. The title is short and human: no tier, no time, no
// internal words. Tier, reasoning, passes and budget go to the card's footer. Findings are one-line headlines with an
// optional detail paragraph.
import { normalizeLedger } from "./findings.js";
import { manualReview } from "./review-mode.js";
import { RISK_WORDS } from "./review-tier.js";

export const DISPLAY_SCHEMA = 1;
/** "waiting" (the reviewer asks the user) and "stale" (the code moved past a pass) are the renderer's own. */
export const DISPLAY_STATES = Object.freeze(["running", "passed", "changes_needed", "incomplete", "stopped_by_user", "not_run"]);
const HEADLINE = 90;
const DETAIL = 600;
const REASON = 160;
const FINDINGS = 10;
const ORDER = { blocker: 0, major: 1, minor: 2 };
const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const clean = (text) => (typeof text === "string" ? text.replace(/\s+/g, " ").trim() : "");
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** One line of at most `max` characters, cut at a word with an ellipsis when it is longer. */
export function cutLine(text, max) {
  const value = clean(text);
  if (value.length <= max) return value;
  const head = value.slice(0, max - 1);
  const at = head.lastIndexOf(" ");
  return `${(at >= max * 0.6 ? head.slice(0, at) : head).replace(/[\s,;:–—-]+$/, "")}…`;
}

/** The first sentence of a text when it has one of a useful length, as one line of at most `max` characters. */
export function oneLine(text, max = REASON) {
  const value = clean(text);
  if (!value) return "";
  const sentence = /^(.{12,}?[.!?。！？])(?:\s|$)/.exec(value);
  return cutLine(sentence ? sentence[1] : value, max);
}

/** A paragraph of at most `max` characters: line breaks between its parts kept, cut at a word. */
function paragraph(parts, max = DETAIL) {
  const text = parts.map(clean).filter(Boolean).join("\n\n");
  if (text.length <= max) return text;
  const head = text.slice(0, max - 1);
  const at = Math.max(head.lastIndexOf(" "), head.lastIndexOf("\n"));
  return `${(at >= max * 0.6 ? head.slice(0, at) : head).trimEnd()}…`;
}

/** A finding as a headline of one line and an optional detail: a long title keeps its first sentence or its words. */
export function headlineOf(finding = {}) {
  const title = clean(finding.title) || "(no title)";
  const body = [finding.text, finding.repro ? `Reproduce: ${finding.repro}` : ""];
  if (title.length <= HEADLINE) return { headline: title, detail: paragraph(body) };
  const sentence = /^(.{12,}?[.!?。！？])(?:\s|$)/.exec(title);
  if (sentence && sentence[1].length <= HEADLINE) return { headline: sentence[1], detail: paragraph([title.slice(sentence[1].length), ...body]) };
  return { headline: cutLine(title, HEADLINE), detail: paragraph([title, ...body]) };
}

const isOpen = (finding) => finding.status === "open" || finding.status === "regressed";

/** Open findings by severity; one the user accepted is not counted as open. */
export function displayCounts(ledger) {
  const counts = { blocker: 0, major: 0, minor: 0 };
  for (const finding of normalizeLedger(ledger).findings) if (isOpen(finding) && !finding.accepted) counts[finding.severity] += 1;
  return counts;
}

/** At most ten: the open ones by severity, then the ones the user accepted, then what this round fixed or withdrew. */
export function displayFindings(ledger, changed = []) {
  const ids = new Set((Array.isArray(changed) ? changed : []).map((change) => (isObject(change) ? change.id : change)));
  const all = normalizeLedger(ledger).findings;
  const bySeverity = (a, b) => (ORDER[a.severity] ?? 3) - (ORDER[b.severity] ?? 3);
  const open = all.filter((finding) => isOpen(finding) && !finding.accepted).sort(bySeverity);
  const accepted = all.filter((finding) => isOpen(finding) && finding.accepted);
  const closed = all.filter((finding) => !isOpen(finding) && ids.has(finding.id));
  // Core reads status open | fixed | withdrawn: a regression is open again, and an accepted one is open with the flag
  return [...open, ...accepted, ...closed].slice(0, FINDINGS).map((finding) => {
    const { headline, detail } = headlineOf(finding);
    return { id: finding.id, severity: finding.severity, status: isOpen(finding) ? "open" : finding.status, headline,
      ...(detail ? { detail } : {}), ...(finding.where ? { where: cutLine(finding.where, 120) } : {}),
      ...(finding.status === "regressed" ? { regressed: true } : {}), ...(finding.accepted ? { accepted: true } : {}) };
  });
}

/** The state a renderer draws, from what the round recorded. */
export function displayStateOf({ executionState, status, verdict, outcome, cause, notRun, gate } = {}) {
  if (status === "running" || executionState === "running" || executionState === "background") return "running";
  if (notRun || executionState === "manual-only" || executionState === "disabled") return "not_run";
  if (executionState === "cancelled") return cause === "cancelled-by-user" ? "stopped_by_user" : "incomplete";
  if (executionState === "timeout" || executionState === "error") return "incomplete";
  if (outcome === "partial" || outcome === "integrity_incomplete") return "incomplete";
  if (outcome === "max_iterations_reached" || verdict === "changes_requested") return "changes_needed";
  if (verdict === "looks_good" || verdict === "pass") return isObject(gate) && gate.state && gate.state !== "PASS" ? "incomplete" : "passed";
  return "incomplete";
}

// Why a round reached no verdict, said to the user in one line.
const UNFINISHED = Object.freeze({
  timeout: "It ran out of time before reaching a verdict.",
  "reviewer-capacity": "The reviewer ran out of room in its own conversation.",
  "context-error": "The reviewer ran out of room in its own conversation.",
  "review-budget-exhausted": "It used up its budget before reaching a verdict.",
  "output-budget-exhausted": "The reviewer's thinking used up its answer allowance.",
  "context-pack-too-large": "The material to review was too large to send.",
  "provider-error": "The model provider failed.",
  "reviewer-host-unavailable": "No reviewer session could be started.",
  "malformed-response": "The reviewer's answer had no readable verdict.",
  "reviewer-model-unavailable": "No reviewer model is available.",
  "reviewer-independence-unavailable": "No independent reviewer model is available.",
  "reviewer-error": "The reviewer failed.",
  cancelled: "It was cancelled before a verdict.",
});

// Core's row (agreed 2026-11-12): "Review incomplete · <cause>", "Review not run · <cause>": at most 40 characters, no codes.
const CAUSE_WORDS = Object.freeze({
  timeout: "ran out of time", "reviewer-capacity": "ran out of room", "context-error": "ran out of room",
  "review-budget-exhausted": "budget used up", "output-budget-exhausted": "thinking used the answer allowance",
  "context-pack-too-large": "material too large", "provider-error": "model provider failed", "reviewer-host-unavailable": "no reviewer session",
  "malformed-response": "no readable verdict", "reviewer-model-unavailable": "no reviewer model", "reviewer-independence-unavailable": "no independent model",
  "reviewer-error": "reviewer failed", cancelled: "cancelled",
  // not run
  "not-requested-by-user": "only on /review", "already-reviewed-for-this-request": "one round per /review", "review-off": "review is off",
  "round-limit": "round limit reached", "history-unreadable": "history unreadable", "handoff-missing": "handoff missing", "invalid-request": "invalid request",
});

/** The row's few words for an incomplete or not-run review (Core: at most 40 characters), else null. */
function causeWordsOf(state, { cause, notRun, outcome, verdict, notChecked, integrityState }) {
  if (state === "not_run") return CAUSE_WORDS[notRun] ?? "not run";
  // Core 5.55.4 reads the round limit of a changes_needed result here first (agreed 2026-11-13)
  if (state === "changes_needed") return outcome === "max_iterations_reached" ? "round limit reached" : null;
  if (state !== "incomplete") return null;
  if (outcome === "partial") return notChecked > 0 ? cutLine(`${plural(notChecked, "part")} not checked`, 40) : "partly checked";
  if (outcome === "integrity_incomplete") return integrityState === "cancelled" ? "second check stopped by you" : "second check not finished";
  if (verdict === "needs_context") return "needs more context";
  return CAUSE_WORDS[cause] ?? "no verdict";
}

/** An elapsed time as the TUI writes one: "26s", "5m 33s", "1h 2m". */
export function formatElapsed(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

/**
 * The one sentence of Core's row (the user picked option A, 2026-11-13): "Review passed", "Review needs 2 changes"
 * (open blockers and majors), "Review stopped", "Review incomplete · ran out of room", "Review not run · only on
 * /review", "Reviewing changes". The renderer composes its own from the same fields; this is the same words.
 */
export function sentenceOf(state, { counts = null, cause = null, reused = null, outcome = null } = {}) {
  const n = (counts?.blocker ?? 0) + (counts?.major ?? 0);
  const since = reused?.round ? ` · unchanged since round ${reused.round}` : "";
  switch (state) {
    case "running": return "Reviewing changes";
    case "passed": return `Review passed${since}`;
    case "changes_needed": return `Review needs ${n > 0 ? plural(n, "change") : "changes"}${outcome === "max_iterations_reached" ? " · round limit reached" : since}`;
    case "stopped_by_user": return "Review stopped";
    case "incomplete": return `Review incomplete${cause ? ` · ${cause}` : ""}`;
    case "not_run": return `Review not run${cause ? ` · ${cause}` : ""}`;
    default: return "Review";
  }
}

/**
 * The legacy line (metadata.title): Core 5.55.3 shows it only when it starts with "Review ·", and adds no time to an
 * ended review, so it keeps the plugin's "Review · …" line with the time a review that ran took.
 */
export function legacyTitle(display, title) {
  const base = typeof title === "string" && title ? title : "Review";
  const ran = isObject(display) && display.state !== "not_run" && display.state !== "running" && !display.footer?.reused;
  return ran && Number.isFinite(display.elapsedMs) && display.elapsedMs >= 1000 ? `${base} · ${formatElapsed(display.elapsedMs)}` : base;
}

/** The user's next step, in one line, or null when there is none. */
function nextOf(state, { open = 0, outcome = null, notRun = null } = {}) {
  const manual = manualReview();
  switch (state) {
    case "changes_needed":
      if (outcome === "max_iterations_reached") return "The round limit is reached: decide on the open findings.";
      return manual ? `Fix ${open ? `the ${plural(open, "open finding")}` : "what it found"}, then run /review again.`
        : `The agent fixes ${open ? `the ${plural(open, "open finding")}` : "what it found"} and asks again.`;
    case "incomplete":
      return outcome === "partial" ? "Run /review again to check the rest." : "Run /review to try again.";
    case "stopped_by_user":
      return "Run /review when you want it.";
    case "not_run":
      if (notRun === "not-requested-by-user") return "Type /review to run one.";
      if (notRun === "already-reviewed-for-this-request") return "Type /review again after the fixes.";
      if (notRun === "round-limit") return "Decide on the open findings, or type /review for one more round.";
      return null;
    default:
      return null;
  }
}

function reasonOf(state, input) {
  const { cause, outcome, reason, reused, notChecked, integrityState, notRunReason } = input;
  if (notRunReason) return oneLine(notRunReason);
  if (state === "running") return "";
  if (reused?.round) return `Nothing changed since round ${reused.round}, so its result stands.`;
  if (state === "stopped_by_user") return "You stopped it.";
  if (outcome === "partial") return `Its budget stopped it before ${notChecked === 1 ? "1 part was" : notChecked > 1 ? `${notChecked} parts were` : "some parts were"} checked.`;
  if (outcome === "integrity_incomplete") return integrityState === "cancelled" ? "You stopped the second check, so this is not a pass." : "The second check did not finish, so this is not a pass.";
  if (state === "incomplete" && UNFINISHED[cause]) return UNFINISHED[cause];
  return oneLine(reason) || (state === "incomplete" ? "It did not reach a verdict." : "");
}

const PHASE = Object.freeze({ blind: "first", integrity: "second", single: "single" });

/** The reviewer conversations of a round, first to last, and the one a renderer opens. */
function sessionsOf(input) {
  const listed = Array.isArray(input.passSessions) ? input.passSessions : Array.isArray(input.reviewerSessions) ? input.reviewerSessions : [];
  const sessions = listed.filter((entry) => isObject(entry) && typeof entry.sessionID === "string" && entry.sessionID)
    .map((entry) => ({ phase: PHASE[entry.phase] ?? "single", sessionID: entry.sessionID }));
  if (!sessions.length && typeof input.reviewerSessionID === "string" && input.reviewerSessionID) sessions.push({ phase: "single", sessionID: input.reviewerSessionID });
  return { sessions, open: sessions.at(-1)?.sessionID ?? null };
}

function footerOf(input) {
  const routing = isObject(input.routing) ? input.routing : {};
  const budget = isObject(input.budget) ? input.budget : {};
  const required = Array.isArray(routing.required) ? routing.required.filter((entry) => isObject(entry) && RISK_WORDS[entry.rule])
    .map((entry) => ({ rule: entry.rule, words: RISK_WORDS[entry.rule], ...(entry.detail ? { detail: cutLine(entry.detail, 120) } : {}) })) : [];
  const footer = {
    ...(typeof routing.tier === "string" ? { tier: routing.tier } : {}),
    ...(typeof input.reasoning?.variant === "string" ? { reasoning: input.reasoning.variant } : {}),
    ...(input.passes ? { passes: input.passes === "two-pass" ? "two" : "one" } : {}),
    ...(typeof input.model === "string" && input.model ? { model: input.model } : {}),
    ...(Number.isFinite(budget.taskTokens) ? { tokens: budget.taskTokens } : {}),
    ...(Number.isFinite(budget.modelCalls) ? { calls: budget.modelCalls } : {}),
    ...(required.length ? { required } : {}),
    ...(input.reused?.round ? { reused: { round: input.reused.round } } : {}),
  };
  return Object.keys(footer).length ? footer : null;
}

/**
 * The display object of a review result or of a refusal that ran nothing. `input` is the result as the gateway returns
 * it (with v2), or the metadata a refusal returns.
 */
export function buildDisplay(input = {}, { startedAt = null } = {}) {
  const v2 = isObject(input.v2) ? input.v2 : {};
  const cause = input.cause ?? input.notReviewed?.cause ?? null;
  const state = displayStateOf({ ...input, cause, outcome: input.outcome ?? v2.outcome ?? null });
  const ledger = v2.ledger ?? null;
  const counts = displayCounts(ledger);
  const open = counts.blocker + counts.major + counts.minor;
  const outcome = input.outcome ?? v2.outcome ?? null;
  const notChecked = Array.isArray(v2.notReviewed) ? v2.notReviewed.length : 0;
  const integrityState = isObject(v2.passes?.integrity) ? v2.passes.integrity.state : null;
  const { sessions, open: openSession } = sessionsOf({ passSessions: input.boundary?.passSessions, reviewerSessions: input.reviewerSessions,
    reviewerSessionID: input.boundary?.reviewerSessionID ?? input.reviewerSessionID });
  const footer = footerOf({ routing: input.routing, budget: v2.budget, reasoning: input.reasoning, passes: v2.passes?.mode ?? null, model: input.model, reused: input.reused });
  const findings = state === "not_run" ? [] : displayFindings(ledger, v2.changes);
  const next = nextOf(state, { open, outcome, notRun: input.notRun ?? null });
  const words = causeWordsOf(state, { cause, notRun: input.notRun ?? null, outcome, verdict: input.verdict, notChecked, integrityState });
  return {
    schema: DISPLAY_SCHEMA,
    state,
    ...(words ? { cause: words } : {}),
    title: sentenceOf(state, { counts, cause: words, reused: input.reused, outcome }),
    reason: reasonOf(state, { cause, outcome, reason: input.reason, reused: input.reused, notChecked, integrityState, notRunReason: input.notRunReason }),
    next,
    counts,
    findings,
    ...(Number.isFinite(input.durationMs) ? { elapsedMs: Math.max(0, Math.round(input.durationMs)) } : {}),
    ...(Number.isFinite(startedAt) ? { startedAt } : {}),
    ...(Number.isSafeInteger(input.round) ? { round: input.round } : {}),
    open: openSession,
    sessions,
    ...(footer ? { footer } : {}),
  };
}

/** The display object of a round that is running: its line, when it started, and the conversation to open. */
export function runningDisplay({ startedAt = null, reviewerSessionID = null, tier = null, round = null, phase = "reviewing" } = {}) {
  return {
    // Core composes its own running row from `phase` ("Reviewing changes" and a muted word); `title` is the fallback
    schema: DISPLAY_SCHEMA, state: "running", phase: ["reviewing", "double-checking", "retrying"].includes(phase) ? phase : "reviewing",
    title: sentenceOf("running"), reason: "", next: null,
    counts: { blocker: 0, major: 0, minor: 0 }, findings: [],
    ...(Number.isFinite(startedAt) ? { startedAt } : {}), ...(Number.isSafeInteger(round) ? { round } : {}),
    open: typeof reviewerSessionID === "string" && reviewerSessionID ? reviewerSessionID : null,
    sessions: typeof reviewerSessionID === "string" && reviewerSessionID ? [{ phase: "single", sessionID: reviewerSessionID }] : [],
    ...(typeof tier === "string" ? { footer: { tier } } : {}),
  };
}

/**
 * The metadata of a result that ran no round (a refusal, a notice): its display, and its reason code moved from
 * `cause` to `notRun` so a renderer that adds a cause's words after the title adds none.
 */
export function notRunMetadata(metadata, { notRun, reason, title } = {}) {
  const { cause, ...rest } = isObject(metadata) ? metadata : {};
  const code = notRun ?? rest.notRun ?? cause ?? "not-run";
  const shown = { ...rest, notRun: code, ...(title ? { title } : {}) };
  shown.display = buildDisplay({ ...shown, notRunReason: reason ?? null });
  return shown;
}
