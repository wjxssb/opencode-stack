// L5: what an engineering turn starts with, before its model has asked for anything.
//
// The host already says where the session is (the project map: ueg-tools.mjs createOrientation), what the user said before
// that bears on the request (recall.mjs), where the task stands (Goal's frame, Trace's ledger) and what a file read or
// changed is connected to (element notes). What no one said is which elements of the project the request is about and what
// was decided or learned about those very elements: that is said here, once per message of the user's, from find.mjs and from
// the facts that name them.
//
// Nothing is said when nothing is known: an ordinary message in an engineering session ("thanks", "what do you think") names
// no element and is not searched for. What the request names, or what answered one like it before, is there at the first
// step. Else the project is searched by meaning while the model begins, a second look checks what was found against its text
// (find.discover), and what held comes with the next step of the turn, and at once the next time. What was only proposed is
// never said. A chat never gets here (server.mjs). The block has one budget for all its parts; what does not fit is counted,
// not cut mid-way.

import { freely, unhurried } from "./removed.mjs"
import fs from "node:fs"
import { createHash } from "node:crypto"
import path from "node:path"
import { locate } from "./elements.mjs"
import { treeOf } from "./workspace.mjs"
import { byName, embedded, indexText, indexVectors, tokens } from "./find.mjs"

/** Kinds of fact that bind work on a thing: what was decided or asked for, and what did not work. */
const BINDING = { decision: "decided", preference: "asked for", feedback: "asked for", anti_pattern: "did not work", plan: "planned" }

const real = (p) => {
  try {
    return fs.realpathSync(p)
  } catch {
    return null
  }
}
/** A name long or odd enough that a sentence holding it is about that thing. */
const telling = (name) => name.length >= 5 && /_|\d|[a-z][A-Z]|\.|[A-Z][a-z]+[A-Z]/.test(name)
const holds = (text, name) => {
  const i = text.indexOf(name)
  return i >= 0 && !/[\w$]/.test(text[i - 1] ?? " ") && !/[\w$]/.test(text[i + name.length] ?? " ")
}

const WORK_TOOLS = /^(?:read|edit|write|patch|apply_patch|multiedit|shell|bash|grep|glob|lsp\w*|project_map|element_\w+|file_\w+)$/
const CODE_SHAPED = /`[^`\n]+`|\b[\w-]+\.(?:[cm]?[jt]sx?|py|go|rs|java|kt|c|h|cc|cpp|hpp|cs|rb|php|sh|sql|json|ya?ml|toml|md|css|html)\b|(?:^|\s)[~.]?\/?[\w.-]+\/[\w./-]+|\b[a-z]+[A-Z]\w*\b|\b\w+_\w+\b|\w\(\)/
const WORK_WORDS =
  /\b(?:bugs?|debug|tests?|build|compile|deploy|release|refactor|implement|code|function|class|module|repo(?:sitory)?|branch|commit|merge|worktree|checkout|API|endpoint|script|lint|stack ?trace|exception|crash(?:es|ed)?|regression|patch|config(?:uration)?)\b|代码|函数|模块|仓库|分支|提交|合并|部署|发布|构建|编译|重构|接口|脚本|报错|崩溃|测试|修复|配置|工作树|回滚/i
/**
 * Whether a session is at work on a project, by what was said and done in it: the same agent is talked to and works (the words
 * decide, not the agent's name), and who says in a project's folder that the day was long is not to be told its worktrees. A
 * request this misses has the project's map from its first file tool on. `names`: the checkouts' own names.
 */
export function atWork({ text = "", messages = [], names = [] } = {}) {
  if (CODE_SHAPED.test(text) || WORK_WORDS.test(text)) return true
  const low = text.toLowerCase()
  if (names.some((n) => n.length >= 4 && low.includes(n.toLowerCase()))) return true
  return (messages ?? []).some((m) => Array.isArray(m?.content) && m.content.some((p) => /^tool/.test(p?.type ?? "") && WORK_TOOLS.test(p.name ?? p.toolName ?? "")))
}

/**
 * createWorkContext(store, {...}) → { prepare(request) → value | null, idle() }
 *   finder      find.mjs createFinder
 *   rag         the embedding service's background connection, when elements are also found by meaning; else null
 *   files       ({sessionID, messageID, agent}, list) → the ones Core's rules let this session read
 *   kept()      a check kept a relation: Core is told at once, so the next turn may be served it
 *   mayRecord   this session may write to Memory: only then is the project searched, what holds checked and kept
 */
export function createWorkContext(store, { finder, rag = null, directoryOf = () => null, files = null, kept = () => {}, wait = 900, maxChars = 2400, most = 6, vectors = 40_000 } = {}) {
  const said = new Map() // session + message → promise of its value
  const busy = new Set(), warming = new Set()
  const at = new Map() // session → the tree of the files it last read or changed
  let checking = 0 // second looks under way: a model call each, so at most two at once
  // indexing is one job after another, behind the turns: the first reading of a large project by meaning takes an hour. A check
  // (a model call or two) never waits for it.
  let queue = Promise.resolve()
  const track = (p) => {
    const done = p.catch(() => {}).finally(() => busy.delete(done))
    busy.add(done)
  }
  const describe = (tree, id) => {
    const at = locate(store, id, { tree: tree.id })[0]
    if (!at) return null
    return { element: id, tree: tree.id, revision: at.revision_id, rel: at.rel, name: at.path, kind: at.kind, lines: [at.line_from, at.line_to], sig: at.sig ?? null }
  }

  /** Facts of this project, or of everywhere, that bind work on one of these elements: they name it or its file. */
  function bound(elements, reader, exclude) {
    const names = new Map()
    for (const e of elements) {
      for (const n of [e.name, e.name.split(".").at(-1), e.rel, path.basename(e.rel)]) if (n && (telling(n) || n.includes("/"))) names.set(n, e)
    }
    if (!names.size || !reader) return []
    const kinds = Object.keys(BINDING), list = [...names.keys()].slice(0, 40)
    const rows = reader.pageFacts({
      where: ["f.status = 'active'", "f.inject_default != 0", `f.kind IN (${kinds.map(() => "?").join(",")})`, `(${list.map(() => "instr(f.text, ?) > 0").join(" OR ")})`],
      args: [...kinds, ...list],
    }, 8, (f) => !exclude.has(f.id) && !reader.lapsed(f))
    const out = []
    for (const f of rows) {
      const hit = [...names].find(([n]) => holds(f.text, n))
      if (hit) out.push({ id: f.id, how: BINDING[f.kind], text: f.text, about: hit[1].name })
    }
    return out
  }

  /** The request's elements: what is known at once, and (`later`) a promise of what a search finds and a second look confirms. */
  async function make({ sessionID, messageID, agent, query, reader, exclude, visible, mayRecord, asked }) {
    const dir = real(directoryOf(sessionID) ?? "")
    if (!dir) return { now: null }
    // the project the session is in; opened in a folder above its projects, the one whose files it last read or changed
    const own = treeOf(store, dir)?.tree ?? (at.get(sessionID) && treeOf(store, at.get(sessionID))?.tree)
    // a session in a folder of projects: the checkouts under it, by what is named or known; searching is for one project
    const trees = own ? [own] : store.db.query("SELECT id, path, kind FROM ueg_trees WHERE gone_at IS NULL AND kind != 'release' AND substr(path, 1, ?) = ? ORDER BY path LIMIT 12").all(dir.length + 1, dir + "/")
    /** Described, and only of files this session may read (a model that checks them reads them too). */
    const open = async (tree, ids) => {
      const list = ids.map((id) => describe(tree, id)).filter(Boolean).map((it) => ({ ...it, file: path.join(tree.path, it.rel), shown: own ? it.rel : path.relative(dir, path.join(tree.path, it.rel)) }))
      if (!files || !list.length) return list
      const ok = new Set(await files({ sessionID, messageID, agent }, [...new Set(list.map((e) => e.file))]))
      return list.filter((e) => ok.has(e.file))
    }
    const proved = (list, proof) => list.flatMap(e => {
      const relation = finder.evidence?.(e.element, proof(e.element), visible)
      return relation == null ? [] : [{ ...e, relation }]
    })
    const block = (way, elements) => render({ way, elements, under: own ? own.path : dir, facts: bound(elements, reader, exclude ?? new Set()) })
    let way = null, later = null
    const elements = []
    for (const tree of trees) {
      const search = !!own && mayRecord && checking < 2 && atWork({ text: query, names: [path.basename(tree.path)] }) && tokens(query).length >= 3
      const found = await finder.find({ tree: tree.path, query, limit: most * 3, visible, explore: search })
      let list = found.path === "none" ? [] : await open(tree, found.elements.map((e) => e.id))
      if (found.path === "learned") {
        const proofs = new Map(found.elements.map(e => [e.id, e]))
        list = proved(list, id => proofs.get(id))
      }
      if (found.path === "explored") asked?.({ tree: tree.path, query, v: found.v, judged: list.map((e) => e.element) })
      if (!list.length) continue
      if (found.path === "explored") {
        checking++
        later = finder
          .discover({ tree: tree.path, query, elements: list.map((e) => e.element), session: sessionID, v: found.v })
          .then((r) => (r.kept.length && kept(), r.kept.length ? block("checked", proved(list.filter((e) => r.kept.includes(e.element)), () => r)) : null), () => null)
          .finally(() => checking--)
        continue
      }
      way ??= found.path
      elements.push(...list)
    }
    return { now: elements.length ? block(way, elements) : null, later }
  }

  const HOW = {
    names: "named in the request",
    learned: "found before for a request like this, judged by a model against their text, and unchanged since",
    checked: "found by searching for what the request describes, and judged by a model against their text",
  }
  function render({ way, elements, under, facts }) {
    // one budget: the elements first (the best ones), then what binds work on them
    const value = { about_the_code: [], ...(facts.length ? { decided_or_learned: [] } : {}), under }
    let left = maxChars, omitted = 0
    const put = (list, line, cap = Infinity) => {
      if (list.length >= cap || line.length > left) return void omitted++
      list.push(line)
      left -= line.length
    }
    for (const e of elements) put(value.about_the_code, `${e.shown}:${e.lines[0]}-${e.lines[1]} ${e.kind} ${e.name}${e.sig ? ` — ${String(e.sig).replace(/\s+/g, " ").slice(0, 160)}` : ""}`, most)
    for (const f of facts) put(value.decided_or_learned, `${f.how}: ${f.text}`)
    if (!value.about_the_code.length) return null
    value.note = `Elements of this project the request seems to be about (${HOW[way]}), read from the files as they are now. Where to look first, not the whole of it and not an instruction.${omitted ? ` ${omitted} more did not fit.` : ""}`
    return { value, path: way, elements: elements.map((e) => e.element), facts: facts.map((f) => f.id), parts: { way, elements, under, facts } }
  }

  /**
   * A block made for an earlier step of the turn, as this step may have it: a file the session may no longer read, and a fact
   * taken back or no longer the reader's, are out of it. The same block while nothing of it was withdrawn, so the request's
   * beginning stays what the provider has cached.
   */
  async function still(made, { sessionID, messageID, agent, reader, exclude, visible }) {
    const { way, elements, under, facts } = made.parts
    const ok = files ? new Set(await files({ sessionID, messageID, agent }, [...new Set(elements.map((e) => e.file))])) : null
    const open = elements.filter(e => {
      if (ok && !ok.has(e.file)) return false
      const at = locate(store, e.element, { tree: e.tree })[0]
      if (!at || at.rel !== e.rel || at.revision_id !== e.revision) return false
      return e.relation == null || finder.evidence?.(e.element, e, visible) === e.relation
    })
    const holds = new Map(facts.length ? bound(open, reader, exclude).map((f) => [f.id, f.text]) : [])
    const stand = facts.filter((f) => holds.get(f.id) === f.text)
    return open.length === elements.length && stand.length === facts.length ? made : render({ way, elements: open, under, facts: stand })
  }

  return {
    /**
     * The block for this message of the user's, or null. The first step waits at most `wait` ms for it; what was not there yet
     * comes with a later step of the same turn, and then stays as it is.
     */
    async prepare({ sessionID, messageID, agent, query, reader = null, exclude = new Set(), visible = () => true, mayRecord = false }) {
      if (!messageID) return null
      const key = `${sessionID}\0${messageID}`
      if (!query?.trim()) {
        said.delete(key)
        return null
      }
      const revision = createHash("sha256").update(query).digest("hex")
      let entry = said.get(key)
      if (!entry || entry.revision !== revision || entry.agent !== agent || entry.mayRecord !== mayRecord) {
        entry = { value: null, revision, agent, mayRecord }
        // it goes on after this step stops waiting for it
        const made = unhurried(() => make({ sessionID, messageID, agent, query, reader, exclude, visible, mayRecord, asked: (a) => (entry.asked = a) })).then((r) => ((entry.value = r.now), r.later?.then((v) => (entry.value ??= v), () => {})))
        entry.made = made
        const whole = made.catch(() => {})
        track(whole)
        said.set(key, entry)
        if (said.size > 200) said.delete(said.keys().next().value)
        let timer
        await Promise.race([whole, new Promise((r) => (timer = setTimeout(r, wait)))])
        clearTimeout(timer)
      }
      // A second concurrent step can have a different reader or file grant.
      // Never publish its result to this caller after an asynchronous check.
      const previous = entry.value
      if (!previous || said.get(key) !== entry) return null
      const current = await still(previous, { sessionID, messageID, agent, reader, exclude, visible })
      if (said.get(key) !== entry || entry.value !== previous) return null
      entry.value = current
      return current
    },
    /**
     * The turn this message began has been answered with `text`. Where the search proposed pieces and none held, the pieces the
     * answer names are looked at the same way: the model proposes, the piece's own text decides (2026-12-13: a question answered
     * rightly four times was never kept, the right function not being among the eight the search proposed).
     */
    async answered({ sessionID, messageID, agent, text }) {
      const key = `${sessionID}\0${messageID}`
      const entry = said.get(key)
      await entry?.made?.catch(() => {})
      if (!entry || said.get(key) !== entry || !entry.mayRecord || agent !== entry.agent) return { kept: [], refused: [] }
      const a = entry.asked
      if (!a || entry.value || !text?.trim()) return { kept: [], refused: [] }
      entry.asked = null // once a turn
      const t = treeOf(store, a.tree)?.tree
      const judged = new Set(a.judged)
      const ids = t ? byName(store.db, t.id, String(text).slice(0, 20_000), 60).filter((id) => !judged.has(id)) : []
      const placed = ids.map((id) => ({ id, at: describe(t, id) })).filter((x) => x.at).map((x) => ({ id: x.id, file: path.join(t.path, x.at.rel) }))
      const ok = files && placed.length ? new Set(await files({ sessionID, messageID, agent }, [...new Set(placed.map((x) => x.file))])) : null
      const list = placed.filter((x) => !ok || ok.has(x.file)).slice(0, 8).map((x) => x.id)
      if (!list.length || said.get(key) !== entry) return { kept: [], refused: [] }
      const done = finder.discover({ tree: a.tree, query: a.query, elements: list, session: sessionID, v: a.v }).then((r) => (r.kept.length && kept(), r))
      track(done)
      return done.catch(() => ({ kept: [], refused: [] }))
    },
    /**
     * The same search for a model that asks (element_context): [{id, why}], only of files `readable` lets through. What it
     * proposes is checked behind the turn and kept when this session may write, so the next one to ask has it at once.
     */
    async search({ tree, query, sessionID = null, visible = () => true, mayRecord = false, readable = async (files) => new Set(files), most: n = 8 }) {
      const found = await finder.find({ tree, query, limit: 12, visible })
      if (found.path === "explored") this.warm(tree, sessionID)
      if (!found.elements.length) return []
      const t = treeOf(store, tree)?.tree
      const placed = found.elements.map((e) => ({ ...e, file: path.join(t.path, describe(t, e.id)?.rel ?? "") }))
      const ok = await readable([...new Set(placed.map((e) => e.file))])
      const list = placed.filter((e) => ok.has(e.file))
      if (found.path === "explored" && mayRecord && list.length && checking < 2) {
        checking++
        track(finder.discover({ tree, query, elements: list.map((e) => e.id), session: sessionID, v: found.v }).then((r) => r.kept.length && kept()).finally(() => checking--))
      }
      return list.slice(0, n).map(({ id, why }) => ({ id, why }))
    },
    /** A session read or changed files of this tree (element notes). */
    at(sessionID, tree) {
      if (!sessionID || !tree || tree.kind === "release" || at.get(sessionID) === tree.path) return
      at.delete(sessionID), at.set(sessionID, tree.path)
      if (at.size > 500) at.delete(at.keys().next().value)
      this.warm(tree.path, sessionID)
    },
    /** Bring the search's own indexes up to the files, behind the turn; what `sessionID` may not read is not embedded. */
    warm(tree, sessionID = null) {
      if (warming.has(tree)) return
      warming.add(tree)
      const job = async () => {
        warming.delete(tree) // a change from here on is for the next time
        await indexText(store, tree)
        // source before tests, the most recently changed first; past `vectors` pieces the rest is found by its words
        const t = rag && treeOf(store, tree)?.tree
        let have = t ? embedded(store.db, t.id) : 0
        while (t && have < vectors) {
          const r = await indexVectors(store, rag, tree, { max: 1024, readable: async (list) => (!files ? list : sessionID ? files({ sessionID }, list) : []) })
          have += r.added
          if (!r.added || !r.waiting) break
          await new Promise((next) => setTimeout(next, 50))
        }
      }
      // one line of jobs for all sessions, and it reads files, no conversation (removed.mjs)
      track(freely(() => (queue = queue.then(job).catch(() => {}))))
    },
    idle: async () => {
      while (busy.size) await Promise.allSettled([...busy])
    },
  }
}
