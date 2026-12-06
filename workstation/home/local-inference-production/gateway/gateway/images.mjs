// Still images enlarged before they reach the model (2026-11-30, the user: "优化视频和图像识别，要追求质量").
//
// Measured on Bonsai 2.5 27B (llama.cpp b12232, ~1000 tokens per megapixel): a dense 1920x1080 screenshot sent as it
// is takes ~2100 tokens and the model read 8 of 12 small text cells; the same image enlarged 1.5x (~4200 tokens) read
// 12 of 12. llama.cpp's --image-min-tokens would do the same inside the server, but it also applies to every video
// frame (a 6 s clip went from 2957 to 54879 tokens), so the enlarging is done here, for still images only.
//
// Method and size chosen by accuracy (the user: "准确率要最佳化"), 5 varied pictures (dense code grids, a pale low-contrast
// UI list, small text on a noisy photo-like ground, a document page) x 24 cells, three rounds (360 answers per size):
// Lanczos 14 MP 354/360 exact, 2149/2160 characters, first in every round; Lanczos 7 MP 350, 10 MP 349; 4.6 MP 115/120
// in its round; bicubic and nearest-neighbour 2x 116/120 against Lanczos's 118 at the same size; unenlarged 84/120.
// llama.cpp takes ~1000 tokens per megapixel and at most 16384 per image (~15.6 MP), so 14 MP is near the most it uses.
//
// This llama.cpp build never caches a prompt's images (text prefixes are: 5499 of 6015 tokens reused; an image: 0 every
// time), and a client sends the whole conversation each turn, so every image in it is read again on every request.
// Hence: media the model has not answered yet (after its last reply: what the user just sent, what a tool just returned)
// gets the full treatment (images at 14 MP, videos within VIDEO_BUDGET); media it has already answered about goes as
// itself (images) or as a few frames (videos, HISTORY_VIDEO_BUDGET): its answer is in the conversation already.
//
// Only the image's data string is replaced inside the request text: every other byte stays as the client sent it.
// The result is byte-identical for the same image (ffmpeg's PNG encoder is deterministic), so the server's prompt
// cache still matches the earlier turns of a conversation, and it is cached here by content hash, so the images a
// client sends again on every turn are not encoded again. Anything that fails keeps the original image.
//
// Videos: llama.cpp samples every video at 4 fps (whatever its own rate) and gives each frame ~535 tokens per megapixel,
// so a 1080p clip costs ~4400 tokens a second and a minute of it would not fit the context. A video whose estimate stays
// within VIDEO_BUDGET goes as it is (4 fps, measured exact on small text); a longer one is sent as a frame a second (up
// to MAX_FRAMES, spread evenly over all of it), each labelled with its time and sized to share the budget (a 60 s
// 1080p video: 60 frames of ~1.5 MP; measured on 12 small codes over 60 s: 12 of 12). A long video whose frames
// cannot be taken is replaced by a short note, not sent as it is: as it is it may not fit the context.
import { createHash } from 'node:crypto';
import { spawn, execFile } from 'node:child_process';
import { mkdtemp, writeFile, readFile, readdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

export const TARGET_PIXELS = 14_000_000;  // ~14000 tokens: the most accurate size measured (see above)
export const MAX_FACTOR = 4;              // never more than four times the side (a small icon gains nothing from more)
// All enlarged images of one request together; past it all are scaled down alike. Only near the context (262144): below
// it each image's bytes depend on itself alone, so a long session's earlier screenshots stay cached turn after turn.
export const REQUEST_IMAGE_TOKENS = 160_000;
const TOKENS_PER_MP = 1000;
export const MIN_FACTOR = 1.2;            // close enough already: left as it is
const CACHE_BYTES = 256 * 1024 * 1024;
const MAX_IMAGES = 64;                    // per request (more are passed through as they are)
const DATA = /^data:(image\/(?:png|jpeg|jpg|webp));base64,([A-Za-z0-9+/=]+)$/;
const ENLARGEABLE = /^data:image\/(?:png|jpeg|jpg|webp);/;   // DATA's kinds, read without scanning the whole string
// llama.cpp gives one image at most 16384 tokens (~15.6 MP, see above): no image costs more than that, whatever its header
const MAX_IMAGE_PIXELS = 16384 / TOKENS_PER_MP * 1e6;

/** Width and height from a PNG, JPEG, WebP or GIF header; null for anything else. A GIF is not enlarged, but its size
 *  is what it costs (review 2026-12-01: twelve tiny GIFs counted as twelve full-size images left no room for the rest). */
export function dimensions(buf) {
  if (buf.length >= 10 && /^GIF8[79]a$/.test(buf.toString('ascii', 0, 6))) {
    const w = buf.readUInt16LE(6), h = buf.readUInt16LE(8);   // the logical screen
    return w && h ? { w, h } : null;
  }
  if (buf.length > 24 && buf.readUInt32BE(0) === 0x89504e47) return { w: buf.readUInt32BE(16), h: buf.readUInt32BE(20) };
  if (buf.length > 4 && buf[0] === 0xff && buf[1] === 0xd8) {
    let i = 2;
    while (i + 9 < buf.length) {
      if (buf[i] !== 0xff) { i++; continue; }
      const marker = buf[i + 1];
      if (marker === 0xff) { i++; continue; }   // fill byte before a marker
      if (marker === 0xd8 || marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) { i += 2; continue; }
      const len = buf.readUInt16BE(i + 2);
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker))
        return { w: buf.readUInt16BE(i + 7), h: buf.readUInt16BE(i + 5) };
      i += 2 + len;
    }
    return null;
  }
  if (buf.length > 30 && buf.toString('ascii', 0, 4) === 'RIFF' && buf.toString('ascii', 8, 12) === 'WEBP') {
    const kind = buf.toString('ascii', 12, 16);
    if (kind === 'VP8 ') return { w: buf.readUInt16LE(26) & 0x3fff, h: buf.readUInt16LE(28) & 0x3fff };
    if (kind === 'VP8L') { const b = buf.readUInt32LE(21); return { w: (b & 0x3fff) + 1, h: ((b >> 14) & 0x3fff) + 1 }; }
    if (kind === 'VP8X') return { w: buf.readUIntLE(24, 3) + 1, h: buf.readUIntLE(27, 3) + 1 };
  }
  return null;
}

/** Width and height of a data URL's image. The first 48 KiB hold a PNG's or most JPEGs' size; a JPEG with a large
 *  EXIF or ICC block before it is read whole (a prefix read it as unknown, and it was then enlarged unbudgeted). */
function urlDimensions(u) {
  const data = u.slice(u.indexOf(',') + 1);
  try {
    return dimensions(Buffer.from(data.slice(0, 65536), 'base64')) ?? (data.length > 65536 ? dimensions(Buffer.from(data, 'base64')) : null);
  } catch { return null; }
}

/** The size an image is enlarged to, or null when it is left as it is. */
export function enlargedSize(w, h, target = TARGET_PIXELS) {
  if (!(w > 0 && h > 0)) return null;
  const factor = Math.min(MAX_FACTOR, Math.sqrt(target / (w * h)));
  if (factor < MIN_FACTOR) return null;
  const even = v => Math.max(2, Math.round(v / 2) * 2);
  return { w: even(w * factor), h: even(h * factor) };
}

const PNG_LIMIT = 6 * 1024 * 1024;   // a photo-like picture as PNG at 14 MP is ~11 MB: then JPEG at quality 95 instead

function abortError(signal) {
  const reason = signal?.reason;
  if (reason instanceof Error) return reason;
  const err = new Error('aborted');
  err.name = 'AbortError';
  err.code = 'ABORT_ERR';
  return err;
}
const throwIfAborted = signal => { if (signal?.aborted) throw abortError(signal); };
const isAbortError = (err, signal) => Boolean(signal?.aborted || err?.name === 'AbortError' || err?.code === 'ABORT_ERR');

/** {buf, mime}: the image scaled with Lanczos, lossless PNG (text stays exact), or near-lossless JPEG when the PNG is big. */
async function ffmpegScale(input, size, signal = undefined) {
  const png = await ffmpegEncode(input, size, ['-c:v', 'png'], 20000, signal);
  if (png.length <= PNG_LIMIT) return { buf: png, mime: 'image/png' };
  return { buf: await ffmpegEncode(input, size, ['-c:v', 'mjpeg', '-q:v', '2', '-pix_fmt', 'yuvj444p'], 20000, signal), mime: 'image/jpeg' };
}

function ffmpegEncode(input, size, codec, timeoutMs = 20000, signal = undefined) {
  // The long side goes where the picture's long side is once ffmpeg has turned it: it turns a JPEG by its EXIF orientation
  // before the filters, and [size] is from the stored header (review round 6: a phone photo with orientation 6 came out
  // upright but stretched to the stored landscape size). The area, and so the cost, is the same either way.
  throwIfAborted(signal);
  const long = Math.max(size.w, size.h), short = Math.min(size.w, size.h);
  const side = (a, b) => `if(gte(iw\\,ih)\\,${a}\\,${b})`;
  return new Promise((resolve, reject) => {
    const p = spawn('ffmpeg', ['-v', 'error', '-i', 'pipe:0', '-vf', `scale=w=${side(long, short)}:h=${side(short, long)}:flags=lanczos`,
      '-frames:v', '1', '-f', 'image2', ...codec, 'pipe:1'], { stdio: ['pipe', 'pipe', 'ignore'] });
    const out = [];
    let settled = false;
    const cleanup = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
    };
    const onAbort = () => {
      if (settled) return;
      settled = true;
      cleanup();
      p.kill('SIGKILL');
      reject(abortError(signal));
    };
    const timer = setTimeout(() => p.kill('SIGKILL'), timeoutMs);
    signal?.addEventListener('abort', onAbort, { once: true });
    p.stdout.on('data', d => out.push(d));
    p.on('error', e => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(e);
    });
    p.on('close', code => {
      if (settled) return;
      settled = true;
      cleanup();
      if (signal?.aborted) { reject(abortError(signal)); return; }
      code === 0 && out.length ? resolve(Buffer.concat(out)) : reject(new Error(`ffmpeg ${code}`));
    });
    p.stdin.on('error', () => {});
    p.stdin.end(input);
  });
}

const cache = new Map();   // sha256 of the original data URL -> enlarged data URL ('' when it is left as it is)
let cached = 0;
function remember(key, value) {
  cache.set(key, value); cached += value.length;
  while (cached > CACHE_BYTES && cache.size > 1) {
    const [k, v] = cache.entries().next().value; cache.delete(k); cached -= v.length;
  }
}

/** The data URL an image is sent as: enlarged towards [target] pixels when it gains from it, else itself. */
export async function enlargedURL(url, scale = ffmpegScale, target = TARGET_PIXELS, signal = undefined) {
  throwIfAborted(signal);
  const m = DATA.exec(url);
  if (!m) return url;
  const key = createHash('sha256').update(url).digest('hex') + ':' + Math.round(target);
  if (cache.has(key)) {
    const v = cache.get(key); cache.delete(key); cache.set(key, v);   // most recently used last
    return v || url;
  }
  let out = '';
  try {
    const buf = Buffer.from(m[2], 'base64');
    const d = dimensions(buf), size = d && enlargedSize(d.w, d.h, target);
    if (size) {
      const r = await (scale.length >= 3 || signal ? scale(buf, size, signal) : scale(buf, size));
      out = `data:${r.mime};base64,` + r.buf.toString('base64');
    }
  } catch (err) {
    if (isAbortError(err, signal)) throw err;
    out = '';
  }
  throwIfAborted(signal);
  remember(key, out);
  return out || url;
}

export const VIDEO_BUDGET = 96_000;       // tokens a video may take in one request
export const MAX_FRAMES = 96;
const TOKENS_PER_MP_FRAME = 535, SAMPLE_FPS = 4;   // llama.cpp's own video sampling (measured)
const TOKENS_PER_MP_IMAGE = 1050;                  // a frame sent as a still image (measured: 1080p ~2170 tokens)
const VIDEO = /^data:(video\/(?:mp4|webm|quicktime|x-matroska));base64,([A-Za-z0-9+/=]+)$/;

const run = (cmd, args, opts = {}) => new Promise((resolve, reject) =>
  execFile(cmd, args, { maxBuffer: 1 << 20, timeout: 120000, killSignal: 'SIGKILL', ...opts }, (e, out) => e ? reject(e) : resolve(out)));

export const HISTORY_VIDEO_BUDGET = 12_000;   // a video already answered about, resent on later turns
// All answered videos of one request together (review 2026-12-01: 22 of them at 12000 each and a new one came to ~360k
// tokens, past the 262144 context): up to four keep their whole HISTORY_VIDEO_BUDGET, more split this between them.
export const HISTORY_TOTAL = 48_000;
const HISTORY_FRAMES = 12;

/** The frames a video is sent as: n times spread evenly, each frame w x h. Null when it goes as it is. [history]: one
 *  already answered about, always as at most HISTORY_FRAMES frames within HISTORY_VIDEO_BUDGET. */
export function framePlan(duration, w, h, history = false, share = VIDEO_BUDGET) {
  if (!(duration > 0 && w > 0 && h > 0)) return null;
  const native = duration * SAMPLE_FPS * (w * h / 1e6) * TOKENS_PER_MP_FRAME;
  const budget = Math.min(history ? HISTORY_VIDEO_BUDGET : VIDEO_BUDGET, share);
  if (native <= budget) return null;
  const n = history ? Math.max(1, Math.min(HISTORY_FRAMES, Math.round(duration)))
    : Math.max(8, Math.min(MAX_FRAMES, Math.round(duration)));            // a frame a second, up to MAX_FRAMES
  const perFrame = budget / n;                                             // tokens each frame may take
  const scale = Math.min(1, Math.sqrt(perFrame / TOKENS_PER_MP_IMAGE * 1e6 / (w * h)));
  const even = v => Math.max(2, Math.round(v / 2) * 2);
  return { n, rate: n / duration, w: even(w * scale), h: even(h * scale), times: Array.from({ length: n }, (_, i) => +(i * duration / n).toFixed(2)) };
}

/** A frame rate from ffprobe's "num/den"; undefined for none ("0/0") or a time base posing as one (1000/1 in a webm). */
const frameRate = (...rates) => {
  for (const r of rates) {
    const [num, den] = String(r ?? '').split('/').map(Number), fps = num / (den || 1);
    if (fps > 0 && fps <= 240) return fps;
  }
  return undefined;
};

/** {duration, w, h, start?} of a video file (w and h as it is shown, turned by its rotation): the container's duration, else the video stream's, else from where its first
 *  packet starts to where its last packet ends (review 2026-12-01: a MediaRecorder or -live webm has no duration, and went raw at ~530k tokens). Its packets counted
 *  over the frame rate are only a lower bound: a variable-frame-rate capture that goes still sends a frame a second or
 *  fewer, and 120 packets reaching 61 s were taken for 4 s (review round 3).
 *  start: where the picture starts on the file's own timeline (ffmpeg's zero, the container's start_time), when later than
 *  that (review round 5: an MKV with its sound from 0 s and its picture from 3 s); duration is then the picture's own.
 *  Throws when the size still cannot be read: such a video may be long, and is left out with a note, not sent raw. */
export async function videoSize(file, probe = (args, opts) => run('ffprobe', args, opts), signal = undefined) {
  throwIfAborted(signal);
  const probeOpts = (extra = {}) => signal ? { ...extra, signal } : extra;
  const first = JSON.parse(await probe(['-v', 'error', '-select_streams', 'v:0', '-show_entries',
    'stream=width,height,duration,start_time,avg_frame_rate,r_frame_rate:stream_side_data=rotation:stream_tags=rotate:format=duration,start_time',
    '-of', 'json', file], probeOpts()));
  const st = first.streams?.[0] ?? {};
  // The size as it is shown: ffmpeg turns the frames by the stream's rotation (display matrix, or an older 'rotate' tag)
  // before the filters, so a phone video stored 1920x1080 and shown upright is 1080x1920 (review round 6: planned
  // landscape, its 30 frames came out turned and stretched ~3x).
  const rotation = Number((st.side_data_list ?? []).find(d => d?.rotation !== undefined)?.rotation ?? st.tags?.rotate ?? 0);
  const quarter = Number.isFinite(rotation) && Math.abs(Math.round(rotation / 90)) % 2 === 1;
  const w = Number(quarter ? st.height : st.width), h = Number(quarter ? st.width : st.height);
  // ffmpeg counts from the container's start_time (where the earliest stream starts, the sound perhaps); the picture may
  // start later (review round 5)
  const zero = Number(first.format?.start_time);
  const offset = (from) => Number.isFinite(zero) && Number.isFinite(from) && from > zero ? from - zero : 0;
  let start = offset(Number(st.start_time));
  let duration = [Number(first.format?.duration) - start, Number(st.duration)].find(d => d > 0);
  if (!(duration > 0) && w > 0 && h > 0) {
    throwIfAborted(signal);
    const counted = JSON.parse(await probe(['-v', 'error', '-select_streams', 'v:0', '-count_packets', '-show_entries',
      'stream=nb_read_packets,avg_frame_rate,r_frame_rate:packet=pts_time,duration_time', '-of', 'json=c=1', file],
      probeOpts({ timeout: 300000, maxBuffer: 64 << 20 })));      // ~50 bytes a packet: about 12 hours at 30 fps
    const cs = counted.streams?.[0] ?? {}, packets = Number(cs.nb_read_packets);
    const fps = frameRate(cs.avg_frame_rate, st.avg_frame_rate, cs.r_frame_rate, st.r_frame_rate);
    // From where its first packet starts, not from 0 (review round 4: a clip written with -output_ts_offset 600 starts at
    // 600 s, and 5 s of it read as 605 s); with no packet time, from the stream's start_time (above).
    let earliest = Infinity, end = -Infinity;
    for (const p of counted.packets ?? []) {
      if (p.pts_time === undefined || p.pts_time === 'N/A') continue;
      const pts = Number(p.pts_time);
      if (!Number.isFinite(pts)) continue;
      earliest = Math.min(earliest, pts);
      end = Math.max(end, pts + (Number(p.duration_time) > 0 ? Number(p.duration_time) : 0));
    }
    if (earliest !== Infinity) start = offset(earliest);
    const span = end > earliest ? end - earliest : 0;
    duration = Math.max(span, packets > 0 && fps ? packets / fps : 0) || undefined;
  }
  if (!(duration > 0 && w > 0 && h > 0)) throw new Error('the video\'s length or size cannot be read');
  return { duration, w, h, ...(start > 0 ? { start: +start.toFixed(3) } : {}) };
}

export async function videoFrames(buf, history = false, share = VIDEO_BUDGET, signal = undefined) {
  throwIfAborted(signal);
  const dir = await mkdtemp(path.join(process.env.XDG_RUNTIME_DIR || tmpdir(), 'gw-video-'));
  try {
    throwIfAborted(signal);
    const file = path.join(dir, 'in'); await writeFile(file, buf);
    const { duration, w, h, start = 0 } = await videoSize(file, undefined, signal);
    const plan = framePlan(duration, w, h, history, share);
    if (!plan) return null;
    // One decoding pass, a frame every duration/n seconds from where the picture starts (the same frames every time for a
    // video). A picture that starts later than ffmpeg's zero is moved to it first (review round 5: counted from the zero,
    // its first frame stood in for the 3 s before it, and the PNG output repeats it there even when the filter does not).
    const shift = start > 0 ? `setpts=PTS-${start}/TB,` : '';
    throwIfAborted(signal);
    await run('ffmpeg', ['-v', 'error', '-i', file, '-vf', `${shift}fps=fps=${plan.rate}:start_time=0,scale=${plan.w}:${plan.h}:flags=lanczos`,
      '-frames:v', String(plan.n), '-c:v', 'png', path.join(dir, 'f%03d.png')], { timeout: 300000, ...(signal ? { signal } : {}) });
    throwIfAborted(signal);
    const names = (await readdir(dir)).filter(n => n.endsWith('.png')).sort();
    // Too few frames is a failure: the video is too long to go as it is (Claude review on #73).
    if (names.length < Math.min(history ? 1 : 8, plan.n)) throw new Error(`ffmpeg gave ${names.length} of ${plan.n} frames`);
    plan.n = names.length;
    // Labels on the file's own timeline, as a player shows it: a picture that starts at 3 s has its first frame at t=3.0s.
    const length = start > 0 ? `${(start + duration).toFixed(1)} s long; its picture runs from ${start.toFixed(1)} s to the end, ${duration.toFixed(1)} s, and is`
      : `${duration.toFixed(1)} s long;`;
    const parts = [{ type: 'text', text: `[This video is ${length} shown as ${plan.n} frames taken evenly across all of it, each labelled with its time. Events between frames are not seen.]` }];
    for (let i = 0; i < plan.n; i++) {
      throwIfAborted(signal);
      parts.push({ type: 'text', text: `[t=${(start + plan.times[i]).toFixed(1)}s]` });
      parts.push({ type: 'image_url', image_url: { url: 'data:image/png;base64,' + (await readFile(path.join(dir, names[i]))).toString('base64') } });
    }
    return parts;
  } finally { await rm(dir, { recursive: true, force: true }); }
}

// Up to 96 PNG frames an entry: capped by bytes like the image cache, not only by count.
const FRAME_CACHE_BYTES = 256 * 1024 * 1024;
const frameCache = new Map();   // sha256 of a video data URL -> its frame parts (null: goes as it is)
let frameBytes = 0;
const partsBytes = parts => (parts ?? []).reduce((a, p) => a + (p.text?.length ?? 0) + (p.image_url?.url?.length ?? 0), 0);
// What a video becomes when its frames could not be taken: sent as it is it may not fit the context.
const UNPREPARED = '[A video was attached here, but it could not be prepared for viewing (its frames could not be taken), so it was left out.]';

/** The parts a video is sent as: its frames when it is too long for the budget, else null (the video itself). [frames]
 *  throws only when the video needs frames or its size cannot be read: then a short note stands in for it, and nothing
 *  is remembered, so the next request tries again (a timeout once sent a long video raw on every later turn). */
export async function videoParts(url, frames = videoFrames, history = false, share = VIDEO_BUDGET, signal = undefined) {
  throwIfAborted(signal);
  const m = VIDEO.exec(url);
  if (!m) return null;
  const key = createHash('sha256').update(url).digest('hex') + (history ? ':h' : '') + ':' + Math.round(share);
  if (frameCache.has(key)) {
    const v = frameCache.get(key); frameCache.delete(key); frameCache.set(key, v);   // most recently used last
    return v;
  }
  let parts;
  try { parts = await (signal ? frames(Buffer.from(m[2], 'base64'), history, share, signal) : frames(Buffer.from(m[2], 'base64'), history, share)); }
  catch (err) {
    if (isAbortError(err, signal)) throw err;
    return [{ type: 'text', text: UNPREPARED }];
  }
  throwIfAborted(signal);
  frameCache.set(key, parts); frameBytes += partsBytes(parts);
  while ((frameCache.size > 16 || frameBytes > FRAME_CACHE_BYTES) && frameCache.size > 1) {
    const [k, v] = frameCache.entries().next().value; frameCache.delete(k); frameBytes -= partsBytes(v);
  }
  return parts;
}

/** Index of the model's last reply in [messages] (-1: none yet); still images after it have not been answered yet. Any
 *  assistant message counts: a tool loop's screenshots come one per step, and each step looks at the newest (Claude review
 *  on #73, round 14: counting only answers enlarged every screenshot of the loop on every step, past the prefix cache). */
const lastReply = messages => {
  for (let i = (messages?.length ?? 0) - 1; i >= 0; i--) if (messages[i]?.role === 'assistant') return i;
  return -1;
};
/** The text Core puts first in the user message that carries a tool's media (packages/ai/src/protocols/shared.ts). */
const TOOL_MEDIA_NOTE = 'Attached media from tool result:';
/** Core's own notices, lowered to plain user-role text (as memory-p4 sessions.mjs HOST_NOTICE, plus the file-change
 *  notice): never the user's request (Claude review on #73, round 17: an AGENTS.md, file-change or repeat-guard notice
 *  mid-loop was taken for the message that opened the task, and the user's screenshot fell back to its original size). */
const HOST_NOTICE = new RegExp(
  '^\\s*(?:<(?:system-reminder|shell|subagent|kernel-message|document-index|conversation-checkpoint)[\\s>]|' +
    '\\[repeat-guard\\] |\\{"source":"supertask"|Instructions from: /|The host still holds these user requests as unfinished|' +
    'The host still records unfinished user requests|The following shell command was executed by the user:|' +
    'The working directory has been changed to |OpenCode (?:is recovering|has requested recovery|detected) |' +
    'The server restarted while you were working\\.|The previous response was interrupted\\.|' +
    'Continue if you have next steps, or stop and ask for clarification|\\S+ (?:was deleted|changed on disk) since you last read it\\.|' +
    // Round 18: moving work to the background, paused recovery, a process that outlived a restart, the goal plugin's notes.
    'User requested that active blocking work be moved to the background\\.|Automatic recovery was paused because |' +
    "The command's process \\(pid |\\[goal[ ·\\]])");
const textOf = m => typeof m?.content === 'string' ? m.content
  : Array.isArray(m?.content) ? (m.content.find(p => p?.type === 'text' && typeof p.text === 'string')?.text ?? '') : '';
const notice = m => m?.role === 'user' && HOST_NOTICE.test(textOf(m));
// Core's prompts to continue a reply it judged incomplete (interrupted stream, output limit, reasoning only, announced work,
// a false context-exhaustion claim: session/runner/response-continuation.ts): the reply before is no answer (round 18).
const INTERRUPTED = /^\s*(?:The previous response was interrupted\.|OpenCode detected (?:an incomplete response|a false context-exhaustion claim))/;
/** Index of the model's last answer (an assistant message that calls no tools): a video after it belongs to the task under
 *  way and keeps its full budget while the model calls tools (Codex on wjxssb/opencode-setup#73: a 60-second video fell
 *  from 60 frames to 12 after the model first read a trace). Videos are kept once by key, so this costs no re-encoding.
 *  A partial reply that Core asks the model to continue is no answer either (round 17). */
const lastAnswer = messages => {
  for (let i = (messages?.length ?? 0) - 1; i >= 0; i--)
    if (messages[i]?.role === 'assistant' && !(Array.isArray(messages[i].tool_calls) && messages[i].tool_calls.length)
      && !(messages[i + 1]?.role === 'user' && INTERRUPTED.test(textOf(messages[i + 1])))) return i;
  return -1;
};

/** The request body with videos as their frames where their budget asks for it, then the still images not yet answered
 *  enlarged (never video frames: they are sized to share the video's budget); the same Buffer when nothing changes. */
export async function prepareMedia(body, scale = ffmpegScale, frames = videoFrames, options = undefined) {
  const signal = options && typeof options === 'object' && 'aborted' in options ? options : options?.signal;
  throwIfAborted(signal);
  let out = body;
  const fromVideo = new Set();
  // One request's media share one allowance (Codex on wjxssb/opencode-setup#73: three clips each took a whole video
  // budget, past the context): the new videos split VIDEO_BUDGET between them, answered ones split HISTORY_TOTAL (each at
  // most HISTORY_VIDEO_BUDGET), and the still images get what of REQUEST_IMAGE_TOKENS is left.
  let videoTokens = 0;
  if (body.includes('"video_url"')) {
    try {
      const value = JSON.parse(body.toString('utf8'));
      const answered = lastAnswer(value?.messages);
      const all = (Array.isArray(value?.messages) ? value.messages : []).flatMap((message, index) =>
        Array.isArray(message?.content) ? message.content.filter(p => p?.type === 'video_url' && typeof p.video_url?.url === 'string').map(() => index) : []);
      const fresh = all.filter(index => index > answered).length;
      const share = fresh ? VIDEO_BUDGET / fresh : VIDEO_BUDGET;
      const old = all.length - fresh, oldShare = Math.min(HISTORY_VIDEO_BUDGET, old ? HISTORY_TOTAL / old : HISTORY_VIDEO_BUDGET);
      videoTokens = fresh * Math.min(VIDEO_BUDGET, share) + old * oldShare;
      let changed = false;
      for (const [index, message] of (Array.isArray(value?.messages) ? value.messages : []).entries()) {
        throwIfAborted(signal);
        if (!Array.isArray(message?.content)) continue;
        const next = [];
        for (const part of message.content) {
          throwIfAborted(signal);
          const url = part?.type === 'video_url' && typeof part.video_url?.url === 'string' ? part.video_url.url : null;
          const parts = url ? await videoParts(url, frames, index <= answered, index <= answered ? oldShare : share, signal) : null;
          if (parts) {
            next.push(...parts); changed = true
            for (const p of parts) if (p.type === 'image_url') fromVideo.add(p.image_url.url)
          } else next.push(part);
        }
        message.content = next;
      }
      if (changed) out = Buffer.from(JSON.stringify(value), 'utf8');
    } catch (err) {
      if (isAbortError(err, signal)) throw err;
    }
  }
  return enlargeImages(out, scale, fromVideo, Math.max(0, REQUEST_IMAGE_TOKENS - videoTokens), signal);
}

/** The request body with its still images not yet answered enlarged (image_url data URLs after the model's last
 *  reply); the same Buffer when none is. */
export async function enlargeImages(body, scale = ffmpegScale, skip = new Set(), budget = REQUEST_IMAGE_TOKENS, signal = undefined) {
  throwIfAborted(signal);
  if (!body.includes('"image_url"')) return body;
  let text, value;
  try { text = body.toString('utf8'); value = JSON.parse(text); } catch { return body; }
  const urls = [], answered = [];
  const messages = Array.isArray(value?.messages) ? value.messages : [];
  const last = lastReply(messages);
  // The user's own message that opened the task under way stays enlarged through its tool calls (Claude review on #73,
  // round 15: "what does this error say? fix it" was answered from the small original once the model had read a file);
  // the tool loop's own screenshots follow the newest-only rule. Enlarging is cached, so each step sends the same bytes.
  // The latest of the user's own messages since the last answer: a turn stopped in its tool calls and asked again starts
  // a new task (Claude review on #73, round 16); a tool's media come as user messages too, but begin with Core's note.
  const answer = lastAnswer(messages);
  const toolMedia = m => Array.isArray(m?.content) && m.content[0]?.type === 'text' && m.content[0].text === TOOL_MEDIA_NOTE;
  let opening = -1;
  for (let i = messages.length - 1; i > answer; i--) if (messages[i]?.role === 'user' && !toolMedia(messages[i]) && !notice(messages[i])) { opening = i; break; }
  const fresh = index => index > last || index === opening;
  for (const [index, message] of messages.entries())
    for (const part of Array.isArray(message?.content) ? message.content : [])
      if (part?.type === 'image_url' && typeof part.image_url?.url === 'string' && part.image_url.url.startsWith('data:image/'))
        (fresh(index) ? urls : answered).push(part.image_url.url);
  const unique = [...new Set(urls)].filter(u => !skip.has(u)).slice(0, MAX_IMAGES).filter(u => text.includes(u));
  if (!unique.length) return body;
  // One request's images together stay within REQUEST_IMAGE_TOKENS: past it (only near the context), every image's
  // target is scaled down alike.
  // Each image costs once per part it is sent in (every part is enlarged), though it is encoded once (Codex on #73: twenty
  // copies of one screenshot went past the budget counted as one).
  const times = new Map();
  for (const u of urls) times.set(u, (times.get(u) ?? 0) + 1);
  // What no target changes is counted first (Claude review on #73: counting it in a ratio that only the enlargeable
  // images shrink by went 30% past the budget): answered images, which go as they were sent (50 answered screenshots and
  // 12 new ones enlarged went past the context); new images left out above; images already big enough; and any whose
  // size cannot be read, as a full-size one. Video frames (skip) are counted in the budget passed in.
  const nativePixels = u => { const d = urlDimensions(u); return d ? Math.min(MAX_IMAGE_PIXELS, d.w * d.h) : TARGET_PIXELS; };
  let fixed = 0;
  for (const u of answered) if (!skip.has(u)) fixed += nativePixels(u);
  for (const u of urls) if (!skip.has(u) && !unique.includes(u)) fixed += nativePixels(u);
  const sized = [];
  for (const u of unique) {
    const d = urlDimensions(u);
    // a kind that is never enlarged (GIF) costs its own size, whatever the target
    if (d && ENLARGEABLE.test(u)) sized.push({ ...d, n: times.get(u) ?? 1 }); else fixed += nativePixels(u) * (times.get(u) ?? 1);
  }
  const pixels = t => sized.reduce((a, { w, h, n }) => { const s = enlargedSize(w, h, t); return a + (s ? s.w * s.h : Math.min(MAX_IMAGE_PIXELS, w * h)) * n; }, fixed);
  // The largest common target that fits; a lower target can leave an image at its own size (under MIN_FACTOR) and so
  // cost more than the target, hence a search over the real sizes rather than one ratio. None fits: all go as they are.
  const limit = budget / TOKENS_PER_MP * 1e6;
  let target = TARGET_PIXELS;
  if (pixels(target) > limit) {
    let lo = 0, hi = TARGET_PIXELS;
    for (let i = 0; i < 40; i++) { const mid = (lo + hi) / 2; if (pixels(mid) <= limit) lo = mid; else hi = mid; }
    target = Math.floor(lo);
    if (!target) return body;
  }
  const done = new Map();
  for (let i = 0; i < unique.length; i += 3) {
    throwIfAborted(signal);
    await Promise.all(unique.slice(i, i + 3).map(async u => done.set(u, await enlargedURL(u, scale, target, signal))));
  }
  // Only the parts that were chosen are changed: the same image in a message already answered stays as it was sent
  // (a text replacement over the whole body enlarged it there too, unplanned; Codex on wjxssb/opencode-setup#73).
  let changed = false;
  for (const [index, message] of messages.entries()) {
    if (!fresh(index)) continue;
    for (const part of Array.isArray(message?.content) ? message.content : []) {
      const to = part?.type === 'image_url' && typeof part.image_url?.url === 'string' ? done.get(part.image_url.url) : undefined;
      if (to !== undefined && to !== part.image_url.url) { part.image_url.url = to; changed = true; }
    }
  }
  return changed ? Buffer.from(JSON.stringify(value), 'utf8') : body;
}
