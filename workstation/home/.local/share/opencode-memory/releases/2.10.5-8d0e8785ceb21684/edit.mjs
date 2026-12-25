// UEG L5: a precise edit of one element of a file. The element is found by its identity in the file as it is now (never by a
// path or byte offset remembered from before); the bytes the caller saw are checked (their hash, or the exact text replaced);
// only that element's byte range is replaced; the result is parsed before anything is written, and refused when it breaks
// the parse or changes anything outside the element; the file is written only if nobody changed it in between, atomically;
// then it is read back, synced, and the edit is confirmed by what the parser finds: the element kept its identity and no other
// element changed. An edit whose confirmation fails is undone. A format with no parser that reads it (binary, PDF, a file
// recorded as file-only) is refused: there is no element to edit safely.
//
//   { ok: true, verified: true, element, before, after, changed: [...], added: [...] }
//   { ok: false, code, message, ... }   nothing written

import fs from "node:fs"
import path from "node:path"
import { randomBytes } from "node:crypto"
import * as P from "./pins.mjs"
import { BYTE_ADAPTERS, parseAll } from "./adapters.mjs"
import { continuity, hashes, readNow, syncTree, unpackSketch } from "./elements.mjs"

const fail = (code, message, extra = {}) => ({ ok: false, code, message, ...extra })
const revOf = (b) => `rev:${P.sha(b)}`
const SAFE = new Set(["parsed", "outline"])

/**
 * Replace an element's bytes, or one exact piece of text inside it.
 *   element      el:… (its id; where it is now is looked up, never assumed)
 *   tree         the tree (path) to edit it in, when the artifact is in several
 *   expect       the element hash the caller saw (elementsOf(...).elements[i].hash): refused if the element changed since
 *   old, text    replace `old` (exactly once in the element) with `text`; or
 *   replacement  the element's whole new bytes
 *   actor        who edits (journal)
 *   dryRun       check everything, write nothing
 */
/** For tests only: a step run between the last check and the rename (a concurrent writer). */
export const testHooks = {}

// renameat2(AT_FDCWD, a, AT_FDCWD, b, flags) (Linux >= 3.15): RENAME_EXCHANGE (2) swaps two names in one step; RENAME_NOREPLACE
// (1) renames only if the destination does not exist. Returns 0, or the errno.
const renameat2 = await (async () => {
  if (!globalThis.Bun || process.platform !== "linux") return null
  try {
    const { dlopen, FFIType, read } = await import("bun:ffi")
    const lib = dlopen("libc.so.6", {
      renameat2: { args: [FFIType.i32, FFIType.cstring, FFIType.i32, FFIType.cstring, FFIType.u32], returns: FFIType.i32 },
      __errno_location: { args: [], returns: FFIType.ptr },
    })
    const z = (p) => Buffer.from(`${p}\0`)
    return (a, b, flags) => (lib.symbols.renameat2(-100, z(a), -100, z(b), flags) === 0 ? 0 : read.i32(lib.symbols.__errno_location(), 0) || -1)
  } catch {
    return null
  }
})()
const exchange = renameat2 && ((a, b) => renameat2(a, b, 2))
// the filesystem does not do it (EINVAL, ENOSYS, EOPNOTSUPP)
const UNSUPPORTED = new Set([22, 38, 95])
const { O_WRONLY, O_RDONLY, O_CREAT, O_EXCL, O_NOFOLLOW } = fs.constants

/** All of a file through a descriptor, to its end; null when it changed while being read (size or mtime moved). */
function stableRead(fd) {
  const s1 = fs.fstatSync(fd, { bigint: true })
  const parts = []
  let pos = 0
  for (;;) {
    const b = Buffer.alloc(1 << 16)
    const n = fs.readSync(fd, b, 0, b.length, pos)
    if (!n) break
    parts.push(b.subarray(0, n)), (pos += n)
    testHooks.duringRead?.(fd)
  }
  const s2 = fs.fstatSync(fd, { bigint: true })
  return s1.size === s2.size && s1.mtimeNs === s2.mtimeNs && s1.ctimeNs === s2.ctimeNs && BigInt(pos) === s2.size ? Buffer.concat(parts) : null
}
const settledRead = (fd) => {
  for (let i = 0; i < 5; i++) {
    const b = stableRead(fd)
    if (b) return b
  }
  return null
}

/**
 * Put `bytes` at `file` only if what is there is a regular file holding exactly `expected`; nothing anyone else wrote is ever
 * deleted or overwritten. The new bytes are staged in a file created exclusively (O_EXCL, no symlink followed) beside it, and
 * trade places with the path in one step (RENAME_EXCHANGE). What came out is held open, read whole and stable, its name
 * removed, and read again through the descriptor: a write into it before that is put back as their version. A write through
 * a descriptor still open on the old file after this returns lands in the replaced file, as with any replace-by-rename
 * editor. Without the exchange there is no safe replace: refused (Codex rounds 2-4 on UEG).
 * Returns {ok: true} or {ok: false, code, message, kept?: [paths that exist], applied?: boolean}.
 */
export function replaceIf(file, expected, bytes, mode) {
  const swap = testHooks.noExchange ? null : exchange
  const base = path.basename(file)
  const unsafe = { ok: false, code: "UNSAFE_FS", message: `${base}: this system cannot replace the file in one checked step (no atomic exchange); not changed` }
  if (!swap) return unsafe
  const stage = (data) => {
    for (let i = 0; i < 10; i++) {
      const name = path.join(path.dirname(file), `.${base}.ueg-${randomBytes(8).toString("hex")}`)
      let fd
      try {
        fd = fs.openSync(name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode)
      } catch (e) {
        if (e.code === "EEXIST") continue
        throw e
      }
      try {
        for (let off = 0; off < data.length; ) off += fs.writeSync(fd, data, off, data.length - off, off)
        fs.fsyncSync(fd)
      } catch (e) {
        fs.closeSync(fd), fs.rmSync(name, { force: true })
        throw e
      }
      fs.closeSync(fd)
      return name
    }
    throw Object.assign(new Error("no free name beside the file"), { code: "EEXIST" })
  }
  // an entry that must not be lost: kept under a new name, never over another; returns the name it is under now, if any
  const keep = (name) => {
    for (let i = 0; i < 20; i++) {
      const dest = `${file}.ueg-conflict-${Date.now()}-${randomBytes(4).toString("hex")}`
      const rc = renameat2(name, dest, 1)
      if (rc === 0) return dest
      if (rc !== 17) break
    }
    try {
      fs.lstatSync(name)
      return name
    } catch {
      return null
    }
  }
  const isOurs = (name) => {
    try {
      if (!fs.lstatSync(name).isFile()) return false
      const fd = fs.openSync(name, O_RDONLY | O_NOFOLLOW)
      try {
        return stableRead(fd)?.equals(bytes) ?? false
      } finally {
        fs.closeSync(fd)
      }
    } catch {
      return false
    }
  }
  // `name` holds what came out of the path (theirs): it goes back; what comes out then must be ours, else it is kept too
  const putBack = (name, why) => {
    testHooks.beforeSwapBack?.(file)
    const rc = swap(name, file)
    if (rc === 0) {
      if (isOurs(name)) {
        fs.rmSync(name, { force: true })
        return { ok: false, code: "CONFLICT", message: `${base} ${why}: their version is kept, this change is not applied` }
      }
      const kept = keep(name)
      return { ok: false, code: "CONFLICT", message: `${base} ${why}: their version is back at the path; what came out instead is kept at ${kept ?? "(nowhere: it vanished)"}`, kept: kept ? [kept] : [] }
    }
    const kept = keep(name)
    return { ok: false, code: "CONFLICT", applied: true, message: `${base} ${why}, and it could not be put back (errno ${rc}): this change is at the path; what was there is kept at ${kept ?? "(nowhere: it vanished)"}`, kept: kept ? [kept] : [] }
  }

  let tmp
  try {
    tmp = stage(bytes)
  } catch (e) {
    return { ok: false, code: "UNAVAILABLE", message: `${base}: the new version could not be staged (${e.code ?? e.message}); not changed` }
  }
  testHooks.beforeRename?.(file)
  const rc = swap(tmp, file)
  if (rc !== 0) {
    fs.rmSync(tmp, { force: true }) // still ours: nothing was exchanged
    return UNSUPPORTED.has(rc) ? unsafe : { ok: false, code: "CONFLICT", message: `${base} could not be replaced in one step (errno ${rc}); not changed` }
  }
  // tmp now holds what was at the path. One finally closes its descriptor on every way out (Codex round 5 on UEG).
  let fd = null
  try {
    try {
      if (!fs.lstatSync(tmp).isFile()) return putBack(tmp, "was replaced by something that is not a regular file")
      fd = fs.openSync(tmp, O_RDONLY | O_NOFOLLOW)
      const first = settledRead(fd)
      if (!first || !first.equals(expected)) return putBack(tmp, "changed while the change was written")
      testHooks.afterCheck?.(fd, tmp)
      fs.unlinkSync(tmp)
    } catch (e) {
      return putBack(tmp, `could not be checked after the replace (${e?.code ?? e?.message ?? e})`)
    }
    // its name is gone; the descriptor is the only hold on it until their bytes, if they wrote, are safe under a name
    let last
    try {
      testHooks.lastRead?.(fd)
      last = settledRead(fd)
    } catch (e) {
      return { ok: false, code: "CONFLICT", applied: true, message: `${base}: the old file could not be read again after its name was removed (${e?.code ?? e?.message ?? e}): this change is at the path; whether anyone wrote into the old file in that moment is not known, and nothing of it was saved` }
    }
    if (last && last.equals(expected)) return { ok: true }
    if (!last) return { ok: false, code: "CONFLICT", applied: true, message: `${base} was being written to while the change landed and never read the same twice: this change is at the path; their bytes are not saved` }
    let copy
    try {
      copy = stage(last)
    } catch (e) {
      return { ok: false, code: "CONFLICT", applied: true, message: `${base} changed while the change was written, and their ${last.length} bytes could not be saved (${e.code ?? e.message}): this change is at the path` }
    }
    return putBack(copy, "changed while the change was written")
  } finally {
    if (fd !== null) fs.closeSync(fd)
  }
}

export const atomicExchange = !!exchange

export async function editElement(store, { element, tree = null, expect = null, old = null, text = null, replacement = null, actor, dryRun = false, allowPartial = false }) {
  const db = store.db ?? store
  if (!actor) return fail("NO_ACTOR", "an edit names who makes it")
  if (replacement == null && (old == null || text == null)) return fail("BAD_REQUEST", "give replacement, or old and text")
  const treeId = tree ? db.query("SELECT id FROM ueg_trees WHERE path = ?").get(fs.realpathSync(tree))?.id : null
  if (tree && !treeId) return fail("NO_TREE", `not a recorded tree: ${tree}`)
  // the file as it is on disk now, not as last synced
  const where = readNow(store, element, { tree: treeId })
  if (where.at) await syncTree(store, where.at.tree_path, { files: [where.at.rel], actor })
  const r = readNow(store, element, { tree: treeId })
  if (!r.bytes) return fail(r.why.toUpperCase(), `element ${element} cannot be read now: ${r.why}`)
  const at = r.at
  const file = path.join(at.tree_path, at.rel)
  const rev = db.query("SELECT adapter, coverage FROM ueg_revisions WHERE id = ? AND adapter = ?").get(at.revision_id, at.adapter)
  if (!rev || !BYTE_ADAPTERS(rev.adapter) || r.located || !(SAFE.has(rev.coverage) || (allowPartial && rev.coverage === "partial")))
    return fail("UNSAFE_FORMAT", `${at.rel} is ${rev?.adapter ?? "unknown"} (${rev?.coverage ?? "unread"}): no parser reads it, so no edit of an element of it is safe`)
  const current = hashes(r.file, { start: at.start_byte, end: at.end_byte, name: at.name, kind: at.kind, sig: at.sig }).raw
  if (expect && expect !== current) return fail("CONFLICT", `element ${element} changed since it was read`, { expected: expect, current })
  // the element's new bytes
  let next
  if (replacement != null) next = Buffer.from(replacement)
  else {
    const o = Buffer.from(old)
    const hits = []
    for (let i = r.bytes.indexOf(o); i >= 0 && hits.length < 2; i = r.bytes.indexOf(o, i + 1)) hits.push(i)
    if (!hits.length) return fail("NOT_FOUND", "the text to replace is not in the element as it is now")
    if (hits.length > 1) return fail("AMBIGUOUS", "the text to replace occurs more than once in the element")
    next = Buffer.concat([r.bytes.subarray(0, hits[0]), Buffer.from(text), r.bytes.subarray(hits[0] + o.length)])
  }
  const after = Buffer.concat([r.file.subarray(0, at.start_byte), next, r.file.subarray(at.end_byte)])
  if (after.equals(r.file)) return fail("NO_CHANGE", "the edit changes nothing")
  // parse the result before writing it
  const parsed = (await parseAll([{ id: 1, file: at.rel, bytes: after }])).get(1)
  if (!SAFE.has(parsed.coverage) && !(allowPartial && parsed.coverage === "partial"))
    return fail("BREAKS_PARSE", `after the edit ${at.rel} does not parse (${parsed.coverage}, ${parsed.errors} errors)`, { coverage: parsed.coverage })
  const check = expected(db, at, after, parsed.items, next.length)
  if (!check.ok) return { ...check, ok: false }
  const plan = { element: at.element_id, file, before: at.revision_id, after: revOf(after), changed: check.changed, added: check.added }
  const hints = new Map([[at.artifact_id, { revision: plan.after, element_id: at.element_id, start: at.start_byte, end: at.start_byte + next.length, kind: at.kind }]])
  if (dryRun) return { ok: true, dryRun: true, ...plan }
  // write only if nobody changed it since it was read; atomically; then read back
  let now
  try {
    now = fs.readFileSync(file)
  } catch (e) {
    return fail("UNAVAILABLE", `${file}: ${e.code ?? e.message}`)
  }
  if (!now.equals(r.file)) return fail("CONFLICT", `${at.rel} changed while the edit was prepared`)
  const mode = fs.statSync(file).mode & 0o7777
  const wrote = replaceIf(file, r.file, after, mode)
  if (!wrote.ok) return fail(wrote.code, wrote.message.replace(path.basename(file), at.rel), { ...(wrote.kept?.length ? { kept: wrote.kept } : {}), ...(wrote.applied ? { applied: true } : {}) })
  // the undo, when the sync does not confirm the edit: by the same checked replace, so a later writer's bytes are kept
  const undo = () => (testHooks.beforeUndo?.(file), replaceIf(file, after, r.file, mode))
  // confirm by what the sync finds. A sync that fails (a database error) leaves the edit unconfirmed: undone like any other
  // unconfirmed edit, and the result says what happened (Codex round 10 on UEG)
  let s = null
  let confirm
  try {
    testHooks.beforeReadBack?.(file)
    // someone wrote right after the write: unconfirmed, and the checked undo keeps their bytes (Codex round 11 on UEG)
    if (!fs.readFileSync(file).equals(after)) confirm = { ok: false, problem: `${at.rel} changed right after the write` }
    else {
      s = await syncTree(store, at.tree_path, { files: [at.rel], actor, hints })
      confirm = testHooks.unconfirmed ? { ok: false, problem: "not confirmed (test)" } : confirmEdit(db, at, plan)
    }
  } catch (e) {
    confirm = { ok: false, problem: `the sync after the write failed (${e?.code ?? e?.message ?? e})` }
  }
  // journaled after the fact: an undo is written down as what happened, done or not (Codex round 5 on UEG)
  const journal = (kind, extra = {}) => db.query("INSERT INTO ueg_events(at, kind, subject, data, actor) VALUES (?, ?, ?, ?, ?)").run(Date.now(), kind, at.element_id,
    JSON.stringify({ artifact: at.artifact_id, tree: at.tree_path, rel: at.rel, before: plan.before, after: plan.after, changed: plan.changed, added: plan.added, problem: confirm.problem ?? null, ...extra }), actor)
  // the edit is in place and confirmed: a journal that cannot be written is said, not thrown (Codex round 11 on UEG)
  let journalError = null
  if (confirm.ok)
    try {
      testHooks.beforeJournal?.()
      journal("element_edited")
    } catch (e) {
      journalError = String(e?.code ?? e?.message ?? e)
    }
  if (!confirm.ok) {
    const u = undo()
    try {
      journal(u.ok ? "element_edit_undone" : "element_edit_not_undone", u.ok ? {} : { why: u.code, kept: u.kept ?? [] })
    } catch {}
    await syncTree(store, at.tree_path, { files: [at.rel], actor }).catch(() => {})
    if (u.ok) return fail("NOT_CONFIRMED", `the edit was undone: ${confirm.problem}`, plan)
    return fail("NOT_CONFIRMED", `${confirm.problem}; the edit could not be undone as asked: ${u.message}`, { ...plan, undone: false, ...(u.kept?.length ? { kept: u.kept } : {}) })
  }
  return { ok: true, verified: true, ...plan, sync: { pending: s.pending, invalidated: s.invalidated ?? null },
    ...(journalError ? { journaled: false, warning: `the edit is applied and confirmed, but its journal entry could not be written (${journalError})` } : {}) }
}

/**
 * What the edit is allowed to change: the element itself, the elements around it (their bytes contain it) and inside it; new
 * elements only inside the replaced range. Everything else must continue with the same bytes.
 */
function expected(db, at, after, items, newLen) {
  const prev = db.query("SELECT element_id, path, kind, raw_hash, norm_hash, shape_hash, sketch, start_byte, end_byte FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ?")
    .all(at.artifact_id, at.revision_id).map((o) => ({ ...o, sketch: unpackSketch(o.sketch) }))
  const withH = items.map((it) => ({ ...it, h: hashes(after, it) }))
  const start = at.start_byte
  const end = at.start_byte + newLen
  // the element written is the item at exactly the range written, of its kind
  const fixed = new Map()
  withH.forEach((it, i) => it.start === start && it.end === end && it.kind === at.kind && fixed.set(i, at.element_id))
  const d = continuity(prev, withH, fixed)
  const around = (o) => o.start_byte <= at.start_byte && o.end_byte >= at.end_byte // the element and those containing it
  const inside = (o) => o.start_byte >= at.start_byte && o.end_byte <= at.end_byte && o.element_id !== at.element_id
  const byEl = new Map(d.map((x, i) => [x.element_id, withH[i]]).filter(([e]) => e))
  if (!byEl.has(at.element_id)) return { ok: false, code: "IDENTITY_LOST", message: `after the edit the parser no longer finds ${at.path} as the same element (a rename or a change of kind: edit it as a new element)` }
  // the element must hold all the bytes written (trailing whitespace aside): text that ends it early and goes on at the
  // level around it (a new top-level function, a module-level assignment) is a change outside the element
  const mine = byEl.get(at.element_id)
  const tail = after.subarray(Math.min(mine.end, end), end)
  if (mine.start !== start || mine.end > end || !/^\s*$/.test(tail.toString("utf8")))
    return { ok: false, code: "OUTSIDE_ELEMENT", message: `the new text does not stay inside ${at.path}: the parser ends it at byte ${mine.end - start} of the ${newLen} written, and what follows (${JSON.stringify(tail.toString("utf8").trim().slice(0, 80))}) would be outside it` }
  const changed = []
  for (const o of prev) {
    const n = byEl.get(o.element_id)
    if (around(o)) {
      if (!n) return { ok: false, code: "COLLATERAL", message: `the edit removes ${o.path}, which contains the element` }
      if (n.h.raw !== o.raw_hash && o.element_id !== at.element_id) changed.push(o.path) // the elements containing it
      continue
    }
    if (inside(o)) continue // inside the replaced element: may change or go
    if (!n) return { ok: false, code: "COLLATERAL", message: `the edit removes ${o.path}, outside the element` }
    if (n.h.raw !== o.raw_hash) return { ok: false, code: "COLLATERAL", message: `the edit changes ${o.path}, outside the element` }
  }
  const added = []
  withH.forEach((it, i) => {
    if (d[i].element_id) return
    if (it.start < start || it.end > end) return void added.push({ path: it.path, outside: true })
    added.push({ path: it.path })
  })
  const outside = added.filter((a) => a.outside)
  if (outside.length) return { ok: false, code: "COLLATERAL", message: `the edit makes new elements outside the element: ${outside.map((a) => a.path).join(", ")}` }
  // what changed: the element itself first, then the elements containing it
  return { ok: true, changed: mine.h.raw !== (prev.find((o) => o.element_id === at.element_id)?.raw_hash) ? [at.path, ...changed] : changed, added: added.map((a) => a.path) }
}

/** After the sync: the element is in the new revision under its id, and the file holds the revision written. */
function confirmEdit(db, at, plan) {
  const loc = db.query("SELECT revision_id FROM ueg_locations l JOIN ueg_trees t ON t.id = l.tree_id WHERE t.path = ? AND l.rel = ?").get(at.tree_path, at.rel)
  if (loc?.revision_id !== plan.after) return { ok: false, problem: "the file does not hold the revision written" }
  if (!db.query("SELECT 1 FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? AND element_id = ?").get(at.artifact_id, plan.after, at.element_id))
    return { ok: false, problem: `the parser does not find ${at.path} as the same element after the edit` }
  return { ok: true }
}
