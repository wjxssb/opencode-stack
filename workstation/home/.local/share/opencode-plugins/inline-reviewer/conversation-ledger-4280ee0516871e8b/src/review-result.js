// A round's v2 result as text: what the worker acts on, what the user reads in the transcript, and what a later
// reader of the saved review finds. One rendering for all three, so they cannot say different things.

import { claimTally, findingLines, ledgerCounts, normalizeLedger } from "./findings.js";
import { independenceLine } from "./independence.js";
import { routingLines } from "./review-tier.js";
import { reasoningLine } from "./capability.js";
import { HAND_OVER, HOW_TO_CLOSE, loopLine, normalizeLoop } from "./review-loop.js";

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isOpen = (finding) => (finding.status === "open" || finding.status === "regressed") && !finding.accepted;

/** The typed end state of a round: the derived verdict, or max_iterations_reached when the loop ended at its limit. */
export function outcomeOf({ verdict, loop, integrityIncomplete = null }) {
  if (verdict && verdict !== "looks_good" && isObject(loop) && loop.state === "max_iterations_reached") return "max_iterations_reached";
  // Pass 1 found no blocker, but the pass that checks the worker's account against the record did not complete.
  // v3.2: a looks_good on what the reviewer reached before the round's budget stopped it, with parts it names unchecked.
  if (verdict === "looks_good" && integrityIncomplete?.kind === "partial") return "partial";
  if (verdict === "looks_good" && integrityIncomplete) return "integrity_incomplete";
  return verdict ?? null;
}

/** What the worker does after a round whose integrity pass did not complete. */
/** v3.2: what the worker does after a partial round. */
export const PARTIAL_NEXT = "Request review again: the next round starts with the parts listed under Not reviewed. If they cannot be reviewed, tell the user which parts are unreviewed; do not report them as reviewed.";
/** v3.3: after the user stopped the integrity pass themselves. */
export const INTEGRITY_STOPPED_NEXT = "The user stopped the integrity pass. Do not start the review again on your own: tell the user the work is not fully reviewed, and request review when they ask for it.";
export const INTEGRITY_INCOMPLETE_NEXT = "Request review again: the round is not a pass until its integrity pass completes. If it cannot complete, ask the user whether to accept the round as it stands; do not report the work as reviewed.";

export const OUTCOME_PHRASE = Object.freeze({
  looks_good: "✓ Looks good",
  changes_requested: "✗ Changes requested",
  needs_context: "? Needs more context",
  max_iterations_reached: "■ Review limit reached: the open findings go to the user",
  integrity_incomplete: "◌ Not a pass: pass 1 found no blocker, but the integrity pass did not complete, so the worker's own account was not checked against the record",
  partial: "◌ Not a pass yet: no problem in what the reviewer checked, but its budget stopped it before the parts listed under Not reviewed",
});

/**
 * The structured part of a review result as lines. `v2` is what the gateway attached to the result:
 * {outcome, reviewerVerdict, ledger, changes, claims, asked, notReviewed, notes, independence, loop, passes, budget}.
 */
export function v2Lines(v2, { detail = true } = {}) {
  if (!isObject(v2)) return [];
  const lines = [];
  const ledger = normalizeLedger(v2.ledger);
  const changed = new Map((Array.isArray(v2.changes) ? v2.changes : []).map((change) => [change.id, change]));
  const open = ledger.findings.filter(isOpen);
  const blockers = open.filter((finding) => finding.severity === "blocker");
  const others = open.filter((finding) => finding.severity !== "blocker");
  const closedNow = ledger.findings.filter((finding) => !isOpen(finding) && changed.has(finding.id));
  const counts = ledgerCounts(ledger);

  if (blockers.length > 0) {
    lines.push("", `Open blockers (${blockers.length}) — these fail the review`);
    for (const finding of blockers) lines.push(...findingLines(finding, { detail }).map((line) => `  ${line}`));
  }
  if (others.length > 0) {
    lines.push("", `Other open findings (${others.length}) — they do not fail the review`);
    for (const finding of others) lines.push(...findingLines(finding, { detail }).map((line) => `  ${line}`));
  }
  if (closedNow.length > 0) {
    lines.push("", `Closed in this round (${closedNow.length})`);
    for (const finding of closedNow) lines.push(...findingLines(finding, { detail: false }).map((line) => `  ${line}`));
  }
  if (ledger.findings.length > 0) {
    lines.push("", `Findings ledger: ${counts.open.blocker} open blocker(s), ${counts.open.major} open major, ${counts.open.minor} open minor, ${counts.fixed} fixed, ${counts.withdrawn} withdrawn, ${counts.accepted} accepted by the user`);
  }

  const claims = Array.isArray(v2.claims) ? v2.claims : [];
  if (claims.length > 0) {
    const tally = claimTally(claims);
    const asked = new Map((Array.isArray(v2.asked) ? v2.asked : []).map((claim) => [claim.id, claim]));
    lines.push("", `Claims: ${tally.confirmed} confirmed, ${tally.refuted} refuted, ${tally.unverified} unverified`);
    for (const claim of claims) {
      if (claim.status === "confirmed" && !detail) continue;
      const said = asked.get(claim.id)?.text;
      lines.push(`  ${claim.id} ${claim.status}${said ? `: ${said.length > 200 ? `${said.slice(0, 199)}…` : said}` : ""}${claim.receipt ? ` (receipt ${claim.receipt.slice(0, 20)}…)` : ""}`);
      for (const note of [claim.note, claim.host_note].filter(Boolean)) lines.push(`     ${note}`);
    }
    if (tally.unverified + tally.refuted > 0) lines.push("  A claim that is not confirmed is not part of what this review vouches for: do not report it as verified.");
  }

  const notReviewed = Array.isArray(v2.notReviewed) ? v2.notReviewed : [];
  if (notReviewed.length > 0) {
    lines.push("", `Not reviewed (${notReviewed.length}) — outside what this verdict covers`);
    for (const item of notReviewed) lines.push(`  - ${item}`);
  }

  // v3.2: the worker reads only what it acts on (which round of how many, a person's confirmation the change needs);
  // how the reviewer ran (tier and escalations, reasoning, passes, budget, independence) stays in the metadata and the
  // reviewer's own conversation (2026-11-12: "Review facts" put the reviewer's mechanics into the worker's turn).
  // A v2-mode round (no routing) keeps v2's "Review facts" as it was.
  if (!isObject(v2.routing)) {
    const legacy = [independenceLine(v2.independence), isObject(v2.loop) && normalizeLoop(v2.loop).state !== "idle" ? loopLine(v2.loop) : null,
      isObject(v2.passes) ? passesLine(v2.passes) : null, isObject(v2.budget) ? budgetLine(v2.budget) : null].filter(Boolean);
    if (legacy.length > 0) lines.push("", "Review facts", ...legacy.map((line) => `  ${line}`));
  } else {
    const facts = [isObject(v2.loop) && normalizeLoop(v2.loop).state !== "idle" ? loopLine(v2.loop) : null,
      v2.routing.touches_gate ? routingLines({ ...v2.routing, reasons: [], escalations: [] }).slice(1)[0] ?? null : null].filter(Boolean);
    if (facts.length > 0) lines.push("", ...facts);
  }

  const notes = Array.isArray(v2.notes) ? v2.notes : [];
  if (notes.length > 0 && detail) {
    lines.push("", "Host notes on the reviewer's answer");
    for (const note of notes) lines.push(`  - ${note}`);
  }
  return lines;
}

function passesLine(passes) {
  if (passes.mode !== "two-pass") return "passes: one pass over the whole material";
  const integrity = passes.integrity ?? {};
  return `passes: blind (${passes.blind?.verdict ?? "?"}, ${passes.blind?.seconds ?? "?"} s), then integrity ` +
    (integrity.state === "completed" ? `(${integrity.verdict ?? "?"}, ${Math.max(0, Math.round((integrity.seconds ?? 0) * 10) / 10)} s)` : `NOT COMPLETED (${integrity.state}${integrity.reason ? `: ${integrity.reason}` : ""}): the worker's own account was not checked against the record`);
}

function budgetLine(budget) {
  return `budget used: about ${budget.evidenceTokens ?? "?"} of ${budget.evidenceLimit ?? "?"} tokens of tool output in ${budget.toolResults ?? "?"} results; ${Math.round((budget.sandboxMs ?? 0) / 1000)} s of ${Math.round((budget.sandboxLimitMs ?? 0) / 1000)} s sandbox time${budget.refusedAfterLimit ? `; ${budget.refusedAfterLimit} call(s) refused after the limit` : ""}`;
}

/** What the worker does next, by the round's end state. */
export function nextActionLines(v2) {
  if (!isObject(v2)) return [];
  if (v2.outcome === "max_iterations_reached") return ["", "What to do now", `  ${HAND_OVER}`];
  if (v2.outcome === "changes_requested") {
    return ["", "What closes this review", `  Fix the open blockers above, then request review again: this review stays open until a round returns looks_good. ${HOW_TO_CLOSE}`];
  }
  if (v2.outcome === "needs_context") {
    return ["", "What closes this review", "  Supply the missing evidence named above and request review again. A needs_context result is not approval."];
  }
  if (v2.outcome === "partial") {
    return ["", "What closes this review", `  ${PARTIAL_NEXT}`];
  }
  if (v2.outcome === "integrity_incomplete") {
    return ["", "What closes this review", `  ${v2.passes?.integrity?.state === "cancelled" ? INTEGRITY_STOPPED_NEXT : INTEGRITY_INCOMPLETE_NEXT}`];
  }
  return [];
}

/** The round's v2 state in the form the worker's per-turn context carries (bounded; text clipped). */
export function lastReviewFindings(ledger, { max = 12 } = {}) {
  const findings = normalizeLedger(ledger).findings.filter(isOpen)
    .sort((a, b) => ["blocker", "major", "minor"].indexOf(a.severity) - ["blocker", "major", "minor"].indexOf(b.severity));
  return {
    open: findings.slice(0, max).map((finding) => ({ id: finding.id, severity: finding.severity, status: finding.status, title: finding.title.slice(0, 240),
      ...(finding.where ? { where: finding.where.slice(0, 200) } : {}) })),
    ...(findings.length > max ? { more: findings.length - max } : {}),
    counts: ledgerCounts(ledger),
  };
}

/**
 * The round's v2 result as the review tool's metadata carries it: bounded, so the host can deliver it (large
 * metadata once broke delivery of the whole tool result). The findings are the open ones and those this round
 * changed; the full ledger stays in the durable review record.
 */
export function compactV2(v2, { findingsMax = 40, notReviewedMax = 16 } = {}) {
  if (!isObject(v2)) return undefined;
  const ledger = normalizeLedger(v2.ledger);
  const changed = new Set((Array.isArray(v2.changes) ? v2.changes : []).map((change) => change.id));
  const loop = isObject(v2.loop) ? normalizeLoop(v2.loop) : null;
  const shown = ledger.findings.filter((finding) => isOpen(finding) || finding.accepted || changed.has(finding.id));
  return {
    schema: 2,
    outcome: v2.outcome ?? null,
    reviewer_verdict: v2.reviewerVerdict ?? null,
    findings: shown.slice(0, findingsMax).map((finding) => ({
      id: finding.id, severity: finding.severity, kind: finding.kind, status: finding.status, title: finding.title.slice(0, 240),
      ...(finding.where ? { where: finding.where.slice(0, 240) } : {}),
      ...(finding.evidence.length ? { evidence: finding.evidence.slice(0, 6) } : {}),
      ...(finding.repro ? { repro: finding.repro.slice(0, 400) } : {}),
      ...(finding.accepted ? { accepted_by_user: true } : {}),
    })),
    ...(shown.length > findingsMax ? { findings_more: shown.length - findingsMax } : {}),
    counts: ledgerCounts(ledger),
    claims: (Array.isArray(v2.claims) ? v2.claims : []).map((claim) => ({ id: claim.id, kind: claim.kind, status: claim.status, ...(claim.receipt ? { receipt: claim.receipt } : {}) })),
    not_reviewed: (Array.isArray(v2.notReviewed) ? v2.notReviewed : []).slice(0, notReviewedMax).map((item) => String(item).slice(0, 240)),
    independence: isObject(v2.independence) ? {
      level: v2.independence.level, reviewer: v2.independence.reviewer, worker: v2.independence.worker,
      same_family: v2.independence.same_family, same_model: v2.independence.same_model,
      selection: v2.independence.selection ?? null, context: v2.independence.context ?? null,
    } : null,
    loop: loop ? { state: loop.state, iteration: loop.iteration, max: loop.max } : null,
    passes: isObject(v2.passes) ? v2.passes : null,
    budget: isObject(v2.budget) ? v2.budget : null,
  };
}
