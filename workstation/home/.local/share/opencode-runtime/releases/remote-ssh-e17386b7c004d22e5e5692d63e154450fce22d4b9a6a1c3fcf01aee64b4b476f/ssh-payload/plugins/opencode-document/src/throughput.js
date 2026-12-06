// Parse-time estimator and time budgets (v2).
//
// MinerU cost is modeled as  duration_ms = a + b * pages  per tier and fitted
// (ordinary least squares) on this host's own job records. Until enough
// records exist the seeds below apply. Seeds were measured on this host
// (Ryzen 7 7745HX, CPU-only sandbox, CPUWeight=20, nice 10), 2026-09-25:
//   flash: 300 pages of a 5166-page CJK novel in 34.5 s; 1-2 page jobs
//          1.6-3.3 s  ->  a ≈ 1500 ms, b ≈ 110 ms/page
//   basic: 8 pages 12.4 s, 7 pages 11.6 s, 1-2 pages 4.0-6.7 s
//          ->  a ≈ 3500 ms, b ≈ 1100 ms/page
//
// Two policy budgets (not ratios; override via env):
//   CHUNK_TARGET_MS      one MinerU invocation is sized to finish in about
//                        this long. It sits well below the per-job kill
//                        timeouts (flash 90 s, basic 180 s), which now only
//                        catch hung jobs instead of large documents.
//   INTERACTIVE_BUDGET_MS  how long one tool call waits for new parsing
//                        before it answers with what is ready and leaves the
//                        rest to the background scheduler.
import fs from 'node:fs/promises';
import path from 'node:path';
import { JOBS } from './paths.js';

const envMs = (name, dflt) => {
  const v = Number(process.env[name]);
  return Number.isFinite(v) && v > 0 ? v : dflt;
};

export const CHUNK_TARGET_MS = () => envMs('OPENCODE_DOCUMENT_CHUNK_TARGET_MS', 30_000);
export const INTERACTIVE_BUDGET_MS = () => envMs('OPENCODE_DOCUMENT_INTERACTIVE_BUDGET_MS', 20_000);

export const SEEDS = {
  flash: { a: 1500, b: 110 },
  basic: { a: 3500, b: 1100 },
};

const MAX_SAMPLES = 200;
const MIN_SAMPLES = 5;
const samples = { flash: [], basic: [] };
let loaded = null;

// Pages covered by a mineru -p spec ('3', '1-5,8'); null for whole-document.
export function specPageCount(spec) {
  if (!spec || spec === 'all') return null;
  let n = 0;
  for (const part of String(spec).split(',')) {
    const m = /^(\d+)(?:-(\d+))?$/.exec(part.trim());
    if (!m) return null;
    n += (m[2] != null ? Number(m[2]) : Number(m[1])) - Number(m[1]) + 1;
  }
  return n > 0 ? n : null;
}

async function loadFromJobRecords() {
  let names = [];
  try { names = (await fs.readdir(JOBS)).filter((n) => n.endsWith('.json')); } catch { return; }
  const rows = [];
  for (const n of names) {
    let rec;
    try { rec = JSON.parse(await fs.readFile(path.join(JOBS, n), 'utf8')); } catch { continue; }
    for (const r of [...(rec.history ?? []), rec]) {
      if (r?.exit_code !== 0 || r.timed_out || !samples[r.tier]) continue;
      const pages = specPageCount(r.pages);
      if (!pages || !(r.duration_ms > 0)) continue;
      rows.push({ tier: r.tier, pages, ms: r.duration_ms, at: String(r.started_at ?? '') });
    }
  }
  rows.sort((x, y) => x.at.localeCompare(y.at));
  for (const r of rows) push(r.tier, r.pages, r.ms);
}

function push(tier, pages, ms) {
  const s = samples[tier];
  if (!s) return;
  s.push({ pages, ms });
  if (s.length > MAX_SAMPLES) s.splice(0, s.length - MAX_SAMPLES);
}

async function ensureLoaded() {
  if (!loaded) loaded = loadFromJobRecords().catch(() => {});
  await loaded;
}

/** Record one finished parse run (called by the router after each job). */
export function recordRun(tier, pages, ms) {
  if (Number.isInteger(pages) && pages > 0 && ms > 0) push(tier, pages, ms);
}

/** Current {a, b, source} for a tier: OLS fit when the samples allow it. */
export async function model(tier) {
  await ensureLoaded();
  const s = samples[tier] ?? [];
  const seed = SEEDS[tier];
  if (s.length < MIN_SAMPLES) return { ...seed, source: 'seed', samples: s.length };
  const n = s.length;
  const mx = s.reduce((t, r) => t + r.pages, 0) / n;
  const my = s.reduce((t, r) => t + r.ms, 0) / n;
  let sxx = 0;
  let sxy = 0;
  for (const r of s) { sxx += (r.pages - mx) ** 2; sxy += (r.pages - mx) * (r.ms - my); }
  if (sxx === 0) return { ...seed, source: 'seed', samples: n }; // one distinct page count: slope unknown
  const b = sxy / sxx;
  const a = my - b * mx;
  if (!(b > 0) || !(a >= 0)) return { ...seed, source: 'seed', samples: n };
  return { a, b, source: 'fit', samples: n };
}

export async function estimateMs(tier, pages) {
  const m = await model(tier);
  return m.a + m.b * pages;
}

/** Pages that fit in `budgetMs` for one invocation of `tier` (>= 1). */
export async function pagesWithin(tier, budgetMs) {
  const m = await model(tier);
  return Math.max(1, Math.floor((budgetMs - m.a) / m.b));
}

/** Pages that fit in `ms` (may be <= 0 when not even the startup fits). */
export async function fitPages(tier, ms) {
  const m = await model(tier);
  return Math.floor((ms - m.a) / m.b);
}

/** Pages per MinerU invocation for `tier`. */
export async function chunkPages(tier) {
  const forced = Number(process.env.OPENCODE_DOCUMENT_CHUNK_PAGES);
  if (Number.isInteger(forced) && forced > 0) return forced;
  return pagesWithin(tier, CHUNK_TARGET_MS());
}

// test seam
export function _resetThroughput() {
  samples.flash.length = 0;
  samples.basic.length = 0;
  loaded = null;
}
