// Host entry points -> the document pipeline (v3, plugin-only; no core patch).
//
// Measured in the 2.0.7 runtime (core-cache22 sources, 2026-09-26):
//   - built-in `read` on a PDF sends the WHOLE file as one base64 media part
//     (no page limit); a model without PDF input then sees
//     "ERROR: Cannot read … Inform the user" (session/model-request.ts
//     unsupportedMedia). Office/EPUB files fail as binary; notebooks come
//     back as raw JSON.
//   - a PDF attached / @-mentioned in the prompt takes the same path.
//   - `webfetch` on a PDF/Office URL fails ("Unsupported fetched file
//     content type").
// Claude Code's Read reads PDFs by page (≤20 pages/call), notebooks as cells,
// and WebFetch saves binary responses to disk for Read. Here:
//   - `read` is wrapped (tool.transform -> editor.update): PDF/Office/EPUB/
//     OFD/notebook paths (and image files for text-only models) go to
//     document_read; everything else runs the original tool unchanged.
//   - `webfetch` is wrapped: when the original refuses a binary document
//     type, the URL is downloaded (size-capped) into cas/downloads and read
//     through document_read.
//   - the `context` hook replaces PDF media parts in user messages when the
//     model cannot take PDFs, or the PDF is over the provider limits (100
//     pages / 32 MB, Claude's API limits): ≤10 pages -> the extracted text
//     inline with selected real page images for image-capable models; larger
//     -> an initial page window with continuation. Results are cached per
//     complete content hash and model capability, so every later request
//     renders the same bytes (prompt-cache stable).
//   - other document attachments (Word, Excel, PowerPoint, EPUB, ODF …):
//     core ≥ cache52 names them in a text part ("Attached file: <path>
//     (<mime>)", metadata.attachment.location) instead of dropping them; the
//     hook replaces that part with the document's text (one document_read,
//     ≤ the read cap, with the continuation call when there is more). Older
//     cores drop these attachments before any hook runs.
//   - media parts changed shape in the v2.0.22 upgrade (core 709fa67376):
//     2.0.7 {type:"media", mediaType, data}; 2.0.22 {type:"media", media:
//     Media.Asset{mediaType, source:{type:"base64"|"bytes", data}}}. Both are
//     read (mediaOf); a media part of neither shape is counted, so
//     document_status warns instead of the rewrite silently stopping.
//   - pasted PDFs arrive inline (the TUI turns the pasted path into a data:
//     URI), so the user's file path is gone. The pipeline reads a
//     content-addressed copy; the original is looked up by name in the
//     working and download directories and named only on an exact sha256
//     match, so the model can move or rename the user's file without a search.
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { CAS } from './paths.js';
import { pdfPageCount } from './convert.js';
import { mkdirp, atomicWriteFile, appendLog } from './util.js';
import { LOGS } from './paths.js';
import { AUTO_MAX_IMAGES, AUTO_MAX_IMAGE_BYTES } from './visual.js';
import { imageSize } from './render.js';

export const ROUTED_EXTS = new Set(['pdf', 'docx', 'doc', 'docm', 'pptx', 'ppt', 'pptm', 'xlsx', 'xls', 'xlsm', 'epub', 'odt', 'ods', 'odp', 'rtf', 'ofd', 'ipynb']);
const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tif', 'tiff']);
const PAGE_EXTS = new Set(['pdf', 'ipynb']);
export const CAS_DOWNLOADS = path.join(CAS, 'downloads');
export const CAS_ATTACH = path.join(CAS, 'attachments');
const DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024; // = open.js document limit
const INLINE_PDF_MAX_PAGES = 10;               // Claude Code inlines PDFs up to 10 pages
const PROVIDER_PDF_MAX_PAGES = 100;            // Anthropic API document limit
const PROVIDER_PDF_MAX_BYTES = 32 * 1024 * 1024;

const extOf = (p) => path.extname(String(p ?? '')).slice(1).toLowerCase();
const stripMachine = (out) => String(out ?? '').replace(/\n*```json\n[\s\S]*\n```\s*$/, '').trim();
const resultText = (r) => {
  const c = r?.content ?? r?.output;
  if (Array.isArray(c)) return c.filter((x) => x?.type === 'text').map((x) => x.text).join('\n');
  return String(r?.output ?? c ?? '');
};

/** Which built-in read calls go to document_read (null = keep the original). */
export function readRoute(input, supportsImage) {
  const p = input?.path;
  if (typeof p !== 'string' || !p) return null;
  const ext = extOf(p);
  if (IMAGE_EXTS.has(ext)) return supportsImage === false ? { path: p } : null;
  if (!ROUTED_EXTS.has(ext)) return null;
  const doc = { path: p };
  // offset/limit are lines for text files; for page-addressed documents
  // they select pages (PDF) / cells (notebook), like Claude Code's `pages`
  if (PAGE_EXTS.has(ext) && (input.offset != null || input.limit != null)) {
    const first = Math.max(1, Number(input.offset) || 1);
    const count = Math.max(1, Number(input.limit) || 20);
    doc.range = `${first}-${first + count - 1}`;
  }
  return doc;
}

/**
 * tool.transform callback: wrap the built-in read and webfetch.
 * @param {object} editor  promise ToolEditor
 * @param {object} deps    {documentRead(input, context), modelCaps, fetchImpl?}
 */
export function wrapHostTools(editor, deps) {
  const wrapped = [];
  if (typeof editor?.update !== 'function') return wrapped;
  if (editor.get?.('read')) {
    editor.update('read', (tool) => {
      const original = tool.execute;
      // the host validates results against read's Effect schema (file | text
      // page | list page); routed results are document_read results, so the
      // declared output becomes a plain JSON schema (core tool/runtime.ts
      // encodeOutput then only checks JSON-ness, as for every plugin tool)
      tool.output = { type: 'object', additionalProperties: true };
      tool.description = `${tool.description} PDF, Word, PowerPoint, Excel, EPUB and notebook files are read through document_read (page-addressed; for PDFs and notebooks offset/limit select pages/cells, e.g. offset 41 limit 20 = pages 41-60); use document_read directly for view/query/cursor options.`;
      tool.execute = async (input, context) => {
        let supportsImage = null;
        try { supportsImage = (await deps.modelCaps?.(context?.sessionID))?.supportsImage ?? null; } catch { /* unknown */ }
        const doc = readRoute(input, supportsImage);
        if (!doc) return plainOutput(await original(input, context));
        const res = await deps.documentRead(doc, context);
        return withNote(res, `(read → document_read { path: "${doc.path}"${doc.range ? `, range: "${doc.range}"` : ''} })`);
      };
    });
    wrapped.push('read');
  }
  if (editor.get?.('webfetch')) {
    editor.update('webfetch', (tool) => {
      const original = tool.execute;
      tool.output = { type: 'object', additionalProperties: true };
      tool.execute = async (input, context) => {
        try {
          return plainOutput(await original(input, context));
        } catch (err) {
          const mime = binaryRefusal(err);
          if (!mime || typeof input?.url !== 'string') throw err;
          const saved = await download(input.url, deps.fetchImpl ?? fetch, context?.signal ?? context?.abort);
          const res = await deps.documentRead({ path: saved.path }, context);
          return withNote(res, `(webfetch: ${mime} response saved to ${saved.path} (${saved.bytes} bytes, sha256 ${saved.sha256.slice(0, 16)}…) and read with document_read; continue with document_read / document_search on that path)`);
        }
      };
    });
    wrapped.push('webfetch');
  }
  return wrapped;
}

// The relaxed output schema accepts JSON only; read's own results are Effect
// Schema.Class instances (ReadTool.TextPage …), which the JSON check rejects
// (measured: "Tool returned a non-JSON value for its output schema"). The
// JSON round-trip keeps every field, as stored in the session anyway.
function plainOutput(res) {
  if (!res || typeof res !== 'object' || !('output' in res) || res.output == null) return res;
  return { ...res, output: JSON.parse(JSON.stringify(res.output)) };
}

function withNote(res, note) {
  if (!res || typeof res !== 'object') return res;
  const out = { ...res };
  if (typeof out.output === 'string') out.output = `${note}\n${out.output}`;
  if (typeof out.content === 'string') out.content = `${note}\n${out.content}`;
  else if (Array.isArray(out.content)) {
    const i = out.content.findIndex((c) => c?.type === 'text');
    if (i >= 0) out.content = out.content.map((c, k) => (k === i ? { ...c, text: `${note}\n${c.text}` } : c));
  }
  return out;
}

const DOC_MIMES = /^(application\/(pdf|epub\+zip|msword|rtf|vnd\.ms-(excel|powerpoint)|vnd\.openxmlformats-officedocument\.[\w.]+|vnd\.oasis\.opendocument\.[\w.]+|x-ipynb\+json))$/;
function binaryRefusal(err) {
  const texts = [];
  for (let e = err, depth = 0; e && depth < 5; e = e.error ?? e.cause, depth++) texts.push(String(e.message ?? e));
  const m = /Unsupported fetched file content type: ([\w.+/-]+)/.exec(texts.join('\n'));
  return m && DOC_MIMES.test(m[1]) ? m[1] : null;
}

const MIME_EXT = {
  'application/pdf': 'pdf', 'application/epub+zip': 'epub', 'application/msword': 'doc', 'application/rtf': 'rtf',
  'application/vnd.ms-excel': 'xls', 'application/vnd.ms-powerpoint': 'ppt', 'application/x-ipynb+json': 'ipynb',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
  'application/vnd.oasis.opendocument.text': 'odt', 'application/vnd.oasis.opendocument.spreadsheet': 'ods',
  'application/vnd.oasis.opendocument.presentation': 'odp',
};

/** Download a URL (size-capped) into the content-addressed downloads dir. */
export async function download(url, fetchImpl, signal) {
  const res = await fetchImpl(url, { redirect: 'follow', signal });
  if (!res.ok) throw new Error(`download failed: HTTP ${res.status} for ${url}`);
  const declared = Number(res.headers.get('content-length') || 0);
  if (declared > DOWNLOAD_MAX_BYTES) throw new Error(`download refused: ${declared} bytes exceeds ${DOWNLOAD_MAX_BYTES}`);
  const chunks = [];
  let n = 0;
  for await (const chunk of res.body) {
    n += chunk.length;
    if (n > DOWNLOAD_MAX_BYTES) throw new Error(`download aborted: more than ${DOWNLOAD_MAX_BYTES} bytes`);
    chunks.push(Buffer.from(chunk));
  }
  const buf = Buffer.concat(chunks);
  const mime = String(res.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
  const fromUrl = extOf(new URL(url).pathname);
  const ext = MIME_EXT[mime] ?? (ROUTED_EXTS.has(fromUrl) ? fromUrl : 'bin');
  const sha256 = crypto.createHash('sha256').update(buf).digest('hex');
  await mkdirp(CAS_DOWNLOADS);
  const file = path.join(CAS_DOWNLOADS, `${sha256.slice(0, 16)}-${safeName(url, ext)}`);
  try { await fs.access(file); } catch { await atomicWriteFile(file, buf); }
  return { path: file, bytes: buf.length, sha256, mime };
}

function safeName(url, ext) {
  const base = path.basename(new URL(url).pathname).replace(/\.[^.]*$/, '').replace(/[^\w.-]+/g, '_').slice(0, 60) || 'download';
  return `${base}.${ext}`;
}

// ---------------------------------------------------------------------------
// PDF attachments (context hook)
// ---------------------------------------------------------------------------

const attachMemo = new Map(); // key -> Promise<prepared attachment|null>
const ATTACH_MEMO = 64;

/**
 * Rewrite PDF media parts and named document attachments of a request in place.
 * @param {object} event  session context hook event {sessionID, model, messages}
 * @param {object} deps   {documentRead(input, context), modelCaps}
 */
export async function rewritePdfAttachments(event, deps) {
  const messages = event?.messages;
  if (!Array.isArray(messages)) return 0;
  let caps = { supportsPdf: null, supportsImage: null };
  try { caps = { ...caps, ...await deps.modelCaps?.ofRef?.(event.model) }; } catch { /* unknown */ }
  const imageBudget = { count: AUTO_MAX_IMAGES, bytes: AUTO_MAX_IMAGE_BYTES };
  let changed = 0;
  attachStats.requests++;
  // Spend the small visual budget on the newest attachment-bearing messages;
  // replayed PDFs earlier in the conversation must not crowd out a new PDF.
  for (let mi = messages.length - 1; mi >= 0; mi--) {
    const msg = messages[mi];
    if (!Array.isArray(msg?.content)) continue;
    for (const p of msg.content) {
      if (!unrecognizedMedia(p)) continue;
      attachStats.unrecognized_media++;
      attachStats.last_unrecognized_keys = Object.keys(p).sort().join(',');
    }
    if (!msg.content.some((p) => isPdfMedia(p) || documentAttachment(p))) continue;
    const content = [];
    for (let k = 0; k < msg.content.length; k++) {
      const part = msg.content[k];
      const att = documentAttachment(part);
      if (att) {
        const { file, origin } = await attachmentFile(att, deps);
        const text = await documentAttachmentText(file, deps, originNote(origin, att.name));
        const { data: _bytes, ...attachment } = part.metadata.attachment;
        content.push({ ...part, text, metadata: { ...part.metadata, attachment: { ...attachment, location: file } } });
        changed++;
        attachStats.documents_rewritten++;
        await attachLog(`document ${att.location ? file : `${att.name} (inline) saved as ${file}`} -> ${text.length} chars`);
        continue;
      }
      if (!isPdfMedia(part)) { content.push(part); continue; }
      const prev = content[content.length - 1];
      const location = prev?.type === 'text' ? /^Attached file: (.+)$/m.exec(prev.text)?.[1] ?? null : null;
      attachStats.pdf_parts++;
      const r = await attachmentResult(part, location, caps, deps, event);
      if (r == null) { attachStats.pdf_native++; content.push(part); continue; }
      const added = [];
      const evidence = [];
      const pending = [...r.pending];
      for (const im of r.images) {
        if (imageBudget.count < 1 || im.bytes > imageBudget.bytes) {
          pending.push({ page: im.evidence.page, reason: 'attachment_image_budget' });
          continue;
        }
        try {
          added.push(hostImagePart(part, im));
          evidence.push(im.evidence);
          imageBudget.count--;
          imageBudget.bytes -= im.bytes;
        } catch {
          pending.push({ page: im.evidence.page, reason: 'host_image_unavailable' });
        }
      }
      const imageNote = evidence.length
        ? `\nPage images sent with this attachment: ${evidence.map((im) => `p${im.page}`).join(', ')}.\n${evidence.map((im) => `- p${im.page}: image sha256 ${im.image_sha256}; bbox ${JSON.stringify(im.bbox)} (${im.coordinate_space})`).join('\n')}`
        : '\nNo page images were sent with this attachment; extracted/OCR text is auxiliary and does not establish visual inspection.';
      const more = pending.length ? `\nVisual pages not sent: ${[...new Set(pending.map((im) => im.page))].join(', ')}; request selected pages with document_read { path: ${JSON.stringify(r.file)}, view: "image", range: "<pages>" }.` : '';
      content.push({ type: 'text', text: r.text + imageNote + more, metadata: { document: {
        source_path: r.file, source_sha256: r.sourceSha256, page_count: r.pages,
        images_attached: evidence.map((im) => im.page), image_evidence: evidence,
        visual_pages_pending: pending, next: r.next,
      } } }, ...added);
      attachStats.pdf_rewritten++;
      changed++;
      await attachLog(`pdf ${location ?? part.filename ?? 'inline'} -> ${r.text.length} chars / ${added.length} images (model pdf input: ${caps.supportsPdf})`);
    }
    try { messages[mi] = { ...msg, content }; } catch { /* frozen: leave */ }
  }
  return changed;
}

// operations trace (paths and sizes only, never content): logs/attachments.log
const attachLog = (line) => appendLog(path.join(LOGS, 'attachments.log'), `${new Date().toISOString()} ${line}\n`).catch(() => {});

/** {mime, data} of a media part in either host shape; data is null when the
 *  asset has no local bytes (url/ref sources), null for non-media parts. */
export function mediaOf(p) {
  if (p?.type !== 'media') return null;
  const asset = p.media;
  if (asset && typeof asset === 'object') {
    const src = asset.source ?? {};
    const mime = asset.mediaType ?? src.mediaType;
    const data = src.type === 'base64' || src.type === 'bytes' ? src.data ?? null : null;
    return typeof mime === 'string' ? { mime: mime.toLowerCase(), data } : null;
  }
  return typeof p.mediaType === 'string' ? { mime: p.mediaType.toLowerCase(), data: p.data ?? null } : null;
}

// what the hook saw in real requests (document_status): counts only, never content
export const attachStats = { requests: 0, pdf_parts: 0, pdf_rewritten: 0, pdf_native: 0, documents_rewritten: 0, unrecognized_media: 0, originals_found: 0, last_unrecognized_keys: null };

const isPdfMedia = (p) => { const m = mediaOf(p); return m?.mime === 'application/pdf' && m.data != null; };
const unrecognizedMedia = (p) => p?.type === 'media' && mediaOf(p) == null;

const DOC_ATTACH = new Set([...ROUTED_EXTS].filter((e) => e !== 'pdf'));
/** A core "Attached file: … (<mime>)" part naming a document: {location} on
 *  disk, or {name, data} for inline attachments (bytes in metadata). */
export function documentAttachment(p) {
  if (p?.type !== 'text') return null;
  const meta = p.metadata?.attachment;
  if (!meta?.mime || !/binary content is not included/.test(p.text ?? '')) return null;
  if (typeof meta.location === 'string' && DOC_ATTACH.has(extOf(meta.location))) return { location: meta.location };
  if (typeof meta.data === 'string' && meta.data && DOC_ATTACH.has(extOf(meta.name))) return { name: String(meta.name), data: meta.data };
  return null;
}

// Where a pasted file most likely came from: download and desktop folders,
// then the working directory. Bounded walk; a candidate counts only when its
// size and sha256 equal the attachment's.
const ORIGINAL_MAX_DIRS = 400;
export function originalRoots(locationDir) {
  const home = os.homedir();
  const roots = [];
  try {
    const dirs = fsSync.readFileSync(path.join(home, '.config', 'user-dirs.dirs'), 'utf8');
    const m = /^XDG_DOWNLOAD_DIR="(.+)"$/m.exec(dirs);
    if (m) roots.push({ dir: m[1].replace(/^\$HOME/, home), depth: 2 });
  } catch { /* no XDG user dirs */ }
  for (const d of ['Downloads', '下载', 'Desktop', '桌面']) roots.push({ dir: path.join(home, d), depth: 2 });
  if (locationDir) roots.push({ dir: locationDir, depth: 1 });
  const seen = new Set();
  return roots.filter((r) => !seen.has(r.dir) && seen.add(r.dir));
}

export async function findOriginal(name, buf, roots) {
  const base = path.basename(String(name ?? ''));
  if (!base || !Array.isArray(roots) || !roots.length) return null;
  const sha = crypto.createHash('sha256').update(buf).digest('hex');
  let visited = 0;
  for (const root of roots) {
    const queue = [{ dir: root.dir, depth: 0 }];
    while (queue.length && visited < ORIGINAL_MAX_DIRS) {
      const { dir, depth } = queue.shift();
      visited++;
      const candidate = path.join(dir, base);
      try {
        const st = await fs.stat(candidate);
        if (st.isFile() && st.size === buf.length
          && crypto.createHash('sha256').update(await fs.readFile(candidate)).digest('hex') === sha) return candidate;
      } catch { /* not here */ }
      if (depth >= root.depth) continue;
      let entries = [];
      try { entries = await fs.readdir(dir, { withFileTypes: true }); } catch { continue; }
      for (const e of entries) {
        if (e.isDirectory() && !e.name.startsWith('.') && e.name !== 'node_modules') queue.push({ dir: path.join(dir, e.name), depth: depth + 1 });
      }
    }
  }
  return null;
}

// inline bytes -> the user's original file when it can be found by content,
// else a content-addressed copy the pipeline can open
async function inlineFile(name, buf, deps, fallbackName) {
  const original = await findOriginal(name, buf, deps.originalRoots).catch(() => null);
  if (original) { attachStats.originals_found++; return { file: original, origin: 'original' }; }
  const sha = crypto.createHash('sha256').update(buf).digest('hex');
  await mkdirp(CAS_ATTACH);
  const file = path.join(CAS_ATTACH, `${sha.slice(0, 16)}-${fallbackName}`);
  try { await fs.access(file); } catch { await atomicWriteFile(file, buf); }
  return { file, origin: 'copy' };
}

const originNote = (origin, name) => origin === 'original'
  ? ' (pasted attachment; this is the user\'s own file, matched by sha256)'
  : origin === 'copy'
    ? ` (pasted attachment${name ? ` "${path.basename(name)}"` : ''}; a content-addressed copy — where the user keeps the original is unknown)`
    : '';

async function attachmentFile(att, deps) {
  if (att.location) return { file: att.location, origin: null };
  return inlineFile(att.name, Buffer.from(att.data, 'base64'), deps, path.basename(att.name).replace(/[^\w.\u4e00-\u9fff-]+/g, '_'));
}

async function documentAttachmentText(location, deps, note = '') {
  let st = null;
  try { st = await fs.stat(location); } catch { /* gone: document_read reports it */ }
  // same bytes -> same text on every later request (prompt-cache stable)
  const key = `doc|${location}|${st?.size}|${st?.mtimeMs}`;
  if (!attachMemo.has(key)) {
    attachMemo.set(key, (async () => {
      const res = await deps.documentRead({ path: location, view: 'text' }, {});
      const full = resultText(res);
      const m = /```json\n([\s\S]*?)\n```\s*$/.exec(full);
      const machine = m ? (() => { try { return JSON.parse(m[1]); } catch { return null; } })() : null;
      const body = stripMachine(full);
      const more = machine?.next ? `; more follows — document_read { path: "${location}", cursor: "${machine.next}" }` : '';
      return `\n\n[Attached document: ${location}${note}${st ? ` · ${(st.size / 1048576).toFixed(1)} MB` : ''} — text extracted by document_read${more}]\n${body}`;
    })().catch((e) => `\n\n[Attached document: ${location} — could not be read (${String(e?.message ?? e).slice(0, 160)}); try document_read on the path]`));
    if (attachMemo.size > ATTACH_MEMO) attachMemo.delete(attachMemo.keys().next().value);
  }
  return attachMemo.get(key);
}

function attachmentResult(part, location, caps, deps, event) {
  const data = mediaOf(part).data;
  const buf = typeof data === 'string' ? Buffer.from(data, 'base64') : Buffer.from(data);
  const sha = crypto.createHash('sha256').update(buf).digest('hex');
  const key = `pdf|${location ?? part.filename ?? ''}|${sha}|${caps.supportsPdf}|${caps.supportsImage}|${event.model?.providerID}/${event.model?.id}`;
  if (!attachMemo.has(key)) {
    attachMemo.set(key, computeAttachment(part, location, caps, deps, event, buf, sha).catch((e) => ({
      text: `[Attached PDF${location ? `: ${location}` : ''} — could not be prepared (${String(e?.message ?? e).slice(0, 160)}); try document_read on the file path]`,
      file: location, sourceSha256: sha, pages: null, images: [], pending: [], next: null,
    })));
    if (attachMemo.size > ATTACH_MEMO) attachMemo.delete(attachMemo.keys().next().value);
  }
  return attachMemo.get(key);
}

async function computeAttachment(part, location, caps, deps, event, buf, sourceSha256) {
  let file = location;
  let origin = null;
  // A path may have changed after core captured the attachment bytes. Read
  // those captured bytes, rather than silently switching to another version.
  if (file) {
    const matches = await fs.readFile(file).then((b) => crypto.createHash('sha256').update(b).digest('hex') === sourceSha256).catch(() => false);
    if (!matches) file = null;
  }
  if (!file) {
    ({ file, origin } = await inlineFile(part.filename, buf, deps, `${(part.filename ?? 'attachment').replace(/[^\w.-]+/g, '_').replace(/\.pdf$/i, '')}.pdf`));
  }
  const where = `${file}${originNote(origin, part.filename)}`;
  const pages = await pdfPageCount(file).catch(() => null);
  const overLimit = (pages ?? Infinity) > PROVIDER_PDF_MAX_PAGES || buf.length > PROVIDER_PDF_MAX_BYTES;
  if (caps.supportsPdf === true && !overLimit) return null; // the model reads it natively
  const why = caps.supportsPdf === true ? `over the provider limit of ${PROVIDER_PDF_MAX_PAGES} pages / 32 MB` : caps.supportsPdf === false ? 'this model has no PDF input' : 'PDF input support of this model is unknown';
  const size = `${(buf.length / 1048576).toFixed(1)} MB`;
  const long = pages == null || pages > INLINE_PDF_MAX_PAGES;
  const res = await deps.documentRead({ path: file, view: 'auto', fresh: true, ...(long ? { range: `1-${Math.min(AUTO_MAX_IMAGES, pages ?? AUTO_MAX_IMAGES)}` } : {}) }, { model: event.model });
  const full = resultText(res);
  const raw = /```json\n([\s\S]*?)\n```\s*$/.exec(full);
  let machine = null;
  try { machine = raw ? JSON.parse(raw[1]) : null; } catch { /* optional */ }
  const body = stripMachine(full).replace(/^- page images attached[^\n]*\n?/gm, '');
  const bindings = res.metadata?.document?.image_evidence ?? machine?.images_attached ?? [];
  const images = [];
  if (caps.supportsImage === true && Array.isArray(res.content)) {
    for (const f of res.content.filter((p) => p?.type === 'file')) {
      const encoded = /^data:(image\/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$/.exec(f.uri ?? '');
      if (!encoded) continue;
      const bytes = Buffer.from(encoded[2], 'base64');
      const imageSha = crypto.createHash('sha256').update(bytes).digest('hex');
      const binding = bindings.find((im) => im?.source_sha256 === sourceSha256 && (im?.image_sha256 === imageSha || im?.sha256 === imageSha));
      const dims = imageSize(bytes);
      if (!binding || !Number.isInteger(binding.page) || binding.page < 1 || (pages != null && binding.page > pages) || !dims) continue;
      images.push({ data: encoded[2], mime: encoded[1], filename: f.name, bytes: bytes.length, evidence: {
        ...binding, source_path: file, source_sha256: sourceSha256, image_sha256: imageSha,
        bbox: [0, 0, dims.width, dims.height], coordinate_space: 'rendered_page_pixels',
      } });
    }
  }
  const continuation = long ? ` Initial pages only; read it by page windows: document_read { path: ${JSON.stringify(file)}, range: "<pages>" }; outline: document_inspect { path }; find: document_search { path, query }.` : '';
  return {
    text: `[Attached PDF: ${where} · ${pages ?? '?'} page(s) · ${size} — text extracted by document_read (${why}).${continuation}]\nSource sha256: ${sourceSha256}. Only sent page images establish visual coverage.\n${body}`,
    file, sourceSha256, pages, images, pending: machine?.visual_pages_pending ?? [], next: machine?.next ?? null,
  };
}

function hostImagePart(original, im) {
  const metadata = { document: im.evidence };
  if (!original.media) return { type: 'media', mediaType: im.mime, data: im.data, filename: im.filename, metadata };
  // Use the host's own Media.Asset class, keeping its lazy byte/inline methods
  // and protocol identity. Do not create a parallel media representation.
  const Asset = original.media.constructor;
  if (typeof Asset !== 'function' || Asset === Object) throw new Error('host Media.Asset constructor is unavailable');
  const media = new Asset({ source: { type: 'base64', mediaType: im.mime, data: im.data } });
  if (media.mediaType !== im.mime || media.source?.data !== im.data) throw new Error('host Media.Asset construction failed');
  return { type: 'media', media, filename: im.filename, metadata };
}
