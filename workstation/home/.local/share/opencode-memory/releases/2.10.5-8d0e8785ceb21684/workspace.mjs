// Universal Element Graph, L1: the workspace as it is on this machine, read from the things that decide it: git (repositories,
// worktrees, branches, HEAD, uncommitted changes), release folders (the commit each was built from, in its own manifest), the
// `current` links and the OpenCode config that say which release is deployed, and the processes that run from them. Each tree
// can hold several roles at once (a worktree is the source and the development tree; a release folder is a sealed build that
// is also deployed and running); each role keeps the evidence it was read from and how (basis). Nothing is guessed: a role
// with no evidence is not given, and a static HANDOFF or README is never the source of a role.
//
// The record is a projection: observe() reads the machine, record() writes what it saw (trees not seen again in the scopes
// observed are marked gone, not deleted), workspaceMap() shows it. Running observe() + record() again rebuilds it.
// Read-only towards everything it looks at: git runs with optional locks off, nothing is written into a repository.

import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { createHash } from "node:crypto"

const h16 = (s) => createHash("sha256").update(String(s)).digest("hex").slice(0, 16)
const HEX = /^[0-9a-f]{7,64}$/
const SKIP_DIRS = new Set(["node_modules", ".cache", ".git", "__pycache__", ".venv", "venv", "target", "dist", "build", ".next", ".turbo"])

export function ensureSchema(db) {
  db.exec(`
    CREATE TABLE IF NOT EXISTS ueg_repos(
      id TEXT PRIMARY KEY, name TEXT, kind TEXT NOT NULL, root_commit TEXT, origin TEXT, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS ueg_trees(
      id TEXT PRIMARY KEY, repo_id TEXT, path TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, branch TEXT, head TEXT, dirty INTEGER,
      commits TEXT NOT NULL DEFAULT '[]', mtime INTEGER, observed_at INTEGER NOT NULL, gone_at INTEGER);
    CREATE INDEX IF NOT EXISTS ueg_trees_repo ON ueg_trees(repo_id);
    CREATE TABLE IF NOT EXISTS ueg_roles(
      tree_id TEXT NOT NULL, role TEXT NOT NULL, basis TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '{}', observed_at INTEGER NOT NULL,
      PRIMARY KEY(tree_id, role));
    CREATE TABLE IF NOT EXISTS ueg_scopes(root TEXT PRIMARY KEY, kind TEXT NOT NULL, observed_at INTEGER NOT NULL);`)
}

/** git, read-only: optional locks off (no index refresh written), a time limit, never a prompt. */
export function git(dir, args, { timeoutMs = 15000 } = {}) {
  const r = Bun.spawnSync({
    cmd: ["git", "-C", dir, ...args],
    stdout: "pipe",
    stderr: "pipe",
    timeout: timeoutMs,
    env: { ...process.env, GIT_OPTIONAL_LOCKS: "0", GIT_TERMINAL_PROMPT: "0", LC_ALL: "C" },
  })
  return r.exitCode === 0 ? r.stdout.toString() : null
}

/** Many git calls at once (each read-only, time-limited): the slow ones (status, history lookups) run side by side. */
async function gitMany(jobs, { concurrency = 8, timeoutMs = 20000 } = {}) {
  const out = new Array(jobs.length).fill(null)
  let next = 0
  const run = async () => {
    while (next < jobs.length) {
      const i = next++
      const { dir, args, stdin } = jobs[i]
      try {
        const p = Bun.spawn({ cmd: ["git", "-C", dir, ...args], stdin: stdin ? Buffer.from(stdin) : "ignore", stdout: "pipe", stderr: "ignore",
          env: { ...process.env, GIT_OPTIONAL_LOCKS: "0", GIT_TERMINAL_PROMPT: "0", LC_ALL: "C" } })
        const timer = setTimeout(() => p.kill(), timeoutMs)
        const text = await new Response(p.stdout).text()
        const code = await p.exited
        clearTimeout(timer)
        out[i] = code === 0 ? text : null
      } catch {
        out[i] = null
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(concurrency, jobs.length) }, run))
  return out
}

const real = (p) => {
  try {
    return fs.realpathSync(p)
  } catch {
    return null
  }
}
const isDir = (p) => {
  try {
    return fs.statSync(p).isDirectory()
  } catch {
    return false
  }
}
const mtimeOf = (p) => {
  try {
    return Math.round(fs.statSync(p).mtimeMs)
  } catch {
    return null
  }
}

/** Git trees under a root, to a depth; a tree's own subfolders are not searched (its worktrees are listed by git). */
function findGitTrees(root, depth, limit = 4000) {
  const out = []
  const walk = (dir, d) => {
    if (out.length >= limit) return
    if (fs.existsSync(path.join(dir, ".git"))) return void out.push(dir)
    if (d <= 0) return
    let names = []
    try {
      names = fs.readdirSync(dir, { withFileTypes: true })
    } catch {
      return
    }
    for (const e of names) if (e.isDirectory() && !e.name.startsWith(".") && !SKIP_DIRS.has(e.name)) walk(path.join(dir, e.name), d - 1)
  }
  walk(root, depth)
  return out
}

/** One repository as git describes it: its worktrees (main and linked), each with branch, HEAD and uncommitted changes. */
function readRepo(dir) {
  const top = git(dir, ["rev-parse", "--show-toplevel"])?.trim()
  if (!top) return null
  const common = real(path.resolve(top, git(top, ["rev-parse", "--git-common-dir"])?.trim() ?? ".git"))
  const roots = (git(top, ["rev-list", "--max-parents=0", "HEAD"]) ?? "").split("\n").filter((x) => HEX.test(x)).sort()
  // A repository is its history: every clone and worktree of it shares its first commit. One with no commit yet is its own.
  const id = roots.length ? `repo:${roots[0].slice(0, 16)}` : `repo:dir:${h16(common ?? top)}`
  const origin = git(top, ["config", "--get", "remote.origin.url"])?.trim() || null
  const trees = []
  let cur = null
  for (const line of (git(top, ["worktree", "list", "--porcelain"]) ?? `worktree ${top}\n`).split("\n")) {
    if (line.startsWith("worktree ")) trees.push((cur = { path: line.slice(9), branch: null, head: null, prunable: false, bare: false }))
    else if (!cur) continue
    else if (line.startsWith("HEAD ")) cur.head = line.slice(5)
    else if (line.startsWith("branch ")) cur.branch = line.slice(7).replace(/^refs\/heads\//, "")
    else if (line.startsWith("prunable")) cur.prunable = true
    else if (line === "bare") cur.bare = true
    else if (line === "detached") cur.branch = null
  }
  // worktrees whose links are relative (git ≥ 2.48 relativeWorktrees, or moved together): an older git lists them at a
  // wrong path or as prunable. Each $GIT_COMMON_DIR/worktrees/<id>/gitdir is read here: a relative path is tried from the
  // file's folder and from the main worktree; the one whose .git file points back is the worktree.
  if (common) {
    let ids = []
    try {
      ids = fs.readdirSync(path.join(common, "worktrees"))
    } catch {}
    for (const wid of ids) {
      const admin = path.join(common, "worktrees", wid)
      let link
      try {
        link = fs.readFileSync(path.join(admin, "gitdir"), "utf8").trim()
      } catch {
        continue
      }
      if (path.isAbsolute(link)) continue
      const main = trees[0]?.path ?? top
      const found = [admin, main].map((base) => path.resolve(base, link)).find((dotgit) => {
        try {
          const back = fs.readFileSync(dotgit, "utf8").match(/^gitdir:\s*(.+)$/m)?.[1]?.trim()
          return back && real(path.resolve(path.dirname(dotgit), back)) === real(admin)
        } catch {
          return false
        }
      })
      if (!found) continue
      const wt = real(path.dirname(found))
      const listed = trees.findIndex((t) => real(t.path) === wt || (path.basename(t.path) === wid && (t.prunable || !isDir(t.path))))
      const branch = git(wt, ["symbolic-ref", "--quiet", "--short", "HEAD"])?.trim() || null
      const head = git(wt, ["rev-parse", "HEAD"])?.trim() || null
      const t = { path: wt, branch, head, prunable: false, bare: false, link: "relative" }
      if (listed >= 0) trees[listed] = t
      else trees.push(t)
    }
  }
  return { id, name: path.basename(common && path.basename(common) === ".git" ? path.dirname(common) : top), root_commit: roots[0] ?? null, origin, trees, common }
}

/** The commits a release folder names as its source, from its own manifests (top level, JSON), in the order they decide. */
// Keys compared without case, "_" or "-": sourceCommit, source_commit and source-commit are one key.
const COMMIT_KEYS = ["sourcecommit", "buildcommit", "commit", "gitcommit", "head", "sha"]
const ROOT_KEYS = ["sourceroot", "sourcepath", "sourcedir", "builtfrom", "sourcerepo", "repo", "repository"]
const STATUS_KEYS = ["status", "state", "stage", "channel"]
const norm = (k) => k.toLowerCase().replace(/[_-]/g, "")
const MANIFEST = /manifest|receipt|binding|source|release|stage|provenance/i
/** What a release folder's own manifest declares it is (deployed, candidate, …): the top-level status field, if any. */
export function releaseStatus(dir) {
  for (const name of manifestNames(dir)) {
    try {
      const data = JSON.parse(fs.readFileSync(path.join(dir, name), "utf8"))
      const hit = Object.entries(data ?? {}).find(([k, x]) => STATUS_KEYS.includes(norm(k)) && typeof x === "string")
      if (hit) return { status: hit[1].toLowerCase(), file: name, key: hit[0] }
    } catch {}
  }
  return null
}
const manifestNames = (dir) => {
  try {
    return fs.readdirSync(dir).filter((n) => n.endsWith(".json") && MANIFEST.test(n)).sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
  } catch {
    return []
  }
}

/** The release folder a path is in (itself or an ancestor, up to 6 levels): one whose own manifest names a commit. */
export function releaseFolderOf(p) {
  let dir = real(p) ?? path.resolve(p)
  if (!isDir(dir)) dir = path.dirname(dir)
  for (let i = 0; i < 6 && dir !== path.dirname(dir); i++, dir = path.dirname(dir)) if (isBuild(dir)) return dir
  return null
}

// The home folder, the filesystem root and the temporary folder are nobody's project: a session there gets no map (12-13:
// a session at /tmp walked every repository under it, 4 s on each test run; one at ~ would walk the whole home).
const BROAD = () => new Set(["/", os.homedir(), os.tmpdir(), "/tmp", "/home"].map((p) => real(p) ?? p))
export const broad = (root) => BROAD().has(root)

/** The repositories in a folder of projects, two levels down at most, with a cap on the folders looked at. */
export const nearRepos = (root, options) => walkRepos(root, options).found

/** `whole`: whether every folder was looked at (or enough repositories found); past the cap, what is further on is not known. */
function walkRepos(root, { levels = 2, budget = 400, most = 24 } = {}) {
  const found = []
  let looked = 0
  const isRepo = (d) => fs.existsSync(path.join(d, ".git"))
  let level = [root]
  for (let depth = 0; depth < levels && level.length; depth++) {
    const next = []
    for (const d of level) {
      let entries = []
      try {
        entries = fs.readdirSync(d, { withFileTypes: true })
      } catch {
        continue
      }
      for (const e of entries) {
        if (!e.isDirectory() || e.name.startsWith(".") || e.name === "node_modules") continue
        if (found.length >= most) return { found, whole: true }
        if (++looked > budget) return { found, whole: false }
        const p = path.join(d, e.name)
        if (isRepo(p)) found.push(p)
        else next.push(p)
      }
    }
    level = next
  }
  return { found, whole: true }
}

/**
 * A sealed build: its own manifest names a commit, and it is not a folder of work. A workspace can hold a manifest.json that
 * names a commit too (12-13: ~/opencode does; a shell call in a plain folder under it had the whole of it indexed as one
 * release copy, 23 GB of memory until the kernel killed it): a folder that holds repositories, or is nobody's project, is none,
 * nor is one with more folders than are looked at (12-22: ~/opencode had grown past the cap, its repository was no longer met
 * on the way, and every call on a file in it listed 100,000 files).
 */
export function isBuild(dir) {
  if (broad(dir) || !releaseCommits(dir).length || fs.existsSync(path.join(dir, ".git"))) return false
  const { found, whole } = walkRepos(dir, { most: 1 })
  return whole && !found.length
}
/** Whether a folder recorded as a release still is one: kept in a folder for releases, or a build itself. */
export const isRelease = (dir) => path.basename(path.dirname(dir)) === "releases" || isBuild(dir)

/** Folders of release folders near a path: "releases" beside it, beside its parent, or under it (two levels). */
export function releaseRootsNear(p) {
  const out = new Set()
  const top = real(p) ?? path.resolve(p)
  for (const base of [top, path.dirname(top), path.dirname(path.dirname(top))]) if (isDir(path.join(base, "releases"))) out.add(path.join(base, "releases"))
  const walk = (dir, depth) => {
    if (depth < 0) return
    let ents = []
    try {
      ents = fs.readdirSync(dir, { withFileTypes: true }).filter((e) => e.isDirectory() && !e.name.startsWith(".") && e.name !== "node_modules")
    } catch {
      return
    }
    for (const e of ents) {
      const sub = path.join(dir, e.name)
      if (e.name === "releases") out.add(sub)
      else walk(sub, depth - 1)
    }
  }
  if (isDir(top)) walk(top, 2)
  return [...out].map((x) => real(x) ?? x)
}

function releaseCommits(dir) {
  const found = []
  let names = []
  try {
    names = manifestNames(dir)
  } catch {
    return found
  }
  for (const name of names) {
    const file = path.join(dir, name)
    let data
    try {
      if (fs.statSync(file).size > 2 << 20) continue
      data = JSON.parse(fs.readFileSync(file, "utf8"))
    } catch {
      continue
    }
    // the release's own fields first (top level), then nested ones (a binding of its base, a component), each once
    const seen = new Set()
    const visit = (v, at, depth) => {
      if (!v || typeof v !== "object" || depth > 4) return
      // where it was built from: an absolute path, or one relative to the release folder ("../../orbit")
      const said = Object.entries(v).find(([k, x]) => ROOT_KEYS.includes(norm(k)) && typeof x === "string" && (x.startsWith("/") || x.startsWith(".")))?.[1] ?? null
      const root = said ? path.resolve(dir, said) : null
      for (const [k, x] of Object.entries(v))
        if (COMMIT_KEYS.includes(norm(k)) && typeof x === "string" && HEX.test(x) && !seen.has(x))
          seen.add(x), found.push({ file: name, key: at ? `${at}.${k}` : k, commit: x, depth, ...(root ? { root } : {}) })
      for (const [k, x] of Object.entries(v)) if (x && typeof x === "object") visit(x, at ? `${at}.${k}` : k, depth + 1)
    }
    visit(data, "", 0)
  }
  // the release's own source: the shallowest field, by key precedence
  return found.sort((a, b) => a.depth - b.depth || COMMIT_KEYS.indexOf(norm(a.key.split(".").at(-1))) - COMMIT_KEYS.indexOf(norm(b.key.split(".").at(-1))))
}
const rank = (n) => (/^manifest\.json$/i.test(n) ? 0 : /release-manifest/i.test(n) ? 1 : /source-binding\.json$/i.test(n) ? 2 : /stage/i.test(n) ? 3 : 4)

/** Plugin and package paths an OpenCode config loads (JSONC: comments allowed), with the line they are on. */
function configPackages(file) {
  let text
  try {
    text = fs.readFileSync(file, "utf8")
  } catch {
    return []
  }
  const out = []
  text.split("\n").forEach((line, i) => {
    if (/^\s*\/\//.test(line)) return
    for (const m of line.matchAll(/"(?:package|path|command)"\s*:\s*"([^"]+)"/g)) if (m[1].startsWith("/")) out.push({ path: m[1], line: i + 1 })
  })
  return out
}

/** Processes whose program or arguments are paths: what runs from where. Only what this user may read. */
function processes(procRoot) {
  const out = []
  let pids = []
  try {
    pids = fs.readdirSync(procRoot).filter((n) => /^\d+$/.test(n))
  } catch {
    return out
  }
  for (const pid of pids) {
    let exe = null
    let args = []
    try {
      exe = fs.readlinkSync(path.join(procRoot, pid, "exe")).replace(/ \(deleted\)$/, "")
    } catch {}
    try {
      args = fs.readFileSync(path.join(procRoot, pid, "cmdline"), "utf8").split("\0").filter(Boolean)
    } catch {}
    const paths = [exe, ...args].filter((p) => typeof p === "string" && p.startsWith("/"))
    if (paths.length) out.push({ pid: Number(pid), exe, paths })
  }
  return out
}

/**
 * Read the machine. `roots`: folders searched for git trees (to `depth`); `releaseRoots`: folders whose subfolders are release
 * folders (a `current` link there names the deployed one); `configFiles`: OpenCode configs whose plugin paths are deployed;
 * `procRoot`: where processes are read (/proc).
 */
export async function observe({ roots = [], depth = 3, releaseRoots = [], configFiles = [], folders = [], procRoot = "/proc", now = Date.now() } = {}) {
  const repos = new Map()
  const seenTrees = new Set()
  for (const root of roots.map(real).filter(Boolean))
    for (const dir of findGitTrees(root, depth)) {
      const top = real(git(dir, ["rev-parse", "--show-toplevel"])?.trim() ?? "")
      if (!top || seenTrees.has(top)) continue
      const repo = readRepo(top)
      if (!repo) continue
      const have = repos.get(repo.id)
      for (const t of repo.trees) seenTrees.add(real(t.path) ?? t.path)
      if (have) {
        for (const t of repo.trees) if (!have.trees.some((x) => x.path === t.path)) have.trees.push(t)
        have.commons.add(repo.common)
      } else repos.set(repo.id, { ...repo, commons: new Set([repo.common]) })
    }
  const releases = []
  const current = new Map()
  for (const root of releaseRoots.map(real).filter(Boolean)) {
    const base = isDir(path.join(root, "releases")) ? path.join(root, "releases") : root
    const link = real(path.join(root, "current"))
    if (link) current.set(link, path.join(root, "current"))
    let names = []
    try {
      names = fs.readdirSync(base, { withFileTypes: true }).filter((e) => e.isDirectory()).map((e) => e.name)
    } catch {}
    for (const name of names) {
      const dir = real(path.join(base, name))
      if (!dir) continue
      // beside a release in a folder not kept for releases: only what is a build itself (its other neighbours are just folders)
      if (path.basename(base) !== "releases" && !isBuild(dir)) continue
      releases.push({ path: dir, root, name, commits: releaseCommits(dir), declared: releaseStatus(dir), mtime: mtimeOf(dir) })
    }
  }
  // A release that names the folder it was built from leads to that repository, wherever it is (a worktree outside the roots
  // searched): the evidence says where to look.
  for (const rel of releases)
    for (const c of rel.commits) {
      const top = c.root && isDir(c.root) ? real(git(c.root, ["rev-parse", "--show-toplevel"])?.trim() ?? "") : null
      if (!top || seenTrees.has(top)) continue
      const repo = readRepo(top)
      if (!repo) continue
      for (const t of repo.trees) seenTrees.add(real(t.path) ?? t.path)
      const have = repos.get(repo.id)
      if (have) {
        for (const t of repo.trees) if (!have.trees.some((x) => x.path === t.path)) have.trees.push(t)
      } else repos.set(repo.id, { ...repo, commons: new Set([repo.common]) })
    }
  // which repository a release was built from: the one whose history holds its commit (one batch query per repository)
  const wanted = [...new Set(releases.flatMap((r) => r.commits.map((c) => c.commit)))]
  const holds = new Map() // commit → [repo ids]
  // uncommitted changes of every worktree, and which repository holds each release commit: side by side
  const live = [...repos.values()].flatMap((r) => r.trees).filter((t) => !t.bare && !t.prunable && isDir(t.path))
  const lookups = wanted.length ? [...repos.values()].map((repo) => ({ repo, where: repo.trees.find((t) => isDir(t.path) && !t.prunable)?.path })).filter((x) => x.where) : []
  const results = await gitMany([
    ...live.map((t) => ({ dir: t.path, args: ["status", "--porcelain=v1", "--untracked-files=no"] })),
    ...lookups.map((x) => ({ dir: x.where, args: ["cat-file", "--batch-check=%(objectname) %(objecttype)"], stdin: wanted.map((c) => `${c}^{commit}`).join("\n") + "\n" })),
  ])
  live.forEach((t, i) => (t.dirty = results[i] == null ? null : results[i].split("\n").filter(Boolean).length))
  lookups.forEach((x, j) => {
    const text = results[live.length + j]
    if (text == null) return
    text.split("\n").forEach((line, i) => {
      if (i < wanted.length && / commit$/.test(line)) (holds.get(wanted[i]) ?? holds.set(wanted[i], []).get(wanted[i])).push(x.repo.id)
    })
  })
  for (const rel of releases) {
    for (const c of rel.commits) {
      for (const repo of repos.values()) {
        if ((holds.get(c.commit) ?? []).includes(repo.id)) {
          rel.repo_id = repo.id
          rel.source = c
          // the part of the repository it was built from (src/opencode-memory of a monorepo)
          if (c.root) {
            const top = real(git(c.root, ["rev-parse", "--show-toplevel"])?.trim() ?? "")
            if (top) rel.source = { ...c, subpath: path.relative(top, real(c.root) ?? c.root) || "." }
          }
          break
        }
      }
      if (rel.repo_id) break
    }
  }
  const config = configFiles.flatMap((f) => configPackages(f).map((p) => ({ ...p, file: f, real: real(p.path) })))
  // plain folders (documents, data) the user names: trees of their own, with no repository and no role but "source"
  const plain = folders.map(real).filter((f) => f && isDir(f) && !seenTrees.has(f)).map((f) => ({ path: f, mtime: mtimeOf(f) }))
  return { at: now, scopes: { roots: roots.map(real).filter(Boolean), releaseRoots: releaseRoots.map(real).filter(Boolean), folders: plain.map((f) => f.path) }, repos: [...repos.values()], releases, current, config, folders: plain, procs: processes(procRoot) }
}

const within = (p, dir) => p === dir || p.startsWith(dir.endsWith("/") ? dir : dir + "/")

/**
 * Write what was observed. Roles, each with its basis and evidence:
 *   source        a git worktree of the repository (basis git)
 *   development   a worktree with uncommitted changes (git status)
 *   build_source  the worktree whose HEAD is the commit a release names as its source (basis manifest+git); a worktree whose
 *                 history only contains it is recorded as such (basis ancestor), never as the exact source
 *   release       a release folder (sealed build)
 *   deployed      a release named by a `current` link or loaded by an OpenCode config
 *   running       a tree a running process's program or arguments are in (basis proc)
 *   candidate     a release folder newer than the deployed one of its folder, not deployed (basis mtime order)
 *   history       a release folder older than the deployed one, not deployed (basis mtime order)
 * Trees not seen again in the scopes observed are marked gone.
 */
export function record(store, obs) {
  const db = store.db ?? store
  ensureSchema(db)
  const at = obs.at
  const upRepo = db.query(`INSERT INTO ueg_repos(id, name, kind, root_commit, origin, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET name = excluded.name, origin = COALESCE(excluded.origin, origin), last_seen = excluded.last_seen`)
  const upTree = db.query(`INSERT INTO ueg_trees(id, repo_id, path, kind, branch, head, dirty, commits, mtime, observed_at, gone_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
    ON CONFLICT(path) DO UPDATE SET repo_id = excluded.repo_id, kind = excluded.kind, branch = excluded.branch, head = excluded.head,
      dirty = excluded.dirty, commits = excluded.commits, mtime = excluded.mtime, observed_at = excluded.observed_at, gone_at = NULL`)
  const role = db.query(`INSERT INTO ueg_roles(tree_id, role, basis, evidence, observed_at) VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(tree_id, role) DO UPDATE SET basis = excluded.basis, evidence = excluded.evidence, observed_at = excluded.observed_at`)
  const treeId = (p) => `tree:${h16(p)}`
  const written = new Set()
  db.transaction(() => {
    for (const repo of obs.repos) {
      upRepo.run(repo.id, repo.name, repo.root_commit ? "git" : "git-empty", repo.root_commit, repo.origin, at, at)
      for (const t of repo.trees) {
        if (t.bare || t.prunable || !isDir(t.path)) continue
        const p = real(t.path) ?? t.path
        const id = treeId(p)
        upTree.run(id, repo.id, p, "worktree", t.branch, t.head, t.dirty ?? null, "[]", mtimeOf(p), at)
        written.add(id)
        role.run(id, "source", "git", JSON.stringify({ branch: t.branch, head: t.head }), at)
        if (t.dirty > 0) role.run(id, "development", "git", JSON.stringify({ uncommitted: t.dirty }), at)
      }
    }
    for (const f of obs.folders ?? []) {
      const id = treeId(f.path)
      upTree.run(id, null, f.path, "folder", null, null, null, "[]", f.mtime, at)
      written.add(id)
      role.run(id, "source", "folder", JSON.stringify({ named: true }), at)
    }
    const deployedOf = new Map() // release root → deployed release path
    const deployedNow = new Set() // releases deployed in this observation (a role from an earlier one does not count)
    for (const rel of obs.releases) {
      const id = treeId(rel.path)
      upTree.run(id, rel.repo_id ?? null, rel.path, "release", null, rel.source?.commit ?? null, null, JSON.stringify(rel.commits.slice(0, 20)), rel.mtime, at)
      written.add(id)
      role.run(id, "release", rel.source ? "manifest+git" : rel.commits.length ? "manifest" : "folder", JSON.stringify({ source: rel.source ?? null, named: rel.commits.slice(0, 5), declared: rel.declared ?? null }), at)
      const linked = obs.current.get(rel.path)
      const loaded = obs.config.filter((c) => c.real && within(c.real, rel.path))
      if (linked || loaded.length) {
        role.run(id, "deployed", linked ? "current-link" : "config", JSON.stringify({ link: linked ?? null, config: loaded.map((c) => ({ file: c.file, line: c.line, path: c.path })) }), at)
        deployedNow.add(rel.path)
        if (!deployedOf.has(rel.root) || linked) deployedOf.set(rel.root, rel)
      }
      // the worktree a release was built from: HEAD at its commit exactly, else one whose history holds it
      if (rel.source && rel.repo_id) {
        const repo = obs.repos.find((r) => r.id === rel.repo_id)
        const trees = (repo?.trees ?? []).filter((t) => !t.prunable && isDir(t.path))
        const exact = trees.filter((t) => t.head === rel.source.commit || (t.head && rel.source.commit.length < 40 && t.head.startsWith(rel.source.commit)))
        for (const t of exact) role.run(treeId(real(t.path) ?? t.path), "build_source", "manifest+git", JSON.stringify({ release: rel.path, commit: rel.source.commit, file: rel.source.file }), at)
        if (!exact.length)
          for (const t of trees)
            if (git(t.path, ["merge-base", "--is-ancestor", rel.source.commit, "HEAD"]) !== null)
              role.run(treeId(real(t.path) ?? t.path), "build_source", "ancestor", JSON.stringify({ release: rel.path, commit: rel.source.commit, note: "HEAD contains the release's commit; not the exact tree it was built from" }), at)
      }
    }
    // a manifest that says what it is: deployed when no `current` link of its folder names another; candidate when it says so
    const LIVE = /^(deployed|live|production|prod|current|released)$/
    const CANDIDATE = /^(candidate|rc|staged|staging|pending|preview)$/
    for (const rel of obs.releases) {
      const said = rel.declared?.status
      if (!said || deployedNow.has(rel.path)) continue
      const id = treeId(rel.path)
      const linkedOther = [...obs.current.keys()].some((target) => target !== rel.path && path.dirname(target) === path.dirname(rel.path))
      if (LIVE.test(said) && !linkedOther) {
        role.run(id, "deployed", "manifest", JSON.stringify({ declared: rel.declared }), at)
        deployedNow.add(rel.path)
        if (!deployedOf.has(rel.root)) deployedOf.set(rel.root, rel)
      } else if (LIVE.test(said)) role.run(id, "history", "manifest+current-link", JSON.stringify({ declared: rel.declared, note: "its manifest says deployed; the current link names another release" }), at)
      else if (CANDIDATE.test(said)) role.run(id, "candidate", "manifest", JSON.stringify({ declared: rel.declared }), at)
    }
    for (const rel of obs.releases) {
      const dep = deployedOf.get(rel.root)
      const id = treeId(rel.path)
      if (!dep || dep === rel || deployedNow.has(rel.path) || rel.declared?.status) continue
      if (rel.mtime != null && dep.mtime != null)
        role.run(id, rel.mtime > dep.mtime ? "candidate" : "history", "mtime order", JSON.stringify({ deployed: dep.path, this_mtime: rel.mtime, deployed_mtime: dep.mtime }), at)
    }
    // what runs from where
    const trees = db.query("SELECT id, path FROM ueg_trees WHERE gone_at IS NULL").all()
    for (const proc of obs.procs)
      for (const t of trees) {
        const hit = proc.paths.find((p) => within(p, t.path))
        if (hit) role.run(t.id, "running", "proc", JSON.stringify({ pid: proc.pid, path: hit }), at)
      }
    // gone: a tree under a scope observed this time that was not seen; and a role not confirmed this time is dropped
    const scopes = [...obs.scopes.roots, ...obs.scopes.releaseRoots, ...(obs.scopes.folders ?? [])]
    for (const t of trees)
      if (!written.has(t.id) && scopes.some((s) => within(t.path, s))) db.query("UPDATE ueg_trees SET gone_at = ? WHERE id = ?").run(at, t.id)
    db.query("DELETE FROM ueg_roles WHERE observed_at < ? AND tree_id IN (SELECT id FROM ueg_trees WHERE observed_at = ?)").run(at, at)
    for (const s of obs.scopes.roots) db.query("INSERT OR REPLACE INTO ueg_scopes(root, kind, observed_at) VALUES (?, 'git', ?)").run(s, at)
    for (const s of obs.scopes.releaseRoots) db.query("INSERT OR REPLACE INTO ueg_scopes(root, kind, observed_at) VALUES (?, 'release', ?)").run(s, at)
  })()
  return { repos: obs.repos.length, trees: written.size }
}

/** The workspace as recorded: repositories with their trees and roles, and releases no repository is known for. */
export function workspaceMap(store, { repo = null, includeGone = false } = {}) {
  const db = store.db ?? store
  ensureSchema(db)
  const roles = new Map()
  for (const r of db.query("SELECT tree_id, role, basis, evidence FROM ueg_roles").all())
    (roles.get(r.tree_id) ?? roles.set(r.tree_id, []).get(r.tree_id)).push({ role: r.role, basis: r.basis, evidence: JSON.parse(r.evidence) })
  const tree = (t) => ({ id: t.id, path: t.path, kind: t.kind, branch: t.branch, head: t.head, dirty: t.dirty, gone: t.gone_at != null, roles: (roles.get(t.id) ?? []).sort((a, b) => a.role.localeCompare(b.role)) })
  const trees = db.query(`SELECT * FROM ueg_trees ${includeGone ? "" : "WHERE gone_at IS NULL"} ORDER BY path`).all()
  const repos = db.query("SELECT * FROM ueg_repos ORDER BY name").all()
    .filter((r) => !repo || r.id === repo || r.name === repo)
    .map((r) => ({ id: r.id, name: r.name, origin: r.origin, trees: trees.filter((t) => t.repo_id === r.id).map(tree) }))
  return { repos, unlinked: repo ? [] : trees.filter((t) => !t.repo_id).map(tree) }
}

/** Which recorded tree a path is in (the deepest), with its repository and roles: what a file "belongs to". */
export function treeOf(store, file) {
  const db = store.db ?? store
  ensureSchema(db)
  const p = real(file) ?? path.resolve(file)
  const t = db.query("SELECT * FROM ueg_trees WHERE gone_at IS NULL AND (? = path OR ? LIKE path || '/%') ORDER BY length(path) DESC LIMIT 1").get(p, p)
  if (!t) return null
  return { tree: t, rel: path.relative(t.path, p), roles: db.query("SELECT role, basis, evidence FROM ueg_roles WHERE tree_id = ?").all(t.id).map((r) => ({ ...r, evidence: JSON.parse(r.evidence) })) }
}
