// Document semantic retrieval uses the existing V100 model service. Its
// vectors are kept in a separate cache for each exact model identity and
// dimension; the old E5 index is never read as a Qwen index.
//   keyword   BM25 only (v2 behaviour)
//   semantic  cosine similarity only
//   hybrid    Reciprocal Rank Fusion of both lists, score Σ 1/(k + rank),
//             k = 60 (Cormack, Clarke & Büttcher, SIGIR 2009 — the constant
//             the RRF paper found robust across collections)
// Claude Projects search their knowledge base semantically; here the same
// works over local folders, with page/block locators on every hit.
//
// Vectors are cached per source document, keyed by a hash of each block's
// text, so a layout-tier upgrade (text layer -> flash blocks) only embeds the
// new texts. What does not fit the call's time budget is embedded by one
// background worker; results say how much of the index is semantic.
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import path from 'node:path';
import { CAS } from './paths.js';
import { mkdirp, atomicWriteFile } from './util.js';
import { remoteEmbed, remoteRerank, remoteEnabled, REMOTE_SOCKET, REMOTE_TOKEN } from './remote.js';

const RRF_K = 60;
const MAX_TEXT = 2000;            // characters sent per block (the model truncates at 512 tokens)
const BATCH_TEXTS = 64;           // server's bulk chunk boundary

export function semanticAvailable() {
  return remoteEnabled() && fsSync.existsSync(REMOTE_SOCKET) && fsSync.existsSync(REMOTE_TOKEN);
}

const textHash = (t) => crypto.createHash('sha1').update(String(t).slice(0, MAX_TEXT)).digest('hex').slice(0, 20);

const storeFor = (space) => path.join(CAS, 'emb', `v100-${crypto.createHash('sha256').update(JSON.stringify([space.model, space.dim])).digest('hex').slice(0, 20)}`);

// ---- per-document vector store ------------------------------------------------

const memo = new Map(); // docKey -> Map(hash -> Float32Array)
// a 5000-page book is ~60k vectors (~90 MB); keep few stores in memory
const MEMO_DOCS = 3;

async function loadStore(docKey, space) {
  const store = storeFor(space);
  const key = `${store}:${docKey}`;
  if (memo.has(key)) return memo.get(key);
  const map = new Map();
  try {
    const idx = JSON.parse(await fs.readFile(path.join(store, `${docKey}.json`), 'utf8'));
    const buf = await fs.readFile(path.join(store, `${docKey}.f32`));
    if (idx.model !== space.model || idx.dim !== space.dim || !Array.isArray(idx.hashes)
        || idx.hashes.some((h) => typeof h !== 'string' || !/^[0-9a-f]{20}$/.test(h))
        || buf.length !== idx.hashes.length * space.dim * 4
        || crypto.createHash('sha256').update(buf).digest('hex') !== idx.sha256) throw new Error('incompatible index');
    idx.hashes.forEach((h, i) => {
      const row = new Float32Array(space.dim);
      for (let j = 0; j < space.dim; j++) {
        row[j] = buf.readFloatLE((i * space.dim + j) * 4);
        if (!Number.isFinite(row[j])) throw new Error('invalid vector');
      }
      map.set(h, row);
    });
  } catch { map.clear(); /* missing or incompatible cache: rebuild, never mix spaces */ }
  memo.set(key, map);
  if (memo.size > MEMO_DOCS) memo.delete(memo.keys().next().value);
  return map;
}

async function saveStore(docKey, space, map) {
  const store = storeFor(space);
  await mkdirp(store);
  const hashes = [...map.keys()];
  const buf = Buffer.alloc(hashes.length * space.dim * 4);
  hashes.forEach((h, i) => map.get(h).forEach((v, j) => buf.writeFloatLE(v, (i * space.dim + j) * 4)));
  await atomicWriteFile(path.join(store, `${docKey}.f32`), buf);
  await atomicWriteFile(path.join(store, `${docKey}.json`), JSON.stringify({ model: space.model, dim: space.dim, hashes, sha256: crypto.createHash('sha256').update(buf).digest('hex') }));
}

/**
 * Vectors for a document's units, embedding what is missing until `deadline`.
 * @returns {{vectors: (Float32Array|null)[], missing: number}}
 */
// measured 2026-09-26 (WEEK2 folder, Ryzen 7 7745HX, 4 threads): 2419 blocks
// in 17.7 s ≈ 137 blocks/s including sandbox start-up
export const EMBED_BLOCKS_PER_SEC = 20; // conservative until measured on the actual V100 workload

export async function unitVectors(docKey, units, deadline, space) {
  const map = await loadStore(docKey, space);
  const hashes = units.map((u) => textHash(u.text));
  let todo = [...new Set(hashes.filter((h) => !map.has(h)))];
  // a foreground call that cannot finish the document in its budget leaves
  // it all to the background (keyword ranking + the vectors already stored)
  if (deadline != null && todo.length > EMBED_BLOCKS_PER_SEC * Math.max(0, deadline - Date.now()) / 1000) {
    scheduleBackground(docKey, units, space);
    return { vectors: hashes.map((h) => map.get(h) ?? null), missing: todo.length, deferred: true };
  }
  const byHash = new Map(units.map((u, i) => [hashes[i], u.text]));
  let added = 0;
  while (todo.length && (deadline == null || Date.now() < deadline)) {
    const batch = todo.slice(0, BATCH_TEXTS);
    const embedded = await remoteEmbed(batch.map((h) => String(byHash.get(h)).slice(0, MAX_TEXT)), { expect: space.model });
    if (embedded.dim !== space.dim) throw Object.assign(new Error('embedding dimension changed'), { code: 'MODEL_MISMATCH' });
    batch.forEach((h, i) => map.set(h, embedded.vectors[i]));
    todo = todo.slice(batch.length);
    added += batch.length;
    // long background runs checkpoint so a restart loses at most ~5k blocks
    if (added % (BATCH_TEXTS * 20) === 0) await saveStore(docKey, space, map);
  }
  if (added) await saveStore(docKey, space, map);
  if (todo.length) scheduleBackground(docKey, units, space);
  return { vectors: hashes.map((h) => map.get(h) ?? null), missing: todo.length };
}

// one background worker: finishes documents a search left partially embedded
const queue = new Map();
let running = false;
function scheduleBackground(docKey, units, space) {
  if (process.env.OPENCODE_DOCUMENT_EMBED_BACKGROUND === '0') return;
  queue.set(`${space.model}:${space.dim}:${docKey}`, { docKey, units, space });
  if (running) return;
  running = true;
  setImmediate(async () => {
    try {
      while (queue.size) {
        const [key, item] = queue.entries().next().value;
        queue.delete(key);
        try { await unitVectors(item.docKey, item.units, null, item.space); } catch { /* retried on the next search */ }
      }
    } finally { running = false; }
  });
}

export async function queryEmbedding(query) {
  const result = await remoteEmbed([String(query).slice(0, MAX_TEXT)], { query: true });
  return { model: result.model, dim: result.dim, vector: result.vectors[0] };
}

export async function rerankCandidates(query, hits) {
  const result = await remoteRerank(String(query).slice(0, 4000), hits.map((h) => String(h.unit.text).slice(0, MAX_TEXT)));
  return { model: result.model, hits: hits.map((h, i) => ({ ...h, rerank: result.scores[i] })).sort((a, b) => b.rerank - a.rerank) };
}

const dot = (a, b) => { let s = 0; for (let i = 0; i < a.length; i++) s += a[i] * b[i]; return s; };

/**
 * Semantic ranking of units across docs: [{doc, unit, cos}] best first.
 * docs: [{meta, units, vectors}]
 */
export function semanticRank(docs, qv, limit) {
  const hits = [];
  for (const d of docs) {
    d.units.forEach((u, i) => {
      const v = d.vectors?.[i];
      if (v) hits.push({ doc: d.meta, unit: u, cos: dot(qv, v) });
    });
  }
  hits.sort((a, b) => b.cos - a.cos);
  return hits.slice(0, limit);
}

/** Reciprocal Rank Fusion of ranked lists of {doc, unit}; returns fused list. */
export function rrfFuse(lists, { k = RRF_K } = {}) {
  const acc = new Map();
  for (const [name, list] of lists) {
    list.forEach((h, r) => {
      const id = `${h.doc.path}\u0000${h.unit.locator ?? h.unit.line}`;
      const cur = acc.get(id) ?? { doc: h.doc, unit: h.unit, score: 0, ranks: {} };
      cur.score += 1 / (k + r + 1);
      cur.ranks[name] = r + 1;
      if (h.cos != null) cur.cos = h.cos;
      if (h.score != null && name === 'keyword') cur.bm25 = h.score;
      acc.set(id, cur);
    });
  }
  return [...acc.values()].sort((a, b) => b.score - a.score);
}
