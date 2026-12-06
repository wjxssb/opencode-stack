// Execution gate (R1: explicit review tool).
//
// The old per-tool audit path is removed. `tool.execute.before` no longer
// intercepts ordinary worker tools (`read`, `edit`, `write`, `bash`, ...):
// they pass through untouched, and no reviewer request is created for them.
//
// The gate now only enforces the reviewer-identity boundary:
//
//   - reviewer session  -> the reviewer permission policy applies; forbidden
//                          tools are denied (GateDeniedError), and an attempt
//                          to call `review` is denied immediately (recursion
//                          guard),
//   - worker/unknown    -> every tool passes through directly.
//
// The worker-initiated `review` call is handled explicitly by
// `executeReview()`: it runs the persistent reviewer against the worker's
// checkpoint and returns the structured display evaluation
// (`looks_good` | `changes_requested` | `needs_context`). It never throws on
// a review outcome — `changes_requested` is audit feedback, not a plugin
// exception.
//
// R2.2 production wiring: `executeReview` maintains ONE persistent
// ReviewerSession per worker session (SPEC_AMENDMENT.md §5): each round
// reuses the session, records the verdict history (`recordRound`), carries
// the previous round's review into the next Context Pack, and detects git
// HEAD drift between rounds — the previous verdict is marked `stale: true` and
// the gap is recorded in the pack (SPEC_AMENDMENT.md §9). The Context Pack
// (R2.1) is assembled here from host messages and workspace git state and
// passed to `reviewer.review` as the review material.
//
// `tool.execute.after` only observes results; it never executes anything.

import { checkReviewerTool as defaultCheckReviewerTool } from "./permissions.js";
import { generateReviewID, splitModel, buildReviewPrompt, buildResumePrompt, buildRotatedContinuationPrompt } from "./reviewer.js";
import { VERDICT_VALUES, ACCEPTED_VERDICTS } from "./decision.js";
import { executionStateOf } from "./execution-state.js";
import { completionGate, obligationContext } from "./review-obligation.js";
import { ReviewerSessionRegistry } from "./session-memory.js";
import {
  collectGitState,
  extractUserMessages,
  extractEffectiveContext,
  buildContextPack,
  collectChangeEvidence,
  extractExecutionEvidence,
  collectEnvironmentEvidence,
  isUserMessage,
} from "./context-pack.js";
import { buildReviewProjection } from "./projection.js";
import { getSessionEffectiveContext, getSessionTranscript, getHostModels, getHostReviewerSession } from "./host-session.js";
import {
  HOST_SOFT_PRESSURE_RATIO,
  assessHostPressure,
  decideHostFailureAction,
  findHostModelLimit,
  normalizeHostPressure,
} from "./host-lifecycle.js";
import { collectTraceMemory } from "./trace-bridge.js";
import { captureWorkspaceEvidence } from "./workspace-evidence.js";
import { observeWorkspace } from "./workspace-observation.js";
import { createHash } from "node:crypto";

import {
  REVIEW_CONTEXT_SEARCH_TOOL,
  REVIEW_CONTEXT_EXPAND_TOOL,
} from "./review-context-tools.js";
import {
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_CHECK_TOOL,
} from "./review-scratch.js";

/** Tools only the bound reviewer session may execute (defense in depth). */
const REVIEWER_ONLY_TOOLS = new Set([
  REVIEW_CONTEXT_SEARCH_TOOL,
  REVIEW_CONTEXT_EXPAND_TOOL,
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_CHECK_TOOL,
]);

/** The native tool the worker calls to request an independent review. */
export const REVIEW_TOOL_NAME = "review";

/**
 * Thrown when the gate blocks a call (reviewer-role permission denial or the
 * review recursion guard). Carries the structured decision with `cause` and
 * `reason` so callers can inspect it.
 */
export class GateDeniedError extends Error {
  constructor(decision) {
    super(decision?.reason ?? "denied by execution gate");
    this.name = "GateDeniedError";
    this.decision = decision ?? { cause: "gate", reason: this.message };
  }
}

const OBSERVED_CAP = 200;

// Only host-delivered transcript messages participate. Pending inbox text is
// deliberately absent: it belongs to the worker's next admission boundary.
// Keep a digest, not a second durable copy of user text or attachments. Origin
// metadata participates so peer/agent text can never acquire human authority.
function inputBoundary(messages, complete) {
  if (!Array.isArray(messages)) return { version: 1, complete: false, digest: null, count: null };
  const input = messages.filter(isUserMessage);
  const stable = JSON.stringify(input, (_key, value) => isPlainObject(value)
    ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value);
  return { version: 1, complete: complete === true, count: input.length,
    digest: createHash("sha256").update(stable).digest("hex") };
}

function sameInputBoundary(before, after) {
  return before?.version === 1 && after?.version === 1 && before.complete === true && after.complete === true
    && typeof before.digest === "string" && /^[a-f0-9]{64}$/.test(before.digest)
    && before.digest === after.digest && before.count === after.count;
}

/** Link only a hash-verified receipt with this exact completed round identity.
 * Timestamps are ordering hints, never identity evidence. Conflicting exact
 * candidates fail closed; legacy records remain retrievable without a link.
 */
export function correlatePreviousReviewTraceRef(reviewRefs, previousReview) {
  if (!Array.isArray(reviewRefs) || typeof previousReview?.reviewID !== "string" || !previousReview.reviewID) return null;
  const matching = reviewRefs.filter(candidate => candidate?.identityVerified === true
    && candidate.reviewID === previousReview.reviewID
    && typeof candidate.ref === "string" && candidate.ref.length > 0
    && candidate.executionState === "completed"
    && candidate.verdict === previousReview.verdict
    && VERDICT_VALUES.includes(candidate.verdict)
    && (!previousReview.callID || candidate.callID === previousReview.callID)
    && (!previousReview.boundary?.workerSessionID || candidate.workerSessionID === previousReview.boundary.workerSessionID)
    && (!previousReview.messageID || candidate.messageID === previousReview.messageID));
  const refs = [...new Set(matching.map(candidate => candidate.ref))];
  return refs.length === 1 ? refs[0] : null;
}

function toolNameOf(input) {
  if (!input || typeof input !== "object") return null;
  for (const key of ["tool", "toolName", "name"]) {
    if (typeof input[key] === "string" && input[key].length > 0) return input[key];
  }
  return null;
}

function sessionIDOf(input) {
  return input && typeof input.sessionID === "string" ? input.sessionID : null;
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
 * @param {object} deps
 * @param {import("./identity.js").SessionIdentityRegistry} deps.identity
 * @param {{review: Function}} deps.reviewer
 * @param {{checkReviewerTool: Function}} [deps.permissions]
 * @param {string} [deps.workerContext] static worker context for review prompts
 * @param {boolean | (() => boolean)} [deps.enabled] review switch; `false`
 *   makes `executeReview` return a disabled result instead of dispatching
 *   (default: enabled). A function is evaluated per request so the switch
 *   affects the next request.
 * @param {Function} [deps.logger]
 * @param {object} [deps.hostLifecyclePolicy] P5 lifecycle policy override.
 *   Normal production calls omit this. Isolated fixtures/tests may set a
 *   synthetic context limit or estimator constants.
 */
export function createGateway({ identity, reviewer, permissions, workerContext, enabled, controls, parentModelLoader, traceBridge, traceStoreRoot, transcriptLoader, effectiveContextLoader, workspaceSnapshot, workspaceObserver, scratch, logger, hostLifecyclePolicy, safeEnvRead, safeEnvGrep } = {}) {
  // Pin changes may update a reviewer adapter's live model. They must never
  // replace the explicit fallback captured when this configuration was loaded.
  const configuredReviewerModel = reviewer?.model;
  if (!identity || typeof identity.isReviewerSession !== "function") {
    throw new TypeError("gateway requires a session identity registry with isReviewerSession()");
  }
  if (!reviewer || typeof reviewer.review !== "function") {
    throw new TypeError("gateway requires a reviewer with review()");
  }
  const checkReviewerTool = permissions?.checkReviewerTool ?? defaultCheckReviewerTool;
  // Read-only trace-memory bridge (P2). Injectable for tests; the default
  // adapter reads the worker's opencode-trace projections and fails open.
  const collectTrace = traceBridge ?? collectTraceMemory;
  const loadTranscript = transcriptLoader ?? getSessionTranscript;
  const loadEffectiveContext = effectiveContextLoader ?? getSessionEffectiveContext;
  const snapshot = workspaceSnapshot ?? captureWorkspaceEvidence;
  // Resolves the invoking (worker) session's model ref for inheritance:
  // `({ sessionID }) -> { providerID, id, variant? } | null`. Availability
  // filtering belongs to the loader (host catalog check). Review-model
  // resolution order: explicit review-picker selection > inherited parent
  // model (with variant) > reviewer config default.
  const resolveParentModel = typeof parentModelLoader === "function" ? parentModelLoader : null;
  const log = typeof logger === "function" ? logger : null;
  const observed = [];
  const workerActions = new Map();
  const reviewTails = new Map();

  // One persistent ReviewerSession per worker session (SPEC_AMENDMENT.md
  // §5): different worker sessions are strictly isolated; the same worker
  // reuses its reviewer session across rounds.
  const sessions = new ReviewerSessionRegistry();

  const enabledLike = enabled === undefined ? () => true : enabled;
  function reviewEnabled() {
    if (controls && typeof controls.isReviewEnabled === "function") {
      return controls.isReviewEnabled() !== false;
    }
    const value = typeof enabledLike === "function" ? enabledLike() : enabledLike;
    return value !== false;
  }

  function remember(entry) {
    observed.push(entry);
    if (observed.length > OBSERVED_CAP) observed.shift();
  }

  // P5 host lifecycle policy. Normal production calls omit overrides. Only an
  // explicitly supplied isolated fixture/test policy may synthesize limits.
  const hostPolicy = (() => {
    const source = hostLifecyclePolicy && typeof hostLifecyclePolicy === "object" ? hostLifecyclePolicy : {};
    const finitePositive = (value) => Number.isFinite(value) && value > 0 ? Math.floor(value) : null;
    const ratio = Number.isFinite(source.softRatio) && source.softRatio > 0 && source.softRatio < 1
      ? source.softRatio
      : HOST_SOFT_PRESSURE_RATIO;
    const charsPerToken = Number.isFinite(source.charsPerToken) && source.charsPerToken > 0
      ? source.charsPerToken
      : undefined;
    return {
      contextLimitOverrideTokens: finitePositive(source.contextLimitOverrideTokens),
      outputLimitOverrideTokens: finitePositive(source.outputLimitOverrideTokens),
      reservedOutputTokens: finitePositive(source.reservedOutputTokens) ?? 0,
      safetyMarginTokens: finitePositive(source.safetyMarginTokens),
      softRatio: ratio,
      charsPerToken,
    };
  })();

  function plannedPromptChars({ resume, focus, handoff, why, workerContext, sessionID, callID, messageID, contextPack }) {
    if (resume) {
      return buildResumePrompt({
        reviewID: resume.reviewID,
        round: resume.round,
        reason: resume.reason,
        attempts: resume.attempts,
        head: resume.head,
        focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
        handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
        why: typeof why === "string" && why.trim() ? why.trim() : undefined,
      }).length;
    }
    return buildReviewPrompt({
      focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
      sessionID,
      callID,
      messageID,
      workerContext,
      handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
      why: typeof why === "string" && why.trim() ? why.trim() : undefined,
      contextPack: contextPack ?? null,
    }).length;
  }

  function rotatedPromptChars({ resume, focus, handoff, why, contextPack }) {
    if (!resume) return null;
    return buildRotatedContinuationPrompt({
      reviewID: resume.reviewID,
      round: resume.round,
      reason: resume.reason,
      attempts: resume.attempts,
      head: resume.head,
      focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
      handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
      why: typeof why === "string" && why.trim() ? why.trim() : undefined,
      contextPack: contextPack ?? null,
    }).length;
  }

  async function resolveHostModelLimit(model, directory) {
    if (hostPolicy.contextLimitOverrideTokens !== null) {
      return {
        context: hostPolicy.contextLimitOverrideTokens,
        output: hostPolicy.outputLimitOverrideTokens,
        source: "policy-override",
      };
    }
    try {
      const models = await getHostModels({ directory });
      return findHostModelLimit(models, model);
    } catch {
      return null;
    }
  }

  async function readHostUsage(session, timeoutMs = 5000) {
    const sessionID = typeof session?.hostSessionID === "function" ? session.hostSessionID() : null;
    if (!sessionID) return { used: null, cumulative: null, basis: "no-bound-host-session" };
    try {
      const current = await getHostReviewerSession(sessionID, { timeoutMs });
      const cumulative = Number.isSafeInteger(current?.tokens?.input) && current.tokens.input >= 0
        ? current.tokens.input
        : null;
      if (cumulative === null) return { used: null, cumulative: null, basis: "host-usage-unavailable" };
      // A provider session counter is a lifetime billing figure, not the occupancy of the
      // next request. What this gateway may reason about is what the *current* reviewer
      // generation has consumed since it was bound: that delta is the context the next
      // dispatch actually lands on. Caches are counted separately and the host adds tools,
      // policy and runtime context after this gateway, so the delta is a conservative
      // lower bound; verified overflow keeps the bounded generation-rotation fallback.
      const anchor = Number.isSafeInteger(session.hostUsageAnchor?.inputTokens) && session.hostUsageAnchor.inputTokens >= 0
        ? session.hostUsageAnchor.inputTokens
        : null;
      // A generation bound before any anchor was recorded has no earlier generation on this
      // session, so its counter is this generation's usage.
      const used = anchor === null ? cumulative : Math.max(0, cumulative - anchor);
      return { used, cumulative, basis: "provider-cumulative-since-generation" };
    } catch {
      return { used: null, cumulative: null, basis: "host-usage-unavailable" };
    }
  }

  async function assessDispatchPressure({ session, model, directory, promptChars, timeoutMs = 5000 }) {
    try {
      const limitInfo = await resolveHostModelLimit(model, directory);
      const usage = await readHostUsage(session, timeoutMs);
      const reserved = limitInfo?.output ?? hostPolicy.reservedOutputTokens ?? 0;
      const assessment = assessHostPressure({
        contextLimitTokens: limitInfo?.context ?? null,
        currentUsedTokens: usage.used,
        nextPromptChars: promptChars,
        reservedOutputTokens: reserved,
        safetyMarginTokens: hostPolicy.safetyMarginTokens ?? undefined,
        softRatio: hostPolicy.softRatio,
        ...(hostPolicy.charsPerToken ? { charsPerToken: hostPolicy.charsPerToken } : {}),
      });
      return {
        ...assessment,
        usageBasis: usage.basis,
        limitSource: limitInfo?.source ?? null,
        cumulativeInputTokens: usage.cumulative,
      };
    } catch {
      return {
        ...assessHostPressure({}),
        usageBasis: "host-pressure-unavailable",
        limitSource: null,
        cumulativeInputTokens: null,
      };
    }
  }

  const activeReviews = new Map();
  async function executeReview({
      sessionID = null,
      signal = null,
      callID = null,
      messageID = null,
      focus,
      handoff,
      questions,
      claims,
      changesSincePrevious,
      why,
      workerContext: requestedContext,
      workspaceDir,
      directory: explicitDirectory,
      messages,
      gitState,
      actions: requestedActions,
      cleanup = [],
    } = {}) {
      // Recursion guard: the reviewer can never review the reviewer.
      if (typeof sessionID === "string" && sessionID.length > 0 && identity.isReviewerSession(sessionID)) {
        const decision = {
          cause: "review-recursion",
          reason: "reviewer sessions cannot request a review (recursion guard)",
        };
        remember({ phase: "review-denied", sessionID, decision });
        if (log) log("gate.review-denied", decision);
        throw new GateDeniedError(decision);
      }

      const startTime = Date.now();

      if (!reviewEnabled()) {
        // OFF: no reviewer session, no context pack, no dispatch, no tokens,
        // and NO review-round identity — a disabled control event is not a
        // review round (R5.3.2 §5/§18), so it carries no reviewID/round.
        const projection = buildReviewProjection({
          round: null,
          model: reviewer.model,
          executionState: "disabled",
          verdict: null,
          reason: "review is disabled",
          durationMs: 0,
          completionState: "REVIEW_OFF",
          taskStatus: "UNREVIEWED",
        });
        const result = {
          executionState: "disabled",
          verdict: null,
          disabled: true,
          reason: "review is disabled",
          reviewID: null,
          round: null,
          reviewerSessionID: null,
          completionState: "REVIEW_OFF",
          taskStatus: "UNREVIEWED",
          projection,
          durationMs: 0,
          model: reviewer.model,
        };
        remember({ phase: "review-disabled", sessionID, result });
        if (log) log("gate.review-disabled", result);
        return result;
      }

      // Real reviews get their round identity here — after the OFF gate.
      const reviewID = generateReviewID();

      const effectiveDir = workspaceDir ?? explicitDirectory;
      const directory =
        typeof effectiveDir === "string" && effectiveDir.length > 0 ? effectiveDir : null;

      // Per-request model resolution (priority order, per review inheritance
      // contract):
      //   1. explicit review-picker selection (controls.json `model`)
      //   2. the invoking session's model + variant
      //   3. the reviewer config default (reviewer.model)
      // The chosen model and its source are frozen here, before any
      // dispatch: an in-flight review keeps what it captured, and later
      // switches only affect future requests.
      let requestedModel = null;
      let modelSource = "fallback";
      if (controls && typeof controls.hasExplicitModel === "function" && controls.hasExplicitModel()) {
        requestedModel = controls.getReviewerModel();
        modelSource = "explicit-review-selection";
      } else if (sessionID && resolveParentModel) {
        try {
          const parent = await resolveParentModel(sessionID, directory);
          if (parent && typeof parent.providerID === "string" && typeof parent.id === "string") {
            requestedModel = parent.variant
              ? `${parent.providerID}/${parent.id}#${parent.variant}`
              : `${parent.providerID}/${parent.id}`;
            modelSource = "inherited-parent";
          }
        } catch {
          // safe fallback on error
        }
      }
      const dispatchModel = requestedModel ?? configuredReviewerModel;
      try {
        splitModel(dispatchModel);
      } catch {
        const result = {
          executionState: "error", verdict: null, cause: "reviewer-model-unavailable",
          reason: "No valid reviewer model is available. Select a Review model, choose an invoking session model, or configure reviewerModel.",
          reviewID, round: null, reviewerSessionID: null, model: null, modelSource: "unavailable",
          durationMs: Date.now() - startTime,
          ...completionGate({ executionState: "error", verdict: null }),
        };
        result.projection = buildReviewProjection(result);
        remember({ phase: "review-unavailable", sessionID, result });
        if (log) log("gate.review-unavailable", result);
        return result;
      }
      if (typeof reviewer.setModel === "function" && reviewer.model !== dispatchModel) reviewer.setModel(dispatchModel);
      // The persistent reviewer session records a plain provider/model ref;
      // variant inheritance applies per round via `run --model`.
      const sessionModel = typeof dispatchModel === "string" && dispatchModel.includes("#")
        ? dispatchModel.slice(0, dispatchModel.indexOf("#"))
        : dispatchModel;

      const isMock = !reviewer || Boolean(reviewer.isMock) || Array.isArray(reviewer.calls) || Boolean(reviewer.unconfigured) || !reviewer.identity;

      // Revive from disk for real host execution; getOrCreate for mock/test isolation
      const session = !isMock
        ? await sessions.reviveFromDisk(sessionID, {
            reviewerModel: sessionModel,
            reviewerAgent: reviewer.agent,
            directory,
          })
        : sessions.getOrCreate(sessionID, {
            reviewerModel: sessionModel,
            reviewerAgent: reviewer.agent,
            directory,
          });

      if (directory && session.directory !== directory) {
        session.directory = directory;
      }

      // Immediately bind reviewer identity to registry
      if (session.reviewerSessionID) {
        identity.markReviewerSession(session.reviewerSessionID, {
          source: "session-revival",
          workerSessionID: sessionID,
          model: sessionModel,
        });
      }

      // Ensure persistent host reviewer session is active if available and not using a mock reviewer
      if (!isMock) {
        await session.ensureHostSession({
          directory: directory ?? session.directory ?? process.cwd(),
          model: sessionModel,
          agent: reviewer.agent,
        });
        if (session.reviewerSessionID) {
          identity.markReviewerSession(session.reviewerSessionID, {
            source: "host-session",
            workerSessionID: sessionID,
            model: sessionModel,
          });
        }
      }

      const round = session.currentRound + 1;
      const previousReview = session.getLastReview();

      const observe = workspaceObserver ?? (!isMock && !workspaceSnapshot ? observeWorkspace : null);
      const observation = observe ? await observe(directory ?? session.directory ?? process.cwd()) : null;
      if (observation) cleanup.push(() => observation.close());

      // Workspace snapshot: a pre-collected git state wins; otherwise the
      // state is collected safely (graceful non-git degrade, never throws).
      const state = isPlainObject(gitState)
        ? gitState
        : await collectGitState(directory ?? session.directory ?? process.cwd());
      const head = state && typeof state.head === "string" ? state.head : null;

      // HEAD drift since the previous review round (SPEC_AMENDMENT.md §9):
      // the previous verdict becomes stale; a fresh review of the new
      // workspace does not inherit that stale state.
      const drift = session.checkDrift(head);

      let rawMessages = messages;
      let transcriptComplete = isMock && Array.isArray(messages) && !transcriptLoader;
      // A native hook's messages can be only the compacted current context.
      // Never let that nonempty list suppress complete durable retrieval.
      if ((!isMock || transcriptLoader || !messages?.length) && sessionID) {
        try {
          const hostContextData = await loadTranscript(sessionID, {
            directory: directory ?? session.directory ?? process.cwd(),
          });
          if (Array.isArray(hostContextData)) {
            rawMessages = hostContextData;
            transcriptComplete = true;
          }
        } catch { /* retain supplied context with an explicit completeness gap */ }
      }
      const userMessages = Array.isArray(rawMessages) ? extractUserMessages(rawMessages) : [];
      const beforeInput = inputBoundary(rawMessages, transcriptComplete);
      // P1 campaign objective (host-owned): durable provenance-labeled pointer
      // recorded ONLY from authentic user-role messages (origin "user");
      // peer/agent prose can never set or replace it. Set once from the first
      // authentic user message; later replacement stays a host-side decision.
      if (session.campaignObjective == null) {
        const firstAuthentic = userMessages.find(m => m && m.origin === "user"
          && typeof m.content === "string" && m.content.trim().length > 0);
        if (firstAuthentic) {
          session.setCampaignObjective({
            text: firstAuthentic.content,
            messageID: typeof firstAuthentic.messageID === "string" ? firstAuthentic.messageID : null,
            origin: "user",
            recordedAt: typeof firstAuthentic.timestamp === "string" ? firstAuthentic.timestamp : null,
          });
          try { await session.persist(); } catch { /* surfaced via §1 absence + coverage gap */ }
        }
      }
      // Bounded effective context (R5.3.1 §5): current compact/recovery,
      // recent assistant output, recent tool calls, provider-public
      // reasoning. Mechanical extraction from the same host transcript.
      const effectiveMessages = messages?.length ? messages : await loadEffectiveContext(sessionID, {
        directory: directory ?? session.directory ?? process.cwd(),
      });
      const effectiveContext = Array.isArray(effectiveMessages) ? extractEffectiveContext(effectiveMessages) : null;

      // Worker trace memory (P2): read-only, fail-open. Absence becomes a
      // coverage gap in the pack — never silent, never blocking.
      let traceMemory = null;
      try {
        traceMemory = await collectTrace({
          directory: directory ?? session.directory ?? process.cwd(),
          workerSessionID: sessionID,
          ...(traceStoreRoot ? { storeRoot: traceStoreRoot } : {}),
        });
      } catch {
        traceMemory = { available: false, reason: "trace bridge failed" };
      }

      function formatActionSummary(a) {
        const parts = [`${a.tool ?? "tool"} (${a.status})`];
        if (a.title) parts.push(`"${a.title}"`);
        if (a.callID) parts.push(`[${a.callID}]`);
        if (a.args) {
          try {
            const str = JSON.stringify(a.args);
            parts.push(`args: ${str.length > 120 ? str.slice(0, 117) + "..." : str}`);
          } catch {}
        }
        if (a.result !== undefined && a.result !== null) {
          try {
            const resStr = typeof a.result === "string" ? a.result : JSON.stringify(a.result);
            if (resStr) {
              parts.push(`-> ${resStr.length > 100 ? resStr.slice(0, 97) + "..." : resStr}`);
            }
          } catch {}
        }
        return parts.join(" ");
      }

      // Determine action entries & delta
      const recordedActions = (typeof sessionID === "string" ? workerActions.get(sessionID) : null) ?? [];
      let effectiveActions = requestedActions;
      if (!effectiveActions) {
        if (round > 1 && previousReview) {
          const prevTime = previousReview.timestamp ? new Date(previousReview.timestamp).getTime() : 0;
          const deltaList = recordedActions.filter((a) => a.timestamp >= prevTime);
          effectiveActions = {
            entries: deltaList.map(formatActionSummary),
            refs: [{ type: "previous-round", id: previousReview.reviewID, round: previousReview.round }],
          };
        } else {
          effectiveActions = {
            entries: recordedActions.map(formatActionSummary),
            refs: [],
          };
        }
      }

      // P5 loop closure: cite the trace-store evidence of the previous round
      // ONLY when verified receipt identities match that completed round.
      // The newest review ref can belong to a later failed invocation
      // (e.g. a timeout); unproven refs are never cited — a coverage gap is
      // recorded instead.
      let previousReviewTraceRef = null;
      let previousReviewTraceGap = null;
      if (previousReview) {
        previousReviewTraceRef = correlatePreviousReviewTraceRef(
          traceMemory?.available ? traceMemory.reviewRefs : undefined,
          previousReview,
        );
        if (!previousReviewTraceRef && traceMemory?.available) {
          previousReviewTraceGap =
            "previous review trace evidence lacks a unique verified identity match for the recorded completed round; timestamp proximity and the newest ref do not establish identity, so no ref is cited";
        }
      }

      const beforeCheckpoint = state?.isGit ? await snapshot(directory ?? session.directory ?? process.cwd()) : { available: false, reason: "not a git workspace" };
      const priorWorktreeChanged = beforeCheckpoint.available && previousReview?.boundary?.workspaceCheckpoint?.available
        && beforeCheckpoint.fingerprint !== previousReview.boundary.workspaceCheckpoint.fingerprint;

      // Interrupted-round continuation: a verdict-less round that ended
      // cancelled/timeout is continued by the next review request — the
      // persistent reviewer session resumes where it stopped instead of
      // paying a fresh full-pack round. Falls back to a fresh round when the
      // workspace moved (checkpoint fingerprint or git head drift vs the
      // interrupted round), the obligation is stale/inconclusive, or two
      // continuations already failed (loop guard). Reviewer-side transport
      // failures ("error") keep the established fresh-round contract.
      const pendingObligation = session.reviewObligation ?? null;
      const resumeAttempts = Number.isSafeInteger(pendingObligation?.resumeAttempts)
        ? pendingObligation.resumeAttempts : 0;
      const resume = pendingObligation
        && pendingObligation.state === "incomplete"
        && ["cancelled", "timeout"].includes(pendingObligation.reason)
        && typeof pendingObligation.reviewID === "string"
        && Number.isSafeInteger(pendingObligation.round)
        && resumeAttempts < 2
        && sameInputBoundary(pendingObligation.inputBoundary, beforeInput)
        && (!pendingObligation.gitHead || !head || pendingObligation.gitHead === head)
        && (!pendingObligation.checkpointFingerprint || (beforeCheckpoint.available
          && pendingObligation.checkpointFingerprint === beforeCheckpoint.fingerprint))
        ? {
            reviewID: pendingObligation.reviewID,
            round: pendingObligation.round,
            reason: pendingObligation.reason,
            attempts: resumeAttempts,
            head,
          }
        : null;
      const dispatchReviewID = resume ? resume.reviewID : reviewID;
      const dispatchRound = resume ? resume.round : round;
      // R5 (campaign 2026-09-21): a SAME-reviewID continuation preserves the
      // ORIGINAL attempt's model, restored explicitly from the recorded
      // attempt — never via silent sticky durable state. New dispatches keep
      // the fresh resolution (explicit picker > inherited parent > fallback).
      let dispatchModelFinal = dispatchModel;
      let modelSourceFinal = modelSource;
      let resumedModel = null;
      if (resume) {
        const priorAttempt = session.attempts.find(a => a.reviewID === resume.reviewID && a.model);
        if (priorAttempt?.model) {
          resumedModel = priorAttempt.model;
          dispatchModelFinal = priorAttempt.model;
          modelSourceFinal = "resumed-original";
        }
      }
      const previousInputChanged = previousReview?.boundary?.inputBoundary?.complete === true && beforeInput.complete
        && !sameInputBoundary(previousReview.boundary.inputBoundary, beforeInput);
      const previousStale = drift.drifted || priorWorktreeChanged || previousInputChanged || previousReview?.stale === true;

      // Change evidence (A1): deterministic per-file diff capture with an
      // inline budget; oversized files degrade to sha256 pins + expansion
      // commands. Untracked files are hashed explicitly. Failure is a
      // coverage gap, never silent.
      let changeEvidence = null;
      try {
        changeEvidence = await collectChangeEvidence({
          directory: directory ?? session.directory ?? process.cwd(),
          gitState: state,
        });
      } catch { changeEvidence = null; }

      // Execution evidence (A3): observed shell receipts from the bounded
      // process-local action capture. Mechanical extraction only.
      let executionEvidence = null;
      try {
        executionEvidence = extractExecutionEvidence(
          (typeof sessionID === "string" ? workerActions.get(sessionID) : null) ?? [],
        );
      } catch { executionEvidence = null; }

      // Environment evidence (A4): process runtime identity, no probes.
      const environmentEvidence = collectEnvironmentEvidence();
      const contextPack = buildContextPack({
        workerSessionID: sessionID,
        reviewerSessionID: session.reviewerSessionID,
        focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
        workerHandoff:
          typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
        questions: Array.isArray(questions) ? questions : undefined,
        claims: Array.isArray(claims) ? claims : undefined,
        why: typeof why === "string" && why.trim() ? why.trim() : undefined,
        changesSincePrevious:
          typeof changesSincePrevious === "string" && changesSincePrevious.trim()
            ? changesSincePrevious.trim()
            : undefined,
        effectiveContext,
        traceMemory,
        reviewID: dispatchReviewID,
        round: dispatchRound,
        // P1 §1 completeness: host-owned continuity renders authoritatively
        // in scope — never only via late runtime annotations.
        currentRound: Number.isSafeInteger(session.currentRound) ? session.currentRound : undefined,
        reviewObligation: session.reviewObligation,
        campaignObjective: session.campaignObjective,
        gitState: state,
        userMessages,
        actions: effectiveActions,
        changeEvidence,
        executionEvidence,
        environmentEvidence,
        // Shallow copy: the stored round object is never mutated with
        // derived data.
        previousReview:
          previousReview && previousReviewTraceRef
            ? { ...previousReview, trace_ref: previousReviewTraceRef, ...(previousStale ? { stale: true } : {}) }
            : previousReview ? { ...previousReview, ...(previousStale ? { stale: true } : {}) } : null,
        directory: directory ?? session.directory ?? process.cwd(),
      });
      if (!transcriptComplete) contextPack.coverageGaps.push("complete durable worker transcript unavailable; do not infer absence of earlier requirements");
      contextPack.boundary.workspaceCheckpoint = beforeCheckpoint;
      contextPack.boundary.inputBoundary = beforeInput;
      if (previousInputChanged) contextPack.coverageGaps.push("delivered worker input changed since the previous review; that verdict covers the earlier scope");
      if (!beforeCheckpoint.available) contextPack.coverageGaps.push("workspace checkpoint comparison unavailable; current files are not frozen for review");
      if (priorWorktreeChanged) contextPack.coverageGaps.push("worktree contents changed since the previous review; that previous verdict is stale");
      contextPack.coverageGaps.push("action summaries are a bounded process-local observation; use bound full transcript and trace refs for exact history");
      if (!Array.isArray(effectiveMessages)) contextPack.coverageGaps.push("current effective context unavailable");
      if (previousReviewTraceGap) contextPack.coverageGaps.push(previousReviewTraceGap);
      if (drift.drifted) {
        contextPack.coverageGaps.push(
          `git HEAD drifted from ${drift.previousHead} to ${drift.currentHead} since previous review`,
        );
      }
      // A1: change evidence absence is a gap, never silent.
      if (state?.isGit && changeEvidence === null) {
        contextPack.coverageGaps.push("per-file change evidence could not be collected; verify the diff yourself with git commands");
      }
      // A3: execution evidence absence is a gap when the worker claims tests.
      if (state?.isGit && (executionEvidence === null || executionEvidence.length === 0)) {
        contextPack.coverageGaps.push("no observed shell command receipts in the bounded action window; worker claims about test runs are UNVERIFIED until you observe receipts yourself via review_context_search or trace_find");
      }

      // P5 pre-dispatch host lifecycle: resolve the dispatch model limit,
      // record lifetime billing separately from context occupancy. The core
      // final-request owner handles native/ACP pressure before any dispatch. This runs only on the real host
      // dispatch path, never on unrelated turns.
      let hostRotatedThisDispatch = false;
      let hostPressureAssessment = null;
      let hostPackTooLarge = null;
      const hostWorkerContext = typeof requestedContext === "string" && requestedContext
        ? requestedContext
        : typeof workerContext === "string"
          ? workerContext
          : undefined;
      if (!isMock && typeof session.hostSessionID === "function" && session.hostSessionID()) {
        const plannedChars = plannedPromptChars({
          resume,
          focus,
          handoff,
          why,
          workerContext: hostWorkerContext,
          sessionID,
          callID,
          messageID,
          contextPack,
        });
        hostPressureAssessment = await assessDispatchPressure({
          session,
          model: dispatchModelFinal,
          directory: directory ?? session.directory ?? process.cwd(),
          promptChars: plannedChars,
        });
        session.hostLastPressure = normalizeHostPressure({
          ...hostPressureAssessment,
          at: new Date().toISOString(),
        });
        if (hostPressureAssessment.recommendation === "rotate") {
          // Distinguish accumulation from an oversized single pack before
          // touching transport: a fresh generation that still cannot fit is a
          // terminal pack problem, not a rotation problem.
          const dispatchChars = resume
            ? rotatedPromptChars({ resume, focus, handoff, why, contextPack })
            : plannedPromptChars({
                resume: null,
                focus,
                handoff,
                why,
                workerContext: hostWorkerContext,
                sessionID,
                callID,
                messageID,
                contextPack,
              });
          const freshFit = assessHostPressure({
            contextLimitTokens: hostPressureAssessment.contextLimitTokens,
            currentUsedTokens: 0,
            nextPromptChars: dispatchChars,
            reservedOutputTokens: hostPressureAssessment.reservedOutputTokens,
            safetyMarginTokens: hostPressureAssessment.safetyMarginTokens ?? undefined,
            softRatio: hostPolicy.softRatio,
            ...(hostPolicy.charsPerToken ? { charsPerToken: hostPolicy.charsPerToken } : {}),
          });
          if (freshFit.pressure === "critical") {
            hostPressureAssessment = { ...hostPressureAssessment, ...freshFit, usageBasis: "fresh-host-generation" };
            session.hostLastPressure = normalizeHostPressure({
              ...hostPressureAssessment,
              at: new Date().toISOString(),
            });
            hostPackTooLarge = `REVIEW_CONTEXT_PACK_TOO_LARGE: the self-contained dispatch prompt cannot safely fit the selected model context even in a fresh host session (limit=${hostPressureAssessment.contextLimitTokens ?? "unknown"}, estimated_next=${hostPressureAssessment.estimatedNextTokens ?? "unknown"}, reserved_output=${hostPressureAssessment.reservedOutputTokens ?? "unknown"}, safety_margin=${hostPressureAssessment.safetyMarginTokens ?? "unknown"})`;
          } else {
            const rotated = await session.rotateHostSession({
            reason: "context-pressure",
            reviewID: dispatchReviewID,
            round: dispatchRound,
            model: dispatchModelFinal,
            modelSource: modelSourceFinal,
            usageBefore: hostPressureAssessment.currentUsedTokens,
            projectedUsage: hostPressureAssessment.projectedUsageTokens,
            contextLimit: hostPressureAssessment.contextLimitTokens,
            directory: directory ?? session.directory ?? process.cwd(),
            agent: reviewer.agent,
          });
          hostRotatedThisDispatch = true;
          contextPack.boundary.reviewerSessionID = session.reviewerSessionID;
          contextPack.coverageGaps.push(`reviewer host session rotated before dispatch for context pressure (${rotated.from} -> ${rotated.to}); durable rounds, attempts, obligation, and routing are unchanged`);
          if (log) log("gate.reviewer-host-rotated", {
            workerSessionID: sessionID,
            from: rotated.from,
            to: rotated.to,
            generation: rotated.generation,
            reason: "context-pressure",
            reviewID: dispatchReviewID,
            round: dispatchRound,
            model: dispatchModelFinal,
            modelSource: modelSourceFinal,
          });
          hostPressureAssessment = await assessDispatchPressure({
            session,
            model: dispatchModelFinal,
            directory: directory ?? session.directory ?? process.cwd(),
            promptChars: dispatchChars,
          });
          session.hostLastPressure = normalizeHostPressure({
            ...hostPressureAssessment,
            at: new Date().toISOString(),
          });
          if (hostPressureAssessment.pressure === "critical") {
            hostPackTooLarge = `REVIEW_CONTEXT_PACK_TOO_LARGE: the self-contained dispatch prompt cannot safely fit the selected model context even in a fresh host session (limit=${hostPressureAssessment.contextLimitTokens ?? "unknown"}, estimated_next=${hostPressureAssessment.estimatedNextTokens ?? "unknown"}, reserved_output=${hostPressureAssessment.reservedOutputTokens ?? "unknown"}, safety_margin=${hostPressureAssessment.safetyMarginTokens ?? "unknown"})`;
          }
        }
      }
      }

      // Per-round reviewer scratch: lazily created before dispatch and
      // removed when the round completes. A scratch failure never blocks the
      // review; the scratch tools then report "no active review round".
      let scratchRound = null;
      if (scratch && typeof scratch.beginRound === "function" && !isMock &&
          session.reviewerSessionID && !session.reviewerSessionID.startsWith("ses_rev_")) {
        try {
          scratchRound = await scratch.beginRound({
            workerSessionID: sessionID,
            reviewerSessionID: session.reviewerSessionID,
            reviewID: dispatchReviewID,
            round: dispatchRound,
            workspaceDir: directory ?? session.directory ?? process.cwd(),
            observationID: observation?.id,
          });
        } catch (error) {
          if (log) log("gate.scratch-unavailable", { reason: error instanceof Error ? error.message : String(error) });
        }
      }

      const previousObligation = session.reviewObligation;
      if (previousObligation) {
        contextPack.coverageGaps.push(obligationContext(previousObligation));
        if (previousObligation.checkpointFingerprint && beforeCheckpoint.available &&
            previousObligation.checkpointFingerprint !== beforeCheckpoint.fingerprint) {
          contextPack.coverageGaps.push("workspace changed since the incomplete required review; previous evidence may be stale; inspect the current delta");
        }
      }

      let decision;
      let roundChecks = [];
      try {
        await session.beginReview({ reviewID: dispatchReviewID, round: dispatchRound, focus, model: dispatchModelFinal,
          checkpointFingerprint: beforeCheckpoint.available ? beforeCheckpoint.fingerprint : null, gitHead: head,
          observationID: observation?.id,
          inputBoundary: beforeInput,
          ...(resume ? { resumeAttempts: resume.attempts } : {}) });
        if (signal?.aborted) throw Object.assign(new Error("review cancelled before dispatch"), { code: "ECANCELLED" });
        if (hostPackTooLarge) {
          decision = {
            executionState: "error",
            verdict: null,
            cause: "context-pack-too-large",
            reason: hostPackTooLarge,
            reviewID: dispatchReviewID,
            model: dispatchModelFinal,
            modelSource: modelSourceFinal,
          };
        } else {
          const dispatchResume = resume ? { ...resume, ...(hostRotatedThisDispatch ? { hostRotated: true } : {}) } : null;
          const reviewRequest = {
            signal,
            focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
            handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
            why: typeof why === "string" && why.trim() ? why.trim() : undefined,
            sessionID,
            reviewerSessionID: session.reviewerSessionID,
            workspaceDir: directory ?? session.directory ?? process.cwd(),
            callID,
            messageID,
            requestedModel: dispatchModelFinal,
            modelSource: modelSourceFinal,
            workerContext: hostWorkerContext,
            reviewID: dispatchReviewID,
            ...(dispatchResume ? { resume: dispatchResume } : {}),
            contextPack,
          };
          decision = await reviewer.review(reviewRequest);
          // P5 provider-overflow recovery: one rotation plus one bounded retry
          // for a verified context overflow, preserving reviewID/round/model.
          // Rate limits, auth/provider errors, timeouts, and cancellations are
          // never treated as context pressure.
          if (!isMock && !hostRotatedThisDispatch && decision?.executionState === "error") {
            const failure = decideHostFailureAction({
              executionState: decision.executionState,
              cause: decision.cause,
              reason: decision.reason,
              alreadyRotated: false,
            });
            if (failure.action === "rotate-and-retry") {
              // Keep authentic check receipts from the old attempt before its
              // disposable scratch closes; canonical tool history stays owned
              // by that old host session. New tools bind only the new host.
              if (scratchRound) {
                roundChecks.push(...(scratch.listChecks?.(session.reviewerSessionID) ?? []));
                await scratch.endRound(session.reviewerSessionID);
                scratchRound = null;
              }
              session.recordAttempt({
                reviewID: typeof decision.reviewID === "string" ? decision.reviewID : dispatchReviewID,
                callID,
                messageID,
                model: typeof decision.model === "string" ? decision.model : dispatchModelFinal,
                modelSource: typeof decision.modelSource === "string" && decision.modelSource.length > 0
                  ? decision.modelSource
                  : modelSourceFinal,
                executionState: "error",
                verdict: null,
                cause: decision.cause,
                reason: decision.reason,
                durationMs: Date.now() - startTime,
                boundary: contextPack.boundary,
              });
              const rotated = await session.rotateHostSession({
                reason: "provider-context-overflow-recovery",
                reviewID: dispatchReviewID,
                round: dispatchRound,
                model: dispatchModelFinal,
                modelSource: modelSourceFinal,
                usageBefore: hostPressureAssessment?.currentUsedTokens ?? null,
                projectedUsage: hostPressureAssessment?.projectedUsageTokens ?? null,
                contextLimit: hostPressureAssessment?.contextLimitTokens ?? null,
                directory: directory ?? session.directory ?? process.cwd(),
                agent: reviewer.agent,
              });
              hostRotatedThisDispatch = true;
              identity.markReviewerSession(session.reviewerSessionID, { source: "host-rotation", workerSessionID: sessionID, persist: true });
              if (scratch?.beginRound) {
                try { scratchRound = await scratch.beginRound({ workerSessionID: sessionID,
                  reviewerSessionID: session.reviewerSessionID, reviewID: dispatchReviewID, round: dispatchRound,
                  workspaceDir: directory ?? session.directory ?? process.cwd(), observationID: observation?.id }); }
                catch { contextPack.coverageGaps.push("review scratch unavailable after host rotation; checks cannot be assumed to have run"); }
              }
              contextPack.boundary.reviewerSessionID = session.reviewerSessionID;
              contextPack.coverageGaps.push(`reviewer host session rotated after verified provider context overflow (${rotated.from} -> ${rotated.to}); retrying the same reviewID/round/model once with a self-contained pack`);
              if (log) log("gate.reviewer-host-rotated", {
                workerSessionID: sessionID,
                from: rotated.from,
                to: rotated.to,
                generation: rotated.generation,
                reason: "provider-context-overflow-recovery",
                reviewID: dispatchReviewID,
                round: dispatchRound,
                model: dispatchModelFinal,
                modelSource: modelSourceFinal,
              });
              const retryResume = resume ? { ...resume, hostRotated: true } : null;
              const retryChars = resume
                ? rotatedPromptChars({ resume, focus, handoff, why, contextPack })
                : plannedPromptChars({
                    resume: null,
                    focus,
                    handoff,
                    why,
                    workerContext: hostWorkerContext,
                    sessionID,
                    callID,
                    messageID,
                    contextPack,
                  });
              hostPressureAssessment = await assessDispatchPressure({
                session,
                model: dispatchModelFinal,
                directory: directory ?? session.directory ?? process.cwd(),
                promptChars: retryChars,
              });
              session.hostLastPressure = normalizeHostPressure({
                ...hostPressureAssessment,
                at: new Date().toISOString(),
              });
              if (hostPressureAssessment.pressure === "critical") {
                decision = {
                  executionState: "error",
                  verdict: null,
                  cause: "context-pack-too-large",
                  reason: `REVIEW_CONTEXT_PACK_TOO_LARGE: the self-contained retry prompt cannot safely fit the selected model context even in a fresh host session (limit=${hostPressureAssessment.contextLimitTokens ?? "unknown"}, estimated_next=${hostPressureAssessment.estimatedNextTokens ?? "unknown"}, reserved_output=${hostPressureAssessment.reservedOutputTokens ?? "unknown"}, safety_margin=${hostPressureAssessment.safetyMarginTokens ?? "unknown"})`,
                  reviewID: dispatchReviewID,
                  model: dispatchModelFinal,
                  modelSource: modelSourceFinal,
                };
              } else {
                decision = await reviewer.review({
                  ...reviewRequest,
                  reviewerSessionID: session.reviewerSessionID,
                  ...(retryResume ? { resume: retryResume } : {}),
                  contextPack,
                });
                const exhausted = decideHostFailureAction({ executionState: decision?.executionState,
                  cause: decision?.cause, reason: decision?.reason, alreadyRotated: true });
                if (exhausted.action === "fail") decision = { ...decision, executionState: "error", verdict: null,
                  cause: "context-pack-too-large", reason: `REVIEW_CONTEXT_PACK_TOO_LARGE: ${decision.reason}` };
              }
            }
          }
        }
      // Host-known mechanical evidence: check receipts executed in this
      // round are attached by the gateway from the scratch registry — the
      // model never supplies them. Read before the round scratch is removed.
      try {
        if (scratch && typeof scratch.listChecks === "function" && session.reviewerSessionID) {
          roundChecks.push(...(scratch.listChecks(session.reviewerSessionID) ?? []));
        }
      } catch {
        contextPack.coverageGaps.push("host mechanical check registry unavailable; missing receipts do not prove checks did not run");
      }
      } catch (error) {
        await session.settleReview({ reviewID: dispatchReviewID, boundary: contextPack.boundary,
          executionState: error?.code === "ECANCELLED" || error?.name === "AbortError" ? "cancelled" :
            error?.code === "ETIMEDOUT" ? "timeout" : "error", verdict: null,
          ...(resume ? { resumed: true } : {}) }).catch(() => {});
        throw error;
      } finally {
        if (scratchRound) {
          try {
            await scratch.endRound(session.reviewerSessionID);
          } catch {
            // Scratch cleanup never breaks a review outcome.
          }
        }
      }

      const afterCheckpoint = beforeCheckpoint.available ? await snapshot(directory ?? session.directory ?? process.cwd()) : beforeCheckpoint;
      let afterInput = beforeInput;
      if (beforeInput.complete && !signal?.aborted && (!isMock || transcriptLoader) && sessionID) {
        try {
          const latest = await loadTranscript(sessionID, { directory: directory ?? session.directory ?? process.cwd(), timeoutMs: 5000 });
          afterInput = inputBoundary(latest, Array.isArray(latest));
        } catch { afterInput = inputBoundary(null, false); }
      }
      const inputChanged = beforeInput.complete && afterInput.complete && !sameInputBoundary(beforeInput, afterInput);
      const inputLost = beforeInput.complete && !afterInput.complete;
      if (inputChanged) contextPack.coverageGaps.push("delivered worker input changed during review; this verdict covers the earlier scope and is stale");
      if (inputLost) contextPack.coverageGaps.push("end-of-review delivered input check failed; requirement freshness could not be verified");
      const observationResult = observation ? await observation.finish() : null;
      // All asynchronous freshness checks finish before the final cancellation
      // gate. Result construction, round recording, and the obligation state
      // transition below are synchronous until settleReview persists them.
      if (signal?.aborted) decision = { ...decision, executionState: "cancelled", verdict: null, cause: "cancelled",
        reason: "review cancelled before settlement; late output cannot clear the obligation" };
      const changedDuringReview = Boolean(observationResult?.changed) ||
        (beforeCheckpoint.available && afterCheckpoint.available && beforeCheckpoint.fingerprint !== afterCheckpoint.fingerprint);
      // "Lost" means a checkpoint that existed went away; a workspace that
      // never had one (non-git directory) is a pre-existing, separately
      // reported coverage gap (see beforeCheckpoint.available above), not a
      // freshness failure. Folding the two together used to fail-closed a
      // looks_good verdict in every non-git directory even when nothing
      // changed during the review.
      const checkpointLost = beforeCheckpoint.available &&
        (Boolean(observation && !observationResult?.available) || !afterCheckpoint.available);
      if (changedDuringReview) contextPack.coverageGaps.push("workspace changed during this review; verdict applies to an earlier checkpoint and is stale");
      if (checkpointLost) contextPack.coverageGaps.push("end-of-review workspace check failed; freshness could not be verified");
      const durationMs = Date.now() - startTime;
      const executionModel = decision?.model ?? dispatchModelFinal;
      const executionModelSource =
        typeof decision?.modelSource === "string" && decision.modelSource.length > 0
          ? decision.modelSource
          : modelSourceFinal;
      const executionState = executionStateOf(decision);

      // R5.3.4 §28: the reviewer session transcript is the single authority
      // for the chronological event stream. It is NOT copied into the tool
      // result (large metadata broke host delivery — "Tool result missing"
      // bisection, 2026-09-12); the TUI reads the session live through the
      // host client using boundary.reviewerSessionID + snapshotTime.

      const rawVerdict = executionState === "completed" && typeof decision?.verdict === "string"
        ? decision.verdict
        : "";
      const verdict = ACCEPTED_VERDICTS.has(rawVerdict) ? rawVerdict : null;

      const { completionState, taskStatus } = completionGate({ executionState, verdict,
        stale: changedDuringReview || checkpointLost || inputChanged || inputLost, reviewObligation: session.reviewObligation });

      const result = {
        executionState,
        verdict,
        reason:
          typeof decision?.reason === "string" && decision.reason.length > 0
            ? decision.reason
            : executionState === "timeout"
              ? "the reviewer did not finish within its time budget"
              : "review did not produce a verdict",
        reviewID: typeof decision?.reviewID === "string" ? decision.reviewID : dispatchReviewID,
        round: dispatchRound,
        boundary: contextPack.boundary,
        actions: contextPack.actions,
        previousReview: contextPack.previousReview,
        completionState,
        taskStatus,
      };
      if (resume) { result.resumed = true; result.resumedFrom = resume.reviewID; result.resumeReason = resume.reason;
        // §6 observability: the resumed round's restored model is explicit.
        result.resumedModel = resumedModel ?? executionModel;
        result.persistedPriorModel = resumedModel ?? null; }
      if (hostPressureAssessment) {
        const lastRotation = session.hostRotations.length > 0
          ? session.hostRotations[session.hostRotations.length - 1]
          : null;
        result.hostLifecycle = {
          sessionID: session.reviewerSessionID,
          generation: session.hostGeneration,
          model: executionModel,
          modelSource: executionModelSource,
          contextLimit: hostPressureAssessment.contextLimitTokens,
          estimatedUsed: hostPressureAssessment.currentUsedTokens,
          estimatedNext: hostPressureAssessment.estimatedNextTokens,
          pressure: hostPressureAssessment.pressure,
          rotated: hostRotatedThisDispatch,
          lastRotationReason: lastRotation?.reason ?? null,
        };
      }
      if (typeof decision?.feedback === "string") result.feedback = decision.feedback;
      if (typeof decision?.cause === "string") result.cause = decision.cause;
      if (contextPack.why) result.why = contextPack.why;
      result.modelSource = executionModelSource;
      if (changedDuringReview || checkpointLost || inputChanged || inputLost) result.stale = true;
      result.inputComparison = { before: beforeInput, after: afterInput, changed: inputChanged,
        verified: beforeInput.complete && afterInput.complete && !inputChanged && !signal?.aborted };
      result.checkpointComparison = { before: beforeCheckpoint, after: afterCheckpoint,
        changed: changedDuringReview, verified: beforeCheckpoint.available && afterCheckpoint.available && !changedDuringReview && !checkpointLost,
        ...(observationResult ? { observation: observationResult } : { coverage: "endpoint-only; intermediate changes are not excluded" }) };

      session.recordAttempt({
        reviewID: result.reviewID,
        callID,
        messageID,
        model: executionModel,
        modelSource: executionModelSource,
        executionState,
        verdict,
        cause: result.cause,
        reason: result.reason,
        durationMs,
        boundary: contextPack.boundary,
      });

      // Only a completed verdict round is recorded in the persistent
      // session (R5.3.1): a timeout or error is a mechanical outcome, not a
      // review the next round should treat as the previous verdict.
      if (executionState === "completed" && verdict !== null) {
        session.recordRound({
          round: dispatchRound,
          reviewID: result.reviewID,
          verdict,
          reason: result.reason,
          feedback: typeof decision?.feedback === "string" ? decision.feedback : undefined,
          cause: typeof decision?.cause === "string" ? decision.cause : undefined,
          gitHead: head,
          stale: result.stale === true,
          boundary: contextPack.boundary,
          model: executionModel,
          modelSource: executionModelSource,
          callID,
          messageID,
          durationMs,
        });
      } else {
        result.round = null;
        delete result.actions;
        delete result.previousReview;
      }

      try { await session.settleReview(result); } catch (error) {
        result.executionState = "error"; result.verdict = null;
        result.cause = "obligation-persistence"; result.reason = error.message;
      }
      Object.assign(result, completionGate({ ...result, reviewObligation: session.reviewObligation }));
      result.reviewObligation = session.reviewObligation;
      // Mechanical-evidence annotation only: prose claims stay assertions;
      // a claim is mechanically supported only when a registry receipt with
      // a matching checkID backs it. Never clears obligations, never gates
      // the verdict (see §13: looks_good without receipts stays possible).
      result.mechanicalEvidence = (Array.isArray(roundChecks) ? roundChecks : []).map(receipt => ({ ...receipt,
        currentCandidateApplicable: !result.stale && afterCheckpoint.available &&
          receipt.candidate?.workspaceAfter === afterCheckpoint.fingerprint && receipt.candidate?.workspaceUnchanged === true,
      }));

      const projection = buildReviewProjection({
        reviewID: result.reviewID,
        round: dispatchRound,
        model: executionModel,
        executionState: result.executionState,
        verdict: result.verdict,
        reason: result.reason,
        feedback: result.feedback,
        durationMs,
        stale: result.stale,
        boundary: contextPack.boundary,
        focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
        handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
        questions: Array.isArray(questions) && questions.length ? questions : undefined,
        claims: Array.isArray(claims) && claims.length ? claims : undefined,
        coverageGaps: contextPack.coverageGaps,
        reasoning: decision?.reasoning,
        tools: decision?.tools,
        completionState: result.completionState,
        taskStatus: result.taskStatus,
      });
      let parsedModel = null;
      try {
        parsedModel = splitModel(executionModel);
      } catch {
        parsedModel = { providerID: "unknown", id: executionModel };
      }
      result.projection = projection;
      result.durationMs = durationMs;
      result.model = executionModel;
      result.modelSource = executionModelSource;
      result.provider = parsedModel.providerID;
      result.modelID = parsedModel.id;
      if (parsedModel.variant) {
        result.variant = parsedModel.variant;
      }
      if (Array.isArray(questions) && questions.length) result.questions = questions;
      if (Array.isArray(claims) && claims.length) result.claims = claims;

      remember({ phase: executionState === "completed" ? "reviewed" : `review-${executionState}`, sessionID, result });
      if (log) log(`gate.review-${executionState}`, result);
      return result;
  }

  return {
    /** Bounded log of gate decisions and observed results (newest last). */
    observed,

    /** Persistent Reviewer session registry (one per worker session). */
    sessions,

    /**
     * Get the persistent ReviewerSession for a worker session.
     * @param {string} workerSessionID
     * @returns {import("./session-memory.js").ReviewerSession | null}
     */
    getSession: (workerSessionID) => sessions.get(workerSessionID),

    /**
     * Resolve the DURABLE ReviewerSession for a worker session without
     * creating one: in-memory registry first, then disk revival. This is
     * the host-owned source of round continuity (currentRound, rounds[],
     * reviewObligation) used by the review-request gate.
     *
     * Fail-closed contract: `available: false` means durable state exists
     * on disk but is unreadable/corrupt — the host truly cannot recover
     * prior state, and round-2+ continuity cannot be established. An
     * absent record (never reviewed) is `available: true, session: null`.
     *
     * @param {string | null | undefined} workerSessionID
     * @returns {Promise<{available: boolean, session: import("./session-memory.js").ReviewerSession | null, reason?: string}>}
     */
    async getDurableSession(workerSessionID) {
      if (typeof workerSessionID !== "string" || workerSessionID.length === 0) {
        return { available: true, session: null };
      }
      try {
        const session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false });
        return { available: true, session: session ?? null };
      } catch (error) {
        return {
          available: false,
          session: null,
          reason: error instanceof Error ? error.message : String(error),
        };
      }
    },
    getReviewObligation: async (workerSessionID) => (await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }))?.reviewObligation ?? null,
    /**
     * Bounded projection of the latest recorded review round for the worker's
     * per-turn context. A conclusive changes_requested clears the obligation,
     * so without this the findings survived only as one tool result that native
     * or ACP compaction may summarize away. Authority stays with the round record.
     */
    getLastReview: async (workerSessionID) => {
      const round = (await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }))?.getLastReview?.()
      if (!round) return null
      const clip = (text, max) => typeof text === "string" && text.length > 0
        ? (text.length > max ? { text: text.slice(0, max), clipped: true, chars: text.length } : { text, clipped: false })
        : null
      return {
        reviewID: round.reviewID, round: round.round, verdict: round.verdict, stale: round.stale === true,
        open: !["looks_good", "pass"].includes(round.verdict) || round.stale === true,
        reason: clip(round.reason, 1_000), feedback: clip(round.feedback, 4_000),
        recorded_at: round.timestamp ?? null, model: round.model ?? null,
        source: { callID: round.callID ?? null, messageID: round.messageID ?? null },
        recovery: "Full review output is the review tool result with this callID; trace_find(tool=\"review\") retrieves it after compaction.",
      }
    },
    deleteSession: (workerSessionID) => sessions.delete(workerSessionID),
    interruptReview: (workerSessionID, { unscopedOnly = false } = {}) => {
      for (const entry of activeReviews.get(workerSessionID) ?? []) {
        if (!unscopedOnly || !entry.hostSignal) entry.controller.abort();
      }
    },

    /**
     * Reset (drop) the persistent ReviewerSession for a worker session.
     * @param {string} workerSessionID
     * @returns {boolean} true when a session was dropped
     */
    resetSession: (workerSessionID) => sessions.reset(workerSessionID),

    /**
     * `tool.execute.before` hook.
     *
     * Ordinary worker tools pass through directly — this is NOT where the
     * reviewer is triggered (that path was removed in R1). Only reviewer
     * sessions are policed: permission denials and the `review` recursion
     * guard throw {@link GateDeniedError} before any tool executes.
     */
    async beforeToolExecute(input = {}, output = {}) {
      const tool = toolNameOf(input);
      const sessionID = sessionIDOf(input);

      // Recursion guard + permission boundary apply to reviewer sessions only.
      // Worker (and unknown) sessions pass through untouched: the worker
      // decides when to call `review`; nothing here consumes review tokens.
      if (sessionID === null || !identity.isReviewerSession(sessionID)) {
        // Exception (R5.3.1 §7): the reviewer-only retrieval and scratch
        // tools are deterministically denied to every non-reviewer session —
        // they expose the bound worker transcript or a writable sandbox and
        // carry no worker use case.
        if (REVIEWER_ONLY_TOOLS.has(tool)) {
          const decision = {
            cause: "reviewer-only-tool",
            reason: `${tool} is available only to the bound reviewer session (called by ${sessionID ?? "unknown session"})`,
          };
          remember({ phase: "denied", tool, sessionID, decision });
          if (log) log("gate.denied", decision);
          throw new GateDeniedError(decision);
        }
        remember({ phase: "passed-through", tool, sessionID });
        if (log) log("gate.pass-through", { tool, sessionID });
        return output;
      }

      // A reviewer session can never request another review.
      if (tool === REVIEW_TOOL_NAME) {
        const decision = {
          cause: "review-recursion",
          reason: "reviewer sessions cannot request a review (recursion guard)",
        };
        remember({ phase: "denied", tool, sessionID, decision });
        if (log) log("gate.denied", decision);
        throw new GateDeniedError(decision);
      }

      // The reviewer session is not unregulated: the deterministic reviewer
      // permission policy still applies. Unknown/missing tool names fail safe
      // to denied.
      const args =
        isPlainObject(output) && output.args !== undefined
          ? output.args
          : isPlainObject(input) && input.args !== undefined
            ? input.args
            : isPlainObject(input) && isPlainObject(input.input)
              ? input.input
              : {};
      const check = checkReviewerTool(tool, args, {
        safeEnvRead: typeof safeEnvRead === "function" && safeEnvRead() === true,
        safeEnvGrep: typeof safeEnvGrep === "function" && safeEnvGrep() === true,
      });
      if (!check.allowed) {
        const decision = {
          cause: "reviewer-permissions",
          code: check.code,
          route: check.route ?? null,
          reason: `reviewer role cannot run ${tool ?? "(unnamed tool)"}: ${check.reason}`,
        };
        remember({ phase: "denied", tool, sessionID, decision });
        if (log) log("gate.denied", decision);
        throw new GateDeniedError(decision);
      }

      remember({
        phase: "bypassed",
        tool,
        sessionID,
        reason: "reviewer session bypasses review (recursion guard)",
      });
      return output;
    },

    /**
     * Explicit review handler for the native `review` tool.
     *
     * This is the ONLY model-audit path: it exists because the worker
     * explicitly requested a review. No review request is ever created for
     * ordinary tool calls.
     *
     * R5.3.1 execution semantics: the result always carries
     * `executionState` (`disabled` | `completed` | `timeout` | `error` |
     * `cancelled`). `verdict` is non-null ONLY for `completed`. When review
     * is OFF the handler returns `executionState: "disabled"` with
     * `verdict: null` — it never revives or creates a ReviewerSession,
     * never builds a Context Pack, and consumes no reviewer tokens.
     *
     * @param {object} [request]
     * @param {string | null} [request.sessionID] worker session ID (host-provided)
     * @param {string | null} [request.callID] review tool call ID (host-provided)
     * @param {string | null} [request.messageID] message ID (host-provided)
     * @param {string | undefined} [request.focus] optional review focus (model input)
     * @param {string | undefined} [request.handoff] the worker LLM's own
     *   natural-language handoff (model input; marked UNVERIFIED CLAIM)
     * @param {string | undefined} [request.workerContext] worker context
     *   (falls back to the gateway's static `workerContext`)
     * @param {string | undefined} [request.workspaceDir] workspace directory
     *   for the review snapshot (falls back to the session's directory, then
     *   `process.cwd()`)
     * @param {unknown[]} [request.messages] host message list for the worker
     *   session (user messages are extracted verbatim for the Context Pack)
     * @param {object | undefined} [request.gitState] pre-collected git state
     *   (from collectGitState); collected from the workspace when absent
     * @returns {Promise<{executionState: string, verdict: string | null,
     *                    feedback?: string, reason: string, reviewID: string,
     *                    round?: number, boundary?: object, stale?: boolean,
     *                    cause?: string, disabled?: boolean, projection: object,
     *                    durationMs: number, model: string}>}
     * @throws {GateDeniedError} when a reviewer session attempts a review
     *   (recursion guard). Never throws on a review outcome:
     *   `changes_requested` is returned as a normal result.
     */
    async executeReview(request = {}) {
      // Native tool calls can run concurrently. Reserve synchronously before
      // revival/round capture so one worker never steers two prompts into its
      // persistent reviewer at once. Different workers remain independent.
      const key = typeof request.sessionID === "string" && request.sessionID.length > 0 ? request.sessionID : "default";
      const previous = reviewTails.get(key) ?? Promise.resolve();
      let release;
      const finished = new Promise(resolve => { release = resolve; });
      // A cancelled caller can leave the queue immediately, but its successors
      // must still wait for the earlier active review's admission slot.
      const tail = previous.then(() => finished);
      reviewTails.set(key, tail);
      void tail.then(() => { if (reviewTails.get(key) === tail) reviewTails.delete(key); });
      const controller = new AbortController();
      const entry = { controller, hostSignal: Boolean(request.signal) };
      const pending = activeReviews.get(key) ?? new Set();
      pending.add(entry);
      activeReviews.set(key, pending);
      const signal = request.signal ? AbortSignal.any([request.signal, controller.signal]) : controller.signal;
      const cleanup = [];
      let stopWaiting;
      try {
        await new Promise((resolve, reject) => {
          stopWaiting = () => reject(Object.assign(new Error("review cancelled before dispatch"), { code: "ECANCELLED" }));
          signal.addEventListener("abort", stopWaiting, { once: true });
          previous.then(resolve, reject);
          if (signal.aborted) stopWaiting();
        });
        if (signal.aborted) throw Object.assign(new Error("review cancelled before dispatch"), { code: "ECANCELLED" });
        return await executeReview({ ...request, signal, cleanup });
      } finally {
        if (stopWaiting) signal.removeEventListener("abort", stopWaiting);
        for (const close of cleanup) close();
        pending.delete(entry);
        if (pending.size === 0) activeReviews.delete(key);
        release();
      }
    },

    /**
     * `tool.execute.after` hook: observe the result of an execution. Pure
     * observation — never executes, never opens a review on its own.
     *
     * Normalizes the real OpenCode V2 hook payload shapes, which may arrive on
     * either hook parameter:
     *   - { tool, sessionID, callID, args }   (hook input / call context)
     *   - { title, output, metadata }         (tool result part)
     *   - { status, result, error }           (completed / failed execution)
     * Missing or unexpected fields are tolerated and never throw.
     */
    async afterToolExecute(input = {}, output = {}) {
      const a = isPlainObject(input) ? input : {};
      let b = output;
      if (typeof b === "string") b = { output: b };
      else if (!isPlainObject(b)) b = {};

      const tool = toolNameOf(a) ?? toolNameOf(b);
      const sessionID = sessionIDOf(a) ?? sessionIDOf(b);
      const callID =
        firstStringOf(a, ["callID", "toolCallID", "id"]) ??
        firstStringOf(b, ["callID", "toolCallID", "id"]) ??
        null;
      const title = firstStringOf(a, ["title"]) ?? firstStringOf(b, ["title"]);

      const error = a.error ?? b.error;
      const status = firstStringOf(a, ["status"]) ?? firstStringOf(b, ["status"]);

      // Result: an explicit `result` wins; then the tool `output` (which is a
      // string for text tools); then `metadata`.
      let result;
      if (b.result !== undefined || a.result !== undefined) {
        result = b.result !== undefined ? b.result : a.result;
      } else if (b.output !== undefined || a.output !== undefined) {
        result = b.output !== undefined ? b.output : a.output;
      } else if (b.metadata !== undefined || a.metadata !== undefined) {
        result = b.metadata !== undefined ? b.metadata : a.metadata;
      } else {
        result = null;
      }

      const effectiveStatus =
        status ?? (error !== undefined && error !== null ? "error" : "completed");
      const phase = effectiveStatus === "error" ? "observed-error" : "observed";
      const args =
        isPlainObject(b) && b.args !== undefined
          ? b.args
          : isPlainObject(a) && a.args !== undefined
            ? a.args
            : isPlainObject(a) && isPlainObject(a.input)
              ? a.input
              : isPlainObject(b) && isPlainObject(b.input)
                ? b.input
                : undefined;

      const entry = {
        phase,
        tool,
        sessionID,
        callID,
        args,
        status: effectiveStatus,
        result,
        error: error ?? null,
      };
      if (title !== null) entry.title = title;
      remember(entry);

      if (sessionID && !identity.isReviewerSession(sessionID)) {
        let list = workerActions.get(sessionID);
        if (!list) {
          list = [];
          workerActions.set(sessionID, list);
        }
        list.push({
          tool,
          callID,
          args,
          status: effectiveStatus,
          result,
          title,
          timestamp: Date.now(),
        });
        if (list.length > OBSERVED_CAP) list.shift();
      }

      if (log) log("gate.after", { tool, sessionID, status: effectiveStatus });
      return output;
    },

    /**
     * Execute a shell command in the Bubblewrap workspace-RO sandbox for the reviewer.
     * @param {string} reviewerSessionID
     * @param {object} options
     * @param {string} options.command
     * @param {string} [options.cwd="."]
     * @param {number} [options.timeoutMs]
     */
    async executeReviewerShell(reviewerSessionID, { command, cwd = ".", timeoutMs } = {}) {
      const check = checkReviewerTool("shell", { command });
      if (!check.allowed) {
        return { ok: false, denied: true, code: check.code, route: check.route ?? null, reason: check.reason };
      }
      if (!scratch) {
        return { ok: false, reason: "scratch manager is not configured on gateway" };
      }
      const active = scratch.activeFor(reviewerSessionID);
      if (!active) {
        return { ok: false, reason: "no active review round for reviewer session" };
      }
      return await scratch.execWorkspace(active, { command, cwd, timeoutMs });
    },
  };
}
