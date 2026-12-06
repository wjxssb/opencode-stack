import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { Effect, Schema } from 'effect'
import { controllerBridge } from './bridge.js'
import { withManagedPaths } from './native-lock.js'
import { assertControllerShape, normalizeControllerCommand, WHERE_FILES, SHELL_CONTRACT, FILE_CONTRACT, HANDOFF_CONTRACT, parseShell, shellTargets, nativePath, nativeTargets, checkTarget, journal, controllerCommand, correlateController, managedTarget, shellRefusal } from './policy.js'

class PolicyError extends Schema.TaggedError()('Tool.Error', { message: Schema.String, metadata: Schema.optional(Schema.Record(Schema.String,Schema.Unknown)) }) {}
// `~` follows the executor, not the policy-bound home: the shell expands its inherited
// HOME; Native file tools and shell workdir use Global.Path.home (FileAccess.resolvePath).
const nativeHome = () => process.env.OPENCODE_TEST_HOME ?? os.homedir()

export default {
  id: 'frank.files',
  effect: Effect.fn(function* (ctx) {
    const home = path.resolve(ctx.options.home ?? os.homedir())
    const root = path.join(home, 'opencode')
    const cwd = ctx.location.directory
    const syntax = parseShell(ctx.options.parser)
    const checked = new Map()
    const directory=path.dirname(fileURLToPath(import.meta.url))
    const cli=path.join(directory,'files.py')
    // This integration owns the workspace contract; imported Claude workflows
    // cannot prescribe different tools, roles or untracked output directories.
    yield* ctx.skill.transform(editor => editor.add({
      id: 'deep-research', name: 'deep-research',
      description: 'Research multiple sources and produce a cited synthesis using native tools, role permissions and managed work packages. Read-only readers return findings to their caller.',
      path: path.join(directory, 'deep-research.md'),
      content: fs.readFileSync(path.join(directory, 'deep-research.md'), 'utf8').replaceAll('__WORKFLOW_DIR__', directory),
    }))
    const bridge=(verb,data,identity={},signal,args=[])=>controllerBridge(cli,home,verb,data,identity,signal,args)
    // Every context/generate/compaction event asks for the session's package, and a status read replays the
    // whole Ledger (~1 s, ~145 MB on 2026-10-30). The Ledger is append-only, so its size and mtime identify the
    // answer: reread only after a commit.
    const ledger=path.join(root,'control','operations.jsonl')
    let statusCache
    const tasks=async signal=>{
      const stamp=(()=>{try{const s=fs.statSync(ledger);return s.size+':'+s.mtimeMs}catch{return 'missing'}})()
      if(statusCache?.stamp!==stamp)statusCache={stamp,tasks:(await bridge('status',{},{},signal)).tasks}
      return statusCache.tasks
    }
    // A session can hold several active packages: the one it was given, and any it took over with `continue`.
    // All of them are its own for shell writes; the most recently created or continued one is $OPENCODE_WORK.
    const held=async (session,signal)=>(await tasks(signal)).filter(p=>p.session===session&&p.state==='active')
      .sort((a,b)=>String(b.continued?.at??b.created).localeCompare(String(a.continued?.at??a.created)))
    const task=async (session,signal)=>(await held(session,signal))[0]
    // The host, not the model, creates a session's work package, the first time something needs it: a command
    // using $OPENCODE_WORK/$OPENCODE_SCRATCH, or a refused new home folder (whose refusal then names ready paths).
    const provision=async (session,slug,signal)=>{
      const existing=await task(session,signal)
      if(existing)return {work:existing.directory,created:false}
      try{
        const value=await bridge('new',{},{sessionID:session},signal,[slug,'--session',session])
        return {work:value.directory,created:true}
      }catch(error){
        // Another first command can commit its package after our status read.
        // Re-read the durable authority; never retry an uncertain creation.
        if(signal?.aborted)throw error
        statusCache=undefined
        const committed=await task(session,signal)
        if(committed)return {work:committed.directory,created:false}
        throw error
      }
    }
    // The controller CLI refuses another HOME and the internal bridge verbs when this binding is present.
    // No shell replacement: the native shell keeps host devices, setuid helpers (sudo, fusermount) and its
    // own process tracking. Managed-storage writes are refused before launch by the checks below.
    yield* ctx.shell.hook('create.before', invocation=>Effect.tryPromise({try:async signal=>{
      invocation.env.OPENCODE_FILES_BOUND_HOME=home
      const session=invocation.env.OPENCODE_SESSION_ID
      const current=session?await task(session,signal):undefined
      if(!current)return
      invocation.env.OPENCODE_WORK=current.directory
      invocation.env.OPENCODE_SCRATCH=path.join(current.directory,'tmp')
    },catch:error=>new PolicyError({message:'Workspace lookup failed before the shell started: '+error.message})}))
    const policy = () => {
      const file = path.join(home, '.config/opencode/files-policy.json')
      if (!fs.existsSync(file)) return { allow_paths: [] }
      const value = JSON.parse(fs.readFileSync(file, 'utf8'))
      if (!Array.isArray(value.allow_paths) || !value.allow_paths.every(p => typeof p === 'string' && path.isAbsolute(p)))
        throw new Error('files-policy.json allow_paths must be absolute paths')
      return value
    }
    yield* ctx.tool.transform(editor => {
      editor.update('shell', tool => {
        tool.description += '\n\n' + SHELL_CONTRACT
        const document = tool.input.type === 'object' ? { schema: tool.input } : Schema.toJsonSchemaDocument(tool.input)
        const properties = document.schema.properties
        if (properties?.command && properties?.background) {
          tool.input = { ...document.schema, ...(document.definitions ? { $defs: document.definitions } : {}),
            properties: { ...properties,
              background: { ...properties.background, description: 'Keeps the process running after this call; follow-up checks use a separate call. Use supervisor_wait only if advertised; otherwise end the response for completion notification. Running/PENDING is expected; do not probe or stop it for status.' } } }
        }
      })
      for (const name of ['write','edit','patch','apply_patch']) {
        editor.update(name, tool => {
          tool.description += '\nA write into a work package is registered by the workspace controller and returns its artifact ID; moves and deletes there use opencode-files. For long files, create a small valid skeleton and use bounded edits; do not repeat a payload truncated by the provider output limit.'
          const execute=tool.execute
          tool.execute=(input,context)=>Effect.gen(function* () {
            const targets=nativeTargets(name,input,cwd,nativeHome()).filter(p=>managedTarget(p,root))
            if(!targets.length)return yield* execute(input,context)
            if(['patch','apply_patch'].includes(name)&&/^(?:\*\*\* (?:Delete File|Move to)): /m.test(input.patchText??input.patch??input.input??''))
              return yield* Effect.fail(new PolicyError({message:'Use opencode-files move/archive/quarantine with stable ID and revision; raw managed patch moves/deletes are denied.'}))
            return yield* withManagedPaths(targets,Effect.gen(function* () {
            const operation_id='op_native_'+createHash('sha256').update(context.sessionID+':'+context.id).digest('hex').slice(0,32)
            const expected_hashes={}
            if(name==='write'&&typeof input.content==='string')for(const p of targets)expected_hashes[p]=createHash('sha256').update(input.content).digest('hex')
            const call=(verb,data)=>Effect.tryPromise({try:signal=>bridge(verb,data,context,signal),catch:e=>new PolicyError({message:e.message,metadata:e.metadata})})
            // A finish killed at its deadline may have committed. It is idempotent, so ask again before failing a write
            // that succeeded.
            const finish=data=>call('native-finish',data).pipe(Effect.retry({times:2,while:error=>/deadline exceeded/.test(error.message)}))
            const prepared=yield* call('native-prepare',{targets,expected_hashes,operation_id,correlation:{session_id:context.sessionID,tool_call_id:context.id,agent:context.agent}})
            if(prepared.status!=='PREPARED')return {content:[{type:'text',text:'Idempotent completed workspace operation; original leaf was not replayed.'}],metadata:{workspace:prepared}}
            const result=yield* execute(input,context).pipe(Effect.onExit(exit=>exit._tag==='Failure'
              ? finish({operation_id,succeeded:false}).pipe(Effect.catch(error=>Effect.sync(()=>console.error('[files] pending native operation',operation_id))))
              : Effect.void))
            const receipt=yield* finish({operation_id,succeeded:true})
            const artifacts=receipt.artifacts.map(r=>({artifact_id:r.artifact_id,path:r.canonical_path,sha256:r.content_hash,revision:r.revision}))
            return {...result,content:[...(typeof result.content==='string'?[{type:'text',text:result.content}]:(result.content??[])),{type:'text',text:'Workspace write committed and already registered. Reuse these IDs; do not register the same path again.\n'+JSON.stringify({operation_id,artifacts})}],metadata:{...result.metadata,workspace:{operation_id,transaction_id:receipt.transaction_id,ledger_sequence:receipt.ledger_sequence,artifact_ids:receipt.artifacts.map(r=>r.artifact_id)}}}
            }))
          })
        })
      }
      editor.update('subagent', tool => { tool.description += '\n\nThe writer supplies any classified task paths needed by the child. Read-only children keep their own permissions, use managed downloads, and return findings; the caller task directory never grants them write access.' })
      editor.update('webfetch', tool => { tool.description += '\n\nManaged download paths stay in host storage. No mkdir, new task directory or workspace write grant is required to acquire/read the returned capture.' })
    })
    // The policy text is byte-stable across sessions so the cached system prefix survives; only the package line
    // that follows it is per session (the session ID itself is in $OPENCODE_SESSION_ID, not in the prompt).
    const marker='Workspace: '
    const packageMarker='Work package: '
    const context = event => Effect.tryPromise({try:async signal => {
      // Context, generate and compaction can see the same frame. Replace our entries without growing the prompt.
      event.system=event.system.filter(item=>!item.text?.startsWith(marker)&&!item.text?.startsWith(packageMarker))
      // The README of this release, not a checkout that may be on another version.
      event.system.push({type:'text',text:marker+WHERE_FILES+' '+FILE_CONTRACT+' '+HANDOFF_CONTRACT+' Details: '+path.join(directory,'README.md')+'.'})
      const current = await task(event.sessionID,signal)
      event.system.push({type:'text',text:packageMarker+(current
        ? current.directory+' ($OPENCODE_WORK in shell; scratch '+path.join(current.directory,'tmp')+'). Use this exact directory; finish takes the same path.'+(fs.existsSync(path.join(current.directory,'HANDOFF.md'))?' Handoff: '+path.join(current.directory,'HANDOFF.md')+'.':'')
        : 'none yet; the first shell command using $OPENCODE_WORK or $OPENCODE_SCRATCH creates it.')})
    },catch:error=>new PolicyError({message:error.message})})
    yield* ctx.session.hook('context', context)
    yield* ctx.session.hook('compaction', context)
    yield* ctx.session.hook('generate', context)
    yield* ctx.tool.hook('execute.before', event => Effect.gen(function* () {
      yield* Effect.tryPromise({ try: async signal => {
        if(['shell','bash'].includes(event.tool) && typeof event.input?.command === 'string') {
          const bare=normalizeControllerCommand(event.input.command,syntax,home,cli)
          if(bare) event.input.command=bare
          assertControllerShape(event.input.command,syntax,home,cli)
        }
        const resolved = ['shell', 'bash'].includes(event.tool) && typeof event.input?.command === 'string'
          ? shellTargets(event.input.command, nativePath(cwd, event.input.workdir ?? cwd, nativeHome()), syntax, os.homedir(), root)
          : { targets: nativeTargets(event.tool, event.input, cwd, nativeHome()), coverage: 'native-paths' }
        if(['shell','bash'].includes(event.tool)&&controllerCommand(event.input.command,syntax,home,cli)) {
          event.input.command=correlateController(event.input.command,syntax,home,cli,event)
        }
        const rules = policy()
        checked.set(event.id, resolved)
        if (checked.size > 2048) checked.delete(checked.keys().next().value)
        const shell=['shell','bash'].includes(event.tool)
        // A command that names the session workspace gets it created before it runs.
        if (shell && !event.readOnly && /\$\{?OPENCODE_(?:WORK|SCRATCH)\b/.test(event.input.command)) await provision(event.sessionID,'session',signal)
        for (const target of resolved.targets) {
          if (!checkTarget(target, home, rules.allow_paths)) continue
          // Refused: create the session's package now so the refusal can name ready paths instead of a ritual.
          const slug=path.basename(target).toLowerCase().replace(/[^a-z0-9-]+/g,'-').replace(/^-+|-+$/g,'').slice(0,40)||'session'
          const ready=event.readOnly?{}:await provision(event.sessionID,/^[a-z0-9]/.test(slug)?slug:'session',signal).catch(()=>({}))
          throw new Error(checkTarget(target, home, rules.allow_paths, ready))
        }
        // Adding to any work package is free; what is already recorded there, the ledger's own stores and a new
        // undescribed entry in work/ are not (shellRefusal).
        const own=shell&&resolved.targets.some(target=>target.startsWith(path.join(root,'work')+path.sep))?(await held(event.sessionID,signal)).map(p=>p.directory):[]
        for (const target of shell?resolved.targets:[]) {
          const refusal=shellRefusal(target,resolved.alters.includes(target),root,own)
          if(refusal)throw new Error(refusal)
        }
        return resolved
      }, catch: error => new PolicyError({ message: String(error.message ?? error) }) })
    }))
    yield* ctx.tool.hook('execute.after', event => Effect.sync(() => {
      const resolved = checked.get(event.id)
      checked.delete(event.id)
      if (!resolved || (!resolved.targets.length && !['shell', 'bash'].includes(event.tool))) return
      try { journal(root, event, resolved.targets, resolved.coverage) }
      catch (error) { console.error('[files] journal unavailable:', error.code ?? 'write failed') }
    }))
  }),
}
