// How a fact is shown to a model or another program: one shape for the native tools, the MCP server, the push judge's
// candidates and the writer's "already known", so that no reader gets a fact without when it holds, where, or since when
// (Codex on wjxssb/opencode-setup#73: the MCP search dropped conditions and showed "short answers" and "detailed answers"
// as a conflict). Dates are the user's local calendar days (toISOString's UTC day was a day off in the evening, PST).

import { readerFor } from "./access.mjs"

const pad = (n) => String(n).padStart(2, "0")
/** The local calendar day of a time (ms), or null. */
export const day = (at) => {
  if (!at) return null
  const d = new Date(at)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

/** A time (ms) as the user's local wall clock, "YYYY-MM-DD HH:MM" (toISOString gave UTC: 2026-12-11 scratch run, an agent read
 * 08:57 UTC as the user's time). */
export const wallClock = (at) => {
  if (!Number.isFinite(at)) return null
  const d = new Date(at)
  return `${day(at)} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** A fact for a reader: what, of which kind and section, under which condition, in which project, since and until when. */
export const factView = (fact, pending = null) => ({
  id: fact.id,
  text: fact.text,
  kind: fact.kind,
  section: fact.section,
  ...(fact.condition ? { condition: fact.condition } : {}),
  ...(fact.scope && fact.scope !== "global" ? { scope: fact.scope } : {}),
  ...(fact.certainty === "inferred" ? { observed: true } : {}),
  ...(fact.status && fact.status !== "active" ? { status: fact.status } : {}),
  since: day(fact.valid_from ?? fact.recorded_at),
  ...(fact.valid_to ? { until: day(fact.valid_to) } : {}),
  // Something it rested on was corrected or taken back: not current until verified again (cognitive Memory).
  ...(fact.revalidate ? { verify_before_use: (() => { try { return JSON.parse(fact.revalidate).reason } catch { return "source_changed" } })() } : {}),
  // The user asked to change it and the change waits (a candidate replaces it): say so beside it (review of 75e468e, D3).
  ...(pending && fact.status === "active" ? { change_pending: { id: pending.id, text: pending.text, waits_for: pending.gate } } : {}),
})

/**
 * A time from a date the user gives: "2026-11-30" is that local calendar day's start (with `end`, the next day's start, so
 * a range "until 2026-11-30" includes all of it, daylight saving or not); a full timestamp is taken as it is. Undefined when
 * it is not a date (Codex on #73: Date.parse made a date-only bound UTC midnight, a day off from the dates shown).
 */
export function localTime(text, { end = false } = {}) {
  if (!text) return undefined
  const m = String(text).trim().match(/^(\d{4})-(\d{2})-(\d{2})$/)
  if (m) return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + (end ? 1 : 0)).getTime()
  const t = Date.parse(text)
  return Number.isFinite(t) ? t : undefined
}

/**
 * Whether a conversation's summary may be shown now, under the sections the user has open today (a summary kept while
 * health was open is not shown once it is closed; Codex on #73). Checked wherever summaries are read out.
 */
// The rule is the reader's (access.mjs summary); this name is kept for callers that hold only the open sections. No read
// path of Memory calls it: each asks its request's reader, which also applies the conversation's own gates.
export const episodeShown = (e, allowSpecial = []) => !!e && readerFor(null, { allowSpecial }).summaryOpen(e)
