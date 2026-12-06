// Heavy work off the GUI: a separate headless Blender (`blender -b`) on a saved copy of the scene, in its own
// systemd user scope (memory cap, no NVIDIA: CUDA hidden, Mesa GL/EGL), so a long render or batch script never
// freezes the user's Blender or makes the agent think a tool died.
//
// Liveness is evidence, not a timeout: process alive (pid), CPU time advancing, log growing, progress lines.
// A job is RUNNING until its process exits; `wait` returns after its window with the job still RUNNING if so.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'

// The add-on's standalone audit module: a job loads it from this path and audits the exact copy it rendered.
export const AUDIT_PY = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'addon', 'opencode_blender_bridge', 'audit.py')
// The add-on's Geometry Package module (exporter, validator, scene snapshot, identity), loaded the same way by export,
// validate, snapshot and identify jobs.
export const GEOPACK_PY = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'addon', 'opencode_blender_bridge', 'geopack.py')

const GPU_ENV = {
  CUDA_VISIBLE_DEVICES: '',
  __GLX_VENDOR_LIBRARY_NAME: 'mesa',
  __EGL_VENDOR_LIBRARY_FILENAMES: '/usr/share/glvnd/egl_vendor.d/50_mesa.json',
  VK_ICD_FILENAMES: '/usr/share/vulkan/icd.d/radeon_icd.json',
}
// Geometry Package jobs use no GPU at all (2026-11-09, the user: the two 5070 Ti are the LLM's, the CPU does Blender):
// Cycles on the CPU, the clay pass on Mesa's software rasterizer instead of the integrated GPU, no NVIDIA device for a
// container runtime either. The package records what the process could reach (receipts/export.json cpu_only).
export const CPU_ONLY_ENV = { ...GPU_ENV, LIBGL_ALWAYS_SOFTWARE: '1', GALLIUM_DRIVER: 'llvmpipe', NVIDIA_VISIBLE_DEVICES: 'void' }
const GEOPACK_KINDS = new Set(['export', 'validate', 'snapshot', 'identify'])
// Jobs that only read files and measure (no render, no GPU): a step's diff recomputed from its two checkpoints
// (scene_state.py), the quality gates on a saved copy (gates.py). Each module has a job(spec) entry.
const ENGINE_MODULES = { diff_check: 'scene_state.py', gates: 'gates.py' }
export const ENGINE_KINDS = new Set(Object.keys(ENGINE_MODULES))
const enginePy = (kind) => path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'addon', 'opencode_blender_bridge', ENGINE_MODULES[kind])

// After the render, the same process audits the image it wrote (dark spots → objects, crops of `focus`, diff against
// `previous`) and leaves audit.json + the crop PNGs next to the log; the audit never fails the render.
const AUDIT_STEP = (dir, call) => `
try:
    import importlib.util, os, traceback
    _s = importlib.util.spec_from_file_location("obb_audit", ${JSON.stringify(AUDIT_PY)})
    _m = importlib.util.module_from_spec(_s)
    _s.loader.exec_module(_m)
    _dir = ${JSON.stringify(dir)}
${call}
    with open(os.path.join(_dir, "audit.json"), "w") as _f:
        json.dump(_out, _f)
    print("OBB_JOB audit " + json.dumps(_brief), flush=True)
except Exception as _e:
    traceback.print_exc()
    print("OBB_JOB audit_error " + repr(_e)[:300], flush=True)
`

const RENDER_SCRIPT = (spec, dir) => `
import bpy, json, sys
s = bpy.context.scene
spec = json.loads(${JSON.stringify(JSON.stringify(spec))})
if spec.get("engine"): s.render.engine = spec["engine"]
if spec.get("resolution"): s.render.resolution_x, s.render.resolution_y = spec["resolution"][:2]; s.render.resolution_percentage = 100
if spec.get("samples"):
    if s.render.engine == "CYCLES": s.cycles.samples = int(spec["samples"]); s.cycles.device = "CPU"
    elif hasattr(s, "eevee"): s.eevee.taa_render_samples = int(spec["samples"])
if s.render.engine == "CYCLES": s.cycles.device = "CPU"
if spec.get("frame") is not None: s.frame_set(int(spec["frame"]))
s.render.filepath = spec["output"]
s.render.image_settings.file_format = "PNG"
print("OBB_JOB start", s.render.engine, s.render.resolution_x, s.render.resolution_y, flush=True)
bpy.ops.render.render(write_still=True)
print("OBB_JOB result " + json.dumps({"output": spec["output"]}), flush=True)
${AUDIT_STEP(dir, `    _rep = _m.render_audit(spec["output"], focus=spec.get("focus") or None, max_crops=int(spec.get("max_crops") or 8), out_dir=_dir, previous=spec.get("previous") or None)
    _out = {"render": _m.strip_pngs(_rep)}
    _brief = {"errors": _rep.get("errors"), "warnings": _rep.get("warnings"), "crops": len(_rep.get("crops") or []), "ms": _rep.get("ms")}`)}
`

const AUDIT_SCRIPT = (spec, dir) => `
import bpy, json, sys
spec = json.loads(${JSON.stringify(JSON.stringify(spec))})
print("OBB_JOB start audit", flush=True)
${AUDIT_STEP(dir, `    _geo = _m.geometry_audit(targets=spec.get("targets") or None, budget_s=float(spec.get("budget_s") or 120.0))
    _out = {"geometry": _geo}
    _brief = {"errors": _geo.get("errors"), "warnings": _geo.get("warnings"), "checked": len(_geo.get("checked") or []), "truncated": _geo.get("truncated"), "ms": _geo.get("ms")}
    if spec.get("image"):
        _rep = _m.render_audit(spec["image"], focus=spec.get("focus") or spec.get("targets") or None, max_crops=int(spec.get("max_crops") or 8), out_dir=_dir, previous=spec.get("previous") or None)
        _out["render"] = _m.strip_pngs(_rep)
        _brief["render_errors"] = _rep.get("errors"); _brief["render_warnings"] = _rep.get("warnings")`)}
print("OBB_JOB result " + json.dumps({"ok": True}), flush=True)
`

const SCRIPT_WRAPPER = (code) => `
import bpy, json, sys, traceback
print("OBB_JOB start", flush=True)
try:
    exec(compile(${JSON.stringify(code)}, "<obb-job>", "exec"), {"bpy": bpy, "__name__": "__obb_job__"})
    print("OBB_JOB result " + json.dumps({"ok": True}), flush=True)
except Exception as e:
    traceback.print_exc()
    print("OBB_JOB result " + json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}), flush=True)
    sys.exit(3)
`

// Export or validate a Geometry Package, take a scene snapshot or write object uids into a .blend; the full receipt or
// report goes to geopack.json next to the log, the result line carries the verdict. Execution and quality stay apart: the job SUCCEEDS when the package is written, and says
// separately whether its validation passed.
const GEOPACK_SCRIPT = (spec, dir) => `
import bpy, importlib.util, json, os, sys, traceback
spec = json.loads(${JSON.stringify(JSON.stringify(spec))})
print("OBB_JOB start geopack " + spec["op"], flush=True)
try:
    _s = importlib.util.spec_from_file_location("obb_geopack", ${JSON.stringify(GEOPACK_PY)})
    _m = importlib.util.module_from_spec(_s)
    _s.loader.exec_module(_m)
    _r = _m.run(spec)
    with open(os.path.join(${JSON.stringify(dir)}, "geopack.json"), "w") as _f:
        json.dump(_r, _f)
    if spec["op"] == "snapshot":
        _line = {"snapshot": _r["snapshot"], "snapshot_sha256": _r["snapshot_sha256"], "objects": _r["objects"],
                 "by_source": _r["identity"]["by_source"]}
    elif spec["op"] == "identify":
        _line = {"blend": _r["blend"], "saved": _r["saved"], "dry_run": _r["dry_run"], "assigned": len(_r["assigned"]),
                 "kept": _r["kept"], "backup": _r["backup"]}
    else:
        _v = _r.get("validation") if spec["op"] == "export" else {"pass": _r.get("pass"), "failed": _r.get("failed")}
        _line = {"package": spec.get("out") or spec.get("root"), "validation": _v}
    print("OBB_JOB result " + json.dumps({"ok": True, "op": spec["op"], **_line}), flush=True)
except Exception as e:
    traceback.print_exc()
    print("OBB_JOB result " + json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}), flush=True)
    sys.exit(3)
`

// A measuring job: the module's job(spec), its whole result in engine.json next to the log, a short verdict on the result line.
const ENGINE_SCRIPT = (kind, spec, dir) => `
import bpy, importlib.util, json, os, sys, traceback
spec = json.loads(${JSON.stringify(JSON.stringify(spec))})
print("OBB_JOB start ${kind}", flush=True)
try:
    _s = importlib.util.spec_from_file_location("obb_engine_${kind}", ${JSON.stringify(enginePy(kind))})
    _m = importlib.util.module_from_spec(_s)
    _s.loader.exec_module(_m)
    _r = _m.job(spec)
    with open(os.path.join(${JSON.stringify(dir)}, "engine.json"), "w") as _f:
        json.dump(_r, _f)
    _line = {k: _r.get(k) for k in ("consistent", "pass", "failed", "gates", "snapshot_sha256") if k in _r}
    print("OBB_JOB result " + json.dumps({"ok": True, "op": "${kind}", **_line}), flush=True)
except Exception as e:
    traceback.print_exc()
    print("OBB_JOB result " + json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}), flush=True)
    sys.exit(3)
`

export class JobManager {
  // scope:false runs Blender as a plain child in its own process group (tests in a PID namespace, where no user bus is
  // reachable for systemd-run); everything else about a job is the same
  constructor({ root, blender = process.env.OBB_BLENDER || path.join(os.homedir(), '.local/bin/blender'), memoryMax = '3G', scope = true } = {}) {
    this.root = path.join(root, 'jobs')
    fs.mkdirSync(this.root, { recursive: true, mode: 0o700 })
    this.blender = blender
    this.memoryMax = memoryMax
    this.scope = scope
    this.jobs = new Map()
  }

  start({ kind, blend, spec = {}, code, rev = null, memoryMax = null }) {
    const id = `job-${randomUUID().replace(/-/g, '').slice(0, 12)}`
    const dir = path.join(this.root, id)
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    spec = { ...spec }
    // the previous render is copied in now: a later render to the same path must not change what this one compares against
    if (spec.previous && fs.existsSync(spec.previous)) {
      const copy = path.join(dir, `previous${path.extname(spec.previous) || '.png'}`)
      fs.copyFileSync(spec.previous, copy)
      spec.previous = copy
    } else delete spec.previous

    const script = path.join(dir, 'job.py')
    let output = null
    if (kind === 'render') {
      output = spec.output || path.join(dir, 'render.png')
      fs.writeFileSync(script, RENDER_SCRIPT({ ...spec, output }, dir))
    } else if (kind === 'audit') {
      fs.writeFileSync(script, AUDIT_SCRIPT(spec, dir))
    } else if (kind === 'script') {
      fs.writeFileSync(script, SCRIPT_WRAPPER(code || ''))
    } else if (kind === 'export') {
      // a package is written once, next to the jobs unless the caller names a directory
      output = spec.out = path.resolve(spec.out || path.join(path.dirname(this.root), 'packages', id))
      spec.source_blend = blend
      fs.writeFileSync(script, GEOPACK_SCRIPT({ ...spec, op: 'export' }, dir))
    } else if (kind === 'validate') {
      output = spec.root = path.resolve(spec.root)
      fs.writeFileSync(script, GEOPACK_SCRIPT({ ...spec, op: 'validate' }, dir))
    } else if (kind === 'snapshot') {
      // scene_snapshot.json of the scene, nothing rendered: next to the job's log unless the caller names a file
      output = spec.out = path.resolve(spec.out || path.join(dir, 'scene_snapshot.json'))
      spec.source_blend = blend
      fs.writeFileSync(script, GEOPACK_SCRIPT({ ...spec, op: 'snapshot' }, dir))
    } else if (kind === 'identify') {
      // the one job that writes the file it opens, and only with save: true (a backup copy beside it first)
      output = blend
      fs.writeFileSync(script, GEOPACK_SCRIPT({ save: spec.save === true, op: 'identify' }, dir))
    } else if (ENGINE_KINDS.has(kind)) {
      fs.writeFileSync(script, ENGINE_SCRIPT(kind, { ...spec, op: kind }, dir))
    } else {
      throw new Error(`unknown job kind '${kind}' (render | script | audit | export | validate | snapshot | identify | diff_check | gates)`)
    }
    const log = path.join(dir, 'log.txt')
    const out = fs.openSync(log, 'a')
    const unit = `obb-${id}`
    const geopack = GEOPACK_KINDS.has(kind) || ENGINE_KINDS.has(kind)   // CPU only, behind interactive work
    // 72 frames of float passes need more than a still render; the CPU weight keeps an export behind interactive work
    const cap = memoryMax || (geopack ? '6G' : this.memoryMax)
    const blenderArgv = [this.blender, '-b', blend, '--factory-startup', '--python', script]
    const argv = !this.scope ? blenderArgv
      : ['systemd-run', '--user', '--scope', '--quiet', '--collect', '--unit', unit, '-p', `MemoryMax=${cap}`,
         '-p', 'MemorySwapMax=1G', ...(geopack ? ['-p', 'CPUWeight=20', '-p', 'IOWeight=20'] : []), '--', ...blenderArgv]
    const child = spawn(argv[0], argv.slice(1), { stdio: ['ignore', out, out], env: { ...process.env, ...(geopack ? CPU_ONLY_ENV : GPU_ENV) }, detached: true })
    child.unref()
    const job = { id, kind, blend, dir, log, output, unit: this.scope ? unit : null, pid: child.pid, state: 'RUNNING', started: Date.now(), spec, rev }
    child.on('exit', (code, signal) => {
      job.exit = { code, signal }
      job.ended = Date.now()
      const tail = this.tail(job, 4000)
      const m = tail.match(/OBB_JOB result (.*)$/m)
      job.result = m ? safeJSON(m[1]) : null
      const wrote = kind === 'render' || kind === 'snapshot' ? fs.existsSync(output) : kind === 'export' ? fs.existsSync(path.join(output, 'manifest.json')) : true
      job.state = job.cancelled ? 'CANCELLED' : code === 0 && wrote && job.result?.ok !== false ? 'SUCCEEDED' : 'FAILED'
      this.persist(job)
    })
    this.jobs.set(id, job)
    this.persist(job)
    return job
  }

  persist(job) {
    fs.writeFileSync(path.join(job.dir, 'job.json'), JSON.stringify({ ...job }, null, 1))
  }

  get(id) {
    let job = this.jobs.get(id)
    if (!job) {
      try {
        job = JSON.parse(fs.readFileSync(path.join(this.root, id, 'job.json'), 'utf8'))
        if (job.state === 'RUNNING' && !alive(job.pid)) job.state = 'UNKNOWN'  // a job from before a restart that is gone
        this.jobs.set(id, job)
      } catch {
        return null
      }
    }
    return job
  }

  tail(job, bytes = 2000) {
    try {
      const st = fs.statSync(job.log)
      const fd = fs.openSync(job.log, 'r')
      const n = Math.min(bytes, st.size)
      const buf = Buffer.alloc(n)
      fs.readSync(fd, buf, 0, n, st.size - n)
      fs.closeSync(fd)
      return buf.toString('utf8')
    } catch {
      return ''
    }
  }

  /** The receipt (export, snapshot, identify) or validation report (validate) a job left next to its log, or null. */
  geopack(job) {
    try {
      return JSON.parse(fs.readFileSync(path.join(job.dir, 'geopack.json'), 'utf8'))
    } catch {
      return null
    }
  }

  /** The result a measuring job (diff_check, gates) left next to its log (engine.json), or null. */
  engine(job) {
    try {
      return JSON.parse(fs.readFileSync(path.join(job.dir, 'engine.json'), 'utf8'))
    } catch {
      return null
    }
  }

  /** The audit a job left next to its log (audit.json), or null. */
  audit(job) {
    try {
      return JSON.parse(fs.readFileSync(path.join(job.dir, 'audit.json'), 'utf8'))
    } catch {
      return null
    }
  }

  evidence(job) {
    const tail = this.tail(job, 1200)
    const progress = [...tail.matchAll(/(Sample \d+\/\d+|Fra:\d+[^|\n]*|Rendering \d+ \/ \d+ samples|OBB_JOB [a-z]+|GEOPACK frame \d+ [a-z]+)/g)].map((m) => m[0]).slice(-1)[0]
    let cpu = null
    try {
      const stat = fs.readFileSync(`/proc/${job.pid}/stat`, 'utf8').split(') ')[1].split(' ')
      cpu = (Number(stat[11]) + Number(stat[12])) / 100
    } catch {}
    let logBytes = 0
    try {
      logBytes = fs.statSync(job.log).size
    } catch {}
    return { pid: job.pid, alive: alive(job.pid), cpu_s: cpu, log_bytes: logBytes, progress: progress || null,
             running_s: Math.round(((job.ended || Date.now()) - job.started) / 100) / 10 }
  }

  async wait(id, ms) {
    const deadline = Date.now() + ms
    let job = this.get(id)
    while (job && job.state === 'RUNNING' && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 250))
      job = this.get(id)
    }
    return job
  }

  cancel(id) {
    const job = this.get(id)
    if (!job || job.state !== 'RUNNING') return job
    job.cancelled = true
    if (job.unit) spawn('systemctl', ['--user', 'stop', `${job.unit}.scope`], { stdio: 'ignore' })
    else if (job.pid > 0) {
      try { process.kill(-job.pid, 'SIGTERM') } catch {}               // its own process group, nothing else
    }
    return job
  }
}

function alive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

function safeJSON(s) {
  try {
    return JSON.parse(s)
  } catch {
    return null
  }
}
