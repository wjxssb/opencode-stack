import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { createHostV2Plugin } from "../activation.js";
// The trace plugin resolves from the installed runtime, the same way the safety guard does, so this
// matrix exercises the code the host actually loads. Override with REVIEW_TEST_TRACE_PLUGIN.
// (Before 2026-10-02 this pointed at ../../producer-trace, a worktree checkout that no longer exists.)
const { default: tracePlugin } = await import(process.env.REVIEW_TEST_TRACE_PLUGIN
  ?? "/home/frank/.local/share/opencode-runtime/current/plugins/trace/src/index.js");
const { default: safetyGuardPlugin } = await import(process.env.REVIEW_TEST_SAFETY_GUARD ?? "/home/frank/.local/share/opencode-runtime/current/plugins/safety-guard/server.js");

// Shell output schema validator (Effect Schema.Struct representation)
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

// Create a simulated Core host environment supporting multiple plugins
async function createHostEnvironment(configName, {
  loadReviewer = false,
  loadTrace = false,
  loadSupervisor = false,
  loadSafetyGuard = false,
  mockVerdict = null,
} = {}) {
  const tmpBase = await fs.mkdtemp(path.join(os.tmpdir(), `matrix-${configName}-`));
  const controlsPath = path.join(tmpBase, ".opencode", "inline-reviewer", "controls.json");
  await fs.mkdir(path.dirname(controlsPath), { recursive: true });
  await fs.writeFile(controlsPath, JSON.stringify({ enabled: true, model: "zai-coding-plan/glm-5.3-flash" }));

  const tools = new Map();
  const hooks = new Map();
  const eventSubscribers = [];

  // Core native shell implementation
  const coreShell = {
    name: "shell",
    description: "Run shell command",
    async execute(input, context) {
      const cmd = input?.command || "";
      if (cmd.includes("exit 7")) {
        return {
          title: `$ ${cmd}`,
          output: {
            output: "command failed",
            exit: 7,
            truncated: false,
            status: "failed",
          },
          content: "command failed",
          metadata: { exitCode: 7 },
        };
      }
      if (cmd.includes("pwd")) {
        return {
          title: `$ ${cmd}`,
          output: {
            output: tmpBase + "\n",
            exit: 0,
            truncated: false,
            status: "completed",
          },
          content: tmpBase + "\n",
          metadata: { exitCode: 0 },
        };
      }
      // default echo hello
      return {
        title: `$ ${cmd}`,
        output: {
          output: "hello\n",
          exit: 0,
          truncated: false,
          status: "completed",
        },
        content: "hello\n",
        metadata: { exitCode: 0 },
      };
    },
  };
  tools.set("shell", coreShell);

  const eventCtx = {
    subscribe: () => {
      let push = null;
      const queue = [];
      const iter = {
        [Symbol.asyncIterator]() {
          return {
            async next() {
              if (queue.length > 0) return { value: queue.shift(), done: false };
              return new Promise((resolve) => { push = (val) => resolve({ value: val, done: false }); });
            },
          };
        },
      };
      eventSubscribers.push((evt) => {
        if (push) { const fn = push; push = null; fn(evt); }
        else queue.push(evt);
      });
      return iter;
    },
  };

  const editor = {
    get: (name) => tools.get(name),
    has: (name) => tools.has(name),
    add: (tool) => tools.set(tool.name, tool),
    update: (name, updater) => {
      const existing = tools.get(name);
      if (existing) updater(existing);
    },
  };

  const hookRegistrations = {
    async hook(name, callback) {
      if (!hooks.has(name)) hooks.set(name, []);
      hooks.get(name).push(callback);
      return { dispose: async () => {} };
    },
  };

  const sessionHookRegistrations = {
    async hook(name, callback) {
      if (!hooks.has(`session.${name}`)) hooks.set(`session.${name}`, []);
      hooks.get(`session.${name}`).push(callback);
      return { dispose: async () => {} };
    },
  };

  const hostCtx = {
    location: { directory: tmpBase },
    session: sessionHookRegistrations,
    tool: {
      transform: async (fn) => {
        await fn(editor);
        return { dispose: async () => {} };
      },
      hook: hookRegistrations.hook,
    },
    event: eventCtx,
    agent: {
      transform: async () => ({ dispose: async () => {} }),
      get: async () => ({ id: "reviewer", model: { providerID: "zai-coding-plan", id: "glm-5.3-flash" } }),
    },
  };

  let reviewerPlugin = null;
  let clientMock = null;
  let retryCount = 0;
  let pluginCleanup = null;

  if (loadReviewer) {
    clientMock = {
      generate: async (opts) => {
        if (mockVerdict === "malformed-first-then-retry") {
          retryCount++;
          if (retryCount === 1) {
            return "<thought>let me think</thought>\nREVIEW_VERDICT: {malformed JSON}\nSome prose";
          }
          return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Retry verification passed","feedback":"All clean"}';
        }
        if (mockVerdict) return mockVerdict;
        return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Verification passed","feedback":"All clean"}';
      },
    };

    reviewerPlugin = createHostV2Plugin({
      reviewerAgent: "reviewer",
      client: clientMock,
      reviewerClient: clientMock,
      controlsPath,
      persistControls: false,
    });
    pluginCleanup = await reviewerPlugin.setup(hostCtx);
  }

  let traceCleanup;
  if (loadTrace) {
    traceCleanup = await tracePlugin.setup({
      ...hostCtx,
      options: { storeRoot: path.join(tmpBase, "trace-store") },
    });
  }

  if (loadSafetyGuard) {
    if (typeof safetyGuardPlugin.setup === "function") {
      await safetyGuardPlugin.setup(hostCtx);
    }
  }

  if (loadSupervisor) {
    await hookRegistrations.hook("execute.before", async () => {});
  }

  const markReviewer = async (sessionID) => {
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
    await new Promise((r) => setTimeout(r, 25));
  };

  return {
    tmpBase,
    tools,
    hooks,
    markReviewer,
    getRetryCount: () => retryCount,
    cleanup: async () => {
      await pluginCleanup?.();
      await traceCleanup?.();
      await fs.rm(tmpBase, { recursive: true, force: true });
    },
  };
}

// -----------------------------------------------------------------------------
// SECTION 11: PLUGIN MATRIX TESTS
// -----------------------------------------------------------------------------

test("Matrix Config A: Core only", async (t) => {
  const env = await createHostEnvironment("Config-A", {
    loadReviewer: false,
    loadTrace: false,
    loadSupervisor: false,
    loadSafetyGuard: false,
  });
  t.after(async () => await env.cleanup());

  const shellTool = env.tools.get("shell");
  assert.ok(shellTool, "Core shell tool must exist");

  // Op 1: echo hello
  const res1 = await shellTool.execute({ command: "echo hello" }, { sessionID: "ses_worker" });
  assert.ok(validateShellOutputSchema(res1.output), "Op1: echo hello schema valid");
  assert.equal(res1.output.output, "hello\n");
  assert.equal(res1.output.exit, 0);
  assert.equal(res1.output.status, "completed");

  // Op 2: pwd
  const res2 = await shellTool.execute({ command: "pwd" }, { sessionID: "ses_worker" });
  assert.ok(validateShellOutputSchema(res2.output), "Op2: pwd schema valid");
  assert.equal(res2.output.exit, 0);
  assert.equal(res2.output.status, "completed");

  // Op 3: failing shell
  const res3 = await shellTool.execute({ command: "sh -c 'exit 7'" }, { sessionID: "ses_worker" });
  assert.ok(validateShellOutputSchema(res3.output), "Op3: failing shell schema valid");
  assert.equal(res3.output.exit, 7);
  assert.equal(res3.output.status, "failed");

  // Op 4..7: review tool is not present in Core only
  assert.equal(env.tools.has("review"), false, "Review tool not registered in Core-only config");
});

test("Matrix Config B: Core + fixed reviewer", async (t) => {
  const env = await createHostEnvironment("Config-B", {
    loadReviewer: true,
    loadTrace: false,
    loadSupervisor: false,
    loadSafetyGuard: false,
    mockVerdict: 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"All assertions pass"}',
  });
  t.after(async () => await env.cleanup());

  const shellTool = env.tools.get("shell");
  const reviewTool = env.tools.get("review");
  assert.ok(shellTool, "shell tool must exist");
  assert.ok(reviewTool, "review tool must exist");

  await env.markReviewer("ses_reviewer_b");

  // Op 1: echo hello (in Reviewer session: tests Fix C wrapper)
  const res1 = await shellTool.execute({ command: "echo hello" }, { sessionID: "ses_reviewer_b" });
  assert.ok(validateShellOutputSchema(res1.output), "Op1: reviewer echo hello schema valid Struct");
  assert.equal(typeof res1.output, "object");
  assert.equal(res1.output.output, "hello");
  assert.equal(res1.output.exit, 0);
  assert.equal(res1.output.status, "completed");

  // Op 2: pwd
  const res2 = await shellTool.execute({ command: "pwd" }, { sessionID: "ses_reviewer_b" });
  assert.ok(validateShellOutputSchema(res2.output), "Op2: reviewer pwd schema valid");
  assert.equal(res2.output.exit, 0);
  assert.equal(res2.output.status, "completed");

  // Op 3: failing shell
  const res3 = await shellTool.execute({ command: "sh -c 'exit 7'" }, { sessionID: "ses_reviewer_b" });
  assert.ok(validateShellOutputSchema(res3.output), "Op3: reviewer failing shell schema valid");
  assert.equal(res3.output.exit, 7);
  assert.equal(res3.output.status, "failed");

  // Op 4: review PASS
  const res4 = await reviewTool.execute({
    focus: "Code reliability fix",
    handoff: "Objective: Fix contract bugs\nVerification: node --test passed",
    why: "Ensures production stability",
  }, { sessionID: "ses_worker" });
  assert.equal(res4.metadata?.executionState, "completed");
  assert.equal(res4.metadata?.verdict, "looks_good");

  // Op 5: review malformed-first-then-retry
  const envRetry = await createHostEnvironment("Config-B-Retry", {
    loadReviewer: true,
    mockVerdict: "malformed-first-then-retry",
  });
  t.after(async () => await envRetry.cleanup());
  const reviewToolRetry = envRetry.tools.get("review");
  // Attempt 1: malformed
  const res5a = await reviewToolRetry.execute({
    focus: "Retry verification",
    handoff: "Objective: Verify retry mechanism\nVerification: Tests pass",
  }, { sessionID: "ses_worker" });
  assert.equal(res5a.metadata?.executionState, "error");
  assert.ok(res5a.metadata?.reason?.includes("no valid verdict JSON") || res5a.metadata?.reason?.includes("malformed"));
  
  // Attempt 2: retry succeeds
  const res5b = await reviewToolRetry.execute({
    focus: "Retry verification",
    handoff: "Objective: Verify retry mechanism\nVerification: Tests pass",
  }, { sessionID: "ses_worker" });
  assert.equal(res5b.metadata?.executionState, "completed");
  assert.equal(res5b.metadata?.verdict, "looks_good");
  assert.equal(envRetry.getRetryCount(), 2);

  // Op 6: handoff Chinese
  const res6 = await reviewTool.execute({
    focus: "修复 reviewer 契约",
    handoff: "任务: 修复 reviewer schema 契约\n验证: 运行 npm test 全部通过",
    why: "中文工作流支持",
  }, { sessionID: "ses_worker" });
  assert.equal(res6.metadata?.executionState, "completed");
  assert.equal(res6.metadata?.verdict, "looks_good");

  // Op 7: handoff structured claims
  const res7 = await reviewTool.execute({
    focus: "Claims prioritized",
    handoff: "Updated code",
    claims: [{ claim: "Objective: Verify structured claims in review handoff. Verification: All test suites passed with exit 0" }],
  }, { sessionID: "ses_worker" });
  assert.equal(res7.metadata?.executionState, "completed");
  assert.equal(res7.metadata?.verdict, "looks_good");
});

test("Matrix Config C: Core + fixed reviewer + trace", async (t) => {
  const env = await createHostEnvironment("Config-C", {
    loadReviewer: true,
    loadTrace: true,
    loadSupervisor: false,
    loadSafetyGuard: false,
    mockVerdict: 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Trace-enabled review passed"}',
  });
  t.after(async () => await env.cleanup());

  const shellTool = env.tools.get("shell");
  const reviewTool = env.tools.get("review");
  assert.ok(shellTool, "shell tool must exist");
  assert.ok(reviewTool, "review tool must exist");

  await env.markReviewer("ses_reviewer_c");

  // Op 1: echo hello
  const res1 = await shellTool.execute({ command: "echo hello" }, { sessionID: "ses_reviewer_c" });
  assert.ok(validateShellOutputSchema(res1.output), "Op1: echo hello schema valid with Trace");
  assert.equal(res1.output.output, "hello");
  assert.equal(res1.output.exit, 0);

  // Op 2: pwd
  const res2 = await shellTool.execute({ command: "pwd" }, { sessionID: "ses_reviewer_c" });
  assert.ok(validateShellOutputSchema(res2.output), "Op2: pwd schema valid with Trace");
  assert.equal(res2.output.exit, 0);

  // Op 3: failing shell
  const res3 = await shellTool.execute({ command: "sh -c 'exit 7'" }, { sessionID: "ses_reviewer_c" });
  assert.ok(validateShellOutputSchema(res3.output), "Op3: failing shell schema valid with Trace");
  assert.equal(res3.output.exit, 7);
  assert.equal(res3.output.status, "failed");

  // Op 4: review PASS
  const res4 = await reviewTool.execute({
    focus: "Trace integration",
    handoff: "Objective: Verify trace co-existence\nVerification: npm test passes",
  }, { sessionID: "ses_worker" });
  assert.equal(res4.metadata?.executionState, "completed");
  assert.equal(res4.metadata?.verdict, "looks_good");

  // Op 5: review malformed-first-then-retry
  const envRetry = await createHostEnvironment("Config-C-Retry", {
    loadReviewer: true,
    loadTrace: true,
    mockVerdict: "malformed-first-then-retry",
  });
  t.after(async () => await envRetry.cleanup());
  const reviewToolRetry = envRetry.tools.get("review");
  // Attempt 1: malformed
  const res5a = await reviewToolRetry.execute({
    focus: "Retry with trace",
    handoff: "Objective: Trace + retry\nVerification: PASS",
  }, { sessionID: "ses_worker" });
  assert.equal(res5a.metadata?.executionState, "error");
  assert.ok(res5a.metadata?.reason?.includes("no valid verdict JSON") || res5a.metadata?.reason?.includes("malformed"));
  
  // Attempt 2: retry succeeds
  const res5b = await reviewToolRetry.execute({
    focus: "Retry with trace",
    handoff: "Objective: Trace + retry\nVerification: PASS",
  }, { sessionID: "ses_worker" });
  assert.equal(res5b.metadata?.executionState, "completed");
  assert.equal(res5b.metadata?.verdict, "looks_good");
  assert.equal(envRetry.getRetryCount(), 2);

  // Op 6: handoff Chinese
  const res6 = await reviewTool.execute({
    focus: "中文 handoff with trace",
    handoff: "任务：验证 trace 与 reviewer\n验证：全部通过",
  }, { sessionID: "ses_worker" });
  assert.equal(res6.metadata?.executionState, "completed");
  assert.equal(res6.metadata?.verdict, "looks_good");

  // Op 7: handoff structured claims
  const res7 = await reviewTool.execute({
    focus: "Structured claims with trace",
    handoff: "Fix trace co-existence",
    claims: [{ claim: "Objective: Verify structured claims in review handoff. Verification: All test suites passed with exit 0" }],
  }, { sessionID: "ses_worker" });
  assert.equal(res7.metadata?.executionState, "completed");
  assert.equal(res7.metadata?.verdict, "looks_good");
});

test("Matrix Config D: Full production plugin set (Reviewer + Trace + Supervisor + SafetyGuard)", async (t) => {
  const env = await createHostEnvironment("Config-D", {
    loadReviewer: true,
    loadTrace: true,
    loadSupervisor: true,
    loadSafetyGuard: true,
    mockVerdict: 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Full production stack passed"}',
  });
  t.after(async () => await env.cleanup());

  const shellTool = env.tools.get("shell");
  const reviewTool = env.tools.get("review");
  assert.ok(shellTool, "shell tool must exist");
  assert.ok(reviewTool, "review tool must exist");

  await env.markReviewer("ses_reviewer_d");

  // Op 1: echo hello
  const res1 = await shellTool.execute({ command: "echo hello" }, { sessionID: "ses_reviewer_d" });
  assert.ok(validateShellOutputSchema(res1.output), "Op1: echo hello schema valid in full stack");
  assert.equal(res1.output.output, "hello");
  assert.equal(res1.output.exit, 0);

  // Op 2: pwd
  const res2 = await shellTool.execute({ command: "pwd" }, { sessionID: "ses_reviewer_d" });
  assert.ok(validateShellOutputSchema(res2.output), "Op2: pwd schema valid in full stack");
  assert.equal(res2.output.exit, 0);

  // Op 3: failing shell
  const res3 = await shellTool.execute({ command: "sh -c 'exit 7'" }, { sessionID: "ses_reviewer_d" });
  assert.ok(validateShellOutputSchema(res3.output), "Op3: failing shell schema valid in full stack");
  assert.equal(res3.output.exit, 7);
  assert.equal(res3.output.status, "failed");

  // Op 4: review PASS
  const res4 = await reviewTool.execute({
    focus: "Full stack review",
    handoff: "Objective: Full production stack test\nVerification: All 4 plugins active and verified",
  }, { sessionID: "ses_worker" });
  assert.equal(res4.metadata?.executionState, "completed");
  assert.equal(res4.metadata?.verdict, "looks_good");

  // Op 5: review malformed-first-then-retry
  const envRetry = await createHostEnvironment("Config-D-Retry", {
    loadReviewer: true,
    loadTrace: true,
    loadSupervisor: true,
    loadSafetyGuard: true,
    mockVerdict: "malformed-first-then-retry",
  });
  t.after(async () => await envRetry.cleanup());
  const reviewToolRetry = envRetry.tools.get("review");
  // Attempt 1: malformed
  const res5a = await reviewToolRetry.execute({
    focus: "Full stack retry",
    handoff: "Objective: Verify full stack retry resilience\nVerification: PASS",
  }, { sessionID: "ses_worker" });
  assert.equal(res5a.metadata?.executionState, "error");
  assert.ok(res5a.metadata?.reason?.includes("no valid verdict JSON") || res5a.metadata?.reason?.includes("malformed"));
  
  // Attempt 2: retry succeeds
  const res5b = await reviewToolRetry.execute({
    focus: "Full stack retry",
    handoff: "Objective: Verify full stack retry resilience\nVerification: PASS",
  }, { sessionID: "ses_worker" });
  assert.equal(res5b.metadata?.executionState, "completed");
  assert.equal(res5b.metadata?.verdict, "looks_good");
  assert.equal(envRetry.getRetryCount(), 2);

  // Op 6: handoff Chinese
  const res6 = await reviewTool.execute({
    focus: "生产全插件栈中文移交",
    handoff: "目标：全面验证生产插件互操作性\n验证证据：全量回归套件全部通过",
  }, { sessionID: "ses_worker" });
  assert.equal(res6.metadata?.executionState, "completed");
  assert.equal(res6.metadata?.verdict, "looks_good");

  // Op 7: handoff structured claims
  const res7 = await reviewTool.execute({
    focus: "Full stack structured claims",
    handoff: "Complete claims verification",
    claims: [{ claim: "Objective: Verify structured claims in review handoff. Verification: All test suites passed with exit 0" }],
  }, { sessionID: "ses_worker" });
  assert.equal(res7.metadata?.executionState, "completed");
  assert.equal(res7.metadata?.verdict, "looks_good");
});
