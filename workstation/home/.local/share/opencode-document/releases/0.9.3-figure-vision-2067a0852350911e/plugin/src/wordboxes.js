// Word boxes of PDF pages: where each word sits on the displayed page.
//
// A page with a text layer gives them through poppler (`pdftotext
// -bbox-layout`), a page without one through tesseract on the rendered page
// (TSV word boxes; eng + chi_sim from the pinned tessdata, as figureocr.js).
// Both run inside the same bwrap sandbox as every other poppler call, on the
// session's staged copy.
//
// Coordinates are PDF points on the DISPLAYED page — the media box after
// /Rotate, origin top-left — which is what pdftoppm draws and what
// document_read's `region` is a fraction of. pdfinfo's "Page size" is the
// crop box before rotation, so page geometry is read from `pdfinfo -box`.
//
//   cas/pdf/<sha256>/poppler-<ver>/geometry.json     every page: [w, h, rotation]
//   cas/pdf/<sha256>/poppler-<ver>/words/NNNNNN.json one page's word boxes
//   cas/pageocr/<sha16>-p<page>-<dpi>-<langs>.json   one page's OCR word boxes
//
// Measured (2026-11-09, poppler 24.02): bbox-layout 1.3 ms and ~40 KB of
// XHTML per page of a 30-page book, so callers ask for at most a few hundred
// pages per run and only small requests are kept on disk.
import fs from 'node:fs/promises';
import path from 'node:path';
import { CAS } from './paths.js';
import { remoteEnabled, remoteBasic } from './remote.js';
import { getModelBundleHash } from './configstate.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { runPoppler, storeDir } from './pdfstore.js';
import { normalizeWithMap, normalizeQuote } from './cite.js';
import { capDpi, parsePageBoxes, RENDER_MAX_DPI } from './render.js';
import { runChild, mkdirp, atomicWriteFile, readJson, checkCancelled, DocError, sha256Bytes } from './util.js';

const IN = '/work/in/input.pdf';
const GEOMETRY_SCHEMA = 1;
const WORDS_SCHEMA = 1;
const OCR_SCHEMA = 1;
// a request for more pages than this is a scan of the document (document_locate), not a look at a few pages: not kept
export const WORDS_STORE_PAGES = 64;
const OCR_STORE = path.join(CAS, 'pageocr');
export const PAGE_OCR_DPI = 250;
const PAGE_OCR_MAX_EDGE = 4000;
// the share of a view's characters that makes a text size "common" rather than a stray superscript
const SMALL_TEXT_SHARE = 0.05;
const REGION_PAD_PT = 18;

const r1 = (n) => Math.round(n * 10) / 10;
const r2 = (n) => Math.round(n * 100) / 100;
const r4 = (n) => Math.round(n * 1e4) / 1e4;

const wordsRel = (page) => `${String(page).padStart(6, '0')}.json`;

// ---------------------------------------------------------------------------
// page geometry
// ---------------------------------------------------------------------------

// `pdfinfo -box` -> per page [width, height, rotation] of the displayed media box (render.js draws pages by it too)
export { parsePageBoxes };

/** Displayed size of every page, from cache or one sandboxed pdfinfo run. */
export async function ensurePageGeometry(session, meta) {
  checkCancelled(session.signal);
  const file = path.join(await storeDir(meta.sha256), 'geometry.json');
  const hit = await readJson(file, null);
  if (hit?.schema === GEOMETRY_SCHEMA && hit.pages?.length === meta.page_count) return hit.pages;
  const script = [
    'O=/work/pp-geometry',
    `pdfinfo -box -f 1 -l ${meta.page_count} ${IN} > $O/boxes.txt 2>/dev/null || true`,
    'echo POPPLER-DONE',
  ].join('\n');
  const run = await runPoppler(session, 'pp-geometry', script, 60_000);
  try {
    const pages = parsePageBoxes(await run.read('boxes.txt'), meta.page_count);
    if (pages.every(Boolean)) await atomicWriteFile(file, JSON.stringify({ schema: GEOMETRY_SCHEMA, pages }));
    return pages;
  } finally {
    await run.cleanup();
  }
}

// ---------------------------------------------------------------------------
// text-layer words
// ---------------------------------------------------------------------------

function decodeEntities(s) {
  return s
    .replace(/&#x([0-9a-f]+);/gi, (_, h) => String.fromCodePoint(parseInt(h, 16)))
    .replace(/&#(\d+);/g, (_, d) => String.fromCodePoint(Number(d)))
    .replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

/**
 * `pdftotext -bbox-layout` XHTML -> one word list per <page>, in poppler's reading order:
 * [{text, x0, y0, x1, y1, line}] with `line` counting the page's <line> elements.
 */
export function parseBboxLayout(html) {
  const pages = [];
  let words = null;
  let line = -1;
  const re = /<page\b[^>]*>|<line\b[^>]*>|<word xMin="(-?[\d.]+)" yMin="(-?[\d.]+)" xMax="(-?[\d.]+)" yMax="(-?[\d.]+)">([^<]*)<\/word>/g;
  for (const m of String(html).matchAll(re)) {
    if (m[0].startsWith('<page')) { words = []; line = -1; pages.push(words); continue; }
    if (!words) continue;
    if (m[0].startsWith('<line')) { line += 1; continue; }
    const text = decodeEntities(m[5]);
    if (!text.trim()) continue;
    words.push({ text, x0: Number(m[1]), y0: Number(m[2]), x1: Number(m[3]), y1: Number(m[4]), line: Math.max(0, line) });
  }
  return pages;
}

function runsOf(pages) {
  const out = [];
  for (const pg of [...new Set(pages)].sort((a, b) => a - b)) {
    const last = out[out.length - 1];
    if (last && pg === last[1] + 1) last[1] = pg;
    else out.push([pg, pg]);
  }
  return out;
}

const pack = (w) => [r2(w.x0), r2(w.y0), r2(w.x1), r2(w.y1), w.line, w.text];
const unpack = (a) => ({ x0: a[0], y0: a[1], x1: a[2], y1: a[3], line: a[4], text: a[5] });

/**
 * Text-layer word boxes of `pages` (1-based): Map<page, words>. A page without a text layer has an empty list.
 * Cached pages are read back; the rest come from one sandboxed run.
 */
export async function ensurePageWords(session, meta, pages) {
  checkCancelled(session.signal);
  const dir = path.join(await storeDir(meta.sha256), 'words');
  let names = [];
  try { names = await fs.readdir(dir); } catch { /* none yet */ }
  const have = new Set(names);
  const out = new Map();
  const missing = [];
  for (const pg of pages) {
    const hit = have.has(wordsRel(pg)) ? await readJson(path.join(dir, wordsRel(pg)), null) : null;
    if (hit?.schema === WORDS_SCHEMA && Array.isArray(hit.words)) out.set(pg, hit.words.map(unpack));
    else missing.push(pg);
  }
  if (!missing.length) return out;
  const runs = runsOf(missing);
  const script = [
    'O=/work/pp-words',
    ...runs.map(([a, b]) => `pdftotext -bbox-layout -enc UTF-8 -f ${a} -l ${b} ${IN} $O/w-${a}-${b}.html 2>/dev/null || true`),
    'echo POPPLER-DONE',
  ].join('\n');
  const run = await runPoppler(session, 'pp-words', script, 120_000);
  try {
    const keep = missing.length <= WORDS_STORE_PAGES;
    if (keep) await mkdirp(dir);
    for (const [a, b] of runs) {
      const parsed = parseBboxLayout(await run.read(`w-${a}-${b}.html`));
      // no output at all: text extraction refused (an owner's copy restriction) or failed — pages without usable words, not kept
      if (parsed.length && parsed.length !== b - a + 1) throw new DocError('PARSE_FAILED', `pdftotext gave word boxes for ${parsed.length} of pages ${a}-${b}`);
      for (let pg = a; pg <= b; pg++) {
        const words = parsed[pg - a] ?? [];
        out.set(pg, words);
        if (keep && parsed.length) await atomicWriteFile(path.join(dir, wordsRel(pg)), JSON.stringify({ schema: WORDS_SCHEMA, page: pg, words: words.map(pack) }));
      }
    }
  } finally {
    await run.cleanup();
  }
  return out;
}

// ---------------------------------------------------------------------------
// OCR words (pages without a text layer)
// ---------------------------------------------------------------------------

/**
 * tesseract TSV -> {image: [w, h] | null, words: [{text, x0, y0, x1, y1 (image pixels), line, conf}]}.
 * Rows: level page block par line word left top width height conf text; level 1 is the page, 5 a word.
 */
export function parseTesseractTsv(tsv) {
  let image = null;
  const words = [];
  const lines = new Map();
  for (const row of String(tsv).split('\n')) {
    const f = row.split('\t');
    if (f.length < 12 || !/^\d+$/.test(f[0])) continue;
    const [left, top, width, height] = [Number(f[6]), Number(f[7]), Number(f[8]), Number(f[9])];
    if (f[0] === '1') { image = [width, height]; continue; }
    const text = f.slice(11).join('\t').trim();
    const conf = Number(f[10]);
    if (f[0] !== '5' || !text || !(conf >= 0) || !(width > 0) || !(height > 0)) continue;
    const key = `${f[2]}.${f[3]}.${f[4]}`;
    if (!lines.has(key)) lines.set(key, lines.size);
    words.push({ text, x0: left, y0: top, x1: left + width, y1: top + height, line: lines.get(key), conf: Math.round(conf) });
  }
  return { image, words };
}

/**
 * OCR word boxes of one page in PDF points, from native evidence or the existing V100 layout/OCR blocks; scanned boxes are conservative block envelopes.
 * @param {number[]} size displayed page size [w, h] in points
 * @returns {Promise<{dpi, cached, words}|null>} null only with cachedOnly, for a page not read before
 */
export async function ocrPageWords(session, sha256, page, size, { cachedOnly = false } = {}) {
  checkCancelled(session.signal);
  if (remoteEnabled()) {
    const identity = await getModelBundleHash();
    const file = path.join(OCR_STORE, `v100-${sha256}-p${page}-${identity}.json`);
    const hit = await readJson(file, null);
    if (hit?.schema === 2 && hit.source_sha256 === sha256 && hit.identity === identity && Array.isArray(hit.words)
        && hit.checksum === sha256Bytes(JSON.stringify(hit.words))) return { dpi: hit.dpi, cached: true, words: hit.words, engine: hit.engine };
    if (cachedOnly) return null;
    const staged = await session.stage();
    const outDir = path.join(staged.work, `v100-word-geometry-${page}`);
    await mkdirp(outDir);
    const result = await remoteBasic({ staged: path.join(staged.work, 'in/input.pdf'), pages: String(page), outDir, signal: session.signal,
      jobId: `${session.jobId}-word-geometry-${page}`, mode: 'words' });
    if (!result.ok) throw new DocError('REMOTE_UNAVAILABLE', `V100 word geometry unavailable (${result.code}); local OCR was not run`);
    if (result.sha256 !== sha256) throw new DocError('PARSE_FAILED', 'word geometry source checksum mismatch');
    const payload = result.word_pages?.find((p) => p.page === page);
    if (!payload || !Array.isArray(payload.words) || payload.words.some((w) => typeof w.text !== 'string' || !Array.isArray(w.bbox) || w.bbox.length !== 4 || !w.bbox.every((v) => Number.isFinite(v) && v >= 0 && v <= 1) || w.bbox[0] >= w.bbox[2] || w.bbox[1] >= w.bbox[3] || !(Number.isFinite(w.conf) || (w.conf===null && w.granularity==='block')) || (w.conf!==null && (w.conf < -1 || w.conf > 100)) || !Number.isInteger(w.line) || w.line < 0)) {
      throw new DocError('PARSE_FAILED', 'invalid V100 word coordinates');
    }
    const words = payload.words.map((w) => ({ text: w.text, x0: w.bbox[0] * size[0], y0: w.bbox[1] * size[1], x1: w.bbox[2] * size[0], y1: w.bbox[3] * size[1], line: w.line, conf: w.conf, ...(w.granularity ? {granularity:w.granularity,geometry_method:w.geometry_method}: {}) }));
    await mkdirp(OCR_STORE);
    await atomicWriteFile(file, JSON.stringify({ schema: 2, source_sha256: sha256, identity, engine: result.engine, dpi: payload.dpi, words, checksum: sha256Bytes(JSON.stringify(words)) }));
    return { dpi: payload.dpi, cached: false, words, engine: result.engine };
  }
  if(cachedOnly) return null;
  throw new DocError('REMOTE_UNAVAILABLE', 'V100 document word geometry is disabled; no CPU OCR fallback exists');
}

// ---------------------------------------------------------------------------
// text size
// ---------------------------------------------------------------------------

/** Per line: whether its text runs down the page (a rotated page, a sideways label) and in which direction it advances. */
function lineShapes(words) {
  const lines = new Map();
  for (const w of words) {
    const l = lines.get(w.line) ?? { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity, chars: 0, first: w, last: w };
    l.x0 = Math.min(l.x0, w.x0); l.y0 = Math.min(l.y0, w.y0); l.x1 = Math.max(l.x1, w.x1); l.y1 = Math.max(l.y1, w.y1);
    l.chars += [...w.text].length;
    l.last = w;
    lines.set(w.line, l);
  }
  for (const l of lines.values()) {
    l.vertical = l.chars >= 3 && l.y1 - l.y0 > 1.5 * (l.x1 - l.x0);
    const advance = l.vertical ? (l.last.y0 + l.last.y1) - (l.first.y0 + l.first.y1) : (l.last.x0 + l.last.x1) - (l.first.x0 + l.first.x1);
    l.reversed = advance < 0;
  }
  return lines;
}

/**
 * Text heights of the words whose centre lies in `box` ([x0, y0, x1, y1] points; null = the page): how many words,
 * the smallest height that at least SMALL_TEXT_SHARE of the characters have or are under, and the smallest of all.
 * A word box spans ascender to descender, about 0.9 of the font size. null when no word is in the box.
 */
export function textHeights(words, box = null) {
  const lines = lineShapes(words);
  const sized = [];
  for (const w of words) {
    const cx = (w.x0 + w.x1) / 2;
    const cy = (w.y0 + w.y1) / 2;
    if (box && (cx < box[0] || cx > box[2] || cy < box[1] || cy > box[3])) continue;
    const h = lines.get(w.line).vertical ? w.x1 - w.x0 : w.y1 - w.y0;
    if (h > 0) sized.push([h, [...w.text].length]);
  }
  if (!sized.length) return null;
  sized.sort((a, b) => a[0] - b[0]);
  const total = sized.reduce((n, s) => n + s[1], 0);
  let seen = 0;
  let common = sized[sized.length - 1][0];
  for (const [h, n] of sized) {
    seen += n;
    if (seen >= total * SMALL_TEXT_SHARE) { common = h; break; }
  }
  return { words: sized.length, common_small_pt: r1(common), smallest_pt: r1(sized[0][0]) };
}

// ---------------------------------------------------------------------------
// phrase matching
// ---------------------------------------------------------------------------

const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
const wide = (c) => CJK.test(c) || /[\u3000-\u303f\uff00-\uffef]/.test(c);
// letters and digits of scripts that put spaces between words
const spaced = (c) => /[\p{L}\p{N}]/u.test(c) && !CJK.test(c);

/**
 * A query as it is matched: its characters without whitespace (cite.js folding, case-insensitive), and the offsets
 * where the query had a space between two spaced-script characters — there a new word must start on the page too,
 * so "the rapist" does not match "therapist", while "第 3 章" matches "第3章".
 */
export function phraseOf(query) {
  let norm = '';
  const bounds = [];
  for (const token of String(query ?? '').split(/\s+/)) {
    const n = normalizeQuote(token, { caseInsensitive: true });
    if (!n) continue;
    if (norm && spaced(norm[norm.length - 1]) && spaced(n[0])) bounds.push(norm.length);
    norm += n;
  }
  return { norm, bounds };
}

// The page as one string without whitespace. at[i] = [word index, start, end) in that word's own text; starts =
// offsets where a word begins. `dehyphenate` joins a word split by a hyphen at a line end ("inter-" / "national").
function streamOf(words, dehyphenate) {
  let text = '';
  const at = [];
  const starts = new Set();
  let joined = false;
  words.forEach((w, i) => {
    let { norm, map } = normalizeWithMap(w.text, { caseInsensitive: true });
    if (!joined) starts.add(text.length);
    joined = false;
    const next = words[i + 1];
    if (dehyphenate && next && next.line !== w.line && norm.length >= 2 && norm.endsWith('-') && spaced(norm[norm.length - 2])) {
      const first = normalizeQuote(next.text, { caseInsensitive: true })[0];
      if (first && spaced(first)) { norm = norm.slice(0, -1); joined = true; }
    }
    for (let k = 0; k < norm.length; k++) {
      const start = map[k];
      // GPU OCR may return conservative complete-line envelopes. Preserve
      // token boundaries inside their text rather than requiring fake word boxes.
      if (k > 0 && /\s/u.test(w.text.slice(map[k-1] + String.fromCodePoint(w.text.codePointAt(map[k-1])).length, start))) starts.add(text.length+k);
      at.push([i, start, start + String.fromCodePoint(w.text.codePointAt(start)).length]);
    }
    text += norm;
  });
  return { text, at, starts };
}

// How far along a word's box the character at `offset` of its text starts: wide (CJK, fullwidth) characters count
// twice a narrow one. Exact for CJK runs, approximate for proportional Latin type.
function along(text, offset) {
  let before = 0;
  let total = 0;
  for (let i = 0; i < text.length;) {
    const ch = String.fromCodePoint(text.codePointAt(i));
    const weight = wide(ch) ? 2 : 1;
    if (i < offset) before += weight;
    total += weight;
    i += ch.length;
  }
  return total ? before / total : 0;
}

const union = (boxes) => [Math.min(...boxes.map((b) => b[0])), Math.min(...boxes.map((b) => b[1])), Math.max(...boxes.map((b) => b[2])), Math.max(...boxes.map((b) => b[3]))];

/**
 * Every occurrence of `query` in `words` (one page, reading order), across consecutive words and lines:
 * [{text, box: [x0, y0, x1, y1], lines: [box per line], height, conf?}] in the words' own units. A match that starts
 * or ends inside a word gets that part of the word's box. `conf` is the mean OCR confidence when the words carry one.
 */
export function findPhrase(words, query) {
  const phrase = typeof query === 'string' ? phraseOf(query) : query;
  if (!phrase.norm || !words.length) return [];
  const lines = lineShapes(words);
  const found = new Map();
  for (const dehyphenate of [false, true]) {
    const stream = streamOf(words, dehyphenate);
    for (let s = stream.text.indexOf(phrase.norm); s >= 0;) {
      const e = s + phrase.norm.length - 1;
      if (!phrase.bounds.every((k) => stream.starts.has(s + k))) { s = stream.text.indexOf(phrase.norm, s + 1); continue; }
      const [first, from] = stream.at[s];
      const [last, , to] = stream.at[e];
      const key = `${first}.${from}-${last}.${to}`;
      if (!found.has(key)) {
        const segments = new Map();
        const pieces = [];
        for (let i = first; i <= last; i++) {
          const w = words[i];
          const shape = lines.get(w.line);
          let a = ['line','block'].includes(w.granularity) ? 0 : i === first ? along(w.text, from) : 0;
          let b = ['line','block'].includes(w.granularity) ? 1 : i === last ? along(w.text, to) : 1;
          if (shape.reversed) [a, b] = [1 - b, 1 - a];
          const box = shape.vertical
            ? [w.x0, w.y0 + a * (w.y1 - w.y0), w.x1, w.y0 + b * (w.y1 - w.y0)]
            : [w.x0 + a * (w.x1 - w.x0), w.y0, w.x0 + b * (w.x1 - w.x0), w.y1];
          segments.set(w.line, [...(segments.get(w.line) ?? []), box]);
          const piece = w.text.slice(i === first ? from : 0, i === last ? to : w.text.length);
          const prev = pieces[pieces.length - 1];
          pieces.push(prev && !(wide(prev[prev.length - 1]) || wide(piece[0])) ? ` ${piece}` : piece);
        }
        const perLine = [...segments.values()].map(union);
        const head = lines.get(words[first].line).vertical ? perLine[0][2] - perLine[0][0] : perLine[0][3] - perLine[0][1];
        const confs = words.slice(first, last + 1).map((w) => w.conf).filter((c) => typeof c === 'number');
        found.set(key, {
          ...(words.slice(first,last+1).some(w=>w.granularity==='block') ? {geometry_precision:'block_envelope'} : words.slice(first,last+1).some(w=>w.granularity==='line') ? {geometry_precision:'line_envelope'} : {}),
          order: first + from / 1e4, text: pieces.join(''), box: union(perLine), lines: perLine, height: head,
          ...(confs.length ? { conf: Math.round(confs.reduce((n, c) => n + c, 0) / confs.length) } : {}),
        });
      }
      s = stream.text.indexOf(phrase.norm, e + 1);
    }
  }
  return [...found.values()].sort((a, b) => a.order - b.order).map(({ order: _order, ...m }) => m);
}

// ---------------------------------------------------------------------------
// a match as document_read takes it
// ---------------------------------------------------------------------------

const clamp01 = (n) => Math.min(1, Math.max(0, n));

/** A box in points as fractions of the displayed page: [left, top, right, bottom], top-left origin (document_read's `region`). */
export function normalizedBox(box, size) {
  return [clamp01(box[0] / size[0]), clamp01(box[1] / size[1]), clamp01(box[2] / size[0]), clamp01(box[3] / size[1])].map(r4);
}

/**
 * The view that shows a match with its surroundings: the box padded by REGION_PAD_PT or 1.5 text heights, whichever is
 * more, clamped to the page, and a dpi that draws the matched text about 16 px tall (150 to the maximum, within the pixel cap).
 */
export function regionFor(box, size, height) {
  const pad = Math.max(REGION_PAD_PT, 1.5 * height);
  const x0 = Math.max(0, Math.min(box[0], size[0] - 1) - pad);
  const y0 = Math.max(0, Math.min(box[1], size[1] - 1) - pad);
  const x1 = Math.min(size[0], Math.max(box[2], x0 + 1) + pad);
  const y1 = Math.min(size[1], Math.max(box[3], y0 + 1) + pad);
  const wanted = height > 0 ? Math.ceil((72 * 16) / height / 10) * 10 : 300;
  return {
    region: normalizedBox([x0, y0, x1, y1], size),
    dpi: Math.max(72, Math.min(RENDER_MAX_DPI, capDpi([x1 - x0, y1 - y0]), Math.max(150, wanted))),
  };
}
