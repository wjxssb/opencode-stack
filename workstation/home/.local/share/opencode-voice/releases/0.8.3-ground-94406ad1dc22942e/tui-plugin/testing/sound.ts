// Sounds for the tests, made here: nothing is recorded.

/** `ms` of a 220 Hz tone at `db` below full scale (undefined: none) over noise at `noise` dB, as 16-bit samples. */
export function tone(ms: number, db: number | undefined, noise = -60, seed = 1): Uint8Array {
  const samples = (ms * 16000) / 1000
  const out = new Uint8Array(samples * 2)
  const amplitude = db === undefined ? 0 : 32768 * Math.SQRT2 * 10 ** (db / 20)
  const hiss = 32768 * Math.sqrt(3) * 10 ** (noise / 20)
  let state = seed
  for (let index = 0; index < samples; index++) {
    state = (state * 1103515245 + 12345) & 0x7fffffff
    const value = Math.round(amplitude * Math.sin((2 * Math.PI * 220 * index) / 16000) + hiss * ((state / 0x3fffffff) - 1))
    const clipped = Math.max(-32768, Math.min(32767, value))
    out[index * 2] = clipped & 0xff
    out[index * 2 + 1] = (clipped >> 8) & 0xff
  }
  return out
}

export function join(...parts: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0))
  let at = 0
  for (const part of parts) { out.set(part, at); at += part.length }
  return out
}

/** Samples as a WAV file's bytes (16 kHz, one channel, 16 bits). */
export function wav(pcm: Uint8Array): Uint8Array {
  const header = Buffer.alloc(44)
  header.write("RIFF", 0); header.writeUInt32LE(36 + pcm.length, 4); header.write("WAVEfmt ", 8)
  header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(1, 22); header.writeUInt32LE(16000, 24)
  header.writeUInt32LE(32000, 28); header.writeUInt16LE(2, 32); header.writeUInt16LE(16, 34)
  header.write("data", 36); header.writeUInt32LE(pcm.length, 40)
  return new Uint8Array(Buffer.concat([header, Buffer.from(pcm)]))
}
