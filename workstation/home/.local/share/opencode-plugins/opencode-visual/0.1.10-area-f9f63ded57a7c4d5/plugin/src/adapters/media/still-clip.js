import os from 'node:os';
import path from 'node:path';
import {mkdtemp,readFile,rm} from 'node:fs/promises';
import {runProcess,sandboxCommand} from '../../core/process.js';
import {VisualError} from '../../core/contracts.js';

/** How long a picture is shown, and at how many frames a second. */
export const SHOWN_S=2,RATE=2;
// The store's own limit for one artifact.
const MAX_BYTES=16*1024*1024;

/** Prepared pictures as one short clip, the form in which the media gateway takes a picture: without loss, one after the
 * other, each at its own size in the top left corner. `shown` says when each is there and the part it fills. */
export async function stillClip(images,{store,signal}){
  const even=value=>value+value%2,width=even(Math.max(...images.map(image=>image.width))),height=even(Math.max(...images.map(image=>image.height)));
  const temp=await mkdtemp(path.join(os.tmpdir(),'ovr-clip-')),file=path.join(temp,'clip.mp4');
  try{
    const pads=images.map((_,index)=>`[${index}:v]format=gbrp,pad=${width}:${height}:0:0:black,setsar=1[p${index}]`);
    const command=sandboxCommand('/usr/bin/prlimit',['--as=4294967296','--cpu=60',`--fsize=${MAX_BYTES}`,'--nofile=128','--','/usr/bin/ffmpeg','-nostdin','-v','error',
      ...images.flatMap(image=>['-threads','1','-loop','1','-framerate',String(RATE),'-t',String(SHOWN_S),'-i',image.path]),
      '-filter_complex',`${pads.join(';')};${images.map((_,index)=>`[p${index}]`).join('')}concat=n=${images.length}:v=1:a=0[v]`,
      '-map','[v]','-c:v','libx264rgb','-preset','veryfast','-qp','0','-g',String(SHOWN_S*RATE),'-threads','2',file],
    {readOnly:[...new Set(images.map(image=>image.path)),'/etc/alternatives','/etc/ld.so.cache'],writable:[temp]});
    await runProcess(command.executable,command.args,{signal,cwd:'/'});
    const artifact=await store.putArtifact(await readFile(file),'video/mp4');
    return {path:store.artifactPath(artifact),sha256:artifact.sha256,duration_s:images.length*SHOWN_S,
      shown:images.map((image,index)=>({evidence_id:image.evidence_id,start_s:index*SHOWN_S,end_s:(index+1)*SHOWN_S,width:image.width,height:image.height}))};
  }catch(error){
    if(error instanceof VisualError&&error.code==='CANCELLED')throw error;
    throw new VisualError('STILL_CLIP_FAILED',`The pictures could not be made into a clip for the media gateway: ${String(error?.details?.stderr||error?.message||error).trim().slice(0,300)}`,'recoverable');
  }finally{await rm(temp,{recursive:true,force:true});}
}
