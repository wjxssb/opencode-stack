// Plugin entrypoint supporting both OpenCode loader shapes:
//
//   V1: export default { id, server: async (input, options) => hooks }
//   V2: export default { id, setup: async (ctx) => { ctx.tool.register(...),
//       ctx.tool.hook(...), ctx.event.subscribe(...) } }
//
// Both shapes are backed by the same gateway/identity/reviewer instance, so
// the plugin behaves identically under either loader.
//
// R1 surface:
//   - `review` — native tool the worker calls explicitly to request an
//     independent review of its current task checkpoint. Optional `focus`
//     string is the only model input; session/call/message identity comes
//     from the host-provided context, never from model args.
//   - `executeReview` — the structured review API on the plugin instance.
//   - "tool.execute.before" / ctx.tool.hook("execute.before", ...):
//     passes ordinary worker tools through untouched; enforces the reviewer
//     permission policy and the `review` recursion guard for reviewer
//     sessions.
//   - "tool.execute.after"  / ctx.tool.hook("execute.after", ...):
//     observes tool results.
//   - "event" / ctx.event.subscribe(...): session lifecycle events; binds the
//     reviewer execution identity from trusted host session data (reviewer
//     model + configured reviewer agent), never from model input.
//
// R2.2 surface:
//   - `executeReview` now assembles the Review Context Pack per round and
//     maintains ONE persistent ReviewerSession per worker session
//     (`ReviewerSessionRegistry`): round tracking, previous-review
//     hand-over, HEAD-drift `stale` marking, and compaction of old rounds.
//   - `getReviewerSession(workerSessionID)` /
//     `resetReviewerSession(workerSessionID)` — plugin-level session seams.
//   - the `review` tool forwards `context.directory / worktree / cwd` and
//     `context.messages` (host-provided) into `gateway.executeReview`.

import { createGateway, GateDeniedError, REVIEW_TOOL_NAME } from "./gateway.js";
import { SessionIdentityRegistry } from "./identity.js";
import {
  createReviewer,
  splitModel,
  generateReviewID,
  DEFAULT_REVIEWER_MODEL,
  DEFAULT_REVIEW_TIMEOUT_MS,
  ReviewTimeoutError,
} from "./reviewer.js";
import {
  checkReviewerTool,
  isReadOnlyShellCommand,
  REVIEWER_INVESTIGATION_TOOLS,
  REVIEWER_DENIED_TOOLS,
} from "./permissions.js";
import { parseVerdict, VERDICT_MARKER, VERDICT_VALUES } from "./decision.js";
import { EXECUTION_STATES, normalizeExecutionState, executionStateOf, hasVerdict } from "./execution-state.js";
import {
  collectGitState,
  extractUserMessages,
  isUserMessage,
  extractEffectiveContext,
  applyUserMessageBudget,
  buildContextPack,
  formatContextPackPrompt,
  collectChangeEvidence,
  extractExecutionEvidence,
  collectEnvironmentEvidence,
} from "./context-pack.js";
import {
  ReviewerSession,
  ReviewerSessionRegistry,
  generateReviewerSessionID,
} from "./session-memory.js";
import {
  buildReviewProjection,
  formatCompactHeader,
  formatExpandedView,
  formatDuration,
  verdictSymbol,
  verdictPhrase,
} from "./projection.js";
import {
  formatToolHumanLine,
  formatCheckedLines,
  normalizeToolInvocation,
} from "./tool-presentation.js";
import {
  createReviewContextTools,
  REVIEW_CONTEXT_SEARCH_TOOL,
  REVIEW_CONTEXT_EXPAND_TOOL,
} from "./review-context-tools.js";
import { getSessionTranscript, getHostReviewerSession, isHostModelAvailable, getHostAgentModel } from "./host-session.js";
import { createReviewControls } from "./controls.js";
import {
  createReviewScratchManager,
  createReviewScratchTools,
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_SCRATCH_TOOLS,
  DEFAULT_BWRAP_PATH,
} from "./review-scratch.js";
import { reviewInputSchema, reviewArgsDef } from "./schema.js";
import { normalizeReviewInput } from "./normalization.js";
import { buildReviewHandoff, VERIFICATION_LABEL, VERIFICATION_OUTCOME } from "./handoff-builder.js";

export const PLUGIN_ID = "opencode-inline-reviewer";

// One workflow for tool discovery and the worker context hook.
export const REVIEW_WORKFLOW =
  "Review ON does not run reviews automatically. Use review at a meaningful checkpoint before reporting completion of " +
  "nontrivial behavior, security, deployment or data changes, when the user requests independent review, or when important uncertainty remains. " +
  "Skip routine read-only queries and trivial edits. Every agent-initiated review must carry a complete Review Intent Pack before calling " +
  "(explicit user review commands are exempt): " +
  "WHY REVIEW NOW (why review at this checkpoint), FOCUS (concrete risks, invariants, or behaviors to scrutinize — avoid generic 'review this'), " +
  "HANDOFF (objective, changes made, affected files, verification run with outcomes, current state, known risks, unresolved issues), " +
  "QUESTIONS (genuine trade-offs or uncertainties you could not settle yourself; empty [] if none), and " +
  "CLAIMS (specific, falsifiable claims such as '290 tests exit 0' or 'backward compatibility preserved', never vague assertions like 'tests pass'; empty [] if none). " +
  "Keep each claim/question atomic (at most 1000 characters); use changesSincePrevious (max 16000 chars) for detailed implementation context instead of overlong claims. " +
  "For Round 2+ reviews, the host's durable review state already carries the previous round's findings (reviewID, verdict, reason, feedback, candidate git HEAD) and delivers them to the Reviewer automatically — do not restate them. " +
  "Optionally provide changesSincePrevious: what you changed since the previous round, what was deferred and why, and what to re-verify. " +
  "After feedback, address supported findings within scope and verify the affected behavior; explain evidence-based disagreements. " +
  "For needs_context, supply the specific missing evidence. Re-review when a material fix or new evidence addresses the feedback; " +
  "do not review every tool call or repeat an unchanged checkpoint. " +
  "A completed looks_good covers the inspected checkpoint only. A disabled, failed, incomplete or stale review is not approval. " +
  "If Trace tools are available, preserve material open findings or changed decisions with the reviewID and evidence refs; " +
  "resolve old notes with supersedes after verification, without duplicating the review transcript. " +
  "Review feedback does not authorize extra actions; follow the user's scope and report whether a review actually ran and any remaining limits.";

export {
  createGateway,
  GateDeniedError,
  REVIEW_TOOL_NAME,
  SessionIdentityRegistry,
  createReviewer,
  splitModel,
  generateReviewID,
  DEFAULT_REVIEWER_MODEL,
  DEFAULT_REVIEW_TIMEOUT_MS,
  ReviewTimeoutError,
  checkReviewerTool,
  isReadOnlyShellCommand,
  REVIEWER_INVESTIGATION_TOOLS,
  REVIEWER_DENIED_TOOLS,
  parseVerdict,
  VERDICT_MARKER,
  VERDICT_VALUES,
  EXECUTION_STATES,
  normalizeExecutionState,
  executionStateOf,
  hasVerdict,
  collectGitState,
  extractUserMessages,
  isUserMessage,
  extractEffectiveContext,
  applyUserMessageBudget,
  buildContextPack,
  formatContextPackPrompt,
  collectChangeEvidence,
  extractExecutionEvidence,
  collectEnvironmentEvidence,
  ReviewerSession,
  ReviewerSessionRegistry,
  generateReviewerSessionID,
  buildReviewProjection,
  formatCompactHeader,
  formatExpandedView,
  formatDuration,
  verdictSymbol,
  verdictPhrase,
  formatToolHumanLine,
  formatCheckedLines,
  normalizeToolInvocation,
  createReviewContextTools,
  REVIEW_CONTEXT_SEARCH_TOOL,
  REVIEW_CONTEXT_EXPAND_TOOL,
  createReviewScratchManager,
  createReviewScratchTools,
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_SCRATCH_TOOLS,
  DEFAULT_BWRAP_PATH,
  createReviewControls,
  stripUndefined,
  isUserTriggeredReview,
  reviewInitiator,
  analyzeReviewHandoff,
  formatHandoffGuidance,
  reviewInputSchema,
  reviewArgsDef,
  normalizeReviewInput,
  buildReviewHandoff,
};

function stripUndefined(value) {
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) {
    let changed = false;
    const newArr = value.map((item) => {
      const stripped = stripUndefined(item);
      if (stripped !== item) changed = true;
      return stripped;
    });
    return changed ? newArr : value;
  }
  let changed = false;
  const out = {};
  for (const [k, v] of Object.entries(value)) {
    if (v !== undefined) {
      const stripped = stripUndefined(v);
      if (stripped !== v) changed = true;
      out[k] = stripped;
    } else {
      changed = true;
    }
  }
  return changed ? out : value;
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** First non-empty string among `keys` on `obj`, or null. */
function firstStringOf(obj, keys) {
  if (!isPlainObject(obj)) return null;
  for (const key of keys) {
    const value = obj[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return null;
}

/**
 * Whether a raw text is an explicit user review command (`/review`,
 * "please review", ...). Manual user reviews bypass the handoff gate.
 */
function isReviewCommandText(text) {
  const value = typeof text === "string" ? text.trim().toLowerCase() : "";
  if (!value) return false;
  if (/^\/review(\s+.*)?$/i.test(value)) return true;
  if (/^(please\s+)?(run\s+)?review(\s+(this|checkpoint|changes|code|the\s+code|this\s+code|diff|my\s+changes|the\s+work))?[\s.?!]*$/i.test(value)) return true;
  if (/^(帮我|请)?(做个|运行|执行)?(review|审查|复核|检查一下|看看改动|看下改动)[\s.?!]*$/i.test(value)) return true;
  return false;
}

/**
 * Detect whether a review request was initiated directly by a human user command
 * (e.g. typing /review or asking to review changes in the prompt) or manual override.
 * Manual user reviews are never blocked by handoff quality gates.
 *
 * `lastUserMessage` is the latest user message the native host observed for the
 * session (activation passes it from the session context hook); `messages` is
 * the legacy host-provided message list.
 */
function isUserTriggeredReview(messages, args, lastUserMessage) {
  if (args && (args.userTriggered === true || args.manual === true || args.initiator === "user")) {
    return true;
  }
  if (isReviewCommandText(lastUserMessage)) return true;
  if (!Array.isArray(messages) || messages.length === 0) {
    return false;
  }
  const userMsgs = extractUserMessages(messages);
  if (userMsgs.length === 0) return false;
  return isReviewCommandText(userMsgs[userMsgs.length - 1].content || "");
}

/**
 * Classify who initiated a `review` tool call from trusted host data.
 *
 * `agent` is the host-provided executing agent identity (native
 * `Tool.Context.agent`) — explicit agent identity, never model input.
 *
 *   - "user":    explicit user review command or manual override;
 *   - "agent":   the host identified an agent runtime as the caller, or the
 *                legacy host supplied conversation messages without a user
 *                review command;
 *   - "unknown": no identity evidence (direct programmatic invocation);
 *                the handoff gate does not apply.
 *
 * Only "agent" triggers the structured-handoff requirement. An agent
 * requesting a review always owes the Reviewer a Review Intent Pack —
 * regardless of how "non-trivial" the checkpoint happens to look.
 */
function reviewInitiator({ agent, messages, lastUserMessage, args, hostContext } = {}) {
  if (isUserTriggeredReview(messages, hostContext, lastUserMessage)) return "user";
  if (typeof agent === "string" && agent.trim().length > 0) return "agent";
  if (args?.agentInitiated === true) return "agent";
  if (Array.isArray(messages) && messages.length > 0) return "agent";
  return "unknown";
}

/**
 * Evaluate structured claims data for completeness.
 * Returns { hasStructuredClaims, hasObjective, hasVerification, objectiveText, verificationText }.
 */
function evaluateStructuredClaims(claims, structuredFields = {}) {
  const validClaims = Array.isArray(claims)
    ? claims.filter((c) => {
        if (typeof c === "string") return c.trim().length > 0;
        if (c && typeof c === "object" && !Array.isArray(c)) {
          return Object.values(c).some((v) => typeof v === "string" ? v.trim().length > 0 : v != null);
        }
        return false;
      })
    : [];

  let hasObjective = false;
  let hasVerification = false;
  let objectiveText = "";
  let verificationText = "";

  // 1. Check structuredFields
  if (typeof structuredFields?.objective === "string" && structuredFields.objective.trim().length > 0) {
    hasObjective = true;
    objectiveText = structuredFields.objective.trim();
  } else if (typeof structuredFields?.task === "string" && structuredFields.task.trim().length > 0) {
    hasObjective = true;
    objectiveText = structuredFields.task.trim();
  }

  if (typeof structuredFields?.verification === "string" && structuredFields.verification.trim().length > 0) {
    hasVerification = true;
    verificationText = structuredFields.verification.trim();
  }

  // 2. Inspect structured claims array
  if (validClaims.length > 0) {
    for (const item of validClaims) {
      if (typeof item === "object" && item !== null) {
        const objCand = item.objective ?? item.task ?? item.goal ?? item.target;
        if (typeof objCand === "string" && objCand.trim().length > 0) {
          hasObjective = true;
          objectiveText = objCand.trim();
        }
        const verifCand = item.verification ?? item.evidence ?? item.test ?? item.tests ?? item.note;
        if (typeof verifCand === "string" && verifCand.trim().length > 0) {
          hasVerification = true;
          verificationText = verifCand.trim();
        }
        if (typeof item.cmd === "string" || typeof item.command === "string") {
          hasVerification = true;
          verificationText = `${item.cmd || item.command} (exit: ${item.exit ?? item.exitCode ?? 0})`;
        }
        if (item.exit === 0 || item.exitCode === 0 || item.status === "completed" || item.status === "PASS" || item.status === "pass") {
          hasVerification = true;
        }
      } else if (typeof item === "string") {
        const text = item.trim();
        if (/(?:^|\b|[:：])(?:objective|task|goal|target|任务|目标|需求)[:：\s]/i.test(text) ||
            /^(?:fix|add|implement|rebuild|support|resolve|refactor|修复|实现|重建|修改|支持)\b/i.test(text)) {
          hasObjective = true;
          objectiveText = text;
        }
        if (/(?:^|\b|[:：])(?:verif(?:y|ication)|tests?|测试|验证(?:证据)?|evidence|exit\s*0|pass(?:ed)?|全部通过|全\s*pass|已验证|验证通过)[:：\s]/i.test(text) ||
            VERIFICATION_LABEL.test(text) || VERIFICATION_OUTCOME.test(text)) {
          hasVerification = true;
          verificationText = text;
        }
      }
    }
  }

  return {
    hasStructuredClaims: validClaims.length > 0,
    hasObjective,
    hasVerification,
    objectiveText,
    verificationText,
  };
}

/**
 * Analyze handoff quality for agent-initiated reviews.
 * Returns { ok: boolean, missing: string[], reason: string }.
 *
 * Round 2+ continuity is HOST-BOUND: the durable ReviewerSession already
 * carries the previous round (reviewID, verdict, reason, feedback, candidate
 * git HEAD) and the Context Pack renders it (§9 Previous Review) plus the
 * outstanding review obligation. The model must not restate host-known
 * history.
 *
 * `hostContinuity` is asserted by the gate from durable host state:
 *   - `true`          → continuity is established from durable host state;
 *                       no continuity prose requirement.
 *   - "unrecovered"   → durable review history exists but is unreadable;
 *                       fail closed (the gate rejects upstream; this keeps
 *                       the exported analyzer safe if called directly).
 *   - null/undefined  → host state not asserted (legacy direct callers):
 *                       degrade to the prose-based continuity signal.
 */
function analyzeReviewHandoff({
  focus,
  handoff,
  why,
  round = 1,
  claims = [],
  structuredFields = {},
  hostContinuity = null,
  changesSincePrevious = null,
} = {}) {
  const missing = [];
  const handoffText = typeof handoff === "string" ? handoff.trim() : "";
  const focusText = typeof focus === "string" ? focus.trim() : "";
  const whyText = typeof why === "string" ? why.trim() : "";
  const combined = `${focusText}\n${handoffText}\n${whyText}`.toLowerCase();

  // 1. Highest priority: Evaluate STRUCTURED DATA
  const structured = evaluateStructuredClaims(claims, structuredFields);

  // 2. Minimum substance check
  const hasSubstance = handoffText.length >= 10 || (structured.hasStructuredClaims && (structured.hasObjective || structured.hasVerification)) || focusText.length >= 20;
  if (!hasSubstance && (!handoffText || handoffText.length < 25)) {
    missing.push("handoff summary (must provide task objective, changes made, why review now, and verification)");
    return { ok: false, missing, reason: missing.join("; ") };
  }

  // 3. Focus quality
  const trivialFocusRegex = /^(review\s*(this|code|changes|all)?|please\s*review|check\s*(this|code)?|done|fixed|ok|测试|审查|看看|帮我看下)[\s.?!]*$/i;
  if (!focusText || trivialFocusRegex.test(focusText) || focusText.length < 10) {
    if (!structured.hasObjective && handoffText.length < 20) {
      missing.push("concrete focus (focus must explain what specifically to inspect, risks or invariants, not generic 'review this')");
    }
  }

  // 4. Objective / goal (structured data > free-text inference)
  let hasObjective = round > 1 || structured.hasObjective;
  if (!hasObjective) {
    const objectiveMatch =
      /(?:^|\n|\s|[.?!;])(?:objective|goal|target|task|任务|目标|需求)[:：]\s*([^\n]+)/i.exec(combined) ||
      /(?:^|\n|\s|[.?!;])(?:旨在|为了|to\s+(?:fix|add|implement|support|resolve|refactor))[:：\s]*([^\n]+)/i.exec(combined) ||
      /(?:resolution|addressed?|fix(?:ed)?)[:：]\s*([^\n]+)/i.exec(combined);

    if (objectiveMatch && objectiveMatch[1].trim().length > 0) {
      hasObjective = true;
    }
  }

  if (!hasObjective) {
    missing.push("objective (what user goal or task requirement this addresses)");
  }

  // 5. Verification / tests (structured data > free-text inference)
  let hasVerification = structured.hasVerification;
  if (!hasVerification) {
    const verifLabelMatch = VERIFICATION_LABEL.exec(combined);

    if (verifLabelMatch && verifLabelMatch[1].trim().length > 0) {
      hasVerification = true;
    } else {
      const outcomeRegex = VERIFICATION_OUTCOME;
      if (outcomeRegex.test(combined)) {
        const lines = combined.split("\n").map((l) => l.trim()).filter(Boolean);
        const outcomeLine = lines.find((l) => outcomeRegex.test(l));
        if (outcomeLine && (outcomeLine.length > 4 || lines.length > 1 || handoffText.length > 15)) {
          hasVerification = true;
        }
      }
    }
  }

  if (!hasVerification) {
    missing.push("verification (what tests or commands were run and their outcomes)");
  }

  // 6. Changes summary
  const hasChanges =
    structured.hasStructuredClaims ||
    (typeof changesSincePrevious === "string" && changesSincePrevious.trim().length > 0) ||
    handoffText.length >= 25 ||
    /changes?[:：]|modified[:：]|affected(_files)?[:：]|改动[:：]|修改[:：]|实现了?|重构了?|diff[:：]|files?[:：]|implemented|done[:：]|what\s+(was\s+)?done|resolution[:：]|fix(ed)?[:：]|resolved?[:：]/i.test(combined);
  if (!hasChanges) {
    missing.push("changes summary (what was actually modified, implemented, or refactored)");
  }

  // 7. Why review now
  const hasWhy =
    whyText.length > 0 ||
    round === 1 ||
    structured.hasStructuredClaims ||
    /why(_\s*now)?[:：]|为什么(现在|此刻)?(审|review|需要)|reason[:：]|checkpoint|checkpoint before|ready for review|完成.*复核|提交前|合并前/i.test(combined);
  if (!hasWhy) {
    missing.push("why review now (explain why independent review is needed at this checkpoint)");
  }

  // 8. Round 2+ continuity — HOST-BOUND (durable ReviewerSession state).
  // The host owns review history: the Context Pack renders the previous
  // review (§9: reviewID, verdict, reason, feedback, candidate git HEAD),
  // stale markers, and the outstanding review obligation, and the reviewer
  // prompt enforces round-2 re-verification. The model does NOT restate
  // host-known history; the Reviewer decides whether the new changes
  // address the previous findings.
  if (round > 1 && hostContinuity !== true) {
    if (hostContinuity === "unrecovered") {
      missing.push("round 2+ continuity (durable review history exists but is unreadable; the review cannot verify continuity until host state is restored)");
    } else {
      const hasRound2 =
        /round\s*2|previous(\s*review)?|上一轮|reviewer\s*(feedback|findings?|意见|指出)|addressed|fixed|修正|重新验证|re-verify/i.test(combined);
      if (!hasRound2) {
        missing.push("round 2+ continuity (explain what the previous review requested, what was fixed, what was left unfixed, and what to re-verify)");
      }
    }
  }

  return {
    ok: missing.length === 0,
    missing,
    reason: missing.join("; "),
  };
}

/**
 * Format human- and model-readable replenishment guidance when handoff quality is deficient.
 *
 * Round 2+ continuity is host-recorded: the durable ReviewerSession already
 * carries the previous round and the Context Pack delivers it (§9). The
 * guidance therefore never asks the model to restate host-known history;
 * it points at the optional bounded `changesSincePrevious` channel for
 * worker-side implementation detail.
 */
function formatHandoffGuidance({ missing = [], round = 1, previousReview = null } = {}) {
  const lines = [
    "Review request not started: Insufficient handoff context for agent-initiated review.",
    "",
    "An agent-initiated review request must carry a structured Review Intent Pack so the Reviewer knows why to review now, what was modified, and what boundaries to audit.",
    "",
    "Identified deficiencies:",
  ];
  for (const item of missing) {
    lines.push(`- Missing ${item}`);
  }
  lines.push(
    "",
    "Please re-invoke `review` with:",
    "  focus:",
    "    Specific audit focus — risks, invariants, or behaviors to scrutinize (not just 'review this')",
    "  handoff:",
    "    objective: <what user goal or task requirement this addresses>",
    "    why_now: <why review is requested at this specific checkpoint>",
    "    changes: <summary of what was implemented/modified>",
    "    affected_files: <key files modified>",
    "    verification: <tests run, commands executed, and exit codes>",
    "    current_state: <current progress and stability>",
    "    known_risks: <potential edge cases, races, or uncertainties>",
    "    unresolved: <open items or tradeoffs>",
    "  questions: (optional, max 16)",
    "    [genuine uncertainties where you want Reviewer judgment, or [] if none]",
    "  claims: (optional, max 16)",
    "    [specific, falsifiable claims such as '290 tests exit 0', NOT 'tests pass', or [] if none]",
    "    keep each entry atomic: at most 1000 characters",
  );
  lines.push(
    "",
    "  changesSincePrevious: (round 2+, optional, max 16000 chars)",
    "    <detailed context the host does not record durably: what you changed since the previous round,",
    "    what you deferred and why, and what specifically to re-verify>",
  );
  if (round > 1) {
    if (previousReview) {
      lines.push(
        "",
        `Round 2+ Continuity (host-recorded): the previous review round ${previousReview.round ?? "?"} (reviewID ${previousReview.reviewID ?? "unknown"}, verdict "${previousReview.verdict ?? "unknown"}") is recorded in durable host state and is delivered to the Reviewer automatically (Context Pack §9). Do NOT restate it.`,
        "Optionally supply changesSincePrevious with worker-side detail: what you changed since that round, what you deferred and why, and what specifically to re-verify.",
      );
    } else {
      lines.push(
        "",
        "Round 2+ Continuity (host-recorded): the host's durable review state for this session is authoritative and is delivered to the Reviewer automatically. Do NOT restate it.",
      );
    }
  }
  return lines.join("\n");
}

/**
 * Adapter from an OpenCode host/plugin context to the reviewer client seam.
 * The V2 plugin context exposes `generate.text({ model: {providerID, id}, prompt })`;
 * returns null when the context does not provide that capability (the review
 * then fails safe to `needs_context` — it never blocks other tools).
 */
function clientFromHostContext(input) {
  const generate = input?.generate;
  if (!generate || typeof generate.text !== "function") return null;
  return {
    generate: async ({ model, prompt, signal } = {}) => {
      const ref = splitModel(model);
      const result = await generate.text(
        { model: ref, prompt },
        { signal },
      );
      if (typeof result === "string") return result;
      if (result && typeof result.text === "string") return result.text;
      return null;
    },
  };
}

/**
 * Create a plugin instance.
 *
 * @param {object} [options]
 * @param {boolean} [options.enabled] review switch. When `false`, `review`
 *   returns a disabled result without dispatching to the reviewer model
 *   (default: `true`). Normal tools and native safety permissions are
 *   unaffected either way.
 * @param {object} [options.reviewerClient] client with
 *   `generate({ model, prompt, signal }) -> Promise<string>`. When omitted,
 *   the OpenCode host context passed to `server()` / `setup()` is used.
 * @param {string} [options.reviewerModel] reviewer model ref (default zai-coding-plan/glm-5.3-flash)
 * @param {string} [options.reviewerAgent] explicit reviewer agent identity.
 *   Session-event binding requires the session's agent to match this value
 *   (in addition to the reviewer model match). When unset, `session.created`
 *   events never bind a session: model match alone is fail-open and is no
 *   longer sufficient — use `reviewerSessionIDs` or
 *   `identity.markReviewerSession()` for explicit bindings.
 * @param {string[]} [options.reviewerSessionIDs] reviewer session IDs to bind
 *   explicitly at plugin creation (registered reviewer session IDs).
 * @param {number} [options.reviewTimeoutMs] per-review timeout
 * @param {string} [options.workerContext] worker context included in review prompts
 * @param {string} [options.scratchRoot] reviewer scratch base directory
 *   (default: a tmpfs path when available). Round scratch trees are created
 *   lazily per review round and removed when the round completes.
 * @param {object} [options.scratchLimits] scratch resource limits
 *   (maxBytes/maxFiles/maxFileBytes/execTimeoutMs/maxExecTimeoutMs/ttlMs)
 * @param {string} [options.scratchBwrapPath] Bubblewrap binary for
 *   `review_scratch_exec` (default /usr/bin/bwrap)
 * @param {object} [options.identity] custom SessionIdentityRegistry
 * @param {object} [options.reviewer] custom reviewer (must expose review())
 * @param {object} [options.hostLifecyclePolicy] P5 lifecycle policy override.
 *   Normal production calls omit this. Isolated fixtures/tests may set a
 *   synthetic context limit or estimator constants.
 * @param {Function} [options.logger]
 */
export function createPlugin(options = {}) {
  const isTestFixture = Boolean(options.reviewerClient !== undefined || options.reviewer);
  const shouldPersist = options.persistControls !== undefined
    ? Boolean(options.persistControls)
    : !isTestFixture;

  const identity =
    options.identity instanceof SessionIdentityRegistry
      ? options.identity
      : new SessionIdentityRegistry({ persist: shouldPersist });

  const reviewerAgent =
    typeof options.reviewerAgent === "string" && options.reviewerAgent.length > 0
      ? options.reviewerAgent
      : null;

  // Explicit bindings by registered reviewer session ID.
  const reviewerSessionIDs = Array.isArray(options.reviewerSessionIDs)
    ? options.reviewerSessionIDs
    : [];
  for (const sessionID of reviewerSessionIDs) {
    if (typeof sessionID === "string" && sessionID.length > 0) {
      identity.markReviewerSession(sessionID, { source: "plugin-config" });
    }
  }

  const hostContext = { current: null };

  let initialModel = DEFAULT_REVIEWER_MODEL;
  if (typeof options.reviewerModel === "string" && options.reviewerModel.includes("/")) {
    initialModel = options.reviewerModel;
  } else if (typeof options.reviewer?.model === "string" && options.reviewer.model.includes("/")) {
    initialModel = options.reviewer.model;
  }

  const controls = createReviewControls({
    initialEnabled: options.enabled,
    initialModel,
    hostContext: () => hostContext.current,
    persist: shouldPersist,
    controlsPath: options.controlsPath,
  });

  const reviewerClient =
    options.reviewerClient !== undefined
      ? options.reviewerClient
      : (options.client !== undefined
        ? options.client
        : (options.reviewer == null
          ? () => clientFromHostContext(hostContext.current)
          : null));

  // Reviewer scratch: disposable per-round RW area + Bubblewrap sandbox for
  // arbitrary reproduction. The manager owns path security and lifecycle;
  // the gateway creates/removes the round scratch around each dispatch.
  const scratch = createReviewScratchManager({
    scratchBase: options.scratchRoot,
    limits: options.scratchLimits,
    bwrapPath: options.scratchBwrapPath,
    logger: options.logger,
  });
  void scratch.sweepStale().catch(() => {});

  const reviewer =
    options.reviewer ??
    createReviewer({
      model: controls.getReviewerModel(),
      agent: reviewerAgent,
      client: reviewerClient,
      timeoutMs: options.reviewTimeoutMs ?? DEFAULT_REVIEW_TIMEOUT_MS,
      logger: options.logger,
    });

  const parentModelLoader =
    typeof options.parentModelLoader === "function"
      ? options.parentModelLoader
      : async (sessionID, directory = null) => {
          if (!sessionID || typeof sessionID !== "string") return null;
          try {
            const session = await getHostReviewerSession(sessionID, { directory });
            if (!session) return null;
            let candidate = null;
            if (session.model && typeof session.model === "object") {
              const providerID = session.model.providerID ?? session.model.providerId;
              let id = session.model.id ?? session.model.modelID;
              let variant = session.model.variant;
              if (typeof id === "string" && id.includes("#")) {
                const parts = id.split("#");
                id = parts[0];
                if (!variant) variant = parts[1];
              }
              if (providerID && id) candidate = { providerID, id, ...(variant ? { variant } : {}) };
            } else if (typeof session.model === "string" && session.model.includes("/")) {
              let raw = session.model;
              let variant;
              if (raw.includes("#")) {
                const parts = raw.split("#");
                raw = parts[0];
                variant = parts[1];
              }
              const slash = raw.indexOf("/");
              candidate = { providerID: raw.slice(0, slash), id: raw.slice(slash + 1), ...(variant ? { variant } : {}) };
            }
            if (!candidate && session.agent) {
              const agentModel = await getHostAgentModel(session.agent, { directory });
              if (agentModel && typeof agentModel === "object") {
                const providerID = agentModel.providerID ?? agentModel.providerId;
                let id = agentModel.id ?? agentModel.modelID;
                let variant = agentModel.variant;
                if (typeof id === "string" && id.includes("#")) {
                  const parts = id.split("#");
                  id = parts[0];
                  if (!variant) variant = parts[1];
                }
                if (providerID && id) candidate = { providerID, id, ...(variant ? { variant } : {}) };
              }
            }
            if (!candidate) return null;
            const ok = await isHostModelAvailable(candidate, { directory });
            if (!ok) return null;
            return candidate;
          } catch {
            return null;
          }
        };

  const gateway = createGateway({
    identity,
    reviewer,
    workerContext: options.workerContext,
    enabled: controls.isReviewEnabled,
    controls,
    parentModelLoader,
    traceBridge: options.traceBridge,
    traceStoreRoot: options.traceStoreRoot,
    transcriptLoader: options.transcriptLoader,
    effectiveContextLoader: options.effectiveContextLoader,
    workspaceSnapshot: options.workspaceSnapshot,
    workspaceObserver: options.workspaceObserver,
    scratch,
    logger: options.logger,
    hostLifecyclePolicy: options.hostLifecyclePolicy,
  });

  const reviewerModel = reviewer.model ?? DEFAULT_REVIEWER_MODEL;

  function modelKeyOf(session) {
    if (!session || typeof session !== "object") return null;
    const model = session.model;
    if (typeof model === "string") return model;
    if (model && typeof model === "object") {
      const id = model.id ?? model.modelID ?? model.modelId;
      const providerID = model.providerID ?? model.providerId;
      if (typeof id === "string") {
        return providerID ? `${providerID}/${id}` : null;
      }
    }
    return null;
  }

  function agentOf(session) {
    if (!session || typeof session !== "object") return null;
    if (typeof session.agent === "string") return session.agent;
    if (typeof session.agentID === "string") return session.agentID;
    if (typeof session.agentId === "string") return session.agentId;
    return null;
  }

  /**
   * Explicit reviewer identity decision for session events: the session must
   * match the reviewer model AND an explicitly configured reviewer agent.
   * Model match alone is fail-open and never binds on its own (fail-closed).
   * All inputs are trusted host-provided session data, never model input.
   */
  function isReviewerSessionInfo(session) {
    const currentModel = controls.getReviewerModel();
    if (modelKeyOf(session) !== currentModel) return false;
    if (reviewerAgent === null) return false;
    return agentOf(session) === reviewerAgent;
  }

  function sessionFromEvent(event) {
    if (!event || typeof event !== "object") return null;
    const payload = event.properties ?? event.data ?? event;
    return payload?.session ?? payload?.info ?? null;
  }

  function handleEvent(event) {
    const type = typeof event?.type === "string" ? event.type : "";
    const payload = event?.properties ?? event?.data ?? event;
    if (type === "session.execution.interrupted" && typeof payload?.sessionID === "string") {
      gateway.interruptReview(payload.sessionID);
    }
    if (type === "session.deleted" && typeof payload?.sessionID === "string") {
      gateway.interruptReview(payload.sessionID);
      void gateway.deleteSession(payload.sessionID);
    }
    if (!type.includes("session")) return; // session lifecycle events only
    const session = sessionFromEvent(event);
    if (!session || typeof session.id !== "string") return;
    const sessionID = session.id;
    if (type === "session.deleted") void gateway.deleteSession(sessionID);

    if (type.includes("created") || type.includes("create")) {
      const title = typeof session.title === "string" ? session.title : "";
      if (isReviewerSessionInfo(session) || (title.startsWith("Inline Reviewer [Worker ") && agentOf(session) === reviewerAgent)) {
        identity.markReviewerSession(sessionID, {
          source: "session-event",
          type,
          model: controls.getReviewerModel(),
          agent: agentOf(session),
        });
      }
      return;
    }
    if (type.includes("deleted") || type.includes("delete") || type.includes("end") || type.includes("stop")) {
      identity.unmarkReviewerSession(sessionID);
    }
  }

  // One gateway backs both loader shapes: identical behavior under the
  // V1 `server()` hooks and the V2 `setup()` hook registrations.
  const beforeToolExecute = (input, output) =>
    gateway.beforeToolExecute(input, output);
  const afterToolExecute = (input, output) =>
    gateway.afterToolExecute(input, output);

  /**
   * Native `review` tool definition. The worker calls it explicitly when it
   * wants an independent review of the current checkpoint. Model inputs are
   * the optional `focus` and the optional `handoff` — the worker LLM's own
   * natural-language handoff, which the pack marks as an UNVERIFIED CLAIM.
   * Session, tool-call and message identity come from the host-provided
   * `context` argument and cannot be forged by model args.
   */
  const reviewToolDef = {
    name: REVIEW_TOOL_NAME,
    description:
      "Request an independent review from the persistent Reviewer on the current task and proposed changes. " +
      REVIEW_WORKFLOW + " Use the " +
      "structured fields to say WHY you are asking: questions (difficulties, confusions, things you could not settle) and " +
      "claims (facts you believe hold that the Reviewer should verify). " +
      "The Reviewer treats handoff/questions/claims as unverified claims and checks them against the user's messages, the trace memory and the repository.",
    args: reviewArgsDef,
    input: reviewInputSchema,
    execute: async (args, context) => {
      // 1. Safe normalization with tolerance for model formatting
      const norm = normalizeReviewInput(args);
      if (!norm.ok) {
        const errDecision = {
          executionState: "error",
          verdict: null,
          cause: norm.errorType,
          reason: norm.message,
          reviewID: `rev_schema_${Date.now()}`,
          model: controls.getReviewerModel(),
          initiator: "agent",
          completionState: "REVIEW_BLOCKED",
          taskStatus: "REVIEW_BLOCKED",
          guidance: `Invalid review parameters (${norm.errorType}): ${norm.message}\nExpected: ${norm.expected}\nReceived: ${norm.received}`,
        };
        return {
          content: errDecision.guidance,
          title: "Review · Schema Error",
          metadata: stripUndefined(errDecision),
          ...errDecision,
        };
      }

      const a = norm.value;
      let focus = typeof a.focus === "string" ? a.focus : undefined;
      let handoff = typeof a.handoff === "string" ? a.handoff : undefined;
      let why = typeof a.why === "string" ? a.why : undefined;
      const questions = Array.isArray(a.questions) ? a.questions : undefined;
      const claims = Array.isArray(a.claims) ? a.claims : undefined;
      const c = isPlainObject(context) ? context : {};
      const sessionID =
        firstStringOf(c, ["sessionID", "sessionId", "session_id"]) ??
        firstStringOf(c.session, ["id", "sessionID"]);
      const callID =
        firstStringOf(c, ["callID", "toolCallID"]) ?? firstStringOf(c, ["id"]) ?? null;
      const messageID = firstStringOf(c, ["messageID", "messageId", "message_id"]) ?? null;
      // Host-provided workspace and message context (trusted, never from
      // model args): the gateway uses these to snapshot git state and to
      // extract the verbatim user messages for the Context Pack.
      const workspaceDir = firstStringOf(c, ["directory", "worktree", "cwd"]);
      const messages = Array.isArray(c.messages) ? c.messages : undefined;
      // The native host has no message list in the tool context; activation
      // records the latest user message from the session context hook.
      const lastUserMessage = firstStringOf(c, ["lastUserMessage", "latestUserMessage"]);

      // Recursion guard: the reviewer can never review the reviewer.
      if (typeof sessionID === "string" && sessionID.length > 0 && identity.isReviewerSession(sessionID)) {
        throw new GateDeniedError({
          cause: "review-recursion",
          reason: "reviewer sessions cannot request a review (recursion guard)",
        });
      }

      // Disabled check: if review is OFF, return disabled result directly without handoff gating.
      if (!controls.isReviewEnabled()) {
        const disabledResult = await gateway.executeReview({ sessionID, callID, messageID, workspaceDir, messages });
        return {
          ...disabledResult,
          completionState: "REVIEW_OFF",
          taskStatus: "REVIEW_OFF",
          content: disabledResult.projection?.expandedText ?? disabledResult.reason ?? "",
          metadata: stripUndefined({
            ...(disabledResult.metadata ?? disabledResult),
            completionState: "REVIEW_OFF",
            taskStatus: "REVIEW_OFF",
          }),
          title: disabledResult.projection?.title ?? "Review",
        };
      }

      // Quality gate: an agent-initiated review always owes the Reviewer a
      // structured Review Intent Pack. The initiator is classified from
      // trusted host data — the executing agent identity, host-provided
      // messages, or an explicit manual override — never from a
      // "non-trivial checkpoint" heuristic and never from model args.
      const initiator = reviewInitiator({
        agent: firstStringOf(c, ["agent", "agentID", "agentId"]),
        messages,
        lastUserMessage,
        hostContext: c,
        args: a,
      });

      if (initiator === "agent") {
        // Host-bound round continuity: resolve the DURABLE ReviewerSession
        // (in-memory registry first, then disk revival). The host owns the
        // review history — currentRound, recorded rounds (verdict, reason,
        // feedback, candidate git HEAD) and the review obligation — and the
        // Context Pack delivers it to the Reviewer (§9 Previous Review).
        // The model never restates host-known history.
        let round = 1;
        let previousReview = null;
        let hostContinuity = null;
        const durable = sessionID
          ? await gateway.getDurableSession(sessionID)
          : { available: true, session: null };
        if (!durable.available) {
          // Fail closed ONLY here: durable review history exists on disk
          // but is unreadable/corrupt, so the host truly cannot recover
          // prior state and round-2+ continuity cannot be established.
          const reason = `durable review history for this session exists but is unreadable: ${durable.reason ?? "unknown error"}`;
          const decision = {
            executionState: "error",
            verdict: null,
            cause: "review-history-unrecovered",
            reason,
            reviewID: `rev_gate_${Date.now()}`,
            model: controls.getReviewerModel(),
            initiator,
            boundary: { workerSessionID: sessionID },
            round: null,
            guidance:
              "Review request not started: the host's durable review history for this session is unreadable, so round-2+ continuity cannot be established. " +
              "Restore the session record (inline-reviewer session store) or explicitly reset the reviewer session, then rerun review.",
            completionState: "REVIEW_BLOCKED",
            taskStatus: "NEED_MORE_EVIDENCE",
          };
          return {
            content: decision.guidance,
            title: "Review · History Unrecovered",
            metadata: stripUndefined(decision),
            ...decision,
          };
        }
        const durableSession = durable.session;
        round = (durableSession?.currentRound ?? 0) + 1;
        previousReview =
          durableSession && typeof durableSession.getLastReview === "function"
            ? durableSession.getLastReview()
            : null;
        hostContinuity = true;

        let validation = analyzeReviewHandoff({ focus, handoff, why, round, claims, structuredFields: a, hostContinuity, changesSincePrevious: typeof a.changesSincePrevious === "string" ? a.changesSincePrevious : null });
        if (!validation.ok) {
          // Fallback to canonical handoff builder to harvest evidence from gitState, traceMemory, or messages
          const effectiveDir = workspaceDir ?? c.directory ?? process.cwd();
          let gitState = null;
          try {
            gitState = await collectGitState(effectiveDir);
          } catch {}

          let traceMemory = null;
          try {
            traceMemory = await gateway.collectTraceMemory?.({ sessionID, directory: effectiveDir });
          } catch {}

          // Host-observed history (commands with exit codes, edits). The native tool context has no
          // message list, so activation passes a lazy session.context reader for this fallback.
          let history = messages;
          if (!history && typeof c.loadMessages === "function") {
            try {
              const loaded = await c.loadMessages();
              if (Array.isArray(loaded)) history = loaded;
            } catch {}
          }

          const synthesized = buildReviewHandoff({
            focus,
            handoff,
            why,
            questions,
            claims,
            structuredFields: a,
            gitState,
            traceMemory,
            messages: history,
            round,
            hostContinuity,
            previousReview,
          });

          if (synthesized.ok) {
            focus = synthesized.focus;
            handoff = synthesized.handoff;
            why = synthesized.why;
            validation = { ok: true, missing: [], reason: "" };
          } else {
            const combinedMissing = [...new Set([...validation.missing, ...synthesized.missing])];
            validation = {
              ok: false,
              missing: combinedMissing,
              reason: combinedMissing.join("; "),
            };
          }
        }

        if (!validation.ok) {
          const guidance = formatHandoffGuidance({ missing: validation.missing, round, previousReview });
          const decision = {
            executionState: "error",
            verdict: null,
            cause: "insufficient-handoff",
            reason: `insufficient review handoff: ${validation.reason}`,
            reviewID: `rev_gate_${Date.now()}`,
            model: controls.getReviewerModel(),
            initiator,
            boundary: { workerSessionID: sessionID },
            missing: validation.missing,
            round,
            guidance,
            completionState: "REVIEW_PENDING",
            taskStatus: "NEED_MORE_EVIDENCE",
          };
          return {
            content: guidance,
            title: "Review · Handoff Required",
            metadata: stripUndefined(decision),
            ...decision,
          };
        }
      }

      let result;
      try {
        result = await gateway.executeReview({ sessionID, callID, messageID, focus, handoff, questions, claims, changesSincePrevious: typeof a.changesSincePrevious === "string" ? a.changesSincePrevious : undefined, workspaceDir, messages, why, signal: context?.signal });
      } catch (err) {
        if (err instanceof GateDeniedError) throw err;
        const msg = err instanceof Error ? err.message : String(err);
        result = {
          executionState: err?.code === "ECANCELLED" || err?.name === "AbortError" ? "cancelled" : "error",
          verdict: null,
          cause: err?.code === "ECANCELLED" || err?.name === "AbortError" ? "cancelled" : "reviewer-error",
          reason: `reviewer execution error: ${msg}`,
          reviewID: `rev_err_${Date.now()}`,
          model: controls.getReviewerModel(),
          boundary: { workerSessionID: sessionID },
          completionState: "REVIEW_BLOCKED",
          taskStatus: "IMPLEMENTED_BUT_REVIEW_INCOMPLETE",
        };
      }
      const title = result.projection?.title ?? "Review";
      const outputText = result.projection?.expandedText ?? result.reason ?? "";
      const metadata = {
        title,
        executionState: result.executionState,
        verdict: result.verdict,
        reason: result.reason,
        feedback: result.feedback,
        cause: result.cause ?? result.projection?.cause,
        round: result.round,
        reviewID: result.reviewID,
        model: result.model,
        duration: result.duration,
        durationMs: result.durationMs,
        stale: result.stale,
        disabled: result.disabled,
        completionState: result.completionState,
        taskStatus: result.taskStatus,
        boundary: result.boundary ? {
          workerSessionID: result.boundary.workerSessionID ?? sessionID,
          reviewerSessionID: result.boundary.reviewerSessionID,
          reviewID: result.boundary.reviewID,
          round: result.boundary.round,
          snapshotTime: result.boundary.snapshotTime,
          gitHead: result.boundary.gitHead,
        } : undefined,
        tools: Array.isArray(result.tools) ? result.tools.map((t) => ({
          name: t.name || t.tool,
          status: t.status || t.state?.status,
          input: t.input || t.state?.input,
          output: t.output || t.state?.output,
          error: t.error || t.state?.error,
        })) : Array.isArray(result.projection?.tools) ? result.projection.tools : undefined,
        reasoning: result.reasoning ?? result.projection?.reasoning,
        focus: result.focus ?? result.projection?.focus,
        handoff: result.handoff ?? result.projection?.handoff,
        why: result.why ?? result.projection?.why,
        questions: result.questions ?? result.projection?.questions,
        claims: result.claims ?? result.projection?.claims,
        coverageGaps: result.coverageGaps ?? result.projection?.coverageGaps,
        ...(result.projection ? { projection: result.projection } : {}),
      };
      const sanitizedMetadata = stripUndefined(metadata);
      const { output: _ignoredOutput, ...restResult } = result;
      return {
        ...restResult,
        completionState: result.completionState,
        taskStatus: result.taskStatus,
        content: outputText,
        metadata: sanitizedMetadata,
        title,
      };
    },
  };

  // Reviewer-only, read-only retrieval over the bound worker session
  // (R5.3.1 §7). The execution gate denies these to every non-reviewer
  // session; the tools themselves re-check the binding (defense in depth).
  async function sessionsReverseLookup(reviewerSessionID) {
    try {
      return await gateway.sessions.findWorkerSessionID(reviewerSessionID);
    } catch {
      return null;
    }
  }
  const reviewContextTools = createReviewContextTools({
    isReviewerSession: (sessionID) => identity.isReviewerSession(sessionID),
    resolveWorkerSession: sessionsReverseLookup,
    getSessionContext: (workerSessionID) => getSessionTranscript(workerSessionID, { directory: gateway.sessions.get(workerSessionID)?.directory ?? null }),
    logger: options.logger,
  });

  // Reviewer-only scratch tools: the only writable area for the reviewer,
  // plus filesystem-isolated execution for arbitrary reproduction. The
  // calling session identity comes from the host context, never model args.
  const reviewScratchTools = createReviewScratchTools({
    manager: scratch,
    isReviewerSession: (sessionID) => identity.isReviewerSession(sessionID),
    logger: options.logger,
  });

  const nativeToolDefs = [
    reviewToolDef,
    reviewContextTools.search,
    reviewContextTools.expand,
    reviewScratchTools.write,
    reviewScratchTools.edit,
    reviewScratchTools.exec,
    reviewScratchTools.check,
  ];

  return {
    id: PLUGIN_ID,

    /**
     * OpenCode V2 plugin entry: register the review tool and hooks on the
     * plugin context. `setup` runs when the plugin loads and may return a
     * cleanup function that is run when the plugin unloads.
     * @param {object} [ctx] plugin context (`ctx.tool.register`/`add`,
     *   `ctx.tool.hook`, `ctx.event.subscribe`)
     */
    async setup(ctx) {
      hostContext.current = ctx ?? null;
      const registrations = [];

      const toolCtx = isPlainObject(ctx) && isPlainObject(ctx.tool) ? ctx.tool : null;
      if (toolCtx) {
        // Register the native `review` tool when the host exposes a tool
        // registration seam.
        for (const toolDef of nativeToolDefs) {
          if (typeof toolCtx.register === "function") {
            const registration = await toolCtx.register(toolDef.name, toolDef);
            if (registration && typeof registration.dispose === "function") {
              registrations.push(registration);
            }
          } else if (typeof toolCtx.add === "function") {
            const registration = await toolCtx.add(toolDef.name, toolDef);
            if (registration && typeof registration.dispose === "function") {
              registrations.push(registration);
            }
          }
        }

        if (typeof toolCtx.hook === "function") {
          const beforeReg = await toolCtx.hook("execute.before", (event) =>
            beforeToolExecute(event, event),
          );
          if (beforeReg && typeof beforeReg.dispose === "function") {
            registrations.push(beforeReg);
          }
          const afterReg = await toolCtx.hook("execute.after", (event) =>
            afterToolExecute(event, event),
          );
          if (afterReg && typeof afterReg.dispose === "function") {
            registrations.push(afterReg);
          }
        }
      }

      const eventCtx = isPlainObject(ctx) && isPlainObject(ctx.event) ? ctx.event : null;
      let stopEvents = null;
      if (eventCtx && typeof eventCtx.subscribe === "function") {
        const controller = new AbortController();
        let stream;
        try {
          stream = eventCtx.subscribe({ signal: controller.signal });
        } catch {
          stream = null;
        }
        if (stream && typeof stream[Symbol.asyncIterator] === "function") {
          (async () => {
            try {
              for await (const event of stream) handleEvent(event);
            } catch {
              // stream ended or was aborted: nothing to do
            }
          })();
          stopEvents = () => controller.abort();
        }
      }

      if (registrations.length === 0 && stopEvents === null) return undefined;
      return () => {
        if (stopEvents) stopEvents();
        for (const registration of registrations) {
          try {
            void registration.dispose();
          } catch {
            // disposal failures must not break plugin unload
          }
        }
      };
    },

    /**
     * OpenCode V1 plugin entry: return the hook object plus the native tool.
     * @param {object} [input] host/server context
     * @param {object} [options] plugin options from configuration (reserved;
     *   instance options are fixed at createPlugin() time)
     */
    server: async (input, options) => {
      void options;
      hostContext.current = input ?? null;
      return {
        tool: Object.fromEntries(nativeToolDefs.map((toolDef) => [toolDef.name, toolDef])),
        "tool.execute.before": beforeToolExecute,
        "tool.execute.after": afterToolExecute,
        event: (event) => {
          handleEvent(event);
        },
      };
    },

    /**
     * Explicit review API (the only model-audit path): dispatch a
     * worker-initiated review and return the structured result
     * `{ verdict, feedback?, reason, reviewID, round, boundary, stale? }`.
     */
    executeReview: (request) => gateway.executeReview(request),
    executeReviewerShell: (reviewerSessionID, request) =>
      gateway.executeReviewerShell(reviewerSessionID, request),

    /**
     * The persistent ReviewerSession for a worker session (R2.2); null when
     * no review round has been recorded for it yet.
     * @param {string} workerSessionID
     */
    getReviewerSession: (workerSessionID) => gateway.getSession(workerSessionID) ?? null,

    /**
     * Drop the persistent ReviewerSession for a worker session (R2.2).
     * @param {string} workerSessionID
     * @returns {boolean} true when a session was dropped
     */
    resetReviewerSession: (workerSessionID) => gateway.resetSession(workerSessionID),
    getReviewObligation: (workerSessionID) => gateway.getReviewObligation(workerSessionID),
    getLastReview: (workerSessionID) => gateway.getLastReview(workerSessionID),

    /** The native review tool definition (registered with the host). */
    reviewTool: reviewToolDef,

    /** The reviewer-only session retrieval tools (R5.3.1). */
    reviewContextTools,

    /** The reviewer-only scratch tools (write/edit/exec/check) and their manager. */
    reviewScratchTools,
    scratch,

    /** The runtime review controls (Review ON/OFF and dynamic model switching). */
    controls,

    /** Review switch: whether new review requests dispatch to the reviewer. */
    isReviewEnabled: controls.isReviewEnabled,
    setReviewEnabled: controls.setReviewEnabled,

    /** The active reviewer model ref. */
    getReviewerModel: () => controls.getReviewerModel(),

    /**
     * Hot-switch the reviewer model (R3).
     * Takes effect on the next review request; in-flight reviews are isolated.
     * @param {string} newModel
     */
    setReviewerModel: (newModel) => {
      const model = controls.setReviewerModel(newModel);
      if (typeof reviewer.setModel === "function") {
        reviewer.setModel(model);
      }
      return model;
    },

    /**
     * Discover available native model refs from the host catalog.
     * @param {object | null} [ctx]
     */
    discoverAvailableModels: (ctx) => controls.discoverAvailableModels(ctx ?? hostContext.current),

    // Host integration seams (not part of the hook contract):
    identity,
    reviewer,
    gateway,
  };
}

export default createPlugin({ persistControls: true });
