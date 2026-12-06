// browser_watch: watch a video in the agent's own page — a contact sheet of the whole video (or a window of it),
// captions with times, and where the picture changes most — through the page's own player.
//
// 2026-10-17 audit (real model): asked to watch and summarize a page's video, the agent pulled the file URL from
// the DOM, downloaded it and ran ~40 ffmpeg/numpy shell calls over 15+ minutes — and still misdated the chapter
// changes. That route does not exist for streaming players (no file). Claude in Chrome and Codex work from what
// the browser renders; this samples the <video> element by seeking it, composites the frames into ONE time-labelled
// sheet (one image encode instead of N; ~50 s per image on the local model), measures frame-to-frame change so the
// next look can be dense where it matters, and restores the player state. Runs through the page's Playwright MCP
// server (run_code, caller's permissions); model input is embedded as JSON data, never evaluated.
//
// 2026-10-24 audit (real model, GLM-5.3-flash, "watch this Bilibili video and summarize it with pictures"): the call
// is ONE run_code request, and the local-browser MCP cuts a request at its fixed execution timeout (120 s, no
// progress renewal). A sign-in pop-up that Bilibili puts over anonymous viewers stopped the player from answering
// seeks (4 s each), the scan ran into the timeout, and the cut request kept seeking inside the page: the next calls
// timed out on scrollIntoViewIfNeeded or took 115 s for 6 frames. Now each call stays inside a budget below that
// timeout, stops after consecutive seeks that do not land (and says the page may be covered), stops when a newer
// call starts in the same page, and reports the window it really covered. It picks the page's LARGEST video (a
// preview <video> can come first in Bilibili's DOM) and leaves the player paused (a resumed player ran to the end,
// the site auto-continued, and the page under the next call had changed). The same run looped ten times trying to
// make this tool record sound (it cannot: it has no sound recording or transcription; web_watch has):
// every result that cannot give speech now names the tool that can.
import {VisualError} from '../core/contracts.js';
import {watchCoverage, watchCoverageLine} from '../video-coverage.js';
import {FIXED_LIMITS, MIN_SHEET_WIDTH, clampedRequest, viewLine} from '../view-limits.js';
import {viewOf, imageViews, audioViews, identityOf, inlineBytes, headerSize, sha256} from '../views.js';

export const MAX_FRAMES = 36;
export const SHEET_WIDTH = FIXED_LIMITS.maxSide;
const LABEL_BAND = 20;
/** A scan's default sampling rate (samples per second, at most 240 in all): its default spacing is 1 / SCAN_RATE. */
export const SCAN_RATE = 4;
/** Time one call may spend sampling in the page. The browser MCP cuts a run_code request at its configured execution
 * timeout (local-browser: 120000 ms in opencode.jsonc, not renewed by progress), and a cut request keeps running in the
 * page; so a call stops sampling well before it and reports the window it covered (the next call continues). */
export const WATCH_BUDGET_MS = Number(process.env.OPENCODE_VISUAL_WATCH_BUDGET_MS) > 0 ? Number(process.env.OPENCODE_VISUAL_WATCH_BUDGET_MS) : 90000;
/** Seeks in a row that do not land (4 s each) before a call stops: the player is held (a pop-up or sign-in wall over
 * it, or a stalled stream), and more seeking would only spend the budget. */
export const SEEK_MISSES = 3;
/** What to do for speech, said wherever this tool cannot give it. */
export const SPEECH_ROUTE = 'For what is said in an online video, open its page with web_open and call web_watch: it transcribes the sound on this computer and reads the site\'s own subtitles (this tool has no sound recording or transcription).';

/** Run-code lines that set `video`: the target (a snapshot ref or a selector), else the page's LARGEST <video>. A site
 * can keep small preview videos before its player in the DOM (Bilibili), so "the first video" can be the wrong one. */
const LARGEST_VIDEO = `const video = target ? (/^e\\d+$/.test(target) ? page.locator('aria-ref=' + target) : page.locator(target)).first()
    : await page.evaluate(() => {
      const area = (n) => { const r = n.getBoundingClientRect(); return Math.max(0, r.width) * Math.max(0, r.height); };
      const all = [...document.querySelectorAll('video')];
      for (const v of all) v.removeAttribute('data-ov-watch');
      const main = all.sort((a, b) => area(b) - area(a))[0];
      if (main) main.setAttribute('data-ov-watch', '');
    }).then(() => page.locator('video[data-ov-watch]').first(), () => page.locator('video').first());`;

/** Samples for a span: denser for short videos, bounded for long ones; dense windows are explicit follow-ups. */
export function defaultCount(spanSeconds) {
  if (!(spanSeconds > 0)) return 12;
  if (spanSeconds <= 30) return 12;
  if (spanSeconds <= 300) return 16;
  return 24;
}

/** Columns of a contact sheet: four, or six past twelve frames, and never more than there are frames (2026-11-22: two
 * frames took two of four columns, each a quarter of the sheet's width). Self-contained: its source runs inside the page. */
export function sheetColumns(count) {
  return count <= 12 ? Math.max(1, Math.min(4, count)) : 6;
}

/** Width of one cell of a contact sheet inside a model's limits. The cell count is the caller's; only the size gives. No
 * wider than the video's own pixels: a larger cell costs tokens and shows nothing new. Self-contained: its source runs
 * inside the page. */
export function sheetCellWidth({sheetWidth, cols, rows, band, aspect, videoWidth, maxSide, maxPixels}) {
  const fits = (w) => { const h = rows * (Math.round(w * aspect) + band); return h <= maxSide && (!maxPixels || cols * w * h <= maxPixels); };
  let width = Math.max(1, Math.min(Math.floor(sheetWidth / cols), videoWidth || Infinity));
  while (width > 1 && !fits(width)) width--;
  return width;
}

/** `fit` ({width, limits}: validated numbers) sizes the sheet to the model; without it the sheet is the fixed one. */
export function watchCode({target, startMs, endMs, count, scan = false, budgetMs = WATCH_BUDGET_MS}, fit) {
  return `async (page) => {
  const target = ${JSON.stringify(target ?? null)}, startMs = ${JSON.stringify(startMs ?? null)}, endMs = ${JSON.stringify(endMs ?? null)}, wanted = ${JSON.stringify(count ?? null)}, scan = ${JSON.stringify(Boolean(scan))};
  ${LARGEST_VIDEO}
  if (!(await video.count())) return {error: 'NO_VIDEO'};
  await video.scrollIntoViewIfNeeded({timeout: 3000}).catch(() => {});  // frames are drawn from the element either way
  return await video.evaluate(async (el, args) => {
    const {startMs, endMs, wanted, maxFrames, sheetWidth, scan, budgetMs, seekMisses} = args;
    const sheetColumns = ${sheetColumns.toString()};
    if (el.tagName !== 'VIDEO') return {error: 'NOT_A_VIDEO', tag: el.tagName};
    // A newer call in this page supersedes this one (a request the MCP cut at its timeout keeps running here).
    const gen = (window.__ovWatchGen = (window.__ovWatchGen || 0) + 1), began = performance.now();
    let misses = 0, stopped = null;
    const halt = () => {
      if (stopped) return true;
      if (window.__ovWatchGen !== gen) stopped = 'superseded';
      else if (misses >= seekMisses) stopped = 'seeks';
      else if (performance.now() - began > budgetMs) stopped = 'budget';
      return Boolean(stopped);
    };
    if (el.readyState < 1) await new Promise((ok) => { el.addEventListener('loadedmetadata', ok, {once: true}); el.load(); setTimeout(ok, 5000); });
    const duration = el.duration;
    if (!Number.isFinite(duration) || duration <= 0) return {error: 'NO_DURATION', live: duration === Infinity};
    const from = Math.max(0, (startMs ?? 0) / 1000), to = Math.min(duration, endMs == null ? duration : endMs / 1000);
    if (!(to > from)) return {error: 'EMPTY_WINDOW', duration};
    const span = to - from;
    // A scan measures change only (no sheet): fine sampling, SCAN_RATE per second, at most 240.
    const count = scan ? Math.max(8, Math.min(240, wanted ?? Math.ceil(span * ${SCAN_RATE})))
      : Math.max(2, Math.min(maxFrames, wanted ?? (span <= 30 ? 12 : span <= 300 ? 16 : 24)));
    const times = Array.from({length: count}, (_, i) => from + (i + 0.5) * span / count);
    const saved = {time: el.currentTime, paused: el.paused, muted: el.muted, rate: el.playbackRate, defaultRate: el.defaultPlaybackRate};
    // Whether the video has sound: Firefox mozHasAudio, Safari audioTracks, Chromium captureStream() tracks.
    let audio = el.mozHasAudio ?? (el.audioTracks ? el.audioTracks.length > 0 : null);
    if (audio === null && el.captureStream) { try { audio = el.captureStream().getAudioTracks().length > 0; } catch { audio = null; } }
    el.pause();
    // Captions: the spoken content, with times.
    const cues = [];
    for (const track of el.textTracks) {
      if (!['subtitles', 'captions', 'descriptions', 'chapters'].includes(track.kind)) continue;
      const before = track.mode; if (track.mode === 'disabled') track.mode = 'hidden';
      await new Promise((ok) => setTimeout(ok, 300));
      for (const cue of track.cues ?? []) if (cue.endTime >= from && cue.startTime <= to && cues.length < 400)
        cues.push({start: +cue.startTime.toFixed(2), end: +cue.endTime.toFixed(2), kind: track.kind, text: String(cue.text ?? '').slice(0, 300)});
      track.mode = before;
    }
    const cols = sheetColumns(count), cellW = ${fit ? `(${sheetCellWidth.toString()})({sheetWidth, cols, rows: Math.ceil(count / cols), band: ${LABEL_BAND}, aspect: (el.videoHeight || 9) / (el.videoWidth || 16), videoWidth: el.videoWidth, maxSide: ${fit.limits.maxSide}, maxPixels: ${fit.limits.maxPixels ?? 0}})` : 'Math.floor(sheetWidth / cols)'};
    const aspect = (el.videoHeight || 9) / (el.videoWidth || 16), cellH = Math.round(cellW * aspect);
    const rows = Math.ceil(count / cols);
    const band = 20; // a label strip above each frame: labels never cover the picture
    const sheet = document.createElement('canvas'); sheet.width = cols * cellW; sheet.height = rows * (cellH + band);
    const g = sheet.getContext('2d'), probe = document.createElement('canvas');
    const GX = 16, GY = Math.max(4, Math.min(16, Math.round(16 * aspect))), PW = scan ? GX * 8 : 32, PH = scan ? GY * 8 : 18;
    probe.width = PW; probe.height = PH; const thumbs = [];
    const pg = probe.getContext('2d', {willReadFrequently: true});
    let previous = null; const changes = []; let tainted = false;
    const seek = (t) => new Promise((ok) => { const done = () => ok(true); el.addEventListener('seeked', done, {once: true}); el.currentTime = t; setTimeout(() => ok(false), 4000); });
    const label = (t) => { const m = Math.floor(t / 60), s = (t - m * 60).toFixed(1).padStart(4, '0'); return m + ':' + s; };
    const sampled = [];
    // Seek when the source allows it; otherwise play through muted at speed and grab each time as it passes
    // (servers without HTTP range support, some streams).
    const seekable = el.seekable && el.seekable.length > 0 && el.seekable.end(el.seekable.length - 1) >= to - 0.5;
    const passes = [];
    if (!seekable) {
      el.muted = true; el.playbackRate = Math.min(16, Math.max(1, span / 8));
      if (el.currentTime > from + 0.05) { el.currentTime = 0; }
      await el.play().catch(() => {});
      for (const t of times) {
        if (halt()) break;
        await new Promise((ok) => {
          const tick = () => (el.currentTime >= t || el.ended) ? ok() : (el.requestVideoFrameCallback ? el.requestVideoFrameCallback(tick) : setTimeout(tick, 15));
          tick(); setTimeout(ok, Math.max(5000, (t - el.currentTime) * 1000 / el.playbackRate + 3000));
        });
        el.pause(); passes.push(el.currentTime >= t - 0.5); captureAt(passes.length - 1); await el.play().catch(() => {});
      }
      el.pause();
    }
    function captureAt(i) {
      if (!scan) {
        const x = (i % cols) * cellW, y = Math.floor(i / cols) * (cellH + band);
        g.fillStyle = '#111'; g.fillRect(x, y, cellW, band); g.fillStyle = '#fff'; g.font = '14px sans-serif'; g.fillText(label(el.currentTime), x + 6, y + 15);
        g.drawImage(el, x, y + band, cellW, cellH);
      }
      sampled.push({t: +el.currentTime.toFixed(3), seeked: seekable ? true : passes[i]});
      try {
        pg.drawImage(el, 0, 0, PW, PH); const px = pg.getImageData(0, 0, PW, PH).data;
        if (previous) {
          // Whole-frame change, and per grid cell (local events — a caption, a popup — in footage that moves).
          let sum = 0; for (let k = 0; k < px.length; k += 4) sum += Math.abs(px[k] - previous[k]) + Math.abs(px[k + 1] - previous[k + 1]) + Math.abs(px[k + 2] - previous[k + 2]);
          changes.push({from: sampled[i - 1].t, to: sampled[i].t, change: +(sum / (PW * PH * 3 * 255)).toFixed(4)});
        }
        if (scan) thumbs.push(px);
        previous = px;
      } catch { tainted = true; }
    }
    for (let i = 0; seekable && i < times.length && !halt(); i++) {
      const ok = await seek(times[i]);
      misses = ok ? 0 : misses + 1;
      captureAt(i); sampled[i].seeked = ok;
    }
    const detectSteps = ${detectSteps.toString()};
    const audioSegments = ${audioSegments.toString()};
    // Sound over time (scan): decode the page's own media file; streams and unreadable sources say why not.
    let sound = null;
    if (scan) {
      const src = el.currentSrc;
      try {
        if (!src || src.startsWith('blob:')) sound = {measured: false, reason: 'the player streams through MediaSource: there is no file to decode'};
        else {
          const response = await fetch(src);
          const length = Number(response.headers.get('content-length') ?? 0);
          if (!response.ok) sound = {measured: false, reason: 'the media file answered HTTP ' + response.status};
          else if (length > 64 * 1024 * 1024) sound = {measured: false, reason: 'the media file is larger than 64 MB'};
          else {
            const rate = 16000, context = new OfflineAudioContext(1, rate, rate);
            const audioBuffer = await context.decodeAudioData(await response.arrayBuffer());
            const channels = Array.from({length: audioBuffer.numberOfChannels}, (_, c) => audioBuffer.getChannelData(c));
            const a = Math.floor(from * audioBuffer.sampleRate), b = Math.min(audioBuffer.length, Math.ceil(to * audioBuffer.sampleRate));
            const mono = new Float32Array(Math.max(0, b - a));
            for (const ch of channels) for (let i = 0; i < mono.length; i++) mono[i] += ch[a + i] / channels.length;
            sound = {measured: true, segments: audioSegments(mono, audioBuffer.sampleRate, from, 0.1)};
          }
        }
      } catch (error) { sound = {measured: false, reason: /decode/i.test(String(error)) ? 'the browser could not decode an audio track (none, or an unsupported codec)' : 'the media file is not readable from the page (cross-origin without CORS, or blocked): ' + String(error).slice(0, 120)}; }
    }
    const steps = scan && !tainted ? detectSteps(thumbs, GX, GY, 3) : null;
    let sheetData = null;
    const usedRows = Math.ceil(sampled.length / cols);
    if (!scan && sampled.length) {
      try {
        let out = sheet;
        if (usedRows < rows) {  // stopped early: only the rows that hold frames
          out = document.createElement('canvas'); out.width = sheet.width; out.height = usedRows * (cellH + band);
          out.getContext('2d').drawImage(sheet, 0, 0);
        }
        sheetData = out.toDataURL('image/jpeg', 0.85);${fit ? `
        for (const quality of [0.7, 0.55, 0.4]) if (sheetData.length > ${Math.ceil(fit.limits.imageBytes * 4 / 3)}) sheetData = out.toDataURL('image/jpeg', quality);` : ''}
      } catch { tainted = true; }
    }
    // The player as the viewer left it (position, sound, speed), but paused: a resumed player ran on to the end, the
    // site continued with another video, and the next call met a changed page (2026-10-24).
    el.currentTime = saved.time; el.muted = saved.muted; el.defaultPlaybackRate = saved.defaultRate; el.playbackRate = saved.rate;
    el.pause();
    halt();
    const coveredTo = stopped && sampled.length < times.length ? (sampled.length ? sampled[sampled.length - 1].t : from) : to;
    return {duration, window: [from, Math.max(from, Math.min(to, coveredTo))], requested: [from, to], stopped: stopped && sampled.length < times.length ? stopped : null,
      planned: times.length, left_paused: !saved.paused, src: el.currentSrc, size: [el.videoWidth, el.videoHeight], muted: saved.muted,
      audio, samples: sampled, cols, cell: [cellW, cellH],
      changes: scan ? changes : changes.slice().sort((a, b) => b.change - a.change).slice(0, 6), cues, tainted, sheet: sheetData, mode: seekable ? 'seek' : 'play-through', scan, steps, grid: [GX, GY], sound};
  }, {startMs, endMs, wanted, scan, maxFrames: ${MAX_FRAMES}, sheetWidth: ${fit ? fit.width : SHEET_WIDTH}, budgetMs: ${JSON.stringify(budgetMs)}, seekMisses: ${SEEK_MISSES}});
}`;
}

/** The target video's current source and duration, without touching playback. */
export function probeCode(target) {
  return `async (page) => {
  const target = ${JSON.stringify(target ?? null)};
  ${LARGEST_VIDEO}
  if (!(await video.count())) return null;
  return await video.evaluate((el) => el.tagName === 'VIDEO' ? {src: el.currentSrc, duration: el.duration, width: el.videoWidth, height: el.videoHeight} : null);
}`;
}

export function parseWatch(text) {
  const failure = /### Error\n([\s\S]*?)(?:\n###|$)/.exec(text)?.[1];
  if (failure) throw new VisualError('WATCH_FAILED', `The browser could not watch the video: ${(failure.split('\n').find((l) => l.trim() && !l.startsWith('```')) ?? '').trim().slice(0, 300)}`, 'recoverable');
  const body = /### Result\n([\s\S]*?)(?:\n###|$)/.exec(text)?.[1] ?? text;
  let value;
  try { value = JSON.parse(body.trim()); } catch { throw new VisualError('WATCH_FAILED', 'The browser returned no watch result', 'recoverable', {response: text.slice(0, 300)}); }
  const messages = {NO_VIDEO: 'No <video> element on this page (a player may be in an iframe or canvas: pass target, or use screenshots over time)',
    NOT_A_VIDEO: 'The target is not a <video> element', NO_DURATION: 'The video reports no finite duration (live stream or not loaded): play it and take screenshots over time instead',
    EMPTY_WINDOW: 'The requested window is empty or outside the video'};
  if (value.error) throw new VisualError(value.error, messages[value.error] ?? value.error, 'recoverable', {duration: value.duration});
  return value;
}

const clock = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, '0')}`;

/** When a call stopped before its last sample: why, what it covered, and how to go on. */
export function stoppedLine(value) {
  if (!value.stopped) return '';
  const [from, to] = value.requested ?? value.window, reached = value.window[1];
  const why = {
    seeks: `the player stopped answering seeks (${SEEK_MISSES} in a row did not land): something may cover or hold it — a sign-in pop-up, an ad, a paused stream. Look at the page (browser_look), close what covers the player, then`,
    budget: `this call's time in the page ran out (${Math.round(WATCH_BUDGET_MS / 1000)} s: the browser cuts longer requests); the page seeks slowly, so`,
    superseded: 'a newer watch call started in this page; if you still need it,',
  }[value.stopped] ?? 'it stopped early;';
  return `Stopped after ${value.samples.length} of ${value.planned} samples: covered ${clock(from)}–${clock(reached)} of the requested ${clock(from)}–${clock(to)}, because ${why} watch again with start_ms=${Math.floor(reached * 1000)} for the rest.`;
}

/** Steps in a sequence of patch thumbnails (RGBA, gx·8 × gy·8: one 8×8 patch per grid cell): a cell steady for K
 * samples before a boundary, steady after it and different across it — something appeared, went away or was
 * replaced (text replaced by other text included: patches are compared, not mean colours). Moving footage is never
 * steady, so continuous motion does not count. When steps are rare (a screencast, an app) each is an event; when
 * the picture steps all the time, only those that stand out. A later step at the same place back to the earlier
 * look is marked as its "gone". Self-contained: its source runs inside the page (browser_watch) and is the
 * reference for the desktop port (desktop watch.py). */
export function detectSteps(frames, gx, gy, K) {
  const P = 8, W = gx * P, n = frames.length, cells = gx * gy;
  const cellDiff = (a, b) => {
    const out = new Float64Array(cells);
    for (let y = 0; y < gy * P; y++) for (let x = 0; x < W; x++) {
      const k = (y * W + x) * 4;
      out[Math.floor(y / P) * gx + Math.floor(x / P)] += Math.abs(a[k] - b[k]) + Math.abs(a[k + 1] - b[k + 1]) + Math.abs(a[k + 2] - b[k + 2]);
    }
    for (let c = 0; c < cells; c++) out[c] /= P * P * 3;
    return out;
  };
  if (n < 2 * K) return {events: [], threshold: null};
  const next = [];
  for (let j = 0; j + 1 < n; j++) next.push(cellDiff(frames[j], frames[j + 1]));
  const found = [];
  for (let i = K; i <= n - K; i++) {
    const far = cellDiff(frames[i - K], frames[i + K - 1]);
    const hit = []; let strength = 0;
    for (let c = 0; c < cells; c++) {
      let noise = 0;
      for (let j = i - K; j <= i - 2; j++) noise = Math.max(noise, next[j][c]);
      for (let j = i; j <= i + K - 2; j++) noise = Math.max(noise, next[j][c]);
      const jump = Math.min(next[i - 1][c], far[c]);
      if (jump >= 6 && jump >= 3 * (noise + 1.5)) { hit.push(c); strength += jump; }
    }
    if (hit.length) found.push({i, cells: hit, strength});
  }
  const middle = (v) => { const s = [...v].sort((a, b) => a - b); return s[Math.floor(s.length / 2)] ?? 0; };
  let threshold = 6;
  if (found.length > 0.15 * (n - 2 * K + 1)) {
    const m = middle(found.map((f) => f.strength)), spread = middle(found.map((f) => Math.abs(f.strength - m)));
    threshold = Math.max(threshold, m + 4 * Math.max(spread, 3));
  }
  const events = [];
  for (const f of found) {
    if (f.strength < threshold) continue;
    const last = events[events.length - 1];
    if (last && f.i === last.end + 1 && f.cells.some((c) => last.cells.includes(c))) {
      last.end = f.i; last.strength = Math.max(last.strength, f.strength);
      for (const c of f.cells) if (!last.cells.includes(c)) last.cells.push(c);
    } else events.push({i: f.i, end: f.i, cells: [...f.cells], strength: f.strength});
  }
  // A pair is the same place changing back: the shared cells are most of both events (a large change that merely
  // covers a small one is not its undoing), and each event belongs to at most one pair. Both events keep the shared
  // cells that did go back (pair); their other cells changed at the same moment but were not undone (a label that
  // steps on while a box comes and goes is in both events, but never back).
  for (let a = 0; a < events.length; a++) {
    const first = events[a];
    if (first.restores != null) continue;
    for (let b = a + 1; b < events.length; b++) {
      const later = events[b], shared = first.cells.filter((c) => later.cells.includes(c));
      if (later.restores != null || shared.length < Math.max(1, first.cells.length / 2, later.cells.length / 2)) continue;
      const change = cellDiff(frames[first.end], frames[first.i - 1]), back = cellDiff(frames[later.end], frames[first.i - 1]);
      const sum = (d) => shared.reduce((t, c) => t + d[c], 0);
      if (sum(back) <= 0.35 * sum(change)) {
        first.gone = b; later.restores = a;
        first.pair = later.pair = shared.filter((c) => back[c] <= 0.35 * change[c]);
      }
      break;
    }
  }
  return {events: events.map((e) => ({i: e.i, end: e.end, cells: e.cells, strength: Math.round(e.strength), gone: e.gone ?? null, restores: e.restores ?? null, pair: e.pair ?? null})), threshold: Math.round(threshold)};
}

/** Sound over time from decoded samples (mono, sampleRate): windows of `step` seconds classed as silence
 * (< -50 dBFS), a tone (autocorrelation peak ≥ 0.85, with its pitch) or sound; neighbours of the same class (tones
 * within 6 % pitch) merged. Self-contained: its source runs inside the page. */
export function audioSegments(samples, sampleRate, offset, step) {
  const size = Math.max(1, Math.round(step * sampleRate)), segments = [];
  for (let start = 0; start + size / 2 <= samples.length; start += size) {
    const w = samples.subarray(start, Math.min(samples.length, start + size));
    let energy = 0; for (let i = 0; i < w.length; i++) energy += w[i] * w[i];
    const db = 10 * Math.log10(energy / w.length + 1e-12);
    let kind = 'silence', hz = null;
    if (db >= -50) {
      kind = 'sound';
      const n = Math.min(w.length, 2048), minLag = Math.floor(sampleRate / 4000), maxLag = Math.min(n - 1, Math.floor(sampleRate / 60));
      let zero = 0; for (let i = 0; i < n; i++) zero += w[i] * w[i];
      // Normalized autocorrelation after its first dip; peaks repeat at every multiple of the period, so the
      // period is the first peak within 90 % of the strongest (not the strongest: that can be a multiple).
      const corr = new Float64Array(maxLag + 1);
      let best = 0, prev = 1, falling = true, dip = maxLag + 1;
      for (let k = minLag; k <= maxLag; k++) {
        let c = 0; for (let i = 0; i + k < n; i++) c += w[i] * w[i + k];
        c /= zero * (n - k) / n || 1; corr[k] = c;
        if (falling) { if (c > prev) { falling = false; dip = k; } prev = c; continue; }
        if (c > best) best = c;
      }
      let lag = 0;
      for (let k = dip; k < maxLag; k++) if (corr[k] >= 0.9 * best && corr[k] >= corr[k - 1] && corr[k] >= corr[k + 1]) { lag = k; break; }
      if (best >= 0.85 && lag) {
        // Parabolic interpolation around the peak for a pitch between integer lags.
        const a = corr[lag - 1], b = corr[lag], c = corr[lag + 1], shift = (a - c) / (2 * (a - 2 * b + c) || 1);
        kind = 'tone'; hz = Math.round(sampleRate / (lag + (Math.abs(shift) < 1 ? shift : 0)));
      }
    }
    const from = offset + start / sampleRate, to = offset + (start + w.length) / sampleRate, last = segments[segments.length - 1];
    if (last && last.kind === kind && (kind !== 'tone' || Math.abs(last.hz - hz) <= 0.06 * last.hz)) { last.to = to; last.db = Math.max(last.db, db); }
    else segments.push({from, to, kind, hz, db});
  }
  return segments.map((g) => ({from: +g.from.toFixed(2), to: +g.to.toFixed(2), kind: g.kind, ...(g.hz ? {hz: g.hz} : {}), ...(g.kind === 'silence' ? {} : {db: Math.round(g.db)})}));
}

/** Detected steps in times and video pixels. `at`, `until`, `gone` and `restores` are midpoints between the two
 * samples around a step (the best single estimate); `between` (and `gone_between`, `restores_between`) is the pair
 * of sample times that bracket it (for a step spread over several samples: the last one before it and the first one
 * after it): the step happened somewhere in there, which is all the sampling can tell. A paired
 * event's `region` is the place that went back (the shared cells); its other cells, changed at the same moment but
 * not undone, are `also` (2026-10-18 r2: a label stepping 3→4 inside a box's region was called "back"). */
export function scanEvents(samples, size, grid, steps) {
  if (!steps) return [];
  const [gx, gy] = grid, [vw, vh] = size, t = samples.map((s) => s.t);
  const at = (i) => +((t[i - 1] + t[i]) / 2).toFixed(2);
  const between = (e) => [+t[e.i - 1].toFixed(3), +t[e.end].toFixed(3)];
  const box = (cells) => {
    const xs = cells.map((c) => c % gx), ys = cells.map((c) => Math.floor(c / gx));
    return {x0: Math.min(...xs), x1: Math.max(...xs) + 1, y0: Math.min(...ys), y1: Math.max(...ys) + 1};
  };
  const pixels = (b) => ({x: Math.round(b.x0 * vw / gx), y: Math.round(b.y0 * vh / gy), width: Math.round((b.x1 - b.x0) * vw / gx), height: Math.round((b.y1 - b.y0) * vh / gy)});
  const share = (cells) => +(cells.length / (gx * gy)).toFixed(3);
  return steps.events.map((e) => {
    const paired = (e.gone != null || e.restores != null) && e.pair?.length ? box(e.pair) : null;
    const inside = (c) => !paired || (c % gx >= paired.x0 && c % gx < paired.x1 && Math.floor(c / gx) >= paired.y0 && Math.floor(c / gx) < paired.y1);
    const own = e.cells.filter(inside), other = e.cells.filter((c) => !inside(c));
    return {at: at(e.i), ...(e.end > e.i ? {until: at(e.end)} : {}), between: between(e), strength: e.strength, area: share(own),
      region: pixels(paired ?? box(e.cells)),
      ...(other.length ? {also: {region: pixels(box(other)), area: share(other)}} : {}),
      ...(e.gone != null ? {gone: at(steps.events[e.gone].i), gone_between: between(steps.events[e.gone])} : {}),
      ...(e.restores != null ? {restores: at(steps.events[e.restores].i), restores_between: between(steps.events[e.restores])} : {})};
  });
}

/** Places that appear and disappear more than once: gone/restore pairs whose regions overlap each other by at least
 * half of each (the region form of the pairing rule in detectSteps), merged transitively. Replacements (no gone)
 * are never grouped: a label stepping through new texts is content, not a loop. Returns [{region, spans, events}],
 * spans as [at, gone], for places with two or more pairs (2026-10-18 r2: a blinking background patch listed as two
 * separate brief events sent the model on a 60 s, two-sheet chase). */
export function repeats(events) {
  const pairs = events.filter((e) => e.gone != null);
  const area = (r) => r.width * r.height;
  const overlap = (a, b) => Math.max(0, Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x)) * Math.max(0, Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y));
  const parent = pairs.map((_, i) => i);
  const root = (i) => parent[i] === i ? i : (parent[i] = root(parent[i]));
  for (let a = 0; a < pairs.length; a++) for (let b = a + 1; b < pairs.length; b++) {
    const A = pairs[a].region, B = pairs[b].region;
    if (overlap(A, B) > 0 && overlap(A, B) >= Math.max(area(A), area(B)) / 2) parent[root(b)] = root(a);
  }
  const places = new Map();
  pairs.forEach((e, i) => { const k = root(i); places.set(k, [...(places.get(k) ?? []), e]); });
  return [...places.values()].filter((group) => group.length >= 2).map((group) => {
    const x0 = Math.min(...group.map((e) => e.region.x)), y0 = Math.min(...group.map((e) => e.region.y));
    const x1 = Math.max(...group.map((e) => e.region.x + e.region.width)), y1 = Math.max(...group.map((e) => e.region.y + e.region.height));
    const sorted = [...group].sort((a, b) => a.at - b.at);
    return {region: {x: x0, y: y0, width: x1 - x0, height: y1 - y0}, spans: sorted.map((e) => [e.at, e.gone]), events: sorted};
  }).sort((a, b) => a.spans[0][0] - b.spans[0][0]);
}

/** Per session and video: the windows already watched and at what spacing. A sheet whose window is already
 * covered — by the union of earlier sheets at the same spacing or finer — adds nothing: the first time is noted,
 * later ones are refused (2026-10-17 audit: 53 overlapping 1-second sheets of a 24 s video, in shuffled order). A sheet
 * that asks for larger frames (`cell`, a width in pixels) than the earlier ones does add something. */
export function createCoverage() {
  const seen = new Map();
  const key = (sessionID, src) => `${sessionID}\0${src}`;
  const covered = (windows, from, to, spacing, scan = false, cell) => {
    const usable = windows.filter((w) => Boolean(w.scan) === scan && w.spacing <= spacing * 1.01 + 1e-6 && (cell === undefined || (w.cell ?? 0) >= cell)).sort((a, b) => a.from - b.from);
    let reach = from;
    for (const w of usable) { if (w.from > reach + Math.max(spacing, 1e-3)) break; reach = Math.max(reach, w.to); }
    return reach >= to - Math.max(spacing, 1e-3);
  };
  return {
    has: (sessionID) => [...seen.keys()].some((k) => k.startsWith(`${sessionID}\0`)),
    /** The finest spacing at which earlier scans of this video (alone or together) cover [from, to]; null if no
     * scan covers it. */
    scanSpacing(sessionID, src, from, to) {
      const scans = (seen.get(key(sessionID, src))?.windows ?? []).filter((w) => w.scan);
      const spacings = [...new Set(scans.map((w) => w.spacing))].sort((a, b) => a - b);
      return spacings.find((spacing) => covered(scans, from, to, spacing, true)) ?? null;
    },
    /** Before running a sheet: an error message if earlier sheets already cover it and it was already noted once. */
    refusal(sessionID, src, window, count, cell) {
      const state = seen.get(key(sessionID, src));
      if (!state || !window) return null;
      const [from, to] = window, spacing = (to - from) / count;
      if (state.noted < 1 || !covered(state.windows, from, to, spacing, false, cell)) return null;
      return `Earlier sheets already show ${window.map((t) => clock(t)).join('–')} at this spacing or finer (${state.windows.filter((w) => !w.scan).length} sheets of this video so far): look at those, run mode "scan" to find where brief things appear, or summarize what you have seen. A sheet never adds sound: ${SPEECH_ROUTE}`;
    },
    note(sessionID, value, {cell} = {}) {
      const k = key(sessionID, value.src);
      const state = seen.get(k) ?? {windows: [], noted: 0};
      const [from, to] = value.window, spacing = (to - from) / value.samples.length;
      const repeat = !value.scan && covered(state.windows, from, to, spacing, false, cell);
      if (repeat) state.noted++;
      state.windows.push({from, to, spacing, scan: value.scan, cell: value.cell?.[0]});
      state.windows = state.windows.slice(-64);
      seen.delete(k); seen.set(k, state);
      if (seen.size > 256) seen.delete(seen.keys().next().value);
      const sheets = state.windows.filter((w) => !w.scan), scans = state.windows.filter((w) => w.scan);
      return [
        repeat ? 'Earlier sheets already covered this window at this spacing or finer: this sheet adds nothing new (another such sheet will be refused). Look elsewhere, or summarize.' : '',
        sheets.length > 1 ? `Watched so far (${sheets.length} sheets): ${sheets.slice(-12).map((w) => `${clock(w.from)}–${clock(w.to)} every ${w.spacing.toFixed(2)} s`).join('; ')}${sheets.length > 12 ? ' (latest 12)' : ''}.` : '',
        !value.scan && sheets.length >= 6 && !scans.length ? 'To find short or brief events across the video, one mode "scan" call is cheaper than more dense sheets.' : '',
      ].filter(Boolean);
    },
  };
}

export const BRIEF_S = 2;
/** The answer to "did anything appear only briefly?" either way, with the sampling limit, so nobody has to hunt
 * frame by frame for it (2026-10-17 R2 round 4: without a stated negative the model extracted frames and ran ~270
 * shell analyses looking for a brief flash). */
export function briefLine(events, spacing) {
  const where = (r) => `[${r.x},${r.y} ${r.width}×${r.height}]`;
  const places = repeats(events), looping = new Set(places.flatMap((p) => p.events));
  const brief = events.filter((e) => e.gone != null && e.gone - e.at <= BRIEF_S && !looping.has(e));
  const limit = `sampled every ${spacing.toFixed(2)} s: anything shown for less than ${(2 * spacing).toFixed(1)} s can be missed`;
  const repeating = places.map((p) => `Appears and disappears repeatedly at ${where(p.region)}: ${p.spans.map(([a, b]) => `${clock(a)}–${clock(b)}`).join(', ')} (${p.spans.length} times seen; likely a blinking or looping element; repetitions shorter than the sampling can be missed).`);
  return [...repeating, brief.length
    ? `Shown only briefly (appeared, then gone within ${BRIEF_S} s): ${brief.map((e) => `${clock(e.at)}–${clock(e.gone)} at ${where(e.region)}`).join('; ')} (${limit}).`
    : `${places.length ? `Apart from the repeating change${places.length > 1 ? 's' : ''} above, nothing` : 'Nothing'} appeared and disappeared again within ${BRIEF_S} s in this window (${limit}).`].join('\n');
}

const SOUND_ROWS = 40;
/** Sound over time as text: what is heard when (not what is said: speech needs captions or a transcriber). */
export function soundLines(sound) {
  if (!sound) return '';
  if (!sound.measured) return `Sound over time: not measured — ${sound.reason}.`;
  const rows = sound.segments, name = (g) => g.kind === 'silence' ? 'silence' : g.kind === 'tone' ? `steady tone ~${g.hz} Hz, ${g.db} dBFS` : `sound (not a steady tone: speech, music or noise), up to ${g.db} dBFS`;
  if (!rows.length) return 'Sound over time: the window holds no audio samples.';
  if (rows.length === 1 && rows[0].kind === 'silence') return 'Sound over time: silent throughout this window.';
  return `Sound over time (decoded from the page's media file, 0.1 s resolution; what is said needs captions or a transcriber)${rows.length > SOUND_ROWS ? `, first ${SOUND_ROWS} of ${rows.length} segments` : ''}:\n${rows.slice(0, SOUND_ROWS).map((g) => `${clock(g.from)}–${clock(g.to)} ${name(g)}`).join('\n')}`;
}

/** A bracketing pair of sample times as text, rounded outward to 0.1 s so the printed interval always contains the
 * true moment (2026-10-18 r2: midpoints printed as "0:05.9" were quoted as exact for a change at 6.0 s). */
export function interval([a, b]) {
  return `between ${clock(Math.floor(a * 10 + 1e-6) / 10)} and ${clock(Math.ceil(b * 10 - 1e-6) / 10)}`;
}

/** A page's video has no file to hash: it is named by its source URL, length and size. */
const videoSource = (value) => ({source_sha256: identityOf('opencode-visual/page-video', value.src ?? '', value.duration, ...(value.size ?? [])),
  ...(value.size?.[0] > 0 && value.size?.[1] > 0 ? {source_width: value.size[0], source_height: value.size[1]} : {}), source_kind: 'page_video',
  source_identity: 'sha256 of the video element\'s source URL, duration and size; not of bytes'});

/** One view per sample on the sheet, each a whole frame of the video at the player's time. The player gives no frame index or PTS:
 * the time is its currentTime after the seek. One picture holds them all, so Core, matching a picture to one view by its hash,
 * credits the first frame only. Every frame counts here: video_coverage is read from these. */
export function sheetViews(value) {
  const bytes = value.sheet ? inlineBytes({uri: value.sheet}) : undefined;
  if (!bytes || !value.samples?.length) return [];
  const [cellW, cellH] = value.cell, hash = sha256(bytes), [width, height] = value.size?.[0] > 0 ? value.size : [cellW, cellH];
  return value.samples.map((sample, i) => viewOf({kind: 'frame', box: {x: 0, y: 0, width, height}, output: {width: cellW, height: cellH}, format: 'jpeg', sha256: hash,
    sheet_box: {x: (i % value.cols) * cellW, y: Math.floor(i / value.cols) * (cellH + LABEL_BAND) + LABEL_BAND, width: cellW, height: cellH},
    time_ms: [Math.round(sample.t * 1000), Math.round(sample.t * 1000)], frame_index: null, time_basis: 'player_current_time', seeked: sample.seeked !== false, whole_frame: true}));
}

/** What a watch heard and read, by source milliseconds: sound measured in the page, caption cues counted. Never their words. */
function watchAudio(value) {
  const [from, to] = (value.window ?? []).map((t) => Math.round(t * 1000)), views = [];
  if (value.sound?.measured) views.push({kind: 'measurement', produced: 'measurement', time_ms: [from, to], channels: 'mono_mix', method: 'page-decoded media file, 0.1 s segments', segments: value.sound.segments?.length ?? 0});
  if (value.cues?.length) views.push({kind: 'captions', produced: 'text', time_ms: [from, to], cues: value.cues.length, method: 'the page\'s own caption tracks'});
  return views.length ? audioViews({source_sha256: videoSource(value).source_sha256, duration_ms: Number.isFinite(value.duration) ? value.duration * 1000 : undefined, source_kind: 'page_video'}, views) : undefined;
}

export function watchResult(value, coverageLines = [], {scanSpacing = null, sized} = {}) {
  const heard = watchAudio(value), result = watchResultText(value, coverageLines, {scanSpacing, sized});
  const shown = value.scan ? [] : sheetViews(value);
  const metadata = {...(shown.length ? {image_views: imageViews(videoSource(value), shown)} : {}), ...(heard ? {audio_views: heard} : {})};
  return Object.keys(metadata).length ? {...result, metadata} : result;
}

function watchResultText(value, coverageLines = [], {scanSpacing = null, sized} = {}) {
  if (value.scan) {
    const events = scanEvents(value.samples, value.size, value.grid, value.steps);
    const [from, to] = value.window;
    const where = (r) => `[${r.x},${r.y} ${r.width}×${r.height}]`;
    const shown = (list) => [...list].sort((a, b) => b.strength - a.strength).slice(0, 12).sort((a, b) => a.at - b.at);
    const change = (e) => `${interval(e.between)} at ${where(e.region)} ${Math.round(e.area * 100)}%`
      + (e.gone != null ? ` — gone again ${interval(e.gone_between)} (the earlier picture is back)` : '')
      + (e.restores != null ? ` — back to the picture from before the change ${interval(e.restores_between)}` : '')
      + (e.also ? `; also changed at ${where(e.also.region)} ${Math.round(e.also.area * 100)}% (${e.gone != null ? 'not undone' : 'not a return to the earlier picture'})` : '');
    const lines = [
      `Scanned ${value.samples.length} moments of ${clock(from)}–${clock(to)} (every ${((to - from) / value.samples.length).toFixed(2)} s; video length ${clock(value.duration)}, ${value.size[0]}×${value.size[1]}, audio: ${value.audio == null ? 'unknown' : value.audio ? 'yes' : 'no'}) for things that appear, disappear or get replaced, without images. Continuous motion is not reported.`,
      value.tainted ? 'The video is cross-origin protected: its frames cannot be read, so nothing could be measured.'
        : events.length ? `Changes (when, between the two samples around it; region of the video in its own pixels; share of the frame${events.length > 12 ? `; the 12 largest of ${events.length}` : ''}):\n${shown(events).map(change).join('\n')}`
        : 'Nothing appears, disappears or gets replaced in this window (beyond continuous motion).',
      value.tainted ? '' : briefLine(events, (to - from) / value.samples.length),
      soundLines(value.sound),
      value.cues.length ? `Captions (${value.cues.length}):\n${value.cues.map((c) => `[${clock(c.start)}–${clock(c.end)}] ${c.text}`).join('\n')}` : value.audio ? `No captions here. ${SPEECH_ROUTE}` : '',
      stoppedLine(value),
      `Changes shorter than ${((to - from) / value.samples.length * 2).toFixed(1)} s can be missed. Watch a sheet (no mode) around the changes you need to see; the rest of the video stays as scanned.`,
      ...coverageLines,
      watchCoverageLine(watchCoverage(value)),
    ].filter(Boolean);
    return {output: {video_coverage: watchCoverage(value), window_s: value.window, duration_s: value.duration, events, sound: value.sound, cues: value.cues, tainted: value.tainted, stopped: value.stopped ?? null}, content: [{type: 'text', text: lines.join('\n')}]};
  }
  return sheetResult(value, coverageLines, {scanSpacing, sized});
}

/** What a fitted sheet reports: the view line, and the width asked for when one was. */
function sheetReport(value, {limits, sheetWidth}) {
  if (!value.sheet) return {lines: [], output: sheetWidth ? {sheet_width: {...sheetWidth, output: null}} : {}};
  const [cellW, cellH] = value.cell, width = value.cols * cellW, height = Math.ceil(value.samples.length / value.cols) * (cellH + LABEL_BAND);
  const more = cellW < value.size[0] ? [...((sheetWidth?.applied ?? limits.maxSide) < limits.maxSide ? [`sheet_width up to ${limits.maxSide}`] : []), ...(value.cols > 4 ? ['count 12 or fewer for larger frames'] : [])] : [];
  const view = viewLine({width, height, of: `a ${value.size[0]}×${value.size[1]} video, ${value.samples.length} frames at ${cellW}×${cellH}`, limits, more: more.join(', ')});
  const asked = sheetWidth ? {...sheetWidth, output: width} : null;
  return {lines: [view, ...(asked ? [`sheet_width: requested ${asked.requested}, applied ${asked.applied} (the model's limit is ${limits.maxSide}), output ${asked.output}.`] : [])], output: {view, ...(asked ? {sheet_width: asked} : {})}};
}

/** A sheet's text. `scanSpacing`: the finest spacing of earlier scans of this video that cover this window (null:
 * none). The hints depend on it: after a scan, its list already holds the discrete changes at that resolution, so a
 * sheet as fine or finer is not pushed to go denser, and the scan is not suggested again (2026-10-18 r2: six sheets
 * after a scan, down to 0.08 s spacing over plain motion, all said "watch that window densely" and "run mode scan"). */
function sheetResult(value, coverageLines, {scanSpacing = null, sized} = {}) {
  const [from, to] = value.window, spacing = (to - from) / value.samples.length, coverage = watchCoverage(value, sheetViews(value));
  const report = sized ? sheetReport(value, sized) : null;
  const denser = scanSpacing != null ? spacing > scanSpacing * 1.01 : spacing > 1 / SCAN_RATE * 1.01;
  const next = denser ? ' Something happens between those times: watch that window densely with start_ms/end_ms.'
    : scanSpacing == null ? ' To find where things appear, disappear or get replaced in this window, one mode "scan" call is cheaper than denser sheets.' : '';
  const lines = [
    `Watched ${value.samples.length} moments of ${clock(from)}–${clock(to)} (video length ${clock(value.duration)}, ${value.size[0]}×${value.size[1]}, audio: ${value.audio === null || value.audio === undefined ? 'unknown' : value.audio ? 'yes' : 'no'}${value.muted ? ', muted' : ''}), through the page's own player; its position and sound were restored and it was left paused${value.left_paused ? ' (it had been playing)' : ''}.`,
    stoppedLine(value),
    `Contact sheet: ${value.cols} per row, left to right, each frame's time in the strip above it${value.mode === 'play-through' ? ' (the source is not seekable: frames were taken while playing it through muted at speed)' : ''}.`,
    value.changes.length ? `Largest picture changes between samples (continuous motion also counts): ${value.changes.map((c) => `${clock(c.from)}→${clock(c.to)} (${c.change})`).join(', ')}.${next}` : '',
    value.cues.length ? `Captions (${value.cues.length}):\n${value.cues.map((c) => `[${clock(c.start)}–${clock(c.end)}] ${c.text}`).join('\n')}` : value.audio ? `No caption track: what is said is not available from this tool. ${SPEECH_ROUTE}` : 'No caption track.',
    value.audio && scanSpacing == null ? 'For sound over time (tones, beeps, silences, levels) run mode "scan": it decodes the audio in the page — no download or ffmpeg needed.' : '',
    value.samples.some((s) => !s.seeked) ? `Some seeks did not complete (${value.samples.filter((s) => !s.seeked).map((s) => clock(s.t)).join(', ')}); those frames may repeat their neighbour.` : '',
    `Samples are ${spacing.toFixed(2)} s apart: events shorter than that can fall between frames.`,
    value.tainted ? 'The video is cross-origin protected: frames could not be read back for change measurement or the sheet.' : '',
    ...coverageLines,
    watchCoverageLine(coverage),
    ...(report ? report.lines : []),
  ].filter(Boolean);
  return {
    output: {video_coverage: coverage, window_s: value.window, duration_s: value.duration, samples: value.samples, changes: value.changes, cues: value.cues, src: value.src, tainted: value.tainted, stopped: value.stopped ?? null, ...(report ? report.output : {})},
    content: [{type: 'text', text: lines.join('\n')}, ...(value.sheet ? [{type: 'file', uri: value.sheet, mime: 'image/jpeg', name: 'video-contact-sheet.jpg'}] : [])],
  };
}

export function browserWatchTool(native, schema, limitsFor = async () => FIXED_LIMITS) {
  const coverage = createCoverage();
  return {
    name: 'browser_watch',
    description: 'Watch a video playing in the current browser page (local-browser or playwright) the way a viewer would: PICTURES ONLY — it does not hear what is said (no sound recording or transcription; for the speech of an online video use web_open + web_watch). mode "scan" first finds where the picture changes and what the sound does over time (tones, beeps, silences, levels, from a downloadable media file only; text only, cheap); the default sheet samples the whole video (or start_ms–end_ms for detail) through the page\'s own player into ONE time-labelled contact sheet, returns the player\'s caption text with times and where the picture changes most. Works for streaming players without a downloadable file. A call that cannot finish in time (or whose seeks stop landing) returns what it covered and where to continue. Restores position and sound, leaves the player paused. Default target: the page\'s largest <video>. The sheet follows the current model\'s limit and the result states what it got; sheet_width asks for larger frames or a cheaper look up to that limit.',
    input: schema({
      target: {type: 'string', description: 'Snapshot ref ("e12") or selector of the <video>; default the page\'s largest video'},
      start_ms: {type: 'number', minimum: 0}, end_ms: {type: 'number', minimum: 0},
      count: {type: 'integer', minimum: 2, maximum: 240, description: 'Frames on the sheet (at most 36; default 12 for ≤30 s, 16 for ≤5 min, 24 longer), or samples for a scan (default 4 per second, at most 240)'},
      sheet_width: {type: 'integer', minimum: MIN_SHEET_WIDTH, description: 'Width in pixels of the sheet, for larger frames or a cheaper look. Default: as wide as the video and the current model allow. Clamped to the model\'s limit; the result reports requested and applied.'},
      mode: {enum: ['sheet', 'scan'], description: 'scan: no images, finely sampled change detection over the window (where and when the picture changes, brief appearances) — run it first on long or eventful videos, then watch sheets only where it matters'},
      server: {type: 'string', description: 'Browser MCP server name; default local-browser'},
    }),
    async execute(input, host) {
      const scan = input.mode === 'scan';
      if (!scan && input.count > MAX_FRAMES) throw new VisualError('WATCH_INPUT', `A sheet holds at most ${MAX_FRAMES} frames; use mode "scan" for finer change detection`);
      const limits = await limitsFor(host);
      const applied = input.sheet_width === undefined ? undefined : clampedRequest('sheet_width', input.sheet_width, limits.maxSide, MIN_SHEET_WIDTH);
      const sized = !scan && (limits.profiled || applied !== undefined) ? {limits, ...(applied === undefined ? {} : {sheetWidth: {requested: input.sheet_width, applied}})} : undefined;
      const run = await native(`${input.server ?? 'local-browser'}_browser_run_code_unsafe`);
      const sessionID = host?.sessionID ?? '';
      if (!scan && coverage.has(sessionID)) {
        // Which video the target is now (the page may have changed) and how long, to check coverage before the work.
        const probe = await run.execute({code: probeCode(input.target)}, host).catch(() => null);
        const text = typeof probe?.output === 'string' ? probe.output : (probe?.content ?? []).filter((c) => c.type === 'text').map((c) => c.text).join('\n');
        let video = null;
        try { video = JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(text ?? '')?.[1] ?? 'null'); } catch {}
        if (video?.src && video.duration > 0) {
          const from = Math.max(0, (input.start_ms ?? 0) / 1000), to = Math.min(video.duration, input.end_ms == null ? video.duration : input.end_ms / 1000);
          const planned = Math.max(2, Math.min(MAX_FRAMES, input.count ?? defaultCount(to - from))), cols = sheetColumns(planned);
          const askedCell = !sized ? undefined : sheetCellWidth({sheetWidth: applied ?? limits.maxSide, cols, rows: Math.ceil(planned / cols), band: LABEL_BAND, aspect: (video.height || 9) / (video.width || 16), videoWidth: video.width, maxSide: limits.maxSide, maxPixels: limits.maxPixels});
          const refused = to > from && coverage.refusal(sessionID, video.src, [from, to], planned, askedCell);
          if (refused) throw new VisualError('WATCH_COVERED', refused, 'recoverable');
        }
      }
      const response = await run.execute({code: watchCode({target: input.target, startMs: input.start_ms, endMs: input.end_ms, count: input.count, scan}, sized ? {width: applied ?? limits.maxSide, limits} : undefined)}, host);
      const text = typeof response?.output === 'string' ? response.output : (response?.content ?? []).filter((c) => c.type === 'text').map((c) => c.text).join('\n');
      const value = parseWatch(text);
      const lines = coverage.note(sessionID, value, sized ? {cell: value.cell[0]} : {});
      const result = watchResult(value, lines, {scanSpacing: value.scan ? null : coverage.scanSpacing(sessionID, value.src, ...value.window), sized});
      if (scan && input.sheet_width !== undefined) {
        result.output.sheet_width = {requested: input.sheet_width, applied: null, note: 'a scan makes no picture'};
        result.content[0] = {...result.content[0], text: `${result.content[0].text}\nsheet_width ${input.sheet_width} was not used: a scan makes no picture.`};
      }
      return result;
    },
  };
}
