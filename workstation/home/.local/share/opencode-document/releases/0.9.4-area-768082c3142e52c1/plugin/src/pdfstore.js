// Poppler layer (v2): document metadata and the per-page text layer.
//
// Everything here is content-addressed by (source sha256, poppler version)
// and computed by poppler inside the same bwrap sandbox as every other
// untrusted-file operation (no network, no devices, cleared env).
//
//   cas/pdf/<sha256>/poppler-<ver>/meta.json
//       page count, pdfinfo fields, per-page sizes, outline (bookmarks)
//   cas/pdf/<sha256>/poppler-<ver>/pages/NNNNNN.json
//       one page: text layer, blocks, and the quality-gate signals
//       (non-whitespace chars, image count, displayed image coverage)
//
// Costs measured on a 5166-page, 31 MB PDF (2026-09-25): pdfinfo 0.05 s,
// per-page sizes 0.12 s, outline via pdftohtml -xml 0.17 s; pdftotext 6.1 s
// and pdfimages -list 5.3 s for the whole document (≈2.2 ms/page together),
// 0.09 s for 20 pages. POPPLER_CHUNK_PAGES keeps one sandboxed run near 2 s.
//
// Text-layer blocks are the paragraphs poppler itself separates with blank
// lines; a page without such breaks is one block. No segmentation heuristics.
import fs from 'node:fs/promises';
import path from 'node:path';
import { CAS_PDF } from './paths.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { runChild, atomicWriteJson, readJson, mkdirp, DocError, checkCancelled } from './util.js';
import { nonWhitespaceCount } from './gate.js';

export const POPPLER_CHUNK_PAGES = 1000;
// 2: `encryption` (algorithm and owner restrictions) for PDFs that open without a password
const META_SCHEMA = 2;
const PAGE_SCHEMA = 1;
const OUTLINE_MAX = 20000;

let popplerVer = null;
export async function popplerVersion() {
  if (popplerVer) return popplerVer;
  const r = await runChild('pdftotext', ['-v'], { timeoutMs: 5000 });
  const m = /version\s+([\d.]+)/i.exec(`${r.stderr}\n${r.stdout}`);
  popplerVer = m ? m[1] : 'unknown';
  return popplerVer;
}

export async function storeDir(sha256) {
  return path.join(CAS_PDF, sha256, `poppler-${await popplerVersion()}`);
}

const pageRel = (page) => path.join('pages', `${String(page).padStart(6, '0')}.json`);

// ---------------------------------------------------------------------------
// sandboxed poppler run on the session's staged input
// ---------------------------------------------------------------------------

export async function runPoppler(session, outName, script, timeoutMs) {
  const { work } = await session.stage();
  const hostOut = path.join(work, outName);
  await fs.rm(hostOut, { recursive: true, force: true });
  await mkdirp(hostOut);
  const args = [
    ...baseBwrapArgs(),
    '--bind', work, '/work',
    '--chdir', '/work',
    ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: '/usr/bin:/bin' }),
    '--', 'bash', '-c', script,
  ];
  const r = await runChild('bwrap', args, { timeoutMs, signal: session.signal });
  if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
  if (r.timedOut) throw new DocError('TIMEOUT', `poppler timed out after ${timeoutMs} ms`);
  if (r.code !== 0) {
    const detail = String(r.stderr || r.stdout || 'no diagnostic output').trim().replace(/\s+/g, ' ').slice(0, 200);
    throw new DocError('SANDBOX_UNAVAILABLE', `poppler sandbox exited ${r.code}: ${detail}`);
  }
  const read = async (f) => {
    try { return await fs.readFile(path.join(hostOut, f), 'utf8'); } catch { return ''; }
  };
  return { read, cleanup: () => fs.rm(hostOut, { recursive: true, force: true }).catch(() => {}) };
}

const IN = `/work/in/input.pdf`;

// ---------------------------------------------------------------------------
// metadata
// ---------------------------------------------------------------------------

function decodeXml(s) {
  return String(s)
    .replace(/<[^>]*>/g, '')
    .replace(/&#x([0-9a-f]+);/gi, (_, h) => String.fromCodePoint(parseInt(h, 16)))
    .replace(/&#(\d+);/g, (_, d) => String.fromCodePoint(Number(d)))
    .replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

/**
 * pdftohtml -xml <outline> -> [{title, page (1-based or null), level (1-based)}]
 * in document order; nested <outline> elements raise the level.
 */
export function parseOutlineXml(xml) {
  const at = String(xml).indexOf('<outline');
  if (at < 0) return [];
  const out = [];
  let depth = 0;
  for (const m of String(xml).slice(at).matchAll(/<outline\b[^>]*>|<\/outline>|<item\b([^>]*)>([\s\S]*?)<\/item>/g)) {
    if (m[0].startsWith('</outline')) { depth = Math.max(0, depth - 1); continue; }
    if (m[0].startsWith('<outline')) { depth += 1; continue; }
    const pm = /\bpage="(\d+)"/.exec(m[1] ?? '');
    const title = decodeXml(m[2]).replace(/\s+/g, ' ').trim();
    if (!title) continue;
    out.push({ title, page: pm ? Number(pm[1]) : null, level: Math.max(1, depth) });
    if (out.length >= OUTLINE_MAX) break;
  }
  return out;
}

export function parsePdfinfo(info) {
  const field = (name) => {
    const m = new RegExp(`^${name}:\\s*(.*)$`, 'mi').exec(info);
    return m ? m[1].trim() : null;
  };
  const size = /^Page size:\s*([\d.]+) x ([\d.]+)/im.exec(info);
  return {
    page_count: Number(field('Pages') ?? 0) || 0,
    encrypted: /^Encrypted:\s*(yes|true)/im.test(info),
    // "Encrypted: yes (print:yes copy:no change:yes addNotes:yes algorithm:AES-256)": the owner's restrictions on a file that
    // opens without a password, which a reader shows and honours in what it writes, not a reason to refuse reading it
    encryption: encryptionOf(info),
    title: field('Title'),
    author: field('Author'),
    creator: field('Creator'),
    producer: field('Producer'),
    pdf_version: field('PDF version'),
    tagged: field('Tagged') === 'yes',
    page_size_pt: size ? [Number(size[1]), Number(size[2])] : null,
  };
}

/** Throw the v1 error codes for a meta that cannot be read. */
export function assertReadable(meta) {
  if (meta.password_required) {
    throw new DocError('ENCRYPTED', 'PDF requires a password to open; ask the user for it, then decrypt a copy (document-author-pdf: pdf-operations.md)');
  }
  if (!meta.ok) throw new DocError('PARSE_FAILED', `poppler precheck failed: ${meta.detail}`);
  if (!meta.page_count) throw new DocError('PARSE_FAILED', 'cannot read PDF page count (truncated or corrupt file)');
  // Encrypted with an empty user password (owner restrictions only): poppler opened it and counted its pages, as any
  // viewer would, so it is read; `encryption` carries the restrictions to the caller.
}

function encryptionOf(info) {
  const m = /^Encrypted:\s*(?:yes|true)\s*\(([^)]*)\)/im.exec(info);
  if (!m) return /^Encrypted:\s*(yes|true)/im.test(info) ? { algorithm: null, permissions: {} } : null;
  const fields = Object.fromEntries(m[1].split(/\s+/).map((kv) => kv.split(':')).filter((kv) => kv.length === 2));
  const { algorithm = null, ...permissions } = fields;
  return { algorithm, permissions: Object.fromEntries(Object.entries(permissions).map(([k, v]) => [k, v === 'yes'])) };
}

export async function cachedMeta(sha256) {
  const meta = await readJson(path.join(await storeDir(sha256), 'meta.json'), null);
  return meta?.schema === META_SCHEMA ? meta : null;
}

/** Document metadata, from cache or one sandboxed poppler run (~0.4 s). */
export async function ensurePdfMeta(session) {
  checkCancelled(session.signal);
  const sha256 = await session.sha256();
  const hit = await cachedMeta(sha256);
  if (hit) { assertReadable(hit); return hit; }
  session.progress('poppler: page count, page sizes, outline');
  const script = [
    'O=/work/pp-meta',
    `pdfinfo -enc UTF-8 ${IN} > $O/info.txt 2> $O/info.err || true`,
    'N=$(sed -n \'s/^Pages:[[:space:]]*\\([0-9][0-9]*\\).*/\\1/p\' $O/info.txt)',
    'if [ -n "$N" ] && [ "$N" -gt 0 ]; then',
    `  pdfinfo -f 1 -l "$N" ${IN} > $O/sizes.txt 2>/dev/null || true`,
    `  pdftohtml -xml -i -q -enc UTF-8 -f 1 -l 1 -stdout ${IN} > $O/outline.xml 2>/dev/null || true`,
    'fi',
    'echo POPPLER-DONE',
  ].join('\n');
  const run = await runPoppler(session, 'pp-meta', script, 60_000);
  try {
    const [info, err, sizes, outlineXml] = await Promise.all([
      run.read('info.txt'), run.read('info.err'), run.read('sizes.txt'), run.read('outline.xml'),
    ]);
    const base = parsePdfinfo(info);
    let meta;
    if (!base.page_count) {
      // A user (open) password makes pdfinfo refuse the file outright
      // ("Incorrect password") — ENCRYPTED, not a corrupt PDF (v1, measured).
      const passwordLocked = /incorrect password/i.test(err);
      meta = {
        schema: META_SCHEMA, ok: false, ...base, encrypted: base.encrypted || passwordLocked,
        password_required: passwordLocked, detail: (err || 'pdfinfo produced no output').trim().slice(0, 200),
      };
      assertReadable(meta); // not cached: a retry after a transient failure must re-run
      return meta;
    }
    const areas = new Array(base.page_count).fill(null);
    for (const m of sizes.matchAll(/Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)/g)) {
      const pg = Number(m[1]);
      if (pg >= 1 && pg <= base.page_count) areas[pg - 1] = Number(m[2]) * Number(m[3]);
    }
    const outline = parseOutlineXml(outlineXml).filter((o) => o.page == null || (o.page >= 1 && o.page <= base.page_count));
    meta = {
      schema: META_SCHEMA, ok: true, sha256, ...base,
      page_areas: areas,
      outline,
      poppler: await popplerVersion(),
      created_at: new Date().toISOString(),
    };
    await atomicWriteJson(path.join(await storeDir(sha256), 'meta.json'), meta);
    assertReadable(meta);
    return meta;
  } finally {
    await run.cleanup();
  }
}

// ---------------------------------------------------------------------------
// per-page text layer + signals
// ---------------------------------------------------------------------------

export function textBlocks(text) {
  return String(text ?? '')
    .split(/\n[ \t]*\n/)
    .map((b) => b.replace(/^\n+|\s+$/g, ''))
    .filter((b) => b.trim());
}

// pdfimages -list rows: "page num type width height color comp bpc enc
// interp object ID x-ppi y-ppi size ratio" (header/separator rows skipped).
export function parseImageList(listing) {
  const rows = [];
  for (const line of String(listing).split('\n')) {
    const m = /^\s*(\d+)\s+\d+\s+\S+\s+(\d+)\s+(\d+)\s+(?:\S+\s+){7}([\d.]+)\s+([\d.]+)/.exec(line);
    if (!m) continue;
    rows.push({ page: Number(m[1]), w: Number(m[2]), h: Number(m[3]), xppi: Number(m[4]), yppi: Number(m[5]) });
  }
  // poppler 24 numbers pages 1-based and absolute even with -f/-l; a 0 can
  // only come from a 0-based build
  if (rows.some((r) => r.page === 0)) for (const r of rows) r.page += 1;
  return rows;
}

/**
 * Displayed image area per page: (w/xppi*72) x (h/yppi*72) pt². An image
 * without a usable ppi makes the page's coverage unknown (null), exactly as
 * in v1 (router.imageCoveragePerPage).
 */
function pageImageSignals(rows, page, area) {
  let count = 0;
  let areaPt2 = 0;
  let unknown = false;
  for (const r of rows) {
    if (r.page !== page) continue;
    count += 1;
    if (r.xppi > 0 && r.yppi > 0) areaPt2 += (r.w / r.xppi * 72) * (r.h / r.yppi * 72);
    else unknown = true;
  }
  return {
    images: count,
    image_coverage: unknown || !area ? (count ? null : (area ? 0 : null)) : Math.min(1, areaPt2 / area),
    image_coverage_unknown: unknown,
  };
}

// in-process cache of page records per document (search/cite reread whole
// documents); bounded to a few documents
const pageCache = new Map();
const PAGE_CACHE_DOCS = 4;
function cacheFor(sha256) {
  let m = pageCache.get(sha256);
  if (!m) {
    m = new Map();
    pageCache.set(sha256, m);
    if (pageCache.size > PAGE_CACHE_DOCS) pageCache.delete(pageCache.keys().next().value);
  }
  return m;
}

/** Pages (1-based) whose record is on disk. */
export async function cachedPageSet(sha256) {
  const out = new Set();
  let names = [];
  try { names = await fs.readdir(path.join(await storeDir(sha256), 'pages')); } catch { return out; }
  for (const n of names) {
    const m = /^(\d{6})\.json$/.exec(n);
    if (m) out.add(Number(m[1]));
  }
  return out;
}

/** Read cached page records for `pages` (missing ones are skipped). */
export async function readPageRecords(sha256, pages) {
  const dir = await storeDir(sha256);
  const mem = cacheFor(sha256);
  const out = new Map();
  const todo = [];
  for (const pg of pages) {
    if (mem.has(pg)) out.set(pg, mem.get(pg));
    else todo.push(pg);
  }
  for (let i = 0; i < todo.length; i += 256) {
    const batch = todo.slice(i, i + 256);
    const recs = await Promise.all(batch.map((pg) => readJson(path.join(dir, pageRel(pg)), null)));
    batch.forEach((pg, k) => {
      const r = recs[k];
      if (r?.schema === PAGE_SCHEMA) { out.set(pg, r); mem.set(pg, r); }
    });
  }
  return out;
}

function runsOf(pages, maxLen) {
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

async function extractRun(session, meta, run) {
  const a = run[0];
  const b = run[run.length - 1];
  const out = `pp-${a}-${b}`;
  const script = [
    `O=/work/${out}`,
    `pdftotext -enc UTF-8 -f ${a} -l ${b} ${IN} $O/text.txt 2>/dev/null || true`,
    `pdfimages -f ${a} -l ${b} -list ${IN} > $O/images.txt 2>/dev/null || true`,
    'echo POPPLER-DONE',
  ].join('\n');
  const r = await runPoppler(session, out, script, 120_000);
  try {
    const [text, images] = await Promise.all([r.read('text.txt'), r.read('images.txt')]);
    const chunks = text.split('\f');
    const rows = parseImageList(images);
    const dir = await storeDir(meta.sha256);
    const mem = cacheFor(meta.sha256);
    for (let pg = a; pg <= b; pg++) {
      const t = chunks[pg - a] ?? '';
      const area = meta.page_areas?.[pg - 1] ?? null;
      const rec = {
        schema: PAGE_SCHEMA,
        page: pg,
        text: t.replace(/\s+$/, ''),
        blocks: textBlocks(t),
        chars: nonWhitespaceCount(t),
        ...pageImageSignals(rows, pg, area),
        page_area: area,
      };
      await atomicWriteJson(path.join(dir, pageRel(pg)), rec);
      mem.set(pg, rec);
    }
  } finally {
    await r.cleanup();
  }
}

/**
 * Ensure the text layer + signals of `pages` exist. Missing pages are
 * extracted in contiguous runs of <= POPPLER_CHUNK_PAGES; when `deadline`
 * (epoch ms) passes, the remaining runs are left undone and listed in
 * `pending`. Returns {records: Map<page, rec>, pending: number[]}.
 */
export async function ensurePdfPages(session, meta, pages, { deadline = null } = {}) {
  checkCancelled(session.signal);
  const have = await cachedPageSet(meta.sha256);
  const missing = pages.filter((pg) => !have.has(pg));
  const pending = [];
  const runs = runsOf(missing, POPPLER_CHUNK_PAGES);
  let done = 0;
  for (const run of runs) {
    if (deadline != null && Date.now() > deadline) { pending.push(...run); continue; }
    session.progress(`poppler text layer: pages ${run[0]}-${run[run.length - 1]}${runs.length > 1 ? ` (${done + run.length}/${missing.length})` : ''}`);
    await extractRun(session, meta, run);
    done += run.length;
  }
  const records = await readPageRecords(meta.sha256, pages.filter((pg) => !pending.includes(pg)));
  return { records, pending };
}

// test seam
export function _clearPdfStoreMemory() { pageCache.clear(); }
