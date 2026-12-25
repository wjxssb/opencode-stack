// Which key press is the voice key's own. A command of the host can be run while another key is being handled
// (Enter on /voice, Enter in the palette), and then carries that key's event: only a press of the command's own
// shortcut counts as the user asking for the microphone (keys.test.ts checks these).

export type Stroke = { name: string; ctrl: boolean; alt: boolean; shift: boolean; super: boolean }

const NAMES: Record<string, string> = { enter: "return", esc: "escape", pgup: "pageup", pgdn: "pagedown", pgdown: "pagedown", del: "delete", " ": "space" }

/** The last stroke of a shortcut as it is written: "alt+v", "ctrl+x v" (after a leader), "Alt+V". */
export function strokeOf(shortcut: string): Stroke | undefined {
  const last = shortcut.trim().split(/\s+/).pop()
  if (!last) return undefined
  const parts = last === "+" ? ["+"] : last.split("+").map((part) => part.toLowerCase())
  const name = parts.pop() || "+"
  const has = (...names: string[]) => parts.some((part) => names.includes(part))
  if (parts.some((part) => !["ctrl", "control", "alt", "meta", "option", "shift", "super", "cmd"].includes(part))) return undefined
  return { name: NAMES[name] ?? name, ctrl: has("ctrl", "control"), alt: has("alt", "meta", "option"), shift: has("shift"), super: has("super", "cmd") }
}

/** Whether a key event is a press of one of the shortcuts. */
export function pressed(event: unknown, shortcuts: readonly string[]): boolean {
  if (!event || typeof event !== "object") return false
  const e = event as Record<string, unknown>
  if (typeof e.name !== "string" || e.eventType === "release") return false
  const name = NAMES[e.name.toLowerCase()] ?? e.name.toLowerCase()
  return shortcuts.some((shortcut) => {
    const stroke = strokeOf(shortcut)
    return Boolean(stroke) && stroke!.name === name && stroke!.ctrl === Boolean(e.ctrl) && stroke!.alt === Boolean(e.meta || e.option)
      && stroke!.shift === Boolean(e.shift) && stroke!.super === Boolean(e.super)
  })
}
