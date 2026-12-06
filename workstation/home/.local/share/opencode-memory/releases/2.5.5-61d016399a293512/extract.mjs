// From a conversation to memories. A model reads the user's own messages (the assistant's words only as context) and proposes
// facts about the user; code keeps only those whose quote is really in the message it names (the grounding gate), drops what
// must never be kept (secrets, identity numbers) and what is sensitive unless the user allowed that section, and reconciles
// each with what is known: the same again, an update that supersedes the old fact (kept as history), a fact that holds only
// under a condition, or a contradiction to ask the user about.

import { KINDS, SECTIONS, SPECIAL, specialAllowed, expired } from "./store.mjs"
import { match } from "./segment.mjs"
import { canonicalScope } from "./scope.mjs"

export const PROMPT_VERSION = "extract-v4"
/** The gates a candidate waits behind because none of the user's words carry it; their own words open them (reconcile's absorb, promote). */
const UNGROUNDED = ["unbacked", "not_ratified"]
/** The gates in code a fact passed when it was written (check()): kept on the fact with the prompt and the model that wrote it. */
export const GATES_VERSION = "gates-2026-12-03"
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

/** "project:OpenCode Watch" → "repo:opencodewatch"; "host:deb" → "host:deb"; anything else is global. */
export function scopeOf(value) {
  const m = String(value ?? "").match(/^(project|repo|host):\s*(.+)$/i)
  if (!m) return "global"
  const name = m[2].normalize("NFKC").toLowerCase().replace(/[^a-z0-9\u3400-\u9fff]+/g, "").slice(0, 40)
  return name ? `${m[1].toLowerCase() === "host" ? "host" : "repo"}:${name}` : "global"
}
/** Folder names that say what part of a project it is, not which project (Claude review on #73, round 6). */
const GENERIC = new Set(["app", "web", "api", "server", "client", "backend", "frontend", "src", "docs", "site", "service", "core", "lib", "packages", "mobile", "admin", "test", "tests", "demo", "example", "examples", "main", "code", "project", "repo"])
/** The name a folder's project is known by: its last name, with its parent's when that name is generic. */
const projectName = (directory, home = process.env.HOME) => {
  const parts = String(directory ?? "").split("/").filter(Boolean)
  const name = parts.at(-1)
  // A generic folder right under the home folder is joined with nothing (~/backend is "backend", not "frankbackend").
  const parent = "/" + parts.slice(0, -1).join("/")
  if (home && parent === home.replace(/\/$/, "")) return name
  // ~/clientA/backend and ~/clientB/backend are two projects, not one "backend" whose rules leak from one to the other
  // (Claude review on #73, round 6); a distinctive last name keeps the scope it always had.
  return name && GENERIC.has(name.toLowerCase()) && parts.length > 1 ? `${parts.at(-2)}${name}` : name
}
/** The project a session's folder is: its last name, unless it is the home folder or a work package of OpenCode's. */
export function projectOf(directory, home = process.env.HOME) {
  if (!directory || directory === home || directory === "/") return null
  const name = projectName(directory, home)
  return name ? scopeOf(`project:${name}`).slice(5) : null
}
/**
 * A model reads the folder and names the project by its last name ("project:backend"); in a generic folder that scope is
 * the folder's own (repo:clientabackend), so the rule stays with the project it was said in (Claude review on #73, round 6).
 */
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
          condition: { type: ["string", "null"] },
          provenance: { type: "string", enum: ["user_asserted", "user_ratified"] },
          memory_type: { type: "string", enum: ["procedural", "semantic", "episodic"] },
          volatility: { type: "string", enum: ["stable", "volatile"] },
          sensitivity: { type: "string", enum: ["normal", "personal", "special"] },
          ttl_days: { type: ["integer", "null"] },
          scope: { type: "string", description: "global, project:<name> or host:<name>" },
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
  },
}

export const SYSTEM = `You keep the long-term memory of one person, "the user", for their AI assistant. You read part of a conversation and write down what will still be worth knowing about the user in later conversations, work or chat alike.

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
- A decision is kept only when it sets a lasting choice (a tool or service they rely on, a rule, a direction for a project), not when it is one step of today's task.
- A standing instruction for the assistant ("以后都…", "不要再…", "always…") is a "feedback" fact.
- slot: for a profile attribute that has one value at a time, a short dotted key such as "identity.city", "work.school", "communication.language", "preferences.music". Otherwise null.
- certainty "stated" when the user said it, "inferred" when you conclude it from what they did or how they wrote; inferred needs at least two evidence quotes.
- confidence 0.5 to 1.
- sensitivity "special" for health, religion, politics, sexuality, ethnicity, legal trouble; "personal" for private life (family, money, relationships, location); otherwise "normal". Never write passwords, keys, identity or card numbers.
- condition: when it holds only sometimes ("在工作时", "for Chinese text"), else null.
- At most 12 facts; fewer and better is right. None at all is a fine answer.

episode: digest = one line (at most 60 characters, user's language) of what this part of the conversation was about and how it ended; topics = up to 5 short keywords; mood = the user's evident mood in a few words, or null; chain = for a problem worked on, how it went in at most 160 characters ("试了 A → 卡在 B（原因）→ 改用 C，用户认可"), else null.

Answer with JSON only: {"facts": [...], "episode": {...}}. Every fact has all of these fields: kind, section, slot, text, provenance, memory_type, volatility, scope, certainty, confidence, sensitivity, condition, detail (an anti_pattern's parts, else null), entities, relations, evidence. The episode has digest, topics, mood, chain.`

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
    const text = redact(turn.text)
    if (turn.role === "user") lines.push(`[USER seq=${turn.seq} ${date(turn.at)}]`, text.slice(0, MAX_USER_CHARS), "")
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
export function check(proposed, turns, { allowSpecial = [] } = {}) {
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
    const items = Array.isArray(fact.evidence) ? fact.evidence : []
    const evidence = items
      .filter((item) => users.has(item?.seq) && typeof item.quote === "string" && grounded(item.quote, users.get(item.seq).text))
      .map((item) => ({ seq: item.seq, role: "user", quote: item.quote.trim().slice(0, 200), at: users.get(item.seq).at }))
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
        evidence.push({ seq: concluded.seq, role: "assistant", quote: concluded.quote.trim().slice(0, 200), at: assistants.get(concluded.seq).at })
        if (!evidence.some((e) => e.seq === reply.seq)) evidence.push({ seq: reply.seq, role: "user", quote: reply.text.trim().slice(0, 40), at: reply.at })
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
          { seq: approved.reply.seq, role: "user", quote: approved.reply.text.trim().slice(0, 40), at: approved.reply.at },
          { seq: approved.before.seq, role: "assistant", quote: sentenceFor(shownOf(approved.before), said), at: approved.before.at },
        )
      } else {
        provenance = "unverified"
        gate = "unbacked"
      }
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
    kept.push({
      kind: fact.kind,
      section: fact.section,
      slot: typeof fact.slot === "string" && /^[a-z]+(?:\.[a-z0-9_]+){1,3}$/.test(fact.slot) && !never(fact.slot) ? fact.slot : null,
      text: fact.text.trim().slice(0, 400),
      lang: /[㐀-鿿]/.test(fact.text) ? "zh" : "en",
      certainty: fact.certainty === "inferred" ? "inferred" : "stated",
      confidence: Math.max(0.3, Math.min(1, Number(fact.confidence) || 0.7)),
      occurred,
      condition: condition(fact.condition),
      sensitivity: special ? "special" : fact.sensitivity === "personal" ? "personal" : "normal",
      // A feeling, an event and a plan end by themselves (daysOf); anything else only when the model says so.
      ttl_days: fact.kind === "emotion" ? Math.min(Number(fact.ttl_days) || 14, 30) : (daysOf({ kind: fact.kind, ttl_days: fact.ttl_days, occurred }) ?? (Number.isInteger(fact.ttl_days) ? fact.ttl_days : null)),
      // Names, aliases, kinds and relations are kept and shown too (the profile's 常谈 index, the graph): each passes the
      // firewall the sentence passed, and one it rejects is left out, the fact kept (Codex on #73: an entity named
      // "pairing code is 482913" reached the profile).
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
      // A pattern or type stays a candidate (not shown to the agent) until it is seen in enough sessions (consolidate.mjs).
      // So does what no words of the user's carry (gate: why it waits).
      status: gate || fact.kind === "pattern" || fact.section === "type" ? "candidate" : "active",
      ...(gate ? { gate } : {}),
    })
  }
  return { kept, dropped }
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
export async function reconcile({ store, ask, candidates, session, neighbours, actor = "extract", extractor, allowSpecial = [], ownFault = null }) {
  const counts = { add: 0, duplicate: 0, supersede: 0, conditional: 0, dispute: 0 }
  const asks = []
  // When the user said it is when it holds from (valid time); the store records when it was written (transaction time).
  // Without this a fact read from January's conversation started today: a feeling looked fresh, ages were wrong (Codex, #73).
  const said = (fact) => {
    const times = fact.evidence.map((e) => e.at).filter((t) => typeof t === "number")
    const occurred = typeof fact.occurred === "string" ? Date.parse(fact.occurred) : NaN
    return Number.isFinite(occurred) ? occurred : times.length ? Math.min(...times) : undefined
  }
  // When the user last said it: what a forget is weighed against (said() places it on the timeline, by its stated date or first
  // sighting; a restatement after the forget, whatever date it carries, is new: Claude review on #73, round 27).
  const heard = (fact) => {
    const times = fact.evidence.filter((e) => e.role !== "assistant").map((e) => e.at).filter((t) => typeof t === "number")
    return times.length ? Math.max(...times) : undefined
  }
  const write = (fact, patch = {}) => {
    const id = store.add({ ...fact, ...patch, valid_from: patch.valid_from ?? said(fact), evidence: fact.evidence.map((e) => ({ ...e, session_id: session })), extractor }, actor)
    // The session that stated it is kept on the fact as a promoting one would be (Claude review on #73, round 8): an observed
    // twin read after it no longer keeps it stated once every stating session is deleted, whatever order they were read in.
    if (fact.status !== "candidate") store.confirmedBy?.(id, session)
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
    // Into a fact that is not special, special words are never kept: when, where and in which turn it was said again is
    // (timelines and "said again" count it), the quote left empty (round 16), and names that are special stay out too.
    const withhold = store.fact(id)?.sensitivity !== "special" && isSpecial(fact)
    for (const e of fact.evidence) store.addEvidence(id, { ...e, session_id: session, ...(withhold && SPECIAL.test(String(e.quote ?? "")) ? { quote: "" } : {}) })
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
  for (const fact of candidates) {
    // What the user took back is not read back in from the same turns (memory_forget before the session was extracted).
    // Nor what the user forgot by value, from any conversation said before they forgot it (a tombstone: the user's decision of
    // 2026-12-01). Said again after, it is new.
    if (actor !== "user" && (store.wasForgotten?.(session, fact) || store.tombstoned?.(fact, heard(fact) ?? Date.now()))) {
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
      const emptied = store.emptiedAfter?.(fact.slot, scope, cnd, Math.max(start, heard(fact) ?? start))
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
    const near = (await neighbours(fact)).slice(0, 8)
    // The same words in another project are another fact (Codex on #73: scope decides before likeness).
    // And the same words under another condition ("工作时" / "休息时") are another fact too.
    const cond = (c) => String(c ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")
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
  const match = async (list) => {
    const answer = await ask({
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
            const full = store.fact(item.id)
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
    })
    return Array.isArray(answer?.decisions) ? answer.decisions : []
  }
  const asMatching = (error) => Object.assign(error instanceof Error ? error : new Error(String(error)), { matching: true })
  let decisions = []
  // Facts the provider refuses to match (a content filter's 400 on these words): left out, not added unmatched and not held
  // against a user turn that did not cause it (Claude review on #73, round 13: the part's first turn took the strikes).
  const refused = new Set()
  try {
    decisions = await match(asks)
  } catch (error) {
    // Only an answer that cannot be read falls back to adding: a timeout, the model's account or a provider error ends the part
    // unread, so it is matched again later instead of writing duplicates and missing replacements (Claude review on #73, round 10).
    if (error?.code === "UNREADABLE_ANSWER") decisions = []
    else if (!ownFault?.(error)) throw asMatching(error)
    else {
      // The request's own fault: each fact is matched alone, and only the ones refused alone are left out (round 13).
      for (const [index, item] of asks.entries()) {
        try {
          decisions.push(...(await match([item])).filter((d) => d.index === 0).map((d) => ({ ...d, index })))
        } catch (single) {
          if (single?.code === "UNREADABLE_ANSWER") continue
          if (!ownFault(single)) throw asMatching(single)
          refused.add(index)
          store.log("extract", "match-refused", null, { session, seq: item.fact.evidence?.[0]?.seq ?? null, error: String(single?.message ?? single).slice(0, 200) })
        }
      }
    }
  }
  // The model proposes; the rules decide (Claude review on #73): never across projects, a duplicate only under the same
  // condition, and a replacement only forward in time — an older value read late becomes history behind the newer one.
  const cond = (c) => String(c ?? "").normalize("NFKC").toLowerCase().replace(/\s+/g, "")
  if (refused.size) counts.refused = refused.size
  const chains = new Map()
  asks.forEach(({ fact, near }, index) => {
    if (refused.has(index)) return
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
  for (const { target, items } of chains.values()) {
    const when = (fact) => said(fact) ?? Date.now()
    const stated = items.filter((fact) => fact.status !== "candidate").sort((a, b) => when(a) - when(b))
    // Each placed on the stored fact's chain as it stands (store.replace), whether said before or after it: a stored fact
    // said again after it began keeps those later sightings as a fact of its own, and this one goes between (Codex on #73:
    // evening work of February read late closed morning work said in January and March); one said before it goes between
    // it and its predecessor, cutting that one (Claude review on #73, round 14: history overlapped, and two reopened).
    for (const fact of stated) store.replace(target.id, write(fact), actor, when(fact))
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

/** The turns into the cold layer, whole: the assistant's with the list of what it did. */
export function indexTurns(store, sessionID, turns) {
  for (const turn of turns) {
    const text = turn.role === "assistant" && turn.actions?.length ? `${turn.text}\n${turn.actions.map((a) => `· ${a}`).join("\n")}` : turn.text
    if (text.trim()) store.addTurn(sessionID, turn.seq, turn.role, turn.at, redact(text))
  }
}

/**
 * Reads a session's new turns into memory: the turns themselves (for conversation search), facts and the episode line.
 * `read(sessionID, afterSeq)` → turns; returns a report.
 */
export async function extractSession({ store, ask, meta, turns, neighbours, allowSpecial, embedNew, known, onPart, ownFault = (error) => error?.code !== "MODEL_TIMEOUT", poison = null, maxAttempts = Infinity, scale = 1, splitTimeouts = false }) {
  const report = { session: meta.id, batches: 0, proposed: 0, kept: 0, dropped: {}, actions: { add: 0, duplicate: 0, supersede: 0, conditional: 0, dispute: 0 } }
  indexTurns(store, meta.id, turns)
  const users = turns.filter((t) => t.role === "user")
  if (!users.length) return report
  let episode = null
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
    const context = known ? await known(batch.filter((t) => t.role === "user").map((t) => t.text).join("\n").slice(0, 3000)) : []
    try {
      const answer = await ask({ purpose: "memory_extract", system: SYSTEM, user: render(meta, batch, context), schema: SCHEMA, maxTokens: 12000 })
      // Valid JSON is not yet an answer: without its facts list it fails like an unreadable one, so the cursor does not move
      // past the user's words (Codex on #73: {"error": …} marked a session done with nothing read).
      if (!answer || typeof answer !== "object" || !Array.isArray(answer.facts)) throw new Error("the answer has no facts list")
      return [{ batch, answer }]
    } catch (error) {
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
      return [...(await answerFor(batch.slice(0, cut))), ...(await answerFor([...withLead(batch.slice(0, cut)), ...batch.slice(cut)]))]
    }
  }
  // Each part reconciled before the next is read: what a later part is told is known includes what the earlier ones wrote.
  for (const whole of batches(turns, Math.max(MAX_BATCH_CHARS / 8, MAX_BATCH_CHARS * scale))) {
  for (const { batch, answer } of await answerFor(whole)) {
    report.batches++
    report.proposed += Array.isArray(answer?.facts) ? answer.facts.length : 0
    try {
      const { kept, dropped } = check(answer, batch, { allowSpecial })
      // Under the name memory already has for the project (the model makes names up: "starmap", "starmapserver").
      for (const fact of kept) fact.scope = canonicalScope(store, scopeIn(fact.scope, meta.directory))
      for (const d of dropped) report.dropped[d.why] = (report.dropped[d.why] ?? 0) + 1
      report.kept += kept.length
      const counts = await reconcile({ store, ask, candidates: kept, session: meta.id, neighbours, extractor: { prompt: PROMPT_VERSION, gates: GATES_VERSION, ...(typeof ask.model === "function" && ask.model() ? { model: ask.model() } : {}) }, allowSpecial: allowSpecial ?? [], ownFault })
      for (const [k, v] of Object.entries(counts)) report.actions[k] = (report.actions[k] ?? 0) + v
    } catch (error) {
      // A write that always fails is the part's poison too (round 9): known by the part's first user turn, cut out after maxAttempts.
      if (!ownFault(error)) throw error
      // The matching step's errors that reach here are the model's (reconcile leaves out the facts refused for their own
      // words: round 13), so they end the part above without a strike.
      throw tag(error, { poisonSeq: batch.find((t) => t.role === "user").seq })
    }
    if (answer?.episode?.digest) episode = answer.episode
    await embedNew?.()
  }
  onPart?.(whole.at(-1).seq)
  }
  const previous = store.episode(meta.id)
  // A summary is the model's words and kept like a fact's: secrets redacted, and a part still caught by the firewall (an
  // identity number, a secret redact() left) dropped (Codex on #73: "pairing code is 482913" was kept, searched and injected).
  const fit = (text) => {
    if (typeof text !== "string") return null
    const clean = redact(text)
    return never(clean) || !specialAllowed(clean, allowSpecial ?? []) ? null : clean
  }
  if (episode) {
    episode = { ...episode, digest: fit(episode.digest), mood: fit(episode.mood), chain: fit(episode.chain) }
    if (Array.isArray(episode.topics)) episode.topics = episode.topics.map((t) => fit(String(t))).filter(Boolean)
  }
  store.setEpisode({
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
  })
  return report
}

export { match }
