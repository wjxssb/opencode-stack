/**
 * Companion Memory 2.6 — M3 Contextual Follow-up Policy Engine (M3-D)
 *
 * Policies:
 * - "off": disable all proactive/contextual follow-up hints
 * - "contextual" (DEFAULT): follow up ONLY on relevant open/stale threads matching user turn or explicit thread intent
 * - "proactive": allow 1 gentle non-sensitive non-muted open-thread opener when no rejection/cooldown applies
 *
 * Strict Safety & Anti-Spam Hard Gates:
 * - Engineering agents NEVER receive companion follow-ups.
 * - Completed / cancelled / superseded threads NEVER trigger follow-ups.
 * - User-muted / paused / rejected topics NEVER trigger follow-ups.
 * - Sensitive (`special`) or `observed`-only mood inferences NEVER trigger unsolicited follow-ups.
 * - Per-thread cooldown (>= 3 days) and per-session frequency cap + non-consecutive enforcement.
 * - Never fabricates shared history, unrecorded intimacy, or ungrounded completion.
 */
import { aliasKey } from "./store.mjs"
import { readerFor } from "./access.mjs"
import { isChatAgent, isPureAck, formatDateWithPrecision } from "./companion.mjs"
import { DEFAULT_TZ } from "./temporal.mjs"
import { words } from "./segment.mjs"

const DAY_MS = 86_400_000

export const FOLLOWUP_POLICIES = ["off", "contextual", "proactive"]
export const DEFAULT_FOLLOWUP_POLICY = "contextual"

const ENGINEERING_TOPIC_RE =
  /(?:代码|报错|bug|debug|compile|build|git|commit|branch|test|tests|bun|npm|pnpm|python|typescript|ts|js|sql|sqlite|schema|api|server|systemd|service|docker|gpu|vram|kernel|plugin|mcp|opencode|终端|日志|脚本|重构|编译|部署|测试|算法|排序|函数)/i

const USER_REJECTION_RE =
  /(?:别再?提了?|不要再?提|不想聊(?:这个|了)|换个话题|别问了?|先别聊|不聊这个|算了(?:吧)?|不买了|不选了|放弃(?:了|吧)|别管这个|stop asking|don't bring up|change the subject|drop it|never mind)/i

const USER_CONTINUATION_RE =
  /(?:后来|进展|怎么样了|后来呢|那个呢|之前说的|继续聊|帮我跟进|接着说|what about|how did .* go|any update)/i

const ZH_STOP = new Set([
  "的", "了", "呢", "吗", "着", "是", "在", "我", "你", "他", "她", "它", "这", "那", "也", "都", "很", "好", "吧",
  "周末", "今天", "昨天", "明天", "最近", "现在", "之前", "以后", "刚才", "早上", "上午", "中午", "下午", "晚上",
  "比较", "事情", "东西", "一下", "一点", "哪个", "哪些", "什么", "怎样", "怎么", "如何", "还是", "可以", "应该",
  "觉得", "可能", "需要", "想要", "准备", "时候", "地方",
])

function cleanTokens(text) {
  return words(String(text ?? "")).filter((w) => (/[\u3400-\u9fff]/.test(w) ? !ZH_STOP.has(w) : w.length >= 2))
}

export function normalizeFollowupPolicy(policy, store = null) {
  const raw = String(policy ?? store?.get?.("companion.followup_policy") ?? DEFAULT_FOLLOWUP_POLICY)
    .trim()
    .toLowerCase()
  return FOLLOWUP_POLICIES.includes(raw) ? raw : DEFAULT_FOLLOWUP_POLICY
}

export function isTopicRejectionText(text) {
  return USER_REJECTION_RE.test(String(text ?? "").trim())
}

/**
 * If the user rejects or avoids a previously followed-up / active topic, mute that thread cleanly.
 */
export function handleUserTopicRejection(store, { query, recentTurns = [], sessionID = null, at = Date.now() } = {}) {
  if (!isTopicRejectionText(query) || !store.has?.("threads")) return { rejected: false, mutedThreadIds: [] }
  const openThreads = store.threads({ statuses: ["open", "in_progress", "stale"], asOfMs: at, limit: 40 })
  if (!openThreads.length) return { rejected: true, mutedThreadIds: [] }

  const contextCorpus = [
    query,
    ...recentTurns.slice(-3).map((t) => String(t?.text ?? "")),
  ].join(" ")
  const ctxTokens = new Set(cleanTokens(contextCorpus))
  const recentLogs = sessionID ? store.recentFollowups({ sessionID, sinceMs: at - DAY_MS, limit: 10 }) : []
  const recentThreadIds = new Set(recentLogs.map((l) => l.thread_id))

  const muted = []
  for (const th of openThreads) {
    const tid = th.thread_id
    const thTokens = cleanTokens(`${th.topic ?? ""} ${th.entity_name ?? ""} ${th.current_state ?? ""}`)
    const lexHit = thTokens.some((w) => ctxTokens.has(w))
    if (recentThreadIds.has(tid) || lexHit) {
      store.setThreadFollowup(tid, {
        preference: "muted",
        reason: "user_rejected_topic",
        actor: "followup_policy",
      })
      muted.push(tid)
    }
  }
  return { rejected: true, mutedThreadIds: muted }
}

/**
 * Compute follow-up score and candidate list enforcing strict hard gates.
 */
export function scoreFollowupCandidates(
  store,
  {
    query = "",
    recentTurns = [],
    intents = [],
    agent = null,
    policy = null,
    allowSpecial = [],
    asOfMs = null,
    tz = DEFAULT_TZ(),
    sessionID = null,
    cooldownDays = 3,
    maxPerSession = 1,
    maxCandidates = 1,
    reader = null,
  } = {},
) {
  const nowMs = Number.isFinite(asOfMs) ? asOfMs : Date.now()
  const effectivePolicy = normalizeFollowupPolicy(policy, store)

  if (!isChatAgent(agent)) {
    return { policy: effectivePolicy, candidates: [], skippedReason: "engineering_agent" }
  }
  if (effectivePolicy === "off") {
    return { policy: effectivePolicy, candidates: [], skippedReason: "policy_off" }
  }
  if (!store.has?.("threads")) {
    return { policy: effectivePolicy, candidates: [], skippedReason: "no_threads_table" }
  }

  const q = String(query ?? "").trim()
  if (!q) return { policy: effectivePolicy, candidates: [], skippedReason: "empty_query" }
  if (isTopicRejectionText(q)) {
    const rej = handleUserTopicRejection(store, { query: q, recentTurns, sessionID, at: nowMs })
    return { policy: effectivePolicy, candidates: [], skippedReason: "user_rejected", mutedThreadIds: rej.mutedThreadIds }
  }
  if (ENGINEERING_TOPIC_RE.test(q) && !intents.includes("thread")) {
    return { policy: effectivePolicy, candidates: [], skippedReason: "engineering_topic" }
  }

  const qTokens = new Set(cleanTokens(q))
  const qNorm = aliasKey(q)

  // Per-session frequency cap + consecutive-turn anti-spam
  const userExplicitAsk = USER_CONTINUATION_RE.test(q) || intents.includes("thread")
  const hasSpecificTopicQuery = qTokens.size >= 2 && !isPureAck(q) && !intents.includes("recent") && !intents.includes("uncertain")
  if (sessionID && !userExplicitAsk) {
    const sessionImps = store.recentFollowups({ sessionID, sinceMs: nowMs - 2 * DAY_MS, limit: 10 })
    if (sessionImps.length >= maxPerSession) {
      return { policy: effectivePolicy, candidates: [], skippedReason: "session_frequency_cap" }
    }
  }

  // (read whole: each thread is admitted by the reader below, and one it may not see uses up no place among the sixty)
  let considered = 0
  const allThreads = store.threads({
    statuses: ["open", "in_progress", "stale"],
    asOfMs: nowMs,
    nowMs,
    limit: 1_000_000,
  })
  if (!allThreads.length) {
    return { policy: effectivePolicy, candidates: [], skippedReason: "no_open_threads" }
  }

  // The request's reader (access.mjs) admits a thread, its latest event and its feelings before any is a candidate: one the
  // reader may not see never takes the single place (maxCandidates).
  reader = readerFor(store, { reader, agent, allowSpecial, asOfMs })
  allowSpecial = reader.allowSpecial
  const blocked = []
  const candidates = []
  const topicMatchQuick = (tokensList, nameStr) => {
    const tNormLocal = aliasKey(nameStr)
    if (tNormLocal.length >= 2 && (qNorm.includes(tNormLocal) || tNormLocal.includes(qNorm))) return true
    return tokensList.some((w) => qTokens.has(w))
  }

  for (const th of allThreads) {
    const tid = th.thread_id
    const tName = th.topic ?? ""
    const uqList = Array.isArray(th.unresolved_questions) ? th.unresolved_questions : th.unresolved_questions ? [th.unresolved_questions] : []
    const uqStr = uqList.join("；")
    const tTokens = cleanTokens(`${tName} ${th.entity_name ?? ""} ${th.current_state ?? ""} ${uqStr}`)

    // Hard Gate 0: the reader may see the thread at all (its project, its conversations, the sections open now)
    if (!reader.thread(tid)) {
      blocked.push({ id: tid, reason: "not_visible" })
      continue
    }
    if (++considered > 60) break
    // Hard Gate 1: status must be live — open / in_progress / stale (never completed, cancelled, superseded, paused, or unknown
    // with a contradiction pending)
    if (!["open", "in_progress", "stale"].includes(th.status)) {
      blocked.push({ id: tid, reason: `status_${th.status}` })
      continue
    }
    // Hard Gate 2: user mute/pause
    if (th.followup_preference === "muted" || th.followup_preference === "paused") {
      blocked.push({ id: tid, reason: `preference_${th.followup_preference}` })
      continue
    }
    // Hard Gate 3: per-thread cooldown (only bypassed when user explicitly asks about THIS same thread!)
    if (th.followup_cooldown_until && th.followup_cooldown_until > nowMs && !(userExplicitAsk && topicMatchQuick(tTokens, tName))) {
      blocked.push({ id: tid, reason: "cooldown_active" })
      continue
    }
    // Check recent cross-session impression cooldown even if column not set yet
    const recentThreadImps = store.recentFollowups({
      threadID: tid,
      sinceMs: nowMs - cooldownDays * DAY_MS,
      limit: 5,
    })
    if (recentThreadImps.length > 0 && !(userExplicitAsk && topicMatchQuick(tTokens, tName))) {
      blocked.push({ id: tid, reason: "recent_impression_cooldown" })
      continue
    }

    const events = store.threadEvents(tid, { asOfMs: nowMs, includeSuperseded: false })
    if (!events.length) {
      blocked.push({ id: tid, reason: "no_thread_events" })
      continue
    }
    const head = events.at(-1)
    const threadText = `${tName} ${th.entity_name ?? ""} ${th.current_state ?? ""} ${uqStr} ${head.evidence_quote ?? ""}`

    // Hard Gate 4: sensitive health/special info NEVER used as unsolicited opener
    if (!reader.open(threadText)) {
      blocked.push({ id: tid, reason: "sensitive_blocked" })
      continue
    }
    if (!reader.event(head)) {
      blocked.push({ id: tid, reason: "not_visible" })
      continue
    }

    // Hard Gate 5: observed-only mood NEVER triggers an unsolicited opener without user topic match
    const linkedAffects = store.threadAffects(tid, { asOfMs: nowMs, includeSensitivity: allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"] }).filter((a) => reader.affect(a))
    const hasOnlyObservedMood =
      linkedAffects.length > 0 &&
      linkedAffects.every((a) => a.evidence_type === "observed") &&
      uqList.length === 0
    const hasMoodSignal = linkedAffects.length > 0
    const hasNegativeMood = linkedAffects.some((a) => a.valence === "negative" || Number(a.valence) < 0)
    if (effectivePolicy === "proactive" && hasOnlyObservedMood && hasNegativeMood) {
      blocked.push({ id: tid, reason: "observed_negative_mood_no_unsolicited" })
      continue
    }

    // Scoring features
    const tNorm = aliasKey(tName)
    const exactTopicMatch = tNorm.length >= 2 && (qNorm.includes(tNorm) || tNorm.includes(qNorm)) ? 1 : 0
    const overlapHits = tTokens.filter((w) => qTokens.has(w)).length
    const lexicalRel = qTokens.size ? Math.min(1, overlapHits / Math.min(3, qTokens.size)) : 0
    const topicRel = Math.max(exactTopicMatch, lexicalRel)

    // Policy gate: contextual strictly requires topical tie to THIS thread (`topicRel >= 0.28`) or recent-turn match;
    // proactive never hijacks unrelated concrete questions unless opt_in or greeting/recent/uncertain opener.
    const recentCorpus = recentTurns.slice(-2).map((t) => String(t?.text ?? "")).join(" ")
    const recentTokens = new Set(cleanTokens(recentCorpus))
    const recentTopicHit = tTokens.some((w) => recentTokens.has(w))
    if (effectivePolicy === "contextual") {
      if (isPureAck(q) && !intents.includes("thread")) {
        blocked.push({ id: tid, reason: "pure_ack_contextual_skip" })
        continue
      }
      if (topicRel < 0.28 && !(userExplicitAsk && recentTopicHit)) {
        blocked.push({ id: tid, reason: "contextual_low_topic_relevance" })
        continue
      }
    } else if (effectivePolicy === "proactive") {
      if (isPureAck(q) && linkedAffects.some((a) => a.evidence_type === "observed")) {
        blocked.push({ id: tid, reason: "observed_mood_skip_ack" })
        continue
      }
      // Do not hijack unrelated concrete factual/preference queries with off-topic proactive popups
      if (topicRel < 0.28 && hasSpecificTopicQuery && th.followup_preference !== "opt_in") {
        blocked.push({ id: tid, reason: "proactive_unrelated_specific_query" })
        continue
      }
      // In proactive mode, only surface concrete non-sensitive topics from last 21 days (or opt_in)
      const ageDays = Math.max(0, (nowMs - (th.last_event_at ?? nowMs)) / DAY_MS)
      if (ageDays > 21 && th.followup_preference !== "opt_in") {
        blocked.push({ id: tid, reason: "proactive_too_old" })
        continue
      }
    }

    const ageDays = Math.max(0, (nowMs - (th.last_event_at ?? nowMs)) / DAY_MS)
    const recency = Math.exp((-ageDays * Math.LN2) / 14)
    const importance = uqList.length ? 0.85 : th.status === "open" || th.status === "in_progress" ? 0.68 : 0.45
    const unresolvedBonus = uqList.length ? 0.14 : 0
    const optInBonus = th.followup_preference === "opt_in" ? 0.15 : 0
    const observedPenalty = hasOnlyObservedMood ? 0.25 : 0

    const score =
      0.42 * topicRel +
      0.22 * importance +
      0.16 * recency +
      unresolvedBonus +
      optInBonus +
      (hasMoodSignal && linkedAffects.some((a) => a.evidence_type === "explicit") ? 0.06 : 0) -
      observedPenalty

    const minThreshold = effectivePolicy === "contextual" ? 0.28 : 0.42
    if (score < minThreshold) {
      blocked.push({ id: tid, reason: "below_score_threshold" })
      continue
    }

    const dateLabel = formatDateWithPrecision(
      { occurred_at: th.last_event_at, occurred: head.occurred, date_precision: head.date_precision },
      tz,
    )
    const reasonTag = topicRel >= 0.28 ? "topic_relevant" : uqList.length ? "unresolved_question" : "proactive_open_thread"
    const moodNote = linkedAffects.some((a) => a.evidence_type === "explicit")
      ? `（关联明确情绪：${linkedAffects.find((a) => a.evidence_type === "explicit").emotion}）`
      : ""

    candidates.push({
      id: `fu:${tid}`,
      thread_id: tid,
      kind: "followup_hint",
      topic_name: tName,
      status: th.status,
      score: Number(score.toFixed(4)),
      topicRelevance: Number(topicRel.toFixed(3)),
      triggerReason: reasonTag,
      dateLabel,
      session_id: head.session_id ?? th.last_session_id,
      quote: head.evidence_quote,
      text:
        `[适度跟进线索·${effectivePolicy} | thread:${tid} | ${dateLabel ?? "近期"}] ` +
        `「${tName}」（当前状态=${th.current_state}${uqStr ? `；待定问题=${uqStr}` : ""}）` +
        `${moodNote}，依据会话 ${head.session_id ?? th.last_session_id ?? "未知"} 原话「${String(head.evidence_quote ?? "").slice(0, 70)}」。` +
        `仅可自然轻问近况，禁止假设已完成或编造未提及细节。`,
    })
  }

  candidates.sort((a, b) => b.score - a.score)
  return {
    policy: effectivePolicy,
    candidates: candidates.slice(0, maxCandidates),
    blocked,
    skippedReason: candidates.length ? null : (blocked[0]?.reason ?? "no_eligible_candidate"),
  }
}

export function recordFollowupDelivery(store, candidate, { sessionID, policy, at = Date.now(), cooldownDays = 3 } = {}) {
  if (!candidate?.thread_id || !sessionID) return null
  return store.recordFollowupImpression({
    thread_id: candidate.thread_id,
    session_id: sessionID,
    policy: policy ?? DEFAULT_FOLLOWUP_POLICY,
    score: candidate.score ?? 0,
    trigger_reason: candidate.triggerReason ?? "contextual",
    cooldownDays,
    at,
  })
}
