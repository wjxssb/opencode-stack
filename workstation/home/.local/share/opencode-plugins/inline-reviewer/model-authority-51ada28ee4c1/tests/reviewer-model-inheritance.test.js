import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createPlugin } from "../src/index.js";
import { createReviewControls } from "../src/controls.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { DEFAULT_REVIEWER_MODEL } from "../src/reviewer.js";

function setupWorkspace(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "reviewer-inheritance-"));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const controlsPath = path.join(directory, ".opencode", "inline-reviewer", "controls.json");
  fs.mkdirSync(path.dirname(controlsPath), { recursive: true });
  return { directory, controlsPath };
}

test("1. build 选模型 A#high -> review 未显式选模型 -> reviewer 实际使用 A#high (inherited-parent)", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  // Controls file has only enabled: true, NO explicit model
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true }));

  const parentModel = { providerID: "provider-a", id: "model-a", variant: "high" };
  const parentModelLoader = async (sessionID) => {
    assert.equal(sessionID, "ses_worker_build_1");
    return parentModel;
  };

  let capturedRequest = null;
  const mockReviewer = {
    model: "fallback/default-model",
    calls: [],
    async review(req) {
      capturedRequest = req;
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: "verified cleanly",
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  const result = await plugin.executeReview({
    sessionID: "ses_worker_build_1",
    workspaceDir: directory,
  });

  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.model, "provider-a/model-a#high");
  assert.equal(result.modelSource, "inherited-parent");
  assert.equal(result.provider, "provider-a");
  assert.equal(result.modelID, "model-a");
  assert.equal(result.variant, "high");

  assert.equal(capturedRequest.requestedModel, "provider-a/model-a#high");
  assert.equal(capturedRequest.modelSource, "inherited-parent");
});

test("2. plan 选模型 B#xhigh -> reviewer 继承 B#xhigh (inherited-parent)", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true }));

  const parentModel = { providerID: "provider-b", id: "model-b", variant: "xhigh" };
  const parentModelLoader = async (sessionID) => {
    assert.equal(sessionID, "ses_worker_plan_1");
    return parentModel;
  };

  let capturedRequest = null;
  const mockReviewer = {
    model: "fallback/default-model",
    calls: [],
    async review(req) {
      capturedRequest = req;
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: "plan verification passed",
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  const result = await plugin.executeReview({
    sessionID: "ses_worker_plan_1",
    workspaceDir: directory,
  });

  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.model, "provider-b/model-b#xhigh");
  assert.equal(result.modelSource, "inherited-parent");
  assert.equal(result.provider, "provider-b");
  assert.equal(result.modelID, "model-b");
  assert.equal(result.variant, "xhigh");
});

test("3. /review 显式选择 C -> reviewer 用 C，不被 parent A 覆盖 (explicit-review-selection)", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  // User explicitly selected model C via /review picker
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true, model: "provider-c/model-c" }));

  // Parent session has model A#high
  const parentModel = { providerID: "provider-a", id: "model-a", variant: "high" };
  const parentModelLoader = async () => parentModel;

  let capturedRequest = null;
  const mockReviewer = {
    model: "fallback/default-model",
    calls: [],
    async review(req) {
      capturedRequest = req;
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: "verified with explicitly chosen model",
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  const result = await plugin.executeReview({
    sessionID: "ses_worker_a_explicit",
    workspaceDir: directory,
  });

  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.model, "provider-c/model-c");
  assert.equal(result.modelSource, "explicit-review-selection");
  assert.equal(result.provider, "provider-c");
  assert.equal(result.modelID, "model-c");
  assert.equal(result.variant, undefined);

  assert.equal(capturedRequest.requestedModel, "provider-c/model-c");
  assert.equal(capturedRequest.modelSource, "explicit-review-selection");
});

test("4. 当前 review 已经在 A 上运行时，主会话切 B -> 在途 review 仍由 A 完成；B 只影响以后新请求", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true }));

  let currentParentModel = { providerID: "provider-a", id: "model-a", variant: "high" };
  const parentModelLoader = async () => currentParentModel;

  let resolveFirstReview;
  const firstReviewStarted = new Promise((resolve) => { resolveFirstReview = resolve; });
  let finishFirstReview;
  const firstReviewWait = new Promise((resolve) => { finishFirstReview = resolve; });

  let callCount = 0;
  const mockReviewer = {
    model: "fallback/default-model",
    calls: [],
    async review(req) {
      callCount++;
      if (callCount === 1) {
        resolveFirstReview();
        await firstReviewWait;
      }
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: `review executed on ${req.requestedModel}`,
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  // Launch review 1 on model A (in-flight)
  const review1Promise = plugin.executeReview({
    sessionID: "ses_inflight_worker",
    workspaceDir: directory,
  });

  // Wait until review 1 is in-flight
  await firstReviewStarted;

  // Main session switches model to B#max while review 1 is still in flight!
  currentParentModel = { providerID: "provider-b", id: "model-b", variant: "max" };

  // Allow review 1 to complete
  finishFirstReview();
  const result1 = await review1Promise;

  // Review 1 completed using model A#high despite the mid-flight parent switch!
  assert.equal(result1.model, "provider-a/model-a#high");
  assert.equal(result1.modelSource, "inherited-parent");
  assert.equal(result1.variant, "high");

  // Now a subsequent review request is initiated: it must use model B#max!
  const result2 = await plugin.executeReview({
    sessionID: "ses_inflight_worker",
    workspaceDir: directory,
  });

  assert.equal(result2.model, "provider-b/model-b#max");
  assert.equal(result2.modelSource, "inherited-parent");
  assert.equal(result2.variant, "max");
});

test("5. OpenCode service restart 后，build/plan 的 last-model 恢复，然后新 review 继续继承恢复后的模型", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true }));

  // Simulate restored last-model state from disk after service restart
  const restoredAgentModels = {
    build: { providerID: "opencode-go", id: "glm-5.3-flash", variant: "high" },
    plan: { providerID: "zai-coding-plan", id: "glm-5.3-flash", variant: "max" },
  };

  // The session loader mimics host behavior after restart:
  // session inherits the restored agent model if not explicitly set on session
  const parentModelLoader = async (sessionID) => {
    const agent = sessionID.includes("plan") ? "plan" : "build";
    return restoredAgentModels[agent];
  };

  const mockReviewer = {
    model: "fallback/default-model",
    calls: [],
    async review(req) {
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: `restored model review: ${req.requestedModel}`,
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  // Post-restart build session review
  const buildResult = await plugin.executeReview({
    sessionID: "ses_post_restart_build",
    workspaceDir: directory,
  });
  assert.equal(buildResult.model, "opencode-go/glm-5.3-flash#high");
  assert.equal(buildResult.modelSource, "inherited-parent");
  assert.equal(buildResult.variant, "high");

  // Post-restart plan session review
  const planResult = await plugin.executeReview({
    sessionID: "ses_post_restart_plan",
    workspaceDir: directory,
  });
  assert.equal(planResult.model, "zai-coding-plan/glm-5.3-flash#max");
  assert.equal(planResult.modelSource, "inherited-parent");
  assert.equal(planResult.variant, "max");
});

test("6. inherited model/provider 不可用时，走现有安全 fallback，不得卡死", async (t) => {
  const { directory, controlsPath } = setupWorkspace(t);
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true }));

  // Parent session specifies an unavailable provider/model or unsupported variant
  const parentModelLoader = async () => {
    // Model catalog check marks it unavailable, returning null
    return null;
  };

  let capturedRequest = null;
  const mockReviewer = {
    model: "fallback-provider/fallback-model",
    calls: [],
    async review(req) {
      capturedRequest = req;
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: "fallback model completed safely",
        cause: "reviewer",
        model: req.requestedModel,
        modelSource: req.modelSource,
      };
    },
  };

  const plugin = createPlugin({
    reviewer: mockReviewer,
    controlsPath,
    persistControls: true,
    parentModelLoader,
  });

  const result = await plugin.executeReview({
    sessionID: "ses_worker_unavailable_parent",
    workspaceDir: directory,
  });

  // Must safely complete without hanging or crashing
  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.model, "fallback-provider/fallback-model");
  assert.equal(result.modelSource, "fallback");
  assert.equal(result.provider, "fallback-provider");
  assert.equal(result.modelID, "fallback-model");

  assert.equal(capturedRequest.requestedModel, "fallback-provider/fallback-model");
  assert.equal(capturedRequest.modelSource, "fallback");
});
