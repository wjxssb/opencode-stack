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
import { nativeTextEvidence } from './native-evidence.js';
import fsp from 'node:fs/promises';
import path from 'node:path';

import { NATIVE_VERSION, ROOT, CAS_PARSES } from './paths.js';
import { routeDocument, textLayerPage } from './router.js';
import { detectFormat } from './format.js';
import { probeContainer } from './container.js';
import { FORMATS } from './formats.js';
import { normalizeDocument } from './normalize.js';
import { openDocument, openRealpath, isSecretPath } from './open.js';
import {
  assertQuery, listCandidates, cachedDocIndex, indexUnits, textUnits, unitStats, rank, snippet, extOf,
  TEXT_EXTS, TEXT_FILE_MAX_BYTES, SEARCH_DEFAULT_FILES, SEARCH_MAX_FILES,
} from './search.js';
import { getConfigHash, getModelBundleHash } from './configstate.js';
import { remoteEnabled } from './remote.js';
import { reviewDocument } from './visual-review.js';
import { decodeLocator, pageLocator } from './locate.js';
import {
  projectMiddle, outlineHint, targetIndex, resolveSection, isTitleBlock, isImageBlock,
  encodeCursor, decodeCursor, HARD_CAP_BYTES, DEFAULT_LIMIT_CHARS,
} from './projection.js';
import { officeStructure, officeSheetCsv } from './office.js';
import { OOXML_FORMATS, ooxmlFacts, sheetCsv, summaryLine } from './ooxml.js';
import { layoutQa, qaLines, pixelAdvisory, verifyLayout } from './quality.js';
import { semanticAvailable, unitVectors, queryEmbedding, semanticRank, rrfFuse, rerankCandidates } from './semantic.js';
import { compareUnits } from './compare.js';
import { figureOcrAvailable } from './figureocr.js';
import { planConversion, scriptFor, pipelineMarkdown, pipelineHtml, tempInput, CONVERT_TARGETS } from './convert-tool.js';
import { renderPdfPages, renderOptions, regionOf, imageLimits, limitsLine, RENDER_MAX_PAGES, RENDER_MAX_DPI, pageBatchError, pageBatches } from './render.js';
import { describeViews, imageFileViews, reasonOf } from './views.js';
import { ensurePageGeometry, ensurePageWords, ocrPageWords, findPhrase, phraseOf, normalizedBox, regionFor } from './wordboxes.js';
import { statusPayload } from './status.js';
import { authorDocument } from './author.js';
import { artifactDir, readManifest, lookupPathIndex, cachedShardPages, readShardFile } from './cache.js';
import { buildParseIndex, tableBody } from './parse-index.js';
import {
  parsePageRange, serializePages, truncateToBytes,
  DocError, sha256File, sha256Bytes, appendLog, checkCancelled,
} from './util.js';
import { gateFlashPage, GATE } from './gate.js';
import { staticModelCaps, visionOf } from './modelcaps.js';
import { locateQuote, excerpt, revisionViews } from './cite.js';
import { OFFICE_FORMATS, libreOffice, officeToPdf, pdfPageCount } from './convert.js';
import {
  coveredPages, imageContent, prepareImageFile, prepareImageBuffer, needsPreparation, encodingNote, extOfImageMime, pageImageEvidence,
  AUTO_MAX_IMAGES, AUTO_MAX_IMAGE_BYTES,
} from './visual.js';
import { DocSession } from './session.js';
import { ensurePdfMeta, ensurePdfPages, cachedPageSet, readPageRecords } from './pdfstore.js';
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
  'SANDBOX_UNAVAILABLE', 'INVALID_TIER', 'INVALID_RANGE', 'UNSAFE_CONTAINER',
  'REMOTE_UNAVAILABLE', 'QUALITY_PENDING',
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
    ...(err?.extra?.remote_code ? { remote_code: err.extra.remote_code } : {}),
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

/** What an encrypted PDF that opens without a password allows, said once so the caller honours it in what it writes. */
function encryptionNote(enc) {
  const denied = Object.entries(enc.permissions ?? {}).filter(([, ok]) => !ok).map(([k]) => k);
  return `encrypted${enc.algorithm ? ` (${enc.algorithm})` : ''} with no open password: read normally; the owner restricts ${denied.length ? denied.join(', ') : 'nothing'} — keep to that in any copy or edit you make`;
}

/** detectFormat on an opened document, or null when the content has no document signature. */
async function sniffOpened(o) {
  const head = Buffer.alloc(Math.min(256 * 1024, o.st.size));
  await o.fd.read({ buffer: head, offset: 0, length: head.length, position: 0 });
  try {
    return detectFormat(head, o.filename, await probeContainer(o.fd, o.st.size, head));
  } catch (err) {
    if (err?.code === 'UNSUPPORTED_FORMAT' && /no recognized signature/.test(err.message)) return null;
    throw err;
  }
}

// The bytes a tool reads: a converted copy for a format no reader takes (normalize.js), else the user's file
const contentPathOf = (prepared) => prepared.contentPath ?? prepared.realpath;

async function openAndDetect(requested, locationDir) {
  const prepared = await openDocument(requested, { locationDir });
  const { fd, st } = prepared;
  try {
    const headSize = Math.min(256 * 1024, st.size);
    const head = Buffer.allocUnsafe(headSize);
    const r1 = await fd.read({ buffer: head, offset: 0, length: headSize, position: 0 });
    const headBuf = head.subarray(0, r1.bytesRead);
    // ZIP and OLE2 are read from their own directories, wherever those lie in the file (container.js)
    const probe = await probeContainer(fd, st.size, headBuf);
    const detected = detectFormat(headBuf, prepared.filename, probe);
    // A transparent image is flattened onto white first: OCR reads dark text on a transparent background as nothing
    const format = detected.alpha && !detected.normalize ? { ...detected, normalize: { engine: 'image', to: 'png' }, ext: 'png', mineruExt: 'png', sourceExt: detected.ext } : detected;
    if (!format.normalize) return { ...prepared, format };
    const norm = await normalizeDocument(prepared, { ...format, sourceExt: format.sourceExt ?? (path.extname(prepared.filename).slice(1).toLowerCase() || format.source) });
    await fd.close().catch(() => {});
    const { normalize, ...canonical } = format;
    return {
      ...prepared, fd: norm.fd, st: norm.st, contentPath: norm.path,
      format: { ...canonical, normalized: { from: format.source, to: normalize.to, engine: norm.engine, source_sha256: norm.sourceSha256, cached: norm.cached } },
    };
  } catch (err) {
    // an unsupported file (.md: UNSUPPORTED_FORMAT) left this FileHandle to
    // the garbage collector, which the host treats as an uncaught error
    // (live 2026-10-23T20:59:17Z: "A FileHandle object was closed during
    // garbage collection")
    await fd.close().catch(() => {});
    throw err;
  }
}

// One DocSession per tool call: identity from the path index, staging only
// when a sandboxed run needs the bytes, scratch released on every exit path.
async function withDoc(input, deps, report, fn, host = null) {
  const prepared = await openAndDetect(input.path, deps.locationDir);
  const session = new DocSession(prepared, { progress: report, signal: host?.signal });
  session.hostContext=host;session.visualReviewer=deps.visualReviewer;
  session.hostSessionID = typeof host?.sessionID === 'string' ? host.sessionID : null;
  try {
    const result=await fn(prepared,session);
    if(prepared.format.normalized && result && typeof result==='object') {
      const normalization={...prepared.format.normalized,original_path:prepared.realpath};
      return {...result,metadata:{...result.metadata,normalization,
        ...(result.metadata?.document ? {document:{...result.metadata.document,original_source_sha256:normalization.source_sha256,normalization}} : {})}};
    }
    return result;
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
      const body = blk.type === 'table' ? tableBody(blk) : (blk.text ?? '');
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
      const body = blk.type === 'table' ? tableBody(blk) : (blk.text ?? '');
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
  const cacheKey = res.cache?.full?.key ?? res.cache?.basic?.key ?? res.cache?.flash?.key ?? null;
  return {
    schema: 1,
    document_id: `doc:${res.source_sha256.slice(0, 16)}`,
    sha256: res.source_sha256,
    source_sha256:res.source_sha256, job_id:res.job,
    status:res.pending_pages?.length ? 'PARTIAL' : 'DONE',
    model_versions:res.model_versions ?? {},gpu_execution:res.gpu_execution ?? null, remote_job_ids:res.remote_job_ids ?? [],
    receipt_id:null, receipt_binding:'Core tool receipt is attached by the host; no receipt id is fabricated by this plugin',
    format: res.format,
    parser: ['pdf','image'].includes(res.format) ? 'opencode-rag' : 'deterministic-office',
    quality_profile:res.quality_profile ?? null,compute_device:res.compute_device ?? (res.tier_requested === 'image' ? 'local_render' : 'local_deterministic'),parser_pipeline:res.parser_pipeline ?? null,remote_job_id:res.remote_job_id ?? null,
    parser_version:res.parser_pipeline ?? 'deterministic-office-v1',
    config_hash: await getConfigHash(),
    model_bundle_hash: await getModelBundleHash(),
    tier_requested: res.tier_requested,
    pages_by_tier: res.pages_by_tier,
    fallback: res.fallback,
    range: range ?? 'all',
    locators: locators.slice(0, 64),
    cache: { key: cacheKey, hit: res.cache?.full?.hit ?? res.cache?.basic?.hit ?? res.cache?.flash?.hit ?? false },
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
  const o = await openRealpath(contentPathOf(prepared));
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
  const o = await openRealpath(contentPathOf(prepared));
  return officeStructure({ fd: o.fd, st: o.st, ext: prepared.format.ext, format, signal });
}

async function verifyRefresh(prepared) {
  const sha256 = await sha256File(contentPathOf(prepared));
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
  // Budgeted reads must fit the whole machine block as well as the prose. Compact JSON keeps all source and
  // continuation fields without charging the model for indentation.
  const json = '```json\n' + JSON.stringify(machine, null, budget ? 0 : 2) + '\n```';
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

// What the host takes from a result's metadata rather than its text: the views shown, for Core's perception journal
// (views.js), and why the call ran, for Trace (which reads the same from input.reason).
const viewMetadata = (stated, reason) => ({ ...(stated ? { image_views: stated } : {}), ...(reason ? { why: { intent: reason } } : {}) });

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

const NO_IMAGE_NOTE = 'The current model cannot see these images. OCR/text only extracts or locates content and cannot issue final visual acceptance. Visual acceptance stays NOT_PROVEN until an image-capable main model reads these pages itself (document_read view:"image"); say so and list the pages not looked at. A text review or a returned attachment is not visual signoff.';

function validateTier(tier) {
  if (!['auto', 'flash', 'basic', 'full'].includes(tier)) {
    throw new DocError('INVALID_TIER', `tier must be auto|flash|basic (got ${tier}); standard/advanced/VLM are intentionally disabled`);
  }
  return 'full';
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
    && (missingLayout === 0 || (await estimateMs('basic', missingLayout)) <= deadline - Date.now());
  let res = null;
  let index;
  let tierOf;
  if (fits) {
    try { res=await runRoute(prepared,session,{tier:'full',rangeSpec:'all',deadline},report,deps.route); }
    catch(error) { if(error.code!=='QUALITY_PENDING') throw error; warnings.push('Complete V100 parsing is pending; only explicitly labelled auxiliary metadata is available.'); }
  }
  if(res) {
    for(const w of res.warnings) warnings.push(w);
    index=res.index;tierOf=pageTierOf(res);
  } else {
    const cached=await pdfCachedView({sha256:sha,pageCount:N,title:meta.title});
    index=cached.index;tierOf=cached.tierOf;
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
      encryption: meta.encryption ?? null,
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
    meta.encryption ? `- ${encryptionNote(meta.encryption)}` : null,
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
function pageLayoutAdvice(layout) {
  if (!layout) return null;
  const pages = (layout.pages ?? []).map(p => `page ${p.page}: bottom blank ${(100*p.bottomBlankFraction).toFixed(1)}%, largest empty rectangle ${(100*p.largestBlankBodyFraction).toFixed(1)}% of body at normalized ${JSON.stringify(p.largestBlankRectangle)}${p.reasons?.length ? ' — '+p.reasons.join(', ') : ''}`);
  return `- Page-layout pixel advisory (${layout.status}; visual review NOT_PERFORMED): ${pages.join('; ') || layout.reason || 'unavailable'}. Inspect every requested overview and its fine detail separately. For compact/full-page output, compare remaining space with the user's requirement; explain or fix large gaps. Intentional whitespace is allowed. These measurements do not certify typography or readability.`;
}

async function readImage(prepared, session, input, report, caps) {
  const meta = await ensurePdfMeta(session);
  const N = meta.page_count;
  const sha = await session.sha256();
  const doc16 = sha.slice(0, 16);
  const pages = input.range
    ? parsePageRange(input.range, N).pages
    : Array.from({ length: Math.min(AUTO_MAX_IMAGES, N) }, (_, i) => i + 1);
  if (pages.length > RENDER_MAX_PAGES) throw pageBatchError(pages, RENDER_MAX_PAGES, 'view=image');
  report(`rendering pages ${serializePages(pages)} (sandbox pdftoppm)`);
  const limits = imageLimits(caps.vision);
  const rendered = await renderPdfPages({ st: prepared.st, sha16: doc16, pages, session, pageSizePt: meta.page_size_pt,
    dpi: input.dpi, image_format: input.image_format, region: input.region, limits });
  const preview = await appendDetails(rendered.images, prepared, session, input, meta, limits);
  const sent = preview.attached;
  const reason = reasonOf(input);
  const seen = await describeViews(session, meta, sent, sha, reason, limits);
  // Reuse the existing pixel advisory even when a PDF was compiled through
  // shell rather than document_author. Crops never stand in for page layout.
  const layoutCheck = input.layout_check === true || (input.layout_check !== false && !input.region && pages.length <= 4);
  const layout = layoutCheck ? await pixelAdvisory((await session.stage()).staged, N, pages) : null;
  if (layout?.stagedPdfSHA256 && layout.stagedPdfSHA256 !== sha) throw new DocError('UNREADABLE', 'layout advisory source hash differs from the rendered PDF');
  const warnings = [...session.warnings];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`, source_sha256: sha,
    page_count: N,
    pages,
    images: sent.map((im) => ({
      ...pageImageEvidence(im, sha, prepared.realpath), path: im.path,
    })),
    images_attached: sent.map((im) => im.page),
    ...(reason ? { reason } : {}),
    views: seen.views,
    visual_requests_pending: preview.pending,
    attachment_budget_bytes: PREVIEW_BYTES,
    image_limits: limitsMachine(limits),
    layout_advisory: layout,
    model_supports_image: caps.supportsImage,
    next: null,
    warnings,
    job: session.jobId,
  };
  const md = [
    `### document_read — ${prepared.filename} (view: image)`,
    '',
    `- requested pages ${serializePages(pages)} of ${N}; attached coverage is listed below (${limitsLine(limits)}); locators: ${pages.slice(0, 8).map((pg) => pageLocator(doc16, 'text', pg)).join(' · ')}${pages.length > 8 ? ' · …' : ''}`,
    ...sent.map((im) => `- page ${im.page}${im.region ? " detail " + JSON.stringify(im.region) : " overview"}: ${im.width}×${im.height} @ ${im.dpi} dpi, ${Math.round(im.bytes / 1024)} KiB`),
    ...seen.lines,
    input.region ? `- Only region ${JSON.stringify(input.region)} of the displayed page is attached. This is not full-page visual coverage.` : `- Whole-page images are overviews (≤${limits.overviewSide} px); a region is drawn up to ${limits.maxSide} px, so small handwriting and subscripts may require a crop.`,
    pageLayoutAdvice(layout),
    rendered.images.some(im => im.dpi < im.requested_dpi) ? '- Requested DPI was reduced to fit the pixel cap. Use a smaller region for finer detail.' : null,
    preview.pending.length ? '- More requested pixels remain: call the exact requests in visual_requests_pending; they have NOT been visually covered.' : null,
    '- Attachment evidence proves emitted pixels, not provider receipt or correct visual interpretation. Raising DPI cannot recover detail absent from the source raster.',
    ...warnings.map((w) => `- warning: ${w}`),
  ].filter(Boolean).join('\n');
  const attachments = await imageContent(sent.map((im) => ({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} page ${im.page}${im.region ? " detail " + JSON.stringify(im.region) : " overview"}${path.extname(im.path)}` })));
  const document = await buildMetadataDocument(
    { source_sha256: sha, format: 'pdf', tier_requested: 'image', pages_by_tier: null, fallback: null, cache: {}, job: session.jobId },
    { range: input.range ?? serializePages(pages) },
  );
  document.images_attached = machine.images_attached;
  document.image_evidence = machine.images;
  document.model_supports_image = caps.supportsImage;
  const visualReview = caps.supportsImage !== true ? await reviewDocument({prepared,session,pages,regions:input.regions ?? (input.region ? [{page:pages[0],region:input.region}]:[]),intent:input.reason ?? ''}) : null;
  machine.visual_review=visualReview;
  document.visual_review=visualReview;
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, { document, ...viewMetadata(seen.stated, reason) }, attachments);
}

// Office documents: LibreOffice (sandboxed, cached) -> PDF -> page images.
// `render`: {dpi?, image_format?, region?, limits} for renderPdfPages, as for a PDF's pages
async function renderOfficePages(realpath, ext, pages, signal, render = {}) {
  const o = await openRealpath(realpath);
  const conv = await officeToPdf({ fd: o.fd, ext, signal });
  const total = await pdfPageCount(conv.pdfPath, signal);
  let want;
  if (pages === 'first') want = Array.from({ length: Math.min(RENDER_MAX_PAGES, total ?? 1) }, (_, i) => i + 1);
  else if (typeof pages === 'string') want = parsePageRange(pages, total ?? 1).pages;
  else want = pages;
  if (want.length > RENDER_MAX_PAGES) throw pageBatchError(want, RENDER_MAX_PAGES, 'view=image');
  const bad = want.filter((pg) => total != null && pg > total);
  if (bad.length) throw new DocError('INVALID_RANGE', `page(s) ${bad.join(',')} beyond the rendered document (${total} page(s))`);
  const p = await openRealpath(conv.pdfPath);
  const rendered = await renderPdfPages({ fd: p.fd, st: p.st, realpath: conv.pdfPath, sha16: `${conv.sha256.slice(0, 16)}o`, pages: want, signal, ...render });
  return { ...conv, total, rendered };
}

async function readOfficeImage(prepared, input, report, caps, signal) {
  try { await prepared.fd.close(); } catch { /* reopened below */ }
  const lo = await libreOffice({ signal });
  if (!lo.available) throw new DocError('OFFICE_RENDER_UNAVAILABLE', 'page images of Office documents need LibreOffice (headless), which is not installed; use view:"text"');
  const pages = input.range ? String(input.range) : 'first';
  const limits = imageLimits(caps.vision);
  report(`LibreOffice → PDF → page images (sandbox)`);
  // the converted PDF's pages take the same precision options and the same per-call image budget as a PDF's own
  const r = await renderOfficePages(contentPathOf(prepared), prepared.format.ext, pages, signal, {
    dpi: input.dpi, image_format: input.image_format, region: input.region ?? null, limits,
  });
  const doc16 = r.sha256.slice(0, 16);
  const unit = prepared.format.format === 'pptx' || prepared.format.format === 'odp' || prepared.format.format === 'ppt' ? 'slide' : 'page';
  const { attached: sent, pending } = previewSelection(r.rendered.images, prepared.realpath);
  const warnings = [];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`, sha256: r.sha256, format: prepared.format.format,
    rendered_via: `LibreOffice ${r.version} (PDF export)`, rendered_pages_total: r.total,
    pages: r.rendered.images.map((im) => im.page),
    images: sent.map((im) => ({ ...pageImageEvidence(im, r.sha256, prepared.realpath), path: im.path })),
    images_attached: sent.map((im) => im.page),
    visual_requests_pending: pending,
    attachment_budget_bytes: PREVIEW_BYTES,
    image_limits: limitsMachine(limits),
    model_supports_image: caps.supportsImage,
    warnings,
  };
  const md = [
    `### document_read — ${prepared.filename} (view: image)`,
    '',
    `- ${unit}s ${machine.images_attached.join(',') || 'none'} of ${r.total ?? '?'} attached as images (rendered by LibreOffice ${r.version}; layout may differ slightly from Microsoft Office; ${limitsLine(limits)})`,
    ...sent.map((im) => `- ${unit} ${im.page}${im.region ? ` detail ${JSON.stringify(im.region)}` : ''}: ${im.width}×${im.height} @ ${im.dpi} dpi${im.dpi < im.requested_dpi ? ` (requested ${im.requested_dpi}, lowered by the ${im.side_cap} px cap)` : ''}, ${Math.round(im.bytes / 1024)} KiB`),
    input.region ? `- Only region ${JSON.stringify(input.region)} of the ${unit} is attached. This is not full-${unit} visual coverage.` : null,
    pending.length ? `- ${unit}s ${pending.map((q) => q.range).join(',')} did not fit this call's ${Math.round(PREVIEW_BYTES / 1048576 * 10) / 10} MiB image budget and are NOT attached: call the exact requests in visual_requests_pending.` : null,
    ...warnings.map((w) => `- warning: ${w}`),
  ].filter(Boolean).join('\n');
  const attachments = await imageContent(sent.map((im) => ({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} ${unit} ${im.page}${im.region ? ' detail' : ''}${path.extname(im.path)}` })));
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, {
    document: {
      schema: 1, document_id: `doc:${doc16}`, sha256: r.sha256, format: prepared.format.format, op: 'view',
      rendered_via: `libreoffice-${r.version}`, images_attached: machine.images_attached, image_evidence: machine.images, model_supports_image: caps.supportsImage,
    },
  }, attachments);
}

// Standalone image files for a vision-capable model: the image itself, no OCR, within the model's limits: the whole
// picture within its overview side, or `region` cut from its own pixels up to its maxSide. Text-only models keep the
// OCR path (view=text).
async function readImageFile(prepared, input, report, caps, session) {
  const limits = imageLimits(caps.vision);
  const region = renderOptions({ region: input.region ?? null }).region;
  report(`preparing image (sandbox; ${region ? `region ${JSON.stringify(region)}, ≤${limits.maxSide}` : `≤${limits.overviewSide}`} px per side, ≤${Math.round((limits.maxBytes / 1048576) * 100) / 100} MiB)`);
  const staged=await session.stage();
  const fd=await fsp.open(staged.staged,'r');
  const img=await prepareImageFile({fd,ext:prepared.format.ext,limits,region});
  const doc16 = img.sha256.slice(0, 16);
  const warnings = [];
  if (caps.supportsImage === false) warnings.push(NO_IMAGE_NOTE);
  const reduced = (img.reduced ?? []).length > 0;
  const machine = {
    ok: true, tool: 'document_read', view: 'image',
    document_id: `doc:${doc16}`,
    sha256: img.sha256,
    format: 'image',
    image: {
      src_format: img.src_format ?? null, src_width: img.src_w ?? null, src_height: img.src_h ?? null, width: img.w ?? null, height: img.h ?? null,
      ...(region ? { region, region_px: img.region_px, coordinate_space: 'display_oriented_source_pixels' } : {}),
      mime: img.mime, encoding: img.format ?? null, quality: img.quality ?? null, subsampling: img.subsampling ?? null,
      reduced_by: img.reduced ?? [], bytes: img.bytes, sha256: img.image_sha256, path: img.path, cached: img.cached,
    },
    image_limits: limitsMachine(limits),
    images_attached: [1],
    model_supports_image: caps.supportsImage,
    ocr: `document_read { path: "${input.path}", view: "text" } runs OCR (basic tier) for the text`,
    ...(reasonOf(input) ? { reason: reasonOf(input) } : {}),
    warnings,
  };
  const box = img.region_px;
  const md = [
    `### document_read — ${prepared.filename} (image)`,
    '',
    `- doc:${doc16} · ${img.src_format ?? 'image'} ${img.src_w ?? '?'}×${img.src_h ?? '?'}${box ? ` · region ${JSON.stringify(region)} = pixels ${box[0]},${box[1]} to ${box[2]},${box[3]} (${box[2] - box[0]}×${box[3] - box[1]})` : ''}${img.w && (img.w !== (box ? box[2] - box[0] : img.src_w)) ? ` → ${img.w}×${img.h}` : ''} · attached as ${img.mime} (${encodingNote(img, limits)})`,
    reduced && !region ? `- shown smaller than the picture (${limitsLine(limits)}): document_read { path: "${input.path}", view: "image", region: [left, top, right, bottom] } shows part of it from its own pixels, up to ${limits.maxSide} px per side` : null,
    region ? `- Only region ${JSON.stringify(region)} of the picture is attached; this is not the whole picture.` : null,
    `- OCR text: ${machine.ocr}`,
    ...warnings.map((w) => `- warning: ${w}`),
  ].filter(Boolean).join('\n');
  const attachments = await imageContent([{ path: img.path, sha256: img.image_sha256, mime: img.mime, name: prepared.filename }]);
  const visualReview=caps.supportsImage !== true ? await reviewDocument({prepared,session,pages:[1],intent:input.reason ?? ''}) : null;
  machine.visual_review=visualReview;
  return toolResult(`document_read — ${prepared.filename} (image)`, md, machine, {
    document: {
      schema: 1, document_id: `doc:${doc16}`, sha256: img.sha256, format: 'image', op: 'view',
      images_attached: [1], model_supports_image: caps.supportsImage, image_sha256: img.image_sha256,
    },
    ...viewMetadata(imageFileViews(img), reasonOf(input)),
  }, attachments);
}

const PREVIEW_BYTES = 7_864_320; // <=10 MiB base64 image payload per call
// the calling model's image limits (render.js imageLimits) as the machine block states them
const limitsMachine = (l) => ({ overview_side: l.overviewSide, max_side: l.maxSide, max_pixels: l.maxPixels, max_image_bytes: l.maxBytes, declared_by_model: l.declared });
function validateDetails(details) {
  if (details === undefined) return;
  if (!Array.isArray(details) || details.length < 1 || details.length > 4) throw new DocError('INVALID_RANGE', 'regions must contain 1..4 page/region requests');
  for (const d of details) {
    if (!d || !Number.isInteger(d.page) || d.page < 1 || !Array.isArray(d.region) || d.region.length !== 4 || !d.region.every(Number.isFinite) || d.region[0] < 0 || d.region[1] < 0 || d.region[2] > 1 || d.region[3] > 1 || d.region[0] >= d.region[2] || d.region[1] >= d.region[3] || (d.dpi !== undefined && (!Number.isInteger(d.dpi) || d.dpi < 72 || d.dpi > 600))) throw new DocError('INVALID_RANGE', 'invalid detail page/region/DPI; region is [left,top,right,bottom] of the page as you see it, 0-1000 (or fractions 0-1), DPI 72..600');
  }
}
async function appendDetails(overviews, prepared, session, input, meta, limits) {
  const images = [...overviews];
  const allowed = input.range ? new Set(parsePageRange(input.range, meta.page_count).pages) : null;
  for (const d of input.regions ?? []) {
    if (d.page > meta.page_count || (allowed && !allowed.has(d.page))) throw new DocError('INVALID_RANGE', 'detail page must exist and belong to the requested range');
    const rendered = await renderPdfPages({st:prepared.st,sha16:meta.sha256.slice(0,16),pages:[d.page],session,pageSizePt:meta.page_size_pt,dpi:d.dpi ?? 300,image_format:'png',region:d.region,limits});
    images.push(...rendered.images);
  }
  return previewSelection(images, prepared.realpath);
}
export function previewSelection(images, sourcePath) {
  const attached = [], pending = [];let left = PREVIEW_BYTES;
  for (const im of images) {
    if (im.bytes <= left) {attached.push(im);left -= im.bytes;}
    else pending.push({path:sourcePath,view:'image',range:String(im.page),dpi:im.requested_dpi,image_format:im.image_format,...(im.region ? {region:im.region} : {})});
  }
  return {attached,pending};
}

async function execRead(asked, host, deps) {
  const input = { ...asked, ...(asked.region ? { region: regionOf(asked.region) } : {}), ...(Array.isArray(asked.regions) ? { regions: asked.regions.map((d) => (d?.region ? { ...d, region: regionOf(d.region) } : d)) } : {}) };
  const report = progressFor(host);
  const view = input.view ?? 'auto';
  if (input.quality !== undefined && input.quality !== 'full') throw new DocError('INVALID_TIER', 'quality must be full');
  if (!['auto', 'text', 'image', 'both'].includes(view)) throw new DocError('INVALID_RANGE', `unknown view: ${input.view} (auto|text|image|both)`);
  const precision = input.dpi !== undefined || input.image_format !== undefined || input.region !== undefined || input.regions !== undefined;
  if (precision && !['image', 'both'].includes(view)) throw new DocError('INVALID_RANGE', 'precision options require view="image" or view="both" on a PDF');
  if (input.region !== undefined && (view !== 'image' || input.regions !== undefined)) throw new DocError('INVALID_RANGE', 'single region requires view=image; use regions for overview + details');
  validateDetails(input.regions);
  return withDoc(input, deps, report, async (prepared, session) => {
    if (precision && prepared.format.format === 'image') {
      // a picture has its own pixels: no DPI to choose; region cuts from them
      if (input.dpi !== undefined || input.image_format !== undefined || input.regions !== undefined) {
        throw new DocError('INVALID_RANGE', 'an image file takes region only (view:"image", fractions of the displayed picture); dpi, image_format and regions apply to PDF pages');
      }
    } else if (precision && OFFICE_FORMATS.has(prepared.format.format)) {
      // Office pages are the pages of their LibreOffice PDF: the same dpi, image_format and region, one call at a time
      if (view !== 'image' || input.regions !== undefined) {
        throw new DocError('INVALID_RANGE', 'Office pages take dpi, image_format and region with view:"image" (one page and one region per call); regions, the overview-plus-details form, is PDF-only');
      }
    } else if (precision && prepared.format.format !== 'pdf') throw new DocError('INVALID_RANGE', 'precision options support PDF and Office pages and region on image files');
    // Attachment hooks carry the model of this request before tool execution.
    const sessionCaps = deps.callCaps;
    const caps = view === 'text' ? { ...sessionCaps, supportsImage: null, source: 'view=text' } : sessionCaps;
    const budget = await budgetFor(sessionCaps);
    if (prepared.format.format === 'notebook') return readNotebook(prepared, input, caps, view, budget);
    const isImageFile = prepared.format.format === 'image';
    if (isImageFile && view === 'image') {
      return readImageFile(prepared, input, report, caps, session);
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
  // image outputs over the model's limits are shown smaller (visual.js), never left out for their size; at most
  // AUTO_MAX_IMAGES per call, within the per-call image budget
  const limits = imageLimits(caps.vision);
  const attach = [];
  let left = PREVIEW_BYTES;
  let stopped = null; // why the outputs after the last one attached were not
  for (const im of view !== 'text' && caps.supportsImage === true ? inView.filter((x) => x.attachable) : []) {
    if (attach.length >= AUTO_MAX_IMAGES) { stopped = 'per-call image cap'; break; }
    let shown = { ...im, prepared: null };
    if (needsPreparation(im, limits)) {
      let p;
      try { p = await prepareImageBuffer({ buf: Buffer.from(im.data, 'base64'), ext: extOfImageMime(im.mime), limits }); } catch (e) {
        if (e?.code === 'CANCELLED') throw e;
        im.why = `could not be prepared for the model: ${String(e?.message ?? e).slice(0, 160)}`;
        continue;
      }
      const buf = await fsp.readFile(p.path);
      if (sha256Bytes(buf) !== p.image_sha256) throw new DocError('UNREADABLE', 'prepared notebook image changed before attachment; read the cell again');
      shown = { ...im, mime: p.mime, data: buf.toString('base64'), width: p.w, height: p.h, bytes: buf.length, prepared: p };
    }
    if (shown.bytes > left) { stopped = 'per-call image budget'; break; }
    left -= shown.bytes;
    attach.push(shown);
  }
  const attachments = attach.map((im) => ({ type: 'file', uri: `data:${im.mime};base64,${im.data}`, mime: im.mime, name: `${prepared.filename} cell ${im.cell} output ${im.n}` }));
  const pendingImages = inView.filter((im) => !attach.some((a) => a.cell === im.cell && a.n === im.n));
  const warnings = [];
  if (caps.supportsImage === false && inView.length) warnings.push(NO_IMAGE_NOTE);
  const machine = {
    ok: true, tool: 'document_read', format: 'notebook', language,
    document_id: `doc:${doc16}`, sha256, cells, pages,
    truncated: proj.truncated, next: proj.next, bytes: proj.bytes, blocks: proj.blocks,
    images_attached: attach.map((im) => ({
      cell: im.cell, output: im.n, mime: im.mime, width: im.width, height: im.height, bytes: im.bytes,
      ...(im.prepared ? { prepared: { source_width: im.prepared.src_w, source_height: im.prepared.src_h, encoding: im.prepared.format, quality: im.prepared.quality, subsampling: im.prepared.subsampling, reduced_by: im.prepared.reduced ?? [] } } : {}),
    })),
    image_limits: limitsMachine(limits),
    images_not_attached: pendingImages.map((im) => ({ cell: im.cell, output: im.n, reason: im.why ?? (caps.supportsImage === true ? stopped ?? 'per-call image cap' : 'model image support') })),
    model_supports_image: caps.supportsImage,
    warnings,
  };
  const md = [
    `### document_read — ${prepared.filename} (notebook)`,
    '',
    `- doc:${doc16} · ${cells} cells · ${language} · cells this call: ${serializePages(pages)} · ${proj.tokens} tokens (${budget.tokenizer})`,
    proj.next ? `- more: document_read { path, ${input.range ? `range: "${input.range}", ` : ''}cursor: "${proj.next}" }` : null,
    attach.length ? `- image outputs attached: ${attach.map((im) => `cell ${im.cell}#${im.n}${im.prepared ? ` (${im.prepared.src_w}×${im.prepared.src_h} shown at ${im.width}×${im.height}, ${encodingNote(im.prepared, limits)})` : ''}`).join(', ')}` : null,
    pendingImages.length ? `- image outputs not attached: ${pendingImages.map((im) => `cell ${im.cell}#${im.n}${im.why ? ` (${im.why})` : ''}`).join(', ')}${stopped ? ` (${stopped})` : ''}${caps.supportsImage === true ? ` — document_read { path, range: "<cell>" } attaches a cell's outputs` : ''}` : null,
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
  const reason = reasonOf(input);
  const warnings = [];
  const limits = imageLimits(caps.vision);
  const shaEarly = isPdf ? (await ensurePdfMeta(session)).sha256 : await session.sha256();
  const dedupKey = requestKey({
    tool: 'document_read', sha: shaEarly, view, range: input.range ?? null, query: input.query ?? null,
    locator: input.locator ?? null, cursor: input.cursor ?? null, tier, limit, export: input.export === true,
    max_tokens: budget.maxTokens, tokenizer: budget.tokenizer, supports_image: caps.supportsImage,
    image_limits: [limits.overviewSide, limits.maxSide, limits.maxPixels, limits.maxBytes],
    dpi: input.dpi, image_format: input.image_format, region: input.region ?? null, regions: input.regions, layout_check: input.layout_check,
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
  const visualReview = (deps.callCaps?.supportsImage ?? caps.supportsImage) !== true && ["pdf","image"].includes(prepared.format.format)
    ? await reviewDocument({prepared,session,pages,regions:input.regions ?? [],layout:res.middle?.pages ?? [],intent:input.reason ?? input.query ?? ""}) : null;
  let imagePreview=null;
  let imagePreviewError=null;
  if(res.format==='image' && caps.supportsImage===true && view!=='text') {
    const staged=await session.stage(), fd=await fsp.open(staged.staged,'r');
    try { imagePreview=await prepareImageFile({fd,ext:prepared.format.ext,limits}); }
    catch(error) { if(!String(error.message).includes('IMAGE_BUDGET_EXCEEDED')) throw error; imagePreviewError=error.message; }
  }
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

  // --- view=both: text + an image of every covered page ----------------------
  // (view=auto is text only: the text layer, OCR where a page has none; the
  // model asks for page pixels itself with view=image or view=both)
  let attachments = [];
  const attached = [];
  let visualPending = [];
  let detailPending = [];
  const shown = [];
  if (view === 'both' && res.format === 'pdf' && docId16 === doc16) {
    const noText = [...(res.requires_visual_fallback ?? [])];
    const covered = firstBlockOnly ? pages.slice(0, 1) : coveredPages(pages, proj.locators, next, noText);
    const visualAll = covered.map((pg) => ({ page: pg, reason: 'page' }));
    if (visualAll.length) {
      const pick = visualAll.slice(0, RENDER_MAX_PAGES);
      report(`rendering ${pick.length} page image(s) for visual content`);
      const rendered = await renderPdfPages({
        st: prepared.st, sha16: doc16, pages: pick.map((v) => v.page), session, pageSizePt: meta?.page_size_pt ?? null,
        dpi: input.dpi, image_format: input.image_format, limits,
      });
      const preview = await appendDetails(rendered.images, prepared, session, input, meta, limits);
      detailPending = preview.pending;
      let imageBytes = PREVIEW_BYTES;
      const files = [];
      for (const im of preview.attached) {
        if (im.bytes > imageBytes) continue;
        imageBytes -= im.bytes;
        shown.push(im);
        const why = pick.find((v) => v.page === im.page)?.reason;
        attached.push({ ...pageImageEvidence(im, shaEarly, prepared.realpath), reason: im.region ? 'requested_detail' : why });
        files.push({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${prepared.filename} page ${im.page}${path.extname(im.path)}` });
      }
      attachments = await imageContent(files);
    }
    const done = new Set(attached.filter(a => a.coordinate_space !== 'rendered_region_pixels').map((a) => a.page));
    visualPending = visualAll.filter((v) => !done.has(v.page));
  } else if(res.format==='image' && imagePreview) {
    attachments=await imageContent([{path:imagePreview.path,sha256:imagePreview.image_sha256,mime:imagePreview.mime,name:prepared.filename}]);
    attached.push({page:1,reason:'image_overview',source_sha256:shaEarly,image_sha256:imagePreview.image_sha256,width:imagePreview.w,height:imagePreview.h,mime:imagePreview.mime});
  } else if (view === 'auto' && res.format === 'pptx') {
    // slides are visual by nature: attach the slides this response covered
    const covered = coveredPages(pages, proj.locators, next, []);
    const visualAll = covered.map((pg) => ({ page: pg, reason: 'slide' }));
    const lo = caps.supportsImage === true ? await libreOffice({ signal: session.signal }) : { available: false };
    if (visualAll.length && caps.supportsImage === true && lo.available) {
      const pick = visualAll.slice(0, AUTO_MAX_IMAGES);
      report(`rendering ${pick.length} slide image(s) (LibreOffice, sandbox)`);
      try {
        const r = await renderOfficePages(contentPathOf(prepared), prepared.format.ext, pick.map((v) => v.page), session.signal, { limits });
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

  const seen = shown.length && meta ? await describeViews(session, meta, shown, shaEarly, reason, limits) : { views: [], lines: [], stated: imagePreview ? imageFileViews(imagePreview) : null };
  if(imagePreviewError) warnings2.push(imagePreviewError);
  const tiersUsed = {};
  for (const pg of pages) { const t = tierOf(pg); tiersUsed[t] = [...(tiersUsed[t] ?? []), pg]; }
  const layoutPages = [...new Set(attached.filter(im => im.coordinate_space !== 'rendered_region_pixels').map(im => im.page))];
  const measureLayout = isPdf && layoutPages.length > 0 && input.layout_check !== false &&
    (input.layout_check === true || meta.page_count <= 4);
  const layout = measureLayout ? await pixelAdvisory((await session.stage()).staged, meta.page_count, layoutPages) : null;
  if (layout?.stagedPdfSHA256 && layout.stagedPdfSHA256 !== shaEarly) throw new DocError('UNREADABLE', 'layout advisory source differs from attached pages');
  const machine = {
    ok: true, tool: 'document_read',format:res.format,
    ...(imagePreview ? {image:{width:imagePreview.w,height:imagePreview.h,sha256:imagePreview.image_sha256,mime:imagePreview.mime}} : {}),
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
    ...(reason ? { reason } : {}),
    ...(seen.views.length ? { views: seen.views } : {}),
    visual_review: visualReview,
    native_text_evidence: nativeTextEvidence(res.middle?.pages, pages, Math.min(2048, Math.floor(textBudget / 4))),
    native_text_conflict_pages:res.middle?.pages?.filter(p=>p.text_sources_differ===true).map(p=>p.page_idx+1) ?? [],
    quality_profile:res.quality_profile ?? null, engine:res.engine ?? null, compute_device:res.compute_device ?? null, parser_pipeline:res.parser_pipeline ?? null, remote_job_id:res.remote_job_id ?? null,
    layout_advisory: layout,
    visual_pages_pending: visualPending,
    visual_requests_pending: detailPending,
    attachment_budget_bytes: PREVIEW_BYTES,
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
      ? `- sources: ${Object.entries(tiersUsed).map(([t, pgs]) => `${t} pages ${serializePages(pgs)} (${t === 'text' ? 'original Poppler text layer; may be hidden or stale' : ['basic','full'].includes(t) ? 'V100 OCR/layout interpretation, not the original text layer' : 'deterministic Office extraction'})`).join(' · ')}. The selected tier can differ from the original PDF text layer; check pixels for visible facts.`
      : null,
    res.pages_needing_ocr?.length ? `- pages_needing_ocr: ${serializePages(res.pages_needing_ocr)}` : null,
    res.requires_visual_fallback?.length
      ? `- requires_visual_fallback: ${serializePages(res.requires_visual_fallback)} (OCR is not visual verification; inspect pixel review or use view=image)`
      : null,
    firstBlockOnly
      ? `- **first block only**: the document is longer than one read (${budget.maxTokens}-token budget); pass a range, a query (section title), or the cursor below to continue — or export:true to save its full text to a file`
      : null,
    next && !firstBlockOnly ? `- more: document_read { path, ${input.range ? `range: "${input.range}", ` : input.query ? `query: "${input.query}", ` : ''}cursor: "${next}" }` : null,
    attached.length
      ? `- page images attached: ${attached.map((a) => `p${a.page}${a.reason === 'page' ? '' : ` (${a.reason})`}`).join(', ')}`
      : null,
    imagePreview
      ? `- picture attached: ${imagePreview.src_w}×${imagePreview.src_h}${imagePreview.w !== imagePreview.src_w ? ` → ${imagePreview.w}×${imagePreview.h}` : ''} as ${imagePreview.mime} (${encodingNote(imagePreview, limits)})${(imagePreview.reduced ?? []).length ? `; document_read { path, view: "image", region: [left, top, right, bottom] } shows part of it from its own pixels, up to ${limits.maxSide} px` : ''}`
      : null,
    !attached.length && isPdf && caps.supportsImage !== false && view === 'auto'
      ? '- text only (view auto): no page images were sent; to look at a page ask for its pixels: document_read { path, range: "<page>", view: "image", image_format: "png", dpi: <dpi> }'
      : null,
    attached.length || visualPending.length
      ? '- extracted/OCR text helps locate content; visual conclusions require the attached page images. Unattached pages have not been visually checked.'
      : null,
    seen.lines.length ? seen.lines : null,
    pageLayoutAdvice(layout),
    detailPending.length ? '- Requested page/detail pixels remain unattached; execute visual_requests_pending requests. Text/OCR cannot close this visual gap.' : null,
    visualPending.length && caps.supportsImage === true
      ? `- more pages with visual content: ${serializePages(visualPending.map((v) => v.page))} — document_read { path, view: "image", range: "<≤${RENDER_MAX_PAGES} pages>" }`
      : null,
    visualPending.length && caps.supportsImage !== true
      ? `- pages not sent as images: ${serializePages(visualPending.map((v) => v.page))}; ${caps.supportsImage === false ? 'this model cannot take images — text/OCR only' : 'model image support unknown — pass view:"image" to get page images'}`
      : null,
    spill ? spillNotice(spill, { reason: input.export === true && !truncated ? 'Export requested' : 'The requested pages do not fit in one result' }) : null,
    spillWarning ? `- warning: ${spillWarning}` : null,
    ...warnings2.map((w) => `- warning: ${w}`),
    '',
    proj.text || '(no text content in range)',
    outline ? ['', 'Outline (use a range, a query, or the next cursor for the body):', '', outline] : null,
  ].filter((l) => l !== null).flat().join('\n');
  const document = await buildMetadataDocument(res, {
    range: input.range ?? 'all', locators: proj.locators, next, truncated,
  });
  document.images_attached = attached.map((a) => a.page);
  if(imagePreview) document.image_sha256=imagePreview.image_sha256;
  document.image_evidence = attached;
  document.model_supports_image = caps.supportsImage;
  document.visual_review = visualReview;
  const result = toolResult(`document_read — ${prepared.filename}`, md, machine, { document, visual_review:visualReview, ...viewMetadata(seen.stated, reason) }, attachments, budget);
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

// A figure's layout box ([left, top, right, bottom] fractions of the page, parse-index.js) as the region that shows it,
// padded by FIGURE_PAD of the page on each side for a caption or axis label just outside the box; null when the parse
// gave no usable box (missing, in another unit, or empty).
const FIGURE_PAD = 0.015;
export function figureRegion(bbox) {
  if (!Array.isArray(bbox) || bbox.length !== 4 || !bbox.every(Number.isFinite)) return null;
  if (bbox.some((v) => v < -0.01 || v > 1.01)) return null;
  const [l, t, r, b] = bbox.map((v) => Math.min(1, Math.max(0, v)));
  if (r <= l || b <= t) return null;
  const r4 = (n) => Math.round(n * 1e4) / 1e4;
  return [r4(Math.max(0, l - FIGURE_PAD)), r4(Math.max(0, t - FIGURE_PAD)), r4(Math.min(1, r + FIGURE_PAD)), r4(Math.min(1, b + FIGURE_PAD))];
}

async function execExtract(input, host, deps) {
  const report = progressFor(host);
  const budget = await budgetFor(deps.callCaps);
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
        // the figure itself: its layout box, padded a little, at the highest DPI the model's limits allow (lossless);
        // the whole page only when the parse gave no usable box
        const limits = imageLimits(deps.callCaps?.vision);
        const region = figureRegion(t.bbox);
        const rendered = await renderPdfPages({
          st: prepared.st, sha16: doc16, pages: [t.page], session, pageSizePt: meta?.page_size_pt ?? null, limits,
          ...(region ? { region, dpi: RENDER_MAX_DPI, image_format: 'png', fitBytes: true } : {}),
        });
        const im = rendered.images[0];
        file = {
          page: im.page, path: im.path, sha256: im.sha256, mime: im.mime, bytes: im.bytes, width: im.width, height: im.height, dpi: im.dpi,
          region: im.region ?? null, bbox: t.bbox ?? null, coordinate_space: region ? 'rendered_region_pixels' : 'rendered_page_pixels',
          ...(im.lowered_by ? { dpi_lowered_by: im.lowered_by } : {}),
        };
        if (!region) warnings.push(`figure ${t.n} has no usable layout box${t.bbox ? ` (${JSON.stringify(t.bbox)})` : ''}: the whole page ${t.page} is attached as an overview; document_read { path, view: "image", range: "${t.page}", region: [left, top, right, bottom] } zooms into it`);
      }
    }
    const attachments = file ? await imageContent([{ path: file.path, sha256: file.sha256, mime: file.mime, name: `${prepared.filename} page ${file.page}${file.region ? ` figure ${t.n}` : ''}${path.extname(file.path)}` }]) : [];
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
      `- ${t.locator} · page ${t.page}${file ? ` · image: ${file.path} (${file.width}×${file.height} @ ${file.dpi} dpi${file.region ? `, region ${JSON.stringify(file.region)}: the figure box padded` : ', whole page'}${file.dpi_lowered_by === 'byte_budget' ? ', the highest DPI whose PNG fits the image byte budget' : ''})` : ''}`,
      file && !file.region ? `- warning: ${warnings[warnings.length - 1]}` : null,
      '',
      body.slice(0, 20000),
    ].filter((l) => l !== null).join('\n');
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
        const o = await openRealpath(contentPathOf(prepared));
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
    session.hostContext=host;session.visualReviewer=deps.visualReviewer;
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
  const mode = input.mode ?? 'hybrid';
  if (!['hybrid', 'keyword', 'semantic'].includes(mode)) throw new DocError('INVALID_RANGE', 'mode must be hybrid|keyword|semantic');
  let hits;
  let semantic = null;
  if (mode === 'keyword' || !semanticAvailable()) {
    hits = rank(docs, input.query, { limit, perDoc });
    if (mode !== 'keyword') semantic = { mode: 'keyword', reason: 'V100 retrieval socket or credential unavailable' };
  } else {
    // foreground embedding is capped (policy, OPENCODE_DOCUMENT_SEMANTIC_FG_MS):
    // a first search on a 5000-page book must not wait for ~60k blocks; the
    // rest is embedded in the background and the result says how much is done
    const deadline = Math.min(Math.max(t0 + SEARCH_BUDGET_MS(), Date.now() + 5000), Date.now() + SEMANTIC_FG_MS());
    try {
      const space = await queryEmbedding(input.query);
      let embedded = 0;
      let missing = 0;
      for (const d of docs) {
        const v = await unitVectors(d.meta.sha256, d.units, deadline, space);
        d.vectors = v.vectors;
        missing += v.missing;
        embedded += v.vectors.filter(Boolean).length;
      }
      const sem = semanticRank(docs, space.vector, 200);
      const lists = mode === 'semantic' ? [['semantic', sem]] : [['keyword', rank(docs, input.query, { limit: 200, perDoc: 200 })], ['semantic', sem]];
      let fused = rrfFuse(lists);
      let reranker = null;
      let rerankWarning = null;
      if (fused.length) {
        try {
          const reranked = await rerankCandidates(input.query, fused.slice(0, 100));
          fused = [...reranked.hits, ...fused.slice(100)];
          reranker = reranked.model;
        } catch (err) { rerankWarning = `V100 reranker unavailable (${err?.code ?? 'ERROR'}); fusion order retained`; }
      }
      const count = new Map();
      hits = fused.filter((h) => {
        const n = count.get(h.doc.path) ?? 0;
        if (n >= perDoc) return false;
        count.set(h.doc.path, n + 1);
        return true;
      }).slice(0, limit);
      semantic = { mode, model: space.model, dimension: space.dim, reranker, rerank_warning: rerankWarning, blocks_embedded: embedded, blocks_pending: missing };
    } catch (err) {
      hits = rank(docs, input.query, { limit, perDoc });
      semantic = { mode: 'keyword', reason: `V100 semantic retrieval unavailable (${err?.code ?? 'ERROR'})` };
    }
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
    ...(h.rerank != null ? { rerank_score: Number(h.rerank.toFixed(3)) } : {}),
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
    semantic?.reranker ? `- reranker: ${semantic.reranker}` : semantic?.rerank_warning ? `- warning: ${semantic.rerank_warning}` : null,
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
        : r.matched
          ? `${i + 1}. ~ "${q}" → [${r.locator}] OCR/layout match only; not verified against the PDF text layer — inspect the page before quoting`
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
  const caps = deps.callCaps;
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
  let pdfTextUnits = null;
  let coverage = null;
  const session = new DocSession(prepared, { progress: report, signal: host?.signal });
  session.hostContext=host;session.visualReviewer=deps.visualReviewer;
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
      // Cached layout pages may contain OCR (including mixed native/OCR
      // pages). Verify quotations independently against Poppler's original
      // text layer, never against a model-generated shard alone.
      const pageNumbers = Array.from({ length: w.pageCount }, (_, i) => i + 1);
      const records = await readPageRecords(sha256, pageNumbers);
      const textIndex = buildParseIndex({ pages: pageNumbers.filter((pg) => records.has(pg)).map((pg) => textLayerPage(records.get(pg))) });
      pdfTextUnits = indexUnits(textIndex, sha256.slice(0, 16), () => 'text');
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
  const at = loc ? { page: loc.page, block: loc.tier === 'text' ? loc.block ?? null : null } : null;
  const extracted = locateQuote(units, input.quote, loc ? { page: loc.page, block: loc.block ?? null } : null);
  const textMatch = pdfTextUnits && locateQuote(pdfTextUnits, input.quote, at);
  const r = textMatch?.found ? textMatch : extracted;
  const originalVerified = pdfTextUnits === null || Boolean(textMatch?.found);
  const quoteShort = input.quote.replace(/\s+/g, ' ').slice(0, 200);
  let machine;
  let md;
  if (r.found) {
    const span = r.span.length > 2000 ? r.span.slice(0, 2000) : r.span;
    const src = r.next_unit ? `${r.unit.text}\n${r.next_unit.text}` : r.unit.text;
    machine = {
      ok: true, tool: 'document_cite', verified: originalVerified,
      matched: true,
      source_kind: pdfTextUnits === null ? 'document_text' : originalVerified ? 'pdf_text_layer' : 'ocr_or_layout',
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
      originalVerified ? `### document_cite — verified ✓` : `### document_cite — OCR/layout match, not verified as original`,
      '',
      `- quote: "${quoteShort}"`,
      `- found at [${r.unit.locator}]${r.next_unit ? ` → [${r.next_unit.locator}]` : ''} (${r.scope === 'locator' ? 'exactly at the given locator' : r.scope === 'same_page' ? 'same page, different block than the given locator' : r.scope === 'elsewhere' ? 'NOT at the given page — cite this locator instead' : r.scope === 'spans_blocks' ? 'spans two blocks' : 'in the document'})${r.caseInsensitive ? ' · letter case differs from the source' : ''}${r.revision_view ? ` · matches the ${r.revision_view} text of a tracked change (${r.revision_view === 'accepted' ? 'changes accepted' : 'changes rejected'})` : ''}`,
      originalVerified
        ? `- ${pdfTextUnits === null ? 'verbatim source text' : 'matching PDF text-layer span (the layer may be hidden or stale)'}: "${span.replace(/\s+/g, ' ').slice(0, 600)}"`
        : `- recognized/extracted text: "${span.replace(/\s+/g, ' ').slice(0, 600)}" (not found in the PDF text layer; inspect the page image before quoting)`,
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
  return toolResult(`document_cite — ${machine.verified ? 'verified' : machine.matched ? 'OCR/layout match' : 'not found'}`, md, machine, {
    document: {
      schema: 1, op: 'cite', document_id: `doc:${doc16}`, sha256, verified: machine.verified,
      locator: machine.locator ?? machine.closest?.locator ?? null, requested_locator: input.locator ?? null,
    },
  });
}

// ---------------------------------------------------------------------------
// document_locate
// ---------------------------------------------------------------------------

// word boxes per sandboxed poppler run (wordboxes.js: ~1.3 ms and ~40 KB of XHTML per page)
const LOCATE_CHUNK_PAGES = 200;
// pages newly read by OCR in one call (a few seconds each); pages read before come from the cache and do not count
const LOCATE_OCR_MAX_PAGES = 8;
const LOCATE_OCR_BUDGET_MS = () => Number(process.env.OPENCODE_DOCUMENT_LOCATE_OCR_BUDGET_MS) || 60_000;
const LOCATE_FORMATS = 'Supported: PDF, with a text layer or scanned. Convert anything else first: document_convert { path, to:"pdf" } (an image: to:"searchable_pdf"). document_search finds text in any format, without positions on the page.';

// two boxes that mark the same place: an OCR match of text the text layer already matched
function sameSpot(a, b) {
  const w = Math.min(a[2], b[2]) - Math.max(a[0], b[0]);
  const h = Math.min(a[3], b[3]) - Math.max(a[1], b[1]);
  if (w <= 0 || h <= 0) return false;
  return w * h > 0.5 * Math.min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]));
}

async function execLocate(input, host, deps) {
  const report = progressFor(host);
  const queries = (Array.isArray(input.query) ? input.query : [input.query]).map((q) => (typeof q === 'string' ? q.replace(/\s+/g, ' ').trim() : ''));
  if (!queries.length || queries.length > 8 || queries.some((q) => !q || q.length > 200)) {
    throw new DocError('INVALID_RANGE', 'query: one string, or an array of 1 to 8 strings, each 1 to 200 characters');
  }
  const phrases = queries.map(phraseOf);
  if (phrases.some((p) => !p.norm)) throw new DocError('INVALID_RANGE', 'a query needs at least one character that is not whitespace');
  const ocr = input.ocr ?? 'auto';
  if (!['auto', 'never', 'always'].includes(ocr)) throw new DocError('INVALID_RANGE', `unknown ocr: ${input.ocr} (auto|never|always)`);
  const limit = input.limit ?? 20;
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw new DocError('INVALID_RANGE', 'limit must be an integer from 1 to 100');
  const reason = reasonOf(input);
  return withDoc(input, deps, report, async (prepared, session) => {
    if (prepared.format.format !== 'pdf') {
      throw new DocError('UNSUPPORTED_FORMAT', `document_locate finds positions on PDF pages; this file is ${prepared.format.format}. ${LOCATE_FORMATS}`);
    }
    const budget = await budgetFor(deps.callCaps);
    const meta = await ensurePdfMeta(session);
    const N = meta.page_count;
    const doc16 = meta.sha256.slice(0, 16);
    const pages = input.range ? parsePageRange(input.range, N).pages : Array.from({ length: N }, (_, i) => i + 1);
    const geometry = await ensurePageGeometry(session, meta);
    const warnings = [...session.warnings];
    const found = queries.map(() => []);
    const match = (pg, words, source) => {
      phrases.forEach((phrase, q) => {
        for (const m of findPhrase(words, phrase)) {
          if (source === 'ocr' && found[q].some((f) => f.page === pg && f.source === 'text-layer' && sameSpot(f.box_pt, m.box))) continue;
          const size = geometry[pg - 1];
          found[q].push({
            page: pg, text: m.text.length > 120 ? `${m.text.slice(0, 120)}…` : m.text,
            ...(m.geometry_precision ? {geometry_precision:m.geometry_precision} : {}),
            box: normalizedBox(m.box, size), box_pt: m.box.map((n) => Math.round(n * 10) / 10), source,
            ...(m.conf != null ? { confidence: m.conf } : {}),
            ...(m.lines.length > 1 ? { line_boxes: m.lines.map((b) => normalizedBox(b, size)) } : {}),
            ...regionFor(m.box, size, m.height),
          });
        }
      });
    };

    // text layer, a few hundred pages per sandboxed run, within the interactive budget
    const deadline = budgetDeadline();
    const textPages = [];
    const noText = [];
    const pending = [];
    const unknownSize = [];
    for (let i = 0; i < pages.length; i += LOCATE_CHUNK_PAGES) {
      const chunk = pages.slice(i, i + LOCATE_CHUNK_PAGES);
      if (i > 0 && Date.now() > deadline) { pending.push(...chunk); continue; }
      report(`word boxes: pages ${serializePages(chunk)} (sandbox pdftotext)`);
      const words = await ensurePageWords(session, meta, chunk);
      for (const pg of chunk) {
        if (!geometry[pg - 1]) { unknownSize.push(pg); continue; }
        const w = words.get(pg) ?? [];
        if (!w.length) { noText.push(pg); continue; }
        textPages.push(pg);
        match(pg, w, 'text-layer');
      }
    }

    // OCR for the pages the text layer cannot answer for
    const wanted = ocr === 'never' ? [] : ocr === 'always' ? [...textPages, ...noText].sort((a, b) => a - b) : noText;
    const ocrPages = [];
    const ocrSkipped = [];
    if (wanted.length && !figureOcrAvailable()) {
      if(!textPages.length && noText.length) throw new DocError('REMOTE_UNAVAILABLE','V100 document word geometry is unavailable; local OCR was not run and no CPU OCR fallback exists');
      ocrSkipped.push(...wanted);
      warnings.push('OCR coordinate service unavailable: pages without a text layer were not searched');
    } else if (wanted.length) {
      const stop = Date.now() + LOCATE_OCR_BUDGET_MS();
      let ran = 0;
      for (const pg of wanted) {
        try {
          const cachedOnly = ran >= LOCATE_OCR_MAX_PAGES || Date.now() > stop;
          if (!cachedOnly) report(`OCR word coordinates page ${pg} (document service)`);
          const read = await ocrPageWords(session, meta.sha256, pg, geometry[pg - 1], { cachedOnly });
          if (!read) { ocrSkipped.push(pg); continue; }
          if (!read.cached) ran += 1;
          ocrPages.push(pg);
          match(pg, read.words, 'ocr');
        } catch (err) {
          if (err?.code === 'CANCELLED') throw err;
          ocrSkipped.push(pg);
          warnings.push(`OCR p${pg}: ${String(err?.message ?? err).slice(0, 120)}`);
        }
      }
    }
    for (const list of found) list.sort((a, b) => a.page - b.page);

    // `limit` in total, dealt out one match per query in turn so a frequent query cannot crowd the others out
    const kept = queries.map(() => []);
    let left = limit;
    for (let k = 0; left > 0 && found.some((f) => f.length > k); k++) {
      for (let q = 0; q < found.length && left > 0; q++) {
        if (found[q][k]) { kept[q].push(found[q][k]); left -= 1; }
      }
    }
    const cut = found.some((f, q) => f.length > kept[q].length);
    const searched = [...new Set([...textPages, ...ocrPages])].sort((a, b) => a - b);
    const unread = [...new Set([...noText.filter((pg) => !ocrPages.includes(pg)), ...unknownSize])].sort((a, b) => a - b);
    const machine = {
      ok: true, tool: 'document_locate',
      document_id: `doc:${doc16}`, source_sha256: meta.sha256, page_count: N,
      range: input.range ?? 'all', ocr, limit, ...(reason ? { reason } : {}),
      coordinates: 'box, line_boxes and region: [left,top,right,bottom] fractions of the displayed page, top-left origin (document_read region); box_pt: the same box in PDF points',
      pages_searched: serializePages(searched),
      pages_text_layer: serializePages(textPages),
      pages_ocr: serializePages(ocrPages),
      pages_without_text_not_searched: serializePages(unread),
      pages_ocr_skipped: serializePages(ocrSkipped),
      pages_pending: serializePages(pending),
      limit_reached: cut,
      queries: queries.map((query, q) => ({ query, found: found[q].length, returned: kept[q].length, matches: kept[q] })),
      warnings,
      job: session.jobId,
    };
    const md = [
      `### document_locate — ${prepared.filename}`,
      '',
      `- document: doc:${doc16} · ${N} pages · searched ${searched.length ? `pages ${serializePages(searched)}` : 'no page'}${textPages.length ? ` · text layer: ${serializePages(textPages)}` : ''}${ocrPages.length ? ` · OCR: ${serializePages(ocrPages)}` : ''}`,
      reason ? `- reason: ${reason}` : null,
      '- box and region are [left,top,right,bottom] fractions of the displayed page, top-left origin; pt is the same box in PDF points',
      '- to look at a match: document_read { path, view:"image", range:"<page>", region:<region>, dpi:<dpi> }',
      pending.length ? `- NOT searched within the time budget: pages ${serializePages(pending)} — call again with range:"${serializePages(pending)}"` : null,
      ocrSkipped.length && figureOcrAvailable() ? `- NOT read by OCR in this call (at most ${LOCATE_OCR_MAX_PAGES} new pages and ${Math.round(LOCATE_OCR_BUDGET_MS() / 1000)} s per call; a failed page is in the warnings): pages ${serializePages(ocrSkipped)} — call again with range:"${serializePages(ocrSkipped)}"` : null,
      ocr === 'never' && noText.length ? `- pages without a text layer were not searched (ocr:"never"): ${serializePages(noText)}` : null,
      unknownSize.length ? `- pages whose size poppler could not read were not searched: ${serializePages(unknownSize)}` : null,
      cut ? `- the limit of ${limit} match(es)${queries.length > 1 ? ', shared between the queries,' : ''} cut the list: the counts below are complete, the boxes are the first of each; raise limit (max 100) or narrow range for the rest` : null,
      ...warnings.map((w) => `- warning: ${w}`),
      ...queries.flatMap((query, q) => [
        '',
        `"${query}" — ${found[q].length ? `${found[q].length} match${found[q].length === 1 ? '' : 'es'}${kept[q].length < found[q].length ? `, first ${kept[q].length} shown` : ''}` : `no match on the pages searched${unread.length || pending.length || ocrSkipped.length ? ' (some pages were not searched, see above)' : ''}`}`,
        ...kept[q].map((m, k) => `${k + 1}. p${m.page} "${m.text}" · box ${JSON.stringify(m.box)} · pt ${JSON.stringify(m.box_pt)} · ${m.source}${m.confidence != null ? ` (confidence ${m.confidence})` : ''} · region ${JSON.stringify(m.region)} @ ${m.dpi} dpi${m.line_boxes ? ` · ${m.line_boxes.length} lines` : ''}`),
      ]),
    ].filter((l) => l !== null).join('\n');
    return toolResultB(budget, `document_locate — ${prepared.filename}`, md, machine, {
      document: { schema: 1, document_id: `doc:${doc16}`, sha256: meta.sha256, format: 'pdf', op: 'locate' },
      ...viewMetadata(null, reason),
    });
  }, host);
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
    `- semantic search: ${payload.capabilities?.semantic_search?.model ?? 'unavailable (backend/embed-install.sh)'} · word geometry: ${payload.capabilities?.word_geometry?.available ? 'existing V100 layout/OCR blocks' : 'unavailable'} · pandoc: ${payload.capabilities?.pandoc ? 'yes' : 'no'} · host routing: ${payload.capabilities?.host_routing}`,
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

// Outputs the model reads as text: document_inspect has no reader for most of
// them (md/txt/json -> UNSUPPORTED_FORMAT, reported as if the write had a
// problem) and nothing to add for csv/tsv. The post-write inspection says so.
const PLAIN_TEXT_OUTPUTS = new Set(['md', 'markdown', 'txt', 'text', 'csv', 'tsv', 'json', 'jsonl', 'ndjson', 'yaml', 'yml', 'xml', 'toml', 'ini', 'log', 'tex', 'typ', 'rst', 'org']);

// The calls that show the preview pages an output left out: document_read view "image", RENDER_MAX_PAGES pages each.
function previewCalls(file, pages) {
  return pageBatches(pages, RENDER_MAX_PAGES).map((range) => ({ path: file, view: 'image', range }));
}

/** Result lines for one output's preview: which pages are attached, and the exact calls for those that are not. */
export function previewLines(file, lay) {
  if (!lay || (!lay.preview?.length && !lay.preview_omitted?.length)) return [];
  const name = path.basename(file);
  const shown = (lay.preview ?? []).map((im) => im.page);
  const smaller = (lay.preview ?? []).filter((im) => im.lowered_by === 'byte_budget').map((im) => im.page);
  const out = [];
  if (shown.length) {
    out.push(`- preview ${name}: ${shown.length === lay.pages ? `all ${lay.pages} page(s)` : `pages ${serializePages(shown)} of ${lay.pages}`} attached as images — look at each for overflow, overlap, empty or cut-off areas`
      + `${smaller.length ? `; page(s) ${serializePages(smaller)} drawn at a lower DPI to fit the image budget (document_read { path, view: "image", range, region } shows their detail)` : ''}`);
  }
  if (lay.preview_omitted?.length) {
    const calls = previewCalls(file, lay.preview_omitted);
    out.push(`- preview ${name}: pages ${serializePages(lay.preview_omitted)} NOT attached (this call's ${Math.round((PREVIEW_BYTES / 1048576) * 10) / 10} MiB image budget is spent) and not yet looked at: `
      + `${calls.slice(0, 8).map((c) => `document_read { path: "${file}", view: "image", range: "${c.range}" }`).join(', then ')}${calls.length > 8 ? `, and so on in steps of ${RENDER_MAX_PAGES} pages` : ''}`);
  }
  return out;
}

async function execAuthor(i, h, d, getInspect) {
  const r = await authorDocument(i, d.locationDir);
  // rendered checks + preview pages (quality.js); images only for models that take them: every page of every output,
  // in order, within one call's image budget (PREVIEW_BYTES), the pages left out named with the calls that show them
  const caps = d.callCaps;
  const limits = imageLimits(caps.vision);
  const layouts = [];
  const attachments = [];
  let previewLeft = PREVIEW_BYTES;
  for (const c of r.collected) {
    const preview = caps.supportsImage === true ? { budgetBytes: previewLeft, limits } : null;
    const lay = i.qa === false ? null : await layoutQa({ finalPath: c.path, ext: path.extname(c.path).slice(1), preview });
    layouts.push(lay);
    if (lay?.preview?.length) {
      previewLeft -= lay.preview.reduce((n, im) => n + im.bytes, 0);
      attachments.push(...await imageContent(lay.preview.map((im) => ({ path: im.path, sha256: im.sha256, mime: im.mime, name: `${path.basename(c.path)} page ${im.page}${path.extname(im.path)}` }))));
    }
  }
  const inspections = [];
  for (const c of r.collected) {
    const fmt = String(c.format || path.extname(c.path).slice(1)).toLowerCase();
    if (PLAIN_TEXT_OUTPUTS.has(fmt)) {
      inspections.push({ path: c.path, inspect_skipped: `plain-text .${fmt} output: read it directly` });
      continue;
    }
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
    r.degraded ? `- note: ${r.degraded}` : null,
    ...r.collected.map((c) => `- ${c.path} (${c.format}, ${c.bytes} B, sha256 ${c.sha256.slice(0, 12)}…${c.backup ? `, backup: ${c.backup}` : ''})`),
    // first, so a long QA report cut to the result cap still says which pages were shown and which were not
    ...r.collected.flatMap((c, k) => previewLines(c.path, layouts[k])),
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
      return `- ${path.basename(c.path)} formulas: ${f.formulas} computed by ${f.engine}${errs}${sample ? ` · e.g. ${sample}` : ''}${f.uncomputed ? ` · ${f.uncomputed} LibreOffice could not compute` : ''}${f.recalculated ? ' · results stored in the file' : f.uncached ? ` · **the file stores no result for ${f.uncached} formula(s)**: Excel recalculates on open, but previews and other readers show them empty — pass recalculate:true to store the results` : ''}${f.recalculate_skipped ? ` · ${f.recalculate_skipped}` : ''}`;
    }),
    ...r.collected.flatMap((c, k) => qaLines(path.basename(c.path), c.qa, layouts[k])),
    '',
    `- stdout: ${r.stdout ? r.stdout.slice(0, 200) : '(empty)'}`,
    `- stderr: ${r.stderr ? r.stderr.slice(0, 200) : '(empty)'}`,
    ...inspections.map((x) => (x.inspect
      ? `- inspect ${path.basename(x.path)}: ok`
      : x.inspect_skipped
        ? `- inspect ${path.basename(x.path)}: not needed (${x.inspect_skipped})`
        : `- inspect ${path.basename(x.path)}: ${x.inspect_error ?? 'failed'}`)),
  ].filter((l) => l !== null).join('\n');
  return toolResult('document_author', md, {
    ok: true, op: 'author', collected: r.collected, inspections,
    layout: layouts.map((l, k) => (l ? {
      rendered_via: l.rendered_via ?? null, pages: l.pages ?? null, layout: l.layout ?? null,
      preview_pages: (l.preview ?? []).map((im) => im.page),
      preview_pages_omitted: l.preview_omitted ?? [],
      preview_calls: (l.preview_omitted ?? []).length ? previewCalls(r.collected[k].path, l.preview_omitted) : [],
      error: l.error ?? l.unavailable ?? null,
    } : null)),
    preview_budget_bytes: caps.supportsImage === true ? PREVIEW_BYTES : null,
    script_sha256: r.scriptSha, inputs_sha256: r.inputShas, author_env: r.authorEnv,
    stdout: r.stdout, stderr: r.stderr,
  }, { document: { op: 'author', script_sha256: r.scriptSha, inputs: r.inputShas, outputs: Object.fromEntries(r.collected.map((c) => [c.path, c.sha256])), author_env: r.authorEnv } }, attachments);
}

// document_convert (convert-tool.js): generated document_author scripts
async function execConvert(i, h, d) {
  const to = String(i.to ?? '').toLowerCase();
  const o = await openDocument(i.path, { locationDir: d.locationDir });
  const src = o.realpath;
  // the content says what the source is (a .docx that is an ODT converts as one); text formats with no signature keep
  // their extension, which is all there is to go by
  const detected = await sniffOpened(o);
  await o.fd.close().catch(() => {});
  if (detected?.source === 'heic') throw new DocError('INVALID_SPEC', 'HEIF images are read by document_read (converted to PNG), not converted here: the author sandbox has no HEIF decoder');
  // an internal format (a multi-page TIFF read as PDF) converts as what the file is, not as what it is read as
  const srcExt = detected ? (FORMATS[detected.source]?.exts[0] ?? detected.sourceExt ?? detected.ext) : path.extname(src).slice(1).toLowerCase();
  // a package LibreOffice refuses as written (an archive comment, a mimetype with a data descriptor) converts from its repacked copy
  let repacked = null;
  if (detected?.repack) {
    const again = await openDocument(i.path, { locationDir: d.locationDir });
    try { repacked = await normalizeDocument(again, detected); } finally { await again.fd.close().catch(() => {}); }
    await repacked.fd.close().catch(() => {});
  }
  const plan = planConversion(srcExt, to);
  const outExt = to === 'searchable_pdf' ? 'pdf' : to;
  const output = i.output ?? path.join(path.dirname(src), `${path.basename(src, path.extname(src))}${to === 'searchable_pdf' ? '-searchable' : ''}.${outExt}`);
  const outName = path.basename(output);
  const author = (spec) => execAuthor({ ...spec, lang: 'python', outputs: [{ path: output, format: outExt }], overwrite: i.overwrite === true, qa: i.qa }, h, d,
    () => ({ execute: (input, host) => execInspect(input, host, d) }));
  const temps = [];
  const note = [];
  try {
    let inputs = [repacked?.path ?? src];
    // the author sandbox mounts each input at /in/<its own name>
    let inName = path.basename(repacked?.path ?? src);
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
      note.push(`PDF read through the page pipeline (text layer / layout / OCR per page, tables kept)${machine.pending_pages?.length ? `; layout analysis still pending for pages ${serializePages(machine.pending_pages)} (full-quality analysis pending; no substitute text)` : ''}`);
    } else if (plan.engine === 'ocr_pdf') {
      const pages = await withDoc({ path: src }, d, () => {}, async (prepared, session) => {
        const isPdf = prepared.format.format === 'pdf';
        const res = await runRoute(prepared, session, { tier: isPdf ? (i.force_ocr ? 'basic' : 'auto') : 'basic', rangeSpec: isPdf ? (i.range ?? 'all') : 'all' }, () => {}, d.route);
        if (isPdf && (res.requested_pages?.length ?? 0) > 300) throw new DocError('INVALID_RANGE', 'searchable_pdf: at most 300 pages per call; pass range');
        const ocrPages = new Set(isPdf ? (res.pages_by_tier?.basic ?? []) : [1]);
        return (res.index?.pages ?? []).filter((pg) => ocrPages.has(pg.page)).map((pg) => ({
          page: pg.page,
          blocks: pg.blocks.filter((b) => Array.isArray(b.bbox) && (b.text || b.table_html))
            .map((b) => ({ bbox: b.bbox, text: b.text || tableBody(b).replace(/<[^>]+>/g, ' ') })),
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
  const r = await authorDocument(i, d.locationDir, { mode: 'analyze', imageLimits: imageLimits(d.callCaps?.vision) });
  const attachments = r.images.map((im) => ({ type: 'file', uri: `data:${im.mime};base64,${im.data}`, mime: im.mime, name: im.name }));
  const md = [
    `### document_analyze`,
    '',
    `- inputs: ${Object.keys(r.inputShas).length ? Object.keys(r.inputShas).map((n) => `/in/${n}`).join(', ') : '(none)'}`,
    r.images.length ? `- images attached: ${r.images.map((im) => `${im.name} (${im.prepared ? `${im.prepared.source_width}×${im.prepared.source_height} shown at ${im.width}×${im.height} as ${im.prepared.encoding === 'jpeg' ? `JPEG quality ${im.prepared.quality}, ${im.prepared.subsampling}` : 'PNG'}${(im.prepared.reduced_by ?? []).includes('byte_budget') ? ', made smaller for the image byte budget' : ''}, ` : ''}${Math.round(im.bytes / 1024)} KiB)`).join(', ')}` : null,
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
    options: { codemode: false, permission: name, readOnly: !['document_author', 'document_convert'].includes(name) },
    async execute(input, host) {
      let caps = { supportsImage: null, model: null, source: 'capability-lookup-unavailable' };
      try {
        checkCancelled(host?.signal);
        caps = await (host?.model && typeof modelCaps.ofRef === 'function'
          ? modelCaps.ofRef(host.model) : modelCaps(host?.sessionID))
          .catch(() => ({ supportsImage: null, model: null, source: 'capability-lookup-unavailable' }));
        // the limits Core fits this call's images to (Tool.Context.vision) are the calling model's own: they win over
        // the model table's answer, which can be a request behind
        const vision = visionOf(host?.vision);
        if (vision) caps = { ...caps, vision };
        const result = await fn(input, host, { locationDir, sweep, route: route ?? undefined, modelCaps, callCaps: caps,visualReviewer:deps.visualReviewer });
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
      'Run a model-authored script (python via the author venv, or typst) inside the SAME bwrap sandbox as parsing: no network, no GPU devices, CPU/memory limited, 120 s timeout, stdout/stderr truncated to 8 KB. SANDBOX PATHS: host paths are NOT visible inside the script — read inputs from /in/<file name>, save each declared output as /out/<file name of its path> (also given as env OUTPUT_1, OUTPUT_2 …); the host targets are written by the tool afterwards. Only the DECLARED outputs are collected to their host targets with the full path-safety chain (parent realpath, refused roots, symlinks, EXISTS, atomic write, overwrite backup). Each output is auto-inspected (document_inspect) with the structure summary in the result; plain-text outputs (md, txt, csv, json …) need no inspection — read them directly.',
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
        qa: { type: 'boolean', description: 'Rendered checks after writing (default true): each output is rendered (LibreOffice for Office files) and checked for text beyond the page, overlapping text and pptx text overflowing its box; models that take images also get every page as a preview, in order, within the call\'s 7.5 MiB image budget; pages left out are named with the document_read calls that show them. Package validation, redline completeness and formula lint always run.' },
        allow_loss: { type: 'boolean', description: 'docx/pptx/xlsx: replacing an existing file is refused (LOSS_DETECTED) when the new file has fewer images, charts, embedded objects, pivot tables, comments, notes, slides or sheets than the file it replaces; set true only when that removal is intended. (A new file derived from a same-format input is only warned about.)' },
      }, ['lang', 'outputs']),
      (i, h, d) => execAuthor(i, h, d, () => ({ execute: (input, host) => execInspect(input, host, d) })),
    ),
    tool(
      'document_analyze',
      'Analyze documents/data with a python script in the same sandbox as document_author (no network, no GPU, 120 s, CPU/memory limited), READ-ONLY: nothing is written to the host. The author venv has pandas, numpy, matplotlib (Agg, CJK fonts), openpyxl, python-docx, python-pptx, pypdf, pdfplumber. Inputs are copied read-only to /in/<name>. Returns stdout (≤16 KB — print summaries, not whole tables) plus up to 4 images the script saves to /out (png/jpg, e.g. charts via plt.savefig("/out/chart.png"), 200 dpi by default) attached for the model: one over the model\'s image limits is shown fitted to them (PNG, else JPEG quality 90 4:4:4 at the same size, then smaller), never dropped for its size; 7.5 MiB per call.',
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
        qa: { type: 'boolean', description: 'Rendered checks + preview of every page of the output, within the call\'s image budget (default true)' },
      }, ['path', 'to']),
      (i, h, d) => execConvert(i, h, d),
    ),
    tool(
      'document_verify_layout',
      'Measure an explicit PDF layout requirement against SHA256-bound staged pixels in the existing sandbox. Supply expected_pages and all required column/body regions on EVERY page; boxes are normalized [left,top,right,bottom], excluding headers/footers unless those are the region to check. Each region needs explicit min_bottom_reach, min_row_coverage and max_blank_band fractions. A bottom rule cannot hide an empty column or large internal gap. Returns unrounded per-region measurements, source/raster hashes and PASS_REQUIREMENTS or a specific failure. This verifies only the declared occupancy contract, never readable text, correct formulas, complete subject coverage or aesthetic quality. Use document_read view=both with detail regions for those visual checks. No inferred columns or universal fullness percentage.',
      schema({
        path: { ...str, description: 'Exact PDF path; no shell working-directory guessing' },
        expected_sha256: { ...str, pattern: '^[a-f0-9]{64}$' },
        expected_pages: { type: 'integer', minimum: 1, maximum: 20 },
        dpi: { type: 'integer', minimum: 72, maximum: 300, default: 150 },
        regions: { type: 'array', minItems: 1, maxItems: 100, items: schema({
          page: { type: 'integer', minimum: 1, maximum: 20 }, id: { ...str, minLength: 1, maxLength: 64 },
          box: { type: 'array', minItems: 4, maxItems: 4, items: { type: 'number', minimum: 0, maximum: 1 } },
          min_bottom_reach: { type: 'number', minimum: 0, maximum: 1 },
          min_row_coverage: { type: 'number', minimum: 0, maximum: 1 },
          max_blank_band: { type: 'number', minimum: 0, maximum: 1 },
        }, ['page', 'id', 'box', 'min_bottom_reach', 'min_row_coverage', 'max_blank_band']) },
      }, ['path', 'expected_sha256', 'expected_pages', 'regions']),
      (i, h, d) => withDoc(i, d, progressFor(h), async (prepared, session) => {
        if (prepared.format.format !== 'pdf') throw new DocError('INVALID_ARGUMENT', 'Layout occupancy contracts require a PDF; convert Office through document_convert first.');
        if (prepared.st.size > 64 * 1024 * 1024) throw new DocError('INVALID_ARGUMENT', 'Layout occupancy measurement is limited to 64 MiB PDFs.');
        const staged = await session.stage();
        if (staged.sha256 !== i.expected_sha256) return toolResult('document_verify_layout — FAIL_SOURCE_IDENTITY', 'FAIL_SOURCE_IDENTITY: inspect the intended file and update the contract deliberately.', { ok: false, status: 'FAIL_SOURCE_IDENTITY', sha256: staged.sha256, expected_sha256: i.expected_sha256 });
        const contract = { ...i }; delete contract.path;
        const result = await verifyLayout(staged.staged, { ...contract, schema: 'opencode.document.layout-contract/v1' });
        return toolResult(`document_verify_layout — ${result.status}`, JSON.stringify(result), { ok: result.status === 'PASS_REQUIREMENTS', ...result });
      }, h),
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
      'Read document text and page images. Returns locator-headed text with the current model token budget plus a JSON coverage block. PDFs are read by page window with a next cursor. Without range/query/cursor a long document returns its first block and outline. view=auto returns text from complete V100 parsing on every requested page; native text is auxiliary evidence: to look at a page, ask for its pixels with view=image (or view=both for text + every page image). For small handwriting, subscripts or dense formulas use view=both for text + full-page images; add regions for up to four source-native detail crops in the same call, or view=image, one page, dpi=300..600, image_format=png, and region=[left,top,right,bottom] in normalized displayed-page coordinates. Pixel limits are the calling model\'s: whole pages stay within its overview size (2000 px per edge unless it declares otherwise), a region is drawn up to its larger maxSide, so crop for fine detail and use a smaller region when actual DPI is reduced. Default image rendering is lossless PNG 150 DPI, ≤20 pages; up to 4 appended detail regions; a single region crop selects exactly one page. Image payload is capped at 7.5 MiB raw (10 MiB base64); visual_requests_pending contains exact continuation calls. OCR text is a reading aid; verify uncertain notation against pixels. Every PDF page image is listed under Views with the region it shows, the DPI used, pixels per PDF point and whether its smallest common text is readable (about 9 image pixels tall); when it is not, the line names the next call: a higher dpi, or tiles. document_locate gives the region of a word or phrase. Image files use the full V100 path; explicit view=image reads pixels without claiming parsing or visual acceptance: the whole picture within the model\'s overview size, or region zoomed from its own pixels; a picture whose PNG is over the per-image byte budget is sent as JPEG quality 90 with 4:4:4 chroma at the same size, and made smaller only if that still does not fit.',
      schema({
        path: { ...str, description: 'Document path' },
        range: { ...str, description: 'Pages: "all" (default), "3", "10-15", "1-5,8", "r1" = last page. PDF pages; for EPUB chapters, pptx slides and other multi-page formats, their parsed pages' },
        query: { ...str, description: 'Section title to locate (case-insensitive substring; PDF bookmarks first); reads that section' },
        locator: { ...str, description: 'doc:<16hex>/tier:<flash|basic>/page:<n>[/block:<k>] — start at that block' },
        quality: { enum:['full'], description:'Complete V100 layout/OCR/formula/table pipeline on every requested page (default)' },
        tier: { enum:['full','basic'], description:'Legacy compatibility; basic maps to full, never a different quality path' },
        limit: { type: 'integer', minimum: 1, description: 'Token budget for the text, counted with the current model\'s tokenizer (default and maximum: the read cap, 25000 tokens)' },
        cursor: { ...str, description: 'Opaque next cursor from a previous response' },
        export: { type: 'boolean', description: 'Also save the full text of the requested pages (the whole document when no range/query) to a locator-headed Markdown file for read/grep; done automatically when an explicit request does not fit in one result' },
        fresh: { type: 'boolean', description: 'Re-send content even if the same read is still in this conversation (otherwise an unchanged re-read returns a short notice)' },
        view: { enum: ['auto', 'text', 'image', 'both'], description: 'auto (default): text only, the text layer with OCR only on pages without a usable text layer; no page images. text: OUTPUT TEXT ONLY, still uses selected layout/OCR tier; it is NOT necessarily the original PDF text layer. To compare a suspected hidden/stale text layer against pixels, use existing document_analyze with pdfplumber text extraction and view=image for pixels. image: rendered pages/file pixels. both: text + every page image in the window (PDF ≤20). Never infer that OCR output is raw text-layer evidence.' },
        dpi: { type: 'integer', minimum: 72, maximum: 600, description: 'PDF view=image or both, Office pages view=image: requested raster DPI, default 150. Actual DPI may be lower to fit the model\'s image limits (whole pages: its overview size, 2000 px by default; regions: its maxSide); crop for precise notation.' },
        image_format: { enum: ['jpeg', 'png'], description: 'PDF view=image or both, Office pages view=image: png lossless (default); jpeg (quality 92) only when asked. A page over the per-image byte budget is refused with the exact parts that fit; nothing is silently converted to JPEG or shrunk.' },
        region: { type: 'array', items: { type: 'number', minimum: 0, maximum: 1000 }, minItems: 4, maxItems: 4, description: 'Look closer. PDF or Office (its rendered pages) view=image and exactly one page: [left,top,right,bottom] of the displayed page as you see it, 0-1000 across and down (fractions 0-1 work too). Example [100,200,600,500]. Image files (view=image): the same of the displayed picture, cut from its own pixels before any resize and shown up to the model\'s maxSide.' },
        regions: { type:'array', maxItems:4, minItems:1, description:'PDF view=both or image: append source-native detail crops after full-page overviews. Each page must belong to the explicit range when given. Coordinates are [left,top,right,bottom] of the displayed page, 0-1000 (or fractions 0-1). Defaults: PNG 300 DPI; up to 600 DPI, still within the model\'s region size (maxSide; 2000 px by default). Attachment budget may defer exact requests in visual_requests_pending; never count detail as whole-page coverage.', items:{type:'object', additionalProperties:false, required:['page','region'], properties:{page:{type:'integer',minimum:1}, region:{type:'array',items:{type:'number',minimum:0,maximum:1000},minItems:4,maxItems:4}, dpi:{type:'integer',minimum:72,maximum:600}}} },
        reason: { ...str, description: 'Why this view is needed: what you expect to see, or why you are zooming. Recorded with the call and echoed in the Views block.' },
        layout_check: { type:'boolean', description:'PDF view=image: measure whole requested page pixels for large blank areas, including empty columns; default on for up to four whole-page overviews, off for crops. Measurements are advisory, never a visual or aesthetic PASS. Set true for layout work, then inspect each overview and detail separately.' },
      }, ['path']),
      (i, h, d) => execRead(i, h, d),
    ),
    tool(
      'document_locate',
      'Find where text sits on PDF pages: for each occurrence of a word or phrase, its page and its box as [left,top,right,bottom] fractions of the displayed page (top-left origin, the coordinates document_read region takes), the same box in PDF points, and a ready region and dpi to look at it with document_read view:"image". Matching ignores case, spacing and line breaks, runs across consecutive words, works for Chinese, and may start or end inside a word. Pages with a text layer are searched in it; pages without one (scans) reuse the existing V100 layout/OCR pipeline (at most 8 new pages per call). Scanned matches retain complete structure-block envelopes, labelled block_envelope; they are not measured word-tight boxes and no recognition confidence is invented. Reports how many matches each query has and which pages were not searched. Read-only, PDF only. Use document_search to find passages by meaning or across a folder; use this for the exact place on the page.',
      schema({
        path: { ...str, description: 'PDF path' },
        query: { anyOf: [{ ...str }, { type: 'array', items: { ...str }, minItems: 1, maxItems: 8 }], description: 'The text to find: one string, or up to 8 strings searched in the same pass' },
        range: { ...str, description: 'Pages to search: "all" (default), "3", "10-15", "1-5,8", "r1" = last page' },
        ocr: { enum: ['auto', 'never', 'always'], description: 'auto (default): OCR only pages without a text layer. never: text layer only. always: also OCR pages that have a text layer (text inside figures, a wrong or stale text layer)' },
        limit: { type: 'integer', minimum: 1, maximum: 100, description: 'Most matches returned in total (default 20), dealt out evenly between the queries; the counts are complete for the pages searched' },
        reason: { ...str, description: 'Why this is being located (recorded with the call)' },
      }, ['path', 'query']),
      (i, h, d) => execLocate(i, h, d),
    ),
    tool(
      'document_extract',
      'Extract one target: table (html|markdown|csv|json), figure (with an optional image of the figure, include_image), equation (latex), page, section (by title query), block (by locator), slide (pptx) or sheet (xlsx; format=csv for cell data).',
      schema({
        path: { ...str, description: 'Document path' },
        kind: { enum: ['table', 'figure', 'equation', 'page', 'section', 'block', 'slide', 'sheet'] },
        index: { type: 'integer', minimum: 1, description: '1-based document-order position (table/figure/equation/slide/sheet); default 1' },
        range: { ...str, description: 'Pages (kind=page; PDF)' },
        query: { ...str, description: 'Section title (kind=section) or sheet name (kind=sheet)' },
        locator: { ...str, description: 'doc:<16hex>/tier:<t>/page:<n>/block:<k> (kind=block; or select a table/figure/equation)' },
        quality: { enum:['full'] }, tier: { enum:['full','basic'] },
        format: { enum: ['html', 'markdown', 'csv', 'json', 'latex', 'formulas'], description: 'Output format for table/equation/sheet (default html). kind=sheet: csv = displayed values, formulas = formulas where cells have them' },
        include_image: { type: 'boolean', description: 'kind=figure: attach the figure itself: its layout box, padded a little, as lossless PNG at the highest DPI the model\'s image limits allow (the whole page when the parse has no box; PDF only)' },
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
      'Pipeline health: existing V100 layout/OCR, full-quality routing, config + model-bundle hashes and integrity, sandbox isolation self-test, cache statistics, recent jobs, plugin-load scope sweep, and optional per-document parse state. Full data in the machine block.',
      schema({
        path: { ...str, description: 'Optional: also report parse state for this document' },
        job: { ...str, description: 'Optional: also include one job record (jobs/<id>.json)' },
        selftest: { type: 'boolean', description: 'Run the sandbox isolation probe (default true)' },
      }, []),
      (i, h, d) => execStatus(i, h, d),
    ),
  ];
}
