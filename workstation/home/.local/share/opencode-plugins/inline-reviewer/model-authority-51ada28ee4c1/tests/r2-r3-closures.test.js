import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import os from "node:os";

import {
  saveSessionMapping,
  loadSessionMapping,
  removeSessionMapping,
  getSessionStorageDir,
} from "../src/host-session.js";
import {
  ReviewerSession,
  ReviewerSessionRegistry,
} from "../src/session-memory.js";
import { createGateway, REVIEW_TOOL_NAME } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createReviewControls, getControlsFilePath } from "../src/controls.js";
import { formatExpandedView, buildReviewProjection } from "../src/projection.js";
import { checkReviewerTool } from "../src/permissions.js";

// ---------------------------------------------------------------------------
// 1. Session disk mapping & persistence (R2.3)
// ---------------------------------------------------------------------------

test("host-session: saves, loads, and removes session mapping from disk", async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "rev-test-storage-"));
  try {
    const workerSessionID = "ses_worker_disk_test_1";
    const data = {
      reviewerSessionID: "ses_host_9999",
      model: "fixture/test-model",
      agent: "plan",
      directory: "/tmp/work",
      rounds: [{ round: 1, reviewID: "rev_1", verdict: "looks_good" }],
    };

    const savedPath = await saveSessionMapping(workerSessionID, data, tmpDir);
    assert.ok(savedPath);

    const loaded = await loadSessionMapping(workerSessionID, tmpDir);
    assert.ok(loaded);
    assert.equal(loaded.workerSessionID, workerSessionID);
    assert.equal(loaded.reviewerSessionID, "ses_host_9999");
    assert.equal(loaded.rounds.length, 1);
    assert.equal(loaded.rounds[0].verdict, "looks_good");

    const removed = await removeSessionMapping(workerSessionID, tmpDir);
    assert.equal(removed, true);

    const loadedAfterRemove = await loadSessionMapping(workerSessionID, tmpDir);
    assert.equal(loadedAfterRemove, null);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------
// 2. Security hardening assertions (P1 audit closure)
// ---------------------------------------------------------------------------

test("permissions: sensitive path access is rejected across read, grep, glob, shell", () => {
  const sensitiveFiles = [
    ".env",
    ".env.local",
    ".env.production",
    "subdir/.env",
    ".ssh/id_rsa",
    ".aws/credentials",
    ".docker/config.json",
    ".opencode/auth.json",
    ".opencode/service.json",
    ".git-credentials",
    "certs/server.pem",
    "private.key",
  ];

  for (const filePath of sensitiveFiles) {
    // Read check
    const readCheck = checkReviewerTool("read", { filePath });
    assert.equal(readCheck.allowed, false, `read should reject ${filePath}`);
    assert.match(readCheck.reason, /secret-bearing/i);

    // Grep check
    const grepCheck = checkReviewerTool("grep", { path: filePath });
    assert.equal(grepCheck.allowed, false, `grep should reject ${filePath}`);

    // Glob check
    const globCheck = checkReviewerTool("glob", { pattern: `*${filePath}*` });
    assert.equal(globCheck.allowed, false, `glob should reject ${filePath}`);
  }

  // Shell env dump commands rejected
  assert.equal(checkReviewerTool("bash", { command: "env" }).allowed, false);
  assert.equal(checkReviewerTool("bash", { command: "printenv" }).allowed, false);
  assert.equal(checkReviewerTool("bash", { command: "printenv SECRET" }).allowed, false);

  // Mutating package managers are denied, while test/probe runners execute
  // safely within the workspace-RO Bubblewrap sandbox.
  const npmInstall = checkReviewerTool("bash", { command: "npm install lodash" });
  assert.equal(npmInstall.allowed, false);
  assert.equal(npmInstall.code, "DENIED_PACKAGE_MUTATION");
  const npmTest = checkReviewerTool("bash", { command: "npm test" });
  assert.equal(npmTest.allowed, true);
  const nodeTest = checkReviewerTool("bash", { command: "node --test" });
  assert.equal(nodeTest.allowed, true);
});

// ---------------------------------------------------------------------------
// 3. Observed worker actions & Context Pack (R2.4)
// ---------------------------------------------------------------------------

test("gateway e2e: records worker actions and partitions anchors (round 1) vs delta (round 2)", async () => {
  const capturedPacks = [];
  const fakeReviewer = {
    model: "fixture/test-model",
    agent: "plan",
    review: async (req) => {
      capturedPacks.push(req.contextPack);
      return {
        verdict: "looks_good",
        reason: "ok",
        reviewID: req.reviewID,
      };
    },
  };

  const identity = new SessionIdentityRegistry();
  const gateway = createGateway({ identity, reviewer: fakeReviewer });

  const workerSessionID = "ses_worker_actions_test";

  // Simulate worker executing tool calls prior to round 1
  await gateway.afterToolExecute(
    { tool: "read", sessionID: workerSessionID, callID: "c1", args: { filePath: "a.js" } },
    { output: "contents of a.js", status: "completed" },
  );
  await gateway.afterToolExecute(
    { tool: "edit", sessionID: workerSessionID, callID: "c2", args: { filePath: "a.js" } },
    { output: "edited a.js", status: "completed" },
  );

  // Round 1
  const res1 = await gateway.executeReview({ sessionID: workerSessionID });
  assert.equal(res1.round, 1);
  assert.equal(capturedPacks.length, 1);
  const pack1 = capturedPacks[0];
  assert.equal(pack1.actions.mode, "anchors");
  assert.equal(pack1.actions.entries.length, 2);
  assert.ok(pack1.actions.entries[0].includes("read"));
  assert.ok(pack1.actions.entries[1].includes("edit"));

  // Simulate worker doing further work after round 1
  await new Promise((r) => setTimeout(r, 10)); // ensure timestamp advances
  await gateway.afterToolExecute(
    { tool: "write", sessionID: workerSessionID, callID: "c3", args: { filePath: "b.js" } },
    { output: "created b.js", status: "completed" },
  );

  // Round 2
  const res2 = await gateway.executeReview({ sessionID: workerSessionID });
  assert.equal(res2.round, 2);
  assert.equal(capturedPacks.length, 2);
  const pack2 = capturedPacks[1];
  assert.equal(pack2.actions.mode, "delta");
  // Delta should only have the newly executed write tool
  assert.equal(pack2.actions.entries.length, 1);
  assert.ok(pack2.actions.entries[0].includes("write"));
  assert.equal(pack2.actions.refs.length, 1);
  assert.equal(pack2.actions.refs[0].id, res1.reviewID);
});

// ---------------------------------------------------------------------------
// 4. Projection with real thoughts & tool traces (R3.1)
// ---------------------------------------------------------------------------

test("projection: formats real reasoning and tool traces cleanly", () => {
  const proj = buildReviewProjection({
    reviewID: "rev_trace_1",
    round: 1,
    model: "zai-coding-plan/glm-5.3-flash",
    verdict: "changes_requested",
    reason: "Fix security vulnerability",
    feedback: "Remove sensitive path check bypass",
    durationMs: 3200,
    reasoning: "I examined the codebase and found a vulnerability in permissions.js",
    tools: [
      {
        tool: "read",
        state: { status: "completed", input: { filePath: "src/permissions.js" } },
      },
      {
        tool: "grep",
        state: { status: "completed", input: { pattern: "SENSITIVE" } },
      },
    ],
  });

  const expanded = formatExpandedView(proj);
  // R5.3.1 human-first layers: Thought / Checked / Conclusion /
  // Recommended changes, then forensic raw evidence.
  assert.match(expanded, /Thought\n\s+I examined the codebase and found a vulnerability/);
  assert.match(expanded, /Checked/);
  assert.match(expanded, /• Read `src\/permissions\.js`/);
  assert.match(expanded, /• Searched `SENSITIVE`/);
  assert.match(expanded, /Conclusion\n\s+✗ Changes requested/);
  assert.match(expanded, /Fix security vulnerability/);
  assert.match(expanded, /Recommended changes\n\s+Remove sensitive path check bypass/);
  assert.match(expanded, /▸ Evidence \/ raw tool details/);
  assert.match(expanded, /\$ read · completed/);
  assert.match(expanded, /"filePath": "src\/permissions\.js"/);
  assert.match(expanded, /\$ grep · completed/);
  assert.match(expanded, /"pattern": "SENSITIVE"/);
});

// ---------------------------------------------------------------------------
// 5. Controls file persistence & synchronization (R3.1)
// ---------------------------------------------------------------------------

test("controls: syncs with file storage when persist is enabled", async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "rev-controls-test-"));
  const controlsFile = path.join(tmpDir, "controls.json");

  try {
    const controls1 = createReviewControls({
      initialEnabled: true,
      initialModel: "zai-coding-plan/glm-5.3-flash",
      controlsPath: controlsFile,
      persist: true,
    });

    assert.equal(controls1.isReviewEnabled(), true);
    assert.equal(controls1.getReviewerModel(), "zai-coding-plan/glm-5.3-flash");

    // Toggle off in instance 1
    controls1.setReviewEnabled(false);
    controls1.setReviewerModel("custom-provider/custom-model");

    // Verify written to disk file
    const fileContent = JSON.parse(await fs.readFile(controlsFile, "utf8"));
    assert.equal(fileContent.enabled, false);
    assert.equal(fileContent.model, "custom-provider/custom-model");

    // Create instance 2 pointing to the same file
    const controls2 = createReviewControls({
      controlsPath: controlsFile,
      persist: true,
    });

    // Instance 2 reads state synchronized from disk
    assert.equal(controls2.isReviewEnabled(), false);
    assert.equal(controls2.getReviewerModel(), "custom-provider/custom-model");
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
