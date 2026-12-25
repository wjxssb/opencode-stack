// What the agent-screen plugin works out without the terminal: key names, where a cell lies on the screen, and a
// picture's size in cells (tui.tsx draws; logic.test.ts checks these).

const NAMED: Record<string, string> = {
  return: "Return", enter: "Return", tab: "Tab", backspace: "BackSpace", delete: "Delete", insert: "Insert", space: "space",
  up: "Up", down: "Down", left: "Left", right: "Right", home: "Home", end: "End", pageup: "Prior", pagedown: "Next",
  escape: "Escape",
}

/** What a key press is called on the agent screen (xdotool's names), or the text it types; undefined: not sent. */
export function keyFor(key: { name?: string; sequence?: string; ctrl?: boolean; meta?: boolean; shift?: boolean; option?: boolean }):
  { key: string } | { text: string } | undefined {
  const name = key.name ?? ""
  const chord = [key.ctrl && "ctrl", (key.meta || key.option) && "alt"].filter(Boolean) as string[]
  if (name === "escape") return key.meta || key.option ? { key: "Escape" } : undefined      // plain Esc leaves the view
  const named = NAMED[name] ?? (/^f\d{1,2}$/.test(name) ? name.toUpperCase() : undefined)
  if (named) return { key: [...chord, key.shift && "shift", named].filter(Boolean).join("+") }
  if (chord.length && name.length === 1) return { key: [...chord, key.shift && "shift", name].filter(Boolean).join("+") }
  const typed = key.sequence ?? ""
  // Printable text (any script) is typed as it is: its case and symbols are already in it.
  if (typed && !/[\u0000-\u001f\u007f]/.test(typed)) return { text: typed }
  return undefined
}

/** Where a terminal cell of the picture lies on the agent screen (the cell's middle). */
export function screenPoint(cell: [number, number], origin: [number, number], cells: [number, number], screen: [number, number]): [number, number] {
  const x = Math.floor(((cell[0] - origin[0] + 0.5) * screen[0]) / cells[0])
  const y = Math.floor(((cell[1] - origin[1] + 0.5) * screen[1]) / cells[1])
  return [Math.max(0, Math.min(screen[0] - 1, x)), Math.max(0, Math.min(screen[1] - 1, y))]
}

/** The sidebar picture's size in cells: the room's whole width at the picture's shape (enlarged if it has fewer pixels),
 * so it ends at the same cell as the row over it; one too tall for the room is as high as the room, and narrower. */
export function fillFor(picture: [number, number], cell: { width: number; height: number }, room: [number, number]): [number, number] {
  if (!(picture[0] > 0 && picture[1] > 0)) return [room[0], 1]
  const rows = (room[0] * cell.width * picture[1]) / picture[0] / cell.height
  if (rows <= room[1]) return [room[0], Math.max(1, Math.round(rows))]
  return [Math.max(1, Math.min(room[0], Math.round((room[1] * cell.height * picture[0]) / picture[1] / cell.width))), room[1]]
}

/** A picture's size in cells: as many as it has pixels for, within the room given. */
export function cellsFor(picture: [number, number], cell: { width: number; height: number }, room: [number, number]): [number, number] {
  const scale = Math.min(1, (room[0] * cell.width) / picture[0], (room[1] * cell.height) / picture[1])
  return [Math.max(1, Math.min(room[0], Math.round((picture[0] * scale) / cell.width))),
    Math.max(1, Math.min(room[1], Math.round((picture[1] * scale) / cell.height)))]
}
