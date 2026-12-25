// UEG: which definition a call by name means, from where the call is. One resolver for callers (headers), context and links.
//
// The parser records calls by name only. A name is resolved from the calling file, in its worktree, never across worktrees or
// languages: the definition in the same file; else the only one of that name in the same tree and language family; else, among
// several, the one in a file the caller imports; else none (ambiguous: reported, not guessed). The acceptance probe P18 found
// callers of orbit's normalize_zone that called legacy's, a TypeScript namesake and another worktree's copy.

import path from "node:path"

const DEFS = ["class", "function", "method", "interface", "type", "enum", "struct", "trait", "module"]
const FAMILY = { typescript: "js", tsx: "js", javascript: "js", jsx: "js", python: "py", c: "c", cpp: "c" }
const familyOf = (adapter) => {
  const lang = String(adapter ?? "").replace(/^tree-sitter:/, "")
  return FAMILY[lang] ?? lang
}

/** Definitions of `name` in a tree: [{element_id, artifact_id, revision_id, rel, adapter, path}]. */
function definitionsIn(db, treeId, name) {
  return db.query(`SELECT DISTINCT o.element_id, o.artifact_id, o.revision_id, o.path, l.rel, l.adapter FROM ueg_occurrences o
      JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      WHERE l.tree_id = ? AND o.name = ? AND o.kind IN (${DEFS.map(() => "?").join(",")})`).all(treeId, name, ...DEFS)
}

/** The files a file's imports name, as path stems relative to the tree ("pricing/tariff", "web/src/export"). */
function importedStems(db, caller) {
  const mods = db.query("SELECT name FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? AND kind = 'import'").all(caller.artifact_id, caller.revision_id).map((r) => r.name ?? "")
  const dir = path.posix.dirname(caller.rel)
  const out = new Set()
  for (const m of mods) {
    const raw = m.replace(/^['"]|['"]$/g, "")
    if (raw.startsWith("./") || raw.startsWith("../")) out.add(path.posix.normalize(path.posix.join(dir, raw))) // JS relative
    else if (raw.startsWith(".")) {
      // Python relative: one dot is this package, each more goes up one
      const dots = raw.match(/^\.+/)[0].length
      const base = path.posix.join(dir, ...Array(dots - 1).fill(".."))
      out.add(path.posix.normalize(path.posix.join(base, raw.slice(dots).replace(/\./g, "/"))))
    } else out.add(raw.includes("/") ? raw : raw.replace(/\./g, "/")) // python a.b.c → a/b/c; JS bare paths as they are
  }
  out.delete("."), out.delete("")
  return out
}
const stem = (rel) => rel.replace(/\.[^./]+$/, "").replace(/\/(index|__init__)$/, "")

/**
 * The definition a call of `name` from `caller` means. caller: {tree_id, artifact_id, revision_id, rel, adapter}. Returns
 * {element_id, rel, path, basis} or {ambiguous: [...]} or null.
 */
export function resolveCall(db, caller, name) {
  const short = String(name).split(".").at(-1)
  if (!short) return null
  const defs = definitionsIn(db, caller.tree_id, short)
  if (!defs.length) return null
  const local = defs.filter((d) => d.artifact_id === caller.artifact_id && d.revision_id === caller.revision_id)
  if (local.length === 1) return { ...local[0], basis: "same-file" }
  const fam = familyOf(caller.adapter)
  const same = defs.filter((d) => familyOf(d.adapter) === fam)
  if (same.length === 1) return { ...same[0], basis: "only-one" }
  if (!same.length) return null
  const stems = importedStems(db, caller)
  const imported = same.filter((d) => [...stems].some((s) => s && (stem(d.rel) === s || stem(d.rel).endsWith("/" + s))))
  if (imported.length === 1) return { ...imported[0], basis: "imported" }
  return { ambiguous: same.map((d) => ({ element: d.element_id, file: d.rel, path: d.path })) }
}

/** The elements whose calls resolve to `element` (in the tree of `at`, the element's occurrence there). */
export function callersOf(db, at, { limit = 200 } = {}) {
  if (!at?.name) return { elements: [], unresolved: 0 }
  const rows = db.query(`SELECT DISTINCT o.element_id, o.path, o.artifact_id, o.revision_id, o.detail, l.rel, l.adapter, l.tree_id FROM ueg_occurrences o
      JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      WHERE l.tree_id = ? AND o.detail LIKE ? LIMIT 5000`).all(at.tree_id, `%${at.name}%`)
  const out = []
  let unresolved = 0
  const seen = new Set()
  for (const r of rows) {
    if (r.element_id === at.element_id || seen.has(r.element_id)) continue
    const calls = (JSON.parse(r.detail).calls ?? []).filter((c) => c === at.name || c.endsWith("." + at.name))
    if (!calls.length) continue
    const to = resolveCall(db, r, at.name)
    if (to?.element_id === at.element_id) seen.add(r.element_id), out.push({ element: r.element_id, path: r.path, file: r.rel })
    else if (to?.ambiguous) unresolved++
  }
  return { elements: out.slice(0, limit), ...(out.length > limit ? { more: out.length - limit } : {}), ...(unresolved ? { unresolved } : {}) }
}
