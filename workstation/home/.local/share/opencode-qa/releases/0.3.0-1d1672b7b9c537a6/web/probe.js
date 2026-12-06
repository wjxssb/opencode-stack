// In-page probe for scene_audit (injected before the page's own scripts).
// - registers three.js scenes and renderers through the official devtools hook (__THREE_DEVTOOLS__ 'observe');
// - world-space mesh intersection (triangle–triangle, Möller), penetration depth of vertices inside a closed mesh,
//   minimum clearance between named pairs;
// - renders any registered scene from extra cameras into PNG data URLs;
// - SVG element overlaps by point sampling (isPointInFill/isPointInStroke in each element's own coordinates).
(() => {
  if (window.__qa) return
  const seen = { scenes: new Set(), renderers: new Set() }
  const hook = new EventTarget()
  hook.addEventListener('observe', (e) => {
    const o = e.detail
    if (!o) return
    if (o.isScene) seen.scenes.add(o)
    else if (o.isWebGLRenderer || (o.render && o.domElement)) {
      if (!seen.renderers.has(o)) {
        seen.renderers.add(o)
        // remember the camera and scene the page renders with: extra views copy its camera class and restore its frame
        const orig = o.render.bind(o)
        o.render = (scene, camera) => { if (!window.__qaBusy) { seen.lastCamera = camera; seen.lastScene = scene }; return orig(scene, camera) }
      }
    }
  })
  hook.addEventListener('register', () => {})
  Object.defineProperty(window, '__THREE_DEVTOOLS__', { value: hook, configurable: true })

  // ---------------------------------------------------------------------------------------------- geometry
  const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
  const len = (a) => Math.hypot(a[0], a[1], a[2])

  function nameOf(o) {
    const parts = []
    for (let p = o; p && !p.isScene; p = p.parent) parts.unshift(p.name || p.type + (p.id != null ? '#' + p.id : ''))
    return parts.join('/')
  }
  // what a person can recognise an unnamed part by: its shape and colour
  function labelOf(o) {
    const g = o.geometry && o.geometry.type ? o.geometry.type.replace(/Geometry$/, '') : '?'
    const m = Array.isArray(o.material) ? o.material[0] : o.material
    const c = m && m.color && m.color.getHexString ? '#' + m.color.getHexString() : ''
    return `${g}${c ? ' ' + c : ''}${o.isInstancedMesh ? ' ×' + o.count : ''}`
  }
  function groupOf(o, depth) {
    const chain = []
    for (let p = o; p && !p.isScene; p = p.parent) chain.unshift(p)
    const g = chain[Math.min(depth, chain.length) - 1] || o
    return g.name || g.type + '#' + g.id
  }
  // world triangles of a mesh (instanced meshes: every instance), as Float64Array [ax,ay,az,bx,...] per triangle
  function worldTriangles(mesh) {
    const g = mesh.geometry
    if (!g || !g.attributes || !g.attributes.position) return []
    const pos = g.attributes.position, idx = g.index
    const count = idx ? idx.count : pos.count
    const mats = []
    mesh.updateWorldMatrix(true, false)
    const mw = mesh.matrixWorld.elements
    if (mesh.isInstancedMesh) {
      const M = mesh.matrixWorld.clone()
      const I = mesh.matrixWorld.clone()
      for (let k = 0; k < mesh.count; k++) { mesh.getMatrixAt(k, I); mats.push(M.clone().multiply(I).elements) }
    } else mats.push(mw)
    const out = []
    const tmp = [0, 0, 0]
    const get = (i) => { tmp[0] = pos.getX(i); tmp[1] = pos.getY(i); tmp[2] = pos.getZ(i); return tmp }
    for (const e of mats) {
      const tri = new Float64Array(Math.floor(count / 3) * 9)
      for (let t = 0, k = 0; t + 2 < count; t += 3) {
        for (let v = 0; v < 3; v++) {
          const i = idx ? idx.getX(t + v) : t + v
          const p = get(i)
          tri[k++] = e[0] * p[0] + e[4] * p[1] + e[8] * p[2] + e[12]
          tri[k++] = e[1] * p[0] + e[5] * p[1] + e[9] * p[2] + e[13]
          tri[k++] = e[2] * p[0] + e[6] * p[1] + e[10] * p[2] + e[14]
        }
      }
      out.push(tri)
    }
    return out
  }
  function bbox(tris) {
    const b = [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity]
    for (const T of tris) for (let i = 0; i < T.length; i += 3) {
      for (let c = 0; c < 3; c++) { if (T[i + c] < b[c]) b[c] = T[i + c]; if (T[i + c] > b[c + 3]) b[c + 3] = T[i + c] }
    }
    return b
  }
  const boxOverlap = (a, b, pad = 0) => a[0] - pad <= b[3] && b[0] - pad <= a[3] && a[1] - pad <= b[4] && b[1] - pad <= a[4] && a[2] - pad <= b[5] && b[2] - pad <= a[5]
  const triBox = (T, i) => [Math.min(T[i], T[i + 3], T[i + 6]), Math.min(T[i + 1], T[i + 4], T[i + 7]), Math.min(T[i + 2], T[i + 5], T[i + 8]),
    Math.max(T[i], T[i + 3], T[i + 6]), Math.max(T[i + 1], T[i + 4], T[i + 7]), Math.max(T[i + 2], T[i + 5], T[i + 8])]

  // Uniform grid of triangles for one mesh restricted to a box
  function grid(tris, box, cells = 24) {
    const size = [box[3] - box[0], box[4] - box[1], box[5] - box[2]].map((v) => Math.max(v, 1e-9))
    const n = cells
    const map = new Map()
    const cell = (x, y, z) => [Math.min(n - 1, Math.max(0, Math.floor((x - box[0]) / size[0] * n))), Math.min(n - 1, Math.max(0, Math.floor((y - box[1]) / size[1] * n))), Math.min(n - 1, Math.max(0, Math.floor((z - box[2]) / size[2] * n)))]
    tris.forEach((T, ti) => {
      for (let i = 0; i < T.length; i += 9) {
        const b = triBox(T, i)
        if (!boxOverlap(b, box)) continue
        const lo = cell(b[0], b[1], b[2]), hi = cell(b[3], b[4], b[5])
        for (let x = lo[0]; x <= hi[0]; x++) for (let y = lo[1]; y <= hi[1]; y++) for (let z = lo[2]; z <= hi[2]; z++) {
          const key = (x * n + y) * n + z
          let a = map.get(key); if (!a) map.set(key, (a = [])); a.push(ti, i)
        }
      }
    })
    return { map, cell, n }
  }

  // Möller 1997 triangle-triangle intersection; returns the intersection segment or null
  function triTri(A, i, B, j) {
    const a0 = [A[i], A[i + 1], A[i + 2]], a1 = [A[i + 3], A[i + 4], A[i + 5]], a2 = [A[i + 6], A[i + 7], A[i + 8]]
    const b0 = [B[j], B[j + 1], B[j + 2]], b1 = [B[j + 3], B[j + 4], B[j + 5]], b2 = [B[j + 6], B[j + 7], B[j + 8]]
    const nB = cross(sub(b1, b0), sub(b2, b0)); const dB = -dot(nB, b0)
    const da = [dot(nB, a0) + dB, dot(nB, a1) + dB, dot(nB, a2) + dB]
    const eps = 1e-12 * (len(nB) + 1)
    if ((da[0] > eps && da[1] > eps && da[2] > eps) || (da[0] < -eps && da[1] < -eps && da[2] < -eps)) return null
    const nA = cross(sub(a1, a0), sub(a2, a0)); const dA = -dot(nA, a0)
    const db = [dot(nA, b0) + dA, dot(nA, b1) + dA, dot(nA, b2) + dA]
    const epsA = 1e-12 * (len(nA) + 1)
    if ((db[0] > epsA && db[1] > epsA && db[2] > epsA) || (db[0] < -epsA && db[1] < -epsA && db[2] < -epsA)) return null
    if (Math.abs(da[0]) <= eps && Math.abs(da[1]) <= eps && Math.abs(da[2]) <= eps) return null // coplanar: touching, not penetrating
    const D = cross(nA, nB)
    // segment of a triangle on the line L = O + tD, from its signed distances
    function seg(p, d) {
      const pts = []
      for (let k = 0; k < 3; k++) {
        const u = p[k], v = p[(k + 1) % 3], du = d[k], dv = d[(k + 1) % 3]
        if (du === 0) pts.push(u)
        if ((du > 0 && dv < 0) || (du < 0 && dv > 0)) { const s = du / (du - dv); pts.push([u[0] + (v[0] - u[0]) * s, u[1] + (v[1] - u[1]) * s, u[2] + (v[2] - u[2]) * s]) }
      }
      if (pts.length < 2) return null
      const ts = pts.map((q) => dot(q, D))
      let lo = 0, hi = 0
      ts.forEach((t, k) => { if (t < ts[lo]) lo = k; if (t > ts[hi]) hi = k })
      return [ts[lo], ts[hi], pts[lo], pts[hi]]
    }
    const sa = seg([a0, a1, a2], da), sb = seg([b0, b1, b2], db)
    if (!sa || !sb) return null
    const lo = Math.max(sa[0], sb[0]), hi = Math.min(sa[1], sb[1])
    if (hi < lo) return null
    const pickA = (t) => (Math.abs(t - sa[0]) < Math.abs(t - sa[1]) ? sa[2] : sa[3])
    const pickB = (t) => (Math.abs(t - sb[0]) < Math.abs(t - sb[1]) ? sb[2] : sb[3])
    const p = lo === sa[0] ? sa[2] : pickB(lo), q = hi === sa[1] ? sa[3] : pickB(hi)
    return [p, q, pickA]
  }

  // ray parity: is point p inside the closed triangle soup B? (ray +x; robust enough for clean meshes)
  function inside(p, Btris, g2) {
    let hits = 0
    const key = g2.key(p[1], p[2])
    const cand = g2.map.get(key) || []
    for (let c = 0; c < cand.length; c += 2) {
      const T = Btris[cand[c]], i = cand[c + 1]
      const v0 = [T[i], T[i + 1], T[i + 2]], e1 = sub([T[i + 3], T[i + 4], T[i + 5]], v0), e2 = sub([T[i + 6], T[i + 7], T[i + 8]], v0)
      const dir = [1, 1e-7, 2e-7]
      const h = cross(dir, e2), a = dot(e1, h)
      if (Math.abs(a) < 1e-14) continue
      const f = 1 / a, s = sub(p, v0), u = f * dot(s, h)
      if (u < 0 || u > 1) continue
      const qv = cross(s, e1), v = f * dot(dir, qv)
      if (v < 0 || u + v > 1) continue
      if (f * dot(e2, qv) > 0) hits++
    }
    return hits % 2 === 1
  }
  function yzGrid(tris, box, n = 32) {
    const sy = Math.max(box[4] - box[1], 1e-9), sz = Math.max(box[5] - box[2], 1e-9)
    const map = new Map()
    const ky = (y) => Math.min(n - 1, Math.max(0, Math.floor((y - box[1]) / sy * n)))
    const kz = (z) => Math.min(n - 1, Math.max(0, Math.floor((z - box[2]) / sz * n)))
    tris.forEach((T, ti) => {
      for (let i = 0; i < T.length; i += 9) {
        const b = triBox(T, i)
        for (let y = ky(b[1]); y <= ky(b[4]); y++) for (let z = kz(b[2]); z <= kz(b[5]); z++) {
          const k = y * n + z; let a = map.get(k); if (!a) map.set(k, (a = [])); a.push(ti, i)
        }
      }
    })
    return { map, key: (y, z) => ky(y) * n + kz(z) }
  }
  function closestOnTri(p, T, i) { // Ericson, real-time collision detection 5.1.5
    const a = [T[i], T[i + 1], T[i + 2]], b = [T[i + 3], T[i + 4], T[i + 5]], c = [T[i + 6], T[i + 7], T[i + 8]]
    const ab = sub(b, a), ac = sub(c, a), ap = sub(p, a)
    const d1 = dot(ab, ap), d2 = dot(ac, ap); if (d1 <= 0 && d2 <= 0) return a
    const bp = sub(p, b), d3 = dot(ab, bp), d4 = dot(ac, bp); if (d3 >= 0 && d4 <= d3) return b
    const vc = d1 * d4 - d3 * d2; if (vc <= 0 && d1 >= 0 && d3 <= 0) { const v = d1 / (d1 - d3); return [a[0] + ab[0] * v, a[1] + ab[1] * v, a[2] + ab[2] * v] }
    const cp = sub(p, c), d5 = dot(ab, cp), d6 = dot(ac, cp); if (d6 >= 0 && d5 <= d6) return c
    const vb = d5 * d2 - d1 * d6; if (vb <= 0 && d2 >= 0 && d6 <= 0) { const w = d2 / (d2 - d6); return [a[0] + ac[0] * w, a[1] + ac[1] * w, a[2] + ac[2] * w] }
    const va = d3 * d6 - d5 * d4; if (va <= 0 && d4 - d3 >= 0 && d5 - d6 >= 0) { const w = (d4 - d3) / ((d4 - d3) + (d5 - d6)); return [b[0] + (c[0] - b[0]) * w, b[1] + (c[1] - b[1]) * w, b[2] + (c[2] - b[2]) * w] }
    const den = 1 / (va + vb + vc), v = vb * den, w = vc * den
    return [a[0] + ab[0] * v + ac[0] * w, a[1] + ab[1] * v + ac[1] * w, a[2] + ab[2] * v + ac[2] * w]
  }
  function distToSoup(p, tris, limit = Infinity) {
    let best = limit
    for (const T of tris) for (let i = 0; i < T.length; i += 9) {
      const b = triBox(T, i)
      const dx = Math.max(b[0] - p[0], 0, p[0] - b[3]), dy = Math.max(b[1] - p[1], 0, p[1] - b[4]), dz = Math.max(b[2] - p[2], 0, p[2] - b[5])
      if (Math.hypot(dx, dy, dz) >= best) continue
      const q = closestOnTri(p, T, i); const d = len(sub(p, q)); if (d < best) best = d
    }
    return best
  }
  function vertices(tris, box) {
    const out = []
    for (const T of tris) for (let i = 0; i < T.length; i += 3) {
      const p = [T[i], T[i + 1], T[i + 2]]
      if (!box || (p[0] >= box[0] && p[0] <= box[3] && p[1] >= box[1] && p[1] <= box[4] && p[2] >= box[2] && p[2] <= box[5])) out.push(p)
    }
    return out
  }

  function collect(scene, opts) {
    const meshes = []
    scene.updateMatrixWorld(true)
    scene.traverseVisible((o) => {
      if (!o.isMesh || !o.geometry) return
      if (opts.exclude && opts.exclude.some((rx) => new RegExp(rx, 'i').test(nameOf(o)))) return
      const tris = worldTriangles(o)
      if (!tris.length) return
      meshes.push({ o, name: nameOf(o), label: labelOf(o), group: groupOf(o, opts.group_depth || 1), tris, box: bbox(tris), closed: opts.closed !== false })
    })
    return meshes
  }

  // The subject: meshes matching opts.focus (regex), else under named top-level groups, else what the page's camera
  // centres on (projected inside the middle of its view) and is not scenery-sized (< 25 % of the scene diagonal).
  function focusSet(scene, meshes, opts) {
    if (opts.focus) { const rx = new RegExp(opts.focus, 'i'); return { how: 'focus regex', set: new Set(meshes.filter((m) => rx.test(m.name)).map((m) => m.name)) } }
    const named = scene.children.filter((c) => c.name && !c.isLight && !c.isCamera)
    if (named.length) {
      const roots = new Set(named.map((c) => c.name))
      const set = new Set(meshes.filter((m) => roots.has(m.name.split('/')[0])).map((m) => m.name))
      if (set.size) return { how: 'named top-level groups: ' + [...roots].join(', '), set }
    }
    const cam = seen.lastCamera
    const span = bbox(meshes.flatMap((m) => m.tris)); const diag = Math.hypot(span[3] - span[0], span[4] - span[1], span[5] - span[2]) || 1
    const set = new Set()
    if (cam && cam.matrixWorldInverse && cam.projectionMatrix) {
      cam.updateMatrixWorld(true)
      const V = cam.matrixWorldInverse.elements, P = cam.projectionMatrix.elements
      const proj = (p) => { const x = V[0] * p[0] + V[4] * p[1] + V[8] * p[2] + V[12], y = V[1] * p[0] + V[5] * p[1] + V[9] * p[2] + V[13], z = V[2] * p[0] + V[6] * p[1] + V[10] * p[2] + V[14]
        const cx = P[0] * x + P[4] * y + P[8] * z + P[12], cy = P[1] * x + P[5] * y + P[9] * z + P[13], cw = P[3] * x + P[7] * y + P[11] * z + P[15]; return cw > 0 ? [cx / cw, cy / cw] : null }
      for (const m of meshes) {
        const size = Math.hypot(m.box[3] - m.box[0], m.box[4] - m.box[1], m.box[5] - m.box[2])
        const c = proj([(m.box[0] + m.box[3]) / 2, (m.box[1] + m.box[4]) / 2, (m.box[2] + m.box[5]) / 2])
        if (c && Math.abs(c[0]) < 0.5 && Math.abs(c[1]) < 0.6 && size < 0.25 * diag) set.add(m.name)
      }
    }
    return { how: 'centre of the page camera view', set }
  }

  function intersectPair(A, B, maxSeg = 4000) {
    const ov = [Math.max(A.box[0], B.box[0]), Math.max(A.box[1], B.box[1]), Math.max(A.box[2], B.box[2]), Math.min(A.box[3], B.box[3]), Math.min(A.box[4], B.box[4]), Math.min(A.box[5], B.box[5])]
    if (ov[3] < ov[0] || ov[4] < ov[1] || ov[5] < ov[2]) return null
    const G = grid(B.tris, ov)
    const segs = []
    let tests = 0
    for (const T of A.tris) {
      for (let i = 0; i < T.length; i += 9) {
        const b = triBox(T, i)
        if (!boxOverlap(b, ov)) continue
        const lo = G.cell(b[0], b[1], b[2]), hi = G.cell(b[3], b[4], b[5])
        const done = new Set()
        for (let x = lo[0]; x <= hi[0]; x++) for (let y = lo[1]; y <= hi[1]; y++) for (let z = lo[2]; z <= hi[2]; z++) {
          const cand = G.map.get((x * G.n + y) * G.n + z); if (!cand) continue
          for (let c = 0; c < cand.length; c += 2) {
            const k = cand[c] * 1e7 + cand[c + 1]; if (done.has(k)) continue; done.add(k)
            if (!boxOverlap(b, triBox(B.tris[cand[c]], cand[c + 1]))) continue
            tests++
            const s = triTri(T, i, B.tris[cand[c]], cand[c + 1])
            if (s) { segs.push([s[0], s[1]]); if (segs.length >= maxSeg) break }
          }
        }
      }
    }
    if (!segs.length) return null
    let length = 0; const sb = [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity]; const c = [0, 0, 0]
    for (const [p, q] of segs) {
      length += len(sub(p, q))
      for (const r of [p, q]) for (let k = 0; k < 3; k++) { sb[k] = Math.min(sb[k], r[k]); sb[k + 3] = Math.max(sb[k + 3], r[k]); c[k] += r[k] / (2 * segs.length) }
    }
    // penetration depth: vertices of each mesh inside the other, deepest distance to the other's surface
    let depth = 0, deepest = null, insideCount = 0
    for (const [P, Q] of [[A, B], [B, A]]) {
      if (!Q.closed) continue
      const g2 = yzGrid(Q.tris, Q.box)
      for (const v of vertices(P.tris, ov).slice(0, 3000)) {
        if (!inside(v, Q.tris, g2)) continue
        insideCount++
        const d = distToSoup(v, Q.tris)
        if (d > depth && d < Infinity) { depth = d; deepest = { point: v.map((x) => +x.toFixed(4)), of: P.name, into: Q.name } }
      }
    }
    return { segments: segs.length, curve_length: +length.toFixed(4), box: sb.map((x) => +x.toFixed(4)), centre: c.map((x) => +x.toFixed(4)), depth: +depth.toFixed(4), vertices_inside: insideCount, deepest, tests }
  }

  function audit(opts = {}) {
    const scenes = [...seen.scenes]
    if (!scenes.length) return { error: 'NO_THREE_SCENE', note: 'no three.js scene registered (the page does not use three.js, or it was created before the probe ran)' }
    const scene = seen.lastScene || scenes.find((s) => s.children.length) || scenes[0]
    const meshes = collect(scene, opts)
    const span = bbox(meshes.flatMap((m) => m.tris))
    const diag = Math.hypot(span[3] - span[0], span[4] - span[1], span[5] - span[2]) || 1
    const focus = focusSet(scene, meshes, opts)
    const fbox = focus.set.size ? bbox(meshes.filter((m) => focus.set.has(m.name)).flatMap((m) => m.tris)) : span
    const allowed = (a, b) => (opts.allow || []).some(([x, y]) => (new RegExp(x, 'i').test(a.name) && new RegExp(y, 'i').test(b.name)) || (new RegExp(x, 'i').test(b.name) && new RegExp(y, 'i').test(a.name)))
    const wanted = (a, b) => !opts.pairs || opts.pairs.some(([x, y]) => (new RegExp(x, 'i').test(a.name) && new RegExp(y, 'i').test(b.name)) || (new RegExp(x, 'i').test(b.name) && new RegExp(y, 'i').test(a.name)))
    const hits = [], allowedHits = []
    const t0 = performance.now()
    let pairsTested = 0, truncated = false
    for (let i = 0; i < meshes.length && !truncated; i++) for (let j = i + 1; j < meshes.length; j++) {
      const A = meshes[i], B = meshes[j]
      if (A.o.parent === B.o && B.o.parent === A.o) continue
      if (!wanted(A, B) || !boxOverlap(A.box, B.box)) continue
      if (performance.now() - t0 > (opts.budget_ms || 20000)) { truncated = true; break }
      pairsTested++
      const r = intersectPair(A, B)
      if (!r) continue
      // relative placement of B in A's frame: unchanged over time = a rigid build overlap; changing = parts that move against each other
      const rel = A.o.matrixWorld.clone().invert().multiply(B.o.matrixWorld).elements.map((x) => +x.toFixed(4))
      // where the contact is in each part's own frame: fixed in both = a joint; moving in one = sliding through it
      const local = (m, p) => { const e = m.clone().invert().elements; return [e[0] * p[0] + e[4] * p[1] + e[8] * p[2] + e[12], e[1] * p[0] + e[5] * p[1] + e[9] * p[2] + e[13], e[2] * p[0] + e[6] * p[1] + e[10] * p[2] + e[14]].map((x) => +x.toFixed(4)) }
      r.centre_in_a = local(A.o.matrixWorld, r.centre); r.centre_in_b = local(B.o.matrixWorld, r.centre)
      const size = (m) => Math.max(m.box[3] - m.box[0], m.box[4] - m.box[1], m.box[5] - m.box[2])
      const smaller = Math.min(size(A), size(B)) || 1
      const row = { a: A.name, b: B.name, a_label: A.label, b_label: B.label, in_focus: focus.set.has(A.name) || focus.set.has(B.name), same_group: A.group === B.group, group_a: A.group, group_b: B.group, ...r,
        depth_rel: +(r.depth / diag).toFixed(5), depth_of_smaller: +(r.depth / smaller).toFixed(4), rel }
      ;(allowed(A, B) ? allowedHits : hits).push(row)
    }
    hits.sort((x, y) => y.depth - x.depth || y.curve_length - x.curve_length)
    const clearance = []
    for (const [x, y, min] of opts.clearance || []) {
      const As = meshes.filter((m) => new RegExp(x, 'i').test(m.name)), Bs = meshes.filter((m) => new RegExp(y, 'i').test(m.name))
      let best = Infinity, where = null
      for (const A of As) for (const B of Bs) {
        for (const v of vertices(A.tris).filter((_, k) => k % 2 === 0).slice(0, 4000)) {
          const d = distToSoup(v, B.tris, best); if (d < best) { best = d; where = { point: v.map((q) => +q.toFixed(4)), a: A.name, b: B.name } }
        }
      }
      clearance.push({ a: x, b: y, min_required: min ?? null, min_found: best === Infinity ? null : +best.toFixed(4), where, ok: min == null ? null : best >= min })
    }
    const fdiag = Math.hypot(fbox[3] - fbox[0], fbox[4] - fbox[1], fbox[5] - fbox[2]) || diag
    return { meshes: meshes.length, scene_box: span.map((x) => +x.toFixed(3)), scene_diagonal: +diag.toFixed(3),
      focus: { how: focus.how, meshes: focus.set.size, box: fbox.map((x) => +x.toFixed(3)), diagonal: +fdiag.toFixed(3) }, pairs_tested: pairsTested, truncated,
      intersections: hits.slice(0, opts.max_hits || 600).map(({ tests, ...h }) => h), intersection_count: hits.length, allowed_intersections: allowedHits.length, clearance,
      names: meshes.map((m) => m.name).slice(0, 300) }
  }

  // ------------------------------------------------------------------------------------------- extra views
  function views(opts = {}) {
    const scene = seen.lastScene || [...seen.scenes].find((s) => s.children.length)
    const renderer = [...seen.renderers][0]
    if (!scene || !renderer) return { error: 'NO_THREE_RENDERER' }
    const canvas = renderer.domElement
    const cams = []
    scene.traverse((o) => { if (o.isCamera) cams.push(o) })
    const base = seen.lastCamera || cams[0]
    const meshes = collect(scene, { exclude: opts.exclude })
    let span = bbox(meshes.flatMap((m) => m.tris))
    if (!opts.target) { const f = focusSet(scene, meshes, opts); if (f.set.size) span = bbox(meshes.filter((m) => f.set.has(m.name)).flatMap((m) => m.tris)) }
    const centre = opts.target || [(span[0] + span[3]) / 2, (span[1] + span[4]) / 2, (span[2] + span[5]) / 2]
    const radius = (opts.radius || Math.hypot(span[3] - span[0], span[4] - span[1], span[5] - span[2]) / 2) || 1
    const C = window.__qaCameraCtor || (base && base.constructor)
    if (!C) return { error: 'NO_CAMERA_CLASS', note: 'the scene holds no camera to copy the class from; pass the page camera via window.__qaCameraCtor' }
    const dirs = { front: [0, 0, 1], back: [0, 0, -1], right: [1, 0, 0], left: [-1, 0, 0], top: [0, 1, 0.0001], three_quarter: [0.7, 0.45, 0.7], low: [0.6, -0.25, 0.8] }
    const want = opts.views || ['front', 'right', 'back', 'left', 'top', 'three_quarter']
    const out = []
    const fov = 35
    const dist = radius / Math.sin((fov / 2) * Math.PI / 180) * (opts.distance_factor || 1.05)
    for (const v of want) {
      const d = Array.isArray(v) ? v : dirs[v]; if (!d) continue
      const n = Math.hypot(...d)
      const cam = new C(fov, canvas.width / canvas.height, radius / 100, dist * 4)
      cam.position.set(centre[0] + d[0] / n * dist, centre[1] + d[1] / n * dist, centre[2] + d[2] / n * dist)
      cam.lookAt(centre[0], centre[1], centre[2])
      cam.updateMatrixWorld(true)
      window.__qaBusy = true
      try { renderer.render(scene, cam); out.push({ view: Array.isArray(v) ? 'dir ' + v.join(',') : v, png: canvas.toDataURL('image/png') }) } finally { window.__qaBusy = false }
    }
    if (seen.lastCamera) renderer.render(seen.lastScene || scene, seen.lastCamera)  // the page's own frame back
    return { views: out, centre, radius, size: [canvas.width, canvas.height] }
  }

  // ------------------------------------------------------------------------------------------------ SVG
  function svgAudit(opts = {}) {
    const sel = opts.selector || 'svg [id]'
    const els = [...document.querySelectorAll(sel)].filter((e) => e instanceof SVGGraphicsElement && e.getBBox && e.getScreenCTM())
      .filter((e) => { const r = e.getBoundingClientRect(); const cs = getComputedStyle(e); return r.width * r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && +cs.opacity !== 0 })
      .slice(0, opts.max_elements || 120)
    const step = opts.step || 2
    const geoms = (e) => (e instanceof SVGGeometryElement ? [e] : [...e.querySelectorAll('path,rect,circle,ellipse,line,polyline,polygon')])
    const hitsAt = (e, x, y) => {
      for (const g of geoms(e)) {
        const m = g.getScreenCTM(); if (!m) continue
        const p = new DOMPoint(x, y).matrixTransform(m.inverse())
        const cs = getComputedStyle(g)
        if ((cs.fill !== 'none' && g.isPointInFill(p)) || (cs.stroke !== 'none' && g.isPointInStroke(p))) return true
      }
      return false
    }
    const order = new Map(); [...document.querySelectorAll('svg *')].forEach((e, i) => order.set(e, i))
    const out = []
    for (let i = 0; i < els.length; i++) for (let j = i + 1; j < els.length; j++) {
      const a = els[i], b = els[j]
      if (a.contains(b) || b.contains(a)) continue
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect()
      const x0 = Math.max(ra.left, rb.left), x1 = Math.min(ra.right, rb.right), y0 = Math.max(ra.top, rb.top), y1 = Math.min(ra.bottom, rb.bottom)
      if (x1 <= x0 || y1 <= y0) continue
      let both = 0
      const box = [Infinity, Infinity, -Infinity, -Infinity]
      for (let y = y0 + step / 2; y < y1; y += step) for (let x = x0 + step / 2; x < x1; x += step) {
        if (hitsAt(a, x, y) && hitsAt(b, x, y)) { both++; box[0] = Math.min(box[0], x); box[1] = Math.min(box[1], y); box[2] = Math.max(box[2], x); box[3] = Math.max(box[3], y) }
      }
      if (both) out.push({ a: '#' + a.id, b: '#' + b.id, overlap_css_px2: both * step * step, box_css: [box[0], box[1], box[2] - box[0], box[3] - box[1]].map((v) => Math.round(v)), on_top: order.get(a) > order.get(b) ? '#' + a.id : '#' + b.id })
    }
    out.sort((x, y) => y.overlap_css_px2 - x.overlap_css_px2)
    return { elements: els.length, overlaps: out.slice(0, 80), overlap_count: out.length, step_css_px: step }
  }

  // ------------------------------------------------------------------------------------- page layout / design
  // What a reviewer sees on any page at this viewport: text drawn over other text, text cut off by its box, the page
  // wider than the window, images that did not load, text too faint for its background (WCAG ratio), click targets
  // smaller than 24 px. Each finding names the element (a CSS path) and its box in CSS px.
  function cssPath(el) {
    const parts = []
    for (let e = el; e && e.nodeType === 1 && parts.length < 5; e = e.parentElement) {
      let p = e.localName
      if (e.id) { parts.unshift(p + '#' + e.id); break }
      const cls = [...e.classList].slice(0, 2).join('.')
      if (cls) p += '.' + cls
      const sib = e.parentElement ? [...e.parentElement.children].filter((c) => c.localName === e.localName) : []
      if (sib.length > 1) p += `:nth-of-type(${sib.indexOf(e) + 1})`
      parts.unshift(p)
    }
    return parts.join(' > ')
  }
  // shown: not hidden by itself or any ancestor (display, visibility, opacity 0), not a 1-2 px screen-reader-only box
  const shown = (el) => {
    const r = el.getBoundingClientRect(); if (r.width <= 2 || r.height <= 2) return false
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const cs = getComputedStyle(e)
      if (cs.display === 'none' || +cs.opacity === 0 || (e === el && cs.visibility === 'hidden')) return false
      if (cs.clip && cs.clip !== 'auto' && /rect\(0/.test(cs.clip)) return false
    }
    return true
  }
  const opacityOf = (el) => { let o = 1; for (let e = el; e && e.nodeType === 1; e = e.parentElement) o *= +getComputedStyle(e).opacity; return o }
  // any CSS colour (rgb, oklch, lab, color(srgb …)) to sRGB with alpha, through a 1x1 canvas
  // an OffscreenCanvas: in an SVG document createElement('canvas') is an SVG-namespace node with no getContext
  let ctx2d = null
  const ctx = () => ctx2d || (ctx2d = (typeof OffscreenCanvas !== 'undefined' ? new OffscreenCanvas(1, 1) : document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')).getContext('2d', { willReadFrequently: true }))
  const rgb = (c) => {
    if (!c || c === 'transparent') return { r: 0, g: 0, b: 0, a: 0 }
    const g = ctx(); g.clearRect(0, 0, 1, 1); g.fillStyle = '#000'; g.fillStyle = c; g.fillRect(0, 0, 1, 1)
    const d = g.getImageData(0, 0, 1, 1).data
    return d[3] ? { r: d[0] * 255 / d[3], g: d[1] * 255 / d[3], b: d[2] * 255 / d[3], a: d[3] / 255 } : { r: 0, g: 0, b: 0, a: 0 }
  }
  const over = (top, under) => ({ r: top.r * top.a + under.r * (1 - top.a), g: top.g * top.a + under.g * (1 - top.a), b: top.b * top.a + under.b * (1 - top.a), a: 1 })
  const lum = (c) => { const f = (x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4 }; return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b) }
  // the colour behind the text: every background layer from the element up, blended bottom-up over white
  function background(el) {
    const layers = []
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const cs = getComputedStyle(e)
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null       // a picture behind: not measurable here
      const c = rgb(cs.backgroundColor)
      if (c.a > 0) { layers.push(c); if (c.a >= 0.999) break }
    }
    let bg = { r: 255, g: 255, b: 255, a: 1 }
    for (const c of layers.reverse()) bg = over(c, bg)
    return bg
  }
  function layoutAudit(opts = {}) {
    const vw = innerWidth, vh = innerHeight
    const max = opts.max_elements || 600
    const texts = []
    for (const el of document.body ? document.body.querySelectorAll('*') : []) {
      if (texts.length >= max) break
      if (el instanceof SVGElement || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(el.tagName)) continue
      const nodes = [...el.childNodes].filter((n) => n.nodeType === 3 && n.textContent.trim())
      if (!nodes.length || !shown(el)) continue
      const range = document.createRange(); const rects = []
      for (const n of nodes) { range.selectNodeContents(n); for (const q of range.getClientRects()) if (q.width > 0 && q.height > 0 && rects.length < 40) rects.push([q.left, q.top, q.right, q.bottom]) }
      if (rects.length) texts.push({ el, rects, box: [Math.min(...rects.map((q) => q[0])), Math.min(...rects.map((q) => q[1])), Math.max(...rects.map((q) => q[2])), Math.max(...rects.map((q) => q[3]))], text: nodes.map((n) => n.textContent.trim()).join(' ').slice(0, 60) })
    }
    const truncated = texts.length >= max
    const overlaps = []
    for (let i = 0; i < texts.length; i++) for (let j = i + 1; j < texts.length; j++) {
      const a = texts[i], b = texts[j]
      if (a.el.contains(b.el) || b.el.contains(a.el)) continue
      if (a.box[2] <= b.box[0] || b.box[2] <= a.box[0] || a.box[3] <= b.box[1] || b.box[3] <= a.box[1]) continue
      // the drawn lines themselves, not their union: two spans wrapping in one paragraph do not overlap (review)
      let area = 0, hit = null
      for (const p of a.rects) for (const q of b.rects) {
        const w = Math.min(p[2], q[2]) - Math.max(p[0], q[0]), h = Math.min(p[3], q[3]) - Math.max(p[1], q[1])
        if (w > 2 && h > 2) { area += w * h; hit = hit || [Math.max(p[0], q[0]), Math.max(p[1], q[1]), w, h] }
      }
      if (area > 0) overlaps.push({ ea: a.el, eb: b.el, a_text: a.text, b_text: b.text, area_css_px2: Math.round(area), box: hit.map(Math.round) })
    }
    overlaps.sort((x, y) => y.area_css_px2 - x.area_css_px2)
    const overlapList = overlaps.slice(0, 40).map(({ ea, eb, ...o }) => ({ a: cssPath(ea), b: cssPath(eb), ...o }))
    const clipped = []
    for (const t of texts) {
      const el = t.el, cs = getComputedStyle(el)
      const hides = /(hidden|clip)/.test(cs.overflowX + cs.overflowY) || cs.textOverflow === 'ellipsis'
      if (hides && (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1))
        clipped.push({ el: cssPath(el), text: t.text, hidden_px: [el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight] })
    }
    const pageWidth = document.documentElement.scrollWidth
    const all = document.body ? document.body.querySelectorAll('*') : []
    const wide = []
    if (pageWidth > vw + 1) {
      for (const el of all) {
        if (!shown(el)) continue
        const r = el.getBoundingClientRect()
        if (r.right > vw + 1 && r.width < pageWidth) wide.push({ el: cssPath(el), right_css_px: Math.round(r.right + scrollX), width: Math.round(r.width) })
        if (wide.length > 200) break
      }
      wide.sort((x, y) => y.right_css_px - x.right_css_px)
    }
    const broken = [...document.images].filter((im) => im.complete && im.naturalWidth === 0 && shown(im)).map((im) => ({ el: cssPath(im), src: (im.currentSrc || im.src || '').slice(0, 200) }))
    const faint = []
    for (const t of texts) {
      const cs = getComputedStyle(t.el), bg = background(t.el)
      if (!bg) continue
      const c = rgb(cs.color), fg = over({ ...c, a: c.a * opacityOf(t.el) }, bg)    // the text as drawn: its alpha and opacity over what is behind
      const l1 = lum(fg), l2 = lum(bg), ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
      const size = parseFloat(cs.fontSize), bold = +cs.fontWeight >= 700
      const need = size >= 24 || (bold && size >= 18.66) ? 3 : 4.5
      if (ratio < need) faint.push({ el: cssPath(t.el), text: t.text, ratio: +ratio.toFixed(2), needs: need, color: cs.color, background: `rgb(${bg.r}, ${bg.g}, ${bg.b})` })
    }
    faint.sort((x, y) => x.ratio - y.ratio)
    const small = []
    for (const el of document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link], [onclick]')) {
      if (!shown(el)) continue
      // a link inside running text is exempt (WCAG 2.5.8 "inline")
      if (el.localName === 'a' && getComputedStyle(el).display === 'inline' && el.parentElement && [...el.parentElement.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue
      const r = el.getBoundingClientRect()
      if (r.width < 24 || r.height < 24) small.push({ el: cssPath(el), size_css_px: [Math.round(r.width), Math.round(r.height)], label: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 40) })
    }
    return { viewport: [vw, vh], page_width: pageWidth, texts: texts.length, ...(truncated ? { checked_first_text_elements_only: max } : {}),
      not_checked: 'iframes and shadow DOM',
      text_overlaps: overlapList, text_overlap_count: overlaps.length, clipped_text: clipped.slice(0, 40), clipped_count: clipped.length,
      wider_than_window: pageWidth > vw + 1 ? { by_css_px: pageWidth - vw, widest: wide.slice(0, 10) } : null,
      broken_images: broken.slice(0, 20), low_contrast: faint.slice(0, 30), low_contrast_count: faint.length,
      small_targets: small.slice(0, 30), small_target_count: small.length }
  }

  const layoutSafe = (opts) => { try { return layoutAudit(opts) } catch (e) { return { error: String(e && e.message || e).slice(0, 300) } } }
  window.__qa = { audit, views, svgAudit, layoutAudit: layoutSafe, scenes: () => seen.scenes.size, renderers: () => seen.renderers.size }
})()
