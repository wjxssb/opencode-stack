import { execFile } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

const nativeQueues = new Map()
const packages = new Map()

/** The work packages of a home. Every request of every open folder asks for them, and an answer reads the workspace's state in a child. The Ledger is
 * append-only, so its length identifies the answer: one read for all folders, repeated only after something was appended. */
export function workPackages(cli, home) {
  const size = ledgerSize(home), held = packages.get(home)
  if (held?.size === size) return held.tasks
  // No caller's signal: one cancelled request must not end the read the others wait for.
  const tasks = controllerBridge(cli, home, 'status').then(value => value.tasks)
  packages.set(home, { size, tasks })
  tasks.catch(() => { if (packages.get(home)?.tasks === tasks) packages.delete(home) })
  return tasks
}
export const forgetPackages = home => packages.delete(home)
const ledgerSize = home => { try { return fs.statSync(path.join(home, 'opencode', 'control', 'operations.jsonl')).size } catch { return 'missing' } }

/** A native verb changes no work package: what was known stands at the length it left the Ledger with, unless others appended too. */
const packagesStand = (home, ledger) => { const held = packages.get(home); if (held && held.size === ledger?.[0]) held.size = ledger[1] }

/** Native verbs of one home run one at a time here, so a call's deadline covers its own work, not its place in line:
 * eight parallel writes each waited on the controller's lock inside a 30 s limit and the last ones were killed while
 * the writes themselves had succeeded (2026-11-03). */
function inNativeOrder(home, signal, run) {
  const previous = nativeQueues.get(home) ?? Promise.resolve()
  const turn = previous.then(() => {
    if (signal?.aborted) throw Object.assign(new Error('cancelled before its turn'), { name: 'AbortError' })
    return run()
  })
  const settled = turn.then(() => {}, () => {})
  nativeQueues.set(home, settled)
  void settled.then(() => { if (nativeQueues.get(home) === settled) nativeQueues.delete(home) })
  return turn
}

// The ledger remains authoritative. The controller reads its state in a child,
// without blocking Native's event loop, SSH streams, or other sessions.
export function controllerBridge(cli, home, verb, data = {}, identity = {}, signal, args = []) {
  if (verb.startsWith('native-')) return inNativeOrder(home, signal, () => runController(cli, home, verb, data, identity, signal, args))
    .then(({ ledger, ...value }) => { packagesStand(home, ledger); return value })
  return runController(cli, home, verb, data, identity, signal, args)
}

function runController(cli, home, verb, data, identity, signal, args) {
  return new Promise((resolve, reject) => {
    const child = execFile('python3', ['-B', cli, '--home', home, verb, ...args], {
      encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, timeout: 30000, signal,
      // Bind the controller to the home this plugin was configured with, rather than inheriting whatever
      // binding the surrounding environment carries: the two agree in production, and an inherited one that
      // does not is refused against the home actually being served.
      env: { ...process.env, OPENCODE_WORKSPACE_AGENT: String(identity.agent ?? ''),
        OPENCODE_WORKSPACE_SESSION: String(identity.sessionID ?? ''),
        OPENCODE_WORKSPACE_CALL: String(identity.id ?? ''), OPENCODE_FILES_NATIVE_BRIDGE: '1',
        OPENCODE_FILES_BOUND_HOME: home },
    }, (error, stdout, stderr) => {
      if (error) {
        let refusal;try{refusal=JSON.parse(stderr)}catch{}
        const reason=refusal?.reason??stderr.trim()??''
        const code=/^(BYTES_DRIFT|ARTIFACT_BUSY|[A-Z][A-Z_]+):/.exec(reason)?.[1]??'FILES_CONTROLLER_FAILED'
        const beforeLeaf=verb==='native-prepare'&&refusal?.status==='REFUSED'
        const detail=reason||(error.name==='AbortError'?'cancelled':error.killed?'deadline exceeded':String(error.code??'process failed'))
        const failure=new Error(code+': '+verb+': '+detail+
          (beforeLeaf?'. This native edit was not started. Inspect the artifact and its operation history before retrying.':'. Outcome may be unknown; inspect the operation receipt before replaying a mutation.'))
        failure.code=code;failure.metadata={files_controller:{code,phase:verb,operation_id:data.operation_id??null,native_leaf_started:beforeLeaf?false:null,...(refusal?.details??{})}}
        return reject(failure)
      }
      try { resolve(JSON.parse(stdout)) }
      catch { reject(new Error('FILES_CONTROLLER_INVALID_RESPONSE: ' + verb + '. Inspect the operation receipt before retrying.')) }
    })
    // A failed spawn can close stdin before the payload is written; execFile reports it.
    child.stdin.on('error', () => {})
    child.stdin.end(JSON.stringify(data))
  })
}
