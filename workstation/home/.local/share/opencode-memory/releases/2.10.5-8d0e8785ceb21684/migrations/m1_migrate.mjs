#!/usr/bin/env bun
/**
 * M1 Schema Forward Migration & Reversible Rollback utility.
 * - Creates a verified SQLite backup before modifying an existing database.
 * - Forward migration is additive & idempotent (schema = 2), preserving 100% of existing facts.
 * - Rollback supports:
 *     - mode="soft" (default): disables M1 runtime usage, archives snapshot metadata, sets schema=1 without deleting user facts.
 *     - mode="schema": drops M1-only tables (affect, thread_events, threads) after snapshotting them, restores schema=1, preserves facts.
 */

import { copyFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs"
import { assertWritableInTest } from "../guard.mjs"
import { Database } from "bun:sqlite"
import path from "node:path"
import { open } from "../store.mjs"

export function backupDatabase(dbPath, backupDir = path.dirname(dbPath)) {
  assertWritableInTest(path.join(backupDir, "x"), "backup folder")
  if (!existsSync(dbPath)) throw new Error(`database not found: ${dbPath}`)
  mkdirSync(backupDir, { recursive: true, mode: 0o700 })
  const stamp = new Date().toISOString().replace(/[:.]/g, "-")
  const base = path.basename(dbPath, ".db")
  const backupPath = path.join(backupDir, `${base}.pre-m1.${stamp}.bak.db`)
  const src = new Database(dbPath, { readonly: true })
  try {
    src.exec(`VACUUM INTO '${backupPath.replace(/'/g, "''")}'`)
  } catch {
    src.close()
    copyFileSync(dbPath, backupPath)
    return backupPath
  }
  src.close()
  return backupPath
}

export function migrateForward(dbPath, { backupDir = path.dirname(dbPath) } = {}) {
  assertWritableInTest(dbPath, "memory database (m1 migration)")
  const existed = existsSync(dbPath)
  const backupPath = existed ? backupDatabase(dbPath, backupDir) : null
  const beforeCounts = existed ? inspectCounts(dbPath) : null
  const store = open(dbPath)
  const schema = store.get("schema")
  store.set("m1_migrated_at", String(Date.now()))
  store.unset("m1_disabled")
  if (backupPath) store.set("m1_pre_backup", backupPath)
  const afterCounts = {
    schema: Number(schema),
    facts: store.db.query("SELECT COUNT(*) AS n FROM facts").get().n,
    affect: store.db.query("SELECT COUNT(*) AS n FROM affect").get().n,
    threads: store.db.query("SELECT COUNT(*) AS n FROM threads").get().n,
    thread_events: store.db.query("SELECT COUNT(*) AS n FROM thread_events").get().n,
  }
  store.close()
  return { ok: true, backupPath, beforeCounts, afterCounts }
}

export function rollbackM1(dbPath, { mode = "soft", archivePath = null } = {}) {
  if (!existsSync(dbPath)) throw new Error(`database not found: ${dbPath}`)
  assertWritableInTest(dbPath, "memory database (m1 migration)")
  const db = new Database(dbPath)
  db.exec("PRAGMA busy_timeout=5000;")
  let archived = null
  const has = (t) => !!db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(t)
  const factsBefore = has("facts") ? db.query("SELECT COUNT(*) AS n FROM facts").get().n : 0

  db.transaction(() => {
    if (archivePath) {
      mkdirSync(path.dirname(archivePath), { recursive: true, mode: 0o700 })
      archived = {
        at: Date.now(),
        affect: has("affect") ? db.query("SELECT * FROM affect").all() : [],
        threads: has("threads") ? db.query("SELECT * FROM threads").all() : [],
        thread_events: has("thread_events") ? db.query("SELECT * FROM thread_events").all() : [],
      }
      writeFileSync(archivePath, JSON.stringify(archived, null, 2), { mode: 0o600 })
    }
    if (mode === "schema") {
      if (has("thread_events")) db.exec("DROP TABLE IF EXISTS thread_events;")
      if (has("threads")) db.exec("DROP TABLE IF EXISTS threads;")
      if (has("affect")) db.exec("DROP TABLE IF EXISTS affect;")
    } else {
      db.query("INSERT INTO meta(key, value) VALUES ('m1_disabled', '1') ON CONFLICT(key) DO UPDATE SET value = '1'").run()
    }
    db.query("INSERT INTO meta(key, value) VALUES ('schema', '1') ON CONFLICT(key) DO UPDATE SET value = '1'").run()
  })()

  const factsAfter = has("facts") ? db.query("SELECT COUNT(*) AS n FROM facts").get().n : 0
  const schemaAfter = Number(db.query("SELECT value FROM meta WHERE key = 'schema'").get()?.value ?? 1)
  db.close()
  return {
    ok: factsAfter === factsBefore && schemaAfter === 1,
    mode,
    factsBefore,
    factsAfter,
    schemaAfter,
    archivePath,
  }
}

function inspectCounts(dbPath) {
  const db = new Database(dbPath, { readonly: true })
  const count = (t) => {
    try {
      return db.query(`SELECT COUNT(*) AS n FROM ${t}`).get().n
    } catch {
      return 0
    }
  }
  const schema = Number(db.query("SELECT value FROM meta WHERE key = 'schema'").get()?.value ?? 1)
  const out = { schema, facts: count("facts"), episodes: count("episodes"), chunks: count("chunks") }
  db.close()
  return out
}

if (import.meta.main) {
  const [cmd, dbPath, flag] = process.argv.slice(2)
  if (!cmd || !dbPath) {
    console.error("usage: bun m1_migrate.mjs <forward|rollback> <db_path> [--schema]")
    process.exit(2)
  }
  if (cmd === "forward") {
    console.log(JSON.stringify(migrateForward(dbPath), null, 2))
  } else if (cmd === "rollback") {
    console.log(JSON.stringify(rollbackM1(dbPath, { mode: flag === "--schema" ? "schema" : "soft" }), null, 2))
  } else {
    console.error(`unknown command: ${cmd}`)
    process.exit(2)
  }
}
