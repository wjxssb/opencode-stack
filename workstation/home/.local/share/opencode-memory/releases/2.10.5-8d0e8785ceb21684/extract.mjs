// From a conversation to memories. A model reads the user's own messages (the assistant's words only as context) and proposes
// facts about the user; code keeps only those whose quote is really in the message it names (the grounding gate), drops what
// must never be kept (secrets, identity numbers) and what is sensitive unless the user allowed that section, and reconciles
// each with what is known: the same again, an update that supersedes the old fact (kept as history), a fact that holds only
// under a condition, or a contradiction to ask the user about.

import { holdOver, joinSources } from "./recall.mjs"
import { KINDS, SECTIONS, SPECIAL, specialAllowed, expired, namesProject, CORRECTING } from "./store.mjs"
export { CORRECTING }
import { match } from "./segment.mjs"
import { retentionDenied, ofTurn, forScreen, fromScreen } from "./sessions.mjs"
import { canonicalProject, canonicalScope, namedProjectScope, projectNamedIn, projectOf, scopeOf } from "./scope.mjs"
import { valueProposals } from "./values.mjs"
import { learningText, ratifiedPair, separateValues, quoteKey, slotShaped, whole as wholeWords } from "./split.mjs"
export { projectOf, scopeOf } from "./scope.mjs"
import { DEFAULT_TZ, classifyLocation, evaluateLocationGate, normalizeTimezone, resolveTemporal } from "./temporal.mjs"
import { linkSessionAffectsToThreads } from "./consolidation.mjs"
import { errorLine } from "./llm.mjs"

export const PROMPT_VERSION = "extract-v5"
/** The gates a candidate waits behind because none of the user's words carry it; their own words open them (reconcile's absorb, promote). */
const UNGROUNDED = ["unbacked", "not_ratified"]
/** A clause about the assistant's memory or this conversation's record (what it holds, lacks, must be told again), not the user. */
export const ABOUT_MEMORY = new RegExp(
  "(?:助手|模型|AI|记忆|记录|笔记)[^。；;，,\\n]{0,12}(?:中|里|内)?(?:没有|缺少|缺失|未记录|没记录|查不到|找不到)|" +
    "(?:没有?|未)(?:查到|找到|记下|记录)(?:相关|这|那|具体)?[^。；;，,\\n]{0,6}(?:记录|记忆|内容|数值)|(?:记录|记忆|笔记)(?:里|中|内)?(?:查不到|找不到|没有)|" +
    "(?:需|需要|待|请)(?:用户)?(?:再次|重新|再)(?:说明|告知|提供|确认)|" +
    "记忆缺失|(?:仍|尚|还)未(?:给出|说明|提供|告知)|" +
    String.raw`\b(?:the )?(?:assistant|model)\b[^.;,\n]{0,30}\b(?:has no|lacks|does not (?:have|remember|hold)|doesn'?t (?:have|remember)|cannot find|has no record)\b|` +
    String.raw`\b(?:the|your|its) memory (?:has no|lacks|does not (?:have|hold))\b|\bnot (?:yet )?(?:in|stored in) (?:the )?memory\b|` +
    String.raw`\b(?:couldn'?t|could not|can'?t|cannot|didn'?t|did not) find\b[^.;\n]{0,40}\b(?:in )?(?:my|the|its) (?:notes|records?|memory)\b`,
  "i",
)
/**
 * A fact with its clauses about memory itself cut out (M3, isolated run of 2026-12-09), or null when nothing of the user's is
 * left: "验收线定为 OCR 16/16，即此前记忆缺失的验收线标准" keeps "验收线定为 OCR 16/16"; "…但助手记忆中没有…" alone goes.
 */
export function withoutMemoryTalk(text) {
  const t = String(text ?? "")
  if (!ABOUT_MEMORY.test(t)) return t
  const parts = t.split(/(?<=[，,；;。])|(?=[（(])|(?<=[）)])/)
  const kept = parts.filter((part) => !ABOUT_MEMORY.test(part)).join("").replace(/^[，,；;\s]+|[，,；;。.\s]+$/g, "")
  const rest = kept.replace(/[（(][）)]/g, "").replace(/[，,；;。.\s]+$/, "").trim()
  return rest.replace(/[^\p{L}\p{N}]/gu, "").length >= 8 ? rest + (/[\u3400-\u9fff]/.test(rest) ? "。" : ".") : null
}
/**
 * Whether the sentence a quote stands in asks what the user said or set before ("我之前定过部署窗口吗？", "what did I set for…?"):
 * a question, and about the past of the conversation with memory.
 */
export function recallQuestion(text, quote) {
  const t = String(text ?? "")
  const at = find(t, quote)
  if (at < 0) return false
  let to = at + String(quote ?? "").trim().length
  while (to < t.length && !/[。！!；;\n]/.test(t[to]) && !/[？?]/.test(t[to - 1] ?? "")) to++
  let from = at
  while (from > 0 && !/[。！？!?；;\n]/.test(t[from - 1])) from--
  const sentence = t.slice(from, to + 1)
  const asks = /[？?]|吗|呢|什么|多少|哪(?:个|些|天|里)?|几|是否|有没有|\b(?:what|which|when|did i|have i|do you (?:know|remember))\b/i.test(sentence)
  // What the user set or told before, not their past at large ("以前我用 vim，现在换成什么好？" is a question of today).
  const before = /(?:定|说|讲|提|设|给|告诉|交代|约定|规定|写)过|还?记得|\bremember\b|\b(?:did|have) i (?:set|say|said|tell|told|mention|mentioned|decide|decided)\b|\bwhat (?:did|had) i\b/i.test(sentence)
  return asks && before
}
/** Gates a correction of a value in force does not wait behind: it takes the standing of the value it corrects. */
const CORRECTS = ["no_standing_cue", "single_session"]
const plainText = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "")
/** Whether the user's own words behind a fact correct something: its user quotes, or the sentence check() read around them. */
export const correctsInWords = (fact) =>
  fact.corrects_in_words === true || (fact.evidence ?? []).some((e) => e.role !== "assistant" && CORRECTING.test(String(e.quote ?? "")))
/** A value as the user names it in a correction: a number with its unit or frame ("886 秒", "第 3460 帧", "v8.13.9", "15/16"),
 *  else one word without punctuation ("叶砚", "maple7-out"). */
const OLD_VALUE = String.raw`(?:第\s*)?[A-Za-z]{0,3}\d[\w.\-:/×]*(?:\s?(?:毫秒|秒|帧|分钟|小时|天|周|个月|个|次|条|行|页|人|倍|度|元|%|seconds?|secs?|frames?|ms|px|minutes?|hours?|days?))?|[^\s，,。；;：:！!？?、的了「」"'“”()（）]{1,24}`
const OLD_PATTERNS = [
  // 从 A 改为 B · 由 A 换成 B
  new RegExp(String.raw`(?:从|由)\s*(${OLD_VALUE})\s*(?:改为|改成|改到|换成|换为|调为|调成|调到|调整为|变为|变成|降到|提到|升到)`, "gu"),
  // 不用 A 了 · 不再是 A 了
  new RegExp(String.raw`不(?:再)?(?:用|要|是)\s*(${OLD_VALUE})\s*了`, "gu"),
  // 原来的 A 作废 · 此前的 A 不用了 · A 作废
  new RegExp(String.raw`(?:原来?的?|原先的?|之前的?|此前的?|旧的?)?\s*(${OLD_VALUE})\s*(?:已经?)?(?:作废|废弃|不用了|不算了)`, "gu"),
  // from A to B · instead of A · no longer A · not A anymore
  new RegExp(String.raw`\bfrom\s+(${OLD_VALUE})\s+to\b`, "giu"),
  new RegExp(String.raw`\binstead of\s+(${OLD_VALUE})`, "giu"),
  new RegExp(String.raw`\bno longer\s+(?:use\s+|be\s+|is\s+)?(${OLD_VALUE})`, "giu"),
  new RegExp(String.raw`\bnot\s+(${OLD_VALUE})\s+any\s?more\b`, "giu"),
]
const squash = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")
/** The values the user's words say are replaced (the A of 「从 A 改为 B」, 「不用 A 了」, 「A 作废」, "from A to B"). A question or a
 *  supposition replaces nothing (「如果不用 v8.13.9 了会怎样？」, review of d84320e). */
export function oldValues(text) {
  const out = new Set()
  for (const sentence of String(text ?? "").match(/[^。！？!?\n]+[。！？!?]?/gu) ?? []) {
    if (/[？?]\s*$|吗\s*[。！？!?]?\s*$/u.test(sentence) || /^\s*(?:如果|假如|要是|假设|万一|if\b|what if\b|suppose\b)/iu.test(sentence)) continue
    for (const pattern of OLD_PATTERNS)
      for (const m of sentence.matchAll(pattern)) {
        const v = m[1].replace(/^[\s"'“”「]+|[\s"'“”」.,;:!?，。；：！？]+$/gu, "")
        // A value has a digit or is a name-like word; filler words never ("这个", "那个", "它").
        if (v && !/^(?:这个|那个|这|那|它|他|她|之前|原来|旧的|上次|it|that|this|the|a)$/i.test(v)) out.add(squash(v))
      }
  }
  return [...out]
}
const LATIN = /[a-z0-9]/
const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u
/** Where `value` (squashed) stands in squashed text `t` as a whole token, or -1. A Latin or digit edge needs no letter or digit
 *  beside it ("v8.13.9" is not in "v8.13.90", "88" not in "Lynx-M88"). A CJK name has no word breaks to tell it by (ICU
 *  segments 叶砚秋 as 叶|砚|秋), so a value ending in CJK must end its clause there: 叶砚 is not in 「评审人是叶砚秋」. */
function valueAt(t, value) {
  if (!value) return -1
  for (let i = t.indexOf(value); i >= 0; i = t.indexOf(value, i + 1)) {
    const before = t[i - 1] ?? "", after = t[i + value.length] ?? ""
    if (LATIN.test(value[0]) && (LATIN.test(before) || before === "-" || before === ".")) continue
    if (LATIN.test(value.at(-1)) && (LATIN.test(after) || (/[.\-]/.test(after) && LATIN.test(t[i + value.length + 1] ?? "")))) continue
    if (CJK.test(value.at(-1)) && !/^(?:[了的呢啊吧呀等]*)$/u.test(t.slice(i + value.length).replace(/[（(][^）)]*[）)]/gu, "").replace(/[\p{P}\p{S}]+$/u, ""))) continue
    return i
  }
  return -1
}
/** Whether a fact's text holds `value` (squashed as oldValues gives it) as a whole token in one of its clauses. */
export function holdsValue(text, value) {
  return clauses(text).some((c) => valueAt(squash(c), value) >= 0)
}
const clauses = (text) => String(text ?? "").split(/[，,；;。\n]/u).filter((c) => c.trim())
const SETTING_MARK = /是|为|：|:|=|\bis\b|\bare\b/iu
/** How many settings a fact states: its clauses that hold a value, by a mark (是, 为, ：, =, is) or a number that is not part of
 *  a name ("Lynx-M88"). 「约定：关键帧第 3460 帧；超时 886 秒」 two, 「关键帧定为第 3460 帧，超时为 886 秒」 two, 「X 的发布标签是 A，
 *  要求记住」 one. An overcount only keeps a fact. */
export function settingsCount(text) {
  return clauses(text).filter((c) => SETTING_MARK.test(c) || /\d/.test(c.replace(/[A-Za-z]+[-_][A-Za-z]*\d+/g, ""))).length
}
/** The name of the setting a fact gives `value` (squashed) in the clause that holds it: the words before the value, without its
 *  marks and the subject that owns it (「用户告知 Lynx-M88 的发布标签是 v8.13.9」 发布标签, 「约定：关键帧第 3460 帧」 关键帧,
 *  "Lynx-M88's owner is 韩川" owner). "" when the clause names none. */
export function settingOf(text, value) {
  for (const c of clauses(text)) {
    const t = squash(c)
    const i = valueAt(t, value)
    if (i < 0) continue
    let key = t.slice(0, i)
    for (let prev = null; prev !== key; ) {
      prev = key
      key = key.replace(/(?:是|为|定为|设为|改为|改成|仍是|还是|用|第|：|:|=|is|are|was|of|to|the|as)$/u, "")
    }
    // A correction's own text names the setting before 「从 A」/"from A" (review R3: the fact in force after one correction is
    // 「…的发布标签从 v8.13.9 改为 v4.28.6」, whose setting is 发布标签, so that a second correction replaces it too).
    key = key.replace(/(?:从|由|from).*$/u, "")
    return key.split(/的|：|:|'s|’s/u).at(-1).replace(/^(?:用户)?(?:告知|说|定下|约定|设定|规定|要求)?/u, "")
  }
  return ""
}
/** The gates in code a fact passed when it was written (check()): kept on the fact with the prompt and the model that wrote it. */
export const GATES_VERSION = "gates-2026-12-19"
const MAX_USER_CHARS = 4000
const MAX_ASSISTANT_CHARS = 2500
const MAX_ACTIONS = 25
const MAX_BATCH_CHARS = 48_000

// ---------------------------------------------------------------- what is never kept

// The same rules as Core's ACP redact.ts (kept in step; Claude review on #73, round 3). A labelled value, by how it is given:
//  - set, after ":" "=" (also quoted or marked-up labels: "password": "…", **Password**: …, `token`: …, "is:"): any value is
//    a credential except a status word ("required", "none", "string" …), a message ref (m00012) or a function call;
//  - said, after "is"/"was"/是/为 or a space: only what looks like a credential (a digit, a symbol or a capital inside it),
//    so "the token is valid", "密码为空时报错", "the wifi password is sunflower" stay and "the pairing code is 482913",
//    "password is Hunter22" go.
// Digits split by single spaces ("48 29 13") are one value up to a boundary that is no letter or digit. As in Core, a labelled
// form keeps its label and loses only the value (Claude review on #73, round 6: `def check(token: bytes)` went into the cold
// layer as `def check([redacted])` for good); never() calls any match "secret".
const PLAIN = String.raw`(?:expected|required|none|empty|missing|optional|needed|incorrect|invalid|wrong|expired|changed|reset|updated|successfully|protected|hidden|redacted|unknown|null|unset|set|ok|valid|accepted|stored|string|str|number|boolean|bool|any|undefined|true|false|必需|必填|空|无)`
// Non-secret prose descriptors allowed after "is"/"was" (never substring-matched against credentials like "correcthorsebatterystaple").
const SAID_PLAIN = String.raw`(?:${PLAIN}|broken|rejected|revoked|compromised|leaked|exposed|fine|good|okay|stale|fresh|present|absent|available|unavailable|enabled|disabled|active|inactive|ready|denied|blocked|allowed|ignored|skipped|passed|failed|correct|right|unsafe|safe|weak|strong|short|long|hardcoded|plaintext|readable|unreadable|verified|checked|validated|configured|defined|saved|cached|kept|held|sent|received|copied|shown|printed|logged|used|unused|entered|re-entered|rotated|renewed|refreshed|removed|deleted|cleared|created|generated|issued|loaded|parsed|matched|encrypted|hashed|masked|here|there|not|no|never|still|already|too|very|user-scoped|read-only|write-only|session-scoped|short-lived|case-sensitive|base64-encoded|(?:a|an|the|in|on|at|by|for|from|with|to|into|of)(?=\s+\p{L}))`
const END = String.raw`(?![\p{L}\p{N}_])`
const STOP = String.raw`\s，,。;；、)）\]】"'\x60*`
const TAIL = String.raw`.!?:。？！：`
// A quoted value runs to its closing quote, escaped quotes included ("abc\"def123"); a status word in quotes stays a status
// word ("password": "string" in a schema) — Claude review on #73, round 5.
const QUOTED = String.raw`"(?:[^"\\\n]|\\.){1,200}"|'(?:[^'\\\n]|\\.){1,200}'`
const QUOTED_PLAIN = String.raw`["'](?:${PLAIN})["']`
const TOKEN = String.raw`(?:\d{1,8}(?: \d{1,8})+${END}|[^${STOP}${TAIL}][^${STOP}]*)`
const SAID_TOKEN = String.raw`(?:\d{1,8}(?: \d{1,8})+${END}|[^${STOP}${TAIL}](?:[^${STOP}]*[^${STOP}${TAIL}])?)`
// A status word is one only when the value ends with it ("hidden-dragon-42", "set.me.free" are passwords).
const WORD_END = String.raw`(?=$|[${STOP}]|[.!?:](?:\s|$))`
// Code is no credential, as in Core's round 6 (Claude review on #73, round 6: `def check(token: bytes)`, `self.token = token`,
// `secret_key = settings.SECRET_KEY`, `token = os.environ["GITHUB_TOKEN"]` were cut, and a fact merely quoting code refused):
// a variable ($X, ${X}), a call, a subscript or generic, a type, the label's own name as a variable, or a dotted name on a
// config object or ending in a credential word. "set.me.free" is none of these and still goes.
const CRED = String.raw`(?:token|password|passwd|passphrase|secret|api_?key|access_?key|credential)`
const CODE_END = String.raw`(?=$|[\s,;)\]])`
// A call is code whatever its balanced parentheses hold (spaces, quotes, commas, one call inside another), chained calls
// and a new/await/yield before it included (Claude review on #73, round 11: `const token = await getToken()`,
// `token = jwt.sign(payload, key)`, `password = input('Password: ')`, `password: z.string().min(8)` were cut) — unless a
// string literal in it has a credential's shape (letters and digits, 6+ long, no spaces, not an ALL_CAPS name, no path or
// version: "Qwen/Qwen2.5-7B", "config/v1.json" are code — round 12): `login("admin", "Hunter22!")` is no code, and the whole
// call goes. Nor is it code when (round 12: `password: Hunter22(for the office)`, `密码：Abc12345(公司wifi)`,
// `the password is Summer2024(work)` were kept whole) its undotted name looks like a password (letters then 2+ digits, not
// sha256/int64/base64 …), or its parentheses hold Chinese text or bare words ("for the office"; a generator's "x for x in
// y" is code). As in Core's redact.ts.
const LIT = String.raw`"(?:[^"\\\n]|\\.){0,200}"|'(?:[^'\\\n]|\\.){0,200}'`
// Round 13: only a real path or version is exempt — lowercase segments split by "/" ("data/2024/x"), a file with a known
// extension ("config/v1.json"), a version ("v1.2.3") or an org/model with one ("Qwen/Qwen2.5-7B"); "Pass.word1" and a base64
// "aB3/xYz9Q+k2LmN" are credentials again.
const EXT = String.raw`(?:json|jsonl|csv|tsv|txt|md|ya?ml|toml|ini|cfg|conf|xml|html?|sql|log|py|m?js|ts|sh|pem|crt|key|pub|env|png|jpe?g|gif|svg|pdf|zip|gz|tar|bin|pt|pth|onnx|gguf|safetensors|parquet)`
// Case-sensitive: under the i flag the extension list made the set pattern twice as slow.
const PATH_LIT = String.raw`(?-i:(?:[a-z0-9_.~-]+(?:\/[a-z0-9_.~-]+)+|[^"'\s]*\.${EXT}|v?\d+(?:\.\d+)+|[\w.-]+\/(?=[\w.-]*\d\.\d)[\w.-]+)["'])`
const CRED_LIT = String.raw`["'](?!(?-i:[A-Z_][A-Z0-9_]*)["'])(?!${PATH_LIT})(?=[^"'\s]*\d)(?=[^"'\s]*\p{L})[^"'\s]{6,}["']`
// A password-shaped name has a capital in it (round 13: b64encode, keccak256, hmac256, x509 are functions).
const CRED_NAME = String.raw`(?-i:(?![A-Za-z]*(?:sha|md|int|float|base|log|utf|crc|vec|mat|Int|Float|Base|Vector|Sha|Md)\d)(?=[a-z]*[A-Z])[A-Za-z]+\d{2,}[A-Za-z]*)\(`
const PROSE_ARGS = String.raw`[A-Za-z_$][\w$.]*\(\s*(?![^()\n]*\b(?:in|else|lambda|await|not)\b)[A-Za-z]+(?:\s+[A-Za-z]+)+\s*\)`
const call = (lit, han) => {
  const arg = String.raw`${lit}|[^()\n"'${han ? "" : String.raw`\p{sc=Han}`}]`
  const args = String.raw`\((?:${arg}|\((?:${arg}|\((?:${arg})*\))*\))*\)`
  const suffix = String.raw`${args}|\[[^\[\]\s]*\]|<[^<>\s]*>`
  return String.raw`(?:(?:new|await|yield)\s+)?[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:${suffix})(?:\.[A-Za-z_$][\w$]*|${suffix})*${CODE_END}`
}
const CALL = String.raw`(?!${CRED_NAME})(?!${PROSE_ARGS})` + call(String.raw`(?!${CRED_LIT})(?:${LIT})`, false)
const CALL_ANY = call(LIT, true)
const CODE = String.raw`(?:\$\{[A-Za-z_]|(?-i:\$[A-Z_][A-Z0-9_]*)${CODE_END}|${CALL}|(?:bytes|str|string|int|bool|boolean|number|None|null|undefined|Optional|Secret|SecretStr|SecretBytes)(?![\w$.\-])|(?:the_|my_)?${CRED}${CODE_END}|(?:self|this|cls|config|cfg|settings|conf|env|process|os|ctx|request|req|options|opts|args|params|props)\.[\w$.]+${CODE_END}|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\.[A-Za-z_$]*${CRED}[A-Za-z_$]*${CODE_END})`
const NOT = String.raw`(?!\[redacted\])(?!m\d+${END})(?!${PLAIN}${WORD_END})(?!${CODE})`
const SAID_NOT = String.raw`(?!\[redacted\])(?!m\d+${END})(?!${SAID_PLAIN}${WORD_END})(?!${CODE})`
// A call that is no code (a credential literal in it) goes whole, so the literal does not survive the cut (round 11).
const SET_VALUE = String.raw`${NOT}(?!\\?${QUOTED_PLAIN})(?:\\?(?:${QUOTED})|${CALL_ANY}|\\?["'\x60]?${TOKEN})`
// What looks like a credential in pwd/pass labels: a digit, a symbol inside the value, or a capital inside a word.
const SIGNAL = String.raw`\d|[^\p{L}\p{N}${STOP}${TAIL}\-]|[${TAIL}](?=[^${STOP}${TAIL}])|(?-i:\p{Ll}\p{Lu})`
// Explicitly said credentials redact regardless of character shape (Codex review on #73); status/prose predicates stay via SAID_PLAIN.
const SAID_VALUE = String.raw`${SAID_NOT}(?!${QUOTED_PLAIN})(?:${QUOTED}|["'\x60]?(?:${CALL_ANY}|${SAID_TOKEN}))`
const LABEL = String.raw`(?<![A-Za-z0-9])(?:[a-z][a-z0-9]*(?-i:Token|Password|Passwd|Secret|ApiKey|AccessKey)|password|passwd|passphrase|token|api[_ -]?key|access[_ -]?key|secret(?:[_ -]?key)?|pairing code)(?![A-Za-z0-9_])["'\x60*\\]*`
// The labelled forms capture their label (group 1), which redact() keeps; LABELLED names them.
const SECRET = [
  // Core's key shapes exactly (session/acp/redact.ts): a word that merely starts with sk, pk or rk is no key (Claude review on
  // #73, round 32: sk_live_mode_enabled, sklearn_pipeline, skill_registry, pk_orders_customer were cut and refused).
  /(?<![\w./-])(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}/g,
  /\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}/g,
  /\bgithub_pat_[A-Za-z0-9_]{20,}/g,
  /\bxox[abprs]-[A-Za-z0-9-]{10,}/g,
  /\bAKIA[0-9A-Z]{16}\b/g,
  /\bAIza[0-9A-Za-z_-]{30,}/g,
  /\bya29\.[0-9A-Za-z_-]{20,}/g,
  // Stripe keys and Slack webhook URLs wherever they stand (as Core's redact.ts: Claude review on #73, round 31).
  /(?<![\w./-])(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}/g,
  /https:\/\/hooks\.slack\.com\/services\/[A-Za-z0-9/_-]+/g,
  // Discord webhook URLs, Telegram bot tokens and bare GLM keys, wherever they stand (Claude review on #73, round 33).
  /https:\/\/(?:ptb\.|canary\.)?discord(?:app)?\.com\/api\/webhooks\/\d+\/[\w-]+/g,
  /(?:\b|(?<=\bbot))\d{6,12}:AA[A-Za-z0-9_-]{30,}/g,
  /\b[0-9a-f]{32}\.[A-Za-z0-9]{16}\b/g,
  // Hugging Face and GitLab tokens, wherever they stand (Claude review on #73, round 11; as in Core).
  /(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}/g,
  /(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}/g,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g, // a JWT
  /(?<=\/\/[^\s/:@]{0,64}:)[^\s/@]{3,}(?=@)/g, // the password in scheme://user:password@host
  // A credential label only when it stands alone: `max_tokens=8192` and `tokenizer.ts` are no secrets, `GITHUB_TOKEN=…`,
  // `API token=…`, "the pairing code is 482913", `密码：…` are.
  new RegExp(String.raw`(${LABEL}\s*(?:(?:is|was)\s*)?[:：=]\s*\\?)` + SET_VALUE, "giu"),
  new RegExp(String.raw`((?<![\w-])--(?:password|passwd|passphrase|token|api-key|access-key|secret|client-secret)(?:=|[ \t]+))(?![\w-]+=)` + SET_VALUE, "giu"),
  // Basic credentials: base64 (a digit, + / or = in it) or after Authorization:, never "Basic Accounting" (Claude review, round 5).
  /(?<=\bAuthorization:\s*)Basic\s+[A-Za-z0-9+/]{8,}={0,2}|\bBasic\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}/g,
  /\b[Bb]earer\s+[A-Za-z0-9._~+/=-]{16,}/g,
  // A block never runs past the next BEGIN: repeated BEGINs without an END were each read to the end (round 13).
  /-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?:[^-]|-(?!----BEGIN ))*?-----END [A-Z ]{0,40}PRIVATE KEY-----/g,
  // "set the password to X", "the password is now X" (Core's round 6 too).
  // pwd/pass only as a set label with a value that has letters and a credential's signal ("pwd: Abc@2024"; the shell's
  // pwd, "pass the value on", "pwd: /home/u" and "pass: 1200" stay) — Claude review on #73, round 11, as in Core.
  new RegExp(String.raw`((?<![\w.-])(?:pwd|pass)["'\x60*\\]*\s*[:：=]\s*\\?)(?!["'\x60]?[/~])(?=["'\x60]?[^${STOP}]{0,200}?\p{L})(?=["'\x60]?[^${STOP}]{0,200}?(?:${SIGNAL}))` + SET_VALUE, "giu"),
  // A count after a bare "token" is no credential ("max token 4096", "vocab token 151643"; round 11); "token: 123456" is.
  new RegExp(String.raw`(${LABEL}(?:\s+(?:is|was)(?:\s+now)?\s+|\s+(?=\S*\d)(?!(?<=token["'\x60*\\]*\s+)\d+${END})))` + SAID_VALUE, "giu"),
  // "… to X" only after a verb that sets it ("hash the password to SHA-256" is no credential: Claude review, round 7).
  new RegExp(String.raw`((?:set|change|changed|reset|update|updated)\s+(?:the\s+|my\s+|your\s+|a\s+)?${LABEL}\s+to\s+)` + SAID_VALUE, "giu"),
  // Environment names that end in one (PGPASSWORD=…, MYSQL_ROOT_PASSWORD=…) and sshpass -p (Claude review on #73, round 6).
  new RegExp(String.raw`((?<![A-Za-z0-9])[A-Z][A-Z0-9_]*(?:PASSWORD|PASSWD|TOKEN|SECRET|API_KEY|APIKEY)=)` + SET_VALUE, "gu"),
  // Other names ending in _KEY (OPENAI_KEY, STRIPE_KEY; round 11), but not a key's name, path or column (Claude review on
  // #73, round 12: SORT_KEY=created_at, S3_KEY=data/2024/file.csv, SSH_KEY=~/.ssh/id_ed25519, PUBLIC_KEY=…, PRIMARY_KEY=id
  // were cut): no PUBLIC/SORT/PRIMARY/PARTITION/FOREIGN_KEY, no value starting with / ~ ./, no file path with an extension,
  // and after a name that is no credential's (SECRET/PRIVATE/ACCESS/MASTER/… _KEY) no lowercase identifier without a digit.
  new RegExp(String.raw`((?<![A-Za-z0-9])(?!(?:PUBLIC|SORT|PRIMARY|PARTITION|FOREIGN)_KEY=)[A-Z][A-Z0-9_]*_KEY=)(?![/~]|\.\/)(?![\w.-]+(?:\/[\w.-]+)+\.[A-Za-z]\w{0,4}${CODE_END})(?:(?<=(?:SECRET|PRIVATE|ACCESS|MASTER|ENCRYPTION|SIGNING|LICENSE|AUTH|CLIENT|APP)_KEY=)|(?![a-z][a-z_]*(?![\w.\/-])))` + SET_VALUE, "gu"),
  new RegExp(String.raw`(\bsshpass\s+-p\s*)` + SET_VALUE, "gu"),
  // mysql/mariadb/mysqldump -p takes its password glued ("-pHunter22"); a spaced "-p 3306" of other tools is no password,
  // and a bare "-p" asks for one (Claude review on #73, round 11). Only where mysql is the command and within 120 characters
  // of it: any mention scanned to the line's end took 56 s on 1 MB of "mysql " and `docker run --name mysql -p3306:3306`
  // lost its port (round 12); a port shape is no password. The command is where commands are written (round 13: Memory's
  // `shell: mysql …` tool lines leaked): a line's start at any indentation, a list item or quote mark, after a label's ":",
  // an opening quote or bracket, ; | & ` $ >, sudo/time/env/nice/nohup/exec/-c, an env assignment, or an ssh host.
  new RegExp(String.raw`((?:mysql|mariadb|mysqldump|mariadb-dump|mysqladmin)(?<=(?:^|[\n;|&\x60("'>:\[{]|\$|(?:^|\n)[ \t]{0,64}(?:[-*+•·]|\d{1,3}[.)])|\b(?:sudo|time|env|nice|nohup|exec|-c)|\b[A-Z_][A-Z0-9_]*=[^\s]{0,100}|\bssh\b[^\n;|&]{0,80}|\bexec\b[^\n;|&]{0,60})[ \t]{0,64}(?:mysql|mariadb|mysqldump|mariadb-dump|mysqladmin))(?![\w.-])[^\n|;&]{0,120}?\s-p)(?=[^\s-])(?!\d{1,5}(?::\d{1,5})?(?![^\s;|&]))` + SET_VALUE, "gu"),
  new RegExp(String.raw`((?:密码|口令|配对码|验证码)\s*[:：=]\s*)` + SET_VALUE, "gu"),
  // A said value after a Chinese label ends at the next Chinese character ("我的密码是abc123忘了" keeps 忘了; round 13) and needs no digit/capital shape heuristic.
  new RegExp(String.raw`((?:密码|口令|配对码|验证码)(?:\s*[是为]\s*|\s+))${SAID_NOT}(?!${QUOTED_PLAIN})(?:${QUOTED}|["'\x60]?(?:${CALL_ANY}|\d{1,8}(?: \d{1,8})+(?![A-Za-z\p{N}_])|[^${STOP}${TAIL}\p{sc=Han}](?:[^${STOP}\p{sc=Han}]*[^${STOP}${TAIL}\p{sc=Han}])?))`, "gu"),
  // Glued to the label with nothing between ("wifi密码12345678", "账号admin密码admin123"): a said value that stops at the
  // next Chinese character ("验证码123456请勿泄露"); "密码错误", "验证码已发送" have none (Claude review on #73, round 11).
  new RegExp(String.raw`((?:密码|口令|配对码|验证码)(?=[A-Za-z0-9!@#$%^&*]))${NOT}(?=[^${STOP}\p{sc=Han}]{0,200}?(?:${SIGNAL}))[^${STOP}\p{sc=Han}]{3,}[^${STOP}${TAIL}\p{sc=Han}]`, "gu"),
]
// A labelled form keeps its label: every such pattern starts with the label's capturing group.
const LABELLED = new Set(SECRET.filter((re) => re.source.startsWith("(") && !re.source.startsWith("(?")))
// Identity and card numbers, checked (a check digit, a card's first digit), so that a millisecond timestamp or an order number
// is not taken for one. Both what is kept (never) and what is read into the cold layer (redact) use them (Codex on #73).
const luhn = (digits) => {
  let sum = 0
  for (let i = 0; i < digits.length; i++) {
    let d = Number(digits[digits.length - 1 - i])
    if (i % 2) d = d * 2 > 9 ? d * 2 - 9 : d * 2
    sum += d
  }
  return sum % 10 === 0
}
const cnID = (id) => {
  const w = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
  const sum = w.reduce((s, x, i) => s + x * Number(id[i]), 0)
  return "10X98765432"[sum % 11] === id[17].toUpperCase()
}
const NUMBERS = [
  { why: "identity_number", re: /(?<![\dA-Za-z])\d{17}[\dXx](?![\dA-Za-z])/g, valid: cnID }, // 居民身份证
  { why: "identity_number", re: /(?<!\d)(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?!\d)/g, valid: () => true }, // SSN
  { why: "card_number", re: /(?<![\d-])[2-6](?:[ -]?\d){12,18}(?![\d-])/g, valid: (m) => luhn(m.replace(/\D/g, "")) },
  // A number given as an identity document's (passport, licence, ID card, SSN without dashes): by its label (Claude review).
  {
    why: "identity_number",
    re: /(?:护照|通行证|驾照|驾驶证|身份证|证件|社保|passport|driver'?s? licen[cs]e|licen[cs]e|ID card|SSN|social security)\s*(?:号码?|no\.?|number|#)?\s*(?:[:：=是为]|is)?\s*[A-Za-z]{0,2}\d[A-Za-z0-9]{5,}/gi,
    valid: () => true,
  },
]
const numbers = (text, replace) =>
  NUMBERS.reduce((t, { re, valid }) => t.replace(re, (m) => (valid(m) ? replace : m)), text)

const KIND_ALIAS = { work: "fact", interest: "preference", interests: "preference", preferences: "preference", rule: "feedback", instruction: "feedback", routine: "habit", habits: "habit", feeling: "emotion", mood: "emotion", relation: "relationship", relationships: "relationship", goal: "plan", identity: "profile", attribute: "profile" }
const SECTION_ALIAS = { interest: "preferences", interests: "preferences", preference: "preferences", relationship: "relationships", emotion: "emotional", emotions: "emotional", habit: "habits", personality: "type", style: "communication", profile: "identity", feedback: "communication", project: "work", projects: "work" }

/** The section a fact of a kind belongs to when a model left it out (larger models do not always keep to the schema). */
const SECTION_OF_KIND = { profile: "identity", preference: "preferences", feedback: "communication", fact: "work", event: "work", decision: "work", emotion: "emotional", pattern: "type", habit: "habits", plan: "work", relationship: "relationships", anti_pattern: "work" }

/** A condition is a few words ("在工作时", "for Chinese text"), never a sentence of explanation. */
export const condition = (text) => {
  const t = typeof text === "string" ? text.trim() : ""
  return t && t.length <= 40 && !/[.。;；]\s*\S/.test(t) ? t : null
}

// ---------------------------------------------------------------- the volatility firewall
// Running state is not memory: whether a process runs, the version now installed, a port, a display, a pid, today's build
// error. It is out of date by tomorrow and, recalled, misleads (the user, 2026-11-30: "把这类高易变性状态存进聊天记忆里…隔天就会变成
// 有毒的过时事实"). Live state is the panel glance's and the status files'; memory refuses it.
const VOLATILE = [
  /\b(?:pid|PID)\s*[:=]?\s*\d{2,}/,
  // "port" as a word only: "report 2026", "support 24/7", "airport 30 minutes" are no ports (Claude review on #73, round 6).
  /(?:端口|(?<![A-Za-z])port(?![a-z]))\s*[:：=]?\s*\d{2,5}\b/i, // HTTP_PORT=8080, gateway_port: 18080 too (round 7)
  /\bDISPLAY\s*=?\s*:\d+|\bdisplay\s+:\d+/i,
  /\b(?:127\.0\.0\.1|localhost):\d{2,5}\b/,
  // x.y.z versions, not dotted dates ("生日是 1990.05.12", "12.05.1990": Claude review on #73, round 6).
  /(?:^|[^\w.])(?!(?:19|20)\d{2}\.(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])(?![\w.])|(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:19|20)\d{2}(?![\w.]))v?\d+\.\d+\.\d+(?:[-+][\w.]+)?(?![\w.])/,
  /(?:当前|现在|目前|正在)(?:运行|在跑|跑的是|启用|安装的|部署的|版本|进程|端口|状态)/,
  /\b(?:is running|currently running|now running|is installed|currently installed|current version)\b/i,
]
export const volatile = (text) => VOLATILE.some((re) => re.test(String(text ?? "")))

/**
 * The user's next words approve what the assistant concluded: they ratify it (a two-word "好，按这个改" is a decision). The
 * approval is a clause of its own, ended by the message's end or a stop ("好。", "行，合并吧"), never the start of a question or
 * of another topic (Claude review on #73, round 2: "对了，顺便帮我看下日志", "可以吗？", "ok?" and "go back to the old one" counted).
 */
const AFFIRM = new RegExp(
  String.raw`^\s*(?:(?:好(?:的|吧|啊|了)?|行(?:吧|的|了)?|可以(?:的|了|啊)?|对(?:的|啊)?|没问题|同意|确认|就这样(?:吧)?|就这么(?:办|做)(?:吧)?|` +
    String.raw`(?:按|照)(?:这个|你说的|你的|此|方案)(?:改|做|办|来|弄|走)?(?:吧|啊)?|改吧|做吧|弄吧|上吧|合并(?:吧)?|上线(?:吧)?|继续(?:吧)?|嗯+|` +
    // "批准实施", "去实施修复优化": the go-ahead for what was proposed (2026-12-03: such replies stood behind facts kept as the user's own words).
    String.raw`批准(?:实施|执行|上线|合并|通过)?|(?:去|开始)?(?:实施|执行)(?:吧|修复|优化|方案|改动|修改|计划)*|approved?|` +
    String.raw`ok(?:ay)?|yes|yep|sure|go ahead|go|lgtm|sounds good|do it|ship it|let'?s do (?:it|that)|agreed|perfect)\s*)+` +
    String.raw`(?:$|[，,。.！!～~、；;…])`,
  "i",
)
/** Disagreement anywhere in the reply's start: "好像不对", "好，但先别", "ok but no" approve nothing (Codex on #73); "对了" (by the
 *  way) and "好奇" (curious) are no approval either (Claude review on #73, round 2); nor is a yes with a change, a delay or a
 *  first step ("可以，但是改成 5 秒", "好，不过换成 pnpm", "行，回头再说", "好的，但是先给我看看 diff", "ok, although …"), while
 *  "好，先这样" still is (Claude review on #73, round 3). */
const DISSENT = /(?:不对|不行|不要|不用|别|算了|错了|不太|不是|不同意|再想想|等等|先等|有问题|好像|对了|好奇|但|不过|然而|可是|只是|先(?!这样)|回头|再说|but\b|not\b|\bno[,.!]|\bnope\b|don'?t|wrong|wait|hold on|instead|\b(?:although|however|though)\b)/i
export const ratifies = (text) => {
  const head = String(text ?? "").slice(0, 40)
  // A question asks; it does not approve ("可以吗？", "嗯？你确定？").
  return AFFIRM.test(head) && !DISSENT.test(head) && !/[?？]/.test(head)
}

/** An anti-pattern's parts, cleaned: {tried, condition, effect, instead} (tried is required: check() drops one without it). */
export function antiPattern(detail) {
  const s = (v, n) => (typeof v === "string" && v.trim() ? v.trim().slice(0, n) : null)
  return { tried: s(detail?.tried, 200), condition: s(detail?.condition, 120), effect: s(detail?.effect, 200), instead: s(detail?.instead, 200) }
}

/**
 * A model reads the folder and names the project by its last name ("project:backend"); in a generic folder that scope is
 * the folder's own (repo:clientabackend), so the rule stays with the project it was said in (Claude review on #73, round 6).
 */
/** The projects that have a folder: those of the conversations memory has seen, and `home` (this one's), canonical names. */
export function folderProjects(store, home = null) {
  const out = new Set(home ? [home] : [])
  for (const r of store.db.query("SELECT DISTINCT directory FROM episodes WHERE directory IS NOT NULL").all()) {
    const p = projectOf(r.directory)
    if (p) out.add(canonicalProject(store, p))
  }
  return out
}

export function scopeIn(scope, directory, home = process.env.HOME) {
  const here = projectOf(directory, home)
  const leaf = String(directory ?? "").split("/").filter(Boolean).at(-1)
  if (!here || !leaf || scope !== scopeOf(`project:${leaf}`)) return scope
  return `repo:${here}`
}

/** What goes to the model: secrets replaced by a placeholder. */
export const redact = (text) =>
  numbers(SECRET.reduce((t, re) => t.replace(re, (...m) => (LABELLED.has(re) ? `${m[1]}[redacted]` : "[redacted]")), String(text ?? "")), "[redacted]")

/** Why a candidate must not be kept at all, or null. */
export function never(text) {
  for (const { why, re, valid } of NUMBERS) {
    re.lastIndex = 0
    const found = String(text ?? "").match(re)?.some(valid)
    re.lastIndex = 0
    if (found) return why
  }
  // Whatever redact() would hide is never kept either: one definition of a secret for what is read and what is written
  // (Codex on #73: `API token=…` passed memory_remember because this list had fewer labels than redact's).
  for (const re of SECRET) {
    re.lastIndex = 0
    if (re.test(text)) return (re.lastIndex = 0), "secret"
  }
  return null
}

// ---------------------------------------------------------------- the grounding gate

const normal = (text) =>
  String(text ?? "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\s　]+/g, "")
    .replace(/[“”"'‘’`「」『』]/g, "")

/** Whether `quote` is in `text`, spacing, width and quotation marks aside. */
export const grounded = (quote, text) => {
  const q = normal(quote)
  return q.length >= 2 && normal(text).includes(q)
}

/**
 * The words of `text` a grounded quote stands for, as they were said: kept as the quote, so what is taken back later is found by
 * those very words (182a 2). Of several places, the one said most as the quote has it.
 * The quote itself where it is not there.
 */
/**
 * A quote cut to its stored length, said whether it is whole: what was cut off may be where it shares a place with another quote
 * of the same message, so only a whole one can be told apart from it (access.mjs apart; 220a 1, 221a 1). Every quote extraction
 * stores is cut here.
 */
export const cutQuote = (quote, n) => {
  const q = String(quote ?? "")
  return { quote: q.slice(0, n), whole: q.length <= n }
}

export function exactly(quote, text) {
  const s = String(text ?? ""), q = normal(quote)
  if (q.length < 2) return quote
  let key = ""
  const at = []
  for (let i = 0; i < s.length; ) {
    const n = s.codePointAt(i) > 0xffff ? 2 : 1
    const c = normal(s.slice(i, i + n))
    for (let k = 0; k < c.length; k++) at.push([i, i + n])
    key += c
    i += n
  }
  const places = []
  for (let i = key.indexOf(q); i >= 0; i = key.indexOf(q, i + 1)) places.push([at[i][0], at[i + q.length - 1][1]])
  // of whole words where there are such (183a 2: "red car" is not the start of "red carpet")
  const bounded = places.filter(([a, b]) => wholeWords(s, a, b))
  const found = (bounded.length ? bounded : places).map(([a, b]) => s.slice(a, b))
  if (!found.length) return quote
  // the place said most as the quote has it: its very words first, then the most characters alike, then the first
  const mine = quoteKey(quote).key
  const alike = (f) => {
    const k = quoteKey(f).key
    if (k === mine) return Infinity
    let n = 0
    for (let i = 0; i < Math.min(k.length, mine.length); i++) if (k[i] === mine[i]) n++
    return n - Math.abs(k.length - mine.length)
  }
  return found.reduce((best, f) => (alike(f) > alike(best) ? f : best), found[0])
}

/** Whether a quote backs a fact: it shares at least two character pairs with the fact (spaces and punctuation aside), or it is a
 *  request to remember of its own (a remember cue, 4 characters of Chinese or 8 of other text) sharing at least one. Length
 *  alone let anything in (Claude review on #73, round 3: "好的谢谢你" backed "用户住在柏林并且是素食者"). */
const REMEMBER = /记住|记得|以后|别忘|remember|always|from now on/i
export function quoteBacks(quote, text) {
  const norm = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "")
  const q = norm(quote)
  const pairs = (t) => new Set([...Array(Math.max(0, t.length - 1)).keys()].map((i) => t.slice(i, i + 2)))
  const mine = pairs(norm(text))
  const common = [...pairs(q)].filter((p) => mine.has(p)).length
  if (common >= 2) return true
  return common >= 1 && q.length >= (/[\u3400-\u9fff]/.test(q) ? 4 : 8) && REMEMBER.test(String(quote ?? ""))
}

// What the gate above let through (2026-12-03, the live store): any two characters of the user's message made a fact "the user's
// own words". 49 of 452 facts in force had no quote sharing two character pairs with them: the quote was "继续", "批准实施",
// "选 A", "打开了", and the fact was the assistant's analysis or what a command had printed, later told as the user's own record.
// A fact is the user's statement only when the words they are quoted with carry it (`backs`); what they only approved is kept
// as approved (`user_ratified`: a plain approval right after the assistant said it, within RATIFY_MS); anything else waits as a
// candidate (gate "unbacked", provenance "unverified") until the user says it.

/** Words that say nothing by themselves, as units (below). */
const UNIT_STOP = new Set(
  ("用户 要求 希望 助手 需要 应该 不要 必须 可以 因为 所以 以后 之后 时候 这个 那个 一个 进行 使用 通过 以及 并且 或者 如果 的话 不是 没有 认为 决定 表示 提出 自己 我们 你们 他们 " +
    "什么 怎么 这样 那样 现在 已经 还是 就是 只是 但是 然后 the user and for with that this from have has not are was were should must when what how you your will can").split(" "),
)
/** What a text says, as units to compare: pairs of Chinese characters, and words of letters and digits (a long word by its
 *  first four letters, so "uses" and "used" are one), without the ones that say nothing. */
export function units(text) {
  const t = String(text ?? "").normalize("NFKC").toLowerCase()
  const out = new Set()
  for (const w of t.match(/[a-z0-9]+/g) ?? []) if (w.length >= 2 && !UNIT_STOP.has(w)) out.add(w.length > 4 && /[a-z]/.test(w) ? w.slice(0, 4) : w)
  for (const run of t.match(/[\u3400-\u9fff]+/g) ?? [])
    for (let i = 0; i + 2 <= run.length; i++) if (!UNIT_STOP.has(run.slice(i, i + 2))) out.add(run.slice(i, i + 2))
  return out
}
const shared = (a, b) => {
  let n = 0
  for (const x of a) if (b.has(x)) n++
  return n
}
/** What a fact says: its sentence without the "用户" / "The user" it begins with, its condition, an anti-pattern's parts. */
export const contentOf = (fact) =>
  [String(fact?.text ?? "").replace(/^\s*(?:用户|the user|user)\s*/i, ""), typeof fact?.condition === "string" ? fact.condition : "", ...(fact?.detail && typeof fact.detail === "object" ? Object.values(fact.detail).filter((v) => typeof v === "string") : [])].join(" ")
/** Where a quote stands in a text (as written, else spacing aside), or -1. */
const find = (text, quote) => {
  const q = String(quote ?? "").trim()
  const at = text.indexOf(q)
  if (at >= 0 || q.length < 6) return at
  return text.indexOf(q.slice(0, Math.min(12, q.length)))
}
/** The words around a quote in the message it is from: `reach` characters each way (the whole of a short message). */
export function around(text, quote, reach = AROUND) {
  const t = String(text ?? "")
  const at = find(t, quote)
  if (at < 0) return t.length <= 2 * reach ? t : String(quote ?? "")
  return t.slice(Math.max(0, at - reach), at + String(quote ?? "").trim().length + reach)
}
const AROUND = 200
/** The shortest quote that can say anything: three characters with Chinese in it, six of other text. */
const quoteLong = (quote) => {
  const q = String(quote ?? "").normalize("NFKC").replace(/[\s\p{P}\p{S}]+/gu, "")
  return q.length >= (/[\u3400-\u9fff]/.test(q) ? 3 : 6)
}
/** How much of a fact some words must carry to count as saying it: a fifth of its units, four at least. */
export const carried = (content, words, share = 0.2, least = 4) => {
  const want = units(content)
  return want.size > 0 && shared(want, units(words)) >= Math.max(least, Math.ceil(share * want.size))
}
/**
 * Whether the user's quoted words carry a fact: the quote shares its words (quoteBacks, on a quote long enough to say
 * anything), or the words around the quote in the same message do (a fifth of what the fact says: the model quoted "以后别再加这个
 * 参数" from a message that names the parameter and what went wrong). A long pasted text counts only around the quote.
 */
export function backs(quote, message, content) {
  if (quoteLong(quote) && quoteBacks(quote, content)) return true
  return carried(content, around(message, quote))
}
/** How long after the assistant's words a plain approval still approves them (2026-12-03: 65 approvals in the user's history,
 *  60 of them "继续", half within 15 minutes, a quarter over 80: a "继续" hours later resumes work, it approves no conclusion). */
export const RATIFY_MS = 30 * 60_000
/** The part of an assistant's turn the writer was shown: its last words and what it did. */
const shownOf = (turn) => `${String(turn?.text ?? "").slice(-MAX_ASSISTANT_CHARS)}\n${(turn?.actions ?? []).slice(-MAX_ACTIONS).join("\n")}`
/** The sentence of a text that says most of a fact (for the record of what was approved). */
function sentenceFor(text, content) {
  const want = units(content)
  let best = ""
  let most = -1
  for (const part of String(text ?? "").split(/(?<=[。！？!?])|\n+/)) {
    const n = shared(want, units(part))
    if (part.trim() && n > most) [best, most] = [part.trim(), n]
  }
  return best.slice(0, 200)
}

// ---------------------------------------------------------------- what lasts
// The prompt asks for what lasts; nothing in code held it to that (2026-12-03, the live store: a fifth of a sample were one-off
// requests and events; 13 of 14 habits rested on one conversation; a one-time cleanup was a global rule, a one-time blanket
// permission a decision; 24 events and 19 plans had no end). In code now:
//  - a rule for the assistant (feedback, or anything procedural) is in force at once only when the user's words around the
//    quote say it is meant to last (STANDING), or forbid something that cannot be undone (a prohibition naming a destructive
//    action: kept, since holding back wrongly costs a question and going ahead wrongly costs the data); otherwise it waits as a
//    candidate ("no_standing_cue") until the user says it again in another conversation or in words that last;
//  - a rule or a decision the user gave for this once (ONCE) is not kept at all;
//  - a habit waits ("single_session") until it is seen in a second conversation, unless the user states it as a habit;
//  - an event is told as current for EVENT_DAYS, a plan for PLAN_DAYS or, with a date of its own, until a week after it.

/** The user means it to last: always, every time, from now on, never again, by default, as a rule, remember; or it is how a project is. */
export const STANDING = new RegExp(
  "总是|永远|永不|从不|从来不|绝不|绝对不|千万别|千万不要|每次|每回|每当|每一次|凡是|以后|今后|往后|日后|从现在起|从现在开始|从今以后|从今往后|从此|下次|下回|一律|始终|默认|" +
    "不要再|别再|不许再|不准再|不能再|不得再|再也不|规矩|原则上?|惯例|记住|记得|记下|别忘|牢记|(?:任何|所有|凡是?|一切)[^。；;\\n]{0,30}都|" +
    "(?:这个|本|该|此)(?:项目|仓库|工程|repo)|" +
    String.raw`\balways\b|\bnever\b|\bevery ?time\b|\beach time\b|\bwhenever\b|\bfrom now on\b|\bgoing forward\b|\bin (?:the )?future\b|\bnext time\b|\bby default\b|\bas a rule\b|` +
    String.raw`\bat all times\b|\bremember\b|\bkeep in mind\b|\b(?:don'?t|do not|stop)\b[^.!?\n]{0,40}\bagain\b|\bthis (?:project|repo(?:sitory)?|codebase)\b|\bin this repo\b`,
  "i",
)
/** For this once: a permission or an instruction that ends with the task at hand. */
export const ONCE = new RegExp(
  "这次|这一次|本次|这回|此次|仅此一次|就这一次|只此一次|下不为例|暂时|临时|暂且|(?:本|这|这一)轮|(?:本|这个|这次)(?:任务|会话|阶段)|今天(?:先|就|可以|暂)|" +
    String.raw`\bthis once\b|\bthis time\b|\bjust (?:this )?once\b|\bfor now\b|\bfor the moment\b|\bfor (?:this|today'?s) (?:task|session|run)\b|\bone[- ]off\b|\bone time only\b|\btemporarily\b`,
  "i",
)
/** The user states a habit of their own. */
export const HABITUAL = /通常|一般都?|总是|每天|每晚|每周|每次|习惯|老是|向来|一向|平时|\busually\b|\balways\b|\bevery (?:day|night|week|morning|evening|time)\b|\bhabit\b|\btend to\b|\bnormally\b/i
const PROHIBIT = /不要|不得|不能|不准|不许|不可|不允许|不应|禁止|严禁|切勿|别|勿|\bnever\b|\bdon'?t\b|\bdo not\b|\bmust not\b|\bno\b/i
const UNDOABLE =
  "删|清空|清除|覆盖|抹掉|擦除|格式化|重启|重置|重装|停止|停掉|停用|关闭|关掉|杀掉|卸载|回滚|部署|上线|发布|推送|合并|提交|付款|支付|下单|购买|转账|发送|发消息|发邮件|权限|密码|生产|破坏|中断|干扰|" +
  String.raw`\b(?:rm|kill|push|force|reset|rebase|merge|commit|root|sudo|drop|truncate|delete|remove|overwrite|restart|shutdown|reboot|uninstall|deploy|publish|send|pay|purchase|production|wipe|destroy)\b`
const DESTRUCTIVE = new RegExp(UNDOABLE, "i")
/** "不 push、不 reset", "不删除…": the bare 不 right before such an action. */
const BARE_NOT = new RegExp(String.raw`不\s*(?:${UNDOABLE})`, "i")
/** Such an action only with the user's word first: "需明确同意", "先问我", "ask me first". */
const CONSENT = /同意|批准|先(?:问|告诉|告知|征求)|\bask (?:me )?first\b|\bmy (?:approval|consent|permission|say-so)\b/i
/** Whether the user's words forbid, or put behind their own word, something that cannot be undone. */
export const guards = (words) => DESTRUCTIVE.test(words) && (PROHIBIT.test(words) || BARE_NOT.test(words) || CONSENT.test(words))
export const EVENT_DAYS = 30
export const PLAN_DAYS = 60
/** The sentence of a message a quote stands in (to the stops around it, 160 characters at most each way). */
export function sentenceAround(text, quote) {
  const t = String(text ?? "")
  const at = find(t, quote)
  if (at < 0) return t.length <= 300 ? t : String(quote ?? "")
  const end = at + String(quote ?? "").trim().length
  const stop = /[。！？!?；;\n]/
  let from = at
  while (from > 0 && at - from < 160 && !stop.test(t[from - 1])) from--
  let to = end
  while (to < t.length && to - end < 160 && !stop.test(t[to])) to++
  return t.slice(from, to)
}
/** Whether a kept fact is a rule for the assistant. */
export const isRule = (fact) => fact.kind !== "anti_pattern" && (fact.kind === "feedback" || fact.memory_type === "procedural")
/**
 * Whether a fact is in force at once, given the user's words it rests on: null (yes), or the gate it waits behind
 * ("no_standing_cue", "single_session"), or "one_time" (not kept).
 */
export function lasting(fact, words) {
  const w = String(words ?? "")
  const once = ONCE.test(w) && !STANDING.test(w)
  if (isRule(fact)) {
    if (once) return "one_time"
    if (!STANDING.test(w) && !guards(w)) return "no_standing_cue"
  } else if (fact.kind === "decision" && once) return "one_time"
  if (fact.kind === "habit" && !(fact.certainty !== "inferred" && HABITUAL.test(w))) return "single_session"
  return null
}
/** How long an event or a plan is told as current (days), or the days the model gave when fewer; null for other kinds. */
export function daysOf(fact) {
  const given = Number.isInteger(fact.ttl_days) && fact.ttl_days > 0 ? fact.ttl_days : null
  if (fact.kind === "event") return Math.min(given ?? EVENT_DAYS, EVENT_DAYS)
  // A plan with a date of its own is told from that date (reconcile dates it there): over a week after it.
  if (fact.kind === "plan") return fact.occurred ? Math.min(given ?? 7, PLAN_DAYS) : Math.min(given ?? PLAN_DAYS, PLAN_DAYS)
  return undefined
}

// ---------------------------------------------------------------- the prompt

const SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["facts", "episode"],
  properties: {
    facts: {
      type: "array",
      maxItems: 16,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["kind", "section", "text", "certainty", "confidence", "sensitivity", "evidence", "provenance", "memory_type", "volatility"],
        properties: {
          kind: { type: "string", enum: KINDS },
          section: { type: "string", enum: SECTIONS },
          slot: { type: ["string", "null"] },
          text: { type: "string" },
          certainty: { type: "string", enum: ["stated", "inferred"] },
          confidence: { type: "number" },
          occurred: { type: ["string", "null"] },
          when: { type: ["string", "null"] },
          condition: { type: ["string", "null"] },
          provenance: { type: "string", enum: ["user_asserted", "user_ratified"] },
          memory_type: { type: "string", enum: ["procedural", "semantic", "episodic"] },
          volatility: { type: "string", enum: ["stable", "volatile"] },
          sensitivity: { type: "string", enum: ["normal", "personal", "special"] },
          ttl_days: { type: ["integer", "null"] },
          scope: { type: "string", description: "global, project:<name> or host:<name>" },
          location_tier: { type: ["string", "null"], enum: ["region", "temporary", "exact_address", null] },
          thread_topic: { type: ["string", "null"] },
          thread_state: { type: ["string", "null"] },
          thread_transition: { type: ["string", "null"], enum: ["opened", "progress", "paused", "resumed", "reopened", "completed", "superseded", "cancelled", "corrected", "note", null] },
          detail: {
            type: ["object", "null"],
            additionalProperties: false,
            properties: { tried: { type: "string" }, condition: { type: ["string", "null"] }, effect: { type: "string" }, instead: { type: ["string", "null"] } },
          },
          entities: {
            type: "array",
            items: {
              type: "object",
              additionalProperties: false,
              required: ["name"],
              properties: { name: { type: "string" }, aliases: { type: "array", items: { type: "string" } }, kind: { type: ["string", "null"] } },
            },
          },
          relations: {
            type: "array",
            items: {
              type: "object",
              additionalProperties: false,
              required: ["src", "rel", "dst"],
              properties: { src: { type: "string" }, rel: { type: "string" }, dst: { type: "string" } },
            },
          },
          evidence: {
            type: "array",
            minItems: 1,
            items: {
              type: "object",
              additionalProperties: false,
              required: ["seq", "quote"],
              properties: { seq: { type: "integer" }, quote: { type: "string" }, role: { type: "string", enum: ["user", "assistant"] } },
            },
          },
        },
      },
    },
    episode: {
      type: "object",
      additionalProperties: false,
      required: ["digest", "topics"],
      properties: {
        digest: { type: "string" },
        topics: { type: "array", items: { type: "string" } },
        mood: { type: ["string", "null"] },
        chain: { type: ["string", "null"] },
      },
    },
    affects: {
      type: "array",
      maxItems: 12,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["emotion", "valence", "intensity", "evidence_type", "seq", "quote"],
        properties: {
          emotion: { type: "string" },
          valence: { type: "string", enum: ["positive", "negative", "neutral", "mixed"] },
          intensity: { type: "number" },
          cause: { type: ["string", "null"] },
          context: { type: ["string", "null"] },
          evidence_type: { type: "string", enum: ["explicit", "observed"] },
          confidence: { type: "number" },
          occurred: { type: ["string", "null"] },
          when: { type: ["string", "null"] },
          seq: { type: "integer" },
          quote: { type: "string" },
          sensitivity: { type: "string", enum: ["normal", "personal", "special"] },
        },
      },
    },
    threads: {
      type: "array",
      maxItems: 8,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["topic", "summary", "transition", "seq", "quote"],
        properties: {
          topic: { type: "string" },
          summary: { type: "string" },
          state: { type: ["string", "null"] },
          transition: { type: "string", enum: ["opened", "progress", "paused", "resumed", "reopened", "completed", "superseded", "cancelled", "corrected", "note"] },
          corrects: { type: "boolean" },
          occurred: { type: ["string", "null"] },
          when: { type: ["string", "null"] },
          seq: { type: "integer" },
          quote: { type: "string" },
          confidence: { type: "number" },
          evidence_type: { type: "string", enum: ["explicit", "observed"] },
          scope: { type: "string" },
          category: { type: "string" },
        },
      },
    },
  },
}

/** What a summary of a part of a conversation is: the extraction's and the summary rebuilt alone (summarize) say it alike. */
const EPISODE_RULE = `episode: digest = one line (at most 60 characters, user's language) of what this part of the conversation was about and how it ended; topics = up to 5 short keywords; mood = the user's evident mood in a few words, or null; chain = for a problem worked on, how it went in at most 160 characters ("试了 A → 卡在 B（原因）→ 改用 C，用户认可"), else null.`

export const SYSTEM = `You keep the long-term memory of one person, "the user", for their AI assistant. You read part of a conversation and write down what will still be worth knowing about the user in later conversations, work or chat alike.

Keep independently changeable statements in separate facts. Give each just its own source clause. A request about how to quote or format several settings is distinct from their values. Quote the instruction alone for that preference.

Write facts about the user:
- identity: who they are, where they live, study or work, languages, devices and setup they own.
- work: roles, projects, courses, tools and stack, how they want work done.
- communication: language, tone, format, level of detail, how they want answers and interfaces to look.
- preferences: likes and dislikes beyond work (food, media, games, places, products, style).
- habits: routines and recurring ways of doing things that they state or that the conversation shows.
- type: personality and decision style, only as an observed pattern (certainty "inferred").
- emotional: how they feel and what causes it, when they show it clearly; what helped or annoyed them. Feelings are "emotion" with ttl_days 14; a stable tendency is "pattern".
- relationships: people, pets and organizations in their life, by name and relation.
- health: only what they state themselves (sensitivity "special").
Kinds: profile (one stable attribute, give a slot), preference, feedback (a rule for how the assistant must behave), fact, event (a dated happening), decision, emotion, pattern, habit, plan, relationship, anti_pattern.
- anti_pattern: an approach that was tried or proposed and turned out wrong, failed, or was rejected by the user, so that it is never proposed again: detail = {tried: the exact approach (keep parameter names, files, services, commands as written), condition: when it applies or null, effect: what went wrong (measured if it was), instead: what is done instead or null}; text = one sentence of all of it; memory_type "procedural". The approach that replaced it is a separate fact; the anti_pattern stays.

Evidence and provenance:
- user_asserted: the user said it. Evidence: the seq of a USER message and a quote copied exactly from it (2 to 60 characters, no changes).
- user_ratified: the assistant concluded it (a root cause it found, a design it proposed, a measured result) and the user's very next message accepted it ("好，按这个改", "行", "合并吧", "上线", or by telling it to go ahead). Evidence: the seq of that ASSISTANT message with a quote copied exactly from its conclusion, AND the seq of the user's next message with its words of approval. Never an assistant statement the user did not accept, never what the assistant merely did.

Kind of memory:
- memory_type "procedural": a rule for how the assistant must work or behave (never/always/before…); "semantic": a lasting fact or preference (who, what they own and use, what they like, how their projects are built); "episodic": a decision or finding with its reason ("chose X over Y because Z", "the stalls came from A, fixed by B").
- volatility "volatile": state of the moment: what runs now, the version installed now, a port, a display, a pid, a process, a build or error of today, a value that will be different next week. Mark it volatile; it is not kept. "stable" otherwise.

Entities, relations, scope:
- entities: the things the fact is about (a device, a model, a program, a project, a place, a person, an organization), each with its name and the other names used for it in the conversation, both languages ({"name": "Galaxy Watch 8", "aliases": ["SM-L320", "手表", "三星手表"], "kind": "device"}). Not the user.
- relations: what the fact says between two of them, short ({"src": "OpenCode Watch", "rel": "streams over", "dst": "Tailscale relay"}); none when it says nothing of the kind.
- scope: "global" for what is true of the user anywhere; "project:<name>" for what belongs to one project only (its architecture, its rules, its decisions; the session's folder names the project when it is one); "host:<name>" for one machine.

Rules:
- Write the fact as one self-contained sentence in the user's language, with the subject named ("用户…"/"The user…"), pronouns resolved and relative dates turned into absolute ones using the message dates ("上周三" → the date).
- Keep what lasts. The test for every fact: would it still be true and worth knowing a month from now, in a different conversation? If not, leave it out.
- Leave out passing task state: paths, commands, outputs, versions, process ids, one-off requests, what the assistant did, and the state of a system, bug or service (what works, what is broken, what was installed or disabled): that is about the machine, not the user. A request like "fix X" or "turn off service Y" is not a fact; "I always want problems fixed at the root" is.
- An exact value the user sets for a project or for how they work (a threshold or acceptance line, a frame or item number, a format, a code name, a limit, a parameter: "验收线 OCR 至少 15/16", "关键帧是第 304 帧", "超时 30 秒") is a lasting fact: keep it as its own fact with the value copied exactly, never rounded, paraphrased or merged away into a summary.
- A decision is kept only when it sets a lasting choice (a tool or service they rely on, a rule, a direction for a project), not when it is one step of today's task.
- A standing instruction for the assistant ("以后都…", "不要再…", "always…") is a "feedback" fact.
- slot: for a profile attribute that has one value at a time, a short dotted key such as "identity.city", "work.school", "communication.language", "preferences.music". Otherwise null.
- certainty "stated" when the user said it, "inferred" when you conclude it from what they did or how they wrote; inferred needs at least two evidence quotes.
- confidence 0.5 to 1.
- sensitivity "special" for health, religion, politics, sexuality, ethnicity, legal trouble; "personal" for private life (family, money, relationships, location); otherwise "normal". Never write passwords, keys, identity or card numbers. Never write exact street/apartment/home addresses from passing conversation (city/region only; exact addresses require explicit user request & consent).
- condition: when it holds only sometimes ("在工作时", "for Chinese text"), else null.
- At most 12 facts; fewer and better is right. None at all is a fine answer.

${EPISODE_RULE}

affects (optional): emotional states shown in the conversation: {"emotion", "valence": "positive"|"negative"|"neutral"|"mixed", "intensity": 0..1, "cause", "context", "evidence_type": "explicit" (user directly stated how they feel) | "observed" (inferred from tone only), "seq", "quote", "when", "occurred", "sensitivity"}. Never infer a chronic/persistent mood from a single remark.
threads (optional): ongoing or updated life/purchase/project plans whose state changes across time (e.g. picking a pet/device/course): {"topic", "summary", "state", "transition": "opened"|"progress"|"paused"|"resumed"|"reopened"|"completed"|"superseded"|"cancelled"|"corrected"|"note", "corrects": true only when the user says an earlier statement about it was wrong ("其实没买", "I was wrong, it's cancelled"), "when", "occurred", "seq", "quote", "evidence_type": "explicit"|"observed"}. "progress" is news on something still going; "completed"/"cancelled" only when the user says it is done/dropped — no news is not completion; "note" is a remark that changes nothing.
Time (facts, affects, threads): "when" = the user's own time words for when it happened, copied as said ("上周三", "三个月前", "昨晚", "12月3号"), or null; "occurred" = a calendar date only if the user named one (YYYY-MM-DD or YYYY-MM), else null. Never work a date out yourself: the program converts the words, from the message's own time.

Answer with JSON only: {"facts": [...], "episode": {...}, "affects": [...], "threads": [...]}. Every fact has all of these fields: kind, section, slot, text, provenance, memory_type, volatility, scope, certainty, confidence, sensitivity, condition, detail (an anti_pattern's parts, else null), entities, relations, evidence. The episode has digest, topics, mood, chain.`

const WEEKDAY = ["日", "一", "二", "三", "四", "五", "六"]
const pad = (n) => String(n).padStart(2, "0")
/** Local date and time with the weekday: "2026-11-30 周一 15:30" (relative dates are resolved against it). */
const date = (at) => {
  const d = new Date(at)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} 周${WEEKDAY[d.getDay()]} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/**
 * The conversation as the model sees it, complete: where and when (folder, dates with weekday), what memory already knows that
 * bears on it (so that it writes what is new or changed, not again what is known), the user's messages whole, the assistant's
 * words with their conclusion, which model spoke, and what each turn did (commands with the first words they printed, files read
 * and changed, pages, errors).
 */
export function render(meta, turns, known = []) {
  const first = turns[0]?.at
  const last = turns.at(-1)?.at
  const lines = [
    // The title is the user's words too: redacted like them (Claude review on #73, round 2: it went to the model raw).
    `Session: ${meta.title ? redact(meta.title) : meta.id}`,
    `Folder: ${meta.directory ?? "?"}${first ? ` · from ${date(first)}` : ""}${last ? ` to ${date(last)}` : ""}`,
  ]
  if (known.length) {
    lines.push("", "Already known about the user (write a fact only when it is new or has changed; say what it replaces):")
    for (const f of known)
      lines.push(`- ${f.since ?? f.date} (${f.kind}${f.scope && f.scope !== "global" ? `, ${f.scope}` : ""}${f.condition ? `, when ${f.condition}` : ""}) ${f.text}`)
  }
  lines.push("")
  for (const turn of turns) {
    // a user turn already redacted and cut to fit (views) is shown as it is: nothing of it is cut again (125a 3)
    const text = turn.shown ? turn.text : redact(turn.text)
    if (turn.role === "user") lines.push(`[USER seq=${turn.seq}${turn.window ? ` (part ${turn.window.k} of ${turn.window.n} of this message)` : ""} ${date(turn.at)}${turn.tz ? ` ${turn.tz}` : ""}]`, text.slice(0, MAX_USER_CHARS), "")
    else {
      lines.push(`[ASSISTANT seq=${turn.seq} ${date(turn.at)}${turn.model ? ` · ${turn.model}` : ""}]`)
      if (text) lines.push(text.length > MAX_ASSISTANT_CHARS ? "…" + text.slice(-MAX_ASSISTANT_CHARS) : text)
      const did = (turn.actions ?? []).slice(-MAX_ACTIONS)
      if (did.length) lines.push("did:", ...did.map((a) => `  ${redact(a)}`))
      lines.push("")
    }
  }
  return lines.join("\n")
}

/**
 * The summary of the parts read before, given with the next one: the episode the model writes then is of all of it so far, as
 * one reading of the whole would give (extraction and summarize alike; 122a 4, 125a 4).
 */
function summarySoFar(episode) {
  if (!episode?.digest) return ""
  const topics = Array.isArray(episode.topics) && episode.topics.length ? `\ntopics: ${episode.topics.map((t) => redact(String(t))).join(", ")}` : ""
  const chain = episode.chain ? `\nchain: ${redact(String(episode.chain))}` : ""
  return `\n\nSummary of the conversation before this part (the episode you write covers it too):\n${redact(String(episode.digest))}${topics}${chain}`
}

/** A user message in pieces of at most what the model is shown of one, each overlapping the one before a little. */
const WINDOW_OVERLAP = 200
function windows(text) {
  if (text.length <= MAX_USER_CHARS) return [text]
  const out = []
  for (let i = 0; ; i += MAX_USER_CHARS - WINDOW_OVERLAP) {
    out.push(text.slice(i, i + MAX_USER_CHARS))
    if (i + MAX_USER_CHARS >= text.length) return out
  }
}
/**
 * What the model is shown of a part, in the order it was said: the part itself, or, when a user message in it is longer than the
 * model is shown of one, one view up to that message's first piece, then one for each further piece, the turns after it going on
 * from its last piece; so every word of the user's is read (124a 3), each turn after all that came before it (126a 2). Each piece
 * is cut from the words as the model is shown them (redacted; 125a 3) and keeps its message's seq: it is checked against the whole
 * message.
 */
export function views(batch) {
  const out = []
  let current = []
  for (const t of batch) {
    if (t.role !== "user") {
      current.push(t)
      continue
    }
    const w = windows(redact(t.text ?? ""))
    if (w.length === 1) {
      current.push({ ...t, text: w[0], shown: true })
      continue
    }
    w.forEach((piece, k) => {
      if (k > 0) {
        out.push(current)
        current = []
      }
      current.push({ ...t, text: piece, shown: true, window: { k: k + 1, n: w.length } })
    })
  }
  if (current.length) out.push(current)
  return out
}

/** The assistant turn that ends a part, as the start of the next one (or nothing). */
const withLead = (part) => (part.at(-1)?.role === "assistant" ? [part.at(-1)] : [])

/** Batches of a conversation small enough for one call, each beginning at a user message (after the assistant turn it answers). */
export function batches(turns, maxChars = MAX_BATCH_CHARS) {
  const out = []
  let current = []
  let size = 0
  for (const turn of turns) {
    const cost =
      Math.min(turn.text.length, turn.role === "user" ? MAX_USER_CHARS : MAX_ASSISTANT_CHARS) +
      (turn.actions ?? []).slice(-MAX_ACTIONS).reduce((n, a) => n + a.length + 3, 0) +
      60
    if (size + cost > maxChars && current.some((t) => t.role === "user") && turn.role === "user") {
      out.push(current)
      // The assistant's words right before goes along: a "好，就这样" here approves them, and check() needs both (Codex, #73).
      current = withLead(current)
      size = current.reduce((n, t) => n + Math.min(t.text.length, MAX_ASSISTANT_CHARS) + 60, 0)
    }
    current.push(turn)
    size += cost
  }
  if (current.some((t) => t.role === "user")) out.push(current)
  return out
}

// ---------------------------------------------------------------- checking what the model proposed

/**
 * The candidates that may be kept: [{fact, evidence}] plus what was dropped and why. `allowSpecial`: sections the user opened for
 * sensitive facts (health …).
 */
const PERSISTENT_MOOD_CLAIM = /(?:长期|一直|总是|持续|习惯性|chronic|always depressed|persistent mood|chronically)/i

/**
 * The time of an extracted item, computed here and never by the model (M4 Temporal State Engine): the user's time words the model
 * copied ("when"), then the user's own words in the quote, then a calendar date the model copied, else the message time. Every
 * one is anchored at the original message's time and timezone.
 */
export function resolveItemTime({ when = null, occurred = null, text = "", anchorMs, tz }) {
  if (when) {
    const r = resolveTemporal({ text: String(when), anchorMs, tz })
    if (r.resolved_from) return r
  }
  const fromText = resolveTemporal({ text, anchorMs, tz })
  if (fromText.resolved_from) return fromText
  if (occurred) {
    const r = resolveTemporal({ occurred, anchorMs, tz })
    if (r.resolved_from) return r
  }
  return fromText
}

/**
 * Shared M1 normalization & gating used by both background extraction and memory_remember:
 * - Resolves dual-timeline fields from original message timestamp + timezone
 * - Evaluates location tier & exact-address privacy gate
 */
export function enrichFactM1(fact, { tz = null, provenance = null, consent = false, purpose = null, source = null } = {}) {
  const anchorMs = fact.evidence?.find((e) => Number.isFinite(e?.at))?.at ?? fact.valid_from ?? fact.recorded_at ?? null
  const eventTz = normalizeTimezone(fact.event_tz ?? fact.evidence?.find((e) => e?.tz)?.tz ?? tz ?? DEFAULT_TZ())
  const evQuotes = (fact.evidence ?? []).map((e) => e.quote ?? "").join(" ")
  const temporal = Number.isFinite(anchorMs)
    ? fact.when && !fact.occurred
      ? resolveItemTime({ when: fact.when, text: `${fact.text ?? ""} ${evQuotes}`, anchorMs, tz: eventTz })
      : resolveTemporal({ occurred: fact.occurred ?? null, text: `${fact.text ?? ""} ${evQuotes}`, anchorMs, tz: eventTz })
    : {
        occurred: fact.occurred ?? null,
        occurred_at: fact.occurred_at ?? null,
        date_precision: fact.date_precision ?? "unknown",
        event_start_at: fact.event_start_at ?? null,
        event_end_at: fact.event_end_at ?? null,
        event_tz: eventTz,
      }
  const loc = evaluateLocationGate({
    text: [fact.text, fact.condition, evQuotes].filter(Boolean).join(" "),
    slot: fact.slot ?? null,
    tier: fact.location_tier ?? null,
    provenance: provenance ?? fact.provenance ?? "user_asserted",
    consent: !!consent,
    purpose,
    source,
  })
  if (!loc.allowed) return { blocked: loc.reason, gate: loc, fact: null }
  return {
    blocked: null,
    gate: loc,
    fact: {
      ...fact,
      occurred: fact.occurred ?? temporal.occurred ?? null,
      occurred_at: fact.occurred_at ?? temporal.occurred_at ?? null,
      date_precision: fact.date_precision ?? temporal.date_precision ?? "unknown",
      event_start_at: fact.event_start_at ?? temporal.event_start_at ?? null,
      event_end_at: fact.event_end_at ?? temporal.event_end_at ?? null,
      event_tz: temporal.event_tz ?? eventTz,
      location_tier: loc.location_tier,
      location_consent: loc.location_consent,
      inject_default: loc.inject_default,
      source_message_id: fact.source_message_id ?? fact.evidence?.[0]?.source_message_id ?? null,
    },
  }
}

// Keep the original turn identity and position. Removing a whole turn here
// could pair an assistant statement with the wrong subsequent approval.
function forLearning(turn) {
  const text = learningText(turn.text)
  if (text !== turn.text) return { ...turn, text, actions: [] }
  const at = turn.actions?.findIndex((a) => learningText(a) !== a) ?? -1
  if (at < 0) return turn
  return { ...turn, actions: [...turn.actions.slice(0, at), learningText(turn.actions[at])] }
}

export function check(proposed, turns, { allowSpecial = [], tz = null, consent = false, purpose = null, source = "extract" } = {}) {
  turns = turns.map(forLearning)
  const users = new Map(turns.filter((t) => t.role === "user").map((t) => [t.seq, t]))
  const assistants = new Map(turns.filter((t) => t.role === "assistant").map((t) => [t.seq, t]))
  /** The user's message right after an assistant message, when it is the next turn. */
  const replyTo = (seq) => {
    const at = turns.findIndex((t) => t.seq === seq)
    const next = at >= 0 ? turns[at + 1] : undefined
    return next?.role === "user" ? next : undefined
  }
  const kept = []
  const dropped = []
  const affects = []
  const threads = []
  for (const fact of Array.isArray(proposed?.facts) ? proposed.facts : []) {
    const drop = (why) => dropped.push({ why, kind: fact?.kind, section: fact?.section })
    if (!fact || typeof fact.text !== "string" || fact.text.trim().length < 4) {
      drop("empty")
      continue
    }
    fact.kind = KIND_ALIAS[fact.kind] ?? fact.kind
    fact.section = SECTION_ALIAS[fact.section] ?? fact.section ?? SECTION_OF_KIND[fact.kind]
    if (!KINDS.includes(fact.kind) || !SECTIONS.includes(fact.section)) {
      drop(`unknown:${String(fact.kind).slice(0, 20)}/${String(fact.section).slice(0, 20)}`)
      continue
    }
    if (fact.volatility === "volatile" || (fact.kind !== "anti_pattern" && volatile(fact.text))) {
      drop("volatile")
      continue
    }
    // What memory itself holds or lacks is no fact of the user's (M3, isolated run of 2026-12-09: "用户称曾定过验收线…但助手记忆
    // 中没有这两项的具体内容，需用户再次说明后才能记录" was kept as a fact of the project and recalled).
    const own = withoutMemoryTalk(fact.text)
    if (own === null) {
      drop("about_memory")
      continue
    }
    fact.text = own
    const items = Array.isArray(fact.evidence) ? fact.evidence : []
    const evidence = items
      .filter((item) => users.has(item?.seq) && typeof item.quote === "string" && grounded(item.quote, users.get(item.seq).text))
      .map((item) => {
        const u = users.get(item.seq)
        return {
          seq: item.seq,
          source_message_id: u.id ?? null,
          role: "user",
          ...cutQuote(exactly(item.quote.trim(), u.text), 200),
          at: u.at,
          ...(u.tz ? { tz: u.tz } : {}),
        }
      })
    let provenance = "user_asserted"
    let gate = null
    const said = contentOf(fact)
    /** An approval counts right after what it approves, not hours later. */
    const prompt = (before, reply) => typeof before?.at !== "number" || typeof reply?.at !== "number" || reply.at - before.at <= RATIFY_MS
    if (fact.provenance === "user_ratified") {
      // The assistant's conclusion counts only with the user's approval in the very next message: both are kept as evidence.
      // The words quoted from the assistant must say the fact, as the user's must when it is theirs (below).
      const concluded = items.find(
        (item) =>
          assistants.has(item?.seq) && typeof item.quote === "string" && grounded(item.quote, assistants.get(item.seq).text) && backs(item.quote, assistants.get(item.seq).text, said),
      ) ?? items.find((item) => assistants.has(item?.seq) && typeof item.quote === "string" && grounded(item.quote, assistants.get(item.seq).text))
      const reply = concluded ? replyTo(concluded.seq) : undefined
      if (concluded && reply && ratifies(reply.text) && prompt(assistants.get(concluded.seq), reply) && backs(concluded.quote, assistants.get(concluded.seq).text, said)) {
        provenance = "user_ratified"
        evidence.push({ seq: concluded.seq, role: "assistant", ...cutQuote(concluded.quote.trim(), 200), at: assistants.get(concluded.seq).at })
        if (!evidence.some((e) => e.seq === reply.seq)) evidence.push({ seq: reply.seq, role: "user", ...cutQuote(reply.text.trim(), 40), at: reply.at })
      } else if (concluded || !evidence.length) {
        // A conclusion the user's next words did not approve is not kept, whatever else is quoted with it: their reply (a
        // "好像不对") is no assertion of the proposal (Codex on #73).
        drop(concluded ? "not_ratified" : "ungrounded")
        continue
      }
    }
    if (!evidence.length) {
      drop("ungrounded")
      continue
    }
    // Resting only on the user asking what they said before ("我之前给 Atlas 定过什么？"): the user stated nothing, and what the
    // fact says is the assistant's answer about its own record (review of 75e468e, D6: by what it rests on, not its wording).
    if (evidence.every((e) => e.role === "assistant" || recallQuestion(users.get(e.seq)?.text, e.quote))) {
      drop("recall_question")
      continue
    }
    // The user's own statement only when the words they are quoted with carry it. Else it may be what they approved: a plain
    // approval right after the assistant said it. Else it waits, unverified, and is told to nobody.
    if (provenance === "user_asserted" && !evidence.some((e) => backs(e.quote, users.get(e.seq).text, said))) {
      const approved = evidence
        .map((e) => {
          const at = turns.findIndex((t) => t.seq === e.seq)
          const before = at > 0 && turns[at - 1].role === "assistant" ? turns[at - 1] : null
          const reply = users.get(e.seq)
          return before && ratifies(reply.text) && prompt(before, reply) && carried(said, shownOf(before), 0.4) ? { before, reply } : null
        })
        .find(Boolean)
      if (approved) {
        provenance = "user_ratified"
        evidence.length = 0
        evidence.push(
          { seq: approved.reply.seq, role: "user", ...cutQuote(approved.reply.text.trim(), 40), at: approved.reply.at },
          { seq: approved.before.seq, role: "assistant", quote: sentenceFor(shownOf(approved.before), said), at: approved.before.at },
        )
      } else {
        provenance = "unverified"
        gate = "unbacked"
      }
    }
    // Background proposals and manual remembers have identical withdrawal
    // boundaries. A short instruction about several values does not authorize
    // keeping all of them in a feedback record, even after ratification.
    if ((separateValues(fact.text) && !ratifiedPair(fact.kind, provenance, evidence)) || evidence.some((e) => separateValues(e.quote))) {
      drop("separate_statements")
      continue
    }
    // Only heard, never typed: the words may be someone else's or misheard, so it waits for the user to confirm it.
    const fromUser = evidence.filter((e) => e.role !== "assistant")
    if (fromUser.length && fromUser.every((e) => users.get(e.seq)?.heard)) {
      gate ??= "heard"
      for (const e of fromUser) e.heard = users.get(e.seq).heard
    }
    if (fact.certainty === "inferred" && new Set(evidence.map((e) => e.seq)).size < 2 && ["pattern", "type"].some((k) => k === fact.kind || k === fact.section)) {
      drop("pattern_single_evidence")
      continue
    }
    // Everything kept with the fact: the sentence, condition, details and the quotes (Codex on #73: a diagnosis in the quote).
    const parts = [fact.text, fact.condition, ...(fact.detail && typeof fact.detail === "object" ? Object.values(fact.detail) : []), ...evidence.map((e) => e.quote)]
      .filter((v) => typeof v === "string")
      .join(" ")
    // The same for what the model read: the sentence, its condition and details, and the quotes.
    const why = never(parts) ?? never(fact.text) ?? evidence.map((e) => never(e.quote)).find(Boolean)
    if (why) {
      drop(why)
      continue
    }
    if (fact.kind === "anti_pattern" && !antiPattern(fact.detail).tried) {
      drop("anti_pattern_without_tried")
      continue
    }
    // Every part that is kept counts, not only the sentence (Codex on #73: a diagnosis in `condition` went in as normal).
    const special = fact.sensitivity === "special" || fact.section === "health" || SPECIAL.test(parts)
    // Consent follows what the words are about, not only the section the model gave the fact (Codex on #73: a diagnosis quoted
    // for a communication preference was kept with health closed): a sensitive category needs health open, as every reader asks.
    if ((special && !allowSpecial.includes(fact.section)) || !specialAllowed(parts, allowSpecial)) {
      drop("special_not_allowed")
      continue
    }
    const memoryType =
      fact.kind === "anti_pattern"
        ? "procedural"
        : ["procedural", "semantic", "episodic"].includes(fact.memory_type)
          ? fact.memory_type
          : fact.kind === "feedback"
            ? "procedural"
            : fact.kind === "decision" || fact.kind === "event"
              ? "episodic"
              : "semantic"
    // Whether it lasts, by the user's words it rests on: the sentences their quotes stand in (and the assistant's, when the
    // user approved what it said).
    if (!gate) {
      const words = evidence.map((e) => sentenceAround((e.role === "assistant" ? assistants : users).get(e.seq)?.text ?? "", e.quote)).join("\n")
      const waits = lasting({ kind: fact.kind, memory_type: memoryType, certainty: fact.certainty }, words)
      if (waits === "one_time") {
        drop("one_time")
        continue
      }
      gate = waits
    }
    const occurred = typeof fact.occurred === "string" && /^\d{4}-\d{2}(-\d{2})?/.test(fact.occurred) ? fact.occurred.slice(0, 10) : null
    // Whether the user's sentences behind it correct something (reconcile promotes a correction only then: D1/D2).
    const correctsSaid = CORRECTING.test(evidence.filter((e) => e.role !== "assistant").map((e) => sentenceAround(users.get(e.seq)?.text ?? "", e.quote)).join("\n"))
    const baseCandidate = {
      ...(correctsSaid ? { corrects_in_words: true } : {}),
      kind: fact.kind,
      section: fact.section,
      slot: typeof fact.slot === "string" && slotShaped(fact.slot) && !never(fact.slot) ? fact.slot : null,
      text: fact.text.trim().slice(0, 400),
      lang: /[㐀-鿿]/.test(fact.text) ? "zh" : "en",
      certainty: fact.certainty === "inferred" ? "inferred" : "stated",
      confidence: Math.max(0.3, Math.min(1, Number(fact.confidence) || 0.7)),
      occurred,
      condition: condition(fact.condition),
      sensitivity: special ? "special" : fact.sensitivity === "personal" ? "personal" : "normal",
      ttl_days: fact.kind === "emotion" ? Math.min(Number(fact.ttl_days) || 14, 30) : (daysOf({ kind: fact.kind, ttl_days: fact.ttl_days, occurred }) ?? (Number.isInteger(fact.ttl_days) ? fact.ttl_days : null)),
      entities: (Array.isArray(fact.entities) ? fact.entities : [])
        .map((e) => (typeof e === "string" ? { name: e } : e))
        .filter((e) => e && typeof e.name === "string" && e.name.trim() && !never(e.name))
        .map((e) => ({
          name: e.name.trim().slice(0, 60),
          aliases: (Array.isArray(e.aliases) ? e.aliases : []).filter((a) => typeof a === "string" && !never(a)).map((a) => a.trim().slice(0, 60)).slice(0, 8),
          ...(typeof e.kind === "string" && !never(e.kind) ? { kind: e.kind } : {}),
        }))
        .slice(0, 8),
      ...(fact.kind === "anti_pattern" ? { detail: antiPattern(fact.detail) } : {}),
      relations: (Array.isArray(fact.relations) ? fact.relations : [])
        .filter((r) => r && typeof r.src === "string" && typeof r.dst === "string" && typeof r.rel === "string" && ![r.src, r.rel, r.dst].some((v) => never(v)))
        .map((r) => ({ src: r.src, rel: r.rel, dst: r.dst }))
        .slice(0, 6),
      scope: never(String(fact.scope ?? "")) ? "global" : scopeOf(fact.scope),
      provenance,
      memory_type: memoryType,
      evidence,
      status: gate || fact.kind === "pattern" || fact.section === "type" ? "candidate" : "active",
      ...(gate ? { gate } : {}),
      ...(fact.location_tier ? { location_tier: fact.location_tier } : {}),
      ...(fact.thread_topic ? { thread_topic: String(fact.thread_topic).slice(0, 100), thread_state: fact.thread_state ? String(fact.thread_state).slice(0, 80) : null, thread_transition: fact.thread_transition ?? "progress" } : {}),
    }
    const enriched = enrichFactM1(baseCandidate, {
      tz,
      provenance: baseCandidate.certainty === "inferred" ? "model_inferred" : provenance,
      consent,
      purpose,
      source,
    })
    if (enriched.blocked) {
      drop(enriched.blocked)
      continue
    }
    const finalFact = enriched.fact
    // M1 Affect rule:
    // - single-turn negative words never justify a persistent mood claim
    // - observed/inferred affect stays observation_only (not auto-persisted as a confirmed fact row)
    if (finalFact.kind === "emotion" && finalFact.certainty === "inferred") {
      if (new Set(evidence.map((e) => e.seq)).size < 2 && PERSISTENT_MOOD_CLAIM.test(finalFact.text)) {
        drop("single_turn_persistent_mood")
        continue
      }
      const u0 = evidence[0]
      affects.push({
        emotion: finalFact.text.slice(0, 40),
        valence: "neutral",
        intensity: 0.5,
        cause: finalFact.text,
        context: u0?.quote ?? "",
        evidence_quote: u0?.quote ?? "",
        source_message_id: u0?.source_message_id ?? null,
        seq: u0?.seq ?? null,
        occurred_at: finalFact.occurred_at ?? u0?.at ?? Date.now(),
        occurred: finalFact.occurred ?? null,
        date_precision: finalFact.date_precision ?? "day",
        event_tz: finalFact.event_tz ?? null,
        evidence_type: "observed",
        confidence: finalFact.confidence,
        sensitivity: finalFact.sensitivity,
      })
      continue
    }
    kept.push(finalFact)
  }

  for (const raw of Array.isArray(proposed?.affects) ? proposed.affects : []) {
    if (!raw || typeof raw.emotion !== "string" || typeof raw.quote !== "string" || !users.has(raw.seq)) continue
    const u = users.get(raw.seq)
    if (!grounded(raw.quote, u.text)) {
      dropped.push({ why: "affect_ungrounded", kind: "affect" })
      continue
    }
    // Only heard, never typed (speech recognition: maybe misheard, maybe someone else): not written, as no fact from it is
    // written without the user's confirmation (Codex round 9 on #101).
    if (u.heard) {
      dropped.push({ why: "heard_unconfirmed", kind: "affect" })
      continue
    }
    const combined = `${raw.emotion} ${raw.cause ?? ""} ${raw.context ?? ""} ${raw.quote}`
    if (never(combined)) {
      dropped.push({ why: never(combined), kind: "affect" })
      continue
    }
    const evidenceType = raw.evidence_type === "explicit" ? "explicit" : "observed"
    if (evidenceType === "observed" && PERSISTENT_MOOD_CLAIM.test(`${raw.emotion} ${raw.cause ?? ""}`)) {
      dropped.push({ why: "single_turn_persistent_mood", kind: "affect" })
      continue
    }
    const special = raw.sensitivity === "special" || SPECIAL.test(combined)
    if ((special && !allowSpecial.includes("health")) || !specialAllowed(combined, allowSpecial)) {
      dropped.push({ why: "special_not_allowed", kind: "affect" })
      continue
    }
    const anchorMs = Number.isFinite(u.at) ? u.at : Date.now()
    const temp = resolveItemTime({ when: raw.when ?? null, occurred: raw.occurred ?? null, text: raw.quote, anchorMs, tz: u.tz ?? tz ?? DEFAULT_TZ() })
    affects.push({
      emotion: raw.emotion.trim().slice(0, 40),
      valence: ["positive", "negative", "neutral", "mixed"].includes(raw.valence) ? raw.valence : "neutral",
      intensity: Math.max(0, Math.min(1, Number(raw.intensity) || 0.5)),
      cause: raw.cause ? String(raw.cause).trim().slice(0, 240) : null,
      context: raw.context ? String(raw.context).trim().slice(0, 240) : null,
      // the user's very words, as a fact's quote is kept (exactly): what it was read from is found in the message by them, and
      // a work fact said apart from it is told apart by them (access.mjs apart; 219a 1: "TERRIFIED" quoted as "terrified")
      ...(({ quote, whole }) => ({ evidence_quote: quote, quote_whole: whole }))(cutQuote(exactly(raw.quote.trim(), u.text), 400)),
      source_message_id: u.id ?? null,
      seq: u.seq,
      occurred_at: temp.occurred_at ?? anchorMs,
      occurred: temp.occurred ?? null,
      date_precision: temp.date_precision ?? "day",
      event_tz: temp.event_tz,
      evidence_type: evidenceType,
      confidence: Math.max(0, Math.min(1, Number(raw.confidence) || (evidenceType === "explicit" ? 0.85 : 0.6))),
      sensitivity: special ? "special" : raw.sensitivity === "personal" ? "personal" : "normal",
    })
  }

  for (const raw of Array.isArray(proposed?.threads) ? proposed.threads : []) {
    if (!raw || typeof raw.topic !== "string" || typeof raw.summary !== "string" || typeof raw.quote !== "string" || !users.has(raw.seq)) continue
    const u = users.get(raw.seq)
    if (!grounded(raw.quote, u.text)) {
      dropped.push({ why: "thread_ungrounded", kind: "thread" })
      continue
    }
    // A plan cancelled or a state changed only by heard words (a misrecognition, an overheard conversation) is not written:
    // facts from heard words wait for confirmation, and a thread event would act at once (Codex round 9 on #101).
    if (u.heard) {
      dropped.push({ why: "heard_unconfirmed", kind: "thread" })
      continue
    }
    const combined = `${raw.topic} ${raw.summary} ${raw.state ?? ""} ${raw.quote}`
    if (never(combined) || !specialAllowed(combined, allowSpecial)) {
      dropped.push({ why: never(combined) ?? "special_not_allowed", kind: "thread" })
      continue
    }
    const loc = evaluateLocationGate({ text: combined, provenance: "model_inferred", consent: false })
    if (!loc.allowed) {
      dropped.push({ why: loc.reason, kind: "thread" })
      continue
    }
    const anchorMs = Number.isFinite(u.at) ? u.at : Date.now()
    const temp = resolveItemTime({ when: raw.when ?? null, occurred: raw.occurred ?? null, text: raw.quote, anchorMs, tz: u.tz ?? tz ?? DEFAULT_TZ() })
    threads.push({
      topic: raw.topic.trim().slice(0, 100),
      summary: raw.summary.trim().slice(0, 240),
      state: raw.state ? String(raw.state).trim().slice(0, 80) : null,
      transition: raw.transition ?? "progress",
      corrects: raw.corrects === true || raw.transition === "corrected",
      // the user's very words, as a fact's quote is kept (exactly): what it was read from is found in the message by them, and
      // a work fact said apart from it is told apart by them (access.mjs apart; 219a 1: "TERRIFIED" quoted as "terrified")
      evidence_quote: exactly(raw.quote.trim(), u.text).slice(0, 400),
      source_message_id: u.id ?? null,
      seq: u.seq,
      occurred_at: temp.occurred_at ?? anchorMs,
      occurred: temp.occurred ?? null,
      date_precision: temp.date_precision ?? "day",
      event_start_at: temp.event_start_at ?? null,
      event_end_at: temp.event_end_at ?? null,
      event_tz: temp.event_tz,
      confidence: Math.max(0, Math.min(1, Number(raw.confidence) || 0.8)),
      evidence_type: raw.evidence_type === "observed" ? "observed" : "explicit",
      scope: never(String(raw.scope ?? "")) ? "global" : scopeOf(raw.scope),
      category: raw.category ? String(raw.category).slice(0, 32) : "life_event",
    })
  }

  return { kept, dropped, affects, threads }
}

// ---------------------------------------------------------------- reconciling with what is known

const RECONCILE = `You maintain a memory about one user. For each NEW fact you get the closest facts already stored, each with its kind, scope (global, a project, a host), how it was established (the user said it, or approved the assistant's conclusion), its condition, the date it was recorded and the user's own words behind it. Decide for each new fact:
- "add": it is new information.
- "duplicate": an existing fact says the same (give its id).
- "supersede": it replaces an existing fact that is no longer true, e.g. a changed preference, plan, location or state (give its id).
- "conditional": both hold, under different conditions; give the id and the condition under which the NEW fact holds, in at most 8 words (e.g. "在工作项目中"), never an explanation.
- "dispute": it contradicts a stable, well-established fact in passing (a one-off remark, possibly a mistake); give the id.
Judge by the dates and the user's words: for something that changes (a setup, a plan, a choice) the newer statement wins; facts of different scopes are never duplicates of each other; a fact with a condition does not replace one without. An anti_pattern (an approach that failed or was rejected) is never replaced by the approach used instead: both stay.
Answer JSON only: {"decisions": [{"index": <new fact index>, "action": "...", "id": "<existing id or null>", "condition": "<or null>"}]}`

const RECONCILE_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["decisions"],
  properties: {
    decisions: {
      type: "array",
      items: {
        type: "object",
        additionalProperties: false,
        required: ["index", "action"],
        properties: {
          index: { type: "integer" },
          action: { type: "string", enum: ["add", "duplicate", "supersede", "conditional", "dispute"] },
          id: { type: ["string", "null"] },
          condition: { type: ["string", "null"] },
        },
      },
    },
  },
}

const same = (a, b) => normal(a) === normal(b)

/**
 * Writes candidates into the store, each reconciled with its neighbours. `neighbours(fact)` gives [{id, text, recorded_at, score}]
 * from recall (dense where it can). Returns counts per action.
 */
/**
 * `replaces`: facts that whoever speaks for the user says these words make out of date (memory_remember): each becomes history behind
 * the fact the words now hold under. They are no twins of it, however alike: a corrected value reads much like the old one.
 * Correcting is not taking back: nothing is withdrawn, and what else was said in the same words stays what it was (audit of
 * 250 runs, 2026-12-14: with no way to say it, a correction was a forget, and the rest of the user's message went with it).
 */
export async function reconcile(given) {
  // What is read of a conversation is written as it is settled: one that was stopped is read again, and meets what it wrote.
  if (given.actor !== "user") {
    const steps = placing(given)
    for (let next = steps.next(); ; ) {
      if (next.done) return next.value
      let answer
      try {
        await given.watch?.()
        answer = await answered(given, next.value)
        // and once it is answered, before anything is written from it (114a 2)
        await given.watch?.()
      } catch (error) {
        next = steps.throw(error)
        continue
      }
      next = steps.next(answer)
    }
  }
  return atOnce(given)
}

// `hold()`: what the request is handed off under, as it stands now (the part's conversation and every one its neighbours stand in;
// 131a 5)
const answered = ({ ask, neighbours, watch, hold, vouch, store }, wanted) => {
  if (wanted.near) return neighbours(wanted.near)
  // the stored facts a prompt will carry, as one snapshot through the hand-off boundary (132a 1); with none (no Core), as stored
  if (wanted.vouch) return Promise.resolve(vouch ? vouch(wanted.vouch) : wanted.vouch.map((id) => store.fact(id)).filter(Boolean))
  const held = hold?.() ?? null
  return ask({ ...wanted.ask, ...(watch ? { fence: watch } : {}), ...(held ? { hold: held } : {}) })
}

/**
 * What the user says now (memory_remember) is written whole or not at all, with all it replaces, in one transaction: a stop, or
 * another program that has the file, leaves no new fact beside the one it was to replace (12-14 review 24). What has to be waited
 * for on the way (which facts are near, a model) is waited for with nothing written and no lock held: the writing is begun again
 * with the answer, on Memory as it is by then.
 *
 * `may(fact)`: whether whoever asks may change that fact. Not only the facts they named: a value placed in a slot ends the one
 * that held it, or cuts its history. Which facts are changed is found by doing it and taking it back, so that no way to change
 * one is left out, and they are all asked about before anything is done.
 */
async function atOnce({ may = null, ...given }) {
  const { store } = given, answers = []
  const run = () => {
    const steps = placing({ ...given, may })
    let next = steps.next()
    for (let n = 0; !next.done; n++) {
      if (!answers[n]) throw Object.assign(new Error("an answer is waited for"), { wanted: next.value })
      next = answers[n].error ? steps.throw(answers[n].error) : steps.next(answers[n].value)
    }
    return next.value
  }
  const changedBy = (fn) => {
    let changed = null
    try {
      store.immediateTx(() => {
        changed = store.changing(fn).changed
        throw changed
      })
    } catch (error) {
      if (error !== changed || !changed) throw error
    }
    return changed
  }
  for (;;)
    try {
      return store.immediateTx(() => {
        if (!may) return run()
        const all = changedBy(run)
        if (!all.every((id) => may(store.fact(id)))) throw notTheirs()
        const { value, changed } = store.changing(run)
        if (changed.some((id) => !all.includes(id))) throw notTheirs()
        return value
      })
    } catch (error) {
      if (!error?.wanted) throw error
      answers.push(await answered(given, error.wanted).then((value) => ({ value }), (error) => ({ error })))
    }
}
/** An error that says what the part was made from no longer stands (a withdrawal, Core's view, a rewind, the lease): never the
 * model's or the part's fault, never split, refused or counted; the part is given up and read again (115a 1). */
export const fencedOut = (error) => !!error && (error.fenced === true || ["WITHDRAWN", "REWOUND", "LEASE_LOST"].includes(error.code))
const notTheirs = () => Object.assign(new Error("it would change a fact that whoever asks may not change"), { code: "NOT_THEIRS" })

function* placing({ replaces = [], ...given }) {
  const { store, actor = "extract" } = given
  let id = null
  const counts = yield* place({ ...given, apart: new Set(replaces), holds: (at) => (id = at) })
  if (!replaces.length || !id) return counts
  // one value at a time (a slot): placing the new one has done it for some
  for (const old of replaces) store.correct(old, id, actor)
  return { ...counts, id, replaced: replaces.filter((old) => old !== id && store.fact(old)?.status === "superseded") }
}

function* place({ store, candidates, session, actor = "extract", extractor, allowSpecial = [], ownFault = null, fence = null, apart = new Set(), may = null, holds = () => {} }) {
  // one that whoever asks may not change is none to add to, nor to be told of
  const theirs = (fact) => !!fact && (!may || may(fact))
  fence?.()
  const counts = { add: 0, duplicate: 0, supersede: 0, conditional: 0, dispute: 0 }
  const asks = []
  // When the user said it is when it holds from (valid time); the store records when it was written (transaction time).
  // Without this a fact read from January's conversation started today: a feeling looked fresh, ages were wrong (Codex, #73).
  const said = (fact) => {
    const times = fact.evidence.map((e) => e.at).filter((t) => typeof t === "number")
    const occurred = typeof fact.occurred === "string" ? Date.parse(fact.occurred) : NaN
    const temporal = Number.isFinite(fact.occurred_at) ? fact.occurred_at : NaN
    const first = times.length ? Math.min(...times) : undefined
    // A date that names only the day (month, year) the user said it in is no earlier than the moment they said it (round 12,
    // 2026-12-11: 「更正：…改为整秒 mm:ss」 dated 2026-12-11 started at that day's midnight, before the 11:20 rule it corrects,
    // and was placed as replaced by it). The period is read in any time zone (UTC−12 … UTC+14).
    const period = typeof fact.occurred === "string" && fact.occurred.trim().match(/^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$/)
    if (Number.isFinite(occurred) && period && first !== undefined) {
      const [, y, m, d] = period.map(Number)
      const end = d ? Date.UTC(y, m - 1, d + 1) : m ? Date.UTC(y, m, 1) : Date.UTC(y + 1, 0, 1)
      if (first >= occurred - 14 * 3_600_000 && first < end + 12 * 3_600_000) return first
    }
    return Number.isFinite(occurred) ? occurred : Number.isFinite(temporal) ? temporal : first
  }
  // When the user last said it: what a forget is weighed against (said() places it on the timeline, by its stated date or first
  // sighting; a restatement after the forget, whatever date it carries, is new: Claude review on #73, round 27).
  const heard = (fact) => {
    const times = fact.evidence.filter((e) => e.role !== "assistant").map((e) => e.at).filter((t) => typeof t === "number")
    return times.length ? Math.max(...times) : undefined
  }
  const write = (fact, patch = {}) => {
    const id = store.add({ ...fact, ...patch, valid_from: patch.valid_from ?? said(fact), evidence: fact.evidence.map((e) => ({ ...e, session_id: session })), extractor }, actor)
    holds(id)
    // The session that stated it is kept on the fact as a promoting one would be (Claude review on #73, round 8): an observed
    // twin read after it no longer keeps it stated once every stating session is deleted, whatever order they were read in.
    if (fact.status !== "candidate") store.confirmedBy?.(id, session)
    if (fact.kind === "emotion" && fact.certainty !== "inferred") {
      const u0 = fact.evidence?.find((e) => e.role !== "assistant") ?? fact.evidence?.[0]
      if (u0?.quote) {
        store.addAffect?.(
          {
            session_id: session,
            source_message_id: u0.source_message_id ?? fact.source_message_id ?? null,
            seq: u0.seq ?? null,
            emotion: fact.text.slice(0, 40),
            valence: "neutral",
            intensity: 0.7,
            cause: fact.text,
            context: u0.quote,
            evidence_quote: u0.quote,
            occurred_at: fact.occurred_at ?? said(fact) ?? u0.at ?? Date.now(),
            occurred: fact.occurred ?? null,
            date_precision: fact.date_precision ?? "day",
            event_tz: fact.event_tz ?? null,
            evidence_type: "explicit",
            confidence: fact.confidence ?? 0.85,
            status: fact.status === "candidate" ? "candidate" : "active",
            sensitivity: fact.sensitivity ?? "normal",
            fact_id: id,
          },
          actor,
        )
      }
    }
    if (fact.thread_topic) {
      const u0 = fact.evidence?.find((e) => e.role !== "assistant") ?? fact.evidence?.[0]
      if (u0?.quote) {
        store.upsertThreadEvent?.(
          {
            topic: fact.thread_topic,
            summary: fact.text,
            state: fact.thread_state ?? fact.text,
            transition: fact.thread_transition ?? "progress",
            evidence_quote: u0.quote,
            session_id: session,
            source_message_id: u0.source_message_id ?? fact.source_message_id ?? null,
            seq: u0.seq ?? null,
            occurred_at: fact.occurred_at ?? said(fact) ?? u0.at ?? Date.now(),
            occurred: fact.occurred ?? null,
            date_precision: fact.date_precision ?? "day",
            event_start_at: fact.event_start_at ?? null,
            event_end_at: fact.event_end_at ?? null,
            event_tz: fact.event_tz ?? null,
            confidence: fact.confidence ?? 0.8,
            scope: fact.scope ?? "global",
            fact_id: id,
          },
          actor,
        )
      }
    }
    return id
  }
  /**
   * A candidate confirmed by a stated fact: active (or the status `patch` gives), stated, confirmed when the user said it.
   * Returns the id the stated words now hold under: a candidate past its days (from where it would begin) is expired, and the
   * stated words are a fact of their own that takes over the replacement it was waiting for (Codex on #73).
   */
  const promote = (id, fact, patch = {}) => {
    const held = store.fact(id)
    if (held && expired({ ...held, ...patch })) {
      // The replacement it was waiting for goes with the user's words, fresh evidence, on the usual timeline (Codex on #73);
      // what waited on it waits on the words that took its place (Claude review on #73, round 17: they waited on nothing).
      const added = write(fact, { ...patch, ...(held.replaces && !held.slot ? { replaces: held.replaces } : {}) })
      store.db.query("UPDATE facts SET replaces = ? WHERE replaces = ? AND id != ?").run(added, id, added)
      store.update(id, { status: "expired" }, actor, "expire")
      store.applyReplacement(added, actor)
      return added
    }
    absorb(id, fact)
    // What it waited for (its gate) is met by these words, and they are how it is established now.
    const settled = held?.gate || held?.provenance === "unverified" ? { gate: null, provenance: fact.provenance === "user_ratified" ? "user_ratified" : "user_asserted" } : {}
    store.update(id, { status: "active", certainty: "stated", ...(actor === "user" ? { confirmed: true } : {}), ...settled, ...patch }, actor, "promote")
    // The replacement it was waiting for applies now, as when consolidate() promotes it (Codex on #73).
    store.applyReplacement(id, actor)
    // Which session promoted it: deleting it (and every other that stated it) takes the promotion back (Claude review on #73, round 4).
    store.confirmedBy?.(id, session)
    return id
  }
  // Special words (a diagnosis in a quote) join only a special fact of the same section: a fact's evidence is shown wherever
  // the fact is, and a section is opened and closed on its own (Codex on #73: "抑郁症让我睡不好" came back through
  // memory_search's said on a normal fact, then on a special communication fact with health closed). Normal words join only a
  // normal fact, never hidden behind a special one. Otherwise the words are a fact of their own, in their own section.
  const isSpecial = (fact) => fact.sensitivity === "special" || fact.evidence.some((e) => SPECIAL.test(String(e.quote ?? "")))
  // Special in its own words (text, condition, detail, or a health fact), not only in the user's quote.
  const ownSpecial = (fact) =>
    fact.section === "health" ||
    SPECIAL.test([fact.text, fact.condition ?? "", ...(fact.detail && typeof fact.detail === "object" ? Object.values(fact.detail).filter((v) => typeof v === "string") : [])].join(" "))
  const mergeable = (id, fact) => {
    const target = store.fact(id)
    if (!target) return false
    const special = target.sensitivity === "special"
    if (!isSpecial(fact)) return !special
    if (special) return target.section === fact.section
    // Special only in the quote: the same value said again joins it, the special words withheld (absorb), so a slot keeps one
    // value at a time (Claude review on #73, round 16: a copy kept beside it stayed in force after the value changed).
    return !ownSpecial(fact)
  }
  /**
   * A fact in force past its days, met by the same words again: expired now (history), so the words are written as a fact of
   * their own from when they were said (Codex on #73: merged, the restatement kept the old start and vanished with it).
   */
  const lapses = (id) => {
    const held = store.fact(id)
    if (!held || !["active", "disputed"].includes(held.status) || !expired(held)) return false
    store.update(id, { status: "expired" }, actor, "expire")
    return true
  }
  /** The same fact said again: its evidence, and its names and relations too (Codex on #73: a new alias was dropped). */
  const absorb = (id, fact) => {
    holds(id)
    // Into a fact that is not special, special words are never kept: when, where and in which turn it was said again is
    // (timelines and "said again" count it), the quote left empty (round 16), and names that are special stay out too.
    const withhold = store.fact(id)?.sensitivity !== "special" && isSpecial(fact)
    for (const e of fact.evidence) store.addEvidence(id, { ...e, by: "extract", session_id: session, ...(withhold && SPECIAL.test(String(e.quote ?? "")) ? { quote: "" } : {}) })
    // A candidate that waited because no words of the user's carried it (unbacked, not ratified), said now in words that do: it
    // waits from here on only for what these words wait for (to be said again, or nothing), so that later sightings can
    // establish it (Codex on #75: its gate stayed, and the user repeating it on other days never brought it into force).
    const held = store.fact(id)
    if (held?.status === "candidate" && UNGROUNDED.includes(held.gate) && !UNGROUNDED.includes(fact.gate ?? null) && fact.provenance !== "unverified")
      store.update(id, { gate: fact.gate ?? null, provenance: fact.provenance === "user_ratified" ? "user_ratified" : "user_asserted",
        // Its sightings count from these words on: what was read before them is no statement of the user's.
        counted_from: Math.min(...fact.evidence.map((e) => e.at).filter((at) => Number.isFinite(at)), Date.now()) }, actor, "ground")
    if (!withhold) return store.gather(id, fact)
    const plain = (v) => typeof v !== "string" || !SPECIAL.test(v)
    store.gather(id, {
      entities: (fact.entities ?? []).filter((e) => plain(typeof e === "string" ? e : e?.name)).map((e) => (typeof e === "string" ? e : { ...e, aliases: (e.aliases ?? []).filter(plain) })),
      relations: (fact.relations ?? []).filter((r) => plain(r.src) && plain(r.rel) && plain(r.dst)),
    })
  }
  /** Stated words added to a fact a stated session promoted: one more session that keeps it promoted. */
  const confirms = (id, fact) => {
    if (fact.status !== "candidate") store.confirmedBy?.(id, session, { promoted: true })
  }
  /**
   * The user (memory_remember) or a stated fact meeting a disputed twin: the fact holds again, and its strong contradictions
   * count from here (Claude review on #73, round 9: it only gained evidence and stayed disputed, and feedback counts strong
   * contradictions over the fact's whole life, so one more would have disputed it again at once).
   */
  const reaffirms = (id, fact) => {
    if (actor !== "user" && fact.status === "candidate") return false
    if (store.fact(id)?.status !== "disputed" || lapses(id) || !mergeable(id, fact)) return false
    absorb(id, fact)
    store.update(id, { status: "active", certainty: "stated", ...(actor === "user" ? { confirmed: true } : {}) }, actor, "reaffirm")
    confirms(id, fact)
    store.db.query("UPDATE injections SET strong = 0 WHERE fact_id = ?").run(id)
    counts.reaffirmed = (counts.reaffirmed ?? 0) + 1
    return true
  }
  const sameScopeCompat = (aScope, bScope) => {
    const a = aScope ?? "global"
    const b = bScope ?? "global"
    if (a === b) return true
    if (a.startsWith("repo:") && b.startsWith("repo:")) return a === b
    return a === "global" || b === "global"
  }
  // What the user took back is checked again after every wait, right before anything is written or asked of a model with it: a
  // forget or an erase made while this read waited (on the search, on the model) is honoured (78a 2).
  const keptOut = (fact) =>
    actor !== "user" &&
    (!(store.withoutForgotten ? store.withoutForgotten(session, fact) : fact) ||
      fact.evidence?.some((e) => store.workingIgnored?.(session, e.seq)) ||
      store.wasForgotten?.(session, fact) ||
      store.tombstoned?.(fact, heard(fact) ?? Date.now()))
  for (const read of candidates) {
    // A fact read from the turn that asked for a forget does not carry the forgotten value back (store.withoutForgotten).
    const fact = actor !== "user" && store.withoutForgotten ? store.withoutForgotten(session, read) : read
    if (!fact) {
      counts.forgotten = (counts.forgotten ?? 0) + 1
      continue
    }
    // What the user took back is not read back in from the same turns (memory_forget before the session was extracted).
    // Nor what the user forgot by value, from any conversation said before they forgot it (a tombstone: the user's decision of
    // 2026-12-01). Said again after, it is new.
    if (actor !== "user" && (fact.evidence?.some((e) => store.workingIgnored?.(session, e.seq)) || store.wasForgotten?.(session, fact) || store.tombstoned?.(fact, heard(fact) ?? Date.now()))) {
      counts.forgotten = (counts.forgotten ?? 0) + 1
      continue
    }
    // A slot has one value at a time: the same value is the same fact, another one takes its place.
    if (fact.slot) {
      const scope = fact.scope ?? "global"
      const cnd = fact.condition ?? null
      const held = store.bySlot(fact.slot, scope, cnd)
      // What the user stated is placed among stated values only: a candidate (a pattern seen once, unconfirmed) holds no slot
      // (Claude review on #73, round 3: Berlin read late became history behind a London candidate and Paris stayed current).
      const stated = fact.status !== "candidate"
      let current = stated ? held.filter((item) => item.status !== "candidate") : held
      // The same value is the same fact only when it was said at or after the current one began: said before, it is an earlier
      // interval of its own (Codex on #73: Paris in January, read after Paris in March, merged away January).
      const said0 = said(fact) ?? Date.now()
      // The same value disputed, with no other stated value in force: it holds again (round 9; bySlot leaves disputed ones out).
      if (!current.length) {
        const disputed = store.db.query("SELECT id, text FROM facts WHERE slot = ? AND scope = ? AND condition IS ? AND status = 'disputed'").all(fact.slot, scope, cnd).find((item) => same(item.text, fact.text))
        if (disputed && reaffirms(disputed.id, fact)) continue
      }
      const equal = current.find((item) => same(item.text, fact.text) && (item.valid_from ?? item.recorded_at) <= said0)
      // The same value said in special words: kept beside the normal one, not merged into it and not replacing it (Codex on #73).
      // The same value past its days: expired, and the words written from when they were said (lapses).
      if ((equal && (lapses(equal.id) || !mergeable(equal.id, fact))) || (!equal && current.some((item) => same(item.text, fact.text) && !mergeable(item.id, fact)))) {
        // Beside its copy it is still a value on the timeline: another value that held when it was said ends there, and it ends
        // where the next other value began (Claude review on #73, round 17: a normal copy said before its special twin ran on
        // beside the values between them).
        const next = store.db
          .query(
            `SELECT id, text, COALESCE(valid_from, recorded_at) AS start FROM facts WHERE slot = ? AND scope = ? AND condition IS ?
               AND status IN ('active', 'superseded') AND COALESCE(valid_from, recorded_at) > ? ORDER BY COALESCE(valid_from, recorded_at), id`,
          )
          .all(fact.slot, scope, cnd, said0)
          .find((item) => !same(item.text, fact.text))
        const added = write(fact, next ? { status: "superseded", valid_to: next.start } : {})
        if (next) store.update(added, { superseded_by: next.id }, actor, "supersede")
        for (const before of store.slotHistoryAt(fact.slot, scope, cnd, said0))
          if (before.id !== added && !same(before.text, fact.text)) store.update(before.id, { valid_to: said0, superseded_by: added }, actor, "supersede")
        counts.add++
        continue
      }
      if (equal) {
        absorb(equal.id, fact)
        confirms(equal.id, fact)
        counts.duplicate++
        continue
      }
      const sameSlotTurn = fact.evidence?.length
        ? store.findDuplicateTurnFact?.(session, fact.evidence, {
            slot: fact.slot,
            section: fact.section,
            kind: fact.kind,
            condition: cnd,
            occurred: fact.occurred ?? null,
            text: fact.text,
            quotes: fact.evidence.map((e) => e.quote).filter(Boolean),
            entities: fact.entities ?? [],
          })
        : null
      if (sameSlotTurn && sameSlotTurn.slot === fact.slot && (sameSlotTurn.scope ?? "global") === scope && (sameSlotTurn.condition ?? null) === cnd && !lapses(sameSlotTurn.id) && mergeable(sameSlotTurn.id, fact)) {
        if (stated && sameSlotTurn.status === "candidate") {
          promote(sameSlotTurn.id, fact)
          counts.promoted = (counts.promoted ?? 0) + 1
        } else {
          absorb(sameSlotTurn.id, fact)
          confirms(sameSlotTurn.id, fact)
          counts.duplicate++
        }
        continue
      }
      // A candidate (a pattern seen once) waits beside the value in force and is never placed on the stated timeline: placed,
      // it cut a stated value's interval and became history, never promotable (Claude review on #73, round 4). It replaces a
      // value only when promoted (Codex on #73).
      if (!stated) {
        write(fact)
        counts.add++
        continue
      }
      // A stated value with a candidate's words confirms it: the candidate is promoted (Claude review on #73, round 3:
      // memory_remember said "Remembered" and the words stayed hidden) and placed from its first sighting, unless a stated
      // value began between that sighting and when the user said it: then it holds from when the user said it (round 4:
      // "记住，我现在住在伦敦" in December made London January's history behind Paris of March). Promoted rather than written
      // anew with the candidate retired: one fact keeps all its sightings, and an unconfirmed candidate was never in force, so
      // moving its start loses no stated history.
      const pending = held.find((item) => item.status === "candidate" && same(item.text, fact.text) && mergeable(item.id, fact))
      let start = said0
      if (pending) {
        const first = pending.valid_from ?? pending.recorded_at
        const between = store.slotNextAfter(fact.slot, scope, cnd, first, { candidates: false })
        start = between && (between.valid_from ?? between.recorded_at) <= said0 ? said0 : Math.min(first, said0)
      }
      const place = (patch = {}) => {
        if (!pending) return write(fact, patch)
        return promote(pending.id, fact, { valid_from: start, ...patch })
      }
      // A value in force (or history) begun before this one and seen again after it keeps those later sightings as a value of
      // its own, so this one is placed between them (Codex on #73: Paris of January and March, then Berlin of February read
      // late, made Berlin current for ever).
      let split = false
      for (const item of [...current, ...store.slotHistoryAt(fact.slot, scope, cnd, start)]) if (item.id !== pending?.id && store.splitAt(item.id, start, actor)) split = true
      if (split) current = store.bySlot(fact.slot, scope, cnd).filter((item) => item.status !== "candidate")
      // The timeline decides, not the order sessions are read in: a value said before the current one is history at once
      // (superseded by it, valid until it began); one said after replaces it (Codex on #73).
      // (`start` is the same effective date write() gives it: a stated `occurred` first.)
      const later = current.filter((item) => (item.valid_from ?? item.recorded_at) > start)
      // A value after it on the whole timeline, history included, bounds it even with nothing in force (Claude review on #73,
      // round 15: the current value erased, an older one read late was written current over the history around it).
      const after = store.slotNextAfter(fact.slot, scope, cnd, start, { candidates: false })
      // The user emptied the slot after it was said (forgot the value then in force): it ends there at the latest, never current
      // (the user's decision of 2026-12-01: a late-read older value does not fill a slot the user emptied).
      const emptied = store.emptiedAfter?.(fact.slot, scope, cnd, Math.max(start, heard(fact) ?? start), { session, seqs: (fact.evidence ?? []).filter((e) => e.role !== "assistant").map((e) => e.seq).filter(Number.isInteger) })
      if (later.length || (after && after.id !== pending?.id) || emptied) {
        // Bounded by the nearest value after it on the whole timeline, history included (Codex on #73: read newest-first,
        // London ran to March beside Berlin's February instead of ending where Berlin began).
        const nearest = (after && after.id !== pending?.id ? after : null) ?? later.sort((x, y) => (x.valid_from ?? x.recorded_at) - (y.valid_from ?? y.recorded_at))[0]
        const newest = nearest && (!emptied || (nearest.valid_from ?? nearest.recorded_at) <= emptied.at) ? nearest : null
        const end = newest ? (newest.valid_from ?? newest.recorded_at) : emptied.at
        const by = newest ? newest.id : emptied.fact_id && store.fact(emptied.fact_id) ? emptied.fact_id : null
        const added = place({ status: "superseded", valid_to: end })
        if (by) store.update(added, { superseded_by: by }, actor, "supersede")
        // The value that held when this one was said now ends there, not at the newer one's start (Claude review on #73:
        // Paris, then Berlin read late, both "held" between them).
        for (const before of store.slotHistoryAt(fact.slot, scope, cnd, start))
          if (before.id !== added) store.update(before.id, { valid_to: start, superseded_by: added }, actor, "supersede")
        // So does one still in force that began before it: a value and its special copy said later are both in force, and the
        // earlier one ends here (Claude review on #73, round 17: it ran on beside this one until the copy began).
        for (const old of current)
          if (old.id !== added && (old.valid_from ?? old.recorded_at) <= start) store.update(old.id, { status: "superseded", valid_to: start, superseded_by: added }, actor, "supersede")
        counts[pending ? "promoted" : "supersede"] = (counts[pending ? "promoted" : "supersede"] ?? 0) + 1
        continue
      }
      const added = place()
      for (const old of current) store.supersede(old.id, added, actor)
      // History that still held when it was said ends there (round 15: Paris ran on to June beside London of March).
      for (const before of store.slotHistoryAt(fact.slot, scope, cnd, start))
        if (before.id !== added) store.update(before.id, { valid_to: start, superseded_by: added }, actor, "supersede")
      if (pending) counts.promoted = (counts.promoted ?? 0) + 1
      else counts[current.length ? "supersede" : "add"]++
      continue
    }
    const sameTurn = fact.evidence?.length
      ? store.findDuplicateTurnFact?.(session, fact.evidence, {
          slot: fact.slot,
          section: fact.section,
          kind: fact.kind,
          condition: fact.condition ?? null,
          occurred: fact.occurred ?? null,
          text: fact.text,
          quotes: fact.evidence.map((e) => e.quote).filter(Boolean),
          entities: fact.entities ?? [],
        })
      : null
    if (sameTurn && !apart.has(sameTurn.id) && theirs(store.fact(sameTurn.id)) && sameScopeCompat(sameTurn.scope, fact.scope) && !lapses(sameTurn.id) && mergeable(sameTurn.id, fact)) {
      if (fact.status !== "candidate" && sameTurn.status === "candidate") {
        promote(sameTurn.id, fact)
        counts.promoted = (counts.promoted ?? 0) + 1
        continue
      }
      if (reaffirms(sameTurn.id, fact)) continue
      absorb(sameTurn.id, fact)
      confirms(sameTurn.id, fact)
      counts.duplicate++
      continue
    }
    const cond = (c) => String(c ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")
    const baseNear = (yield { near: fact }).filter((item) => !apart.has(item.id) && (!may || theirs(store.fact(item.id)))).slice(0, 8)
    fence?.()
    if (keptOut(fact)) {
      counts.forgotten = (counts.forgotten ?? 0) + 1
      continue
    }
    // Include same-session candidate/live facts with lexical or quote similarity so forced re-reads route to RECONCILE even when cosine < 0.6
    const sameSessRows = store.db
      .query(
        `SELECT DISTINCT f.id, f.text, f.scope, f.condition, f.recorded_at, f.occurred FROM facts f
         JOIN evidence e ON e.fact_id = f.id
         WHERE e.session_id = ? AND f.status IN ('active', 'candidate', 'disputed')`,
      )
      .all(session)
    const seenNear = new Set(baseNear.map((x) => x.id))
    const near = [...baseNear]
    for (const sr of sameSessRows) {
      if (seenNear.has(sr.id) || apart.has(sr.id) || (may && !theirs(store.fact(sr.id)))) continue
      if ((sr.scope ?? "global") !== (fact.scope ?? "global") || cond(sr.condition) !== cond(fact.condition)) continue
      if (fact.occurred && sr.occurred && fact.occurred !== sr.occurred) continue
      const bA = cond(fact.text)
      const bB = cond(sr.text)
      const bg = (s) => {
        const set = new Set()
        for (let i = 0; i < s.length - 1; i++) set.add(s.slice(i, i + 2))
        return set
      }
      const sA = bg(bA), sB = bg(bB)
      let hit = 0
      for (const g of sA) if (sB.has(g)) hit++
      const lexSim = sA.size && sB.size ? hit / Math.min(sA.size, sB.size) : 0
      if (lexSim >= 0.28) {
        near.push({ id: sr.id, text: sr.text, scope: sr.scope, condition: sr.condition, recorded_at: sr.recorded_at, cosine: 0.72 })
        seenNear.add(sr.id)
      }
    }
    // Every fact this one is weighed against, found by search or added here, goes through one boundary: each screened whole as a
    // model may be handed it, one Core withholds a word of left out, and the conversations they stand in joined to the sources the
    // request is held under. What is decided and what the prompt carries is this snapshot, not the rows read again (132a 1).
    if (near.length) {
      const vouched = new Map((yield { vouch: near.map((item) => item.id) }).map((f) => [f.id, f]))
      for (let i = near.length - 1; i >= 0; i--)
        if (!vouched.has(near[i].id)) near.splice(i, 1)
        else near[i] = { ...near[i], snapshot: vouched.get(near[i].id), text: vouched.get(near[i].id).text }
      fence?.()
    }
    // The same words in another project are another fact (Codex on #73: scope decides before likeness).
    // And the same words under another condition ("工作时" / "休息时") are another fact too.
    const twin = near.find(
      (item) => (item.scope ?? "global") === (fact.scope ?? "global") && cond(item.condition) === cond(fact.condition) && (same(item.text, fact.text) || (item.cosine ?? 0) >= 0.95),
    )
    // A twin that is not special does not take special words (Codex on #73): they are a fact of their own.
    // Nor does a twin past its days: it is expired and the words are a fact of their own (lapses).
    if (twin && (lapses(twin.id) || !mergeable(twin.id, fact))) {
      write(fact)
      counts.add++
      continue
    }
    if (twin) {
      // A stated fact the same as a candidate confirms it rather than vanishing into it (Claude review on #73, round 3: a
      // memory_remember write with a candidate's words said "Remembered" and showed nothing).
      if (fact.status !== "candidate" && store.fact(twin.id)?.status === "candidate") {
        promote(twin.id, fact)
        counts.promoted = (counts.promoted ?? 0) + 1
        continue
      }
      if (reaffirms(twin.id, fact)) continue
      absorb(twin.id, fact)
      confirms(twin.id, fact)
      counts.duplicate++
      continue
    }
    if (!near.length || near.every((item) => (item.cosine ?? 1) < 0.6)) {
      write(fact)
      counts.add++
      continue
    }
    asks.push({ fact, near })
  }
  if (!asks.length) return counts
  const match = function* (list) {
    const answer = yield { ask: {
      purpose: "memory_reconcile",
      system: RECONCILE,
      user: JSON.stringify(
        list.map(({ fact, near }, index) => ({
          index,
          new: {
            text: fact.text,
            kind: fact.kind,
            memory_type: fact.memory_type,
            scope: fact.scope ?? "global",
            provenance: fact.provenance ?? "user_asserted",
            ...(fact.condition ? { condition: fact.condition } : {}),
            date: date(fact.evidence[0].at),
            said: fact.evidence.map((e) => e.quote).slice(0, 3),
          },
          existing: near.map((item) => {
            const full = item.snapshot ?? store.fact(item.id)
            return {
              id: item.id,
              text: item.text,
              kind: full?.kind,
              scope: full?.scope ?? "global",
              provenance: full?.provenance,
              ...(full?.condition ? { condition: full.condition } : {}),
              status: full?.status,
              date: date(full?.valid_from ?? item.recorded_at),
              said: (full?.evidence ?? []).map((e) => e.quote).slice(0, 2),
            }
          }),
        })),
      ),
      schema: RECONCILE_SCHEMA,
      maxTokens: 1500,
    } }
    return Array.isArray(answer?.decisions) ? answer.decisions : []
  }
  const asMatching = (error) => Object.assign(error instanceof Error ? error : new Error(String(error)), { matching: true })
  let decisions = []
  // Facts the provider refuses to match (a content filter's 400 on these words): left out, not added unmatched and not held
  // against a user turn that did not cause it (Claude review on #73, round 13: the part's first turn took the strikes).
  const refused = new Set()
  // none taken back meanwhile goes to the model with what it says
  for (let i = asks.length - 1; i >= 0; i--) if (keptOut(asks[i].fact)) (asks.splice(i, 1), (counts.forgotten = (counts.forgotten ?? 0) + 1))
  if (!asks.length) return counts
  try {
    decisions = yield* match(asks)
  } catch (error) {
    if (fencedOut(error)) throw error
    // Only an answer that cannot be read falls back to adding: a timeout, the model's account or a provider error ends the part
    // unread, so it is matched again later instead of writing duplicates and missing replacements (Claude review on #73, round 10).
    if (error?.code === "UNREADABLE_ANSWER") decisions = []
    else if (!ownFault?.(error)) throw asMatching(error)
    else {
      // The request's own fault: each fact is matched alone, and only the ones refused alone are left out (round 13).
      for (const [index, item] of asks.entries()) {
        try {
          decisions.push(...(yield* match([item])).filter((d) => d.index === 0).map((d) => ({ ...d, index })))
        } catch (single) {
          if (fencedOut(single)) throw single
          if (single?.code === "UNREADABLE_ANSWER") continue
          if (!ownFault(single)) throw asMatching(single)
          refused.add(index)
          store.log("extract", "match-refused", null, { session, seq: item.fact.evidence?.[0]?.seq ?? null, error: errorLine(single).slice(0, 200) })
        }
      }
    }
  }
  fence?.()
  // and none taken back while the model answered is written
  const takenBack = new Set()
  for (const [index, { fact }] of asks.entries()) if (keptOut(fact)) (takenBack.add(index), (counts.forgotten = (counts.forgotten ?? 0) + 1))
  // The model proposes; the rules decide (Claude review on #73): never across projects, a duplicate only under the same
  // condition, and a replacement only forward in time — an older value read late becomes history behind the newer one.
  const cond = (c) => String(c ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")
  if (refused.size) counts.refused = refused.size
  const chains = new Map()
  let byRule = null
  // The stated fact in force that the user's words replace by naming its value (oldValues): the only one among those the fact
  // was matched against, of the same scope and condition, holding that value as a whole token and no other setting (a fact
  // that holds several settings is not replaced whole: the others still hold). Never one read from the same turn.
  const replacedByWords = (fact, near, session) => {
    if (fact.provenance === "unverified" || !fact.evidence.some((e) => e.role !== "assistant")) return null
    const olds = oldValues(fact.evidence.filter((e) => e.role !== "assistant").map((e) => String(e.quote ?? "")).join("\n"))
    if (!olds.length) return null
    const words = squash([fact.text, ...fact.evidence.filter((e) => e.role !== "assistant").map((e) => String(e.quote ?? ""))].join("\n"))
    const hits = near.map((item) => store.fact(item.id)).filter((t) =>
      t && t.status === "active" && (t.scope ?? "global") === (fact.scope ?? "global") && cond(t.condition) === cond(fact.condition) &&
      t.provenance !== "unverified" && settingsCount(t.text) <= 1 &&
      // The replaced fact gives the old value to the setting the user names (review of d84320e: 「超时从 30 秒改为 60 秒」
      // voided 「重试间隔是 30 秒」).
      olds.some((old) => {
        const setting = settingOf(t.text, old)
        return [...setting].length >= 2 && words.includes(setting)
      }) &&
      !(t.evidence ?? []).some((e) => e.session_id === session && fact.evidence.some((x) => x.seq === e.seq)))
    return hits.length === 1 ? hits[0] : null
  }
  asks.forEach(({ fact, near }, index) => {
    if (refused.has(index) || takenBack.has(index)) return
    const decision = decisions.find((d) => d.index === index) ?? { action: "add" }
    const listed = near.find((item) => item.id === decision.id)
    const full = listed ? store.fact(listed.id) : null
    const target = full && (full.scope ?? "global") === (fact.scope ?? "global") ? full : null
    const sameCondition = target && cond(target.condition) === cond(fact.condition)
    // A duplicate that is not special does not take special words: they are added as their own fact (Codex on #73).
    // Nor one past its days (lapses).
    if (decision.action === "duplicate" && target && (lapses(target.id) || !mergeable(target.id, fact))) {
      write(fact)
      counts.add++
    } else if (decision.action === "duplicate" && target && sameCondition && fact.status !== "candidate" && target.status === "candidate") {
      // The model's duplicate of a candidate, said by the user: it promotes, as the exact twin does (Claude review on #73, round
      // 4: the stated words only added evidence to a candidate that stayed hidden).
      promote(target.id, fact)
      counts.promoted = (counts.promoted ?? 0) + 1
    } else if (decision.action === "duplicate" && target && sameCondition && reaffirms(target.id, fact)) {
      // A disputed one said again: active again (round 9).
    } else if (decision.action === "duplicate" && target && sameCondition && target.status === "active" && correctsInWords(fact) && plainText(fact.text) !== plainText(target.text) &&
      // Words never correct what was read from those same words (round 9, 2026-12-11: 「验收线定为 OCR 16/16（原 15/16 作废）」
      // replaced the 16/16 value read by rule from the same turn, leaving the value slot with nothing in force).
      !(target.evidence ?? store.fact(target.id)?.evidence ?? []).some((t) => t.session_id === session && fact.evidence.some((e) => e.seq === t.seq))) {
      // Linked "duplicate", but the user's words correct it and say something else: a replacement, never evidence for the
      // rule it voids (review of 75e468e, D2: 「改成整秒 mm:ss…mm:ss.s 作废」 was absorbed into 「一律用 mm:ss.s」).
      if (!chains.has(target.id)) chains.set(target.id, { target, items: [] })
      chains.get(target.id).items.push(fact)
      counts.relinked = (counts.relinked ?? 0) + 1
    } else if (decision.action === "duplicate" && target && sameCondition) {
      absorb(target.id, fact)
      confirms(target.id, fact)
      counts.duplicate++
    } else if (decision.action === "supersede" && target && sameCondition) {
      // Placed after the rest, with every other replacement of the same fact in this part (below).
      if (!chains.has(target.id)) chains.set(target.id, { target, items: [] })
      chains.get(target.id).items.push(fact)
    } else if (decision.action === "conditional" && target) {
      // The model's condition passes the gates the user's words passed in check() (Claude review on #73, round 2: a
      // "password: …" or a diagnosis came in as a condition and was kept as normal): a secret never, the candidate's own
      // condition then; a sensitive one makes the fact special, kept only where its section is open.
      let given = condition(decision.condition)
      if (given && never(given)) given = null
      const final = given ?? fact.condition
      const special = fact.sensitivity === "special" || (final && SPECIAL.test(final))
      if (special && !allowSpecial.includes(fact.section)) {
        counts.refused = (counts.refused ?? 0) + 1
        return
      }
      write(fact, { condition: final, ...(special ? { sensitivity: "special" } : {}) })
      counts.conditional++
    } else if (decision.action === "dispute" && target) {
      write(fact, { status: "disputed" })
      counts.dispute++
    } else if ((decision.action ?? "add") === "add" && (byRule = replacedByWords(fact, near, session))) {
      // The user's words name the old value as replaced and one stated fact in force holds just that value: a replacement,
      // whatever the model linked (F-1 soak 2026-12-11: 「Lynx-M88 的发布标签不用 v8.13.9 了，改为 v4.28.6」 was added beside
      // 「用户告知 Lynx-M88 的发布标签是 v8.13.9」, both stayed in force and the old one was answered 21 and 45 min later).
      if (!chains.has(byRule.id)) chains.set(byRule.id, { target: byRule, items: [] })
      chains.get(byRule.id).items.push(fact)
      counts.replaced_by_words = (counts.replaced_by_words ?? 0) + 1
    } else {
      write(fact)
      counts.add++
    }
  })
  // Replacements of one stored fact, in the order they were said, not read (Codex on #73: PostgreSQL → MySQL → SQLite in one
  // part both superseded PostgreSQL and both stayed active). Said after it: each takes the place of the one before, the latest
  // holds. Said before it: history, each ending where the next began, the last where the stored one began. A candidate (a
  // pattern seen once, not shown) replaces nothing yet: it keeps which one it would replace (the one in force after the stated
  // ones), applied when it is promoted (store.applyReplacement), as a slot candidate replaces a slot value only when promoted.
  // A correction of a rule or habit in force carries the standing of what it corrects (M1, isolated run of 2026-12-09: the user
  // made whole-second times the rule and voided mm:ss.s; the new rule waited as a candidate for want of "always" while the voided
  // one stayed in force and was answered twice, across a restart). Only a candidate held for want of a lasting word, in the
  // user's own words, replacing a value the user stated and that is in force: never an unbacked or unverified one.
  const correction = (fact, target) =>
    fact.status === "candidate" && CORRECTS.includes(fact.gate ?? null) && fact.provenance !== "unverified" &&
    target.status === "active" && fact.evidence.some((e) => e.role !== "assistant") && correctsInWords(fact)
  for (const { target, items: given } of chains.values()) {
    const items = given.map((fact) => (correction(fact, target) ? { ...fact, status: "active", gate: null, corrects: true } : fact))
    const when = (fact) => said(fact) ?? Date.now()
    const stated = items.filter((fact) => fact.status !== "candidate").sort((a, b) => when(a) - when(b))
    // Each placed on the stored fact's chain as it stands (store.replace), whether said before or after it: a stored fact
    // said again after it began keeps those later sightings as a fact of its own, and this one goes between (Codex on #73:
    // evening work of February read late closed morning work said in January and March); one said before it goes between
    // it and its predecessor, cutting that one (Claude review on #73, round 14: history overlapped, and two reopened).
    for (const fact of stated) {
      const { corrects, ...kept } = fact
      store.replace(target.id, write(kept), actor, when(fact))
      if (corrects) counts.corrected = (counts.corrected ?? 0) + 1
    }
    counts.supersede += stated.length
    const current = store.chainFrom(target.id).at(-1)?.id ?? target.id
    for (const fact of items.filter((fact) => fact.status === "candidate")) {
      write(fact, { replaces: current })
      counts.pending = (counts.pending ?? 0) + 1
    }
  }
  return counts
}

// ---------------------------------------------------------------- one session

/** Leave out a withdrawn statement and the answer to it before indexing or giving a batch to the writer. */
function permittedTurns(store, session, turns) {
  let withheld = false
  const through = Number(store.get?.(`working_through:${session}`) ?? -1)
  if (through >= 0 && turns[0]?.role === "assistant" && turns[0].seq > through) {
    withheld = !store.db.query("SELECT 1 FROM chunks WHERE session_id=? AND role='user' AND seq>? AND seq<? LIMIT 1").get(session, through, turns[0].seq)
  }
  // a turn in which the user had Memory forget or erase something (memory_forget marks it: store.forget, the request turn) is an
  // instruction to Memory, carried out there: what it names is taken back, and read with its words withdrawn a model fills in
  // what it was (the 5.185 run: "[withdrawn] Do not repeat it." read as the stamps said again before, and remembered as such)
  let asked = null
  try { asked = store.db.query("SELECT 1 FROM forgotten WHERE session_id = ? AND seq = ? AND shingles = '[]' AND fact_id IS NOT NULL LIMIT 1") } catch {}
  let last = null
  return turns.filter((turn) => {
    // a reply's messages begin after the turn before it (a first one: at its own seq)
    const from = turn.replyTo ?? last ?? (turn.firstSeq ?? turn.seq) - 1
    last = Math.max(turn.seq, turn.through ?? turn.seq)
    if (turn.role === "user") withheld = !!store.isRequestTurn?.(session, turn.seq) || retentionDenied(turn.text) || classifyLocation(turn.text).tier === "exact_address" || !!store.workingIgnored?.(session, turn.seq) || !!asked?.get(session, turn.seq)
    // A leading reply can have lost its user turn at a batch boundary. Check the live store here,
    // even if the reply was assembled before a withdrawal arrived.
    if (turn.role === "assistant" && (turn.originDenied || (Number.isInteger(turn.replyTo) &&
      (store.isRequestTurn?.(session, turn.replyTo) || store.workingIgnored?.(session, turn.replyTo) || asked?.get(session, turn.replyTo))))) return false
    // a reply an erased memory was handed to the model in: what it said there is not read (store.markServed, 199a 3). A reply is
    // one turn of several messages (sessions.turns): any of them served (the 5.199 run: marked 7 and 17, read as one turn of 49)
    if (turn.role === "assistant" && (store.servedWithin ? store.servedWithin(session, from, last) : store.isServedErased?.(session, turn.seq))) return false
    return !withheld
  })
}

/** The turns into the cold layer, whole: the assistant's with the list of what it did. */
export function indexTurns(store, sessionID, turns) {
  for (const turn of permittedTurns(store, sessionID, turns)) {
    const text = turn.role === "assistant" && turn.actions?.length ? `${turn.text}\n${turn.actions.map((a) => `· ${a}`).join("\n")}` : turn.text
    if (typeof text === "string" && text.trim()) store.addTurn(sessionID, turn.seq, turn.role, turn.at, redact(text))
  }
}

/**
 * Reads a session's new turns into memory: the turns themselves (for conversation search), facts and the episode line.
 * `read(sessionID, afterSeq)` → turns; returns a report.
 */
export async function extractSession({ store, ask, meta, turns, neighbours, allowSpecial, embedNew, known, onPart, fence = null, ownFault = (error) => error?.code !== "MODEL_TIMEOUT", poison = null, maxAttempts = Infinity, scale = 1, splitTimeouts = false, screen = null, withdrawals = null, view = null, standing: admitted = null, gate = null, vouch = null, ordered = (commit) => Promise.resolve().then(() => store.ordering?.(commit) ?? commit()) }) {
  /** What goes to the model of a conversation is what Core would hand a model of it now: without what the user took back. */
  // what is screened is always the words as they were given, never an earlier screen of them: a view that gives back what it
  // withheld gives it back (114a 4)
  const rawTitle = meta.title ?? ""
  const shown = async (batch) => {
    if (!screen) return { meta: { ...meta, title: learningText(rawTitle) }, batch: batch.map(forLearning) }
    const [title, ...turns] = await screen(meta.id, [rawTitle, ...batch.map(forScreen)], undefined, [undefined, ...batch.map(ofTurn)])
    return { meta: { ...meta, title: learningText(title) }, batch: batch.map((t, i) => forLearning(fromScreen(t, turns[i]))) }
  }
  const report = { session: meta.id, batches: 0, proposed: 0, kept: 0, dropped: {}, actions: { add: 0, duplicate: 0, supersede: 0, conditional: 0, dispute: 0 } }
  turns = permittedTurns(store, meta.id, turns)
  // Screened once, before anything reads them: the cold layer, recall's search (embeddings), the rules for values, the model, and
  // the checks of its answer all see the conversation as Core would hand it to a model now (76a 1: a re-read sent the words a
  // withdrawal Core had taken but not yet carried out to the embedding model).
  // `withdrawals()`: where withdrawals stand now (Core's and Memory's own, engine.mjs): a screen is good only while it has not
  // moved since it was asked for (78a 4); asked again until it holds, else the read is given up and done again later.
  // `fn(holds)`: `holds()` is called right after each screen, before anything is sent on with it (recall's search embeds what
  // it is given): moved, the screen is dropped there and asked for again (79a 1).
  const MOVED = Symbol("moved")
  const steady = async (fn) => {
    for (let tries = 0; ; tries++) {
      // where withdrawals stood when the read was admitted (`standing`, engine readSession): one queued since is a change (123a 3)
      const at = admitted ?? withdrawals?.() ?? null
      const holds = () => {
        if (at !== null && withdrawals() !== at) throw MOVED
      }
      try {
        const out = await fn(holds)
        holds()
        return out
      } catch (error) {
        if (error !== MOVED) throw error
      }
      if (tries >= 3) throw Object.assign(new Error("withdrawals kept changing while this conversation was read"), { code: "WITHDRAWN" })
    }
  }
  // The cold layer keeps what Core keeps: only erasures are taken out (a forget can be restored, its words read again; 80a 4).
  // Screened for it, checked against where withdrawals stand right before it is written, with nothing awaited between (80a 3).
  // Written through store.coldWrite under the digest of Core's withdrawals taken before the screen (82a 4).
  if (screen && turns.length)
    await steady(async (holds) => {
      const pre = await store.stampOf?.(meta.id)
      const [, ...out] = await screen(meta.id, ["", ...turns.map(forScreen)], "erase", [undefined, ...turns.map(ofTurn)])
      const kept = turns.map((t, i) => fromScreen(t, out[i]))
      holds()
      // what the write queues for Core (an assistant's restatement of erased words) is ordered with Core's hand-offs (133a 2); the
      // write checks where withdrawals stand inside its own transaction (coldWrite)
      await ordered(() => store.coldWrite(meta.id, pre, () => indexTurns(store, meta.id, kept)))
    })
  else {
    const pre = await store.stampOf?.(meta.id)
    // unscreened too, only under the read's admission (125a 2)
    if (withdrawals && admitted !== null && withdrawals() !== admitted) throw Object.assign(new Error("withdrawals moved since this read was admitted"), { code: "WITHDRAWN" })
    await ordered(() => store.coldWrite(meta.id, pre, () => indexTurns(store, meta.id, turns)))
  }
  // each part is screened again from the words as given (114a 4), not from this screen of them
  const given = turns
  if (turns.length) ({ meta, batch: turns } = await steady(() => shown(turns)))
  const users = turns.filter((t) => t.role === "user")
  if (!users.length) return report
  let episode = null
  // the summary so far, carried into every next request of this read, a half of a split one included, in the order they are asked
  // (125a 4, 126a 3); `uncovered`: a piece with words of the user's gave none, so the summary is not of all that was read
  let sofar = null, uncovered = false
  const tag = (error, props) => Object.assign(error instanceof Error ? error : new Error(String(error)), props)
  // A user turn that has broken the reader maxAttempts times in a row (`poison`: its seq and the failures so far) is skipped
  // without another call, logged, and the rest read (Claude review on #73, round 9: with round 8's revival it blocked the cursor
  // and cost calls again and again).
  const banned = poison && poison.count >= maxAttempts ? poison.seq : null
  const skip = (seq) => {
    report.skipped = [...(report.skipped ?? []), seq]
    store.log("extract", "skip", null, { session: meta.id, seq, attempts: poison.count })
  }
  // A batch whose answer cannot be read (a long one ran past the model's output) is read again in two halves, each beginning
  // at a user message, down to a single user turn; only then does the session fail (and is retried at the next pass).
  // `ownFault(error)` says the answer or its writing was the session's problem; anything else (a timeout, the model's account)
  // is no size problem of the answer and is not split (Claude review on #73, round 9: each timed-out batch cost about
  // log2(user turns)+1 calls, every one of them waiting out the deadline).
  const answerFor = async (batch) => {
    // the part as it was given (screened again from it, and split from it)
    const raw = batch
    // The banned turn is cut out before anything is asked: the turns before it and after it are read as parts of their own.
    const at = banned === null ? -1 : batch.findIndex((t) => t.role === "user" && t.seq === banned)
    if (at >= 0) {
      const next = batch.findIndex((t, i) => i > at && t.role === "user")
      const before = batch.slice(0, at)
      skip(banned)
      return [
        ...(before.some((t) => t.role === "user") ? await answerFor(before) : []),
        ...(next >= 0 ? await answerFor([...withLead(batch.slice(0, next)), ...batch.slice(next)]) : []),
      ]
    }
    // The whole request as Core withholds things now: the part, its title, and what recall brought back for it, screened and
    // recalled again until no withdrawal came in between; then asked at once (77a 1, 78a 1).
    let standing = null, seen = null, sources = null
    const context = await steady(async (holds) => {
      standing = admitted ?? withdrawals?.() ?? null
      // and Core's view of the conversation: a recall or a plugin source recorded meanwhile changes what it withholds with no
      // withdrawal new (113a 1)
      seen = view ? await view() : null
      const screened = await shown(raw)
      meta = screened.meta
      batch = screened.batch
      holds()
      // nothing screened under a view that moved meanwhile goes to recall's search (embeddings) either (114a 1)
      if (view && (await view()) !== seen) throw MOVED
      // what is sent of this conversation, and of every other one a recalled fact stands in, with the admission and view each was
      // judged by: the request's hand-off fence (130a 1, 3)
      const mine = gate && withdrawals ? { at: new Map([[meta.id, standing]]), seen: new Map([[meta.id, seen]]) } : null
      const got = known ? await known(batch.filter((t) => t.role === "user").map((t) => t.text).join("\n").slice(0, 3000), mine) : []
      const recalled = Array.isArray(got) ? got : got?.facts ?? []
      sources = mine ? joinSources(mine, Array.isArray(got) ? null : got?.sources ?? null) : null
      // with no way to tell whether a withdrawal came in meanwhile, the part is screened again after the wait
      if (screen && !withdrawals) ({ meta, batch } = await shown(raw))
      if (view && (await view()) !== seen) throw MOVED
      return recalled
    })
    try {
      // asked, and asked again, only while withdrawals stand as they did when it was screened (88a 1)
      // and only while this read is still the one that holds the conversation (its lease, its withdrawals, its count of re-reads:
      // the engine's fence; 89a 4); an error from either is the read given up, marked so, never a failure of this part
      const still = async () => {
        try {
          if (withdrawals && withdrawals() !== standing) throw Object.assign(new Error("a withdrawal came in while the model was asked"), { code: "WITHDRAWN" })
          if (view && (await view()) !== seen) throw Object.assign(new Error("Core's view of the conversation changed while the model was asked"), { code: "WITHDRAWN" })
          fence?.()
        } catch (error) {
          if (error && typeof error === "object") error.fenced = true
          throw error
        }
      }
      // a user message longer than the model is shown of one is asked about piece by piece, all of it (views; 124a 3); each answer
      // is checked against the whole part, and the cursor moves past the part only with its last piece
      const out = []
      const all = views(batch)
      for (const [i, view] of all.entries()) {
        const answer = await ask({ purpose: "memory_extract", system: SYSTEM, user: render(meta, view, context) + summarySoFar(sofar), schema: SCHEMA, maxTokens: 12000, fence: still, hold: sources ? holdOver(gate, sources) : null })
        // an answer made while the view moved is not taken (114a 2)
        await still()
        // Valid JSON is not yet an answer: without its facts list it fails like an unreadable one, so the cursor does not move
        // past the user's words (Codex on #73: {"error": …} marked a session done with nothing read).
        if (!answer || typeof answer !== "object" || !Array.isArray(answer.facts)) throw new Error("the answer has no facts list")
        if (typeof answer.episode?.digest === "string" && answer.episode.digest.trim()) sofar = answer.episode
        // a piece with words of the user's and no summary: the summary is owed, said in the file before any cursor moves past
        // it, so a stop or a later failure loses nothing (126a 3, 127a 3); it is settled only by a summary of all of it
        else if (view.some((t) => t.role === "user") && !uncovered) {
          uncovered = true
          store.rebuildEpisode?.(meta.id)
        }
        out.push({ batch, answer, still, sources, last: i === all.length - 1 })
      }
      return out
    } catch (error) {
      // not a failure of this part: what it was made from changed (88a 1)
      if (error?.code === "WITHDRAWN" || error?.fenced) throw error
      // Split only between user turns, so each half has fewer of them; one user turn left is as small as it gets (a leading
      // assistant turn is no half of its own: Codex on #73, an assistant-only half and the same batch again, for ever).
      const users = batch.map((t, i) => (t.role === "user" ? i : -1)).filter((i) => i >= 0)
      // How many user turns the batch had: a timeout on one alone means the model is too slow for any (engine.mjs).
      // A single user turn is named too: one that is never answered in time is skipped in the end, like one that breaks the
      // reader (Claude review on #73, round 10).
      // Parts already at their smallest size that still time out (`splitTimeouts`) are split like an unreadable answer, down to
      // the single user turn the model cannot answer in time, which is then skipped in the end (Claude review on #73, round 11:
      // a part of several user turns timed out, failed, came back after another session was read, and so on, for ever).
      const own = ownFault(error) || (splitTimeouts && error?.code === "MODEL_TIMEOUT" && users.length > 1)
      if (!own) throw tag(error, { batchUsers: users.length, ...(users.length === 1 ? { poisonSeq: batch[users[0]].seq } : {}) })
      const starts = users.slice(1)
      if (!starts.length) throw tag(error, { batchUsers: 1, poisonSeq: batch[users[0]].seq })
      const cut = starts[Math.floor(starts.length / 2)]
      report.split = (report.split ?? 0) + 1
      return [...(await answerFor(raw.slice(0, cut))), ...(await answerFor([...withLead(raw.slice(0, cut)), ...raw.slice(cut)]))]
    }
  }
  // Each part reconciled before the next is read: what a later part is told is known includes what the earlier ones wrote.
  let committedSeq = -1
  // every part's fence, asked again before the summary made of them is written (115a 2)
  const stills = []
  for (const whole of batches(given, Math.max(MAX_BATCH_CHARS / 8, MAX_BATCH_CHARS * scale))) {
    for (const { batch, answer, still, sources, last } of await answerFor(whole)) {
      stills.push(still)
      // the part's own fence (withdrawals and Core's view as it was screened under) goes with what is made of it, to the last write
      // and every model or embedding asked on the way (114a 2)
      await still()
      fence?.()
      report.batches++
      report.proposed += Array.isArray(answer?.facts) ? answer.facts.length : 0
      try {
        const { kept, dropped, affects, threads } = check(answer, batch, { allowSpecial, tz: meta.tz ?? null })
        // Under the name memory already has for the project (the model makes names up: "starmap", "starmapserver").
        const folder = projectOf(meta.directory)
        const home = folder && canonicalProject(store, folder)
        for (const fact of kept) fact.scope = namedProjectScope(store, fact.text, canonicalScope(store, scopeIn(fact.scope, meta.directory)), home)
    // A project scope stands only for a project with a folder of its own (one memory has seen a conversation in, or this
    // one): a name the model makes a scope of ("repo:canaryk" for a test project discussed in this folder) would hide the
    // facts from every conversation here (scratch run 2026-12-10, round 2: B/D/E/G all answered 不知道). Such a fact stays
    // the folder's; its text keeps the name.
    if (home) {
      const folders = folderProjects(store, home)
      for (const fact of kept) if (fact.scope?.startsWith("repo:") && !folders.has(fact.scope.slice(5))) fact.scope = canonicalScope(store, `repo:${home}`)
    }
        // The values the user set, read by rule and held by the same gates (values.mjs): one the model kept word for word adds
        // nothing; the rest go in with a slot of their own, so a later value replaces an earlier one.
        // The project a message names: one memory knows, else one this part's own facts were just scoped to (a project named
        // for the first time: "代号 Canary-K"), else the folder's.
        const fresh = [...new Set(kept.map((k) => k.scope).filter((sc) => sc?.startsWith("repo:")).map((sc) => sc.slice(5)))]
        const projectFor = (text) => projectNamedIn(store, text) ?? fresh.find((name) => namesProject(text, name)) ?? null
        const labelFor = (text) => store.projectNamedFirst(text)
        const rules = check({ facts: valueProposals(batch, { projectFor, labelFor, home: home ?? null, slotProjects: store.valueSlotProjects() }) }, batch, { allowSpecial, tz: meta.tz ?? null })
        for (const fact of rules.kept) {
          fact.scope = canonicalScope(store, scopeOf(fact.scope))
          // The value after the label's colon (a value may hold colons itself: "mm:ss.s").
          const cut = fact.text.indexOf("：") >= 0 ? fact.text.indexOf("：") + 1 : fact.text.indexOf(": ") + 2
          const value = fact.text.slice(cut).trim()
          // A new version keeps the name its slot already carries ("Canary-K 的验收线") when this message gave no other.
          if (home && fact.text.startsWith(`${home} 的`)) {
            const prior = store.db.query("SELECT text FROM facts WHERE slot = ? AND scope = ? AND status IN ('active', 'superseded') ORDER BY recorded_at DESC LIMIT 1").get(fact.slot, fact.scope)
            const name = prior?.text.match(/^(.+?) 的/)?.[1]
            if (name && name !== home) fact.text = `${name}${fact.text.slice(home.length)}`
          }
          if (kept.some((k) => (k.scope ?? "global") === fact.scope && k.text.includes(value) && k.slot === fact.slot)) continue
          kept.push(fact)
          report.values = (report.values ?? 0) + 1
        }
        for (const d of dropped) report.dropped[d.why] = (report.dropped[d.why] ?? 0) + 1
        report.kept += kept.length
        // neighbours are found under this part's sources (their query is the part's words), and what they stand in joins the sources
        // the reconciling request is handed off under: its prompt carries their words and quotes (131a 5, 7)
        const near = { sources }
        const counts = await reconcile({ store, ask, candidates: kept, session: meta.id, neighbours: (fact) => neighbours(fact, near), vouch: vouch ? (ids) => vouch(ids, near) : null, hold: () => (gate && near.sources ? holdOver(gate, near.sources) : null), fence, watch: still, extractor: { prompt: PROMPT_VERSION, gates: GATES_VERSION, ...(typeof ask.model === "function" && ask.model() ? { model: ask.model() } : {}) }, allowSpecial: allowSpecial ?? [], ownFault })
        for (const [k, v] of Object.entries(counts)) report.actions[k] = (report.actions[k] ?? 0) + v
        // A fact that states a value the user has since replaced is out of date with it (scratch run 2026-12-10: the first
        // conversation's summary "…mm:ss.s…15/16" outranked both corrections).
        for (const sc of new Set(kept.map((k) => k.scope ?? "global"))) {
          const stale = store.linkValueMentions?.(sc, "extract") ?? 0
          if (stale) report.stale = (report.stale ?? 0) + stale
        }
        // A thread about a turn whose facts are this project's work is a work thread: its scope is that project's, so its turn
        // is not taken for a private life thread (scratch run 2026-12-10, round 3: the model gave the Canary-K report rules a
        // thread with the default category and no scope, which hid the whole first conversation from Build).
        // Sharing the turn is not enough: one message can hold a project setting and a private life event, and the life
        // thread must stay private (Codex round 7 on #101, P1). The thread itself must concern the work: it names the project,
        // or its quote and the work fact's quote are the same words (one holds the other).
        const flat = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "")
        const workAt = new Map()
        for (const k of kept)
          if (k.section === "work" && k.scope?.startsWith("repo:"))
            for (const e of k.evidence ?? [])
              if (e?.seq != null)
                workAt.set(e.seq, [...(workAt.get(e.seq) ?? []), { scope: k.scope, quote: flat(e.quote), names: [k.scope.slice(5), String(k.slot ?? "").split("@")[1]].filter((n) => n && n.length > 1) }])
        const concerns = (th) => {
          const about = flat([th.topic, th.state, th.summary, th.evidence_quote].join(" "))
          const quote = flat(th.evidence_quote)
          return (workAt.get(th.seq) ?? []).find(
            (w) => w.names.some((n) => about.includes(n)) || (quote && w.quote && (quote.includes(w.quote) || w.quote.includes(quote))),
          )?.scope
        }
        for (const th of threads) {
          if (store.workingIgnored?.(meta.id, th.seq)) continue
          const own = canonicalScope(store, scopeIn(th.scope, meta.directory))
          const work = !own || own === "global" ? concerns(th) : undefined
          const scope = work ?? own
          const r = store.upsertThreadEvent?.({ ...th, session_id: meta.id, scope }, "extract")
          if (r?.inserted) report.threads = (report.threads ?? 0) + 1
        }
        for (const af of affects) {
          if (store.workingIgnored?.(meta.id, af.seq)) continue
          const r = store.addAffect?.({ ...af, session_id: meta.id }, "extract")
          if (r?.inserted) report.affects = (report.affects ?? 0) + 1
        }
        if (affects.length && store.has?.("threads")) {
          const batchAt = turns.at(-1)?.at ?? Date.now()
          const linked = linkSessionAffectsToThreads(store, { sessionID: meta.id, at: batchAt })
          if (linked?.linked) report.affectsLinked = (report.affectsLinked ?? 0) + linked.linked
        }
      } catch (error) {
        // A write that always fails is the part's poison too (round 9): known by the part's first user turn, cut out after maxAttempts.
        if (fencedOut(error) || !ownFault(error)) throw error
        // The matching step's errors that reach here are the model's (reconcile leaves out the facts refused for their own
        // words: round 13), so they end the part above without a strike.
        throw tag(error, { poisonSeq: batch.find((t) => t.role === "user").seq })
      }
      if (answer?.episode?.digest) episode = answer.episode
      await embedNew?.()
      // the last wait of the part: what it was made from still stands before its cursor moves (115a 2)
      await still()
      const endSeq = batch.at(-1)?.through ?? batch.at(-1)?.seq
      if (last !== false && typeof endSeq === "number" && endSeq > committedSeq) {
        committedSeq = endSeq
        onPart?.(endSeq)
      }
    }
    const wholeEnd = whole.at(-1)?.through ?? whole.at(-1)?.seq
    if (typeof wholeEnd === "number" && wholeEnd > committedSeq) {
      committedSeq = wholeEnd
      onPart?.(wholeEnd)
    }
  }
  for (const still of stills) await still()
  store.setEpisode(episodeRow(store.episode(meta.id), meta, users, turns, episode, allowSpecial))
  return report
}

/** The summary row of a conversation, from the model's last summary of a part of it (or the one kept before, with none). */
function episodeRow(previous, meta, users, turns, episode, allowSpecial) {
  // A summary is the model's words and kept like a fact's: secrets redacted, and a part still caught by the firewall (an
  // identity number, a secret redact() left) dropped (Codex on #73: "pairing code is 482913" was kept, searched and injected).
  const fit = (text) => {
    if (typeof text !== "string") return null
    const clean = redact(text)
    return never(clean) || classifyLocation(clean).tier === "exact_address" || !specialAllowed(clean, allowSpecial ?? []) ? null : clean
  }
  if (episode) {
    episode = { ...episode, digest: fit(episode.digest), mood: fit(episode.mood), chain: fit(episode.chain) }
    if (Array.isArray(episode.topics)) episode.topics = episode.topics.map((t) => fit(String(t))).filter(Boolean)
  }
  return {
    session_id: meta.id,
    // Under the same rules as the digest: no secret, no closed section's words (Claude review on #73, round 2).
    title: fit(meta.title),
    directory: meta.directory,
    started_at: previous?.started_at ?? users[0].at,
    ended_at: turns.at(-1).at,
    digest: episode?.digest ? String(episode.digest).slice(0, 120) : previous?.digest,
    topics: Array.isArray(episode?.topics) ? episode.topics.slice(0, 5).map((t) => String(t).slice(0, 30)) : (previous?.topics ?? []),
    mood: typeof episode?.mood === "string" ? episode.mood.slice(0, 40) : null,
    chain: typeof episode?.chain === "string" ? episode.chain.slice(0, 240) : null,
    messages: (previous?.messages ?? 0) + users.length,
  }
}

const SUMMARY_SYSTEM = `You keep the long-term memory of one person, "the user", for their AI assistant. You read a conversation part by part and write one summary line of all of it read so far: with a later part you are given the summary of the parts before it, and your summary covers those parts too, not only the new one.
${EPISODE_RULE}
Answer with JSON only: {"episode": {...}}. The episode has digest, topics, mood, chain.`

/**
 * A conversation's summary written anew from all of it as Core would hand it to a model now (store.summaryGoes; 121a 2): the
 * turns extraction may read (permittedTurns: what the user kept out of memory, and its echo, stay out; 122a 3), each part as
 * extraction cuts it, screened from the words as given, summarized together with the summary of the parts before it, so the
 * last summary is one of the whole conversation (122a 4). All of it under one view of Core's (`seen`, the stamp the caller took
 * before the first screen, and committed under the same; 122a 5) and one standing of withdrawals: moved, nothing is made.
 * Returns {row, settled}: the row to be written with the obligations it settles (121a 3); no row and settled, nothing of the
 * user's to summarize; not settled, no summary came of it, and the obligation stays (122a 4).
 */
export async function summarize({ store, ask, meta, turns, screen = null, withdrawals = null, standing: admitted = null, view = null, seen = null, fence = null, allowSpecial = [], scale = 1, gate = null }) {
  const rawTitle = meta.title ?? ""
  turns = permittedTurns(store, meta.id, turns)
  const users = turns.filter((t) => t.role === "user")
  if (!users.length) return { row: null, settled: true }
  const moved = () => Object.assign(new Error("what the summary was made from changed while it was made"), { code: "WITHDRAWN", fenced: true })
  const standing = admitted ?? withdrawals?.() ?? null
  if (view && seen === null) seen = await view()
  // nothing is screened if withdrawals moved since the summary was admitted (123a 3)
  if (withdrawals && withdrawals() !== standing) throw moved()
  const still = async () => {
    if (withdrawals && withdrawals() !== standing) throw moved()
    if (view && (await view()) !== seen) throw moved()
    fence?.()
  }
  // asked by Core at the request's hand-off, after its wait for a lane (130a 2)
  const handOff = gate && withdrawals ? holdOver(gate, { at: new Map([[meta.id, standing]]), seen: new Map([[meta.id, seen]]) }) : null
  let episode = null, title = rawTitle
  for (const part of batches(turns, Math.max(MAX_BATCH_CHARS / 8, MAX_BATCH_CHARS * scale))) {
    if (!part.some((t) => t.role === "user")) continue
    let batch = part
    if (screen) {
      const [t, ...shown] = await screen(meta.id, [rawTitle, ...part.map(forScreen)], undefined, [undefined, ...part.map(ofTurn)])
      title = t
      batch = part.map((x, i) => fromScreen(x, shown[i]))
    }
    batch = batch.map(forLearning)
    title = learningText(title)
    // every piece of a long message read too (views; 124a 3)
    for (const view of views(batch)) {
      await still()
      const answer = await ask({ purpose: "memory_summary", system: SUMMARY_SYSTEM, user: render({ ...meta, title }, view, []) + summarySoFar(episode), schema: { type: "object", additionalProperties: false, required: ["episode"], properties: { episode: SCHEMA.properties.episode } }, fence: still, hold: handOff })
      await still()
      // every part with words of the user's adds to the summary: one that gives none leaves the summary short of it, and nothing is
      // settled on the earlier parts' alone (123a 4)
      if (typeof answer?.episode?.digest !== "string" || !answer.episode.digest.trim()) return { row: null, settled: false }
      episode = answer.episode
    }
  }
  const row = episodeRow(null, { ...meta, title }, users, turns, episode, allowSpecial)
  return row.digest ? { row, settled: true } : { row: null, settled: false }
}

export { match }
