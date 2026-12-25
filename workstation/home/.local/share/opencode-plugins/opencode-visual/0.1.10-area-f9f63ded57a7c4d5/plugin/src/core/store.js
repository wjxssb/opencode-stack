import { mkdir, readFile, writeFile, rename, readdir, stat, unlink, link, open, realpath } from 'node:fs/promises';
import path from 'node:path';
import { processIdentity } from './jobs.js';
import { createHash, randomUUID } from 'node:crypto';
import { homedir } from 'node:os';
import { VisualError, requireID, assertOwner, SCHEMA } from './contracts.js';

const hash = data => createHash('sha256').update(data).digest('hex');
const DAY = 86400000;
/** Whose each timeline and job is, by its file. That never changes, so what belongs to other sessions is read once and
 * not again at every request (274 files, 6.7 MB, a quarter of a second of every step of every session, 2026-12-22). */
const ownerOf = new Map();
export class Store {
  constructor(root = path.join(homedir(), '.local/share/opencode-visual/store'), options = {}) {
    this.root = path.resolve(root);
    this.maxBytes = options.maxBytes ?? 2 * 1024 * 1024 * 1024;
    this.maxSessionBytes=options.maxSessionBytes??256*1024*1024;
    this.maxJobBytes=options.maxJobBytes??64*1024*1024;
    this.owner=options.owner;this.pendingArtifacts=new Map();this.jobBytes=0;
    for(const value of [this.maxSessionBytes,this.maxJobBytes])if(!Number.isSafeInteger(value)||value<1)throw new VisualError('INVALID_BUDGET','Invalid session/job budget');
    this.retentionMs = options.retentionMs ?? 14 * DAY;
    if (!Number.isSafeInteger(this.maxBytes) || this.maxBytes < 1 || !Number.isFinite(this.retentionMs) || this.retentionMs < 1) throw new VisualError('INVALID_BUDGET', 'Invalid storage budget');
  }
  async init() {
    await mkdir(this.root, {recursive:true, mode:0o700});
    this.root = await realpath(this.root);
    for (const dir of ['cas','timelines','jobs','expired','bindings','claims']) await mkdir(path.join(this.root,dir), {recursive:true,mode:0o700});
    return this;
  }
  async atomic(file, value) {
    const temp = `${file}.${randomUUID()}.tmp`;
    try {
      const fd = await open(temp,'wx',0o600);
      try { await fd.writeFile(JSON.stringify(value)); await fd.sync(); } finally { await fd.close(); }
      await rename(temp,file);
    } finally { await unlink(temp).catch(()=>{}); }
  }
  async lock(fn) {
    const p = path.join(this.root, '.write-lock');
    // No stale lock theft: a crashed writer is a recoverable, inspectable condition.
    let fd;
    for (let n=0;n<200;n++) {
      try {
        if(await stat(path.join(this.root,'.repair-lock')).then(()=>true,()=>false)){await new Promise(r=>setTimeout(r,10));continue;}
        fd=await open(p,'wx',0o600);
        if(await stat(path.join(this.root,'.repair-lock')).then(()=>true,()=>false)){await fd.close();await unlink(p);fd=null;continue;}
        break;
      }
      catch(e) { if(e.code!=='EEXIST')throw e; await new Promise(r=>setTimeout(r,10)); }
    }
    if(!fd)throw new VisualError('STORE_BUSY','Store writer lock is busy; inspect its PID before manual recovery','recoverable');
    await fd.writeFile(JSON.stringify({...await processIdentity(),nonce:randomUUID(),at:new Date().toISOString()}));
    try {return await fn();} finally {await fd.close();await unlink(p);}
  }
  async lockHealth(){
    const file=path.join(this.root,'.write-lock');let value,info;
    try{info=await stat(file);value=JSON.parse(await readFile(file,'utf8'));}catch(e){return {status:e.code==='ENOENT'?'FREE':'UNKNOWN'};}
    if(!value.boot_id||!value.start_ticks||!Number.isInteger(value.pid))return {status:'UNKNOWN',inode:info.ino};
    const current=await processIdentity(value.pid),boot=(await readFile('/proc/sys/kernel/random/boot_id','utf8')).trim();
    const alive=current?.start_ticks===value.start_ticks&&current?.boot_id===value.boot_id;
    let status=alive?'LIVE':'DEAD';
    if(!current&&boot===value.boot_id){try{process.kill(value.pid,0);status='UNKNOWN';}catch(e){if(e.code!=='ESRCH')status='UNKNOWN';}}
    return {status,identity:value,inode:info.ino};
  }
  async repairLock(){
    const guard=path.join(this.root,'.repair-lock');let fd;try{fd=await open(guard,'wx',0o600);}catch(e){if(e.code==='EEXIST')throw new VisualError('STORE_BUSY','Another repair is active','recoverable');throw e;}
    try{await fd.writeFile(JSON.stringify(await processIdentity()));const before=await this.lockHealth();
      if(before.status==='FREE')return {status:'NO_REPAIR_NEEDED'};
      if(before.status!=='DEAD')throw new VisualError('LOCK_NOT_PROVEN_DEAD','Refusing to repair a live or unidentifiable writer','recoverable',before);
      const after=await this.lockHealth();if(after.status!=='DEAD'||after.inode!==before.inode||after.identity.nonce!==before.identity.nonce)throw new VisualError('LOCK_CHANGED','Writer identity changed during inspection','recoverable');
      await unlink(path.join(this.root,'.write-lock'));return {status:'REPAIRED',removed:before};
    }finally{await fd.close();await unlink(guard);}
  }
  collectArtifacts(value,refs){if(!value||typeof value!=='object')return;if(/^va_[a-f0-9]{64}$/.test(value.id??''))refs.add(value.id);for(const v of Object.values(value))this.collectArtifacts(v,refs);}
  async sessionUsage(owner,extra){
    assertOwner(owner);const refs=new Set();let manifests=0,reserved=0;
    for(const dir of ['timelines','jobs','bindings','claims'])for(const name of await readdir(path.join(this.root,dir))){if(!name.endsWith('.json'))continue;
      const bytes=await readFile(path.join(this.root,dir,name));const v=JSON.parse(bytes);if(v.owner!==owner)continue;if(extra?.id===v.id)continue;manifests+=bytes.length;if(dir==='jobs'&&!['completed','failed','cancelled','timeout'].includes(v.state))reserved+=8192;this.collectArtifacts(v,refs);
    }
    if(extra){manifests+=Buffer.byteLength(JSON.stringify(extra));if(extra.state&&!['completed','failed','cancelled','timeout'].includes(extra.state))reserved+=8192;this.collectArtifacts(extra,refs);}
    for(const ref of this.pendingArtifacts.keys())refs.add(ref);
    let bytes=manifests;for(const ref of refs){try{bytes+=(await stat(this.artifactPath(ref))).size;}catch(e){if(e.code!=='ENOENT')throw e;}}
    return {bytes,reserved,artifacts:refs.size,manifest_bytes:manifests};
  }
  async checkSession(owner,extra,additional=0){const usage=await this.sessionUsage(owner,extra);if(usage.bytes+usage.reserved+additional>this.maxSessionBytes)throw new VisualError('SESSION_QUOTA','Session storage budget exhausted','recoverable',{used:usage.bytes,limit:this.maxSessionBytes});}
  async repairGuardHealth(){
    let bytes;try{bytes=await readFile(path.join(this.root,'.repair-lock'),'utf8');}
    catch(e){return e.code==='ENOENT'?{status:'ABSENT'}:{status:'UNKNOWN',reason:'REPAIR_GUARD_UNREADABLE',code:e.code??'IO_ERROR',automatic_removal:false};}
    if(Buffer.byteLength(bytes)>8192)return {status:'UNKNOWN',reason:'REPAIR_GUARD_TOO_LARGE',automatic_removal:false};
    let identity;try{identity=JSON.parse(bytes);}catch{return {status:'UNKNOWN',reason:'REPAIR_GUARD_MALFORMED',automatic_removal:false};}
    if(!identity||!Number.isInteger(identity.pid)||identity.pid<1||typeof identity.start_ticks!=='string'||!/^\d{1,24}$/.test(identity.start_ticks)||typeof identity.boot_id!=='string'||!/^[a-f0-9-]{36}$/.test(identity.boot_id))return {status:'UNKNOWN',reason:'REPAIR_GUARD_IDENTITY_MISSING',automatic_removal:false};
    return {status:'PRESENT',identity:{pid:identity.pid,start_ticks:identity.start_ticks,boot_id:identity.boot_id}};
  }
  async health(owner){return {schema:1,global:{used:await this.bytesUsed(),limit:this.maxBytes},session:{...await this.sessionUsage(owner),limit:this.maxSessionBytes},job_limit:this.maxJobBytes,retention_ms:this.retentionMs,lock:await this.lockHealth(),repair_guard:await this.repairGuardHealth()};}
  async assertExternalSourcePath(file){
    // The file resolver has already canonicalized symlinks. Internal artifacts
    // must remain reachable only through owner-checked timeline/evidence APIs.
    const defaults=path.join(homedir(),'.local/share/opencode-visual/store');
    for(const candidate of new Set([this.root,defaults])){
      const root=await realpath(candidate).catch(e=>{if(e.code==='ENOENT')return path.resolve(candidate);throw e;});
      const relative=path.relative(root,file);
      if(relative===''||relative!=='..'&&!relative.startsWith('..'+path.sep)&&!path.isAbsolute(relative))throw new VisualError('STORE_SOURCE_FORBIDDEN','Internal visual storage cannot be imported as an external file source; reopen owned data with visual_inspect or visual_evidence');
    }
  }
  async bind(jobID,owner,shellID){requireID(jobID,'vj');assertOwner(owner);if(typeof shellID!=='string'||!/^sh_[A-Za-z0-9]+$/.test(shellID))throw new VisualError('INVALID_SHELL_ID','Invalid native shell identity');
    const value={schema:1,id:jobID,owner,shell_id:shellID,created_at:new Date().toISOString()};
    await this.lock(async()=>{const file=path.join(this.root,'bindings',jobID+'.json');let previous;try{previous=JSON.parse(await readFile(file,'utf8'));}catch(e){if(e.code!=='ENOENT')throw e;}
      if(previous){if(previous.owner!==owner||previous.shell_id!==shellID)throw new VisualError('BINDING_MISMATCH','Visual job already belongs to another native shell');return;}
      await this.checkSession(owner,value);if(await this.bytesUsed()+1024>this.maxBytes)throw new VisualError('STORE_QUOTA','Binding storage quota reached','recoverable');await this.atomic(file,value);
    });return value;
  }
  async binding(jobID,owner,shellID){requireID(jobID,'vj');assertOwner(owner);let value;try{value=JSON.parse(await readFile(path.join(this.root,'bindings',jobID+'.json'),'utf8'));}catch(e){if(e.code==='ENOENT')throw new VisualError('BINDING_NOT_FOUND','No verified native binding for visual job');throw e;}
    if(value.owner!==owner||value.shell_id!==shellID)throw new VisualError('BINDING_MISMATCH','Cancellation requires the exact owned visual job/native shell pair');return value;
  }
  artifactPath(ref) {
    const value = typeof ref==='string'?ref:ref?.id;
    requireID(value,'va');
    if(value.length!==67)throw new VisualError('INVALID_ID','Artifact requires SHA256 ID');
    return path.join(this.root,'cas',value.slice(3));
  }
  async bytesUsed() {
    let bytes=0;
    for (const dir of ['cas','timelines','jobs','expired','bindings','claims']) for(const name of await readdir(path.join(this.root,dir))) {
      const s=await stat(path.join(this.root,dir,name)); if(s.isFile())bytes+=s.size;
    }
    return bytes;
  }
  async reservedBytes(exceptJobID) {
    let reserved=0;
    for(const name of await readdir(path.join(this.root,'jobs'))){if(!/^vj_[a-f0-9]{32}\.json$/.test(name))continue;const j=JSON.parse(await readFile(path.join(this.root,'jobs',name),'utf8'));if(j.id!==exceptJobID&&!['completed','failed','cancelled','timeout'].includes(j.state))reserved+=8192;}
    return reserved;
  }
  async claimArtifact(ref,{dryRun=false,additional=0}={}){
    if(!this.owner)return;
    const claimID='owner_'+hash(this.owner),file=path.join(this.root,'claims',claimID+'.json');let previousBytes=0;let claim={schema:1,id:claimID,owner:this.owner,artifacts:[]};
    try{const bytes=await readFile(file,'utf8');previousBytes=Buffer.byteLength(bytes);claim=JSON.parse(bytes);}catch(e){if(e.code!=='ENOENT')throw e;}
    if(claim.owner!==this.owner)throw new VisualError('OWNER_MISMATCH','Artifact owner claim mismatch');
    const existing=claim.artifacts.find(x=>x.id===ref.id);if(existing)existing.claimed_at=Date.now();else claim.artifacts.push({...ref,claimed_at:Date.now()});
    await this.checkSession(this.owner,claim,additional);
    if(await this.bytesUsed()+await this.reservedBytes()+additional+Buffer.byteLength(JSON.stringify(claim))-previousBytes>this.maxBytes)throw new VisualError('STORE_QUOTA','Artifact claim quota reached','recoverable');
    if(!dryRun)await this.atomic(file,claim);
  }
  async putArtifact(bytes, mime='application/octet-stream') {
    bytes=Buffer.from(bytes);
    if(bytes.length>16*1024*1024)throw new VisualError('ARTIFACT_TOO_LARGE','Artifact exceeds 16 MiB');
    const sha256=hash(bytes), ref={id:`va_${sha256}`,sha256,bytes:bytes.length,mime};
    if(!this.pendingArtifacts.has(ref.id)&&this.jobBytes+bytes.length>this.maxJobBytes)throw new VisualError('JOB_QUOTA','Job artifact budget exhausted','recoverable',{used:this.jobBytes,limit:this.maxJobBytes});
    await this.lock(async()=>{
      const file=this.artifactPath(ref);

      try { const old=await readFile(file);if(hash(old)!==sha256)throw new VisualError('CORRUPT_ARTIFACT','Existing artifact failed integrity check');await this.claimArtifact(ref);return; }
      catch(e){if(e.code!=='ENOENT')throw e;}
      if(this.owner)await this.claimArtifact(ref,{dryRun:true,additional:bytes.length});
      if(await this.bytesUsed()+await this.reservedBytes()+bytes.length+(this.owner?256:0)>this.maxBytes)throw new VisualError('STORE_QUOTA','Storage quota reached; release unpinned expired evidence and run gc','recoverable');
      const temp=`${file}.${randomUUID()}.tmp`;
      try {await writeFile(temp,bytes,{mode:0o600,flag:'wx'});await rename(temp,file);await this.claimArtifact(ref);}finally{await unlink(temp).catch(()=>{});}
    });
    if(!this.pendingArtifacts.has(ref.id)){this.pendingArtifacts.set(ref.id,ref);this.jobBytes+=bytes.length;}
    return ref;
  }
  async readArtifact(ref) {
    let bytes;try{bytes=await readFile(this.artifactPath(ref));}catch(e){if(e.code==='ENOENT')throw new VisualError('ARTIFACT_EXPIRED','Artifact unavailable or expired','recoverable');throw e;}
    if(hash(bytes)!==(typeof ref==='string'?ref:ref.id).slice(3))throw new VisualError('CORRUPT_ARTIFACT','Artifact checksum mismatch');
    return bytes;
  }
  async saveTimeline(timeline, options = {}) {
    requireID(timeline.id,'vt');assertOwner(timeline.owner);
    const value={...timeline,expires_at:timeline.expires_at??Date.now()+this.retentionMs,pinned:timeline.pinned===true};
    if(Buffer.byteLength(JSON.stringify(value))>4*1024*1024)throw new VisualError('TIMELINE_TOO_LARGE','Timeline manifest exceeds 4 MiB');
    await this.lock(async()=>{
      const file=path.join(this.root,'timelines',value.id+'.json');
      let previous=null;try{previous=JSON.parse(await readFile(file,'utf8'));}catch(e){if(e.code!=='ENOENT')throw e;}
      if(previous&&previous.owner!==value.owner)throw new VisualError('OWNER_MISMATCH','Timeline owner cannot change');
      if(previous){
        value.pinned=options.pinned??previous.pinned;
        value.expires_at=previous.expires_at;
        const evidence=new Map((previous.evidence??[]).map(e=>[e.id,e]));
        for(const e of value.evidence??[])evidence.set(e.id,{...evidence.get(e.id),...e});
        value.evidence=[...evidence.values()];
      }
      if(Buffer.byteLength(JSON.stringify(value))>4*1024*1024)throw new VisualError('TIMELINE_TOO_LARGE','Merged timeline exceeds 4 MiB');
      if(await this.bytesUsed()+await this.reservedBytes()+Buffer.byteLength(JSON.stringify(value))-(previous?Buffer.byteLength(JSON.stringify(previous)):0)>this.maxBytes)throw new VisualError('STORE_QUOTA','Storage quota reached','recoverable');
      await this.checkSession(value.owner,value);
      for(const frame of value.frames??[])await this.readArtifact(frame.artifact);
      await this.atomic(file,value);
    });
    return value;
  }
  async getTimeline(id, owner) {
    requireID(id,'vt');assertOwner(owner);
    let value;
    try{value=JSON.parse(await readFile(path.join(this.root,'timelines',id+'.json'),'utf8'));}
    catch(e){if(e.code!=='ENOENT')throw e;let tomb;try{tomb=JSON.parse(await readFile(path.join(this.root,'expired',id+'.json'),'utf8'));}catch{}
      if(tomb?.owner_hash===hash(owner))throw new VisualError('EVIDENCE_EXPIRED','Timeline retention expired','recoverable');
      throw new VisualError('NOT_FOUND','Timeline unavailable to this session','recoverable');}
    if(value.schema!==SCHEMA)throw new VisualError('SCHEMA_UNSUPPORTED','Unsupported timeline schema');
    if(value.owner!==owner)throw new VisualError('OWNER_MISMATCH','Timeline belongs to a different session');
    if(!value.pinned&&value.expires_at<=Date.now())throw new VisualError('EVIDENCE_EXPIRED','Timeline retention expired','recoverable');
    return value;
  }
  async pin(id,owner,pinned=true){const t=await this.getTimeline(id,owner);return this.saveTimeline(t,{pinned});}
  async evidence(timelineID,evidenceID,owner){
    const t=await this.getTimeline(timelineID,owner);requireID(evidenceID,'ve');
    const e=t.evidence.find(e=>e.id===evidenceID);if(!e)throw new VisualError('NOT_FOUND','Evidence is not part of this timeline');
    if(e.artifact)await this.readArtifact(e.artifact);
    return e;
  }
  async saveJob(job,{exclusive=false,expectedState}={}) {
    requireID(job.id,'vj');assertOwner(job.owner);
    const bytes=Buffer.byteLength(JSON.stringify(job));if(bytes>65536)throw new VisualError('JOB_TOO_LARGE','Job record exceeds 64 KiB');
    await this.lock(async()=>{
      const file=path.join(this.root,'jobs',job.id+'.json');let previous;
      try{previous=await readFile(file);}catch(e){if(e.code!=='ENOENT')throw e;}
      if(previous){
        if(exclusive)throw new VisualError('JOB_EXISTS','Existing visual jobs are never replayed automatically');
        const persisted=JSON.parse(previous);
        if(persisted.owner!==job.owner)throw new VisualError('OWNER_MISMATCH','Job owner cannot change');
        if(['completed','failed','cancelled','timeout'].includes(persisted.state)){
          if(JSON.stringify(persisted)===JSON.stringify(job))return;
          throw new VisualError('JOB_TERMINAL','Terminal job state is immutable');
        }
        if(expectedState!==undefined&&persisted.state!==expectedState)throw new VisualError('STALE_JOB_STATE','Job state changed since it was read','recoverable',{expected:expectedState,actual:persisted.state});
      }
      const reserve=['completed','failed','cancelled','timeout'].includes(job.state)?0:8192;
      if(await this.bytesUsed()+await this.reservedBytes(job.id)+reserve+bytes-(previous?.length??0)>this.maxBytes)throw new VisualError('STORE_QUOTA','Job storage quota reached','recoverable');
      await this.checkSession(job.owner,job);
      await this.atomic(file,job);
    });return job;
  }
  async getJob(id,owner){requireID(id,'vj');assertOwner(owner);let j;try{j=JSON.parse(await readFile(path.join(this.root,'jobs',id+'.json'),'utf8'));}catch(e){if(e.code==='ENOENT')throw new VisualError('NOT_FOUND','Unknown visual job');throw e;}
    if(j.schema!==SCHEMA)throw new VisualError('SCHEMA_UNSUPPORTED','Unsupported job schema');
    if(j.owner!==owner)throw new VisualError('OWNER_MISMATCH','Job belongs to another session');return j;}
  async references(owner,{limit=8,offset=0}={}) {
    assertOwner(owner);if(!Number.isInteger(offset)||offset<0||offset>100000)throw new VisualError('INVALID_PAGE','Invalid reference offset');if(!Number.isInteger(limit)||limit<1||limit>16)throw new VisualError('INVALID_PAGE','Reference limit must be 1..16');
    const timelines=[],jobs=[];let unreadable=0;
    for(const [dir,rows,prefix] of [['timelines',timelines,'vt'],['jobs',jobs,'vj']]){
      const names=(await readdir(path.join(this.root,dir))).filter(n=>new RegExp(`^${prefix}_[a-f0-9]{32}\\.json$`).test(n));
      for(const name of names){
        const file=path.join(this.root,dir,name);if((ownerOf.get(file)??owner)!==owner)continue;
        try{const v=JSON.parse(await readFile(file,'utf8'));if(typeof v.owner==='string')ownerOf.set(file,v.owner);if(v.owner!==owner)continue;if(v.schema!==SCHEMA){unreadable++;continue;}
          if(dir==='timelines'){if(!v.pinned&&v.expires_at<=Date.now())continue;rows.push({timeline_id:v.id,kind:v.source?.kind,created_at:v.start_time,evidence_ids:(v.evidence??[]).slice(0,2).map(e=>e.id),pinned:v.pinned===true});}
          else rows.push({job_id:v.id,operation:v.operation,state:v.state,created_at:v.created_at,...(v.timeline_id?{timeline_id:v.timeline_id}:{}),...(v.result?.before_id?{before_id:v.result.before_id,after_id:v.result.after_id,classification:v.result.classification}:{})});
        }catch{unreadable++;}
      }
      rows.sort((a,b)=>String(b.created_at).localeCompare(String(a.created_at)));
    }
    return {schema:SCHEMA,timelines:timelines.slice(offset,offset+limit),jobs:jobs.slice(offset,offset+limit),offset,next_offset:Math.max(timelines.length,jobs.length)>offset+limit?offset+limit:null,truncated:timelines.length>offset+limit||jobs.length>offset+limit,unreadable};
  }
  async gc({now=Date.now(),orphanGraceMs=3600000}={}) {
    return this.lock(async()=>{
      const protectedIDs=new Set(),ownerRefs=new Map();let removedTimelines=0,removedArtifacts=0,removedJobs=0,freedBytes=0;
      const collect=value=>{if(!value||typeof value!=='object')return;if(typeof value.id==='string'&&/^va_[a-f0-9]{64}$/.test(value.id))protectedIDs.add(value.id);for(const v of Object.values(value))collect(v);};
      const protect=value=>{collect(value);const refs=ownerRefs.get(value.owner)??new Set();this.collectArtifacts(value,refs);ownerRefs.set(value.owner,refs);};
      for(const file of await readdir(path.join(this.root,'timelines'))){if(!/^vt_[a-f0-9]{32}\.json$/.test(file))continue;
        const full=path.join(this.root,'timelines',file),t=JSON.parse(await readFile(full,'utf8'));
        if(!t.pinned&&t.expires_at<=now){await this.atomic(path.join(this.root,'expired',file),{owner_hash:hash(t.owner),expired_at:now});await unlink(full);removedTimelines++;}else protect(t);
      }
      for(const file of await readdir(path.join(this.root,'jobs'))){if(!/^vj_[a-f0-9]{32}\.json$/.test(file))continue;const full=path.join(this.root,'jobs',file),j=JSON.parse(await readFile(full,'utf8'));if(['completed','failed','cancelled','timeout'].includes(j.state)&&Date.parse(j.updated_at??j.created_at)+this.retentionMs<=now){await unlink(full);removedJobs++;}else protect(j);}
      for(const file of await readdir(path.join(this.root,'bindings'))){if(!/^vj_[a-f0-9]{32}\.json$/.test(file))continue;const full=path.join(this.root,'bindings',file),b=JSON.parse(await readFile(full,'utf8'));
        if(Date.parse(b.created_at)+this.retentionMs<=now&&!await stat(path.join(this.root,'jobs',file)).then(()=>true,()=>false))await unlink(full);
      }
      for(const file of await readdir(path.join(this.root,'claims'))){if(!/^owner_[a-f0-9]{64}\.json$/.test(file))continue;const full=path.join(this.root,'claims',file),claim=JSON.parse(await readFile(full,'utf8'));const refs=ownerRefs.get(claim.owner)??new Set();claim.artifacts=claim.artifacts.filter(a=>refs.has(a.id)||a.claimed_at>now-orphanGraceMs);if(claim.artifacts.length){protect(claim);await this.atomic(full,claim);}else await unlink(full);}
      for(const file of await readdir(path.join(this.root,'cas'))){if(!/^[a-f0-9]{64}$/.test(file))continue;
        const full=path.join(this.root,'cas',file),s=await stat(full);
        if(!protectedIDs.has(`va_${file}`)&&s.mtimeMs<now-orphanGraceMs){await unlink(full);removedArtifacts++;freedBytes+=s.size;}
      }
      return {removedTimelines,removedArtifacts,removedJobs,freedBytes};
    });
  }
}
