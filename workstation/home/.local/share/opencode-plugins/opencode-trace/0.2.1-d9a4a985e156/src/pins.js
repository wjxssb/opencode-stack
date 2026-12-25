// L3 Stage B / W4: Trace rests its claims on Core's one evidence registry and relation network (plugin API ctx.evidence).
//
// A claim that cites tool results says something those results showed. Core grounds the claim's text in the cited calls'
// messages (evidence.ground: each exact value, where the tool's recorded output states it of the same thing, pinned at statement level), so ACP's summaries and Memory's facts stating the same sentence rest on the same pin.
// Per cited call, the claim becomes claim:<ref> EVIDENCED_BY call:<session>/<callID> in Core's network, resting on those
// pins; Core verifies it by code when the record holds every value, and moves it to STALE when the user withdraws those
// words or the record changes. A value the record states of something else comes back misbound: kept with the claim, never
// pinned. Failures never fail the claim; a Core without the API pins nothing. The claim's own status is untouched.

/**
 * Ground a recorded claim in the tool results it cites. `events` are the cited Trace events (tool.after with the host's
 * session, message and call ids). Returns { pins, misbound, unbound, relations }.
 */
export async function groundClaim(evidence, { claimRef, node = `claim:${claimRef}`, subject, text, events }) {
  const out = { pins: [], misbound: [], unbound: [], relations: [] };
  if (typeof evidence?.ground !== 'function') return out;
  const calls = (events ?? []).filter((e) => e?.type === 'tool.after' && e.sessionID && e.messageID && e.callID);
  const bySession = new Map();
  for (const e of calls) bySession.set(e.sessionID, [...(bySession.get(e.sessionID) ?? []), e]);
  for (const [sessionID, list] of bySession) {
    let g;
    try {
      g = await evidence.ground({ sessionID, text, messageIDs: [...new Set(list.map((e) => e.messageID))], standings: ['tool'], ref: { holder: 'trace', key: node, role: 'cites' } });
    } catch { continue; }
    out.pins.push(...g.pins.map((p) => p.id));
    out.misbound.push(...g.misbound);
    out.unbound.push(...g.unbound);
    if (typeof evidence.relate !== 'function') continue;
    for (const e of list) {
      // the pins in this call's output
      const own = g.pins.filter((p) => p.messageID === e.messageID && p.block === `tool:${e.callID}:out`);
      if (!own.length) continue;
      try {
        const r = await evidence.relate({ src: node, kind: 'EVIDENCED_BY', dst: `call:${sessionID}/${e.callID}`, claim: String(subject).slice(0, 2000), pins: [...new Set(own.map((p) => p.id))] });
        if (!r?.relation) continue;
        let rel = r.relation;
        if (rel.state === 'SUPPORTED') {
          const v = await evidence.moveRelation({ id: rel.id, to: 'VERIFIED', terms: [...new Set(own.map((p) => p.value))] });
          if (v?.relation) {
            const a = await evidence.moveRelation({ id: rel.id, to: 'ACTIVE', reason: 'the tool record holds what the claim states' });
            rel = a?.relation ?? v.relation;
          }
        }
        out.relations.push({ id: rel.id, state: rel.state });
      } catch { /* the claim stands without it */ }
    }
  }
  out.pins = [...new Set(out.pins)];
  return out;
}

const factNode = (sessionID, key) => `fact:${sessionID}/${String(key).slice(0, 120)}`;

/**
 * The working ledger's world facts (trace_note; the ledger production runs): each new or changed fact that cites a tool
 * result is grounded in that call's record, and becomes fact:<session>/<key> EVIDENCED_BY call:<session>/<callID>. A fact
 * replaced or dropped leaves the network: its relation is SUPERSEDED and its pins are let go. `changed`: [{key, value,
 * messageID, callID}]; `gone`: keys replaced or no longer kept. Returns [{key, misbound}] for the facts whose cited record
 * gives the value to something else.
 */
export async function groundFacts(evidence, { sessionID, changed = [], gone = [] }) {
  const out = [];
  if (typeof evidence?.ground !== 'function') return out;
  for (const key of gone) {
    try {
      for (const r of await evidence.relations({ node: factNode(sessionID, key) }))
        if (['SUPPORTED', 'VERIFIED', 'ACTIVE', 'CANDIDATE'].includes(r.state)) await evidence.moveRelation({ id: r.id, to: r.state === 'ACTIVE' ? 'SUPERSEDED' : 'REVOKED', reason: 'the fact was replaced or dropped from the ledger' });
      await evidence.unpin({ scope: sessionID, holder: 'trace', key: factNode(sessionID, key) });
    } catch { /* the next recheck finds it */ }
  }
  for (const f of changed) {
    if (!f.messageID || !f.callID) continue;
    const g = await groundClaim(evidence, { claimRef: factNode(sessionID, f.key), node: factNode(sessionID, f.key), subject: `${f.key}: ${f.value}`, text: `${f.key}: ${f.value}`,
      events: [{ type: 'tool.after', sessionID, messageID: f.messageID, callID: f.callID }] });
    if (g.misbound.length) out.push({ key: f.key, misbound: g.misbound });
  }
  return out;
}
