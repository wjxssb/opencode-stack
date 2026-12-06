// The model that reads conversations and writes memories: the user's Memory pick (~/.config/opencode/memory/controls.json, chosen
// in the TUI; Haiku 5.5 since 2026-11-29), through Core's own generate endpoint. Inside the server it is the plugin's
// `ctx.generate.chat`; from the command line, the same endpoint over HTTP with the service's own credentials (never printed).
// Every call is entered in the memory's ledger (purpose, model, tokens, time, outcome); no text is.

import { readFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"

const CONTROLS = path.join(os.homedir(), ".config/opencode/memory/controls.json")
const SERVICE = path.join(os.homedir(), ".local/state/opencode/service.json")

/** The model that judges what goes into a request unasked: the user's own Memory pick, without its thinking variant (it must
 * answer in a moment); null when there is no pick. */
export function judgePick(file = CONTROLS) {
  const pick = memoryPick(null, file)
  return pick ? pick.split("#")[0] : null
}

/** "anthropic/claude-haiku-5-5#medium" → {providerID, id, variant}. */
export function parsePick(pick) {
  const [ref, variant] = String(pick).split("#")
  const at = ref.indexOf("/")
  if (at <= 0) throw new Error(`not a model pick: ${pick}`)
  return { providerID: ref.slice(0, at), id: ref.slice(at + 1), ...(variant ? { variant } : {}) }
}

/**
 * The Memory pick the user made in the TUI; null when there is none. An absent pin means no model may read the user's
 * conversations (the TUI's own rule, util/memory-controls.ts), never a default (Codex on wjxssb/opencode-setup#73, P1).
 */
export function memoryPick(fallback = null, file = CONTROLS) {
  try {
    const value = JSON.parse(readFileSync(file, "utf8"))
    const pick = value?.model ?? value?.pick ?? value?.memory?.model ?? value?.selection
    if (typeof pick === "string" && pick.includes("/")) return pick
    if (pick && typeof pick === "object" && pick.providerID && pick.id) return `${pick.providerID}/${pick.id}${pick.variant ? "#" + pick.variant : ""}`
  } catch {}
  return fallback
}

/** A chat function over the server's HTTP endpoint (for the command line). */
export function httpChat(service = SERVICE) {
  const info = JSON.parse(readFileSync(service, "utf8"))
  const url = String(info.url ?? info.endpoint ?? "").replace(/\/$/, "")
  const auth = "Basic " + Buffer.from(`${info.username ?? "opencode"}:${info.password}`).toString("base64")
  return async (body, signal) => {
    const response = await fetch(`${url}/api/experimental/generate/chat`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: auth },
      body: JSON.stringify(body),
      signal,
    })
    const text = await response.text()
    if (!response.ok) throw new Error(`generate ${response.status}: ${text.slice(0, 300)}`)
    const value = JSON.parse(text)
    return value.data ?? value
  }
}

/** The JSON in a model's answer: as it is, or inside a ```json fence, or the outermost {...}. */
export function parseJSON(text) {
  const raw = String(text ?? "").trim()
  const fenced = raw.match(/```(?:json)?\s*([\s\S]*?)```/)
  for (const candidate of [raw, fenced?.[1], raw.slice(raw.indexOf("{"), raw.lastIndexOf("}") + 1)]) {
    if (!candidate) continue
    try {
      return JSON.parse(candidate)
    } catch {}
  }
  throw Object.assign(new Error("the answer is not JSON"), { code: "UNREADABLE_ANSWER" })
}

/**
 * ask({purpose, system, user, schema, maxTokens}) → parsed JSON. `chat` is ctx.generate.chat or httpChat(); `store` keeps the
 * ledger. A failed call is retried once (a schema-less JSON request then), and recorded either way.
 */
export function createAsk({ chat, store, pick = () => memoryPick(), timeoutMs = 120_000 }) {
  /** The model that answers now (the pick as chosen, with its variant), for the record of who wrote a fact. */
  ask.model = () => (typeof pick === "function" ? pick() : pick) || null
  return ask
  async function ask({ purpose, system, user, schema, maxTokens = 4000 }) {
    const chosen = typeof pick === "function" ? pick() : pick
    if (!chosen) throw Object.assign(new Error("no Memory model is chosen: nothing is sent"), { code: "NO_MEMORY_PIN" })
    const model = parsePick(chosen)
    const attempt = async (format) => {
      const started = performance.now()
      const controller = new AbortController()
      let timer
      // The host's chat may not take a signal (Core's plugin adapter, 2026-11-30): the wait itself ends at the deadline, so a
      // stalled provider never holds the caller (Codex on #73); the signal still goes along for a host that can stop it.
      const deadline = new Promise((_, reject) => {
        timer = setTimeout(() => {
          controller.abort()
          reject(Object.assign(new Error(`no answer within ${timeoutMs} ms`), { code: "MODEL_TIMEOUT" }))
        }, timeoutMs)
      })
      deadline.catch(() => {})
      try {
        const result = await Promise.race([deadline, chat(
          {
            model,
            messages: [
              { role: "system", content: system },
              { role: "user", content: user },
            ],
            maxTokens,
            controls: "advisory",
            responseFormat: format,
          },
          controller.signal,
        )])
        const answer = result?.message ?? result?.data?.message
        const usage = result?.usage ?? result?.data?.usage
        const value = parseJSON(answer?.content)
        store?.ledger({
          purpose,
          model: `${model.providerID}/${model.id}`,
          input_tokens: usage?.inputTokens,
          output_tokens: usage?.outputTokens,
          ms: Math.round(performance.now() - started),
          ok: true,
        })
        return value
      } catch (error) {
        store?.ledger({ purpose, model: `${model.providerID}/${model.id}`, ms: Math.round(performance.now() - started), ok: false, error: String(error?.message ?? error).slice(0, 200) })
        throw error
      } finally {
        clearTimeout(timer)
      }
    }
    try {
      return await attempt(schema ? { type: "json_schema", json_schema: { name: purpose.replace(/[^a-z0-9_]/gi, "_"), schema } } : { type: "json_object" })
    } catch (error) {
      if (error?.code === "MODEL_TIMEOUT") throw error
      return await attempt({ type: "json_object" })
    }
  }
}
