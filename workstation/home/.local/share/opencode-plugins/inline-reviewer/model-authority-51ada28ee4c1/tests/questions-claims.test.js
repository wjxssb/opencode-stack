// P3 structured questions/claims + P4 trace playbook tests:
//   A. review tool: parses/normalizes questions & claims args, forwards them
//      through the gateway into the Context Pack and projection.
//   B. buildContextPack: normalization (trim, cap 8 x 500, drop empties).
//   C. formatContextPackPrompt: §4 renders both lists as UNVERIFIED with
//      explicit reviewer instructions; absent lists omit the section.
//   D. buildReviewPrompt: trace evidence playbook + questions/claims framing.

import test from "node:test";
import assert from "node:assert/strict";

import { buildContextPack, formatContextPackPrompt } from "../src/context-pack.js";
import { buildReviewPrompt } from "../src/reviewer.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";

const basePackOptions = {
  round: 1,
  reviewID: "rev_qc",
  gitState: { isGit: false, directory: "/repo" },
  userMessages: [{ messageID: "m1", content: "do the thing", isOriginal: true, timestamp: 1, origin: "user", hasNonText: false }],
};

test("context B: normalization trims, drops empties and caps at 8 x 500", () => {
  const pack = buildContextPack({
    ...basePackOptions,
    questions: ["  why is X slow?  ", "", null, "valid"],
    claims: ["tests pass", "   ", 42, { no: "pe" }],
  });
  assert.deepEqual(pack.questions, ["why is X slow?", "valid"]);
  assert.deepEqual(pack.claims, ["tests pass"]);
  const oversized = buildContextPack({
    ...basePackOptions,
    questions: Array.from({ length: 12 }, (_, i) => `q${i}` + "x".repeat(600)),
  });
  assert.equal(oversized.questions.length, 8);
  assert.ok(oversized.questions.every((q) => q.length <= 500));
});

test("context C: §4 renders questions and claims as UNVERIFIED with instructions", () => {
  const pack = buildContextPack({
    ...basePackOptions,
    questions: ["Is the old Ollama path fully retired?", "Why does the diff touch the tokenizer?"],
    claims: ["node --test passes with zero failures", "No behavior change for existing callers"],
  });
  const text = formatContextPackPrompt(pack);
  assert.match(text, /### 4\. Worker Questions & Claims to Verify — MODEL-AUTHORED \(UNVERIFIED\)/);
  assert.match(text, /Is the old Ollama path fully retired\?/);
  assert.match(text, /confirm or refute each/);
  assert.match(text, /\*\*Claims to verify\*\*/);
  assert.match(text, /node --test passes with zero failures/);
});

test("context C: absent questions and claims render §4 with an explicit empty marker", () => {
  const text = formatContextPackPrompt(buildContextPack(basePackOptions));
  // P1-B: sections always render; absence is explicit, never an omission.
  assert.match(text, /### 4\. Worker Questions & Claims to Verify/);
  assert.match(text, /\(none collected — the worker listed no questions or claims this round\)/);
});

test("prompt D: playbook instructs ref verification and claim checking", () => {
  const prompt = buildReviewPrompt({
    focus: "focus text",
    contextPack: buildContextPack(basePackOptions),
  });
  assert.match(prompt, /Answer every worker question explicitly/);
  assert.match(prompt, /confirm or refute each claim/);
  assert.match(prompt, /Trace evidence playbook/);
  assert.match(prompt, /claims relevant to this checkpoint, trace_expand the supplied evidence refs first/);
  assert.match(prompt, /Tests or actions outside observed OpenCode sessions may be absent from Trace/);
  assert.match(prompt, /trace_find\(\{ path: '<file>' \}\)/);
  assert.match(prompt, /verifies the stored bytes by hash/);
});

test("gateway A: questions and claims reach pack and projection end-to-end", async () => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "needs_context", reason: "cannot verify yet", reviewID: request.reviewID };
    },
  };
  const gateway = createGateway({ identity: new SessionIdentityRegistry(), reviewer });
  const result = await gateway.executeReview({
    sessionID: "ses_qc",
    gitState: { isGit: false, directory: "/repo" },
    questions: ["Did I miss a caller of the removed export?"],
    claims: ["the legacy CLI is retired"],
  });
  assert.equal(result.executionState, "completed");
  const pack = calls[0]?.contextPack;
  assert.deepEqual(pack.questions, ["Did I miss a caller of the removed export?"]);
  assert.deepEqual(pack.claims, ["the legacy CLI is retired"]);
  const rendered = formatContextPackPrompt(pack);
  assert.match(rendered, /Did I miss a caller of the removed export\?/);
  assert.match(rendered, /the legacy CLI is retired/);
  assert.deepEqual(result.questions, ["Did I miss a caller of the removed export?"]);
  assert.deepEqual(result.claims, ["the legacy CLI is retired"]);
  assert.deepEqual(result.projection.questions, ["Did I miss a caller of the removed export?"]);
  assert.match(result.projection.expandedText, /claims to verify:/);
  assert.match(result.projection.expandedText, /the legacy CLI is retired/);
});

test("gateway A: whitespace-only questions and claims are dropped before the pack", async () => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "looks_good", reason: "ok", reviewID: request.reviewID };
    },
  };
  const gateway = createGateway({ identity: new SessionIdentityRegistry(), reviewer });
  await gateway.executeReview({
    sessionID: "ses_qc2",
    gitState: { isGit: false, directory: "/repo" },
    questions: ["   ", "\n"],
    claims: [],
  });
  const pack = calls[0]?.contextPack;
  assert.deepEqual(pack.questions, []);
  assert.deepEqual(pack.claims, []);
});
