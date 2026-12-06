// The Memory chip in the TUI's bar (2026-12-04, after the old Engineering Memory was retired and its status file went quiet): what
// this memory last saw of the two things it cannot work without, in one small file the TUI reads every few seconds.
//
// - pick: the user's Memory model (controls.json), as this process reads it for every call.
// - model: the pick's last calls in the ledger. An unusable answer is the model answering (counted as up); a late answer is a
//   fault only three times in a row; any other failure is one at once (a refused key, an empty account, a provider down).
// - embed: the last embedding this process asked for, or a one-text probe when none was asked for in five minutes. One late answer
//   is no fault (a recall's deadline is under a second); SLOW_IN_A_ROW late ones with no answer between are ("slow": 2026-12-05,
//   the embedder's model swapped out made every query vector 3-40 s late, automatic recall never reached the reranker, and the
//   chip stayed green); a refusal or an unreachable daemon is at once.
// - rerank: reported, never a fault: without it recall ranks by words and meaning (the V100 off or busy).
// - reading: why reading conversations is paused (store.pausedReason), or null.
//
// The file is rewritten every minute and read as silent after LIFETIME_MS, so a stopped server never looks healthy.

import { mkdirSync, renameSync, unlinkSync, writeFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"
import { randomUUID } from "node:crypto"
import { fileURLToPath } from "node:url"

export const STATUS_SCHEMA = "opencode.memory.status/1"
export const STATUS_FILE = path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "opencode-memory/status.json")
export const STATUS_EVERY_MS = 60_000
export const LIFETIME_MS = 150_000
export const PROBE_AFTER_MS = 5 * 60_000
const RELEASE = path.basename(path.dirname(fileURLToPath(import.meta.url)))

const CONTENT = /the answer is not JSON|did not return the structured result/
const LATE = /no answer within \d+ ms|operation was aborted/i
const SLOW_IN_A_ROW = 3

/** The pick's state from its ledger rows (newest first): {ref, state: unset|untried|ok|down, at?, reason?}. */
export function modelState(store, pick) {
  if (!pick) return { state: "unset" }
  const ref = String(pick).split("#")[0]
  const rows = store.db.query("SELECT at, ok, error FROM ledger WHERE model = ? ORDER BY n DESC LIMIT 40").all(ref)
  // An unusable answer is an answer: it says the provider is up, so it ends a refusal and a run of late answers alike
  // (Codex on #81: filtered out, it left an earlier refusal standing and joined late answers across it).
  const answered = (row) => row.ok || CONTENT.test(row.error ?? "")
  const late = rows.findIndex((row) => answered(row) || !LATE.test(row.error ?? ""))
  const lateRun = late === -1 ? rows.length : late
  if (lateRun >= SLOW_IN_A_ROW) return { ref, state: "down", at: rows[0].at, reason: "no answer" }
  const row = rows[lateRun]
  if (!row) return { ref, state: "untried" }
  if (answered(row)) return { ref, state: "ok", at: row.at }
  return { ref, state: "down", at: row.at, reason: reasonOf(row.error) }
}

/** A failure in at most two words, for the TUI's palette line: what the user would have to do something about. */
export function reasonOf(error) {
  const text = String(error ?? "")
  if (/credit|quota|insufficient|\b429\b|rate.?limit/i.test(text)) return "quota"
  if (/\b40[13]\b|unauthori[sz]ed|forbidden|api.?key|expired/i.test(text)) return "key"
  return "down"
}

/** Every embed and rerank this process makes, kept as the last outcome of each (late embeds counted apart). */
export function createRagWatch() {
  const seen = { embed: null, rerank: null }
  let late = 0
  return {
    seen,
    /** `query`: a query's embedding (a recall waits for it); only those count towards "slow" (a batch of passages may take long). */
    watch(kind, promise, { query = false } = {}) {
      return Promise.resolve(promise).then(
        (value) => {
          if (kind === "embed" && query) late = 0
          seen[kind] = { at: Date.now(), ok: true }
          return value
        },
        (error) => {
          const code = String(error?.code ?? "ERROR")
          // One late embed says nothing about the daemon (the deadline was the caller's): the last real answer stands. A run of
          // them is the embedder too slow for recall, whatever its reason.
          if (kind === "embed" && code === "TIMEOUT") {
            if (query && ++late >= SLOW_IN_A_ROW) seen.embed = { at: Date.now(), ok: false, code: "SLOW" }
          } else seen[kind] = { at: Date.now(), ok: false, code }
          throw error
        },
      )
    },
  }
}

const ragState = (seen, fault) =>
  !seen ? { state: "unknown" } : seen.ok ? { state: "ok", at: seen.at } : { state: fault, at: seen.at, reason: seen.code.toLowerCase() }

/** The status as written: observed now, readable for LIFETIME_MS. */
export function statusOf({ store, pick, seen, paused, now = Date.now() }) {
  return {
    schema: STATUS_SCHEMA,
    release: RELEASE,
    observedAtUnixMs: now,
    expiresAtUnixMs: now + LIFETIME_MS,
    pick: pick ?? null,
    model: modelState(store, pick),
    embed: ragState(seen.embed, "down"),
    rerank: ragState(seen.rerank, "off"),
    reading: paused ?? null,
  }
}

/** Whole-file write by rename (the TUI may read at any moment), private to the user. */
export function writeStatus(file, value) {
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
  const temporary = `${file}.${process.pid}.${randomUUID()}.tmp`
  try {
    writeFileSync(temporary, JSON.stringify(value) + "\n", { mode: 0o600, flag: "wx" })
    renameSync(temporary, file)
  } finally {
    try {
      unlinkSync(temporary)
    } catch {}
  }
}
