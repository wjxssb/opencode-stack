// UEG tools for agents (any model): the project as it is, a file's elements, an element with its header, context for a task,
// a precise edit, links, explanations and their verification, identity questions, history. One core (workspace.mjs,
// elements.mjs, headers.mjs, associate.mjs, edit.mjs) behind every tool; nothing here keeps its own copy of anything.
//
// Reading brings the projection up to date with the disk first (the files read, not the whole project): a tool never answers
// from what the projection held before the file changed. Asserting something (a link, an explanation, a verdict, an identity
// answer) needs a writer; editing a file needs the host's edit permission.

import { freely } from "./removed.mjs"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { broad, git, nearRepos, observe, record, releaseFolderOf, releaseRootsNear, treeOf, workspaceMap } from "./workspace.mjs"
import { attach, changedBy, coalescedFor, elementsOf, exclusive, filesOf, history, locate, pending, readNow, resolvePending, syncTree, treesOf } from "./elements.mjs"
import { explainOnDemand, header, subjectOf, verify as verifyHeader } from "./headers.mjs"
import { context, linkMentions } from "./associate.mjs"
import { editElement } from "./edit.mjs"
import { forgetFile, forgottenAt, unforget } from "./forget.mjs"
import { callersOf } from "./calls.mjs"
import * as R from "./relations.mjs"

/** The recorded tree a file is in, recording its repository (or folder) first when it is not known yet. */
export async function treeFor(store, file, { folder = false, near = false } = {}) {
  const abs = path.resolve(file)
  let t = fs.existsSync(abs) ? treeOf(store, abs) : null
  if (t) return t
  const dir = fs.existsSync(abs) && fs.statSync(abs).isDirectory() ? abs : path.dirname(abs)
  const top = git(dir, ["rev-parse", "--show-toplevel"])?.trim()
  // a release folder is a sealed build (with the commit it names), never a plain source folder
  const release = top ? null : releaseFolderOf(dir)
  // near: with the release folders next to it (a sealed copy of this repository is one of its copies)
  if (top) record(store, await observe({ roots: [top], depth: 0, procRoot: "/nonexistent", ...(near ? { releaseRoots: releaseRootsNear(top) } : {}) }))
  else if (release) record(store, await observe({ releaseRoots: [path.dirname(release)], procRoot: "/nonexistent" }))
  else if (folder) record(store, await observe({ folders: [dir], procRoot: "/nonexistent" }))
  return fs.existsSync(abs) ? treeOf(store, abs) : null
}

/** A file's elements now: its tree synced for this file first. */
export async function outline(store, file, opts = {}) {
  const t = await treeFor(store, file, opts)
  if (!t) return { error: "not_in_a_known_tree", file }
  await syncTree(store, t.tree.path, { files: [t.rel], actor: opts.actor ?? "ueg-tool" })
  const e = elementsOf(store, t.tree.path, t.rel)
  return e ? { tree: t.tree.path, file: t.rel, ...e } : { error: "not_found", file }
}

const CHANGERS = new Set(["edit", "write", "multiedit", "patch", "apply_patch"])
// a checkpoint restore puts files back: the paths it reports (at most 20 are listed; the rest are synced when next read)
const restores = (event) => String(event?.tool) === "checkpoint" && event?.input?.operation === "restore"

/** The files a completed file tool changed: its input path (resolved in the session's folder) and the targets it reports. */
export function changedFiles(event, directory) {
  const out = new Set()
  const add = (p) => typeof p === "string" && p && out.add(path.isAbsolute(p) ? p : directory ? path.resolve(directory, p) : null)
  const input = event?.input ?? {}
  add(input.path), add(input.filePath)
  const o = event?.result?.output
  if (o && typeof o === "object") {
    add(o.target)
    for (const a of Array.isArray(o.applied) ? o.applied : []) add(a?.target)
    if (restores(event)) for (const p of [...(o.paths ?? []), ...(o.overwritten?.paths ?? [])]) add(p)
  }
  out.delete(null)
  return [...out]
}

/**
 * Keep the elements current when Core's own file tools change files (not only when someone reads them next, and not by
 * watching the disk): the changed files of a known tree are synced, in order, off the tool's path; every element change is
 * journaled with the tool call as its actor, so an element's history says which call of which session changed it.
 * Returns follow(event) and idle() (a promise for the queue to drain).
 */
export function createChangeFollower(store, { directoryOf = () => null, record: recordNew = false, maxDepth = 32, maxDirty = 2000, maxCalls = 20, maxPaths = 20000 } = {}) {
  let queue = Promise.resolve()
  let depth = 0
  // other work on the elements, in the same order as the syncs. Bounded: past `maxDepth` waiting jobs, one that may be
  // dropped (a note, a background sync for notes) is, and resolves to null. A change is never dropped (follow, below).
  const run = (fn, { droppable = false } = {}) => {
    if (droppable && depth >= maxDepth) return Promise.resolve(null)
    depth++
    // one line of work for all sessions, on files: not part of the call that asked for it (removed.mjs)
    const job = queue.then(() => freely(fn)).finally(() => depth--)
    queue = job.catch(() => {})
    return job
  }
  const db = store.db ?? store
  const journal = (kind, subject, data) => db.query("INSERT INTO ueg_events(at, kind, subject, data, actor) VALUES (?, ?, ?, ?, ?)").run(Date.now(), kind, subject, JSON.stringify(data), "ueg-coalesced")
  // Syncs the files, those of one call together (a function it moved from one into another is seen as moved). Returns, per
  // file, its tree, its artifact as it was before the sync (a file the last call deleted has none after it) and whether
  // its sync went through.
  const syncFiles = async (files, actorOf) => {
    const byTree = new Map()
    for (const f of files) {
      const t = recordNew ? await treeFor(store, f) : treeOf(store, path.resolve(f))
      if (!t) continue
      const art = db.query("SELECT artifact_id FROM ueg_locations WHERE tree_id = ? AND rel = ?").get(t.tree.id, t.rel)?.artifact_id ?? null
      byTree.set(t.tree.path, [...(byTree.get(t.tree.path) ?? []), { f, rel: t.rel, tree: t.tree.id, art, ok: true }])
    }
    for (const [tree, list] of byTree) {
      const byActor = new Map()
      for (const x of list) byActor.set(actorOf(x.f), [...(byActor.get(actorOf(x.f)) ?? []), x])
      for (const [actor, xs] of byActor) {
        const st = await syncTree(store, tree, { files: xs.map((x) => x.rel), actor }).catch((e) => xs.forEach((x) => ((x.ok = false), (x.error = String(e?.code ?? e?.message ?? e)))))
        // a file the sync could not read is not synced either
        for (const u of st?.unread ?? []) for (const x of xs) if (x.rel === u.rel) (x.ok = false), (x.error = u.why)
        // the list was cut: which of the rest were read is not known, so none is taken as synced
        if (st?.unread_truncated) for (const x of xs) if (x.ok) (x.ok = false), (x.error = "unread_list_truncated")
      }
    }
    return [...byTree.values()].flat()
  }
  // The subject an event about a file is filed under: its artifact (when the graph held it before or holds it now; a
  // forgotten file's events go with it), else its tree (no name written down).
  const subjectOf = (x) => x.art ?? db.query("SELECT artifact_id FROM ueg_locations WHERE tree_id = ? AND rel = ?").get(x.tree, x.rel)?.artifact_id ?? `tree:${x.tree}`
  // A sync that failed is not retried here (the file is synced when next read); a `follow_incomplete` event names the calls,
  // so a call's history does not look complete when it is not (Codex round 6 on UEG).
  const incomplete = (x, calls, omitted = 0) => {
    stats.incomplete++
    journal("follow_incomplete", subjectOf(x), { calls, omitted, error: x.error ?? null })
  }
  // Past the queue's depth a change is not dropped: its files wait in `dirty` with the calls that changed them, and one flush
  // job syncs them. A file one call changed keeps that call as its actor; otherwise it is synced under "ueg-coalesced" and an
  // `attribution_coalesced` event names the calls, and how many were not listed (`omitted`, past `maxCalls` a file). Past
  // `maxDirty` files, the rest of a tree is not listed file by file: the whole tree is synced (hash-driven, every change
  // found, recorded files git does not list included) and the event's subject is the tree. element_history(call) reads
  // these events (coalescedFor), so a call whose changes were merged says so instead of showing nothing.
  const dirty = new Map() // file -> { calls: Set, omitted }
  const dirtyTrees = new Map() // tree path -> { id, calls: Set, omitted, paths: Set (read too: git may not list them), truncated }
  let flushing = false
  const stats = { coalesced: 0, trees: 0, incomplete: 0 }
  const note = (entry, actor) => (entry.calls.size < maxCalls ? entry.calls.add(actor) : entry.omitted++)
  const flush = () => {
    if (flushing) return
    flushing = true
    depth++
    const job = queue.then(async () => {
      flushing = false
      const files = [...dirty]
      const trees = [...dirtyTrees]
      dirty.clear(), dirtyTrees.clear()
      const entryOf = new Map(files)
      const merged = (f) => entryOf.get(f).calls.size !== 1 || entryOf.get(f).omitted > 0
      for (const x of await syncFiles(files.map(([f]) => f), (f) => (merged(f) ? "ueg-coalesced" : [...entryOf.get(f).calls][0]))) {
        const e = entryOf.get(x.f)
        if (!x.ok) incomplete(x, [...e.calls], e.omitted)
        else if (merged(x.f)) {
          const subject = subjectOf(x)
          if (subject.startsWith("tree:") && !x.art) continue // a file the graph never held and does not hold now: nothing to say
          stats.coalesced++
          journal("attribution_coalesced", subject, { calls: [...e.calls], omitted: e.omitted })
        }
      }
      for (const [tree, e] of trees) {
        stats.trees++
        let error = e.truncated ? "paths_not_kept" : null
        try {
          const st = await syncTree(store, tree, { actor: "ueg-coalesced", also: [...e.paths] })
          if (st.unread?.length && !error) error = `unread:${st.unread.length}`
        } catch (err) {
          error = String(err?.code ?? err?.message ?? err)
        }
        // complete only if every changed path was listed and read; otherwise said so
        if (error) stats.incomplete++, journal("follow_incomplete", `tree:${e.id}`, { calls: [...e.calls], omitted: e.omitted, error })
        else stats.coalesced++, journal("attribution_coalesced", `tree:${e.id}`, { calls: [...e.calls], omitted: e.omitted })
      }
    }).finally(() => depth--)
    queue = job.catch(() => {})
  }
  const follow = (event) => {
    if (event?.status !== "completed" || !(CHANGERS.has(String(event?.tool)) || restores(event))) return
    const files = changedFiles(event, directoryOf(event.sessionID))
    if (!files.length) return
    const actor = `tool:${event.tool}@${event.sessionID ?? "?"}/${event.messageID ?? "?"}/${event.callID ?? event.executionID ?? event.id ?? "?"}`
    if (depth < maxDepth) {
      run(async () => {
        for (const x of await syncFiles(files, () => actor)) if (!x.ok) incomplete(x, [actor])
      }).catch(() => {})
      return
    }
    for (const f of files) {
      if (dirty.has(f) || dirty.size < maxDirty) {
        note(dirty.get(f) ?? dirty.set(f, { calls: new Set(), omitted: 0 }).get(f), actor)
        continue
      }
      // too many files waiting: their tree is synced whole (a file in no known tree is read when it is first seen)
      const t = treeOf(store, path.resolve(f))
      if (!t) continue
      const e = dirtyTrees.get(t.tree.path) ?? dirtyTrees.set(t.tree.path, { id: t.tree.id, calls: new Set(), omitted: 0, paths: new Set(), truncated: false }).get(t.tree.path)
      note(e, actor)
      if (e.paths.size < maxPaths) e.paths.add(t.rel)
      else e.truncated = true
    }
    flush()
  }
  return { follow, run, idle: () => queue, depth: () => depth, stats }
}

const READERS = new Set(["read"])
// tools whose command or result names files rather than taking one as input: a shell command, a search (A/B 12-12: the
// local model read and searched mostly through these, and nothing the graph knew reached it)
const NAMERS = new Set(["shell", "bash", "grep", "glob"])
const PATHISH = /(?:\.{0,2}\/)?[\w.@+-]+(?:\/[\w.@+-]+)*\.[A-Za-z0-9]{1,8}\b|(?:\.{0,2}\/)?[\w.@+-]+(?:\/[\w.@+-]+)+/g

/** The existing files a text names (a command line, a search result), resolved in `directory`: at most `most`, in order. */
export function namedFiles(text, directory, { most = 12, scan = 200 } = {}) {
  const out = []
  const seen = new Set()
  for (const m of String(text ?? "").slice(0, 200_000).matchAll(PATHISH)) {
    if (seen.size >= scan || out.length >= most) break
    const raw = m[0]
    if (seen.has(raw)) continue
    seen.add(raw)
    const abs = path.isAbsolute(raw) ? raw : directory ? path.resolve(directory, raw) : null
    if (abs && !out.includes(abs) && isFile(abs)) out.push(abs)
  }
  return out
}
const isFile = (f) => {
  try {
    return fs.statSync(f).isFile()
  } catch {
    return false
  }
}
// same bytes, differs, or not compared (a file too large to read for a note)
const COMPARE_MAX = 16 << 20
const compare = (a, b) => {
  try {
    const sa = fs.statSync(a), sb = fs.statSync(b)
    if (sa.size !== sb.size) return "differs"
    if (sa.size > COMPARE_MAX) return "same size, not compared"
    return fs.readFileSync(a).equals(fs.readFileSync(b)) ? "same bytes" : "differs"
  } catch {
    return "not compared"
  }
}
const treeWords = (db, t) => {
  const roles = db.query("SELECT role FROM ueg_roles WHERE tree_id = ?").all(t.id).map((r) => r.role).filter((r) => r !== "source")
  const what = [t.kind === "release" ? "release copy" : t.branch ? `branch ${t.branch}` : t.head ? `detached at ${String(t.head).slice(0, 8)}` : t.kind, ...roles]
  return `${t.path} (${[...new Set(what)].join(", ")})`
}
const otherCopies = (db, at) => !at.tree.repo_id ? [] :
  db.query("SELECT * FROM ueg_trees WHERE repo_id = ? AND id != ? AND gone_at IS NULL ORDER BY path").all(at.tree.repo_id, at.tree.id)
    .filter((t) => isFile(path.join(t.path, at.rel)))
// the graph holds this file now (indexed, not forgotten: a forgotten file has no location)
const held = (db, at) => !!db.query("SELECT 1 FROM ueg_locations WHERE tree_id = ? AND rel = ?").get(at.tree.id, at.rel)
const indexedTree = (db, id) => !!db.query("SELECT 1 FROM ueg_locations WHERE tree_id = ? LIMIT 1").get(id)

/** The other copies of a file in its repository (worktrees, release copies) that hold the same path: one line, or null. */
export function copiesLine(store, at) {
  const db = store.db ?? store
  if (!held(db, at)) return null
  const here = path.join(at.tree.path, at.rel)
  const others = otherCopies(db, at)
  if (!others.length) return null
  const list = others.slice(0, 6).map((t) => `${treeWords(db, t)}: ${compare(here, path.join(t.path, at.rel))}`)
  return `${at.rel} is in ${treeWords(db, at.tree)} here. The same path in other copies of this repository: ${list.join("; ")}${others.length > 6 ? `; +${others.length - 6} more` : ""}.`
}

/** Files that lie in several copies of one repository (worktrees, release copies): which copies, in one line, or null. */
export function spreadLine(store, ats) {
  const db = store.db ?? store
  const byRepo = new Map()
  for (const at of ats) {
    if (!at.tree.repo_id) continue
    const trees = byRepo.get(at.tree.repo_id) ?? byRepo.set(at.tree.repo_id, new Map()).get(at.tree.repo_id)
    const t = trees.get(at.tree.id) ?? trees.set(at.tree.id, { tree: at.tree, files: new Set() }).get(at.tree.id)
    t.files.add(at.rel)
  }
  const out = []
  for (const [repo, trees] of byRepo) {
    if (trees.size < 2) continue
    const name = db.query("SELECT name FROM ueg_repos WHERE id = ?").get(repo)?.name ?? "one repository"
    const list = [...trees.values()].sort((a, b) => a.tree.path.localeCompare(b.tree.path)).slice(0, 8)
      .map((t) => `${treeWords(db, t.tree)}: ${t.files.size} file${t.files.size === 1 ? "" : "s"}`)
    out.push(`The files named here lie in ${trees.size} copies of repository ${name}: ${list.join("; ")}${trees.size > 8 ? `; +${trees.size - 8} more` : ""}.`)
  }
  return out.length ? out.join(" ") : null
}

// a relation a note may repeat: every pin it rests on is in a source file (no conversation's words reach another session)
const fromSources = (s) => typeof s === "string" && s.startsWith("art:")
const CHANGE_KINDS = new Set(["element_changed", "element_new", "element_born", "element_renamed", "element_moved"])

/** What a change by one tool call did to one file: each changed element, where it is called and named, and its copies. */
export function impactLines(store, at, callID) {
  const db = store.db ?? store
  if (!held(db, at)) return []
  const out = []
  const seen = new Set()
  const where = (id, tree) => {
    const o = locate(store, id, { tree })[0]
    return o ? `${o.rel}:${o.line_from ?? "?"} ${o.path}` : null
  }
  const fileCopies = otherCopies(db, at)
  for (const e of changedBy(store, callID)) {
    if (seen.has(e.element) || !CHANGE_KINDS.has(e.kind)) continue
    // this file's elements only (a call that changed several files gets a note per file)
    const o = locate(store, e.element, { tree: at.tree.id }).find((x) => x.rel === at.rel)
    if (!o) continue
    seen.add(e.element)
    if (seen.size > 5) break
    if (!o.name || !["function", "method", "class"].includes(o.kind)) continue
    const parts = [`${o.path} (${o.rel}:${o.line_from ?? "?"}) ${e.kind === "element_new" || e.kind === "element_born" ? "is new" : "changed"}.`]
    const callers = callersOf(db, { tree_id: at.tree.id, element_id: e.element, name: o.name }).elements ?? []
    if (callers.length) parts.push(`Called from: ${callers.slice(0, 8).map((c) => where(c.element, at.tree.id) ?? `${c.file} ${c.path}`).join(", ")}${callers.length > 8 ? `, +${callers.length - 8} more` : ""}.`)
    const named = R.active(store, e.element, { visible: fromSources }).filter((l) => l.dst === e.element && l.src !== e.element).map((l) => where(l.src, at.tree.id)).filter(Boolean)
    if (named.length) parts.push(`Named in: ${[...new Set(named)].slice(0, 6).join(", ")}.`)
    // what is observed, no more: where the graph has read this element in other checkouts, and the same file there
    const seenIn = treesOf(store, e.element).filter((t) => t.id !== at.tree.id).map((t) => {
      const c = locate(store, e.element, { tree: t.id })[0]
      return c ? `${path.join(t.path, c.rel)}:${c.line_from ?? "?"}` : null
    }).filter(Boolean)
    const sameFile = fileCopies.map((t) => path.join(t.path, at.rel)).filter((p) => !seenIn.some((x) => x.startsWith(p + ":")))
    if (seenIn.length) parts.push(`This call did not change its copies at: ${seenIn.slice(0, 4).join(", ")}.`)
    if (sameFile.length) parts.push(`Nor the same file in: ${sameFile.slice(0, 4).join(", ")}${sameFile.length > 4 ? `, +${sameFile.length - 4} more` : ""}.`)
    out.push(parts.join(" "))
  }
  return out
}

/**
 * UEG in the agent's own file tools (SPEC §5 上下文注入, §13 Trace: a tool's result is tied to the elements it read and changed),
 * for any model, without it choosing an element tool. After a completed read or change of a file:
 * - a file in a tree the graph has indexed gets one short note when there is something to say: its other copies (worktrees,
 *   release copies) and, for a change, what depends on the elements this call changed in it. The call waits for that note at
 *   most `wait` ms, and only for a one-file sync (the changed file is synced by the follower, with the call as its actor).
 * - a file in a repository not recorded yet, or a tree not synced whole by this process, is recorded and synced in the
 *   background (a neutral actor), not on the call's path: its notes come with later calls.
 * Only a session that may write Memory (`mayRecord`) records or syncs; any session may get a note from what is indexed. A note
 * is said once per session. The backlog is bounded: past `maxPending` background jobs, more are not queued.
 */
export function createElementNotes(store, { follower, directoryOf = () => null, wait = 2500, maxPending = 4, maxSaid = 300, maxSessions = 200, worked = null, locate = treeFor } = {}) {
  const db = store.db ?? store
  const told = new Map()
  const whole = new Set() // trees synced whole by this process (marked after success)
  const busy = new Set() // trees with a whole sync queued
  let pending = 0
  const once = (sid, text) => {
    let s = told.get(sid)
    if (!s) {
      if (told.size >= maxSessions) told.delete(told.keys().next().value)
      told.set(sid, (s = new Set()))
    }
    if (s.has(text)) return false
    if (s.size >= maxSaid) s.delete(s.values().next().value)
    s.add(text)
    return true
  }
  const background = (key, fn) => {
    if (busy.has(key) || pending >= maxPending) return
    busy.add(key), pending++
    follower.run(fn, { droppable: true }).catch(() => {}).finally(() => (busy.delete(key), pending--))
  }
  // the tree counts as wholly synced only if its listing was complete (a directory that could not be listed: tried again)
  const syncWhole = async (treePath, id) => {
    const st = await syncTree(store, treePath, { actor: "ueg-notes" })
    // whole only if everything was listed and read (a file too large to hash stays so: not a reason to try again)
    // and a tree with too many files is as whole as it gets: asked again, all of them would be listed again
    if (!st.too_many_files && (st.listing_incomplete || st.unread_truncated || st.unread?.some((u) => u.why !== "too_large"))) return
    if (whole.size > 5000) whole.clear()
    whole.add(id)
  }
  const wholeSync = (treePath, id) => background(id, () => syncWhole(treePath, id))
  const note = async function note(event, { mayRecord = true } = {}) {
    if (event?.status !== "completed" || !event.result) return
    const tool = String(event.tool)
    const changing = CHANGERS.has(tool)
    const naming = NAMERS.has(tool)
    if (!changing && !READERS.has(tool) && !naming) return
    const dir = directoryOf(event.sessionID)
    const deadline = Date.now() + wait
    // the call waits for its note at most `wait` ms in all: recording a repository first seen, one file's sync, the note
    const within = (promise, expired = null) => {
      let timer
      return Promise.race([Promise.resolve(promise).catch(() => null), new Promise((r) => (timer = setTimeout(r, Math.max(0, deadline - Date.now()), expired)))]).finally(() => clearTimeout(timer))
    }
    // the files this call was about. A file tool: its path. A command or a search: the files its command names (treated as
    // read, at most 3) and the files its result names (only placed: which copy of the repository each lies in).
    let files
    let placed = []
    if (naming) {
      const input = event.input ?? {}
      const shell = tool === "shell" || tool === "bash"
      files = shell ? namedFiles([input.command, input.cwd].filter((x) => typeof x === "string").join(" "), dir, { most: 3 }) : []
      const text = (event.result.content ?? []).filter((c) => c?.type === "text" && typeof c.text === "string").map((c) => c.text).join("\n")
      placed = namedFiles(text, dir, { most: 24 }).filter((f) => !files.includes(f))
    } else files = changedFiles(event, dir).filter(isFile).slice(0, 5)
    if (!files.length && !placed.length) return
    const callID = event.callID ?? event.executionID ?? event.id
    const actor = `tool:${tool}@${event.sessionID ?? "?"}/${event.messageID ?? "?"}/${callID ?? "?"}`
    // a repository seen for the first time is recorded now (git and the release folders beside it: no file is read), so the
    // first read already says which copy this is (A/B 12-12: the note used to come only with a later call, after the model
    // had chosen its file); its files are synced whole in the background
    let recorded = 0
    const place = async (f) => {
      let at = treeOf(store, path.resolve(f))
      if (!at && mayRecord && recorded < 2 && Date.now() < deadline) {
        recorded++
        // The note has a deadline. A first discovery already in flight can still
        // finish after it. Reserve bounded background work in admission order,
        // without mutating the expired note or looking the repository up twice.
        const lookup = locate(store, f, { near: true })
        const expired = Symbol()
        at = await within(lookup, expired)
        if (at === expired) {
          background("lookup:" + path.resolve(f), async () => {
            const found = await lookup
            if (!found || whole.has(found.tree.id) || busy.has(found.tree.id)) return
            await syncWhole(found.tree.path, found.tree.id)
          })
          return null
        }
      }
      return at
    }
    const ready = []
    for (const f of files) {
      const at = await place(f)
      if (at) ready.push(at)
    }
    const spread = []
    for (const f of placed) {
      const at = await place(f)
      if (at) spread.push(at)
    }
    if (ready.length) worked?.(event.sessionID, ready.at(-1).tree)
    if (!ready.length && !spread.length) return
    // a note no one waits for any more is not made (the job may start long after the call returned)
    const job = follower.run(async () => {
      if (Date.now() > deadline) return null
      const lines = []
      for (const at of ready) {
        const abs = path.join(at.tree.path, at.rel)
        // a read: this file synced now (a change was synced by the follower, with this call as its actor)
        if (!changing && mayRecord) await syncTree(store, at.tree.path, { files: [at.rel], actor })
        const gone = forgottenAt(store, abs)
        if (gone != null) {
          // nothing the graph kept is said (it kept nothing); the request itself is, where the file is read again
          if (!changing) lines.push(`${at.rel} was forgotten at the user's request on ${new Date(gone).toISOString().slice(0, 10)}: Memory keeps nothing from it and does not index it. What this call read from it is in this conversation again: do not repeat or use it unless the user asks for this file again.`)
          continue
        }
        const copies = copiesLine(store, at)
        if (copies) lines.push(copies)
        if (changing) lines.push(...impactLines(store, at, callID))
      }
      const where = spreadLine(store, [...ready, ...spread])
      if (where) lines.push(where)
      return lines
    }, { droppable: true })
    const lines = await within(job)
    // the rest of the tree, once per process, after this note and off the call's path (so callers in other files are known)
    if (mayRecord) for (const at of [...ready, ...spread]) if (!whole.has(at.tree.id)) wholeSync(at.tree.path, at.tree.id)
    const said = (lines ?? []).filter((l) => once(event.sessionID ?? "", l))
    if (!said.length) return
    event.result = { ...event.result, content: [...(event.result.content ?? []), { type: "text", text: said.map((l) => `[elements] ${l}`).join("\n") }] }
  }
  return note
}

// `where`: an element with no byte range is located inside its file (a PDF block: page and box in points; a slide shape: slide,
// shape id and name, offset and size in EMU; a sheet; an image region; a time range of a stream)
const brief = (e) => ({ element: e.element, kind: e.kind, path: e.path, lines: e.lines, hash: e.hash, ...(e.state !== "active" ? { state: e.state } : {}), ...(e.sig ? { sig: e.sig } : {}), ...(e.loc ? { where: e.loc } : {}) })

// An element is one identity across the worktrees (and release copies) of a repository. In a repository with more than one,
// the tools hand out a handle that names the copy the id was read from: `el:<id>@<tree>` (the tree id without its prefix). Given a
// handle, a tool works on that copy; given the bare id, it chooses one from evidence (choose, below). The part before @ is the
// element: relations, pins and history are the same for every copy.
const HANDLE = /^(el:[\w-]{16})@([0-9a-f]{16})$/
const BARE = /^el:[\w-]{16}$/
function withHandles(editor, store, result, refuse) {
  return {
    add(def) {
      return editor.add({
        ...def,
        async execute(input, host) {
          // in: handles to ids; the first handle's tree is the copy meant (as `tree`, or for a tool that reads a project, as its
          // `path`, unless one is given)
          let handleTree = null
          const strip = (v) => {
            if (typeof v === "string") {
              const m = v.match(HANDLE)
              if (!m) return v
              handleTree ??= `tree:${m[2]}`
              return m[1]
            }
            return Array.isArray(v) ? v.map(strip) : v
          }
          const plain = Object.fromEntries(Object.entries(input ?? {}).map(([k, v]) => [k, strip(v)]))
          const treeRow = handleTree ? store.db.query("SELECT id, path FROM ueg_trees WHERE id = ? AND gone_at IS NULL").get(handleTree) : null
          if (handleTree && !treeRow) throw refuse(`${handleTree} (from an element handle) is not a known tree now`, "not_found")
          const r = await def.execute({ ...plain, ...(treeRow && !plain.tree && def.input?.properties?.tree ? { tree: treeRow.path } : {}), ...(treeRow && !plain.path && !def.input?.properties?.tree && def.input?.properties?.path ? { path: treeRow.path } : {}) }, host)
          if (!r || typeof r !== "object" || !("output" in r)) return r
          // out: every element id read in a tree, and in more than one, becomes that copy's handle
          const trees = new Map()
          const treesOfId = (id) => trees.get(id) ?? trees.set(id, treesOf(store, id)).get(id)
          // a tree whose repository has other live trees (worktrees, release copies): its elements may be in those too, now or
          // once they are read, so their ids are always this copy's handles there
          // which of the ids in the output are in which trees: one query for all of them
          const ids = new Set()
          const collect = (v) => (typeof v === "string" ? BARE.test(v) && ids.add(v) : Array.isArray(v) ? v.forEach(collect) : v && typeof v === "object" && Object.values(v).forEach(collect))
          collect(r.output)
          const located = new Set()
          const list = [...ids]
          for (let i = 0; i < list.length; i += 400) {
            const part = list.slice(i, i + 400)
            for (const row of store.db.query(`SELECT DISTINCT o.element_id AS e, l.tree_id AS t FROM ueg_occurrences o JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
                WHERE o.element_id IN (${part.map(() => "?").join(",")})`).all(...part)) located.add(`${row.e} ${row.t}`)
          }
          const inTree = (id, tree) => located.has(`${id} ${tree}`)
          const sev = new Map()
          const several = (tree) => sev.get(tree) ?? sev.set(tree, (store.db.query("SELECT COUNT(*) AS n FROM ueg_trees WHERE gone_at IS NULL AND repo_id = (SELECT repo_id FROM ueg_trees WHERE id = ?)").get(tree)?.n ?? 0) > 1).get(tree)
          const idByPath = new Map()
          const treeIdOf = (p) => idByPath.get(p) ?? idByPath.set(p, store.db.query("SELECT id FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(p)?.id ?? null).get(p)
          const fallback = treeRow?.id ?? (typeof plain.element === "string" && treesOfId(plain.element).length === 1 ? treesOfId(plain.element)[0].id : null)
          const qualify = (v, tree) => {
            if (typeof v === "string") {
              if (!tree || !BARE.test(v)) return v
              return several(tree) && inTree(v, tree) ? `${v}@${tree.slice(5)}` : v
            }
            if (Array.isArray(v)) return v.map((x) => qualify(x, tree))
            if (v && typeof v === "object") {
              const here = typeof v.tree === "string" ? (treeIdOf(v.tree) ?? tree) : tree
              return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, qualify(x, here)]))
            }
            return v
          }
          return result(r.title, qualify(r.output, fallback))
        },
      })
    },
  }
}

/**
 * Register the tools. `deps`: { memory (its store at memory.store), roleNow(host), requireWriter(host), refuse(msg, code),
 * result(title, value), generate (optional: (prompt) → text, the host's model for explanations) }.
 */
/**
 * The project map the host gives an engineering session before its model has asked for anything (SPEC §14 项目理解; A/B 12-12:
 * project_map was called at the start of a session and was empty, element tools were never called): the repositories under
 * the session's folder, their worktrees and release copies, read from git and the release manifests (no file content).
 * prepare() records them once per folder per process (the request that begins it waits at most `wait` ms) and syncs their files in the background;
 * text() is a short, stable block: it changes only when a tree, a branch, a HEAD or a role does.
 */
export function createOrientation(store, { directoryOf = () => null, follower = null, synced = null, wait = 800, maxTrees = 12, maxChars = 1600 } = {}) {
  const seen = new Map() // folder → promise of its first observation
  const real = (p) => {
    try {
      return fs.realpathSync(p)
    } catch {
      return null
    }
  }
  const inside = (root, p) => p === root || p.startsWith(root + "/")
  const tops = new Map() // folder → the repository top it lies in, or "" (asked of git once)
  const topOf = (root) => {
    if (!tops.has(root)) {
      if (tops.size > 200) tops.delete(tops.keys().next().value)
      const t = git(root, ["rev-parse", "--show-toplevel"])?.trim()
      tops.set(root, t ? real(t) ?? "" : "")
    }
    return tops.get(root)
  }
  // a session inside one repository: that repository's copies wherever they are; a folder of projects: what lies under it
  const scope = (root) => {
    const db = store.db ?? store
    const top = topOf(root)
    const map = workspaceMap(store)
    const mine = top ? db.query("SELECT repo_id FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(top)?.repo_id : null
    if (mine) return map.repos.filter((r) => r.id === mine)
    return map.repos.map((r) => ({ ...r, trees: r.trees.filter((t) => inside(root, t.path)) })).filter((r) => r.trees.length)
  }
  async function prepare(sessionID, { mayRecord = true } = {}) {
    const dir = directoryOf(sessionID)
    const root = dir && real(dir)
    if (!root || !mayRecord || broad(root)) return
    // waited for once: a scan that took longer than that is told by the request after it is done, not waited for at each until then
    const first = !seen.has(root)
    if (first) {
      if (seen.size > 200) seen.delete(seen.keys().next().value)
      // one for all who ask for this folder, and it reads files and git, no conversation (removed.mjs)
      seen.set(root, freely(async () => {
        // the folder itself may be inside a repository (the usual case) or hold several (a workspace root)
        const top = topOf(root)
        // a folder of projects: only the repositories a short walk finds (two levels, capped); never a whole disk
        const roots = top ? [top] : nearRepos(root)
        if (!roots.length) return
        record(store, await observe({ roots, depth: 0, releaseRoots: releaseRootsNear(top || root), procRoot: "/nonexistent" }))
        // their files, off the turn's path, so the first read already has its note and callers are known
        if (follower) for (const t of scope(root).flatMap((r) => r.trees).slice(0, maxTrees))
          follower.run(async () => (await syncTree(store, t.path, { actor: "ueg-orientation" }), t.path === top && synced?.(t.path, sessionID)), { droppable: true }).catch(() => {})
      }).catch(() => {}))
    }
    if (!first) return
    let timer
    await Promise.race([seen.get(root), new Promise((r) => (timer = setTimeout(r, wait)))])
    clearTimeout(timer)
  }
  function text(sessionID) {
    const dir = directoryOf(sessionID)
    const root = dir && real(dir)
    if (!root) return null
    const repos = scope(root)
    const trees = repos.flatMap((r) => r.trees)
    // one plain checkout with nothing beside it: nothing to say that `git status` does not
    if (trees.length < 2 && !trees.some((t) => t.roles.some((r) => r.role !== "source"))) return null
    const top = topOf(root)
    const roled = (t) => t.roles.some((r) => r.role !== "source")
    const words = (t) => {
      const roles = t.roles.map((r) => r.role).filter((r) => r !== "source")
      const what = [t.path === top ? "this session's checkout" : null, t.kind === "release" ? "release copy" : t.branch ? `branch ${t.branch}` : "detached", t.head ? `@${String(t.head).slice(0, 8)}` : null, ...roles].filter(Boolean)
      // under the session's folder: relative; elsewhere on the machine: the whole path
      return `${inside(root, t.path) ? path.relative(root, t.path) || "." : t.path} (${[...new Set(what)].join(", ")})`
    }
    const lines = [`[workspace] ${root} ${top ? "is in a repository with these copies" : "holds"} (from git and release manifests; project_map shows the evidence):`]
    let listed = 0
    for (const r of repos) {
      // which copies are named when there are many: this session's checkout, the ones with a role (deployed, running, a
      // release), then by path; shown with the session's checkout first, the rest by path
      const byPath = (a, b) => a.path.localeCompare(b.path)
      const pick = [...r.trees].sort((a, b) => (b.path === top) - (a.path === top) || roled(b) - roled(a) || byPath(a, b))
        .slice(0, Math.max(1, Math.min(maxTrees - listed, top ? 6 : maxTrees)))
      const part = pick.sort((a, b) => (b.path === top) - (a.path === top) || byPath(a, b))
      const order = r.trees
      listed += part.length
      lines.push(`- repository ${r.name}: ${part.map(words).join("; ")}${part.length < order.length ? `; +${order.length - part.length} more (project_map lists them)` : ""}`)
      if (listed >= maxTrees) break
    }
    if (trees.length > 1) lines.push("The same path exists in several of these copies and may differ between them: read and change the copy the task is about, and say which.")
    const out = lines.join("\n")
    return out.length > maxChars ? out.slice(0, maxChars - 1) + "…" : out
  }
  return { prepare, text }
}

export function registerUegTools(editor, { memory, requireWriter, refuse, result, generate = null, modelOf = () => null, directoryOf = () => null, idle = null, readerOf = null, files = null, search = null }) {
  const store = memory.store
  attach(store)
  editor = withHandles(editor, store, result, refuse)
  // a relative path is the session's (its folder), never the server process's working directory
  const where = (p, host) => (path.isAbsolute(String(p)) ? String(p) : path.resolve(directoryOf(host?.sessionID) ?? process.cwd(), String(p)))
  // where each session last saw each element (file_elements, element_read, element_context): an id from a listing of the
  // hotfix worktree means the hotfix copy, though the id is one across worktrees (acceptance probe P14)
  const seenIn = new Map() // sessionID → Map(element → tree paths, most recent last)
  const saw = (host, tree, elements) => {
    if (!host?.sessionID || !tree) return
    const m = seenIn.get(host.sessionID) ?? seenIn.set(host.sessionID, new Map()).get(host.sessionID)
    for (const e of elements) {
      const trees = (m.get(e) ?? []).filter((t) => t !== tree)
      m.delete(e), m.set(e, [...trees.slice(-7), tree])
    }
    while (m.size > 50000) m.delete(m.keys().next().value)
    while (seenIn.size > 200) seenIn.delete(seenIn.keys().next().value)
  }
  /**
   * The worktree to read or edit an element in. One element is one identity across the worktrees of a repository, so the
   * tree is decided from evidence, never guessed: the one named; else the only one holding it; else the only one whose copy
   * has the hash given; else the one this session last saw it in; else the session's own; else refused, listing them.
   */
  const choose = (element, input, host, { edit = false } = {}) => {
    if (input.tree) {
      const t = treeOf(store, where(input.tree, host))
      if (!t) throw refuse(`${input.tree} is in no known tree`, "not_found")
      return { tree: t.tree, why: "named" }
    }
    const trees = treesOf(store, element)
    if (trees.length <= 1) return { tree: trees[0] ?? null, why: "only copy" }
    let cands = trees
    let skipped = []
    if (input.hash) {
      const ids = new Set(locate(store, element).filter((o) => o.raw_hash === input.hash).map((o) => o.tree_id))
      if (ids.size) cands = trees.filter((t) => ids.has(t.id))
    }
    // an edit never lands in a release copy (a sealed build) by inference: only when it is named, or release_copy is given
    if (edit && !input.release_copy && cands.some((t) => t.kind !== "release")) skipped = cands.filter((t) => t.kind === "release"), (cands = cands.filter((t) => t.kind !== "release"))
    const out = (tree, why) => ({ tree, why, skipped })
    if (cands.length === 1) return out(cands[0], cands.length < trees.length ? "the only worktree copy with the hash given" : "only copy")
    const last = (seenIn.get(host?.sessionID)?.get(element) ?? []).findLast((p) => cands.some((t) => t.path === p))
    if (last) return out(cands.find((t) => t.path === last), "where this session last listed or read it")
    const dir = directoryOf(host?.sessionID)
    const mine = dir ? treeOf(store, dir)?.tree : null
    if (mine && cands.some((t) => t.id === mine.id)) return out(mine, "this session's worktree")
    throw refuse(`${element} is in ${cands.length} worktrees (${cands.map((t) => t.path).join(", ")}): give tree (the path file_elements showed) to say which`, "ambiguous_tree")
  }
  const pickTree = (element, input, host) => choose(element, input, host).tree
  // What the graph keeps of a file is that file's content: whoever may not read the file now gets none of it, and only who may
  // edit it writes it. Core's own rules decide, per file and per call (`files`, the host's permission.files): a permission
  // taken back holds for what was indexed while it stood.
  const mayUse = async (host, list, opts = {}) => {
    const want = [...new Set(list)]
    return new Set(!files ? want : want.length ? await files(host, want, opts) : [])
  }
  /** The file of the copy of an element a tool is about to use: allowed (the user is asked where the rules say ask) or refused. */
  const needElement = async (host, element, { tree = null, access = "read" } = {}) => {
    const file = filesOf(store, element, { tree })[0]
    if (file) await needFile(host, file, access)
  }
  const needFile = async (host, file, access = "read") => {
    if (!(await mayUse(host, [file], { access, ask: true })).has(file)) throw refuse(`This session may not ${access} ${file}: its permissions, or the user, said no. Nothing kept from it is given either.`, "permission_denied")
  }
  const actorOf = (host) => `agent:${host?.agent ?? "unknown"}@${host?.sessionID ?? "?"}`

  editor.add({
    name: "project_map",
    description:
      "The projects on this machine as they are: repositories, their worktrees (branch, HEAD, uncommitted changes), release folders and which build of which commit is deployed or running, each role with its evidence. " +
      "Give `path` to see the repository holding it with the release folders beside it (read now from git, release manifests, `current` links and the running processes); a release folder (or releases/current) shows that build, its commit, its repository and whether it is deployed or a candidate; a folder of projects shows every repository under it. No path: this session's folder, read now. all:true shows everything recorded on this machine.",
    input: { type: "object", additionalProperties: false, properties: { path: { type: "string" }, refresh: { type: "boolean" }, all: { type: "boolean" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory", readOnly: true },
    async execute(input, host) {
      // no path: the folder this session works in, read now (A/B 12-12: "what is recorded" was empty at the start of every
      // session, and the model went back to ls and git); everything recorded only when asked for
      const here = input.path ? null : directoryOf(host?.sessionID)
      if (!input.path && (input.all || !here)) return result("Projects", workspaceMap(store))
      const abs = input.path ? where(input.path, host) : here
      if (!fs.existsSync(abs)) throw refuse(`${input.path ?? abs} does not exist`, "not_found")
      const top = git(fs.statSync(abs).isDirectory() ? abs : path.dirname(abs), ["rev-parse", "--show-toplevel"])?.trim()
      const release = top ? null : releaseFolderOf(abs)
      if (top) {
        // a repository: its worktrees, and the release folders beside it (which of them were built from it, which is deployed)
        if (input.refresh || !treeOf(store, abs)) record(store, await observe({ roots: [top], depth: 0, releaseRoots: releaseRootsNear(top) }))
        const t = treeOf(store, abs)
        return result("Project", { ...workspaceMap(store, { repo: t?.tree.repo_id }), ...(t ? { here: { tree: t.tree.path, kind: t.tree.kind, rel: t.rel } } : {}) })
      }
      if (release) {
        // a release folder (or a file in one; `current` resolves to the release it names): the build, its commit, the
        // repository it was built from, whether it is deployed or a candidate
        const releasesDir = path.dirname(release)
        record(store, await observe({ roots: [], releaseRoots: [releasesDir], depth: 0 }))
        const t = treeOf(store, release)
        return result("Release", { ...workspaceMap(store, { repo: t?.tree.repo_id ?? null }), release: t ? { tree: t.tree.path, repo: t.tree.repo_id, commit: t.tree.head, roles: t.roles, ...(path.resolve(abs) !== release ? { asked: abs, resolves_to: release } : {}) } : null })
      }
      // a folder holding projects (a workspace root): every repository and release folder under it
      if (fs.statSync(abs).isDirectory()) {
        record(store, await observe({ roots: [abs], depth: 3, releaseRoots: releaseRootsNear(abs) }))
        const real = fs.realpathSync(abs)
        const m = workspaceMap(store)
        const inside = (p) => p === real || p.startsWith(real + "/")
        // only what lies under the folder asked about: a repository's trees elsewhere are counted, not listed
        const repos = m.repos.filter((r) => r.trees.some((t) => inside(t.path))).map((r) => {
          const mine = r.trees.filter((t) => inside(t.path))
          return { ...r, trees: mine, ...(mine.length < r.trees.length ? { trees_elsewhere: r.trees.length - mine.length } : {}) }
        })
        return result("Projects under " + (input.path ?? abs), { repos, unlinked: m.unlinked.filter((t) => inside(t.path)) })
      }
      throw refuse(`${input.path ?? abs} is in no git repository or release folder`, "not_found")
    },
  })

  editor.add({
    name: "file_elements",
    description:
      "The elements of a file as it is now: functions, classes, sections, paragraphs, keys, PDF pages and blocks, slides, sheets, an image, media streams; each with a stable element id that survives edits, lines and a hash. " +
      "Use the ids with element_read, element_context and element_edit. An id with @ (el:…@…) is an element that is in several worktrees or release copies, as it is in this one: the tools then work on this copy; the part before @ is the element itself. Coverage says what the parser could read.",
    input: { type: "object", additionalProperties: false, required: ["path"], properties: { path: { type: "string" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory", readOnly: true },
    async execute(input, host) {
      await needFile(host, where(input.path, host))
      const o = await outline(store, where(input.path, host), { folder: true })
      // a file that was read in part, or is locked, has a reason beside its (perhaps no) elements; only one not found has none
      if (!o.elements) throw refuse(`${input.path}: ${o.error}`, "not_found")
      saw(host, o.tree, o.elements.map((e) => e.element))
      return result(o.file, { tree: o.tree, file: o.file, artifact: o.artifact, revision: o.revision, adapter: o.adapter, coverage: o.coverage, ...(o.error ? { error: o.error } : {}), elements: o.elements.map(brief) })
    },
  })

  editor.add({
    name: "element_read",
    description:
      "One element as the file holds it now (text, lines, hash) and its header: what the parser, git and the workspace say about it, its links, and explanations with their author and status (unverified, verified, disputed). Explanations are not facts until verified.",
    input: { type: "object", additionalProperties: false, required: ["element"], properties: { element: { type: "string" }, tree: { type: "string", description: "The worktree (as file_elements showed it), when the element is in several." } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory", readOnly: true },
    async execute(input, host) {
      const t = pickTree(input.element, input, host)
      await needElement(host, input.element, { tree: t?.id ?? null })
      let r = readNow(store, input.element, { tree: t?.id ?? null })
      if (r.why === "outdated" && r.at) await syncTree(store, r.at.tree_path, { files: [r.at.rel], actor: "ueg-tool" }), (r = readNow(store, input.element, { tree: t?.id ?? null }))
      if (!r.bytes) throw refuse(`${input.element}: ${r.why}`, r.why === "gone" ? "not_found" : r.why)
      saw(host, r.at.tree_path, [r.at.element_id])
      const h = header(store, { tree: r.at.tree_path, rel: r.at.rel, element: r.at.element_id, reader: readerOf?.(host) ?? null })
      const located = !!r.located
      return result(r.at.path, {
        element: r.at.element_id, file: r.at.rel, tree: r.at.tree_path, lines: [r.at.line_from, r.at.line_to], hash: r.at.raw_hash,
        ...(r.at.detail && JSON.parse(r.at.detail).loc ? { where: JSON.parse(r.at.detail).loc } : {}),
        text: located && !/^(block|paragraph|section|shape|notes|table|key|sheet|text|cue|chapter)$/.test(r.at.kind) ? null : r.bytes.toString("utf8").slice(0, 200000),
        header: h?.element ?? null, file_header: h ? { parse: h.parse, repository: h.repository, roles: h.roles, last_commit: h.last_commit } : null,
      })
    },
  })

  editor.add({
    name: "element_context",
    description:
      "What to read for a task: the elements that matter for `query` in the project at `path`, found by name, by meaning (say what it does, in any words) and by following calls, containment and verified links from there, within a size budget. Each says why it is there and carries its hash; text is read now.",
    input: { type: "object", additionalProperties: false, required: ["query"], properties: { query: { type: "string" }, path: { type: "string" }, elements: { type: "array", items: { type: "string" } }, budget: { type: "number" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory", readOnly: true },
    async execute(input, host) {
      let tree = null
      if (input.path) {
        const t = await treeFor(store, where(input.path, host))
        if (!t) throw refuse(`${input.path} is in no known tree`, "not_found")
        tree = t.tree.path
        await syncTree(store, tree, { actor: "ueg-tool" })
      }
      const ask = { tree, query: input.query, seeds: input.elements ?? [], budget: Math.min(Math.max(Number(input.budget) || 24000, 1000), 200000) }
      // which files the walk comes to is known only by walking: walk, ask Core about the files it came to, walk again without
      // the ones refused; what is still unknown after a few rounds is left out. A seed is asked for, the rest never is.
      const known = new Map()
      const learn = async (list, opts) => {
        const ok = await mayUse(host, list, opts)
        for (const f of list) known.set(f, ok.has(f))
      }
      await learn([...new Set(ask.seeds.flatMap((e) => filesOf(store, e, { tree: tree ? treeOf(store, tree)?.tree.id : null }).slice(0, 1)))], { ask: true })
      let found = []
      if (search && tree && !ask.seeds.length) {
        let mayRecord = true
        try { requireWriter(host) } catch { mayRecord = false }
        const reader = readerOf?.(host)
        // a search that fails leaves the words to start from
        found = await search({ tree, query: input.query, sessionID: host?.sessionID, mayRecord, visible: reader ? reader.session : () => false, readable: (list) => mayUse(host, list) }).catch(() => [])
      }
      let c
      for (let round = 0; ; round++) {
        const met = new Set()
        c = context(store, { ...ask, found, may: (f) => known.get(f) ?? (met.add(f), round < 4) })
        if (!met.size || round >= 4) break
        await learn([...met])
      }
      if (tree) saw(host, tree, c.given.map((g) => g.element))
      return result("Context", c)
    },
  })

  editor.add({
    name: "element_edit",
    description:
      "Change one element of a file precisely: replace `old` with `text` inside it (old must occur once there), or give its whole `replacement`. The `hash` you read (file_elements, element_read, element_context) is required: an element changed since is refused. When the element is in several worktrees, `tree` says which. " +
      "The result is parsed before writing and refused when it breaks the file or changes anything outside the element; it is written only if the file is unchanged since, then read back and confirmed. PDF, Office, images and other formats without a byte-exact parser are refused.",
    input: {
      type: "object", additionalProperties: false, required: ["element", "hash"],
      properties: { element: { type: "string" }, hash: { type: "string" }, tree: { type: "string" }, release_copy: { type: "boolean", description: "true to edit a copy inside a release folder (a sealed build) on purpose" }, old: { type: "string" }, text: { type: "string" }, replacement: { type: "string" }, dry_run: { type: "boolean" } },
    },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "edit", readOnly: false },
    async execute(input, host) {
      if (!input.hash) throw refuse("Give the hash you read: an edit without it could overwrite a change made since.", "invalid_arguments")
      const c = choose(input.element, input, host, { edit: true })
      const t = c.tree
      // a release folder is a sealed build of a commit (deployed, or a candidate): a change belongs in the source, not there
      const at = t ?? treesOf(store, input.element)[0]
      if (at?.kind === "release" && !input.release_copy) {
        const roles = store.db.query("SELECT role FROM ueg_roles WHERE tree_id = ?").all(at.id).map((r) => r.role)
        throw refuse(`${at.path} is a release folder (${roles.join(", ") || "release"}, built from ${at.head ?? "an unknown commit"}): edit the source worktree instead, or give release_copy: true to change this copy on purpose`, "release_copy")
      }
      await needElement(host, input.element, { tree: t?.id ?? null, access: input.dry_run ? "read" : "edit" })
      const r = await editElement(store, { element: input.element, tree: t?.path ?? null, expect: input.hash, old: input.old ?? null, text: input.text ?? null, replacement: input.replacement ?? null, actor: actorOf(host), dryRun: !!input.dry_run })
      if (!r.ok) throw refuse(`${r.code}: ${r.message}`, String(r.code).toLowerCase())
      // the element is in several places: say which copy this was and why, and which copies with these bytes were left alone
      if (treesOf(store, input.element).length > 1) {
        r.tree = t?.path ?? null
        r.tree_chosen = c.why
        if (c.skipped?.length) r.warning = `not changed: the same element in release folder${c.skipped.length > 1 ? "s" : ""} ${c.skipped.map((x) => x.path).join(", ")} (a sealed build); give tree and release_copy: true to change ${c.skipped.length > 1 ? "one" : "it"}`
      }
      return result(r.dryRun ? "Checked (not written)" : "Edited and confirmed", r)
    },
  })

  editor.add({
    name: "element_link",
    description:
      "Link what an element names as code (in backticks, called, or an identifier) to the element of that name in its worktree (read whole first), pinned at both ends and verified by the bytes. " +
      "A file named on the same line chooses among definitions; one defined elsewhere than the file named is linked and reported under contradictions. A name defined more than once and not chosen is reported (ambiguous), and a link made for it before is withdrawn. Files named are reported under files; links held already under already.",
    input: { type: "object", additionalProperties: false, required: ["element"], properties: { element: { type: "string" }, tree: { type: "string", description: "The worktree, when the element is in several." } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory_write", readOnly: false },
    async execute(input, host) {
      requireWriter(host)
      const t = pickTree(input.element, input, host)
      await needElement(host, input.element, { tree: t?.id ?? null })
      return result("Links", { ...(t ? { tree: t.path } : {}), ...(await linkMentions(store, { element: input.element, tree: t?.id ?? null, actor: actorOf(host) })) })
    },
  })

  editor.add({
    name: "element_explain",
    description:
      "An explanation of an element (what it is for), made once per version of its bytes and cited to them; returned with its author and status (unverified until someone other than its author checks it with element_verify). Reuses a current explanation instead of asking a model again.",
    input: { type: "object", additionalProperties: false, required: ["element"], properties: { element: { type: "string" }, field: { type: "string", enum: ["purpose", "usage", "caution", "summary", "role"] } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory_write", readOnly: false },
    async execute(input, host) {
      requireWriter(host)
      if (!generate) throw refuse("No model is available to explain with here.", "unavailable")
      await needElement(host, input.element)
      // the model the request actually went to (Memory's), for the session that asked: neither may verify it (headers.mjs)
      let used = null
      const h = await explainOnDemand(store, {
        element: input.element, field: input.field ?? "purpose", author: () => `model:${used ?? "?"} for ${actorOf(host)}`,
        explain: (text, at) => generate(`In two sentences, say what this ${at.kind} \`${at.path}\` in ${at.file} is for. Only what the code below shows.\n\n${text.slice(0, 12000)}`, (m) => (used = m)),
      })
      return result(h.cached ? "Explanation (kept)" : "Explanation (new, unverified)", h)
    },
  })

  editor.add({
    name: "element_verify",
    description:
      "Check an explanation (from element_read or element_explain) against the source it cites: read the cited text, then say whether it holds, with a `quote` from that text that shows it. Not by its own author.",
    input: { type: "object", additionalProperties: false, required: ["header", "holds", "quote"], properties: { header: { type: "string" }, holds: { type: "boolean" }, quote: { type: "string" }, why: { type: "string" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory_write", readOnly: false },
    async execute(input, host) {
      requireWriter(host)
      const subject = subjectOf(store, input.header)
      if (subject?.startsWith("el:")) await needElement(host, subject)
      const r = await verifyHeader(store, input.header, {
        // the session's model as Core recorded it (headers.mjs refuses a verifier whose model is not known)
        verifier: `model:${modelOf(host?.sessionID) ?? "?"} for ${actorOf(host)}`,
        // the verdict counts only with a quote that is in the cited source as it is now
        judge: async (_claim, texts) => ({ holds: !!input.holds && String(input.quote).trim().length > 1 && texts.some((t) => t.includes(String(input.quote).trim())), why: input.why ?? input.quote }),
      })
      return result(r.status, r)
    },
  })

  editor.add({
    name: "element_identity",
    description:
      "Open questions of identity (an element that may or may not continue an earlier one, e.g. a function copied or split) with their candidates; answer one with `question` and `continues` (a candidate's element id, or null for a new element). Never guessed for you.",
    input: { type: "object", additionalProperties: false, properties: { question: { type: "string" }, continues: { type: ["string", "null"] }, evidence: { type: "string" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory_write", readOnly: false },
    async execute(input, host) {
      const open = pending(store)
      const ok = await mayUse(host, open.flatMap((q) => filesOf(store, q.subject)))
      const questions = open.filter((q) => { const f = filesOf(store, q.subject); return !f.length || f.some((x) => ok.has(x)) })
      if (!input.question) return result("Open questions", { questions })
      requireWriter(host)
      if (open.some((q) => q.id === input.question) && !questions.some((q) => q.id === input.question)) throw refuse("This question is about a file this session may not read.", "permission_denied")
      return result("Answered", resolvePending(store, input.question, { continues: input.continues ?? null, actor: actorOf(host), evidence: input.evidence ?? null }))
    },
  })

  editor.add({
    name: "file_forget",
    description:
      "When the user wants a file out of memory (\"别索引这个文件\", \"forget secrets.env\"): everything Memory derived from it goes (elements, explanations, pins, links about it) in every worktree, and it is never indexed again; the file on disk is not touched. " +
      "erase:true also scrubs the words kept about it. restore:true indexes it again.",
    input: { type: "object", additionalProperties: false, required: ["path"], properties: { path: { type: "string" }, erase: { type: "boolean" }, restore: { type: "boolean" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory_write", readOnly: false },
    async execute(input, host) {
      requireWriter(host)
      // after any sync in flight, and before the next (elements.mjs exclusive)
      // a file in a repository not seen yet: recorded first (A/B 12-12: the forget failed as the first act of a session, and
      // nothing held the file back afterwards); a file in no repository: its folder
      await treeFor(store, where(input.path, host), { near: true, folder: true })
      const r = await exclusive(store, () => input.restore ? unforget(store, where(input.path, host)) : forgetFile(store, where(input.path, host), { erase: !!input.erase, actor: actorOf(host) }))
      if (r.error) throw refuse(`${input.path}: ${r.error}`, "not_found")
      return result(input.restore ? "Indexed again from the next sync" : "Forgotten", r)
    },
  })

  editor.add({
    name: "element_history",
    description:
      "An element's history: every version of its file it was in (path, lines, how it was carried there: same path, renamed, edited…), the journal about it and the pins on it with what each held. " +
      "Or, with `call` (a tool call id, as in a trace), the elements that call changed.",
    input: { type: "object", additionalProperties: false, properties: { element: { type: "string" }, call: { type: "string" } } },
    output: { type: "object", additionalProperties: true },
    options: { codemode: false, permission: "memory", readOnly: true },
    async execute(input, host) {
      if (input.call) {
        await idle?.() // the follower's queue: a change just made is journaled first
        const all = changedBy(store, input.call)
        const ok = await mayUse(host, all.flatMap((e) => filesOf(store, e.element)))
        const changes = all.filter((e) => { const f = filesOf(store, e.element); return !f.length || f.some((x) => ok.has(x)) })
        const merged = coalescedFor(store, input.call)
        const listed = merged.filter((m) => m.listed)
        const possible = merged.filter((m) => !m.listed)
        const notes = [
          listed.some((m) => m.kind === "attribution_coalesced") && "Some of this call's changes were synced together with other calls' after the change follower fell behind (coalesced: the file's artifact or a whole tree): which change was whose is not known.",
          listed.some((m) => m.kind === "follow_incomplete") && "Some of the files this call changed were not synced when it ran (incomplete): their changes are not in the journal; they are read again when next used.",
          possible.length && "Changes were also merged or left unsynced while some calls were not listed (possibly): this call may be among them.",
        ].filter(Boolean)
        return result("Changed by the call", { call: input.call, changes, ...(listed.length ? { coalesced: listed } : {}), ...(possible.length ? { possibly: possible } : {}), ...(notes.length ? { note: notes.join(" ") } : {}) })
      }
      if (!input.element) throw refuse("Give element or call.", "invalid_arguments")
      // its past is told to who may read one copy of it; asked about the first when none is allowed unasked
      if (!(await mayUse(host, filesOf(store, input.element))).size) await needElement(host, input.element)
      return result("History", history(store, input.element))
    },
  })
}
