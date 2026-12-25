// Legacy compatibility & fallback adapter for erase redesign.
// Bridges existing Memory/Core SQLite tables with the additive AtomStore + single eraseById pipeline,
// without modifying shared code or breaking existing erase paths.

import { ownerGone, processStart, eraseMaintenance, installLegacyDirtyTriggers } from "../store.mjs"
import { randomUUID } from "node:crypto"
import {
  ATOM_STATUS,
  EDGE_KIND,
  atomContentHash,
  createAtomStore,
  decomposeContent,
  linkForkUnitsSymmetrically,
  sha256,
} from "./atoms.mjs"
import { createErasePipeline, runPhysicalCleanup } from "./pipeline.mjs"

// Adapters sharing one connection must not run the same asynchronous recovery at the same time.
// Durable cross-connection ownership and reconciliation are handled separately by claimMixed below.
const recoveries = new WeakMap()

async function serializeRecovery(db, run) {
  const previous = recoveries.get(db) ?? Promise.resolve()
  const current = previous.catch(() => {}).then(run)
  recoveries.set(db, current)
  try {
    return await current
  } finally {
    if (recoveries.get(db) === current) recoveries.delete(db)
  }
}

const hasTable = (db, name) => !!db.query("SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?").get(name)
const tableCols = (db, name) =>
  new Set(db.query(`SELECT name FROM pragma_table_info('${name}')`).all().map((r) => r.name))

/**
 * Page through all rows of a query keyed by integer column (`rowid` / `id`) so dependency resolution
 * never truncates provenance at fixed limits (F11).
 */
function forEachPaged(stmt, params, fn, pageSize = 500) {
  let lastKey = 0
  for (;;) {
    const page = stmt.all(...params, lastKey, pageSize)
    if (page.length === 0) break
    for (const row of page) fn(row)
    if (page.length < pageSize) break
    lastKey = page.at(-1)._cursor
  }
}

function extractCoreText(rawData) {
  try {
    const parsed = JSON.parse(rawData)
    return typeof parsed?.text === "string"
      ? parsed.text
      : (Array.isArray(parsed?.content) ? parsed.content.filter((p) => p?.type === "text").map((p) => p.text).join("\n") : JSON.stringify(parsed))
  } catch {
    return String(rawData ?? "")
  }
}

// C6: Case-sensitive, width-preserving NFC same-slot identity with terminal-punctuation equivalence (DELETION §32)
function normalizeSameSlotText(text) {
  return String(text ?? "")
    .normalize("NFC")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[.!?。！？…]+$/u, "")
    .trim()
}

function factSlotIdentity(storeObj, { slot, text, scope, condition }) {
  if (slot == null) return null
  const slotKey = String(slot).normalize("NFC").trim()
  if (!slotKey) return null
  // Use the store's keyed mark when available. Standalone atom databases have no legacy secret.
  const opaque = (value) => storeObj?.mark ? storeObj.mark(value) : sha256(value)
  // Match Store.copiesOf: text equality alone cannot connect independent projects or conditions.
  const key = (scope ?? "global") === "global" && condition == null
    ? "erase-slot:" + slotKey
    : "erase-scoped-slot:" + JSON.stringify([slotKey, scope ?? "global", condition ?? null])
  return { slotKey: opaque(key), identityHash: opaque("erase-text:" + normalizeSameSlotText(text)) }
}

/**
 * Resolve the latest in-place version head of a legacy fact atom without walking
 * across `facts.superseded_by` links onto a distinct fact row's atom.
 */
function currentOwnFactHead(atomStore, db, startAtomId, factId) {
  if (!startAtomId) return null
  let cur = atomStore.getAtomMeta(startAtomId)
  const seen = new Set()
  const qProjFactKey = db.query("SELECT target_key FROM erase_projections WHERE atom_id = ? AND target_table = 'facts' LIMIT 1")
  while (cur?.status === ATOM_STATUS.SUPERSEDED && cur.superseded_by && !seen.has(cur.id)) {
    seen.add(cur.id)
    const next = atomStore.getAtomMeta(cur.superseded_by)
    if (!next) break
    const nextProj = qProjFactKey.get(next.id)
    if (nextProj && nextProj.target_key !== String(factId)) break
    if (!nextProj && next.id !== `fact_${factId}` && !next.id.startsWith("atom_")) break
    cur = next
  }
  return cur
}

/**
 * C14: Build `copies` map `{ [session_id]: text_sha256 }` matching `withdraw.mjs:559-569` family guard.
 */
function buildForkCopiesMap(db, coreDb, sessionId, seq) {
  const copies = {}
  const candidateSessions = new Set()
  const rootId = `turn_${sessionId}_${seq}`
  const heads = db.query("SELECT id FROM erase_atoms WHERE session_id = ? AND seq = ? AND kind = 'message'").all(sessionId, seq)
  for (const h of [{ id: rootId }, ...heads]) {
    for (const e of db.query("SELECT src_id, dst_id FROM erase_provenance WHERE edge_kind = ? AND (src_id = ? OR dst_id = ?)").all(EDGE_KIND.FORK_COPY, h.id, h.id)) {
      const otherId = e.src_id === h.id ? e.dst_id : e.src_id
      const om = db.query("SELECT session_id FROM erase_atoms WHERE id = ?").get(otherId)
      if (om?.session_id && om.session_id !== sessionId) candidateSessions.add(om.session_id)
    }
  }
  if (coreDb && hasTable(coreDb, "session_v2") && hasTable(coreDb, "session_message")) {
    try {
      const hasParentCol = !!coreDb.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'parent_id'").get()
      const hasForkCol = !!coreDb.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'fork_session_id'").get()
      const maxSessionsBound = 100_000
      const seenSess = new Set([sessionId])
      const sessQ = [sessionId]
      let sessAt = 0
      while (sessAt < sessQ.length && seenSess.size < maxSessionsBound) {
        const cur = sessQ[sessAt++]
        const parentRow = hasForkCol
          ? coreDb.query("SELECT fork_session_id AS p FROM session_v2 WHERE id = ?").get(cur)
          : hasParentCol
            ? coreDb.query("SELECT parent_id AS p FROM session_v2 WHERE id = ?").get(cur)
            : null
        if (parentRow?.p && !seenSess.has(parentRow.p)) {
          seenSess.add(parentRow.p)
          sessQ.push(parentRow.p)
          candidateSessions.add(parentRow.p)
        }
        const children = hasForkCol
          ? coreDb.query("SELECT id FROM session_v2 WHERE fork_session_id = ?").all(cur)
          : hasParentCol
            ? coreDb.query("SELECT id FROM session_v2 WHERE parent_id = ?").all(cur)
            : []
        for (const ch of children) {
          if (!seenSess.has(ch.id)) {
            seenSess.add(ch.id)
            sessQ.push(ch.id)
            candidateSessions.add(ch.id)
          }
        }
      }
      if (sessAt < sessQ.length) {
        throw Object.assign(new Error(`fork lineage traversal exceeded work bound (${maxSessionsBound})`), {
          code: "erase_work_bound_exceeded",
        })
      }
    } catch (err) {
      throw err
    }
  }

  const qCoreMsg = coreDb && hasTable(coreDb, "session_message") ? coreDb.query("SELECT data FROM session_message WHERE session_id = ? AND seq = ?") : null
  const qLoc = db.query("SELECT location_json FROM erase_core_locations WHERE atom_id = ?")
  for (const s of candidateSessions) {
    if (s === sessionId) continue
    const row = qCoreMsg ? qCoreMsg.get(s, seq) : null
    if (row) {
      copies[s] = sha256(extractCoreText(row.data))
      continue
    }
    const locRow = qLoc.get(`turn_${s}_${seq}`)
    if (locRow) {
      try {
        const loc = JSON.parse(locRow.location_json)
        if (loc?.whole_sha256) copies[s] = loc.whole_sha256
      } catch {}
    }
  }
  return copies
}

function attachCopiesToPlan(db, coreDb, plannedStr, sessionId, seq) {
  if (!plannedStr) return plannedStr
  let obj
  try {
    obj = JSON.parse(plannedStr)
  } catch {
    return plannedStr
  }
  if (!obj || typeof obj !== "object") return plannedStr
  if (!obj.copies) obj.copies = buildForkCopiesMap(db, coreDb, sessionId, seq)
  return JSON.stringify(obj)
}

function lookupWholeTurnPlan(db, sessionId, seq, coreDb = null) {
  const locRow = db.query("SELECT location_json FROM erase_core_locations WHERE atom_id = ?").get(`turn_${sessionId}_${seq}`)
  if (locRow) {
    let loc
    try {
      loc = JSON.parse(locRow.location_json)
    } catch {}
    if (loc?.whole_sha256) {
      return JSON.stringify({
        targets: { [`${sessionId} ${seq}`]: { spans: "whole", text: loc.whole_sha256 } },
        copies: buildForkCopiesMap(db, coreDb, sessionId, seq),
      })
    }
  }
  if (hasTable(db, "core_withdrawals")) {
    const prev = db
      .query("SELECT planned FROM core_withdrawals WHERE session_id = ? AND seq = ? AND scope = 'turn' AND planned IS NOT NULL ORDER BY n ASC LIMIT 1")
      .get(sessionId, seq)
    if (prev?.planned) return prev.planned
  }
  return null
}

function enqueueCoreWithdrawals(db, storeObj, items, { opId = null, askedAt = null, now = Date.now(), isHeldResolution = false, currentCoreInfo = null, coreDb = null } = {}) {
  let coreWithdrawalsQueued = 0
  const coreWithdrawalNs = []
  if (!hasTable(db, "core_withdrawals") || !items?.length) return { coreWithdrawalsQueued, coreWithdrawalNs }

  const cwCols = tableCols(db, "core_withdrawals")
  const hasPlannedCol = cwCols.has("planned")
  const hasOpCol = cwCols.has("op")
  const hasStagedCol = cwCols.has("staged")
  const hasResolvedCol = cwCols.has("resolved")
  const hasErasedTurns = hasTable(db, "erased_turns")
  const stagedVal = storeObj?.staging != null ? String(storeObj.staging) : null
  const withdrawAt = askedAt ?? now

  const qExistingQuote = db.query("SELECT n FROM core_withdrawals WHERE session_id = ? AND seq = ? AND scope = 'quote' AND COALESCE(digest, '') = COALESCE(?, '') AND kind = 'erase' AND sent_at IS NULL LIMIT 1")
  const qExistingTurn = db.query("SELECT n FROM core_withdrawals WHERE session_id = ? AND seq = ? AND scope = 'turn' AND kind = 'erase' AND sent_at IS NULL LIMIT 1")

  const insCols = ["session_id", "seq", "scope", "kind", "part", "digest", "at", "sent_at", "outcome"]
  if (hasPlannedCol) insCols.push("planned")
  if (hasOpCol) insCols.push("op")
  if (hasStagedCol) insCols.push("staged")
  if (hasResolvedCol) insCols.push("resolved")
  const placeholders = insCols.map((c) => (c === "kind" ? "'erase'" : c === "sent_at" || c === "outcome" ? "NULL" : "?")).join(", ")
  const qQueue = db.query(`INSERT INTO core_withdrawals(${insCols.join(", ")}) VALUES (${placeholders})`)

  for (const w of items) {
    if (hasErasedTurns && w.scope === "turn") db.query("INSERT OR IGNORE INTO erased_turns(session_id, seq) VALUES (?, ?)").run(w.session_id, w.seq)
    const dup = w.scope === "quote" ? qExistingQuote.get(w.session_id, w.seq, w.digest) : qExistingTurn.get(w.session_id, w.seq)
    if (dup) {
      if (isHeldResolution && hasResolvedCol) {
        db.query("UPDATE core_withdrawals SET resolved = 'whole', outcome = NULL WHERE n = ? AND sent_at IS NULL").run(dup.n)
      }
      coreWithdrawalNs.push(dup.n)
      continue
    }

    let plannedVal = attachCopiesToPlan(db, coreDb, w.planned ?? null, w.session_id, w.seq)
    let resolvedVal = w.resolved ?? null
    if (w.scope === "turn") {
      if (isHeldResolution) {
        const curTextSha = currentCoreInfo?.turnTextShas?.[`${w.session_id}\0${w.seq}`]
        if (curTextSha && curTextSha !== "MISSING") {
          plannedVal = JSON.stringify({
            targets: { [`${w.session_id} ${w.seq}`]: { spans: "whole", text: curTextSha } },
            whole: [`${w.session_id} ${w.seq}`],
            copies: buildForkCopiesMap(db, coreDb, w.session_id, w.seq),
          })
        }
        resolvedVal = resolvedVal ?? "whole"
      }
      if (!plannedVal) {
        const curTextSha = currentCoreInfo?.turnTextShas?.[`${w.session_id}\0${w.seq}`]
        if (curTextSha && curTextSha !== "MISSING") {
          plannedVal = JSON.stringify({
            targets: { [`${w.session_id} ${w.seq}`]: { spans: "whole", text: curTextSha } },
            copies: buildForkCopiesMap(db, coreDb, w.session_id, w.seq),
          })
        }
      }
      if (!plannedVal) {
        plannedVal = lookupWholeTurnPlan(db, w.session_id, w.seq, coreDb)
      }
      if (!plannedVal && coreDb && hasTable(coreDb, "session_message")) {
        const coreRow = coreDb.query("SELECT data FROM session_message WHERE session_id = ? AND seq = ?").get(w.session_id, w.seq)
        if (coreRow) {
          plannedVal = JSON.stringify({
            targets: { [`${w.session_id} ${w.seq}`]: { spans: "whole", text: sha256(extractCoreText(coreRow.data)) } },
            copies: buildForkCopiesMap(db, coreDb, w.session_id, w.seq),
          })
        }
      }
    }

    if (coreDb && hasPlannedCol && !plannedVal) {
      throw Object.assign(
        new Error(`unbound Core withdrawal plan for ${w.session_id}:${w.seq} (${w.scope})`),
        { code: "unbound_core_withdrawal_plan" },
      )
    }

    const vals = [w.session_id, w.seq, w.scope, w.part ?? null, w.digest ?? null, withdrawAt]
    if (hasPlannedCol) vals.push(plannedVal)
    if (hasOpCol) vals.push(opId)
    if (hasStagedCol) vals.push(stagedVal)
    if (hasResolvedCol) vals.push(resolvedVal)
    const res = qQueue.run(...vals)
    coreWithdrawalNs.push(Number(res.lastInsertRowid))
    coreWithdrawalsQueued++
  }

  return { coreWithdrawalsQueued, coreWithdrawalNs }
}

/**
 * Drop unused entities, aliases, and alias proposals matching store.mjs dropUnused semantics.
 */
function dropUnusedEntities(db, entityIds) {
  const removed = new Set()
  if (!entityIds.size || !hasTable(db, "entities")) return removed
  const hasFactEntities = hasTable(db, "fact_entities")
  const hasEdges = hasTable(db, "edges")
  const hasAliases = hasTable(db, "entity_aliases")
  const hasProposals = hasTable(db, "alias_proposals")
  const normKey = (name) => String(name).normalize("NFKC").toLowerCase().trim()
  const goneNames = new Set()

  for (const eid of entityIds) {
    const usedInFacts = hasFactEntities && !!eraseMaintenance.entityUsedByFact(db).get(eid)
    const usedInEdges = hasEdges && !!eraseMaintenance.entityUsedByEdge(db).get(eid, eid)
    if (usedInFacts || usedInEdges) continue
    for (const row of eraseMaintenance.entityName(db).all(eid)) goneNames.add(normKey(row.name))
    if (hasAliases) {
      for (const row of eraseMaintenance.aliasNames(db).all(eid)) goneNames.add(normKey(row.shown))
      db.query("DELETE FROM entity_aliases WHERE entity_id = ?").run(eid)
    }
    if (hasProposals) db.query("DELETE FROM alias_proposals WHERE keep = ? OR merge = ?").run(eid, eid)
    if (db.query("DELETE FROM entities WHERE id = ?").run(eid).changes) removed.add(eid)
  }

  if (goneNames.size && hasProposals) {
    for (const row of eraseMaintenance.proposals(db).all()) {
      const was = JSON.parse(row.names || "[]")
      const left = was.filter((name) => !goneNames.has(normKey(name)))
      if (left.length === was.length) continue
      if (left.length < 2) db.query("DELETE FROM alias_proposals WHERE n = ?").run(row.n)
      else db.query("UPDATE alias_proposals SET names = ? WHERE n = ?").run(JSON.stringify(left), row.n)
    }
  }
  return removed
}

/**
 * Shared complete cleanup for a single legacy `fact` row and all tables/caches it touched.
 * Used identically by transactional erasure AND replay tombstone enforcement (#3, #18).
 */
function scrubLegacyFactRecord(db, factId, candidateEntities) {
  if (hasTable(db, "fact_entities")) {
    for (const r of eraseMaintenance.factEntities(db).all(factId)) candidateEntities.add(r.entity_id)
    db.query("DELETE FROM fact_entities WHERE fact_id = ?").run(factId)
  }
  if (hasTable(db, "edges")) {
    for (const r of eraseMaintenance.factEdges(db).all(factId)) {
      candidateEntities.add(r.src)
      candidateEntities.add(r.dst)
    }
    db.query("DELETE FROM edges WHERE fact_id = ?").run(factId)
  }
  if (hasTable(db, "facts_fts")) db.query("DELETE FROM facts_fts WHERE fact_id = ?").run(factId)
  if (hasTable(db, "vectors")) db.query("DELETE FROM vectors WHERE fact_id = ?").run(factId)
  if (hasTable(db, "injections")) db.query("DELETE FROM injections WHERE fact_id = ?").run(factId)
  if (hasTable(db, "core_holds")) db.query("DELETE FROM core_holds WHERE fact_id = ?").run(factId)
  if (hasTable(db, "core_status")) db.query("DELETE FROM core_status WHERE fact_id = ?").run(factId)
  if (hasTable(db, "evidence")) db.query("DELETE FROM evidence WHERE fact_id = ?").run(factId)
  if (hasTable(db, "contributions")) db.query("DELETE FROM contributions WHERE fact_id = ?").run(factId)
  if (hasTable(db, "retracted_turns")) db.query("DELETE FROM retracted_turns WHERE fact_id = ?").run(factId)
  if (hasTable(db, "retracted_chunks")) db.query("DELETE FROM retracted_chunks WHERE fact_id = ?").run(factId)
  if (hasTable(db, "told_places")) db.query("DELETE FROM told_places WHERE fact_id = ?").run(factId)
  if (hasTable(db, "successions")) db.query("DELETE FROM successions WHERE fact_id = ?").run(factId)
  if (hasTable(db, "pin_refs")) {
    const pinIds = eraseMaintenance.ownerPins(db).all(`fact:${factId}`).map((r) => r.pin_id)
    db.query("DELETE FROM pin_refs WHERE owner = ?").run(`fact:${factId}`)
    if (hasTable(db, "pins")) {
      for (const pid of pinIds) {
        if (!eraseMaintenance.pinUsed(db).get(pid)) db.query("DELETE FROM pins WHERE id = ?").run(pid)
      }
    }
  }
  if (hasTable(db, "log")) db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(factId)
  if (hasTable(db, "tombstones")) db.query("UPDATE tombstones SET condition = NULL WHERE fact_id = ?").run(factId)
  if (hasTable(db, "facts")) db.query("DELETE FROM facts WHERE id = ?").run(factId)
}

function scrubLinksAndEntities(db, erasedFactIds, candidateEntities, storeObj) {
  const removed = dropUnusedEntities(db, candidateEntities)
  const endpoint = (name) => {
    if (typeof name !== "string") return false
    if (name.startsWith("fact:")) return erasedFactIds.has(name.slice(5))
    if (name.startsWith("entity:")) return removed.has(name.slice(7))
    return erasedFactIds.has(name) || removed.has(name)
  }
  if (hasTable(db, "links") && (erasedFactIds.size > 0 || candidateEntities.size > 0)) {
    const cols = tableCols(db, "links")
    for (const l of eraseMaintenance.links(db, cols.has("claim"), cols.has("verify_basis")).all()) {
      let ev = []
      try {
        ev = JSON.parse(l.evidence || "[]")
      } catch {}
      const touchesErasedFact = Array.isArray(ev) && ev.some((e) => erasedFactIds.has(e?.fact_id ?? e?.factId))
      const touchesErasedEndpoint = endpoint(l.src) || endpoint(l.dst)
      if (touchesErasedFact || touchesErasedEndpoint) {
        const sets = ["evidence = '[]'"]
        if (cols.has("claim")) sets.push("claim = NULL")
        if (cols.has("verify_basis")) sets.push("verify_basis = NULL")
        if (cols.has("state")) sets.push("state = 'REVOKED'")
        if (cols.has("status")) sets.push("status = 'revoked'")
        if (cols.has("sessions")) sets.push("sessions = '[]'")
        db.query(`UPDATE links SET ${sets.join(", ")} WHERE n = ?`).run(l.n)
        if (hasTable(db, "log")) db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(`link:${l.n}`)
      }
    }
  }
  if (storeObj && typeof storeObj === "object" && "aliasCache" in storeObj) {
    storeObj.aliasCache = null
  }
}

function scrubLegacyChunk(db, key) {
  const cid = Number(key)
  if (hasTable(db, "chunks_fts")) db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(cid)
  if (hasTable(db, "chunk_vectors")) db.query("DELETE FROM chunk_vectors WHERE chunk_id = ?").run(cid)
  if (hasTable(db, "chunk_vector_shown")) db.query("DELETE FROM chunk_vector_shown WHERE chunk_id = ?").run(cid)
  if (hasTable(db, "retracted_chunks")) db.query("DELETE FROM retracted_chunks WHERE chunk_id = ?").run(cid)
  if (hasTable(db, "chunks")) db.query("DELETE FROM chunks WHERE id = ?").run(cid)
}

function scrubLegacyEpisode(db, sessionId) {
  if (hasTable(db, "episodes_fts")) db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(sessionId)
  if (hasTable(db, "episodes")) db.query("DELETE FROM episodes WHERE session_id = ?").run(sessionId)
}

function scrubLegacyAffect(db, affectId) {
  if (hasTable(db, "log")) db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(affectId)
  if (hasTable(db, "affect")) db.query("DELETE FROM affect WHERE id = ?").run(affectId)
}

function scrubLegacyThreadEvent(db, eventId, touchedThreads) {
  if (hasTable(db, "thread_events")) {
    const row = eraseMaintenance.eventThread(db).get(eventId)
    if (row?.thread_id) touchedThreads.add(row.thread_id)
    db.query("DELETE FROM thread_events WHERE id = ?").run(eventId)
  }
  if (hasTable(db, "log")) db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(eventId)
}

function scrubLegacyReflection(db, reflectionId) {
  if (hasTable(db, "reflection_sources")) db.query("DELETE FROM reflection_sources WHERE reflection_id = ?").run(reflectionId)
  if (hasTable(db, "reflections")) db.query("DELETE FROM reflections WHERE id = ?").run(reflectionId)
}

function resolveHeadMeta(qAtomMeta, atomId) {
  let cur = qAtomMeta.get(atomId)
  const seen = new Set()
  while (cur?.status === ATOM_STATUS.SUPERSEDED && cur.superseded_by && !seen.has(cur.id)) {
    seen.add(cur.id)
    cur = qAtomMeta.get(cur.superseded_by)
  }
  return cur ?? null
}

function recomputeTouchedThreads(db, qAtomMeta, touchedThreads, now) {
  if (!touchedThreads.size || !hasTable(db, "threads") || !hasTable(db, "thread_events")) return
  const threadCols = tableCols(db, "threads")
  const hasLog = hasTable(db, "log")
  const hasFollowup = hasTable(db, "followup_log")
  const followupCols = hasFollowup ? tableCols(db, "followup_log") : new Set()
  for (const threadId of touchedThreads) {
    if (hasLog) db.query("UPDATE log SET detail = NULL WHERE op = 'thread_recompute' AND json_extract(detail, '$.thread_id') = ?").run(threadId)
    if (hasFollowup && followupCols.has("trigger_reason")) {
      db.query("UPDATE followup_log SET trigger_reason = NULL WHERE thread_id = ?").run(threadId)
    }
    const latest = eraseMaintenance.latestEvent(db)
      .get(threadId)
    if (!latest) {
      if (hasTable(db, "affect")) db.query("UPDATE affect SET thread_id = NULL WHERE thread_id = ?").run(threadId)
      if (hasFollowup) db.query("DELETE FROM followup_log WHERE thread_id = ?").run(threadId)
      db.query("DELETE FROM threads WHERE thread_id = ?").run(threadId)
    } else {
      const cleanTopicKey = `redacted:${sha256(String(latest.summary ?? "")).slice(0, 16)}`
      const sets = [
        "topic = ?",
        "topic_key = ?",
        "current_summary = ?",
        "current_state = ?",
        "last_event_at = ?",
        "entity_name = NULL",
        "unresolved_questions = '[]'",
        "updated_at = ?",
      ]
      if (threadCols.has("closed_reason")) sets.push("closed_reason = NULL")
      db.query(`UPDATE threads SET ${sets.join(", ")} WHERE thread_id = ?`).run(
        latest.summary,
        cleanTopicKey,
        latest.summary,
        latest.state ?? null,
        latest.occurred_at,
        now,
        threadId,
      )

      // Ensure surviving thread keeps a live clean aggregate atom linked to current event heads (F3)
      db.query("DELETE FROM erase_legacy_tombstones WHERE legacy_key IN (?, ?)").run(`thread:${threadId}`, threadId)
      const survivingEvIds = []
      forEachPaged(eraseMaintenance.visibleEventPage(db),
        [threadId],
        (r) => {
          const h = resolveHeadMeta(qAtomMeta, `te_${r.id}`)
          if (h && h.status === ATOM_STATUS.ACTIVE) survivingEvIds.push(h.id)
        },
      )
      const freshAggId = `thread_${threadId}_rev_${randomUUID().replaceAll("-", "").slice(0, 8)}`
      db.query(`
        INSERT INTO erase_atoms(id, kind, session_id, seq, role, parent_id, unit_index, unit_path, canonical_hash, payload, revision, status, superseded_by, has_erased_child, created_at, erased_at)
        VALUES (?, 'thread', NULL, NULL, 'assistant', NULL, NULL, '$', ?, ?, 1, 'active', NULL, 0, ?, NULL)
      `).run(freshAggId, atomContentHash({ topic: latest.summary, summary: latest.summary, state: latest.state }), JSON.stringify({ kind: "text", nfc: latest.summary }), now)
      for (const evAid of survivingEvIds) {
        db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, 'derived_from', ?)").run(freshAggId, evAid, now)
      }
      db.query("INSERT OR IGNORE INTO erase_projections(atom_id, target_table, target_key) VALUES (?, 'threads', ?)").run(freshAggId, threadId)
      db.query("INSERT OR REPLACE INTO erase_legacy_map(legacy_key, atom_id, legacy_table, migrated_at) VALUES (?, ?, 'threads', ?)").run(`thread:${threadId}`, freshAggId, now)
      db.query("INSERT OR REPLACE INTO erase_legacy_map(legacy_key, atom_id, legacy_table, migrated_at) VALUES (?, ?, 'threads', ?)").run(threadId, freshAggId, now)
    }
  }
}

/**
 * Scrub materialized legacy projections, severed support evidence, caches, and queue durable Core withdrawals
 * inside the same SQLite transaction as atom tombstoning.
 */
export function scrubLegacyProjections(
  db,
  erasedIds,
  {
    severedSupports = [],
    opId = null,
    askedAt = null,
    now = Date.now(),
    storeObj = null,
    coreDb = null,
    noCoreWithdrawalAtomIds = null,
    isHeldResolution = false,
    currentCoreInfo = null,
  } = {},
) {
  const qProj = db.query("SELECT target_table, target_key FROM erase_projections WHERE atom_id = ?")
  const qDelProj = db.query("DELETE FROM erase_projections WHERE atom_id = ?")
  const qLegacyForAtom = db.query("SELECT legacy_key, legacy_table FROM erase_legacy_map WHERE atom_id = ?")
  const qInsLegacyTomb = db.query("INSERT OR REPLACE INTO erase_legacy_tombstones(legacy_key, atom_id, legacy_table, erased_at) VALUES (?, ?, ?, ?)")
  const qDelLegacyMap = db.query("DELETE FROM erase_legacy_map WHERE atom_id = ?")
  const qAtomMeta = db.query("SELECT id, kind, session_id, seq, role, parent_id, status, superseded_by FROM erase_atoms WHERE id = ?")
  const qCoreLoc = db.query("SELECT location_json FROM erase_core_locations WHERE atom_id = ?")

  const hasFacts = hasTable(db, "facts")
  const hasChunks = hasTable(db, "chunks")
  const hasEpisodes = hasTable(db, "episodes")
  const hasCoreHolds = hasTable(db, "core_holds")
  const hasThreads = hasTable(db, "threads")
  const hasThreadEvents = hasTable(db, "thread_events")
  const hasPins = hasTable(db, "pins")
  const hasPinRefs = hasTable(db, "pin_refs")
  const hasMeta = hasTable(db, "meta")
  const hasCoreWithdrawals = hasTable(db, "core_withdrawals")
  const hasErasedTurns = hasTable(db, "erased_turns")

  const erasedSet = new Set(erasedIds ?? [])
  const touchedThreads = new Set()
  const candidateEntities = new Set()
  const erasedFactIds = new Set()
  const coreWithdrawals = new Map() // key -> { session_id, seq, scope, part, digest, planned, fact_id }
  let derivedChanged = false

  const noCoreSet = noCoreWithdrawalAtomIds instanceof Set ? noCoreWithdrawalAtomIds : new Set(noCoreWithdrawalAtomIds ?? [])

  for (const atomId of erasedIds ?? []) {
    const meta = qAtomMeta.get(atomId)
    const skipCoreWithdrawal = noCoreSet.has(atomId)
    let hasExplicitCoreProj = skipCoreWithdrawal

    const projs = qProj.all(atomId)
    for (const lm of qLegacyForAtom.all(atomId)) {
      // Only record durable legacy fact tombstone if no surviving active owner remains for that legacy fact
      if (lm.legacy_table === "facts") {
        const factKey = lm.legacy_key.startsWith("fact:") ? lm.legacy_key.slice(5) : lm.legacy_key
        const otherLiveOwner = db
          .query(
            "SELECT 1 FROM erase_projections p JOIN erase_atoms a ON a.id = p.atom_id WHERE p.target_table = 'facts' AND p.target_key = ? AND a.status = 'active' LIMIT 1",
          )
          .get(factKey)
        if (otherLiveOwner) continue
      }
      qInsLegacyTomb.run(lm.legacy_key, atomId, lm.legacy_table, now)
    }

    for (const { target_table: tbl, target_key: key } of projs) {
      if (tbl === "core_messages") {
        if (!skipCoreWithdrawal) {
          hasExplicitCoreProj = true
          try {
            const parsed = JSON.parse(key)
            if (parsed?.session_id && Number.isInteger(parsed.seq)) {
              coreWithdrawals.set(`turn\0${parsed.session_id}\0${parsed.seq}`, {
                session_id: parsed.session_id,
                seq: parsed.seq,
                scope: "turn",
                part: null,
                digest: null,
                planned: parsed.whole_sha256
                  ? JSON.stringify({ targets: { [`${parsed.session_id} ${parsed.seq}`]: { spans: "whole", text: parsed.whole_sha256 } } })
                  : null,
                fact_id: null,
              })
            }
          } catch (error) {
            if (!(error instanceof SyntaxError)) throw error
          }
        }
      } else if (tbl === "core_unit_location") {
        if (!skipCoreWithdrawal) {
          hasExplicitCoreProj = true
          if (!meta?.parent_id || !erasedSet.has(meta.parent_id)) {
          try {
            const loc = JSON.parse(key)
            if (loc?.session_id && Number.isInteger(loc.seq)) {
              if (loc.quote_digest && loc.unit_len > 0) {
                const planned =
                  loc.unit_sha256 && loc.whole_sha256
                    ? JSON.stringify({
                        targets: { [`${loc.session_id} ${loc.seq}`]: { spans: [loc.unit_sha256], text: loc.whole_sha256 } },
                        copies: buildForkCopiesMap(db, coreDb, loc.session_id, loc.seq),
                      })
                    : null
                coreWithdrawals.set(`quote\0${loc.session_id}\0${loc.seq}\0${loc.quote_digest}`, {
                  session_id: loc.session_id,
                  seq: loc.seq,
                  scope: "quote",
                  part: loc.unit_len,
                  digest: loc.quote_digest,
                  planned,
                  fact_id: null,
                })
              } else {
                coreWithdrawals.set(`turn\0${loc.session_id}\0${loc.seq}`, {
                  session_id: loc.session_id,
                  seq: loc.seq,
                  scope: "turn",
                  part: null,
                  digest: null,
                  planned: loc.whole_sha256
                    ? JSON.stringify({
                        targets: { [`${loc.session_id} ${loc.seq}`]: { spans: "whole", text: loc.whole_sha256 } },
                        copies: buildForkCopiesMap(db, coreDb, loc.session_id, loc.seq),
                      })
                    : null,
                  fact_id: null,
                })
              }
            }
          } catch (error) {
            if (!(error instanceof SyntaxError)) throw error
          }
        }
        }
      } else if (tbl === "facts" && hasFacts) {
        const otherLiveOwner = db
          .query(
            "SELECT 1 FROM erase_projections p JOIN erase_atoms a ON a.id = p.atom_id WHERE p.target_table = 'facts' AND p.target_key = ? AND p.atom_id != ? AND a.status = 'active' LIMIT 1",
          )
          .get(key, atomId)
        if (otherLiveOwner) continue

        const existingFactRow = eraseMaintenance.factSlot(db).get(key)
        if (existingFactRow) {
          const slotId = factSlotIdentity(storeObj, existingFactRow)
          if (slotId) {
            db.query(`
              INSERT INTO erase_identity_tombstones(slot_key, identity_hash, atom_id, erased_at) VALUES (?, ?, ?, ?)
              ON CONFLICT(slot_key, identity_hash) DO UPDATE SET
                atom_id = excluded.atom_id,
                erased_at = MAX(erase_identity_tombstones.erased_at, excluded.erased_at)
            `).run(
              slotId.slotKey,
              slotId.identityHash,
              atomId,
              askedAt ?? now,
            )
          }
        }
        erasedFactIds.add(key)
        scrubLegacyFactRecord(db, key, candidateEntities)
      } else if (tbl === "chunks" && hasChunks) {
        scrubLegacyChunk(db, key)
      } else if (tbl === "episodes" && hasEpisodes) {
        scrubLegacyEpisode(db, key)
      } else if (tbl === "affect" && hasTable(db, "affect")) {
        scrubLegacyAffect(db, key)
        derivedChanged = true
      } else if (tbl === "thread_events" && hasThreadEvents) {
        scrubLegacyThreadEvent(db, key, touchedThreads)
        derivedChanged = true
      } else if (tbl === "threads" && hasThreads) {
        touchedThreads.add(key)
        derivedChanged = true
      } else if (tbl === "reflections" && hasTable(db, "reflections")) {
        scrubLegacyReflection(db, key)
        derivedChanged = true
      } else if (tbl === "pins" && hasPins) {
        if (hasPinRefs) db.query("DELETE FROM pin_refs WHERE pin_id = ?").run(key)
        db.query("DELETE FROM pins WHERE id = ?").run(key)
      } else if (tbl === "core_withdrawals" && hasCoreWithdrawals) {
        db.query("UPDATE core_withdrawals SET resolved = COALESCE(resolved, 'erased_by_id') WHERE n = ?").run(Number(key))
      }
    }

    // Fallback check against immutable erase_core_locations on retry (both units AND whole message turns - F8!)
    if (!hasExplicitCoreProj && meta && (meta.kind === "message" || meta.kind === "unit") && meta.session_id && Number.isInteger(meta.seq) && meta.role !== "tool") {
      if (meta.kind === "unit" && meta.parent_id && erasedSet.has(meta.parent_id)) {
        hasExplicitCoreProj = true
      } else {
        const savedLoc = qCoreLoc.get(atomId)
        if (savedLoc) {
          try {
            const loc = JSON.parse(savedLoc.location_json)
            if (loc?.quote_digest && loc.unit_len > 0) {
              const planned =
                loc.unit_sha256 && loc.whole_sha256
                  ? JSON.stringify({
                      targets: { [`${loc.session_id} ${loc.seq}`]: { spans: [loc.unit_sha256], text: loc.whole_sha256 } },
                      copies: buildForkCopiesMap(db, coreDb, loc.session_id, loc.seq),
                    })
                  : null
              coreWithdrawals.set(`quote\0${loc.session_id}\0${loc.seq}\0${loc.quote_digest}`, {
                session_id: loc.session_id,
                seq: loc.seq,
                scope: "quote",
                part: loc.unit_len,
                digest: loc.quote_digest,
                planned,
                fact_id: null,
              })
              hasExplicitCoreProj = true
            } else if (loc?.whole_sha256) {
              const planned = JSON.stringify({
                targets: { [`${loc.session_id} ${loc.seq}`]: { spans: "whole", text: loc.whole_sha256 } },
                copies: buildForkCopiesMap(db, coreDb, loc.session_id, loc.seq),
              })
              coreWithdrawals.set(`turn\0${loc.session_id}\0${loc.seq}`, {
                session_id: loc.session_id,
                seq: loc.seq,
                scope: "turn",
                part: null,
                digest: null,
                planned,
                fact_id: null,
              })
              hasExplicitCoreProj = true
            }
          } catch (error) {
            if (!(error instanceof SyntaxError)) throw error
          }
        }
      }
      if (!hasExplicitCoreProj) {
        const turnKey = `turn\0${meta.session_id}\0${meta.seq}`
        if (!coreWithdrawals.has(turnKey)) {
          coreWithdrawals.set(turnKey, {
            session_id: meta.session_id,
            seq: meta.seq,
            scope: "turn",
            part: null,
            digest: null,
            planned: null,
            fact_id: null,
          })
        }
      }
    }

    qDelProj.run(atomId)
    qDelLegacyMap.run(atomId)
  }

  // Finding 5: Scrub severed evidence & core_holds entries when a corroborated fact retains live support
  for (const { srcId, dstId } of severedSupports ?? []) {
    const srcProj = db.query("SELECT target_key FROM erase_projections WHERE atom_id = ? AND target_table = 'facts'").get(srcId)
    const dstMeta = qAtomMeta.get(dstId)
    if (!srcProj?.target_key || !dstMeta?.session_id || !Number.isInteger(dstMeta.seq)) continue
    const factId = srcProj.target_key
    if (hasTable(db, "evidence")) {
      db.query("DELETE FROM evidence WHERE fact_id = ? AND session_id = ? AND seq = ?").run(factId, dstMeta.session_id, dstMeta.seq)
    }
    if (hasCoreHolds) {
      for (const h of eraseMaintenance.holdsForCleanup(db).all(factId)) {
        try {
          const kept = JSON.parse(h.evidence || "[]").filter((e) => !((e.session_id ?? h.session_id) === dstMeta.session_id && e.seq === dstMeta.seq))
          if (kept.length === 0) db.query("DELETE FROM core_holds WHERE n = ?").run(h.n)
          else db.query("UPDATE core_holds SET evidence = ? WHERE n = ?").run(JSON.stringify(kept), h.n)
        } catch {}
      }
    }
  }

  scrubLinksAndEntities(db, erasedFactIds, candidateEntities, storeObj)

  recomputeTouchedThreads(db, qAtomMeta, touchedThreads, now)
  if (derivedChanged && hasMeta) {
    db.query("DELETE FROM meta WHERE key GLOB 'm3.reflection_report.*' OR key GLOB 'm3.reflection_hash.*'").run()
  }

  // Finding 1, 9, 10, 16 & R5, R9: Unified planned/staged/askedAt Core withdrawal queueing
  const { coreWithdrawalsQueued, coreWithdrawalNs } = enqueueCoreWithdrawals(db, storeObj, [...coreWithdrawals.values()], {
    opId,
    askedAt,
    now,
    isHeldResolution,
    currentCoreInfo,
    coreDb,
  })

  return { coreWithdrawalsQueued, coreWithdrawalNs }
}

function alignForkUnits(atomStore, db, childRoot, parentRoot, now) {
  const childUnits = db.query("SELECT id, canonical_hash FROM erase_atoms WHERE parent_id = ? AND status = 'active' ORDER BY unit_index").all(childRoot)
  const parentUnits = db.query("SELECT id, canonical_hash FROM erase_atoms WHERE parent_id = ? AND status = 'active' ORDER BY unit_index").all(parentRoot)
  if (childUnits.length === 0 || parentUnits.length === 0) return
  const qIns = db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, ?, ?)")
  linkForkUnitsSymmetrically(qIns, childUnits, parentUnits, parentRoot, now)
}

/**
 * Create a stable adapter wrapping an existing MemoryStore (or SQLite db) with the AtomStore + single eraseById pipeline.
 */
export function createEraseAdapter(storeOrDb, { coreDb = null, legacyFallback = null, legacyReceipt = null, autoPhysicalCleanup = true } = {}) {
  const db = storeOrDb?.db ?? storeOrDb
  const storeObj = storeOrDb?.db ? storeOrDb : null
  const readProof = legacyReceipt ?? storeObj?.mixedForgetProof?.bind(storeObj)
  const quoteDigestFn = typeof storeObj?.quoteDigest === "function" ? storeObj.quoteDigest.bind(storeObj) : null
  const atomStore = createAtomStore(db, { ownsDb: false, quoteDigest: quoteDigestFn })
  installLegacyDirtyTriggers(db)

  const inspectCoreForClosure = (closure) => {
    try {
      const turns = new Map()
      const turnTextShas = {}
      const wholeMessageWithdrawals = []
      const hasQuoteDigest = typeof storeObj?.quoteDigest === "function"
      const closureSet = new Set(closure.closureIds)
      if (coreDb && !hasTable(coreDb, "session_message")) {
        return { unreadable: true, error: "core_session_message_missing" }
      }
      const canInspectCore = !!coreDb
      const hasCwTable = hasTable(db, "core_withdrawals")
      let unboundCoreLocation = null

      // R3 & B3: Authoritatively inspect live Memory fact state (facts, evidence, core_holds, fact_entities + entities)
      const factState = []
      const evidenceState = []
      const holdState = []
      const entityState = []
      const seenFactIds = new Set()
      const hasFacts = hasTable(db, "facts")
      const hasEvidence = hasTable(db, "evidence")
      const hasHolds = hasTable(db, "core_holds")
      const hasFactEntities = hasTable(db, "fact_entities")
      const hasEntities = hasTable(db, "entities")
      const factCols = hasFacts ? tableCols(db, "facts") : new Set()
      const qFactProj = db.query("SELECT target_key FROM erase_projections WHERE atom_id = ? AND target_table = 'facts'")
      const qFactRow = hasFacts ? eraseMaintenance.fact(db) : null
      const qEvRows = hasEvidence
        ? eraseMaintenance.evidenceForSync(db)
        : null
      const qHoldRows = hasHolds ? eraseMaintenance.holdsForSync(db) : null
      const qEntRows = hasFactEntities
        ? hasEntities
          ? eraseMaintenance.entitiesForSync(db)
          : eraseMaintenance.entityIdsForSync(db)
        : null
      const qCoreLoc = db.query("SELECT location_json FROM erase_core_locations WHERE atom_id = ?")

      for (const id of [...closure.closureIds, ...(closure.stillKeptIds ?? [])]) {
        const inClosure = closureSet.has(id)
        const meta = atomStore.getAtomMeta(id)
        if (!meta) continue
        if (hasFacts && qFactRow) {
          for (const fp of qFactProj.all(id)) {
            if (seenFactIds.has(fp.target_key)) continue
            seenFactIds.add(fp.target_key)
            const fr = qFactRow.get(fp.target_key)
            if (fr) {
              factState.push([
                fr.id,
                fr.kind ?? null,
                fr.section ?? null,
                factCols.has("scope") ? (fr.scope ?? null) : null,
                fr.text ?? null,
                fr.detail ?? null,
                fr.condition ?? null,
                fr.slot ?? null,
                factCols.has("entities") ? (fr.entities ?? null) : null,
              ])
            }
            if (qEvRows) {
              for (const er of qEvRows.all(fp.target_key)) {
                evidenceState.push([er.fact_id, er.session_id ?? null, er.seq ?? null, er.role ?? null, er.quote ?? null, er.at ?? null])
              }
            }
            if (qHoldRows) {
              for (const hr of qHoldRows.all(fp.target_key)) {
                holdState.push([hr.n, hr.fact_id, hr.session_id ?? null, hr.evidence ?? null])
              }
            }
            if (qEntRows) {
              for (const ent of qEntRows.all(fp.target_key)) {
                entityState.push([ent.fact_id, ent.entity_id, ent.name ?? null])
              }
            }
          }
        }
        if (!inClosure || !canInspectCore || !meta.session_id || !Number.isInteger(meta.seq) || meta.role === "tool") continue
        if (meta.kind !== "message" && meta.kind !== "unit") continue
        const tKey = `${meta.session_id}\0${meta.seq}`
        if (!turns.has(tKey)) {
          const row = coreDb.query("SELECT id, data FROM session_message WHERE session_id = ? AND seq = ?").get(meta.session_id, meta.seq)
          turns.set(tKey, row ? sha256(String(row.data)) : "MISSING")
          turnTextShas[tKey] = row ? sha256(extractCoreText(row.data)) : "MISSING"
        }
        const isWhole = meta.kind === "message" || !meta.parent_id || closureSet.has(meta.parent_id) || !hasQuoteDigest
        if (isWhole) wholeMessageWithdrawals.push({ session_id: meta.session_id, seq: meta.seq })
        if (hasCwTable && !unboundCoreLocation) {
          const locRow = qCoreLoc.get(id)
          let loc = null
          try {
            loc = locRow ? JSON.parse(locRow.location_json) : null
          } catch {}
          if (!isWhole) {
            if (!loc?.quote_digest || !(loc.unit_len > 0) || !loc.unit_sha256 || !loc.whole_sha256) {
              unboundCoreLocation = `quote_${id}`
            }
          } else if (!loc?.whole_sha256 && turnTextShas[tKey] === "MISSING") {
            unboundCoreLocation = `turn_${meta.session_id}_${meta.seq}`
          }
        }
      }
      const forkCopies = {}
      if (canInspectCore) {
        for (const tKey of turns.keys()) {
          const idx = tKey.indexOf("\0")
          const sess = tKey.slice(0, idx)
          const seq = Number(tKey.slice(idx + 1))
          const cmap = buildForkCopiesMap(db, coreDb, sess, seq)
          const sortedEntries = Object.entries(cmap).sort(([a], [b]) => a.localeCompare(b))
          if (sortedEntries.length > 0) forkCopies[`${sess}\0${seq}`] = sortedEntries
        }
      }
      const snapshotHash = sha256(
        JSON.stringify({
          turns: [...turns.entries()].sort(),
          forkCopies: Object.entries(forkCopies).sort(([a], [b]) => a.localeCompare(b)),
          facts: factState.sort(),
          evidence: evidenceState.sort(),
          holds: holdState.sort(),
          entities: entityState.sort(),
        }),
      )
      return { snapshotHash, wholeMessageWithdrawals, turnTextShas, unboundCoreLocation }
    } catch (error) {
      return { unreadable: true, error: String(error?.message ?? error) }
    }
  }

  let beforeBuildPlanHook = null
  const pipeline = createErasePipeline(atomStore, {
    autoPhysicalCleanup,
    onInspectCore: inspectCoreForClosure,
    onBeforeBuildPlan: (ctx) => beforeBuildPlanHook?.(ctx),
    onEraseAtoms: (erasedIds, ctx) => scrubLegacyProjections(db, erasedIds, { ...ctx, storeObj, coreDb }),
  })

  const turnAtomId = (sessionId, seq) => `turn_${sessionId}_${seq}`

  const registerCoreUnitLocations = (sessionId, seq, coreMessageId, unitRowsOrIds, rawText = null) => {
    if (!unitRowsOrIds?.length) return
    const qUnitRow = db.query("SELECT id, unit_index, payload, canonical_hash FROM erase_atoms WHERE id = ?")
    const qInsLoc = db.query("INSERT OR REPLACE INTO erase_core_locations(atom_id, location_json) VALUES (?, ?)")
    const rawStr = rawText !== null && rawText !== undefined ? String(rawText) : null
    const wholeSha = rawStr !== null ? sha256(rawStr) : null
    const rawParts = rawStr !== null ? decomposeContent(rawStr, { raw: true }) : []
    for (let i = 0; i < unitRowsOrIds.length; i++) {
      const item = unitRowsOrIds[i]
      const uid = typeof item === "string" ? item : item.id
      const uRow = qUnitRow.get(uid)
      const unitIndex = typeof item === "object" && Number.isInteger(item.unit_index) ? item.unit_index : (uRow?.unit_index ?? i)
      let uNfcText = ""
      try {
        const parsed = JSON.parse(uRow?.payload ?? "null")
        uNfcText = typeof parsed?.nfc === "string" ? parsed.nfc : ""
      } catch {}
      // F15 & B10: preserve original raw slice by durable `unit_index` (not compacted active-unit offset)
      const rawSlice = typeof rawParts[unitIndex]?.value === "string" ? rawParts[unitIndex].value : uNfcText
      const qDigest = rawSlice && typeof storeObj?.quoteDigest === "function" ? storeObj.quoteDigest(rawSlice) : null
      const locJson = JSON.stringify({
        session_id: sessionId,
        seq,
        message_id: coreMessageId,
        unit_index: unitIndex,
        unit_len: rawSlice.length,
        quote_digest: qDigest,
        unit_sha256: rawSlice ? sha256(rawSlice) : null,
        whole_sha256: wholeSha,
        unit_hash: uRow?.canonical_hash ?? null,
      })
      db.query("DELETE FROM erase_projections WHERE atom_id = ? AND target_table = 'core_unit_location'").run(uid)
      atomStore.registerProjection(uid, "core_unit_location", locJson)
      qInsLoc.run(uid, locJson)
    }
  }

  const registerCoreMessageLocation = (rootAtomId, sessionId, seq, coreMessageId, rawText) => {
    const rawStr = String(rawText ?? "")
    const wholeSha = sha256(rawStr)
    const msgJson = JSON.stringify({ session_id: sessionId, seq, message_id: coreMessageId, whole_sha256: wholeSha })
    db.query("DELETE FROM erase_projections WHERE atom_id = ? AND target_table = 'core_messages'").run(rootAtomId)
    if (coreMessageId) atomStore.registerProjection(rootAtomId, "core_messages", msgJson)
    db.query("INSERT OR REPLACE INTO erase_core_locations(atom_id, location_json) VALUES (?, ?)").run(
      rootAtomId,
      JSON.stringify({ kind: "message", session_id: sessionId, seq, message_id: coreMessageId, whole_sha256: wholeSha }),
    )
  }

  const ensureTurnAtom = (sessionId, seq, { role = "user", content = "", createdAt = Date.now(), forkOf = null, coreMessageId = null } = {}) => {
    const id = turnAtomId(sessionId, seq)
    const existing = atomStore.getAtomMeta(id)
    if (existing || atomStore.isTombstoned(id)) return id
    if (db.query("SELECT 1 FROM erase_excluded_turns WHERE session_id = ? AND seq = ? LIMIT 1").get(sessionId, seq)) return id
    atomStore.ingestMessage({ id, sessionId, seq, role, content, forkOf, messageId: coreMessageId, createdAt })
    atomStore.registerLegacyKey(`turn:${sessionId}:${seq}`, id, "session_turns", createdAt)
    registerCoreMessageLocation(id, sessionId, seq, coreMessageId, content)
    const unitRows = db.query("SELECT id, unit_index FROM erase_atoms WHERE parent_id = ? AND status = 'active' ORDER BY unit_index ASC").all(id)
    registerCoreUnitLocations(sessionId, seq, coreMessageId, unitRows, String(content ?? ""))
    return id
  }

  /**
   * Cursor-paged, resumable, idempotent import & reconciliation of legacy Memory & Core records.
   * Tracks dirty triggers (R6), raw encoding shifts (R10), fact supersession (R13), and recall replies (R8).
   */
  const importLegacyStore = ({
    core = coreDb,
    batchSize = 500,
    maxRecords = Infinity,
    resetCursor = false,
    cursorKey = "default",
    now = Date.now(),
  } = {}) => {
    installLegacyDirtyTriggers(db)
    if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 5000) {
      throw new RangeError(`invalid batchSize: ${batchSize}`)
    }
    if (maxRecords !== Infinity && (!Number.isInteger(maxRecords) || maxRecords < 1)) {
      throw new RangeError(`invalid maxRecords: ${maxRecords}`)
    }

    const bounded = Number.isFinite(maxRecords)
    if (resetCursor) {
      db.query("DELETE FROM erase_import_cursors WHERE cursor_name LIKE ?").run(`${cursorKey}:%`)
    }
    const qGetCur = db.query("SELECT last_key FROM erase_import_cursors WHERE cursor_name = ?")
    const qSetCur = db.query("INSERT OR REPLACE INTO erase_import_cursors(cursor_name, last_key, updated_at) VALUES (?, ?, ?)")
    const startCursor = (phase) => {
      if (!bounded) return 0
      const row = qGetCur.get(`${cursorKey}:${phase}`)
      const parsed = row ? Number(row.last_key) : 0
      return Number.isFinite(parsed) && parsed > 0 ? parsed : 0
    }
    const saveCursor = (phase, val) => {
      qSetCur.run(`${cursorKey}:${phase}`, String(val), now)
    }

    const imported = {
      turns: 0,
      facts: 0,
      chunks: 0,
      episodes: 0,
      affect: 0,
      threadEvents: 0,
      threads: 0,
      reflections: 0,
      recalls: 0,
      forks: 0,
      withdrawals: 0,
      reconciled: 0,
      scrubbedResurrected: 0,
      hasMore: false,
    }
    let processed = 0
    const budgetLeft = () => Math.max(0, maxRecords - processed)
    const takeLimit = () => Math.min(batchSize, budgetLeft())

    const runBatchRaw = (fn) => atomStore.immediateTx(fn)
    const replayErasedFacts = new Set()
    const replayEntities = new Set()
    const taintedAtomsToErase = new Set()
    const taintedNoCoreAtoms = new Set()
    const markTainted = (atomId, reason = "erased_source", { noCore = false } = {}) => {
      if (!atomId) return
      taintedAtomsToErase.add(atomId)
      if (noCore) taintedNoCoreAtoms.add(atomId)
      db.query("INSERT OR IGNORE INTO erase_tainted_queue(atom_id, reason, created_at) VALUES (?, ?, ?)").run(atomId, reason, now)
    }
    const flushTaintedNow = () => {
      const queuedRows = db.query("SELECT atom_id FROM erase_tainted_queue").all().map((r) => r.atom_id)
      const allTargets = [...new Set([...taintedAtomsToErase, ...queuedRows])].filter((id) => atomStore.isLiveAtom(id))
      if (allTargets.length > 0) {
        const noCore = new Set(taintedNoCoreAtoms)
        const res = pipeline.eraseById({
          targetIds: allTargets,
          withdrawSources: false,
          noCoreWithdrawalAtomIds: noCore,
          actor: "erased_source_enforcement",
          now,
        })
        if (!res?.localCommitted) {
          // C1: Preserve erase_tainted_queue obligation intact whenever enforcement could not commit
          return
        }
        taintedAtomsToErase.clear()
        taintedNoCoreAtoms.clear()
        db.query("DELETE FROM erase_tainted_queue").run()
        return
      }
      taintedAtomsToErase.clear()
      if (queuedRows.length > 0) {
        db.query("DELETE FROM erase_tainted_queue").run()
      }
    }
    const runBatch = (fn) =>
      runBatchRaw(() => {
        const out = fn()
        flushTaintedNow()
        if (replayErasedFacts.size > 0 || replayEntities.size > 0) {
          scrubLinksAndEntities(db, replayErasedFacts, replayEntities, storeObj)
          replayErasedFacts.clear()
          replayEntities.clear()
        }
        return out
      })
    // C4: Exclude & scrub any assistant replies that arrived for pending erase requests before importing Core messages
    if (core && hasTable(core, "session_message")) {
      const pendingReqs = db.query("SELECT session_id, request_seq, excluded_at FROM erase_pending_requests").all()
      if (pendingReqs.length > 0) {
        runBatch(() => {
          for (const pr of pendingReqs) {
            const nextU =
              core
                .query("SELECT MIN(seq) AS seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'user'")
                .get(pr.session_id, pr.request_seq)?.seq ?? Number.MAX_SAFE_INTEGER
            const replies = core
              .query("SELECT seq FROM session_message WHERE session_id = ? AND seq > ? AND seq < ? AND type = 'assistant' ORDER BY seq ASC")
              .all(pr.session_id, pr.request_seq, nextU)
            for (const rp of replies) {
              db.query("INSERT OR IGNORE INTO erase_excluded_turns(session_id, seq, reason, excluded_at) VALUES (?, ?, 'erase_request_reply', ?)").run(
                pr.session_id,
                rp.seq,
                now,
              )
              if (hasTable(db, "retracted_turns")) {
                db.query("INSERT OR IGNORE INTO retracted_turns(session_id, seq, fact_id) VALUES (?, ?, '__erase_request__')").run(pr.session_id, rp.seq)
              }
              const rHead = atomStore.currentHead(turnAtomId(pr.session_id, rp.seq))
              if (rHead && atomStore.isLiveAtom(rHead.id)) {
                markTainted(rHead.id, "erase_request_reply", { noCore: true })
              }
              if (hasTable(db, "chunks")) {
                for (const ch of eraseMaintenance.turnChunks(db).all(pr.session_id, rp.seq)) {
                  scrubLegacyChunk(db, ch.id)
                  const chHead = atomStore.currentHead(`chunk_${ch.id}`)
                  if (chHead && atomStore.isLiveAtom(chHead.id)) markTainted(chHead.id, "erase_request_reply", { noCore: true })
                }
              }
              if (hasTable(db, "contributions")) {
                for (const cr of eraseMaintenance.turnContributions(db).all(pr.session_id, rp.seq)) {
                  const fk = atomStore.resolveLegacyKey(`fact:${cr.fact_id}`) ?? atomStore.resolveLegacyKey(cr.fact_id)
                  const fh = fk ? atomStore.currentHead(fk) : null
                  if (fh && atomStore.isLiveAtom(fh.id)) markTainted(fh.id, "erase_request_reply")
                  scrubLegacyFactRecord(db, cr.fact_id, replayEntities)
                  replayErasedFacts.add(cr.fact_id)
                }
              }
            }
            if (nextU < Number.MAX_SAFE_INTEGER) {
              db.query("DELETE FROM erase_pending_requests WHERE session_id = ? AND request_seq = ?").run(pr.session_id, pr.request_seq)
            }
          }
        })
      }
    }

    // B4: Drain any pending persisted tainted-atom enforcement obligations from interrupted runs immediately
    if (db.query("SELECT 1 FROM erase_tainted_queue LIMIT 1").get()) {
      runBatch(() => {})
    }
    const dirtyWatermarks = db.query("SELECT COALESCE(MAX(seq), 0) AS m FROM erase_legacy_dirty").get()?.m ?? 0
    let processedDirtyUpTo = 0

    const isErasedAtomOrLegacy = (atomId, legacyKeys = []) => {
      if (atomId && atomStore.isTombstoned(atomId)) return true
      if (atomId && atomStore.getAtomMeta(atomId)?.status === ATOM_STATUS.ERASED) return true
      return legacyKeys.some((k) => !!atomStore.resolveLegacyTombstone(k))
    }

    const unitOrRootIds = (turnId) => {
      const head = atomStore.currentHead(turnId)
      if (!head || head.status !== ATOM_STATUS.ACTIVE || atomStore.isTombstoned(head.id)) return []
      const units = db.query("SELECT id FROM erase_atoms WHERE parent_id = ? AND status = 'active'").all(head.id).map((r) => r.id)
      return units.length ? units : [head.id]
    }

    const queueCoreIfResurrected = (sessionId, seq, currentText = null) => {
      if (!hasTable(db, "core_withdrawals") || !sessionId || !Number.isInteger(seq)) return false
      if (currentText !== null) {
        const curSha = sha256(currentText)
        const delivered = db
          .query("SELECT planned, resolved FROM core_withdrawals WHERE session_id = ? AND seq = ? AND scope = 'turn' AND kind = 'erase' AND (sent_at IS NOT NULL OR resolved IS NOT NULL) ORDER BY n DESC LIMIT 1")
          .get(sessionId, seq)
        if (delivered?.resolved === "keep") return false
        if (delivered?.planned) {
          try {
            const p = JSON.parse(delivered.planned)
            const expectedTextSha = p?.targets?.[`${sessionId} ${seq}`]?.text
            if (expectedTextSha && expectedTextSha === curSha) return false
          } catch {}
        }
      }
      const origAsked = db.query("SELECT asked_at FROM erase_tombstones WHERE atom_id = ? LIMIT 1").get(turnAtomId(sessionId, seq))?.asked_at ?? now
      const planned =
        lookupWholeTurnPlan(db, sessionId, seq) ??
        (currentText !== null
          ? JSON.stringify({ targets: { [`${sessionId} ${seq}`]: { spans: "whole", text: sha256(currentText) } } })
          : null)
      const queued = enqueueCoreWithdrawals(
        db,
        storeObj,
        [{ session_id: sessionId, seq, scope: "turn", part: null, digest: null, planned }],
        { opId: "import_tombstone", askedAt: origAsked, now, coreDb: core },
      )
      return queued.coreWithdrawalsQueued > 0
    }

    const supersedeCoreMessage = (head, m, text) => {
      const sup = atomStore.supersedeAtom({ atomId: head.id, newContent: text, at: now })
      if (!sup.blockedByTombstone) {
        registerCoreMessageLocation(sup.newAtomId, m.session_id, m.seq, m.id, text)
        const newUnits = db.query("SELECT id, unit_index FROM erase_atoms WHERE parent_id = ? ORDER BY unit_index ASC").all(sup.newAtomId)
        registerCoreUnitLocations(m.session_id, m.seq, m.id, newUnits, text)
        imported.reconciled++
      }
    }

    const importOrReconcileCoreMsg = (m) => {
      const id = turnAtomId(m.session_id, m.seq)
      if (db.query("SELECT 1 FROM erase_excluded_turns WHERE session_id = ? AND seq = ? LIMIT 1").get(m.session_id, m.seq)) {
        return
      }
      const text = extractCoreText(m.data)
      if (isErasedAtomOrLegacy(id, [`turn:${m.session_id}:${m.seq}`, `msg:${m.id}`])) {
        if (queueCoreIfResurrected(m.session_id, m.seq, text)) imported.scrubbedResurrected++
        return
      }
      const head = atomStore.currentHead(id)
      if (!head) {
        ensureTurnAtom(m.session_id, m.seq, { role: m.type, content: text, createdAt: m.time_created ?? now, coreMessageId: m.id })
        atomStore.registerLegacyKey(`msg:${m.id}`, id, "session_message", now)
        imported.turns++
      } else if (head.status === ATOM_STATUS.ACTIVE && head.canonical_hash !== atomContentHash(text)) {
        supersedeCoreMessage(head, m, text)
      } else if (head.status === ATOM_STATUS.ACTIVE) {
        // R10 & B10: Refresh raw delivery locations when Core swaps equivalent encodings (NFC <-> NFD), keyed by durable unit_index
        const locRow = db.query("SELECT location_json FROM erase_core_locations WHERE atom_id = ?").get(head.id)
        let savedWholeSha = null
        try { savedWholeSha = locRow ? JSON.parse(locRow.location_json).whole_sha256 : null } catch {}
        if (savedWholeSha !== sha256(text)) {
          registerCoreMessageLocation(head.id, m.session_id, m.seq, m.id, text)
          const unitRows = db.query("SELECT id, unit_index FROM erase_atoms WHERE parent_id = ? AND status = 'active' ORDER BY unit_index ASC").all(head.id)
          registerCoreUnitLocations(m.session_id, m.seq, m.id, unitRows, text)
          imported.reconciled++
        }
      }
    }

    const reconcileContentAndSources = (atomId, legacyTable, legacyKey, newContent, newSourceIds, at, edgeKind = EDGE_KIND.DERIVED_FROM) => {
      let head = legacyTable === "facts" ? currentOwnFactHead(atomStore, db, atomId, legacyKey) : atomStore.currentHead(atomId)
      if (!head || head.status !== ATOM_STATUS.ACTIVE) return null
      if (head.canonical_hash !== atomContentHash(newContent)) {
        const sup = atomStore.supersedeAtom({
          atomId: head.id,
          newContent,
          ...(edgeKind === EDGE_KIND.SUPPORTED_BY ? { replaceSupports: newSourceIds } : { replaceDerivedFrom: newSourceIds }),
          at,
        })
        if (!sup.blockedByTombstone) {
          head = atomStore.getAtomMeta(sup.newAtomId)
          atomStore.registerProjection(head.id, legacyTable, String(legacyKey))
          atomStore.registerLegacyKey(`${legacyTable === "thread_events" ? "thread_event" : legacyTable === "episodes" ? "ep" : legacyTable === "reflections" ? "reflection" : legacyTable}:${legacyKey}`, head.id, legacyTable, at)
          atomStore.registerLegacyKey(String(legacyKey), head.id, legacyTable, at)
          imported.reconciled++
        }
      }
      atomStore.reconcileEdges(head.id, edgeKind, newSourceIds, at)
      return head.id
    }

    // 1. Import & reconcile Core messages (resumable rowid cursor)
    let coreCur = startCursor("core_messages")
    if (core && hasTable(core, "session_message") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const msgs = core.query("SELECT rowid AS _rid, id, session_id, seq, type, time_created, data FROM session_message WHERE rowid > ? ORDER BY rowid ASC LIMIT ?").all(coreCur, lim)
        if (msgs.length === 0) break
        coreCur = msgs.at(-1)._rid
        processed += msgs.length
        runBatch(() => {
          for (const m of msgs) importOrReconcileCoreMsg(m)
          saveCursor("core_messages", coreCur)
        })
      }

      let forkCur = startCursor("core_forks")
      if (hasTable(core, "session_v2") && core.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'fork_session_id'").get() && budgetLeft() > 0) {
        for (;;) {
          const lim = takeLimit()
          if (lim <= 0) break
          const forkedSessions = core.query("SELECT rowid AS _rid, id, fork_session_id FROM session_v2 WHERE fork_session_id IS NOT NULL AND rowid > ? ORDER BY rowid ASC LIMIT ?").all(forkCur, lim)
          if (forkedSessions.length === 0) break
          forkCur = forkedSessions.at(-1)._rid
          processed += forkedSessions.length
          runBatch(() => {
            for (const fs of forkedSessions) {
              forEachPaged(core.query("SELECT rowid AS _cursor, id, seq FROM session_message WHERE session_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
                [fs.id],
                (cm) => {
                  if (!cm.id.endsWith(`_${cm.seq}`)) return
                  const childHead = atomStore.currentHead(turnAtomId(fs.id, cm.seq))
                  const parentHead = atomStore.currentHead(turnAtomId(fs.fork_session_id, cm.seq))
                  if (childHead && parentHead && atomStore.isLiveAtom(childHead.id) && atomStore.isLiveAtom(parentHead.id)) {
                    atomStore.addProvenance(childHead.id, parentHead.id, EDGE_KIND.FORK_COPY, now)
                    alignForkUnits(atomStore, db, childHead.id, parentHead.id, now)
                    imported.forks++
                  }
                },
              )
            }
            saveCursor("core_forks", forkCur)
          })
        }
      }
    }

    // Shared state & sync helpers reused by both paged cursors and dirty-trigger replay/update queue
    const touchedThreads = new Set()
    const hasFacts = hasTable(db, "facts")
    const factCols = hasFacts ? tableCols(db, "facts") : new Set()
    const hasEv = hasTable(db, "evidence")
    const hasCoreHolds = hasTable(db, "core_holds")
    const hasFactEnt = hasTable(db, "fact_entities")
    const hasEnt = hasTable(db, "entities")
    const hasRefSources = hasTable(db, "reflection_sources")
    const qTurnUnits = db.query("SELECT id, canonical_hash FROM erase_atoms WHERE parent_id = ? AND status = 'active'")
    const qErasedUnit = db.query("SELECT 1 FROM erase_atoms WHERE parent_id = ? AND status = 'erased' AND canonical_hash = ? LIMIT 1")
    const qInsLegacyTomb = db.query("INSERT OR REPLACE INTO erase_legacy_tombstones(legacy_key, atom_id, legacy_table, erased_at) VALUES (?, ?, ?, ?)")

    const resolveEvidenceAtom = (sessionId, seq, quote, role, at) => {
      const rawTid = turnAtomId(sessionId, seq)
      if (isErasedAtomOrLegacy(rawTid, [`turn:${sessionId}:${seq}`])) {
        return { liveId: null, erasedReferenced: true }
      }
      const tid = ensureTurnAtom(sessionId, seq, { role: role ?? "user", content: quote, createdAt: at })
      const head = atomStore.currentHead(tid)
      if (!head || !atomStore.isLiveAtom(head.id)) {
        return { liveId: null, erasedReferenced: true }
      }
      if (quote) {
        const qHash = atomContentHash(quote)
        const activeUnits = qTurnUnits.all(head.id)
        const exactUnit = activeUnits.find((u) => u.canonical_hash === qHash)
        if (exactUnit) return { liveId: exactUnit.id, erasedReferenced: false }
        if (atomStore.hasErasedChildren(head.id) || qErasedUnit.get(head.id, qHash)) {
          return { liveId: null, erasedReferenced: true }
        }
      } else if (atomStore.hasErasedChildren(head.id)) {
        const activeUnits = qTurnUnits.all(head.id)
        if (activeUnits.length === 0) return { liveId: null, erasedReferenced: true }
      }
      return { liveId: head.id, erasedReferenced: false }
    }

    const syncChunkRow = (c) => {
      const atomId = `chunk_${c.id}`
      const turnId = turnAtomId(c.session_id, c.seq)
      if (isErasedAtomOrLegacy(atomId, [`chunk:${c.id}`]) || isErasedAtomOrLegacy(turnId, [`turn:${c.session_id}:${c.seq}`])) {
        scrubLegacyChunk(db, c.id)
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        imported.scrubbedResurrected++
        return
      }
      const srcId = ensureTurnAtom(c.session_id, c.seq, { role: c.role, content: c.text, createdAt: c.at ?? now })
      // A late chunk may still quote erased siblings. Only exact surviving units prove coverage.
      const source = atomStore.currentHead(srcId)
      const srcUnits = source && (atomStore.hasErasedChildren(source.id) || atomStore.hasErasedChildren(srcId))
        ? qTurnUnits.all(source.id).filter((unit) => unit.canonical_hash === atomContentHash(c.text)).map((unit) => unit.id)
        : unitOrRootIds(srcId)
      if (srcUnits.length === 0) {
        scrubLegacyChunk(db, c.id)
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        imported.scrubbedResurrected++
        return
      }
      const head = atomStore.currentHead(atomId)
      if (!head) {
        atomStore.ingestDerived({
          id: atomId,
          kind: "chunk",
          sessionId: c.session_id,
          seq: c.seq,
          role: c.role,
          content: c.text,
          sourceAtomIds: srcUnits,
          createdAt: c.at ?? now,
        })
        atomStore.registerProjection(atomId, "chunks", String(c.id))
        atomStore.registerLegacyKey(`chunk:${c.id}`, atomId, "chunks", now)
        imported.chunks++
      } else {
        reconcileContentAndSources(atomId, "chunks", String(c.id), c.text, srcUnits, now)
      }
    }

    const syncFactRow = (f) => {
      if (f.status === "erased") return
      const atomId = `fact_${f.id}`
      const activeOwner = db
        .query("SELECT 1 FROM erase_projections p JOIN erase_atoms a ON a.id = p.atom_id WHERE p.target_table = 'facts' AND p.target_key = ? AND a.status = 'active' LIMIT 1")
        .get(f.id)
      const slotId = factSlotIdentity(storeObj, f)
      const idTombRow =
        !activeOwner && slotId
          ? db.query("SELECT atom_id, erased_at FROM erase_identity_tombstones WHERE slot_key = ? AND identity_hash = ? LIMIT 1").get(slotId.slotKey, slotId.identityHash)
          : null
      const supTargetErased =
        factCols.has("superseded_by") &&
        !!f.superseded_by &&
        isErasedAtomOrLegacy(`fact_${f.superseded_by}`, [`fact:${f.superseded_by}`, f.superseded_by])
      const idTombstoned =
        !activeOwner &&
        (!!atomStore.resolveLegacyTombstone(`fact:${f.id}`) ||
          !!atomStore.resolveLegacyTombstone(f.id) ||
          (atomStore.isTombstoned(atomId) && !atomStore.currentHead(atomId)?.status?.startsWith?.("active")))

      // Evaluate evidence BEFORE identity-tombstone check so post-erasure user restatements (E21) survive cleanly
      const supportIds = new Set()
      let erasedReferenced = false
      const staleEvidenceRows = []
      let hasFreshEvidenceOnly = true
      let evidenceCount = 0
      const checkTimeFresh = (evAt, sess, seq) => {
        if (!idTombRow) return
        let ts = Number.isFinite(evAt) ? evAt : null
        if (ts == null && core && hasTable(core, "session_message") && sess && seq != null) {
          ts = core.query("SELECT time_created FROM session_message WHERE session_id = ? AND seq = ?").get(sess, seq)?.time_created ?? null
        }
        if (ts == null || ts <= idTombRow.erased_at) hasFreshEvidenceOnly = false
      }

      if (hasEv) {
        forEachPaged(eraseMaintenance.evidencePage(db),
          [f.id],
          (e) => {
            if (e.session_id && e.seq != null) {
              evidenceCount++
              checkTimeFresh(e.at, e.session_id, e.seq)
              const res = resolveEvidenceAtom(e.session_id, e.seq, e.quote ?? f.text, e.role, e.at ?? f.recorded_at ?? now)
              if (res.liveId) supportIds.add(res.liveId)
              if (res.erasedReferenced) {
                erasedReferenced = true
                staleEvidenceRows.push([f.id, e.session_id, e.seq])
              }
            }
          },
        )
      }
      if (hasCoreHolds) {
        forEachPaged(eraseMaintenance.holdPage(db),
          [f.id],
          (h) => {
            try {
              for (const e of JSON.parse(h.evidence ?? "[]")) {
                const sess = e.session_id ?? h.session_id
                if (sess && e.seq != null) {
                  evidenceCount++
                  checkTimeFresh(e.at, sess, e.seq)
                  const res = resolveEvidenceAtom(sess, e.seq, e.quote ?? f.text, e.role, e.at ?? now)
                  if (res.liveId) supportIds.add(res.liveId)
                  if (res.erasedReferenced) erasedReferenced = true
                }
              }
            } catch {}
          },
        )
      }

      const isFreshUserRestatement =
        !!idTombRow &&
        !idTombstoned &&
        !erasedReferenced &&
        !supTargetErased &&
        evidenceCount > 0 &&
        supportIds.size > 0 &&
        hasFreshEvidenceOnly &&
        Number.isFinite(f.recorded_at) &&
        f.recorded_at > idTombRow.erased_at

      const isFactTombstoned = (!!idTombRow && !isFreshUserRestatement) || supTargetErased || idTombstoned
      if (isFactTombstoned) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) {
          markTainted(existingHead.id, supTargetErased ? "superseded_by_erased" : "tombstoned_fact")
        }
        if (slotId) {
          db.query("INSERT OR IGNORE INTO erase_identity_tombstones(slot_key, identity_hash, atom_id, erased_at) VALUES (?, ?, ?, ?)").run(
            slotId.slotKey,
            slotId.identityHash,
            existingHead?.id ?? atomId,
            now,
          )
        }
        qInsLegacyTomb.run(`fact:${f.id}`, existingHead?.id ?? atomId, "facts", now)
        qInsLegacyTomb.run(f.id, existingHead?.id ?? atomId, "facts", now)
        scrubLegacyFactRecord(db, f.id, replayEntities)
        replayErasedFacts.add(f.id)
        imported.scrubbedResurrected++
        return
      }

      if (erasedReferenced) {
        for (const [fid, sid, seq] of staleEvidenceRows) {
          db.query("DELETE FROM evidence WHERE fact_id = ? AND session_id = ? AND seq = ?").run(fid, sid, seq)
        }
        if (supportIds.size === 0) {
          const existingHead = atomStore.currentHead(atomId)
          if (existingHead && atomStore.isLiveAtom(existingHead.id)) {
            markTainted(existingHead.id, "erased_source")
          }
          if (slotId) {
            db.query("INSERT OR IGNORE INTO erase_identity_tombstones(slot_key, identity_hash, atom_id, erased_at) VALUES (?, ?, ?, ?)").run(
              slotId.slotKey,
              slotId.identityHash,
              existingHead?.id ?? atomId,
              now,
            )
          }
          scrubLegacyFactRecord(db, f.id, replayEntities)
          replayErasedFacts.add(f.id)
          qInsLegacyTomb.run(`fact:${f.id}`, existingHead?.id ?? atomId, "facts", now)
          qInsLegacyTomb.run(f.id, existingHead?.id ?? atomId, "facts", now)
          imported.scrubbedResurrected++
          return
        }
      }

      const linkedEntities = []
      if (hasFactEnt) {
        if (hasEnt) {
          for (const er of eraseMaintenance.entityDetails(db).all(f.id)) {
            linkedEntities.push({ id: er.entity_id, name: er.name ?? null })
          }
        } else {
          for (const er of eraseMaintenance.orderedEntities(db).all(f.id)) {
            linkedEntities.push({ id: er.entity_id, name: null })
          }
        }
      }
      const payloadObj = {
        kind: f.kind ?? null,
        section: f.section ?? null,
        scope: factCols.has("scope") ? (f.scope ?? null) : null,
        text: f.text,
        detail: f.detail ?? null,
        condition: f.condition ?? null,
        slot: f.slot ?? null,
        entitiesCol: factCols.has("entities") ? (f.entities ?? null) : null,
        entities: linkedEntities,
      }
      const head = currentOwnFactHead(atomStore, db, atomStore.resolveLegacyKey(`fact:${f.id}`) ?? atomStore.resolveLegacyKey(f.id) ?? atomId, f.id)
      if (!head) {
        atomStore.ingestDerived({
          id: atomId,
          kind: "legacy_fact",
          sessionId: null,
          seq: null,
          role: "user",
          content: payloadObj,
          supportAtomIds: [...supportIds],
          createdAt: f.recorded_at ?? now,
        })
        atomStore.registerProjection(atomId, "facts", f.id)
        atomStore.registerLegacyKey(`fact:${f.id}`, atomId, "facts", now)
        atomStore.registerLegacyKey(f.id, atomId, "facts", now)
        imported.facts++
      } else if (head.status === ATOM_STATUS.ACTIVE) {
        reconcileContentAndSources(atomId, "facts", f.id, payloadObj, [...supportIds], now, EDGE_KIND.SUPPORTED_BY)
      }
      // B12: Link same-slot identical copies & immediate superseded_by targets
      const curHead = currentOwnFactHead(atomStore, db, atomStore.resolveLegacyKey(`fact:${f.id}`) ?? atomStore.resolveLegacyKey(f.id) ?? atomId, f.id)
      if (curHead && atomStore.isLiveAtom(curHead.id)) {
        if (slotId) {
          for (const sib of eraseMaintenance.otherSlotFacts(db).all(f.slot, f.id)) {
            const sibId = factSlotIdentity(storeObj, sib)
            if (!sibId || sibId.slotKey !== slotId.slotKey || sibId.identityHash !== slotId.identityHash) continue
            const sibKey = atomStore.resolveLegacyKey(`fact:${sib.id}`) ?? atomStore.resolveLegacyKey(sib.id)
            const sibHead = sibKey ? atomStore.currentHead(sibKey) : null
            if (sibHead && atomStore.isLiveAtom(sibHead.id) && sibHead.id !== curHead.id) {
              atomStore.addProvenance(curHead.id, sibHead.id, EDGE_KIND.FORK_COPY, now)
              atomStore.addProvenance(sibHead.id, curHead.id, EDGE_KIND.FORK_COPY, now)
            }
          }
        }
        if (factCols.has("superseded_by") && f.superseded_by) {
          const newKey = atomStore.resolveLegacyKey(`fact:${f.superseded_by}`) ?? atomStore.resolveLegacyKey(f.superseded_by)
          const newHead = newKey ? atomStore.currentHead(newKey) : null
          if (newHead && newHead.id !== curHead.id && !atomStore.isTombstoned(newHead.id)) {
            db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, ?, ?)").run(
              newHead.id,
              curHead.id,
              EDGE_KIND.SUPERSEDES,
              now,
            )
            if (curHead.status === ATOM_STATUS.ACTIVE) {
              db.query("UPDATE erase_atoms SET status = ?, superseded_by = ? WHERE id = ? AND status = 'active'").run(
                ATOM_STATUS.SUPERSEDED,
                newHead.id,
                curHead.id,
              )
            }
          }
        }
      }
    }

    const syncEpisodeRow = (ep) => {
      const atomId = `ep_${ep.session_id}`
      const hasErasedInSess = !!db.query("SELECT 1 FROM erase_atoms WHERE session_id = ? AND status = 'erased' LIMIT 1").get(ep.session_id)
      if (isErasedAtomOrLegacy(atomId, [`ep:${ep.session_id}`]) || hasErasedInSess) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyEpisode(db, ep.session_id)
        imported.scrubbedResurrected++
        return
      }
      const turnIds = []
      forEachPaged(db.query("SELECT rowid AS _cursor, id FROM erase_atoms WHERE session_id = ? AND kind = 'message' AND status = 'active' AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
        [ep.session_id],
        (r) => {
          for (const u of unitOrRootIds(r.id)) turnIds.push(u)
        },
      )
      const epPayload = { title: ep.title, digest: ep.digest, topics: ep.topics }
      if (!atomStore.currentHead(atomId)) {
        atomStore.ingestDerived({ id: atomId, kind: "summary", sessionId: ep.session_id, content: epPayload, sourceAtomIds: turnIds, createdAt: ep.updated_at ?? now })
        atomStore.registerProjection(atomId, "episodes", ep.session_id)
        atomStore.registerLegacyKey(`ep:${ep.session_id}`, atomId, "episodes", now)
        imported.episodes++
      } else {
        reconcileContentAndSources(atomId, "episodes", ep.session_id, epPayload, turnIds, now)
      }
    }

    const syncAffectRow = (af) => {
      const atomId = `af_${af.id}`
      if (isErasedAtomOrLegacy(atomId, [`af:${af.id}`, af.id])) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyAffect(db, af.id)
        imported.scrubbedResurrected++
        return
      }
      let erasedReferenced = false
      const srcIds = []
      if (af.session_id && af.seq != null) {
        const rawTid = turnAtomId(af.session_id, af.seq)
        if (isErasedAtomOrLegacy(rawTid, [`turn:${af.session_id}:${af.seq}`])) {
          erasedReferenced = true
        } else {
          const tid = ensureTurnAtom(af.session_id, af.seq, { content: af.evidence_quote ?? af.emotion, createdAt: af.recorded_at ?? now })
          const u = unitOrRootIds(tid)
          if (u.length === 0) erasedReferenced = true
          else srcIds.push(...u)
        }
      }
      if (af.source_message_id && atomStore.resolveLegacyTombstone(`msg:${af.source_message_id}`)) {
        erasedReferenced = true
      }
      if (af.fact_id) {
        if (isErasedAtomOrLegacy(`fact_${af.fact_id}`, [`fact:${af.fact_id}`, af.fact_id])) {
          erasedReferenced = true
        } else {
          const fid = atomStore.resolveLegacyKey(af.fact_id) ?? atomStore.resolveLegacyKey(`fact:${af.fact_id}`)
          const fh = fid ? atomStore.currentHead(fid) : null
          if (fh && atomStore.isLiveAtom(fh.id)) srcIds.push(fh.id)
          else if (fh?.status === ATOM_STATUS.ERASED) erasedReferenced = true
        }
      }
      if (erasedReferenced) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyAffect(db, af.id)
        qInsLegacyTomb.run(`af:${af.id}`, existingHead?.id ?? atomId, "affect", now)
        imported.scrubbedResurrected++
        return
      }
      const afPayload = { emotion: af.emotion, cause: af.cause, context: af.context, evidence_quote: af.evidence_quote }
      if (!atomStore.currentHead(atomId)) {
        atomStore.ingestDerived({ id: atomId, kind: "affect", sessionId: af.session_id, seq: af.seq, content: afPayload, sourceAtomIds: srcIds, createdAt: af.recorded_at ?? now })
        atomStore.registerProjection(atomId, "affect", af.id)
        atomStore.registerLegacyKey(`af:${af.id}`, atomId, "affect", now)
        atomStore.registerLegacyKey(af.id, atomId, "affect", now)
        imported.affect++
      } else {
        reconcileContentAndSources(atomId, "affect", af.id, afPayload, srcIds, now)
      }
    }

    const syncThreadEventRow = (te) => {
      const atomId = `te_${te.id}`
      if (isErasedAtomOrLegacy(atomId, [`thread_event:${te.id}`, te.id])) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyThreadEvent(db, te.id, touchedThreads)
        imported.scrubbedResurrected++
        return
      }
      let erasedReferenced = false
      const srcIds = []
      if (te.session_id && te.seq != null) {
        const rawTid = turnAtomId(te.session_id, te.seq)
        if (isErasedAtomOrLegacy(rawTid, [`turn:${te.session_id}:${te.seq}`])) {
          erasedReferenced = true
        } else {
          const tid = ensureTurnAtom(te.session_id, te.seq, { content: te.evidence_quote ?? te.summary, createdAt: te.recorded_at ?? now })
          const u = unitOrRootIds(tid)
          if (u.length === 0) erasedReferenced = true
          else srcIds.push(...u)
        }
      }
      if (te.fact_id) {
        if (isErasedAtomOrLegacy(`fact_${te.fact_id}`, [`fact:${te.fact_id}`, te.fact_id])) {
          erasedReferenced = true
        } else {
          const fid = atomStore.resolveLegacyKey(te.fact_id) ?? atomStore.resolveLegacyKey(`fact:${te.fact_id}`)
          const fh = fid ? atomStore.currentHead(fid) : null
          if (fh && atomStore.isLiveAtom(fh.id)) srcIds.push(fh.id)
          else if (fh?.status === ATOM_STATUS.ERASED) erasedReferenced = true
        }
      }
      if (erasedReferenced) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyThreadEvent(db, te.id, touchedThreads)
        qInsLegacyTomb.run(`thread_event:${te.id}`, existingHead?.id ?? atomId, "thread_events", now)
        imported.scrubbedResurrected++
        return
      }
      const tePayload = { summary: te.summary, state: te.state, evidence_quote: te.evidence_quote }
      if (!atomStore.currentHead(atomId)) {
        atomStore.ingestDerived({ id: atomId, kind: "thread_event", sessionId: te.session_id, seq: te.seq, content: tePayload, sourceAtomIds: srcIds, createdAt: te.recorded_at ?? now })
        atomStore.registerProjection(atomId, "thread_events", te.id)
        atomStore.registerLegacyKey(`thread_event:${te.id}`, atomId, "thread_events", now)
        atomStore.registerLegacyKey(te.id, atomId, "thread_events", now)
        imported.threadEvents++
      } else {
        reconcileContentAndSources(atomId, "thread_events", te.id, tePayload, srcIds, now)
      }
    }

    const syncThreadRow = (th) => {
      const mappedKey = atomStore.resolveLegacyKey(`thread:${th.thread_id}`) ?? atomStore.resolveLegacyKey(th.thread_id)
      const atomId = mappedKey ?? `thread_${th.thread_id}`
      if (!mappedKey && (atomStore.isTombstoned(atomId) || atomStore.resolveLegacyTombstone(`thread:${th.thread_id}`))) return
      const evIds = []
      if (hasTable(db, "thread_events")) {
        forEachPaged(eraseMaintenance.eventPage(db),
          [th.thread_id],
          (r) => {
            const eh = atomStore.currentHead(`te_${r.id}`)
            if (eh && atomStore.isLiveAtom(eh.id)) evIds.push(eh.id)
          },
        )
      }
      const thPayload = { topic: th.topic, summary: th.current_summary, state: th.current_state }
      if (!atomStore.currentHead(atomId)) {
        atomStore.ingestDerived({ id: atomId, kind: "thread", content: thPayload, sourceAtomIds: evIds, createdAt: th.recorded_at ?? now })
        atomStore.registerProjection(atomId, "threads", th.thread_id)
        atomStore.registerLegacyKey(`thread:${th.thread_id}`, atomId, "threads", now)
        atomStore.registerLegacyKey(th.thread_id, atomId, "threads", now)
        imported.threads++
      } else {
        reconcileContentAndSources(atomId, "threads", th.thread_id, thPayload, evIds, now)
      }
    }

    const syncReflectionRow = (rf) => {
      const atomId = `rf_${rf.id}`
      if (isErasedAtomOrLegacy(atomId, [`reflection:${rf.id}`])) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyReflection(db, rf.id)
        imported.scrubbedResurrected++
        return
      }
      let erasedReferenced = false
      const srcIds = new Set()
      const collectSessionTurns = (sessId) => {
        if (db.query("SELECT 1 FROM erase_atoms WHERE session_id = ? AND status = 'erased' LIMIT 1").get(sessId)) {
          erasedReferenced = true
          return
        }
        forEachPaged(db.query("SELECT rowid AS _cursor, id FROM erase_atoms WHERE session_id = ? AND kind = 'message' AND status = 'active' AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
          [sessId],
          (r) => {
            for (const u of unitOrRootIds(r.id)) srcIds.add(u)
          },
        )
      }
      try {
        for (const s of JSON.parse(rf.source_sessions ?? "[]")) collectSessionTurns(s)
      } catch {}
      try {
        for (const did of JSON.parse(rf.derived_from ?? "[]")) {
          const sid = String(did)
          if (isErasedAtomOrLegacy(null, [sid, `fact:${sid}`, `thread:${sid}`])) {
            erasedReferenced = true
          } else {
            const mapped = atomStore.resolveLegacyKey(sid) ?? atomStore.resolveLegacyKey(`fact:${sid}`) ?? atomStore.resolveLegacyKey(`thread:${sid}`)
            const mh = mapped ? atomStore.currentHead(mapped) : null
            if (mh && atomStore.isLiveAtom(mh.id)) srcIds.add(mh.id)
          }
        }
      } catch {}
      if (hasRefSources) {
        forEachPaged(eraseMaintenance.reflectionSourcePage(db),
          [rf.id],
          (rs) => {
            if (rs.source_kind === "session") {
              collectSessionTurns(rs.source_id)
            } else if (isErasedAtomOrLegacy(null, [rs.source_id, `${rs.source_kind}:${rs.source_id}`])) {
              erasedReferenced = true
            } else {
              const mapped = atomStore.resolveLegacyKey(rs.source_id) ?? atomStore.resolveLegacyKey(`${rs.source_kind}:${rs.source_id}`)
              const mh = mapped ? atomStore.currentHead(mapped) : null
              if (mh && atomStore.isLiveAtom(mh.id)) srcIds.add(mh.id)
            }
          },
        )
      }
      if (erasedReferenced) {
        const existingHead = atomStore.currentHead(atomId)
        if (existingHead && atomStore.isLiveAtom(existingHead.id)) taintedAtomsToErase.add(existingHead.id)
        scrubLegacyReflection(db, rf.id)
        qInsLegacyTomb.run(`reflection:${rf.id}`, existingHead?.id ?? atomId, "reflections", now)
        imported.scrubbedResurrected++
        return
      }
      const rfPayload = { title: rf.title, summary: rf.summary }
      if (!atomStore.currentHead(atomId)) {
        atomStore.ingestDerived({ id: atomId, kind: "reflection", content: rfPayload, sourceAtomIds: [...srcIds], createdAt: rf.generated_at ?? now })
        atomStore.registerProjection(atomId, "reflections", rf.id)
        atomStore.registerLegacyKey(`reflection:${rf.id}`, atomId, "reflections", now)
        imported.reflections++
      } else {
        reconcileContentAndSources(atomId, "reflections", rf.id, rfPayload, [...srcIds], now)
      }
    }

    const qMsgById = core && hasTable(core, "session_message") ? core.query("SELECT session_id, seq FROM session_message WHERE id = ?") : null
    const qFirstAsstAfter = core && hasTable(core, "session_message") ? core.query("SELECT seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'assistant' ORDER BY seq ASC LIMIT 1") : null
    const qPrevUser = core && hasTable(core, "session_message") ? core.query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND seq < ? AND type = 'user'") : null
    const qNextUser = core && hasTable(core, "session_message") ? core.query("SELECT MIN(seq) AS seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'user'") : null
    const qAsstSpan = core && hasTable(core, "session_message") ? core.query("SELECT id, session_id, seq, type, time_created, data FROM session_message WHERE session_id = ? AND seq > ? AND seq < ? AND type = 'assistant' ORDER BY seq ASC") : null

    const syncRecallRow = (rc) => {
      const recallN = rc._rid ?? rc.n
      if (!core || !qMsgById || !rc.delivered || !rc.picked) return
      let pickedIds = []
      try {
        const arr = JSON.parse(rc.picked ?? "[]")
        if (Array.isArray(arr)) pickedIds = arr.map(String)
      } catch {}
      if (pickedIds.length === 0) return

      const qUpsertPending = db.query(`
        INSERT OR REPLACE INTO erase_pending_recalls(recall_n, session_id, trigger_seq, last_reply_seq, updated_at)
        VALUES (?, ?, ?, ?, ?)
      `)
      const qClearPending = db.query("DELETE FROM erase_pending_recalls WHERE recall_n = ?")

      let trigger = rc.message_id ? qMsgById.get(rc.message_id) : null
      if (!trigger && rc.session_id) {
        trigger = core.query("SELECT session_id, seq FROM session_message WHERE session_id = ? AND type = 'user' AND time_created <= ? ORDER BY seq DESC LIMIT 1").get(rc.session_id, rc.at)
      }
      if (!trigger) {
        if (recallN != null) qUpsertPending.run(recallN, rc.session_id ?? null, null, null, now)
        return
      }

      const firstReply = qFirstAsstAfter.get(trigger.session_id, trigger.seq)
      if (!firstReply) {
        if (recallN != null) qUpsertPending.run(recallN, trigger.session_id, trigger.seq, null, now)
        return
      }
      const prevUserSeq = qPrevUser.get(trigger.session_id, firstReply.seq)?.seq ?? -1
      const nextUserSeq = qNextUser.get(trigger.session_id, firstReply.seq)?.seq ?? Number.MAX_SAFE_INTEGER
      const replyMsgs = qAsstSpan.all(trigger.session_id, prevUserSeq, nextUserSeq)

      let referencesErasedFact = false
      const liveFactHeads = []
      for (const fid of pickedIds) {
        if (isErasedAtomOrLegacy(`fact_${fid}`, [`fact:${fid}`, fid])) {
          referencesErasedFact = true
        } else {
          const mapped = atomStore.resolveLegacyKey(`fact:${fid}`) ?? atomStore.resolveLegacyKey(fid)
          const fh = mapped ? atomStore.currentHead(mapped) : null
          if (fh && atomStore.isLiveAtom(fh.id)) liveFactHeads.push(fh.id)
          else if (fh?.status === ATOM_STATUS.ERASED) referencesErasedFact = true
        }
      }

      let allRepliesReconciled = true
      for (const rm of replyMsgs) {
        const replyTid = turnAtomId(rm.session_id, rm.seq)
        const replyHead = atomStore.currentHead(replyTid)
        if (referencesErasedFact) {
          // R8: Scrub BOTH atom reply + descendants AND legacy chunks + planned/staged Core withdrawal!
          if (replyHead && atomStore.isLiveAtom(replyHead.id)) {
            markTainted(replyHead.id, "recall_erased_fact")
          } else {
            db.query("INSERT OR IGNORE INTO erase_tombstones(atom_id, op_id, actor, asked_at, erased_at, content_digest) VALUES (?, 'recall_erased_fact', 'import', ?, ?, NULL)").run(replyTid, rc.at ?? now, now)
            qInsLegacyTomb.run(`turn:${rm.session_id}:${rm.seq}`, replyTid, "session_turns", now)
            queueCoreIfResurrected(rm.session_id, rm.seq, extractCoreText(rm.data))
          }
          if (hasTable(db, "chunks")) {
            for (const ch of eraseMaintenance.turnChunks(db).all(rm.session_id, rm.seq)) {
              scrubLegacyChunk(db, ch.id)
              const chHead = atomStore.currentHead(`chunk_${ch.id}`)
              if (chHead && atomStore.isLiveAtom(chHead.id)) markTainted(chHead.id, "recall_erased_fact")
            }
          }
          imported.scrubbedResurrected++
          continue
        }
        if (!replyHead || !atomStore.isLiveAtom(replyHead.id)) {
          if (!isErasedAtomOrLegacy(replyTid, [`turn:${rm.session_id}:${rm.seq}`]) && !db.query("SELECT 1 FROM erase_excluded_turns WHERE session_id = ? AND seq = ? LIMIT 1").get(rm.session_id, rm.seq)) {
            allRepliesReconciled = false
          }
          continue
        }
        for (const fhId of liveFactHeads) {
          atomStore.addProvenance(replyHead.id, fhId, EDGE_KIND.DERIVED_FROM, now)
        }
      }

      if (recallN != null) {
        const lastReplySeq = replyMsgs.length ? replyMsgs.at(-1).seq : firstReply.seq
        if (nextUserSeq === Number.MAX_SAFE_INTEGER || (!referencesErasedFact && !allRepliesReconciled)) {
          // C12: Keep pending while turn is open OR any reply atom in the span has not migrated yet!
          qUpsertPending.run(recallN, trigger.session_id, trigger.seq, lastReplySeq, now)
        } else {
          qClearPending.run(recallN)
        }
      }
      imported.recalls++
    }

    // 1.5 Drain dirty trigger log (`erase_legacy_dirty`, R6) before paged new-row sweeps
    if (dirtyWatermarks > 0 && budgetLeft() > 0) {
      let dirtySeq = 0
      const qDirty = db.query("SELECT seq, tbl, row_key FROM erase_legacy_dirty WHERE seq > ? AND seq <= ? ORDER BY seq ASC LIMIT ?")
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const dirtySlice = qDirty.all(dirtySeq, dirtyWatermarks, lim)
        if (dirtySlice.length === 0) break
        dirtySeq = dirtySlice.at(-1).seq
        processedDirtyUpTo = dirtySeq
        const seen = new Set()
        runBatch(() => {
          for (const d of dirtySlice) {
            const dk = `${d.tbl}\0${d.row_key}`
            if (seen.has(dk)) continue
            seen.add(dk)
            if (d.tbl === "facts" && hasFacts) {
              const row = eraseMaintenance.fact(db).get(d.row_key)
              if (row) syncFactRow(row)
              else {
                const existing = atomStore.resolveLegacyKey(`fact:${d.row_key}`) ?? atomStore.resolveLegacyKey(d.row_key)
                const h = existing ? atomStore.currentHead(existing) : null
                if (h && atomStore.isLiveAtom(h.id)) {
                  replayErasedFacts.add(d.row_key)
                  scrubLegacyFactRecord(db, d.row_key, replayEntities)
                }
              }
            } else if (d.tbl === "chunks" && hasTable(db, "chunks")) {
              const row = eraseMaintenance.chunk(db).get(Number(d.row_key))
              if (row) syncChunkRow(row)
            } else if (d.tbl === "episodes" && hasTable(db, "episodes")) {
              const row = eraseMaintenance.episode(db).get(d.row_key)
              if (row) syncEpisodeRow(row)
            } else if (d.tbl === "affect" && hasTable(db, "affect")) {
              const row = eraseMaintenance.affect(db).get(d.row_key)
              if (row) syncAffectRow(row)
            } else if (d.tbl === "thread_events" && hasTable(db, "thread_events")) {
              const row = eraseMaintenance.event(db).get(d.row_key)
              if (row) syncThreadEventRow(row)
            } else if (d.tbl === "threads" && hasTable(db, "threads")) {
              const row = eraseMaintenance.thread(db).get(d.row_key)
              if (row) syncThreadRow(row)
            } else if (d.tbl === "reflections" && hasTable(db, "reflections")) {
              const row = eraseMaintenance.reflection(db).get(d.row_key)
              if (row) syncReflectionRow(row)
            } else if (d.tbl === "recalls" && hasTable(db, "recalls")) {
              const row = db.query("SELECT n AS _rid, session_id, message_id, picked, delivered, at FROM recalls WHERE n = ?").get(Number(d.row_key))
              if (row) syncRecallRow(row)
            }
          }
          processed += seen.size
          db.query("DELETE FROM erase_legacy_dirty WHERE seq <= ?").run(processedDirtyUpTo)
        })
      }
    }

    // 2. Import & reconcile chunks
    let chunkCur = startCursor("chunks")
    if (hasTable(db, "chunks") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.chunksAfter(db).all(chunkCur, lim)
        if (slice.length === 0) break
        chunkCur = slice.at(-1).id
        processed += slice.length
        runBatch(() => {
          for (const c of slice) syncChunkRow(c)
          saveCursor("chunks", chunkCur)
        })
      }
    }

    // 3. Import, reconcile & enforce tombstones on facts + evidence + core_holds (F1, F2, F7, F11, R3, R4, R13)
    let factCur = startCursor("facts")
    if (hasFacts && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.factsAfter(db).all(factCur, lim)
        if (slice.length === 0) break
        factCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const f of slice) syncFactRow(f)
          saveCursor("facts", factCur)
        })
      }
    }

    // R13 & B13: Cursor-paged reconstruction of legacy fact supersession lineage (`facts.superseded_by`) within budget
    let supCur = startCursor("fact_history")
    if (hasFacts && factCols.has("superseded_by") && budgetLeft() > 0) {
      const qSupPage = eraseMaintenance.supersededAfter(db)
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = qSupPage.all(supCur, lim)
        if (slice.length === 0) break
        supCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const row of slice) {
            const oldKey = atomStore.resolveLegacyKey(`fact:${row.id}`) ?? atomStore.resolveLegacyKey(row.id)
            const oldAtom = oldKey ? atomStore.getAtomMeta(oldKey) : null
            if (isErasedAtomOrLegacy(`fact_${row.superseded_by}`, [`fact:${row.superseded_by}`, row.superseded_by])) {
              if (oldAtom && atomStore.isLiveAtom(oldAtom.id)) markTainted(oldAtom.id, "superseded_by_erased")
              const sId = factSlotIdentity(storeObj, row)
              if (sId) {
                db.query("INSERT OR IGNORE INTO erase_identity_tombstones(slot_key, identity_hash, atom_id, erased_at) VALUES (?, ?, ?, ?)").run(
                  sId.slotKey,
                  sId.identityHash,
                  oldAtom?.id ?? `fact_${row.id}`,
                  now,
                )
              }
              qInsLegacyTomb.run(`fact:${row.id}`, oldAtom?.id ?? `fact_${row.id}`, "facts", now)
              qInsLegacyTomb.run(row.id, oldAtom?.id ?? `fact_${row.id}`, "facts", now)
              scrubLegacyFactRecord(db, row.id, replayEntities)
              replayErasedFacts.add(row.id)
              imported.scrubbedResurrected++
              continue
            }
            const newKey = atomStore.resolveLegacyKey(`fact:${row.superseded_by}`) ?? atomStore.resolveLegacyKey(row.superseded_by)
            const newAtom = newKey ? atomStore.currentHead(newKey) : null
            if (!oldAtom || !newAtom || oldAtom.id === newAtom.id) continue
            if (atomStore.isTombstoned(oldAtom.id) || atomStore.isTombstoned(newAtom.id)) continue
            db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, ?, ?)").run(
              newAtom.id,
              oldAtom.id,
              EDGE_KIND.SUPERSEDES,
              now,
            )
            if (oldAtom.status === ATOM_STATUS.ACTIVE) {
              db.query("UPDATE erase_atoms SET status = ?, superseded_by = ? WHERE id = ? AND status = 'active'").run(
                ATOM_STATUS.SUPERSEDED,
                newAtom.id,
                oldAtom.id,
              )
            }
          }
          saveCursor("fact_history", supCur)
        })
      }
    }

    // 4. Import & reconcile episodes, affect, thread_events, threads, reflections, recalls
    let epCur = startCursor("episodes")
    if (hasTable(db, "episodes") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.episodesAfter(db).all(epCur, lim)
        if (slice.length === 0) break
        epCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const ep of slice) syncEpisodeRow(ep)
          saveCursor("episodes", epCur)
        })
      }
    }

    let affectCur = startCursor("affect")
    if (hasTable(db, "affect") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.affectAfter(db).all(affectCur, lim)
        if (slice.length === 0) break
        affectCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const af of slice) syncAffectRow(af)
          saveCursor("affect", affectCur)
        })
      }
    }

    let teCur = startCursor("thread_events")
    if (hasTable(db, "thread_events") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.eventsAfter(db).all(teCur, lim)
        if (slice.length === 0) break
        teCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const te of slice) syncThreadEventRow(te)
          saveCursor("thread_events", teCur)
        })
      }
    }
    if (touchedThreads.size > 0) {
      const qAtomMeta = db.query("SELECT id, kind, session_id, seq, role, parent_id, status, superseded_by FROM erase_atoms WHERE id = ?")
      runBatch(() => recomputeTouchedThreads(db, qAtomMeta, touchedThreads, now))
    }

    let threadCur = startCursor("threads")
    if (hasTable(db, "threads") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.threadsAfter(db).all(threadCur, lim)
        if (slice.length === 0) break
        threadCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const th of slice) syncThreadRow(th)
          saveCursor("threads", threadCur)
        })
      }
    }

    let refCur = startCursor("reflections")
    if (hasTable(db, "reflections") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = eraseMaintenance.reflectionsAfter(db).all(refCur, lim)
        if (slice.length === 0) break
        refCur = slice.at(-1)._rid
        processed += slice.length
        runBatch(() => {
          for (const rf of slice) syncReflectionRow(rf)
          saveCursor("reflections", refCur)
        })
      }
    }

    // F13, B8 & C15: Cursor-paged budgeted replay of pending recalls, then sweep new delivered recalls
    let recallCur = startCursor("recalls")
    let pendingRecallCur = startCursor("pending_recalls")
    if (hasTable(db, "recalls") && core && hasTable(core, "session_message")) {
      if (budgetLeft() > 0 && db.query("SELECT 1 FROM erase_pending_recalls LIMIT 1").get()) {
        const qPendingSlice = db.query("SELECT recall_n FROM erase_pending_recalls WHERE recall_n > ? ORDER BY recall_n ASC LIMIT ?")
        const qRecallByN = db.query("SELECT n AS _rid, session_id, message_id, picked, delivered, at FROM recalls WHERE n = ?")
        const qDelPendingRecall = db.query("DELETE FROM erase_pending_recalls WHERE recall_n = ?")
        for (;;) {
          const lim = takeLimit()
          if (lim <= 0) break
          const pSlice = qPendingSlice.all(pendingRecallCur, lim)
          if (pSlice.length === 0) {
            pendingRecallCur = 0
            break
          }
          pendingRecallCur = pSlice.at(-1).recall_n
          processed += pSlice.length
          runBatch(() => {
            for (const pr of pSlice) {
              const rc = qRecallByN.get(pr.recall_n)
              if (!rc) {
                qDelPendingRecall.run(pr.recall_n)
                continue
              }
              syncRecallRow(rc)
            }
          })
          if (pSlice.length < lim) {
            pendingRecallCur = 0
            break
          }
        }
        saveCursor("pending_recalls", pendingRecallCur)
      }
      if (budgetLeft() > 0) {
        for (;;) {
          const lim = takeLimit()
          if (lim <= 0) break
          const slice = db.query("SELECT n AS _rid, session_id, message_id, picked, delivered, at FROM recalls WHERE delivered = 1 AND picked IS NOT NULL AND n > ? ORDER BY n ASC LIMIT ?").all(recallCur, lim)
          if (slice.length === 0) break
          recallCur = slice.at(-1)._rid
          processed += slice.length
          runBatch(() => {
            for (const rc of slice) syncRecallRow(rc)
            saveCursor("recalls", recallCur)
          })
        }
      }
    }

    let cwCur = startCursor("core_withdrawals")
    if (hasTable(db, "core_withdrawals") && budgetLeft() > 0) {
      for (;;) {
        const lim = takeLimit()
        if (lim <= 0) break
        const slice = db.query("SELECT * FROM core_withdrawals WHERE kind = 'erase' AND resolved IS NULL AND n > ? ORDER BY n ASC LIMIT ?").all(cwCur, lim)
        if (slice.length === 0) break
        cwCur = slice.at(-1).n
        processed += slice.length
        runBatch(() => {
          for (const cw of slice) {
            const legKey = `withdrawal:${cw.n}`
            if (atomStore.resolveLegacyKey(legKey)) continue
            const tid = ensureTurnAtom(cw.session_id, cw.seq, { content: "", createdAt: cw.at ?? now })
            if (cw.fact_id) {
              const fid = atomStore.resolveLegacyKey(cw.fact_id)
              const fh = fid ? atomStore.currentHead(fid) : null
              if (fh && atomStore.isLiveAtom(fh.id)) {
                atomStore.registerProjection(fh.id, "core_withdrawals", String(cw.n))
                atomStore.registerLegacyKey(legKey, fh.id, "core_withdrawals", now)
                imported.withdrawals++
                continue
              }
            }
            atomStore.registerProjection(tid, "core_withdrawals", String(cw.n))
            atomStore.registerLegacyKey(legKey, tid, "core_withdrawals", now)
            imported.withdrawals++
          }
          saveCursor("core_withdrawals", cwCur)
        })
      }
    }

    // Bounded Core background rescan slice (for Core DB edits behind cursor where Memory has no triggers on Core)
    if (bounded && core && hasTable(core, "session_message") && budgetLeft() > 0) {
      let recCur = startCursor("core_reconcile")
      const lim = takeLimit()
      const rescan = core.query("SELECT rowid AS _rid, id, session_id, seq, type, time_created, data FROM session_message WHERE rowid > ? ORDER BY rowid ASC LIMIT ?").all(recCur, lim)
      if (rescan.length > 0) {
        recCur = rescan.at(-1)._rid
        runBatch(() => {
          for (const m of rescan) importOrReconcileCoreMsg(m)
        })
        if (rescan.length < lim) recCur = 0
      } else {
        recCur = 0
      }
      saveCursor("core_reconcile", recCur)
    }

    // Final atomic flush safety net (should already be empty from runBatch)
    if (taintedAtomsToErase.size > 0 || replayErasedFacts.size > 0 || replayEntities.size > 0) {
      runBatch(() => {})
    }

    // Clear self-triggered dirty entries produced by our own replay scrub inside this call
    const dirtyAfter = db.query("SELECT COALESCE(MAX(seq), 0) AS m FROM erase_legacy_dirty").get()?.m ?? 0
    if (dirtyAfter > dirtyWatermarks) {
      db.query("DELETE FROM erase_legacy_dirty WHERE seq > ?").run(dirtyWatermarks)
    }

    // F14 & B13: Compute accurate `hasMore` only if any unvisited new or dirty rows remain
    if (bounded && processed >= maxRecords) {
      const moreChecks = [
        () => !!db.query("SELECT 1 FROM erase_legacy_dirty LIMIT 1").get(),
        () => core && hasTable(core, "session_message") && !!core.query("SELECT 1 FROM session_message WHERE rowid > ? LIMIT 1").get(coreCur),
        () => core && hasTable(core, "session_v2") && !!core.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'fork_session_id'").get() && !!core.query("SELECT 1 FROM session_v2 WHERE fork_session_id IS NOT NULL AND rowid > ? LIMIT 1").get(startCursor("core_forks")),
        () => hasTable(db, "chunks") && !!eraseMaintenance.moreChunks(db).get(chunkCur),
        () => hasFacts && !!eraseMaintenance.moreFacts(db).get(factCur),
        () => hasFacts && factCols.has("superseded_by") && !!eraseMaintenance.moreSuperseded(db).get(supCur),
        () => hasTable(db, "episodes") && !!eraseMaintenance.moreEpisodes(db).get(epCur),
        () => hasTable(db, "affect") && !!eraseMaintenance.moreAffect(db).get(affectCur),
        () => hasTable(db, "thread_events") && !!eraseMaintenance.moreEvents(db).get(teCur),
        () => hasTable(db, "threads") && !!eraseMaintenance.moreThreads(db).get(threadCur),
        () => hasTable(db, "reflections") && !!eraseMaintenance.moreReflections(db).get(refCur),
        () => hasTable(db, "recalls") && core && hasTable(core, "session_message") && !!db.query("SELECT 1 FROM recalls WHERE delivered = 1 AND picked IS NOT NULL AND n > ? LIMIT 1").get(recallCur),
        () => {
          if (pendingRecallCur > 0 && db.query("SELECT 1 FROM erase_pending_recalls WHERE recall_n > ? LIMIT 1").get(pendingRecallCur)) return true
          if (!hasTable(db, "recalls") || !core || !hasTable(core, "session_message")) return false
          const qRecallByN = db.query("SELECT n, session_id, message_id, picked, delivered, at FROM recalls WHERE n = ?")
          const qPrPage = db.query("SELECT recall_n, session_id, trigger_seq, last_reply_seq FROM erase_pending_recalls WHERE recall_n > ? ORDER BY recall_n ASC LIMIT 500")
          let prCur = -1
          for (;;) {
            const prSlice = qPrPage.all(prCur)
            if (prSlice.length === 0) break
            prCur = prSlice.at(-1).recall_n
            for (const pr of prSlice) {
              const rc = qRecallByN.get(pr.recall_n)
              if (!rc || !rc.delivered || !rc.picked) continue
              let trig = pr.session_id && pr.trigger_seq != null ? { session_id: pr.session_id, seq: pr.trigger_seq } : null
              if (!trig) {
                trig = rc.message_id ? qMsgById?.get(rc.message_id) : null
                if (!trig && rc.session_id) {
                  trig = core.query("SELECT session_id, seq FROM session_message WHERE session_id = ? AND type = 'user' AND time_created <= ? ORDER BY seq DESC LIMIT 1").get(rc.session_id, rc.at)
                }
                if (trig) return true
                continue
              }
              const firstRep = qFirstAsstAfter?.get(trig.session_id, trig.seq)
              if (!firstRep) continue
              const prevU = qPrevUser?.get(trig.session_id, firstRep.seq)?.seq ?? -1
              const nextU = qNextUser?.get(trig.session_id, firstRep.seq)?.seq ?? Number.MAX_SAFE_INTEGER
              const reps = qAsstSpan?.all(trig.session_id, prevU, nextU) ?? []
              const lastSeq = reps.length ? reps.at(-1).seq : firstRep.seq
              if (pr.last_reply_seq == null || lastSeq !== pr.last_reply_seq || nextU < Number.MAX_SAFE_INTEGER) return true
            }
          }
          return false
        },
        () => hasTable(db, "core_withdrawals") && !!db.query("SELECT 1 FROM core_withdrawals WHERE kind = 'erase' AND resolved IS NULL AND n > ? LIMIT 1").get(cwCur),
      ]
      imported.hasMore = moreChecks.some((check) => check())
    }

    // Finding 18: Schedule physical cleanup if any replayed legacy rows were scrubbed
    if (imported.scrubbedResurrected > 0) {
      const replayOp = `replay_${randomUUID().replaceAll("-", "")}`
      const jobId = `cln_${randomUUID().replaceAll("-", "")}`
      db.query("INSERT INTO erase_cleanup_jobs(job_id, op_id, kind, status, attempts, last_error, created_at, completed_at) VALUES (?, ?, 'replay_scrub', 'pending', 0, NULL, ?, NULL)").run(jobId, replayOp, now)
      if (autoPhysicalCleanup) runPhysicalCleanup(atomStore, { opId: replayOp })
    }

    return imported
  }

  const resolveTargetIds = (ids = []) => {
    const resolved = []
    const unresolved = []
    for (const raw of ids) {
      const key = String(raw)
      if (atomStore.getAtomMeta(key) || atomStore.isTombstoned(key)) {
        const head = atomStore.currentHead(key)
        resolved.push(head?.id ?? key)
        continue
      }
      const mapped =
        atomStore.resolveLegacyKey(key) ??
        atomStore.resolveLegacyKey(`fact:${key}`) ??
        atomStore.resolveLegacyTombstone(key) ??
        atomStore.resolveLegacyTombstone(`fact:${key}`)
      if (mapped) {
        const head = atomStore.currentHead(mapped)
        resolved.push(head?.id ?? mapped)
      } else {
        unresolved.push(key)
      }
    }
    return { resolved, unresolved }
  }

  const syncSpecificFact = (f, now = Date.now(), { reconcileExisting = false } = {}) => {
    if (!f || f.status === "erased") return null
    const atomId = `fact_${f.id}`
    const existing = atomStore.resolveLegacyKey(`fact:${f.id}`) ?? atomStore.resolveLegacyKey(f.id)
    const existingHead = existing ? currentOwnFactHead(atomStore, db, existing, f.id) : null
    if (existingHead && atomStore.isLiveAtom(existingHead.id) && !reconcileExisting) {
      return existingHead.id
    }
    if (!existingHead && (atomStore.isTombstoned(atomId) || atomStore.resolveLegacyTombstone(`fact:${f.id}`) || atomStore.resolveLegacyTombstone(f.id))) {
      return null
    }
    const slotId = factSlotIdentity(storeObj, f)
    const idTombRow =
      !existingHead && slotId
        ? db.query("SELECT atom_id, erased_at FROM erase_identity_tombstones WHERE slot_key = ? AND identity_hash = ? LIMIT 1").get(slotId.slotKey, slotId.identityHash)
        : null

    const supportIds = new Set()
    const hasEv = hasTable(db, "evidence")
    const hasHolds = hasTable(db, "core_holds")
    const hasFactEnt = hasTable(db, "fact_entities")
    const hasEnt = hasTable(db, "entities")
    const factCols = tableCols(db, "facts")
    let evidenceCount = 0
    let hasFreshEvidenceOnly = true
    let erasedReferenced = false

    const resolveSrc = (sessionId, seq, quote, role, at) => {
      evidenceCount++
      if (idTombRow) {
        let ts = Number.isFinite(at) ? at : null
        if (ts == null && coreDb && hasTable(coreDb, "session_message")) {
          ts = coreDb.query("SELECT time_created FROM session_message WHERE session_id = ? AND seq = ?").get(sessionId, seq)?.time_created ?? null
        }
        if (ts == null || ts <= idTombRow.erased_at) hasFreshEvidenceOnly = false
      }
      const rawTid = turnAtomId(sessionId, seq)
      if (atomStore.isTombstoned(rawTid) || atomStore.resolveLegacyTombstone(`turn:${sessionId}:${seq}`)) {
        erasedReferenced = true
        return
      }
      const tid = ensureTurnAtom(sessionId, seq, { role: role ?? "user", content: quote, createdAt: at })
      const head = atomStore.currentHead(tid)
      if (!head || !atomStore.isLiveAtom(head.id)) {
        erasedReferenced = true
        return
      }
      if (quote) {
        const u = db.query("SELECT id FROM erase_atoms WHERE parent_id = ? AND status = 'active' AND canonical_hash = ? LIMIT 1").get(head.id, atomContentHash(quote))
        if (u) {
          supportIds.add(u.id)
          return
        }
      }
      supportIds.add(head.id)
    }

    if (hasEv) {
      for (const e of eraseMaintenance.evidenceForFact(db).all(f.id)) {
        if (e.session_id && e.seq != null) resolveSrc(e.session_id, e.seq, e.quote ?? f.text, e.role, e.at ?? f.recorded_at ?? now)
      }
    }
    if (hasHolds) {
      for (const h of eraseMaintenance.holdsForFact(db).all(f.id)) {
        try {
          for (const e of JSON.parse(h.evidence ?? "[]")) {
            const sess = e.session_id ?? h.session_id
            if (sess && e.seq != null) resolveSrc(sess, e.seq, e.quote ?? f.text, e.role, e.at ?? now)
          }
        } catch {}
      }
    }

    if (idTombRow) {
      const isFresh = !erasedReferenced && evidenceCount > 0 && supportIds.size > 0 && hasFreshEvidenceOnly && Number.isFinite(f.recorded_at) && f.recorded_at > idTombRow.erased_at
      if (!isFresh) return null
    }

    const linkedEntities = []
    if (hasFactEnt) {
      const q = hasEnt
        ? eraseMaintenance.entityDetails(db)
        : eraseMaintenance.unnamedEntities(db)
      for (const er of q.all(f.id)) linkedEntities.push({ id: er.entity_id, name: er.name ?? null })
    }

    const payloadObj = {
      kind: f.kind ?? null,
      section: f.section ?? null,
      scope: factCols.has("scope") ? (f.scope ?? null) : null,
      text: f.text,
      detail: f.detail ?? null,
      condition: f.condition ?? null,
      slot: f.slot ?? null,
      entitiesCol: factCols.has("entities") ? (f.entities ?? null) : null,
      entities: linkedEntities,
    }

    if (existingHead && atomStore.isLiveAtom(existingHead.id)) {
      const curSups = new Set(
        db
          .query("SELECT dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind = ?")
          .all(existingHead.id, EDGE_KIND.SUPPORTED_BY)
          .map((r) => r.dst_id),
      )
      const sameSup = curSups.size === supportIds.size && [...supportIds].every((s) => curSups.has(s))
      if (existingHead.canonical_hash === atomContentHash(payloadObj) && sameSup) {
        return existingHead.id
      }
      const sup = atomStore.supersedeAtom({
        atomId: existingHead.id,
        newContent: payloadObj,
        replaceSupports: [...supportIds],
        at: now,
      })
      if (!sup.blockedByTombstone) {
        db.query("DELETE FROM erase_projections WHERE atom_id = ? AND target_table = 'facts'").run(existingHead.id)
        atomStore.registerProjection(sup.newAtomId, "facts", f.id)
        atomStore.registerLegacyKey(`fact:${f.id}`, sup.newAtomId, "facts", now)
        atomStore.registerLegacyKey(f.id, sup.newAtomId, "facts", now)
        return sup.newAtomId
      }
      return existingHead.id
    }

    atomStore.ingestDerived({
      id: atomId,
      kind: "legacy_fact",
      sessionId: null,
      seq: null,
      role: "user",
      content: payloadObj,
      supportAtomIds: [...supportIds],
      createdAt: f.recorded_at ?? now,
    })
    atomStore.registerProjection(atomId, "facts", f.id)
    atomStore.registerLegacyKey(`fact:${f.id}`, atomId, "facts", now)
    atomStore.registerLegacyKey(f.id, atomId, "facts", now)
    return atomId
  }

  /**
   * C2, B12 & C7 completeness gate: eagerly hydrate/reconcile `superseded_by` lineage and
   * same-slot identical copies in SQLite `facts` without silent truncation.
   */
  const ensureLegacyFactClosureComplete = (targetAtomIds = [], rawTargets = [], now = Date.now(), { reconcileExisting = false } = {}) => {
    if (!hasTable(db, "facts")) return
    const factCols = tableCols(db, "facts")
    const hasSupCol = factCols.has("superseded_by")
    const seeds = []
    const qProjFact = db.query("SELECT target_key FROM erase_projections WHERE atom_id = ? AND target_table = 'facts'")
    for (const aid of targetAtomIds) {
      for (const p of qProjFact.all(aid)) seeds.push(p.target_key)
    }
    for (const raw of rawTargets) {
      const s = String(raw)
      const fid = s.startsWith("fact:") ? s.slice(5) : s
      if (eraseMaintenance.factExists(db).get(fid)) seeds.push(fid)
    }
    if (reconcileExisting) {
      const qAtomMeta = db.query("SELECT kind, session_id, seq, parent_id FROM erase_atoms WHERE id = ?")
      const qChildren = db.query("SELECT id FROM erase_atoms WHERE parent_id = ?")
      const qProvSrc = db.query("SELECT dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind IN ('supported_by', 'derived_from', 'supersedes', 'fork_copy')")
      const qProvDst = db.query("SELECT src_id FROM erase_provenance WHERE dst_id = ? AND edge_kind IN ('supported_by', 'derived_from', 'supersedes', 'fork_copy')")
      const maxInspectBound = 100_000
      const inspectNodes = new Set(targetAtomIds)
      const qInspect = [...inspectNodes]
      const turnKeys = new Set()
      let inspectAt = 0
      while (inspectAt < qInspect.length && inspectNodes.size < maxInspectBound) {
        const nid = qInspect[inspectAt++]
        for (const p of qProjFact.all(nid)) seeds.push(p.target_key)
        const am = qAtomMeta.get(nid)
        if (am?.parent_id && !inspectNodes.has(am.parent_id)) {
          inspectNodes.add(am.parent_id)
          qInspect.push(am.parent_id)
        }
        if (am && (am.kind === "message" || am.kind === "unit") && am.session_id && Number.isInteger(am.seq)) {
          turnKeys.add(`${am.session_id}\0${am.seq}`)
        }
        for (const ch of qChildren.all(nid)) {
          if (!inspectNodes.has(ch.id)) {
            inspectNodes.add(ch.id)
            qInspect.push(ch.id)
          }
        }
        for (const r of qProvSrc.all(nid)) {
          if (!inspectNodes.has(r.dst_id)) {
            inspectNodes.add(r.dst_id)
            qInspect.push(r.dst_id)
          }
        }
        for (const r of qProvDst.all(nid)) {
          if (!inspectNodes.has(r.src_id)) {
            inspectNodes.add(r.src_id)
            qInspect.push(r.src_id)
          }
        }
      }
      if (inspectAt < qInspect.length) {
        throw Object.assign(new Error(`fact inspect graph traversal exceeded work bound (${maxInspectBound})`), {
          code: "erase_work_bound_exceeded",
        })
      }
      if (hasTable(db, "evidence")) {
        for (const tk of turnKeys) {
          const idx = tk.indexOf("\0")
          const sess = tk.slice(0, idx)
          const seq = Number(tk.slice(idx + 1))
          for (const er of eraseMaintenance.turnEvidence(db).all(sess, seq)) {
            seeds.push(er.fact_id)
          }
        }
      }
    }
    if (seeds.length === 0) return

    atomStore.immediateTx(() => {
      const maxFactsBound = 50_000
      const visited = new Set()
      const q = [...new Set(seeds)]
      const queued = new Set(q)
      const enqueue = (id) => {
        if (!id || queued.has(id)) return
        queued.add(id)
        q.push(id)
      }
      const syncedAtoms = []
      const qById = eraseMaintenance.fact(db)
      const qPrev = hasSupCol ? eraseMaintenance.predecessors(db) : null
      const qSameSlot = eraseMaintenance.factsInSlot(db)

      let at = 0
      while (at < q.length && visited.size < maxFactsBound) {
        const fid = q[at++]
        if (!fid || visited.has(fid)) continue
        visited.add(fid)
        const f = qById.get(fid)
        if (!f) continue
        const aid = syncSpecificFact(f, now, { reconcileExisting })
        if (aid) syncedAtoms.push({ f, aid })
        if (f.id && reconcileExisting && hasTable(db, "evidence")) {
          for (const ev of eraseMaintenance.evidenceTurns(db).all(f.id)) {
            for (const peer of eraseMaintenance.turnEvidence(db).all(ev.session_id, ev.seq)) {
              enqueue(peer.fact_id)
            }
          }
        }
        if (hasSupCol) enqueue(f.superseded_by)
        if (qPrev) {
          for (const prev of qPrev.all(f.id)) {
            enqueue(prev.id)
          }
        }
        const fSlotId = factSlotIdentity(storeObj, f)
        if (fSlotId) {
          for (const sib of qSameSlot.all(f.slot)) {
            if (visited.has(sib.id)) continue
            const sId = factSlotIdentity(storeObj, sib)
            if (sId && sId.slotKey === fSlotId.slotKey && sId.identityHash === fSlotId.identityHash) enqueue(sib.id)
          }
        }
      }
      if (at < q.length) {
        throw Object.assign(new Error(`fact closure completeness exceeded work bound (${maxFactsBound})`), {
          code: "erase_work_bound_exceeded",
        })
      }

      for (const { f, aid } of syncedAtoms) {
        const head = currentOwnFactHead(atomStore, db, aid, f.id)
        if (!head) continue
        if (hasSupCol && f.superseded_by) {
          const newKey = atomStore.resolveLegacyKey(`fact:${f.superseded_by}`) ?? atomStore.resolveLegacyKey(f.superseded_by)
          const newHead = newKey ? currentOwnFactHead(atomStore, db, newKey, f.superseded_by) : null
          if (newHead && newHead.id !== head.id && !atomStore.isTombstoned(newHead.id)) {
            db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, ?, ?)").run(
              newHead.id,
              head.id,
              EDGE_KIND.SUPERSEDES,
              now,
            )
            if (head.status === ATOM_STATUS.ACTIVE) {
              db.query("UPDATE erase_atoms SET status = ?, superseded_by = ? WHERE id = ? AND status = 'active'").run(
                ATOM_STATUS.SUPERSEDED,
                newHead.id,
                head.id,
              )
            }
          }
        }
        const fSlotId = factSlotIdentity(storeObj, f)
        if (fSlotId) {
          for (const other of syncedAtoms) {
            if (other.f.id === f.id) continue
            const oSlotId = factSlotIdentity(storeObj, other.f)
            if (oSlotId && oSlotId.slotKey === fSlotId.slotKey && oSlotId.identityHash === fSlotId.identityHash) {
              const oHead = atomStore.currentHead(other.aid)
              if (oHead && oHead.id !== head.id && atomStore.isLiveAtom(head.id) && atomStore.isLiveAtom(oHead.id)) {
                atomStore.addProvenance(head.id, oHead.id, EDGE_KIND.FORK_COPY, now)
                atomStore.addProvenance(oHead.id, head.id, EDGE_KIND.FORK_COPY, now)
              }
            }
          }
        }
      }
    })
  }

  beforeBuildPlanHook = ({ targetIds: bIds = [], extraIds: eIds = [], forcedIds: fIds = [], now: bNow = Date.now() }) => {
    ensureLegacyFactClosureComplete([...bIds, ...fIds, ...(eIds ?? [])], [], bNow, { reconcileExisting: true })
  }

  const pendingMixedOps = () =>
    db.query("SELECT * FROM erase_mixed_ops WHERE state NOT IN ('completed', 'rolled_back', 'aborted_before_commit', 'resolved_keep') ORDER BY created_at ASC").all()

  const fbPendingCheck = (fb) =>
    fb?.review || fb?.status === "review" || fb?.status === "held" || fb?.status === "review_required" || !!fb?.error

  const incompleteFallbackIds = (fb, expectedIds = []) => {
    const exp = [...new Set((expectedIds ?? []).map(String))]
    if (!Array.isArray(fb?.done)) return exp
    const doneSet = new Set(fb.done.map(String))
    return exp.filter((id) => !doneSet.has(id))
  }

  const fbIncompleteCheck = (fb, expectedIds = []) => {
    if (Array.isArray(fb?.missing) && fb.missing.length > 0) return true
    if (Array.isArray(fb?.stale) && fb.stale.length > 0) return true
    if (!!fb?.staged && (!Array.isArray(fb?.done) || fb.done.length === 0)) return true
    if (expectedIds.length > 0) {
      if (!Array.isArray(fb?.done) || fb.done.length === 0) return true
      if (incompleteFallbackIds(fb, expectedIds).length > 0) return true
    } else if (Array.isArray(fb?.done) && fb.done.length === 0) {
      return true
    }
    return false
  }

  // One caller owns both phases. The process start time rules out PID reuse. Never steal by age:
  // a slow external service can still commit. SQLite transactions never span a callback or await.
  const claimMixed = db.transaction((opId) => {
    const prior = db.query("SELECT pid, start FROM erase_mixed_claims WHERE op_id = ?").get(opId)
    if (prior && !ownerGone(prior)) return null
    const row = db.query("SELECT * FROM erase_mixed_ops WHERE op_id = ? AND state NOT IN ('completed','rolled_back','aborted_before_commit','resolved_keep')").get(opId)
    if (!row) return null
    const token = randomUUID()
    db.query("INSERT OR REPLACE INTO erase_mixed_claims(op_id,token,pid,start) VALUES(?,?,?,?)").run(opId, token, process.pid, processStart(process.pid))
    return { token, row }
  })
  const releaseMixed = (id, claim) =>
    db.query("DELETE FROM erase_mixed_claims WHERE op_id = ? AND token = ?").run(id, claim.token)

  // VACUUM and WAL checkpoint require the outermost writer to have committed first.
  const finishMixed = (out) => {
    if (!autoPhysicalCleanup || !out?.localCommitted || db.inTransaction) return
    const clean = runPhysicalCleanup(atomStore, { opId: out.opId })
    out.physicalCleanup = clean.pending === 0 && !clean.errors.length ? "completed" : "pending"
  }

  const recoverMixedOps = (options = {}) => serializeRecovery(db, () => runMixedRecovery(options))

  const runMixedRecovery = async ({ opId = null, decision = null, now = Date.now(), legacyFallback: overrideFallback = null, fallbackRequest = {} } = {}) => {
    const rows = opId
      ? db.query("SELECT * FROM erase_mixed_ops WHERE op_id = ? AND state NOT IN ('completed', 'rolled_back', 'aborted_before_commit', 'resolved_keep')").all(opId)
      : pendingMixedOps()
    const fb = overrideFallback ?? legacyFallback
    const recovered = []
    for (const candidate of rows) {
      const claim = claimMixed.immediate(candidate.op_id)
      if (!claim) continue
      const { row } = claim
      try {
        const heldKey = row.held_op_id ?? row.op_id
        const hasHeldRow = !!db.query("SELECT 1 FROM erase_held WHERE op_id = ? AND status = 'pending'").get(heldKey)
        const fallbackIds = JSON.parse(row.fallback_ids ?? "[]")
        const savedSessionId = row.session_id ?? null
        const heldRec = db.query("SELECT asked_at, created_at FROM erase_receipts WHERE op_id = ?").get(heldKey)
        const savedAskedAt = row.asked_at ?? heldRec?.asked_at ?? heldRec?.created_at ?? null
        const savedNoCore = new Set(JSON.parse(row.no_core_ids ?? "[]"))
        const savedForcedIds = JSON.parse(row.forced_ids ?? "[]")
        const { reviewed, ...savedReqCtx } = JSON.parse(row.request_context ?? "{}")
        const reserved = db.query("SELECT token FROM erase_mixed_confirmations WHERE op_id = ?").get(row.op_id)
        if (hasHeldRow && (!opId || decision == null)) {
          recovered.push({ opId: row.op_id, heldOpId: heldKey, result: { status: "held", committed: false } })
          continue
        }
        if (!hasHeldRow && (reserved || reviewed) && !reviewed?.planHash) {
          recovered.push({ opId: row.op_id, heldOpId: heldKey, result: { status: "recovery_blocked", error: "missing_review_snapshot", committed: false } })
          continue
        }
        const savedWithdrawSources = savedReqCtx.withdrawSources ?? true

        let fallbackResult = null
        let fallbackAlreadyCommitted = row.state === "fallback_committed_atom_held"
        // A lost reply cannot distinguish a commit from a failure. Ask the same authority that performs
        // the fallback for its durable receipt, including on old in-flight rows. No blind replay.
        if (["in_flight", "fallback_failed_recovery_needed"].includes(row.state)) {
          const proof = await readProof?.({ operationId: row.op_id, ids: [...fallbackIds], sessionId: savedSessionId })
          const known = proof?.operationId === row.op_id
          if (known && proof.status === "committed" && !fbPendingCheck(proof) && !fbIncompleteCheck(proof, fallbackIds)) {
            db.query("UPDATE erase_mixed_ops SET state = 'fallback_committed_atom_held', error = NULL, updated_at = ? WHERE op_id = ?").run(now, row.op_id)
            fallbackAlreadyCommitted = true
            fallbackResult = proof
          } else if (!known || proof.status !== "not_committed") {
            recovered.push({ opId: row.op_id, heldOpId: heldKey, result: { status: "recovery_blocked", error: "fallback_outcome_unknown", committed: false } })
            continue
          }
        }
        if (decision === "keep") {
          let res
          if (hasHeldRow) {
            res = pipeline.resolveHeld({
              opId: heldKey,
              decision: "keep",
              sessionId: savedSessionId,
              askedAt: savedAskedAt,
              withdrawSources: savedWithdrawSources,
              forcedEraseNoWithdrawIds: savedForcedIds,
              noCoreWithdrawalAtomIds: savedNoCore,
              now,
            })
          } else {
            res = { status: "kept", opId: row.op_id, erasedIds: [] }
          }
          db.query("UPDATE erase_mixed_ops SET state = 'resolved_keep', updated_at = ? WHERE op_id = ?").run(now, row.op_id)
          recovered.push({ opId: row.op_id, heldOpId: heldKey, result: res })
          continue
        }

        if (decision != null && decision !== "erase_all") {
          throw new Error(`unsupported held decision: ${decision}`)
        }

        if (!fallbackAlreadyCommitted && fallbackIds.length > 0) {
          if (typeof fb !== "function") {
            const blocked = { status: "recovery_blocked", error: "legacy_fallback_required", committed: false }
            recovered.push({ opId: row.op_id, heldOpId: heldKey, result: blocked })
            continue
          }
          db.query("UPDATE erase_mixed_ops SET state = 'in_flight', updated_at = ? WHERE op_id = ?").run(now, row.op_id)
          try {
            fallbackResult = await Promise.resolve(fb({
              ...fallbackRequest,
              ...savedReqCtx,
              operationId: row.op_id,
              sessionId: savedSessionId,
              askedAt: savedReqCtx.askedAt ?? savedAskedAt,
              withdrawSources: savedWithdrawSources,
              requestMessageId: savedReqCtx.requestMessageId ?? null,
              requestSeq: savedReqCtx.requestSeq ?? null,
              ids: fallbackIds,
              atomIds: [],
              confirm: true,
            }))
          } catch (err) {
            db.query("UPDATE erase_mixed_ops SET state = 'fallback_failed_recovery_needed', error = ?, updated_at = ? WHERE op_id = ?").run(
              String(err?.message ?? err).slice(0, 500),
              now,
              row.op_id,
            )
            recovered.push({ opId: row.op_id, heldOpId: heldKey, result: { status: "fallback_error", error: String(err?.message ?? err), committed: false } })
            continue
          }
          if (fbPendingCheck(fallbackResult) || fbIncompleteCheck(fallbackResult, fallbackIds)) {
            const remaining = incompleteFallbackIds(fallbackResult, fallbackIds)
            const errMsg = String(fallbackResult?.error ?? fallbackResult?.status ?? `incomplete:${remaining.join(",")}`).slice(0, 500)
            db.query("UPDATE erase_mixed_ops SET state = 'fallback_failed_recovery_needed', fallback_ids = ?, error = ?, updated_at = ? WHERE op_id = ?").run(
              JSON.stringify(remaining.length ? remaining : fallbackIds),
              errMsg,
              now,
              row.op_id,
            )
            recovered.push({ opId: row.op_id, heldOpId: heldKey, result: { status: "fallback_incomplete", fallbackResult, committed: false } })
            continue
          }
          db.query("UPDATE erase_mixed_ops SET state = 'fallback_committed_atom_held', error = NULL, updated_at = ? WHERE op_id = ?").run(now, row.op_id)
          fallbackAlreadyCommitted = true
        }

        const res = db.transaction(() => {
          let res
          if (hasHeldRow) {
            res = pipeline.resolveHeld({
              opId: heldKey,
              decision: "erase_all",
              sessionId: savedSessionId,
              askedAt: savedAskedAt,
              withdrawSources: savedWithdrawSources,
              forcedEraseNoWithdrawIds: savedForcedIds,
              noCoreWithdrawalAtomIds: savedNoCore,
              now,
            })
          } else {
            const atomTargets = JSON.parse(row.atom_targets ?? "[]")
            res = pipeline.eraseById({
              targetIds: atomTargets,
              fallbackIds,
              expectedPlanHash: reviewed?.planHash,
              expectedRevisions: reviewed?.revisions,
              actor: "mixed_recovery",
              opId: `${row.op_id}_rec_${randomUUID().replaceAll("-", "").slice(0, 6)}`,
              sessionId: savedSessionId,
              askedAt: savedAskedAt,
              withdrawSources: savedWithdrawSources,
              forcedEraseNoWithdrawIds: savedForcedIds,
              noCoreWithdrawalAtomIds: savedNoCore,
              now,
            })
          }
          const newState = res.localCommitted ? "completed" : fallbackAlreadyCommitted ? "fallback_committed_atom_held" : row.state
          db.query("UPDATE erase_mixed_ops SET state = ?, held_op_id = ?, updated_at = ? WHERE op_id = ?")
            .run(newState, res.status === "held" ? res.opId : heldKey, now, row.op_id)
          return res
        }).immediate()
        finishMixed(res)
        recovered.push({ opId: row.op_id, heldOpId: heldKey, result: res, ...(fallbackResult !== null ? { fallbackResult } : {}) })
      } finally {
        releaseMixed(row.op_id, claim)
      }
    }
    return recovered
  }

  /**
   * Unified erase entry point with reading prohibition (R11), request-message validation/exclusion (R12),
   * sync/async mixed isolation & recovery (R1), and strict review invalidation (R2).
   */
  const erase = async (request = {}) => {
    const {
      ids = [],
      atomIds = [],
      requestMessageId = null,
      requestSeq = null,
      fallbackMode = null,
      ...rest
    } = request
    const duplicate = () => ({ mode: "coordinated_pending", committed: false, result: { status: "review_invalid", error: "confirmation_already_claimed", committed: false } })
    if (rest.confirm && rest.reviewToken && db.query("SELECT 1 FROM erase_mixed_confirmations WHERE token = ?").get(rest.reviewToken)) return duplicate()
    const effSessionId = rest.sessionId ?? rest.sessionID ?? null
    const rawAsked = rest.askedAt
    const effAskedAt = typeof rawAsked === "object" && rawAsked !== null ? (rawAsked.at ?? null) : (rawAsked ?? null)
    const askedTurn = typeof rawAsked === "object" && rawAsked !== null ? rawAsked.turn : null

    if (rest.resolveHeldDecision && rest.heldOpId) {
      const pendingMatches = db
        .query(
          "SELECT * FROM erase_mixed_ops WHERE (op_id = ? OR held_op_id = ?) AND state NOT IN ('completed', 'rolled_back', 'aborted_before_commit', 'resolved_keep')",
        )
        .all(rest.heldOpId, rest.heldOpId)
      if (pendingMatches.length > 1) {
        return { mode: "coordinated_recovery", committed: false, result: { status: "ambiguous_mixed_operation", committed: false }, resolved: [], unresolved: [] }
      }
      const pendingMixed = pendingMatches[0]
      if (pendingMixed) {
        const recovered = await recoverMixedOps({
          opId: pendingMixed.op_id,
          decision: rest.resolveHeldDecision,
          now: rest.now ?? Date.now(),
          legacyFallback: rest.legacyFallback ?? legacyFallback,
          fallbackRequest: request,
        })
        const entry = recovered[0]
        const mixedResult = entry?.result ?? { status: "held", committed: false }
        return {
          mode: "coordinated_recovery",
          committed: !!mixedResult?.localCommitted,
          result: mixedResult,
          fallbackResult: entry?.fallbackResult ?? null,
          resolved: [],
          unresolved: [],
        }
      }
      const heldRes = pipeline.eraseById({ ...rest, sessionId: effSessionId, askedAt: effAskedAt })
      db.query("UPDATE erase_mixed_ops SET state = ?, updated_at = ? WHERE held_op_id = ?").run(
        heldRes.localCommitted ? "completed" : heldRes.status === "kept" ? "resolved_keep" : "held",
        Date.now(),
        rest.heldOpId,
      )
      return { mode: "atom_pipeline", result: heldRes, resolved: [], unresolved: [] }
    }

    const allTargets = [...atomIds, ...ids]
    const { resolved, unresolved } = resolveTargetIds(allTargets)
    const invalidateIfConfirm = (status, reason) => {
      if (rest.confirm && rest.reviewToken) {
        pipeline.invalidateReview(rest.reviewToken, { status, reason, targetIds: resolved, now: rest.now ?? Date.now() })
      }
    }

    // R11: Enforce DELETION §37 before any modification or token issuance — affect/episode readings cannot be erased directly
    const refusedReadings = []
    for (const raw of allTargets) {
      const s = String(raw)
      if (/^(ep:|af:|af_)/i.test(s)) refusedReadings.push(s)
    }
    for (const aid of resolved) {
      const meta = atomStore.getAtomMeta(aid)
      const isReadingProj = !!db.query("SELECT 1 FROM erase_projections WHERE atom_id = ? AND target_table IN ('affect', 'episodes') LIMIT 1").get(aid)
      if (meta?.kind === "affect" || meta?.kind === "summary" || isReadingProj) {
        refusedReadings.push(aid)
      }
    }
    if (refusedReadings.length > 0 && request.erase !== false) {
      invalidateIfConfirm("review_invalid", "erase_not_for_readings")
      const uniqRefused = [...new Set(refusedReadings)]
      return {
        mode: "refused_reading",
        committed: false,
        result: {
          status: "refused",
          code: "erase_not_for_readings",
          error: `Nothing was erased: ${uniqRefused.join(", ")} are Memory's affect/episode readings, not user words. Forget them without erase, or erase the underlying memory/turn.`,
          refusedIds: uniqRefused,
          committed: false,
        },
        resolved: [],
        unresolved: [],
      }
    }

    // C13: Any failure during confirm preparation OR closure invalidates the review token.
    try {
    // R12 & B11: Validate caller conversation & mandatory erase-request message, exclude request turn + reply,
    // and force-delete request-derived facts without withdrawing external non-request sources.
    const noCoreWithdrawalAtomIds = new Set(rest.noCoreWithdrawalAtomIds ?? [])
    const forcedEraseNoWithdrawIds = new Set(rest.forcedEraseNoWithdrawIds ?? [])
    const targetList = [...resolved]
    if (coreDb && effSessionId != null) {
      let sessionExists = false
      try {
        if (hasTable(coreDb, "session_v2")) {
          sessionExists = !!coreDb.query("SELECT 1 FROM session_v2 WHERE id = ? LIMIT 1").get(effSessionId)
        } else if (hasTable(coreDb, "session_message")) {
          sessionExists = !!coreDb.query("SELECT 1 FROM session_message WHERE session_id = ? LIMIT 1").get(effSessionId)
        }
      } catch (err) {
        invalidateIfConfirm("review_invalid", "erase_not_plannable")
        return {
          mode: "refused_unreadable_core",
          committed: false,
          result: { status: "review_refused", code: "erase_not_plannable", error: String(err?.message ?? err), committed: false },
          resolved: [],
          unresolved: [],
        }
      }
      if (!sessionExists) {
        invalidateIfConfirm("review_invalid", "core_session_not_found")
        return {
          mode: "refused_missing_session",
          committed: false,
          result: { status: "review_refused", code: "core_session_not_found", error: `Conversation does not exist in Core: ${effSessionId}`, committed: false },
          resolved: [],
          unresolved: [],
        }
      }
    }

    if (coreDb && hasTable(coreDb, "session_message") && request.erase !== false) {
      if (effSessionId == null || (requestMessageId == null && requestSeq == null && askedTurn == null)) {
        invalidateIfConfirm("review_invalid", "request_message_required")
        return {
          mode: "refused_missing_request",
          committed: false,
          result: { status: "review_refused", code: "request_message_required", error: "Erase requires identifying both conversation and erase-request message in Core", committed: false },
          resolved: [],
          unresolved: [],
        }
      }
    }

    if (requestMessageId != null || requestSeq != null || askedTurn != null) {
      let reqSess = askedTurn?.session ?? effSessionId
      let reqSeq = requestSeq ?? askedTurn?.seq ?? null
      let reqMsgId = requestMessageId ?? null
      let reqText = ""
      let reqType = "user"
      let reqCreated = rest.now ?? Date.now()
      let replyRows = []
      let hasNextUser = false

      if (coreDb && hasTable(coreDb, "session_message")) {
        const msgRow = requestMessageId != null
          ? coreDb.query("SELECT id, session_id, seq, type, time_created, data FROM session_message WHERE id = ?").get(requestMessageId)
          : coreDb.query("SELECT id, session_id, seq, type, time_created, data FROM session_message WHERE session_id = ? AND seq = ?").get(reqSess, reqSeq)
        if (!msgRow || (effSessionId != null && msgRow.session_id !== effSessionId)) {
          invalidateIfConfirm("review_invalid", "request_message_not_found")
          return {
            mode: "refused_missing_request",
            committed: false,
            result: { status: "review_refused", code: "request_message_not_found", error: "Erase-request message does not exist in Core conversation", committed: false },
            resolved: [],
            unresolved: [],
          }
        }
        reqSess = msgRow.session_id
        reqSeq = msgRow.seq
        reqMsgId = msgRow.id
        reqText = extractCoreText(msgRow.data)
        reqType = msgRow.type ?? "user"
        reqCreated = msgRow.time_created ?? reqCreated
        const nextUserSeq =
          coreDb.query("SELECT MIN(seq) AS seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'user'").get(reqSess, reqSeq)?.seq ??
          Number.MAX_SAFE_INTEGER
        hasNextUser = nextUserSeq < Number.MAX_SAFE_INTEGER
        replyRows = coreDb
          .query("SELECT id, session_id, seq, type, time_created, data FROM session_message WHERE session_id = ? AND seq > ? AND seq < ? AND type = 'assistant' ORDER BY seq ASC")
          .all(reqSess, reqSeq, nextUserSeq)
      }

      if (reqSess && Number.isInteger(reqSeq)) {
        const nowReq = rest.now ?? Date.now()
        // C4: Track open request turns so future assistant reply steps arriving in Core are automatically excluded
        if (!hasNextUser) {
          db.query("INSERT OR IGNORE INTO erase_pending_requests(session_id, request_seq, excluded_at) VALUES (?, ?, ?)").run(reqSess, reqSeq, nowReq)
        }
        const reqTurns = [{ seq: reqSeq, msgId: reqMsgId, text: reqText, type: reqType, created: reqCreated, reason: "erase_request" }]
        for (const rr of replyRows) {
          reqTurns.push({ seq: rr.seq, msgId: rr.id, text: extractCoreText(rr.data), type: rr.type ?? "assistant", created: rr.time_created ?? nowReq, reason: "erase_request_reply" })
        }

        const reqTurnSeqSet = new Set(reqTurns.map((t) => t.seq))
        const turnAtomAndUnitIds = []

        for (const rt of reqTurns) {
          // DELETION §§57, 59, 65: Exclude BOTH request turn AND assistant reply steps answering the request
          db.query("INSERT OR IGNORE INTO erase_excluded_turns(session_id, seq, reason, excluded_at) VALUES (?, ?, ?, ?)").run(reqSess, rt.seq, rt.reason, nowReq)
          if (hasTable(db, "retracted_turns")) {
            db.query("INSERT OR IGNORE INTO retracted_turns(session_id, seq, fact_id) VALUES (?, ?, '__erase_request__')").run(reqSess, rt.seq)
          }
          const tId = turnAtomId(reqSess, rt.seq)
          let tHead = atomStore.currentHead(tId)
          if (rt.reason === "erase_request" && !tHead && !atomStore.isTombstoned(tId) && rt.text) {
            const ing = atomStore.ingestMessage({ id: tId, sessionId: reqSess, seq: rt.seq, role: rt.type, content: rt.text, messageId: rt.msgId, createdAt: rt.created })
            atomStore.registerLegacyKey(`turn:${reqSess}:${rt.seq}`, tId, "session_turns", rt.created)
            tHead = atomStore.currentHead(tId)
            if (ing?.unitAtomIds?.length) for (const uid of ing.unitAtomIds) noCoreWithdrawalAtomIds.add(uid)
          }
          if (tHead && !atomStore.isTombstoned(tHead.id)) {
            if (rt.reason === "erase_request") targetList.push(tHead.id)
            else forcedEraseNoWithdrawIds.add(tHead.id)
            noCoreWithdrawalAtomIds.add(tHead.id)
            turnAtomAndUnitIds.push(tHead.id)
            for (const u of db.query("SELECT id FROM erase_atoms WHERE parent_id = ?").all(tHead.id)) {
              noCoreWithdrawalAtomIds.add(u.id)
              turnAtomAndUnitIds.push(u.id)
            }
          }
        }

        // C3 & DELETION §§59, 62, 66: Force-delete any fact/atom citing request turn or reply via provenance, evidence, core_holds, or native `contributions` table
        const requestCitedFactIds = new Set()
        for (const aid of turnAtomAndUnitIds) {
          for (const dep of db.query("SELECT src_id FROM erase_provenance WHERE dst_id = ? AND edge_kind IN ('supported_by', 'derived_from')").all(aid)) {
            forcedEraseNoWithdrawIds.add(dep.src_id)
          }
        }
        if (hasTable(db, "evidence")) {
          for (const s of reqTurnSeqSet) {
            for (const er of eraseMaintenance.turnEvidence(db).all(reqSess, s)) {
              requestCitedFactIds.add(er.fact_id)
            }
          }
        }
        if (hasTable(db, "contributions")) {
          for (const s of reqTurnSeqSet) {
            for (const cr of eraseMaintenance.turnContributions(db).all(reqSess, s)) {
              requestCitedFactIds.add(cr.fact_id)
            }
          }
        }
        if (hasTable(db, "core_holds")) {
          forEachPaged(eraseMaintenance.allHoldsPage(db), [], (h) => {
            try {
              for (const e of JSON.parse(h.evidence ?? "[]")) {
                const s = e?.session_id ?? h.session_id
                if (s === reqSess && reqTurnSeqSet.has(e?.seq)) requestCitedFactIds.add(h.fact_id)
              }
            } catch {}
          })
        }
        if (hasTable(db, "facts") && tableCols(db, "facts").has("contributions")) {
          forEachPaged(eraseMaintenance.contributionPage(db), [], (fr) => {
            try {
              const arr = JSON.parse(fr.contributions ?? "[]")
              if (Array.isArray(arr) && arr.some((c) => (c?.session ?? c?.session_id) === reqSess && reqTurnSeqSet.has(c?.seq))) {
                requestCitedFactIds.add(fr.id)
              }
            } catch {}
          })
        }
        for (const fid of requestCitedFactIds) {
          const fRow = hasTable(db, "facts") ? eraseMaintenance.fact(db).get(fid) : null
          const syncedId = fRow ? syncSpecificFact(fRow, nowReq) : null
          const mappedId = syncedId ?? atomStore.resolveLegacyKey(`fact:${fid}`) ?? atomStore.resolveLegacyKey(fid)
          const fHead = mappedId ? atomStore.currentHead(mappedId) : null
          if (fHead && atomStore.isLiveAtom(fHead.id)) {
            forcedEraseNoWithdrawIds.add(fHead.id)
          }
        }
      }
    }

    // C2, C7, B12, C13: Complete SQLite fact closure (without truncating) and invalidate token if confirm throws
    ensureLegacyFactClosureComplete(targetList, allTargets, rest.now ?? Date.now(), { reconcileExisting: !rest.reviewToken })

      const dedupResolved = [...new Set(targetList.map((id) => atomStore.currentHead(id)?.id ?? id))]
      const pipeBase = {
        ...rest,
        sessionId: effSessionId,
        askedAt: effAskedAt,
        noCoreWithdrawalAtomIds,
        forcedEraseNoWithdrawIds: [...forcedEraseNoWithdrawIds].map((id) => atomStore.currentHead(id)?.id ?? id),
      }

      if (unresolved.length > 0) {
        if (typeof legacyFallback !== "function") {
          invalidateIfConfirm("review_invalid", "unresolved_targets")
          return {
            mode: "refused_unresolved",
            committed: false,
            result: { status: "unresolved_targets", committed: false, resolved: dedupResolved, unresolved },
            resolved: dedupResolved,
            unresolved,
          }
        }

        if (dedupResolved.length === 0) {
          if (rest.confirm && rest.reviewToken) {
            const tokCheck = pipeline.validateReview({ targetIds: [], fallbackIds: unresolved, ...pipeBase, consumeOnFailure: true })
            if (!tokCheck.ok) {
              return {
                mode: "coordinated_pending",
                committed: false,
                result: { status: tokCheck.status, error: tokCheck.error, heldReason: tokCheck.heldReason, committed: false },
                resolved: [],
                unresolved,
              }
            }
          }
          const fallbackResult = await Promise.resolve(legacyFallback({ ...request, ids: unresolved, atomIds: [] }))
          return { mode: "legacy_fallback", result: fallbackResult, fallbackResult, resolved: dedupResolved, unresolved }
        }

        if (rest.requireReview && !rest.confirm) {
          const atomPrep = pipeline.planErase({ targetIds: dedupResolved, fallbackIds: unresolved, ...pipeBase })
          const fallbackPrep = await Promise.resolve(legacyFallback({ ...request, ids: unresolved, atomIds: [], confirm: false }))
          return {
            mode: "coordinated_review",
            committed: false,
            result: { status: "review", committed: false, atomPlan: atomPrep, fallbackPlan: fallbackPrep },
            atomPlan: atomPrep,
            fallbackResult: fallbackPrep,
            resolved: dedupResolved,
            unresolved,
          }
        }

        // R2 & C10: Validate and consume/hold stale or target-mismatched tokens (including fallbackIds!) BEFORE invoking fallback
        const atomCheck = pipeline.validateReview({ targetIds: dedupResolved, fallbackIds: unresolved, ...pipeBase, consumeOnFailure: true })
        if (!atomCheck.ok) {
          return {
            mode: "coordinated_pending",
            committed: false,
            result: { status: atomCheck.status, error: atomCheck.error, heldReason: atomCheck.heldReason, committed: false },
            resolved: dedupResolved,
            unresolved,
          }
        }

        const mixedOpId = rest.opId ?? `mix_${randomUUID().replaceAll("-", "")}`
        const now = rest.now ?? Date.now()
        const isSyncMode = fallbackMode === "sync"

        if (isSyncMode) {
          let syncTxResult = null
          try {
            syncTxResult = atomStore.immediateTx(() => {
              const maybe = legacyFallback({ ...request, ids: unresolved, atomIds: [] })
              if (maybe && typeof maybe.then === "function") {
                throw Object.assign(new Error("async fallback detected without async function or fallbackMode:'async'"), { code: "async_fallback_in_sync_path" })
              }
              if (fbPendingCheck(maybe) || fbIncompleteCheck(maybe, unresolved)) {
                throw Object.assign(new Error("__MIXED_FB_PENDING__"), {
                  code: "__MIXED_FB_PENDING__",
                  fallbackResult: maybe,
                  isIncomplete: !fbPendingCheck(maybe),
                })
              }
              const atomResult = pipeline.eraseById({ targetIds: dedupResolved, fallbackIds: unresolved, ...pipeBase, opId: mixedOpId })
              if (!atomResult.localCommitted) {
                throw Object.assign(new Error("__MIXED_ROLLBACK__"), { code: "__MIXED_ROLLBACK__", atomResult })
              }
              return { fallbackResult: maybe, atomResult }
            })
          } catch (err) {
            if (err?.code === "__MIXED_FB_PENDING__") {
              if (rest.reviewToken) {
                pipeline.invalidateReview(rest.reviewToken, {
                  status: err.fallbackResult?.status === "held" ? "held" : "review_invalid",
                  reason: err.fallbackResult?.error ?? (err.isIncomplete ? "fallback_incomplete" : "fallback_pending"),
                  targetIds: dedupResolved,
                  now,
                })
              }
              const fb = err.fallbackResult
              return {
                mode: "coordinated_pending",
                committed: false,
                result: {
                  status: err.isIncomplete ? "partial" : (fb?.status ?? (fb?.review ? "review" : "pending")),
                  committed: false,
                  fallbackResult: fb,
                  legacyRolledBack: true,
                },
                fallbackResult: fb,
                resolved: dedupResolved,
                unresolved,
              }
            }
            if (err?.code === "__MIXED_ROLLBACK__") {
              if (rest.reviewToken) {
                pipeline.invalidateReview(rest.reviewToken, {
                  status: err.atomResult?.status === "held" ? "held" : "review_invalid",
                  reason: err.atomResult?.heldReason ?? "mixed_rollback",
                  targetIds: dedupResolved,
                  now,
                })
              }
              return {
                mode: "coordinated_pending",
                committed: false,
                result: { ...err.atomResult, committed: false, legacyRolledBack: true },
                atomResult: err.atomResult,
                resolved: dedupResolved,
                unresolved,
              }
            }
            if (rest.reviewToken) {
              pipeline.invalidateReview(rest.reviewToken, { status: "review_invalid", reason: String(err?.message ?? err), targetIds: dedupResolved, now })
            }
            throw err
          }

          finishMixed(syncTxResult.atomResult)
          return {
            mode: "coordinated_mixed",
            committed: true,
            result: { status: syncTxResult.atomResult.status, committed: true, atomResult: syncTxResult.atomResult, fallbackResult: syncTxResult.fallbackResult },
            atomResult: syncTxResult.atomResult,
            fallbackResult: syncTxResult.fallbackResult,
            resolved: dedupResolved,
            unresolved,
          }
        }

        // R1 & C8: Record durable recovery intent WITH full session/askedAt/exclusions/requestContext BEFORE invoking fallback
        const reviewRecRow = rest.reviewToken ? db.query("SELECT asked_at, created_at FROM erase_receipts WHERE op_id = ?").get(rest.reviewToken) : null
        const mixedAskedAt = effAskedAt ?? reviewRecRow?.asked_at ?? reviewRecRow?.created_at ?? null
        const savedRequestContext = {
          // Bind recovery to the same plan even when the original token was invalidated after a lost reply.
          ...(rest.reviewToken || rest.expectedPlanHash || rest.expectedRevisions
            ? { reviewed: { planHash: atomCheck.planHash, revisions: atomCheck.expectedRevisions } }
            : {}),
          erase: Boolean(request.erase),
          ...(effSessionId != null ? { sessionId: effSessionId } : {}),
          ...(rawAsked !== undefined ? { askedAt: rawAsked } : mixedAskedAt != null ? { askedAt: mixedAskedAt } : {}),
          ...(rest.withdrawSources !== undefined ? { withdrawSources: rest.withdrawSources } : {}),
          ...(requestMessageId != null ? { requestMessageId } : {}),
          ...(requestSeq != null ? { requestSeq } : {}),
        }
        const initial = db.transaction(() => {
          // The reservation and durable intent commit together, even across separate Memory connections.
          if (rest.confirm && rest.reviewToken) {
            const reserved = db.query(`INSERT OR IGNORE INTO erase_mixed_confirmations(token, op_id)
              SELECT op_id, ? FROM erase_receipts WHERE op_id = ? AND status = 'review'`).run(mixedOpId, rest.reviewToken)
            if (!reserved.changes) return null
          }
          db.query(`
            INSERT INTO erase_mixed_ops(op_id, atom_targets, fallback_ids, state, held_op_id, session_id, asked_at, no_core_ids, forced_ids, request_context, error, created_at, updated_at)
            VALUES (?, ?, ?, 'in_flight', ?, ?, ?, ?, ?, ?, NULL, ?, ?)
          `).run(
            mixedOpId,
            JSON.stringify(dedupResolved),
            JSON.stringify(unresolved),
            mixedOpId,
            effSessionId,
            mixedAskedAt,
            JSON.stringify([...noCoreWithdrawalAtomIds].sort()),
            JSON.stringify(pipeBase.forcedEraseNoWithdrawIds),
            JSON.stringify(savedRequestContext),
            now,
            now,
          )

          const claim = claimMixed(mixedOpId)
          if (!claim) throw new Error("mixed operation already owned")
          return claim
        }).immediate()
        if (!initial) return duplicate()
        try {
          let fallbackResult
          try {
            fallbackResult = await legacyFallback({
              ...request,
              operationId: mixedOpId,
              ...(request.askedAt == null && mixedAskedAt != null ? { askedAt: mixedAskedAt } : {}),
              ids: unresolved,
              atomIds: [],
            })
          } catch (err) {
            db.query("UPDATE erase_mixed_ops SET state = 'fallback_failed_recovery_needed', error = ?, updated_at = ? WHERE op_id = ?").run(
              String(err?.message ?? err).slice(0, 500),
              Date.now(),
              mixedOpId,
            )
            if (rest.reviewToken) {
              pipeline.invalidateReview(rest.reviewToken, { status: "review_invalid", reason: "fallback_rejected", targetIds: dedupResolved, now })
            }
            throw err
          }

          if (fbPendingCheck(fallbackResult)) {
            db.query("UPDATE erase_mixed_ops SET state = 'aborted_before_commit', error = ?, updated_at = ? WHERE op_id = ?").run(
              String(fallbackResult?.error ?? fallbackResult?.status ?? "pending").slice(0, 500),
              Date.now(),
              mixedOpId,
            )
            if (rest.reviewToken) {
              pipeline.invalidateReview(rest.reviewToken, {
                status: fallbackResult?.status === "held" ? "held" : "review_invalid",
                reason: String(fallbackResult?.error ?? "fallback_pending"),
                targetIds: dedupResolved,
                now,
              })
            }
            return {
              mode: "coordinated_pending",
              committed: false,
              result: { status: fallbackResult?.status ?? (fallbackResult?.review ? "review" : "pending"), committed: false, fallbackResult },
              fallbackResult,
              resolved: dedupResolved,
              unresolved,
            }
          }

          const outcome = db.transaction(() => {
            const atomResult = pipeline.eraseById({ targetIds: dedupResolved, fallbackIds: unresolved, ...pipeBase, askedAt: mixedAskedAt ?? pipeBase.askedAt, opId: mixedOpId })
            const fbIncompleteOnHold = !atomResult.localCommitted && fbIncompleteCheck(fallbackResult, unresolved)
            if (!atomResult.localCommitted) {
              const heldKey = atomResult.opId ?? mixedOpId
              const remainingOnHold = fbIncompleteOnHold ? incompleteFallbackIds(fallbackResult, unresolved) : unresolved
              db.query("UPDATE erase_mixed_ops SET state = ?, fallback_ids = ?, held_op_id = ?, updated_at = ? WHERE op_id = ?").run(
                fbIncompleteOnHold ? "fallback_partial_atom_held" : "fallback_committed_atom_held",
                JSON.stringify(remainingOnHold.length ? remainingOnHold : unresolved),
                heldKey,
                Date.now(),
                mixedOpId,
              )
              return {
                mode: "coordinated_pending",
                committed: false,
                partialLegacyCommitted: true,
                recoveryRequired: true,
                mixedOpId,
                result: {
                  ...atomResult,
                  committed: false,
                  partialLegacyCommitted: true,
                  recoveryRequired: true,
                  mixedOpId,
                },
                atomResult,
                fallbackResult,
                resolved: dedupResolved,
                unresolved,
              }
            }

            const fbIncomplete = fbIncompleteCheck(fallbackResult, unresolved)
            if (fbIncomplete) {
              const remaining = incompleteFallbackIds(fallbackResult, unresolved)
              db.query("UPDATE erase_mixed_ops SET state = 'fallback_failed_recovery_needed', fallback_ids = ?, error = ?, updated_at = ? WHERE op_id = ?").run(
                JSON.stringify(remaining.length ? remaining : unresolved),
                `incomplete:${remaining.join(",")}`,
                Date.now(),
                mixedOpId,
              )
            } else {
              db.query("UPDATE erase_mixed_ops SET state = 'completed', error = NULL, updated_at = ? WHERE op_id = ?").run(Date.now(), mixedOpId)
            }
            const aggStatus = fbIncomplete ? "partial" : atomResult.status
            return {
              mode: "coordinated_mixed",
              committed: !fbIncomplete,
              result: { status: aggStatus, committed: !fbIncomplete, atomResult, fallbackResult },
              atomResult,
              fallbackResult,
              resolved: dedupResolved,
              unresolved,
            }
          }).immediate()
          finishMixed(outcome.atomResult)
          return outcome
        } finally {
          releaseMixed(mixedOpId, initial)
        }
      }

      const result = pipeline.eraseById({ targetIds: dedupResolved, ...pipeBase })
      return { mode: "atom_pipeline", result, resolved: dedupResolved, unresolved: [] }
    } catch (err) {
      invalidateIfConfirm("review_invalid", String(err?.code ?? err?.message ?? "erase_failed"))
      throw err
    }
  }

  return {
    atomStore,
    pipeline,
    importLegacyStore,
    resolveTargetIds,
    erase,
    pendingMixedOps,
    recoverMixedOps,
    runPhysicalCleanup: (opts) => runPhysicalCleanup(atomStore, opts),
  }
}
