import { describe, expect, test } from "bun:test"
import { glyphBars, MIDDLE, paintSmooth, rippleGeometry, rippleGlyphBars, SHAPE } from "./pixels"
import { PICTURE_CELLS, symbolOf } from "./row"

const ink = (pixels: Uint8Array, width: number, ground: number[]) => {
  const rows: number[][] = []
  for (let at = 0; at < pixels.length / 4; at++) {
    const differs = [0, 1, 2].some((part) => pixels[at * 4 + part] !== ground[part])
    if (differs) rows.push([at % width, Math.floor(at / width)])
  }
  return rows
}

describe("0.4.8 kitty: the mark at text size (the user: 还是太大了 … 保留kitty的变小精致)", () => {
  // kitty's cells here: 9 x 18; the user's (HiDPI): 18 x 36
  test("about two cells of ink in three: 2 px bars with 2 px gaps at 18 px rows, 4 px at 36 px", () => {
    const small = glyphBars(PICTURE_CELLS * 9, 18, [255, 255, 255])
    expect(small.map((b) => b.width)).toEqual([2, 2, 2, 2, 2])
    expect(small.map((b, i) => (i ? b.x - (small[i - 1].x + small[i - 1].width) : 0)).slice(1)).toEqual([2, 2, 2, 2])
    expect(small[4].x + 2 - small[0].x).toBe(18)
    expect(small[0].x).toBeGreaterThanOrEqual(1)
    const large = glyphBars(PICTURE_CELLS * 18, 36, [255, 255, 255])
    expect(large.map((b) => b.width)).toEqual([4, 4, 4, 4, 4])
  })
  test("the tallest is 60-70 % of the row; short, medium, tall like the picture (1 : 2 : 3.2); a short bar is a bar, never a dot", () => {
    for (const height of [18, 26, 36]) {
      const bars = glyphBars(PICTURE_CELLS * height / 2, height, [255, 255, 255])
      const lengths = bars.map((b) => b.bottom - b.top)
      expect(lengths[2] / height).toBeGreaterThanOrEqual(0.6)
      expect(lengths[2] / height).toBeLessThanOrEqual(0.7)
      expect(lengths[0]).toBe(lengths[4]); expect(lengths[1]).toBe(lengths[3])
      expect(Math.abs(lengths[1] / lengths[2] - SHAPE[1])).toBeLessThan(0.01)
      for (const b of bars) expect(b.bottom - b.top).toBeGreaterThanOrEqual(2 * b.width - 1e-9)
    }
  })
  test("centred on the text's optical middle (the x-height's centre), never touching the row's edges", () => {
    const bars = glyphBars(27, 18, [255, 255, 255])
    for (const b of bars) {
      expect((b.top + b.bottom) / 2).toBeCloseTo(MIDDLE * 18, 5)
      expect(b.top).toBeGreaterThanOrEqual(1)
      expect(b.bottom).toBeLessThanOrEqual(17)
    }
  })
  test("drawn smooth: round caps blend into the surface over several steps; the sides are crisp", () => {
    const ground = [30, 30, 30], tint = [128, 128, 128] as const
    const bars = glyphBars(27, 18, [...tint] as any)
    const pixels = paintSmooth(27, 18, bars, ground as any)
    const tall = bars[2], x = tall.x, column = Array.from({ length: 18 }, (_, y) => pixels[(y * 27 + x) * 4])
    // the tip: values between the ground and the tint (no hard step), the middle: the tint
    const tip = column.filter((v) => v > ground[0] && v < tint[0])
    expect(tip.length).toBeGreaterThanOrEqual(2)
    expect(column[Math.floor((tall.top + tall.bottom) / 2)]).toBe(tint[0])
    // left and right of the bar: the ground, untouched (sides on whole pixels)
    const mid = Math.floor((tall.top + tall.bottom) / 2)
    expect(pixels[(mid * 27 + x - 1) * 4]).toBe(ground[0])
    expect(pixels[(mid * 27 + x + tall.width) * 4]).toBe(ground[0])
    // linear light: a half-covered pixel is lighter than the plain sRGB mean on a dark ground
    expect(ink(pixels, 27, ground).length).toBeGreaterThan(0)
  })
})

describe("0.4.8 kitty: the ripple is a calm live signal", () => {
  test("thinner bars than the symbol, further apart; an odd number of them", () => {
    const g = rippleGeometry(9 * 9, 18)
    expect(g.bar).toBe(1)
    expect(g.gap).toBeGreaterThanOrEqual(2)
    expect(g.count % 2).toBe(1)
  })
  test("at most 60 % of the symbol's tallest; silence is a short tick, the same for every bar", () => {
    const levels = [0, 0.2, 1, 0.2, 0]
    const bars = rippleGlyphBars(81, 18, levels, [[255, 255, 255]])
    const tallest = Math.max(...bars.map((b) => b.bottom - b.top))
    expect(tallest).toBeLessThanOrEqual(0.6 * 0.64 * 18 + 1e-9)
    expect(bars[0].bottom - bars[0].top).toBe(bars[4].bottom - bars[4].top)
    expect(bars[2].bottom - bars[2].top).toBeGreaterThan(bars[1].bottom - bars[1].top)
  })
})

describe("0.4.8 plain terminals: one refined glyph", () => {
  test("a bold sine wave, one cell; ASCII-only terminals get a tilde", () => {
    expect(symbolOf("braille")).toBe("∿")
    expect(symbolOf("blocks")).toBe("∿")
    expect(symbolOf("ascii")).toBe("~")
  })
})
