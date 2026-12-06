// @bun
// tui.ts
import { Plugin } from "@opencode/plugin/tui";
import { onCleanup, onMount } from "solid-js";

// src/diagnostics.ts
import { appendFileSync } from "fs";
function diagnostic(event, data = {}) {
  const destination = process.env.OPENCODE_SPLASH_DIAGNOSTICS;
  if (!destination)
    return;
  try {
    appendFileSync(destination, JSON.stringify({ time: Date.now(), event, data }) + `
`);
  } catch {}
}

// src/mark-view.ts
import { Renderable, RGBA } from "@opentui/core";

// src/color.ts
var LINEAR = new Float32Array(256);
for (let i = 0;i < 256; i++) {
  const c = i / 255;
  LINEAR[i] = c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
}
var STEPS = 8192;
var SRGB = new Uint8Array(STEPS + 1);
for (let i = 0;i <= STEPS; i++) {
  const l = i / STEPS;
  const c = l <= 0.0031308 ? l * 12.92 : 1.055 * l ** (1 / 2.4) - 0.055;
  SRGB[i] = Math.round(Math.max(0, Math.min(1, c)) * 255);
}
var clamp = (value, low = 0, high = 1) => Math.max(low, Math.min(high, value));
var toLinear = (byte) => LINEAR[byte & 255];
var toByte = (light) => SRGB[Math.round(clamp(light) * STEPS)];
function hex(value) {
  const n = parseInt(value.slice(1), 16);
  return [toLinear(n >> 16 & 255), toLinear(n >> 8 & 255), toLinear(n & 255)];
}
function fromBytes(r, g, b) {
  return [toLinear(r), toLinear(g), toLinear(b)];
}
function mix(a, b, t) {
  return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];
}
var luminance = (c) => c[0] * 0.2126 + c[1] * 0.7152 + c[2] * 0.0722;
var smooth = (t) => {
  t = clamp(t);
  return t * t * t * (t * (t * 6 - 15) + 10);
};
var outExpo = (t) => t <= 0 ? 0 : t >= 1 ? 1 : 1 - 2 ** (-10 * t);
var outCubic = (t) => 1 - (1 - clamp(t)) ** 3;
var inOutCubic = (t) => {
  t = clamp(t);
  return t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2;
};
var span = (t, start, end) => clamp((t - start) / (end - start));

// src/canvas.ts
class Canvas {
  cols;
  rows;
  width;
  height;
  r;
  g;
  b;
  a;
  solid;
  coverage;
  overlay;
  overlayColor;
  overlayWeight;
  overlayYields;
  base;
  constructor(cols, rows, base) {
    this.cols = cols;
    this.rows = rows;
    this.width = cols;
    this.height = rows * 2;
    const size = this.width * this.height;
    this.r = new Float32Array(size);
    this.g = new Float32Array(size);
    this.b = new Float32Array(size);
    this.a = new Float32Array(size);
    this.solid = new Float32Array(size);
    this.coverage = new Float32Array(size * 4);
    this.overlay = new Array(cols * rows);
    this.overlayColor = new Float32Array(cols * rows * 3);
    this.overlayWeight = new Float32Array(cols * rows);
    this.overlayYields = new Uint8Array(cols * rows);
    this.base = base;
    this.clear();
  }
  clear(base = this.base) {
    this.base = base;
    this.r.fill(base[0]);
    this.g.fill(base[1]);
    this.b.fill(base[2]);
    this.a.fill(0);
    this.solid.fill(0);
    this.overlay.fill(undefined);
    this.overlayWeight.fill(0);
  }
  add(x, y, c, amount) {
    if (amount <= 0 || x < 0 || y < 0 || x >= this.width || y >= this.height)
      return;
    const i = y * this.width + x;
    this.r[i] += c[0] * amount;
    this.g[i] += c[1] * amount;
    this.b[i] += c[2] * amount;
    this.a[i] = Math.min(1, this.a[i] + amount);
  }
  over(x, y, c, alpha, solid = false) {
    if (alpha <= 0 || x < 0 || y < 0 || x >= this.width || y >= this.height)
      return;
    const i = y * this.width + x;
    const k = Math.min(1, alpha);
    this.r[i] += (c[0] - this.r[i]) * k;
    this.g[i] += (c[1] - this.g[i]) * k;
    this.b[i] += (c[2] - this.b[i]) * k;
    this.a[i] = Math.min(1, this.a[i] + k);
    if (solid)
      this.solid[i] = Math.min(1, this.solid[i] + k);
  }
  glyph(x, y, char, c, weight, yields = false) {
    if (x < 0 || y < 0 || x >= this.cols || y >= this.rows || weight <= 0.004)
      return;
    const cell = y * this.cols + x;
    if (weight <= this.overlayWeight[cell])
      return;
    this.overlay[cell] = char;
    this.overlayWeight[cell] = weight;
    this.overlayYields[cell] = yields ? 1 : 0;
    this.overlayColor[cell * 3] = c[0];
    this.overlayColor[cell * 3 + 1] = c[1];
    this.overlayColor[cell * 3 + 2] = c[2];
  }
  hairline(x0, x1, y, light, yields = false) {
    const row = Math.floor(y);
    if (row < 0 || row >= this.rows)
      return;
    const within = y - row;
    const char = within < 0.3 ? "\u2594" : within > 0.7 ? "\u2581" : "\u2501";
    const start = Math.max(0, Math.floor(x0));
    const end = Math.min(this.cols, Math.ceil(x1));
    for (let x = start;x < end; x++) {
      const [c, weight] = light(x);
      const cover = Math.min(1, x + 1 - x0, x1 - x);
      this.glyph(x, row, char, c, weight * Math.max(0, cover), yields);
    }
  }
  encode(opaque, visit) {
    const { cols, rows, width } = this;
    for (let y = 0;y < rows; y++)
      for (let x = 0;x < cols; x++) {
        const t = 2 * y * width + x;
        const b = t + width;
        const cell = y * cols + x;
        let glyph = this.overlay[cell];
        if (glyph && this.overlayYields[cell] && (this.solid[t] > 0.5 || this.solid[b] > 0.5))
          glyph = undefined;
        if (!opaque && !glyph && this.a[t] <= 0.002 && this.a[b] <= 0.002)
          continue;
        if (glyph) {
          const br = (this.r[t] + this.r[b]) / 2;
          const bg = (this.g[t] + this.g[b]) / 2;
          const bb = (this.b[t] + this.b[b]) / 2;
          const w = Math.min(1, this.overlayWeight[cell]);
          visit(x, y, {
            char: glyph,
            fg: toByte(br + (this.overlayColor[cell * 3] - br) * w) << 16 | toByte(bg + (this.overlayColor[cell * 3 + 1] - bg) * w) << 8 | toByte(bb + (this.overlayColor[cell * 3 + 2] - bb) * w),
            bg: toByte(br) << 16 | toByte(bg) << 8 | toByte(bb)
          });
          continue;
        }
        const top = toByte(this.r[t]) << 16 | toByte(this.g[t]) << 8 | toByte(this.b[t]);
        const bottom = toByte(this.r[b]) << 16 | toByte(this.g[b]) << 8 | toByte(this.b[b]);
        if (top === bottom)
          visit(x, y, { char: " ", fg: top, bg: top });
        else
          visit(x, y, { char: "\u2580", fg: top, bg: bottom });
      }
  }
}

// src/palette.ts
function palette(background) {
  const dark = luminance(background) < 0.18;
  if (dark)
    return {
      dark,
      background,
      ink: [
        [hex("#a7b0bd"), hex("#5c6470")],
        [hex("#ffffff"), hex("#b3c0cf")]
      ],
      well: [mix(background, hex("#232a33"), 1), mix(background, hex("#2b3747"), 1)],
      accent: hex("#79c6ff"),
      deep: hex("#1b4f86"),
      hot: hex("#e9f7ff")
    };
  return {
    dark,
    background,
    ink: [
      [hex("#8d97a5"), hex("#626c7a")],
      [hex("#1a212c"), hex("#3a4657")]
    ],
    well: [hex("#e2e6eb"), hex("#ccd4de")],
    accent: hex("#1f72c4"),
    deep: hex("#8fb8e6"),
    hot: hex("#0b3d73")
  };
}

// src/wordmark.ts
var OPEN = ["                   ", "\u2588\u2580\u2580\u2588 \u2588\u2580\u2580\u2588 \u2588\u2580\u2580\u2588 \u2588\u2580\u2580\u2584", "\u2588__\u2588 \u2588__\u2588 \u2588^^^ \u2588__\u2588", "\u2580\u2580\u2580\u2580 \u2588\u2580\u2580\u2580 \u2580\u2580\u2580\u2580 \u2580~~\u2580"];
var CODE = ["             \u2584     ", "\u2588\u2580\u2580\u2580 \u2588\u2580\u2580\u2588 \u2588\u2580\u2580\u2588 \u2588\u2580\u2580\u2588", "\u2588___ \u2588__\u2588 \u2588__\u2588 \u2588^^^", "\u2580\u2580\u2580\u2580 \u2580\u2580\u2580\u2580 \u2580\u2580\u2580\u2580 \u2580\u2580\u2580\u2580"];
var EMPTY = 0;
var INK = 1;
var WELL = 2;
var HALVES = {
  " ": [EMPTY, EMPTY],
  "\u2588": [INK, INK],
  "\u2580": [INK, EMPTY],
  "\u2584": [EMPTY, INK],
  _: [WELL, WELL],
  "^": [INK, WELL],
  "~": [WELL, EMPTY],
  ",": [EMPTY, WELL]
};
function decode(parts, gap) {
  const rows = parts[0].length;
  const widths = parts.map((part) => Array.from(part[0]).length);
  const width = widths.reduce((sum, w) => sum + w, 0) + gap * (parts.length - 1);
  const height = rows * 2;
  const kind = new Uint8Array(width * height);
  const word = new Uint8Array(width * height);
  const letter = new Uint8Array(width * height).fill(255);
  let offset = 0;
  parts.forEach((part, index) => {
    part.forEach((line, row) => {
      Array.from(line).forEach((char, column) => {
        const halves = HALVES[char];
        if (!halves)
          throw new Error(`unknown wordmark glyph ${JSON.stringify(char)}`);
        for (let half = 0;half < 2; half++) {
          const i = (row * 2 + half) * width + offset + column;
          kind[i] = halves[half];
          word[i] = index;
          if (column % 5 < 4)
            letter[i] = index * 4 + Math.floor(column / 5);
        }
      });
    });
    offset += widths[index] + gap;
  });
  return { width, height, kind, word, letter, xheight: [[2, 6], [2, 6]] };
}
var wide = decode([OPEN, CODE], 1);
var stacked = (() => {
  const top = decode([OPEN], 0);
  const bottom = decode([CODE], 0);
  const width = top.width;
  const height = top.height - 2 + bottom.height;
  const kind = new Uint8Array(width * height);
  const word = new Uint8Array(width * height);
  const letter = new Uint8Array(width * height).fill(255);
  const copy = (source, from, to, rows, index) => {
    for (let y = 0;y < rows; y++)
      for (let x = 0;x < width; x++) {
        const s = (from + y) * width + x;
        const d = (to + y) * width + x;
        kind[d] = source.kind[s];
        word[d] = index;
        letter[d] = source.letter[s] === 255 ? 255 : source.letter[s] + index * 4;
      }
  };
  copy(top, 2, 0, top.height - 2, 0);
  copy(bottom, 0, top.height - 2, bottom.height, 1);
  const shift = top.height - 2;
  return {
    width,
    height,
    kind,
    word,
    letter,
    xheight: [
      [0, 4],
      [shift + 2, shift + 6]
    ]
  };
})();
function inkRows(bitmap) {
  let top = bitmap.height;
  let bottom = -1;
  for (let y = 0;y < bitmap.height; y++)
    for (let x = 0;x < bitmap.width; x++)
      if (bitmap.kind[y * bitmap.width + x] !== EMPTY) {
        top = Math.min(top, y);
        bottom = Math.max(bottom, y);
      }
  return { top, bottom };
}

// src/mark.ts
function restColor(palette, word, kind, v) {
  if (kind === WELL)
    return palette.well[word];
  const [top, bottom] = palette.ink[word];
  return mix(top, bottom, Math.max(0, Math.min(1, v)));
}
function rasterize(canvas, bitmap, place, light) {
  const { width, height } = canvas;
  const s = place.scale;
  const x0 = Math.max(0, Math.floor(place.x));
  const y0 = Math.max(0, Math.floor(place.y));
  const x1 = Math.min(width, Math.ceil(place.x + bitmap.width * s));
  const y1 = Math.min(height, Math.ceil(place.y + bitmap.height * s));
  if (x1 <= x0 || y1 <= y0)
    return;
  const cov = canvas.coverage;
  for (let y = y0;y < y1; y++)
    cov.fill(0, (y * width + x0) * 4, (y * width + x1) * 4);
  for (let j = 0;j < bitmap.height; j++)
    for (let i = 0;i < bitmap.width; i++) {
      const k = bitmap.kind[j * bitmap.width + i];
      if (!k)
        continue;
      const channel = bitmap.word[j * bitmap.width + i] * 2 + (k === WELL ? 1 : 0);
      const left = place.x + i * s;
      const right = left + s;
      const top = place.y + j * s;
      const bottom = top + s;
      for (let y = Math.max(y0, Math.floor(top));y < Math.min(y1, Math.ceil(bottom)); y++) {
        const h = Math.min(y + 1, bottom) - Math.max(y, top);
        if (h <= 0)
          continue;
        for (let x = Math.max(x0, Math.floor(left));x < Math.min(x1, Math.ceil(right)); x++) {
          const w = Math.min(x + 1, right) - Math.max(x, left);
          if (w > 0)
            cov[(y * width + x) * 4 + channel] += w * h;
        }
      }
    }
  const span = bitmap.xheight.map(([top, bottom]) => [place.y + top * s, (bottom + 1 - top) * s]);
  for (let y = y0;y < y1; y++) {
    for (let x = x0;x < x1; x++) {
      const base = (y * width + x) * 4;
      let total = 0;
      let r = 0;
      let g = 0;
      let b = 0;
      for (let channel = 0;channel < 4; channel++) {
        const c = cov[base + channel];
        if (c <= 0.0005)
          continue;
        const word = channel >> 1;
        const result = light({
          word,
          kind: channel & 1 ? WELL : INK,
          v: (y + 0.5 - span[word][0]) / span[word][1],
          x: x + 0.5,
          y: y + 0.5
        });
        if (!result)
          continue;
        const alpha = c * result[1];
        r += result[0][0] * alpha;
        g += result[0][1] * alpha;
        b += result[0][2] * alpha;
        total += alpha;
      }
      if (total <= 0.0005)
        continue;
      const k = Math.min(1, total);
      canvas.over(x, y, [r / total, g / total, b / total], k, true);
    }
  }
}

// src/reveal.ts
function frameOf(bitmap, place) {
  const s = place.scale;
  const ink = inkRows(bitmap);
  const boxTop = place.y + ink.top * s;
  const boxBottom = place.y + (ink.bottom + 1) * s;
  const margin = s >= 2 ? 1 : 0.5;
  const top = Math.ceil(boxTop / 2 - margin - 0.5) + 0.5;
  const bottom = Math.floor(boxBottom / 2 + margin - 0.5) + 0.5;
  const left = place.x;
  const right = place.x + bitmap.width * s;
  return {
    bitmap,
    place,
    center: (left + right) / 2,
    half: (right - left) / 2 + 1.5 * s,
    axis: (top + bottom) / 2,
    top,
    bottom,
    boxTop,
    boxBottom,
    left,
    right
  };
}
function glow(canvas, palette, x, y, c, amount) {
  if (palette.dark)
    canvas.add(x, y, c, amount);
  else
    canvas.over(x, y, c, amount * 0.55);
}
function along(palette, lines) {
  return (x) => {
    const u = lines.half > 0 ? Math.abs(x + 0.5 - lines.center) / lines.half : 1;
    return [mix(palette.hot, palette.accent, smooth(u * 1.2)), lines.alpha * (1 - smooth((u - 0.72) / 0.28))];
  };
}
function lineGlow(canvas, palette, lines, y) {
  const strength = lines.alpha * (1 + lines.flare);
  if (strength <= 0 || lines.half <= 0)
    return;
  const k = Math.max(0, Math.min(1, lines.scale - 1));
  const core = 0.07 + 0.05 * k;
  const coreWidth = 0.32 + 0.38 * k;
  const halo = 0.008 + 0.018 * k;
  const haloWidth = 1.2 + 2.8 * k;
  const reach = lines.scale >= 2 ? 3 : 2;
  const py = y * 2;
  const x0 = Math.max(0, Math.floor(lines.center - lines.half));
  const x1 = Math.min(canvas.width, Math.ceil(lines.center + lines.half));
  for (let x = x0;x < x1; x++) {
    const u = Math.abs(x + 0.5 - lines.center) / lines.half;
    const w = strength * (1 - smooth((u - 0.5) / 0.5));
    if (w <= 0)
      continue;
    for (let dy = -reach;dy <= reach; dy++) {
      const yy = Math.floor(py) + dy;
      const d = yy + 0.5 - py;
      glow(canvas, palette, x, yy, palette.accent, w * (Math.exp(-(d * d) / coreWidth) * core + Math.exp(-(d * d) / haloWidth) * halo));
    }
  }
}
function drawLines(canvas, palette, lines) {
  if (lines.alpha <= 0 || lines.half <= 0.02)
    return;
  const positions = lines.bottom - lines.top < 0.06 ? [lines.top] : [lines.top, lines.bottom];
  for (const y of positions) {
    lineGlow(canvas, palette, lines, y);
    canvas.hairline(lines.center - lines.half, lines.center + lines.half, y, along(palette, lines), lines.resting);
  }
}
function drawExposed(canvas, palette, frame, exposure) {
  if (exposure.alpha <= 0 || exposure.bottom - exposure.top <= -0.5)
    return;
  const s = frame.place.scale;
  const band = 0.9 * s + 0.6;
  const slant = 1.7;
  const reach = (frame.boxBottom - frame.boxTop) * slant * 0.5 + band * 4;
  const sweep = exposure.glint === undefined ? undefined : frame.left - reach + (frame.right - frame.left + reach * 2) * exposure.glint;
  const mid = (frame.boxTop + frame.boxBottom) / 2;
  const warm = mix(palette.accent, palette.hot, 0.45);
  rasterize(canvas, frame.bitmap, frame.place, (surface) => {
    const y = surface.y / 2;
    const inside = Math.min(y - exposure.top, exposure.bottom - y);
    if (inside <= 0)
      return;
    const alpha = smooth(inside / 0.35) * exposure.alpha;
    let color = restColor(palette, surface.word, surface.kind, surface.v);
    const well = surface.kind === WELL;
    if (exposure.heat > 0) {
      const heat = Math.exp(-Math.max(0, inside) / (s >= 2 ? 0.45 + 0.2 * s : 0.4)) * exposure.heat;
      if (heat > 0.002) {
        color = mix(color, well ? mix(palette.well[surface.word], palette.accent, 0.4) : warm, Math.min(1, heat * 1.15));
        if (!well)
          color = mix(color, palette.hot, heat * heat);
      }
    }
    if (sweep !== undefined) {
      const u = (surface.x + (surface.y - mid) * slant - sweep) / band;
      const g = Math.exp(-(u * u)) * 0.85 + Math.exp(-(u * u) / 9) * 0.22;
      if (g > 0.002)
        color = well ? mix(color, palette.accent, g * 0.35) : mix(color, palette.hot, Math.min(1, g));
    }
    return [color, alpha];
  });
}
function drawRest(canvas, palette, frame) {
  rasterize(canvas, frame.bitmap, frame.place, (surface) => [
    restColor(palette, surface.word, surface.kind, surface.v),
    1
  ]);
}
var HOME_TIMING = {
  draw: [0, 300],
  open: [250, 590],
  cool: [560, 900],
  glint: [520, 1000],
  retract: [760, 1040],
  end: 1040
};
function drawHomeReveal(canvas, palette, frame, t) {
  const T = HOME_TIMING;
  if (t >= T.end) {
    drawRest(canvas, palette, frame);
    return true;
  }
  const open = inOutCubic(span(t, T.open[0], T.open[1]));
  const top = frame.axis - (frame.axis - frame.top) * open;
  const bottom = frame.axis + (frame.bottom - frame.axis) * open;
  const glint = span(t, T.glint[0], T.glint[1]);
  drawExposed(canvas, palette, frame, {
    top,
    bottom,
    heat: 1 - smooth(span(t, T.cool[0], T.cool[1])),
    glint: glint > 0 && glint < 1 ? glint : undefined,
    alpha: 1
  });
  const r = span(t, T.retract[0], T.retract[1]);
  drawLines(canvas, palette, {
    center: frame.center,
    half: frame.half * outExpo(span(t, T.draw[0], T.draw[1])) * (1 - outCubic(r)),
    top,
    bottom,
    alpha: 1 - smooth(r),
    flare: 0.6 * Math.exp(-((t / 150) ** 2)),
    resting: open >= 0.999,
    scale: frame.place.scale
  });
  return false;
}

// src/shared.ts
var KEY = Symbol.for("opencode.brand.shared");
function shared() {
  const scope = globalThis;
  const state = scope[KEY] ??= { splash: "undecided", elapsed: 0, marks: new Set, openings: new Set, disposedAt: -Infinity };
  state.openings ??= new Set;
  return state;
}

// src/mark-view.ts
function variantFor(cols, rows) {
  if (rows < 12)
    return { kind: "none", width: 0, height: 0 };
  if (cols < 22)
    return { kind: "text", width: 8, height: 1 };
  if (cols < 44)
    return { kind: "mark", bitmap: stacked, width: stacked.width, height: stacked.height / 2 + 1 };
  return { kind: "mark", bitmap: wide, width: wide.width, height: wide.height / 2 + 1 };
}
var RELOAD_WINDOW = 2500;
var HOLD_LIMIT = 3000;

class BrandMark extends Renderable {
  host;
  variant;
  canvas;
  palette;
  paletteKey = -1;
  held;
  heldSince = performance.now();
  fallback;
  startedAt;
  colors = new Map;
  refit = () => this.fit();
  constructor(ctx, host) {
    const variant = variantFor(ctx.width, ctx.height);
    super(ctx, {
      id: "opencode-brand-mark",
      flexShrink: 0,
      width: variant.width,
      height: variant.height,
      visible: variant.kind !== "none"
    });
    this.host = host;
    this.variant = variant;
    const state = shared();
    this.held = state.splash !== "done";
    const reload = performance.now() - state.disposedAt < RELOAD_WINDOW;
    diagnostic("mark.create", { held: this.held, reload, variant: variant.kind });
    if (!this.held && !reload && variant.kind === "mark" && host.animate())
      this.begin();
    if (this.held)
      this.fallback = setInterval(() => {
        if (shared().splash !== "playing" && performance.now() - this.heldSince > HOLD_LIMIT)
          this.release();
      }, 500);
    state.marks.add(this);
    ctx.on("resize", this.refit);
  }
  begin() {
    this.startedAt = performance.now();
    this.live = true;
    diagnostic("mark.enter", { variant: this.variant.kind, cells: [this._ctx.width, this._ctx.height] });
  }
  fit() {
    const next = variantFor(this._ctx.width, this._ctx.height);
    if (next.kind === this.variant.kind && next.width === this.variant.width && next.height === this.variant.height)
      return;
    this.variant = next;
    this.width = next.width;
    this.height = next.height;
    this.visible = next.kind !== "none";
    this.canvas = undefined;
    if (next.kind !== "mark") {
      this.startedAt = undefined;
      this.live = false;
    }
    this.requestRender();
  }
  release() {
    if (this.fallback)
      clearInterval(this.fallback);
    this.fallback = undefined;
    if (!this.held)
      return;
    this.held = false;
    this.requestRender();
  }
  target() {
    if (this.isDestroyed || this.variant.kind !== "mark" || this.width <= 0)
      return;
    for (let node = this;node; node = node.parent)
      if (!node.visible)
        return;
    const x = this.screenX;
    const y = this.screenY;
    if (x < 0 || y < 0 || x + this.width > this._ctx.width || y + this.height > this._ctx.height)
      return;
    return frameOf(this.variant.bitmap, { x, y: y * 2, scale: 1 });
  }
  paletteFor(background) {
    const [r, g, b] = background.toInts();
    const key = r << 16 | g << 8 | b;
    if (key !== this.paletteKey || !this.palette) {
      this.palette = palette(fromBytes(r, g, b));
      this.paletteKey = key;
      this.colors.clear();
    }
    return this.palette;
  }
  color(value) {
    let color = this.colors.get(value);
    if (!color) {
      color = RGBA.fromInts(value >> 16 & 255, value >> 8 & 255, value & 255);
      this.colors.set(value, color);
    }
    return color;
  }
  renderSelf(buffer) {
    if (this.held || this.variant.kind === "none")
      return;
    const x0 = this.screenX;
    const y0 = this.screenY;
    if (this.variant.kind === "text") {
      const { base, muted } = this.host.text();
      buffer.drawText("open", x0, y0, muted);
      buffer.drawText("code", x0 + 4, y0, base);
      return;
    }
    const palette = this.paletteFor(this.host.background());
    const canvas = this.canvas && this.canvas.cols === this.variant.width && this.canvas.rows === this.variant.height ? this.canvas : this.canvas = new Canvas(this.variant.width, this.variant.height, palette.background);
    canvas.clear(palette.background);
    const frame = frameOf(this.variant.bitmap, { x: 0, y: 0, scale: 1 });
    if (this.startedAt === undefined)
      drawRest(canvas, palette, frame);
    else if (drawHomeReveal(canvas, palette, frame, performance.now() - this.startedAt)) {
      this.startedAt = undefined;
      this.live = false;
    }
    canvas.encode(false, (x, y, cell) => {
      buffer.setCell(x0 + x, y0 + y, cell.char, this.color(cell.fg), this.color(cell.bg));
    });
  }
  destroySelf() {
    if (this.fallback)
      clearInterval(this.fallback);
    this._ctx.off("resize", this.refit);
    shared().marks.delete(this);
    if (this.live)
      this.live = false;
    super.destroySelf();
  }
}

// src/player.ts
import { Renderable as Renderable2, RGBA as RGBA2 } from "@opentui/core";

// src/splash.ts
var TIMING = {
  wake: [60, 170],
  collapse: [330, 410],
  draw: [390, 760],
  open: [730, 1180],
  cool: [1100, 1500],
  settle: [1180, 1360],
  glint: [1260, 1720],
  fold: [1760, 1940],
  glide: [1920, 2220],
  unfold: [2200, 2460],
  retract: [2420, 2640],
  ui: [2280, 2680],
  end: 2680,
  vanish: [1920, 2160],
  uiAlone: [1980, 2320],
  endAlone: 2320,
  inPlace: { retract: [1760, 1980], ui: [1700, 2080], end: 2080 }
};
var COLLAPSE = ["\u2588", "\u2587", "\u2586", "\u2585", "\u2584", "\u2583", "\u2582", "\u2581"];
function stageScale(cols, rows) {
  for (const s of [3, 2])
    if (wide.width * s <= cols * 0.66 && (wide.height - 1) * s <= rows * 2 * 0.34)
      return s;
  return 1;
}
function makeStage(cols, rows, home) {
  if (cols < wide.width + 4 || rows < 12)
    return;
  const scale = stageScale(cols, rows);
  let big;
  if (scale === 1 && home)
    big = home;
  else {
    const width = wide.width * scale;
    const boxHeight = (wide.height - 1) * scale;
    const x = Math.floor((cols - width) / 2);
    const boxTop = 2 * Math.round(rows * 0.47 - boxHeight / 4);
    big = frameOf(wide, { x, y: boxTop - scale, scale });
  }
  const cursorRow = Math.round(big.axis) - 1;
  return {
    big,
    cursorColumn: Math.floor(big.center),
    cursorRow,
    axis: cursorRow + 15 / 16,
    inPlace: big === home
  };
}
function splashEnd(stage, home) {
  if (stage.inPlace)
    return TIMING.inPlace.end;
  return home ? TIMING.end : TIMING.endAlone;
}
function drawSplash(canvas, palette, stage, t, home) {
  canvas.clear(palette.background);
  const { big } = stage;
  const T = TIMING;
  const inPlace = stage.inPlace;
  const target = inPlace ? undefined : home;
  if (t >= T.wake[0] && t < T.collapse[1] + 17) {
    const wake = smooth(span(t, T.wake[0], T.wake[1]));
    const q = span(t, T.collapse[0], T.collapse[1]);
    const glyph = COLLAPSE[Math.min(COLLAPSE.length - 1, Math.floor(q * COLLAPSE.length))];
    canvas.glyph(stage.cursorColumn, stage.cursorRow, glyph, palette.hot, wake);
    const height = 2 * (1 - q * (7 / 8));
    const cy = stage.cursorRow * 2 + 2 - height / 2;
    const cx = stage.cursorColumn + 0.5;
    for (let dy = -4;dy <= 4; dy++)
      for (let dx = -5;dx <= 5; dx++) {
        const x = stage.cursorColumn + dx;
        const y = Math.floor(cy) + dy;
        const ex = (x + 0.5 - cx) / 2.2;
        const ey = (y + 0.5 - cy) / (1.1 + height * 0.55);
        const amount = wake * 0.2 * Math.exp(-(ex * ex + ey * ey));
        if (palette.dark)
          canvas.add(x, y, palette.accent, amount);
        else
          canvas.over(x, y, palette.accent, amount * 0.5);
      }
  }
  if (palette.dark && !inPlace) {
    const ambient = smooth(span(t, T.open[0], T.open[1] + 200)) * (1 - smooth(span(t, T.fold[0] - 120, T.fold[1])));
    if (ambient > 0) {
      const cx = big.center;
      const cy = (big.boxTop + big.boxBottom) / 2;
      const rx = (big.right - big.left) * 0.6;
      const ry = (big.boxBottom - big.boxTop) * 1.8;
      const x0 = Math.max(0, Math.floor(cx - rx * 1.7));
      const x1 = Math.min(canvas.width, Math.ceil(cx + rx * 1.7));
      const y0 = Math.max(0, Math.floor(cy - ry * 1.7));
      const y1 = Math.min(canvas.height, Math.ceil(cy + ry * 1.7));
      for (let y = y0;y < y1; y++)
        for (let x = x0;x < x1; x++) {
          const dx = (x + 0.5 - cx) / rx;
          const dy = (y + 0.5 - cy) / ry;
          canvas.add(x, y, palette.deep, ambient * 0.045 * Math.exp(-2.2 * (dx * dx + dy * dy)));
        }
    }
  }
  const drawn = outExpo(span(t, T.draw[0], T.draw[1]));
  const open = inOutCubic(span(t, T.open[0], T.open[1]));
  const fold = inPlace ? 0 : inOutCubic(span(t, T.fold[0], T.fold[1]));
  const parted = open * (1 - fold);
  const top = stage.axis - (stage.axis - big.top) * parted;
  const bottom = stage.axis + (big.bottom - stage.axis) * parted;
  const settle = smooth(span(t, T.settle[0], T.settle[1]));
  let alpha = 1 - 0.7 * settle + 0.7 * smooth(span(t, T.fold[0], T.fold[0] + 120)) * (inPlace ? 0 : 1);
  let half = big.half * drawn;
  if (inPlace) {
    const r = span(t, T.inPlace.retract[0], T.inPlace.retract[1]);
    half *= 1 - outCubic(r);
    alpha *= 1 - smooth(r);
  }
  const glint = span(t, T.glint[0], T.glint[1]);
  if (t < T.fold[1] || inPlace) {
    const heat = 1 - smooth(span(t, T.cool[0], T.cool[1])) + 0.9 * smooth(fold);
    drawExposed(canvas, palette, big, {
      top,
      bottom,
      heat,
      glint: glint > 0 && glint < 1 ? glint : undefined,
      alpha: 1
    });
    if (t >= T.draw[0])
      drawLines(canvas, palette, {
        center: big.center,
        half,
        top,
        bottom,
        alpha,
        flare: 1.6 * Math.exp(-(((t - T.draw[0]) / 150) ** 2)),
        resting: parted >= 0.999,
        scale: big.place.scale
      });
    if (inPlace) {
      const end = T.inPlace.end;
      return { opaque: false, ui: smooth(span(t, T.inPlace.ui[0], T.inPlace.ui[1])), done: t >= end };
    }
    return { opaque: true, ui: 0, done: false };
  }
  if (!target) {
    const v = span(t, T.vanish[0], T.vanish[1]);
    drawLines(canvas, palette, {
      center: big.center,
      half: big.half * (1 - outCubic(v)),
      top: stage.axis,
      bottom: stage.axis,
      alpha: 1 - smooth(span(v, 0.6, 1)),
      flare: 1.2 * smooth(span(v, 0.5, 0.9)),
      resting: false,
      scale: big.place.scale
    });
    return { opaque: false, ui: smooth(span(t, T.uiAlone[0], T.uiAlone[1])), done: t >= T.endAlone };
  }
  const g = inOutCubic(span(t, T.glide[0], T.glide[1]));
  const u = inOutCubic(span(t, T.unfold[0], T.unfold[1]));
  const r = span(t, T.retract[0], T.retract[1]);
  const axis = stage.axis + (target.axis - stage.axis) * g;
  const homeTop = target.axis - (target.axis - target.top) * u;
  const homeBottom = target.axis + (target.bottom - target.axis) * u;
  const lineHalf = (big.half + (target.half - big.half) * g) * (1 - outCubic(r));
  const center = big.center + (target.center - big.center) * g;
  if (u > 0)
    drawExposed(canvas, palette, target, {
      top: homeTop,
      bottom: homeBottom,
      heat: 1 - smooth(span(t, T.unfold[1] - 60, T.unfold[1] + 260)),
      alpha: 1
    });
  drawLines(canvas, palette, {
    center,
    half: lineHalf,
    top: u > 0 ? homeTop : axis,
    bottom: u > 0 ? homeBottom : axis,
    alpha: 1 - smooth(r),
    flare: 0,
    resting: u >= 0.999,
    scale: big.place.scale + (target.place.scale - big.place.scale) * g
  });
  return { opaque: false, ui: smooth(span(t, T.ui[0], T.ui[1])), done: t >= T.end };
}

// src/player.ts
var SKIP_FADE = 180;
var CONTINUATION = 3221225472;
var PICTOGRAPHIC = /\p{Extended_Pictographic}/u;
var graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });
var isContinuation = (code) => (code & CONTINUATION) >>> 0 === CONTINUATION;

class Shield extends Renderable2 {
}
var MODIFIERS = new Set(["shift", "ctrl", "control", "alt", "option", "meta", "super", "hyper", "capslock", "numlock"]);

class Player {
  background;
  done;
  renderer;
  shield;
  previousFocus;
  started;
  elapsed;
  stage;
  stageSize = "";
  canvas;
  palette;
  paletteKey = -1;
  colors = new Map;
  skippedAt;
  skipFrom = 0;
  ui = 0;
  disposed = false;
  inputReleased = false;
  frames = 0;
  drawTotal = 0;
  drawMax = 0;
  shade = new Float32Array(16);
  constructor(renderer, background, resumeAt, done) {
    this.background = background;
    this.done = done;
    this.renderer = renderer;
    this.elapsed = Math.max(0, resumeAt);
    this.started = performance.now() - this.elapsed;
    this.previousFocus = renderer.currentFocusedRenderable;
    this.shield = new Shield(renderer, {
      id: "opencode-brand-shield",
      position: "absolute",
      left: 0,
      top: 0,
      width: "100%",
      height: "100%",
      zIndex: 1e4,
      onMouse: (event) => {
        if (event.type === "down")
          this.skip("mouse");
        event.stopPropagation();
      }
    });
    this.shield.focusable = true;
    renderer.root.add(this.shield);
    this.shield.focus();
    renderer.keyInput.prependListener("keypress", this.key);
    renderer.keyInput.prependListener("paste", this.paste);
    renderer.setFrameCallback(this.frame);
    renderer.addPostProcessFn(this.draw);
    renderer.requestLive();
    shared().openings.add(this);
    diagnostic("splash.start", {
      resumeAt: this.elapsed,
      cells: [renderer.width, renderer.height],
      resolution: renderer.resolution,
      ssh: Boolean(process.env.SSH_CONNECTION)
    });
  }
  key = (event) => {
    if (event.ctrl && event.name === "c")
      return;
    if (MODIFIERS.has(event.name))
      return;
    if (event.name === "escape") {
      event.preventDefault();
      event.stopPropagation();
      this.skip("escape");
      return;
    }
    this.skip("key");
  };
  paste = () => this.skip("paste");
  target() {
    for (const mark of shared().marks) {
      const frame = mark.target();
      if (frame)
        return frame;
    }
    return;
  }
  frame = async () => {
    if (this.disposed)
      return;
    const now = performance.now();
    this.elapsed = now - this.started;
    if (this.skippedAt !== undefined) {
      if (now - this.skippedAt >= SKIP_FADE)
        this.end("skipped");
      return;
    }
    const cols = this.renderer.width;
    const rows = this.renderer.height;
    const home = this.target();
    const size = `${cols}x${rows}:${home ? `${home.place.x},${home.place.y}` : "-"}`;
    if (!this.stage && !home && this.elapsed < 50)
      return;
    if (!this.stage || size !== this.stageSize) {
      const next = makeStage(cols, rows, home);
      if (!next) {
        this.end("unfit");
        return;
      }
      if (!this.stage || !this.stageSize.startsWith(`${cols}x${rows}:`) || this.stage.inPlace)
        this.stage = next;
      this.stageSize = size;
    }
    if (this.elapsed >= splashEnd(this.stage, home))
      this.end("finished");
  };
  paletteFor(background) {
    const [r, g, b] = background.toInts();
    const key = r << 16 | g << 8 | b;
    if (key !== this.paletteKey || !this.palette) {
      this.palette = palette(fromBytes(r, g, b));
      this.paletteKey = key;
      this.colors.clear();
    }
    return this.palette;
  }
  color(value) {
    let color = this.colors.get(value);
    if (!color) {
      color = RGBA2.fromInts(value >> 16 & 255, value >> 8 & 255, value & 255);
      this.colors.set(value, color);
    }
    return color;
  }
  veil(buffer, strength) {
    if (strength <= 0.001)
      return;
    const bg = this.background();
    if (strength >= 0.999) {
      buffer.clear(bg);
      return;
    }
    const m = this.shade;
    m.fill(0);
    m[3] = bg.r;
    m[7] = bg.g;
    m[11] = bg.b;
    m[15] = 1;
    buffer.colorMatrixUniform(m, strength);
    if (strength > 0.4)
      this.hideEmoji(buffer, bg);
  }
  hideEmoji(buffer, bg) {
    const { char } = buffer.buffers;
    if (!char.some(isContinuation))
      return;
    const { width, height } = buffer;
    const lines = new TextDecoder().decode(buffer.getRealCharBytes(true)).split(`
`);
    const emoji = [];
    for (let y = 0;y < height; y++) {
      const cells = graphemes.segment(lines[y] ?? "")[Symbol.iterator]();
      for (let x = 0;x < width; x++) {
        const i = y * width + x;
        if (isContinuation(char[i]))
          continue;
        const grapheme = cells.next().value?.segment ?? " ";
        if (x + 1 < width && isContinuation(char[i + 1]) && PICTOGRAPHIC.test(grapheme))
          emoji.push([x, y]);
      }
    }
    for (const [x, y] of emoji) {
      buffer.setCell(x, y, " ", bg, bg);
      buffer.setCell(x + 1, y, " ", bg, bg);
    }
  }
  draw = (buffer) => {
    if (this.disposed)
      return;
    const begin = performance.now();
    this.paint(buffer);
    const cost = performance.now() - begin;
    this.frames++;
    this.drawTotal += cost;
    this.drawMax = Math.max(this.drawMax, cost);
  };
  paint(buffer) {
    this.renderer.setCursorPosition(0, 0, false);
    if (this.skippedAt !== undefined) {
      const k = Math.min(1, (performance.now() - this.skippedAt) / SKIP_FADE);
      this.veil(buffer, (1 - this.skipFrom) * (1 - k));
      return;
    }
    const palette = this.paletteFor(this.background());
    const cols = buffer.width;
    const rows = buffer.height;
    if (!this.stage) {
      this.veil(buffer, 1);
      return;
    }
    if (!this.canvas || this.canvas.cols !== cols || this.canvas.rows !== rows)
      this.canvas = new Canvas(cols, rows, palette.background);
    const state = drawSplash(this.canvas, palette, this.stage, this.elapsed, this.target());
    this.ui = state.ui;
    this.veil(buffer, state.opaque ? 1 : 1 - state.ui);
    this.canvas.encode(state.opaque, (x, y, cell) => {
      if (cell.char === " " && cell.bg === this.paletteKey)
        return;
      buffer.setCell(x, y, cell.char, this.color(cell.fg), this.color(cell.bg));
    });
  }
  skip(reason) {
    if (this.disposed || this.skippedAt !== undefined)
      return;
    diagnostic("splash.skip", { reason, elapsed: this.elapsed });
    this.skippedAt = performance.now();
    this.skipFrom = this.ui;
    this.releaseInput();
    for (const mark of shared().marks)
      mark.release();
  }
  releaseInput() {
    if (this.inputReleased)
      return;
    this.inputReleased = true;
    const renderer = this.renderer;
    renderer.keyInput.off("keypress", this.key);
    renderer.keyInput.off("paste", this.paste);
    const restore = renderer.currentFocusedRenderable === this.shield;
    this.shield.destroy();
    if (restore && this.previousFocus && !this.previousFocus.isDestroyed)
      this.previousFocus.focus();
  }
  end(reason) {
    if (this.disposed)
      return;
    const settled = this.skippedAt !== undefined ? "skipped" : reason;
    if (settled === "interrupted")
      this.elapsed = performance.now() - this.started;
    this.disposed = true;
    shared().openings.delete(this);
    const renderer = this.renderer;
    renderer.removeFrameCallback(this.frame);
    renderer.removePostProcessFn(this.draw);
    renderer.dropLive();
    this.releaseInput();
    renderer.requestRender();
    diagnostic("splash.end", {
      reason: settled,
      elapsed: this.elapsed,
      frames: this.frames,
      drawMeanMs: this.frames ? this.drawTotal / this.frames : 0,
      drawMaxMs: this.drawMax
    });
    this.done(settled, this.elapsed);
  }
}

// tui.ts
function wanted(options) {
  if (options.splash === false || process.env.OPENCODE_SPLASH === "0")
    return false;
  if (!process.stdout.isTTY)
    return false;
  const installedAt = typeof options.installedAt === "number" ? options.installedAt : 0;
  return Date.now() - process.uptime() * 1000 >= installedAt;
}
var tui_default = Plugin.define({
  id: "frank.brand",
  setup(context) {
    const state = shared();
    const enabled = context.options.splash !== false && process.env.OPENCODE_SPLASH !== "0";
    if (!enabled) {
      for (const opening of [...state.openings])
        opening.end("finished");
      state.splash = "done";
      state.elapsed = 0;
      for (const mark of state.marks)
        mark.release();
    }
    if (state.splash === "undecided")
      state.splash = wanted(context.options) ? "pending" : "done";
    diagnostic("plugin.setup", { splash: state.splash });
    const background = () => context.theme.background.base;
    let player;
    const releaseMark = context.ui.slot({
      replace: "home.logo",
      render: () => {
        const mark = new BrandMark(context.renderer, {
          background,
          text: () => context.theme.text,
          animate: () => true
        });
        onCleanup(() => mark.destroy());
        return mark;
      }
    });
    const releaseOpening = enabled ? context.ui.slot({
      append: "app",
      render: () => {
        onMount(() => {
          const state = shared();
          if (state.splash !== "pending" || player)
            return;
          state.splash = "playing";
          player = new Player(context.renderer, background, state.elapsed, (reason, elapsed) => {
            player = undefined;
            const state = shared();
            if (reason === "interrupted") {
              state.splash = "pending";
              state.elapsed = elapsed;
              return;
            }
            state.splash = "done";
            state.elapsed = 0;
            for (const mark of state.marks)
              mark.release();
          });
        });
        onCleanup(() => player?.end("interrupted"));
        return null;
      }
    }) : () => {};
    return () => {
      shared().disposedAt = performance.now();
      player?.end("interrupted");
      releaseOpening();
      releaseMark();
    };
  }
});
export {
  tui_default as default
};
