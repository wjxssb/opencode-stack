// Host-side configuration state: config.yaml hash, model-bundle hash and
// bundle verification. All memoized per process (these files change only on
// a MinerU upgrade, which is a manual operation per OPERATIONS.md).
import fs from 'node:fs/promises';
import path from 'node:path';
import { CONFIG, MODEL_MANIFEST, MODEL_BASE_DIR } from './paths.js';
import { sha256Bytes } from './util.js';

const memo = new Map();
async function memoize(key, fn) {
  if (!memo.has(key)) memo.set(key, await fn());
  return memo.get(key);
}

// sha256 of the config.yaml bytes — part of every parse cache key.
export function getConfigHash() {
  return memoize('config', async () => sha256Bytes(await fs.readFile(CONFIG)));
}

// sha256 of the model-bundle.sha256 manifest file — part of every parse
// cache key; changes whenever the bundle or its manifest changes.
export function getModelBundleHash() {
  return memoize('bundle', async () => sha256Bytes(await fs.readFile(MODEL_MANIFEST)));
}

// Verify every file listed in the manifest (sha256sum-style lines:
// "<hash>  <relpath>"). Returns {files, ok, mismatches}.
export async function verifyModelBundle() {
  const raw = (await fs.readFile(MODEL_MANIFEST, 'utf8')).trim();
  const lines = raw.split('\n').filter(Boolean);
  const mismatches = [];
  let files = 0;
  for (const line of lines) {
    const m = /^([0-9a-f]{64})\s{1,2}(\S.*)$/.exec(line);
    if (!m) { mismatches.push({ path: line, problem: 'unparseable manifest line' }); continue; }
    const [, hash, rel] = m;
    files++;
    try {
      const actual = await sha256Bytes(await fs.readFile(path.join(MODEL_BASE_DIR, rel)));
      if (actual !== hash) mismatches.push({ path: rel, problem: 'hash mismatch' });
    } catch (err) {
      mismatches.push({ path: rel, problem: `unreadable: ${err.code ?? err.message}` });
    }
  }
  return { files, ok: mismatches.length === 0, mismatches: mismatches.slice(0, 8) };
}
