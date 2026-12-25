// What a session can do about a need: which tools it already has, which it can have by asking, which exist but cannot be
// used now and why, and whether nothing here does it. Pure functions over what the host reports; no state, no I/O.

/** A server's name as it appears in tool names (Core's tool/mcp.ts `namespace`). */
export const namespace = (server) => String(server).replace(/[^a-zA-Z0-9_-]/g, '_')

const STOP = new Set('a an and any are as at be by can do does for from has have how i in into is it its me my need of on or our so some that the their them then there this to up us use want we what which will with you your 的 了 和 在 是 我 把 给 要 一个 这个 那个 请 用 到 从 并 就 也 都 会 能 可以 需要 帮我'.split(' '))

/** Words of a text: Latin words without plural endings, and for Chinese each pair of neighbouring characters. */
export function words(text) {
  const out = new Set()
  for (const w of String(text ?? '').replace(/([a-z0-9])([A-Z])/g, '$1 $2').toLowerCase().match(/[a-z][a-z0-9]+|[一-鿿]+/g) ?? []) {
    if (STOP.has(w)) continue
    if (/^[一-鿿]/.test(w)) {
      if (w.length === 1) continue
      for (let i = 0; i + 1 < w.length; i++) if (!STOP.has(w.slice(i, i + 2))) out.add(w.slice(i, i + 2))
    } else out.add(w.length > 4 ? w.replace(/(ies)$/, 'y').replace(/(?<=[^s])s$/, '') : w)
  }
  return out
}

/**
 * Tools that can do anything, or make anything. Their descriptions are long and share words with every need, which says nothing: a session that
 * asked for "a small persistent tool that takes text and returns character count" was told that `shell` is that tool and to build no other
 * (2026-12-22). They are the answer only to a need that names them.
 */
export const GENERAL = new Set(['shell', 'execute', 'subagent', 'sudo', 'skill', 'panel', 'capabilities', 'self_change'])

/**
 * The entries that fit a need, best first. A word counts for as much as it tells apart: one that half the tools use
 * ("file") says little, one no tool uses says that this part of the need is not covered. `cover` is the share of the
 * need's weight an entry's name and description account for.
 */
export function rank(need, entries, limit = 8) {
  const asked = [...words(need)]
  // Asked for by its name, it is the answer, not one of eight that share its words.
  const exact = entries.find((e) => e.name === String(need).trim())
  if (exact) return { asked, matches: [{ ...exact, cover: 1, score: asked.length || 1, words: asked }] }
  entries = entries.filter((e) => !GENERAL.has(e.name) || asked.includes(e.name))
  if (!asked.length || !entries.length) return { asked, matches: [] }
  const docs = entries.map((e) => ({ e, name: words(e.name.replace(/[_-]/g, ' ')), text: words(`${e.name.replace(/[_-]/g, ' ')} ${e.description ?? ''}`) }))
  const weight = new Map(asked.map((w) => [w, Math.log(1 + docs.length / (docs.filter((d) => d.text.has(w)).length || 1))]))
  const total = [...weight.values()].reduce((a, b) => a + b, 0)
  const matches = docs.map(({ e, name, text }) => {
    const hit = asked.filter((w) => text.has(w))
    const sum = hit.reduce((n, w) => n + weight.get(w), 0)
    return { ...e, cover: sum / total, score: sum + hit.filter((w) => name.has(w)).reduce((n, w) => n + weight.get(w) / 2, 0), words: hit }
  }).filter((m) => m.score > 0).sort((a, b) => b.score - a.score || a.name.localeCompare(b.name)).slice(0, limit)
  return { asked, matches }
}

/** Below this share of the need's weight a match is a word in common, not a tool for the job. */
export const COVERED = 0.5

/** For a tool the request carries: there is nothing more to look up. */
export const DIRECT = 'in your tool list, with its schema: call it by this name'

/**
 * How one registered tool stands for the asking session. `view` is what Core says about the running request
 * (Tool.Context.catalog): the names it carries, the Code Mode tools `execute` can call, and those left out, each with
 * why. Without it (an older Core) a registered tool counts as offered. `held` names capabilities this kernel leaves out
 * until a session asks.
 */
export function standing(tool, view, held) {
  if (held) return { state: 'load_first', how: `call capability_inspect with id ${held}` }
  if (!view) return { state: 'available', how: tool.options?.codemode === false ? DIRECT : 'call it inside execute' }
  const denied = view.denied?.[tool.id]
  if (denied) return { state: 'restricted', why: denied }
  if (view.offered.includes(tool.id)) return { state: 'available', how: DIRECT }
  const reason = view.withheld?.[tool.id]
  if (view.codemode?.includes(tool.id)) {
    if (!view.offered.includes('execute')) return { state: 'restricted', why: 'it runs inside execute, which this agent does not have' }
    return { state: 'available', how: `call it inside execute: ${tool.options?.namespace ? `tools[${JSON.stringify(tool.options.namespace)}].` : 'tools.'}${tool.name}` }
  }
  if (reason && /until needed|by name|from the step after/i.test(reason)) return { state: 'load_first', how: `it is sent only when asked for (${reason})`.slice(0, 300) }
  return { state: 'restricted', why: reason || 'not offered to this agent in this request' }
}

/** How a server that gives no tools now stands, or undefined when it is connected. */
export function serverStanding(status) {
  switch (status?.status) {
    case 'connected': return undefined
    case 'pending': return { state: 'starting', why: 'it is starting; look again in a few seconds' }
    case 'needs_auth': return { state: 'restricted', why: `it needs a sign-in (the user does that from /mcps)${status.error ? `: ${status.error}` : ''}` }
    case 'disabled': return { state: 'restricted', why: 'the user turned it off' }
    default: return { state: 'not_connected', why: `it is configured but not running${status?.error ? `: ${status.error}` : ''}` }
  }
}

/**
 * covered: a fitting tool is there (as each match says). gap: nothing fits and nothing that could was out of sight.
 * unsure: nothing fits, but servers whose tools cannot be read now might.
 */
export function verdict(matches, servers) {
  if (matches.some((m) => m.cover >= COVERED)) return 'covered'
  return servers.some((s) => ['starting', 'not_connected', 'restricted'].includes(s.state)) ? 'unsure' : 'gap'
}
