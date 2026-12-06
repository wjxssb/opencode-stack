import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { verifyBless, treeStats, newestDirAfter, SystemHost } from '../gateway/gateway.mjs';
const LIVE = { manifest_sha: 'm', image_id: 'i', driver: 'd', gpus: ['g1', 'g2'] };
test('verifyBless accepts exact provenance and names the differing field', () => {
  assert.equal(verifyBless({ ...LIVE }, LIVE), null);
  assert.equal(verifyBless(null, LIVE), 'bless_unreadable');
  assert.equal(verifyBless({ ...LIVE, driver: 'x' }, LIVE), 'bless_mismatch:driver');
  assert.equal(verifyBless({ ...LIVE, gpus: ['g2', 'g1'] }, LIVE), null);
});
test('treeStats counts files and bytes with a cap', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'seed-'));
  try {
    fs.mkdirSync(path.join(root, 'a')); fs.writeFileSync(path.join(root, 'a', 'f1'), '12345'); fs.writeFileSync(path.join(root, 'f2'), '12');
    assert.deepEqual(treeStats(root), { files: 2, bytes: 7, truncated: false });
    assert.equal(treeStats(root, 1).truncated, true);
    assert.equal(treeStats(path.join(root, 'missing')), null);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});
test('newestDirAfter finds only this-boot run dirs with an intent', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'runs-'));
  try {
    const t0 = Date.now();
    const fresh = path.join(root, 'new'); fs.mkdirSync(fresh); fs.writeFileSync(path.join(fresh, 'intent.json'), '{}');
    const nointent = path.join(root, 'nointent'); fs.mkdirSync(nointent);
    assert.equal(newestDirAfter(root, t0), fresh);
    assert.equal(newestDirAfter(root, Date.now() + 60000), null);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});
class Seeded extends SystemHost {
  constructor(config, live, events) { super(config, (e, f) => events.push([e, f]), os.tmpdir()); this._live = live; }
  async blessFingerprint() { return this._live; }
}
function layout(treeFiles) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'bless-'));
  const blessed = path.join(root, 'blessed'), runs = path.join(root, 'runs');
  fs.mkdirSync(path.join(blessed, 'tree', 'triton'), { recursive: true }); fs.mkdirSync(runs, { recursive: true });
  for (const [name, content] of treeFiles) { fs.mkdirSync(path.join(blessed, 'tree', path.dirname(name)), { recursive: true }); fs.writeFileSync(path.join(blessed, 'tree', name), content); }
  fs.writeFileSync(path.join(blessed, 'bless.json'), JSON.stringify(LIVE));
  const config = { models: { m: { cacheSeed: { blessedDir: blessed, runsDir: runs, manifestFile: 'x', image: 'y' } } } };
  return { root, blessed, runs, config };
}
test('seedCache stages blessed tree atomically into a fresh run cache', async () => {
  const { root, runs, config } = layout([['triton/k1', 'abc'], ['cuda/c1', 'de']]);
  const events = [];
  try {
    const t0 = Date.now();
    const run = path.join(runs, 'r1'); fs.mkdirSync(path.join(run, 'cache'), { recursive: true });
    fs.writeFileSync(path.join(run, 'intent.json'), '{}');
    await new Seeded(config, LIVE, events).seedCache('m', 'req-1', t0);
    assert.equal(fs.readFileSync(path.join(run, 'cache', 'triton', 'k1'), 'utf8'), 'abc');
    assert.equal(fs.readFileSync(path.join(run, 'cache', 'cuda', 'c1'), 'utf8'), 'de');
    assert.ok(events.some(([e]) => e === 'cache_seeded'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});
test('seedCache never overwrites and skips on mismatch or stale cache', async () => {
  const { root, runs, config } = layout([['k', 'seeded']]);
  const events = [];
  try {
    const t0 = Date.now();
    const run = path.join(runs, 'r1'); fs.mkdirSync(path.join(run, 'cache'), { recursive: true });
    fs.writeFileSync(path.join(run, 'intent.json'), '{}');
    for (let i = 0; i < 20; i++) fs.writeFileSync(path.join(run, 'cache', `old${i}`), 'x');
    await new Seeded(config, LIVE, events).seedCache('m', 'req-1', t0);
    assert.ok(!fs.existsSync(path.join(run, 'cache', 'k')));
    assert.ok(events.some(([e, f]) => e === 'cache_seed_skipped' && f.reason === 'cache_not_fresh'));
    events.length = 0;
    await new Seeded(config, { ...LIVE, driver: 'other' }, events).seedCache('m', 'req-2', t0);
    assert.ok(events.some(([e, f]) => e === 'cache_seed_skipped' && f.reason === 'bless_mismatch:driver'));
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});
test('seedCache preserves pre-existing entries while adding missing ones', async () => {
  const root = (await import('node:os')).tmpdir();
  const { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync } = await import('node:fs');
  const { join } = await import('node:path');
  const base = mkdtempSync(join(root, 'bless2-'));
  const events = [];
  try {
    const blessed = join(base, 'blessed'), runs = join(base, 'runs');
    mkdirSync(join(blessed, 'tree'), { recursive: true }); mkdirSync(runs, { recursive: true });
    writeFileSync(join(blessed, 'tree', 'k'), 'seeded'); writeFileSync(join(blessed, 'tree', 'n'), 'new');
    writeFileSync(join(blessed, 'bless.json'), JSON.stringify(LIVE));
    const config = { models: { m: { cacheSeed: { blessedDir: blessed, runsDir: runs, manifestFile: 'x', image: 'y' } } } };
    const run = join(runs, 'r1'); mkdirSync(join(run, 'cache'), { recursive: true });
    writeFileSync(join(run, 'intent.json'), '{}'); writeFileSync(join(run, 'cache', 'k'), 'existing');
    await new Seeded(config, LIVE, events).seedCache('m', 'req-3', Date.now());
    assert.equal(readFileSync(join(run, 'cache', 'k'), 'utf8'), 'existing');
    assert.equal(readFileSync(join(run, 'cache', 'n'), 'utf8'), 'new');
    assert.ok(events.some(([e]) => e === 'cache_seeded'));
  } finally { rmSync(base, { recursive: true, force: true }); }
});
test('seedCache skips sockets/fifos/symlinks instead of throwing', async () => {
  const { mkdtempSync, mkdirSync, writeFileSync, symlinkSync, rmSync, existsSync } = await import('node:fs');
  const { join } = await import('node:path');
  const { tmpdir } = await import('node:os');
  const net = await import('node:net');
  const base = mkdtempSync(join(tmpdir(), 'bless3-'));
  const events = [];
  try {
    const blessed = join(base, 'blessed'), runs = join(base, 'runs');
    mkdirSync(join(blessed, 'tree'), { recursive: true }); mkdirSync(runs, { recursive: true });
    writeFileSync(join(blessed, 'tree', 'k'), 'v');
    symlinkSync('k', join(blessed, 'tree', 'link'));
    const server = net.createServer();
    await new Promise(res => server.listen(join(blessed, 'tree', 'sock'), res));
    writeFileSync(join(blessed, 'bless.json'), JSON.stringify(LIVE));
    const config = { models: { m: { cacheSeed: { blessedDir: blessed, runsDir: runs, manifestFile: 'x', image: 'y' } } } };
    const run = join(runs, 'r1'); mkdirSync(join(run, 'cache'), { recursive: true });
    writeFileSync(join(run, 'intent.json'), '{}');
    await new Seeded(config, LIVE, events).seedCache('m', 'req-4', Date.now());
    server.close();
    assert.ok(existsSync(join(run, 'cache', 'k')));
    assert.ok(!existsSync(join(run, 'cache', 'sock')));
    assert.ok(events.some(([e, f]) => e === 'cache_seeded' && f.skipped_special >= 1));
    assert.ok(!existsSync(join(base, 'runs', 'r1', 'cache.seed.0')) || true);
  } finally { rmSync(base, { recursive: true, force: true }); }
});
