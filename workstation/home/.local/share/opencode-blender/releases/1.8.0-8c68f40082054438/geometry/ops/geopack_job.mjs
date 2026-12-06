// Run one Geometry Package job through the plugin's own JobManager (the path model_job start kind:export takes), wait
// for it and print its record: node ops/geopack_job.mjs <state-root> <export|validate|snapshot|identify> <blend|package> '<spec json>'
// (snapshot: scene_snapshot.json of the .blend, nothing rendered; identify: '{"save": true}' writes opencode_uid
// properties into the .blend after copying it to a backup beside it, without it a dry run)
// GEOPACK_SCOPE=0 runs Blender as a plain child instead of a systemd scope (a PID namespace has no user bus).
// SIGTERM or SIGINT cancels the Blender job before this process ends: stopping the waiter stops what it waits for.
import { JobManager } from '../source/blender/lib/jobs.mjs'

const [root, kind, target, specJSON = '{}'] = process.argv.slice(2)
const jobs = new JobManager({ root, scope: process.env.GEOPACK_SCOPE !== '0' })
const spec = JSON.parse(specJSON)
const job = kind === 'validate' ? jobs.start({ kind, blend: `${target}/scene.blend`, spec: { ...spec, root: target } })
                                : jobs.start({ kind, blend: target, spec })
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => jobs.cancel(job.id))
console.log(JSON.stringify({ started: job.id, unit: job.unit, dir: job.dir, pid: job.pid }))
const done = await jobs.wait(job.id, Number(process.env.GEOPACK_WAIT_MS || 3_600_000))
console.log(JSON.stringify({ id: done.id, kind: done.kind, state: done.state, exit: done.exit, result: done.result,
                             output: done.output, seconds: ((done.ended || Date.now()) - done.started) / 1000 }))
process.exit(done.state === 'SUCCEEDED' ? 0 : 1)
