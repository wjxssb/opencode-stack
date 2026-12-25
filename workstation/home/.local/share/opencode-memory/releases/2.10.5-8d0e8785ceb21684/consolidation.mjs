/**
 * Companion Memory 2.6 — M3 Long-Term Consolidation & Offline Weekly Reflection (M3-A, M3-B, M3-C, M3-F)
 *
 * Architectural Invariants:
 * - Level 1 (chunks, episodes, quotes, source_message_id): immutable raw evidence, never overwritten.
 * - Level 2 (facts, affect, threads, thread_events): evolving structured memory; protected facts
 *   (`user_asserted`, `confirmed`, `stated`) are never silently dropped or overridden without evidence.
 * - Level 3 (reflections): derived-only (`certainty = 'derived'`), traceable to Level 1/2 IDs
 *   (`derived_from`), never auto-promoted to user-stated facts, auto-invalidated when sources change,
 *   never reflection-on-reflection, zero clinical/essentialist trait labeling.
 * - Strictly offline/manual/scheduled: never executed on the hot chat request path.
 */
import { createHash } from "node:crypto"
import { specialAllowed, factShown } from "./store.mjs"

function openSections(store) {
  try {
    const value = JSON.parse(store.get("allow_special") ?? "[]")
    return Array.isArray(value) ? value : []
  } catch {
    return []
  }
}
import { consolidate as consolidateProfile, tokens } from "./profile.mjs"
import { partsInTimezone, DEFAULT_TZ, visibleAsOf } from "./temporal.mjs"
import { words } from "./segment.mjs"

const DAY_MS = 86_400_000

const CLINICAL_OR_PERMANENT_RE =
  /(?:抑郁症|焦虑症|双相情感|强迫症|边缘型人格|人格障碍|精神分裂|精神疾病|心理障碍|临床诊断|反社会人格|自闭症谱系|性格缺陷|心理缺陷|天生就是|永远都是|骨子里就是|本质上就是个|clinical\s+depression|bipolar|ocd\b|borderline|personality\s+disorder|psychiatric|mentally\s+ill|permanently\s+flawed)/i

const ZH_STOP = new Set([
  "的", "了", "呢", "吗", "着", "是", "在", "我", "你", "他", "她", "它",
  "这", "那", "之", "啊", "哦", "嗯", "也", "都", "把", "被", "给", "很",
  "好", "吧", "到", "和", "与", "为", "什", "么", "不", "没", "太", "真",
])

function meaningfulTokens(text) {
  return words(String(text ?? "")).filter((w) => (/[\u3400-\u9fff]/.test(w) ? !ZH_STOP.has(w) : w.length >= 2))
}

function tokenOverlap(a, b) {
  const ta = new Set(meaningfulTokens(a))
  const tb = new Set(meaningfulTokens(b))
  if (!ta.size || !tb.size) return 0
  let hit = 0
  for (const w of ta) if (tb.has(w)) hit++
  return hit / Math.min(ta.size, tb.size)
}

export function bigramSimilarity(a, b) {
  const norm = (s) => String(s ?? "").toLowerCase().replace(/[\s，。、,.!！?？:：;；"'`()（）\[\]-]+/g, "")
  const sa = norm(a)
  const sb = norm(b)
  if (!sa || !sb) return 0
  if (sa === sb) return 1
  if (sa.length < 2 || sb.length < 2) return sa === sb ? 1 : 0
  const grams = (s) => {
    const out = new Map()
    for (let i = 0; i < s.length - 1; i++) {
      const g = s.slice(i, i + 2)
      out.set(g, (out.get(g) ?? 0) + 1)
    }
    return out
  }
  const ga = grams(sa)
  const gb = grams(sb)
  let inter = 0
  for (const [g, count] of ga) inter += Math.min(count, gb.get(g) ?? 0)
  return (2 * inter) / (sa.length - 1 + (sb.length - 1))
}

export function isProtectedFact(fact) {
  if (!fact) return false
  if (fact.certainty === "observation" || fact.provenance === "extracted" || fact.provenance === "inferred") return false
  return (
    fact.provenance === "user_asserted" ||
    fact.provenance === "user_ratified" ||
    fact.provenance === "confirmed" ||
    fact.certainty === "stated" ||
    Boolean(fact.confirmed)
  )
}

export function hasClinicalOrPermanentLabel(text) {
  return CLINICAL_OR_PERMANENT_RE.test(String(text ?? ""))
}

export function weekKeyFor(epochMs = Date.now(), tz = DEFAULT_TZ()) {
  const p = partsInTimezone(epochMs, tz)
  const utcDate = new Date(Date.UTC(p.year, p.month - 1, p.day))
  const dayNum = utcDate.getUTCDay() || 7
  utcDate.setUTCDate(utcDate.getUTCDate() + 4 - dayNum)
  const yearStart = new Date(Date.UTC(utcDate.getUTCFullYear(), 0, 1))
  const weekNo = Math.ceil(((utcDate - yearStart) / DAY_MS + 1) / 7)
  return `${utcDate.getUTCFullYear()}-W${String(weekNo).padStart(2, "0")}`
}

function sourceHashOf(payload) {
  return createHash("sha256").update(JSON.stringify(payload)).digest("hex").slice(0, 24)
}

function assertValidSourceIds(store, ids = []) {
  const unique = [...new Set((ids ?? []).map((s) => String(s ?? "").trim()).filter(Boolean))]
  const out = []
  for (const id of unique) {
    if (id.startsWith("ref_")) continue
    const exists =
      store.db.query("SELECT 1 FROM facts WHERE id = ?").get(id) ||
      store.db.query("SELECT 1 FROM affect WHERE id = ?").get(id) ||
      store.db.query("SELECT 1 FROM threads WHERE thread_id = ?").get(id) ||
      store.db.query("SELECT 1 FROM episodes WHERE session_id = ?").get(id)
    if (exists) out.push(id)
  }
  return out
}

/**
 * M3-F: Bridge session affects to matching lifecycle threads (never merging observed -> explicit).
 */
export function linkSessionAffectsToThreads(store, { at = Date.now(), sessionID = null, maxGapDays = 14 } = {}) {
  const params = []
  let sql =
    "SELECT id, session_id, emotion, valence, cause, evidence_quote, evidence_type, occurred_at, recorded_at, thread_id " +
    "FROM affect WHERE status IN ('active', 'candidate') AND retracted_at IS NULL AND thread_id IS NULL AND COALESCE(occurred_at, recorded_at) <= ?"
  params.push(at)
  if (sessionID) {
    sql += " AND session_id = ?"
    params.push(sessionID)
  }
  const unlinked = store.db.query(sql).all(...params)
  if (!unlinked.length) return { linked: 0, pairs: [] }

  const threads = store.threads({
    statuses: ["open", "in_progress", "paused", "stale", "completed"],
    asOfMs: at,
    limit: 100,
  })
  if (!threads.length) return { linked: 0, pairs: [] }

  const threadSessionMap = new Map()
  for (const t of threads) {
    const evRows = store.db
      .query("SELECT DISTINCT session_id FROM thread_events WHERE thread_id = ? AND session_id IS NOT NULL")
      .all(t.thread_id)
    threadSessionMap.set(t.thread_id, new Set([t.last_session_id, ...evRows.map((r) => r.session_id)].filter(Boolean)))
  }

  const pairs = []
  for (const aff of unlinked) {
    const affText = `${aff.cause ?? ""} ${aff.evidence_quote ?? ""}`.trim()
    const affTime = aff.occurred_at ?? aff.recorded_at ?? at
    let best = null
    let bestScore = 0

    for (const t of threads) {
      const sameSession = aff.session_id && threadSessionMap.get(t.thread_id)?.has(aff.session_id)
      const uqStr = Array.isArray(t.unresolved_questions) ? t.unresolved_questions.join(" ") : (t.unresolved_questions ?? "")
      const threadText = `${t.topic ?? ""} ${t.entity_name ?? ""} ${t.current_state ?? ""} ${uqStr}`.trim()
      const lex = tokenOverlap(affText, threadText)
      const gapDays = Math.abs(affTime - (t.last_event_at ?? t.updated_at ?? affTime)) / DAY_MS
      if (gapDays > maxGapDays && !sameSession) continue
      if (!sameSession && lex < 0.34) continue

      const score = (sameSession ? 0.55 : 0) + lex * 0.6 + (t.status === "open" || t.status === "in_progress" ? 0.1 : 0)
      if (score > bestScore && (lex >= 0.2 || (sameSession && threads.filter((x) => threadSessionMap.get(x.thread_id)?.has(aff.session_id)).length === 1))) {
        bestScore = score
        best = t
      }
    }

    if (best) {
      if (store.linkAffectToThread(aff.id, best.thread_id, "consolidation")) {
        pairs.push({
          affect_id: aff.id,
          thread_id: best.thread_id,
          topic_name: best.topic,
          evidence_type: aff.evidence_type,
        })
      }
    }
  }
  return { linked: pairs.length, pairs }
}

/**
 * M3-A Level 2 conflict & duplicate resolver.
 * Never mutates or supersedes protected user_asserted / confirmed / stated facts unless
 * explicitly replaced by an even newer higher-priority/stated fact on the same exact slot+scope.
 */
export function resolveConflictCandidates(store, { at = Date.now(), dryRun = false } = {}) {
  const active = store.db
    .query(
      `SELECT id, text, section, kind, slot, scope, condition, provenance, certainty, confirmed,
              confidence, valid_from, valid_to, recorded_at, updated_at
       FROM facts
       WHERE status = 'active' AND slot IS NOT NULL AND TRIM(slot) != '' AND COALESCE(valid_from, recorded_at) <= ?
       ORDER BY COALESCE(valid_from, recorded_at) ASC, recorded_at ASC`,
    )
    .all(at)

  const bySlot = new Map()
  for (const f of active) {
    const key = `${f.scope ?? "global"}::${String(f.slot).toLowerCase()}::${f.condition ?? ""}`
    if (!bySlot.has(key)) bySlot.set(key, [])
    bySlot.get(key).push(f)
  }

  let supersededDup = 0
  const unresolvedConflicts = []

  for (const [key, group] of bySlot) {
    if (group.length < 2) continue
    // Walk chronologically: check for near-duplicate observed facts covered by stronger/newer facts,
    // and check for unresolved same-slot conflicts.
    for (let i = 0; i < group.length; i++) {
      const earlier = group[i]
      if (earlier._closed) continue
      for (let j = i + 1; j < group.length; j++) {
        const later = group[j]
        if (later._closed) continue
        const sim = bigramSimilarity(earlier.text, later.text)
        const sameText = sim >= 0.86 || (sim >= 0.68 && (!isProtectedFact(earlier) || !isProtectedFact(later)))
        if (sameText) {
          // Keep stronger/protected fact; never replace protected with non-protected.
          if (isProtectedFact(earlier) && !isProtectedFact(later)) {
            if (!dryRun) store.supersede(later.id, earlier.id, "consolidation_dedup")
            later._closed = true
            supersededDup++
          } else if (!isProtectedFact(earlier)) {
            if (!dryRun) store.supersede(earlier.id, later.id, "consolidation_dedup")
            earlier._closed = true
            supersededDup++
            break
          }
          continue
        }
        // Distinct texts in same slot: if earlier is unconfirmed observation and later is user-stated update,
        // safely supersede the old inferred guess; otherwise flag as a gentle contradiction prompt.
        if (!isProtectedFact(earlier) && isProtectedFact(later) && (later.valid_from ?? later.recorded_at) >= (earlier.valid_from ?? earlier.recorded_at)) {
          if (!dryRun) store.supersede(earlier.id, later.id, "consolidation_conflict")
          earlier._closed = true
          supersededDup++
          break
        }
        if (isProtectedFact(earlier) && isProtectedFact(later)) {
          unresolvedConflicts.push({
            slotKey: key,
            slot: earlier.slot,
            facts: [earlier, later],
          })
        }
      }
    }
  }

  return { supersededDup, unresolvedConflicts }
}

function measureDuplicateRate(store, at) {
  const rows = store.db
    .query("SELECT text FROM facts WHERE status = 'active' AND COALESCE(valid_from, recorded_at) <= ?")
    .all(at)
  if (rows.length < 2) return { total: rows.length, nearDuplicates: 0, rate: 0 }
  let nearDuplicates = 0
  const seen = []
  for (const r of rows) {
    const norm = String(r.text ?? "").trim().toLowerCase()
    if (seen.some((prev) => prev === norm || bigramSimilarity(prev, norm) >= 0.88)) {
      nearDuplicates++
    } else {
      seen.push(norm)
    }
  }
  return {
    total: rows.length,
    nearDuplicates,
    rate: Number((nearDuplicates / rows.length).toFixed(4)),
  }
}

/**
 * M3-A + M3-C + M3-F: Run Level 2 consolidation + stale thread marking + emotion-thread linking.
 */
export async function runConsolidation(
  store,
  {
    ask = null,
    at = Date.now(),
    tz = DEFAULT_TZ(),
    staleDays = 14,
    includeWeeklyReflection = false,
    force = false,
    measure = true,
  } = {},
) {
  const started = Date.now()
  const paused = store.pausedReason?.() ?? null
  const gaming = store.get("gaming_mode_active") === "1"
  // Each stage is synchronous SQLite work: the event loop gets a turn between them, so a request that arrives meanwhile (the
  // plugin's context hook) is not held for the whole run. The duplicate-rate metric is skipped in scheduled runs (measure: false).
  const yieldNow = () => new Promise((resolve) => setImmediate(resolve))
  const beforeDup = measure ? measureDuplicateRate(store, at) : null

  // Level 2: resolve slot conflicts & near-dups first (protecting user_asserted/stated against weaker observations), then profile consolidation
  await yieldNow()
  const conflictResult = resolveConflictCandidates(store, { at, dryRun: false })
  await yieldNow()
  const profileResult = consolidateProfile(store, { at })
  await yieldNow()
  const staleResult = store.markStaleThreads({ at, staleDays })
  await yieldNow()
  const linkResult = linkSessionAffectsToThreads(store, { at })
  await yieldNow()

  let reflectionResult = null
  if (includeWeeklyReflection && !paused && (!gaming || force)) {
    reflectionResult = await runWeeklyReflection(store, { ask, at, tz, force })
  }

  const afterDup = measure ? measureDuplicateRate(store, at) : null
  const latencyMs = Date.now() - started

  return {
    ok: true,
    at,
    consolidation_latency_ms: latencyMs,
    level2: {
      profileConsolidated: profileResult,
      supersededDuplicates: conflictResult.supersededDup,
      unresolvedConflicts: conflictResult.unresolvedConflicts.length,
      staleThreadsMarked: staleResult.marked,
      staleThreadIds: staleResult.ids,
      affectsLinked: linkResult.linked,
      linkedPairs: linkResult.pairs,
    },
    duplicateRate: { before: beforeDup, after: afterDup },
    reflection: reflectionResult,
  }
}

function summarizeSourceQuotes(fact) {
  return String(fact?.quote ?? fact?.text ?? "").slice(0, 120)
}

/**
 * M3-B: Offline/scheduled/manual Weekly Reflection synthesis across 7 core prompts.
 * - Never blocks chat first-token latency; respects gaming mode & paused state.
 * - Strictly traces every Level 3 row to valid Level 1/2 `derived_from` IDs.
 * - Deduplicates against existing single facts (`bigramSimilarity >= 0.7`) and filters clinical labels.
 * - Never promotes `observed` affect into permanent trait/personality/preference facts.
 */
export async function runWeeklyReflection(
  store,
  {
    ask = null,
    at = Date.now(),
    tz = DEFAULT_TZ(),
    weekKey = null,
    windowDays = 7,
    force = false,
  } = {},
) {
  const started = Date.now()
  const paused = store.pausedReason?.() ?? null
  if (paused && !force) {
    return { skipped: true, reason: `paused:${paused}`, reflection_latency_ms: Date.now() - started }
  }
  if (store.get("gaming_mode_active") === "1" && !force) {
    return { skipped: true, reason: "gaming_mode_active", reflection_latency_ms: Date.now() - started }
  }

  const wk = weekKey || weekKeyFor(at, tz)
  const windowStart = at - windowDays * DAY_MS
  const open = openSections(store)

  // Gather Level 1/2 sources visible up to `at` without closed special/health leakage
  const allFacts = store.db
    .query(
      `SELECT id, text, kind, section, scope, condition, status, provenance, certainty, confirmed,
              sensitivity, valid_from, valid_to, recorded_at, updated_at, superseded_by, slot
       FROM facts
       WHERE COALESCE(valid_from, recorded_at) <= ?
       ORDER BY COALESCE(valid_from, recorded_at) DESC, recorded_at DESC
       LIMIT 300`,
    )
    .all(at)
    .map((f) => ({
      ...f,
      evidence: store.db.query("SELECT quote, session_id, at FROM evidence WHERE fact_id = ?").all(f.id),
      replaced_by: f.superseded_by,
    }))
    .filter((f) => factShown(f, open, []))

  const recentFacts = allFacts.filter((f) => f.status === "active" && (f.valid_from ?? f.recorded_at) >= windowStart)
  const activeFacts = allFacts.filter((f) => f.status === "active")
  const invalidatedFacts = allFacts.filter(
    (f) => (f.status === "retracted" || f.status === "superseded" || f.status === "disputed") && (f.updated_at ?? f.recorded_at) >= windowStart,
  )

  const recentAffects = store.db
    .query(
      `SELECT id, session_id, thread_id, emotion, valence, intensity, cause, evidence_quote,
              evidence_type, sensitivity, occurred_at, recorded_at, status, retracted_at, updated_at
       FROM affect
       WHERE COALESCE(occurred_at, recorded_at) <= ?
       ORDER BY COALESCE(occurred_at, recorded_at) DESC
       LIMIT 120`,
    )
    .all(at)
    .filter((a) => visibleAsOf(a, at) && a.status !== "forgotten" && (a.sensitivity !== "special" || open.includes("health")) && specialAllowed(a.cause, open))

  const retractedAffects = recentAffects.filter((a) => a.status === "retracted" && (a.retracted_at ?? a.updated_at ?? 0) >= windowStart)
  const activeAffects = recentAffects.filter(
    (a) => (a.status === "active" || a.status === "candidate") && !a.retracted_at && (a.occurred_at ?? a.recorded_at) >= windowStart,
  )

  const threads = store
    .threads({ statuses: ["open", "in_progress", "paused", "stale", "unknown", "completed", "cancelled"], asOfMs: at, limit: 80 })
    .filter((t) => specialAllowed(t.topic, open) && specialAllowed(t.current_state, open))

  const episodes = store.db
    .query(
      `SELECT session_id, title, digest, started_at, ended_at, mood
       FROM episodes
       WHERE COALESCE(ended_at, started_at, 0) BETWEEN ? AND ? AND digest IS NOT NULL
       ORDER BY COALESCE(ended_at, started_at, 0) DESC
       LIMIT 20`,
    )
    .all(windowStart, at)
    .filter((e) => specialAllowed(e.digest, open) && specialAllowed(e.title, open))

  const sourceFingerprint = sourceHashOf({
    wk,
    f: allFacts.slice(0, 120).map((f) => `${f.id}:${f.status}:${f.updated_at}`),
    a: recentAffects.slice(0, 60).map((a) => `${a.id}:${a.status}:${a.thread_id}:${a.updated_at}`),
    t: threads.slice(0, 60).map((t) => `${t.thread_id}:${t.status}:${t.updated_at}:${t.followup_preference}`),
    e: episodes.map((e) => `${e.session_id}:${e.ended_at}`),
  })

  const hashKey = `m3.reflection_hash.${wk}`
  const existing = store.reflections({ weekKey: wk, asOfMs: at, includeSensitivity: open.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"], limit: 50 })
  if (!force && store.get(hashKey) === sourceFingerprint && existing.length > 0) {
    const cachedReport = (() => {
      try {
        return JSON.parse(store.get(`m3.reflection_report.${wk}`) || "null")
      } catch {
        return null
      }
    })()
    return {
      skipped: false,
      cached: true,
      weekKey: wk,
      created_count: 0,
      updated_count: 0,
      invalidated_count: 0,
      reflection_latency_ms: Date.now() - started,
      reflections: existing,
      prompts: cachedReport?.prompts ?? null,
    }
  }

  // Retract prior week reflections that were superseded by newly modified sources
  let invalidatedPrior = 0
  let updatedCount = 0
  if (existing.length > 0) {
    for (const prev of existing) {
      if (store.retractReflection(prev.id, { reason: "source_updated_recompute", actor: "weekly_reflection" })) {
        invalidatedPrior++
      }
    }
  }

  const candidates = []
  const promptDigest = {
    weekly_events: [],
    thread_progress: [],
    open_goals: [],
    preference_shifts: [],
    invalidated_memories: [],
    contradiction_prompts: [],
    followup_hints: [],
  }

  // 1. weekly_events: synthesize >= 2 recent events/episodes/facts (never single-fact echo)
  const eventFacts = recentFacts.filter((f) => f.kind === "event" || f.kind === "fact" || f.kind === "decision").slice(0, 8)
  const eventSources = [
    ...episodes.slice(0, 4).map((e) => ({ id: e.session_id, label: (e.title || e.digest || "").slice(0, 50), sess: e.session_id })),
    ...eventFacts.slice(0, 6).map((f) => ({ id: f.id, label: f.text.slice(0, 55), sess: f.evidence?.[0]?.session_id ?? null })),
  ]
  if (eventSources.length >= 2) {
    const topLabels = eventSources.slice(0, 4).map((x) => x.label)
    const derived = assertValidSourceIds(store, eventSources.slice(0, 6).map((x) => x.id))
    const sessIds = [...new Set(eventSources.map((x) => x.sess).filter(Boolean))]
    if (derived.length >= 2) {
      const summary = `本周综合动态（${wk}，共 ${derived.length} 项记录）：重点围绕 ${topLabels.join("；")} 等事件展开，仅作阶段整理而非新增事实。`
      candidates.push({
        slot: "weekly_events",
        reflection_type: "weekly",
        title: `${wk} 本周重要事件汇总`,
        summary,
        derived_from: derived,
        source_sessions: sessIds,
        sensitivity: "normal",
        confidence: 0.78,
      })
      promptDigest.weekly_events.push(summary)
    }
  }

  // 2. thread_progress: active / stale / completed threads + linked affect continuity
  const activeOrRecentThreads = threads.filter((t) => ["open", "in_progress", "stale", "completed"].includes(t.status)).slice(0, 5)
  if (activeOrRecentThreads.length >= 1) {
    const parts = []
    const tIds = []
    const tSess = []
    for (const t of activeOrRecentThreads.slice(0, 3)) {
      tIds.push(t.thread_id)
      if (t.last_session_id) tSess.push(t.last_session_id)
      const linked = store.threadAffects(t.thread_id, { asOfMs: at, includeSensitivity: ["normal", "personal"] })
      const moodNote = linked.length
        ? (() => {
            const first = linked[0]
            return first.evidence_type === "explicit"
              ? `（曾明确表达情绪：${first.emotion}）`
              : `（附带不确定观察情绪：${first.emotion}）`
          })()
        : ""
      parts.push(`${t.topic}[${t.status}]：${t.current_state}${moodNote}`)
      for (const a of linked.slice(0, 2)) tIds.push(a.id)
    }
    const derived = assertValidSourceIds(store, tIds)
    if (derived.length >= 1) {
      const summary = `持续事件推进梳理（${wk}）：${parts.join("；")}。未完结事项保持开放状态，未假设已结束。`
      candidates.push({
        slot: "thread_progress",
        reflection_type: "pattern",
        title: `${wk} 事件线与情绪推进`,
        summary,
        derived_from: derived,
        source_sessions: [...new Set(tSess)],
        sensitivity: "normal",
        confidence: 0.76,
      })
      promptDigest.thread_progress.push(summary)
    }
  }

  // 3. open_goals: open/stale threads or active plans with unresolved questions
  const openGoals = threads.filter((t) => ["open", "in_progress", "stale"].includes(t.status) && t.followup_preference !== "muted")
  const activePlans = activeFacts.filter((f) => f.kind === "plan").slice(0, 5)
  if (openGoals.length + activePlans.length >= 1) {
    const goalLabels = [
      ...openGoals.slice(0, 3).map((t) => {
        const uq = Array.isArray(t.unresolved_questions) ? t.unresolved_questions.join("、") : (t.unresolved_questions ?? "")
        return `${t.topic}${uq ? `（待定：${uq}）` : `[${t.status}]`}`
      }),
      ...activePlans.slice(0, 2).map((p) => p.text.slice(0, 50)),
    ]
    const derived = assertValidSourceIds(store, [...openGoals.slice(0, 3).map((t) => t.thread_id), ...activePlans.slice(0, 2).map((p) => p.id)])
    if (derived.length >= 1) {
      const summary = `当前仍开放的计划与关注点：${goalLabels.join("；")}。`
      candidates.push({
        slot: "open_goals",
        reflection_type: "followup_hint",
        title: `${wk} 开放目标与待续关注`,
        summary,
        derived_from: derived,
        source_sessions: [...new Set([...openGoals.map((t) => t.last_session_id), ...activePlans.map((p) => p.evidence?.[0]?.session_id)].filter(Boolean))],
        sensitivity: "normal",
        confidence: 0.74,
      })
      promptDigest.open_goals.push(summary)
    }
  }

  // 4. preference_shifts: strictly derived from >=2 facts showing preference/habit/superseded replacement (never observed mood!)
  const prefReplacements = allFacts
    .filter((f) => f.status === "superseded" && f.replaced_by && ["preference", "habit", "decision", "fact"].includes(f.kind))
    .slice(0, 4)
  if (prefReplacements.length >= 1) {
    const pairs = []
    const srcIds = []
    for (const oldF of prefReplacements) {
      const newF = activeFacts.find((x) => x.id === oldF.replaced_by)
      if (!newF) continue
      if (bigramSimilarity(oldF.text, newF.text) >= 0.85) continue
      pairs.push(`由「${oldF.text.slice(0, 32)}」更新为「${newF.text.slice(0, 36)}」`)
      srcIds.push(oldF.id, newF.id)
    }
    const derived = assertValidSourceIds(store, srcIds)
    if (pairs.length >= 1 && derived.length >= 2) {
      const summary = `跨轮偏好/状态迁移线索：${pairs.join("；")}（基于明确的先后记录对照，不作长期性格归因）。`
      candidates.push({
        slot: "preference_shifts",
        reflection_type: "preference_shift",
        title: `${wk} 偏好与状态变化归纳`,
        summary,
        derived_from: derived,
        source_sessions: [],
        sensitivity: "normal",
        confidence: 0.72,
      })
      promptDigest.preference_shifts.push(summary)
    }
  }

  // 5. invalidated_memories: retracted facts / retracted affects / explicit corrections in window
  if (invalidatedFacts.length + retractedAffects.length >= 1) {
    const invItems = [
      ...invalidatedFacts.slice(0, 3).map((f) => `[${f.status}] ${f.text.slice(0, 42)}`),
      ...retractedAffects.slice(0, 2).map((a) => `[情绪已撤销] ${a.emotion}`),
    ]
    const derived = assertValidSourceIds(store, [...invalidatedFacts.slice(0, 3).map((f) => f.id), ...retractedAffects.slice(0, 2).map((a) => a.id)])
    if (derived.length >= 1) {
      const summary = `近期已失效/更正/被替代的记忆：${invItems.join("；")}，后续上下文将停止将其当作当前有效事实。`
      candidates.push({
        slot: "invalidated_memories",
        reflection_type: "weekly",
        title: `${wk} 已更正与失效记忆记录`,
        summary,
        derived_from: derived,
        source_sessions: [],
        sensitivity: "normal",
        confidence: 0.82,
      })
      promptDigest.invalidated_memories.push(summary)
    }
  }

  // 6. contradiction_prompts: unresolved same-slot conflicts surfaced as neutral clarification prompts
  const conflictCheck = resolveConflictCandidates(store, { at, dryRun: true })
  if (conflictCheck.unresolvedConflicts.length > 0) {
    const topC = conflictCheck.unresolvedConflicts[0]
    const [f1, f2] = topC.facts
    const derived = assertValidSourceIds(store, [f1.id, f2.id])
    if (derived.length >= 2) {
      const summary = `发现同一主题（${topC.slot}）存在两条并存陈述：「${f1.text.slice(0, 40)}」与「${f2.text.slice(0, 40)}」，建议后续在合适语境轻声确认以哪条为准。`
      candidates.push({
        slot: "contradiction_prompts",
        reflection_type: "contradiction_prompt",
        title: `${wk} 待确认记忆冲突（${topC.slot}）`,
        summary,
        derived_from: derived,
        source_sessions: [...(store.evidenceSessions?.(f1.id) ?? []), ...(store.evidenceSessions?.(f2.id) ?? [])],
        sensitivity: "normal",
        confidence: 0.7,
      })
      promptDigest.contradiction_prompts.push(summary)
    }
  }

  // 7. followup_hints: ONLY non-sensitive, non-muted, active/stale threads (never observed-only mood triggers!)
  const safeFollowupThreads = threads.filter(
    (t) =>
      (t.status === "open" || t.status === "in_progress" || t.status === "stale") &&
      t.followup_preference !== "muted" &&
      t.followup_preference !== "paused" &&
      (!t.followup_cooldown_until || t.followup_cooldown_until <= at) &&
      specialAllowed(t.topic, []) &&
      specialAllowed(t.current_state, []),
  )
  if (safeFollowupThreads.length >= 1) {
    const bestT = safeFollowupThreads[0]
    const derived = assertValidSourceIds(store, [bestT.thread_id])
    if (derived.length >= 1) {
      const uq = Array.isArray(bestT.unresolved_questions) ? bestT.unresolved_questions.join("、") : (bestT.unresolved_questions ?? "")
      const summary = `可自然延续的轻量跟进候选：「${bestT.topic}」（当前：${bestT.current_state}${uq ? `；待定：${uq}` : ""}），仅在相关话题出现或用户主动续聊时轻量带出。`
      candidates.push({
        slot: "followup_hints",
        reflection_type: "followup_hint",
        title: `${wk} 适度跟进建议：${bestT.topic}`,
        summary,
        derived_from: derived,
        source_sessions: bestT.last_session_id ? [bestT.last_session_id] : [],
        sensitivity: "normal",
        confidence: 0.72,
      })
      promptDigest.followup_hints.push(summary)
    }
  }

  // Optional LLM enrichment when explicitly requested offline via `ask`
  if (typeof ask === "function" && candidates.length > 0 && recentFacts.length + activeOrRecentThreads.length >= 2) {
    try {
      const llmAns = await ask({
        purpose: "weekly_reflection",
        system:
          "You write concise, grounded weekly reflection notes for a companion memory system. Never diagnose clinically or invent facts, dates, or permanent personality traits. Output JSON: {\"notes\": [{\"slot\": \"weekly_events|thread_progress|preference_shifts\", \"summary\": \"...\"}]}",
        user: JSON.stringify({
          weekKey: wk,
          drafts: candidates.map((c) => ({ slot: c.slot, title: c.title, summary: c.summary, derived_from: c.derived_from })),
        }),
        maxTokens: 500,
      })
      if (Array.isArray(llmAns?.notes)) {
        for (const n of llmAns.notes) {
          const target = candidates.find((c) => c.slot === n?.slot)
          if (target && typeof n?.summary === "string" && n.summary.trim().length >= 12 && !hasClinicalOrPermanentLabel(n.summary)) {
            target.summary = n.summary.trim().slice(0, 260)
          }
        }
      }
    } catch {
      // Fall back silently to deterministic grounded candidates; offline weekly job never crashes on model errors
    }
  }

  let createdCount = 0
  let duplicateSkipped = 0
  let clinicalBlocked = 0
  const saved = []

  for (const cand of candidates) {
    if (hasClinicalOrPermanentLabel(cand.title) || hasClinicalOrPermanentLabel(cand.summary)) {
      clinicalBlocked++
      continue
    }
    // Single-fact restatement guard: block candidates >= 0.7 similar to any single active fact
    const tooCloseToSingleFact = activeFacts.some((f) => bigramSimilarity(f.text, cand.summary) >= 0.7)
    if (tooCloseToSingleFact) {
      duplicateSkipped++
      continue
    }
    const res = store.addReflection(
      {
        reflection_type: cand.reflection_type,
        week_key: wk,
        title: cand.title,
        summary: cand.summary,
        derived_from: cand.derived_from,
        source_sessions: cand.source_sessions,
        scope: "global",
        sensitivity: cand.sensitivity,
        confidence: cand.confidence,
        valid_from: windowStart,
        generated_at: at,
        dedup_seed: `${wk}:${cand.slot}:${sourceFingerprint}`,
      },
      "weekly_reflection",
    )
    if (res.inserted) {
      createdCount++
      saved.push(res.row)
    } else {
      duplicateSkipped++
      if (res.row) saved.push(res.row)
    }
  }

  if (invalidatedPrior > 0 && createdCount > 0) updatedCount = Math.min(invalidatedPrior, createdCount)

  store.set(hashKey, sourceFingerprint)
  store.set("weekly_reflection_last", String(at))
  store.set(
    `m3.reflection_report.${wk}`,
    JSON.stringify({
      at,
      weekKey: wk,
      sourceFingerprint,
      prompts: promptDigest,
      created_count: createdCount,
      updated_count: updatedCount,
      invalidated_count: invalidatedPrior,
    }),
  )

  return {
    skipped: false,
    cached: false,
    weekKey: wk,
    created_count: createdCount,
    updated_count: updatedCount,
    invalidated_count: invalidatedPrior,
    duplicate_skipped: duplicateSkipped,
    clinical_blocked: clinicalBlocked,
    reflection_latency_ms: Date.now() - started,
    prompts: promptDigest,
    reflections: saved,
  }
}

/**
 * Inspect exact provenance chain (Level 1 + Level 2) behind any Level 3 reflection row.
 */
export function explainReflection(store, reflectionID) {
  const row = store.db.query("SELECT * FROM reflections WHERE id = ?").get(reflectionID)
  if (!row) return null
  const links = store.db.query("SELECT * FROM reflection_sources WHERE reflection_id = ?").all(reflectionID)
  let derivedIds = []
  try {
    derivedIds = JSON.parse(row.derived_from || "[]")
  } catch {}
  const sources = []
  for (const sid of derivedIds) {
    const fact = store.fact(sid)
    if (fact) {
      sources.push({ type: "fact", id: sid, status: fact.status, provenance: fact.provenance, summary: summarizeSourceQuotes(fact) })
      continue
    }
    const aff = store.db.query("SELECT id, emotion, valence, evidence_type, status, cause, evidence_quote FROM affect WHERE id = ?").get(sid)
    if (aff) {
      sources.push({ type: "affect", id: sid, status: aff.status, evidence_type: aff.evidence_type, summary: aff.evidence_quote || aff.cause || aff.emotion })
      continue
    }
    const th = store.thread(sid)
    if (th) {
      sources.push({ type: "thread", id: sid, status: th.status, topic: th.topic, summary: th.current_state })
      continue
    }
    const ep = store.db.query("SELECT session_id, title, digest FROM episodes WHERE session_id = ?").get(sid)
    if (ep) {
      sources.push({ type: "episode", id: sid, summary: ep.title || ep.digest })
    }
  }
  return {
    reflection: {
      ...row,
      certainty: "derived",
      derived_from: derivedIds,
    },
    links,
    sources,
  }
}
