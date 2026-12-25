import { eraseMaintenance } from "../store.mjs"
// Single erasure pipeline for erase redesign.
// Replaces per-form text heuristics with one deterministic ID/provenance pipeline:
//   resolve -> closure -> review/held check (including Core snapshot binding) -> atomic tombstone & projection scrub -> durable physical cleanup -> receipt.

import { randomUUID } from "node:crypto"
import { ATOM_STATUS, sha256 } from "./atoms.mjs"
import { computeClosure } from "./provenance.mjs"

function computePlanHash(
  requestedIds,
  withdrawSources,
  closure,
  parentRevisions,
  coreSnapshotHash = null,
  sessionId = null,
  fallbackIds = null,
) {
  const entries = closure.closureIds.map((id) => [id, closure.revisions[id] ?? 0])
  const parents = Object.keys(parentRevisions)
    .sort()
    .map((id) => [id, parentRevisions[id]])
  const normalizedFallback = Array.isArray(fallbackIds) && fallbackIds.length > 0 ? [...new Set(fallbackIds.map(String))].sort() : null
  return sha256(
    JSON.stringify({
      requestedIds,
      withdrawSources: !!withdrawSources,
      entries,
      parents,
      coreSnapshotHash,
      sessionId: sessionId ?? null,
      fallbackIds: normalizedFallback,
    }),
  )
}

function collectParentRevisions(atomStore, closureIds) {
  const out = {}
  for (const id of closureIds) {
    const row = atomStore.getAtomMeta(id)
    if (row?.parent_id && !(row.parent_id in out)) {
      const p = atomStore.getAtomMeta(row.parent_id)
      if (p) out[p.id] = p.revision
    }
  }
  return out
}

const hasTable = (db, name) => !!db.query("SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?").get(name)

/**
 * Crash-recoverable physical cleanup for contentless FTS5, regular FTS5, WAL, and freed SQLite pages.
 * Never swallows WAL checkpoint errors or busy results; keeps jobs pending until WAL + VACUUM succeed.
 */
export function runPhysicalCleanup(atomStoreOrDb, { opId = null, maxJobs = 100 } = {}) {
  const db = atomStoreOrDb?.db ?? atomStoreOrDb
  const qPending = opId
    ? db.query("SELECT * FROM erase_cleanup_jobs WHERE status = 'pending' AND op_id = ? ORDER BY created_at ASC LIMIT ?")
    : db.query("SELECT * FROM erase_cleanup_jobs WHERE status = 'pending' ORDER BY created_at ASC LIMIT ?")

  const jobs = opId ? qPending.all(opId, maxJobs) : qPending.all(maxJobs)
  if (jobs.length === 0) return { completed: 0, pending: 0, errors: [] }

  const errors = []
  let completed = 0
  let pending = 0

  try {
    if (hasTable(db, "chunks_fts") && hasTable(db, "chunks")) {
      db.transaction(() => {
        db.query("INSERT INTO chunks_fts(chunks_fts) VALUES('delete-all')").run()
        const qChunkPage = eraseMaintenance.ftsPage(db)
        const ins = db.query("INSERT INTO chunks_fts(rowid, body) VALUES (?, ?)")
        let lastChunkId = 0
        for (;;) {
          const rows = qChunkPage.all(lastChunkId)
          if (rows.length === 0) break
          for (const row of rows) ins.run(row.id, row.text)
          if (rows.length < 500) break
          lastChunkId = rows.at(-1).id
        }
        db.query("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')").run()
      })()
    }
    if (hasTable(db, "facts_fts")) {
      db.query("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')").run()
      db.query("INSERT INTO facts_fts(facts_fts) VALUES('optimize')").run()
    }
    if (hasTable(db, "episodes_fts")) {
      db.query("INSERT INTO episodes_fts(episodes_fts) VALUES('rebuild')").run()
      db.query("INSERT INTO episodes_fts(episodes_fts) VALUES('optimize')").run()
    }

    // Inspect WAL checkpoint return row directly; busy != 0 or any throw leaves job pending.
    const ck = db.query("PRAGMA wal_checkpoint(TRUNCATE)").get()
    if (ck && Number(ck.busy) !== 0) {
      throw new Error(`wal_checkpoint busy (busy=${ck.busy}, log=${ck.log}, checkpointed=${ck.checkpointed})`)
    }
    db.exec("PRAGMA secure_delete = ON; VACUUM;")

    const doneAt = Date.now()
    const qDone = db.query("UPDATE erase_cleanup_jobs SET status = 'completed', attempts = attempts + 1, last_error = NULL, completed_at = ? WHERE job_id = ?")
    for (const j of jobs) {
      qDone.run(doneAt, j.job_id)
      completed++
    }
  } catch (error) {
    const msg = String(error?.message ?? error).slice(0, 200)
    const qFail = db.query("UPDATE erase_cleanup_jobs SET attempts = attempts + 1, last_error = ? WHERE job_id = ?")
    for (const j of jobs) {
      qFail.run(msg, j.job_id)
      pending++
    }
    errors.push(msg)
  }

  return { completed, pending, errors }
}

export function createErasePipeline(atomStore, { onEraseAtoms = null, onInspectCore = null, onBeforeBuildPlan = null, autoPhysicalCleanup = true } = {}) {
  const db = atomStore.db

  const buildPlan = (targetIds, { withdrawSources = true, forcedEraseNoWithdrawIds = [], maxClosureAtoms, maxSteps, sessionId = null, fallbackIds = null } = {}) => {
    const closure = computeClosure(atomStore, targetIds, { withdrawSources, forcedEraseNoWithdrawIds, maxClosureAtoms, maxSteps })
    const parentRevisions = collectParentRevisions(atomStore, closure.closureIds)
    const coreInfo = typeof onInspectCore === "function" ? onInspectCore(closure) : null
    const coreSnapshotHash = coreInfo?.snapshotHash ?? null
    const planHash = computePlanHash(
      [...new Set(targetIds.filter(Boolean).map(String))].sort(),
      withdrawSources,
      closure,
      parentRevisions,
      coreSnapshotHash,
      sessionId,
      fallbackIds,
    )
    return { closure, parentRevisions, coreInfo, coreSnapshotHash, planHash }
  }

  const stageHeld = ({
    opId,
    targetIds,
    closureIds,
    reason,
    expectedRevisions,
    actualRevisions,
    sessionId = null,
    askedAt = null,
    forcedEraseNoWithdrawIds = [],
    noCoreWithdrawalAtomIds = new Set(),
    withdrawSources = true,
    now,
  }) => {
    const prevReceipt = db.query("SELECT session_id, asked_at, created_at, forced_ids, no_core_ids, withdraw_sources FROM erase_receipts WHERE op_id = ?").get(opId)
    const effSessionId = sessionId ?? prevReceipt?.session_id ?? null
    const effAskedAt = askedAt ?? prevReceipt?.asked_at ?? prevReceipt?.created_at ?? null
    const forcedArr =
      forcedEraseNoWithdrawIds?.length
        ? [...new Set(forcedEraseNoWithdrawIds.map(String))].sort()
        : JSON.parse(prevReceipt?.forced_ids ?? "[]")
    const noCoreArr =
      noCoreWithdrawalAtomIds && (noCoreWithdrawalAtomIds instanceof Set ? noCoreWithdrawalAtomIds.size > 0 : noCoreWithdrawalAtomIds.length > 0)
        ? [...new Set([...noCoreWithdrawalAtomIds].map(String))].sort()
        : JSON.parse(prevReceipt?.no_core_ids ?? "[]")
    const effWithdraw = withdrawSources !== undefined ? (withdrawSources ? 1 : 0) : (prevReceipt?.withdraw_sources ?? 1)
    db.query(`
      INSERT OR REPLACE INTO erase_held(op_id, target_ids, closure_ids, reason, expected_revisions, actual_revisions, session_id, asked_at, forced_ids, no_core_ids, withdraw_sources, status, created_at, resolved_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
    `).run(
      opId,
      JSON.stringify(targetIds),
      JSON.stringify(closureIds),
      reason,
      JSON.stringify(expectedRevisions),
      JSON.stringify(actualRevisions),
      effSessionId,
      effAskedAt,
      JSON.stringify(forcedArr),
      JSON.stringify(noCoreArr),
      effWithdraw,
      now,
    )
    db.query(`
      INSERT OR REPLACE INTO erase_receipts(op_id, requested_ids, erased_ids, kept_ids, status, plan_hash, session_id, asked_at, forced_ids, no_core_ids, withdraw_sources, created_at, committed_at)
      VALUES (?, ?, '[]', '[]', 'held', NULL, ?, ?, ?, ?, ?, ?, NULL)
    `).run(opId, JSON.stringify(targetIds), effSessionId, effAskedAt, JSON.stringify(forcedArr), JSON.stringify(noCoreArr), effWithdraw, now)
  }

  const commitClosure = ({
    opId,
    requestedIds,
    closure,
    actor,
    askedAt,
    sessionId = null,
    noCoreWithdrawalAtomIds = new Set(),
    isHeldResolution = false,
    coreInfo = null,
    now,
  }) => {
    const qMarkTombstone = db.query(`
      INSERT OR IGNORE INTO erase_tombstones(atom_id, op_id, actor, asked_at, erased_at, content_digest)
      VALUES (?, ?, ?, ?, ?, ?)
    `)
    const qScrubAtom = db.query(`
      UPDATE erase_atoms
      SET status = ?, payload = NULL, canonical_hash = NULL, unit_path = NULL, erased_at = ?
      WHERE id = ?
    `)
    const qMarkParentPartial = db.query("UPDATE erase_atoms SET has_erased_child = 1 WHERE id = ?")
    const qDropSevered = db.query("DELETE FROM erase_provenance WHERE src_id = ? AND dst_id = ? AND edge_kind = 'supported_by'")
    const qDropErasedEdges = db.query("DELETE FROM erase_provenance WHERE src_id = ? OR dst_id = ?")

    const erasedIds = []
    for (const id of closure.closureIds) {
      const row = atomStore.getAtomMeta(id)
      if (!row) continue
      const digest = row.canonical_hash ? sha256(`tombstone:${id}:${row.canonical_hash}`) : null
      qMarkTombstone.run(id, opId, actor, askedAt ?? null, now, digest)
      qScrubAtom.run(ATOM_STATUS.ERASED, now, id)
      if (row.parent_id && !closure.closureIds.includes(row.parent_id)) {
        qMarkParentPartial.run(row.parent_id)
      }
      erasedIds.push(id)
    }

    for (const { srcId, dstId } of closure.severedSupports) {
      qDropSevered.run(srcId, dstId)
    }
    for (const id of erasedIds) {
      qDropErasedEdges.run(id, id)
    }

    let projectionResult = null
    if (typeof onEraseAtoms === "function" && (erasedIds.length > 0 || closure.severedSupports.length > 0)) {
      projectionResult = onEraseAtoms(erasedIds, {
        opId,
        actor,
        askedAt,
        sessionId,
        now,
        severedSupports: closure.severedSupports,
        compromisedRoots: closure.compromisedRoots,
        noCoreWithdrawalAtomIds,
        isHeldResolution,
        currentCoreInfo: coreInfo,
      })
    }

    const cleanupJobId = `cln_${randomUUID().replaceAll("-", "")}`
    db.query(`
      INSERT INTO erase_cleanup_jobs(job_id, op_id, kind, status, attempts, last_error, created_at, completed_at)
      VALUES (?, ?, 'physical_scrub', 'pending', 0, NULL, ?, NULL)
    `).run(cleanupJobId, opId, now)

    const withdrawalNs = projectionResult?.coreWithdrawalNs ?? []
    if (withdrawalNs.length > 0) {
      const qInsOb = db.query("INSERT OR IGNORE INTO erase_core_obligations(op_id, withdrawal_n) VALUES (?, ?)")
      for (const wn of withdrawalNs) qInsOb.run(opId, wn)
    }

    let outstandingCore = 0
    if (hasTable(db, "core_withdrawals")) {
      outstandingCore =
        db
          .query(
            "SELECT COUNT(*) AS n FROM erase_core_obligations o JOIN core_withdrawals w ON w.n = o.withdrawal_n WHERE o.op_id = ? AND w.sent_at IS NULL",
          )
          .get(opId)?.n ?? 0
    }

    const status = outstandingCore > 0 ? "committed_pending_core" : "committed"

    db.query(`
      INSERT OR REPLACE INTO erase_receipts(op_id, requested_ids, erased_ids, kept_ids, status, plan_hash, session_id, asked_at, created_at, committed_at)
      VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
    `).run(opId, JSON.stringify(requestedIds), JSON.stringify(erasedIds), JSON.stringify(closure.stillKeptIds), status, sessionId ?? null, askedAt ?? null, now, now)

    return {
      status,
      localCommitted: true,
      crossComponentComplete: outstandingCore === 0,
      coreWithdrawalsQueued: projectionResult?.coreWithdrawalsQueued ?? 0,
      outstandingCoreWithdrawals: outstandingCore,
      cleanupJobId,
      opId,
      erasedIds,
      goesWithIds: closure.goesWithIds,
      keptIds: closure.stillKeptIds,
    }
  }

  /**
   * Prepare a review snapshot bound by `planHash` (requested IDs + policy + closure revisions + parents + live Core snapshot).
   */
  const planErase = ({
    targetIds = [],
    withdrawSources = true,
    forcedEraseNoWithdrawIds = [],
    noCoreWithdrawalAtomIds = new Set(),
    fallbackIds = null,
    maxClosureAtoms,
    maxSteps,
    sessionId = null,
    askedAt = null,
    opId = `op_${randomUUID().replaceAll("-", "")}`,
    now = Date.now(),
  }) => {
    const requested = [...new Set(targetIds.filter(Boolean).map(String))].sort()
    const normalizedFallback = Array.isArray(fallbackIds) && fallbackIds.length > 0 ? [...new Set(fallbackIds.map(String))].sort() : null
    const forcedArr = [...new Set((forcedEraseNoWithdrawIds ?? []).filter(Boolean).map(String))].sort()
    const noCoreArr = [...new Set([...(noCoreWithdrawalAtomIds ?? [])].filter(Boolean).map(String))].sort()
    return atomStore.immediateTx(() => {
      if (typeof onBeforeBuildPlan === "function") {
        onBeforeBuildPlan({ targetIds: requested, forcedIds: forcedArr, sessionId, isHeldResolution: false, now })
      }
      const { closure, parentRevisions, coreInfo, coreSnapshotHash, planHash } = buildPlan(requested, {
        withdrawSources,
        forcedEraseNoWithdrawIds: forcedArr,
        maxClosureAtoms,
        maxSteps,
        sessionId,
        fallbackIds: normalizedFallback,
      })
      if (coreInfo?.unreadable || coreInfo?.unboundCoreLocation) {
        throw Object.assign(new Error(`Core's conversations could not be planned (${coreInfo.error ?? coreInfo.unboundCoreLocation ?? "unreadable"})`), {
          code: "erase_not_plannable",
        })
      }
      const expectedRevisions = { ...closure.revisions, ...parentRevisions }

      db.query(`
        INSERT OR REPLACE INTO erase_receipts(op_id, requested_ids, erased_ids, kept_ids, status, plan_hash, core_snapshot_hash, session_id, asked_at, fallback_ids, forced_ids, no_core_ids, withdraw_sources, created_at, committed_at)
        VALUES (?, ?, '[]', ?, 'review', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
      `).run(
        opId,
        JSON.stringify(requested),
        JSON.stringify(closure.stillKeptIds),
        planHash,
        coreSnapshotHash,
        sessionId ?? null,
        askedAt ?? null,
        normalizedFallback ? JSON.stringify(normalizedFallback) : null,
        JSON.stringify(forcedArr),
        JSON.stringify(noCoreArr),
        withdrawSources ? 1 : 0,
        now,
      )

      return {
        status: "review",
        opId,
        reviewToken: opId,
        planHash,
        expectedRevisions,
        targetIds: requested,
        closureIds: closure.closureIds,
        goesWithIds: closure.goesWithIds,
        stillKeptIds: closure.stillKeptIds,
        ...(coreInfo?.wholeMessageWithdrawals?.length ? { wholeMessageWithdrawals: coreInfo.wholeMessageWithdrawals } : {}),
      }
    })
  }

  /**
   * Resolve a previously held erase operation through the same single pipeline.
   * Expands superseded parent roots across ALL atoms in the closure.
   */
  const resolveHeld = ({
    opId,
    decision = "erase_all",
    actor = "user",
    askedAt = null,
    sessionId = null,
    now = Date.now(),
    withdrawSources = true,
    forcedEraseNoWithdrawIds = [],
    noCoreWithdrawalAtomIds = new Set(),
    maxClosureAtoms,
    maxSteps,
  }) => {
    const out = atomStore.immediateTx(() => {
      const held = db.query("SELECT * FROM erase_held WHERE op_id = ?").get(opId)
      if (!held) return { status: "missing", opId }
      if (held.status !== "pending") return { status: "already_resolved", opId, resolution: held.status }

      const effSessionId = sessionId ?? held.session_id ?? null
      const effAskedAt = held.asked_at ?? held.created_at ?? askedAt ?? null
      const effForcedIds = [
        ...new Set([...(forcedEraseNoWithdrawIds ?? []), ...JSON.parse(held.forced_ids ?? "[]")].filter(Boolean).map(String)),
      ].sort()
      const effNoCore = new Set([...(noCoreWithdrawalAtomIds ?? []), ...JSON.parse(held.no_core_ids ?? "[]")].filter(Boolean).map(String))
      const effWithdrawSources = held.withdraw_sources !== undefined && held.withdraw_sources !== null ? !!held.withdraw_sources : withdrawSources

      if (decision === "keep") {
        db.query("UPDATE erase_held SET status = 'resolved_keep', resolved_at = ? WHERE op_id = ?").run(now, opId)
        db.query("UPDATE erase_receipts SET status = 'kept', committed_at = ? WHERE op_id = ?").run(now, opId)
        return { status: "kept", opId, erasedIds: [] }
      }

      if (decision !== "erase_all") {
        throw new Error(`unsupported held decision: ${decision}`)
      }

      const targetIds = JSON.parse(held.target_ids)
      if (typeof onBeforeBuildPlan === "function") {
        onBeforeBuildPlan({ targetIds, forcedIds: effForcedIds, sessionId: effSessionId, isHeldResolution: true, now })
      }
      const initial = buildPlan(targetIds, {
        withdrawSources: effWithdrawSources,
        forcedEraseNoWithdrawIds: effForcedIds,
        maxClosureAtoms,
        maxSteps,
        sessionId: effSessionId,
      })
      if (initial.coreInfo?.unreadable) {
        return {
          status: "held",
          opId,
          heldReason: "core_unreadable",
          localCommitted: false,
          targetIds,
        }
      }

      const expandedTargets = new Set(targetIds)
      for (const cid of initial.closure.closureIds) {
        const row = atomStore.getAtomMeta(cid)
        if (row?.parent_id) {
          const p = atomStore.getAtomMeta(row.parent_id)
          if (p && (p.status === ATOM_STATUS.SUPERSEDED || p.superseded_by || held.reason === "core_message_changed")) expandedTargets.add(p.id)
        }
      }

      if (typeof onBeforeBuildPlan === "function") {
        onBeforeBuildPlan({ targetIds: [...expandedTargets], forcedIds: effForcedIds, sessionId: effSessionId, isHeldResolution: true, now })
      }
      const resolvedPlan = buildPlan([...expandedTargets], {
        withdrawSources: effWithdrawSources,
        forcedEraseNoWithdrawIds: effForcedIds,
        maxClosureAtoms,
        maxSteps,
        sessionId: effSessionId,
      })
      if (resolvedPlan.coreInfo?.unreadable || resolvedPlan.coreInfo?.unboundCoreLocation) {
        return {
          status: "held",
          opId,
          heldReason: resolvedPlan.coreInfo?.unboundCoreLocation ? "unbound_core_location" : "core_unreadable",
          localCommitted: false,
          targetIds,
        }
      }
      db.query("UPDATE erase_held SET status = 'resolved_erase_all', resolved_at = ? WHERE op_id = ?").run(now, opId)
      return commitClosure({
        opId,
        requestedIds: targetIds,
        closure: resolvedPlan.closure,
        actor,
        askedAt: effAskedAt,
        sessionId: effSessionId,
        noCoreWithdrawalAtomIds: effNoCore,
        isHeldResolution: true,
        coreInfo: resolvedPlan.coreInfo,
        now,
      })
    })

    if (out.localCommitted && autoPhysicalCleanup && !db.inTransaction) {
      const clean = runPhysicalCleanup(atomStore, { opId: out.opId })
      out.physicalCleanup = clean.pending === 0 && clean.errors.length === 0 ? "completed" : "pending"
    }
    return out
  }

  /**
   * Single unified erase-by-ID entry point.
   */
  const eraseById = (request = {}) => {
    const {
      targetIds = [],
      withdrawSources = true,
      requireReview = false,
      confirm = false,
      reviewToken = null,
      expectedPlanHash = null,
      expectedRevisions = null,
      resolveHeldDecision = null,
      heldOpId = null,
      maxClosureAtoms,
      maxSteps,
      actor = "user",
      sessionId = null,
      askedAt = null,
      noCoreWithdrawalAtomIds = new Set(),
      forcedEraseNoWithdrawIds = [],
      fallbackIds = null,
      opId = `op_${randomUUID().replaceAll("-", "")}`,
      now = Date.now(),
    } = request

    if (resolveHeldDecision && heldOpId) {
      return resolveHeld({
        opId: heldOpId,
        decision: resolveHeldDecision,
        actor,
        askedAt,
        sessionId,
        now,
        withdrawSources,
        forcedEraseNoWithdrawIds,
        noCoreWithdrawalAtomIds,
        maxClosureAtoms,
        maxSteps,
      })
    }

    const requested = [...new Set(targetIds.filter(Boolean).map(String))].sort()
    const normalizedFallback = Array.isArray(fallbackIds) && fallbackIds.length > 0 ? [...new Set(fallbackIds.map(String))].sort() : null
    if (requireReview && !confirm) {
      return planErase({
        targetIds: requested,
        withdrawSources,
        forcedEraseNoWithdrawIds,
        noCoreWithdrawalAtomIds,
        fallbackIds: normalizedFallback,
        maxClosureAtoms,
        maxSteps,
        sessionId,
        askedAt,
        opId,
        now,
      })
    }

    if (requireReview && confirm && !reviewToken) {
      return {
        status: "review_required",
        error: "review_token_required",
        targetIds: requested,
      }
    }

    let out
    try {
      out = atomStore.immediateTx(() => {
        const reviewRow = reviewToken ? db.query("SELECT * FROM erase_receipts WHERE op_id = ? AND status = 'review'").get(reviewToken) : null
        const effectiveSessionId = sessionId ?? null
        const effectiveAskedAt = reviewRow ? (reviewRow.asked_at ?? reviewRow.created_at ?? null) : (askedAt ?? null)
        if (typeof onBeforeBuildPlan === "function") {
          const extraKeptIds = reviewRow ? JSON.parse(reviewRow.kept_ids ?? "[]") : []
          onBeforeBuildPlan({ targetIds: requested, extraIds: extraKeptIds, forcedIds: forcedEraseNoWithdrawIds, sessionId: effectiveSessionId, isHeldResolution: false, now })
        }
        const { closure, parentRevisions, coreInfo, coreSnapshotHash, planHash } = buildPlan(requested, {
          withdrawSources,
          forcedEraseNoWithdrawIds,
          maxClosureAtoms,
          maxSteps,
          sessionId: effectiveSessionId,
          fallbackIds: normalizedFallback,
        })
        if (coreInfo?.unreadable || coreInfo?.unboundCoreLocation) {
          const heldId = reviewToken ?? opId
          const heldReason = coreInfo?.unboundCoreLocation ? "unbound_core_location" : "core_unreadable"
          if (reviewRow) {
            stageHeld({
              opId: heldId,
              targetIds: requested,
              closureIds: closure.closureIds,
              reason: heldReason,
              expectedRevisions: expectedRevisions ?? {},
              actualRevisions: { ...closure.revisions, ...parentRevisions },
              sessionId: effectiveSessionId,
              askedAt: effectiveAskedAt,
              forcedEraseNoWithdrawIds,
              noCoreWithdrawalAtomIds,
              withdrawSources,
              now,
            })
          }
          return {
            status: "held",
            opId: heldId,
            heldReason,
            targetIds: requested,
            closureIds: closure.closureIds,
          }
        }
        const actualRevisions = { ...closure.revisions, ...parentRevisions }

        if (requireReview || reviewToken || expectedPlanHash || expectedRevisions) {
          if (reviewToken && !reviewRow) {
            return {
              status: "review_invalid",
              error: "review_token_not_found_or_consumed",
              reviewToken,
              targetIds: requested,
            }
          }
          if (reviewRow && (reviewRow.session_id ?? null) !== effectiveSessionId) {
            db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return {
              status: "review_invalid",
              error: "review_session_mismatch",
              reviewToken,
              targetIds: requested,
            }
          }
          if (reviewRow && (reviewRow.requested_ids !== JSON.stringify(requested) || (reviewRow.fallback_ids ?? null) !== (normalizedFallback ? JSON.stringify(normalizedFallback) : null))) {
            db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return {
              status: "review_invalid",
              error: "review_token_target_mismatch",
              reviewToken,
              targetIds: requested,
            }
          }
          if (reviewRow && expectedPlanHash && expectedPlanHash !== reviewRow.plan_hash) {
            db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return {
              status: "review_invalid",
              error: "expected_plan_hash_mismatch",
              reviewToken,
              targetIds: requested,
            }
          }

          const storedHash = reviewRow?.plan_hash ?? expectedPlanHash ?? null
          const revisionMismatch =
            expectedRevisions &&
            Object.entries(expectedRevisions).some(([id, rev]) => actualRevisions[id] !== undefined && actualRevisions[id] !== rev)
          const unreviewedSuperseded =
            !reviewRow &&
            (Object.keys(parentRevisions).some((pid) => atomStore.getAtomMeta(pid)?.status === ATOM_STATUS.SUPERSEDED) ||
              requested.some((tid) => atomStore.getAtomMeta(tid)?.status === ATOM_STATUS.SUPERSEDED))

          if ((storedHash && planHash !== storedHash) || revisionMismatch || unreviewedSuperseded) {
            const heldId = reviewToken ?? opId
            const coreChanged = !!(reviewRow && reviewRow.core_snapshot_hash !== null && coreSnapshotHash !== reviewRow.core_snapshot_hash)
            const heldReason =
              coreChanged
                ? "core_message_changed"
                : unreviewedSuperseded ||
                    Object.keys(parentRevisions).some((pid) => atomStore.getAtomMeta(pid)?.status === ATOM_STATUS.SUPERSEDED)
                  ? "atom_superseded"
                  : "review_stale"
            stageHeld({
              opId: heldId,
              targetIds: requested,
              closureIds: closure.closureIds,
              reason: heldReason,
              expectedRevisions: expectedRevisions ?? {},
              actualRevisions,
              sessionId: effectiveSessionId,
              askedAt: effectiveAskedAt,
              forcedEraseNoWithdrawIds,
              noCoreWithdrawalAtomIds,
              withdrawSources,
              now,
            })
            return {
              status: "held",
              opId: heldId,
              heldReason,
              targetIds: requested,
              closureIds: closure.closureIds,
              stillKeptIds: closure.stillKeptIds,
            }
          }
        }

        return commitClosure({
          opId: reviewToken ?? opId,
          requestedIds: requested,
          closure,
          actor,
          askedAt: effectiveAskedAt,
          sessionId: effectiveSessionId,
          noCoreWithdrawalAtomIds,
          coreInfo,
          now,
        })
      })
    } catch (err) {
      if (reviewToken) {
        try {
          db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
        } catch {}
      }
      throw err
    }

    if (out.localCommitted && autoPhysicalCleanup && !db.inTransaction) {
      const clean = runPhysicalCleanup(atomStore, { opId: out.opId })
      out.physicalCleanup = clean.pending === 0 && clean.errors.length === 0 ? "completed" : "pending"
    }
    return out
  }

  /**
   * Reconcile receipt completion from outstanding Core withdrawal obligations and physical cleanup jobs.
   */
  const reconcileReceiptStatus = (opId) => {
    const rec = db.query("SELECT * FROM erase_receipts WHERE op_id = ?").get(opId)
    if (!rec) return null
    const pendingCore = hasTable(db, "core_withdrawals")
      ? db
          .query(
            "SELECT COUNT(*) AS n FROM erase_core_obligations o JOIN core_withdrawals w ON w.n = o.withdrawal_n WHERE o.op_id = ? AND w.sent_at IS NULL",
          )
          .get(opId)?.n ?? 0
      : 0
    const pendingCleanup = db.query("SELECT COUNT(*) AS n FROM erase_cleanup_jobs WHERE op_id = ? AND status = 'pending'").get(opId)?.n ?? 0
    const complete = (rec.status === "committed" || rec.status === "committed_pending_core" || rec.status === "completed") && pendingCore === 0 && pendingCleanup === 0
    if (complete && rec.status === "committed_pending_core") {
      db.query("UPDATE erase_receipts SET status = 'committed' WHERE op_id = ?").run(opId)
    }
    return {
      opId,
      status: complete ? "committed" : rec.status,
      crossComponentComplete: pendingCore === 0,
      outstandingCoreWithdrawals: pendingCore,
      pendingPhysicalCleanups: pendingCleanup,
    }
  }

  const getHeld = (opId = null) =>
    opId
      ? (db.query("SELECT * FROM erase_held WHERE op_id = ?").get(opId) ?? null)
      : db.query("SELECT * FROM erase_held WHERE status = 'pending' ORDER BY created_at ASC").all()

  const getReceipt = (opId) => db.query("SELECT * FROM erase_receipts WHERE op_id = ?").get(opId) ?? null
  const pendingPhysicalCleanups = () => db.query("SELECT * FROM erase_cleanup_jobs WHERE status = 'pending' ORDER BY created_at ASC").all()

  /**
   * Validate review state before mixed execution; invalidates/holds failing tokens so they cannot be reused cleanly.
   */
  const validateReview = ({
    targetIds = [],
    withdrawSources = true,
    forcedEraseNoWithdrawIds = [],
    noCoreWithdrawalAtomIds = new Set(),
    fallbackIds = null,
    requireReview = false,
    reviewToken = null,
    expectedPlanHash = null,
    expectedRevisions = null,
    sessionId = null,
    consumeOnFailure = true,
    opId = `op_${randomUUID().replaceAll("-", "")}`,
    now = Date.now(),
    maxClosureAtoms,
    maxSteps,
  } = {}) => {
    const requested = [...new Set(targetIds.filter(Boolean).map(String))].sort()
    const normalizedFallback = Array.isArray(fallbackIds) && fallbackIds.length > 0 ? [...new Set(fallbackIds.map(String))].sort() : null
    if (requireReview && !reviewToken) return { ok: false, status: "review_required", error: "review_token_required" }
    const effectiveSessionId = sessionId ?? null
    try {
      return atomStore.immediateTx(() => {
        const reviewRow = reviewToken ? db.query("SELECT * FROM erase_receipts WHERE op_id = ? AND status = 'review'").get(reviewToken) : null
        if (typeof onBeforeBuildPlan === "function") {
          const extraKeptIds = reviewRow ? JSON.parse(reviewRow.kept_ids ?? "[]") : []
          onBeforeBuildPlan({ targetIds: requested, extraIds: extraKeptIds, forcedIds: forcedEraseNoWithdrawIds, sessionId: effectiveSessionId, isHeldResolution: false, now })
        }
        const { closure, parentRevisions, coreInfo, coreSnapshotHash, planHash } = buildPlan(requested, {
          withdrawSources,
          forcedEraseNoWithdrawIds,
          maxClosureAtoms,
          maxSteps,
          sessionId: effectiveSessionId,
          fallbackIds: normalizedFallback,
        })
        const actualRevisions = { ...closure.revisions, ...parentRevisions }
        if (coreInfo?.unreadable || coreInfo?.unboundCoreLocation) {
          const heldReason = coreInfo?.unboundCoreLocation ? "unbound_core_location" : "core_unreadable"
          if (consumeOnFailure && reviewRow) {
            stageHeld({
              opId: reviewToken,
              targetIds: requested,
              closureIds: closure.closureIds,
              reason: heldReason,
              expectedRevisions: expectedRevisions ?? {},
              actualRevisions,
              sessionId: effectiveSessionId,
              askedAt: reviewRow?.asked_at ?? reviewRow?.created_at ?? null,
              forcedEraseNoWithdrawIds,
              noCoreWithdrawalAtomIds,
              withdrawSources,
              now,
            })
          }
          return { ok: false, status: "held", heldReason }
        }
        if (requireReview || reviewToken || expectedPlanHash || expectedRevisions) {
          if (reviewToken && !reviewRow) return { ok: false, status: "review_invalid", error: "review_token_not_found_or_consumed" }
          if (reviewRow && (reviewRow.session_id ?? null) !== effectiveSessionId) {
            if (consumeOnFailure) db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return { ok: false, status: "review_invalid", error: "review_session_mismatch" }
          }
          if (reviewRow && (reviewRow.requested_ids !== JSON.stringify(requested) || (reviewRow.fallback_ids ?? null) !== (normalizedFallback ? JSON.stringify(normalizedFallback) : null))) {
            if (consumeOnFailure) db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return { ok: false, status: "review_invalid", error: "review_token_target_mismatch" }
          }
          if (reviewRow && expectedPlanHash && expectedPlanHash !== reviewRow.plan_hash) {
            if (consumeOnFailure) db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
            return { ok: false, status: "review_invalid", error: "expected_plan_hash_mismatch" }
          }
          const storedHash = reviewRow?.plan_hash ?? expectedPlanHash ?? null
          const revisionMismatch =
            expectedRevisions &&
            Object.entries(expectedRevisions).some(([id, rev]) => actualRevisions[id] !== undefined && actualRevisions[id] !== rev)
          const unreviewedSuperseded =
            !reviewRow &&
            (Object.keys(parentRevisions).some((pid) => atomStore.getAtomMeta(pid)?.status === ATOM_STATUS.SUPERSEDED) ||
              requested.some((tid) => atomStore.getAtomMeta(tid)?.status === ATOM_STATUS.SUPERSEDED))
          if ((storedHash && planHash !== storedHash) || revisionMismatch || unreviewedSuperseded) {
            const heldReason =
              reviewRow && coreSnapshotHash !== reviewRow.core_snapshot_hash
                ? "core_message_changed"
                : unreviewedSuperseded ||
                    Object.keys(parentRevisions).some((pid) => atomStore.getAtomMeta(pid)?.status === ATOM_STATUS.SUPERSEDED)
                  ? "atom_superseded"
                  : "review_stale"
            if (consumeOnFailure) {
              stageHeld({
                opId: reviewToken ?? opId,
                targetIds: requested,
                closureIds: closure.closureIds,
                reason: heldReason,
                expectedRevisions: expectedRevisions ?? {},
                actualRevisions,
                sessionId: effectiveSessionId,
                askedAt: reviewRow?.asked_at ?? reviewRow?.created_at ?? null,
                forcedEraseNoWithdrawIds,
                noCoreWithdrawalAtomIds,
                withdrawSources,
                now,
              })
            }
            return { ok: false, status: "held", heldReason }
          }
        }
        return { ok: true, status: "valid", planHash, expectedRevisions: actualRevisions }
      })
    } catch (err) {
      if (consumeOnFailure && reviewToken) {
        try {
          db.query("UPDATE erase_receipts SET status = 'review_invalid' WHERE op_id = ? AND status = 'review'").run(reviewToken)
        } catch {}
      }
      throw err
    }
  }

  const invalidateReview = (reviewToken, { status = "review_invalid", reason = "confirmation_failed", targetIds = [], now = Date.now() } = {}) => {
    if (!reviewToken) return
    atomStore.immediateTx(() => {
      const rec = db.query("SELECT * FROM erase_receipts WHERE op_id = ?").get(reviewToken)
      if (!rec || rec.status !== "review") return
      if (status === "held") {
        stageHeld({
          opId: reviewToken,
          targetIds: targetIds.length ? targetIds : JSON.parse(rec.requested_ids ?? "[]"),
          closureIds: [],
          reason,
          expectedRevisions: {},
          actualRevisions: {},
          sessionId: rec.session_id ?? null,
          askedAt: rec.asked_at ?? rec.created_at ?? null,
          now,
        })
      } else {
        db.query("UPDATE erase_receipts SET status = ? WHERE op_id = ? AND status = 'review'").run(status, reviewToken)
      }
    })
  }

  return {
    planErase,
    validateReview,
    invalidateReview,
    eraseById,
    resolveHeld,
    reconcileReceiptStatus,
    getHeld,
    getReceipt,
    pendingPhysicalCleanups,
    runPhysicalCleanup: (opts) => runPhysicalCleanup(atomStore, opts),
  }
}
