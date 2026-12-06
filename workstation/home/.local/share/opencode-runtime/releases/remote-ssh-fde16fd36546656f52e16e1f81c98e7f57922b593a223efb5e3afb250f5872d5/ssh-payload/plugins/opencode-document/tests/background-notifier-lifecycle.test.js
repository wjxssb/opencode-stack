import assert from 'node:assert/strict';
import { test } from 'node:test';
import { registerBackgroundNotifier, runBackground, backgroundTasks, setBackgroundNotifier } from '../src/scheduler.js';

const tick = () => new Promise(resolve => setImmediate(resolve));
let sequence = 0;
function pending(registration, sessionID, key = `notifier-${++sequence}`) {
  let settle;
  const task = registration.run(() => runBackground(key, { sessionID }, () => new Promise(resolve => { settle = resolve; })));
  return { task, key, finish: async () => { await tick(); settle(); await task.promise; await tick(); } };
}

test('disposing Location A preserves Location B and binds each ongoing task to its submitter', async () => {
  const sent = [];
  const a = registerBackgroundNotifier(sessionID => sent.push(['A', sessionID]));
  const b = registerBackgroundNotifier(sessionID => sent.push(['B', sessionID]));
  const first = pending(a, 'session-A');
  const second = pending(b, 'session-B');
  a.dispose();
  a.dispose();
  await first.finish();
  await second.finish();
  assert.deepEqual(sent, [['A', 'session-A'], ['B', 'session-B']]);
  b.dispose();
});

test('shared background work notifies each joining session through its own Location exactly once', async () => {
  const sent = [];
  const a = registerBackgroundNotifier(sessionID => sent.push(['A', sessionID]));
  const b = registerBackgroundNotifier(sessionID => sent.push(['B', sessionID]));
  const first = pending(a, 'session-A');
  const join = () => b.run(() => runBackground(first.key, { sessionID: 'session-B' }, () => assert.fail('joined work must not rerun')));
  assert.equal(join(), first.task);
  assert.equal(join(), first.task);
  await first.finish();
  assert.deepEqual(sent, [['A', 'session-A'], ['B', 'session-B']]);
  assert.equal(first.task.notifiers.size, 0);
  assert.equal(backgroundTasks(first.key)[0].sessions, 2);
  assert.equal(Object.hasOwn(backgroundTasks(first.key)[0], 'notifiers'), false);
  a.dispose(); b.dispose();
});

test('reload keeps already submitted work bound and uses the replacement for new work', async () => {
  const sent = [];
  const previous = registerBackgroundNotifier(sessionID => sent.push(['old', sessionID]));
  const running = pending(previous, 'session-old');
  previous.dispose();
  const replacement = registerBackgroundNotifier(sessionID => sent.push(['new', sessionID]));
  const current = pending(replacement, 'session-new');
  await running.finish(); await current.finish();
  assert.deepEqual(sent, [['old', 'session-old'], ['new', 'session-new']]);
  replacement.dispose();
});

test('an admitted async operation retains its owner while another Location starts work', async () => {
  const sent = [];
  const a = registerBackgroundNotifier(sessionID => sent.push(['A', sessionID]));
  const b = registerBackgroundNotifier(sessionID => sent.push(['B', sessionID]));
  let resume;
  const admission = new Promise(resolve => { resume = resolve; });
  const delayed = a.run(async () => {
    await admission;
    return runBackground(`notifier-${++sequence}`, { sessionID: 'session-A' }, async () => {});
  });
  a.dispose();
  const current = pending(b, 'session-B');
  resume();
  await (await delayed).promise;
  await current.finish();
  assert.deepEqual(sent, [['A', 'session-A'], ['B', 'session-B']]);
  b.dispose();
});

test('completed and failed tasks isolate notification failures and preserve task outcome', async () => {
  const sent = [];
  const registration = registerBackgroundNotifier(sessionID => {
    sent.push(sessionID);
    throw new Error('notification unavailable');
  });
  const task = registration.run(() => runBackground(`notifier-${++sequence}`, { sessionID: 'failed-session' }, async () => { throw new Error('fixture work failed'); }));
  await task.promise; await tick();
  assert.equal(task.state, 'failed');
  assert.equal(task.error, 'fixture work failed');
  assert.deepEqual(sent, ['failed-session']);
  assert.equal(task.notifiers.size, 0);
  registration.dispose();
});

test('disposed registrations cannot attach a new task to another Location or legacy sender', async () => {
  const sent = [];
  setBackgroundNotifier(sessionID => sent.push(['legacy', sessionID]));
  const registration = registerBackgroundNotifier(sessionID => sent.push(['closed', sessionID]));
  registration.dispose();
  const work = pending(registration, 'new-after-dispose');
  await work.finish();
  assert.deepEqual(sent, []);
  setBackgroundNotifier(null);
});

test('legacy direct callers capture their sender when submitting and a later join can add a missing sender', async () => {
  const sent = [];
  setBackgroundNotifier(null);
  let finish;
  const key = `notifier-${++sequence}`;
  const task = runBackground(key, { sessionID: 'same-session' }, () => new Promise(resolve => { finish = resolve; }));
  await tick();
  setBackgroundNotifier(sessionID => sent.push(sessionID));
  assert.equal(runBackground(key, { sessionID: 'same-session' }, () => assert.fail('must join')), task);
  setBackgroundNotifier(null);
  finish(); await task.promise; await tick();
  assert.deepEqual(sent, ['same-session']);
});
