// Model input-capability lookup for the calling session (R-opt V1).
//
// OpenCode tools receive only {sessionID, agent, messageID, id} — no model.
// The model actually used for a request is resolved at run time (prompt ->
// session -> agent -> default), so Session.Info.model is often absent
// (measured: `opencode run --model …` and agent-level models leave it
// unset). The authoritative source is the per-request hook
//   ctx.session.hook('model.request', e)  -> {sessionID, model: Ref, kind}
//     (plugin/src/promise/session.ts SessionModelRequest; fires before every
//     model call, so the tool call that follows sees the model that asked for it)
// which index.js records via caps.record(); the fallback is
//   ctx.session.get({sessionID}).model   -> {providerID, id}
// and capabilities come from
//   ctx.model.list()                     -> [{providerID, id, capabilities:{input}}]
//     (schema/src/model.ts: Model.Info.capabilities)
// and "image" support is capabilities.input containing an "image*" entry
// (the host's own check: core/src/session/model-request.ts unsupportedMedia).
// What one image may be for that model is capabilities.vision {maxSide,
// maxPixels?, overviewSide?, maxBase64Bytes?, tokensPerMegapixel?} (schema
// Model.Vision; Core fits every tool image to it, core tool.ts normalizeImages):
// returned as `vision` when the model declares it (render.js imageLimits).
//
// Fail-closed: any lookup failure yields supportsImage=null, which callers
// treat as "do not auto-attach images". An explicit view=image still attaches
// them; the host then replaces them with a text notice for text-only models.
const MODEL_LIST_TTL_MS = 60_000;
const SESSION_TTL_MS = 10_000;

export function createModelCaps(ctx) {
  let listCache = null; // {at, byKey: Map}
  const sessionCache = new Map(); // sessionID -> {at, value}
  const recorded = new Map(); // sessionID -> Model.Ref from the latest primary model.request
  // diagnostics (document_read machine block / document_status): why a lookup
  // came back unknown — never contains message content
  const diag = { hook_events: 0, hook_primary: 0, last_hook_kind: null, last_hook_keys: null, last_error: null, session_get_calls: 0 };

  async function modelTable() {
    if (listCache && Date.now() - listCache.at < MODEL_LIST_TTL_MS) return listCache.byKey;
    if (typeof ctx?.model?.list !== 'function') return null;
    // host API responses are envelopes: model.list -> {location, data: Model.Info[]}
    // (protocol/src/groups/model.ts Location.response); accept a bare array too
    const res = await ctx.model.list();
    const list = Array.isArray(res) ? res : Array.isArray(res?.data) ? res.data : [];
    const byKey = new Map();
    for (const m of list) {
      if (m?.providerID && m?.id) byKey.set(`${m.providerID}/${m.id}`, m);
    }
    listCache = { at: Date.now(), byKey };
    return byKey;
  }

  async function capsOfRef(ref, via) {
    const key = `${ref.providerID}/${ref.id}`;
    const table = await modelTable();
    const info = table?.get(key);
    const input = info?.capabilities?.input;
    const vision = visionOf(info?.capabilities?.vision);
    return Array.isArray(input)
      ? { supportsImage: input.some((x) => String(x).startsWith('image')), supportsPdf: input.some((x) => String(x).startsWith('pdf')), model: key, source: via, ...(vision ? { vision } : {}) }
      : { supportsImage: null, supportsPdf: null, model: key, source: 'model-not-listed' };
  }

  async function capsFor(sessionID) {
    const none = { supportsImage: null, model: null, source: 'unavailable' };
    if (typeof sessionID !== 'string' || !sessionID) return none;
    try {
      const ref = recorded.get(sessionID);
      if (ref?.providerID && ref?.id) return await capsOfRef(ref, 'model.request');
    } catch (err) { diag.last_error = `model.list: ${String(err?.message ?? err).slice(0, 160)}`; }
    const hit = sessionCache.get(sessionID);
    if (hit && Date.now() - hit.at < SESSION_TTL_MS) return hit.value;
    let value = none;
    try {
      if (typeof ctx?.session?.get !== 'function') { diag.last_error = 'ctx.session.get unavailable'; return none; }
      diag.session_get_calls++;
      // session.get -> {data: Session.Info} (protocol/src/groups/session.ts)
      const res = await ctx.session.get({ sessionID });
      const ref = (res?.data ?? res)?.model;
      value = ref?.providerID && ref?.id
        ? await capsOfRef(ref, 'session.get')
        : { supportsImage: null, model: null, source: 'session-without-model' };
    } catch (err) {
      diag.last_error = `session.get: ${String(err?.message ?? err).slice(0, 160)}`;
      value = none;
    }
    sessionCache.set(sessionID, { at: Date.now(), value });
    if (sessionCache.size > 256) sessionCache.delete(sessionCache.keys().next().value);
    return value;
  }

  // model.request hook sink (primary agent-loop requests only; compaction/
  // title/generate may use other models). Read-only: never mutates the event.
  capsFor.record = (event) => {
    diag.hook_events++;
    diag.last_hook_kind = event?.kind ?? null;
    diag.last_hook_keys = event && typeof event === 'object' ? Object.keys(event).slice(0, 12) : null;
    if (!event || event.kind !== 'primary') return;
    diag.hook_primary++;
    const { sessionID, model } = event;
    if (typeof sessionID !== 'string' || !model?.providerID || !model?.id) return;
    recorded.delete(sessionID);
    recorded.set(sessionID, { providerID: model.providerID, id: model.id });
    if (recorded.size > 512) recorded.delete(recorded.keys().next().value);
  };
  capsFor.diagnostics = () => ({ ...diag, recorded_sessions: recorded.size });
  // capabilities of an explicit model ref (context hook events carry one)
  capsFor.ofRef = async (ref) => {
    if (!ref?.providerID || !ref?.id) return { supportsImage: null, supportsPdf: null, model: null, source: 'no-ref' };
    try { return await capsOfRef(ref, 'context'); } catch { return { supportsImage: null, supportsPdf: null, model: null, source: 'error' }; }
  };
  return capsFor;
}

/**
 * A model's declared per-image limits (schema Model.Vision), or null when it declares none or they are malformed:
 * maxSide is required, the rest are kept when they are positive integers.
 */
export function visionOf(v) {
  if (!v || typeof v !== 'object' || !(Number.isInteger(v.maxSide) && v.maxSide > 0)) return null;
  const out = { maxSide: v.maxSide };
  for (const k of ['maxPixels', 'overviewSide', 'maxBase64Bytes', 'tokensPerMegapixel']) {
    if (Number.isInteger(v[k]) && v[k] > 0) out[k] = v[k];
  }
  return out;
}

// Fixed-answer resolver for tests and for hosts without the API.
export function staticModelCaps(supportsImage, supportsPdf = null, vision = null) {
  const f = async () => ({ supportsImage, supportsPdf, model: 'static', source: 'static', ...(vision ? { vision } : {}) });
  f.ofRef = f;
  return f;
}
