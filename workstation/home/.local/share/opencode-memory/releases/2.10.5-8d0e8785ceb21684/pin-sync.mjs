// L3 Stage B: Memory's pins become a read model of the one registry Core holds (core session/evidence.ts).
//
// Memory keeps its pins and pin_refs tables (its own queries join them), but they are no longer a second registry: every
// reference Memory rests on a pin, from whichever of its many write sites (facts, relations, headers, UEG elements,
// forgetting, merging), is mirrored to Core by triggers on pin_refs into core_pin_outbox, in the writer's own transaction,
// and sent through the plugin evidence API:
//   transcript pin  → ctx.evidence.pin by range and hash, at statement level, so Memory and ACP (and Trace, Goal,
//                     Checkpoint) citing the same sentence rest on the same Core pin. Core checks the range against the
//                     message and refuses words the user withdrew.
//   element/region  → ctx.evidence.pinForeign (Memory holds those bytes; scope = artifact, source = revision, block = element)
//   a reference gone → ctx.evidence.unpin for the Core pin it was sent as (recorded in core_pins)
// Nothing here asks a model; a send that fails stays queued for the next turn. Without the API (an older Core) everything
// stays queued.

export function ensurePinSync(db) {
  db.exec(`
    CREATE TABLE IF NOT EXISTS core_pin_outbox(n INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, pin_id TEXT NOT NULL,
      owner TEXT NOT NULL, role TEXT NOT NULL, kind TEXT, scope TEXT, at INTEGER NOT NULL, sent_at INTEGER, outcome TEXT);
    CREATE INDEX IF NOT EXISTS core_pin_outbox_pending ON core_pin_outbox(sent_at, n);
    -- the Core pin a Memory pin was sent as (a statement can be wider than Memory's quote)
    CREATE TABLE IF NOT EXISTS core_pins(pin_id TEXT NOT NULL, owner TEXT NOT NULL, core_pin TEXT NOT NULL, scope TEXT NOT NULL,
      PRIMARY KEY(pin_id, owner));
    CREATE TRIGGER IF NOT EXISTS pin_refs_core_add AFTER INSERT ON pin_refs BEGIN
      INSERT INTO core_pin_outbox(op, pin_id, owner, role, kind, scope, at)
        SELECT 'pin', NEW.pin_id, NEW.owner, NEW.role, COALESCE(p.kind, 'transcript'), p.session_id, CAST(unixepoch('subsec') * 1000 AS INTEGER)
        FROM pins p WHERE p.id = NEW.pin_id;
    END;
    -- a reference removed, directly or by its pin's deletion (the cascade fires this too): the scope comes from what was sent
    CREATE TRIGGER IF NOT EXISTS pin_refs_core_drop AFTER DELETE ON pin_refs BEGIN
      INSERT INTO core_pin_outbox(op, pin_id, owner, role, at) VALUES ('unpin', OLD.pin_id, OLD.owner, OLD.role, CAST(unixepoch('subsec') * 1000 AS INTEGER));
    END;
  `)
  // once: what was referenced before the registry existed is sent too
  const done = db.query("SELECT value FROM meta WHERE key = 'core_pin_backfill'").get()
  if (!done) {
    db.transaction(() => {
      db.exec(`INSERT INTO core_pin_outbox(op, pin_id, owner, role, kind, scope, at)
        SELECT 'pin', r.pin_id, r.owner, r.role, COALESCE(p.kind, 'transcript'), p.session_id, CAST(unixepoch('subsec') * 1000 AS INTEGER)
        FROM pin_refs r JOIN pins p ON p.id = r.pin_id ORDER BY p.created_at`)
      db.query("INSERT OR REPLACE INTO meta(key, value) VALUES ('core_pin_backfill', ?)").run(String(Date.now()))
    })()
  }
}

/** What is waiting: the last op per (pin, owner) only (a pin made and dropped before a send is neither sent nor dropped in Core). */
export function pendingPins(db, limit = 500) {
  const rows = db.query("SELECT * FROM core_pin_outbox WHERE sent_at IS NULL ORDER BY n LIMIT ?").all(limit)
  const last = new Map()
  for (const r of rows) last.set(`${r.pin_id}\u0000${r.owner}`, r)
  return { rows, last: [...last.values()] }
}

/**
 * Send what is queued. `evidence` is the plugin context's domain. Returns {sent, refused, failed, waiting}. A refusal
 * (the words are gone, changed or withdrawn) is final for that reference: Memory's own checks mark its pin; nothing is retried.
 */
export async function flushPins(db, evidence, { limit = 500 } = {}) {
  const waiting = () => db.query("SELECT COUNT(*) AS n FROM core_pin_outbox WHERE sent_at IS NULL").get().n
  if (typeof evidence?.pin !== "function") return { sent: 0, refused: 0, failed: 0, waiting: waiting() }
  const { rows, last } = pendingPins(db, limit)
  const done = db.query("UPDATE core_pin_outbox SET sent_at = ?, outcome = ? WHERE n = ?")
  const keep = new Set(last.map((r) => r.n))
  let sent = 0,
    refused = 0,
    failed = 0
  // superseded ops (a later op on the same reference is in this batch) are closed without a send
  for (const r of rows) if (!keep.has(r.n)) done.run(Date.now(), "superseded", r.n)
  for (const r of last) {
    try {
      if (r.op === "unpin") {
        const mapped = db.query("SELECT core_pin, scope FROM core_pins WHERE pin_id = ? AND owner = ?").get(r.pin_id, r.owner)
        // still referenced in another role: the Core reference stays
        const still = db.query("SELECT 1 FROM pin_refs WHERE pin_id = ? AND owner = ?").get(r.pin_id, r.owner)
        if (mapped && !still) {
          const shared = db.query("SELECT COUNT(*) AS n FROM core_pins WHERE owner = ? AND core_pin = ?").get(r.owner, mapped.core_pin).n
          // another Memory pin of the same owner rests on the same Core statement pin: it stays referenced
          if (shared <= 1) await evidence.unpin({ scope: mapped.scope, holder: "memory", key: r.owner, pinIDs: [mapped.core_pin] })
          // only then: forgotten first, a stop in between left Core holding it for good (2026-12-13)
          db.query("DELETE FROM core_pins WHERE pin_id = ? AND owner = ?").run(r.pin_id, r.owner)
        } else if (!mapped && !still && typeof evidence.pins === "function") {
          // sent, and stopped before that was noted here: what Core holds in this owner's name that nothing here accounts for goes
          const noted = new Set(db.query("SELECT core_pin FROM core_pins WHERE owner = ?").all(r.owner).map((x) => x.core_pin))
          const due = db.query("SELECT 1 FROM pin_refs WHERE owner = ? AND pin_id NOT IN (SELECT pin_id FROM core_pins WHERE owner = ?)").get(r.owner, r.owner)
          if (!due) for (const p of (await evidence.pins({ holder: "memory", key: r.owner })) ?? []) if (!noted.has(p.id)) await evidence.unpin({ scope: p.scope, holder: "memory", key: r.owner, pinIDs: [p.id] })
        }
        done.run(Date.now(), mapped ? "unpinned" : "never-sent", r.n)
        sent++
        continue
      }
      const pin = db.query("SELECT * FROM pins WHERE id = ?").get(r.pin_id)
      if (!pin) {
        done.run(Date.now(), "gone", r.n)
        continue
      }
      const ref = { holder: "memory", key: r.owner, role: r.role }
      let corePin = null
      let scope = pin.session_id
      if ((pin.kind ?? "transcript") === "transcript") {
        const res = await evidence.pin({
          sessionID: pin.session_id,
          messageID: pin.message_id,
          range: { block: pin.block, start: pin.start_byte, end: pin.end_byte, hash: pin.hash },
          unit: "statement",
          ref,
        })
        if (res?.error) {
          done.run(Date.now(), `refused:${res.error}`, r.n)
          refused++
          continue
        }
        corePin = res.pin.id
      } else {
        const ids = await evidence.pinForeign({
          scope,
          kind: pin.kind,
          pins: [{ source: pin.message_id, block: pin.block, start: pin.start_byte, end: pin.end_byte, hash: pin.hash, blockHash: pin.block_hash }],
          ref,
        })
        corePin = ids?.[0] ?? null
        if (!corePin) {
          done.run(Date.now(), "refused:foreign", r.n)
          refused++
          continue
        }
      }
      db.query("INSERT OR REPLACE INTO core_pins(pin_id, owner, core_pin, scope) VALUES (?, ?, ?, ?)").run(r.pin_id, r.owner, corePin, scope)
      done.run(Date.now(), corePin === r.pin_id ? "pinned" : `pinned:${corePin}`, r.n)
      sent++
    } catch (error) {
      db.query("UPDATE core_pin_outbox SET outcome = ? WHERE n = ?").run(String(error?.message ?? error).slice(0, 200), r.n)
      failed++
    }
  }
  return { sent, refused, failed, waiting: waiting() }
}

/** The Core pins a Memory object rests on (for components that read the shared network by Memory's keys). */
export function corePinsOf(db, owner) {
  return db.query("SELECT DISTINCT core_pin FROM core_pins WHERE owner = ?").all(owner).map((r) => r.core_pin)
}
