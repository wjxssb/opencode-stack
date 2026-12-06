// Unambiguous repairs of shapes models commonly produce. Each rule maps one shape to exactly one meaning; anything
// ambiguous is left alone and reported back by Blender (UNRESOLVED / VALIDATION_FAILED with the valid forms).
import { PREDICATE_KINDS, INSPECT_WHAT, VIEW_NAMES, OP_NAMES, HISTORY_OPS } from './tools.mjs'

const KINDS = new Set(PREDICATE_KINDS)
const MESH_KEYS = ['verts', 'faces', 'edges', 'verts_min', 'verts_max', 'faces_min', 'faces_max', 'edges_min', 'edges_max']
const BBOX_KEYS = ['min', 'max', 'center', 'dims']
const WHAT_ALIASES = { scene: 'capsule', state: 'capsule', 'scene state': 'capsule', overview: 'capsule', summary: 'capsule',
                       status: 'capsule', all: 'capsule', context: 'capsule', object_list: 'objects', list: 'objects',
                       material: 'materials', modifier: 'modifiers', topology: 'mesh', audit: 'mesh', code: 'python', diff: 'changes' }

export function normalizePredicate(p) {
  if (!p || typeof p !== 'object' || Array.isArray(p)) return p
  if (typeof p.kind === 'string') return KINDS.has(p.kind) ? p : { ...p, kind: p.kind.toLowerCase().replace(/[\s-]/g, '_') }
  const keys = Object.keys(p)
  if (keys.length === 1 && KINDS.has(keys[0]) && p[keys[0]] && typeof p[keys[0]] === 'object') return { kind: keys[0], ...p[keys[0]] }
  if (typeof p.type === 'string' && KINDS.has(p.type) && !p.kind) {
    const { type, ...rest } = p
    return { kind: type, ...rest }
  }
  if ('expr' in p) return { kind: 'expr', ...p }
  if ('support' in p) return { kind: 'rests_on', ...p }
  if (MESH_KEYS.some((k) => k in p)) return { kind: 'mesh', ...p }
  if (BBOX_KEYS.some((k) => k in p) && p.object) return { kind: 'bbox', ...p }
  if ('path' in p) return { kind: 'prop', ...p }
  if ('inputs' in p && p.object) return { kind: 'material', ...p }
  if ('question' in p) return { kind: 'visual', ...p }
  return p
}

// Scalar shapes every door sees (the plugin's native calls and the MCP door alike): JSON-encoded lists/objects,
// numeric strings for counters, "true"/"false" for flags, and blender_edit's observe as an object.
const JSON_KEYS = ['ops', 'verify', 'predicates', 'targets', 'views', 'custom_views', 'focus', 'gates', 'spec']
const INT_KEYS = ['expected_scene_revision', 'expected_context_revision', 'max_size', 'limit', 'since_revision', 'wait_s', 'samples', 'max_crops', 'offset', 'deadline_s']
const BOOL_KEYS = ['isolate', 'force', 'overlays']

function coerceScalars(tool, out, notes) {
  for (const k of JSON_KEYS) {
    if (typeof out[k] === 'string') {
      try { out[k] = JSON.parse(out[k]); notes.push(`${k} was a JSON string`) } catch {}
    }
  }
  for (const k of INT_KEYS) {
    if (typeof out[k] === 'string' && /^\d+$/.test(out[k])) { out[k] = Number(out[k]); notes.push(`${k} was a string`) }
  }
  for (const k of BOOL_KEYS) {
    if (typeof out[k] === 'string' && /^(true|false)$/i.test(out[k])) { out[k] = out[k].toLowerCase() === 'true'; notes.push(`${k} was a string`) }
  }
  if (tool === 'blender_edit' && out.observe !== undefined && typeof out.observe !== 'object' && typeof out.observe !== 'boolean') {
    out.observe = /^(false|no|off|0)$/i.test(String(out.observe)) ? false : {}
    notes.push('observe is {views:[...]} or false')
  }
  if (tool === 'blender_edit' && out.observe === true) out.observe = {}
  if (tool === 'blender_edit' && Array.isArray(out.observe)) out.observe = { views: out.observe }
}

// Fields that belong to exactly one op kind. An op whose `op` is missing or wrong ({"op":"base_color", target, inputs…}
// was sent 2026-10-22 and refused by the schema) is repaired when its fields name one kind; delete/select/rename are
// never inferred (destructive or ambiguous).
const OP_FIELDS = {
  material: ['base_color', 'roughness', 'metallic', 'specular', 'inputs', 'emission_color', 'emission_strength', 'alpha', 'ior', 'slot', 'replace'],
  create: ['kind', 'size', 'radius', 'depth', 'radius1', 'radius2', 'segments', 'rings', 'vertices', 'subdivisions', 'major_radius', 'minor_radius', 'empty_type'],
  transform: ['translate', 'rotate_deg', 'scale_by', 'bottom_at'],
  set: ['path', 'value'],
  modifier: ['props', 'apply'],
  parent: ['child'],
  camera: ['look_at', 'frame_objects', 'fov_deg', 'lens', 'clip', 'from_direction'],
  keyframe: ['keys', 'interpolation'],
  path_follow: ['points', 'path_name'],
  proxy_character: ['height', 'facing_deg', 'pose'],
  face: ['toward', 'yaw_only'],
  duplicate: ['count', 'offset', 'linked', 'with_children'],
  join: ['into'],
  separate: ['by'],
  collection: ['objects'],
}
const OPS = new Set(OP_NAMES)

export function inferOp(o) {
  if (!o || typeof o !== 'object' || Array.isArray(o) || OPS.has(o.op)) return null
  const keys = Object.keys(o)
  const found = new Set()
  for (const [kind, fields] of Object.entries(OP_FIELDS)) {
    if (fields.some((f) => keys.includes(f))) found.add(kind)
    if (typeof o.op === 'string' && fields.includes(o.op)) found.add(kind)
  }
  for (const k of ['op', 'type', 'kind']) if (typeof o[k] === 'string' && OPS.has(o[k]) && !(k === 'kind' && o.target === undefined)) found.add(o[k])
  if (found.has('create') && !o.kind && !(typeof o.type === 'string' && !OPS.has(o.type))) found.delete('create')
  if (found.has('create') && found.has('transform')) found.delete(o.kind ? 'transform' : 'create')
  if (found.has('modifier') && !(o.type || o.op === 'modifier')) found.delete('modifier')
  if (found.has('parent') && !o.parent) found.delete('parent')
  if (found.has('set') && !('path' in o && 'value' in o)) found.delete('set')
  if (found.size !== 1) return null
  const [op] = found
  return { op, note: `ops[?].op "${o.op ?? ''}" → "${op}" (its fields are ${op}'s)` }
}

export function normalizeArgs(tool, input) {
  const out = { ...input }
  const notes = []
  coerceScalars(tool, out, notes)
  const fixList = (k) => {
    if (!Array.isArray(out[k])) return
    const before = JSON.stringify(out[k])
    out[k] = out[k].map(normalizePredicate)
    if (JSON.stringify(out[k]) !== before) notes.push(`${k}: predicates take {kind, ...} (normalized)`)
  }
  if (tool === 'blender_edit') {
    fixList('verify')
    // An empty structured edit contributes no mutation; it must not conflict
    // with the code/script the model actually supplied.
    if (Array.isArray(out.ops) && out.ops.length === 0) {
      delete out.ops
      notes.push('empty ops omitted')
    }
  }
  if (tool === 'blender_verify') fixList('predicates')
  if (tool === 'blender_inspect' && typeof out.what === 'string' && !INSPECT_WHAT.includes(out.what)) {
    const w = WHAT_ALIASES[out.what.toLowerCase().trim()]
    if (w) { notes.push(`what "${out.what}" means "${w}"`); out.what = w }
  }
  for (const k of ['views']) {
    if (Array.isArray(out[k])) out[k] = out[k].map((v) => (typeof v === 'string' && VIEW_NAMES.includes(v.toLowerCase()) ? v.toLowerCase() : v))
  }
  if (typeof out.shading === 'string') out.shading = out.shading.toUpperCase()
  if (tool === 'blender_edit' && Array.isArray(out.ops)) {
    out.ops = out.ops.map((o, i) => {
      if (o && typeof o === 'object' && !o.op && typeof o.type === 'string' && OPS.has(o.type)) {
        const { type, ...rest } = o
        notes.push('ops take {op, ...}')
        return { op: type, ...rest }
      }
      const inf = inferOp(o)
      if (inf) {
        notes.push(inf.note.replace('ops[?]', `ops[${i}]`))
        const { op: _bad, ...rest } = o
        return { op: inf.op, ...rest }
      }
      return o
    })
  }
  if (tool === 'blender_job' && !out.op) {
    if (out.kind) { out.op = 'start'; notes.push('op omitted: kind given → start') }
    else if (out.job_id || out.operation_id) { out.op = 'wait'; notes.push('op omitted: job_id/operation_id given → wait') }
  }
  if (tool === 'blender_txn' && !out.op && out.txn) { out.op = 'status'; notes.push('op omitted: txn given → status') }
  if (tool === 'blender_audit' && out.gates !== undefined) {
    // "all", true or one name mean what they say: the list of gates
    if (out.gates === true || (typeof out.gates === 'string' && /^(all|every|\*)$/i.test(out.gates.trim()))) { out.gates = []; notes.push('gates: all') }
    else if (typeof out.gates === 'string') { out.gates = out.gates.split(/[\s,]+/).filter(Boolean).map((g) => g.toLowerCase()); notes.push('gates was a string') }
  }
  if (tool === 'blender_audit') {
    if (Array.isArray(out.scope)) { out.targets = out.scope; out.scope = 'targets'; notes.push('scope was a list → targets') }
    if (typeof out.scope === 'string') {
      const sc = out.scope.toLowerCase().trim()
      if (['changed', 'recent', 'last', 'mine', 'edits', 'session', 'my edits'].includes(sc)) out.scope = 'changed'
      else if (['all', 'scene', 'full', 'everything', '*', 'whole scene'].includes(sc)) out.scope = 'all'
      else if (['targets', 'target', 'objects'].includes(sc)) out.scope = 'targets'
      else { out.targets = [...(Array.isArray(out.targets) ? out.targets : []), out.scope]; out.scope = 'targets'; notes.push('scope named an object → targets') }
    }
    if (typeof out.targets === 'string') { out.targets = [out.targets]; notes.push('targets was a string') }
    if (!out.scope) out.scope = Array.isArray(out.targets) && out.targets.length ? 'targets' : 'changed'
  }
  if (tool === 'blender_history') {
    if (!out.op && out.step !== undefined) { out.op = 'show'; notes.push('op omitted: step given → show') }
    else if (!out.op && out.from !== undefined) { out.op = 'diff'; notes.push('op omitted: from given → diff') }
    else if (!out.op) { out.op = 'list'; notes.push('op omitted → list') }
    for (const k of ['step', 'from', 'to', 'limit']) if (typeof out[k] === 'string' && /^\d+$/.test(out[k])) { out[k] = Number(out[k]); notes.push(`${k} was a string`) }
    if (typeof out.op === 'string' && !HISTORY_OPS.includes(out.op) && HISTORY_OPS.includes(out.op.toLowerCase())) out.op = out.op.toLowerCase()
    if (out.observe !== undefined && typeof out.observe !== 'object' && typeof out.observe !== 'boolean') out.observe = !!out.observe
  }
  return { input: out, notes }
}
