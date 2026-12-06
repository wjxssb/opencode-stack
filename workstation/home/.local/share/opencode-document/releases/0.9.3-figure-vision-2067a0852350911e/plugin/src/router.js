// Routing + quality-gate orchestration (plan §4.3/§4.4/§4.8; v2 page store,
// docs/ARCHITECTURE-v2.md).
//
//   Office/ODF/EPUB/HTML/CSV : flash (whole document) -> ok | structured error
//   image                     : basic  (reason image_input)
//   pdf                       : poppler meta + page signals (pdfstore, cached)
//                               -> flash for the requested pages that are not
//                                  cached yet, in chunks sized by the measured
//                                  throughput (throughput.js)
//                               -> per-page gate -> basic on failed pages
//                               -> per-page acceptance
//
// v2 changes:
//   - cost is O(requested pages): no whole-document precheck, no whole-
//     document middle.json; flash and basic artifacts are per-page shards
//   - a fully cached request reads no document bytes (DocSession)
//   - a failing flash chunk is bisected; pages that still fail are recorded
//     (failed/NNNNNN.json) and served from their text layer — or OCR'd when
//     they have none — instead of sending the whole range to basic
//   - `deadline` (epoch ms): chunks not started by then are left for later
//     and reported in `pending_pages` (served from the text layer meanwhile)
//   - flash timeouts surface as TIMEOUT
//
// Strict fail-closed: never auto-escalates to standard/advanced/VLM/remote.
import fs from 'node:fs/promises';
import path from 'node:path';
import { NATIVE_VERSION } from './paths.js';
import { runParseJob, TIMEOUTS_MS } from './runner.js';
import {
  computeCacheKey, upsertSourceRecord, cachedShardPages, failedShardPages,
  readShardFile, writeShardFile, writeFailedMarker, readFailedMarker, writePageManifest,
  artifactDir,
} from './cache.js';
import { buildParseIndex, extractBlockText } from './parse-index.js';
import { OOXML_FORMATS, OOXML_FACTS_VERSION, ooxmlFacts, foldDocx, foldPptx, xlsxPages, flashManifestCurrent } from './ooxml.js';
import {
  nonWhitespaceCount, gateFlashPage, flashDocumentLevelFailure, acceptBasicPage,
} from './gate.js';
import {
  atomicWriteFile, parsePageRange, serializePages, nowIso, DocError, readJson, checkCancelled,
} from './util.js';
import { DocSession } from './session.js';
import { ensurePdfMeta, ensurePdfPages } from './pdfstore.js';
import { chunkPages, fitPages, recordRun } from './throughput.js';
import { withSlot, PRIORITY } from './scheduler.js';

export { detectPdfimagesPageBase, imageCoveragePerPage } from './coverage.js';

const BASIC_BATCH = 8; // plan §4.8: basic <= 8 pages per invocation

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

export function pageTextOf(page) {
  if (!page) return '';
  return (page.blocks ?? [])
    .flatMap((b) => {
      if (typeof b?.content === 'string') return [b.content]; // formula blocks: raw LaTeX strings
      return Array.isArray(b.content)
        ? b.content.map((c) => (typeof c === 'string' ? c : c.content ?? ''))
        : [];
    })
    .join('\n');
}

async function readMiddleJson(outDir) {
  const raw = await fs.readFile(path.join(outDir, 'input.json'), 'utf8');
  const m = JSON.parse(raw);
  if (!m || typeof m !== 'object' || !Array.isArray(m.pages) || !m.metadata) {
    throw new DocError('PARSE_FAILED', 'middle_json output missing or schema mismatch');
  }
  return m;
}

// A flash run that produced no usable output (rc, timeout, schema, page count).
export class FlashJobFailed extends Error {
  constructor(message, { timedOut = false } = {}) { super(message); this.timedOut = timedOut; }
}

// Text-layer page (poppler, pdfstore record) in MinerU middle page shape.
export function textLayerPage(rec) {
  return {
    page_idx: rec.page - 1,
    blocks: (rec.blocks ?? []).map((t, i) => ({
      type: 'text', index: i, source: 'text_layer',
      content: [{ type: 'text', content: t }],
    })),
  };
}

export function signalsOf(rec) {
  return {
    text_chars: rec?.chars ?? 0,
    images: rec?.images ?? 0,
    image_coverage: rec?.image_coverage ?? null,
    image_coverage_unknown: rec?.image_coverage_unknown ?? false,
    page_area: rec?.page_area ?? null,
  };
}

export function runsOf(pages, maxLen) {
  const sorted = [...new Set(pages)].sort((a, b) => a - b);
  const runs = [];
  let cur = [];
  for (const pg of sorted) {
    if (cur.length && (pg !== cur[cur.length - 1] + 1 || cur.length >= maxLen)) { runs.push(cur); cur = []; }
    cur.push(pg);
  }
  if (cur.length) runs.push(cur);
  return runs;
}

// S2 (G3): merge strategy for image_dominant pages. The flash page is kept
// INTACT (tables/formulas included); only basic TEXT blocks that are not
// duplicates (normalized comparison) are appended, tagged source:
// 'basic_ocr' — and only when basic adds >= 2x the flash text (otherwise
// basic_not_better: the basic result is discarded).
export function mergeImageDominantPage(flashPage, basicShard) {
  const flashChars = nonWhitespaceCount(pageTextOf(flashPage));
  const basicChars = nonWhitespaceCount(pageTextOf(basicShard));
  const reasons = [];
  if (basicChars < flashChars * 2) {
    reasons.push({ reason: 'basic_not_better', merge: 'flash_only', flash_chars: flashChars, basic_chars: basicChars });
    return { page: flashPage, reasons };
  }
  const norm = (s) => String(s ?? '').replace(/\s+/g, '').toLowerCase();
  const seen = new Set((flashPage.blocks ?? []).map((b) => norm(extractBlockText(b))));
  const extra = [];
  for (const b of basicShard.blocks ?? []) {
    if (/table|equation/i.test(b.type ?? '')) continue; // tables/formulas: flash wins
    const txt = extractBlockText(b);
    const key = norm(txt);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    extra.push({ ...b, source: 'basic_ocr' });
  }
  if (extra.length) {
    reasons.push({ reason: 'image_dominant', merge: 'append_basic_ocr', appended: extra.length });
    return { page: { ...flashPage, blocks: [...(flashPage.blocks ?? []), ...extra] }, reasons };
  }
  reasons.push({ reason: 'image_dominant', merge: 'flash_only' });
  return { page: flashPage, reasons };
}

// S2-C3: needs_ocr append merge — the flash page carries SOME real text
// (e.g. a cover title) but not enough; keep ALL flash blocks (tables/
// formulas included) and append only non-duplicate basic text blocks.
export function mergeAppendBasicText(flashPage, basicShard) {
  const norm = (s) => String(s ?? '').replace(/\s+/g, '').toLowerCase();
  const seen = new Set((flashPage.blocks ?? []).map((b) => norm(extractBlockText(b))));
  const extra = [];
  for (const b of basicShard.blocks ?? []) {
    if (/table|equation/i.test(b.type ?? '')) continue; // tables/formulas: flash wins
    const txt = extractBlockText(b);
    const key = norm(txt);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    extra.push({ ...b, source: 'basic_ocr' });
  }
  if (!extra.length) return { page: flashPage, appended: 0, outcome: 'flash_only' };
  return { page: { ...flashPage, blocks: [...(flashPage.blocks ?? []), ...extra] }, appended: extra.length, outcome: 'append_basic_ocr' };
}

export function publicMeta(meta) {
  const { page_areas, ...rest } = meta;
  return rest;
}

// ---------------------------------------------------------------------------
// main entry
// ---------------------------------------------------------------------------

/**
 * routeDocument — facade-level entry for one parse request.
 * @param {object} a
 * @param {number} a.fd            open O_RDONLY fd for the validated realpath
 * @param {object} a.st            fstat of that fd (size/dev/ino/mtime/ctime)
 * @param {string} a.realpath      validated real path
 * @param {string} a.filename      display name
 * @param {object} a.format        detectFormat() result
 * @param {string} a.tier          'auto' (default) | 'flash' | 'basic'
 * @param {string} a.rangeSpec     'all' (default) | 'N' | 'N-M' | 'N-M,P' | 'rN'
 * @param {string} a.configHash    config.yaml sha256
 * @param {string|null} a.modelBundleHash
 * @param {function} [a.progress]  progress(msg)
 * @param {number} [a.maxBytes]    size cap (bytes), checked against a.st
 * @param {DocSession} [a.session] reuse a caller's session (not closed here)
 * @param {number|null} [a.deadline]  epoch ms; unstarted chunks become pending
 * @param {number} [a.priority]    PRIORITY.interactive (default) | background
 */
export async function routeDocument(a) {
  const tier = a.tier ?? 'auto';
  if (!['auto', 'flash', 'basic', 'full'].includes(tier)) {
    throw new DocError('INVALID_TIER', `quality must be full (legacy auto|flash|basic map to full), got ${tier}`);
  }
  const { format } = a;
  if (a.quality !== undefined && a.quality !== "full") throw new DocError("INVALID_TIER", "quality must be full");
  const maxBytes = a.maxBytes ?? 200 * 1024 * 1024;
  if (a.st.size > maxBytes) {
    throw new DocError('TOO_LARGE', `${a.st.size} bytes exceeds limit ${maxBytes}`);
  }
  const own = !a.session;
  const session = a.session ?? new DocSession(
    { fd: a.fd, st: a.st, realpath: a.realpath, filename: a.filename, format: a.format },
    { progress: a.progress, signal: a.signal },
  );
  // A.2: every exit path releases the job scratch (staged input included).
  try {
    const result=await routeCore(a, session, format.flashOnly ? 'flash' : tier);
    if (!format.flashOnly) return result;
    const pages=result.middle.pages.map(p=>p.page_idx+1);
    return {...result,quality_profile:'full',tier_requested:'full',engine:'docvortex-native',compute_device:'local_deterministic',
      pages_by_tier:{full:pages},page_tiers:Object.fromEntries(pages.map(p=>[p,'full']))};
  } finally {
    if (own) await session.close();
  }
}

/** Every requested PDF/image page is GPU-parsed. Native text remains auxiliary evidence only. */
async function routeFull(a, session) {
  const isPdf = a.format.format === 'pdf';
  if (a.rangeSpec && a.rangeSpec !== 'all' && !isPdf) throw new DocError('INVALID_RANGE', 'page range requires PDF');
  const meta = isPdf ? await ensurePdfMeta(session) : null;
  const pages = isPdf ? (a.rangeSpec && a.rangeSpec !== 'all' ? parsePageRange(a.rangeSpec, meta.page_count).pages
    : Array.from({length:meta.page_count}, (_,i) => i+1)) : [1];
  const sha = await session.sha256();
  const key = computeCacheKey({sourceSha256:sha, mineruVersion:'opencode-rag-full-v1', tier:'full',
    configHash:a.configHash, modelBundleHash:a.modelBundleHash});
  const warnings = [];
  const parsed = await ensureBasic({session, basicKey:key, pages, isPdf, sourceSha256:sha,
    priority:a.priority ?? PRIORITY.interactive, deadline:a.deadline ?? null,
    progress:a.progress ?? session.progress, warnings});
  // A deadline never silently substitutes native text for unparsed pages.
  const complete = pages.filter(pg => !parsed.pending.includes(pg));
  if (!complete.length) throw new DocError('QUALITY_PENDING', 'Full V100 parsing has not completed any requested page; retry the requested range',
    {job:session.jobId, quality_profile:'full', pending_pages:parsed.pending});
  const shards = await Promise.all(complete.map(pg => readShardFile(key, pg-1)));
  if (shards.some(p => !p)) throw new DocError('PARSE_FAILED', 'Full parse is missing a requested page');
  const document = await readJson(path.join(artifactDir(key), 'document.json'), null);
  const middle = {metadata:document?.metadata ?? {}, extensions:document?.extensions ?? {}, pages:shards};
  await upsertSourceRecord(sha, {filename:a.filename,format:a.format.format,sizeBytes:a.st.size,realpath:a.realpath,
    dev:a.st.dev,ino:a.st.ino,mtimeNs:a.st.mtimeNs,ctimeNs:a.st.ctimeNs});
  return {ok:true, job:session.jobId, document_id:`doc:${sha.slice(0,16)}`, source_sha256:sha,
    filename:a.filename,format:a.format.format,ext:a.format.ext,page_count:meta?.page_count ?? 1,
    quality_profile:'full',engine:middle.metadata.engine ?? 'unknown',compute_device:middle.metadata.compute_device ?? 'unknown',parser_pipeline:middle.metadata.parser ?? a.modelBundleHash,
    remote_job_id:middle.metadata.remote_job ?? null, remote_job_ids:[...new Set(shards.map(p=>p.provenance?.remote_job).filter(Boolean))], model_versions:middle.metadata.model_versions ?? {},gpu_execution:middle.metadata.gpu_execution ?? null, tier_requested:'full', requested_pages:pages,
    pages_by_tier:{full:complete,basic:complete,flash:null,text:[]},page_tiers:Object.fromEntries(complete.map(pg=>[pg,'full'])),
    pages_needing_ocr:[],fallback:{triggered:false,reasons:[]},requires_visual_fallback:complete,
    pending_pages:parsed.pending,flash_failed_pages:[],page_signals:null,pdf_meta:meta ? publicMeta(meta) : null,
    middle,index:buildParseIndex(middle),cache:{full:{key,pages_parsed:parsed.parsedNow},basic:{key,pages_parsed:parsed.parsedNow},flash:null},
    warnings:[...warnings,...session.warnings,...(parsed.pending.length ? ['Full parsing pending; no native-text replacement was returned.'] : [])],
    started_at:nowIso()};
}

async function routeCore(a, session, tier) {
  checkCancelled(session.signal);
  if (["pdf", "image"].includes(a.format.format)) return routeFull(a, session);
  const { format } = a;
  const isPdf = format.format === 'pdf';
  const isImage = format.format === 'image';
  const warnings = [];
  const progress = a.progress ?? session.progress;
  const priority = a.priority ?? PRIORITY.interactive;
  const deadline = a.deadline ?? null;
  const pastDeadline = () => deadline != null && Date.now() > deadline;

  if (a.rangeSpec && a.rangeSpec !== 'all' && !format.pageRangeAllowed) {
    throw new DocError('INVALID_RANGE', 'page range is only supported for PDF files');
  }

  // --- PDF: poppler layer (meta + signals/text for the requested pages) ---------
  let meta = null;
  let pageCount = null;
  let requestedPages = null;
  let pre = null; // Map<page, pdfstore record>
  if (isPdf) {
    meta = await ensurePdfMeta(session);
    pageCount = meta.page_count;
    requestedPages = a.rangeSpec && a.rangeSpec !== 'all'
      ? parsePageRange(a.rangeSpec, pageCount).pages
      : Array.from({ length: pageCount }, (_, i) => i + 1);
    pre = (await ensurePdfPages(session, meta, requestedPages)).records;
  }
  const sourceSha256 = await session.sha256();

  // --- tier plan -----------------------------------------------------------------
  let plan;
  if (tier === 'auto') {
    if (format.flashOnly) plan = { flash: true };
    else if (isImage) plan = { basic: true, basicReason: 'image_input' };
    else plan = { auto: true };
  } else if (tier === 'flash') {
    plan = { flash: true, explicit: true };
  } else {
    plan = { basic: true, basicReason: 'explicit' };
  }

  const keyFor = (t) => computeCacheKey({
    sourceSha256, mineruVersion: NATIVE_VERSION, tier: t,
    configHash: a.configHash, modelBundleHash: a.modelBundleHash,
  });

  // --- flash ---------------------------------------------------------------------
  // flash always runs with --ocr-mode txt: the only zero-model path. Native
  // text layer only — scanned pages yield no text, which is exactly what the
  // quality gate (needs_ocr) detects.
  const flashKey = plan.auto || plan.flash ? keyFor('flash') : null;
  const flashPages = new Map(); // page -> middle page
  const flashFailed = new Map(); // page -> reason
  const pendingPages = new Set();
  let flashParsedNow = 0;
  let flashDocFailure = null; // non-PDF whole-document failure
  if (flashKey) {
    const produced = await ensureFlash({
      session, format, flashKey, pageCount, want: isPdf ? requestedPages : null,
      sourceSha256, priority, pastDeadline, deadline, progress,
    });
    flashParsedNow = produced.parsedNow;
    flashDocFailure = produced.docFailure;
    for (const pg of produced.pending) pendingPages.add(pg);
    for (const [pg, r] of produced.failed) flashFailed.set(pg, r);
    for (const [pg, page] of produced.pages) flashPages.set(pg, page);
  }

  // --- gate (pdf) -------------------------------------------------------------------
  const fallbackPages = [];
  const gateReasons = [];
  if (isPdf && (plan.auto || plan.flash)) {
    for (const pg of requestedPages) {
      const sig = signalsOf(pre.get(pg));
      const page = flashPages.get(pg);
      if (!page) {
        // flash failed or pending: the text layer serves, unless (auto) it
        // needs OCR or is garbage — then basic
        if (!plan.auto || pendingPages.has(pg)) continue;
        const g = gateFlashPage({
          text: pre.get(pg)?.text ?? '', popplerChars: sig.text_chars, imageCount: sig.images,
          imageCoverage: sig.image_coverage, imageCoverageUnknown: sig.image_coverage_unknown, pageArea: sig.page_area ?? 0,
        });
        const bad = g.reasons.filter((r) => r === 'needs_ocr' || r === 'corrupted_text');
        if (bad.length) {
          fallbackPages.push(pg);
          gateReasons.push({ page: pg, reason: `flash_failed: ${flashFailed.get(pg)}` });
          for (const reason of bad) gateReasons.push({ page: pg, reason });
        }
        continue;
      }
      if (!plan.auto) continue;
      if (sig.image_coverage == null && sig.images > 0) {
        warnings.push(`page ${pg}: image_coverage unavailable for the gate (fail-open to flash)`);
      }
      const g = gateFlashPage({
        text: pageTextOf(page),
        popplerChars: sig.text_chars,
        imageCount: sig.images,
        imageCoverage: sig.image_coverage,
        imageCoverageUnknown: sig.image_coverage_unknown,
        pageArea: sig.page_area ?? 0,
      });
      if (page.remote_decision?.requires_ocr) {
        g.pass = false;
        g.reasons.push(...page.remote_decision.reasons.map((reason) => `v100:${reason}`));
      }
      if (!g.pass) {
        fallbackPages.push(pg);
        for (const reason of g.reasons) gateReasons.push({ page: pg, reason });
      }
    }
    if (flashFailed.size) {
      const byReason = new Map();
      for (const [pg, r] of flashFailed) byReason.set(r, [...(byReason.get(r) ?? []), pg]);
      for (const [r, pgs] of byReason) {
        warnings.push(`flash failed for pages ${serializePages(pgs.sort((x, y) => x - y))} (${r}); served from the text layer${plan.auto ? ' (OCR where it has none)' : ''}`);
      }
    }
    // explicit flash with nothing usable at all: surface the failure
    if (plan.flash && requestedPages.every((pg) => flashFailed.has(pg))
        && requestedPages.every((pg) => (pre.get(pg)?.chars ?? 0) === 0)) {
      const first = flashFailed.get(requestedPages[0]);
      throw new DocError(/timed out/.test(first) ? 'TIMEOUT' : 'PARSE_FAILED', `flash failed: ${first}`, { flash_failed: first, job: session.jobId });
    }
  }

  // --- basic --------------------------------------------------------------------
  let basicPagesNeeded = null;
  if (plan.basic) basicPagesNeeded = isPdf ? requestedPages : [1];
  else if (plan.auto && fallbackPages.length) basicPagesNeeded = fallbackPages;

  const basicKey = basicPagesNeeded ? keyFor('basic') : null;
  let basicParsedNow = 0;
  const basicPending = new Set();
  if (basicPagesNeeded && basicPagesNeeded.length) {
    const r = await ensureBasic({
      session, basicKey, pages: basicPagesNeeded, isPdf, sourceSha256, priority, pastDeadline, deadline, progress, warnings,
    });
    basicParsedNow = r.parsedNow;
    for (const pg of r.pending) { basicPending.add(pg); pendingPages.add(pg); }
  }

  // --- acceptance (basic pages) ----------------------------------------------------
  const requiresVisual = [];
  const fallback = { triggered: basicPagesNeeded ? basicPagesNeeded.length > 0 : false, reasons: gateReasons };
  const basicShards = new Map();
  if (basicPagesNeeded) {
    for (const pg of basicPagesNeeded) {
      if (basicPending.has(pg)) continue;
      const shard = await readShardFile(basicKey, pg - 1);
      if (!shard) {
        requiresVisual.push(pg);
        fallback.reasons.push({ page: pg, reason: 'basic_missing_shard' });
        continue;
      }
      basicShards.set(pg, shard);
      const chars = nonWhitespaceCount(pageTextOf(shard));
      if (!acceptBasicPage({ basicChars: chars, blockCount: shard.blocks?.length ?? 0 })) {
        requiresVisual.push(pg);
        fallback.reasons.push({ page: pg, reason: 'basic_accept_failed' });
      }
    }
  }

  // --- merge ------------------------------------------------------------------------
  const pageTiers = {};
  let middlePages = [];
  let docMeta = null;
  if (isPdf) {
    // S2 (G3): merge strategy BY REASON. needs_ocr pages (no text layer)
    // are replaced wholesale by basic; image_dominant pages (a text layer IS
    // present) keep ALL flash blocks and only append non-duplicate basic text.
    const strategyByPage = {};
    for (const gr of gateReasons) {
      if (gr.reason === 'image_dominant' && strategyByPage[gr.page] === undefined) strategyByPage[gr.page] = 'image_dominant';
      else if (gr.reason === 'needs_ocr') strategyByPage[gr.page] = 'needs_ocr'; // wins over image_dominant
    }
    for (const pg of requestedPages) {
      const flashPage = flashPages.get(pg);
      const shard = basicShards.get(pg);
      if (shard) {
        pageTiers[pg] = 'basic';
        if (flashPage && strategyByPage[pg] === 'image_dominant') {
          const merged = mergeImageDominantPage(flashPage, shard);
          middlePages.push(merged.page);
          for (const fr of merged.reasons) fallback.reasons.push({ page: pg, ...fr });
          continue;
        }
        // needs_ocr: basic replaces the page — unless the flash page carries
        // some real text (e.g. a cover title): keep it, append basic (S2-C3)
        if (flashPage && nonWhitespaceCount(pageTextOf(flashPage)) > 0) {
          const merged = mergeAppendBasicText(flashPage, shard);
          middlePages.push(merged.page);
          fallback.reasons.push({ page: pg, reason: 'needs_ocr', merge: merged.outcome, appended: merged.appended });
          continue;
        }
        middlePages.push(shard);
        continue;
      }
      if (flashPage) {
        pageTiers[pg] = 'flash';
        middlePages.push(flashPage);
        continue;
      }
      pageTiers[pg] = 'text';
      middlePages.push(textLayerPage(pre.get(pg) ?? { page: pg, blocks: [] }));
    }
    docMeta = {
      metadata: { document: { page_count: pageCount, title: meta.title ?? null } },
      extensions: { mineru: { tier, parse_mode: plan.basic ? 'auto' : 'txt', basic_pages: basicPagesNeeded ?? [] } },
    };
  } else if (plan.basic) {
    for (const pg of basicPagesNeeded) {
      const shard = basicShards.get(pg);
      if (shard) { middlePages.push(shard); pageTiers[pg] = 'basic'; }
    }
    docMeta = await readJson(path.join(artifactDir(basicKey), 'document.json'), null);
  } else {
    if (flashDocFailure) {
      throw new DocError(flashDocFailure.timedOut ? 'TIMEOUT' : 'PARSE_FAILED', `flash failed: ${flashDocFailure.message}`, { flash_failed: flashDocFailure.message, job: session.jobId });
    }
    middlePages = [...flashPages.entries()].sort((x, y) => x[0] - y[0]).map(([pg, page]) => { pageTiers[pg] = 'flash'; return page; });
    docMeta = await readJson(path.join(artifactDir(flashKey), 'document.json'), null);
  }
  if (!middlePages.length) {
    throw new DocError('PARSE_FAILED', 'no parse result produced', { job: session.jobId });
  }
  const middle = {
    metadata: docMeta?.metadata ?? { document: { page_count: pageCount ?? middlePages.length } },
    extensions: docMeta?.extensions ?? {},
    pages: middlePages,
  };

  const index = buildParseIndex(middle);
  await upsertSourceRecord(sourceSha256, {
    filename: a.filename, format: format.format, sizeBytes: a.st.size,
    realpath: a.realpath, dev: a.st.dev, ino: a.st.ino,
    mtimeNs: a.st.mtimeNs, ctimeNs: a.st.ctimeNs,
  });
  for (const w of session.warnings) if (!warnings.includes(w)) warnings.push(w);
  if (pendingPages.size) {
    warnings.push(`layout analysis pending for pages ${serializePages([...pendingPages].sort((x, y) => x - y))} (time budget); text layer served meanwhile`);
  }

  const flashStatus = !flashKey ? null
    : flashDocFailure ? 'failed'
      : flashParsedNow > 0 ? 'parsed'
        : flashFailed.size && !flashPages.size ? 'failed'
          : 'cached';
  const tierPages = (t) => Object.entries(pageTiers).filter(([, v]) => v === t).map(([k]) => Number(k));
  const staged = session.staged ? await session.stage() : null;

  return {
    ok: true,
    job: session.jobId,
    document_id: `doc:${sourceSha256.slice(0, 16)}`,
    source_sha256: sourceSha256,
    filename: a.filename,
    format: format.format,
    ext: format.ext,
    page_count: isPdf ? pageCount : (middle.metadata?.document?.page_count ?? null),
    tier_requested: tier,
    requested_pages: requestedPages,
    pages_by_tier: {
      flash: flashStatus,
      basic: basicPagesNeeded,
      text: isPdf ? tierPages('text') : null,
    },
    page_tiers: pageTiers,
    pages_needing_ocr: fallbackPages,
    fallback,
    requires_visual_fallback: requiresVisual,
    pending_pages: [...pendingPages].sort((x, y) => x - y),
    flash_failed_pages: [...flashFailed.keys()].sort((x, y) => x - y),
    // per-page poppler signals (PDF only): {text_chars, images,
    // image_coverage, ...} — consumed by document_read view=auto
    page_signals: isPdf ? Object.fromEntries(requestedPages.map((pg) => [pg, signalsOf(pre.get(pg))])) : null,
    pdf_meta: meta ? publicMeta(meta) : null,
    middle,
    index,
    cache: {
      flash: flashKey ? { key: flashKey, hit: flashParsedNow === 0 && !flashDocFailure && !flashFailed.size && !pendingPages.size, pages_parsed: flashParsedNow } : null,
      basic: basicKey ? { key: basicKey, pages_parsed: basicParsedNow } : null,
    },
    warnings,
    staged_bytes: staged?.bytes ?? null,
    started_at: nowIso(),
  };
}

// ---------------------------------------------------------------------------
// flash production
// ---------------------------------------------------------------------------

// Next chunk length: the throughput-sized chunk, shrunk to what still fits
// before the deadline (0 = nothing fits, leave the rest pending).
async function nextChunkLen(tier, size, deadline) {
  if (deadline == null) return size;
  return Math.min(size, await fitPages(tier, deadline - Date.now()));
}

async function ensureFlash({ session, format, flashKey, pageCount, want, sourceSha256, priority, pastDeadline, deadline, progress }) {
  const isPdf = format.format === 'pdf';
  const out = { pages: new Map(), failed: new Map(), pending: [], parsedNow: 0, docFailure: null };
  if (!isPdf) {
    // non-PDF flash is whole-document: cached when the manifest says full
    const man = await readJson(path.join(artifactDir(flashKey), 'manifest.json'), null);
    if (!flashManifestCurrent(man, format.format)) {
      try {
        await withSlot('flash', priority, () => runFlashChunk({ session, format, flashKey, pageCount: null, pages: null, sourceSha256, progress, out }), session.signal);
      } catch (e) {
        if (!(e instanceof FlashJobFailed)) throw e;
        out.docFailure = { message: e.message, timedOut: e.timedOut };
        return out;
      }
    }
    for (const idx of await cachedShardPages(flashKey)) out.pages.set(idx + 1, await readShardFile(flashKey, idx));
    return out;
  }
  const have = new Set(await cachedShardPages(flashKey));
  const failed = new Set(await failedShardPages(flashKey));
  const missing = want.filter((pg) => !have.has(pg - 1) && !failed.has(pg - 1));
  if (missing.length) {
    const size = await chunkPages('flash');
    const queue = runsOf(missing, size);
    while (queue.length) {
      let run = queue.shift();
      const n = await nextChunkLen('flash', size, deadline);
      if (n < 1) { out.pending.push(...run, ...queue.flat()); break; }
      if (run.length > n) { queue.unshift(run.slice(n)); run = run.slice(0, n); }
      await withSlot('flash', priority, async () => {
        // another producer may have written some of these meanwhile
        const now = new Set(await cachedShardPages(flashKey));
        const still = run.filter((pg) => !now.has(pg - 1));
        if (still.length) await produceFlashRun({ session, format, flashKey, pageCount, pages: still, sourceSha256, progress, pastDeadline, out });
      }, session.signal);
    }
  }
  const pending = new Set(out.pending);
  for (const pg of want) {
    if (pending.has(pg)) continue;
    const shard = await readShardFile(flashKey, pg - 1);
    if (shard) { out.pages.set(pg, shard); continue; }
    const marker = await readFailedMarker(flashKey, pg - 1);
    if (marker) out.failed.set(pg, marker.reason);
  }
  return out;
}

// One contiguous run; on failure bisect (each half re-checked against the
// deadline) down to single pages, which are recorded as failed.
async function produceFlashRun(ctx) {
  const { pages, flashKey, pastDeadline, out } = ctx;
  try {
    await runFlashChunk(ctx);
  } catch (e) {
    if (!(e instanceof FlashJobFailed)) throw e;
    if (pages.length === 1) {
      await writeFailedMarker(flashKey, pages[0] - 1, e.message);
      return;
    }
    const mid = Math.ceil(pages.length / 2);
    for (const half of [pages.slice(0, mid), pages.slice(mid)]) {
      if (pastDeadline()) { out.pending.push(...half); continue; }
      await produceFlashRun({ ...ctx, pages: half });
    }
  }
}

async function runFlashChunk({ session, format, flashKey, pageCount, pages, sourceSha256, progress, out }) {
  const isPdf = format.format === 'pdf';
  const isOoxml = OOXML_FORMATS.has(format.format);
  const staged = await session.stage();
  const full = !isPdf || pages.length === pageCount;
  // OOXML facts (v3): xlsx pages come from the package itself (flash drops
  // uncached formula cells and collapses sheets); docx/pptx flash pages get
  // the revisions / comments / notes flash does not keep (ooxml.js)
  let facts = null;
  let factsError = null;
  if (isOoxml) {
    try { facts = await ooxmlFacts({ stagedPath: staged.staged, sha256: sourceSha256, ext: format.ext, signal: session.signal }); }
    catch (e) { if (e?.code === 'CANCELLED') throw e; factsError = e?.message ?? String(e); }
  }
  let middle;
  let ooxmlWarnings = [];
  if (facts?.format === 'xlsx') {
    progress('xlsx: sheets, formulas and charts from the package');
    const built = xlsxPages(facts);
    middle = { metadata: { document: { page_count: built.pages.length } }, extensions: { ooxml: built.summary }, pages: built.pages };
  } else {
    progress(isPdf
      ? `flash parse ${full ? '(full document)' : `pages ${serializePages(pages)}`}`
      : `flash parse (${format.format})`);
    const res = await runParseJob({
      jobId: session.jobId, ext: session.ext, tier: 'flash', ocrMode: 'txt', signal: session.signal,
      pages: isPdf && !full ? serializePages(pages) : null,
    });
    const label = isPdf ? ` (pages ${serializePages(pages)})` : '';
    if (res.timedOut) throw new FlashJobFailed(`flash timed out after ${TIMEOUTS_MS.flash} ms${label}`, { timedOut: true });
    if (res.exitCode !== 0) throw new FlashJobFailed(`flash rc=${res.exitCode}${label}`);
    try { middle = await readMiddleJson(res.outputDir); } catch { throw new FlashJobFailed(`flash output missing or schema mismatch${label}`); }
    const docFail = flashDocumentLevelFailure({
      exitCode: 0,
      middleJsonOk: true,
      pdfinfoPages: isPdf ? pageCount : null,
      middlePageCount: middle.metadata?.document?.page_count ?? null,
      middlePagesLength: middle.pages.length,
      requestedCount: isPdf && !full ? pages.length : null,
    });
    if (docFail) throw new FlashJobFailed(`${docFail}${label}`);
    if (isPdf) recordRun('flash', pages.length, res.record?.duration_ms ?? 0);
    if (facts?.format === 'docx' || facts?.format === 'pptx') {
      const folded = facts.format === 'docx' ? foldDocx(middle.pages, facts) : foldPptx(middle.pages, facts);
      middle = { ...middle, pages: folded.pages, extensions: { ...(middle.extensions ?? {}), ooxml: folded.summary } };
      ooxmlWarnings = folded.warnings ?? [];
    }
  }
  if (isOoxml && factsError) {
    middle = { ...middle, extensions: { ...(middle.extensions ?? {}), ooxml: { format: format.format, error: factsError } } };
  }
  if (ooxmlWarnings.length) {
    middle = { ...middle, extensions: { ...(middle.extensions ?? {}), ooxml: { ...middle.extensions.ooxml, warnings: ooxmlWarnings } } };
  }
  // whole-document formats: drop shards of an older parse (page counts differ)
  if (!isPdf) await fs.rm(path.join(artifactDir(flashKey), 'pages'), { recursive: true, force: true });
  for (const page of middle.pages) await writeShardFile(flashKey, page.page_idx ?? 0, page);
  const docFile = path.join(artifactDir(flashKey), 'document.json');
  if (!isPdf || !(await readJson(docFile, null))) {
    await atomicWriteFile(docFile, JSON.stringify({ metadata: middle.metadata, extensions: middle.extensions }));
  }
  const cached = await cachedShardPages(flashKey);
  await writePageManifest(flashKey, {
    tier: 'flash', source_sha256: sourceSha256, page_count: isPdf ? pageCount : middle.pages.length,
    pages_parsed: cached.length, full: isPdf ? cached.length === pageCount : true,
    ...(isOoxml ? { ooxml: OOXML_FACTS_VERSION } : {}),
  });
  out.parsedNow += middle.pages.length;
}

// ---------------------------------------------------------------------------
// basic production (v1 semantics; per-page shards, deadline-aware)
// ---------------------------------------------------------------------------

async function ensureBasic({ session, basicKey, pages, isPdf, sourceSha256, priority, deadline, progress, warnings }) {
  const have = new Set(await cachedShardPages(basicKey));
  const missing = pages.filter((pg) => !have.has(pg - 1));
  const out = { parsedNow: 0, pending: [] };
  if (!missing.length) return out;
  const batches = [];
  for (let i = 0; i < missing.length; i += BASIC_BATCH) batches.push(missing.slice(i, i + BASIC_BATCH));
  for (let bi = 0; bi < batches.length; bi++) {
    let batch = batches[bi];
    const n = await nextChunkLen('basic', BASIC_BATCH, deadline);
    if (n < 1) { out.pending.push(...batches.slice(bi).flat()); break; }
    if (batch.length > n) { batches.splice(bi + 1, 0, batch.slice(n)); batch = batch.slice(0, n); }
    await withSlot('basic', priority, async () => {
      const now = new Set(await cachedShardPages(basicKey));
      const still = batch.filter((pg) => !now.has(pg - 1));
      if (!still.length) return;
      await session.stage();
      progress(`full V100 batch ${bi + 1}/${batches.length}: pages ${serializePages(still)}`);
      // -p is PDF-only (MinerU 4.0.7 rejects page ranges for other formats);
      // basic uses --ocr-mode auto (per-doc classify: txt for electronic
      // pages, ocr for scanned).
      const res = await runParseJob({
        jobId: session.jobId, ext: session.ext, tier: 'basic', ocrMode: 'auto', signal: session.signal,
        pages: isPdf ? serializePages(still) : null,
      });
      if (res.timedOut || res.exitCode !== 0) {
        const reason=res.timedOut ? `full parse timed out after ${TIMEOUTS_MS.basic} ms` : `full parse failed rc=${res.exitCode}`;
        for (const pg of still) await writeFailedMarker(basicKey,pg-1,reason);
        throw new DocError(res.timedOut ? 'TIMEOUT':'PARSE_FAILED', `${reason} (page ${still[0]})`);
      }
      if (isPdf) recordRun('basic', still.length, res.record?.duration_ms ?? 0);
      const middle = await readMiddleJson(res.outputDir);
      for (const bpg of still) {
        const page = isPdf ? middle.pages.find((pp) => pp.page_idx === bpg - 1) : middle.pages[0];
        if (!page) throw new DocError('PARSE_FAILED', `Full parser omitted requested page ${bpg}`);
        await writeShardFile(basicKey, bpg - 1, {...page,provenance:middle.metadata});
        out.parsedNow += 1;
      }
      const docFile = path.join(artifactDir(basicKey), 'document.json');
      if (!(await readJson(docFile, null))) {
        await atomicWriteFile(docFile, JSON.stringify({ metadata: middle.metadata, extensions: middle.extensions }));
      }
      await writePageManifest(basicKey, { tier: 'basic', source_sha256: sourceSha256, pages_parsed: (await cachedShardPages(basicKey)).length });
    }, session.signal);
  }
  const pending = new Set(out.pending);
  const have2 = new Set(await cachedShardPages(basicKey));
  const incomplete = pages.filter((pg) => !pending.has(pg) && !have2.has(pg - 1));
  if (incomplete.length) throw new DocError('PARSE_FAILED', `basic shards incomplete for pages ${serializePages(incomplete)}`);
  return out;
}
