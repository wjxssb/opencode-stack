// Which colour the symbol has, without the terminal (bar.tsx draws it; v100.test.ts checks this).

export type SymbolState = "off" | "opening" | "on" | "red" | "flash"
export type Tint = "muted" | "text" | "opening" | "lit" | "litOver" | "red" | "redOver" | "redFlash"

/** The symbol's state: lit while it listens, red while the V100 cannot be used (one red for every reason; the user:
 * "这个变红就行，不需要那么多文字"), flashing once when a start was refused, quiet otherwise. */
export function symbolState(snap: { phase: string; v100?: string }, flash = false): SymbolState {
  if (snap.phase === "arming") return "opening"
  if (snap.phase !== "idle") return "on"
  if (snap.v100) return flash ? "flash" : "red"
  return "off"
}

/** The tint for a state, under the pointer or not. */
export function tintOf(state: SymbolState, over: boolean): Tint {
  if (state === "on") return over ? "litOver" : "lit"
  if (state === "opening") return "opening"
  if (state === "flash") return "redFlash"
  if (state === "red") return over ? "redOver" : "red"
  return over ? "text" : "muted"
}

/** The red: the theme's own error colour, which every theme makes readable on its own surfaces. */
export const redOf = (theme: { text: { feedback: { error: { base: unknown } } } }) => theme.text.feedback.error.base
