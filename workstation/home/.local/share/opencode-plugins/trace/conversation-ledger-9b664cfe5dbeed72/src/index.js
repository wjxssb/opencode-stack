import { Trace, RECALL_CONTEXT_POLICY } from './trace.js';
import { definitions } from './tools.js';
import { annotateToolResult } from './tool-observation.js';
import { usesRequestData, usesRuntimeContext, onDemand } from './context-delivery.js';
import { callKey } from './util.js';
import { createGuiRecovery } from './gui-recovery.js';

// Why recall is missing from one request. None of these says whether history exists.
const UNAVAILABLE = {
  observer_busy: 'Trace was handling too many observations to prepare recall for this request.',
  observer_timeout: 'Trace did not finish preparing recall within its observer budget.',
  observer_error: 'Trace failed while preparing recall (error_code names the failure).',
  observer_closing: 'Trace is shutting down.',
  no_recall_available: 'Trace produced no recall for this request.',
};
const UNAVAILABLE_SCOPE = 'Historical evidence may be missing from this prompt; this does not mean there is no history or that prior work is resolved.';
// A slow or busy observer re-delivers the session's previous recall, marked stale, instead of an "unavailable" value.
// The host sends a changed entry as a patch, but a flip between the snapshot and an unavailable value is a new shape:
// each flip re-sent the whole snapshot, twice per timeout (2026-10-23, an 865K-token quiz run: 1 request in 20 timed
// out, 41 full snapshots). The previous snapshot's handles still resolve: a ref keeps its handle for the process life.
const STALE_REASONS = new Set(['observer_timeout', 'observer_busy']);
const STALE_MEANING = 'Trace did not prepare recall for this request in time; this is the previous request\'s snapshot, so tool calls since then are not in it. Its handles still resolve.';
const RECALL_SESSIONS = 64;

export default {
  id: 'opencode-trace',
  async setup(ctx) {
    if (ctx.options?.mode === 'working-ledger') {
      const { setupLedger } = await import('./ledger-plugin.js');
      return setupLedger(ctx);
    }
    const shadowDispose = ctx.options?.mode === 'shadow-ledger'
      ? await (await import('./ledger-plugin.js')).setupLedger(ctx, { shadow: true }) : null;
    const trace = new Trace(ctx, ctx.options ?? {});
    const guiRecovery = createGuiRecovery();
    const disposables = [], abort = new AbortController();
    const delivered = new Map(); // sessionID -> the last runtime snapshot delivered, newest RECALL_SESSIONS sessions
    const remember = (sessionID, snapshot) => {
      delivered.delete(sessionID);
      delivered.set(sessionID, snapshot);
      if (delivered.size > RECALL_SESSIONS) delivered.delete(delivered.keys().next().value);
    };
    const register = async (name, fn) => {
      try { disposables.push(await fn()); }
      catch (error) { trace.warning(`register ${name}`, error); }
    };
    const observation = (phase, event, fn) => {
      // Annotate before waiting for observer startup or a capture queue.
      if (phase === 'after') { annotateToolResult(event); guiRecovery.after(event); }
      // Assign identity synchronously, before safe() awaits startup or queues
      // asynchronous work. Same object delivery retries retain this identity;
      // distinct observations get new IDs even when their bytes are identical.
      const occurrence = trace.occurrence(event, phase);
      const subject = { sessionID: event?.sessionID ?? null, occurrence,
        ...(phase === 'before' || phase === 'after' ? { callKey: callKey(event) } : {}) };
      return trace.safe(phase, deadline => fn(event, occurrence, deadline), subject);
    };
    await register('prompt', () => ctx.session.hook('prompt', e => observation('prompt', e, (e, id) => trace.prompt(e, id))));
    await register('context', () => ctx.session.hook('context', async e => {
      guiRecovery.policy(e);
      if (onDemand(ctx.options)) return;
      const requestData = usesRequestData(e, ctx.options);
      const runtime = usesRuntimeContext(e, ctx.options);
      if ((requestData || runtime) && Array.isArray(e.system)) e.system.push({ type: 'text', text: RECALL_CONTEXT_POLICY });
      const append = text => {
        if (requestData) e.contextData.push({ source: 'opencode-trace', text });
        else e.system.push({ type: 'text', text });
      };
      const outcome = await trace.observe('context', () => trace.context(e));
      const out = outcome.value;
      if (out?.recall && Array.isArray(e.system)) {
        if (runtime) {
          e.runtimeContext.entries.push({
            source: 'opencode-trace', kind: 'retrieved', value: { status: 'available', snapshot: out.snapshot },
          });
          remember(e.sessionID, out.snapshot);
        } else append(out.recall);
        // Receipt of hook application, not proof of wire delivery or model use.
        // The legacy receipt retains the same snapshot's original rendering.
        await trace.safe('context.applied', () => trace.markContextApplied(e, out));
      } else if (Array.isArray(e.system)) {
        const reason = outcome.unavailable ?? 'no_recall_available';
        // No context.applied receipt: this request applied no new checkpoint.
        const previous = runtime && STALE_REASONS.has(reason) ? delivered.get(e.sessionID) : undefined;
        if (previous) e.runtimeContext.entries.push({
          source: 'opencode-trace', kind: 'retrieved',
          value: { status: 'available', snapshot: previous, stale: { reason, meaning: STALE_MEANING } },
        });
        else if (runtime) e.runtimeContext.entries.push({
          source: 'opencode-trace', kind: 'retrieved', value: {
            status: 'unavailable', reason, ...(outcome.error_code ? { error_code: outcome.error_code } : {}),
            meaning: `${UNAVAILABLE[reason] ?? UNAVAILABLE.no_recall_available} ${UNAVAILABLE_SCOPE}`,
            retrieve: ['native conversation records', 'trace_status', 'trace_find'],
          },
        });
        else append(`OPENCODE_TRACE_RECALL_UNAVAILABLE (${reason}${outcome.error_code ? `: ${outcome.error_code}` : ''}): ${UNAVAILABLE[reason] ?? UNAVAILABLE.no_recall_available} ${UNAVAILABLE_SCOPE} Use native conversation records and trace_status/trace_find as needed. Native execution continues.`);
      }
    }));
    await register('before', () => ctx.tool.hook('execute.before', e => observation('before', e, (e, id, deadline) => trace.before(e, id, deadline))));
    await register('after', () => ctx.tool.hook('execute.after', e => observation('after', e, (e, id) => trace.after(e, id))));
    await register('agents', () => ctx.agent.transform(editor => trace.safe('agents', async () => {
      const agents = editor.list().map(a => ({ id: a.id, name: a.name, description: a.description, mode: a.mode, model: a.model }));
      await trace.store.record('agents.snapshot', {}, agents);
    })));
    await register('tools', () => ctx.tool.transform(editor => { for (const definition of definitions(trace)) editor.add(definition); }));
    const subscription = (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
          if (event.type?.startsWith('session.')) await trace.safe('lifecycle', () => trace.lifecycle(event));
        }
      } catch (error) { if (!abort.signal.aborted) trace.warning('subscription', error); }
    })();
    return async () => {
      guiRecovery.close();
      trace.closing = true;
      abort.abort();
      for (const d of disposables.reverse()) {
        try { if (typeof d === 'function') await d(); else await d?.dispose?.(); }
        catch (error) { trace.warning('dispose', error); }
      }
      // Host subscriptions cancel on abort; do not await a host iterator indefinitely.
      void subscription;
      let drainTimer;
      try {
        await Promise.race([Promise.allSettled([...trace.observerJobs]), new Promise(resolve => {
          drainTimer = setTimeout(() => { trace.warning('dispose', { code: 'OBSERVER_DRAIN_TIMEOUT' }); resolve(); }, 1000);
        })]);
      } finally { clearTimeout(drainTimer); }
      await trace.capture?.stop();
      await trace.store.close();
      await shadowDispose?.();
    };
  }
};
