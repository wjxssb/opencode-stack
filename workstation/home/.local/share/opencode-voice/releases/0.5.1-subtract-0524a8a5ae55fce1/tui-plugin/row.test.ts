import { describe, expect, test } from "bun:test"
import { cover, PICTURE_CELLS, plan, rippleCells, symbolOf, wordRoom, words } from "./row"
import { cellWidth } from "./text"
import type { Snapshot } from "./voice"

const snap = (more: Partial<Snapshot>): Snapshot => ({ phase: "recording", live: true, open: true, levels: [], tail: [], ...more })
const text = (list: { text: string }[]) => list.map((word) => word.text).join("")
test("the symbol in characters: one bold sine wave; ~ only where ASCII must do; never braille, never blocks", () => {
  expect(symbolOf("braille")).toBe("∿")
  expect(cellWidth(symbolOf("braille"))).toBe(1)
  expect(symbolOf("ascii")).toBe("~")
  expect(/[\u2800-\u28ff\u2580-\u259f\u{1fb00}-\u{1fbff}]/u.test(symbolOf("braille"))).toBe(false)
  expect(PICTURE_CELLS).toBe(3)
})
test("the ripple has a middle, and gets smaller with the box", () => {
  expect([111, 71, 36, 35, 24, 23, 19, 16].map((max) => rippleCells(max, 7))).toEqual([9, 9, 9, 7, 7, 7, 5, 0])
  expect(rippleCells(23, 4)).toBe(7)
  expect(wordRoom(111, 7, 13)).toBe(111 - 1 - 7 - 2 - 15)
  expect(wordRoom(23, 7, 9)).toBe(2)
  expect(wordRoom(8, 7, 0)).toBe(0)
})

describe("the words beside the symbol", () => {
  test("idle says nothing, or what just happened", () => {
    expect(words(snap({ phase: "idle", live: false }), 40)).toEqual([])
    expect(words(snap({ phase: "idle", message: "按 alt+v 开始" }), 40)).toEqual([{ text: "按 alt+v 开始", kind: "hint" }])
    expect(words(snap({ phase: "idle", message: "麦克风不可用：没有默认麦克风", trouble: true }), 40)).toEqual([{ text: "麦克风不可用：没有默认麦克风", kind: "trouble" }])
    expect(words(snap({ phase: "idle", message: "麦克风不可用：没有默认麦克风", trouble: true }), 12)).toEqual([{ text: "麦克风不可…", kind: "trouble" }])
  })
  test("listening with nothing uncertain says only the state, if there is one", () => {
    expect(words(snap({}), 40)).toEqual([])
    expect(words(snap({ phase: "arming", open: false }), 40)).toEqual([{ text: "正在打开麦克风", kind: "state" }])
    expect(words(snap({ phase: "finalising", live: false }), 40)).toEqual([{ text: "转写中", kind: "state" }])
    expect(words(snap({ phase: "arming" }), 6)).toEqual([])
  })
  test("the words that may still change follow the state's word; cramped, the state's word goes first, then the words' start", () => {
    const tail = [{ text: "先跑一遍 check point ", kind: "draft" as const }, { text: "再看 trace 里的", kind: "partial" as const }]
    expect(words(snap({ tail }), 60)).toEqual(tail)
    expect(words(snap({ tail, phase: "arming" }), 60)).toEqual([{ text: "正在打开麦克风  ", kind: "state" }, ...tail])
    expect(words(snap({ tail, phase: "arming" }), 38)).toEqual(tail)
    expect(text(words(snap({ tail }), 20))).toBe("…int 再看 trace 里的")
    expect(words(snap({ tail, phase: "finalising" }), 60)[0]).toEqual({ text: "转写中  ", kind: "state" })
    for (let room = 1; room < 40; room++) expect(cellWidth(text(words(snap({ tail, phase: "arming" }), room)))).toBeLessThanOrEqual(room)
    expect(words(snap({ tail }), 5)).toEqual([])
  })
  test("never more than one line", () => {
    expect(text(words(snap({ tail: [{ text: "第一行\n第二行", kind: "partial" }] }), 40))).toBe("第一行 第二行")
  })
})

describe("the cells it takes in the box's bottom line", () => {
  test("idle: the symbol and one cell of margin, whatever the box", () => {
    for (const max of [111, 71, 35, 23]) expect(plan(snap({ phase: "idle", live: false }), max, 7)).toEqual({ words: [], ripple: 0, width: 8 })
    expect(plan(snap({ phase: "idle", live: false }), 23, 4).width).toBe(5)
  })
  test("listening: the ripple beside the symbol, the words beside the ripple, never wider than the line", () => {
    expect(plan(snap({}), 111, 7)).toEqual({ words: [], ripple: 9, width: 1 + 9 + 2 + 7 })
    const tail = [{ text: "再看 trace 里的", kind: "partial" as const }]
    expect(plan(snap({ tail }), 111, 7)).toEqual({ words: tail, ripple: 9, width: 1 + 15 + 2 + 9 + 2 + 7 })
    expect(plan(snap({ tail }), 23, 7)).toEqual({ words: [], ripple: 7, width: 17 })          // no room for words beside it
    for (const max of [111, 71, 35, 23, 12, 8]) {
      const long = plan(snap({ tail: [{ text: "把 media-analysis 的模型换到 Debian 的 V100 上然后给 OpenCode 加上语音输入先跑一遍", kind: "draft" }], phase: "arming" }), max, 7)
      expect(long.width).toBeLessThanOrEqual(max)
      expect(1 + (long.words.length ? cellWidth(text(long.words)) + 2 : 0) + (long.ripple ? long.ripple + 2 : 0) + 7).toBe(long.width)
    }
  })
  test("a few words about what happened stand beside the quiet symbol", () => {
    expect(plan(snap({ phase: "idle", message: "没有语音识别服务", trouble: true }), 71, 7)).toEqual({ words: [{ text: "没有语音识别服务", kind: "trouble" }], ripple: 0, width: 1 + 16 + 2 + 7 })
  })
})

test("what it covers of the line's own words: nothing when it fits beside them; the quiet symbol cuts with …; anything more takes the line", () => {
  expect(cover(8, 111, 64, true, 7)).toEqual({ cells: 8, cut: false })              // 120 columns, idle
  expect(cover(40, 111, 64, false, 7)).toEqual({ cells: 40, cut: false })           // … recording, with words
  expect(cover(8, 35, 3, true, 7)).toEqual({ cells: 9, cut: true })                 // 44 columns, idle: the model's name is cut
  expect(cover(36, 71, 24, false, 7)).toEqual({ cells: 71, cut: false })            // 80 columns, a hint: the whole line
  expect(cover(19, 23, 0, false, 7)).toEqual({ cells: 23, cut: false })             // 28 columns, recording
  expect(cover(8, 8, 0, true, 7)).toEqual({ cells: 8, cut: true })
})
