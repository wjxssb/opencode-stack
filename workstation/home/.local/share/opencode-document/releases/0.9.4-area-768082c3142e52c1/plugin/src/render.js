// Page images: sandboxed pdftoppm rendering (plan §4.5; v2 parity with
// Claude Code's Read `pages`, 2.1.280: `pdftoppm -jpeg -r 100`, at most 20
// pages per request).
//
// Pixel limits are the calling model's (imageLimits: Model.Capabilities.vision, the limits Core fits every tool image
// to): a whole page is drawn at most `overviewSide` on its long side (2000 px when the model declares none), a region
// up to `maxSide`, both within `maxPixels`; one image's bytes stay within `maxBase64Bytes` (Core's default 5 MiB), so
// Core never shrinks what the model is shown. Each page gets its own DPI: one large page no longer lowers the others.
//
// Pages are rendered per contiguous run (a request for pages 1 and 500
// renders two pages, not 500), inside the bwrap sandbox, from the caller's
// staged copy when a DocSession is passed. Results are content-addressed
// under <data root>/renders/<sha16>-p<page>-r2-<options-key>@<dpi>.{jpg,png}.
import fs from 'node:fs/promises';
import path from 'node:path';
import { ROOT, jobPaths } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { newJobId, runChild, mkdirp, sha256Bytes, atomicWriteFile, DocError, checkCancelled } from './util.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';

export const RENDER_DIR = path.join(ROOT, 'renders');
export const RENDER_MAX_PAGES = 20;
export const RENDER_DPI = 150;
// Core's image limits when a model declares none (core image.ts: 2000 x 2000 px, 5 MiB of base64 per image)
export const DEFAULT_SIDE = 2000;
export const DEFAULT_BASE64_BYTES = 5 * 1024 * 1024;
export const RENDER_MAX_EDGE = DEFAULT_SIDE;
// kept for callers/tests written against v1 names
export const RENDER_MAX_DPI = 600;
export const RENDER_MAX_WIDTH = RENDER_MAX_EDGE;
export const RENDER_MAX_BYTES = Math.floor(DEFAULT_BASE64_BYTES / 4) * 3; // 3 932 160 raw bytes = 5 MiB of base64
// opt-in JPEG pages (image_format:"jpeg"): pdftoppm's libjpeg default is 75
export const RENDER_JPEG_QUALITY = 92;

const posInt = (x) => (Number.isInteger(x) && x > 0 ? x : null);

/**
 * The per-image limits of the calling model (Model.Capabilities.vision: maxSide, maxPixels, overviewSide,
 * maxBase64Bytes), with Core's defaults for what it does not declare. `overviewSide` bounds a whole page or picture,
 * `maxSide` a region; `maxBytes` is the raw size whose base64 fits `maxBase64Bytes`.
 */
export function imageLimits(vision = null) {
  const maxSide = posInt(vision?.maxSide) ?? DEFAULT_SIDE;
  const maxBase64Bytes = posInt(vision?.maxBase64Bytes) ?? DEFAULT_BASE64_BYTES;
  return {
    maxSide,
    overviewSide: Math.min(maxSide, posInt(vision?.overviewSide) ?? DEFAULT_SIDE),
    maxPixels: posInt(vision?.maxPixels),
    maxBase64Bytes,
    maxBytes: Math.floor(maxBase64Bytes / 4) * 3,
    declared: posInt(vision?.maxSide) != null,
  };
}

/** The limits as one line of result text. */
export function limitsLine(limits) {
  const mib = (n) => `${Math.round((n / 1048576) * 100) / 100} MiB`;
  return `whole pages ≤${limits.overviewSide} px, regions ≤${limits.maxSide} px per side${limits.maxPixels ? ` and ≤${limits.maxPixels} px in all` : ''}, ≤${mib(limits.maxBytes)} per image (${limits.declared ? "the model's declared vision limits" : 'default limits: the model declares none'})`;
}

/**
 * A region as fractions of the displayed page. A model reads a place off a picture in thousandths of it, whatever its size
 * (measured 2026-12-23: 0.1 to 1.3 % off), so [150, 440, 750, 500] is taken for what it is.
 */
export const regionOf = (region) => Array.isArray(region) && region.length === 4 && region.every((v) => Number.isFinite(v) && v <= 1000) && Math.max(...region) > 2
  ? region.map((v) => v / 1000) : region;

export function renderOptions({ dpi = RENDER_DPI, image_format = 'png', region = null } = {}) {
  if (!Number.isInteger(dpi) || dpi < 72 || dpi > RENDER_MAX_DPI)
    throw new DocError('INVALID_RANGE', `dpi must be an integer from 72 to ${RENDER_MAX_DPI}`);
  if (!['jpeg', 'png'].includes(image_format)) throw new DocError('INVALID_RANGE', 'image_format must be jpeg or png');
  if (region !== null && (!Array.isArray(region) || region.length !== 4 ||
    !region.every(Number.isFinite) || region[0] < 0 || region[1] < 0 || region[2] > 1 || region[3] > 1 ||
    region[2] <= region[0] || region[3] <= region[1]))
    throw new DocError('INVALID_RANGE', 'region must be [left, top, right, bottom] of the page as you see it, 0-1000 across and down (or fractions 0-1), with left<right and top<bottom');
  return { dpi, image_format, region };
}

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

/**
 * A page range past what one call renders, refused with the exact calls that cover it: the caller (a model) batches from
 * this, rather than from remembering a limit in a skill.
 */
export function pageBatchError(pages, max, what) {
  const batches = pageBatches(pages, max);
  const shown = batches.slice(0, 6).map((b) => `range:"${b}"`).join(', then ');
  return new DocError('INVALID_RANGE', `${what} renders at most ${max} pages per call (got ${new Set(pages).size}): call it ${batches.length} times, ${shown}${batches.length > 6 ? `, and so on in steps of ${max}` : ''}`);
}

/** Pages as range strings of at most `max` pages each ("1-20", "21-40", "3,7,9"). */
export function pageBatches(pages, max = RENDER_MAX_PAGES) {
  const sorted = [...new Set(pages)].sort((a, b) => a - b);
  const batches = [];
  for (let i = 0; i < sorted.length; i += max) {
    const chunk = sorted.slice(i, i + max);
    batches.push(chunk.length === chunk[chunk.length - 1] - chunk[0] + 1 ? (chunk.length === 1 ? String(chunk[0]) : `${chunk[0]}-${chunk[chunk.length - 1]}`) : chunk.join(','));
  }
  return batches;
}

export function imageSize(buf) {
  return jpegSize(buf) ?? pngSize(buf);
}

/**
 * The highest DPI at which an area of `extent` [w, h] PDF points fits `side` pixels on its long side and, when given,
 * `maxPixels` in all (pdftoppm rounds each side up: a pixel of slack per side).
 */
export function capDpi(extent, side = RENDER_MAX_EDGE, maxPixels = null) {
  const bySide = ((side - 2) * 72) / Math.max(...extent);
  const byPixels = maxPixels ? ((72 * Math.sqrt(maxPixels * 0.99)) / Math.sqrt(extent[0] * extent[1])) : Infinity;
  return Math.max(1, Math.floor(Math.min(bySide, byPixels)));
}

/** `pdfinfo -box -f a -l b` -> per page [width, height, rotation] of the displayed media box (null where it says nothing). */
export function parsePageBoxes(info, pageCount) {
  const pages = new Array(pageCount).fill(null);
  const rotation = new Map();
  for (const m of String(info).matchAll(/^Page\s+(\d+) rot:\s+(-?\d+)/gm)) rotation.set(Number(m[1]), Number(m[2]));
  const rotated = (pg, w, h) => {
    const rot = (((rotation.get(pg) ?? 0) % 360) + 360) % 360;
    return rot % 180 === 90 ? [h, w, rot] : [w, h, rot];
  };
  for (const m of String(info).matchAll(/^Page\s+(\d+) MediaBox:\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)/gm)) {
    const pg = Number(m[1]);
    if (pg < 1 || pg > pageCount) continue;
    const w = Math.abs(Number(m[4]) - Number(m[2]));
    const h = Math.abs(Number(m[5]) - Number(m[3]));
    if (w > 0 && h > 0) pages[pg - 1] = rotated(pg, w, h);
  }
  // a degenerate media box: the page size pdfinfo states (its crop box) is the best there is
  for (const m of String(info).matchAll(/^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)/gm)) {
    const pg = Number(m[1]);
    if (pg >= 1 && pg <= pageCount && !pages[pg - 1] && Number(m[2]) > 0 && Number(m[3]) > 0) pages[pg - 1] = rotated(pg, Number(m[2]), Number(m[3]));
  }
  return pages;
}

/**
 * A crop over the byte budget, as the parts that each fit: the region cut across its longer side into `n` bands.
 * @returns {number[][]} normalized regions
 */
export function splitRegion(region, size, n) {
  const [l, t, r, b] = region;
  const across = size && (r - l) * size[0] > (b - t) * size[1];
  const r3 = (x) => Math.round(x * 1e3) / 1e3;
  return Array.from({ length: n }, (_, i) => (across
    ? [r3(l + ((r - l) * i) / n), t, r3(l + ((r - l) * (i + 1)) / n), b]
    : [l, r3(t + ((b - t) * i) / n), r, r3(t + ((b - t) * (i + 1)) / n)]));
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

const fitsCap = (s, cap) => Boolean(s) && Math.max(s.width, s.height) <= cap.side && (!cap.pixels || s.width * s.height <= cap.pixels);

async function cachedRender(sha16, pg, names, key, options, cap, fitBytes) {
  const re = new RegExp(`^${sha16}-p${pg}-r2-${key}@(\\d+)\\.(jpg|png)$`);
  const name = names.filter((n) => re.test(n)).sort((a, b) => (a.endsWith('.jpg') ? -1 : 1) - (b.endsWith('.jpg') ? -1 : 1))[0];
  if (!name) return null;
  const file = path.join(RENDER_DIR, name);
  let buf;
  try { buf = await fs.readFile(file); } catch { return null; }
  const size = imageSize(buf);
  if (!fitsCap(size, cap) || buf.length > cap.bytes) return null;
  const dpi = Number(re.exec(name)[1]);
  let record = null;
  try { record = JSON.parse(await fs.readFile(`${file}.source.json`, 'utf8')); } catch { /* sidecar optional */ }
  // a lower DPI than asked for is served only when the sidecar says why: a page drawn smaller for its bytes
  // (fitBytes) is never handed to a request that asked for that DPI; one whose record is gone is drawn again
  if (dpi < options.dpi && !record) return null;
  const lowered = record?.lowered_by ?? (dpi < options.dpi ? 'pixel_cap' : null);
  if (lowered === 'byte_budget' && !fitBytes) return null;
  return {
    page: pg, path: file, bytes: buf.length, sha256: sha256Bytes(buf),
    mime: name.endsWith('.jpg') ? 'image/jpeg' : 'image/png',
    width: size.width, height: size.height, dpi, requested_dpi: options.dpi,
    region: options.region, image_format: options.image_format, side_cap: cap.side,
    lowered_by: lowered, cached: true,
  };
}

/**
 * Render up to RENDER_MAX_PAGES PDF pages.
 * @param {object} a {fd?, st, realpath, sha16, pages: number[] (1-based),
 *                    session?: DocSession (reuses its staged copy),
 *                    pageSizePt?: [w, h] for a page whose own size pdfinfo cannot state (meta: page 1),
 *                    limits?: imageLimits(vision) of the calling model,
 *                    fitBytes?: a page whose image exceeds the byte budget is drawn again at the highest DPI that fits
 *                      (renders whose DPI the tool chose: figures, previews); otherwise it is refused with the parts
 *                      that fit (a requested DPI is never silently lowered for bytes)}
 */
export async function renderPdfPages({ fd, st, sha16, pages, session = null, pageSizePt = null, signal = session?.signal, limits = imageLimits(), fitBytes = false, ...requested }) {
  if (signal?.aborted && !session) await fd?.close?.().catch(() => {});
  checkCancelled(signal);
  const options = renderOptions(requested);
  const region = options.region;
  const cap = { side: region ? limits.maxSide : limits.overviewSide, pixels: limits.maxPixels, bytes: limits.maxBytes };
  // everything that decides the pixels is in the key: the options and the limits they were fitted to (whole pages
  // version 4: DPI per page; crops version 3: cut from the media box pdftoppm draws, earlier ones used the crop-box size).
  // fitBytes is not: a page that fits is the same image either way, and one drawn smaller for its bytes says so in its
  // sidecar, which cachedRender reads before serving it
  const cacheKey = sha256Bytes(Buffer.from(JSON.stringify({
    ...options, edge: cap.side, ...(cap.pixels ? { pixels: cap.pixels } : {}), ...(cap.bytes !== RENDER_MAX_BYTES ? { bytes: cap.bytes } : {}),
    version: region ? 3 : 4,
  }))).slice(0, 16);
  if (!Array.isArray(pages) || !pages.length) {
    throw new DocError('INVALID_RANGE', 'view=image needs at least one page');
  }
  if (pages.length > RENDER_MAX_PAGES) throw pageBatchError(pages, RENDER_MAX_PAGES, 'view=image');
  for (const pg of pages) {
    if (!Number.isInteger(pg) || pg < 1) throw new DocError('INVALID_RANGE', `bad page: ${pg}`);
  }
  if (region && pages.length !== 1) throw new DocError('INVALID_RANGE', 'region requires exactly one PDF page');
  if (options.dpi > RENDER_DPI && pages.length > 4)
    throw pageBatchError(pages, 4, 'precision rendering (dpi above the default)');
  let names = [];
  try { names = await fs.readdir(RENDER_DIR); } catch { /* none yet */ }
  const images = [];
  const todo = [];
  for (const pg of [...new Set(pages)]) {
    const hit = await cachedRender(sha16, pg, names, cacheKey, options, cap, fitBytes);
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

    // the displayed size of every page to draw: pdftoppm draws the media box, rotated; "Page size" is the crop box,
    // which on a page with printer's marks or a trimmed view is smaller and starts elsewhere
    const info = await bwrap(['bash', '-c', runs(todo).map(([a, b]) => `pdfinfo -box -f ${a} -l ${b} /work/in/input.pdf`).join('; ')]);
    if (info.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', info.spawnError);
    const boxes = parsePageBoxes(info.stdout ?? '', Math.max(...todo));
    const plan = todo.map((pg) => {
      const size = boxes[pg - 1]?.slice(0, 2) ?? (region ? null : pageSizePt);
      if (region && !size) throw new DocError('PARSE_FAILED', 'pdfinfo could not determine displayed page geometry; a crop requires it');
      const extent = size && (region ? [size[0] * (region[2] - region[0]), size[1] * (region[3] - region[1])] : size);
      return { page: pg, size, dpi: extent ? Math.min(options.dpi, capDpi(extent, cap.side, cap.pixels)) : options.dpi };
    });

    let seq = 0;
    const draw = async (a, b, dpi, size) => {
      const dir = `r${seq++}`;
      await mkdirp(path.join(outDir, dir));
      const crop = region ? ['-x', String(Math.floor(region[0] * size[0] * dpi / 72)), '-y', String(Math.floor(region[1] * size[1] * dpi / 72)),
        '-W', String(Math.ceil((region[2] - region[0]) * size[0] * dpi / 72)), '-H', String(Math.ceil((region[3] - region[1]) * size[1] * dpi / 72))] : [];
      const format = options.image_format === 'png' ? ['-png'] : ['-jpeg', '-jpegopt', `quality=${RENDER_JPEG_QUALITY}`];
      const r = await bwrap(['pdftoppm', ...format, '-r', String(dpi), ...crop, '-f', String(a), '-l', String(b), '/work/in/input.pdf', `${sbxOut}/${dir}/pg`]);
      if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
      if (r.code !== 0) {
        if (/password/i.test(r.stderr)) throw new DocError('ENCRYPTED', 'PDF is password-protected');
        throw new DocError('PARSE_FAILED', `pdftoppm rc=${r.code}: ${(r.stderr || '').slice(0, 150)}`);
      }
      const out = new Map();
      for (const f of await fs.readdir(path.join(outDir, dir))) {
        const m = /pg-0*(\d+)\.(?:jpg|png)$/.exec(f);
        if (m) out.set(Number(m[1]), await fs.readFile(path.join(outDir, dir, f)));
      }
      return out;
    };
    // consecutive pages at the same DPI share one pdftoppm run
    const bufs = new Map();
    for (let i = 0; i < plan.length;) {
      let j = i;
      while (!region && j + 1 < plan.length && plan[j + 1].page === plan[j].page + 1 && plan[j + 1].dpi === plan[i].dpi) j++;
      for (const [pg, buf] of await draw(plan[i].page, plan[j].page, plan[i].dpi, plan[i].size)) bufs.set(pg, buf);
      i = j + 1;
    }

    for (const p of plan) {
      checkCancelled(signal);
      let buf = bufs.get(p.page);
      if (!buf) throw new DocError('PARSE_FAILED', `pdftoppm produced no image for page ${p.page}`);
      let dpi = p.dpi;
      let lowered = dpi < options.dpi ? 'pixel_cap' : null;
      let s = imageSize(buf);
      if (s && !fitsCap(s, cap)) {
        // drawn larger than its stated size said (no size known, rounding): once more, scaled into the cap
        const scale = Math.min((cap.side - 2) / Math.max(s.width, s.height), cap.pixels ? Math.sqrt((cap.pixels * 0.99) / (s.width * s.height)) : Infinity);
        dpi = Math.max(1, Math.floor(dpi * scale));
        buf = (await draw(p.page, p.page, dpi, p.size)).get(p.page);
        s = buf && imageSize(buf);
        lowered = 'pixel_cap';
      }
      if (!fitsCap(s, cap)) {
        throw new DocError('PARSE_FAILED', `rendered page ${p.page} exceeds the ${cap.side} px cap`);
      }
      // the highest DPI whose image fits the byte budget, where the tool chose the DPI (bytes scale with the area)
      for (let k = 0; fitBytes && buf.length > cap.bytes && k < 4 && dpi > 1; k++) {
        dpi = Math.max(1, Math.floor(dpi * Math.sqrt(cap.bytes / buf.length) * 0.95));
        buf = (await draw(p.page, p.page, dpi, p.size)).get(p.page);
        s = buf && imageSize(buf);
        if (!s) throw new DocError('PARSE_FAILED', `pdftoppm produced no image for page ${p.page}`);
        lowered = 'byte_budget';
      }
      if (buf.length > cap.bytes) throw overBudget(p, buf.length, dpi, options, cap);
      const ext = options.image_format === 'png' ? 'png' : 'jpg';
      const target = path.join(RENDER_DIR, `${sha16}-p${p.page}-r2-${cacheKey}@${dpi}.${ext}`);
      await atomicWriteFile(target, buf);
      const sourceSHA = session ? await session.sha256() : null;
      await atomicWriteFile(target + '.source.json', JSON.stringify({ schema: 1, source_sha256: sourceSHA, source_path: session?.realpath ?? null,
        page: p.page, region: region ?? [0, 0, 1, 1], coordinate_space: 'normalized_displayed_page', dpi, requested_dpi: options.dpi,
        image_sha256: sha256Bytes(buf), image_width: s.width, image_height: s.height, encoding: options.image_format,
        side_cap: cap.side, max_pixels: cap.pixels, max_bytes: cap.bytes, lowered_by: lowered }));
      images.push({ page: p.page, path: target, bytes: buf.length, sha256: sha256Bytes(buf), mime: `image/${options.image_format}`, width: s.width, height: s.height, dpi, requested_dpi: options.dpi, region, image_format: options.image_format, side_cap: cap.side, lowered_by: lowered });
    }
    await fs.rm(outDir, { recursive: true, force: true }).catch(() => {});
    images.sort((a, b) => a.page - b.page);
    return { images, job: ownJob ?? session?.jobId ?? null };
  } finally {
    if (ownJob) await cleanupJob(ownJob).catch(() => {});
  }
}

/** A requested render over the byte budget: refused, with the parts at the same DPI that fit (nothing is shrunk). */
function overBudget(p, bytes, dpi, options, cap) {
  const mb = (n) => `${Math.round((n / 1e6) * 100) / 100} MB`;
  // the message must fit the 320 characters a tool error keeps (tools.js structuredError)
  const parts = splitRegion(options.region ?? [0, 0, 1, 1], p.size, Math.min(6, Math.ceil(bytes / (0.85 * cap.bytes))));
  return new DocError('TOO_LARGE', `page ${p.page} ${options.image_format.toUpperCase()} at ${dpi} dpi is ${mb(bytes)}, over the ${mb(cap.bytes)} image budget; nothing was shrunk. `
    + `Read it in ${parts.length} parts: view:"image", range:"${p.page}", dpi:${dpi}, region ${parts.map((r) => JSON.stringify(r)).join(' / ')}`);
}
