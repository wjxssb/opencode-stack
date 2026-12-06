// A guard for the scene loop's files (round 4, 2026-11-12): a tool call whose arguments name an open scene run's scene
// file, its output, or any loop's own state directory is refused before it runs, with the route to take instead.
//
// How strong this is, plainly: it reads the arguments of the call, nothing more. A shell can always write files as the
// same user (a variable, a script written elsewhere, a relative path after cd), and this guard does not see that. What
// makes such a write harmless is not this guard but the loop: its own copy in the state directory is the authority, the
// folder file is output only, and any change found there is recorded as an OUTSIDE_EDIT and never counted.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const TERMINAL = new Set(['DONE', 'BLOCKED', 'CANCELLED', 'FAILED'])
// tools that only read, and the scene tool itself (the one route that may change a run's scene)
const PASS = new Set(['read', 'glob', 'grep', 'list', 'webfetch', 'websearch', 'todoread', 'todowrite', 'scene_repair', 'model_inspect', 'model_see', 'model_lookup'])

export function stateRootOf(options = {}) {
  if (options.sceneStateRoot) return path.resolve(String(options.sceneStateRoot))
  const file = options.sceneLoopConfig || path.join(os.homedir(), '.config', 'opencode', 'scene-loop.json')
  try {
    const cfg = JSON.parse(fs.readFileSync(file, 'utf8'))
    return cfg.state_root ? path.resolve(String(cfg.state_root)) : null
  } catch {
    return null
  }
}

export function protectedPaths(stateRoot) {
  if (!stateRoot) return []
  const out = [{ path: stateRoot, why: "the scene loops' own files (their copies of each scene are the authority)", run: null }]
  let runs = []
  try { runs = fs.readdirSync(stateRoot) } catch { return out }
  for (const run of runs) {
    let st
    try { st = JSON.parse(fs.readFileSync(path.join(stateRoot, run, 'loop', 'run.json'), 'utf8')) } catch { continue }
    if (TERMINAL.has(st.status)) continue
    const sc = st.scene || {}
    for (const [p, why] of [[sc.input?.path, 'the scene the run was given or is building'], [sc.export, 'where the run writes its result'],
                            [st.spec?.given?.path, "the specification the run was given (it changes only through the scene tool's amend)"]]) {
      if (p) out.push({ path: path.resolve(p), why, run })
    }
  }
  return out
}

// A word of the call that is a wildcard path (2026-11-12, Test A: GLM was refused `cp …/mission-state/…` and then wrote
// '/…/mis*state/wf_4/…' in Python): it is refused when its leading components can match a protected path's.
function globRegex(part) {
  return new RegExp('^' + part.replace(/[.+^${}()|\\]/g, '\\$&').replace(/\*/g, '[^/]*').replace(/\?/g, '[^/]').replace(/\[!/g, '[^') + '$')
}

function wildcardReaches(word, target) {
  if (!/[*?[]/.test(word) || !word.startsWith('/')) return false
  const pat = word.split('/').filter(Boolean)
  const tgt = target.split('/').filter(Boolean)
  if (pat.length < Math.min(tgt.length, 2)) return false
  for (let i = 0; i < Math.min(pat.length, tgt.length); i++) {
    if (pat[i] === '**') return true
    try { if (!globRegex(pat[i]).test(tgt[i])) return false } catch { return false }
  }
  return true
}

export function sceneGuardRefusal(stateRoot, tool, input) {
  if (!stateRoot || !tool || PASS.has(tool)) return null
  let text
  try { text = JSON.stringify(input ?? {}) } catch { return null }
  const words = text.split(/[\s'"`;|&(),=<>]+/).filter((w) => /[*?[]/.test(w))
  const hit = protectedPaths(stateRoot).find((p) => text.includes(p.path) || words.some((w) => wildcardReaches(w, p.path)))
  if (!hit) return null
  return `refused: ${hit.path} is ${hit.why}${hit.run ? ` (open scene run ${hit.run})` : ''}. An open run's scene and the loop's own files change only through the scene tool ` +
    '(repair, amend, escalate, cancel). This guard reads tool arguments only; a shell can still write any file as the same user, and whatever is changed that way ' +
    'is recorded as an outside edit and never counted.'
}
