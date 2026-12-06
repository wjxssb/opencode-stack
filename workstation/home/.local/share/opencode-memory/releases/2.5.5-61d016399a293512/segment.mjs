// Words for full-text search, Chinese and English alike. SQLite's own tokenizers cannot split Chinese (unicode61 keeps a run of
// CJK as one token; trigram matches nothing under three characters, and most Chinese words are two), so text is split here, by
// the ICU word breaker built into the runtime, and stored as words separated by spaces.

const SEGMENTER = new Intl.Segmenter("zh", { granularity: "word" })
const CJK = /[㐀-鿿豈-﫿]/
const STOP = new Set(["的", "了", "是", "在", "和", "也", "就", "都", "而", "及", "与", "着", "或", "一个", "我们", "你们", "他们", "这个", "那个",
  "the", "a", "an", "of", "to", "and", "or", "in", "on", "is", "are", "was", "be", "it", "that", "this", "for", "with", "as", "at", "by"])

// Technical terms whole as well as in parts: "llama.cpp", "sm-l320", "640x368", "v100", "rtx-5070", "c147a".
const TERM = /[a-z0-9]+(?:[._\-+/×x:#][a-z0-9]+)+/g

/** The words of a text, lower case, NFKC, without punctuation; technical terms also whole. */
export function words(text) {
  const out = []
  const clean = String(text ?? "").normalize("NFKC").toLowerCase()
  for (const term of clean.match(TERM) ?? []) if (term.length <= 40) out.push(term.replace(/[^a-z0-9]/g, "_"))
  for (const part of SEGMENTER.segment(clean)) {
    if (!part.isWordLike) continue
    const word = part.segment.trim()
    if (!word || STOP.has(word)) continue
    out.push(word)
    // A long CJK run the breaker kept whole is also given as its pairs, so a two-character query finds it.
    if (CJK.test(word) && word.length > 3) for (let i = 0; i + 2 <= word.length; i++) out.push(word.slice(i, i + 2))
  }
  return out
}

/** What is indexed for a text: its words joined by spaces. */
export const indexed = (text) => words(text).join(" ")

/** An FTS5 MATCH expression for a query: any of its words, each quoted. Empty when it has none. */
export function match(query) {
  const unique = [...new Set(words(query))].slice(0, 32)
  return unique.map((word) => `"${word.replaceAll('"', '""')}"`).join(" OR ")
}
