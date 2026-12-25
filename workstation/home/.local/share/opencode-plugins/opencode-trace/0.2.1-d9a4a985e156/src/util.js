import { createHash, randomUUID } from 'node:crypto';
import * as fs from 'node:fs/promises';
import path from 'node:path';

const syncTimes = { file: [], directory: [] };
const syncCounts = { file: 0, directory: 0 };
const distribution = values => {
  const sorted = [...values].sort((a, b) => a - b);
  const at = p => sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))] : null;
  return { samples: sorted.length, p50: at(.5), p95: at(.95), p99: at(.99) };
};
export const storageTiming = () => ({ file_fsync: { count: syncCounts.file, ...distribution(syncTimes.file) },
  directory_fsync: { count: syncCounts.directory, ...distribution(syncTimes.directory) },
  unit: 'ms', scope: 'util.atomic calls in this process, last 512 successful syncs per kind; excludes lock and admission-link syncs' });
async function sync(handle, kind) {
  const started = performance.now();
  await handle.sync();
  syncCounts[kind]++;
  syncTimes[kind].push(performance.now() - started);
  if (syncTimes[kind].length > 512) syncTimes[kind].shift();
}

export function stable(value) {
  const visit = v => {
    if (v === undefined) return null;
    if (v === null || typeof v !== 'object') return v;
    if (v instanceof Error) return { name: v.name, message: v.message };
    if (Array.isArray(v)) return v.map(visit);
    return Object.fromEntries(Object.keys(v).sort().filter(k => v[k] !== undefined).map(k => [k, visit(v[k])]));
  };
  return JSON.stringify(visit(value));
}
export const hash = value => createHash('sha256').update(value).digest('hex');
export const bytes = value => Buffer.byteLength(typeof value === 'string' ? value : stable(value));
export const refPattern = /^(evt|blob)_[a-f0-9]{64}$/;
export const unwrap = value => value?.data ?? value;
export const messageID = m => m?.id ?? m?.messageID ?? m?.info?.id ?? null;
export const messageRole = m => m?.role ?? m?.info?.role ?? (['user', 'assistant'].includes(m?.type) ? m.type : null);
export const textFromMessage = m => typeof m?.text === 'string' ? m.text : typeof m?.content === 'string' ? m.content :
  (m?.parts ?? m?.content ?? m?.info?.parts ?? []).filter(p => p?.type === 'text').map(p => p.text ?? '').join('');

// V2 messages carry no revision field (Session.Message has time only), so
// observed versions of one message ID are told apart by a stable content
// projection. Volatile envelope fields (time, metadata, providerState, cost,
// tokens, snapshot) never create a false revision, and identical replays keep
// the same fingerprint.
export function messageContentFingerprint(row) {
  const rawParts = [row?.parts, row?.info?.parts, row?.content].find(Array.isArray) ?? [];
  const parts = rawParts.filter(p => p && typeof p === 'object').map(p => ({
    type: p.type ?? null, id: p.id ?? null, name: p.name ?? null, text: p.text ?? null,
    tool: p.tool ?? null, callID: p.callID ?? null, state: p.state === undefined ? null : p.state,
  }));
  return hash(stable({
    role: messageRole(row), text: textFromMessage(row) ?? null,
    files: row?.files ?? null, agents: row?.agents ?? null, skills: row?.skills ?? null,
    agent: row?.agent ?? null, finish: row?.finish ?? null, parts,
  }));
}

// Resolve existing ancestors too, so two new files under a symlinked directory match.
export async function canonical(filename) {
  const absolute = path.resolve(filename);
  try { return await fs.realpath(absolute); }
  catch (error) {
    if (error.code !== 'ENOENT') throw error;
    const parent = path.dirname(absolute);
    if (parent === absolute) return absolute;
    return path.join(await canonical(parent), path.basename(absolute));
  }
}

export async function atomic(filename, data, immutable = false) {
  await fs.mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
  const temporary = `${filename}.${randomUUID()}.tmp`;
  let handle;
  try {
    handle = await fs.open(temporary, 'wx', 0o600);
    await handle.writeFile(data);
    await sync(handle, 'file');
    await handle.close(); handle = null;
    if (immutable) {
      try { await fs.link(temporary, filename); }
      catch (error) {
        if (error.code !== 'EEXIST') throw error;
        if (!Buffer.from(data).equals(await fs.readFile(filename))) throw new Error('Immutable content mismatch');
      }
    } else await fs.rename(temporary, filename);
    const dir = await fs.open(path.dirname(filename), 'r');
    try { await sync(dir, 'directory'); } finally { await dir.close(); }
  } finally {
    await handle?.close();
    await fs.unlink(temporary).catch(() => {});
  }
}

export function identity(event = {}) {
  return Object.fromEntries(['sessionID', 'messageID', 'agent', 'role', 'persona', 'parentID'].filter(k => event[k] !== undefined).map(k => [k, event[k]]));
}
export function callKey(event) {
  // Host dispatch identity survives input normalization and distinguishes parallel identical inner calls.
  // It is unrelated to the hook occurrence ID or the model's reused outer call ID.
  if(typeof event.executionID==='string' && event.executionID.length>0 && event.executionID.length<=128)
    return hash(stable(['native-execution/v1',event.sessionID??null,event.messageID??null,event.id??null,event.executionID]));
  // V2's execute dispatcher reuses its call ID for inner tool hooks. The exact
  // host tool and input distinguish those observations without inventing IDs.
  return hash(stable([event.sessionID ?? null, event.messageID ?? null, event.id ?? null, event.tool ?? null, event.input ?? null]));
}

export function locator(input = {}) {
  return Object.fromEntries(['filePath', 'path', 'paths', 'directory', 'url', 'uri', 'offset', 'limit', 'startLine', 'endLine', 'page', 'range', 'query', 'pattern']
    .filter(k => input[k] !== undefined).map(k => [k, input[k]]));
}

// Tool names and explicit schema fields only. Never parse shell or patch text.
export async function mutationPaths(tool, input, workspace) {
  if (!['edit', 'write', 'patch', 'apply_patch'].includes(tool)) return null;
  const fields = [input?.filePath, input?.path, ...(Array.isArray(input?.paths) ? input.paths : [])];
  const paths = await Promise.all(fields.filter(x => typeof x === 'string' && x.length > 0).map(x => canonical(path.resolve(workspace, x))));
  return paths.length ? [...new Set(paths)].sort() : null;
}

export const overlaps = (a, b) => a === b || a.startsWith(b + path.sep) || b.startsWith(a + path.sep);

// What Core accepts as a tool's output is a JSON value: an `undefined` field anywhere fails the whole call ("Tool
// returned a non-JSON value", 2026-11-08 live: a goal whose reference had no label broke trace_status, trace_find and
// trace_note). Every output passes through here once: undefined fields dropped, undefined array items and non-finite
// numbers become null.
export const jsonValue = (v) => {
  if (v === undefined) return undefined;
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (typeof v === 'bigint') return Number(v);
  if (Array.isArray(v)) return v.map(x => { const y = jsonValue(x); return y === undefined ? null : y; });
  if (v && typeof v === 'object' && !(v instanceof Uint8Array)) {
    const out = {};
    for (const [k, x] of Object.entries(v)) { const y = jsonValue(x); if (y !== undefined) out[k] = y; }
    return out;
  }
  return v;
};

// Recall is a projection of mutable Memory, never independent evidence. Keep
// invocation, status, identity and digest, not another copy of a stale result.
export const recallTools = ['memory_search','memory_query','conversation_search','recent_chats'];
export const isRecall = tool => typeof tool==='string' && recallTools.includes(tool.toLowerCase().replaceAll('-','_'));
export function receiptProjection(row) {
  if(!row)return row;
  if(!isRecall(row.tool)){
    if(!Array.isArray(row.evidence_refs))return row;
    return {...row,evidence_refs:row.evidence_refs.map(e=>isRecall(e?.location?.tool)
      ? {ref:e.ref,available:false,holds:'none',reason:'RECALL_RETIRED'}:e)};
  }
  const result={...row};
  if('result_summary' in row)result.result_summary=row.tool+' '+row.outcome;
  delete result.first_result_summary;
  delete result.why;
  if(row.evidence_refs)result.evidence_refs=[];
  if(row.observation)result.observation=recallStatus(row.observation);
  return result;
}

export function recallStatus({status,code,ok}) {
  return {...(typeof ok==='boolean'?{ok}:{}),...(['ok','success','failed','error','completed'].includes(status)?{status}:{}),
    ...(typeof code==='string' && /^[A-Z_]{1,48}$/.test(code)?{code}:{})};
}
export function projectDigest(digest) {
  const out={...digest};
  for(const key of ['important_mutations','important_failures','important_decisions'])
    if(Array.isArray(out[key]))out[key]=out[key].map(receiptProjection);
  return out;
}
