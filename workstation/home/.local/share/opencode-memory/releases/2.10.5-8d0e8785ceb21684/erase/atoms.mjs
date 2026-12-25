// Canonical Atom Store for erase redesign (parallel additive module).
// Writes normalize content once into immutable, ID-addressed atoms with explicit provenance.
// Erasure never re-parses raw text; it operates purely on atom IDs and provenance edges.

import { createHash, randomUUID } from "node:crypto"
import { Database } from "bun:sqlite"

const GRAPHEME_SEGMENTER = new Intl.Segmenter("und", { granularity: "grapheme" })

export const ATOM_STATUS = Object.freeze({
  ACTIVE: "active",
  SUPERSEDED: "superseded",
  HELD: "held",
  ERASED: "erased",
})

export const EDGE_KIND = Object.freeze({
  CONTAINS: "contains",
  DERIVED_FROM: "derived_from",
  SUPPORTED_BY: "supported_by",
  FORK_COPY: "fork_copy",
  SUPERSEDES: "supersedes",
})

export const sha256 = (data) => createHash("sha256").update(data).digest("hex")

/** Normalize text to NFC without lossy case/width folding or heuristic stripping. */
export function canonicalizeText(text) {
  if (text === null || text === undefined) return ""
  return String(text).normalize("NFC")
}

/** Segment raw or NFC-normalized text into indivisible grapheme clusters (preserves emoji ZWJ, VS16, flags, combining marks). */
export function segmentGraphemes(text, { raw = false } = {}) {
  const s = text === null || text === undefined ? "" : (raw ? String(text) : canonicalizeText(text))
  if (!s) return []
  const out = []
  for (const seg of GRAPHEME_SEGMENTER.segment(s)) out.push(seg.segment)
  return out
}

/** Canonicalize any value (string, scalar, array, object) deterministically, preserving order & exact types. */
export function canonicalizeValue(value) {
  if (value === null || value === undefined) return { kind: "null", v: null }
  if (typeof value === "boolean" || typeof value === "number") return { kind: "scalar", type: typeof value, v: value }
  if (typeof value === "string") {
    const nfc = canonicalizeText(value)
    return { kind: "text", nfc, graphemes: segmentGraphemes(nfc) }
  }
  if (Array.isArray(value)) return { kind: "array", items: value.map(canonicalizeValue) }
  if (value instanceof Date) return { kind: "scalar", type: "date", v: value.toISOString() }
  if (typeof value === "object") {
    const entries = Object.keys(value)
      .sort()
      .map((k) => [canonicalizeText(k), canonicalizeValue(value[k])])
    return { kind: "object", entries }
  }
  return { kind: "text", nfc: canonicalizeText(String(value)), graphemes: segmentGraphemes(String(value)) }
}

export function atomContentHash(value) {
  return sha256(`atom.v1:${JSON.stringify(canonicalizeValue(value))}`)
}

const isDigitGrapheme = (g) => /^\p{Nd}$/u.test(g)
const isWhitespaceGrapheme = (g) => /^\s+$/u.test(g)

/**
 * Decompose content ONCE at write time into ordered atomic units, strictly respecting grapheme boundaries
 * and preserving non-string scalar types (numbers, booleans, Dates) and non-plaintext structural paths.
 * Erasure NEVER calls this function.
 */
export function decomposeContent(content, { raw = false } = {}) {
  if (content === null || content === undefined) return []
  if (typeof content === "number" || typeof content === "boolean" || content instanceof Date) {
    return [{ path: "$", value: content }]
  }
  if (typeof content === "object" && !Array.isArray(content)) {
    const keys = Object.keys(content).sort()
    if (keys.length === 0) return [{ path: "$", value: {} }]
    const out = []
    let fieldSeq = 0
    const walk = (node, structuralPath, keyTrail) => {
      if (node !== null && typeof node === "object" && !(node instanceof Date)) {
        if (Array.isArray(node)) {
          if (node.length === 0) out.push({ path: structuralPath, value: keyTrail.length ? { [keyTrail.at(-1)]: [] } : [] })
          else node.forEach((item, idx) => walk(item, `${structuralPath}[${idx}]`, keyTrail))
          return
        }
        const subKeys = Object.keys(node).sort()
        if (subKeys.length === 0) out.push({ path: structuralPath, value: keyTrail.length ? { [keyTrail.at(-1)]: {} } : {} })
        else for (const k of subKeys) walk(node[k], `${structuralPath}.f${fieldSeq++}`, [...keyTrail, raw ? k : canonicalizeText(k)])
        return
      }
      out.push({ path: structuralPath, value: keyTrail.length ? { keyPath: keyTrail, value: node } : node })
    }
    walk(content, "$", [])
    return out
  }
  if (Array.isArray(content)) {
    if (content.length === 0) return [{ path: "$", value: [] }]
    return content.flatMap((item, idx) =>
      decomposeContent(item, { raw }).map((u) => ({ path: `$[${idx}]${u.path === "$" ? "" : u.path.slice(1)}`, value: u.value })),
    )
  }

  const graphemes = segmentGraphemes(String(content), { raw })
  if (graphemes.length === 0) return []

  const units = []
  let buf = []
  const flush = () => {
    let start = 0
    let end = buf.length
    while (start < end && isWhitespaceGrapheme(buf[start])) start++
    while (end > start && isWhitespaceGrapheme(buf[end - 1])) end--
    if (end > start) units.push(buf.slice(start, end).join(""))
    buf = []
  }

  for (let i = 0; i < graphemes.length; i++) {
    const g = graphemes[i]
    const prev = i > 0 ? graphemes[i - 1] : ""
    const next = i + 1 < graphemes.length ? graphemes[i + 1] : ""

    if (g === "\n" || g === "\r") {
      flush()
      continue
    }
    if (g === ";" || g === "；" || g === "。" || g === "、" || g === "，") {
      flush()
      continue
    }
    if (g === ",") {
      if (isDigitGrapheme(prev) && isDigitGrapheme(next)) buf.push(g)
      else flush()
      continue
    }
    if (g === "." || g === "!" || g === "?" || g === "！" || g === "？") {
      const keepSentenceEnd = g === "!" || g === "?" || g === "！" || g === "？"
      const isIntraTokenDot = g === "." && next && !isWhitespaceGrapheme(next) && next !== "\n"
      if (isIntraTokenDot) {
        buf.push(g)
      } else {
        if (keepSentenceEnd) buf.push(g)
        flush()
      }
      continue
    }
    buf.push(g)
  }
  flush()
  return units.map((text, idx) => ({ path: `$[${idx}]`, value: text }))
}

export function ensureAtomSchema(db) {
  try {
    db.exec("PRAGMA secure_delete = ON;")
  } catch {}
  db.exec(`
    CREATE TABLE IF NOT EXISTS erase_atoms(
      id TEXT PRIMARY KEY,
      kind TEXT NOT NULL,
      session_id TEXT,
      seq INTEGER,
      role TEXT,
      parent_id TEXT,
      unit_index INTEGER,
      unit_path TEXT,
      canonical_hash TEXT,
      payload TEXT,
      revision INTEGER NOT NULL DEFAULT 1,
      status TEXT NOT NULL DEFAULT 'active',
      superseded_by TEXT,
      has_erased_child INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL,
      erased_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS erase_atoms_session ON erase_atoms(session_id, seq);
    CREATE INDEX IF NOT EXISTS erase_atoms_parent ON erase_atoms(parent_id);
    CREATE INDEX IF NOT EXISTS erase_atoms_status ON erase_atoms(status);

    CREATE TABLE IF NOT EXISTS erase_provenance(
      src_id TEXT NOT NULL,
      dst_id TEXT NOT NULL,
      edge_kind TEXT NOT NULL,
      created_at INTEGER NOT NULL,
      PRIMARY KEY(src_id, dst_id, edge_kind)
    );
    CREATE INDEX IF NOT EXISTS erase_provenance_dst ON erase_provenance(dst_id, edge_kind);
    CREATE INDEX IF NOT EXISTS erase_provenance_src ON erase_provenance(src_id, edge_kind);

    CREATE TABLE IF NOT EXISTS erase_tombstones(
      atom_id TEXT PRIMARY KEY,
      op_id TEXT NOT NULL,
      actor TEXT NOT NULL,
      asked_at INTEGER,
      erased_at INTEGER NOT NULL,
      content_digest TEXT
    );

    CREATE TABLE IF NOT EXISTS erase_legacy_tombstones(
      legacy_key TEXT PRIMARY KEY,
      atom_id TEXT NOT NULL,
      legacy_table TEXT NOT NULL,
      erased_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS erase_legacy_tombstones_atom ON erase_legacy_tombstones(atom_id);

    CREATE TABLE IF NOT EXISTS erase_held(
      op_id TEXT PRIMARY KEY,
      target_ids TEXT NOT NULL,
      closure_ids TEXT NOT NULL,
      reason TEXT NOT NULL,
      expected_revisions TEXT NOT NULL,
      actual_revisions TEXT NOT NULL,
      session_id TEXT,
      asked_at INTEGER,
      status TEXT NOT NULL DEFAULT 'pending',
      created_at INTEGER NOT NULL,
      resolved_at INTEGER
    );

    CREATE TABLE IF NOT EXISTS erase_excluded_turns(
      session_id TEXT NOT NULL,
      seq INTEGER NOT NULL,
      reason TEXT NOT NULL,
      excluded_at INTEGER NOT NULL,
      PRIMARY KEY(session_id, seq)
    );

    CREATE TABLE IF NOT EXISTS erase_legacy_dirty(
      seq INTEGER PRIMARY KEY AUTOINCREMENT,
      tbl TEXT NOT NULL,
      row_key TEXT NOT NULL,
      changed_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS erase_legacy_dirty_tbl ON erase_legacy_dirty(tbl, row_key);

    CREATE TABLE IF NOT EXISTS erase_receipts(
      op_id TEXT PRIMARY KEY,
      requested_ids TEXT NOT NULL,
      erased_ids TEXT NOT NULL,
      kept_ids TEXT NOT NULL,
      status TEXT NOT NULL,
      plan_hash TEXT,
      core_snapshot_hash TEXT,
      session_id TEXT,
      asked_at INTEGER,
      fallback_ids TEXT,
      forced_ids TEXT,
      no_core_ids TEXT,
      withdraw_sources INTEGER NOT NULL DEFAULT 1,
      created_at INTEGER NOT NULL,
      committed_at INTEGER
    );

    CREATE TABLE IF NOT EXISTS erase_pending_requests(
      session_id TEXT NOT NULL,
      request_seq INTEGER NOT NULL,
      excluded_at INTEGER NOT NULL,
      PRIMARY KEY(session_id, request_seq)
    );

    CREATE TABLE IF NOT EXISTS erase_import_cursors(
      cursor_name TEXT PRIMARY KEY,
      last_key TEXT NOT NULL,
      updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS erase_mixed_claims(
      op_id TEXT PRIMARY KEY,
      token TEXT NOT NULL,
      pid INTEGER NOT NULL,
      start INTEGER
    );

    CREATE TABLE IF NOT EXISTS erase_mixed_confirmations(
      token TEXT PRIMARY KEY,
      op_id TEXT NOT NULL UNIQUE
    );

    CREATE TABLE IF NOT EXISTS erase_mixed_ops(
      op_id TEXT PRIMARY KEY,
      atom_targets TEXT NOT NULL,
      fallback_ids TEXT NOT NULL,
      state TEXT NOT NULL,
      held_op_id TEXT,
      session_id TEXT,
      asked_at INTEGER,
      no_core_ids TEXT,
      forced_ids TEXT,
      request_context TEXT,
      error TEXT,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS erase_core_obligations(
      op_id TEXT NOT NULL,
      withdrawal_n INTEGER NOT NULL,
      PRIMARY KEY(op_id, withdrawal_n)
    );
    CREATE INDEX IF NOT EXISTS erase_core_obligations_w ON erase_core_obligations(withdrawal_n);

    CREATE TABLE IF NOT EXISTS erase_core_locations(
      atom_id TEXT PRIMARY KEY,
      location_json TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS erase_pending_recalls(
      recall_n INTEGER PRIMARY KEY,
      session_id TEXT,
      trigger_seq INTEGER,
      last_reply_seq INTEGER NOT NULL DEFAULT 0,
      updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS erase_identity_tombstones(
      slot_key TEXT NOT NULL,
      identity_hash TEXT NOT NULL,
      atom_id TEXT NOT NULL,
      erased_at INTEGER NOT NULL,
      PRIMARY KEY(slot_key, identity_hash)
    );
    CREATE INDEX IF NOT EXISTS erase_identity_tombstones_atom ON erase_identity_tombstones(atom_id);

    CREATE TABLE IF NOT EXISTS erase_tainted_queue(
      atom_id TEXT PRIMARY KEY,
      reason TEXT NOT NULL,
      created_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS erase_legacy_map(
      legacy_key TEXT PRIMARY KEY,
      atom_id TEXT NOT NULL,
      legacy_table TEXT NOT NULL,
      migrated_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS erase_legacy_map_atom ON erase_legacy_map(atom_id);

    CREATE TABLE IF NOT EXISTS erase_projections(
      atom_id TEXT NOT NULL,
      target_table TEXT NOT NULL,
      target_key TEXT NOT NULL,
      PRIMARY KEY(atom_id, target_table, target_key)
    );
    CREATE INDEX IF NOT EXISTS erase_projections_target ON erase_projections(target_table, target_key);

    CREATE TABLE IF NOT EXISTS erase_cleanup_jobs(
      job_id TEXT PRIMARY KEY,
      op_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      attempts INTEGER NOT NULL DEFAULT 0,
      last_error TEXT,
      created_at INTEGER NOT NULL,
      completed_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS erase_cleanup_jobs_status ON erase_cleanup_jobs(status, created_at);
  `)
  // Non-destructive column migration if an existing erase_atoms table lacks has_erased_child
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_atoms') WHERE name = 'has_erased_child'").get()) {
    db.exec("ALTER TABLE erase_atoms ADD COLUMN has_erased_child INTEGER NOT NULL DEFAULT 0")
  }
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_receipts') WHERE name = 'core_snapshot_hash'").get()) {
    db.exec("ALTER TABLE erase_receipts ADD COLUMN core_snapshot_hash TEXT")
  }
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_receipts') WHERE name = 'session_id'").get()) {
    db.exec("ALTER TABLE erase_receipts ADD COLUMN session_id TEXT")
  }
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_receipts') WHERE name = 'asked_at'").get()) {
    db.exec("ALTER TABLE erase_receipts ADD COLUMN asked_at INTEGER")
  }
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_held') WHERE name = 'session_id'").get()) {
    db.exec("ALTER TABLE erase_held ADD COLUMN session_id TEXT")
  }
  if (!db.query("SELECT 1 FROM pragma_table_info('erase_held') WHERE name = 'asked_at'").get()) {
    db.exec("ALTER TABLE erase_held ADD COLUMN asked_at INTEGER")
  }
  for (const [tbl, col, ddl] of [
    ["erase_receipts", "fallback_ids", "TEXT"],
    ["erase_receipts", "forced_ids", "TEXT"],
    ["erase_receipts", "no_core_ids", "TEXT"],
    ["erase_receipts", "withdraw_sources", "INTEGER NOT NULL DEFAULT 1"],
    ["erase_held", "forced_ids", "TEXT"],
    ["erase_held", "no_core_ids", "TEXT"],
    ["erase_held", "withdraw_sources", "INTEGER NOT NULL DEFAULT 1"],
    ["erase_mixed_ops", "session_id", "TEXT"],
    ["erase_mixed_ops", "asked_at", "INTEGER"],
    ["erase_mixed_ops", "no_core_ids", "TEXT"],
    ["erase_mixed_ops", "forced_ids", "TEXT"],
    ["erase_mixed_ops", "request_context", "TEXT"],
  ]) {
    if (!db.query(`SELECT 1 FROM pragma_table_info('${tbl}') WHERE name = '${col}'`).get()) {
      db.exec(`ALTER TABLE ${tbl} ADD COLUMN ${col} ${ddl}`)
    }
  }
}

const newAtomId = (prefix = "at") => `${prefix}_${randomUUID().replaceAll("-", "")}`

/**
 * Align fork child units against parent units symmetrically without inventing false lineage:
 * - Unique 1-to-1 canonical_hash matches bind unit-to-unit FORK_COPY.
 * - Pure fork additions (`unmatchedParents.length === 0`) remain fork-local (no edge to already-matched parent units).
 * - Unambiguous 1-to-1 replacement (`unmatchedChildren.length === 1 && unmatchedParents.length === 1`) binds symmetric FORK_COPY.
 * - Ambiguous N-to-M rewrites without explicit unit identities are rejected (`throw`) rather than falsely cross-linking.
 */
export function linkForkUnitsSymmetrically(
  qInsertEdge,
  childUnits,
  parentUnits,
  parentRootId,
  at,
  alreadyMatchedParentIds = new Set(),
) {
  if (childUnits.length === 0 || parentUnits.length === 0) return

  const matchedParentIds = new Set(alreadyMatchedParentIds)
  const remainingParents = parentUnits.filter((pu) => !matchedParentIds.has(pu.id))
  if (remainingParents.length === 0) return

  const pCounts = new Map()
  for (const pu of remainingParents) {
    if (pu.canonical_hash) pCounts.set(pu.canonical_hash, (pCounts.get(pu.canonical_hash) ?? 0) + 1)
  }
  const cCounts = new Map()
  for (const cu of childUnits) {
    if (cu.canonical_hash) cCounts.set(cu.canonical_hash, (cCounts.get(cu.canonical_hash) ?? 0) + 1)
  }

  const unmatchedChildren = []
  for (const cu of childUnits) {
    const exactParent =
      cu.canonical_hash && pCounts.get(cu.canonical_hash) === 1 && cCounts.get(cu.canonical_hash) === 1
        ? remainingParents.find((pu) => pu.canonical_hash === cu.canonical_hash && !matchedParentIds.has(pu.id))
        : null
    if (exactParent) {
      qInsertEdge.run(cu.id, exactParent.id, EDGE_KIND.FORK_COPY, at)
      matchedParentIds.add(exactParent.id)
    } else {
      unmatchedChildren.push(cu)
    }
  }

  if (unmatchedChildren.length === 0) return

  const unmatchedParents = parentUnits.filter((pu) => !matchedParentIds.has(pu.id))
  if (unmatchedParents.length === 0) {
    // Pure additions in the fork have no parent unit counterpart; keep them fork-local.
    return
  }
  if (unmatchedChildren.length === 1 && unmatchedParents.length === 1) {
    qInsertEdge.run(unmatchedChildren[0].id, unmatchedParents[0].id, EDGE_KIND.FORK_COPY, at)
    return
  }
  throw Object.assign(
    new Error(`ambiguous fork unit alignment (${unmatchedChildren.length} child vs ${unmatchedParents.length} parent units); provide explicit unit forkOf IDs`),
    { code: "ambiguous_fork_alignment" },
  )
}

export function createAtomStore(dbOrPath = ":memory:", { ownsDb = typeof dbOrPath === "string", quoteDigest = null } = {}) {
  const db = typeof dbOrPath === "string" ? new Database(dbOrPath) : dbOrPath
  ensureAtomSchema(db)

  const qGetAtom = db.query("SELECT * FROM erase_atoms WHERE id = ?")
  const qGetAtomMeta = db.query(
    "SELECT id, kind, session_id, seq, role, parent_id, unit_index, canonical_hash, revision, status, superseded_by, has_erased_child, created_at, erased_at FROM erase_atoms WHERE id = ?",
  )
  const qIsTombstoned = db.query("SELECT atom_id, op_id, erased_at FROM erase_tombstones WHERE atom_id = ?")
  const qInsertAtom = db.query(`
    INSERT INTO erase_atoms(id, kind, session_id, seq, role, parent_id, unit_index, unit_path, canonical_hash, payload, revision, status, superseded_by, has_erased_child, created_at, erased_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, 0, ?, NULL)
  `)
  const qInsertEdge = db.query("INSERT OR IGNORE INTO erase_provenance(src_id, dst_id, edge_kind, created_at) VALUES (?, ?, ?, ?)")
  const qChildAtoms = db.query("SELECT * FROM erase_atoms WHERE parent_id = ? ORDER BY unit_index ASC, id ASC")

  const tx = (fn) => db.transaction(fn)
  const immediateTx = (fn) => {
    const wrapped = db.transaction(fn)
    if (db.inTransaction) return wrapped()
    return wrapped.immediate ? wrapped.immediate() : wrapped()
  }

  const isTombstoned = (atomId) => !!qIsTombstoned.get(atomId)
  const getAtom = (atomId) => qGetAtom.get(atomId) ?? null
  const getAtomMeta = (atomId) => qGetAtomMeta.get(atomId) ?? null

  const hasErasedChildren = (atomId) => {
    const meta = getAtomMeta(atomId)
    if (!meta) return false
    if (meta.has_erased_child) return true
    return !!db.query("SELECT 1 FROM erase_atoms WHERE parent_id = ? AND status = 'erased' LIMIT 1").get(atomId)
  }

  const isLiveAtom = (atomId) => {
    if (!atomId || isTombstoned(atomId)) return false
    const row = getAtomMeta(atomId)
    return !!row && row.status !== ATOM_STATUS.ERASED
  }

  const currentHead = (atomId) => {
    let cur = getAtomMeta(atomId)
    const seen = new Set()
    while (cur && cur.superseded_by && !seen.has(cur.id)) {
      seen.add(cur.id)
      const next = getAtomMeta(cur.superseded_by)
      if (!next) break
      cur = next
    }
    return cur
  }

  const livePayload = (atomId) => {
    const row = getAtom(atomId)
    if (!row || row.status !== ATOM_STATUS.ACTIVE || isTombstoned(atomId)) return null
    if (row.payload === null) return null
    try {
      const parsed = JSON.parse(row.payload)
      if (parsed?.kind === "composite") {
        const children = qChildAtoms
          .all(atomId)
          .filter((c) => c.status === ATOM_STATUS.ACTIVE && !isTombstoned(c.id))
          .map((c) => ({ id: c.id, path: c.unit_path, payload: c.payload ? JSON.parse(c.payload) : null }))
        return { kind: "composite", units: children }
      }
      return parsed
    } catch {
      return row.payload
    }
  }

  /**
   * Ingest a message once at write time into a root atom + ordered child unit atoms.
   * Blocks resurrection if root id, forkOf parent, or a partially-erased composite root is referenced.
   */
  const ingestMessage = ({
    id = newAtomId("msg"),
    sessionId = null,
    seq = null,
    role = "user",
    content = "",
    units = null,
    forkOf = null,
    messageId = null,
    createdAt = Date.now(),
  }) => {
    return tx(() => {
      if (isTombstoned(id)) {
        return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true }
      }
      if (forkOf) {
        if (!isLiveAtom(forkOf)) return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true }
        if (hasErasedChildren(forkOf)) return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true, reason: "partial_erased_parent" }
      }
      const existing = getAtom(id)
      if (existing) {
        if (existing.status === ATOM_STATUS.ERASED) return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true }
        const existingUnits = qChildAtoms.all(id).filter((u) => u.status !== ATOM_STATUS.ERASED).map((u) => u.id)
        return { rootAtomId: id, unitAtomIds: existingUnits, alreadyExists: true }
      }

      const parts = Array.isArray(units)
        ? units.map((u, idx) =>
            typeof u === "object" && u !== null && "value" in u
              ? { id: u.id ?? newAtomId("unit"), path: u.path ?? `$[${idx}]`, value: u.value, forkOf: u.forkOf ?? null }
              : { id: newAtomId("unit"), path: `$[${idx}]`, value: u, forkOf: null },
          )
        : decomposeContent(content).map((u) => ({ id: newAtomId("unit"), path: u.path, value: u.value, forkOf: null }))

      // Finding 8: check per-unit forkOf against tombstones, erased atoms, AND partially-erased composite roots BEFORE inserting anything
      for (const u of parts) {
        if (isTombstoned(u.id)) {
          return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true }
        }
        if (u.forkOf) {
          if (!isLiveAtom(u.forkOf) || isTombstoned(u.forkOf) || hasErasedChildren(u.forkOf)) {
            return { rootAtomId: id, unitAtomIds: [], blockedByTombstone: true, reason: "partial_erased_unit_fork" }
          }
        }
      }

      const rootPayload =
        parts.length > 0
          ? JSON.stringify({ kind: "composite", unitCount: parts.length })
          : JSON.stringify(canonicalizeValue(content))
      const rootHash = atomContentHash(content)
      qInsertAtom.run(id, "message", sessionId, seq, role, null, null, "$", rootHash, rootPayload, ATOM_STATUS.ACTIVE, createdAt)

      if (forkOf && getAtomMeta(forkOf)) qInsertEdge.run(id, forkOf, EDGE_KIND.FORK_COPY, createdAt)

      const forkParentUnits = forkOf ? qChildAtoms.all(forkOf) : []
      const createdUnitRows = []
      const unitAtomIds = []

      for (let i = 0; i < parts.length; i++) {
        const u = parts[i]
        const uHash = atomContentHash(u.value)
        const uCanonical = canonicalizeValue(u.value)
        qInsertAtom.run(
          u.id,
          "unit",
          sessionId,
          seq,
          role,
          id,
          i,
          u.path,
          uHash,
          JSON.stringify(uCanonical),
          ATOM_STATUS.ACTIVE,
          createdAt,
        )
        qInsertEdge.run(u.id, id, EDGE_KIND.CONTAINS, createdAt)
        if (u.forkOf && isLiveAtom(u.forkOf)) {
          qInsertEdge.run(u.id, u.forkOf, EDGE_KIND.FORK_COPY, createdAt)
        }
        createdUnitRows.push({ id: u.id, canonical_hash: uHash, explicitForkOf: u.forkOf })
        unitAtomIds.push(u.id)
      }

      if (forkOf) {
        const unlinked = createdUnitRows.filter((c) => !c.explicitForkOf)
        const explicitlyLinkedParents = new Set(createdUnitRows.filter((c) => c.explicitForkOf).map((c) => c.explicitForkOf))
        if (unlinked.length > 0) linkForkUnitsSymmetrically(qInsertEdge, unlinked, forkParentUnits, forkOf, createdAt, explicitlyLinkedParents)
      }

      // B5: Bind immutable Core delivery locations at public write time too (double-write contract)
      if (sessionId != null && Number.isInteger(seq) && role !== "tool" && typeof content === "string" && content.length > 0) {
        const wholeSha = sha256(content)
        const qInsLoc = db.query("INSERT OR REPLACE INTO erase_core_locations(atom_id, location_json) VALUES (?, ?)")
        const msgLocJson = JSON.stringify({ kind: "message", session_id: sessionId, seq, message_id: messageId, whole_sha256: wholeSha })
        qInsLoc.run(id, msgLocJson)
        if (messageId) registerProjection(id, "core_messages", msgLocJson)
        const rawParts = decomposeContent(content, { raw: true })
        for (let i = 0; i < unitAtomIds.length; i++) {
          const uid = unitAtomIds[i]
          const rawSlice = typeof rawParts[i]?.value === "string" ? rawParts[i].value : ""
          const qDigest = rawSlice && typeof quoteDigest === "function" ? quoteDigest(rawSlice) : null
          const locJson = JSON.stringify({
            session_id: sessionId,
            seq,
            message_id: messageId,
            unit_index: i,
            unit_len: rawSlice.length,
            quote_digest: qDigest,
            unit_sha256: rawSlice ? sha256(rawSlice) : null,
            whole_sha256: wholeSha,
            unit_hash: createdUnitRows[i]?.canonical_hash ?? null,
          })
          qInsLoc.run(uid, locJson)
          registerProjection(uid, "core_unit_location", locJson)
        }
      }

      return { rootAtomId: id, unitAtomIds, blockedByTombstone: false }
    })()
  }

  /**
   * Ingest a derived record (fact, summary, affect, reflection, recall, tool echo) linked via provenance IDs.
   * Rejects tombstoned, erased, or partially-erased composite roots as sources/parents.
   */
  const ingestDerived = ({
    id = newAtomId("drv"),
    kind = "fact",
    sessionId = null,
    seq = null,
    role = "assistant",
    content = "",
    sourceAtomIds = [],
    supportAtomIds = [],
    parentId = null,
    unitIndex = null,
    unitPath = "$",
    createdAt = Date.now(),
  }) => {
    return tx(() => {
      if (isTombstoned(id)) return { atomId: id, blockedByTombstone: true }
      if (parentId) {
        if (!isLiveAtom(parentId) || hasErasedChildren(parentId)) {
          return { atomId: id, blockedByTombstone: true, blockedParentId: parentId }
        }
      }
      const isExcludedSource = (aid) => {
        const m = getAtomMeta(aid)
        if (!m?.session_id || !Number.isInteger(m.seq)) return false
        return !!db.query("SELECT 1 FROM erase_excluded_turns WHERE session_id = ? AND seq = ? LIMIT 1").get(m.session_id, m.seq)
      }
      for (const s of sourceAtomIds) {
        if (!isLiveAtom(s) || hasErasedChildren(s) || isExcludedSource(s)) {
          return { atomId: id, blockedByTombstone: true, blockedSourceId: s }
        }
      }
      const liveSupports = []
      for (const s of supportAtomIds) {
        if (s === id) continue
        if (isTombstoned(s) || getAtomMeta(s)?.status === ATOM_STATUS.ERASED || hasErasedChildren(s) || isExcludedSource(s)) continue
        if (getAtomMeta(s)) liveSupports.push(s)
      }
      if (supportAtomIds.length > 0 && liveSupports.length === 0) {
        return { atomId: id, blockedByTombstone: true, reason: "all_supports_erased" }
      }

      const existing = getAtom(id)
      if (!existing) {
        qInsertAtom.run(
          id,
          kind,
          sessionId,
          seq,
          role,
          parentId,
          unitIndex,
          unitPath,
          atomContentHash(content),
          JSON.stringify(canonicalizeValue(content)),
          ATOM_STATUS.ACTIVE,
          createdAt,
        )
      } else if (existing.status === ATOM_STATUS.ERASED) {
        return { atomId: id, blockedByTombstone: true }
      }
      if (parentId) qInsertEdge.run(id, parentId, EDGE_KIND.CONTAINS, createdAt)
      for (const s of sourceAtomIds) qInsertEdge.run(id, s, EDGE_KIND.DERIVED_FROM, createdAt)
      for (const s of liveSupports) qInsertEdge.run(id, s, EDGE_KIND.SUPPORTED_BY, createdAt)
      return { atomId: id, blockedByTombstone: false }
    })()
  }

  /**
   * Fork a session's atoms up to boundarySeq, establishing explicit `fork_copy` provenance edges.
   * Tombstoned or erased atoms are never copied into the fork.
   */
  const forkSession = ({ sourceSessionId, targetSessionId, boundarySeq = Number.MAX_SAFE_INTEGER, createdAt = Date.now() }) => {
    return tx(() => {
      const roots = db
        .query("SELECT * FROM erase_atoms WHERE session_id = ? AND parent_id IS NULL AND status = 'active' AND (seq IS NULL OR seq <= ?) ORDER BY seq ASC, id ASC")
        .all(sourceSessionId, boundarySeq)
      const mapping = new Map()
      for (const r of roots) {
        if (isTombstoned(r.id)) continue
        const children = qChildAtoms.all(r.id)
        const activeChildren = children.filter((u) => u.status === ATOM_STATUS.ACTIVE && !isTombstoned(u.id))
        if (children.length > 0 && activeChildren.length === 0) continue

        const copyRootId = newAtomId("msg")
        mapping.set(r.id, copyRootId)
        qInsertAtom.run(copyRootId, r.kind, targetSessionId, r.seq, r.role, null, null, r.unit_path, r.canonical_hash, r.payload, ATOM_STATUS.ACTIVE, createdAt)
        qInsertEdge.run(copyRootId, r.id, EDGE_KIND.FORK_COPY, createdAt)

        for (const u of activeChildren) {
          const copyUnitId = newAtomId("unit")
          mapping.set(u.id, copyUnitId)
          qInsertAtom.run(copyUnitId, u.kind, targetSessionId, u.seq, u.role, copyRootId, u.unit_index, u.unit_path, u.canonical_hash, u.payload, ATOM_STATUS.ACTIVE, createdAt)
          qInsertEdge.run(copyUnitId, copyRootId, EDGE_KIND.CONTAINS, createdAt)
          qInsertEdge.run(copyUnitId, u.id, EDGE_KIND.FORK_COPY, createdAt)
        }
      }
      return mapping
    })()
  }

  /**
   * Supersede an atom (e.g. a message or fact edited concurrently -> held erase scenario).
   * Preserves provenance links (`supported_by`, `derived_from`, unit `supersedes`) and blocks resurrecting erased children.
   */
  const supersedeAtom = ({
    atomId,
    newContent,
    newUnits = null,
    newId = newAtomId(String(atomId).startsWith("msg_") ? "msg" : "atom"),
    replaceSupports = null,
    replaceDerivedFrom = null,
    at = Date.now(),
  }) => {
    return tx(() => {
      const old = getAtom(atomId)
      if (!old) throw new Error(`atom not found: ${atomId}`)
      if (old.status === ATOM_STATUS.ERASED || isTombstoned(atomId) || isTombstoned(newId) || hasErasedChildren(atomId)) {
        return { atomId, newAtomId: newId, blockedByTombstone: true }
      }
      if (old.parent_id && (!isLiveAtom(old.parent_id) || hasErasedChildren(old.parent_id))) {
        return { atomId, newAtomId: newId, blockedByTombstone: true }
      }

      if (old.kind === "message") {
        const oldUnits = qChildAtoms.all(atomId)
        if (oldUnits.some((u) => u.status === ATOM_STATUS.ERASED || isTombstoned(u.id))) {
          return { atomId, newAtomId: newId, blockedByTombstone: true, reason: "partial_erased_parent" }
        }
        const parts = Array.isArray(newUnits) ? newUnits : decomposeContent(newContent)
        const preparedUnits = parts.map((u, i) => {
          const val = typeof u === "object" && u !== null && "value" in u ? u.value : u
          const uPath = typeof u === "object" && u !== null && "path" in u ? u.path : `$[${i}]`
          const uid = (typeof u === "object" && u !== null && u.id) || newAtomId("unit")
          const explicitSup = typeof u === "object" && u !== null ? (u.supersedes ?? null) : null
          return { id: uid, path: uPath, val, canonical_hash: atomContentHash(val), explicitSup }
        })

        // Validate unit supersede lineage BEFORE mutating existing units (R7: reject ambiguous N-to-M rewrites)
        const matched = new Set()
        const unitSupEdges = []
        for (const nu of preparedUnits) {
          if (nu.explicitSup) {
            matched.add(nu.explicitSup)
            unitSupEdges.push([nu.id, nu.explicitSup])
          }
        }
        const autoNew = preparedUnits.filter((nu) => !nu.explicitSup)
        const unmatchedNew = []
        for (const nu of autoNew) {
          const exactOld = oldUnits.find((ou) => !matched.has(ou.id) && ou.canonical_hash === nu.canonical_hash)
          if (exactOld) {
            matched.add(exactOld.id)
            unitSupEdges.push([nu.id, exactOld.id])
          } else {
            unmatchedNew.push(nu)
          }
        }
        const unmatchedOld = oldUnits.filter((ou) => !matched.has(ou.id))
        if (unmatchedOld.length > 0 && unmatchedNew.length > 0) {
          if (unmatchedOld.length === 1 && unmatchedNew.length === 1) {
            unitSupEdges.push([unmatchedNew[0].id, unmatchedOld[0].id])
          } else {
            throw Object.assign(
              new Error(`ambiguous unit supersede alignment (${unmatchedNew.length} new vs ${unmatchedOld.length} old units); provide explicit unit supersedes IDs`),
              { code: "ambiguous_unit_supersede_alignment" },
            )
          }
        }

        const nextRev = old.revision + 1
        db.query("UPDATE erase_atoms SET status = ?, superseded_by = ?, revision = ? WHERE id = ?").run(ATOM_STATUS.SUPERSEDED, newId, nextRev, atomId)

        const rootPayload = preparedUnits.length > 0 ? JSON.stringify({ kind: "composite", unitCount: preparedUnits.length }) : JSON.stringify(canonicalizeValue(newContent))
        qInsertAtom.run(newId, old.kind, old.session_id, old.seq, old.role, old.parent_id, old.unit_index, old.unit_path, atomContentHash(newContent), rootPayload, ATOM_STATUS.ACTIVE, at)
        qInsertEdge.run(newId, atomId, EDGE_KIND.SUPERSEDES, at)

        for (let i = 0; i < preparedUnits.length; i++) {
          const nu = preparedUnits[i]
          qInsertAtom.run(nu.id, "unit", old.session_id, old.seq, old.role, newId, i, nu.path, nu.canonical_hash, JSON.stringify(canonicalizeValue(nu.val)), ATOM_STATUS.ACTIVE, at)
          qInsertEdge.run(nu.id, newId, EDGE_KIND.CONTAINS, at)
        }
        for (const ou of oldUnits) {
          db.query("UPDATE erase_atoms SET status = ?, revision = revision + 1 WHERE id = ? AND status = 'active'").run(ATOM_STATUS.SUPERSEDED, ou.id)
        }
        for (const [srcId, dstId] of unitSupEdges) {
          qInsertEdge.run(srcId, dstId, EDGE_KIND.SUPERSEDES, at)
        }

        return { oldAtomId: atomId, newAtomId: newId, revision: nextRev, blockedByTombstone: false }
      }

      const nextRev = old.revision + 1
      db.query("UPDATE erase_atoms SET status = ?, superseded_by = ?, revision = ? WHERE id = ?").run(ATOM_STATUS.SUPERSEDED, newId, nextRev, atomId)
      qInsertAtom.run(
        newId,
        old.kind,
        old.session_id,
        old.seq,
        old.role,
        old.parent_id,
        old.unit_index,
        old.unit_path,
        atomContentHash(newContent),
        JSON.stringify(canonicalizeValue(newContent)),
        ATOM_STATUS.ACTIVE,
        at,
      )
      if (old.parent_id) qInsertEdge.run(newId, old.parent_id, EDGE_KIND.CONTAINS, at)
      qInsertEdge.run(newId, atomId, EDGE_KIND.SUPERSEDES, at)
      if (Array.isArray(replaceSupports)) {
        for (const dstId of replaceSupports) {
          if (dstId !== newId && isLiveAtom(dstId)) qInsertEdge.run(newId, dstId, EDGE_KIND.SUPPORTED_BY, at)
        }
      } else {
        for (const edge of db.query("SELECT dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind = 'supported_by'").all(atomId)) {
          if (isLiveAtom(edge.dst_id)) qInsertEdge.run(newId, edge.dst_id, EDGE_KIND.SUPPORTED_BY, at)
        }
      }
      if (Array.isArray(replaceDerivedFrom)) {
        for (const dstId of replaceDerivedFrom) {
          if (dstId !== newId && isLiveAtom(dstId)) qInsertEdge.run(newId, dstId, EDGE_KIND.DERIVED_FROM, at)
        }
      } else {
        for (const edge of db.query("SELECT dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind = 'derived_from'").all(atomId)) {
          if (isLiveAtom(edge.dst_id)) qInsertEdge.run(newId, edge.dst_id, EDGE_KIND.DERIVED_FROM, at)
        }
      }
      return { oldAtomId: atomId, newAtomId: newId, revision: nextRev, blockedByTombstone: false }
    })()
  }

  const reconcileEdges = (srcId, edgeKind, targetIds, at = Date.now()) => {
    if (!isLiveAtom(srcId) || hasErasedChildren(srcId)) return
    const want = new Set((targetIds ?? []).filter((id) => id && id !== srcId && isLiveAtom(id) && !hasErasedChildren(id)))
    for (const row of db.query("SELECT dst_id FROM erase_provenance WHERE src_id = ? AND edge_kind = ?").all(srcId, edgeKind)) {
      if (!want.has(row.dst_id)) {
        db.query("DELETE FROM erase_provenance WHERE src_id = ? AND dst_id = ? AND edge_kind = ?").run(srcId, row.dst_id, edgeKind)
      }
    }
    for (const dstId of want) {
      qInsertEdge.run(srcId, dstId, edgeKind, at)
    }
  }

  const addProvenance = (srcId, dstId, edgeKind, at = Date.now()) => {
    if (srcId === dstId && edgeKind === EDGE_KIND.SUPPORTED_BY) {
      throw new Error(`cannot add self-support cycle on atom: ${srcId}`)
    }
    if (!isLiveAtom(srcId) || !isLiveAtom(dstId) || hasErasedChildren(srcId) || hasErasedChildren(dstId)) {
      throw new Error(`cannot link provenance on missing, erased, or partially-erased atom: ${srcId} -> ${dstId}`)
    }
    qInsertEdge.run(srcId, dstId, edgeKind, at)
  }

  const registerProjection = (atomId, targetTable, targetKey) => {
    db.query("INSERT OR IGNORE INTO erase_projections(atom_id, target_table, target_key) VALUES (?, ?, ?)").run(atomId, targetTable, String(targetKey))
  }

  const registerLegacyKey = (legacyKey, atomId, legacyTable, at = Date.now()) => {
    db.query("INSERT OR REPLACE INTO erase_legacy_map(legacy_key, atom_id, legacy_table, migrated_at) VALUES (?, ?, ?, ?)").run(legacyKey, atomId, legacyTable, at)
  }

  const resolveLegacyKey = (legacyKey) => db.query("SELECT atom_id FROM erase_legacy_map WHERE legacy_key = ?").get(legacyKey)?.atom_id ?? null
  const resolveLegacyTombstone = (legacyKey) => db.query("SELECT atom_id FROM erase_legacy_tombstones WHERE legacy_key = ?").get(legacyKey)?.atom_id ?? null

  const activeAtomsForSession = (sessionId) =>
    db.query("SELECT * FROM erase_atoms WHERE session_id = ? AND status = 'active' ORDER BY seq ASC, unit_index ASC, id ASC").all(sessionId)

  const close = () => {
    if (ownsDb) db.close()
  }

  return {
    db,
    tx,
    immediateTx,
    getAtom,
    getAtomMeta,
    hasErasedChildren,
    currentHead,
    isLiveAtom,
    isTombstoned,
    livePayload,
    ingestMessage,
    ingestDerived,
    forkSession,
    supersedeAtom,
    addProvenance,
    reconcileEdges,
    registerProjection,
    registerLegacyKey,
    resolveLegacyKey,
    resolveLegacyTombstone,
    activeAtomsForSession,
    close,
  }
}
