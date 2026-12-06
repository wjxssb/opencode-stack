import {open, realpath} from 'node:fs/promises';
import {constants} from 'node:fs';
import {createHash, randomUUID} from 'node:crypto';
import {VisualError, checkAbort} from '../../core/contracts.js';

const sha=bytes=>createHash('sha256').update(bytes).digest('hex');
const MAX=96*1024*1024;
async function privateJson(path){
  if(typeof path!=='string'||!path.startsWith('/')||await realpath(path)!==path)throw new VisualError('DESKTOP_PROXY_CONFIG','Desktop proxy requires a canonical private configuration');
  const fd=await open(path,constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);
  try{const before=await fd.stat();if(!before.isFile()||before.uid!==process.getuid()||before.mode&0o077||before.size>65536)throw new VisualError('DESKTOP_PROXY_CONFIG','Desktop proxy configuration is not private');
    const bytes=await fd.readFile(),after=await fd.stat();if(bytes.length>65536||before.size!==after.size||before.mtimeMs!==after.mtimeMs)throw new VisualError('DESKTOP_PROXY_CONFIG','Desktop proxy configuration changed');return JSON.parse(bytes.toString('utf8'));
  }finally{await fd.close();}
}
async function readPacket(response){
  if(!response.ok)throw new VisualError('DESKTOP_PROXY_REFUSED',`Desktop proxy returned HTTP ${response.status}`,'recoverable');
  const reader=response.body.getReader(),chunks=[];let size=0;
  try{for(;;){const part=await reader.read();if(part.done)break;size+=part.value.length;if(size>MAX)throw new VisualError('DESKTOP_PROXY_LIMIT','Desktop export exceeds its byte budget');chunks.push(part.value);}return JSON.parse(Buffer.concat(chunks,size).toString('utf8'));}
  finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
}
export async function captureRemoteDesktop(spec,{store,owner,signal,progress=()=>{},desktopProxy,desktopProxyBinding}){
  checkAbort(signal);
  const config=await privateJson(desktopProxy),grant=await privateJson(config.grantFile),endpoint=new URL(config.endpoint);
  const keys=['proxyExecutableSha256','backendPackageDigest','contextPolicyDigest'];
  if(!desktopProxyBinding||!config.binding||Object.keys(desktopProxyBinding).length!==keys.length||Object.keys(config.binding).length!==keys.length||
    keys.some(key=>!/^[a-f0-9]{64}$/.test(desktopProxyBinding[key]??'')||config.binding[key]!==desktopProxyBinding[key]))
    throw new VisualError('DESKTOP_PROXY_BINDING','Desktop proxy implementation differs from the native configuration');
  if(config.schema!=='opencode.visual.desktop-proxy/v1'||!/^owner_[a-f0-9]{64}$/.test(config.ownerID)||
    grant.schema!=='opencode.ssh.mcp-grant.v1'||grant.ownerID!==config.ownerID||!/^ownerepoch_[a-f0-9]{64}$/.test(grant.ownerEpoch)||
    !/^[A-Za-z0-9_-]{43}$/.test(grant.token)||grant.visual!==true||endpoint.protocol!=='http:'||endpoint.hostname!=='127.0.0.1'||!endpoint.port||
    endpoint.username||endpoint.password||endpoint.search||endpoint.hash||endpoint.pathname!==`/owners/${config.ownerID}/visual/capture`)
    throw new VisualError('DESKTOP_PROXY_CONFIG','Desktop delegation does not match this owner');
  const requestID=randomUUID().replaceAll('-',''),headers={authorization:'Bearer '+grant.token,'content-type':'application/json',
    'X-Opencode-Proxy-Package-Digest':desktopProxyBinding.backendPackageDigest,
    'X-Opencode-Context-Policy-Digest':desktopProxyBinding.contextPolicyDigest,
    'X-Opencode-Proxy-Executable-Sha256':desktopProxyBinding.proxyExecutableSha256};
  const common={requestID,sessionID:owner};let packet;
  try{await progress('Capturing the exact local desktop window through the owner-scoped SSH proxy');}catch{}
  try{packet=await readPacket(await fetch(endpoint,{method:'POST',headers,redirect:'error',signal:AbortSignal.any([...(signal?[signal]:[]),AbortSignal.timeout(spec.timeout_ms+15000)]),body:JSON.stringify({...common,operation:'capture',spec})}));}
  catch(failure){
    // Retrieve the same operation's durable partial result. Never replay capture.
    try{packet=await readPacket(await fetch(endpoint,{method:'POST',headers,redirect:'error',signal:AbortSignal.timeout(8000),body:JSON.stringify({...common,operation:'cancel'})}));}
    catch{throw new VisualError(signal?.aborted?'CANCELLED':'DESKTOP_PROXY_UNAVAILABLE','Desktop proxy result is unavailable; the operation was not replayed','recoverable',{requestID,automaticReplay:false});}
  }
  if(packet.schema!=='opencode.visual.desktop-export/v1'||packet.requestID!==requestID||packet.ownerID!==config.ownerID||packet.ownerEpoch!==grant.ownerEpoch||packet.sessionID!==owner||
      !Array.isArray(packet.artifacts)||packet.artifacts.length>240||packet.timeline&&(packet.timeline.owner!==owner||packet.timeline.source?.kind!=='desktop'))
    throw new VisualError('DESKTOP_PROXY_OWNER','Desktop result belongs to another owner or operation');
  const artifacts=new Map();let size=0;
  for(const artifact of packet.artifacts){
    if(typeof artifact.data!=='string'||artifact.data.length>24*1024*1024||!/^[A-Za-z0-9+/]*={0,2}$/.test(artifact.data))throw new VisualError('DESKTOP_PROXY_ARTIFACT','Invalid desktop artifact encoding');
    const bytes=Buffer.from(artifact.data,'base64');size+=bytes.length;
    if(size>64*1024*1024||bytes.length>16*1024*1024||bytes.length!==artifact.bytes||bytes.toString('base64')!==artifact.data||sha(bytes)!==artifact.sha256||artifact.id!=='va_'+artifact.sha256||artifact.mime!=='image/png'||!bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10])))throw new VisualError('DESKTOP_PROXY_ARTIFACT','Desktop artifact integrity failed');
    const ref=await store.putArtifact(bytes,artifact.mime);
    if(ref.id!==artifact.id||ref.sha256!==artifact.sha256||ref.bytes!==artifact.bytes)throw new VisualError('DESKTOP_PROXY_STORE','Remote desktop artifact store differs from verified bytes');
    artifacts.set(ref.id,ref);
  }
  function verify(value){
    if(!value||typeof value!=='object')return;
    if(typeof value.id==='string'&&value.id.startsWith('va_')){const ref=artifacts.get(value.id);if(!ref||value.sha256!==ref.sha256||value.bytes!==ref.bytes||value.mime!==ref.mime)throw new VisualError('DESKTOP_PROXY_ARTIFACT','Timeline refers to an unverified artifact');}
    for(const item of Object.values(value))verify(item);
  }
  verify(packet.timeline);
  const cleanup=new URL(endpoint);for(const [key,value]of Object.entries(common))cleanup.searchParams.set(key,value);
  await fetch(cleanup,{method:'DELETE',headers,redirect:'error',signal:AbortSignal.timeout(3000)}).then(response=>response.body?.cancel()).catch(()=>{});
  if(packet.error){const e=new VisualError(packet.error.code??'DESKTOP_CAPTURE_FAILED',packet.error.message??'Desktop capture failed',packet.error.class??'recoverable',packet.error.details??{});if(packet.timeline)e.partial_timeline=packet.timeline;throw e;}
  if(!packet.timeline)throw new VisualError('DESKTOP_PROXY_RESULT','Desktop proxy returned no timeline');
  packet.timeline.metrics={...packet.timeline.metrics,transport:{kind:'owner-scoped-local-desktop',owner_id:config.ownerID,owner_epoch:grant.ownerEpoch,artifacts_verified:artifacts.size}};
  return packet.timeline;
}
