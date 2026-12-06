// What the voice bar's words need without the terminal: how many cells a string takes (Chinese counts 2), the end
// of a line that still fits, and the clock (bar.tsx draws; text.test.ts checks these).

const WIDE: [number, number][] = [
  [0x1100, 0x115f], [0x231a, 0x231b], [0x2329, 0x232a], [0x23e9, 0x23ec], [0x23f0, 0x23f0], [0x23f3, 0x23f3],
  [0x2e80, 0x303e], [0x3041, 0x33ff], [0x3400, 0x4dbf], [0x4e00, 0x9fff], [0xa000, 0xa4cf], [0xa960, 0xa97f],
  [0xac00, 0xd7a3], [0xf900, 0xfaff], [0xfe10, 0xfe19], [0xfe30, 0xfe6f], [0xff00, 0xff60], [0xffe0, 0xffe6],
  [0x1f004, 0x1f004], [0x1f0cf, 0x1f0cf], [0x1f18e, 0x1f18e], [0x1f191, 0x1f19a], [0x1f200, 0x1f2ff],
  [0x1f300, 0x1f64f], [0x1f680, 0x1f6ff], [0x1f900, 0x1f9ff], [0x1fa70, 0x1faff], [0x20000, 0x3fffd],
]
const ZERO: [number, number][] = [
  [0x0300, 0x036f], [0x0483, 0x0489], [0x0591, 0x05bd], [0x0610, 0x061a], [0x064b, 0x065f], [0x1ab0, 0x1aff],
  [0x1dc0, 0x1dff], [0x200b, 0x200f], [0x2028, 0x202e], [0x2060, 0x2064], [0x20d0, 0x20ff], [0x3099, 0x309a],
  [0xfe00, 0xfe0f], [0xfe20, 0xfe2f], [0xfeff, 0xfeff], [0xe0100, 0xe01ef],
]
const within = (ranges: [number, number][], code: number) => {
  let low = 0, high = ranges.length - 1
  while (low <= high) {
    const mid = (low + high) >> 1
    if (code < ranges[mid][0]) high = mid - 1
    else if (code > ranges[mid][1]) low = mid + 1
    else return true
  }
  return false
}

/** Cells one code point takes: 2 for Chinese, Japanese, Korean and other wide ones, 0 for marks that sit on another. */
export function codeWidth(code: number): number {
  if (code < 0x20 || (code >= 0x7f && code < 0xa0)) return 0
  if (code < 0x300) return 1
  if (within(ZERO, code)) return 0
  return within(WIDE, code) ? 2 : 1
}

const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" })

/** A string as what the terminal shows one by one (a letter with its marks, a whole emoji), each with its cells. */
export function clusters(text: string): { text: string; cells: number }[] {
  const out: { text: string; cells: number }[] = []
  for (const { segment } of segmenter.segment(text)) {
    let cells = 0
    for (const char of segment) cells = Math.max(cells, codeWidth(char.codePointAt(0)!))
    // An emoji made of several joined ones, or one asked for in colour, is drawn two cells wide
    if (segment.includes("‍") || segment.includes("️")) cells = 2
    out.push({ text: segment, cells })
  }
  return out
}

/** Cells a string takes in the terminal. */
export function cellWidth(text: string): number {
  let cells = 0
  for (const cluster of clusters(text)) cells += cluster.cells
  return cells
}

/** A line without what would break it: line ends and tabs become one space, other control characters go. */
export function oneLine(text: string): string {
  return text.replace(/[\r\n\t]+/g, " ").replace(/[\u0000-\u001f\u007f-\u009f]/g, "")
}

export type Piece = { text: string; kind: string }

/** The end of a line made of pieces, as much as fits `cells`: cut from the left between characters, with … where it
 * was cut. A wide character that would only half fit is left out, so the result may be one cell short. */
export function tailPieces<P extends Piece>(pieces: P[], cells: number): P[] {
  if (cells <= 0) return []
  const total = pieces.reduce((sum, piece) => sum + cellWidth(piece.text), 0)
  if (total <= cells) return pieces.filter((piece) => piece.text)
  let room = cells - 1                    // one cell is the …
  const out: P[] = []
  for (let index = pieces.length - 1; index >= 0 && room > 0; index--) {
    const parts = clusters(pieces[index].text)
    let from = parts.length
    while (from > 0 && parts[from - 1].cells <= room) room -= parts[--from].cells
    const kept = parts.slice(from).map((part) => part.text).join("")
    if (kept) out.unshift({ ...pieces[index], text: kept })
    if (from > 0) break
  }
  // The cut may leave a space in front: the … stands against the first word
  if (out.length) out[0] = { ...out[0], text: out[0].text.replace(/^\s+/, "") }
  const first = out.find((piece) => piece.text) ?? pieces[pieces.length - 1]
  return [{ ...first, text: "…" }, ...out.filter((piece) => piece.text)]
}

/** The end of a string that fits `cells`. */
export function tail(text: string, cells: number): string {
  return tailPieces([{ text, kind: "" }], cells).map((piece) => piece.text).join("")
}

/** The start of a string that fits `cells`, with … when it was cut. */
export function head(text: string, cells: number): string {
  if (cells <= 0) return ""
  if (cellWidth(text) <= cells) return text
  let room = cells - 1, out = ""
  for (const part of clusters(text)) {
    if (part.cells > room) break
    room -= part.cells
    out += part.text
  }
  return out.replace(/\s+$/, "") + "…"
}

/** A recording's length as the bar shows it: 0:07, 1:05. */
export function clock(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`
}
