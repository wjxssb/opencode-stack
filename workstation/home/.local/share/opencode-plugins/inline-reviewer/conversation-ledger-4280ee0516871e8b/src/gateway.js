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
//
// Reviewer v2 (2026-11-10 audit, R1-R8). What `executeReview` adds around the dispatch:
//   - who reviews is a policy decision (src/independence.js): the picker's model, else a model of another family,
//     and the worker's own model only as a labelled last resort;
//   - a round the agent asks for at the review limit is refused without running (src/review-loop.js), and the
//     user's own acceptance of the open findings closes the review;
//   - every round runs in a fresh host conversation (the ReviewerSession is the durable campaign, the host session
//     only this round's transport), built from the findings ledger, a structured test report and, in a workspace
//     without git, the host's own change records;
//   - the round has a budget of time and of tool output, held at the tool gate;
//   - the reviewer's answer(s) are applied to the findings ledger in order (src/findings.js) and the verdict is
//     derived from it: only an open blocker fails a review, and the obligation stays open until a round passes.
//
// After round 11 of ses_e3ba388 (2026-11-11: a reviewer conversation of 906K tokens, Core's context maintenance
// found nothing to fold, the round failed, the worker certified its own work and closed):
//   - each pass of a round runs in a conversation of its own: the integrity pass is opened fresh (openPass) and
//     seeded with what the blind pass recorded;
//   - every request of a pass is held to the round's request budget, measured from the provider's own step usage;
//     the pass's prompt is cut to fit before dispatch (context-pack.js fitContextPack), and a round whose material
//     cannot fit is not dispatched;
//   - the reviewer runs with its reasoning variant capped (#max let one step think for 128K tokens);
//   - Core's context errors (compaction.acp-exhausted and its kin) are context errors: one retry in a fresh
//     conversation; the gauge reads the real size of the last request, not the uncached input counter;
//   - a round that does not reach a verdict says NOT REVIEWED first, keeps the obligation open, and tells the
//     worker it may not report the work as reviewed or certify it itself;
//   - where Core offers it (5.55, C6), the obligation is a stated criterion of Core's close check, so `done` is held
//     until a round passes on an unchanged session or the user accepts (src/close-criterion.js).

import { checkReviewerTool as defaultCheckReviewerTool, createReviewerToolPolicy, reviewerToolSummary } from "./permissions.js";
import { generateReviewID, splitModel, buildReviewPrompt, buildResumePrompt, buildRotatedContinuationPrompt } from "./reviewer.js";
import { VERDICT_VALUES, ACCEPTED_VERDICTS } from "./decision.js";
import { executionStateOf } from "./execution-state.js";
import { completionGate, notReviewedOf, obligationContext } from "./review-obligation.js";
import { ReviewerSessionRegistry } from "./session-memory.js";
import {
  collectGitState,
  extractUserMessages,
  extractEffectiveContext,
  buildContextPack,
  collectChangeEvidence,
  extractExecutionEvidence,
  collectEnvironmentEvidence,
  collectMediaIndex,
  fitContextPack,
  isUserMessage,
  markQuotedBefore,
  quotedDiffSnapshot,
} from "./context-pack.js";
import { buildReviewProjection } from "./projection.js";
import { getSessionEffectiveContext, getSessionTranscript, getHostModels, getHostAgentContext, getHostReviewerSession, createHostReviewerSession, getHostLastStep } from "./host-session.js";
import { VISUAL_PERCEPTION_TOOLS, reviewerPerceptionReadRules } from "./visual-passthrough.js";
import { mediaArchiveDirectory } from "./review-context-tools.js";
import {
  HOST_SOFT_PRESSURE_RATIO,
  assessHostPressure,
  contextErrorOf,
  decideHostFailureAction,
  findHostModelInputs,
  findHostModelLimit,
  normalizeHostPressure,
} from "./host-lifecycle.js";
import { collectTraceMemory } from "./trace-bridge.js";
import { hasWorkingLedger } from "./working-trace-bridge.js";
import { traceRoot } from "./host-paths.js";
import { captureWorkspaceEvidence } from "./workspace-evidence.js";
import { collectEvidenceFiles, pathsIn, resolveHandles } from "./evidence-files.js";
import { readScreenJournal } from "./screen-journal.js";
import { acceptanceOnRecord, researchAnswers, workTimeline } from "./work-timeline.js";
import { observeWorkspace } from "./workspace-observation.js";
import { createHash } from "node:crypto";
import { chooseReviewerModel, normalizeIndependencePolicy } from "./independence.js";
import { acceptFindings, applyRound, claimLine, claimTally, combineClaims, normalizeClaims, openBlockers, openFindings } from "./findings.js";
import { acceptLoop, acceptanceIn, admitRound, maxIterationsOf, normalizeLoop, settleLoop, HAND_OVER, HOW_TO_CLOSE, loopLine } from "./review-loop.js";
import { changeFingerprint, collectChangeList } from "./change-capture.js";
import { buildTestReport } from "./test-report.js";
import { capVariant, createRoundMeter, normalizeBudget, plausibleBase, requestLimitFor, requestShares, seedAllowance, stepUsage, windowCeiling } from "./review-budget.js";
import { classifyRisk, escalationFor, normalizeTierPolicy, RISK_FLOOR, RISK_WORDS, tierBudget, tierRank } from "./review-tier.js";
import { resolveReasoning } from "./capability.js";
import { environmentDigest, gateStateOf, processAuthority } from "./verdict-credential.js";
import { codeState } from "./workspace-state.js";
import { readRequestBase, writeRequestBase } from "./request-base.js";
import { criterionFor } from "./close-criterion.js";
import { lastReviewFindings, outcomeOf } from "./review-result.js";

import {
  REVIEW_CONTEXT_SEARCH_TOOL,
  REVIEW_CONTEXT_EXPAND_TOOL,
  indexInlineMedia,
} from "./review-context-tools.js";
import {
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_CHECK_TOOL,
} from "./review-scratch.js";

/** Trace reads that take scope and session in working-ledger mode; a Reviewer's own ledger holds only its own calls. */
const WORKER_RECORD_TOOLS = new Set(["trace_find", "trace_receipt"]);

/** Sources of the worker's own account of its work: closed during a round's blind pass. */
const BLIND_WITHHELD = new Set(["trace_context", "trace_status", "engineering_memory_recall"]);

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
/** Best effort: progress publication never blocks or fails a review. Mock ids are not host sessions. */
function announceReviewerSession(callback, reviewerSessionID) {
  if (typeof callback !== "function" || typeof reviewerSessionID !== "string" ||
      !reviewerSessionID.startsWith("ses_") || reviewerSessionID.startsWith("ses_rev_")) return;
  try {
    void Promise.resolve(callback(reviewerSessionID)).catch(() => {});
  } catch {}
}

export const REVIEW_TOOL_NAME = "review";

// v3.1: a reviewer failure that is the reviewer's own capacity, not the work's: a stop by the round's own limits, a
// reasoning step that used the whole answer allowance, and (through decideHostFailureAction) Core's context errors.
// Retried once, narrower (narrowRetryBudget, NARROW_EFFORT, the lean tool set); never retried: rate limits, auth,
// timeouts, cancellation.
const NARROWABLE_FAILURE = /REVIEW_BUDGET_STOP \((?:window|request|steps|task|thinking)\)|reasoning-output-limit|incomplete response|output-budget-exhausted|review-budget-exhausted/;
const NARROW_EFFORT = "medium";
// v3.2: where Core writes the tool answers too long to show, for every session of the host.
const TOOL_OUTPUT_DIR = /\/\.local\/share\/opencode\/tool-output$/;
// v3.1: changed paths that ask for eyes, not only for reading: pictures, recordings, documents, 3D and UI files.
const MEDIA_PATH = /\.(?:png|jpe?g|gif|webp|svg|bmp|tiff?|mp4|webm|mov|mkv|wav|mp3|ogg|flac|pdf|docx?|pptx?|xlsx?|blend|glb|gltf|obj|fbx|html?|css)$/i;
const NARROW_RETRY_NOTE = "NARROWER RETRY: the first attempt of this round ran out of room before it reached a verdict. This attempt has fewer steps and tools: check the changed parts and the open findings first, conclude early, and list under not_reviewed whatever you did not get to.";
/** The budget of the narrower retry: a tier's own figures, cut to what a review of the change itself needs. */
export function narrowRetryBudget(budget = {}) {
  const at = (value, most) => (Number.isFinite(value) && value > 0 ? Math.min(value, most) : most);
  return { ...budget, steps: at(budget.steps, 12), toolCalls: at(budget.toolCalls, 30), evidenceTokens: at(budget.evidenceTokens, 32_000),
    outputTokens: at(budget.outputTokens, 12_000), narrow: true };
}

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

/**
 * The host's own diagnostic of a failed round, from the bounded error projection host-session.js writes
 * ({"type":"error","error":{"type","message"}}): its type and message, bounded, for metadata and the attempt record.
 */
/** v3.4: the words of the rules that made a round required, for its one-line title; null when none did. */
function routingRequiredWords(routing) {
  const required = Array.isArray(routing?.required) ? routing.required : [];
  return required.length ? [...new Set(required.map((entry) => RISK_WORDS[entry.rule]).filter(Boolean))].join(", ") : null;
}

/** v3.4: Core's matched risk rules, bounded: [{rule, detail?}] for the ids review-tier.js knows. */
function requiredRules(list) {
  // Core 5.55.3 (a0ba335) answers {rule, detail}; its open item and hold text say "required by sensitive-path
  // (/x/.github/workflows/ci.yml)", read as well, with or without the "required by".
  const parse = (entry) => {
    if (typeof entry === "string") { const m = /^(?:required by\s+)?([a-z][a-z-]*)(?:\s*\((.*)\))?\s*$/i.exec(entry.trim()); return m ? { rule: m[1].toLowerCase(), ...(m[2] ? { detail: m[2] } : {}) } : null; }
    return entry && typeof entry === "object" ? { rule: entry.rule ?? entry.risk, detail: entry.detail } : null;
  };
  return (Array.isArray(list) ? list : [list]).map(parse)
    .filter((entry) => entry && typeof entry.rule === "string" && RISK_FLOOR[entry.rule])
    .slice(0, 6).map((entry) => ({ rule: entry.rule, ...(typeof entry.detail === "string" && entry.detail ? { detail: entry.detail.slice(0, 160) } : {}) }));
}

/** v3.4: Core's matched rules in whichever form its answer carries them: `required`, `rule`, or the open item's `rule`. */
function requiredOf(answer) {
  if (!answer || typeof answer !== "object") return null;
  const given = Array.isArray(answer.required) ? answer.required : typeof answer.rule === "string" || (answer.rule && typeof answer.rule === "object") ? [answer.rule]
    : typeof answer.open?.rule === "string" ? [answer.open.rule] : null;
  return given ? requiredRules(given) : null;
}

/** v3.2: why an integrity pass did not complete, in words (its host error stays in the round's passes record). */
function integrityWhy(integrity) {
  const reason = String(integrity?.reason ?? "");
  const state = typeof integrity?.state === "string" && integrity.state ? integrity.state : "error";
  const words = state === "not_run" ? "its material did not fit the round's request budget, so it did not run"
    : contextErrorOf(reason) ? "the reviewer ran out of room in its own conversation"
      : state === "budget" || /REVIEW_BUDGET_STOP/.test(reason) ? "the round's budget stopped it"
        : state === "output" || /reasoning-output-limit|answer allowance/.test(reason) ? "its thinking used the whole answer allowance"
          : state === "provider" || /provider\.|rate.?limit|\b429\b/.test(reason) ? "the model provider failed"
            : state === "timeout" || /timed? ?out/.test(reason) ? "it ran out of time"
              : state === "cancelled" ? "it was stopped before it finished" : "the reviewer failed";
  return `${state}: ${words}`;
}

function hostFailureOf(reason) {
  const text = String(reason);
  const typed = /"error"\s*:\s*\{\s*"type"\s*:\s*"([^"]{1,160})"\s*,\s*"message"\s*:\s*"((?:[^"\\]|\\.){0,4096})"/.exec(text);
  if (typed) {
    let message = typed[2];
    try { message = JSON.parse(`"${typed[2]}"`); } catch { /* keep the escaped form */ }
    return { type: typed[1], message: message.slice(0, 2048) };
  }
  return { type: null, message: text.slice(0, 2048) };
}

/** Ids of the findings a round changed in one way. */
function changedIDs(v2, change) {
  return (Array.isArray(v2?.changes) ? v2.changes : []).filter((entry) => entry.change === change).map((entry) => entry.id);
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

// REV-3: admitted reviewer visual_* calls, keyed `${sessionID}:${callID}`. An entry lives while its call runs
// (deleted on execute.after); the TTL and size cap only bound memory when a call never reports completion.
const ADMITTED_PERCEPTION_TTL_MS = 60 * 60 * 1000;
const ADMITTED_PERCEPTION_CAP = 256;
const VISUAL_PERCEPTION = new Set(VISUAL_PERCEPTION_TOOLS);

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
export function createGateway({ identity, reviewer, permissions, workerContext, enabled, controls, parentModelLoader, traceBridge, traceStoreRoot, transcriptLoader, effectiveContextLoader, workspaceSnapshot, workspaceObserver, scratch, logger, hostLifecyclePolicy, safeEnvRead, safeEnvGrep, visualPlugin, screenJournal, evidenceFiles,
  independence, maxIterations, budget, toolPolicy, modelCatalog, agentContext, changeFeed, passes, hostSessions,
  // "required" (the default): a round whose integrity pass did not complete is no pass, whatever pass 1 found.
  // "advisory": pass 1's verdict stands and the gap is listed under not_reviewed (the behaviour before 2026-11-11).
  integrity = "required",
  // Reviewer v3 (review-tier.js): {mode, tiers, rules, minTier, escalation, retries}. mode "v2" runs every round as v2 did.
  review = null,
  credentialAuthority = null,
  // Whether the review protocol is the reviewer session's system prompt (activation.js puts it there through the
  // session context hook); a function, read at each dispatch. Without it each pass's prompt carries the protocol.
  systemPrompt,
  // Seams for a test: the measured fixed part of a request per model, and the last step of a host session.
  requestBase, lastHostStep } = {}) {
  const integrityRule = integrity === "advisory" ? "advisory" : "required";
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
  // The agent screen's journal and the files a worker names, both read-only and fail-open. Injectable for tests.
  const readJournal = screenJournal ?? readScreenJournal;
  const describeEvidence = evidenceFiles ?? collectEvidenceFiles;
  // Resolves the invoking (worker) session's model ref for inheritance:
  // `({ sessionID }) -> { providerID, id, variant? } | null`. Availability
  // filtering belongs to the loader (host catalog check). Review-model
  // resolution order: explicit review-picker selection > inherited parent
  // model (with variant) > reviewer config default.
  const resolveParentModel = typeof parentModelLoader === "function" ? parentModelLoader : null;
  const log = typeof logger === "function" ? logger : null;
  const observed = [];
  const workerActions = new Map();
  const admittedPerception = new Map();
  const pruneAdmitted = (now = Date.now()) => {
    for (const [key, entry] of admittedPerception)
      if (now - entry.at > ADMITTED_PERCEPTION_TTL_MS || admittedPerception.size > ADMITTED_PERCEPTION_CAP) admittedPerception.delete(key);
  };
  // With host visual perception configured, new reviewer host sessions are granted reads of the visual store
  // and the media archive (REV-3; defensive, the global '*' read allow already covers them).
  // How host reviewer sessions are made and looked up. A test hands in its own pair; production talks to the host.
  const hostVerify = typeof hostSessions?.get === "function" ? hostSessions.get : null;
  const hostCreate = typeof hostSessions?.create === "function" ? hostSessions.create : visualPlugin
    ? (request) => createHostReviewerSession({ ...request, permissions: reviewerPerceptionReadRules({
      visualStoreRoot: visualPlugin.storeRoot, mediaArchive: mediaArchiveDirectory() }) })
    : null;
  const hostSeams = { ...(hostCreate ? { createHost: hostCreate } : {}), ...(hostVerify ? { verifyHost: hostVerify } : {}) };
  const systemPromptOn = () => (typeof systemPrompt === "function" ? systemPrompt() === true : systemPrompt === true);
  const baseStore = {
    read: typeof requestBase?.read === "function" ? requestBase.read : readRequestBase,
    write: typeof requestBase?.write === "function" ? requestBase.write : writeRequestBase,
  };
  const lastStepOf = typeof lastHostStep === "function" ? lastHostStep : getHostLastStep;
  const reviewTails = new Map();

  // Reviewer v2 policy, all from trusted configuration (plugin options), never from a workspace file or model input.
  const tierPolicy = normalizeTierPolicy(review);
  const v3 = tierPolicy.mode === "v3";
  // v3.5: the user's /review is fast (one pass, low effort, the terse protocol); with "deep" or "仔细" it runs v3.4's
  // tiers (two passes at high, the full protocol). The depth of each worker's current round, for its reviewer sessions'
  // system prompt (styleOf).
  // A deep review is deep for a small change too: no fast path (docs, styling and pictures stay L1 by their paths).
  const deepPolicy = normalizeTierPolicy({ ...(review ?? {}), fastPath: false }, { deep: true });
  const fastStyle = review?.style === "default" ? "default" : "terse";
  const depthByWorker = new Map();
  const styleOfDepth = (depth) => (depth === "deep" ? "default" : fastStyle);
  // v3 never dispatches to a model nobody chose: the catalog step of the selection order ("auto") runs only when the
  // operator turns it on. v2 chose the roomiest catalog model of another family on its own.
  const independencePolicy = normalizeIndependencePolicy(v3 && (independence === null || typeof independence !== "object" || independence.auto === undefined)
    ? { ...(independence !== null && typeof independence === "object" ? independence : {}), auto: false } : independence);
  const iterationLimit = maxIterationsOf(maxIterations);
  const roundBudget = normalizeBudget(budget);
  // The signer of round records (verdict-credential.js): one key per service process, in memory only.
  const authority = credentialAuthority && typeof credentialAuthority.issue === "function" ? credentialAuthority : processAuthority();
  const freshness = new Map();
  // v3: a round that could not start is BLOCKED (asking again as things are gives the same answer).
  const notStartedGate = (cause) => (v3 ? { gate: { ...gateStateOf({ executionState: "error", cause }), bound: false } } : {});
  const activeRoundFor = (workerSessionID) => { for (const round of activeRounds.values()) if (round?.workerSessionID === workerSessionID) return round; return null; };
  /**
   * v3: whether the last recorded pass of a worker session still stands: its signed record verifies, for this session
   * and for the code and the manifests as they are now. {obligation: null} when it does, or when the last round was
   * no pass (the stored obligation speaks for that); otherwise the obligation the worker is shown. Kept ten seconds:
   * a worker's turn asks before every model call.
   */
  /**
   * v3.4: the last conclusive round's result, when nothing it reviewed has changed: the same user request (humanDigest),
   * the same code state and environment as its signed record (verified by this process's key), and, where Core keeps a
   * mark, the same mark (Core accepts a review id for one mark only). Null whenever any of it cannot be shown.
   */
  async function reusableResult(session, { humanDigest, directory, sessionID, startTime }) {
    const last = session.rounds.at(-1) ?? null;
    if (!last || last.stale === true || !["looks_good", "pass", "changes_requested"].includes(last.verdict)) return null;
    if (session.reviewObligation && session.reviewObligation.state !== "changes_requested") return null;
    if (session.loop?.inputDigest !== humanDigest) return null;
    const credential = session.credential;
    if (!credential || credential.reviewID !== last.reviewID || credential.state?.kind === "unbound" || typeof credential.state?.id !== "string") return null;
    let state = null, environment = null;
    try {
      let changes = null;
      if (credential.state.kind === "changes") {
        const now = await changeFingerprint({ sessionIDs: [session.workerSessionID], paths: Object.keys(session.changeSnapshot?.files ?? {}), ...(changeFeed ? { feed: changeFeed } : {}) });
        changes = now?.available === true ? now.fingerprint : null;
      }
      state = await codeState({ directory, changes });
      environment = await environmentDigest(directory);
    } catch { return null; }
    const check = authority.verify(credential, { workerSessionID: session.workerSessionID, state, environment });
    const passed = ["looks_good", "pass"].includes(last.verdict);
    // A pass stands only on a record that verifies now; a request for changes on one this process signed ("not-pass")
    // for the same state.
    if (passed ? !check.ok : !(check.reason === "not-pass" && state?.id === credential.state.id && (!credential.environment?.digest || environment?.digest === credential.environment.digest))) return null;
    if (closeCriterion?.available && typeof last.boundary?.mark === "string") {
      let mark = null;
      try { mark = await closeCriterion.mark(session.workerSessionID); } catch { mark = null; }
      if (mark !== last.boundary.mark) return null;
    }
    // as Core's row counts it (agreed 2026-11-12): open blockers and majors
    const open = openFindings(session.ledger).filter((finding) => finding.severity === "blocker" || finding.severity === "major").length;
    const gate = passed ? { state: "PASS", cause: "reviewer", retryable: false } : { state: "FAIL", cause: "changes-requested", retryable: true };
    const tier = typeof last.v2?.routing?.tier === "string" ? last.v2.routing.tier : typeof credential.tier === "string" ? credential.tier : null;
    const result = {
      executionState: "completed", verdict: last.verdict, cause: "reviewer",
      reason: `Nothing changed since review round ${last.round}: the code, its environment and the user's request are as that round reviewed them, so its result stands and no new round ran.${passed ? "" : " Fix its open findings before asking again."}`,
      reviewID: last.reviewID, round: last.round, model: last.model ?? null, durationMs: Date.now() - startTime,
      reused: { round: last.round, reviewID: last.reviewID, state: credential.state.id },
      completionState: passed ? "REVIEW_PASS" : "REVIEW_CHANGES_REQUESTED", taskStatus: passed ? "COMPLETE" : "IMPLEMENTED_BUT_REVIEW_INCOMPLETE",
      outcome: last.verdict === "pass" ? "looks_good" : last.verdict,
      v2: { schema: 2, outcome: last.verdict === "pass" ? "looks_good" : last.verdict, ledger: session.ledger, loop: session.loop, changes: [], claims: [], notReviewed: [], notes: [] },
      gate: { ...gate, ...(tier ? { tier } : {}), bound: true }, credential,
      loop: session.loop, reviewObligation: session.reviewObligation,
      boundary: { workerSessionID: sessionID, reviewerSessionID: last.boundary?.reviewerSessionID ?? null, reviewID: last.reviewID, round: last.round,
        gitHead: last.gitHead ?? last.boundary?.gitHead ?? null, snapshotTime: last.boundary?.snapshotTime ?? null },
    };
    result.projection = buildReviewProjection({ ...result,
      title: `Review · ${passed ? "passed" : open ? `${open} change${open === 1 ? "" : "s"} needed` : "changes needed"} · unchanged since round ${last.round}` });
    remember({ phase: "review-reused", sessionID, result: { reviewID: last.reviewID, round: last.round, verdict: last.verdict } });
    if (log) log("gate.review-reused", { sessionID, round: last.round, reviewID: last.reviewID, verdict: last.verdict });
    return result;
  }

  async function passStanding(session) {
    const last = session.rounds[session.rounds.length - 1] ?? null;
    if (!last || !["looks_good", "pass"].includes(last.verdict) || last.stale === true) return { obligation: null, check: null };
    const key = session.workerSessionID;
    const cached = freshness.get(key);
    if (cached && cached.reviewID === last.reviewID && Date.now() - cached.at < 10_000) return cached.value;
    const credential = session.credential;
    let check;
    if (!credential || credential.reviewID !== last.reviewID) {
      // A recorded pass with no signed record of it: written before v3, or by something other than this service.
      check = { ok: false, gate: "INCONCLUSIVE", reason: "missing", detail: "the recorded pass has no signed record" };
    } else {
      const directory = session.directory ?? null;
      let state = { kind: "unbound", id: null };
      let environment = null;
      try {
        let changes = null;
        if (credential.state?.kind === "changes") {
          const now = await changeFingerprint({ sessionIDs: [key], paths: Object.keys(session.changeSnapshot?.files ?? {}), ...(changeFeed ? { feed: changeFeed } : {}) });
          changes = now?.available === true ? now.fingerprint : null;
        }
        state = credential.state?.kind === "unbound" ? state : await codeState({ directory, changes });
      } catch { /* a state that cannot be computed is not "unchanged" */ }
      try { environment = await environmentDigest(directory); } catch { environment = null; }
      check = authority.verify(credential, { workerSessionID: key, state, environment });
    }
    const obligation = check.ok ? null
      : check.reason === "stale-code" || check.reason === "stale-environment"
        ? { state: "incomplete", reason: "stale", after: true, detail: check.reason, round: last.round ?? null, reviewID: last.reviewID ?? null }
        : { state: "incomplete", reason: "unverified", detail: check.reason, round: last.round ?? null, reviewID: last.reviewID ?? null };
    const value = { obligation, check };
    freshness.set(key, { reviewID: last.reviewID, at: Date.now(), value });
    if (obligation && log) log("gate.pass-not-standing", { workerSessionID: key, reviewID: last.reviewID, reason: check.reason, detail: check.detail ?? null });
    return value;
  }
  const tools = toolPolicy && typeof toolPolicy.allows === "function" ? toolPolicy : createReviewerToolPolicy(toolPolicy);
  const toolSummary = reviewerToolSummary(tools);
  // The host's model list, for choosing a reviewer of another family. A test hands in its own; a mock reviewer has
  // no host to ask.
  const loadCatalog = typeof modelCatalog === "function" ? modelCatalog : null;
  // reviewerSessionID -> {meter, phase} while its round runs: the round's budget and which pass it is in.
  const activeRounds = new Map();
  // v3.1: reviewer conversations of a narrower retry: they are sent only the lean tool set (tool-visibility.js).
  const narrowSessions = new Set();
  // v3.2: tools whose execution the plugin wraps (activation.js): for these a budget stop or a blind-pass hold is
  // answered as a notice the reviewer reads, not thrown as a failed call (a red ✗ in every view of the conversation).
  const noticeTools = new Set();
  /** Why a reviewer's call does not run now, as the reviewer is told; null when it may run. Counts it when it may. */
  function holdOf(sessionID, tool, args) {
    const running = activeRounds.get(sessionID);
    if (!running) return null;
    if (running.phase === "blind" && (BLIND_WITHHELD.has(tool) || (tool === "trace_find" && typeof args?.ref !== "string"))) {
      return { code: "WITHHELD_IN_BLIND_PASS", reason: `${tool}${tool === "trace_find" ? " without a ref" : ""} reads the worker's own notes and account, which are held back in the blind pass: judge the result against the request first. It opens in pass 2.` };
    }
    // Core keeps every session's long tool answers in one directory: searching it whole reads other sessions' output.
    if ((tool === "grep" || tool === "glob") && typeof args?.path === "string" && TOOL_OUTPUT_DIR.test(args.path.replace(/\/+$/, ""))
      && !(tool === "glob" && typeof args.pattern === "string" && /^tool_[A-Za-z0-9]{12,}\*?$/.test(args.pattern))) {
      return { code: "OTHER_SESSIONS_OUTPUT", reason: "that directory holds the tool output of every session on this host, not only this worker's. Read or search the files the worker's record names (the pack's §13, or a path in a tool record) one by one." };
    }
    const exhausted = running.meter.refuse(tool);
    return exhausted ? { code: "REVIEW_BUDGET_EXHAUSTED", reason: exhausted } : null;
  }
  // Core's close-check criterion (src/close-criterion.js), set by the host shell where Core offers it; the worker
  // sessions whose criterion this process has stated (it is stated again once after a load).
  let closeCriterion = null;
  const stated = new Set();
  // Restates tried per worker session (at most one a minute while Core does not record them).
  const restateTried = new Map();
  async function stateCriterion(session, { passed = null, accepted = null, criterion: given = null } = {}) {
    if (!closeCriterion?.available || typeof session?.workerSessionID !== "string") return null;
    const criterion = given ?? criterionFor({ obligation: session.reviewObligation, passed, accepted });
    if (!criterion) return null;
    let answer = null;
    try { answer = await closeCriterion.state(session.workerSessionID, criterion); } catch { answer = null; }
    // Stated only when Core recorded it: otherwise the next turn states it again from the durable record.
    // "reused": Core already holds this round's row (a restate after a load); nothing more to say for it.
    if (answer?.recorded === true || answer?.reason === "reused") stated.add(session.workerSessionID); else stated.delete(session.workerSessionID);
    // v3.4: the rules of Core's risk policy that make this review required (feature-detected: Core 5.55.x answers them
    // with the statement), in the vocabulary review-tier.js RISK shares with Core.
    const required = requiredOf(answer);
    if (required) session.gateRequired = required;
    return answer;
  }

  // One durable ReviewerSession per worker session (SPEC_AMENDMENT.md
  // §5): different worker sessions are strictly isolated; the same worker
  // keeps its findings ledger, loop and round history across rounds.
  const sessions = new ReviewerSessionRegistry();

  // What a Reviewer means by a bare r12 or a search is the worker it reviews. An explicit scope or another session stands.
  // Legacy Trace has no scope argument and no per-conversation refs, so without a worker ledger the call stays as it is.
  const workerRecordArgs = async (reviewerSessionID, args) => {
    if (args.scope === "current" || (args.scope !== undefined && args.session !== undefined)) return null;
    const workerSessionID = identity.bindingOf(reviewerSessionID)?.workerSessionID ?? await sessions.findWorkerSessionID(reviewerSessionID);
    if (!workerSessionID || (args.session !== undefined && args.session !== workerSessionID)) return null;
    if (args.scope !== undefined) return { ...args, session: workerSessionID };
    const directory = (sessions.get(workerSessionID) ?? await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }))?.directory;
    if (!directory || !await hasWorkingLedger({ root: traceStoreRoot ?? traceRoot(), directory, workerSessionID })) return null;
    return { ...args, session: workerSessionID, scope: "archive" };
  };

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
    let found = null;
    if (hostPolicy.contextLimitOverrideTokens !== null) {
      found = {
        context: hostPolicy.contextLimitOverrideTokens,
        output: hostPolicy.outputLimitOverrideTokens,
        source: "policy-override",
      };
    } else {
      try {
        const models = loadCatalog ? await loadCatalog({ directory }) : await getHostModels({ directory });
        found = findHostModelLimit(models, model);
      } catch {
        found = null;
      }
    }
    // v3.1: the reviewer agent's own context budget (Core 5.55 agent `context`) is the window its sessions really
    // have; the catalog's figure is only the model's. Core starts its context maintenance at `pressure` of it, and a
    // reviewer's turn has nothing it can fold: the round plans below that line.
    let agentWindow = null;
    try {
      agentWindow = typeof agentContext === "function" ? await agentContext({ agent: reviewer?.agent ?? null, directory })
        : loadCatalog || !reviewer?.agent ? null : await getHostAgentContext(reviewer.agent, { directory });
    } catch { agentWindow = null; }
    if (!agentWindow?.budget) return found;
    const context = found?.context ? Math.min(found.context, agentWindow.budget) : agentWindow.budget;
    return { context, output: found?.output ?? null, pressure: agentWindow.pressure ?? null,
      source: found && found.context <= agentWindow.budget ? found.source : "agent-context" };
  }

  // What the reviewer's model takes inline, for the media index; unknown (null) says nothing rather than guessing
  async function resolveHostModelInputs(model, directory) {
    try {
      return findHostModelInputs(loadCatalog ? await loadCatalog({ directory }) : await getHostModels({ directory }), model);
    } catch {
      return null;
    }
  }

  async function readHostUsage(session, timeoutMs = 5000) {
    const sessionID = typeof session?.hostSessionID === "function" ? session.hostSessionID() : null;
    if (!sessionID) return { used: null, cumulative: null, basis: "no-bound-host-session" };
    // What the next request lands on is the last request plus what its step added: the provider's own report of
    // the last step (prompt = input + cache read + cache write, then output and thinking). The session's counters
    // are lifetime sums whose `input` is the uncached part only: 316 tokens for the conversation whose last request
    // held 906,386 (ses_e3ba388 round 11), which is why this gauge never rotated it.
    let last = session.hostLastStep?.sessionID === sessionID && Number.isSafeInteger(session.hostLastStep.prompt) ? session.hostLastStep : null;
    if (!last) {
      try { last = await lastStepOf(sessionID, { timeoutMs }); } catch { last = null; }
    }
    if (last && Number.isSafeInteger(last.prompt)) {
      const added = (Number.isSafeInteger(last.output) ? last.output : 0) + (Number.isSafeInteger(last.reasoning) ? last.reasoning : 0);
      // The meter's figure adds the step's tool output, which the provider's report of that step cannot hold.
      const used = Number.isSafeInteger(last.next) && last.next >= last.prompt + added ? last.next : last.prompt + added;
      return { used, cumulative: null, lastPrompt: last.prompt, basis: "provider-last-prompt" };
    }
    try {
      const current = await (hostVerify ?? getHostReviewerSession)(sessionID, { timeoutMs });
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

  async function assessDispatchPressure({ session, model, directory, promptChars, timeoutMs = 5000, capTokens = null }) {
    try {
      const limitInfo = await resolveHostModelLimit(model, directory);
      const usage = await readHostUsage(session, timeoutMs);
      // A continued round lands on a conversation that already holds its history: it is held to the round's request
      // budget, with the conclusion reserve kept, not to the model's whole window (an operator's fixed limit stays).
      const capped = Number.isFinite(capTokens) && capTokens > 0 && limitInfo?.source !== "policy-override";
      const reserved = capped ? roundBudget.reserveTokens : limitInfo?.output ?? hostPolicy.reservedOutputTokens ?? 0;
      const assessment = assessHostPressure({
        contextLimitTokens: capped ? Math.min(limitInfo?.context ?? capTokens, capTokens) : limitInfo?.context ?? null,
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
        ...(Number.isSafeInteger(usage.lastPrompt) ? { lastPromptTokens: usage.lastPrompt } : {}),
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

  /**
   * The user's own message, looked at for an acceptance of the open findings ("accept the review findings",
   * "接受评审发现", optionally naming ids). Only a message sent after the round that left them open counts, and only
   * while a review is open. Returns what was accepted, or null.
   */
  async function applyUserMessage(session, { messageID = null, text, at = null } = {}) {
    const loop = normalizeLoop(session.loop, { max: iterationLimit });
    // A review whose last round reached no pass (NOT REVIEWED, stale, needs context, integrity incomplete) is the
    // user's to release too: the worker was told to ask them.
    const incomplete = session.reviewObligation?.state === "incomplete" && session.reviewObligation.reason !== "persistence-error" ? session.reviewObligation : null;
    if (loop.state !== "open" && loop.state !== "max_iterations_reached" && !incomplete) return null;
    const accepted = acceptanceIn(text);
    if (!accepted) return null;
    const sent = typeof at === "number" ? at : typeof at === "string" ? Date.parse(at) : NaN;
    const settledAt = incomplete ? incomplete.settledAt ?? incomplete.startedAt : loop.updatedAt;
    const settled = settledAt ? Date.parse(settledAt) : NaN;
    if (!Number.isFinite(sent) || !Number.isFinite(settled) || sent < settled) return null;
    const applied = acceptFindings(session.ledger, { ids: accepted.ids, messageID });
    if (applied.accepted.length === 0 && !incomplete) return null;
    session.ledger = applied.ledger;
    const remaining = openBlockers(session.ledger).map((finding) => finding.id);
    session.loop = remaining.length === 0
      ? acceptLoop(loop, { messageID, findings: applied.accepted, max: iterationLimit })
      : { ...loop, acceptance: { by: "user", messageID, at: new Date().toISOString(), findings: applied.accepted } };
    let closed = false;
    try {
      closed = await session.closeByAcceptance();
      if (!closed) await session.persist();
    } catch { /* the acceptance stays in memory; the next persist writes it */ }
    // Core's close check learns it in the user's own message (or, with blockers left, the narrower open state).
    await stateCriterion(session, closed && typeof messageID === "string" && messageID ? { accepted: { messageID } } : {});
    if (log) log("gate.review-accepted-by-user", { workerSessionID: session.workerSessionID, accepted: applied.accepted, remaining });
    return { accepted: applied.accepted, remaining };
  }

  // A requested review that did not start is NOT REVIEWED with the obligation open, as a failed round is: the result
  // says so, and the per-turn context and Core's close check keep saying it (session-memory.js recordNotStarted).
  async function recordNotStarted(sessionID, { session = null, reviewID, cause, directory = null } = {}) {
    if (typeof sessionID !== "string" || !sessionID) return;
    try {
      const target = session ?? await sessions.reviveFromDisk(sessionID, { directory });
      if (await target.recordNotStarted({ reviewID, cause })) await stateCriterion(target);
    } catch (error) {
      if (log) log("gate.review-not-started-unrecorded", { workerSessionID: sessionID, reason: error instanceof Error ? error.message : String(error) });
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
      // v2 input contract: the claims as typed check items, the worker's own account of its test runs, and whether
      // the user (not the agent) asked for this review
      typedClaims,
      tests: declaredTests,
      userInitiated = false,
      files,
      changesSincePrevious,
      why,
      workerContext: requestedContext,
      workspaceDir,
      directory: explicitDirectory,
      messages,
      gitState,
      actions: requestedActions,
      cleanup = [],
      // Told the reviewer host session before it runs (and again after a rotation), so the
      // caller can publish it as live tool progress: the review happens in that session.
      onReviewerSession = null,
      // v3.1: the round's state as it moves (reviewing, the integrity pass, retrying narrower), for an in-place line.
      onProgress = null,
      // v3.5: "fast" (the default) or "deep" (the user asked for it in their /review)
      depth = "fast",
    } = {}) {
      const deep = depth === "deep";
      const policy = deep ? deepPolicy : tierPolicy;
      // v3.5 (Core 5.55.6): what a reviewer session is, on the session itself: its pass and the worker's review call (the
      // worker is said by the session). The first pass is known before routing as "single" for a fast round and "first"
      // for a deep one (a deep round of documentation is one pass: display.sessions says each pass as it ran).
      const reviewStamp = (pass) => ({ ...(pass ? { "opencode.review.pass": pass } : {}), ...(typeof callID === "string" && callID ? { "opencode.review.call": callID } : {}) });
      const firstPass = deep ? "first" : "single";
      if (typeof sessionID === "string" && sessionID) depthByWorker.set(sessionID, deep ? "deep" : "fast");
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

      const isMock = !reviewer || Boolean(reviewer.isMock) || Array.isArray(reviewer.calls) || Boolean(reviewer.unconfigured) || !reviewer.identity;

      // Per-request model resolution (src/independence.js), by policy:
      //   1. explicit review-picker selection (controls.json `model`)
      //   2. the operator's preferred models of another family than the worker's
      //   3. a model of another family from the host's catalog
      //   4. the reviewer config default, when it is another family
      //   5. the invoking session's own model, as a last resort that is recorded and shown, never silent
      // The chosen model, its source and its independence from the worker are frozen here, before any
      // dispatch: an in-flight review keeps what it captured, and later
      // switches only affect future requests.
      const explicitModel = controls && typeof controls.hasExplicitModel === "function" && controls.hasExplicitModel()
        ? controls.getReviewerModel() : null;
      let workerModel = null;
      if (sessionID && resolveParentModel) {
        try {
          const parent = await resolveParentModel(sessionID, directory);
          if (parent && typeof parent.providerID === "string" && typeof parent.id === "string") {
            workerModel = parent.variant
              ? `${parent.providerID}/${parent.id}#${parent.variant}`
              : `${parent.providerID}/${parent.id}`;
          }
        } catch {
          // the worker's model stays unknown: independence from it cannot be stated
        }
      }
      let catalog = null;
      if (!explicitModel) {
        try { catalog = loadCatalog ? await loadCatalog({ directory }) : isMock ? null : await getHostModels({ directory }); } catch { catalog = null; }
      }
      const choice = chooseReviewerModel({
        explicit: explicitModel, worker: workerModel ? { model: workerModel } : null, catalog: Array.isArray(catalog) ? catalog : null,
        configured: configuredReviewerModel, policy: independencePolicy, needsImages: Array.isArray(files) && files.length > 0,
      });
      const modelSource = choice.source;
      let dispatchModel = choice.model;
      if (!dispatchModel && choice.independence) {
        // A model exists, and the operator's policy does not let it review this worker.
        const result = {
          executionState: "error", verdict: null, cause: "reviewer-independence-unavailable", reason: choice.refused,
          reviewID, round: null, reviewerSessionID: null, model: null, modelSource: "unavailable", independence: choice.independence,
          durationMs: Date.now() - startTime,
          ...completionGate({ executionState: "error", verdict: null }),
          ...notStartedGate("reviewer-independence-unavailable"),
        };
        if (!isMock) await recordNotStarted(sessionID, { reviewID, cause: result.cause, directory });
        result.projection = buildReviewProjection(result);
        remember({ phase: "review-unavailable", sessionID, result });
        if (log) log("gate.review-unavailable", result);
        return result;
      }
      try {
        splitModel(dispatchModel);
      } catch {
        const result = {
          executionState: "error", verdict: null, cause: "reviewer-model-unavailable",
          reason: "No valid reviewer model is available. Select a Review model, choose an invoking session model, or configure reviewerModel.",
          reviewID, round: null, reviewerSessionID: null, model: null, modelSource: "unavailable",
          durationMs: Date.now() - startTime,
          ...completionGate({ executionState: "error", verdict: null }),
          ...notStartedGate("reviewer-model-unavailable"),
        };
        if (!isMock) await recordNotStarted(sessionID, { reviewID, cause: result.cause, directory });
        result.projection = buildReviewProjection(result);
        remember({ phase: "review-unavailable", sessionID, result });
        if (log) log("gate.review-unavailable", result);
        return result;
      }
      // The reasoning variant is held to the round's cap: "#max" let one reviewer step think for 128K tokens and the
      // provider carried every step's thinking into the next request (ses_e3ba388). The cap takes the heaviest
      // variant the host's catalog lists for the model at or below it, or the model's default.
      let variantCapped = null;
      if (!v3 && !isMock && roundBudget.variantCap && typeof dispatchModel === "string" && dispatchModel.includes("#")) {
        let variants = null;
        try {
          const ref = splitModel(dispatchModel);
          const models = Array.isArray(catalog) ? catalog : loadCatalog ? await loadCatalog({ directory }) : await getHostModels({ directory });
          variants = (Array.isArray(models) ? models : []).find((entry) => entry?.providerID === ref.providerID && entry?.id === ref.id)?.variants ?? null;
        } catch { variants = null; }
        const capped = capVariant(dispatchModel, roundBudget.variantCap, { variants });
        if (capped.capped) {
          dispatchModel = capped.model;
          variantCapped = capped.capped;
          if (log) log("gate.reviewer-variant-capped", { workerSessionID: sessionID, ...capped.capped, cap: roundBudget.variantCap });
        }
      }
      if (typeof reviewer.setModel === "function" && reviewer.model !== dispatchModel) reviewer.setModel(dispatchModel);
      // The persistent reviewer session records a plain provider/model ref;
      // variant inheritance applies per round via `run --model`.
      const sessionModel = typeof dispatchModel === "string" && dispatchModel.includes("#")
        ? dispatchModel.slice(0, dispatchModel.indexOf("#"))
        : dispatchModel;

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

      session.loop = normalizeLoop(session.loop, { max: iterationLimit });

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

      // The user's own messages (never a peer agent's or a delegated one's): what gives the review loop a new
      // budget, and what may accept open findings.
      const humanMessages = userMessages.filter((message) => message && !["peer-agent", "delegated-agent"].includes(message.origin));
      const humanDigest = transcriptComplete
        ? createHash("sha256").update(JSON.stringify(humanMessages.map((message) => [message.messageID ?? null, message.content]))).digest("hex")
        : null;
      // An acceptance the per-turn hook has not seen yet (the user accepted and the worker called review in one turn).
      const latestHuman = humanMessages.at(-1);
      if (latestHuman && humanDigest !== session.loop.inputDigest) {
        await applyUserMessage(session, { messageID: latestHuman.messageID ?? null, text: latestHuman.content, at: latestHuman.timestamp }).catch(() => null);
      }
      // v3.4: a state already reviewed is not reviewed again. When the code, its environment, the user's request and (with
      // Core's gate) Core's mark are what the last conclusive round saw, its result stands and is returned without a
      // round. The user's own review command always runs one.
      if (v3 && userInitiated !== true && humanDigest !== null) {
        const reused = await reusableResult(session, { humanDigest, directory: directory ?? session.directory ?? null, sessionID, startTime });
        if (reused) return reused;
      }
      // The loop is bounded: at the limit a round the agent asks for by itself does not run.
      const admission = admitRound(session.loop, { inputDigest: humanDigest, userInitiated: userInitiated === true, max: iterationLimit });
      if (!admission.admit) {
        const refused = {
          executionState: "error", verdict: null, cause: "max-iterations-reached",
          reason: `${admission.reason} ${HAND_OVER}`,
          reviewID, round: null, reviewerSessionID: null, model: dispatchModel, modelSource,
          durationMs: Date.now() - startTime,
          completionState: "REVIEW_MAX_ITERATIONS", taskStatus: "NEEDS_USER_DECISION",
          outcome: "max_iterations_reached",
          v2: { schema: 2, outcome: "max_iterations_reached", ledger: session.ledger, loop: session.loop, changes: [], claims: [], notReviewed: [], notes: [] },
          loop: session.loop,
          reviewObligation: session.reviewObligation,
          boundary: { workerSessionID: sessionID },
        };
        refused.projection = buildReviewProjection({ ...refused, title: "Review · round limit reached" });
        remember({ phase: "review-refused", sessionID, result: refused });
        if (log) log("gate.review-max-iterations", { sessionID, iteration: session.loop.iteration, max: session.loop.max });
        return refused;
      }
      session.loop = admission.loop;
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
      // Core's mark of the session's newest step that may have changed something, read as the round is frozen: a pass
      // states it as evidence, and Core treats the criterion as stale when a later such step exists.
      const coreMark = closeCriterion?.available && !isMock ? await closeCriterion.mark(sessionID) : null;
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
        // Core's mark is the witness where git is none: a step since the interrupted round's freeze means new material.
        && (!pendingObligation.mark || !coreMark || pendingObligation.mark === coreMark)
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
      // A file whose diff is byte-identical to one an earlier round's pack quoted is listed by its pin and command only,
      // with that round: the seed carries hunks for what changed since (a fresh reviewer still opens the rest at will).
      if (round > 1) markQuotedBefore(changeEvidence, session.changeSnapshot);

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

      // The worker's turn in time order: the transcript's calls with their times, this process's capture of the
      // answers given inside Code Mode scripts, and the agent screen's journal (who held the screen, every
      // recording). Round 2+ shows what happened since the previous review. Fail-open: a source that cannot be
      // read is named in the section and in the gaps.
      const inlineMedia = indexInlineMedia(Array.isArray(rawMessages) ? rawMessages : effectiveMessages);
      const mediaIndex = collectMediaIndex(effectiveMessages, files, inlineMedia);
      let journal = { available: false, reason: "not read" };
      try { journal = await readJournal(sessionID); } catch (error) { journal = { available: false, reason: `agent screen journal failed (${String(error?.message ?? error).slice(0, 80)})` }; }
      let timeline = null;
      try {
        const since = round > 1 && previousReview?.timestamp ? new Date(previousReview.timestamp).getTime() : null;
        timeline = workTimeline(Array.isArray(rawMessages) ? rawMessages : [], {
          captured: recordedActions, journal: journal.available ? journal.events : [], since: Number.isFinite(since) ? since : null,
        });
        timeline.sources = [
          transcriptComplete ? "the retained transcript (each call's times, status and answer)" : "the supplied context only (the complete transcript was not read)",
          recordedActions.length ? `this process's capture of ${recordedActions.length} calls (the answers given inside scripts)` : "no capture of the answers given inside scripts (the host restarted since, or none ran)",
          journal.available ? `the agent screen's journal (${journal.events.length} events: who held the screen, refusals, recordings)` : `agent screen journal: ${journal.reason}`,
        ];
      } catch { timeline = null; }
      // v3.2: the subagents' answers the worker's research rests on, quoted at the head of the pack.
      let research = [];
      try { research = researchAnswers(Array.isArray(rawMessages) ? rawMessages : effectiveMessages); } catch { research = []; }
      // The files and recordings the claims rest on, read from the files themselves.
      let evidence = null;
      try {
        // Inline media already say their kind, call and time in their own lines; the references and the worker's words name the rest
        const references = mediaIndex.filter((entry) => !inlineMedia.entries.includes(entry));
        const cited = [...new Set([...(Array.isArray(files) ? files : []), ...references].flatMap((entry) => String(entry).match(/media:[0-9a-f]{12,64}/g) ?? []))];
        const handles = await resolveHandles(cited, mediaArchiveDirectory());
        const asked = (Array.isArray(files) ? files : []).filter((file) => typeof file === "string");
        evidence = await describeEvidence({
          named: asked.map((file) => handles[file] ?? file).filter((file) => file.startsWith("/")),
          mentioned: [...Object.values(handles), ...pathsIn(handoff, focus, questions, claims, changesSincePrevious, references,
            journal.available ? journal.events.map((event) => event.data?.file) : [])],
          handles, journal: journal.available ? journal.events : [],
          pins: references.flatMap((entry) => [...String(entry).matchAll(/(\/[^\s;\]]+) ⇒ (media:[0-9a-f]{12,64})/g)].map((pin) => [pin[1], pin[2]])),
        });
      } catch { evidence = null; }
      let acceptance = null;
      try { acceptance = acceptanceOnRecord(Array.isArray(rawMessages) ? rawMessages : []); } catch { acceptance = null; }

      // The host conversation of this round. A new round gets a fresh one: the findings ledger, not the
      // conversation, carries the earlier rounds (one reviewer conversation had grown to 718K-865K tokens per
      // request). A continuation of an interrupted round stays in the conversation it was interrupted in.
      let freshHost = null;
      if (!isMock) {
        const bound = session.hostSessionID();
        const used = bound && (session.attempts.some((attempt) => attempt.reviewerSessionID === bound)
          || session.rounds.some((entry) => entry.boundary?.reviewerSessionID === bound)
          || session.reviewObligation?.reviewerSessionID === bound);
        const hostDirectory = directory ?? session.directory ?? process.cwd();
        try {
          if (resume || !used) {
            await session.ensureHostSession({ directory: hostDirectory, model: sessionModel, agent: reviewer.agent, ...hostSeams, metadata: reviewStamp(firstPass) });
          } else {
            freshHost = await session.rotateHostSession({
              reason: "fresh-round", reviewID: dispatchReviewID, round: dispatchRound, model: dispatchModelFinal, modelSource: modelSourceFinal,
              directory: hostDirectory, agent: reviewer.agent, ...hostSeams, metadata: reviewStamp(firstPass),
            });
          }
        } catch (error) {
          if (log) log("gate.review-host-rotation-failed", { reason: error instanceof Error ? error.message : String(error) });
        }
        if (!session.hostSessionID() || (used && !resume && !freshHost)) {
          const result = {
            executionState: "error", verdict: null, cause: "reviewer-host-unavailable",
            reason: "The Native host did not create a Reviewer session for this round. Check that the Review subprocess uses the selected OpenCode CLI and the same owner connection as this worker. No independent review ran; do not treat this as approval or substitute a mock session ID.",
            reviewID, round: null, reviewerSessionID: null, model: dispatchModel, modelSource,
            durationMs: Date.now() - startTime,
            ...completionGate({ executionState: "error", verdict: null }),
          ...notStartedGate("reviewer-host-unavailable"),
          };
          await recordNotStarted(sessionID, { session, reviewID, cause: result.cause });
          result.projection = buildReviewProjection(result);
          remember({ phase: "review-unavailable", sessionID, result });
          if (log) log("gate.review-host-unavailable", result);
          return result;
        }
      }
      // The session of this round carries the reviewer identity before anything is sent to it.
      if (session.reviewerSessionID) {
        identity.markReviewerSession(session.reviewerSessionID, {
          source: isMock ? "session-revival" : freshHost ? "host-rotation" : "host-session",
          workerSessionID: sessionID,
          model: sessionModel,
          ...(isMock ? {} : { persist: true }),
        });
      }

      // v2 input contract. The worker's claims as typed check items; the tests the host saw it run, as a report;
      // and, where git cannot say what changed, the host's own change records.
      const typed = normalizeClaims(Array.isArray(typedClaims) && typedClaims.length ? typedClaims : Array.isArray(claims) ? claims : []);
      const sinceRound = round > 1 && previousReview?.timestamp ? new Date(previousReview.timestamp).getTime() : null;
      let tests = null;
      try {
        tests = buildTestReport(Array.isArray(rawMessages) ? rawMessages : [], { since: Number.isFinite(sinceRound) ? sinceRound : null, declared: declaredTests });
      } catch { tests = null; }
      let changes = null;
      if (!state?.isGit && typeof sessionID === "string" && sessionID.length > 0) {
        try {
          changes = await collectChangeList({
            directory: directory ?? session.directory ?? process.cwd(), sessionIDs: [sessionID],
            named: [...(Array.isArray(files) ? files : []).filter((file) => typeof file === "string" && file.startsWith("/")),
              ...pathsIn(handoff, focus, questions, claims, changesSincePrevious)],
            since: Number.isFinite(sinceRound) ? sinceRound : null,
            previous: session.changeSnapshot?.kind === "git" ? null : session.changeSnapshot?.files ?? null,
            ...(changeFeed ? { feed: changeFeed } : {}),
          });
        } catch (error) {
          changes = { available: false, reason: `change records could not be read (${String(error?.message ?? error).slice(0, 80)})`, files: [], gaps: [] };
        }
      }
      // Reviewer v3: this round's tier, from what the host itself recorded as changed (review-tier.js); then the tier's
      // budget, and the reasoning strength this model really offers for it (capability.js). `rb` is the round's budget
      // from here on: v2's own in v2 mode.
      let rb = roundBudget;
      let routing = null;
      let reasoning = null;
      let tierCatalog = null;
      const planTier = (tier) => {
        rb = tierBudget(roundBudget, policy, tier);
        // v3.4: a tier may name a model of its own (a cheaper one for the L1 fast path); a resumed round keeps its model
        reasoning = resolveReasoning({ model: resumedModel ?? policy.tiers[tier].model ?? dispatchModel, target: policy.tiers[tier].effort, catalog: tierCatalog });
        return reasoning.model;
      };
      if (v3 && !isMock) {
        try { tierCatalog = Array.isArray(catalog) && catalog.length > 0 ? catalog : loadCatalog ? await loadCatalog({ directory }) : await getHostModels({ directory }); } catch { tierCatalog = null; }
        // An empty list means "not known yet", not "no model has variants": ask once more, past the cache.
        if (!loadCatalog && Array.isArray(tierCatalog) && tierCatalog.length === 0) {
          try { tierCatalog = await getHostModels({ directory, fresh: true }); } catch { tierCatalog = null; }
        }
        const changed = [
          ...(Array.isArray(changeEvidence?.files) ? changeEvidence.files : []).map((file) => ({ path: file?.path, text: typeof file?.inline === "string" ? file.inline : null })),
          ...(Array.isArray(changeEvidence?.untracked) ? changeEvidence.untracked : []).map((file) => ({ path: file?.path, text: null })),
          ...(Array.isArray(changes?.files) ? changes.files : []).map((file) => ({ path: typeof file === "string" ? file : file?.path, text: null })),
          ...(changes?.snapshot && typeof changes.snapshot === "object" ? Object.keys(changes.snapshot) : []).map((name) => ({ path: name, text: null })),
        ].filter((file) => typeof file.path === "string" && file.path);
        const unique = [...new Map(changed.map((file) => [file.path, file])).values()];
        routing = classifyRisk({ files: unique, directory: directory ?? session.directory ?? null,
          evidence: state?.isGit ? changeEvidence !== null : changes?.available === true,
          floor: session.tierFloor?.tier ?? null, floorReason: session.tierFloor?.reason ?? null, policy, required: session.gateRequired ?? null });
        routing.depth = deep ? "deep" : "fast";
        dispatchModelFinal = planTier(routing.tier);
        if (typeof reviewer.setModel === "function" && reviewer.model !== dispatchModelFinal) reviewer.setModel(dispatchModelFinal);
        if (log) log("gate.review-routed", { workerSessionID: sessionID, round: dispatchRound, tier: routing.tier, files: routing.files, signals: routing.signals,
          reasons: routing.reasons.slice(0, 4), model: dispatchModelFinal, reasoning: { variant: reasoning.variant, target: reasoning.target, source: reasoning.source } });
      }
      const independenceRecord = resumedModel
        ? { ...chooseReviewerModel({ explicit: resumedModel, worker: workerModel ? { model: workerModel } : null, policy: normalizeIndependencePolicy() }).independence, selection: "resumed-original", context: "resumed" }
        : choice.independence ? { ...choice.independence, context: resume ? "resumed" : "fresh" } : null;

      const contextPack = buildContextPack({
        research,
        workerSessionID: sessionID,
        reviewerSessionID: session.reviewerSessionID,
        focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined,
        workerHandoff:
          typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
        questions: Array.isArray(questions) ? questions : undefined,
        claims: Array.isArray(claims) ? claims : undefined,
        typedClaims: typed,
        ledger: session.ledger,
        loop: session.loop,
        tests,
        changes,
        budget: rb,
        independence: independenceRecord,
        // Inline media from the whole recorded transcript when it was read, not only the current context
        mediaIndex,
        timeline,
        evidence,
        acceptance,
        mediaInputs: await resolveHostModelInputs(sessionModel, directory ?? session.directory ?? process.cwd()),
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
      // The claims as the pack typed them, from the text the reviewer reads (hidden characters taken out): the ledger
      // settles these, so a claim's id, kind and key are the ones the reviewer was shown.
      const asked = Array.isArray(contextPack.typedClaims) ? contextPack.typedClaims : typed;
      if (!transcriptComplete) contextPack.coverageGaps.push("complete durable worker transcript unavailable; do not infer absence of earlier requirements");
      if (choice.note) contextPack.coverageGaps.push(`reviewer model: ${choice.note}`);
      if (admission.reopened) contextPack.coverageGaps.push(`the review limit had been reached; this round runs because ${admission.reopened}`);
      contextPack.boundary.workspaceCheckpoint = beforeCheckpoint;
      contextPack.boundary.inputBoundary = beforeInput;
      if (coreMark) contextPack.boundary.mark = coreMark;
      // Without git the change records are the freshness witness: the listed files' digests and the session's record count.
      if (changes?.available) contextPack.boundary.changeCheckpoint = { fingerprint: changes.fingerprint, files: Object.keys(changes.snapshot).length, records: changes.records };
      if (previousInputChanged) contextPack.coverageGaps.push("delivered worker input changed since the previous review; that verdict covers the earlier scope");
      if (!beforeCheckpoint.available) contextPack.coverageGaps.push("workspace checkpoint comparison unavailable; current files are not frozen for review");
      if (priorWorktreeChanged) contextPack.coverageGaps.push("worktree contents changed since the previous review; that previous verdict is stale");
      contextPack.coverageGaps.push(timeline?.rows
        ? "the work timeline is a digest of host records; exact inputs and answers are in the bound transcript (review_context_expand) and trace refs"
        : "action summaries are a bounded process-local observation; use bound full transcript and trace refs for exact history");
      if (journal.available && journal.clipped) contextPack.coverageGaps.push("the agent screen's journal holds more events for this session than the timeline lists");
      if (evidence?.omitted > 0) contextPack.coverageGaps.push(`${evidence.omitted} paths the worker's material names are not described in the Media Index; stat them yourself before relying on them`);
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
      // The round's request budget (src/review-budget.js): never more than the model's window allows, planned against
      // the fixed part of a request (system prompt and tool definitions) as an earlier pass on this model measured it.
      const modelLimit = isMock ? null : await resolveHostModelLimit(dispatchModelFinal, directory ?? session.directory ?? process.cwd());
      const modelWindow = { contextLimit: modelLimit?.context ?? null, outputLimit: modelLimit?.output ?? null, pressure: modelLimit?.pressure ?? null };
      const requestLimit = requestLimitFor(rb, modelWindow);
      let measuredBase = null;
      if (!isMock) {
        try { measuredBase = await baseStore.read(dispatchModelFinal); } catch { measuredBase = null; }
        // A stored figure no fixed part can be (written before the bound, or edited by hand) is not planned with.
        if (Number.isSafeInteger(measuredBase) && !plausibleBase(measuredBase, rb, { limit: requestLimit })) measuredBase = null;
      }
      const fixedTokens = requestShares(rb, { limit: requestLimit, base: Number.isSafeInteger(measuredBase) ? measuredBase : null }).base;
      contextPack.requestLimit = requestLimit;
      const pressureCap = resume ? requestLimit : null;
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
          capTokens: pressureCap,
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
            ...hostSeams,
            metadata: reviewStamp(firstPass),
          });
          hostRotatedThisDispatch = true;
          // The new conversation is the reviewer's before anything is sent to it: without the mark the gate would take
          // its calls for a worker's, and the reviewer's tool scope and system protocol would not apply.
          identity.markReviewerSession(session.reviewerSessionID, { source: "host-rotation", workerSessionID: sessionID, model: sessionModel, persist: true });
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
            capTokens: pressureCap,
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
      // The round's budget (time, tool output, sandbox seconds) and which pass it is in, held at the tool gate
      // for as long as the round runs.
      let meter = createRoundMeter(rb, { requestLimit, base: fixedTokens, ceiling: windowCeiling(modelWindow) });
      let failedAttemptUsage = null;
      // v3.1: the tools a round's reviewer is sent (tool-visibility.js): "core" by default, "perception" when the round
      // has pictures, recordings, documents or screens to look at, "full" when configured (review.tools: "full").
      const mediaRound = (Array.isArray(contextPack.mediaIndex) && contextPack.mediaIndex.length > 0)
        || (Array.isArray(contextPack.evidenceKinds) && contextPack.evidenceKinds.length > 0)
        || (Array.isArray(routing?.files) && routing.files.some((file) => MEDIA_PATH.test(typeof file === "string" ? file : file?.path ?? "")));
      const roundState = { meter, phase: null, workerSessionID: sessionID, toolDefinitions: new Map(),
        toolProfile: review?.tools === "full" || !v3 ? "full" : mediaRound ? "perception" : "core" };
      const bindRound = (previousSessionID = null) => {
        if (previousSessionID) activeRounds.delete(previousSessionID);
        if (session.reviewerSessionID) activeRounds.set(session.reviewerSessionID, roundState);
      };
      bindRound();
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
            meter,
          });
        } catch (error) {
          if (log) log("gate.scratch-unavailable", { reason: error instanceof Error ? error.message : String(error) });
        }
      }

      const previousObligation = session.reviewObligation;
      // An interrupted or failed round is a gap in coverage the reviewer should know of. A review left open by its
      // findings is not: the ledger and the loop line in section 9 say that.
      if (previousObligation && !["changes_requested", "max_iterations_reached"].includes(previousObligation.state)) {
        contextPack.coverageGaps.push(obligationContext(previousObligation));
        if (previousObligation.checkpointFingerprint && beforeCheckpoint.available &&
            previousObligation.checkpointFingerprint !== beforeCheckpoint.fingerprint) {
          contextPack.coverageGaps.push("workspace changed since the incomplete required review; previous evidence may be stale; inspect the current delta");
        }
      }

      // The first pass's prompt has to leave room in its requests for the work and the conclusion. A pack that does not
      // is cut in a fixed order (context-pack.js PACK_CUTS), each cut said in Coverage & Gaps; one that still does
      // not fit is not dispatched: NOT REVIEWED (context-pack-too-large), the obligation stays open.
      const systemOn = systemPromptOn();
      // v3.4: a tier may run one pass (L1, the fast path)
      const singleFor = (route) => passes === "single" || (v3 && route && policy.tiers[route.tier]?.passes === "single");
      let twoPass = !resume && !singleFor(routing);
      let seedFit = null;
      if (!resume && !hostPackTooLarge) {
        const seedLimit = seedAllowance(rb, { limit: requestLimit, base: fixedTokens });
        const render = (pack) => buildReviewPrompt({
          focus: typeof focus === "string" && focus.trim() ? focus.trim() : undefined, sessionID, callID, messageID,
          workerContext: hostWorkerContext, handoff: typeof handoff === "string" && handoff.trim() ? handoff.trim() : undefined,
          why: typeof why === "string" && why.trim() ? why.trim() : undefined, contextPack: pack,
          phase: twoPass ? "blind" : "single", tools: toolSummary, system: systemOn,
        });
        const fitted = fitContextPack(contextPack, { render, limitTokens: seedLimit });
        seedFit = { fits: fitted.fits, tokens: fitted.tokens, cuts: fitted.cuts, limit: seedLimit, base: fixedTokens, baseMeasured: Number.isSafeInteger(measuredBase), requestLimit };
        if (fitted.cuts.length > 0 && log) log("gate.review-pack-cut", { workerSessionID: sessionID, reviewID: dispatchReviewID, cuts: fitted.cuts, tokens: fitted.tokens, limit: seedLimit });
        if (!fitted.fits) {
          hostPackTooLarge = `REVIEW_CONTEXT_PACK_TOO_LARGE: the first pass's prompt needs about ${fitted.tokens} tokens after every cut that may be made (${fitted.cuts.join(", ") || "none"}), and this round's request budget leaves ${seedLimit} for it: ${requestLimit} per request, of which about ${fixedTokens} are the system prompt and tool definitions${Number.isSafeInteger(measuredBase) ? "" : " (an estimate: not yet measured for this model)"}, ${requestShares(roundBudget, { limit: requestLimit }).work} the investigation and ${requestShares(roundBudget, { limit: requestLimit }).reserve} the conclusion`;
        }
      }
      // The conversations of this round, pass by pass: the integrity pass gets one of its own (openPass below).
      const passSessions = [{ phase: twoPass ? "blind" : "single", sessionID: session.reviewerSessionID }];
      contextPack.boundary.passSessions = [...passSessions];
      const measuredPasses = new Set();

      let decision;
      let roundChecks = [];
      let retriedForContext = false;
      // v3.1: the narrower retry, when one ran: what changed (the round's record and the metadata say it).
      let narrowed = null;
      try {
        await session.beginReview({ reviewID: dispatchReviewID, round: dispatchRound, focus, model: dispatchModelFinal,
          checkpointFingerprint: beforeCheckpoint.available ? beforeCheckpoint.fingerprint : null, gitHead: head,
          observationID: observation?.id,
          inputBoundary: beforeInput,
          ...(coreMark ? { mark: coreMark } : {}),
          ...(resume ? { resumeAttempts: resume.attempts } : {}) });
        const opening = await stateCriterion(session);
        // v3.4: what Core's gate says requires this review is a floor for this round as well (known from this statement
        // on the first round of a session): a higher tier means its budget, model and two passes.
        if (v3 && routing && requiredOf(opening)?.length) {
          const required = requiredOf(opening);
          routing.required = required;
          routing.risks = [...new Set([...(routing.risks ?? []), ...required.map((entry) => entry.rule)])];
          const floorTier = required.map((entry) => RISK_FLOOR[entry.rule]).reduce((top, next) => (tierRank(next) > tierRank(top) ? next : top), routing.tier);
          if (tierRank(floorTier) > tierRank(routing.tier)) {
            const from = routing.tier;
            routing.tier = floorTier;
            routing.escalations.push({ from, to: floorTier, phase: null, code: "core-required", reason: `Core's gate requires this review: ${required.map((entry) => RISK_WORDS[entry.rule]).join(", ")}`, at: new Date().toISOString() });
            dispatchModelFinal = planTier(floorTier);
            if (typeof reviewer.setModel === "function" && reviewer.model !== dispatchModelFinal) reviewer.setModel(dispatchModelFinal);
            meter.retier(rb, { requestLimit: requestLimitFor(rb, modelWindow), ceiling: windowCeiling(modelWindow) });
            twoPass = !resume && !singleFor(routing);
            passSessions[0].phase = twoPass ? "blind" : "single";
            contextPack.boundary.passSessions = [...passSessions];
            if (log) log("gate.review-required-floor", { workerSessionID: sessionID, round: dispatchRound, from, to: floorTier, required });
          }
        }
        if (typeof onProgress === "function" && routing) { try { await onProgress({ status: "reviewing", phase: twoPass ? "blind" : "single", tier: routing.tier, required: routingRequiredWords(routing) }); } catch { /* display only */ } }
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
            // v3.5: the protocol's style for this round's prompts
            style: styleOfDepth(deep ? "deep" : "fast"),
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
            // v2: what the reviewer may call (the prompt is generated from the gate's own policy), the round's
            // budget, this round's check receipts so far, and which pass is running (the gate withholds the
            // worker's own account during the blind pass).
            tools: toolSummary,
            budget: rb,
            // v3: a pass that could not finish inside its tier, or that found what a lower tier should not settle,
            // moves the round up (review-tier.js escalationFor): recorded with its reason, and never down.
            ...(routing ? { tier: routing.tier, escalate: async ({ phase = null, source = null, answer = null, failure = null } = {}) => {
              // `source`: the pass whose answer or failure asks for it; `phase`: the pass that then runs higher.
              const step = escalationFor({ tier: routing.tier, phase: source ?? phase ?? "blind", answer, failure, policy });
              if (!step) return null;
              const from = routing.tier;
              routing.tier = step.to;
              routing.escalations.push({ from, to: step.to, phase, code: step.code, reason: step.reason, at: new Date().toISOString() });
              const model = planTier(step.to);
              meter.retier(rb, { requestLimit: requestLimitFor(rb, modelWindow), ceiling: windowCeiling(modelWindow) });
              // The rounds after this one start no lower.
              session.tierFloor = { tier: step.to, reason: `round ${dispatchRound} was escalated: ${step.reason}`.slice(0, 400), at: new Date().toISOString() };
              if (log) log("gate.review-escalated", { workerSessionID: sessionID, reviewID: dispatchReviewID, round: dispatchRound, from, to: step.to, phase, code: step.code, reason: step.reason, model });
              return { model, tier: step.to, reason: step.reason };
            } } : {}),
            ...(singleFor(routing) ? { passes: "single" } : {}),
            // The review protocol is the session's system prompt (activation.js), and the round's meter: every step's
            // usage, the gate's refusals near the budget, and the stop of a pass that outgrows it.
            systemPrompt: systemOn,
            meter,
            seedLimit: seedFit?.limit ?? null,
            // A resumed round that stays in its conversation is counted from that conversation's size.
            ...(resume && !hostRotatedThisDispatch && Number.isSafeInteger(hostPressureAssessment?.currentUsedTokens)
              ? { conversationTokens: hostPressureAssessment.currentUsedTokens } : {}),
            // This round's receipts: those of a pass already closed, and the running pass's own.
            listChecks: () => [...roundChecks, ...(scratch && typeof scratch.listChecks === "function" && session.reviewerSessionID ? scratch.listChecks(session.reviewerSessionID) ?? [] : [])],
            onStep: (step, { phase, sessionID: stepSession, fresh = false } = {}) => {
              const usage = stepUsage(step?.tokens);
              if (!usage) return;
              // `next`: what the conversation's next request holds, the step's own tool output included (the meter took
              // it before the step was reported).
              session.hostLastStep = { sessionID: stepSession ?? session.reviewerSessionID, ...usage, next: meter.projected(), at: new Date().toISOString() };
              // The first step of a pass that opened its conversation measures the fixed part of a request on this model:
              // later passes and rounds plan with it. A continuation, or a pass in pass 1's conversation, carries earlier
              // history in that first prompt, and a figure past the share a fixed part may take is not one: neither is kept.
              const key = `${phase}:${stepSession}`;
              if (!fresh || measuredPasses.has(key)) return;
              measuredPasses.add(key);
              const measured = meter.measuredBase();
              if (measured === null) return;
              if (!plausibleBase(measured, rb, { limit: requestLimit })) {
                if (log) log("gate.request-base-ignored", { workerSessionID: sessionID, model: dispatchModelFinal, measured, requestLimit });
                return;
              }
              meter.setBase(measured);
              if (!isMock) void Promise.resolve().then(() => baseStore.write(dispatchModelFinal, measured)).catch(() => {});
            },
            // The integrity pass runs in a fresh conversation of its own, seeded by the reviewer with pass 1's findings.
            ...(isMock ? {} : { openPass: async (phase) => {
              const previous = session.reviewerSessionID;
              // The new conversation first: when it cannot be opened, pass 2 follows in pass 1's, with pass 1's scratch.
              const rotated = await session.rotateHostSession({
                reason: "fresh-pass", reviewID: dispatchReviewID, round: dispatchRound, model: dispatchModelFinal, modelSource: modelSourceFinal,
                directory: directory ?? session.directory ?? process.cwd(), agent: reviewer.agent, ...hostSeams, metadata: reviewStamp("second"),
              });
              try { roundChecks.push(...(scratch?.listChecks?.(previous) ?? [])); } catch { /* the receipts stay with the old host session */ }
              if (scratchRound) {
                try { await scratch.endRound(previous); } catch { /* scratch cleanup never breaks a review */ }
                scratchRound = null;
              }
              identity.markReviewerSession(session.reviewerSessionID, { source: "host-rotation", workerSessionID: sessionID, model: sessionModel, persist: true });
              bindRound(previous);
              passSessions.push({ phase, sessionID: session.reviewerSessionID });
              contextPack.boundary.passSessions = [...passSessions];
              contextPack.boundary.reviewerSessionID = session.reviewerSessionID;
              if (scratch && typeof scratch.beginRound === "function") {
                try {
                  scratchRound = await scratch.beginRound({ workerSessionID: sessionID, reviewerSessionID: session.reviewerSessionID,
                    reviewID: dispatchReviewID, round: dispatchRound, workspaceDir: directory ?? session.directory ?? process.cwd(),
                    observationID: observation?.id, meter });
                } catch { contextPack.coverageGaps.push("review scratch unavailable for the integrity pass; its checks cannot be assumed to have run"); }
              }
              announceReviewerSession(onReviewerSession, session.reviewerSessionID);
              // v3.1: a pass that follows the narrower retry is as narrow (the lean tool set).
              if (narrowed) narrowSessions.add(session.reviewerSessionID);
              if (log) log("gate.reviewer-pass-opened", { workerSessionID: sessionID, phase, from: rotated.from, to: rotated.to, reviewID: dispatchReviewID, round: dispatchRound });
              return session.reviewerSessionID;
            } }),
            onPhase: async (phase) => {
              roundState.phase = phase;
              if (typeof onProgress === "function") { try { await onProgress({ status: "reviewing", phase, tier: routing?.tier ?? null, required: routingRequiredWords(routing) }); } catch { /* display only */ } }
              if (session.reviewObligation?.state === "in_flight") {
                session.reviewObligation = { ...session.reviewObligation, phase };
                await session.persist().catch(() => {});
              }
            },
          };
          announceReviewerSession(onReviewerSession, session.reviewerSessionID);
          // Every conversation a round dispatches to is marked as the reviewer's (each rotation marks its own).
          if (!isMock && session.reviewerSessionID && !identity.isReviewerSession(session.reviewerSessionID)) {
            identity.markReviewerSession(session.reviewerSessionID, { source: "host-session", workerSessionID: sessionID, model: sessionModel, persist: true });
          }
          decision = await reviewer.review(reviewRequest);
          // P5 provider-overflow recovery: one rotation plus one bounded retry
          // for a verified context overflow, preserving reviewID/round/model.
          // Rate limits, auth/provider errors, timeouts, and cancellations are
          // never treated as context pressure.
          if (!isMock && !hostRotatedThisDispatch && decision?.executionState === "error") {
            const hostAction = decideHostFailureAction({
              executionState: decision.executionState,
              cause: decision.cause,
              reason: decision.reason,
              alreadyRotated: false,
            });
            // v3.1: a pass the round's own limits stopped, or one whose thinking used the whole answer allowance, is
            // the reviewer's own capacity as much as a context error is: the reviewer retries it, narrower, once.
            const failure = hostAction.action === "rotate-and-retry" || !v3 || !NARROWABLE_FAILURE.test(`${decision.reason ?? ""} ${decision.cause ?? ""}`)
              ? hostAction : { action: "rotate-and-retry", failureClass: "reviewer-capacity" };
            if (failure.action === "rotate-and-retry") {
              retriedForContext = true;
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
              const overflowed = session.reviewerSessionID;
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
                ...hostSeams,
                metadata: reviewStamp(null),
              });
              hostRotatedThisDispatch = true;
              identity.markReviewerSession(session.reviewerSessionID, { source: "host-rotation", workerSessionID: sessionID, persist: true });
              bindRound(overflowed);
              if (scratch?.beginRound) {
                try { scratchRound = await scratch.beginRound({ workerSessionID: sessionID,
                  reviewerSessionID: session.reviewerSessionID, reviewID: dispatchReviewID, round: dispatchRound,
                  workspaceDir: directory ?? session.directory ?? process.cwd(), observationID: observation?.id, meter }); }
                catch { contextPack.coverageGaps.push("review scratch unavailable after host rotation; checks cannot be assumed to have run"); }
              }
              contextPack.boundary.reviewerSessionID = session.reviewerSessionID;
              announceReviewerSession(onReviewerSession, session.reviewerSessionID);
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
                capTokens: pressureCap,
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
                // The retry's conversation holds none of the failed attempt's evidence: it gets an account of its own,
                // planned with what the failed attempt measured. The failed attempt's figures stay in the record.
                failedAttemptUsage = meter.usage();
                // v3.1: the retry is narrower, not the same round again (2026-11-12: three conversations of one
                // round failed the same way): lighter thinking, fewer steps and tool calls, less evidence, and only
                // the tools a review of the change itself needs. It says so to the reviewer.
                const narrowBudget = v3 ? narrowRetryBudget(rb) : rb;
                let narrowModel = dispatchModelFinal;
                if (v3) {
                  try { narrowModel = resolveReasoning({ model: dispatchModelFinal, target: NARROW_EFFORT, catalog: tierCatalog }).model ?? dispatchModelFinal; } catch { narrowModel = dispatchModelFinal; }
                  if (narrowModel !== dispatchModelFinal && typeof reviewer.setModel === "function") reviewer.setModel(narrowModel);
                  narrowSessions.add(session.reviewerSessionID);
                  contextPack.coverageGaps.push(NARROW_RETRY_NOTE);
                  narrowed = { from: dispatchModelFinal, to: narrowModel, steps: narrowBudget.steps, toolCalls: narrowBudget.toolCalls, failure: failure.failureClass };
                  if (log) log("gate.review-narrowed", { workerSessionID: sessionID, reviewID: dispatchReviewID, round: dispatchRound, ...narrowed });
                  if (typeof onProgress === "function") { try { await onProgress({ status: "retrying", phase: null, note: "retrying narrower" }); } catch { /* display only */ } }
                }
                meter = createRoundMeter(narrowBudget, { requestLimit: requestLimitFor(narrowBudget, modelWindow), base: failedAttemptUsage.baseTokens, ceiling: windowCeiling(modelWindow) });
                roundState.meter = meter;
                if (scratchRound) scratchRound.meter = meter;
                decision = await reviewer.review({
                  ...reviewRequest,
                  ...(v3 ? { budget: narrowBudget, requestedModel: narrowModel } : {}),
                  meter,
                  reviewerSessionID: session.reviewerSessionID,
                  ...(retryResume ? { resume: retryResume } : {}),
                  contextPack,
                });
                const exhausted = decideHostFailureAction({ executionState: decision?.executionState,
                  cause: decision?.cause, reason: decision?.reason, alreadyRotated: true });
                const stillShort = v3 && decision?.executionState === "error" && NARROWABLE_FAILURE.test(`${decision.reason ?? ""} ${decision.cause ?? ""}`);
                if (exhausted.action === "fail" || stillShort) decision = { ...decision, executionState: "error", verdict: null,
                  cause: v3 ? "reviewer-capacity" : "context-pack-too-large", reason: `${v3 ? "REVIEWER_CAPACITY" : "REVIEW_CONTEXT_PACK_TOO_LARGE"}: ${decision.reason}` };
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
        await stateCriterion(session);
        throw error;
      } finally {
        if (session.reviewerSessionID) activeRounds.delete(session.reviewerSessionID);
        if (scratchRound) {
          try {
            await scratch.endRound(session.reviewerSessionID);
          } catch {
            // Scratch cleanup never breaks a review outcome.
          }
        }
      }

      const afterCheckpoint = beforeCheckpoint.available ? await snapshot(directory ?? session.directory ?? process.cwd()) : beforeCheckpoint;
      // v3: the dependency manifests and lockfiles as they are at the round's end (part of what the verdict vouches for).
      let roundEnvironment = null;
      // ... and the identity of the code itself (workspace-state.js): the same before and after a commit of it.
      let reviewedState = { kind: "unbound", id: null };
      if (v3 && !isMock) {
        try { roundEnvironment = await environmentDigest(directory ?? session.directory ?? process.cwd()); } catch { roundEnvironment = null; }
        try {
          reviewedState = await codeState({ directory: directory ?? session.directory ?? process.cwd(),
            changes: changes?.available && typeof changes.fingerprint === "string" ? changes.fingerprint : null });
        } catch { reviewedState = { kind: "unbound", id: null }; }
      }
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
      // Without git, the host's change records are the witness: did the reviewed files or the session's record
      // count move while the review ran?
      let changeStale = false;
      if (changes?.available && !signal?.aborted) {
        try {
          const after = await changeFingerprint({ sessionIDs: [sessionID], paths: Object.keys(changes.snapshot), ...(changeFeed ? { feed: changeFeed } : {}) });
          changeStale = after.available === true && after.fingerprint !== changes.fingerprint;
        } catch { /* no witness: the freshness of a non-git workspace stays unverified, as the pack says */ }
      }
      const observationResult = observation ? await observation.finish() : null;
      // All asynchronous freshness checks finish before the final cancellation
      // gate. Result construction, round recording, and the obligation state
      // transition below are synchronous until settleReview persists them.
      if (signal?.aborted) decision = { ...decision, executionState: "cancelled", verdict: null, cause: "cancelled",
        reason: "review cancelled before settlement; late output cannot clear the obligation" };
      const changedDuringReview = Boolean(observationResult?.changed) || changeStale ||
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
      const reviewerVerdict = ACCEPTED_VERDICTS.has(rawVerdict) ? rawVerdict : null;
      const stale = changedDuringReview || checkpointLost || inputChanged || inputLost;
      // No verdict: NOT REVIEWED, said first, with its cause and what the worker does now (review-obligation.js).
      // Core's own diagnostic, its advice to switch models among it, is kept for the record, not handed to the worker.
      let notReviewed = executionState !== "completed" || reviewerVerdict === null
        ? notReviewedOf({ executionState, cause: decision?.cause ?? null, contextError: executionState === "error" ? contextErrorOf(decision?.reason ?? "") : null, retried: retriedForContext })
        : null;
      // The plugin's own account of the failure (a timeout, a reviewer answer without a verdict line) follows the
      // sentence; a host's error projection, which carries the host's own advice, stays in the record and metadata.
      if (notReviewed && typeof decision?.reason === "string" && decision.reason.length > 0 && hostFailureOf(decision.reason).type === null
          && !/^(?:REVIEW_CONTEXT_PACK_TOO_LARGE|REVIEWER_CAPACITY)/.test(decision.reason) && decision.cause !== "cancelled-by-user") {
        notReviewed = { ...notReviewed, reason: `${notReviewed.reason.replace(/\.$/, "")} (${decision.reason.slice(0, 300)}).` };
      }

      // Host-known mechanical evidence: the check receipts this round's own runs produced, each with whether it
      // still speaks for the candidate (false once the workspace moved; unknown where no checkpoint can say).
      const receipts = (Array.isArray(roundChecks) ? roundChecks : []).map(receipt => ({ ...receipt,
        currentCandidateApplicable: stale ? false : afterCheckpoint.available
          ? receipt.candidate?.workspaceAfter === afterCheckpoint.fingerprint && receipt.candidate?.workspaceUnchanged === true
          : null,
      }));

      // v2: the reviewer's answer(s) are applied to the findings ledger in order (the blind pass, then the integrity
      // pass), and the round's verdict is what the ledger says: an open blocker fails it, nothing else does.
      let verdict = reviewerVerdict;
      let v2 = null;
      let integrityIncomplete = null;
      if (executionState === "completed" && reviewerVerdict !== null) {
        const answers = Array.isArray(decision.answers) && decision.answers.length > 0 ? decision.answers : [{
          verdict: reviewerVerdict, reason: decision.reason,
          ...(typeof decision.feedback === "string" ? { feedback: decision.feedback } : {}),
          ...(Array.isArray(decision.findings) ? { findings: decision.findings } : {}),
          ...(Array.isArray(decision.claims) ? { claims: decision.claims } : {}),
          ...(Array.isArray(decision.not_reviewed) ? { not_reviewed: decision.not_reviewed } : {}),
        }];
        let ledger = session.ledger, applied = null, settledClaims = null;
        const made = [], notes = [], notReviewed = [];
        const openedThisRound = new Set();
        for (const [index, given] of answers.entries()) {
          // A later pass closes nothing it does not name: its answer without a findings list reports none, so a
          // listless looks_good of the integrity pass cannot close what the blind pass opened (only a listless answer
          // may close the prose findings a listless answer opened, and that is the first pass's alone).
          let answer = index > 0 && !Array.isArray(given.findings) ? { ...given, findings: [] } : given;
          if (index > 0) {
            // The candidate does not move within a round (a change makes it stale): a later pass that calls a finding of
            // this round fixed is arguing, not observing, and is read as a withdrawal, which needs new evidence.
            answer = { ...answer, findings: answer.findings.map((finding) => (isPlainObject(finding) && openedThisRound.has(finding.id) && finding.status === "fixed"
              ? { ...finding, status: "withdrawn" } : finding)) };
            // A claim the later pass does not answer keeps what the earlier pass found.
            const named = new Set((Array.isArray(answer.claims) ? answer.claims : []).map((claim) => claim?.id));
            const carried = (settledClaims ?? []).filter((claim) => !named.has(claim.id) && claim.status !== "unverified")
              .map((claim) => ({ id: claim.id, status: claim.status, evidence: Array.isArray(claim.evidence) ? claim.evidence : [], ...(claim.note ? { note: claim.note } : {}) }));
            if (carried.length) answer = { ...answer, claims: [...(Array.isArray(answer.claims) ? answer.claims : []), ...carried] };
          }
          applied = applyRound({ answer, ledger, asked, receipts, round: dispatchRound, reviewID: dispatchReviewID });
          for (const change of applied.changes) if (change.change === "opened") openedThisRound.add(change.id);
          settledClaims = settledClaims ? combineClaims(settledClaims, applied.claims) : applied.claims;
          ledger = applied.ledger;
          made.push(...applied.changes); notes.push(...applied.notes); notReviewed.push(...applied.notReviewed);
        }
        const integrity = decision.passes?.mode === "two-pass" ? decision.passes.integrity : null;
        if (integrity && integrity.state !== "completed") {
          // v3.2: said in words; the host's own error (JSON, session ids) stays in the round's passes record.
          notReviewed.push(`the integrity pass did not complete (${integrityWhy(integrity)}): the worker's own account and transcript were not checked against the record`);
          // A round that found nothing in pass 1 is no pass without pass 2: the pass that checks the worker's account
          // is the one a worker's own report could otherwise get past (its size is the worker's to make).
          if (applied.verdict === "looks_good" && integrityRule !== "advisory") integrityIncomplete = { state: integrity.state, ...(integrity.reason ? { reason: String(integrity.reason).slice(0, 200) } : {}) };
        }
        // v3.2: a looks_good the round's budget cut short is no pass: the reviewer names what it did not reach, and its
        // calls were refused for the budget before it concluded. Typed "partial", INCONCLUSIVE, retryable; the next
        // round starts with those parts (2026-11-12, ses_e2cc88f33: "the verdict below rests only on what I read").
        const cutShort = (() => { try { const used = meter.usage(); return (used.refusedAfterLimit ?? 0) > 0 || (Array.isArray(used.passes) && used.passes.some((pass) => (pass.refused ?? 0) > 0)); } catch { return false; } })();
        const reviewerGaps = [...new Set(notReviewed.filter((item) => !/^the integrity pass did not complete/.test(item)))];
        if (!integrityIncomplete && applied.verdict === "looks_good" && cutShort && reviewerGaps.length > 0) {
          integrityIncomplete = { kind: "partial", state: "partial", reason: `the round's budget stopped the reviewer before ${reviewerGaps.length} part(s)`, notChecked: reviewerGaps.slice(0, 12) };
        }
        session.ledger = ledger;
        // "pass" is the older word for looks_good; a reader that knows it keeps seeing it.
        verdict = applied.verdict === "looks_good" && reviewerVerdict === "pass" ? "pass" : applied.verdict;
        session.loop = settleLoop(session.loop, { passed: applied.verdict === "looks_good" && !stale && !integrityIncomplete, round: dispatchRound,
          reviewID: dispatchReviewID, inputDigest: humanDigest, max: iterationLimit });
        if (changes?.available) session.changeSnapshot = { round: dispatchRound, at: new Date().toISOString(), files: changes.snapshot };
        else if (Array.isArray(changeEvidence?.files)) {
          // In git, what this round's pack quoted of each changed file: the next round inlines only what moved since.
          session.changeSnapshot = quotedDiffSnapshot(changeEvidence, { round: dispatchRound, cuts: seedFit?.cuts ?? [] });
        }
        v2 = {
          schema: 2, outcome: outcomeOf({ verdict: applied.verdict, loop: session.loop, integrityIncomplete }), reviewerVerdict: applied.reviewerVerdict,
          ledger: session.ledger, changes: made, claims: settledClaims ?? [], asked,
          notReviewed: [...new Set(notReviewed)], notes: [...new Set(notes)],
          independence: independenceRecord, loop: session.loop,
          passes: decision.passes ?? { mode: "single" },
          ...(routing ? { routing, reasoning } : {}),
          budget: { ...meter.usage(), ...(variantCapped ? { variantCapped } : {}), ...(narrowed ? { narrowed } : {}),
            ...(roundState.toolDefinitions.size ? { toolDefinitions: [...roundState.toolDefinitions.values()] } : {}), ...(seedFit ? { seedTokens: seedFit.tokens, seedLimit: seedFit.limit, cuts: seedFit.cuts } : {}),
            ...(failedAttemptUsage ? { failedAttempt: { steps: failedAttemptUsage.steps, maxPrompt: failedAttemptUsage.maxPrompt,
              reasoningTokens: failedAttemptUsage.reasoningTokens, evidenceTokens: failedAttemptUsage.evidenceTokens } } : {}) },
        };
      }

      const { completionState, taskStatus } = completionGate({ executionState, verdict,
        stale, reviewObligation: session.reviewObligation, loop: session.loop, integrityIncomplete });

      const result = {
        executionState,
        verdict,
        reason: notReviewed ? notReviewed.reason
          : typeof decision?.reason === "string" && decision.reason.length > 0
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
      if (v2) {
        // `verdict` stays the three-valued verdict older readers know; `outcome` is the round's typed end state
        // (max_iterations_reached when the loop ended at its limit).
        result.outcome = v2.outcome;
        result.reviewerVerdict = v2.reviewerVerdict;
        result.v2 = v2;
        result.loop = session.loop;
      }
      if (independenceRecord) result.independence = independenceRecord;
      if (notReviewed) {
        result.notReviewed = notReviewed;
        if (typeof decision?.reason === "string" && decision.reason.length > 0) result.hostFailure = hostFailureOf(decision.reason);
      }
      if (variantCapped) result.variantCapped = variantCapped;
      if (narrowed) result.narrowed = narrowed;
      // v3: where the round was routed and what it used (reported for a round without a verdict too), the gate state
      // it reached, and the signed record of both (verdict-credential.js).
      if (routing) { result.routing = routing; result.reasoning = reasoning; result.usage = meter.usage(); }
      if (v3 && !isMock) {
        const bound = reviewedState;
        // Outside git and without Core's change list nothing can later show the code is what was reviewed. Such a
        // pass is marked unbound; for a critical round it is no pass.
        const unbound = bound.kind === "unbound";
        const gate = gateStateOf({ executionState, verdict, stale, integrityIncomplete,
          obligation: session.reviewObligation?.state === "in_flight" ? null : session.reviewObligation, loop: session.loop,
          cause: typeof decision?.cause === "string" ? decision.cause : null, bound: !(unbound && routing?.tier === "L3") });
        const reviewers = [...new Set([decision?.passes?.blind?.sessionID, decision?.passes?.integrity?.sessionID, session.reviewerSessionID].filter((id) => typeof id === "string" && id))];
        result.gate = { ...gate, ...(routing ? { tier: routing.tier } : {}), bound: !unbound };
        result.credential = authority.issue({ workerSessionID: sessionID, reviewID: result.reviewID, round: dispatchRound, verdict: verdict ?? null, gate,
          tier: routing?.tier ?? null, touchesGate: routing?.touches_gate === true, reviewer: { model: executionModel, sessions: reviewers }, state: bound, environment: roundEnvironment,
          mark: typeof contextPack.boundary?.mark === "string" ? contextPack.boundary.mark : null,
          openFindings: Array.isArray(session.ledger?.findings) ? session.ledger.findings.filter((f) => f?.status === "open" && f?.severity === "blocker").map((f) => f.id) : [] });
        session.credential = result.credential;
        freshness.delete(sessionID);
      }
      if (seedFit) result.seed = { tokens: seedFit.tokens, limit: seedFit.limit, cuts: seedFit.cuts, base: seedFit.base, baseMeasured: seedFit.baseMeasured, requestLimit: seedFit.requestLimit };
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
      if (stale) result.stale = true;
      if (integrityIncomplete) result.integrityIncomplete = integrityIncomplete;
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
        // The record keeps the host's own diagnostic; the result says it in the worker's terms.
        reason: notReviewed && typeof decision?.reason === "string" && decision.reason.length > 0 ? decision.reason : result.reason,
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
          // What the round came to, compact: the ledger itself is the session's, not the round's.
          v2: v2 ? {
            outcome: v2.outcome, reviewerVerdict: v2.reviewerVerdict, independence: independenceRecord,
            findings: { opened: changedIDs(v2, "opened"), closed: v2.changes.filter((change) => change.change === "fixed" || change.change === "withdrawn").map((change) => change.id),
              openBlockers: openBlockers(session.ledger).map((finding) => finding.id) },
            claims: claimTally(v2.claims), notReviewed: v2.notReviewed.length,
            // v3.2: what the round did not reach, so the next round starts there (context-pack.js §9)
            notReached: v2.notReviewed.filter((item) => !/^the integrity pass did not complete/.test(item)).slice(0, 12).map((item) => String(item).slice(0, 240)),
            iteration: session.loop.iteration, maxIterations: session.loop.max,
            passes: v2.passes, budget: v2.budget, receipts: receipts.length,
          } : null,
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
      // Core's close check follows the obligation: open until a round passes on the frozen mark (a mark read now
      // stands in when none could be read at the freeze), or as this round left it.
      if (closeCriterion?.available && !isMock) {
        const passedNow = session.reviewObligation === null && result.executionState === "completed" && ["looks_good", "pass"].includes(result.verdict) && result.stale !== true;
        // Only the mark read at the freeze vouches for what this round saw: a mark read now would also cover steps the
        // worker took while it ran. A pass without one replaces "running" with what is true, and asks for another round.
        const mark = passedNow ? contextPack.boundary.mark ?? null : null;
        const answer = await stateCriterion(session, passedNow && mark ? { passed: { reviewID: result.reviewID, round: dispatchRound, verdict: result.verdict, mark,
          ...(result.credential ? { stateID: result.credential.state?.id ?? null, environment: result.credential.environment?.digest ?? null, tier: result.credential.tier ?? null, touchesGate: result.credential.touches_gate === true } : {}) } }
          : passedNow ? { criterion: { status: "open", reason: `review round ${dispatchRound} passed, but Core's mark could not be read when the round was frozen`,
            next: "Request review again: a round whose freeze Core has marked can vouch for the current changes." } } : {});
        if (answer) result.closeCriterion = { recorded: answer.recorded === true, ...(answer.held !== undefined ? { held: answer.held } : {}), ...(answer.reason ? { reason: answer.reason } : {}),
          ...(answer.open && typeof answer.open === "object" ? { open: { why: answer.open.why ?? null, reason: answer.open.reason ?? null } } : {}) };
      }
      Object.assign(result, completionGate({ ...result, reviewObligation: session.reviewObligation, loop: session.loop }));
      result.reviewObligation = session.reviewObligation;
      // Mechanical evidence: a claim about a command's exit status is confirmed only when a receipt of this
      // round's own run backs it (src/findings.js settleClaims); prose stays an assertion.
      result.mechanicalEvidence = receipts;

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
        v2: result.v2,
        notReviewed: result.notReviewed,
        ...(result.routing ? { routing: { tier: result.routing.tier }, required: routingRequiredWords(result.routing) } : {}),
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

    /**
     * The reviewer visual_* call this gate admitted under `callID`, while it runs (REV-3): {tool, args, at,
     * observed?}. The activation shell wrapper uses it to recognise that tool's own CLI call.
     */
    admittedPerceptionCall(sessionID, callID) {
      if (typeof sessionID !== "string" || typeof callID !== "string") return null;
      const entry = admittedPerception.get(`${sessionID}:${callID}`);
      if (!entry) return null;
      if (Date.now() - entry.at > ADMITTED_PERCEPTION_TTL_MS) {
        admittedPerception.delete(`${sessionID}:${callID}`);
        return null;
      }
      return entry;
    },

    /** Persistent Reviewer session registry (one per worker session). */
    sessions,

    /**
     * Get the persistent ReviewerSession for a worker session.
     * @param {string} workerSessionID
     * @returns {import("./session-memory.js").ReviewerSession | null}
     */
    getSession: (workerSessionID) => sessions.get(workerSessionID),
    /** v3.5: the protocol style of a reviewer session's current round (its system prompt): "terse" or "default". */
    styleOf: (reviewerSessionID) => {
      const workerSessionID = typeof reviewerSessionID === "string" ? identity.bindingOf(reviewerSessionID)?.workerSessionID ?? null : null;
      return styleOfDepth(workerSessionID ? depthByWorker.get(workerSessionID) : "fast");
    },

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
    getReviewObligation: async (workerSessionID) => {
      const session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false });
      if (!session) return null;
      if (session.reviewObligation || !v3) return session.reviewObligation ?? null;
      return (await passStanding(session)).obligation;
    },
    /**
     * v3: what the gate may rest on for this worker session now: {state, cause, retryable, credential?: {reason}}.
     * PASS only for a recorded pass whose signed record verifies for this session and for the code and manifests as
     * they are at this moment.
     */
    getGate: async (workerSessionID, row = null) => {
      // Asked by Core's close check (it hands over its own row): never from the kept answer.
      if (row) freshness.delete(workerSessionID);
      const session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false });
      if (!session) return { state: "INCONCLUSIVE", cause: "no-review", retryable: true };
      const last = session.rounds[session.rounds.length - 1] ?? null;
      const open = session.reviewObligation;
      if (open) {
        if (open.state === "in_flight" && !activeRoundFor(workerSessionID)) return { state: "PENDING_RECOVERY", cause: "interrupted", retryable: true };
        return gateStateOf({ executionState: last && last.reviewID === open.reviewID && last.verdict ? "completed" : "error", verdict: last?.reviewID === open.reviewID ? last.verdict : null,
          stale: last?.stale === true, obligation: open, loop: session.loop, cause: open.cause ?? open.reason ?? null });
      }
      if (!last) return { state: "INCONCLUSIVE", cause: "no-review", retryable: true };
      if (!v3) return gateStateOf({ executionState: "completed", verdict: last.verdict, stale: last.stale === true, loop: session.loop });
      const standing = await passStanding(session);
      // After a restart this process cannot check the signature it gave before (the key is gone). Core's own row is
      // then the record of the pass: it stands when the code and the manifests are what the row says they were.
      if (standing.obligation && ["foreign", "missing"].includes(standing.check.reason) && row && row.gate === "PASS" && row.status !== "open"
        && typeof row.state_id === "string" && (!row.review_id || row.review_id === last.reviewID)) {
        let now = null, environment = null;
        try { now = await codeState({ directory: session.directory ?? null }); } catch { now = null; }
        try { environment = await environmentDigest(session.directory ?? null); } catch { environment = null; }
        if (now?.id && now.id === row.state_id && (!row.env_digest || row.env_digest === "none" || environment?.digest === row.env_digest)) {
          return { state: "PASS", cause: "reviewer", retryable: false, credential: { reason: "core-row", detail: "the code and manifests match the row Core recorded for this round" } };
        }
        return { state: "INCONCLUSIVE", cause: now?.id && now.id !== row.state_id ? "stale-code" : environment && row.env_digest && environment.digest !== row.env_digest ? "stale-environment" : "state-unknown", retryable: true };
      }
      return standing.obligation ? { state: standing.check.gate ?? "INCONCLUSIVE", cause: standing.check.reason, retryable: true, credential: { reason: standing.check.reason, detail: standing.check.detail ?? null } }
        : ["looks_good", "pass"].includes(last.verdict) ? { state: "PASS", cause: "reviewer", retryable: false, credential: { reason: standing.check?.reason ?? "valid", ...(standing.check?.unchecked ? { unchecked: standing.check.unchecked } : {}) } }
          : gateStateOf({ executionState: "completed", verdict: last.verdict, stale: last.stale === true, loop: session.loop });
    },
    /** Drop the kept answer of the standing check for a session (a caller that knows the workspace moved). */
    forgetStanding: (workerSessionID) => { freshness.delete(workerSessionID); },
    /** v3: before a model call of a reviewer session (activation.js context hook): the answer's cap, and a refusal when the round's budget does not allow the call. */
    /** v3.2: the tools activation.js wraps; their holds are answered by reviewerNotice instead of the before-hook. */
    registerNoticeTools(ids) { for (const id of Array.isArray(ids) ? ids : []) if (typeof id === "string" && id) noticeTools.add(id); },
    /**
     * v3.2: what a wrapped tool answers instead of running, for a reviewer session: {code, text} or null (run it).
     * The round's own control (its budget, the blind pass) is said to the reviewer as a plain result.
     */
    reviewerNotice(sessionID, tool, args) {
      if (!identity.isReviewerSession(sessionID)) return null;
      const hold = holdOf(sessionID, tool, isPlainObject(args) ? args : {});
      if (!hold) return null;
      remember({ phase: "held", tool, sessionID, decision: hold });
      if (log) log("gate.held", { tool, sessionID, code: hold.code });
      return { code: hold.code, text: `Not run: ${hold.reason}` };
    },
    /** v3.1: whether a reviewer conversation is a narrower retry's (it gets the lean tool set). */
    isNarrowReviewer: (reviewerSessionID) => narrowSessions.has(reviewerSessionID),
    /** v3.1: which tool set a reviewer conversation is sent: "lean" (narrower retry), "core", "perception" or "full". */
    toolProfileOf: (reviewerSessionID) => narrowSessions.has(reviewerSessionID) ? "lean" : activeRounds.get(reviewerSessionID)?.toolProfile ?? "full",
    /** v3.1: what the tool definitions of a reviewer conversation's first request weighed, before and after scoping. */
    noteToolDefinitions(reviewerSessionID, summary) {
      const running = activeRounds.get(reviewerSessionID);
      if (!running || running.toolDefinitions.has(reviewerSessionID) || !summary) return;
      running.toolDefinitions.set(reviewerSessionID, { sessionID: reviewerSessionID, phase: running.phase, profile: summary.profile ?? null,
        before: summary.before, after: summary.after, largest: Array.isArray(summary.largest) ? summary.largest.slice(0, 12) : [] });
      if (log) log("gate.reviewer-tools", { reviewerSessionID, workerSessionID: running.workerSessionID, ...summary, largest: (summary.largest ?? []).slice(0, 8) });
    },
    beforeModelRequest(event) {
      const running = activeRounds.get(event?.sessionID);
      if (!running) {
        // A reviewer conversation whose round is not running is not a review: its round ended, or the host came back
        // from a restart and resumed the interrupted turn by itself (measured on Core 5.54-safe: one more model
        // request, outside every limit). Nothing is sent for it.
        return v3 && typeof event?.sessionID === "string" && identity.isReviewerSession(event.sessionID)
          ? { maxTokens: null, stop: "no review round is running for this reviewer conversation", code: "orphan" } : null;
      }
      let bytes = null;
      try { bytes = Buffer.byteLength(JSON.stringify(event.system ?? [])) + Buffer.byteLength(JSON.stringify(event.messages ?? [])) + Buffer.byteLength(JSON.stringify(event.tools ?? {})); } catch { bytes = null; }
      const options = event.options !== null && typeof event.options === "object" ? event.options : null;
      const before = Number.isFinite(options?.maxTokens) && options.maxTokens > 0 ? options.maxTokens : null;
      const decision = running.meter.precall({ bytes, modelOutput: before });
      if (decision.maxTokens !== null && options) options.maxTokens = before === null ? decision.maxTokens : Math.min(before, decision.maxTokens);
      if (decision.stop && log) log("gate.request-refused", { reviewerSessionID: event.sessionID, workerSessionID: running.workerSessionID, phase: running.phase, code: decision.code, reason: decision.stop });
      return decision;
    },
    /** v3: a provider error of a reviewer session is about to be retried. false: no; {delay}: after that long; undefined: the host decides. */
    beforeRetry(event) {
      const running = activeRounds.get(event?.sessionID);
      if (!running || typeof running.meter.retry !== "function" || !v3) return undefined;
      const attempt = Number.isFinite(event?.attempt) ? event.attempt : 2;
      const hostDelay = event?.decision?.retry === true && Number.isFinite(event.decision.delay) ? event.decision.delay : 0;
      // A provider that asks for more than a minute is not waited for inside a round.
      if (hostDelay > 60_000 || !running.meter.retry(attempt)) {
        if (log) log("gate.retry-refused", { reviewerSessionID: event.sessionID, attempt, hostDelay });
        return false;
      }
      return { delay: Math.max(hostDelay, Math.min(30_000, 1_000 * 4 ** Math.max(0, attempt - 2))) };
    },
    /** A model step of a reviewer session ended (the host's event feed): its usage, whichever step of the pass it was. */
    onStepEnded(payload) {
      const running = activeRounds.get(payload?.sessionID);
      if (!running || !payload?.tokens) return;
      try { running.meter.step(payload.tokens, { finish: typeof payload.finish === "string" ? payload.finish : null, id: typeof payload.assistantMessageID === "string" ? payload.assistantMessageID : null }); } catch { /* accounting never breaks a run */ }
    },
    /**
     * Bounded projection of the latest recorded review round for the worker's
     * per-turn context. A conclusive changes_requested clears the obligation,
     * so without this the findings survived only as one tool result that native
     * or ACP compaction may summarize away. Authority stays with the round record.
     */
    getLastReview: async (workerSessionID) => {
      const session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false })
      const round = session?.getLastReview?.()
      if (!round) return null
      const clip = (text, max) => typeof text === "string" && text.length > 0
        ? (text.length > max ? { text: text.slice(0, max), clipped: true, chars: text.length } : { text, clipped: false })
        : null
      const base = {
        reviewID: round.reviewID, round: round.round, verdict: round.verdict, stale: round.stale === true,
        recorded_at: round.timestamp ?? null, model: round.model ?? null,
        source: { callID: round.callID ?? null, messageID: round.messageID ?? null },
        recovery: "Full review output is the review tool result with this callID; trace_find(text=\"review\") retrieves it after compaction.",
      }
      if (round.schema === 2) {
        // A v2 round: what is open is what the findings ledger says, and the loop says whose move it is.
        const loop = normalizeLoop(session.loop, { max: iterationLimit })
        const blockers = openBlockers(session.ledger)
        const open = loop.state === "accepted" ? false
          : blockers.length > 0 || !["looks_good", "pass"].includes(round.verdict) || round.stale === true
        return {
          ...base, outcome: loop.state === "accepted" ? "accepted_by_user" : loop.state === "max_iterations_reached" && open ? "max_iterations_reached" : round.outcome ?? round.verdict,
          open,
          loop: loopLine(loop),
          independence: round.independence?.level ?? null,
          findings: lastReviewFindings(session.ledger),
          ...(loop.state === "max_iterations_reached" && open ? { hand_over: HAND_OVER } : open ? { to_close: HOW_TO_CLOSE } : {}),
          ...(loop.acceptance ? { accepted_by_user: { findings: loop.acceptance.findings, messageID: loop.acceptance.messageID } } : {}),
          reason: clip(round.reason, 1_000), feedback: clip(round.feedback, 2_000),
        }
      }
      return {
        ...base,
        open: !["looks_good", "pass"].includes(round.verdict) || round.stale === true,
        // What closes it, said with the finding: a worker that answered a refuted claim with a new one, and ended
        // there, left the new claim checked by no one (2026-11-10).
        ...(!["looks_good", "pass"].includes(round.verdict) || round.stale === true
          ? { to_close: "A later review round that returns looks_good, or telling the user plainly which findings stay open. A statement that replaces a refuted claim is a new, unverified claim until a round has checked it." }
          : {}),
        reason: clip(round.reason, 1_000), feedback: clip(round.feedback, 4_000),
      }
    },
    /**
     * The user's latest own message, as the per-turn hook sees it: an acceptance of the open findings closes the
     * review they hold open. Returns {accepted, remaining} or null. Never creates a session.
     */
    noteUserMessage: async (workerSessionID, message) => {
      if (typeof workerSessionID !== "string" || !message || typeof message.text !== "string") return null
      let session = null
      try { session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }) } catch { return null }
      if (!session) return null
      return applyUserMessage(session, message).catch(() => null)
    },
    /** The review loop of a worker session (state, iteration, max), or null when it has no review record. */
    /** Use Core's close-check criterion (src/close-criterion.js createCloseCriterion), where Core offers it. */
    useCloseCriterion: (criterion) => { closeCriterion = criterion && criterion.available ? criterion : null; },
    /**
     * State a worker session's criterion again, once per process, from its durable record: Core keeps the hold across a
     * restart with a generic text until the plugin states it again. Never creates a session.
     */
    restateCriterion: async (workerSessionID) => {
      if (!closeCriterion?.available || typeof workerSessionID !== "string" || stated.has(workerSessionID)) return null;
      if (Date.now() - (restateTried.get(workerSessionID) ?? 0) < 60_000) return null;
      restateTried.set(workerSessionID, Date.now());
      const session = sessions.get(workerSessionID) ?? await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }).catch(() => null);
      if (!session) return null;
      const last = session.rounds.at(-1) ?? null;
      const loop = normalizeLoop(session.loop, { max: iterationLimit });
      // v3: after a load a pass is stated again only when its signed record still verifies (verdict-credential.js); a
      // pass this process cannot verify is left to Core's row and the registered verifier (below).
      const standing = v3 && !session.reviewObligation && last ? await passStanding(session) : null;
      const passed = !session.reviewObligation && last && ["looks_good", "pass"].includes(last.verdict) && last.stale !== true && typeof last.boundary?.mark === "string"
        && (!standing || standing.obligation === null)
        ? { reviewID: last.reviewID, round: last.round, verdict: last.verdict, mark: last.boundary.mark,
          ...(session.credential?.reviewID === last.reviewID ? { stateID: session.credential.state?.id ?? null, environment: session.credential.environment?.digest ?? null, tier: session.credential.tier ?? null, touchesGate: session.credential.touches_gate === true } : {}) } : null;
      // A pass whose signed record an earlier process made (its key is gone: "foreign"/"missing") is not stated again
      // either way: Core's journal row for the round stands, and the verifier registered with Core (getGate with that
      // row) compares the row's state id with the code as it is now. Stating it open here would replace a satisfied
      // row Core already holds.
      if (standing?.obligation && ["foreign", "missing"].includes(standing.check?.reason)) {
        stated.add(workerSessionID);
        if (log) log("gate.restate-left-to-core", { workerSessionID, reviewID: last.reviewID ?? null, reason: standing.check.reason });
        return null;
      }
      if (standing?.obligation) return stateCriterion(session, { criterion: { status: "open", reason: standing.obligation.reason === "stale" ? "the code changed after the review passed" : "the record of the passed review cannot be verified",
        next: "Request review again for the current state." } });
      const accepted = !session.reviewObligation && loop.state === "accepted" && loop.acceptance?.messageID ? { messageID: loop.acceptance.messageID } : null;
      return stateCriterion(session, { passed, accepted });
    },
    getLoop: async (workerSessionID) => {
      const session = await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }).catch(() => null)
      return session ? normalizeLoop(session.loop, { max: iterationLimit }) : null
    },
    /**
     * Which pass a reviewer session's round is in: "blind", "integrity", "single", or null when no round of it runs.
     * The running round is in memory; a process that only holds the durable record reads it there.
     */
    phaseOf: async (reviewerSessionID) => {
      const running = activeRounds.get(reviewerSessionID)
      if (running) return running.phase
      const workerSessionID = identity.bindingOf(reviewerSessionID)?.workerSessionID ?? await sessions.findWorkerSessionID(reviewerSessionID)
      if (!workerSessionID) return null
      const session = sessions.get(workerSessionID) ?? await sessions.reviveFromDisk(workerSessionID, { createIfMissing: false }).catch(() => null)
      const obligation = session?.reviewObligation
      return obligation?.state === "in_flight" && obligation.reviewerSessionID === reviewerSessionID ? obligation.phase ?? null : null
    },
    /** The reviewer tool policy and its summary (what the prompt is generated from). */
    toolPolicy: tools,
    toolSummary,
    deleteSession: (workerSessionID) => sessions.delete(workerSessionID),
    interruptReview: (workerSessionID, { unscopedOnly = false } = {}) => {
      // An interrupted worker turn ends the reviews it waits on; a background review it is not
      // waiting on runs on, like a background subagent. A deleted session ends every review.
      for (const entry of activeReviews.get(workerSessionID) ?? []) {
        if (!unscopedOnly || (!entry.hostSignal && !entry.background)) entry.controller.abort();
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
        policy: tools,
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

      // The running round's pass and budget (a reviewer session with no round running has neither).
      const running = noticeTools.has(tool) ? null : activeRounds.get(sessionID);
      if (running) {
        // Blind pass: what the worker wrote about its own work stays closed. The transcript tools apply this
        // themselves (they return the user's messages and the tool records); these read nothing else.
        if (running.phase === "blind" && (BLIND_WITHHELD.has(tool) || (tool === "trace_find" && typeof args?.ref !== "string"))) {
          const decision = {
            cause: "reviewer-permissions", code: "WITHHELD_IN_BLIND_PASS", route: null,
            reason: `${tool}${tool === "trace_find" ? " without a ref" : ""} reads the worker's own notes and account, which are held back in the blind pass: judge the result against the request first. It opens in pass 2.`,
          };
          remember({ phase: "denied", tool, sessionID, decision });
          if (log) log("gate.denied", decision);
          throw new GateDeniedError(decision);
        }
        const exhausted = running.meter.refuse(tool);
        if (exhausted) {
          const decision = { cause: "reviewer-budget", code: "REVIEW_BUDGET_EXHAUSTED", route: null, reason: exhausted };
          remember({ phase: "denied", tool, sessionID, decision });
          if (log) log("gate.denied", decision);
          throw new GateDeniedError(decision);
        }
      }

      if (WORKER_RECORD_TOOLS.has(tool)) {
        const bound = await workerRecordArgs(sessionID, args);
        if (bound) {
          if (isPlainObject(output) && output.args !== undefined) output.args = bound;
          else if (isPlainObject(input) && input.args !== undefined) input.args = bound;
          else input.input = bound;
        }
      }

      const callID = firstStringOf(input, ["callID", "toolCallID", "id"]);
      if (VISUAL_PERCEPTION.has(tool) && callID !== null) {
        pruneAdmitted();
        admittedPerception.set(`${sessionID}:${callID}`, { tool, args: structuredClone(args), at: Date.now() });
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
      const entry = { controller, hostSignal: Boolean(request.signal), background: request.background === true };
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

      if (sessionID && callID) admittedPerception.delete(`${sessionID}:${callID}`);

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

      // A reviewer's tool result enters its context: the round's evidence budget is charged for it.
      const held = isPlainObject(b.result?.metadata) && b.result.metadata.review_notice;
      if (sessionID && activeRounds.has(sessionID) && !held) {
        try { activeRounds.get(sessionID).meter.took(b.result !== undefined ? b.result : b.output !== undefined ? { output: b.output, content: b.content } : result); } catch { /* accounting never breaks a call */ }
      }

      if (sessionID && !identity.isReviewerSession(sessionID)) freshness.delete(sessionID);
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
      const check = checkReviewerTool("shell", { command }, { policy: tools });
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
