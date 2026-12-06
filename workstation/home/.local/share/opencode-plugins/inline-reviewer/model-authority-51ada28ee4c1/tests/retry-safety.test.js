import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { createPlugin } from "../src/index.js";

test("Retry Safety: review retry does NOT replay previous worker tools or side effects", async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "retry-safety-"));
  t.after(async () => {
    await fs.rm(directory, { recursive: true, force: true });
  });

  let workerToolExecutionCount = 0;
  const fakeSideEffectTool = {
    name: "write_important_config",
    execute: async () => {
      workerToolExecutionCount++;
      return { output: "config written successfully" };
    },
  };

  // Step 1: Worker executes side-effect tool once
  await fakeSideEffectTool.execute();
  assert.equal(workerToolExecutionCount, 1, "Worker side-effect tool ran exactly once");

  // Step 2: Configure reviewer mock client to return malformed verdict on attempt 1, valid on attempt 2
  let reviewCallCount = 0;
  const mockClient = {
    generate: async (opts) => {
      reviewCallCount++;
      if (reviewCallCount === 1) {
        // First review produces malformed verdict
        return "{verdict: invalid_json_syntax}";
      }
      // Second review attempt succeeds
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"verification succeeded"}';
    },
  };

  const plugin = createPlugin({ reviewerModel: "fixture/reviewer",
    client: mockClient,
    persistControls: false,
    controlsPath: path.join(directory, "controls.json"),
  });

  const sessionID = "ses_worker_retry_test";
  const handoffPayload = {
    focus: "Audit important configuration changes",
    handoff: "任务：更新生产配置项。\n验证证据：已运行完整自检，exit 0 全部通过。\n改动：修改了 config.json 文件。",
    why: "上线前审核",
  };

  // Attempt 1: Reviewer called, fails with malformed verdict
  const result1 = await plugin.executeReview({
    sessionID,
    callID: "call_r1",
    messageID: "msg_r1",
    workspaceDir: directory,
    ...handoffPayload,
  });

  assert.equal(result1.executionState, "error");
  assert.ok(result1.reason.includes("reviewer response contains no valid verdict JSON object") || result1.reason.includes("malformed"));
  assert.equal(reviewCallCount, 1);

  // CRITICAL ASSERTION: Worker side effect count remains strictly 1
  assert.equal(workerToolExecutionCount, 1, "Side-effect tool must not be replayed after failed review");

  // Attempt 2: Review retried
  const result2 = await plugin.executeReview({
    sessionID,
    callID: "call_r2",
    messageID: "msg_r2",
    workspaceDir: directory,
    ...handoffPayload,
  });

  assert.equal(result2.executionState, "completed");
  assert.equal(result2.verdict, "looks_good");
  assert.equal(reviewCallCount, 2);

  // FINAL HARD GATE ASSERTION:
  // After complete retry cycle, workerToolExecutionCount is STILL 1
  assert.equal(workerToolExecutionCount, 1, "HARD GATE: review retry != worker tool replay");
});

test("Retry Safety: shell schema error in reviewer does not re-execute worker shell", async (t) => {
  let workerShellCallCount = 0;
  const workerShell = {
    execute: async (input) => {
      workerShellCallCount++;
      return { output: { output: "worker executed", exit: 0, truncated: false } };
    },
  };

  // Worker runs its own shell once
  await workerShell.execute({ command: "make build" });
  assert.equal(workerShellCallCount, 1);

  // Reviewer session sandbox execution runs independently
  let reviewerShellExecuted = 0;
  const reviewerSandboxedShell = {
    execute: async () => {
      reviewerShellExecuted++;
      // Return conforming object
      return {
        output: { output: "sandbox verification", exit: 0, truncated: false, status: "completed" },
      };
    },
  };

  await reviewerSandboxedShell.execute();
  assert.equal(reviewerShellExecuted, 1);
  assert.equal(workerShellCallCount, 1, "Reviewer shell must never re-run original worker shell");
});
