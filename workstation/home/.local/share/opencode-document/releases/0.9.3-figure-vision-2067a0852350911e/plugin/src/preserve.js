// Content-preservation guard for document edits (R-opt E1).
//
// Library round-trips can silently drop parts they do not model — most
// notably openpyxl, which does not keep charts, images or pivot tables of
// an .xlsx it loads and saves. Before an edited Office file replaces its
// source, the part inventory of the new file is compared with the old one;
// any category that shrinks blocks the write unless the caller states the
// loss is intended (allow_loss).
import { zipCentralDirectoryNames } from './format.js';
import { FORMATS, OOXML_MAIN } from './formats.js';

const CATEGORIES = [
  ['images/media', /^(word|ppt|xl)\/media\//],
  ['charts', /^(word|ppt|xl)\/charts\/chart[^/]*\.xml$/],
  ['embedded objects', /^(word|ppt|xl)\/embeddings\//],
  ['smartart diagrams', /^(word|ppt|xl)\/diagrams\/data[^/]*\.xml$/],
  ['drawings', /^xl\/drawings\/drawing[^/]*\.xml$/],
  ['pivot tables', /^xl\/pivotTables\//],
  ['comments', /^(word\/comments[^/]*\.xml|xl\/comments[^/]*\.xml|ppt\/comments\/[^/]+\.xml|xl\/threadedComments\/)/],
  ['macros (vba)', /vbaProject\.bin$/],
  ['external workbook links', /^xl\/externalLinks\/externalLink\d+\.xml$/],
  ['speaker notes', /^ppt\/notesSlides\/notesSlide[^/]*\.xml$/],
  ['slides', /^ppt\/slides\/slide\d+\.xml$/],
  ['worksheets', /^xl\/worksheets\/sheet\d+\.xml$/],
  ['headers/footers', /^word\/(header|footer)\d*\.xml$/],
  ['footnotes/endnotes', /^word\/(footnotes|endnotes)\.xml$/],
];

// Every OOXML package format, templates and macro variants included (formats.js)
export const OOXML_EXTS = new Set(Object.values(OOXML_MAIN).filter((id) => FORMATS[id] && ['docx', 'xlsx', 'pptx'].includes(FORMATS[id].as)).flatMap((id) => FORMATS[id].exts).filter((e) => e !== 'xlsb'));

/** Part-category counts of an OOXML package (null if not a readable ZIP). */
export function ooxmlInventory(buf) {
  const names = zipCentralDirectoryNames(buf, 50_000);
  if (!names) return null;
  const counts = {};
  for (const [label, re] of CATEGORIES) {
    const n = names.filter((x) => re.test(x)).length;
    if (n) counts[label] = n;
  }
  return counts;
}

/**
 * Compare two inventories. Returns {lost: {category: {before, after}}, ok}.
 */
export function comparePreservation(before, after) {
  const lost = {};
  for (const [k, n] of Object.entries(before ?? {})) {
    const m = after?.[k] ?? 0;
    if (m < n) lost[k] = { before: n, after: m };
  }
  return { lost, ok: Object.keys(lost).length === 0 };
}
