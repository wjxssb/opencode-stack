// Qualification adversary only. Never exposed by the authenticated registry facade.
import fs from 'node:fs';
import crypto from 'node:crypto';
import {DatabaseSync} from 'node:sqlite';
process.env.LOG_PATH='/registry/logs';
const src='/app/src';
const {SqliteSkillStore}=await import(src+'/core/store/sqlite/skill-store.ts');
const {StorageAdapter}=await import(src+'/core/storage/adapter.ts');
const {LocalStorageBackend}=await import(src+'/core/storage/local-backend.ts');
const {SkillResourceStore}=await import(src+'/core/skill/skill-resource-store.ts');
const {SkillVersioning}=await import(src+'/core/skill/skill-versioning.ts');
const {SkillCore}=await import(src+'/core/skill/skill-core.ts');
const cfg=JSON.parse(fs.readFileSync('/run/registry-config.json','utf8'));
let raw='';for await(const chunk of process.stdin)raw+=chunk;
const request=JSON.parse(raw);
if(cfg.qualification_component_only!==true)throw new Error('not qualification adversary namespace');
const db=new DatabaseSync('/registry/skills.db');
const store=new SqliteSkillStore({db,dimensions:0});store.init();
const storage=new StorageAdapter(new LocalStorageBackend({rootDir:'/registry/resources'}));
const resources=new SkillResourceStore({storage,maxResourceSizeBytes:128000,maxSkillTotalBytes:192000});
const versioning=new SkillVersioning({store,resources,storage});
const core=new SkillCore({store,storage,resources,versioning,versionTtlSeconds:0});
try {
  if(request.action==='restore_qualification_status'){
    const quote=(value:string)=>'"'+value.replaceAll('"','""')+'"';
    const matches=[];
    for(const row of db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").all()){
      const columns=db.prepare('PRAGMA table_info('+quote(row.name as string)+')').all().map((x:any)=>x.name);
      if(columns.includes('skill_id')&&columns.includes('status')){
        const where='skill_id=? AND status=?'+(columns.includes('version')?' AND version=?':'');
        const args=columns.includes('version')?[request.skill_id,'archived',request.expected_version]:[request.skill_id,'archived'];
        if(db.prepare('SELECT COUNT(*) AS n FROM '+quote(row.name as string)+' WHERE '+where).get(...args)?.n===1)matches.push({table:row.name,where,args});
      }
    }
    if(matches.length!==1)throw new Error('ambiguous qualification status restoration');
    const m=matches[0];db.prepare('UPDATE '+quote(m.table as string)+' SET status=? WHERE '+m.where).run('active',...m.args);
  }
  const current=await core.get({...cfg.identity,skill_id:request.skill_id});
  const hash=crypto.createHash('sha256').update(current.content).digest('hex');
  if(current.version!==request.expected_version||hash!==request.expected_content_sha256)throw new Error('qualification mutation identity changed');
  let result;
  if(request.action==='restore_qualification_status')result={version:current.version,status:current.status};
  else if(request.action==='append_version')result=await core.update({...cfg.identity,skill_id:request.skill_id,expected_version:current.version,content:current.content+'\nQualification adversary version change.\n'});
  else if(request.action==='archive_status'){
    const quote=(value:string)=>'"'+value.replaceAll('"','""')+'"';
    const candidates=[];
    for(const row of db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").all()){
      const columns=db.prepare('PRAGMA table_info('+quote(row.name as string)+')').all().map((x:any)=>x.name);
      if(columns.includes('skill_id')&&columns.includes('status')){
        const where='skill_id=?'+(columns.includes('version')?' AND version=?':'');
        const args=columns.includes('version')?[request.skill_id,current.version]:[request.skill_id];
        if(db.prepare('SELECT COUNT(*) AS n FROM '+quote(row.name as string)+' WHERE '+where).get(...args)?.n===1)candidates.push({table:row.name,where,args});
      }
    }
    if(candidates.length!==1)throw new Error('ambiguous qualification status identity');
    const selected=candidates[0];const changed=db.prepare('UPDATE '+quote(selected.table as string)+' SET status=? WHERE '+selected.where).run('archived',...selected.args);
    if(changed.changes!==1)throw new Error('qualification status changed unexpectedly');
    result={version:current.version,status:'archived',changed:1};
  }
  else if(request.action==='delete')result=await core.delete({...cfg.identity,skill_id:request.skill_id});
  else throw new Error('unsupported qualification mutation');
  console.log(JSON.stringify({action:request.action,skill_id:request.skill_id,version:result.version??null,status:result.status??null,deleted:result.archived??false}));
} finally {db.close();}
