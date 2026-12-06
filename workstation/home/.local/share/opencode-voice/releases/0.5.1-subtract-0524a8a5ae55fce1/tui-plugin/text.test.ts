import { describe, expect, test } from "bun:test"
import { cellWidth, clock, clusters, head, oneLine, tail, tailPieces } from "./text"

describe("cells", () => {
  test("Chinese counts two, Latin one, marks none", () => {
    expect(cellWidth("abc")).toBe(3)
    expect(cellWidth("语音")).toBe(4)
    expect(cellWidth("把 media-analysis 的模型换到 Debian 的 V100 上，")).toBe(48)
    expect(cellWidth("é")).toBe(1)
    expect(cellWidth("，。？！")).toBe(8)
    expect(cellWidth("한국어")).toBe(6)
    expect(cellWidth("…●■✕↑")).toBe(5)
    expect(cellWidth("")).toBe(0)
  })
  test("an emoji with its joiners is one thing of two cells", () => {
    expect(clusters("👩‍💻")).toEqual([{ text: "👩‍💻", cells: 2 }])
    expect(cellWidth("a👍b")).toBe(4)
  })
  test("a line stays one line", () => {
    expect(oneLine("第一行\n第二行\t尾\u0007")).toBe("第一行 第二行 尾")
  })
})

describe("the end of the live text", () => {
  test("what fits is left alone", () => {
    expect(tail("换到 V100 上", 12)).toBe("换到 V100 上")
    expect(tail("换到 V100 上", 30)).toBe("换到 V100 上")
  })
  test("cut from the left by cells, never through a Chinese character", () => {
    const text = "把模型换到 Debian 的 V100 上"
    for (let cells = 1; cells < cellWidth(text); cells++) {
      const cut = tail(text, cells)
      expect(cellWidth(cut)).toBeLessThanOrEqual(cells)
      expect(cellWidth(cut)).toBeGreaterThanOrEqual(Math.max(1, cells - 2))      // a half-fitting wide one, or a space
      expect(cut.startsWith("…")).toBe(true)
      expect(text.endsWith(cut.slice(1))).toBe(true)
    }
    expect(tail(text, 9)).toBe("…V100 上")
    expect(tail(text, 10)).toBe("…V100 上")        // 的 would need two more
    expect(tail(text, 12)).toBe("…的 V100 上")
    expect(tail("语音", 0)).toBe("")
  })
  test("pieces keep their kind, and the … takes the kind of what it stands against", () => {
    const pieces = [{ text: "先跑一遍 checkpoint，", kind: "final" }, { text: "再看 trace 里的", kind: "partial" }]
    expect(tailPieces(pieces, 80)).toEqual(pieces)
    expect(tailPieces(pieces, 15)).toEqual([{ text: "…", kind: "partial" }, { text: "看 trace 里的", kind: "partial" }])
    expect(tailPieces(pieces, 24)).toEqual([{ text: "…", kind: "final" }, { text: "kpoint，", kind: "final" },
      { text: "再看 trace 里的", kind: "partial" }])
    expect(tailPieces([{ text: "", kind: "final" }, { text: "好", kind: "partial" }], 10)).toEqual([{ text: "好", kind: "partial" }])
  })
  test("the start of a line, for a reason that is too long", () => {
    expect(head("没有找到麦克风", 20)).toBe("没有找到麦克风")
    expect(head("没有找到麦克风", 9)).toBe("没有找到…")
    expect(head("no microphone here", 8)).toBe("no micr…")
  })
})

test("the clock", () => {
  expect(clock(0)).toBe("0:00")
  expect(clock(7_400)).toBe("0:07")
  expect(clock(65_000)).toBe("1:05")
  expect(clock(299_999)).toBe("4:59")
  expect(clock(-5)).toBe("0:00")
})
