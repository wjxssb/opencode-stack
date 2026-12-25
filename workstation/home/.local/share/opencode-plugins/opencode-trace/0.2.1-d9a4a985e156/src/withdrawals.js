// L3 Stage A: what the user took back in a conversation (Core's session_withdrawal, read through the plugin withdrawal API)
// is not handed to a model by Trace either. A tool call's events belong to the assistant message that made it; when that
// message is withdrawn whole (forget, retract or erase), its events and the blobs they hold are withheld. A blob held by
// several events is withheld if any of them is. Nothing is rewritten: the ledger keeps its bytes and hashes.
// A Core without the API has no withdrawals. A check that fails withholds that session's records (fails closed).

export const WITHHELD = 'This record is withdrawn: the user took it back in the conversation (forget or erase), so Trace does not hand it out.';

export class Withdrawals {
  constructor(trace) { this.trace = trace; }

  /** sid -> Set of wholly withdrawn message ids, or null when that session could not be checked. */
  async messages(sessionIDs) {
    const api = this.trace.ctx?.withdrawal;
    const out = new Map();
    if (typeof api?.withdrawn !== 'function') return out;
    await Promise.all([...new Set(sessionIDs)].filter(Boolean).map(async (sid) => {
      try {
        const rows = await api.withdrawn(sid);
        out.set(sid, new Set((rows ?? []).filter(r => !r.span).map(r => r.messageID)));
      } catch { out.set(sid, null); }
    }));
    return out;
  }

  /** The events that hold a ref: the event itself, or the events whose payload or outputs it is. */
  owners(ref) {
    const index = this.trace.store?.index;
    if (!index || typeof ref !== 'string') return [];
    if (ref.startsWith('evt_')) { const e = index.get(ref); return e ? [e] : []; }
    const out = [];
    for (const e of index.values()) if (e.payloadRef === ref || e.outputs?.some(o => o.ref === ref)) out.push(e);
    return out;
  }

  /** The refs among these that are withheld. */
  async withheld(refs) {
    const list = [...new Set(refs)].filter(r => typeof r === 'string');
    const owners = new Map(list.map(r => [r, this.owners(r)]));
    const sessions = [...owners.values()].flat().filter(e => e.sessionID && e.messageID).map(e => e.sessionID);
    if (!sessions.length) return new Set();
    const gone = await this.messages(sessions);
    if (!gone.size) return new Set();
    const hidden = (e) => {
      if (!e.sessionID || !e.messageID || !gone.has(e.sessionID)) return false;
      const set = gone.get(e.sessionID);
      return set === null || set.has(e.messageID);
    };
    return new Set(list.filter(r => owners.get(r).some(hidden)));
  }

  /** Throw when a ref the model asked for is withheld. */
  async guard(ref) {
    if ((await this.withheld([ref])).has(ref)) throw new Error(WITHHELD);
  }
}
