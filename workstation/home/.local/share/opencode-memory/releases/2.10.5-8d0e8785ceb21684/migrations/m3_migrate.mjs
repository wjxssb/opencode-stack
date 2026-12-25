#!/usr/bin/env bun
/**
 * Companion Memory 2.6 — M3 Schema Migration & Rollback Tool
 *
 * Usage:
 *   bun migrations/m3_migrate.mjs forward <db_path>
 *   bun migrations/m3_migrate.mjs rollback <db_path> [--soft | --schema]
 */
import { Database } from "bun:sqlite"
import { copyFileSync, existsSync, chmodSync } from "node:fs"
import { assertWritableInTest } from "../guard.mjs"
import { open, SCHEMA } from "../store.mjs"

export function backupDatabase(dbPath, suffix = ".pre-m3.bak") {
  assertWritableInTest(dbPath, "memory database (m3 backup)")
  if (!existsSync(dbPath)) return null
  const backupPath = `${dbPath}${suffix}`
  if (!existsSync(backupPath)) {
    copyFileSync(dbPath, backupPath)
    try {
      chmodSync(backupPath, 0o600)
    } catch {}
  }
  return backupPath
}

export function inspectCounts(dbPath) {
  const db = new Database(dbPath, { readonly: true })
  const count = (table) => {
    try {
      return Number(db.query(`SELECT COUNT(*) AS n FROM ${table}`).get()?.n ?? 0)
    } catch {
      return 0
    }
  }
  const hasTable = (table) =>
    !!db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(table)
  const schema = Number(db.query("SELECT value FROM meta WHERE key = 'schema'").get()?.value ?? 1)
  const out = {
    schema,
    facts: count("facts"),
    episodes: count("episodes"),
    chunks: count("chunks"),
    affect: count("affect"),
    threads: count("threads"),
    thread_events: count("thread_events"),
    reflections: hasTable("reflections") ? count("reflections") : 0,
    reflection_sources: hasTable("reflection_sources") ? count("reflection_sources") : 0,
    followup_log: hasTable("followup_log") ? count("followup_log") : 0,
  }
  db.close()
  return out
}

export function migrateForward(dbPath, { backup = true } = {}) {
  const beforeCounts = existsSync(dbPath) ? inspectCounts(dbPath) : null
  const backupPath = backup ? backupDatabase(dbPath, ".pre-m3.bak") : null
  const store = open(dbPath)
  store.close()
  try {
    chmodSync(dbPath, 0o600)
  } catch {}
  const afterCounts = inspectCounts(dbPath)
  return {
    ok: afterCounts.schema === SCHEMA,
    targetSchema: SCHEMA,
    backupPath,
    beforeCounts,
    afterCounts,
  }
}

export function rollbackM3(dbPath, { mode = "soft", backup = true } = {}) {
  assertWritableInTest(dbPath, "memory database (m3 rollback)")
  if (!existsSync(dbPath)) {
    return { ok: false, error: `db not found: ${dbPath}` }
  }
  const beforeCounts = inspectCounts(dbPath)
  const backupPath = backup ? backupDatabase(dbPath, ".pre-m3-rollback.bak") : null
  assertWritableInTest(dbPath, "memory database (m3 rollback)")
  const db = new Database(dbPath)
  db.exec("BEGIN IMMEDIATE")
  try {
    if (mode === "schema") {
      db.exec(`
        DROP INDEX IF EXISTS idx_reflections_active;
        DROP INDEX IF EXISTS idx_reflections_week;
        DROP INDEX IF EXISTS idx_reflections_dedup;
        DROP INDEX IF EXISTS idx_reflection_sources_src;
        DROP INDEX IF EXISTS idx_followup_log_thread;
        DROP INDEX IF EXISTS idx_followup_log_session;
        DROP INDEX IF EXISTS idx_affect_thread;
        DROP TABLE IF EXISTS reflection_sources;
        DROP TABLE IF EXISTS reflections;
        DROP TABLE IF EXISTS followup_log;
      `)
      try {
        db.exec("ALTER TABLE affect DROP COLUMN thread_id")
      } catch {}
      for (const col of [
        "entity_name",
        "unresolved_questions",
        "followup_cooldown_until",
        "followup_preference",
        "stale_at",
      ]) {
        try {
          db.exec(`ALTER TABLE threads DROP COLUMN ${col}`)
        } catch {}
      }
      db.query("DELETE FROM meta WHERE key LIKE 'm3.%' OR key = 'weekly_reflection_last'").run()
      const targetSchema = Math.min(2, beforeCounts.schema || 2)
      db.query("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema', ?)").run(String(targetSchema))
    } else {
      // Soft rollback: disable M3 derived artifacts while preserving all facts, affect, threads, episodes.
      try {
        db.query(
          "UPDATE reflections SET status = 'retracted', invalidation_reason = 'm3_soft_rollback', updated_at = ? WHERE status = 'active'",
        ).run(Date.now())
      } catch {}
      try {
        db.query("DELETE FROM followup_log").run()
      } catch {}
      try {
        // System cooldowns go; the user's own choices ("别再提了" → muted / paused) stay: a rollback never drops what the user said.
        db.query("UPDATE threads SET followup_cooldown_until = NULL").run()
      } catch {}
      db.query("DELETE FROM meta WHERE key LIKE 'm3.%' OR key = 'weekly_reflection_last'").run()
    }
    db.exec("COMMIT")
  } catch (err) {
    db.exec("ROLLBACK")
    db.close()
    throw err
  }
  db.close()
  const afterCounts = inspectCounts(dbPath)
  return {
    ok: true,
    mode,
    backupPath,
    beforeCounts,
    afterCounts,
  }
}

if (import.meta.main) {
  const [cmd, dbPath, flag] = process.argv.slice(2)
  if (!cmd || !dbPath) {
    console.error("usage: bun m3_migrate.mjs <forward|rollback> <db_path> [--soft|--schema]")
    process.exit(2)
  }
  if (cmd === "forward") {
    console.log(JSON.stringify(migrateForward(dbPath), null, 2))
  } else if (cmd === "rollback") {
    console.log(JSON.stringify(rollbackM3(dbPath, { mode: flag === "--schema" ? "schema" : "soft" }), null, 2))
  } else {
    console.error(`unknown command: ${cmd}`)
    process.exit(2)
  }
}
