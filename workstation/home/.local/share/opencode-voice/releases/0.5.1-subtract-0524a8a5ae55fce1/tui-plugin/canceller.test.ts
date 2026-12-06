// 0.5.1: the played signal is subtracted from the microphone; the voice is left alone (the user on 0.5.0, whose
// canceller turned their voice down with the playback). Signals made here of whole numbers; no sound device.
// What it does with recorded speech, a loudspeaker's distortion, a room, a changing path and the recogniser is
// measured in the work package (ops/voice_aec_bench.py, voice_fdkf_proto.py: the same arithmetic in numpy).
import { describe, expect, test } from "bun:test"
import { BLOCK, Canceller, DELAY_MS } from "./canceller"

const N = 64000
/** The test signal: the playback is noise with a pause now and then; its echo arrives 40 ms later at half the level;
 * the voice is a square wave for one second. Whole numbers only, so that the numpy model gets exactly the same. */
function signal(voiceFrom = 24000, voiceTo = 40000, echo = true) {
  const ref = new Int32Array(N), mic = new Int32Array(N), voice = new Int32Array(N)
  let state = 12345
  for (let n = 0; n < N; n++) {
    state = (Math.imul(state, 1103515245) + 12345) >>> 0
    const r = ((state >>> 16) & 0x7fff) - 16384
    ref[n] = Math.floor(n / 6000) % 4 !== 3 ? Math.floor(r / 4) : 0
  }
  for (let n = 0; n < N; n++) {
    voice[n] = n >= voiceFrom && n < voiceTo ? 3000 * ((Math.floor(n / 36) % 2) * 2 - 1) : 0
    mic[n] = (echo && n >= 640 ? Math.floor(ref[n - 640] / 2) : 0) + voice[n]
  }
  return { ref, mic, voice }
}
/** Three channels interleaved as the recorder gives them: the microphone, the reference left and right. */
function interleaved(mic: Int32Array, ref: Int32Array): Uint8Array {
  const out = new Uint8Array(mic.length * 6), view = new DataView(out.buffer)
  for (let n = 0; n < mic.length; n++) { view.setInt16(n * 6, mic[n], true); view.setInt16(n * 6 + 2, ref[n], true); view.setInt16(n * 6 + 4, ref[n], true) }
  return out
}
function run(bytes: Uint8Array, options = {}, piece = 1920): Int16Array {
  const canceller = new Canceller(options), parts: Uint8Array[] = []
  for (let at = 0; at < bytes.length; at += piece) parts.push(canceller.push(bytes.subarray(at, Math.min(bytes.length, at + piece))))
  const whole = Buffer.concat(parts)
  return new Int16Array(whole.buffer, whole.byteOffset, whole.length / 2)
}
/** A real microphone's own noise (a few steps of the scale): it never gives exact zeros, which only a muted one does. */
function floor(mic: Int32Array, size = 4): Int32Array {
  const out = new Int32Array(mic.length)
  let state = 777
  for (let n = 0; n < mic.length; n++) { state = (Math.imul(state, 1103515245) + 12345) >>> 0; out[n] = mic[n] + (((state >>> 16) % (2 * size + 1)) - size) }
  return out
}
const sum = (x: ArrayLike<number>, from: number, to: number) => { let s = 0; for (let n = from; n < to; n++) s += Math.abs(x[n]); return s }
const db = (a: number, b: number) => 20 * Math.log10((a + 1e-9) / (b + 1e-9))

describe("the canceller subtracts the playback and leaves the voice", () => {
  const { ref, mic, voice } = signal()
  const bytes = interleaved(mic, ref)
  const two = run(bytes), lin = run(bytes, { residue: false })
  const late = BLOCK                                       // the second stage gives its output one block later

  test("what comes out, and when: whole blocks, 16 ms behind the microphone with the second stage", () => {
    expect(DELAY_MS).toBe(16)
    expect(lin.length).toBe(Math.floor(N / BLOCK) * BLOCK)
    expect(two.length).toBe(lin.length)
  })
  test("only the playback sounds: it is taken out (subtraction: more with every second; with the second stage: nearly all of it, from the first half second on)", () => {
    expect(db(sum(lin, 8000, 24000), sum(mic, 8000, 24000))).toBeLessThan(-12)
    expect(db(sum(lin, 44000, 60000), sum(mic, 44000, 60000))).toBeLessThan(-16)
    expect(db(sum(two, late, 8000 + late), sum(mic, 0, 8000))).toBeLessThan(-40)
    expect(db(sum(two, 8000 + late, 24000 + late), sum(mic, 8000, 24000))).toBeLessThan(-50)
    expect(db(sum(two, 44000 + late, 60000 + late), sum(mic, 44000, 60000))).toBeLessThan(-35)
  })
  test("the voice over the playback: it stays (within 1 dB), while the playback under it is taken out", () => {
    expect(Math.abs(db(sum(lin, 24000, 40000), sum(voice, 24000, 40000)))).toBeLessThan(0.5)
    expect(Math.abs(db(sum(two, 24000 + late, 40000 + late), sum(voice, 24000, 40000)))).toBeLessThan(1)
    // … and it is the voice that is there: the output follows the voice's own samples
    let dot = 0, vv = 0, oo = 0
    for (let n = 26000; n < 38000; n++) { dot += two[n + late] * voice[n]; vv += voice[n] * voice[n]; oo += two[n + late] * two[n + late] }
    expect(dot / Math.sqrt(vv * oo)).toBeGreaterThan(0.95)
  })
  test("the same numbers as the numpy model the comparison was measured with (ops/voice_fdkf_proto.py)", () => {
    // python3 -B tmp/voice-kf/fixture.py in the work package; the two agree to the sample on 150 recordings there
    const model = {
      // (2026-12-04: a block whose microphone samples are all zeros is one in which nothing is learnt. This signal has
      // such blocks before the first echo arrives and in each pause of the playback, where its echo is exactly zero;
      // a real microphone gives exact zeros only when muted.)
      two: { at: { 3000: 0, 12000: 0, 20000: 0, 25000: -2918, 30000: 3272, 39000: 3357, 50000: 0, 60000: 0 }, sums: [[0, 8000, 22518], [8000, 24000, 14733], [24000, 40000, 45281339], [40000, 63744, 169637]] },
      lin: { at: { 3000: 50, 12000: -73, 20000: 0, 25000: -3824, 30000: 3483, 39000: 3262, 50000: -35, 60000: 24 }, sums: [[0, 8000, 3847978], [8000, 24000, 1792946], [24000, 40000, 48320765], [40000, 63744, 2505670]] },
    }
    for (const [name, out, shift] of [["two", two, late], ["lin", lin, 0]] as const) {
      for (const [index, value] of Object.entries(model[name].at)) expect(Math.abs(out[Number(index) + shift] - value)).toBeLessThanOrEqual(2)
      for (const [from, to, value] of model[name].sums) expect(Math.abs(sum(out, from + shift, Math.min(out.length, to + shift)) - value)).toBeLessThanOrEqual(value * 0.002 + 600)
    }
  })
  test("however the recorder cuts its bytes, the output is the same", () => {
    for (const piece of [6, 7, 640, 1921, 100000]) {
      const again = run(bytes, {}, piece)
      expect(again.length).toBe(two.length)
      expect(Buffer.from(again.buffer, again.byteOffset, again.byteLength).equals(Buffer.from(two.buffer, two.byteOffset, two.byteLength))).toBe(true)
    }
  })
})

describe("the microphone is muted", () => {
  test("after the path is learnt, a microphone that gives only zeros gives silence out while the playback goes on (it gave the playback turned over: Codex on #77)", () => {
    const { ref } = signal()
    const mic = new Int32Array(N)
    for (let n = 640; n < N; n++) mic[n] = n < 40000 ? Math.floor(ref[n - 640] / 2) : 0            // muted from 2.5 s on
    for (const options of [{ residue: false }, {}]) {
      const out = run(interleaved(mic, ref), options)
      const shift = "residue" in options ? 0 : BLOCK
      let loud = 0
      for (let n = 40000 + 2 * BLOCK; n + shift < out.length; n++) loud = Math.max(loud, Math.abs(out[n + shift]))
      expect([options, loud]).toEqual([options, 0])
    }
    // and the filter has not forgotten the path while muted: unmuted, the playback is taken out at once
    const back = new Int32Array(N)
    for (let n = 640; n < N; n++) back[n] = n < 24000 || n >= 32000 ? Math.floor(ref[n - 640] / 2) : 0   // muted for half a second
    const out = run(interleaved(back, ref), { residue: false })
    expect(db(sum(out, 33000, 38000), sum(back, 33000, 38000))).toBeLessThan(-15)
  })
})

describe("nothing plays", () => {
  const { ref, mic } = signal(8000, 56000, false)
  const silent = new Int32Array(N)
  test("the microphone passes as it is: to the sample without the second stage, one block later and within one step of the scale with it", () => {
    const lin = run(interleaved(mic, silent), { residue: false }), two = run(interleaved(mic, silent))
    for (let n = 0; n < lin.length; n++) if (lin[n] !== mic[n]) throw new Error(`sample ${n}: ${lin[n]} is not ${mic[n]}`)
    let worst = 0
    for (let n = 0; n + BLOCK < two.length; n++) worst = Math.max(worst, Math.abs(two[n + BLOCK] - mic[n]))
    expect(worst).toBeLessThanOrEqual(1)
    expect(ref.some((value) => value !== 0)).toBe(true)
  })
  test("a playback that never reaches the microphone (headphones): the voice stays, within 1.5 dB in its first half second and 0.5 dB later", () => {
    // What it costs not to know yet that there is no echo: until the filter has heard enough, part of what the
    // microphone has could be the playback. (Recorded speech, measured in the work package: 1 to 2 dB over the first
    // sentence, up to 7 dB in the first second when the playback is 12 dB above the voice; nothing later.)
    // (with the room's noise in the microphone, as a real one has: exact zeros are a muted microphone, from which
    // nothing is learnt, so they would not tell the filter that there is no echo)
    const heard = floor(mic)
    const two = run(interleaved(heard, ref))
    expect(Math.abs(db(sum(two, 8000 + BLOCK, 16000 + BLOCK), sum(heard, 8000, 16000)))).toBeLessThan(1.5)
    expect(Math.abs(db(sum(two, 40000 + BLOCK, 54000 + BLOCK), sum(heard, 40000, 54000)))).toBeLessThan(0.5)
    expect(Math.abs(db(sum(two, 10000 + BLOCK, 54000 + BLOCK), sum(heard, 10000, 54000)))).toBeLessThan(0.8)
  })
})

describe("the path changes at a stroke", () => {
  test("half the level and 8 ms later from the middle on: taken out again within the second", () => {
    const { ref } = signal(0, 0)
    const mic = new Int32Array(N)
    for (let n = 0; n < N; n++) mic[n] = n < 32000 ? (n >= 640 ? Math.floor(ref[n - 640] / 2) : 0) : Math.floor(ref[n - 768] / 4)
    const two = run(interleaved(mic, ref))
    expect(db(sum(two, 20000, 30000), sum(mic, 20000, 30000))).toBeLessThan(-50)
    expect(db(sum(two, 48000, 62000), sum(mic, 48000, 62000))).toBeLessThan(-35)
  })
})

describe("the path is not the learnt one any more", () => {
  /** Steady noise as the playback, `seconds` long. */
  function steady(seconds: number) {
    const ref = new Int32Array(seconds * 16000)
    let state = 12345
    for (let n = 0; n < ref.length; n++) { state = (Math.imul(state, 1103515245) + 12345) >>> 0; ref[n] = Math.floor((((state >>> 16) & 0x7fff) - 16384) / 4) }
    return ref
  }
  const by = (out: Int16Array, mic: Int32Array, from: number, to: number) => db(sum(out, from + BLOCK, to + BLOCK), sum(mic, from, to))

  test("an echo that appears after 8 s without one (a mute lifted, loudspeakers instead of headphones): gone within 0.4 s; without the quick filter it stayed", () => {
    // 8 s in which the playback is in the reference and not in the microphone: stage 1 is sure there is no echo.
    // Its own rules see nothing when one appears; the quick filter on the output does.
    // (the room's noise in the microphone throughout, as a real one has: see "a playback that never reaches the microphone")
    const ref = steady(11), quiet = new Int32Array(ref.length), at = 8 * 16000
    for (let n = at; n < quiet.length; n++) quiet[n] = Math.floor(ref[n - 640] / 2)
    const mic = floor(quiet)
    const two = run(interleaved(mic, ref)), before = run(interleaved(mic, ref), { quick: false })
    expect(by(two, mic, at, at + 3200)).toBeLessThan(-4)                         // the first 200 ms: already less
    expect(by(two, mic, at + 3200, at + 6400)).toBeLessThan(-40)
    expect(by(two, mic, at + 6400, mic.length - 512)).toBeLessThan(-60)
    expect(by(before, mic, at + 6400, mic.length - 512)).toBeGreaterThan(-1)     // the first round's canceller: all of it, for good
    for (let n = 2 * BLOCK; n < at; n++) if (Math.abs(two[n]) > 5) throw new Error(`sample ${n}: ${two[n]} before any echo (more than the room's noise)`)
    // A muted microphone lifted (exact zeros, then the echo): nothing was learnt from the zeros, so the path is learnt
    // when the echo comes, with the quick filter and without it
    const muted = new Int32Array(ref.length)
    for (let n = at; n < muted.length; n++) muted[n] = Math.floor(ref[n - 640] / 2)
    for (const options of [{}, { quick: false }]) expect(by(run(interleaved(muted, ref), options), muted, at + 6400, muted.length - 512)).toBeLessThan(-40)
  })
  test("ten times louder from the middle on: gone within 0.2 s", () => {
    const ref = steady(4), mic = new Int32Array(ref.length), at = 2 * 16000
    for (let n = 640; n < mic.length; n++) mic[n] = Math.floor(ref[n - 640] / (n < at ? 20 : 2))
    const two = run(interleaved(mic, ref))
    expect(by(two, mic, at - 8000, at)).toBeLessThan(-60)
    expect(by(two, mic, at, at + 3200)).toBeLessThan(-50)
    expect(by(two, mic, at + 3200, mic.length - 512)).toBeLessThan(-60)
  })
  test("a playback that starts three seconds into a recording, half a second after the voice stopped, is taken out as one that plays from the start (it is not taken for the voice); the voice before it passes to the sample", () => {
    const ref = steady(1), N3 = 4 * 16000, at = 3 * 16000
    const late = new Int32Array(N3), lateRef = new Int32Array(N3), mic = new Int32Array(16000)
    for (let n = 0; n < 16000; n++) { lateRef[at + n] = ref[n]; mic[n] = n >= 640 ? Math.floor(ref[n - 640] / 2) : 0; late[at + n] = mic[n] }
    for (let n = 4000; n < 40000; n++) late[n] += 3000 * ((Math.floor(n / 36) % 2) * 2 - 1)
    const a = run(interleaved(late, lateRef)), b = run(interleaved(mic, ref))
    for (let n = 0; n + BLOCK < at; n++) if (Math.abs(a[n + BLOCK] - late[n]) > 1) throw new Error(`sample ${n}: ${a[n + BLOCK]} is not ${late[n]}`)
    const started = by(a, late, at, at + 15000), fresh = by(b, mic, 0, 15000)
    expect(fresh).toBeLessThan(-45)
    expect(Math.abs(started - fresh)).toBeLessThan(3)
  })
})

describe("the voice was there first", () => {
  /** A voice that is not a steady tone: a square wave whose pitch and level move. */
  const voiceAt = (n: number) => Math.round((1800 + 1200 * Math.sin(n / 1500)) * ((Math.floor(n / (30 + (Math.floor(n / 4000) % 12))) % 2) * 2 - 1))
  function noise(n: number, divide: number) {
    const ref = new Int32Array(n)
    let state = 12345
    for (let i = 0; i < n; i++) { state = (Math.imul(state, 1103515245) + 12345) >>> 0; ref[i] = Math.floor((((state >>> 16) & 0x7fff) - 16384) / divide) }
    return ref
  }
  const kept = (out: Int16Array, voice: Int32Array, from: number, to: number) => db(sum(out, from + BLOCK, to + BLOCK), sum(voice, from, to))

  test("a playback that starts in the middle of a sentence does not take the sentence with it (it did: half a second of it, without this rule)", () => {
    // The filter has learnt nothing when the playback starts, and what it "has not learnt yet" could be all of the
    // microphone. What was in the microphone before the playback began cannot be its echo.
    const N = 64000, at = 32000
    const played = noise(N, 2), ref = new Int32Array(N), mic = new Int32Array(N), voice = new Int32Array(N)
    for (let n = 4000; n < N; n++) voice[n] = voiceAt(n)
    for (let n = at; n < N; n++) ref[n] = played[n]
    for (let n = 0; n < N; n++) mic[n] = voice[n] + (n >= at + 640 ? Math.floor(ref[n - 640] / 2) : 0)
    const two = run(interleaved(mic, ref)), without = run(interleaved(mic, ref), { heard: false })
    for (let piece = 0; piece < 12; piece++) expect(kept(two, voice, at + piece * 1600, at + (piece + 1) * 1600)).toBeGreaterThan(-5)
    expect(kept(without, voice, at + 3200, at + 9600)).toBeLessThan(-30)
    for (let n = 0; n + BLOCK < at; n++) if (Math.abs(two[n + BLOCK] - mic[n]) > 1) throw new Error(`sample ${n}: ${two[n + BLOCK]} is not ${mic[n]}`)
  })
  test("a faint playback that comes and goes under a loud voice, and never reaches the microphone: every 100 ms of the voice stays", () => {
    // (Each time such a playback came back, the quick filter's stale level made the voice look foretold: 1.5 s of
    // it were gone in a recorded case.)
    const N = 96000, faint = noise(N, 1024), ref = new Int32Array(N), mic = new Int32Array(N)
    for (let n = 0; n < N; n++) { ref[n] = Math.floor(n / 8000) % 2 === 0 ? faint[n] : 0; mic[n] = n >= 4000 ? voiceAt(n) : 0 }
    const two = run(interleaved(mic, ref))
    for (let from = 5000; from + 1600 < N - 600; from += 1600) expect(Math.abs(kept(two, mic, from, from + 1600))).toBeLessThan(0.5)
  })
  test("the recorder's microphone channel linked a few blocks before its reference: the echo that is there first is still taken for echo", () => {
    const N = 48000, played = noise(N, 4), ref = new Int32Array(N), mic = new Int32Array(N)
    for (let n = 0; n < N; n++) { ref[n] = n >= 1024 ? played[n] : 0; mic[n] = n >= 640 ? Math.floor(played[n - 640] / 2) : 0 }
    const two = run(interleaved(mic, ref))
    expect(kept(two, mic, 1600, 4800)).toBeLessThan(-30)
    expect(kept(two, mic, 6400, N - 1024)).toBeLessThan(-60)
  })
})

describe("two loudspeakers, two paths", () => {
  /** Noise of its own per seed. */
  function noise(n: number, seed: number) {
    const x = new Int32Array(n)
    let state = seed
    for (let i = 0; i < n; i++) { state = (Math.imul(state, 1103515245) + 12345) >>> 0; x[i] = Math.floor((((state >>> 16) & 0x7fff) - 16384) / 4) }
    return x
  }
  /** The recorder's three channels with a left and a right that differ. */
  function stereo(mic: Int32Array, left: Int32Array, right: Int32Array): Uint8Array {
    const out = new Uint8Array(mic.length * 6), view = new DataView(out.buffer)
    for (let n = 0; n < mic.length; n++) { view.setInt16(n * 6, mic[n], true); view.setInt16(n * 6 + 2, left[n], true); view.setInt16(n * 6 + 4, right[n], true) }
    return out
  }
  /** The microphone: the left loudspeaker 40 ms later at half its level, the right one 46 ms later at a third. */
  function heard(left: Int32Array, right: Int32Array) {
    const mic = new Int32Array(left.length)
    for (let n = 736; n < mic.length; n++) mic[n] = Math.floor(left[n - 640] / 2) + Math.floor(right[n - 736] / 3)
    return mic
  }
  const N = 64000
  const left = noise(N, 12345), other = noise(N, 777)
  const cut = (out: Int16Array, mic: Int32Array, from: number, to: number) => db(sum(out, from + BLOCK, to + BLOCK), sum(mic, from, to))

  test("right = minus left: the two loudspeakers' sum is silence, their echo is not; it is taken out (one averaged reference heard nothing and passed it whole)", () => {
    const right = left.map((value) => -value), mic = heard(left, right)
    const two = run(stereo(mic, left, right)), averaged = run(stereo(mic, left, right), { reference: "mono" })
    expect(cut(two, mic, 16000, N - 1024)).toBeLessThan(-50)
    expect(Math.abs(cut(averaged, mic, 16000, N - 1024))).toBeLessThan(0.1)            // 0 dB: what 0.5.1's first build did
  })
  test("something else in each loudspeaker: both echoes are taken out (one averaged reference cannot model two paths)", () => {
    const mic = heard(left, other)
    const two = run(stereo(mic, left, other)), averaged = run(stereo(mic, left, other), { reference: "mono" })
    expect(cut(two, mic, 32000, N - 1024)).toBeLessThan(-40)
    // the average alone: it is the second stage that hides what the subtraction leaves, and with it the voice would go
    const subtraction = run(stereo(mic, left, other), { residue: false }), averagedSubtraction = run(stereo(mic, left, other), { reference: "mono", residue: false })
    expect(db(sum(subtraction, 32000, N - 1024), sum(mic, 32000, N - 1024))).toBeLessThan(-12)
    expect(db(sum(averagedSubtraction, 32000, N - 1024), sum(mic, 32000, N - 1024))).toBeGreaterThan(-6)
    expect(cut(two, mic, 32000, N - 1024)).toBeLessThan(cut(averaged, mic, 32000, N - 1024) + 1)
  })
  test("one loudspeaker only: taken out", () => {
    const silent = new Int32Array(N), mic = heard(left, silent)
    expect(cut(run(stereo(mic, left, silent)), mic, 16000, N - 1024)).toBeLessThan(-50)
  })
  test("the same in both loudspeakers: the second reference is silent and takes no part; the output is, to the sample, what one reference gives", () => {
    const mic = heard(left, left)
    const two = run(stereo(mic, left, left)), averaged = run(stereo(mic, left, left), { reference: "mono" })
    expect(Buffer.from(two.buffer, two.byteOffset, two.byteLength).equals(Buffer.from(averaged.buffer, averaged.byteOffset, averaged.byteLength))).toBe(true)
    expect(cut(two, mic, 16000, N - 1024)).toBeLessThan(-50)
  })
  test("the voice over two different echoes stays", () => {
    const mic = heard(left, other), voice = new Int32Array(N)
    for (let n = 24000; n < 40000; n++) { voice[n] = 3000 * ((Math.floor(n / 36) % 2) * 2 - 1); mic[n] += voice[n] }
    const two = run(stereo(mic, left, other))
    expect(Math.abs(cut(two, voice, 24000, 40000))).toBeLessThan(1.5)
  })
})
