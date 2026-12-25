// document_status payload assembly (plan §4.5).
//
//   versions + enabled/disabled tiers (standard/advanced/vlm/remote are
//   INTENTIONALLY disabled — see OPERATIONS.md)
//   config hash + model-bundle verification (sha256 per file)
//   sandbox selftest (device isolation + no network)
//   cache statistics, recent jobs, per-document parse state
//   load-time scope sweep result + test-hook guard warning
import { libreOffice } from './convert.js';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { NATIVE_VERSION, JOBS, CAS_SOURCES } from './paths.js';
import { FACADE_SCHEMA, computeCacheKey, readManifest, cacheStats } from './cache.js';
import { sandboxSelftest } from './sandbox.js';
import { getConfigHash, getModelBundleHash, verifyModelBundle } from './configstate.js';
import { getTestHookWarning } from './runner.js';
import { openDocument } from './open.js';
import { readJson, sha256File, DocError } from './util.js';
import { cachedShardPages, failedShardPages } from './cache.js';
import { cachedMeta, cachedPageSet } from './pdfstore.js';
import { backgroundTasks } from './scheduler.js';
import { lookupPathIndex } from './cache.js';
import { semanticAvailable } from './semantic.js';
import { wordGeometryAvailable } from './figureocr.js';
import os from 'node:os';
import fsSync from 'node:fs';
import { attachStats, hostReadState } from './hostroute.js';

export const DISABLED_TIERS = {
  standard: 'retired quality tier; use quality=full on V100',
  advanced: 'retired quality tier; use quality=full on V100',
  vlm: 'retired tier name; visual observation uses the current capable model or the existing native vision delegate',
  remote: 'retired tier name; full parsing already executes remotely on V100',
};

export async function recentJobs(n = 10) {
  let entries = [];
  try {
    entries = await fs.readdir(JOBS, { withFileTypes: true });
  } catch {
    return [];
  }
  const rows = [];
  for (const e of entries) {
    if (!e.isFile() || !e.name.endsWith('.json')) continue;
    const f = path.join(JOBS, e.name);
    try {
      const st = await fs.stat(f);
      const rec = await readJson(f, null);
      if (!rec) continue;
      rows.push({ mtimeMs: st.mtimeMs, rec });
    } catch {
      continue;
    }
  }
  rows.sort((a, b) => b.mtimeMs - a.mtimeMs);
  return rows.slice(0, n).map(({ rec }) => ({
    job: rec.job,
    tier: rec.tier,
    ocr_mode: rec.ocr_mode,
    pages: rec.pages,
    exit_code: rec.exit_code,
    timed_out: rec.timed_out,
    duration_ms: rec.duration_ms,
    started_at: rec.started_at,
  }));
}

// Parse state for a document sha under the CURRENT config/bundle hashes:
// per-tier page coverage (v2 per-page stores) + running background tasks.
export async function documentParseState(sourceSha256) {
  const [configHash, modelBundleHash] = await Promise.all([getConfigHash(), getModelBundleHash()]);
  const source = await readJson(path.join(CAS_SOURCES, `${sourceSha256}.json`), null);
  const meta = await cachedMeta(sourceSha256);
  const pageCount = meta?.page_count ?? null;
  const artifacts = {};
  for (const tier of ['full']) {
    const key = computeCacheKey({ sourceSha256, mineruVersion: 'opencode-rag-full-v1', tier, configHash, modelBundleHash });
    const man = await readManifest(key);
    if (!man) continue;
    const pages = (await cachedShardPages(key)).length;
    artifacts[tier] = {
      key,
      full: man.full === true || (pageCount != null && pages === pageCount),
      pages_parsed: pages,
      pages_failed: (await failedShardPages(key)).length,
      updated_at: man.updated_at ?? man.created_at ?? null,
    };
  }
  const text = meta ? (await cachedPageSet(sourceSha256)).size : null;
  return {
    document_id: `doc:${sourceSha256.slice(0, 16)}`,
    sha256: sourceSha256,
    source,
    page_count: pageCount,
    coverage: meta ? { text_layer: text, layout: artifacts.full?.pages_parsed ?? 0, ocr: artifacts.full?.pages_parsed ?? 0, of: pageCount } : null,
    outline_entries: meta?.outline?.length ?? null,
    artifacts,
    background: backgroundTasks(sourceSha256),
  };
}

/**
 * @param {object} [a]
 * @param {string|null} [a.path]        document path for per-doc parse state
 * @param {string|null} [a.job]        job id for full record
 * @param {boolean}     [a.selftest]   run the sandbox selftest (default true)
 * @param {object|null} [a.sweep]      plugin-load scope sweep result
 * @param {string}      [a.locationDir]
 */
// Self-identify the running release: in the deployed layout this file is
// <release>/plugin/src/status.js, so the manifest sits two levels up. In a
// source-tree checkout there is no manifest → source: 'source-tree'.
async function releaseInfo() {
  try {
    const here = fileURLToPath(import.meta.url);
    const manifestPath = path.resolve(path.dirname(here), '..', '..', 'release-manifest.json');
    const m = JSON.parse(await fs.readFile(manifestPath, 'utf8'));
    return { release: m.release, git_sha: m.git_sha, tree_hash: m.tree_hash, source: 'release' };
  } catch {
    return { release: null, git_sha: null, tree_hash: null, source: 'source-tree' };
  }
}

export async function statusPayload(a = {}) {
  const { path: requestedPath = null, job = null, selftest = true, sweep = null, locationDir = process.cwd() } = a;
  const [config_hash, model_bundle_hash] = await Promise.all([getConfigHash(), getModelBundleHash()]);
  const model_bundle = await verifyModelBundle();
  const sandbox = selftest ? await sandboxSelftest() : { ok: true, detail: 'skipped (selftest=false)' };
  const cache = await cacheStats();
  const jobs = await recentJobs(10);
  const warnings = [];
  const hook = getTestHookWarning();
  if (hook) warnings.push(hook);
  if (sweep?.warning) warnings.push(sweep.warning);
  if (attachStats.unrecognized_media) warnings.push(`attachment hook saw ${attachStats.unrecognized_media} media part(s) of an unknown shape (keys ${attachStats.last_unrecognized_keys}); PDF attachments in them are not converted — the host message format changed (src/hostroute.js mediaOf)`);

  let document = null;
  if (requestedPath) {
    try {
      const { fd, realpath, st } = await openDocument(requestedPath, { locationDir });
      await fd.close();
      // path index first (no re-hash of large files); fall back to hashing
      const sha256 = (await lookupPathIndex(realpath, st))?.sha256 ?? await sha256File(realpath);
      document = await documentParseState(sha256);
    } catch (err) {
      if (err instanceof DocError) document = { error: err.code, message: String(err.message).slice(0, 320) };
      else document = { error: 'UNREADABLE', message: String(err.message ?? err).slice(0, 320) };
    }
  }
  let jobRecord = null;
  if (job) {
    jobRecord = await readJson(path.join(JOBS, `${String(job).trim()}.json`), null);
    if (!jobRecord) warnings.push(`job not found: ${job}`);
  }

  return {
    ok: true,
    plugin: 'opencode-document',
    versions: { document_engine: 'opencode-rag', quality_profile:'full', node: process.version, facade_schema: FACADE_SCHEMA },
    release: await releaseInfo(),
    quality_profile:'full', tiers: { enabled: ['full'], compatibility:{basic:'full',auto:'full',flash:'full'}, disabled: DISABLED_TIERS },
    // R-opt capabilities: Office page images / conversions need LibreOffice
    // (headless, sandboxed); everything else works without it
    capabilities: {
      tools: ['document_inspect', 'document_read', 'document_locate', 'document_search', 'document_extract', 'document_cite', 'document_compare', 'document_analyze', 'document_author', 'document_convert', 'document_status'],
      semantic_search: semanticAvailable() ? { backend: 'opencode-rag', state: 'socket-present', model: 'negotiated per request' } : { available: false, reason: 'V100 retrieval socket or credential unavailable' },
      figure_ocr:{available:false,reason:'Standalone figure OCR retired; use existing model vision'},
      word_geometry:{available:wordGeometryAvailable(),engine:'existing V100 layout/OCR',precision:'block_envelope for scans; native PDF text retains word boxes'},
      pandoc: fsSync.existsSync(path.join(os.homedir(), '.local/share/opencode-document/bin/pandoc')),
      host_routing: process.env.OPENCODE_DOCUMENT_HOST_ROUTE === '0' ? 'disabled'
        : `read (Office/EPUB/notebook${hostReadState.pdf === 'host' ? '; PDFs stay with the host read, which renders pages' : hostReadState.pdf === 'non_pdf_models' ? '; PDFs only for models without PDF input' : ''})/webfetch/PDF attachments for models without PDF input → document pipeline`,
      host_read_pdf: hostReadState.pdf,
      attachments: { ...attachStats },
      office_render: await libreOffice().then((lo) => ({ available: lo.available, version: lo.version })).catch(() => ({ available: false, version: null })),
      page_images: 'view=auto attaches images for vision models; view=image on demand',
    },
    config_hash,
    model_bundle_hash,
    model_bundle,
    sandbox: { selftest: sandbox },
    cache,
    recent_jobs: jobs,
    load_sweep: sweep,
    background: backgroundTasks(),
    warnings,
    document,
    job: jobRecord,
  };
}
