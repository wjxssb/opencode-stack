import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createPlugin } from "../src/index.js";
import { createReviewer } from "../src/reviewer.js";
import { createReviewControls } from "../src/controls.js";
import { createHostReviewerSession, executeHostReviewPrompt } from "../src/host-session.js";
import { createHostV2Plugin } from "../activation.js";

const verdict = 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"fixture checked"}';

test("reviewer has no implicit model and never dispatches without authority", async () => {
  let calls = 0;
  const reviewer = createReviewer({ client: { generate() { calls++; return verdict; } } });
  const result = await reviewer.review();
  assert.equal(result.executionState, "error");
  assert.equal(result.cause, "reviewer-model-unavailable");
  assert.equal(result.verdict, null);
  assert.equal(result.model, null);
  assert.equal(calls, 0);
  const controls = createReviewControls();
  assert.equal(controls.getReviewerModel(), undefined);
  assert.deepEqual(controls.discoverAvailableModels(), []);
});

test("arbitrary per-request model and variant win over configured fallback", async () => {
  const calls = [];
  const reviewer = createReviewer({ model: "fixture-configured/secondary#low", client: {
    generate(request) { calls.push(request); return verdict; },
  } });
  const result = await reviewer.review({ requestedModel: "future-provider-42/family/new-model#deliberate" });
  assert.equal(result.executionState, "completed");
  assert.equal(calls[0].model, "future-provider-42/family/new-model#deliberate");
  const invalid = await reviewer.review({ requestedModel: "invalid" });
  assert.equal(invalid.cause, "reviewer-model-unavailable");
  assert.equal(calls.length, 1);
});

test("gateway resolves pin then parent then explicit fallback; clearing never retains an old pin", async (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "review-model-authority-"));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const controlsPath = path.join(directory, "controls.json");
  fs.writeFileSync(controlsPath, JSON.stringify({ model: "future-pin/family/model#precise" }));
  let parent = { providerID: "future-parent", id: "branch/model", variant: "balanced" };
  const calls = [];
  const plugin = createPlugin({
    reviewerModel: "future-config/default#minimal", controlsPath, persistControls: true,
    parentModelLoader: async () => parent,
    reviewerClient: { generate(request) { calls.push(request.model); return verdict; } },
  });
  const review = (sessionID) => plugin.executeReview({ sessionID, workspaceDir: directory });
  assert.equal((await review("ses_pin")).model, "future-pin/family/model#precise");
  fs.writeFileSync(controlsPath, "{}");
  assert.equal((await review("ses_parent")).model, "future-parent/branch/model#balanced");
  parent = null;
  assert.equal((await review("ses_fallback")).model, "future-config/default#minimal");
  assert.deepEqual(calls, ["future-pin/family/model#precise", "future-parent/branch/model#balanced", "future-config/default#minimal"]);
});

test("gateway without pin, parent or config returns unavailable before creating a reviewer session", async () => {
  let calls = 0;
  const plugin = createPlugin({ parentModelLoader: async () => null,
    reviewerClient: { generate() { calls++; return verdict; } },
  });
  const result = await plugin.executeReview({ sessionID: "ses_unconfigured" });
  assert.equal(result.cause, "reviewer-model-unavailable");
  assert.equal(result.completionState, "REVIEW_BLOCKED");
  assert.equal(result.reviewerSessionID, null);
  assert.equal(plugin.getReviewerSession("ses_unconfigured"), null);
  assert.equal(calls, 0);
});

test("host session creation and execution reject absent model before subprocess launch", async () => {
  await assert.rejects(createHostReviewerSession(), /Reviewer model is unavailable/);
  let called = false;
  await assert.rejects(executeHostReviewPrompt({ sessionID: "ses_test", prompt: "inspect", execute() { called = true; } }), /Reviewer model is unavailable/);
  assert.equal(called, false);
});

test("native host options pass the explicitly configured reviewer fallback without replacing it", async (t) => {
  for (const [options, expected] of [
    [{ reviewerModel: "private-host/new-reviewer#careful" }, "private-host/new-reviewer#careful"],
    [{ reviewer: { model: "another-host/family/reviewer#fast" } }, "another-host/family/reviewer#fast"],
    [{}, undefined],
  ]) {
    let captured;
    const plugin = createHostV2Plugin({}, (value) => {
      captured = value;
      return { setup: async () => {}, identity: { isReviewerSession: () => false } };
    });
    const cleanup = await plugin.setup({ location: { directory: process.cwd() }, options,
      tool: { transform: async () => ({ dispose() {} }) },
    });
    t.after(cleanup);
    assert.equal(captured.reviewerModel, expected);
  }
});

test("clearing a startup pin without parent or configured fallback never keeps the previous model", async (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "review-model-clear-"));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const controlsPath = path.join(directory, "controls.json");
  fs.writeFileSync(controlsPath, JSON.stringify({ model: "future-pin/only-choice#thorough" }));
  let calls = 0;
  const plugin = createPlugin({ controlsPath, persistControls: true, parentModelLoader: async () => null,
    reviewerClient: { generate() { calls++; return verdict; } },
  });
  assert.equal((await plugin.executeReview({ sessionID: "ses_before_clear", directory })).model, "future-pin/only-choice#thorough");
  fs.writeFileSync(controlsPath, "{}");
  const after = await plugin.executeReview({ sessionID: "ses_after_clear", directory });
  assert.equal(after.cause, "reviewer-model-unavailable");
  assert.equal(calls, 1);
});
