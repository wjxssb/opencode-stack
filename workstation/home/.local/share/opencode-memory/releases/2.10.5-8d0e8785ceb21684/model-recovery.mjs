// An idle Memory may have no more work to prove that a temporary model outage ended.
// Only the explicitly enabled local route can issue a check. Never replay a conversation,
// wake/switch a backend, or turn a gateway health response into proof of generation.
import { modelState } from "./status.mjs"
import { randomUUID } from "node:crypto"
import { parsePick, classifyModelError } from "./llm.mjs"

const KEY = "local_model_recovery.v1"
const ROUTE = "local-qwen-auto/qwen"
const TIMEOUT = 30000
const LEASE = 60000
const MAX_RETRY = 15 * 60000
const allowed = (pick) => typeof pick === "string" && /^local-qwen-auto\/qwen(?:#[a-zA-Z0-9_-]+)?$/.test(pick)

export async function localHealth(signal) {
  const response = await fetch("http://127.0.0.1:18080/health", {
    signal: AbortSignal.any([signal, AbortSignal.timeout(2000)]), redirect: "error",
  })
  if (!response.ok) {
    await response.body?.cancel()
    return null
  }
  return response.json()
}

function generation(h) {
  if (h?.state !== "ready" || h.gateway_state !== "healthy" || h.active_model !== "qwen4-35b-a3b" ||
      h.active_model !== h.desired_model || h.pending_model !== null ||
      !Number.isSafeInteger(h.pid) || h.pid <= 0 || !Number.isSafeInteger(h.gateway_pid) || h.gateway_pid <= 0) return null
  return [h.gateway_pid, h.pid, h.active_model].join("/")
}

export async function checkLocalAnswer(chat, pick, signal) {
  if (!allowed(pick)) return false
  const model = parsePick(pick)
  const result = await chat({
    model,
    messages: [{ role: "user", content: 'Return only this JSON object: {"ready":true}' }],
    maxTokens: 128, controls: "advisory", responseFormat: { type: "json_object" },
  }, signal)
  const reply = result?.data ?? result
  if (reply?.model?.id !== model.id || reply.model.providerID !== model.providerID ||
      reply.model.variant !== model.variant || reply.finishReason !== "stop" || reply.message?.role !== "assistant") return false
  const content = reply.message.content
  if (typeof content !== "string") return false
  try {
    return JSON.parse(content)?.ready === true
  } catch {
    return false
  }
}

function record(store) {
  try { return JSON.parse(store.get(KEY)) } catch { return null }
}

function cursor(store) {
  return store.db.query("SELECT n FROM ledger WHERE model = ? ORDER BY n DESC LIMIT 1").get(ROUTE)?.n ?? 0
}

// The caller supplies the same pin selector as the real reader. SQLite holds the
// lease and receipt across processes. No transaction spans a model or network wait.
export function createRecovery({ store, chat, select, now, health = localHealth, available = () => true }) {
  const lifetime = new AbortController()
  const stopped = () => lifetime.signal.aborted
  const eligible = (pick) => !stopped() && select() === pick && available() && !store.pausedReason() &&
    store.get("gaming_mode_active") !== "1" && store.get("paused_reason") !== "quota_exhausted" &&
    Number(store.get("paused_until") ?? 0) <= now()

  async function observe(pick) {
    if (!allowed(pick) || !chat || !eligible(pick)) return null
    const n = cursor(store)
    if (!n) return null
    const model = modelState(store, pick)
    if (model.state !== "down" ||
        !["gaming", "stopping", "no answer", "down"].includes(model.reason)) return null
    // At boot the withdrawal gate can open before Core has registered the provider.
    // Wait for the actual catalog, outside a transaction and without holding up setup.
    if (chat.hasModel) {
      const deadline = AbortSignal.any([lifetime.signal, AbortSignal.timeout(4000)])
      const expired = new Promise((resolve) => deadline.addEventListener("abort", () => resolve(false), { once: true }))
      let listed = false
      for (const delay of [0, 100, 250, 500, 1000]) {
        if (delay) await Promise.race([new Promise((r) => setTimeout(r, delay)), expired])
        if (deadline.aborted || !eligible(pick) || cursor(store) !== n) return null
        if (await Promise.race([chat.hasModel(parsePick(pick)), expired])) {
          listed = true
          break
        }
      }
      if (!listed || deadline.aborted) return null
    }
    const h = await health(lifetime.signal)
    const epoch = generation(h)
    if (!epoch || !eligible(pick) || cursor(store) !== n) return null
    const matches = (r) => r?.pick === pick && r.n === n && r.epoch === epoch
    const proven = (r) => r?.epoch === epoch && r.pick === pick && r.ok === true &&
      Number.isSafeInteger(r.at) && r.at > 0 && r.at <= now() + 5000 && modelState(store, pick, r).source === "recovery"
    const receipt = record(store)
    if (proven(receipt) || (matches(receipt) && receipt.permanent)) return receipt
    if (matches(receipt) && !receipt.owner && receipt.until > now() && receipt.until <= now() + MAX_RETRY) return receipt
    if (h.active_requests !== 0 || h.queued_requests !== 0) return null
    const lease = store.immediateTx(() => {
      if (!eligible(pick) || cursor(store) !== n) return null
      const previous = record(store)
      if (proven(previous)) return previous
      const at = now()
      if (previous?.owner && previous.until > at && previous.until <= at + LEASE) return null
      if (matches(previous) && (previous.permanent || (previous.until > at && previous.until <= at + MAX_RETRY))) return null
      const claim = { pick, n, epoch, owner: randomUUID(), until: at + LEASE, failures: matches(previous) ? previous.failures ?? 0 : 0 }
      store.set(KEY, JSON.stringify(claim))
      return claim
    })
    if (!lease || lease.ok) return lease

    const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(TIMEOUT)])
    let ok = false, permanent = false, reason = "no answer"
    try {
      // Core versions that ignore AbortSignal must not stop the status heartbeat.
      const aborted = new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }))
      ok = await Promise.race([checkLocalAnswer(chat, pick, signal), aborted])
      if (ok && !signal.aborted) ok = generation(await health(lifetime.signal)) === epoch
    } catch (error) {
      const info = classifyModelError(error)
      permanent = info.quotaStop || info.permanent
      if (permanent) reason = info.quotaStop ? "quota" : "key"
      else if (info.kind === "gaming_mode_active") reason = "gaming"
      else if (info.kind === "gateway_stopping") reason = "stopping"
      ok = false
    }
    if (stopped()) return null
    return store.immediateTx(() => {
      if (record(store)?.owner !== lease.owner) return null
      if (!eligible(pick) || cursor(store) !== n || now() >= lease.until) {
        store.unset(KEY)
        return null
      }
      const at = now()
      const failures = Math.min(5, lease.failures + 1)
      const next = ok && !signal.aborted ? { pick, n, epoch, at, ok: true }
        : { pick, n, epoch, at, ok: false, permanent, reason, failures, until: at + Math.min(MAX_RETRY, 60000 * 2 ** (failures - 1)) }
      store.set(KEY, JSON.stringify(next))
      return next
    })
  }

  return {
    observe,
    // Recheck after every await. A real result always supersedes a health check.
    valid: (proof, pick) => proof?.pick === pick && eligible(pick),
    close: () => lifetime.abort(),
  }
}
