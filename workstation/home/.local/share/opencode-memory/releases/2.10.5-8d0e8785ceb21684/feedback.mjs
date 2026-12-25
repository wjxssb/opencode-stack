// What became of a fact that was put into a request unasked (phase 3, the user's design of 2026-11-30: "在线效用闭环"). Checked
// in the background, never on the way of a request: did the assistant's reply follow it (used), and did the user's next words say
// it was wrong or old (contradicted)? A fact strongly contradicted twice, and more often than it was used, goes to the review queue
// (disputed) and is no longer put in unasked. U(f) in the ranking reads these counts.

import { words } from "./segment.mjs"
import { human, userText, assistantText, hostNotice } from "./sessions.mjs"

// Only words that say a remembered thing is old or was misremembered (Claude review on #73, round 8): a generic "不对" / "错了" /
// "wrong" is about the work at hand ("不对，Bonsai 还是没起来"), and with any one of the fact's words it disputed correct facts.
// "不再" and "stopped" only as giving something up (Claude review on #73, round 9: "pnpm 装依赖不再卡住了", "I stopped getting pnpm
// errors" are debugging talk); "I stopped <verb>ing" is left out too, it is as often a symptom gone as a habit dropped.
const CONTRA = /(记错|早就不用|已经不用|不再(?:用|使用|是|选)|早换了|早就换|已经换|换成了|改成了|过时|no longer|not anymore|out ?of ?date|outdated|\b(?:i|we)(?:'ve| have)? switched\b|\bstopped (?:using|going with)\b)/i
const WAIT_MS = 2 * 60_000 // a reply has come by then
const GIVE_UP_MS = 6 * 3600_000 // no next message of the user's by then: judged on the reply alone

export function migrateFeedback(db) {
  db.exec(`CREATE TABLE IF NOT EXISTS injections(n INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, fact_id TEXT NOT NULL,
    at INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0, used INTEGER, contradicted INTEGER, strong INTEGER, answer TEXT);
    CREATE INDEX IF NOT EXISTS injections_open ON injections(checked, at);`)
}

export function recordInjected(store, sessionID, facts, at = Date.now()) {
  for (const row of facts) store.db.query("INSERT INTO injections(session_id, fact_id, at) VALUES (?, ?, ?)").run(sessionID, row.fact.id, at)
}

/** The words a fact is recognized by: its entities' names and its own longer words. */
export function keywords(store, fact) {
  const names = store.namesOf ? store.namesOf(store.db.query("SELECT entity_id FROM fact_entities WHERE fact_id = ?").all(fact.id).map((r) => r.entity_id)) : []
  const own = words(fact.text).filter((w) => w.length >= 2 && !["用户", "user", "希望", "要求", "喜欢"].includes(w))
  return [...new Set([...names.flatMap((n) => words(n)), ...own])].slice(0, 24)
}

const overlap = (keys, text) => {
  if (!keys.length) return 0
  const seen = new Set(words(text))
  return keys.filter((k) => seen.has(k)).length / keys.length
}

/**
 * What the user's next words say of a fact (Claude review on #73, round 8). A signal: a memory-specific phrase in a clause that
 * names the fact (one of its words beside the phrase, so "换成了" is about the fact's subject); it is counted (contradicted) and
 * lowers U(f). Strong: a signal whose message also shares as much of the fact's words as a reply must to count as used; only
 * strong signals dispute. 0 none, 1 signal, 2 strong.
 */
export function contradiction(keys, next, used = 0.34) {
  if (!next || !keys.length || !CONTRA.test(next)) return 0
  const about = String(next)
    .split(/[。！？!?;；\n,，]+|\.(?:\s|$)/)
    .some((clause) => CONTRA.test(clause) && overlap(keys, clause) > 0)
  if (!about) return 0
  return overlap(keys, next) >= used ? 2 : 1
}

const PAGE = 50
const USER_ROWS = 400 // user messages looked through for the next one of the user's own (host notices are skipped)
const REPLY_ROWS = 200 // assistant messages read for the reply
const REPLY_CHARS = 20_000

const parsed = (row) => {
  try {
    return JSON.parse(row.data)
  } catch {
    return null
  }
}

/**
 * What came after the injection in the session: the assistant's words before the user's next message, and that message. The
 * user's next message is looked for on its own (Codex on #73: one window of 60 messages after the injection hid the reply to
 * a long agent turn for ever, and after GIVE_UP_MS it was settled as no reply), each part bounded by itself.
 */
function after(db, sessionID, at) {
  let next = null
  let answer = null
  let nextSeq = null
  let seq = Number.MIN_SAFE_INTEGER
  for (let read = 0; read < USER_ROWS && next === null; ) {
    const rows = db
      .query("SELECT id, seq, data FROM session_message WHERE session_id = ? AND type = 'user' AND time_created > ? AND seq > ? ORDER BY seq LIMIT ?")
      .all(sessionID, at + 1000, seq, PAGE)
    for (const row of rows) {
      seq = row.seq
      const data = parsed(row)
      if (!data || !human(data)) continue
      const text = userText(data)
      if (text && !hostNotice(text)) {
        next = text
        answer = row.id
        nextSeq = row.seq
        break
      }
    }
    read += rows.length
    if (rows.length < PAGE) break
  }
  const replies = db
    .query(`SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant' AND time_created >= ?${nextSeq === null ? "" : " AND seq < ?"} ORDER BY seq LIMIT ?`)
    .all(...(nextSeq === null ? [sessionID, at, REPLY_ROWS] : [sessionID, at, nextSeq, REPLY_ROWS]))
  let reply = ""
  for (const row of replies) {
    const data = parsed(row)
    if (data) reply += "\n" + assistantText(data)
    if (reply.length >= REPLY_CHARS) break
  }
  return { reply: reply.slice(0, REPLY_CHARS), next, answer }
}

/** Settles injections old enough to judge. Returns counts. */
export function settle(store, sessionsDB, { now = Date.now(), used = 0.34 } = {}) {
  const open = store.db.query("SELECT n, session_id, fact_id, at FROM injections WHERE checked = 0 AND at < ? ORDER BY at LIMIT 200").all(now - WAIT_MS)
  const report = { checked: 0, used: 0, contradicted: 0, disputed: 0 }
  for (const row of open) {
    const fact = store.fact(row.fact_id)
    if (!fact) {
      store.db.query("UPDATE injections SET checked = 1 WHERE n = ?").run(row.n)
      continue
    }
    const { reply, next, answer } = after(sessionsDB, row.session_id, row.at)
    if (next === null && now - row.at < GIVE_UP_MS) continue
    // Do not hold a writer lock while reading Core. A deletion or another judge may
    // have retired this row in the meantime. Commit the receipt and counters together.
    store.immediateTx(() => {
      if (!store.db.query("SELECT 1 FROM injections WHERE n=? AND session_id=? AND fact_id=? AND at=? AND checked=0")
        .get(row.n, row.session_id, row.fact_id, row.at)) return
      const fact = store.fact(row.fact_id)
      if (!fact) return
      // One reply of the user's is one judgement of a fact, however many calls of its turn carried it (Codex on #73: two
      // injections before one correction counted as two strong contradictions and disputed the fact at once). Without a next
      // message, the session's last turn is the one answer.
      const key = answer ?? "end"
      const judged = store.db
        .query("SELECT 1 FROM injections WHERE fact_id = ? AND session_id = ? AND answer = ? AND checked = 1 AND n != ? LIMIT 1")
        .get(row.fact_id, row.session_id, key, row.n)
      if (judged) {
        store.db.query("UPDATE injections SET checked = 1, used = 0, contradicted = 0, strong = 0, answer = ? WHERE n = ?").run(key, row.n)
        return
      }
      const keys = keywords(store, fact)
      const wasUsed = overlap(keys, reply) >= used
      const said = contradiction(keys, next, used)
      const wasContradicted = said > 0
      store.db.query("UPDATE injections SET checked = 1, used = ?, contradicted = ?, strong = ?, answer = ? WHERE n = ?").run(wasUsed ? 1 : 0, wasContradicted ? 1 : 0, said === 2 ? 1 : 0, key, row.n)
      store.db.query("UPDATE facts SET used = used + ?, contradicted = contradicted + ? WHERE id = ?").run(wasUsed ? 1 : 0, wasContradicted ? 1 : 0, fact.id)
      report.checked++
      if (wasUsed) report.used++
      if (wasContradicted) {
        report.contradicted++
        // Signals alone never dispute (Claude review on #73, round 8): two strong ones, outnumbering the uses, do.
        const now2 = store.fact(fact.id)
        const strong = store.db.query("SELECT COUNT(*) AS n FROM injections WHERE fact_id = ? AND strong = 1").get(fact.id).n
        if (strong >= 2 && strong > now2.used && now2.status === "active") {
          store.update(fact.id, { status: "disputed" }, "feedback", "dispute")
          report.disputed++
        }
      }
    })
  }
  return report
}

export { CONTRA }
