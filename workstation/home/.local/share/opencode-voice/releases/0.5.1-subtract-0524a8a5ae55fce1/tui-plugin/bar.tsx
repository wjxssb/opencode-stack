// What the voice input draws, inside the prompt box at the right end of its bottom line (2026-11-12, the user on the row
// under the box: "这个应该出现在对话框里，而不是单独分出来"; on the symbol, with a picture of it: "音频输入应该长类似这样";
// on 0.4.7: "还是太大了 … 保留kitty的变小精致，然后终端的重新设计 高级 审美精致"):
//
//   kitty:            Build · model …                    …再看 trace 里的  ıııIIIııı  ıIlIı      (pictures)
//   other terminals:  Build · model …                    …再看 trace 里的  ⠂⠆⡇⡇⡇⠆⠂  ∿
//
// The symbol is the one control: quiet when nothing is recorded, lit in the theme's accent while the voice is recorded
// and turned into text; a click on it, or the voice key, starts and stops. While the V100 cannot be used (loading, too
// hot, lost, taken by a vision job, the service out of reach) it is red, without words, and does not start; it turns
// quiet again by itself when the V100 is back. While it is lit a ripple breathes beside it (the voice's level now in its
// middle, spreading to both sides and fading), and left of that stand, quietly, the words that may still change and at
// most one word about the state.
//
// Each medium has its own best form (the "alike" rule of 0.4.5-0.4.7 is dropped):
//   kitty   the mark at text size: five round-capped bars (1 : 2 : 3.2), 2 px wide at 18 px rows, the tallest 64 % of
//           the row, on the text's optical middle, drawn supersampled (pixels.ts); the ripple thin bars, calm.
//   others  one bold sine wave ∿ in the state's colour, a glyph on the text line (row.ts); the ripple the braille line.
// Colours are the theme's tokens and opaque mixes of them; the box's surface is the only fill.
import { createMemo, createSignal, Index, onCleanup, Show } from "solid-js"
import { NativeImage, NativeImagePool, RGBA, TextAttributes } from "@opentui/core"
import { glyphBars, MIDDLE, paintSmooth, rippleGeometry, rippleGlyphBars, type Rgb } from "./pixels"
import { PICTURE_CELLS, type Plan, type Word } from "./row"
import { redOf, symbolState, tintOf, type SymbolState } from "./tints"
import { fan, runs, spread, toneAt, type Glyphs, type Tone } from "./wave"
import type { Snapshot } from "./voice"

type Theme = any
export type CellSize = { width: number; height: number }

/** An opaque colour between two: `share` of the second. */
export function mix(a: RGBA, b: RGBA, share: number): RGBA {
  return RGBA.fromValues(a.r + (b.r - a.r) * share, a.g + (b.g - a.g) * share, a.b + (b.b - a.b) * share, 1)
}
const rgb = (colour: RGBA): Rgb => [Math.round(colour.r * 255), Math.round(colour.g * 255), Math.round(colour.b * 255)]

/** The colours from the theme's tokens, on the surface of the prompt box. */
export function palette(theme: Theme, surface: RGBA) {
  const lit: RGBA = theme.hue.accent[100]
  return {
    text: theme.text.base as RGBA,
    near: mix(theme.text.base, theme.text.muted, 0.55),
    muted: theme.text.muted as RGBA,
    faint: mix(theme.text.muted, surface, 0.45),
    lit,
    litOver: mix(lit, theme.text.base, 0.35),
    opening: mix(lit, surface, 0.5),
    // The V100 cannot be used: the symbol is red, the theme's error colour (2026-11-12, the user: "这个变红就行"); a
    // little lighter under the pointer, and lighter still for the one flash of a refused start
    red: redOf(theme) as RGBA,
    redOver: mix(redOf(theme) as RGBA, theme.text.base, 0.25),
    redFlash: mix(redOf(theme) as RGBA, theme.text.base, 0.6),
    warning: theme.text.feedback.warning.base as RGBA,
  }
}
type Palette = ReturnType<typeof palette>
type State = SymbolState

/** Pictures no longer shown are let go a moment later (the renderer may still be drawing them). */
function later(images: { dispose(): void }[]) {
  if (images.length) setTimeout(() => { for (const image of images) { try { image.dispose() } catch {} } }, 1500)
}

/** Colours of a picture under a dialog: the host darkens every cell behind a dialog by scaling its colours (ui/dim.tsx,
 * shade 150/255); a picture is not a cell, so it is drawn darker by the same share instead. */
const scaled = (colour: Rgb, keep: number): Rgb => [Math.round(colour[0] * keep), Math.round(colour[1] * keep), Math.round(colour[2] * keep)]
/** How much of its colour a picture keeps while a dialog has the screen. */
export const UNDER_DIALOG = 1 - 150 / 255

/** The size of a picture `cells` cells wide and one row high, in whole pixels. */
const pixelsOf = (cells: number, cell: CellSize) => [Math.max(cells, Math.round(cells * cell.width)), Math.max(4, Math.round(cell.height))] as const

/** The symbol as a picture (kitty): the mark at text size, five round-capped bars on the text's optical middle
 * (pixels.ts glyphBars), drawn smooth; one picture per tint, made when the cell size, the theme or the dimming
 * changes, and only switched between. */
function SymbolPicture(props: { cell: CellSize; colours: Palette; surface: RGBA; tint: keyof Palette; keep: number; middle: number }) {
  let made: NativeImage[] = []
  const size = createMemo(() => pixelsOf(PICTURE_CELLS, props.cell), undefined, { equals: (a, b) => a[0] === b[0] && a[1] === b[1] })
  const tints = createMemo(() => {
    later(made)
    const [width, height] = size(), keep = props.keep
    const ground = scaled(rgb(props.surface), keep)             // the box's surface: the picture is opaque
    const picture = (colour: RGBA) => NativeImage.fromRgba(paintSmooth(width, height, glyphBars(width, height, scaled(rgb(colour), keep), props.middle), ground), width, height)
    const set: Record<string, NativeImage> = {}
    for (const name of ["muted", "text", "opening", "lit", "litOver", "red", "redOver", "redFlash"] as const) set[name] = picture(props.colours[name])
    made = Object.values(set)
    return set
  })
  onCleanup(() => later(made))
  return <image source={tints()[props.tint]} width={PICTURE_CELLS} height={1} fit="fill" protocol="auto" />
}

/** The one control. off: nothing is recorded. opening: the microphone is being opened. on: recording, or turning the
 * last words into text. red: the V100 cannot be used. A picture in kitty; elsewhere one bold glyph (row.ts). */
function Symbol(props: { symbol: string; state: State; colours: Palette; surface: RGBA; cell?: CellSize; keep: number; middle: number; onPress: (event: unknown) => void }) {
  const [over, setOver] = createSignal(false)
  const tint = (): keyof Palette => tintOf(props.state, over())
  return (
    <box flexShrink={0} height={1} onMouseOver={() => setOver(true)} onMouseOut={() => setOver(false)}
      onMouseUp={(event: any) => { event?.stopPropagation?.(); props.onPress(event) }}>
      <Show when={props.cell} fallback={<text fg={props.colours[tint()]} attributes={TextAttributes.BOLD} wrapMode="none">{props.symbol}</text>}>
        <SymbolPicture cell={props.cell!} colours={props.colours} surface={props.surface} tint={tint()} keep={props.keep} middle={props.middle} />
      </Show>
    </box>
  )
}

/** The ripple's bars now: one per bar of `count`, its level and its tone. */
function rippleNow(snap: Snapshot, count: number) {
  const half = (count - 1) >> 1
  // Ticks, all alike, before the first sample and while the last words are turned into text
  return fan(snap.phase === "recording" ? snap.levels : [], count).map((bar) => ({ level: bar.level, distance: bar.distance, tone: toneAt({ level: bar.level, age: bar.distance }, half) }))
}
const toneColour = (colours: Palette, kind: Tone) => kind === "line" ? colours.faint : kind === "voice" ? colours.text : kind === "old" ? colours.near : colours.muted

/** The ripple as a picture (kitty): thin bars, a few pixels apart, at most 60 % of the symbol's tallest, breathing
 * from the middle outwards; at most twenty frames a second. */
function RipplePicture(props: { snap: Snapshot; cells: number; cell: CellSize; colours: Palette; surface: RGBA; keep: number; middle: number }) {
  const size = createMemo(() => pixelsOf(props.cells, props.cell), undefined, { equals: (a, b) => a[0] === b[0] && a[1] === b[1] })
  let pools: NativeImagePool[] = []
  const pool = createMemo(() => {
    later(pools)
    const made = new NativeImagePool({ width: size()[0], height: size()[1], capacity: 6 })
    pools = [made]
    return made
  })
  onCleanup(() => later(pools))
  // The pool lends a picture for each frame; the one before the one before is given back (the renderer holds its own
  // share of what it is drawing)
  let last: NativeImage | undefined, before: NativeImage | undefined
  onCleanup(() => later([last, before].filter(Boolean) as NativeImage[]))
  const frame = createMemo(() => {
    const [width, height] = size(), keep = props.keep
    const bars = rippleNow(props.snap, rippleGeometry(width, height).count)
    const pixels = paintSmooth(width, height, rippleGlyphBars(width, height, bars.map((bar) => bar.level), bars.map((bar) => scaled(rgb(toneColour(props.colours, bar.tone)), keep)), props.middle),
      scaled(rgb(props.surface), keep), 4)
    const made = pool().publishRgba(pixels)
    if (!made) return last                                 // a full pool keeps the picture before
    try { before?.dispose() } catch {}
    before = last
    last = made
    return last
  })
  return <image source={frame()} width={props.cells} height={1} fit="fill" protocol="auto" />
}

/** The ripple in characters: the braille line the user chose in 0.2.0 ("这个波纹不错"), one dot column a cell (silence
 * ⠂, a voice ⠆, a loud one ⡇), quieter away from the middle; . : | where only ASCII will do. */
function Ripple(props: { snap: Snapshot; cells: number; glyphs: Glyphs; colours: Palette }) {
  const levels = () => (props.snap.phase === "recording" ? props.snap.levels : [])
  const half = () => (props.cells - 1) >> 1
  const parts = createMemo(() => runs(spread(levels(), props.cells, props.glyphs === "ascii" ? "ascii" : "braille"), (cell) => toneAt(cell, half())))
  return (
    <text wrapMode="none" flexShrink={0} width={props.cells}>
      <Index each={parts()}>{(run) => <span style={{ fg: toneColour(props.colours, run().tone) }}>{run().text}</span>}</Index>
    </text>
  )
}

/** The voice input's part of the prompt box's bottom line, its right end at the box's inner edge: the words, the
 * ripple and the symbol. It fills the cells it is given with the box's surface. */
export function Inbox(props: {
  snap: Snapshot
  plan: Plan
  /** It cuts into the line's own words: an … stands where it does. */
  cut?: boolean
  /** A start was just refused: the red symbol flashes once. */
  flash?: boolean
  glyphs: Glyphs
  /** The symbol in characters, where no pictures are drawn. */
  symbol: string
  /** Where the text's optical middle is in a row (a share of its height), for the pictures. */
  middle?: number
  /** The size of a cell in pixels where the terminal draws pictures: the symbol and the ripple are pictures. */
  cell?: CellSize
  /** A dialog has the screen: pictures are drawn as dark as the cells around them. */
  dimmed?: boolean
  theme: Theme
  surface: RGBA
  onPress: (event: unknown) => void
}) {
  const colours = createMemo(() => palette(props.theme, props.surface))
  const keep = () => (props.dimmed ? UNDER_DIALOG : 1)
  // The open segment's words: its stable start quiet, the rest that may still change fainter
  const wordColour = (kind: Word["kind"]) => kind === "trouble" ? colours().warning : kind === "partial" ? colours().faint : colours().muted
  return (
    <box width="100%" height={1} flexDirection="row" backgroundColor={props.surface}>
      <Show when={props.cut}><text fg={colours().muted} flexShrink={0}>…</text></Show>
      <box flexGrow={1} flexShrink={1} minWidth={0} />
      <Show when={props.plan.words.length > 0}>
        <text wrapMode="none" flexShrink={0}>
          <Index each={props.plan.words}>{(word) => <span style={{ fg: wordColour(word().kind) }}>{word().text}</span>}</Index>
        </text>
        <box width={2} flexShrink={0} />
      </Show>
      <Show when={props.plan.ripple > 0}>
        <box width={props.plan.ripple} height={1} flexShrink={0}>
          <Show when={props.cell} fallback={<Ripple snap={props.snap} cells={props.plan.ripple} glyphs={props.glyphs} colours={colours()} />}>
            <RipplePicture snap={props.snap} cells={props.plan.ripple} cell={props.cell!} colours={colours()} surface={props.surface} keep={keep()} middle={props.middle ?? MIDDLE} />
          </Show>
        </box>
        <box width={2} flexShrink={0} />
      </Show>
      <Symbol symbol={props.symbol} state={symbolState(props.snap, props.flash)}
        colours={colours()} surface={props.surface} cell={props.cell} keep={keep()} middle={props.middle ?? MIDDLE} onPress={props.onPress} />
    </box>
  )
}
