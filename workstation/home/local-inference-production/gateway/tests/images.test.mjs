import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { dimensions, enlargedSize, enlargedURL, enlargeImages, TARGET_PIXELS } from '../gateway/images.mjs';

const png = (w, h) => execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', `testsrc=size=${w}x${h}`, '-frames:v', '1', '-f', 'image2', '-c:v', 'png', 'pipe:1']);
const jpg = (w, h) => execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', `testsrc=size=${w}x${h}`, '-frames:v', '1', '-f', 'image2', '-c:v', 'mjpeg', 'pipe:1']);
const url = b => 'data:image/png;base64,' + b.toString('base64');
const gifHead = (w, h) => { const b = Buffer.alloc(13); b.write('GIF89a', 0, 'ascii'); b.writeUInt16LE(w, 6); b.writeUInt16LE(h, 8); return b; };

test('dimensions of PNG and JPEG headers', () => {
  assert.deepEqual(dimensions(png(320, 240)), { w: 320, h: 240 });
  assert.deepEqual(dimensions(jpg(640, 360)), { w: 640, h: 360 });
  assert.deepEqual(dimensions(gifHead(320, 240)), { w: 320, h: 240 });   // review 2026-12-01: a GIF's logical screen
  assert.equal(dimensions(Buffer.from('GIF89a')), null);                    // too short to hold it
  assert.equal(dimensions(Buffer.from('not an image at all')), null);
});

test('1080p and 4K screenshots are enlarged to about 14 MP; near sizes are left; small ones at most four times', () => {
  for (const [w, h] of [[1920, 1080], [3840, 2160]]) {
    const s = enlargedSize(w, h);
    assert.ok(s.w * s.h >= TARGET_PIXELS * 0.98 && s.w * s.h <= TARGET_PIXELS * 1.02, JSON.stringify(s));
  }
  assert.equal(enlargedSize(4000, 3000), null);
  assert.deepEqual(enlargedSize(100, 50), { w: 400, h: 200 });
});

test('only image_url data parts change, every other byte stays, and the result is the same each time', async () => {
  const small = url(png(320, 240));
  const body = Buffer.from(JSON.stringify({ model: 'm', temperature: 0.000, messages: [{ role: 'user', content: [
    { type: 'text', text: 'see' }, { type: 'image_url', image_url: { url: small } },
    { type: 'video_url', video_url: { url: 'data:video/mp4;base64,AAAA' } }] }] }));
  const a = await enlargeImages(body), b = await enlargeImages(body);
  assert.ok(a.equals(b), 'deterministic');
  const out = JSON.parse(a.toString());
  const img = Buffer.from(out.messages[0].content[1].image_url.url.split(',')[1], 'base64');
  assert.deepEqual(dimensions(img), { w: 1280, h: 960 });
  assert.equal(out.messages[0].content[2].video_url.url, 'data:video/mp4;base64,AAAA');
  assert.equal(a.toString().replace(out.messages[0].content[1].image_url.url, small), body.toString());
});

test('a body without images is the very same Buffer; a failing encoder keeps the original image', async () => {
  const plain = Buffer.from('{"model":"m","messages":[{"role":"user","content":"hi"}]}');
  assert.equal(await enlargeImages(plain), plain);
  const other = url(png(300, 200));
  assert.equal(await enlargedURL(other, async () => { throw new Error('boom'); }), other);
});

import { framePlan, prepareMedia, VIDEO_BUDGET } from '../gateway/images.mjs';
test('a short video goes as it is; a long one becomes evenly spread frames within the budget', () => {
  assert.equal(framePlan(6, 1920, 1080), null);
  const p = framePlan(600, 1920, 1080);
  assert.equal(p.n, 96);
  assert.ok(p.n * (p.w * p.h / 1e6) * 1050 <= VIDEO_BUDGET * 1.02, JSON.stringify(p));
  assert.ok(p.w >= 1250, 'frames near 1 MP or more');
  const m = framePlan(60, 1920, 1080);
  assert.equal(m.n, 60); assert.ok(m.w * m.h >= 1.4e6, JSON.stringify(m));
  assert.equal(p.times[0], 0); assert.ok(p.times.at(-1) < 600 && p.times.at(-1) > 590);
});

test('video frames replace the video part, are labelled, and are never enlarged again', async () => {
  const frame = 'data:image/png;base64,' + png(320, 240).toString('base64');
  const frames = async () => [{ type: 'text', text: '[t=0.0s]' }, { type: 'image_url', image_url: { url: frame } }];
  const body = Buffer.from(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: [
    { type: 'video_url', video_url: { url: 'data:video/mp4;base64,QUJD' } }, { type: 'text', text: 'what happens?' }] }] }));
  const out = JSON.parse((await prepareMedia(body, undefined, frames)).toString());
  assert.deepEqual(out.messages[0].content.map(p => p.type), ['text', 'image_url', 'text']);
  assert.equal(out.messages[0].content[1].image_url.url, frame);
});

import { REQUEST_IMAGE_TOKENS } from '../gateway/images.mjs';
test('many images in one request are scaled down alike to stay within the request budget', async () => {
  const sizes = [];
  const scale = async (buf, size) => { sizes.push(size.w * size.h); return { buf: png(16, 16), mime: 'image/png' }; };
  const parts = Array.from({ length: 16 }, (_, i) => ({ type: 'image_url', image_url: { url: url(png(1280 + 2 * i, 720)) } }));
  await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: parts }] })), scale);
  const tokens = sizes.reduce((a, b) => a + b, 0) / 1e6 * 1000;
  assert.equal(sizes.length, 16);
  assert.ok(tokens <= REQUEST_IMAGE_TOKENS * 1.02, String(tokens));
  assert.ok(Math.min(...sizes) > 1280 * 720, 'still enlarged');
});

test('only images after the model\'s last reply are enlarged; answered ones go as they are', async () => {
  const old = url(png(330, 250)), fresh = url(png(340, 260));
  const body = Buffer.from(JSON.stringify({ model: 'm', messages: [
    { role: 'user', content: [{ type: 'image_url', image_url: { url: old } }, { type: 'text', text: 'what is this?' }] },
    { role: 'assistant', content: 'a test card' },
    { role: 'user', content: [{ type: 'image_url', image_url: { url: fresh } }, { type: 'text', text: 'and this?' }] }] }));
  const out = JSON.parse((await enlargeImages(body)).toString());
  assert.equal(out.messages[0].content[0].image_url.url, old);
  const img = Buffer.from(out.messages[2].content[0].image_url.url.split(',')[1], 'base64');
  assert.deepEqual(dimensions(img), { w: 1360, h: 1040 });
});

test('a video already answered about is resent as a short summary; a new one gets the full budget', async () => {
  const seen = [];
  const frames = async (_buf, history) => { seen.push(history); return [{ type: 'text', text: history ? '[summary]' : '[full]' }]; };
  const v = n => ({ type: 'video_url', video_url: { url: `data:video/mp4;base64,${n}` } });
  const body = Buffer.from(JSON.stringify({ model: 'm', messages: [
    { role: 'user', content: [v('QUFB')] }, { role: 'assistant', content: 'ok' }, { role: 'user', content: [v('QkJC')] }] }));
  const out = JSON.parse((await prepareMedia(body, undefined, frames)).toString());
  assert.equal(out.messages[0].content[0].text, '[summary]');
  assert.equal(out.messages[2].content[0].text, '[full]');
  const h = framePlan(30, 1920, 1080, true);
  assert.ok(h.n <= 12 && h.n * (h.w * h.h / 1e6) * 1050 <= 12_000 * 1.02, JSON.stringify(h));
  assert.equal(framePlan(1, 320, 240, true), null);
});

test('media of the task under way keeps its full budget while the model calls tools (Codex on #73)', async () => {
  const frames = async (_buf, history) => [{ type: 'text', text: history ? '[summary]' : '[full]' }];
  const v = n => ({ type: 'video_url', video_url: { url: `data:video/mp4;base64,${n}` } });
  const call = { role: 'assistant', content: null, tool_calls: [{ id: 'c1', type: 'function', function: { name: 'read', arguments: '{}' } }] };
  const body = Buffer.from(JSON.stringify({ model: 'm', messages: [
    { role: 'user', content: [v('QUFB')] }, { role: 'assistant', content: 'ok' },
    { role: 'user', content: [v('QkJC')] }, call, { role: 'tool', tool_call_id: 'c1', content: 'trace' }] }));
  const out = JSON.parse((await prepareMedia(body, undefined, frames)).toString());
  assert.equal(out.messages[0].content[0].text, '[summary]');
  assert.equal(out.messages[2].content[0].text, '[full]');
});

test('a tool loop enlarges only the screenshot after the latest step, not every one of the turn (Claude review on #73, round 14)', async () => {
  const shots = [url(png(330, 250)), url(png(340, 260))];
  const call = id => ({ role: 'assistant', content: null, tool_calls: [{ id, type: 'function', function: { name: 'look', arguments: '{}' } }] });
  const messages = [{ role: 'user', content: 'look at the screen' }];
  shots.forEach((u, i) => messages.push(call('c' + i), { role: 'tool', tool_call_id: 'c' + i, content: 'ok' }, { role: 'user', content: [{ type: 'text', text: 'Attached media from tool result:' }, { type: 'image_url', image_url: { url: u } }] }));
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
  assert.equal(out.messages[3].content[1].image_url.url, shots[0]);
  assert.notEqual(out.messages[6].content[1].image_url.url, shots[1]);
});

test("the user's own image stays enlarged through the task's tool calls (Claude review on #73, round 15)", async () => {
  const mine = url(png(330, 250)), shot = url(png(340, 260)), before = url(png(320, 240));
  const call = id => ({ role: 'assistant', content: null, tool_calls: [{ id, type: 'function', function: { name: 'read', arguments: '{}' } }] });
  const messages = [
    { role: 'user', content: [{ type: 'image_url', image_url: { url: before } }] }, { role: 'assistant', content: 'done' },
    { role: 'user', content: [{ type: 'image_url', image_url: { url: mine } }, { type: 'text', text: 'what does this error say? fix it' }] },
    call('c1'), { role: 'tool', tool_call_id: 'c1', content: 'file' },
    call('c2'), { role: 'tool', tool_call_id: 'c2', content: 'ok' }, { role: 'user', content: [{ type: 'text', text: 'Attached media from tool result:' }, { type: 'image_url', image_url: { url: shot } }] },
    call('c3'), { role: 'tool', tool_call_id: 'c3', content: 'ok' }];
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
  assert.equal(out.messages[0].content[0].image_url.url, before);
  assert.notEqual(out.messages[2].content[0].image_url.url, mine);
  assert.equal(out.messages[7].content[1].image_url.url, shot);
});

test('a turn stopped in its tool calls and asked again: the new image is the one kept enlarged (Claude review on #73, round 16)', async () => {
  const first = url(png(330, 250)), mine = url(png(340, 260)), shot = url(png(320, 240));
  const call = id => ({ role: 'assistant', content: null, tool_calls: [{ id, type: 'function', function: { name: 'read', arguments: '{}' } }] });
  const messages = [
    { role: 'user', content: [{ type: 'image_url', image_url: { url: first } }, { type: 'text', text: 'fix this' }] },
    call('c1'), { role: 'tool', tool_call_id: 'c1', content: 'aborted' },
    { role: 'user', content: [{ type: 'image_url', image_url: { url: mine } }, { type: 'text', text: 'no, this error instead' }] },
    call('c2'), { role: 'tool', tool_call_id: 'c2', content: 'ok' },
    { role: 'user', content: [{ type: 'text', text: 'Attached media from tool result:' }, { type: 'image_url', image_url: { url: shot } }] },
    call('c3'), { role: 'tool', tool_call_id: 'c3', content: 'ok' }];
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
  assert.equal(out.messages[0].content[0].image_url.url, first);
  assert.notEqual(out.messages[3].content[0].image_url.url, mine);
  assert.equal(out.messages[6].content[1].image_url.url, shot);
});

test("Core's notices mid-task and a continued partial reply do not take the user's image's place (Claude review on #73, round 17)", async () => {
  const mine = url(png(330, 250));
  const call = id => ({ role: 'assistant', content: null, tool_calls: [{ id, type: 'function', function: { name: 'read', arguments: '{}' } }] });
  const opening = { role: 'user', content: [{ type: 'image_url', image_url: { url: mine } }, { type: 'text', text: '修一下' }] };
  const notices = [
    'Instructions from: /home/u/repo/AGENTS.md\nUse pnpm.',
    'src/app.ts changed on disk since you last read it. Version: a → b.',
    '[repeat-guard] This exact tool input was already dispatched 2 times in this session.'];
  for (const text of notices) {
    const messages = [opening, call('c1'), { role: 'tool', tool_call_id: 'c1', content: 'ok' }, { role: 'user', content: text }, call('c2'), { role: 'tool', tool_call_id: 'c2', content: 'ok' }];
    const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
    assert.notEqual(out.messages[0].content[0].image_url.url, mine, text);
  }
  const continued = ['The previous response was interrupted. Continue from where you left off without repeating completed content.',
    'OpenCode detected an incomplete response (output-limit); automatic continuation 1/3. The provider ending a response does not establish task completion.',
    'OpenCode detected an incomplete response (announced-work); automatic continuation 1/3.',
    'OpenCode detected a false context-exhaustion claim; automatic continuation 1/3.'];
  for (const text of continued) {
    const messages = [opening, call('c0'), { role: 'tool', tool_call_id: 'c0', content: 'ok' }, { role: 'assistant', content: '我先看一下配置：' }, { role: 'user', content: text }];
    const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
    assert.notEqual(out.messages[0].content[0].image_url.url, mine, text);
  }
  // Round 18: more of Core's mid-task notices.
  for (const text of ['User requested that active blocking work be moved to the background.', 'Automatic recovery was paused because a tool was unfinished or failed.',
    "The command's process (pid 4242) has ended.", '[goal] Objective/checks updated by the user; used turns and time are retained.', '[goal · turn 3/20] Continue toward the goal: 日志上限']) {
    const messages = [opening, call('c1'), { role: 'tool', tool_call_id: 'c1', content: 'ok' }, { role: 'user', content: text }, call('c2'), { role: 'tool', tool_call_id: 'c2', content: 'ok' }];
    const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages })))).toString());
    assert.notEqual(out.messages[0].content[0].image_url.url, mine, text);
  }
});

test('the same image in a message already answered is left as it was sent; only the new one is enlarged', async () => {
  const small = url(png(1920, 1080));
  const body = Buffer.from(JSON.stringify({ messages: [
    { role: 'user', content: [{ type: 'image_url', image_url: { url: small } }] },
    { role: 'assistant', content: 'seen' },
    { role: 'user', content: [{ type: 'image_url', image_url: { url: small } }, { type: 'text', text: 'again' }] },
  ] }));
  const out = JSON.parse((await enlargeImages(body)).toString('utf8'));
  assert.equal(out.messages[0].content[0].image_url.url, small);
  assert.notEqual(out.messages[2].content[0].image_url.url, small);
  assert.equal(out.messages[2].content[1].text, 'again');
});

test('the same image sent in many parts counts once per part against the request budget (Codex on #73)', async () => {
  const sizes = [];
  const scale = async (buf, size) => { sizes.push(size.w * size.h); return { buf: png(16, 16), mime: 'image/png' }; };
  const one = url(png(1920, 1080));
  const parts = Array.from({ length: 20 }, () => ({ type: 'image_url', image_url: { url: one } }));
  await enlargeImages(Buffer.from(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: parts }] })), scale);
  assert.equal(sizes.length, 1, 'encoded once');
  assert.ok(sizes[0] * 20 / 1e6 * 1000 <= REQUEST_IMAGE_TOKENS * 1.02, String(sizes[0]));
});

test('videos in one request share one allowance, and the still images get what is left (Codex on #73)', async () => {
  const shares = [];
  const frames = async (buf, history, share) => { shares.push(share); return null; };
  const video = n => ({ type: 'video_url', video_url: { url: 'data:video/mp4;base64,' + Buffer.from('clip' + n).toString('base64') } });
  const body = Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: [video(1), video(2), video(3)] }] }));
  await prepareMedia(body, undefined, frames);
  assert.deepEqual(shares, [VIDEO_BUDGET / 3, VIDEO_BUDGET / 3, VIDEO_BUDGET / 3]);
  const total = 3 * 60 * 4 * (1920 * 1080 / 1e6) * 535;   // three 60 s 1080p clips as they are
  const planned = framePlan(60, 1920, 1080, false, VIDEO_BUDGET / 3);
  assert.ok(planned && planned.n * planned.w * planned.h / 1e6 * 1050 * 3 <= VIDEO_BUDGET * 1.05, String(total));
  // Stills next to videos stay within what the videos left.
  const sizes = [];
  const scale = async (buf, size) => { sizes.push(size.w * size.h); return { buf: png(16, 16), mime: 'image/png' }; };
  const stills = Array.from({ length: 8 }, (_, i) => ({ type: 'image_url', image_url: { url: url(png(1920 + 2 * i, 1080)) } }));
  await prepareMedia(Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: [video(4), ...stills] }] })), scale, async () => null);
  assert.ok(sizes.reduce((a, b) => a + b, 0) / 1e6 * 1000 <= (REQUEST_IMAGE_TOKENS - VIDEO_BUDGET) * 1.02);
});

// Header-only pictures: the budget reads sizes from headers, and the scaler below never decodes them.
const head = (w, h) => { const b = Buffer.alloc(33); b.writeUInt32BE(0x89504e47, 0); b.writeUInt32BE(0x0d0a1a0a, 4);
  b.writeUInt32BE(13, 8); b.write('IHDR', 12, 'ascii'); b.writeUInt32BE(w, 16); b.writeUInt32BE(h, 20); return b; };
// A JPEG whose EXIF (APP1) comes before its size, past the first 64 KiB of base64.
const exifJpeg = (w, h) => { const app1 = Buffer.alloc(4 + 65533, 0); app1.writeUInt16BE(0xffe1, 0); app1.writeUInt16BE(65535, 2);
  const sof = Buffer.from([0xff, 0xc0, 0, 17, 8, h >> 8, h & 255, w >> 8, w & 255, 3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1]);
  return Buffer.concat([Buffer.from([0xff, 0xd8]), app1, app1, sof, Buffer.from([0xff, 0xd9])]); };
const fakeScale = async (_buf, size) => ({ buf: head(size.w, size.h), mime: 'image/png' });
const tokensOf = (messages, from = 0) => messages.slice(from).flatMap(m => Array.isArray(m.content) ? m.content : [])
  .filter(p => p.type === 'image_url').reduce((a, p) => { const d = dimensions(Buffer.from(p.image_url.url.split(',')[1], 'base64'));
    return a + (d ? d.w * d.h / 1e6 * 1000 : TARGET_PIXELS / 1e6 * 1000); }, 0);

test('images that keep their size take their share first; only the others are scaled to what is left', async () => {
  const parts = [...Array.from({ length: 7 }, (_, i) => url(head(4000 + 2 * i, 4000))),
    ...Array.from({ length: 12 }, (_, i) => url(head(1920 + 2 * i, 1080)))].map(u => ({ type: 'image_url', image_url: { url: u } }));
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: parts }] })), fakeScale)).toString());
  const tokens = tokensOf(out.messages);
  assert.ok(tokens <= REQUEST_IMAGE_TOKENS, String(tokens));
  assert.ok(tokens >= REQUEST_IMAGE_TOKENS * 0.95, 'the budget is used: ' + tokens);
});

test('a JPEG with a large EXIF block before its size is measured, and counted against the budget', async () => {
  assert.deepEqual(dimensions(exifJpeg(1920, 1080)), { w: 1920, h: 1080 });
  const parts = Array.from({ length: 12 }, (_, i) => ({ type: 'image_url', image_url: { url: 'data:image/jpeg;base64,' + exifJpeg(1920 + 2 * i, 1080).toString('base64') } }));
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: parts }] })), fakeScale)).toString());
  const tokens = tokensOf(out.messages);
  assert.ok(tokens <= REQUEST_IMAGE_TOKENS, String(tokens));
  assert.ok(tokens > 12 * 1920 * 1080 / 1e6 * 1000, 'still enlarged');
});

test('an image whose size cannot be read counts as a full-size one', async () => {
  const parts = [{ type: 'image_url', image_url: { url: 'data:image/gif;base64,' + Buffer.from('not an image at all, just bytes').toString('base64') } },
    ...Array.from({ length: 12 }, (_, i) => ({ type: 'image_url', image_url: { url: url(head(1924 + 2 * i, 1080)) } }))];
  const out = JSON.parse((await enlargeImages(Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: parts }] })), fakeScale)).toString());
  const tokens = tokensOf(out.messages);   // the GIF is counted as TARGET_PIXELS here too
  assert.ok(tokens <= REQUEST_IMAGE_TOKENS, String(tokens));
});

test('answered images count against the request budget; new ones get only what is left and nothing shrinks', async () => {
  const shot = url(head(1920, 1080));
  const answered = n => Array.from({ length: n }, () => ({ role: 'user', content: [{ type: 'image_url', image_url: { url: shot } }] }))
    .flatMap(m => [m, { role: 'assistant', content: 'seen' }]);
  const fresh = Array.from({ length: 12 }, (_, i) => ({ type: 'image_url', image_url: { url: url(head(1940 + 2 * i, 1080)) } }));
  const body = n => Buffer.from(JSON.stringify({ messages: [...answered(n), { role: 'user', content: fresh }] }));
  const out = JSON.parse((await enlargeImages(body(50), fakeScale)).toString());
  assert.ok(out.messages.slice(0, 100).every(m => typeof m.content === 'string' || m.content[0].image_url.url === shot), 'answered stay');
  const tokens = tokensOf(out.messages);
  assert.ok(tokens <= REQUEST_IMAGE_TOKENS, String(tokens));
  assert.ok(tokensOf(out.messages, 100) > 12 * 1940 * 1080 / 1e6 * 1000, 'new ones still enlarged');
  // Past the budget already: the new ones go as they are (never smaller).
  const calls = [];
  const full = await enlargeImages(body(80), async (b, s) => { calls.push(s); return fakeScale(b, s); });
  assert.equal(calls.length, 0);
  assert.ok(full.equals(body(80)));
});

import { videoParts } from '../gateway/images.mjs';
test('a failed video is not remembered, and is replaced by a note instead of going as it is', async () => {
  const v = 'data:video/mp4;base64,' + Buffer.from('failing clip').toString('base64');
  let n = 0;
  const flaky = async () => { if (n++ === 0) throw new Error('ffmpeg timed out'); return [{ type: 'text', text: '[frames]' }]; };
  const first = await videoParts(v, flaky);
  assert.equal(first.length, 1); assert.equal(first[0].type, 'text'); assert.match(first[0].text, /could not be prepared/);
  assert.deepEqual(await videoParts(v, flaky), [{ type: 'text', text: '[frames]' }], 'tried again');
  const body = Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: [
    { type: 'video_url', video_url: { url: 'data:video/mp4;base64,' + Buffer.from('broken').toString('base64') } }, { type: 'text', text: 'what?' }] }] }));
  const out = JSON.parse((await prepareMedia(body, undefined, async () => { throw new Error('spawn ffmpeg ENOENT'); })).toString());
  assert.deepEqual(out.messages[0].content.map(p => p.type), ['text', 'text']);
  assert.match(out.messages[0].content[0].text, /could not be prepared/);
});

test('the frame cache is capped by bytes, not only by count', async () => {
  let calls = 0;
  const big = async () => { calls++; return [{ type: 'image_url', image_url: { url: 'data:image/png;base64,' + 'A'.repeat(100 * 1024 * 1024) } }]; };
  const clip = i => 'data:video/mp4;base64,' + Buffer.from('cache clip ' + i).toString('base64');
  for (const i of [1, 2, 3]) await videoParts(clip(i), big);
  assert.equal(calls, 3);
  await videoParts(clip(1), big);
  assert.equal(calls, 4, 'the oldest 100 MB entry was let go');
});

import { videoFrames, videoSize, HISTORY_TOTAL, HISTORY_VIDEO_BUDGET } from '../gateway/images.mjs';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

test('review 2026-12-01: a video whose container gives no duration is measured from its stream, then by its packets', async () => {
  const reply = (...outs) => { const asked = []; return { asked, probe: async args => { asked.push(args); return JSON.stringify(outs.shift() ?? {}); } }; };
  // the container's duration
  let r = reply({ streams: [{ width: 1920, height: 1080 }], format: { duration: '61.5' } });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 61.5, w: 1920, h: 1080 });
  assert.equal(r.asked.length, 1);
  // none ("N/A" or missing): the stream's
  r = reply({ streams: [{ width: 1280, height: 720, duration: '42.0' }], format: { duration: 'N/A' } });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 42, w: 1280, h: 720 });
  // neither: packets counted, over the frame rate
  r = reply({ streams: [{ width: 1280, height: 720, duration: 'N/A', avg_frame_rate: '0/0', r_frame_rate: '30/1' }], format: {} },
    { streams: [{ nb_read_packets: '5400', avg_frame_rate: '0/0', r_frame_rate: '30/1' }] });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 180, w: 1280, h: 720 });
  assert.ok(r.asked[1].includes('-count_packets'));
  // round 3: where the last packet ends is the length; the packets over the rate only a lower bound
  r = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '30/1' }], format: {} },
    { streams: [{ nb_read_packets: '120', r_frame_rate: '30/1' }], packets: [{ pts_time: '0.000000' }, { pts_time: '60.000000', duration_time: '1.000000' }, { pts_time: 'N/A' }] });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 61, w: 1280, h: 720 });
  r = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '30/1' }], format: {} },
    { streams: [{ nb_read_packets: '300', r_frame_rate: '30/1' }], packets: [{ pts_time: '2.0' }] });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 10, w: 1280, h: 720 });
  r = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '0/0' }], format: {} },
    { streams: [{ nb_read_packets: '3', r_frame_rate: '0/0' }], packets: [{ pts_time: '0' }, { pts_time: '7.5', duration_time: '0.5' }] });
  assert.deepEqual(await videoSize('f', r.probe), { duration: 8, w: 1280, h: 720 });
  // still nothing to go by (no rate, or a timebase like 1000/1 posing as one): it throws, a note stands in for the video
  for (const rate of ['0/0', '1000/1']) {
    r = reply({ streams: [{ width: 1280, height: 720, avg_frame_rate: '0/0', r_frame_rate: rate }], format: {} },
      { streams: [{ nb_read_packets: '5400', avg_frame_rate: '0/0', r_frame_rate: rate }] });
    await assert.rejects(videoSize('f', r.probe), /cannot be read/);
  }
  r = reply({ streams: [], format: { duration: '10' } });
  await assert.rejects(videoSize('f', r.probe), /cannot be read/);
});

test('review 2026-12-01: a live-recorded webm (no duration in its container) becomes frames, not raw video', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'gw-live-'));
  try {
    const file = path.join(dir, 'live.webm');
    execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=2', '-t', '10', '-c:v', 'libvpx', '-b:v', '50k',
      '-deadline', 'realtime', '-live', '1', '-f', 'webm', file]);
    const probe = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration', '-of', 'json', file]).toString());
    assert.ok(!(Number(probe.format?.duration) > 0), 'the fixture has no container duration');
    const buf = execFileSync('cat', [file]);
    const parts = await videoFrames(buf, true);   // 10 s of 720p: past an answered video's budget
    assert.ok(Array.isArray(parts), 'frames, not the video as it is');
    assert.match(parts[0].text, /10\.0 s long/);
    assert.ok(parts.filter(p => p.type === 'image_url').length >= 8);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('review 2026-12-01 (round 3): a variable-frame-rate capture with no duration is as long as its last frame, not its frames over the rate', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'gw-vfr-'));
  try {
    // 60 frames at 30 fps, then 60 frames a second apart (a MediaRecorder capture that went still): the last at 61 s.
    // Piped out as a live webm, so its container has no duration (120 packets over 30 fps would say 4 s).
    const file = path.join(dir, 'vfr.webm');
    const buf = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=30', '-frames:v', '120',
      '-vf', "setpts='if(lt(N,60),N/30,N-58)/TB'", '-fps_mode', 'vfr', '-c:v', 'libvpx', '-b:v', '200k', '-deadline', 'realtime',
      '-live', '1', '-f', 'webm', 'pipe:1'], { maxBuffer: 64 << 20 });
    writeFileSync(file, buf);
    const probe = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration:stream=duration', '-of', 'json', file]).toString());
    assert.ok(!(Number(probe.format?.duration) > 0) && !(Number(probe.streams?.[0]?.duration) > 0), 'the fixture has no duration');
    const { duration, w, h } = await videoSize(file);
    assert.deepEqual([w, h], [1280, 720]);
    assert.ok(duration >= 61 && duration < 63, String(duration));
    const parts = await videoFrames(buf);           // 61 s of 720p: past a video's budget, so frames
    assert.ok(Array.isArray(parts), 'frames, not the video as it is');
    assert.match(parts[0].text, /6[12]\.\d s long/);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('review 2026-12-01: tiny GIFs are counted by their own size; a screenshot next to them is still enlarged', async () => {
  const gif = (w, h) => execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', `testsrc=size=${w}x${h}`, '-frames:v', '1', '-f', 'gif', 'pipe:1']);
  const gifs = Array.from({ length: 12 }, (_, i) => ({ type: 'image_url', image_url: { url: 'data:image/gif;base64,' + gif(16 + 2 * i, 16).toString('base64') } }));
  assert.deepEqual(dimensions(Buffer.from(gifs[0].image_url.url.split(',')[1], 'base64')), { w: 16, h: 16 });
  const sizes = [];
  const scale = async (b, size) => { sizes.push(size); return fakeScale(b, size); };
  const shot = { type: 'image_url', image_url: { url: url(head(1920, 1080)) } };
  await enlargeImages(Buffer.from(JSON.stringify({ messages: [{ role: 'user', content: [shot, ...gifs] }] })), scale);
  assert.ok(sizes.some(s => s.w * s.h > 1920 * 1080 * 2), JSON.stringify(sizes));
});

test('review 2026-12-01: answered videos share one allowance, so 22 of them and a new one stay within the context', async () => {
  const asked = [];
  const frames = async (_buf, history, share) => { asked.push({ history, share }); return null; };
  const v = n => ({ type: 'video_url', video_url: { url: 'data:video/mp4;base64,' + Buffer.from('answered clip ' + n).toString('base64') } });
  const messages = Array.from({ length: 22 }, (_, i) => [{ role: 'user', content: [v(i)] }, { role: 'assistant', content: 'seen' }]).flat();
  const still = { type: 'image_url', image_url: { url: url(head(320, 240)) } };
  messages.push({ role: 'user', content: [v('new'), still] });
  const sizes = [];
  const scale = async (b, size) => { sizes.push(size); return fakeScale(b, size); };
  await prepareMedia(Buffer.from(JSON.stringify({ messages })), scale, frames);
  const old = asked.filter(a => a.history), fresh = asked.filter(a => !a.history);
  assert.equal(old.length, 22); assert.equal(fresh.length, 1);
  const spent = old.reduce((a, { share }) => a + Math.min(HISTORY_VIDEO_BUDGET, share), 0);
  assert.ok(spent <= HISTORY_TOTAL + 1, String(spent));
  assert.ok(old.every(a => a.share <= HISTORY_VIDEO_BUDGET));
  assert.equal(fresh[0].share, VIDEO_BUDGET);
  assert.ok(spent + VIDEO_BUDGET <= REQUEST_IMAGE_TOKENS, 'the videos stay within the request\'s media allowance (stills get the rest)');
  assert.equal(sizes.length, 1, 'the still image still gets what the videos left');
  // up to HISTORY_TOTAL / HISTORY_VIDEO_BUDGET answered videos each keep their whole summary
  assert.equal(HISTORY_TOTAL / HISTORY_VIDEO_BUDGET >= 4, true);
});

test('review 2026-12-01 (round 4): a video whose timestamps start late is as long as from its first packet to its last', async () => {
  const reply = (...outs) => async () => JSON.stringify(outs.shift() ?? {});
  // 300 s starting at 600 s: 300 s, not 900 s
  let probe = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '30/1', start_time: '600.000000' }], format: { start_time: '600.000000' } },
    { streams: [{ nb_read_packets: '9000', r_frame_rate: '30/1' }], packets: [{ pts_time: '600.000000' }, { pts_time: '899.000000', duration_time: '1.000000' }] });
  assert.deepEqual(await videoSize('f', probe), { duration: 300, w: 1280, h: 720 });
  // a variable rate that went still, starting at 600 s: the packets over the rate (4 s) stay only a lower bound
  probe = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '30/1' }], format: {} },
    { streams: [{ nb_read_packets: '120', r_frame_rate: '30/1' }], packets: [{ pts_time: '600' }, { pts_time: 'N/A' }, { pts_time: '660', duration_time: '1' }] });
  assert.deepEqual(await videoSize('f', probe), { duration: 61, w: 1280, h: 720 });
});

test('review 2026-12-01 (round 4): a 5 s live webm written with -output_ts_offset 600 reads 5 s and is not left out', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'gw-offset-'));
  try {
    const file = path.join(dir, 'offset.webm');
    execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=2', '-t', '5', '-c:v', 'libvpx', '-b:v', '50k',
      '-deadline', 'realtime', '-output_ts_offset', '600', '-live', '1', '-f', 'webm', file]);
    const probe = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration,start_time', '-of', 'json', file]).toString());
    assert.ok(!(Number(probe.format?.duration) > 0), 'the fixture has no container duration');
    assert.ok(Number(probe.format?.start_time) >= 599, 'the fixture starts at 600 s');
    const { duration, w, h } = await videoSize(file);
    assert.deepEqual([w, h], [1280, 720]);
    assert.ok(duration > 4 && duration < 6, String(duration));
    // a short video: frames, or the video as it is (null) - never a failure that puts the note in its place
    const parts = await videoFrames(execFileSync('cat', [file]), true);
    assert.ok(parts === null || (Array.isArray(parts) && /5\.0 s long/.test(parts[0].text)), JSON.stringify(parts?.[0]));
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('review 2026-12-01 (round 5): an MKV whose sound starts at 0 s and picture at 3 s is sampled across its picture, labelled on its timeline', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'gw-late-'));
  try {
    // 8 s of sound from 0 s, 5 s of picture from 3 s (-itsoffset), written to a pipe: the MKV has no duration
    const buf = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=8', '-itsoffset', '3',
      '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=10:duration=5', '-map', '0:a', '-map', '1:v', '-c:v', 'libvpx', '-b:v', '200k',
      '-deadline', 'realtime', '-c:a', 'libopus', '-f', 'matroska', 'pipe:1'], { maxBuffer: 64 << 20 });
    const file = path.join(dir, 'late.mkv');
    writeFileSync(file, buf);
    const probe = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration,start_time:stream=start_time', '-of', 'json', file]).toString());
    assert.ok(!(Number(probe.format?.duration) > 0), 'the fixture has no container duration');
    assert.ok(Math.abs(Number(probe.format?.start_time)) < 0.1, 'the file starts at 0 s (its sound)');
    const size = await videoSize(file);
    assert.ok(size.duration > 4.9 && size.duration < 5.2, JSON.stringify(size));
    assert.ok(size.start > 2.9 && size.start < 3.1, JSON.stringify(size));
    const parts = await videoFrames(buf, false, 5000);   // a small share: 8 frames
    assert.ok(Array.isArray(parts), 'frames');
    const images = parts.filter(p => p.type === 'image_url').map(p => p.image_url.url);
    assert.equal(images.length, 8);
    assert.equal(new Set(images).size, 8, 'every frame is a different moment, none a copy of the first');
    const labels = parts.filter(p => p.type === 'text' && /^\[t=/.test(p.text)).map(p => Number(/t=([\d.]+)s/.exec(p.text)[1]));
    assert.equal(labels[0], 3, 'the first frame is labelled where the picture starts');
    assert.ok(labels[7] > 7 && labels[7] < 8, String(labels));
    assert.match(parts[0].text, /8\.0 s long; its picture runs from 3\.0 s/);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('review 2026-12-01 (round 5): with no packet time, where the picture starts comes from its stream, against the container\'s start', async () => {
  const reply = (...outs) => async () => JSON.stringify(outs.shift() ?? {});
  let probe = reply({ streams: [{ width: 1280, height: 720, r_frame_rate: '10/1', start_time: '3.000000' }], format: { start_time: '0.000000' } },
    { streams: [{ nb_read_packets: '50', r_frame_rate: '10/1' }], packets: [{ pts_time: 'N/A' }] });
  assert.deepEqual(await videoSize('f', probe), { duration: 5, w: 1280, h: 720, start: 3 });
  // a container duration counts from the container's start: the picture's own length is what is left after it starts
  probe = reply({ streams: [{ width: 1280, height: 720, start_time: '3.000000' }], format: { start_time: '0.000000', duration: '8.000000' } });
  assert.deepEqual(await videoSize('f', probe), { duration: 5, w: 1280, h: 720, start: 3 });
});

test('review round 6: a portrait phone video (rotation side data) gives portrait frames at its own aspect, new and answered', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'gw-rot-'));
  try {
    const file = path.join(dir, 'p.mp4');
    // 30 s of 1920x1080 stored landscape, shown turned a quarter (a phone held upright)
    execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=1920x1080:rate=1', '-t', '30', '-c:v', 'libx264',
      '-preset', 'ultrafast', '-crf', '45', '-pix_fmt', 'yuv420p', file]);
    const rotated = path.join(dir, 'r.mp4');
    execFileSync('ffmpeg', ['-v', 'error', '-y', '-display_rotation', '90', '-i', file, '-c', 'copy', rotated]);
    const size = await videoSize(rotated);
    assert.deepEqual([size.w, size.h], [1080, 1920], 'the size as it is shown, not as it is stored');
    const buf = execFileSync('cat', [rotated]);
    for (const history of [false, true]) {
      const parts = await videoFrames(buf, history);
      assert.ok(Array.isArray(parts), 'past the budget: frames');
      for (const p of parts.filter(p => p.type === 'image_url')) {
        const d = dimensions(Buffer.from(p.image_url.url.split(',')[1], 'base64'));
        assert.ok(d.h > d.w, `portrait frame, got ${d.w}x${d.h}`);
        assert.ok(Math.abs(d.h / d.w - 1920 / 1080) < 0.02, `aspect kept, got ${d.w}x${d.h}`);
      }
    }
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('review round 6: a phone photo turned by its EXIF orientation is enlarged upright at its own aspect, not stretched', async () => {
  // EXIF APP1 (big-endian TIFF, IFD0 with one entry: Orientation) put right after the JPEG's SOI
  const oriented = (buf, o) => {
    const tiff = Buffer.alloc(26); tiff.write('MM', 0, 'ascii'); tiff.writeUInt16BE(42, 2); tiff.writeUInt32BE(8, 4);
    tiff.writeUInt16BE(1, 8); tiff.writeUInt16BE(0x0112, 10); tiff.writeUInt16BE(3, 12); tiff.writeUInt32BE(1, 14); tiff.writeUInt16BE(o, 18);
    const app1 = Buffer.concat([Buffer.from('Exif\0\0', 'binary'), tiff]);
    const head = Buffer.from([0xff, 0xe1, 0, 0]); head.writeUInt16BE(app1.length + 2, 2);
    return Buffer.concat([buf.subarray(0, 2), head, app1, buf.subarray(2)]);
  };
  const base = jpg(800, 600);
  for (const [o, portrait] of [[6, true], [8, true], [5, true], [3, false], [1, false]]) {
    const url = 'data:image/jpeg;base64,' + oriented(base, o).toString('base64');
    const out = await enlargedURL(url);
    assert.notEqual(out, url, `orientation ${o}: enlarged`);
    const d = dimensions(Buffer.from(out.split(',')[1], 'base64'));
    assert.equal(d.h > d.w, portrait, `orientation ${o}: ${d.w}x${d.h}`);
    const long = Math.max(d.w, d.h) / Math.min(d.w, d.h);
    assert.ok(Math.abs(long - 800 / 600) < 0.01, `orientation ${o}: aspect kept, got ${d.w}x${d.h}`);
  }
});
