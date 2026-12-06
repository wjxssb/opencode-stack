// opencode-last-model: per-agent cross-restart model memory.
//
// Behavior:
//   - Records every user-confirmed model selection (the host emits
//     `session.model.selected` only when a model is actually switched, not
//     while browsing the picker), attributed to the session's agent.
//     `session.created` additionally seeds the FIRST entry for an agent
//     (its initial effective model); it never overwrites an existing entry,
//     so user-confirmed model+variant choices always win.
//   - Persists one entry per agent in the plugin KV store (global, shared
//     across projects, survives restarts): agent -> {providerID, id, variant?}.
//   - At startup (and after each new selection, live), applies the saved
//     model+variant as the agent's default via ctx.agent.transform, so new
//     sessions on that agent start with the last selection instead of the
//     config default. Config (opencode.jsonc / agents/*.md) remains the
//     fallback when no record exists.
//   - Deferred validation: if a saved model/provider no longer exists, or its
//     variant is no longer offered, the agent entry is dropped so the config
//     default applies again; every fallback is logged explicitly.
//   - Subagent-only agents (mode: "subagent") are NOT restored: their model
//     is owned by agents/*.md / opencode.jsonc, which already persist across
//     restarts; letting memory override a later config edit would be wrong.
//   - Native child sessions and CodeWhale workers never record global agent
//     defaults, even when their agent is primary/all. A worker's model switch
//     can be an automatic application of the user's subagent model pin.
//
// Storage key is auto-prefixed by the host with this plugin's id, so the
// `last-model/v1/selections` namespace is ours alone. Persistence is a
// read-merge-write of a single agent entry, so writes from the host's
// per-location plugin instances are idempotent for the same event; writes
// for different agents in an exact race window (both instances read the
// same base) follow last-write-wins. Selection frequency is human-scale,
// so this residual race is acceptable and self-heals on the next selection.

import { appendFile, mkdir, rename, stat } from 'node:fs/promises';

import { homedir } from 'node:os';
import { join } from 'node:path';
const LOG_DIR = join(process.env.XDG_DATA_HOME ?? join(homedir(), '.local', 'share'), 'opencode', 'last-model');
const LOG = `${LOG_DIR}/log.jsonl`;
const LOG_MAX_BYTES = 2 * 1024 * 1024;
const STORE_KEY = 'last-model/v1/selections';
const VALIDATE_DELAY_MS = 3000;
const SEEN_CAP = 512;

let logReady = false;
const record = async (event, fields = {}) => {
  try {
    try { await mkdir(LOG_DIR, { recursive: true }); logReady = true; } catch { /* keep trying appendFile anyway */ }
    try {
      if (logReady && (await stat(LOG)).size >= LOG_MAX_BYTES) await rename(LOG, `${LOG}.1`);
    } catch { /* missing log or rotate race: append anyway */ }
    await appendFile(LOG, JSON.stringify({ timestamp: new Date().toISOString(), event, ...fields }) + '\n', { mode: 0o600 });
  } catch { /* memory must stay usable when diagnostics cannot be written */ }
};

const modelLabel = (ref) =>
  `${ref?.providerID ?? '?'}/${ref?.id ?? '?'}${ref?.variant ? `#${ref.variant}` : ''}`;

const refOf = (value) => {
  if (!value || typeof value !== 'object') return null;
  if (typeof value.providerID !== 'string' || typeof value.id !== 'string') return null;
  const ref = { providerID: value.providerID, id: value.id };
  if (typeof value.variant === 'string' && value.variant.length > 0) ref.variant = value.variant;
  return ref;
};

const isChildSession = (session) =>
  (typeof session?.parentID === 'string' && session.parentID.length > 0) ||
  (typeof session?.metadata?.cwk?.parent === 'string' && session.metadata.cwk.parent.length > 0);

export default {
  id: 'opencode-last-model',
  async setup(ctx) {
    const storage = ctx?.storage;
    if (!storage || typeof storage.get !== 'function' || typeof storage.set !== 'function') {
      await record('storage_unavailable');
      return;
    }

    // ---- load persisted selections ------------------------------------
    let saved = null;
    try {
      saved = await storage.get(STORE_KEY);
    } catch (error) {
      await record('load_failed', { error: String(error).slice(0, 300) });
    }
    const agents = {};
    if (saved && typeof saved === 'object' && saved.agents && typeof saved.agents === 'object') {
      for (const [agentID, value] of Object.entries(saved.agents)) {
        const ref = refOf(value);
        if (ref) agents[agentID] = ref;
      }
    }
    const current = { schemaVersion: 1, updatedAt: typeof saved?.updatedAt === 'number' ? saved.updatedAt : 0, agents };

    // ---- restore: apply saved models as agent defaults ----------------
    // Registration order matters: the built-in config agent transform (which
    // applies opencode.jsonc agent models) activates after user plugins, so
    // re-registering later (registerRestore at validation time) moves this
    // transform to the end of the rebuild order and wins over config.
    let registration = null;
    let restoreAvailable = false;
    const agentModes = new Map();
    const registerRestore = async () => {
      try { await registration?.dispose?.(); } catch { /* registration may already be gone */ }
      registration = await ctx.agent.transform((editor) => {
        for (const agent of editor.list()) agentModes.set(agent.id, agent.mode);
        for (const [agentID, ref] of Object.entries(current.agents)) {
          let agent;
          try { agent = editor.get(agentID); } catch { agent = null; }
          if (!agent) continue;
          if (agent.mode === 'subagent') continue; // config-owned; see header comment
          editor.update(agentID, (draft) => { draft.model = ref; });
        }
      });
      restoreAvailable = true;
    };
    try {
      if (typeof ctx.agent?.transform === 'function') await registerRestore();
    } catch (error) {
      await record('agent_transform_failed', { error: String(error).slice(0, 300) });
    }
    await record(restoreAvailable ? 'restore_applied' : 'restore_unavailable', {
      agents: Object.entries(current.agents).map(([agentID, ref]) => `${agentID}=${modelLabel(ref)}`),
    });

    // ---- deferred validation ------------------------------------------
    const validate = async () => {
      if (!restoreAvailable || Object.keys(current.agents).length === 0) return;
      try {
        // Re-register so this transform is replayed after the config agent
        // transform in every later rebuild (see registerRestore comment).
        await registerRestore();
        const found = new Map();
        if (typeof ctx.model?.list === 'function') {
          const list = await ctx.model.list();
          for (const model of list ?? []) {
            if (model?.providerID && model?.id) found.set(`${model.providerID}/${model.id}`, model);
          }
        } else if (typeof ctx.catalog?.transform === 'function') {
          await ctx.catalog.transform((editor) => {
            for (const ref of Object.values(current.agents)) {
              try {
                const model = editor.model.get(ref.providerID, ref.id);
                if (model) found.set(`${ref.providerID}/${ref.id}`, model);
              } catch { /* model lookup is best-effort */ }
            }
          });
        }
        if (found.size === 0) {
          // Catalog read came back empty (providers may not be materialized
          // yet); never strip memory on an empty read — re-check later.
          await record('validate_skipped_empty_catalog');
          return;
        }
        const dropped = [];
        const droppedIDs = new Set();
        for (const [agentID, ref] of Object.entries(current.agents)) {
          const model = found.get(`${ref.providerID}/${ref.id}`);
          if (!model) {
            delete current.agents[agentID];
            droppedIDs.add(agentID);
            dropped.push(`${agentID}: model unavailable ${modelLabel(ref)}`);
            continue;
          }
          if (ref.variant && Array.isArray(model.variants) && model.variants.length > 0) {
            const ids = model.variants
              .map((variant) => (typeof variant === 'string' ? variant : variant?.id))
              .filter((id) => typeof id === 'string');
            if (ids.length > 0 && !ids.includes(ref.variant)) {
              delete current.agents[agentID];
              droppedIDs.add(agentID);
              dropped.push(`${agentID}: variant unsupported ${modelLabel(ref)}`);
            }
          }
        }
        if (dropped.length > 0) {
          // Also prune the persisted map so restarts do not repeat the
          // failed restore; read-merge-write keeps other agents' entries.
          try {
            let base = null;
            try { base = await storage.get(STORE_KEY); } catch { base = null; }
            const baseAgents = base && typeof base === 'object' && base.agents && typeof base.agents === 'object' ? { ...base.agents } : {};
            for (const agentID of droppedIDs) delete baseAgents[agentID];
            await storage.set(STORE_KEY, { schemaVersion: 1, updatedAt: Date.now(), agents: baseAgents });
          } catch (error) {
            await record('prune_persist_failed', { error: String(error).slice(0, 300) });
          }
          await registerRestore();
          try { await ctx.agent.reload?.(); } catch { /* next rebuild applies it */ }
          await record('restore_fallback_config_default', { dropped });
        } else {
          try { await ctx.agent.reload?.(); } catch { /* rebuild applies new ordering */ }
          await record('validate_ok', { agents: Object.keys(current.agents) });
        }
      } catch (error) {
        await record('validate_failed', { error: String(error).slice(0, 300) });
      }
    };
    const validateTimer = setTimeout(() => { void validate(); }, VALIDATE_DELAY_MS);
    validateTimer.unref?.();
    // Safety net: if config plugins activated unusually late, re-assert
    // final ordering once more after startup settles.
    const settleTimer = setTimeout(() => {
      void (async () => {
        if (!restoreAvailable || Object.keys(current.agents).length === 0) return;
        try {
          await registerRestore();
          try { await ctx.agent.reload?.(); } catch { /* rebuild applies ordering */ }
          await record('settle_reregistered');
        } catch (error) {
          await record('settle_failed', { error: String(error).slice(0, 300) });
        }
      })();
    }, 10000);
    settleTimer.unref?.();

    // ---- recording ------------------------------------------------------
    if (typeof ctx.event?.subscribe !== 'function') {
      await record('event_subscription_unavailable');
      return async () => {
        clearTimeout(validateTimer);
        try { await registration?.dispose?.(); } catch { /* unload anyway */ }
      };
    }
    const abort = new AbortController();
    const seen = new Set();
    const agentBySession = new Map();

    const remember = async (agentID, ref, sessionID, source) => {
      current.agents[agentID] = ref;
      try {
        let base = null;
        try { base = await storage.get(STORE_KEY); } catch { base = null; }
        const baseAgents = base && typeof base === 'object' && base.agents && typeof base.agents === 'object' ? base.agents : {};
        await storage.set(STORE_KEY, {
          schemaVersion: 1,
          updatedAt: Date.now(),
          agents: { ...baseAgents, [agentID]: ref },
        });
        await record('selection_recorded', {
          agent: agentID,
          model: modelLabel(ref),
          session: sessionID,
          source,
        });
      } catch (error) {
        await record('persist_failed', { agent: agentID, error: String(error).slice(0, 300) });
        return;
      }
      // Live application: new sessions started for this agent follow the
      // selection immediately; the persisted value covers restarts. The TUI
      // resolves new-session models through agent.model (after in-memory
      // picks), so this drives the composer default as well.
      if (restoreAvailable && typeof ctx.agent?.reload === 'function') {
        try { await ctx.agent.reload(); } catch (error) {
          await record('live_reload_failed', { agent: agentID, error: String(error).slice(0, 300) });
        }
      }
    };

    const agentModeOf = (agentID) => {
      const mode = agentModes.get(agentID);
      if (mode === 'subagent') return 'subagent';
      return mode ?? 'unknown';
    };

    const handleSessionCreated = async (event) => {
      const data = event.data ?? {};
      const info = data.info ?? data.session ?? data;
      if (!info || typeof info !== 'object') return;
      const sessionID = typeof info.id === 'string' ? info.id : typeof data.sessionID === 'string' ? data.sessionID : null;
      const agentID = typeof info.agent === 'string' && info.agent.length > 0 ? info.agent : null;
      const ref = refOf(info.model);
      if (agentID && sessionID) {
        agentBySession.set(sessionID, agentID);
        if (agentBySession.size > 512) agentBySession.delete(agentBySession.keys().next().value);
      }
      if (!agentID || !ref) return;
      if (isChildSession(info)) {
        await record('skip_child_session', { agent: agentID, model: modelLabel(ref), session: sessionID, source: 'session.created' });
        return;
      }
      const dedupeKey = typeof event.id === 'string' ? event.id : `${sessionID}:${agentID}:${ref.providerID}/${ref.id}#${ref.variant ?? ''}`;
      if (seen.has(dedupeKey)) return;
      seen.add(dedupeKey);
      if (seen.size > SEEN_CAP) seen.delete(seen.values().next().value);
      // Seed-only: a session creation carries whatever model the creating
      // client resolved (often the config default, without a variant), so it
      // must never overwrite a user-confirmed selection that already exists.
      // Explicit /models switches (session.model.selected) remain the only
      // writer once memory exists for an agent.
      if (current.agents[agentID]) return;
      // Multi-instance hardening: re-check fresh storage before seeding, in
      // case another plugin instance recorded an entry after this instance
      // loaded its snapshot.
      try {
        const base = await storage.get(STORE_KEY);
        const baseAgents = base && typeof base === 'object' && base.agents && typeof base.agents === 'object' ? base.agents : null;
        if (baseAgents && baseAgents[agentID]) {
          const known = refOf(baseAgents[agentID]);
          if (known) current.agents[agentID] = known;
          return;
        }
      } catch { /* fall back to the in-memory check above */ }
      if (agentModeOf(agentID) === 'subagent') {
        await record('skip_subagent_agent', { agent: agentID, model: modelLabel(ref) });
        return;
      }
      await remember(agentID, ref, sessionID, 'session.created');
    };

    (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
          if (!event || typeof event.type !== 'string') continue;
          if (event.type.startsWith('session.created')) {
            await handleSessionCreated(event);
            continue;
          }
          if (event.type === 'session.agent.selected') {
            const data = event.data ?? {};
            if (typeof data.sessionID === 'string' && typeof data.agent === 'string') {
              agentBySession.set(data.sessionID, data.agent);
              if (agentBySession.size > 512) agentBySession.delete(agentBySession.keys().next().value);
            }
            continue;
          }
          if (event.type !== 'session.model.selected') continue;
          const data = event.data ?? {};
          const ref = refOf(data.model);
          if (typeof data.sessionID !== 'string' || !ref) continue;
          const dedupeKey = typeof event.id === 'string' ? event.id : `${data.sessionID}:${ref.providerID}/${ref.id}#${ref.variant ?? ''}`;
          if (seen.has(dedupeKey)) continue;
          seen.add(dedupeKey);
          if (seen.size > SEEN_CAP) seen.delete(seen.values().next().value);

          // Always inspect the current session, including when its agent was
          // cached by a creation/agent event. Agent mode alone cannot identify
          // legacy kernel workers or native children using an "all" agent.
          let session = null;
          if (typeof ctx.session?.get === 'function') {
            try {
              const result = await ctx.session.get({ sessionID: data.sessionID });
              session = result?.data ?? result;
            } catch { /* fall through to skip */ }
          }
          if (!session || typeof session !== 'object' || session.id !== data.sessionID) {
            await record('selection_session_unknown', { session: data.sessionID, model: modelLabel(ref) });
            continue;
          }
          if (isChildSession(session)) {
            await record('skip_child_session', { session: data.sessionID, model: modelLabel(ref), source: 'session.model.selected' });
            continue;
          }
          const agentID = typeof session.agent === 'string' && session.agent.length > 0
            ? session.agent
            : agentBySession.get(data.sessionID) ?? null;
          if (!agentID) {
            await record('selection_agent_unknown', { session: data.sessionID, model: modelLabel(ref) });
            continue;
          }
          if (agentModeOf(agentID) === 'subagent') {
            await record('skip_subagent_agent', { agent: agentID, model: modelLabel(ref) });
            continue;
          }
          await remember(agentID, ref, data.sessionID, 'session.model.selected');
        }
      } catch (error) {
        if (!abort.signal.aborted) await record('event_stream_failed', { error: String(error).slice(0, 300) });
      }
    })();

    return async () => {
      abort.abort();
      clearTimeout(validateTimer);
      clearTimeout(settleTimer);
      try { await registration?.dispose?.(); } catch { /* unload anyway */ }
    };
  },
};
