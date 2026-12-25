// UEG L4: the virtual semantic header of a file or an element: what is known about it, each part saying where it comes from.
//
// Deterministic parts are read now from their authorities: the parser's projection (outline, imports, calls, lines), git and
// the workspace record (repository, tree, branch, roles), the relation network (asserted relations, by state). They are facts
// about the bytes as they are.
//
// Inferred parts (what it is for, how it is used, a caution) are a model's or an agent's words. They are never given as fact:
// each carries its author, the pins on source bytes it cites, and a status:
//   unverified  proposed, cited, not checked by anyone else
//   verified    checked by a verifier other than its author against the cited source text
//   disputed    a verifier found the source does not say it
//   stale       the element (or file) changed since: its bytes hash differently from those it was written about
// A header cites pins (bytes of files or of the conversation), never another header: one explanation cannot be the proof of
// another, so explanations cannot prove each other in a circle. A stale header stays in the journal, not in the header.
//
// Explanations are made when asked for, for the element asked about, and kept by the element's bytes hash: the same bytes are
// never explained twice, an unchanged function keeps its explanation when the rest of its file changes, and nothing is spent
// on files nobody asked about.

import fs from "node:fs"
import { randomBytes } from "node:crypto"
import * as P from "./pins.mjs"
import { elementsOf, ensureSchema as elementsSchema, exclusive, pinElement, readNow } from "./elements.mjs"
import { git } from "./workspace.mjs"
import { callersOf, resolveCall } from "./calls.mjs"
import { readerFor } from "./access.mjs"

const newId = () => `hdr:${randomBytes(12).toString("base64url")}`
const FIELDS = new Set(["purpose", "usage", "caution", "summary", "role"])

export function ensureSchema(db) {
  elementsSchema(db)
  db.exec(`
    CREATE TABLE IF NOT EXISTS ueg_headers(
      id TEXT PRIMARY KEY, subject TEXT NOT NULL, field TEXT NOT NULL, text TEXT NOT NULL, basis_hash TEXT NOT NULL,
      author TEXT NOT NULL, cites TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unverified', verifier TEXT, why TEXT,
      created_at INTEGER NOT NULL, checked_at INTEGER);
    CREATE INDEX IF NOT EXISTS ueg_headers_subject ON ueg_headers(subject, field);`)
}

const event = (db, kind, subject, data, actor) =>
  db.query("INSERT INTO ueg_events(at, kind, subject, data, actor) VALUES (?, ?, ?, ?, ?)").run(Date.now(), kind, subject, JSON.stringify(data ?? {}), actor)

/** What a header is about: an element, or a file. */
export const subjectOf = (store, id) => (store.db ?? store).query("SELECT subject FROM ueg_headers WHERE id = ?").get(id)?.subject ?? null

/** The hash an inferred header about a subject is bound to: an element's bytes, or a file's revision. */
function basisOf(store, subject) {
  const db = store.db ?? store
  if (subject.startsWith("el:")) {
    const r = readNow(store, subject)
    return r.bytes ? { hash: P.sha(r.bytes), at: r.at } : { hash: null, why: r.why }
  }
  if (subject.startsWith("art:")) {
    const l = db.query("SELECT revision_id FROM ueg_locations WHERE artifact_id = ? ORDER BY observed_at DESC LIMIT 1").get(subject)
    return l ? { hash: l.revision_id } : { hash: null, why: "gone" }
  }
  return { hash: null, why: "unknown subject" }
}

/**
 * Inferred parts about a subject, each with its status as of now (stale when its subject's bytes changed). `reader`: the
 * request's reader (access.mjs), which admits each part handed out; none for the write side (is there one already).
 */
export function inferred(store, subject, { all = false, reader = null } = {}) {
  const db = store.db ?? store
  ensureSchema(db)
  const b = basisOf(store, subject)
  return db.query("SELECT * FROM ueg_headers WHERE subject = ? ORDER BY created_at").all(subject)
    .map((h) => ({ id: h.id, field: h.field, text: h.text, author: h.author, cites: JSON.parse(h.cites), verifier: h.verifier, why: h.why,
      status: h.basis_hash === b.hash ? h.status : "stale", created_at: h.created_at }))
    .filter((h) => (all || h.status !== "stale") && (!reader || reader.header(h)))
}

/**
 * Propose an inferred part. `cites`: pins (ids, already in the registry) on source bytes that say it: they must verify now and
 * at least one must be on the subject itself. Nothing else counts as a citation. Returns the header row.
 */
export function propose(store, { subject, field, text, author, cites }) {
  const db = store.db ?? store
  ensureSchema(db)
  if (!FIELDS.has(field)) throw Object.assign(new Error(`unknown header field ${field}`), { code: "BAD_FIELD" })
  if (!author) throw Object.assign(new Error("a header names its author"), { code: "NO_AUTHOR" })
  if (!text?.trim()) throw Object.assign(new Error("an empty header says nothing"), { code: "EMPTY" })
  const b = basisOf(store, subject)
  if (!b.hash) throw Object.assign(new Error(`${subject} cannot be read now: ${b.why}`), { code: "UNREADABLE" })
  const pins = (cites ?? []).map((id) => store.pin(id))
  if (!pins.length || pins.some((p) => !p)) throw Object.assign(new Error("a header cites pins on source bytes"), { code: "UNCITED" })
  for (const p of pins) {
    const bytes = P.read(null, p)
    if (!bytes || P.verify(p, bytes).state !== "valid") throw Object.assign(new Error(`pin ${p.id} does not verify now`), { code: "UNPINNED" })
  }
  const onSubject = (p) => (subject.startsWith("el:") ? p.kind === "element" && p.block === subject : p.kind === "element" && p.session_id === subject)
  if (!pins.some(onSubject)) throw Object.assign(new Error(`no cited pin is on ${subject}`), { code: "OFF_SUBJECT" })
  const id = newId()
  db.query("INSERT INTO ueg_headers(id, subject, field, text, basis_hash, author, cites, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
    .run(id, subject, field, text.trim().slice(0, 4000), b.hash, author, JSON.stringify(pins.map((p) => p.id)), Date.now())
  for (const p of pins) store.addPin?.(p, `header:${id}`, "cites")
  event(db, "header_proposed", subject, { header: id, field, author, cites: pins.map((p) => p.id) }, author)
  return db.query("SELECT * FROM ueg_headers WHERE id = ?").get(id)
}

// Who wrote an explanation and who checks it, as "model:<provider/model> for agent:<agent>@<session>". The parties: the model
// and the session (agent:build@ses_1 and agent:review@ses_1 are one session; an agent name alone is a role every session
// has, not a party). A verifier who shares the model or the session with the author is the author. A side whose model is
// not known cannot be told apart from the author: refused (Codex round 2 on UEG).
const UNKNOWN = new Set(["?", "host", "unknown", ""])
const partiesOf = (s) => {
  const out = { models: new Set(), sessions: new Set() }
  // provider/model, case and variant (#low, #medium) aside: the same model at another effort is the same model
  for (const m of String(s).matchAll(/\bmodel:([^\s,;()]+)/g)) {
    const id = m[1].split("#")[0].toLowerCase()
    if (!UNKNOWN.has(id)) out.models.add(id)
  }
  for (const m of String(s).matchAll(/\bagent:[^\s@,;()]*@([^/\s,;()]+)/g)) if (!UNKNOWN.has(m[1])) out.sessions.add(m[1])
  return out
}
const shares = (a, b) => [...a].some((x) => b.has(x))
const sameParty = (verifier, author) => {
  const v = partiesOf(verifier), a = partiesOf(author)
  return String(verifier) === String(author) || shares(v.models, a.models) || shares(v.sessions, a.sessions)
}

/**
 * Check an inferred part against the source text its pins cite, by a verifier other than its author. `judge(claim, texts)`
 * answers {holds: boolean, why}; it sees the claim and the cited bytes as they are now, nothing else (not other headers).
 */
export async function verify(store, id, { verifier, judge }) {
  const db = store.db ?? store
  ensureSchema(db)
  const h = db.query("SELECT * FROM ueg_headers WHERE id = ?").get(id)
  if (!h) throw Object.assign(new Error(`no header ${id}`), { code: "NO_HEADER" })
  if (!verifier || sameParty(verifier, h.author)) throw Object.assign(new Error("a header is verified by someone other than its author"), { code: "SELF_VERIFY" })
  if (!partiesOf(verifier).models.size || !partiesOf(h.author).models.size)
    throw Object.assign(new Error("the model of the verifier or of the author is not known: it cannot be told apart from the author"), { code: "IDENTITY_UNKNOWN" })
  if (basisOf(store, h.subject).hash !== h.basis_hash) return { status: "stale" }
  const texts = []
  for (const pid of JSON.parse(h.cites)) {
    const p = store.pin(pid)
    const bytes = p && P.read(null, p)
    if (!bytes || P.verify(p, bytes).state !== "valid") return { status: "stale", why: `pin ${pid} no longer verifies` }
    texts.push(P.spanText(p, bytes))
  }
  const v = await judge(h.text, texts)
  const status = v?.holds === true ? "verified" : "disputed"
  // recorded after any forget that ran while the judge answered, and only if the header and the pins it cites are still there
  // (a verdict's reason may quote the cited bytes: it must not come back after the file was forgotten)
  return exclusive(store, () => {
    if (!db.query("SELECT 1 FROM ueg_headers WHERE id = ?").get(id)) return { status: "gone", why: "the explanation was removed while it was being checked" }
    if (JSON.parse(h.cites).some((pid) => !store.pin(pid))) return { status: "stale", why: "a cited pin was removed while it was being checked" }
    // the source as it is now, again: a verdict on bytes that changed while the judge read them is not recorded
    if (basisOf(store, h.subject).hash !== h.basis_hash) return { status: "stale", why: "the source changed while it was being checked" }
    for (const pid of JSON.parse(h.cites)) {
      const p = store.pin(pid)
      const bytes = P.read(null, p)
      if (!bytes || P.verify(p, bytes).state !== "valid" || P.spanText(p, bytes) !== texts[JSON.parse(h.cites).indexOf(pid)])
        return { status: "stale", why: `pin ${pid} changed while it was being checked` }
    }
    db.query("UPDATE ueg_headers SET status = ?, verifier = ?, why = ?, checked_at = ? WHERE id = ?").run(status, verifier, String(v?.why ?? "").slice(0, 1000), Date.now(), id)
    event(db, "header_" + status, h.subject, { header: id, verifier, why: v?.why ?? null }, verifier)
    return { status, why: v?.why ?? null }
  })
}

/**
 * An explanation of an element when it is asked for: the current one for its bytes if there is one (no model call), else the
 * model's (`explain(text, context) → string`), pinned to the element and recorded as unverified.
 */
export async function explainOnDemand(store, { element, field = "purpose", author, explain }) {
  const have = inferred(store, element).find((h) => h.field === field)
  if (have) return { ...have, cached: true }
  const who = () => (typeof author === "function" ? author() : author)
  const pin = pinElement(store, { element, origin: "ueg-explain" })
  const text = P.spanText(pin, P.read(null, store.pin(pin.id)))
  const at = readNow(store, element).at
  const said = await explain(text, { path: at.path, kind: at.kind, file: at.rel })
  // recorded after any forget that ran while the model answered: a pin it dropped is not cited back into the graph
  return exclusive(store, () => {
    if (!store.pin(pin.id)) throw Object.assign(new Error("the element's file was forgotten while it was being explained"), { code: "FORGOTTEN" })
    const h = propose(store, { subject: element, field, text: said, author: who(), cites: [pin.id] })
    return { id: h.id, field, text: h.text, author: who(), cites: [pin.id], status: "unverified", cached: false }
  })
}

/**
 * The header of a file (and of one element of it, when named): deterministic parts first, each with its source, then the
 * inferred parts with their status.
 */
export function header(store, { tree, rel, element = null, reader = null }) {
  const db = store.db ?? store
  ensureSchema(db)
  // The request's reader (access.mjs): it admits the inferred parts and the relations a header hands out.
  reader = readerFor(store, { reader })
  const e = elementsOf(store, tree, rel)
  if (!e) return null
  const t = db.query("SELECT * FROM ueg_trees WHERE path = ?").get(fs.realpathSync(tree))
  const repo = t?.repo_id ? db.query("SELECT id, name, origin FROM ueg_repos WHERE id = ?").get(t.repo_id) : null
  const roles = db.query("SELECT role, basis FROM ueg_roles WHERE tree_id = ?").all(t.id)
  // Report history for the same revision as file.head. A worktree can advance between
  // observations. An unborn or unidentified revision has no history we can attribute.
  const hasHistory = t.kind === "worktree" && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(t.head) && !/^0+$/.test(t.head)
  const last = hasHistory
    ? git(t.path, ["--literal-pathspecs", "log", "-1", "--format=%h%x00%cI%x00%s", t.head, "--", rel])?.trim().split("\0")
    : null
  const top = e.elements.filter((x) => !x.path.includes(".") && !x.path.includes("/"))
  const out = {
    artifact: e.artifact,
    revision: e.revision,
    file: { rel, tree: t.path, kind: t.kind, branch: t.branch, head: t.head, source: "workspace" },
    repository: repo ? { ...repo, source: "git" } : null,
    roles: roles.map((r) => ({ ...r, source: "workspace" })),
    parse: { adapter: e.adapter, coverage: e.coverage, errors: e.errors, source: "parser" },
    outline: { elements: top.filter((x) => x.kind !== "import").map((x) => ({ element: x.element, kind: x.kind, path: x.path, lines: x.lines, sig: x.sig })), source: "parser" },
    imports: { modules: e.elements.filter((x) => x.kind === "import").map((x) => x.module ?? x.path), source: "parser" },
    last_commit: last?.length === 3 ? { commit: last[0], at: last[1], subject: last[2], source: "git" } : null,
    inferred: inferred(store, e.artifact, { reader }),
  }
  if (element) {
    const x = e.elements.find((y) => y.element === element)
    if (!x) return { ...out, element: null }
    const name = x.path.split(/[./]/).at(-1)
    const here = { tree_id: t.id, artifact_id: e.artifact, revision_id: e.revision, rel, adapter: e.adapter }
    out.element = {
      element, kind: x.kind, path: x.path, lines: x.lines, sig: x.sig, source: "parser",
      contains: e.elements.filter((y) => y.path.startsWith(x.path + ".") || y.path.startsWith(x.path + "/")).map((y) => ({ element: y.element, path: y.path })),
      // each call resolved from this file (same file, imports, one tree and language), or said to be ambiguous / unknown
      calls: {
        names: x.calls ?? [],
        resolved: (x.calls ?? []).map((c) => {
          const to = resolveCall(db, here, c)
          return { call: c, ...(to?.element_id ? { element: to.element_id, file: to.rel, basis: to.basis } : to?.ambiguous ? { ambiguous: to.ambiguous.length } : { unknown: true }) }
        }),
        source: "parser",
      },
      called_by: { ...callersOf(db, { ...here, element_id: element, name }), source: "parser (static calls, resolved from each caller: same file, imports, one tree and language)" },
      relations: relationsOf(store, element, reader),
      inferred: inferred(store, element, { reader }),
    }
  }
  return out
}

/**
 * Asserted relations of an element, by state: only ACTIVE ones hold; the rest are shown as what they are. A relation whose
 * other end is an element no longer recorded (its file was forgotten) is not shown: it would say the forgotten file was here.
 * Which relations at all: the request's reader (access.mjs elementRelations).
 */
function relationsOf(store, element, reader) {
  if (!store.db) return []
  const exists = store.db.query("SELECT 1 FROM ueg_elements WHERE id = ?")
  // (the links rows are read, and each admitted, by the reader: one that stands in a conversation only as written relations
  // are served everywhere else)
  return reader.elementRelations(element)
    .filter((l) => [l.src, l.dst].every((x) => x === element || !String(x).startsWith("el:") || exists.get(x)))
    .map((l) => ({ n: l.n, src: l.src, rel: l.rel, dst: l.dst, state: l.state === "ACTIVE" && !store.adjudicated(l) ? "VERIFIED" : l.state ?? "ACTIVE", claim: l.claim, source: "relations" }))
}
