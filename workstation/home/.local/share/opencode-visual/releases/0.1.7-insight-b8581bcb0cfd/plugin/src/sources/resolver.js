import {open,stat,realpath} from 'node:fs/promises';
import {createReadStream} from 'node:fs';
import {createHash} from 'node:crypto';
import path from 'node:path';
import {VisualError,checkAbort} from '../core/contracts.js';
import {runProcess,sandboxCommand} from '../core/process.js';
import {isLocalHTMLPath,localRoot} from '../browser/local.js';
export async function fileHash(file,signal){const hash=createHash('sha256');for await(const bytes of createReadStream(file)){checkAbort(signal);hash.update(bytes);}return hash.digest('hex');}
/** The native host deliberately does not coerce a union's valid string branch.
 * Accept its common JSON-object-string representation only for explicit, bounded
 * supported source shapes. Never parse expressions, arrays, quoted paths or UI text.
 */
export function normalizeSourceValue(input){
 let value=input;
 if(typeof value==='string'&&value.trimStart().startsWith('{')){
  if(Buffer.byteLength(value)>8192)throw new VisualError('SOURCE_SPEC_TOO_LARGE','Encoded source object exceeds 8 KiB');
  try{value=JSON.parse(value);}catch{throw new VisualError('INVALID_SOURCE','Encoded source must be a valid supported JSON object');}
 }
 if(!value||typeof value!=='object')return value;
 if(Array.isArray(value)||Object.keys(value).some(k=>!['kind','window','path','url'].includes(k)))throw new VisualError('INVALID_SOURCE','Source object contains unsupported fields');
 const text=(v,max)=>typeof v==='string'&&v.length>0&&v.length<=max;
 if(value.kind==='desktop'){
  const w=value.window;
  if(!w||typeof w!=='object'||Array.isArray(w))throw new VisualError('WINDOW_REQUIRED','Desktop capture requires an explicit window selector');
  if(value.path!==undefined||value.url!==undefined||Object.keys(w).some(k=>!['title','app','pid','start_ticks'].includes(k)))throw new VisualError('INVALID_SOURCE','Desktop source requires only an explicit window selector');
  if(!text(w.title,300)||(w.app!==undefined&&!text(w.app,300))||(w.pid!==undefined&&(!Number.isInteger(w.pid)||w.pid<1||w.pid>2147483647))||(w.start_ticks!==undefined&&!((typeof w.start_ticks==='string'||Number.isSafeInteger(w.start_ticks))&&/^\d{1,24}$/.test(String(w.start_ticks)))))throw new VisualError('INVALID_SOURCE','Desktop window selector has invalid fields');
  return {...value,window:{...w}};
 }
 if(value.window!==undefined||value.kind!==undefined&&!['browser','image','gif','apng','video','pdf','pptx'].includes(value.kind))throw new VisualError('INVALID_SOURCE','Unsupported explicit source kind');
 const hasPath=value.path!==undefined,hasURL=value.url!==undefined;
 if(hasPath===hasURL||hasPath&&!text(value.path,4096)||hasURL&&!text(value.url,4096))throw new VisualError('INVALID_SOURCE','Source object requires exactly one bounded path or URL');
 if(value.kind==='browser'&&!hasURL||value.kind&&value.kind!=='browser'&&!hasPath)throw new VisualError('INVALID_SOURCE','Source kind and path/URL selector disagree');
 return {...value};
}
export async function resolveSource(input,{signal}={}){
 checkAbort(signal);const value=normalizeSourceValue(input.source??input.path??input.url);
 if(value&&typeof value==='object'){
  if(value.kind==='desktop'){if(!value.window||typeof value.window!=='object')throw new VisualError('WINDOW_REQUIRED','Desktop capture requires an explicit window selector');return {...value,kind:'desktop'};}
  if(value.url)return resolveSource({url:value.url},{signal});
  if(value.path)return resolveSource({path:value.path},{signal});
  throw new VisualError('INVALID_SOURCE','Source object requires path, URL or desktop window selector');
 }
 if(typeof value!=='string'||!value.trim())throw new VisualError('SOURCE_REQUIRED','A URL, file path or desktop window selector is required');
 if(/^https?:\/\//i.test(value)){let url;try{url=new URL(value);}catch{throw new VisualError('INVALID_URL','Invalid browser URL');}if(url.username||url.password)throw new VisualError('INVALID_URL','Embedded URL credentials are not accepted');return {kind:'browser',url:url.href};}
 if(/^[a-z]+:\/\//i.test(value))throw new VisualError('UNSUPPORTED_SOURCE','Only HTTP(S) browser URLs or local files are supported');
 const file=await realpath(path.resolve(value)).catch(error=>{throw new VisualError('SOURCE_NOT_FOUND',error?.code==='ENOENT'?'Visual source file does not exist':`Visual source file cannot be resolved: ${error?.message??error}`,'recoverable');});
 const info=await stat(file);if(!info.isFile())throw new VisualError('INVALID_SOURCE','Visual source must be a regular file');if(info.size>256*1024*1024)throw new VisualError('SOURCE_BUDGET','Source exceeds 256 MiB admission limit','degraded');
 const fd=await open(file,'r');let bytes;try{const buffer=Buffer.alloc(Math.min(info.size,65536));const read=await fd.read(buffer,0,buffer.length,0);bytes=buffer.subarray(0,read.bytesRead);}finally{await fd.close();}
 let kind,mime;
 // A local HTML page (2026-10-20): .html/.htm text that no binary signature claims. It opens in the isolated browser
 // on a synthetic origin that serves its directory (browser/local.js); the page's own bytes are pinned like a file's.
 const binary=bytes.includes(0)||/^(GIF8|%PDF-|\x89PNG)/.test(bytes.subarray(0,5).toString('latin1'));
 if(isLocalHTMLPath(file)&&!binary){const local=await localRoot(file);return {kind:'browser',url:local.url,local:{root:local.root,entry:local.entry},path:file,mime:'text/html',bytes:info.size,sha256:await fileHash(file,signal),identity:{device:info.dev,inode:info.ino,mtime_ms:info.mtimeMs},detection:'html_extension_text'};}
 if(bytes.subarray(0,6).toString().match(/^GIF8[79]a$/)){kind='gif';mime='image/gif';}
 else if(bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10]))){kind=bytes.includes(Buffer.from('acTL'))?'apng':'image';mime='image/png';}
 else if(bytes[0]===255&&bytes[1]===216&&bytes[2]===255){kind='image';mime='image/jpeg';}
 else if(bytes.subarray(0,4).toString()==='RIFF'&&bytes.subarray(8,12).toString()==='WEBP'){kind=bytes.includes(Buffer.from('ANIM'))?'video':'image';mime='image/webp';}
 else if(bytes.subarray(0,1024).includes(Buffer.from('%PDF-'))){kind='pdf';mime='application/pdf';}
 else if(bytes.subarray(0,4).equals(Buffer.from([0x50,0x4b,3,4]))){
  const probe=sandboxCommand('/usr/bin/python3',['-I','-c',"import sys,zipfile,json;z=zipfile.ZipFile(sys.argv[1]);i=z.infolist();assert len(i)<=10000 and sum(x.file_size for x in i)<=268435456;print(json.dumps([x.filename for x in i if x.filename in ('[Content_Types].xml','ppt/presentation.xml')]))",file],{readOnly:[file]});
  const result=await runProcess(probe.executable,probe.args,{signal,timeoutMs:10000,maxOutput:4000});const entries=JSON.parse(result.stdout.toString());
  if(entries.includes('ppt/presentation.xml')&&entries.includes('[Content_Types].xml')){kind='pptx';mime='application/vnd.openxmlformats-officedocument.presentationml.presentation';}
 }
 else if(bytes.subarray(0,4).equals(Buffer.from([0x1a,0x45,0xdf,0xa3]))){kind='video';mime='video/webm';}
 else if(['ftyp','moov','mdat','wide','free'].includes(bytes.subarray(4,8).toString())){kind='video';mime='video/mp4';}
 if(!kind)throw new VisualError('UNSUPPORTED_SOURCE','Source magic/probe did not identify a supported visual format','recoverable');
 return {kind,path:file,mime,bytes:info.size,sha256:await fileHash(file,signal),identity:{device:info.dev,inode:info.ino,mtime_ms:info.mtimeMs},detection:'magic_and_parser_probe'};
}
export async function verifySource(source,signal){if(source.path&&await fileHash(source.path,signal)!==source.sha256)throw new VisualError('SOURCE_CHANGED','Source bytes changed while capturing; observations cannot be attributed to the original hash','recoverable');}
