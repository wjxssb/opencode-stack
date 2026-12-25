const HEALTH_MS=5_000;

/** Why the server of a local model cannot be asked now, or null. A catalog says what a model takes, not whether its server
 * runs: with the card given to a game the local model is still listed, and a review sent to it only fails. Only an address
 * on this machine is asked, for its /health, which starts nothing; a server that knows no /health answers all the same. */
export async function localServerDown(entry,{fetch=globalThis.fetch,timeoutMs=HEALTH_MS}={}){
  let address;
  try{address=new URL(entry?.settings?.baseURL);}catch{return null;}
  if(!['127.0.0.1','localhost','[::1]'].includes(address.hostname))return null;
  try{
    const response=await fetch(new URL('/health',address.origin),{signal:AbortSignal.timeout(timeoutMs)});
    await response.body?.cancel?.();
    return response.status===503?'its server is up, but no model is loaded behind it':null;
  }catch(error){return error?.name==='TimeoutError'?`its server did not answer within ${timeoutMs/1000} s`:'its server is not running';}
}
