// The echo canceller of the voice plugin's recorder (0.5.1): what the machine itself plays is SUBTRACTED from the
// microphone (2026-12-03, the user on 0.5.0, whose canceller turned their voice down together with the playback:
// cancelling is taking the played signal, with its level, delay and phase, out of the microphone; that must not
// eat the voice).
//
// Stage 1, the subtraction. An adaptive filter in the frequency domain learns how the reference (what the default
// sink plays) arrives at the microphone: level, delay, the room's tail up to BLOCK * PARTS samples (320 ms). Its
// estimate of the echo is subtracted from the microphone, sample by sample. The sink's two channels reach the
// microphone by two paths, so there are two references, each with its own history and its own filter, and their
// echo estimates are summed: the sum and the difference of left and right (the same span as left and right; what is
// played to both loudspeakers alike, most of all speech, then lives in the first alone, and the second, silent,
// takes no part at all). The filter's step size is a Kalman gain
// per frequency (Enzner and Vary 2006; Kuech et al. 2014): large while the filter is unsure and the playback is
// strong, small while something the filter cannot explain is in the microphone. The user's voice is such a thing: it
// slows the learning for as long as it lasts, and it is never turned down by this stage.
//
// Stage 2, what is left. A filter of this kind leaves a residue (while it still learns, after the path changed,
// and what no linear filter can model: a loudspeaker's distortion). Per frequency band the output is turned down by
// as much as that residue is expected to be of it: `expected` is what stage 1 itself says it has not learnt yet (its
// uncertainty times the playback's power) plus the share of the echo estimate that is seen to come back in the
// output (how the two powers move together; the voice does not move with the playback). A band in which the output
// is stronger than its expected residue (the voice) passes unchanged. And when nearly ALL of the output is expected
// residue, nobody is speaking: the whole output is turned down (the gate), and opened at once when that stops being
// so.
//
// Two rules beside the stages, for a path that is not the learnt one any more:
//   - While nothing plays, nothing is learnt and nothing is forgotten: a playback that starts minutes into a
//     recording meets the filter a recording meets at its start.
//   - What was in the microphone before a playback began cannot be its echo. A playback that starts while the user
//     is in the middle of a sentence meets a filter that has learnt nothing, and stage 2 would take the voice for the
//     echo stage 1 "has not learnt yet". The microphone's level while nothing played is remembered (`heard`); what
//     stage 1 has not learnt may explain the output's power above that level, and no more.
//   - A quick filter (QUICK_PARTS blocks, a plain normalised step) listens to stage 1's OUTPUT. The voice cannot be
//     foretold from the playback; echo that stage 1 no longer takes out can. When the quick filter foretells 30 % of
//     the output's power, stage 1 is off (the volume was turned far up, a mute was lifted, the loudspeakers took over
//     from headphones): the output of that block is the quick filter's, and its correction is handed to stage 1.
//
// Pure arithmetic on typed arrays: no native library, no process, no file. The reference is used here and nowhere
// else: push() takes the recorder's interleaved frames (microphone, reference left, reference right) and gives back
// the microphone alone.
//
// The same arithmetic as ops/voice_fdkf_proto.py of the work package (the numpy model the comparison was run with);
// canceller.test.ts holds the two to each other on a recorded case.

export const BLOCK = 256                 // samples per step: 16 ms
export const PARTS = 20                  // blocks of echo tail the filter can model: 320 ms
const K = BLOCK + 1                      // frequency bins of a 2 * BLOCK FFT
const M = 2 * BLOCK
/** By how much of the echo that is seen to come back stage 1 is made unsure again (see block()). */
const RELEARN = 0.3
/** The most of the echo estimate's power that is taken to come back in the output (twice it: a filter that is off). */
const LEAK_MOST = 2
/** The reference's history counts as silent under this power (about -80 dBFS over the filter's length). */
const QUIET = 2e-2
/** The quick filter on stage 1's output: its length in blocks, and the share of the output it must leave at most to
 * be believed. */
const QUICK_PARTS = 6
const QUICK_FIRES = 0.7
/** How unsure stage 1 is made by the quick filter's correction: this times the correction's size (the quick filter is
 * believed when it has learnt a third of what there is to learn). */
const QUICK_UNSURE = 10
/** What was in the microphone right before a playback began, and goes on, cannot be its echo. `heard` is the
 * microphone's level while nothing played (falling by HEARD_FALLS a block), kept once something plays (falling by
 * HEARD_FADES a block), and forgotten as soon as the output has been under HEARD_ENDS of it for more than HEARD_PAUSE
 * blocks (0.2 s: the voice has stopped; a playback that starts after that is not mistaken for it). It counts when it
 * is over HEARD_FLOOR (about -75 dBFS) and at least HEARD_COUNTS of the output's level (a microphone that got much
 * louder when the playback began hears the playback). */
const HEARD_FALLS = 0.99
const HEARD_FADES = 0.99
const HEARD_COUNTS = 0.25
const HEARD_ENDS = 0.1
const HEARD_PAUSE = 12
const HEARD_FLOOR = 1e-3
/** Not in a recording's first quarter second: the recorder's channels are linked one after the other, and for a few
 * blocks the microphone (with the echo of what plays) is there before the reference is. */
const HEARD_AFTER = 16
/** How much later than the microphone the output is: the second stage works one block behind. */
export const DELAY_MS = (BLOCK * 1000) / 16000

/** A complex FFT of a power-of-two size, in place. */
class Fft {
  private cos: Float64Array
  private sin: Float64Array
  private rev: Uint32Array
  constructor(readonly n: number) {
    this.cos = new Float64Array(n / 2)
    this.sin = new Float64Array(n / 2)
    for (let i = 0; i < n / 2; i++) { this.cos[i] = Math.cos((2 * Math.PI * i) / n); this.sin[i] = Math.sin((2 * Math.PI * i) / n) }
    this.rev = new Uint32Array(n)
    const bits = Math.log2(n)
    for (let i = 0; i < n; i++) { let r = 0; for (let b = 0; b < bits; b++) r |= ((i >> b) & 1) << (bits - 1 - b); this.rev[i] = r }
  }
  /** Forward transform (e^-i); `inverse` gives the unscaled inverse. */
  run(re: Float64Array, im: Float64Array, inverse = false) {
    const n = this.n, rev = this.rev
    for (let i = 0; i < n; i++) {
      const j = rev[i]
      if (j > i) { const a = re[i]; re[i] = re[j]; re[j] = a; const b = im[i]; im[i] = im[j]; im[j] = b }
    }
    for (let size = 2; size <= n; size <<= 1) {
      const half = size >> 1, step = n / size
      for (let start = 0; start < n; start += size) {
        for (let k = 0, t = 0; k < half; k++, t += step) {
          const wr = this.cos[t], wi = inverse ? this.sin[t] : -this.sin[t]
          const a = start + k, b = a + half
          const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr
          re[b] = re[a] - xr; im[b] = im[a] - xi
          re[a] += xr; im[a] += xi
        }
      }
    }
  }
}

export type CancellerOptions = {
  /** false: the subtraction alone (stage 1). */
  residue?: boolean
  /** How strongly a band is turned down for its expected residue (2: twice the expected share). */
  over?: number
  /** The least a band is left with, dB. */
  floorDb?: number
  /** false: no gate (bands only). */
  gate?: boolean
  /** What the gate leaves of the output while only the playback sounds, dB. */
  gateDb?: number
  /** false: without the quick filter on the output (the comparison's first round). */
  quick?: boolean
  /** false: without the rule that what was heard before a playback began is not its echo. */
  heard?: boolean
  /** For the comparison: "mono" has one reference, the average of left and right (as 0.5.1's first build had: a
   * playback that differs between the loudspeakers is then not modelled, and right = -left not heard at all);
   * "lr" has left and right themselves as the two references. Default: their sum and their difference. */
  reference?: "ms" | "mono" | "lr"
}

/** One recording's canceller. */
export class Canceller {
  private fft = new Fft(M)
  // stage 1
  // (per reference: [reference][part or slot][bin])
  private wRe: Float64Array[][] = []
  private wIm: Float64Array[][] = []
  private pc: Float64Array[][] = []
  private xRe: Float64Array[][] = []
  private xIm: Float64Array[][] = []
  private x2: Float64Array[][] = []
  private head = 0
  private xbuf: Float64Array[] = []
  private psi = new Float64Array(K).fill(1e-6)
  private turn: number[] = []                   // blocks each reference has been learnt from
  private energy: Float64Array[] = []           // each reference's power, slot by slot of the history
  private live: boolean[] = []                  // which references have sounded within the filter's length
  private sounded: boolean[] = []               // which have ever (a filter that never learnt is not looked at)
  private mute: number[] = []                   // blocks in a row each reference has been nothing but zeros
  private readonly reference: "ms" | "mono" | "lr"
  // the quick filter on stage 1's output
  private qRe: Float64Array[][] = []
  private qIm: Float64Array[][] = []
  private qTurn = 0
  private qPower = 0
  private readonly quick: boolean
  private readonly before: boolean
  // stage 2
  private window = new Float64Array(M)
  private ebuf = new Float64Array(M)
  private ybuf = new Float64Array(M)
  private tail = new Float64Array(BLOCK)
  private pe = new Float64Array(K).fill(1e-9)
  private py = new Float64Array(K).fill(1e-9)
  private peSlow = new Float64Array(K).fill(1e-9)
  private pySlow = new Float64Array(K).fill(1e-9)
  private pey = new Float64Array(K)
  private pyy = new Float64Array(K).fill(1e-12)
  private gain = new Float64Array(K).fill(1)
  private gGate: number
  private held = 0
  private closed = false                  // the gate is sure that only the playback sounds
  private sd = 0                           // smoothed powers of the microphone, the output and the echo estimate
  private se = 0
  private sy = 0
  private prior = new Float64Array(PARTS)
  private readonly residue: boolean
  private readonly over: number
  private readonly floor: number
  private readonly gate: boolean
  private readonly gateFloor: number
  // scratch
  private re = new Float64Array(M)
  private im = new Float64Array(M)
  private yRe = new Float64Array(K)
  private yIm = new Float64Array(K)
  private eRe = new Float64Array(K)
  private eIm = new Float64Array(K)
  private den = new Float64Array(K)
  private sumRe = new Float64Array(K)      // one reference's share of a sum over the references
  private sumIm = new Float64Array(K)
  private sum = new Float64Array(K)
  private sizes: Float64Array[] = []       // per reference: the size of a learnt path or of a correction, per bin
  private res = new Float64Array(K)
  private leak = new Float64Array(K)        // per band: the share of the echo estimate's power seen to come back
  private raw = new Float64Array(K)
  private expected = new Float64Array(K)
  private known = new Float64Array(K)       // what is known to be left of the echo besides what stage 1 is unsure of
  private paused = 0                        // blocks the output has been far under the level heard before the playback
  // the recorder's bytes that do not fill a block yet
  private blocks = 0                        // blocks of this recording so far
  private heard = 0                         // the microphone's level while nothing played (stage 2's measure)
  private level = 0                         // the output's power, 125 Hz to 7 kHz, as stage 2 sees it
  private still = 0                         // blocks in a row in which the microphone gave nothing but zeros
  private pending = new Float64Array(BLOCK * 3)
  private filled = 0
  private odd: Uint8Array | undefined

  constructor(options: CancellerOptions = {}) {
    this.residue = options.residue !== false
    this.over = options.over ?? 2
    this.floor = 10 ** ((options.floorDb ?? -40) / 20)
    this.gate = options.gate !== false
    this.gateFloor = 10 ** ((options.gateDb ?? -45) / 20)
    this.gGate = this.gateFloor
    this.quick = this.residue && options.quick !== false
    this.before = this.residue && options.heard !== false
    this.reference = options.reference === "mono" || options.reference === "lr" ? options.reference : "ms"
    // how unsure each part of a filter is to begin with: fully for the first 8 blocks (128 ms: the output's and the
    // input's latency and the direct sound), 2 dB less with every block after that (a room's tail dies away)
    for (let p = 0; p < PARTS; p++) this.prior[p] = Math.min(1, 10 ** ((-(p - 8) * 2) / 10))
    const bins = (count: number, fill?: (index: number) => number) => Array.from({ length: count }, (_, index) => new Float64Array(K).fill(fill ? fill(index) : 0))
    for (let c = 0; c < (this.reference === "mono" ? 1 : 2); c++) {
      this.wRe.push(bins(PARTS)); this.wIm.push(bins(PARTS)); this.pc.push(bins(PARTS, (part) => this.prior[part]))
      this.xRe.push(bins(PARTS)); this.xIm.push(bins(PARTS)); this.x2.push(bins(PARTS))
      this.qRe.push(bins(QUICK_PARTS)); this.qIm.push(bins(QUICK_PARTS))
      this.xbuf.push(new Float64Array(M)); this.energy.push(new Float64Array(PARTS)); this.turn.push(0); this.live.push(false)
      this.sounded.push(false); this.mute.push(2)
      this.sizes.push(new Float64Array(K))
    }
    for (let n = 0; n < M; n++) this.window[n] = Math.sqrt(0.5 - 0.5 * Math.cos((2 * Math.PI * n) / M))
  }

  /** For how long the microphone's channel has been nothing but zeros (no microphone gives that for long while it
   * is connected; a muted one does, and one that is gone). */
  get micSilentMs() { return this.still * DELAY_MS }

  /** The recorder's bytes (16-bit little-endian, three channels interleaved: microphone, reference left, reference
   * right), any length. Returns the microphone without the reference, 16-bit one channel, as much as is ready. */
  push(chunk: Uint8Array): Uint8Array {
    let bytes = chunk
    if (this.odd?.length) { const joined = new Uint8Array(this.odd.length + chunk.length); joined.set(this.odd); joined.set(chunk, this.odd.length); bytes = joined }
    const whole = bytes.length - (bytes.length % 6)
    this.odd = whole < bytes.length ? bytes.slice(whole) : undefined
    const out = new Uint8Array(Math.floor((this.filled / 3 + whole / 6) / BLOCK) * BLOCK * 2)
    let at = 0
    for (let i = 0; i < whole; i += 2) {
      this.pending[this.filled++] = (((bytes[i + 1] << 8) | bytes[i]) << 16 >> 16) / 32768
      if (this.filled === BLOCK * 3) { this.block(out, at); at += BLOCK * 2; this.filled = 0 }
    }
    return at === out.length ? out : out.subarray(0, at)
  }

  /** One block out of `pending` into `out` at byte `at`. */
  private block(out: Uint8Array, at: number) {
    const { re, im, fft, pending } = this
    // each reference's last two blocks, transformed, into the newest slot of its history
    this.head = (this.head + PARTS - 1) % PARTS
    let playing = false
    for (let c = 0; c < this.xbuf.length; c++) {
      const xbuf = this.xbuf[c]
      xbuf.copyWithin(0, BLOCK)
      let any = false
      for (let n = 0; n < BLOCK; n++) {
        const left = pending[n * 3 + 1], right = pending[n * 3 + 2]
        const value = this.reference === "lr" ? (c === 0 ? left : right) : c === 0 ? 0.5 * (left + right) : 0.5 * (left - right)
        xbuf[BLOCK + n] = value
        if (value !== 0) any = true
      }
      this.mute[c] = any ? 0 : this.mute[c] + 1
      const hRe = this.xRe[c][this.head], hIm = this.xIm[c][this.head], h2 = this.x2[c][this.head]
      let newest = 0
      if (this.mute[c] >= 2) { hRe.fill(0); hIm.fill(0); h2.fill(0) }     // two blocks of zeros: their transform is zeros
      else {
        re.set(xbuf); im.fill(0)
        fft.run(re, im)
        for (let k = 0; k < K; k++) { hRe[k] = re[k]; hIm[k] = im[k]; h2[k] = re[k] * re[k] + im[k] * im[k]; newest += h2[k] }
      }
      this.energy[c][this.head] = newest
      let played = 0
      for (let p = 0; p < PARTS; p++) played += this.energy[c][p]
      this.live[c] = played >= QUIET                       // a reference that is silent takes no part at all
      if (this.live[c]) { playing = true; this.sounded[c] = true }
    }
    const { res } = this
    const e = new Float64Array(BLOCK), y = new Float64Array(BLOCK)
    // A microphone that gives nothing but zeros (muted) is treated as a block in which nothing plays: nothing is
    // subtracted from it (what would be is the playback's estimate, no sound of the room: muted after the path was
    // learnt, the output was the playback turned over, Codex on #77, round 3), nothing is learnt from it (a silence that
    // is no echo would teach the filter that there is no path) and nothing is forgotten.
    let quiet = true
    for (let n = 0; n < BLOCK; n++) if (pending[n * 3] !== 0) { quiet = false; break }
    const active = playing && !quiet
    if (active) this.first(e, y)
    else {
      // Nothing has played for the whole of the filter's length: nothing to subtract, nothing to learn, and nothing
      // forgotten either (how unsure the filter is does not shrink by itself while there is nothing to hear)
      for (let n = 0; n < BLOCK; n++) e[n] = pending[n * 3]
      re.fill(0, 0, BLOCK); re.set(e, BLOCK); im.fill(0)
      fft.run(re, im)
      for (let k = 0; k < K; k++) this.psi[k] = 0.9 * this.psi[k] + 0.1 * (re[k] * re[k] + im[k] * im[k])
      res.fill(0)
    }
    const known = this.known
    known.fill(0)
    // Does the filter still help? With a filter that is right, the microphone's power minus the output's is the echo
    // estimate's power (whoever else is speaking); with one that is off (the path changed at a stroke) it is less,
    // or negative. Only looked at while the echo estimate is at least half of what the microphone has.
    let dd = 0, ee = 0, yy = 0
    for (let n = 0; n < BLOCK; n++) { const d = pending[n * 3]; dd += d * d; ee += e[n] * e[n]; yy += y[n] * y[n] }
    this.sd = 0.85 * this.sd + 0.15 * dd; this.se = 0.85 * this.se + 0.15 * ee; this.sy = 0.85 * this.sy + 0.15 * yy
    this.still = dd === 0 ? this.still + 1 : 0
    this.blocks++
    const help = this.residue && this.sy > 1e-7 * BLOCK && this.sy > 0.5 * this.sd ? (this.sd - this.se) / this.sy : 1
    const off = help < 0.5 ? Math.min(2, 1 - help) : 0
    if (off) {
      // what such a filter leaves is echo: stage 2 is told, and stage 1 is made unsure again (below)
      re.fill(0, 0, BLOCK); re.set(y, BLOCK); im.fill(0)
      fft.run(re, im)
      for (let k = 0; k < K; k++) known[k] += off * (re[k] * re[k] + im[k] * im[k])
    }
    // The quick filter: can the output be foretold from the reference? (Its answer for this block comes before it
    // has learnt from this block.)
    let left: Float64Array | undefined
    if (this.quick && !active) {
      // Nothing plays: nothing can be foretold. The quick filter starts anew when something plays again, and its
      // power follows the output's meanwhile (a stale, small one beside a voice that has begun would look like
      // "foretold": found with a weak playback that came and went)
      for (const channel of this.qRe) for (const part of channel) part.fill(0)
      for (const channel of this.qIm) for (const part of channel) part.fill(0)
      this.qPower = this.se
    } else if (this.quick) {
      const candidate = new Float64Array(BLOCK), foretold = new Float64Array(BLOCK)
      this.foretell(e, candidate, foretold)
      if (this.se > 1e-7 * BLOCK && this.qPower < QUICK_FIRES * this.se) {
        // stage 1 is off: the output is the quick filter's, what it took out is what was left of the echo, and
        // (below) its correction is handed to stage 1
        left = candidate
        re.fill(0, 0, BLOCK); re.set(foretold, BLOCK); im.fill(0)
        fft.run(re, im)
        for (let k = 0; k < K; k++) known[k] += 2 * (re[k] * re[k] + im[k] * im[k])
      }
    }
    const given = left ?? e
    const cleaned = this.residue ? this.second(given, y, res, known, active) : given
    if (left) {
      // each filter gets its correction, and is made unsure by that correction's own size
      const gain2 = this.sizes
      for (let c = 0; c < this.qRe.length; c++) {
        gain2[c].fill(0)
        for (let p = 0; p < QUICK_PARTS; p++) {
          const qr = this.qRe[c][p], qi = this.qIm[c][p], wr = this.wRe[c][p], wi = this.wIm[c][p]
          for (let k = 0; k < K; k++) { gain2[c][k] += qr[k] * qr[k] + qi[k] * qi[k]; wr[k] += qr[k]; wi[k] += qi[k] }
          qr.fill(0); qi.fill(0)
        }
      }
      this.unsure(QUICK_UNSURE, gain2, 0)
      let power = 0
      for (let n = 0; n < BLOCK; n++) power += left[n] * left[n]
      this.qPower = this.se = power
    }
    if (off) {
      this.unsure(RELEARN * off, this.learnt(), 1e-4)
    }
    if (this.closed) {
      // Only the playback sounds, and the output still moves with it: the path is no longer the learnt one (the
      // volume was changed, something moved, the clocks drift). Stage 1 is made unsure again by as much, so that it
      // learns again; never while the voice is there (the gate is not closed then).
      const by = this.sum
      for (let k = 0; k < K; k++) by[k] = RELEARN * this.leak[k]
      this.unsure(by, this.learnt(), 1e-4)
    }
    for (let n = 0; n < BLOCK; n++) {
      const v = Math.round(Math.max(-1, Math.min(1, cleaned[n])) * 32767)
      out[at + n * 2] = v & 0xff
      out[at + n * 2 + 1] = (v >> 8) & 0xff
    }
  }

  /** The power of each reference's learnt path per bin, its parts together. (Each filter is made unsure by its OWN
   * path: by both together, two references kept each other unsure, and the voice went down with it under stereo
   * music.) */
  private learnt(): Float64Array[] {
    const gain2 = this.sizes
    for (let c = 0; c < this.wRe.length; c++) {
      gain2[c].fill(0)
      if (!this.sounded[c]) continue
      for (let p = 0; p < PARTS; p++) {
        const wr = this.wRe[c][p], wi = this.wIm[c][p]
        for (let k = 0; k < K; k++) gain2[c][k] += wr[k] * wr[k] + wi[k] * wi[k]
      }
    }
    return gain2
  }

  /** Every filter is made at least this unsure: `by` (one number, or one per bin) times its part's first
   * uncertainty times (its own size in that bin + `more`). A reference that has never sounded is left out: its
   * filter is as unsure as it can be. */
  private unsure(by: number | Float64Array, sizes: Float64Array[], more: number) {
    for (let c = 0; c < this.pc.length; c++) {
      if (!this.sounded[c]) continue
      const size = sizes[c]
      for (let p = 0; p < PARTS; p++) {
        const pc = this.pc[c][p], prior = this.prior[p]
        if (typeof by === "number") {
          const front = by * prior
          for (let k = 0; k < K; k++) { const value = front * (size[k] + more); if (pc[k] < value) pc[k] = value }
        } else for (let k = 0; k < K; k++) { const value = by[k] * prior * (size[k] + more); if (pc[k] < value) pc[k] = value }
      }
    }
  }

  /** Stage 1 for one block of `pending`: the echo estimate into `y`, the microphone minus it into `e`, what the
   * filters have not learnt yet into `res`; and the filters learn. */
  private first(e: Float64Array, y: Float64Array) {
    const { re, im, fft, pending, yRe, yIm, eRe, eIm, den, res, sumRe, sumIm, sum } = this
    yRe.fill(0); yIm.fill(0); den.fill(0)
    for (let c = 0; c < this.wRe.length; c++) {
      if (!this.live[c]) continue
      // this reference's echo estimate, and how much of the playback's power its filter is unsure of
      sumRe.fill(0); sumIm.fill(0); sum.fill(0)
      for (let p = 0; p < PARTS; p++) {
        const slot = (this.head + p) % PARTS
        const wr = this.wRe[c][p], wi = this.wIm[c][p], xr = this.xRe[c][slot], xi = this.xIm[c][slot], x2 = this.x2[c][slot], pc = this.pc[c][p]
        for (let k = 0; k < K; k++) {
          sumRe[k] += wr[k] * xr[k] - wi[k] * xi[k]
          sumIm[k] += wr[k] * xi[k] + wi[k] * xr[k]
          sum[k] += pc[k] * x2[k]
        }
      }
      for (let k = 0; k < K; k++) { yRe[k] += sumRe[k]; yIm[k] += sumIm[k]; den[k] += sum[k] }       // the estimates are summed
    }
    this.half(yRe, yIm)
    fft.run(re, im, true)
    for (let n = 0; n < BLOCK; n++) { y[n] = re[BLOCK + n] / M; e[n] = pending[n * 3] - y[n] }       // the subtraction
    // the error's spectrum, and what is in the microphone besides the modelled echo
    re.fill(0, 0, BLOCK); re.set(e, BLOCK); im.fill(0)
    fft.run(re, im)
    for (let k = 0; k < K; k++) {
      eRe[k] = re[k]; eIm[k] = im[k]
      this.psi[k] = 0.9 * this.psi[k] + 0.1 * (re[k] * re[k] + im[k] * im[k])
      den[k] += 2 * this.psi[k] + 1e-12
    }
    // the filters learn: every part of each by its own uncertainty
    const A2 = 0.9995 * 0.9995
    res.fill(0)
    for (let c = 0; c < this.wRe.length; c++) {
      if (!this.live[c]) continue
      const all = this.turn[c] < 64, one = this.turn[c] % PARTS
      sum.fill(0)
      for (let p = 0; p < PARTS; p++) {
        const slot = (this.head + p) % PARTS
        const wr = this.wRe[c][p], wi = this.wIm[c][p], xr = this.xRe[c][slot], xi = this.xIm[c][slot], x2 = this.x2[c][slot], pc = this.pc[c][p]
        for (let k = 0; k < K; k++) {
          const g = pc[k] / den[k]
          // W += g * conj(X) * E
          wr[k] += g * (xr[k] * eRe[k] + xi[k] * eIm[k])
          wi[k] += g * (xr[k] * eIm[k] - xi[k] * eRe[k])
          pc[k] = A2 * (1 - 0.5 * g * x2[k]) * pc[k]
        }
        if (all || p === one) {
          // a part of the filter is BLOCK samples long: what the update put beyond that is taken out again
          this.half(wr, wi)
          fft.run(re, im, true)
          for (let n = 0; n < BLOCK; n++) re[n] /= M
          re.fill(0, BLOCK); im.fill(0)
          fft.run(re, im)
          for (let k = 0; k < K; k++) { wr[k] = re[k]; wi[k] = im[k] }
        }
        for (let k = 0; k < K; k++) {
          pc[k] += (1 - A2) * (wr[k] * wr[k] + wi[k] * wi[k])
          sum[k] += 0.5 * pc[k] * x2[k]
        }
      }
      for (let k = 0; k < K; k++) res[k] += sum[k]
      this.turn[c]++
    }
  }

  /** The quick filter for one block of stage 1's output `e`: what it foretells into `foretold`, the output without
   * that into `left`; and it learns. */
  private foretell(e: Float64Array, left: Float64Array, foretold: Float64Array) {
    const { re, im, fft, yRe, yIm, eRe, eIm, den, sumRe, sumIm, sum } = this
    yRe.fill(0); yIm.fill(0); den.fill(1e-3)
    for (let c = 0; c < this.qRe.length; c++) {
      if (!this.live[c]) continue
      sumRe.fill(0); sumIm.fill(0); sum.fill(0)
      for (let p = 0; p < QUICK_PARTS; p++) {
        const slot = (this.head + p) % PARTS
        const qr = this.qRe[c][p], qi = this.qIm[c][p], xr = this.xRe[c][slot], xi = this.xIm[c][slot], x2 = this.x2[c][slot]
        for (let k = 0; k < K; k++) {
          sumRe[k] += qr[k] * xr[k] - qi[k] * xi[k]
          sumIm[k] += qr[k] * xi[k] + qi[k] * xr[k]
          sum[k] += x2[k]
        }
      }
      for (let k = 0; k < K; k++) { yRe[k] += sumRe[k]; yIm[k] += sumIm[k]; den[k] += sum[k] }
    }
    this.half(yRe, yIm)
    fft.run(re, im, true)
    let power = 0
    for (let n = 0; n < BLOCK; n++) { foretold[n] = re[BLOCK + n] / M; left[n] = e[n] - foretold[n]; power += left[n] * left[n] }
    re.fill(0, 0, BLOCK); re.set(left, BLOCK); im.fill(0)
    fft.run(re, im)
    for (let k = 0; k < K; k++) { eRe[k] = re[k] / den[k]; eIm[k] = im[k] / den[k] }
    const all = this.qTurn < 64, one = this.qTurn % QUICK_PARTS
    for (let c = 0; c < this.qRe.length; c++) {
      if (!this.live[c]) continue
      for (let p = 0; p < QUICK_PARTS; p++) {
        const slot = (this.head + p) % PARTS
        const qr = this.qRe[c][p], qi = this.qIm[c][p], xr = this.xRe[c][slot], xi = this.xIm[c][slot]
        for (let k = 0; k < K; k++) {
          qr[k] += xr[k] * eRe[k] + xi[k] * eIm[k]
          qi[k] += xr[k] * eIm[k] - xi[k] * eRe[k]
        }
        if (all || p === one) {
          this.half(qr, qi)
          fft.run(re, im, true)
          for (let n = 0; n < BLOCK; n++) re[n] /= M
          re.fill(0, BLOCK); im.fill(0)
          fft.run(re, im)
          for (let k = 0; k < K; k++) { qr[k] = re[k]; qi[k] = im[k] }
        }
      }
    }
    this.qTurn++
    this.qPower = 0.85 * this.qPower + 0.15 * power
  }

  /** A half spectrum (K bins) as the whole one in re/im, for the inverse transform of a real signal. */
  private half(hRe: Float64Array, hIm: Float64Array) {
    const { re, im } = this
    for (let k = 0; k < K; k++) { re[k] = hRe[k]; im[k] = hIm[k] }
    for (let k = 1; k < BLOCK; k++) { re[M - k] = hRe[k]; im[M - k] = -hIm[k] }
  }

  /** Stage 2 over one block of stage 1's output; gives the block before it (it works one block behind). `unsure`:
   * what stage 1 has not learnt yet; `known`: what is known to be left of the echo besides (a filter seen to be off,
   * what the quick filter foretold); `playing`: something has played within the filter's length. */
  private second(e: Float64Array, y: Float64Array, unsure: Float64Array, known: Float64Array, playing: boolean): Float64Array {
    const { re, im, fft, window, pe, py, leak, expected } = this
    this.ebuf.copyWithin(0, BLOCK); this.ebuf.set(e, BLOCK)
    this.ybuf.copyWithin(0, BLOCK); this.ybuf.set(y, BLOCK)
    for (let n = 0; n < M; n++) re[n] = this.ybuf[n] * window[n]
    im.fill(0)
    fft.run(re, im)
    const y2 = this.den                                             // (scratch: stage 1 is done with it)
    for (let k = 0; k < K; k++) y2[k] = re[k] * re[k] + im[k] * im[k]
    for (let n = 0; n < M; n++) re[n] = this.ebuf[n] * window[n]
    im.fill(0)
    fft.run(re, im)
    const eRe = this.eRe, eIm = this.eIm
    for (let k = 0; k < K; k++) {
      eRe[k] = re[k]; eIm[k] = im[k]
      const e2 = re[k] * re[k] + im[k] * im[k]
      pe[k] = 0.6 * pe[k] + 0.4 * e2
      py[k] = 0.6 * py[k] + 0.4 * y2[k]
      if (k === 4) this.level = 0
      if (k >= 4 && k < 225) this.level += pe[k]
      // how the output's power and the echo estimate's power move together: the share of the echo that comes back
      this.peSlow[k] = 0.95 * this.peSlow[k] + 0.05 * e2
      this.pySlow[k] = 0.95 * this.pySlow[k] + 0.05 * y2[k]
      const eh = e2 - this.peSlow[k], yh = y2[k] - this.pySlow[k]
      this.pey[k] = 0.95 * this.pey[k] + 0.05 * eh * yh
      this.pyy[k] = 0.95 * this.pyy[k] + 0.05 * yh * yh
      this.raw[k] = Math.max(0, Math.min(LEAK_MOST, this.pey[k] / (this.pyy[k] + 1e-20)))
    }
    // What stage 1 has not learnt may explain the output's power above what was heard before the playback began
    let scale = 1
    if (this.before) {
      this.paused = this.level < HEARD_ENDS * this.heard ? this.paused + 1 : 0
      if (this.paused > HEARD_PAUSE) this.heard = 0                 // the voice has stopped: what sounds next is not it
      if (!playing) { if (this.blocks > HEARD_AFTER) this.heard = Math.max(this.heard * HEARD_FALLS, this.level) }        // (blocks counts this one already)
      else {
        this.heard *= HEARD_FADES
        let whole = 0
        for (let k = 4; k < 225; k++) whole += unsure[k]
        whole *= 0.5
        const above = Math.max(0, this.level - this.heard)
        if (this.heard > HEARD_FLOOR && this.heard >= HEARD_COUNTS * this.level && whole > above) scale = above / whole
      }
    }
    let explained = 0, total = 0, sounding = 0
    for (let k = 0; k < K; k++) {
      let sum = 0
      for (let j = Math.max(0, k - 4); j <= Math.min(K - 1, k + 4); j++) sum += this.raw[j]     // smoothed over nine bins
      leak[k] = sum / 9
      expected[k] = 0.5 * (scale * unsure[k] + known[k]) + leak[k] * py[k]
      const wanted = this.over > 0 ? Math.max(this.floor, Math.min(1, 1 - (this.over * expected[k]) / (pe[k] + 1e-14))) : 1
      this.gain[k] = wanted < this.gain[k] ? wanted : 0.5 * this.gain[k] + 0.5 * wanted            // down at once, up over two blocks
      if (k >= 4 && k < 225) { explained += Math.min(expected[k], pe[k]); total += pe[k]; sounding += py[k] }      // 125 Hz to 7 kHz
    }
    let gate = 1
    if (this.gate) {
      const share = explained / (total + 1e-14)
      let target: number
      if (sounding <= 1e-6 * 221 || share < 0.3) { this.held = 12; target = 1 }                 // nothing plays, or the output is more than its residue: the voice
      else if (share > 0.6 && this.held <= 0) target = this.gateFloor                           // the output is what was expected to be left of the echo
      else { this.held--; target = this.held <= 0 ? this.gGate : 1 }
      this.closed = sounding > 1e-6 * 221 && share > 0.6 && this.held <= 0
      this.gGate = target > this.gGate ? target : 0.5 * this.gGate + 0.5 * target
      gate = this.gGate
    }
    for (let k = 0; k < K; k++) { const g = this.gain[k] * gate; re[k] = eRe[k] * g; im[k] = eIm[k] * g }
    for (let k = 1; k < BLOCK; k++) { re[M - k] = re[k]; im[M - k] = -im[k] }
    fft.run(re, im, true)
    const out = new Float64Array(BLOCK)
    for (let n = 0; n < BLOCK; n++) out[n] = (re[n] / M) * window[n] + this.tail[n]
    for (let n = 0; n < BLOCK; n++) this.tail[n] = (re[BLOCK + n] / M) * window[BLOCK + n]
    return out
  }
}
