import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { createHostV2Plugin } from "../activation.js";

function validateShellOutputSchema(output) {
  assert.equal(typeof output, "object", "Shell tool output must be an object (Struct), not primitive string");
  assert.notEqual(output, null, "Shell tool output must not be null");
  assert.equal(typeof output.output, "string", "output.output must be string");
  assert.equal(typeof output.truncated, "boolean", "output.truncated must be boolean");
  if (output.exit !== undefined) {
    assert.equal(typeof output.exit, "number", "output.exit must be number");
  }
  if (output.status !== undefined) {
    assert.ok(["completed", "failed", "timeout", "killed"].includes(output.status), `invalid status: ${output.status}`);
  }
  if (output.timeout !== undefined) {
    assert.equal(typeof output.timeout, "boolean", "output.timeout must be boolean");
  }
  return true;
}

async function setupTestEnvironment(t) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "shell-contract-"));
  t.after(async () => {
    await fs.rm(directory, { recursive: true, force: true });
  });

  const tools = new Map();
  const eventSubscribers = [];

  const eventCtx = {
    subscribe: () => {
      let push = null;
      const queue = [];
      const iter = {
        [Symbol.asyncIterator]() {
          return {
            async next() {
              if (queue.length > 0) {
                return { value: queue.shift(), done: false };
              }
              return new Promise((resolve) => {
                push = (val) => resolve({ value: val, done: false });
              });
            },
          };
        },
      };
      eventSubscribers.push((evt) => {
        if (push) {
          const fn = push;
          push = null;
          fn(evt);
        } else {
          queue.push(evt);
        }
      });
      return iter;
    },
  };

  // Register standard shell tool that original worker would have
  const originalWorkerOutput = {
    output: "worker-original-output",
    exit: 0,
    truncated: false,
    status: "completed",
  };
  let originalWorkerCallCount = 0;

  tools.set("shell", {
    name: "shell",
    description: "Run a shell command",
    execute: async (input, context) => {
      originalWorkerCallCount++;
      return {
        title: `$ ${input?.command}`,
        output: originalWorkerOutput,
        content: originalWorkerOutput.output,
        metadata: { worker: true },
      };
    },
  });

  const plugin = createHostV2Plugin({ enabled: true, persistControls: false });
  const cleanup = await plugin.setup({
    location: { directory },
    event: eventCtx,
    tool: {
      transform: async (callback) => {
        const editor = {
          get: (name) => tools.get(name),
          has: (name) => tools.has(name),
          update: (name, updater) => {
            const tool = tools.get(name);
            if (tool) updater(tool);
          },
          add: (tool) => { tools.set(tool.name, tool); },
        };
        callback(editor);
        return { dispose: async () => {} };
      },
      register: async () => {},
      hook: async () => ({ dispose: async () => {} }),
    },
  });

  t.after(async () => {
    await cleanup?.();
  });

  const shellTool = tools.get("shell");
  assert.ok(shellTool, "shell tool should be wrapped and present");

  return {
    directory,
    shellTool,
    originalWorkerOutput,
    getOriginalWorkerCallCount: () => originalWorkerCallCount,
    markReviewer: async (sessionID) => {
      // Deliver session.created event via event subscription stream
      for (const subscriber of eventSubscribers) {
        subscriber({
          type: "session.created",
          session: {
            id: sessionID,
            title: `Inline Reviewer [Worker ${sessionID}]`,
            agent: "reviewer",
          },
        });
      }
      await new Promise((r) => setTimeout(r, 20));
    },
  };
}

test("C1: echo hello in reviewer session produces valid output object with exit 0 and status completed", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c1";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "echo hello" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.output.output, "hello");
  assert.equal(res.output.exit, 0);
  assert.equal(res.output.status, "completed");
  assert.equal(res.output.truncated, false);
  assert.equal(res.content, "hello");
});

test("C2: pwd in reviewer session succeeds and returns valid conforming object", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c2";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "pwd" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.output.exit, 0);
  assert.equal(res.output.status, "completed");
  assert.ok(res.output.output.length > 0);
});

test("C3: empty stdout returns valid object with empty output string", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c3";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "true" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.output.exit, 0);
  assert.equal(res.output.output, "");
  assert.equal(res.output.status, "completed");
  assert.equal(res.output.truncated, false);
});

test("C4: shell exit 7 returns conforming output object with status failed without throwing schema error", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c4";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "bash -c 'exit 7'" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.output.exit, 7);
  assert.equal(res.output.status, "failed");
  assert.equal(res.output.truncated, false);
  assert.equal(res.metadata.exitCode, 7);
});

test("C5: stdout and stderr both present preserves structured output and displayable content", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c5";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "bash -c 'echo out-message; echo err-message >&2'" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.ok(res.output.output.includes("out-message"));
  assert.ok(res.output.output.includes("err-message"));
  assert.equal(res.content, res.output.output);
  assert.equal(res.output.status, "completed");
});

test("C6: long/truncated output correctly maps truncated boolean from receipt", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c6";
  await env.markReviewer(reviewerSessionID);

  // Generate output larger than outputTail limit (128KB default)
  const res = await env.shellTool.execute(
    { command: "python3 -c 'print(\"A\" * 200000)'" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.output.truncated, true);
  assert.equal(res.metadata.truncated, true);
  assert.equal(res.output.status, "completed");
});

test("C7: Reviewer shell Bubblewrap path sets sandbox metadata properly", async (t) => {
  const env = await setupTestEnvironment(t);
  const reviewerSessionID = "ses_reviewer_c7";
  await env.markReviewer(reviewerSessionID);

  const res = await env.shellTool.execute(
    { command: "echo sandbox-check" },
    { sessionID: reviewerSessionID, directory: env.directory }
  );

  validateShellOutputSchema(res.output);
  assert.equal(res.metadata.bwrap, true);
  assert.ok(res.metadata.sandbox);
  assert.equal(res.metadata.sandbox.runtime, "bubblewrap");
});

test("C8: Ordinary Worker session delegates to originalExecute with unmodified behavior", async (t) => {
  const env = await setupTestEnvironment(t);
  const normalWorkerSessionID = "ses_normal_worker_c8";
  // Do NOT mark as reviewer session

  const res = await env.shellTool.execute(
    { command: "echo worker-command" },
    { sessionID: normalWorkerSessionID, directory: env.directory }
  );

  assert.equal(env.getOriginalWorkerCallCount(), 1);
  assert.deepEqual(res.output, env.originalWorkerOutput);
  assert.equal(res.metadata.worker, true);
});
