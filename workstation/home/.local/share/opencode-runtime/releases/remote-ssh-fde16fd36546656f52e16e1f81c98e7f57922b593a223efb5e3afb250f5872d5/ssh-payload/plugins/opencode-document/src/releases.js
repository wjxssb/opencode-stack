// Which installed release each running OpenCode process loaded.
//
// A process resolves `current` once, at plugin load, and later finds helper
// scripts relative to that real release directory (semantic.js, quality.js,
// office.js, ooxml.js, create.js, author.js). Deleting a release a live
// process loaded breaks those tools in that process until it restarts
// (2026-10-02: promote 0.4.5 removed 0.4.4 under the running service).
//
// So each process leaves a marker  <share>/loaded/<pid>.json
//   {pid, starttime, release}
// and a release other than `current` is removed only when no live process
// marker names it. promote.sh applies the same rule; the plugin applies it
// again at load, so the retired release goes away once its last user restarts.
// A marker counts only while /proc/<pid>/stat still shows the same start time
// (pid reuse).
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));

/** {share, release} when this module runs from <share>/releases/<tag>/plugin/src, else null. */
export function installedLayout(here = HERE) {
  const release = path.resolve(here, '..', '..');
  const releases = path.dirname(release);
  if (path.basename(releases) !== 'releases') return null;
  return { share: path.dirname(releases), release };
}

/** Field 22 of /proc/<pid>/stat (start time in clock ticks), null when the process is gone. */
export async function procStart(pid) {
  try {
    const stat = await fs.readFile(`/proc/${pid}/stat`, 'utf8');
    // comm (field 2) may contain spaces and parentheses: split after the last ')'
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
    return fields[19] ?? null; // fields[0] is field 3
  } catch { return null; }
}

/** Release directories named by markers of live processes; dead markers are deleted. */
export async function liveReleases(share) {
  const dir = path.join(share, 'loaded');
  const live = new Set();
  let names = [];
  try { names = await fs.readdir(dir); } catch { return live; }
  for (const name of names) {
    if (!name.endsWith('.json')) continue;
    const file = path.join(dir, name);
    let m = null;
    try { m = JSON.parse(await fs.readFile(file, 'utf8')); } catch { /* torn or foreign */ }
    if (m?.pid && m.starttime && (await procStart(m.pid)) === String(m.starttime) && m.release) live.add(path.resolve(m.release));
    else await fs.rm(file, { force: true });
  }
  return live;
}

/** Leave this process's marker. */
export async function recordLoaded(layout, pid = process.pid) {
  const starttime = await procStart(pid);
  if (!layout || !starttime) return null;
  const dir = path.join(layout.share, 'loaded');
  await fs.mkdir(dir, { recursive: true });
  const marker = { pid, starttime, release: layout.release, loaded_at: new Date().toISOString() };
  const tmp = path.join(dir, `.${pid}.json.tmp`);
  await fs.writeFile(tmp, JSON.stringify(marker) + '\n');
  await fs.rename(tmp, path.join(dir, `${pid}.json`));
  return marker;
}

/** Remove releases that are neither `current` nor loaded by a live process (and their promotion records). */
export async function sweepRetired(share) {
  let current = null;
  try { current = await fs.realpath(path.join(share, 'current')); } catch { return []; } // no current: never sweep
  const live = await liveReleases(share);
  const removed = [];
  let tags = [];
  try { tags = await fs.readdir(path.join(share, 'releases')); } catch { return removed; }
  for (const tag of tags) {
    const dir = path.join(share, 'releases', tag);
    let real = dir;
    try { real = await fs.realpath(dir); } catch { continue; }
    if (real === current || live.has(real) || live.has(path.resolve(dir))) continue;
    await fs.rm(dir, { recursive: true, force: true });
    await fs.rm(path.join(share, 'promotions', `${tag}.json`), { force: true });
    removed.push(tag);
  }
  return removed;
}
