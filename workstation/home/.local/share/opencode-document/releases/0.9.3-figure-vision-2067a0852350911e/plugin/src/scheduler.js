// Parse slots and background work (v2).
//
// Slots: flash = 2, basic = 1 concurrent MinerU invocations per plugin
// process (unchanged from v1). Waiters are served by priority, FIFO within
// a priority: a tool call (PRIORITY.interactive) always gets the next free
// slot before any queued background chunk. Background work additionally
// holds a per-tier gate of 1, so it never occupies more than one slot and
// an interactive call on flash never waits behind two background chunks.
//
// Background tasks: one task per key (e.g. "layout:<sha>"), advanced chunk
// by chunk by the caller's function; every chunk is persisted by that
// function, so a task that dies with the process is simply resumed by the
// next call that needs it. Tasks are visible through backgroundTasks()
// (document_status). OPENCODE_DOCUMENT_BACKGROUND=0 disables them.

import { checkCancelled, DocError } from './util.js';
import { AsyncLocalStorage } from 'node:async_hooks';

export const PRIORITY = { background: 0, interactive: 10 };

export class PrioritySemaphore {
  constructor(n) { this.n = n; this.active = 0; this.queue = []; }
  async acquire(priority = PRIORITY.interactive, signal) {
    checkCancelled(signal);
    if (this.active < this.n && !this.queue.length) { this.active += 1; return; }
    await new Promise((resolve, reject) => {
      const waiter = { priority, resolve, cleanup: () => signal?.removeEventListener('abort', onAbort) };
      const onAbort = () => {
        const i = this.queue.indexOf(waiter);
        if (i < 0) return;
        this.queue.splice(i, 1);
        waiter.cleanup();
        reject(new DocError('CANCELLED', 'Document operation cancelled while waiting for a parse slot'));
        this.drain();
      };
      let i = this.queue.findIndex((w) => w.priority < priority);
      if (i < 0) i = this.queue.length;
      this.queue.splice(i, 0, waiter);
      signal?.addEventListener('abort', onAbort, { once: true });
      if (signal?.aborted) onAbort();
      this.drain();
    });
  }
  drain() {
    while (this.active < this.n && this.queue.length) {
      this.active += 1;
      const waiter = this.queue.shift();
      waiter.cleanup();
      waiter.resolve();
    }
  }
  release() {
    this.active -= 1;
    this.drain();
  }
  get waiting() { return this.queue.length; }
}

export const SEM = { flash: new PrioritySemaphore(2), basic: new PrioritySemaphore(1) };
const BG_GATE = { flash: new PrioritySemaphore(1), basic: new PrioritySemaphore(1) };

/** Run fn holding one `tier` slot at `priority`. */
export async function withSlot(tier, priority, fn, signal) {
  const bg = priority < PRIORITY.interactive;
  if (bg) await BG_GATE[tier].acquire(priority, signal);
  try {
    await SEM[tier].acquire(priority, signal);
    try { checkCancelled(signal); return await fn(); } finally { SEM[tier].release(); }
  } finally {
    if (bg) BG_GATE[tier].release();
  }
}

export function backgroundEnabled() {
  return process.env.OPENCODE_DOCUMENT_BACKGROUND !== '0';
}

const tasks = new Map();
const FINISHED_KEEP = 32;

// A host process can load this module for several Locations. Bind the sender
// while each tool runs, then capture it when its session starts or joins a
// task. Unloading another Location cannot replace or remove that sender.
const notifierContext = new AsyncLocalStorage();
let notifier = null;
export function setBackgroundNotifier(fn) { notifier = typeof fn === 'function' ? fn : null; }
export function registerBackgroundNotifier(fn) {
  const sender = typeof fn === 'function' ? fn : null;
  let active = true;
  return {
    run: (execute) => notifierContext.run({ sender: active ? sender : null }, execute),
    dispose: () => { active = false; },
  };
}
export function notifyEnabled() { return process.env.OPENCODE_DOCUMENT_NOTIFY !== '0'; }

function subscribeSession(task, sessionID) {
  if (!sessionID) return;
  task.sessions.add(sessionID);
  const current = notifierContext.getStore();
  const sender = current ? current.sender : notifier;
  // Repeated joins do not duplicate notices. A later join can supply a
  // sender if a direct caller started this session's work without one.
  if (sender && !task.notifiers.has(sessionID)) task.notifiers.set(sessionID, sender);
}

/**
 * Start (or join) the background task `key`. fn(task) does the work and
 * reports progress through task.progress(done, total, note).
 * Returns the task record, or null when background work is disabled.
 */
export function runBackground(key, info, fn) {
  if (!backgroundEnabled()) return null;
  const existing = tasks.get(key);
  if (existing && existing.state === 'running') {
    subscribeSession(existing, info.sessionID);
    return existing;
  }
  const { sessionID, ...rest } = info;
  const task = {
    key, ...rest,
    sessions: new Set(), notifiers: new Map(),
    state: 'running', done: 0, total: null, note: null, error: null,
    started_at: new Date().toISOString(), updated_at: null, finished_at: null,
  };
  subscribeSession(task, sessionID);
  task.progress = (done, total, note = null) => {
    task.done = done;
    if (total != null) task.total = total;
    task.note = note;
    task.updated_at = new Date().toISOString();
  };
  // start on the next tick so the caller's own interactive work queues first
  task.promise = new Promise((r) => setImmediate(r)).then(() => fn(task)).then(
    () => { task.state = 'done'; },
    (err) => { task.state = 'failed'; task.error = String(err?.message ?? err).slice(0, 300); },
  ).finally(() => {
    task.finished_at = new Date().toISOString();
    prune();
    if (notifyEnabled()) {
      for (const [sid, sender] of task.notifiers) {
        Promise.resolve().then(() => sender(sid, snapshot(task))).catch(() => { /* best effort */ });
      }
    }
    // Finished task history retains no host callback or Location scope.
    task.notifiers.clear();
  });
  tasks.set(key, task);
  return task;
}

function prune() {
  const finished = [...tasks.values()].filter((t) => t.state !== 'running');
  for (const t of finished.slice(0, Math.max(0, finished.length - FINISHED_KEEP))) tasks.delete(t.key);
}

function snapshot(t) {
  const { promise, progress, sessions, notifiers, ...rest } = t;
  return { ...rest, sessions: sessions.size };
}

/** Snapshot of tasks (optionally only those whose key contains `match`). */
export function backgroundTasks(match = null) {
  return [...tasks.values()].filter((t) => !match || t.key.includes(match)).map(snapshot);
}

/** Wait for every running task (tests, orderly shutdown). */
export async function waitBackground() {
  for (;;) {
    const running = [...tasks.values()].filter((t) => t.state === 'running');
    if (!running.length) return;
    await Promise.allSettled(running.map((t) => t.promise));
  }
}
