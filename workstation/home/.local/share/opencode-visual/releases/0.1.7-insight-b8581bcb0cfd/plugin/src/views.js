// What a Visual tool showed a model, stated the way Core's `read` states it (`image_views`, tool/read-image.ts), so the kernel's
// perception ledger can tell what of a source was delivered and at what scale: the source by sha256 and size, and per view its
// kind, source box, output size, scale, whether it was enlarged, and the sha256 of the picture given. Core matches a view to a
// media part by that hash (execution/journal.ts viewsOf, perceivedOf). A view of a recording adds `time_ms: [start, end]`,
// the only way a time range reaches Core's coverage. Numbers and hashes only: no text, no paths.
//
// `audio_views` says the same of sound: which source milliseconds were measured or read as captions, and what came of it.
// Core (5.18 on) records it on the step as sound measured or read: mechanical coverage, never what a model heard.
import {createHash} from 'node:crypto';

/** Views Core keeps per result (journal.ts VIEWS). Past it a result says how many it left out. */
export const VIEW_LIMIT = 16;
/** Bytes the views may add to the CLI's one result line: the native shell keeps only the last 50 KiB of output. */
export const VIEWS_BYTES = 12_000;

const r2 = (n) => Math.round(n * 100) / 100;
const r4 = (n) => Math.round(n * 1e4) / 1e4;
export const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
/** A page or a player has no bytes to hash: this names it by what identifies it, and says so (`source_identity`). */
export const identityOf = (...parts) => sha256(parts.map(String).join('\n'));

/** One view: `box` is in source pixels (or CSS pixels of a page), `output` the picture's own pixels. */
export function viewOf({kind, box, output, format, sha256: hash, ...extra}) {
  const source = {x: r2(box.x), y: r2(box.y), width: r2(box.width), height: r2(box.height)};
  const scale_x = r4(output.width / box.width), scale_y = r4(output.height / box.height);
  return {kind, source, output: {width: output.width, height: output.height}, scale_x, scale_y,
    upscaled: output.width > box.width + 0.5 || output.height > box.height + 0.5, ...(format ? {format} : {}), ...(hash ? {sha256: hash} : {}), ...extra};
}

/** The record for one source. `views` past VIEW_LIMIT are counted, not kept. */
export function imageViews({source_sha256, source_width, source_height, ...extra}, views) {
  return {source_sha256, ...(Number.isFinite(source_width) && Number.isFinite(source_height) ? {source_width, source_height} : {}), ...extra,
    views: views.slice(0, VIEW_LIMIT), ...(views.length > VIEW_LIMIT ? {views_omitted: views.length - VIEW_LIMIT} : {})};
}

/** Whole video frames among views, one per source time however many views reach it: the number video_coverage states. */
export function framesExamined(views) {
  return new Set((views ?? []).filter((view) => view?.whole_frame === true && Array.isArray(view.time_ms)).map((view) => view.time_ms[0])).size;
}

/** A video frame's place in time: source-relative milliseconds it is shown for, its decoded PTS and its index. */
export function frameTime({pts_ms, t_ms, origin_ms = 0, frame_ms, frame_index, basis}) {
  const at = Number.isFinite(pts_ms) ? pts_ms : t_ms;
  if (!Number.isFinite(at)) return {};
  const start = r2(Math.max(0, at - (Number.isFinite(pts_ms) ? origin_ms : 0)));
  return {time_ms: [start, r2(start + (frame_ms > 0 ? frame_ms : 0))], ...(Number.isFinite(pts_ms) ? {pts_ms: r2(pts_ms)} : {}),
    frame_index: Number.isInteger(frame_index) ? frame_index : null, time_basis: basis ?? (Number.isFinite(pts_ms) ? 'decoded_pts_minus_stream_start' : 'sample_time')};
}

/** A `data:` URI's bytes, or undefined for a part given by reference. */
export function inlineBytes(part) {
  const uri = typeof part?.uri === 'string' ? part.uri : typeof part?.url === 'string' ? part.url : '';
  const comma = uri.indexOf(',');
  return uri.startsWith('data:') && comma > 0 && uri.slice(5, comma).endsWith(';base64') ? Buffer.from(uri.slice(comma + 1), 'base64') : undefined;
}

/** Pixels from a PNG or JPEG header, without decoding. */
export function headerSize(bytes) {
  if (!bytes || bytes.length < 24) return undefined;
  if (bytes.readUInt32BE(0) === 0x89504e47) return {width: bytes.readUInt32BE(16), height: bytes.readUInt32BE(20)};
  if (bytes[0] !== 0xff || bytes[1] !== 0xd8) return undefined;
  for (let at = 2; at + 9 < bytes.length;) {
    if (bytes[at] !== 0xff) { at++; continue; }
    const marker = bytes[at + 1], length = bytes.readUInt16BE(at + 2);
    if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) return {width: bytes.readUInt16BE(at + 7), height: bytes.readUInt16BE(at + 5)};
    at += 2 + length;
  }
  return undefined;
}

/** A view as the picture that was actually given: its hash and size are the delivered part's when the part is inline. */
export function delivered(view, part) {
  const {delivery: _delivery, ...kept} = view;
  const bytes = inlineBytes(part);
  if (!bytes) return kept;
  const size = headerSize(bytes) ?? kept.output;
  if (size.width === kept.output.width && size.height === kept.output.height) return {...kept, sha256: sha256(bytes)};
  return {...viewOf({...kept, box: kept.source, output: size, sha256: sha256(bytes)}), resized_after: kept.output};
}

/** Every picture of a page a browser tool shows: a page has no bytes, so its source is named by URL and document size. */
export function pageViews({href, docW, docH}, views, extra = {}) {
  const named = typeof href === 'string' && href.length > 0;
  return imageViews({source_sha256: named ? identityOf('opencode-visual/page', href, docW, docH) : identityOf('opencode-visual/unnamed-page', views[0]?.sha256 ?? ''),
    source_width: docW, source_height: docH, source_kind: 'page',
    source_identity: named ? 'sha256 of the page URL and document size in CSS px; not of bytes' : 'the page gave no URL: named by this picture alone', ...extra}, views);
}

/** The views of one result line, cut to VIEWS_BYTES so the line still fits the shell's tail. */
export function boundedViews(record) {
  if (!record) return undefined;
  let kept = record;
  while (Buffer.byteLength(JSON.stringify(kept)) > VIEWS_BYTES && kept.views.length) {
    const views = kept.views.slice(0, -1);
    kept = {...kept, views, views_omitted: (kept.views_omitted ?? 0) + 1};
  }
  return kept;
}

/** Sound a tool measured or read, by source milliseconds. `views`: {kind, produced, time_ms, ...numbers}. */
export function audioViews({source_sha256, duration_ms, ...extra}, views) {
  return {...(source_sha256 ? {source_sha256} : {}), ...(Number.isFinite(duration_ms) ? {duration_ms: Math.round(duration_ms)} : {}), ...extra,
    views: views.slice(0, VIEW_LIMIT), ...(views.length > VIEW_LIMIT ? {views_omitted: views.length - VIEW_LIMIT} : {})};
}
