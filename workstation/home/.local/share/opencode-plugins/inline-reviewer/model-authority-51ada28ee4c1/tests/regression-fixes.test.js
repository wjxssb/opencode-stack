import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import {
  createPlugin,
  REVIEW_TOOL_NAME,
  reviewInputSchema,
  normalizeReviewInput,
  buildReviewHandoff,
} from "../src/index.js";

function makeFakeClient({ generateFn } = {}) {
  const calls = [];
  const generate = async (opts) => {
    calls.push(opts);
    if (generateFn) return generateFn(opts);
    return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"checked thoroughly","feedback":"clean"}';
  };
  return { calls, generate };
}

async function createTestEnv({ client = makeFakeClient(), controlsPath = null } = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "oir-regression-test-"));
  const p = createPlugin({ reviewerModel: "fixture/reviewer",
    reviewerClient: client,
    reviewTimeoutMs: 3000,
    controlsPath: controlsPath || path.join(dir, "controls.json"),
  });
  const server = await p.server({}, {});
  const reviewTool = server.tool[REVIEW_TOOL_NAME];
  return { dir, plugin: p, reviewTool, client };
}

// ---------------------------------------------------------------------------
// 1. Questions Normalization & Tolerance
// ---------------------------------------------------------------------------
test("R1: string array questions normalize cleanly", () => {
  const res = normalizeReviewInput({
    focus: "test",
    questions: ["Is auth secure?", "Are tests complete?"],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.questions, ["Is auth secure?", "Are tests complete?"]);
});

test("R2: flattened questions0, questions1 reassembled", () => {
  const res = normalizeReviewInput({
    focus: "test",
    questions0: "Is auth secure?",
    questions1: "Are tests complete?",
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.questions, ["Is auth secure?", "Are tests complete?"]);
});

test("R3: object elements with question/text unpacked", () => {
  const res = normalizeReviewInput({
    focus: "test",
    questions: [
      { question: "Is auth secure?" },
      { text: "Are tests complete?" },
      { q: "Is error handling sufficient?" },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.questions, [
    "Is auth secure?",
    "Are tests complete?",
    "Is error handling sufficient?",
  ]);
});

test("R4: invalid question objects strictly rejected with INVALID_REVIEW_QUESTIONS", () => {
  const res = normalizeReviewInput({
    focus: "test",
    questions: [{ unk: 123 }],
  });
  assert.equal(res.ok, false);
  assert.equal(res.errorType, "INVALID_REVIEW_QUESTIONS");
});

// ---------------------------------------------------------------------------
// 2. Claims Normalization & Tolerance
// ---------------------------------------------------------------------------
test("C1: string array claims normalize cleanly", () => {
  const res = normalizeReviewInput({
    focus: "test",
    claims: ["tests exit 0", "backward compat preserved"],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.claims, ["tests exit 0", "backward compat preserved"]);
});

test("C2: flattened claims0, claims1 reassembled", () => {
  const res = normalizeReviewInput({
    focus: "test",
    claims0: "tests exit 0",
    claims1: "backward compat preserved",
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.claims, ["tests exit 0", "backward compat preserved"]);
});

test("C3: object elements with claim/text unpacked", () => {
  const res = normalizeReviewInput({
    focus: "test",
    claims: [
      { claim: "tests exit 0" },
      { text: "backward compat preserved" },
      { c: "no memory leak" },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value.claims, [
    "tests exit 0",
    "backward compat preserved",
    "no memory leak",
  ]);
});

test("C4: invalid claim objects strictly rejected with INVALID_REVIEW_CLAIMS", () => {
  const res = normalizeReviewInput({
    focus: "test",
    claims: [{ foo: "bar" }],
  });
  assert.equal(res.ok, false);
  assert.equal(res.errorType, "INVALID_REVIEW_CLAIMS");
});

// ---------------------------------------------------------------------------
// 3. Handoff Synthesis & Quality Gates
// ---------------------------------------------------------------------------
test("H1: complete manual handoff passes without synthesis", () => {
  const handoff = "objective: Add feature X\nwhy_now: Task complete\nchanges: Modified a.js\nverification: Ran tests exit 0";
  const res = buildReviewHandoff({
    focus: "Audit feature X security",
    handoff,
  });
  assert.equal(res.ok, true);
  assert.equal(res.missing.length, 0);
  assert.match(res.handoff, /Add feature X/);
});

test("H2: missing changes summary synthesized from gitState", () => {
  const res = buildReviewHandoff({
    focus: "Audit feature X security",
    why: "Ready for checkpoint review",
    gitState: {
      isGit: true,
      diffStat: " src/a.js | 10 ++\n 1 file changed, 10 insertions(+)",
      changedFiles: ["src/a.js"],
    },
    structuredFields: {
      verification: "npm test passed 10/10",
      task: "Add feature X",
    },
  });
  assert.equal(res.ok, true);
  assert.match(res.handoff, /Git diff summary/);
  assert.match(res.handoff, /affected_files: src\/a\.js/);
});

test("H3: missing verification synthesized from messages test commands", () => {
  const res = buildReviewHandoff({
    focus: "Audit feature X security",
    why: "Ready for checkpoint review",
    structuredFields: {
      task: "Add feature X",
      changes: "Implemented feature X in src/a.js",
    },
    messages: [
      {
        toolCalls: [
          {
            name: "shell",
            args: { command: "npm test -- --run" },
            result: { metadata: { exitCode: 0 } },
          },
        ],
      },
    ],
  });
  assert.equal(res.ok, true);
  assert.match(res.handoff, /Command: `npm test -- --run` \(exit: 0\)/);
});

test("H4: agent puts verification evidence in focus, handoff automatically synthesized", () => {
  const res = buildReviewHandoff({
    focus: "Candidate isolated-gated 10/10, production PDF replay PASS, Mail-AI compat PASS + 991/991 suite",
    gitState: {
      changedFiles: ["src/index.js", "src/tools.js"],
    },
  });
  assert.equal(res.ok, true);
  assert.match(res.handoff, /verification:/);
  assert.match(res.handoff, /Worker focus claim \(UNVERIFIED\):/);
  assert.match(res.handoff, /Candidate isolated-gated 10\/10/);
  assert.match(res.handoff, /affected_files: src\/index\.js, src\/tools\.js/);
});

test("H5: genuinely absent evidence fails quality gate (no false pass)", () => {
  const res = buildReviewHandoff({
    focus: "review",
  });
  assert.equal(res.ok, false);
  assert.ok(res.missing.length > 0);
  assert.ok(res.missing.some(m => m.includes("focus")));
  assert.ok(res.missing.some(m => m.includes("changes summary")));
  assert.ok(res.missing.some(m => m.includes("verification")));
});

// ---------------------------------------------------------------------------
// 4. Completion Gate States (P0-D)
// ---------------------------------------------------------------------------
test("G1: looks_good produces completionState REVIEW_PASS and taskStatus COMPLETE", async () => {
  const { reviewTool } = await createTestEnv({
    client: makeFakeClient({
      generateFn: async () => 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"All clear","feedback":"Great"}',
    }),
  });

  const res = await reviewTool.execute(
    {
      focus: "Audit feature X security",
      handoff: "objective: feat X\nwhy_now: ready\nchanges: a.js\nverification: exit 0",
    },
    { sessionID: "ses_g1", callID: "call_g1", agent: "build" }
  );

  assert.equal(res.verdict, "looks_good");
  assert.equal(res.completionState, "REVIEW_PASS");
  assert.equal(res.taskStatus, "COMPLETE");
  assert.equal(res.metadata.completionState, "REVIEW_PASS");
  assert.equal(res.metadata.taskStatus, "COMPLETE");
});

test("G2: changes_requested produces completionState REVIEW_CHANGES_REQUESTED", async () => {
  const { reviewTool } = await createTestEnv({
    client: makeFakeClient({
      generateFn: async () => 'REVIEW_VERDICT: {"verdict":"changes_requested","reason":"Buffer overflow risk","feedback":"Fix line 42"}',
    }),
  });

  const res = await reviewTool.execute(
    {
      focus: "Audit feature X security",
      handoff: "objective: feat X\nwhy_now: ready\nchanges: a.js\nverification: exit 0",
    },
    { sessionID: "ses_g2", callID: "call_g2", agent: "build" }
  );

  assert.equal(res.verdict, "changes_requested");
  assert.equal(res.completionState, "REVIEW_CHANGES_REQUESTED");
  assert.equal(res.taskStatus, "IMPLEMENTED_BUT_REVIEW_INCOMPLETE");
  assert.equal(res.metadata.completionState, "REVIEW_CHANGES_REQUESTED");
});

test("G3: needs_context produces completionState REVIEW_PENDING", async () => {
  const { reviewTool } = await createTestEnv({
    client: makeFakeClient({
      generateFn: async () => 'REVIEW_VERDICT: {"verdict":"needs_context","reason":"Need test log","feedback":"Provide exit code"}',
    }),
  });

  const res = await reviewTool.execute(
    {
      focus: "Audit feature X security",
      handoff: "objective: feat X\nwhy_now: ready\nchanges: a.js\nverification: exit 0",
    },
    { sessionID: "ses_g3", callID: "call_g3", agent: "build" }
  );

  assert.equal(res.verdict, "needs_context");
  assert.equal(res.completionState, "REVIEW_PENDING");
  assert.equal(res.taskStatus, "IMPLEMENTED_BUT_REVIEW_PENDING");
  assert.equal(res.metadata.completionState, "REVIEW_PENDING");
});

test("G4: schema error produces completionState REVIEW_BLOCKED and taskStatus REVIEW_BLOCKED", async () => {
  const { reviewTool } = await createTestEnv();

  const res = await reviewTool.execute(
    {
      focus: "Audit feature X security",
      questions: [{ invalidKey: 123 }],
    },
    { sessionID: "ses_g4", callID: "call_g4", agent: "build" }
  );

  assert.equal(res.verdict, null);
  assert.equal(res.executionState, "error");
  assert.equal(res.cause, "INVALID_REVIEW_QUESTIONS");
  assert.equal(res.completionState, "REVIEW_BLOCKED");
  assert.equal(res.taskStatus, "REVIEW_BLOCKED");
});

// ---------------------------------------------------------------------------
// 5. Production Incident Exact Replay
// ---------------------------------------------------------------------------
test("P1: production incident replay - object questions and focus verification succeeds", async () => {
  const client = makeFakeClient({
    generateFn: async (opts) => {
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Native file patch verified source-level reproducible","feedback":"All gates passed"}';
    },
  });
  const { reviewTool } = await createTestEnv({ client });

  // Replay exact call shape that failed in production:
  // 1. Model provided object questions: [{ question: "Is input_file boundary secure?" }]
  // 2. Model put verification report into focus instead of handoff
  const res = await reviewTool.execute(
    {
      focus: "Candidate isolated-gated 10/10, production PDF replay PASS, Mail-AI compat PASS + 991/991 suite, atomic promote to production 5.0.6-nativefile.1",
      questions: [
        { question: "Is input_file boundary secure?" },
        { question: "Are rollback procedures verified?" },
      ],
      claims: [
        { claim: "Reproducible build bit-for-bit identical" },
        { claim: "Post-promote gate 10/10 pass" },
      ],
    },
    {
      sessionID: "ses_prod_replay",
      callID: "call_prod_replay",
      agent: "build",
      directory: "/home/frank",
    }
  );

  assert.equal(res.verdict, "looks_good");
  assert.equal(res.completionState, "REVIEW_PASS");
  assert.equal(res.taskStatus, "COMPLETE");
  assert.equal(client.calls.length, 1);
  assert.deepEqual(res.questions, [
    "Is input_file boundary secure?",
    "Are rollback procedures verified?",
  ]);
  assert.deepEqual(res.claims, [
    "Reproducible build bit-for-bit identical",
    "Post-promote gate 10/10 pass",
  ]);
});
