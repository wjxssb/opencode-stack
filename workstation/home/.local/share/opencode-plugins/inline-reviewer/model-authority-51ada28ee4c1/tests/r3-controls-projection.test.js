// R3: Review Projection, Inline Reviewing Renderer & Runtime Controls tests.
//
// Covers, per LOOPRAIL_TASK.md (R3) and SPEC_AMENDMENT.md §11/§12/§13/§16/§17:
//   1. Projection unit behavior:
//      - formatDuration (ms to seconds)
//      - verdictSymbol (looks_good, changes_requested, needs_context, disabled)
//      - formatCompactHeader ("◆ Reviewing · <model> · <duration> <symbol>")
//      - formatExpandedView (in-place multi-line structure, omitting absent fields, stale warning)
//      - buildReviewProjection assembly
//   2. Runtime review controls (createReviewControls):
//      - Review ON/OFF toggle (immediate effect on next request)
//      - Reviewer model hot-switching (strict provider/model validation)
//      - Model catalog discovery from hostContext (with graceful degrade)
//   3. Gateway & production path integration:
//      - executeReview attaches projection, durationMs, and model
//      - disabled review returns disabled projection with (disabled) symbol
//   4. Review tool execution return contract:
//      - reviewTool.execute returns { title, metadata, output, ...result }
//   5. Model hot-switching during multi-round persistent session:
//      - Round 1 with Model A, Round 2 with Model B
//      - Historical rounds retain their original model (no rewriting)
//   6. In-flight review model isolation:
//      - setModel during active review does not alter the executing model
//   7. Narrow TUI patch verification:
//      - apply-tui-patch.sh and rollback-tui-patch.sh apply and revert cleanly

import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  formatDuration,
  verdictSymbol,
  formatCompactHeader,
  formatExpandedView,
  buildReviewProjection,
} from "../src/projection.js";
import { createReviewControls } from "../src/controls.js";
import { createGateway, REVIEW_TOOL_NAME } from "../src/gateway.js";
import { createReviewer } from "../src/reviewer.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createPlugin, PLUGIN_ID } from "../src/index.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

function makeFakeReviewer(options = {}) {
  const calls = [];
  let model = options.model ?? "provider-a/model-alpha";
  return {
    get model() {
      return model;
    },
    setModel(m) {
      model = m;
    },
    agent: null,
    calls,
    review: async (request = {}) => {
      calls.push({ ...request, activeModel: model });
      if (options.delayMs) {
        await new Promise((resolve) => setTimeout(resolve, options.delayMs));
      }
      return {
        verdict: options.verdict ?? "looks_good",
        reason: options.reason ?? "clean implementation",
        feedback: options.feedback ?? "keep up the good work",
        reviewID: request.reviewID,
        model,
      };
    },
  };
}

// ---------------------------------------------------------------------------
// 1. Projection unit behavior
// ---------------------------------------------------------------------------

test("projection: formatDuration formats milliseconds as short seconds string", () => {
  assert.equal(formatDuration(0), "0.0s");
  assert.equal(formatDuration(500), "0.5s");
  assert.equal(formatDuration(1234), "1.2s");
  assert.equal(formatDuration(12700), "12.7s");
  assert.equal(formatDuration(-10), "0.0s");
  assert.equal(formatDuration(NaN), "0.0s");
});

test("projection: verdictSymbol maps verdicts; mechanical states have no symbol", () => {
  assert.equal(verdictSymbol("looks_good"), "✓");
  assert.equal(verdictSymbol("changes_requested"), "✗");
  assert.equal(verdictSymbol("needs_context"), "?");
  // R5.3.1: disabled/timeout/error/cancelled render dedicated state lines,
  // never a verdict symbol masquerading as an LLM judgment.
  assert.equal(verdictSymbol("disabled"), "");
  assert.equal(verdictSymbol("unknown"), "");
  assert.equal(verdictSymbol(undefined), "");
});

test("projection: formatCompactHeader renders the required single-line header", () => {
  const headerPass = formatCompactHeader({
    model: "glm-5.3-flash",
    durationMs: 12700,
    verdict: "looks_good",
  });
  assert.equal(headerPass, "Review · 12.7s");

  const headerFail = formatCompactHeader({
    model: "glm-5.3-flash",
    durationMs: 9200,
    verdict: "changes_requested",
  });
  assert.equal(headerFail, "Review · 9.2s");

  const headerDisabled = formatCompactHeader({
    model: "glm-5.3-flash",
    durationMs: 0,
    verdict: "needs_context",
    disabled: true,
  });
  assert.equal(headerDisabled, "Review · off");

  assert.equal(
    formatCompactHeader({ model: "glm-5.3-flash", durationMs: 90000, executionState: "timeout" }),
    "Review · timeout",
  );
  assert.equal(
    formatCompactHeader({ model: "glm-5.3-flash", executionState: "error" }),
    "Review · error",
  );
  assert.equal(
    formatCompactHeader({ model: "glm-5.3-flash", executionState: "cancelled" }),
    "Review · cancelled",
  );
});

test("projection: formatExpandedView renders structured multi-line text and respects stale", () => {
  const expanded = formatExpandedView({
    model: "zai-coding-plan/glm-5.3-flash",
    durationMs: 4500,
    verdict: "changes_requested",
    reason: "Missing boundary check in parser",
    feedback: "Add a null check for boundary input",
    round: 2,
    reviewID: "rev_test_123",
    stale: true,
    focus: "check parser boundaries",
    boundary: { gitHead: "deadbeef123" },
    coverageGaps: ["non-text part in user message msg_1"],
  });

  // R5.3.1 human-first layers with forensic evidence at the bottom.
  assert.match(expanded, /Conclusion/);
  assert.match(expanded, /✗ Changes requested/);
  assert.match(expanded, /Missing boundary check in parser/);
  assert.match(expanded, /Recommended changes/);
  assert.match(expanded, /Add a null check for boundary input/);
  assert.match(expanded, /▸ Evidence \/ raw tool details/);
  assert.match(expanded, /Round 2 · reviewID: rev_test_123 · commit: deadbeef123/);
  assert.match(expanded, /workspace changed during review or freshness could not be verified \(stale checkpoint\)/);
  assert.match(expanded, /focus: check parser boundaries/);
  assert.match(expanded, /Coverage gaps:/);
  assert.match(expanded, /- non-text part in user message msg_1/);
});

test("projection: buildReviewProjection creates unified projection object", () => {
  const proj = buildReviewProjection({
    reviewID: "rev_proj_1",
    round: 1,
    model: "test/model-1",
    verdict: "looks_good",
    reason: "all tests pass",
    feedback: "looks great",
    durationMs: 1500,
  });

  assert.equal(proj.title, "Review · 1.5s");
  assert.equal(proj.symbol, "✓");
  assert.equal(proj.duration, "1.5s");
  assert.equal(proj.verdict, "looks_good");
  assert.equal(proj.executionState, "completed");
  assert.equal(typeof proj.expandedText, "string");
  assert.match(proj.expandedText, /Review · 1\.5s/);
  assert.match(proj.expandedText, /✓ Looks good/);

  const disabledProj = buildReviewProjection({
    reviewID: "rev_off_1",
    round: 0,
    model: "test/model-1",
    executionState: "disabled",
    verdict: null,
    reason: "review is disabled",
    durationMs: 0,
  });
  assert.equal(disabledProj.title, "Review · off");
  assert.equal(disabledProj.verdict, null);
  assert.equal(disabledProj.executionState, "disabled");
});

// ---------------------------------------------------------------------------
// 2. Runtime review controls (createReviewControls)
// ---------------------------------------------------------------------------

test("controls: Review ON/OFF toggle takes effect immediately", () => {
  const controls = createReviewControls({ initialEnabled: true });
  assert.equal(controls.isReviewEnabled(), true);

  controls.setReviewEnabled(false);
  assert.equal(controls.isReviewEnabled(), false);

  controls.setReviewEnabled(true);
  assert.equal(controls.isReviewEnabled(), true);
});

test("controls: Reviewer model hot-switching strictly validates format", () => {
  const controls = createReviewControls({ initialModel: "provider-a/model-alpha" });
  assert.equal(controls.getReviewerModel(), "provider-a/model-alpha");

  controls.setReviewerModel("provider-b/model-beta");
  assert.equal(controls.getReviewerModel(), "provider-b/model-beta");

  assert.throws(() => controls.setReviewerModel("invalid_model_without_slash"), TypeError);
  assert.throws(() => controls.setReviewerModel(""), TypeError);
});

test("controls: discoverAvailableModels extracts models from host context and degrades gracefully", () => {
  const hostContext = {
    models: ["prov1/model1", "prov1/model2"],
    providers: {
      prov2: {
        models: {
          m3: { id: "m3" },
        },
      },
    },
  };
  const controls = createReviewControls({
    initialModel: "prov1/model1",
    hostContext: () => hostContext,
  });

  const discovered = controls.discoverAvailableModels();
  assert.ok(discovered.includes("prov1/model1"));
  assert.ok(discovered.includes("prov1/model2"));
  assert.ok(discovered.includes("prov2/m3"));

  // Degradation when host context is null
  const emptyControls = createReviewControls({ initialModel: "fallback/default-model" });
  const fallback = emptyControls.discoverAvailableModels(null);
  assert.deepEqual(fallback, ["fallback/default-model"]);
});

// ---------------------------------------------------------------------------
// 3. Gateway & production path integration
// ---------------------------------------------------------------------------

test("gateway e2e: executeReview includes projection, durationMs, and model", async () => {
  const fakeReviewer = makeFakeReviewer();
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer: fakeReviewer,
  });

  const result = await gateway.executeReview({
    sessionID: "ses_worker_r3",
    focus: "inspect edge cases",
  });

  assert.equal(result.verdict, "looks_good");
  assert.equal(result.round, 1);
  assert.equal(typeof result.durationMs, "number");
  assert.equal(result.model, "provider-a/model-alpha");
  assert.ok(result.projection);
  assert.match(result.projection.title, /^Review · \d+\.\ds$/);
});

test("gateway e2e: disabled review produces disabled projection without calling reviewer", async () => {
  const fakeReviewer = makeFakeReviewer();
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer: fakeReviewer,
    enabled: false,
  });

  const result = await gateway.executeReview({ sessionID: "ses_worker_r3_disabled" });

  assert.equal(result.disabled, true);
  assert.equal(result.executionState, "disabled");
  assert.equal(result.verdict, null); // OFF is a mechanical state, never a verdict
  assert.equal(fakeReviewer.calls.length, 0);
  assert.ok(result.projection);
  assert.equal(result.projection.title, "Review · off");
  assert.equal(result.projection.executionState, "disabled");
});

// ---------------------------------------------------------------------------
// 4. Review tool execution return contract
// ---------------------------------------------------------------------------

test("plugin: review tool execute returns { title, metadata, content } without output property while retaining result properties", async () => {
  const fakeReviewer = makeFakeReviewer();
  const plugin = createPlugin({ reviewer: fakeReviewer });

  const executeOutput = await plugin.reviewTool.execute(
    { focus: "verify return structure" },
    { sessionID: "ses_tool_contract", callID: "call_1", messageID: "msg_1" },
  );

  // OpenCode native tool contract fields (content instead of output when output schema is undefined)
  assert.equal(typeof executeOutput.title, "string");
  assert.match(executeOutput.title, /^Review · \d+\.\ds$/);
  assert.equal(typeof executeOutput.content, "string");
  assert.match(executeOutput.content, /Looks good/);
  assert.equal(executeOutput.output, undefined);
  assert.equal(typeof executeOutput.metadata, "object");
  assert.equal(executeOutput.metadata.verdict, "looks_good");

  // Direct property access for backward compatibility and test callers
  assert.equal(executeOutput.verdict, "looks_good");
  assert.equal(executeOutput.round, 1);
  assert.equal(typeof executeOutput.reviewID, "string");
});

// ---------------------------------------------------------------------------
// 5. Model hot-switching during multi-round persistent session
// ---------------------------------------------------------------------------

test("plugin: hot-switching reviewer model changes subsequent rounds without rewriting history", async () => {
  let activeModel = "provider-1/model-initial";
  const fakeReviewer = {
    get model() {
      return activeModel;
    },
    setModel(m) {
      activeModel = m;
    },
    agent: null,
    review: async (req) => ({
      verdict: "looks_good",
      reason: `reviewed by ${activeModel}`,
      reviewID: req.reviewID,
      model: activeModel,
    }),
  };

  const plugin = createPlugin({ reviewer: fakeReviewer });
  const workerSessionID = "ses_multi_model";

  // Round 1: Model 1
  const res1 = await plugin.executeReview({ sessionID: workerSessionID });
  assert.equal(res1.round, 1);
  assert.equal(res1.model, "provider-1/model-initial");
  assert.equal(res1.reason, "reviewed by provider-1/model-initial");

  // Hot switch to Model 2
  plugin.setReviewerModel("provider-2/model-upgraded");
  assert.equal(plugin.getReviewerModel(), "provider-2/model-upgraded");

  // Round 2: Model 2
  const res2 = await plugin.executeReview({ sessionID: workerSessionID });
  assert.equal(res2.round, 2);
  assert.equal(res2.model, "provider-2/model-upgraded");
  assert.equal(res2.reason, "reviewed by provider-2/model-upgraded");

  // Verify that Round 1 history still remembers its own model
  const session = plugin.getReviewerSession(workerSessionID);
  assert.equal(session.rounds[0].model, "provider-1/model-initial");
  assert.equal(session.rounds[1].model, "provider-2/model-upgraded");
});

// ---------------------------------------------------------------------------
// 6. In-flight review model isolation
// ---------------------------------------------------------------------------

test("reviewer: setModel during in-flight review does not mutate executing model", async () => {
  let releaseReview;
  const reviewBlocked = new Promise((resolve) => {
    releaseReview = resolve;
  });

  let activeModel = "provider-orig/model-original";
  const fakeClient = {
    generate: async (req) => {
      // Hold review execution until released
      await reviewBlocked;
      return `REVIEW_VERDICT: {"verdict":"looks_good","reason":"model is ${req.model}"}`;
    },
  };

  const reviewer = createReviewer({
    model: activeModel,
    reviewerClient: fakeClient,
  });

  // Start review with original model
  const reviewPromise = reviewer.review({ reviewID: "rev_inflight" });

  // Concurrently switch the model before review finishes
  reviewer.setModel("provider-switched/model-new");
  assert.equal(reviewer.model, "provider-switched/model-new");

  // Release the in-flight review
  releaseReview();
  const decision = await reviewPromise;

  // The in-flight review must complete with its captured model
  assert.equal(decision.model, "provider-orig/model-original");
  assert.equal(decision.reason, "model is provider-orig/model-original");
});

// ---------------------------------------------------------------------------
// 7. Narrow TUI patch verification
// ---------------------------------------------------------------------------

test("patches: apply-tui-patch.sh and rollback-tui-patch.sh apply and revert cleanly", t => {
  const applyScript = path.join(REPO_ROOT, "patches", "apply-tui-patch.sh");
  const rollbackScript = path.join(REPO_ROOT, "patches", "rollback-tui-patch.sh");
  const hostDir =
    process.env.OPENCODE_HOST_DIR ||
    (fs.existsSync("/home/frank/src/opencode-restart-recovery")
      ? "/home/frank/src/opencode-restart-recovery"
      : "/tmp/opencode/oc-beta-19296");
  const pinnedCommit = "50e17b7f95a27243bafa02e88c9ea108d92b3816";

  if (!fs.existsSync(hostDir) || !fs.existsSync(applyScript) || !fs.existsSync(rollbackScript)) {
    t.skip("Historical V1 TUI patch scripts/pinned host fixture are absent from this V2 installed-plugin candidate; native V2 runtime tests cover activation instead.");
    return;
  }

  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "oc-patch-test-"));
  let worktreeCreated = false;
  try {
    execFileSync("git", ["-C", hostDir, "worktree", "add", "--detach", tempDir, pinnedCommit], { stdio: "pipe" });
    worktreeCreated = true;

    const env = { ...process.env, OPENCODE_SRC_DIR: tempDir };

    // 1. Apply patch
    const applyOut = execFileSync(applyScript, { encoding: "utf8", env });
    assert.match(applyOut, /Patch successfully applied|Patch is already applied/);

    // 2. Re-applying is idempotent
    const reapplyOut = execFileSync(applyScript, { encoding: "utf8", env });
    assert.match(reapplyOut, /Patch is already applied/);

    // 3. Rollback patch
    const rollbackOut = execFileSync(rollbackScript, { encoding: "utf8", env });
    assert.match(rollbackOut, /Patch successfully reversed/);

    // 4. Rolling back again is idempotent
    const reRollbackOut = execFileSync(rollbackScript, { encoding: "utf8", env });
    assert.match(reRollbackOut, /Patch was not applied or already reversed/);
  } finally {
    if (worktreeCreated) {
      try {
        execFileSync("git", ["-C", hostDir, "worktree", "remove", "--force", tempDir], { stdio: "pipe" });
      } catch {
        fs.rmSync(tempDir, { recursive: true, force: true });
      }
    } else {
      fs.rmSync(tempDir, { recursive: true, force: true });
    }
  }
});
