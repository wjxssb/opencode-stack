// The model-facing Blender tool surface: 11 tools, shared by the OpenCode plugin and the MCP adapter.
// Descriptions are kept short; details live in blender_lookup kind:"help" (local, free).

const str = { type: 'string' }
const int = { type: 'integer' }
const bool = { type: 'boolean' }
const strs = { type: 'array', items: str }
const obj = (properties, required = []) => ({ type: 'object', properties, required, additionalProperties: false })
const loose = { type: 'object', additionalProperties: true }

const VIEWS = 'viewport | camera | front | back | left | right | top | bottom | iso'
export const VIEW_NAMES = ['viewport', 'camera', 'front', 'back', 'left', 'right', 'top', 'bottom', 'iso']
export const PREDICATE_KINDS = ['exists', 'absent', 'location', 'bbox', 'mesh', 'material', 'rests_on', 'prop', 'count', 'visual', 'matches_target', 'attached', 'connected',
                                'in_frame', 'aims_at', 'faces', 'keyframes', 'constraint', 'in_collection', 'on_path', 'bones', 'assembly_bbox']
export const OP_NAMES = ['create', 'transform', 'set', 'material', 'modifier', 'rename', 'delete', 'parent', 'select',
                         'camera', 'keyframe', 'path_follow', 'constraint', 'collection', 'join', 'separate', 'duplicate', 'proxy_character', 'face', 'mesh_repair', 'recipe', 'mirror_layout']
export const INSPECT_WHAT = ['capsule', 'graph', 'animation', 'camera', 'objects', 'object', 'materials', 'modifiers', 'mesh', 'selection', 'changes', 'render', 'collections']
// Every object has one identity: its uid (opencode_uid, 32 hex), the same after a rename, a save, a history restore and a
// Blender restart. Wherever an object is named (target, targets, object, child, parent, support, …) a name, {uid:"…"} or the
// uid string itself is accepted, and results give the uid beside the name.
export const UID_NOTE = 'Objects are named by name or by uid: {uid:"<32 hex>"} or the uid string in any field that takes an object ' +
  '(a uid stays the same through renames; a unique prefix of 8+ characters also finds it). `uid` alone is the op\'s subject (target).'
export const HISTORY_OPS = ['list', 'show', 'diff', 'restore', 'checkpoint', 'check']
export const GATE_NAMES = ['object', 'geometry', 'camera', 'animation', 'output']
const enumOf = (values) => ({ type: 'string', enum: values })
const xyz = { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 };
const bound = { anyOf: [{ type: 'number' }, xyz], description: 'bbox uses an XYZ array [x,y,z]; prop/count uses one scalar. Do not pass an object with x/y/z keys.' };
const predicate = { type: 'object', properties: { kind: enumOf(PREDICATE_KINDS), min: bound, max: bound, center: xyz, dims: xyz }, required: ['kind'], additionalProperties: true }
const op = { type: 'object', properties: { op: enumOf(OP_NAMES), kind: { type: 'string', description: 'Required for create: primitive name, e.g. cube. Use op:create plus kind:cube; primitive is not a field.' }, bottom_at: { type: 'number', description: 'World Z height of the object bottom, one scalar (0 puts it on the ground). Not an XYZ vector; location is the XYZ position.' } }, required: ['op'], additionalProperties: true }
const nums = { type: 'array', items: { type: 'number' } }
const customView = obj({ from: nums, look_at: nums, lens: { type: 'number' }, ortho: bool, ortho_scale: { type: 'number' }, name: str })
const viewList = { type: 'array', items: enumOf(VIEW_NAMES) }
const observeSpec = obj({ views: viewList, custom_views: { type: 'array', items: customView }, targets: strs, max_size: int, shading: str, isolate: bool })
const observe = { anyOf: [observeSpec, bool] }

export const PREDICATES = `(object fields take a name or {uid}) exists{object,type?} · absent{object} · location{object,equals,tol?} · bbox{object,min?:[x,y,z],max?:[x,y,z],center?:[x,y,z],dims?:[x,y,z],tol?} · ` +
  `mesh{object,verts?,faces?,edges?} · material{object,name?,inputs{socket:value}} · rests_on{object,support,centered?} · ` +
  `prop{object,path,equals|min|max} · count{type?,name_prefix?,equals|min|max} (every object in the scene, camera and lights included; ` +
  `a create is already checked by exists, so count is rarely needed) · visual{question,views} · ` +
  `matches_target{target, min_iou?} (measured against a blender_target reference; FAIL refutes, also over a visual verdict) · ` +
  `attached{object, to, max_gap?} (the parts touch, or are within max_gap m, default 5 mm; one inside the other counts) · ` +
  `connected{objects} (they form one touching assembly; a refutation names the separate groups). An edit that parts two objects that touched is held as a detached error. ` +
  `Camera and motion, measured: in_frame{objects, camera?, min_fraction?, margin?, frames?:[start,end]} (the share of each object the camera frames; says which side is cut) · ` +
  `aims_at{object, toward|point, max_angle_deg?} · faces{object, toward|point|direction, yaw_only?, max_angle_deg?} · ` +
  `keyframes{object, path, keys:[{frame, value?}], absent?:[frames]} · constraint{object, name?|type?, target?, enabled?, absent?} · ` +
  `in_collection{object, collection, only?, absent?} · on_path{object, curve, frames:[start,end], tol?} · bones{object, names} · ` +
  `assembly_bbox{objects, min?, max?, center?, dims?} (the bounds of several objects together, e.g. a character and its parts).`

export const OPS = `(${UID_NOTE}) create{kind:cube|uv_sphere|ico_sphere|cylinder|cone|plane|torus|monkey|empty|camera|light_*, name, size|radius|depth, ` +
  `location:[x,y,z], rotation_deg, scale, rests_on|bottom_at:number (world Z of bottom; 0 = ground)} · transform{target, location|rotation_deg|scale|translate|rotate_deg|scale_by|rests_on} · ` +
  `set{target (an object, or "scene" / "world" / "render")|datablock, path, value} · material{target, name, base_color, roughness, metallic, specular, inputs{}} ` +
  `(one name = one look: objects that share a name share the material; a second op giving that name different inputs within one edit gets its own <name>.001, said in the result) · ` +
  `modifier{target, type, props, apply?} · rename{target,name} · delete{targets} · parent{child,parent} · select{targets,active} · ` +
  // typed scene operations: the geometry is computed in Blender, never by hand (no Euler angles, no matrix assignments)
  `camera{target? (default: the scene camera; with name: makes one), look_at: [x,y,z]|object, frame_objects:[objects] (stands where all of them are in the picture; ` +
  `view: front|back|left|right|top|iso or from_direction:[x,y,z], margin?), lens | fov_deg, clip:[start,end], location?, active?} · ` +
  `keyframe{target, path: location|rotation_deg|scale|data.lens|…, frame, value, index?, interpolation?: BEZIER|LINEAR|CONSTANT} or keys:[{frame, value}], remove? · ` +
  `path_follow{target, points:[[x,y,z],…] | path: curve object, frames:[start,end], look_at?: object|[x,y,z], follow?} (constant speed along the path) · ` +
  `constraint{action: add|set|remove, target, type, to: object, name?, props?, enabled?, influence?} · ` +
  `collection{name, action: link|move|unlink|remove, objects, parent?} · join{targets, into?, name?} · separate{target, by: loose|material, names?} · ` +
  `duplicate{target, name?, count?, offset?:[x,y,z], linked?, with_children?} (each copy has its own uid) · ` +
  `proxy_character{name, height (m), location:[x,y,z] (the ground point it stands on), facing_deg | toward: object|[x,y,z], pose?: a|t} ` +
  `(a stand-in person: an armature with bones hips, spine, chest, neck, head, shoulder/upper_arm/forearm/hand .L/.R, thigh/shin/foot .L/.R and one capsule per bone; its front is -Y) · ` +
  `face{target, toward: object|[x,y,z] | direction:[x,y,z], yaw_only?} (turns it about the vertical so its front points there) · ` +
  `recipe{kind: table|desk|bench|stool|chair, target (an existing box: it becomes top or seat + legs (+ back), same place, same outer box) | name + location + size:[w,d,h] + facing_deg?, back?: +y|-y|+x|-x, leg?, top?, seat_height?, inset? (m)} ` +
  `mesh_repair{target, action: normals_outward | fill_holes | merge_doubles | delete_loose, distance?} (the minimal repair of a mesh's topology: ` +
  `faces turned outward, an open boundary closed with a face, doubled vertices merged, loose vertices and edges removed; never a modifier for these). ` +
  `A pose op on an object whose location/rotation is keyframed needs keyframe:true (or frame:n), else the next frame change undoes it.`

export const TOOLS = [
  {
    name: 'blender_inspect',
    description: 'Live Blender scene, read-only. Returns the SceneContextCapsule (scene_revision, file, mode, active, ' +
      'selection, objects, render, activity; with `targets`: per-object facts + digest). Start every Blender task here: ' +
      'writes need the scene_revision it returns. Drill down with `what`: graph (the scene graph: one row per object with its uid, ' +
      'semantic type, parent and children, world matrix and bounds, modifiers, constraints with their targets, animation channels and ' +
      'keyframe ranges, what it depends on, and the edits that made and changed it; page with limit/offset, filter with query/type, ' +
      'or name targets), objects (query/type filter), object, materials, ' +
      'animation (frame range, and per animated or constrained object its channels with keyframes, constraints, drivers), camera (lens, ' +
      'field of view, clip, pose, what drives it, and how much of each object it frames now), ' +
      'modifiers, mesh (topology audit), selection, changes (since_revision), render, collections. Every object has a uid that survives ' +
      'renames: use it instead of guessing names (targets and every op/predicate field take a name or a uid). Native scripts run only through edit with verification.',
    input: obj({ what: enumOf(INSPECT_WHAT), targets: strs, query: str, type: str, limit: int, offset: int, since_revision: int }),
  },
  {
    name: 'blender_see',
    description: `Look at the scene: renders views offscreen (the user's viewport is not moved) and returns them as images with ` +
      `their scene_revision, view and frame hash. views: ${VIEWS} (axis views are orthographic, framed on \`targets\`); ` +
      'custom_views: [{from:[x,y,z], look_at:[x,y,z], lens?, ortho?}]. ' +
      'A frame identical to one you already received is not re-sent (FRAME_UNCHANGED + its observation id): change the view, ' +
      'inspect numbers, or pass force:true. Objects whose bounds enclose a target are hidden for that capture (said in the ' +
      'result); isolate:true draws the targets alone, isolate:false never hides anything. ' +
      'Prefer numbers (blender_inspect / verify) for exact facts; look for shape, placement, shading. To look at the result of an ' +
      'edit, pass observe to blender_edit instead (same call).',
    input: obj({ views: viewList, custom_views: { type: 'array', items: customView }, targets: strs, max_size: int,
                 shading: enumOf(['SOLID', 'MATERIAL', 'RENDERED', 'WIREFRAME']), overlays: bool, isolate: bool, force: bool }),
  },
  {
    name: 'blender_edit',
    description: 'Change the scene as one verified transaction: gates (revision, user activity, pause, lease) → checkpoint ' +
      '(undo step; .blend copy if destructive) → change → verify → frames of the result. Every change is a numbered history step ' +
      'with a .blend checkpoint (blender_history). Failed edits and edits refuted by their own ops\' checks are reverted exactly; ' +
      'an edit refuted only by your own `verify` expectations is KEPT pending (the ops ran as asked): re-verify with corrected ' +
      'predicates, accept with a reason, or revert. Required: subgoal (stable label for retries), intent, expected_scene_revision ' +
      `(from your latest inspect/result). Prefer \`ops\` (auto-verified): ${OPS}. \`code\` (Python, bpy/bmesh, runs in the 3D View) ` +
      'when ops cannot express it, alone or after ops in the same edit (ops run first; code is stopped after deadline_s, default 30 s: ' +
      'heavy work belongs in blender_job); give `verify` predicates for code, else the ' +
      'edit stays VERIFYING (not done). Code > 20 lines needs `justification`; long scripts go in a file: script_path + script_sha256. ' +
      `verify: ${PREDICATES}. observe: by default the result comes back as images (the camera view when the scene has a camera, plus ` +
      'a close-up of what changed, material shading, plus a native-resolution crop of small targets): look at them before the next step. ' +
      'observe:{views, targets, shading, max_size} chooses the views (close-ups: targets:[...]); observe:false skips. The result also carries ' +
      'an AUDIT of what changed, measured (penetrations with depth and place, objects below the ground, floating): an error finding keeps the ' +
      'edit pending without blocking you — the next edit that fixes it accepts it, or blender_txn accept takes a reason. ' +
      'After a failed write, a retry must include `reflection` {cause, evidence, change}.',
    input: obj({
      subgoal: str, intent: str, expected_scene_revision: int, expected_context_revision: int, targets: strs,
      expected_target_digests: { type: 'object', additionalProperties: str },
      ops: { type: 'array', items: op }, code: str, script_path: str, script_sha256: str, justification: str,
      deadline_s: { type: 'number', description: 'Seconds the code may run before it is stopped and the edit reverted (default 30, at most 300).' },
      risk: int, verify: { type: 'array', items: predicate }, observe, on_refuted: enumOf(['revert', 'keep']), uses_selection: bool,
      reflection: obj({ cause: str, evidence: str, change: str }),
    }, ['subgoal', 'intent', 'expected_scene_revision']),
  },
  {
    name: 'blender_verify',
    description: `Check facts against the current scene: SUPPORTED / REFUTED / UNRESOLVED (UNRESOLVED is not success). ${PREDICATES}. ` +
      'With `txn`, the result settles that pending edit (all SUPPORTED → ACCEPTED; an edit kept for audit findings needs the fix or an accept with a reason). ' +
      "For a visual check, look at a frame of the edit's revision, then send visual_verdict {observation_id, verdict: SUPPORTED|REFUTED, reason} " +
      '(alone, or with predicates: the predicates run first).',
    input: obj({ predicates: { type: 'array', items: predicate }, txn: str,
                 visual_verdict: obj({ observation_id: str, verdict: enumOf(['SUPPORTED', 'REFUTED']), reason: str }) }),
  },
  {
    name: 'blender_txn',
    description: 'Edit transactions: status | list | revert (newest first, like undo: revert later edits first, then older ones; ' +
      'proven exact or NEEDS_HUMAN; refused with nothing undone if someone else changed the scene since) | ' +
      'accept (only with evidence) | checkpoint (save a .blend copy now). Every accepted AI edit is also one undo step the user can undo.',
    input: obj({ op: enumOf(['status', 'list', 'revert', 'accept', 'checkpoint']), txn: str, reason: str }, ['op']),
  },
  {
    name: 'blender_history',
    description: 'Step history of the scene: every edit (and restore, checkpoint) is a numbered step with a .blend checkpoint of ' +
      'its result and the frames taken then. list {limit?} (newest first; says when the user changed the scene after a step) · ' +
      'show {step} (what changed, the ops/code, verification, the scene diff from the step before, its frames) · diff {from, to?} ' +
      '(between two steps; to omitted = now: per object uid what was added, removed, renamed, reparented, and by how much it moved, ' +
      'turned or scaled; modifier, constraint and keyframe changes; the camera\'s lens and pose; the render settings; and the edits ' +
      'in between) · check {step} (reads the step\'s two checkpoint files again in a separate headless Blender and recomputes its ' +
      'diff: CONSISTENT, or what differs) · restore {step, expected_scene_revision, reason} (bring the ' +
      'scene back to exactly that step\'s state as a new step: the current state is checkpointed first, so a restore is itself undone ' +
      'by restoring that checkpoint; one Ctrl+Z for the user) · checkpoint {label} (save a named step now).',
    input: obj({ op: enumOf(HISTORY_OPS), step: int, from: int, to: int, limit: int, reason: str, label: str, expected_scene_revision: int,
                 inventory: bool, frames: bool, observe }, ['op']),
  },
  {
    name: 'blender_job',
    description: 'Long or uncertain work. status / wait {operation_id}: the outcome of an operation that was still running or ' +
      'whose connection dropped (never re-send it blind); status with no id: whether anything of ours is queued or running in Blender ' +
      '(settles an unknown outcome that has no recorded id). wait_idle: wait until Blender is idle (no user operation, render ' +
      'or busy main thread). start {kind: render|script|audit, engine?, samples?, resolution?, output?, focus?, previous?, wait_s?} runs ' +
      'heavy work in a separate headless Blender on a saved copy (GUI stays responsive); with wait_s (≤ 600) the same call waits and returns ' +
      'the result. A render comes back with its image AND its audit: near-black spots attributed to the object and material under them ' +
      '(black on a light material = geometry), native-resolution crops of `focus` (default: what your edits changed since the last render) ' +
      'and the diff against `previous` (an earlier render path). kind audit = full-scene geometry audit on the copy (+ render audit of `image`). ' +
      'kind export {frames?:[start,end], resolution?, label?, out?, resume?, blend?} = Geometry Package for image/video models: per frame clay PNG, ' +
      'depth/normal/object-id/motion EXR, cameras (OpenCV K + extrinsics), animation and pose bones, scene graph, manifest with sha256, ' +
      'validated against the scene; CPU only (never a GPU). resume:true continues an interrupted export into the same out. blend: export a ' +
      'saved .blend (a history step) instead of the live scene. kind validate {package} re-checks a package. ' +
      'kind snapshot {frames?, resolution?, out?, blend?} = scene_snapshot.json (opencode.scene-snapshot/1: per object uid and one hash each for ' +
      'geometry, deform, transform, animation, material, visibility; camera, lights, world, external files) without rendering; two snapshots ' +
      'diff into what a change makes stale. kind identify {blend, save?} = give every object of a saved .blend a rename-proof opencode_uid: ' +
      'a dry run unless save:true, which copies the file to a backup beside it first. ' +
      'wait {job_id, wait_s ≤ 600} returns the result when done (still RUNNING → progress: wait again); status/log/cancel {job_id}.',
    input: obj({ op: enumOf(['status', 'wait', 'wait_idle', 'start', 'log', 'cancel']), operation_id: str, job_id: str,
                 kind: enumOf(['render', 'script', 'audit', 'export', 'validate', 'snapshot', 'identify']), save: bool, code: str, script_path: str, frame: int, engine: str,
                 samples: int, resolution: { type: 'array', items: int }, output: str, wait_s: int, focus: strs, previous: str,
                 image: str, max_crops: int, targets: strs, frames: { type: 'array', items: int, minItems: 2, maxItems: 2 },
                 out: str, label: str, resume: bool, threads: int, preview: bool, package: str, blend: str }, ['op']),
  },
  {
    name: 'blender_audit',
    description: 'Measured audit, not an impression. scope "changed" (default): the objects your edits touched in this session; ' +
      '"all": every object (headless on a saved copy, up to a minute or two); or targets:[…]. Geometry: penetrations (how deep, where), ' +
      'objects below the ground, floating with nothing under them. With image or job_id (a finished render job): near-black spots in ' +
      'the render attributed to the object and material they lie on (black on a light material = geometry: a gap into an unlit cavity, ' +
      'overlapping faces, an inverted face), native-resolution crops of the audited objects and of the spots (your zoom, with pixels), ' +
      'and the diff against `previous`. Run it before calling work done: every error finding is fixed or accepted with a reason. ' +
      'QUALITY GATES: with `gates` (any of object, geometry, camera, animation, output; [] or omitted with a spec = all) the scene is held against a ' +
      'spec (`spec` inline or `spec_path`: {objects:[{uid|name, type?, parent?, position?, size_m?, facing?{toward}, on_ground?}], count?, ' +
      'constraints?[{object, type, target?}], camera?{subjects, min_in_frame?, occlusion?[{front, behind}], lens_mm?}, animation?{frames, moving?, ' +
      'static?, no_penetration?, keyframes?}, output?{resolution, fps, frames, file_format, …}}) and measured stage by stage: each check gives its ' +
      'metric, value and threshold, the objects by uid, the evidence (frame, key, file) and, where one op would put it right, that op as `repair`. ' +
      'Without a spec the gates check what needs none (the audit, mesh anomalies, constraint conflicts, motion jumps, a shaking camera, missing files). ' +
      '`stage` names the stage being accepted; `blend` runs the gates headless on a saved .blend (a history step) instead of the live scene. ' +
      'A gate that fails is not done: repair what the checks name (only that), then run the same gates again.',
    input: obj({ scope: enumOf(['changed', 'all', 'targets']), targets: strs, image: str, job_id: str, previous: str, max_crops: int, wait_s: int,
                 gates: { type: 'array', items: enumOf(GATE_NAMES) }, spec: loose, spec_path: str, stage: str, blend: str }),
  },
  {
    name: 'blender_target',
    description: 'Reference pictures as measured goals. set {name, image (absolute path of a local picture), view (the Blender axis view showing the same face as the ' +
      'picture: front = X–Z plane, right/left = Y–Z, top/bottom = X–Y; an aircraft modelled along X: side elevation = front, planform = ' +
      'top/bottom, nose-on = right/left; mirror images are matched automatically), objects (what to measure, e.g. the ' +
      'orbiter parts; collections allowed), crop?:[x,y,w,h] (one view of a multi-view sheet), erase?:[[x,y,w,h]…] (parts that are not the goal), flip_x?, threshold?, real_length_m?, min_iou? ' +
      '(default 0.85)} reads the subject\'s silhouette and keeps it with the .blend for every later session. compare {name?} draws the ' +
      'objects\' exact orthographic silhouette and returns IoU, length:height, where along the length the shape is too thin/thick, and one ' +
      'picture (reference next to the overlay). Use orthographic references (three-views, elevations, or a ComfyUI image prompted as an ' +
      'orthographic side/top view on a plain background); a perspective picture guides look and colour only. Compare after each shaping ' +
      'step; never call the model "matching the reference" while compare FAILS. list | remove {name}.',
    input: obj({ op: enumOf(['set', 'compare', 'list', 'remove']), name: str, image: str, view: enumOf(['front', 'back', 'left', 'right', 'top', 'bottom']),
                 objects: strs, crop: { type: 'array', items: { type: 'number' }, minItems: 4, maxItems: 4 }, flip_x: bool,
                 threshold: int, keep: enumOf(['largest', 'all']), real_length_m: { type: 'number' }, min_iou: { type: 'number' },
                 erase: { type: 'array', items: { type: 'array', items: { type: 'number' }, minItems: 4, maxItems: 4 },
                          description: 'rectangles [x,y,w,h] in the picture\'s own pixels that are not the goal (drawn landing gear, a stand)' } }, ['op']),
  },
  {
    name: 'blender_control',
    description: 'Bridge control: health (connection, Blender state, diagnosis) | launch {file?} (open the Blender window with the bridge ' +
      'when it is not running, optionally with an absolute .blend; returns when the bridge answers. Never start Blender from a shell, and ' +
      'never stop Blender to clear an OpenCode-side error) | lease_release (let another session write) | ' +
      'pause (stop AI writes; only the user can resume, in Blender) | replan {subgoal, plan} (required after NEEDS_REPLAN) | governor (retry state).',
    input: obj({ op: enumOf(['health', 'launch', 'lease_release', 'pause', 'replan', 'governor']), file: str, subgoal: str, plan: str }, ['op']),
  },
  {
    name: 'blender_lookup',
    description: "Ask the running Blender for its real API instead of guessing from memory: 'Type.property', 'scene.render.engine', " +
      "node names ('Principled BSDF'), operators ('mesh.bevel', with poll in the current context), or kind:'search'. " +
      "kind:'help' (tool/op/predicate reference), kind:'log' {query: log ref} (full stdout/traceback of an edit) are local and free.",
    input: obj({ query: str, kind: enumOf(['auto', 'rna', 'enum', 'node', 'operator', 'search', 'help', 'log']) }, ['query']),
  },
]

export const HELP = {
  overview: 'Blender not running → blender_control {op:"launch"} (its own window and unit; never from a shell, never killed to clear an error). ' +
    'Loop: blender_inspect (capsule, scene_revision) → blender_edit (ops or code + verify, expected_scene_revision) → ' +
    'result says ACCEPTED (verified) / VERIFYING (needs blender_verify, or kept pending because only your own checks differed) / ' +
    'REVERTED (nothing kept; read error + next_action) / REJECTED (gate refused; nothing ran). Every edit returns frames of its ' +
    'result: look at them (shape, placement, shading, detail) before the next step; blender_see with targets for close-ups. ' +
    'Never re-send a write whose outcome is unknown: blender_job status (with its operation_id, or none when none was recorded), then inspect. ' +
    'A refused call names the call that unblocks it; never drive the bridge port with your own client (it skips verification and history). ' +
    'Blender gone (crash, restart)? blender_control {op:"health"} names the files the scene can be reopened from (its .blend, Blender autosaves); launch with file:. ' +
    'After STALE_CONTEXT/STALE_TARGET, read changed_since and re-plan. ' +
    'Every change is a history step with a checkpoint: blender_history list / show / diff / restore brings any earlier state back exactly. ' +
    'Evidence beats eyes: every edit returns a measured audit of what it changed and frames with native-resolution crops; a render job ' +
    'returns its image with its audit; blender_audit {scope:"all"} is the gate before "done".',
  gates: 'blender_audit {gates:[object|geometry|camera|animation|output], spec | spec_path, stage?, blend?}: the scene measured against a spec, per gate ' +
    'PASS / FAIL / not fully measured, each failing check with its metric, the objects by uid, evidence and a `repair` op when one typed op fixes it. ' +
    'Each gate is an acceptance signal blender_gate:<scene>#<stage>.<gate> bound to the scene snapshot it measured. The same gates run outside any ' +
    'session: blender -b file.blend --factory-startup --python ops/verify_scene.py -- --spec spec.json --out report.json.',
  audit: 'blender_edit → audit of what changed (penetration ≥ 2 cm or below the ground = error, kept pending; 3 mm–2 cm overlap / floating = warn). ' +
    'blender_job start kind:render wait_s → image + render audit (dark spots → object/material, crops of focus, diff vs previous). ' +
    'blender_audit {scope: changed|all|targets, image|job_id, previous} on demand. An error finding is fixed by a new edit (the pending edit ' +
    'does not block it and is accepted when the fix clears the finding) or accepted with a reason (blender_txn accept): never ignored. ' +
    'An accepted finding does not hold later edits again unless it gets worse; a finding between objects an edit did not change is pre-existing, not caused by it.',
  history: 'blender_history: list (steps newest first, with user changes between them) · show {step} (ops/code, verification, ' +
    'the scene diff from the step before, frames) · diff {from, to} (opencode.scene-diff/2: per uid what changed and by how much, ' +
    'camera values, render settings; each step carries its txn, operation id and trace/span ids) · check {step} (recompute the ' +
    'step\'s diff from its two checkpoint files, headless) · restore {step, expected_scene_revision, reason} (exact, checkpointed ' +
    'first, one undo step) · checkpoint {label}. Steps survive a Blender restart (checkpoints are .blend files).',
  ops: OPS,
  predicates: PREDICATES,
  errors: 'PYTHON_SYNTAX, PYTHON_RUNTIME, BPY_API_MISMATCH (lists the real names), CONTEXT_INCORRECT (shows mode/active), ' +
    'OBJECT_NOT_FOUND (closest names; says when the object was renamed or deleted), STALE_CONTEXT, STALE_TARGET, ' +
    'MAIN_THREAD_BUSY, RENDER_BUSY, TIMEOUT_UNKNOWN, OPERATION_OUTCOME_UNKNOWN (blender_job status settles it), NOT_EXECUTED (failed in OpenCode, nothing sent), LEASED, ' +
    'AI_PAUSED, HUMAN_ACTIVE, READ_SCRIPT_REQUIRES_EDIT, EXECUTABLE_VERIFICATION_REFUSED, VALIDATION_FAILED, VISUAL_MISMATCH, IO_PATH, ADDON_DISCONNECTED, PROTOCOL_ERROR, STEP_NOT_FOUND, CHECKPOINT_MISSING, ' +
    'CODE_DEADLINE (code ran past deadline_s and was stopped; a single long call into Blender itself is only stopped once it returns); governor: ' +
    'REFLECTION_REQUIRED, STRATEGY_INVALIDATED, NEEDS_REPLAN, NEEDS_HUMAN, OPERATION_IN_FLIGHT, COMPLEXITY_GATE, PENDING_EDIT.',
  levels: 'Risk levels: 1 transform/visibility/property/camera/keyframe/face/collection/duplicate, 2 modifiers/nodes/materials/constraint/path_follow/proxy_character, 3 topology/boolean/join/separate/mesh_repair/delete/apply/large ' +
    'scripts (a .blend checkpoint is saved first; if it cannot be saved the edit is refused).',
}

export const TOOL_NAMES = TOOLS.map((t) => t.name)
