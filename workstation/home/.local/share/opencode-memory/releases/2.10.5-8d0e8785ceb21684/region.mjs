// Re-parse only what a change touched (spec stage 4: only affected elements are processed again; acceptance P16).
//
// A changed code file is compared with the bytes it had at its previous revision (kept in this process for files read
// recently: the database keeps no file bytes). The bytes before the first difference and after the last one are the same;
// the change is widened to whole top-level elements of the previous parse, and only that region is parsed, on its own. Its
// items replace the old ones there; the elements before it keep theirs, those after keep theirs shifted by the change in
// length. Used only when it is the same answer a whole parse gives: the previous revision parsed without errors, the region
// parses without errors, and it starts and ends between top-level elements. Anything else parses the whole file.

// ---------------------------------------------------------------- the bytes of recent revisions (process memory only)
const CAP = 64 << 20
const ENTRY_MAX = 4 << 20
const kept = new Map() // revision id → Buffer, least recently used first
let total = 0

/** Keep a revision's bytes for the next change of its file. */
export function remember(rev, bytes) {
  if (!rev || !bytes || bytes.length > ENTRY_MAX) return
  if (kept.has(rev)) return void recall(rev) // refreshed: last again
  kept.set(rev, bytes) // the sync's own read of the file, which nobody writes to
  total += bytes.length
  while (total > CAP && kept.size) {
    const [k, b] = kept.entries().next().value
    kept.delete(k), (total -= b.length)
  }
}

/** The bytes of a revision, if still kept. */
export function recall(rev) {
  const b = kept.get(rev)
  if (b) kept.delete(rev), kept.set(rev, b)
  return b ?? null
}

/** Drop revisions' bytes (a file forgotten: nothing of it stays, here either). */
export function dropBytes(revs) {
  for (const r of revs) {
    const b = kept.get(r)
    if (b) kept.delete(r), (total -= b.length)
  }
}

// ---------------------------------------------------------------- the region
const newlines = (b, from, to) => {
  let n = 0
  for (let i = b.indexOf(10, from); i !== -1 && i < to; i = b.indexOf(10, i + 1)) n++
  return n
}

/**
 * The region of `now` to parse again, from the previous revision's bytes and items (in document order, parent indexes, as
 * the parser gives them); null when the whole file must be parsed.
 */
export function planRegion(before, items, now) {
  if (!before || !items?.length || items.some((it) => typeof it.text === "string")) return null
  const min = Math.min(before.length, now.length)
  let p = 0
  while (p < min && before[p] === now[p]) p++
  let s = 0
  while (s < min - p && before[before.length - 1 - s] === now[now.length - 1 - s]) s++
  const oldEnd = before.length - s // the old bytes [p, oldEnd) became now's [p, now.length - s)
  const top = items.filter((it) => it.parent === -1)
  // top-level elements wholly before the change, wholly after it (one that touches it may grow into it: an edit at its last
  // byte), less one more on each side (what sits between elements, a decorator, a comment, belongs to the one after or before
  // it); the region runs from the end of the one to the start of the other (the file's edge when there is none)
  const ahead = top.filter((it) => it.end < p).slice(0, -1)
  const after = top.filter((it) => it.start > oldEnd).slice(1)
  const start = ahead.length ? ahead.at(-1).end : 0
  const endOld = after.length ? after[0].start : before.length
  const delta = now.length - before.length
  // nothing to gain when the region is most of the file
  if ((endOld - start) * 2 > before.length) return null
  return { start, endOld, endNew: endOld + delta, delta, snippet: now.subarray(start, endOld + delta) }
}

/**
 * The items of `now`: the previous items outside the region (shifted after it) and the region's own, placed; null when the
 * region did not parse cleanly. Paths are numbered again over the whole file, as the parser numbers them.
 */
export function mergeRegion(plan, items, region, before, now) {
  if (!region || region.errors || region.coverage !== "parsed") return null
  const lineBase = newlines(now, 0, plan.start)
  const lineShift = newlines(now, 0, plan.endNew) - newlines(before, 0, plan.endOld)
  const out = []
  const index = new Map() // old index → new index
  const keep = (it, i, shift, lines) => {
    index.set(i, out.length)
    out.push({ ...it, start: it.start + shift, end: it.end + shift, line_from: it.line_from + lines, line_to: it.line_to + lines, parent: it.parent === -1 ? -1 : index.get(it.parent) })
  }
  items.forEach((it, i) => it.end <= plan.start && keep(it, i, 0, 0))
  const base = out.length
  for (const it of region.items) out.push({ ...it, start: it.start + plan.start, end: it.end + plan.start, line_from: it.line_from + lineBase, line_to: it.line_to + lineBase, parent: it.parent === -1 ? -1 : it.parent + base })
  items.forEach((it, i) => it.start >= plan.endOld && keep(it, i, plan.delta, lineShift))
  if (out.some((it) => it.parent === undefined)) return null // a parent inside the region: not a top-level boundary
  // paths as the parser makes them: parent's path, then the name (or <kind>), #n for the n-th of the same
  const seen = new Map()
  for (const it of out) {
    const b = (it.parent >= 0 ? out[it.parent].path + "." : "") + (it.name ?? `<${it.kind}>`)
    const n = (seen.get(b) ?? 0) + 1
    seen.set(b, n)
    it.path = n === 1 ? b : `${b}#${n}` // content hashes (h) of the items kept stay: their bytes are the same
  }
  return out
}
