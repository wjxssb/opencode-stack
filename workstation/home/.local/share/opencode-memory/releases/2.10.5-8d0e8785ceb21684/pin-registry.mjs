// UACMC Phase 1: Memory's evidence bound to Core's transcript through pins.mjs.
//
// Every evidence row (a quote and the turn it came from) is located in the message Core holds and kept as a pin; the row
// records the pin, or why there is none:
//   pinned      one place in the message holds the quote (exactly, or with only whitespace changed)
//   ambiguous   it occurs in more than one place: nothing is chosen
//   not-found   the message holds no such words (the quote was paraphrased, or the message changed)
//   no-message  Core holds no such message (a deleted session; withdrawSession removes the evidence itself)
//   erased      the user erased that turn: it is never pinned again
// Deterministic: no model is asked anything. Core is read, never written.

import * as P from "./pins.mjs"

export function pinPending(store, core, { limit = 2000 } = {}) {
  const counts = { pinned: 0, ambiguous: 0, "not-found": 0, "no-message": 0, erased: 0 }
  if (!core) return counts
  store.immediateTx(() => {
    const rows = store.db
      .query("SELECT rowid AS r, fact_id, session_id, seq, source_message_id, quote FROM evidence WHERE pin_state IS NULL LIMIT ?")
      .all(limit)
    const mark = store.db.query("UPDATE evidence SET pin_id = ?, pin_state = ? WHERE rowid = ?")
    for (const row of rows) {
      if (!store.pinnable(row.session_id, row.seq)) {
        mark.run(null, "erased", row.r)
        counts.erased++
        continue
      }
      const res = P.pinQuote(core, { session_id: row.session_id, message_id: row.source_message_id, seq: row.seq, quote: row.quote, origin: "memory" })
      if (res.error) {
        mark.run(null, res.error, row.r)
        counts[res.error]++
        continue
      }
      const pin = res.pins[0]
      store.addPin(pin, `fact:${row.fact_id}`, "evidence")
      mark.run(pin.id, "pinned", row.r)
      counts.pinned++
    }
    if (rows.length) store.log("memory", "evidence_checked", null)
  })
  return counts
}

/**
 * Check pins against what Core holds now and record the outcome (pins.mjs verify). Returns counts by state. A pin whose
 * message is gone stops backing anything; the facts it backed are reported so lifecycle can re-examine them (Phase 4).
 */
export function checkPins(store, core, { ids, limit = 5000 } = {}) {
  const counts = { valid: 0, moved: 0, stale: 0, gone: 0 } // and unavailable / outdated, when an element pin waits
  const affected = new Set()
  const list = ids ?? store.db.query("SELECT id FROM pins ORDER BY checked_at ASC LIMIT ?").all(limit).map((r) => r.id)
  for (const id of list) {
    const pin = store.pin(id)
    if (!pin) continue
    // A turn erased by a path that did not drop its pins (an older Memory during a rollback, a passage erase) still has its
    // bytes in Core: the pin is gone all the same, so what rests on it leaves the network.
    let v
    if (!store.pinnable(pin.session_id, pin.seq)) v = { state: "gone" }
    else {
      const bytes = P.read(core, pin)
      // an element whose file cannot be read now, or changed since the last sync, is not gone: it waits
      v = bytes ? P.verify(pin, bytes) : { state: P.whyUnread(pin) ?? "gone" }
    }
    counts[v.state] = (counts[v.state] ?? 0) + 1
    store.markPin(id, v.state, v.pin)
    // outdated (the file changed since the last sync): what it backs is not known to hold now, so it leaves the active network
    // too; the sync that reads the change confirms it again by the bytes when it still holds. Unavailable (unreadable for now)
    // waits.
    if (v.state === "stale" || v.state === "gone" || v.state === "outdated")
      for (const r of store.db.query("SELECT owner FROM pin_refs WHERE pin_id = ?").all(id)) affected.add(r.owner)
  }
  return { counts, affected: [...affected] }
}

/** The words a pin covers, read from Core now; null unless the pin still verifies. */
export function quoteOf(store, core, id) {
  const pin = store.pin(id)
  if (!pin) return null
  const bytes = P.read(core, pin)
  const v = P.verify(pin, bytes)
  return v.state === "valid" ? P.spanText(pin, bytes) : null
}
