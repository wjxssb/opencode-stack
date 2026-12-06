// browser_look: what the page looks like right now, with every visible interactive element labelled by the
// snapshot ref that acts on it — the screenshot/accessibility-tree fusion browser computer use needs.
//
// 2026-10-17 real-model audit (artificialanalysis.ai, a feed, settings, a canvas game): the agent avoided vision
// and routed through JavaScript (163 evaluate calls on one site, canvas pixels read with getImageData). A plain
// screenshot carries no identities (the MCP even tells the model not to act from it); the AX snapshot has no
// picture. Set-of-marks closes that: one image where each clickable thing shows its ref, so the model can point
// at what it sees and act by stable ref (identity first, coordinates last). Canvas and video regions are called
// out with their viewport boxes, the space coordinate clicks use (the audit's game clicks first used canvas-local
// coordinates and missed). The overlay is pointer-events:none, removed right after the capture, and never part
// of the page's accessibility tree the model acts on.
import {VisualError} from '../core/contracts.js';
import {callForm, callText} from './call.js';
import {createSeen} from './seen.js';
import {MAX_SCALE, captureWithin, DEVICE_FACTOR} from './zoom.js';
import {FIXED_LIMITS, MIN_SHEET_WIDTH, clampedRequest, viewLine} from '../view-limits.js';
import {gridOf, gridNote} from '../aim.js';
import {viewOf, pageViews, headerSize, sha256} from '../views.js';

const INTERACTIVE = new Set(['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'combobox', 'listbox', 'option',
  'menuitem', 'menuitemcheckbox', 'menuitemradio', 'tab', 'switch', 'slider', 'spinbutton', 'treeitem', 'gridcell', 'columnheader']);
export const MAX_MARKS = 80;
const MAX_SHEET = FIXED_LIMITS.maxSide;
const SHEET_GAP = 8, SHEET_BAND = 20;

/** Visible elements of a `browser_snapshot {boxes:true}` response: ref, role, name, viewport box. */
export function parseBoxedSnapshot(text, viewport, {all = false} = {}) {
  const rows = [];
  for (const line of text.split('\n')) {
    const m = /^\s*- ([a-z]+)(?: "((?:[^"\\]|\\.)*)")?(.*?)\[ref=(e\d+)\](.*?)\[box=(-?[\d.]+),(-?[\d.]+),([\d.]+),([\d.]+)\]/.exec(line);
    if (!m) continue;
    const [, role, name = '', before, ref, after, x, y, w, h] = m;
    const box = {x: +x, y: +y, width: +w, height: +h};
    const pointer = /\[cursor=pointer\]/.test(before + after);
    const visible = box.width > 1 && box.height > 1 && (all || (box.x < viewport.width && box.y < viewport.height && box.x + box.width > 0 && box.y + box.height > 0));
    if (!visible) continue;
    if (INTERACTIVE.has(role) || pointer) rows.push({ref, role, name: name.slice(0, 80), box, kind: 'interactive'});
    else if (all && role === 'img') rows.push({ref, role, name: name.slice(0, 80), box, kind: 'image'});
    else if (/canvas|video/i.test(name) || role === 'video' || /\bcanvas\b/.test(before)) rows.push({ref, role, name: name.slice(0, 80), box, kind: 'surface'});
  }
  return rows;
}

/** `fit` ({width, limits}: validated numbers) sizes the picture to the model; without it the viewport is taken as it is. */
export function markCode(marks, fit, grid = false) {
  return `async (page) => {
  const marks = ${JSON.stringify(marks)};
  const view = await page.evaluate(() => ({sx: window.scrollX, sy: window.scrollY, vw: window.innerWidth, vh: window.innerHeight,
    docH: document.documentElement.scrollHeight, docW: document.documentElement.scrollWidth, href: location.href, dpr: window.devicePixelRatio}));
  const surfaces = await page.evaluate(() => [...document.querySelectorAll('canvas, video, iframe')].map((el) => {
    const r = el.getBoundingClientRect();
    return {tag: el.tagName.toLowerCase(), x: r.x, y: r.y, width: r.width, height: r.height, intrinsic: el.tagName === 'CANVAS' ? [el.width, el.height] : el.tagName === 'VIDEO' ? [el.videoWidth, el.videoHeight] : null};
  }).filter((s) => s.width > 1 && s.height > 1 && s.x < innerWidth && s.y < innerHeight && s.x + s.width > 0 && s.y + s.height > 0));
  await page.evaluate((marks) => {
    const layer = document.createElement('div'); layer.id = '__opencode_marks__';
    layer.setAttribute('aria-hidden', 'true');
    layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647';
    marks.forEach((m, i) => {
      const hue = (i * 47) % 360, b = document.createElement('div');
      b.style.cssText = 'position:fixed;box-sizing:border-box;border:2px solid hsl(' + hue + ',90%,45%);left:' + m.box.x + 'px;top:' + m.box.y + 'px;width:' + m.box.width + 'px;height:' + m.box.height + 'px';
      const t = document.createElement('div'); t.textContent = m.ref;
      t.style.cssText = 'position:fixed;font:bold 11px/13px monospace;color:#fff;padding:0 3px;background:hsl(' + hue + ',90%,32%);left:' + Math.max(0, m.box.x) + 'px;top:' + Math.max(0, m.box.y - 13) + 'px';
      layer.append(b, t);
    });
    document.documentElement.append(layer);
  }, marks);${grid ? `
  await page.evaluate(({columns, rows}) => {
    const layer = document.getElementById('__opencode_marks__'), W = innerWidth / columns, H = innerHeight / rows;
    for (let c = 0; c < columns; c++) for (let r = 0; r < rows; r++) {
      const cell = document.createElement('div');
      cell.style.cssText = 'position:fixed;box-sizing:border-box;border:1px solid #ff0;left:' + c * W + 'px;top:' + r * H + 'px;width:' + W + 'px;height:' + H + 'px';
      const name = document.createElement('div'); name.textContent = String.fromCharCode(65 + c) + (r + 1);
      name.style.cssText = 'position:absolute;left:1px;top:1px;font:bold 13px/15px monospace;color:#ff0;padding:0 3px;background:#000';
      cell.append(name); layer.append(cell);
    }
  }, await page.evaluate(() => { const w = innerWidth, h = innerHeight, short = Math.max(2, Math.round(8 * Math.min(w, h) / Math.max(w, h))); return w >= h ? {columns: 8, rows: short} : {columns: short, rows: 8}; }));` : ''}
  const cdp = await page.context().newCDPSession(page);
  try {
    ${DEVICE_FACTOR}
    ${fit ? `const scale = Math.floor(Math.min(${MAX_SCALE}, ${fit.width ?? 'view.vw'} / view.vw, ${fit.limits.maxSide} / Math.max(view.vw, view.vh)${fit.limits.maxPixels ? `, Math.sqrt(${fit.limits.maxPixels} / (view.vw * view.vh))` : ''}) * 1e4) / 1e4;
    const shot = scale === 1 && deviceFactor === 1 ? {} : {clip: {x: view.sx, y: view.sy, width: view.vw, height: view.vh, scale: scale / deviceFactor}};
    ${captureWithin(', ...shot', fit.limits.imageBytes)}
    return {view, surfaces, image: data, scale, mime, deviceFactor};` : `const shot = deviceFactor === 1 ? {} : {clip: {x: view.sx, y: view.sy, width: view.vw, height: view.vh, scale: 1 / deviceFactor}};
    const {data} = await cdp.send('Page.captureScreenshot', {format: 'png', ...shot});
    return {view, surfaces, image: data, deviceFactor};`}
  } finally {
    await cdp.detach();
    await page.evaluate(() => document.getElementById('__opencode_marks__')?.remove());
  }
}`;
}

export const FULL_PAGE_MAX = 20000;

/** Scroll through the page once like a reader (lazy content loads), back to where it was. */
export const SCROLL_THROUGH = `async (page) => page.evaluate(async () => {
  const start = [scrollX, scrollY], vh = innerHeight, H = () => document.documentElement.scrollHeight, sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let y = 0, i = 0; i < 100 && y < Math.min(H(), ${FULL_PAGE_MAX}) - vh; i++) { y += Math.round(vh * 0.8); scrollTo(start[0], y); await sleep(250); }
  const pending = () => [...document.images].filter((im) => (im.getAttribute('src') && !im.complete) || (!im.getAttribute('src') && (im.dataset.src || im.dataset.lazySrc))).length;
  for (const until = Date.now() + 4000; pending() && Date.now() < until;) await sleep(100);
  scrollTo(start[0], start[1]); await sleep(100);
  return {pending: pending()};
})`;

/** Scroll the viewport top to page y (a JSON number literal, never model text as code) and wait until scrollY
 * settles: scroll snapping or layout shifts can move it for a few frames. Each wait is two animation frames, or a
 * short timer where frames do not run (a hidden tab), so it cannot hang. */
export function scrollToCode(pageY) {
  return `async (page) => page.evaluate(async (y) => {
  scrollTo({left: scrollX, top: y, behavior: 'instant'});
  const frame = () => new Promise((r) => { requestAnimationFrame(() => requestAnimationFrame(r)); setTimeout(r, 50); });
  for (let i = 0, last = -1; i < 20 && scrollY !== last; i++) { last = scrollY; await frame(); }
  return scrollY;
}, ${JSON.stringify(pageY)})`;
}

/** The whole document as one image: columns of the page top to bottom, each labelled with its document y-range,
 * refs of images and interactive elements drawn at their places. */
export function fullPageCode(marks, fit) {
  return `async (page) => {
  const marks = ${JSON.stringify(marks)};
  const view = await page.evaluate(() => ({sx: scrollX, sy: scrollY, vw: innerWidth, vh: innerHeight, docW: document.documentElement.scrollWidth, docH: document.documentElement.scrollHeight, href: location.href, dpr: devicePixelRatio}));
  const W = view.docW, Hc = Math.min(view.docH, ${FULL_PAGE_MAX}), gap = ${SHEET_GAP}, band = ${SHEET_BAND};
  const cols = Math.max(1, Math.min(6, Math.ceil(Math.sqrt(Hc / (W * 1.5)))));
  ${fit ? `const seg = Math.ceil(Hc / cols);
  // The width alone leaves a tall sheet past the model's side or pixels; every limit bounds the one scale.
  let scale = Math.min(1, (${fit.width} - (cols - 1) * gap) / (cols * W), (${fit.limits.maxSide} - band) / seg);
  ${fit.limits.maxPixels ? `while (scale > 0.01 && (cols * Math.round(W * scale) + (cols - 1) * gap) * (band + Math.round(seg * scale)) > ${fit.limits.maxPixels}) scale *= 0.99;` : ''}
  scale = Math.floor(scale * 1e4) / 1e4;` : `const scale = Math.min(1, (${MAX_SHEET} - (cols - 1) * gap) / (cols * W)), seg = Math.ceil(Hc / cols);`}
  const images = await page.evaluate(() => [...document.images].map((im) => { const r = im.getBoundingClientRect();
    return {alt: im.alt.slice(0, 80), x: r.x + scrollX, y: r.y + scrollY, width: r.width, height: r.height, loaded: im.complete && im.naturalWidth > 0}; }).filter((i) => i.width > 4 && i.height > 4));
  await page.evaluate(({marks, sx, sy}) => {
    const layer = document.createElement('div'); layer.id = '__opencode_marks__'; layer.setAttribute('aria-hidden', 'true');
    layer.style.cssText = 'position:absolute;left:0;top:0;width:0;height:0;pointer-events:none;z-index:2147483647';
    marks.forEach((m, i) => {
      const hue = (i * 47) % 360, b = document.createElement('div'), x = m.box.x + sx, y = m.box.y + sy;
      b.style.cssText = 'position:absolute;box-sizing:border-box;border:3px solid hsl(' + hue + ',90%,45%);left:' + x + 'px;top:' + y + 'px;width:' + m.box.width + 'px;height:' + m.box.height + 'px';
      const t = document.createElement('div'); t.textContent = m.ref;
      t.style.cssText = 'position:absolute;font:bold 18px/20px monospace;color:#fff;padding:0 4px;background:hsl(' + hue + ',90%,32%);left:' + Math.max(0, x) + 'px;top:' + Math.max(0, y - 20) + 'px';
      layer.append(b, t);
    });
    document.body.append(layer);
  }, {marks, sx: view.sx, sy: view.sy});
  const cdp = await page.context().newCDPSession(page);
  let data, deviceFactor = 1;
  try {
    ${DEVICE_FACTOR.replace('const deviceFactor = ', 'deviceFactor = ')}
    ({data} = await cdp.send('Page.captureScreenshot', {format: 'png', captureBeyondViewport: true, clip: {x: 0, y: 0, width: W, height: Hc, scale: scale / deviceFactor}}));
  }
  finally { await cdp.detach(); await page.evaluate(() => document.getElementById('__opencode_marks__')?.remove()); }
  const sheet = await page.evaluate(async ({data, cols, scale, seg, Hc, W, gap, band}) => {
    const img = new Image(); img.src = 'data:image/png;base64,' + data; await img.decode();
    const colW = Math.round(W * scale), segS = Math.round(seg * scale), shownH = Math.round(Hc * scale);
    // Columns are cut from the capture by its own pixels per page px, so a capture at another density still lands right.
    const rx = img.width / W, ry = img.height / Hc;
    const c = document.createElement('canvas'); c.width = cols * colW + (cols - 1) * gap; c.height = band + segS;
    const g = c.getContext('2d'); g.fillStyle = '#222'; g.fillRect(0, 0, c.width, c.height); g.imageSmoothingQuality = 'high';
    for (let k = 0; k < cols; k++) {
      const x = k * (colW + gap), from = Math.round(k * segS), h = Math.min(segS, shownH - from);
      if (h <= 0) break;
      g.drawImage(img, 0, from / scale * ry, W * rx, h / scale * ry, x, band, colW, h);
      g.fillStyle = '#fff'; g.font = '14px sans-serif'; g.fillText('page y ' + (k * seg) + '–' + Math.min((k + 1) * seg, Hc), x + 6, 15);
    }
    ${fit ? `let url = c.toDataURL('image/png');
    if (url.length > ${Math.ceil(fit.limits.imageBytes * 4 / 3)}) for (const quality of [0.85, 0.7, 0.55, 0.4]) { url = c.toDataURL('image/jpeg', quality); if (url.length <= ${Math.ceil(fit.limits.imageBytes * 4 / 3)}) break; }
    return url;` : `return c.toDataURL('image/png').split(',')[1];`}
  }, {data, cols, scale, seg, Hc, W, gap, band});
  ${fit ? `return {view, images, cols, scale, seg, Hc, image: sheet.split(',')[1], mime: sheet.slice(5, sheet.indexOf(';'))};` : `return {view, images, cols, scale, seg, Hc, image: sheet};`}
}`;
}

export function sheetPointToPage(sheet, u, v) {
  if(!Number.isFinite(u)||!Number.isFinite(v)||u<0||v<sheet.band_height||u>=sheet.width||v>=sheet.height)return null;
  const column=Math.floor(u/sheet.column_stride),localX=u-column*sheet.column_stride;
  if(column>=sheet.columns||localX>=sheet.column_width)return null;
  const x=localX/sheet.scale,y=column*sheet.segment_height+(v-sheet.band_height)/sheet.scale;
  return x<sheet.page_width&&y<sheet.shown_height?{x,y,column}:null;
}

/** `sized`: {limits, sheetWidth?: {requested, applied}} when the sheet was fitted to a model or asked for. */
/** The page's place in one picture: viewport, scroll and what names the page. `href` and `dpr` are for the views only. */
const placeOf = (view) => ({viewport: {width: view.vw, height: view.vh, ...(Number.isFinite(view.dpr) ? {device_pixel_ratio: view.dpr} : {})}, scroll: {x: view.sx, y: view.sy}});
const shownPlace = ({href: _href, dpr: _dpr, ...view}) => view;

export function fullPageResult({marks, view: seen, images, cols, scale, seg, Hc, image, mime = 'image/png'}, pending, click = {direct: false, path: 'tools["local-browser"].browser_click'}, sized) {
  const view = shownPlace(seen);
  const r = (n) => Math.round(n), doc = (m) => [m.box.x + view.sx, m.box.y + view.sy];
  const columnWidth=Math.round(view.docW*scale);
  const sheet={width:cols*columnWidth+(cols-1)*SHEET_GAP,height:SHEET_BAND+Math.round(seg*scale),columns:cols,column_width:columnWidth,column_stride:columnWidth+SHEET_GAP,gap:SHEET_GAP,band_height:SHEET_BAND,scale,segment_height:seg,page_width:view.docW,shown_height:Hc};
  const report = sized ? sheetReport({width: sheet.width, height: sheet.height, of: `a ${view.docW}×${Hc} CSS px page${mime === 'image/jpeg' ? ', as JPEG' : ''}`, shrunk: scale < 1, sized}) : null;
  const lines = [
    `The whole page (${view.docW}×${view.docH} CSS px${view.docH > Hc ? `; only the first ${Hc} px shown` : ''}) in ${cols} column${cols > 1 ? 's' : ''}, top to bottom, left to right, rendered at ${scale.toFixed(2)}×; each column's page y-range is in the strip above it. The page was scrolled through once (lazy content loads) and returned to y ${r(view.sy)}; the viewport shows y ${r(view.sy)}–${r(view.sy + view.vh)}.`,
    `Navigation overview; fine detail may be downsampled. Image point (u, v) in column k (from 0) → page ((u − k × ${sheet.column_stride}) / ${scale}, k × ${seg} + (v − ${SHEET_BAND}) / ${scale}); viewport (x,y) = page (x,y) − current scroll (${view.sx},${view.sy}). The top ${SHEET_BAND} px title strip and ${SHEET_GAP} px column gaps are not page content; use output.sheet for exact geometry. Request a source browser_zoom region/ref to judge fine detail.`,
    `${images.length} images (${images.filter((i) => !i.loaded).length} not loaded${pending ? `, ${pending} still loading` : ''}). Labelled refs: images and interactive elements, page coordinates. To see one closely use browser_zoom target "<ref>" (it scrolls it into view); to act: ${callText(click, '{target: "<ref>", element: "<what it is>"}')}.`,
    // Claimed only when it is true: nothing cut off by the height cap or the mark limit, nothing still loading.
    ...(view.docH <= Hc && !pending && marks.length < 150
      ? [`All ${images.length} images on the page are in this sheet; to see one at full size use browser_zoom target <ref>, or browser_look page_y <its y> for a full screen.`] : []),
    ...(report ? report.lines : []),
    ...marks.map((m) => { const [x, y] = doc(m); return `${m.ref} ${m.role}${m.name ? ` "${m.name}"` : ''} [${r(x)},${r(y)} ${r(m.box.width)}×${r(m.box.height)}]`; }),
  ];
  return {
    output: {page: {width: view.docW, height: view.docH, shown_height: Hc}, viewport: view, columns: cols, scale, column_height: seg, sheet, images, marks, ...(report ? report.output : {})},
    content: [{type: 'text', text: lines.join('\n')}, {type: 'file', uri: `data:${mime};base64,${image}`, mime, name: mime === 'image/jpeg' ? 'browser-full-page.jpg' : 'browser-full-page.png'}],
    metadata: {image_views: sheetViews(seen, {cols, scale, seg, Hc, image, mime, columnWidth, sheet})},
  };
}

/** One view per column of the sheet: column k shows page y k·seg to (k+1)·seg at `scale`. One picture holds them all, so Core,
 * from 5.18, credits each column at its own pixels; an earlier Core credits the first only. */
function sheetViews(view, {cols, scale, seg, Hc, image, mime, columnWidth, sheet}) {
  const bytes = Buffer.from(image, 'base64'), hash = sha256(bytes), segS = Math.round(seg * scale), shownH = Math.round(Hc * scale);
  const views = [];
  for (let k = 0; k < cols; k++) {
    const from = k * seg, height = Math.min(seg, Hc - from), outH = Math.min(segS, shownH - Math.round(k * segS));
    if (height <= 0 || outH <= 0) break;
    views.push(viewOf({kind: 'page_column', box: {x: 0, y: from, width: view.docW, height}, output: {width: columnWidth, height: outH}, format: mime === 'image/jpeg' ? 'jpeg' : 'png', sha256: hash,
      sheet_box: {x: k * sheet.column_stride, y: SHEET_BAND, width: columnWidth, height: outH}, overlays: ['marks', 'labels'], ...placeOf(view)}));
  }
  return pageViews(view, views, {picture: {...(headerSize(bytes) ?? {width: sheet.width, height: sheet.height}), sha256: hash}});
}

/** What a fitted picture reports: the view line, and the size asked for when one was. */
function sheetReport({width, height, of, shrunk, sized}) {
  const {limits, sheetWidth} = sized, room = (sheetWidth?.applied ?? limits.maxSide) < limits.maxSide;
  const view = viewLine({width, height, of, limits, more: shrunk ? `browser_zoom on a region${room ? `, or sheet_width up to ${limits.maxSide}` : ''}` : ''});
  const asked = sheetWidth ? {...sheetWidth, output: width} : null;
  return {lines: [view, ...(asked ? [`sheet_width: requested ${asked.requested}, applied ${asked.applied} (the model's limit is ${limits.maxSide}), output ${asked.output}.`] : [])], output: {view, ...(asked ? {sheet_width: asked} : {})}};
}

function textOf(response) {
  return typeof response?.output === 'string' ? response.output : (response?.content ?? []).filter((c) => c.type === 'text').map((c) => c.text).join('\n');
}

export function lookResult({marks, view: seen, surfaces, image, scale = 1, mime = 'image/png'}, click = {direct: false, path: 'tools["local-browser"].browser_click'}, sized, grid = false) {
  const view = shownPlace(seen);
  const cells = grid ? {...gridOf(view.vw, view.vh), note: gridNote(gridOf(view.vw, view.vh), 'browser_zoom region')} : null;
  const r = (n) => Math.round(n);
  const png = sized && mime === 'image/png' ? Buffer.from(image.slice(0, 44), 'base64') : null;
  const width = png?.length >= 24 ? png.readUInt32BE(16) : Math.round(view.vw * scale), height = png?.length >= 24 ? png.readUInt32BE(20) : Math.round(view.vh * scale);
  const report = sized ? sheetReport({width, height, of: `a ${view.vw}×${view.vh} CSS px viewport${mime === 'image/jpeg' ? ', as JPEG' : ''}`, shrunk: scale < 1, sized}) : null;
  const lines = [
    `Viewport ${view.vw}×${view.vh} CSS px, scrolled to (${r(view.sx)}, ${r(view.sy)}) of a ${view.docW}×${view.docH} page${view.sy + view.vh < view.docH - 2 ? `; ${r(view.docH - view.sy - view.vh)} px more below` : '; at the bottom'}${view.sy > 2 ? `, ${r(view.sy)} px above` : ''}.`,
    `${marks.filter((m) => m.kind === 'interactive').length} visible interactive elements are outlined and labelled with their ref in the image. Act on what you see by ref: ${callText(click, '{target: "<ref from the list below>", element: "<matching visible label>"}')} (browser_type and browser_hover take the same target); replace both placeholders with the chosen visible mark below, never a ref from an example or older capture. Refs are valid until the page changes. Boxes are viewport CSS pixels — the space browser_mouse_click_xy uses.`,
    ...marks.map((m) => `${m.ref} ${m.role}${m.name ? ` "${m.name}"` : ''} [${r(m.box.x)},${r(m.box.y)} ${r(m.box.width)}×${r(m.box.height)}]`),
    ...surfaces.map((s) => `${s.tag} surface at [${r(s.x)},${r(s.y)} ${r(s.width)}×${r(s.height)}]${s.intrinsic ? ` (intrinsic ${s.intrinsic[0]}×${s.intrinsic[1]})` : ''}: no refs inside — to click a point at surface coordinates (u, v) use viewport (${r(s.x)} + u × ${s.intrinsic && s.intrinsic[0] ? (s.width / s.intrinsic[0]).toFixed(3) : '1'}, ${r(s.y)} + v × ${s.intrinsic && s.intrinsic[1] ? (s.height / s.intrinsic[1]).toFixed(3) : '1'}); for a video use browser_watch.`),
    ...(report ? report.lines : []),
    ...(scale === 1 ? [] : [`Image point (u, v) → viewport (u / ${scale}, v / ${scale}) CSS pixels.`]),
    ...(cells ? [cells.note] : []),
  ];
  return {
    output: {viewport: view, marks, surfaces, ...(report ? {...report.output, ...(scale === 1 ? {} : {scale})} : {}), ...(cells ? {grid: cells} : {})},
    content: [{type: 'text', text: lines.join('\n')}, {type: 'file', uri: `data:${mime};base64,${image}`, mime, name: mime === 'image/jpeg' ? 'browser-look.jpg' : 'browser-look.png'}],
    metadata: {image_views: viewportViews(seen, {image, mime, overlays: ['marks', ...(cells ? ['grid'] : [])]})},
  };
}

/** A viewport look: the page box the viewport shows, at the picture's own size (device pixels when the browser was not asked to scale). */
function viewportViews(view, {image, mime, overlays}) {
  const bytes = Buffer.from(image, 'base64'), size = headerSize(bytes) ?? {width: Math.round(view.vw), height: Math.round(view.vh)};
  return pageViews(view, [viewOf({kind: 'viewport', box: {x: view.sx, y: view.sy, width: view.vw, height: view.vh}, output: size, format: mime === 'image/jpeg' ? 'jpeg' : 'png', sha256: sha256(bytes), overlays, ...placeOf(view)})]);
}

export function browserLookTool(native, schema, limitsFor = async () => FIXED_LIMITS) {
  const seen = createSeen();
  const withSeen = (result, host, request, image) => {
    const same = seen.note(host?.sessionID ?? '', request, image);
    if (same) result.content[0] = {...result.content[0], text: `${result.content[0].text}\n${same}`};
    return result;
  };
  return {
    name: 'browser_look',
    description: 'See the current browser page (local-browser or playwright) with every visible clickable/editable element outlined and labelled with the snapshot ref that acts on it: point at what you see, then act by ref with the browser click/type tools (the result shows exactly how to call them in this session). Also lists canvas/video surfaces with their viewport boxes and how to map coordinates inside them, and how much page lies above/below. full_page: true shows the whole page at once (columns), with images and controls labelled — browse a long page or feed in one look instead of scrolling screen by screen. page_y: scroll there and look in one call (instead of a mouse_wheel + look pair). One image per call; use browser_zoom for fine detail, browser_watch for video. The picture follows the current model\'s limit and the result states what it got; sheet_width asks for a larger or cheaper one up to that limit. grid:true labels cells over a viewport look, to aim browser_zoom by cell.',
    input: schema({
      full_page: {type: 'boolean', description: 'The whole page as one image (columns top to bottom), every image and control labelled with its ref, after scrolling through once so lazy content loads: browse a long page or feed in one look, then zoom into what interests you'},
      page_y: {type: 'number', minimum: 0, description: 'Scroll the viewport top to this page y first, then look: one call per screen when reading a long page (not with full_page). The page stays scrolled there.'},
      grid: {type: 'boolean', description: 'Draw labelled cells over the viewport look, to aim browser_zoom by region {cell,label} instead of by pixels. Not with full_page, whose columns have no one grid.'},
      sheet_width: {type: 'integer', minimum: MIN_SHEET_WIDTH, description: 'Width in pixels of the picture, the full_page sheet or the viewport look, for a larger or cheaper one. Default: as wide as the page and the current model allow. Clamped to the model\'s limit; the result reports requested and applied.'},
      server: {type: 'string', description: 'Browser MCP server name; default local-browser'},
    }),
    async execute(input, host) {
      const server = input.server ?? 'local-browser';
      if (input.page_y !== undefined && !(typeof input.page_y === 'number' && Number.isFinite(input.page_y) && input.page_y >= 0))
        throw new VisualError('INVALID_INPUT', 'page_y must be a number of CSS px from the top of the page, 0 or more', 'recoverable');
      if (input.page_y !== undefined && input.full_page)
        throw new VisualError('INVALID_INPUT', 'page_y and full_page do not combine: full_page already shows the whole page; use page_y for one screen at that height', 'recoverable');
      if (input.grid && input.full_page)
        throw new VisualError('INVALID_INPUT', 'grid and full_page do not combine: a sheet of columns has no one grid; use grid with page_y on the screen you want', 'recoverable');
      const limits = await limitsFor(host);
      const applied = input.sheet_width === undefined ? undefined : clampedRequest('sheet_width', input.sheet_width, limits.maxSide, MIN_SHEET_WIDTH);
      const sized = limits.profiled || applied !== undefined ? {limits, ...(applied === undefined ? {} : {sheetWidth: {requested: input.sheet_width, applied}})} : undefined;
      if (input.full_page) {
        const run = await native(`${server}_browser_run_code_unsafe`);
        const pass = textOf(await run.execute({code: SCROLL_THROUGH}, host));
        const pending = JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(pass)?.[1] ?? '{}')?.pending ?? 0;
        const snapshot = await (await native(`${server}_browser_snapshot`)).execute({boxes: true}, host);
        const rows = parseBoxedSnapshot(textOf(snapshot), {width: 0, height: 0}, {all: true});
        const marks = [...rows.filter((m) => m.kind === 'image'), ...rows.filter((m) => m.kind === 'interactive')].slice(0, 150);
        const shotText = textOf(await run.execute({code: fullPageCode(marks, sized ? {width: applied ?? limits.maxSide, limits} : undefined)}, host));
        const failure = /### Error\n([\s\S]*?)(?:\n###|$)/.exec(shotText)?.[1];
        if (failure) throw new VisualError('LOOK_FAILED', `The browser could not capture the page: ${failure.split('\n')[0].slice(0, 300)}`, 'recoverable');
        const value = JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(shotText)?.[1] ?? 'null');
        if (!value?.image) throw new VisualError('LOOK_FAILED', 'The browser returned no capture', 'recoverable');
        return withSeen(fullPageResult({marks, ...value}, pending, await callForm(native, server, 'browser_click'), sized), host, {server, full_page: true, sheet_width: input.sheet_width}, value.image);
      }
      const run = await native(`${server}_browser_run_code_unsafe`);
      if (input.page_y !== undefined) {
        // Before the snapshot, so the marked refs and boxes are those of the screen at page_y.
        const failure = /### Error\n([\s\S]*?)(?:\n###|$)/.exec(textOf(await run.execute({code: scrollToCode(input.page_y)}, host)))?.[1];
        if (failure) throw new VisualError('LOOK_FAILED', `The browser could not scroll to page y ${input.page_y}: ${failure.split('\n')[0].slice(0, 300)}`, 'recoverable');
      }
      const snapshot = await (await native(`${server}_browser_snapshot`)).execute({boxes: true}, host);
      const sizeText = textOf(await run.execute({code: 'async (page) => page.evaluate(() => [innerWidth, innerHeight])'}, host));
      const size = JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(sizeText)?.[1] ?? '[1280,800]');
      const marks = parseBoxedSnapshot(textOf(snapshot), {width: size[0], height: size[1]}).slice(0, MAX_MARKS);
      const shotText = textOf(await run.execute({code: markCode(marks.filter((m) => m.kind === 'interactive'), sized ? {width: applied, limits} : undefined, input.grid === true)}, host));
      const failure = /### Error\n([\s\S]*?)(?:\n###|$)/.exec(shotText)?.[1];
      if (failure) throw new VisualError('LOOK_FAILED', `The browser could not capture the page: ${failure.split('\n')[0].slice(0, 300)}`, 'recoverable');
      const value = JSON.parse(/### Result\n([\s\S]*?)(?:\n###|$)/.exec(shotText)?.[1] ?? 'null');
      if (!value?.image) throw new VisualError('LOOK_FAILED', 'The browser returned no capture', 'recoverable');
      return withSeen(lookResult({marks, ...value}, await callForm(native, server, 'browser_click'), sized, input.grid === true), host, {server, page_y: input.page_y, sheet_width: input.sheet_width, grid: input.grid}, value.image);
    },
  };
}
