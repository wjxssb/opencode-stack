// A failure from the native host reaches the model as one message string, and Core's session error keeps only the
// innermost wrapper's message. 2026-11-07 (ses_e4ae7771): two visual_observe calls returned only "An error occurred in
// Effect.tryPromise"; the cause, Error PRODUCER_IDENTITY_CHANGED from the producer seal, sat two links down the chain.
// Every link is named here, so a message says what failed.
import {createHash} from 'node:crypto';
import {createReadStream} from 'node:fs';
import {readFile} from 'node:fs/promises';
import path from 'node:path';

// The same credential shapes Core masks in a stored command (packages/core/src/change-transaction.ts redact).
// Paths are kept as they are, as every other tool result shows them.
export function redact(text){
  const stars=value=>'*'.repeat(Math.min(value.length,12));
  return String(text)
    .replace(/\b(bearer|basic|token)(\s+)([A-Za-z0-9._~+/=-]{6,})/gi,(_,kind,space,value)=>kind+space+stars(value))
    .replace(/((?:password|passwd|pass|pwd|token|secret|api[_-]?key|access[_-]?key|secret[_-]?key|client[_-]?secret|authorization|auth|cookie|private[_-]?key|x-api-key)["']?\s*[=:]\s*["']?)([^\s"'&]+)/gi,(_,key,value)=>key+stars(value))
    .replace(/(--?(?:password|passwd|pass|token|secret|api-key|apikey)\s+)(\S+)/gi,(_,flag,value)=>flag+stars(value))
    .replace(/(:\/\/[^\s:/@]+:)([^\s@/]+)(@)/g,(_,head,value,at)=>head+stars(value)+at)
    .replace(/\b(sk-|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|AKIA|ASIA|xoxb-|xoxp-|glpat-|AIza)([A-Za-z0-9_-]{8,})/g,(_,prefix,value)=>prefix+stars(value))
    .replace(/\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g,'eyJ************');
}
const GENERIC=/^An error occurred in Effect\.\w+$/;
/** Each link of an error chain (Tool.Error .error, Error/UnknownError .cause), outermost first, bounded and cycle-safe. */
export function errorChain(error,limit=6){
  const links=[],seen=new Set();let current=error;
  while(current!==undefined&&current!==null&&links.length<limit){
    if(typeof current!=='object'&&typeof current!=='function'){links.push({name:typeof current,message:redact(String(current)).slice(0,400)});break;}
    if(seen.has(current))break;seen.add(current);
    const name=String(current._tag??current.name??current.constructor?.name??'Error');
    let message=typeof current.message==='string'?current.message:'';
    // The native shell repeats the whole command, Visual's request body included; the operation is said elsewhere.
    message=message.replace(/^(Unable to execute command):[\s\S]*$/,'$1');
    links.push({name,message:redact(message).slice(0,400),...(typeof current.code==='string'&&current.code?{code:current.code}:{})});
    current=current.error??current.cause;
  }
  return links;
}
const linkText=link=>`${link.name}${link.code&&!link.message.includes(link.code)?' '+link.code:''}${link.message?': '+link.message:''}`;
/** The deepest link that says something (not Effect's fixed wrapper message), and the whole chain as one line. */
export function describeError(error){
  const chain=errorChain(error);
  const cause=[...chain].reverse().find(link=>link.message&&!GENERIC.test(link.message))??chain.at(-1)??{name:'Error',message:String(error)};
  return {cause,chain,text:chain.map(linkText).join(' <- ').slice(0,900),causeText:linkText(cause)};
}
export const isPermissionError=error=>errorChain(error).some(link=>link.name.startsWith('Permission.'));

async function hashFile(file){const digest=createHash('sha256');for await(const bytes of createReadStream(file))digest.update(bytes);return digest.digest('hex');}
/** Core refuses a sealed Visual command whose release does not match the operator's producerSandbox seal
 * (packages/core/src/shell/producer.ts). Its error names no field; this says which pinned file differs. Read-only. */
export async function sealDiagnosis({seal,cli,node,launcher}){
  if(!seal||typeof seal!=='object')return 'no producerSandbox seal is configured for this plugin';
  const root=path.dirname(path.dirname(cli)),manifest=path.join(root,'../manifest.json');
  const pinned=[['manifestSHA256',manifest],['cliSHA256',cli],['nodeSHA256',node],['launcherSHA256',launcher?.[2]],['pythonSHA256',launcher?.[0]]];
  const found=[];
  for(const [field,file] of pinned){
    if(typeof file!=='string'||!file)continue;
    let actual;try{actual=await hashFile(file);}catch(error){found.push(`${field}: ${file} cannot be read (${error.code??error.name})`);continue;}
    if(actual!==seal[field])found.push(`${field} is ${String(seal[field]).slice(0,12)}… but ${file} hashes to ${actual.slice(0,12)}…`);
  }
  if(!found.length){
    let files={};try{files=JSON.parse(await readFile(manifest,'utf8')).files??{};}catch{}
    for(const [relative,expected] of Object.entries(files)){
      if(found.length>=3)break;
      const file=path.join(root,relative);
      let actual;try{actual=await hashFile(file);}catch(error){found.push(`${file} cannot be read (${error.code??error.name})`);continue;}
      if(actual!==expected)found.push(`${file} no longer matches manifest.json`);
    }
  }
  return found.length?found.join('; '):'the seal fields and release files match; a pinned dependency in manifest.json may have changed';
}
