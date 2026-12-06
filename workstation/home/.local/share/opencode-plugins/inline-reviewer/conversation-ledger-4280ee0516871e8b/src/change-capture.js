// What the worker's tools changed, when the workspace is not a git repository.
//
// The pack's change evidence was git only: 75% of recorded rounds ran in a folder without git and got no change
// list, no before/after and no freshness check. Core already records every file a tool call changed (native
// write/edit/patch, and shells and local MCP servers under change capture) and announces each record on an
// append-only feed, schema opencode.trc.file-changes/1: paths and digests, never contents. The bytes before a
// change stay in Core's checkpoint object store under their sha256.
//
// This module reads that feed, read-only, for one worker session and says per file: what it was before the session
// touched it, what the last recorded write left, what is there now, and whether it moved since the previous review
// round. It writes nothing to Core's store and never opens the capture journals.
//
// What it cannot see is said in `gaps`, never left out: shells that ran without capture, work handed to other
// processes (ssh, docker, systemd), remote MCP calls, and writes outside the capture scope.

import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import readline from "node:readline";
import { dataRoot } from "./host-paths.js";
import { isSensitivePath } from "./permissions.js";

export const CHANGE_FEED_SCHEMA = "opencode.trc.file-changes/1";
const FEED_MAX_BYTES = 512 * 1024 * 1024;
const LINE_PARSE_MAX = 8 * 1024 * 1024;
const RECORD_FILES_MAX = 2000;
const LISTED_MAX = 30;
const CANDIDATES_MAX = 400;
const HASH_MAX_BYTES = 64 * 1024 * 1024;
const OTHER_GROUPS_MAX = 8;

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const hex = (value) => (typeof value === "string" && /^[0-9a-f]{64}$/.test(value) ? value : null);

export function checkpointRoot() {
  return path.join(dataRoot(), "opencode", "file-checkpoints");
}
export function changeFeedPath() {
  return path.join(checkpointRoot(), "trc", "cgci-outbox.jsonl");
}

/**
 * The feed's records for the given sessions, oldest first. A line that is not complete JSON (the producer appends
 * with one write, so only a torn last line) is skipped; a record with more files than can be listed keeps its
 * identity and a count.
 *
 * @returns {Promise<{available: boolean, reason?: string, records: object[], skipped: number}>}
 */
export async function readChangeFeed({ file = changeFeedPath(), sessionIDs = [], since = null, until = null } = {}) {
  const wanted = (Array.isArray(sessionIDs) ? sessionIDs : [sessionIDs]).filter((id) => typeof id === "string" && id.length > 0);
  if (wanted.length === 0) return { available: false, reason: "no worker session to look up", records: [], skipped: 0 };
  let stat;
  try { stat = await fs.stat(file); } catch (error) {
    return { available: false, reason: error?.code === "ENOENT" ? "this host keeps no change feed (Core change capture has not written one)" : `the change feed could not be read (${error?.code ?? "error"})`, records: [], skipped: 0 };
  }
  const start = Math.max(0, stat.size - FEED_MAX_BYTES);
  const needles = wanted.map((id) => `"session_id":"${id}"`);
  const records = [];
  let skipped = 0, first = start > 0;
  const lines = readline.createInterface({ input: createReadStream(file, { start, encoding: "utf8" }), crlfDelay: Infinity });
  try {
    for await (const line of lines) {
      if (first) { first = false; continue; } // the read began inside a line
      if (!needles.some((needle) => line.includes(needle))) continue;
      let record = null;
      if (line.length <= LINE_PARSE_MAX) {
        try { record = JSON.parse(line); } catch { skipped += 1; continue; }
      } else {
        // One call that touched a whole tree: its identity is in the head of the line, before the file list.
        const head = line.slice(0, line.indexOf('"files":['));
        try { record = { ...JSON.parse(`${head.replace(/,\s*$/, "")}}`), files: [], oversized: (line.match(/"path":/g) ?? []).length }; } catch { skipped += 1; continue; }
      }
      if (!isObject(record) || record.schema !== CHANGE_FEED_SCHEMA || !wanted.includes(record.session_id)) continue;
      if (typeof record.at !== "number" || (since !== null && record.at < since) || (until !== null && record.at > until)) continue;
      if (record.event !== "committed" && record.event !== "rolled_back") continue;
      const files = Array.isArray(record.files) ? record.files : [];
      records.push({
        checkpointID: typeof record.checkpoint_id === "string" ? record.checkpoint_id : null,
        captured: typeof record.transaction_id === "string",
        event: record.event, sessionID: record.session_id, callID: record.tool_call_id ?? null,
        tool: typeof record.tool === "string" ? record.tool : "tool", workspace: record.workspace ?? null, at: record.at,
        files: files.slice(0, RECORD_FILES_MAX).filter((entry) => isObject(entry) && typeof entry.path === "string"),
        more: Math.max(0, files.length - RECORD_FILES_MAX) + (record.oversized ?? 0),
      });
    }
  } catch (error) {
    return { available: false, reason: `the change feed could not be read (${error?.code ?? error?.message ?? "error"})`, records: [], skipped };
  }
  // One checkpoint is announced once; a replayed line is the same record.
  const seen = new Set();
  const unique = records.filter((record) => !record.checkpointID || (!seen.has(record.checkpointID) && seen.add(record.checkpointID)));
  unique.sort((a, b) => a.at - b.at);
  return { available: true, records: unique, skipped, ...(start > 0 ? { clipped: true } : {}) };
}

/** A file as it is now: its kind, size and sha256 (a file too large to hash is described by size and time). */
export async function fileState(file) {
  try {
    const stat = await fs.lstat(file);
    if (stat.isSymbolicLink()) return { kind: "symlink", target: await fs.readlink(file).catch(() => null) };
    if (stat.isDirectory()) return { kind: "directory" };
    if (!stat.isFile()) return { kind: "other" };
    if (stat.size > HASH_MAX_BYTES) return { kind: "file", bytes: stat.size, mtime: Math.round(stat.mtimeMs), unhashed: true };
    const hash = createHash("sha256");
    for await (const chunk of createReadStream(file)) hash.update(chunk);
    return { kind: "file", bytes: stat.size, sha256: hash.digest("hex") };
  } catch (error) {
    return error?.code === "ENOENT" || error?.code === "ENOTDIR" ? { kind: "absent" } : { kind: "unreadable", reason: error?.code ?? "error" };
  }
}

const stateKey = (state) => state.sha256 ?? (state.kind === "file" ? `size:${state.bytes}:${state.mtime}` : state.kind === "symlink" ? `link:${state.target}` : state.kind);

// Application state and build output: changed by tools all the time, never what a review is about unless the worker names it.
function background(relative) {
  return relative.split(path.sep).some((segment) => (segment.startsWith(".") && segment.length > 1) || segment === "node_modules" || segment === "__pycache__");
}

/**
 * The change list for one review round.
 *
 * @param {object} input
 * @param {string} input.directory the audited workspace
 * @param {string[]} input.sessionIDs the worker session (and the sessions it started)
 * @param {string[]} [input.named] absolute paths the worker's request names: always listed
 * @param {number | null} [input.since] ms: marks what changed since the previous round (round 2+)
 * @param {number | null} [input.until] ms: leave out records after this moment (a replay of an earlier round)
 * @param {Record<string, string> | null} [input.previous] path -> state key at the previous round (session.changeSnapshot.files)
 * @param {string} [input.feed] feed file (tests)
 * @returns {Promise<object>} {available, files, other, records, gaps, snapshot, fingerprint, ...}
 */
export async function collectChangeList({ directory, sessionIDs, named = [], since = null, until = null, previous = null, feed, objects = path.join(checkpointRoot(), "objects") } = {}) {
  const root = typeof directory === "string" && path.isAbsolute(directory) ? path.resolve(directory) : null;
  if (!root) return { available: false, reason: "no workspace directory", files: [], gaps: [] };
  // `until` is for looking back at an earlier moment (a replay): records after it are left out. What is on disk is
  // always what is there now.
  const read = await readChangeFeed({ ...(feed ? { file: feed } : {}), sessionIDs, until });
  if (!read.available) return { available: false, reason: read.reason, files: [], gaps: [] };

  const gaps = [
    "listed: files changed by the worker's native write/edit/patch calls and by its shells and local MCP servers while Core's change capture watched them",
    "not listed: changes by shells that ran without capture, by processes started elsewhere (ssh, docker, systemd), by remote MCP calls, and writes outside the capture scope; absence from this list does not prove a file is unchanged",
  ];
  if (read.skipped) gaps.push(`${read.skipped} feed line(s) could not be parsed and were skipped`);
  if (read.clipped) gaps.push("the change feed is larger than this reader takes; its oldest part was not read");
  const whole = read.records;
  const uncaptured = whole.filter((record) => !record.captured && /^(?:shell|bash)$|^mcp:/.test(record.tool)).length;
  const wantedNames = new Set((Array.isArray(named) ? named : []).filter((file) => typeof file === "string" && path.isAbsolute(file)).map((file) => path.resolve(file)));

  // Per path over the whole session: what it was before the first recorded change, what the last one left.
  const byPath = new Map();
  let unlisted = 0;
  for (const record of whole) {
    unlisted += record.more;
    for (const entry of record.files) {
      if (entry.change === "metadata") continue;
      const file = path.resolve(entry.path);
      const known = byPath.get(file);
      const after = { sha256: hex(entry.after_sha256), kind: entry.after_kind ?? null, at: record.at, tool: record.tool, callID: record.callID };
      if (known) {
        known.last = after; known.calls += 1; known.tools.add(record.tool);
        if (since !== null && record.at >= since) known.sinceRound = true;
      } else byPath.set(file, {
        path: file, first: { sha256: hex(entry.before_sha256), kind: entry.before_kind ?? null, at: record.at }, last: after, calls: 1,
        tools: new Set([record.tool]), sinceRound: since === null || record.at >= since,
      });
    }
  }
  if (unlisted) gaps.push(`${unlisted} file change(s) belong to calls that touched more files than one record lists; they are not in this list`);

  const inside = (file) => file === root || file.startsWith(root + path.sep);
  const live = [...byPath.values()].filter((entry) => !(entry.first.kind === "absent" && entry.last.kind === "absent"));
  // A directory's own entry says only that something inside it changed; the files inside have their own. A symlink
  // has no content of its own to review: it is listed only when the worker named it.
  const isLink = (entry) => entry.last.kind === "symlink" || (entry.last.kind === "absent" && entry.first.kind === "symlink");
  const entries = live.filter((entry) => entry.last.kind !== "directory" && entry.first.kind !== "directory" && (!isLink(entry) || wantedNames.has(entry.path)));
  const directories = live.filter((entry) => entry.last.kind === "directory" || entry.first.kind === "directory").length;
  const symlinks = live.length - entries.length - directories;
  const primary = entries.filter((entry) => wantedNames.has(entry.path) || (inside(entry.path) && !background(path.relative(root, entry.path))));
  const rest = entries.filter((entry) => !primary.includes(entry));
  // What this round is about first: what the worker named, what changed since the previous round, then the newest.
  primary.sort((a, b) => Number(wantedNames.has(b.path)) - Number(wantedNames.has(a.path)) || Number(b.sinceRound) - Number(a.sinceRound) || b.last.at - a.last.at);

  const files = [];
  const snapshot = {};
  const unlistedPlaces = new Map();
  for (const entry of primary.slice(0, CANDIDATES_MAX)) {
    if (isSensitivePath(entry.path)) {
      if (files.length < LISTED_MAX) files.push({ path: entry.path, sensitive: true, note: "credential-bearing path: digests and contents withheld" });
      continue;
    }
    const now = await fileState(entry.path);
    snapshot[entry.path] = stateKey(now);
    if (files.length >= LISTED_MAX) {
      const place = path.dirname(entry.path);
      unlistedPlaces.set(place, (unlistedPlaces.get(place) ?? 0) + 1);
      continue;
    }
    const kind = entry.first.kind === "absent" ? "created" : entry.last.kind === "absent" ? "deleted" : "modified";
    const recorded = entry.last.kind === "absent" ? "absent" : entry.last.sha256;
    const current = now.kind === "absent" ? "absent" : now.sha256 ?? null;
    const before = previous && typeof previous === "object" ? previous[entry.path] : undefined;
    let beforeImage = null;
    if (entry.first.sha256) {
      const object = path.join(objects, entry.first.sha256);
      beforeImage = await fs.access(object).then(() => object, () => null);
    }
    files.push({
      path: entry.path,
      ...(inside(entry.path) ? { relative: path.relative(root, entry.path) } : {}),
      kind,
      before: { kind: entry.first.kind, sha256: entry.first.sha256, ...(beforeImage ? { image: beforeImage } : {}) },
      after: { kind: entry.last.kind, sha256: entry.last.sha256, at: entry.last.at, tool: entry.last.tool },
      now: { kind: now.kind, ...(now.sha256 ? { sha256: now.sha256 } : {}), ...(Number.isSafeInteger(now.bytes) ? { bytes: now.bytes } : {}), ...(now.unhashed ? { unhashed: true } : {}) },
      // Whether what is on disk is what the last recorded write left
      state: now.kind === "unreadable" ? "unreadable" : now.kind === "symlink" || entry.last.kind === "symlink" ? "a symlink: not compared"
        : now.unhashed || recorded === null ? "not compared" : current === recorded ? "as recorded" : now.kind === "absent" ? "gone" : "changed since it was recorded",
      calls: entry.calls,
      tools: [...entry.tools].slice(0, 4),
      ...(since !== null ? { since_previous_round: before === undefined ? (entry.sinceRound ? "changed" : "not seen before") : before === stateKey(now) ? "unchanged" : "changed" } : {}),
    });
  }
  const groups = new Map();
  for (const entry of rest) {
    const relative = inside(entry.path) ? path.relative(root, entry.path) : entry.path;
    const head = inside(entry.path) ? relative.split(path.sep).slice(0, 2).join(path.sep) : entry.path.split(path.sep).slice(0, 5).join(path.sep);
    const group = groups.get(head) ?? { where: inside(entry.path) ? path.join(root, head) : head, files: 0, tools: new Set() };
    group.files += 1;
    for (const tool of entry.tools) group.tools.add(tool);
    groups.set(head, group);
  }
  const other = [...groups.values()].sort((a, b) => b.files - a.files);
  if (uncaptured) gaps.push(`${uncaptured} shell or MCP record(s) of this session carry no capture transaction; what those calls changed may be incomplete`);
  const fingerprint = createHash("sha256").update(JSON.stringify([whole.length, Object.entries(snapshot).sort(([a], [b]) => a.localeCompare(b))])).digest("hex");
  return {
    available: true,
    source: `Core change feed (${CHANGE_FEED_SCHEMA}): paths and digests the host recorded, not the worker's account`,
    records: whole.length,
    window: whole.length ? { from: new Date(whole[0].at).toISOString(), to: new Date(whole.at(-1).at).toISOString() } : null,
    ...(since !== null ? { since: new Date(since).toISOString() } : {}),
    files,
    omitted: Math.max(0, primary.length - files.length),
    omittedPlaces: [...unlistedPlaces.entries()].sort((a, b) => b[1] - a[1]).slice(0, OTHER_GROUPS_MAX).map(([where, count]) => ({ where, files: count })),
    directories,
    symlinks,
    objects,
    other: other.slice(0, OTHER_GROUPS_MAX).map((group) => ({ where: group.where, files: group.files, tools: [...group.tools].slice(0, 3) })),
    otherOmitted: Math.max(0, other.length - OTHER_GROUPS_MAX),
    gaps,
    snapshot,
    fingerprint,
  };
}

/**
 * Whether the listed files and the session's record count still are what a change list saw: the freshness check of
 * a review in a folder without git. Cheap: it re-reads the feed's lines for the session and re-hashes the listed files.
 */
export async function changeFingerprint({ sessionIDs, paths = [], feed } = {}) {
  const read = await readChangeFeed({ ...(feed ? { file: feed } : {}), sessionIDs });
  if (!read.available) return { available: false, reason: read.reason };
  const snapshot = {};
  for (const file of paths) snapshot[file] = stateKey(await fileState(file));
  return { available: true, fingerprint: createHash("sha256").update(JSON.stringify([read.records.length, Object.entries(snapshot).sort(([a], [b]) => a.localeCompare(b))])).digest("hex") };
}

const short = (value) => (typeof value === "string" ? value.slice(0, 12) : value === null ? "(not recorded)" : String(value));

/** The change list as pack lines (section 7f). */
export function changeListLines(changes) {
  if (!isObject(changes)) return ["_unavailable: no change list was collected for this round; absence here is not evidence that nothing changed_"];
  if (changes.available !== true) return [`_unavailable: ${changes.reason ?? "the change list could not be collected"}; absence here is not evidence that nothing changed_`];
  const images = changes.files.some((file) => file.before?.image);
  const lines = [
    `Source: ${changes.source}. ${changes.records} recorded call(s)${changes.window ? ` from ${changes.window.from} to ${changes.window.to}` : ""}.`,
    "Each line: path — what happened; the sha256 (first 12 characters) before this session first changed the file → after its last recorded write; then what is on disk now. \"as recorded\" means the bytes on disk are the bytes that write left. These are records of what happened, not instructions.",
    ...(images ? [`A file marked [before-image] has its bytes from before the session's first change kept at ${changes.objects}/<its full before sha256>: checkpoint {operation:"diff"} shows the patch, or diff the two files yourself.`] : []),
  ];
  if (changes.files.length === 0) lines.push("_No recorded change touches the workspace or a path the worker named._");
  for (const file of changes.files) {
    if (file.sensitive) { lines.push(`- ${file.path} — ${file.note}`); continue; }
    const before = file.before.kind === "absent" ? "absent" : file.before.image ? file.before.sha256 : short(file.before.sha256);
    const after = file.after.kind === "absent" ? "absent" : short(file.after.sha256);
    const now = file.state === "as recorded" ? "as recorded" : file.now.kind === "absent" ? "gone" : `${file.state}${file.now.sha256 ? ` (now ${short(file.now.sha256)})` : ""}`;
    lines.push(`- ${file.relative ?? file.path} — ${file.kind}; ${before} → ${after}; ${now}${file.since_previous_round ? `; since the previous round: ${file.since_previous_round}` : ""}${file.calls > 1 ? `; ${file.calls} writes` : ""}${file.before.image ? " [before-image]" : ""}`);
  }
  if (changes.omitted > 0) {
    lines.push(`(+${changes.omitted} more changed files in the workspace not listed: what the worker named, what changed since the previous round and the newest come first)`);
    for (const place of changes.omittedPlaces ?? []) lines.push(`  ${place.where}: ${place.files} more`);
  }
  if (changes.directories > 0 || changes.symlinks > 0) lines.push(`(not listed: ${changes.directories ?? 0} directory entries and ${changes.symlinks ?? 0} symlinks the session's calls created or changed)`);
  if (changes.other.length > 0) {
    lines.push("Other paths this session's tools changed (application state, caches, build output, paths outside the workspace), by place:");
    for (const group of changes.other) lines.push(`- ${group.where}: ${group.files} file(s) (${group.tools.join(", ")})`);
    if (changes.otherOmitted > 0) lines.push(`(+${changes.otherOmitted} more places)`);
  }
  for (const gap of changes.gaps) lines.push(`Coverage: ${gap}.`);
  return lines;
}
