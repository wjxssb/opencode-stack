// Exact values the user sets, read from their own words without a model (cognitive Memory, 2026-12-10).
//
// The isolated run of 2026-12-09 (M4) kept "时间用 mm:ss.s" but not "验收线是 OCR 至少 15/16" from the same message: the model
// chose. A value the user sets is the kind of memory that must be exact, so it is also read here, by rule, from the user's
// clause itself: a key, a setting word and a value with a digit or a format in it. Each becomes a fact with a slot of its own
// (`value.<key>`), so the store's slot lifecycle applies: one value in force per key and scope, the earlier ones history, a
// correction replaces, forget and privacy as for every fact. Only what is plainly a setting is read; anything else is left to
// the model.

import { learningText, separateValues } from "./split.mjs"
import { volatile } from "./extract.mjs"

/** Words that set a value: "定为", "设为", "改成", "统一用", "至少", "is", "should be". The first one followed closely by a value counts. */
const SET = /定为|定成|设为|设成|设置为|改为|改成|换成|调为|调成|统一(?:用|为|成)|一律(?:用|为|是)?|规定为|应该?是|必须是?|标准是|是|为|：|:|=|\bshould be\b|\bmust be\b|\bis set to\b|\bto be\b|\bis\b|\bare\b|\bto\b/giu
/** A value: a number with what follows it (a fraction, a unit, a frame), or a time format ("mm:ss.s"). */
// The unit goes with it whole (review of 75e468e, D7: "48kHz" was kept as 48, "5000 元" as 5000): a CJK unit word, or a run of
// Latin letters right after the number.
const VALUE = /(?:第\s*)?(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:[./:：x×]\d+)*(?:\s*(?:%|‰|帧|秒|毫秒|微秒|分钟|小时|天|周|个月|月|年|次|个|条|行|页|字|字节|人|倍|度|元|块|美元|万|千|百|[A-Za-z]{1,5}(?![A-Za-z])))?|\b[hms]{1,2}:[ms]{2}(?:[:.]s+)?\b/iu
/** Qualifier words that may stand between the setting word and the value ("OCR 至少 15/16", "整秒 mm:ss"). */
const NEAR = 14
// A clause with the mark that ends it: "The threshold is 0.9?" asks, it sets nothing (Codex round 25 on #101).
// An ASCII period ends a sentence only before a space or the end ("0.9. The budget…"): a decimal point, a version or a
// path's dot is inside a value (Codex round 28 on #101: two English settings became one key).
const CLAUSE = /(?:[^。！？!?；;\n.]|\.(?!\s|$))+(?:[。！？!?；;\n]|\.(?=\s|$))?/g
/** A comma between parts of a clause, not one grouping a number's digits ("5,000"). */
const PART = /，|(?<!\d),|,(?!\d{3}(?!\d))/
/** A key that names passing state, not a setting: today's run, a version, a port, a process; or private identifiers. */
const PASSING = /结果|跑出来|跑出|测出|测得|实测|实际|得分|分数|跑分|上一轮|上次|\bresults?\b|\bscored?\b|\bmeasured\b|\bgot\b|版本|version|端口|port|pid|进程|process|今天|昨天|刚才|现在|这次|本次|当前|目前|today|yesterday|now|currently|this time|电话|手机号|身份证|卡号|密码|password|地址|address|岁|age|觉得|认为|感觉|估计|大概|\bthink\b|\bfeel\b|\bguess\b/i
/** Words that say an example or a question follows, not a setting. */
const EXAMPLE = /^\s*(?:比如|例如|譬如|举例|e\.g\.|for example|such as|like)/i
/** Leading words of a key that say nothing about it. */
const LEAD = /^(?:(?:然后|另外|补充|更正一下|更正|还有|并且|而且|以及|和|跟|与|那|这个|那个|该|本|我的|我们的|我(?:要|想|希望|需要)?|希望|请|麻烦|要|把|将|让|用户的?|报告里的?|i (?:want|need|would like|'d like)|please|let|the|and|also|my|our)\s*)+/iu
/** Endings of a key that say nothing of which setting it is ("时间格式" and "时间" are one key). */
// Not a lone 值: "阈值" is a word of its own (review of 75e468e, D7: "阈值是 0.85" lost its key).
const TAIL = /(?:的)?(?:格式|设置|参数|取值|数值|要求|规定)$|的值$/u
/** Words that make a clause something other than the user setting a value (review of 75e468e, D7). */
// A hypothesis or a condition; another person's words; the user's own life rather than a setting.
const NOT_A_SETTING = /假设|假如|如果|要是|万一|设想|\bif\b|\bsuppose\b|\bassum(?:e|ing)\b|\bwhat if\b|(?:同事|老板|领导|客户|别人|有人|他们?|她们?|对方)[^，,。]{0,6}(?:说|讲|提到|认为|觉得)|听说|据说|\b(?:he|she|they|someone|people) (?:said|says|told|think)\b/i
const PERSONAL = /^\s*(?:我的|我(?:女儿|儿子|老婆|妻子|丈夫|老公|孩子|爸爸?|妈妈?|父亲|母亲|家)|\bmy (?:daughter|son|wife|husband|kid|child|mom|dad|mother|father|birthday|age)\b)/i
/** A negation right before the setting word: "验收线不是 15/16" says what it is not. */
const NEGATED = /(?:不|没|非|并非|未|别|并不)\s*$|\b(?:not|n't|never)\s*$/i
/**
 * A negation between the setting word and the value: "The threshold is not 0.9" says what it is not (Codex round 23 on
 * #101). Only whole negations in Chinese: "不低于 0.9" is a bound, and a setting.
 */
const NEGATED_AFTER = /\b(?:not|never|no longer)\b|n't\b|不是|并非|并不是|没有|不再/i
/** An English preposition between the setting word and the value marks a time or a place, not a setting ("is at 3 pm"). */
const PLACED = /\b(?:at|on|in|by|around|before|after|until|from)\b(?!\s+(?:least|most))/i

/** The normalised key of a setting: its last noun phrase (after the last 的), words only, lower case, the project's name out. */
export function valueKey(key, project = null) {
  let k = String(key ?? "").normalize("NFKC").toLowerCase()
  if (project) k = k.replace(new RegExp(String(project).split("").map((c) => c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("[\\s\\-_]*"), "gi"), " ")
  k = k.replace(LEAD, "").trim()
  if (k.includes("的")) k = k.slice(k.lastIndexOf("的") + 1)
  k = k.replace(TAIL, "").replace(/^the\s+/i, "").replace(/[^\p{L}\p{N}]+/gu, "")
  return k.length >= 2 && k.length <= 24 && !/^\d+$/.test(k) ? k : null
}

/** One part of a clause (between commas): {key, shown, value} or null. */
function settingOf(part, project) {
  if (EXAMPLE.test(part)) return null
  const plain = part.replace(/[（(][^）)]*[）)]/g, " ")
  for (const m of plain.matchAll(SET)) {
    const rest = plain.slice(m.index + m[0].length)
    const v = VALUE.exec(rest)
    if (!v || v.index > NEAR) continue
    if (NEGATED.test(plain.slice(0, m.index)) || NEGATED_AFTER.test(rest.slice(0, v.index)) || PLACED.test(rest.slice(0, v.index))) continue
    // Another setting word between this one and the value is the one that sets it ("X：时间格式改成 mm:ss": 改成, not "：").
    if (new RegExp(SET.source, "iu").test(rest.slice(0, v.index))) continue
    const before = plain.slice(0, m.index)
    const head = before.slice(Math.max(before.lastIndexOf("："), before.lastIndexOf(":")) + 1).trim()
    if (!head || PASSING.test(head) || PERSONAL.test(head) || /^(?:set|let|make)\b/i.test(head) && !/\bto\b/i.test(m[0])) continue
    const key = valueKey(head.replace(/^(?:set|let|make)\s+/i, ""), project)
    if (!key) continue
    // The value runs on over the rest of its own token, the letters, digits and joiners right after the number (F-1 soak,
    // 2026-12-11: 「输出目录是 garnet5-out」 was kept as "garnet5", and the agent answered with it).
    const end = v.index + v[0].length + (rest.slice(v.index + v[0].length).match(/^[A-Za-z0-9_./-]*[A-Za-z0-9_]/)?.[0].length ?? 0)
    const value = rest.slice(0, end).replace(/\s+/g, " ").trim()
    // The value ends the part ("是 3 个里最好的" is no setting): at most a short word after it, or "for this repo".
    const after = rest.slice(end).trim()
    if (after.replace(/[^\p{L}\p{N}]/gu, "").length > 4 && !/^(?:for|in|on) (?:this|the|our) (?:repo(?:sitory)?|project|codebase)\b/i.test(after)) continue
    // A setting word that is only part of the key's own words ("是" inside a sentence about something else) gives no value.
    const words = head.replace(LEAD, "").trim()
    const noun = words.includes("的") ? words.slice(words.lastIndexOf("的") + 1).trim() : words
    // "时间统一用 mm:ss.s 格式": the kind of value said after it belongs to what is shown ("时间格式"), not to the key.
    const kind = after.match(/^(格式|单位|format|units?)\b|^(格式|单位)/i)
    const said = kind ? (kind[1] ?? kind[2]) : ""
    return { key, shown: said && !noun.endsWith(said) ? `${noun}${/[\u3400-\u9fff]/.test(said) ? "" : " "}${said}` : noun, value }
  }
  return null
}

/**
 * The settings in a user's message: [{key, shown, value, quote}]. `project`: the project's name, left out of the key. A
 * question, passing state, an example, or a value of the past ("以前是", "used to be") gives none.
 */
export function settingsIn(text, project = null, ownerOf = clauseOwner) {
  const out = []
  for (const [ended] of String(text ?? "").matchAll(CLAUSE)) {
    const clause = ended.replace(/[。！？!?；;\n.]$/, "").trim()
    if (/[?？]/.test(ended) || /吗\s*$|么\s*$/.test(clause) || /以前|之前是|原来是|曾经|used to|previously/i.test(clause) || NOT_A_SETTING.test(clause) || volatile(clause)) continue
    // Whose setting a clause is, it says itself ("Heron-J 的验收线是…"); else the message's project (Codex round 8 on #101:
    // two projects' values for one key in one message both went to the first project).
    const owner = ownerOf?.(clause) ?? project
    const independent = separateValues(clause)
    for (const part of clause.split(PART)) {
      // ...and each part of it, when it names its own ("Canary-K 的阈值是 0.9，Heron-J 的阈值是 0.8": Heron-J's value went to
      // Canary-K and replaced its own: Codex round 37 on #101); the clause's owner otherwise.
      const own = ownerOf?.(part)
      const s = settingOf(part, own ?? owner)
      if (s) out.push({ ...s, project: own ?? owner, quote: (independent || (own && own !== owner) ? part : clause).trim().slice(0, 200) })
    }
  }
  // One value per project and key per message: the last one said (a message that corrects itself ends with what holds).
  return [...new Map(out.map((s) => [`${s.project ? projectSlot(s.project) : ""}\u0000${s.key}`, s])).values()]
}

/** A code-like project name a clause gives its setting to ("Heron-J 的验收线", "代号 Canary-K"), or null. */
export function clauseOwner(clause) {
  const named = declaredProject(clause)
  if (named) return named
  for (const m of String(clause ?? "").matchAll(/(?<![A-Za-z0-9._-])([A-Za-z][A-Za-z0-9._-]*[A-Za-z0-9])\s*的/g))
    if (/[0-9._-]/.test(m[1]) && !/^v\d+(?:\.\d+)*$/i.test(m[1])) return m[1]
  return null
}

/**
 * Proposals for the settings in a batch's user turns, in the shape the model's facts come in, so the same gates (check)
 * apply to them: each with its slot, the user's clause as evidence. `projectFor(text)`: the project the words are about
 * (the one they name, else the folder's), or null.
 */
export function valueProposals(turns, { projectFor = () => null, labelFor = () => null, home = null, slotProjects = [] } = {}) {
  // A project that already has settings of its own in this folder (value.<key>@<project>), named again as the user wrote it
  // ("更正一下 Canary-K：…"): its corrections go to its own slots.
  const owners = new Set(slotProjects.filter((p) => p.length >= 3))
  const ownerIn = (text) => {
    for (const m of String(text ?? "").matchAll(/[\p{L}\p{N}][\p{L}\p{N}._-]*[\p{L}\p{N}]/gu)) if (owners.has(projectSlot(m[0]))) return m[0]
    return null
  }
  const facts = []
  // The project the user named in this conversation ("测试项目，代号 Canary-K"): the label of the values said after it, also
  // in messages that do not repeat the name. The scope stays the one memory knows (else the folder's): a name memory does
  // not know yet must not hide the value from the next conversation in the same folder (scratch run 2026-12-10).
  let declared = null
  for (const turn of turns) {
    if (turn.role !== "user") continue
    const text = learningText(turn.text)
    const known = projectFor(text)
    declared = declaredProject(text) ?? declared
    const scopeProject = known ?? home
    // The label: else a project memory knows by name that the words name ("更正一下 Canary-K：…"), before the folder's name
    // (round 10, 2026-12-11: "workspace 的验收线" was found by no query about Canary-K). The scope stays as above.
    const project = known ?? declared ?? labelFor(text) ?? ownerIn(text) ?? home
    for (const s of settingsIn(text, project)) {
      const own = s.project ?? project
      const zh = /[\u3400-\u9fff]/.test(s.quote)
      facts.push({
        kind: "fact",
        section: "work",
        memory_type: "semantic",
        volatility: "stable",
        provenance: "user_asserted",
        certainty: "stated",
        confidence: 0.9,
        // A named project that is not the scope's own (two projects talked about in one folder share its scope) keeps its own
        // slot, so one project's setting does not replace the other's (Codex round 5 on #101). Visibility stays the folder's.
        slot: own && own !== scopeProject ? `value.${s.key}@${projectSlot(own)}` : `value.${s.key}`,
        scope: scopeProject ? `project:${scopeProject}` : "global",
        text: zh ? `${own ? `${own} 的` : "用户设定的"}${s.shown}：${s.value}` : `${own ? `${own}: ` : "The user's "}${s.shown}: ${s.value}`,
        evidence: [{ seq: turn.seq, quote: s.quote }],
        entities: [],
        relations: [],
      })
    }
  }
  return facts
}

/** A project name as a slot suffix: the same name however it is written. */
export const projectSlot = (name) => String(name).normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "")

/**
 * A project the user names in their own words: "测试项目，代号 Canary-K", "项目叫 Atlas", "a project called Atlas", or a
 * code-like name ("Canary-K", "web-2") followed by 项目 / project. Null when none.
 */
export function declaredProject(text) {
  const t = String(text ?? "")
  const name = "([A-Za-z0-9][A-Za-z0-9._-]{0,30}[A-Za-z0-9]|[A-Za-z0-9])"
  // After 项目, a name only with a naming word, or one shaped like a code name (letters with a digit or "-"/"_"/"."), never a
  // number, a version or a word before a unit (review of 75e468e, D8: "这个项目 3 天后上线" named a project "3").
  const marked = t.match(new RegExp(`项目[，,：:\\s]*(?:的)?(?:代号|代码名|名字|名称)(?:是|叫做?|为)?\\s*[「“"']?${name}`)) ??
    t.match(new RegExp(`项目(?:的)?(?:叫做?|名为)\\s*[「“"']?${name}`))
  const bare = t.match(new RegExp(`项目[，,：:\\s]*(?:是|为)?\\s*[「“"']?${name}(?![A-Za-z0-9._-])(?!\\s*(?:天|年|月|周|日|号|个|小时|分钟|秒|%|版|期))`))
  const codeLike = (n) => /[A-Za-z]/.test(n) && /[0-9._-]/.test(n) && !/^v\d+(?:\.\d+)*$/i.test(n)
  // In English likewise: "a project called/named Atlas", "codename Atlas", or "project Canary-K" with a code-like name; never
  // the word after "the project is" ("The project is ready." named a project "ready": Codex round 32 on #101).
  const english =
    t.match(new RegExp(`(?:project|codename)\\s+(?:is\\s+)?(?:called|named)\\s+["']?${name}`, "i")) ??
    t.match(new RegExp(`codename\\s+(?:is\\s+)?["']?${name}`, "i"))
  const englishBare = t.match(new RegExp(`project\\s+(?:is\\s+)?["']?${name}(?![A-Za-z0-9._-])`, "i"))
  const said =
    marked ?? (bare && codeLike(bare[1]) ? bare : null) ??
    english ?? (englishBare && codeLike(englishBare[1]) ? englishBare : null) ??
    // a whole code-like word right before 项目/project (the shape check covers every form of the name, a single
    // character too: "The project" named a project "e")
    t.match(new RegExp(`(?<![A-Za-z0-9._-])(?=[A-Za-z0-9._-]*[-_.0-9])${name}\\s*(?:项目|project)`, "i"))
  const found = said?.[1]
  if (!found || /^(?:the|a|an|this|that|it|is)$/i.test(found)) return null
  return found
}
