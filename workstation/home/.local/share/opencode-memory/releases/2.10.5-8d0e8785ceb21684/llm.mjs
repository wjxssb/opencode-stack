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

/** The JSON in a model's answer: strips <think> blocks, tries raw/fenced/balanced objects, then constrained syntax repair. */
function stripThink(text) {
  return String(text ?? "").replace(/<think>[\s\S]*?<\/think>/gi, "").trim()
}

function balancedObjects(text) {
  const out = []
  for (let i = 0; i < text.length; i++) {
    if (text[i] !== "{") continue
    let depth = 0
    let inStr = false
    let esc = false
    for (let j = i; j < text.length; j++) {
      const ch = text[j]
      if (inStr) {
        if (esc) esc = false
        else if (ch === "\\") esc = true
        else if (ch === '"') inStr = false
        continue
      }
      if (ch === '"') inStr = true
      else if (ch === "{") depth++
      else if (ch === "}" && --depth === 0) {
        out.push(text.slice(i, j + 1))
        break
      }
    }
  }
  return out
}

function escapeControlInStrings(text) {
  let out = ""
  let inStr = false
  let esc = false
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (inStr) {
      if (esc) {
        esc = false
        out += ch
      } else if (ch === "\\") {
        esc = true
        out += ch
      } else if (ch === '"') {
        inStr = false
        out += ch
      } else if (ch === "\n") out += "\\n"
      else if (ch === "\r") out += "\\r"
      else if (ch === "\t") out += "\\t"
      else out += ch
    } else {
      if (ch === '"') inStr = true
      out += ch
    }
  }
  return out
}

/** Constrained syntax-only JSON repair: never invents fields or values. */
export function repairJSON(text) {
  let s = escapeControlInStrings(String(text ?? "").trim())
  // Remove trailing commas before } or ]
  s = s.replace(/,\s*([}\]])/g, "$1")
  try {
    return JSON.parse(s)
  } catch {}
  // If truncated inside an open structure, trim back to the last complete element/value boundary and close brackets.
  const start = s.indexOf("{")
  if (start < 0) return null
  s = s.slice(start)
  const stack = []
  let inStr = false
  let esc = false
  let lastSafe = -1
  for (let i = 0; i < s.length; i++) {
    const ch = s[i]
    if (inStr) {
      if (esc) esc = false
      else if (ch === "\\") esc = true
      else if (ch === '"') inStr = false
      continue
    }
    if (ch === '"') inStr = true
    else if (ch === "{" || ch === "[") stack.push(ch)
    else if (ch === "}" || ch === "]") {
      stack.pop()
      lastSafe = i + 1
      if (!stack.length) break
    }
  }
  if (!stack.length) return null
  // Trim trailing incomplete element after comma if needed, then close open containers
  const cut = (lastSafe > 0 ? s.slice(0, lastSafe) : s).replace(/,\s*$/, "").replace(/,\s*([}\]])/g, "$1")
  // Recompute stack on cut
  const rem = []
  inStr = false
  esc = false
  for (const ch of cut) {
    if (inStr) {
      if (esc) esc = false
      else if (ch === "\\") esc = true
      else if (ch === '"') inStr = false
      continue
    }
    if (ch === '"') inStr = true
    else if (ch === "{" || ch === "[") rem.push(ch)
    else if (ch === "}" || ch === "]") rem.pop()
  }
  if (inStr || !rem.length) return null
  const closed = cut + rem.reverse().map((c) => (c === "{" ? "}" : "]")).join("")
  try {
    return JSON.parse(closed)
  } catch {
    return null
  }
}

/** The shapes parseJSON made, by the error it threw: errorLine keeps only these. */
const made = new WeakMap()

export function parseJSON(text) {
  const cleaned = stripThink(text)
  const fenced = [...cleaned.matchAll(/```(?:json)?\s*([\s\S]*?)```/gi)].map((m) => m[1])
  const firstBrace = cleaned.indexOf("{")
  const balanced = balancedObjects(cleaned)
  const topBalanced = balanced.filter((b) => cleaned.indexOf(b) === firstBrace)
  const innerBalanced = balanced.filter((b) => cleaned.indexOf(b) !== firstBrace)
  for (const candidate of [cleaned, ...fenced, ...topBalanced]) {
    if (!candidate) continue
    try {
      return JSON.parse(candidate)
    } catch {}
  }
  const outerRepairCandidates = [cleaned, ...fenced, ...(firstBrace >= 0 ? [cleaned.slice(firstBrace)] : [])]
  for (const candidate of outerRepairCandidates) {
    if (!candidate) continue
    const repaired = repairJSON(candidate)
    if (repaired && typeof repaired === "object") return repaired
  }
  for (const candidate of innerBalanced) {
    try {
      return JSON.parse(candidate)
    } catch {}
  }
  // What was answered is told by its shape, never its words: a model's answer may say again what it was sent, and a diagnostic
  // kept in Memory's file is outside what a withdrawal reaches (86a 1).
  const raw = String(text ?? "")
  const shape = (raw.trim().match(/^\S/)?.[0] ?? "").replace(/[\p{L}\p{N}]/u, "a")
  const rawPreview = `${raw.length} chars, ${raw.split("\n").length} lines, starts with ${JSON.stringify(shape)}${raw.includes("{") ? ", has {" : ""}`
  const error = Object.assign(new Error("the answer is not JSON"), { code: "UNREADABLE_ANSWER", rawPreview })
  made.set(error, rawPreview)
  throw error
}

/** Core's typed reason for a failed generation (AIError.reason), wherever the error carries it: the provider failing (5xx, rate
 *  limit) or the transport. */
function providerTrouble(error) {
  return typedReason(error, (tag, status) => /^(?:AI\.Error\.)?(?:ProviderInternal|Transport)$/.test(tag) || (status >= 500 && status <= 599))
}
/** A rate limit, by Core's typed reason or its status: the provider's own word that it is busy, whatever was asked. */
function rateLimited(error) {
  return typedReason(error, (tag, status) => /^(?:AI\.Error\.)?RateLimit$/.test(tag) || status === 429)
}
/** A request that never reached the model: Core's typed Transport error before anything was sent (release re-review of
 *  d7d63f0: no prompt can cause it, so it is never charged). */
function notSent(error) {
  for (const x of [error, error?.reason, error?.cause, error?.cause?.reason, error?.error, error?.data]) {
    if (!x || typeof x !== "object" || !/^(?:AI\.Error\.)?Transport$/.test(String(x._tag ?? ""))) continue
    if (x.delivery === "not-sent" || ["prepare", "queue", "connect"].includes(x.phase)) return true
  }
  return false
}
function typedReason(error, test) {
  for (const x of [error, error?.reason, error?.cause, error?.cause?.reason, error?.error, error?.data]) {
    if (!x || typeof x !== "object") continue
    if (test(String(x._tag ?? ""), Number(x.status ?? x.statusCode))) return true
  }
  return false
}

/** Core's typed reason for a stream that ended before its end (InvalidProviderOutput, classification incomplete-stream). */
function streamCut(error) {
  return [error, error?.reason, error?.cause, error?.cause?.reason, error?.error, error?.data].some((x) => x && typeof x === "object" && x.classification === "incomplete-stream")
}

const FAILURE_RULES = [
  { kind: "no_memory_pin", match: (e, m) => e?.code === "NO_MEMORY_PIN" || /no Memory model is chosen/i.test(m), permanent: true },
  { kind: "quota_exhausted", match: (_e, m) => /credit balance|insufficient[_ ]?(?:quota|credit|funds)|quota.*exceeded|purchase credits/i.test(m), quotaStop: true },
  { kind: "auth_permanent", match: (_e, m) => /\b40[13]\b|invalid[_ ]?api[_ ]?key|unauthori[sz]ed|forbidden/i.test(m), permanent: true },
  { kind: "request_incompatible", match: (_e, m) => /tool_choice.*not supported|did not return the structured result|structured_result_missing|schema refused/i.test(m), schemaIncompatible: true, retryJsonObject: true },
  { kind: "gateway_stopping", match: (_e, m) => /gateway_stopping/i.test(m), globalPause: true, deferReason: "gateway_stopping" },
  { kind: "gaming_mode_active", match: (_e, m) => /gaming_mode_active|model_temporarily_unavailable/i.test(m), globalPause: true, deferReason: "gaming_mode_active" },
  { kind: "model_timeout", match: (e, m) => e?.code === "MODEL_TIMEOUT" || /no answer within \d+ ms|operation was aborted|AbortError/i.test(m), temporary: true, deferReason: "timeout" },
  { kind: "sqlite_fk", match: (e, m) => String(e?.code ?? "") === "SQLITE_CONSTRAINT_FOREIGNKEY" || /FOREIGN KEY constraint failed/i.test(m), temporary: true, deferReason: "db_race" },
  { kind: "no_location", match: (_e, m) => /no Location of the plugin is open/i.test(m), temporary: true, deferReason: "no_location" },
  // Busy, in the provider's own words: a rate limit or overloaded. Nothing a prompt causes; reading pauses for everyone.
  // Or never reached at all (release re-review of d7d63f0): no server listening, no such host, the model still loading.
  { kind: "model_unavailable", match: (e, m) => rateLimited(e) || notSent(e) || /rate[_ ]?limit|\b429\b|overloaded|ECONNREFUSED|ENOTFOUND|\bloading model\b/i.test(m), globalPause: true, deferReason: "model_unavailable" },
  // The provider or the way to it failed: Core's typed reason (ProviderInternal, Transport, a 5xx), a cut stream, a 503 or a
  // dropped connection known by its words (F-1 soak, 2026-12-11: these were charged to the session and poisoned its turn). One
  // prompt can cause each of them too (llama-server answers 500 to a prompt it cannot decode, aborts a stream, or dies), so
  // all are suspect (release review of 8947236 and ff9ce17): the first time reading pauses for everyone; when it happens to
  // the same session again after another session read fine since, the engine charges the session.
  { kind: "model_unavailable", match: (e) => providerTrouble(e), globalPause: true, suspect: true, deferReason: "model_unavailable" },
  { kind: "stream_cut", match: (e, m) => streamCut(e) || /stream ended without finish_reason|incomplete-stream|premature close|other side closed/i.test(m), globalPause: true, suspect: true, deferReason: "model_unavailable" },
  { kind: "model_unavailable", match: (_e, m) => /\b(?:model|service) (?:is )?(?:currently |temporarily )?unavailable\b|\b50[0234]\b|ServiceUnavailable|Internal Server Error|Bad Gateway|Gateway Timeout|ECONNRESET|socket hang up|fetch failed|response ended unexpectedly|Connection lost while reading|server had an error/i.test(m), globalPause: true, suspect: true, deferReason: "model_unavailable" },
  { kind: "non_json", match: (e, m) => e?.code === "UNREADABLE_ANSWER" || /the answer is not JSON|the answer has no facts list/i.test(m), ownFault: true, retryJsonObject: true },
]

/**
 * What is kept of a failure (ledger, progress, diagnostics): its kind, told in the words the readers of those rows look for, with
 * the HTTP status and error code, never the error's own text: a provider's error body may say again what it was sent, and a row
 * kept in Memory's file is outside what a withdrawal reaches (87a 1).
 */
const SAID = {
  non_json: "the answer is not JSON",
  model_timeout: "operation was aborted",
  request_incompatible: "did not return the structured result",
  quota_exhausted: "quota exceeded",
  auth_permanent: "unauthorized",
  gaming_mode_active: "gaming_mode_active",
  gateway_stopping: "gateway_stopping",
  model_unavailable: "model unavailable",
  stream_cut: "stream ended without finish_reason",
  no_location: "no Location of the plugin is open",
  sqlite_fk: "FOREIGN KEY constraint failed",
  no_memory_pin: "no Memory model is chosen",
}
const CODES = new Set(["MODEL_TIMEOUT", "NO_MEMORY_PIN", "UNREADABLE_ANSWER", "WITHDRAWN", "LEASE_LOST", "REWOUND", "ECONNREFUSED", "ECONNRESET", "ETIMEDOUT", "ENOTFOUND", "EAI_AGAIN", "EPIPE", "ECONNABORTED", "EHOSTUNREACH", "ENETUNREACH", "ABORT_ERR", "UND_ERR_SOCKET", "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_HEADERS_TIMEOUT", "UND_ERR_BODY_TIMEOUT", "SQLITE_BUSY", "SQLITE_FULL", "SQLITE_CONSTRAINT_FOREIGNKEY"])
export function errorLine(error) {
  const kind = classifyModelError(error).kind
  // only an HTTP status, and only codes this file or the runtime gives (90a 5: an adapter's own may carry what it was sent)
  const status = [error?.status, error?.statusCode, error?.response?.status, error?.cause?.status].find((s) => Number.isInteger(s) && s >= 100 && s <= 599)
  const code = typeof error?.code === "string" && CODES.has(error.code) ? error.code : null
  // a shape this file made (parseJSON), kept where no adapter can put one (89a 3); never a property of the error
  const shape = error && typeof error === "object" ? (made.get(error) ?? null) : null
  return `${SAID[kind] ?? kind}${status ? ` (${status})` : ""}${code ? ` [${code}]` : ""}${shape ? ` | ${shape}` : ""}`
}

export function classifyModelError(error) {
  const message = String(error?.message ?? error ?? "")
  for (const rule of FAILURE_RULES) {
    if (rule.match(error, message)) {
      return {
        kind: rule.kind,
        message,
        permanent: !!rule.permanent,
        quotaStop: !!rule.quotaStop,
        schemaIncompatible: !!rule.schemaIncompatible,
        globalPause: !!rule.globalPause,
        suspect: !!rule.suspect,
        temporary: !!rule.temporary,
        ownFault: !!rule.ownFault,
        retryJsonObject: !!rule.retryJsonObject,
        deferReason: rule.deferReason ?? null,
      }
    }
  }
  return { kind: "unknown", message, permanent: false, quotaStop: false, schemaIncompatible: false, globalPause: false, temporary: false, ownFault: true, retryJsonObject: false, deferReason: null }
}

/**
 * ask({purpose, system, user, schema, maxTokens}) → parsed JSON. `chat` is ctx.generate.chat or httpChat(); `store` keeps the
 * ledger. Only falls back to json_object on schema-incompatibility or non-JSON; transient/quota/gateway errors fail fast.
 */
export function createAsk({ chat, store, pick = () => memoryPick(), timeoutMs = 120_000 }) {
  /** The model that answers now (the pick as chosen, with its variant), for the record of who wrote a fact. */
  ask.model = () => (typeof pick === "function" ? pick() : pick) || null
  return ask
  // `fence()`: throws when what `user` was made from is no longer as it was (a withdrawal since it was screened): nothing more is
  // sent from it, a retry included, and nothing of the attempt is recorded (88a 1, 6)
  // `hold` (recall.mjs holdOver: Core's stamps of the conversations the prompt is made of, and Memory's own admission of them):
  // Core checks it at the request's very hand-off to its provider, with no withdrawal recorded until it has gone (withdrawal.chat,
  // Session.handOff; 130a 2, 131a 4). A host chat that cannot (`chat.honorsReady` unset: a test's, an HTTP one) has it checked
  // here, right before the call.
  async function ask({ purpose, system, user, schema, maxTokens = 4000, onModel = null, fence = null, hold = null }) {
    const chosen = typeof pick === "function" ? pick() : pick
    if (!chosen) throw Object.assign(new Error("no Memory model is chosen: nothing is sent"), { code: "NO_MEMORY_PIN", failureKind: "no_memory_pin" })
    const model = parsePick(chosen)
    const modelRef = `${model.providerID}/${model.id}`
    // the model this request goes to, for a caller that records who wrote the answer (an explanation's author)
    onModel?.(modelRef)
    const capKey = `model_cap:${modelRef}`
    const jsonObjectOnly = store?.get?.(capKey) === "json_object_only"

    const attempt = async (format) => {
      await fence?.()
      let refused = null
      if (hold && !chat.honorsReady)
        try {
          await hold.check()
        } catch (error) {
          throw error && typeof error === "object" ? Object.assign(error, { fenced: true }) : error
        }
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
        const result = await Promise.race([
          deadline,
          chat(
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
            ...(hold && chat.honorsReady ? [hold] : []),
          ),
        ])
        const answer = result?.message ?? result?.data?.message
        const usage = result?.usage ?? result?.data?.usage
        const value = parseJSON(answer?.content)
        store?.ledger({
          purpose,
          model: modelRef,
          input_tokens: usage?.inputTokens,
          output_tokens: usage?.outputTokens,
          ms: Math.round(performance.now() - started),
          ok: true,
        })
        // an answer is taken only while what it was asked from still stands (114a 2)
        await fence?.()
        return value
      } catch (error) {
        // refused at the hand-off: nothing was sent; a read given up, fenced, to be done again
        if (hold && error?._tag === "Generate.NotReadyError") refused = Object.assign(new Error(String(error.message ?? "refused at the hand-off")), { code: error.code ?? "WITHDRAWN", fenced: true })
        if (refused) throw refused
        await fence?.()
        const info = classifyModelError(error)
        store?.ledger({
          purpose,
          model: modelRef,
          ms: Math.round(performance.now() - started),
          ok: false,
          error: errorLine(error).slice(0, 400),
        })
        if (error && typeof error === "object") error.failureKind = info.kind
        throw error
      } finally {
        clearTimeout(timer)
      }
    }

    const firstFormat =
      schema && !jsonObjectOnly
        ? { type: "json_schema", json_schema: { name: purpose.replace(/[^a-z0-9_]/gi, "_"), schema } }
        : { type: "json_object" }

    try {
      return await attempt(firstFormat)
    } catch (error) {
      const info = classifyModelError(error)
      if (info.schemaIncompatible) {
        // tool_choice unsupported is deterministic per model; persist immediately so future calls skip json_schema.
        // structured_result_missing on local models also caches json_object_only after 2 hits to avoid double calls.
        if (/tool_choice.*not supported/i.test(info.message)) {
          store?.set?.(capKey, "json_object_only")
        } else {
          const missKey = `model_schema_miss:${modelRef}`
          const misses = Number(store?.get?.(missKey) ?? 0) + 1
          store?.set?.(missKey, String(misses))
          if (misses >= 2) store?.set?.(capKey, "json_object_only")
        }
      }
      if (firstFormat.type !== "json_object" && info.retryJsonObject) {
        return await attempt({ type: "json_object" })
      }
      throw error
    }
  }
}
