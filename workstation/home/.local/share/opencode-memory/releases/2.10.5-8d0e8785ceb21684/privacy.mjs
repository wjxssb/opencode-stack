// ADR-001 data-access isolation between the Chat (companion) agent and engineering agents (build, plan, goal, …).
//
// The policy lives in access.mjs now (the one read boundary): the three tiers, the private links, and every filter are the
// reader's. This file keeps the names older callers and tests know; each helper builds a reader and asks it. No read path of
// Memory calls these (test/access-boundary.test.mjs fails if one does).

import { readerFor } from "./access.mjs"
export { TIERS, workThread, privateLinks, engineeringTier, allowedTiers } from "./access.mjs"

// A caller of the old helpers that names no agent is an engineering reader (allowedTiers' rule for anything but "chat").
const who = ({ agent, mode, privateAccess = false } = {}) => ({ agent: agent ?? "engineering", mode, privateAccess })

/** The rows ({fact}) an engineering agent may get; every row for Chat. Evidence is read from the store when the row has none. */
export const filterFactRows = (store, rows, options = {}) => {
  if (!Array.isArray(rows) || !rows.length) return rows ?? []
  const reader = readerFor(store, who(options))
  return rows.filter((row) => reader.inTier(row?.fact ?? row))
}

/** A passage from a private session can repeat the evidence even on a different turn. */
export const chunkAllowed = (store, chunk, options = {}) => !readerFor(store, who(options)).privateSession(chunk?.session_id)

/** Passage rows ({chunk}) an engineering agent may get. */
export const filterPassageRows = (store, rows, options = {}) => {
  if (!Array.isArray(rows) || !rows.length) return rows ?? []
  const reader = readerFor(store, who(options))
  return rows.filter((row) => !reader.privateSession((row.chunk ?? row)?.session_id))
}

/** Whether a conversation's summary may be listed to an engineering agent (a session with a private thread or affect is not). */
export const sessionListedForEngineering = (store, sessionID, { privateAccess = false } = {}) =>
  !readerFor(store, who({ privateAccess })).privateSession(sessionID)
