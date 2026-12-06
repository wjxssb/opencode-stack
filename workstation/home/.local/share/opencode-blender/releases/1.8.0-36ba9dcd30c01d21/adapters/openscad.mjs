// Code-first CSG adapter. All writes are staged; only a compiled, measured model
// with a real PNG can replace current.scad. No Blender API is used here.
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { spawn } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'

export const descriptor = { schema: 1, id: 'openscad', version: '1', representation: 'csg', nativeLanguage: 'openscad',
  capabilities: { revision: true, checkpoint: true, operationRecovery: true, measurements: true, frames: true }, rollback: 'source_checkpoint',
  limitations: ['Code-first isolated documents; not an interactive GUI.', 'STL edge manifold/volume/bbox checks do not prove freedom from every geometric defect.'] }
const str = {type:'string'}, num = {type:'integer'}, any = {type:'object',additionalProperties:true}
const input = (properties, required=[]) => ({type:'object',properties,required,additionalProperties:false})
const tol={type:'number',minimum:0}
const predicates={type:'array',items:{oneOf:[
 input({kind:{const:'bbox'},dims:{type:'array',items:{type:'number'},minItems:3,maxItems:3},tol},['kind','dims']),
 input({kind:{const:'volume'},equals:{type:'number'},tol},['kind','equals'])
]}}
const visualVerdict=input({sha256:{type:'string',pattern:'^[a-f0-9]{64}$'},verdict:{type:'string',enum:['SUPPORTED','REFUTED']},reason:{type:'string',minLength:1}},['sha256','verdict','reason'])
const predicateHelp='Use predicates:[{kind:"bbox",dims:[x,y,z],tol?},{kind:"volume",equals:number,tol?}]. The selector key is kind, not predicate or type.'
function predicateProblem(value) {
 if(!Array.isArray(value))return 'Predicates must be an array. '+predicateHelp
 for(let i=0;i<value.length;i++) {
  const p=value[i],keys=p&&typeof p==='object'?Object.keys(p):[]
  const bbox=p?.kind==='bbox',volume=p?.kind==='volume'
  const validTol=p?.tol===undefined||Number.isFinite(p.tol)&&p.tol>=0
  const valid=bbox&&Array.isArray(p.dims)&&p.dims.length===3&&p.dims.every(Number.isFinite)&&keys.every(k=>['kind','dims','tol'].includes(k))
   ||volume&&Number.isFinite(p.equals)&&keys.every(k=>['kind','equals','tol'].includes(k))
  if(!valid||!validTol)return `predicates[${i}] is invalid. ${predicateHelp}`
 }
 return null
}

const def = (name, description, properties={}, required=[]) => ({name:'model_'+name,description,input:input(properties,required)})
export const tools = [
  def('inspect','Read the configured OpenSCAD CSG document, capabilities, revision and exact source digest. Start here.'),
  def('edit','Stage OpenSCAD source → compile STL → measure bbox/volume/manifold edges → real rendered PNG → pending verification. Give expected_scene_revision. Code is OpenSCAD, not Python. No blind retries. '+predicateHelp+' Then model_verify with the returned frame SHA and a visual verdict.',
    {code:str, intent:str, subgoal:str, expected_scene_revision:num, verify:predicates, reflection:any}, ['code','intent','expected_scene_revision']),
  def('see','Return the actual PNG of the current document revision. Inspect these pixels before giving a visual verdict.'),
  def('verify','Verify numerical predicates and explicitly observed pixels of the current revision. '+predicateHelp+' visual_verdict:{sha256,verdict:SUPPORTED|REFUTED,reason}. A mismatch remains pending; no automatic acceptance.',
    {predicates,visual_verdict:visualVerdict}),
  def('txn','status or revert the pending edit from its source checkpoint. Revert is a new revision; original source remains in history.',{op:{type:'string',enum:['status','revert']},expected_scene_revision:num},['op']),
  def('history','List document checkpoints and their source hashes.',{op:{type:'string',enum:['list']}}),
  def('audit','Return measured STL bbox, signed volume, edge manifold result and explicit coverage limits.'),
  def('job','Recover the persisted outcome of the original operation_id; never rerun unknown writes.',{op:{type:'string',enum:['status']},operation_id:str},['op','operation_id']),
  def('control','Read configured backend health and capability limits.',{op:{type:'string',enum:['health']}},['op']),
  def('lookup','Read OpenSCAD adapter help: bbox{dims:[x,y,z],tol?} and volume{equals,tol?} predicates.',{query:str}),
]
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const json = file => { try { return JSON.parse(fs.readFileSync(file,'utf8')) } catch(e) { if(e.code==='ENOENT') return null; throw e } }
const atomic = (file,data) => {const tmp=file+'.'+randomUUID()+'.tmp';fs.writeFileSync(tmp,JSON.stringify(data,null,2),{mode:0o600});fs.renameSync(tmp,file)}
const result = (state,data={},text=state,images=[]) => ({ok:!['REJECTED','ERROR','UNKNOWN'].includes(state),text,structured:{state,...data},images})
const reject = (code,message) => result('REJECTED',{error:{code,message}},`${code}: ${message}`)

function measure(stl) {
  const vertices = [...stl.matchAll(/vertex\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)/g)].map(m=>m.slice(1).map(Number))
  if(!vertices.length || vertices.length%3 || vertices.some(v=>v.some(x=>!Number.isFinite(x)))) throw Error('INVALID_STL')
  const min=[0,1,2].map(i=>Math.min(...vertices.map(v=>v[i]))), max=[0,1,2].map(i=>Math.max(...vertices.map(v=>v[i])))
  let volume=0; const edges=new Map()
  for(let i=0;i<vertices.length;i+=3) {
    const [a,b,c]=vertices.slice(i,i+3)
    volume+=(a[0]*(b[1]*c[2]-b[2]*c[1])+a[1]*(b[2]*c[0]-b[0]*c[2])+a[2]*(b[0]*c[1]-b[1]*c[0]))/6
    for(const [x,y] of [[a,b],[b,c],[c,a]]) { const k=[x.join(','),y.join(',')].sort().join('|');edges.set(k,(edges.get(k)||0)+1) }
  }
  return {bbox:{min,max,dims:max.map((x,i)=>x-min[i])},volume:Math.abs(volume),triangles:vertices.length/3,
    closed_edge_manifold:[...edges.values()].every(n=>n===2),units:'source_units',coverage:'bbox/volume/edge counts; self-intersections and assembly interference not tested'}
}
function checks(measurements,predicates) {
  return predicates.map(p=> {
    const tol=p.tol ?? 1e-5; let supported=false
    if(p.kind==='bbox' && Array.isArray(p.dims) && p.dims.length===3) supported=p.dims.every((v,i)=>Number.isFinite(v)&&Math.abs(v-measurements.bbox.dims[i])<=tol)
    else if(p.kind==='volume' && Number.isFinite(p.equals)) supported=Math.abs(p.equals-measurements.volume)<=tol
    else return {predicate:p,verdict:'UNRESOLVED'}
    return {predicate:p,verdict:supported?'SUPPORTED':'REFUTED'}
  })
}
export async function createAdapter(options={}) {
  return new OpenScadAdapter(options)
}
export class OpenScadAdapter {
  constructor(options) {this.options=options;this.sessions=new Map();this.root=options.ledgerRoot||path.join(os.homedir(),'.local/state/opencode-modeling/openscad');fs.mkdirSync(this.root,{recursive:true,mode:0o700})}
  folder(id) { if(!/^[A-Za-z0-9_.-]{1,120}$/.test(id)) throw Error('INVALID_SESSION');return path.join(this.root,id) }
  session(id) {
    if(this.sessions.has(id))return this.sessions.get(id)
    const dir=this.folder(id);fs.mkdirSync(dir,{recursive:true,mode:0o700})
    const saved=json(path.join(dir,'state.json'))
    const s=saved||{used:false,instance:randomUUID(),revision:0,history:[],operations:{},current:null,pending:null}
    this.sessions.set(id,s);return s
  }
  save(id,s) {atomic(path.join(this.folder(id),'state.json'),s)}
  persist(id) {const s=this.session(id),disk=json(path.join(this.folder(id),'state.json'));if(!disk||disk.revision===s.revision)this.save(id,s)}
  async contextValue(id) {const s=this.session(id);return {modeling:{backend:descriptor,revision:s.revision,pending:s.pending,operation_feedback:s.operationFeedback||null}}}
  async command(args,ctx) {
    const binary=this.options.openscad||'openscad'
    return new Promise((resolve,reject)=> {
      const child=spawn(binary,args,{env:{...process.env,...this.options.commandEnv},stdio:['ignore','pipe','pipe']});let stderr='',stdout=''
      child.stderr.on('data',d=>stderr=(stderr+d).slice(-6000));child.stdout.on('data',d=>stdout=(stdout+d).slice(-2000))
      const deadline=setTimeout(()=>child.kill('SIGKILL'),this.options.timeoutMs||60000)
      child.once('error',e=>{clearTimeout(deadline);reject(e)})
      child.once('close',(code,signal)=>{clearTimeout(deadline);code===0?resolve({stdout,stderr}):reject(Error(`OPENSCAD_${signal||code}: ${stderr}`))})
      ctx.progress?.({message:'OpenSCAD process started',pid:child.pid})
    })
  }
  frame(s) {if(!s.current)return result('RETURNED',{scene_revision:s.revision},'No model yet.')
    const bytes=fs.readFileSync(s.current.png);return result(s.pending?'VERIFYING':'RETURNED',{scene_revision:s.revision,observations:[{id:s.current.sha256,scene_revision:s.revision,png_sha256:s.current.sha256}],measurements:s.current.measurements},`Current revision ${s.revision}; measurements ${JSON.stringify(s.current.measurements)}; PNG sha256 ${s.current.sha256}. Inspect the attached pixels.`,[{data:bytes,mime:'image/png',name:'model.png'}])}
  async call(tool,a={},ctx={}) {
    const id=ctx.sessionID||'default',dir=this.folder(id);const s=this.session(id);s.used=true
    const lock=path.join(dir,'write.lock');let fd
    try {
      if(['model_edit','model_verify'].includes(tool)||tool==='model_txn'&&a.op==='revert') fd=fs.openSync(lock,'wx',0o600)
    } catch(e) {if(e.code==='EEXIST')return reject('RESOURCE_BUSY','Another document operation owns this resource.');throw e}
    try {
      const disk=json(path.join(dir,'state.json'));if(disk)Object.assign(s,disk)
      if(s.current && (hash(fs.readFileSync(s.current.source))!==s.current.source_digest || hash(fs.readFileSync(s.current.png))!==s.current.sha256)) return reject('SOURCE_CHANGED','Source or frame changed outside the adapter; retained evidence is stale.')
      if(tool==='model_inspect')return result('RETURNED',{backend:descriptor,header:{instance:s.instance,scene_revision:s.revision},source_digest:s.current?.source_digest||null,pending:s.pending,source:s.current?fs.readFileSync(s.current.source,'utf8'):''},'OpenSCAD document '+s.revision)
      if(tool==='model_control')return result('RETURNED',{backend:descriptor},'Configured backend: OpenSCAD; isolated code-first CSG.')
      if(tool==='model_lookup')return result('RETURNED',{backend:descriptor},predicateHelp+' Then model_verify visual_verdict:{sha256,verdict,reason}.')
      if(tool==='model_history')return result('RETURNED',{history:s.history},'Checkpoint history')
      if(tool==='model_job') {const op=s.operations[a.operation_id];return op?result(op.state,op,JSON.stringify(op)):result('UNKNOWN',{operation_id:a.operation_id},'Operation absent; do not replay.')}
      if(tool==='model_see')return this.frame(s)
      if(tool==='model_audit')return result('RETURNED',{measurements:s.current?.measurements||null,limitations:descriptor.limitations},JSON.stringify({revision:s.revision,measurements:s.current?.measurements||null,limitations:descriptor.limitations}))
      if(tool==='model_verify') {
        if(!s.current)return reject('NO_MODEL','Create a model first.')
        const selected=a.predicates||s.current.predicates||[];const problem=predicateProblem(selected);if(problem)return reject('INVALID_PREDICATE',problem)
        const verified=checks(s.current.measurements,selected),vv=a.visual_verdict||s.current.visual_verdict
        const visual=vv?.sha256===s.current.sha256 && ['SUPPORTED','REFUTED'].includes(vv?.verdict) && typeof vv.reason==='string' && vv.reason.trim()?vv.verdict:'UNRESOLVED'
        if(visual!=='UNRESOLVED')s.current.visual_verdict=vv
        const supported=verified.length>0&&verified.every(c=>c.verdict==='SUPPORTED')&&visual==='SUPPORTED'&&s.current.measurements.closed_edge_manifold
        const state=supported?'ACCEPTED':'VERIFYING';if(s.pending?.operation_id)s.operations[s.pending.operation_id]={...s.operations[s.pending.operation_id],state};s.pending=supported?null:s.pending;this.save(id,s)
        return result(state,{scene_revision:s.revision,verification:supported?'SUPPORTED':visual==='REFUTED'||verified.some(c=>c.verdict==='REFUTED')?'REFUTED':'UNRESOLVED',results:verified,visual},`Numerical checks: ${JSON.stringify(verified)}; visual: ${visual}; ${state}`)
      }
      if(tool==='model_txn') {
        if(a.op==='status')return result(s.pending?'VERIFYING':'RETURNED',{pending:s.pending},'Transaction status')
        if(a.op!=='revert'||a.expected_scene_revision!==s.revision)return reject('STALE_CONTEXT','Re-inspect and give the current revision for revert.')
        if(!s.pending)return reject('NO_PENDING_EDIT','No pending edit to revert.')
        s.current=s.pending.before;s.pending=null;s.revision++;this.save(id,s);return result('REVERTED',{scene_revision:s.revision},'Source checkpoint restored as a new revision.')
      }
      if(tool!=='model_edit')return reject('UNSUPPORTED_OPERATION',tool)
      if(a.expected_scene_revision!==s.revision)return reject('STALE_CONTEXT','Re-inspect before editing.')
      if(a.verify!==undefined){const problem=predicateProblem(a.verify);if(problem)return reject('INVALID_PREDICATE',problem)}
      if(typeof a.code!=='string'||!a.code.trim()||a.code.length>64000)return reject('INVALID_SOURCE','Give bounded OpenSCAD source.')
      if(s.current&&hash(fs.readFileSync(s.current.source))!==s.current.source_digest)return reject('SOURCE_CHANGED','The document changed outside this adapter; reconcile it before writing.')
      if(/\b(?:include|use)\s*<|\b(?:import|surface)\s*\(/.test(a.code))return reject('EXTERNAL_DEPENDENCY_UNSNAPSHOTTED','This adapter requires self-contained source; external geometry and includes cannot be checkpointed yet.')
      const op='op-'+randomUUID(),candidate=path.join(dir,op);fs.mkdirSync(candidate,{mode:0o700})
      const source=path.join(candidate,'model.scad'),stl=path.join(candidate,'model.stl'),png=path.join(candidate,'model.png');fs.writeFileSync(source,a.code,{mode:0o600})
      s.operations[op]={state:'RUNNING',operation_id:op};this.save(id,s)
      try {
        await this.command(['-o',stl,'--export-format','asciistl',source],ctx)
        const measurements=measure(fs.readFileSync(stl,'utf8'))
        await this.command(['-o',png,'--render','--autocenter','--viewall','--imgsize=640,480',source],ctx)
        const bytes=fs.readFileSync(png);if(bytes.length<100)throw Error('EMPTY_FRAME')
        const before=s.current;s.revision++;s.current={source,stl,png,sha256:hash(bytes),source_digest:hash(a.code),measurements,predicates:a.verify||[]}
        s.history.push({revision:s.revision,source,source_digest:s.current.source_digest,operation_id:op})
        s.pending={operation_id:op,before};s.operations[op]={state:'VERIFYING',operation_id:op,scene_revision:s.revision};this.save(id,s)
        const frame=this.frame(s);return {...frame,structured:{...frame.structured,operation_id:op,verification:'UNRESOLVED',step:s.revision}}
      } catch(e) {s.operations[op]={state:'REJECTED',operation_id:op,error:{code:'CANDIDATE_FAILED',message:String(e.message)}};this.save(id,s);return reject('CANDIDATE_FAILED',String(e.message))}
    } finally {if(fd!==undefined){fs.closeSync(fd);fs.unlinkSync(lock)}}
  }
}
