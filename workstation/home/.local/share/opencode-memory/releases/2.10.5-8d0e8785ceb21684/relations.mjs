// UACMC Phases 2 and 4: relations with a lifecycle, on Memory's links table (store.relate / linksOf).
//
// A relation proposed by anyone (Memory's reader, ACP's summary, Trace, RAG exploration, the agent) starts as a CANDIDATE
// and is invisible to recall: linksOf reads status 'active' only, and status becomes 'active' only in state ACTIVE.
//
//   CANDIDATE  → SUPPORTED   at least one pin into Core's transcript backs it, and every pin given verifies there
//   SUPPORTED  → VERIFIED    the claim is checked against the pinned words: by deterministic code when the words hold every
//                            term the claim names, else by a judge that must quote the words it relies on (the quote is
//                            checked to be inside a pinned span; a verdict without one is not taken)
//   VERIFIED   → ACTIVE      activation: the conversations its pins stand in are recorded as its scope
//   ACTIVE     → STALE       a pin it rests on changed or went (checkPins); dependents are re-examined
//   any        → DISPUTED    a contradicting relation was verified; neither is used until one is decided
//   ACTIVE     → SUPERSEDED  a newer relation replaced it
//   any        → REVOKED     the user, an erase or a deleted session took it back
//
// Channels group relations by what they mean, so a query can ask for one kind of connection.

import * as P from "./pins.mjs"
import { checkPins } from "./pin-registry.mjs"
import { spoken } from "./sessions.mjs"

export const STATES = ["CANDIDATE", "SUPPORTED", "VERIFIED", "ACTIVE", "DISPUTED", "STALE", "SUPERSEDED", "REVOKED"]
export const CHANNEL = {
  BEFORE: "temporal", AFTER: "temporal", OCCURRED_AT: "temporal", HAPPENED_IN: "temporal",
  CAUSED_BY: "causal", PRODUCED: "causal",
  DEPENDS_ON: "dependency", DERIVED_FROM: "dependency", USES: "dependency",
  PART_OF: "structure", INVOLVES: "structure", MENTIONS: "structure",
  RELATED_TO: "semantic",
  VERIFIED_BY: "evidence", EVIDENCED_BY: "evidence", CONTRADICTS: "evidence",
  SUPERSEDES: "version",
  // UEG
  CONTAINS: "structure", DEFINES: "structure", IMPORTS: "dependency", CALLS: "dependency", REFERENCES: "structure",
  IMPLEMENTS: "structure", TESTS: "evidence", DOCUMENTS: "semantic", EXPLAINS: "semantic", CONFIGURES: "dependency",
  BUILDS: "version", DEPLOYS: "version", APPLIES_TO: "semantic",
}
const NEXT = {
  CANDIDATE: ["SUPPORTED", "DISPUTED", "REVOKED"],
  SUPPORTED: ["VERIFIED", "STALE", "DISPUTED", "REVOKED"],
  VERIFIED: ["ACTIVE", "STALE", "DISPUTED", "REVOKED"],
  ACTIVE: ["STALE", "DISPUTED", "SUPERSEDED", "REVOKED"],
  DISPUTED: ["VERIFIED", "SUPERSEDED", "REVOKED"],
  STALE: ["SUPPORTED", "REVOKED"],
  SUPERSEDED: ["REVOKED"],
  REVOKED: [],
}
/** links.status as linksOf reads it: only ACTIVE is 'active'. */
const statusOf = (state) => (state === "ACTIVE" ? "active" : state.toLowerCase())
const fail = (code, message) => Object.assign(new Error(message), { code })

export function get(store, n) {
  const l = store.db.query("SELECT * FROM links WHERE n = ?").get(n)
  return l ? { ...l, evidence: JSON.parse(l.evidence ?? "[]"), sessions: JSON.parse(l.sessions ?? "[]") } : null
}
/** The relation of this kind between these two, in whatever state: {n, state, status}. */
export const between = (store, src, rel, dst) => store.db.query("SELECT n, state, status FROM links WHERE src = ? AND rel = ? AND dst = ?").get(src, rel, dst)

function move(store, n, to, extra = {}, actor = "uacmc") {
  const l = get(store, n)
  if (!l) throw fail("NO_RELATION", `no relation ${n}`)
  const from = l.state ?? "ACTIVE"
  if (from !== to && !NEXT[from]?.includes(to)) throw fail("BAD_TRANSITION", `relation ${n}: ${from} → ${to} is not allowed`)
  const sets = { state: to, status: statusOf(to), checked_at: Date.now(), ...extra }
  const keys = Object.keys(sets)
  store.db.query(`UPDATE links SET ${keys.map((k) => `${k} = ?`).join(", ")} WHERE n = ?`).run(...keys.map((k) => sets[k]), n)
  store.q.log.run(Date.now(), actor, "relation", `link:${n}`, JSON.stringify({ from, to }))
  return get(store, n)
}

/**
 * Propose a relation: a CANDIDATE, invisible to recall. `claim` is what it asserts in words ("Heron-7 runs on the V100"),
 * the thing verification checks. An existing relation between the same nodes is not overwritten by a proposal: an ACTIVE
 * one stays as it is (the proposal is a duplicate), anything else starts over as a candidate.
 */
export const propose = (store, input) => store.db.transaction(() => proposed(store, input))()
/** In one transaction: relate() writes it active, and what stopped there left a claim nobody had checked in force (2026-12-13). */
function proposed(store, { src, rel, dst, claim, origin, actor = "uacmc" }) {
  if (!claim || !String(claim).trim()) throw fail("NO_CLAIM", "a proposed relation needs the claim it makes")
  const had = between(store, src, rel, dst)
  if (had && (had.state ?? "ACTIVE") === "ACTIVE" && had.status === "active") return { ...get(store, had.n), duplicate: true }
  const row = store.relate(src, rel, dst, { basis: "model_guess", actor })
  store.db
    .query("UPDATE links SET state = 'CANDIDATE', status = 'candidate', channel = ?, origin = ?, claim = ?, verifier = NULL, sessions = '[]' WHERE n = ?")
    .run(CHANNEL[rel] ?? "semantic", String(origin ?? "unknown"), String(claim).slice(0, 2000), row.n)
  store.db.query("DELETE FROM pin_refs WHERE owner = ?").run(`link:${row.n}`)
  // A relation proposed again starts over; the log says so, so its history reads as it happened.
  if (had) store.q.log.run(Date.now(), actor, "relation", `link:${row.n}`, JSON.stringify({ from: had.state ?? "ACTIVE", to: "CANDIDATE", reason: "proposed again" }))
  return get(store, row.n)
}

/**
 * Back a candidate with pins: each { pin } (already made) or { session_id, message_id | seq, quote } (pinned here). Every
 * one must verify against Core now; one that does not makes the whole call fail and nothing is attached.
 */
export function support(store, core, n, sources) {
  const l = get(store, n)
  if (!l) throw fail("NO_RELATION", `no relation ${n}`)
  if (!["CANDIDATE", "STALE", "SUPPORTED"].includes(l.state)) throw fail("BAD_TRANSITION", `relation ${n} is ${l.state}`)
  const pins = []
  for (const s of sources) {
    let pin = s.pin
    if (!pin) {
      const r = P.pinQuote(core, { ...s, origin: s.origin ?? l.origin })
      if (r.error) throw fail("UNPINNED", `evidence for relation ${n}: ${r.error}`)
      pin = r.pins[0]
    }
    if (P.verify(pin, P.read(core, pin)).state !== "valid") throw fail("UNPINNED", `pin ${pin.id} does not verify against Core`)
    if (!store.pinnable(pin.session_id, pin.seq)) throw fail("ERASED", `pin ${pin.id} is on an erased or forgotten turn`)
    if (forgotten(store, l.claim, pin, P.spanText(pin, P.read(core, pin)))) throw fail("FORGOTTEN", `relation ${n} says again what the user asked to forget in that turn`)
    pins.push(pin)
  }
  if (!pins.length) throw fail("UNPINNED", "a relation is supported by at least one pin")
  return store.db.transaction(() => {
    for (const pin of pins) store.addPin(pin, `link:${n}`, "support")
    const sessions = JSON.stringify([...new Set([...(l.sessions ?? []), ...pins.map((p) => p.session_id)])])
    if (l.state !== "SUPPORTED") return move(store, n, "SUPPORTED", { sessions })
    store.db.query("UPDATE links SET sessions = ? WHERE n = ?").run(sessions, n)
    return get(store, n)
  })()
}

/**
 * What a pinned block is as evidence (Trace's rule, working-ledger.js: a world fact rests on the host's record of a tool
 * result; the assistant's own prose is only its word):
 *   user   what the user typed ("text", "args")
 *   tool   the host's record of a tool call's result ("tool:<id>:out") — the call Trace keeps a receipt for
 *   input  what a tool was asked ("tool:<id>:in"): shows what was asked, not what is so
 *   agent  the assistant's own words ("text:<i>")
 */
export function standing(block) {
  if (block === "text" || block === "args") return "user"
  if (/^tool:.+:out$/.test(block)) return "tool"
  if (/^tool:.+:in$/.test(block)) return "input"
  return "agent"
}
/** Only these can verify a relation. */
export const VERIFIES = new Set(["user", "tool"])
/** A UEG node: an element or an artifact of the workspace (elements.mjs). */
const UEG_NODE = /^(?:el|art):/
/**
 * Whether a pin of this standing can verify relation `l`. A file's own bytes ("source": an element or region pin) are the
 * record of what the file says: they verify a relation between elements or files (this paragraph names that function, this
 * test calls it) and what an element's own text does (it implements what a question asked for, find.mjs), never a claim about the world (a file anyone, the assistant included, could have written).
 */
export const verifies = (l, standing) =>
  VERIFIES.has(standing) || (standing === "source" && UEG_NODE.test(l?.src ?? "") && (UEG_NODE.test(l?.dst ?? "") || (l?.rel === "IMPLEMENTS" && /^concept:/.test(l?.dst ?? ""))))

/** Whether `claim`, backed by `pin` (its words `text`), only says again what the user asked Memory to forget in that turn. */
function forgotten(store, claim, pin, text) {
  try {
    return store.wasForgotten(pin.session_id, { text: claim, evidence: [{ seq: pin.seq, quote: text }] })
  } catch (error) {
    // Core's message that cannot be read verifies nothing (244a 3); a file without the forgotten table yet (read-only MCP) holds none
    return error?.code === "CORE_UNREADABLE"
  }
}

/** Whether the pinned message is speech Live heard (sessions.spoken), not words the user typed. */
function heardOnly(core, pin) {
  const row = P.message(core, pin)
  try {
    return spoken(JSON.parse(row?.data ?? "{}"))
  } catch {
    return false
  }
}

// Core's lists (session/screen.ts RECALL, TOLD): what a tool recalled, and what a subagent answered, is no record of the world
const SECONDHAND = /^(?:memory_|trace_|goal_|checkpoint|conversation_search$|recent_chats$|context_evidence$|search_context$|decompress$|compress$|(?:subagent|task)$)/
/** Whether a tool's recorded result is another telling: a recall of what was said before, or a model's answer. */
function secondhand(core, pin) {
  const id = pin.block.slice(5, -4)
  try {
    const part = JSON.parse(P.message(core, pin)?.data ?? "{}").content?.find((p) => p?.type === "tool" && p.id === id)
    return !!part && SECONDHAND.test(String(part.name ?? ""))
  } catch {
    return false
  }
}

/**
 * What a pin's words stand as: user, tool, input, agent, or heard (the user's words as a recogniser heard them in Live,
 * never typed or confirmed: maybe misheard, maybe someone else's, so they back a relation but never verify it: Codex round
 * 20 on #101; extraction holds them the same way). Only user and tool (VERIFIES) can verify or refresh a relation.
 */
export function pinStanding(core, pin) {
  if (pin.kind === "element" || pin.kind === "region") return "source"
  const kind = standing(pin.block)
  if (kind === "tool" && secondhand(core, pin)) return "agent"
  return kind === "user" && heardOnly(core, pin) ? "heard" : kind
}

/** The words of the relation's valid pins, read from Core now, with what each stands as. */
export function spans(store, core, n) {
  const claim = store.db.query("SELECT claim FROM links WHERE n = ?").get(n)?.claim ?? ""
  return store
    .pinsOf(`link:${n}`)
    .map((pin) => {
      if (!store.pinnable(pin.session_id, pin.seq)) return null
      const bytes = P.read(core, pin)
      if (P.verify(pin, bytes).state !== "valid") return null
      // forgotten after it was supported: the pin stays, but backs nothing the user asked to forget
      if (claim && forgotten(store, claim, pin, P.spanText(pin, bytes))) return null
      const kind = pinStanding(core, pin)
      const call = kind === "tool" ? pin.block.slice(5, -4) : null
      return { pin: pin.id, text: P.spanText(pin, bytes), standing: kind, ...(call ? { call: `${pin.session_id}/${call}` } : {}) }
    })
    .filter(Boolean)
}

/**
 * Whether a relation's check still stands: every pin of the user's words or a tool's record that backed it still reads back
 * valid (one such pin gone is enough to doubt it, since the value may have been in that one; Codex round 17 on #101), and
 * at least one remains. Returns the valid spans too.
 */
export function supportIntact(store, core, n) {
  const pinned = spans(store, core, n)
  const valid = new Set(pinned.map((x) => x.pin))
  const l = store.db.query("SELECT src, rel, dst FROM links WHERE n = ?").get(n)
  const backing = store.pinsOf(`link:${n}`).filter((pin) => verifies(l, pin.kind === "element" || pin.kind === "region" ? "source" : standing(pin.block)))
  const intact = backing.length > 0 && backing.every((pin) => valid.has(pin.id)) && pinned.some((x) => verifies(l, x.standing))
  return { intact, spans: pinned }
}

const fold = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")

/**
 * Whether `text` names `term` as a whole value: 8443 is not in 18443, V100 not in V1000, 0.9 not in 10.9 or 0.95, run-2 not in
 * run-21 (Codex round 29 on #101: "port 18443" verified "port 8443"). Case, width and spacing are folded; a term next to
 * CJK text or punctuation stands ("跑在V100上").
 */
export const hasTerm = (text, term) => placeOf(text, term) >= 0
/** Where a name stands in a text, -1 when it does not. */
function placeOf(text, term) {
  const t = String(term ?? "").normalize("NFKC").toLowerCase().trim()
  if (!t) return -1
  const body = t.split(/\s+/).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s*")
  const ascii = /[a-z0-9]/
  const head = ascii.test(t[0]) ? "(?<![a-z0-9])" + (/\d/.test(t[0]) ? "(?<!\\d[.,])" : "") : ""
  const tail = ascii.test(t[t.length - 1]) ? "(?![a-z0-9])" + (/\d/.test(t[t.length - 1]) ? "(?![.,]\\d)" : "") : ""
  return new RegExp(head + body + tail, "u").exec(String(text ?? "").normalize("NFKC").toLowerCase())?.index ?? -1
}

// Words that deny, or set aside, what a sentence names. Finding the claim's terms shows the words are about it, not that
// they say it: a sentence that names one of them with one of these is left to a judge that must quote its support
// (Codex round 18 on #101: "Heron-7 does not use V100; it uses A100" verified "Heron-7 uses V100").
const NEGATION = new RegExp(
  "不|没|未|非|别|无|勿|莫|否|休想|" +
    String.raw`\b(?:not|no|never|none|neither|nor|without|instead|rather|except|formerly|previously|used to|stopped|dropped|replaced|anymore|any more|longer)\b|n't\b`,
  "i",
)
const sentences = (text) => String(text ?? "").normalize("NFKC").split(/(?<=[。！？；!?;\n]|\.(?!\d)\s)/)
/** What a text is about, roughly: its names, numbers and longer words; Chinese by pairs of characters (core session/relation.ts). */
const about = (text) => {
  const t = String(text ?? "").normalize("NFKC").toLowerCase()
  const words = (t.match(/[\p{L}\p{N}][\p{L}\p{N}_.:/-]*/gu) ?? []).flatMap((w) => [w, ...w.split(/[_.:/-]+/)]).filter((w) => /\d/.test(w) || (w.length >= 4 && !/^\p{Script=Han}+$/u.test(w)))
  const han = (t.match(/\p{Script=Han}{2,}/gu) ?? []).flatMap((w) => Array.from({ length: w.length - 1 }, (_, i) => w.slice(i, i + 2)))
  return new Set([...words, ...han])
}
// what of a claim says nothing by itself
const FUNCTION = new Set("the and for are was were has have had its with from that this these those into onto over than then also been being will can may does did our your their his her per via out off all any now which who when where while there here".split(" "))
/** What only denies: whether claim and evidence agree on that is asked by itself (NEGATION). */
const DENIES = /n't\b|\b(?:not|no|never|none|neither|nor|longer|anymore|any more)\b/g
const FIRST = /[我俺咱]|\b(?:i|my|me|mine|we|our|us)\b/
const FUNCTION_HAN = /[的了是在和与及把被就也都这那个于之为有]/gu
/** One word in two forms: uses, used; manages, managed. */
const alike = (a, b) => {
  let p = 0
  while (p < a.length && a[p] === b[p]) p++
  return a === b || (p >= 3 && p >= Math.min(a.length, b.length) - 2 && Math.max(a.length, b.length) - p <= 4)
}
/**
 * A word of the claim that the sentences naming its terms do not say: "manages" in "Alice manages Bob" under "Alice and Bob are
 * coworkers" (Codex, 2026-12-13). That they name both ends does not show what holds between them; null when they say all of it.
 * `whole`: the texts are the sentences a judge quoted, which may call an end "it". The rule Core applies again
 * (session/relation.ts unsaid).
 */
export function unsaid(claim, terms, texts, whole = false) {
  const plain = (t) => String(t ?? "").normalize("NFKC").toLowerCase()
  const said = texts.flatMap(sentences).filter((s) => whole || terms.some((t) => hasTerm(s, t))).map(plain).join("\n")
  const words = said.match(/[\p{L}\p{N}]+/gu)?.flatMap((w) => w.match(/\p{Script=Han}+|[^\p{Script=Han}]+/gu) ?? []) ?? []
  let rest = plain(claim).replace(DENIES, " ")
  // "the user" of a claim is the one who says "I"
  if (FIRST.test(said)) rest = rest.replace(/用户|\b(?:the )?user(?:'s)?\b/g, " ")
  for (const t of terms.map((t) => plain(t).trim()).filter(Boolean).sort((a, b) => b.length - a.length)) rest = rest.split(t).join(" ")
  for (const word of rest.replace(FUNCTION_HAN, " ").match(/\p{Script=Han}+|(?:(?!\p{Script=Han})[\p{L}\p{N}])+/gu) ?? []) {
    if (/\p{Script=Han}/u.test(word)) {
      if (!said.includes(word)) return word
    } else if (/\p{N}/u.test(word)) {
      if (!hasTerm(said, word)) return word
    } else if (word.length >= 3 && !FUNCTION.has(word) && !words.some((w) => alike(w, word))) return word
  }
  return null
}

const NOT_THERE = "the judge's quote is not in the pinned words"
/**
 * Whether words a judge quotes can carry the claim: that they stand in the evidence shows they were said, not what they say.
 * The whole sentences the quote is taken from must be about what the claim names, agree with it on a denial, and say what it says in
 * its words: a judge settles a denial and which sentence is meant; that "are coworkers" means "manages" would be nobody's word
 * but its own. `link`: to a call's record, which holds values only. Null when they do, else why not. The rule Core applies again
 * (session/relation.ts unsupporting).
 */
export function unsupporting(claim, text, quote, terms = [], link = false) {
  const q = fold(quote), whole = fold(text), said = []
  for (let from = q ? whole.indexOf(q) : -1; from >= 0; from = whole.indexOf(q, from + 1)) {
    let at = 0
    const run = []
    for (const s of sentences(text)) {
      const size = fold(s).length
      if (at < from + q.length && at + size > from) run.push(s)
      at += size
    }
    said.push(run.join(" "))
  }
  if (!said.length) return NOT_THERE
  const topic = about([claim, ...terms].join(" "))
  const on = said.filter((s) => [...about(s)].some((w) => topic.has(w)))
  if (!on.length) return "the quoted words are not about what the claim names"
  const agree = on.filter((s) => NEGATION.test(s) === NEGATION.test(claim))
  if (!agree.length) return "the quoted words and the claim differ on a denial"
  const missing = link ? [null] : agree.map((s) => unsaid(claim, terms, [s], true))
  return missing.includes(null) ? null : `the quoted words do not say "${missing[0]}": word the claim as they do`
}
/** What a node is called, without its kind. */
const nameOf = (node) => String(node ?? "").slice(String(node ?? "").indexOf(":") + 1)
const plainly = (t) => String(t ?? "").normalize("NFKC").toLowerCase().trim()
/**
 * The words of a claim that could be what it is about, `names` aside: any Latin one but the small ones that lead into another, and
 * the runs of Chinese between small words.
 */
const LEADS = new Set("a an in on of to at by as is or no up if it so do my we us me he be am".split(" "))
/** The word after each place where this letter stands by itself; "" where none follows before the next mark. */
const follow = (text, letter) =>
  [...text.matchAll(new RegExp(`(?<![\\p{L}\\p{N}])${letter}(?![\\p{L}\\p{N}'’])(?:\\s+([\\p{L}\\p{N}]+))?`, "gu"))].map((m) => m[1] ?? "")
/** What follows a letter where it is a name: nothing, or a small word that leads into another thing. */
const nameLike = (x) => !x || LEADS.has(x)
const worded = (text) => (text.match(/[\p{L}\p{N}]+/gu) ?? []).filter((w) => !/^(?:the|an?)$/.test(w)).join(" ")
const subjects = (said, names, texts, capital) => {
  const claim = plainly(said)
  const rest = [...names].sort((a, b) => b.length - a.length).reduce((t, n) => t.split(n).join(" , "), claim)
  const latin = (rest.match(/[\p{L}\p{N}][\p{L}\p{N}_.:/-]*/gu) ?? []).flatMap((w) => w.split(/\p{Script=Han}+/u)).map((w) => w.replace(/[_.:/-]+$/, "")).filter((w) => w.length > 1 && !LEADS.has(w) && !FUNCTION.has(w))
  // "A runs on B", "a > b": a letter by itself is a name. "a" and "I" may be the article and the speaker: they are when the evidence
  // says the claim word for word but for its articles, or has them before the same word ("a project", "I work"). They are names
  // where no word of their own follows them ("b runs on a in lab", "I > B"), where it is a capital inside a sentence ("ledger supports A
  // today"), and beside another letter ("a calls b now", "I calls A now"). For "a" that is asked of the claim's own words here: what a
  // sentence of the evidence shows of an "a" holds for that "a" only (`crossed`: placed)
  const alone = [...new Set(claim.match(/(?<![\p{L}\p{N}])[a-z](?![\p{L}\p{N}'’])/gu) ?? [])]
  const same = texts.some((t) => ` ${worded(t)} `.includes(` ${worded(claim)} `))
  const named = (w) =>
    (w === "a" ? capital : texts.some((t) => follow(t, w).some(nameLike))) || follow(claim, w).some(nameLike) ||
    (!same && alone.length > 1 && !texts.some((t) => follow(t, w).length > 0 && follow(claim, w).every((x) => follow(t, w).includes(x))))
  const single = alone.filter((w) => !names.includes(w) && (!/[ai]/.test(w) || named(w)))
  return [...latin, ...single, ...(rest.replace(FUNCTION_HAN, " ").match(/\p{Script=Han}+/gu) ?? []).filter((w) => w.length > 1 || claim.split(w).length === 2)]
}
const CAPITAL_A = /[\p{L}\p{N},;)"”’]\s+A(?![\p{L}\p{N}'’])/u
const LONE_A = /(?<![\p{L}\p{N}])a(?![\p{L}\p{N}'’])/u
/** A small "a" with a word of its own after it. */
const ARTICLE_A = /(?<![\p{L}\p{N}])a(?![\p{L}\p{N}'’])(?=\s+([\p{L}\p{N}]+))/gu
/** What leads into each of these names in a sentence ("on" into "V100" in "Heron-7 runs on V100" after "Heron-7"), articles aside. */
const leads = (sentence, names) => {
  const at = names.map((n) => ({ n, from: placeOf(sentence, n) })).filter((x) => x.from >= 0).sort((a, b) => a.from - b.from)
  let end = 0
  return new Map(at.map(({ n, from }) => {
    const lead = (sentence.slice(Math.min(end, from), from).match(/[\p{L}\p{N}]+/gu) ?? []).filter((w) => !/^(?:the|an?)$/.test(w)).join(" ")
    end = from + n.length
    return [n, lead]
  }))
}
/**
 * Whether the words name two things the other way round than the claim, in every sentence that names both ("billing calls ledger"
 * under "ledger calls billing"): the names alone do not say which end is which. No quote of the same words settles it: the claim
 * is to be worded in the order the evidence has. The things are the relation's two ends where the claim uses their nodes' names;
 * where another word stands is not its direction. Where it calls an end otherwise, every word of the claim is looked at (the terms
 * are the proposer's, who may leave an end out), and one may stand elsewhere only with what leads into it, as in every other: "In lab Heron-7 runs on V100" says "Heron-7 runs on V100 in lab", not "V100 runs on Heron-7 in lab".
 * The rule Core applies again (session/relation.ts crossed).
 */
export function crossed({ src, dst, claim: said }, terms, texts) {
  const named = (list) => [...new Set(list.map(plainly))].filter((n) => hasTerm(said, n))
  const claim = plainly(said)
  let all = texts.flatMap(sentences).map(plainly)
  const ends = named([nameOf(src), nameOf(dst)]), given = named([...ends, ...terms])
  // What a sentence of the evidence shows of an "a" holds for that "a", not for one elsewhere (12-14 review 19: "Yes, A worker knows
  // lab." beside "service in lab calls a ledger" turned a claim round that the first sentence says). In the evidence an "a" is a name
  // where it is a capital, or where no word of its own follows it ("pings a in lab"); a small "a" before its word is the article. Where
  // the claim's own words make its "a" a name (`subjects`), it is one wherever an "a" stands, as before; so it is where a given name
  // holds an "a" of its own. Else the claim's "a" may be that name: it is looked for only where the evidence has the name.
  const whole = texts.flatMap(sentences)
  const shown = whole.some((t) => CAPITAL_A.test(t) || follow(plainly(t), "a").some(nameLike))
  const sure = CAPITAL_A.test(said) || (shown && given.some((n) => LONE_A.test(n)))
  let names = ends.length === 2 ? ends : [...new Set([...given, ...subjects(said, given, all, sure).filter((w) => all.some((s) => hasTerm(s, w)))])]
  const placed = ends.length < 2 && shown && !names.includes("a") && LONE_A.test(claim)
  if (placed) {
    all = whole.map((t) => plainly(t.replace(ARTICLE_A, (a, next) => (LEADS.has(next.toLowerCase()) ? a : "the"))))
    names = [...names, "a"]
  }
  const turned = names.flatMap((a, i) => names.slice(i + 1).filter((b) => {
    if (a.includes(b) || b.includes(a)) return false
    const both = all.filter((s) => hasTerm(s, a) && hasTerm(s, b)), first = (t) => placeOf(t, a) < placeOf(t, b)
    return both.length > 0 && both.every((s) => first(s) !== first(claim))
  }).map((b) => [a, b]))
  if (!turned.length || ends.length === 2) return turned.length > 0
  // one sentence that says the claim, each name with what leads into it, settles it; two things with the same before them have
  // changed places, whatever it is. `article`: a sentence where no capital A stands, read with the claim's "a" as the article.
  const says = (list, article) => {
    const mine = leads(claim, list)
    return all.some((s) => {
      if (article && hasTerm(s, "a")) return false
      const its = leads(s, list)
      return list.every((n) => hasTerm(s, n) && its.get(n) === mine.get(n)) && turned.every(([a, b]) => !list.includes(a) || !list.includes(b) || mine.get(a) !== mine.get(b))
    })
  }
  // The article reading drops a name of the evidence. That is done only where that name settles nothing: where the evidence's A
  // stands the other way round to anything the claim names, it is the claim's "a" until the claim is worded otherwise (12-14 review
  // 20: "ledger calls a in lab. Calls ledger in lab." confirmed "a calls ledger in lab")
  const settles = turned.some(([a, b]) => a === "a" || b === "a")
  return !(says(names, false) || (placed && !settles && says(names.filter((n) => n !== "a"), true)))
}

/** Whether a sentence of `texts` names one of `terms` together with a word that denies or sets it aside. */
export function negated(texts, terms) {
  const named = terms.filter((t) => fold(t))
  for (const text of texts)
    for (const sentence of sentences(text))
      if (named.some((t) => hasTerm(sentence, t)) && NEGATION.test(sentence)) return true
  return false
}

/**
 * Verify a supported relation against the words it is pinned to.
 *   terms: the words the claim stands on (endpoint names, a value); when the pinned words hold every one, deterministic code
 *          verifies it (verifier "host").
 *   judge: async ({claim, spans}) → { supports: boolean, quote: string } — asked only when the terms do not settle it. Its
 *          verdict counts only with a quote found inside a pinned span (verifier "model+quote"); otherwise the relation
 *          stays SUPPORTED and the reason is returned.
 * Either way the claim must say no more than the words do, in their words: what the agent that proposed it reads into them does
 * not verify it (12-13 review). The reason names the word that is missing, so the claim can be put again as the evidence has it.
 */
export async function verify(store, core, n, { terms = [], judge = null } = {}) {
  const l = get(store, n)
  if (!l) throw fail("NO_RELATION", `no relation ${n}`)
  if (!["SUPPORTED", "DISPUTED"].includes(l.state)) throw fail("BAD_TRANSITION", `relation ${n} is ${l.state}, not SUPPORTED`)
  const pinned = spans(store, core, n)
  if (!pinned.length) return { ...move(store, n, "STALE"), reason: "no pin verifies" }
  // The assistant's own words, and what a tool was asked, are kept as support but never verify.
  const words = pinned.filter((w) => verifies(l, w.standing))
  if (!words.length)
    return {
      ...l,
      reason: pinned.some((w) => w.standing === "heard")
        ? "only speech Live heard backs it (maybe misheard or someone else's): the user confirms it in typed words, or a tool's record backs it"
        : "only the assistant's own words back it: pin the user's words or a tool's recorded result",
    }
  const all = words.map((w) => w.text).join("\n")
  const by = [...new Set(words.map((w) => w.standing))].sort().join("+")
  const held = terms.length > 0 && terms.every((t) => hasTerm(all, t))
  // a call's record holds values in an order of its own, and so does a file's code
  const spoken = words.filter((w) => w.standing !== "source")
  const link = ["VERIFIED_BY", "EVIDENCED_BY"].includes(l.rel) && l.dst.startsWith("call:")
  const turned = !link && crossed(l, terms, spoken.map((w) => w.text))
  const denied = held && (turned || negated(words.map((w) => w.text), terms))
  // what it was verified with is kept, so Core checks it again against the words as Core holds them (relation-sync.mjs)
  // an evidence link to a call claims no more than that its record holds the values, and a file's own bytes name what they refer to; anything
  // else says something of its two ends, and the words must say it too
  const missing = held && !denied && spoken.length && !link ? unsaid(l.claim, terms, spoken.map((w) => w.text)) : null
  if (held && !denied && !turned && missing === null) return move(store, n, "VERIFIED", { verifier: `host:${by}`, basis: "verified", ...basisOf(store, { terms }) })
  if (!judge || turned)
    return { ...l, reason: turned ? "the pinned words name its ends the other way round, or in another wording that leaves it open: word the claim in their order" : denied ? "the pinned words name it with a negation: a judge must quote its support" : missing !== null ? `the pinned words name its ends and do not say "${missing}": word the claim as they do` : terms.length ? "the pinned words do not hold every term" : "no terms and no judge" }
  const verdict = await judge({ claim: l.claim, spans: words.map((w) => w.text) })
  if (!verdict?.supports) return { ...l, reason: "the judge found no support" }
  const q = fold(verdict.quote)
  // a file's own bytes are code, whose "not" and "without" deny nothing: there the quote only has to stand
  const why = q.length < 2 ? [NOT_THERE] : words.map((w) => (w.standing === "source" ? (fold(w.text).includes(q) ? null : NOT_THERE) : unsupporting(l.claim, w.text, verdict.quote, terms.filter((t) => hasTerm(all, t)), link)))
  if (!why.includes(null)) return { ...l, reason: why.find((r) => r !== NOT_THERE) ?? NOT_THERE }
  return move(store, n, "VERIFIED", { verifier: `model+quote:${by}`, basis: "verified", ...basisOf(store, { quote: verdict.quote, terms }) })
}

/** The verify_basis column, when the store has it (relation-sync.mjs adds it). */
function basisOf(store, basis) {
  try {
    return store.db.query("SELECT 1 FROM pragma_table_info('links') WHERE name = 'verify_basis'").get() ? { verify_basis: JSON.stringify(basis) } : {}
  } catch {
    return {}
  }
}

/** Put a verified relation into the active network. */
export function activate(store, n) {
  const l = get(store, n)
  if (l?.state !== "VERIFIED") throw fail("BAD_TRANSITION", `relation ${n} is ${l?.state ?? "missing"}, not VERIFIED`)
  return move(store, n, "ACTIVE")
}

/**
 * A relation leaves the network (stale, replaced, disputed, revoked): what depends on its source is re-examined, whichever
 * way it left (Codex round 27 on #101 for STALE; round 40: a superseded V100 relation left the V100 deployment fact
 * current). One place for every exit, so none can skip it.
 */
function leave(store, n, state, reason, extra = {}, actor) {
  return store.db.transaction(() => {
    const l = get(store, n)
    const moved = move(store, n, state, extra, actor)
    if (l) store.invalidateDependents(`${l.src}`, reason)
    return moved
  })()
}

/** Two relations that cannot both hold: both leave the active network until one is decided. */
export function dispute(store, n, against) {
  const a = leave(store, n, "DISPUTED", "relation_disputed")
  const b = against ? leave(store, against, "DISPUTED", "relation_disputed") : null
  return { a, b }
}
export const supersede = (store, n) => leave(store, n, "SUPERSEDED", "relation_superseded")
/**
 * Its words no longer read back as pinned (changed, gone or erased): out of the network until supported again, and what
 * depends on it re-examined. One transition for upkeep (refresh) and lookup alike: lookup moved it alone, and refresh skips
 * a relation already STALE, so its dependents stayed active (Codex round 27 on #101).
 */
export const markStale = (store, n) => leave(store, n, "STALE", "relation_stale")
export const revoke = (store, n, actor = "user") => leave(store, n, "REVOKED", "relation_revoked", {}, actor)

/**
 * After pins were checked (or erased/withdrawn): every relation resting on a pin that no longer verifies, or that has no pin
 * left, becomes STALE and what depends on it is re-examined. Returns the relations moved.
 */
export function refresh(store, core) {
  const r = checkPins(store, core)
  const moved = []
  const owners = new Set(r.affected.filter((o) => o.startsWith("link:")))
  // A relation whose pins were all dropped (erase, deleted session) has no ref left at all.
  for (const row of store.db.query("SELECT n FROM links WHERE state IN ('SUPPORTED', 'VERIFIED', 'ACTIVE')").all())
    if (!store.pinsOf(`link:${row.n}`).length) owners.add(`link:${row.n}`)
  for (const owner of owners) {
    const n = Number(owner.slice(5))
    const l = get(store, n)
    if (!l || !["SUPPORTED", "VERIFIED", "ACTIVE"].includes(l.state)) continue
    markStale(store, n)
    moved.push(n)
  }
  return { pins: r.counts, stale: moved }
}

/** Active relations a reader may see, by channel: `visible(sessionID)` says whether the reader may see that conversation;
 *  the reader sees a relation only when it may see every conversation the relation's pins stand in. */
export function active(store, node, { channel = null, visible = () => true } = {}) {
  return store
    .linksOf(node, { derived: false })
    .filter((l) => (!channel || (l.channel ?? CHANNEL[l.rel]) === channel) && (l.state ?? "ACTIVE") === "ACTIVE")
    .filter((l) => {
      const s = JSON.parse(l.sessions ?? "[]")
      // Every conversation it stands in: a relation must not carry a private conversation's words to a reader through a
      // conversation the reader may see.
      return s.every(visible)
    })
}
