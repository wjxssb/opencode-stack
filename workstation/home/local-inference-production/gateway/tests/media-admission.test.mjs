import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { execFileSync } from 'node:child_process';
import { createGateway, createMediaAdmitter } from '../gateway/gateway.mjs';
import { prepareMedia, videoParts, enlargedURL } from '../gateway/images.mjs';

const smallPng = execFileSync('ffmpeg', [
  '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=128x128', '-frames:v', '1', '-f', 'image2', '-c:v', 'png', 'pipe:1',
]);
const imageUrl = 'data:image/png;base64,' + smallPng.toString('base64');

test('prepareMedia aborts scaling and video preparation promptly without caching failures', async () => {
  const ac = new AbortController();
  let scaleCalls = 0;
  const body = Buffer.from(JSON.stringify({
    messages: [{ role: 'user', content: [{ type: 'image_url', image_url: { url: imageUrl } }] }],
  }));
  const pending = prepareMedia(body, async (_buf, _size, signal) => {
    scaleCalls++;
    await new Promise((resolve, reject) => {
      const onAbort = () => reject(Object.assign(new Error('aborted'), { name: 'AbortError', code: 'ABORT_ERR' }));
      if (signal?.aborted) return onAbort();
      signal?.addEventListener('abort', onAbort, { once: true });
    });
    return { buf: smallPng, mime: 'image/png' };
  }, undefined, { signal: ac.signal });
  setTimeout(() => ac.abort(), 20);
  await assert.rejects(pending, err => err?.name === 'AbortError' || err?.code === 'ABORT_ERR');
  assert.equal(scaleCalls, 1);

  // An aborted enlargement must not be memoized as a permanent failure.
  let retryCalls = 0;
  const out = await enlargedURL(imageUrl, async (buf, size) => {
    retryCalls++;
    return { buf, mime: 'image/png' };
  });
  assert.equal(retryCalls, 1);
  assert.ok(out.startsWith('data:image/png;base64,'));

  // Aborted video frames must rethrow AbortError instead of turning into UNPREPARED text or caching.
  const vac = new AbortController();
  const videoUrl = 'data:video/mp4;base64,' + Buffer.from('fake-mp4').toString('base64');
  let frameCalls = 0;
  const vpending = videoParts(videoUrl, async (_buf, _h, _s, signal) => {
    frameCalls++;
    await new Promise((_r, reject) => signal?.addEventListener('abort', () =>
      reject(Object.assign(new Error('aborted'), { name: 'AbortError', code: 'ABORT_ERR' })), { once: true }));
    return null;
  }, false, undefined, vac.signal);
  setTimeout(() => vac.abort(), 20);
  await assert.rejects(vpending, err => err?.name === 'AbortError' || err?.code === 'ABORT_ERR');
  assert.equal(frameCalls, 1);
});

test('createMediaAdmitter caps concurrency, rejects queue overflow, and cancels queued waiters', async () => {
  const admit = createMediaAdmitter(2, 1);
  let active = 0, peak = 0;
  const releases = [];
  const runSlow = signal => admit(signal, async s => {
    active++; peak = Math.max(peak, active);
    await new Promise((resolve, reject) => {
      if (s?.aborted) return reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
      releases.push(resolve);
      s?.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })), { once: true });
    });
    active--;
    return 'ok';
  });

  const c1 = new AbortController(), c2 = new AbortController(), c3 = new AbortController(), c4 = new AbortController();
  const p1 = runSlow(c1.signal);
  const p2 = runSlow(c2.signal);
  const p3 = runSlow(c3.signal); // queued
  await assert.rejects(runSlow(c4.signal), err => err?.code === 'media_queue_full' && err?.status === 503);

  c3.abort();
  await assert.rejects(p3, err => err?.code === 'client_disconnected' && err?.status === 499);
  assert.equal(peak, 2);

  while (releases.length) releases.shift()();
  assert.deepEqual(await Promise.all([p1, p2]), ['ok', 'ok']);
});

test('gateway bounds concurrent media preparation and aborts disconnected clients before acquiring a model lease', async () => {
  const upstream = http.createServer((req, res) => {
    req.resume();
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ id: 'chatcmpl-1', choices: [{ message: { role: 'assistant', content: 'ok' } }] }));
  });
  await new Promise(resolve => upstream.listen(0, '127.0.0.1', resolve));
  const upstreamPort = upstream.address().port;

  let activePrep = 0, peakPrep = 0, startedPrep = 0, abortedPrep = 0, acquireCalls = 0;
  const gates = [];
  const fakePrepare = async (body, _scale, _frames, opts) => {
    const signal = opts?.signal;
    startedPrep++;
    activePrep++;
    peakPrep = Math.max(peakPrep, activePrep);
    try {
      await new Promise((resolve, reject) => {
        if (signal?.aborted) return reject(Object.assign(new Error('aborted'), { name: 'AbortError', code: 'ABORT_ERR' }));
        const done = () => { signal?.removeEventListener('abort', onAbort); resolve(); };
        const onAbort = () => {
          abortedPrep++;
          const idx = gates.indexOf(done);
          if (idx >= 0) gates.splice(idx, 1);
          reject(Object.assign(new Error('aborted'), { name: 'AbortError', code: 'ABORT_ERR' }));
        };
        signal?.addEventListener('abort', onAbort, { once: true });
        gates.push(done);
      });
      return body;
    } finally {
      activePrep--;
    }
  };

  const config = {
    host: '127.0.0.1',
    port: 0,
    defaultModel: 'm',
    mediaConcurrency: 1,
    mediaQueueLimit: 1,
    models: { m: { name: 'M', port: upstreamPort, enabled: true } },
    aliases: {},
  };
  const manager = {
    closed: false,
    activeModel: 'm',
    async acquire(_model, _id, signal) {
      acquireCalls++;
      if (signal?.aborted) throw new Error('aborted');
      return { model: 'm', release: () => {} };
    },
    async status() { return { state: 'ready' }; },
  };
  const gw = createGateway(config, manager, () => {}, fakePrepare);
  await new Promise(resolve => gw.listen(0, '127.0.0.1', resolve));
  const port = gw.address().port;

  try {
    const payload = JSON.stringify({ model: 'm', messages: [{ role: 'user', content: [{ type: 'image_url', image_url: { url: imageUrl } }] }] });
    const send = () => {
      const req = http.request({
        host: '127.0.0.1', port, path: '/v1/chat/completions', method: 'POST',
        headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(payload) },
      });
      const resp = new Promise((resolve, reject) => {
        req.on('response', res => {
          const chunks = [];
          res.on('data', d => chunks.push(d));
          res.on('end', () => resolve({ status: res.statusCode, body: Buffer.concat(chunks).toString() }));
        });
        req.on('error', reject);
      });
      req.end(payload);
      return { req, resp };
    };

    const r1 = send(); // active in prepareMedia
    const r2 = send(); // queued behind r1
    await new Promise(r => setTimeout(r, 40));
    const r3 = send(); // rejected 503 media_queue_full
    const res3 = await r3.resp;
    assert.equal(res3.status, 503);
    assert.match(res3.body, /media_queue_full/);

    // Disconnect the queued client before r1 finishes: r2 must not start prepareMedia or acquire a model lease.
    r2.req.destroy();
    await assert.rejects(r2.resp);

    // Disconnect the active request mid-preparation: fakePrepare observes abort and never calls manager.acquire.
    await new Promise(r => setTimeout(r, 20));
    r1.req.destroy();
    await assert.rejects(r1.resp);
    await new Promise(r => setTimeout(r, 40));

    assert.equal(peakPrep, 1);
    assert.equal(startedPrep, 1);
    assert.equal(abortedPrep, 1);
    assert.equal(acquireCalls, 0);

    // Next fresh request proceeds cleanly after abort freed the media slot.
    const r4 = send();
    while (!gates.length) await new Promise(r => setTimeout(r, 10));
    gates.shift()();
    const res4 = await r4.resp;
    assert.equal(res4.status, 200);
    assert.equal(acquireCalls, 1);
  } finally {
    gw.closeAllConnections?.();
    upstream.closeAllConnections?.();
    gw.close();
    upstream.close();
  }
});
