// Pure provenance/ID closure engine for erase redesign.
// Zero text parsing, zero regex heuristics, zero substring matching.
// Uses keyset-paged `.all()` chunks so bounded early aborts never leave `bun:sqlite` iterators open.

import { ATOM_STATUS, EDGE_KIND } from "./atoms.mjs"

export const DEFAULT_MAX_CLOSURE_ATOMS = 50_000
export const DEFAULT_MAX_STEPS = 250_000
const EDGE_PAGE_SIZE = 512

function eachRow(stmt, args, fn) {
  let lastRowId = 0
  for (;;) {
    const page = stmt.all(...args, lastRowId, EDGE_PAGE_SIZE)
    if (page.length === 0) break
    for (const row of page) fn(row)
    if (page.length < EDGE_PAGE_SIZE) break
    lastRowId = page.at(-1)._rid
  }
}

/**
 * Compute the exact fixed-point erasure closure for `targetIds`.
 */
export function computeClosure(
  atomStore,
  targetIds,
  { withdrawSources = true, forcedEraseNoWithdrawIds = [], maxClosureAtoms = DEFAULT_MAX_CLOSURE_ATOMS, maxSteps = DEFAULT_MAX_STEPS } = {},
) {
  if (!Number.isInteger(maxClosureAtoms) || maxClosureAtoms < 1) {
    throw new RangeError(`invalid maxClosureAtoms bound: ${maxClosureAtoms}`)
  }
  if (!Number.isInteger(maxSteps) || maxSteps < 1) {
    throw new RangeError(`invalid maxSteps bound: ${maxSteps}`)
  }

  const db = atomStore.db
  const requested = new Set((targetIds ?? []).filter(Boolean).map(String))
  const forced = new Set((forcedEraseNoWithdrawIds ?? []).filter(Boolean).map(String))
  if (requested.size === 0 && forced.size === 0) {
    return { seedIds: [], closureIds: [], goesWithIds: [], stillKeptIds: [], severedSupports: [], compromisedRoots: [], revisions: {} }
  }

  const qByDst = db.query("SELECT rowid AS _rid, src_id, edge_kind FROM erase_provenance WHERE dst_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?")
  const qBySrc = db.query("SELECT rowid AS _rid, dst_id, edge_kind FROM erase_provenance WHERE src_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?")
  const qSupportsOf = db.query("SELECT rowid AS _rid, dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?")
  const qChildren = db.query("SELECT rowid AS _rid, id FROM erase_atoms WHERE parent_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?")

  const metaCache = new Map()
  const metaOf = (id) => {
    if (metaCache.has(id)) return metaCache.get(id)
    const row = atomStore.getAtomMeta(id)
    metaCache.set(id, row)
    return row
  }

  let steps = 0
  const tick = () => {
    if (++steps > maxSteps) {
      throw Object.assign(new Error(`provenance closure exceeded step bound (${maxSteps})`), { code: "erase_work_bound_exceeded" })
    }
  }

  const closure = new Set()
  const hardSupersedeQueue = []
  const queue = []

  const enqueue = (id, { propagateSupersedes = true } = {}) => {
    tick()
    if (!id || closure.has(id)) return
    const row = metaOf(id)
    if (!row) return
    if (closure.size >= maxClosureAtoms) {
      throw Object.assign(new Error(`provenance closure exceeded atom bound (${maxClosureAtoms})`), { code: "erase_work_bound_exceeded" })
    }
    closure.add(id)
    queue.push(id)
    if (propagateSupersedes) hardSupersedeQueue.push(id)
  }

  for (const id of requested) enqueue(id, { propagateSupersedes: true })

  // Seed expansion: collect version/fork lineage of requested fact atoms, then withdraw non-tool source utterances.
  if (withdrawSources) {
    const factLineage = new Set()
    const factQueue = [...requested].filter((id) => {
      const r = metaOf(id)
      return r && (r.kind === "fact" || r.kind === "legacy_fact")
    })
    for (const fid of factQueue) factLineage.add(fid)

    while (factQueue.length > 0) {
      const fid = factQueue.shift()
      tick()
      eachRow(qBySrc, [fid], (edge) => {
        tick()
        if ((edge.edge_kind === EDGE_KIND.SUPERSEDES || edge.edge_kind === EDGE_KIND.FORK_COPY) && !factLineage.has(edge.dst_id)) {
          factLineage.add(edge.dst_id)
          factQueue.push(edge.dst_id)
        }
      })
      eachRow(qByDst, [fid], (edge) => {
        tick()
        if ((edge.edge_kind === EDGE_KIND.SUPERSEDES || edge.edge_kind === EDGE_KIND.FORK_COPY) && !factLineage.has(edge.src_id)) {
          factLineage.add(edge.src_id)
          factQueue.push(edge.src_id)
        }
      })
    }

    for (const fid of factLineage) {
      enqueue(fid, { propagateSupersedes: true })
      eachRow(qBySrc, [fid], (edge) => {
        tick()
        if (edge.edge_kind !== EDGE_KIND.SUPPORTED_BY && edge.edge_kind !== EDGE_KIND.DERIVED_FROM) return
        const srcMeta = metaOf(edge.dst_id)
        if (!srcMeta || srcMeta.role === "tool") return
        enqueue(edge.dst_id, { propagateSupersedes: true })
      })
    }
  }

  // Request-derived atoms / facts are unconditionally forced into the erasure closure
  // without withdrawing unrelated external non-request sources (DELETION §59, §62).
  for (const fid of forced) {
    enqueue(fid, { propagateSupersedes: true })
  }

  const seedIds = [...closure].sort()
  const supportCandidates = new Set()
  const compromisedRoots = new Set()
  const propagateSupersedesSet = new Set(hardSupersedeQueue)

  const inspectRootDependents = (parentId) => {
    if (!parentId || compromisedRoots.has(parentId)) return
    compromisedRoots.add(parentId)
    eachRow(qByDst, [parentId], (edge) => {
      tick()
      if (edge.edge_kind === EDGE_KIND.DERIVED_FROM) {
        enqueue(edge.src_id, { propagateSupersedes: true })
      } else if (edge.edge_kind === EDGE_KIND.SUPPORTED_BY) {
        supportCandidates.add(edge.src_id)
      }
    })
  }

  const findUngroundedCandidates = () => {
    const nodes = new Set()
    const scanQ = [...supportCandidates]
    while (scanQ.length > 0) {
      const nid = scanQ.shift()
      tick()
      if (nodes.has(nid)) continue
      nodes.add(nid)
      eachRow(qSupportsOf, [nid, EDGE_KIND.SUPPORTED_BY], (sup) => {
        tick()
        if (!nodes.has(sup.dst_id)) scanQ.push(sup.dst_id)
      })
      eachRow(qByDst, [nid], (dep) => {
        tick()
        if (dep.edge_kind === EDGE_KIND.SUPPORTED_BY && !nodes.has(dep.src_id)) {
          supportCandidates.add(dep.src_id)
          scanQ.push(dep.src_id)
        }
      })
    }

    const dependentsOf = new Map()
    const grounded = new Set()
    const work = []

    for (const nid of nodes) {
      tick()
      if (closure.has(nid) || compromisedRoots.has(nid) || atomStore.isTombstoned(nid)) continue
      const row = metaOf(nid)
      if (!row || row.status === ATOM_STATUS.ERASED) continue

      let supCount = 0
      eachRow(qSupportsOf, [nid, EDGE_KIND.SUPPORTED_BY], (sup) => {
        tick()
        supCount++
        let list = dependentsOf.get(sup.dst_id)
        if (!list) {
          list = []
          dependentsOf.set(sup.dst_id, list)
        }
        list.push(nid)
      })

      if (supCount === 0) {
        grounded.add(nid)
        work.push(nid)
      }
    }

    while (work.length > 0) {
      const g = work.shift()
      tick()
      for (const dep of dependentsOf.get(g) ?? []) {
        tick()
        if (grounded.has(dep) || closure.has(dep) || compromisedRoots.has(dep) || atomStore.isTombstoned(dep)) continue
        const row = metaOf(dep)
        if (!row || row.status === ATOM_STATUS.ERASED) continue
        grounded.add(dep)
        work.push(dep)
      }
    }

    const ungrounded = []
    for (const candId of supportCandidates) {
      if (!closure.has(candId) && !grounded.has(candId)) ungrounded.push(candId)
    }
    return ungrounded
  }

  while (queue.length > 0) {
    const id = queue.shift()
    const allowSup = propagateSupersedesSet.has(id)
    const row = metaOf(id)
    if (row?.parent_id && !closure.has(row.parent_id)) {
      inspectRootDependents(row.parent_id)
    }

    eachRow(qChildren, [id], (child) => {
      tick()
      propagateSupersedesSet.add(child.id)
      enqueue(child.id, { propagateSupersedes: true })
    })
    eachRow(qByDst, [id], (edge) => {
      tick()
      if (
        edge.edge_kind === EDGE_KIND.CONTAINS ||
        edge.edge_kind === EDGE_KIND.FORK_COPY ||
        edge.edge_kind === EDGE_KIND.DERIVED_FROM
      ) {
        propagateSupersedesSet.add(edge.src_id)
        enqueue(edge.src_id, { propagateSupersedes: true })
      } else if (edge.edge_kind === EDGE_KIND.SUPERSEDES && allowSup) {
        propagateSupersedesSet.add(edge.src_id)
        enqueue(edge.src_id, { propagateSupersedes: true })
      } else if (edge.edge_kind === EDGE_KIND.SUPPORTED_BY) {
        supportCandidates.add(edge.src_id)
      }
    })

    eachRow(qBySrc, [id], (edge) => {
      tick()
      if (edge.edge_kind === EDGE_KIND.FORK_COPY || (edge.edge_kind === EDGE_KIND.SUPERSEDES && allowSup)) {
        propagateSupersedesSet.add(edge.dst_id)
        enqueue(edge.dst_id, { propagateSupersedes: true })
      }
    })

    if (queue.length === 0 && supportCandidates.size > 0) {
      const ungrounded = findUngroundedCandidates()
      for (const candId of ungrounded) {
        supportCandidates.delete(candId)
        enqueue(candId, { propagateSupersedes: false })
      }
    }
  }

  const stillKeptIds = []
  const severedSupports = []
  for (const candId of [...supportCandidates].sort()) {
    if (closure.has(candId)) continue
    const row = metaOf(candId)
    if (!row || row.status === ATOM_STATUS.ERASED) continue
    stillKeptIds.push(candId)
    eachRow(qSupportsOf, [candId, EDGE_KIND.SUPPORTED_BY], (sup) => {
      tick()
      if (closure.has(sup.dst_id) || compromisedRoots.has(sup.dst_id)) {
        severedSupports.push({ srcId: candId, dstId: sup.dst_id })
      }
    })
  }

  const closureIds = [...closure].sort()
  const goesWithIds = closureIds.filter((id) => !requested.has(id))
  const revisions = {}
  for (const id of closureIds) {
    const row = metaOf(id)
    if (row) revisions[id] = row.revision
  }

  return {
    seedIds,
    closureIds,
    goesWithIds,
    stillKeptIds,
    severedSupports,
    compromisedRoots: [...compromisedRoots].sort(),
    revisions,
  }
}
