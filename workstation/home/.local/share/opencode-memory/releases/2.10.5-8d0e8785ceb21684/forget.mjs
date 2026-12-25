// UEG deletion: forgetting a file takes everything derived from it out of Memory, wherever it was copied to.
//
// The file on disk is the user's and stays as it is. What goes: its elements and their occurrences, revisions no other file
// shares, paths, history, open identity questions, explanations, every pin into it (an element or region pin, whoever made
// it), and the relations that touch its elements (REVOKED; with erase, their claims and the journal about it are scrubbed
// too). What rested on those pins is re-examined: a relation it backed leaves the network, a fact it backed is marked to be
// verified again. The path is recorded as forgotten, so no later sync, in any worktree of the repository, indexes it again.

import fs from "node:fs"
import path from "node:path"
import { createHash } from "node:crypto"
import * as R from "./relations.mjs"
import { dropUnpinnedBlobs, forgetKey, forgetMark, placeOf, settle } from "./elements.mjs"
import { ensureSchema } from "./headers.mjs" // headers, elements and workspace tables: forget may be the first call to write
import { treeOf } from "./workspace.mjs"
import { dropBytes } from "./region.mjs"
import { forgetText } from "./find.mjs"

const pathKey = forgetKey
const inList = (n) => Array.from({ length: n }, () => "?").join(",")
function chunked(db, sql, ids, ...pre) {
  const out = []
  for (let i = 0; i < ids.length; i += 400) {
    const part = ids.slice(i, i + 400)
    out.push(...db.query(sql.replace("(%)", `(${inList(part.length)})`)).all(...pre, ...part))
  }
  return out
}
function chunkedRun(db, sql, ids, ...pre) {
  for (let i = 0; i < ids.length; i += 400) {
    const part = ids.slice(i, i + 400)
    db.query(sql.replace("(%)", `(${inList(part.length)})`)).run(...pre, ...part)
  }
}

/**
 * Forget a file (an absolute path in a recorded tree). `erase`: also scrub the words relations and the journal kept about it.
 * Returns what went.
 */
export function forgetFile(store, file, { erase = false, actor = "user" } = {}) {
  const db = store.db
  ensureSchema(db)
  const t = treeOf(store, path.resolve(file))
  if (!t) return { error: "not_in_a_known_tree" }
  const tree = t.tree
  const place = placeOf(db, tree)
  const key = place.key
  const repoRel = place.prefix + t.rel
  const arts = db.query("SELECT DISTINCT artifact_id FROM ueg_artifact_paths WHERE repo_key = ? AND rel_path = ?").all(key, repoRel).map((r) => r.artifact_id)
  const out = { file: repoRel, artifacts: arts.length, elements: 0, pins: 0, relations_revoked: 0, relations_stale: 0, facts_to_verify: 0, headers: 0 }
  db.transaction(() => {
    db.query("INSERT OR REPLACE INTO ueg_forgotten(repo_key, path_key, at, actor) VALUES (?, ?, ?, ?)").run(key, pathKey(key, repoRel), Date.now(), actor)
    // every version of it known, and the bytes on disk now: forgotten under any later name too
    const known = arts.length ? chunked(db, "SELECT revision_id FROM ueg_history WHERE artifact_id IN (%)", arts).map((r) => r.revision_id) : []
    try {
      known.push(`rev:${createHash("sha256").update(fs.readFileSync(path.resolve(file))).digest("hex")}`)
    } catch {}
    for (const rev of new Set(known)) db.query("INSERT OR IGNORE INTO ueg_forgotten_revs(repo_key, revision_id, path_key) VALUES (?, ?, ?)").run(key, rev, pathKey(key, repoRel))
    dropBytes(known) // the bytes kept in this process for re-parsing a region go too
    if (!arts.length) return
    // its elements' text as keyed digests: the file edited and renamed later is still this file
    for (const r of chunked(db, "SELECT DISTINCT norm_hash FROM ueg_occurrences WHERE artifact_id IN (%)", arts))
      if (r.norm_hash) db.query("INSERT OR IGNORE INTO ueg_forgotten_marks(repo_key, path_key, mark) VALUES (?, ?, ?)").run(key, pathKey(key, repoRel), forgetMark(key, r.norm_hash))
    // its elements: those found in it and nowhere else (an element moved out of it, or also in another file, stays)
    const inIt = new Set([...chunked(db, "SELECT id FROM ueg_elements WHERE artifact_id IN (%)", arts), ...chunked(db, "SELECT DISTINCT element_id AS id FROM ueg_occurrences WHERE artifact_id IN (%)", arts)].map((r) => r.id))
    const artSet = new Set(arts)
    const elsewhere = new Set(chunked(db, "SELECT DISTINCT element_id AS id, artifact_id FROM ueg_occurrences WHERE element_id IN (%)", [...inIt]).filter((r) => !artSet.has(r.artifact_id)).map((r) => r.id))
    const els = [...inIt].filter((id) => !elsewhere.has(id))
    const nodes = [...arts, ...els]
    out.elements = els.length
    // pins into it, and what they backed
    // (an element pin keeps its artifact as session_id: a pin on an element that has since left the file, taken while it was
    // in it, holds the file's bytes too)
    const pins = [...new Set([...chunked(db, "SELECT id FROM pins WHERE kind IN ('element', 'region') AND block IN (%)", nodes),
      ...chunked(db, "SELECT id FROM pins WHERE kind IN ('element', 'region') AND session_id IN (%)", arts)].map((r) => r.id))]
    const owners = [...new Set(chunked(db, "SELECT DISTINCT owner FROM pin_refs WHERE pin_id IN (%)", pins).map((r) => r.owner))]
    chunkedRun(db, "DELETE FROM pins WHERE id IN (%)", pins)
    out.pins = pins.length
    // the bytes those pins kept go with them (a blob another pin still holds, e.g. the same bytes in another file, stays)
    out.blobs = dropUnpinnedBlobs(store)
    // relations that touch it: revoked (they were about this file)
    const touching = [...new Set([...chunked(db, "SELECT n FROM links WHERE src IN (%)", nodes), ...chunked(db, "SELECT n FROM links WHERE dst IN (%)", nodes)].map((r) => r.n))]
    for (const n of touching) {
      const l = R.get(store, n)
      if (l.state !== "REVOKED") R.revoke(store, n, actor), out.relations_revoked++
      // its words go either way (a claim quotes what the file said); with erase the relation itself goes
      db.query("UPDATE links SET claim = '(forgotten)', evidence = '[]' WHERE n = ?").run(n)
    }
    // relations and facts that rested on its pins but are about something else: out of the network / verified again
    const rest = owners.filter((o) => !(o.startsWith("link:") && touching.includes(Number(o.slice(5)))))
    out.relations_stale = settle(store, rest, actor).length
    out.facts_to_verify = rest.filter((o) => o.startsWith("fact:")).length
    // explanations, open questions, indexes
    // an explanation of it, or one of anything else that cites its bytes (its text may quote them)
    const gonePins = new Set(pins)
    const nodeSet = new Set(nodes)
    const headers = db.query("SELECT id, subject, cites FROM ueg_headers").all().filter((h) => nodeSet.has(h.subject) || JSON.parse(h.cites || "[]").some((c) => gonePins.has(c))).map((h) => h.id)
    out.headers = headers.length
    chunkedRun(db, "DELETE FROM ueg_headers WHERE id IN (%)", headers)
    // their journal too (proposed, verified, disputed: a verdict's reason may quote the cited bytes), whatever its subject
    out.header_events = chunked(db, "SELECT COUNT(*) AS n FROM ueg_events WHERE kind LIKE 'header_%' AND json_extract(data, '$.header') IN (%)", headers).reduce((a, r) => a + r.n, 0)
    chunkedRun(db, "DELETE FROM ueg_events WHERE kind LIKE 'header_%' AND json_extract(data, '$.header') IN (%)", headers)
    // elements that stay (moved out of it, or also elsewhere): what their history says about this file goes (a move already made
    // the file they are in now their home)
    const kept = [...inIt].filter((id) => elsewhere.has(id))
    const about = (data) => arts.some((a) => data.includes(a)) || data.includes(JSON.stringify(repoRel).slice(1, -1)) || data.includes(JSON.stringify(t.rel).slice(1, -1))
    const evs = chunked(db, "SELECT rowid AS r, data FROM ueg_events WHERE subject IN (%)", kept).filter((e) => e.data && about(e.data)).map((e) => e.r)
    chunkedRun(db, "DELETE FROM ueg_events WHERE rowid IN (%)", evs)
    out.history_scrubbed = evs.length
    chunkedRun(db, "DELETE FROM ueg_pending WHERE artifact_id IN (%)", arts)
    const revs = [...new Set(chunked(db, "SELECT revision_id FROM ueg_history WHERE artifact_id IN (%)", arts).map((r) => r.revision_id))]
    // the words and vectors it was searched by
    forgetText(db, arts)
    chunkedRun(db, "DELETE FROM ueg_occurrences WHERE artifact_id IN (%)", arts)
    chunkedRun(db, "DELETE FROM ueg_elements WHERE id IN (%)", els)
    chunkedRun(db, "DELETE FROM ueg_history WHERE artifact_id IN (%)", arts)
    chunkedRun(db, "DELETE FROM ueg_locations WHERE artifact_id IN (%)", arts)
    chunkedRun(db, "DELETE FROM ueg_artifact_paths WHERE artifact_id IN (%)", arts)
    chunkedRun(db, "DELETE FROM ueg_artifacts WHERE id IN (%)", arts)
    // a revision another file still holds (the same bytes elsewhere) stays; one only this file had goes
    for (const rev of revs)
      if (!db.query("SELECT 1 FROM ueg_history WHERE revision_id = ? LIMIT 1").get(rev)) db.query("DELETE FROM ueg_revisions WHERE id = ?").run(rev)
    if (erase) {
      chunkedRun(db, "DELETE FROM ueg_events WHERE subject IN (%)", nodes)
      chunkedRun(db, "UPDATE log SET detail = NULL WHERE fact_id IN (%)", touching.map((n) => `link:${n}`))
      chunkedRun(db, "DELETE FROM pin_refs WHERE owner IN (%)", touching.map((n) => `link:${n}`))
      chunkedRun(db, "DELETE FROM links WHERE n IN (%)", touching)
      out.relations_erased = touching.length
    }
    db.query("INSERT INTO ueg_events(at, kind, subject, data, actor) VALUES (?, ?, ?, ?, ?)").run(Date.now(), "file_forgotten", `path:${key}:${erase ? "(erased)" : repoRel}`, JSON.stringify({ ...out, file: erase ? null : repoRel, erase }), actor)
  })()
  return out
}

/** When this file (an absolute path in a recorded tree) was forgotten at the user's request, or null. Its content is not looked at. */
export function forgottenAt(store, file) {
  const db = store.db ?? store
  const t = treeOf(store, path.resolve(file))
  if (!t) return null
  const place = placeOf(db, t.tree)
  return db.query("SELECT at FROM ueg_forgotten WHERE repo_key = ? AND path_key = ?").get(place.key, pathKey(place.key, place.prefix + t.rel))?.at ?? null
}

/** Index a forgotten file again (the user changed their mind): its path is no longer excluded; the next sync reads it as new. */
export function unforget(store, file) {
  const db = store.db
  const t = treeOf(store, path.resolve(file))
  if (!t) return { error: "not_in_a_known_tree" }
  const place = placeOf(db, t.tree)
  const r = db.query("DELETE FROM ueg_forgotten WHERE repo_key = ? AND path_key = ?").run(place.key, pathKey(place.key, place.prefix + t.rel))
  db.query("DELETE FROM ueg_forgotten_revs WHERE repo_key = ? AND path_key = ?").run(place.key, pathKey(place.key, place.prefix + t.rel))
  // its marks, and the same marks under the name it was forgotten by (a file that followed a forgotten one carries them):
  // taken back, it is not held back by its earlier self
  const own = db.query("SELECT mark FROM ueg_forgotten_marks WHERE repo_key = ? AND path_key = ?").all(place.key, pathKey(place.key, place.prefix + t.rel)).map((r) => r.mark)
  chunkedRun(db, "DELETE FROM ueg_forgotten_marks WHERE repo_key = ? AND mark IN (%)", own, place.key)
  db.query("DELETE FROM ueg_forgotten_marks WHERE repo_key = ? AND path_key = ?").run(place.key, pathKey(place.key, place.prefix + t.rel))
  return { restored: r.changes > 0 }
}
