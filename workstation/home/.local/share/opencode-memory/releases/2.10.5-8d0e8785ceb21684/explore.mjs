// UACMC Phase 3: RAG finds where to look; it never decides.
//
// lookup() takes the Fast Path first: the active, verified relations of a node that the reader may see (relations.mjs).
// Only when they do not cover the question does it take the Exploration Path: Memory's passage search (lexical + dense +
// rerank, already gated by the reader's access and by erasure) proposes places, and each place is pinned back to the bytes
// Core holds. A hit that cannot be pinned is dropped: it is never shown as evidence. What comes back from exploration is a
// frontier of pinned spans; turning one into a relation goes through propose → support → verify → activate, so the next
// lookup of the same thing takes the Fast Path and needs no RAG at all.

import * as P from "./pins.mjs"
import * as R from "./relations.mjs"
import { readerFor, isReader } from "./access.mjs"

const SENTENCE = /[^。！？!?\n.;；]+[。！？!?.;；]?/g
const fold = (t) => String(t ?? "").toLowerCase()

// One line of a turn's actions as Memory indexes it (sessions.mjs actions()): `name: what` or `name: what → printed head`,
// both whitespace-squeezed and clipped with "…".
const ACTION = /^([\w.-]+): (.+?)(?: → (.+))?$/

/** A quote taken from a tool's own line pins to that tool's blocks: its recorded output (`tool:<id>:out`), else its input. */
function pinAction(core, chunk, line, origin, terms = []) {
  // The index writes each action as a bullet ("· name: …", extract.mjs indexTurns): the bullet is not the tool's words
  // (Codex round 6 on #101).
  const m = ACTION.exec(line.trim().replace(/^·\s*/, ""))
  if (!m) return null
  const unclip = (t) => String(t ?? "").replace(/…$/, "").trim()
  // What a call found it may tell by name, one after the other (Core, tool/did.ts): each of them stands in its record, the list
  // does not. The one that was asked for comes first.
  const named = (t) => terms.some((term) => fold(t).includes(term))
  const names = String(m[3] ?? "").split(/[：、；]/).map(unclip).sort((a, b) => named(b) - named(a))
  for (const [quote, side] of [[unclip(m[3]), ":out"], ...(names.length > 1 ? names.map((n) => [n, ":out"]) : []), [unclip(m[2]), ":in"]]) {
    if (quote.length < 4) continue
    const r = P.pinQuote(core, { session_id: chunk.session_id, seq: chunk.seq, quote, origin })
    if (r.pins?.[0]?.block.endsWith(side)) return r.pins[0]
    // The same words may also stand in the assistant's text; the line names the tool, so its own block is the place.
    const own = (r.candidates ?? []).filter((c) => c.block.startsWith("tool:") && c.block.endsWith(side))
    if (own.length === 1) return own[0]
  }
  return null
}

/**
 * Pin a passage the cold layer returned: whole; else each of its tool lines to that tool's recorded output or input; else
 * the sentences of it that hold a query term (first one that pins).
 */
export function pinPassage(core, chunk, query, origin = "rag") {
  const whole = P.pinQuote(core, { session_id: chunk.session_id, seq: chunk.seq, quote: chunk.text, origin })
  if (whole.pins) return whole.pins[0]
  const terms = fold(query).split(/[\s，,。？?！!]+/).filter((t) => t.length >= 2)
  for (const line of String(chunk.text).split("\n")) {
    const pin = pinAction(core, chunk, line, origin, terms)
    if (pin) return pin
  }
  for (const s of String(chunk.text).match(SENTENCE) ?? []) {
    const sentence = s.trim()
    if (sentence.length < 4 || (terms.length && !terms.some((t) => fold(sentence).includes(t)))) continue
    const r = P.pinQuote(core, { session_id: chunk.session_id, seq: chunk.seq, quote: sentence, origin })
    if (r.pins) return r.pins[0]
  }
  return null
}

function count(store, key) {
  const k = "uacmc.paths"
  const v = JSON.parse(store.get(k) ?? "{}")
  v[key] = (v[key] ?? 0) + 1
  // A read-only reader (mcp.mjs) looks up without counting.
  try {
    store.set(k, JSON.stringify(v))
  } catch {}
}

// Words every question has. Latin by word; Chinese by character, less the characters that only ask or join.
const ASKING = new Set(["what", "which", "who", "whom", "whose", "when", "where", "why", "how", "does", "did", "do", "is", "are", "was", "were",
  "the", "a", "an", "of", "for", "on", "in", "at", "to", "and", "or", "it", "its", "this", "that", "with", "by", "from", "about", "now",
  "current", "currently", "still", "please", "tell", "me", "my", "our"])
const ASKING_ZH = new Set([..."什么哪些个里儿谁几多少吗呢吧啊么的了是在有和与及或把被给对从向现目前还请问我们你他她它这那就都也又"])

/**
 * The question words a relation kind answers, beyond what its claim says: a question asked in other words than the claim's
 * (「Heron-7 跑在哪」 of 「Heron-7 runs on the V100」) is still about that relation.
 */
const ANSWERS = {
  USES: ["use", "run", "runs", "on", "gpu", "machine", "host", "server", "model", "tool", "library", ..."用跑运行机器卡显服务模型工具库"],
  DEPENDS_ON: ["depend", "depends", "need", "needs", "require", "requires", "blocked", ..."依赖需要要求前提阻塞"],
  DERIVED_FROM: ["from", "derived", "based", "source", "origin", ..."来源源自基于出处"],
  CAUSED_BY: ["why", "cause", "caused", "because", "reason", ..."为何原因因为导致造成"],
  PRODUCED: ["produce", "produced", "output", "result", "made", "created", ..."产生输出结果生成做出"],
  PART_OF: ["part", "belong", "belongs", "inside", "contain", ..."属于部分包含包括其中"],
  INVOLVES: ["involve", "involves", "who", "with", ..."涉及参与关于"],
  MENTIONS: ["mention", "mentions", "said", "say", ..."提到说起"],
  BEFORE: ["before", "earlier", "first", "order", ..."之前先早顺序"],
  AFTER: ["after", "later", "then", "next", "order", ..."之后后来接着顺序"],
  OCCURRED_AT: ["when", "time", "date", "day", ..."时候时间日期哪天"],
  HAPPENED_IN: ["where", "place", "location", ..."地方地点哪里"],
  VERIFIED_BY: ["verified", "proof", "evidence", "checked", ..."验证证据证明核对"],
  EVIDENCED_BY: ["evidence", "proof", "source", ..."证据依据出处"],
  CONTRADICTS: ["contradict", "conflict", "wrong", ..."矛盾冲突不对"],
  SUPERSEDES: ["replace", "replaced", "instead", "new", "old", "change", "changed", ..."替换取代改换新旧"],
}

/** The words a question asks with, less its node's name and the words every question has. */
function asked(query, name) {
  const own = new Set(words(name))
  return words(query).filter((w) => !own.has(w) && !ASKING.has(w) && !ASKING_ZH.has(w))
}
function words(text) {
  const t = String(text ?? "").normalize("NFKC").toLowerCase()
  const latin = (t.match(/[a-z0-9][a-z0-9._-]*[a-z0-9]|[a-z0-9]/g) ?? []).filter((w) => w.length >= 2)
  const zh = t.match(/[\u4e00-\u9fff]/g) ?? []
  return [...latin, ...zh]
}

/**
 * Whether the active relations say something about what the question asks: every asked word of it (none: the question is
 * about the node itself) is held by some relation's claim or ends, or is a word its kind answers. Missing one sends the
 * lookup exploring, with the relations still returned.
 */
export function covers(query, name, relations) {
  const want = asked(query, name)
  if (!want.length) return true
  const said = relations.map((l) => `${l.claim ?? ""} ${l.rel} ${l.dst} ${l.src}`.normalize("NFKC").toLowerCase()).join(" ")
  const kinds = new Set(relations.flatMap((l) => ANSWERS[l.rel] ?? []))
  return want.every((w) => kinds.has(w) || said.includes(w) || (w.length > 3 && said.includes(w.slice(0, -1))))
}

/**
 * { node?, query, reader, minActive = 1, limit = 8, channel? } →
 *   { path: "fast", relations } | { path: "explore", relations, frontier: [{pin, text, relevance}], dropped }
 * `reader` is the request's reader (access.mjs): every relation, passage and pinned place is admitted by it, the sections
 * the user closed included; `admit`, when given, narrows further.
 * Without a reader (the signature before the read boundary: `access`, a project access object, and `admit`), one is built
 * from `access` and the sections are applied only through `admit`, as they were: test/uacmc-explore.test.mjs ("a relation
 * the reader may not be shown does not answer") holds that a lookup given no `admit` serves such a relation. The plugin
 * tool and the MCP server always pass their reader.
 */
export async function lookup(store, core, recall, { node = null, query, reader = null, access = null, admit = null, minActive = 1, limit = 8, channel = null } = {}) {
  const own = isReader(reader)
  reader = readerFor(store, { reader, access, core })
  const admits = own ? (l) => reader.pinned().admits(l) && (!admit || admit(l)) : admit ?? (() => true)
  // An active row is a cache of a check made earlier: it is served only while every pin that verified it (the user's words,
  // a tool's record) still reads back from Core as pinned. One that no longer does is retired here, not at the next
  // upkeep, and does not count toward the Fast Path.
  const relations = []
  // What this reader may be shown now (its conversations, the sections the user closed: reader.pinned().admits). A relation
  // it may not be shown cannot answer the question, so it neither counts toward the Fast Path nor stops passages being
  // searched (Codex round 28 on #101: a closed relation made the answer an empty Fast Path).
  for (const l of node ? R.active(store, node, { channel, visible: reader.session }) : []) {
    if (!admits(l)) continue
    if (R.supportIntact(store, core, l.n).intact) relations.push(l)
    else
      try {
        R.markStale(store, l.n)
      } catch {} // a read-only reader (mcp.mjs) only leaves it out
  }
  // The Fast Path holds while nothing newer was said about the node: a later statement of the user's that names it sends the
  // lookup exploring again, so a changed value is found instead of the old relation being served as current.
  // Each relation is as fresh as its own check: the oldest one decides, so checking another property of the node (its port)
  // cannot make an older relation (its GPU) look current past a correction said since (Codex round 13 on #101).
  const checked = relations.length ? Math.min(...relations.map((l) => l.checked_at ?? l.recorded_at ?? 0)) : 0
  const name = node ? node.slice(node.indexOf(":") + 1) : ""
  // ...and while what the question asks about is among what those relations say: knowing one thing about a node (its GPU)
  // does not answer another (its port), which is explored for (Codex on #101).
  if (relations.length >= minActive && !store.mentionedSince(name, checked) && covers(query, name, relations)) {
    count(store, "fast")
    return { path: "fast", relations }
  }
  count(store, "explore")
  const { results = [] } = (await recall.passages(query, { reader, limit })) ?? {}
  const frontier = []
  let dropped = 0
  for (const r of results) {
    if (!reader.session(r.chunk.session_id)) {
      dropped++
      continue
    }
    const pin = pinPassage(core, r.chunk, query)
    if (!pin || !reader.pinnable(pin)) {
      dropped++
      continue
    }
    // a place whose words are of a section closed now is not handed out (reader.place)
    const place = { pin, text: P.spanText(pin, P.read(core, pin)), relevance: r.relevance }
    if (!own || reader.place(place)) frontier.push(place)
  }
  return { path: "explore", relations, frontier, dropped }
}

/**
 * Settle what exploration found: a relation the caller read off a frontier span ({src, rel, dst, claim, terms}) is proposed,
 * backed by that span's pin and verified against it. It becomes ACTIVE only when verification passes; otherwise it stays a
 * candidate and the reason is returned. `judge` is optional (relations.verify).
 */
export async function settle(store, core, { pin, src, rel, dst, claim, terms = [], origin = "rag", judge = null, supersedes = false }) {
  const c = R.propose(store, { src, rel, dst, claim, origin })
  // When the words a relation stands on were said: the chunk index's time (the axis lookup's mentionedSince reads), else
  // Core's own message time. A relation is current as of those words, not as of when it was settled.
  const saidAt = (p) =>
    store.db.query("SELECT MAX(at) AS at FROM chunks WHERE session_id = ? AND seq = ?").get(p.session_id, p.seq)?.at ??
    (() => {
      try {
        return core.query("SELECT time_created AS t FROM session_message WHERE id = ?").get(p.message_id)?.t ?? null
      } catch {
        return null
      }
    })()
  if (c.duplicate) {
    // Seen again: it is current as of the words it was seen in, not as of now. Only a pin that reads back as pinned and
    // holds the claim's terms moves the check, and only to when those words were said: settling it again from its old
    // passage cannot cover a correction said since (Codex round 28 on #101).
    const bytes = pin ? P.read(core, pin) : null
    const text = bytes && P.verify(pin, bytes).state === "valid" ? P.spanText(pin, bytes) : null
    // ...and only words that could verify it: the user's own (typed) or a tool's record, as verify() asks. The assistant
    // saying the old value again, or speech Live heard, is no fresh check (Codex round 33 on #101).
    const verifies = pin && store.pinnable(pin.session_id, pin.seq) && R.verifies(R.get(store, c.n) ?? {}, R.pinStanding(core, pin))
    const holds = verifies && text != null && terms.length > 0 && terms.every((t) => R.hasTerm(text, t)) && !R.negated([text], terms)
    const said = holds ? saidAt(pin) : null
    if (said != null) store.db.query("UPDATE links SET checked_at = MAX(COALESCE(checked_at, 0), ?) WHERE n = ?").run(said, c.n)
    return { ...c, ...(said == null ? { reason: "seen again, but not in words that hold it newer than its check" } : {}) }
  }
  R.support(store, core, c.n, [{ pin }])
  // The caller names the words the claim stands on, and could name too few ("likes tea" under "Alice manages Bob"): what the
  // claim calls its two ends must at least be named in the message the pin is in (the sentence itself may say "it").
  const passage = P.read(core, pin)?.toString("utf8") ?? ""
  const unnamed = [src, dst].map((x) => String(x).slice(String(x).indexOf(":") + 1)).find((name) => R.hasTerm(claim, name) && !R.hasTerm(passage, name))
  if (unnamed) return { ...R.get(store, c.n), reason: `the pinned message never names ${unnamed}` }
  const v = await R.verify(store, core, c.n, { terms, judge })
  if (v.state !== "VERIFIED") return v
  const active = R.activate(store, c.n)
  // First settled from an older passage after a correction was said: fresh as of the passage, so the correction sends the
  // next lookup exploring instead of the Fast Path serving the old value (Codex round 31 on #101).
  const said = saidAt(pin)
  if (said != null && said < active.checked_at) {
    store.db.query("UPDATE links SET checked_at = ? WHERE n = ?").run(said, c.n)
    active.checked_at = said
  }
  // A relation that holds one value at a time (the caller says so): the one it replaces is superseded, never deleted.
  if (supersedes)
    for (const old of store.db.query("SELECT n FROM links WHERE src = ? AND rel = ? AND dst != ? AND state = 'ACTIVE'").all(src, rel, dst)) R.supersede(store, old.n)
  return active
}

/** How often lookups needed RAG: { fast, explore }. */
export const paths = (store) => JSON.parse(store.get("uacmc.paths") ?? "{}")

/**
 * What context_evidence hands out under the sections the user has open now. The rule is the reader's (access.mjs
 * reader.pinned(): Codex rounds 9 and 28 on #101); this name is kept for callers that hold their own `read(pin)` and the open
 * sections `allow`. The plugin tool and the read-only MCP server ask their request's reader.
 */
export const evidenceView = ({ read, allow, pinsOf }) => readerFor(null, { allowSpecial: allow ?? [] }).pinned({ read, pinsOf })
