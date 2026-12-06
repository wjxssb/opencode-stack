// Observations prepared by the adapter, not proof of provider delivery or model perception.
// Deduplication records which pixel hashes were attached to a tool return. The host
// may still resize, reject or omit media. Explicit current-revision review is separate.
// Persisted `delivered` counters retain their old key for state compatibility only.
import { createHash } from 'node:crypto'

const canon = (v) => JSON.stringify(v, (k, x) => (x && typeof x === 'object' && !Array.isArray(x)
  ? Object.fromEntries(Object.keys(x).sort().map((key) => [key, x[key]])) : x))

export const viewKey = (view, params = {}) => createHash('sha256')
  .update(canon({ view, shading: params.shading ?? null, overlays: params.overlays ?? null, size: params.max_size ?? null, targets: params.targets ?? null }))
  .digest('hex').slice(0, 12)

export class FrameLedger {
  constructor({ limit = 400 } = {}) {
    this.limit = limit
    this.sessions = new Map()
  }

  session(id) {
    let s = this.sessions.get(id)
    if (!s) {
      s = { seq: 0, byHash: new Map(), byId: new Map(), lastByView: new Map(), delivered: 0, suppressed: 0, suppressedBytes: 0 }
      this.sessions.set(id, s)
    }
    return s
  }

  /** Decide for one image: deliver it (new observation) or suppress it (same pixels already attached). */
  admit(sessionID, image, { view, params, sceneRevision, force = false }) {
    const s = this.session(sessionID)
    const vk = viewKey(view, params)
    const seen = s.byHash.get(image.frame_hash)
    if (seen && !force) {
      s.suppressed++
      s.suppressedBytes += image.png_bytes || 0
      seen.repeats = (seen.repeats || 0) + 1
      return { deliver: false, observation: seen, sameView: seen.viewKey === vk,
               revisionChanged: seen.scene_revision !== sceneRevision }
    }
    const obs = { id: `obs-${++s.seq}`, frame_hash: image.frame_hash, png_sha256: image.png_sha256, viewKey: vk,
                  view: image.view, name: image.name, scene_revision: sceneRevision, t: Date.now(), width: image.width,
                  height: image.height }
    const previous = s.lastByView.get(vk)
    s.byHash.set(image.frame_hash, obs)
    s.byId.set(obs.id, obs)
    s.lastByView.set(vk, obs)
    s.delivered++
    if (s.byId.size > this.limit) {
      const oldest = s.byId.keys().next().value
      const o = s.byId.get(oldest)
      s.byId.delete(oldest)
      if (s.byHash.get(o.frame_hash) === o) s.byHash.delete(o.frame_hash)
    }
    return { deliver: true, observation: obs, previousOfView: previous }
  }

  get(sessionID, id) {
    return this.session(sessionID).byId.get(id)
  }

  export(sessionID) {
    const s = this.session(sessionID)
    return { seq: s.seq, delivered: s.delivered, suppressed: s.suppressed, observations: [...s.byId.values()].slice(-200) }
  }

  import(sessionID, data) {
    const s = this.session(sessionID)
    s.seq = data?.seq || 0
    s.delivered = data?.delivered || 0
    s.suppressed = data?.suppressed || 0
    for (const o of data?.observations || []) {
      s.byId.set(o.id, o)
      s.byHash.set(o.frame_hash, o)
      s.lastByView.set(o.viewKey, o)
    }
  }

  stats(sessionID) {
    const s = this.session(sessionID)
    return { prepared_attachments: s.delivered, perception: 'NOT_PROVEN', suppressed: s.suppressed, suppressed_bytes: s.suppressedBytes }
  }
}
