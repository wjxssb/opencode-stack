// Visual channel for document reads: how rendered files become tool-result
// image content, and how standalone image files are prepared for a
// vision-capable model. Which pages to look at is the model's choice
// (document_read view=image / both); view=auto sends text only (0.7.2: the
// page-picking heuristic missed vector charts and shapes, audit 2026-11-14).
import fs from 'node:fs/promises';
import path from 'node:path';
import { jobPaths, VENV } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { RENDER_DIR, imageLimits } from './render.js';
import { runChild, mkdirp, atomicWriteFile, sha256Bytes, newJobId, DocError } from './util.js';

export const AUTO_MAX_IMAGES = 4;
export const AUTO_MAX_IMAGE_BYTES = 4 * 1024 * 1024; // per response
// Claude Code image limits (2.1.280, JC): ≤2000 px per side, base64 ≤5 MB,
// re-encoded toward a 3 932 160-byte raw target — the defaults of imageLimits()
// when the calling model declares no vision limits of its own
export const IMAGE_LONG_EDGE = 2000;
export const IMAGE_TARGET_RAW_BYTES = 3_932_160;
// a picture whose lossless PNG is over the byte budget: the same pixels as JPEG at this quality, chroma not subsampled
export const IMAGE_JPEG_QUALITY = 90;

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

/** The image type of a payload's magic bytes, or undefined for anything else. */
export function sniffImageMime(buf) {
  if (buf.length >= 8 && buf.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) return 'image/png';
  if (buf.length >= 3 && buf[0] === 0xff && buf[1] === 0xd8 && buf[2] === 0xff) return 'image/jpeg';
  if (buf.length >= 4 && buf.subarray(0, 4).toString('latin1') === 'GIF8') return 'image/gif';
  if (buf.length >= 12 && buf.subarray(0, 4).toString('latin1') === 'RIFF' && buf.subarray(8, 12).toString('latin1') === 'WEBP') return 'image/webp';
  return undefined;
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
    // the bytes decide: a provider refuses a request whose image type disagrees with its payload, and the
    // session history resends it every turn (2026-11-21: PNG previews labelled image/jpeg)
    const mime = sniffImageMime(buf) ?? f.mime ?? mimeOf(f.path);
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
    ...(im.requested_dpi ? { requested_dpi: im.requested_dpi } : {}),
    ...(im.region ? { source_region: im.region, source_coordinate_space: 'normalized_displayed_page' } : {}),
    bbox: [0, 0, im.width, im.height], coordinate_space: im.region ? 'rendered_region_pixels' : 'rendered_page_pixels',
  };
}

// Sandboxed Pillow pass (MinerU venv — CPU only, no network, no devices): EXIF-orient, first frame, the region cut
// from the picture's own pixels, fitted to the model's side and pixel limits; lossless PNG when it fits the byte
// budget, else the same pixels as JPEG quality 90 with 4:4:4 chroma, and only then smaller (never dropped for bytes).
const PREP_SCRIPT = `
import json, math, os, sys
from PIL import Image, ImageOps
Image.MAX_IMAGE_PIXELS = 150_000_000
src, base, side, pixels, target = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
region = json.loads(sys.argv[6]) if len(sys.argv) > 6 else None
quality = int(sys.argv[7]) if len(sys.argv) > 7 else 90
im = Image.open(src)
fmt = (im.format or '').upper()
try:
    im.seek(0)
except Exception:
    pass
im = ImageOps.exif_transpose(im)
W, H = im.size
box = None
if region:
    l, t, r, b = region
    x0, y0 = min(W - 1, math.floor(l * W)), min(H - 1, math.floor(t * H))
    box = [x0, y0, max(x0 + 1, min(W, math.ceil(r * W))), max(y0 + 1, min(H, math.ceil(b * H)))]
    im = im.crop(tuple(box))
if im.mode not in ('RGB', 'RGBA', 'L', 'LA'):
    im = im.convert('RGBA' if ('A' in im.getbands() or 'transparency' in im.info) else 'RGB')
w, h = im.size
s = min(1.0, side / float(max(w, h)))
if pixels > 0:
    s = min(s, math.sqrt(pixels / float(w * h)))
reduced = []
if s < 1.0:
    # rounded down so the pixel cap holds; the epsilon keeps a side that is exactly the cap from losing a pixel
    im = im.resize((max(1, int(w * s + 1e-6)), max(1, int(h * s + 1e-6))), Image.LANCZOS)
    reduced.append('pixel_cap')
out = base + '.png'
im.save(out, 'PNG', optimize=True)
enc = {'format': 'png', 'quality': None, 'subsampling': None}
png_bytes = os.path.getsize(out)
if png_bytes > target:
    os.remove(out)
    flat = im
    if im.mode in ('RGBA', 'LA'):
        rgba = im.convert('RGBA')
        flat = Image.new('RGB', rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel('A'))
    elif im.mode not in ('RGB', 'L'):
        flat = im.convert('RGB')
    out = base + '.jpg'
    shown, k = flat, 1.0
    shown.save(out, 'JPEG', quality=quality, subsampling=0, optimize=True)
    for step in range(16):
        if os.path.getsize(out) <= target:
            break
        # bytes follow the area: the side that should fit, from the full-size pixels each time (no resampling twice)
        k *= max(0.5, min(0.95, math.sqrt(target / float(os.path.getsize(out))) * 0.97))
        shown = flat.resize((max(1, int(flat.width * k)), max(1, int(flat.height * k))), Image.LANCZOS)
        shown.save(out, 'JPEG', quality=quality, subsampling=0, optimize=True)
        if 'byte_budget' not in reduced:
            reduced.append('byte_budget')
    if os.path.getsize(out) > target:
        raise ValueError('IMAGE_BUDGET_EXCEEDED: the picture does not fit the image byte budget even as a small JPEG')
    im = shown
    enc = {'format': 'jpeg', 'quality': quality, 'subsampling': '4:4:4'}
print(json.dumps({'src_format': fmt, 'src_w': W, 'src_h': H, 'region_px': box, 'out': out, 'w': im.size[0], 'h': im.size[1],
                  'png_bytes': png_bytes, 'reduced': reduced, **enc}))
`;

// what a prepared picture's cache entry keeps besides the image itself
const META_KEYS = ['src_format', 'src_w', 'src_h', 'w', 'h', 'region', 'region_px', 'format', 'quality', 'subsampling', 'png_bytes', 'reduced', 'side_cap'];

async function prepareStaged(jobId, info, ext, limits, region) {
  const p = jobPaths(jobId);
  const sha16 = info.sha256.slice(0, 16);
  const side = region ? limits.maxSide : limits.overviewSide;
  // everything that decides the pixels sent: the limits they were fitted to and the region
  const key = sha256Bytes(Buffer.from(JSON.stringify({ v: 3, side, pixels: limits.maxPixels, bytes: limits.maxBytes, region, quality: IMAGE_JPEG_QUALITY }))).slice(0, 16);
  const stem = `${sha16}-img-v3-${key}`;
  const metaFile = path.join(RENDER_DIR, `${stem}.json`);
  let names = [];
  try { names = await fs.readdir(RENDER_DIR); } catch { /* none yet */ }
  const hit = names.find((n) => n === `${stem}.png` || n === `${stem}.jpg`);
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
    '--', `${VENV}/bin/python`, '/work/prep.py', `/work/in/input.${ext}`, '/work/out/img',
    String(side), String(limits.maxPixels ?? 0), String(limits.maxBytes), JSON.stringify(region), String(IMAGE_JPEG_QUALITY),
  ];
  const r = await runChild('bwrap', args, { timeoutMs: 60_000 });
  if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
  if (r.code !== 0) throw new DocError('PARSE_FAILED', `image preparation failed: ${(r.stderr || '').trim().split('\n').pop()?.slice(0, 200)}`);
  let meta;
  try { meta = JSON.parse(r.stdout.trim().split('\n').pop()); } catch { throw new DocError('PARSE_FAILED', 'image preparation produced no metadata'); }
  const outName = path.basename(meta.out);
  const buf = await fs.readFile(path.join(p.work, 'out', outName));
  const target = path.join(RENDER_DIR, `${stem}${path.extname(outName)}`);
  await atomicWriteFile(target, buf);
  const keep = Object.fromEntries(META_KEYS.map((k) => [k, k === 'region' ? region : k === 'side_cap' ? side : meta[k] ?? null]));
  await atomicWriteFile(metaFile, JSON.stringify(keep));
  return { sha256: info.sha256, bytes_in: info.bytes, path: target, bytes: buf.length, image_sha256: sha256Bytes(buf), mime: mimeOf(target), ...keep, cached: false };
}

/**
 * Prepare an image file for a vision model, within the calling model's limits (render.js imageLimits): the whole
 * picture within its overview side, or `region` ([left, top, right, bottom] fractions of the displayed picture) cut
 * from its own pixels and drawn up to its maxSide. Cached by content and limits: renders/<sha16>-img-v3-<key>.{png,jpg}.
 * @param {object} a {fd (FileHandle, consumed), ext, limits?, region?}
 */
export async function prepareImageFile({ fd, ext, limits = imageLimits(), region = null }) {
  const jobId = newJobId('doc-img');
  try {
    const info = await stageInput(jobId, fd, `.${ext}`);
    return await prepareStaged(jobId, info, ext, limits, region);
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

/** prepareImageFile for picture bytes held in memory (notebook outputs, analysis charts). */
export async function prepareImageBuffer({ buf, ext, limits = imageLimits(), region = null }) {
  const jobId = newJobId('doc-img');
  try {
    await mkdirp(jobPaths(jobId).inDir);
    await fs.writeFile(path.join(jobPaths(jobId).inDir, `input.${ext}`), buf);
    return await prepareStaged(jobId, { sha256: sha256Bytes(buf), bytes: buf.length }, ext, limits, region);
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

/**
 * Whether a picture of this size and these bytes must be prepared before a model with `limits` is shown it whole.
 * A size its header does not state (GIF, WebP) is judged by its bytes alone, as Core would take it.
 */
export function needsPreparation({ width, height, bytes }, limits) {
  const sized = width > 0 && height > 0;
  return bytes > limits.maxBytes || (sized && (Math.max(width, height) > limits.overviewSide
    || (limits.maxPixels != null && width * height > limits.maxPixels)));
}

/** The file extension Pillow is handed for an image type. */
export const extOfImageMime = (mime) => ({ 'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp' })[mime] ?? 'png';

/** How a prepared picture was encoded, as a few words of result text. */
export function encodingNote(img, limits) {
  const mb = (n) => `${Math.round((n / 1048576) * 100) / 100} MiB`;
  if (img.format !== 'jpeg') return 'lossless PNG';
  return `JPEG quality ${img.quality}, ${img.subsampling} chroma: its lossless PNG was ${mb(img.png_bytes)}, over the ${mb(limits.maxBytes)} image budget${(img.reduced ?? []).includes('byte_budget') ? '; made smaller only after that' : ', so the pixels are the same'}`;
}
