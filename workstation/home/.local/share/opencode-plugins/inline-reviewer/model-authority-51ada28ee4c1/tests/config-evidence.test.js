import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { collectChangeEvidence, formatContextPackPrompt } from "../src/context-pack.js";

test("tracked env diffs and unparsed headers never enter the Review pack", async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "review-config-evidence-"));
  try {
    const sentinel = "FAKE_SECRET_SHOULD_NOT_APPEAR_IN_RESULT";
    const diff = [
      `diff --git a/gptr.env b/gptr.env\n--- a/gptr.env\n+++ b/gptr.env\n@@ -1 +1 @@\n-API_KEY=old\n+API_KEY=${sentinel}\n`,
      `diff --git a/app.env.example b/app.env.example\n@@ -1 +1 @@\n+PASSWORD=${sentinel}\n`,
      `diff --git invalid header\n+${sentinel}\n`,
      "diff --git a/main.js b/main.js\n--- a/main.js\n+++ b/main.js\n@@ -1 +1 @@\n+export const port = 8080;\n",
    ].join("");
    const result = await collectChangeEvidence({ directory,
      gitState: { isGit: true, stagedFiles: ["gptr.env", "app.env.example", "main.js"], unstagedFiles: [], untrackedFiles: [] },
      runner: async args => args.includes("--cached") ? diff : "",
    });
    assert.ok(result);
    assert.equal(JSON.stringify(result).includes(sentinel), false);
    const protectedEntries = result.files.filter(file => file.sensitive);
    assert.equal(protectedEntries.length, 3);
    for (const entry of protectedEntries) {
      assert.equal(entry.inline, null);
      assert.equal(entry.expand, undefined);
      assert.equal(entry.sha256, undefined);
    }
    assert.match(result.files.find(file => file.path === "main.js").inline, /port = 8080/);
    const prompt = formatContextPackPrompt({ changeEvidence: result });
    assert.equal(prompt.includes(sentinel), false);
    assert.equal(prompt.includes("sha256: undefined"), false);
    assert.equal(prompt.includes("no expansion path recorded"), false);
    assert.match(prompt, /sensitive content NOT REVIEWED/);
    assert.match(prompt, /do not bypass the guard/);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test("untracked app.env files are withheld before opening", async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "review-config-evidence-"));
  try {
    const result = await collectChangeEvidence({ directory,
      gitState: { isGit: true, stagedFiles: [], unstagedFiles: [], untrackedFiles: ["app.env", "app.env.example"] },
      runner: async () => "",
    });
    assert.ok(result);
    assert.equal(result.untracked.every(file => file.sensitive === true), true);
    assert.equal(result.untracked.length, 2);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});
