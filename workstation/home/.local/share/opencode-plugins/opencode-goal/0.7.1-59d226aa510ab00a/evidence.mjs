// W4: a milestone's evidence rests on Core's one registry and relation network (plugin API ctx.evidence).
//
// A milestone is passed with evidence: what was compared with its acceptance condition. Core grounds that text in the
// session's tool records (evidence.ground: each exact value, where a tool's recorded result states it of the same thing; the
// user asking for it is no proof of it, pinned at statement level under goal / milestone:<session>:<id>), and per tool call that shows it the milestone
// becomes goal:<session>/<id> EVIDENCED_BY call:<session>/<callID> in Core's network. What Goal keeps on the milestone:
//   check: "grounded"      every exact value the evidence states is in the records, of the same thing
//          "contradicted"  a value the records state of something else (misbound): the milestone does not count as passed
//          "unchecked"     no exact value to check (prose), or no registry: as before
//          "withdrawn"     its relations left the network since (the user withdrew those words, or they changed)
// Nothing here asks a model; a failure leaves the milestone as the model recorded it.

const key = (sessionID, id) => `milestone:${sessionID}:${id}`
const node = (sessionID, id) => `goal:${sessionID}/${id}`

/** Ground one passed milestone's evidence. Returns what to keep on it: { check, grounded?, misbound?, relations? }. */
export async function groundMilestone(evidence, sessionID, item) {
  if (typeof evidence?.ground !== "function" || item?.status !== "passed" || !item.evidence?.trim()) return { check: "unchecked" }
  let g
  try {
    g = await evidence.ground({ sessionID, text: item.evidence, standings: ["tool"], ref: { holder: "goal", key: key(sessionID, item.id), role: "criterion" } })
  } catch {
    return { check: "unchecked" }
  }
  const relations = []
  if (typeof evidence.relate === "function") {
    const calls = new Map()
    for (const p of g.pins) {
      const m = /^tool:(.+):out$/.exec(p.block)
      if (m) calls.set(m[1], [...(calls.get(m[1]) ?? []), p])
    }
    for (const [callID, pins] of calls) {
      try {
        const r = await evidence.relate({ src: node(sessionID, item.id), kind: "EVIDENCED_BY", dst: `call:${sessionID}/${callID}`, claim: `${item.title}: ${item.evidence}`.slice(0, 2000), pins: [...new Set(pins.map((p) => p.id))] })
        let rel = r?.relation
        if (rel?.state === "SUPPORTED") {
          const v = await evidence.moveRelation({ id: rel.id, to: "VERIFIED", terms: [...new Set(pins.map((p) => p.value))] })
          if (v?.relation) rel = (await evidence.moveRelation({ id: rel.id, to: "ACTIVE", reason: "the tool record holds what the evidence states" }))?.relation ?? v.relation
        }
        if (rel) relations.push(rel.id)
      } catch {}
    }
  }
  const check = g.misbound.length ? "contradicted" : g.pins.length ? "grounded" : "unchecked"
  return {
    check,
    ...(g.pins.length ? { grounded: [...new Set(g.pins.map((p) => p.value))] } : {}),
    ...(g.misbound.length ? { misbound: g.misbound.map((m) => `${m.value}: the record says "${m.rival.slice(0, 160)}"`) } : {}),
    ...(relations.length ? { relations } : {}),
  }
}

/** Passed milestones whose relations have left Core's network since: their evidence no longer stands. */
export async function recheckMilestones(evidence, milestones) {
  if (typeof evidence?.relations !== "function") return new Set()
  const ids = milestones.flatMap((m) => (m.status === "passed" && m.relations?.length ? m.relations : []))
  if (!ids.length) return new Set()
  let rows
  try {
    rows = await evidence.relations({ ids })
  } catch {
    return new Set()
  }
  const gone = new Set(rows.filter((r) => !["SUPPORTED", "VERIFIED", "ACTIVE"].includes(r.state)).map((r) => r.id))
  for (const id of ids) if (!rows.some((r) => r.id === id)) gone.add(id)
  return new Set(milestones.filter((m) => m.status === "passed" && m.relations?.some((r) => gone.has(r))).map((m) => m.id))
}
