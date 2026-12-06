// visual_listen: hear a local audio or video file over time — tones (with pitch), other sound (speech, music, noise),
// silences and levels — without a shell. 2026-10-18 audit (S2): a read-only subagent handed an audio file had no
// way at all to perceive it (shell/ffmpeg denied, visual timelines carry no audio, read refuses binary). Decoding
// runs in the same sandbox as the media adapter; the segmentation is the one browser_watch scan uses in the page.
import fs from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { createHash } from 'node:crypto';
import path from 'node:path';
import { VisualError, checkAbort } from '../../core/contracts.js';
import { runProcess, sandboxCommand } from '../../core/process.js';
import { audioSegments } from '../../browser/watch.js';

export const LISTEN_MAX_MS = 20 * 60 * 1000;
const RATE = 16000;
const SEGMENT_ROWS = 200;
const PCM_BUDGET = LISTEN_MAX_MS / 1000 * RATE * 4;

function sandboxed(executable, args, file) {
  return sandboxCommand('/usr/bin/prlimit', ['--as=1073741824', '--cpu=90', '--fsize=0', '--nofile=128', '--', executable, ...args],
    { readOnly: [file, '/etc/alternatives', '/etc/ld.so.cache'] });
}

// The content hash anchors what was heard: a path under /tmp or Downloads can vanish or be overwritten, while the
// hash still matches the bytes Trace keeps (media_files) and any archived copy.
async function fileSha256(file, signal) {
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(file, { signal })) hash.update(chunk);
  return hash.digest('hex');
}

const clock = (ms) => `${Math.floor(ms / 60000)}:${((ms % 60000) / 1000).toFixed(1).padStart(4, '0')}`;

/** Mechanical per-channel PCM measurements in a source-relative half-open interval. */
export async function listenMedia(input, { signal } = {}) {
  checkAbort(signal);
  const given = input?.path ?? input?.source;
  if (typeof given !== 'string' || !given.trim()) throw new VisualError('SOURCE_REQUIRED', 'visual_listen needs path: a local audio or video file');
  const file = await fs.realpath(path.resolve(given)).catch(error=>{throw new VisualError('SOURCE_NOT_FOUND',error?.code==='ENOENT'?'The file does not exist':`The file cannot be resolved: ${error?.message??error}`,'recoverable');});
  const info = await fs.stat(file);
  if (!info.isFile()) throw new VisualError('INVALID_SOURCE', 'visual_listen needs a regular file');
  const sha256 = await fileSha256(file, signal);
  const probe = sandboxed('/usr/bin/ffprobe', ['-v', 'error', '-show_streams', '-show_format', '-of', 'json', file], file);
  let probed;
  try {
    probed = JSON.parse((await runProcess(probe.executable, probe.args, { signal, timeoutMs: 20000, maxOutput: 2_000_000 })).stdout.toString() || '{}');
  } catch (error) {
    if (['CANCELLED','PARSER_SANDBOX_UNAVAILABLE','WORKER_START_FAILED','WORKER_TIMEOUT','WORKER_OUTPUT_LIMIT'].includes(error?.code)) throw error;
    return { measured: false, reason: 'it is not an audio or video file ffmpeg can read', path: file, bytes: info.size, sha256 };
  }
  const tracks = (probed.streams ?? []).filter((s) => s.codec_type === 'audio');
  if(input.stream_index!==undefined&&(!Number.isInteger(input.stream_index)||input.stream_index<0||input.stream_index>255))throw new VisualError('INVALID_AUDIO_SELECTION','stream_index must be an absolute stream index 0..255');
  const stream = input.stream_index===undefined?tracks[0]:tracks.find(s=>s.index===input.stream_index);
  if(input.stream_index!==undefined&&!stream)throw new VisualError('AUDIO_STREAM_NOT_FOUND','Selected absolute audio stream is unavailable','recoverable',{available_stream_indices:tracks.map(s=>s.index)});
  const origin = Number(probed.format?.start_time ?? 0);
  if(!Number.isFinite(origin))throw new VisualError('AUDIO_PTS_UNAVAILABLE','Source media time origin is unavailable');
  const durationMs = Math.round(1000 * Number(probed.format?.duration ?? stream?.duration ?? NaN));
  if (!stream) return { measured: false, reason: 'the file has no audio stream', path: file, bytes: info.size, sha256 };
  const channels=Number(stream.channels);
  if(!Number.isInteger(channels)||channels<1)throw new VisualError('AUDIO_CHANNELS_UNAVAILABLE','Source audio channel count is unavailable');
  if(input.channel!==undefined&&(!Number.isInteger(input.channel)||input.channel<0||input.channel>=channels))throw new VisualError('INVALID_AUDIO_SELECTION','channel must name an existing zero-based source channel','recoverable',{source_channels:channels});
  if(input.channel===undefined&&channels>8)throw new VisualError('AUDIO_CHANNEL_SELECTION_REQUIRED','Select one source channel for tracks above eight channels','recoverable',{source_channels:channels});
  const selected=input.channel===undefined?Array.from({length:channels},(_,i)=>i):[input.channel];
  const rate=input.sample_rate??Number(stream.sample_rate),byteBudget=input.max_pcm_bytes??PCM_BUDGET;
  if(!Number.isInteger(rate)||rate<8000||rate>192000||!Number.isInteger(byteBudget)||byteBudget<1048576||byteBudget>PCM_BUDGET)throw new VisualError('INVALID_AUDIO_BUDGET','sample_rate must be 8000..192000 and max_pcm_bytes 1048576..76800000');
  const start=Number(input.start_ms??0),requestedEnd=input.end_ms==null?Infinity:Number(input.end_ms);
  if(!Number.isFinite(start)||start<0||requestedEnd!==Infinity&&!Number.isFinite(requestedEnd))throw new VisualError('INVALID_AUDIO_WINDOW','Audio window must use finite nonnegative source-relative milliseconds');
  const sourceEnd=Math.min(Number.isFinite(durationMs)?durationMs:Infinity,requestedEnd);
  const end = Math.min(sourceEnd, start + LISTEN_MAX_MS,start+Math.floor(byteBudget/(rate*4*selected.length)*1000));
  if (!(end > start)) throw new VisualError('EMPTY_WINDOW', 'The requested window is empty or outside the audio', 'recoverable', { duration_ms: durationMs });
  const span = Number.isFinite(end) ? end - start : LISTEN_MAX_MS;
  const filter=`atrim=start=${origin+start/1000}:end=${origin+end/1000},ashowinfo${input.channel===undefined?'':`,pan=mono|c0=c${input.channel}`},aresample=${rate}:async=1,asetpts=PTS-STARTPTS`;
  const decode = sandboxed('/usr/bin/ffmpeg', ['-hide_banner','-v', 'info', '-nostdin', '-ss', String(start / 1000),'-copyts','-i', file,'-t',String(span/1000),
    '-map', `0:${stream.index}`,'-vn','-filter_threads','1','-af',filter,'-ac', String(selected.length), '-ar', String(rate), '-f', 'f32le', 'pipe:1'], file);
  const decoded=await runProcess(decode.executable, decode.args, { signal, timeoutMs: 110000, maxOutput: byteBudget+65536, maxStderr: 12000 });
  const pcm=decoded.stdout;
  if(pcm.length%(4*selected.length)!==0)throw new VisualError('AUDIO_PCM_INVALID','Decoded PCM is not aligned to its selected channels');
  const match=/\bn:0\s+pts:\s*-?\d+\s+pts_time:(-?[0-9.eE+]+)/.exec(decoded.stderr.toString());
  if(!pcm.length)return{measured:false,reason:'no decoded audio samples in the requested source interval',path:file,bytes:info.size,sha256,requested_window_ms:[start,end],stream:{index:stream.index,channels},media_time_origin_s:origin};
  if(!match)throw new VisualError('AUDIO_PTS_UNAVAILABLE','Decoded audio has no native first presentation timestamp');
  const firstPts=Number(match[1]),actualStart=firstPts-origin;
  if(!Number.isFinite(actualStart)||actualStart<start/1000-.001||actualStart>=end/1000)throw new VisualError('AUDIO_SEEK_MISMATCH','Decoded first PTS is outside the requested source window');
  const frames=Math.min(pcm.length/(4*selected.length),Math.floor((end/1000-actualStart)*rate+.00001));
  if(frames<1)return{measured:false,reason:'the requested interval contains no complete working PCM sample',path:file,bytes:info.size,sha256,requested_window_ms:[start,end]};
  const samples=new Float32Array(pcm.buffer,pcm.byteOffset,frames*selected.length),channelResults=[],segments=[];
  let peak=0,energy=0;
  for(let c=0;c<selected.length;c++){
    const channelSamples=new Float32Array(frames);let channelPeak=0,channelEnergy=0;
    for(let i=0;i<frames;i++){const value=samples[i*selected.length+c];if(!Number.isFinite(value))throw new VisualError('AUDIO_PCM_INVALID','Decoded PCM contains nonfinite values');channelSamples[i]=value;channelPeak=Math.max(channelPeak,Math.abs(value));channelEnergy+=value*value;}
    peak=Math.max(peak,channelPeak);energy+=channelEnergy;
    const rows=audioSegments(channelSamples,rate,actualStart,.1).map(g=>({...g,channel:selected[c],from_ms:Math.max(start,Math.round(g.from*1000)),to_ms:Math.min(end,Math.round(g.to*1000))}));
    channelResults.push({source_channel:selected[c],peak_dbfs:Math.round(20*Math.log10(channelPeak+1e-12)),mean_dbfs:Math.round(10*Math.log10(channelEnergy/frames+1e-12)),segments:rows.length});segments.push(...rows);
  }
  segments.sort((a,b)=>a.from_ms-b.from_ms||a.channel-b.channel);
  const window=[Math.round(actualStart*1000),Math.min(end,Math.round((actualStart+frames/rate)*1000))];
  const unmeasured=[];
  if(window[0]>start)unmeasured.push([start,window[0]]);
  if(window[1]<sourceEnd)unmeasured.push([window[1],Number.isFinite(sourceEnd)?sourceEnd:null]);
  return {
    measured: true, path: file, bytes: info.size, sha256,
    stream: { index: stream.index, codec: stream.codec_name ?? null, channels: stream.channels ?? null, sample_rate: Number(stream.sample_rate) || null },
    available_audio_streams:tracks.map(s=>({index:s.index,channels:s.channels,sample_rate:Number(s.sample_rate)||null,start_time_s:Number.isFinite(Number(s.start_time))?Number(s.start_time):null})),unmeasured_audio_streams:tracks.filter(s=>s.index!==stream.index).map(s=>s.index),
    duration_ms: Number.isFinite(durationMs) ? durationMs : null,duration_basis:'CONTAINER_HEADER_NOT_DECODED_COVERAGE',requested_window_ms:[start,Number.isFinite(sourceEnd)?sourceEnd:null],decoded_request_window_ms:[start,end],remaining_source_interval_ms:window[1]<sourceEnd?[window[1],Number.isFinite(sourceEnd)?sourceEnd:null]:[],window_ms:window,unmeasured_requested_intervals_ms:unmeasured,source_eof:'NOT_INFERRED_FROM_HEADER',
    native_first_pts_s:firstPts,media_time_origin_s:origin,media_time_origin_basis:probed.format?.start_time===undefined?'ZERO_WITHOUT_FORMAT_START_TIME':'FORMAT_START_TIME',timestamp_basis:'NATIVE_DECODED_AUDIO_PTS_MINUS_SOURCE_ORIGIN',
    working_pcm:{format:'f32le',sample_rate:rate,source_channels:selected,mixed:false,bytes:samples.byteLength,decoded_bytes:pcm.length,byte_budget:byteBudget,timestamp_gap_padding_possible:true},channels:channelResults,
    limitations:['Mechanical PCM measurements are not semantic hearing, speech recognition or proof of absence of speech.','Working PCM may pad/trim native timestamp gaps; near-zero PCM does not prove source silence.',...(Number(stream.sample_rate)>rate?[`Resampled to ${rate} Hz; source frequency detail above ${rate/2} Hz was not measured.`]:[]),...(Number(stream.sample_rate)<rate?['Upsampling creates no additional source bandwidth.']:[]),...(selected.length<channels?['Unselected source channels were not measured.']:[]),...(end<sourceEnd?['The remaining source interval was not measured; continue from remaining_source_interval_ms.']:[])],
    peak_dbfs: samples.length ? Math.round(20 * Math.log10(peak + 1e-12)) : null,
    mean_dbfs: samples.length ? Math.round(10 * Math.log10(energy / samples.length + 1e-12)) : null,
    segments: segments.slice(0, SEGMENT_ROWS).map(({ from: _f, to: _t, ...g }) => g), segments_omitted: Math.max(0, segments.length - SEGMENT_ROWS),
  };
}

export function listenText(value) {
  if (!value.measured) return `Not acoustically measured: ${value.reason} (${value.path}, sha256 ${value.sha256}).`;
  const name = (g) => g.kind === 'silence' ? 'near-zero PCM amplitude' : g.kind === 'tone' ? `steady tone ~${g.hz} Hz, ${g.db} dBFS` : `nonsteady PCM activity, up to ${g.db} dBFS`;
  return [
    `Acoustically measured ${clock(value.window_ms[0])}–${clock(value.window_ms[1])} of ${value.path} (sha256 ${value.sha256})${value.duration_ms != null ? `, container-declared duration ${clock(value.duration_ms)} (not decoded coverage)` : ''}: ${value.stream.codec ?? 'audio'}, source ${value.stream.channels ?? '?'} ch at ${value.stream.sample_rate ?? '?'} Hz; working PCM ${value.working_pcm.sample_rate} Hz, channels ${value.working_pcm.source_channels.join(',')}, unmixed. Native first PTS ${value.native_first_pts_s}s minus media origin ${value.media_time_origin_s}s. Peak ${value.peak_dbfs} dBFS, mean ${value.mean_dbfs} dBFS. 0.1 s resolution; this is mechanical measurement, not semantic hearing or transcription.`,
    ...value.segments.map((g) => `${clock(g.from_ms)}–${clock(g.to_ms)} channel ${g.channel}: ${name(g)}`),
    ...(value.limitations??[]),
    ...(value.unmeasured_requested_intervals_ms?.length?[`Unmeasured requested/header intervals (ms): ${JSON.stringify(value.unmeasured_requested_intervals_ms)}. They establish neither silence nor EOF.`]:[]),
    value.segments_omitted ? `(${value.segments_omitted} more segments: listen again with start_ms/end_ms)` : '',
  ].filter(Boolean).join('\n');
}
