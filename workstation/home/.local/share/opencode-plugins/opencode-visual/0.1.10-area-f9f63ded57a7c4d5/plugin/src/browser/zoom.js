// browser_zoom: a region of the agent's own browser page at higher resolution, without reflowing it.
//
// 2026-10-17 audit (real model, artificialanalysis.ai): with no zoom action the agent searched the tool catalog for
// one three times, then CSS-zoomed the page (which reflows layout and moves every target) and fell back to 163
// DOM-scraping calls. Claude's computer use has a zoom action for exactly this. Here the capture runs through the
// page's own Playwright MCP server (its run_code tool, under the caller's permissions) with CDP
// Page.captureScreenshot clip.scale: the page is re-rasterized for the clip at the requested scale; scroll and
// layout do not change. The result maps image pixels back to viewport CSS pixels, the space coordinate clicks use.
import {VisualError} from '../core/contracts.js';
import {callForm, callText} from './call.js';
import {createSeen} from './seen.js';
import {FIXED_LIMITS, viewLine} from '../view-limits.js';
import {aimOf, aimedRegion, placed, aimNote, aimedSchema} from '../aim.js';
import {viewOf, pageViews, headerSize, sha256} from '../views.js';

export const MAX_EDGE = FIXED_LIMITS.maxSide;
export const MAX_SCALE = 6;

/** Page lines that set `deviceFactor`: the pixels per CSS px a CDP clip at scale 1 comes back with (needs `cdp` and `view`).
 * A browser whose screen or flags give it a device scale returns clip × scale × that, and window.devicePixelRatio need not
 * say so. 2026-11-22, isolated Chromium with --force-device-scale-factor=2 (devicePixelRatio read 1): browser_zoom gave
 * 1600×1200 for a 200×150 region at 4× (the mapping divided by 4), browser_look a 1600×1200 picture of an 800×600 viewport
 * with no mapping, and its full-page sheet showed the wrong part of the page. Every clip scale is divided by this factor,
 * so a picture is its CSS size times the scale stated. The run_code context has neither Buffer nor atob: the PNG header is
 * read from its base64. */
export const DEVICE_FACTOR = `const deviceFactor = await (async () => {
    try {
      const {data} = await cdp.send('Page.captureScreenshot', {format: 'png', clip: {x: view.sx, y: view.sy, width: 100, height: 100, scale: 1}});
      const digits = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/', bytes = [];
      for (let i = 0; i < 28; i += 4) { const n = digits.indexOf(data[i]) << 18 | digits.indexOf(data[i + 1]) << 12 | digits.indexOf(data[i + 2]) << 6 | digits.indexOf(data[i + 3]); bytes.push(n >> 16 & 255, n >> 8 & 255, n & 255); }
      const width = ((bytes[16] << 24) | (bytes[17] << 16) | (bytes[18] << 8) | bytes[19]) >>> 0;
      return width > 0 && width < 100000 ? width / 100 : 1;
    } catch { return 1; }
  })();`;

/** Page lines that capture `clip` as PNG, or as JPEG when the PNG would not fit the model's image bytes. They set data and mime. */
export const captureWithin = (clip, imageBytes) => `let {data} = await cdp.send('Page.captureScreenshot', {format: 'png'${clip}}), mime = 'image/png';
    if (data.length > ${Math.ceil(imageBytes * 4 / 3)}) { ({data} = await cdp.send('Page.captureScreenshot', {format: 'jpeg', quality: 85${clip}})); mime = 'image/jpeg'; }`;

/** `limits` are validated numbers (view-limits.js), never read from the model's input. */
export function zoomCode({target, region, padding = 6}, limits = FIXED_LIMITS) {
  const fitted = limits.profiled;
  // Values are embedded as JSON literals; nothing from the model is evaluated as code.
  return `async (page) => {
  const target = ${JSON.stringify(target ?? null)}, region = ${JSON.stringify(region ?? null)}, padding = ${JSON.stringify(padding)};
  let box = region;
  const before = await page.evaluate(() => [window.scrollX, window.scrollY]);
  if (target) {
    const locator = /^e\\d+$/.test(target) ? page.locator('aria-ref=' + target) : page.locator(target).first();
    await locator.scrollIntoViewIfNeeded({timeout: 3000});
    box = await locator.boundingBox();
    if (!box) return {error: 'TARGET_NOT_VISIBLE'};
  }
  const view = await page.evaluate(() => ({sx: window.scrollX, sy: window.scrollY, vw: window.innerWidth, vh: window.innerHeight, dpr: window.devicePixelRatio,
    docW: document.documentElement.scrollWidth, docH: document.documentElement.scrollHeight, href: location.href}));
  // Clamped by edges, so a box near the top/left edge does not grow past its right/bottom. What the viewport cut off
  // is measured on the box itself: padding alone never counts as clipped.
  const x = Math.max(0, box.x - padding), y = Math.max(0, box.y - padding);
  const width = Math.min(view.vw, box.x + box.width + padding) - x, height = Math.min(view.vh, box.y + box.height + padding) - y;
  if (!(width > 0 && height > 0)) return {error: 'REGION_OUTSIDE_VIEWPORT', view};
  const clipped = {top: Math.max(0, -box.y), left: Math.max(0, -box.x), bottom: Math.max(0, box.y + box.height - view.vh), right: Math.max(0, box.x + box.width - view.vw)};
  ${fitted ? `const fit = Math.min(${limits.maxSide} / Math.max(width, height)${limits.maxPixels ? `, Math.sqrt(${limits.maxPixels} / (width * height))` : ''});
  const scale = Math.max(Math.min(1, fit), Math.min(${MAX_SCALE}, fit, __SCALE__));` : `const scale = Math.max(1, Math.min(${MAX_SCALE}, ${MAX_EDGE} / Math.max(width, height), __SCALE__));`}
  const cdp = await page.context().newCDPSession(page);
  try {
    ${DEVICE_FACTOR}
    ${fitted ? `const clip = {x: view.sx + x, y: view.sy + y, width, height, scale: scale / deviceFactor};
    ${captureWithin(', clip', limits.imageBytes)}
    return {region: {x, y, width, height}, clipped, scale, view, scrolledFrom: before, png: data, mime, deviceFactor};` : `const {data} = await cdp.send('Page.captureScreenshot', {format: 'png', clip: {x: view.sx + x, y: view.sy + y, width, height, scale: scale / deviceFactor}});
    return {region: {x, y, width, height}, clipped, scale, view, scrolledFrom: before, png: data, deviceFactor};`}
  } finally { await cdp.detach(); }
}`;
}

export function parseZoom(text) {
  const failure = /### Error\n([\s\S]*?)(?:\n###|$)/.exec(text)?.[1];
  if (failure) {
    const line = failure.split('\n').map((l) => l.trim()).find((l) => l && !l.startsWith('```')) ?? 'unknown error';
    throw new VisualError('ZOOM_FAILED', `The browser could not zoom: ${line.slice(0, 300)}. Take a fresh browser_snapshot and use a current ref, or give a viewport region`, 'recoverable');
  }
  const result = /### Result\n([\s\S]*?)(?:\n###|$)/.exec(text)?.[1] ?? text;
  let value;
  try { value = JSON.parse(result.trim()); } catch { throw new VisualError('ZOOM_FAILED', 'The browser did not return a zoom capture', 'recoverable', {response: text.slice(0, 400)}); }
  if (value.error) throw new VisualError(value.error, value.error === 'TARGET_NOT_VISIBLE' ? 'The target has no visible box (hidden, detached or zero size); take a fresh browser_snapshot and choose a visible ref' : 'The region is outside the current viewport; scroll it into view or give viewport coordinates', 'recoverable', {view: value.view});
  if (typeof value.png !== 'string') throw new VisualError('ZOOM_FAILED', 'The browser returned no image', 'recoverable');
  return value;
}

/** What the viewport edge cut off the requested box, and how to get it: '' when nothing (1 px or more counts). The
 * capture never goes beyond the viewport (CDP captureBeyondViewport resizes the view and can reflow the page). */
export function clipNote(value, {target} = {}) {
  const c = value.clipped ?? {}, view = value.view;
  const sides = [['bottom', 'below'], ['top', 'above'], ['right', 'to the right'], ['left', 'to the left']]
    .filter(([side]) => c[side] >= 1).map(([side, where]) => `${Math.round(c[side])} px ${where}`);
  if (!sides.length) return '';
  const lost = `Clipped at the viewport edge: ${sides.join(', ')} were not captured (the viewport is ${Math.round(view.vw)}×${Math.round(view.vh)}).`;
  const vertical = (c.bottom >= 1) !== (c.top >= 1);
  const pageY = c.bottom >= 1 ? view.sy + c.bottom : Math.max(0, view.sy - c.top);
  const scroll = vertical ? `browser_look page_y ${Math.round(pageY)} scrolls the page by that much and shows it; then zoom again with the region moved ${c.bottom >= 1 ? 'up' : 'down'} by the scroll` : 'scroll the page and zoom again with the region moved by the scroll';
  if (target) return `${lost} The element does not fit in the viewport: zoom on parts of it by region; ${scroll}.`;
  return `${lost} To see the rest: ${scroll}, or zoom by target (a snapshot ref), which scrolls it into view.`;
}

export function zoomResult(value, click = {direct: false, path: 'tools["local-browser"].browser_click'}, {target, limits = FIXED_LIMITS, requestedScale} = {}) {
  const r = value.region, s = value.scale, jpeg = value.mime === 'image/jpeg';
  const bytes = Buffer.from(value.png, 'base64');
  const width = jpeg ? Math.round(r.width * s) : bytes.readUInt32BE(16), height = jpeg ? Math.round(r.height * s) : bytes.readUInt32BE(20);
  const round = (n) => Math.round(n * 100) / 100;
  const from = value.scrolledFrom, scrolled = from && (Math.abs(from[0] - value.view.sx) > 0.5 || Math.abs(from[1] - value.view.sy) > 0.5) ? from.map(Math.round) : null;
  const mapping = `image (u, v) → viewport (${round(r.x)} + u / ${round(s)}, ${round(r.y)} + v / ${round(s)}) CSS pixels`;
  const clip = clipNote(value, {target});
  const view = limits.profiled ? viewLine({width, height, of: `a ${round(r.width)}×${round(r.height)} CSS px region${jpeg ? ', as JPEG' : ''}`, limits, more: s < Math.min(requestedScale, MAX_SCALE) ? `this is ${round(s)}× of the ${round(requestedScale)}× asked, the model's limit; zoom a smaller region` : ''}) : '';
  return {
    output: {region: r, scale: s, image: {width, height}, viewport: {width: value.view.vw, height: value.view.vh, scroll_x: value.view.sx, scroll_y: value.view.sy}, ...(scrolled ? {scrolled_from: scrolled} : {}), ...(clip ? {clipped: value.clipped} : {}), mapping, ...(view ? {view} : {})},
    content: [
      {type: 'text', text: `Zoomed ${round(r.width)}×${round(r.height)} CSS px at (${round(r.x)}, ${round(r.y)}) of the viewport, rendered at ${round(s)}× → ${width}×${height} image. ${scrolled ? `The page was scrolled from (${scrolled[0]}, ${scrolled[1]}) to (${Math.round(value.view.sx)}, ${Math.round(value.view.sy)}) to bring the target into view; layout was not changed.` : 'Page layout and scroll were not changed.'} To act on something seen here: ${mapping}; or by ref: ${callText(click, '{target: "<ref>", element: "<what it is>"}')}.${clip ? `\n${clip}` : ''}${view ? `\n${view}` : ''}`},
      {type: 'file', uri: `data:${jpeg ? 'image/jpeg' : 'image/png'};base64,${value.png}`, mime: jpeg ? 'image/jpeg' : 'image/png', name: jpeg ? 'browser-zoom.jpg' : 'browser-zoom.png'},
    ],
    // The region of the page, in document CSS px: the viewport box moved by the scroll at capture.
    metadata: {image_views: pageViews(value.view, [viewOf({kind: 'zoom', box: {x: value.view.sx + r.x, y: value.view.sy + r.y, width: r.width, height: r.height}, output: headerSize(bytes) ?? {width, height},
      format: jpeg ? 'jpeg' : 'png', sha256: sha256(bytes), viewport_region: r, viewport: {width: value.view.vw, height: value.view.vh, ...(Number.isFinite(value.view.dpr) ? {device_pixel_ratio: value.view.dpr} : {})},
      scroll: {x: value.view.sx, y: value.view.sy}, requested_scale: requestedScale ?? null})])},
  };
}

/** The browser_zoom tool for the plugin's tool list; `native(name)` resolves a registered tool by name. */
export function browserZoomTool(native, schema, limitsFor = async () => FIXED_LIMITS) {
  const seen = createSeen();
  return {
    name: 'browser_zoom',
    description: 'Look closely at the CURRENT LIVE BROWSER TAB (local-browser or playwright). target is a snapshot ref or selector, never a local image/PDF path or URL. For a saved image call read {path, image:{regions:[{x,y,width,height}],scale:2}} using original-image pixels. For PDF detail call document_read {path,range:"1",view:"image",dpi:220,image_format:"png",region:[left,top,right,bottom]} using normalized page coordinates, rerendering the source. Give exactly one of: a snapshot ref (e.g. "e42") OR viewport region in CSS pixels; if both are given, region is used. Returns an image at up to 6x without reflowing: a region zoom neither scrolls nor reflows; a target zoom scrolls the target into view. Pixel coordinates are easy to miss on a scaled picture: a region can name a cell from browser_look grid:true, with a label saying what you want to see. The image follows the current model\'s limit and the result states what it got; zoom a smaller region for more detail. The result maps image pixels back to viewport coordinates.',
    input: schema({
      target: {type: 'string', description: 'Live-tab snapshot ref ("e42") or CSS/Playwright selector; never a local file path or URL. XPath starting with / is unsupported here: use a snapshot ref or viewport region instead. The element is scrolled into view. Give either target or region, not both.'},
      region: aimedSchema('Viewport rectangle in CSS pixels (as on the current screen; the page is not scrolled), an area as you see it, or a cell labelled on a browser_look grid:true picture. Use this instead of target, not together with it.', {width: {type: 'number', exclusiveMinimum: 0}, height: {type: 'number', exclusiveMinimum: 0}}),
      scale: {type: 'number', minimum: 1, maximum: MAX_SCALE, description: 'Default 4; actual scale is limited by the current model\'s image limit and byte budget, maximum 6. Reported raster scale does not create detail absent from source images.'},
      server: {type: 'string', description: 'Browser MCP server name; default local-browser'},
    }),
    async execute(input, host) {
      // Reject this common cross-source mistake before looking up or touching a browser,
      // even when a region accompanies the file path. Region precedence must not hide it.
      if (typeof input.target === 'string' && (/^(?:\/|~\/|file:|https?:\/\/|[A-Za-z]:[\\/])/.test(input.target) || /\.(?:png|jpe?g|webp|gif|bmp|avif|pdf)$/i.test(input.target)))
        throw new VisualError('ZOOM_SOURCE_MISMATCH', 'browser_zoom accepts a live-tab ref/selector, not a file or URL. No browser was touched. Saved image: read {path, image:{regions:[{x,y,width,height}],scale:2}} (original-image pixels). PDF: document_read {path,range:"1",view:"image",dpi:220,image_format:"png",region:[left,top,right,bottom]} (normalized page coordinates). Use the original PDF to recover vector detail; enlarging a page preview cannot restore missing pixels.', 'recoverable');
      if (!input.target && !input.region) throw new VisualError('ZOOM_INPUT', 'Give exactly one of target (snapshot ref or selector) or region (viewport CSS pixels)', 'recoverable');
      // 2026-10-18 (r1-aa): {target, region} failed and cost a step. The region is explicit pixels and zooming it
      // changes nothing on the page, so it wins; target is dropped before the code and the repeat key see it.
      const ignored = input.target && input.region ? input.target : undefined;
      const request = ignored ? {...input, target: undefined} : input;
      const server = request.server ?? 'local-browser';
      const run = await native(`${server}_browser_run_code_unsafe`);
      const limits = await limitsFor(host);
      let aimed = {region: request.region, aim: aimOf(request.region)};
      if (aimed.aim) {
        // Cells are of the viewport, which only the page knows.
        const sized = !placed(request.region) ? null : await run.execute({code: 'async (page) => page.evaluate(() => [innerWidth, innerHeight])'}, host);
        const answer = sized && (typeof sized.output === 'string' ? sized.output : (sized.content ?? []).filter((c) => c.type === 'text').map((c) => c.text).join('\n'));
        const [width, height] = sized ? JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(answer)?.[1] ?? '[1280,800]') : [];
        aimed = aimedRegion(request.region, width, height);
      }
      const code = zoomCode(aimed.aim ? {...request, region: aimed.region} : request, limits).replace('__SCALE__', JSON.stringify(request.scale ?? 4));
      const response = await run.execute({code}, host);
      const text = typeof response?.output === 'string' ? response.output
        : (response?.content ?? []).filter((c) => c.type === 'text').map((c) => c.text).join('\n');
      const value = parseZoom(text);
      const result = zoomResult(value, await callForm(native, server, 'browser_click'), {target: request.target, limits, requestedScale: request.scale ?? 4});
      const same = seen.note(host?.sessionID ?? '', {server, target: request.target, region: request.region, scale: request.scale}, value.png);
      if (same) result.content[0] = {...result.content[0], text: `${result.content[0].text}\n${same}`};
      if (aimed.aim) {
        result.output.aim = {...aimed.aim, note: aimNote(aimed.aim)};
        result.content[0] = {...result.content[0], text: `${result.content[0].text}\n${result.output.aim.note}`};
      }
      if (ignored) result.content[0] = {...result.content[0], text: `${result.content[0].text}\nBoth target and region were given; zoomed the region and ignored target ${JSON.stringify(ignored)}. Give only one next time.`};
      return result;
    },
  };
}
