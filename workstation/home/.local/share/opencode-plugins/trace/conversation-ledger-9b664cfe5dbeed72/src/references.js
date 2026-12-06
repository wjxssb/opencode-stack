// References (acceptance protocol v1.1): the targets a task is measured against, of any modality (an image, a video,
// an audio file, a long text or spec, any file). Trace keeps a durable copy of each (the evidence store, under its
// quota), names it by a `ref:<id>` handle, recites a bounded list every request, and keeps every measurement against it
// with the goal `ref:<id>`. Sources:
//   agent           trace_reference add {path | media | text}
//   user_attachment media and files the user attached to a message (the request's user messages)
//   user_text       a user prompt of REFERENCE_LIMITS.longText characters or more, verbatim (the prompt hook)
//   tool_reference  a tool result's file item marked role:"reference" (a fetched web image, an MCP block with
//                   _meta["ai.opencode/role"]=="reference")
// The same bytes are one reference whatever the source (keyed by sha256).
import { hash, stable } from './util.js';

const WIDE=/[\u1100-\u115F\u2E80-\uA4CF\uAC00-\uD7A3\uF900-\uFAFF\uFE30-\uFE4F\uFF00-\uFF60\uFFE0-\uFFE6]/u;
/** Characters, with each East Asian wide character counted twice (what it carries next to a Latin letter). */
export const weightedLength=text=>{let n=0;for(const ch of text)n+=WIDE.test(ch)?2:1;return n;};
export const REFERENCE_LIMITS = Object.freeze({ references: 32, textBytes: 1024 * 1024, longText: 1500, titleChars: 80,
  reciteBytes: 600, recite: 6, scanned: 256, pageBytes: 8192 });
export const REFERENCE_KINDS = Object.freeze(['image', 'video', 'audio', 'text', 'file']);
export const REFERENCE_SOURCES = Object.freeze(['agent', 'user_attachment', 'user_text', 'tool_reference']);
const one = (value, max) => String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, max);
const elide = (value, max) => { const text = one(value, Infinity), head = Math.floor(max / 3);
  return text.length <= max ? text : `${text.slice(0, head)}…${text.slice(head + 1 - max)}`; };
const TEXT_MIMES = /^(?:text\/|application\/(?:json|xml|x-yaml|yaml|toml|javascript|x-sh)\b)/;

export function kindOf(mime) {
  const type = String(mime ?? '').split(';')[0].trim().toLowerCase();
  if (type.startsWith('image/')) return 'image';
  if (type.startsWith('video/')) return 'video';
  if (type.startsWith('audio/')) return 'audio';
  if (TEXT_MIMES.test(type)) return 'text';
  return 'file';
}
export const referenceId = sha256 => sha256.slice(0, 12);
export const isReferenceHandle = value => typeof value === 'string' && /^ref:[a-f0-9]{12,64}$/.test(value);

/** A long text's short descriptor: its first heading (or first non-empty line) and its length. */
export function textDescriptor(text) {
  const lines = String(text).split(/\r?\n/).map(x => x.trim()).filter(Boolean);
  const heading = lines.find(x => /^#{1,6}\s+\S/.test(x))?.replace(/^#{1,6}\s+/, '') ?? lines[0] ?? '';
  return `${elide(heading, 80)} (verbatim ${[...String(text)].length} chars)`;
}

/** The bounded list recited every request: references of open goals first, then the newest. */
export function reciteReferences(refs, { openKeys = new Set(), limitBytes = REFERENCE_LIMITS.reciteBytes, limit = REFERENCE_LIMITS.recite } = {}) {
  const live = refs.filter(r => !r.removed_at);
  if (!live.length) return null;
  const ordered = [...live].sort((a, b) => Number(openKeys.has(b.handle)) - Number(openKeys.has(a.handle)) || (b.seq ?? 0) - (a.seq ?? 0));
  const cut = t => { const x = one(t, Infinity); return x.length <= 40 ? x : `${x.slice(0, 39)}…`; };
  const part = r => `${r.handle} ${r.kind} "${cut(r.title)}"${r.kind === 'text' && Number.isInteger(r.chars) ? ` verbatim ${r.chars} chars` : ''}`
    + `${r.available === false ? ' (no copy)' : ''}${openKeys.has(r.handle) ? ' [goal open]' : ''}`;
  let shown = Math.min(limit, ordered.length);
  const build = () => [...ordered.slice(0, shown).map(part), ...(ordered.length > shown ? [`+${ordered.length - shown} (trace_reference list)`] : [])].join(' · ');
  let line = build();
  while (Buffer.byteLength(line) > limitBytes && shown > 1) { shown--; line = build(); }
  return Buffer.byteLength(line) > limitBytes ? `${line.slice(0, limitBytes - 30)}… (trace_reference list)` : line;
}

export function referenceView(r) {
  return Object.fromEntries(Object.entries({ ref: r.handle, kind: r.kind, title: r.title, descriptor: r.descriptor, mime: r.mime,
    size: r.size, chars: r.chars, sha256: r.sha256, evidence: r.evidence_ref ? `evidence:${r.evidence_ref.slice(9, 21)}` : undefined,
    media: r.media, available: r.available === false ? false : undefined, reason: r.reason, holds: r.holds, source: r.source,
    origin: r.origin, sources: r.sources > 1 ? r.sources : undefined, goal: r.goal_key, redactions: r.redactions,
    created_at: r.created_at, removed_at: r.removed_at }).filter(([, v]) => v !== undefined && v !== null));
}

const role = m => m?.role ?? m?.info?.role;
const partsOf = m => Array.isArray(m?.content) ? m.content : Array.isArray(m?.parts) ? m.parts : [];
// Core's own user-role messages: a compaction checkpoint (it carries recent images that were not the user's), a
// location switch and a shell run the user started. Their content is not a user attachment.
const CORE_USER = /^(?:<conversation-checkpoint>|The working directory has been changed to |The following shell command was executed by the user:)/;

function bytesOf(source) {
  if (!source || typeof source !== 'object') return null;
  if (source.type === 'base64' && typeof source.data === 'string') return Buffer.from(source.data, 'base64');
  if (source.type === 'bytes' && source.data) {
    const data = source.data;
    if (data instanceof Uint8Array || Array.isArray(data)) return Buffer.from(data);
    if (typeof data === 'object') { const values = Object.values(data); if (values.every(Number.isInteger)) return Buffer.from(values); }
  }
  return null;
}

/** A stable identity for a user message: its id, or a fingerprint of what it holds. */
export const messageKey = m => typeof m?.id === 'string' && m.id ? m.id : typeof m?.info?.id === 'string' ? m.info.id
  : `fp:${hash(stable(partsOf(m).map(p => [p?.type, p?.text?.length ?? null, p?.filename ?? null, p?.media?.source?.data?.length ?? null])))}`;

/**
 * What the user attached, per user message not yet scanned. Core lowers an attachment to a media part (images,
 * audio, video, PDF; Media.base64 source), a text part with metadata.attachment holding a text file's content, or a
 * text part naming a binary file by location (or carrying its inline bytes in metadata.attachment.data).
 */
export function userAttachments(messages, scanned = new Set()) {
  const out = [];
  for (const m of Array.isArray(messages) ? messages : []) {
    if (role(m) !== 'user') continue;
    const key = messageKey(m);
    if (scanned.has(key)) continue;
    const parts = partsOf(m);
    const first = parts.find(p => p?.type === 'text' && typeof p.text === 'string');
    if (first && CORE_USER.test(first.text.trimStart()) && !first.metadata?.attachment) { out.push({ message_id: key, items: [], core: true }); continue; }
    const items = [];
    parts.forEach((p, index) => {
      if (p?.type === 'media' && p.media) {
        const source = p.media.source ?? p.media, mime = p.media.mediaType ?? source?.mediaType ?? 'application/octet-stream';
        const data = bytesOf(source);
        items.push(data ? { data, mime, title: p.filename ?? `user ${kindOf(mime)} ${index + 1}` }
          : { unavailable: source?.type === 'url' ? 'URL_SOURCE_NOT_COPIED' : 'NO_INLINE_BYTES', mime, title: p.filename ?? `user ${kindOf(mime)}` });
        return;
      }
      const attachment = p?.type === 'text' ? p.metadata?.attachment : undefined;
      if (!attachment || typeof attachment !== 'object') return;
      const name = attachment.name ?? (typeof attachment.source?.uri === 'string' ? attachment.source.uri : 'attachment');
      if (/^\s*Attached directory:/.test(p.text ?? '')) return;
      if (attachment.mime === undefined) { items.push({ text: String(p.text ?? '').replace(/^\s+/, ''), mime: 'text/plain', title: name }); return; }
      if (typeof attachment.data === 'string' && attachment.data) items.push({ data: Buffer.from(attachment.data, 'base64'), mime: attachment.mime, title: name });
      else if (typeof attachment.location === 'string') items.push({ path: attachment.location, mime: attachment.mime, title: name });
    });
    out.push({ message_id: key, items });
  }
  return out;
}

/** A tool result's file items marked as references (Tool.FileContent role "reference"). */
export function toolReferenceItems(content, tool) {
  const out = [];
  (Array.isArray(content) ? content : []).forEach((p, index) => {
    if (p?.type !== 'file' || p.role !== 'reference' || typeof p.uri !== 'string') return;
    const title = p.name ?? `${tool} reference ${index + 1}`, data = /^data:([^;,]+)(?:;[^,]*)?;base64,(.*)$/s.exec(p.uri);
    if (data) out.push({ data: Buffer.from(data[2], 'base64'), mime: p.mime ?? data[1], title });
    else if (p.uri.startsWith('file://')) { let file = null; try { file = decodeURI(p.uri.slice(7)); } catch {} if (file) out.push({ path: file, mime: p.mime, title }); }
  });
  return out;
}

export const referenceTitle = title => one(title, REFERENCE_LIMITS.titleChars) || 'reference';
