// UACMC Phase 1: one registry of Precision Pins over Core's own transcript (the single source of truth).
//
// A pin names a byte range of one block of one Core message, with the hash of those bytes and of the whole block:
//   { id, session_id, message_id, seq, block, start, end, hash, block_hash, origin, created_at }
// Blocks are the units Core stores, addressed without copying them:
//   "text"            a user message's typed text (data.text, exactly as Core keeps it)
//   "args"            a command turn's typed arguments (metadata "opencode.command.arguments")
//   "text:<i>"        the i-th content part of an assistant message, when it is a text part
//   "tool:<id>:in"    a tool call's input, as canonical JSON (keys sorted)
//   "tool:<id>:out"   a tool call's output text
// Offsets are UTF-8 bytes. A pin is never trusted for what it says: verify() reads the block again from Core and checks the
// hashes. Nothing here asks a model; nothing here keeps a second copy of the transcript (the span's text is read back from
// Core when it is needed, and only a pin's hash is stored).

import { createHash } from "node:crypto"

export const sha = (bytes) => createHash("sha256").update(bytes).digest("hex")
const enc = new TextEncoder()
const dec = new TextDecoder("utf-8", { fatal: false })
export const bytesOf = (text) => Buffer.from(enc.encode(String(text ?? "")))

/** JSON with sorted keys: a tool input's bytes must not depend on the order a model wrote its keys in. */
export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`
  if (value && typeof value === "object")
    return `{${Object.keys(value)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${canonical(value[k])}`)
      .join(",")}}`
  return JSON.stringify(value ?? null)
}

const toolOutput = (state) => {
  const c = state?.content ?? state?.output
  if (typeof c === "string") return c
  if (Array.isArray(c)) return c.map((x) => (typeof x === "string" ? x : typeof x?.text === "string" ? x.text : "")).join("\n")
  if (typeof c?.text === "string") return c.text
  return typeof state?.error === "string" ? state.error : ""
}

/** The addressable blocks of one Core message row ({type, data}): Map block → Buffer. */
export function blocks(type, data) {
  const out = new Map()
  if (!data || typeof data !== "object") return out
  if (type === "user") {
    if (typeof data.text === "string" && data.text) out.set("text", bytesOf(data.text))
    const args = data.metadata?.["opencode.command.arguments"]
    if (typeof args === "string" && args) out.set("args", bytesOf(args))
    return out
  }
  if (type === "assistant") {
    const parts = Array.isArray(data.content) ? data.content : []
    parts.forEach((part, i) => {
      if (part?.type === "text" && typeof part.text === "string" && part.text) out.set(`text:${i}`, bytesOf(part.text))
      else if (part?.type === "tool" && part.id) {
        out.set(`tool:${part.id}:in`, bytesOf(canonical(part.state?.input ?? {})))
        const o = toolOutput(part.state)
        if (o) out.set(`tool:${part.id}:out`, bytesOf(o))
      }
    })
  }
  return out
}

// ---------------------------------------------------------------- locating a quote
const SPACE = new Set([0x20, 0x09, 0x0a, 0x0d, 0x0b, 0x0c])
/** The block's bytes with every run of whitespace squeezed to nothing, and for each kept byte its offset in the block. */
function squeezed(buf) {
  const keep = []
  const at = []
  for (let i = 0; i < buf.length; i++)
    if (!SPACE.has(buf[i])) {
      keep.push(buf[i])
      at.push(i)
    }
  return { bytes: Buffer.from(keep), at }
}

function allIndexes(hay, needle) {
  const found = []
  if (!needle.length) return found
  for (let i = hay.indexOf(needle); i !== -1; i = hay.indexOf(needle, i + 1)) found.push(i)
  return found
}

/**
 * Where a quote sits in a block: [{start, end, exact}] in the block's bytes. Exact bytes first; when a quote was stored with
 * its whitespace changed (Memory's evidence keeps squeezed quotes), a match that ignores whitespace, mapped back to the
 * block's own bytes, so the pin covers what Core holds, not what the quote looked like.
 */
export function locate(block, quote) {
  const q = bytesOf(quote)
  const exact = allIndexes(block, q).map((s) => ({ start: s, end: s + q.length, exact: true }))
  if (exact.length) return exact
  const b = squeezed(block)
  const n = squeezed(q).bytes
  if (n.length < 4) return []
  return allIndexes(b.bytes, n).map((s) => ({ start: b.at[s], end: b.at[s + n.length - 1] + 1, exact: false }))
}

// ---------------------------------------------------------------- pins
export function pinID(p) {
  return `pin_${sha(`${p.session_id}\u0000${p.message_id}\u0000${p.block}\u0000${p.start}\u0000${p.end}\u0000${p.hash}`).slice(0, 32)}`
}

/** A pin over [start, end) of `block` (a Buffer) in the given message. Throws on a range outside the block or one that cuts a character. */
export function make({ session_id, message_id, seq = null, block: name, bytes, start, end, origin, at = Date.now() }) {
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end > bytes.length || start >= end)
    throw new Error(`pin range ${start}..${end} is outside block ${name} (${bytes.length} bytes)`)
  if (!boundary(bytes, start) || !boundary(bytes, end)) throw new Error(`pin range ${start}..${end} cuts a UTF-8 character in ${name}`)
  const p = { session_id, message_id, seq, block: name, start, end, hash: sha(bytes.subarray(start, end)), block_hash: sha(bytes), origin: String(origin ?? "host"), created_at: at }
  return { id: pinID(p), ...p }
}
/** True when `i` is at a UTF-8 character boundary of `buf` (not a continuation byte 10xxxxxx). */
const boundary = (buf, i) => i === 0 || i === buf.length || (buf[i] & 0xc0) !== 0x80

/**
 * Check a pin against the block Core holds now (`bytes`, or null when the message or block is gone):
 *   valid  the block is unchanged; the range holds the pinned bytes
 *   moved  the block changed, the pinned bytes occur in it exactly once: `pin` is the re-pinned range
 *   stale  the block changed and the pinned bytes are not in it, or occur more than once (no guess is made)
 *   gone   the message or the block no longer exists (deleted session, erased turn)
 */
export function verify(pin, bytes, text) {
  if (!bytes) return { state: "gone" }
  if (sha(bytes) === pin.block_hash && sha(bytes.subarray(pin.start, pin.end)) === pin.hash) return { state: "valid" }
  // The pinned text is only known through its hash here, unless the caller holds it (a quote it is checking).
  if (typeof text !== "string") return { state: "stale" }
  const t = bytesOf(text)
  if (sha(t) !== pin.hash) return { state: "stale" }
  const at = allIndexes(bytes, t)
  if (at.length !== 1) return { state: "stale" }
  return { state: "moved", pin: make({ ...pin, bytes, start: at[0], end: at[0] + t.length, at: pin.created_at }) }
}

/** The text a valid pin covers, read from the block Core holds (never from a stored copy). */
export const spanText = (pin, bytes) => dec.decode(bytes.subarray(pin.start, pin.end))

// ---------------------------------------------------------------- reading Core (read-only)
/** The message row a pin or a quote refers to: by Core's message id, else by (session, seq). */
export function message(core, { session_id, message_id, seq }) {
  if (message_id)
    return core.query("SELECT id, session_id, seq, type, data FROM session_message WHERE id = ? AND session_id = ?").get(message_id, session_id) ?? null
  if (seq !== null && seq !== undefined)
    return core.query("SELECT id, session_id, seq, type, data FROM session_message WHERE session_id = ? AND seq = ?").get(session_id, seq) ?? null
  return null
}

const parsed = (row) => {
  try {
    return JSON.parse(row.data)
  } catch {
    return null
  }
}

// Pins of other kinds than Core's transcript (UEG elements: a function, a section, a key of a file) are read by the module
// that owns their source, registered here: one pin registry, one verify, one place that dispatches. A reader returns the
// pinned block's bytes as its source holds them now, or null; why(pin) says why there are none: "gone" (the element or
// the artifact no longer exists), "unavailable" (its source cannot be read now), "outdated" (the source changed since the
// projection was brought up to date: check again after a sync).
const readers = new Map()
export function useReader(kind, reader) {
  readers.set(kind, reader)
}
export const pinKind = (pin) => pin?.kind ?? "transcript"
/** Why a pin of another kind has no bytes now (null for a transcript pin, whose absence is always "gone"). */
export function whyUnread(pin) {
  const k = pinKind(pin)
  return k === "transcript" ? null : (readers.get(k)?.why?.(pin) ?? "unavailable")
}

/** The bytes of one block of a Core message as Core holds it now (or of another kind's block, by its reader), or null. */
export function read(core, pin) {
  if (pinKind(pin) !== "transcript") {
    const r = readers.get(pinKind(pin))
    return r ? (r.read(pin) ?? null) : null
  }
  const row = message(core, pin)
  if (!row) return null
  return blocks(row.type, parsed(row)).get(pin.block) ?? null
}

/**
 * Pin a quote: find it in the message Core holds at (session, message id | seq) and return pins for the occurrences, or a
 * reason it cannot be pinned. A quote may sit in any block of that message; when it occurs more than once the caller gets
 * every place (ambiguous) and decides; nothing is chosen for it.
 *   { pins: [...], row } | { error: "no-message" | "not-found" | "ambiguous", candidates? }
 */
export function pinQuote(core, { session_id, message_id = null, seq = null, quote, origin }) {
  const row = message(core, { session_id, message_id, seq })
  if (!row) return { error: "no-message" }
  const all = []
  for (const [name, bytes] of blocks(row.type, parsed(row)))
    for (const hit of locate(bytes, quote)) all.push(make({ session_id: row.session_id, message_id: row.id, seq: row.seq, block: name, bytes, start: hit.start, end: hit.end, origin }))
  if (!all.length) return { error: "not-found" }
  if (all.length > 1) return { error: "ambiguous", candidates: all }
  return { pins: all, row }
}
