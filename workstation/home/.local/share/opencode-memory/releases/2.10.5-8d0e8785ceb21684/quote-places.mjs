// Where a quote of a reviewed or queued erase stands in a message's text, as Core is sent it: shared by delivery (withdraw.mjs)
// and by the confirmation that records what a review placed (store.mjs queueWithdrawal; 207a 1), so both are the one rule.
import { createHash } from "node:crypto"
import { clauses, quoteKey, whole as words } from "./split.mjs"

export const sha256 = (text) => createHash("sha256").update(text).digest("hex")

/** The clauses (in order, not overlapping) that [a, b) spans, found by halving: a quote said many times costs no pass over every
 *  clause for each place (243a 3). */
export function spanning(parts, a, b) {
  let lo = 0, hi = parts.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (parts[mid].end <= a) lo = mid + 1
    else hi = mid
  }
  const out = []
  for (let i = lo; i < parts.length && parts[i].start < b; i++) out.push(parts[i])
  return out
}

/**
 * Every place of a quote in `text`, each widened to the clauses it stands in (half a clause quoted takes the clause; another thing
 * said in the same sentence stays): [{start, end, sha256}]. Only the quote's length (`part`) and keyed digest (`digest`, as
 * store.quoteDigest gives it) are known; `digestOf` keys a text the same way (store.withdrawalDigest).
 */
export function quotedIn(text, part, digest, digestOf, scope = "quote", said = null, legacy = false) {
  const it = scanning(text, part, digest, digestOf, scope, said, legacy)
  for (;;) {
    const r = it.next()
    if (r.done) return r.value
  }
}

/** quotedIn, giving way to other work every so many places tried (245a 4): the same places, found without holding the process. */
export async function quotedInAsync(text, part, digest, digestOf, scope = "quote", said = null, legacy = false) {
  const it = scanning(text, part, digest, digestOf, scope, said, legacy)
  for (;;) {
    const r = it.next()
    if (r.done) return r.value
    await new Promise((ok) => setImmediate(ok))
  }
}

/**
 * The most times a quote is found in one message (each place its words are said, as whole words, before widening: 247a 1, "a a a …"
 * is one clause said a million times). Said more often, it is taken as not found there: the message goes whole, as review,
 * confirmation and delivery all plan it (246a 2), and a reread there is judged by the marks. A quote only: a stretch (queued by a
 * Memory before 2026-12-16) is found at every place it was recorded at, however many (247a 2).
 */
export const PLACES_MAX = 10_000

/**
 * The longest message a quote is placed in (248a 1). Placing keys the whole message and tries every place its words could start,
 * work that grows with the message, done while the person waits for a review or a confirmation; in a longer one a quote is taken as
 * not found, the same in review, confirmation, delivery and reread: the message goes whole (the person is told), a reread there is
 * judged by the marks. A stretch (queued before 2026-12-16) is placed as it was recorded, however long its message.
 */
export const QUOTE_CHARS = 512 * 1024

/**
 * The most characters of messages one review, one confirmation or one forget places quotes in, all of them together (249a 2: many
 * messages each under QUOTE_CHARS). Each message is counted once however often it is looked at; the messages first met within the
 * bound are placed, every one after it goes whole, in the review and the confirmation alike, which meet them in the same order.
 */
export const PLAN_CHARS = 2 * 1024 * 1024

/**
 * The most work one plan does placing quotes, in characters passed over: each distinct quote placed in a message is a pass over it
 * (251a 1: thousands of quotes in one message). Past it a quote is not found, its message whole, in review and confirmation alike.
 */
export const PLAN_WORK = 1024 * 1024 * 1024

/**
 * A message's key (quoteKey), made once per plan however often the plan places quotes in it (250a 1: one message keyed again for
 * each of many quotes): store.placing keeps the keys of the plan's messages here while it runs.
 */
export const keying = { cache: null, clauses: null }
export function messageKey(t) {
  const cache = keying.cache
  if (!cache) return quoteKey(t)
  let q = cache.get(t)
  if (q === undefined) cache.set(t, (q = quoteKey(t)))
  return q
}

// A filing instruction can carry its own preference. Only split an explicit,
// leading directive. Other colons (a time, URL, condition or label) stay put.
export function filingBoundary(quote) {
  const boundary = quote.slice(0, 141).search(/[:：]/u)
  if (boundary <= 0 || boundary > 140) return -1
  const header = quote.slice(0, boundary).trim()
  const filing = /^(?:please\s+)?(?:remember|record|save)(?:\s+(?:this|the following))?(?:\s+for this project)?(?:,?\s+(?:quoting me(?: each time)?|in my own words|verbatim))?$/iu
  const chinese = /^(?:请)?(?:帮我)?(?:记住|记录|保存)(?:以下内容|这些信息)?(?:[，,]?(?:每次)?(?:引用我的原话|按原话引用|原样记录))?$/u
  if (!filing.test(header) && !chinese.test(header)) return -1
  return boundary + 1
}

function quoteClauses(text) {
  const parts = clauses(text)
  const at = filingBoundary(text)
  if (at < 0) return parts
  const i = parts.findIndex(({ start, end }) => start < at && at < end)
  if (i < 0) return parts
  const { start, end } = parts[i]
  let body = at
  while (body < end && /\s/u.test(text[body])) body++
  if (/\p{Nd}/u.test(text.slice(body, end)))
    parts.splice(i, 1, { start, end: at }, { start: body, end })
  return parts
}

/** A message's clauses, made once per plan as its key is (251a 1). */
export function messageClauses(t) {
  const cache = keying.clauses
  if (!cache) return quoteClauses(t)
  let c = cache.get(t)
  if (c === undefined) cache.set(t, (c = quoteClauses(t)))
  return c
}

/** Places tried between two give-ways of quotedInAsync. */
const STEP = 16384

/**
 * The one scan of quotedIn. With the quote's words at hand (`said`: a review, a queue) and its digest theirs, it is found by its
 * key, in one pass; without them (delivery keeps no words) every place of its length is keyed and compared, each window keyed once
 * however often it is said.
 */
function* scanning(text, part, digest, digestOf, scope, said, legacy) {
  const found = []
  let over = false, times = 0
  const seen = new Set() // each place once, by where it is: no pass over the places found for each (244a 4)
  if (part < 1) return found
  if (scope === "quote" && text.length > QUOTE_CHARS) return found
  const [exact, size, keyed, version] = String(digest).split(".")
  let parts = null
  const add = (start, end) => {
    // inside another word: another statement (183a 2), for a quote; a stretch (queued by a Memory before 2026-12-16) is placed as
    // it was when queued, by its very characters, so its places are found as they were recorded (215a 2)
    if (scope === "quote" && !words(text, start, end)) return
    if (scope === "quote" && ++times > PLACES_MAX) return void (over = true)
    parts ??= scope === "stretch" || legacy ? clauses(text) : messageClauses(text)
    const within = spanning(parts, start, end)
    const from = Math.min(start, ...within.map((c) => c.start))
    const to = Math.max(end, ...within.map((c) => c.end))
    if (seen.has(`${from}:${to}`)) return
    seen.add(`${from}:${to}`)
    const place = { start: from, end: to, sha256: sha256(text.slice(from, to)) }
    // a stretch's places were recorded by the clauses of its time, which ended before a closing "?" or "!" (before e92df14): the
    // same place by that boundary too, taken only where its recorded digest says so (withdraw.mjs accounted; 216a 2)
    if (scope === "stretch" && /[!?！？]/u.test(text[to - 1] ?? "")) {
      let end = to - 1
      while (end > from && /\s/.test(text[end - 1])) end--
      if (end > from && end >= start + part) place.then = { start: from, end, sha256: sha256(text.slice(from, end)) }
    }
    found.push(place)
  }
  // one pass by the key where the row has one: the very words, and every place they are said with other spacing or marks (182a 1)
  // A row keyed before 190a 1 (width folded, no `k2`) is found by its exact words only, never by that key, which also fits other
  // characters (191a 2): not found so, its message goes whole and the user is told
  const memo = new Map()
  const keyOf = (w) => {
    let d = memo.get(w)
    if (d === undefined) {
      d = digestOf(w)
      if (memo.size < 4096) memo.set(w, d)
    }
    return d
  }
  if (scope === "quote" && keyed && version === "k2" && Number(size) > 0) {
    const { key, at } = messageKey(text)
    const n = Number(size)
    const k = said === null ? null : quoteKey(said).key
    if (k !== null && k.length === n && digestOf(`key2:${k}`) === keyed) {
      for (let i = key.indexOf(k); i >= 0 && !over; i = key.indexOf(k, i + 1)) add(at[i][0], at[i + n - 1][1])
      return over ? [] : found
    }
    for (let i = 0; i + n <= key.length; i++) {
      if (keyOf(`key2:${key.slice(i, i + n)}`) === keyed) add(at[i][0], at[i + n - 1][1])
      if (over) return []
      if ((i & (STEP - 1)) === STEP - 1) yield
    }
    return found
  }
  if (said !== null && said.length === part && digestOf(said) === exact) {
    for (let i = text.indexOf(said); i >= 0 && !over; i = text.indexOf(said, i + 1)) add(i, i + part)
    return over ? [] : found
  }
  for (let start = 0; start + part <= text.length; start++) {
    if (keyOf(text.slice(start, start + part)) === exact) add(start, start + part)
    if (over) return []
    if ((start & (STEP - 1)) === STEP - 1) yield
  }
  return found
}
