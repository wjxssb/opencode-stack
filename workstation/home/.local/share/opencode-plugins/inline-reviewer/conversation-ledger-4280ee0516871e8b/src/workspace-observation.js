// An attempt-local change witness complements endpoint hashes. It is neither
// an immutable snapshot nor an execution attestation. Any observed mutation,
// watcher failure, or lost epoch prevents this attempt from claiming freshness.
import { watch } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
const exec = promisify(execFile);
const active = new Map();

export function workspaceObservationStatus(id) {
  return active.get(id)?.status() ?? { available: false, reason: "workspace observation epoch unavailable" };
}

export async function observeWorkspace(directory, { maxDirectories = 2048, watcherFactory = watch } = {}) {
  const id = randomUUID();
  let root = path.resolve(directory);
  const watchers = [];
  const directories = new Set();
  let available = true, reason, events = 0, closed = false;
  const status = () => ({ id, available: available && !closed, events, changed: events > 0,
    directories: watchers.length, ...(reason ? { reason } : {}),
    guarantee: "change witness plus endpoint hashes; not an atomic snapshot or command attestation" });
  const close = () => {
    if (closed) return;
    closed = true;
    for (const watcher of watchers) watcher.close();
    active.delete(id);
  };
  const fail = error => { available = false; reason = String(error?.code ?? error?.message ?? error).slice(0, 256); };
  const add = (dir, git = false) => {
    if (directories.has(dir)) return;
    if (directories.size >= maxDirectories) throw Error("workspace observation directory budget exceeded");
    directories.add(dir);
    const watcher = watcherFactory(dir, { persistent: false }, (_event, filename) => {
      // A lock's publication, rather than its temporary creation, changes Git
      // state. Read-only git commands can create temporary index locks.
      if (git && filename && String(filename).endsWith(".lock")) return;
      events = Math.min(Number.MAX_SAFE_INTEGER, events + 1);
    });
    watcher.on("error", fail);
    watchers.push(watcher);
  };
  try {
    // Match the checkpoint/diff scope even when the session starts in a subdirectory.
    // A change followed by a restore outside that subdirectory must still invalidate the review.
    root = path.resolve((await exec("git", ["-C", root, "rev-parse", "--show-toplevel"], {
      timeout: 5000, maxBuffer: 1024 * 1024, env: { ...process.env, GIT_OPTIONAL_LOCKS: "0" },
    })).stdout.trim());
    // Install root first so newly created/renamed directories cannot disappear
    // unnoticed while the bounded set of existing directories is enumerated.
    add(root);
    const git = async args => (await exec("git", ["-C", root, ...args], {
      timeout: 5000, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, GIT_OPTIONAL_LOCKS: "0" },
    })).stdout;
    const names = (await git(["ls-files", "--cached", "--others", "--exclude-standard", "-z"])).split("\0").filter(Boolean);
    for (const name of names) {
      let parent = path.dirname(path.resolve(root, name));
      while (parent !== root) {
        if (!parent.startsWith(root + path.sep)) throw Error("workspace observation path escaped root");
        add(parent);
        parent = path.dirname(parent);
      }
    }
    const gitDirs = new Set(await Promise.all(["--absolute-git-dir", "--git-common-dir"].map(async flag => path.resolve(root, (await git(["rev-parse", flag])).trim()))));
    for (const dir of gitDirs) {
      add(dir, true);
      const refs = [path.join(dir, "refs")];
      while (refs.length) {
        const current = refs.pop();
        let entries;
        try { entries = await fs.readdir(current, { withFileTypes: true }); }
        catch (error) { if (error.code === "ENOENT") continue; throw error; }
        add(current, true);
        for (const entry of entries) if (entry.isDirectory()) refs.push(path.join(current, entry.name));
      }
    }
  } catch (error) { fail(error); }
  const observer = { id, status, close, async finish() {
    // Allow already queued native notifications to reach this event loop.
    await new Promise(resolve => setTimeout(resolve, 25));
    const result = status(); close(); return result;
  } };
  active.set(id, observer);
  return observer;
}
