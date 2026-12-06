// Deterministic locator grammar (plan §4.5), aligned with MinerU's page
// model:
//
//   doc:<16hex>/tier:<text|flash|basic>/page:<n>[/block:<k>]
//   doc:<16hex>/tier:<flash|basic>/slide:<n>
//   doc:<16hex>/tier:<flash|basic>/sheet:<name>[/range:<A1spec>]
//   doc:<16hex>/tier:<flash|basic>/table:<n>
//   doc:<16hex>/tier:<flash|basic>/equation:<n>
//   doc:<16hex>/tier:<flash|basic>/figure:<n>
//
// Pages are 1-based (MinerU page_idx + 1); block = in-page reading order
// within that tier's artifact. tier:text is the poppler text layer (v2):
// its blocks are the paragraphs poppler separates with blank lines, or the
// whole page when it emits none. table/equation/figure indices are
// document-order (1-based) across all pages of the tier artifact.
// Sheet names are URL-encoded.
import { DocError } from './util.js';

const DOC_RE = /^doc:([0-9a-f]{16})$/;
const TIER_RE = /^tier:(text|flash|basic|full)$/;
const NUM_PART_RE = /^(page|slide|table|equation|figure):(\d+)$/;
const SHEET_PART_RE = /^sheet:(.+)$/;
const BLOCK_RE = /^block:(\d+)$/;
const SHEET_RANGE_RE = /^range:([A-Z]+\d+:[A-Z]+\d+)$/;

export function decodeLocator(s) {
  if (typeof s !== 'string' || !s) throw new DocError('INVALID_RANGE', 'bad locator: empty');
  const parts = s.split('/');
  if (parts.length < 3 || parts.length > 4) {
    throw new DocError('INVALID_RANGE', `bad locator (need doc/tier/part[/extra]): ${s}`);
  }
  const [d, t, p, extra] = parts;
  const dm = DOC_RE.exec(d);
  if (!dm) throw new DocError('INVALID_RANGE', `bad document id in locator: ${d}`);
  const tm = TIER_RE.exec(t);
  if (!tm) throw new DocError('INVALID_RANGE', `bad tier in locator: ${t}`);
  const out = { doc: dm[1], tier: tm[1] };
  const nm = NUM_PART_RE.exec(p);
  if (nm) {
    out[nm[1]] = Number(nm[2]);
    if (nm[1] === 'page') {
      if (Number(nm[2]) < 1) throw new DocError('INVALID_RANGE', `locator page < 1: ${s}`);
      if (extra) {
        const bm = BLOCK_RE.exec(extra);
        if (!bm) throw new DocError('INVALID_RANGE', `bad block selector: ${extra}`);
        out.block = Number(bm[1]);
      }
    } else if (extra) {
      throw new DocError('INVALID_RANGE', `unexpected selector on ${nm[1]}: ${extra}`);
    }
    return out;
  }
  const sm = SHEET_PART_RE.exec(p);
  if (sm) {
    out.sheet = decodeURIComponent(sm[1]);
    if (!out.sheet) throw new DocError('INVALID_RANGE', `bad sheet name in locator: ${s}`);
    if (extra) {
      const rm = SHEET_RANGE_RE.exec(extra);
      if (!rm) throw new DocError('INVALID_RANGE', `bad sheet range selector: ${extra}`);
      out.sheetRange = rm[1];
    }
    return out;
  }
  throw new DocError('INVALID_RANGE', `bad locator part: ${p}`);
}

export function encodeLocator(loc) {
  if (!loc || typeof loc !== 'object') throw new DocError('INVALID_RANGE', 'bad locator object');
  const doc = String(loc.doc ?? '');
  if (!/^[0-9a-f]{16}$/.test(doc)) throw new DocError('INVALID_RANGE', 'bad document id (need 16 hex)');
  if (!['text', 'flash', 'basic', 'full'].includes(loc.tier)) {
    throw new DocError('INVALID_RANGE', 'bad locator tier (need text|flash|basic)');
  }
  const head = `doc:${doc}/tier:${loc.tier}`;
  let part = null;
  if (Number.isInteger(loc.page)) part = `page:${loc.page}`;
  else if (Number.isInteger(loc.slide)) part = `slide:${loc.slide}`;
  else if (typeof loc.sheet === 'string') part = `sheet:${encodeURIComponent(loc.sheet)}`;
  else if (Number.isInteger(loc.table)) part = `table:${loc.table}`;
  else if (Number.isInteger(loc.equation)) part = `equation:${loc.equation}`;
  else if (Number.isInteger(loc.figure)) part = `figure:${loc.figure}`;
  else throw new DocError('INVALID_RANGE', 'locator needs page/slide/sheet/table/equation/figure');
  let tail = '';
  if (part.startsWith('page:') && Number.isInteger(loc.block)) tail = `/block:${loc.block}`;
  if (part.startsWith('sheet:') && typeof loc.sheetRange === 'string' && loc.sheetRange) {
    tail = `/range:${loc.sheetRange}`;
  }
  return head + '/' + part + tail;
}

// Convenience builder for page/block locators emitted by the projection.
export function pageLocator(docId16, tier, page, block) {
  return encodeLocator({ doc: docId16, tier, page, block });
}
