// visual_measure: what ffprobe and ffmpeg measured of a local file, with no model involved. 2026-11-05: a film was marked done
// with its loudness measured by hand in a shell and recorded nowhere. Every value names its method and its status; a value that
// was not measured whole is null, and only a limit the caller stated produces a verdict. A measurement alone is not a pass.
import fs from 'node:fs/promises';
import {createReadStream} from 'node:fs';
import {createHash} from 'node:crypto';
import os from 'node:os';
import path from 'node:path';
import {VisualError,checkAbort} from '../../core/contracts.js';
import {runProcess,sandboxCommand} from '../../core/process.js';

/** A foreground call lives inside the shell's 70 s; anything longer is a visual_job, whose shell bound follows its budget. */
export const MEASURE_FOREGROUND_MAX_MS=60000;
export const MEASURE_JOB_DEFAULT_MS=600000;
export const MEASURE_JOB_MAX_MS=1800000;
/** Past the budget a job's shell still has this long to report what was cut short. */
export const MEASURE_SHELL_MARGIN_MS=15000;

const THREADS=2,STDERR_BUDGET=4*1024*1024,RANGE_ROWS=40,SCENE_ROWS=40,OTHER_STREAM_ROWS=16,PTS_BUDGET=16_000_000,RESULT_BUDGET=16000;
// A decoded float at or past the largest positive 16-bit sample: digital full scale whatever the source format.
const CLIP_ABS=32767/32768;
const STATEMENT='Container-level alignment only: packet timestamps of the first video and first audio stream. This is not perceptual lip sync; no picture or sound was compared.';

const LIMIT_KINDS={
  lufs:{kind:'range',read:r=>r.audio?.integrated_lufs},
  fps:{kind:'range',read:r=>firstOf(r,'video')?.fps_measured},
  lra_max:{kind:'max',read:r=>r.audio?.loudness_range_lu},
  true_peak_max:{kind:'max',read:r=>r.audio?.true_peak_dbfs},
  max_clipped_samples:{kind:'max',read:r=>r.audio?.clipped_samples},
  max_silence_s:{kind:'max',read:r=>total(r.audio?.silence)},
  max_black_s:{kind:'max',read:r=>total(r.video?.black)},
  max_frozen_s:{kind:'max',read:r=>total(r.video?.frozen)},
  max_av_offset_ms:{kind:'abs_max',read:r=>r.av_alignment?.start_offset_ms},
  max_av_duration_diff_ms:{kind:'abs_max',read:r=>r.av_alignment?.duration_difference_ms},
  max_pts_gap_ms:{kind:'max',read:r=>r.timestamps?.largest_pts_gap_ms},
  frame_count:{kind:'equal',read:r=>firstOf(r,'video')?.frame_count},
  dts_monotonic:{kind:'true',read:r=>r.timestamps?.dts_monotonic},
  dts_not_after_pts:{kind:'true',read:r=>r.timestamps?.dts_not_after_pts},
};
const firstOf=(result,type)=>result.streams?.find(stream=>stream.type===type);
const total=leaf=>leaf&&{status:leaf.status,value:leaf.value?.total_s??null};

const number={type:'number'};
const pair={type:'array',minItems:2,maxItems:2,items:number};
/** The limits declare additional properties on purpose: Core strips an undeclared key, and a limit stripped would be a check that silently never ran. The runtime refuses it instead. */
const limitsSchema={type:'object',additionalProperties:true,description:'What the measurement must meet. Gives a verification {kind:"tool_measured",state:"consistent"|"mismatch",checks:[{name,value,limit,passed}]} at the top level of the result; without limits there is no verification. An unknown limit is refused. A limit that could not be measured (no such stream, cut short, decode errors) does not pass.',properties:{
  lufs:{...pair,description:'[low, high] integrated LUFS'},lra_max:{...number,description:'Largest loudness range, LU'},true_peak_max:{...number,description:'Highest true peak, dBFS'},max_clipped_samples:{...number,description:'Most samples at or past full scale'},
  max_silence_s:{...number,description:'Most silence in total, seconds'},max_black_s:{...number,description:'Most black in total, seconds'},max_frozen_s:{...number,description:'Most frozen picture in total, seconds'},
  max_av_offset_ms:{...number,description:'Largest absolute A/V start offset, ms. Container alignment, not lip sync.'},max_av_duration_diff_ms:{...number,description:'Largest absolute difference of A/V stream durations, ms'},
  fps:{...pair,description:'[low, high] frames per second, measured from packet timestamps'},frame_count:{type:'integer',description:'Exact video frame count, by counting packets'},max_pts_gap_ms:{...number,description:'Largest gap between adjacent presentation timestamps of any measured stream, ms'},
  dts_monotonic:{const:true,description:'Every DTS strictly increases in every measured stream'},dts_not_after_pts:{const:true,description:'No DTS exceeds its PTS in any measured stream'},
}};
export const measureProperties={
  path:{type:'string',description:'Absolute path of the audio or video file'},
  limits:limitsSchema,
  scene_threshold:{type:'number',exclusiveMinimum:0,maximum:1,description:'Count scene cuts where the ffmpeg scene score exceeds this; not counted unless given'},
  silence_db:{type:'number',maximum:0,description:'silencedetect noise floor, dB. Default -60'},
  silence_min_s:{type:'number',exclusiveMinimum:0,description:'silencedetect shortest range, seconds. Default 0.5'},
  black_min_s:{type:'number',exclusiveMinimum:0,description:'blackdetect shortest range, seconds. Default 0.1'},
  freeze_db:{type:'number',maximum:0,description:'freezedetect noise tolerance, dB. Default -60'},
  freeze_min_s:{type:'number',exclusiveMinimum:0,description:'freezedetect shortest range, seconds. Default 0.5'},
  timeout_ms:{type:'integer',minimum:1000,maximum:MEASURE_JOB_MAX_MS,description:`Budget of the whole measurement. Directly at most ${MEASURE_FOREGROUND_MAX_MS} ms (the default); longer only as visual_job submit, default ${MEASURE_JOB_DEFAULT_MS} ms. A measure not finished in time is null and listed in cut_short, never a partial value.`},
};
export const measureRequired=['path'];

const leaf=(value,method,status='measured',extra)=>({value,method,status,...extra});
const finite=value=>{if(value===null||value===undefined||value==='')return null;const n=Number(value);return Number.isFinite(n)?n:null;};
const rational=value=>{if(typeof value!=='string')return finite(value);const [n,d]=value.split('/').map(Number);return Number.isFinite(n)&&d?n/d:null;};
const round=(value,digits=3)=>value===null||value===undefined?null:Number(value.toFixed(digits));

function numeric(input,name,fallback,{min=-Infinity,max=Infinity,above}={}){
  const value=input[name];
  if(value===undefined||value===null)return fallback;
  if(typeof value!=='number'||!Number.isFinite(value)||value<min||value>max||(above!==undefined&&value<=above))throw new VisualError('INVALID_MEDIA_INPUT',`${name} must be a finite number in its range`,'recoverable');
  return value;
}
function checkLimits(limits){
  if(limits===undefined||limits===null)return {};
  const fail=message=>{throw new VisualError('INVALID_LIMITS',message,'recoverable',{known_limits:Object.keys(LIMIT_KINDS)});};
  if(typeof limits!=='object'||Array.isArray(limits))fail('limits must be an object');
  const given=Object.entries(limits);
  for(const [name,limit] of given){
    const known=LIMIT_KINDS[name];
    if(!known)fail(`Unknown limit ${name}: it would never be checked`);
    if(known.kind==='range'&&!(Array.isArray(limit)&&limit.length===2&&limit.every(Number.isFinite)&&limit[0]<=limit[1]))fail(`${name} must be [low, high]`);
    if(['max','abs_max','equal'].includes(known.kind)&&!Number.isFinite(limit))fail(`${name} must be a finite number`);
    if(known.kind==='true'&&limit!==true)fail(`${name} can only be required: true`);
  }
  return limits;
}
/** Declared order, so the same limits read the same. Only a value measured whole can pass. */
export function evaluateLimits(limits,result){
  const given=checkLimits(limits);
  const checks=Object.keys(LIMIT_KINDS).filter(name=>Object.hasOwn(given,name)).map(name=>{
    const {kind,read}=LIMIT_KINDS[name],limit=given[name],seen=read(result),measured=seen?.status==='measured'&&seen.value!==null&&seen.value!==undefined,value=measured?seen.value:null;
    const passed=measured&&(kind==='range'?value>=limit[0]&&value<=limit[1]:kind==='max'?value<=limit:kind==='abs_max'?Math.abs(value)<=limit:kind==='equal'?value===limit:value===true);
    return {name,value,limit,passed};
  });
  if(!checks.length)return undefined;
  return {kind:'tool_measured',state:checks.every(check=>check.passed)?'consistent':'mismatch',checks};
}

/** One sandboxed, niced, CPU-capped process with no device, no network and no file it could write. */
export function measureCommand(executable,args,file,{budgetMs}){
  const cpu=Math.ceil(budgetMs/1000*THREADS)+10;
  return sandboxCommand('/usr/bin/prlimit',['--as=2147483648',`--cpu=${cpu}`,'--fsize=0','--nofile=128','--','/usr/bin/nice','-n','19',executable,...args],{readOnly:[file,'/etc/alternatives','/etc/ld.so.cache']});
}

/** Packets of one stream in the order they are read, which is decode order. Times are in the stream's own ticks until the report. */
export function packetTally(){
  let packets=0,frames=0,discarded=0,missingPts=0,missingDts=0,dtsNonIncreasing=0,dtsExceeds=0,ptsReordered=0,lastDts,lastPts,largestDts=0,firstPts=null,lastEnd=null,ptsOver=false;
  let stored=new Float64Array(4096),count=0;
  return {
    add({pts,dts,duration,flags=''},budget={left:PTS_BUDGET}){
      packets++;
      const discard=flags.includes('D');if(discard)discarded++;else frames++;
      if(dts===null)missingDts++;
      else{if(lastDts!==undefined){if(dts<=lastDts)dtsNonIncreasing++;else largestDts=Math.max(largestDts,dts-lastDts);}lastDts=dts;}
      if(pts===null){missingPts++;return;}
      if(lastPts!==undefined&&pts<lastPts)ptsReordered++;
      lastPts=pts;
      if(dts!==null&&dts>pts)dtsExceeds++;
      if(discard)return;
      firstPts=firstPts===null?pts:Math.min(firstPts,pts);
      lastEnd=Math.max(lastEnd??-Infinity,pts+(duration??0));
      if(budget.left<=0){ptsOver=true;return;}
      budget.left--;
      if(count===stored.length){const grown=new Float64Array(stored.length*2);grown.set(stored);stored=grown;}
      stored[count++]=pts;
    },
    report(timebase){
      const sorted=stored.subarray(0,count).sort();
      let duplicates=0,gap=0;
      for(let i=1;i<count;i++){const step=sorted[i]-sorted[i-1];if(step===0)duplicates++;else gap=Math.max(gap,step);}
      return {packets,frames,discard_flagged_packets:discarded,missing_pts:missingPts,missing_dts:missingDts,dts_monotonic:missingDts===0&&dtsNonIncreasing===0,dts_non_increasing_count:dtsNonIncreasing,dts_exceeds_pts_count:dtsExceeds,largest_dts_gap_ms:largestDts*timebase*1000,pts_monotonic_in_decode_order:ptsReordered===0,pts_reordered_packets:ptsReordered,pts_duplicates:ptsOver?null:duplicates,largest_pts_gap_ms:ptsOver?null:gap*timebase*1000,first_pts_s:firstPts===null?null:firstPts*timebase,end_s:lastEnd===null?null:lastEnd*timebase,span_s:firstPts===null?null:(lastEnd-firstPts)*timebase,measured_frames_per_s:!ptsOver&&count>1?(count-1)/((sorted[count-1]-sorted[0])*timebase):null};
    },
  };
}

function lines(onLine){
  let rest='';
  return chunk=>{
    const text=rest+chunk.toString('latin1');let start=0,end;
    while((end=text.indexOf('\n',start))>=0){onLine(text.slice(start,end));start=end+1;}
    rest=text.slice(start);
  };
}
// A file's own metadata and chapter titles are printed into this log too, so a measured line is one that starts with its filter's own prefix.
const NUM='(-?[\\d.]+(?:e[-+]?\\d+)?)';
const prefixed=(filter,rest)=>new RegExp(`^\\[${filter} @ [^\\]\\n]+\\] \\[info\\] ${rest}`,'gm');
const tick=value=>value===''||value===undefined||value==='N/A'?null:finite(value);

function rangesOf(rows,{openEnd}={}){
  const closed=rows.map(row=>row.end_s===null&&openEnd!==undefined&&openEnd!==null?{...row,end_s:openEnd,open_at_eof:true}:row).map(row=>({start_s:round(row.start_s),end_s:round(row.end_s),...(row.open_at_eof?{open_at_eof:true}:{})}));
  const unknownEnd=closed.some(row=>row.end_s===null);
  return {ranges:closed.slice(0,RANGE_ROWS),ranges_total:closed.length,ranges_omitted:Math.max(0,closed.length-RANGE_ROWS),total_s:unknownEnd?null:round(closed.reduce((sum,row)=>sum+row.end_s-row.start_s,0))};
}
function logRanges(text,filter,startKey,endKey){
  const rows=[];
  for(const match of text.matchAll(prefixed(filter,`(?:${startKey}:\\s*${NUM}|${endKey}:\\s*${NUM})`))){
    if(match[1]!==undefined)rows.push({start_s:Number(match[1]),end_s:null});
    else{const open=rows.findLast(row=>row.end_s===null);if(open)open.end_s=Number(match[2]);}
  }
  return rows;
}
const decibels=value=>value==='-inf'||value==='inf'?null:finite(value);
function ebur128(text){
  const heading=[...text.matchAll(prefixed('Parsed_ebur128_\\d+','Summary:$'))].at(-1);
  if(!heading)return null;
  const summary=text.slice(heading.index);
  const read=pattern=>pattern.exec(summary)?.[1];
  const integrated=read(/\bI:\s+(-?[\d.a-z]+)\s+LUFS/),range=read(/\bLRA:\s+(-?[\d.a-z]+)\s+LU\b/),peak=read(/\bPeak:\s+(-?[\d.a-z]+)\s+dBFS/);
  return integrated===undefined?null:{integrated:decibels(integrated),range:decibels(range),peak:decibels(peak)};
}
const errorsIn=text=>(text.match(/^(?:\[[^\]\n]+ @ [^\]\n]+\] )?\[(?:error|fatal|panic)\]/gm)??[]).length;
const FAST_FAIL=new Set(['CANCELLED','PARSER_SANDBOX_UNAVAILABLE','WORKER_START_FAILED']);

async function sha256(file,{signal,budgetMs}){
  const hash=createHash('sha256'),deadline=AbortSignal.timeout(Math.max(1,budgetMs));
  try{for await (const chunk of createReadStream(file,{signal:signal?AbortSignal.any([signal,deadline]):deadline}))hash.update(chunk);return hash.digest('hex');}
  catch(error){checkAbort(signal);if(deadline.aborted)return null;throw error;}
}

export async function measureMedia(input,{signal,stageBudget,background=false}={}){
  checkAbort(signal);
  const given=input?.path;
  if(typeof given!=='string'||!given.trim())throw new VisualError('SOURCE_REQUIRED','visual_measure needs path: a local audio or video file');
  const limits=checkLimits(input.limits);
  const silenceDb=numeric(input,'silence_db',-60,{max:0}),silenceMin=numeric(input,'silence_min_s',0.5,{above:0}),blackMin=numeric(input,'black_min_s',0.1,{above:0}),freezeDb=numeric(input,'freeze_db',-60,{max:0}),freezeMin=numeric(input,'freeze_min_s',0.5,{above:0}),scene=numeric(input,'scene_threshold',undefined,{above:0,max:1});
  const budgetMs=numeric(input,'timeout_ms',background?MEASURE_JOB_DEFAULT_MS:MEASURE_FOREGROUND_MAX_MS,{min:1000,max:background?MEASURE_JOB_MAX_MS:Infinity});
  if(!background&&budgetMs>MEASURE_FOREGROUND_MAX_MS)throw new VisualError('MEASURE_NEEDS_JOB',`A direct visual_measure has at most ${MEASURE_FOREGROUND_MAX_MS} ms; submit a longer one with visual_job action:"submit", measure:{...}`,'recoverable');
  const file=await fs.realpath(path.resolve(given)).catch(error=>{throw new VisualError('SOURCE_NOT_FOUND',error?.code==='ENOENT'?'The file does not exist':`The file cannot be resolved: ${error?.message??error}`,'recoverable');});
  const before=await fs.stat(file);
  if(!before.isFile())throw new VisualError('INVALID_SOURCE','visual_measure needs a regular file','recoverable');
  const started=Date.now(),deadline=started+budgetMs;
  const cutShort=[],failed=[];
  // What each pass may spend of what is left: later passes are not starved by an earlier slow one, and a pass that finishes early hands its time on.
  const SHARE={hash:0.1,probe:0.2,packets:0.34,audio:0.5,video:1};
  const budgetOf=stage=>{const left=Math.max(0,deadline-Date.now());return stageBudget?stageBudget(stage,left):Math.floor(left*SHARE[stage]);};
  // One pass: its output whole, or why there is none. A pass cut short is never read.
  async function pass(stage,executable,args,options={}){
    const budget=budgetOf(stage);
    const refuse=(status,reason)=>{(status==='cut_short'?cutShort:failed).push(stage);return {status,reason,budget_ms:budget};};
    if(budget<1)return refuse('cut_short','no budget left');
    const command=measureCommand(executable,args,file,{budgetMs:budget});
    try{
      const out=await runProcess(command.executable,command.args,{signal,timeoutMs:budget,maxDeadlineMs:MEASURE_JOB_MAX_MS,maxStderr:STDERR_BUDGET,cwd:'/',...options});
      if(out.stderr.length>=STDERR_BUDGET)return refuse('cut_short','its log exceeded the output budget');
      return {status:'measured',stderr:out.stderr,stdout:out.stdout,budget_ms:budget};
    }catch(error){
      if(FAST_FAIL.has(error?.code))throw error;
      if(error?.code==='WORKER_TIMEOUT')return refuse('cut_short','budget exhausted');
      if(error?.code==='WORKER_OUTPUT_LIMIT')return refuse('cut_short','output budget exhausted');
      return refuse('failed',String(error?.details?.stderr??error?.message??error).slice(-300));
    }
  }
  const unmeasured=(run,method)=>leaf(null,method,run.status,{...(run.reason?{reason:run.reason}:{}),...(run.status==='cut_short'?{budget_ms:run.budget_ms}:{})});
  const hash=await sha256(file,{signal,budgetMs:budgetOf('hash')});
  if(hash===null)cutShort.push('hash');
  const fileReport={path:file,bytes:leaf(before.size,'fstat st_size'),sha256:hash===null?leaf(null,'sha256 of the file bytes','cut_short'):leaf(hash,'sha256 of the file bytes')};
  const resources={ffmpeg_nice:19,ffmpeg_threads_max:THREADS,gpu:'none: sandbox has no devices and no hardware acceleration is requested',network:'none: sandbox unshared',budget_ms:budgetMs};
  const finish=result=>{
    const verification=evaluateLimits(limits,result);
    const answer={...result,...(verification?{verification}:{})};
    if(JSON.stringify(answer).length>RESULT_BUDGET)for(const group of [answer.audio?.silence,answer.video?.black,answer.video?.frozen])if(group?.value?.ranges?.length){group.value={...group.value,ranges:group.value.ranges.slice(0,4),ranges_omitted:group.value.ranges_total-Math.min(4,group.value.ranges.length)};}
    return answer;
  };
  const probed=await pass('probe','/usr/bin/ffprobe',['-v','error','-threads','1','-protocol_whitelist','file,pipe','-show_streams','-show_format','-of','json',file],{maxOutput:2_000_000});
  let raw;
  if(probed.status==='measured'){try{raw=JSON.parse(probed.stdout.toString()||'{}');}catch{raw=null;}}
  if(!raw?.streams?.length){
    const cut=probed.status==='cut_short';
    return finish({tool:'visual_measure',measured:false,complete:false,model_involved:false,reason:cut?'the probe was cut short':'it is not an audio or video file ffprobe can read',...(cut?{cut_short:['probe']}:{}),file:fileReport,resources});
  }
  const streams=raw.streams;
  const firstVideo=streams.find(s=>s.codec_type==='video'&&s.disposition?.attached_pic!==1),firstAudio=streams.find(s=>s.codec_type==='audio');
  const measuredStreams=[firstVideo,firstAudio].filter(Boolean);
  const timebases=new Map(measuredStreams.map(s=>[s.index,rational(s.time_base)]));

  // Every packet, read but not decoded: the count, the timestamps and the alignment all come from here.
  const tallies=new Map(measuredStreams.map(s=>[s.index,packetTally()])),ptsBudget={left:PTS_BUDGET};
  const packetRun=await pass('packets','/usr/bin/ffprobe',['-v','error','-threads','1','-protocol_whitelist','file,pipe','-show_entries','packet=stream_index,pts,dts,duration,flags','-of','csv=p=0',file],{onStdout:lines(line=>{
    const [index,pts,dts,duration,flags]=line.split(',');
    tallies.get(Number(index))?.add({pts:tick(pts),dts:tick(dts),duration:tick(duration),flags},ptsBudget);
  })});
  const packetReports=new Map(packetRun.status==='measured'?measuredStreams.map(s=>[s.index,tallies.get(s.index).report(timebases.get(s.index)??0)]):[]);
  const PACKET='ffprobe -show_entries packet: ';
  const fromPackets=(s,read,method,digits)=>{
    const report=packetReports.get(s.index);
    if(!report)return unmeasured(packetRun,PACKET+method);
    const value=read(report);
    return value===null?leaf(null,PACKET+method,'cut_short',{reason:'packet budget exhausted'}):leaf(digits===undefined?value:round(value,digits),PACKET+method);
  };
  const streamReport=s=>{
    const isVideo=s===firstVideo,declared=s.nb_frames===undefined||s.nb_frames==='N/A'?null:finite(s.nb_frames);
    return {
      index:s.index,type:s.codec_type,
      codec:leaf(s.codec_name??null,'ffprobe stream.codec_name'),
      timebase:leaf(s.time_base??null,'ffprobe stream.time_base'),
      duration_s:finite(s.duration)===null?leaf(null,'ffprobe stream.duration (header)','not_declared'):leaf(finite(s.duration),'ffprobe stream.duration (header)'),
      duration_by_packets_s:fromPackets(s,r=>r.span_s,'last pts+duration minus first pts, discard-flagged packets excluded',4),
      frame_count:fromPackets(s,r=>r.frames,'packets counted, discard-flagged packets excluded'),
      packets_read:fromPackets(s,r=>r.packets,'packets counted'),
      discard_flagged_packets:fromPackets(s,r=>r.discard_flagged_packets,'packets with the D flag counted'),
      declared_frame_count:declared===null?leaf(null,'ffprobe stream.nb_frames (header, not counted)','not_declared'):leaf(declared,'ffprobe stream.nb_frames (header, not counted)'),
      ...(isVideo?{
        width:leaf(finite(s.width),'ffprobe stream.width'),height:leaf(finite(s.height),'ffprobe stream.height'),
        fps_declared:leaf(round(rational(s.avg_frame_rate)),'ffprobe stream.avg_frame_rate (header)'),
        fps_measured:fromPackets(s,r=>r.measured_frames_per_s,'(frames-1) over presentation span',3),
      }:{sample_rate:leaf(finite(s.sample_rate),'ffprobe stream.sample_rate'),channels:leaf(finite(s.channels),'ffprobe stream.channels')}),
      timestamps:{
        dts_monotonic:fromPackets(s,r=>r.dts_monotonic,'each dts strictly above the last, in read order; a missing dts fails it'),
        dts_non_increasing_count:fromPackets(s,r=>r.dts_non_increasing_count,'dts not above the last, counted'),
        largest_dts_gap_ms:fromPackets(s,r=>r.largest_dts_gap_ms,'largest step between adjacent dts',3),
        dts_exceeds_pts_count:fromPackets(s,r=>r.dts_exceeds_pts_count,'packets with dts > pts, counted'),
        pts_monotonic_in_decode_order:fromPackets(s,r=>r.pts_monotonic_in_decode_order,'each pts not below the last, in read order; false is normal with B-frames'),
        pts_reordered_packets:fromPackets(s,r=>r.pts_reordered_packets,'pts below the last in read order, counted'),
        pts_duplicates:fromPackets(s,r=>r.pts_duplicates,'equal pts after sorting into presentation order, counted'),
        largest_pts_gap_ms:fromPackets(s,r=>r.largest_pts_gap_ms,'largest step between pts sorted into presentation order',3),
        missing:fromPackets(s,r=>r.missing_pts+r.missing_dts,'packets with no pts or no dts, counted'),
      },
    };
  };
  const reports=measuredStreams.map(streamReport);
  const others=streams.filter(s=>!measuredStreams.includes(s));
  const all=[...packetReports.values()];
  const across=(read,method)=>packetRun.status==='measured'&&all.length?leaf(read(),`derived from ${PACKET}${method}`):unmeasured(packetRun,`derived from ${PACKET}${method}`);
  const timestamps={
    scope:'first video and first audio stream',
    dts_monotonic:across(()=>all.every(r=>r.dts_monotonic),'every measured stream'),
    dts_not_after_pts:across(()=>all.every(r=>r.dts_exceeds_pts_count===0),'no dts > pts in any measured stream'),
    largest_pts_gap_ms:all.some(r=>r.largest_pts_gap_ms===null)?leaf(null,`derived from ${PACKET}largest of any measured stream`,'cut_short',{reason:'packet budget exhausted'}):across(()=>round(Math.max(...all.map(r=>r.largest_pts_gap_ms)),3),'largest of any measured stream'),
  };
  const STARTS='first pts, audio minus video, discard-flagged packets excluded',ENDS='duration by packets, audio minus video';
  let av;
  if(!firstVideo||!firstAudio)av={start_offset_ms:leaf(null,PACKET+STARTS,'not_applicable',{reason:'needs one video and one audio stream'}),duration_difference_ms:leaf(null,PACKET+ENDS,'not_applicable',{reason:'needs one video and one audio stream'})};
  else if(packetRun.status!=='measured')av={start_offset_ms:unmeasured(packetRun,PACKET+STARTS),duration_difference_ms:unmeasured(packetRun,PACKET+ENDS)};
  else{
    const v=packetReports.get(firstVideo.index),a=packetReports.get(firstAudio.index);
    const measure=(left,right,method)=>left===null||right===null?leaf(null,PACKET+method,'not_applicable',{reason:'a stream has no timed packets'}):leaf(round((left-right)*1000,3),PACKET+method);
    av={start_offset_ms:measure(a.first_pts_s,v.first_pts_s,STARTS),duration_difference_ms:measure(a.span_s,v.span_s,ENDS)};
  }

  let audio={status:'not_applicable',reason:'no audio stream'};
  if(firstAudio){
    let peak=0,clipped=0,samples=0,odd=Buffer.alloc(0);
    const count=chunk=>{
      const bytes=odd.length?Buffer.concat([odd,chunk]):chunk,usable=bytes.length-bytes.length%4;
      odd=bytes.subarray(usable);
      const aligned=bytes.byteOffset%4===0?bytes:Buffer.from(bytes);
      const view=new Float32Array(aligned.buffer,aligned.byteOffset,usable/4);
      samples+=view.length;
      for(let i=0;i<view.length;i++){const x=Math.abs(view[i]);if(x>peak)peak=x;if(x>=CLIP_ABS)clipped++;}
    };
    const graph=`ebur128=peak=true:framelog=quiet,silencedetect=n=${silenceDb}dB:d=${silenceMin}`;
    const run=await pass('audio','/usr/bin/ffmpeg',['-hide_banner','-nostdin','-nostats','-v','level+info','-threads','1','-protocol_whitelist','file,pipe','-i',file,'-map',`0:${firstAudio.index}`,'-vn','-sn','-dn','-filter_threads','1','-filter:a',graph,'-f','null','-','-map',`0:${firstAudio.index}`,'-c:a','pcm_f32le','-f','f32le','pipe:1'],{onStdout:count});
    const EBU='ffmpeg ebur128=peak=true summary, reported to 0.1',CLIP='ffmpeg decoded PCM (pcm_f32le, all channels): samples with |x| >= 32767/32768 counted',PEAK='ffmpeg decoded PCM (pcm_f32le, all channels): largest |x|',SILENCE=`ffmpeg silencedetect n=${silenceDb}dB d=${silenceMin}, all channels silent`;
    if(run.status!=='measured'){
      audio={stream_index:firstAudio.index,integrated_lufs:unmeasured(run,EBU),loudness_range_lu:unmeasured(run,EBU),true_peak_dbfs:unmeasured(run,EBU),sample_peak_dbfs:unmeasured(run,PEAK),clipped_samples:unmeasured(run,CLIP),silence:unmeasured(run,SILENCE),decode_errors:unmeasured(run,'ffmpeg log lines at error level, counted')};
    }else{
      const errors=errorsIn(run.stderr),status=errors?'decode_errors':'measured',summary=ebur128(run.stderr);
      if(errors)failed.push('audio');
      const fromSummary=value=>summary?value===null?leaf(null,EBU,errors?'decode_errors':'no_signal'):leaf(value,EBU,status):leaf(null,EBU,'failed',{reason:'ffmpeg printed no ebur128 summary'});
      if(!summary&&!errors)failed.push('audio');
      const rows=logRanges(run.stderr,'silencedetect','silence_start','silence_end');
      audio={stream_index:firstAudio.index,
        integrated_lufs:fromSummary(summary?.integrated??null),loudness_range_lu:fromSummary(summary?.range??null),true_peak_dbfs:fromSummary(summary?.peak??null),
        sample_peak_dbfs:peak>0?leaf(round(20*Math.log10(peak),2),PEAK,status):leaf(null,PEAK,errors?status:'no_signal',{samples_read:samples}),
        clipped_samples:leaf(clipped,CLIP,status,{samples_read:samples}),
        silence:leaf(rangesOf(rows,{openEnd:packetReports.get(firstAudio.index)?.end_s??finite(firstAudio.duration)}),SILENCE,status),
        decode_errors:leaf(errors,'ffmpeg log lines at error level, counted'),
      };
    }
  }
  const otherAudio=streams.filter(s=>s.codec_type==='audio'&&s!==firstAudio).map(s=>s.index);

  let video={status:'not_applicable',reason:'no video stream'};
  if(firstVideo){
    const BLACK=`ffmpeg blackdetect d=${blackMin} pix_th=0.10 pic_th=0.98`,FROZEN=`ffmpeg freezedetect n=${freezeDb}dB d=${freezeMin}`,SCENE=`ffmpeg select gt(scene,${scene??'threshold'}) with showinfo`;
    const graph=[`blackdetect=d=${blackMin}:pix_th=0.10:pic_th=0.98`,`freezedetect=n=${freezeDb}dB:d=${freezeMin}`,...(scene===undefined?[]:[`select='gt(scene,${scene})'`,'showinfo'])].join(',');
    const run=await pass('video','/usr/bin/ffmpeg',['-hide_banner','-nostdin','-nostats','-v','level+info','-threads',String(THREADS),'-protocol_whitelist','file,pipe','-i',file,'-map',`0:${firstVideo.index}`,'-an','-sn','-dn','-filter_threads','1','-fps_mode','passthrough','-filter:v',graph,'-f','null','-'],{maxOutput:65536});
    const notAsked=leaf(null,'ffmpeg select gt(scene,threshold), only with scene_threshold','not_requested');
    if(run.status!=='measured')video={stream_index:firstVideo.index,black:unmeasured(run,BLACK),frozen:unmeasured(run,FROZEN),scene_cuts:scene===undefined?notAsked:unmeasured(run,SCENE),decode_errors:unmeasured(run,'ffmpeg log lines at error level, counted')};
    else{
      const errors=errorsIn(run.stderr),status=errors?'decode_errors':'measured';
      if(errors)failed.push('video');
      const blackRows=[...run.stderr.matchAll(prefixed('blackdetect',`black_start:${NUM} black_end:${NUM}`))].map(m=>({start_s:Number(m[1]),end_s:Number(m[2])}));
      const frozenRows=logRanges(run.stderr,'freezedetect','lavfi\\.freezedetect\\.freeze_start','lavfi\\.freezedetect\\.freeze_end');
      const eof=packetReports.get(firstVideo.index)?.end_s??finite(firstVideo.duration)??finite(raw.format?.duration);
      const cuts=[...run.stderr.matchAll(prefixed('Parsed_showinfo_\\d+',`n:\\s*\\d+\\s+pts:\\s*-?\\d+\\s+pts_time:${NUM}`))].map(m=>Number(m[1]));
      video={stream_index:firstVideo.index,black:leaf(rangesOf(blackRows),BLACK,status),frozen:leaf(rangesOf(frozenRows,{openEnd:eof}),FROZEN,status),
        scene_cuts:scene===undefined?notAsked:leaf({count:cuts.length,threshold:scene,times_s:cuts.slice(0,SCENE_ROWS).map(t=>round(t)),times_omitted:Math.max(0,cuts.length-SCENE_ROWS)},SCENE,status),
        decode_errors:leaf(errors,'ffmpeg log lines at error level, counted')};
    }
  }
  checkAbort(signal);
  const after=await fs.stat(file);
  if(after.size!==before.size||after.mtimeMs!==before.mtimeMs||after.ino!==before.ino)throw new VisualError('SOURCE_CHANGED','The file changed while it was measured; these values describe no single version of it','recoverable');
  const unfinished=[...new Set(cutShort)];
  return finish({
    tool:'visual_measure',measured:true,complete:!unfinished.length&&!failed.length,model_involved:false,
    ...(unfinished.length?{cut_short:unfinished,continue:'A cut-short measure is null, not partial. Submit again with visual_job action:"submit", measure:{...} and a larger timeout_ms.'}:{}),
    ...(failed.length?{failed:[...new Set(failed)]}:{}),
    file:fileReport,
    container:{format:leaf(raw.format?.format_name??null,'ffprobe format.format_name'),duration_s:finite(raw.format?.duration)===null?leaf(null,'ffprobe format.duration (header)','not_declared'):leaf(finite(raw.format.duration),'ffprobe format.duration (header)'),start_time_s:finite(raw.format?.start_time)===null?leaf(null,'ffprobe format.start_time (header)','not_declared'):leaf(finite(raw.format.start_time),'ffprobe format.start_time (header)')},
    streams:reports,
    ...(others.length?{other_streams:others.slice(0,OTHER_STREAM_ROWS).map(s=>({index:s.index,type:s.codec_type??null,codec:leaf(s.codec_name??null,'ffprobe stream.codec_name'),status:'not_measured'})),other_streams_omitted:Math.max(0,others.length-OTHER_STREAM_ROWS)}:{}),
    timestamps,
    av_alignment:{statement:STATEMENT,...av},
    audio,video,
    ...(otherAudio.length?{unmeasured_audio_streams:otherAudio}:{}),
    limitations:['Measured values only: no model saw or heard this file, and nothing here judges quality.','Loudness and true peak are as ebur128 prints them, to 0.1.'],
    resources:{...resources,process_nice:os.getPriority(),elapsed_ms:Date.now()-started},
  });
}
