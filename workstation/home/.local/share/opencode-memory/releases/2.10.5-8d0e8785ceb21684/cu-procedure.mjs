// Verified GUI procedures (cognitive Memory, 2026-12-10; workstream B-4/B-5 contract with Computer Use).
//
// A procedure is learnt only from a completed native AppSandbox result whose host metadata says the whole task was
// independently verified (`opencode.cu.procedure.v1`), behind the same provenance gate as gui-procedure.mjs: Native's own
// execution id, the appsandbox MCP, the call/message/session/agent the host granted memory access to. The model cannot
// write one. What is kept is digests sealed again with this store's key: app identity, goal, the steps' appearance and
// meaning and their relations, the kinds of evidence that confirmed success. Never coordinates, labels or typed text.
//
//   procedure.v1        basis "verified" → trusted (active); "demonstrated" → candidate until a verified run.
//   procedure_check.v1  "invalid" → retracted, and what depends on it with it (store.invalidateDependents);
//                       "mismatch" (another version, theme or layout) → re-verify before use; "still_valid" → current, the
//                       app version it was checked on recorded as covered.
//   procedure_lookup.v1 → for this app and goal: trusted procedures (or "verify_before_use" on drift of version, theme,
//                       layout or verification contract), each step with the sandbox's own `match` token so the sandbox can
//                       find that control now; for another app, by the same goal or the same cu-semantic/1 intent classes:
//                       transfer candidates with the source app and step classes, never tokens, never as trusted.
import { createHmac } from "node:crypto"
import { guiScope } from "./gui-procedure.mjs"
import { wallClock } from "./view.mjs"

const hex = (v) => typeof v === "string" && /^[a-f0-9]{64}$/.test(v)
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/
const ROLES = /^[a-z][a-z ]{1,30}$/
const RELATIONS = ["near", "inside", "after"]
const ACTIONS = ["press", "drag", "type", "select", "key"]
const PRECONDITIONS = ["app_state", "file", "tool_state", "selection"]
const SUCCESS = ["ax_state", "dom_state", "ocr", "roi_pixels", "color_stats", "motion_track", "app_state", "file_output", "audio"]
// Kinds read from the same screen frames are one witness (pixels changing is not the goal reached): trusted needs two
// families. Same table as Computer Use's cu-verify/1 (cu_verify.FAMILY).
const SOURCE = { roi_pixels: "pixels", color_stats: "pixels", motion_track: "pixels", ocr: "pixels", ax_state: "structure", dom_state: "structure", app_state: "app_state", file_output: "file_output", audio: "audio" }
// Meaning classes from the sandbox-owned closed vocabulary cu-semantic/1 (tool.fill, file.export, …): plain words that
// are never model or user text; "unknown" anchors nothing.
const CLASS = /^(?:[a-z]{2,16}\.[a-z][a-z_]{1,24}|unknown)$/
const CONTRACT = /^cu-verify\/[0-9]{1,3}$/
const REF = /^[\w.:\-/]{1,160}$/
const KEYS = { write: "opencode.cu.procedure.v1", check: "opencode.cu.procedure_check.v1", lookup: "opencode.cu.procedure_lookup.v1" }

const seal = (store, ...values) => createHmac("sha256", store.secret).update(JSON.stringify(values)).digest("hex")

/** Which procedure metadata a completed AppSandbox result carries (null when none). */
export function procedureKind(event) {
  const meta = event?.result?.metadata?.mcp?._meta
  if (!meta) return null
  return meta[KEYS.write] ? "write" : meta[KEYS.check] ? "check" : meta[KEYS.lookup] ? "lookup" : null
}

/** The provenance gate shared with gui-procedure.mjs: only Native's own record of an appsandbox call can speak here. */
function trusted(store, event, action) {
  if (event.status !== "completed" || store.keyLost || !event.messageID || !event.sessionID || !event.id) return null
  const execution = event.executionID
  if (typeof execution !== "string" || !UUID.test(execution) || event.result?.metadata?.native_execution_id !== execution) return null
  const mcp = event.result?.metadata?.mcp
  if (!mcp || mcp.server !== "appsandbox" || mcp.isError !== false || typeof mcp.tool !== "string" || !/^sandbox_[a-z_]{1,40}$/.test(mcp.tool) ||
      event.tool !== `appsandbox_${mcp.tool}`) return null
  const access = event.result.metadata.gui_memory_access
  if (!access || !event.agent || access.sessionID !== event.sessionID || access.agent !== event.agent || access.messageID !== event.messageID ||
      access.callID !== event.id || !(Array.isArray(action) ? action.includes(access.action) : access.action === action)) return null
  return { execution, mcp }
}

function validApp(app) {
  return app && hex(app.fingerprint) && typeof app.version === "string" && app.version.length <= 64 && hex(app.theme) && hex(app.layout)
}

const ownApp = (store, scope, app) => ({ fingerprint: seal(store, scope, "app", app.fingerprint), version: app.version, theme: seal(store, scope, "theme", app.theme), layout: seal(store, scope, "layout", app.layout) })
const slotOf = (store, scope, app, goal) => "gui.procedure." + seal(store, scope, app.fingerprint, goal)
const idOf = (store, slot, procedure) => "f_gui_" + seal(store, slot, procedure)

/**
 * Handles a completed AppSandbox result that carries procedure metadata. `write`: the session may learn (top-level Build,
 * not read-only). Returns a hint for the agent (lookup), or a short receipt; null when the result may not speak here.
 */
export function cuProcedure(store, event, { directory, write, seq, now = Date.now() }) {
  const kind = procedureKind(event)
  if (!kind) return null
  const gate = trusted(store, event, kind === "lookup" ? ["memory", "memory_write"] : "memory_write")
  if (!gate) return null
  const meta = gate.mcp._meta[KEYS[kind]]
  if (!meta || meta.session !== event.sessionID || !/^sbx_[0-9a-f]{8}$/.test(meta.sandbox ?? "") ||
      (event.input?.sandbox_id !== undefined && event.input.sandbox_id !== meta.sandbox)) return null
  const scope = guiScope(store, directory)
  if (!scope) return null
  if (kind === "lookup") return lookup(store, scope, meta, now)
  if (!write || !Number.isSafeInteger(seq) || seq < 0) return null
  const at = meta.observed_ms
  if (!Number.isSafeInteger(at) || at > now + 5000 || at < now - 10 * 60_000) return null
  if (typeof meta.step !== "string" || !new RegExp("^" + meta.sandbox + ":[a-f0-9]{8}$").test(meta.step)) return null
  const evidence = (what) => ({ session_id: event.sessionID, seq, source_message_id: event.messageID, role: "tool", at, verified: true,
    quote: `AppSandbox ${what}, step ${meta.step}, Native execution ${gate.execution}` })
  return kind === "write" ? learn(store, scope, meta, at, evidence) : check(store, scope, meta, at, evidence)
}

function learn(store, scope, p, at, evidence) {
  if (!hex(p.procedure) || !hex(p.goal) || !validApp(p.app) || !["verified", "demonstrated"].includes(p.basis)) return refused("malformed")
  if (!Array.isArray(p.steps) || !p.steps.length || p.steps.length > 64) return refused("steps")
  const steps = []
  for (const [i, s] of p.steps.entries()) {
    if (!s || !ROLES.test(s.role ?? "") || !hex(s.appearance) || (s.semantic !== undefined && !hex(s.semantic)) || !ACTIONS.includes(s.action) ||
        (s.relation !== undefined && !RELATIONS.includes(s.relation)) || (s.ref !== undefined && !(Number.isSafeInteger(s.ref) && s.ref >= 0 && s.ref < i)) ||
        !Array.isArray(s.verify) || !s.verify.length || !s.verify.every((k) => SUCCESS.includes(k)) ||
        (s.match !== undefined && !hex(s.match)) || (s.semantic_class !== undefined && !CLASS.test(s.semantic_class))) return refused(`step ${i}`)
    // Anything beyond these fields (coordinates, text) is not kept: only what is named here is copied.
    steps.push({ role: s.role, appearance: seal(store, scope, "look", s.appearance), ...(s.semantic ? { semantic: seal(store, scope, "meaning", s.semantic) } : {}),
      ...(s.relation ? { relation: s.relation, ref: s.ref ?? i - 1 } : {}), action: s.action, verify: [...new Set(s.verify)],
      // The sandbox's own token for this control (its digest, resolved by the sandbox to a part on screen) and its class.
      ...(s.match ? { match: s.match } : {}), ...(s.semantic_class ? { semantic_class: s.semantic_class } : {}) })
  }
  if (!Array.isArray(p.success) || !p.success.every((s) => s && SUCCESS.includes(s.kind) && hex(s.digest))) return refused("success")
  const sources = new Set(p.success.map((s) => SOURCE[s.kind]))
  if (sources.size < 2) return refused("success_needs_two_independent_witnesses")
  const intents = p.intent_classes === undefined ? [] : p.intent_classes
  if (!Array.isArray(intents) || intents.length > 8 || !intents.every((c) => typeof c === "string" && CLASS.test(c))) return refused("intent_classes")
  if (p.contract !== undefined && !(typeof p.contract === "string" && CONTRACT.test(p.contract))) return refused("contract")
  const pre = Array.isArray(p.preconditions) ? p.preconditions : []
  if (pre.length > 16 || !pre.every((c) => c && PRECONDITIONS.includes(c.kind) && hex(c.digest))) return refused("preconditions")
  const ev = p.evidence ?? {}
  const refs = [
    ...(Array.isArray(ev.replay_spans) ? ev.replay_spans : []).filter((r) => typeof r === "string" && REF.test(r)).slice(0, 8).map((r) => `replay:${r}`),
    ...(typeof ev.trace === "string" && REF.test(ev.trace) ? [`trace:${ev.trace}`] : []),
    ...(typeof ev.checkpoint === "string" && REF.test(ev.checkpoint) ? [`checkpoint:${ev.checkpoint}`] : []),
  ]
  if (p.basis === "verified" && !refs.length) return refused("verified_needs_replay_or_trace")

  const app = ownApp(store, scope, p.app)
  const goal = seal(store, scope, "goal", p.goal)
  const slot = slotOf(store, scope, app, goal)
  const id = idOf(store, slot, p.procedure)
  const detail = { procedure: "cu.v1", app, goal, preconditions: pre.map((c) => ({ kind: c.kind, digest: seal(store, scope, "pre", c.digest) })), steps,
    success: [...new Set(p.success.map((s) => s.kind))], evidence: refs, covered: [app.version],
    intents: [...new Set(intents.filter((c) => c !== "unknown"))].sort(), ...(p.contract ? { contract: p.contract } : {}) }
  const text = `Verified GUI procedure: ${steps.length} step(s), success confirmed by ${detail.success.join(" + ")}. ${id.slice(-16)}`
  let outcome = "kept"
  store.db.transaction(() => {
    if (store.tombstoned({ scope, slot, section: "work", text }, 0)) return void (outcome = "forgotten")
    const status = p.basis === "verified" ? "active" : "candidate"
    const current = store.fact(id)
    if (current) {
      if (!["active", "candidate"].includes(current.status)) return void (outcome = current.status)
      store.addEvidence(id, evidence(p.basis === "verified" ? "verified run" : "demonstration"))
      // Other steps (or preconditions) for the same goal are another procedure: the versions the old one was verified on are
      // not carried over to it (Codex round 15 on #101: version 2.0's control came back "verified" for 1.0).
      const same = JSON.stringify([current.detail?.steps, current.detail?.preconditions]) === JSON.stringify([detail.steps, detail.preconditions])
      const covered = [...new Set([...(same ? current.detail?.covered ?? [] : []), app.version])].slice(-16)
      store.db.query("UPDATE facts SET detail = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ ...detail, covered }), at, id)
      if (current.status === "candidate" && status === "active") store.update(id, { status: "active", valid_from: at }, "gui", "procedure_verified")
      if (status === "active" && current.revalidate) store.revalidated(id, "gui", [evidence("verified run").quote])
      outcome = current.status === "candidate" && status === "active" ? "promoted" : "confirmed"
    } else {
      store.add({ id, scope, slot, kind: "fact", section: "work", memory_type: "procedural", provenance: "system_observed", certainty: "observed",
        status, confidence: 1, inject_default: false, recorded_at: at, valid_from: at, text, detail,
        evidence: [evidence(p.basis === "verified" ? "verified run" : "demonstration")] }, "gui")
      outcome = status === "active" ? "learnt" : "candidate"
    }
    for (const ref of refs) store.relate(`fact:${id}`, "EVIDENCED_BY", ref, { basis: "verified", actor: "gui" })
  }).immediate()
  return { procedure_memory: outcome, fact_id: id }
}

function check(store, scope, c, at, evidence) {
  if (!hex(c.procedure) || !validApp(c.app) || !["still_valid", "invalid", "mismatch"].includes(c.outcome)) return refused("malformed")
  // The procedure is found by its own id under any app it was learnt for in this folder.
  const rows = store.db.query("SELECT id FROM facts WHERE scope = ? AND slot LIKE 'gui.procedure.%' AND status IN ('active', 'candidate')").all(scope)
  const hit = rows.map((r) => store.fact(r.id)).find((f) => f.id === idOf(store, f.slot, c.procedure))
  if (!hit) return { procedure_memory: "unknown" }
  const reason = typeof c.reason === "string" ? c.reason.replace(/[^\w .:\-]/g, "").slice(0, 80) : c.outcome
  const app = ownApp(store, scope, c.app)
  store.db.transaction(() => {
    store.addEvidence(hit.id, evidence(`procedure check ${c.outcome}${reason ? ` (${reason})` : ""}`))
    if (c.outcome === "invalid") {
      store.update(hit.id, { status: "retracted" }, "gui", "procedure_invalid")
    } else if (c.outcome === "mismatch") {
      const changed = ["version", "theme", "layout"].filter((k) => hit.detail?.app?.[k] !== app[k])
      store.db.query("UPDATE facts SET revalidate = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ reason: "app_changed", changed, source: `fact:${hit.id}`, at }), at, hit.id)
      store.q.log.run(at, "gui", "revalidate", hit.id, JSON.stringify({ reason: "app_changed", changed }))
      store.invalidateDependents(`fact:${hit.id}`, "procedure_app_changed", "gui")
    } else {
      const covered = [...new Set([...(hit.detail?.covered ?? []), app.version])].slice(-16)
      store.db.query("UPDATE facts SET detail = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ ...hit.detail, covered }), at, hit.id)
      if (hit.revalidate) store.revalidated(hit.id, "gui", [reason])
    }
  }).immediate()
  return { procedure_memory: c.outcome === "invalid" ? "retracted" : c.outcome === "mismatch" ? "verify_before_use" : "current", fact_id: hit.id }
}

function lookup(store, scope, q, now) {
  if (!hex(q.goal) || !validApp(q.app)) return null
  const intents = Array.isArray(q.intent_classes) ? [...new Set(q.intent_classes.filter((c) => typeof c === "string" && CLASS.test(c) && c !== "unknown"))].sort() : []
  const app = ownApp(store, scope, q.app)
  const goal = seal(store, scope, "goal", q.goal)
  const rows = store.db
    .query("SELECT id FROM facts WHERE scope = ? AND slot LIKE 'gui.procedure.%' AND status = 'active' ORDER BY recorded_at DESC LIMIT 200")
    .all(scope)
    .map((r) => store.fact(r.id))
    .filter((f) => f?.detail?.procedure === "cu.v1")
  const view = (f, own) => ({
    fact_id: f.id,
    steps: f.detail.steps.map(({ role, relation, ref, action, verify, match, semantic_class }) => ({
      role, ...(relation ? { relation, ref } : {}), action, verify,
      // A token only this app's controls can match: given for this app, never for another.
      ...(own && match ? { match } : {}), ...(semantic_class ? { semantic_class } : {}),
    })),
    success: f.detail.success,
    ...(f.detail.intents?.length ? { intent_classes: f.detail.intents } : {}),
    evidence: f.detail.evidence,
    learnt: wallClock(f.valid_from ?? f.recorded_at),
  })
  // The same goal in this app; in another app the same goal, or the same intent classes (worded differently there).
  const same = rows.filter((f) => f.detail.app?.fingerprint === app.fingerprint && f.detail.goal === goal)
  const intentMatch = (f) => intents.length > 0 && intents.every((c) => f.detail.intents?.includes(c))
  const other = rows.filter((f) => f.detail.app?.fingerprint !== app.fingerprint && (f.detail.goal === goal || intentMatch(f))).slice(0, 3)
  const procedures = same.slice(0, 3).map((f) => {
    const drift = ["version", "theme", "layout"].filter((k) => f.detail.app[k] !== app[k] && !(k === "version" && f.detail.covered?.includes(app.version)))
    if (q.contract && f.detail.contract && q.contract !== f.detail.contract) drift.push("contract")
    const trust = f.revalidate || drift.length ? "verify_before_use" : "verified"
    return { ...view(f, true), trust, ...(drift.length ? { changed_since: drift } : {}), ...(f.revalidate ? { why: JSON.parse(f.revalidate).reason } : {}) }
  })
  const transfer = other.map((f) => ({ ...view(f, false), trust: "transfer_candidate", matched_by: f.detail.goal === goal ? "goal" : "intent_classes",
    source_app: { version: f.detail.app.version, id: f.detail.app.fingerprint.slice(-16) } }))
  if (!procedures.length && !transfer.length) return null
  return {
    procedure_hint: {
      ...(procedures.length ? { procedures } : {}),
      ...(transfer.length ? { transfer_candidates: transfer } : {}),
      note: "Steps are matched by appearance and meaning, never by position: pass a step's match token to the sandbox to find that control now. A procedure marked verify_before_use, and every transfer candidate (matched by meaning classes only), is a plan to test, not a fact: check each step's result as you go.",
    },
  }
}

const refused = (why) => ({ procedure_memory: "refused", why })
