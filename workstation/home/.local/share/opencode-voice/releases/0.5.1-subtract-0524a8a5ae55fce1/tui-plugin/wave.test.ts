import { describe, expect, test } from "bun:test"
import { draw, eased, glyphsFor, Meter, reach, runs, spread, tone, toneAt, WINDOW } from "./wave"
import { join, tone as sound } from "./testing/sound"

describe("levels", () => {
  test("one level per 50 ms, however the samples arrive", () => {
    const pcm = sound(1000, -20)
    expect(new Meter().push(pcm).length).toBe(20)
    const meter = new Meter()
    let count = 0
    for (let at = 0; at < pcm.length; at += 641) count += meter.push(pcm.subarray(at, at + 641)).length     // odd chunks
    expect(count).toBe(20)
    const whole = new Meter().push(pcm).map((l) => l.db.toFixed(3))
    const meter2 = new Meter(), parts: string[] = []
    for (let at = 0; at < pcm.length; at += 333) parts.push(...meter2.push(pcm.subarray(at, at + 333)).map((l) => l.db.toFixed(3)))
    expect(parts).toEqual(whole)
  })
  test("the loudness is dB below full scale", () => {
    const levels = new Meter().push(sound(500, -20, -120))
    for (const level of levels) expect(Math.abs(level.db - -20)).toBeLessThan(0.2)
    expect(new Meter().push(new Uint8Array(WINDOW * 2))[0].db).toBe(-90)
  })
  test("the room's noise stays on the line, speech stands above it", () => {
    const meter = new Meter()
    const quiet = meter.push(sound(2000, undefined, -50))
    expect(quiet.every((l) => l.level === 0 && !l.speech)).toBe(true)
    const speech = meter.push(sound(1000, -22, -50, 7))
    expect(speech.every((l) => l.speech && l.level > 0.8)).toBe(true)
    const after = meter.push(sound(1000, undefined, -50, 9))
    expect(after.slice(1).every((l) => l.level === 0 && !l.speech)).toBe(true)
  })
  test("a quiet microphone and a loud one both fill the height", () => {
    for (const [voice, noise] of [[-46, -68], [-8, -40]] as const) {
      const meter = new Meter()
      meter.push(sound(500, undefined, noise))
      const loud = meter.push(sound(600, voice, noise, 3))
      const half = meter.push(sound(600, voice - 12, noise, 5))
      expect(Math.max(...loud.map((l) => l.level))).toBeGreaterThan(0.9)
      const middle = half.map((l) => l.level).sort()[6]
      expect(middle).toBeGreaterThan(0.15)
      expect(middle).toBeLessThan(0.85)
      expect(meter.push(sound(600, undefined, noise, 11)).slice(1).every((l) => l.level === 0)).toBe(true)
    }
  })
  test("speaking at once is still heard as speech", () => {
    const meter = new Meter()
    const levels = meter.push(join(sound(1500, -25, -55), sound(1000, undefined, -55, 5), sound(500, -25, -55, 9)))
    expect(levels.slice(4, 30).every((l) => l.speech)).toBe(true)
    expect(levels.slice(34, 50).every((l) => !l.speech && l.level === 0)).toBe(true)
    expect(levels.slice(51).every((l) => l.speech)).toBe(true)
  })
  test("noise that grows slowly becomes the room", () => {
    const meter = new Meter()
    meter.push(sound(500, undefined, -60))
    const louder = meter.push(sound(20_000, undefined, -47, 3))
    expect(louder.slice(0, 5).some((l) => l.level > 0)).toBe(true)
    expect(louder.slice(-40).every((l) => l.level === 0 && !l.speech)).toBe(true)
  })
})

describe("drawing", () => {
  test("how far a level reaches from the line", () => {
    expect([0, 0.01, 0.5, 0.51, 1].map((l) => reach(l, 2))).toEqual([0, 1, 1, 2, 2])
    expect([0, 0.1, 0.34, 0.5, 0.67, 0.9, 1].map((l) => reach(l, 6))).toEqual([0, 1, 3, 3, 5, 6, 6])
  })
  test("the ripple: a dotted line, quiet bars of two dots, loud ones of four; the newest on the right", () => {
    const cells = draw([0, 0, 0.5, 0.5, 1, 1, 0, 1], 5, "braille")
    expect(cells.map((c) => c.text).join("")).toBe("⠂⠂⠆⡇⠆")
    expect(cells.map((c) => c.age)).toEqual([8, 6, 4, 2, 0])
    expect(cells.map((c) => c.level)).toEqual([0, 0, 0.5, 1, 1])
  })
  test("a short history starts as the line", () => {
    expect(draw([1], 4, "braille").map((c) => c.text).join("")).toBe("⠂⠂⠂⠆")
    expect(draw([], 3, "braille").map((c) => c.text).join("")).toBe("⠂⠂⠂")
    expect(draw([1, 1], 0, "braille")).toEqual([])
  })
  test("blocks and plain characters for terminals without braille", () => {
    expect(draw([0, 0, 0.1, 0.1, 0.5, 0.5, 1, 1], 4, "blocks").map((c) => c.text).join("")).toBe("·▁▄█")
    expect(draw([0, 0, 0.1, 0.1, 0.5, 0.6, 1, 1], 4, "ascii").map((c) => c.text).join("")).toBe(".:||")
  })
  test("runs of one tone: the line, fresh bars, older bars", () => {
    const levels = [...new Array(40).fill(1), ...new Array(4).fill(0), ...new Array(4).fill(0.4)]
    const cells = draw(levels, 24, "braille")
    expect(tone(cells[0])).toBe("old")
    expect(tone(cells[21])).toBe("line")
    expect(tone(cells[23])).toBe("voice")
    const row = runs(cells)
    expect(row.map((r) => r.tone)).toEqual(["old", "voice", "line", "voice"])
    expect(row.map((r) => r.text.length)).toEqual([9, 11, 2, 2])
    expect(row.map((r) => r.text).join("")).toBe(cells.map((c) => c.text).join(""))
  })
  test("eased levels: up in two or three steps, down slowly, and all the way down to the line", () => {
    const up = eased([0, 0, 0, 1, 1, 1], 6)
    expect(up.slice(3)).toEqual([0.5, 0.75, 0.875])
    const down = eased([...new Array(10).fill(1), ...new Array(30).fill(0)], 30)
    expect(down[0]).toBeGreaterThan(0.8)                       // one step after the voice stopped: still most of it
    expect(down[3]).toBeGreaterThan(0.45)                      // 200 ms later: half of it
    for (let at = 1; at < down.length; at++) expect(down[at]).toBeLessThanOrEqual(down[at - 1])
    expect(down[29]).toBe(0)
    expect(eased([], 3)).toEqual([0, 0, 0])
    expect(eased([1], 3)).toEqual([0, 0, 0.5])
    // a level that flickers between two values is one steady height
    const flicker = eased(Array.from({ length: 40 }, (_, at) => (at % 2 ? 0.55 : 0.45)), 10)
    expect(Math.max(...flicker) - Math.min(...flicker)).toBeLessThan(0.08)
  })
  test("the spreading ripple: now in the middle, the same on both sides, lower with the distance", () => {
    const text = (levels: number[], cells: number) => spread(levels, cells, "braille").map((c) => c.text).join("")
    expect(text([], 9)).toBe("⠂⠂⠂⠂⠂⠂⠂⠂⠂")
    expect(text(new Array(30).fill(1), 9)).toBe("⠆⠆⡇⡇⡇⡇⡇⠆⠆")
    expect(text(new Array(30).fill(1), 13)).toBe("⠆⠆⠆⡇⡇⡇⡇⡇⡇⡇⠆⠆⠆")
    expect(text(new Array(30).fill(0.35), 9)).toBe("⠂⠆⠆⠆⠆⠆⠆⠆⠂")
    expect(text(new Array(30).fill(0.25), 13)).toBe("⠂⠂⠂⠆⠆⠆⠆⠆⠆⠆⠂⠂⠂")          // a quiet voice: a short run in the middle
    expect(text(new Array(30).fill(0.7), 13)).toBe("⠆⠆⠆⠆⠆⡇⡇⡇⠆⠆⠆⠆⠆")
    // a word just begun: only the middle has it; one step later it has moved one cell out
    expect(text([...new Array(20).fill(0), 1], 9)).toBe("⠂⠂⠂⠂⠆⠂⠂⠂⠂")
    expect(text([...new Array(20).fill(0), 1, 1], 9)).toBe("⠂⠂⠂⠆⡇⠆⠂⠂⠂")
    expect(text([...new Array(20).fill(0), 1, 1, 1, 1, 1], 9)).toBe("⠆⠆⡇⡇⡇⡇⡇⠆⠆")
    // every picture is the same from both ends
    for (let n = 0; n < 40; n++) {
      const levels = Array.from({ length: n }, (_, at) => Math.abs(Math.sin(at * 1.7)))
      const row = text(levels, 13)
      expect(row).toBe([...row].reverse().join(""))
    }
    expect(spread([1, 1, 1], 0, "braille")).toEqual([])
    expect(text(new Array(30).fill(1), 4)).toBe("⠆⡇⠆⠂")                  // an even room: the last cell is the line
    expect(spread(new Array(30).fill(1), 5, "blocks").map((c) => c.text).join("")).toBe("▃▆█▆▃")
    expect(spread(new Array(30).fill(1), 5, "ascii").map((c) => c.text).join("")).toBe(":|||:")
  })
  test("brightness falls with the distance from the middle", () => {
    const cells = spread(new Array(30).fill(1), 13, "braille")
    expect(cells.map((c) => toneAt(c, 6))).toEqual(["far", "far", "old", "old", "voice", "voice", "voice", "voice", "voice", "old", "old", "far", "far"])
    expect(runs(cells, (c) => toneAt(c, 6)).map((r) => r.text.length)).toEqual([2, 2, 5, 2, 2])
    expect(toneAt(spread([], 5, "braille")[2], 2)).toBe("line")
  })
  test("which characters a terminal gets", () => {
    expect(glyphsFor({ LANG: "zh_CN.UTF-8", TERM: "xterm-kitty" })).toBe("braille")
    expect(glyphsFor({ LANG: "C.UTF-8", TERM: "linux" })).toBe("ascii")
    expect(glyphsFor({ LANG: "C", TERM: "xterm" })).toBe("ascii")
    expect(glyphsFor({ LC_ALL: "en_US.utf8" })).toBe("braille")
    expect(glyphsFor({ LANG: "C" }, "blocks")).toBe("blocks")
    expect(glyphsFor({ LANG: "zh_CN.UTF-8" }, "nonsense")).toBe("braille")
  })
})
