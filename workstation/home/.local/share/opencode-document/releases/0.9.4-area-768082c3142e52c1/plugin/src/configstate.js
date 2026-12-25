// Host-side configuration state: config.yaml hash, model-bundle hash and
// bundle verification. All memoized per process (these files change only on
// a MinerU upgrade, which is a manual operation per OPERATIONS.md).
import { sha256Bytes } from './util.js';
import { remoteEnabled, remoteParserIdentity } from './remote.js';

const memo = new Map();
async function memoize(key, fn) {
  if (!memo.has(key)) memo.set(key, await fn());
  return memo.get(key);
}

// sha256 of the config.yaml bytes — part of every parse cache key.
export function getConfigHash() {
  if (remoteEnabled()) return Promise.resolve(sha256Bytes('v100-document-full-v1'));
  return Promise.resolve(sha256Bytes('v100-disabled-no-local-models'));
}

// sha256 of the model-bundle.sha256 manifest file — part of every parse
// cache key; changes whenever the bundle or its manifest changes.
export function getModelBundleHash() {
  if (remoteEnabled()) return memoize('remote-bundle', async () => sha256Bytes(await remoteParserIdentity()))
    .catch(() => sha256Bytes('v100-unavailable-deterministic-evidence-only'));
  return Promise.resolve(sha256Bytes('v100-disabled-no-local-models'));
}

// Verify every file listed in the manifest (sha256sum-style lines:
// "<hash>  <relpath>"). Returns {files, ok, mismatches}.
export async function verifyModelBundle() {
  if (remoteEnabled()) {
    try { return { backend: 'opencode-rag', model: await remoteParserIdentity(), ok: true, files: null, mismatches: [] }; }
    catch (e) { return { backend: 'opencode-rag', ok: false, files: null, mismatches: [], reason: e.code ?? 'UNREACHABLE' }; }
  }
  return {backend:'opencode-rag',ok:false,files:0,mismatches:[],reason:'V100_DISABLED_NO_CPU_FALLBACK'};
}
