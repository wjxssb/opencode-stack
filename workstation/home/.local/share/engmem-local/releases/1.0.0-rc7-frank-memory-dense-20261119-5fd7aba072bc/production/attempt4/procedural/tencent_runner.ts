// Official pinned SkillExtractor + StandaloneLLMRunner; qualification plumbing only.
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { DatabaseSync } from "node:sqlite";

const mode = process.argv[2] ?? "preflight";
const out = "/candidate/tencent";
fs.mkdirSync(out, { recursive: true });
process.env.LOG_PATH = path.join(out, "logs");
const sha = (s: string | Buffer) => crypto.createHash("sha256").update(s).digest("hex");
let calls = 0;
const originalFetch = globalThis.fetch;
globalThis.fetch = async (input: any, init?: any) => {
  const url = typeof input === "string" ? input : input.url ?? String(input);
  if (mode !== "extract" || url !== process.env.GATE_URL + "/chat/completions") throw new Error("network boundary denied");
  ++calls; // Every SDK request is charged to the same fixed proxy JobLedger binding.
  const request = JSON.parse(init?.body ?? "{}");
  fs.writeFileSync(path.join(out, `request-${calls}.json`), JSON.stringify(request, null, 2));
  const start = performance.now();
  const response = await originalFetch(input, init);
  const body = await response.clone().text();
  fs.writeFileSync(path.join(out, `response-${calls}.json`), body);
  fs.appendFileSync(path.join(out, "transport.jsonl"), JSON.stringify({call:calls,status:response.status,elapsed_ms:performance.now()-start,request_sha256:sha(JSON.stringify(request))})+"\n");
  return response;
};
const src = "/app/src";
const { SqliteSkillStore } = await import(src + "/core/store/sqlite/skill-store.ts");
const { StorageAdapter } = await import(src + "/core/storage/adapter.ts");
const { LocalStorageBackend } = await import(src + "/core/storage/local-backend.ts");
const { SkillResourceStore } = await import(src + "/core/skill/skill-resource-store.ts");
const { SkillVersioning } = await import(src + "/core/skill/skill-versioning.ts");
const { SkillCore } = await import(src + "/core/skill/skill-core.ts");
const { SkillExtractor } = await import(src + "/core/skill/skill-extractor.ts");
const { StandaloneLLMRunner } = await import(src + "/adapters/standalone/llm-runner.ts");
const source_files = ["core/skill/skill-extractor.ts", "core/skill/skill-core.ts", "core/skill/skill-tools.ts", "adapters/standalone/llm-runner.ts"];
const identity = Object.fromEntries(source_files.map(p=>[p,sha(fs.readFileSync(path.join(src,p)))]));
const db = new DatabaseSync(path.join(out, "skills.db"));
const store = new SqliteSkillStore({db, dimensions:0});
store.init();
const storage = new StorageAdapter(new LocalStorageBackend({rootDir:path.join(out,"resources")}));
const resources = new SkillResourceStore({storage,maxResourceSizeBytes:192000,maxSkillTotalBytes:384000});
const versioning = new SkillVersioning({store,resources,storage});
const core = new SkillCore({store,resources,versioning,versionTtlSeconds:0});
const owner = {user_id:"attempt4-private-user",team_id:"attempt4-private-team",agent_id:"attempt4-extractor"};
let result:any = {mode,source_commit:"8b86874a2daea49e3ff0fb53d699203146c5c77d",source_files:identity,transport_attempts:0,
  isolation:"private SDK SQLite/resources, no gateway/global store", deviations:{maxIterations:4,prefixSkillsLimit:0,maxTokens:3200}, status:"PREFLIGHT_PASS"};
try {
  if (mode === "extract") {
    const packet = fs.readFileSync("/candidate/shared-episodes.json","utf8");
    const reason = fs.readFileSync("/scripts/extractor-contract.txt","utf8");
    const runner = new StandaloneLLMRunner({config:{baseUrl:process.env.GATE_URL!,apiKey:fs.readFileSync("/run/gate.token","utf8").trim(),
      model:"qwen3.8-flash-next",maxTokens:3200,timeoutMs:240000},enableTools:true});
    const extractor = new SkillExtractor({core,runner,maxIterations:4,prefixSkillsLimit:0,maxTokens:3200});
    const start = performance.now();
    const output = await extractor.extract({...owner,task_id:"attempt4-procedural",session_id:"shared-closed-cohort",space_id:"attempt4-private-instance",
      reason,messages:[{role:"user",content:packet}],options:{max_iterations:4}});
    const listing = await core.list({...owner,pagination:{limit:20}});
    const assets=[];
    for(const item of listing.items) assets.push(await core.get({...owner,skill_id:item.skill_id,include_content:true,include_manifest:true}));
    result = {...result,status:assets.length ? "EXTRACTED_DRAFT" : "FAIL_EMPTY",packet_sha256:sha(packet),elapsed_ms:performance.now()-start,
      output,assets,usage:runner.lastUsage,transport_attempts:calls,execution_authority:false};
  }
} catch(error:any) {
  result={...result,status:"FAIL",error_type:error.name,error_message:String(error.message).slice(0,700),transport_attempts:calls};
} finally {
  db.close();
  fs.writeFileSync(path.join(out, mode+"-result.json"),JSON.stringify(result,null,2));
}
console.log(JSON.stringify({mode,status:result.status,transport_attempts:calls,assets:result.assets?.length??0}));
if(result.status==="FAIL") process.exitCode=1;
