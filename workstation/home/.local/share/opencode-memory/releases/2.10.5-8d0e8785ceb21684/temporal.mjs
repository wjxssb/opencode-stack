// Dual-timeline temporal resolution (valid/occurred time vs recorded/transaction time) and location tier / consent gates.
// Pure module: zero side effects, safe to import from store.mjs, extract.mjs, server.mjs, and M2 retrieval.

const DAY_MS = 86_400_000
const fmtCache = new Map()

export const DEFAULT_TZ = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
}

export const DATE_PRECISIONS = new Set(["day", "month", "range", "unknown"])
export const LOCATION_TIERS = new Set(["region", "temporary", "exact_address"])

/** Validate timezone string (IANA name or fixed offset like +08:00, -07:00, UTC, Z). */
export function normalizeTimezone(tz) {
  if (!tz || typeof tz !== "string") return DEFAULT_TZ()
  const raw = tz.trim()
  if (!raw) return DEFAULT_TZ()
  if (raw === "Z" || raw.toUpperCase() === "UTC") return "UTC"
  if (/^[+-]\d{2}:?\d{2}$/.test(raw)) {
    const clean = raw.includes(":") ? raw : `${raw.slice(0, 3)}:${raw.slice(3)}`
    return clean
  }
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: raw })
    return raw
  } catch {
    return DEFAULT_TZ()
  }
}

function fixedOffsetMinutes(tz) {
  const m = /^([+-])(\d{2}):(\d{2})$/.exec(tz)
  if (!m) return null
  const sign = m[1] === "-" ? -1 : 1
  return sign * (Number(m[2]) * 60 + Number(m[3]))
}

function formatterFor(tz) {
  let fmt = fmtCache.get(tz)
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-US", {
      timeZone: tz,
      hourCycle: "h23",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      weekday: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    })
    fmtCache.set(tz, fmt)
  }
  return fmt
}

const WEEKDAY_MAP = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 }

/** Calendar parts { year, month, day, weekday (0=Sun..6=Sat), hour, minute, second, isoDate } in `tz` for `epochMs`. */
export function partsInTimezone(epochMs, tz = DEFAULT_TZ()) {
  const normTz = normalizeTimezone(tz)
  const off = fixedOffsetMinutes(normTz)
  if (off !== null) {
    const shifted = new Date(epochMs + off * 60_000)
    const year = shifted.getUTCFullYear()
    const month = shifted.getUTCMonth() + 1
    const day = shifted.getUTCDate()
    const weekday = shifted.getUTCDay()
    return {
      year,
      month,
      day,
      weekday,
      hour: shifted.getUTCHours(),
      minute: shifted.getUTCMinutes(),
      second: shifted.getUTCSeconds(),
      isoDate: `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`,
      tz: normTz,
    }
  }
  const parts = formatterFor(normTz).formatToParts(new Date(epochMs))
  const get = (type) => parts.find((p) => p.type === type)?.value
  const year = Number(get("year"))
  const month = Number(get("month"))
  const day = Number(get("day"))
  const weekday = WEEKDAY_MAP[get("weekday")] ?? new Date(Date.UTC(year, month - 1, day)).getUTCDay()
  return {
    year,
    month,
    day,
    weekday,
    hour: Number(get("hour")),
    minute: Number(get("minute")),
    second: Number(get("second")),
    isoDate: `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`,
    tz: normTz,
  }
}

/** Convert local wall clock (year, month, day, hour, minute, second, ms) in `tz` to UTC epoch ms (DST-aware). */
export function zonedToEpoch(year, month, day, hour = 0, minute = 0, second = 0, ms = 0, tz = DEFAULT_TZ()) {
  const normTz = normalizeTimezone(tz)
  const off = fixedOffsetMinutes(normTz)
  const targetUtc = Date.UTC(year, month - 1, day, hour, minute, second, ms)
  if (off !== null) return targetUtc - off * 60_000
  let guess = targetUtc
  for (let i = 0; i < 2; i++) {
    const p = partsInTimezone(guess, normTz)
    const shownUtc = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second, ms)
    const diff = targetUtc - shownUtc
    if (diff === 0) break
    guess += diff
  }
  return guess
}

export function dayBoundsInTz(year, month, day, tz = DEFAULT_TZ()) {
  const normTz = normalizeTimezone(tz)
  const start = zonedToEpoch(year, month, day, 0, 0, 0, 0, normTz)
  const next = new Date(Date.UTC(year, month - 1, day + 1))
  const end = zonedToEpoch(next.getUTCFullYear(), next.getUTCMonth() + 1, next.getUTCDate(), 0, 0, 0, 0, normTz) - 1
  return { start, end, iso: `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}` }
}

export function monthBoundsInTz(year, month, tz = DEFAULT_TZ()) {
  const normTz = normalizeTimezone(tz)
  const start = zonedToEpoch(year, month, 1, 0, 0, 0, 0, normTz)
  const nextMonth = month === 12 ? 1 : month + 1
  const nextYear = month === 12 ? year + 1 : year
  const end = zonedToEpoch(nextYear, nextMonth, 1, 0, 0, 0, 0, normTz) - 1
  return { start, end, iso: `${year}-${String(month).padStart(2, "0")}` }
}

const shiftDay = (year, month, day, deltaDays) => {
  const d = new Date(Date.UTC(year, month - 1, day + deltaDays))
  return { year: d.getUTCFullYear(), month: d.getUTCMonth() + 1, day: d.getUTCDate(), weekday: d.getUTCDay() }
}

const shiftMonth = (year, month, deltaMonths) => {
  const idx = year * 12 + (month - 1) + deltaMonths
  const y = Math.floor(idx / 12)
  const m = (idx % 12) + 1
  return { year: y, month: m }
}

const ZH_WEEKDAY = { 一: 1, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 日: 0, 天: 0 }
const EN_WEEKDAY = {
  sunday: 0, sun: 0,
  monday: 1, mon: 1,
  tuesday: 2, tue: 2,
  wednesday: 3, wed: 3,
  thursday: 4, thu: 4,
  friday: 5, fri: 5,
  saturday: 6, sat: 6,
}

const CN_NUM = { 零: 0, 一: 1, 两: 2, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 }
const parseSmallInt = (raw) => {
  if (/^\d+$/.test(raw)) return Number(raw)
  if (raw in CN_NUM) return CN_NUM[raw]
  if (raw.startsWith("十") && raw.length === 2 && raw[1] in CN_NUM) return 10 + CN_NUM[raw[1]]
  return null
}

/**
 * Resolve an explicit date string or relative time expression strictly using `anchorMs` + `tz`.
 * Never uses Date.now() when `anchorMs` is provided.
 *
 * Returns:
 *   {
 *     occurred: "YYYY-MM-DD" | "YYYY-MM" | null,
 *     occurred_at: number | null,        // canonical anchor point (midpoint for month/range, start of day or anchor time for today)
 *     date_precision: "day" | "month" | "range" | "unknown",
 *     event_start_at: number | null,
 *     event_end_at: number | null,
 *     event_tz: string,
 *     resolved_from: string | null,
 *   }
 */
export function resolveTemporal({ occurred = null, text = "", anchorMs, tz = DEFAULT_TZ() } = {}) {
  const event_tz = normalizeTimezone(tz)
  if (!Number.isFinite(anchorMs)) {
    throw new TypeError("resolveTemporal requires finite anchorMs (original message timestamp)")
  }

  // 1. Absolute YYYY-MM-DD or YYYY-MM passed explicitly
  if (typeof occurred === "string" && occurred.trim()) {
    const s = occurred.trim()
    const full = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s)
    if (full) {
      const y = Number(full[1]), m = Number(full[2]), d = Number(full[3])
      if (validDay(y, m, d)) {
        const b = dayBoundsInTz(y, m, d, event_tz)
        return {
          occurred: b.iso,
          occurred_at: b.start,
          date_precision: "day",
          event_start_at: b.start,
          event_end_at: b.end,
          end_exclusive: b.end + 1,
          event_tz,
          resolved_from: "explicit_day",
          calendar: "explicit",
          vague: false,
        }
      }
    }
    const ym = /^(\d{4})-(\d{2})$/.exec(s)
    if (ym) {
      const y = Number(ym[1]), m = Number(ym[2])
      if (m >= 1 && m <= 12) {
        const b = monthBoundsInTz(y, m, event_tz)
        return {
          occurred: b.iso,
          occurred_at: b.start,
          date_precision: "month",
          event_start_at: b.start,
          event_end_at: b.end,
          end_exclusive: b.end + 1,
          event_tz,
          resolved_from: "explicit_month",
          calendar: "explicit",
          vague: false,
        }
      }
    }
  }

  // 2. Relative and explicit expressions in the text, anchored at the original message time and its timezone (never now()).
  const rel = parseTimeExpression(String(text ?? ""), { anchorMs, tz: event_tz })
  if (rel) return rel
  return {
    occurred: null,
    occurred_at: null,
    date_precision: "unknown",
    event_start_at: null,
    event_end_at: null,
    end_exclusive: null,
    event_tz,
    resolved_from: null,
    calendar: null,
    vague: VAGUE_RE.test(String(text ?? "")),
  }
}

// ───────────────────────── Time expressions (Temporal State Engine, M4) ─────────────────────────
// One parser for writing (anchored at the message's own time and timezone) and for questions (anchored at now). The model
// never computes a date: it gives the words ("上周三", "三个月前"), this code gives the interval.
//
// Every result is an interval [event_start_at, end_exclusive) — half-open — with the legacy inclusive event_end_at
// (= end_exclusive - 1) kept for the stored rows. `calendar` says how it was counted:
//   natural  — calendar units in the timezone (今天 = local midnight to midnight, 上周 = Monday to Monday, 上个月 = the month);
//   rolling  — a duration back from the anchor (过去24小时, 最近一周 = 7×24 h, 最近一个月 = 30×24 h);
//   explicit — a date or range the user named.
// Days are counted on the calendar (DST days are 23 or 25 hours), never as 86 400 000 ms multiples, except in rolling windows.
// A vague expression ("前阵子", "最近", "a while ago") gets no date at all: vague: true, precision unknown.

export const VAGUE_RE = /(?:前阵子|前段时间|前些天|前几天|那时候|那阵子|那段时间|有一阵|很久以前|好久以前|a while ago|the other day|some time ago|back then|recently)/i
const ZH_NUM_FULL = /(\d+|[零一二两三四五六七八九十百]+)/
const EN_MONTHS = { jan: 1, january: 1, feb: 2, february: 2, mar: 3, march: 3, apr: 4, april: 4, may: 5, jun: 6, june: 6, jul: 7, july: 7, aug: 8, august: 8, sep: 9, sept: 9, september: 9, oct: 10, october: 10, nov: 11, november: 11, dec: 12, december: 12 }
const EN_MONTH_RE = "(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"

/** "十二" → 12, "二十一" → 21, "3" → 3, "两" → 2; null if not a number. */
export function parseCnInt(raw) {
  if (raw == null) return null
  const t = String(raw)
  if (/^\d+$/.test(t)) return Number(t)
  if (!/^[零一二两三四五六七八九十百]+$/.test(t)) return null
  let total = 0
  let cur = 0
  for (const ch of t) {
    if (ch === "百") {
      total += (cur || 1) * 100
      cur = 0
    } else if (ch === "十") {
      total += (cur || 1) * 10
      cur = 0
    } else cur = CN_NUM[ch] ?? 0
  }
  return total + cur
}

const validDay = (y, m, d) => m >= 1 && m <= 12 && d >= 1 && d <= new Date(Date.UTC(y, m, 0)).getUTCDate()

/** The year a month/day without a year most plausibly means, seen from `base` (a date more than a month ahead is last year's). */
export const inferYearFor = (base, month) => (month > base.month + 1 ? base.year - 1 : base.year)

/**
 * Parse the first time expression in `text`. Returns null when there is none (and `vague` is reported by resolveTemporal).
 * Pure: depends on anchorMs and tz only.
 */
export function parseTimeExpression(text, { anchorMs, tz = DEFAULT_TZ() } = {}) {
  if (!Number.isFinite(anchorMs)) throw new TypeError("parseTimeExpression requires a finite anchorMs")
  const event_tz = normalizeTimezone(tz)
  const src = String(text ?? "")
  if (!src.trim()) return null
  const base = partsInTimezone(anchorMs, event_tz)
  const day = (y, m, d) => dayBoundsInTz(y, m, d, event_tz)
  const iso = (y, m, d) => `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`
  const result = ({ start, endExcl, precision, occurred, occurred_at = start, tag, calendar = "natural", extra = {} }) => ({
    occurred: occurred ?? null,
    occurred_at,
    date_precision: precision,
    event_start_at: start,
    event_end_at: endExcl - 1,
    end_exclusive: endExcl,
    event_tz,
    resolved_from: tag,
    calendar,
    vague: false,
    ...extra,
  })
  const dayResult = (t, tag, { occurred_at = null, calendar = "natural" } = {}) => {
    const b = day(t.year, t.month, t.day)
    return result({ start: b.start, endExcl: b.end + 1, precision: "day", occurred: b.iso, occurred_at: occurred_at ?? b.start, tag, calendar })
  }
  const rangeResult = (a, b, tag, calendar = "explicit") => {
    const s = day(a.year, a.month, a.day)
    const e = day(b.year, b.month, b.day)
    if (e.end < s.start) return null
    return result({ start: s.start, endExcl: e.end + 1, precision: "range", occurred: s.iso, tag, calendar })
  }
  const monthResult = (y, m, tag, calendar = "natural") => {
    const b = monthBoundsInTz(y, m, event_tz)
    return result({ start: b.start, endExcl: b.end + 1, precision: "month", occurred: b.iso, tag, calendar })
  }

  // ── Explicit ranges: "12月1日到5日", "12月1号至12月5号", "1号到3号", "2026-12-01 到 2026-12-05", "Dec 1 to Dec 5", "Dec 1-5"
  {
    const zh = /(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:到|至|~|～|—|-)\s*(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]/.exec(src)
    if (zh) {
      const m1 = Number(zh[2])
      const y1 = zh[1] ? Number(zh[1]) : inferYearFor(base, m1)
      const m2 = zh[4] ? Number(zh[4]) : m1
      const y2 = m2 < m1 ? y1 + 1 : y1
      if (validDay(y1, m1, Number(zh[3])) && validDay(y2, m2, Number(zh[5]))) {
        const r = rangeResult({ year: y1, month: m1, day: Number(zh[3]) }, { year: y2, month: m2, day: Number(zh[5]) }, "explicit_range")
        if (r) return r
      }
    }
    const days = /(?<![\d月])(\d{1,2})\s*[号日]\s*(?:到|至|~|～|—|-)\s*(\d{1,2})\s*[号日]/.exec(src)
    if (days && validDay(base.year, base.month, Number(days[1])) && validDay(base.year, base.month, Number(days[2]))) {
      const r = rangeResult({ year: base.year, month: base.month, day: Number(days[1]) }, { year: base.year, month: base.month, day: Number(days[2]) }, "explicit_range")
      if (r) return r
    }
    const ymd2 = /\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*(?:到|至|~|～|—|to|-)\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b/i.exec(src)
    if (ymd2) {
      const a = { year: Number(ymd2[1]), month: Number(ymd2[2]), day: Number(ymd2[3]) }
      const b = { year: Number(ymd2[4]), month: Number(ymd2[5]), day: Number(ymd2[6]) }
      if (validDay(a.year, a.month, a.day) && validDay(b.year, b.month, b.day)) {
        const r = rangeResult(a, b, "explicit_range")
        if (r) return r
      }
    }
    const en = new RegExp(`\\b(?:from\\s+)?${EN_MONTH_RE}\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?\\s*(?:to|through|until|-|–)\\s*(?:${EN_MONTH_RE}\\.?\\s+)?(\\d{1,2})(?:st|nd|rd|th)?\\b`, "i").exec(src)
    if (en) {
      const m1 = EN_MONTHS[en[1].toLowerCase()]
      const m2 = en[3] ? EN_MONTHS[en[3].toLowerCase()] : m1
      const y1 = inferYearFor(base, m1)
      const y2 = m2 < m1 ? y1 + 1 : y1
      if (validDay(y1, m1, Number(en[2])) && validDay(y2, m2, Number(en[4]))) {
        const r = rangeResult({ year: y1, month: m1, day: Number(en[2]) }, { year: y2, month: m2, day: Number(en[4]) }, "explicit_range")
        if (r) return r
      }
    }
  }

  // ── Explicit days: "2026-12-03", "2026年12月3日", "12月3号", "Dec 3", "3 December", "3号" (this month)
  {
    const ymd = /\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b/.exec(src) ?? /(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?/.exec(src)
    if (ymd && validDay(Number(ymd[1]), Number(ymd[2]), Number(ymd[3]))) {
      return dayResult({ year: Number(ymd[1]), month: Number(ymd[2]), day: Number(ymd[3]) }, "explicit_day", { calendar: "explicit" })
    }
    const md = /(\d{1,2}|十[一二]?|[一二三四五六七八九])\s*月\s*(\d{1,2}|[一二三]?十[一二三四五六七八九]?|[一二三四五六七八九])\s*[日号]/.exec(src) ?? /(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})(?!\d)/.exec(src)
    if (md) {
      const m = parseCnInt(md[1])
      const d = parseCnInt(md[2])
      const y = inferYearFor(base, m)
      if (validDay(y, m, d)) return dayResult({ year: y, month: m, day: d }, "explicit_day", { calendar: "explicit" })
    }
    const en1 = new RegExp(`\\b${EN_MONTH_RE}\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?\\b`, "i").exec(src)
    const en2 = new RegExp(`\\b(\\d{1,2})(?:st|nd|rd|th)?\\s+(?:of\\s+)?${EN_MONTH_RE}\\b`, "i").exec(src)
    const en = en1 ? { m: EN_MONTHS[en1[1].toLowerCase()], d: Number(en1[2]) } : en2 ? { m: EN_MONTHS[en2[2].toLowerCase()], d: Number(en2[1]) } : null
    if (en && !(en1 && /^may$/i.test(en1[1]) && /\bmay\s+\d+\s*(?:%|percent|people|times)/i.test(src))) {
      const y = inferYearFor(base, en.m)
      if (validDay(y, en.m, en.d)) return dayResult({ year: y, month: en.m, day: en.d }, "explicit_day", { calendar: "explicit" })
    }
    const dom = /(?<![\d月年周第\-/.])(\d{1,2})\s*号(?![楼线店院房机码位])/.exec(src)
    if (dom && validDay(base.year, base.month, Number(dom[1]))) {
      const d = Number(dom[1])
      // "3号" said on the 1st means this month's 3rd if it is near, else last month's (a day well ahead of today is the past one).
      const t = d > base.day + 7 ? shiftMonth(base.year, base.month, -1) : { year: base.year, month: base.month }
      if (validDay(t.year, t.month, d)) return dayResult({ year: t.year, month: t.month, day: d }, "explicit_day_of_month", { calendar: "explicit" })
    }
  }

  // ── Rolling hours: "过去24小时", "最近3个小时", "past 24 hours", "in the last 6 hours"
  {
    const h = /(?:过去|最近|近)\s*(\d+|[一二两三四五六七八九十]+)\s*(?:个)?\s*小时|\b(?:past|last)\s+(\d+)\s+hours?\b/i.exec(src)
    if (h) {
      const n = parseCnInt(h[1] ?? h[2])
      if (n > 0 && n <= 24 * 31) return result({ start: anchorMs - n * 3_600_000, endExcl: anchorMs + 1, precision: "range", occurred_at: anchorMs - n * 3_600_000, tag: `rolling_${n}h`, calendar: "rolling" })
    }
  }

  // ── Natural single days (today / yesterday / the day before / 3 days ago / tomorrow), not inside other words
  const dayDeltaPatterns = [
    [/大前天|\b3 days ago\b/i, -3, "3_days_ago"],
    [/(?<![之以提从先目当])前天(?!气)|\bthe day before yesterday\b|\b2 days ago\b/i, -2, "day_before_yesterday"],
    [/昨天|昨晚|昨日|\byesterday\b|\blast night\b/i, -1, "yesterday"],
    [/今天|今晚|今日|今早|刚才|\btoday\b|\btonight\b|\bthis morning\b/i, 0, "today"],
    [/大后天/i, 3, "3_days_later"],
    [/(?<![之以然随最此过落])后天(?![气然])|\bday after tomorrow\b/i, 2, "day_after_tomorrow"],
    [/明天|明晚|明早|\btomorrow\b/i, 1, "tomorrow"],
  ]
  // "the day after tomorrow" contains "tomorrow": the longer phrase is tried first.
  const ordered = [dayDeltaPatterns[0], dayDeltaPatterns[1], dayDeltaPatterns[4], dayDeltaPatterns[5], dayDeltaPatterns[2], dayDeltaPatterns[3], dayDeltaPatterns[6]]
  for (const [re, delta, tag] of ordered) {
    if (re.test(src)) {
      const target = shiftDay(base.year, base.month, base.day, delta)
      return dayResult(target, tag, { occurred_at: delta === 0 ? anchorMs : null })
    }
  }

  // ── Last N natural days, today included: "最近3天", "过去七天", "近两天", "last 3 days", "past 7 days"
  {
    const n = /(?:最近|过去|近|这)\s*(\d+|[一二两三四五六七八九十]+)\s*天|\b(?:past|last)\s+(\d+)\s+days?\b/i.exec(src)
    if (n) {
      const k = parseCnInt(n[1] ?? n[2])
      if (k > 0 && k <= 366) {
        const first = shiftDay(base.year, base.month, base.day, -(k - 1))
        const s = day(first.year, first.month, first.day)
        const e = day(base.year, base.month, base.day)
        return result({ start: s.start, endExcl: e.end + 1, precision: "range", occurred: s.iso, tag: `last_${k}_days`, calendar: "natural" })
      }
    }
  }

  // ── Rolling week / month: "最近一周", "过去一个星期", "past week", "最近一个月", "过去一个月", "past month"
  {
    if (/(?:最近|过去|近)\s*(?:一|1)\s*(?:个)?\s*(?:周|星期|礼拜)|\b(?:the\s+)?past\s+week\b|\bin the last week\b/i.test(src))
      return result({ start: anchorMs - 7 * DAY_MS, endExcl: anchorMs + 1, precision: "range", occurred_at: anchorMs - 7 * DAY_MS, tag: "rolling_7d", calendar: "rolling" })
    if (/(?:最近|过去|近)\s*(?:一|1)\s*个\s*月|\b(?:the\s+)?past\s+month\b|\bin the last month\b/i.test(src))
      return result({ start: anchorMs - 30 * DAY_MS, endExcl: anchorMs + 1, precision: "range", occurred_at: anchorMs - 30 * DAY_MS, tag: "rolling_30d", calendar: "rolling" })
  }

  // "N天前 / N days ago"
  const nDaysAgo = src.match(/(\d+|[一二两三四五六七八九十]+)\s*天(?:以)?前|\b(\d+)\s+days?\s+ago\b/i)
  if (nDaysAgo) {
    const n = parseCnInt(nDaysAgo[1] ?? nDaysAgo[2])
    if (n && n > 0 && n <= 365) return dayResult(shiftDay(base.year, base.month, base.day, -n), "n_days_ago")
  }

  // ── Weekends: "上周末", "这周末", "下周末", "last weekend", "this weekend" → Saturday 00:00 to Monday 00:00
  const baseMonOffset = base.weekday === 0 ? -6 : 1 - base.weekday
  {
    const w = /(上上|上|这|本|下下|下)?\s*(?:个)?\s*(?:周末|礼拜天和礼拜六)|\b(last|this|next)\s+weekend\b/i.exec(src)
    if (w && !/每\s*(?:个)?\s*周末/.test(src)) {
      const mod = (w[1] ?? w[2] ?? "").toLowerCase()
      const delta = mod === "上上" ? -2 : mod === "上" || mod === "last" ? -1 : mod === "下下" ? 2 : mod === "下" || mod === "next" ? 1 : 0
      const sat = shiftDay(base.year, base.month, base.day, baseMonOffset + delta * 7 + 5)
      const sun = shiftDay(sat.year, sat.month, sat.day, 1)
      return rangeResult(sat, sun, delta === -1 ? "last_weekend" : delta === 1 ? "next_weekend" : delta === 0 ? "this_weekend" : `weekend_${delta}`, "natural")
    }
  }

  // ── A weekday in this/last/next week (Monday starts the week): "上周三", "上上周五", "下下周一", "周日", "星期天"
  for (const zhWd of src.matchAll(/(上+|这|本|下+)?\s*(?:个)?\s*(?:周|星期|礼拜)([一二三四五六日天])/g)) {
    const at = zhWd.index
    const next = src[at + zhWd[0].length] ?? ""
    const prev = src[at - 1] ?? ""
    const ch = zhWd[2]
    // Not a weekday: "每周一次", "一周一次", "这周天气", "周一下", "两周一起"
    if (prev === "每" || /[一二两三四五六七八九十几]/.test(prev) && !zhWd[1]) continue
    if (ch === "天" && /[气然下数]/.test(next)) continue
    if (ch === "一" && /[次下起共样直些点]/.test(next)) continue
    const mod = zhWd[1] ?? ""
    let weekDelta = 0
    if (/^上+$/.test(mod)) weekDelta = -mod.length
    else if (/^下+$/.test(mod)) weekDelta = mod.length
    const wd = ZH_WEEKDAY[ch]
    const wdFromMon = wd === 0 ? 6 : wd - 1
    return dayResult(shiftDay(base.year, base.month, base.day, baseMonOffset + weekDelta * 7 + wdFromMon), `zh_weekday:${mod || "this"}${ch}`)
  }
  const enWd = src.match(/\b(last|this|next)\s+(sunday|monday|tuesday|wednesday|thursday|friday|saturday|sun|mon|tue|wed|thu|fri|sat)\b/i)
  if (enWd) {
    const mod = enWd[1].toLowerCase()
    const wd = EN_WEEKDAY[enWd[2].toLowerCase()]
    const weekDelta = mod === "last" ? -1 : mod === "next" ? 1 : 0
    const wdFromMon = wd === 0 ? 6 : wd - 1
    return dayResult(shiftDay(base.year, base.month, base.day, baseMonOffset + weekDelta * 7 + wdFromMon), `en_weekday:${mod}_${enWd[2].toLowerCase()}`)
  }

  // ── Whole natural weeks: 上上周 / 上周 / 这周 / 下周 / 下下周, the week before last, last/this/next week
  {
    const w = /(上上个?(?:星期|礼拜|周)|\bthe week before last\b)|(上个?星期|上个?礼拜|上周|\blast week\b)|(这周|本周|这个?星期|这个?礼拜|\bthis week\b)|(下下个?(?:星期|礼拜|周))|(下周|下个?星期|下个?礼拜|\bnext week\b)/i.exec(src)
    if (w) {
      const weekDelta = w[1] ? -2 : w[2] ? -1 : w[3] ? 0 : w[4] ? 2 : 1
      const mon = shiftDay(base.year, base.month, base.day, baseMonOffset + weekDelta * 7)
      const sun = shiftDay(mon.year, mon.month, mon.day, 6)
      const tag = weekDelta === -1 ? "last_week" : weekDelta === 1 ? "next_week" : weekDelta === 0 ? "this_week" : weekDelta === -2 ? "week_before_last" : "week_after_next"
      return rangeResult(mon, sun, tag, "natural")
    }
  }

  // "N周前 / N周多前 / N weeks ago" -> range of that week (padded slightly earlier if "多")
  const nWeeksAgo = src.match(/(\d+|[一二两三四五六七八九十]+)\s*(?:个)?\s*(?:周|星期|礼拜)(多)?(?:以)?前|\b(\d+)\s+weeks?\s+ago\b/i)
  if (nWeeksAgo) {
    const n = parseCnInt(nWeeksAgo[1] ?? nWeeksAgo[3])
    const approxMore = Boolean(nWeeksAgo[2])
    if (n && n > 0 && n <= 52) {
      const mon = shiftDay(base.year, base.month, base.day, baseMonOffset - n * 7 - (approxMore ? 3 : 0))
      const sun = shiftDay(base.year, base.month, base.day, baseMonOffset - n * 7 + 6)
      return rangeResult(mon, sun, approxMore ? "n_weeks_approx_ago" : "n_weeks_ago", "natural")
    }
  }

  // "N个月前 / N months ago" -> that calendar month
  const nMonthsAgo = src.match(/(\d+|[一二两三四五六七八九十]+)\s*个\s*(?:多)?\s*月(?:以)?前|\b(\d+)\s+months?\s+ago\b/i)
  if (nMonthsAgo) {
    const n = parseCnInt(nMonthsAgo[1] ?? nMonthsAgo[2])
    if (n && n > 0 && n <= 120) {
      const ym = shiftMonth(base.year, base.month, -n)
      return monthResult(ym.year, ym.month, "n_months_ago")
    }
  }

  // Month relative: 上上个月 / 上个月 / 这个月 / 下个月 / last month / this month / next month
  const monthMatch = src.match(/(上上个?月|\bthe month before last\b)|(上个?月|\blast month\b)|(这个月|本月|\bthis month\b)|(下个?月|\bnext month\b)/i)
  if (monthMatch) {
    const delta = monthMatch[1] ? -2 : monthMatch[2] ? -1 : monthMatch[4] ? 1 : 0
    const ym = shiftMonth(base.year, base.month, delta)
    return monthResult(ym.year, ym.month, delta === -1 ? "last_month" : delta === 1 ? "next_month" : delta === 0 ? "this_month" : "month_before_last")
  }

  // Years: 今年 / 去年 / 前年 / 明年 / this year / last year
  const yearMatch = src.match(/(前年|\bthe year before last\b)|(去年|\blast year\b)|(今年|\bthis year\b)|(明年|\bnext year\b)/i)
  if (yearMatch) {
    const delta = yearMatch[1] ? -2 : yearMatch[2] ? -1 : yearMatch[4] ? 1 : 0
    const y = base.year + delta
    const s = zonedToEpoch(y, 1, 1, 0, 0, 0, 0, event_tz)
    const e = zonedToEpoch(y + 1, 1, 1, 0, 0, 0, 0, event_tz)
    return result({ start: s, endExcl: e, precision: "range", occurred: String(y), tag: delta === -1 ? "last_year" : delta === 0 ? "this_year" : delta === 1 ? "next_year" : "year_before_last" })
  }

  return null
}

/**
 * Location sensitivity classification for M1 Location Slot.
 * Distinguishes:
 *   - "exact_address": street numbers, apartments, unit/room/building numbers, coordinates, postal street lines
 *   - "temporary": hotels, airports, cafes, temporary stays/trips
 *   - "region": city, neighborhood, district, state/country (safe coarse location)
 */
const EXACT_ADDR_EN = /\b\d{1,5}\s+(?:[A-Z0-9][A-Za-z0-9.'-]*\s+){1,4}(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct|Way|Place|Pl|Circle|Cir|Parkway|Pkwy|Terrace|Ter)\.?\b(?:\s*(?:#|Apt|Unit|Ste|Suite)\s*[A-Za-z0-9-]+)?/i
const EXACT_ADDR_UNIT = /\b(?:apt|apartment|unit|suite|ste|room|rm)\s*#?\s*\d+[A-Za-z]?\b/i
const EXACT_ADDR_ZH = /(?:[\u4e00-\u9fff]{1,12}(?:路|街|巷|弄|道|胡同|大街|大道)\s*\d{1,5}\s*号(?:楼|院|弄|栋)?(?:\s*\d{1,4}\s*(?:号?楼|栋|单元|室|户|房))?|[\u4e00-\u9fff]{2,12}(?:小区|花园|公寓|大厦|广场|苑)\s*\d+\s*(?:号?楼|栋|座|单元)\s*\d+\s*(?:室|号|户|单元)?)/
const TEMP_LOCATION = /(?:住酒店|在酒店|宾馆|民宿|出差|旅游|度假|路过|机场|车站|高铁站|咖啡店|咖啡馆|星巴克|暂时在|临时在|呆几天|\bhotel\b|\bairbnb\b|\bairport\b|\bcafe\b|\btrip\b|\bvisiting\b|\btemporary\b|\bstaying at\b)/i
const COARSE_LOCATION_CUE = /(?:住|住在|常住|搬到|搬去|所在|城市|位置|location|address|city|live in|lives in|living in|staying in|based in|from)/i

export function classifyLocation(text, slot = null) {
  const s = String(text ?? "").trim()
  if (!s) return { isLocation: false, tier: null }
  const isLocSlot = typeof slot === "string" && /(?:location|city|address|home|residence|travel)/i.test(slot)
  if (EXACT_ADDR_EN.test(s) || EXACT_ADDR_UNIT.test(s) || EXACT_ADDR_ZH.test(s)) {
    return { isLocation: true, tier: "exact_address" }
  }
  if (TEMP_LOCATION.test(s)) {
    return { isLocation: true, tier: "temporary" }
  }
  if (isLocSlot || COARSE_LOCATION_CUE.test(s)) {
    return { isLocation: true, tier: "region" }
  }
  return { isLocation: false, tier: null }
}

/**
 * Policy gate for location writes:
 * - "exact_address" MUST NOT be persisted from background extraction or without explicit consent + purpose.
 * - Even when persisted with consent, `inject_default` MUST be false.
 */
export function evaluateLocationGate({ text, slot = null, tier = null, provenance = "user_asserted", consent = false, purpose = null, source = null } = {}) {
  const observed = classifyLocation(text, slot)
  const detected = observed.tier === "exact_address" || !LOCATION_TIERS.has(tier) ? observed : { isLocation: true, tier }
  if (!detected.isLocation) {
    return { allowed: true, location_tier: null, location_consent: 0, inject_default: true, reason: null }
  }
  if (detected.tier === "exact_address") {
    const inferred = provenance === "model_inferred" || provenance === "observed"
    if (inferred || !consent || !purpose || !source) {
      return {
        allowed: false,
        location_tier: "exact_address",
        location_consent: 0,
        inject_default: false,
        reason: inferred ? "exact_address_no_auto_inferred" : "exact_address_requires_explicit_consent",
      }
    }
    return {
      allowed: true,
      location_tier: "exact_address",
      location_consent: 1,
      inject_default: false,
      reason: null,
    }
  }
  return {
    allowed: true,
    location_tier: detected.tier,
    location_consent: consent ? 1 : 0,
    inject_default: detected.tier === "region",
    reason: null,
  }
}

/** Point-in-time (`as_of`) filter preventing future information leakage. */
export function visibleAsOf(record, asOfMs) {
  if (!record || !Number.isFinite(asOfMs)) return true
  const rec = record.recorded_at ?? record.valid_from ?? 0
  if (rec > asOfMs) return false
  if (record.occurred_at != null && record.occurred_at > asOfMs) return false
  return true
}

// ───────────────────────── Thread state machine (Temporal State Engine, M4) ─────────────────────────
// A thread's state is a deterministic fold over its events, never what the model says the state is now. The model only
// extracts an event (what was said, its transition word, its time words); this decides what is true when.
//
//   statuses      open, in_progress, paused, completed, cancelled, superseded, unknown (contradiction pending); stale is a flag
//                 over open/in_progress/paused (no news for a while), never a change of state; an event can be "corrected".
//   order         by valid time (occurred_at / event_start_at), then the turn order within one conversation, then recorded_at,
//                 then id — never insertion order: a message about last week read today does not override today's state.
//   transitions   opened → open; progress / in_progress / resumed → in_progress; paused → paused; reopened → open (a new
//                 branch after an end); completed / cancelled / superseded end it; note changes nothing.
//   after an end  only opened / reopened / resumed start it again; a "progress" said after the end is kept as a pending
//                 contradiction (the state stays ended) — no silent reopening.
//   inference     an observed (inferred) event never ends a thread nor overrides an explicit state: it is kept as pending.
//   correction    an event with `supersedes` (or transition "corrected") is the user correcting an earlier event: the earlier
//                 one is dropped from the fold (status corrected) and the correction's own transition applies ("corrected"
//                 alone means: back to the state before the corrected event). A user correction always beats an inference.
//   conflict      two explicit endings that disagree (completed vs cancelled …) whose time windows overlap and that come from
//                 different conversations: the thread is "unknown" with both ids pending, until a later event settles it.
//   no news       is not completion: silence never changes the state.

export const THREAD_STATUSES = ["open", "in_progress", "paused", "completed", "cancelled", "superseded", "unknown", "stale"]
export const THREAD_TRANSITIONS = ["opened", "progress", "in_progress", "paused", "resumed", "reopened", "completed", "cancelled", "superseded", "corrected", "note"]
export const LIVE_THREAD_STATUSES = ["open", "in_progress", "stale"]
const TERMINAL = new Set(["completed", "cancelled", "superseded"])
const TRANSITION_STATUS = { opened: "open", progress: "in_progress", in_progress: "in_progress", resumed: "in_progress", reopened: "open", paused: "paused", completed: "completed", cancelled: "cancelled", superseded: "superseded" }

/** The order of events in valid time (see above). */
export function compareEvents(a, b) {
  const ta = a.event_start_at ?? a.occurred_at ?? 0
  const tb = b.event_start_at ?? b.occurred_at ?? 0
  if (ta !== tb) {
    // Two events in one conversation keep the turn order even when one has a coarser date.
    if (a.session_id && a.session_id === b.session_id && a.seq != null && b.seq != null && (a.occurred_at ?? 0) === (b.occurred_at ?? 0)) return a.seq - b.seq
    return ta - tb
  }
  if (a.session_id && a.session_id === b.session_id && a.seq != null && b.seq != null && a.seq !== b.seq) return a.seq - b.seq
  return (a.recorded_at ?? 0) - (b.recorded_at ?? 0) || String(a.id ?? "").localeCompare(String(b.id ?? ""))
}

const windowOf = (e) => {
  const s = e.event_start_at ?? e.occurred_at ?? 0
  const end = e.event_end_at != null ? e.event_end_at + 1 : s + 1
  return [s, Math.max(end, s + 1)]
}
const overlaps = (a, b) => {
  const [as, ae] = windowOf(a)
  const [bs, be] = windowOf(b)
  return as < be && bs < ae
}

/**
 * Fold a thread's events into its state.
 *   validAt  — what was true at that time (events that happened by then, as known now)
 *   knownAt  — what the memory knew at that time (events recorded by then); both together: "as of" then, as known then.
 * Returns { status, head, chain: [{event, status, valid_from, valid_to}], corrected: [ids], pending: [{kind, ids}], notes,
 *           first_at, last_at }.
 */
export function foldThreadState(events, { validAt = null, knownAt = null } = {}) {
  const live = (events ?? []).filter(
    (e) =>
      e &&
      !["retracted", "forgotten"].includes(e.status) &&
      (!Number.isFinite(knownAt) || (e.recorded_at ?? 0) <= knownAt) &&
      (!Number.isFinite(validAt) || (e.event_start_at ?? e.occurred_at ?? 0) <= validAt),
  )
  const sorted = [...live].sort(compareEvents)
  // Corrections first: what they take back is out of the fold.
  const corrected = new Set()
  for (const e of sorted) {
    if (e.supersedes) corrected.add(e.supersedes)
    else if (e.transition === "corrected") {
      const prev = [...sorted.slice(0, sorted.indexOf(e))].reverse().find((p) => TRANSITION_STATUS[p.transition] && !corrected.has(p.id))
      if (prev) corrected.add(prev.id)
    }
  }
  let status = null
  let head = null
  let explicitSet = false
  const chain = []
  const pending = []
  const notes = []
  const terminals = []
  for (const e of sorted) {
    if (corrected.has(e.id)) continue
    const target = TRANSITION_STATUS[e.transition] ?? null
    if (!target) {
      // note, or a bare correction (its effect was taking the corrected event out)
      notes.push(e)
      if (e.transition === "corrected") head = head ?? e
      continue
    }
    const observed = e.evidence_type === "observed"
    if (observed && (TERMINAL.has(target) || (explicitSet && status !== target))) {
      pending.push({ kind: "inferred_change", ids: [e.id], to: target })
      continue
    }
    if (status && TERMINAL.has(status) && !["opened", "reopened", "resumed"].includes(e.transition)) {
      if (!TERMINAL.has(target)) {
        pending.push({ kind: "progress_after_end", ids: [e.id], to: target, from: status })
        continue
      }
    }
    if (TERMINAL.has(target)) {
      const clash = terminals.find((t) => TRANSITION_STATUS[t.transition] !== target && overlaps(t, e) && t.session_id !== e.session_id)
      if (clash) pending.push({ kind: "conflicting_end", ids: [clash.id, e.id], to: [TRANSITION_STATUS[clash.transition], target] })
      terminals.push(e)
    }
    if (chain.length) chain.at(-1).valid_to = e.event_start_at ?? e.occurred_at
    chain.push({ event: e, status: target, valid_from: e.event_start_at ?? e.occurred_at, valid_to: null })
    status = target
    head = e
    if (!observed) explicitSet = true
  }
  // An open contradiction about how it ended: unknown, until an event after both settles it.
  const conflict = pending.filter((p) => p.kind === "conflicting_end").at(-1)
  if (conflict) {
    const last = chain.at(-1)
    const byId = (id) => sorted.find((x) => x.id === id)
    const settled = last && !conflict.ids.includes(last.event.id) && conflict.ids.every((id) => compareEvents(last.event, byId(id)) > 0)
    if (!settled) status = "unknown"
    else conflict.settled_by = last.event.id
  }
  if (!head && notes.length) head = notes.at(-1)
  const timed = sorted.filter((e) => !corrected.has(e.id))
  return {
    status: status ?? (notes.length ? "open" : null),
    head: chain.at(-1)?.event ?? head,
    chain,
    corrected: [...corrected],
    pending,
    notes,
    first_at: timed[0]?.occurred_at ?? null,
    last_at: timed.at(-1)?.occurred_at ?? null,
  }
}

/** Whether a thread with this status and last event is stale at `nowMs` (no news for staleDays). Stale is a flag, not a state. */
export function isStale(status, lastEventAt, nowMs, staleDays = 14) {
  return ["open", "in_progress", "paused"].includes(status) && Number.isFinite(lastEventAt) && nowMs - lastEventAt > staleDays * 86_400_000
}

/** How a record's time relates to a query window [start, endExclusive): "in", "adjacent" (within `adjacentMs`), "out", "unknown". */
export function windowRelation(record, window, { adjacentMs = null } = {}) {
  if (!window || window.event_start_at == null) return "unknown"
  const ws = window.event_start_at
  const we = window.end_exclusive ?? (window.event_end_at != null ? window.event_end_at + 1 : null)
  if (we == null) return "unknown"
  const rs = record.event_start_at ?? record.started_at ?? record.occurred_at ?? record.valid_from ?? record.recorded_at ?? record.at
  if (rs == null) return "unknown"
  const re = record.event_end_at != null ? record.event_end_at + 1 : record.ended_at != null ? record.ended_at + 1 : rs + 1
  if (rs < we && ws < re) return "in"
  const pad = adjacentMs ?? (window.date_precision === "day" ? DAY_MS : 3 * DAY_MS)
  if (rs < we + pad && ws - pad < re) return "adjacent"
  return "out"
}
