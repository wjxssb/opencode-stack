// Where a fact holds and where a request is. A fact of a project is told in that project's conversations; on the live store
// (2026-12-03) 268 of 276 conversations ran in the home folder, where the folder names no project, so 146 project facts (64
// rules, 21 failed approaches) reached no request unless the message spelled the project's name. The project of a request is
// now also read from what the session is working on: the user's words, the panel tab in front, the paths of its recent tool
// calls, matched against the project names memory already has. Names the model made up for one project ("starmap" and
// "starmapserver") are read as one. A fact about another machine is not this machine's.

import os from "node:os"
import { aliasKey, namesProject, GONE } from "./store.mjs"

/** "project:OpenCode Watch" → "repo:opencodewatch"; "host:deb" → "host:deb"; anything else is global. */
export function scopeOf(value) {
  const m = String(value ?? "").match(/^(project|repo|host):\s*(.+)$/i)
  if (!m) return "global"
  const name = m[2].normalize("NFKC").toLowerCase().replace(/[^a-z0-9\u3400-\u9fff]+/g, "").slice(0, 40)
  return name ? `${m[1].toLowerCase() === "host" ? "host" : "repo"}:${name}` : "global"
}
/** Folder names that say what part of a project it is, not which project (Claude review on #73, round 6). */
const GENERIC = new Set(["app", "web", "api", "server", "client", "backend", "frontend", "src", "docs", "site", "service", "core", "lib", "packages", "mobile", "admin", "test", "tests", "demo", "example", "examples", "main", "code", "project", "repo"])
/** The name a folder's project is known by: its last name, with its parent's when that name is generic. */
const projectName = (directory, home = process.env.HOME) => {
  const parts = String(directory ?? "").split("/").filter(Boolean)
  const name = parts.at(-1)
  // A generic folder right under the home folder is joined with nothing (~/backend is "backend", not "frankbackend").
  const parent = "/" + parts.slice(0, -1).join("/")
  if (home && parent === home.replace(/\/$/, "")) return name
  // ~/clientA/backend and ~/clientB/backend are two projects, not one "backend" whose rules leak from one to the other
  // (Claude review on #73, round 6); a distinctive last name keeps the scope it always had.
  return name && GENERIC.has(name.toLowerCase()) && parts.length > 1 ? `${parts.at(-2)}${name}` : name
}
/** The project a session's folder is: its last name, unless it is the home folder or a work package of OpenCode's. */
export function projectOf(directory, home = process.env.HOME) {
  if (!directory || directory === home || directory === "/") return null
  const name = projectName(directory, home)
  return name ? scopeOf(`project:${name}`).slice(5) : null
}
/** This machine, as a host scope names it (host:<name>). */
export const HOST = aliasKey(os.hostname())

/** What a project's name may end in and still be the same project: the part of it, not another one. */
const PART = new Set(["app", "web", "api", "server", "client", "backend", "frontend", "service", "core", "lib", "cli", "daemon", "plugin", "platform", "link", "repo", "project", "main", "next"])

const cache = new WeakMap()
/**
 * The project names in the store (repo scopes of facts not gone), grouped where one name is another with a part's name after
 * it: Map name → {canonical, names}. The canonical name is the one most facts use (the shorter on a tie).
 */
export function scopeGroups(store) {
  const stamp = store.db.query("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM facts").get()
  const key = `${store.revision()}:${stamp.n}:${stamp.u}`
  const held = cache.get(store)
  if (held?.key === key) return held.groups
  const counts = new Map(
    store.db
      .query(`SELECT scope, COUNT(*) AS n FROM facts WHERE scope LIKE 'repo:%' AND status NOT IN (${GONE.map(() => "?").join(",")}) GROUP BY scope`)
      .all(...GONE)
      .map((r) => [r.scope.slice(5), r.n]),
  )
  const names = [...counts.keys()].sort((a, b) => a.length - b.length || (a < b ? -1 : 1))
  const root = new Map()
  for (const name of names) {
    const base = names.find((other) => other !== name && other.length >= 3 && name.startsWith(other) && PART.has(name.slice(other.length)))
    root.set(name, base ? (root.get(base) ?? base) : name)
  }
  const groups = new Map()
  for (const name of names) {
    const members = names.filter((other) => root.get(other) === root.get(name))
    const canonical = [...members].sort((a, b) => counts.get(b) - counts.get(a) || a.length - b.length)[0]
    groups.set(name, { canonical, names: members, facts: Object.fromEntries(members.map((m) => [m, counts.get(m)])) })
  }
  cache.set(store, { key, groups })
  return groups
}
/** The name a project is kept under: an alias gives the group's name, an unknown name itself. */
export const canonicalProject = (store, name) => (name ? (scopeGroups(store).get(name)?.canonical ?? aliasOfNew(store, name)) : name)
/** A name not in the store yet that is a known project with a part's name after it (or the reverse) is that project. */
function aliasOfNew(store, name) {
  for (const [known, group] of scopeGroups(store)) {
    const [short, long] = known.length < name.length ? [known, name] : [name, known]
    if (short.length >= 3 && long.startsWith(short) && PART.has(long.slice(short.length))) return group.canonical
  }
  return name
}
/** A scope as it is written: a project's under its group's name; anything else as it is. */
export const canonicalScope = (store, scope) => (typeof scope === "string" && scope.startsWith("repo:") ? `repo:${canonicalProject(store, scope.slice(5))}` : scope)
/** Every scope a project's facts are kept under (its own and its aliases'). */
export function scopesOf(store, project) {
  if (!project) return []
  const group = scopeGroups(store).get(project) ?? scopeGroups(store).get(canonicalProject(store, project))
  return (group?.names ?? [project]).map((name) => `repo:${name}`)
}

/** Whether a text names a machine: by its host name, or by any name memory has for it (an entity with that name). */
export function namesHost(store, text, host) {
  if (!host) return false
  if (namesProject(text, host)) return true
  const entity = store.db.query("SELECT entity_id FROM entity_aliases WHERE alias = ? AND status = 'active'").get(host)?.entity_id
  return !!entity && store.entitiesIn(text).some((e) => e.id === entity)
}
/** Whether a fact may be told here unasked, as far as machines go: not one about another machine, unless the words name it. */
export const hostHere = (store, fact, text = "", host = HOST) => !fact.scope?.startsWith("host:") || fact.scope.slice(5) === host || namesHost(store, text, fact.scope.slice(5))

/** The longest known project name a text names, or null. */
/**
 * The scope of the project a fact's own words name, when that is another known project than the folder's: the fact belongs
 * where it is about (M3/M4 isolated run of 2026-12-09: "Canary-K 的关键帧是第 304 帧", said in a scratch folder, was kept
 * under repo:workspace and never found under Canary-K). Otherwise `scope` unchanged.
 */
export function projectNamedIn(store, text) {
  const groups = scopeGroups(store)
  const said = named(text, [...groups.keys()])
  return said ? groups.get(said).canonical : null
}
export function namedProjectScope(store, text, scope, folderProject) {
  if (!folderProject || scope !== `repo:${folderProject}`) return scope
  const groups = scopeGroups(store)
  const said = named(text, [...groups.keys()])
  if (!said) return scope
  const project = groups.get(said).canonical
  return project === canonicalProject(store, folderProject) ? scope : `repo:${project}`
}
function named(text, names) {
  let best = null
  for (const name of names) if ((!best || name.length > best.length) && namesProject(text, name)) best = name
  return best
}
/**
 * The longest known project name that is a folder of a path in a call (a command line's paths too), or null. A folder, not a
 * word: `opencode service status` and ~/.config/opencode name no project a session works in (2026-12-03, replayed on 14 days
 * of sessions: by words alone "opencode" was the project of nearly every session).
 */
function inPath(text, names) {
  let best = null
  for (const token of String(text ?? "").split(/[\s"'`=:;,()<>|&]+/)) {
    if (!token.includes("/")) continue
    const folders = token.split("/").filter(Boolean)
    if (folders.some((f) => f.startsWith(".") && f !== "." && f !== "..")) continue
    for (const folder of folders) {
      const key = folder.normalize("NFKC").toLowerCase().replace(/[^a-z0-9\u3400-\u9fff]+/g, "")
      if (names.includes(key) && (!best || key.length > best.length)) best = key
    }
  }
  return best
}
/** What the tool calls of a request's messages worked on: paths and command lines, newest first. */
export function callPaths(messages, most = 40) {
  const out = []
  const list = Array.isArray(messages) ? messages : []
  for (let i = list.length - 1; i >= 0 && out.length < most; i--) {
    const parts = Array.isArray(list[i]?.content) ? list[i].content : []
    for (const part of parts) {
      if (part?.type !== "tool-call" || !part.input || typeof part.input !== "object") continue
      for (const key of ["path", "filePath", "file", "workdir", "command"]) if (typeof part.input[key] === "string") out.push(part.input[key].slice(0, 600))
    }
  }
  return out.slice(0, most)
}
/**
 * The project a request is about when its folder names none: the one the user's words name; else the one the panel tab in
 * front is of; else the one most of the session's recent tool calls worked in (two at least). Only projects memory has facts
 * of; the group's canonical name; null when nothing says.
 */
export function inferProject(store, { text = "", tab = "", paths = [] } = {}) {
  const groups = scopeGroups(store)
  if (!groups.size) return null
  const names = [...groups.keys()]
  const said = named(text, names) ?? named(tab, names)
  if (said) return groups.get(said).canonical
  const hits = new Map()
  for (const path of paths) {
    const name = inPath(path, names)
    if (name) hits.set(groups.get(name).canonical, (hits.get(groups.get(name).canonical) ?? 0) + 1)
  }
  const [first, second] = [...hits].sort((a, b) => b[1] - a[1])
  return first && first[1] >= 2 && (!second || first[1] > second[1]) ? first[0] : null
}

/** The projects memory has seen a conversation's folder in (by their canonical names). */
export function foldersOf(store) {
  const out = new Set()
  for (const r of store.db.query("SELECT DISTINCT directory FROM episodes WHERE directory IS NOT NULL").all()) {
    const p = projectOf(r.directory)
    if (p) out.add(canonicalProject(store, p))
  }
  return out
}

/**
 * A project's facts the user's own message names ("给 Canary-K 写报告…"): admitted beside the folder's project. The one rule for
 * auto-recall and the native search tool (review of 75e468e, D4: auto-recall injected such a fact and memory_search did not
 * return it). Only the user's words: a query the model wrote, or an MCP argument, never widens what it may read.
 */
export const namedScope = (userText, scope) => !!userText && !!scope?.startsWith("repo:") && namesProject(userText, scope.slice(5))

/** The current project's declared facts and source sessions. Global facts are shared; a mixed-project transcript is not. */
export function projectAccess(store, project, gui = null, { userText = "" } = {}) {
  const scopes = new Set(scopesOf(store, project))
  const known = scopeGroups(store)
  // Outside any project folder ($HOME, a scratch folder): the projects known only by name, with no folder of their own, are
  // this conversation's too; a project with a folder stays its folder's (review of 75e468e, D5: a fact about a project talked
  // about in $HOME was stored under its name and then seen by no conversation, this one's successors included).
  const folders = project ? null : foldersOf(store)
  const nameOnly = (scope) => !!folders && !folders.has(canonicalProject(store, scope.slice(5)))
  const allowed = (scope) => {
    if (scope?.startsWith("gui:")) return gui === scope
    return !scope?.startsWith("repo:") || scopes.has(scope) || namedScope(userText, scope) || nameOnly(scope)
  }
  const origins = new Map()
  const session = (id) => {
    if (!id) return true
    if (origins.has(id)) return origins.get(id)
    // Its folder from its summary or, before one is written, from the host's session record (scratch run 2026-12-11: a
    // conversation indexed before its summary had no folder here and showed in every project).
    const folder = projectOf(store.folderOf(id))
    const declared = store.db.query(`SELECT DISTINCT f.scope FROM evidence e JOIN facts f ON f.id = e.fact_id
      WHERE e.session_id = ? AND (f.scope LIKE 'repo:%' OR f.scope LIKE 'gui:%')`).all(id)
    const visible = (!known.has(folder) || scopes.has("repo:" + folder)) && declared.every((row) => allowed(row.scope))
    origins.set(id, visible)
    return visible
  }
  const fact = (f) => f.kind === "episode" ? session(String(f.id).slice(3)) : allowed(f.scope)
  const thread = (id) => {
    if (!id) return true
    const row = store.db.query("SELECT scope FROM threads WHERE thread_id = ?").get(id)
    return !!row && allowed(row.scope) && store.db.query(
      "SELECT session_id FROM thread_events WHERE thread_id = ? UNION SELECT session_id FROM affect WHERE thread_id = ?"
    ).all(id, id).every((e) => session(e.session_id))
  }
  const reflection = (row) => allowed(row.scope) && store.db.query(
    "SELECT source_kind, source_id FROM reflection_sources WHERE reflection_id = ?"
  ).all(row.id).every(({ source_kind: kind, source_id: id }) => {
    if (kind === "thread") return thread(id)
    if (kind === "affect") return session(store.db.query("SELECT session_id FROM affect WHERE id = ?").get(id)?.session_id)
    if (kind === "fact") return allowed(store.db.query("SELECT scope FROM facts WHERE id = ?").get(id)?.scope)
    return session(kind === "episode" ? id.replace(/^ep:/, "") : id)
  })
  // The project's own scopes, so an explicit search ranks the project's facts as auto-recall does (M2, isolated run of
  // 2026-12-09: memory_search ranked a repo:<project> fact at 0.7 with no scopes and never showed it; auto-recall, given the
  // scopes, ranked it at 1.3 and injected it).
  return { fact, session, thread, reflection, scopes: [...scopes] }
}
