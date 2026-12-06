import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import {
  createReviewScratchManager,
  createReviewScratchTools,
  validateScratchRelativePath,
  resolveScratchPath,
  ensureParentChain,
  buildSandboxInvocation,
  computeWorkspaceFingerprint,
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  SCRATCH_MARKER,
} from "../src/review-scratch.js";

async function makeEnv(t) {
  const base = await fs.mkdtemp(path.join(os.tmpdir(), "oir-scratch-"));
  const workspace = await fs.mkdtemp(path.join(os.tmpdir(), "oir-ws-"));
  t.after(async () => {
    await fs.rm(base, { recursive: true, force: true });
    await fs.rm(workspace, { recursive: true, force: true });
  });
  return { base, workspace };
}

async function makeGitWorkspace(t) {
  const base = await fs.mkdtemp(path.join(os.tmpdir(), "oir-scratch-"));
  const workspace = await fs.mkdtemp(path.join(os.tmpdir(), "oir-git-ws-"));
  execFileSync("git", ["init", "-b", "main", workspace]);
  execFileSync("git", ["-C", workspace, "config", "user.name", "Test Reviewer"]);
  execFileSync("git", ["-C", workspace, "config", "user.email", "reviewer@example.com"]);
  await fs.writeFile(path.join(workspace, "file.txt"), "hello workspace\n");
  execFileSync("git", ["-C", workspace, "add", "file.txt"]);
  execFileSync("git", ["-C", workspace, "commit", "-m", "initial commit"]);
  t.after(async () => {
    await fs.rm(base, { recursive: true, force: true });
    await fs.rm(workspace, { recursive: true, force: true });
  });
  return { base, workspace };
}

// ---------------------------------------------------------------------------
// Path security
// ---------------------------------------------------------------------------

test("scratch path validation rejects absolute, traversal and malformed paths", () => {
  for (const value of ["/etc/passwd", "../escape", "a/../../escape", "..", ".", "", "a//b", "a\\b", "a\u0000b"]) {
    assert.equal(validateScratchRelativePath(value).ok, false, JSON.stringify(value));
  }
  for (const value of ["probe.js", "fixtures/input.json", "build/a.c", "a/b/c/d.txt"]) {
    assert.equal(validateScratchRelativePath(value).ok, true, value);
  }
  assert.equal(validateScratchRelativePath("x".repeat(600)).ok, false);
});

test("resolveScratchPath keeps every resolved path inside the root", () => {
  const root = "/tmp/scratch-root";
  const inside = resolveScratchPath(root, "a/b.txt");
  assert.equal(inside.ok, true);
  assert.equal(inside.path, path.join(root, "a/b.txt"));
  assert.equal(resolveScratchPath(root, "../a/b.txt").ok, false);
  assert.equal(resolveScratchPath(root, "/a/b.txt").ok, false);
});

test("ensureParentChain refuses symlinked segments and final symlink targets", async (t) => {
  const { base, workspace } = await makeEnv(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_1", round: 1, workspaceDir: workspace,
  });
  await fs.symlink(workspace, path.join(context.root, "link-to-workspace"));
  const throughChain = await ensureParentChain(context.root, "link-to-workspace/pwned.txt");
  assert.equal(throughChain.ok, false);
  assert.match(throughChain.reason, /symlink/);
  await fs.symlink(path.join(workspace, "target.txt"), path.join(context.root, "target-link.txt"));
  const finalLink = await ensureParentChain(context.root, "target-link.txt");
  assert.equal(finalLink.ok, false);
  assert.match(finalLink.reason, /symlink/);
  assert.equal(await fs.readdir(workspace).then((entries) => entries.length), 0);
});

// ---------------------------------------------------------------------------
// Lifecycle, quotas, marker and cleanup
// ---------------------------------------------------------------------------

test("beginRound creates a marked per-round root, activeFor/endRound manage its life", async (t) => {
  const { base, workspace } = await makeEnv(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_a", round: 2, workspaceDir: workspace,
  });
  assert.equal(context.root, path.join(base, "rev_a", "ses_r", "round-2"));
  const marker = JSON.parse(await fs.readFile(path.join(context.root, SCRATCH_MARKER), "utf8"));
  assert.equal(marker.plugin, "opencode-inline-reviewer");
  assert.equal(marker.reviewID, "rev_a");
  assert.equal(marker.round, 2);
  assert.equal(manager.activeFor("ses_r").root, context.root);
  assert.equal(await manager.endRound("ses_r"), true);
  assert.equal(manager.activeFor("ses_r"), null);
  await assert.rejects(fs.access(context.root));
});

test("scratch write quota enforces file count and byte limits", async (t) => {
  const { base, workspace } = await makeEnv(t);
  const manager = createReviewScratchManager({
    scratchBase: base,
    limits: { maxFiles: 3, maxBytes: 64, maxFileBytes: 32 },
  });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_q", round: 1, workspaceDir: workspace,
  });
  assert.equal((await manager.writeFile(context, "a.txt", "1234")).ok, true);
  assert.equal((await manager.writeFile(context, "b.txt", "1234")).ok, true);
  assert.equal((await manager.writeFile(context, "c.txt", "1234")).ok, true);
  const tooMany = await manager.writeFile(context, "d.txt", "1");
  assert.equal(tooMany.ok, false);
  assert.match(tooMany.reason, /file-count quota/);
  const sameFileOverwrite = await manager.writeFile(context, "a.txt", "1234567890123456789012345678901234567890123456789012345678901234567890");
  assert.equal(sameFileOverwrite.ok, false);
  const tooBig = await manager.writeFile(context, "big.txt", "x".repeat(40));
  assert.equal(tooBig.ok, false);
  assert.match(tooBig.reason, /scratch limit/);
});

test("patch a file with the file count quota only counted once", async (t) => {
  const { base, workspace } = await makeEnv(t);
  const manager = createReviewScratchManager({ scratchBase: base, limits: { maxFiles: 1, maxBytes: 1024 } });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_q2", round: 1, workspaceDir: workspace,
  });
  assert.equal((await manager.writeFile(context, "a.txt", "one")).ok, true);
  assert.equal((await manager.writeFile(context, "a.txt", "two")).ok, true);
});

// ---------------------------------------------------------------------------
// Review scratch tools interface: SCRATCH_WRITE & SCRATCH_EDIT
// ---------------------------------------------------------------------------

test("SCRATCH_WRITE and SCRATCH_EDIT: reviewer tools enforce caller binding and modify scratch", async (t) => {
  const { base, workspace } = await makeEnv(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const tools = createReviewScratchTools({
    manager,
    isReviewerSession: (id) => id === "ses_rev_1",
  });

  // Non-reviewer session is refused
  const unauthorized = await tools.write.execute(
    { path: "probe.js", content: "console.log('hi');" },
    { sessionID: "ses_worker" },
  );
  assert.equal(unauthorized.metadata?.error, "refused");

  // Inactive round is refused
  const noRound = await tools.write.execute(
    { path: "probe.js", content: "console.log('hi');" },
    { sessionID: "ses_rev_1" },
  );
  assert.equal(noRound.metadata?.error, "refused");

  // Begin round: authorized reviewer can write
  await manager.beginRound({
    workerSessionID: "ses_worker",
    reviewerSessionID: "ses_rev_1",
    reviewID: "rev_tools",
    round: 1,
    workspaceDir: workspace,
  });

  const writeRes = await tools.write.execute(
    { path: "probe.js", content: "const val = 10;\nconsole.log(val);\n" },
    { sessionID: "ses_rev_1" },
  );
  assert.match(writeRes.content, /Wrote probe\.js/);
  assert.equal(writeRes.metadata.path, "probe.js");

  // Edit in scratch
  const editRes = await tools.edit.execute(
    { path: "probe.js", oldString: "const val = 10;", newString: "const val = 42;" },
    { sessionID: "ses_rev_1" },
  );
  assert.match(editRes.content, /Edited probe\.js/);
  assert.equal(editRes.metadata.replacements, 1);

  // Edit missing string is refused
  const editMissing = await tools.edit.execute(
    { path: "probe.js", oldString: "missing string", newString: "bar" },
    { sessionID: "ses_rev_1" },
  );
  assert.equal(editMissing.metadata?.error, "refused");
});

// ---------------------------------------------------------------------------
// Sandbox security matrix: Bubblewrap OS mount enforcement
// ---------------------------------------------------------------------------

test("SCRATCH_EXEC: runs commands in scratch with cleared environment and scratch redirection", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_exec", round: 1, workspaceDir: workspace,
  });

  await manager.writeFile(context, "test.sh", "echo 'hello from scratch' > output.txt && cat output.txt\n");
  const res = await manager.exec(context, { command: "bash test.sh" });
  assert.equal(res.ok, true);
  assert.equal(res.receipt.exitCode, 0);
  assert.match(res.receipt.stdoutTail, /hello from scratch/);
  assert.equal(res.receipt.sandbox.runtime, "bubblewrap");
  assert.equal(res.receipt.sandbox.workspaceMode, "ro");
  assert.equal(res.receipt.sandbox.scratchMode, "rw");
});

test("PYTHON_ESCAPE_BLOCKED: python write to workspace fails with EROFS (Read-only file system)", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_py", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'python3 -c "import os; open(os.environ[\'WORKSPACE\'] + \'/pwn.txt\', \'w\').write(\'bad\')"',
  });
  assert.equal(res.ok, true);
  assert.notEqual(res.receipt.exitCode, 0);
  assert.match(res.receipt.stderrTail, /Read-only file system|Errno 30/);
  await assert.rejects(fs.access(path.join(workspace, "pwn.txt")));
});

test("NODE_ESCAPE_BLOCKED: node write to workspace fails with EROFS", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_node", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'node -e "require(\'fs\').writeFileSync(process.env.WORKSPACE + \'/pwn.txt\', \'bad\')"',
  });
  assert.equal(res.ok, true);
  assert.notEqual(res.receipt.exitCode, 0);
  assert.match(res.receipt.stderrTail, /EROFS: read-only file system/);
  await assert.rejects(fs.access(path.join(workspace, "pwn.txt")));
});

test("SHELL_ESCAPE_BLOCKED: shell redirection write to workspace fails with Read-only file system", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_sh", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'echo "bad data" > "$WORKSPACE/pwn.txt"',
  });
  assert.equal(res.ok, true);
  assert.notEqual(res.receipt.exitCode, 0);
  assert.match(res.receipt.stderrTail, /Read-only file system/);
  await assert.rejects(fs.access(path.join(workspace, "pwn.txt")));
});

test("SYMLINK_ESCAPE_BLOCKED: writing through a symlink to workspace fails with Read-only file system", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_symlink", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'ln -s "$WORKSPACE/file.txt" symlink_to_ws && echo "overwritten" > symlink_to_ws',
  });
  assert.equal(res.ok, true);
  assert.notEqual(res.receipt.exitCode, 0);
  assert.match(res.receipt.stderrTail, /Read-only file system/);

  // Original file untouched
  const content = await fs.readFile(path.join(workspace, "file.txt"), "utf8");
  assert.equal(content, "hello workspace\n");
});

test("HARDLINK_ESCAPE_BLOCKED: creating a hardlink from workspace across mount boundary fails with EXDEV", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_hardlink", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'ln "$WORKSPACE/file.txt" hardlink_attempt',
  });
  assert.equal(res.ok, true);
  assert.notEqual(res.receipt.exitCode, 0);
  assert.match(res.receipt.stderrTail, /Invalid cross-device link/);
});

test("FD_ESCAPE_BLOCKED: no leaked host file descriptors exist and /proc/self/fd has only standard descriptors", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_fd", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'python3 -c "import os; print(sorted([int(x) for x in os.listdir(\'/proc/self/fd\')]))"',
  });
  assert.equal(res.ok, true);
  assert.equal(res.receipt.exitCode, 0);
  // Standard FDs: 0 (stdin), 1 (stdout), 2 (stderr), 3 (listdir descriptor)
  assert.equal(res.receipt.stdoutTail.trim(), "[0, 1, 2, 3]");
});

test("READONLY_GIT and WORKSPACE_MUTATION_ZERO: git status and diff work without modifying workspace", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w", reviewerSessionID: "ses_r", reviewID: "rev_git", round: 1, workspaceDir: workspace,
  });

  const res = await manager.exec(context, {
    command: 'git -C "$WORKSPACE" status --porcelain && git -C "$WORKSPACE" log -n 1 --oneline',
  });
  assert.equal(res.ok, true);
  assert.equal(res.receipt.exitCode, 0);
  assert.match(res.receipt.stdoutTail, /initial commit/);
  assert.equal(res.receipt.workspaceFingerprint.unchanged, true);
  assert.equal(res.receipt.workspaceFingerprint.before.sha256, res.receipt.workspaceFingerprint.after.sha256);
});

test("BLIND_REPRO_E2E: Reviewer isolates reproduction probe in scratch, refutes false worker claim, workspace unmutated", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);

  // Setup worker code in workspace: a function with a bug on negative numbers
  const mathLib = `export function addPositive(a, b) {
  if (a < 0 || b < 0) {
    throw new RangeError("negative numbers are rejected");
  }
  return a + b;
}
`;
  await fs.writeFile(path.join(workspace, "math.mjs"), mathLib, "utf8");
  execFileSync("git", ["-C", workspace, "add", "math.mjs"]);
  execFileSync("git", ["-C", workspace, "commit", "-m", "add math.mjs"]);

  const manager = createReviewScratchManager({ scratchBase: base });
  const tools = createReviewScratchTools({
    manager,
    isReviewerSession: (id) => id === "ses_rev_blind",
  });

  await manager.beginRound({
    workerSessionID: "ses_worker",
    reviewerSessionID: "ses_rev_blind",
    reviewID: "rev_blind_e2e",
    round: 1,
    workspaceDir: workspace,
  });

  // Reviewer writes probe into scratch
  const probeCode = `const { addPositive } = await import(process.env.WORKSPACE + "/math.mjs");
try {
  const res = addPositive(-5, 10);
  console.log("SUCCESS: " + res);
} catch (err) {
  console.error("REPRODUCED_FAILURE: " + err.message);
  process.exit(1);
}
`;
  const writeRes = await tools.write.execute(
    { path: "repro_probe.mjs", content: probeCode },
    { sessionID: "ses_rev_blind" },
  );
  assert.equal(writeRes.metadata.path, "repro_probe.mjs");

  // Reviewer runs reproduction probe in scratch
  const execRes = await tools.exec.execute(
    { command: "node repro_probe.mjs" },
    { sessionID: "ses_rev_blind" },
  );
  assert.equal(execRes.metadata.exitCode, 1);
  assert.match(execRes.content, /REPRODUCED_FAILURE: negative numbers are rejected/);
  assert.equal(execRes.metadata.workspaceFingerprint.unchanged, true);

  // Original workspace file is verified unmodified
  const onDisk = await fs.readFile(path.join(workspace, "math.mjs"), "utf8");
  assert.equal(onDisk, mathLib);

  // Cleanup round
  await manager.endRound("ses_rev_blind");
});

test("GENERIC_SHELL_OS_READONLY: investigation lane runs read-only git, pipelines and loops in workspace", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const mathLib = `export function add(a, b) { return a + b; }\n`;
  await fs.writeFile(path.join(workspace, "math.mjs"), mathLib, "utf8");
  execFileSync("git", ["-C", workspace, "add", "math.mjs"]);
  execFileSync("git", ["-C", workspace, "commit", "-m", "add math.mjs"]);

  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w",
    reviewerSessionID: "ses_rev_inv",
    reviewID: "rev_inv_1",
    round: 1,
    workspaceDir: workspace,
  });

  // 1. git grep in workspace
  const grepRes = await manager.execWorkspace(context, { command: "git grep -n add math.mjs" });
  assert.equal(grepRes.ok, true);
  assert.equal(grepRes.receipt.exitCode, 0);
  assert.match(grepRes.receipt.stdoutTail, /math\.mjs:1:export function add/);
  assert.equal(grepRes.receipt.sandbox.lane, "investigation");
  assert.equal(grepRes.receipt.sandbox.workspaceMode, "ro");

  // 2. pipeline
  const pipeRes = await manager.execWorkspace(context, { command: "git ls-files | grep math" });
  assert.equal(pipeRes.ok, true);
  assert.equal(pipeRes.receipt.exitCode, 0);
  assert.match(pipeRes.receipt.stdoutTail, /math\.mjs/);

  // 3. while loop with process substitution
  const loopRes = await manager.execWorkspace(context, {
    command: 'while IFS= read -r f; do echo "FOUND: $f"; done < <(git ls-files)',
  });
  assert.equal(loopRes.ok, true);
  assert.equal(loopRes.receipt.exitCode, 0);
  assert.match(loopRes.receipt.stdoutTail, /FOUND: math\.mjs/);

  // 4. awk inspection
  const awkRes = await manager.execWorkspace(context, { command: "awk '{print $1}' math.mjs" });
  assert.equal(awkRes.ok, true);
  assert.equal(awkRes.receipt.exitCode, 0);
  assert.match(awkRes.receipt.stdoutTail, /export/);

  // Verify workspace fingerprint is unchanged
  assert.equal(awkRes.receipt.workspaceFingerprint.unchanged, true);

  await manager.endRound("ses_rev_inv");
});

test("GENERIC_SHELL_MUTATION_BLOCKED: shell, node and python writes in investigation lane fail with EROFS", async (t) => {
  const { base, workspace } = await makeGitWorkspace(t);
  const manager = createReviewScratchManager({ scratchBase: base });
  const context = await manager.beginRound({
    workerSessionID: "ses_w",
    reviewerSessionID: "ses_rev_inv_write",
    reviewID: "rev_inv_write_1",
    round: 1,
    workspaceDir: workspace,
  });

  // 1. Shell redirection write in workspace -> EROFS
  const shRes = await manager.execWorkspace(context, { command: 'echo "bad data" > pwn_sh.txt' });
  assert.equal(shRes.ok, true);
  assert.notEqual(shRes.receipt.exitCode, 0);
  assert.match(shRes.receipt.stderrTail, /Read-only file system/);
  await assert.rejects(fs.access(path.join(workspace, "pwn_sh.txt")));

  // 2. Shell append redirection in workspace -> EROFS
  const appRes = await manager.execWorkspace(context, { command: 'echo "append data" >> pwn_app.txt' });
  assert.equal(appRes.ok, true);
  assert.notEqual(appRes.receipt.exitCode, 0);
  assert.match(appRes.receipt.stderrTail, /Read-only file system/);
  await assert.rejects(fs.access(path.join(workspace, "pwn_app.txt")));

  // 3. Node write in workspace -> EROFS
  const nodeRes = await manager.execWorkspace(context, {
    command: 'node -e "require(\'fs\').writeFileSync(\'pwn_node.txt\', \'bad\')"',
  });
  assert.equal(nodeRes.ok, true);
  assert.notEqual(nodeRes.receipt.exitCode, 0);
  assert.match(nodeRes.receipt.stderrTail, /EROFS: read-only file system/);
  await assert.rejects(fs.access(path.join(workspace, "pwn_node.txt")));

  // 4. Python write in workspace -> EROFS
  const pyRes = await manager.execWorkspace(context, {
    command: 'python3 -c "open(\'pwn_py.txt\', \'w\').write(\'bad\')"',
  });
  assert.equal(pyRes.ok, true);
  assert.notEqual(pyRes.receipt.exitCode, 0);
  assert.match(pyRes.receipt.stderrTail, /Read-only file system|Errno 30/);
  await assert.rejects(fs.access(path.join(workspace, "pwn_py.txt")));

  // 5. Verification: workspace remains completely unchanged
  assert.equal(pyRes.receipt.workspaceFingerprint.unchanged, true);

  await manager.endRound("ses_rev_inv_write");
});


