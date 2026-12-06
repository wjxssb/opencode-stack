import test from "node:test";
import assert from "node:assert/strict";
import { StringDecoder } from "node:string_decoder";
import { isReadOnlyShellCommand } from "../src/permissions.js";
import { formatCompactHeader } from "../src/projection.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createReviewer } from "../src/reviewer.js";
import { ReviewCancelledError, ReviewTimeoutError } from "../src/host-session.js";

test("regression: StringDecoder reconstructs split multi-byte UTF-8 chunks without replacement characters", () => {
  const decoder = new StringDecoder("utf8");
  const fullText = "审查结果：代码质量良好 🎉 兼容性确认 ✓";
  const fullBuffer = Buffer.from(fullText, "utf8");

  // Deliberately slice at byte boundaries that split 3-byte and 4-byte UTF-8 sequences
  const chunks = [];
  let offset = 0;
  const stepSizes = [5, 7, 4, 8, 3, 10, 6];
  let stepIdx = 0;
  while (offset < fullBuffer.length) {
    const size = stepSizes[stepIdx % stepSizes.length];
    const end = Math.min(offset + size, fullBuffer.length);
    chunks.push(fullBuffer.subarray(offset, end));
    offset = end;
    stepIdx++;
  }

  let decoded = "";
  for (const chunk of chunks) {
    decoded += decoder.write(chunk);
  }
  decoded += decoder.end();

  assert.equal(decoded, fullText);
  assert.equal(decoded.includes("\ufffd"), false, "Must not contain unicode replacement character");
});

test("regression: permissions allow git with global flags like git -C <path> log", () => {
  const allowedCommands = [
    "git -C /home/frank/repo log --oneline -n 5",
    "git --no-pager log -n 10",
    "git -C /path/to/work log -p",
    "git status --short",
    "git diff HEAD~1",
    "git branch --list",
    "git show --stat HEAD",
  ];

  for (const cmd of allowedCommands) {
    const res = isReadOnlyShellCommand(cmd);
    assert.equal(res.readOnly, true, `Expected "${cmd}" to be allowed, got: ${res.reason}`);
  }

  const deniedCommands = [
    "git -C /home/frank/repo commit -m 'evil'",
    "git push origin main",
    "git reset --hard HEAD~1",
  ];

  for (const cmd of deniedCommands) {
    const res = isReadOnlyShellCommand(cmd);
    assert.equal(res.readOnly, false, `Expected "${cmd}" to be denied`);
  }
});

test("regression: permissions do not falsely reject operators inside quotes", () => {
  const safeQuotedCommands = [
    'grep "foo && bar" src/index.js',
    "grep 'foo || bar' src/index.js",
    'echo "hello; world"',
  ];

  for (const cmd of safeQuotedCommands) {
    const res = isReadOnlyShellCommand(cmd);
    assert.equal(res.readOnly, true, `Expected quoted command "${cmd}" to be safe, got: ${res.reason}`);
  }

  const unsafeCommands = [
    'echo "hello" && rm -rf /',
    "cat file.txt || rm -rf /",
    "ls; rm -rf /",
    "ls | rm file.txt",
  ];

  for (const cmd of unsafeCommands) {
    const res = isReadOnlyShellCommand(cmd);
    assert.equal(res.readOnly, false, `Expected unquoted operator command "${cmd}" to be unsafe`);
  }
});

test("regression: reviewer timeout classifies executionState as timeout with null verdict", async () => {
  const mockTimeoutClient = {
    generate: async () => {
      throw new ReviewTimeoutError("Review timeout after 50ms", 50);
    },
  };

  const reviewer = createReviewer({ model: "fixture/reviewer", client: mockTimeoutClient, timeoutMs: 50 });
  const decision = await reviewer.review({ focus: "test timeout", sessionID: "worker-timeout-test" });

  assert.equal(decision.executionState, "timeout");
  assert.equal(decision.verdict, null);
  assert.equal(decision.cause, "timeout");
  assert.match(decision.reason, /timed out/i);
});

test("regression: reviewer cancellation classifies executionState as cancelled with null verdict", async () => {
  const mockCancelledClient = {
    generate: async () => {
      throw new ReviewCancelledError("Review was cancelled");
    },
  };

  const reviewer = createReviewer({ model: "fixture/reviewer", client: mockCancelledClient });
  const decision = await reviewer.review({ focus: "test cancel", sessionID: "worker-cancel-test" });

  assert.equal(decision.executionState, "cancelled");
  assert.equal(decision.verdict, null);
  assert.equal(decision.cause, "cancelled");
  assert.match(decision.reason, /cancelled/i);
});

test("regression: gateway preserves workerSessionID boundary even on reviewer failure and tracks attempt", async () => {
  const failingReviewer = {
    model: "fixture/reviewer",
    review: async () => {
      return {
        verdict: null,
        executionState: "error",
        reason: "Simulated execution error",
        feedback: "None",
        boundary: { snapshotTime: new Date().toISOString() },
      };
    },
  };

  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer: failingReviewer,
  });

  const workerSessionID = "ses_worker_boundary_test";
  const result = await gateway.executeReview({
    sessionID: workerSessionID,
    callID: "call-1",
    messageID: "msg-1",
    handoff: "Worker handoff details",
  });

  assert.ok(result.boundary, "Boundary must exist even on error");
  assert.equal(result.boundary.workerSessionID, workerSessionID);
  assert.equal(result.verdict, null);
  assert.equal(result.executionState, "error");

  const session = gateway.getSession(workerSessionID);
  assert.equal(session.attempts.length, 1);
  assert.equal(session.attempts[0].callID, "call-1");
  assert.equal(session.attempts[0].executionState, "error");
});

test("regression: formatCompactHeader outputs concise header without icons", () => {
  assert.equal(formatCompactHeader({ executionState: "completed", durationMs: 8400 }), "Review · 8.4s");
  assert.equal(formatCompactHeader({ executionState: "disabled" }), "Review · off");
  assert.equal(formatCompactHeader({ executionState: "timeout" }), "Review · timeout");
  assert.equal(formatCompactHeader({ executionState: "cancelled" }), "Review · cancelled");
  assert.equal(formatCompactHeader({ executionState: "error" }), "Review · error");
  assert.equal(formatCompactHeader({ durationMs: 3200 }), "Review · 3.2s");
});

test("regression: tool result metadata is free of undefined properties to satisfy host Schema.Json validation", async () => {
  const { createPlugin } = await import("../src/index.js");
  const mockReviewer = {
    review: async () => ({
      verdict: "looks_good",
      executionState: "completed",
      reason: "Looks great",
      feedback: undefined,
      stale: undefined,
      tools: undefined,
      coverageGaps: undefined,
      boundary: {
        workerSessionID: "ses_test_metadata",
        reviewerSessionID: "ses_reviewer_1",
        reviewID: "rev_1",
        round: 1,
        gitHead: undefined,
      },
    }),
  };
  const plugin = createPlugin({ reviewer: mockReviewer });
  let registeredTool;
  await plugin.setup({
    tool: {
      register: async (name, def) => {
        if (name === "review") registeredTool = def;
        return { dispose: () => {} };
      },
    },
  });

  const res = await registeredTool.execute({ focus: "test" }, { sessionID: "ses_test_metadata", directory: process.cwd() });
  assert.ok(res.metadata, "Metadata must be present");

  function assertNoUndefined(obj, path = "") {
    if (obj === null || typeof obj !== "object") return;
    for (const [key, val] of Object.entries(obj)) {
      const currentPath = path ? `${path}.${key}` : key;
      assert.notEqual(val, undefined, `Property ${currentPath} must not be undefined`);
      assertNoUndefined(val, currentPath);
    }
  }
  assertNoUndefined(res.metadata);
});
