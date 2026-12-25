// The user as the memory knows them: a card per section (Markdown files the user can open in the side panel, with the history of
// what changed), and the short block every request carries. Habits of time are counted from when the user wrote, never guessed.
// Patterns of type and mood are shown only once they were seen in enough sessions, and always as observed, not as facts.

import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync, readdirSync, unlinkSync } from "node:fs"
import path from "node:path"
import { expired } from "./recall.mjs"
import { OBSERVATION, SEEN_AGAIN } from "./store.mjs"
import { HOST, scopesOf } from "./scope.mjs"
import { guards } from "./extract.mjs"
import { readerFor, evidenceCounts } from "./access.mjs"
import { assertWritableInTest } from "./guard.mjs"

export const ORDER = ["communication", "work", "identity", "preferences", "habits", "relationships", "emotional", "type", "health"]
const TITLE = {
  identity: "身份 · identity",
  work: "工作 · work",
  communication: "沟通 · communication",
  preferences: "喜好 · preferences",
  habits: "习惯 · habits",
  type: "类型 · type",
  emotional: "情绪 · emotional",
  relationships: "关系 · relationships",
  health: "健康 · health",
}
const BLOCK_CHARS = 1400 // with the digest and the note, some 900 tokens
const DIGEST_CHARS = 420
const PER_SECTION = 6
const DAY = 86_400_000
const EMOTION_SHOWN = 3 * DAY // a feeling is told for three days; afterwards only a pattern is

const pad = (n) => String(n).padStart(2, "0")
/** Local dates: the user reads them in their own time. */
const day = (at) => {
  const d = new Date(at)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
const md = (at) => day(at).slice(5)
/** What the block carries: who the user is and how they want things, not the history of what happened (that is searched). */
const IN_BLOCK = new Set(["profile", "preference", "feedback", "fact", "habit", "relationship", "pattern", "emotion", "plan"])

/**
 * Better first: what the user said again in several conversations, confirmed, stated rather than observed, said lately (a rule
 * from three months ago that was never said again weighs less than last week's), the user's own rules for the assistant.
 */
export function weight(fact, sessions, at = Date.now()) {
  const age = (at - (fact.last_seen ?? fact.valid_from ?? fact.recorded_at)) / DAY
  return (
    Math.log2(1 + sessions) +
    1.2 * Math.exp(-age / 30) +
    (fact.confirmed ? 1 : 0) +
    (fact.certainty === "stated" ? 0.3 : 0) +
    (fact.kind === "feedback" || fact.kind === "profile" ? 0.3 : 0) +
    0.3 * fact.confidence
  )
}
function rank(facts, evidenceCount, lastSeen, at) {
  return facts
    .map((f) => ({ f, w: weight({ ...f, last_seen: lastSeen(f.id) }, evidenceCount(f.id), at) }))
    .sort((a, b) => b.w - a.w)
    .map((x) => x.f)
}

/**
 * The facts each section shows now. `reader`: the request's reader (access.mjs); without one, a reader of the sections the
 * user opened (`allowSpecial`: health …) as of `at`.
 */
export function sections(store, { allowSpecial = [], at = Date.now(), reader = null } = {}) {
  reader = readerFor(store, { reader, allowSpecial, asOf: at })
  const said = evidenceCounts(store, { at })
  const evidenceCount = (id) => said.get(id)?.n ?? 0
  const lastSeen = (id) => said.get(id)?.last ?? undefined
  const out = {}
  for (const fact of store.facts({ status: ["active"], asOfMs: at })) {
    // Its section and everything it carries under the sections open now (Codex on #73), and whatever else the reader holds a
    // fact to (its tiers, its project).
    if (!reader.visible(fact)) continue
    if (fact.inject_default === 0 || fact.location_tier === "exact_address") continue
    // Something it rests on was corrected or taken back: not given as current until a check confirms it (cognitive Memory).
    if (fact.revalidate) continue
    // A change the user asked for waits (a candidate replaces it): not told as current unasked (review of 75e468e, D3).
    if (store.pendingFor?.(fact.id)) continue
    if (reader.lapsed(fact)) continue
    if (fact.kind === "emotion" && at - (fact.valid_from ?? fact.recorded_at) > EMOTION_SHOWN) continue
    ;(out[fact.section] ??= []).push(fact)
  }
  for (const key of Object.keys(out)) out[key] = rank(out[key], evidenceCount, lastSeen, at)
  return out
}

const line = (fact) =>
  `${fact.text}${fact.condition ? `（${fact.condition}）` : ""}${fact.certainty === "inferred" ? "（观察）" : ""}${fact.kind === "emotion" ? ` (${md(fact.valid_from ?? fact.recorded_at)})` : ""}`

/** Quiet hours as their own runs around the clock ("0–8、18–23"; "22–5" across midnight), never one span over the active
 *  hours between them (Codex on #73: quiet hours on both sides of a 9–17 day read "0–23 点几乎不在"). */
export function quietRuns(hours) {
  const set = new Set(hours)
  if (set.size >= 24) return "0–23"
  const runs = []
  // Start at an hour that is not quiet, so a run across midnight stays whole.
  const start = [...Array(24).keys()].find((h) => !set.has(h))
  for (let k = 1; k <= 24; k++) {
    const h = (start + k) % 24
    if (!set.has(h)) continue
    if (runs.length && runs.at(-1).to === (h + 23) % 24) runs.at(-1).to = h
    else runs.push({ from: h, to: h })
  }
  return runs.map((r) => (r.from === r.to ? `${r.from}` : `${r.from}–${r.to}`)).join("、")
}

/**
 * How many of the user's messages (in the 90 days counted) before an hour is called usual or quiet. Below about 50, spread over
 * 24 hours and 7 days (two a day-hour at most), whether an hour has 0 or 1 is chance, and the line goes into every request
 * (Claude review on #73, round 17: a new user was told "最常在 0 点、1 点 … ；0–23 点几乎不在" from one message).
 */
export const MIN_HABIT_MESSAGES = 50

/**
 * Messages expected in each hour the user writes in before an hour with (almost) none is called quiet. With ten expected, an
 * hour in use shows 0 or 1 by chance once in about two thousand; with three, as 50 messages over 15 hours give, one in five
 * (Claude review on #73, round 18: about two working hours were called quiet at 50 messages).
 */
export const QUIET_PER_HOUR = 10

/**
 * The hours counted: the up to four most used (from MIN_HABIT_MESSAGES) and the quiet ones (at most 1% of the messages, and at
 * most one; only once the hours in use hold QUIET_PER_HOUR each), never an hour in both and never one with nothing in it; null
 * below MIN_HABIT_MESSAGES. Sleep work runs in the quiet ones.
 */
export function hourHabits(activity) {
  if (!activity?.messages || activity.messages < MIN_HABIT_MESSAGES || !Array.isArray(activity.hours)) return null
  const limit = Math.max(1, activity.messages * 0.01)
  const hours = activity.hours.map((n, h) => ({ n, h }))
  const used = hours.filter((x) => x.n > limit).length
  const quiet = used && activity.messages / used >= QUIET_PER_HOUR ? hours.filter((x) => x.n <= limit).map((x) => x.h) : []
  const top = hours.filter((x) => x.n > limit).sort((a, b) => b.n - a.n || a.h - b.h).slice(0, 4).map((x) => x.h).sort((a, b) => a - b)
  return { top, quiet }
}

/** Habits of time, counted: the hours and days the user writes most. */
export function habitLine(activity) {
  const counted = hourHabits(activity)
  if (!counted?.top.length) return null
  const names = ["日", "一", "二", "三", "四", "五", "六"]
  const day = activity.days.map((n, d) => ({ n, d })).sort((a, b) => b.n - a.n)[0]
  return `用户最常在 ${counted.top.map((h) => `${h} 点`).join("、")} 写消息，周${names[day.d]}最多${counted.quiet.length ? `；${quietRuns(counted.quiet)} 点几乎不在` : ""}（按 ${activity.messages} 条消息计）`
}

/** A rough count of tokens: a CJK character is about one, other text about four characters each. */
export const tokens = (text) => {
  const cjk = (String(text).match(/[\u3400-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]/g) ?? []).length
  return Math.ceil(cjk + (String(text).length - cjk) / 4)
}

// The four blocks and what each may take (characters; with the headers and the note some 850 tokens in all).
const BUDGET = { rules: 380, identity: 440, project: 420, toc: 360 }
const PERSONAL = ["identity", "communication", "preferences", "relationships", "habits", "type", "emotional"]

/** Facts in order of weight until the room is used; breadth first across `groups` when given. */
function fill(groups, room, ids) {
  const out = []
  let chars = 0
  // One per group in turn, up to PER_SECTION each; one that does not fit is passed over and the next of its group tried
  // (Codex on #73: a 390-character rule first in line left the block empty though shorter ones fitted).
  const next = groups.map(() => 0)
  const taken = groups.map(() => 0)
  for (let added = true; added; ) {
    added = false
    groups.forEach((list, g) => {
      if (taken[g] >= PER_SECTION) return
      while (next[g] < list.length) {
        const fact = list[next[g]++]
        const text = `- ${line(fact)}`
        if (chars + text.length > room) continue
        out.push(text)
        ids.push(fact.id)
        chars += text.length
        taken[g]++
        added = true
        return
      }
    })
  }
  return out
}

/**
 * The block every request carries, in four parts (the user's design of 2026-11-30):
 *  [Rules] the user's rules for how the assistant works (procedural); [Identity & preferences] who they are, how they want things,
 *  their habits (counted) and, for three days, how they feel; [Project] what holds in the project the session is in, when it is
 *  one; [Memory index] the last conversations, one line each, so the agent knows what it can pull with memory_search.
 * The text depends only on the memory and the project, so the prompt prefix stays cached.
 */
export function block(store, { allowSpecial = [], at = Date.now(), habits, project, host = HOST, agent = null, recentSummary = "", stableOnly = false, reader = null, withheld = null } = {}) {
  const isChat = String(agent ?? "").toLowerCase() === "chat"
  // The block's reader (access.mjs), mode "profile": an engineering agent's block never carries the private tier (ADR-001):
  // emotions, health, special, and whatever belongs to a private life thread or an affect record; nor does the stable block
  // of the user's own agent. Its project's conversations, the sections open now, as of `at`.
  reader = readerFor(store, { reader, agent: isChat ? "chat" : agent ?? "engineering", mode: "profile", project, allowSpecial, asOf: at, withheld })
  if (isChat && stableOnly) reader = reader.restrict({ tiers: ["shared", "life"] })
  const engineering = !isChat || stableOnly
  const shown = sections(store, { at, reader })
  const ids = []
  const all = Object.values(shown).flat()
  // What holds everywhere, and what holds on this machine: a fact about another machine is not this one's rule (2026-12-03:
  // every host's facts were shown as if they held here).
  const scoped = (f) => f.scope === "global" || !f.scope || f.scope === `host:${host}`
  const rules = all.filter((f) => scoped(f) && (f.memory_type === "procedural" || f.kind === "feedback"))
  const ruleIDs = new Set(rules.map((f) => f.id))
  const rank = (list) => {
    const order = new Map(all.map((f, i) => [f.id, i]))
    return [...list].sort((a, b) => order.get(a.id) - order.get(b.id))
  }
  const said = new Map([...evidenceCounts(store, { ids: rules.map((f) => f.id) })].map(([id, c]) => [id, c.n]))
  const tier = (f) => (guards(f.text) ? 0 : (said.get(f.id) ?? 0) >= 2 ? 1 : 2)
  const always = rank(rules.filter((f) => !f.condition))
  const ruleOrder = [...always].sort((a, b) => tier(a) - tier(b) || (tier(a) === 1 ? (said.get(b.id) ?? 0) - (said.get(a.id) ?? 0) : 0))
  // The user's own agent (role "chat" since chat and build are one, 2026-12-08) gets the rules, its project and work too.
  const ruleLines = fill([ruleOrder], BUDGET.rules, ids)
  // (The private tier never reaches an engineering agent's block: the reader, above. Everything else stays as it always was.)
  const personal = PERSONAL.map((section) => (shown[section] ?? []).filter((f) => scoped(f) && !ruleIDs.has(f.id) && IN_BLOCK.has(f.kind) && f.memory_type !== "episodic"))
  const personalLines = [...(habits ? [`- ${habits}`] : []), ...fill(personal, BUDGET.identity - (habits ? habits.length + 2 : 0), ids)]
  // The project's facts under every name memory has for it ("starmap" and "starmapserver" are one).
  const projectScopes = new Set(scopesOf(store, project))
  const projectFacts = project ? all.filter((f) => projectScopes.has(f.scope)) : []
  const projectLines = fill([rank(projectFacts)], BUDGET.project, ids)
  // The memory's map: what the user's conversations keep coming back to, and the recent ones, those that worked a problem
  // through (a cause chain) first, so that the agent knows what it can pull with memory_search.
  const toc = []
  let tchars = 0
  // Only from facts the reader may be shown now, and only names that may be (Codex on #73: a closed health section's entity
  // still showed as a topic), counted only over facts this conversation may see (F-1 soak 2026-12-11: in Puffin-Z57's folder
  // the index named the owners of Bittern-Q28 and Lynx-M88): reader.topics. For an engineering agent, only over the facts of
  // the block's own sections.
  const inBlock = new Set(all.map((f) => f.id))
  const topics = stableOnly && isChat ? [] : reader.topics(8, engineering ? (id) => inBlock.has(id) : null)
  if (topics.length) {
    const text = `- 常谈：${topics.map((t) => t.name).join(" · ")}`
    toc.push(text)
    tchars += text.length
  }
  // A digest written before the rule (or under a section since closed) stays out of the index too.
  const recent = stableOnly && isChat ? [] : reader.pageSessions({ where: ["ended_at >= ?"], args: [at - 30 * DAY] }, 30, (e) => e.digest && reader.summary(e))
  const ordered = [...recent.filter((e) => e.chain), ...recent.filter((e) => !e.chain)].slice(0, 10)
  for (const e of ordered) {
    const text = `- ${md(e.ended_at)} ${e.digest}${e.chain ? " ⟶ 有排错经过" : ""}${e.topics?.length ? ` [${e.topics.slice(0, 3).join("/")}]` : ""}`
    if (tchars + text.length > BUDGET.toc) break
    toc.push(text)
    tchars += text.length
  }
  if (!ruleLines.length && !personalLines.length && !projectLines.length && !toc.length && !recentSummary) return { text: "", ids, names: [] }
  const text = [
    `<user_memory updated="${day(at)}">`,
    ...(ruleLines.length ? ["[Rules · 用户定的规矩]", ...ruleLines] : []),
    ...(personalLines.length ? ["[Identity & preferences · 画像]", ...personalLines] : []),
    ...(projectLines.length ? [`[Project ${project} · 本项目]`, ...projectLines] : []),
    ...(isChat && recentSummary ? [recentSummary] : []),
    ...(toc.length ? ["[Memory index · 最近的对话，详情用 memory_search]", ...toc] : []),
    "</user_memory>",
    "From the user's own words (or conclusions they approved). Each line is what held when it was said: what the user says now is newer, and where the two differ it has changed and their words now hold. Use it where it helps; it is not something to agree with, 观察 marks an observed pattern. Do not mention it unless asked. memory_search and conversation_search pull more; on the user's word, memory_remember keeps or corrects and memory_forget removes.",
  ].join("\n")
  // which conversations its index lines are from (the facts' own are found by their ids: store.originsOf), and the topics named
  return { text, ids, names: topics.map((t) => t.name), sessions: ordered.slice(0, toc.length).map((e) => e.session_id), tokens: tokens(text) }
}

/**
 * The cards: one Markdown file per section with what it says now and how it changed. Each is put in its place whole. Only with the
 * lock of Memory's file held (engine.mjs refreshCards): one writer at a time, so a half-written one it finds is a stopped one's.
 */
export function writeCards(store, dir, { allowSpecial = [], habits, at = Date.now() } = {}) {
  assertWritableInTest(dir, "profile cards folder")
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  // The cards are the user's own files: a reader of the sections open now, nothing else.
  const reader = readerFor(store, { allowSpecial, asOf: at })
  const shown = sections(store, { at, reader })
  // Values replaced (superseded) stay off the cards: past values are for an explicit question about history only (the user's
  // decision of 2026-12-01). What waits (candidate), is in doubt (disputed) or ran out (expired) is still listed for review.
  const listed = readerFor(store, { allowSpecial })
  const history = store
    .facts({ status: ["disputed", "expired", "candidate"], limit: 2000 })
    .filter((f) => listed.visible(f))
  const written = []
  for (const section of ORDER) {
    const facts = shown[section] ?? []
    const past = history.filter((f) => f.section === section)
    if (!facts.length && !past.length && !(section === "habits" && habits)) continue
    const body = [
      `# ${TITLE[section]}`,
      "",
      ...(section === "habits" && habits ? [`- ${habits}`] : []),
      ...facts.map((f) => `- ${line(f)}  \`${f.id}\` ${day(f.valid_from ?? f.recorded_at)}`),
      ...(past.length
        ? [
            "",
            "## 历史 · history",
            ...past.slice(0, 40).map(
              (f) =>
                `- ${f.status === "candidate" ? "待确认" : f.status === "disputed" ? "有出入" : f.status === "expired" ? "已过期" : "~~"}${f.status === "superseded" ? f.text + (f.superseded_by ? "~~ → 已更新" : "~~") : " " + f.text} \`${f.id}\` ${day(f.recorded_at)}`,
            ),
          ]
        : []),
      "",
    ].join("\n")
    const file = path.join(dir, `${section}.md`)
    written.push(file)
    if (existsSync(file) && readFileSync(file, "utf8") === body) continue
    const temp = `${file}.${process.pid}.tmp`
    writeFileSync(temp, body, { mode: 0o600 })
    renameSync(temp, file)
  }
  for (const name of readdirSync(dir)) if (/\.md\.\d+\.tmp$/.test(name)) unlinkSync(path.join(dir, name))
  for (const name of readdirSync(dir)) if (name.endsWith(".md") && !written.includes(path.join(dir, name)) && ORDER.includes(name.slice(0, -3))) unlinkSync(path.join(dir, name))
  return written
}

/**
 * The nightly upkeep (it never makes a fact): feelings and other facts past their days expire; a candidate that waits to be
 * seen again (a pattern or type, a habit, a rule said once) and was seen in at least two sessions over at least fourteen days
 * becomes active (an observed one shown as 观察); a candidate never seen again in 120 days expires.
 */
export function consolidate(store, { at = Date.now() } = {}) {
  const report = { expired: 0, promoted: 0, dropped: 0 }
  for (const fact of store.facts({ status: ["active"] })) {
    if (expired(fact, at)) {
      store.update(fact.id, { status: "expired" }, "consolidate", "expire")
      report.expired++
    }
  }
  for (const fact of store.facts({ status: ["candidate"] })) {
    const seen = store.sightings(fact.id, fact)
    // A value the user forgot, seen only before they forgot it, is not promoted back (a tombstone: the user's decision of
    // 2026-12-01).
    if (store.tombstoned(fact, seen.last ?? fact.valid_from ?? fact.recorded_at)) {
      store.update(fact.id, { status: "forgotten" }, "consolidate", "forget")
      continue
    }
    // A candidate past its days, even from its latest sighting, is expired: never promoted, it replaces nothing (Codex on #73:
    // promoted, it superseded the value in force and expired the next night, and the slot was empty).
    if (expired({ ...fact, valid_from: seen.last ?? fact.valid_from }, at)) {
      store.update(fact.id, { status: "expired" }, "consolidate", "expire")
      report.dropped++
      continue
    }
    // Seen often enough, unless it waits for the user's own words (a gate sightings do not open: no words of theirs carry it).
    if (seen.enough && SEEN_AGAIN.includes(fact.gate ?? null)) {
      report.promoted++
      // Marked as promoted by observation: deleting sessions until it is no longer seen enough takes it back (Codex on #73).
      store.confirmedBy(fact.id, OBSERVATION)
      // Promoted into a slot, on the slot's timeline as reconcile puts it (Claude review on #73, round 2: a January pattern
      // promoted in March closed March's value): said before the value in force, it becomes history behind the nearest one
      // after it; said after, it replaces the value in force.
      const scope = fact.scope ?? "global"
      const cond = fact.condition ?? null
      let start = fact.valid_from ?? fact.recorded_at
      // A value in force seen again after this one's start keeps its later sightings as a value of its own (Codex on #73).
      if (fact.slot) for (const old of [...store.bySlot(fact.slot, scope, cond), ...store.slotHistoryAt(fact.slot, scope, cond, start)]) if (old.id !== fact.id && old.status !== "candidate") store.splitAt(old.id, start, "consolidate")
      // Seen again after a stated value began, it holds from its latest sighting, not from its first (Claude review on #73,
      // round 4: a pattern seen January to November became January's history behind March's value).
      const stated = fact.slot ? store.slotNextAfter(fact.slot, scope, cond, start, { candidates: false }) : null
      if (stated && seen.last > (stated.valid_from ?? stated.recorded_at)) start = seen.last
      const current = fact.slot ? store.bySlot(fact.slot, scope, cond).filter((old) => old.id !== fact.id && old.status === "active") : []
      const later = current.filter((old) => (old.valid_from ?? old.recorded_at) > start).sort((x, y) => (x.valid_from ?? x.recorded_at) - (y.valid_from ?? y.recorded_at))
      // Bounded by a value after it on the whole timeline even with nothing in force (Claude review on #73, round 15).
      const bound = fact.slot ? store.slotNextAfter(fact.slot, scope, cond, start, { candidates: false }) : null
      // The user emptied the slot after its last sighting: it ends there, never current (the user's decision of 2026-12-01).
      const emptied = fact.slot ? store.emptiedAfter(fact.slot, scope, cond, Math.max(start, seen.last ?? start)) : null
      if (later.length || (bound && bound.id !== fact.id) || emptied) {
        const after = bound
        const nearest = after && after.id !== fact.id && after.status !== "candidate" ? after : later[0]
        const next = nearest && (!emptied || (nearest.valid_from ?? nearest.recorded_at) <= emptied.at) ? nearest : null
        const end = next ? (next.valid_from ?? next.recorded_at) : emptied.at
        const by = next ? next.id : emptied.fact_id && store.fact(emptied.fact_id) ? emptied.fact_id : null
        store.update(fact.id, { status: "superseded", superseded_by: by, valid_from: start, valid_to: end }, "consolidate", "promote")
        for (const before of store.slotHistoryAt(fact.slot, scope, cond, start))
          if (before.id !== fact.id) store.update(before.id, { valid_to: start, superseded_by: fact.id }, "consolidate", "supersede")
        // And one still in force that began before it (a value beside its later special copy: round 17).
        for (const old of current)
          if ((old.valid_from ?? old.recorded_at) <= start) store.update(old.id, { status: "superseded", valid_to: start, superseded_by: fact.id }, "consolidate", "supersede")
        continue
      }
      // Promoted from a start its days have run past: expired, not promoted (the same rule from where it would begin).
      if (expired({ ...fact, valid_from: start }, at)) {
        store.update(fact.id, { status: "expired" }, "consolidate", "expire")
        report.promoted--
        report.dropped++
        continue
      }
      store.update(fact.id, { status: "active", valid_from: start, ...(fact.gate ? { gate: null } : {}) }, "consolidate", "promote")
      for (const old of current) store.supersede(old.id, fact.id, "consolidate")
      // History of the slot that still held at its start ends there (round 15).
      if (fact.slot)
        for (const before of store.slotHistoryAt(fact.slot, scope, cond, start))
          if (before.id !== fact.id) store.update(before.id, { valid_to: start, superseded_by: fact.id }, "consolidate", "supersede")
      // The fact the model said it replaces (reconcile kept it in force while this was a candidate: Codex on #73).
      store.applyReplacement(fact.id, "consolidate", at)
    } else if (at - (seen.last ?? fact.recorded_at) > 120 * DAY) {
      store.update(fact.id, { status: "expired" }, "consolidate", "expire")
      report.dropped++
    }
  }
  return report
}
