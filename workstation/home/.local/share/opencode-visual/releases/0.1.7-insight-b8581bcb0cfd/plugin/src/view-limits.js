// How large a picture the session's model can take: Core's Model.Info.capabilities.vision when the model has one, else
// the sizes every view had before profiles, which fit one vendor's limit. 2026-11-05 (the local Bonsai, measured): about
// 980 tokens per megapixel up to about 16 MP; small text readable at 3840×2160 was lost in a 2000 px view.
import {VisualError} from './core/contracts.js';
import {aimNote} from './aim.js';

/** Bytes of one view: Core's own per-view read budget (5 MiB of base64, tool/read-image.ts), with a profile or without.
 * 2026-11-22: without a profile a view had 1.05 MB (and a review 350 KB a picture), so a page or screen was shrunk by
 * 0.8 a step until its PNG fitted; now it keeps its size, as JPEG when its PNG does not fit (analysis/index.js). */
const VIEW_IMAGE_BYTES = 3_932_160;
export const FIXED_LIMITS = Object.freeze({profiled: false, maxSide: 1568, overviewSide: 1280, maxPixels: null, tokensPerMegapixel: null, imageBytes: VIEW_IMAGE_BYTES});
/** A profiled view has the same bytes: the fixed 1.05 MB it once had would undo a raised limit (a real 3840×2160 screen is
 * about 3.7 MB as PNG and would come back near 2000 px). */
const PROFILE_IMAGE_BYTES = VIEW_IMAGE_BYTES;
// Chromium's canvas and capture surfaces; a profile cannot ask for a picture the browser cannot draw.
const HARD_MAX_SIDE = 16384;
export const MIN_LONG_EDGE = 64;
export const MIN_SHEET_WIDTH = 256;

const whole = (value) => Number.isFinite(value) && value >= 1 ? Math.floor(value) : undefined;

/** The limits for a model's vision profile; a missing or unusable profile gives the fixed sizes. */
export function viewLimits(vision) {
  const side = whole(vision?.maxSide);
  if (!side) return FIXED_LIMITS;
  const maxSide = Math.min(side, HARD_MAX_SIDE);
  return Object.freeze({profiled: true, maxSide, overviewSide: Math.min(whole(vision.overviewSide) ?? FIXED_LIMITS.overviewSide, maxSide), maxPixels: whole(vision.maxPixels) ?? null,
    tokensPerMegapixel: Number.isFinite(vision.tokensPerMegapixel) && vision.tokensPerMegapixel > 0 ? vision.tokensPerMegapixel : null, imageBytes: PROFILE_IMAGE_BYTES});
}

/** An explicit size from the model, clamped to the limit. */
export function clampedRequest(name, requested, limit, minimum) {
  if (!Number.isSafeInteger(requested) || requested < minimum) throw new VisualError('INVALID_INPUT', `${name} must be a whole number of pixels, ${minimum} or more`, 'recoverable');
  return Math.min(requested, limit);
}

/** The long edge a width×height picture can have: its own size, `side`, and the pixel limit all bound it. */
export function fittedEdge(width, height, limits, side = limits.maxSide) {
  const long = Math.max(width, height);
  return Math.min(side, long, limits.maxPixels ? Math.floor(Math.sqrt(limits.maxPixels * long / Math.min(width, height))) : Infinity);
}

/** Tokens a picture costs this model, rounded so the figure does not read as exact; null when the profile has no rate. */
export function approxTokens(width, height, limits) {
  return limits.tokensPerMegapixel ? Math.round(width * height / 1e6 * limits.tokensPerMegapixel / 10) * 10 : null;
}

/** What the model got, as one line: only values of the request, so identical inputs give identical bytes. */
export function viewLine({width, height, of, limits, more}) {
  const tokens = approxTokens(width, height, limits);
  return `Model got ${width}×${height} of ${of}${tokens === null ? '' : `, about ${tokens} tokens`}.${more ? ` To see more: ${more}.` : ''}`;
}

/** The `view` of one attached evidence image. `frame` is the timeline frame behind it, when there is one. */
export function evidenceView(curated, frame, limits, side = limits.maxSide) {
  const width = curated.width, height = curated.height, artifact = [curated.original_width, curated.original_height];
  if (curated.crop) return viewLine({width, height, of: `${artifact[0]}×${artifact[1]} artifact px (native crop)`, limits});
  const source = frame?.bbox ? [frame.bbox.width, frame.bbox.height] : [frame?.source_width ?? artifact[0], frame?.source_height ?? artifact[1]];
  const more = [];
  if (width < source[0] || height < source[1]) {
    // A captured frame smaller than its source has to be captured again; a view smaller than its artifact can be cropped.
    if (artifact[0] < source[0] || artifact[1] < source[1]) {
      const fit = fittedEdge(source[0], source[1], limits);
      if (Math.max(...artifact) < fit) more.push(`visual_observe long_edge up to ${fit}`);
      more.push('visual_observe regions or frame_indices for source pixels');
    }
    else {
      if (side < limits.maxSide && Math.max(width, height) >= side) more.push(`long_edge up to ${fittedEdge(source[0], source[1], limits)}`);
      more.push('bbox regions in source pixels');
      if (curated.mime === 'image/png' && Math.max(width, height) < fittedEdge(source[0], source[1], limits, side)) more.push('format:jpeg');
    }
  }
  return viewLine({width, height, of: `${source[0]}×${source[1]} source px${curated.mime === 'image/jpeg' ? ', as JPEG' : ''}`, limits, more: more.join(', ')});
}

function stillImage(timeline, limits) {
  const frame = timeline.frames.length === 1 ? timeline.frames[0] : null;
  if (timeline.source?.kind !== 'image' || !frame) return null;
  const pictures = timeline.evidence.filter((e) => e.artifact?.mime?.startsWith('image/'));
  const original = pictures.find((e) => e.artifact.sha256 === timeline.source.sha256);
  const picked = original ?? pictures.find((e) => e.frame_id === frame.id) ?? pictures[0];
  if (!picked) return null;
  const width = frame.source_width ?? frame.width, height = frame.source_height ?? frame.height, edge = fittedEdge(width, height, limits);
  const route = 'visual_evidence with this timeline_id, still_image.evidence_id and include_image:true';
  return {width, height, evidence_id: picked.id, how_to_see: original ? `${route} shows it at up to ${edge} px on the long edge; add bbox for regions in original pixels.`
    : frame.capture_mode === 'media_source_detail' ? `${route} shows this ${frame.bbox ? 'region' : 'frame'} in source pixels.`
    : `${route} shows the ${frame.width}×${frame.height} view kept; visual_observe with frame_indices:[0] captures the original pixels as PNG.`};
}

/** What an observe adds to its result about picture sizes. Nothing for a model with no profile and no explicit request,
 * so that result stays exactly what it was. */
export function captureView(timeline, input, limits) {
  const aimedViews = (timeline.evidence ?? []).filter((e) => e.aim);
  const aims = aimedViews.length ? {aimed_regions: aimedViews.slice(0, 8).map((e) => ({evidence_id: e.id, ...e.aim, bbox: e.bbox, note: aimNote(e.aim)}))} : {};
  if (!limits.profiled && input.long_edge === undefined && input.include_image !== true && input.grid !== true) return aims;
  const report = {...aims};
  const overview = timeline.frames.filter((f) => f.capture_mode === 'media_adaptive');
  const largest = overview.reduce((best, f) => !best || f.width * f.height > best.width * best.height ? f : best, null);
  if (input.long_edge !== undefined) {
    const applied = timeline.metrics?.media?.overview_long_edge;
    report.long_edge = applied === undefined
      ? {requested: input.long_edge, applied: null, note: timeline.source?.media ? 'selected frames and regions keep their source pixels' : 'this source is captured at its own size'}
      : {requested: input.long_edge, applied, limit: limits.maxSide, output: largest ? Math.max(largest.width, largest.height) : null};
  }
  const still = stillImage(timeline, limits);
  if (still) report.still_image = still;
  if (largest && !still) {
    const source = [largest.source_width, largest.source_height], fit = fittedEdge(source[0], source[1], limits), edge = Math.max(largest.width, largest.height);
    const tokens = approxTokens(largest.width, largest.height, limits);
    const larger = timeline.metrics.media.overview_reduced_for_bytes ? 'a lower max_frames, or ' : edge < fit ? `long_edge up to ${fit}, or ` : '';
    const more = edge < Math.max(...source) ? ` To see more: ${larger}regions or frame_indices for source pixels.` : '';
    report.view = `Frames up to ${largest.width}×${largest.height} of ${source[0]}×${source[1]} source px${tokens === null ? '' : `, about ${tokens} tokens each once attached`}.${more}`;
  }
  return report;
}
