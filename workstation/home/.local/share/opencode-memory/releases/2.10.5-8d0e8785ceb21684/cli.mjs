#!/usr/bin/env bun
// opencode-memory: the memory from the command line.
//
//   cli.mjs sync [--force] [--limit N] [--session ses_…] [--parallel N] [--timeout S]   read conversations into memory (all quiet ones; --force: all)
//   cli.mjs search <query> [--history]                                      what is known, with scores
//   cli.mjs chats <query>                                                   earlier conversations by words
//   cli.mjs profile                                                         the block every request carries
//   cli.mjs upkeep                                                          expire, promote, count habits, vectors, cards
//   cli.mjs stats                                                           counts, and what came unasked in the last 7 days
//   cli.mjs recalls [--limit N]                                             the latest auto-recall decisions (ids, scores, times; no words)
//   cli.mjs export                                                          every fact as JSON lines (with evidence)
//   cli.mjs maintain [--apply | --undo [--run ID]]                          today's gates over the facts in force: a dry run by default (counts
//                                                                           by gate); --apply makes the failures candidates again (logged, nothing
//                                                                           deleted); --undo puts the latest run (or --run) back
//   cli.mjs companion-status                                                M3 maintenance state (last run, reflections, open threads)
//   cli.mjs consolidate [--force]                                            run M3 maintenance now (when due; --force: now regardless)
//   cli.mjs recover [--days N] [--apply]                                    inspect or requeue failed/deferred/skipped sessions from the last N days
//   cli.mjs held [N --keep]                                                 erases whose message changed after their review: each with the
//                                                                           conversations that may hold its words (kept from every model
//                                                                           until decided); --keep: nothing more of it is taken back
// --data DIR: another memory folder (default ~/.local/share/opencode-memory). The model is the user's Memory pick, through the
// OpenCode service (its credentials are read, never printed).

import { createMemory } from "./engine.mjs"
import { httpChat } from "./llm.mjs"
import { match } from "./segment.mjs"

const argv = process.argv.slice(2)
const flag = (name) => argv.includes(name)
const value = (name, fallback) => (argv.includes(name) ? argv[argv.indexOf(name) + 1] : fallback)
// Flags that take no value: the word after them is a positional (Codex on #73: "search --no-rag heliotrope" lost its query).
const BOOLEAN = new Set(["--force", "--history", "--no-rag", "--apply", "--undo", "--ids", "--keep"])
const positional = argv.filter((a, i) => !a.startsWith("--") && !(i > 0 && argv[i - 1].startsWith("--") && !BOOLEAN.has(argv[i - 1])))
const command = positional[0]

const memory = createMemory({
  ...(value("--data") ? { dataDir: value("--data") } : {}),
  ...(value("--db") ? { opencodeDB: value("--db") } : {}),
  chat: ["sync", "sleep"].includes(command) ? httpChat() : undefined,
  ...(value("--pick") ? { pick: value("--pick") } : {}),
  ...(flag("--no-rag") ? { rag: false } : {}),
  // A local model reads a 48,000-character batch in about two minutes (qwen-27b, 2026-11-30): give it longer than the default.
  ...(value("--timeout") ? { askTimeoutMs: Number(value("--timeout")) * 1000 } : {}),
})
const print = (x) => console.log(typeof x === "string" ? x : JSON.stringify(x, null, 1))

try {
  if (command === "sync") {
    const force = flag("--force")
    const only = value("--session")
    const listed = value("--sessions") ? (await Bun.file(value("--sessions")).text()).split("\n").map((l) => l.trim()).filter(Boolean) : null
    const list = only ? [only] : listed ?? (await memory.due({ force }))
    const limit = Number(value("--limit", list.length))
    const parallel = Math.max(1, Math.min(4, Number(value("--parallel", 1))))
    const queue = list.slice(0, limit)
    let done = 0
    const totals = { sessions: 0, proposed: 0, kept: 0, add: 0, duplicate: 0, supersede: 0, conditional: 0, dispute: 0, failed: 0, dropped: {} }
    const started = Date.now()
    const worker = async () => {
      while (queue.length) {
        const sessionID = queue.shift()
        try {
          const report = await memory.extractOne(sessionID, { force: true })
          if (report) {
            totals.sessions++
            totals.proposed += report.proposed
            totals.kept += report.kept
            for (const [k, v] of Object.entries(report.actions)) totals[k] = (totals[k] ?? 0) + v
            for (const [k, v] of Object.entries(report.dropped)) totals.dropped[k] = (totals.dropped[k] ?? 0) + v
          }
        } catch (error) {
          totals.failed++
          console.error(`${sessionID}: ${String(error?.message ?? error).slice(0, 200)}`)
          // The provider's account said no: the rest of the queue would only fail the same way.
          if (error?.code === "MODEL_UNAVAILABLE") queue.length = 0
        }
        done++
        if (done % 10 === 0) console.error(`${done}/${limit} ${Math.round((Date.now() - started) / 1000)} s`)
      }
    }
    await Promise.all(Array.from({ length: parallel }, worker))
    totals.withdrawn = memory.withdrawGone()
    totals.upkeep = await memory.upkeep()
    totals.seconds = Math.round((Date.now() - started) / 1000)
    print(totals)
  } else if (command === "aliases") {
    const { applyAlias } = await import("./sleep.mjs")
    if (value("--apply")) print({ applied: value("--apply").split(",").map((n) => applyAlias(memory.store, Number(n))) })
    else print(memory.store.db.query("SELECT n, keep, merge, names, status FROM alias_proposals ORDER BY n").all().map((r) => ({ ...r, names: JSON.parse(r.names) })))
  } else if (command === "sleep") {
    print(await memory.sleep({ force: true }))
  } else if (command === "index") {
    print(await memory.indexAll())
  } else if (command === "search") {
    const found = await memory.recall.search(positional.slice(1).join(" "), { history: flag("--history"), limit: Number(value("--limit", 8)) })
    print({
      reranked: found.reranked,
      ms: found.ms,
      results: found.results.map((r) => ({ score: +r.score.toFixed(3), relevance: +r.relevance.toFixed(3), id: r.fact.id, status: r.fact.status, kind: r.fact.kind, text: r.fact.text })),
    })
  } else if (command === "chats") {
    print(memory.store.searchTurns(match(positional.slice(1).join(" ")), { limit: 10 }).map((r) => ({ session: r.session_id, seq: r.seq, who: r.role, at: new Date(r.at).toISOString().slice(0, 16), text: r.text.slice(0, 200) })))
  } else if (command === "profile") {
    print(memory.profile().text || "(empty)")
  } else if (command === "upkeep") {
    print(await memory.upkeep())
  } else if (command === "stats") {
    print(memory.store.stats())
  } else if (command === "maintain") {
    const { maintain, undo } = await import("./maintain.mjs")
    if (flag("--undo")) print(undo(memory.store, { run: value("--run", null) }))
    else {
      const { ids, ...report } = maintain(memory.store, { apply: flag("--apply") })
      if (flag("--apply")) memory.refreshCards()
      print(flag("--ids") ? { ...report, ids } : report)
    }
  } else if (command === "recalls") {
    print({ last_7_days: memory.store.recallStats(), latest: memory.store.recalls({ limit: Number(value("--limit", 20)) }).map(({ n, at, session_id, message_id, ...row }) => ({ n, at: new Date(at).toLocaleString("sv-SE"), session: session_id, message: message_id, ...row })) })
  } else if (command === "companion-status") {
    print(memory.companionStatus())
  } else if (command === "consolidate") {
    print(await memory.companionMaintenance({ force: flag("--force") }))
  } else if (command === "held") {
    const n = positional[1] === undefined ? null : Number(positional[1])
    if (n === null) {
      const { heldHolders } = await import("./withdraw.mjs")
      const { Database } = await import("bun:sqlite")
      const core = new Database(memory.options.opencodeDB, { readonly: true })
      const title = (() => { try { return core.query("SELECT title FROM session_v2 WHERE id = ?") } catch { return null } })()
      const list = []
      for (const h of memory.store.heldErases()) {
        const holders = await memory.ordered(() => heldHolders(memory.store, core, h), { always: true })
        list.push({ ...h, holders: holders.map((id) => ({ id, title: title?.get(id)?.title ?? null })) })
      }
      print(list)
      core.close()
    } else {
      const how = flag("--keep") ? "keep" : null
      if (!Number.isInteger(n) || !how) throw new Error("held N --keep (or memory_forget held N resolve whole, in a conversation)")
      if (!memory.store.heldErases().some((h) => h.n === n)) {
        const now = memory.store.withdrawalState(n)
        throw new Error(now?.resolved ? `#${n} was decided before: ${now.resolved}` : `#${n} is no held erase`)
      }
      const done = await memory.ordered(() => memory.store.resolveHeld(n, how), { always: true })
      const now = memory.store.withdrawalState(n)
      print(done ? { held: n, resolved: how, note: "its words stay" } : { held: n, resolved: now?.resolved, note: "decided before" })
    }
  } else if (command === "recover") {
    const days = Number(value("--days", 7))
    print(memory.recoverBacklog({ sinceDays: days, apply: flag("--apply") }))
  } else if (command === "export") {
    for (const fact of memory.store.facts({ status: ["active", "candidate", "superseded", "disputed", "expired", "retracted"] }))
      console.log(JSON.stringify(memory.store.fact(fact.id)))
  } else {
    print("usage: cli.mjs sync|search|chats|profile|upkeep|stats|recalls|maintain|export [--data DIR]")
    process.exitCode = 2
  }
} finally {
  memory.close()
}
