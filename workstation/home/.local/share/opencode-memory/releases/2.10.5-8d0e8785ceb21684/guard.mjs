// Test isolation, fail-closed (M3 handover incident: a test opened the user's live memory.db through a default path and wrote
// reflections into it). Under a test run nothing may open for writing anything in the live memory's folders: the database (and so
// its -wal/-shm), the status file, the profile cards, the tombstone key, nor the user's OpenCode configuration.
//
// A test run is MEMORY_TEST_GUARD=1 (the bunfig.toml preload) or NODE_ENV=test (bun test sets it even without the preload, e.g.
// when run from another folder); MEMORY_TEST_GUARD=0 turns it off explicitly. The live service sets neither, so production paths
// are never blocked. Paths are compared after resolving "..", symbolic links (of the file or any folder above it) and both the
// $HOME home and the account's own home from the password database, so a fake HOME, an alias or a link does not get round it.

import { lstatSync, readlinkSync, readFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"

export function testGuardOn(env = process.env) {
  if (env.MEMORY_TEST_GUARD === "0") return false
  return env.MEMORY_TEST_GUARD === "1" || env.NODE_ENV === "test"
}

/** The homes to protect: $HOME's, and the account's own from the password database (Bun's os.userInfo() follows $HOME too). */
const homes = () => {
  const out = new Set([os.homedir()])
  try {
    const uid = process.getuid?.()
    const row = readFileSync("/etc/passwd", "utf8").split("\n").find((l) => l.split(":")[2] === String(uid))
    if (row) out.add(row.split(":")[5])
  } catch {}
  return [...out].filter(Boolean)
}

/** The live folders no test may write into. */
export function protectedRoots() {
  const roots = []
  for (const h of homes()) {
    roots.push(path.join(h, ".local/share/opencode-memory"), path.join(h, ".local/state/opencode-memory"), path.join(h, ".config/opencode"))
  }
  // Their real locations too (a home or a folder reached through a link).
  return [...new Set(roots.flatMap((r) => [r, real(r)]))]
}

/** The real path of p, resolved one component at a time: "..", and every symbolic link on the way (a dangling one too). */
export function real(p, depth = 0) {
  const parts = path.resolve(String(p)).split(path.sep).filter(Boolean)
  let cur = path.sep
  for (let i = 0; i < parts.length; i++) {
    const next = path.join(cur, parts[i])
    let st = null
    try {
      st = lstatSync(next)
    } catch {}
    if (st?.isSymbolicLink() && depth < 40) {
      cur = real(path.resolve(cur, readlinkSync(next)), depth + 1)
    } else {
      cur = next
    }
  }
  return cur
}

/** Whether file is in a live folder (after resolving it). */
export function isLivePath(file) {
  const target = real(file)
  return protectedRoots().some((root) => target === root || target.startsWith(root + path.sep))
}

/** Throws LIVE_DB_IN_TEST when a test run would open `file` for writing in a live folder. */
export function assertWritableInTest(file, what = "file") {
  if (!testGuardOn() || file == null || file === ":memory:") return
  if (isLivePath(file)) {
    throw Object.assign(new Error(`test guard: refusing to open the live ${what} ${file} (${real(file)})`), { code: "LIVE_DB_IN_TEST" })
  }
}
