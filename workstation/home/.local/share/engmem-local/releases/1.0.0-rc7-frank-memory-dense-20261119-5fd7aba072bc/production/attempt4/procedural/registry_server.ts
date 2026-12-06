// Strict private facade over genuine pinned Tencent SkillCore, not raw upstream ACL.
import fs from "node:fs";
import path from "node:path";
import http from "node:http";
import crypto from "node:crypto";
import { DatabaseSync } from "node:sqlite";

process.env.LOG_PATH="/registry/logs";
const src="/app/src";
const {SqliteSkillStore}=await import(src+"/core/store/sqlite/skill-store.ts");
const {StorageAdapter}=await import(src+"/core/storage/adapter.ts");
const {LocalStorageBackend}=await import(src+"/core/storage/local-backend.ts");
const {SkillResourceStore}=await import(src+"/core/skill/skill-resource-store.ts");
const {SkillVersioning}=await import(src+"/core/skill/skill-versioning.ts");
const {SkillCore}=await import(src+"/core/skill/skill-core.ts");
const cfg=JSON.parse(fs.readFileSync("/run/registry-config.json","utf8"));
const token=fs.readFileSync("/run/registry.token","utf8").trim();
if(token.length<32 || !cfg.trust_epoch_id || !cfg.service_id || !cfg.identity?.team_id || !cfg.identity?.agent_id || !cfg.identity?.user_id)throw new Error("explicit private identity required");
fs.mkdirSync("/registry/resources",{recursive:true});
const db=new DatabaseSync("/registry/skills.db");
db.exec("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL");
const store=new SqliteSkillStore({db,dimensions:0});store.init();
const storage=new StorageAdapter(new LocalStorageBackend({rootDir:"/registry/resources"}));
const resources=new SkillResourceStore({storage,maxResourceSizeBytes:128000,maxSkillTotalBytes:192000});
const versioning=new SkillVersioning({store,resources,storage});
const core=new SkillCore({store,storage,resources,versioning,versionTtlSeconds:0});
const same=(a:any,b:any)=> typeof a==="string" && Buffer.byteLength(a)===Buffer.byteLength(b) && crypto.timingSafeEqual(Buffer.from(a),Buffer.from(b));
const canonical=(v:any):string=>v===null||typeof v!=="object"?JSON.stringify(v):Array.isArray(v)?"["+v.map(canonical).join(",")+"]":"{"+Object.keys(v).sort().map(k=>JSON.stringify(k)+":"+canonical(v[k])).join(",")+"}";
const sha=(v:any)=>crypto.createHash("sha256").update(canonical(v)).digest("hex");
const head=(value:any)=>({...value,metadata:value.metadata_json ? JSON.parse(value.metadata_json):undefined,metadata_json:undefined});
const server=http.createServer(async(req,res)=>{
  const reply=(status:number,code:number,data:any=null)=>{res.writeHead(status,{"Content-Type":"application/json"});res.end(JSON.stringify({code,data}));};
  if(req.method!=="POST" || !same(req.headers.authorization,"Bearer "+token) || req.headers["x-tdai-service-id"]!==cfg.service_id){reply(403,40301);return;}
  const allowed=["/v3/skill/create","/v3/skill/get","/v3/skill/get-by-name","/v3/skill/files/read"];
  if(!allowed.includes(req.url??"")){reply(404,40401);return;}
  let raw="";
  try{
    for await(const chunk of req){raw+=chunk;if(Buffer.byteLength(raw)>128000){reply(413,41301);return;}}
    const body=JSON.parse(raw);
    if(body.scope_hash!==sha(cfg.scope)||Object.entries(cfg.identity).some(([k,v])=>body[k]!==v)){reply(403,40302);return;}
    if(req.url==="/v3/skill/create"){
      if(!/^engmem-[a-f0-9]{48}$/.test(body.name) || body.metadata?.lifecycle!=="EXTERNALLY_GATED" || !Array.isArray(body.resources)
        ||body.resources.length!==1||body.resources[0].path!=="sop.json"||body.resources[0].is_executable!==false||body.resources[0].encoding!=="utf-8"){
        reply(400,40001);return;}
      const envelope=JSON.parse(body.resources[0].content);
      if(envelope.execution_authority!==false||envelope.lifecycle_authority!=="independent_engmem_ledger"||envelope.schema!=="engmem-sop-bundle/1"){
        reply(400,40002);return;}
      if(envelope.sop.trust_epoch_id!==cfg.trust_epoch_id || canonical(envelope.sop.scope)!==canonical(cfg.scope)){reply(403,40303);return;}
      if(envelope.sop_hash!==sha(envelope.sop)||body.metadata.engmem_sop_hash!==sha(envelope.sop)||body.metadata.engmem_bundle_hash!==sha(envelope)||body.name!=="engmem-"+sha(envelope).slice(0,48)){
        reply(400,40003);return;}
      reply(200,0,await core.create(body));
    } else if(req.url==="/v3/skill/get") {
      if(body.trust_epoch_id!==cfg.trust_epoch_id||body.expected_status!=="active"||!Number.isInteger(body.expected_version)){reply(403,40305);return;}
      const current=await core.get({...body,version:undefined});
      if(current.version!==body.expected_version||current.status!==body.expected_status){reply(409,40901);return;}
      reply(200,0,head(current));
    }
    else if(req.url==="/v3/skill/get-by-name"){
      if(body.trust_epoch_id!==cfg.trust_epoch_id||body.expected_status!=="active"){reply(403,40305);return;}
      const list=await core.list({...cfg.identity,filters:{name_prefix:body.skill_name},pagination:{limit:20}});
      const item=list.items.find((x:any)=>x.name===body.skill_name);
      if(!item){reply(200,40401);return;}
      reply(200,0,head(await core.get({...cfg.identity,skill_id:item.skill_id,include_content:true,include_manifest:true})));
    } else {
      if(body.trust_epoch_id!==cfg.trust_epoch_id||body.expected_status!=="active"||!Number.isInteger(body.version)||body.path!=="sop.json"||body.encoding!=="utf-8"){reply(403,40304);return;}
      const current=await core.get({...cfg.identity,skill_id:body.skill_id});
      if(current.version!==body.version||current.status!==body.expected_status){reply(409,40901);return;}
      reply(200,0,await core.readFile(body));
    }
  }catch(error:any){reply(200,error.code==="SKILL_NOT_FOUND"?40401:40004);}
});
server.requestTimeout=5000;server.headersTimeout=5000;
server.listen(8421,"0.0.0.0",()=>console.log(JSON.stringify({status:"READY",source_commit:"8b86874a2daea49e3ff0fb53d699203146c5c77d",upstream_R7:"FAIL_PRESERVED",boundary:"authenticated_scope_bound_facade"})));
process.on("SIGTERM",()=>server.close(()=>{db.close();process.exit(0);}));
