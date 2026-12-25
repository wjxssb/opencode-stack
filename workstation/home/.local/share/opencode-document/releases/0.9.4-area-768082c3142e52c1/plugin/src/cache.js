// Parse cache: content-addressed artifacts keyed by
//   sha256("opencode-document/v1\0" + source_sha256 + "\0" + mineru_version
//          + "\0" + tier + "\0" + config_hash + "\0" + model_bundle_hash
//          + "\0" + facade_schema)
// (hashing the source hash again == hashing original bytes + version +
//  tier + config, per plan §4.4).
//
// Layout (cas/):
//   sources/<sha256>.json      source record (no original bytes)
//   parses/<cache_key>/        manifest.json, document.json,
//                              pages/NNNNNN.json  per-page shards (flash and
//                                                 basic; NNNNNN = page_idx, 0-based)
//                              failed/NNNNNN.json flash pages that failed under
//                                                 this key (not retried)
//   path-index.json            (realpath,dev,ino,size,mtime_ns,ctime_ns) -> sha256
//
// Concurrency: in-process single-flight + O_EXCL file lock with stale
// detection; multiple host processes sharing the cache stay safe because
// artifact writes are atomic (tmp + rename) and readers gate on
// manifest.json (written last).
import fs from 'node:fs/promises';
import path from 'node:path';
import { CAS_SOURCES, CAS_PARSES, PATH_INDEX, LOCKS } from './paths.js';
import {
  sha256Bytes, mkdirp, atomicWriteFile, atomicWriteJson, readJson, nowIso,
} from './util.js';

// Bumped 1 -> 2: the flash ocr-mode contract changed (flash is now always
// --ocr-mode txt, the only zero-model path). Artifacts produced under the old
// implicit default (auto) are invalidated rather than served.
// Bumped 5 -> 6 (v2 page store): flash artifacts are per-page shards instead
// of one whole-document middle.json union; shard names are 6-digit.
export const FACADE_SCHEMA = 8; // V100 native routing and page provenance; preserve old artifacts for rollback.
const LOCK_STALE_MS = 10 * 60 * 1000;
const LOCK_POLL_MS = 250;

export function computeCacheKey({ sourceSha256, mineruVersion, tier, configHash, modelBundleHash, facadeSchema = FACADE_SCHEMA }) {
  if (!/^[0-9a-f]{64}$/.test(sourceSha256 ?? '')) throw new Error('bad sourceSha256');
  const payload = [
    'opencode-document/v1', sourceSha256, String(mineruVersion), String(tier),
    String(configHash), modelBundleHash ? String(modelBundleHash) : 'none', String(facadeSchema),
  ].join('\0');
  return sha256Bytes(payload);
}

// ---- path index (fast re-hash) ---------------------------------------------
const pidx = { map: new Map(), loaded: false };
let persistTimer = null;

async function loadPathIndex() {
  if (pidx.loaded) return;
  const data = await readJson(PATH_INDEX, { schema: 1, entries: {} });
  for (const [k, v] of Object.entries(data.entries ?? {})) pidx.map.set(k, v);
  pidx.loaded = true;
}

function statKey(st, realpath) {
  return `${realpath}|${st.dev}|${st.ino}|${st.size}|${st.mtimeMs}:${st.mtimeNs % 1e6}|${st.ctimeMs}:${st.ctimeNs % 1e6}`;
}

export async function lookupPathIndex(realpath, st) {
  await loadPathIndex();
  return pidx.map.get(statKey(st, realpath)) ?? null;
}

export async function recordPathIndex(realpath, st, sourceSha256, { filename }) {
  await loadPathIndex();
  pidx.map.set(statKey(st, realpath), {
    sha256: sourceSha256,
    filename,
    size: st.size,
    mtime_ns: st.mtimeNs,
    ctime_ns: st.ctimeNs,
    last_used: nowIso(),
  });
  if (persistTimer) return;
  persistTimer = setTimeout(() => {
    persistTimer = null;
    const entries = Object.fromEntries(pidx.map);
    void atomicWriteJson(PATH_INDEX, { schema: 1, entries }).catch(() => {});
  }, 200);
}

// ---- source records ----------------------------------------------------------
export function sourceRecordPath(sha256) {
  return path.join(CAS_SOURCES, `${sha256}.json`);
}

export async function upsertSourceRecord(sha256, { filename, format, sizeBytes, realpath, dev, ino, mtimeNs, ctimeNs }) {
  const existing = await readJson(sourceRecordPath(sha256), null);
  const rec = {
    schema: 1,
    sha256,
    filename,
    format,
    size_bytes: sizeBytes,
    first_seen: existing?.first_seen ?? nowIso(),
    last_seen: nowIso(),
    paths: [...new Set([...(existing?.paths ?? []), realpath])].slice(-8),
    dev, ino, mtime_ns: mtimeNs, ctime_ns: ctimeNs,
  };
  await atomicWriteJson(sourceRecordPath(sha256), rec);
  return rec;
}

// ---- artifacts -----------------------------------------------------------------
export function artifactDir(cacheKey) {
  return path.join(CAS_PARSES, cacheKey);
}

export async function readManifest(cacheKey) {
  return readJson(path.join(artifactDir(cacheKey), 'manifest.json'), null);
}

export async function artifactExists(cacheKey) {
  const man = await readManifest(cacheKey);
  if (!man || !Array.isArray(man.files)) return false;
  for (const f of man.files) {
    try {
      await fs.access(path.join(artifactDir(cacheKey), f.rel));
    } catch {
      return false;
    }
  }
  return true;
}

// Write artifact files, then manifest.json last (readers gate on the manifest).
// `entries` carries manifest entries for pre-existing files (incremental
// artifacts, e.g. basic page shards added one batch at a time) without
// rewriting them; `files` are new files written now.
export async function writeArtifact(cacheKey, { files = [], entries = [], meta = {} }) {
  const dir = artifactDir(cacheKey);
  await mkdirp(dir);
  const allEntries = [...entries];
  for (const f of files) {
    const data = typeof f.data === 'string' ? Buffer.from(f.data, 'utf8') : f.data;
    await atomicWriteFile(path.join(dir, f.rel), data);
    allEntries.push({ rel: f.rel, bytes: data.length, sha256: sha256Bytes(data) });
  }
  if (!allEntries.length) throw new Error('writeArtifact: no files or entries');
  const manifest = { schema: 1, cache_key: cacheKey, created_at: nowIso(), ...meta, files: allEntries };
  await atomicWriteJson(path.join(dir, 'manifest.json'), manifest);
  return manifest;
}

// Per-page shard helpers (page_idx is 0-based absolute, 6-digit padded).
export function shardRel(pageIdx0) {
  return `pages/${String(pageIdx0).padStart(6, '0')}.json`;
}

export function failedRel(pageIdx0) {
  return `failed/${String(pageIdx0).padStart(6, '0')}.json`;
}

async function listIdx(dir) {
  let names = [];
  try { names = await fs.readdir(dir); } catch { return []; }
  const out = [];
  for (const n of names) {
    const m = /^(\d{6})\.json$/.exec(n);
    if (m) out.push(Number(m[1]));
  }
  return out.sort((a, b) => a - b);
}

// page_idx values (0-based) with a shard in the artifact. A shard file
// exists only after its atomic rename, so presence means complete.
export async function cachedShardPages(cacheKey) {
  return listIdx(path.join(artifactDir(cacheKey), 'pages'));
}

// v1 name kept for callers that only deal with basic shards.
export const cachedBasicPages = cachedShardPages;

export async function failedShardPages(cacheKey) {
  return listIdx(path.join(artifactDir(cacheKey), 'failed'));
}

export async function readShardFile(cacheKey, pageIdx0) {
  return readJson(path.join(artifactDir(cacheKey), shardRel(pageIdx0)), null);
}

export async function writeShardFile(cacheKey, pageIdx0, page) {
  await atomicWriteFile(path.join(artifactDir(cacheKey), shardRel(pageIdx0)), JSON.stringify(page));
}

export async function writeFailedMarker(cacheKey, pageIdx0, reason) {
  await atomicWriteJson(path.join(artifactDir(cacheKey), failedRel(pageIdx0)), { page_idx: pageIdx0, reason, at: nowIso() });
}

export async function readFailedMarker(cacheKey, pageIdx0) {
  return readJson(path.join(artifactDir(cacheKey), failedRel(pageIdx0)), null);
}

// Artifact-level record for a per-page artifact (no file list: coverage is
// the pages/ directory). Rewritten after every chunk.
export async function writePageManifest(cacheKey, meta) {
  await mkdirp(artifactDir(cacheKey));
  const manifest = { schema: 2, cache_key: cacheKey, updated_at: nowIso(), ...meta };
  await atomicWriteJson(path.join(artifactDir(cacheKey), 'manifest.json'), manifest);
  return manifest;
}

// ---- locks + single-flight -------------------------------------------------------
const inFlight = new Map();

async function acquireLock(key) {
  await mkdirp(LOCKS);
  const lockPath = path.join(LOCKS, `${key}.lock`);
  for (;;) {
    try {
      const fh = await fs.open(lockPath, 'wx');
      await fh.writeFile(JSON.stringify({ pid: process.pid, started_at: nowIso(), started_ms: Date.now() }));
      await fh.close();
      return async () => {
        try { await fs.rm(lockPath, { force: true }); } catch { /* gone */ }
      };
    } catch (err) {
      if (err.code !== 'EEXIST') throw err;
      try {
        const raw = await fs.readFile(lockPath, 'utf8');
        const rec = JSON.parse(raw);
        if (Date.now() - (rec.started_ms ?? 0) > LOCK_STALE_MS) {
          await fs.rm(lockPath, { force: true });
          continue; // retry immediately
        }
      } catch { /* lock unreadable: treat as live, keep polling */ }
      await new Promise((r) => setTimeout(r, LOCK_POLL_MS));
    }
  }
}

/**
 * In-process single-flight + cross-process O_EXCL file lock, no existence
 * gate. Returns produce()'s value. Use for incremental artifacts (basic page
 * shards) where "the artifact exists" does not mean "this request is done".
 */
export async function withLock(cacheKey, produce) {
  if (inFlight.has(cacheKey)) {
    await inFlight.get(cacheKey);
    return null; // someone else produced; caller re-reads state
  }
  const run = (async () => {
    const release = await acquireLock(cacheKey);
    try {
      return await produce();
    } finally {
      inFlight.delete(cacheKey);
      await release();
    }
  })();
  inFlight.set(cacheKey, run);
  return run;
}

/**
 * Ensure the artifact for cacheKey exists; run produce() (which must write
 * the complete artifact incl. manifest.json via writeArtifact) exactly once
 * across processes for a given key. Returns {hit} — true if the artifact
 * was already present.
 */
export async function withArtifact(cacheKey, produce) {
  if (await artifactExists(cacheKey)) return { hit: true };
  const produced = await withLock(cacheKey, async () => {
    if (await artifactExists(cacheKey)) return { hit: true };
    await produce();
    return { hit: false };
  });
  if (produced != null) return produced;
  return { hit: await artifactExists(cacheKey) };
}

// ---- cache statistics (document_status) --------------------------------------------
export async function cacheStats() {
  const stats = { sources: 0, parse_artifacts: 0, total_bytes: 0, path_index_entries: 0 };
  try {
    for (const e of await fs.readdir(CAS_SOURCES, { withFileTypes: true })) {
      if (e.isFile() && e.name.endsWith('.json')) stats.sources++;
    }
  } catch { /* dir missing */ }
  try {
    for (const key of await fs.readdir(CAS_PARSES, { withFileTypes: true })) {
      if (!key.isDirectory()) continue;
      const man = await readManifest(key.name);
      if (!man) continue;
      stats.parse_artifacts++;
      stats.total_bytes += (man.files ?? []).reduce((n, f) => n + (f.bytes ?? 0), 0) + (man.bytes ?? 0);
    }
  } catch { /* dir missing */ }
  await loadPathIndex();
  stats.path_index_entries = pidx.map.size;
  return stats;
}
