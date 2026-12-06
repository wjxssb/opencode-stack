// document_* tools — inspect / read / extract / search / cite / status
// (plan §4.5–§4.6; v2 page store, docs/ARCHITECTURE-v2.md).
//
// Registration follows current/plugins/trace/src/tools.js: each tool is
// { name, description, input, output, options, execute(input, host) } and
// execute returns { title, output, content, metadata }.
//
// Output contract: human-readable Markdown followed by a fenced JSON machine
// block. read/extract results are capped in TOKENS of the calling model
// (budget.js: the family tokenizer from opencode.jsonc, 25 000 by default —
// Claude Code's Read cap); `limit` lowers that budget. Other tools keep the
// v1 byte cap (HARD_CAP_BYTES) for their small results.
// Errors keep the closed plan code set (NOT_FOUND … INVALID_RANGE); full
// stacks go to <data root>/logs/tool-errors.log only.
//
// v2: every PDF operation costs O(pages it needs), never O(document):
//   - page count / outline / page images come from poppler metadata
//   - reads open a page WINDOW sized by the output budget and the measured
//     parse throughput, and continue with a `next` cursor
//   - whole-document work (inspect, search, cite, extract by index) runs
//     within INTERACTIVE_BUDGET_MS and continues in the background
//     (background.js); results state their coverage
import crypto from 'node:crypto';
import fsp from 'node:fs/promises';
import path from 'node:path';

import { MINERU_VERSION, ROOT, CAS_PARSES } from './paths.js';
import { routeDocument } from './router.js';
import { detectFormat } from './format.js';
import { openDocument, openRealpath, isSecretPath } from './open.js';
import {
  assertQuery, listCandidates, cachedDocIndex, indexUnits, textUnits, unitStats, rank, snippet, extOf,
  TEXT_EXTS, TEXT_FILE_MAX_BYTES, SEARCH_DEFAULT_FILES, SEARCH_MAX_FILES,
} from './search.js';
import { getConfigHash, getModelBundleHash } from './configstate.js';
import { decodeLocator, pageLocator } from './locate.js';
import {
  projectMiddle, outlineHint, targetIndex, resolveSection, isTitleBlock, isImageBlock,
  encodeCursor, decodeCursor, HARD_CAP_BYTES, DEFAULT_LIMIT_CHARS,
} from './projection.js';
import { officeStructure, officeSheetCsv } from './office.js';
import { OOXML_FORMATS, ooxmlFacts, sheetCsv, summaryLine } from './ooxml.js';
import { layoutQa, qaLines, PREVIEW_PAGES } from './quality.js';
import { semanticAvailable, unitVectors, queryVector, semanticRank, rrfFuse } from './semantic.js';
import { compareUnits } from './compare.js';
import { figureText, figureOcrAvailable, FIGURE_OCR_MAX_PAGES } from './figureocr.js';
import { planConversion, scriptFor, pipelineMarkdown, pipelineHtml, tempInput, CONVERT_TARGETS } from './convert-tool.js';
import { renderPdfPages, RENDER_MAX_PAGES, RENDER_DPI, RENDER_MAX_EDGE } from './render.js';
import { statusPayload } from './status.js';
import { authorDocument } from './author.js';
import { artifactDir, readManifest, lookupPathIndex, cachedShardPages, readShardFile } from './cache.js';
import { buildParseIndex } from './parse-index.js';
import {
  parsePageRange, serializePages, truncateToBytes,
  DocError, sha256File, sha256Bytes, appendLog, checkCancelled,
} from './util.js';
import { gateFlashPage, GATE } from './gate.js';
import { staticModelCaps } from './modelcaps.js';
import { locateQuote, excerpt, revisionViews } from './cite.js';
import { OFFICE_FORMATS, libreOffice, officeToPdf, pdfPageCount } from './convert.js';
import {
  visualPages, coveredPages, imageContent, prepareImageFile, pageImageEvidence,
  AUTO_MAX_IMAGES, AUTO_MAX_IMAGE_BYTES,
} from './visual.js';
import { DocSession } from './session.js';
import { ensurePdfMeta, ensurePdfPages, cachedPageSet } from './pdfstore.js';
import { INTERACTIVE_BUDGET_MS, estimateMs, model as throughputModel } from './throughput.js';
import { startTextIndex, startLayoutIndex, layoutCoverage } from './background.js';
import { backgroundTasks } from './scheduler.js';
import { pdfCachedView } from './docview.js';
import { loadNotebook, notebookIndex } from './notebook.js';
import { budgetFor, readMaxTokens } from './budget.js';
import { writeSpill, spillNotice } from './spill.js';
import { newResultId, requestKey, unchanged, remember } from './readstate.js';

const str = { type: 'string' };
const schema = (properties, required = []) => ({ type: 'object', properties, required, additionalProperties: false });

const KNOWN_CODES = new Set([
  'NOT_FOUND', 'NOT_REGULAR', 'UNREADABLE', 'SECRET_PATH', 'TOO_LARGE',
  'UNSUPPORTED_FORMAT', 'ENCRYPTED', 'PARSE_FAILED', 'TIMEOUT', 'CANCELLED',
  'SANDBOX_UNAVAILABLE', 'INVALID_TIER', 'INVALID_RANGE',
]);

function structuredError(err) {
  const known = err?.code && (err instanceof DocError || KNOWN_CODES.has(err.code));
  const code = known ? err.code : 'INTERNAL_ERROR';
  // INTERNAL_ERROR = an unexpected JS failure (not a MinerU/sandbox failure):
  // expose only the class name + short reason (≤320 chars); the full stack
  // goes to the logs (logs/tool-errors.log and, when a job is known,
  // logs/<job>.log).
  const message = known
    ? String(err?.message ?? 'unknown error').slice(0, 320)
    : `${err?.name ?? 'Error'}: ${String(err?.message ?? err ?? 'unknown failure').replace(/\s+/g, ' ').trim().slice(0, 300)}`.slice(0, 320);
  return {
    ok: false,
    code,
    message,
    flash_failed: err?.extra?.flash_failed ? String(err.extra.flash_failed) : null,
    ...(err?.extra?.cancel_cleanup ? { cancel_cleanup: err.extra.cancel_cleanup } : {}),
  };
}

async function logToolError(tool, err, jobId = null) {
  try {
    await appendLog(path.join(ROOT, 'logs', 'tool-errors.log'), `[${new Date().toISOString()}] ${tool}\n${err?.stack ?? String(err)}\n\n`);
    if (jobId) {
      await appendLog(path.join(ROOT, 'logs', `${jobId}.log`), `[${new Date().toISOString()}] ${tool} failure:\n${err?.stack ?? String(err)}\n`);
    }
  } catch { /* best effort */ }
}

function progressFor(host) {
  return (message) => {
    try { if (typeof host?.progress === 'function') host.progress(String(message).slice(0, 200)); } catch { /* optional */ }
  };
}

// ---------------------------------------------------------------------------
// open + format sniff
// ---------------------------------------------------------------------------

async function openAndDetect(requested, locationDir) {
  const prepared = await openDocument(requested, { locationDir });
  const { fd, st } = prepared;
  const headSize = Math.min(256 * 1024, st.size);
  const head = Buffer.allocUnsafe(headSize);
  const r1 = await fd.read({ buffer: head, offset: 0, length: headSize, position: 0 });
  const headBuf = head.subarray(0, r1.bytesRead);
  let tailBuf = null;
  if (st.size > 256 * 1024) {
    const tailSize = Math.min(384 * 1024, st.size - headSize);
    const tail = Buffer.allocUnsafe(tailSize);
    const r2 = await fd.read({ buffer: tail, offset: 0, length: tailSize, position: st.size - tailSize });
    tailBuf = tail.subarray(0, r2.bytesRead);
  }
  const format = detectFormat(headBuf, prepared.filename, tailBuf);
  return { ...prepared, format };
}

// One DocSession per tool call: identity from the path index, staging only
// when a sandboxed run needs the bytes, scratch released on every exit path.
async function withDoc(input, deps, report, fn, host = null) {
  const prepared = await openAndDetect(input.path, deps.locationDir);
  const session = new DocSession(prepared, { progress: report, signal: host?.signal });
  session.hostSessionID = typeof host?.sessionID === 'string' ? host.sessionID : null;
  try {
    return await fn(prepared, session);
  } finally {
    await session.close();
  }
}

async function runRoute(prepared, session, { tier, rangeSpec, deadline = null }, report, route = routeDocument) {
  const [configHash, modelBundleHash] = await Promise.all([getConfigHash(), getModelBundleHash()]);
  return route({
    fd: prepared.fd, st: prepared.st, realpath: prepared.realpath, filename: prepared.filename,
    format: prepared.format,
    tier: tier ?? 'auto',
    rangeSpec: rangeSpec ?? 'all',
    configHash, modelBundleHash,
    progress: report,
    session, deadline, signal: session.signal,
  });
}

const budgetDeadline = () => Date.now() + INTERACTIVE_BUDGET_MS();

function docRef(prepared, sha256, pageCount, session = null) {
  return { realpath: prepared.realpath, filename: prepared.filename, format: prepared.format, sha256, pageCount, sessionID: session?.hostSessionID ?? null };
}

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

function pageTierOf(res) {
  const basic = Array.isArray(res.pages_by_tier?.basic) ? res.pages_by_tier.basic : [];
  return (pg) => res.page_tiers?.[pg] ?? (basic.includes(pg) ? 'basic' : 'flash');
}

// `limit`: token budget for the text of one result (default and maximum:
// the read cap, budget.js — Claude Code's 25 000 tokens)
function normalizeLimit(v, maxTokens = readMaxTokens()) {
  if (v == null) return maxTokens;
  if (!Number.isInteger(v) || v < 1) throw new DocError('INVALID_RANGE', 'limit must be a positive integer (tokens)');
  return Math.min(v, maxTokens);
}

function collectTitles(index, max) {
  const out = [];
  for (const p of index?.pages ?? []) {
    for (const b of p.blocks ?? []) {
      if (isTitleBlock(b.type) && (b.text ?? '').trim()) {
        out.push(`${b.text.trim()} [${p.page}]`);
        if (out.length >= max) return out;
      }
    }
  }
  return out;
}

function estimateBytes(index, docId16, pages, tierOf) {
  const wanted = new Set(pages);
  let n = 0;
  for (const p of index.pages) {
    if (!wanted.has(p.page)) continue;
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      const body = blk.type === 'table' ? (blk.table_html ?? '') : (blk.text ?? '');
      if (!body) continue;
      n += Buffer.byteLength(`[${pageLocator(docId16, tierOf(p.page), p.page, b)}]\n${body}\n\n`, 'utf8');
    }
  }
  return n;
}

function estimateTokens(index, docId16, pages, tierOf, count) {
  const wanted = new Set(pages);
  let n = 0;
  for (const p of index.pages) {
    if (!wanted.has(p.page)) continue;
    for (let b = 0; b < (p.blocks?.length ?? 0); b++) {
      const blk = p.blocks[b];
      const body = blk.type === 'table' ? (blk.table_html ?? '') : (blk.text ?? '');
      if (body) n += count(`[${pageLocator(docId16, tierOf(p.page), p.page, b)}]\n${body}\n\n`);
    }
  }
  return n;
}

function decodeEntities(s) {
  return s
    .replace(/&nbsp;/g, ' ')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&apos;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

function htmlCells(html) {
  const rows = [];
  for (const m of String(html).matchAll(/<tr[^>]*>([\s\S]*?)<\/tr>/gi)) {
    const cells = [];
    for (const c of m[1].matchAll(/<t[hd][^>]*>([\s\S]*?)<\/t[hd]>/gi)) {
      cells.push(decodeEntities(c[1].replace(/<[^>]*>/g, '').trim()));
    }
    rows.push(cells);
  }
  return rows;
}

function tableToMarkdown(html) {
  const rows = htmlCells(html).filter((r) => r.some((c) => c !== ''));
  if (!rows.length) return '(empty table)';
  const width = Math.max(...rows.map((r) => r.length));
  const norm = rows.map((r) => {
    const c = r.map((x) => String(x ?? '').replace(/\s+/g, ' ').trim());
    while (c.length < width) c.push('');
    return c;
  });
  const out = ['| ' + norm[0].join(' | ') + ' |', '|' + norm[0].map(() => ' --- |').join('')];
  for (const r of norm.slice(1)) out.push('| ' + r.join(' | ') + ' |');
  return out.join('\n');
}

function tableToCsv(html) {
  const rows = htmlCells(html).filter((r) => r.some((c) => c !== ''));
  if (!rows.length) return '';
  const esc = (c) => (/[",\n]/.test(c) ? `"${c.replace(/"/g, '""')}"` : c);
  return rows.map((r) => r.map((c) => esc(c ?? '')).join(',')).join('\n');
}

async function manifestSha256(cacheKey) {
  if (!cacheKey) return null;
  try {
    return sha256Bytes(await fsp.readFile(path.join(artifactDir(cacheKey), 'manifest.json')));
  } catch { return null; }
}

async function buildMetadataDocument(res, { range, locators = [], next = null, truncated = false } = {}) {
  const cacheKey = res.cache?.flash?.key ?? res.cache?.basic?.key ?? null;
  return {
    schema: 1,
    document_id: `doc:${res.source_sha256.slice(0, 16)}`,
    sha256: res.source_sha256,
    format: res.format,
    parser: 'mineru',
    parser_version: MINERU_VERSION,
    config_hash: await getConfigHash(),
    model_bundle_hash: await getModelBundleHash(),
    tier_requested: res.tier_requested,
    pages_by_tier: res.pages_by_tier,
    fallback: res.fallback,
    range: range ?? 'all',
    locators: locators.slice(0, 64),
    cache: { key: cacheKey, hit: res.cache?.flash?.hit ?? false },
    artifact: { key: cacheKey, manifest_sha256: await manifestSha256(cacheKey) },
    truncated,
    next,
    job: res.job,
  };
}

// Retained earlier artifact for the same document (parser-version change):
// scan artifact manifests for source_sha256 matching the locator's doc id.
// Retained earlier artifact for the same document (parser-version change):
// scan artifact manifests for source_sha256 matching the locator's doc id.
// v1 artifacts carry middle.json; v2 artifacts are per-page shards.
async function findOldArtifact(doc16) {
  let entries;
  try { entries = await fsp.readdir(CAS_PARSES); } catch { return null; }
  let scanned = 0;
  for (const name of entries) {
    if (scanned++ >= 64) break;
    let man = null;
    try { man = await readManifest(name); } catch { continue; }
    const sha = man?.meta?.source_sha256 ?? man?.source_sha256;
    if (typeof sha !== 'string' || !sha.startsWith(doc16)) continue;
    const tier = man.meta?.tier ?? man.tier ?? 'flash';
    try {
      const middle = JSON.parse(await fsp.readFile(path.join(artifactDir(name), 'middle.json'), 'utf8'));
      return { key: name, index: buildParseIndex(middle), tier };
    } catch { /* v2 shards */ }
    const idx = await cachedShardPages(name);
    if (!idx.length) continue;
    const pages = (await Promise.all(idx.map((i) => readShardFile(name, i)))).filter(Boolean);
    return { key: name, index: buildParseIndex({ pages }), tier };
  }
  return null;
}

// Pages whose text layer is empty over an image (the gate's needs_ocr rule
// with no flash text), from poppler records.
function ocrNeeding(records) {
  const needing = [];
  for (const [pg, r] of records) {
    const g = gateFlashPage({
      text: '', popplerChars: r.chars ?? 0, imageCount: r.images ?? 0, imageCoverage: r.image_coverage ?? 0,
    });
    if (!g.pass && g.reasons.includes('needs_ocr')) needing.push(pg);
  }
  return needing.sort((a, b) => a - b);
}

// PDF bookmarks as an outline (bounded).
function bookmarkOutline(outline, max = 40) {
  const lines = outline.slice(0, max).map((o) => `${'  '.repeat(Math.min(o.level - 1, 5))}- ${o.title}${o.page ? ` [p.${o.page}]` : ''}`);
  if (outline.length > max) lines.push(`… ${outline.length - max} more bookmark(s); document_read { path, query: "<title>" } reads any of them`);
  return lines.join('\n');
}

// Section by bookmark: the first bookmark whose title contains the query runs
// to the page before the next bookmark of the same or a higher level (or to
// the end of the document).
export function bookmarkSection(outline, query, pageCount) {
  const q = String(query ?? '').trim().toLowerCase();
  if (!q || !Array.isArray(outline)) return null;
  const i = outline.findIndex((o) => o.page && o.title.toLowerCase().includes(q));
  if (i < 0) return null;
  const b = outline[i];
  let end = pageCount;
  for (let j = i + 1; j < outline.length; j++) {
    const o = outline[j];
    if (o.page && o.level <= b.level) { end = Math.max(b.page, o.page - 1); break; }
  }
  return {
    title: b.title, level: b.level, startPage: b.page, endPage: end,
    pages: Array.from({ length: end - b.page + 1 }, (_, k) => b.page + k), source: 'bookmarks',
  };
}

// Pages of `tail` (in order) that one read call covers: stop once the text
// layer holds `limitTokens` tokens (the model's tokenizer), or once the estimated parse time of
// the pages not parsed yet (throughput.js) would exceed the interactive
// budget. Always at least one page.
async function readWindow(session, meta, tail, limitTokens, tier, count) {
  const budget = INTERACTIVE_BUDGET_MS();
  const [fm, bm] = await Promise.all([throughputModel('flash'), throughputModel('basic')]);
  const covered = tier === 'basic' ? new Set() : (await layoutCoverage(meta.sha256)).covered;
  const W = [];
  let chars = 0;
  let cost = 0;
  let flashStarted = false;
  let basicStarted = false;
  for (let i = 0; i < tail.length; i += 64) {
    const slice = tail.slice(i, i + 64);
    const recs = (await ensurePdfPages(session, meta, slice)).records;
    for (const pg of slice) {
      const r = recs.get(pg);
      const needFlash = tier !== 'basic' && !covered.has(pg);
      const needOcr = tier === 'basic' || (tier === 'auto' && (r?.chars ?? 0) < GATE.minChars && (r?.images ?? 0) > 0);
      let add = 0;
      if (needFlash) add += fm.b + (flashStarted ? 0 : fm.a);
      if (needOcr) add += bm.b + (basicStarted ? 0 : bm.a);
      if (W.length && cost + add > budget) return W;
      W.push(pg);
      cost += add;
      flashStarted ||= needFlash;
      basicStarted ||= needOcr;
      chars += r?.text ? count(r.text) : 0;
      if (chars >= limitTokens) return W;
    }
  }
  return W;
}

// OOXML facts for an already-routed document (cached by content; staged
// again only when the cache was cleared)
async function factsFor(prepared, sha256, signal) {
  if (!OOXML_FORMATS.has(prepared.format.format) || !sha256) return null;
  const o = await openRealpath(prepared.realpath);
  const session = new DocSession({ ...prepared, fd: o.fd, st: o.st }, { signal });
  try {
    const staged = await session.stage();
    return await ooxmlFacts({ stagedPath: staged.staged, sha256, ext: prepared.format.ext, signal });
  } catch (e) { if (e?.code === 'CANCELLED') throw e; return null; } finally { await session.close(); await o.fd.close().catch(() => {}); }
}

function ooxmlLine(summary) {
  if (!summary) return null;
  if (summary.error) return `- warning: Office package facts unavailable (${summary.error}); revisions/comments/formulas may be missing`;
  const line = summaryLine(summary);
  return line ? `- ${line}` : null;
}

async function officeStructurePass(prepared, format, signal) {
  const o = await openRealpath(prepared.realpath);
  return officeStructure({ fd: o.fd, st: o.st, ext: prepared.format.ext, format, signal });
}

async function verifyRefresh(prepared) {
  const sha256 = await sha256File(prepared.realpath);
  const idx = await lookupPathIndex(prepared.realpath, prepared.st);
  return {
    sha256,
    bytes: prepared.st.size,
    drift: idx?.sha256 ? idx.sha256 !== sha256 : null, // null = no prior index entry
  };
}

// `attachments` are tool-result image parts ({type:'file', uri:data:…}) —
// the text part stays within HARD_CAP_BYTES; images ride alongside it the
// way the built-in read tool returns images and PDFs.
function toolResult(title, markdown, machine, metadata, attachments = [], budget = null) {
  const json = '```json\n' + JSON.stringify(machine, null, 2) + '\n```';
  let text = markdown + '\n\n' + json;
  let overflowTokens = 0;
  if (budget) {
    // token cap of the calling model (budget.js); keep the machine block
    // intact and cut the Markdown to what still fits
    const { count } = budget.counter;
    const total = count(text);
    if (total > budget.maxTokens) {
      overflowTokens = total - budget.maxTokens;
      const room = budget.maxTokens - count(json) - count('\n…(truncated)\n\n');
      let lo = 0;
      let hi = markdown.length;
      while (lo < hi) {
        const mid = Math.ceil((lo + hi) / 2);
        if (count(markdown.slice(0, mid)) <= room) lo = mid; else hi = mid - 1;
      }
      text = markdown.slice(0, lo) + '\n…(truncated)\n\n' + json;
    }
  } else if (Buffer.byteLength(text, 'utf8') > HARD_CAP_BYTES) {
    // keep the machine block intact; cut the Markdown to the byte budget
    const cut = Math.max(512, HARD_CAP_BYTES - Buffer.byteLength(json, 'utf8') - 48);
    text = truncateToBytes(markdown, cut).text + '\n…(truncated)\n\n' + json;
  }
  const content = attachments.length ? [{ type: 'text', text }, ...attachments] : text;
  // A budgeted result enforces its own cap (tokens of the model, overflow
  // saved to a file) — declaring `truncated` tells the host to skip its
  // generic 2000-line / 50 KiB cut (core tool-output.ts), which would drop
  // the middle of a CJK result and its machine block. Claude Code likewise
  // lets Read enforce its own 25k-token limit.
  if (budget) {
    metadata = {
      ...metadata,
      truncated: Boolean(machine?.truncated || machine?.next || overflowTokens > 0),
      ...(machine?.spill?.path ? { outputPath: machine.spill.path } : {}),
    };
  }
  const result = { title, output: text, content, metadata };
  // how far the untruncated result was over the token cap (callers that can
  // re-project with a smaller text budget use it; never sent to the host)
  Object.defineProperty(result, 'overflowTokens', { value: overflowTokens, enumerable: false });
  return result;
}

const toolResultB = (budget, title, md, machine, metadata, attachments = []) => toolResult(title, md, machine, metadata, attachments, budget);

// Claude Code parity ("File unchanged since last read …"): the same read,
// whose result is still in the model's context (readstate.js).
function unchangedResult(filename, priorId) {
  const md = [
    `### document_read — ${filename} (unchanged)`,
    '',
    `Document unchanged since your last document_read of this exact request: result ${priorId} earlier in this conversation is still current — refer to it instead of re-reading. (Pass fresh:true only if you no longer have it.)`,
  ].join('\n');
  return toolResult(`document_read — ${filename} (unchanged)`, md, { ok: true, tool: 'document_read', unchanged: true, result_id: priorId }, { document: null, unchanged: true });
}

// Text of a tool result regardless of attachments (tests, auto-inspect).
export function resultText(res) {
  if (typeof res?.content === 'string') return res.content;
  if (Array.isArray(res?.content)) return res.content.filter((c) => c?.type === 'text').map((c) => c.text).join('\n');
  return String(res?.output ?? '');
}

const NO_IMAGE_NOTE = 'the current model does not accept image input — the host replaces attached images with a notice; rely on the text';

function validateTier(tier) {
  if (!['auto', 'flash', 'basic'].includes(tier)) {
    throw new DocError('INVALID_TIER', `tier must be auto|flash|basic (got ${tier}); standard/advanced/VLM are intentionally disabled`);
  }
  return tier;
}

// ---------------------------------------------------------------------------
// document_inspect
// ---------------------------------------------------------------------------

async function execInspect(input, host, deps) {
  const report = progressFor(host);
  return withDoc(input, deps, report, async (prepared, session) => {
    if (prepared.format.format === 'notebook') return inspectNotebook(prepared);
    if (prepared.format.format === 'pdf') return inspectPdf(input, prepared, session, report, deps);
    return inspectOther(input, prepared, session, report, deps);
  }, host);
}

async function inspectNotebook(prepared) {
  const nbd = await loadNotebook(prepared.fd, prepared.st);
  const { index, images, cells } = notebookIndex(nbd);
  const doc16 = nbd.sha256.slice(0, 16);
  const kinds = { code: 0, markdown: 0, raw: 0 };
  let errors = 0;
  for (const c of nbd.nb.cells) {
    kinds[c.cell_type] = (kinds[c.cell_type] ?? 0) + 1;
    errors += (c.outputs ?? []).filter((o) => o.output_type === 'error').length;
  }
  const machine = {
    ok: true, tool: 'document_inspect', document_id: `doc:${doc16}`, sha256: nbd.sha256,
    filename: prepared.filename, format: 'notebook', size_bytes: prepared.st.size, language: nbd.language,
    page_count: cells, cells: kinds, image_outputs: images.length, error_outputs: errors,
  };
  const md = [
    `### document_inspect — ${prepared.filename} (notebook)`,
    '',
    `- doc:${doc16} · ${cells} cells (code ${kinds.code}, markdown ${kinds.markdown}${kinds.raw ? `, raw ${kinds.raw}` : ''}) · ${nbd.language}`,
    `- outputs: ${images.length} image(s)${errors ? ` · ${errors} error(s)` : ''}`,
    '',
    'Outline:',
    outlineHint(index, doc16, 'text', [], null).slice(0, 2000),
    '',
    'Suggested:',
    `- document_read { path: "${prepared.realpath}", range: "1-${Math.min(10, cells)}" }`,
  ].join('\n');
  return toolResult(`document_inspect — ${prepared.filename}`, md, machine, { document: { schema: 1, document_id: `doc:${doc16}`, sha256: nbd.sha256, format: 'notebook', op: 'inspect' } });
}

function layoutCounts(index, doc16, tierOf) {
  const layoutPages = new Set(index.pages.filter((p) => tierOf(p.page) !== 'text').map((p) => p.page));
  const sub = { ...index, pages: index.pages.filter((p) => layoutPages.has(p.page)) };
  return {
    blocks: sub.pages.reduce((n, p) => n + (p.blocks?.length ?? 0), 0),
    tables: targetIndex(sub, doc16, 'flash', 'table').length,
    equations: targetIndex(sub, doc16, 'flash', 'equation').length,
    figures: targetIndex(sub, doc16, 'flash', 'figure').length,
  };
}

async function inspectPdf(input, prepared, session, report, deps) {
  const deadline = budgetDeadline();
  const meta = await ensurePdfMeta(session);
  const N = meta.page_count;
  const sha = await session.sha256();
  const doc16 = sha.slice(0, 16);
  const all = Array.from({ length: N }, (_, i) => i + 1);
  const warnings = [];

  // text layer + signals for every page, within the budget
  const text = await ensurePdfPages(session, meta, all, { deadline });
  const textTask = text.pending.length ? startTextIndex(docRef(prepared, sha, N, session)) : null;
  const textDone = all.filter((pg) => !text.pending.includes(pg));

  // layout (flash, never OCR): parsed here only when all of what is missing
  // fits in what is left of the budget (small documents, v1 behavior);
  // otherwise answer from the cache now and leave it to the background task
  const cov0 = await layoutCoverage(sha);
  const missingLayout = N - cov0.covered.size;
  const fits = textDone.length === N
    && (missingLayout === 0 || (await estimateMs('flash', missingLayout)) <= deadline - Date.now());
  let res = null;
  let index;
  let tierOf;
  if (fits) {
    res = await runRoute(prepared, session, { tier: 'flash', rangeSpec: 'all', deadline }, report, deps.route);
    for (const w of res.warnings) if (!/^layout analysis pending/.test(w)) warnings.push(w);
    index = res.index;
    tierOf = pageTierOf(res);
  } else {
    const view = await pdfCachedView({ sha256: sha, pageCount: N, title: meta.title });
    index = view.index;
    tierOf = view.tierOf;
  }
  const cov = await layoutCoverage(sha);
  const layoutPending = N - cov.covered.size;
  const layoutTask = layoutPending > 0 ? startLayoutIndex(docRef(prepared, sha, N, session)) : null;
  const counts = { pages: N, ...layoutCounts(index, doc16, tierOf) };

  let refresh = null;
  if (input.refresh === true) {
    refresh = await verifyRefresh(prepared);
    if (refresh.drift === true) warnings.push('file changed since last use: sha256 differs from the cached source record');
  }
  const needing = ocrNeeding(text.records);
  const outlineSource = meta.outline?.length ? 'bookmarks' : 'layout_titles';
  const outline = outlineSource === 'bookmarks'
    ? bookmarkOutline(meta.outline)
    : outlineHint(index, doc16, tierOf, [], null).slice(0, 2000);
  const firstSection = meta.outline?.find((o) => o.page)?.title ?? null;
  const suggested = [
    `document_read { path: "${input.path}", range: "1-${Math.min(3, N)}" }`,
    firstSection ? `document_read { path: "${input.path}", query: "${firstSection.replace(/"/g, '\\"').slice(0, 60)}" }` : null,
    `document_search { path: "${input.path}", query: "<words>" }`,
    counts.tables ? `document_extract { path: "${input.path}", kind: "table", index: 1 }` : null,
    `document_read { path: "${input.path}", view: "image", range: "1-${Math.min(AUTO_MAX_IMAGES, N)}" }`,
  ].filter(Boolean);
  const coverage = {
    text_layer: { pages: textDone.length, of: N, background: textTask ? textTask.state : null },
    layout: { analyzed: cov.parsed, failed: cov.failed, of: N, background: layoutTask ? layoutTask.state : null },
  };
  const machine = {
    ok: true, tool: 'document_inspect',
    document_id: `doc:${doc16}`,
    sha256: sha,
    filename: prepared.filename,
    format: 'pdf',
    size_bytes: prepared.st.size,
    page_count: N,
    pdf: {
      title: meta.title, author: meta.author, creator: meta.creator, producer: meta.producer,
      pdf_version: meta.pdf_version, tagged: meta.tagged, page_size_pt: meta.page_size_pt,
    },
    counts,
    counts_cover_layout_pages: cov.parsed,
    pages_needing_ocr: needing,
    outline_source: outlineSource,
    outline_entries: meta.outline?.length ?? 0,
    coverage,
    office: null,
    cache: res?.cache ?? null,
    refresh,
    warnings,
    job: res?.job ?? session.jobId,
    suggested,
  };
  const md = [
    `### document_inspect — ${prepared.filename}`,
    '',
    `- doc:${doc16} · sha256 \`${sha.slice(0, 16)}…${sha.slice(-8)}\` · pdf ${meta.pdf_version ?? ''} · ${Math.round(prepared.st.size / 1024)} KiB`,
    `- pages: ${N}${meta.title ? ` · title: ${meta.title}` : ''}${meta.author ? ` · author: ${meta.author}` : ''}${meta.creator ? ` · creator: ${meta.creator}` : ''}`,
    `- outline: ${outlineSource === 'bookmarks' ? `${meta.outline.length} bookmark(s)` : 'no bookmarks; titles from layout analysis'}`,
    `- text layer: ${textDone.length}/${N} pages${text.pending.length ? ' — continuing in the background (document_status { path } shows progress)' : ''}`,
    needing.length ? `- pages_needing_ocr: ${serializePages(needing)} (no text layer; tier auto OCRs them when read)` : null,
    `- layout (tables/figures/equations/titles): ${cov.parsed}/${N} pages analyzed${cov.failed ? `, ${cov.failed} failed (served from the text layer)` : ''}${layoutPending > 0 ? ' — continuing in the background' : ''}`,
    `- counts over analyzed pages: blocks ${counts.blocks} · tables ${counts.tables} · equations ${counts.equations} · figures ${counts.figures}`,
    refresh
      ? `- refresh: re-hashed ${refresh.bytes} bytes${refresh.drift ? ' — DRIFT: content changed since last use' : refresh.drift === null ? '' : ' — matches cached record'}`
      : null,
    ...warnings.map((w) => `- warning: ${w}`),
    '',
    'Outline:',
    outline || '(none)',
    '',
    'Suggested:',
    ...suggested.map((s) => `- ${s}`),
  ].filter((l) => l !== null).join('\n');
  return toolResult(`document_inspect — ${prepared.filename}`, md, machine, {
    document: await buildMetadataDocument(
      res ?? { source_sha256: sha, format: 'pdf', tier_requested: 'flash', pages_by_tier: null, fallback: null, cache: {}, job: session.jobId },
      { range: 'all' },
    ),
  });
}

async function inspectOther(input, prepared, session, report, deps) {
  const res = await runRoute(prepared, session, { tier: 'flash', rangeSpec: 'all' }, report, deps.route);
  const doc16 = res.source_sha256.slice(0, 16);
  const warnings = [...res.warnings];
  const counts = {
    pages: res.page_count ?? (res.index?.pages?.length ?? 0),
    blocks: (res.index?.pages ?? []).reduce((n, p) => n + (p.blocks?.length ?? 0), 0),
    tables: targetIndex(res.index, doc16, 'flash', 'table').length,
    equations: targetIndex(res.index, doc16, 'flash', 'equation').length,
    figures: targetIndex(res.index, doc16, 'flash', 'figure').length,
  };
  let office = null;
  if (['docx', 'pptx', 'xlsx'].includes(prepared.format.format)) {
    office = await officeStructurePass(prepared, prepared.format.format, session.signal);
  }
  let refresh = null;
  if (input.refresh === true) {
    refresh = await verifyRefresh(prepared);
    if (refresh.drift === true) warnings.push('file changed since last use: sha256 differs from the cached source record');
  }
  const outline = outlineHint(res.index, doc16, 'flash', [], null).slice(0, 2000);
  const suggested = [
    `document_read { path: "${input.path}" }`,
    counts.tables ? `document_extract { path: "${input.path}", kind: "table", index: 1 }` : null,
    `document_status { job: "${res.job}" }`,
  ].filter(Boolean);
  const machine = {
    ok: true, tool: 'document_inspect',
    document_id: `doc:${doc16}`,
    sha256: res.source_sha256,
    filename: prepared.filename,
    format: prepared.format.format,
    size_bytes: prepared.st.size,
    page_count: counts.pages || null,
    counts,
    pages_needing_ocr: null,
    office: office ? { format: office.format, slides: office.slides, sheets: office.sheets, titles: office.titles.slice(0, 40) } : null,
    ooxml: res.index?.ooxml ?? null,
    cache: res.cache,
    refresh,
    warnings,
    job: res.job,
    suggested,
  };
  const md = [
    `### document_inspect — ${prepared.filename}`,
    '',
    `- ${machine.document_id} · sha256 \`${res.source_sha256.slice(0, 16)}…${res.source_sha256.slice(-8)}\` · ${prepared.format.format} · ${Math.round(prepared.st.size / 1024)} KiB`,
    `- pages: ${counts.pages ?? '?'} · blocks: ${counts.blocks} · tables: ${counts.tables} · equations: ${counts.equations} · figures: ${counts.figures}`,
    office?.slides?.length ? `- slides: ${office.slides.map((s) => `${s.n} "${s.name.slice(0, 40)}"`).join(' · ')}` : null,
    office?.sheets?.length ? `- sheets: ${office.sheets.map((s) => `${s.name}${s.range ? ` (${s.range})` : ''}`).join(' · ')}` : null,
    ooxmlLine(res.index?.ooxml),
    `- cache: flash ${res.cache?.flash?.hit ? 'hit' : 'parsed'}`,
    refresh
      ? `- refresh: re-hashed ${refresh.bytes} bytes${refresh.drift ? ' — DRIFT: content changed since last use' : refresh.drift === null ? '' : ' — matches cached record'}`
      : null,
    ...warnings.map((w) => `- warning: ${w}`),
    '',
    'Outline:',
    outline,
    '',
    'Suggested:',
    ...suggested.map((s) => `- ${s}`),
  ].filter((l) => l !== null).join('\n');
  return toolResult(`document_inspect — ${prepared.filename}`, md, machine, {
    document: await buildMetadataDocument(res, { range: 'all' }),
  });
}

// ---------------------------------------------------------------------------
// document_read
// ---------------------------------------------------------------------------

// view=image for PDFs: page images straight from poppler (page count from
// the metadata — no parse). Claude Code parity: JPEG, 100 DPI, ≤20 pages.
async function readImage(prepared, session, input, report, caps) {
  const meta = await ensurePdfMeta(session);
  const N = meta.page_count;
  const sha = await session.sha256();
  const doc16 = sha.slice(0, 16);
  const pages = input.range
    ? parsePageRange(input.range, N).pages
    : Array.from({ length: Math.min(AUTO_MAX_IMAGES, N) }, (_, i) => i + 1);
  if (pages.length > RENDER_MAX_PAGES) {
    throw new DocError('INVALID_RANGE', `view=image renders at most ${RENDER_MAX_PAGES} pages per call (got ${pages.length}); split the range`);
  }
  report(`rendering pages ${serializePages(pages)} (sandbox pdftoppm)`);
  const rendered = await renderPdfPages({ st: prepared.st, sha16: doc16, pages, session, pageSizePt: meta.page_size_pt });
  const warnings = [...session.warnings];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`, source_sha256: sha,
    page_count: N,
    pages,
    images: rendered.images.map((im) => ({
      ...pageImageEvidence(im, sha, prepared.realpath), path: im.path,
    })),
    images_attached: rendered.images.map((im) => im.page),
    model_supports_image: caps.supportsImage,
    next: null,
    warnings,
    job: session.jobId,
  };
  const md = [
    `### document_read — ${prepared.filename} (view: image)`,
    '',
    `- pages ${serializePages(pages)} of ${N} attached as images (JPEG ${RENDER_DPI} DPI, ≤${RENDER_MAX_EDGE} px); locators: ${pages.slice(0, 8).map((pg) => pageLocator(doc16, 'text', pg)).join(' · ')}${pages.length > 8 ? ' · …' : ''}`,
    ...rendered.images.map((im) => `- page ${im.page}: ${im.width}×${im.height} @ ${im.dpi} dpi, ${Math.round(im.bytes / 1024)} KiB`),
    ...warnings.map((w) => `- warning: ${w}`),
  ].join('\n');
  const attachments = await imageContent(rendered.images.map((im) => ({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} page ${im.page}${path.extname(im.path)}` })));
  const document = await buildMetadataDocument(
    { source_sha256: sha, format: 'pdf', tier_requested: 'image', pages_by_tier: null, fallback: null, cache: {}, job: session.jobId },
    { range: input.range ?? serializePages(pages) },
  );
  document.images_attached = machine.images_attached;
  document.image_evidence = machine.images;
  document.model_supports_image = caps.supportsImage;
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, { document }, attachments);
}

// Office documents: LibreOffice (sandboxed, cached) -> PDF -> page images.
async function renderOfficePages(realpath, ext, pages, signal) {
  const o = await openRealpath(realpath);
  const conv = await officeToPdf({ fd: o.fd, ext, signal });
  const total = await pdfPageCount(conv.pdfPath, signal);
  let want;
  if (pages === 'first') want = Array.from({ length: Math.min(RENDER_MAX_PAGES, total ?? 1) }, (_, i) => i + 1);
  else if (typeof pages === 'string') want = parsePageRange(pages, total ?? 1).pages;
  else want = pages;
  if (want.length > RENDER_MAX_PAGES) throw new DocError('INVALID_RANGE', `view=image renders at most ${RENDER_MAX_PAGES} pages per call (got ${want.length})`);
  const bad = want.filter((pg) => total != null && pg > total);
  if (bad.length) throw new DocError('INVALID_RANGE', `page(s) ${bad.join(',')} beyond the rendered document (${total} page(s))`);
  const p = await openRealpath(conv.pdfPath);
  const rendered = await renderPdfPages({ fd: p.fd, st: p.st, realpath: conv.pdfPath, sha16: `${conv.sha256.slice(0, 16)}o`, pages: want, signal });
  return { ...conv, total, rendered };
}

async function readOfficeImage(prepared, input, report, caps, signal) {
  try { await prepared.fd.close(); } catch { /* reopened below */ }
  const lo = await libreOffice({ signal });
  if (!lo.available) throw new DocError('OFFICE_RENDER_UNAVAILABLE', 'page images of Office documents need LibreOffice (headless), which is not installed; use view:"text"');
  const pages = input.range ? String(input.range) : 'first';
  report(`LibreOffice → PDF → page images (sandbox)`);
  const r = await renderOfficePages(prepared.realpath, prepared.format.ext, pages, signal);
  const doc16 = r.sha256.slice(0, 16);
  const unit = prepared.format.format === 'pptx' || prepared.format.format === 'odp' || prepared.format.format === 'ppt' ? 'slide' : 'page';
  const warnings = [];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`, sha256: r.sha256, format: prepared.format.format,
    rendered_via: `LibreOffice ${r.version} (PDF export)`, rendered_pages_total: r.total,
    pages: r.rendered.images.map((im) => im.page),
    images: r.rendered.images.map((im) => ({ ...pageImageEvidence(im, r.sha256, prepared.realpath), path: im.path })),
    images_attached: r.rendered.images.map((im) => im.page),
    model_supports_image: caps.supportsImage,
    warnings,
  };
  const md = [
    `### document_read — ${prepared.filename} (view: image)`,
    '',
    `- ${unit}s ${machine.pages.join(',')} of ${r.total ?? '?'} attached as images (rendered by LibreOffice ${r.version}; layout may differ slightly from Microsoft Office)`,
    ...r.rendered.images.map((im) => `- ${unit} ${im.page}: ${im.width}×${im.height}, ${Math.round(im.bytes / 1024)} KiB`),
    ...warnings.map((w) => `- warning: ${w}`),
  ].join('\n');
  const attachments = await imageContent(r.rendered.images.map((im) => ({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} ${unit} ${im.page}${path.extname(im.path)}` })));
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, {
    document: {
      schema: 1, document_id: `doc:${doc16}`, sha256: r.sha256, format: prepared.format.format, op: 'view',
      rendered_via: `libreoffice-${r.version}`, images_attached: machine.images_attached, image_evidence: machine.images, model_supports_image: caps.supportsImage,
    },
  }, attachments);
}

// Standalone image files for a vision-capable model: the (downscaled)
// image itself, no OCR. Text-only models keep the OCR path (view=text).
async function readImageFile(prepared, input, report, caps) {
  report('preparing image (sandbox, ≤2000 px, ≤3.75 MB — Claude Code limits)');
  let img;
  try {
    img = await prepareImageFile({ fd: prepared.fd, ext: prepared.format.ext });
  } finally {
    try { await prepared.fd.close(); } catch { /* consumed */ }
  }
  const doc16 = img.sha256.slice(0, 16);
  const warnings = [];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`,
    sha256: img.sha256,
    format: 'image',
    image: { src_format: img.src_format ?? null, src_width: img.src_w ?? null, src_height: img.src_h ?? null, width: img.w ?? null, height: img.h ?? null, mime: img.mime, bytes: img.bytes, sha256: img.image_sha256, cached: img.cached },
    images_attached: [1],
    model_supports_image: caps.supportsImage,
    ocr: `document_read { path: "${input.path}", view: "text" } runs OCR (basic tier) for the text`,
    warnings,
  };
  const md = [
    `### document_read — ${prepared.filename} (image)`,
    '',
    `- doc:${doc16} · ${img.src_format ?? 'image'} ${img.src_w ?? '?'}×${img.src_h ?? '?'}${img.w && img.w !== img.src_w ? ` → ${img.w}×${img.h}` : ''} · attached as ${img.mime}`,
    `- OCR text: ${machine.ocr}`,
    ...warnings.map((w) => `- warning: ${w}`),
  ].join('\n');
  const attachments = await imageContent([{ path: img.path, sha256: img.image_sha256, mime: img.mime, name: prepared.filename }]);
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, {
    document: {
      schema: 1, document_id: `doc:${doc16}`, sha256: img.sha256, format: 'image', op: 'view',
      images_attached: [1], model_supports_image: caps.supportsImage, image_sha256: img.image_sha256,
    },
  }, attachments);
}

async function execRead(input, host, deps) {
  const report = progressFor(host);
  const view = input.view ?? 'auto';
  if (!['auto', 'text', 'image', 'both'].includes(view)) throw new DocError('INVALID_RANGE', `unknown view: ${input.view} (auto|text|image|both)`);
  return withDoc(input, deps, report, async (prepared, session) => {
    // Attachment hooks carry the model of this request before tool execution.
    const sessionCaps = host?.model && typeof deps.modelCaps.ofRef === 'function'
      ? await deps.modelCaps.ofRef(host.model)
      : await deps.modelCaps(host?.sessionID);
    const caps = view === 'text' ? { ...sessionCaps, supportsImage: null, source: 'view=text' } : sessionCaps;
    const budget = await budgetFor(sessionCaps);
    if (prepared.format.format === 'notebook') return readNotebook(prepared, input, caps, view, budget);
    const isImageFile = prepared.format.format === 'image';
    if (isImageFile && (view === 'image' || (view === 'auto' && caps.supportsImage === true && !input.tier))) {
      return readImageFile(prepared, input, report, caps);
    }
    if (view === 'image') {
      if (OFFICE_FORMATS.has(prepared.format.format)) return readOfficeImage(prepared, input, report, caps, session.signal);
      if (prepared.format.format !== 'pdf') throw new DocError('INVALID_RANGE', 'view=image is supported for PDF, Office and image files only');
      return readImage(prepared, session, input, report, caps);
    }
    return readText(prepared, session, input, report, deps, caps, view, budget, host);
  }, host);
}

// Jupyter notebook: cells (source + outputs) as pages, image outputs
// attached for vision models — Claude Code Read parity.
async function readNotebook(prepared, input, caps, view, budget) {
  const limit = normalizeLimit(input.limit, budget.maxTokens);
  const { sha256, nb, language } = await loadNotebook(prepared.fd, prepared.st);
  const doc16 = sha256.slice(0, 16);
  const { index, images, cells } = notebookIndex({ nb, language });
  if (!cells) throw new DocError('PARSE_FAILED', 'notebook has no cells');
  let pages = index.pages.map((p) => p.page);
  let startCursor = null;
  if (input.range) pages = parsePageRange(input.range, cells).pages;
  if (input.locator) {
    const loc = decodeLocator(input.locator);
    if (loc.doc !== doc16) throw new DocError('INVALID_RANGE', `locator points at doc:${loc.doc}…, not this notebook (doc:${doc16})`);
    if (!loc.page || loc.page > cells) throw new DocError('INVALID_RANGE', `locator cell ${loc.page} not in this notebook (${cells} cells)`);
    pages = [loc.page];
    startCursor = encodeCursor(loc.page - 1, loc.block ?? 0);
  } else if (input.query) {
    const sec = resolveSection(index, input.query);
    if (!sec) throw new DocError('INVALID_RANGE', `section "${input.query}" not found; headings: ${collectTitles(index, 12).join(' | ') || '(none)'}`);
    pages = sec.pages;
    startCursor = encodeCursor(sec.startPage - 1, sec.startBlock);
  }
  const proj = projectMiddle({ index, docId16: doc16, tierOf: () => 'text', pages, cursor: input.cursor ?? startCursor, countTokens: budget.counter.count, maxTokens: limit });
  const covered = coveredPages(pages, proj.locators, proj.next, []);
  const inView = images.filter((im) => covered.includes(im.cell));
  const attach = view !== 'text' && caps.supportsImage === true ? inView.filter((im) => im.attachable).slice(0, AUTO_MAX_IMAGES) : [];
  const attachments = attach.map((im) => ({ type: 'file', uri: `data:${im.mime};base64,${im.data}`, mime: im.mime, name: `${prepared.filename} cell ${im.cell} output ${im.n}` }));
  const pendingImages = inView.filter((im) => !attach.includes(im));
  const warnings = [];
  if (caps.supportsImage === false && inView.length) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', format: 'notebook', language,
    document_id: `doc:${doc16}`, sha256, cells, pages,
    truncated: proj.truncated, next: proj.next, bytes: proj.bytes, blocks: proj.blocks,
    images_attached: attach.map((im) => ({ cell: im.cell, output: im.n, mime: im.mime, width: im.width, height: im.height })),
    images_not_attached: pendingImages.map((im) => ({ cell: im.cell, output: im.n, reason: im.why ?? (caps.supportsImage === true ? 'per-call image cap' : 'model image support') })),
    model_supports_image: caps.supportsImage,
    warnings,
  };
  const md = [
    `### document_read — ${prepared.filename} (notebook)`,
    '',
    `- doc:${doc16} · ${cells} cells · ${language} · cells this call: ${serializePages(pages)} · ${proj.tokens} tokens (${budget.tokenizer})`,
    proj.next ? `- more: document_read { path, ${input.range ? `range: "${input.range}", ` : ''}cursor: "${proj.next}" }` : null,
    attach.length ? `- image outputs attached: ${attach.map((im) => `cell ${im.cell}#${im.n}`).join(', ')}` : null,
    pendingImages.length ? `- image outputs not attached: ${pendingImages.map((im) => `cell ${im.cell}#${im.n}`).join(', ')}` : null,
    ...warnings.map((w) => `- warning: ${w}`),
    '',
    proj.text || '(empty notebook)',
  ].filter((l) => l !== null).join('\n');
  return toolResult(`document_read — ${prepared.filename}`, md, machine, {
    document: { schema: 1, document_id: `doc:${doc16}`, sha256, format: 'notebook', op: 'read', locators: proj.locators.slice(0, 64), next: proj.next },
  }, attachments, budget);
}

// Requested pages + start position of a PDF text read.
async function pdfReadPlan(prepared, session, input, meta, report, deps, warnings) {
  const N = meta.page_count;
  const doc16 = meta.sha256.slice(0, 16);
  if (input.locator) {
    const loc = decodeLocator(input.locator);
    if (loc.doc !== doc16) return { stale: loc };
    if (loc.page == null || loc.page > N) throw new DocError('INVALID_RANGE', `locator page ${loc.page} not in this document (${N} page(s))`);
    return { P: [loc.page], startCursor: encodeCursor(loc.page - 1, loc.block ?? 0), loc };
  }
  if (input.query) {
    let sec = bookmarkSection(meta.outline, input.query, N);
    if (!sec) {
      // no bookmark: first page whose text layer carries the query, then
      // the layout titles of a window from there
      const text = await ensurePdfPages(session, meta, Array.from({ length: N }, (_, i) => i + 1), { deadline: budgetDeadline() });
      const q = input.query.trim().toLowerCase().replace(/\s+/g, '');
      const hit = [...text.records.values()].find((r) => r.text.toLowerCase().replace(/\s+/g, '').includes(q));
      if (hit) {
        const res = await runRoute(prepared, session, { tier: input.tier ?? 'auto', rangeSpec: `${hit.page}-${Math.min(N, hit.page + 7)}`, deadline: budgetDeadline() }, report, deps.route);
        const s2 = resolveSection(res.index, input.query);
        if (s2) sec = { title: s2.title, startPage: s2.startPage, startBlock: s2.startBlock, pages: s2.pages, source: s2.pages[s2.pages.length - 1] === Math.min(N, hit.page + 7) ? 'layout_titles_partial' : 'layout_titles' };
      }
    }
    if (!sec) {
      const avail = (meta.outline ?? []).slice(0, 12).map((o) => `${o.title} [${o.page}]`);
      throw new DocError('INVALID_RANGE', `section "${input.query}" not found; ${avail.length ? `bookmarks: ${avail.join(' | ')}` : 'the document has no bookmarks — use document_search to locate it'}`);
    }
    return { P: sec.pages, section: sec, startCursor: sec.startBlock != null ? encodeCursor(sec.startPage - 1, sec.startBlock) : null };
  }
  if (input.range) return { P: parsePageRange(input.range, N).pages, startCursor: null };
  return { P: Array.from({ length: N }, (_, i) => i + 1), startCursor: null };
}

async function readText(prepared, session, input, report, deps, caps, view, budget, host) {
  const tier = validateTier(input.tier ?? 'auto');
  const limit = normalizeLimit(input.limit, budget.maxTokens);
  const count = budget.counter.count;
  const isPdf = prepared.format.format === 'pdf';
  const warnings = [];
  const shaEarly = isPdf ? (await ensurePdfMeta(session)).sha256 : await session.sha256();
  const dedupKey = requestKey({
    tool: 'document_read', sha: shaEarly, view, range: input.range ?? null, query: input.query ?? null,
    locator: input.locator ?? null, cursor: input.cursor ?? null, tier, limit, export: input.export === true,
    max_tokens: budget.maxTokens, tokenizer: budget.tokenizer, supports_image: caps.supportsImage,
  });
  if (input.fresh !== true) {
    const prior = unchanged(host?.sessionID, dedupKey);
    if (prior) return unchangedResult(prepared.filename, prior);
  }

  let res;
  let pages;
  let startCursor = null;
  let docId16;
  let index;
  let tierOf;
  let meta = null;
  let tail = null;
  let section = null;
  let P = null;
  let cursor = input.cursor ?? null;

  if (isPdf) {
    meta = await ensurePdfMeta(session);
    const plan = await pdfReadPlan(prepared, session, input, meta, report, deps, warnings);
    if (plan.stale) {
      const loc = plan.stale;
      const old = await findOldArtifact(loc.doc);
      if (!old) throw new DocError('INVALID_RANGE', `locator points at doc:${loc.doc}…, not this document (doc:${meta.sha256.slice(0, 16)})`);
      const pageEntry = old.index.pages.find((p) => p.page === loc.page);
      if (!pageEntry) throw new DocError('INVALID_RANGE', `locator page ${loc.page} not in the retained earlier artifact either`);
      res = await runRoute(prepared, session, { tier, rangeSpec: String(Math.min(loc.page, meta.page_count)), deadline: budgetDeadline() }, report, deps.route);
      index = old.index;
      docId16 = loc.doc;
      tierOf = () => old.tier;
      pages = [loc.page];
      startCursor = encodeCursor(loc.page - 1, loc.block ?? 0);
      warnings.push('stale_locator: resolved against a retained earlier artifact (parser version change)');
    } else {
      ({ P, section } = plan);
      startCursor = plan.startCursor;
      let startIdx = 0;
      if (input.cursor) {
        const c = decodeCursor(input.cursor);
        const k = P.indexOf(c.p + 1);
        if (k >= 0) startIdx = k;
        else { warnings.push('cursor did not match the requested pages; restarted from the beginning'); cursor = null; }
      }
      tail = P.slice(startIdx);
      pages = await readWindow(session, meta, tail, limit, tier, count);
      // view=both: every page also comes as an image — at most one render batch
      if (view === 'both' && pages.length > RENDER_MAX_PAGES) pages = pages.slice(0, RENDER_MAX_PAGES);
      res = await runRoute(prepared, session, { tier, rangeSpec: serializePages(pages), deadline: budgetDeadline() }, report, deps.route);
      index = res.index;
      docId16 = res.source_sha256.slice(0, 16);
      tierOf = pageTierOf(res);
      if (plan.loc && plan.loc.block != null) {
        const pageEntry = index.pages.find((p) => p.page === plan.loc.page);
        const blockCount = pageEntry?.blocks?.length ?? 0;
        if (plan.loc.tier === tierOf(plan.loc.page) && (plan.loc.block < 0 || plan.loc.block >= blockCount)) {
          throw new DocError('INVALID_RANGE', `locator block ${plan.loc.block} out of range (page ${plan.loc.page} has ${blockCount} blocks)`);
        }
        if (plan.loc.tier !== tierOf(plan.loc.page)) {
          // block numbers are per tier: read the whole page instead of a misaligned block
          warnings.push(`locator tier ${plan.loc.tier} differs from this read (page ${plan.loc.page} is now served by tier ${tierOf(plan.loc.page)}); reading the whole page`);
          startCursor = encodeCursor(plan.loc.page - 1, 0);
        }
      }
      if (section && section.startBlock == null) {
        // bookmark section: start at the matching title block on the first page, if any
        const first = index.pages.find((p) => p.page === section.startPage);
        const q = input.query.trim().toLowerCase();
        const b = (first?.blocks ?? []).findIndex((blk) => (blk.text ?? '').toLowerCase().includes(q));
        startCursor = encodeCursor(section.startPage - 1, Math.max(0, b));
      }
    }
  } else {
    // non-PDF: parsed whole (cached); `range` selects its pages — EPUB
    // chapters, slides, sheets — from that parse
    res = await runRoute(prepared, session, { tier, rangeSpec: 'all' }, report, deps.route);
    index = res.index;
    docId16 = res.source_sha256.slice(0, 16);
    tierOf = pageTierOf(res);
    pages = index.pages.map((p) => p.page);
    if (input.range) {
      if (pages.length < 2) throw new DocError('INVALID_RANGE', `page range needs a multi-page document (${prepared.format.format} parsed as ${pages.length} page)`);
      const want = new Set(parsePageRange(input.range, Math.max(...pages)).pages);
      pages = pages.filter((pg) => want.has(pg));
    }
    if (input.locator) {
      const loc = decodeLocator(input.locator);
      if (loc.doc !== docId16) {
        const old = await findOldArtifact(loc.doc);
        if (!old) throw new DocError('INVALID_RANGE', `locator points at doc:${loc.doc}…, not this document (doc:${docId16})`);
        if (!old.index.pages.find((p) => p.page === loc.page)) throw new DocError('INVALID_RANGE', `locator page ${loc.page} not in the retained earlier artifact either`);
        index = old.index;
        docId16 = loc.doc;
        warnings.push('stale_locator: resolved against a retained earlier artifact (parser version change)');
      } else {
        const pageEntry = index.pages.find((p) => p.page === loc.page);
        if (!pageEntry) throw new DocError('INVALID_RANGE', `locator page ${loc.page} not in artifact (this parse covers ${pages.length} page(s))`);
        const blockCount = pageEntry.blocks?.length ?? 0;
        if (loc.block != null && (loc.block < 0 || loc.block >= blockCount)) {
          throw new DocError('INVALID_RANGE', `locator block ${loc.block} out of range (page ${loc.page} has ${blockCount} blocks)`);
        }
      }
      pages = [loc.page];
      startCursor = encodeCursor(loc.page - 1, loc.block ?? 0);
    } else if (input.query) {
      const sec = resolveSection(index, input.query);
      if (!sec) {
        const avail = collectTitles(index, 12);
        throw new DocError('INVALID_RANGE', `section "${input.query}" not found; titles available: ${avail.join(' | ') || '(none)'}`);
      }
      pages = sec.pages;
      startCursor = encodeCursor(sec.startPage - 1, sec.startBlock);
    }
  }
  const doc16 = res.source_sha256.slice(0, 16);
  for (const w of res.warnings) warnings.push(w);

  const explicit = Boolean(input.range || input.query || input.locator || input.cursor);
  const whole = isPdf && P ? P : pages;
  const est = estimateTokens(index, docId16, pages, tierOf, count);
  const firstBlockOnly = !explicit && whole.length > 1 && (pages.length < whole.length || est > limit);
  const resultId = newResultId();
  const staleRead = docId16 !== doc16;
  let spill = null;
  let spillWarning = null;
  const makeSpill = async () => {
    // Claude Code parity: what does not fit is saved whole to a file
    const want = input.export === true && !explicit ? (isPdf ? Array.from({ length: meta.page_count }, (_, i) => i + 1) : pages) : whole;
    if (isPdf) {
      const t = await ensurePdfPages(session, meta, want, { deadline: budgetDeadline() });
      if (t.pending.length) {
        startTextIndex(docRef(prepared, meta.sha256, meta.page_count, session));
        spillWarning = `the saved file lacks pages ${serializePages(t.pending)} (text layer still being built in the background); save again later for all of them`;
      }
      const v = await pdfCachedView({ sha256: meta.sha256, pageCount: meta.page_count, title: meta.title });
      const have = new Set(v.index.pages.map((p) => p.page));
      const spillPages = want.filter((pg) => have.has(pg));
      const text = projectMiddle({ index: v.index, docId16: doc16, tierOf: v.tierOf, pages: spillPages, limitChars: Infinity, maxBytes: Infinity }).text;
      return writeSpill({ doc16, filename: prepared.filename, pages: spillPages, text });
    }
    const text = projectMiddle({ index, docId16, tierOf, pages: want, limitChars: Infinity, maxBytes: Infinity }).text;
    return writeSpill({ doc16, filename: prepared.filename, pages: want.length > 1 ? want : null, text });
  };

  const render = async (textBudget) => {
  const proj = projectMiddle({
    index, docId16, tierOf, pages,
    cursor: cursor ?? startCursor,
    countTokens: count, maxTokens: textBudget, firstBlockOnly,
  });
  const warnings2 = [...warnings];
  if (proj.cursorIgnored) warnings2.push('cursor did not match the current parse; restarted from the beginning');
  if (proj.gaps?.length) warnings2.push(`pages missing from artifact: ${proj.gaps.join(',')} (request a range covering them)`);
  if (proj.cut_block) warnings2.push(`block ${proj.cut_block} is larger than the output budget and was cut; its full text is in the saved file`);
  let next = proj.next;
  let truncated = proj.truncated;
  if (isPdf && tail && !firstBlockOnly && !next && pages[pages.length - 1] !== tail[tail.length - 1]) {
    // the window ended before the request did: continue at the next page
    next = encodeCursor(tail[pages.length] - 1, 0);
    truncated = true;
  }
  if (!staleRead && !spill && (input.export === true || (explicit && truncated) || proj.cut_block)) spill = await makeSpill();

  // --- view=auto: page images where the text is known to be lossy ----------
  // (tables, figures, display equations, image-dominant/scanned pages, OCR'd
  // pages) — attached only for models that accept images; capped per call.
  let attachments = [];
  const attached = [];
  let visualPending = [];
  const figureOcr = [];
  if ((view === 'auto' || view === 'both') && res.format === 'pdf' && docId16 === doc16) {
    const noText = [...(res.requires_visual_fallback ?? [])];
    const covered = firstBlockOnly ? pages.slice(0, 1) : coveredPages(pages, proj.locators, next, noText);
    // both: text + an image of EVERY covered page (Claude's native PDF input
    // gives vision models each page as text and image); auto: lossy pages only
    const visualAll = view === 'both'
      ? covered.map((pg) => ({ page: pg, reason: visualPages(res, [pg])[0]?.reason ?? 'page' }))
      : visualPages(res, covered);
    if (visualAll.length && (caps.supportsImage === true || view === 'both')) {
      const pick = visualAll.slice(0, view === 'both' ? RENDER_MAX_PAGES : AUTO_MAX_IMAGES);
      report(`rendering ${pick.length} page image(s) for visual content`);
      const rendered = await renderPdfPages({
        st: prepared.st, sha16: doc16, pages: pick.map((v) => v.page), session, pageSizePt: meta?.page_size_pt ?? null,
      });
      let imageBytes = view === 'both' ? Infinity : AUTO_MAX_IMAGE_BYTES;
      const files = [];
      for (const im of rendered.images) {
        if (im.bytes > imageBytes) break;
        imageBytes -= im.bytes;
        const why = pick.find((v) => v.page === im.page)?.reason;
        attached.push({ ...pageImageEvidence(im, shaEarly, prepared.realpath), reason: why });
        files.push({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} page ${im.page}${path.extname(im.path)}` });
      }
      attachments = await imageContent(files);
    }
    const done = new Set(attached.map((a) => a.page));
    visualPending = visualAll.filter((v) => !done.has(v.page));
    // models without vision: OCR the figure regions (figureocr.js)
    if (caps.supportsImage === false && figureOcrAvailable()) {
      const figPages = visualPending.filter((v) => v.reason === 'figure').slice(0, FIGURE_OCR_MAX_PAGES);
      for (const v of figPages) {
        const pg = (res.index?.pages ?? []).find((p) => p.page === v.page);
        const boxes = (pg?.blocks ?? []).filter((b) => isImageBlock(b.type) && Array.isArray(b.bbox)).map((b) => b.bbox);
        try {
          const found = await figureText({ session, sha16: doc16, page: v.page, boxes, pageSizePt: meta?.page_size_pt ?? null });
          for (const f of found) if (f.text) figureOcr.push({ page: v.page, text: f.text });
        } catch (err) {
          if (err?.code === 'CANCELLED') throw err;
          warnings2.push(`figure OCR p${v.page}: ${String(err?.message ?? err).slice(0, 120)}`);
        }
      }
    }
  } else if (view === 'auto' && res.format === 'pptx') {
    // slides are visual by nature: attach the slides this response covered
    const covered = coveredPages(pages, proj.locators, next, []);
    const visualAll = covered.map((pg) => ({ page: pg, reason: 'slide' }));
    const lo = caps.supportsImage === true ? await libreOffice({ signal: session.signal }) : { available: false };
    if (visualAll.length && caps.supportsImage === true && lo.available) {
      const pick = visualAll.slice(0, AUTO_MAX_IMAGES);
      report(`rendering ${pick.length} slide image(s) (LibreOffice, sandbox)`);
      try {
        const r = await renderOfficePages(prepared.realpath, prepared.format.ext, pick.map((v) => v.page), session.signal);
        const files = [];
        let budget = AUTO_MAX_IMAGE_BYTES;
        for (const im of r.rendered.images) {
          if (im.bytes > budget) break;
          budget -= im.bytes;
          attached.push({ ...pageImageEvidence(im, r.sha256, prepared.realpath), reason: 'slide' });
          files.push({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} slide ${im.page}${path.extname(im.path)}` });
        }
        attachments = await imageContent(files);
      } catch (err) {
        if (err?.code === 'CANCELLED') throw err;
        warnings2.push(`slide images unavailable: ${String(err?.message ?? err).slice(0, 160)}`);
      }
    } else if (visualAll.length && caps.supportsImage === true && !lo.available) {
      warnings2.push('slide images need LibreOffice (not installed) — text only');
    }
    const done = new Set(attached.map((a) => a.page));
    visualPending = visualAll.filter((v) => !done.has(v.page));
  }

  const tiersUsed = {};
  for (const pg of pages) { const t = tierOf(pg); tiersUsed[t] = [...(tiersUsed[t] ?? []), pg]; }
  const machine = {
    ok: true, tool: 'document_read',
    result_id: resultId,
    document_id: `doc:${docId16}`,
    range: input.range ?? 'all',
    page_count: isPdf ? meta.page_count : (res.page_count ?? null),
    tier,
    view,
    pages,
    window: isPdf && tail ? { pages: serializePages(pages), request: serializePages(tail) } : null,
    section: section ? { title: section.title, pages: serializePages(section.pages), source: section.source } : null,
    page_tiers: Object.fromEntries(Object.entries(tiersUsed).map(([t, pgs]) => [t, serializePages(pgs)])),
    truncated,
    next,
    bytes: proj.bytes,
    tokens: proj.tokens,
    token_budget: { max: budget.maxTokens, text: textBudget, tokenizer: budget.tokenizer, exact: budget.exact },
    blocks: proj.blocks,
    first_block_only: firstBlockOnly,
    spill: spill ? { path: spill.path, pages: spill.pages, chars: spill.chars, lines: spill.lines, truncated_at_bytes: spill.truncatedAtBytes } : null,
    images_attached: attached,
    visual_pages_pending: visualPending,
    figure_text_ocr: figureOcr.map((f) => ({ page: f.page, chars: f.text.length })),
    pending_pages: res.pending_pages ?? [],
    model_supports_image: caps.supportsImage,
    model_caps: {
      model: caps.model ?? null, source: caps.source ?? null,
      ...(caps.supportsImage == null && typeof deps.modelCaps.diagnostics === 'function'
        ? { diagnostics: { ...deps.modelCaps.diagnostics(), session_id_present: typeof host?.sessionID === 'string' } } : {}),
    },
    warnings: warnings2,
    job: res.job,
  };
  const outline = firstBlockOnly
    ? (meta?.outline?.length ? bookmarkOutline(meta.outline) : proj.outline)
    : null;
  const md = [
    `### document_read — ${prepared.filename} · ${resultId}`,
    '',
    `- document: doc:${doc16} · ${res.format}${isPdf ? ` · ${meta.page_count} pages` : ''} · tier ${tier}`,
    `- pages this call: ${serializePages(pages)}${section ? ` · section "${section.title}" (pages ${serializePages(section.pages)})` : ''} · ${proj.tokens} tokens (${budget.tokenizer}) · blocks: ${proj.blocks}`,
    ooxmlLine(res.index?.ooxml),
    Object.keys(tiersUsed).some((t) => t !== 'flash')
      ? `- sources: ${Object.entries(tiersUsed).map(([t, pgs]) => `${t} ${serializePages(pgs)}`).join(' · ')} (text = poppler text layer)`
      : null,
    res.pages_needing_ocr?.length ? `- pages_needing_ocr: ${serializePages(res.pages_needing_ocr)}` : null,
    res.requires_visual_fallback?.length
      ? `- requires_visual_fallback: ${serializePages(res.requires_visual_fallback)} (no usable text; use view=image for these pages)`
      : null,
    firstBlockOnly
      ? `- **first block only**: the document is longer than one read (${budget.maxTokens}-token budget); pass a range, a query (section title), or the cursor below to continue — or export:true to save its full text to a file`
      : null,
    next && !firstBlockOnly ? `- more: document_read { path, ${input.range ? `range: "${input.range}", ` : input.query ? `query: "${input.query}", ` : ''}cursor: "${next}" }` : null,
    attached.length
      ? `- page images attached (visual content the text cannot carry): ${attached.map((a) => `p${a.page} (${a.reason})`).join(', ')}`
      : null,
    attached.length || visualPending.length
      ? '- extracted/OCR text helps locate content; visual conclusions require the attached page images. Unattached pages have not been visually checked.'
      : null,
    visualPending.length && caps.supportsImage === true
      ? `- more pages with visual content: ${serializePages(visualPending.map((v) => v.page))} — document_read { path, view: "image", range: "<≤${RENDER_MAX_PAGES} pages>" }`
      : null,
    visualPending.length && caps.supportsImage !== true
      ? `- pages with visual content (tables/figures/equations/scans): ${serializePages(visualPending.map((v) => v.page))}; ${caps.supportsImage === false ? 'this model cannot take images — text/OCR only' : 'model image support unknown — pass view:"image" to get page images'}`
      : null,
    spill ? spillNotice(spill, { reason: input.export === true && !truncated ? 'Export requested' : 'The requested pages do not fit in one result' }) : null,
    spillWarning ? `- warning: ${spillWarning}` : null,
    ...warnings2.map((w) => `- warning: ${w}`),
    '',
    proj.text || '(no text content in range)',
    figureOcr.length ? ['', '### Text inside figures (OCR of the figure regions — this model cannot take images)', '', ...figureOcr.map((f) => `- p${f.page}: ${f.text}`)] : null,
    outline ? ['', 'Outline (use a range, a query, or the next cursor for the body):', '', outline] : null,
  ].filter((l) => l !== null).flat().join('\n');
  const document = await buildMetadataDocument(res, {
    range: input.range ?? 'all', locators: proj.locators, next, truncated,
  });
  document.images_attached = attached.map((a) => a.page);
  document.image_evidence = attached;
  document.model_supports_image = caps.supportsImage;
  const result = toolResult(`document_read — ${prepared.filename}`, md, machine, { document }, attachments, budget);
  return { result, pending: (res.pending_pages?.length ?? 0) > 0 || Boolean(spillWarning) };
  };

  // the whole result (text + machine block) stays within the token cap:
  // re-project with the measured overshoot removed
  let textBudget = limit;
  let out;
  for (let attempt = 0; attempt < 4; attempt++) {
    out = await render(textBudget);
    const over = out.result.overflowTokens;
    if (!over || textBudget <= 1) break;
    textBudget = Math.max(1, textBudget - over);
  }
  if (!out.pending && !staleRead) remember(host?.sessionID, dedupKey, resultId);
  return out.result;
}

// ---------------------------------------------------------------------------
// document_extract
// ---------------------------------------------------------------------------

async function execExtract(input, host, deps) {
  const report = progressFor(host);
  const budget = await budgetFor(await deps.modelCaps(host?.sessionID));
  return withDoc(input, deps, report, (prepared, session) => extractCore(input, prepared, session, report, deps, budget), host);
}

async function extractCore(input, prepared, session, report, deps, budget) {
  const kind = input.kind;
  if (prepared.format.format === 'notebook') {
    throw new DocError('INVALID_RANGE', 'notebooks: use document_read { path, range: "<cells>" } (cells are pages) or document_analyze for outputs');
  }
  if (!['table', 'figure', 'equation', 'page', 'section', 'block', 'slide', 'sheet'].includes(kind)) {
    throw new DocError('INVALID_RANGE', `kind must be table|figure|equation|page|section|block|slide|sheet (got ${kind})`);
  }
  const tier = validateTier(input.tier ?? 'auto');
  const limit = normalizeLimit(input.limit, budget.maxTokens);
  const count = budget.counter.count;
  const fmt = input.format ?? 'html';
  if (!['html', 'markdown', 'csv', 'json', 'latex', 'formulas'].includes(fmt) || (fmt === 'formulas' && kind !== 'sheet')) {
    throw new DocError('INVALID_RANGE', `format must be html|markdown|csv|json|latex|formulas (got ${fmt})`);
  }
  // v2: route only the pages this kind needs (PDF)
  const isPdf = prepared.format.format === 'pdf';
  let rangeSpec = input.range ?? 'all';
  let deadline = null;
  let meta = null;
  let section = null;
  let sectionWindow = null;
  if (!isPdf && input.range) throw new DocError('INVALID_RANGE', 'page range is only supported for PDF files');
  if (isPdf) {
    meta = await ensurePdfMeta(session);
    if (kind === 'page') {
      rangeSpec = input.range ?? '1';
      const n = parsePageRange(rangeSpec, meta.page_count).pages.length;
      if (n > 4) throw new DocError('INVALID_RANGE', `kind=page reads at most 4 pages (got ${n})`);
    } else if (kind === 'block' && input.locator) {
      const loc = decodeLocator(input.locator);
      if (loc.page != null && loc.page <= meta.page_count) rangeSpec = String(loc.page);
    } else if (kind === 'section' && input.query) {
      section = bookmarkSection(meta.outline, input.query, meta.page_count);
      if (section) {
        const c = input.cursor ? section.pages.indexOf(decodeCursor(input.cursor).p + 1) : 0;
        section.tail = section.pages.slice(Math.max(0, c));
        sectionWindow = await readWindow(session, meta, section.tail, limit, tier, count);
        rangeSpec = serializePages(sectionWindow);
      } else {
        deadline = budgetDeadline();
      }
    } else if (['table', 'figure', 'equation'].includes(kind)) {
      if (input.locator) {
        const loc = decodeLocator(input.locator);
        if (loc.page != null && loc.page <= meta.page_count) rangeSpec = String(loc.page);
      } else {
        deadline = budgetDeadline();
      }
    }
  }
  const res = await runRoute(prepared, session, { tier, rangeSpec, deadline }, report, deps.route);
  const doc16 = res.source_sha256.slice(0, 16);
  const warnings = res.warnings.filter((w) => !/^layout analysis pending/.test(w));
  const tierOf = pageTierOf(res);
  let coverageNote = null;
  if (isPdf && ['table', 'figure', 'equation', 'section'].includes(kind) && !input.locator && !input.range && !section) {
    const cov = await layoutCoverage(res.source_sha256);
    if (cov.covered.size < meta.page_count) {
      startLayoutIndex(docRef(prepared, res.source_sha256, meta.page_count, session));
      coverageNote = `layout analyzed for ${cov.parsed}/${meta.page_count} pages so far (continuing in the background); numbering and matches cover those pages — locators stay valid`;
      warnings.push(coverageNote);
    }
  }

  // --- table / figure / equation -------------------------------------------
  if (['table', 'figure', 'equation'].includes(kind)) {
    const targets = targetIndex(res.index, doc16, 'flash', kind);
    if (!targets.length) throw new DocError('PARSE_FAILED', coverageNote ? `no ${kind} found yet: ${coverageNote}` : `no ${kind} found in the document`);
    let t;
    if (input.locator) {
      const loc = decodeLocator(input.locator);
      if (loc.doc !== doc16) throw new DocError('INVALID_RANGE', 'locator does not point at this document');
      t = targets.find((x) => x.page === loc.page && x.block === (loc.block ?? 0));
      if (!t) throw new DocError('INVALID_RANGE', `locator does not point at a ${kind}`);
    } else {
      const n = input.index ?? 1;
      if (!Number.isInteger(n) || n < 1) throw new DocError('INVALID_RANGE', 'index must be a positive integer');
      t = targets[n - 1];
      if (!t) throw new DocError('INVALID_RANGE', `${kind} #${n} out of range (1..${targets.length})`);
    }
    let body;
    if (kind === 'table') {
      const html = t.table_html ?? '';
      body = fmt === 'markdown' ? tableToMarkdown(html)
        : fmt === 'csv' ? tableToCsv(html)
          : fmt === 'json' ? JSON.stringify({ locator: t.locator, page: t.page, block: t.block, html }, null, 2)
            : html;
    } else if (kind === 'equation') {
      body = fmt === 'json'
        ? JSON.stringify({ locator: t.locator, page: t.page, block: t.block, latex: t.text ?? '' }, null, 2)
        : '```latex\n' + (t.text ?? '') + '\n```';
    } else {
      body = `Figure ${t.n} — page ${t.page}${t.bbox ? ` · bbox ${JSON.stringify(t.bbox)}` : ''}\n${t.text ? t.text : '(no caption text)'}`;
    }
    let file = null;
    if (kind === 'figure' && input.include_image) {
      if (prepared.format.format !== 'pdf') {
        warnings.push('include_image is PDF-only; skipped');
      } else {
        const rendered = await renderPdfPages({
          st: prepared.st, sha16: doc16, pages: [t.page], session, pageSizePt: meta?.page_size_pt ?? null,
        });
        const im = rendered.images[0];
        file = { page: im.page, path: im.path, sha256: im.sha256, mime: im.mime, bytes: im.bytes, width: im.width, height: im.height };
      }
    }
    const attachments = file ? await imageContent([{ path: file.path, sha256: file.sha256, mime: file.mime, name: `${prepared.filename} page ${file.page}.jpg` }]) : [];
    const machine = {
      ok: true, tool: 'document_extract', kind, index: t.n,
      locator: t.locator, page: t.page, format: fmt,
      body_bytes: Buffer.byteLength(body, 'utf8'),
      total_available: targets.length,
      file,
      warnings, job: res.job,
    };
    const md = [
      `### document_extract — ${kind} #${t.n} (${prepared.filename})`,
      '',
      `- ${t.locator} · page ${t.page}${file ? ` · image: ${file.path} (${file.width}×${file.height})` : ''}`,
      '',
      body.slice(0, 20000),
    ].join('\n');
    return toolResultB(budget, `document_extract — ${kind} #${t.n}`, md, machine, {
      document: await buildMetadataDocument(res, { range: input.range ?? 'all', locators: [t.locator] }),
    }, attachments);
  }

  // --- page / section / block ----------------------------------------------
  if (['page', 'section', 'block'].includes(kind)) {
    let pages, startCursor = null, label;
    if (kind === 'page') {
      const pc = res.page_count ?? res.index.pages.length;
      pages = input.range ? parsePageRange(input.range, pc).pages : [1];
      if (pages.length > 4) throw new DocError('INVALID_RANGE', `kind=page reads at most 4 pages (got ${pages.length})`);
      label = `pages ${pages.join(', ')}`;
    } else if (kind === 'block') {
      if (!input.locator) throw new DocError('INVALID_RANGE', 'kind=block requires locator');
      const loc = decodeLocator(input.locator);
      if (loc.doc !== doc16) throw new DocError('INVALID_RANGE', 'locator does not point at this document');
      const pageEntry = res.index.pages.find((p) => p.page === loc.page);
      if (!pageEntry) throw new DocError('INVALID_RANGE', `locator page ${loc.page} not in artifact`);
      pages = [loc.page];
      startCursor = encodeCursor(loc.page - 1, loc.block ?? 0);
      label = `block ${loc.block ?? 0} of page ${loc.page}`;
    } else if (section) {
      pages = sectionWindow;
      const first = res.index.pages.find((p) => p.page === section.startPage);
      const q = input.query.trim().toLowerCase();
      const b = (first?.blocks ?? []).findIndex((blk) => (blk.text ?? '').toLowerCase().includes(q));
      startCursor = encodeCursor(section.startPage - 1, Math.max(0, b));
      label = `section "${section.title}" (pages ${serializePages(section.pages)}, from bookmarks)`;
    } else {
      if (!input.query) throw new DocError('INVALID_RANGE', 'kind=section requires query (section title)');
      const sec = resolveSection(res.index, input.query);
      if (!sec) {
        const avail = collectTitles(res.index, 12);
        throw new DocError('INVALID_RANGE', `section "${input.query}" not found; titles available: ${avail.join(' | ') || '(none)'}`);
      }
      pages = sec.pages;
      startCursor = encodeCursor(sec.startPage - 1, sec.startBlock);
      label = `section "${sec.title}" (pages ${pages.join(', ')})`;
    }
    const proj = projectMiddle({ index: res.index, docId16: doc16, tierOf, pages, cursor: input.cursor ?? startCursor, countTokens: count, maxTokens: limit });
    if (section && !proj.next && pages[pages.length - 1] !== section.tail[section.tail.length - 1]) {
      proj.next = encodeCursor(section.tail[pages.length] - 1, 0);
      proj.truncated = true;
    }
    const machine = {
      ok: true, tool: 'document_extract', kind, label, pages,
      truncated: proj.truncated, next: proj.next, bytes: proj.bytes,
      warnings, job: res.job,
    };
    const md = [
      `### document_extract — ${kind} (${prepared.filename})`,
      '',
      `- ${label}`,
      '',
      proj.text || '(no content in range)',
    ].join('\n');
    return toolResultB(budget, `document_extract — ${kind}`, md, machine, {
      document: await buildMetadataDocument(res, { range: input.range ?? 'all', locators: proj.locators, next: proj.next, truncated: proj.truncated }),
    });
  }

  // --- slide (pptx) ----------------------------------------------------------
  if (kind === 'slide') {
    if (prepared.format.format !== 'pptx') throw new DocError('INVALID_RANGE', 'kind=slide requires a .pptx document');
    const office = await officeStructurePass(prepared, 'pptx', session.signal);
    const slides = office?.slides ?? [];
    const n = input.index ?? null;
    if (n == null) {
      const machine = { ok: true, tool: 'document_extract', kind, total: slides.length, slides, warnings, job: res.job };
      const md = [
        `### document_extract — slides (${prepared.filename})`,
        '',
        ...slides.map((s) => `- ${s.n}: "${s.name}" [doc:${doc16}/tier:flash/slide:${s.n}]`),
        slides.length ? '' : '(no slides found)',
      ].join('\n');
      return toolResultB(budget, `document_extract — slides`, md, machine, {
        document: await buildMetadataDocument(res, { range: 'all' }),
      });
    }
    if (!Number.isInteger(n) || n < 1 || n > slides.length) {
      throw new DocError('INVALID_RANGE', `slide #${n} out of range (1..${slides.length})`);
    }
    const proj = projectMiddle({ index: res.index, docId16: doc16, tierOf, pages: [n], countTokens: count, maxTokens: limit });
    const machine = {
      ok: true, tool: 'document_extract', kind, slide: n,
      name: slides[n - 1]?.name ?? null,
      locator: `doc:${doc16}/tier:flash/slide:${n}`,
      truncated: proj.truncated, next: proj.next, bytes: proj.bytes,
      warnings, job: res.job,
    };
    const md = [
      `### document_extract — slide ${n} (${slides[n - 1]?.name ?? 'untitled'})`,
      '',
      machine.locator,
      '',
      proj.text || '(no text on this slide)',
    ].join('\n');
    return toolResultB(budget, `document_extract — slide ${n}`, md, machine, {
      document: await buildMetadataDocument(res, { range: 'all', locators: [machine.locator] }),
    });
  }

  // --- sheet (xlsx) -----------------------------------------------------------
  if (kind === 'sheet') {
    if (prepared.format.format !== 'xlsx') throw new DocError('INVALID_RANGE', 'kind=sheet requires an .xlsx document');
    const office = await officeStructurePass(prepared, 'xlsx', session.signal);
    const sheets = office?.sheets ?? [];
    const name = input.query ?? (input.index ? sheets[input.index - 1]?.name : null);
    if (!name) {
      const machine = { ok: true, tool: 'document_extract', kind, total: sheets.length, sheets, warnings, job: res.job };
      const md = [
        `### document_extract — sheets (${prepared.filename})`,
        '',
        ...sheets.map((s, i) => `- ${i + 1}: "${s.name}"${s.range ? ` (${s.range})` : ''} — document_extract { path: "${input.path}", kind: "sheet", query: "${s.name}", format: "csv" }`),
        sheets.length ? '' : '(no sheets found)',
      ].join('\n');
      return toolResultB(budget, `document_extract — sheets`, md, machine, {
        document: await buildMetadataDocument(res, { range: 'all' }),
      });
    }
    if (!sheets.some((s) => s.name === name)) {
      throw new DocError('INVALID_RANGE', `sheet "${name}" not found (have: ${sheets.map((s) => s.name).join(', ') || 'none'})`);
    }
    const s = sheets.find((x) => x.name === name);
    if (fmt === 'csv' || fmt === 'formulas') {
      const facts = await factsFor(prepared, res.source_sha256, session.signal);
      const got = facts ? sheetCsv(facts, name, { formulas: fmt === 'formulas' }) : null;
      let csv;
      if (got) csv = got.csv;
      else {
        const o = await openRealpath(prepared.realpath);
        try { csv = await officeSheetCsv({ fd: o.fd, st: o.st, ext: 'xlsx', sheet: name, signal: session.signal }); } finally { await o.fd.close().catch(() => {}); }
      }
      const body = truncateToBytes(csv, HARD_CAP_BYTES - 512);
      const sh = got?.sheet;
      const machine = { ok: true, tool: 'document_extract', kind, sheet: name, range: s.range ?? null, format: fmt, body_bytes: body.bytes, truncated: body.truncated, uncached_formulas: sh?.uncached ?? [], computed_by: sh?.uncached?.length ? facts.recalc_engine ?? null : null, warnings, job: res.job };
      const md = [
        `### document_extract — sheet "${name}" (${prepared.filename})`,
        '',
        s.range ? `- used range: ${s.range}` : null,
        fmt === 'formulas' ? '- cells: formulas where the cell has one, otherwise the value' : '- cells: displayed values (formula results; dates as ISO); format:"formulas" gives the formulas',
        sh?.uncached?.length ? `- ${sh.uncached.length} formula cell(s) had no stored result: ${facts.recalc_engine ? `computed at read time by ${facts.recalc_engine}` : `left empty (${facts.recalc_unavailable ?? 'recalculation failed'})`}` : null,
        sh?.truncated_rows ? `- ${sh.truncated_rows} rows beyond the read limit are not included — use document_analyze` : null,
        body.truncated ? '- output truncated at the byte cap — use document_analyze (pandas) for the whole sheet' : null,
        '',
        '```csv',
        body.text,
        '```',
      ].filter((l) => l !== null).join('\n');
      return toolResultB(budget, `document_extract — sheet ${name}`, md, machine, {
        document: await buildMetadataDocument(res, { range: 'all' }),
      });
    }
    const machine = { ok: true, tool: 'document_extract', kind, sheet: name, range: s.range ?? null, format: fmt, warnings, job: res.job };
    const md = [
      `### document_extract — sheet "${name}" (${prepared.filename})`,
      '',
      s.range ? `- used range: ${s.range}` : null,
      `- cells: use format:"csv" to read the sheet data`,
    ].filter((l) => l !== null).join('\n');
    return toolResultB(budget, `document_extract — sheet ${name}`, md, machine, {
      document: await buildMetadataDocument(res, { range: 'all' }),
    });
  }

  // unreachable (kind validated above)
  throw new DocError('INVALID_RANGE', `kind must be table|figure|equation|page|section|block|slide|sheet (got ${kind})`);
}

// ---------------------------------------------------------------------------
// document_search
// ---------------------------------------------------------------------------

const SEARCH_BUDGET_MS = () => Number(process.env.OPENCODE_DOCUMENT_SEARCH_BUDGET_MS) || 90_000;
const SEMANTIC_FG_MS = () => Number(process.env.OPENCODE_DOCUMENT_SEMANTIC_FG_MS) || 15_000;

async function resolveSearchScope(requested, locationDir) {
  if (typeof requested !== 'string' || !requested.trim()) throw new DocError('NOT_FOUND', 'path is required');
  const withHome = requested.replace(/^~(?=$|\/)/, process.env.HOME ?? '');
  const abs = path.isAbsolute(withHome) ? withHome : path.resolve(locationDir, withHome);
  if (isSecretPath(abs)) throw new DocError('SECRET_PATH', 'path is a secret location');
  let real;
  try { real = await fsp.realpath(abs); } catch { throw new DocError('NOT_FOUND', `not found: ${abs}`); }
  if (isSecretPath(real)) throw new DocError('SECRET_PATH', 'path resolves to a secret location');
  const st = await fsp.stat(real);
  if (st.isDirectory()) {
    if (['/proc', '/sys', '/dev'].some((r) => real === r || real.startsWith(r + '/'))) {
      throw new DocError('NOT_REGULAR', `refusing to search ${real}`);
    }
    return { kind: 'dir', real };
  }
  if (st.isFile()) return { kind: 'file', real };
  throw new DocError('NOT_REGULAR', `not a file or directory: ${real}`);
}

// PDF view for whole-document operations: text layer for every page (built
// within `deadline`, the rest in the background) overlaid with every cached
// flash/basic page. Returns null when nothing is indexed yet.
async function pdfWholeView(prepared, session, { deadline, allowParse = true }) {
  const meta = await ensurePdfMeta(session);
  const N = meta.page_count;
  let pending = 0;
  let extracted = 0;
  if (allowParse) {
    const before = (await cachedPageSet(meta.sha256)).size;
    const t = await ensurePdfPages(session, meta, Array.from({ length: N }, (_, i) => i + 1), { deadline });
    pending = t.pending.length;
    extracted = Math.max(0, N - before - pending);
    if (pending) startTextIndex(docRef(prepared, meta.sha256, N, session));
  }
  const view = await pdfCachedView({ sha256: meta.sha256, pageCount: N, title: meta.title });
  const indexed = view.index.pages.length;
  return { meta, view, indexed, pageCount: N, partial: indexed < N, extracted };
}

async function loadSearchDoc(file, deps, report, allowParse, deadline, host = null) {
  const ext = extOf(file);
  if (TEXT_EXTS.has(ext)) {
    const o = await openDocument(file, { locationDir: deps.locationDir, maxBytes: TEXT_FILE_MAX_BYTES });
    let buf;
    try { buf = await o.fd.readFile(); } finally { await o.fd.close().catch(() => {}); }
    const sha256 = sha256Bytes(buf);
    const units = textUnits(buf.toString('utf8'));
    return { meta: { path: o.realpath, filename: o.filename, kind: 'text', sha256, document_id: `doc:${sha256.slice(0, 16)}` }, units, key: `text:${sha256}` };
  }
  const prepared = await openAndDetect(file, deps.locationDir);
  if (prepared.format.format === 'image') {
    await prepared.fd.close().catch(() => {});
    return { skipped: 'image file (use document_read)' };
  }
  if (prepared.format.format === 'notebook') {
    const nbd = await loadNotebook(prepared.fd, prepared.st);
    const { index } = notebookIndex(nbd);
    const doc16 = nbd.sha256.slice(0, 16);
    return { meta: { path: prepared.realpath, filename: prepared.filename, kind: 'notebook', sha256: nbd.sha256, document_id: `doc:${doc16}` }, units: indexUnits(index, doc16, () => 'text'), key: `nb:${nbd.sha256}`, cached: true };
  }
  if (prepared.format.format === 'pdf') {
    const session = new DocSession(prepared, { progress: report, signal: host?.signal });
    session.hostSessionID = typeof host?.sessionID === 'string' ? host.sessionID : null;
    try {
      if (!allowParse && !(await lookupPathIndex(prepared.realpath, prepared.st))) return { unindexed: true };
      const w = await pdfWholeView(prepared, session, { deadline, allowParse });
      if (!w.indexed) return { unindexed: true };
      const doc16 = w.meta.sha256.slice(0, 16);
      return {
        meta: { path: prepared.realpath, filename: prepared.filename, kind: 'pdf', sha256: w.meta.sha256, document_id: `doc:${doc16}`, pages_indexed: w.indexed, page_count: w.pageCount },
        units: indexUnits(w.view.index, doc16, w.view.tierOf),
        key: w.view.key,
        cached: w.extracted === 0,
        parsedNow: w.extracted > 0,
        partial: w.partial,
      };
    } finally {
      await session.close();
    }
  }
  const cached = await cachedDocIndex(prepared, prepared.format.format);
  if (cached) {
    await prepared.fd.close().catch(() => {});
    const doc16 = cached.sha256.slice(0, 16);
    const units = indexUnits(cached.index, doc16, () => 'flash');
    return { meta: { path: prepared.realpath, filename: prepared.filename, kind: prepared.format.format, sha256: cached.sha256, document_id: `doc:${doc16}` }, units, key: cached.key, cached: true };
  }
  if (!allowParse) {
    await prepared.fd.close().catch(() => {});
    return { unindexed: true };
  }
  report(`indexing ${prepared.filename} (flash parse, cached afterwards)`);
  const session = new DocSession(prepared, { progress: report, signal: host?.signal });
  try {
    const res = await runRoute(prepared, session, { tier: 'flash', rangeSpec: 'all' }, report, deps.route);
    const doc16 = res.source_sha256.slice(0, 16);
    const units = indexUnits(res.index, doc16, () => 'flash');
    const hit = res.cache?.flash?.hit === true;
    return { meta: { path: prepared.realpath, filename: prepared.filename, kind: res.format, sha256: res.source_sha256, document_id: `doc:${doc16}` }, units, key: null, parsedNow: !hit, cached: hit };
  } finally {
    await session.close();
  }
}

async function execSearch(input, host, deps) {
  const report = progressFor(host);
  assertQuery(input.query);
  const limit = Math.min(Math.max(Number.isInteger(input.limit) ? input.limit : 10, 1), 50);
  const maxFiles = Math.min(Math.max(Number.isInteger(input.max_files) ? input.max_files : SEARCH_DEFAULT_FILES, 1), SEARCH_MAX_FILES);
  const scope = await resolveSearchScope(input.path, deps.locationDir);
  let files;
  let listTruncated = false;
  if (scope.kind === 'dir') {
    const l = await listCandidates(scope.real, { recursive: input.recursive === true, maxFiles });
    files = l.files;
    listTruncated = l.truncated;
  } else {
    files = [scope.real];
  }
  const t0 = Date.now();
  const docs = [];
  const skipped = [];
  const unindexed = [];
  let fromCache = 0;
  let parsedNow = 0;
  const partialDocs = [];
  for (const f of files) {
    const allowParse = Date.now() - t0 < SEARCH_BUDGET_MS();
    try {
      const d = await loadSearchDoc(f, deps, report, allowParse, t0 + SEARCH_BUDGET_MS(), host);
      if (d.skipped) { skipped.push({ path: f, reason: d.skipped }); continue; }
      if (d.unindexed) { unindexed.push(f); continue; }
      if (d.partial) partialDocs.push({ path: f, pages_indexed: d.meta.pages_indexed, page_count: d.meta.page_count });
      if (d.cached || d.meta.kind === 'text') fromCache++;
      if (d.parsedNow) parsedNow++;
      docs.push({ meta: d.meta, units: d.units, stats: unitStats(d.key, d.units) });
    } catch (err) {
      if (err?.code === 'CANCELLED') throw err;
      skipped.push({ path: f, reason: err?.code ?? 'ERROR', message: String(err?.message ?? err).slice(0, 160) });
    }
  }
  // hybrid retrieval (semantic.js): BM25 + multilingual embeddings, RRF
  const perDoc = scope.kind === 'file' ? limit : 5;
  const mode = input.mode ?? (semanticAvailable() ? 'hybrid' : 'keyword');
  if (!['hybrid', 'keyword', 'semantic'].includes(mode)) throw new DocError('INVALID_RANGE', 'mode must be hybrid|keyword|semantic');
  let hits;
  let semantic = null;
  if (mode === 'keyword' || !semanticAvailable()) {
    hits = rank(docs, input.query, { limit, perDoc });
    if (mode !== 'keyword') semantic = { mode: 'keyword', reason: 'embedding model not installed (backend/embed-install.sh)' };
  } else {
    // foreground embedding is capped (policy, OPENCODE_DOCUMENT_SEMANTIC_FG_MS):
    // a first search on a 5000-page book must not wait for ~60k blocks; the
    // rest is embedded in the background and the result says how much is done
    const deadline = Math.min(Math.max(t0 + SEARCH_BUDGET_MS(), Date.now() + 5000), Date.now() + SEMANTIC_FG_MS());
    let embedded = 0;
    let missing = 0;
    for (const d of docs) {
      const v = await unitVectors(d.meta.sha256, d.units, deadline);
      d.vectors = v.vectors;
      missing += v.missing;
      embedded += v.vectors.filter(Boolean).length;
    }
    const qv = await queryVector(input.query);
    const sem = semanticRank(docs, qv, 200);
    const lists = mode === 'semantic' ? [['semantic', sem]] : [['keyword', rank(docs, input.query, { limit: 200, perDoc: 200 })], ['semantic', sem]];
    const count = new Map();
    hits = rrfFuse(lists).filter((h) => {
      const n = count.get(h.doc.path) ?? 0;
      if (n >= perDoc) return false;
      count.set(h.doc.path, n + 1);
      return true;
    }).slice(0, limit);
    semantic = { mode, model: 'multilingual-e5-small (int8, CPU)', blocks_embedded: embedded, blocks_pending: missing };
  }
  const base = scope.kind === 'dir' ? scope.real : path.dirname(scope.real);
  const results = hits.map((h, i) => ({
    rank: i + 1,
    path: h.doc.path,
    file: path.relative(base, h.doc.path) || h.doc.filename,
    document_id: h.doc.document_id,
    locator: h.unit.locator ?? null,
    page: h.unit.page ?? null,
    line: h.unit.line ?? null,
    score: Number(h.score.toFixed(3)),
    ...(h.ranks ? { match: h.ranks.keyword && h.ranks.semantic ? 'keyword+semantic' : h.ranks.keyword ? 'keyword' : 'semantic', cosine: h.cos != null ? Number(h.cos.toFixed(3)) : null } : {}),
    snippet: snippet(h.unit.text, input.query),
  }));
  const blocks = docs.reduce((n, d) => n + d.units.length, 0);
  const indexStatus = unindexed.length || listTruncated || partialDocs.length ? 'partial' : 'complete';
  const machine = {
    ok: true, tool: 'document_search',
    query: input.query,
    scope: { path: scope.real, kind: scope.kind, recursive: input.recursive === true },
    results,
    files: {
      listed: files.length, searched: docs.length, from_cache: fromCache, parsed_now: parsedNow,
      skipped, unindexed: unindexed.slice(0, 50), list_truncated: listTruncated,
      partially_indexed: partialDocs.slice(0, 50),
    },
    blocks_searched: blocks,
    index_status: indexStatus,
    semantic,
  };
  const md = [
    `### document_search — "${input.query}" in ${scope.real}`,
    '',
    `- searched ${docs.length}/${files.length} file(s), ${blocks} blocks · cache ${fromCache} · parsed now ${parsedNow}${skipped.length ? ` · skipped ${skipped.length}` : ''} · index ${indexStatus}`,
    semantic?.blocks_embedded != null ? `- ranking: ${semantic.mode} (BM25${semantic.mode === 'hybrid' ? ' + ' : semantic.mode === 'semantic' ? ' off, ' : ''}${semantic.mode !== 'keyword' ? 'embeddings, reciprocal-rank fusion' : ''}) · ${semantic.blocks_embedded}/${semantic.blocks_embedded + semantic.blocks_pending} blocks embedded${semantic.blocks_pending ? ' — the rest is being embedded in the background; search again for full semantic coverage' : ''}` : semantic?.reason ? `- ranking: keyword only (${semantic.reason})` : null,
    unindexed.length ? `- ${unindexed.length} file(s) not indexed yet (time budget) — call document_search again to continue indexing` : null,
    ...partialDocs.slice(0, 5).map((p) => `- ${path.basename(p.path)}: ${p.pages_indexed}/${p.page_count} pages indexed so far (continuing in the background) — search again for full coverage`),
    listTruncated ? `- file list truncated at ${maxFiles} (pass max_files, or narrow the path)` : null,
    '',
    results.length ? null : '(no matches)',
    ...results.map((r) => [
      `${r.rank}. ${r.file} · ${r.page ? `p${r.page}` : `line ${r.line}`} · score ${r.score}${r.match ? ` (${r.match})` : ''}${r.locator ? ` · [${r.locator}]` : ''}`,
      `   ${r.snippet}`,
    ].join('\n')),
    '',
    results.some((r) => r.locator) ? 'Next: document_read { path, locator } for the full block, or document_cite { path, quote, locator } to verify a quotation.' : null,
    results.some((r) => r.line) ? 'Text files: read { filePath, offset: <line> } for the surrounding lines.' : null,
  ].filter((l) => l !== null).join('\n');
  return toolResult(`document_search — ${input.query}`, md, machine, {
    document: {
      schema: 1, op: 'search', query: input.query, scope: scope.real,
      results: results.slice(0, 20).map((r) => ({ document_id: r.document_id, locator: r.locator, line: r.line, path: r.path })),
      files_searched: docs.length, index_status: indexStatus,
    },
  });
}

// ---------------------------------------------------------------------------
// document_cite
// ---------------------------------------------------------------------------

// several quotes in one call (units are cached after the first)
async function execCiteMany(input, host, deps) {
  if (!Array.isArray(input.quotes)) return execCite(input, host, deps);
  if (!input.quotes.length || input.quotes.length > 20) throw new DocError('INVALID_RANGE', 'quotes: 1–20 items');
  const rows = [];
  for (const q of input.quotes) {
    const item = typeof q === 'string' ? { quote: q } : q;
    try {
      const r = await execCite({ path: input.path, quote: item.quote, locator: item.locator }, host, deps);
      const m = /```json\n([\s\S]*?)\n```$/.exec(resultText(r));
      rows.push(m ? JSON.parse(m[1]) : { verified: false, error: 'no result' });
    } catch (e) {
      if (e?.code === 'CANCELLED') throw e;
      rows.push({ verified: false, error: structuredError(e).code, message: String(e?.message ?? e).slice(0, 160) });
    }
  }
  const ok = rows.filter((r) => r.verified).length;
  const md = [
    `### document_cite — ${ok}/${rows.length} verified`,
    '',
    ...rows.map((r, i) => {
      const q = (typeof input.quotes[i] === 'string' ? input.quotes[i] : input.quotes[i].quote).replace(/\s+/g, ' ').slice(0, 120);
      return r.verified
        ? `${i + 1}. ✓ "${q}" → [${r.locator}]${r.match_scope === 'elsewhere' ? ' (NOT at the given locator — cite this one)' : ''}${r.revision_view ? ` (${r.revision_view} text of a tracked change)` : ''}`
        : `${i + 1}. ✗ "${q}" — NOT FOUND${r.closest?.locator ? ` (closest: [${r.closest.locator}])` : ''}${r.error ? ` (${r.error})` : ''}: paraphrase instead of quoting`;
    }),
  ].join('\n');
  return toolResult(`document_cite — ${ok}/${rows.length}`, md, { ok: true, tool: 'document_cite', verified: ok, total: rows.length, results: rows }, { document: null });
}

// document_compare (compare.js)
async function execCompare(input, host, deps) {
  const report = progressFor(host);
  if (typeof input.a !== 'string' || typeof input.b !== 'string') throw new DocError('INVALID_SPEC', 'a and b (document paths) are required');
  const t0 = Date.now();
  const load = async (p) => {
    const d = await loadSearchDoc(p, deps, report, true, t0 + SEARCH_BUDGET_MS(), host);
    if (d.skipped || d.unindexed) throw new DocError('UNSUPPORTED_FORMAT', `${p}: ${d.skipped ?? 'not indexed in the time budget — retry'}`);
    // tracked changes: compare what each version says (changes accepted)
    const units = d.units.filter((u) => u.type !== 'comment').map((u) => ({ ...u, text: revisionViews(u.text).find(([v]) => v === 'accepted')?.[1] ?? u.text }));
    return { ...d, units };
  };
  const [A, B] = [await load(input.a), await load(input.b)];
  let result;
  try { result = compareUnits(A.units, B.units); } catch (e) {
    if (e.code === 'TOO_MANY_CHANGES') throw new DocError('INVALID_RANGE', e.message);
    throw e;
  }
  const { changes, stats } = result;
  const where = (u) => (u ? `${u.page ? `p${u.page}` : `line ${u.line}`}${u.locator ? ` [${u.locator}]` : ''}` : '');
  const clip = (t, n = 300) => { const x = String(t).replace(/\s+/g, ' '); return x.length > n ? `${x.slice(0, n)}…` : x; };
  const lines = changes.map((c, i) => (c.kind === 'modified'
    ? `${i + 1}. ~ modified · A ${where(c.a)} → B ${where(c.b)}\n   ${clip(c.diff, 600)}`
    : c.kind === 'deleted'
      ? `${i + 1}. − deleted · A ${where(c.a)}\n   ${clip(c.a.text)}`
      : `${i + 1}. + added · B ${where(c.b)}\n   ${clip(c.b.text)}`));
  const partial = [A, B].filter((d) => d.partial).map((d) => `${path.basename(d.meta.path)}: ${d.meta.pages_indexed}/${d.meta.page_count} pages indexed`);
  const head = [
    `### document_compare — ${path.basename(A.meta.path)} → ${path.basename(B.meta.path)}`,
    '',
    `- A: ${stats.blocks_a} blocks / ${stats.sentences_a} sentences · B: ${stats.blocks_b} blocks / ${stats.sentences_b} sentences · unchanged ${stats.unchanged} · **modified ${stats.modified} · added ${stats.added} · deleted ${stats.deleted}** (sentence level)`,
    '- inline diff: [-removed-]{+inserted+}; spacing / line-break differences are not changes; tracked changes compared as accepted',
    partial.length ? `- warning: partially indexed (${partial.join('; ')}) — compare again for the full documents` : null,
  ].filter(Boolean);
  const caps = await deps.modelCaps(host?.sessionID);
  const budget = await budgetFor(caps);
  let body = lines.join('\n');
  let spill = null;
  if (budget.counter.count(body) > budget.maxTokens * 0.8) {
    spill = await writeSpill({ doc16: `${A.meta.document_id.slice(4, 12)}${B.meta.document_id.slice(4, 12)}`, filename: `compare ${path.basename(A.meta.path)} → ${path.basename(B.meta.path)}`, pages: null, text: [...head, '', body].join('\n') });
    let keep = [];
    for (const l of lines) { if (budget.counter.count([...keep, l].join('\n')) > budget.maxTokens * 0.6) break; keep.push(l); }
    body = `${keep.join('\n')}\n\n… ${lines.length - keep.length} more change(s) — full list saved to ${spill.path} (${spill.lines} lines; read it with read offset/limit or grep)`;
  }
  if (!changes.length) body = '(no differences in the text)';
  const md = [...head, '', body].join('\n');
  return toolResult(`document_compare`, md, {
    ok: true, tool: 'document_compare', a: A.meta.path, b: B.meta.path, stats,
    changes: changes.slice(0, 200).map((c) => ({ kind: c.kind, a: c.a?.locator ?? c.a?.line ?? null, b: c.b?.locator ?? c.b?.line ?? null, ...(c.diff ? { diff: clip(c.diff, 400) } : {}) })),
    spill: spill ? { path: spill.path, lines: spill.lines } : null,
  }, { document: null }, [], budget);
}

async function execCite(input, host, deps) {
  const report = progressFor(host);
  if (typeof input.quote !== 'string' || !input.quote.trim()) throw new DocError('INVALID_RANGE', 'quote is required');
  if (input.quote.length > 2000) throw new DocError('INVALID_RANGE', 'quote is too long (max 2000 characters)');
  const loc = input.locator ? decodeLocator(input.locator) : null;
  if (loc && loc.page == null) throw new DocError('INVALID_RANGE', 'document_cite needs a page locator (doc:…/tier:…/page:n[/block:k])');
  const prepared = await openAndDetect(input.path, deps.locationDir);
  if (prepared.format.format === 'image') {
    await prepared.fd.close().catch(() => {});
    throw new DocError('UNSUPPORTED_FORMAT', 'image files have no text layer to cite; OCR them with document_read view:"text" first');
  }
  let sha256;
  let units;
  let coverage = null;
  const session = new DocSession(prepared, { progress: report, signal: host?.signal });
  session.hostSessionID = typeof host?.sessionID === 'string' ? host.sessionID : null;
  try {
    if (prepared.format.format === 'notebook') {
      const nbd = await loadNotebook(prepared.fd, prepared.st);
      sha256 = nbd.sha256;
      units = indexUnits(notebookIndex(nbd).index, sha256.slice(0, 16), () => 'text');
    } else if (prepared.format.format === 'pdf') {
      const meta = await ensurePdfMeta(session);
      if (loc && loc.doc === meta.sha256.slice(0, 16) && loc.page <= meta.page_count && loc.tier !== 'text') {
        // make sure the cited page's layout/OCR tier is cached
        await runRoute(prepared, session, { tier: 'auto', rangeSpec: String(loc.page), deadline: budgetDeadline() }, report, deps.route);
      }
      const w = await pdfWholeView(prepared, session, { deadline: budgetDeadline() });
      sha256 = w.meta.sha256;
      units = indexUnits(w.view.index, sha256.slice(0, 16), w.view.tierOf);
      coverage = { pages_indexed: w.indexed, page_count: w.pageCount };
    } else {
      const cached = await cachedDocIndex(prepared, prepared.format.format);
      if (cached) {
        sha256 = cached.sha256;
        units = indexUnits(cached.index, sha256.slice(0, 16), () => 'flash');
      } else {
        const res = await runRoute(prepared, session, { tier: 'flash', rangeSpec: 'all' }, report, deps.route);
        sha256 = res.source_sha256;
        units = indexUnits(res.index, sha256.slice(0, 16), pageTierOf(res));
      }
    }
  } finally {
    await session.close();
  }
  const doc16 = sha256.slice(0, 16);
  const partialNote = coverage && coverage.pages_indexed < coverage.page_count
    ? `only ${coverage.pages_indexed}/${coverage.page_count} pages are indexed so far (continuing in the background) — a NOT FOUND may change; retry shortly`
    : null;
  if (loc && loc.doc !== doc16) {
    throw new DocError('INVALID_RANGE', `locator points at doc:${loc.doc}…, not this document (doc:${doc16})`);
  }
  const r = locateQuote(units, input.quote, loc ? { page: loc.page, block: loc.block ?? null } : null);
  const quoteShort = input.quote.replace(/\s+/g, ' ').slice(0, 200);
  let machine;
  let md;
  if (r.found) {
    const span = r.span.length > 2000 ? r.span.slice(0, 2000) : r.span;
    const src = r.next_unit ? `${r.unit.text}\n${r.next_unit.text}` : r.unit.text;
    machine = {
      ok: true, tool: 'document_cite', verified: true,
      document_id: `doc:${doc16}`,
      match_scope: r.scope,
      locator: r.unit.locator,
      locator_end: r.next_unit?.locator ?? null,
      requested_locator: input.locator ?? null,
      case_insensitive: r.caseInsensitive,
      source_text: span,
      revision_view: r.revision_view ?? null,
      excerpt: excerpt(src, r.start, r.end),
    };
    md = [
      `### document_cite — verified ✓`,
      '',
      `- quote: "${quoteShort}"`,
      `- found at [${r.unit.locator}]${r.next_unit ? ` → [${r.next_unit.locator}]` : ''} (${r.scope === 'locator' ? 'exactly at the given locator' : r.scope === 'same_page' ? 'same page, different block than the given locator' : r.scope === 'elsewhere' ? 'NOT at the given page — cite this locator instead' : r.scope === 'spans_blocks' ? 'spans two blocks' : 'in the document'})${r.caseInsensitive ? ' · letter case differs from the source' : ''}${r.revision_view ? ` · matches the ${r.revision_view} text of a tracked change (${r.revision_view === 'accepted' ? 'changes accepted' : 'changes rejected'})` : ''}`,
      `- verbatim source text: "${span.replace(/\s+/g, ' ').slice(0, 600)}"`,
      `- context: ${machine.excerpt}`,
    ].join('\n');
  } else {
    machine = {
      ok: true, tool: 'document_cite', verified: false,
      document_id: `doc:${doc16}`,
      requested_locator: input.locator ?? null,
      coverage,
      closest: r.closest ? {
        locator: r.closest.unit.locator,
        coverage: Number(r.closest.coverage.toFixed(3)),
        excerpt: r.closest.unit.text.replace(/\s+/g, ' ').slice(0, 400),
      } : null,
    };
    md = [
      `### document_cite — NOT FOUND ✗`,
      '',
      `- quote: "${quoteShort}"`,
      '- this text does not occur in the document (whitespace/width/quote-style differences already ignored) — do not present it as a verbatim quotation',
      partialNote ? `- note: ${partialNote}` : null,
      r.closest
        ? `- closest block [${r.closest.unit.locator}] (character-pair overlap ${(r.closest.coverage * 100).toFixed(0)}%): "${machine.closest.excerpt.slice(0, 300)}"`
        : '- no similar block found',
    ].filter((l) => l !== null).join('\n');
  }
  return toolResult(`document_cite — ${machine.verified ? 'verified' : 'not found'}`, md, machine, {
    document: {
      schema: 1, op: 'cite', document_id: `doc:${doc16}`, sha256, verified: machine.verified,
      locator: machine.locator ?? machine.closest?.locator ?? null, requested_locator: input.locator ?? null,
    },
  });
}

// ---------------------------------------------------------------------------
// document_status
// ---------------------------------------------------------------------------

async function execStatus(input, host, deps) {
  const report = progressFor(host);
  report('collecting status (config, bundle, sandbox probe, jobs)');
  const payload = await statusPayload({
    path: typeof input.path === 'string' && input.path ? input.path : null,
    job: typeof input.job === 'string' && input.job ? input.job : null,
    selftest: input.selftest !== false,
    sweep: deps.sweep,
    locationDir: deps.locationDir,
  });
  const bundle = payload.model_bundle ?? {};
  const md = [
    `### document_status`,
    '',
    `- mineru ${payload.versions?.mineru} (CPU-only, sandboxed, offline) · node ${payload.versions?.node} · facade schema ${payload.versions?.facade_schema}`,
    `- tiers: enabled ${payload.tiers?.enabled?.join(', ')} · disabled ${Object.keys(payload.tiers?.disabled ?? {}).join(', ')}`,
    `- config ${payload.config_hash?.slice(0, 12)}… · model-bundle ${payload.model_bundle_hash?.slice(0, 12)}… ${bundle.ok ? '(bundle verified)' : 'BUNDLE VERIFY FAILED — see machine block'}`,
    `- sandbox: ${payload.sandbox?.selftest?.ok ? 'ok (no GPU devices visible, no network)' : 'FAILED: ' + (payload.sandbox?.selftest?.detail ?? 'unknown')}`,
    `- office page images: ${payload.capabilities?.office_render?.available ? `LibreOffice ${payload.capabilities.office_render.version}` : 'unavailable (LibreOffice not installed)'}`,
    `- semantic search: ${payload.capabilities?.semantic_search?.model ?? 'unavailable (backend/embed-install.sh)'} · figure OCR: ${payload.capabilities?.figure_ocr?.engine ?? 'unavailable (backend/tessdata-install.sh)'} · pandoc: ${payload.capabilities?.pandoc ? 'yes' : 'no'} · host routing: ${payload.capabilities?.host_routing}`,
    payload.capabilities?.attachments ? `- attachment hook (this process): ${payload.capabilities.attachments.requests} request(s) · PDF parts ${payload.capabilities.attachments.pdf_parts} (converted ${payload.capabilities.attachments.pdf_rewritten}, native ${payload.capabilities.attachments.pdf_native}) · documents ${payload.capabilities.attachments.documents_rewritten} · pasted originals found ${payload.capabilities.attachments.originals_found} · unknown media shapes ${payload.capabilities.attachments.unrecognized_media}` : null,
    `- cache: ${payload.cache?.sources ?? 0} source record(s), ${payload.cache?.parse_artifacts ?? 0} artifact(s), ${payload.cache?.total_bytes ?? 0} bytes`,
    `- load sweep: ${deps.sweep?.stopped?.length ? `stopped ${deps.sweep.stopped.length} stale scope(s)` : 'no stale scopes'}`,
    ...(payload.warnings ?? []).map((w) => `- warning: ${w}`),
    payload.document?.error ? `- document lookup: ${payload.document.error} — ${payload.document.message}` : null,
    payload.document?.sha256
      ? `- document: ${payload.document.document_id}${payload.document.page_count ? ` · ${payload.document.page_count} pages` : ''} · text layer ${payload.document.coverage?.text_layer ?? '—'} · layout ${payload.document.artifacts?.flash ? (payload.document.artifacts.flash.full ? 'full' : `${payload.document.artifacts.flash.pages_parsed} pages`) : 'none'} · OCR ${payload.document.artifacts?.basic?.pages_parsed ?? 0} pages`
      : null,
    ...(payload.document?.background ?? []).map((t) => `- background ${t.kind}: ${t.state} ${t.done}/${t.total ?? '?'} pages${t.error ? ` — ${t.error}` : ''}`),
    payload.background?.length ? `- background tasks: ${payload.background.filter((t) => t.state === 'running').length} running, ${payload.background.length} known` : null,
    payload.job
      ? `- job: exit_code=${payload.job.exit_code} tier=${payload.job.tier} pages=${payload.job.pages ?? 'all'} timed_out=${payload.job.timed_out} duration=${payload.job.duration_ms} ms`
      : null,
  ].filter((l) => l !== null).join('\n');
  return toolResult('document_status', md, payload, { document: null, status: true });
}

// ---------------------------------------------------------------------------
// definitions (registration — trace plugin pattern)
// ---------------------------------------------------------------------------

async function execAuthor(i, h, d, getInspect) {
  const r = await authorDocument(i, d.locationDir);
  // rendered checks + preview pages (quality.js); images only for models
  // that take them
  let caps = { supportsImage: null };
  try { caps = await d.modelCaps(h?.sessionID); } catch { /* unknown */ }
  const layouts = [];
  const attachments = [];
  for (const c of r.collected) {
    const lay = i.qa === false ? null : await layoutQa({ finalPath: c.path, ext: path.extname(c.path).slice(1), previewPages: caps.supportsImage === true ? PREVIEW_PAGES : 0 });
    layouts.push(lay);
    if (lay?.preview?.length) {
      attachments.push(...await imageContent(lay.preview.map((im) => ({ path: im.path, sha256: im.sha256, mime: 'image/jpeg', name: `${path.basename(c.path)} page ${im.page}.jpg` }))));
    }
  }
  const inspections = [];
  for (const c of r.collected) {
    try {
      const ins = getInspect();
      const res = await ins.execute({ path: c.path }, h);
      const m = /```json\n([\s\S]*?)\n```$/.exec(resultText(res));
      inspections.push({ path: c.path, inspect: m ? JSON.parse(m[1]) : null });
    } catch (e) {
      inspections.push({ path: c.path, inspect_error: String(e?.message ?? e).slice(0, 200) });
    }
  }
  const md = [
    `### document_author`,
    '',
    `${r.collected.length} output(s) written:`,
    ...r.collected.map((c) => `- ${c.path} (${c.format}, ${c.bytes} B, sha256 ${c.sha256.slice(0, 12)}…${c.backup ? `, backup: ${c.backup}` : ''})`),
    ...r.collected.filter((c) => c.preservation).map((c) => (Object.keys(c.preservation.lost).length
      ? (c.preservation.blocking
        ? `- ${path.basename(c.path)}: content removed vs ${c.preservation.baseline} (allow_loss): ${Object.entries(c.preservation.lost).map(([k, v]) => `${k} ${v.before}→${v.after}`).join(', ')}`
        : `- ⚠ ${path.basename(c.path)} has less than ${c.preservation.baseline}: ${Object.entries(c.preservation.lost).map(([k, v]) => `${k} ${v.before}→${v.after}`).join(', ')} — fine for a derived/summary file; if it is meant to be an edited copy, content was lost (modify the original package instead of rebuilding it)`)
      : `- ${path.basename(c.path)}: all parts of the ${c.preservation.baseline} preserved (${Object.entries(c.preservation.before ?? {}).map(([k, v]) => `${k} ${v}`).join(', ') || 'no media/charts/objects'})`)),
    ...r.collected.filter((c) => c.formula_check).map((c) => {
      const f = c.formula_check;
      if (f.unavailable || f.error) return `- ${path.basename(c.path)} formulas: not checked (${f.unavailable ?? f.error})`;
      const errs = f.errors.length ? ` — **${f.errors.length} error cell(s)**: ${f.errors.slice(0, 8).map((e) => `${e.sheet}!${e.cell} ${e.formula} → ${e.value}`).join('; ')}` : ' — no error cells';
      const sample = f.sample.slice(0, 5).map((e) => `${e.sheet}!${e.cell}=${e.value}`).join(', ');
      return `- ${path.basename(c.path)} formulas: ${f.formulas} computed by ${f.engine}${errs}${sample ? ` · e.g. ${sample}` : ''}${f.uncomputed ? ` · ${f.uncomputed} without a value` : ''}${f.recalculated ? ' · results stored in the file' : ''}${f.recalculate_skipped ? ` · ${f.recalculate_skipped}` : ''}`;
    }),
    ...r.collected.flatMap((c, k) => qaLines(path.basename(c.path), c.qa, layouts[k])),
    attachments.length ? `- preview: first page(s) of each output attached as images — look for overflow, overlap, empty or cut-off areas` : null,
    '',
    `- stdout: ${r.stdout ? r.stdout.slice(0, 200) : '(empty)'}`,
    `- stderr: ${r.stderr ? r.stderr.slice(0, 200) : '(empty)'}`,
    ...inspections.map((x) => (x.inspect
      ? `- inspect ${path.basename(x.path)}: ok`
      : `- inspect ${path.basename(x.path)}: ${x.inspect_error ?? 'failed'}`)),
  ].filter((l) => l !== null).join('\n');
  return toolResult('document_author', md, {
    ok: true, op: 'author', collected: r.collected, inspections,
    layout: layouts.map((l) => (l ? { rendered_via: l.rendered_via ?? null, pages: l.pages ?? null, layout: l.layout ?? null, preview_pages: (l.preview ?? []).map((im) => im.page), error: l.error ?? l.unavailable ?? null } : null)),
    script_sha256: r.scriptSha, inputs_sha256: r.inputShas, author_env: r.authorEnv,
    stdout: r.stdout, stderr: r.stderr,
  }, { document: { op: 'author', script_sha256: r.scriptSha, inputs: r.inputShas, outputs: Object.fromEntries(r.collected.map((c) => [c.path, c.sha256])), author_env: r.authorEnv } }, attachments);
}

// document_convert (convert-tool.js): generated document_author scripts
async function execConvert(i, h, d) {
  const to = String(i.to ?? '').toLowerCase();
  const o = await openDocument(i.path, { locationDir: d.locationDir });
  const src = o.realpath;
  await o.fd.close().catch(() => {});
  const srcExt = path.extname(src).slice(1).toLowerCase();
  const plan = planConversion(srcExt, to);
  const outExt = to === 'searchable_pdf' ? 'pdf' : to;
  const output = i.output ?? path.join(path.dirname(src), `${path.basename(src, path.extname(src))}${to === 'searchable_pdf' ? '-searchable' : ''}.${outExt}`);
  const outName = path.basename(output);
  const author = (spec) => execAuthor({ ...spec, lang: 'python', outputs: [{ path: output, format: outExt }], overwrite: i.overwrite === true, qa: i.qa }, h, d,
    () => ({ execute: (input, host) => execInspect(input, host, d) }));
  const temps = [];
  const note = [];
  try {
    let inputs = [src];
    let inName = path.basename(src);
    let engine = plan;
    if (plan.engine === 'sheet_csv') {
      const prepared = await openAndDetect(src, d.locationDir);
      const sha = crypto.createHash('sha256').update(await fsp.readFile(src)).digest('hex');
      await prepared.fd.close().catch(() => {});
      const facts = await factsFor(prepared, sha, h?.signal);
      const name = i.sheet ?? facts?.sheets?.[0]?.name;
      const got = facts && name ? sheetCsv(facts, name) : null;
      if (!got) throw new DocError('INVALID_RANGE', `sheet ${name ? `"${name}" ` : ''}not found`);
      const t = await tempInput('sheet.csv', got.csv);
      temps.push(t.dir);
      inputs = [t.file];
      inName = 'sheet.csv';
      engine = { engine: 'copy' };
      note.push(`sheet "${name}" → CSV (displayed values${got.sheet.uncached?.length ? `; ${got.sheet.uncached.length} formula result(s) computed at read` : ''})`);
    } else if (plan.engine === 'pipeline') {
      const r = await execRead({ path: src, export: true, view: 'text', fresh: true }, h, d);
      const m = /```json\n([\s\S]*?)\n```$/.exec(resultText(r.result ?? r));
      const machine = m ? JSON.parse(m[1]) : null;
      const spillPath = machine?.spill?.path;
      if (!spillPath) throw new DocError('PARSE_FAILED', 'the page pipeline produced no export');
      const spill = await fsp.readFile(spillPath, 'utf8');
      if (to === 'md') {
        const t = await tempInput('doc.md', pipelineMarkdown(spill));
        temps.push(t.dir); inputs = [t.file]; inName = 'doc.md'; engine = { engine: 'copy' };
      } else {
        const t = await tempInput('doc.html', pipelineHtml(spill, path.basename(src)));
        temps.push(t.dir); inputs = [t.file]; inName = 'doc.html';
      }
      note.push(`PDF read through the page pipeline (text layer / layout / OCR per page, tables kept)${machine.pending_pages?.length ? `; layout analysis still pending for pages ${serializePages(machine.pending_pages)} (text layer used)` : ''}`);
    } else if (plan.engine === 'ocr_pdf') {
      const pages = await withDoc({ path: src }, d, () => {}, async (prepared, session) => {
        const isPdf = prepared.format.format === 'pdf';
        const res = await runRoute(prepared, session, { tier: isPdf ? (i.force_ocr ? 'basic' : 'auto') : 'basic', rangeSpec: isPdf ? (i.range ?? 'all') : 'all' }, () => {}, d.route);
        if (isPdf && (res.requested_pages?.length ?? 0) > 300) throw new DocError('INVALID_RANGE', 'searchable_pdf: at most 300 pages per call; pass range');
        const ocrPages = new Set(isPdf ? (res.pages_by_tier?.basic ?? []) : [1]);
        return (res.index?.pages ?? []).filter((pg) => ocrPages.has(pg.page)).map((pg) => ({
          page: pg.page,
          blocks: pg.blocks.filter((b) => Array.isArray(b.bbox) && (b.text || b.table_html))
            .map((b) => ({ bbox: b.bbox, text: b.text || String(b.table_html).replace(/<[^>]+>/g, ' ') })),
        }));
      }, h);
      const t = await tempInput('ocr.json', JSON.stringify({ pages }));
      temps.push(t.dir);
      inputs = [src, t.file];
      note.push(pages.length ? `OCR text layer on ${pages.length} page(s) without a text layer (${serializePages(pages.map((p) => p.page))})` : 'every page already has a text layer — output is an unchanged copy');
    }
    if (i.reference) inputs.push(i.reference);
    const script = scriptFor(engine, { inName, outName, to, fromExt: srcExt, reference: i.reference ? path.basename(i.reference) : null });
    const res = await author({ script, inputs });
    const prefix = `(document_convert: ${path.basename(src)} → ${outName} via ${{ lo: 'LibreOffice', pandoc: 'pandoc', pandoc_pdf: 'pandoc → typst', pipeline: 'page pipeline → pandoc', ocr_pdf: 'OCR text layer', sheet_csv: 'sheet facts', image_pdf: 'Pillow', copy: 'page pipeline' }[plan.engine]}${note.length ? `; ${note.join('; ')}` : ''})`;
    if (typeof res.output === 'string') res.output = `${prefix}\n${res.output}`;
    if (typeof res.content === 'string') res.content = `${prefix}\n${res.content}`;
    else if (Array.isArray(res.content) && res.content[0]?.type === 'text') res.content[0] = { ...res.content[0], text: `${prefix}\n${res.content[0].text}` };
    return res;
  } finally {
    for (const dir of temps) await fsp.rm(dir, { recursive: true, force: true }).catch(() => {});
  }
}

async function execAnalyze(i, h, d) {
  const report = progressFor(h);
  report('running analysis script (sandbox, read-only)');
  const r = await authorDocument(i, d.locationDir, { mode: 'analyze' });
  const attachments = r.images.map((im) => ({ type: 'file', uri: `data:${im.mime};base64,${im.data}`, mime: im.mime, name: im.name }));
  const md = [
    `### document_analyze`,
    '',
    `- inputs: ${Object.keys(r.inputShas).length ? Object.keys(r.inputShas).map((n) => `/in/${n}`).join(', ') : '(none)'}`,
    r.images.length ? `- images attached: ${r.images.map((im) => `${im.name} (${Math.round(im.bytes / 1024)} KiB)`).join(', ')}` : null,
    r.discarded.length ? `- not returned: ${r.discarded.map((x) => `${x.name} (${x.reason})`).join(', ')}` : null,
    r.stdout_truncated ? '- stdout truncated at 16 KB — print a summary instead of whole tables' : null,
    '',
    'stdout:',
    '```',
    r.stdout || '(empty)',
    '```',
    r.stderr ? ['', 'stderr:', '```', r.stderr.slice(-2000), '```'] : null,
  ].filter((l) => l !== null).flat().join('\n');
  return toolResult('document_analyze', md, {
    ok: true, op: 'analyze',
    images: r.images.map(({ data, ...rest }) => rest),
    discarded: r.discarded,
    stdout_bytes: Buffer.byteLength(r.stdout), stdout_truncated: r.stdout_truncated,
    script_sha256: r.scriptSha, inputs_sha256: r.inputShas, author_env: r.authorEnv,
  }, {
    document: { op: 'analyze', script_sha256: r.scriptSha, inputs: r.inputShas, images: r.images.map((im) => im.sha256), author_env: r.authorEnv },
  }, attachments);
}

export function definitions(deps = {}) {
  const locationDir = deps.locationDir ?? process.cwd();
  const sweep = deps.sweep ?? null;
  const route = deps.routeDocument ?? null; // test seam: inject a failing router
  // session -> model image capability (index.js passes createModelCaps(ctx));
  // without it, auto never attaches images (fail-closed)
  const modelCaps = deps.modelCaps ?? staticModelCaps(null);
  const tool = (name, description, input, fn) => ({
    name,
    description,
    input,
    output: { type: 'object', additionalProperties: true },
    options: { codemode: false, permission: name },
    async execute(input, host) {
      try {
        checkCancelled(host?.signal);
        const result = await fn(input, host, { locationDir, sweep, route: route ?? undefined, modelCaps });
        checkCancelled(host?.signal);
        return result;
      } catch (err) {
        const structured = structuredError(err);
        const jobId = err?.extra?.job ?? err?.job ?? (typeof input?.job === 'string' ? input.job : null);
        await logToolError(name, err, jobId);
        const md = [
          `### ${name}`,
          '',
          `Failed: **${structured.code}** — ${structured.message}`,
          structured.flash_failed ? '' : null,
          structured.flash_failed ? `flash_failed: ${structured.flash_failed}` : null,
        ].filter((l) => l !== null).join('\n');
        return toolResult(`${name} — ${structured.code}`, md, structured, { document: null, error: structured });
      }
    },
  });
  return [
    tool(
      'document_author',
      'Run a model-authored script (python via the author venv, or typst) inside the SAME bwrap sandbox as parsing: no network, no GPU devices, CPU/memory limited, 120 s timeout, stdout/stderr truncated to 8 KB. SANDBOX PATHS: host paths are NOT visible inside the script — read inputs from /in/<file name>, save each declared output as /out/<file name of its path> (also given as env OUTPUT_1, OUTPUT_2 …); the host targets are written by the tool afterwards. Only the DECLARED outputs are collected to their host targets with the full path-safety chain (parent realpath, refused roots, symlinks, EXISTS, atomic write, overwrite backup). Each output is auto-inspected (document_inspect) with the structure summary in the result.',
      schema({
        script: { ...str, description: 'The script text (python, or typst markup). Max 200 KB. XOR script_path.' },
        script_path: { ...str, description: 'OR a path to the script file (goes through the read-path checks)' },
        lang: { enum: ['python', 'typst'], description: 'python runs via the author venv; typst compiles to PDF' },
        inputs: { type: 'array', items: { ...str }, description: 'Input file paths — validated like document_read, copied read-only into the sandbox at /in' },
        outputs: {
          type: 'array', minItems: 1,
          items: {
            type: 'object',
            properties: { path: { ...str, description: 'Host target path (absolute, or relative to the working directory). The script saves it as /out/<file name of this path>, never to the host path.' }, format: { ...str, description: 'Must match the file extension' } },
            required: ['path', 'format'],
          },
          description: 'The declared outputs. ONLY these files are collected from the sandbox; everything else is discarded.',
        },
        overwrite: { type: 'boolean', description: 'Allow overwriting existing targets (the old file is backed up to ~/backups/controlled-writes first). Default false.' },
        recalculate: { type: 'boolean', description: 'xlsx: store computed formula results in the file (LibreOffice recalculation; only if the round-trip loses no parts). Every xlsx output gets a formula check (errors like #DIV/0!, #REF!, #NAME?) regardless.' },
        qa: { type: 'boolean', description: 'Rendered checks after writing (default true): each output is rendered (LibreOffice for Office files) and checked for text beyond the page, overlapping text and pptx text overflowing its box; models that take images also get the first pages as previews. Package validation, redline completeness and formula lint always run.' },
        allow_loss: { type: 'boolean', description: 'docx/pptx/xlsx: replacing an existing file is refused (LOSS_DETECTED) when the new file has fewer images, charts, embedded objects, pivot tables, comments, notes, slides or sheets than the file it replaces; set true only when that removal is intended. (A new file derived from a same-format input is only warned about.)' },
      }, ['lang', 'outputs']),
      (i, h, d) => execAuthor(i, h, d, () => ({ execute: (input, host) => execInspect(input, host, d) })),
    ),
    tool(
      'document_analyze',
      'Analyze documents/data with a python script in the same sandbox as document_author (no network, no GPU, 120 s, CPU/memory limited), READ-ONLY: nothing is written to the host. The author venv has pandas, numpy, matplotlib (Agg, CJK fonts), openpyxl, python-docx, python-pptx, pypdf, pdfplumber. Inputs are copied read-only to /in/<name>. Returns stdout (≤16 KB — print summaries, not whole tables) plus up to 4 images the script saves to /out (png/jpg, e.g. charts via plt.savefig("/out/chart.png")) attached for the model.',
      schema({
        script: { ...str, description: 'Python source (≤200 KB). XOR script_path.' },
        script_path: { ...str, description: 'OR a path to the script file' },
        inputs: { type: 'array', items: { ...str }, description: 'Files to analyze — validated like document_read, available at /in/<basename>' },
      }, []),
      (i, h, d) => execAnalyze(i, h, d),
    ),
    tool(
      'document_compare',
      'Compare two versions of a document (any formats the pipeline reads: docx vs docx, PDF vs PDF, docx vs the PDF made from it …): modified / added / deleted blocks with a locator on each side and an inline diff ([-removed-]{+inserted+}). Spacing and line breaks are not changes; tracked changes are compared as accepted. Large diffs are saved to a file.',
      schema({
        a: { ...str, description: 'Earlier version (path)' },
        b: { ...str, description: 'Later version (path)' },
      }, ['a', 'b']),
      (i, h, d) => execCompare(i, h, d),
    ),
    tool(
      'document_convert',
      'Convert a document to another format and write it (same write safety and QA as document_author). Office/ODF/RTF/HTML → pdf, docx, odt, xlsx, pptx … (LibreOffice, layout kept); Markdown/HTML/RST/EPUB ↔ docx, odt, html, md, epub (pandoc; docx → md keeps tracked changes); Markdown → pdf (pandoc → typst, CJK fonts); PDF → md, docx, html, odt, epub, txt through the page pipeline (text layer, layout analysis, OCR for scanned pages, tables kept); scanned PDF or image → searchable_pdf (invisible OCR text layer on pages without text, Chinese included); xlsx → csv (one sheet, formula results).',
      schema({
        path: { ...str, description: 'Source document' },
        to: { enum: CONVERT_TARGETS, description: 'Target format' },
        output: { ...str, description: 'Target path (default: next to the source, same name, new extension; searchable_pdf adds -searchable)' },
        overwrite: { type: 'boolean', description: 'Allow replacing an existing target (backed up first). Default false.' },
        reference: { ...str, description: 'docx/odt targets via pandoc: a .docx/.odt whose styles to use (--reference-doc)' },
        sheet: { ...str, description: 'xlsx → csv: sheet name (default the first sheet)' },
        range: { ...str, description: 'searchable_pdf: pages to OCR (default all, at most 300 per call)' },
        force_ocr: { type: 'boolean', description: 'searchable_pdf: OCR every page, also pages that already have a text layer' },
        qa: { type: 'boolean', description: 'Rendered checks + preview of the output (default true)' },
      }, ['path', 'to']),
      (i, h, d) => execConvert(i, h, d),
    ),
    tool(
      'document_inspect',
      'Inspect a document: format, size, page count, outline (PDF bookmarks or layout titles), pages needing OCR, table/figure/equation counts, Office structure (slides/sheets/headings), and suggested follow-up calls. Large PDFs answer within a time budget: page count, bookmarks and the text layer come first; layout analysis continues in the background and the result states its coverage. Never OCRs.',
      schema({
        path: { ...str, description: 'Document path (absolute, or relative to the working directory)' },
        refresh: { type: 'boolean', description: 'Re-hash the source bytes independently and report drift from the cached source record' },
      }, ['path']),
      (i, h, d) => execInspect(i, h, d),
    ),
    tool(
      'document_read',
      'Read a document: locator-headed text (hard cap 24000 UTF-8 bytes) plus a JSON machine block. PDFs of any length are read by page window: each call parses only the pages it returns and gives a `next` cursor to continue. Without range/query/cursor a long document returns its first block plus the outline (bookmarks). query = a section title (bookmark or heading). view=auto (default) also attaches page images for pages whose text is lossy (tables, figures, equations, scanned/OCR pages; ≤4 per call) when the current model accepts images; view=image returns up to 20 rendered pages (JPEG, 100 DPI); image files are returned as the image itself for vision models (view=text runs OCR instead).',
      schema({
        path: { ...str, description: 'Document path' },
        range: { ...str, description: 'Pages: "all" (default), "3", "10-15", "1-5,8", "r1" = last page. PDF pages; for EPUB chapters, pptx slides and other multi-page formats, their parsed pages' },
        query: { ...str, description: 'Section title to locate (case-insensitive substring; PDF bookmarks first); reads that section' },
        locator: { ...str, description: 'doc:<16hex>/tier:<flash|basic>/page:<n>[/block:<k>] — start at that block' },
        tier: { enum: ['auto', 'flash', 'basic'], description: 'auto = flash + quality gate + basic OCR fallback (default)' },
        limit: { type: 'integer', minimum: 1, description: 'Token budget for the text, counted with the current model\'s tokenizer (default and maximum: the read cap, 25000 tokens)' },
        cursor: { ...str, description: 'Opaque next cursor from a previous response' },
        export: { type: 'boolean', description: 'Also save the full text of the requested pages (the whole document when no range/query) to a locator-headed Markdown file for read/grep; done automatically when an explicit request does not fit in one result' },
        fresh: { type: 'boolean', description: 'Re-send content even if the same read is still in this conversation (otherwise an unchanged re-read returns a short notice)' },
        view: { enum: ['auto', 'text', 'image', 'both'], description: 'auto (default): text + page images where text is lossy, if the model accepts images · text: text only (image files → OCR) · image: up to 20 rendered pages (PDF/Office) or the image file itself · both: text + an image of every page in the window (≤20 pages; PDF)' },
      }, ['path']),
      (i, h, d) => execRead(i, h, d),
    ),
    tool(
      'document_extract',
      'Extract one target: table (html|markdown|csv|json), figure (with optional rendered page image), equation (latex), page, section (by title query), block (by locator), slide (pptx) or sheet (xlsx; format=csv for cell data).',
      schema({
        path: { ...str, description: 'Document path' },
        kind: { enum: ['table', 'figure', 'equation', 'page', 'section', 'block', 'slide', 'sheet'] },
        index: { type: 'integer', minimum: 1, description: '1-based document-order position (table/figure/equation/slide/sheet); default 1' },
        range: { ...str, description: 'Pages (kind=page; PDF)' },
        query: { ...str, description: 'Section title (kind=section) or sheet name (kind=sheet)' },
        locator: { ...str, description: 'doc:<16hex>/tier:<t>/page:<n>/block:<k> (kind=block; or select a table/figure/equation)' },
        tier: { enum: ['auto', 'flash', 'basic'] },
        format: { enum: ['html', 'markdown', 'csv', 'json', 'latex', 'formulas'], description: 'Output format for table/equation/sheet (default html). kind=sheet: csv = displayed values, formulas = formulas where cells have them' },
        include_image: { type: 'boolean', description: 'kind=figure: render the page image (PDF only)' },
        limit: { type: 'integer', minimum: 1, description: 'Token budget for the text (default and maximum: 25000 tokens of the current model)' },
        cursor: { ...str, description: 'kind=section/page/block: opaque next cursor from a previous response' },
      }, ['path', 'kind']),
      (i, h, d) => execExtract(i, h, d),
    ),
    tool(
      'document_search',
      'Full-text search over one document or a folder of documents (PDF, Office, EPUB, HTML, CSV and Markdown/text files): ranked matching blocks with locators and «highlighted» snippets. Chinese/Japanese/Korean text is matched by character pairs, other scripts by words. Parsed documents come from the cache; new ones are parsed once (text layer, no OCR) within a time budget — if the result says index partial, call again to continue. Use it to find where something is discussed before reading; then document_read { locator } for the full block.',
      schema({
        path: { ...str, description: 'A document, or a directory to search (absolute, or relative to the working directory)' },
        query: { ...str, description: 'Words, a phrase, or a question (any language; hybrid mode also finds passages that say it in other words or another language)' },
        mode: { enum: ['hybrid', 'keyword', 'semantic'], description: 'hybrid (default when the local embedding model is installed): keyword BM25 + multilingual embeddings fused · keyword: exact terms only · semantic: meaning only' },
        limit: { type: 'integer', minimum: 1, maximum: 50, description: 'Max results (default 10)' },
        recursive: { type: 'boolean', description: 'Directory: include subdirectories (default false; hidden, .git, node_modules skipped)' },
        max_files: { type: 'integer', minimum: 1, maximum: 500, description: 'Directory: max files considered (default 200)' },
      }, ['path', 'query']),
      (i, h, d) => execSearch(i, h, d),
    ),
    tool(
      'document_cite',
      'Verify a quotation before presenting it as verbatim: checks that the text really occurs in the document (at the given locator, else on its page, else anywhere) and returns the exact source span plus the correct locator. Whitespace, full/half-width and quote-style differences are ignored. If not found, returns the closest block — then paraphrase instead of quoting.',
      schema({
        path: { ...str, description: 'Document path' },
        quote: { ...str, description: 'The exact text you intend to quote (≤2000 characters)' },
        quotes: { type: 'array', maxItems: 20, items: { anyOf: [{ ...str }, { type: 'object', properties: { quote: { ...str }, locator: { ...str } }, required: ['quote'] }] }, description: 'Several quotes to verify in one call (instead of quote): strings or {quote, locator}' },
        locator: { ...str, description: 'Optional: doc:<16hex>/tier:<flash|basic>/page:<n>[/block:<k>] where you believe the quote is' },
      }, ['path']),
      (i, h, d) => execCiteMany(i, h, d),
    ),
    tool(
      'document_status',
      'Pipeline health: MinerU version, enabled/disabled tiers, config + model-bundle hashes and integrity, sandbox isolation self-test, cache statistics, recent jobs, plugin-load scope sweep, and optional per-document parse state. Full data in the machine block.',
      schema({
        path: { ...str, description: 'Optional: also report parse state for this document' },
        job: { ...str, description: 'Optional: also include one job record (jobs/<id>.json)' },
        selftest: { type: 'boolean', description: 'Run the sandbox isolation probe (default true)' },
      }, []),
      (i, h, d) => execStatus(i, h, d),
    ),
  ];
}
