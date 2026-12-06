// Confidentiality applies to file-bound tool evidence, not arbitrary prose or
// commands. Already-redacted host configuration views retain their evidence.
import path from 'node:path';
import os from 'node:os';
import { stat } from 'node:fs/promises';
import { canonical } from './util.js';

export const FILE_TOOLS = new Set(['read', 'write', 'edit', 'patch', 'apply_patch', 'grep', 'config_search', 'config_env']);
const SENSITIVE = /(?:^|\/)(?:\.ssh|\.gnupg|\.aws|\.azure|\.kube|\.codex(?:-web)?)(?:\/|$)|(?:^|\/)(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$|(?:^|\/)\.docker\/config\.json$|(?:^|\/)\.?opencode\/(?:auth|mcp-auth|service)\.json$|\.env(?:$|[.\/-])|\.(?:pem|key)$/i;

export const isSensitiveFilePath = value => typeof value === 'string' && SENSITIVE.test(value.replaceAll('\\', '/'));

export async function filePrivacy(tool, input, workspace) {
  if (!FILE_TOOLS.has(tool)) return null;
  const streaming = typeof input === 'string';
  // Native interrupted history can retain ToolStateStreaming.input as partial
  // JSON. Never persist an undecodable known file-tool payload as ordinary prose.
  if (typeof input === 'string') {
    if (Buffer.byteLength(input) > 1024 * 1024) return { sensitive: true, ambiguous: true, targets: [] };
    try { input = JSON.parse(input); }
    catch { return { sensitive: true, ambiguous: true, targets: [] }; }
  }
  if (!input || typeof input !== 'object' || Array.isArray(input)) return { sensitive: true, ambiguous: true, targets: [] };
  const fields = [input?.filePath, input?.path, ...(Array.isArray(input?.paths) ? input.paths : [])]
    .filter(value => typeof value === 'string' && value.length > 0);
  let ambiguous = false;
  if (tool === 'patch' || tool === 'apply_patch') {
    const patch = input?.patchText ?? input?.patch;
    if (typeof patch === 'string') {
      // Native patch grammar has explicit file headers. Never inspect hunks,
      // execute shell syntax or infer target names from arbitrary prose.
      const targets = [...patch.matchAll(/^\*\*\* (?:Add|Update|Delete|Move to) File: (.+)\r?$/gm)].map(match => match[1].trimEnd());
      const moves = [...patch.matchAll(/^\*\*\* Move to: (.+)\r?$/gm)].map(match => match[1].trimEnd());
      fields.push(...targets, ...moves);
      if (!targets.length && !fields.length) ambiguous = true;
    }
  }
  if (streaming && !fields.length && !['grep', 'config_search'].includes(tool)) ambiguous = true;
  const targets = [];
  for (const value of [...new Set(fields)]) {
    const expanded = value === '~' ? os.homedir() : value.startsWith('~/') ? path.join(os.homedir(), value.slice(2)) : value;
    const lexical = path.resolve(workspace, expanded);
    try {
      const resolved = await canonical(lexical);
      const info = await stat(resolved).catch(error => { if (error?.code === 'ENOENT') return null; throw error; });
      targets.push({ lexical, canonical: resolved, sensitive: isSensitiveFilePath(lexical) || isSensitiveFilePath(resolved) || (info?.isFile() && info.nlink !== 1) });
    } catch {
      targets.push({ lexical, canonical: lexical, sensitive: true });
      ambiguous = true;
    }
  }
  return { sensitive: ambiguous || targets.some(target => target.sensitive), ambiguous, targets };
}

function safeConfigurationResult(tool, result) {
  const metadata = result?.metadata?.metadata ?? result?.metadata;
  return (tool === 'config_env' || (['read', 'grep', 'config_search'].includes(tool) && metadata?.configurationView === true)) &&
    metadata?.redacted === true && metadata?.rawRead === false && metadata?.writeAuthorization === false;
}

export async function redactFileEvent(event, workspace, knownPrivacy) {
  const privacy = knownPrivacy ?? await filePrivacy(event.tool, event.input, workspace);
  if (!privacy?.sensitive) return event;
  const input = {
    ...(typeof event.input?.path === 'string' ? { path: event.input.path } : {}),
    ...(typeof event.input?.filePath === 'string' ? { filePath: event.input.filePath } : {}),
    ...(event.tool === 'config_env' && ['inspect', 'update'].includes(event.input?.operation) ? { operation: event.input.operation } : {}),
    paths: [...new Set(privacy.targets.map(target => target.canonical))],
    redacted: true, reason: 'sensitive-file-payload',
  };
  const safe = safeConfigurationResult(event.tool, event.result);
  return { ...event, input,
    ...(event.result === undefined ? {} : { result: safe ? event.result : {
      content: [{ type: 'text', text: 'Sensitive file payload withheld from Trace; inspect supported configuration through config_env.' }],
      metadata: { redacted: true, reason: 'sensitive-file-payload' },
    } }),
    ...(event.error === undefined ? {} : { error: 'Sensitive file tool failed; raw diagnostics withheld from Trace.' }),
  };
}

/** Preserve the message and tool identity; replace only file-bound tool data. */
export async function redactFileMessage(row, workspace, privacyFor) {
  if (!row || typeof row !== 'object') return row;
  const visit = async part => {
    if (!part || typeof part !== 'object') return part;
    const tool = part.tool ?? (['tool', 'tool-call', 'tool-result'].includes(part.type) ? part.toolName ?? part.name : undefined);
    if (!FILE_TOOLS.has(tool)) return part;
    const state = part.state ?? part;
    const input = state.input ?? state.args ?? part.input ?? part.args;
    const privacy = privacyFor ? await privacyFor({ tool, input, id: part.callID ?? part.toolCallId ?? part.id }) : await filePrivacy(tool, input, workspace);
    if (!privacy?.sensitive) return part;
    const clean = await redactFileEvent({ tool, input, result: state, ...(state.error === undefined ? {} : { error: state.error }) }, workspace, privacy);
    const fields = Object.fromEntries(['type', 'id', 'callID', 'toolCallId', 'tool', 'toolName', 'name', 'executed', 'time'].filter(key => part[key] !== undefined).map(key => [key, part[key]]));
    if (part.state && safeConfigurationResult(tool, state)) return { ...fields, state: {
      status: state.status, input: clean.input, ...(state.time ? { time: state.time } : {}),
      ...(state.output === undefined ? {} : { output: state.output }),
      ...(state.content === undefined ? {} : { content: state.content }),
      metadata: { metadata: { redacted: true, rawRead: false, writeAuthorization: false,
        ...(['read', 'grep', 'config_search'].includes(tool) ? { configurationView: true } : {}) } },
    } };
    const metadata = { redacted: true, reason: 'sensitive-file-payload' };
    return { ...fields, ...(part.state ? { state: { status: state.status, input: clean.input,
      ...(state.time ? { time: state.time } : {}),
      ...(state.output === undefined ? {} : { output: 'Sensitive file payload withheld from Trace.' }),
      ...(state.error === undefined ? {} : { error: clean.error }), metadata } }
      : { input: clean.input, output: 'Sensitive file payload withheld from Trace.', metadata }) };
  };
  return { ...row,
    ...(Array.isArray(row.parts) ? { parts: await Promise.all(row.parts.map(visit)) } : {}),
    ...(Array.isArray(row.content) ? { content: await Promise.all(row.content.map(visit)) } : {}),
    ...(Array.isArray(row.info?.parts) ? { info: { ...row.info, parts: await Promise.all(row.info.parts.map(visit)) } } : {}),
  };
}
