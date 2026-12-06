// R2.1: Review Context Pack assembly tests.
//
// Verifies:
//   1. extractUserMessages preserves verbatim original text without keyword filtering
//   2. extractUserMessages distinguishes original task vs subsequent corrections
//   3. collectGitState extracts real git state safely and degrades on non-git dirs
//   4. buildContextPack constructs boundary, actions mode (anchors vs delta), and gaps
//   5. formatContextPackPrompt formats all 7 required markdown sections
//   6. buildReviewPrompt seamlessly embeds the Context Pack while preserving Decision Protocol

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";

import {
  collectGitState,
  extractUserMessages,
  normalizeContent,
  buildContextPack,
  formatContextPackPrompt,
} from "../src/context-pack.js";

import {
  buildReviewPrompt,
  createReviewer,
} from "../src/reviewer.js";

test("extractUserMessages: extracts verbatim user messages without keyword filtering", () => {
  const hostMessages = [
    { role: "system", content: "You are a coding assistant." },
    {
      id: "msg_user_1",
      role: "user",
      content: "Please implement the feature according to SPEC_AMENDMENT.md. 不要使用正则过滤！",
      createdAt: "2026-09-11T00:00:00Z",
    },
    { role: "assistant", content: "Understood. Starting now." },
    {
      id: "msg_user_2",
      role: "user",
      content: [
        { type: "text", text: "其实不需要修改旧的 gate，直接实现新工具即可。" },
        { type: "text", text: "补充要求：保持非 Git 目录的优雅降级。" },
      ],
      createdAt: "2026-09-11T00:05:00Z",
    },
  ];

  const extracted = extractUserMessages(hostMessages);
  assert.equal(extracted.length, 2);

  // First message: original request
  assert.equal(extracted[0].messageID, "msg_user_1");
  assert.equal(extracted[0].isOriginal, true);
  assert.match(extracted[0].content, /不要使用正则过滤！/);
  assert.equal(extracted[0].timestamp, "2026-09-11T00:00:00Z");

  // Second message: correction / supplement
  assert.equal(extracted[1].messageID, "msg_user_2");
  assert.equal(extracted[1].isOriginal, false);
  assert.match(extracted[1].content, /其实不需要修改旧的 gate/);
  assert.match(extracted[1].content, /补充要求：保持非 Git 目录的优雅降级。/);
});

test("extractUserMessages: handles real OpenCode V2 message shapes (type: 'user', text, synthetic filter)", () => {
  const v2Messages = [
    {
      id: "msg_v2_synthetic",
      type: "synthetic",
      text: "<system-reminder>\nYou are in Plan mode. Discuss the plan with the user directly.\n</system-reminder>",
      time: { created: 1789143194500 },
    },
    {
      id: "msg_v2_model_switched",
      type: "model-switched",
      model: { id: "glm-5.3-flash", providerID: "zai-coding-plan" },
      time: { created: 1789143194550 },
    },
    {
      id: "msg_v2_user_1",
      type: "user",
      text: "Implement an idempotent string truncation utility with configurable ellipsis.",
      files: [],
      time: { created: 1789143194600 },
    },
    {
      id: "msg_v2_assistant_1",
      type: "assistant",
      agent: "build",
      content: [{ type: "text", text: "Starting implementation." }],
    },
    {
      id: "msg_v2_user_2",
      info: {
        role: "user",
        parts: [{ type: "text", text: "User correction: also handle null and undefined gracefully." }],
      },
      time: { created: 1789143200000 },
    },
  ];

  const extracted = extractUserMessages(v2Messages);
  assert.equal(extracted.length, 2, "must extract exactly the 2 user messages and ignore synthetic/control messages");

  assert.equal(extracted[0].messageID, "msg_v2_user_1");
  assert.equal(extracted[0].isOriginal, true);
  assert.match(extracted[0].content, /idempotent string truncation utility/);
  assert.equal(extracted[0].timestamp, 1789143194600);

  assert.equal(extracted[1].messageID, "msg_v2_user_2");
  assert.equal(extracted[1].isOriginal, false);
  assert.match(extracted[1].content, /User correction: also handle null and undefined/);
  assert.equal(extracted[1].timestamp, 1789143200000);
});

test("extractUserMessages: handles empty and malformed inputs gracefully", () => {
  assert.deepEqual(extractUserMessages(null), []);
  assert.deepEqual(extractUserMessages(undefined), []);
  assert.deepEqual(extractUserMessages([]), []);
  assert.deepEqual(extractUserMessages("not-an-array"), []);
  assert.deepEqual(extractUserMessages([{ role: "assistant", content: "hello" }]), []);
});

test("normalizeContent: flattens text parts without losing formatting", () => {
  assert.equal(normalizeContent("hello world"), "hello world");
  assert.equal(normalizeContent(null), "");
  assert.equal(normalizeContent([{ text: "line 1" }, { text: "line 2" }]), "line 1\nline 2");
  assert.equal(normalizeContent({ text: "single block" }), "single block");
});

test("collectGitState: correctly inspects an isolated git repository", async t => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "review-git-state-"));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", ["-C", directory, ...args], { stdio: "pipe" });
  git("init", "-q");
  await fs.writeFile(path.join(directory, "tracked.txt"), "synthetic fixture\n");
  git("add", ".");
  git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture");
  const gitState = await collectGitState(directory);
  assert.equal(gitState.isGit, true);
  assert.ok(typeof gitState.head === "string" && gitState.head.length > 0);
  assert.ok(Array.isArray(gitState.stagedFiles) || gitState.stagedFiles === null);
  assert.ok(Array.isArray(gitState.unstagedFiles) || gitState.unstagedFiles === null);
  assert.ok(gitState.diffSummary && typeof gitState.diffSummary === "object");
});

test("collectGitState: degrades gracefully on non-git directory without throwing", async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "non-git-test-"));
  try {
    const gitState = await collectGitState(tmpDir);
    assert.equal(gitState.isGit, false);
    assert.equal(gitState.directory, tmpDir);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

test("collectGitState: degrades on runner timeout or error", async () => {
  const failingRunner = async () => {
    throw new Error("Command failed: git rev-parse --is-inside-work-tree");
  };
  const gitState = await collectGitState("/some/dir", { runner: failingRunner });
  assert.equal(gitState.isGit, false);
  assert.equal(gitState.directory, "/some/dir");
});

test("buildContextPack: builds boundary and sets actions mode according to round", () => {
  const packRound1 = buildContextPack({
    reviewID: "rev_round_1",
    round: 1,
    isGit: true,
    gitHead: "abc1234",
    userMessages: [{ messageID: "m1", content: "Do task", isOriginal: true }],
    actions: ["tool: read file.js"],
  });

  assert.equal(packRound1.boundary.reviewID, "rev_round_1");
  assert.equal(packRound1.boundary.round, 1);
  assert.equal(packRound1.boundary.gitHead, "abc1234");
  assert.equal(packRound1.boundary.isGit, true);
  assert.equal(packRound1.actions.mode, "anchors");
  assert.equal(packRound1.actions.entries.length, 1);
  assert.equal(packRound1.previousReview, null);

  const packRound2 = buildContextPack({
    reviewID: "rev_round_2",
    round: 2,
    isGit: true,
    gitHead: "def5678",
    userMessages: [
      { messageID: "m1", content: "Do task", isOriginal: true },
      { messageID: "m2", content: "Fix issue", isOriginal: false },
    ],
    actions: ["tool: edit file.js"],
    previousReview: { reviewID: "rev_round_1", verdict: "changes_requested", reason: "syntax error" },
  });

  assert.equal(packRound2.boundary.round, 2);
  assert.equal(packRound2.actions.mode, "delta");
  assert.ok(packRound2.previousReview);
  assert.equal(packRound2.previousReview.verdict, "changes_requested");
});

test("buildContextPack: automatically flags coverage gaps", () => {
  const packEmpty = buildContextPack({
    isGit: false,
    userMessages: [],
  });

  assert.ok(packEmpty.coverageGaps.some((g) => g.includes("no user messages captured")));
  assert.ok(packEmpty.coverageGaps.some((g) => g.includes("not a git repository")));
});

test("formatContextPackPrompt: renders all required markdown sections", () => {
  const pack = buildContextPack({
    reviewID: "rev_test_123",
    round: 2,
    snapshotTime: "2026-09-11T01:00:00Z",
    gitHead: "deadbeef",
    isGit: true,
    focus: "Check error handling and concurrency",
    userMessages: [
      { messageID: "msg_1", content: "Original request text", isOriginal: true },
      { messageID: "msg_2", content: "Second modification text", isOriginal: false },
    ],
    gitState: {
      isGit: true,
      directory: "/home/frank/project",
      branch: "main",
      stagedFiles: ["src/index.js"],
      unstagedFiles: ["tests/r1.test.js"],
      untrackedFiles: ["scratch.txt"],
      diffSummary: {
        staged: " 1 file changed, 5 insertions(+)",
        unstaged: " 1 file changed, 2 insertions(+)",
      },
    },
    actions: {
      entries: ["tool: write", "tool: bash"],
      refs: ["ref: previous-checkpoint"],
    },
    previousReview: {
      reviewID: "rev_test_122",
      round: 1,
      verdict: "changes_requested",
      reason: "Missing edge case tests",
      feedback: "Add tests for non-git directories",
    },
    traceMemory: {
      available: true,
      workspaceID: "w1",
      intent: { ref: "evt_i1", summary: "Ship the parser fix", status: "active", paths: ["/src"] },
      intentConflicts: 0,
      unresolvedCount: 1,
      noteTotal: 2,
      notes: [{ ref: "evt_n1", kind: "unresolved", at: 2, text: "CRLF edge case open", source_refs: ["evt_e9"] }],
      latestReviewRef: { ref: "evt_rev", at: 1, status: "completed" },
    },
    coverageGaps: ["trace disabled in environment"],
  });

  const markdown = formatContextPackPrompt(pack);

  // Verify section headers (R5.3.1 v2 layout with authority markers)
  assert.match(markdown, /### 1\. Scope & Boundaries/);
  assert.match(markdown, /rev_test_123/);
  assert.match(markdown, /round: 2/);
  assert.match(markdown, /git HEAD: deadbeef/);

  assert.match(markdown, /### 2\. User-role Messages — Recorded Text & Provenance/);
  assert.match(markdown, /Original request text/);
  assert.match(markdown, /Second modification text/);

  assert.match(markdown, /### 6\. Worker Trace Memory — MODEL-AUTHORED \(UNVERIFIED\)/);
  assert.match(markdown, /Ship the parser fix/);
  assert.match(markdown, /\[unresolved\] \(ref: evt_n1\)/);
  assert.match(markdown, /evt_rev/);

  assert.match(markdown, /### 7\. Workspace & Code Changes/);
  assert.match(markdown, /branch: main/);
  assert.match(markdown, /src\/index\.js/);

  assert.match(markdown, /### 8\. Actions & Events/);
  assert.match(markdown, /Mode: delta \(round 2\)/);
  assert.match(markdown, /tool: write/);

  assert.match(markdown, /### 9\. Previous Review/);
  assert.match(markdown, /verdict: changes_requested/);
  assert.match(markdown, /Missing edge case tests/);

  assert.match(markdown, /### 10\. Review Focus/);
  assert.match(markdown, /Check error handling and concurrency/);

  assert.match(markdown, /### 11\. Full Session Search Access/);
  assert.match(markdown, /review_context_search/);
  assert.match(markdown, /review_context_expand/);

  assert.match(markdown, /### 12\. Coverage & Gaps/);
  assert.match(markdown, /trace disabled in environment/);
});

test("buildReviewPrompt: integrates Context Pack and preserves Decision Protocol", () => {
  const pack = buildContextPack({
    reviewID: "rev_prompt_test",
    round: 1,
    userMessages: [{ messageID: "m1", content: "Build feature", isOriginal: true }],
  });

  const prompt = buildReviewPrompt({
    contextPack: pack,
    focus: "ignored when pack provided",
  });

  assert.match(prompt, /## Review Context Pack/);
  assert.match(prompt, /### 1\. Scope & Boundaries/);
  assert.match(prompt, /### 2\. User-role Messages — Recorded Text & Provenance/);
  assert.match(prompt, /Build feature/);
  assert.match(prompt, /### 11\. Full Session Search Access/);
  assert.match(prompt, /authoritative requirements/);
  assert.match(prompt, /unverified claim/i);
  assert.match(prompt, /needs_context only after you have attempted reasonable investigation/);
  assert.match(prompt, /REVIEW_VERDICT: \{"verdict":"looks_good"/);
  assert.match(prompt, /"verdict" MUST be exactly one of: "looks_good", "changes_requested", "needs_context"/);
});

test("reviewer: generates review using Context Pack end-to-end", async () => {
  const calls = [];
  const fakeClient = {
    generate: async (req) => {
      calls.push(req);
      return 'Reasoning about context pack...\nREVIEW_VERDICT: {"verdict":"looks_good","reason":"All criteria satisfied.","feedback":"Clean work."}';
    },
  };

  const reviewer = createReviewer({ model: "fixture/reviewer", reviewerClient: fakeClient });
  const pack = buildContextPack({
    reviewID: "rev_e2e_1",
    round: 1,
    userMessages: [{ messageID: "m1", content: "Create parser", isOriginal: true }],
  });

  const result = await reviewer.review({ contextPack: pack });

  assert.equal(calls.length, 1);
  assert.match(calls[0].prompt, /## Review Context Pack/);
  assert.match(calls[0].prompt, /Create parser/);

  assert.equal(result.verdict, "looks_good");
  assert.equal(result.reason, "All criteria satisfied.");
  assert.equal(result.feedback, "Clean work.");
  assert.equal(result.model, "fixture/reviewer");
});

// Verification: test inline review lifecycle and live timeline display
