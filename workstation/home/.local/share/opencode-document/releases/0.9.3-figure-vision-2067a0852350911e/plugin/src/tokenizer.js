// Token counting for output budgets — a plain-JS port of the OpenCode
// runtime's own counters (cache48 source, packages/core/src/tokenizer/
// {bpe,weighted}.ts, ~/acp-raw-recall-wt @ a330eab9), so the plugin and the
// runtime count the same text the same way:
//
//   - a model listed in a `tokenizer.families` entry of opencode.jsonc counts
//     with that family's offline tokenizer.json (exact, sha256-checked)
//   - every other model uses the language-class weighted estimate, scaled by
//     1/VALIDATED_FLOOR so an uncalibrated estimate never under-counts the
//     worst case measured in validation
//
// No fixed bytes-per-token ratio enters a budget (see docs/ARCHITECTURE-v2.md).

// ---------------------------------------------------------------------------
// byte-level BPE (Hugging Face tokenizer.json) — counts, does not return ids
// ---------------------------------------------------------------------------

export class Unsupported extends Error {}

const WORD_CACHE = 200_000;

const BYTE_TO_UNICODE = (() => {
  const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => from + i);
  const printable = [...range(33, 126), ...range(161, 172), ...range(174, 255)];
  const table = [];
  let extra = 0;
  for (let byte = 0; byte < 256; byte++) table[byte] = String.fromCodePoint(printable.includes(byte) ? byte : 256 + extra++);
  return table;
})();

export function loadBpe(source) {
  const root = object(source, 'tokenizer.json');
  const model = object(root.model, 'model');
  if (model.type !== 'BPE') throw new Unsupported(`model.type ${String(model.type)}`);
  if (model.byte_fallback === true) throw new Unsupported('byte_fallback');
  if (model.dropout !== null && model.dropout !== undefined) throw new Unsupported('dropout');
  if (model.continuing_subword_prefix || model.end_of_word_suffix) throw new Unsupported('subword affixes');
  const vocab = new Set(Object.keys(object(model.vocab, 'model.vocab')));
  if (!Array.isArray(model.merges)) throw new Unsupported('model.merges');
  const ranks = new Map();
  model.merges.forEach((m, rank) => {
    const pair = typeof m === 'string' ? m : Array.isArray(m) ? m.join(' ') : undefined;
    if (pair === undefined) throw new Unsupported('merge entry');
    if (!ranks.has(pair)) ranks.set(pair, rank);
  });
  const ignoreMerges = model.ignore_merges === true;
  const normalize = normalizer(root.normalizer);
  const splits = preTokenizers(root.pre_tokenizer);
  const added = addedTokens(root.added_tokens);
  const cache = new Map();
  const word = (piece) => {
    const symbols = Array.from(Buffer.from(piece, 'utf8'), (b) => BYTE_TO_UNICODE[b]);
    const key = symbols.join('');
    const hit = cache.get(key);
    if (hit !== undefined) return hit;
    const n = ignoreMerges && vocab.has(key) ? 1 : merge(symbols, ranks);
    if (cache.size >= WORD_CACHE) cache.clear();
    cache.set(key, n);
    return n;
  };
  const segment = (text) => {
    let pieces = [normalize(text)];
    for (const re of splits) pieces = pieces.flatMap((p) => isolate(p, re));
    return pieces.reduce((sum, p) => sum + word(p), 0);
  };
  return {
    count(text) {
      if (!text) return 0;
      if (!added) return segment(text);
      let total = 0;
      let last = 0;
      for (const m of text.matchAll(added)) {
        total += segment(text.slice(last, m.index)) + 1;
        last = m.index + m[0].length;
      }
      return total + segment(text.slice(last));
    },
  };
}

// lowest rank first, leftmost among equal ranks (HF merge order)
function merge(symbols, ranks) {
  if (symbols.length < 2) return symbols.length;
  const next = symbols.map((_, i) => i + 1);
  const prev = symbols.map((_, i) => i - 1);
  const heap = new Heap();
  const push = (left) => {
    const right = next[left];
    if (right >= symbols.length) return;
    const rank = ranks.get(symbols[left] + ' ' + symbols[right]);
    if (rank !== undefined) heap.push(rank, left, symbols[left], symbols[right]);
  };
  for (let i = 0; i < symbols.length - 1; i++) push(i);
  let count = symbols.length;
  while (heap.size) {
    const top = heap.pop();
    const right = next[top.left];
    if (right >= symbols.length || symbols[top.left] !== top.a || symbols[right] !== top.b) continue;
    symbols[top.left] = top.a + top.b;
    symbols[right] = '';
    next[top.left] = next[right];
    if (next[right] < symbols.length) prev[next[right]] = top.left;
    count--;
    if (prev[top.left] >= 0) push(prev[top.left]);
    push(top.left);
  }
  return count;
}

const before = (a, b) => a.rank < b.rank || (a.rank === b.rank && a.left < b.left);

class Heap {
  constructor() { this.items = []; }
  get size() { return this.items.length; }
  push(rank, left, a, b) {
    const items = this.items;
    items.push({ rank, left, a, b });
    let i = items.length - 1;
    while (i > 0) {
      const parent = (i - 1) >> 1;
      if (!before(items[i], items[parent])) break;
      [items[i], items[parent]] = [items[parent], items[i]];
      i = parent;
    }
  }
  pop() {
    const items = this.items;
    const top = items[0];
    const last = items.pop();
    if (items.length) {
      items[0] = last;
      let i = 0;
      for (;;) {
        const l = i * 2 + 1;
        const r = l + 1;
        let best = i;
        if (l < items.length && before(items[l], items[best])) best = l;
        if (r < items.length && before(items[r], items[best])) best = r;
        if (best === i) break;
        [items[i], items[best]] = [items[best], items[i]];
        i = best;
      }
    }
    return top;
  }
}

function isolate(piece, re) {
  const pieces = [];
  let last = 0;
  re.lastIndex = 0;
  for (let m = re.exec(piece); m; m = re.exec(piece)) {
    if (m[0].length === 0) { re.lastIndex++; continue; }
    if (m.index > last) pieces.push(piece.slice(last, m.index));
    pieces.push(m[0]);
    last = m.index + m[0].length;
  }
  if (last < piece.length) pieces.push(piece.slice(last));
  return pieces;
}

function normalizer(value) {
  if (value === null || value === undefined) return (t) => t;
  const node = object(value, 'normalizer');
  if (node.type === 'NFC' || node.type === 'NFKC') return (t) => t.normalize(node.type);
  if (node.type === 'Sequence' && Array.isArray(node.normalizers)) {
    const steps = node.normalizers.map(normalizer);
    return (t) => steps.reduce((v, step) => step(v), t);
  }
  throw new Unsupported(`normalizer ${String(node.type)}`);
}

function preTokenizers(value) {
  const node = object(value, 'pre_tokenizer');
  const steps = node.type === 'Sequence' && Array.isArray(node.pretokenizers)
    ? node.pretokenizers.map((s) => object(s, 'pre_tokenizer')) : [node];
  const last = steps.at(-1);
  if (last?.type !== 'ByteLevel' || last.use_regex === true || last.add_prefix_space === true) {
    throw new Unsupported('pre_tokenizer must end with ByteLevel(use_regex=false, add_prefix_space=false)');
  }
  return steps.slice(0, -1).map((step) => {
    const pattern = object(step.pattern, 'Split.pattern');
    if (step.type !== 'Split' || step.behavior !== 'Isolated' || step.invert === true || typeof pattern.Regex !== 'string') {
      throw new Unsupported(`pre_tokenizer ${String(step.type)}/${String(step.behavior)}`);
    }
    return new RegExp(portable(pattern.Regex), 'gu');
  });
}

// Rust regex -> portable JS `u` regex (\s/\S as Unicode White_Space,
// (?i:...) groups as explicit letter classes)
export function portable(pattern) {
  let out = '';
  let insensitive = 0;
  let depth = 0;
  const stack = [];
  let klass = false;
  for (let i = 0; i < pattern.length; i++) {
    const ch = pattern[i];
    if (ch === '\\') {
      const esc = pattern[i + 1];
      i++;
      if (esc === 's') out += '\\p{White_Space}';
      else if (esc === 'S') out += '\\P{White_Space}';
      else out += '\\' + esc;
      continue;
    }
    if (klass) { if (ch === ']') klass = false; out += ch; continue; }
    if (ch === '[') { klass = true; out += ch; continue; }
    if (pattern.startsWith('(?i:', i)) { stack.push(true); insensitive++; depth++; out += '(?:'; i += 3; continue; }
    if (ch === '(') { stack.push(false); depth++; out += ch; continue; }
    if (ch === ')') { if (stack.pop()) insensitive--; depth--; out += ch; continue; }
    const lo = ch.toLowerCase();
    const up = ch.toUpperCase();
    out += insensitive > 0 && lo !== up ? `[${lo}${up}]` : ch;
  }
  if (depth !== 0) throw new Unsupported('unbalanced pre-tokenizer regex');
  return out;
}

function addedTokens(value) {
  if (!Array.isArray(value) || value.length === 0) return undefined;
  const contents = value.map((t) => object(t, 'added_token')).map((t) => {
    if (t.lstrip === true || t.rstrip === true || t.single_word === true) throw new Unsupported('added token strip/single_word');
    if (typeof t.content !== 'string' || !t.content.length) throw new Unsupported('added token content');
    return t.content;
  }).sort((a, b) => b.length - a.length);
  return new RegExp(contents.map((c) => c.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|'), 'gu');
}

function object(value, name) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Unsupported(`${name} is not an object`);
  return value;
}

// ---------------------------------------------------------------------------
// language-class weighted estimate (runtime weighted.ts; weights fitted
// 2026-09-24 against exact Qwen3.8 / GLM-5.3 / DeepSeek-V4 counts over 15,185
// live session texts; whole-session ratio 0.878-1.524 of exact)
// ---------------------------------------------------------------------------

export const WEIGHTS = {
  space: 0.01, newline: 0.59, whitespaceRun: 0.367, asciiLetter: 0.191, digit: 1.305,
  asciiPunctuation: 0.703, han: 0.731, kanaHangul: 1, otherLetter: 0.426, other: 0.851,
  alphanumericSwitch: 0.196,
};
export const VALIDATED_FLOOR = 0.878;

const LETTER = /[\p{L}\p{M}\p{N}]/u;
const SPACE = /\p{White_Space}/u;

export function weightedCount(text) {
  let total = 0;
  let prevSpace = false;
  let prevAlnum = 0;
  for (const ch of String(text ?? '')) {
    const code = ch.codePointAt(0);
    const space = code === 10 || code === 13 || SPACE.test(ch);
    if (space && !prevSpace) total += WEIGHTS.whitespaceRun;
    prevSpace = space;
    const alnum = code >= 97 && code <= 122 ? 1 : code >= 65 && code <= 90 ? 2 : code >= 48 && code <= 57 ? 3 : 0;
    if (alnum && prevAlnum && alnum !== prevAlnum) total += WEIGHTS.alphanumericSwitch;
    prevAlnum = alnum;
    total += weight(ch, code, space);
  }
  return Math.ceil(total);
}

function weight(ch, code, space) {
  if (code === 10 || code === 13) return WEIGHTS.newline;
  if (space) return WEIGHTS.space;
  if (code < 128) {
    if ((code >= 97 && code <= 122) || (code >= 65 && code <= 90)) return WEIGHTS.asciiLetter;
    if (code >= 48 && code <= 57) return WEIGHTS.digit;
    return WEIGHTS.asciiPunctuation;
  }
  if ((code >= 0x3400 && code <= 0x9fff) || (code >= 0xf900 && code <= 0xfaff) || (code >= 0x20000 && code <= 0x3ffff)
    || (code >= 0x3000 && code <= 0x303f) || (code >= 0xff00 && code <= 0xffef)) return WEIGHTS.han;
  if ((code >= 0x3040 && code <= 0x30ff) || (code >= 0xac00 && code <= 0xd7af) || (code >= 0x1100 && code <= 0x11ff)) return WEIGHTS.kanaHangul;
  return LETTER.test(ch) ? WEIGHTS.otherLetter : WEIGHTS.other;
}
