// The listwise judge of what goes into a request unasked (the user's design of 2026-11-30). The reranker scores one fact at a
// time and cannot see that a newer fact replaced an older one, nor what a short message refers to. Retrieval only proposes
// (the best candidates over a low bar); a fast model sees the user's message in its setting and all candidates with their dates
// together and picks the ones that inform the answer, none that contradict each other, at most three. No answer in time: none.
//
// It answers with the facts' numbers and nothing else. Of its 300 tokens a third went to repeating ids and to a reason nobody
// read; spent on thinking instead, it agrees with a careful reading of the same decision more often (2026-12-22, 107 real
// decisions: 79 against 70), leaves out fewer of the facts that matter (21 against 28) and answers sooner.

const SYSTEM = `You decide which remembered facts about the user an AI assistant must be given now, for the user's latest message.
You get the setting (project, the panel tab in front, the user's previous message), the latest message, and candidate facts with their kind, scope, date and status.
The test for each fact is counterfactual: if the assistant does NOT get it, how likely is it to answer or act wrongly now: go against a rule the user set, try again something already shown to fail (an anti_pattern), use a setup or choice that was since replaced, or ask the user something they already said? Give a fact only when that is likely. "Related" or "nice to know" is not enough.
Also leave out: facts the message or the setting already says; an older fact when a newer one replaced it (keep the newer; dates matter); facts of another project than the one at hand; two facts that say the same.
At most 3. Giving none is often right.
Answer JSON only, the numbers of the facts to give: {"give": [2]} or {"give": []}`

const SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["give"],
  properties: { give: { type: "array", items: { type: "integer" }, maxItems: 3 } },
}

import { day } from "./view.mjs"

/** judge({query, context, candidates}) → {ids, ms} or throws; `ask` is llm.mjs createAsk with a fast model. */
export function createJudge(ask, { timeoutMs = 20_000 } = {}) {
  return async function judge({ query, context = {}, candidates, hold = null }) {
    const started = performance.now()
    const user = JSON.stringify({
      setting: {
        ...(context.project ? { project: context.project } : {}),
        ...(context.tab ? { panel_tab: context.tab } : {}),
        ...(context.previous ? { previous_message: String(context.previous).slice(0, 400) } : {}),
      },
      message: String(query).slice(0, 2500),
      candidates: candidates.map((row, i) => ({
        n: i + 1,
        text: row.fact.text,
        kind: row.fact.kind,
        scope: row.fact.scope ?? "global",
        date: day(row.fact.valid_from ?? row.fact.recorded_at),
        ...(row.fact.status !== "active" ? { status: row.fact.status } : {}),
        ...(row.fact.condition ? { condition: row.fact.condition } : {}),
        ...(row.fact.detail ? { anti_pattern: row.fact.detail } : {}),
        ...(row.fact.provenance === "user_ratified" ? { established: "the assistant concluded it, the user approved" } : {}),
      })),
    })
    let timer
    const answer = await Promise.race([
      ask({ purpose: "memory_push_judge", system: SYSTEM, user, schema: SCHEMA, maxTokens: 300, hold }),
      new Promise((_, reject) => (timer = setTimeout(() => reject(new Error("judge_deadline")), timeoutMs))),
    ]).finally(() => clearTimeout(timer))
    const given = new Set(Array.isArray(answer?.give) ? answer.give : [])
    const ids = candidates.filter((_, i) => given.has(i + 1)).map((row) => row.fact.id).slice(0, 3)
    return { ids, ms: Math.round(performance.now() - started) }
  }
}
