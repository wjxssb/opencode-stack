// Semantic retrieval (v3): multilingual-e5-small (int8 ONNX) on the CPU, in
// the read sandbox with the MinerU venv's onnxruntime + tokenizers — model-
// agnostic, local, no GPU. document_search fuses it with BM25:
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
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { CAS, VENV, jobPaths } from './paths.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { runChild, mkdirp, newJobId, atomicWriteFile } from './util.js';
import { cleanupJob } from './runner.js';

export const MODEL_DIR = process.env.OPENCODE_DOCUMENT_EMBED_MODEL ?? path.join(os.homedir(), 'ai', 'models', 'multilingual-e5-small-onnx');
export const MODEL_ID = 'e5s-int8-761b726';
const DIM = 384;
const RRF_K = 60;
const MAX_TEXT = 2000;            // characters sent per block (the model truncates at 512 tokens)
const BATCH_TEXTS = 256;          // texts per sandbox job
const THREADS = () => Number(process.env.OPENCODE_DOCUMENT_EMBED_THREADS) || 4;
const STORE = path.join(CAS, 'emb', MODEL_ID);
const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT = path.join(HERE, '..', 'scripts', 'embed.py');

export function semanticAvailable() {
  return fsSync.existsSync(path.join(MODEL_DIR, 'onnx', 'model_quantized.onnx')) && fsSync.existsSync(path.join(MODEL_DIR, 'tokenizer.json'));
}

const textHash = (t) => crypto.createHash('sha1').update(String(t).slice(0, MAX_TEXT)).digest('hex').slice(0, 20);

/** Embed texts in the sandbox. Returns Float32Array[] (L2-normalised). */
export async function embedTexts(texts, { query = false } = {}) {
  const jobId = newJobId('doc-emb');
  const p = jobPaths(jobId);
  try {
    await mkdirp(path.join(p.work, 'out'));
    await fs.copyFile(SCRIPT, path.join(p.work, 'embed.py'));
    await fs.writeFile(path.join(p.work, 'in.jsonl'), texts.map((t) => JSON.stringify({ t: String(t).slice(0, MAX_TEXT), q: query })).join('\n') + '\n');
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work', '--ro-bind', VENV, VENV, '--ro-bind', MODEL_DIR, '/model',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: `${VENV}/bin:/usr/bin:/bin`, OMP_NUM_THREADS: String(THREADS()), PYTHONDONTWRITEBYTECODE: '1' }),
      '--', `${VENV}/bin/python`, '/work/embed.py', '/model', '/work/in.jsonl', '/work/out/v.f32', String(THREADS()),
    ], { timeoutMs: 300_000 });
    if (r.code !== 0) throw new Error(`embedding failed rc=${r.code}: ${String(r.stderr).trim().slice(-200)}`);
    const buf = await fs.readFile(path.join(p.work, 'out', 'v.f32'));
    const all = new Float32Array(buf.buffer, buf.byteOffset, buf.length / 4);
    return texts.map((_, i) => all.slice(i * DIM, (i + 1) * DIM));
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

// ---- per-document vector store ------------------------------------------------

const memo = new Map(); // docKey -> Map(hash -> Float32Array)
// a 5000-page book is ~60k vectors (~90 MB); keep few stores in memory
const MEMO_DOCS = 3;

async function loadStore(docKey) {
  if (memo.has(docKey)) return memo.get(docKey);
  const map = new Map();
  try {
    const idx = JSON.parse(await fs.readFile(path.join(STORE, `${docKey}.json`), 'utf8'));
    const buf = await fs.readFile(path.join(STORE, `${docKey}.f32`));
    const all = new Float32Array(buf.buffer, buf.byteOffset, buf.length / 4);
    idx.hashes.forEach((h, i) => map.set(h, all.subarray(i * DIM, (i + 1) * DIM)));
  } catch { /* empty store */ }
  memo.set(docKey, map);
  if (memo.size > MEMO_DOCS) memo.delete(memo.keys().next().value);
  return map;
}

async function saveStore(docKey, map) {
  await mkdirp(STORE);
  const hashes = [...map.keys()];
  const out = new Float32Array(hashes.length * DIM);
  hashes.forEach((h, i) => out.set(map.get(h), i * DIM));
  await atomicWriteFile(path.join(STORE, `${docKey}.f32`), Buffer.from(out.buffer));
  await atomicWriteFile(path.join(STORE, `${docKey}.json`), JSON.stringify({ model: MODEL_ID, dim: DIM, hashes }));
}

/**
 * Vectors for a document's units, embedding what is missing until `deadline`.
 * @returns {{vectors: (Float32Array|null)[], missing: number}}
 */
// measured 2026-09-26 (WEEK2 folder, Ryzen 7 7745HX, 4 threads): 2419 blocks
// in 17.7 s ≈ 137 blocks/s including sandbox start-up
export const EMBED_BLOCKS_PER_SEC = 137;

export async function unitVectors(docKey, units, deadline) {
  const map = await loadStore(docKey);
  const hashes = units.map((u) => textHash(u.text));
  let todo = [...new Set(hashes.filter((h) => !map.has(h)))];
  // a foreground call that cannot finish the document in its budget leaves
  // it all to the background (keyword ranking + the vectors already stored)
  if (deadline != null && todo.length > EMBED_BLOCKS_PER_SEC * Math.max(0, deadline - Date.now()) / 1000) {
    scheduleBackground(docKey, units);
    return { vectors: hashes.map((h) => map.get(h) ?? null), missing: todo.length, deferred: true };
  }
  const byHash = new Map(units.map((u, i) => [hashes[i], u.text]));
  let added = 0;
  while (todo.length && (deadline == null || Date.now() < deadline)) {
    const batch = todo.slice(0, BATCH_TEXTS);
    const vecs = await embedTexts(batch.map((h) => byHash.get(h)));
    batch.forEach((h, i) => map.set(h, vecs[i]));
    todo = todo.slice(batch.length);
    added += batch.length;
    // long background runs checkpoint so a restart loses at most ~5k blocks
    if (added % (BATCH_TEXTS * 20) === 0) await saveStore(docKey, map);
  }
  if (added) await saveStore(docKey, map);
  if (todo.length) scheduleBackground(docKey, units);
  return { vectors: hashes.map((h) => map.get(h) ?? null), missing: todo.length };
}

// one background worker: finishes documents a search left partially embedded
const queue = new Map();
let running = false;
function scheduleBackground(docKey, units) {
  if (process.env.OPENCODE_DOCUMENT_EMBED_BACKGROUND === '0') return;
  queue.set(docKey, units);
  if (running) return;
  running = true;
  setImmediate(async () => {
    try {
      while (queue.size) {
        const [key, us] = queue.entries().next().value;
        queue.delete(key);
        try { await unitVectors(key, us, null); } catch { /* retried on the next search */ }
      }
    } finally { running = false; }
  });
}

export async function queryVector(query) {
  return (await embedTexts([query], { query: true }))[0];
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
