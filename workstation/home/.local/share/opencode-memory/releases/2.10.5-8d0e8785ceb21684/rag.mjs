// Embedding and reranking through the opencode-rag daemon (Qwen3-Embedding-0.6B and Qwen3-Reranker-0.6B, the models Engineering
// Memory already uses; PROTOCOL.md of v100-unified-rag-node). Frames: one type byte ("J" JSON), a 4-byte big-endian length, the
// payload. A hello with the token comes first. When the daemon cannot answer (the card busy with the user's training, too hot,
// the link down), memory works without it: lexical recall, no rerank, vectors filled in later.

import net from "node:net"
import { readFileSync } from "node:fs"
import os from "node:os"

export const EMBEDDER = "qwen3-embedding-0.6b#f82522fc5679"
export const RERANKER = "qwen3-reranker-0.6b#bf2a2d8703eb"

function frame(value) {
  const body = Buffer.from(JSON.stringify(value), "utf8")
  const head = Buffer.alloc(5)
  head[0] = 0x4a
  head.writeUInt32BE(body.length, 1)
  return Buffer.concat([head, body])
}

/** The token: the daemon's settings name the file it is in. Never logged. */
export function readToken(settingsFile, tokenFile) {
  const named = tokenFile ?? JSON.parse(readFileSync(settingsFile, "utf8")).rag_token_file
  const file = named.startsWith("~/") ? os.homedir() + named.slice(1) : named
  return readFileSync(file, "utf8").trim()
}

function f16(bits) {
  const sign = bits & 0x8000 ? -1 : 1
  const exponent = (bits >> 10) & 0x1f
  const fraction = bits & 0x3ff
  if (exponent === 0) return sign * 2 ** -14 * (fraction / 1024)
  if (exponent === 31) return fraction ? NaN : sign * Infinity
  return sign * 2 ** (exponent - 15) * (1 + fraction / 1024)
}

/** base64 little-endian float16 rows → Float32Array rows. */
export function decodeVectors(vectors) {
  const bytes = Buffer.from(vectors.f16, "base64")
  const out = []
  for (let row = 0; row < vectors.n; row++) {
    const vec = new Float32Array(vectors.dim)
    for (let i = 0; i < vectors.dim; i++) vec[i] = f16(bytes.readUInt16LE((row * vectors.dim + i) * 2))
    out.push(vec)
  }
  return out
}

/**
 * One connection, opened on first use and kept; requests go one after another. `call` rejects with an Error whose `code` is the
 * daemon's (GPU_BUSY, MODEL_LOADING, …) or "UNREACHABLE"/"TIMEOUT".
 */
export function createRag({ socket, token, name = "opencode-memory", timeoutMs = 4000 }) {
  let conn = null
  let generation = 0
  let opening = null
  let buffer = Buffer.alloc(0)
  let waiting = []
  let chain = Promise.resolve()
  let downUntil = 0

  const fail = (error) => {
    generation++
    const pending = waiting
    waiting = []
    for (const w of pending) w.reject(error)
    try {
      conn?.destroy()
    } catch {}
    conn = null
    opening = null
    buffer = Buffer.alloc(0)
  }

  const onData = (chunk) => {
    buffer = Buffer.concat([buffer, chunk])
    while (buffer.length >= 5) {
      const length = buffer.readUInt32BE(1)
      if (buffer.length < 5 + length) return
      const body = buffer.subarray(5, 5 + length)
      buffer = buffer.subarray(5 + length)
      let value
      try {
        value = JSON.parse(body.toString("utf8"))
      } catch {
        value = { type: "error", code: "BAD_FRAME" }
      }
      waiting.shift()?.resolve(value)
    }
  }

  const next = () => new Promise((resolve, reject) => waiting.push({ resolve, reject }))

  const connect = () => {
    if (conn) return Promise.resolve()
    if (opening) return opening
    opening = new Promise((resolve, reject) => {
      const c = net.createConnection(socket)
      // A timed-out socket can deliver its close after the next queued call
      // has opened another socket. Never tear down a successor's requests.
      const owner = generation
      const lost = (error) => {
        if (owner === generation) fail(error)
        reject(error)
      }
      const timer = setTimeout(() => {
        c.destroy()
        lost(Object.assign(new Error("rag connect timeout"), { code: "TIMEOUT" }))
      }, timeoutMs)
      c.on("error", (error) => {
        clearTimeout(timer)
        lost(Object.assign(new Error(`rag: ${error.code ?? error.message}`), { code: "UNREACHABLE" }))
      })
      c.on("close", () => {
        clearTimeout(timer)
        lost(Object.assign(new Error("rag connection closed"), { code: "UNREACHABLE" }))
      })
      c.on("data", chunk => { if (owner === generation) onData(chunk) })
      c.on("connect", async () => {
        if (owner !== generation) return c.destroy()
        conn = c
        const answer = next()
        c.write(frame({ type: "hello", protocol: [1], token, client: { name, version: "2" } }))
        try {
          const welcome = await answer
          clearTimeout(timer)
          if (welcome.type !== "welcome") throw Object.assign(new Error(`rag hello: ${welcome.code ?? welcome.type}`), { code: welcome.code ?? "UNAUTHORIZED" })
          resolve()
        } catch (error) {
          clearTimeout(timer)
          lost(error)
        }
      })
    })
    return opening
  }

  // `fence()`: asked right before the request is written, after its turn came and the connection is up (127a 2): a request
  // whose words may no longer go out is not written
  const request = (value, ms, fence = null) => {
    // The deadline starts when the request is made, not when its turn comes: a recall that waited out its time behind
    // another request fails at once instead of answering late (Codex on #73).
    const deadline = Date.now() + (ms ?? timeoutMs)
    let phase = "queue"
    const lateError = () => Object.assign(new Error("rag deadline passed during " + phase), { code: "TIMEOUT", phase })
    const run = async () => {
      if (Date.now() >= deadline) throw lateError()
      phase = "connect"
      if (Date.now() < downUntil) throw Object.assign(new Error("rag recently unreachable"), { code: "UNREACHABLE" })
      try {
        await connect()
      } catch (error) {
        downUntil = Date.now() + 30_000
        throw error
      }
      // the request is written by the fence, inside its authorization (recall.mjs bounded; 129a 2), or at once with none
      let answer = null
      phase = "queue"
      const write = () => {
        if (Date.now() >= deadline) throw lateError()
        phase = "request"
        answer = next()
        // Carry the remaining queue + inference budget across the existing IPC.
        // A client timing out must not leave minutes of orphaned CPU work behind.
        const left = Math.max(1, Math.ceil(deadline - Date.now()))
        const payload = value.type === "embed" ? { ...value, within_ms: left }
          : value.within_ms ? { ...value, within_ms: Math.min(value.within_ms, left) } : value
        conn.write(frame(payload))
      }
      if (fence) await fence(write)
      else write()
      if (!answer) throw Object.assign(new Error("the request was not written"), { code: "WITHDRAWN" })
      let timer
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => {
          fail(Object.assign(new Error("rag timeout"), { code: "TIMEOUT" }))
          reject(Object.assign(new Error("rag timeout"), { code: "TIMEOUT" }))
        }, Math.max(1, deadline - Date.now()))
      })
      try {
        const result = await Promise.race([answer, timeout])
        if (result.type === "error") throw Object.assign(new Error(`rag ${result.code}`), { code: result.code, retryable: result.retryable })
        return result
      } finally {
        clearTimeout(timer)
      }
    }
    const result = chain.then(run, run)
    chain = result.catch(() => undefined)
    // The caller waits no longer than its deadline even while another request holds the connection (Codex on #73): the
    // queued run still goes in order and skips itself once its time has passed.
    let wait
    const late = new Promise((_, reject) => {
      wait = setTimeout(() => reject(lateError()), Math.max(1, deadline - Date.now()))
    })
    late.catch(() => {})
    return Promise.race([result, late]).finally(() => clearTimeout(wait))
  }

  return {
    /** Unit vectors (1024) for texts; kind "query" adds the daemon's instruction, "passage" embeds the text as it is. */
    async embed(texts, kind = "passage", ms, fence = null) {
      const out = []
      for (let i = 0; i < texts.length; i += 64) {
        const slice = texts.slice(i, i + 64).map((t) => String(t).slice(0, 4000))
        const answer = await request({ type: "embed", texts: slice, kind, task: "docs", expect: EMBEDDER }, ms, fence)
        out.push(...decodeVectors(answer.vectors))
      }
      return out
    },
    /** A relevance score per text (higher is more relevant: logit of yes minus no). */
    async rerank(query, texts, ms, fence = null) {
      const scores = []
      for (let i = 0; i < texts.length; i += 128) {
        const answer = await request(
          { type: "rerank", query: String(query).slice(0, 4000), texts: texts.slice(i, i + 128).map((t) => String(t).slice(0, 2000)), task: "docs", expect: RERANKER, ...(ms ? { within_ms: ms } : {}) },
          ms ? ms + 500 : undefined,
          fence,
        )
        scores.push(...answer.scores)
      }
      return scores
    },
    close: () => fail(Object.assign(new Error("closed"), { code: "CLOSED" })),
  }
}

export const cosine = (a, b) => {
  let s = 0
  for (let i = 0; i < a.length; i++) s += a[i] * b[i]
  return s
}
