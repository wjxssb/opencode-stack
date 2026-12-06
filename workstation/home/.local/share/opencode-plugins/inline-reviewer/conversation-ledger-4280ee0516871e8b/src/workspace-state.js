// Reviewer v3: the identity of the code a verdict vouches for.
//
// In a git workspace it is the tree of the working directory as it stands: every tracked file with its current
// content, every untracked file git does not ignore, nothing that was deleted. Two states with the same files and
// contents have the same tree whatever HEAD is, so committing exactly what was reviewed does not make the review
// stale, and any other edit does.
//
// The tree is computed without touching the repository: a copy of the index (so unchanged files are not hashed again)
// and a throwaway object directory that only borrows the repository's objects.
//
// Outside git the identity is the fingerprint of Core's change list for the session (change-capture.js). With neither
// the state is "unbound": nothing can later show that the code is what was reviewed.

import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);
const sha = (text) => createHash("sha256").update(text).digest("hex");
const QUIET = ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "gc.auto=0", "-c", "core.hooksPath=/dev/null"];

/** {available: true, tree, head} or {available: false, reason}. Never writes into the repository. */
export async function worktreeTree(directory, { timeoutMs = 30_000 } = {}) {
  if (typeof directory !== "string" || !directory) return { available: false, reason: "no directory" };
  let tmp = null;
  try {
    const git = async (args, env = {}) => (await exec("git", ["-C", directory, ...QUIET, ...args],
      { encoding: "utf8", timeout: timeoutMs, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, GIT_OPTIONAL_LOCKS: "0", ...env } })).stdout.trim();
    const root = await git(["rev-parse", "--show-toplevel"]);
    const [index, common] = (await git(["rev-parse", "--path-format=absolute", "--git-path", "index", "--git-common-dir"])).split("\n");
    let head = null;
    try { head = await git(["rev-parse", "--verify", "--quiet", "HEAD"]); } catch { head = null; }
    tmp = await fs.mkdtemp(path.join(os.tmpdir(), "review-state-"));
    await fs.mkdir(path.join(tmp, "objects"), { recursive: true });
    try { await fs.copyFile(index, path.join(tmp, "index")); } catch { /* a repository without an index yet */ }
    const env = { GIT_INDEX_FILE: path.join(tmp, "index"), GIT_OBJECT_DIRECTORY: path.join(tmp, "objects"), GIT_ALTERNATE_OBJECT_DIRECTORIES: path.join(common, "objects") };
    await exec("git", ["-C", root, ...QUIET, "add", "-A", "--", "."], { timeout: timeoutMs, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, GIT_OPTIONAL_LOCKS: "0", ...env } });
    const tree = (await exec("git", ["-C", root, ...QUIET, "write-tree"], { encoding: "utf8", timeout: timeoutMs, env: { ...process.env, GIT_OPTIONAL_LOCKS: "0", ...env } })).stdout.trim();
    if (!/^[0-9a-f]{40,64}$/.test(tree)) return { available: false, reason: "git gave no tree" };
    return { available: true, tree, head };
  } catch (error) {
    return { available: false, reason: String(error?.code ?? error?.message ?? "git failed").slice(0, 120) };
  } finally {
    if (tmp) await fs.rm(tmp, { recursive: true, force: true }).catch(() => {});
  }
}

/**
 * The state of a workspace now.
 * @param {object} input
 * @param {string} input.directory
 * @param {string|null} [input.changes] the fingerprint of Core's change list, for a workspace that is not git
 * @returns {Promise<{kind: "git"|"changes"|"unbound", id: string|null, head?: string|null, tree?: string, reason?: string}>}
 */
export async function codeState({ directory, changes = null, tree = worktreeTree } = {}) {
  const git = await tree(directory);
  if (git.available) return { kind: "git", tree: git.tree, head: git.head ?? null, id: sha(`tree\n${git.tree}`) };
  if (typeof changes === "string" && changes) return { kind: "changes", fingerprint: changes, id: sha(`changes\n${changes}`) };
  return { kind: "unbound", id: null, reason: git.reason };
}
