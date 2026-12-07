// Page images: sandboxed pdftoppm rendering (plan §4.5; v2 parity with
// Claude Code's Read `pages`, 2.1.280: `pdftoppm -jpeg -r 100`, at most 20
// pages per request, images capped at 2000 px per side).
//
// Pages are rendered per contiguous run (a request for pages 1 and 500
// renders two pages, not 500), inside the bwrap sandbox, from the caller's
// staged copy when a DocSession is passed. Results are content-addressed
// under <data root>/renders/<sha16>-p<page>@<dpi>.jpg and reused.
import fs from 'node:fs/promises';
import path from 'node:path';
import { ROOT, jobPaths } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { newJobId, runChild, mkdirp, sha256Bytes, atomicWriteFile, DocError, checkCancelled } from './util.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';

export const RENDER_DIR = path.join(ROOT, 'renders');
export const RENDER_MAX_PAGES = 20;
export const RENDER_DPI = 100;
export const RENDER_MAX_EDGE = 2000;
// kept for callers/tests written against v1 names
export const RENDER_MAX_DPI = RENDER_DPI;
export const RENDER_MAX_WIDTH = RENDER_MAX_EDGE;

function jpegSize(buf) {
  if (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8) return null;
  let i = 2;
  while (i + 9 < buf.length) {
    if (buf[i] !== 0xff) { i += 1; continue; }
    const marker = buf[i + 1];
    const len = buf.readUInt16BE(i + 2);
    // SOF0..SOF15 except DHT(C4), JPG(C8), DAC(CC)
    if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
      return { height: buf.readUInt16BE(i + 5), width: buf.readUInt16BE(i + 7) };
    }
    i += 2 + len;
  }
  return null;
}

function pngSize(buf) {
  if (buf.length < 24 || buf.readUInt32BE(0) !== 0x89504e47) return null;
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20) };
}

export function imageSize(buf) {
  return jpegSize(buf) ?? pngSize(buf);
}

function runs(pages) {
  const sorted = [...new Set(pages)].sort((a, b) => a - b);
  const out = [];
  for (const pg of sorted) {
    const last = out[out.length - 1];
    if (last && pg === last[1] + 1) last[1] = pg;
    else out.push([pg, pg]);
  }
  return out;
}

async function cachedRender(sha16, pg, names) {
  const re = new RegExp(`^${sha16}-p${pg}@(\\d+)\\.(jpg|png)$`);
  const name = names.filter((n) => re.test(n)).sort((a, b) => (a.endsWith('.jpg') ? -1 : 1) - (b.endsWith('.jpg') ? -1 : 1))[0];
  if (!name) return null;
  const file = path.join(RENDER_DIR, name);
  let buf;
  try { buf = await fs.readFile(file); } catch { return null; }
  const size = imageSize(buf);
  if (!size || size.width > RENDER_MAX_EDGE || size.height > RENDER_MAX_EDGE) return null;
  return {
    page: pg, path: file, bytes: buf.length, sha256: sha256Bytes(buf),
    mime: name.endsWith('.jpg') ? 'image/jpeg' : 'image/png',
    width: size.width, height: size.height, dpi: Number(re.exec(name)[1]), cached: true,
  };
}

/**
 * Render up to RENDER_MAX_PAGES PDF pages to JPEG.
 * @param {object} a {fd?, st, realpath, sha16, pages: number[] (1-based),
 *                    session?: DocSession (reuses its staged copy),
 *                    pageSizePt?: [w, h] of the largest page (meta)}
 */
export async function renderPdfPages({ fd, st, sha16, pages, session = null, pageSizePt = null, signal = session?.signal }) {
  if (signal?.aborted && !session) await fd?.close?.().catch(() => {});
  checkCancelled(signal);
  if (!Array.isArray(pages) || !pages.length) {
    throw new DocError('INVALID_RANGE', 'view=image needs at least one page');
  }
  if (pages.length > RENDER_MAX_PAGES) {
    throw new DocError('INVALID_RANGE', `view=image renders at most ${RENDER_MAX_PAGES} pages per call (got ${pages.length}); split the range`);
  }
  for (const pg of pages) {
    if (!Number.isInteger(pg) || pg < 1) throw new DocError('INVALID_RANGE', `bad page: ${pg}`);
  }
  let names = [];
  try { names = await fs.readdir(RENDER_DIR); } catch { /* none yet */ }
  const images = [];
  const todo = [];
  for (const pg of pages) {
    const hit = await cachedRender(sha16, pg, names);
    if (hit) images.push(hit); else todo.push(pg);
  }
  if (!todo.length) {
    if (!session) await fd?.close?.().catch(() => {});
    return { images: images.sort((a, b) => a.page - b.page), job: null, cached: true };
  }

  const ownJob = session ? null : newJobId('doc-rnd');
  let work;
  try {
    if (session) {
      work = (await session.stage()).work;
    } else {
      const info = await stageInput(ownJob, fd, '.pdf');
      if (info.bytes !== st.size) throw new DocError('UNREADABLE', 'file changed between validation and staging');
      work = jobPaths(ownJob).work;
    }
    const outDir = path.join(work, `render-${Date.now().toString(36)}`);
    await mkdirp(outDir);
    const sbxOut = `/work/${path.basename(outDir)}`;
    const bwrap = (argv) => runChild('bwrap', [
      ...baseBwrapArgs(),
      '--bind', work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: '/usr/bin:/bin' }),
      '--', ...argv,
    ], { timeoutMs: 120_000, signal });

    // DPI: 100 unless the page is so large that 100 DPI exceeds the edge cap
    let dpi = RENDER_DPI;
    let size = pageSizePt;
    if (!size) {
      const pi = await bwrap(['pdfinfo', '/work/in/input.pdf']);
      const m = pi.stdout.match(/Page size:\s*([\d.]+)\s*x\s*([\d.]+)/im);
      if (m) size = [Number(m[1]), Number(m[2])];
    }
    if (size) dpi = Math.max(30, Math.min(dpi, Math.floor((RENDER_MAX_EDGE * 72) / Math.max(size[0], size[1]))));

    const renderRuns = async (d) => {
      for (const [a, b] of runs(todo)) {
        const r = await bwrap(['pdftoppm', '-jpeg', '-r', String(d), '-f', String(a), '-l', String(b), '/work/in/input.pdf', `${sbxOut}/pg`]);
        if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
        if (r.code !== 0) {
          if (/password/i.test(r.stderr)) throw new DocError('ENCRYPTED', 'PDF is password-protected');
          throw new DocError('PARSE_FAILED', `pdftoppm rc=${r.code}: ${(r.stderr || '').slice(0, 150)}`);
        }
      }
    };
    const collect = async () => {
      const out = {};
      for (const f of await fs.readdir(outDir)) {
        const m = /pg-0*(\d+)\.jpg$/.exec(f);
        if (m) out[Number(m[1])] = await fs.readFile(path.join(outDir, f));
      }
      return out;
    };
    await renderRuns(dpi);
    let bufs = await collect();
    // mixed page sizes: one re-render at a scaled DPI if any page exceeds the cap
    const maxEdge = Math.max(0, ...Object.values(bufs).map((b) => { const s = imageSize(b); return s ? Math.max(s.width, s.height) : 0; }));
    if (maxEdge > RENDER_MAX_EDGE) {
      dpi = Math.max(30, Math.floor((dpi * RENDER_MAX_EDGE) / maxEdge));
      await fs.rm(outDir, { recursive: true, force: true });
      await mkdirp(outDir);
      await renderRuns(dpi);
      bufs = await collect();
    }
    for (const pg of todo) {
      checkCancelled(signal);
      const buf = bufs[pg];
      if (!buf) throw new DocError('PARSE_FAILED', `pdftoppm produced no image for page ${pg}`);
      const s = imageSize(buf);
      if (!s || s.width > RENDER_MAX_EDGE || s.height > RENDER_MAX_EDGE) {
        throw new DocError('PARSE_FAILED', `rendered page ${pg} exceeds the ${RENDER_MAX_EDGE}px cap`);
      }
      const target = path.join(RENDER_DIR, `${sha16}-p${pg}@${dpi}.jpg`);
      await atomicWriteFile(target, buf);
      images.push({ page: pg, path: target, bytes: buf.length, sha256: sha256Bytes(buf), mime: 'image/jpeg', width: s.width, height: s.height, dpi });
    }
    await fs.rm(outDir, { recursive: true, force: true }).catch(() => {});
    images.sort((a, b) => a.page - b.page);
    return { images, job: ownJob ?? session?.jobId ?? null };
  } finally {
    if (ownJob) await cleanupJob(ownJob).catch(() => {});
  }
}
