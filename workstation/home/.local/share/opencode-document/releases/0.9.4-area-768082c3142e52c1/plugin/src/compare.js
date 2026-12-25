// document_compare (v3): what changed between two versions of a document —
// any formats the pipeline reads (docx vs docx, PDF vs PDF, docx vs the PDF
// it was exported to …). Claude has no document diff; this one works on the
// parsed blocks, so every change carries a locator on each side.
//
// Blocks are compared on whitespace-normalised text with a Myers diff; a
// deletion next to an insertion is reported as a modification when the two
// blocks share most of their characters, with a word/character-level inline
// diff. Layout-only differences (line breaks, spacing) are not changes.

const norm = (s) => String(s ?? '').replace(/[  　]/g, ' ').replace(/\s+/g, ' ').trim();

/** Myers O(ND) diff over arrays of strings -> [{op: '='|'-'|'+', a?, b?}] */
export function diffSeq(a, b, { maxD = 4000 } = {}) {
  // common prefix/suffix first: versions of one document mostly agree
  let pre = 0;
  while (pre < a.length && pre < b.length && a[pre] === b[pre]) pre++;
  let suf = 0;
  while (suf < a.length - pre && suf < b.length - pre && a[a.length - 1 - suf] === b[b.length - 1 - suf]) suf++;
  if (pre || suf) {
    const mid = diffSeq(a.slice(pre, a.length - suf), b.slice(pre, b.length - suf), { maxD });
    return [
      ...Array.from({ length: pre }, (_, i) => ({ op: '=', a: i, b: i })),
      ...mid.map((o) => ({ op: o.op, ...(o.a != null ? { a: o.a + pre } : {}), ...(o.b != null ? { b: o.b + pre } : {}) })),
      ...Array.from({ length: suf }, (_, i) => ({ op: '=', a: a.length - suf + i, b: b.length - suf + i })),
    ];
  }
  const n = a.length;
  const m = b.length;
  const max = Math.min(n + m, maxD);
  const v = new Map([[1, 0]]);
  const trace = [];
  for (let d = 0; d <= max; d++) {
    trace.push(new Map(v));
    for (let k = -d; k <= d; k += 2) {
      let x = (k === -d || (k !== d && (v.get(k - 1) ?? -1) < (v.get(k + 1) ?? -1))) ? v.get(k + 1) ?? 0 : (v.get(k - 1) ?? 0) + 1;
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) { x++; y++; }
      v.set(k, x);
      if (x >= n && y >= m) return backtrack(trace, a, b, d);
    }
  }
  const e = new Error(`more than ${maxD} differing blocks — compare page ranges instead`);
  e.code = 'TOO_MANY_CHANGES';
  throw e;
}

function backtrack(trace, a, b, dEnd) {
  const ops = [];
  let x = a.length;
  let y = b.length;
  for (let d = dEnd; d > 0; d--) {
    const v = trace[d];
    const k = x - y;
    const prevK = (k === -d || (k !== d && (v.get(k - 1) ?? -1) < (v.get(k + 1) ?? -1))) ? k + 1 : k - 1;
    const prevX = v.get(prevK) ?? 0;
    const prevY = prevX - prevK;
    while (x > prevX && y > prevY) { ops.push({ op: '=', a: x - 1, b: y - 1 }); x--; y--; }
    if (x === prevX) ops.push({ op: '+', b: y - 1 }); else ops.push({ op: '-', a: x - 1 });
    x = prevX; y = prevY;
  }
  while (x > 0 && y > 0) { ops.push({ op: '=', a: x - 1, b: y - 1 }); x--; y--; }
  return ops.reverse();
}

// tokens for the inline diff: CJK characters one by one, other text by word
const tokens = (s) => s.match(/[⺀-鿿가-힯＀-￯]|[^\s⺀-鿿가-힯＀-￯]+|\s+/g) ?? [];

/** Inline diff of two texts: "keep [-old-]{+new+} keep". */
export function inlineDiff(x, y) {
  const a = tokens(x);
  const b = tokens(y);
  if (a.length * b.length > 4_000_000) return `[-${x}-]{+${y}+}`;
  const ops = diffSeq(a, b);
  let out = '';
  let del = '';
  let ins = '';
  const flush = () => { if (del) out += `[-${del}-]`; if (ins) out += `{+${ins}+}`; del = ''; ins = ''; };
  for (const o of ops) {
    if (o.op === '=') { flush(); out += a[o.a]; } else if (o.op === '-') del += a[o.a]; else ins += b[o.b];
  }
  flush();
  return out;
}

function similarity(x, y) {
  const a = tokens(x).filter((t) => t.trim());
  const b = tokens(y).filter((t) => t.trim());
  if (!a.length || !b.length) return 0;
  if (a.length * b.length > 4_000_000) return 0;
  const same = diffSeq(a, b).filter((o) => o.op === '=').length;
  return (2 * same) / (a.length + b.length);
}

// "modified" when at least half of the tokens survive (Dice coefficient of
// the token sequences ≥ 0.5); below that the pair reads as a replacement
const MODIFIED_MIN_SIMILARITY = 0.5;

/**
 * @param {Array<{text, locator, page}>} ua  units of version A
 * @param {Array<{text, locator, page}>} ub  units of version B
 * @returns {{changes: Array, stats}}
 */
// Sentences (CJK and Latin end punctuation, line breaks), each keeping its
// block's locator: block boundaries differ between formats and tiers (a PDF
// text layer can hold a whole page in one block), sentences do not.
// Where a formula's value came from (stored in the file, or computed at read because the file stores none, ooxml.js) is not
// a change in the document: storing results once would otherwise make every formula cell differ.
// Removed before splitting, as the annotation's own ';' would split a cell.
export function sentenceUnits(units) {
  const out = [];
  for (const u of units) {
    const parts = String(u.text ?? '').replace(/; computed at read\]/g, ']').split(/(?<=[。！？!?；;])|(?<=[.])\s+|\n+/).map(norm).filter(Boolean);
    for (const t of parts) out.push({ ...u, text: t });
  }
  return out;
}

export function compareUnits(ua0, ub0) {
  const ua = sentenceUnits(ua0);
  const ub = sentenceUnits(ub0);
  const a = ua.map((u) => norm(u.text));
  const b = ub.map((u) => norm(u.text));
  const ops = diffSeq(a, b);
  const changes = [];
  let i = 0;
  while (i < ops.length) {
    if (ops[i].op === '=') { i++; continue; }
    const dels = [];
    const inss = [];
    while (i < ops.length && ops[i].op !== '=') {
      if (ops[i].op === '-') dels.push(ops[i].a); else inss.push(ops[i].b);
      i++;
    }
    // pair deletions with insertions in order when they are similar
    const used = new Set();
    for (const ai of dels) {
      let best = -1;
      let bestSim = 0;
      for (const bi of inss) {
        if (used.has(bi)) continue;
        const s = similarity(a[ai], b[bi]);
        if (s > bestSim) { bestSim = s; best = bi; }
      }
      if (best >= 0 && bestSim >= MODIFIED_MIN_SIMILARITY) {
        used.add(best);
        changes.push({ kind: 'modified', a: ua[ai], b: ub[best], similarity: Number(bestSim.toFixed(2)), diff: inlineDiff(a[ai], b[best]) });
      } else {
        changes.push({ kind: 'deleted', a: ua[ai] });
      }
    }
    for (const bi of inss) if (!used.has(bi)) changes.push({ kind: 'added', b: ub[bi] });
  }
  const order = (c) => (c.a ? ua.indexOf(c.a) : ub.indexOf(c.b));
  changes.sort((x, y) => order(x) - order(y));
  const stats = {
    blocks_a: ua0.length, blocks_b: ub0.length, sentences_a: ua.length, sentences_b: ub.length,
    unchanged: ops.filter((o) => o.op === '=').length,
    modified: changes.filter((c) => c.kind === 'modified').length,
    added: changes.filter((c) => c.kind === 'added').length,
    deleted: changes.filter((c) => c.kind === 'deleted').length,
  };
  return { changes, stats };
}
