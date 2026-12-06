// The voice symbol and the ripple as pictures, pixel by pixel, for terminals that draw pictures (kitty): bars with
// round caps (2026-11-12, the user, with a picture of the mark: "音频输入应该长类似这样": five bars, short, medium,
// tall, medium, short, about 1 : 2 : 3.2 : 2 : 1, a bar about as wide as the gap).
// Nothing of the terminal in here: bar.tsx hands the pixels to the renderer; glyph.test.ts checks these.

export type Rgb = readonly [number, number, number]
/** A bar with round caps: its left edge, its top and bottom, its width (all in pixels), and its colour. */
export type Capsule = { x: number; top: number; bottom: number; width: number; colour: Rgb }

/** The mark's five bars, as shares of the tallest. */
export const SHAPE = [1 / 3.2, 2 / 3.2, 1, 2 / 3.2, 1 / 3.2]

// ---- 0.4.8: the mark at text size (2026-11-12, the user on 0.4.7: "还是太大了 … 保留kitty的变小精致") ---------------------
// Five round-capped bars, 1 : 2 : 3.2 like the user's picture, about two cells of ink, the tallest 64 % of the row,
// centred on the text's optical middle (the x-height's centre), never touching the row's edges. At 18 px rows: bars
// and gaps of 2 px, 4-7-12 px high. Everything scales with the row: 4 px bars at 36 px rows (HiDPI). Drawn
// supersampled with real round caps and blended in linear light, so no stair-steps; the bars' sides fall on whole
// pixels and stay crisp.

/** Where the text's optical middle is in a row, as a share of its height from the top: the centre of the x-height of
 * DejaVu Sans Mono, kitty's default font (measured: rows 6-14 of 18, centre 10.0). */
export const MIDDLE = 10 / 18
/** The tallest bar as a share of the row. */
export const GLYPH_TALL = 0.64

const toLinear = (channel: number) => { const v = channel / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }
const toSrgb = (v: number) => Math.max(0, Math.min(255, Math.round(255 * (v <= 0.0031308 ? 12.92 * v : 1.055 * v ** (1 / 2.4) - 0.055))))

/** Capsules on an opaque ground, `samples` × `samples` samples a pixel: the share of a pixel inside a bar is its
 * coverage, and the colour is mixed with the ground in linear light. */
export function paintSmooth(width: number, height: number, capsules: Capsule[], ground: Rgb, samples = 8): Uint8Array {
  const out = new Uint8Array(width * height * 4)
  const cover = new Float32Array(width * height)
  const owner = new Int16Array(width * height).fill(-1)
  capsules.forEach((bar, index) => {
    const radius = bar.width / 2, centre = bar.x + radius
    const from = Math.min(bar.top + radius, (bar.top + bar.bottom) / 2), to = Math.max(bar.bottom - radius, (bar.top + bar.bottom) / 2)
    for (let y = Math.max(0, Math.floor(bar.top)); y < Math.min(height, Math.ceil(bar.bottom)); y++) {
      for (let x = Math.max(0, Math.floor(bar.x)); x < Math.min(width, Math.ceil(bar.x + bar.width)); x++) {
        let inside = 0
        for (let sy = 0; sy < samples; sy++) {
          const py = y + (sy + 0.5) / samples, dy = py - Math.min(to, Math.max(from, py))
          for (let sx = 0; sx < samples; sx++) {
            const dx = x + (sx + 0.5) / samples - centre
            if (dx * dx + dy * dy <= radius * radius) inside++
          }
        }
        const share = inside / (samples * samples), at = y * width + x
        if (share > cover[at]) { cover[at] = share; owner[at] = index }
      }
    }
  })
  const ground_ = ground.map(toLinear)
  for (let at = 0; at < width * height; at++) {
    const share = cover[at], colour = owner[at] >= 0 ? capsules[owner[at]].colour : ground
    for (let part = 0; part < 3; part++) {
      const g = ground_[part]
      out[at * 4 + part] = share > 0 ? toSrgb(g + (toLinear(colour[part]) - g) * share) : ground[part]
    }
    out[at * 4 + 3] = 255
  }
  return out
}

/** The symbol in a picture `width` × `height` (one row high): five bars centred in it, on the row's optical middle. */
export function glyphBars(width: number, height: number, colour: Rgb, middle = MIDDLE): Capsule[] {
  const unit = height / 18
  const bar = Math.max(1, Math.round(2 * unit))
  let gap = bar
  while (gap > 1 && 5 * bar + 4 * gap > width - 2) gap--
  const left = Math.round((width - (5 * bar + 4 * gap)) / 2)
  const tall = Math.min(height - 2, GLYPH_TALL * height)
  const centre = Math.min(height - 1 - tall / 2, Math.max(1 + tall / 2, middle * height))
  return SHAPE.map((share, index) => {
    const length = Math.max(2 * bar, tall * share)            // a short bar is at least twice as high as it is wide
    return { x: left + index * (bar + gap), top: centre - length / 2, bottom: centre + length / 2, width: bar, colour }
  })
}

/** The ripple's thin bars in a picture `width` × `height`: how wide a bar is, how far apart, how many (an odd number). */
export function rippleGeometry(width: number, height: number) {
  const unit = height / 18
  const bar = Math.max(1, Math.round(unit)), gap = Math.max(2, Math.round(3 * unit)), pitch = bar + gap
  const count = Math.floor((width + gap) / pitch)
  return { bar, gap, pitch, count: Math.max(0, count % 2 ? count : count - 1) }
}

/** The ripple's bars, one per level (0 is silence: a short tick), centred in the picture on the row's optical middle:
 * thinner than the symbol's and at most 60 % of its tallest, so it reads as a calm live signal. */
export function rippleGlyphBars(width: number, height: number, levels: number[], colours: Rgb[], middle = MIDDLE): Capsule[] {
  const { bar, gap, pitch } = rippleGeometry(width, height)
  const span = levels.length * pitch - gap, left = Math.round((width - span) / 2)
  const tall = Math.min(height - 2, GLYPH_TALL * height), most = 0.6 * tall, least = Math.max(2 * bar, 2 * height / 18)
  const centre = Math.min(height - 1 - tall / 2, Math.max(1 + tall / 2, middle * height))
  return levels.map((level, index) => {
    const length = level > 0 ? least + (most - least) * Math.min(1, level) ** 0.9 : least
    return { x: left + index * pitch, top: centre - length / 2, bottom: centre + length / 2, width: bar, colour: colours[index] ?? colours[0] }
  })
}
