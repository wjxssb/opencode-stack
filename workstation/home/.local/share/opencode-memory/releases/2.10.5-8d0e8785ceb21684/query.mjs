// Structured Memory queries (cognitive Memory, 2026-12-10).
//
// memory_search ranks by similarity; this answers by conditions. The agent turns the user's question into a plan (ids, an
// entity, a project, kinds, a time range on one of three time axes, current or history, an exact value key, relations to
// walk) and gets back exactly the records that meet it, each with its evidence and versions, plus the plan as it was run:
// which conditions narrowed what. Words in `text` only propose candidates (full-text); every candidate is then held to the
// structured conditions, so similarity never decides what is true. Only parameterised SQL; nothing here writes.

import { NODE } from "./store.mjs"
import { readerFor, cond, entityIdsNamed, factIdsOfEntities, fullTextValid } from "./access.mjs"
import { match } from "./segment.mjs"
import { projectOf, scopesOf } from "./scope.mjs"
import { projectSlot } from "./values.mjs"
import { DEFAULT_TZ, dayBoundsInTz, normalizeTimezone, partsInTimezone } from "./temporal.mjs"

const MAX = 50
const AXES = ["valid", "recorded", "occurred"]
const STATUS = ["current", "history", "all"]
const WITH = ["evidence", "versions", "links"]

/** The JSON schema the tool offers (also the only shapes accepted). */
export const PLAN_SCHEMA = {
  type: "object",
  additionalProperties: false,
  properties: {
    target: { type: "string", enum: ["facts", "events", "graph"], description: "facts (default): remembered facts; events: dated events of threads and conversations; graph: what is linked to `walk.from`." },
    ids: { type: "array", items: { type: "string" }, maxItems: 20, description: "Exact ids (fact ids, or nodes like event:<id>)." },
    entity: { type: "string", description: "A thing, person, place, project or software by any of its names." },
    project: { type: "string", description: "'here' (this session's project), 'global', or a project name." },
    kinds: { type: "array", items: { type: "string" } },
    sections: { type: "array", items: { type: "string" } },
    key: { type: "string", description: "An exact setting's key (a value the user set, e.g. '验收线', 'timeout')." },
    text: { type: "string", description: "Words that propose candidates (full-text); every candidate must still meet the other conditions." },
    time: {
      type: "object",
      additionalProperties: false,
      properties: {
        from: { type: "string", description: "YYYY-MM-DD (inclusive)" },
        to: { type: "string", description: "YYYY-MM-DD (inclusive)" },
        axis: { type: "string", enum: AXES, description: "valid: when it held; recorded: when memory learnt it; occurred: when the event happened." },
      },
    },
    as_of: { type: "string", description: "YYYY-MM-DD: what held at the end of that day (valid time, the user's timezone)." },
    known_by: { type: "string", description: "YYYY-MM-DD: only what memory had learnt by then (no hindsight)." },
    status: { type: "string", enum: STATUS, description: "current (default): in force now; history: earlier versions; all." },
    walk: {
      type: "object",
      additionalProperties: false,
      description: "With target graph: everything linked to one known point, a few hops out (its facts, the conversations they were said in, the other facts said there, versions, dependents).",
      properties: {
        from: { type: "string", description: "The starting point: a fact id from an earlier answer (f_…), a name (project, person, software…), or a node kind:id." },
        rels: { type: "array", items: { type: "string" }, description: "Only these relations (e.g. MENTIONS, EVIDENCED_BY, SUPERSEDES, DEPENDS_ON); default all." },
        depth: { type: "integer", minimum: 1, maximum: 4, description: "Hops out (default 2: the point's facts and the conversations they came from)." },
      },
      required: ["from"],
    },
    with: { type: "array", items: { type: "string", enum: WITH } },
    limit: { type: "integer", minimum: 1, maximum: MAX },
  },
}

const bad = (message) => Object.assign(new Error(message), { code: "BAD_PLAN" })

/**
 * Days and times in the user's own timezone (the session's, else the configured one): "2026-12-10" is that local day, and
 * every time is given as local wall clock with the zone (scratch run 2026-12-11: UTC times were read as the user's).
 */
function clockIn(tz) {
  const zone = normalizeTimezone(tz || DEFAULT_TZ())
  return {
    zone,
    day(text, end = false) {
      if (typeof text !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(text)) throw bad(`a day is YYYY-MM-DD, not ${JSON.stringify(text)}`)
      const [y, m, d] = text.split("-").map(Number)
      const b = dayBoundsInTz(y, m, d, zone)
      if (!Number.isFinite(b.start)) throw bad(`not a day: ${text}`)
      return end ? b.end + 1 : b.start
    },
    at(t) {
      if (!Number.isFinite(t)) return null
      const p = partsInTimezone(t, zone)
      const two = (n) => String(n).padStart(2, "0")
      return `${p.isoDate} ${two(p.hour)}:${two(p.minute)} ${zone}`
    },
  }
}

/**
 * Runs a plan. `context`: {reader (access.mjs: the request's reader), tz}; or, as before the read boundary, the parts a
 * reader is made of ({access, allowSpecial, reader: {agent, mode, privateAccess}, core, filter}), from which readerFor
 * builds one. Returns {plan: [{step, detail, n}], facts | events | nodes, ...}.
 */
export function runPlan(store, plan, context = {}) {
  if (!plan || typeof plan !== "object") throw bad("a plan is an object")
  for (const key of Object.keys(plan)) if (!(key in PLAN_SCHEMA.properties)) throw bad(`unknown field ${key}`)
  const clock = clockIn(context.tz)
  // Everything below reads through one reader (access.mjs). known_by holds for every target and every serializer (facts, a
  // fact's evidence, versions and pending correction, graph nodes, conversation titles): it is the reader's cutoff, set here
  // once (Codex rounds 11, 14, 15, 19 and 20 on #101 each found one more output that missed it).
  let reader = readerFor(store, context)
  if (plan.known_by) reader = reader.restrict({ knownBy: clock.day(plan.known_by, true) })
  context = { clock, reader }
  const target = plan.target ?? "facts"
  const limit = Math.min(MAX, Math.max(1, Number(plan.limit ?? 20)))
  const steps = []
  const note = (step, detail, n) => steps.push({ step, detail, ...(n === undefined ? {} : { n }) })
  if (target === "graph") return graph(store, plan, context, steps, note, limit)
  if (target === "events") return events(store, plan, context, steps, note, limit)
  return facts(store, plan, context, steps, note, limit)
}

const CONDITIONS = ["ids", "kinds", "sections", "key", "project", "entity", "time", "as_of", "known_by", "text"]

function facts(store, plan, context, steps, note, limit) {
  // "Everything current" is no question: a plan names at least one condition (status alone is not one).
  if (!CONDITIONS.some((k) => plan[k] !== undefined && plan[k] !== "" && !(Array.isArray(plan[k]) && !plan[k].length)))
    throw bad(`a plan needs at least one of: ${CONDITIONS.join(", ")}`)
  const where = []
  const args = []
  const status = plan.status ?? "current"
  if (!STATUS.includes(status)) throw bad(`status is one of ${STATUS.join(", ")}`)
  // A fact whose TTL has run out is no longer in force, whether or not maintenance has marked it expired yet (store.mjs
  // expired(): Codex round 7 on #101).
  const lapsed = cond.lapsed
  const reader = context.reader
  const at = reader.now()
  if (status === "current") where.push("f.status = 'active'", "f.valid_to IS NULL", `NOT ${lapsed}`), args.push(at), note("status", "in force now (active, not ended, not past its TTL)")
  else if (status === "history")
    where.push(`(f.status IN ('superseded', 'expired') OR (f.status = 'active' AND (f.valid_to IS NOT NULL OR ${lapsed})))`), args.push(at), note("status", "earlier versions only")
  // current and history together: what was established, never a candidate extraction withheld (unbacked, heard, not ratified)
  // nor a disputed one, as as_of and versions already exclude them (Codex round 22 on #101)
  else where.push("f.status IN ('active', 'superseded', 'expired')"), note("status", "current and history (never a candidate, nor what was forgotten or taken back)")
  if (plan.ids?.length) {
    where.push(`f.id IN (${plan.ids.map(() => "?").join(",")})`)
    args.push(...plan.ids)
    note("ids", plan.ids.join(", "))
  }
  if (plan.kinds?.length) where.push(`f.kind IN (${plan.kinds.map(() => "?").join(",")})`), args.push(...plan.kinds), note("kinds", plan.kinds.join(", "))
  if (plan.sections?.length) where.push(`f.section IN (${plan.sections.map(() => "?").join(",")})`), args.push(...plan.sections), note("sections", plan.sections.join(", "))
  if (plan.key) {
    const key = String(plan.key).normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "")
    // A project's own setting in a shared folder carries the project after "@" (values.mjs).
    where.push("(f.slot = ? OR f.slot LIKE ?)")
    args.push(`value.${key}`, `value.${key}@%`)
    note("key", `the setting value.${key}`)
  }
  const scopes = projectScopes(store, plan.project, context)
  if (scopes) {
    // A named project without a folder of its own keeps its settings in the folder's scope, the project after "@"
    // (values.mjs): those are its too, and another project's "@" settings in its own folder are not (Codex round 7 on #101).
    const own = plan.project === "here" || plan.project === "global" ? [] : [...new Set([plan.project, ...scopes.map((x) => x.slice(5))].map(projectSlot))]
    const mine = own.map(() => "f.slot LIKE ?").join(" OR ")
    const slots = own.map((name) => `value.%@${name}`)
    // "here" and "global" name places, not a project: every setting kept in them is theirs, a named project's "@" ones
    // included (Codex round 15 on #101: Canary-K's 验收线 in this folder was left out of project "here"). The "@" restriction
    // is for a query that names one project.
    if (!own.length) where.push(`f.scope IN (${scopes.map(() => "?").join(",")})`), args.push(...scopes)
    else {
      where.push(`((f.scope IN (${scopes.map(() => "?").join(",")}) AND (f.slot IS NULL OR f.slot NOT LIKE 'value.%@%' OR ${mine})) OR ${mine})`)
      args.push(...scopes, ...slots, ...slots)
    }
    note("project", [...scopes, ...own.map((name) => `settings @${name}`)].join(", "))
  }
  let entityOnly = null
  if (plan.entity) {
    const ids = entityIds(store, plan.entity)
    note("entity", `${plan.entity} → ${ids.length} entit${ids.length === 1 ? "y" : "ies"}`, ids.length)
    if (!ids.length) return { plan: steps, facts: [], note: `no remembered entity is called ${plan.entity}` }
    // Linked to it, or naming it word for word under any of its names: facts the extractor did not link (values captured by
    // rule, earlier versions) are about it all the same (scratch run 2026-12-11: history by entity came back empty).
    const names = [...new Set(store.namesOf(ids).filter((n) => n && n.replace(/\s+/g, "").length >= (/[\u3400-\u9fff]/.test(n) ? 2 : 3)))]
    where.push(`(${cond.ofEntities(ids.length)}${names.map(() => " OR instr(lower(f.text), lower(?)) > 0").join("")})`)
    args.push(...ids, ...names)
    // A name found in the text counts only as a name of its own: "Canary-K" is not in "Canary-K2" (A-6 eval, 2026-12-11). Chinese
    // runs names into words ("Canary-K的"), so only a Latin letter, digit, "_" or "-" beside it makes it part of another name.
    const linked = new Set(factIdsOfEntities(store, ids))
    const own = names.map((n) => new RegExp(`(?<![A-Za-z0-9_-])${n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![A-Za-z0-9_-])`, "i"))
    entityOnly = (f) => linked.has(f.id) || own.some((re) => re.test(f.text))
  }
  if (plan.time) {
    const axis = plan.time.axis ?? "valid"
    if (!AXES.includes(axis)) throw bad(`time.axis is one of ${AXES.join(", ")}`)
    const from = plan.time.from ? context.clock.day(plan.time.from) : null
    const to = plan.time.to ? context.clock.day(plan.time.to, true) : null
    const col = axis === "recorded" ? "f.recorded_at" : axis === "occurred" ? "COALESCE(f.occurred_at, f.valid_from, f.recorded_at)" : null
    if (col) {
      if (from !== null) where.push(`${col} >= ?`), args.push(from)
      if (to !== null) where.push(`${col} < ?`), args.push(to)
    } else {
      // Valid time: the fact's own window overlaps the range.
      if (to !== null) where.push("COALESCE(f.valid_from, f.recorded_at) < ?"), args.push(to)
      if (from !== null) where.push("(f.valid_to IS NULL OR f.valid_to > ?)"), args.push(from)
    }
    note("time", `${axis} time ${plan.time.from ?? "…"} to ${plan.time.to ?? "…"}`)
  }
  if (plan.as_of) {
    const t = context.clock.day(plan.as_of, true)
    // "current" is replaced: its three clauses (status, not ended, not past its TTL) and the TTL's clock, the first argument
    if (status === "current") where.splice(where.findIndex((w) => w.startsWith("f.status = 'active'")), 3), args.splice(0, 1)
    if (status === "current") note("status", `replaced by: what held on ${plan.as_of}`)
    // What held at the end of that day (the user's local day): one version even when it changed that day.
    // A fact past its TTL by then no longer held (Codex round 8 on #101).
    where.push("COALESCE(f.valid_from, f.recorded_at) < ?", "(f.valid_to IS NULL OR f.valid_to >= ?)", `NOT ${lapsed}`, cond.notGone.sql, "f.status != 'candidate'")
    args.push(t, t, t, ...cond.notGone.args)
    note("as_of", `held at the end of ${plan.as_of} (${context.clock.zone})`)
  }
  if (plan.known_by) {
    const k = context.clock.day(plan.known_by, true)
    // "current" is what was current as memory knew it then, not now: a replacement learnt after the cutoff, or a TTL that
    // ran out after it, did not end the fact yet (Codex round 36 on #101: a December 5 replacement removed the value a
    // query "known by December 3" was asking for). shape() shows such a fact as it stood then.
    if (status === "current" && !plan.as_of) {
      where.splice(where.findIndex((w) => w.startsWith("f.status = 'active'")), 3), args.splice(0, 1)
      const later = cond.replacedSince
      where.push(`(f.status = 'active' OR (f.status = 'superseded' AND ${later}) OR (f.status = 'expired' AND f.ttl_days IS NOT NULL))`, `(f.valid_to IS NULL OR ${later})`, `NOT ${lapsed}`)
      args.push(k, k, k)
      note("status", `in force as memory knew it on ${plan.known_by}`)
    }
    where.push("f.recorded_at < ?")
    args.push(k)
    note("known_by", `learnt by ${plan.known_by}`)
    // and what each fact comes with (its versions, what replaced it) as memory knew it then: the reader's cutoff (runPlan)
  }
  let candidates = null
  if (plan.text) {
    candidates = ftsFacts(store, reader, plan.text)
    note("text", `full-text match for "${String(plan.text).slice(0, 60)}"`)
    if (!candidates.any) return { plan: steps, facts: [], note: "no fact has these words; try memory_search for meaning or conversation_search for what was said" }
    where.push(candidates.sql)
    args.push(...candidates.args)
  }
  // Read a page at a time, each fact admitted by the reader before it counts (reader.pageFacts): a plain LIMIT before the
  // reader's filters let rows it may not see take every place and hide the ones it may (Codex on #101).
  // Only what was established (reader.fact): the status conditions above leave out candidates and disputed facts for
  // "current", "history" and "all"; as_of left out candidates only, so a disputed fact came back as what held that day.
  const allowed = reader.pageFacts({ where, args }, limit * 4, (f) => reader.fact(f) && (!entityOnly || entityOnly(f)))
  note("access", "this session's project, privacy and open sections", allowed.length)
  const out = allowed.slice(0, limit).map((f) => shape(f, plan.with ?? ["evidence"], context))
  return { plan: steps, timezone: context.clock.zone, facts: out, ...(allowed.length > limit ? { more: allowed.length - limit } : {}) }
}

function events(store, plan, context, steps, note, limit) {
  const reader = context.reader
  const where = [cond.eventNotGone]
  const args = []
  if (plan.time) {
    const from = plan.time.from ? context.clock.day(plan.time.from) : null
    const to = plan.time.to ? context.clock.day(plan.time.to, true) : null
    // An event has two times: when it happened (occurred, also "valid": the span it held) and when memory learnt it
    // (recorded). The axis asked for is the one filtered (Codex on #101: recorded was read as occurred).
    const axis = plan.time.axis ?? "occurred"
    if (!AXES.includes(axis)) throw bad(`time.axis is one of ${AXES.join(", ")}`)
    if (axis === "recorded") {
      if (from !== null) where.push("e.recorded_at >= ?"), args.push(from)
      if (to !== null) where.push("e.recorded_at < ?"), args.push(to)
    } else {
      if (from !== null) where.push("COALESCE(e.event_end_at, e.occurred_at) >= ?"), args.push(from)
      if (to !== null) where.push("COALESCE(e.event_start_at, e.occurred_at) < ?"), args.push(to)
    }
    note("time", `${axis === "recorded" ? "recorded" : "occurred"} ${plan.time.from ?? "…"} to ${plan.time.to ?? "…"}`)
  }
  if (plan.known_by) where.push("e.recorded_at < ?"), args.push(context.clock.day(plan.known_by, true)), note("known_by", plan.known_by)
  if (plan.ids?.length) where.push(`e.id IN (${plan.ids.map(() => "?").join(",")})`), args.push(...plan.ids.map((i) => i.replace(/^event:/, ""))), note("ids", plan.ids.join(", "))
  const scopes = projectScopes(store, plan.project, context)
  if (scopes) where.push(`t.scope IN (${scopes.map(() => "?").join(",")})`), args.push(...scopes), note("project", scopes.join(", "))
  if (plan.text) {
    where.push("(t.topic LIKE ? OR e.summary LIKE ? OR e.evidence_quote LIKE ?)")
    const like = `%${String(plan.text).replace(/[%_]/g, "")}%`
    args.push(like, like, like)
    note("text", `topic or words contain "${String(plan.text).slice(0, 40)}"`)
  }
  if (plan.entity) {
    const like = `%${String(plan.entity).replace(/[%_]/g, "")}%`
    where.push("(t.entity_name LIKE ? OR t.topic LIKE ? OR e.summary LIKE ?)")
    args.push(like, like, like)
    note("entity", plan.entity)
  }
  if (where.length === 1) throw bad("an events plan needs a time range, ids, a project, text or an entity")
  // An engineering reader gets no event from a private conversation (one with a life-thread event or affect) and no event
  // whose fact it may not see (Codex on #100: Build's events query returned a relationship event's summary and quote): the
  // reader admits each event before it counts toward the limit (reader.pageEvents).
  const shown = reader.pageEvents({ where, args }, limit * 4)
  note("access", "this session's project and privacy", shown.length)
  // Conversations (sessions) that took place in the range, by their own times: an event may be no more than that.
  // With a project asked for, only that project's conversations (Codex round 12 on #101: a Heron-J deployment came back
  // for Canary-K); and a summary only where the sections it touches are open.
  const ofProject = (e) => {
    if (!scopes) return true
    const folder = projectOf(e.directory ?? store.folderOf(e.session_id))
    if (folder ? scopes.includes(`repo:${folder}`) : scopes.includes("global")) return true
    return reader.sessionInScopes(e.session_id, scopes)
  }
  // Every condition of the plan holds for the conversations too, and all of them before the limit (Codex round 24 on #101: an
  // entity query returned an unrelated conversation; 30 newer conversations of another project hid this one's): read page by
  // page, as events are, until enough pass. known_by (a summary written after it) is the reader's.
  const eventSessions = new Set(shown.map((r) => r.session_id))
  const asked = [plan.entity, plan.text].filter(Boolean).map((t) => String(t).normalize("NFKC").toLowerCase())
  const about = (e) => {
    if (!asked.length) return true
    if (eventSessions.has(e.session_id)) return true
    const words = `${e.title ?? ""} ${e.digest ?? ""} ${e.topics ?? ""}`.normalize("NFKC").toLowerCase()
    return asked.every((t) => words.includes(t))
  }
  const range = []
  const rangeArgs = []
  if (plan.time?.from) range.push("ended_at >= ?"), rangeArgs.push(context.clock.day(plan.time.from))
  if (plan.time?.to) range.push("COALESCE(started_at, ended_at) < ?"), rangeArgs.push(context.clock.day(plan.time.to, true))
  const sessions = plan.time && !plan.ids?.length
    ? reader.pageSessions({ where: range, args: rangeArgs }, 30, (e) => ofProject(e) && about(e))
        .slice(0, 30)
        .map((e) => ({ session: e.session_id, started: context.clock.at(e.started_at), ended: context.clock.at(e.ended_at),
          ...(reader.summary(e) ? { title: e.title, digest: e.digest } : {}) }))
    : []
  return {
    plan: steps,
    events: shown.slice(0, limit).map((r) => ({
      id: `event:${r.id}`,
      thread: r.thread_id,
      topic: r.topic,
      summary: r.summary,
      transition: r.transition,
      occurred: context.clock.at(r.occurred_at),
      ...(r.event_start_at ? { from: context.clock.at(r.event_start_at), to: context.clock.at(r.event_end_at) } : {}),
      recorded: context.clock.at(r.recorded_at),
      said: r.evidence_quote,
      session: r.session_id,
      ...(r.fact_id ? { fact: r.fact_id } : {}),
      links: reader.linksOf(`event:${r.id}`).map(linkView),
    })),
    ...(sessions.length ? { conversations: sessions } : {}),
  }
}

function graph(store, plan, context, steps, note, limit) {
  const asked = plan.walk?.from
  if (!asked) throw bad("a graph plan needs walk.from")
  // What the agent holds: a fact id from an earlier answer, a name, or a node (scratch run 2026-12-11: walk.from had no
  // description, and the agent rebuilt one event from nine searches instead).
  const from = /^f_[a-z0-9]+$/i.test(asked) ? `fact:${asked}`
    : NODE.test(asked) ? asked
    : (() => {
        const ids = entityIds(store, asked)
        if (!ids.length) throw bad(`nothing named ${JSON.stringify(asked)}: give a fact id (f_…) or a name memory knows`)
        return `entity:${ids[0]}`
      })()
  if (from !== asked) note("from", `${asked} → ${from}`)
  const depth = Math.min(4, Math.max(1, Number(plan.walk.depth ?? 2)))
  const reader = context.reader
  // known_by: only what memory had learnt by then is walked, nodes and edges alike, so nothing learnt later is shown or
  // bridges to something else (Codex round 15 on #101): the reader's cutoff
  if (reader.knownBy != null) note("known_by", `learnt by ${plan.known_by}`)
  // the reader's gates apply while walking, so a node behind a hidden record is still reached by a visible route
  const reached = reader.walk(from, { rels: plan.walk.rels ?? null, depth, limit: limit * 4 })
  note("walk", `from ${from}, ${depth} hop(s)${plan.walk.rels?.length ? ` over ${plan.walk.rels.join(", ")}` : ""}`, reached.length)
  const nodes = []
  // A node is shown only when this reader may see it and the node it was reached from was shown: nothing is reached through a
  // hidden fact, conversation or thread (review G1: an entity named only by a hidden relationship fact was listed by name).
  const shownNodes = new Set()
  for (const r of reached) {
    const [kind, ...rest] = r.node.split(":")
    const id = rest.join(":")
    const via = r.via ? { rel: r.via.rel, from: r.via.from, basis: r.via.basis } : null
    if (r.depth > 0 && !(via && shownNodes.has(via.from))) continue
    if (r.via && !reader.edge({ via: r.via.through, n: r.via.n })) continue
    if (!reader.node(r.node)) continue
    const node =
      kind === "fact" ? { fact: shape(store.fact(id), ["evidence"], context) }
      : kind === "entity" ? { name: reader.entityName(id) }
      : kind === "session" ? sessionView(store, id, context)
      : {}
    shownNodes.add(r.node)
    nodes.push({ node: r.node, depth: r.depth, via, ...node })
    if (nodes.length >= limit) break
  }
  return { plan: steps, nodes, note: "relations with basis model_guess are guesses, never facts" }
}

/** The project scopes a plan names: 'here' the session's, 'global', or a project name (with its aliases). */
function projectScopes(store, project, context) {
  if (!project) return null
  if (project === "global") return ["global"]
  if (project === "here") {
    if (!context.reader.scopes.length) throw bad("this session has no project; name one or use 'global'")
    return context.reader.scopes
  }
  const key = String(project).normalize("NFKC").toLowerCase().replace(/[^a-z0-9㐀-鿿]+/g, "")
  // The project and its aliases as scope.mjs groups them (a part's name after it: "web", "api"…), never every name that
  // shares a prefix: Canary-K is not Canary-K2 (Codex round 6 on #101).
  return scopesOf(store, key)
}

function entityIds(store, name) {
  const exact = entityIdsNamed(store, name)
  if (exact.length) return exact
  return [...new Set(store.entitiesIn(name).map((e) => e.id ?? e.entity_id ?? e))].filter((x) => typeof x === "string")
}

/**
 * The full-text condition on facts f, as SQL with its arguments, so it is applied together with the plan's other
 * conditions (scope, status, time) and the reader's filters page through the result: a list of candidates capped first
 * let 400 matches of other projects hide this project's (Codex round 27 on #101). `any` says whether any fact matches.
 */
function ftsFacts(store, reader, text) {
  // The index holds the segmented words of each fact (segment.mjs); the query is built the same way.
  let q = match(String(text))
  if (q && !fullTextValid(store, q)) q = null
  // Plus the literal words (a code, a number) the segmenter may split.
  const like = `%${String(text).replace(/[%_]/g, "")}%`
  const sql = q ? `(${cond.fullText} OR f.text LIKE ?)` : "f.text LIKE ?"
  const args = q ? [q, like] : [like]
  const any = reader.anyFact(sql, args)
  return { sql, args, any }
}

const linkView = (l) => ({ src: l.src, rel: l.rel, dst: l.dst, basis: l.basis })

// The relations of a node this reader may be shown, for every output that lists them (a fact's or an event's links), are
// reader.linksOf: the graph walk applies the same reader.edge and reader.node (Codex on #101: with: ["links"] returned a
// relation the walk hid), known_by included (round 21).

/** A conversation: when, and its title only where its summary may be shown (and was written before known_by). */
function sessionView(store, id, context) {
  const e = store.episode(id)
  return e ? { started: context.clock.at(e.started_at), ...(context.reader.summary(e) && e.title ? { title: e.title } : {}) } : {}
}

function shape(f, want, context) {
  const reader = context.reader
  // known_by: the fact is shown as it stood then (a replacement or a TTL's end learnt after the cutoff is not known yet).
  f = reader.asKnown(f)
  const out = {
    id: f.id,
    text: f.text,
    // When it applies, as memory_search shows it (view.mjs factView): a rule for voice is not a rule for everything
    // (Codex round 9 on #101).
    ...(f.condition ? { condition: f.condition } : {}),
    kind: f.kind,
    section: f.section,
    status: f.valid_to && f.status === "active" ? "ended" : f.status,
    scope: f.scope ?? "global",
    ...(f.slot ? { key: f.slot } : {}),
    held_from: context.clock.at(f.valid_from ?? f.recorded_at),
    ...(f.valid_to ? { held_until: context.clock.at(f.valid_to) } : {}),
    recorded: context.clock.at(f.recorded_at),
    // what the host itself observed (AppSandbox procedures, GUI observations) is never the user's word (Codex round 19)
    basis: f.provenance === "system_observed" || f.certainty === "observed" ? "system_observed"
      : f.certainty === "inferred" ? "observed" : f.provenance === "user_ratified" ? "user_ratified" : "user_stated",
    ...(f.superseded_by ? { replaced_by: f.superseded_by } : {}),
    ...(f.revalidate ? { verify_before_use: safeReason(f.revalidate) } : {}),
    ...(() => {
      // a correction the reader may not see, or recorded after known_by, is not named (reader.pending)
      const pending = reader.pending(f)
      return pending ? { change_pending: { id: pending.id, text: pending.text, waits_for: pending.gate } } : {}
    })(),
  }
  if (want.includes("evidence"))
    // only words of conversations the reader may see, said before known_by (reader.evidence), and before the cut to three
    out.evidence = reader.take(f.evidence ?? [], "evidence", 3).map((e) => ({ session: e.session_id, seq: e.seq, said: e.quote, at: context.clock.at(e.at), by: e.role ?? "user" }))
  if (want.includes("versions")) {
    // none of the forgotten or retracted rows chainFrom walks is shown, nor a version this reader may not see or memory
    // learnt after known_by (reader.versions)
    out.versions = reader.versions(f).map((v) => ({ id: v.id, text: v.text, ...(v.condition ? { condition: v.condition } : {}), status: v.status, held_from: context.clock.at(v.valid_from ?? v.recorded_at), held_until: context.clock.at(v.valid_to) }))
  }
  if (want.includes("links")) out.links = reader.linksOf(`fact:${f.id}`).map(linkView)
  return out
}

function safeReason(text) {
  try {
    return JSON.parse(text).reason
  } catch {
    return "source_changed"
  }
}
