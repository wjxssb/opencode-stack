import { expect, test } from "bun:test"
import { pressed, strokeOf } from "./keys"

test("a shortcut's last stroke", () => {
  expect(strokeOf("alt+v")).toEqual({ name: "v", ctrl: false, alt: true, shift: false, super: false })
  expect(strokeOf("ctrl+x v")).toEqual({ name: "v", ctrl: false, alt: false, shift: false, super: false })
  expect(strokeOf("Ctrl+Shift+Enter")).toEqual({ name: "return", ctrl: true, alt: false, shift: true, super: false })
  expect(strokeOf("space")?.name).toBe("space")
  expect(strokeOf("f8")?.name).toBe("f8")
  expect(strokeOf("")).toBeUndefined()
  expect(strokeOf("hyper+v")).toBeUndefined()
})
test("only a press of the voice key itself counts", () => {
  const altV = { name: "v", meta: true, ctrl: false, shift: false, sequence: "\u001bv" }
  expect(pressed(altV, ["alt+v"])).toBe(true)
  expect(pressed({ ...altV, meta: false, option: true }, ["alt+v"])).toBe(true)
  expect(pressed(altV, ["ctrl+space", "alt+v"])).toBe(true)
  expect(pressed({ name: "v", ctrl: false, meta: false, sequence: "v" }, ["ctrl+x v"])).toBe(true)
  // Enter on /voice or in the palette runs the command with Enter's event: not the voice key
  expect(pressed({ name: "return", sequence: "\r" }, ["alt+v"])).toBe(false)
  expect(pressed({ name: "v", sequence: "v" }, ["alt+v"])).toBe(false)
  expect(pressed({ ...altV, ctrl: true }, ["alt+v"])).toBe(false)
  expect(pressed({ ...altV, eventType: "release" }, ["alt+v"])).toBe(false)
  expect(pressed(undefined, ["alt+v"])).toBe(false)
  expect(pressed("voice.toggle", ["alt+v"])).toBe(false)
  expect(pressed(altV, [])).toBe(false)
  expect(pressed({ name: "enter" }, ["return"])).toBe(true)
  expect(pressed({ name: "space", sequence: " " }, ["space"])).toBe(true)
})
