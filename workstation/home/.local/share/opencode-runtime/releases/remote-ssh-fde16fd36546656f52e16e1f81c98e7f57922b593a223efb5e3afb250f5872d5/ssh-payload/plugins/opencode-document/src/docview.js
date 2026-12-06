// Best-available page view from the caches only (v2) — no parsing, no
// sandbox. Used where a whole document is needed at once (search, cite):
// every page comes from the best tier that is already cached:
//
//   flash shard with a real text layer (>= GATE.minChars)  -> flash
//   basic shard (OCR)                                       -> basic
//   flash shard without text                                -> flash
//   poppler text layer                                      -> text
//
// (v1's cachedDocIndex rule: keep the native text layer where it exists and
// overlay OCR only where flash found no text.)
import { buildParseIndex } from './parse-index.js';
import { cachedShardPages, readShardFile } from './cache.js';
import { readPageRecords } from './pdfstore.js';
import { textLayerPage, pageTextOf } from './router.js';
import { layoutKeys } from './background.js';
import { nonWhitespaceCount, GATE } from './gate.js';

const memo = new Map();
const MEMO_DOCS = 2;

/**
 * @param {object} a {sha256, pageCount, title?}
 * @returns {{index, tierOf(page), key, coverage:{text, flash, basic}}}
 */
export async function pdfCachedView({ sha256, pageCount, title = null }) {
  const keys = await layoutKeys(sha256);
  const flashIdx = new Set(await cachedShardPages(keys.flash));
  const basicIdx = new Set(await cachedShardPages(keys.basic));
  const pages = Array.from({ length: pageCount }, (_, i) => i + 1);
  const text = await readPageRecords(sha256, pages);
  const key = `${sha256}|${flashIdx.size}|${basicIdx.size}|${text.size}`;
  if (memo.has(key)) return memo.get(key);

  const tiers = {};
  const middlePages = [];
  for (const pg of pages) {
    const flash = flashIdx.has(pg - 1) ? await readShardFile(keys.flash, pg - 1) : null;
    const flashChars = flash ? nonWhitespaceCount(pageTextOf(flash)) : 0;
    if (flash && flashChars >= GATE.minChars) { tiers[pg] = 'flash'; middlePages.push(flash); continue; }
    const basic = basicIdx.has(pg - 1) ? await readShardFile(keys.basic, pg - 1) : null;
    if (basic) { tiers[pg] = 'basic'; middlePages.push(basic); continue; }
    if (flash) { tiers[pg] = 'flash'; middlePages.push(flash); continue; }
    const rec = text.get(pg);
    if (rec) { tiers[pg] = 'text'; middlePages.push(textLayerPage(rec)); }
  }
  const index = buildParseIndex({ metadata: { document: { page_count: pageCount, title } }, pages: middlePages });
  const coverage = { text: text.size, flash: flashIdx.size, basic: basicIdx.size, pages: pageCount };
  const view = { index, tierOf: (pg) => tiers[pg] ?? 'text', key, coverage, tiers };
  memo.set(key, view);
  if (memo.size > MEMO_DOCS) memo.delete(memo.keys().next().value);
  return view;
}
