// An unclassified statement is recent conversation evidence, not a lasting fact. The server only holds references to
// messages the user actually typed. All text is read from the bound Core database when a relevant search asks for it.
import { hostNotice, human, retentionDenied, userText } from "./sessions.mjs"
import { never } from "./extract.mjs"
import { readerFor } from "./access.mjs"
import { words } from "./segment.mjs"
import { projectOf } from "./scope.mjs"

const WINDOW_MS = 15 * 60000
const MAX_SESSIONS = 128
/** A recent statement is short (350 characters); a message stored larger than this is no recent statement, and is not read (262a 2). */
const MESSAGE_CHARS = 65536


export function source(db, store, id, session, allow, forRemoval = false) {
  const row = db.query(`SELECT m.seq, m.time_created AS at, m.data, s.directory FROM session_message m
    JOIN session_v2 s ON s.id=m.session_id WHERE m.id=? AND s.id=? AND s.parent_id IS NULL AND m.type='user' AND length(m.data) <= ${MESSAGE_CHARS}`).get(id, session)
  if (!row || row.at < Date.now() - WINDOW_MS || row.at > Date.now() || store.workingIgnored(session, row.seq) || store.get(`off:${session}`) === "1" || row.seq <= Number(store.get(`working_through:${session}`) ?? -1)) return null
  if (store.db.query(`SELECT 1 FROM erased_turns WHERE session_id=?1 AND seq=?2 UNION ALL
    SELECT 1 FROM retracted_turns WHERE session_id=?1 AND seq=?2 LIMIT 1`).get(session, row.seq)) return null
  if (!forRemoval && store.workingConsolidated(session, row.seq, row.at)) return null
  let data
  try { data = JSON.parse(row.data) } catch { return null }
  if (!human(data) || data.metadata?.["opencode.synthetic"] || data.metadata?.["opencode.command"]) return null
  const text = userText(data).trim()
  if (text.length < 4 || text.length > 350 || /[\n\r？?]|^[/<]/.test(text) || hostNotice(text) || retentionDenied(text) || never(text) ||
    // not an exact address, nothing of a special category closed now: the reader's rule for free text (access.mjs)
    !readerFor(store, { allowSpecial: allow }).open(text)) return null
  if (/^(?:who|what|which|where|when|why|how|can you|could you|do you)\b|(?:什么|怎么|怎样|哪里|哪儿|何时|是否|记得吗|帮我查|帮我找)|吗[。.]?$/i.test(text)) return null
  return { id: `working:${id}`, session, seq: row.seq, at: row.at, directory: row.directory, text }
}

export function createWorkingView() {
  const active = new Map()
  function observe(db, store, { id, session, role, privateOwner, text, allow }) {
    if (!id || !session || !role || !text || active.get(session)?.id === id) return
    const latest = source(db, store, id, session, allow)
    if (!latest || latest.text !== text || (active.get(session)?.seq ?? -1) >= latest.seq) return
    active.delete(session)
    active.set(session, { id, seq: latest.seq, role, privateOwner, directory: latest.directory, at: latest.at })
    if (active.size > MAX_SESSIONS) active.delete(active.keys().next().value)
  }
  function match(db, store, { session, role, privateOwner, directory, allow, query, id }) {
    if (!session || !role || !directory) return null
    const tokens = new Set(words(query).filter((w) => w.length >= 2))
    if (!id && !tokens.size) return null
    const refs = privateOwner ? [...active.entries()].reverse() : [[session, active.get(session)]]
    for (const [sid, ref] of refs) {
      if (!ref || ref.at < Date.now() - WINDOW_MS || ref.directory !== directory || ref.role !== role || (id && `working:${ref.id}` !== id)) continue
      if (sid !== session && (!ref.privateOwner || !projectOf(directory))) continue
      const row = source(db, store, ref.id, sid, allow, !!id)
      if (!row || row.directory !== directory) continue
      if (!id) {
        const matching = [...new Set(words(row.text).filter((word) => tokens.has(word)))]
        if (!matching.length || (tokens.size > 1 && matching.length < 2 && matching[0].length < 6)) continue
      }
      return row
    }
    return null
  }
  /**
   * The statements `id` may name, from what this view holds alone (nothing of Core read): [{ ref, session }]. Read where the forget is
   * worked out (forget-plan.mjs resolveWorking; 263a 2), as `match` reads them.
   */
  function refsOf({ session, role, privateOwner, directory, id }) {
    if (!session || !role || !directory || !id) return []
    const refs = privateOwner ? [...active.entries()].reverse() : [[session, active.get(session)]]
    const out = []
    for (const [sid, ref] of refs) {
      if (!ref || ref.at < Date.now() - WINDOW_MS || ref.directory !== directory || ref.role !== role || `working:${ref.id}` !== id) continue
      if (sid !== session && (!ref.privateOwner || !projectOf(directory))) continue
      out.push({ ref: ref.id, session: sid })
    }
    return out
  }
  return { observe, match, refsOf, drop: (session) => active.delete(session) }
}
