// The agent screen's journal, read for one worker session: who held the screen and when, what was refused, and
// each recording with the time it ended.
//
// The journal is the host's record (written by the agent-screen recorder and the visual sandbox), kept apart from
// what any model was told. A user who takes the screen over during a recording appears there with the second it
// happened, whether or not the worker's script kept the sandbox's answer.
//
// READ-ONLY and fail-open: the database is opened read-only, one bounded query, and any failure (no journal,
// another schema, a locked file) is a reason string for the pack's coverage gaps. Nothing is written.

import { DatabaseSync } from "node:sqlite";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const KINDS = ["control", "refused", "watch", "open", "close"];
const ROWS = 400;

/** Mirrors the journal's own default: OPENCODE_SCREEN_JOURNAL, else <XDG data>/opencode-screen-journal. */
export function screenJournalFile(env = process.env) {
  const root = env.OPENCODE_SCREEN_JOURNAL || path.join(env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"), "opencode-screen-journal");
  return path.join(root, "journal.db");
}

/**
 * @param {string} sessionID worker session
 * @returns {Promise<{available: true, events: Array<{t:number, kind:string, owner:string|null, actor:string|null, data:object}>} | {available: false, reason: string}>}
 */
export async function readScreenJournal(sessionID, { file = screenJournalFile() } = {}) {
  if (typeof sessionID !== "string" || !sessionID) return { available: false, reason: "no worker session" };
  if (!fs.existsSync(file)) return { available: false, reason: "no agent screen journal on this host" };
  let db;
  try {
    // The same read-only opening as the working-ledger bridge: a writer holding the journal costs at most 50 ms
    db = new DatabaseSync(file, { readOnly: true });
    db.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=50;");
    const rows = db.prepare(
      `select t, kind, owner, actor, data from event where session = ? and kind in (${KINDS.map(() => "?").join(",")}) order by t limit ${ROWS + 1}`,
    ).all(sessionID, ...KINDS);
    const events = rows.slice(0, ROWS).map((row) => {
      let data = {};
      try { const parsed = JSON.parse(row.data); if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) data = parsed; } catch { /* a row without readable data keeps its kind and time */ }
      return { t: Number(row.t), kind: String(row.kind), owner: row.owner ?? null, actor: row.actor ?? null, data };
    });
    return { available: true, events, ...(rows.length > ROWS ? { clipped: true } : {}) };
  } catch (error) {
    return { available: false, reason: `agent screen journal not readable (${String(error?.message ?? error).slice(0, 120)})` };
  } finally { try { db?.close(); } catch { /* already closed */ } }
}
