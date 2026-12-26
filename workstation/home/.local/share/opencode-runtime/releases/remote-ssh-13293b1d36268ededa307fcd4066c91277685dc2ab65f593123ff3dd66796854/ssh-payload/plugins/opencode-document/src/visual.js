// Visual channel for document reads (R-opt V1/V2): which pages deserve a
// rendered image next to their text, how rendered files become tool-result
// image content, and how standalone image files are prepared for a
// vision-capable model.
//
// Claude's PDF handling gives the model every page as text AND image. Here
// the text path stays primary (bounded, locator-headed) and images are added
// only where text is known to be lossy: tables, figures, display equations,
// image-dominant or scanned pages, and pages whose text came from OCR.
import fs from 'node:fs/promises';
import path from 'node:path';
import { jobPaths, VENV } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { RENDER_DIR } from './render.js';
import { runChild, mkdirp, atomicWriteFile, sha256Bytes, newJobId, DocError } from './util.js';
import { isImageBlock, isEquationBlock } from './projection.js';

export const AUTO_MAX_IMAGES = 4;
export const AUTO_MAX_IMAGE_BYTES = 4 * 1024 * 1024; // per response
export const VISUAL_MIN_COVERAGE = 0.3;
// Claude Code image limits (2.1.280, JC): ≤2000 px per side, base64 ≤5 MB,
// re-encoded toward a 3 932 160-byte raw target
export const IMAGE_LONG_EDGE = 2000;
export const IMAGE_TARGET_RAW_BYTES = 3_932_160;

const DISPLAY_EQ = new Set(['interline_equation', 'equation']);

/**
 * Pages (1-based) among `candidates` whose text is known to be lossy, with
 * the first matching reason each.
 * @param {object} res  routeDocument() result
 * @param {number[]} candidates
 */
export function visualPages(res, candidates) {
  const basic = new Set(Array.isArray(res.pages_by_tier?.basic) ? res.pages_by_tier.basic : []);
  const visualFallback = new Set(res.requires_visual_fallback ?? []);
  const byPage = new Map((res.index?.pages ?? []).map((p) => [p.page, p]));
  const out = [];
  for (const pg of candidates) {
    let reason = null;
    if (visualFallback.has(pg)) reason = 'no_usable_text';
    else if (basic.has(pg)) reason = 'ocr_text';
    else {
      const blocks = byPage.get(pg)?.blocks ?? [];
      if (blocks.some((b) => b.type === 'table')) reason = 'table';
      else if (blocks.some((b) => isImageBlock(b.type))) reason = 'figure';
      else if (blocks.some((b) => DISPLAY_EQ.has(b.type) || (isEquationBlock(b.type) && b.type !== 'inline_equation'))) reason = 'equation';
      else {
        const cov = res.page_signals?.[pg]?.image_coverage;
        if (typeof cov === 'number' && cov >= VISUAL_MIN_COVERAGE) reason = 'image_coverage';
      }
    }
    if (reason) out.push({ page: pg, reason });
  }
  return out;
}

/** Pages whose content this response actually covered (for auto attach). */
export function coveredPages(requested, locators, next, extraNoText = []) {
  const emitted = new Set();
  for (const loc of locators ?? []) {
    const m = /\/page:(\d+)/.exec(loc);
    if (m) emitted.add(Number(m[1]));
  }
  if (!next) return requested.slice(); // the response reached the end of the request
  const last = emitted.size ? Math.max(...emitted) : null;
  return requested.filter((pg) => emitted.has(pg) || (last != null && pg < last && extraNoText.includes(pg)));
}

function mimeOf(file) {
  const ext = path.extname(file).toLowerCase();
  if (ext === '.png') return 'image/png';
  if (ext === '.jpg' || ext === '.jpeg') return 'image/jpeg';
  if (ext === '.gif') return 'image/gif';
  if (ext === '.webp') return 'image/webp';
  return 'application/octet-stream';
}

/**
 * Tool-result image content (the shape the built-in read tool returns:
 * core/src/tool/plugin/read.ts toModelContent).
 */
export async function imageContent(files) {
  const parts = [];
  for (const f of files) {
    const buf = await fs.readFile(f.path);
    if (f.sha256 && sha256Bytes(buf) !== f.sha256) {
      throw new DocError('UNREADABLE', 'rendered image changed before attachment; read the page again');
    }
    const mime = f.mime ?? mimeOf(f.path);
    parts.push({ type: 'file', uri: `data:${mime};base64,${buf.toString('base64')}`, mime, name: f.name ?? path.basename(f.path) });
  }
  return parts;
}

/** Provenance of the exact page image attached, in rendered-page pixels. */
export function pageImageEvidence(im, sourceSha256, sourcePath) {
  return {
    page: im.page, source_path: sourcePath, source_sha256: sourceSha256,
    image_sha256: im.sha256, sha256: im.sha256, mime: im.mime,
    width: im.width, height: im.height, bytes: im.bytes, dpi: im.dpi,
    bbox: [0, 0, im.width, im.height], coordinate_space: 'rendered_page_pixels',
  };
}

// Sandboxed Pillow pass (MinerU venv — CPU only, no network, no devices):
// EXIF-orient, first frame, downscale to IMAGE_LONG_EDGE, re-encode as JPEG
// (photographic sources) or PNG (everything else).
const PREP_SCRIPT = `
import json, sys
from PIL import Image, ImageOps
Image.MAX_IMAGE_PIXELS = 150_000_000
import os
src, base, edge, target = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
im = Image.open(src)
fmt = (im.format or '').upper()
try:
    im.seek(0)
except Exception:
    pass
im = ImageOps.exif_transpose(im)
w, h = im.size
s = min(1.0, edge / float(max(w, h)))
if s < 1.0:
    im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
if fmt in ('JPEG', 'WEBP', 'MPO') and im.mode in ('RGB', 'L', 'CMYK', 'YCbCr'):
    out = base + '.jpg'
    im.convert('RGB').save(out, 'JPEG', quality=88, optimize=True)
else:
    if im.mode not in ('RGB', 'RGBA', 'L', 'LA'):
        im = im.convert('RGBA' if ('A' in im.getbands() or 'transparency' in im.info) else 'RGB')
    out = base + '.png'
    im.save(out, 'PNG', optimize=True)
# over the raw target: JPEG at falling quality, then smaller, until it fits
if os.path.getsize(out) > target:
    rgb = im.convert('RGB')
    for q in (85, 75, 60, 45):
        out = base + '.jpg'
        rgb.save(out, 'JPEG', quality=q, optimize=True)
        if os.path.getsize(out) <= target:
            break
    while os.path.getsize(out) > target and max(rgb.size) > 64:
        rgb = rgb.resize((max(1, rgb.size[0] * 3 // 4), max(1, rgb.size[1] * 3 // 4)), Image.LANCZOS)
        rgb.save(out, 'JPEG', quality=75, optimize=True)
    im = rgb
    if os.path.exists(base + '.png'):
        os.remove(base + '.png')
print(json.dumps({'src_format': fmt, 'src_w': w, 'src_h': h, 'out': out, 'w': im.size[0], 'h': im.size[1]}))
`;

/**
 * Prepare an image file for a vision model. Cached by content:
 * renders/<sha16>-img@<edge>.{png,jpg}.
 * @param {object} a {fd (FileHandle, consumed), ext}
 */
export async function prepareImageFile({ fd, ext }) {
  const jobId = newJobId('doc-img');
  const p = jobPaths(jobId);
  try {
    const info = await stageInput(jobId, fd, `.${ext}`);
    const sha16 = info.sha256.slice(0, 16);
    let names = [];
    try { names = await fs.readdir(RENDER_DIR); } catch { /* none yet */ }
    const hit = names.find((n) => n === `${sha16}-img@${IMAGE_LONG_EDGE}.png` || n === `${sha16}-img@${IMAGE_LONG_EDGE}.jpg`);
    const metaFile = path.join(RENDER_DIR, `${sha16}-img@${IMAGE_LONG_EDGE}.json`);
    if (hit) {
      const file = path.join(RENDER_DIR, hit);
      const buf = await fs.readFile(file);
      let meta = {};
      try { meta = JSON.parse(await fs.readFile(metaFile, 'utf8')); } catch { /* meta optional */ }
      return { sha256: info.sha256, bytes_in: info.bytes, path: file, bytes: buf.length, image_sha256: sha256Bytes(buf), mime: mimeOf(file), ...meta, cached: true };
    }
    await mkdirp(path.join(p.work, 'out'));
    await fs.writeFile(path.join(p.work, 'prep.py'), PREP_SCRIPT);
    const args = [
      ...baseBwrapArgs(),
      '--bind', p.work, '/work',
      '--ro-bind', VENV, VENV,
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PYTHONDONTWRITEBYTECODE: '1', OMP_NUM_THREADS: '2' }),
      '--', `${VENV}/bin/python`, '/work/prep.py', `/work/in/input.${ext}`, '/work/out/img', String(IMAGE_LONG_EDGE), String(IMAGE_TARGET_RAW_BYTES),
    ];
    const r = await runChild('bwrap', args, { timeoutMs: 60_000 });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.code !== 0) throw new DocError('PARSE_FAILED', `image preparation failed: ${(r.stderr || '').trim().split('\n').pop()?.slice(0, 200)}`);
    let meta;
    try { meta = JSON.parse(r.stdout.trim().split('\n').pop()); } catch { throw new DocError('PARSE_FAILED', 'image preparation produced no metadata'); }
    const outName = path.basename(meta.out);
    const buf = await fs.readFile(path.join(p.work, 'out', outName));
    const target = path.join(RENDER_DIR, `${sha16}-img@${IMAGE_LONG_EDGE}${path.extname(outName)}`);
    await atomicWriteFile(target, buf);
    const keep = { src_format: meta.src_format, src_w: meta.src_w, src_h: meta.src_h, w: meta.w, h: meta.h };
    await atomicWriteFile(metaFile, JSON.stringify(keep));
    return { sha256: info.sha256, bytes_in: info.bytes, path: target, bytes: buf.length, image_sha256: sha256Bytes(buf), mime: mimeOf(target), ...keep, cached: false };
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}
