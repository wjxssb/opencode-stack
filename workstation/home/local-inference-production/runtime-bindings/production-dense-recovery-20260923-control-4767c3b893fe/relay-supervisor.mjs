// Keep the listener in a stable primary process. Reload starts a ready worker
// before retiring the previous one, so in-flight streams drain without a
// port outage or forced request replay.
import cluster from 'node:cluster';
import { fileURLToPath } from 'node:url';
if (!cluster.isPrimary) throw new Error('relay supervisor must be primary');
cluster.setupPrimary({ exec: fileURLToPath(new URL('./relay.mjs', import.meta.url)) });
let active, starting = false, stopping = false;
const failures = [];
function spawn() {
  if (starting || stopping) return;
  starting = true;
  const next = cluster.fork();
  const timer = setTimeout(() => next.kill(), 10_000);
  next.once('listening', address => {
    clearTimeout(timer); starting = false;
    const previous = active; active = next;
    console.log(JSON.stringify({ event: 'relay_worker_ready', pid: next.process.pid, port: address.port }));
    if (previous && !previous.isDead()) previous.disconnect();
  });
  next.once('exit', (code, signal) => {
    clearTimeout(timer);
    if (stopping) return;
    if (next !== active && next.exitedAfterDisconnect) return;
    if (next === active) active = undefined;
    starting = false;
    failures.push(Date.now());
    while (failures[0] < Date.now() - 60_000) failures.shift();
    console.error(JSON.stringify({ event: 'relay_worker_exit', code, signal }));
    if (failures.length >= 3) {
      stopping = true;
      cluster.disconnect(() => process.exit(1));
    } else setTimeout(spawn, 1000);
  });
}
process.on('SIGHUP', spawn);
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => {
  if (stopping) return;
  stopping = true; cluster.disconnect(() => process.exit(0));
});
spawn();
