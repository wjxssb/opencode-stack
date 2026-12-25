import { aimOf, aimedRegion, placed } from '../aim.js';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import { pathToFileURL } from 'node:url';
import { performance } from 'node:perf_hooks';
import { VisualError, id, newTimeline, checkAbort } from '../core/contracts.js';
import { installObservers } from './observers.js';
import { LOCAL_ORIGIN, NETWORK_MODES, localServer } from './local.js';
import { describeError } from '../core/errors.js';
import { existsSync } from 'node:fs';

// The agent screen, which the user watches in OpenCode's side panel (its launcher pins this display). A capture there runs
// in a Chromium with its window, so the page and every step it takes (click, fill, press) are seen while they happen, as a
// card of the calling session (2026-11-30, the user: no agent work out of sight). Anywhere else (a test, a host with no
// agent screen) there is nothing to be seen on, and it stays headless.
export const AGENT_DISPLAY = ':418';
export function shownOnAgentScreen(env = process.env, exists = existsSync) {
  return env.DISPLAY === AGENT_DISPLAY && exists(`/tmp/.X11-unix/X${AGENT_DISPLAY.slice(1)}`);
}
import { FIXED_LIMITS } from '../view-limits.js';
import { headerSize } from '../views.js';

export const PLAYWRIGHT_PIN = '1.63.0-alpha-2026-08-31';
/** A checkpoint region is rasterized again by the browser (CDP clip.scale, as browser_zoom) at up to this many times its
 * CSS size, within the viewing model's limits. 2026-11-22: regions were 1x JPEG q80 crops of the viewport. */
export const CHECKPOINT_SCALE = 4;
/** A checkpoint PNG past this, or past what is left of the capture's checkpoint budget, is JPEG q90 at the same size. */
export const CHECKPOINT_PNG_BYTES = 8 * 1024 * 1024;
/** Checkpoint pictures of one capture, under the store's 64 MiB per job beside the screencast. Past it a checkpoint is the
 * old 1x JPEG q80, and the capture says so. */
export const CHECKPOINT_BYTES = 40 * 1024 * 1024;
/** The raster scale of a checkpoint region: CHECKPOINT_SCALE, bounded by the model's long edge and pixels, and never below
 * the page's own 1x: the stored picture is evidence for any later viewer, and a view of it is fitted to its model. */
export function checkpointScale(region, limits = FIXED_LIMITS) {
  const fit = Math.min(limits.maxSide / Math.max(region.width, region.height), limits.maxPixels ? Math.sqrt(limits.maxPixels / (region.width * region.height)) : Infinity);
  return Math.floor(Math.max(1, Math.min(CHECKPOINT_SCALE, fit)) * 1e4) / 1e4;
}
const running = new Map();
export function browserLifecycle() { return { captures: running.size, browsers: [...running.values()].filter(v => v.browser).length }; }
const ACTIONS = new Set(['click', 'fill', 'hover', 'press', 'scroll', 'resize', 'zoom', 'assert', 'checkpoint']);
const integer = (v, fallback, min, max, field) => {
  const value = v ?? fallback;
  if (!Number.isInteger(value) || value < min || value > max) throw new VisualError('INVALID_INPUT', `${field} must be an integer between ${min} and ${max}`);
  return value;
};
function validateURL(value) {
  let url; try { url = new URL(value); } catch { throw new VisualError('INVALID_URL', 'A complete http or https URL is required'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw new VisualError('INVALID_URL', 'Only http and https URLs without embedded credentials are supported');
  return url.href;
}
export function validateBrowserSpec(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) throw new VisualError('INVALID_INPUT', 'Browser specification must be an object');
  const scenario = spec.scenario ?? [];
  if (!Array.isArray(scenario) || scenario.length > 40) throw new VisualError('INVALID_INPUT', 'Scenario must contain at most 40 actions');
  for (const step of scenario) {
    if (!step || !ACTIONS.has(step.action)) throw new VisualError('INVALID_ACTION', 'Unsupported browser action');
    // `text` is the step schema's field for text; fill and assert read `value` (2026-10-20 audit: every subagent wrote
    // assert {text: 'idle'} first and was refused twice before finding `value`).
    if ((step.action === 'fill' || step.action === 'assert') && step.value === undefined && typeof step.text === 'string') step.value = step.text;
    if (step.selector != null && (typeof step.selector !== 'string' || step.selector.length > 1000)) throw new VisualError('INVALID_INPUT', 'Invalid selector');
    if (step.role != null && (typeof step.role !== 'string' || step.role.length > 80)) throw new VisualError('INVALID_INPUT', 'Invalid role');
    if (step.selector && step.role) throw new VisualError('INVALID_INPUT', 'Choose either selector or role');
    if (step.name != null && (typeof step.name !== 'string' || step.name.length > 300)) throw new VisualError('INVALID_INPUT', 'Invalid accessible name');
    if (step.label != null && (typeof step.label !== 'string' || step.label.length > 100)) throw new VisualError('INVALID_INPUT', 'Invalid checkpoint label');
    if (!['resize', 'zoom', 'checkpoint', 'scroll'].includes(step.action) && !step.selector && !step.role) throw new VisualError('INVALID_INPUT', `${step.action} requires a semantic target`);
    if (step.action === 'fill' && (typeof step.value !== 'string' || step.value.length > 10000)) throw new VisualError('INVALID_INPUT', 'fill requires value: the text to fill (a string of at most 10000 characters)');
    if (step.action === 'press' && (typeof step.key !== 'string' || !step.key.length || step.key.length > 80)) throw new VisualError('INVALID_INPUT', 'press requires a key');
    if (step.action === 'assert' && typeof step.value !== 'string' && typeof step.value !== 'boolean') throw new VisualError('INVALID_INPUT', 'assert requires value: the exact visible text (a string) or visibility (true/false)');
    if (step.action === 'resize') { integer(step.width, null, 240, 1920, 'width'); integer(step.height, null, 200, 1200, 'height'); }
    if (step.action === 'scroll' && (typeof step.value !== 'number' || !Number.isFinite(step.value) || Math.abs(step.value) > 10000)) throw new VisualError('INVALID_INPUT', 'scroll value must be a vertical pixel delta in [-10000,10000]');
    if (step.action === 'zoom' && (typeof step.value !== 'number' || !Number.isFinite(step.value) || step.value < 0.25 || step.value > 4)) throw new VisualError('INVALID_INPUT', 'zoom value must be a page layout scale between 0.25 and 4');
    if (step.region != null) {
      if (step.action !== 'checkpoint' || typeof step.region !== 'object' || Array.isArray(step.region)) throw new VisualError('INVALID_INPUT', 'region is supported only by checkpoint');
      aimOf(step.region);
      if (!placed(step.region)) for (const field of ['x','y','width','height']) integer(step.region[field], null, ['x','y'].includes(field) ? 0 : 1, 1920, `region.${field}`);
    }
  }
  const labels = scenario.filter(x => x.label).map(x => x.label);
  if (new Set(labels).size !== labels.length || labels.some(x => ['initial', 'final'].includes(x))) throw new VisualError('INVALID_INPUT', 'Checkpoint labels must be unique; initial/final are reserved');
  // A local HTML source (sources/resolver.js) carries its served root; only the resolver produces it.
  const local = spec.source?.kind === 'browser' && spec.source.local ? spec.source.local : null;
  if (!local && spec.network !== undefined) throw new VisualError('INVALID_INPUT', 'network applies only to a local HTML page source; URL captures always use the live network');
  const network = local ? (spec.network ?? 'local') : 'live';
  if (!NETWORK_MODES.has(network)) throw new VisualError('INVALID_INPUT', 'network must be "local" (default: only the page\'s own directory) or "live" (also outbound http(s))');
  if (local && (typeof local.root !== 'string' || !path.isAbsolute(local.root) || typeof local.entry !== 'string' || !String(spec.url).startsWith(LOCAL_ORIGIN + '/')))
    throw new VisualError('INVALID_SOURCE', 'Local page source is malformed');
  return { ...spec, url: validateURL(spec.url), scenario, local, network,
    viewport: { width: integer(spec.viewport?.width, 1280, 240, 1920, 'viewport.width'), height: integer(spec.viewport?.height, 800, 200, 1200, 'viewport.height') },
    timeout_ms: integer(spec.timeout_ms, 20000, 500, 60000, 'timeout_ms'),
    settle_ms: integer(spec.settle_ms, 180, 20, 2000, 'settle_ms'),
    max_frames: integer(spec.max_frames, 48, 2, 240, 'max_frames'),
    max_events: integer(spec.max_events, 500, 10, 5000, 'max_events') };
}
async function playwright() {
  let base = process.env.OVR_PLAYWRIGHT_PATH ?? path.join(os.homedir(), '.local/share/opencode-runtime/current/integrations/playwright-mcp/node_modules/playwright-core');
  if (base.endsWith('.mjs') || base.endsWith('.js')) base = path.dirname(base);
  let metadata;
  try { metadata = JSON.parse(await fs.readFile(path.join(base, 'package.json'), 'utf8')); }
  catch (error) { throw new VisualError('DEPENDENCY_UNAVAILABLE', `Pinned playwright-core is unavailable at ${base} (${describeError(error).causeText}); configure OVR_PLAYWRIGHT_PATH`, 'recoverable'); }
  if (metadata.name !== 'playwright-core' || metadata.version !== PLAYWRIGHT_PIN) throw new VisualError('DEPENDENCY_VERSION', `Expected playwright-core ${PLAYWRIGHT_PIN}`);
  return import(pathToFileURL(path.join(base, 'index.mjs')).href);
}

export async function captureBrowser(input, { store, owner, signal, progress = () => {}, limits = FIXED_LIMITS } = {}) {
  const spec = validateBrowserSpec(input); checkAbort(signal);
  if (typeof store?.putArtifact !== 'function') throw new VisualError('STORE_REQUIRED', 'An artifact store is required');
  const timeline = newTimeline({ kind: 'browser', url: spec.url, viewport: spec.viewport, scenario: spec.scenario }, owner);
  const started = performance.now(); const elapsed = () => Math.max(0, performance.now() - started);
  const key = `__ovr_${id('state')}`; const lifecycle = { browser: false }; running.set(timeline.id, lifecycle);
  let browserServer, browser, context, page, deadline, closing, accepting = true, stopReason = null, currentAction = null, lastNetwork = 0;
  let firstFrameTimestamp = null, firstFrameElapsed = null, storedFrames = 0, reservedFrames = 0, droppedFrames = 0, droppedEvents = 0, pendingError = null, failure = null;
  let checkpointBytes = 0, checkpointsReduced = 0;
  const pendingFrames = new Set(); const inflight = new Set(); const requestIDs = new WeakMap();
  const checkpointReserve = Math.min(spec.max_frames, spec.scenario.length + 2);
  const streamLimit = spec.max_frames - checkpointReserve;
  const phaseLimit = Math.max(1, Math.floor(streamLimit / (spec.scenario.length + 2)));
  const phaseFrames = new Map(); let capturePhase = 'initial', lastStreamTimestamp = -Infinity;
  let streamFrames = 0;
  const closeOwned = () => {
    if (!browserServer && !browser) return Promise.resolve();
    if (!closing) closing = (async () => {
      const force = setTimeout(() => { if (browserServer) void browserServer.kill().catch(() => {}); }, 5000);
      try {
        await Promise.allSettled([browser?.close(), browserServer?.close()]);
        const child = browserServer?.process();
        if (child && child.exitCode === null && child.signalCode === null) await new Promise(resolve => child.once('exit', resolve));
      } finally { clearTimeout(force); }
    })();
    return closing;
  };
  const stop = (error) => { if (!stopReason) stopReason = error; if (browserServer || browser) void closeOwned(); };
  // Local page (browser/local.js): served from Node, never over a socket. `sealed` = network "local".
  const sealed = Boolean(spec.local) && spec.network === 'local';
  const blockedHosts = new Map();
  const blocked = href => { let host; try { host = new URL(href).host || href.slice(0, 80); } catch { host = String(href).slice(0, 80); } blockedHosts.set(host, (blockedHosts.get(host) ?? 0) + 1); };
  const server = spec.local ? localServer(spec.local, { assertExternal: file => store.assertExternalSourcePath?.(file), emit: (type, data) => emit(type, data) }) : null;
  const localWarnings = () => {
    if (blockedHosts.size) timeline.warnings.push({ code: 'LOCAL_NETWORK_BLOCKED', requests: [...blockedHosts.values()].reduce((a, b) => a + b, 0), hosts: [...blockedHosts.keys()].slice(0, 20),
      message: 'network "local": requests outside the page\'s own directory were blocked. If the page needs them (CDN scripts, fonts, APIs), rerun with network:"live", which also lets the page\'s script send what it reads out.' });
    if (server?.refused.length) timeline.warnings.push({ code: 'LOCAL_FILES_REFUSED', count: server.refused.length, files: server.refused.slice(0, 20),
      message: 'These requests under the page\'s directory were refused (dotfiles, credential-shaped names, paths outside the directory, missing files or size caps); see local_refused events.' });
    if (server) timeline.metrics.local_page = { root: spec.local.root, entry: spec.local.entry, network: spec.network, served_bytes: server.served() };
  };
  const onAbort = () => stop(new VisualError('CANCELLED', 'Browser capture cancelled', 'recoverable'));
  const check = () => { if (stopReason) throw stopReason; checkAbort(signal); if (pendingError) throw pendingError; };
  const remaining = () => { check(); return Math.max(1, spec.timeout_ms - elapsed()); };
  const emit = (type, data, t_ms = elapsed(), action_id = currentAction) => {
    if (!accepting) return;
    if (timeline.events.length >= spec.max_events) { droppedEvents++; return; }
    timeline.events.push({ id: id('ev'), t_ms: Math.max(0, t_ms), type, data, ...(action_id ? { action_id } : {}) });
  };
  const report = async message => {
    try { await progress(message); }
    catch { emit('progress_unavailable', {}); }
  };
  async function saveFrame(data, { t_ms, width, height, checkpoint, action_id, capture_mode, view, mime = 'image/jpeg' }) {
    const artifact = await store.putArtifact(data, mime);
    timeline.frames.push({ id: id('fr'), t_ms, artifact, width, height, capture_mode, ...(checkpoint ? { checkpoint } : {}), ...(action_id ? { action_id } : {}), ...(view ? { view } : {}) });
    storedFrames++;
  }
  function streamFrame(frame) {
    if (!accepting || stopReason || pendingFrames.size >= 4 || streamFrames >= streamLimit || storedFrames + reservedFrames >= spec.max_frames
      || (phaseFrames.get(capturePhase) ?? 0) >= phaseLimit || frame.timestamp - lastStreamTimestamp < 80) { droppedFrames++; return; }
    if (firstFrameTimestamp === null) { firstFrameTimestamp = frame.timestamp; firstFrameElapsed = elapsed(); }
    // Playwright delivers timestamps in milliseconds; preserve capture-relative deltas.
    const t_ms = Math.max(0, firstFrameElapsed + frame.timestamp - firstFrameTimestamp);
    streamFrames++; reservedFrames++; lastStreamTimestamp = frame.timestamp;
    phaseFrames.set(capturePhase, (phaseFrames.get(capturePhase) ?? 0) + 1);
    const job = saveFrame(frame.data, { t_ms, width: frame.viewportWidth, height: frame.viewportHeight, action_id: currentAction, capture_mode: 'screencast' })
      .catch(error => { pendingError = error; }).finally(() => { reservedFrames--; pendingFrames.delete(job); });
    pendingFrames.add(job);
  }
  async function drain() {
    check(); const state = await page.evaluate(k => window[k]?.drain(), key);
    if (!state) return null;
    const offset = elapsed() - state.now;
    for (const event of state.events) emit(event.type, event.data, offset + event.browser_ms);
    droppedEvents += state.dropped;
    return state;
  }
  async function settle() {
    let samples = 0;
    while (true) {
      check(); const state = await drain(); samples++;
      const finiteRunning = state?.animations.filter(a => a.finite && (a.playState === 'running' || a.playState === 'pending')).length ?? 0;
      if (state && state.readyState !== 'loading' && state.quiet_ms >= spec.settle_ms && !inflight.size && elapsed() - lastNetwork >= spec.settle_ms && !finiteRunning) {
        emit('settled', { quiet_ms: state.quiet_ms, samples, infinite_animations: state.animations.filter(a => !a.finite && a.playState === 'running').length });
        return;
      }
      await page.waitForTimeout(Math.min(40, remaining()));
    }
  }
  async function snapshot(checkpoint, action_id = currentAction, region = null) {
    check(); await drain();
    const data = await page.evaluate(k => window[k].snapshot(), key);
    const snap = { t_ms: elapsed(), checkpoint, action_id, ...data };
    try { snap.accessibility = (await page.locator('body').ariaSnapshot({ timeout: Math.min(remaining(), 1500) })).slice(0, 16000); }
    catch { snap.accessibility = null; }
    timeline.snapshots.push(snap);
    const aimed = aimedRegion(region, data.viewport.width, data.viewport.height);
    region = aimed.region;
    if (region && (region.x + region.width > data.viewport.width || region.y + region.height > data.viewport.height)) throw new VisualError('INVALID_REGION', 'Checkpoint region must be wholly inside the current viewport');
    if (storedFrames + reservedFrames < spec.max_frames - (checkpoint === 'final' ? 0 : 1)) {
      reservedFrames++;
      try {
        const shot = await checkpointPicture(region, data.viewport);
        await saveFrame(shot.bytes,
        { t_ms: elapsed(), width: shot.width, height: shot.height, checkpoint, action_id, capture_mode: 'checkpoint', mime: shot.mime,
          view: { coordinate_space: 'viewport-css-pixels', region: region ?? { x:0,y:0,width:data.viewport.width,height:data.viewport.height },
            ...(aimed.aim ? { aim: aimed.aim } : {}), viewport: data.viewport, page_layout_zoom: await page.evaluate(() => Number.parseFloat(document.documentElement.style.zoom) || 1),
            zoom_kind: 'page-layout-zoom', inspection_resize: false, raster_scale: shot.scale, encoding: shot.encoding, capture: shot.capture } }); }
      finally { reservedFrames--; }
    } else droppedFrames++;
  }
  const checkpointWarning = () => ({ code: 'CHECKPOINT_BYTE_BUDGET', reduced: checkpointsReduced, limit_bytes: CHECKPOINT_BYTES,
    message: 'Checkpoint pictures passed this capture\'s budget; the later ones are 1x JPEG viewport crops. Capture fewer checkpoints or smaller regions for sharp ones.' });
  /** One checkpoint picture. The whole viewport is taken at its CSS pixels (the context's device scale is 1); a region is
   * rasterized again for its clip at checkpointScale (CDP clip.scale: layout and scroll unchanged, as browser_zoom), so
   * it holds detail a crop of the viewport cannot. PNG; JPEG q90 at the same size when the PNG passes CHECKPOINT_PNG_BYTES
   * or the room left in CHECKPOINT_BYTES; past that budget the old 1x JPEG q80. */
  async function checkpointPicture(region, viewport) {
    const room = CHECKPOINT_BYTES - checkpointBytes, limit = Math.min(CHECKPOINT_PNG_BYTES, room);
    const taken = (bytes, mime, scale, capture, encoding) => {
      checkpointBytes += bytes.length;
      const size = headerSize(bytes) ?? { width: Math.round((region?.width ?? viewport.width) * scale), height: Math.round((region?.height ?? viewport.height) * scale) };
      return { bytes, mime, scale, capture, encoding, ...size };
    };
    const legacy = async () => {
      checkpointsReduced++;
      // Playwright screenshot clip is in the current viewport when fullPage=false; its implementation adds the page
      // scroll offset before the CDP capture.
      return taken(await page.screenshot({ type: 'jpeg', quality: 80, timeout: remaining(), animations: 'allow', ...(region ? { clip: region } : {}) }), 'image/jpeg', 1, 'playwright-viewport-crop', 'jpeg-q80');
    };
    if (room <= 0) return legacy();
    if (!region) {
      const png = await page.screenshot({ type: 'png', timeout: remaining(), animations: 'allow' });
      if (png.length <= limit) return taken(png, 'image/png', 1, 'playwright-viewport', 'png');
      const jpeg = await page.screenshot({ type: 'jpeg', quality: 90, timeout: remaining(), animations: 'allow' });
      return jpeg.length <= room ? taken(jpeg, 'image/jpeg', 1, 'playwright-viewport', 'jpeg-q90') : legacy();
    }
    const scale = checkpointScale(region, limits);
    const cdp = await page.context().newCDPSession(page);
    try {
      // The visual viewport's place in the document, in CSS px: what Playwright's own clip adds (crPage takeScreenshot).
      const { cssVisualViewport: visual } = await cdp.send('Page.getLayoutMetrics');
      const clip = { x: visual.pageX + region.x, y: visual.pageY + region.y, width: region.width, height: region.height, scale };
      const png = Buffer.from((await cdp.send('Page.captureScreenshot', { format: 'png', clip })).data, 'base64');
      if (png.length <= limit) return taken(png, 'image/png', scale, 'cdp-clip-rasterized', 'png');
      const jpeg = Buffer.from((await cdp.send('Page.captureScreenshot', { format: 'jpeg', quality: 90, clip })).data, 'base64');
      if (jpeg.length <= room) return taken(jpeg, 'image/jpeg', scale, 'cdp-clip-rasterized', 'jpeg-q90');
    } finally { await cdp.detach().catch(() => {}); }
    return legacy();
  }
  async function locator(step) {
    const target = step.role ? page.getByRole(step.role, step.name == null ? {} : { name: step.name, exact: true }) : page.locator(step.selector ?? 'body');
    const count = await target.count();
    if (count !== 1) throw new VisualError('AMBIGUOUS_TARGET', `Action target matched ${count} elements; exactly one is required`, 'recoverable');
    return target;
  }
  try {
    signal?.addEventListener('abort', onAbort, { once: true });
    deadline = setTimeout(() => stop(new VisualError('TIMEOUT', `Browser capture exceeded ${spec.timeout_ms} ms`, 'recoverable')), spec.timeout_ms);
    const { chromium } = await playwright(); check();
    await report('Launching isolated Chromium');
    const shown = shownOnAgentScreen();
    browserServer = await chromium.launchServer({ headless: !shown, host: '127.0.0.1', timeout: remaining(), handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false,
      // network "local": WebRTC may not use UDP outside a proxy, and the context's proxy is dead (below), so traffic
      // that bypasses context.route (WebSocket, WebRTC, prefetch) cannot leave either.
      args: ['--disable-gpu', '--disable-dev-shm-usage', '--mute-audio', '--disable-speech-synthesis-api', ...(sealed ? ['--force-webrtc-ip-handling-policy=disable_non_proxied_udp'] : []),
        // its window as large as the page it shows, no first-run or default-browser questions in the way
        ...(shown ? [`--window-size=${spec.viewport.width},${spec.viewport.height + 90}`, '--no-first-run', '--no-default-browser-check'] : [])] });
    check(); browser = await chromium.connect(browserServer.wsEndpoint(), { timeout: remaining() });
    lifecycle.browser = true; check();
    context = await browser.newContext({ viewport: spec.viewport, deviceScaleFactor: 1, locale: 'en-US', timezoneId: 'UTC', reducedMotion: 'no-preference', colorScheme: 'light', acceptDownloads: false, serviceWorkers: 'block',
      ...(sealed ? { proxy: { server: 'http://127.0.0.1:9', bypass: '<-loopback>' } } : {}) });
    await context.addInitScript(installObservers, { key, maxEvents: Math.min(spec.max_events, 1000) });
    page = await context.newPage();
    context.on('page', extra => { if (extra !== page) { emit('popup_blocked', {}); void extra.close().catch(() => {}); } });
    page.on('dialog', dialog => { emit('dialog_dismissed', { type: dialog.type() }); void dialog.dismiss().catch(() => {}); });
    page.on('console', msg => emit('console', { level: msg.type(), text: msg.text().slice(0, 1500) }));
    page.on('pageerror', error => emit('pageerror', { message: error.message.slice(0, 1500) }));
    page.on('request', request => {
      const request_id = id('rq'); requestIDs.set(request, request_id);
      if (!['websocket', 'eventsource'].includes(request.resourceType())) inflight.add(request);
      lastNetwork = elapsed();
      emit('request', { request_id, url: request.url().slice(0, 1000), method: request.method(), resource_type: request.resourceType() });
    });
    page.on('requestfinished', request => {
      inflight.delete(request); lastNetwork = elapsed();
      emit('requestfinished', { request_id: requestIDs.get(request), url: request.url().slice(0, 1000) });
    });
    page.on('requestfailed', request => {
      inflight.delete(request); lastNetwork = elapsed();
      emit('requestfailed', { request_id: requestIDs.get(request), url: request.url().slice(0, 1000), method: request.method(), error: request.failure()?.errorText });
    });
    page.on('response', response => emit('response', { request_id: requestIDs.get(response.request()), url: response.url().slice(0, 1000), status: response.status() }));
    page.on('framenavigated', frame => {
      const main = frame === page.mainFrame();
      emit('navigation', { url: frame.url().slice(0, 1000), main_frame: main });
      if (main) {
        try { validateURL(frame.url()); }
        catch { stop(new VisualError('INVALID_URL', 'Top-level navigation left the permitted http/https URL schemes', 'recoverable')); }
        if (spec.local && new URL(frame.url()).origin !== LOCAL_ORIGIN) stop(new VisualError('INVALID_URL', 'Top-level navigation left the local page', 'recoverable'));
      }
    });
    // Chromium never proxies loopback by default (`<-loopback>` above removes that), and WebSockets bypass
    // context.route: a sealed page's sockets are closed before they connect.
    if (sealed) await context.routeWebSocket(/.*/, ws => { blocked(ws.url()); ws.close(); });
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (server && url.origin === LOCAL_ORIGIN) return server.serve(route);
      if (sealed) { blocked(url.href); return route.abort('blockedbyclient'); }
      return ['http:', 'https:'].includes(url.protocol) ? route.continue() : route.abort();
    });
    timeline.metrics.playwright_version = PLAYWRIGHT_PIN;
    timeline.metrics.browser_version = browser.version();
    timeline.metrics.determinism = { locale: 'en-US', timezone: 'UTC', dpr: 1, reduced_motion: 'no-preference', clock: 'real', network: spec.network, browser_context: 'isolated',
      ...(spec.local ? { source_kind: 'local_html', local_origin: LOCAL_ORIGIN } : {}) };
    timeline.metrics.stream_sampling = { strategy: 'phase-reserved-time-sampling', minimum_interval_ms: 80, per_phase_limit: phaseLimit, stream_frame_limit: streamLimit,
      phases: spec.scenario.length + 2, observation_scope: 'main-frame-dom-and-ax' };
    let screencast = false;
    try { await page.screencast.start({ onFrame: streamFrame, size: spec.viewport, quality: 55 }); screencast = true; }
    catch (error) { timeline.warnings.push({ code: 'SCREENCAST_UNAVAILABLE', message: String(error.message).slice(0, 240) }); }
    timeline.metrics.capture_mode = screencast ? 'screencast+checkpoints' : 'checkpoints-only';
    await page.goto(spec.url, { waitUntil: 'domcontentloaded', timeout: remaining() });
    await settle(); await snapshot('initial');
    for (let i = 0; i < spec.scenario.length; i++) {
      check(); const step = spec.scenario[i]; currentAction = id('ac'); capturePhase = `action-${i + 1}`; lastStreamTimestamp = -Infinity;
      const record = { id: currentAction, action: step.action, target: step.selector ?? (step.role ? { role: step.role, name: step.name } : null), t_ms: elapsed(), status: 'running', execution_status: 'not_started', verification_status: 'pending', replay_allowed: false };
      timeline.actions.push(record);
      await report(`Browser action ${i + 1}/${spec.scenario.length}: ${step.action}`);
      try {
        const options = { timeout: remaining() };
        if (['click', 'fill', 'hover', 'press', 'assert', 'scroll'].includes(step.action)) {
          const target = await locator(step);
          record.execution_status = 'attempted';
          if (step.action === 'click') await target.click(options);
          else if (step.action === 'fill') await target.fill(step.value, options);
          else if (step.action === 'hover') await target.hover(options);
          else if (step.action === 'press') await target.press(step.key, options);
          else if (step.action === 'scroll') await target.evaluate((el, amount) => el === document.body ? window.scrollBy(0, amount) : el.scrollBy(0, amount), step.value);
          else {
            const actual = typeof step.value === 'boolean' ? await target.isVisible() : (await target.innerText(options)).replace(/\s+/g, ' ').trim();
            if (actual !== step.value) throw new VisualError('ASSERTION_FAILED', 'Browser assertion failed', 'recoverable', { expected: step.value, actual });
          }
        } else if (step.action === 'resize') {
          record.execution_status = 'attempted';
          await page.setViewportSize({ width: step.width, height: step.height });
        } else if (step.action === 'zoom') {
          record.execution_status = 'attempted';
          // Render/layout zoom affects actual pixels and element bounds. It is separate
          // from cropping or resizing an existing screenshot, and from browser chrome zoom.
          await page.evaluate(value => { document.documentElement.style.zoom = String(value); }, step.value);
          record.zoom = { kind:'page-layout-zoom', factor:step.value, screenshot_resize:false };
        }
        record.execution_status = ['assert', 'checkpoint'].includes(step.action) ? 'checked' : 'applied';
        // Every step waits for observable DOM/network/finite animation quietness.
        await settle(); record.status = 'completed'; record.verification_status = 'completed'; record.end_t_ms = elapsed();
        await snapshot(step.label ?? `action-${i + 1}`, currentAction, step.region ?? null);
      } catch (error) {
        record.end_t_ms = elapsed();
        if (record.verification_status !== 'completed') {
          record.status = 'failed'; record.verification_status = 'incomplete';
          record.outcome = record.execution_status === 'not_started' ? 'NOT_APPLIED'
            : ['assert', 'checkpoint'].includes(step.action) ? 'FAILED' : 'UNKNOWN';
        } else record.evidence_status = 'incomplete';
        record.error = { code: stopReason?.code ?? error.code ?? 'BROWSER_ERROR', message: String(error.message ?? error).slice(0, 400) };
        throw error;
      }
    }
    currentAction = null; capturePhase = 'final'; lastStreamTimestamp = -Infinity; await settle(); await snapshot('final');
    timeline.source.final_url = page.url();
    if (screencast) await page.screencast.stop();
    await Promise.all([...pendingFrames]); check(); await drain();
    timeline.frames.sort((a, b) => a.t_ms - b.t_ms); timeline.events.sort((a, b) => a.t_ms - b.t_ms);
    Object.assign(timeline.metrics, { duration_ms: elapsed(), stored_frames: storedFrames, dropped_frames: droppedFrames, dropped_events: droppedEvents, actions_completed: timeline.actions.length, checkpoint_bytes: checkpointBytes });
    if (droppedFrames) timeline.warnings.push({ code: 'FRAME_BUDGET', dropped: droppedFrames });
    if (checkpointsReduced) timeline.warnings.push(checkpointWarning());
    if (droppedEvents) timeline.warnings.push({ code: 'EVENT_BUDGET', dropped: droppedEvents });
    localWarnings();
    timeline.end_time = new Date().toISOString(); return timeline;
  } catch (error) {
    failure = stopReason ?? (error instanceof VisualError ? error
      : new VisualError(error.name === 'TimeoutError' ? 'TIMEOUT' : 'BROWSER_ERROR', String(error.message ?? error).slice(0, 600), 'recoverable'));
    throw failure;
  } finally {
    // Closing an owned context can abort live EventSource requests. Those are
    // lifecycle cleanup, not page defects or captured network failures.
    accepting = false;
    clearTimeout(deadline); signal?.removeEventListener('abort', onAbort);
    await closeOwned();
    await Promise.all([...pendingFrames]);
    running.delete(timeline.id);
    if (failure) {
      // Attach only after the owned browser has exited and accepted CAS writes
      // have settled. The caller can persist these observations without
      // claiming the capture completed or replaying uncertain side effects.
      timeline.frames.sort((a, b) => a.t_ms - b.t_ms);
      timeline.events.sort((a, b) => a.t_ms - b.t_ms);
      timeline.end_time = new Date().toISOString();
      Object.assign(timeline.metrics, { duration_ms: elapsed(), stored_frames: storedFrames,
        dropped_frames: droppedFrames, dropped_events: droppedEvents, checkpoint_bytes: checkpointBytes,
        actions_completed: timeline.actions.filter(action => action.status === 'completed').length,
        capture_status: 'PARTIAL', failure: { code: failure.code, class: failure.class }, replay_allowed: false });
      timeline.warnings.push({ code: 'PARTIAL_CAPTURE', message: 'Capture stopped before completion; retained observations do not authorize replay of completed or uncertain actions.' });
      if (droppedFrames) timeline.warnings.push({ code: 'FRAME_BUDGET', dropped: droppedFrames });
      if (droppedEvents) timeline.warnings.push({ code: 'EVENT_BUDGET', dropped: droppedEvents });
      if (checkpointsReduced) timeline.warnings.push(checkpointWarning());
      if (pendingError) timeline.warnings.push({ code: 'ARTIFACT_WRITE_FAILED', error_code: pendingError.code ?? 'STORE_WRITE_FAILED' });
      localWarnings();
      for (const frame of timeline.frames) timeline.evidence.push({ id: id('ve'), timeline_id: timeline.id,
        t_ms: frame.t_ms, frame_id: frame.id, artifact: frame.artifact,
        ...(frame.action_id ? { action_id: frame.action_id } : {}), confidence: 1 });
      failure.partial_timeline = timeline;
    }
  }
}
