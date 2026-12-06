// Background indexing (v2): whole-document work that does not fit a tool
// call's time budget continues here, chunk by chunk, at background priority.
//
//   text:<sha>    poppler text layer + signals for every page (cheap;
//                 ~2 ms/page measured) — makes search/cite/inspect complete
//   layout:<sha>  MinerU flash for every page (tables, figures, equations,
//                 titles). Never OCR: basic stays on demand.
//
// Each chunk is persisted by the store it writes (pdfstore pages, flash
// shards), so a task that dies with the process is resumed by the next call
// that starts it again. Tasks reopen the file themselves (fresh O_NOFOLLOW
// fd on the validated realpath) and refuse to continue if its bytes no
// longer hash to the document they were started for.
import { openRealpath } from './open.js';
import { DocSession } from './session.js';
import { routeDocument } from './router.js';
import { runBackground, PRIORITY } from './scheduler.js';
import { chunkPages } from './throughput.js';
import { computeCacheKey, cachedShardPages, failedShardPages } from './cache.js';
import { ensurePdfMeta, ensurePdfPages, cachedPageSet, POPPLER_CHUNK_PAGES } from './pdfstore.js';
import { getConfigHash, getModelBundleHash } from './configstate.js';
import { NATIVE_VERSION } from './paths.js';
import { serializePages } from './util.js';

async function reopen(doc) {
  const o = await openRealpath(doc.realpath);
  return new DocSession(
    { fd: o.fd, st: o.st, realpath: doc.realpath, filename: doc.filename, format: doc.format },
    { expectSha256: doc.sha256 },
  );
}

function chunks(pages, size) {
  const out = [];
  for (let i = 0; i < pages.length; i += size) out.push(pages.slice(i, i + size));
  return out;
}

/** doc: {realpath, filename, format, sha256, pageCount, sessionID?} */
export function startTextIndex(doc) {
  return runBackground(`text:${doc.sha256}`, {
    kind: 'text', document_id: `doc:${doc.sha256.slice(0, 16)}`, filename: doc.filename, path: doc.realpath, sessionID: doc.sessionID,
  }, async (task) => {
    const session = await reopen(doc);
    try {
      const meta = await ensurePdfMeta(session);
      const have = await cachedPageSet(doc.sha256);
      const all = Array.from({ length: meta.page_count }, (_, i) => i + 1);
      const missing = all.filter((pg) => !have.has(pg));
      let done = meta.page_count - missing.length;
      task.progress(done, meta.page_count);
      for (const part of chunks(missing, POPPLER_CHUNK_PAGES)) {
        await ensurePdfPages(session, meta, part);
        done += part.length;
        task.progress(done, meta.page_count, `pages ${serializePages(part)}`);
      }
    } finally {
      await session.close();
    }
  });
}

export async function layoutKeys(sha256) {
  const [configHash, modelBundleHash] = await Promise.all([getConfigHash(), getModelBundleHash()]);
  const key = (tier) => computeCacheKey({ sourceSha256: sha256, mineruVersion: NATIVE_VERSION, tier, configHash, modelBundleHash });
  const full = computeCacheKey({sourceSha256:sha256,mineruVersion:'opencode-rag-full-v1',tier:'full',configHash,modelBundleHash});
  return { flash:key('flash'),basic:full,full,configHash,modelBundleHash };
}

/** Pages (1-based) with a flash shard or a recorded flash failure. */
export async function layoutCoverage(sha256) {
  const keys = await layoutKeys(sha256);
  const done = await cachedShardPages(keys.full);
  const failed = await failedShardPages(keys.full);
  const parsedPages = done.map((i) => i + 1);
  const parsed = new Set(parsedPages);
  const failedPages = failed.map((i) => i + 1).filter((pg) => !parsed.has(pg));
  return { parsed: parsedPages.length, failed: failedPages.length,
    parsed_pages: parsedPages, failed_pages: failedPages,
    covered: new Set([...parsedPages, ...failedPages]) };
}

/** doc: {realpath, filename, format, sha256, pageCount, sessionID?} */
export function startLayoutIndex(doc) {
  return runBackground(`layout:${doc.sha256}`, {
    kind: 'layout', document_id: `doc:${doc.sha256.slice(0, 16)}`, filename: doc.filename, path: doc.realpath, sessionID: doc.sessionID,
  }, async (task) => {
    const session = await reopen(doc);
    try {
      const keys = await layoutKeys(doc.sha256);
      const all = Array.from({ length: doc.pageCount }, (_, i) => i + 1);
      const initial = await layoutCoverage(doc.sha256);
      const attempted = new Set(all.filter((pg) => initial.covered.has(pg)));
      const missing = all.filter((pg) => !initial.covered.has(pg));
      const reportCoverage = async () => {
        const saved = await layoutCoverage(doc.sha256);
        const parsed = new Set(saved.parsed_pages);
        const failed = new Set(saved.failed_pages);
        const parsedPages = all.filter((pg) => parsed.has(pg));
        const failedPages = all.filter((pg) => failed.has(pg));
        const pendingPages = all.filter((pg) => !parsed.has(pg) && !failed.has(pg));
        task.coverage = { status: parsedPages.length === doc.pageCount ? 'complete' : 'partial',
          parsed: parsedPages.length, attempted: attempted.size,
          parsed_pages: parsedPages, failed_pages: failedPages, pending_pages: pendingPages };
        const note = [`layout analyzed ${parsedPages.length}/${doc.pageCount}`, 
          failedPages.length ? `failed pages ${serializePages(failedPages)}` : null,
          pendingPages.length ? `pending pages ${serializePages(pendingPages)}` : null].filter(Boolean).join('; ');
        task.progress(parsedPages.length, doc.pageCount, note);
      };
      await reportCoverage();
      const size = Math.min(8,await chunkPages('basic'));
      for (const part of chunks(missing, size)) {
        await routeDocument({
          fd: null, st: session.st, realpath: doc.realpath, filename: doc.filename, format: doc.format,
          tier: 'full', rangeSpec: serializePages(part),
          configHash: keys.configHash, modelBundleHash: keys.modelBundleHash,
          session, priority: PRIORITY.background,
        }).catch((err) => {
          // pages that failed are recorded by the router; keep going
          task.last_error = `pages ${serializePages(part)}: ${String(err?.message ?? err).slice(0, 160)}`;
        });
        for (const pg of part) attempted.add(pg);
        // A fulfilled router call can contain failed shards or text fallback;
        // only persisted flash page shards count as completed layout analysis.
        await reportCoverage();
      }
    } finally {
      await session.close();
    }
  });
}

/** Notice text for a finished task (index.js sends it via session.synthetic). */
export function completionNotice(t) {
  const what = t.kind === 'layout' ? 'layout analysis (tables, figures, equations, titles)' : 'text layer (search, cite, inspect)';
  const coverage = t.kind === 'layout' ? t.coverage : null;
  const detail = coverage ? [coverage.failed_pages?.length ? `failed pages ${serializePages(coverage.failed_pages)}` : null,
    coverage.pending_pages?.length ? `pending pages ${serializePages(coverage.pending_pages)}` : null].filter(Boolean).join('; ') : '';
  let body;
  if (t.state !== 'done') {
    body = `${what} of ${t.filename} stopped (${t.state}) at ${t.done}/${t.total ?? '?'} pages${t.error ? `: ${t.error}` : ''}${detail ? `. ${detail}` : ''}. Saved pages remain available; a later call resumes missing pages.`;
  } else if (t.kind === 'layout' && !coverage) {
    body = `${what} of ${t.filename} finished; coverage unknown. Check document_inspect before relying on page coverage.`;
  } else if ((coverage && coverage.status !== 'complete') || t.done !== t.total) {
    body = `${what} of ${t.filename} is partial: ${t.done}/${t.total ?? '?'} pages analyzed${coverage ? `; ${coverage.attempted} pages attempted` : ''}${detail ? `. ${detail}` : ''}. Saved pages remain available. Unanalyzed pages require direct page images or another explicit read.`;
  } else {
    body = `${what} of ${t.filename} is complete: ${t.done}/${t.total} pages. ${t.kind === 'layout' ? 'Auxiliary layout index' : 'Text layer index'} is available for all pages.`;
  }
  return `<document-index document="${t.document_id}" kind="${t.kind}" state="${t.state}" path="${t.path ?? ''}">\n${body}\n</document-index>`;
}
