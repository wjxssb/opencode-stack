import fs from 'node:fs'
import path from 'node:path'
import net from 'node:net'
import { spawn, execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { createInterface } from 'node:readline'
import { randomUUID } from 'node:crypto'
import { error, writePrivate, prepareRequest, removePrepared, toolCall, reportedUsage } from './protocol.mjs'

const exec = promisify(execFile)
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const currentUID = process.getuid()
export const abortReason = signal => signal.reason?.statusCode ? signal.reason : error(499, 'client closed request')
const proc = pid => {
  const s = fs.readFileSync(`/proc/${pid}/stat`, 'utf8').split(') ').slice(1).join(') ').split(' ')
  return { pid, startTicks: s[19], cgroup: fs.readFileSync(`/proc/${pid}/cgroup`, 'utf8').trim().split('::')[1], uid: fs.statSync(`/proc/${pid}`).uid }
}
function privateDirectory(dir) {
  const s = fs.lstatSync(dir)
  if (!s.isDirectory() || s.uid !== currentUID || (s.mode & 0o777) !== 0o700 || fs.realpathSync(dir) !== path.resolve(dir)) throw error(500, 'private owned real directory required', 'custody_error')
}
function recursivePIDs(dir) {
  let children
  try { children = fs.readdirSync(dir, { withFileTypes: true }) } catch (e) { if (e.code === 'ENOENT') return []; throw e }
  return fs.readFileSync(path.join(dir, 'cgroup.procs'), 'utf8').trim().split(/\s+/).filter(Boolean).map(Number).concat(children.filter(e => e.isDirectory()).flatMap(e => recursivePIDs(path.join(dir, e.name))))
}
const managerEnv = () => ({ HOME: process.env.HOME, PATH: '/usr/bin:/bin', XDG_RUNTIME_DIR: `/run/user/${currentUID}`, DBUS_SESSION_BUS_ADDRESS: `unix:path=/run/user/${currentUID}/bus` })
async function unitProperties(unit) {
  const { stdout } = await exec('/usr/bin/systemctl', ['--user', 'show', unit, '-p', 'MainPID', '-p', 'ControlGroup', '-p', 'InvocationID', '-p', 'ActiveState', '-p', 'LoadState'], { env: managerEnv(), timeout: 5000, maxBuffer: 65536 })
  return Object.fromEntries(stdout.trim().split('\n').map(line => line.split(/=(.*)/s).slice(0,2)))
}

export function makeAdmission(max = 2, capacity = 200) {
  let active = 0, blocked = false; const queue = []
  function pump() { while (active < max && queue.length) { const item = queue.shift(); if (item.signal.aborted) item.abort(); else item.grant() } }
  return {
    stats: () => ({ inflight: active, queued: queue.length }),
    failClosed() { blocked = true; for (const item of queue.splice(0)) item.fail() },
    resume() { blocked = false },
    acquire(signal) {
      if (blocked) return Promise.reject(error(503, 'request cleanup is unproven', 'custody_error'))
      if (signal.aborted) return Promise.reject(abortReason(signal))
      if (active >= max && queue.length >= capacity) return Promise.reject(error(429, 'gateway queue full'))
      return new Promise((resolve, reject) => {
        const item = {
          signal,
          fail() { signal.removeEventListener('abort', item.abort); reject(error(503, 'request cleanup is unproven', 'custody_error')) },
          abort() { const i = queue.indexOf(item); if (i >= 0) queue.splice(i, 1); signal.removeEventListener('abort', item.abort); reject(abortReason(signal)) },
          grant() { signal.removeEventListener('abort', item.abort); active++; let released = false; resolve(() => { if (!released) { released = true; active--; pump() } }) },
        }
        signal.addEventListener('abort', item.abort, { once: true })
        if (active < max) item.grant(); else queue.push(item)
      })
    },
  }
}

// Invoked only inside the one request's systemd control group, with env -i.
export async function cliMain(root) {
  privateDirectory(root)
  const config = JSON.parse(fs.readFileSync(path.join(root, 'control/launch.json'), 'utf8'))
  const identity = proc(process.pid), cg = fs.statSync('/sys/fs/cgroup' + identity.cgroup)
  const expectedCG = '/' + config.unit
  const properties = await unitProperties(config.unit)
  if (!identity.cgroup.endsWith(expectedCG) || properties.ControlGroup !== identity.cgroup || Number(properties.MainPID) !== process.pid || !/^[a-f0-9]{32}$/.test(properties.InvocationID) || identity.uid !== currentUID) throw new Error('REQUEST_UNIT_IDENTITY_REQUIRED')
  writePrivate(path.join(root, 'control/owner.json'), { ...identity, unit: config.unit, invocationID: properties.InvocationID, cgroupDevice: cg.dev, cgroupInode: cg.ino, bootID: fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim() })
  if (config.promptFile !== null && config.promptFile !== path.join(root, 'control/prompt.txt')) throw new Error('EXACT_REQUEST_PROMPT_REQUIRED')
  const child = spawn(config.binary, config.args, { cwd: config.cwd, env: config.env, stdio: ['pipe', 'inherit', 'inherit'] })
  if (child.pid) writePrivate(path.join(root, 'control/cli-owner.json'), proc(child.pid))
  child.stdin.on('error', () => {})
  if (config.promptFile !== null) {
    child.stdin.end(JSON.stringify({ event: 'user', message: { content: fs.readFileSync(config.promptFile, 'utf8') } }) + '\n')
  }
  else child.stdin.end()
  const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('close', (code, signal) => resolve(code ?? (signal ? 1 : 0))) })
  process.exitCode = code
}

// One MCP stdio process per request. It has no Native client, command dispatcher,
// filesystem tool or tool result synthesizer. The pending call never receives a result.
export async function mcpMain(control) {
  privateDirectory(control)
  const config = JSON.parse(fs.readFileSync(path.join(control, 'request.json'), 'utf8'))
  writePrivate(path.join(control, `mcp-owner-${process.pid}.json`), proc(process.pid))
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity })
  for await (const line of lines) {
    if (Buffer.byteLength(line) > 1024 * 1024) throw new Error('BOUNDED_MCP_MESSAGE_REQUIRED')
    let message; try { message = JSON.parse(line) } catch { continue }
    if (!Object.hasOwn(message, 'id')) continue
    let result, failure
    if (message.method === 'initialize') result = { protocolVersion: message.params?.protocolVersion ?? '2024-11-05', capabilities: { tools: {} }, serverInfo: { name: 'native-request-handoff', version: '1' } }
    else if (message.method === 'tools/list') result = { tools: config.tools }
    else if (message.method === 'ping') result = {}
    else if (message.method === 'resources/list') result = { resources: [] }
    else if (message.method === 'prompts/list') result = { prompts: [] }
    else if (message.method === 'tools/call') {
      const params = message.params ?? {}
      if (!config.tools.some(t => t.name === params.name) || Object.keys(params).some(k => !['name', 'arguments', '_meta'].includes(k)) || params.arguments === null || typeof (params.arguments ?? {}) !== 'object' || Array.isArray(params.arguments)) failure = { code: -32602, message: 'UNEXPOSED_NATIVE_FUNCTION_OR_ARGUMENTS' }
      else {
        const socket = net.createConnection(config.endpoint)
        socket.once('connect', () => socket.write(JSON.stringify({ secret: config.secret, name: params.name, arguments: params.arguments ?? {}, rpcID: message.id }) + '\n'))
        // No fake Native response is sent back to AGY. The gateway drains this unit.
        await new Promise((resolve, reject) => { socket.once('error', reject); socket.once('close', resolve) })
        return
      }
    } else failure = { code: -32601, message: 'METHOD_NOT_FOUND' }
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, ...(failure ? { error: failure } : { result }) }) + '\n')
  }
}

// The service launcher is intentionally independent of AGY protocol parsing. A result
// is never returned until MainPID is gone AND the captured recursive cgroup is empty.
async function launch(prepared, config, onLine, signal, intercepted) {
  const unit = `agy-native-request-${randomUUID().replaceAll('-', '')}.service`
  const { prompt, quarantine: _quarantine, ...entry } = config
  writePrivate(path.join(prepared.control, 'launch.json'), { ...entry, promptFile: prompt === null ? null : path.join(prepared.control, 'prompt.txt'), cwd: prepared.cwd, env: prepared.env, unit, bootID: fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim() })
  const properties = [
    'MemoryAccounting=yes', `MemoryMax=${config.memoryMiB * 1024 ** 2}`, `MemoryHigh=${Math.floor(config.memoryMiB * 7 / 8) * 1024 ** 2}`,
    'MemorySwapMax=134217728', 'TasksMax=128', 'KillMode=control-group', 'OOMPolicy=kill', `RuntimeMaxSec=${Math.ceil(config.timeoutMs / 1000) + 15}`,
    'TimeoutStopSec=5', 'NoNewPrivileges=yes', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6', 'UMask=0077',
  ]
  const argv = ['--user', '--quiet', '--wait', '--pipe', '--collect', `--unit=${unit}`, `--working-directory=${prepared.cwd}`, ...properties.map(p => '--property=' + p), '--', '/usr/bin/env', '-i', ...Object.entries(prepared.env).map(([k,v]) => `${k}=${v}`), config.node, config.source, '--cli', prepared.root]
  // cliMain obtains InvocationID from manager properties; no inherited host env or shell.
  const child = spawn('/usr/bin/systemd-run', argv, { env: managerEnv(), stdio: ['ignore', 'pipe', 'pipe'] })
  let bytes = 0, closed = false, code, launcherError, owner
  const exit = new Promise(resolve => { child.once('error', e => { launcherError = e; closed = true; resolve() }); child.once('close', c => { code = c; closed = true; resolve() }) })
  let protocolError
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity })
  child.stdout.on('data', data => { bytes += data.length; if (bytes > 8 * 1024 ** 2) { child.stdout.pause(); protocolError = error(502, 'AGY output budget exceeded', 'gateway_error') } })
  lines.on('line', line => {
    if (protocolError) return
    try { onLine(config.rawOutput ? line : JSON.parse(line)) } catch (e) { if (e.statusCode) protocolError = e }
  })
  child.stderr.on('data', data => { bytes += data.length; if (bytes > 8 * 1024 ** 2) protocolError = error(502, 'AGY output budget exceeded', 'gateway_error') })
  const deadline = Date.now() + config.timeoutMs
  let failure, captured = false, props, proven = false
  try {
    while (!closed) {
      if (!owner && fs.existsSync(path.join(prepared.control, 'owner.json'))) owner = JSON.parse(fs.readFileSync(path.join(prepared.control, 'owner.json'), 'utf8'))
      if (signal.aborted) { failure = abortReason(signal); break }
      if (protocolError) { failure = protocolError; break }
      if (intercepted()) { captured = true; break }
      if (Date.now() >= deadline) { failure = error(504, 'AGY request deadline exceeded', 'timeout_error'); break }
      await sleep(20)
    }
    captured ||= intercepted()
    if (launcherError) failure = error(502, 'request service launcher failed', 'custody_error')
    if (owner) {
      props = await unitProperties(unit)
      if (props.MainPID !== '0' && (props.InvocationID !== owner.invocationID || props.ControlGroup !== owner.cgroup || Number(props.MainPID) !== owner.pid)) throw error(502, 'request service owner mismatch', 'custody_error')
      if (props.MainPID !== '0') {
        const actual = proc(owner.pid), cg = fs.statSync('/sys/fs/cgroup' + owner.cgroup)
        if (actual.startTicks !== owner.startTicks || actual.uid !== currentUID || actual.cgroup !== owner.cgroup || cg.dev !== owner.cgroupDevice || cg.ino !== owner.cgroupInode || owner.bootID !== fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim()) throw error(502, 'request process identity mismatch', 'custody_error')
      }
    }
    if (!closed) {
      // Unknown dispatch is NOT replayed. Stop only this random exact unit, verifying
      // its PID/IID/cgroup against the entry's private owner record whenever available.
      const observed = props ?? await unitProperties(unit)
      if (observed.MainPID !== '0' && !owner) throw error(502, 'request service ownership not captured', 'custody_error')
      await exec('/usr/bin/systemctl', ['--user', 'stop', unit], { env: managerEnv(), timeout: 12000, maxBuffer: 65536 })
    }
    await Promise.race([exit, sleep(12000)])
    if (!closed) throw error(502, 'request launcher did not drain', 'custody_error')
    const after = await unitProperties(unit)
    const cg = owner?.cgroup ?? props?.ControlGroup
    const pids = cg ? recursivePIDs('/sys/fs/cgroup' + cg) : []
    const known = fs.readdirSync(prepared.control).filter(n => /^(?:owner|cli-owner|mcp-owner-\d+)\.json$/.test(n)).map(n => JSON.parse(fs.readFileSync(path.join(prepared.control, n), 'utf8')))
    const alive = known.filter(p => { try { return proc(p.pid).startTicks === p.startTicks } catch (e) { if (e.code === 'ENOENT' || e.code === 'ESRCH') return false; throw e } })
    if (after.MainPID !== '0' || pids.length || alive.length || !owner) throw error(502, 'request tree drain unproven', 'custody_error')
    writePrivate(path.join(prepared.control, 'drain.json'), { unit, owner: owner ?? null, after, recursivePIDs: pids, knownPIDTicks: known, allKnownGone: alive.length === 0, physicalDrain: true, reason: captured ? 'NATIVE_TOOL_HANDOFF' : failure ? failure.type : 'COMPLETED', launcherExitCode: code, modelRemoteCancellation: 'NOT_PROVEN' })
    proven = true
    if (failure) throw failure
    if (!captured && code !== 0) throw error(502, 'AGY request service failed', 'gateway_error')
  } catch (failure) {
    if (!proven) failure.custodyUnknown = true
    throw failure
  } finally {
    lines.close()
    if (!proven) config.quarantine({ unit, prepared, owner: owner ?? null, cgroup: owner?.cgroup ?? props?.ControlGroup ?? null, bootID: fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim() })
  }
}

export function createRuntime(options) {
  const { state, binary, token, source, node = process.execPath, memoryMiB = 1024, timeoutMs = 600000 } = options
  if (memoryMiB < 128 || !Number.isInteger(memoryMiB) || timeoutMs < 100 || timeoutMs > 600000) throw new Error('BOUNDED_RUNTIME_REQUIRED')
  fs.mkdirSync(state, { recursive: true, mode: 0o700 }); privateDirectory(state)
  const requests = path.join(state, 'requests'); fs.mkdirSync(requests, { mode: 0o700, recursive: true }); privateDirectory(requests)
  const receipts = path.join(state, 'receipts'); fs.mkdirSync(receipts, { mode: 0o700, recursive: true }); privateDirectory(receipts)
  const quarantined = new Map()
  const quarantine = record => { quarantined.set(record.unit, record) }
  // A gateway restart must not forget already-dispatched request budgets. This is
  // custody recovery only; no CLI is resumed and no previous completion is replayed.
  for (const item of fs.readdirSync(requests, { withFileTypes: true })) {
    if (!/^[0-9a-f]{32}$/.test(item.name) || !item.isDirectory()) throw new Error('UNEXPECTED_REQUEST_JOURNAL')
    const root = path.join(requests, item.name), control = path.join(root, 'control'), launchFile = path.join(control, 'launch.json')
    privateDirectory(root); if (!fs.existsSync(launchFile)) continue
    privateDirectory(control)
    if (fs.lstatSync(launchFile).isSymbolicLink() || fs.statSync(launchFile).size > 65536) throw new Error('INVALID_REQUEST_JOURNAL')
    const pending = JSON.parse(fs.readFileSync(launchFile, 'utf8'))
    if (!/^agy-native-request-[a-f0-9]{32}\.service$/.test(pending.unit)) throw new Error('INVALID_REQUEST_UNIT_JOURNAL')
    const ownerFile = path.join(control, 'owner.json'), owner = fs.existsSync(ownerFile) ? JSON.parse(fs.readFileSync(ownerFile, 'utf8')) : null
    quarantine({ unit: pending.unit, prepared: { root, control }, owner, cgroup: owner?.cgroup ?? null, bootID: pending.bootID })
  }
  async function health() {
    for (const [unit, record] of quarantined) {
      try {
        const bootID = fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim()
        if (!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(record.bootID ?? '')) continue
        const priorBoot = record.bootID !== bootID
        const after = await unitProperties(unit)
        if (after.MainPID !== '0' || after.ControlGroup || after.LoadState !== 'not-found') continue
        // Outside the finished service, scan only the user's cgroup subtree for this
        // exact random unit name. This recovers a budget slot even if early owner capture
        // failed; it does NOT retroactively qualify its earlier result or erase evidence.
        const matches = []
        function scan(dir) {
          let entries; try { entries = fs.readdirSync(dir, { withFileTypes: true }) } catch (e) { if (e.code === 'ENOENT') return; throw e }
          for (const entry of entries) if (entry.isDirectory()) { const p = path.join(dir, entry.name); if (entry.name === unit) matches.push(p); else scan(p) }
        }
        scan(`/sys/fs/cgroup/user.slice/user-${currentUID}.slice`)
        if (matches.length || (record.cgroup && fs.existsSync('/sys/fs/cgroup' + record.cgroup))) continue
        const known = fs.readdirSync(record.prepared.control).filter(n => /^(?:owner|cli-owner|mcp-owner-\d+)\.json$/.test(n)).map(n => JSON.parse(fs.readFileSync(path.join(record.prepared.control, n), 'utf8')))
        // PID/startTicks identify an actor only within one boot. A different valid
        // boot UUID proves those old actors cannot survive; a reused PID is not theirs.
        if (!priorBoot && known.some(p => { try { return proc(p.pid).startTicks === p.startTicks } catch (e) { if (e.code === 'ENOENT' || e.code === 'ESRCH') return false; throw e } })) continue
        const proof = { unit, after, exactMatchingCgroups: matches, knownPIDTicks: known, originalBootID: record.bootID, observedBootID: bootID, priorEpochEnded: priorBoot, knownPIDComparison: priorBoot ? 'NOT_APPLICABLE_DIFFERENT_BOOT' : 'ALL_SAME_BOOT_TUPLES_GONE', budgetSlotRecovered: true, priorResultQualified: false, originalOwnerCaptured: record.owner !== null, retainedRequestRoot: record.prepared.root }
        const recovery = path.join(receipts, path.basename(record.prepared.root) + '-quarantine-recovery-' + bootID + '.json')
        // Retained journals can be revisited after a gateway restart. Keep the
        // original proof immutable and accept only the same exact recovery evidence.
        if (fs.existsSync(recovery)) { if (fs.readFileSync(recovery, 'utf8') !== JSON.stringify(proof) + '\n') continue }
        else writePrivate(recovery, proof)
        quarantined.delete(unit)
      } catch { /* Unknown remains unready; never signal an uncertain process. */ }
    }
    return { ready: quarantined.size === 0, quarantined: quarantined.size }
  }
  function finish(prepared) {
    const receipt = path.join(prepared.control, 'drain.json')
    if (fs.existsSync(receipt)) { writePrivate(path.join(receipts, path.basename(prepared.root) + '.json'), fs.readFileSync(receipt)); removePrepared(prepared) }
  }
  return {
    health,
    async catalog(signal) {
      if (!(await health()).ready) throw error(503, 'request cleanup is unproven', 'custody_error')
      const root = path.join(requests, randomUUID().replaceAll('-', ''))
      const prepared = prepareRequest(root, { media: [], messages: [], tools: [], choice: 'none' }, { source, node, token, endpoint: '', secret: '' })
      let text = ''
      try {
        await launch(prepared, { binary, args: ['models'], node, source, memoryMiB: 128, timeoutMs: 60000, prompt: null, rawOutput: true, quarantine }, line => { text += line + '\n' }, signal, () => false)
        return text
      } finally { finish(prepared) }
    },
    async run(request, signal, onText) {
      if (!(await health()).ready) throw error(503, 'request cleanup is unproven', 'custody_error')
      const id = randomUUID().replaceAll('-', ''), root = path.join(requests, id), endpoint = `/run/user/${currentUID}/an-${id}.sock`, secret = randomUUID()
      let captured, result, text = '', lastStep, started = false, finished = false, captureError
      const sockets = new Set()
      const server = net.createServer(socket => {
        sockets.add(socket); socket.on('close', () => sockets.delete(socket)); socket.on('error', () => {})
        let buffer = ''
        socket.on('data', data => {
          buffer += data
          if (Buffer.byteLength(buffer) > 1024 * 1024) { captureError = error(502, 'Native handoff budget exceeded', 'gateway_error'); socket.destroy(); return }
          if (!buffer.includes('\n')) return
          socket.pause()
          try {
            const message = JSON.parse(buffer.slice(0, buffer.indexOf('\n')))
            if (message.secret !== secret || captured) throw new Error('INVALID_HANDOFF_AUTHORITY')
            captured = toolCall(message.name, message.arguments, request.tools)
            writePrivate(path.join(root, 'control/handoff.json'), { rpcID: message.rpcID, call: captured, nativeExecution: false })
          } catch { captureError = error(502, 'invalid Native handoff', 'gateway_error'); socket.destroy() }
        })
      })
      const prepared = prepareRequest(root, request, { source, node, token, endpoint, secret })
      await new Promise((resolve, reject) => { server.once('error', reject); server.listen(endpoint, resolve) }); fs.chmodSync(endpoint, 0o600)
      try {
        const args = ['--model', request.model, ...(request.effort ? ['--effort', request.effort] : []), '--disable-slash-commands', '--input-format', 'stream-json', '--output-format', 'stream-json', '-p=']
        await launch(prepared, { binary, args, node, source, memoryMiB, timeoutMs, prompt: prepared.prompt, quarantine }, event => {
          if (event.event === 'result') { result = event.result; finished = true }
          const step = event.step_update
          if (event.event !== 'step_update' || step?.step_type !== 'agent_response' || typeof step.text_delta !== 'string') return
          const delta = started && step.step_index !== lastStep && !text.endsWith('\n') ? '\n\n' + step.text_delta : step.text_delta
          started = true; lastStep = step.step_index; text += delta; onText(delta)
        }, signal, () => Boolean(captured || captureError))
        if (captureError) throw captureError
        if (captured) return { text, tool_calls: [captured], root, drain: true }
        if (!finished || result?.status !== 'SUCCESS') throw error(502, 'AGY did not complete successfully', 'gateway_error')
        if (!text && typeof result.response === 'string') { text = result.response; onText(text) }
        if (!text) throw error(502, 'AGY returned no answer or Native tool call', 'gateway_error')
        return { text, usage: reportedUsage(result.usage), root, drain: true }
      } finally {
        for (const socket of sockets) socket.destroy()
        await new Promise(resolve => server.close(resolve))
        // Request transcripts/images contain user data. Remove only this fresh UUID root
        // after a proven drain. Failed/unproven custody is retained, never silently erased.
        finish(prepared)
      }
    },
  }
}
