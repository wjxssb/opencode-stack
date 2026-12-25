import fs from 'node:fs/promises';
import path from 'node:path';
import {id, VisualError, checkAbort} from '../../core/contracts.js';
import {aimOf, aimedRegion, placed} from '../../aim.js';

// showinfo stderr kept per decode: one line per selected frame must fit (see the decode below).
const DETAIL_STDERR = 2*1024*1024;
/** Pixels of one source-native detail picture (a whole frame or a region): the bound every source once had. */
export const DETAIL_PIXELS = 16_000_000;
const invalid = message => new VisualError('INVALID_MEDIA_SELECTION', message);
export function mediaDetailRequest(spec, {maxFrames, maxDecode, maxDuration}) {
  const modes = ['frame_indices', 'frame_range', 'timestamps_ms', 'time_range'].filter(k => spec[k] !== undefined);
  if (modes.length > 1) throw invalid('Use one frame_indices, frame_range, timestamps_ms or time_range selector');
  const regions = spec.regions ?? [];
  if (!Array.isArray(regions) || regions.length > 8 || regions.some(b => !b || Object.keys(b).some(k => !['x','y','width','height','cell','area','label'].includes(k)) || (aimOf(b), !placed(b) && (!['x','y','width','height'].every(k => Number.isSafeInteger(b[k])) || b.x < 0 || b.y < 0 || b.width < 1 || b.height < 1)))) throw invalid('Media regions are at most eight integer rectangles in original source display pixels');
  if (!modes.length && !regions.length) return null;
  const mode = modes[0] ?? 'frame_indices';
  let indices, times, range, start = 0, end = maxDuration;
  if (mode === 'frame_indices') indices = spec.frame_indices ?? [0];
  if (mode === 'frame_range') {
    const r = spec.frame_range;
    if (!r || Object.keys(r).some(k => !['start','end','step'].includes(k)) || !Number.isSafeInteger(r.start) || !Number.isSafeInteger(r.end) || r.start < 0 || r.end <= r.start || !Number.isSafeInteger(r.step ?? 1) || (r.step ?? 1) < 1 || r.end > maxDecode) throw invalid('frame_range is a half-open native frame range {start,end,step?} within max_decode_frames');
    indices = Array.from({length: Math.ceil((r.end-r.start)/(r.step ?? 1))}, (_,i) => r.start+i*(r.step ?? 1));
  }
  if (indices && (!Array.isArray(indices) || !indices.length || (mode==='frame_indices' && indices.length > 240) || indices.some(n => !Number.isSafeInteger(n) || n < 0 || n >= maxDecode) || new Set(indices).size !== indices.length)) throw invalid('frame_indices must be 1..240 distinct zero-based native indices below max_decode_frames');
  if (mode === 'timestamps_ms') {
    times = spec.timestamps_ms;
    if (!Array.isArray(times) || !times.length || times.length > 240 || times.some(n => !Number.isFinite(n) || n < 0) || new Set(times).size !== times.length) throw invalid('timestamps_ms must be 1..240 distinct nonnegative source-relative timestamps');
    times = [...times].sort((a,b)=>a-b); start=times[0]; end=times.at(-1);
    if (end-start > maxDuration) throw invalid('Requested timestamp span exceeds max_duration_ms; split into bounded intervals');
  }
  if (mode === 'time_range') {
    range=spec.time_range;
    if (!range || Object.keys(range).some(k => !['start_ms','end_ms','step_ms'].includes(k)) || !Number.isFinite(range.start_ms) || !Number.isFinite(range.end_ms) || range.start_ms < 0 || range.end_ms <= range.start_ms || range.end_ms-range.start_ms > maxDuration || (range.step_ms !== undefined && (!Number.isFinite(range.step_ms) || range.step_ms <= 0))) throw invalid('time_range is a bounded half-open source-relative interval {start_ms,end_ms,step_ms?}');
    start=range.start_ms; end=range.end_ms;
  }
  return {mode, indices: indices && [...indices].sort((a,b)=>a-b), frame_range:spec.frame_range, times, range, regions, start, end, capacity: Math.floor(maxFrames/Math.max(1,regions.length))};
}

/** Source-native detail selection shares the existing capture process/store budgets. */
export async function captureMediaDetail(request, {spec, probe, timeline, sourcePath, temp, command, artifact, probeArgs, ffArgs, worker, maxDecode, maxDuration, signal, progress, resources}) {
  const fail = (code,message,details) => {throw new VisualError(code,message,'recoverable',details);};
  if (!request.capacity) fail('MEDIA_FRAME_BUDGET','Requested regions exceed max_frames; reduce regions or increase within the existing frame budget');
  const aimed = request.regions.map(b => aimedRegion(b, probe.display_width, probe.display_height));
  request.regions = aimed.map(a => a.region);
  for (const b of request.regions) if (b.x+b.width > probe.display_width || b.y+b.height > probe.display_height) throw invalid('Media region lies outside original source display pixels');
  // A source larger than this is observed (overview frames), but its native pixels come in regions: one lossless PNG
  // of the whole picture would pass the store's 16 MiB artifact limit.
  const pictures = request.regions.length ? request.regions : [{width: probe.display_width, height: probe.display_height}];
  if (pictures.some(b => b.width*b.height > DETAIL_PIXELS)) fail('MEDIA_DETAIL_PIXEL_BUDGET', `A source-native picture is at most ${DETAIL_PIXELS/1e6} million pixels; this source is ${probe.display_width}×${probe.display_height}. Request regions of it (an area, x,y,width,height or a grid cell), each at most that size.`, {source_width: probe.display_width, source_height: probe.display_height, max_pixels: DETAIL_PIXELS});
  if (probe.duration_ms !== null && request.start >= probe.duration_ms) throw invalid('Requested time is outside the source duration');
  if (probe.duration_ms !== null && ((request.range && request.end > probe.duration_ms) || request.times?.some(t=>t >= probe.duration_ms))) throw invalid('Requested interval/timestamp exceeds the source duration; narrow the request');
  const timed = !request.indices;
  // Probe from the preceding seek boundary, then filter by actual native PTS.
  // Seeking does not establish an absolute frame ordinal: only prefix probes do.
  const tail = request.times ? Math.max(100, 2000/Math.max(1,probe.fps ?? 25)) : 0;
  const end = timed ? Math.min(request.end+tail, request.start+maxDuration, probe.duration_ms ?? Infinity) : maxDuration;
  const offset = probe.start_pts_ms;
  const sourceTimebase=probe.timebase?.match(/^(\d+)\/(\d+)$/);
  if(!sourceTimebase || !Number(sourceTimebase[1]) || !Number(sourceTimebase[2]))fail('MEDIA_TIMEBASE_UNAVAILABLE','Source-native selection requires an actual stream timebase');
  await progress({phase:'source-detail-timestamps',source_kind:'media'});
  // ffprobe interval arguments round to microseconds. Probe one millisecond past
  // the boundary, then apply the exact requested predicate to native integer PTS.
  const raw = JSON.parse((await command('/usr/bin/ffprobe', [...probeArgs,'-select_streams',String(probe.video_stream_index),'-read_intervals',`${timed ? (offset+request.start)/1000 : ''}%${timed ? (offset+end+1)/1000 : '+'+maxDuration/1000}`,'-show_frames','-show_entries','frame=best_effort_timestamp,pts',sourcePath],{stage:'detail timestamps',maxOutput:2*1024*1024})).stdout);
  const all = (raw.frames ?? []).map((f,i) => {
    const ticks=Number(f.best_effort_timestamp ?? f.pts);
    if (!Number.isSafeInteger(ticks)) fail('MEDIA_PTS_UNAVAILABLE','Source-native selection requires actual integer frame timestamps; no FPS inference is used');
    const pts=ticks*1000*Number(sourceTimebase[1])/Number(sourceTimebase[2]);
    return {index:timed ? null : i, ticks, pts, t_ms:pts-offset};
  });
  if (!all.length) fail('MEDIA_NO_FRAMES','Requested interval contains no native decoded frame');
  if (all.some((f,i)=>i && f.pts < all[i-1].pts)) fail('MEDIA_PTS_ORDER','Detail timestamps are not monotonic');
  const eligible = (timed ? all.filter(f=>f.t_ms >= request.start && f.t_ms < end) : all).slice(0,maxDecode);
  let selected, missed=[];
  if (request.indices) {
    selected=request.indices.map(i=>all[i]).filter(Boolean);
    missed=request.indices.filter(i=>!all[i]);
  } else if (request.times) {
    const chosen=new Map();
    for (const time of request.times) {
      const f=eligible.find(f=>f.t_ms >= time);
      if (!f) missed.push(time);
      else {const row=chosen.get(f.pts) ?? {...f,requested_timestamps_ms:[]};row.requested_timestamps_ms.push(time);chosen.set(f.pts,row);}
    }
    selected=[...chosen.values()];
  } else {
    selected=eligible;
    if (request.range.step_ms !== undefined) {
      let next=request.start; selected=eligible.filter(f=>{if(f.t_ms < next)return false;next=f.t_ms+request.range.step_ms;return true;});
    }
  }
  const wanted=selected.length;
  selected=selected.slice(0,request.capacity);
  if (!selected.length) fail('MEDIA_SELECTION_EMPTY','No requested frame is available within the source and decode budgets');
  const regions=request.regions.length ? request.regions : [null], aims=aimed.map(a => a.aim);
  const requested={...(request.frame_range?{frame_range:request.frame_range}:request.indices?{frame_indices:request.indices}:{}),...(request.times?{timestamps_ms:request.times}:{}),...(request.range?{time_range:request.range}:{}),regions:request.regions};
  timeline.metrics.media.coverage={mode:request.mode,requested,planned_native_frames:selected.length,captured_images:0,captured_timestamps_ms:[],all_requested_frames_captured:false,all_native_frames_in_requested_interval:false,model_reviewed:'NOT_ASSESSED',status:'CAPTURING'};
  const filter=timed ? selected.map(f=>`eq(pts\\,${f.ticks})`).join('+') : selected.map(f=>`eq(n\\,${f.index})`).join('+');
  for (let r=0;r<regions.length;r++) {
    checkAbort(signal); await progress({phase:'source-detail-decode',source_kind:'media',region:r});
    const b=regions[r], pattern=path.join(temp,`detail-${r}-%04d.png`);
    const decoded=await command('/usr/bin/ffmpeg',[...ffArgs,'-loglevel','info',...(timed && request.start > 0 ? ['-ss',String(request.start/1000)] : []),'-copyts','-i',sourcePath,'-map',`0:${probe.video_stream_index}`,'-an','-sn','-dn','-vf',`settb=expr=${probe.timebase},select='${filter}',format=rgba${b ? `,crop=${b.width}:${b.height}:${b.x}:${b.y}:exact=1` : ''},showinfo`,'-fps_mode','passthrough','-threads:v','1','-frames:v',String(selected.length),'-c:v','png','-f','image2',pattern],{stage:'source detail decode',maxOutput:2*1024*1024,
      // showinfo reports every selected frame's PTS on stderr; the default 4000-character capture held ~10 frames, so
      // any larger time_range failed MEDIA_FRAME_SELECTION_MISMATCH (2026-10-17, a window at 7:00 of a 10-minute recording).
      maxStderr:DETAIL_STDERR});
    const timebase=decoded.stderr.match(/config in time_base:\s*(\d+)\/(\d+)/);
    const ticks=timebase ? [...decoded.stderr.matchAll(/Parsed_showinfo[^\n]*\bn:\s*\d+[^\n]*\bpts:\s*(-?\d+)/g)].map(m=>Number(m[1])) : [];
    const actual=ticks.map(n=>n*1000*Number(timebase[1])/Number(timebase[2]));
    const files=(await fs.readdir(temp)).filter(n=>n.startsWith(`detail-${r}-`) && n.endsWith('.png')).sort();
    const timebaseMatches=Boolean(timebase) && BigInt(timebase[1])*BigInt(sourceTimebase[2])===BigInt(timebase[2])*BigInt(sourceTimebase[1]);
    const ptsMismatched=ticks.filter((n,i)=>n!==selected[i]?.ticks).length;
    // Counts only, never the stderr text (paths, size): enough to tell a short capture from a wrong decode. 2026-10-17
    // (r2-video, production): this failed with details {} and the model fell back to ffmpeg in a shell.
    if (files.length!==selected.length || actual.length!==selected.length || !timebaseMatches || ptsMismatched) fail('MEDIA_FRAME_SELECTION_MISMATCH','Actual decoded PNG count, integer PTS or timebase did not match the requested source frame binding',
      {region:r,expected:selected.length,decoded_png:files.length,decoded_pts:actual.length,pts_mismatched:ptsMismatched,timebase_found:Boolean(timebase),timebase_matches:timebaseMatches,stderr_capture_full:decoded.stderr.length>=DETAIL_STDERR});
    const sizes=JSON.parse((await command('/usr/bin/python3',[worker],{input:JSON.stringify({operation:'dimensions',paths:files.map(n=>path.join(temp,n))}),readOnly:[path.dirname(worker)],stage:'detail dimensions'})).stdout);
    for(let i=0;i<files.length;i++) {
      checkAbort(signal);const f=selected[i], ref=await artifact(await fs.readFile(path.join(temp,files[i])),'image/png');
      const frame={id:id('fr'),t_ms:f.t_ms,source_pts_ms:actual[i],source_frame_index:f.index,artifact:ref,width:sizes[i].width,height:sizes[i].height,source_width:probe.display_width,source_height:probe.display_height,capture_mode:'media_source_detail',sampling_reasons:['explicit_model_selection'],...(b?{bbox:b,coordinate_space:'source-display-pixels'}:{})};
      timeline.frames.push(frame);
      timeline.metrics.media.coverage.captured_images=timeline.frames.length;
      timeline.metrics.media.coverage.captured_timestamps_ms.push(actual[i]);
      timeline.evidence.push({id:id('ve'),timeline_id:timeline.id,t_ms:f.t_ms,frame_id:frame.id,artifact:ref,confidence:1,method:b?'source-native-media-region':'source-native-media-frame',source_sha256:timeline.source.sha256,source_frame_index:f.index,source_pts_ms:actual[i],...(f.requested_timestamps_ms?{requested_timestamps_ms:f.requested_timestamps_ms}:{}),...(b?{bbox:b,coordinate_space:'source-display-pixels'}:{}),...(aims[r]?{aim:aims[r]}:{}),render:{method:'source-decode-before-crop',native_width:probe.display_width,native_height:probe.display_height,output_width:sizes[i].width,output_height:sizes[i].height,encoding:'lossless-png'}});
    }
  }
  // Region batches are decoded independently but the timeline contract is chronological.
  timeline.frames.sort((a,b)=>a.t_ms-b.t_ms);
  timeline.evidence.sort((a,b)=>a.t_ms-b.t_ms);
  const omitted=Math.max(0,wanted-selected.length)+missed.length;
  const decodeOmitted=timed ? Math.max(0,all.filter(f=>f.t_ms>=request.start&&f.t_ms<end).length-maxDecode) : 0;
  const exhaustive=request.mode==='time_range' && request.range.step_ms===undefined && !omitted && !decodeOmitted;
  const coverage={mode:request.mode,coordinate_space:'source-display-pixels',requested,source_relative_interval_ms:timed?[request.start,end]:[0,maxDuration],native_frames_considered:eligible.length,selected_native_frames:selected.length,stored_images:timeline.frames.length,selected_frame_indices:selected.map(f=>f.index),selected_timestamps_ms:selected.map(f=>f.t_ms),missing_requested:missed.slice(0,24),missing_requested_count:missed.length,omitted_requested_frames:omitted,decode_budget_omitted:decodeOmitted,all_requested_frames_captured:!omitted&&!decodeOmitted,all_native_frames_in_requested_interval:exhaustive,absolute_frame_indices:!timed,model_reviewed:'NOT_ASSESSED',unobserved_source_intervals:'OUTSIDE_REQUEST_NOT_ASSESSED',status:omitted||decodeOmitted?'PARTIAL':'COMPLETE'};
  if(omitted || decodeOmitted)timeline.warnings.push({code:'MEDIA_DETAIL_COVERAGE_PARTIAL',message:'Requested frame coverage is bounded; request a smaller next interval.',omitted_requested_frames:omitted,decode_budget_omitted:decodeOmitted});
  if(request.regions.length>1)timeline.warnings.push({code:'MULTI_REGION_TEMPORAL_NOT_ASSESSED',message:'Different source regions are distinct spatial views; cross-region pixel differences do not establish temporal motion.'});
  timeline.metrics.media={...timeline.metrics.media,status:omitted||decodeOmitted?'degraded':'complete',method:'explicit_native_pts_source_detail',coverage,worker_resources:resources,limitations:['Captured PNGs are source-native pixels; capture does not prove model review.','Time selections bind actual PTS; absolute frame ordinals are unknown after seeking.','Timestamp selectors choose the first native frame at or after each requested time.']};
  timeline.end_time=new Date().toISOString();return timeline;
}
