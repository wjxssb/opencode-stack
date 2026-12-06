// Removal of the git worktrees the kernel made for isolated workers (kernel_spawn
// isolation=worktree). Nothing unique may be lost: a worktree is removed only when git
// shows no uncommitted or untracked file and no commit that no other branch or remote
// holds, unless the lead explicitly discards. A state git cannot report is never taken
// as clean. Mirrors Claude Code 2.1.283 (ExitWorktree remove + discard_changes,
// reapJobWorktreeIfSafe): only worktrees it created, never one a live worker uses.
import { execFile } from "node:child_process"
import { statSync } from "node:fs"
import { basename } from "node:path"

export type Git = (dir: string, args: string[]) => Promise<string>

/** Read-only git in `dir`, bounded. */
export const git: Git = (dir, args) =>
  new Promise((resolve, reject) =>
    execFile("git", ["-C", dir, ...args], { timeout: 10_000, maxBuffer: 4 * 1024 * 1024 }, (err, stdout) => (err ? reject(err) : resolve(String(stdout)))),
  )

export interface WorktreeState {
  /** Uncommitted changes, untracked files included (ignored files are not counted). */
  changedFiles: number
  /** Commits on the worktree's HEAD that no other local branch or remote-tracking ref contains. */
  commits: number
}

/** null: git could not tell (not a worktree, git failed) — callers treat that as not clean. */
export async function inspectWorktree(dir: string, run: Git = git): Promise<WorktreeState | null> {
  try {
    const status = await run(dir, ["status", "--porcelain", "--untracked-files=all"])
    const changedFiles = status.split("\n").filter((l) => l.trim()).length
    const own = (await run(dir, ["symbolic-ref", "-q", "--short", "HEAD"]).catch(() => "")).trim()
    // Commits only this worktree's own branch (or detached HEAD) reaches.
    const commits = Number((await run(dir, ["rev-list", "--count", "HEAD", "--not", ...(own ? [`--exclude=${own}`] : []), "--branches", "--remotes"])).trim())
    if (!Number.isSafeInteger(commits)) return null
    return { changedFiles, commits }
  } catch {
    return null
  }
}

export function describeState(s: WorktreeState) {
  const parts: string[] = []
  if (s.changedFiles > 0) parts.push(`${s.changedFiles} uncommitted file${s.changedFiles === 1 ? "" : "s"}`)
  if (s.commits > 0) parts.push(`${s.commits} commit${s.commits === 1 ? "" : "s"} no other branch holds`)
  return parts.join(" and ")
}

/** The name kernel_spawn gives an actor's worktree (the creation marker). */
export const worktreeName = (actor: string) => `cwk-${actor.replace(/[^A-Za-z0-9_-]/g, "-")}`

/** Only a worktree the kernel made for this actor: recorded isolation, directory, and name all agree. */
export function isKernelWorktree(row: { id: string; isolation?: string | null; runtimeRef?: Record<string, string> } | null, dir: string) {
  return !!row && row.isolation === "worktree" && row.runtimeRef?.directory === dir && basename(dir) === worktreeName(row.id)
}

export function mtimeMs(dir: string): number | null {
  try {
    return statSync(dir).mtimeMs
  } catch {
    return null
  }
}
