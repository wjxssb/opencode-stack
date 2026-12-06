// What each page image of a read shows, and how readable it is.
//
// A page image used to say only its pixel size and DPI, so a model could not
// tell that the text it was squinting at was 6 px tall, nor what to ask for
// instead. Each image now gets a view record: the part of the page it shows,
// the DPI asked for and used, pixels per PDF point, and — where the page has
// a text layer — the smallest common text height inside the view, in image
// pixels. The convention is the browser and sandbox tools' (`readability`,
// MIN_TEXT_IMAGE_PX): a vision model reads text down to about 9 image pixels
// tall. Under that, the record names the next call: the DPI that makes the
// text readable when the view still fits the pixel cap, else tiles of it.
//
// The same views are stated for Core's perception journal as `image_views`
// (core execution/journal.ts viewsOf; Visual's src/views.js): the source by
// sha256 and size, per view its source box, output size, scale and the
// sha256 of the picture given. A PDF has pages, the record one coordinate
// space: pages are stacked top to bottom in page order, one unit per PDF
// point, each page rounded to whole points — so a view of page 3 covers
// page 3's slot only, and the whole source is covered when every page is.
import { capDpi, imageLimits, RENDER_MAX_EDGE, RENDER_MAX_DPI } from './render.js';
import { ensurePageGeometry, ensurePageWords, textHeights } from './wordboxes.js';

export const MIN_TEXT_IMAGE_PX = 9;
/** Views Core keeps per result (journal.ts VIEWS). Past it a result says how many it left out. */
export const VIEW_LIMIT = 16;
// tiles named in the result text; the machine block keeps them all
const TILES_SHOWN = 12;
const REASON_MAX = 300;

const r1 = (n) => Math.round(n * 10) / 10;
const r3 = (n) => Math.round(n * 1e3) / 1e3;
const r4 = (n) => Math.round(n * 1e4) / 1e4;

/** The caller's stated reason for a view or a search, as one line (null when none was given). */
export function reasonOf(input) {
  const said = typeof input?.reason === 'string' ? input.reason.replace(/\s+/g, ' ').trim() : '';
  return said ? said.slice(0, REASON_MAX) : null;
}

/**
 * The view of `box` (points) that draws text `heightPt` tall at MIN_TEXT_IMAGE_PX or more: {dpi, text_px} for the
 * same area when it fits the pixel cap, else {dpi, text_px, grid, tiles} — the area cut into overlapping tiles
 * (normalized page regions) that each fit. null when the view is already at the DPI that would be asked for.
 * A whole page is drawn within the model's overview side, a region within its larger maxSide (render.js): a page
 * that only fits the larger one is named as the region [0,0,1,1] ({dpi, text_px, region}).
 */
export function sharperView(box, size, heightPt, dpiNow, limits = imageLimits(), whole = false) {
  const dpi = Math.min(RENDER_MAX_DPI, Math.ceil((72 * MIN_TEXT_IMAGE_PX) / heightPt / 10) * 10);
  const [w, h] = [box[2] - box[0], box[3] - box[1]];
  const text_px = r1((heightPt * dpi) / 72);
  if (dpi <= dpiNow) return null;
  if (capDpi([w, h], whole ? limits.overviewSide : limits.maxSide, limits.maxPixels) >= dpi) return { dpi, text_px };
  if (whole && capDpi([w, h], limits.maxSide, limits.maxPixels) >= dpi) {
    return { dpi, text_px, region: [box[0] / size[0], box[1] / size[1], box[2] / size[0], box[3] / size[1]].map((n) => r4(Math.min(1, Math.max(0, n)))) };
  }
  // a tile is at most 0.99 of what the cap allows at this DPI: 0.95 of it, plus an overlap so no line is cut in two
  const tileSide = Math.min(limits.maxSide, limits.maxPixels ? Math.floor(Math.sqrt(limits.maxPixels)) : Infinity);
  const most = ((tileSide - 2) * 72) / dpi;
  const cols = Math.ceil(w / (0.95 * most));
  const rows = Math.ceil(h / (0.95 * most));
  const lap = 0.02 * most;
  const tiles = [];
  for (let j = 0; j < rows; j++) {
    for (let i = 0; i < cols; i++) {
      const x0 = box[0] + (i * w) / cols - (i ? lap : 0);
      const y0 = box[1] + (j * h) / rows - (j ? lap : 0);
      const x1 = box[0] + ((i + 1) * w) / cols + (i < cols - 1 ? lap : 0);
      const y1 = box[1] + ((j + 1) * h) / rows + (j < rows - 1 ? lap : 0);
      tiles.push([x0 / size[0], y0 / size[1], x1 / size[0], y1 / size[1]].map((n) => r4(Math.min(1, Math.max(0, n)))));
    }
  }
  return { dpi, text_px, grid: [cols, rows], tiles };
}

/**
 * One rendered image (render.js) as a view record.
 * @param {object} im      {page, region, dpi, requested_dpi, width, height, sha256, mime}
 * @param {number[]|null} size   displayed page size in points; estimated from the image when unknown
 * @param {object[]|null} words  the page's text-layer words; [] = no text layer; null = not measured
 * @param {object} limits  the calling model's image limits (render.js imageLimits): the next call fits them
 */
export function viewRecord(im, size, words, limits = imageLimits()) {
  const region = im.region ?? [0, 0, 1, 1];
  const pxPerPt = im.dpi / 72;
  const [W, H] = size ?? [im.width / pxPerPt / (region[2] - region[0]), im.height / pxPerPt / (region[3] - region[1])];
  const box = [region[0] * W, region[1] * H, region[2] * W, region[3] * H];
  const requested = im.requested_dpi ?? im.dpi;
  const lowered = im.lowered_by ?? (im.dpi < requested ? 'pixel_cap' : null);
  const view = {
    page: im.page, kind: im.region ? 'detail' : 'page', region,
    box_pt: box.map(r1), page_size_pt: [r1(W), r1(H)],
    dpi_requested: requested, dpi: im.dpi, dpi_lowered_by_pixel_cap: lowered === 'pixel_cap',
    ...(lowered === 'byte_budget' ? { dpi_lowered_by_byte_budget: true } : {}),
    pixel_cap: im.side_cap ?? (im.region ? limits.maxSide : limits.overviewSide),
    width: im.width, height: im.height, px_per_pt: r3(pxPerPt),
    unreadable_under_pt: r1(MIN_TEXT_IMAGE_PX / pxPerPt),
    image_sha256: im.sha256, format: im.mime === 'image/png' ? 'png' : 'jpeg',
  };
  if (words == null) return { ...view, text_layer: null, readable: null };
  if (!words.length) return { ...view, text_layer: false, readable: null };
  const heights = textHeights(words, box);
  if (!heights) return { ...view, text_layer: true, text_in_view: false, readable: null };
  const px = r1(heights.common_small_pt * pxPerPt);
  const readable = px >= MIN_TEXT_IMAGE_PX;
  return {
    ...view, text_layer: true, text_in_view: true,
    smallest_common_text_pt: heights.common_small_pt, smallest_common_text_px: px,
    smallest_text_pt: heights.smallest_pt, smallest_text_px: r1(heights.smallest_pt * pxPerPt),
    readable,
    ...(readable ? {} : { next: sharperView(box, [W, H], heights.common_small_pt, im.dpi, limits, !im.region) }),
  };
}

const call = (page, dpi, region) => `document_read { path, view:"image", range:"${page}", dpi:${dpi}${region ? `, region:${JSON.stringify(region)}` : ''} }`;

/** A view record as one line of result text (`limits`: the calling model's, for the calls it names). */
export function viewLine(v, limits = imageLimits()) {
  const lowered = v.dpi_lowered_by_byte_budget
    ? ` (requested ${v.dpi_requested}, lowered to fit the image byte budget; image_format:"jpeg" keeps the pixels)`
    : v.dpi_lowered_by_pixel_cap ? ` (requested ${v.dpi_requested}, lowered by the ${v.pixel_cap ?? RENDER_MAX_EDGE} px cap)` : '';
  const head = `p${v.page} ${v.kind === 'page' ? 'whole page' : 'detail'} ${JSON.stringify(v.region)}: ${v.width}×${v.height} px @ ${v.dpi} dpi`
    + `${lowered}, ${v.px_per_pt} px/pt`
    + ` (text under about ${v.unreadable_under_pt} pt = ${MIN_TEXT_IMAGE_PX} px tall may be unreadable in this image)`;
  if (v.text_layer == null) return `${head}; text size not measured`;
  if (v.text_layer === false) {
    const dpi = Math.min(300, capDpi([v.page_size_pt[0] / 2, v.page_size_pt[1] / 2], limits.maxSide, limits.maxPixels));
    return `${head}; text size unknown (scanned page, no text layer) — a region at higher dpi shows detail, e.g. ${call(v.page, dpi, [0, 0, 0.5, 0.5])}`;
  }
  if (!v.text_in_view) return `${head}; no text-layer words in this view (figure or image: text size unknown)`;
  const measured = `smallest common text ${v.smallest_common_text_pt} pt = ${v.smallest_common_text_px} px`;
  if (v.readable) {
    const stray = v.smallest_text_px < MIN_TEXT_IMAGE_PX ? `; a little text is smaller (${v.smallest_text_pt} pt = ${v.smallest_text_px} px)` : '';
    return `${head}; ${measured}: readable${stray}`;
  }
  const n = v.next;
  if (!n) return `${head}; ${measured}: NOT readable, and ${v.dpi} dpi is the maximum`;
  const short = n.text_px < MIN_TEXT_IMAGE_PX ? ` (${RENDER_MAX_DPI} dpi is the maximum)` : '';
  if (!n.tiles) return `${head}; ${measured}: NOT readable → ${call(v.page, n.dpi, n.region ?? (v.kind === 'page' ? null : v.region))} shows it at ${n.text_px} px${short}`;
  const rest = n.tiles.slice(1, TILES_SHOWN).map((t) => JSON.stringify(t)).join(' ');
  return `${head}; ${measured}: NOT readable → ${n.dpi} dpi shows it at ${n.text_px} px${short}, which does not fit the pixel cap in one image: read it in ${n.tiles.length} tiles (${n.grid[0]}×${n.grid[1]}), `
    + `${call(v.page, n.dpi, n.tiles[0])}${rest ? `, then the same call with region ${rest}` : ''}${n.tiles.length > TILES_SHOWN ? ` … (${n.tiles.length - TILES_SHOWN} more in the machine block)` : ''}`;
}

/**
 * `image_views` for Core: one record for the PDF, pages stacked top to bottom in whole points.
 * @param {string} sourceSha256  the PDF's sha256
 * @param {Array<number[]|null>} geometry  every page's displayed [w, h] (ensurePageGeometry)
 * @returns {object|null} null when a page's size is unknown (no common space) or nothing was shown
 */
export function statedViews(sourceSha256, geometry, views) {
  if (!views.length || !geometry?.length || !geometry.every(Boolean) || !/^[0-9a-f]{64}$/.test(sourceSha256 ?? '')) return null;
  const slots = geometry.map(([w, h]) => [Math.max(1, Math.round(w)), Math.max(1, Math.round(h))]);
  const tops = [];
  let total = 0;
  for (const slot of slots) { tops.push(total); total += slot[1]; }
  const stated = views.filter((v) => slots[v.page - 1] && v.image_sha256).map((v) => {
    const [w, h] = slots[v.page - 1];
    const x = Math.min(w - 1, Math.round(v.region[0] * w));
    const y = Math.min(h - 1, Math.round(v.region[1] * h));
    const width = Math.max(1, Math.round(v.region[2] * w) - x);
    const height = Math.max(1, Math.round(v.region[3] * h) - y);
    return {
      kind: v.kind === 'page' ? `page ${v.page}` : `page ${v.page} detail`,
      source: { x, y: tops[v.page - 1] + y, width, height },
      output: { width: v.width, height: v.height },
      scale_x: r4(v.width / width), scale_y: r4(v.height / height),
      // a page is drawn from its vector source at this scale, not enlarged from pixels
      upscaled: false, format: v.format, sha256: v.image_sha256, page: v.page, dpi: v.dpi,
    };
  });
  if (!stated.length) return null;
  return {
    source_sha256: sourceSha256,
    source_width: Math.max(...slots.map((s) => s[0])), source_height: total,
    source_kind: 'pdf', source_pages: slots.length,
    source_space: 'PDF points (1/72 in); pages stacked top to bottom in page order, each from x = 0 and rounded to whole points',
    views: stated.slice(0, VIEW_LIMIT),
    ...(stated.length > VIEW_LIMIT ? { views_omitted: stated.length - VIEW_LIMIT } : {}),
  };
}

/**
 * `image_views` for an image file (visual.js prepareImageFile): the file is the source, the prepared picture its one
 * view — the whole picture, or the region cut from its displayed pixels (`region_px` [x0, y0, x1, y1]).
 */
export function imageFileViews(img) {
  if (!(img?.src_w > 0) || !(img?.src_h > 0) || !(img?.w > 0) || !(img?.h > 0) || !/^[0-9a-f]{64}$/.test(img.sha256 ?? '')) return null;
  const box = Array.isArray(img.region_px) && img.region_px.length === 4 ? img.region_px : [0, 0, img.src_w, img.src_h];
  const [width, height] = [box[2] - box[0], box[3] - box[1]];
  return {
    source_sha256: img.sha256, source_width: img.src_w, source_height: img.src_h,
    views: [{
      kind: img.region_px ? 'detail' : 'overview', source: { x: box[0], y: box[1], width, height }, output: { width: img.w, height: img.h },
      scale_x: r4(img.w / width), scale_y: r4(img.h / height), upscaled: img.w > width || img.h > height,
      format: img.mime === 'image/png' ? 'png' : 'jpeg', sha256: img.image_sha256,
    }],
  };
}

/**
 * View records, their result lines and the `image_views` record for the PDF page images of one result.
 * A failure to measure never fails the read: the views are then stated without text sizes.
 */
export async function describeViews(session, meta, images, sourceSha256, reason = null, limits = imageLimits()) {
  if (!images.length) return { views: [], lines: [], stated: null };
  let geometry = null;
  let words = new Map();
  let failed = null;
  try {
    geometry = await ensurePageGeometry(session, meta);
    words = await ensurePageWords(session, meta, [...new Set(images.map((im) => im.page))]);
  } catch (err) {
    if (err?.code === 'CANCELLED') throw err;
    failed = String(err?.message ?? err).replace(/\s+/g, ' ').slice(0, 120);
  }
  const views = images.map((im) => viewRecord(im, geometry?.[im.page - 1] ?? null, words.get(im.page) ?? null, limits));
  const lines = [
    `- Views${reason ? ` — reason: ${reason}` : ''} (region: [left,top,right,bottom] of the displayed page; text heights: word boxes, about 0.9 of the font size):`,
    ...views.map((v) => `  - ${viewLine(v, limits)}`),
    failed ? `  - text sizes not measured: ${failed}` : null,
  ].filter(Boolean);
  return { views, lines, stated: statedViews(sourceSha256, geometry, views) };
}
