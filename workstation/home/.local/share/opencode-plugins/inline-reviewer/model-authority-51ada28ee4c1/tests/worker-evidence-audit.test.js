import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";

const root = process.env.REVIEW_TEST_ROOT ?? path.resolve(import.meta.dirname, "..");
const { collectGitState, collectChangeEvidence, buildContextPack, formatContextPackPrompt } =
  await import(pathToFileURL(path.join(root, "src/context-pack.js")));

async function fixture(t) {
  const base = await fs.mkdtemp(path.join(os.tmpdir(), "worker-evidence-audit-"));
  t.after(() => fs.rm(base, { recursive: true, force: true }));
  const directory = path.join(base, "repo");
  await fs.mkdir(directory);
  const git = (...args) => execFileSync("git", ["-C", directory, ...args], { stdio: "pipe" });
  git("init", "-q");
  await fs.writeFile(path.join(directory, "tracked.txt"), "before\n");
  git("add", ".");
  git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture");
  const evidence = async () => {
    const gitState = await collectGitState(directory);
    return { gitState, evidence: await collectChangeEvidence({ directory, gitState }) };
  };
  return { base, directory, git, evidence };
}

test("git evidence preserves spaces, Unicode, newlines, quotes and surrounding whitespace in file names", async t => {
  const f = await fixture(t);
  const names = ["has space.txt", "中文.txt", "line\nbreak.txt", 'say"hi.txt', " leading and trailing ", "a b", "quote\\path.txt"];
  for (const name of names) await fs.writeFile(path.join(f.directory, name), "before\n");
  f.git("add", ".");
  f.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "names");
  for (const name of names) await fs.writeFile(path.join(f.directory, name), "after\n");
  await fs.writeFile(path.join(f.directory, "new\n中文.txt"), "new file\n");
  const { gitState, evidence } = await f.evidence();
  assert.deepEqual(new Set(gitState.unstagedFiles), new Set(names));
  assert.deepEqual(gitState.untrackedFiles, ["new\n中文.txt"]);
  assert.deepEqual(new Set(evidence.files.map(file => file.path)), new Set(names));
  for (const file of evidence.files) assert.match(file.inline, /\+after/);
  assert.equal(evidence.untracked[0].inlineContent, "new file\n");
});

test("untracked symlinks are recorded as links without reading target contents", async t => {
  const f = await fixture(t);
  const secret = "ONLY_FAKE_CREDENTIAL=fixture-do-not-forward\n";
  await fs.writeFile(path.join(f.base, ".env"), secret);
  await fs.symlink(path.join(f.base, ".env"), path.join(f.directory, "ordinary.txt"));
  const { gitState, evidence } = await f.evidence();
  assert.equal(evidence.untracked[0].symlink, true);
  assert.equal(evidence.untracked[0].inlineContent, undefined);
  assert.equal(evidence.untracked[0].sha256, undefined);
  assert.ok(!JSON.stringify(evidence).includes(secret.trim()));
  const pack = buildContextPack({ gitState, changeEvidence: evidence });
  assert.ok(pack.coverageGaps.some(gap => /symlink/.test(gap)));
  assert.match(formatContextPackPrompt(pack), /SYMLINK/);
});

test("untracked paths through a symlink directory or outside the workspace never read targets", async t => {
  const f = await fixture(t);
  await fs.writeFile(path.join(f.base, "private.txt"), "ONLY_FAKE_PRIVATE=fixture\n");
  await fs.symlink(f.base, path.join(f.directory, "alias"));
  const gitState = await collectGitState(f.directory);
  gitState.untrackedFiles = ["alias/private.txt", "../private.txt", path.join(f.base, "private.txt")];
  const evidence = await collectChangeEvidence({ directory: f.directory, gitState });
  assert.equal(evidence.untracked.length, 3);
  assert.ok(evidence.untracked.every(file => file.error === "unsafe-path"));
  assert.ok(!JSON.stringify(evidence).includes("ONLY_FAKE_PRIVATE"));
  const pack = buildContextPack({ gitState, changeEvidence: evidence });
  assert.ok(pack.coverageGaps.some(gap => /outside|symlink/.test(gap)));
});

test("untracked SHA-256 covers exact bytes, including invalid UTF-8", async t => {
  const f = await fixture(t);
  const bytes = Buffer.from([0xff, 0xfe, 0x00, 0x61]);
  await fs.writeFile(path.join(f.directory, "bytes.bin"), bytes);
  const { evidence } = await f.evidence();
  const file = evidence.untracked[0];
  assert.equal(file.sha256, createHash("sha256").update(bytes).digest("hex"));
  assert.equal(file.complete, true);
  assert.equal(file.inlineContent, undefined);
});

test("untracked count limits declare the full count and omitted files as a coverage gap", async t => {
  const f = await fixture(t);
  await Promise.all(Array.from({ length: 65 }, (_, i) => fs.writeFile(path.join(f.directory, `new-${i}.txt`), "x")));
  const { gitState, evidence } = await f.evidence();
  assert.equal(evidence.untracked.length, 64);
  assert.equal(evidence.untrackedTotal, 65);
  assert.equal(evidence.untrackedOmitted, 1);
  const pack = buildContextPack({ gitState, changeEvidence: evidence });
  assert.ok(pack.coverageGaps.some(gap => /1 untracked file/.test(gap)));
});

test("partial diff failure stays an explicit gap and never claims there are no diffs", async t => {
  const f = await fixture(t);
  const gitState = { isGit: true, head: "fixture", stagedFiles: ["tracked.txt"], unstagedFiles: [], untrackedFiles: [] };
  const evidence = await collectChangeEvidence({ directory: f.directory, gitState,
    runner: async args => { if (args.includes("--cached")) throw new Error("fixture staged collection failure"); return ""; } });
  assert.equal(evidence.stagedAvailable, false);
  const pack = buildContextPack({ gitState, changeEvidence: evidence });
  assert.ok(pack.coverageGaps.some(gap => /staged diff.*unavailable/.test(gap)));
  assert.doesNotMatch(formatContextPackPrompt(pack), /No staged or unstaged diffs exist/);
});

test("unrecognized diff headers withhold bytes and hashes with an explicit coverage gap", async t => {
  const f = await fixture(t);
  const gitState = { isGit: true, head: "fixture", stagedFiles: [], unstagedFiles: ["tracked.txt"], untrackedFiles: [] };
  const diff = "diff --git malformed-header\n--- a/tracked.txt\n+++ b/tracked.txt\n@@ -1 +1 @@\n-before\n+after\n";
  const evidence = await collectChangeEvidence({ directory: f.directory, gitState,
    runner: async args => args.includes("--cached") ? "" : diff });
  assert.equal(evidence.files.length, 1);
  assert.equal(evidence.files[0].sha256, undefined);
  assert.equal(evidence.files[0].inline, null);
  assert.equal(evidence.files[0].expand, undefined);
  assert.equal(evidence.files[0].sensitive, true);
  const pack = buildContextPack({ gitState, changeEvidence: evidence });
  assert.ok(pack.coverageGaps.some(gap => /diff.*path.*unparsed/.test(gap)));
  assert.doesNotMatch(formatContextPackPrompt(pack), /No staged or unstaged diffs exist/);
  assert.match(formatContextPackPrompt(pack), /sensitive content NOT REVIEWED/);
  assert.doesNotMatch(formatContextPackPrompt(pack), /malformed-header|\+after/);
});

test("per-file diff pins retain exact newlines and expansion quotes literal shell/pathspec characters", async t => {
  const f = await fixture(t);
  const names = ["a.txt", "literal'$(printf BAD)[*].txt", "中文.txt"];
  for (const name of names) await fs.writeFile(path.join(f.directory, name), "before\n");
  f.git("add", ".");
  f.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "pins");
  for (const name of names) await fs.writeFile(path.join(f.directory, name), "after\n".repeat(2000));
  f.git("config", "core.quotePath", "false");
  f.git("config", "diff.noprefix", "true");
  const { evidence } = await f.evidence();
  assert.deepEqual(new Set(evidence.files.map(file => file.path)), new Set(names));
  for (const file of evidence.files) {
    assert.equal(typeof file.expand, "string");
    const bytes = execFileSync("sh", ["-c", file.expand], { stdio: "pipe" });
    assert.equal(file.sha256, createHash("sha256").update(bytes).digest("hex"));
  }
});

test("rename evidence includes deletion and addition rather than losing differing header paths", async t => {
  const f = await fixture(t);
  f.git("mv", "tracked.txt", "renamed with space.txt");
  const { gitState, evidence } = await f.evidence();
  assert.deepEqual(new Set(gitState.stagedFiles), new Set(["tracked.txt", "renamed with space.txt"]));
  assert.deepEqual(new Set(evidence.files.map(file => file.path)), new Set(gitState.stagedFiles));
  assert.ok(evidence.files.every(file => typeof file.inline === "string"));
});
