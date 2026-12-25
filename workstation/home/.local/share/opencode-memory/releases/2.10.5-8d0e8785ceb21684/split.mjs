// The user's words read by clause, value and word: what Core's withdrawals of a passage, the catch-up and the purge tell a
// message's parts by. One memory is never taken apart here: a memory goes whole (the user's decision of 2026-12-16, after
// reviews 170a to 175a found that no rule of words shows a kept part still says something by itself).

// Core marks where a retraction starts, without an end marker. A reader can
// show the history as marked. A writer can only attribute the prefix before
// that point. A later turn (including an explicit restatement) is independent.
export const RETRACTED = "[retracted by the user, not evidence:]"
export function learningText(text) {
  const start = typeof text === "string" ? text.indexOf(RETRACTED) : -1
  return start < 0 ? text : text.slice(0, start)
}

const STOP = new Set("the and for with that this from its his her our your their was were are has have had not but you use uses using user remember please also is in on at of to it as by an be my we".split(" "))
const norm = (t) => String(t ?? "").normalize("NFKC").toLowerCase()
/** Text as it was put, canonically the same: how a value is read (162a 1). */
const exactly = (t) => String(t ?? "").normalize("NFC")
// Words of every script (148a 2: "у меня рак" had none, and a clause with no words was taken to stay): a script written with
// spaces by its runs of letters, marks and digits; one written without (Han, kana, Thai, Lao, Khmer, Myanmar) by runs, read by
// pairs of characters.
const UNSP = "\\p{Script=Han}\\p{Script=Hiragana}\\p{Script=Katakana}\\p{Script=Thai}\\p{Script=Lao}\\p{Script=Khmer}\\p{Script=Myanmar}"
const SPACED = `(?:(?![${UNSP}])[\\p{L}\\p{N}])`, SPACED_IN = `(?:(?![${UNSP}])[\\p{L}\\p{M}\\p{N}._:@/'-])`, SPACED_END = `(?:(?![${UNSP}])[\\p{L}\\p{M}\\p{N}])`
const WORD = new RegExp(`[${UNSP}]+|${SPACED}(?:${SPACED_IN}*${SPACED_END})?`, "gu")
const UNSPACED_RUN = new RegExp(`^[${UNSP}]`, "u")
/** What a text says: its exact values (a token with a digit of any script: 149a 3), and its words (pairs of characters of a
 * script without spaces); `exact`, its words as they are, unstemmed ("Mars" is not "Mar": 149a 2). */
function units(text) {
  const values = new Set(), words = new Set(), exact = new Set()
  for (const [w] of norm(text).matchAll(WORD)) {
    if (UNSPACED_RUN.test(w)) {
      // pairs of whole characters, not of code units (152a 3: "𠀀" and "𠀁" share a half)
      const cs = Array.from(w)
      for (let i = 0; i < Math.max(1, cs.length - 1); i++) words.add(cs.slice(i, i + 2).join("")), exact.add(cs.slice(i, i + 2).join(""))
    }
    else if (/\p{Nd}/u.test(w)) continue
    else if (w.length > 1 && !STOP.has(w)) words.add(w.length > 3 ? w.replace(/(?:'s|s)$/, "") : w), exact.add(w)
  }
  // a value as it was put (NFC only): its case and its compatibility forms are part of it (162a 1: "ｆ1" is not "f1", "A1" not "a1")
  for (const [w] of exactly(text).matchAll(WORD)) if (!UNSPACED_RUN.test(w) && /\p{Nd}/u.test(w)) values.add(w)
  return { values, words, exact }
}
/** The exact values of a text, by the one classification (Store's value decisions too). */
export const valuesOf = (text) => units(text).values
/** The shape of a slot key (section.key, value.name@qualifier): the one definition, used where slots are made and read. */
export const slotShaped = (s) => typeof s === "string" && (/^[a-z]+(?:\.[a-z0-9_]+){1,3}$/.test(s) || /^value\.[\p{L}\p{N}_]{2,24}(?:@[\p{L}\p{N}]{1,40})?$/u.test(s))
// Keep chooses the parts that stay in their own words; it does not rewrite them (153a 1 to 159a 2).
/** Whether a piece of keep is `part` as it is: the same text (clauseKey: its signs, digits, case and every word, 158a 3: "-42" is
 *  not "42"; 159a 2: "A" may be a password, not an article), the stop that ends it aside, nothing more (157a 2). */
// nothing at its end is set aside: "red?" may be a password (163a 3); a sentence's own stop is already off the piece (clauses)
const asIs = (t) => clauseKey(t)
const saysAll = (part, kept) => asIs(part).length > 0 && asIs(part) === asIs(kept)
const share = (a, b) => (a.size ? [...a].filter((x) => b.has(x)).length / a.size : 0)

const BREAK = /[.!?](?=\s|$)|[。！？；;,，、\n]|\s(?:and|but|while|plus)\s|(?:以及|并且|而且|还有)/giu
/** A "?" or "!" (or "？", "！") that ends a sentence is part of its clause: it may be a value's last character ("My password is
 *  red?"), and two clauses that differ by it are two (165a 2, 4). A "." or "。" is the sentence's stop. */
const KEEPS = /^[!?！？]$/u
/** The clauses of a text as [start, end), without the marks between them (a "?" or "!" that ends one is in it). */
export function clauses(text) {
  const out = []
  const push = (a, b) => {
    while (a < b && /\s/.test(text[a])) a++
    while (b > a && /\s/.test(text[b - 1])) b--
    if (b > a) out.push({ start: a, end: b })
  }
  let from = 0
  for (const m of text.matchAll(BREAK)) push(from, KEEPS.test(m[0]) ? m.index + 1 : m.index), (from = m.index + m[0].length)
  push(from, text.length)
  return out
}

// Evidence is also a future withdrawal boundary. Distinct values in separate
// clauses need distinct quotes. Do not guess a narrower quote or rewrite text.
// Repeated assertions of the same values and a single range stay one unit.
export function separateValues(text) {
  if (typeof text !== "string" || !/\p{Nd}/u.test(text)) return false
  let first
  for (const { start, end } of clauses(text)) {
    const values = valuesOf(text.slice(start, end))
    if (!values.size) continue
    if (!first) first = values
    else if (first.size !== values.size || [...values].some((v) => !first.has(v))) return true
  }
  return false
}

// A conclusion and the approval immediately following it form one decision.
// This covers the derived text only. Every source quote still has to pass
// separately, both at extraction and when a withdrawal is planned.
export function ratifiedPair(kind, provenance, evidence) {
  if (kind !== "decision" || provenance !== "user_ratified" || evidence?.length !== 2) return false
  const proposal = evidence.find((e) => e.role === "assistant")
  const reply = evidence.find((e) => e.role === "user")
  return !!proposal && !!reply && proposal.session_id === reply.session_id &&
    Number.isInteger(proposal.seq) && Number.isInteger(reply.seq) && proposal.seq < reply.seq
}

/** Runs of neighbouring clauses that say the same part, each a stretch of the text as written. */
export function runs(text, labelled) {
  const out = []
  let last = null
  for (const c of labelled) {
    if (c.as === null) last = null
    else if (last && last.as === c.as) last.end = c.end
    else out.push((last = { as: c.as, start: c.start, end: c.end }))
  }
  return out.map((r) => ({ ...r, text: text.slice(r.start, r.end) }))
}

/**
 * Whether a text holds a value as a value of its own: not inside a longer one (42 is not in 142 or 42a); a slot's parts are
 * divided by dots, so value.port.42 holds 42. However short the value is.
 */
/**
 * Whether `text` names `name` as a name by itself: bounded by what is not a letter or digit on each side, where words are spaced;
 * in scripts written without spaces (Chinese, Japanese, Thai, ...), wherever it stands. Never a part of a longer word ("name" in
 * "named": 105a 5); any length, one character too ("Q", "猫", "🐈": 105a 1, 2).
 */
export function namesIn(text, name, { exact = false } = {}) {
  // `exact`: the name as it was put (case and compatibility forms kept), where a likeness would keep what goes (163a 2: "turkey"
  // is not "Turkey")
  const f = exact ? exactly : norm
  const v = f(String(name ?? "")).trim(), t = f(String(text ?? ""))
  if (!v) return false
  // An occurrence is the name only where it begins and ends at grapheme boundaries of the text (Unicode's own segmentation: a
  // combining mark, a joined emoji, a flag's pair of regional indicators are one grapheme with what they join: 107a 2, 108a 4,
  // 109a 2), and, between two characters of a script written with spaces, at a word boundary ("name" in "named": 105a 5); beside
  // a script written without spaces or a symbol it needs none ("猫の名前はQ", "我的🐈很可爱": 106a 1, 5).
  const UNSPACED = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Thai}\p{Script=Lao}\p{Script=Khmer}\p{Script=Myanmar}]/u
  const wordy = (ch) => !!ch && /[\p{L}\p{N}]/u.test(ch) && !UNSPACED.test(ch)
  const edges = new Set([t.length])
  for (const g of GRAPHEMES.segment(t)) edges.add(g.index)
  const chars = [...v], first = chars[0], last = chars.at(-1)
  for (let i = t.indexOf(v); i >= 0; i = t.indexOf(v, i + 1)) {
    if (!edges.has(i) || !edges.has(i + v.length)) continue
    const before = [...t.slice(0, i)].at(-1), after = [...t.slice(i + v.length)][0]
    if (wordy(first) && wordy(before)) continue
    if (wordy(last) && wordy(after)) continue
    return true
  }
  return false
}
const GRAPHEMES = new Intl.Segmenter("und", { granularity: "grapheme" })

export function holdsValue(text, value) {
  const t = exactly(text), v = exactly(value)
  if (!v) return false
  // a value's edge, as the tokenizer reads one: a letter or digit of a script written with spaces continues it; a character of a
  // script written without spaces does not ("猫٤٢" holds "٤٢", as it is read: 150a 2)
  const inner = new RegExp(`(?![${UNSP}])[\\p{L}\\p{M}\\p{N}]`, "u")
  // whole characters at each edge, not halves of a pair of code units (151a 2: "server42𐐀")
  const before = (i) => (i <= 0 ? "" : /[\udc00-\udfff]/.test(t[i - 1]) && i >= 2 ? t.slice(i - 2, i) : t[i - 1])
  const after = (i) => (i >= t.length ? "" : String.fromCodePoint(t.codePointAt(i)))
  // an identifier's joiners (. _ : @ / ' -) between letters or digits continue it, as the tokenizer reads one: "server42-prod" is
  // not "server42" (152a 2)
  const joiner = /^[._:@/'-]$/
  const continues = (c, next) => inner.test(c) || (joiner.test(c) && inner.test(next))
  for (let i = t.indexOf(v); i >= 0; i = t.indexOf(v, i + 1)) {
    const b = before(i), a = after(i + v.length)
    if (!continues(b, before(i - b.length)) && !continues(a, after(i + v.length + a.length))) return true
  }
  return false
}

/**
 * The words of a text that may be told again by themselves: each run of letters and digits (a value with its dashes and dots), of
 * two characters or more, lower case; Chinese by pairs. Kept only as keyed digests (withdraw.mjs).
 */
export function tokens(text) {
  const t = norm(String(text ?? ""))
  const out = new Set((t.match(/[\p{L}\p{N}][\p{L}\p{N}_.-]*[\p{L}\p{N}]|[\p{N}]/gu) ?? []).filter((w) => !/[\u3400-\u9fff]/u.test(w)))
  for (const run of t.match(/[\u3400-\u9fff]+/gu) ?? []) for (let i = 0; i + 2 <= run.length; i++) out.add(run.slice(i, i + 2))
  return out
}

/** Whether the tokens of a piece of text (no spaces in it) are all of it: one token, every character of it kept ("Project🐈",
 * "عليّ" with its mark, "Q" are not: the tokenizer drops what makes them themselves; a run of Chinese characters is not either).
 * A piece that is not must be named whole (namesIn) to be said (110a 1, 111a 1). */
export function tokensWhole(piece) {
  const t = norm(String(piece ?? ""))
  // a run of Chinese characters never is: its pairs may each be said apart, never the run (111a 1: "北京", "京大", "大学" are no
  // "北京大学")
  return /^(?:[\p{L}\p{N}][\p{L}\p{N}_.-]*[\p{L}\p{N}]|\p{N})$/u.test(t) && !/[\u3400-\u9fff]/u.test(t) && tokens(t).has(t)
}

// The very clause, whatever spacing it was put down with, its word boundaries kept: "red wine" is not "Redwine" (146a 1),
// "O'Neil" is not "Oneil" (147a 1). The one identity of a clause wherever one is taken for the very one: here, and Store's place
// marks, excerpts and departing quotes (147a 2).
const UNSPACED = "\\u3040-\\u30ff\\u3400-\\u9fff\\uac00-\\ud7af\\uf900-\\ufaff"
// A space says nothing only between two characters of a script written without spaces; anywhere else it may be part of what is
// said ("A + B" is not "A+B", 160a 2; "A : B" is not "A: B", 161a 1), and it stays, one for a run. Spacing that differs is a
// different clause: what is not the very clause is refused or not located, never taken for it.
const LONE = new RegExp(`(?<=[${UNSPACED}])\\s+(?=[${UNSPACED}])`, "gu")
// Letter case stays: "Turkey" is not "turkey" (148a 1); the very clause is the user's own words as they were put.
// The very clause is the text as it was put, canonically the same (NFC: one character composed or not); no mark, quote or
// compatibility form is folded away, since any may be part of what is said (162a 1: A"B is not AB). Only spacing is folded.
export const clauseKey = (text) => String(text ?? "").normalize("NFC").replace(/\s+/g, " ").trim().replace(LONE, "")

/** Each place of `words` in `text`, widened to the clauses it stands in (what Core is sent for a stretch: withdraw.mjs quoted). */
export function stretchPlaces(text, words) {
  const out = [], all = clauses(text)
  for (let i = words ? text.indexOf(words) : -1; i >= 0; i = text.indexOf(words, i + 1)) {
    const within = all.filter((c) => c.start < i + words.length && i < c.end)
    const from = Math.min(i, ...within.map((c) => c.start)), to = Math.max(i + words.length, ...within.map((c) => c.end))
    if (!out.some((p) => p[0] === from && p[1] === to)) out.push([from, to])
  }
  return out.map(([a, b]) => text.slice(a, b))
}

/**
 * A quote as it is found again in what the user said: a run of spaces one space, quotation marks alike. Its case, its words and
 * its characters are its own: "Turkey" is not "turkey", nor "red wine" "redwine" (182a 2), nor "ｆ1" "f1" (190a 1: width is
 * folded only to find a model's quote in its message the first time, extract.mjs exactly). Quotes are kept as the words of
 * their message (extract.mjs exactly), so this finds the very words, and those said again with other spacing or marks (182a 1).
 * `at[i]` is the [start, end) in the text the key's i-th character comes from.
 */
export function quoteKey(text) {
  const s = String(text ?? "")
  let key = ""
  const at = []
  for (let i = 0; i < s.length; ) {
    const n = s.codePointAt(i) > 0xffff ? 2 : 1
    let c = s.slice(i, i + n)
    if (/^[\s　]+$/u.test(c)) {
      let j = i + n
      while (j < s.length && /[\s　]/u.test(s[j])) j++
      if (key && j < s.length) { key += " "; at.push([i, j]) }
      i = j
      continue
    }
    c = c.replace(/[“”"「」『』]/g, '"').replace(/[‘’'`]/g, "'")
    for (let k = 0; k < c.length; k++) at.push([i, i + n])
    key += c
    i += n
  }
  return { key, at }
}

const WORDCHAR = /^[\p{L}\p{N}\p{M}_]$/u
const MARK = /^\p{M}$/u
const UNSPACEDCHAR = /^[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]$/u
/** The whole character (code point) ending just before `i`, and the one beginning at `i`. */
const before = (t, i) => (i <= 0 ? "" : i >= 2 && /[\udc00-\udfff]/.test(t[i - 1]) && /[\ud800-\udbff]/.test(t[i - 2]) ? t.slice(i - 2, i) : t[i - 1])
const at = (t, i) => (i >= t.length ? "" : String.fromCodePoint(t.codePointAt(i)))
// a combining mark after a letter is of its word ("cafe" + ◌́); a mark is never where a word may end or begin (184a 3)
const inWord = (a, b) => !!a && !!b && WORDCHAR.test(a) && (WORDCHAR.test(b) && !UNSPACEDCHAR.test(a) && !UNSPACEDCHAR.test(b) || MARK.test(b))
/** Whether text[start, end) is whole words: it neither begins nor ends inside a word of a spaced script ("red car" is not in
 *  "red carpet"; 183a 2), by whole characters and their marks (184a 3). Chinese and Japanese have no spaces to tell words by:
 *  there any place stands. */
export const whole = (text, start, end) => !inWord(before(text, start), at(text, start)) && !inWord(before(text, end), at(text, end))
