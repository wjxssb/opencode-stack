import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { SwitchManager, GatewayError } from '../gateway/gateway.mjs';
const config = JSON.parse(fs.readFileSync(new URL('../gateway/config.json', import.meta.url)));
const N = 'qwen38-27b-dense', F = 'qwen38-flash-next-reap320';
function fixture(current = N) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trigger-switch-')); fs.mkdirSync(path.join(root, 'state'));
  let active = current; const events = [];
  const host = {
    ready: async m => active === m ? { pid: m === N ? 101 : 102 } : null,
    unit: async s => ({ ActiveState: active && config.models[active].service === s ? 'active' : 'inactive' }),
    live: u => u.ActiveState === 'active', busy: async () => false,
    stop: async m => { events.push(['stop', m]); if (active === m) active = null; },
    releaseGate: async () => { assert.equal(active, null); events.push(['release']); },
    start: async m => { assert.equal(active, null); events.push(['start', m]); active = m; return { pid: m === N ? 101 : 102 }; }
  };
  return { root, host, events, manager: new SwitchManager(config, host, () => {}, root), cleanup: () => fs.rmSync(root, { recursive: true, force: true }) };
}
test('model selection is record-only: no stop/start, last choice remembered', () => {
  const f = fixture(); try {
    f.manager.activeModel = N; f.manager.state = 'ready';
    f.manager.recordSelection(F, 'sel-1');
    f.manager.recordSelection(N, 'sel-2');
    f.manager.recordSelection(F, 'sel-3');
    assert.deepEqual(f.events, []);
    assert.equal(f.manager.activeModel, N);
    assert.equal(f.manager.desiredModel, F);
    assert.equal(JSON.parse(fs.readFileSync(path.join(f.root, 'state/desired-model.json'))).model, F);
  } finally { f.cleanup(); }
});
test('trigger chat request after selections performs one switch and resumes', async () => {
  const f = fixture(); try {
    f.manager.activeModel = N; f.manager.state = 'ready';
    f.manager.recordSelection(F, 'sel-1');
    f.manager.recordSelection(F, 'sel-2');
    const trigger = await f.manager.acquire(F, 'trigger-1');
    assert.equal(f.manager.activeModel, F);
    assert.deepEqual(f.events, [['stop', N], ['stop', F], ['release'], ['start', F]]);
    trigger.release();
    const followup = await f.manager.acquire(F, 'followup-1');
    followup.release();
    assert.equal(f.events.filter(e => e[0] === 'start').length, 1);
  } finally { f.cleanup(); }
});
test('in-flight chat lease is untouched by later selections', async () => {
  const f = fixture(); try {
    f.manager.activeModel = N; f.manager.state = 'ready';
    const inflight = await f.manager.acquire(N, 'inflight-1');
    f.manager.recordSelection(F, 'sel-1');
    f.manager.recordSelection(F, 'sel-2');
    assert.deepEqual(f.events, []);
    assert.equal(f.manager.activeModel, N);
    inflight.release();
    const next = await f.manager.acquire(F, 'next-1');
    next.release();
    assert.equal(f.manager.activeModel, F);
  } finally { f.cleanup(); }
});
test('automatic recovery never switches a healthy resident backend on selection drift', async () => {
  const f = fixture(); try {
    f.manager.activeModel = N; f.manager.state = 'ready';
    f.manager.recordSelection(F, 'sel-drift');
    await f.manager.recover();
    await f.manager.recover();
    assert.deepEqual(f.events, []);
    assert.equal(f.manager.activeModel, N);
  } finally { f.cleanup(); }
});
test('failed trigger cleans up and reports instead of pending forever', async () => {  const f = fixture(); try {
    f.manager.activeModel = N; f.manager.state = 'ready';
    f.host.start = async () => { throw new GatewayError('target_model_start_failed', 503, 'boom'); };
    await assert.rejects(f.manager.acquire(F, 'trigger-fail'), /target_model_start_failed/);
    assert.equal(f.manager.queue.length, 0);
    assert.equal(f.manager.pendingModel, null);
    assert.ok(f.manager.activeModel === N || f.manager.activeModel === null);
  } finally { f.cleanup(); }
});
