// Hints are scoped to a real directory and this Memory store's principal. Only the native AppSandbox MCP
// can supply the source observation. Labels, typed text, window titles, coordinates and command lines stay out of Memory.
import { createHmac } from "node:crypto"
import { realpathSync } from "node:fs"
import { homedir } from "node:os"
import { isAbsolute, parse } from "node:path"

const DAY = 86_400_000
const FAILURE = "named_click_remained_unselected"
const hex = (value) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value)
const visualRoles = new Set(["check box", "radio button", "toggle button", "switch"])
const viewID = (x) => typeof x === "string" && /^view_[a-f0-9]{16}$/.test(x)
const keys = (xs, max) => Array.isArray(xs) && xs.length <= max && xs.every(hex)
const seal = (store, ...values) => createHmac("sha256", store.secret).update(JSON.stringify(values)).digest("hex")
export const guiFact = (fact) => fact?.scope?.startsWith("gui:")

export function guiScope(store, directory) {
  if (store.keyLost || !directory || !isAbsolute(directory)) return null
  try {
    const folder = realpathSync(directory)
    if (folder === parse(folder).root || folder === realpathSync(homedir())) return null
    return "gui:" + seal(store, "directory", folder)
  } catch {
    return null
  }
}

export function guiProcedure(store, event, { directory, write, seq, now = Date.now() }) {
  if (event.status !== "completed" || store.keyLost || !event.messageID || !event.sessionID) return null
  // Code Mode subcalls share one assistant message and outer call ID. Native independently allocates
  // each execution ID before dispatch and puts it in the outer result, never in the MCP's own _meta.
  const execution = event.executionID
  if (typeof execution !== "string" || !/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(execution) ||
      event.result?.metadata?.native_execution_id !== execution) return null
  const mcp = event.result?.metadata?.mcp
  if (!mcp || mcp.server !== "appsandbox" || mcp.isError !== false ||
      !["sandbox_screenshot", "sandbox_click"].includes(mcp.tool) || event.tool !== `appsandbox_${mcp.tool}`) return null
  const access = event.result.metadata.gui_memory_access
  if (!access || !event.agent || access.sessionID !== event.sessionID || access.agent !== event.agent ||
      access.messageID !== event.messageID || !event.id || access.callID !== event.id ||
      access.action !== (mcp.tool === "sandbox_click" ? "memory_write" : "memory")) return null
  const host = mcp._meta?.["opencode.cu.navigation.v1"]
  if (!host || host.session !== event.sessionID || !/^sbx_[0-9a-f]{8}$/.test(host.sandbox) ||
      (event.input?.sandbox_id !== undefined && event.input.sandbox_id !== host.sandbox)) return null
  const scope = guiScope(store, directory)
  if (!scope) return null
  const slotFor = (app, tab) => "gui.navigation." + seal(store, scope, app, tab)
  const idFor = (slot, label) => "f_gui_" + seal(store, slot, label)

  const appearanceSlot = (app, label, role) => "gui.selection." + seal(store, scope, app, label, role)
  const validAppearance = (v) => v && hex(v.label) && hex(v.feature) && visualRoles.has(v.role)
  const selection = host.visual_selection
  const at = host.observed_ms
  const fromStep = write && Number.isSafeInteger(seq) && seq >= 0 &&
    Number.isSafeInteger(at) && at <= now + 5000 && at >= now - 60_000 &&
    typeof host.step === "string" && new RegExp("^" + host.sandbox + ":[a-f0-9]{8}$").test(host.step)

  // A drawn control (no accessible name) whose meaning the application's own tooltip stated, and a single press on it
  // then changed the screen. Learned by its appearance only; recalled as the cell where that appearance is now.
  const meaningSlot = (app, label) => "gui.meaning." + seal(store, scope, app, label)
  const cell = (c) => typeof c === "string" && /^[A-Z]{1,2}[0-9]{1,3}$/.test(c)
  function drawnHint() {
    const d = host.drawn_candidates
    if (typeof event.input?.find_control !== "string" || !d || !hex(d.app) || !hex(d.wanted) ||
        !Array.isArray(d.items) || d.items.length > 32) return null
    const items = d.items.filter(x => x && cell(x.cell) && hex(x.feature))
    const active = store.db.query("SELECT id FROM facts WHERE id=? AND scope=? AND status='active' AND valid_from<=? AND valid_to>?")
    const hits = []
    for (const item of items) {
      if (items.some(other => other !== item && other.feature === item.feature)) continue   // look-alikes: abstain
      const hit = active.get(idFor(meaningSlot(d.app, d.wanted), item.feature), scope, now, now)
      const proof = hit && store.fact(hit.id)?.evidence?.at(-1)
      if (proof?.verified) hits.push({ cell: item.cell, fact_id: hit.id,
        source: { session_id: proof.session_id, message_id: proof.source_message_id, sequence: proof.seq } })
      if (hits.length === 3) break
    }
    return hits.length ? { drawn_choices: hits, drawn_verification: "In an earlier session in this application, a control " +
      "drawn exactly like the one now at this cell showed a tooltip naming what you asked for, and pressing it changed the " +
      "screen. That is not proof for this screen: hover it (dwell) to read its tooltip, then act and check the result." } : null
  }

  if (mcp.tool === "sandbox_screenshot") {
    const drawn = drawnHint(), base = screenshotHint()
    return base || drawn ? { ...(base || {}), ...(drawn || {}) } : null
  }
  function screenshotHint() {
    const sampled = host.visual_candidates
    const hits = []
    if (sampled && hex(sampled.app) && Array.isArray(sampled.items) && sampled.items.length<=24) {
      const candidates = sampled.items.filter(x => validAppearance(x) && /^p[1-9][0-9]{0,3}$/.test(x.part))
      const active = store.db.query("SELECT id FROM facts WHERE id=? AND scope=? AND status='active' AND valid_from<=? AND valid_to>?")
      for (const item of candidates) {
        if (candidates.some(other => other!==item && (other.part===item.part || other.feature===item.feature))) continue
        const slot = appearanceSlot(sampled.app,item.label,item.role)
        const hit = active.get(idFor(slot,item.feature),scope,now,now)
        if (hit) {
          const proof = store.fact(hit.id)?.evidence?.at(-1)
          if (proof?.verified) hits.push({part:item.part, role:item.role, fact_id:hit.id,
            source:{session_id:proof.session_id, message_id:proof.source_message_id, sequence:proof.seq}})
        }
        if (hits.length===3) break
      }
    }
    const visualHint = hits.length ? { visual_choices:hits,
      verification:"Previously a single named click changed this distinctive visible control from unchecked to checked in the same application. Recheck its current selected state after acting." } : null
    const v = host.lookup
    if (typeof event.input?.find_control !== "string" || !v || !hex(v.app) || !hex(v.wanted) ||
        !Array.isArray(v.tabs) || v.tabs.length > 32) return visualHint
    const active = store.db.query("SELECT id FROM facts WHERE id=? AND scope=? AND status='active' AND valid_from<=? AND valid_to>?")
    const matches = [], failures = []
    for (const tab of v.tabs) {
      if (!tab || !hex(tab.key) || !/^p[1-9][0-9]{0,3}$/.test(tab.part)) continue
      const slot = slotFor(v.app, tab.key)
      const route = active.get(idFor(slot, v.wanted), scope, now, now)
      if (route) matches.push({ part: tab.part, fact_id: route.id })
      const failure = active.get(idFor(slot, FAILURE), scope, now, now)
      if (failure && failures.length < 3) failures.push({ part: tab.part, fact_id: failure.id })
    }
    const hint = matches.length === 1 ? { ...matches[0], observation: "Selecting this visible tab previously revealed the requested control in this application. Check the current parts after switching." } : {}
    if (failures.length) Object.assign(hint, { previous_named_clicks: failures,
      failure_observation: "A prior named click on each of these tabs was dispatched, but the earlier tab remained selected. Inspect the current screen and check the result before repeating that input." })
    if (visualHint) Object.assign(hint,visualHint)
    return Object.keys(hint).length ? hint : null
  }

  if (!fromStep) return null
  const meaning = host.control_meaning
  if (meaning) {
    if (!hex(meaning.app) || !hex(meaning.label) || !hex(meaning.feature) || meaning.verification !== "app_tooltip_then_changed" ||
        !viewID(meaning.hover_view) || !viewID(meaning.before_view) || !viewID(meaning.after_view) ||
        meaning.before_view === meaning.after_view || !hex(meaning.before_sha256) || !hex(meaning.after_sha256) ||
        meaning.before_sha256 === meaning.after_sha256 || (event.input?.button ?? "left") !== "left" ||
        (event.input?.count ?? 1) !== 1) return null
    const slot = meaningSlot(meaning.app, meaning.label), id = idFor(slot, meaning.feature)
    const text = `The application's own tooltip named a drawn control and a single press on it changed the screen. Match its current appearance, hover to reread the tooltip, then act and check. ${id.slice(-16)}`
    const proof = `Tooltip read after the hover aimed in ${meaning.hover_view}; press ${meaning.before_view}@${meaning.before_sha256.slice(0,12)} → ${meaning.after_view}@${meaning.after_sha256.slice(0,12)}`
    store.db.transaction(() => {
      if (store.tombstoned({scope,slot,section:"work",text},0)) return
      const previous = store.db.query("SELECT id,status,valid_from FROM facts WHERE scope=? AND slot=?").all(scope,slot)
      if (previous.some(r => r.valid_from>at)) return
      const evidence = {session_id:event.sessionID,seq,source_message_id:event.messageID,role:"tool",
        quote:`${proof}, step ${host.step}, Native execution ${execution}`,at,verified:true}
      const current = store.fact(id)
      if (current && !["active","expired"].includes(current.status)) return
      if (current) {
        store.addEvidence(id,evidence)
        store.update(id,{status:"active",valid_from:at,valid_to:at+30*DAY},"gui","native_reverified")
      } else {
        store.add({id,scope,slot,kind:"fact",section:"work",memory_type:"procedural",provenance:"system_observed",
          certainty:"observed",confidence:1,inject_default:false,recorded_at:at,valid_from:at,valid_to:at+30*DAY,
          text,evidence:[evidence]},"gui")
      }
      // the same meaning now drawn differently: the older appearance no longer applies
      for (const row of previous) if (row.id!==id && row.status==="active")
        store.update(row.id,{status:"expired",valid_to:at},"gui","verified_appearance_changed")
    }).immediate()
    return null
  }
  if (selection) {
    if (!validAppearance(selection) || !hex(selection.app) || selection.verification!=="native_checked_after_named_click" ||
        !viewID(selection.before_view) || !viewID(selection.after_view) || selection.before_view===selection.after_view ||
        !hex(selection.before_sha256) || !hex(selection.after_sha256) || selection.before_sha256===selection.after_sha256 ||
        !(typeof event.input?.name==="string" || typeof event.input?.part==="string") ||
        (event.input?.button ?? "left")!=="left" || (event.input?.count ?? 1)!==1) return null
    const slot = appearanceSlot(selection.app,selection.label,selection.role)
    const id = idFor(slot,selection.feature)
    const text = `A single named click changed a visually distinctive ${selection.role} from unchecked to checked. Match the current appearance and accessible role, then recheck selected state. ${id.slice(-16)}`
    const proof = `AT-SPI checked-state transition. ${selection.before_view}@${selection.before_sha256.slice(0,12)} → ${selection.after_view}@${selection.after_sha256.slice(0,12)}`
    store.db.transaction(() => {
      if (store.tombstoned({scope,slot,section:"work",text},0)) return
      const previous = store.db.query("SELECT id,status,valid_from FROM facts WHERE scope=? AND slot=?").all(scope,slot)
      if (previous.some(r => r.valid_from>at)) return
      // Learning the new appearance invalidates an older appearance under this same semantic selection.
      const evidence = {session_id:event.sessionID,seq,source_message_id:event.messageID,role:"tool",
        quote:`${proof}, step ${host.step}, Native execution ${execution}`,at,verified:true}
      const current = store.fact(id)
      if (current && !["active","expired"].includes(current.status)) return
      if (current) {
        store.addEvidence(id,evidence)
        store.update(id,{status:"active",valid_from:at,valid_to:at+30*DAY},"gui","native_reverified")
      } else {
        store.add({id,scope,slot,kind:"fact",section:"work",memory_type:"procedural",provenance:"system_observed",
          certainty:"observed",confidence:1,inject_default:false,recorded_at:at,valid_from:at,valid_to:at+30*DAY,
          text,evidence:[evidence]},"gui")
      }
      for (const row of previous) if (row.id!==id && row.status==="active")
        store.update(row.id,{status:"expired",valid_to:at},"gui","verified_appearance_changed")
    }).immediate()
    return null
  }
  const v = host.transition
  if (!v || !hex(v.app) || !hex(v.tab)) return null
  const failed = v.outcome === "still_unselected"
  if (failed ? v.revealed !== undefined || v.visible !== undefined :
      v.outcome !== undefined || !keys(v.revealed, 12) || !keys(v.visible, 80) || !v.revealed.every((k) => v.visible.includes(k))) return null
  const slot = slotFor(v.app, v.tab), failureID = idFor(slot, FAILURE)
  function observe(id, failure) {
    const text = (failure ? "Verified native input observation " : "Verified native tab route ") + id.slice(-16)
    // Erasure deliberately drops the fact ID. Check the store’s keyed tombstone across every observation.
    if (store.tombstoned({ scope, slot, section: "work", text }, 0)) return
    const description = failure ? "Earlier selection persisted after dispatched named tab click" : "Selected tab and newly visible descendant"
    const evidence = { session_id: event.sessionID, seq, source_message_id: event.messageID, role: "tool",
      quote: "AppSandbox: " + description + ", step " + host.step + ", Native execution " + execution, at, verified: true }
    const until = at + (failure ? 7 : 30) * DAY
    const current = store.fact(id)
    if (current) {
      if (!["active", "expired"].includes(current.status)) return
      store.addEvidence(id, evidence)
      if (current.valid_from !== at || current.status !== "active") store.update(id, { status: "active", valid_from: at, valid_to: until }, "gui", "native_reverified")
    } else {
      store.add({ id, scope, slot, kind: failure ? "anti_pattern" : "fact", section: "work", memory_type: "procedural", provenance: "system_observed",
        certainty: "observed", confidence: 1, inject_default: false, recorded_at: at, valid_from: at, valid_to: until,
        text, evidence: [evidence] }, "gui")
    }
  }
  store.db.transaction(() => {
    const rows = store.db.query("SELECT id, status, valid_from, valid_to FROM facts WHERE scope=? AND slot=?").all(scope, slot)
    if (rows.some((r) => r.valid_from > at || (r.status === "expired" && r.valid_to >= at))) return
    if (failed) {
      observe(failureID, true)
      return
    }
    const visible = new Set(v.visible.map((label) => idFor(slot, label)))
    for (const row of rows) {
      if (row.status === "active" && !visible.has(row.id)) store.update(row.id, { status: "expired", valid_to: at }, "gui",
        row.id === failureID ? "native_selection_now_succeeded" : "native_control_absent")
    }
    for (const label of new Set(v.revealed)) observe(idFor(slot, label), false)
  }).immediate()
  return null
}
