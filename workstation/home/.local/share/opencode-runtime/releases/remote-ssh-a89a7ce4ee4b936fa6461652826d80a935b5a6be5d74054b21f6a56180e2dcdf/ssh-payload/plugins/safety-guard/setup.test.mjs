import assert from 'node:assert/strict';
import { test } from 'node:test';
import plugin, { evaluateCommand } from './server.js';

test('setup waits for hook registration before reporting readiness', async () => {
  let register;
  let ready = false;
  let hookName;
  const setup = plugin.setup({ tool: { hook(name) {
    hookName = name;
    return new Promise(resolve => { register = resolve; });
  } } }).then(cleanup => { ready = true; return cleanup; });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ready, false);
  assert.equal(hookName, 'execute.before');
  register({ dispose: async () => {} });
  const cleanup = await setup;
  assert.equal(ready, true);
  await cleanup();
});

test('cleanup joins one registration disposal even when called concurrently', async () => {
  let finish;
  let calls = 0;
  let completed = false;
  const cleanup = await plugin.setup({ tool: { hook: async () => ({ dispose: () => {
    calls++;
    return new Promise(resolve => { finish = resolve; });
  } }) } });
  const first = cleanup().then(() => { completed = true; });
  const second = cleanup();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 1);
  assert.equal(completed, false);
  finish();
  await Promise.all([first, second]);
  assert.equal(completed, true);
  assert.equal(calls, 1);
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
