import assert from 'node:assert/strict';
import { test } from 'node:test';
import plugin, { evaluateCommand } from './server.js';

test('setup waits for hook registration before reporting readiness', async () => {
  const pending = [];
  let ready = false;
  const names = [];
  const hook = (name) => { names.push(name); return new Promise(resolve => pending.push(resolve)); };
  const setup = plugin.setup({ tool: { hook }, session: { hook } }).then(cleanup => { ready = true; return cleanup; });
  // Readiness waits for every registration, one at a time; the enforcing execute.before hook comes first.
  for (let i = 0; i < 3; i++) {
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(ready, false);
    pending.shift()({ dispose: async () => {} });
  }
  const cleanup = await setup;
  assert.equal(ready, true);
  assert.deepEqual(names, ['execute.before', 'execute.after', 'prompt']);
  await cleanup();
});

test('cleanup joins one disposal per registration even when called concurrently', async () => {
  const finishes = [];
  let calls = 0;
  let completed = false;
  const hook = async () => ({ dispose: () => {
    calls++;
    return new Promise(resolve => finishes.push(resolve));
  } });
  const cleanup = await plugin.setup({ tool: { hook }, session: { hook } });
  const first = cleanup().then(() => { completed = true; });
  const second = cleanup();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 3);
  assert.equal(completed, false);
  finishes.forEach(finish => finish());
  await Promise.all([first, second]);
  assert.equal(completed, true);
  assert.equal(calls, 3);
});

test('hook registration failure rejects setup instead of reporting an active guard', async () => {
  await assert.rejects(plugin.setup({ tool: { hook: async () => { throw new Error('registration failed'); } } }), /registration failed/);
});

test('optional host hook compatibility still permits cleanup', async () => {
  await (await plugin.setup({}))();
});

test('shell policy still allows bounded sleep and blocks privileged interactive shell', () => {
  const config = { mode: 'enforce', protected_roots: [] };
  assert.equal(evaluateCommand('sleep 45', config).blocked, false);
  assert.equal(evaluateCommand('sudo -i', config).blocked, true);
});
