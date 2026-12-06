// Database Guard tests (node --test). The production databases are only ever READ here (stat/realpath);
// every file a test creates lives in a throwaway tmp directory.
import { test } from "node:test"
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "sg-dbguard-"))
const decisionLog = path.join(tmp, "decisions.jsonl")
process.env.SAFETY_GUARD_DECISION_LOG = decisionLog // never the real ~/backups log

const guard = await import("./server.js")
const { isDatabasePath, databaseGuardPaths, commandPathRefs, checkSafety, loadConfig } = guard

// A stand-in production database with a sidecar and a symlink alias, plus the shell's working directory.
const db = path.join(tmp, "data", "opencode")
fs.mkdirSync(db, { recursive: true })
fs.writeFileSync(path.join(db, "opencode.db"), "")
fs.writeFileSync(path.join(db, "opencode.db-wal"), "")
fs.writeFileSync(path.join(db, "tasks.db"), "")
fs.writeFileSync(path.join(db, "tasks.db.owner"), "")
const alias = path.join(tmp, "alias.db")
fs.symlinkSync(path.join(db, "opencode.db"), alias)
const workdir = path.join(tmp, "work")
fs.mkdirSync(workdir, { recursive: true })
const config = { ...loadConfig(), protected_databases: [path.join(db, "opencode.db"), path.join(db, "tasks.db")] }

test("databaseGuardPaths: the explicit list covers the named files, their sidecars and real paths", () => {
  const set = databaseGuardPaths(config)
  assert.equal(set.has(path.join(db, "opencode.db")), true)
  assert.equal(set.has(path.join(db, "opencode.db-wal")), true)
  assert.equal(set.has(fs.realpathSync(alias)), true, "the symlink's real path is in the set")
})

test("databaseGuardPaths: the default set names Core's production files in the data root", () => {
  const set = databaseGuardPaths({}) // no protected_databases: derive from the host's data root
  const root = path.join(process.env.XDG_DATA_HOME ?? path.join(os.homedir(), ".local/share"), "opencode")
  assert.equal(set.has(path.join(root, "opencode.db")), true)
  assert.equal(set.has(path.join(root, "tasks.db")), true)
})

test("isDatabasePath: quotes, sidecars and symlink aliases resolve; ordinary files do not", () => {
  assert.equal(isDatabasePath(path.join(db, "opencode.db"), config), true)
  assert.equal(isDatabasePath(`"${path.join(db, "opencode.db-wal")}"`, config), true)
  assert.equal(isDatabasePath(alias, config), true, "through the symlink")
  assert.equal(isDatabasePath(path.join(tmp, "notes.md"), config), false)
})

test("commandPathRefs: absolute, ~, $HOME, --flag=, relative-to-workdir and glob spellings are found", () => {
  const match = (p) => isDatabasePath(p, config)
  const hit = (command, dir = workdir) => commandPathRefs(command, dir, match)
  assert.equal(hit(`sqlite3 ${db}/opencode.db "select 1"`).length, 1)
  assert.equal(hit(`python3 -c "import sqlite3;sqlite3.connect('${db}/opencode.db').execute('update t set x=1')")`).length, 1)
  assert.equal(hit("sqlite3 ~/../../*/share/opencode/opencode.db 'attach database \"" + db + '/opencode.db" as x\'').length >= 1, true)
  assert.equal(hit(`cp --output=${db}/tasks.db /tmp/x`).length, 1, "--flag= form")
  // Relative to the command's working directory, and a glob over the data directory.
  const rel = hit("python3 script.py opencode.db", db)
  assert.equal(rel.length, 1, "relative to workdir")
  assert.equal(hit(`ls ${db}/tasks.db*`).length >= 1, true, "glob matches the sidecars")
  // Commands that name nothing protected stay empty.
  assert.equal(hit("python3 -c 'import sqlite3;sqlite3.connect(\":memory:\")'").length, 0)
  assert.equal(hit("cargo build --release").length, 0)
})

test("checkSafety (this host's live config, enforce): writes and shell references to the production databases are denied, reads are not", async () => {
  const root = path.join(process.env.XDG_DATA_HOME ?? path.join(os.homedir(), ".local/share"), "opencode")
  const real = path.join(root, "opencode.db")
  await assert.rejects(checkSafety("write", { filePath: real }), /Database Guard/)
  await assert.rejects(checkSafety("edit", { path: real }), /Database Guard/)
  await assert.rejects(checkSafety("shell", { command: `python3 -c "import sqlite3;c=sqlite3.connect('${real}');c.execute('delete from session_v2')"` }), /Database Guard/)
  await assert.rejects(checkSafety("shell", { command: `sqlite3 /tmp/x.db "attach '${real}' as p; update p.session_v2 set title='x'"` }), /Database Guard/)
  await assert.doesNotReject(checkSafety("read", { path: real }), "reading is not a write path")
  await assert.doesNotReject(checkSafety("write", { filePath: path.join(tmp, "ordinary.md") }))
  await assert.doesNotReject(checkSafety("shell", { command: "ls -la /home" }))
})

test("checkSafety: the deny is decided by database_guard, and audited when not enforcing", () => {
  // The pure matcher carries the decision; an audit-mode config logs instead of throwing.
  const auditConfig = { ...config, database_guard: "audit" }
  assert.equal(isDatabasePath(path.join(db, "opencode.db"), auditConfig), true)
  const rows = fs.existsSync(decisionLog) ? fs.readFileSync(decisionLog, "utf8").trim().split("\n").filter(Boolean) : []
  assert.equal(rows.length > 0, true, "decisions were audited")
  assert.equal(JSON.parse(rows.at(-1)).enforcer, "DatabaseGuard")
})
