// Output budget in TOKENS of the calling session's model (v2; Claude Code
// parity: Read caps a result at 25 000 tokens — `myr`, overridable with
// CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS; here OPENCODE_DOCUMENT_READ_MAX_TOKENS).
//
// The counter is the model family's offline tokenizer from the OpenCode
// config (`tokenizer.families` in opencode.jsonc: {path, sha256, models}),
// the same files the runtime uses for its context budgets; models without
// one use the weighted estimate divided by its validated floor, so an
// uncalibrated count bounds the worst measured case.
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { loadBpe, weightedCount, VALIDATED_FLOOR } from './tokenizer.js';

export const DEFAULT_READ_MAX_TOKENS = 25_000;

export function readMaxTokens() {
  const v = Number(process.env.OPENCODE_DOCUMENT_READ_MAX_TOKENS);
  return Number.isInteger(v) && v > 0 ? v : DEFAULT_READ_MAX_TOKENS;
}

export const WEIGHTED = {
  id: 'weighted',
  exact: false,
  count: (text) => Math.ceil(weightedCount(text) / VALIDATED_FLOOR),
};

function configPath() {
  if (process.env.OPENCODE_DOCUMENT_TOKENIZER_CONFIG) return process.env.OPENCODE_DOCUMENT_TOKENIZER_CONFIG;
  const base = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config');
  return path.join(base, 'opencode', 'opencode.jsonc');
}

// JSONC (comments + trailing commas), same rules as scripts/register-plugin.mjs
export function parseJsonc(text) {
  let out = '';
  let i = 0;
  let str = false;
  while (i < text.length) {
    const c = text[i];
    if (str) {
      out += c;
      if (c === '\\') { out += text[i + 1] ?? ''; i += 2; continue; }
      if (c === '"') str = false;
      i++;
      continue;
    }
    if (c === '"') { str = true; out += c; i++; continue; }
    if (c === '/' && text[i + 1] === '/') { while (i < text.length && text[i] !== '\n') i++; continue; }
    if (c === '/' && text[i + 1] === '*') { i += 2; while (i < text.length && !(text[i] === '*' && text[i + 1] === '/')) i++; i += 2; continue; }
    out += c;
    i++;
  }
  return JSON.parse(out.replace(/,(\s*[}\]])/g, '$1'));
}

let familiesCache = null; // {file, mtimeMs, families}
async function families() {
  const file = configPath();
  let st;
  try { st = await fs.stat(file); } catch { return {}; }
  if (familiesCache?.file === file && familiesCache.mtimeMs === st.mtimeMs) return familiesCache.families;
  let fam = {};
  try { fam = parseJsonc(await fs.readFile(file, 'utf8'))?.tokenizer?.families ?? {}; } catch { fam = {}; }
  familiesCache = { file, mtimeMs: st.mtimeMs, families: fam };
  return fam;
}

const loaded = new Map(); // key -> Promise<{counter?, reason?}>
const status = new Map(); // family id -> reason (diagnostics)

async function load(id, file, sha256) {
  try {
    const bytes = await fs.readFile(file);
    if (sha256 && crypto.createHash('sha256').update(bytes).digest('hex') !== String(sha256).toLowerCase()) {
      return { reason: 'sha256 mismatch' };
    }
    const bpe = loadBpe(JSON.parse(bytes.toString('utf8')));
    return { counter: { id, exact: true, count: (t) => bpe.count(t) } };
  } catch (e) {
    return { reason: String(e?.message ?? e).slice(0, 160) };
  }
}

/** Counter for "provider/model" (or null): family tokenizer, else weighted. */
export async function counterFor(modelKey) {
  if (!modelKey || typeof modelKey !== 'string') return WEIGHTED;
  const fam = await families();
  const entry = Object.entries(fam).find(([, f]) => Array.isArray(f?.models) && f.models.includes(modelKey));
  if (!entry) return WEIGHTED;
  const [id, f] = entry;
  const file = String(f.path ?? '').startsWith('~/') ? path.join(os.homedir(), f.path.slice(2)) : f.path;
  const key = `${id}\0${file}\0${f.sha256 ?? ''}`;
  if (!loaded.has(key)) loaded.set(key, load(id, file, f.sha256));
  const r = await loaded.get(key);
  if (r.counter) return r.counter;
  status.set(id, r.reason);
  return WEIGHTED;
}

/** {counter, maxTokens} for a tool call, from the session's model (modelcaps). */
export async function budgetFor(caps) {
  const counter = await counterFor(caps?.model && caps.model !== 'static' ? caps.model : null);
  return { counter, maxTokens: readMaxTokens(), tokenizer: counter.id, exact: counter.exact };
}

export function tokenizerDiagnostics() {
  return Object.fromEntries(status);
}
