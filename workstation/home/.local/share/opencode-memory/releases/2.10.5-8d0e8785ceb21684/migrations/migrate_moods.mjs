#!/usr/bin/env bun
/**
 * Dry-run migration of existing `episodes.mood` annotations on an isolated COPY of memory.db.
 * - Strictly refuses production DB paths.
 * - Detects duplicates, missing evidence, special/sensitive leaks, and possible misattribution.
 * - Persists migrated moods exclusively as `evidence_type='observed'`, `persist_policy='observation_only'`, `status='candidate'`
 *   (NEVER as confirmed user-stated facts), with optional idempotent second-pass check.
 */

import { copyFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs"
import { assertWritableInTest } from "../guard.mjs"
import { Database } from "bun:sqlite"
import path from "node:path"
import { open, SPECIAL } from "../store.mjs"
import { DEFAULT_TZ } from "../temporal.mjs"

const LIVE_MEMORY_DB = "/home/frank/.local/share/opencode-memory/memory.db"
const LIVE_OPENCODE_DB = "/home/frank/.local/share/opencode/opencode.db"

const POS = /(?:轻松|好奇|开心|高兴|满意|愉快|兴奋|踏实|期待|顺利|主动分享|专注|冷静|平和|relaxed|curious|happy|excited|calm|focused|satisfied)/i
const NEG = /(?:疲惫|累|疲劳|焦虑|烦|恼|沮丧|失望|低落|紧张|压力|生气|不爽|郁闷|难受|frustrated|anxious|stressed|tired|upset|sad|worried)/i
const HIGH = /(?:非常|很|极|特别|深度|强烈|quite|very|extremely|super|deeply)/i

export function inferValenceAndIntensity(moodText) {
  const s = String(moodText ?? "")
  const hasPos = POS.test(s)
  const hasNeg = NEG.test(s)
  const valence = hasPos && hasNeg ? "mixed" : hasNeg ? "negative" : hasPos ? "positive" : "neutral"
  const base = hasPos || hasNeg ? 0.55 : 0.35
  const intensity = Math.min(0.95, HIGH.test(s) ? base + 0.25 : base)
  return { valence, intensity }
}

/** Pick candidate user evidence turn from chunks (or opencode.db if available) to audit evidence provenance. */
function findSessionUserTurns(memDb, openDb, sessionID) {
  const chunkRows = memDb
    .query("SELECT seq, at, text FROM chunks WHERE session_id = ? AND role = 'user' ORDER BY seq ASC LIMIT 20")
    .all(sessionID)
  if (chunkRows.length) return chunkRows
  if (!openDb) return []
  return openDb
    .query(
      `SELECT seq, time_created AS at, json_extract(data, '$.text') AS text
       FROM session_message WHERE session_id = ? AND type = 'user'
         AND json_extract(data, '$.metadata."opencode.interactive".client') = 'tui'
       ORDER BY seq ASC LIMIT 20`,
    )
    .all(sessionID)
    .filter((r) => typeof r.text === "string" && r.text.trim())
}

export function dryRunMigrateMoods({ sourceDb = LIVE_MEMORY_DB, copyDbPath, opencodeDb = LIVE_OPENCODE_DB, tz = DEFAULT_TZ() } = {}) {
  if (!copyDbPath) throw new Error("copyDbPath is required")
  if (path.resolve(copyDbPath) === path.resolve(LIVE_MEMORY_DB)) {
    throw new Error("Refusing to run migration directly on production memory.db; pass an isolated copy path.")
  }
  mkdirSync(path.dirname(copyDbPath), { recursive: true, mode: 0o700 })
  assertWritableInTest(copyDbPath, "mood migration copy")
  copyFileSync(sourceDb, copyDbPath)

  const openDb = existsSync(opencodeDb) ? new Database(opencodeDb, { readonly: true }) : null
  const store = open(copyDbPath)

  const episodes = store.db
    .query("SELECT session_id, title, started_at, ended_at, digest, mood, messages FROM episodes WHERE mood IS NOT NULL AND TRIM(mood) != '' ORDER BY started_at ASC")
    .all()

  const before = {
    facts_total: store.db.query("SELECT COUNT(*) AS n FROM facts").get().n,
    episodes_with_mood: episodes.length,
    affect_total: store.db.query("SELECT COUNT(*) AS n FROM affect").get().n,
  }

  const seenNormalized = new Set()
  const report = {
    source_db: sourceDb,
    copy_db: copyDbPath,
    episodes_scanned: episodes.length,
    migrated: 0,
    deduped_exact: 0,
    skipped_missing_user_turns: 0,
    flagged_missing_evidence_quote: 0,
    flagged_possible_misattribution: 0,
    flagged_special_sensitive: 0,
    repeated_mood_labels: 0,
    anomalies: [],
  }

  const runPass = (collectAudit = false) => {
    let passInserted = 0
    for (const ep of episodes) {
      const mood = String(ep.mood).trim()
      const moodOnlyKey = mood.toLowerCase().replace(/[\s，,。.！!、]+/g, "")
      const userTurns = findSessionUserTurns(store.db, openDb, ep.session_id)
      const sessionMeta = openDb ? openDb.query("SELECT parent_id, agent FROM session_v2 WHERE id = ?").get(ep.session_id) : null
      const nonUserMsgCount = ep.messages === 0 || userTurns.length === 0

      if (collectAudit) {
        if (seenNormalized.has(moodOnlyKey)) report.repeated_mood_labels++
        seenNormalized.add(moodOnlyKey)

        if (SPECIAL.test(mood)) {
          report.flagged_special_sensitive++
          report.anomalies.push({ session_id: ep.session_id, kind: "special_sensitive_mood", mood })
        }
      }

      if (sessionMeta?.parent_id || nonUserMsgCount) {
        if (collectAudit) {
          report.skipped_missing_user_turns++
          report.flagged_possible_misattribution++
          report.anomalies.push({
            session_id: ep.session_id,
            kind: sessionMeta?.parent_id ? "subagent_session_misattribution" : "no_user_turns_evidence_missing",
            mood,
            messages: ep.messages,
          })
        }
        continue
      }

      // Check whether any user turn explicitly contains emotional cues; legacy episode.mood has no quote attached.
      const matchedTurn =
        userTurns.find((t) => POS.test(t.text) || NEG.test(t.text)) ?? userTurns[0]
      const hasDirectCue = userTurns.some((t) => POS.test(t.text) || NEG.test(t.text))
      if (collectAudit && !hasDirectCue) {
        report.flagged_missing_evidence_quote++
        report.anomalies.push({
          session_id: ep.session_id,
          kind: "missing_explicit_quote_fallback_turn",
          mood,
          sample_turn_chars: matchedTurn.text.length,
        })
      }

      const { valence, intensity } = inferValenceAndIntensity(mood)
      const res = store.addAffect(
        {
          session_id: ep.session_id,
          seq: matchedTurn.seq ?? null,
          emotion: mood.slice(0, 40),
          valence,
          intensity,
          cause: ep.digest ? `migrated_from_episode: ${ep.digest.slice(0, 120)}` : "migrated_from_episode_mood",
          context: ep.digest ?? ep.title ?? null,
          evidence_quote: String(matchedTurn.text).trim().slice(0, 200),
          occurred_at: ep.ended_at ?? ep.started_at ?? matchedTurn.at ?? Date.now(),
          date_precision: "day",
          event_tz: tz,
          recorded_at: ep.ended_at ?? ep.started_at ?? Date.now(),
          evidence_type: "observed", // Mandatory: legacy mood annotations have no user-verified quote; never promote as stated fact
          confidence: hasDirectCue ? 0.65 : 0.45,
          persist_policy: "observation_only",
          status: "candidate",
          sensitivity: SPECIAL.test(mood) ? "special" : "normal",
        },
        "migrate_moods",
      )
      if (res.inserted) passInserted++
      else if (collectAudit && res.deduped) report.deduped_exact++
    }
    return passInserted
  }

  report.migrated = runPass(true)
  const secondPassInserted = runPass(false)

  const after = {
    facts_total: store.db.query("SELECT COUNT(*) AS n FROM facts").get().n,
    affect_total: store.db.query("SELECT COUNT(*) AS n FROM affect").get().n,
    affect_observed: store.db.query("SELECT COUNT(*) AS n FROM affect WHERE evidence_type = 'observed'").get().n,
    affect_explicit: store.db.query("SELECT COUNT(*) AS n FROM affect WHERE evidence_type = 'explicit'").get().n,
    affect_observation_only: store.db.query("SELECT COUNT(*) AS n FROM affect WHERE persist_policy = 'observation_only'").get().n,
    second_pass_inserted: secondPassInserted,
  }

  store.close()
  openDb?.close()
  return { ...report, before, after, anomalies: report.anomalies.slice(0, 40), anomaly_count: report.anomalies.length }
}

if (import.meta.main) {
  const ts = new Date().toISOString().replace(/[:.]/g, "-")
  const workCopy = `/tmp/m1-mood-migration-copy-${ts}.db`
  const outReport = "/home/frank/opencode/work/2026-12-07-companion-memory/eval/mood_migration_dryrun_report.json"
  const result = dryRunMigrateMoods({ copyDbPath: workCopy })
  mkdirSync(path.dirname(outReport), { recursive: true, mode: 0o700 })
  writeFileSync(outReport, JSON.stringify(result, null, 2), { mode: 0o600 })
  console.log(JSON.stringify({ ...result, anomalies: `(${result.anomaly_count} total, truncated in stdout)` }, null, 2))
}
