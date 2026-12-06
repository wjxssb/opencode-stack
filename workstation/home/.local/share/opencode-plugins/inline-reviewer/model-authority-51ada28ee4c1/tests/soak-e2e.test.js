import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { execSync } from "node:child_process";

import {
  createPlugin,
  REVIEW_TOOL_NAME,
  normalizeReviewInput,
  buildReviewHandoff,
} from "../src/index.js";

// Resolved from the installed runtime — same convention as plugin-matrix.test.js.
// Override with REVIEW_TEST_TRACE_NORMALIZATION. (The old ../../producer-trace checkout is gone.)
const { normalizeTraceIntentInput } = await import(process.env.REVIEW_TEST_TRACE_NORMALIZATION
  ?? "/home/frank/.local/share/opencode-runtime/current/plugins/trace/src/normalization.js");

test("SOAK_E2E: 25-round lifecycle sequence with trace_intent recovery and review handoff synthesis", async () => {
  const tmpBase = await fs.mkdtemp(path.join(os.tmpdir(), "soak-test-"));
  const initialMem = process.memoryUsage().heapUsed;
  
  // Track open file descriptors if supported on linux
  function getFdCount() {
    try {
      const fds = execSync("ls -1 /proc/self/fd 2>/dev/null", { encoding: "utf8" });
      return fds.trim().split("\n").length;
    } catch {
      return 0;
    }
  }

  const initialFds = getFdCount();

  const client = {
    calls: [],
    generate: async (opts) => {
      client.calls.push(opts);
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Soak verification passed","feedback":"All clean"}';
    }
  };

  const controlsPath = path.join(tmpBase, "controls.json");
  await fs.writeFile(controlsPath, JSON.stringify({ enabled: true, model: "zai-coding-plan/glm-5.3-flash" }));

  const plugin = createPlugin({
    reviewerClient: client,
    controlsPath,
  });
  const server = await plugin.server({}, {});
  const reviewTool = server.tool[REVIEW_TOOL_NAME];

  const states = [];

  for (let round = 1; round <= 25; round++) {
    // 1. Worker declares intent (Trace toolchain)
    // Sometimes paths is omitted (the production failure mode)
    const traceInput = round % 2 === 0
      ? { status: "done", summary: `Task round ${round} finished verified` }
      : { status: "active", summary: `Task round ${round} in progress`, paths: ["src/index.js"] };

    const normalizedTrace = normalizeTraceIntentInput(traceInput);
    assert.equal(normalizedTrace.status, traceInput.status);
    assert.ok(Array.isArray(normalizedTrace.paths));

    // State: IMPLEMENTED -> VERIFIED
    let currentState = "IMPLEMENTED";
    let verificationEvidence = `Test round ${round} executed 100/100 PASS (exit: 0)`;
    currentState = "VERIFIED";

    // 2. Review invocation with varied distortions:
    // Round 1: questions0, questions1 flattened
    // Round 2: questions as [{ question: "..." }]
    // Round 3: verification in focus, handoff omitted
    // Round 4: complete handoff
    let reviewArgs;
    if (round % 4 === 1) {
      reviewArgs = {
        focus: `Audit round ${round} changes`,
        questions0: "Is performance acceptable?",
        questions1: "Are tests passing?",
        handoff: `objective: round ${round}\nwhy_now: ready\nchanges: file.js\nverification: ${verificationEvidence}`,
      };
    } else if (round % 4 === 2) {
      reviewArgs = {
        focus: `Audit round ${round} changes`,
        questions: [{ question: "Is security intact?" }],
        handoff: `objective: round ${round}\nwhy_now: ready\nchanges: file.js\nverification: ${verificationEvidence}`,
      };
    } else if (round % 4 === 3) {
      reviewArgs = {
        focus: `Round ${round} ${verificationEvidence}, production replay PASS`,
        changes: `Updated round ${round} logic`,
      };
    } else {
      reviewArgs = {
        focus: `Audit round ${round} changes`,
        why: `Round ${round} checkpoint`,
        handoff: `objective: round ${round}\nwhy_now: ready\nchanges: file.js\nverification: ${verificationEvidence}`,
        claims: ["All tests pass 10/10"],
      };
    }

    currentState = "REVIEW_PENDING";

    const reviewRes = await reviewTool.execute(reviewArgs, {
      sessionID: `ses_soak_${round}`,
      callID: `call_soak_${round}`,
      agent: "build",
      directory: tmpBase,
    });

    assert.equal(reviewRes.verdict, "looks_good");
    assert.equal(reviewRes.completionState, "REVIEW_PASS");
    assert.equal(reviewRes.taskStatus, "COMPLETE");

    currentState = "COMPLETE";
    states.push(currentState);
  }

  assert.equal(states.length, 25);
  assert.ok(states.every(s => s === "COMPLETE"));

  // Verify memory and process health
  const finalMem = process.memoryUsage().heapUsed;
  const memDeltaMb = (finalMem - initialMem) / (1024 * 1024);
  const finalFds = getFdCount();

  // Clean up
  await fs.rm(tmpBase, { recursive: true, force: true });

  // Assertions on leakage
  assert.ok(memDeltaMb < 100, `Memory delta should be bounded, observed ${memDeltaMb.toFixed(2)} MB`);
  if (initialFds > 0) {
    const fdDelta = Math.abs(finalFds - initialFds);
    assert.ok(fdDelta <= 10, `FD count delta should be bounded, observed ${fdDelta}`);
  }
});
