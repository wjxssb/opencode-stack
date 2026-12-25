// UEG L4: links between elements across files and kinds of file, and context gathered by following them.
//
// Mentions: an element's text that names a defined element (a function, a class, a type) as code: in backticks, called with
// "(", or shaped like an identifier (snake_case, camelCase, a dotted path), is linked to the one element of that name in its
// repository: REFERENCES, pinned at the mention and on the target, verified by the bytes themselves (relations.mjs: source
// pins verify relations between elements), active. A name with several definitions is reported, not linked to a guess. A
// plain word in prose ("load the file") is not a mention of `load`. When either end changes, the pins go stale and the
// relation leaves the network (elements.mjs invalidation).
//
// Context: from a query or seed elements, the elements around them are gathered by following what holds between them:
// containment, static calls (both ways), imports, active relations; each step must stay relevant to the query, and the
// whole stays within a byte budget. An element too large for its share is given as its outline and its parts are considered
// instead (the boundary adapts to the size of what is found). Every element given says why it is there and carries its hash
// (an edit can check it), and its text is read from the file now.

import path from "node:path"
import * as P from "./pins.mjs"
import * as R from "./relations.mjs"
import { ensureSchema, pinElement, reaffirm, readNow, syncTree } from "./elements.mjs"
import { callersOf, resolveCall } from "./calls.mjs"

const DEFS = ["class", "function", "method", "interface", "type", "enum", "struct", "trait", "module"]
const IDENT = /[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*/g
const identShaped = (s) => /_|\d|[a-z][A-Z]|\./.test(s)

/** Names an element's text writes as code, with their byte offsets in the text's bytes. */
export function codeMentions(text) {
  const out = []
  const enc = new TextEncoder()
  const byteAt = (i) => enc.encode(text.slice(0, i)).length
  for (const m of text.matchAll(IDENT)) {
    const name = m[0]
    if (name.length < 4) continue
    const before = text[m.index - 1]
    const after = text[m.index + name.length]
    const quoted = before === "`" && after === "`"
    const called = after === "("
    if (!quoted && !called && !identShaped(name)) continue
    const start = byteAt(m.index)
    out.push({ name, start, end: start + enc.encode(name).length, how: quoted ? "quoted" : called ? "called" : "identifier" })
  }
  return out
}

/** Defined elements of this name (or Class.member path) in the current files of the element's worktree (never another's). */
function definitions(db, scope, name) {
  const last = name.split(".").at(-1)
  const rows = db.query(`SELECT DISTINCT o.element_id, o.path, o.kind, l.rel, t.path AS tree_path FROM ueg_occurrences o
      JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      JOIN ueg_trees t ON t.id = l.tree_id AND t.gone_at IS NULL
      WHERE o.name = ? AND o.kind IN (${DEFS.map(() => "?").join(",")}) AND t.id = ?`).all(last, ...DEFS, scope.tree)
  const byEl = new Map()
  for (const r of rows) if (!name.includes(".") || r.path === name || r.path.endsWith("." + name)) byEl.set(r.element_id, r)
  return [...byEl.values()]
}

const scopeOf = (db, at) => {
  const t = db.query("SELECT id, repo_id FROM ueg_trees WHERE path = ?").get(at.tree_path)
  return { tree: t?.id ?? "", repo: t?.repo_id ?? null }
}

// a file named in prose: a path with an extension (pricing/tariff.py, web/src/export.ts, report.pdf)
const FILE = /(?<![\w/.-])((?:[\w.-]+\/)*[\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{0,5})(?![\w/])/g
/** Files an element's text names, with their character offsets. */
export function fileMentions(text) {
  return [...String(text).matchAll(FILE)].filter((m) => !/^\d+(\.\d+)+$/.test(m[1]) && /[A-Za-z]/.test(m[1].split(".").at(-1))).map((m) => ({ path: m[1], at: m.index }))
}
const fileMatches = (rel, said) => rel === said || rel.endsWith("/" + said)

/**
 * Link what an element names as code to the element it names, in the element's worktree, after the whole worktree is read
 * (a name is resolved against every definition there is, never the few indexed so far).
 *   - a file named next to the name (the same line: "`exportCsv()` in web/src/export.ts") chooses among definitions;
 *     a single definition in another file than the one named is linked and reported as a contradiction;
 *   - a name defined more than once and not chosen is reported, and a link this element had for it is withdrawn (DISPUTED);
 *   - a name now resolving elsewhere replaces the link it had (SUPERSEDED);
 *   - a link already held is reported (`already`); one gone STALE whose words still hold is re-affirmed.
 * Files it names are reported with the files they are (`files`), not as unknown names.
 */
export async function linkMentions(store, { element, tree = null, actor = "ueg-associate", readAll = true }) {
  const db = store.db
  ensureSchema(db)
  let r = readNow(store, element, { tree })
  if (!r.bytes) return { error: r.why, linked: [], ambiguous: [], unknown: [] }
  if (readAll) {
    await syncTree(store, r.at.tree_path, { actor })
    r = readNow(store, element, { tree: r.at.tree_id })
    if (!r.bytes) return { error: r.why, linked: [], ambiguous: [], unknown: [] }
  }
  const text = P.spanText({ start: 0, end: r.bytes.length }, r.bytes)
  const scope = scopeOf(db, r.at)
  const out = { linked: [], already: [], ambiguous: [], unknown: [], files: [], contradictions: [], withdrawn: [] }
  // the files it names, as the tree has them
  const rels = db.query("SELECT rel FROM ueg_locations WHERE tree_id = ?").all(r.at.tree_id).map((x) => x.rel)
  const named = fileMentions(text)
  for (const f of named) {
    if (out.files.some((x) => x.mention === f.path)) continue
    const found = rels.filter((rel) => fileMatches(rel, f.path))
    out.files.push({ mention: f.path, files: found.slice(0, 10) })
  }
  const lineOf = (i) => [text.lastIndexOf("\n", i - 1) + 1, (text.indexOf("\n", i) + 1 || text.length + 1) - 1]
  // what this element already links by name
  const had = db.query(`SELECT k.n, k.dst, k.state, e.name FROM links k JOIN ueg_elements e ON e.id = k.dst
      WHERE k.src = ? AND k.rel = 'REFERENCES' AND k.state IN ('ACTIVE', 'VERIFIED', 'SUPPORTED', 'STALE')`).all(r.at.element_id)
  const seen = new Set()
  for (const m of codeMentions(text)) {
    if (seen.has(m.name)) continue
    // a name inside a file name is the file (tariff.py, web/src/export.ts), not code
    const charAt = new TextDecoder().decode(r.bytes.subarray(0, m.start)).length
    if (named.some((f) => charAt >= f.at && charAt < f.at + f.path.length)) continue
    seen.add(m.name)
    const last = m.name.split(".").at(-1)
    const mine = had.filter((h) => h.name === last)
    const targets = definitions(db, scope, m.name).filter((t) => t.element_id !== r.at.element_id)
    // the file said next to it: on its line, the nearest
    const [a, b] = lineOf(charAt)
    const near = named.filter((f) => f.at >= a && f.at <= b).sort((x, y) => Math.abs(x.at - charAt) - Math.abs(y.at - charAt))
    const says = near.find((f) => targets.some((t) => fileMatches(t.rel, f.path)))?.path ?? near.find((f) => /\.(py|m?[jt]sx?|cjs|go|rs|java|rb|c|h|cpp|hpp|cs|kt|swift|php|scala|sh)$/.test(f.path))?.path ?? null
    let target = null
    let how = m.how
    if (says) {
      const chosen = targets.filter((t) => fileMatches(t.rel, says))
      if (chosen.length === 1) (target = chosen[0]), (how = `${m.how}, in ${says}`)
      else if (!chosen.length && targets.length === 1) {
        target = targets[0]
        out.contradictions.push({ name: m.name, says, is: target.rel, element: target.element_id })
      }
    } else if (targets.length === 1) target = targets[0]
    if (!target) {
      if (!targets.length) out.unknown.push(m.name)
      else out.ambiguous.push({ name: m.name, ...(says ? { says } : {}), targets: targets.map((t) => ({ element: t.element_id, path: t.path, file: t.rel })) })
      // what it linked before for this name is in doubt now: out of the network until it is decided
      for (const h of mine)
        if (["ACTIVE", "VERIFIED", "SUPPORTED"].includes(h.state)) R.dispute(store, h.n), out.withdrawn.push({ n: h.n, name: m.name, was: h.dst, why: targets.length ? "ambiguous" : "no definition" })
      continue
    }
    // a link it had for this name to another element: replaced
    for (const h of mine)
      if (h.dst !== target.element_id && ["ACTIVE", "VERIFIED", "SUPPORTED", "STALE"].includes(h.state)) {
        h.state === "ACTIVE" ? R.supersede(store, h.n) : R.revoke(store, h.n, actor)
        out.withdrawn.push({ n: h.n, name: m.name, was: h.dst, why: "names another element" })
      }
    const held = mine.find((h) => h.dst === target.element_id)
    if (held?.state === "STALE" && (await reaffirm(store, held.n, { tree: r.at.tree_path, actor }))) {
      out.already.push({ n: held.n, name: m.name, target: target.element_id, state: "ACTIVE", reaffirmed: true })
      continue
    }
    const contra = out.contradictions.find((c) => c.name === m.name)
    const claim = `${r.at.path} (${r.at.rel}) names ${target.path} (${target.rel})${contra ? `; it says ${contra.says}` : ""}`
    const l = R.propose(store, { src: r.at.element_id, rel: "REFERENCES", dst: target.element_id, claim, origin: actor, actor })
    if (l.duplicate) {
      out.already.push({ n: l.n, name: m.name, target: target.element_id, state: l.state })
      continue
    }
    // the mention's own bytes when the element is a byte range of its file; the whole element when it is located (a block of
    // a PDF holds its text, not a range of the file)
    const at = r.located ? {} : { start: m.start, end: m.end }
    const mention = pinElement(store, { element: r.at.element_id, tree: r.at.tree_id, ...at, origin: actor })
    const onTarget = pinElement(store, { element: target.element_id, tree: r.at.tree_id, origin: actor })
    R.support(store, null, l.n, [{ pin: mention }, { pin: onTarget }])
    const v = await R.verify(store, null, l.n, { terms: [last] })
    if (v.state === "VERIFIED") R.activate(store, l.n)
    out.linked.push({ n: l.n, name: m.name, how, target: target.element_id, file: target.rel, state: R.get(store, l.n).state, ...(v.reason ? { reason: v.reason } : {}) })
  }
  for (const k of Object.keys(out)) if (Array.isArray(out[k]) && !out[k].length && !["linked", "ambiguous", "unknown"].includes(k)) delete out[k]
  return out
}

// ---------------------------------------------------------------- context
const WORD = /[\p{L}\p{N}_]{3,}/gu
// words that say nothing about what is wanted: never a reason for an element to be in context
const STOP = new Set("the and for with that this from into what which where when how why who are was were has have had not but all any can does did its it's our your their them they then than there here about over under also only just more most some such very will would should could may might must use used using get set make made file files code show find tell give need want like let lets one two new old please".split(" "))
const termsOf = (q) => [...new Set((String(q).toLowerCase().match(WORD) ?? []).flatMap((w) => [w, ...w.split("_").filter((p) => p.length >= 3)]))].filter((w) => !STOP.has(w))
const splitIdent = (s) => String(s).replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase()
function relevance(terms, ...texts) {
  if (!terms.length) return 0
  // both as written (editElement → editelement) and split (edit element): a query may name it either way
  const hay = texts.map((t) => `${String(t).toLowerCase()} ${splitIdent(t)}`).join(" ")
  return terms.filter((t) => hay.includes(t)).length / terms.length
}

function occurrenceNow(db, element, tree = null) {
  return db.query(`SELECT o.*, l.rel, l.adapter, t.path AS tree_path, t.id AS tree_id, t.repo_id FROM ueg_occurrences o
      JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
      JOIN ueg_trees t ON t.id = l.tree_id AND t.gone_at IS NULL WHERE o.element_id = ? AND (? = '' OR t.id = ?) LIMIT 1`).get(element, tree ?? "", tree ?? "")
}

/** The elements next to one, with how they are next to it. */
function neighbours(store, o) {
  const db = store.db
  const out = []
  const inFile = (where, ...args) =>
    db.query(`SELECT element_id, path, kind FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? AND ${where}`).all(o.artifact_id, o.revision_id, ...args)
  if (o.parent_path) for (const p of inFile("path = ?", o.parent_path)) out.push({ element: p.element_id, via: "contained in" })
  for (const c of inFile("parent_path = ?", o.path)) out.push({ element: c.element_id, via: "contains" })
  // static calls both ways, each resolved from the calling file (calls.mjs): never another worktree's or language's namesake
  const detail = o.detail ? JSON.parse(o.detail) : {}
  for (const call of detail.calls ?? []) {
    const to = resolveCall(db, o, call)
    if (to?.element_id) out.push({ element: to.element_id, via: `calls ${call}` })
  }
  if (o.name && DEFS.includes(o.kind)) for (const c of callersOf(db, o, { limit: 50 }).elements) out.push({ element: c.element, via: "called by" })
  for (const l of R.active(store, o.element_id)) out.push({ element: l.src === o.element_id ? l.dst : l.src, via: `${l.rel} (${l.src === o.element_id ? "to" : "from"}, relation ${l.n})` })
  return out.filter((x) => x.element.startsWith("el:"))
}

/**
 * Context for a task: elements relevant to `query`, starting at `seeds` (element ids) or at the elements whose names and
 * paths best match the query in `tree` (path). `budget`: bytes of element text to give at most.
 */
export function context(store, { tree = null, query = "", seeds = [], budget = 24000, maxHops = 3, boundary = 0.34, may = null, found = [] }) {
  const db = store.db
  ensureSchema(db)
  const terms = termsOf(query)
  const start = [...seeds]
  const treeId = tree ? (db.query("SELECT id FROM ueg_trees WHERE path = ?").get(tree)?.id ?? null) : null
  // where to start: the elements asked for; else what the finder (find.mjs) found by name, by what was learned or by meaning,
  // with the best of what is not code by its words
  const why = new Map(found.map((f, i) => [f.id, { via: f.why, score: 1 - i * 0.02 }]))
  if (!start.length && treeId && terms.length) {
    // every kind of element is a candidate (code, sections, paragraphs, PDF blocks, slide shapes, sheets, images by name), by
    // its name, its first line and its file's name; the best code and the best of the rest both start the walk
    const rows = db.query(`SELECT o.element_id, o.path, o.sig, o.kind, l.rel FROM ueg_occurrences o
        JOIN ueg_locations l ON l.artifact_id = o.artifact_id AND l.revision_id = o.revision_id
        WHERE l.tree_id = ? AND o.kind != 'import' AND (${terms.map(() => "lower(o.path) LIKE ? OR lower(o.sig) LIKE ? OR lower(l.rel) LIKE ?").join(" OR ")}) LIMIT 5000`)
      .all(treeId, ...terms.flatMap((w) => [`%${w}%`, `%${w}%`, `%${w}%`]))
      .map((r) => ({ ...r, score: relevance(terms, r.path, r.sig ?? "", r.rel) }))
      .filter((r) => r.score > 0)
    const best = (rs, n) => rs.sort((a, b) => b.score - a.score || a.path.length - b.path.length).slice(0, n).map((r) => r.element_id)
    start.push(...(found.length ? found.map((f) => f.id) : best(rows.filter((r) => DEFS.includes(r.kind)), 5)), ...best(rows.filter((r) => !DEFS.includes(r.kind)), 4))
  }
  const given = []
  const omitted = []
  const seen = new Set()
  let used = 0
  let withheld = 0
  const queue = start.map((e) => ({ element: e, hop: 0, why: [{ via: seeds.includes(e) ? "seed" : why.get(e)?.via ?? "matches the query" }], score: why.get(e)?.score ?? (found.length ? 0.85 : 1) }))
  while (queue.length) {
    queue.sort((a, b) => b.score - a.score || a.hop - b.hop)
    const q = queue.shift()
    if (seen.has(q.element)) continue
    seen.add(q.element)
    const o = occurrenceNow(db, q.element, treeId)
    if (!o) continue
    // `may(file)`: whether the one who asks may read it. One that may not is neither given, named, nor walked through.
    if (may && !may(path.join(o.tree_path, o.rel))) {
      withheld++
      continue
    }
    const r = readNow(store, q.element, { tree: treeId ?? o.tree_id })
    if (!r.bytes) {
      omitted.push({ element: q.element, path: o.path, reason: r.why })
      continue
    }
    const text = P.spanText({ start: 0, end: r.bytes.length }, r.bytes)
    const rel = relevance(terms, o.path, o.sig ?? "", text.slice(0, 4000))
    // the boundary: past the seeds, an element holding none of the query is given only when the one it was reached from holds
    // some (it sits right next to what matches: the function a matching paragraph names, the caller of a matching function);
    // its own neighbours go no further unless they match. A strong step (a call, a verified link) also carries it.
    if (q.hop > 0 && terms.length && rel === 0 && !(q.fromRel > 0) && q.score < boundary) {
      omitted.push({ element: q.element, path: o.path, reason: "outside the boundary" })
      continue
    }
    const share = Math.max(2000, (budget - used) / 2)
    const item = { element: q.element, path: o.path, kind: o.kind, file: o.rel, tree: o.tree_path, lines: [o.line_from, o.line_to], hash: o.raw_hash, why: q.why, relevance: Math.round(rel * 100) / 100 }
    const children = db.query("SELECT element_id FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? AND parent_path = ?").all(o.artifact_id, o.revision_id, o.path)
    if (r.bytes.length > share && children.length) {
      // too large for its share: its outline, and its parts as candidates
      const outline = db.query("SELECT sig, line_from FROM ueg_occurrences WHERE artifact_id = ? AND revision_id = ? AND parent_path = ? ORDER BY ord").all(o.artifact_id, o.revision_id, o.path)
      const t = outline.map((c) => `${c.line_from}: ${c.sig}`).join("\n")
      if (used + t.length <= budget) given.push({ ...item, outline: t }), (used += t.length)
      for (const c of children) queue.push({ element: c.element_id, hop: q.hop, why: [...q.why, { via: "part of", from: o.path }], score: q.score, fromRel: q.fromRel })
      continue
    }
    if (used + r.bytes.length > budget) {
      omitted.push({ element: q.element, path: o.path, reason: "budget" })
      continue
    }
    given.push({ ...item, text })
    used += r.bytes.length
    if (q.hop >= maxHops) continue
    // a container holds the query by holding the part that matched: its other parts do not get in on that
    const carried = (n) => (n.via === "contains" ? 0 : rel)
    for (const n of neighbours(store, o)) {
      if (seen.has(n.element)) continue
      // a step keeps most of the score when the step is a strong one (a call, a relation), less for mere containment
      const keep = /^calls|called by|REFERENCES|TESTS|DOCUMENTS|EXPLAINS|IMPLEMENTS/.test(n.via) ? 0.8 : 0.6
      queue.push({ element: n.element, hop: q.hop + 1, why: [...q.why, { via: n.via, from: o.path }], score: Math.max(carried(n), q.score) * keep * (carried(n) > 0 || keep >= 0.8 ? 1 : 0.5), fromRel: carried(n) })
    }
  }
  return { terms, used, budget, given, omitted, ...(withheld ? { withheld } : {}) }
}
