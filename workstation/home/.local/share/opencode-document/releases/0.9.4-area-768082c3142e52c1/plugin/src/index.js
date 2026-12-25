// OpenCode plugin entry for opencode-document (plan §4.5, Phase 5–6).
//
// Registration follows current/plugins/trace/src/index.js: a default-exported
// plugin object with setup(ctx); tools are added through
// ctx.tool.transform(editor => editor.add(def)).
//
// At load time the plugin sweeps stale doc-* scope units left by crashed or
// restarted sessions (transient scopes do not auto-unload — measured), and
// records the sweep result so document_status can report it.
import { definitions } from './tools.js';
import { reviewAttachments } from './visual-review.js';
import { createNativeVisualReviewer } from './native-visual-review.js';
import { sweepStaleScopes } from './runner.js';
import { createModelCaps } from './modelcaps.js';
import { observeContext, observeEvent } from './readstate.js';
import { registerBackgroundNotifier } from './scheduler.js';
import { completionNotice } from './background.js';
import { wrapHostTools, rewritePdfAttachments, originalRoots } from './hostroute.js';
import { installedLayout, recordLoaded } from './releases.js';

export default {
  id: 'opencode-document',
  async setup(ctx) {
    const locationDir = ctx?.location?.directory ?? ctx?.directory ?? process.cwd();
    let sweep = null;
    try {
      sweep = await sweepStaleScopes();
    } catch {
      sweep = { stopped: [], warning: 'scope sweep failed at plugin load' };
    }
    // which release this process loaded, so a prune never removes it (releases.js). Loading never removes a release: older
    // ones are rollback targets and audit records, removed only on purpose (promote.sh --prune)
    try {
      const layout = installedLayout();
      if (layout) await recordLoaded(layout);
    } catch (error) { console.error('[opencode-document] release bookkeeping failed:', error?.message ?? error); }
    const modelCaps = createModelCaps(ctx);
    const disposables = [];
    const register = async (name, fn) => {
      try { disposables.push(await fn()); }
      catch (error) { console.error(`[opencode-document] register ${name} failed:`, error?.message ?? error); }
    };
    // the model each request actually uses (see modelcaps.js) — read only
    if (typeof ctx?.session?.hook === 'function') {
      await register('model.request', () => ctx.session.hook('model.request', (e) => { modelCaps.record(e); }));
    }
    // which document_read results the model still sees (re-read dedup, readstate.js) — read only
    if (typeof ctx?.session?.hook === 'function') {
      await register('context', () => ctx.session.hook('context', (e) => { try { observeContext(e); } catch { /* observation only */ } }));
    }
    const abort = new AbortController();
    if (typeof ctx?.event?.subscribe === 'function') {
      void (async () => {
        try {
          for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
            if (typeof event?.type === 'string' && event.type.startsWith('session.')) observeEvent(event);
          }
        } catch { /* host subscription ended */ }
      })();
    }
    // background indexing finished -> one queued notice to each session that
    // asked for it (resume:false: seen on the next turn, never wakes the agent)
    const notifier = registerBackgroundNotifier(typeof ctx?.session?.synthetic === 'function'
      ? (sessionID, task) => ctx.session.synthetic({
        sessionID, resume: false,
        description: `document ${task.kind} index: ${task.filename}`,
        text: completionNotice(task),
        metadata: { source: 'opencode-document', kind: task.kind, document_id: task.document_id, state: task.state },
      }) : null);
    const visualReviewer=createNativeVisualReviewer(ctx);
    const defs = definitions({ locationDir, sweep, modelCaps,visualReviewer }).map((definition) => ({
      ...definition,
      execute: (input, context) => notifier.run(() => definition.execute(input, context)),
    }));
    const documentRead = (input, context) => defs.find((d) => d.name === 'document_read').execute(input, context ?? {});
    const hostDeps = { documentRead, modelCaps, reviewImages:(result,options)=>reviewAttachments(result,{...options,reviewer:visualReviewer}), originalRoots: originalRoots(locationDir) };
    await register('tools', () => ctx.tool.transform(async (editor) => {
      for (const definition of defs) editor.add(definition);
      // built-in read / webfetch -> document pipeline for documents
      // (OPENCODE_DOCUMENT_HOST_ROUTE=0 disables; hostroute.js)
      if (process.env.OPENCODE_DOCUMENT_HOST_ROUTE !== '0') {
        try { wrapHostTools(editor, hostDeps); } catch (error) { console.error('[opencode-document] host tool wrap failed:', error?.message ?? error); }
      }
    }));
    // PDF attachments the model cannot take (or over provider limits)
    if (typeof ctx?.session?.hook === 'function' && process.env.OPENCODE_DOCUMENT_HOST_ROUTE !== '0') {
      await register('context.attachments', () => ctx.session.hook('context', async (e) => {
        try { await rewritePdfAttachments(e, hostDeps); } catch { /* never block a request */ }
      }));
    }
    return async () => {
      abort.abort();
      notifier.dispose();
      for (const d of disposables.reverse()) {
        try { if (typeof d === 'function') await d(); else await d?.dispose?.(); } catch { /* already gone */ }
      }
    };
  },
};
