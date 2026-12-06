import { describe, expect, test } from "bun:test"
import { cellsFor, keyFor, screenPoint } from "./logic"

describe("keys in the full view", () => {
  test("plain Esc leaves the view and is not sent; Alt+Esc sends Esc to the window", () => {
    expect(keyFor({ name: "escape", sequence: "\u001b" })).toBeUndefined()
    expect(keyFor({ name: "escape", meta: true })).toEqual({ key: "Escape" })
  })
  test("named keys and chords get the screen's names", () => {
    expect(keyFor({ name: "return", sequence: "\r" })).toEqual({ key: "Return" })
    expect(keyFor({ name: "tab", shift: true })).toEqual({ key: "shift+Tab" })
    expect(keyFor({ name: "c", ctrl: true, sequence: "c" })).toEqual({ key: "ctrl+c" })
    expect(keyFor({ name: "pageup" })).toEqual({ key: "Prior" })
    expect(keyFor({ name: "f5" })).toEqual({ key: "F5" })
    expect(keyFor({ name: "left", ctrl: true, meta: true })).toEqual({ key: "ctrl+alt+Left" })
  })
  test("printable text of any script is typed as it is", () => {
    expect(keyFor({ name: "b", shift: true, sequence: "B" })).toEqual({ text: "B" })
    expect(keyFor({ name: "", sequence: "你" })).toEqual({ text: "你" })
    expect(keyFor({ name: "?", sequence: "?" })).toEqual({ text: "?" })
    expect(keyFor({ name: "", sequence: "\u0003" })).toBeUndefined()
  })
})

describe("where a click lands", () => {
  test("a cell is its middle on the agent screen, whatever the picture's place in the terminal", () => {
    // 192 x 54 cells showing 1920 x 1080: each cell is 10 x 20 screen pixels
    expect(screenPoint([0, 1], [0, 1], [192, 54], [1920, 1080])).toEqual([5, 10])
    expect(screenPoint([96 + 7, 27 + 1], [7, 1], [192, 54], [1920, 1080])).toEqual([965, 550])
    expect(screenPoint([500, 500], [0, 0], [192, 54], [1920, 1080])).toEqual([1919, 1079])
  })
  test("a picture takes the cells it has pixels for, inside the room it is given", () => {
    expect(cellsFor([1920, 1080], { width: 8, height: 17.7 }, [195, 46])).toEqual([181, 46])
    expect(cellsFor([400, 225], { width: 8, height: 16 }, [38, 40])).toEqual([38, 11])
    expect(cellsFor([160, 90], { width: 8, height: 18 }, [38, 40])).toEqual([20, 5])
  })
})
