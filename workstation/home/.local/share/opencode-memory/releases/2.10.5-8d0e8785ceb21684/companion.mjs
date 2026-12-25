// M2 Companion Retrieval & Rolling Recent Summary layer.
// Pure/lightweight orchestration over existing SQLite Store, M1 temporal/location gates, and CPU/HTTP RAG.
// Strict guarantees:
// - Agent-aware isolation (engineering vs chat): engineering never gets companion affect/threads/short-turn expansion;
//   chat excludes irrelevant engineering/repo:* noise unless explicitly engineering-relevant.
// - No fabricated completion on open threads; old superseded states are strictly separated from current state.
// - Explicit vs observed affect separation: observed affect ALWAYS tagged as uncertain observation, never stated fact.
// - Privacy/sensitivity gating before retrieval AND before context injection, plus redacted audit trace.

import { aliasKey } from "./store.mjs"
import { resolveTemporal, partsInTimezone, DEFAULT_TZ, windowRelation } from "./temporal.mjs"
import { words } from "./segment.mjs"
import { isChatAgent, readerFor, changeStamp } from "./access.mjs"

// A list read whole from the store, so that the reader admits its rows before the list is cut (a LIMIT in the store's query
// let rows the reader may not see use up the places).
const EVERY = 1_000_000

const DAY_MS = 86_400_000

export const DEFAULT_RANK_WEIGHTS = {
  semantic: 0.48,
  temporalMatch: 0.18,
  stateValidity: 0.12,
  sourceCredibility: 0.08,
  explicitOverObserved: 0.08,
  importanceUtility: 0.04,
  recencyContinuity: 0.02,
}

export const CHAT_BUDGET = {
  recentSummaryChars: 540,
  autoChars: 1400,
  autoMaxItems: 3,
  singleItemMaxChars: 480,
  searchItemChars: 480,
}

export const ENG_BUDGET = {
  autoChars: 1100,
  autoMaxItems: 3,
  singleItemMaxChars: 600,
}

const PURE_ACK = /^(?:(?:嗯+|哦+|啊+|好(?:的|吧|啊|了)?|行(?:吧|的|了)?|可以(?:的|了)?|对(?:的|啊)?|是的?|没错|收到|谢谢(?:你|啦)?|ok(?:ay)?|yes|yep|sure|no|thanks?|ty|got it|cool|nice|haha+|哈哈+)[，,、\s]*)+[。.!！?？～~\s]*$/i
const COREF_SHORT = /(?:那个呢|这个呢|后来(?:呢|怎么样|怎样)|怎么样了|进展(?:如何|怎样)|结果呢|然后呢|为什么(?:啊|呢)?|上次(?:那个|的事|聊的)|之前(?:那个|说的)|那家店|那只猫|什么时候|有多久|怎么说|what about|how did it go|why|that one|later)/i
const ENGINEERING_CUE = /(?:代码|报错|bug|debug|compile|build|git|commit|branch|test|tests|bun|npm|pnpm|python|typescript|ts|js|sql|sqlite|schema|api|server|systemd|service|docker|gpu|vram|kernel|plugin|mcp|opencode|终端|日志|脚本|重构|编译|部署|测试)/i
const ZH_STOP = new Set([
  "的", "了", "呢", "吗", "着", "是", "在", "我", "你", "他", "她", "它", "这", "那", "之", "啊", "哦", "嗯", "也", "都", "把", "被", "给", "很", "好", "吧", "到", "和", "与", "为", "什", "么", "不", "没", "太", "真",
  "周末", "今天", "昨天", "明天", "最近", "现在", "之前", "以后", "早上", "上午", "中午", "下午", "晚上", "比较", "一下", "一点", "可以", "应该", "觉得", "可能", "需要", "想要", "准备", "什么", "怎么", "怎样",
])
const meaningfulWords = (text) => words(text).filter((w) => (/[\u3400-\u9fff]/.test(w) ? !ZH_STOP.has(w) : w.length >= 2))
const EXACT_ADDR_REQ = /(?:具体地址|详细地址|门牌号|街牌|几号楼|几室|收货地址|寄到哪|快递地址|exact address|street address|apartment|apt)/i

const INTENT_RULES = [
  ["emotion", /(?:心情|情绪|开心|高兴|难过|伤心|不开心|沮丧|烦|恼火|生气|愤怒|焦虑|压力|紧张|崩溃|疲惫|累|失望|期待|满意|兴奋|不满|不满意|吐槽|嫌弃?|骂|发火|挑刺|不爽|不舒服|无语|很烂|难受|feeling|mood|happy|sad|upset|angry|frustrated|anxious|stressed|annoyed|unhappy|complain)/i],
  ["thread", /(?:进展|怎么样了|后来|买到没|买了没|换好|办好|搞定|好了吗|好了没|接回家|养了没|下单|选配|挑的|挑得|状态|还在|办了吗|办好没|搞定没|进度|later|progress|status|did i buy|how is .* going)/i],
  ["temporal", /(?:昨天|前天|大前天|今天|上周|上星期|上礼拜|这周|本周|下周|上个月|这个月|下个月|去年|今年|几号|哪天|何时|什么时候|\d{4}[-年/.]\d{1,2}|\d{1,2}月\d{1,2}[号日]?|\d{1,2}月(?:上|中|下|初|底)|\d+天前|[一二两三四五六七八九十\d]+周多?前|yesterday|last week|last friday|last month|when did|what date)/i],
  ["recent", /(?:最近|近况|这几天|这周|近期|刚刚|这段时间|lately|recently|this week|these days)/i],
  ["cross_session", /(?:上次|之前|以前|曾经|原来|最早|历史|一直|之前聊过|上回|先后|一路|做过哪些|有哪些经历|总结一下|last time|previously|earlier|before|used to|timeline|chronolog)/i],
  ["factual", /(?:住在哪里|住在|城市|学校|大学|专业|工作|公司|名字|叫什么|用什么|手机|电脑|显卡|显示器|键盘|游戏|小说|喜欢|偏好|讨厌|规则|规矩|要求|习惯|养什么|宠物|谁是|where do i live|what phone|what game|prefer|favorite|who is)/i],
]

const DEVICE_ALIASES = [
  [/(?:智能手表|手表)/, "watch"],
  [/(?:笔记本电脑|笔记本)/, "laptop"],
  [/(?:显卡|独立显卡)/, "gpu"],
  [/(?:台式机|主机)/, "desktop"],
]

/** Append generic cross-lingual category anchors (zero entity-specific hardcoding) for lexical FTS widening. */
export function expandCompanionTerms(query) {
  const q = String(query ?? "").trim()
  const extra = []
  for (const [re, term] of DEVICE_ALIASES) {
    if (re.test(q) && !q.toLowerCase().includes(term)) extra.push(term)
  }
  return extra.length ? `${q} ${extra.join(" ")}` : q
}

/** Extract explicitly excluded topics from phrasing like "除了 X 和 Y 之外". */
export function extractQueryExclusions(query) {
  const q = String(query ?? "")
  const out = new Set()
  const m = /除了([^。？！?!]{1,40}?)(?:之外|以外)/.exec(q)
  if (m) {
    for (const w of meaningfulWords(m[1])) {
      if (w.length >= 2) out.add(w.toLowerCase())
    }
  }
  return out
}

// Who the Chat agent is belongs to the read boundary (access.mjs); kept under this name for its many callers.
export { isChatAgent }

export function isPureAck(text) {
  return PURE_ACK.test(String(text ?? "").trim())
}

/** Separate a request to recall recent personal history from a casual mention of a recent time. */
export function asksRecentOverview(query) {
  return /(?:我的近况|回顾.{0,12}(?:最近|这周|这几天)|总结.{0,12}(?:最近|这周|这几天)|我(?:最近|这几天|这周)(?:都)?(?:过得怎么样|怎么样|在忙什么|做了什么|有哪些事)|what have i been up to|summarize my recent)/i.test(String(query ?? ""))
}

/** Multi-label query intent router. Returns { intents: string[], isUncertain: boolean, mentionsEngineering: boolean }. */
export function classifyIntent(query, { recentTurns = [], agent = null } = {}) {
  const q = String(query ?? "").trim()
  const intents = []
  for (const [label, re] of INTENT_RULES) {
    if (re.test(q)) intents.push(label)
  }
  const hasCoref = COREF_SHORT.test(q) || (/^(?:那|这|它|他|她|后来|为啥|为什么)/.test(q) && q.length <= 16)
  if (hasCoref && !intents.includes("cross_session") && !intents.includes("thread")) {
    intents.push("thread", "cross_session")
  }
  const contentWords = words(q).filter((w) => w.length >= 2)
  const hasRecentContext = Array.isArray(recentTurns) && recentTurns.some((t) => String(t?.text ?? "").trim().length >= 2)
  if (!intents.length) {
    if (contentWords.length >= 2) intents.push("factual")
    else intents.push("uncertain")
  } else if (q.length < 4 && !hasRecentContext && !intents.includes("recent")) {
    intents.push("uncertain")
  }
  const mentionsEngineering = ENGINEERING_CUE.test([q, ...recentTurns.slice(-2).map((t) => t?.text ?? "")].join(" "))
  return {
    intents: [...new Set(intents)],
    isUncertain: intents.includes("uncertain") && !hasRecentContext,
    mentionsEngineering,
    isChat: isChatAgent(agent),
  }
}

/**
 * Short-turn coreference completion (last 3 turns max).
 * - Never promotes assistant guesses into facts: extracts ONLY salient nouns/anchors from recent user turns
 *   (falling back to user-grounded keywords if latest user turn is an elliptical follow-up).
 */
export function expandShortTurnQuery(query, recentTurns = [], { agent = null } = {}) {
  const q = String(query ?? "").trim()
  if (!q) return { query: "", expanded: false, usedTurns: 0, anchors: [] }
  if (!isChatAgent(agent)) return { query: q, expanded: false, usedTurns: 0, anchors: [] }
  if (isPureAck(q)) return { query: q, expanded: false, pureAck: true, usedTurns: 0, anchors: [] }

  const needsContext = q.length < 18 || COREF_SHORT.test(q) || /^(?:那|这|它|他|她|后来|为啥|为什么)/.test(q)
  if (!needsContext || !recentTurns.length) return { query: q, expanded: false, usedTurns: 0, anchors: [] }

  // Strictly take up to 3 most recent turns before current query, prioritizing user words (never assistant speculations).
  const windowTurns = recentTurns.slice(-3)
  const userTurns = windowTurns.filter((t) => t?.role === "user" && !isPureAck(t.text))
  const anchorWords = []
  const seen = new Set(words(q))
  for (const t of [...userTurns].reverse()) {
    for (const w of meaningfulWords(t.text)) {
      if (seen.has(w)) continue
      seen.add(w)
      anchorWords.push(w)
      if (anchorWords.length >= 10) break
    }
    if (anchorWords.length >= 10) break
  }
  // If user turns gave no anchor (e.g. brand-new follow-up to assistant topic), take ONLY short noun/topic tokens, never speculation sentences
  if (!anchorWords.length) {
    const lastAsst = [...windowTurns].reverse().find((t) => t?.role === "assistant" && typeof t.topicHint === "string")
    if (lastAsst?.topicHint) anchorWords.push(lastAsst.topicHint.slice(0, 40))
  }
  if (!anchorWords.length) return { query: q, expanded: false, usedTurns: 0, anchors: [] }
  return {
    query: `${q} ${anchorWords.join(" ")}`.trim(),
    expanded: true,
    usedTurns: userTurns.length,
    anchors: anchorWords,
  }
}

/**
 * The time window a question asks about, anchored at `nowMs` + `tz` (M4 Temporal State Engine; temporal.mjs parses). Explicit
 * dates and ranges first, then natural/rolling relative windows, then sub-month parts ("11月底"), then a bare month. A bare
 * weekday that would be later this week ("周日我干了什么" asked on a Tuesday) means the past one unless the question is about a
 * plan. Vague words ("前阵子") give no window (vague: true). Every window is half-open: [event_start_at, end_exclusive).
 */
const ZH_MONTH_NUM = { 一: 1, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10, 十一: 11, 十二: 12 }
const FUTURE_CUE = /(?:打算|计划|准备|要去|会去|安排|想去|将要|明天|下周|下个|will|going to|plan|planning)/i
export function parseTemporalQuery(query, { nowMs = Date.now(), tz = DEFAULT_TZ() } = {}) {
  const q = String(query ?? "")
  const base = partsInTimezone(nowMs, tz)
  const inferYear = (month) => (month > base.month + 1 ? base.year - 1 : base.year)
  const r = resolveTemporal({ text: q, anchorMs: nowMs, tz })

  // 1. Explicit dates/ranges, single days, rolling windows and "last N days"
  if (r.resolved_from && (r.calendar === "explicit" || r.calendar === "rolling" || r.date_precision === "day" || /^last_\d+_days$/.test(r.resolved_from))) {
    // A bare weekday later this week, in a question about the past, is last week's.
    if (/^zh_weekday:this/.test(r.resolved_from) && !/(?:这|本)\s*(?:个)?\s*(?:周|星期|礼拜)/.test(q) && r.event_start_at > nowMs && !FUTURE_CUE.test(q)) {
      const p = partsInTimezone(r.event_start_at - 7 * DAY_MS + 12 * 3_600_000, r.event_tz)
      const b = resolveTemporal({ occurred: p.isoDate, anchorMs: nowMs, tz })
      return { ...b, resolved_from: r.resolved_from.replace("this", "last(bare)"), calendar: "natural" }
    }
    return r
  }

  // 2. Sub-month xun ("11月底", "十月下旬") beats vague "一周多前" / "上个月"
  const xun = /(\d{1,2}|十二|十一|十|[一二三四五六七八九])\s*月\s*(上|中|下|初|底)(?:旬)?/.exec(q)
  if (xun) {
    const m = /^\d+$/.test(xun[1]) ? Number(xun[1]) : ZH_MONTH_NUM[xun[1]]
    if (m >= 1 && m <= 12) {
      const y = inferYear(m)
      const part = xun[2]
      const startDay = part === "上" || part === "初" ? 1 : part === "中" ? 11 : 21
      const endDay = part === "上" || part === "初" ? 10 : part === "中" ? 20 : new Date(Date.UTC(y, m, 0)).getUTCDate()
      const startIso = `${y}-${String(m).padStart(2, "0")}-${String(startDay).padStart(2, "0")}`
      const endIso = `${y}-${String(m).padStart(2, "0")}-${String(endDay).padStart(2, "0")}`
      const s = resolveTemporal({ occurred: startIso, anchorMs: nowMs, tz })
      const e = resolveTemporal({ occurred: endIso, anchorMs: nowMs, tz })
      return {
        occurred: startIso,
        occurred_at: s.event_start_at,
        date_precision: "range",
        event_start_at: s.event_start_at,
        event_end_at: e.event_end_at,
        end_exclusive: e.event_end_at + 1,
        event_tz: s.event_tz,
        resolved_from: `zh_xun:${m}_${part}`,
        calendar: "natural",
        vague: false,
      }
    }
  }

  // 3. Relative week/month/year ranges ("上周", "上上周", "三个月前", "去年")
  if (r.resolved_from) return r

  // 4. Standalone month mention ("11月", "十月份")
  const standaloneMonth = /(\d{1,2}|十二|十一|十|[一二三四五六七八九])\s*月(?:份|里)?(?![\d号日初上中下底])/.exec(q)
  if (standaloneMonth && !/[一二两三四五六七八九十\d]\s*个\s*月/.test(q)) {
    const m = /^\d+$/.test(standaloneMonth[1]) ? Number(standaloneMonth[1]) : ZH_MONTH_NUM[standaloneMonth[1]]
    if (m >= 1 && m <= 12) {
      const y = inferYear(m)
      return resolveTemporal({ occurred: `${y}-${String(m).padStart(2, "0")}`, anchorMs: nowMs, tz })
    }
  }
  return r
}

/**
 * "养猫之前 / 搬家以后 / before I adopted the cat": a window anchored on an event the memory knows (a thread's topic or the thing
 * it is about), not on the calendar. Before: [anchor − 365 d, anchor); after: [anchor, now]. The anchor is when the thread
 * ended (completed) if it did, else when it began. Null when the phrase names nothing known ("之前说过" names nothing).
 */
const EVENT_ANCHOR_RE = /([㐀-鿿A-Za-z0-9]{2,14}?)(?:的)?(?:之前|以前|前夕)|([㐀-鿿A-Za-z0-9]{2,14}?)(?:之后|以后|后来)|\b(?:before|after)\s+(?:i\s+)?([a-z][a-z\s]{2,30})/gi
export function resolveEventAnchoredWindow(store, query, { nowMs = Date.now(), tz = DEFAULT_TZ(), access, reader = null } = {}) {
  // Only a thread the request's reader may see anchors a window; a caller without a reader that passes no `access` is not
  // filtered, as before (tests).
  const seen = reader || access ? readerFor(store, { reader, access }).thread : () => true
  if (!store?.has?.("threads")) return null
  const q = String(query ?? "")
  // (cut to 120 after the reader admitted them: threads it may not see use up no place)
  const every = store.threads({ statuses: ["open", "in_progress", "paused", "stale", "unknown", "completed", "cancelled", "superseded"], asOfMs: nowMs, nowMs, limit: reader || access ? EVERY : 120 })
  const threads = reader || access ? readerFor(store, { reader, access }).take(every, "thread", 120, (t) => t.thread_id) : every
  if (!threads.length) return null
  for (const m of q.matchAll(EVENT_ANCHOR_RE)) {
    const phrase = (m[1] ?? m[2] ?? m[3] ?? "").trim()
    const before = m[1] != null || /^before/i.test(m[0])
    if (phrase.length < 2 || /^(?:很久|好久|一直|很早|以前|之前|上次|那次|刚才|不久|很多年|几天|几年)$/.test(phrase)) continue
    const key = aliasKey(phrase)
    const hit = threads.find((t) => {
      if (!seen(t.thread_id)) return false
      const keys = [aliasKey(t.topic), t.entity_name ? aliasKey(t.entity_name) : null, store.topicKey ? store.topicKey(t.topic) : null].filter((k) => k && k.length >= 2)
      return keys.some((k) => key.includes(k) || (k.includes(key) && key.length >= 2))
    })
    if (!hit) continue
    const st = store.threadState?.(hit.thread_id, { validAt: nowMs, nowMs })
    const end = st?.chain?.find((c) => c.status === "completed")
    const anchor = end ? end.valid_from : (st?.first_at ?? hit.first_seen_at)
    if (!Number.isFinite(anchor)) continue
    const start = before ? anchor - 365 * DAY_MS : anchor
    const endExcl = before ? anchor : nowMs + 1
    return {
      occurred: null,
      occurred_at: start,
      date_precision: "range",
      event_start_at: start,
      event_end_at: endExcl - 1,
      end_exclusive: endExcl,
      event_tz: tz,
      resolved_from: `event_anchor:${before ? "before" : "after"}`,
      calendar: "event",
      vague: false,
      anchor: { thread_id: hit.thread_id, topic: hit.topic, at: anchor, by: end ? "completed" : "first_event" },
    }
  }
  return null
}

/**
 * How a question asks about time (M4 query routing over the same retrieval):
 *   state     — "那件事现在怎么样了": the current valid state of a thing
 *   as_of     — "当时 / 那时候 / 上周三的时候还…": the state at a past time
 *   timeline  — "昨天我做了什么 / 经过 / 时间线": everything in a window, in order
 *   temporal  — a window with nothing else asked
 *   hybrid    — a window and a topic
 *   semantic  — no time at all
 */
const STATE_CUE = /(?:现在|目前|如今|眼下|最新).{0,8}(?:怎么样|状态|进展|如何|还|呢|定了|决定)|后来(?:怎么样|怎样|呢|如何)|怎么样了|进展(?:如何|怎样)?|搞定了?没|好了没|决定了吗|(?:买|卖|签|交|办|约|订|做|完成|提交|定|找到|报名|修好|申请)(?:好|成|到|完|下|过)?了(?:吗|没(?:有)?)|how(?:'s| is) .* (?:now|going)|current(?:ly)?\s+(?:status|state)|any update/i
const AS_OF_CUE = /(?:当时|那时候?|那会儿?|截至|截止到?|彼时|的时候.{0,3}(?:还|是|在|有没有)|那天(?:还|是)|as of|at that time|back then|at the time)/i
const TIMELINE_CUE = /(?:做了什么|干了(?:什么|啥)|干嘛了|发生了什么|(?:都)?聊了(?:什么|啥|哪些)|聊过(?:什么|啥|哪些)|有什么事|忙(?:了)?什么|时间线|经过|来龙去脉|过程|演变|先后|一路|what did i (?:do|talk)|what happened|timeline|how did .* (?:evolve|go))/i
export function classifyTemporalMode(query, temporal, { intents = [] } = {}) {
  const q = String(query ?? "")
  const windowed = !!temporal?.resolved_from && !temporal.vague
  if (windowed && AS_OF_CUE.test(q)) return "as_of"
  // "上周那个手表现在怎么样了": the window says which thing, "现在" asks for its state now.
  if (/(?:现在|目前|如今|眼下|最新|now\b|currently)/i.test(q) && STATE_CUE.test(q)) return "state"
  if (TIMELINE_CUE.test(q)) return "timeline"
  if (STATE_CUE.test(q) && !windowed) return "state"
  if (windowed) {
    const topical = meaningfulWords(q.replace(/(?:昨天|前天|今天|上周|这周|本周|上个月|这个月|去年|今年|最近|过去|我|的|了|吗|呢|什么|哪些|有|在|是)/g, " ")).length >= 2
    return topical ? "hybrid" : "temporal"
  }
  if (AS_OF_CUE.test(q) && intents.includes("thread")) return "as_of"
  return "semantic"
}

/**
 * Everything the memory holds inside a window, in time order (M4 "昨天我做了什么"): facts that happened or began then, the
 * conversations of those days, thread events, and feelings (Chat only). Half-open window; superseded facts count (they did happen
 * then); nothing outside the window comes in by similarity. `allowFact` / `allowSession` are the caller's privacy predicates.
 */
export function timelineInWindow(store, temporal, { tz = DEFAULT_TZ(), chat = false, reader = null, allowSpecial = [], allowFact = () => true, allowSession = () => true, allowThread = () => true, asOfMs = null, limit = 14 } = {}) {
  if (!temporal?.resolved_from || temporal.event_start_at == null || temporal.vague) return null
  // Every row is the reader's to admit (access.mjs), each kind before its own limit; `allowFact`, `allowSession` and
  // `allowThread` only narrow further (a caller's relevance rules). A caller without a reader gets one from the parts it
  // passed (the sections open, the as-of time; chat: the user's own agent).
  reader = readerFor(store, { reader, agent: chat ? "chat" : null, allowSpecial, asOfMs })
  const ws = temporal.event_start_at
  const we = Math.min(temporal.end_exclusive ?? temporal.event_end_at + 1, Number.isFinite(asOfMs) ? asOfMs + 1 : Infinity)
  const rows = []
  const md = (ms) => {
    const p = partsInTimezone(ms, tz)
    return `${String(p.month).padStart(2, "0")}-${String(p.day).padStart(2, "0")} ${String(p.hour).padStart(2, "0")}:${String(p.minute).padStart(2, "0")}`
  }
  const known = (r) => !Number.isFinite(asOfMs) || (r.recorded_at ?? 0) <= asOfMs
  // Facts: what happened (occurred/event time) or began (valid_from) in the window.
  const facts = reader.pageFacts(
    {
      where: [
        "f.status IN ('active', 'superseded')", "f.kind NOT IN ('feedback', 'anti_pattern', 'rule')",
        "COALESCE(f.event_start_at, f.occurred_at, f.valid_from, f.recorded_at) < ?",
        "COALESCE(f.event_end_at + 1, f.event_start_at + 1, f.occurred_at + 1, f.valid_from + 1, f.recorded_at + 1) > ?",
      ],
      args: [we, ws],
      order: "COALESCE(f.event_start_at, f.occurred_at, f.valid_from, f.recorded_at) ASC",
    },
    60,
    (f) => known(f) && reader.open(f.text) && allowFact(f) && f.inject_default !== 0 && f.location_tier !== "exact_address",
  )
  for (const f of facts) {
    const at = f.event_start_at ?? f.occurred_at ?? f.valid_from ?? f.recorded_at
    const prec = f.date_precision && f.date_precision !== "day" ? `·${f.date_precision}精度` : ""
    rows.push({ at, kind: "fact", id: f.id, text: `${md(at)} [${f.kind}${prec}${f.status === "superseded" ? "·后被取代" : ""}] ${f.text}` })
  }
  // Conversations of those days.
  for (const e of reader.pageSessions({ where: ["ended_at >= ?", "COALESCE(started_at, ended_at) < ?"], args: [ws, we] }, 20, (e) => allowSession(e.session_id) && reader.summary(e))) {
    const at = e.started_at ?? e.ended_at
    rows.push({ at, kind: "episode", id: `ep:${e.session_id}`, text: `${md(at)} [对话] ${e.digest}${chat && reader.mood(e) ? `（情绪：${e.mood}）` : ""}` })
  }
  if (chat && store.has("thread_events")) {
    const evs = reader.pageEvents(
      { where: ["e.status IN ('active', 'superseded')", "COALESCE(e.event_start_at, e.occurred_at) < ?", "COALESCE(e.event_end_at + 1, e.occurred_at + 1) > ?"], args: [we, ws] },
      40,
    )
    for (const e of evs) {
      if (!allowThread(e.thread_id) || !allowSession(e.session_id)) continue
      if (!known(e) || !reader.open(`${e.topic} ${e.summary} ${e.evidence_quote}`)) continue
      rows.push({ at: e.occurred_at, kind: "thread_event", id: e.id, text: `${md(e.occurred_at)} [线程「${e.topic}」·${e.transition}] ${e.state ?? e.summary}（原话「${String(e.evidence_quote).slice(0, 40)}」）` })
    }
  }
  if (chat && store.has("affect")) {
    const afs = reader.pageAffects({ where: ["status IN ('active', 'candidate')", "sensitivity IN ('normal', 'personal')", "occurred_at >= ?", "occurred_at < ?"], args: [ws, we] }, 20)
    for (const a of afs) {
      if (!allowSession(a.session_id) || !known(a) || !reader.open(`${a.emotion} ${a.cause ?? ""} ${a.evidence_quote}`)) continue
      rows.push({ at: a.occurred_at, kind: "affect", id: a.id, text: `${md(a.occurred_at)} [情绪·${a.evidence_type === "explicit" ? "明确" : "不确定观察"}] ${a.emotion}${a.cause ? `（${a.cause}）` : ""}` })
    }
  }
  rows.sort((a, b) => a.at - b.at)
  // One line per thing: a fact and the thread event read from the same words say it once.
  const seen = new Set()
  const out = []
  for (const r of rows) {
    const k = r.text.replace(/^\S+ \S+ \[[^\]]*\] /, "").slice(0, 24)
    if (seen.has(k)) continue
    seen.add(k)
    out.push(r)
  }
  return { window: temporal, rows: out.slice(0, limit), total: out.length }
}

/** A window's own words for the model: "2026-12-07（自然日，America/Los_Angeles，[12-07 00:00, 12-08 00:00)）". */
export function describeWindow(temporal, tz = DEFAULT_TZ()) {
  if (!temporal?.resolved_from || temporal.event_start_at == null) return null
  const endExcl = temporal.end_exclusive ?? temporal.event_end_at + 1
  const f = (ms) => {
    const p = partsInTimezone(ms, tz)
    return `${p.isoDate} ${String(p.hour).padStart(2, "0")}:${String(p.minute).padStart(2, "0")}`
  }
  const kind = { natural: "自然", rolling: "滚动", explicit: "指定", event: "以事件为锚" }[temporal.calendar] ?? ""
  const unit = temporal.date_precision === "day" ? "日" : temporal.date_precision === "month" ? "月" : "区间"
  const anchor = temporal.anchor ? `；锚点事件「${temporal.anchor.topic}」${temporal.anchor.by === "completed" ? "完成时" : "开始时"}` : ""
  return `${temporal.occurred ?? f(temporal.event_start_at).slice(0, 10)}（${kind}${unit}，${tz}，[${f(temporal.event_start_at)}, ${f(endExcl)})${anchor}）`
}

/** Whether a candidate record's timestamp overlaps a target temporal window `[start, end]`. */
export function temporalMatchScore(record, temporal) {
  if (!temporal || temporal.event_start_at == null || temporal.event_end_at == null) return 0
  const rStart = record.event_start_at ?? record.started_at ?? record.occurred_at ?? record.valid_from ?? record.recorded_at
  const rEnd = record.event_end_at ?? record.ended_at ?? rStart
  if (rStart == null) return 0
  // Window overlap check
  if (rStart <= temporal.event_end_at && rEnd >= temporal.event_start_at) return 1.0
  // Tighter bleed guard on day-level queries so afternoon-of-today facts never score 0.4+ on "yesterday"
  const distHours = Math.min(Math.abs(rStart - temporal.event_end_at), Math.abs(temporal.event_start_at - rEnd)) / 3_600_000
  if (temporal.date_precision === "day") {
    if (distHours <= 3) return 0.45
    if (distHours <= 12) return 0.12
    return 0
  }
  const distDays = distHours / 24
  if (distDays <= 3) return Math.max(0, 0.45 - distDays * 0.14)
  return 0
}

/** Format date prefix safely honoring date_precision (never fabricates day when precision is month/unknown). */
export function formatDateWithPrecision(record, tz = DEFAULT_TZ()) {
  if (record.occurred && /^\d{4}-\d{2}(-\d{2})?$/.test(record.occurred)) return record.occurred
  const at = record.occurred_at ?? record.valid_from ?? record.recorded_at
  if (!at) return null
  const p = partsInTimezone(at, tz)
  if (record.date_precision === "month") return `${p.year}-${String(p.month).padStart(2, "0")}`
  return p.isoDate
}

/** Strip/redact any secret-like tokens or raw private markers before emitting debug trace. */
export function sanitizeTrace(trace) {
  return {
    agent: trace.agent ?? "default",
    intents: trace.intents ?? [],
    expanded: !!trace.expanded,
    pure_ack: !!trace.pureAck,
    temporal: trace.temporal?.resolved_from ? { resolved_from: trace.temporal.resolved_from, precision: trace.temporal.date_precision, occurred: trace.temporal.occurred } : null,
    counts: trace.counts ?? {},
    filtered_reasons: trace.filteredReasons ?? {},
    selected_ids: trace.selectedIds ?? [],
    followupPolicy: trace.followupPolicy ?? null,
    followupSkipped: trace.followupSkipped ?? null,
    explanation_ids: Array.isArray(trace.explanations) ? trace.explanations.map((e) => ({ id: e?.id, kind: e?.kind, certainty: e?.certainty, session_id: e?.session_id ?? null })) : [],
    budget_chars: trace.budgetChars ?? 0,
    ms: trace.ms ?? {},
  }
}

/**
 * Retrieve structured `affect` candidates for emotion/recent intents.
 * Enforces explicit > observed ordering, intensity as minor ranking weight (never raising certainty),
 * strict `as_of` & sensitivity gates, and clear non-factual labeling for observed entries.
 */
export function queryAffectCandidates(store, { query, intents = [], temporal = null, asOfMs = null, allowSpecial = [], tz = DEFAULT_TZ(), agent = null, reader = null, includeAffect = false, limit = 8 } = {}) {
  // The request's reader admits every record before the cut to `limit` (access.mjs); a caller without one gets a reader
  // from the parts it passed.
  reader = readerFor(store, { reader, agent, allowSpecial, asOfMs })
  allowSpecial = reader.allowSpecial
  const includeSensitivity = allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"]
  // Engineering mode does NOT inject companion observed/mood history unless explicitly requested
  if (!isChatAgent(agent) && !includeAffect) return []

  const sinceMs = temporal?.event_start_at != null ? temporal.event_start_at - 2 * DAY_MS : null
  const untilMs = Number.isFinite(asOfMs)
    ? Math.min(asOfMs, temporal?.event_end_at != null ? temporal.event_end_at + 2 * DAY_MS : asOfMs)
    : temporal?.event_end_at != null
      ? temporal.event_end_at + 2 * DAY_MS
      : null

  const affectRows = store.has("affect")
    ? reader.take(store.affects({
        statuses: ["active", "candidate"],
        asOfMs,
        sinceMs,
        untilMs,
        includeSensitivity,
        limit: EVERY,
      }), "affect", 60) // cut after the reader admitted them
    : []

  // Bridge historical emotional facts (incl. expired emotions when asked directly in chat) WITHOUT elevating inferred/unquoted items to explicit
  const seenKeys = new Set(affectRows.map((r) => `${r.session_id}:${r.evidence_quote?.slice(0, 24) ?? ""}`))
  const bridgedRows = []
  const emotionalFacts = reader.pageFacts(
    {
      where: ["(f.section = 'emotional' OR f.kind = 'emotion')", "f.status IN ('active', 'candidate', 'disputed', 'expired')"],
      order: "COALESCE(f.occurred_at, f.valid_from, f.recorded_at) DESC",
    },
    40,
  )
  for (const f of emotionalFacts) {
    if (!includeSensitivity.includes(f.sensitivity ?? "normal")) continue
    const ev = (f.evidence ?? []).filter((e) => !Number.isFinite(asOfMs) || e.at <= asOfMs)
    const primaryEv = ev.find((e) => e.quote && e.quote.trim()) ?? ev[0] ?? null
    // the words it is quoted by are a conversation's: one the reader may not see takes the record with it
    if (primaryEv && !reader.evidence(primaryEv)) continue
    const occAt = f.occurred_at ?? f.valid_from ?? f.recorded_at
    if (sinceMs != null && occAt < sinceMs) continue
    if (untilMs != null && occAt > untilMs) continue
    const quote = primaryEv?.quote?.trim() || "(无直接原话摘录)"
    const sessionId = primaryEv?.session_id ?? ""
    if (seenKeys.has(`${sessionId}:${quote.slice(0, 24)}`)) continue
    seenKeys.add(`${sessionId}:${quote.slice(0, 24)}`)
    const hasQuote = Boolean(primaryEv?.quote?.trim())
    const isExplicit = f.certainty === "stated" && hasQuote
    const negLike = /(?:不满|生气|恼火|烦|沮丧|崩溃|焦虑|压力|糟糕|烂|卡|不舒服|worried|upset|frustrat|angry)/i.test(f.text)
    bridgedRows.push({
      id: `fact:${f.id}`,
      session_id: sessionId,
      seq: primaryEv?.seq ?? null,
      emotion: f.text.slice(0, 80),
      valence: negLike ? "negative" : "neutral",
      intensity: 0.65,
      cause: f.text,
      context: null,
      evidence_quote: quote,
      occurred: f.occurred ?? null,
      occurred_at: occAt,
      recorded_at: f.recorded_at,
      evidence_type: isExplicit ? "explicit" : "observed",
      confidence: isExplicit ? 0.85 : 0.45,
      source: "historical_emotion_fact",
    })
  }

  // Fallback observed-only episode moods (strictly labelled uncertain observation, lowest precedence)
  if (intents.includes("emotion")) {
    const span = [...(sinceMs != null ? [["ended_at >= ?", sinceMs]] : []), ...(untilMs != null ? [["COALESCE(started_at, ended_at) < ?", untilMs + 1]] : [])]
    const eps = reader.pageSessions({ where: span.map((x) => x[0]), args: span.map((x) => x[1]) }, 25, (e) => reader.mood(e))
    for (const e of eps) {
      if (!e.mood || Number.isFinite(asOfMs) && e.started_at > asOfMs) continue
      if (affectRows.some((r) => r.session_id === e.session_id && r.evidence_type === "explicit")) continue
      if (bridgedRows.some((r) => r.session_id === e.session_id && r.evidence_type === "explicit")) continue
      const occAt = e.ended_at ?? e.updated_at
      bridgedRows.push({
        id: `epm:${e.session_id}`,
        session_id: e.session_id,
        seq: null,
        emotion: e.mood,
        valence: /(?:烦|不耐|焦虑|压力|沮丧|怒|差|生|疲)/.test(e.mood) ? "negative" : "neutral",
        intensity: 0.5,
        cause: e.title ?? e.digest?.slice(0, 60) ?? null,
        context: e.digest?.slice(0, 100) ?? null,
        evidence_quote: `(会话心情观察，非用户原话；摘要：${(e.title ?? e.digest ?? "").slice(0, 50)})`,
        occurred_at: occAt,
        event_start_at: e.started_at,
        event_end_at: e.ended_at,
        recorded_at: e.updated_at,
        evidence_type: "observed",
        confidence: 0.4,
        source: "episode_mood_observed",
      })
    }
  }

  const rows = [...affectRows, ...bridgedRows]
  if (!rows.length) return []

  const negCue = /(?:不开心|难过|伤心|沮丧|抑郁|生气|愤怒|烦|焦虑|压力|不满|吐槽|骂|很烂|恼火|不舒服|tired|sad|upset|frustrated|anxious|angry)/i.test(query)
  const posCue = /(?:开心|高兴|兴奋|满意|顺利|happy|excited)/i.test(query)
  const qWords = new Set(meaningfulWords(query))
  const hasExplicitEmotionWord = intents.includes("emotion") && /(?:心情|情绪|不开心|难过|沮丧|生气|愤怒|烦|不满|骂|情绪状态|mood|feeling)/i.test(query)
  const genericMoodOnly = hasExplicitEmotionWord && /(?:最近|总体|平时|一直|上次|之前|为什么|怎么样|如何)/.test(query)
  const moodIntentWords = new Set(["开心", "高兴", "难过", "伤心", "不开心", "沮丧", "紧张", "焦虑", "生气", "愤怒", "不满", "吐槽", "恼火", "骂", "心情", "情绪", "感觉", "为什么", "上次", "之前", "怎么", "怎样", "后来", "不", "很", "东西", "事情"])
  const topicWords = [...qWords].filter((w) => !moodIntentWords.has(w))

  const scored = []
  for (const r of rows) {
    if (!reader.open(`${r.emotion} ${r.cause ?? ""} ${r.context ?? ""} ${r.evidence_quote ?? ""}`)) continue
    const explicit = r.evidence_type === "explicit"
    const tMatch = temporalMatchScore(r, temporal)
    const haystack = meaningfulWords(`${r.emotion} ${r.cause ?? ""} ${r.context ?? ""} ${r.evidence_quote ?? ""}`)
    const kwHits = haystack.filter((w) => qWords.has(w)).length
    const topicHits = topicWords.filter((w) => haystack.includes(w)).length
    if (topicWords.length && !genericMoodOnly && topicHits === 0 && tMatch === 0) continue
    const kwScore = qWords.size ? Math.min(1, kwHits / Math.min(3, qWords.size)) : 0
    const valenceBonus = negCue && r.valence === "negative" ? 0.2 : posCue && r.valence === "positive" ? 0.2 : 0
    const recencyDays = Math.max(0, ((asOfMs ?? Date.now()) - (r.occurred_at ?? r.recorded_at)) / DAY_MS)
    const recency = Math.exp(-recencyDays / 14)
    const isEpisodicMoodOnly = r.source === "episode_mood_observed"
    // Explicit stated + quote beats historical observed; date-window match boosts target day without letting stale emotions beat un-dated "上次/最近" queries
    const timeWeight = temporal?.event_start_at != null ? 0.36 * tMatch : 0.24 * recency
    const intensityNudge = (r.intensity ?? 0.5) * 0.04
    const score =
      (explicit ? 0.42 : isEpisodicMoodOnly ? 0.08 : 0.16) +
      timeWeight +
      0.22 * kwScore +
      0.08 * (topicWords.length ? Math.min(1, topicHits) : 0) +
      valenceBonus +
      intensityNudge

    scored.push({
      id: r.id.startsWith("fact:") || r.id.startsWith("epm:") ? r.id : `af:${r.id}`,
      sourceType: r.source ?? "affect",
      record: r,
      score,
      relevance: Math.min(1, score),
      temporalMatch: tMatch,
      explicit,
      observedOnly: !explicit,
      dateLabel: formatDateWithPrecision(r, tz),
      uncertaintyNote: explicit ? null : "不确定观察（依据上下文/摘要推断，非用户明确原话定论）",
    })
  }
  scored.sort((a, b) => Number(b.explicit) - Number(a.explicit) || b.score - a.score)
  return scored.slice(0, limit)
}

/**
 * Retrieve structured `threads` candidates with full chronological evolution and open-state uncertainty guards.
 */
export function queryThreadCandidates(store, { query, intents = [], temporal = null, asOfMs = null, allowSpecial = [], tz = DEFAULT_TZ(), agent = null, reader = null, limit = 6 } = {}) {
  if (!store.has("threads") || !store.has("thread_events")) return []
  if (agent && !isChatAgent(agent)) return []
  if (!isChatAgent(agent) && !intents.includes("thread")) return []
  // The request's reader admits each thread and each of its events before the cut to `limit` (access.mjs).
  reader = readerFor(store, { reader, agent, allowSpecial, asOfMs })
  allowSpecial = reader.allowSpecial

  // (cut to 80 after the reader admitted them)
  const all = reader.take(store.threads({
    statuses: ["open", "in_progress", "paused", "stale", "unknown", "completed", "superseded", "cancelled"],
    asOfMs,
    nowMs: asOfMs ?? Date.now(),
    limit: EVERY,
  }), "thread", 80, (th) => th.thread_id)
  if (!all.length) return []

  const qWords = new Set(meaningfulWords(query))
  const qNorm = aliasKey(query)
  const out = []

  for (const th of all) {
    if (!reader.thread(th.thread_id)) continue
    const told = store.threadEvents(th.thread_id, { asOfMs, includeSuperseded: true })
    if (!told.length) continue
    // Words of a section closed now anywhere in the thread hide it whole, as before; an event the reader may not see for
    // another reason (its conversation, the fact it names) is left out of what is shown, and with the latest one the thread.
    if (!reader.open(`${th.topic} ${th.current_summary} ${told.map((e) => `${e.summary} ${e.evidence_quote}`).join(" ")}`)) continue
    const events = told.filter((e) => reader.event(e))
    if (!events.length || events.at(-1).id !== told.at(-1).id) continue

    const topicNorm = aliasKey(th.topic)
    const corpus = `${th.topic} ${th.entity_name ?? ""} ${th.current_summary} ${th.current_state ?? ""} ${events.map((e) => e.summary).join(" ")}`
    const cWords = meaningfulWords(corpus)
    const overlapCount = cWords.filter((w) => qWords.has(w)).length
    const topicHit = topicNorm.length >= 2 && (qNorm.includes(topicNorm) || topicNorm.includes(qNorm)) ? 0.5 : 0
    const lexical = qWords.size ? Math.min(1, overlapCount / Math.min(3, qWords.size)) : 0
    const tMatch = Math.max(temporalMatchScore({ occurred_at: th.last_event_at }, temporal), ...events.map((e) => temporalMatchScore(e, temporal)))
    const statusBoost = th.status === "open" || th.status === "in_progress" ? 0.12 : th.status === "stale" ? 0.1 : th.status === "completed" ? 0.08 : 0.02
    const score = topicHit + 0.42 * lexical + 0.24 * tMatch + statusBoost
    if (score < 0.22 && !asksRecentOverview(query)) continue

    const head = events.at(-1)
    const linkedAffects = store.threadAffects
      ? store.threadAffects(th.thread_id, { asOfMs, includeSensitivity: allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"] }).filter((a) => reader.affect(a))
      : []
    const pendingConflict = th.status === "unknown" && th.conflict
      ? JSON.parse(th.conflict).findLast((item) => item.kind === "conflicting_end" && !item.settled_by)
      : null
    const conflictingEvidence = pendingConflict
      ? events.filter((event) => pendingConflict.ids.includes(event.id)).map((event) => ({ session_id: event.session_id, quote: event.evidence_quote }))
      : []
    const history = events.slice(0, -1).filter((event) => !pendingConflict?.ids.includes(event.id)).map((e) => ({
      state: e.state ?? e.summary,
      summary: e.summary,
      occurred: formatDateWithPrecision(e, tz),
      status: "superseded",
      session_id: e.session_id,
      quote: e.evidence_quote,
    }))
    out.push({
      id: `th:${th.thread_id}`,
      sourceType: "thread",
      thread: th,
      head,
      history,
      conflictingEvidence,
      linkedAffects,
      score,
      relevance: Math.min(1, score),
      temporalMatch: tMatch,
      dateLabel: formatDateWithPrecision({ occurred_at: th.last_event_at, occurred: head.occurred, date_precision: head.date_precision }, tz),
      uncertaintyNote:
        th.status === "open" || th.status === "in_progress"
          ? "线程仍为进行中/未完结状态，缺少后续完成证据，不得推断已完成"
          : th.status === "stale"
            ? "线程久未更新（stale），仍属未完结事项，不得当作已完成"
            : null,
    })
  }
  out.sort((a, b) => b.score - a.score)
  return out.slice(0, limit)
}

/** The recent summary's header: what it is for (background), and the companion policy on it, in the cached profile block. */
export const RECENT_HEADER =
  "[近况·7天线索（非原话定论；仅作背景理解。用户本轮没提到的私人事项、计划或情绪不要主动提起或追问，除非系统另给出「适度跟进」线索）]"

/**
 * Rolling 7-day recent summary for Chat agent (`buildRecentSummary`).
 * Incrementally cached via SQLite timestamps + allowSpecial + local day key; zero LLM calls.
 */
export function createRecentSummaryCache(store) {
  let cache = null
  return function getRecentSummary({ allowSpecial = [], agent = null, at = Date.now(), tz = DEFAULT_TZ(), project = null, reader = null } = {}) {
    if (!isChatAgent(agent)) return { text: "", items: [], cached: false, skipped: "engineering_agent" }
    const specialKey = JSON.stringify([...allowSpecial].sort())
    const stamp = `${project ?? ""}:${store.revision()}:${changeStamp(store)}:${specialKey}:${partsInTimezone(at, tz).isoDate}`
    if (cache && cache.stamp === stamp && Math.abs(at - cache.at) < 60_000) {
      return { ...cache.value, cached: true }
    }

    // The request's reader (access.mjs): this project's conversations, the sections open now, as of `at`.
    reader = readerFor(store, { reader, agent, project, allowSpecial, asOf: at })
    const since = at - 7 * DAY_MS
    const items = []
    const lines = []
    let chars = 0
    const pushLine = (line, meta) => {
      if (!line || chars + line.length + 1 > CHAT_BUDGET.recentSummaryChars) return false
      lines.push(line)
      items.push(meta)
      chars += line.length + 1
      return true
    }

    // 1. Open/in_progress/stale life-event threads & eligible contextual follow-ups (and recent 7d transitions)
    if (store.has("threads")) {
      const threads = reader.take(store.threads({ statuses: ["open", "in_progress", "paused", "stale", "unknown", "completed", "cancelled", "superseded"], asOfMs: at, nowMs: at, limit: EVERY }), "thread", 20, (th) => th.thread_id)
      // Each thread and its latest event are admitted before the cut to three (and two): one the reader may not be shown
      // does not use up a place.
      const headOf = (th) => {
        const head = store.threadEvents(th.thread_id, { asOfMs: at }).at(-1)
        return head && reader.event(head) && reader.open(`${th.topic} ${head.summary} ${head.evidence_quote}`) ? head : null
      }
      const seenThreads = threads.filter((t) => reader.thread(t.thread_id))
      const openThreads = seenThreads.filter((t) => (t.status === "open" || t.status === "in_progress" || t.status === "stale") && t.last_event_at >= at - 30 * DAY_MS)
      const recentChanged = seenThreads.filter((t) => t.status !== "open" && t.status !== "in_progress" && t.status !== "stale" && t.last_event_at >= since)
      // A thread the user muted or paused ("别再提…") is not carried into every request either: it comes back only when the user
      // brings it up (retrieval finds it on topic). The rest is background, never an invitation to ask (M3 audit: a "可按语境延续"
      // tag here made the model ask about a private plan when the user only remarked on the weather).
      for (const [th, head] of openThreads.filter((t) => t.followup_preference !== "muted" && t.followup_preference !== "paused").map((t) => [t, headOf(t)]).filter(([, head]) => head).slice(0, 3)) {
        const dt = formatDateWithPrecision({ occurred_at: th.last_event_at, occurred: head.occurred, date_precision: head.date_precision }, tz)
        const tag = th.status === "stale" ? "待续·久未更新" : "进行中"
        pushLine(`- [${tag}] ${th.topic}：${th.current_state ?? head.summary}（${dt}，来源 ${head.session_id}）`, {
          kind: th.status === "stale" ? "thread_stale" : "thread_open",
          id: th.thread_id,
          session_id: head.session_id,
        })
      }
      for (const [th, head] of recentChanged.map((t) => [t, headOf(t)]).filter(([, head]) => head).slice(0, 2)) {
        const dt = formatDateWithPrecision({ occurred_at: th.last_event_at, occurred: head.occurred, date_precision: head.date_precision }, tz)
        const label = th.status === "completed" ? "已完成" : th.status === "cancelled" ? "已取消" : th.status === "unknown" ? "待确认" : "已更新"
        const detail = th.status === "unknown" ? "记录有冲突，当前状态无法确认" : `${th.current_state ?? head.summary}（${dt}，来源 ${head.session_id}）`
        pushLine(`- [${label}] ${th.topic}：${detail}`, {
          kind: `thread_${th.status}`,
          id: th.thread_id,
          session_id: head.session_id,
        })
      }
    }

    // 2. Explicit affect from last 7 days (prefer explicit; mark any observed clearly as uncertain observation)
    if (store.has("affect")) {
      const includeSensitivity = allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"]
      const recentAffects = reader.take(store.affects({ statuses: ["active", "candidate"], asOfMs: at, sinceMs: since, untilMs: at, includeSensitivity, limit: EVERY })
        .filter((af) => reader.open(`${af.emotion} ${af.cause ?? ""} ${af.evidence_quote}`)), "affect", 12)
      const explicitFirst = recentAffects.filter((a) => a.evidence_type === "explicit")
      const chosen = (explicitFirst.length ? explicitFirst : recentAffects.slice(0, 1)).slice(0, 2)
      for (const af of chosen) {
        const dt = formatDateWithPrecision(af, tz)
        const causeStr = af.cause ? `（原因：${af.cause.slice(0, 48)}）` : ""
        const tag = af.evidence_type === "explicit" ? "明确表达" : "观察推测，非定论"
        pushLine(`- [近期情绪·${tag}] ${dt} ${af.emotion}${causeStr}（来源 ${af.session_id}）`, {
          kind: af.evidence_type === "explicit" ? "affect_explicit" : "affect_observed",
          id: af.id,
          session_id: af.session_id,
        })
      }
    }

    // 3. Important recent 7-day events/facts (strictly excluding exact addresses inject_default=0 and engineering repo facts)
    const recentFacts = store
      .facts({ status: ["active"], asOfMs: at, limit: 80 })
      .filter(
        (f) =>
          (f.occurred_at ?? f.valid_from ?? f.recorded_at) >= since &&
          f.inject_default !== 0 &&
          f.location_tier !== "exact_address" &&
          !f.scope?.startsWith("repo:") &&
          f.kind !== "anti_pattern" &&
          f.section !== "work" &&
          reader.visible(f) &&
          !reader.lapsed(f),
      )
      .slice(0, 3)

    for (const f of recentFacts) {
      const dt = formatDateWithPrecision(f, tz)
      pushLine(`- [近期动态] ${dt} ${f.text.slice(0, 90)}`, {
        kind: "recent_fact",
        id: f.id,
        session_id: f.evidence?.[0]?.session_id ?? null,
      })
    }

    // 4. Concise Level 3 derived weekly reflection clue (strictly tagged derived, non-user-verbatim)
    if (store.has("reflections")) {
      const includeSensitivity = allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"]
      const refs = store.reflections({
        types: ["weekly", "pattern", "preference_shift", "contradiction_prompt"],
        statuses: ["active"],
        asOfMs: at,
        includeSensitivity,
        limit: EVERY,
      })
      for (const rf of reader.take(refs, "reflection", 1)) {
        const srcTag = rf.derived_from?.length ? `|${rf.derived_from[0]}` : ""
        pushLine(`- [衍生线索·非原话${srcTag}] ${rf.summary.slice(0, 75)}`, {
          kind: "reflection_derived",
          id: rf.id,
          derived_from: rf.derived_from,
        })
      }
    }

    const text = lines.length ? `${RECENT_HEADER}\n${lines.join("\n")}` : ""
    const value = { text, items, chars: text.length, cached: false }
    cache = { stamp, at, value }
    return value
  }
}

/** Check whether a query explicitly asks for an exact home/street address (otherwise inject_default=0 stays blocked). */
export function allowsExactAddressQuery(query) {
  return EXACT_ADDR_REQ.test(String(query ?? ""))
}

export function queryReflectionCandidates(
  store,
  { query, intents = [], asOfMs = null, allowSpecial = [], tz = DEFAULT_TZ(), agent = null, reader = null, limit = 2 } = {},
) {
  if (!store.has("reflections") || !isChatAgent(agent)) return []
  // The request's reader admits each reflection (its project, its sources' conversations, its words) before the cut.
  reader = readerFor(store, { reader, agent, allowSpecial })
  allowSpecial = reader.allowSpecial
  const includeSensitivity = allowSpecial.includes("health") ? ["normal", "personal", "special"] : ["normal", "personal"]
  const activeRefs = reader.take(store.reflections({
    types: ["weekly", "pattern", "preference_shift", "contradiction_prompt"],
    statuses: ["active"],
    asOfMs,
    includeSensitivity,
    limit: EVERY,
  }), "reflection", 20) // cut after the reader admitted them
  if (!activeRefs.length) return []

  const qWords = new Set(meaningfulWords(query))
  const scored = []
  for (const r of activeRefs) {
    if (!reader.reflection(r)) continue
    // Verify at least one underlying source is not forgotten/retracted (defensive check on top of store invalidation)
    const derived = Array.isArray(r.derived_from) ? r.derived_from : []
    const corpus = `${r.title ?? ""} ${r.summary ?? ""}`
    const overlap = meaningfulWords(corpus).filter((w) => qWords.has(w)).length
    const lex = qWords.size ? Math.min(1, overlap / Math.min(3, qWords.size)) : 0
    const intentBoost =
      intents.includes("recent") || intents.includes("cross_session") || intents.includes("thread") || r.reflection_type === "contradiction_prompt"
        ? 0.22
        : 0.08
    const score = 0.45 * lex + intentBoost + Math.min(0.15, (r.confidence ?? 0.7) * 0.15)
    if (lex === 0 && !intents.includes("recent") && !intents.includes("cross_session")) continue

    scored.push({
      id: `ref:${r.id}`,
      sourceType: "reflection",
      reflection: r,
      score,
      relevance: Math.min(0.85, score),
      certainty: "derived",
      derived_from: derived,
      dateLabel: formatDateWithPrecision({ occurred_at: r.generated_at, date_precision: "range" }, tz),
      uncertaintyNote: "Level 3 衍生反思（非用户原话定论；若与用户明确陈述冲突以原话为准）",
    })
  }
  scored.sort((a, b) => b.score - a.score)
  return scored.slice(0, limit)
}

export function formatRecallExplanation(item, tz = DEFAULT_TZ()) {
  if (!item) return null
  if (item.kind === "affect" && item.raw?.record) {
    const r = item.raw.record
    return {
      id: item.id,
      kind: "affect",
      certainty: r.evidence_type === "explicit" ? "explicit" : "observed",
      session_id: r.session_id ?? null,
      dateLabel: item.raw.dateLabel ?? formatDateWithPrecision(r, tz),
      quote: String(r.evidence_quote ?? "").slice(0, 80),
      note: item.raw.uncertaintyNote ?? null,
    }
  }
  if (item.kind === "thread" && item.raw?.thread) {
    const th = item.raw.thread
    return {
      id: item.id,
      kind: "thread",
      certainty: th.status,
      session_id: item.raw.head?.session_id ?? th.last_session_id ?? null,
      dateLabel: item.raw.dateLabel ?? null,
      quote: String(item.raw.head?.evidence_quote ?? "").slice(0, 80),
      linked_affects: (item.raw.linkedAffects ?? []).map((a) => ({ id: a.id, emotion: a.emotion, evidence_type: a.evidence_type })),
    }
  }
  if (item.kind === "reflection" && item.raw?.reflection) {
    const rf = item.raw.reflection
    return {
      id: item.id,
      kind: "reflection",
      certainty: "derived",
      derived_from: rf.derived_from ?? [],
      week_key: rf.week_key ?? null,
      note: item.raw.uncertaintyNote ?? null,
    }
  }
  if (item.kind === "followup_hint" && item.raw) {
    return {
      id: item.id,
      kind: "followup_hint",
      certainty: "gated_hint",
      thread_id: item.raw.thread_id,
      session_id: item.raw.session_id ?? null,
      policy: item.raw.triggerReason ?? null,
    }
  }
  const f = item.raw?.fact
  return {
    id: item.id,
    kind: "fact",
    certainty: f?.provenance ?? f?.certainty ?? "fact",
    session_id: f?.evidence?.[0]?.session_id ?? f?.session_id ?? null,
    dateLabel: f ? formatDateWithPrecision(f, tz) : null,
    quote: String(f?.quote ?? f?.evidence?.[0]?.quote ?? "").slice(0, 80),
  }
}

export { SPECIAL_ALLOW_CHECK }
function SPECIAL_ALLOW_CHECK(text, allowSpecial) {
  return readerFor(null, { allowSpecial }).open(text)
}
