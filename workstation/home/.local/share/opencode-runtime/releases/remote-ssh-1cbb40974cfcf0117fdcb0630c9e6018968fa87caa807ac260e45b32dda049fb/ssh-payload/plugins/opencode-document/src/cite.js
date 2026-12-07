// document_cite (R-opt C1): verify that a quotation really occurs in a
// document, at a locator — the property Claude's citations guarantee
// (cited_text is always a real span of the source).
//
// Matching is whitespace-insensitive (extraction inserts line breaks and
// spaces arbitrarily, especially around CJK text) and NFKC/quote-folded;
// exact case is tried first, then case-insensitive. Matches are mapped back
// to the original block text so the returned span is verbatim source text.

const FOLD = new Map([
  ['“', '"'], ['”', '"'], ['„', '"'], ['″', '"'],
  ['‘', "'"], ['’', "'"], ['‚', "'"], ['′', "'"],
  ['–', '-'], ['—', '-'], ['−', '-'], ['­', ''],
]);

/**
 * Normalized text + map back to original offsets.
 * norm[i] came from original[map[i]].
 */
export function normalizeWithMap(text, { caseInsensitive = false } = {}) {
  const src = String(text ?? '');
  let norm = '';
  const map = [];
  for (let i = 0; i < src.length;) {
    const cp = src.codePointAt(i);
    const ch = String.fromCodePoint(cp);
    const width = ch.length;
    if (/\s/u.test(ch)) { i += width; continue; }
    let n = FOLD.has(ch) ? FOLD.get(ch) : ch.normalize('NFKC');
    if (caseInsensitive) n = n.toLowerCase();
    for (const c of n) {
      if (/\s/u.test(c)) continue;
      norm += c;
      for (let k = 0; k < c.length; k++) map.push(i);
    }
    i += width;
  }
  return { norm, map };
}

export function normalizeQuote(quote, opts) {
  return normalizeWithMap(quote, opts).norm;
}

/** Find `quote` in `text`; returns {start, end, caseInsensitive} (original offsets) or null. */
export function findQuote(text, quote) {
  for (const caseInsensitive of [false, true]) {
    const q = normalizeQuote(quote, { caseInsensitive });
    if (!q) return null;
    const { norm, map } = normalizeWithMap(text, { caseInsensitive });
    const at = norm.indexOf(q);
    if (at >= 0) {
      const start = map[at];
      const lastSrc = map[at + q.length - 1];
      // extend to the end of the last source code point
      const end = lastSrc + String.fromCodePoint(String(text).codePointAt(lastSrc)).length;
      return { start, end, caseInsensitive };
    }
  }
  return null;
}

function bigrams(s) {
  const out = new Set();
  const chars = [...s];
  for (let i = 0; i + 1 < chars.length; i++) out.add(chars[i] + chars[i + 1]);
  if (chars.length === 1) out.add(chars[0]);
  return out;
}

/** Fraction of the quote's character bigrams present in `text` (0..1). */
export function coverage(text, quote) {
  const q = bigrams(normalizeQuote(quote, { caseInsensitive: true }));
  if (!q.size) return 0;
  const t = bigrams(normalizeWithMap(text, { caseInsensitive: true }).norm);
  let n = 0;
  for (const g of q) if (t.has(g)) n++;
  return n / q.size;
}

// docx blocks with tracked changes carry `<del …>old</del><ins …>new</ins>`
// (ooxml.js): a quote may come from the accepted text (what Word shows
// with changes accepted) or the original text (changes rejected)
const INS = /<ins\b[^>]*>([\s\S]*?)<\/ins>/g;
const DEL = /<del\b[^>]*>([\s\S]*?)<\/del>/g;
export function revisionViews(text) {
  const t = String(text ?? '');
  if (!/<(ins|del)\b/.test(t)) return [[null, t]];
  return [
    [null, t],
    ['accepted', t.replace(DEL, '').replace(INS, '$1')],
    ['original', t.replace(INS, '').replace(DEL, '$1')],
  ];
}

/**
 * Search order: the locator's block, its page, then the whole document.
 * @param {Array<{page, block, locator, text}>} units  (document order)
 * @param {{page?:number, block?:number}|null} at
 */
export function locateQuote(units, quote, at = null) {
  const order = [];
  const seen = new Set();
  const push = (u, scope) => { if (!seen.has(u)) { seen.add(u); order.push([u, scope]); } };
  if (at?.page != null) {
    if (at.block != null) for (const u of units) if (u.page === at.page && u.block === at.block) push(u, 'locator');
    for (const u of units) if (u.page === at.page) push(u, 'same_page');
  }
  for (const u of units) push(u, at?.page != null ? 'elsewhere' : 'document');
  for (const [u, scope] of order) {
    for (const [view, text] of revisionViews(u.text)) {
      const m = findQuote(text, quote);
      if (m) return { found: true, scope, unit: u, ...m, span: text.slice(m.start, m.end), ...(view ? { revision_view: view } : {}) };
    }
  }
  // cross-block quotes: try the concatenation of consecutive units on a page
  for (let i = 0; i + 1 < units.length; i++) {
    const a = units[i];
    const b = units[i + 1];
    if (a.page !== b.page) continue;
    const joined = `${a.text}\n${b.text}`;
    const m = findQuote(joined, quote);
    if (m && m.start < a.text.length && m.end > a.text.length) {
      return { found: true, scope: 'spans_blocks', unit: a, next_unit: b, ...m, span: joined.slice(m.start, m.end) };
    }
  }
  let best = null;
  for (const u of units) {
    const c = coverage(u.text, quote);
    if (!best || c > best.coverage) best = { unit: u, coverage: c };
  }
  return { found: false, closest: best && best.coverage > 0 ? best : null };
}

export function excerpt(text, start, end, context = 80) {
  const s = Math.max(0, start - context);
  const e = Math.min(text.length, end + context);
  return (s > 0 ? '…' : '') + text.slice(s, e).replace(/\s+/g, ' ') + (e < text.length ? '…' : '');
}
