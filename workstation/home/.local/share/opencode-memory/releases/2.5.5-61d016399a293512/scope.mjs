// Where a fact holds and where a request is. A fact of a project is told in that project's conversations; on the live store
// (2026-12-03) 268 of 276 conversations ran in the home folder, where the folder names no project, so 146 project facts (64
// rules, 21 failed approaches) reached no request unless the message spelled the project's name. The project of a request is
// now also read from what the session is working on: the user's words, the panel tab in front, the paths of its recent tool
// calls, matched against the project names memory already has. Names the model made up for one project ("starmap" and
// "starmapserver") are read as one. A fact about another machine is not this machine's.

import os from "node:os"
import { aliasKey, namesProject, GONE } from "./store.mjs"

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
  const key = `${stamp.n}:${stamp.u}`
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
