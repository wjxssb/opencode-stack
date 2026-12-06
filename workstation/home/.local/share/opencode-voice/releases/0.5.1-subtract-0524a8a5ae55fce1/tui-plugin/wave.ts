// The ripple without the terminal: how loud each 50 ms of the microphone is (on a scale that follows the room and
// the voice), and the characters that draw the last seconds of it (bar.tsx colours them; wave.test.ts checks these).

export const RATE = 16000
/** Samples per level: 50 ms. */
export const WINDOW = 800
/** Milliseconds of sound one level stands for. */
export const STEP = (WINDOW * 1000) / RATE

export type Level = {
  /** Loudness of the window, dB below full scale (0 is the loudest a sample can be). */
  db: number
  /** 0 for the room's own noise, up to 1 for this voice at its loudest so far. */
  level: number
  /** Whether the window is louder than the room: someone is speaking. */
  speech: boolean
}

const QUIETEST = -90
/** The room's noise is taken to lie between these, whatever the first moments sound like. */
const FLOOR = { low: -72, high: -42, start: -55 }
/** A sound counts from this far above the room's noise, and as speech from a little further. */
const MARGIN = { draw: 6, speech: 9 }
/** The loudest so far: how fast it forgets (dB per level), and how close to the noise it may come. */
const TOP = { fall: 0.03, least: 20 }
/** Levels the room's noise is first heard for before anything is drawn above the line. */
const SETTLE = 4

/** Turns the microphone's samples (16-bit little-endian, 16 kHz, one channel) into one level per 50 ms. The scale is
 * logarithmic and follows what it hears: the room's noise sits on the line whatever the microphone's gain, and the
 * voice fills the height whether it is quiet or loud. */
export class Meter {
  private sum = 0
  private count = 0
  private odd: number | undefined       // a sample's first byte, when a chunk ended in the middle of one
  private floor: number = FLOOR.start
  private top: number = FLOOR.start + TOP.least
  private first: number[] = []

  /** The levels this chunk completed (none, one or several). */
  push(chunk: Uint8Array): Level[] {
    const out: Level[] = []
    let at = 0
    const sample = (low: number, high: number) => {
      const value = ((high << 8) | low) << 16 >> 16
      this.sum += value * value
      if (++this.count === WINDOW) {
        out.push(this.level(Math.sqrt(this.sum / WINDOW)))
        this.sum = 0
        this.count = 0
      }
    }
    if (this.odd !== undefined && chunk.length) { sample(this.odd, chunk[at++]); this.odd = undefined }
    for (; at + 1 < chunk.length; at += 2) sample(chunk[at], chunk[at + 1])
    if (at < chunk.length) this.odd = chunk[at]
    return out
  }

  private level(rms: number): Level {
    const db = rms > 0 ? Math.max(QUIETEST, 20 * Math.log10(rms / 32768)) : QUIETEST
    if (this.first.length < SETTLE) {
      // The first moments say how noisy the room is (their middle value: a word spoken at once does not count)
      this.first.push(db)
      const sorted = [...this.first].sort((a, b) => a - b)
      this.floor = Math.min(FLOOR.high, Math.max(FLOOR.low, sorted[sorted.length >> 1]))
      this.top = this.floor + TOP.least
      return { db, level: 0, speech: false }
    }
    // The noise: down at once when it gets quieter, up slowly (1 dB a second) when it stays louder
    this.floor = db < this.floor ? this.floor + (db - this.floor) * 0.5 : this.floor + 0.05
    this.floor = Math.min(FLOOR.high, Math.max(FLOOR.low, this.floor))
    // The loudest: up at once, down slowly
    this.top = Math.max(db, this.top - TOP.fall, this.floor + TOP.least)
    const from = this.floor + MARGIN.draw
    const level = Math.min(1, Math.max(0, (db - from) / (this.top - from)))
    return { db, level, speech: db > this.floor + MARGIN.speech }
  }
}

export type Glyphs = "braille" | "blocks" | "ascii"

/** One cell of the ripple: its character, how loud it is, and how many levels ago. */
export type Cell = { text: string; level: number; age: number }

const BLOCKS = "▁▂▃▄▅▆▇█"

/** How many steps of `half` a level reaches: 0 is the line itself. */
export function reach(level: number, half: number): number {
  return level > 0 ? Math.max(1, Math.min(half, Math.ceil(level * half))) : 0
}

/** The last levels as `cells` cells of one row, the newest on the right; every cell stands for two levels (100 ms).
 * braille: thin bars of dots, one a cell: silence is one dot (a dotted line), a quiet bar two, a loud one all four.
 *          This is the ripple the user chose (2026-11-12: "这个波纹不错").
 * blocks:  one bar a cell from the bottom (▁▂▃▄▅▆▇█), silence a middle dot.
 * ascii:   . : | for terminals that have nothing else. */
export function draw(levels: number[], cells: number, glyphs: Glyphs): Cell[] {
  if (cells <= 0) return []
  const need = cells * 2
  const shown = levels.length >= need ? levels.slice(levels.length - need) : [...new Array(need - levels.length).fill(0), ...levels]
  const out: Cell[] = []
  for (let cell = 0; cell < cells; cell++) {
    const pair = [shown[cell * 2], shown[cell * 2 + 1]]
    const level = Math.max(pair[0], pair[1])
    const age = need - 1 - (cell * 2 + 1)
    if (glyphs === "blocks") out.push({ text: level > 0 ? BLOCKS[reach(level, 8) - 1] : "·", level, age })
    else if (glyphs === "ascii") out.push({ text: level > 0 ? (level > 0.5 ? "|" : ":") : ".", level, age })
    else {
      // The two levels' mean, with the loud end spread out: two heights must tell quiet from loud
      const up = reach(((pair[0] + pair[1]) / 2) ** 1.5, 2)
      out.push({ text: up === 0 ? "⠂" : up === 1 ? "⠆" : "⡇", level, age })
    }
  }
  return out
}

/** The levels eased, the last `count` of them: up half of the way with every step (50 ms), down slowly. A bar then
 * never jumps back and forth between two frames, a word rises in two or three of them, and its end falls away instead
 * of vanishing. */
export function eased(levels: number[], count: number): number[] {
  const from = Math.max(0, levels.length - count - 16)          // a little run-up, so the first one shown is settled
  const out: number[] = []
  let value = 0
  for (let at = from; at < levels.length; at++) {
    const level = levels[at]
    value += (level - value) * (level > value ? 0.5 : 0.16)
    if (value < 0.02) value = 0
    out.push(value)
  }
  return [...new Array(Math.max(0, count - out.length)).fill(0), ...out.slice(-count)]
}

/** The least a bar is drawn for. */
const FAINTEST = 0.16

/** How much of its level a bar keeps at a distance from the middle: the ripple is tallest where it starts. */
const taper = (distance: number, half: number) => 1 - 0.65 * (distance / Math.max(1, half))

/** The ripple's levels for `count` bars (an odd number): the voice's level now for the middle one, and what it was
 * 50 ms earlier for the next one out on both sides, lower with the distance; 0 where too little is left of it. The
 * same from left and right, breathing with the voice. */
export function fan(levels: number[], count: number): { level: number; distance: number }[] {
  const half = (count - 1) >> 1
  const values = eased(levels, half + 1)                           // values[half] is now, values[half - d] is d steps ago
  return Array.from({ length: Math.max(0, count) }, (_, at) => {
    const distance = Math.abs(at - half)
    // What is left of a level this far out; too little of it is the line of dots again (a quiet voice is a short
    // run of bars in the middle, a loud one reaches the ends)
    const there = distance > half ? 0 : values[half - distance] * taper(distance, half)
    return { level: there < FAINTEST ? 0 : there, distance }
  })
}

/** The ripple in characters: one cell a bar (2026-11-12, the user on the scrolling one: "优化那个音波显示"; calm and
 * centred like the voice inputs of the chat apps). An even number of cells leaves the last one to the line. */
export function spread(levels: number[], cells: number, glyphs: Glyphs): Cell[] {
  return fan(levels, cells).map(({ level, distance }) => {
    if (glyphs === "blocks") return { text: level > 0 ? BLOCKS[reach(level, 8) - 1] : "·", level, age: distance }
    if (glyphs === "ascii") return { text: level > 0 ? (level > 0.5 ? "|" : ":") : ".", level, age: distance }
    const up = reach(level ** 1.3, 2)
    return { text: up === 0 ? "⠂" : up === 1 ? "⠆" : "⡇", level, age: distance }
  })
}

export type Tone = "line" | "far" | "old" | "voice"

/** How a cell of the scrolling ripple is coloured: the line (silence), a bar of the last `fresh` ms, or an older bar. */
export function tone(cell: Cell, fresh = 1500): Tone {
  if (cell.level <= 0) return "line"
  return cell.age * STEP < fresh ? "voice" : "old"
}

/** How a bar of the spreading ripple is coloured: the brightest where the voice is now, quieter with the distance. */
export function toneAt(cell: { level: number; age: number }, half: number): Tone {
  if (cell.level <= 0) return "line"
  return cell.age * 3 <= half ? "voice" : cell.age * 3 <= half * 2 ? "old" : "far"
}

/** The ripple as runs of one tone each, for drawing with one colour per run. */
export function runs(cells: Cell[], toneOf: (cell: Cell) => Tone = tone): { text: string; tone: Tone }[] {
  const out: { text: string; tone: Tone }[] = []
  for (const cell of cells) {
    const kind = toneOf(cell)
    const last = out[out.length - 1]
    if (last && last.tone === kind) last.text += cell.text
    else out.push({ text: cell.text, tone: kind })
  }
  return out
}

/** Which characters a terminal can be trusted with: braille wherever the locale is UTF-8, except on the Linux
 * console, whose font has none. */
export function glyphsFor(env: Record<string, string | undefined>, asked?: string): Glyphs {
  if (asked === "braille" || asked === "blocks" || asked === "ascii") return asked
  const locale = env.LC_ALL || env.LC_CTYPE || env.LANG || ""
  if (env.TERM === "linux" || !/utf-?8/i.test(locale)) return "ascii"
  return "braille"
}
