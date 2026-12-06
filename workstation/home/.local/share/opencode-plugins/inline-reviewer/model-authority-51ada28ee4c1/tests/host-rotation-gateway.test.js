// P5 gateway integration through the real host transport path.
//
// These tests spawn a fake `opencode` CLI on PATH (the same spawn path the
// reviewer uses in production) with a small synthetic catalog limit. No live
// server and no 262K conversation are involved.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createReviewer } from "../src/reviewer.js";
import { saveSessionMapping } from "../src/host-session.js";

const SHIM = `#!/usr/bin/env node
const fs = require("node:fs");
const stateFile = process.env.P5_SHIM_STATE;
const limit = Number(process.env.P5_SHIM_LIMIT || 8192);
const outputLimit = Number(process.env.P5_SHIM_OUTPUT_LIMIT || 256);
const runMode = process.env.P5_RUN_MODE || "success";
const oldSession = process.env.P5_OLD_SESSION || "ses_p5_old";
const oldTokens = Number(process.env.P5_OLD_TOKENS || 0);
const load = () => { try { return JSON.parse(fs.readFileSync(stateFile, "utf8")); } catch { return { sessions: {}, runs: 0, creates: 0 }; } };
const save = (s) => fs.writeFileSync(stateFile, JSON.stringify(s));
const args = process.argv.slice(2);
const out = (obj) => console.log(JSON.stringify(obj));
if (args[0] === "api" && args[1] === "get" && args[2] === "/api/model") {
  out({ data: [{ providerID: "fixture", id: "review", limit: { context: limit, output: outputLimit }, variants: [] }] });
  process.exit(0);
}
if (args[0] === "api" && args[1] === "session.create") {
  const st = load(); st.creates += 1;
  const id = "ses_p5_new" + st.creates;
  st.sessions[id] = { tokensInput: 0 }; save(st);
  out({ data: { id } }); process.exit(0);
}
if (args[0] === "api" && args[1] === "session.get") {
  const st = load();
  let id = null;
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--param" && typeof args[i + 1] === "string" && args[i + 1].startsWith("sessionID=")) id = args[i + 1].slice(10);
  }
  const tokensInput = id === oldSession ? oldTokens : ((st.sessions[id] && st.sessions[id].tokensInput) || 0);
  out({ data: { id, model: { providerID: "fixture", id: "review" }, agent: "reviewer", tokens: { input: tokensInput, output: 0, reasoning: 0, cache: { read: 0, write: 0 } } } });
  process.exit(0);
}
if (args[0] === "api" && args[1] === "experimental.session.wait") process.exit(0);
if (args[0] === "api" && args[1] === "session.interrupt") { out({ interrupted: true }); process.exit(0); }
if (args[0] === "run") {
  let body = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (c) => { body += c; });
  process.stdin.on("end", () => {
    const st = load(); st.runs += 1; save(st);
    if (runMode === "overflow-once" && st.runs === 1) {
      console.error(JSON.stringify({ type: "error", error: { type: "provider.invalid-request", message: "This model's maximum context length is " + limit + " tokens. However, your prompt contains at least " + (limit + 1) + " input tokens.", status: 400 } }));
      process.exit(1);
    }
    if (runMode === "quota429") {
      console.error(JSON.stringify({ type: "error", error: { type: "provider.quota", message: "Go usage limit exceeded", status: 429 } }));
      process.exit(1);
    }
    console.log(JSON.stringify({ type: "text", part: { text: 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"fixture ok"}' } }));
    process.exit(0);
  });
  return;
}
console.error("unsupported: " + args.join(" "));
process.exit(4);
`;

async function fixture(t, env = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "p5-gateway-"));
  const workdir = path.join(dir, "workspace");
  await fs.mkdir(workdir, { recursive: true });
  const oldPath = process.env.PATH;
  const shimPath = path.join(dir, "opencode");
  await fs.writeFile(shimPath, SHIM, { mode: 0o700 });
  const stateFile = path.join(dir, "state.json");
  await fs.writeFile(stateFile, JSON.stringify({ sessions: {}, runs: 0, creates: 0 }));
  process.env.PATH = `${dir}:${oldPath}`;
  for (const [key, value] of Object.entries(env)) process.env[key] = String(value);
  process.env.P5_SHIM_STATE = stateFile;
  const logs = [];
  t.after(async () => {
    process.env.PATH = oldPath;
    for (const key of [...Object.keys(env), "P5_SHIM_STATE"]) delete process.env[key];
    await fs.rm(dir, { recursive: true, force: true });
  });
  const reviewer = createReviewer({ model: "fixture/review", agent: "build", client: () => null });
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    transcriptLoader: async () => [{ id: "msg_req", type: "user", text: "verify the P5 rotation fixture" }],
    effectiveContextLoader: async () => [],
    traceBridge: async () => null,
    workspaceSnapshot: async () => ({ available: false }),
    logger: (kind, detail) => { logs.push({ kind, detail }); },
    ...(env.P5_POLICY_LIMIT ? { hostLifecyclePolicy: { contextLimitOverrideTokens: Number(env.P5_POLICY_LIMIT) } } : {}),
  });
  const state = async () => JSON.parse(await fs.readFile(stateFile, "utf8"));
  const request = (sessionID) => gateway.executeReview({
    sessionID,
    workspaceDir: workdir,
    messages: [{ id: "msg_req", type: "user", text: "verify the P5 rotation fixture" }],
    gitState: { isGit: false },
  });
  return { gateway, request, state, logs, workdir };
}

async function seedOldWorker(workerID, workdir) {
  await saveSessionMapping(workerID, {
    reviewerSessionID: "ses_p5_old",
    model: "fixture/review",
    agent: "build",
    directory: workdir,
    rounds: [{
      round: 1, reviewID: "rev_keep", model: "fixture/review", modelSource: "explicit-review-selection",
      verdict: "looks_good", reason: "kept", feedback: "kept feedback",
      timestamp: "2026-09-22T00:00:00Z", gitHead: "candidate-head",
      boundary: { reviewID: "rev_keep", round: 1, gitHead: "candidate-head", isGit: false },
    }],
    attempts: [{
      reviewID: "rev_keep", workerSessionID: workerID, reviewerSessionID: "ses_p5_old",
      model: "fixture/review", modelSource: "explicit-review-selection",
      executionState: "completed", verdict: "looks_good",
      boundary: { reviewID: "rev_keep", round: 1, gitHead: "candidate-head" },
    }],
    currentRound: 1,
    reviewObligation: null,
  });
}

test("P5 incident regression: accumulated host usage triggers automatic pre-dispatch rotation", async (t) => {
  const f = await fixture(t, { P5_SHIM_LIMIT: 8192, P5_OLD_TOKENS: 7500, P5_RUN_MODE: "success" });
  await seedOldWorker("worker-p5-incident", f.workdir);
  const result = await f.request("worker-p5-incident");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.executionState, "completed");
  assert.equal(result.round, 2);
  assert.equal(result.hostLifecycle.rotated, true);
  assert.equal(result.hostLifecycle.generation, 2);
  const session = f.gateway.sessions.get("worker-p5-incident");
  assert.notEqual(session.reviewerSessionID, "ses_p5_old");
  assert.equal(session.hostRotations.length, 1);
  assert.equal(session.hostRotations[0].reason, "context-pressure");
  assert.equal(session.hostRotations[0].from, "ses_p5_old");
  // Durable history is unchanged by the transport rotation.
  assert.equal(session.rounds.length, 2);
  assert.equal(session.rounds[0].feedback, "kept feedback");
  assert.equal(session.rounds[0].reviewID, "rev_keep");
  assert.equal(result.boundary.reviewerSessionID, session.reviewerSessionID);
  const rotations = f.logs.filter((entry) => entry.kind === "gate.reviewer-host-rotated");
  assert.equal(rotations.length, 1);
  assert.equal(rotations[0].detail.reason, "context-pressure");
});

test("P5-F1: verified overflow rotates once and retries the same review to success", async (t) => {
  const f = await fixture(t, { P5_SHIM_LIMIT: 16384, P5_OLD_TOKENS: 100, P5_RUN_MODE: "overflow-once" });
  await seedOldWorker("worker-p5-overflow", f.workdir);
  const result = await f.request("worker-p5-overflow");
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.executionState, "completed");
  assert.equal((await f.state()).runs, 2);
  const session = f.gateway.sessions.get("worker-p5-overflow");
  assert.equal(session.hostRotations.length, 1);
  assert.equal(session.hostRotations[0].reason, "provider-context-overflow-recovery");
  assert.equal(session.attempts.length, 3);
  assert.equal(session.attempts[0].reviewID, "rev_keep");
  assert.equal(session.attempts[1].reviewID, session.attempts[2].reviewID);
  assert.equal(session.attempts[1].executionState, "error");
  assert.equal(session.attempts[2].executionState, "completed");
  assert.equal(result.hostLifecycle.rotated, true);
});

test("P5-F2 live: a 429 quota error never rotates and never retries", async (t) => {
  const f = await fixture(t, { P5_SHIM_LIMIT: 16384, P5_OLD_TOKENS: 100, P5_RUN_MODE: "quota429" });
  await seedOldWorker("worker-p5-quota", f.workdir);
  const result = await f.request("worker-p5-quota");
  assert.equal(result.executionState, "error");
  assert.equal(result.verdict, null);
  assert.equal((await f.state()).runs, 1);
  const session = f.gateway.sessions.get("worker-p5-quota");
  assert.deepEqual(session.hostRotations, []);
  assert.equal(session.attempts.length, 2);
  assert.equal(session.attempts[1].executionState, "error");
  assert.equal(session.reviewObligation.reason, "error");
});

test("P5-F5: a fresh session that still cannot fit the pack fails without dispatch or retry", async (t) => {
  const f = await fixture(t, { P5_POLICY_LIMIT: 1500, P5_RUN_MODE: "success" });
  const result = await f.request("worker-p5-too-large");
  assert.equal(result.executionState, "error");
  assert.equal(result.verdict, null);
  assert.equal(result.cause, "context-pack-too-large");
  assert.match(result.reason, /REVIEW_CONTEXT_PACK_TOO_LARGE/);
  assert.equal((await f.state()).runs, 0);
  const session = f.gateway.sessions.get("worker-p5-too-large");
  assert.deepEqual(session.hostRotations, []);
  assert.equal(session.reviewObligation.reason, "error");
});
