import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import { createGateway, sseUsage, withCachedTokens } from '../gateway/gateway.mjs';
const base = JSON.parse(fs.readFileSync(new URL('../gateway/config.json', import.meta.url)));
const N = 'qwen38-27b-dense';
const usageEvent = (usage) => `data: ${JSON.stringify({ id: 'c', choices: [], usage })}\n\n`;

test('usage events are recognized and gain exact cached tokens without other changes', () => {
  const event = usageEvent({ prompt_tokens: 100, completion_tokens: 2, total_tokens: 102, prompt_tokens_details: null });
  assert.equal(sseUsage('data: {"choices":[{"delta":{"content":"hi"}}],"usage":null}\n\n'), undefined);
  assert.equal(sseUsage('data: [DONE]\n\n'), undefined);
  assert.equal(sseUsage(event).prompt_tokens, 100);
  const rewritten = withCachedTokens(event, 64);
  assert.ok(rewritten.endsWith('\n\n'));
  assert.deepEqual(JSON.parse(rewritten.slice(6)).usage, { prompt_tokens: 100, completion_tokens: 2, total_tokens: 102,
    prompt_tokens_details: { cached_tokens: 64 } });
  assert.equal(sseUsage(withCachedTokens(event.replaceAll('\n', '\r\n'), 64)).prompt_tokens_details.cached_tokens, 64);
  // A backend-reported value and impossible deltas are left untouched.
  const reported = usageEvent({ prompt_tokens: 100, prompt_tokens_details: { cached_tokens: 10 } });
  assert.equal(withCachedTokens(reported, 64), reported);
  assert.equal(withCachedTokens(event, 101), event);
  assert.equal(withCachedTokens(event, -1), event);
});

async function fixture(hold) {
  let cached = 1000, release;
  const upstream = http.createServer(async (req, res) => {
    if (req.url === '/metrics') {
      res.end(`vllm:prompt_tokens_cached_total{engine="0",model_name="m"} ${cached}.0\n`);
      return;
    }
    for await (const _ of req);
    const content = req.headers['x-plain'] ? 'application/json' : 'text/event-stream';
    res.writeHead(200, { 'content-type': content });
    if (content === 'application/json') return res.end(JSON.stringify({ usage: { prompt_tokens: 50 } }));
    res.write('data: {"choices":[{"delta":{"content":"hello"}}],"usage":null}\n\n');
    cached += 40;
    if (hold) await new Promise(resolve => { release = resolve; hold(resolve); });
    res.write(usageEvent({ prompt_tokens: 50, completion_tokens: 1, total_tokens: 51, prompt_tokens_details: null }));
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => upstream.listen(0, '127.0.0.1', resolve));
  const port = upstream.address().port;
  const config = { ...base, models: { ...base.models, [N]: { ...base.models[N], port, metricsPort: port } } };
  const manager = { acquire: async () => ({ release() {} }), recordSelection() {}, status: async () => ({}) };
  const gateway = createGateway(config, manager);
  await new Promise(resolve => gateway.listen(0, '127.0.0.1', resolve));
  const send = (headers = {}) => fetch(`http://127.0.0.1:${gateway.address().port}/v1/chat/completions`, {
    method: 'POST', headers: { 'content-type': 'application/json', ...headers },
    body: JSON.stringify({ model: N, stream: true, messages: [] }) }).then(response => response.text());
  return { send, close: () => { gateway.close(); upstream.close(); }, release: () => release?.() };
}
const cachedIn = body => body.split('\n\n').map(sseUsage).find(Boolean)?.prompt_tokens_details?.cached_tokens;

test('a request alone in flight reports the exact cached-token delta in its usage', async () => {
  const f = await fixture();
  try {
    const body = await f.send();
    assert.ok(body.includes('"content":"hello"'));
    assert.ok(body.endsWith('data: [DONE]\n\n'));
    assert.equal(cachedIn(body), 40);
    assert.equal(JSON.parse((await f.send({ 'x-plain': '1' }))).usage.prompt_tokens_details, undefined);
  } finally { f.close(); }
});

test('overlapping requests never report an ambiguous delta', async () => {
  const waiting = [];
  const f = await fixture(resolve => waiting.push(resolve));
  try {
    const first = f.send();
    while (waiting.length < 1) await new Promise(resolve => setTimeout(resolve, 10));
    const second = f.send();
    while (waiting.length < 2) await new Promise(resolve => setTimeout(resolve, 10));
    for (const resolve of waiting) resolve();
    const bodies = await Promise.all([first, second]);
    for (const body of bodies) {
      assert.ok(body.endsWith('data: [DONE]\n\n'));
      assert.equal(cachedIn(body), undefined);
    }
  } finally { f.close(); }
});
