// Bounded text projection over a parsed middle_json (plan §4.5/§4.6).
//
// Hard cap: 24000 UTF-8 bytes per response, always. `limit` is a character
// budget (default 12000 chars) that may cut earlier than the byte cap. The
// cursor is an opaque base64url token pointing at the next pending
// (page_idx0, block_index) pair of the requested page list, so `next`
// continues exactly where the previous response stopped.
//
// The projection renders each block as a locator header line
//   [doc:<id>/tier:<t>/page:<n>/block:<k>]
// followed by the block body. Title blocks are prefixed with markdown
// headers; table blocks render their HTML.
import { DocError } from './util.js';
import { pageLocator } from './locate.js';
import { tableBody } from './parse-index.js';

export const HARD_CAP_BYTES = 24000;
export const DEFAULT_LIMIT_CHARS = 12000;

const EQ_TYPES = new Set(['equation', 'interline_equation', 'inline_equation']);
const IMG_TYPES = new Set(['image', 'image_block']);
const TITLE_TYPES = new Set(['doc_title', 'paragraph_title']);

export function isEquationBlock(type) { return EQ_TYPES.has(type); }
export function isImageBlock(type) { return IMG_TYPES.has(type); }
export function isTitleBlock(type) { return TITLE_TYPES.has(type); }

export function encodeCursor(pageIdx0, blockIdx) {
  return Buffer.from(JSON.stringify({ p: pageIndex0(pageIdx0), b: Number(blockIdx) })).toString('base64url');
}
function pageIndex0(x) {
  if (!Number.isInteger(x) || x < 0) throw new DocError('INVALID_RANGE', 'bad cursor page');
  return x;
}
export function decodeCursor(cursor) {
  if (typeof cursor !== 'string' || !cursor) throw new DocError('INVALID_RANGE', 'bad cursor: empty');
  let j;
  try { j = JSON.parse(Buffer.from(cursor, 'base64url').toString('utf8')); }
  catch { throw new DocError('INVALID_RANGE', 'bad cursor: undecodable'); }
  if (!Number.isInteger(j?.p) || !Number.isInteger(j?.b) || j.p < 0 || j.b < 0) {
    throw new DocError('INVALID_RANGE', 'bad cursor: shape');
  }
  return j;
}

// Blocks that are not body text say what they are (flash types headers,
// footers and footnotes; ooxml.js adds speaker notes, sheet info, endnotes).
const TYPE_LABELS = {
  header: 'header', page_header: 'header', footer: 'footer', page_footer: 'footer',
  page_footnote: 'footnote', endnote: 'endnote', page_number: 'page number', aside_text: 'margin note',
  speaker_notes: 'speaker notes', sheet_info: 'sheet info', slide_status: 'slide',
};
export function blockLabel(type) { return TYPE_LABELS[type] ?? null; }

// body of one block for the projection text.
function blockBody(block) {
  if (block.type === 'table') return tableBody(block);
  if (block.level) return `${'#'.repeat(Math.min(block.level, 6))} ${block.text ?? ''}`;
  const label = TYPE_LABELS[block.type];
  return label ? `[${label}] ${block.text ?? ''}` : block.text ?? '';
}

/**
 * Project `pages` (1-based UI pages, in the requested order) of a parsed
 * middle/index into bounded text.
 * @param {object} a
 * @param {object} a.index        buildParseIndex() output
 * @param {string} a.docId16      16-hex document id (without 'doc:' prefix)
 * @param {string} a.tier         'flash' | 'basic' (locator tier label)
 * @param {number[]} a.pages      1-based pages to project (artifact order)
 * @param {string|null} [a.cursor]
 * @param {number} [a.limitChars] character budget (default 12000)
 * @param {number} [a.maxBytes]   hard byte cap (default 24000)
 * @param {boolean} [a.firstBlockOnly]  long-document guard: only the first
 *   block of the first page plus an outline hint (see projectForRequest)
 * @returns {{text:string, next:string|null, truncated:boolean, bytes:number,
 *            blocks:number, locators:string[], outline?:string}}
 */
export function projectMiddle(a) {
  const { index, docId16 } = a;
  const tierOf = typeof a.tierOf === 'function' ? (pg) => a.tierOf(pg) : () => a.tier ?? 'flash';
  const pages = a.pages ?? [];
  // v2: with a tokenizer (budget.js) the budget is TOKENS of the calling
  // model (a.countTokens + a.maxTokens); otherwise the v1 char/byte limits
  const countTokens = typeof a.countTokens === 'function' ? a.countTokens : null;
  const maxTokens = countTokens ? a.maxTokens : null;
  const limitChars = countTokens ? Infinity : (a.limitChars ?? DEFAULT_LIMIT_CHARS);
  const maxBytes = countTokens ? Infinity : (a.maxBytes ?? HARD_CAP_BYTES);
  const byIdx = new Map(index.pages.map((p) => [p.page_idx, p]));

  // Flatten the requested pages into [pageIdx0, block] pairs in order.
  const seq = [];
  const gaps = [];
  for (const uiPage of pages) {
    const p = byIdx.get(uiPage - 1);
    if (!p) { gaps.push(uiPage); continue; }
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) seq.push([p.page_idx, b, p]);
  }

  // Resolve cursor: resume at (p, b); a page that left the artifact starts
  // the projection from the beginning (the caller surfaces a warning).
  let startAt = 0;
  let cursorIgnored = false;
  if (a.cursor) {
    const c = decodeCursor(a.cursor);
    const i = seq.findIndex(([pi]) => pi === c.p);
    if (i < 0) {
      cursorIgnored = true;
      startAt = 0;
    } else {
      startAt = Math.min(i + c.b, seq.length); // c.b is an index within page c.p
      // seq positions within page c.p start at i; block c.b -> i + c.b
    }
  }

  const chunks = [];
  const locators = [];
  let bytes = 0;
  let chars = 0;
  let tokens = 0;
  let cutBlock = null;
  let next = null;
  let stopped = false;
  let blocks = 0;

  for (let i = startAt; i < seq.length; i++) {
    const [pageIdx0, b, p] = seq[i];
    const block = p.blocks[b];
    const locator = pageLocator(docId16, tierOf(p.page), p.page, b);
    const header = `[${locator}]\n`;
    const body = blockBody(block);
    if (!body) continue; // empty blocks carry nothing (placeholder images etc.)
    const chunk = header + body + '\n\n';
    const cb = Buffer.byteLength(chunk, 'utf8');
    const ct = countTokens ? countTokens(chunk) : 0;
    if (bytes + cb > maxBytes || chars + chunk.length > limitChars || (countTokens && tokens + ct > maxTokens)) {
      if (countTokens && chunks.length === 0) {
        // one block larger than the whole budget: emit it cut to fit and
        // move on, instead of a cursor that would point at it forever
        const note = '\n[block truncated at the output budget; the full text is in the spill file]\n\n';
        let lo = 0;
        let hi = body.length;
        while (lo < hi) {
          const mid = Math.ceil((lo + hi) / 2);
          if (countTokens(header + body.slice(0, mid) + note) <= maxTokens) lo = mid; else hi = mid - 1;
        }
        const cut = header + body.slice(0, lo) + note;
        chunks.push(cut);
        locators.push(locator);
        bytes += Buffer.byteLength(cut, 'utf8');
        chars += cut.length;
        tokens += countTokens(cut);
        blocks += 1;
        cutBlock = locator;
        const nx = seq[i + 1];
        next = nx ? encodeCursor(nx[0], nx[1]) : null;
        stopped = Boolean(nx);
        break;
      }
      next = encodeCursor(pageIdx0, b);
      stopped = true;
      break;
    }
    chunks.push(chunk);
    locators.push(locator);
    bytes += cb;
    chars += chunk.length;
    tokens += ct;
    blocks += 1;
    if (a.firstBlockOnly) break; // long-document guard: one block, then stop
  }
  if (!stopped && locators.length) next = null;
  if (stopped || a.firstBlockOnly) {
    // firstBlockOnly without an explicit next position: continue at block 1
    if (!next && a.firstBlockOnly && seq.length > blocks) {
      const [pi, , p] = seq[Math.min(blocks, seq.length - 1)];
      next = encodeCursor(pi, 1);
    }
    if (!next && a.firstBlockOnly && seq.length <= blocks) next = null;
  }

  let outline = null;
  if (a.firstBlockOnly) {
    outline = outlineHint(index, docId16, tierOf, pages, gaps.length ? gaps : null);
  }

  return {
    text: chunks.join(''),
    next,
    truncated: Boolean(next) || Boolean(stopped),
    bytes,
    tokens: countTokens ? tokens : null,
    cut_block: cutBlock,
    blocks,
    locators: locators.slice(0, 64),
    cursorIgnored,
    gaps,
    ...(outline ? { outline } : {}),
  };
}

// Bounded outline hint: <= 40 title blocks (doc_title / paragraph_title)
// within the requested pages, each with its locator.
export function outlineHint(index, docId16, tier, pages, gaps = null) {
  const tierOf = typeof tier === 'function' ? tier : () => tier ?? 'flash';
  const wanted = new Set(pages);
  const lines = [];
  for (const p of index.pages) {
    if (wanted.size && !wanted.has(p.page)) continue;
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      if (!isTitleBlock(blk.type)) continue;
      lines.push(`${'#'.repeat(Math.min(blk.level ?? 1, 6))} ${blk.text ?? ''}  [${pageLocator(docId16, tierOf(p.page), p.page, b)}]`);
      if (lines.length >= 40) {
        if (gaps?.length) lines.push(`(pages missing from artifact: ${gaps.join(',')})`);
        return lines.join('\n');
      }
    }
  }
  if (gaps?.length) lines.push(`(pages missing from artifact: ${gaps.join(',')})`);
  return lines.length ? lines.join('\n') : '(no outline titles found)';
}

// Document-order lists for extract targets (tables/equations/figures),
// each entry: {n (1-based doc order), page, block, locator, ...}
export function targetIndex(index, docId16, tier, kind) {
  const out = [];
  for (const p of index.pages) {
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      let ok = false;
      if (kind === 'table') ok = blk.type === 'table';
      else if (kind === 'equation') ok = isEquationBlock(blk.type);
      else if (kind === 'figure') ok = isImageBlock(blk.type);
      if (!ok) continue;
      out.push({
        n: out.length + 1,
        page: p.page,
        block: b,
        type: blk.type,
        locator: pageLocator(docId16, tier, p.page, b),
        bbox: blk.bbox,
        text: blk.text,
        table_html: blk.table_html,
      });
    }
  }
  return out;
}

// Resolve a section by title: find the first title block whose text matches
// (case-insensitive substring), then run until the next title of same or
// higher level. Returns {startPage, startBlock, endPage, endBlock, pages}.
export function resolveSection(index, query) {
  if (!query || typeof query !== 'string') return null;
  const q = query.trim().toLowerCase();
  if (!q) return null;
  const pages = index.pages;
  for (let pi = 0; pi < pages.length; pi++) {
    const p = pages[pi];
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      if (!isTitleBlock(blk.type) || !(blk.text ?? '').trim()) continue;
      if ((blk.text ?? '').toLowerCase().includes(q)) {
        const level = blk.level ?? 1;
        // section body: until the next title with level <= this level
        let endPage = p.page;
        let endBlock = b;
        let terminated = false;
        outer: for (let pj = pi; pj < pages.length; pj++) {
          const bp = pages[pj];
          const from = pj === pi ? b + 1 : 0;
          for (let bb = from; bb < (bp.blocks?.length ?? 0); bb++) {
            const b2 = bp.blocks[bb];
            if (isTitleBlock(b2.type) && (b2.level ?? 1) <= level) {
              endPage = bp.page;
              endBlock = bb - 1;
              terminated = true;
              break outer;
            }
          }
        }
        if (!terminated) {
          // no terminating title: the section runs to the end of the artifact
          const last = pages[pages.length - 1];
          endPage = last.page;
          endBlock = (last.blocks?.length ?? 1) - 1;
        }
        // page span from (p, b) to (endPage, endBlock)
        const span = [];
        for (let pg = p.page; pg <= endPage; pg++) span.push(pg);
        return {
          startPage: p.page, startBlock: b, endPage, endBlock,
          pages: span,
          title: (blk.text ?? '').trim(),
          level,
        };
      }
    }
  }
  return null;
}
