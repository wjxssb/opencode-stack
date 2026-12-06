// Public Promise Plugin API only. Candidate, not installed and not user configuration.
// Equivalent seam to the built-in OpenAI context/compaction omitOutputLimit hook.
// The gateway still rejects arbitrary caller-supplied generation controls.
const GENERATION_KEYS = ['max_tokens','max_completion_tokens','temperature','top_p','frequency_penalty','presence_penalty','seed','stop','topP','frequencyPenalty','presencePenalty']
const fail = (code, message) => { throw Object.assign(new Error(message), { code }) }
const endpoint = value => {
  let url; try { url = new URL(value) } catch { return undefined }
  if (!['127.0.0.1', '[::1]'].includes(url.hostname) || url.username || url.password || url.search || url.hash) return undefined
  return url.href.replace(/\/$/, '')
}
const unsupported = options => GENERATION_KEYS.find(k => options?.[k] != null)
const copy = value => structuredClone(value)

// A revision is fetched outside synchronous Native inventory transforms. CLI discovery
// carries IDs/names/efforts, never token limits, prices or implicit image/tool claims.
export async function loadCatalog(gatewayURL, signal, { refresh = false } = {}) {
  const target = endpoint(gatewayURL)
  if (!target) fail('AGY_CATALOG_ROUTE_REQUIRED', 'Catalog must use the reviewed loopback route')
  async function get(suffix, method = 'GET') {
    const response = await fetch(target + suffix, { method, signal, redirect: 'error' })
    if (!response.ok) fail('AGY_CATALOG_UNAVAILABLE', 'AGY catalog is not ready')
    const reader = response.body.getReader(); let size = 0; const chunks = []
    try {
      for (;;) {
        const { done, value } = await reader.read(); if (done) break
        size += value.length
        if (size > 1024 * 1024) fail('AGY_CATALOG_BUDGET', 'AGY catalog exceeds the metadata budget')
        chunks.push(value)
      }
    } finally { await reader.cancel().catch(() => {}) }
    return JSON.parse(Buffer.concat(chunks).toString('utf8'))
  }
  const capabilities = await get('/capabilities')
  if (refresh && capabilities.catalogRefresh !== 'POST /v1/models/refresh') fail('AGY_CATALOG_REFRESH_UNSUPPORTED', 'Gateway does not expose a bounded explicit CLI catalog refresh')
  const catalog = await get(refresh ? '/models/refresh' : '/models', refresh ? 'POST' : 'GET')
  if (capabilities.interface !== 'opencode.agy-native-adapter/v3' || capabilities.catalogMetadata !== 'ID_NAME_EFFORT_ONLY' || catalog.object !== 'list' || !/^[a-f0-9]{64}$/.test(catalog.revision ?? '') || !Array.isArray(catalog.data) || catalog.data.length > 5000) fail('AGY_CATALOG_ABI_MISMATCH', 'Expected the versioned AGY Native catalog')
  const models = new Map()
  for (const item of catalog.data) {
    if (typeof item.id !== 'string' || !item.id || item.id.length > 200 || typeof item.name !== 'string' || item.name.length > 500 || models.has(item.id) || !Array.isArray(item.variants) || item.variants.length > 32 || item.variants.some(v => typeof v !== 'string' || !/^[a-z][a-z0-9_-]{0,31}$/.test(v)) || new Set(item.variants).size !== item.variants.length) fail('AGY_CATALOG_ABI_MISMATCH', 'Invalid dynamic model or effort entry')
    models.set(item.id, Object.freeze({ id: item.id, name: item.name, variants: Object.freeze([...item.variants]) }))
  }
  if (!models.size) fail('AGY_CATALOG_UNAVAILABLE', 'AGY catalog contained no models')
  return { revision: catalog.revision, models }
}

function clearCatalogPresentation(model) {
  const prior = model.settings?.agyNativeCatalog
  if (prior?.presentation === 'opencode.agy-catalog-name/v1' && typeof prior.configuredName === 'string') {
    if (model.name === prior.presentedName) model.name = prior.configuredName
    delete model.settings.agyNativeCatalog
  }
  return model
}
function annotateCatalog(model, metadata, label) {
  clearCatalogPresentation(model)
  const configuredName = model.name
  model.name = configuredName + ' [' + label + ']'
  model.settings = { ...model.settings, agyNativeCatalog: { ...metadata, presentation: 'opencode.agy-catalog-name/v1', configuredName, presentedName: model.name } }
  return model
}

export function contributeCatalog(record, catalog) {
  const originals = [...record.models.values()], seen = new Set()
  const models = originals.map(original => {
    const model = clearCatalogPresentation(copy(original)), discovered = catalog.models.get(model.modelID ?? model.id)
    if (!discovered) return annotateCatalog(model, { availability: 'MODEL_UNAVAILABLE', revision: catalog.revision }, 'CLI unavailable')
    seen.add(discovered.id)
    // Existing names/limits/cost/caps/overlays remain the user's metadata authority.
    // Discovery governs currently usable effort IDs, preserving each existing overlay.
    model.variants = discovered.variants.map(id => copy(original.variants.find(v => v.id === id) ?? { id, body: { agy_effort: id } }))
    const unavailable = original.variants.filter(v => !discovered.variants.includes(v.id))
    model.variants.push(...copy(unavailable))
    // Keep configured choices recognizable to Native's existing last-model memory.
    // Removed efforts are blocked against the current snapshot at request time.
    if (unavailable.length) annotateCatalog(model, { availability: 'EFFORT_UNAVAILABLE', unavailableEfforts: unavailable.map(v => v.id), revision: catalog.revision }, 'CLI effort unavailable: ' + unavailable.map(v => v.id).join(', '))
    return model
  })
  for (const item of catalog.models.values()) if (!seen.has(item.id)) models.push({
    id: item.id, modelID: item.id, providerID: 'antigravity', name: item.name,
    capabilities: { tools: false, input: ['text'], output: ['text'] },
    variants: item.variants.map(id => ({ id, body: { agy_effort: id } })),
    time: { released: 0 }, cost: [], status: 'alpha', enabled: false,
    // Zero is an explicit unknown sentinel. Disabled entries cannot be selected;
    // no context window/output budget is copied from an unrelated model.
    limit: { context: 0, output: 0 },
  })
  return models
}

export const policy = Object.freeze({
  interface: 'opencode.agy-native-provider-policy/v4', pluginAPI: 'promise-provider.models.set+command+session-hooks/context+compaction',
  providerID: 'antigravity', dynamicCatalog: 'PUBLIC_PROVIDER_MODELS_SET_EXPLICIT_REFRESH', outputLimit: 'PROVIDER_MANAGED_CLI_NO_EXACT_TOKEN_CAP',
  tools: 'CANDIDATE_MCP_HANDOFF_NOT_MODEL_QUALIFIED', images: 'CANDIDATE_OWNED_DATA_URL_NOT_MODEL_QUALIFIED',
  catalog: 'GET /v1/models caches; POST /v1/models/refresh reads CLI; unavailable choices visibly labeled; IDs/selection unchanged',
  generationRule: { fallback: 32000, max: 256000 },
})

export function makePlugin({ gatewayURL = 'http://127.0.0.1:18201/v1', nativeOutputRule = policy.generationRule, catalogEnabled = true } = {}) {
  const target = endpoint(gatewayURL)
  if (!target || nativeOutputRule.fallback !== 32000 || nativeOutputRule.max !== 256000) fail('AGY_POLICY_ABI_MISMATCH', 'Expected reviewed Native output allowance rule and loopback AGY route')
  return {
    id: 'opencode.provider.agy-native-candidate',
    async setup(ctx) {
      let bound = false, catalog = null, state = 'UNREQUESTED', loading, loadingExplicit = false, attempted = false, ready = false, closed = false
      const lifetime = new AbortController(), defaults = new Map(), registrations = []
      const binding = editor => {
        const provider = editor.get('antigravity')?.provider
        bound = endpoint(provider?.settings?.baseURL) === target
        if (!bound) { defaults.clear(); return }
        if (provider.package !== '@opencode/ai/providers/openai-compatible') fail('AGY_ROUTE_PACKAGE_MISMATCH', 'AGY policy requires the Native OpenAI-compatible route')
        for (const input of [provider.body, provider.settings]) {
          if (unsupported(input) || input?.maxTokens != null) fail('AGY_UNSUPPORTED_CONFIGURED_GENERATION', 'Explicit provider generation settings are not supported by AGY CLI')
        }
      }
      let providerRegistration, modelRegistration
      const reload = async () => { await ctx.provider.reload(); await ctx.model.reload() }
      const reassertInventory = async () => {
        // Config creates custom providers and explicit models AFTER external setup.
        // Once bounded discovery settles, re-register through the public API after
        // those config transforms. No timers, global config edits or Core reload.
        await modelRegistration?.dispose(); await providerRegistration?.dispose()
        if (closed) return
        providerRegistration = await ctx.provider.transform(applyProvider)
        modelRegistration = await ctx.model.transform(applyModels)
      }
      const refresh = (explicit = false) => {
        if (closed || !bound) return Promise.reject(Object.assign(new Error('The AGY catalog route is not bound in this Native Location'), { code: 'AGY_ROUTE_NOT_BOUND' }))
        if (loading) {
          // A cached automatic GET is not an explicit CLI refresh. Join it first,
          // then share one genuine POST with any other explicit command waiters.
          if (explicit && !loadingExplicit) return loading.catch(() => {}).then(() => refresh(true))
          return loading
        }
        loadingExplicit = explicit
        attempted = true; state = 'LOADING'
        loading = (async () => {
          try {
            const next = await loadCatalog(target, AbortSignal.any([lifetime.signal, AbortSignal.timeout(10000)]), { refresh: explicit })
            if (closed) return
            catalog = next; state = 'READY'; await reassertInventory(); await reload()
          } catch {
            if (closed) return
            state = 'UNAVAILABLE'
            // Failure is local to this provider. Other provider inventories and
            // unrelated Location/plugin initialization remain usable.
            try { await reassertInventory(); await reload() } catch {}
            fail('AGY_CATALOG_UNAVAILABLE', 'The AGY catalog is unavailable; no model fallback was selected')
          } finally { loading = undefined; loadingExplicit = false }
        })()
        return loading
      }
      const discover = () => {
        // A synchronous transform only schedules one bounded fetch AFTER a matching
        // provider route has been observed. Foreign Locations never touch this URL.
        if (catalogEnabled && ready && bound && !attempted && !closed) void refresh().catch(() => {})
      }
      const applyProvider = editor => {
        binding(editor)
        if (!bound) return
        const record = editor.get('antigravity')
        const models = catalogEnabled && catalog ? contributeCatalog(record, catalog) : [...record.models.values()].map(copy)
        const configured = new Set(record.models.keys())
        const controlled = models.map(model => ({ ...model, settings: { ...model.settings, generationControls: { schema: 'opencode.generation-controls/v1', maxTokens: 'unsupported', temperature: 'unsupported', automaticSessionOutput: 'provider-managed', usage: 'provider-reported-or-absent', hardBudgetEnforcement: false } } }))
        editor.models.set('antigravity', !catalogEnabled || state === 'READY' ? controlled : controlled.map(model => configured.has(model.id)
          ? annotateCatalog(copy(model), { availability: 'CATALOG_UNAVAILABLE', revision: catalog?.revision ?? null }, 'CLI catalog unavailable')
          : { ...model, enabled: false }))
        discover()
      }
      if (catalogEnabled) registrations.push(await ctx.command.transform(editor => editor.add({
        name: 'agy-catalog-refresh', description: 'Refresh the AGY CLI model and effort catalog', execute: () => refresh(true),
      })))
      const applyModels = editor => {
        defaults.clear()
        const record = editor.provider.get('antigravity')
        binding({ get: () => record }); discover()
        if (!bound) return
        const current = editor.list('antigravity')
        const shown = catalogEnabled && catalog ? contributeCatalog({ models: new Map(current.map(m => [m.id, m])) }, catalog) : current.map(copy)
        for (const value of shown) {
          const model = catalogEnabled && state !== 'READY' && value.enabled !== false
            ? annotateCatalog(copy(value), { availability: 'CATALOG_UNAVAILABLE', revision: catalog?.revision ?? null }, 'CLI catalog unavailable') : value
          model.settings = { ...model.settings, generationControls: { schema: 'opencode.generation-controls/v1', maxTokens: 'unsupported', temperature: 'unsupported', automaticSessionOutput: 'provider-managed', usage: 'provider-reported-or-absent', hardBudgetEnforcement: false } }
          // Config names/limits/caps/overlays are now present; preserve them while
          // exposing provider policy and honest catalog presentation in final Model.Info.
          editor.update('antigravity', model.id, draft => Object.assign(draft, model))
          for (const input of [model.body, model.settings, ...model.variants.flatMap(v => [v.body, v.settings])]) {
            if (unsupported(input) || input?.maxTokens != null) fail('AGY_UNSUPPORTED_CONFIGURED_GENERATION', 'Explicit model/variant generation settings are not supported by AGY CLI')
          }
          if (model.enabled === false) continue
          const output = model.limit.output
          if (!Number.isFinite(output)) fail('AGY_MODEL_LIMIT_REQUIRED', 'Native model output metadata is required')
          defaults.set(model.id, Math.min(output > 0 ? output : nativeOutputRule.fallback, nativeOutputRule.max))
        }
      }
      await reassertInventory()
      registrations.push({ dispose: async () => { await modelRegistration?.dispose(); await providerRegistration?.dispose() } })
      const omitAutomaticLimit = evt => {
        if (!bound || evt.model.providerID !== 'antigravity') return
        if (catalogEnabled && state !== 'READY') fail('AGY_CATALOG_UNAVAILABLE', 'The AGY catalog is not ready; no fallback was selected')
        if (catalog) {
          const model = catalog.models.get(evt.model.modelID ?? evt.model.id)
          if (!model || (evt.model.variant !== undefined && !model.variants.includes(evt.model.variant))) fail('AGY_SELECTION_UNAVAILABLE', 'The selected model or effort is absent from the current CLI catalog; no fallback was chosen')
        }
        const expected = defaults.get(evt.model.id)
        if (expected === undefined) fail('AGY_UNBOUND_MODEL', 'Selected model was not in the matching Native provider inventory')
        if (unsupported(evt.options)) fail('AGY_UNSUPPORTED_EXPLICIT_GENERATION', 'AGY CLI does not support the requested sampling/generation option')
        if (evt.options.maxTokens !== undefined && evt.options.maxTokens !== expected) fail('AGY_UNSUPPORTED_EXPLICIT_TOKEN_LIMIT', 'A non-default output token cap cannot be enforced by AGY CLI')
        delete evt.options.maxTokens
      }
      for (const name of ['context', 'compaction']) registrations.push(await ctx.session.hook(name, omitAutomaticLimit, { providerID: 'antigravity' }))
      registrations.push(await ctx.session.hook('model.request', evt => {
        if (!bound || evt.model.providerID !== 'antigravity') return
        if (endpoint(evt.baseURL) !== target) fail('AGY_ROUTE_CHANGED', 'AGY output policy cannot apply to a different backend')
        if (catalogEnabled && state !== 'READY') fail('AGY_CATALOG_UNAVAILABLE', 'The AGY catalog is not ready; no fallback was selected')
      }, { providerID: 'antigravity' }))
      ready = true; discover()
      return async () => {
        closed = true; lifetime.abort()
        await loading?.catch(() => {})
        for (const registration of registrations.reverse()) await registration.dispose()
      }
    },
  }
}
export default makePlugin()
