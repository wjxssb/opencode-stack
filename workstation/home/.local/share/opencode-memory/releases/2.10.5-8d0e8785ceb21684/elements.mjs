// Universal Element Graph, L2: artifacts (a file of a repository, whatever its path becomes and in whichever worktree or
// release it sits), revisions (its exact bytes: rev:<sha256>), elements (a function, a class, a section, a key: an identity
// that outlives edits) and occurrences (where an element is in one revision: byte range, lines, path, hashes).
//
// Seven ids, none standing in for another:
//   artifact_id  art:…   a file's identity; the same repository-relative path in two worktrees is one artifact
//   revision_id  rev:…   the sha256 of its bytes; the same bytes in two artifacts are one revision and two sets of elements
//   element_id   el:…    an element's identity; a one-line change keeps it; the same bytes elsewhere are another element
//   content hash         raw / normalised / shape (name taken out) / signature hashes of one occurrence's bytes
//   locator              tree + file + element path + lines: where to look now, never an identity
//   pin_id / edge_id     pins.mjs and relations.mjs, unchanged
//
// An element continues from one revision to the next only on evidence: the same path (a named element), the same bytes, the
// same text up to whitespace, the same body under a new name, or (for a paragraph, whose path is only its position) the same
// position with most of its words. Anything less sure is a new, provisional element with a pending question naming the
// candidates: it is never merged by a guess. Every decision is written to the journal (ueg_events) with its basis.
//
// Sync is incremental: a file whose size, mtime and inode are unchanged is not read; one whose bytes hash to the revision
// already recorded is not parsed; a revision is parsed once for every artifact and tree that holds it. `verify: true` hashes
// every file regardless (a watcher, or this stat check, is never the only guarantee). The tree's content root (a hash over
// its files' paths and revisions) says whether anything changed at all.
//
// File bytes are not copied anywhere: the projection keeps ranges and hashes; the bytes are read from the file when needed.

import fs from "node:fs"
import path from "node:path"
import { createHash, randomBytes } from "node:crypto"
import * as P from "./pins.mjs"
import { adapterFor, adapterName, extractDoc, parseAll } from "./adapters.mjs"
import { ensureSchema as workspaceSchema, git, isRelease } from "./workspace.mjs"
import * as R from "./relations.mjs"
import { mergeRegion, planRegion, recall, remember } from "./region.mjs"

const newId = (prefix) => `${prefix}:${randomBytes(12).toString("base64url")}`
const revOf = (bytes) => `rev:${P.sha(bytes)}`
const hexOf = (rev) => rev.slice(4)
const SKIP = new Set(["node_modules", ".git", "__pycache__", ".venv", "venv", ".cache", "target", "dist", ".next", ".turbo"])

export function ensureSchema(db) {
  workspaceSchema(db)
  // an earlier layout kept forgotten paths in plain text: convert them to digests (the names go)
  const old = db.query("SELECT 1 FROM pragma_table_info('ueg_forgotten') WHERE name = 'rel_path'").get()
  if (old) {
    const rows = db.query("SELECT repo_key, rel_path, at, actor FROM ueg_forgotten").all()
    db.exec("DROP TABLE ueg_forgotten")
    db.exec("CREATE TABLE ueg_forgotten(repo_key TEXT NOT NULL, path_key TEXT NOT NULL, at INTEGER NOT NULL, actor TEXT NOT NULL, PRIMARY KEY(repo_key, path_key))")
    for (const r of rows) db.query("INSERT OR IGNORE INTO ueg_forgotten VALUES (?, ?, ?, ?)").run(r.repo_key, forgetKey(r.repo_key, r.rel_path), r.at, r.actor)
  }
  db.exec(`
    CREATE TABLE IF NOT EXISTS ueg_artifacts(
      id TEXT PRIMARY KEY, repo_key TEXT NOT NULL, rel_path TEXT NOT NULL, created_at INTEGER NOT NULL, basis TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS ueg_artifact_paths(artifact_id TEXT NOT NULL, repo_key TEXT NOT NULL, rel_path TEXT NOT NULL, PRIMARY KEY(repo_key, rel_path, artifact_id));
    CREATE INDEX IF NOT EXISTS ueg_artifact_paths_artifact ON ueg_artifact_paths(artifact_id, repo_key);
    CREATE TABLE IF NOT EXISTS ueg_locations(
      tree_id TEXT NOT NULL, rel TEXT NOT NULL, artifact_id TEXT NOT NULL, revision_id TEXT NOT NULL, adapter TEXT,
      size INTEGER, mtime_ns TEXT, ino INTEGER, observed_at INTEGER NOT NULL, PRIMARY KEY(tree_id, rel));
    CREATE INDEX IF NOT EXISTS ueg_locations_artifact ON ueg_locations(artifact_id);
    -- a revision's parse, by the adapter that read it: the same bytes read as another kind of file are another parse
    CREATE TABLE IF NOT EXISTS ueg_revisions(
      id TEXT NOT NULL, adapter TEXT NOT NULL, size INTEGER NOT NULL, coverage TEXT NOT NULL, errors INTEGER NOT NULL DEFAULT 0, error TEXT,
      parsed_at INTEGER NOT NULL, PRIMARY KEY(id, adapter)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS ueg_history(
      artifact_id TEXT NOT NULL, revision_id TEXT NOT NULL, adapter TEXT, prev_revision TEXT, first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
      PRIMARY KEY(artifact_id, revision_id));
    CREATE TABLE IF NOT EXISTS ueg_elements(
      id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT, path TEXT NOT NULL,
      born_rev TEXT NOT NULL, born_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'active', merged_into TEXT) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS ueg_elements_artifact ON ueg_elements(artifact_id);
    CREATE TABLE IF NOT EXISTS ueg_occurrences(
      artifact_id TEXT NOT NULL, revision_id TEXT NOT NULL, path TEXT NOT NULL, element_id TEXT NOT NULL, kind TEXT NOT NULL,
      name TEXT, parent_path TEXT, start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL, line_from INTEGER, line_to INTEGER,
      raw_hash TEXT NOT NULL, norm_hash TEXT NOT NULL, shape_hash TEXT, sig_hash TEXT, sketch TEXT, sig TEXT, detail TEXT, basis TEXT NOT NULL, ord INTEGER,
      PRIMARY KEY(artifact_id, revision_id, path)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS ueg_occurrences_element ON ueg_occurrences(element_id);
    CREATE INDEX IF NOT EXISTS ueg_occurrences_name ON ueg_occurrences(name) WHERE name IS NOT NULL;
    -- a move is looked for by text (followMoves, staleHolders): without it every sync read the whole table, per 400 new elements
    CREATE INDEX IF NOT EXISTS ueg_occurrences_norm ON ueg_occurrences(norm_hash);
    CREATE TABLE IF NOT EXISTS ueg_pending(
      id TEXT PRIMARY KEY, subject TEXT NOT NULL, artifact_id TEXT NOT NULL, revision_id TEXT NOT NULL, path TEXT,
      candidates TEXT NOT NULL, reason TEXT NOT NULL, created_at INTEGER NOT NULL, resolved_at INTEGER, resolution TEXT, resolved_by TEXT);
    CREATE INDEX IF NOT EXISTS ueg_pending_open ON ueg_pending(resolved_at);
    CREATE TABLE IF NOT EXISTS ueg_events(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', actor TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ueg_events_subject ON ueg_events(subject);
    CREATE TABLE IF NOT EXISTS ueg_tree_state(tree_id TEXT PRIMARY KEY, root TEXT NOT NULL, files INTEGER NOT NULL, synced_at INTEGER NOT NULL);
    -- the bytes a pin held when it was made (only pinned spans, never whole files unasked): evidence stays readable after the
    -- file changes; a blob goes with the last pin on it
    CREATE TABLE IF NOT EXISTS ueg_blobs(hash TEXT PRIMARY KEY, bytes BLOB NOT NULL, size INTEGER NOT NULL, created_at INTEGER NOT NULL) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS ueg_pin_blobs(pin_id TEXT PRIMARY KEY REFERENCES pins(id) ON DELETE CASCADE, hash TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ueg_pin_blobs_hash ON ueg_pin_blobs(hash);
    -- files the user had forgotten (forget.mjs): never indexed again, in any worktree of the repository
    CREATE TABLE IF NOT EXISTS ueg_forgotten(repo_key TEXT NOT NULL, path_key TEXT NOT NULL, at INTEGER NOT NULL, actor TEXT NOT NULL, PRIMARY KEY(repo_key, path_key));
    -- and its contents: the same bytes under another name (git mv, a copy) are not indexed either
    -- (path_key: a digest of the repository and path, so an erased file's name is not kept, and unforget still finds them)
    CREATE TABLE IF NOT EXISTS ueg_forgotten_revs(repo_key TEXT NOT NULL, revision_id TEXT NOT NULL, path_key TEXT NOT NULL, PRIMARY KEY(repo_key, revision_id)) WITHOUT ROWID;
    -- a forgotten file's elements as keyed digests of their text (not the text): a later file made mostly of them (the
    -- forgotten file edited and renamed) stays forgotten
    CREATE TABLE IF NOT EXISTS ueg_forgotten_marks(repo_key TEXT NOT NULL, path_key TEXT NOT NULL, mark TEXT NOT NULL, PRIMARY KEY(repo_key, path_key, mark)) WITHOUT ROWID;`)
}

const event = (db, kind, subject, data, actor, at) =>
  db.query("INSERT INTO ueg_events(at, kind, subject, data, actor) VALUES (?, ?, ?, ?, ?)").run(at, kind, subject, JSON.stringify(data ?? {}), actor)

// ---------------------------------------------------------------- hashes of one occurrence
const enc = new TextEncoder()
const collapse = (s) => s.replace(/\s+/g, " ").trim()
function fnv(s) {
  let h = 0x811c9dc5
  for (let i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 0x01000193) >>> 0
  return h
}
const K = 32
/** A bottom-32 sketch of the distinct words: enough to estimate how much two versions of an element share, without its text. */
export function sketch(text) {
  const words = new Set(text.toLowerCase().match(/[\p{L}\p{N}_]+/gu) ?? [])
  return [...new Set([...words].map(fnv))].sort((a, b) => a - b).slice(0, K)
}
const packSketch = (s) => Buffer.from(new Uint32Array(s).buffer).toString("base64")
export const unpackSketch = (b) => (b ? [...new Uint32Array(new Uint8Array(Buffer.from(b, "base64")).buffer)] : [])
export function similarity(a, b) {
  if (!a?.length || !b?.length) return 0
  const A = new Set(a)
  const B = new Set(b)
  const union = [...new Set([...a, ...b])].sort((x, y) => x - y).slice(0, K)
  const both = union.filter((x) => A.has(x) && B.has(x)).length
  return both / union.length
}

// a word char as the shape hash sees it (one regex, compiled once: a regex per element cost 50 µs each, P16)
const WORDCH = /[\p{L}\p{N}_$]/u
/** `text` with every whole-word `name` replaced by `by`. */
function replaceWord(text, name, by) {
  let out = ""
  let at = 0
  for (let i = text.indexOf(name); i >= 0; i = text.indexOf(name, i + name.length)) {
    const after = text[i + name.length] ?? ""
    if ((i > 0 && WORDCH.test(text[i - 1])) || (after && WORDCH.test(after))) continue
    out += text.slice(at, i) + by
    at = i + name.length
  }
  return out + text.slice(at)
}

/** The hashes of one parsed item over the revision's bytes. */
export function hashes(bytes, item) {
  // an element located by page, part, region or time holds `text` (what the adapter read there), not a byte range
  const located = typeof item.text === "string"
  const span = located ? Buffer.from(item.text) : bytes.subarray(item.start, item.end)
  const text = located ? item.text : Buffer.from(span).toString("utf8")
  const norm = located && item.norm != null ? String(item.norm) : collapse(text)
  const shape = item.name ? collapse(replaceWord(text, item.name, "§")) : null
  // 128 bits each: these find continuations among one artifact's elements; a pin keeps its own full hash of what it covers
  const h = (x) => P.sha(x).slice(0, 32)
  // a sketch only where a body can be edited into another one (not an import, a variable, a key: their path is their identity)
  const body = !["import", "variable", "key"].includes(item.kind)
  // a perceptual hash (a scene's or an image's 64-bit average hash): its 16 nibbles by position, so a re-encode that flips a
  // few bits still reads as most of the same
  const perceptual = located && /^[0-9a-f]{16}$/.test(norm)
  const sk = perceptual ? [...new Set([...norm].map((c, i) => fnv(`${i}:${c}`)))].sort((x, y) => x - y) : body ? sketch(text) : []
  return { raw: h(span), norm: h(norm), shape: shape ? h(shape) : null, sig: item.sig ? h(item.sig) : null, sketch: sk }
}

// ---------------------------------------------------------------- continuity
const ORDINAL = /^(¶\d+|<[^>]*>)(#\d+)?$/
const WHOLE = ["image", "media"]
const lastSeg = (p) => p.split(/[./]/).at(-1) ?? p
export const isOrdinal = (item) => !item.name || ORDINAL.test(lastSeg(item.path))
const SIMILAR = 0.5

/**
 * Which element each new item continues. `prev`: the previous revision's occurrences ({element_id, path, kind, raw_hash,
 * norm_hash, shape_hash, sketch}); `items`: the new revision's items with their hashes. Pure: the same input, the same answer.
 * Returns, per item, {element_id, basis} for a continuation, or {element_id: null, basis: "new"} or
 * {element_id: null, basis: "pending", candidates: [{element_id, why, similarity}]}.
 */
export function continuity(prev, items, fixed = new Map()) {
  const out = items.map(() => null)
  const used = new Set()
  // what the caller knows for certain (an edit that replaced exactly this range of this element): taken first
  for (const [i, el] of fixed) if (items[i] && prev.some((o) => o.element_id === el)) (out[i] = { element_id: el, basis: "edited" }), used.add(el)
  const free = () => prev.filter((o) => !used.has(o.element_id))
  const take = (i, o, basis) => {
    out[i] = { element_id: o.element_id, basis }
    used.add(o.element_id)
  }
  const ambiguous = new Map() // item index → candidates
  // 1. a named element at the same path (and kind): an edit inside it keeps it
  const atPath = new Map()
  for (const o of prev) (atPath.get(`${o.path}\0${o.kind}`) ?? atPath.set(`${o.path}\0${o.kind}`, []).get(`${o.path}\0${o.kind}`)).push(o)
  items.forEach((it, i) => {
    if (isOrdinal(it) || out[i]) return
    const o = (atPath.get(`${it.path}\0${it.kind}`) ?? []).find((x) => !used.has(x.element_id))
    if (o) take(i, o, "path")
  })
  // 2-4. the same bytes, the same text, the same body under another name: only when exactly one on each side
  for (const [key, basis, only] of [["raw", "same-bytes"], ["norm", "same-text"], ["shape", "renamed", (it) => !isOrdinal(it)]]) {
    const field = `${key}_hash`
    const groups = new Map()
    items.forEach((it, i) => {
      if (out[i] || !it.h[key] || (only && !only(it))) return
      const k = `${it.kind}\0${it.h[key]}`
      ;(groups.get(k) ?? groups.set(k, { items: [], olds: [] }).get(k)).items.push(i)
    })
    for (const o of free()) {
      const g = o[field] && groups.get(`${o.kind}\0${o[field]}`)
      if (g) g.olds.push(o)
    }
    for (const g of groups.values()) {
      if (g.items.length === 1 && g.olds.length === 1) take(g.items[0], g.olds[0], basis)
      else if (g.olds.length)
        for (const i of g.items) {
          const c = ambiguous.get(i) ?? []
          for (const o of g.olds) if (!c.some((x) => x.element_id === o.element_id)) c.push({ element_id: o.element_id, why: basis, similarity: 1 })
          ambiguous.set(i, c)
        }
    }
  }
  // 5. a paragraph (its path is its position): the same position and most of its words, the best match on both sides
  items.forEach((it, i) => {
    if (out[i] || !isOrdinal(it)) return
    const o = (atPath.get(`${it.path}\0${it.kind}`) ?? []).find((x) => !used.has(x.element_id))
    if (!o) return
    const s = similarity(it.h.sketch, o.sketch)
    if (s < SIMILAR) return
    const rivals = free().filter((x) => x.kind === it.kind && x !== o && similarity(it.h.sketch, x.sketch) >= s)
    const others = items.filter((y, j) => j !== i && !out[j] && y.kind === it.kind && similarity(y.h.sketch, o.sketch) >= s)
    if (!rivals.length && !others.length) take(i, o, "position+similar")
  })
  // 6. an element that stands for the whole file (an image, a media file): while it is the only one of its kind on both sides,
  // it continues with its file, whatever its content became (the file's own identity is the evidence)
  for (const kind of WHOLE) {
    const ni = items.map((it, i) => [it, i]).filter(([it]) => it.kind === kind)
    const os = prev.filter((o) => o.kind === kind)
    if (ni.length === 1 && os.length === 1 && !out[ni[0][1]] && !used.has(os[0].element_id)) take(ni[0][1], os[0], "whole-file")
  }
  // 7. the rest: new, or pending with the candidates that might be it
  items.forEach((it, i) => {
    if (out[i]) return
    const c = (ambiguous.get(i) ?? []).filter((x) => !used.has(x.element_id))
    for (const o of free())
      if (o.kind === it.kind && !c.some((x) => x.element_id === o.element_id)) {
        const s = similarity(it.h.sketch, o.sketch)
        if (s >= SIMILAR) c.push({ element_id: o.element_id, why: "similar", similarity: Math.round(s * 100) / 100 })
      }
    out[i] = c.length ? { element_id: null, basis: "pending", candidates: c.sort((a, b) => b.similarity - a.similarity).slice(0, 5) } : { element_id: null, basis: "new" }
  })
  return out
}

// ---------------------------------------------------------------- files of a tree
// `failed(rel, code)` hears of each directory that could not be listed (the listing is then not complete: Codex round 9)
async function listFiles(tree, failed = () => {}) {
  if (tree.kind === "worktree" && !testHooks.noGitListing) {
    const out = git(tree.path, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], { timeoutMs: 60000 })
    if (out != null) return [...new Set(out.split("\0").filter(Boolean))]
  }
  const files = []
  const dirs = [""]
  for (let n = 0; n < dirs.length; n++) {
    const rel = dirs[n]
    if (n % 200 === 199) await tick()
    let names = []
    try {
      testHooks.beforeReaddir?.(rel)
      names = fs.readdirSync(path.join(tree.path, rel), { withFileTypes: true })
    } catch (e) {
      failed(rel || ".", e.code ?? "readdir")
      continue
    }
    for (const e of names) {
      const sub = rel ? `${rel}/${e.name}` : e.name
      if (e.isDirectory()) {
        if (!SKIP.has(e.name)) dirs.push(sub)
      } else if (e.isFile()) files.push(sub)
    }
    if (files.length > LIMITS.files) break // more than is indexed whole: the rest is not listed (wholeParts)
  }
  return files
}

// What one whole-tree sync may hold and how long it may keep the process (it runs inside the server). A tree with more
// changed files or bytes than a part is indexed in parts, each with its own turn at the writer's lock and the event loop let
// go between them; one with more files than `files` is not indexed whole, only the files that are named (read, changed).
export const LIMITS = { files: 100_000, partFiles: 100, partBytes: 256 << 10 }
const tick = () => new Promise((r) => setImmediate(r))

/** The namespace a tree's files are artifacts in, and the repository-relative path of one of its files. */
export function placeOf(db, tree) {
  if (!tree.repo_id) return { key: tree.id, prefix: "" }
  if (tree.kind !== "release") return { key: tree.repo_id, prefix: "" }
  const r = db.query("SELECT evidence FROM ueg_roles WHERE tree_id = ? AND role = 'release'").get(tree.id)
  const sub = r ? JSON.parse(r.evidence)?.source?.subpath : null
  return { key: tree.repo_id, prefix: sub && sub !== "." ? `${sub}/` : "" }
}


/**
 * Bring a recorded tree's elements up to date with its files. Options: `files` (repository-relative paths in this tree to look
 * at, for an update the caller knows the extent of; default every file), `verify` (hash every file, not only the changed ones),
 * `maxBytes` (larger files are recorded as files, not parsed), `actor` (who the journal names).
 */
/**
 * Bring a tree's index up to date with its files (all, or the named ones). Then: an element born now with the text of one
 * that left (a function moved to another file) is that element; a file it may have left, changed on disk but not read yet,
 * is read first. Then what rested on elements that changed or left is re-examined.
 */
// One writer of the element graph at a time, per database: a sync reads the disk and the forgotten set, awaits its parsers,
// then writes; a forget between the two would be undone by the write (Codex round 2 on UEG). Every sync and every forget runs
// in this order. Not re-entrant: nothing inside a sync or a forget calls syncTree.
export const testHooks = {}
const writers = new WeakMap()
export function exclusive(store, fn) {
  const key = store.db ?? store
  const job = (writers.get(key) ?? Promise.resolve()).then(fn)
  writers.set(key, job.catch(() => {}))
  return job
}

export async function syncTree(store, treePath, opts = {}) {
  if (opts.files) return exclusive(store, () => syncTreeNow(store, treePath, opts))
  // in the order it was asked for: the plan and, when it fits in one part, the sync itself
  const first = await exclusive(store, async () => {
    const plan = await wholeParts(store, treePath, opts)
    if (plan.gone) return { stats: { files: 0, tree_gone: true } }
    return plan.parts ? { plan } : { stats: await syncTreeNow(store, treePath, { ...opts, listing: plan.listing }) }
  })
  if (first.stats) return first.stats
  const sum = {}
  const unreadYet = first.plan.changed
  for (const files of first.plan.parts) {
    for (const f of files) unreadYet.delete(f)
    const st = await exclusive(store, () => syncTreeNow(store, treePath, { ...opts, files, unreadYet }))
    for (const [k, v] of Object.entries(st)) if (typeof v === "number" && !["files", "unchanged", "ms"].includes(k)) sum[k] = (sum[k] ?? 0) + v
    await tick()
  }
  // too many files to index whole: what was named is kept up to date, and the caller is told the rest is not read
  const last = first.plan.tooMany
    ? await exclusive(store, () => syncTreeNow(store, treePath, { ...opts, files: first.plan.known }))
    : await exclusive(store, () => syncTreeNow(store, treePath, opts))
  for (const [k, v] of Object.entries(sum)) last[k] = typeof last[k] === "number" ? last[k] + v : (last[k] ?? v)
  last.parts = first.plan.parts.length
  if (first.plan.tooMany) last.listing_incomplete = true, last.too_many_files = true
  return last
}

/** What a whole-tree sync would read: its listing, and when that is more than one part, the changed files in parts. */
async function wholeParts(store, treePath, { also = [] } = {}) {
  const db = store.db ?? store
  ensureSchema(db)
  const tree = db.query("SELECT * FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(fs.realpathSync(treePath))
  if (!tree) return {}
  // taken for a release once and a folder of work now: it leaves the map before its files are listed
  if (tree.kind === "release" && !isRelease(tree.path)) {
    db.query("UPDATE ueg_trees SET gone_at = ? WHERE id = ?").run(Date.now(), tree.id)
    return { gone: true }
  }
  const failed = []
  const rels = await listFiles(tree, (rel, why) => failed.push([rel, why]))
  const known = new Map(db.query("SELECT rel, size, mtime_ns, ino FROM ueg_locations WHERE tree_id = ?").all(tree.id).map((l) => [l.rel, l]))
  if (rels.length > LIMITS.files) return { tooMany: true, parts: [], known: [...known.keys()] }
  const pending = []
  let n = 0
  for (const rel of new Set([...rels, ...known.keys(), ...also])) {
    if (++n % 1000 === 0) await tick()
    let st
    try {
      st = fs.lstatSync(path.join(tree.path, rel), { bigint: true })
    } catch {
      continue // gone or not readable: the sync itself says which
    }
    if (!st.isFile()) continue
    const l = known.get(rel)
    // by stat: what `verify` asks to hash again is hashed by the last pass, one file at a time
    if (l && l.size === Number(st.size) && l.mtime_ns === String(st.mtimeNs) && l.ino === Number(st.ino)) continue
    pending.push([rel, Number(st.size)])
  }
  // the small files first: sources are known at once, a long recording or a video is read after them
  pending.sort((a, b) => a[1] - b[1])
  const parts = []
  let part = [], bytes = 0
  for (const [rel, size] of pending) {
    if (part.length && (part.length >= LIMITS.partFiles || bytes + size > LIMITS.partBytes)) parts.push(part), (part = []), (bytes = 0)
    part.push(rel), (bytes += size)
  }
  if (!parts.length) return { listing: { rels, failed } }
  return { parts: [...parts, part], changed: new Set(pending.map(([rel]) => rel).filter((rel) => known.has(rel))) }
}
async function syncTreeNow(store, treePath, opts = {}) {
  const stats = await syncOnce(store, treePath, opts)
  const { touched, born } = stats[INNER]
  delete stats[INNER]
  const actor = opts.actor ?? "ueg-sync"
  if (born.length) {
    const db = store.db ?? store
    const tree = db.query("SELECT * FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(fs.realpathSync(treePath))
    if (opts.files) {
      const stale = staleHolders(db, tree, born, opts.unreadYet ?? null)
      if (stale.length) {
        // read because of this call's file, not changed by it: journaled under the neutral actor (Codex round 3 on UEG)
        const more = await syncOnce(store, treePath, { ...opts, files: stale, actor: "ueg-sync" })
        for (const [k, v] of more[INNER].touched) touched.set(k, v)
        stats.unread.push(...more.unread)
        if (more.unread_truncated) stats.unread_truncated = true
        born.push(...more[INNER].born)
        stats.also_read = stale
      }
    }
    const moved = await followMoves(store, tree, born, touched, actor, opts.now ?? Date.now())
    if (moved.moved) stats.elements_moved = moved.moved
    if (moved.pending) stats.pending += moved.pending
  }
  stats.elements_changed = [...touched.values()].filter((v) => v === "element_changed").length
  stats.elements_absent = [...touched.values()].filter((v) => v === "element_absent").length
  if (touched.size) {
    stats.invalidated = invalidate(store, touched, actor)
    // what a changed element's body does not decide (a document names it; a caller calls it): said again, not left stale
    const back = []
    for (const n of stats.invalidated.relations ?? []) {
      const ok = await reaffirm(store, n, { tree: opts.tree ?? fs.realpathSync(treePath), actor, now: opts.now ?? Date.now() })
      if (ok) back.push(ok)
    }
    if (back.length) stats.invalidated.reaffirmed = back
  }
  // pins a check found outdated (their file changed before it was synced) whose own element did not change: read again now
  // that the file is synced, and a relation that left the network on them is examined again (Codex round 2 on UEG)
  const db = store.db ?? store
  const tree = db.query("SELECT id, path FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(fs.realpathSync(treePath))
  if (tree && store.pin) {
    const waiting = db.query(`SELECT DISTINCT p.id FROM pins p JOIN ueg_occurrences o ON o.element_id = p.block
        JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
        WHERE p.state = 'outdated' AND p.kind IN ('element', 'region') AND l.tree_id = ? LIMIT 2000`).all(tree.id).map((r) => r.id)
    if (waiting.length) {
      const r = checkNow(store, waiting)
      const moved = settle(store, r.affected, actor)
      const holds = waiting.filter((id) => ["valid", "moved"].includes(store.pin(id)?.state))
      const again = new Set(moved)
      for (let i = 0; i < holds.length; i += 500) {
        const part = holds.slice(i, i + 500)
        for (const { owner } of db.query(`SELECT DISTINCT owner FROM pin_refs WHERE owner LIKE 'link:%' AND pin_id IN (${part.map(() => "?").join(",")})`).all(...part))
          if (R.get(store, Number(owner.slice(5)))?.state === "STALE") again.add(Number(owner.slice(5)))
      }
      const back = []
      for (const n of again) {
        const ok = await reaffirm(store, n, { tree: opts.tree ?? tree.path, actor, now: opts.now ?? Date.now() })
        if (ok) back.push(ok)
      }
      stats.rechecked = { pins: waiting.length, reaffirmed: back }
    }
  }
  return stats
}
const INNER = Symbol("inner")

async function syncOnce(store, treePath, { files = null, also = [], verify = false, maxBytes = 4 << 20, maxHash = 64 << 20, actor = "ueg-sync", now = Date.now(), parser, hints = null, listing: given = null } = {}) {
  const db = store.db ?? store
  ensureSchema(db)
  const t0 = performance.now()
  const tree = db.query("SELECT * FROM ueg_trees WHERE path = ? AND gone_at IS NULL").get(fs.realpathSync(treePath))
  if (!tree) throw new Error(`not a recorded tree: ${treePath} (record the workspace first)`)
  const place = placeOf(db, tree)
  const stats = { files: 0, unchanged: 0, rehashed: 0, changed: 0, added: 0, removed: 0, parsed: 0, pending: 0, skipped_large: 0, elements_new: 0, elements_continued: 0, elements_changed: 0, elements_absent: 0 }
  const touched = new Map() // element → "element_changed" | "element_absent"
  const born = [] // elements new in this sync (not pending): a move is looked for among them
  // forgotten paths are kept as digests (an erased file's name is not kept): each listed path is checked by its digest
  const forgottenKeys = new Set(db.query("SELECT path_key FROM ueg_forgotten WHERE repo_key = ?").all(place.key).map((r) => r.path_key))
  const forgotten = { has: (rel) => forgottenKeys.size > 0 && forgottenKeys.has(forgetKey(place.key, rel)) }
  const forgottenRevs = new Set(db.query("SELECT revision_id FROM ueg_forgotten_revs WHERE repo_key = ?").all(place.key).map((r) => r.revision_id))
  const known = new Map(db.query("SELECT * FROM ueg_locations WHERE tree_id = ?").all(tree.id).map((l) => [l.rel, l]))
  // a whole-tree listing (git: tracked and untracked, not ignored) plus every file already recorded here: one recorded by a
  // sync that named it (an ignored file) is read again, and is removed only when it is gone from disk (Codex round 6 on UEG)
  // `also`: paths a caller knows changed that the listing may not show (an ignored file just created)
  // A file not read although it may have changed (a stat or read error other than absence, too large to hash): its location
  // stays as it was, and it is reported, so a caller does not take the sync as complete (Codex round 7 on UEG).
  stats.unread = []
  // past 1000 the list is cut and `unread_truncated` says so: a caller then takes every file it named as not read
  const unread = (rel, why) => (stats.unread.length < 1000 ? stats.unread.push({ rel, why }) : (stats.unread_truncated = true))
  // a directory that could not be listed: files new in it are not seen (`listing_incomplete`; it is reported as unread)
  const missed = (rel, why) => ((stats.listing_incomplete = true), unread(`${rel}/`, why))
  if (given) for (const [rel, why] of given.failed) missed(rel, why)
  const listing = files ? [] : given ? given.rels : await listFiles(tree, missed)
  const listed = (files ?? [...new Set([...listing, ...known.keys(), ...also])]).filter((rel) => !forgotten.has(place.prefix + rel))
  // a path is the tree's only if every directory on it resolves inside the tree (a parent replaced by a symlink leads
  // elsewhere: not read, and a location recorded there is removed)
  const treeReal = fs.realpathSync(tree.path)
  const dirInside = new Map()
  // true / false, or the error code when the directory could not be resolved (not known to be outside)
  const inside = (abs) => {
    const dir = path.dirname(abs)
    if (!dirInside.has(dir)) {
      let ok
      try {
        testHooks.beforeResolve?.(dir)
        const real = fs.realpathSync(dir)
        ok = real === treeReal || real.startsWith(treeReal + path.sep)
      } catch (e) {
        ok = e.code ?? "resolve"
      }
      dirInside.set(dir, ok)
    }
    return dirInside.get(dir)
  }
  const work = [] // files whose revision changed or that are new
  const seen = new Set()
  // files read while a parser runtime was missing: read again (else they would stay empty for good); when the runtime is
  // still missing the attempt ends at once, without a parse
  const retry = new Set(db.query(`SELECT l.rel FROM ueg_locations l JOIN ueg_revisions r ON r.id = l.revision_id AND r.adapter = l.adapter
      WHERE l.tree_id = ? AND r.coverage = 'unavailable' AND r.error LIKE 'no % runtime:%'`).all(tree.id).map((r) => r.rel))
  let looked = 0
  for (const rel of listed) {
    if (++looked % 1000 === 0) await tick()
    const abs = path.join(tree.path, rel)
    let st
    try {
      st = fs.lstatSync(abs, { bigint: true })
    } catch (e) {
      if (e.code === "ENOENT" || e.code === "ENOTDIR") continue // not on disk (deleted, not committed): not here
      if (known.has(rel)) seen.add(rel) // not known to be gone: kept as it was
      unread(rel, e.code ?? "stat")
      continue
    }
    if (!st.isFile()) continue
    const where = inside(abs)
    if (where === false) continue // its directory leads out of the tree: not the tree's
    if (where !== true) {
      if (known.has(rel)) seen.add(rel) // not known to have left: kept as it was
      unread(rel, where)
      continue
    }
    seen.add(rel)
    stats.files++
    const loc = known.get(rel)
    const mtime = String(st.mtimeNs)
    if (loc && !verify && !retry.has(rel) && loc.size === Number(st.size) && loc.mtime_ns === mtime && loc.ino === Number(st.ino)) {
      stats.unchanged++
      continue
    }
    if (Number(st.size) > maxHash) {
      stats.skipped_large++
      unread(rel, "too_large") // changed or new, not read: not in the graph as it is (Codex rounds 7-8 on UEG)
      continue
    }
    let bytes
    try {
      testHooks.beforeRead?.(rel)
      bytes = fs.readFileSync(abs)
    } catch (e) {
      unread(rel, e.code ?? "read")
      continue
    }
    const rev = revOf(bytes)
    if (forgottenRevs.has(rev) && !loc) {
      // a forgotten file's bytes under a new name (git mv, a later copy): not indexed. A file indexed under its own name
      // before the forget (one the user did not name) stays as it was.
      seen.delete(rel), stats.files--, (stats.forgotten = (stats.forgotten ?? 0) + 1)
      continue
    }
    if (loc && loc.revision_id === rev && !retry.has(rel)) {
      db.query("UPDATE ueg_locations SET size = ?, mtime_ns = ?, ino = ?, observed_at = ? WHERE tree_id = ? AND rel = ?").run(Number(st.size), mtime, Number(st.ino), now, tree.id, rel)
      stats.rehashed++
      continue
    }
    work.push({ rel, bytes, rev, adapter: adapterName(rel, bytes, { maxBytes }), st: { size: Number(st.size), mtime, ino: Number(st.ino) }, loc })
  }
  // removed: recorded here, not seen (only among the files looked at, when the caller named them)
  const removed = [...known.values()].filter((l) => !seen.has(l.rel) && (!files || files.includes(l.rel)))
  // looked at only as the other end of a move: left as they are unless paired (a later sync of their new path pairs them)
  const onlyIfPaired = new Set()
  // a sync of named files sees a moved file only at its new path: a recorded location with the same bytes whose file is gone
  // from disk is the other end of the move (looked up for new files only, by revision: no scan of the tree)
  if (files) {
    const fresh = work.filter((w) => !w.loc)
    const newRevs = new Set(fresh.map((w) => w.rev))
    const newAdapters = new Set(fresh.filter((w) => !w.adapter.startsWith("file:")).map((w) => w.adapter))
    // the same bytes; or, for a rename with an edit, a file of the same kind gone from disk (paired below only by content)
    for (const l of known.values())
      if ((newRevs.has(l.revision_id) || newAdapters.has(l.adapter)) && !seen.has(l.rel) && !removed.includes(l) && !fs.existsSync(path.join(tree.path, l.rel))) removed.push(l), onlyIfPaired.add(l)
  }
  // parse each revision not parsed before, once
  const toParse = []
  const parsedNow = new Map()
  const keyOf = (w) => `${w.rev}\0${w.adapter}`
  for (const w of work) {
    const key = keyOf(w)
    if (retry.has(w.rel)) db.query("DELETE FROM ueg_revisions WHERE id = ? AND adapter = ? AND coverage = 'unavailable'").run(w.rev, w.adapter)
    if (parsedNow.has(key) || db.query("SELECT 1 FROM ueg_revisions WHERE id = ? AND adapter = ?").get(w.rev, w.adapter)) continue
    parsedNow.set(key, null)
    if (w.adapter.startsWith("file:")) parsedNow.set(key, { adapter: w.adapter, items: [], coverage: w.adapter === "file:large" ? "file-only:large" : "file-only:binary", errors: 0 })
    else toParse.push({ id: key, file: w.rel, bytes: w.bytes, abs: path.join(tree.path, w.rel), sha: hexOf(w.rev), adapter: w.adapter })
  }
  // a changed code file whose previous bytes are still known: only the region the change touched is parsed (region.mjs)
  const regions = new Map()
  for (const e of toParse) {
    const w = work.find((x) => keyOf(x) === e.id)
    if (!w?.loc || !e.adapter.startsWith("tree-sitter:") || w.loc.adapter !== e.adapter) continue
    const before = recall(w.loc.revision_id)
    if (!before || db.query("SELECT coverage FROM ueg_revisions WHERE id = ? AND adapter = ?").get(w.loc.revision_id, e.adapter)?.coverage !== "parsed") continue
    const items = itemsOf(db, w.loc.artifact_id, w.loc.revision_id)
    const plan = planRegion(before, items, w.bytes)
    if (plan) regions.set(e.id, { plan, items, before, now: w.bytes })
  }
  const results = await parseAll(toParse.map((e) => (regions.has(e.id) ? { ...e, bytes: regions.get(e.id).plan.snippet } : e)), parser ?? {})
  await testHooks.afterParse?.()
  const whole = []
  for (const [id, x] of regions) {
    const items = mergeRegion(x.plan, x.items, results.get(id), x.before, x.now)
    if (items) results.set(id, { adapter: results.get(id).adapter, items, coverage: "parsed", errors: 0 }), (stats.regions = (stats.regions ?? 0) + 1)
    else whole.push(toParse.find((e) => e.id === id))
  }
  if (whole.length) for (const [id, r] of await parseAll(whole, parser ?? {})) results.set(id, r)
  for (const [id, r] of results) parsedNow.set(id, r)
  for (const w of work) if (w.adapter.startsWith("tree-sitter:")) remember(w.rev, w.bytes)
  stats.parsed = parsedNow.size
  // a forgotten file edited and renamed: new bytes and a new name, but at least half of its elements are the forgotten file's
  // (compared by keyed digest, the measure a rename with an edit is paired by): it stays forgotten, under this name too
  const marks = db.query("SELECT path_key, mark FROM ueg_forgotten_marks WHERE repo_key = ?").all(place.key)
  if (marks.length) {
    const byPath = new Map()
    for (const m of marks) (byPath.get(m.path_key) ?? byPath.set(m.path_key, new Set()).get(m.path_key)).add(m.mark)
    for (const w of [...work]) {
      if (w.loc || w.adapter.startsWith("file:")) continue
      const r = parsedNow.get(keyOf(w)) ?? reparseNeeded(db, w)
      const mine = new Set((r?.items ?? []).map((it) => forgetMark(place.key, (it.h ?? hashes(w.bytes, it)).norm)))
      if (!mine.size) continue
      const hit = [...byPath].find(([, set]) => [...mine].filter((x) => set.has(x)).length / Math.max(mine.size, set.size) >= 0.5)
      if (!hit) continue
      work.splice(work.indexOf(w), 1), seen.delete(w.rel), stats.files--, (stats.forgotten = (stats.forgotten ?? 0) + 1)
      if (!work.some((x) => keyOf(x) === keyOf(w))) parsedNow.delete(keyOf(w))
      db.query("INSERT OR IGNORE INTO ueg_forgotten(repo_key, path_key, at, actor) VALUES (?, ?, ?, ?)").run(place.key, forgetKey(place.key, place.prefix + w.rel), now, "forget:follows")
      const pk = forgetKey(place.key, place.prefix + w.rel)
      db.query("INSERT OR IGNORE INTO ueg_forgotten_revs(repo_key, revision_id, path_key) VALUES (?, ?, ?)").run(place.key, w.rev, pk)
      for (const m of hit[1]) db.query("INSERT OR IGNORE INTO ueg_forgotten_marks(repo_key, path_key, mark) VALUES (?, ?, ?)").run(place.key, pk, m)
    }
  }

  db.transaction(() => {
    for (const [key, r] of parsedNow) {
      const w = work.find((x) => keyOf(x) === key)
      // the adapter's name for these bytes is the key, whatever the parser calls itself
      db.query("INSERT OR IGNORE INTO ueg_revisions(id, adapter, size, coverage, errors, error, parsed_at) VALUES (?, ?, ?, ?, ?, ?, ?)").run(w.rev, w.adapter, w.bytes.length, r.coverage, r.errors ?? 0, r.error ?? null, now)
    }
    // a file removed here and one added with the same bytes, each the only one: a rename (move) of one artifact
    const addedRevs = new Map()
    for (const w of work) if (!w.loc) (addedRevs.get(w.rev) ?? addedRevs.set(w.rev, []).get(w.rev)).push(w)
    const renamedFrom = new Map()
    const removedByRev = new Map()
    for (const l of removed) (removedByRev.get(l.revision_id) ?? removedByRev.set(l.revision_id, []).get(l.revision_id)).push(l)
    for (const [rev, ws] of addedRevs) {
      const ls = removedByRev.get(rev) ?? []
      if (ws.length === 1 && ls.length === 1) renamedFrom.set(ws[0].rel, ls[0])
    }
    // renamed and edited (git mv, then a change): not the same bytes, but most of the same elements. Paired when each is the
    // other's best match, with at least half of the elements of the larger shared, and the same kind of file
    const lonelyAdded = work.filter((w) => !w.loc && !renamedFrom.has(w.rel))
    const lonelyRemoved = removed.filter((l) => ![...renamedFrom.values()].includes(l))
    if (lonelyAdded.length && lonelyRemoved.length) {
      // an element is shared when it has the same text, or the same kind and name and most of the same words
      const itemsOf = (w) => {
        const r = parsedNow.get(keyOf(w)) ?? reparseNeeded(db, w)
        return (r?.items ?? []).map((it) => {
          const h = it.h ?? hashes(w.bytes, it)
          return { kind: it.kind, name: it.name ?? null, norm: h.norm, sketch: h.sketch }
        })
      }
      const oldItems = new Map(lonelyRemoved.map((l) => [l, db.query("SELECT kind, name, norm_hash, sketch FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ?").all(l.artifact_id, l.revision_id)
        .map((o) => ({ kind: o.kind, name: o.name, norm: o.norm_hash, sketch: unpackSketch(o.sketch) }))]))
      const shared = (a, b) => {
        const norms = new Set(b.map((x) => x.norm))
        let n = 0
        for (const x of a) if (norms.has(x.norm) || (x.name && b.some((y) => y.kind === x.kind && y.name === x.name && similarity(x.sketch, y.sketch) >= SIMILAR))) n++
        return n / Math.max(a.length, b.length)
      }
      const score = new Map()
      for (const w of lonelyAdded) {
        if (w.adapter.startsWith("file:")) continue
        const a = itemsOf(w)
        for (const l of lonelyRemoved) {
          const b = oldItems.get(l)
          if (l.adapter !== w.adapter || !a.length || !b.length) continue
          const sc = shared(a, b)
          if (sc >= 0.5) score.set(`${w.rel}\0${l.rel}`, { w, l, sc })
        }
      }
      const best = (pairs) => pairs.sort((x, y) => y.sc - x.sc)[0]
      for (const p of score.values()) {
        const forW = best([...score.values()].filter((q) => q.w === p.w))
        const forL = best([...score.values()].filter((q) => q.l === p.l))
        if (forW === p && forL === p) renamedFrom.set(p.w.rel, { ...p.l, similar: Math.round(p.sc * 100) / 100 })
      }
    }
    const paired = new Set([...renamedFrom.values()].map((x) => x.rel))
    for (const l of removed.filter((x) => paired.has(x.rel) || !onlyIfPaired.has(x))) {
      db.query("DELETE FROM ueg_locations WHERE tree_id = ? AND rel = ?").run(tree.id, l.rel)
      if (![...renamedFrom.values()].some((x) => x.rel === l.rel)) event(db, "file_removed", l.artifact_id, { tree: tree.id, rel: l.rel, revision: l.revision_id }, actor, now)
      stats.removed++
    }
    for (const w of work) {
      const repoRel = place.prefix + w.rel
      let artifact = w.loc?.artifact_id
      if (!artifact) {
        const from = renamedFrom.get(w.rel)
        if (from) {
          artifact = from.artifact_id
          event(db, "artifact_moved", artifact, { tree: tree.id, from: from.rel, to: w.rel, basis: from.similar ? "similar-content" : "same-bytes", ...(from.similar ? { shared: from.similar } : {}) }, actor, now)
        } else {
          const owners = db.query("SELECT artifact_id FROM ueg_artifact_paths WHERE repo_key = ? AND rel_path = ?").all(place.key, repoRel)
          if (owners.length === 1) artifact = owners[0].artifact_id
          else {
            artifact = newId("art")
            db.query("INSERT INTO ueg_artifacts(id, repo_key, rel_path, created_at, basis) VALUES (?, ?, ?, ?, ?)").run(artifact, place.key, repoRel, now, owners.length ? "path-ambiguous" : "new")
            event(db, "artifact_new", artifact, { tree: tree.id, rel: repoRel, owners: owners.map((o) => o.artifact_id) }, actor, now)
          }
        }
        db.query("INSERT OR IGNORE INTO ueg_artifact_paths(artifact_id, repo_key, rel_path) VALUES (?, ?, ?)").run(artifact, place.key, repoRel)
        db.query("UPDATE ueg_artifacts SET rel_path = ? WHERE id = ?").run(repoRel, artifact)
        stats.added++
      } else stats.changed++
      // the revision this one follows, for this artifact: this tree's, else the artifact's most recent anywhere
      const prevRev = w.loc?.revision_id ?? db.query("SELECT revision_id FROM ueg_history WHERE artifact_id = ? ORDER BY last_at DESC LIMIT 1").get(artifact)?.revision_id ?? null
      db.query(`INSERT INTO ueg_history(artifact_id, revision_id, adapter, prev_revision, first_at, last_at) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(artifact_id, revision_id) DO UPDATE SET last_at = excluded.last_at`).run(artifact, w.rev, w.adapter, prevRev, now, now)
      db.query(`INSERT INTO ueg_locations(tree_id, rel, artifact_id, revision_id, adapter, size, mtime_ns, ino, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tree_id, rel) DO UPDATE SET artifact_id = excluded.artifact_id, revision_id = excluded.revision_id, adapter = excluded.adapter, size = excluded.size,
          mtime_ns = excluded.mtime_ns, ino = excluded.ino, observed_at = excluded.observed_at`).run(tree.id, w.rel, artifact, w.rev, w.adapter, w.st.size, w.st.mtime, w.st.ino, now)
      // elements: already placed for this artifact at this revision (another tree holds the same bytes), or placed now
      if (db.query("SELECT 1 FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? LIMIT 1").get(artifact, w.rev)) {
        // placed before: this tree came back to an earlier version (a restore, an undo) or reached one another tree holds.
        // What differs from the version this tree had is still a change here: journaled and invalidated like any other.
        if (prevRev && prevRev !== w.rev) {
          const was = new Map(db.query("SELECT element_id, raw_hash, path FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ?").all(artifact, prevRev).map((o) => [o.element_id, o]))
          const is = new Map(db.query("SELECT element_id, raw_hash, path FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ?").all(artifact, w.rev).map((o) => [o.element_id, o]))
          for (const [el, o] of is) {
            const before = was.get(el)
            if (before && before.raw_hash !== o.raw_hash) {
              touched.set(el, "element_changed")
              event(db, "element_changed", el, { artifact, revision: w.rev, path: o.path, from: before.raw_hash, to: o.raw_hash, basis: "earlier-version" }, actor, now)
            }
          }
          for (const [el, o] of was)
            if (!is.has(el)) {
              touched.set(el, "element_absent")
              event(db, "element_absent", el, { artifact, revision: w.rev, path: o.path, tree: tree.id, rel: w.rel }, actor, now)
            }
        }
        continue
      }
      const parsed = parsedNow.get(keyOf(w)) ?? reparseNeeded(db, w)
      if (!parsed) continue
      const placed = placeElements(db, { artifact, rev: w.rev, prevRev, bytes: w.bytes, items: parsed.items, actor, now, tree: tree.id, rel: w.rel, hint: hints?.get(artifact) })
      stats.pending += placed.pending
      stats.elements_new += placed.new
      stats.elements_continued += placed.continued
      for (const e of placed.changed) touched.set(e, "element_changed")
      for (const e of placed.absent) touched.set(e, "element_absent")
      born.push(...placed.born.map((b) => ({ ...b, artifact, rel: w.rel })))
    }
    // the content root: one hash over the tree's files and revisions
    const rows = db.query("SELECT rel, revision_id FROM ueg_locations WHERE tree_id = ? ORDER BY rel").all(tree.id)
    const root = P.sha(rows.map((r) => `${r.rel}\0${r.revision_id}`).join("\n"))
    const before = db.query("SELECT root FROM ueg_tree_state WHERE tree_id = ?").get(tree.id)?.root
    db.query("INSERT OR REPLACE INTO ueg_tree_state(tree_id, root, files, synced_at) VALUES (?, ?, ?, ?)").run(tree.id, root, rows.length, now)
    stats.root = root
    stats.root_changed = before !== root
  })()
  stats.ms = Math.round(performance.now() - t0)
  stats[INNER] = { touched, born }
  return stats
}

const MOVE_MIN = 24 // bytes: a shorter element (a one-word paragraph, `pass`) is too common to say it moved

/**
 * Files of the tree holding an element with the text (or, top-level, the name) of one born now, changed on disk since read.
 * `among`: the changed files still to be read, when the caller knows them (a tree synced in parts): nothing else is looked at.
 */
function staleHolders(db, tree, born, among = null) {
  if (among && !among.size) return []
  const bornIds = new Set(born.map((b) => b.element))
  const rows = []
  const norms = [...new Set(born.map((b) => b.norm))]
  const names = [...new Set(born.filter((b) => b.name && b.path === b.name).map((b) => b.name))]
  const q = (col, vals) => {
    for (let i = 0; i < vals.length; i += 400) {
      const part = vals.slice(i, i + 400)
      for (const r of db.query(`SELECT DISTINCT o.element_id, l.rel, l.size, l.mtime_ns, l.ino FROM ueg_occurrences o
          CROSS JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
          WHERE +l.tree_id = ? AND o.${col} IN (${part.map(() => "?").join(",")})`).all(tree.id, ...part)) rows.push(r)
    }
  }
  q("norm_hash", norms)
  q("name", names)
  const bornRels = new Set(born.map((b) => b.rel))
  const out = new Set()
  const looked = new Set()
  for (const l of rows) {
    if (bornIds.has(l.element_id) || bornRels.has(l.rel) || looked.has(l.rel)) continue
    looked.add(l.rel)
    if (among) {
      if (among.has(l.rel)) out.add(l.rel)
      continue
    }
    let st = null
    try {
      st = fs.lstatSync(path.join(tree.path, l.rel), { bigint: true })
    } catch {}
    if (!st || Number(st.size) !== l.size || String(st.mtimeNs) !== l.mtime_ns || Number(st.ino) !== l.ino) out.add(l.rel)
  }
  return [...out]
}

/**
 * An element born in this sync that has the text of exactly one element no longer anywhere in this tree (and is the only one
 * born with it) is that element, moved: it keeps its id, pins and relations. Born with the same name and most of the words of
 * one that left (moved and edited): a question, not an answer.
 */
async function followMoves(store, tree, born, touched, actor, now) {
  const db = store.db ?? store
  const out = { moved: 0, pending: 0 }
  const bornIds = new Set(born.map((b) => b.element))
  // candidates by text (any element) and by name (top-level definitions only: a method name repeats across classes), in batches
  const cands = []
  // only elements of this repository (any of its worktrees): the same code in another project is another element
  const repoKey = placeOf(db, tree).key
  // the joins are ordered by hand (CROSS JOIN, +tree_id): by the (tree_id, rel) key every candidate read every file of the tree
  const ofRepo = `AND EXISTS (SELECT 1 FROM ueg_artifact_paths a WHERE a.artifact_id = o.artifact_id AND a.repo_key = ?)
      AND NOT EXISTS (SELECT 1 FROM ueg_occurrences o2 CROSS JOIN ueg_locations l ON l.artifact_id = o2.artifact_id AND l.revision_id = o2.revision_id
        WHERE o2.element_id = o.element_id AND +l.tree_id = ?)`
  const batch = (sql, vals) => {
    for (let i = 0; i < vals.length; i += 400) {
      const part = vals.slice(i, i + 400)
      for (const c of db.query(sql.replace("(%)", `(${part.map(() => "?").join(",")})`)).all(...part, repoKey, tree.id)) cands.push(c)
    }
  }
  batch(`SELECT o.element_id, o.kind, o.name, o.path, o.norm_hash, o.raw_hash, o.sketch FROM ueg_occurrences o JOIN ueg_elements e ON e.id = o.element_id AND e.state = 'active'
      WHERE o.norm_hash IN (%) ${ofRepo}`, [...new Set(born.map((b) => b.norm))])
  batch(`SELECT o.element_id, o.kind, o.name, o.path, o.norm_hash, o.raw_hash, o.sketch FROM ueg_occurrences o JOIN ueg_elements e ON e.id = o.element_id AND e.state = 'active'
      WHERE o.name IN (%) AND o.path = o.name ${ofRepo}`, [...new Set(born.filter((b) => b.name && b.path === b.name).map((b) => b.name))])
  // what is still somewhere in this tree did not move (asked of the table: a common text has thousands of holders)
  const gone = cands.filter((c) => !bornIds.has(c.element_id))
  if (!gone.length) return out
  const byText = new Map()
  const byName = new Map()
  for (const c of gone) {
    const kt = `${c.kind}\0${c.norm_hash}`
    const a = byText.get(kt) ?? byText.set(kt, new Map()).get(kt)
    a.set(c.element_id, c)
    if (c.name && c.path === c.name) {
      const kn = `${c.kind}\0${c.name}`
      const b = byName.get(kn) ?? byName.set(kn, new Map()).get(kn)
      b.set(c.element_id, c)
    }
  }
  const sameText = new Map()
  for (const b of born) sameText.set(`${b.kind}\0${b.norm}`, (sameText.get(`${b.kind}\0${b.norm}`) ?? 0) + 1)
  const taken = new Set()
  for (const b of born) {
    const c = [...(byText.get(`${b.kind}\0${b.norm}`)?.values() ?? [])].filter((x) => !taken.has(x.element_id))
    if (c.length === 1 && sameText.get(`${b.kind}\0${b.norm}`) === 1) {
      const into = c[0].element_id
      taken.add(into)
      mergeElement(db, b.element, into, { actor, now, basis: "moved", artifact: b.artifact, path: b.path, rel: b.rel, tree: tree.id })
      // the same words where they are now: what rested on it still holds (checked again if it was invalidated before)
      if (c[0].raw_hash !== b.raw) touched.set(into, "element_changed")
      else if (touched.get(into) === "element_absent") touched.delete(into)
      else await reconfirm(store, into, { tree: tree.path, actor, now })
      out.moved++
      continue
    }
    if (c.length || !b.name || b.path !== b.name) continue
    const similar = [...(byName.get(`${b.kind}\0${b.name}`)?.values() ?? [])]
      .map((x) => ({ element_id: x.element_id, why: "moved, edited", similarity: Math.round(similarity(b.sketch, unpackSketch(x.sketch)) * 100) / 100 }))
      .filter((x) => x.similarity >= SIMILAR && !taken.has(x.element_id))
    if (!similar.length) continue
    const id = newId("q")
    db.query("UPDATE ueg_elements SET state = 'provisional' WHERE id = ?").run(b.element)
    db.query("INSERT INTO ueg_pending(id, subject, artifact_id, revision_id, path, candidates, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
      .run(id, b.element, b.artifact, db.query("SELECT revision_id FROM ueg_locations WHERE tree_id = ? AND rel = ?").get(tree.id, b.rel)?.revision_id ?? "", b.path, JSON.stringify(similar), "moved from another file and edited?", now)
    event(db, "element_pending", b.element, { question: id, candidates: similar, path: b.path }, actor, now)
    out.pending++
  }
  return out
}

/**
 * `from` is `into`: its occurrences, pins and open questions move to `into`, which now lives where `from` was found; `from`
 * is kept as merged (an id seen before still resolves). Returns what moved, so the answer can be taken back.
 */
function mergeElement(db, from, into, { actor, now, basis, artifact = null, path: p = null, rel = null, tree = null, question = null }) {
  const occ = db.query("SELECT artifact_id, revision_id, path FROM ueg_occurrences WHERE element_id = ?").all(from)
  const pins = db.query("SELECT id FROM pins WHERE kind IN ('element', 'region') AND block = ?").all(from).map((r) => r.id)
  const was = db.query("SELECT artifact_id, path, name FROM ueg_elements WHERE id = ?").get(into)
  db.query("UPDATE ueg_occurrences SET element_id = ?, basis = ? WHERE element_id = ?").run(into, basis === "answered" ? "answered" : "moved", from)
  db.query("UPDATE ueg_elements SET state = 'merged', merged_into = ? WHERE id = ?").run(into, from)
  const at = db.query("SELECT artifact_id, path, name FROM ueg_elements WHERE id = ?").get(from)
  db.query("UPDATE ueg_elements SET artifact_id = ?, path = ?, name = ?, state = 'active' WHERE id = ?").run(artifact ?? at.artifact_id, p ?? at.path, at.name, into)
  db.query("UPDATE pins SET block = ? WHERE kind IN ('element', 'region') AND block = ?").run(into, from)
  const moved = { from, into, occurrences: occ, pins, before: was }
  event(db, basis === "moved" ? "element_moved" : "element_merged", into, { from, basis, question, artifact: artifact ?? at.artifact_id, from_artifact: was?.artifact_id, path: p ?? at.path, tree, rel, moved }, actor, now)
  return moved
}

/** Take back a merge: the occurrences and pins that moved go back to `from`, which is an element of its own again. */
function unmerge(db, m, { actor, now }) {
  for (const o of m.occurrences) db.query("UPDATE ueg_occurrences SET element_id = ?, basis = 'answered' WHERE artifact_id = ? AND revision_id = ? AND path = ? AND element_id = ?").run(m.from, o.artifact_id, o.revision_id, o.path, m.into)
  for (const id of m.pins) db.query("UPDATE pins SET block = ? WHERE id = ?").run(m.from, id)
  db.query("UPDATE ueg_elements SET state = 'active', merged_into = NULL WHERE id = ?").run(m.from)
  if (m.before) db.query("UPDATE ueg_elements SET artifact_id = ?, path = ?, name = ? WHERE id = ?").run(m.before.artifact_id, m.before.path, m.before.name, m.into)
  event(db, "element_unmerged", m.into, { from: m.from }, actor, now)
}

/**
 * An element found again with the same words (moved back into view): relations about it that went STALE because it was gone
 * are checked again the ordinary way (supported by their pins, verified on the names they stand on, activated).
 */
async function reconfirm(store, element, { tree, actor, now }) {
  if (!store.pin || !store.db) return []
  const db = store.db
  const back = []
  for (const l of db.query("SELECT n FROM links WHERE (src = ? OR dst = ?) AND state = 'STALE'").all(element, element)) back.push(...[await reaffirm(store, l.n, { tree, actor, now })].filter(Boolean))
  return back
}

/**
 * A STALE relation between two elements whose words still say it: every pin on one side still reads back as pinned, and the
 * other side still exists under the name the relation stands on. That side is pinned again as it is now, and the relation
 * goes through support, verification (on that name) and activation again: a REFERENCES relation does not stop holding
 * because the body of what it names changed. Returns the relation number when it is ACTIVE again.
 */
export async function reaffirm(store, n, { tree = null, actor = "ueg-sync", now = Date.now() } = {}) {
  const db = store.db
  const l = R.get(store, n)
  if (l?.state !== "STALE" || !["REFERENCES", "CALLS", "IMPORTS"].includes(l.rel) || !l.src.startsWith("el:") || !l.dst.startsWith("el:")) return null
  const name = db.query("SELECT name FROM ueg_elements WHERE id = ? AND state = 'active'").get(l.dst)?.name
  const treeId = tree ? treeIdOf(store, tree) : null
  if (!name || !locate(store, l.dst, { tree: treeId }).length) return null
  const pins = store.pinsOf(`link:${n}`)
  const said = pins.filter((p) => p.block !== l.dst)
  if (!said.length || !said.every((p) => P.verify(p, P.read(null, p)).state === "valid")) return null
  // the words still name it as it is called now (a rename is not said by them): else it stays STALE, untouched
  const term = name.split(".").at(-1)
  if (!said.some((p) => R.hasTerm(P.spanText(p, P.read(null, p)), term))) return null
  let fresh
  try {
    fresh = pinElement(store, { element: l.dst, tree: treeId, origin: l.origin ?? actor })
  } catch {
    return null
  }
  for (const p of pins.filter((x) => x.block === l.dst && x.id !== fresh.id)) db.query("DELETE FROM pin_refs WHERE pin_id = ? AND owner = ?").run(p.id, `link:${n}`)
  R.support(store, null, n, [...said.map((pin) => ({ pin })), { pin: fresh }])
  const v = await R.verify(store, null, n, { terms: [term] })
  if (v.state !== "VERIFIED") return null
  R.activate(store, n)
  event(db, "relation_reaffirmed", l.dst, { relation: n, name }, actor, now)
  return n
}

/** Re-examine what rests on elements that changed or left: pins, the relations they back, the facts depending on them. */
function invalidate(store, touched, actor) {
  const db = store.db ?? store
  const out = { pins: {}, relations: [], dependents: 0 }
  const els = [...touched.keys()]
  const ids = []
  for (let i = 0; i < els.length; i += 500) {
    const part = els.slice(i, i + 500)
    ids.push(...db.query(`SELECT id FROM pins WHERE kind IN ('element', 'region') AND block IN (${part.map(() => "?").join(",")})`).all(...part).map((r) => r.id))
  }
  if (ids.length && store.pin) {
    const r = checkNow(store, ids)
    out.pins = r.counts
    out.states = r.states
    out.relations = settle(store, r.affected, actor)
    // relations already out of the network on these pins (a pin check found the file changed before this sync read it):
    // examined again with the rest, by the bytes now
    for (let i = 0; i < ids.length; i += 500) {
      const part = ids.slice(i, i + 500)
      for (const { owner } of db.query(`SELECT DISTINCT owner FROM pin_refs WHERE owner LIKE 'link:%' AND pin_id IN (${part.map(() => "?").join(",")})`).all(...part)) {
        const n = Number(owner.slice(5))
        if (!out.relations.includes(n) && R.get(store, n)?.state === "STALE") out.relations.push(n)
      }
    }
  }
  if (store.invalidateDependents) for (const [el, reason] of touched) out.dependents += store.invalidateDependents(el, reason, actor).length
  return out
}

/** Owners of pins that no longer hold: a relation leaves the network (STALE, its dependents re-examined); a fact is marked to
 *  be verified again. Returns the relations moved. */
export function settle(store, affected, actor) {
  const moved = []
  for (const owner of affected) {
    if (owner.startsWith("link:")) {
      const n = Number(owner.slice(5))
      const l = R.get(store, n)
      // one backing pin that no longer holds puts the relation in doubt (as relations.refresh does): the value may have been
      // in that one
      if (l && ["SUPPORTED", "VERIFIED", "ACTIVE"].includes(l.state)) {
        R.markStale(store, n)
        moved.push(n)
      }
    } else if (owner.startsWith("fact:") && store.has?.("facts")) {
      store.db.query("UPDATE facts SET revalidate = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ reason: "element_evidence_changed", source: owner, at: Date.now() }), Date.now(), owner.slice(5))
      store.invalidateDependents?.(owner, "element_evidence_changed", actor)
    }
  }
  return moved
}

// A revision parsed before (for another artifact) is not parsed again: its items are read back from that artifact's occurrences
// when they exist, else it is parsed now (synchronously impossible: the caller's next sync handles it).
// The items carry the hashes stored with them (an element located by page or region holds no byte range to hash again).
function reparseNeeded(db, w) {
  const r = db.query("SELECT coverage FROM ueg_revisions WHERE id = ? AND adapter = ?").get(w.rev, w.adapter)
  if (!r || r.coverage.startsWith("file-only")) return r ? { items: [] } : null
  const other = db.query(`SELECT h.artifact_id FROM ueg_history h WHERE h.revision_id = ? AND h.adapter = ?
    AND EXISTS (SELECT 1 FROM ueg_occurrences o WHERE o.artifact_id = h.artifact_id AND o.revision_id = h.revision_id) LIMIT 1`).get(w.rev, w.adapter)
  if (!other) return { items: [] }
  return { items: itemsOf(db, other.artifact_id, w.rev) }
}

/** A revision's items as the parser gave them, from its occurrences in an artifact (with their content hashes). */
function itemsOf(db, artifact, rev) {
  const occ = db.query("SELECT * FROM ueg_occurrences WHERE revision_id = ? AND artifact_id = ? ORDER BY ord").all(rev, artifact)
  const byPath = new Map(occ.map((o, i) => [o.path, i]))
  return occ.map((o) => ({ kind: o.kind, name: o.name, path: o.path, start: o.start_byte, end: o.end_byte, line_from: o.line_from, line_to: o.line_to,
    parent: o.parent_path != null && byPath.has(o.parent_path) ? byPath.get(o.parent_path) : -1, sig: o.sig, ...(o.detail ? JSON.parse(o.detail) : {}),
    h: { raw: o.raw_hash, norm: o.norm_hash, shape: o.shape_hash, sig: o.sig_hash, sketch: unpackSketch(o.sketch) } }))
}

/** Place a revision's items as occurrences of elements of the artifact, continuing the previous revision's where evidence says so. */
function placeElements(db, { artifact, rev, prevRev, bytes, items, actor, now, tree, rel, hint = null }) {
  const counts = { new: 0, continued: 0, pending: 0, changed: [], absent: [], born: [] }
  const withH = items.map((it) => ({ ...it, h: it.h ?? hashes(bytes, it) }))
  const prev = prevRev
    ? db.query("SELECT element_id, path, kind, raw_hash, norm_hash, shape_hash, sketch, start_byte, end_byte FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ?").all(artifact, prevRev)
        .map((o) => ({ ...o, sketch: unpackSketch(o.sketch) }))
    : []
  // an edit says which element it wrote at which range: that item is that element (when the revision is the one it wrote)
  const fixed = new Map()
  if (hint && hint.revision === rev) withH.forEach((it, i) => it.start === hint.start && it.end === hint.end && it.kind === hint.kind && fixed.set(i, hint.element_id))
  const decided = continuity(prev, withH, fixed)
  const prevById = new Map(prev.map((o) => [o.element_id, o]))
  const ins = db.query(`INSERT INTO ueg_occurrences(artifact_id, revision_id, path, element_id, kind, name, parent_path, start_byte, end_byte, line_from, line_to,
    raw_hash, norm_hash, shape_hash, sig_hash, sketch, sig, detail, basis, ord) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`)
  withH.forEach((it, i) => {
    const d = decided[i]
    let el = d.element_id
    if (el) {
      counts.continued++
      db.query("UPDATE ueg_elements SET path = ?, name = ? WHERE id = ?").run(it.path, it.name ?? null, el)
      // its bytes are not what they were: what was said or pinned about it may not hold
      const before = prevById.get(el)?.raw_hash
      if (before !== it.h.raw) {
        counts.changed.push(el)
        // who changed it (the actor: a tool call, an edit, a sync of what was found on disk)
        if (before) event(db, "element_changed", el, { artifact, revision: rev, path: it.path, from: before, to: it.h.raw }, actor, now)
      }
      if (d.basis !== "path" && d.basis !== "same-bytes") event(db, "element_continued", el, { artifact, revision: rev, path: it.path, basis: d.basis }, actor, now)
    } else {
      el = newId("el")
      const provisional = d.basis === "pending"
      db.query("INSERT INTO ueg_elements(id, artifact_id, kind, name, path, born_rev, born_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)").run(el, artifact, it.kind, it.name ?? null, it.path, rev, now, provisional ? "provisional" : "active")
      counts.new++
      if (provisional) {
        const id = newId("q")
        db.query("INSERT INTO ueg_pending(id, subject, artifact_id, revision_id, path, candidates, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)").run(id, el, artifact, rev, it.path, JSON.stringify(d.candidates), "uncertain continuation", now)
        event(db, "element_pending", el, { artifact, revision: rev, path: it.path, question: id, candidates: d.candidates }, actor, now)
        counts.pending++
      } else {
        if (prevRev) event(db, "element_new", el, { artifact, revision: rev, path: it.path }, actor, now)
        if (it.kind !== "import" && it.end - it.start >= MOVE_MIN) counts.born.push({ element: el, kind: it.kind, name: it.name ?? null, path: it.path, norm: it.h.norm, raw: it.h.raw, sketch: it.h.sketch })
      }
    }
    const detail = {}
    if (it.calls?.length) detail.calls = it.calls
    if (it.module) detail.module = it.module
    if (it.loc) detail.loc = it.loc
    ins.run(artifact, rev, it.path, el, it.kind, it.name ?? null, it.parent >= 0 ? items[it.parent].path : null, it.start, it.end, it.line_from ?? null, it.line_to ?? null,
      it.h.raw, it.h.norm, it.h.shape, it.h.sig, it.h.sketch.length ? packSketch(it.h.sketch) : null, it.sig ?? null, Object.keys(detail).length ? JSON.stringify(detail) : null, d.element_id ? d.basis : d.basis === "pending" ? "pending" : "new", i)
  })
  // elements of the previous revision not here any more
  if (prevRev) {
    const here = new Set(decided.map((d) => d.element_id).filter(Boolean))
    for (const o of prev)
      if (!here.has(o.element_id)) {
        event(db, "element_absent", o.element_id, { artifact, revision: rev, path: o.path, tree, rel }, actor, now)
        counts.absent.push(o.element_id)
      }
  }
  return counts
}

// ---------------------------------------------------------------- pending questions
export function pending(store, { artifact = null } = {}) {
  const db = store.db ?? store
  ensureSchema(db)
  return db.query(`SELECT * FROM ueg_pending WHERE resolved_at IS NULL${artifact ? " AND artifact_id = ?" : ""} ORDER BY created_at`).all(...(artifact ? [artifact] : []))
    .map((q) => ({ ...q, candidates: JSON.parse(q.candidates) }))
}

/**
 * Answer a pending question: `continues` (one of its candidates) makes the provisional element that element (its occurrences
 * move to it); null makes it a new element of its own. The answer and who gave it go to the journal.
 */
export function resolvePending(store, id, { continues = null, actor, evidence = null, now = Date.now() }) {
  const db = store.db ?? store
  const q = db.query("SELECT * FROM ueg_pending WHERE id = ?").get(id)
  if (!q) throw new Error(`no question ${id}`)
  if (!actor) throw new Error("an answer names who gives it")
  const cands = JSON.parse(q.candidates)
  if (continues && !cands.some((c) => c.element_id === continues)) throw new Error(`${continues} is not a candidate of ${id}`)
  const before = q.resolution ?? null
  if (before === (continues ? `continues:${continues}` : "new")) return { subject: q.subject, continues, unchanged: true }
  db.transaction(() => {
    // an answer given before is taken back first (a wrong answer can be corrected; the journal keeps both)
    if (before?.startsWith("continues:")) {
      const ev = db.query("SELECT data FROM ueg_events WHERE kind = 'element_merged' AND subject = ? ORDER BY rowid DESC LIMIT 50").all(before.slice(10))
        .map((r) => JSON.parse(r.data)).find((d) => d.question === id)
      if (!ev?.moved) throw new Error(`the earlier answer to ${id} cannot be taken back (its record is gone)`)
      unmerge(db, ev.moved, { actor, now })
    }
    if (continues) mergeElement(db, q.subject, continues, { actor, now, basis: "answered", question: id })
    else db.query("UPDATE ueg_elements SET state = 'active' WHERE id = ?").run(q.subject)
    db.query("UPDATE ueg_pending SET resolved_at = ?, resolution = ?, resolved_by = ? WHERE id = ?").run(now, continues ? `continues:${continues}` : "new", actor, id)
    event(db, "pending_resolved", q.subject, { question: id, continues, evidence, ...(before ? { corrects: before } : {}) }, actor, now)
  })()
  return { subject: q.subject, continues, ...(before ? { corrected: before } : {}) }
}

// ---------------------------------------------------------------- reading elements now
/** Where an element is now: its occurrence in the revision each live location holds (the given tree first). */
export function locate(store, elementId, { tree = null } = {}) {
  const db = store.db ?? store
  const el = db.query("SELECT * FROM ueg_elements WHERE id = ?").get(elementId)
  if (!el) return []
  const id = el.state === "merged" ? el.merged_into : el.id
  return db.query(`SELECT o.*, l.tree_id, l.rel, l.size, l.mtime_ns, l.adapter, t.path AS tree_path FROM ueg_occurrences o
      JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      JOIN ueg_trees t ON t.id = l.tree_id AND t.gone_at IS NULL
      WHERE o.element_id = ? AND (? = '' OR l.tree_id = ?) ORDER BY l.observed_at DESC`).all(id, tree ?? "", tree ?? "")
}
// A tree named is the only one looked in: an element (one identity across the worktrees of a repository) is never read or
// edited in another worktree than the one asked for (the acceptance probe P14 wrote the hotfix worktree's copy).

/**
 * The files an element is in now (absolute, the copy readNow would read first). For one that is in none any more: the files
 * its artifact had that name in, in the live trees of its repository. What was kept of it is theirs.
 */
export function filesOf(store, elementId, { tree = null } = {}) {
  const db = store.db ?? store
  const now = locate(store, elementId, { tree }).map((o) => path.join(o.tree_path, o.rel))
  if (now.length) return [...new Set(now)]
  return [...new Set(db.query(`SELECT DISTINCT t.*, p.rel_path FROM ueg_occurrences o JOIN ueg_artifact_paths p ON p.artifact_id = o.artifact_id
      JOIN ueg_trees t ON t.gone_at IS NULL AND (t.repo_id = p.repo_key OR t.id = p.repo_key) WHERE o.element_id = ?`).all(elementId).flatMap((t) => {
    const prefix = placeOf(db, t).prefix
    return t.rel_path.startsWith(prefix) ? [path.join(t.path, t.rel_path.slice(prefix.length))] : []
  }))]
}

/** The live trees an element is in now. */
export function treesOf(store, elementId) {
  const db = store.db ?? store
  const el = db.query("SELECT id, state, merged_into FROM ueg_elements WHERE id = ?").get(elementId)
  if (!el) return []
  return db.query(`SELECT DISTINCT t.id, t.path, t.kind, t.head FROM ueg_occurrences o JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      JOIN ueg_trees t ON t.id = l.tree_id AND t.gone_at IS NULL WHERE o.element_id = ?`).all(el.state === "merged" ? el.merged_into : el.id)
}

/** The element's bytes as the file holds them now, if the file still has the revision recorded; else why not. */
export function readNow(store, elementId, { tree = null } = {}) {
  const at = locate(store, elementId, { tree })
  if (!at.length) return { why: "gone" } // in no file of any live tree now
  let unreadable = 0
  for (const o of at) {
    let bytes
    try {
      bytes = fs.readFileSync(path.join(o.tree_path, o.rel))
    } catch {
      unreadable++
      continue
    }
    if (revOf(bytes) !== o.revision_id) return { why: "outdated", at: o }
    const loc = o.start_byte === o.end_byte && o.detail ? JSON.parse(o.detail).loc : null
    if (loc) {
      // an element of a document or a media file: what the adapter reads at its place, now, from these very bytes
      // by the adapter that read these bytes (a .docx that is a workbook was read as one)
      const got = extractDoc({ doc: o.adapter?.startsWith("doc:") ? o.adapter.slice(4) : adapterFor(o.rel).doc, abs: path.join(o.tree_path, o.rel), sha: hexOf(o.revision_id), loc })
      return Buffer.isBuffer(got) ? { bytes: got, at: o, file: bytes, located: true } : { why: got.why, at: o }
    }
    return { bytes: bytes.subarray(o.start_byte, o.end_byte), at: o, file: bytes }
  }
  return { why: unreadable ? "unavailable" : "gone" }
}

/**
 * Pin an element (or a byte range inside it: `start`/`end` relative to the element) as it is in a file now. The pin is
 * the shared registry's (pins.mjs, store.addPin): session_id = artifact, message_id = revision, block = element; its block
 * bytes are the element's bytes, so an edit elsewhere in the file leaves it valid.
 */
export function pinElement(store, { element, tree = null, start = null, end = null, origin = "ueg", owner = null, role = "evidence" }) {
  const r = readNow(store, element, { tree })
  if (!r.bytes) throw Object.assign(new Error(`element ${element} cannot be pinned now: ${r.why}`), { code: r.why.toUpperCase() })
  const o = r.at
  const s = start ?? 0
  const e = end ?? r.bytes.length
  const pin = P.make({ session_id: o.artifact_id, message_id: o.revision_id, block: o.element_id, bytes: r.bytes, start: s, end: e, origin })
  pin.kind = "element"
  pin.locator = { tree: o.tree_path, rel: o.rel, path: o.path, lines: [o.line_from, o.line_to], file_start: o.start_byte + s }
  if (store.addPin && store.addPin(pin, owner, role)) keepPinned(store, pin.id, r.bytes.subarray(s, e))
  return pin
}

/** The digest a forgotten path is kept under (forget.mjs). */
export const forgetKey = (key, rel) => createHash("sha256").update(`${key}\0${rel}`).digest("hex").slice(0, 32)
/** The digest a forgotten element's normalized text is kept under: keyed by repository, not the stored norm hash. */
export const forgetMark = (key, norm) => createHash("sha256").update(`${key}\0norm\0${norm}`).digest("hex").slice(0, 32)

export const BLOB_MAX = 1 << 20
/** Keep a pin's bytes as they were (content-addressed; at most BLOB_MAX: a larger span keeps only its hash). */
function keepPinned(store, pinId, bytes) {
  const db = store.db
  if (!db || bytes.length > BLOB_MAX || !db.query("SELECT 1 FROM pins WHERE id = ?").get(pinId)) return
  const hash = createHash("sha256").update(bytes).digest("hex")
  db.query("INSERT OR IGNORE INTO ueg_blobs(hash, bytes, size, created_at) VALUES (?, ?, ?, ?)").run(hash, bytes, bytes.length, Date.now())
  db.query("INSERT OR IGNORE INTO ueg_pin_blobs(pin_id, hash) VALUES (?, ?)").run(pinId, hash)
}

/** What a pin held when it was made, whatever the file holds now: {bytes, hash} or {why}. */
export function pinnedBytes(store, pinId) {
  const r = store.db.query("SELECT b.bytes, b.hash FROM ueg_pin_blobs p JOIN ueg_blobs b ON b.hash = p.hash WHERE p.pin_id = ?").get(pinId)
  return r ? { bytes: Buffer.from(r.bytes), hash: r.hash } : { why: store.pin?.(pinId) ? "not-kept" : "gone" }
}

/** Blobs no pin holds any more (their pins were dropped or forgotten): deleted (secure_delete wipes the pages). */
export function dropUnpinnedBlobs(store) {
  return store.db.query("DELETE FROM ueg_blobs WHERE hash NOT IN (SELECT hash FROM ueg_pin_blobs)").run().changes
}

/**
 * A region of a located element, read now: a box of an image or of a PDF page, a time range of a video or audio stream.
 * Nothing of it is read before it is asked for. `region`: {bbox: [x0, y0, x1, y1]} or {t0, t1} (seconds).
 */
export function readRegion(store, elementId, region, { tree = null } = {}) {
  const at = locate(store, elementId, { tree })
  if (!at.length) return { why: "gone" }
  const o = at[0]
  const loc = o.detail ? JSON.parse(o.detail).loc : null
  if (!loc) return { why: "not-located" }
  const r = { ...loc }
  if (region.bbox) {
    const [x0, y0, x1, y1] = region.bbox
    const [w, h] = loc.size ?? [Infinity, Infinity]
    if (!(x0 >= 0 && y0 >= 0 && x1 > x0 && y1 > y0 && x1 <= w && y1 <= h)) return { why: "out-of-bounds" }
    Object.assign(r, { bbox: region.bbox, region: true })
  } else if (region.t0 != null && region.t1 != null) {
    const dur = loc.duration != null ? Number(loc.duration) : Infinity
    if (!(region.t0 >= 0 && region.t1 > region.t0 && region.t1 <= dur + 1e-6)) return { why: "out-of-bounds" }
    Object.assign(r, { t0: region.t0, t1: region.t1, stream: loc.index ?? null })
  } else return { why: "bad-region" }
  let bytes
  try {
    bytes = fs.readFileSync(path.join(o.tree_path, o.rel))
  } catch {
    return { why: "unavailable" }
  }
  if (revOf(bytes) !== o.revision_id) return { why: "outdated", at: o }
  const got = extractDoc({ doc: o.adapter?.startsWith("doc:") ? o.adapter.slice(4) : adapterFor(o.rel).doc, abs: path.join(o.tree_path, o.rel), sha: hexOf(o.revision_id), loc: r })
  return Buffer.isBuffer(got) ? { bytes: got, at: o } : { why: got.why, at: o }
}

/** Pin a region of a located element (readRegion). The pin holds the region's content hash; a changed file makes it stale
 *  (an old box or time is never carried to new content as if it were the same place). */
export function pinRegion(store, { element, region, tree = null, origin = "ueg", owner = null, role = "evidence" }) {
  const treeId = tree ? treeIdOf(store, fs.realpathSync(tree)) : null
  const r = readRegion(store, element, region, { tree: treeId })
  if (!r.bytes) throw Object.assign(new Error(`region of ${element} cannot be pinned now: ${r.why}`), { code: r.why.toUpperCase() })
  const o = r.at
  const pin = P.make({ session_id: o.artifact_id, message_id: o.revision_id, block: o.element_id, bytes: r.bytes, start: 0, end: r.bytes.length, origin })
  pin.kind = "region"
  pin.locator = { tree: o.tree_path, rel: o.rel, path: o.path, region }
  if (store.addPin && store.addPin(pin, owner, role)) keepPinned(store, pin.id, r.bytes)
  return pin
}

/**
 * Register element pins with the shared pin registry for this store: every reader of pins (relations, explore, the check of
 * all pins) then reads an element pin's bytes from the file as it is now. One store per process (the plugin's).
 */
export function attach(store) {
  ensureSchema(store.db ?? store)
  P.useReader("element", {
    read: (pin) => readNow(store, pin.block, { tree: pin.locator?.tree ? treeIdOf(store, pin.locator.tree) : null }).bytes ?? null,
    why: (pin) => readNow(store, pin.block).why ?? "gone",
  })
  P.useReader("region", {
    read: (pin) => readRegion(store, pin.block, pin.locator?.region ?? {}, { tree: pin.locator?.tree ? treeIdOf(store, pin.locator.tree) : null }).bytes ?? null,
    why: (pin) => readRegion(store, pin.block, pin.locator?.region ?? {}).why ?? "gone",
  })
}
const treeIdOf = (store, p) => (store.db ?? store).query("SELECT id FROM ueg_trees WHERE path = ?").get(p)?.id ?? null

/**
 * Check element pins after bringing their files up to date: each file a pin rests on is synced first (so a changed file is
 * re-read, never assumed), then the registry's check runs. A pin whose pinned bytes are still in its element exactly once
 * (at a line start) is moved there; one whose element changed around it otherwise is stale; one whose element is not in any
 * file now is gone; one whose file cannot be read is unavailable.
 */
export async function checkElementPins(store, ids = null, opts = {}) {
  const db = store.db ?? store
  const list = ids ?? db.query("SELECT id FROM pins WHERE kind IN ('element', 'region')").all().map((r) => r.id)
  const byTree = new Map()
  for (const id of list) {
    const pin = store.pin(id)
    if (!pin?.locator?.tree) continue
    for (const o of db.query("SELECT l.rel, t.path FROM ueg_locations l JOIN ueg_trees t ON t.id = l.tree_id WHERE l.artifact_id = ? AND t.gone_at IS NULL").all(pin.session_id))
      (byTree.get(o.path) ?? byTree.set(o.path, new Set()).get(o.path)).add(o.rel)
  }
  const during = {} // pins the sync itself checked (their element changed): what it found is their outcome
  for (const [tree, rels] of byTree) Object.assign(during, (await syncTree(store, tree, { ...opts, files: [...rels] })).invalidated?.states ?? {})
  const rest = list.filter((id) => !(id in during))
  const r = checkNow(store, rest)
  settle(store, r.affected, opts.actor ?? "ueg-sync")
  const counts = { valid: 0, moved: 0, stale: 0, gone: 0, unavailable: 0, outdated: 0 }
  for (const id of list) {
    const s = during[id] ?? r.states[id]
    if (s) counts[s]++
  }
  return counts
}

/** Check element pins against the files as recorded now (no sync); the owners of those that no longer hold. */
function checkNow(store, list) {
  const db = store.db ?? store
  const counts = { valid: 0, moved: 0, stale: 0, gone: 0, unavailable: 0, outdated: 0 }
  const states = {}
  const affected = new Set()
  for (const id of list) {
    const pin = store.pin(id)
    if (!pin) continue
    const treeId = pin.locator?.tree ? treeIdOf(store, pin.locator.tree) : null
    const region = pin.kind === "region"
    const r = region ? readRegion(store, pin.block, pin.locator?.region ?? {}, { tree: treeId }) : readNow(store, pin.block, { tree: treeId })
    let v
    if (!r.bytes) v = { state: ["out-of-bounds", "not-located", "bad-region"].includes(r.why) ? "stale" : r.why }
    else {
      v = P.verify(pin, r.bytes)
      if (v.state === "stale" && !region && !r.located) {
        const found = findAtLineStarts(r.bytes, pin)
        if (found != null) v = { state: "moved", pin: { start: found, end: found + (pin.end - pin.start), block_hash: P.sha(r.bytes), message_id: r.at.revision_id } }
      } else if (v.state === "valid" && r.at.revision_id !== pin.message_id) {
        // the element is unchanged, the file around it changed: the pin now reads that revision
        db.query("UPDATE pins SET message_id = ? WHERE id = ?").run(r.at.revision_id, id)
      }
    }
    counts[v.state]++
    states[id] = v.state
    store.markPin(id, v.state, v.pin)
    if (v.state === "stale" || v.state === "gone") for (const o of db.query("SELECT owner FROM pin_refs WHERE pin_id = ?").all(id)) affected.add(o.owner)
  }
  return { counts, states, affected: [...affected] }
}

/** The one line-aligned place in `bytes` whose bytes hash to the pin's hash, or null (none, or more than one). */
function findAtLineStarts(bytes, pin) {
  const len = pin.end - pin.start
  const hits = []
  for (let i = 0; i + len <= bytes.length; i = bytes.indexOf(10, i) + 1) {
    if (P.sha(bytes.subarray(i, i + len)) === pin.hash) hits.push(i)
    if (hits.length > 1 || bytes.indexOf(10, i) < 0) break
  }
  return hits.length === 1 ? hits[0] : null
}

// ---------------------------------------------------------------- what is where
/** The elements of a file as it is in a tree now (its current revision's occurrences), in order, with their element ids. */
export function elementsOf(store, treePath, rel) {
  const db = store.db ?? store
  const t = db.query("SELECT id FROM ueg_trees WHERE path = ?").get(fs.realpathSync(treePath))
  const l = t && db.query("SELECT * FROM ueg_locations WHERE tree_id = ? AND rel = ?").get(t.id, rel)
  if (!l) return null
  const rev = db.query("SELECT adapter, coverage, errors, error FROM ueg_revisions WHERE id = ? AND adapter = ?").get(l.revision_id, l.adapter)
  const items = db.query(`SELECT o.*, e.state FROM ueg_occurrences o JOIN ueg_elements e ON e.id = o.element_id
    WHERE o.artifact_id = ? AND o.revision_id = ? ORDER BY o.start_byte, o.end_byte DESC, o.ord`).all(l.artifact_id, l.revision_id)
  return { artifact: l.artifact_id, revision: l.revision_id, ...rev, elements: items.map((o) => ({ element: o.element_id, state: o.state, kind: o.kind, path: o.path, lines: [o.line_from, o.line_to], bytes: [o.start_byte, o.end_byte], hash: o.raw_hash, basis: o.basis, sig: o.sig, ...(o.detail ? JSON.parse(o.detail) : {}) })) }
}

/** An element's history: every revision it was in, with path, lines and how it was carried there; and the journal about it. */
export function history(store, elementId, { git: withGit = true } = {}) {
  const db = store.db ?? store
  // ids that became this one (a move found, an answer given): their past is its past
  const ids = [elementId, ...db.query("SELECT id FROM ueg_elements WHERE merged_into = ?").all(elementId).map((r) => r.id)]
  const inIds = ids.map(() => "?").join(",")
  const occ = db.query(`SELECT o.revision_id, o.path, o.line_from, o.line_to, o.basis, o.raw_hash, h.first_at, a.rel_path AS file FROM ueg_occurrences o
    LEFT JOIN ueg_history h ON h.artifact_id = o.artifact_id AND h.revision_id = o.revision_id LEFT JOIN ueg_artifacts a ON a.id = o.artifact_id
    WHERE o.element_id = ? ORDER BY h.first_at`).all(elementId)
  const events = db.query(`SELECT at, kind, subject, data, actor FROM ueg_events WHERE subject IN (${inIds}) ORDER BY seq`).all(...ids).map((e) => ({ ...e, data: JSON.parse(e.data) }))
  // the files it was in, and how each was renamed or moved
  const arts = [...new Set(db.query("SELECT DISTINCT artifact_id FROM ueg_occurrences WHERE element_id = ?").all(elementId).map((r) => r.artifact_id))]
  const files = arts.length
    ? db.query(`SELECT at, subject AS artifact, data, actor FROM ueg_events WHERE kind = 'artifact_moved' AND subject IN (${arts.map(() => "?").join(",")}) ORDER BY seq`).all(...arts)
        .map((e) => ({ at: e.at, artifact: e.artifact, ...JSON.parse(e.data), actor: e.actor }))
    : []
  // the pins on it, with what each held when made (text when it is text)
  const pins = db.query("SELECT p.id, p.state, p.origin, p.created_at, p.kind, b.hash, b.size, b.bytes FROM pins p LEFT JOIN ueg_pin_blobs pb ON pb.pin_id = p.id LEFT JOIN ueg_blobs b ON b.hash = pb.hash WHERE p.block = ? AND p.kind IN ('element', 'region') ORDER BY p.created_at").all(elementId)
    .map(({ bytes, ...p }) => {
      const buf = bytes ? Buffer.from(bytes) : null
      const text = buf && p.kind === "element" ? buf.toString("utf8") : null
      return { ...p, ...(text != null && !text.includes("\uFFFD") ? { text: text.slice(0, 20000) } : {}) }
    })
  return { element: db.query("SELECT * FROM ueg_elements WHERE id = ?").get(elementId), revisions: occ, files, events, pins, ...(withGit ? { git: gitHistory(store, elementId) } : {}) }
}

/**
 * What git says about an element where it is now: the commits that touched its lines (git log -L), and the commits where its
 * first line appeared in or left a file (git log -S), which show a move between files git itself does not follow. Source: git.
 */
function gitHistory(store, elementId) {
  const at = locate(store, elementId)[0]
  if (!at) return null
  const t = (store.db ?? store).query("SELECT kind FROM ueg_trees WHERE id = ?").get(at.tree_id)
  if (t?.kind !== "worktree" || !at.line_from) return null
  const parse = (out) => (out ?? "").split("\n").filter((l) => l.includes("\0")).map((l) => {
    const [commit, when, subject] = l.split("\0")
    return { commit, at: when, subject }
  })
  const lines = parse(git(at.tree_path, ["log", "-s", "-n", "30", "--format=%h%x00%cI%x00%s", `-L${at.line_from},${at.line_to}:${at.rel}`]))
  // its first line as the file has it (the parser's signature is normalized)
  const r = readNow(store, elementId, { tree: at.tree_id })
  const first = r.bytes ? r.bytes.subarray(0, 400).toString("utf8").split("\n")[0].trim() : ""
  let moves = []
  if (first.length >= 8) {
    const out = git(at.tree_path, ["log", "-n", "30", "--format=@%h%x00%cI%x00%s", "--name-status", `-S${first}`]) ?? ""
    for (const block of out.split("\n@").filter(Boolean)) {
      const [head, ...rest] = block.replace(/^@/, "").split("\n")
      const [commit, when, subject] = head.split("\0")
      moves.push({ commit, at: when, subject, files: rest.filter(Boolean).map((l) => l.split("\t")).map(([status, ...ps]) => ({ status, path: ps.join(" → ") })) })
    }
  }
  return { file: at.rel, lines, first_line: first || null, appeared_or_left: moves, source: "git" }
}

/** What one tool call changed (its id as Core and Trace record it): the element journal entries whose actor is that call. */
export function changedBy(store, callID) {
  const db = store.db ?? store
  if (!callID) return []
  const tail = `/${callID}`
  // exact: the actor ends with "/<call id>" (no pattern matching on the id)
  return db.query("SELECT at, kind, subject AS element, data, actor FROM ueg_events WHERE substr(actor, 1, 5) = 'tool:' AND substr(actor, -?) = ? ORDER BY seq").all(tail.length, tail)
    .map((e) => ({ ...e, data: JSON.parse(e.data) }))
}

/**
 * What the change follower could not attribute to this call alone: changes synced together with other calls'
 * (`attribution_coalesced`) and syncs that failed (`follow_incomplete`). `listed`: the event names this call; otherwise its
 * call list was cut short (`omitted`) and the call may be among those not listed. Both kinds are returned (Codex round 6).
 */
export function coalescedFor(store, callID) {
  const db = store.db ?? store
  if (!callID) return []
  const tail = `/${callID}`
  return db.query(`SELECT at, kind, subject, data FROM ueg_events WHERE kind IN ('attribution_coalesced', 'follow_incomplete') AND
      (EXISTS (SELECT 1 FROM json_each(data, '$.calls') j WHERE substr(j.value, -?) = ?) OR json_extract(data, '$.omitted') > 0) ORDER BY seq`).all(tail.length, tail)
    .map((e) => ({ at: e.at, kind: e.kind, subject: e.subject, ...JSON.parse(e.data) }))
    .map((e) => ({ ...e, listed: e.calls.some((c) => c.endsWith(tail)) }))
}

export const _internal = { revOf, hexOf, listFiles, enc }
