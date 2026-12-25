// document_search (R-opt S1): full-text retrieval over one document or a
// folder of documents, returning ranked blocks with locators and snippets —
// the retrieval half of what Claude Projects do for knowledge bases.
//
// Units are parse-index blocks (one locator each). Ranking is BM25 over
// blocks (k1 1.2, b 0.75) with a phrase bonus; tokens are lowercase Latin/
// digit words plus CJK character unigrams and bigrams (no dictionary, no
// dependency). Parsed documents come from the flash CAS directly when cached
// (no sandbox spawn), overlaid with any cached basic-OCR page shards so
// previously OCR'd scans are searchable; uncached documents are parsed once
// through the normal router (flash tier, never OCR) within a time budget.
import { PIPELINE_EXTS, UNSUPPORTED } from './formats.js';

const REFUSED_EXTS = new Set(Object.values(UNSUPPORTED).flatMap((u) => u.exts));
const FORMATS_BY_EXT_READABLE = (ext) => !REFUSED_EXTS.has(ext);
import fs from 'node:fs/promises';
import path from 'node:path';
import { MINERU_VERSION } from './paths.js';
import { flashManifestCurrent } from './ooxml.js';
import {
  computeCacheKey, lookupPathIndex, readManifest, cachedShardPages, readShardFile,
} from './cache.js';
import { getConfigHash, getModelBundleHash } from './configstate.js';
import { buildParseIndex, tableBody } from './parse-index.js';
import { pageLocator } from './locate.js';
import { isTitleBlock } from './projection.js';
import { DocError } from './util.js';

export const SEARCH_MAX_FILES = 500;
export const SEARCH_DEFAULT_FILES = 200;
export const TEXT_FILE_MAX_BYTES = 5 * 1024 * 1024;

// Every format the pipeline reads (formats.js), not only the OOXML/ODF/legacy core
export const DOC_EXTS = new Set([...PIPELINE_EXTS].filter((e) => FORMATS_BY_EXT_READABLE(e)));
export const TEXT_EXTS = new Set(['md', 'markdown', 'txt', 'rst', 'tex', 'org']);
const SKIP_DIRS = new Set(['node_modules', '.git', '__pycache__', '.venv', 'venv', '.cache']);

const CJK_RUN = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]+|[\p{L}\p{N}_]+/gu;
const CJK_ONE = /^[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;

// CJK has no inter-word spaces: a line break between two CJK characters is
// layout (text-layer line wrapping), not a word boundary.
const CJK_WRAP = /([\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}])[ \t]*\r?\n[ \t]*(?=[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}])/gu;

export function normalizeText(s) {
  return String(s ?? '').normalize('NFKC').toLowerCase().replace(CJK_WRAP, '$1');
}

/** Terms of a text: Latin/digit words; CJK runs -> unigrams + bigrams. */
export function tokenize(text) {
  const out = [];
  for (const m of normalizeText(text).matchAll(CJK_RUN)) {
    const run = m[0];
    if (CJK_ONE.test(run)) {
      const chars = [...run];
      for (let i = 0; i < chars.length; i++) {
        out.push(chars[i]);
        if (i + 1 < chars.length) out.push(chars[i] + chars[i + 1]);
      }
    } else if (run.length >= 2 || /\d/.test(run)) {
      out.push(run);
    }
  }
  return out;
}

// Query terms: for CJK, bigrams carry the ranking; unigrams only when the
// query has single CJK characters (a one-character query).
export function queryTerms(query) {
  const terms = new Set();
  for (const m of normalizeText(query).matchAll(CJK_RUN)) {
    const run = m[0];
    if (CJK_ONE.test(run)) {
      const chars = [...run];
      if (chars.length === 1) terms.add(chars[0]);
      for (let i = 0; i + 1 < chars.length; i++) terms.add(chars[i] + chars[i + 1]);
    } else if (run.length >= 2 || /\d/.test(run)) {
      terms.add(run);
    }
  }
  return [...terms];
}

function stripHtml(html) {
  return String(html ?? '').replace(/<\/(td|th)>/gi, ' | ').replace(/<\/tr>/gi, '\n').replace(/<[^>]*>/g, '')
    .replace(/&nbsp;/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
}

/** Searchable units of a parse index: one per non-empty block. */
export function indexUnits(index, doc16, tierOf) {
  const units = [];
  for (const p of index.pages ?? []) {
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      const text = blk.type === 'table' ? stripHtml(tableBody(blk)) : (blk.text ?? '');
      if (!text.trim()) continue;
      units.push({
        page: p.page, block: b, title: isTitleBlock(blk.type), type: blk.type,
        locator: pageLocator(doc16, tierOf(p.page), p.page, b), text,
      });
    }
  }
  return units;
}

/** Plain-text files: paragraphs (blank-line separated) with 1-based lines. */
export function textUnits(text) {
  const units = [];
  const lines = String(text).split('\n');
  let start = null;
  let buf = [];
  const flush = (endIdx) => {
    if (buf.length && buf.join('').trim()) {
      units.push({ line: start + 1, text: buf.join('\n'), title: /^\s*#{1,6}\s/.test(buf[0]), type: 'text' });
    }
    buf = []; start = null;
    void endIdx;
  };
  for (let i = 0; i < lines.length; i++) {
    if (!lines[i].trim()) { flush(i); continue; }
    if (start === null) start = i;
    buf.push(lines[i]);
    if (buf.length >= 40) flush(i); // bound very long paragraphs
  }
  flush(lines.length);
  return units;
}

// Term statistics per unit, memoized per document key.
const statsCache = new Map();
const STATS_CACHE_MAX = 256;
export function unitStats(key, units) {
  if (key && statsCache.has(key)) return statsCache.get(key);
  const stats = units.map((u) => {
    const tf = new Map();
    const toks = tokenize(u.text);
    for (const t of toks) tf.set(t, (tf.get(t) ?? 0) + 1);
    return { len: toks.length, tf, norm: normalizeText(u.text).replace(/\s+/g, '') };
  });
  if (key) {
    statsCache.set(key, stats);
    if (statsCache.size > STATS_CACHE_MAX) statsCache.delete(statsCache.keys().next().value);
  }
  return stats;
}

/**
 * BM25 over all units of all documents.
 * @param {Array<{units, stats, meta}>} docs
 * @returns ranked [{doc (meta), unit, score}]
 */
export function rank(docs, query, { limit = 10, perDoc = 5, k1 = 1.2, b = 0.75 } = {}) {
  const terms = queryTerms(query);
  if (!terms.length) return [];
  const phrase = normalizeText(query).replace(/\s+/g, '');
  let N = 0;
  let totalLen = 0;
  const df = new Map(terms.map((t) => [t, 0]));
  for (const d of docs) {
    for (const s of d.stats) {
      N++; totalLen += s.len;
      for (const t of terms) if (s.tf.has(t)) df.set(t, df.get(t) + 1);
    }
  }
  if (!N) return [];
  const avg = totalLen / N || 1;
  const idf = new Map(terms.map((t) => {
    const n = df.get(t);
    return [t, Math.log(1 + (N - n + 0.5) / (n + 0.5))];
  }));
  const hits = [];
  for (const d of docs) {
    for (let i = 0; i < d.stats.length; i++) {
      const s = d.stats[i];
      let score = 0;
      let matched = 0;
      for (const t of terms) {
        const f = s.tf.get(t);
        if (!f) continue;
        matched++;
        // length floor: BM25 otherwise ranks a bare two-word heading above the
        // paragraph that actually discusses the term (measured on WEEK2:
        // "退磁" alone ranked first, its snippet useless)
        const len = Math.max(s.len, 0.5 * avg);
        score += idf.get(t) * ((f * (k1 + 1)) / (f + k1 * (1 - b + (b * len) / avg)));
      }
      if (!matched) continue;
      score *= 0.5 + 0.5 * (matched / terms.length); // coverage of the query terms
      if (phrase.length >= 2 && s.norm.includes(phrase)) score *= 1.6;
      if (d.units[i].title) score *= 1.25;
      hits.push({ doc: d.meta, unit: d.units[i], score });
    }
  }
  hits.sort((x, y) => y.score - x.score || String(x.doc.path).localeCompare(String(y.doc.path)) || (x.unit.page ?? x.unit.line ?? 0) - (y.unit.page ?? y.unit.line ?? 0));
  const out = [];
  const perDocCount = new Map();
  for (const h of hits) {
    const n = perDocCount.get(h.doc.path) ?? 0;
    if (n >= perDoc) continue;
    perDocCount.set(h.doc.path, n + 1);
    out.push(h);
    if (out.length >= limit) break;
  }
  return out;
}

/** ≤ maxChars snippet around the first match, matches wrapped in «». */
export function snippet(text, query, maxChars = 220) {
  const flat = String(text).replace(/\s+/g, ' ').trim();
  const lower = normalizeText(flat);
  const needles = [...new Set([normalizeText(query).trim(), ...normalizeText(query).split(/\s+/), ...queryTerms(query)])]
    .filter((n) => n && n.length >= 1)
    .sort((a, b) => b.length - a.length);
  let at = -1;
  for (const n of needles) { at = lower.indexOf(n); if (at >= 0) break; }
  const half = Math.floor(maxChars / 2);
  const from = at < 0 ? 0 : Math.max(0, at - half);
  let piece = flat.slice(from, from + maxChars);
  // one alternation, longest needle first: the whole phrase wins over its
  // pieces; NFKC can change lengths, so mark on the piece itself
  const marks = needles.filter((x) => x.length >= 2).slice(0, 12).map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  if (marks.length) piece = piece.replace(new RegExp(marks.join('|'), 'gi'), (m) => `«${m}»`);
  return (from > 0 ? '…' : '') + piece + (from + maxChars < flat.length ? '…' : '');
}

// ---------------------------------------------------------------------------
// corpus assembly
// ---------------------------------------------------------------------------

export function extOf(file) {
  return path.extname(file).toLowerCase().replace(/^\./, '');
}

/** Candidate files under a directory (bounded, deterministic order). */
export async function listCandidates(dir, { recursive = false, maxFiles = SEARCH_DEFAULT_FILES, maxDepth = 6 } = {}) {
  const out = [];
  let truncated = false;
  async function walk(d, depth) {
    let entries;
    try { entries = await fs.readdir(d, { withFileTypes: true }); } catch { return; }
    entries.sort((a, b) => a.name.localeCompare(b.name));
    for (const e of entries) {
      if (e.name.startsWith('.')) continue;
      const full = path.join(d, e.name);
      if (e.isDirectory()) {
        if (recursive && depth < maxDepth && !SKIP_DIRS.has(e.name)) await walk(full, depth + 1);
        continue;
      }
      if (!e.isFile()) continue;
      const ext = extOf(e.name);
      if (!DOC_EXTS.has(ext) && !TEXT_EXTS.has(ext)) continue;
      if (out.length >= maxFiles) { truncated = true; return; }
      out.push(full);
    }
  }
  await walk(dir, 0);
  return { files: out, truncated };
}

/**
 * Cached flash parse of an opened NON-PDF document (no sandbox): path-index
 * hash -> full flash artifact -> per-page shards. PDFs are served by
 * docview.pdfCachedView (text layer + shards, v2). Returns null when the
 * document has not been parsed yet.
 */
export async function cachedDocIndex(prepared, formatName) {
  if (formatName === 'pdf') return null;
  const hit = await lookupPathIndex(prepared.realpath, prepared.st);
  if (!hit?.sha256) return null;
  const [configHash, modelBundleHash] = await Promise.all([getConfigHash(), getModelBundleHash()]);
  const flashKey = computeCacheKey({ sourceSha256: hit.sha256, mineruVersion: MINERU_VERSION, tier: 'flash', configHash, modelBundleHash });
  const man = await readManifest(flashKey);
  if (!flashManifestCurrent(man, formatName)) return null;
  const pages = [];
  for (const idx of await cachedShardPages(flashKey)) {
    const shard = await readShardFile(flashKey, idx);
    if (shard) pages.push(shard);
  }
  if (!pages.length) return null;
  return { sha256: hit.sha256, key: flashKey, index: buildParseIndex({ pages }), basicPages: new Set() };
}

export function assertQuery(query) {
  if (typeof query !== 'string' || !query.trim()) throw new DocError('INVALID_RANGE', 'query is required');
  if (query.length > 500) throw new DocError('INVALID_RANGE', 'query is too long (max 500 characters)');
  if (!queryTerms(query).length) throw new DocError('INVALID_RANGE', 'query has no searchable terms (letters, digits or CJK characters)');
}
