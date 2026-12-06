// What stands in the prompt box's bottom line for the voice input, without the terminal: the symbol, how wide the
// ripple is, the few quiet words beside it, and how many cells all of it takes (bar.tsx draws; row.test.ts checks).
//
//   Build · model …                                   …再看 trace 里的  ⠂⠆⡇⡇⡇⠆⠂  ∿
//                 the words that may still change ┘           the ripple ┘    └ the symbol, at the box's inner edge
import type { Piece } from "./client"
import { cellWidth, head, oneLine, tailPieces } from "./text"
import type { Snapshot } from "./voice"
import type { Glyphs } from "./wave"

/** The symbol where the terminal draws no pictures (GNOME Terminal, VTE …): one refined glyph, a bold sine wave in the
 * state's colour, sitting on the text line like a letter (2026-11-12, the user on the block bars of 0.4.7: "终端的重新
 * 设计 高级 审美精致"). Chosen among 16 candidates at real size in the user's fonts (evidence/plain-0.4.8/): it says
 * "audio", needs one cell and no fallback blocks, and unlike a dot it cannot be read as "recording" when it is red.
 * Only where the terminal can be trusted with nothing but ASCII (the Linux console, a locale that is not UTF-8): ~. */
export const PLAIN_SYMBOL = "∿"
export function symbolOf(glyphs: Glyphs): string {
  return glyphs === "ascii" ? "~" : PLAIN_SYMBOL
}
/** Cells the symbol takes as a picture (kitty): about two cells of ink, centred in three. */
export const PICTURE_CELLS = 3

/** Cells of the ripple in a line of `max` cells beside a symbol of `symbol` cells: an odd number (it has a middle),
 * smaller in a narrow box, none where there is no room for it. */
export function rippleCells(max: number, symbol: number): number {
  const room = max - 1 - symbol - 2 - 2
  return room >= 24 ? 9 : room >= 9 ? 7 : room >= 5 ? 5 : 0      // 0.4.8: calmer, a little shorter
}

/** Cells left for the words: the line without its margin, the symbol, the ripple and the gaps between them. */
export function wordRoom(max: number, symbol: number, ripple: number): number {
  return Math.max(0, max - 1 - symbol - 2 - (ripple ? ripple + 2 : 0))
}

export type Word = { text: string; kind: "state" | "draft" | "partial" | "final" | "hint" | "trouble" }

/** The words beside the symbol, fitted to `room` cells and read right-aligned against the ripple.
 * Idle: what just happened, if anything. Listening: the state in a word (opening the microphone, finishing, text from
 * the fallback model) and the words that may still change, their end kept in view; the state's word gives way first. */
export function words(snap: Snapshot, room: number): Word[] {
  if (room <= 0) return []
  if (snap.phase === "idle") {
    // What just happened. The V100's state is the symbol's colour, never words (2026-11-12, the user: "这个变红就行，
    // 不需要那么多文字")
    if (!snap.message) return []
    return [{ text: head(oneLine(snap.message), room), kind: snap.trouble ? "trouble" : "hint" }]
  }
  const state = snap.phase === "arming" ? "正在打开麦克风" : snap.phase === "finalising" ? "转写中" : ""
  const tail: Piece[] = snap.tail.map((piece) => ({ ...piece, text: oneLine(piece.text) })).filter((piece) => piece.text)
  if (!tail.length) return state && cellWidth(state) <= room ? [{ text: state, kind: "state" }] : []
  if (room < 6) return []                 // a lone … says nothing
  const width = tail.reduce((sum, piece) => sum + cellWidth(piece.text), 0)
  if (state && cellWidth(state) + 2 + width <= room) return [{ text: state + "  ", kind: "state" }, ...tail]
  return tailPieces(tail, room)
}

export type Plan = { words: Word[]; ripple: number; width: number }

/** What the line holds, right to left: the symbol at the edge, the ripple while it listens, the words; and the cells
 * it takes with a one-cell margin on its left (which is all it covers of the line's own text). Never wider than `max`. */
export function plan(snap: Snapshot, max: number, symbol: number): Plan {
  const ripple = snap.phase === "idle" ? 0 : rippleCells(max, symbol)
  const said = words(snap, wordRoom(max, symbol, ripple))
  const wide = said.reduce((sum, word) => sum + cellWidth(word.text), 0)
  return { words: said, ripple, width: Math.min(max, 1 + (wide ? wide + 2 : 0) + (ripple ? ripple + 2 : 0) + symbol) }
}

export type Cover = { cells: number; cut: boolean }

/** How much of the box's bottom line the voice input's part covers, from the right. The line has words of its own
 * (the agent and the model). What fits beside them, with a cell between, stands beside them. The quiet symbol alone
 * may cut into them, and says so with … where it cuts. Anything more takes the whole line while it is shown: half a
 * word of the line's own next to the voice's words reads as neither. */
export function cover(width: number, max: number, free: number, quiet: boolean, symbol: number): Cover {
  if (width <= free) return { cells: width, cut: false }
  if (quiet) return { cells: Math.min(max, symbol + 2), cut: true }
  return { cells: max, cut: false }
}
