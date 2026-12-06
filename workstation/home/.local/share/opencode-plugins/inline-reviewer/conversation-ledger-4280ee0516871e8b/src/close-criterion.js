// The review obligation as a stated criterion of Core's close check (Core 5.55, item C6; the interface agreed with the
// Core session on 2026-11-11).
//
// Until now the obligation reached the worker only as advisory context, and Core's close check never read it: in
// ses_e3ba388 a round failed, the obligation stayed incomplete, and the worker closed five requests all the same.
// Where Core offers ctx.execution.criterion, the plugin states the obligation there and Core holds `done` on it:
//
//   open       a round is in flight, asked for changes, ran out of rounds, or reached no verdict (NOT REVIEWED)
//   satisfied  a round passed, with its evidence {kind:"review", reviewID, round, verdict, mark}, where mark is
//              Core's own opaque mark of the session's newest step that may have changed something, read when the
//              round's packet was frozen: Core treats the criterion as open again ("stale") when a later such step
//              exists. Or the user accepted the open findings in their own message: {kind:"user", messageID}.
//
// One criterion per worker session (source "inline-reviewer", key "review"); a later call replaces it. Core records
// each change in its journal, keeps the words in memory only, and after a restart holds the close with a generic text
// until the criterion is stated again: the plugin states it again the first time it sees the session after loading.
// On a Core without the call (5.53), or when a call fails, nothing changes: the advisory context stays.

import { notReviewedOf } from "./review-obligation.js";
import { HAND_OVER, HOW_TO_CLOSE } from "./review-loop.js";
import { INTEGRITY_INCOMPLETE_NEXT, INTEGRITY_STOPPED_NEXT, PARTIAL_NEXT } from "./review-result.js";
import { forWorker } from "./review-mode.js";
import { gateStateOf } from "./verdict-credential.js";

// The source is the plugin's own id (src/index.js PLUGIN_ID): Core 5.55 accepts a row only from the plugin whose id
// the source is (or `id/...`), unless host configuration names another plugin for it. Until 2026-11-12 it was
// "inline-reviewer", which Core refused as source-not-yours without a `plugin` field in the host's requirement.
export const CRITERION_SOURCE = "opencode-inline-reviewer";
export const CRITERION_KEY = "review";
export const CRITERION_STATEMENT = "An independent review of the current changes passes, or the user accepts its open findings in their own message";

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

/** A review tier as the integer Core's gate compares with the host's min_tier: L1 -> 1, L2 -> 2, L3 -> 3. */
export const tierNumber = (tier) => (typeof tier === "string" && /^L[123]$/.test(tier) ? Number(tier[1]) : Number.isSafeInteger(tier) && tier >= 0 ? tier : null);
const ID = /^[\w.:@/+=-]{1,128}$/;
const idOr = (value, fallback) => (typeof value === "string" && ID.test(value) ? value : fallback);

/**
 * The criterion as Core 5.55's gate takes it (W5/tmp/gate/NOTES.md, "The API as built"). A satisfied row carries the
 * whole evidence object and nothing else: {mark, review_id, state_id, env_digest, gate: "PASS", tier (integer),
 * retryable, touches_gate}. An open row carries what is known of {review_id, gate, tier, retryable, touches_gate}; a
 * non-retryable one makes the close ask the person. The user's acceptance of open findings is not a pass the plugin
 * may state: it is stated open and not retryable, and Core asks the person to confirm.
 */
export function gateCriterion(criterion) {
  if (!isObject(criterion)) return criterion;
  const evidence = isObject(criterion.evidence) ? criterion.evidence : null;
  if (criterion.status === "satisfied" && evidence?.kind === "user") {
    return { status: "open", reason: criterion.reason || "the user accepted the open findings", next: "Resolve the request done with user_message_id set to the user's accepting message: Core asks them to confirm.",
      evidence: { gate: "FAIL", retryable: false } };
  }
  if (criterion.status === "satisfied") {
    const mark = idOr(evidence?.mark, null);
    const review = idOr(evidence?.review_id ?? evidence?.reviewID, null);
    if (!mark || !review) return { status: "open", reason: "the passed round has no mark or review id to state", next: criterion.next ?? "Request review again.", evidence: { gate: "INCONCLUSIVE", retryable: true } };
    return { ...criterion, evidence: {
      mark, review_id: review,
      // a round that could not be bound to a code state says so; the verifier answers for it at the close
      state_id: idOr(evidence.state_id, "unbound"), env_digest: idOr(evidence.env_digest, "none"),
      gate: "PASS", tier: tierNumber(evidence.tier) ?? 2, retryable: false, touches_gate: evidence.touches_gate === true } };
  }
  if (criterion.status === "open" && evidence) {
    const out = {};
    if (idOr(evidence.review_id ?? evidence.reviewID, null)) out.review_id = evidence.review_id ?? evidence.reviewID;
    if (typeof evidence.gate === "string" && ID.test(evidence.gate)) out.gate = evidence.gate;
    if (tierNumber(evidence.tier) !== null) out.tier = tierNumber(evidence.tier);
    if (typeof evidence.retryable === "boolean") out.retryable = evidence.retryable;
    if (typeof evidence.touches_gate === "boolean") out.touches_gate = evidence.touches_gate;
    const { evidence: _dropped, ...rest } = criterion;
    return Object.keys(out).length > 0 ? { ...rest, evidence: out } : rest;
  }
  return criterion;
}

/**
 * The criterion for a worker session's review state, or null when nothing is to be stated (no review was ever
 * required). `obligation` is the durable review obligation; `passed` the last passing round when the obligation was
 * cleared by one ({reviewID, round, verdict, mark}); `accepted` the user's acceptance that cleared it ({messageID}).
 */
export function criterionFor({ obligation = null, passed = null, accepted = null } = {}) {
  const stated = criterionOf({ obligation, passed, accepted });
  if (!stated || stated.status !== "open" || stated.evidence || !isObject(obligation) || obligation.state === "in_flight") return stated;
  // What the gate is told about a round that did not pass: its state, and whether another round can help. When it
  // cannot (the allowed rounds are used, the review cannot run here), Core's close asks the person.
  const gate = obligation.state === "max_iterations_reached" ? { state: "BLOCKED", retryable: false }
    : obligation.state === "changes_requested" ? { state: "FAIL", retryable: true }
      : obligation.reason === "stale" || obligation.reason === "integrity-incomplete" || obligation.reason === "partial-review" || obligation.reason === "inconclusive" || obligation.reason === "unverified" ? { state: "INCONCLUSIVE", retryable: true }
        : gateStateOf({ executionState: "error", cause: obligation.cause ?? null });
  return { ...stated, evidence: { gate: gate.state, retryable: gate.retryable !== false, ...(typeof obligation.reviewID === "string" ? { review_id: obligation.reviewID } : {}) } };
}

function criterionOf(input = {}) {
  // v3.4: the `next` Core shows the worker says nothing about requesting a review in manual mode
  const stated = criterionOfText(input);
  return stated && typeof stated.next === "string" ? { ...stated, next: forWorker(stated.next) } : stated;
}

function criterionOfText({ obligation = null, passed = null, accepted = null } = {}) {
  if (isObject(obligation)) {
    const round = Number.isSafeInteger(obligation.round) ? obligation.round : null;
    const open = Array.isArray(obligation.open) && obligation.open.length ? obligation.open.join(", ") : null;
    if (obligation.state === "in_flight") {
      return { status: "open", reason: `review round ${round ?? "?"} is running`, next: "Wait for the running review's verdict; do not report the work as reviewed before it comes." };
    }
    if (obligation.state === "changes_requested") {
      return { status: "open", reason: `review round ${round ?? "?"} asked for changes${open ? `: open blockers ${open}` : ""}`,
        next: `Fix the open blockers and request review again. ${HOW_TO_CLOSE}` };
    }
    if (obligation.state === "max_iterations_reached") {
      return { status: "open", reason: `${obligation.iteration ?? "?"} review rounds in a row did not pass${open ? `; open blockers ${open}` : ""}`, next: HAND_OVER };
    }
    if (obligation.reason === "stale") {
      return { status: "open", reason: `review round ${round ?? "?"} is stale: the workspace or the request changed while it ran`, next: "Request review again for the current state." };
    }
    if (obligation.reason === "partial-review") {
      return { status: "open", reason: `review round ${round ?? "?"} found no problem in what it checked, but its budget stopped it before ${Array.isArray(obligation.notChecked) && obligation.notChecked.length ? `${obligation.notChecked.length} part(s)` : "some parts"}`,
        next: PARTIAL_NEXT };
    }
    if (obligation.reason === "integrity-incomplete") {
      return { status: "open", reason: `review round ${round ?? "?"}: pass 1 found no blocker, but its integrity pass did not complete${obligation.integrity?.state ? ` (${obligation.integrity.state})` : ""}`,
        next: obligation.integrity?.state === "cancelled" ? INTEGRITY_STOPPED_NEXT : INTEGRITY_INCOMPLETE_NEXT };
    }
    if (obligation.reason === "inconclusive") {
      return { status: "open", reason: `review round ${round ?? "?"} needs more context`, next: "Supply the evidence the review names and request review again, or ask the user." };
    }
    const notReviewed = notReviewedOf({ executionState: ["timeout", "cancelled", "error"].includes(obligation.reason) ? obligation.reason : "error",
      cause: obligation.cause ?? null, contextError: obligation.contextError ?? null });
    return { status: "open", reason: `${notReviewed.line}: round ${round ?? "?"} reached no verdict`, next: `${notReviewed.rule} Next: ${notReviewed.next}` };
  }
  if (isObject(accepted) && typeof accepted.messageID === "string" && accepted.messageID) {
    return { status: "satisfied", reason: "the user accepted the open findings", next: "", evidence: { kind: "user", messageID: accepted.messageID } };
  }
  if (isObject(passed) && typeof passed.reviewID === "string" && typeof passed.mark === "string" && passed.mark) {
    return { status: "satisfied", reason: `review round ${passed.round ?? "?"} passed`, next: "",
      evidence: { kind: "review", reviewID: passed.reviewID, round: passed.round ?? null, verdict: passed.verdict ?? "looks_good", mark: passed.mark,
        // v3: what the pass was given for, so the gate can tell a change Core's own steps did not make
        ...(passed.stateID ? { state_id: passed.stateID } : {}), ...(passed.environment ? { env_digest: passed.environment } : {}), ...(passed.tier ? { tier: passed.tier } : {}),
        ...(passed.stateID ? { gate: "PASS", retryable: false, touches_gate: passed.touchesGate === true } : {}) } };
  }
  return null;
}

/**
 * The plugin's side of the criterion, over Core's `execution` capability (promise API): `available`, `mark(sessionID)`
 * and `state(sessionID, criterion)`. Every call is bounded and never throws: a failure is logged and leaves the
 * advisory context as the only enforcement, as on a Core without the call.
 */
export function createCloseCriterion({ execution, log = null, timeoutMs = 3_000 } = {}) {
  // Both calls or neither: without Core's mark a passing round has no evidence to state, and the hold would stay.
  const available = typeof execution?.criterion === "function" && typeof execution?.mark === "function";
  const bounded = (promise) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`no answer within ${timeoutMs} ms`)), timeoutMs);
    Promise.resolve(promise).then((value) => { clearTimeout(timer); resolve(value); }, (error) => { clearTimeout(timer); reject(error); });
  });
  const note = (event, detail) => { try { log?.(event, detail); } catch { /* logging never breaks a review */ } };
  return {
    available,
    /** Core's opaque mark of the session's newest step that may have changed something, or null. */
    async mark(sessionID) {
      if (!available || typeof sessionID !== "string") return null;
      try {
        const mark = await bounded(execution.mark(sessionID));
        return typeof mark === "string" && mark ? mark : null;
      } catch (error) {
        note("gate.close-criterion.mark-failed", { sessionID, reason: String(error?.message ?? error).slice(0, 200) });
        return null;
      }
    },
    /**
     * Core 5.55 (agreed 2026-11-12, not in any Core yet): the function Core's close check calls, with a deadline, to
     * ask whether a satisfied row still holds: fn(sessionID, row) -> {state, cause, retryable}. A Core without
     * `execution.verifier` has none; a function that throws answers INCONCLUSIVE, never PASS.
     */
    async registerVerifier(fn) {
      if (typeof execution?.verifier !== "function" || typeof fn !== "function") return false;
      try {
        await bounded(execution.verifier(CRITERION_SOURCE, async (sessionID, row) => {
          try {
            const gate = await fn(sessionID, row);
            return { state: typeof gate?.state === "string" ? gate.state : "INCONCLUSIVE", cause: gate?.cause ?? "unknown", retryable: gate?.retryable !== false };
          } catch { return { state: "INCONCLUSIVE", cause: "verifier-error", retryable: true }; }
        }));
        return true;
      } catch (error) {
        note("gate.close-criterion.verifier-failed", { reason: String(error?.message ?? error).slice(0, 200) });
        return false;
      }
    },
    /** State the criterion for `sessionID` (criterionFor's result); returns Core's answer, or null when not stated. */
    async state(sessionID, criterion) {
      if (!available || typeof sessionID !== "string" || !isObject(criterion)) return null;
      criterion = gateCriterion(criterion);
      const payload = { source: CRITERION_SOURCE, key: CRITERION_KEY, status: criterion.status, statement: CRITERION_STATEMENT,
        // v3.4: every `next` Core may show the worker, the restated and default ones included, in this mode's words
        reason: criterion.reason ?? "", next: forWorker(criterion.next ?? ""), ...(criterion.evidence ? { evidence: criterion.evidence } : {}) };
      try {
        const answer = await bounded(execution.criterion(sessionID, payload));
        if (answer?.recorded === false) note("gate.close-criterion.refused", { sessionID, status: criterion.status, reason: answer.reason ?? "unknown" });
        else if (answer?.recorded === true && answer.held === false) note("gate.close-criterion.shadow", { sessionID, status: criterion.status });
        return answer ?? null;
      } catch (error) {
        note("gate.close-criterion.failed", { sessionID, status: criterion.status, reason: String(error?.message ?? error).slice(0, 200) });
        return null;
      }
    },
  };
}
