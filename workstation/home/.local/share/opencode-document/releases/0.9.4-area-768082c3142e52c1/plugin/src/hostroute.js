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
//   - `read` is wrapped (tool.transform -> editor.update): Office/EPUB/OFD/
//     notebook paths (and image files for text-only models) go to
//     document_read; everything else runs the original tool unchanged.
//     PDFs (0.7.2): a Core whose read renders PDF pages itself (its input
//     declares `render`, Core 5.55.10) keeps every PDF read; on an older Core
//     a model that declares PDF input keeps the native read too, and only a
//     model without PDF input is routed to document_read, with every
//     document_read argument the call carries (view, dpi, image_format,
//     region, regions) and never an "unchanged" stub.
//   - `webfetch` is wrapped: when the original refuses a binary document
//     type, the URL is downloaded (size-capped) into cas/downloads and read
//     through document_read.
//   - the `context` hook replaces PDF media parts in user messages when the
//     model cannot take PDFs, or the PDF is over the provider limits (100
//     pages / 32 MB, Claude's API limits): ≤10 pages -> the extracted text
//     inline; larger -> an initial page window with continuation. No page
//     images are chosen for the model (0.7.2): the text names the call that
//     shows a page. A model that declares PDF input keeps the native part.
//     Results are cached per complete content hash and model capability, so
//     every later request renders the same bytes (prompt-cache stable).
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
import {nativePixelReviewActive} from './native-visual-review.js';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { CAS } from './paths.js';
import { pdfPageCount } from './convert.js';
import { mkdirp, atomicWriteFile, appendLog } from './util.js';
import { LOGS } from './paths.js';
import { AUTO_MAX_IMAGES } from './visual.js';
import { DOCUMENT_EXTS, IMAGE_EXTS as REGISTRY_IMAGE_EXTS, MIME_FORMAT, FORMATS, UNSUPPORTED } from './formats.js';
import { detectFormat } from './format.js';
import { probeContainer } from './container.js';

// Every extension the format registry knows, read or refused with a reason (formats.js); content decides at call time
// whether the file really is that (sniffDocument), so a text file under a document extension keeps the original read.
export const ROUTED_EXTS = new Set([...DOCUMENT_EXTS].filter((e) => !REGISTRY_IMAGE_EXTS.has(e) && !['csv', 'tsv', 'html', 'htm', 'shtml', 'xhtml', 'svg'].includes(e)));
// Images the host's own read hands a vision model as they are; any other image (TIFF, JPEG 2000, AVIF, HEIF) is
// converted by the document pipeline first.
const HOST_IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp']);
const IMAGE_EXTS = REGISTRY_IMAGE_EXTS;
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

// document_read arguments a routed PDF read passes on as they are (only reachable when the host's read declares them)
const FORWARDED = ['view', 'dpi', 'image_format', 'region', 'regions'];

/**
 * Whether the host's own read renders PDF pages (Core 5.55.10: native PDF part for a PDF model, lossless PNG pages for an
 * image model without PDF input, `render: {dpi?, region?}`). Core marks its read input with the annotation
 * "x-opencode-pdf-render": 1 (core-555-pdf 5cf38c2, not in the model's JSON schema); a declared `render` field (Effect
 * Struct `fields`, JSON Schema `properties`, Standard JSON Schema) counts too; anything else is an older read.
 */
export function hostReadRendersPdf(tool) {
  const input = tool?.input;
  if (!input || typeof input !== 'object' && typeof input !== 'function') return false;
  try {
    if (input.ast?.annotations?.['x-opencode-pdf-render'] === 1) return true;
    if (input.fields && typeof input.fields === 'object' && Object.hasOwn(input.fields, 'render')) return true;
    if (input.properties && typeof input.properties === 'object' && Object.hasOwn(input.properties, 'render')) return true;
    const json = input['~standard']?.jsonSchema?.input?.({ target: 'draft-2020-12' });
    return Boolean(json?.properties && Object.hasOwn(json.properties, 'render'));
  } catch { return false; }
}

/** How the wrapped read treats PDFs, for document_status: 'host' (Core renders) or 'non_pdf_models' (older Core). */
export const hostReadState = { pdf: null };

/**
 * Which built-in read calls go to document_read (null = keep the original).
 * @param {object} input  the read call
 * @param {boolean|null} supportsImage
 * @param {{supportsPdf?: boolean|null, hostRendersPdf?: boolean}} [opts]
 */
export function readRoute(input, supportsImage, opts = {}) {
  const p = input?.path;
  if (typeof p !== 'string' || !p) return null;
  const ext = extOf(p);
  if (IMAGE_EXTS.has(ext)) return supportsImage !== true || !HOST_IMAGE_EXTS.has(ext) ? { path: p } : null;
  if (!ROUTED_EXTS.has(ext)) return null;
  if (ext === 'pdf' && (opts.hostRendersPdf === true || opts.supportsPdf === true)) return null;
  const doc = { path: p };
  if (ext === 'pdf') {
    for (const k of FORWARDED) if (input[k] !== undefined) doc[k] = input[k];
    doc.fresh = true; // a routed read always answers with content: different arguments may have been dropped on the way
  }
  if (PAGE_EXTS.has(ext) && input.pages != null) {
    if (input.offset != null || input.limit != null) throw new Error('Use pages OR offset/limit for a document, not both');
    doc.range = input.pages;
  }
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
    const hostRendersPdf = hostReadRendersPdf(editor.get('read'));
    hostReadState.pdf = hostRendersPdf ? 'host' : 'non_pdf_models';
    editor.update('read', (tool) => {
      const original = tool.execute;
      // the host validates results against read's Effect schema (file | text
      // page | list page); routed results are document_read results, so the
      // declared output becomes a plain JSON schema (core tool/runtime.ts
      // encodeOutput then only checks JSON-ness, as for every plugin tool)
      tool.output = { type: 'object', additionalProperties: true };
      tool.description = hostRendersPdf
        ? `${tool.description} Word, PowerPoint, Excel, EPUB and notebook files are read through document_read (offset/limit select cells of a notebook). Use document_read for query/cursor options and for those formats' page images.`
        : `${tool.description} Word, PowerPoint, Excel, EPUB and notebook files, and PDFs for a model without PDF input, are read through document_read. PDF pages selects that exact range; alternatively offset/limit select pages/cells, e.g. offset 41 limit 20 = pages 41-60. read itself takes no view/dpi/image_format/region here: for a PDF page image call document_read {path, range:"1", view:"image", dpi:220, image_format:"png", region:[left,top,right,bottom]} with normalized page coordinates. Do not send a local page image path to browser_zoom.`;
      tool.execute = async (input, context) => {
        if(nativePixelReviewActive()) return plainOutput(await original(input,context));
        let caps = {};
        try { caps = (context?.model && typeof deps.modelCaps?.ofRef==='function' ? await deps.modelCaps.ofRef(context.model) : await deps.modelCaps?.(context?.sessionID)) ?? {}; } catch { /* unknown */ }
        const supportsImage = caps.supportsImage ?? null;
        if (IMAGE_EXTS.has(extOf(input?.path)) && input.image !== undefined && supportsImage !== true) {
          const result=plainOutput(await original(input,context));
          return typeof deps.reviewImages === 'function' ? deps.reviewImages(result,{source:input.path,intent:input.image.regions?.map(r=>r.label).filter(Boolean).join('; ') ?? '',signal:context?.signal,host:context}) : withNote(result,'visual_verification_unavailable: no pixel reviewer is registered');
        }
        const doc = readRoute(input, supportsImage, { supportsPdf: caps.supportsPdf ?? null, hostRendersPdf });
        if (!doc || !(await sniffDocument(doc.path, context))) return plainOutput(await original(input, context));
        if (input.image !== undefined && IMAGE_EXTS.has(extOf(doc.path))) {
          // a picture the host's read cannot decode (TIFF, JPEG 2000, AVIF, HEIF): document_read converts it and shows it;
          // its cells and pixel boxes belong to the host's own grid, so the zoom is named in document_read's terms
          const res = await deps.documentRead({ path: doc.path, view: 'image' }, context);
          return withNote(res, `(read → document_read { path: "${doc.path}", view: "image" }: read.image regions apply to pictures the host decodes itself (PNG, JPEG, GIF, WebP, BMP); this one is converted first. To zoom, call document_read { path: "${doc.path}", view: "image", region: [left, top, right, bottom] } with fractions of the picture shown: it is cut from the picture's own pixels.)`);
        }
        if (input.image !== undefined) throw new Error('read.image applies to raster images. For a PDF use document_read with range, view:"image", dpi, image_format and normalized region.');
        const res = await deps.documentRead(doc, context);
        const shown = Object.entries(doc).filter(([k]) => k !== 'path' && k !== 'fresh').map(([k, v]) => `, ${k}: ${JSON.stringify(v)}`).join('');
        return withNote(res, `(read → document_read { path: "${doc.path}"${shown} })`);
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

const DOC_MIMES = { test: (mime) => Object.hasOwn(MIME_FORMAT, mime) || /^application\/(vnd\.openxmlformats-officedocument\.[\w.]+|vnd\.oasis\.opendocument\.[\w.]+|vnd\.ms-[\w.]+\.12)$/.test(mime) };
function binaryRefusal(err) {
  const texts = [];
  for (let e = err, depth = 0; e && depth < 5; e = e.error ?? e.cause, depth++) texts.push(String(e.message ?? e));
  const m = /Unsupported fetched file content type: ([\w.+/-]+)/.exec(texts.join('\n'));
  return m && DOC_MIMES.test(m[1]) ? m[1] : null;
}

// A downloaded file is named by the format its MIME type says (formats.js); the content still decides when it is read
const MIME_EXT = Object.fromEntries(Object.entries(MIME_FORMAT).map(([mime, id]) => [mime, (FORMATS[id] ?? UNSUPPORTED[id]).exts[0]]));

/**
 * Whether the file at `p` is, by content, something the document pipeline reads or explains (format.js); false only when
 * the content positively is not a document (a gettext .pot, a Graphviz .dot), so the original read keeps it. A file that
 * cannot be opened goes to document_read, which reports why.
 */
export async function sniffDocument(p, context) {
  let fd;
  try {
    const abs = path.resolve(context?.directory ?? context?.worktree ?? process.cwd(), String(p).replace(/^~(?=$|\/)/, os.homedir()));
    fd = await fs.open(abs, 'r');
    const st = await fd.stat();
    if (!st.isFile()) return true;
    const head = Buffer.alloc(Math.min(8192, st.size));
    await fd.read({ buffer: head, offset: 0, length: head.length, position: 0 });
    detectFormat(head, path.basename(abs), await probeContainer(fd, st.size, head));
    return true;
  } catch (err) {
    return !(err?.code === 'UNSUPPORTED_FORMAT' && /no recognized signature|ZIP container without recognized|compound \(OLE2\) file that is not/.test(String(err.message)));
  } finally {
    await fd?.close().catch(() => {});
  }
}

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
  let changed = 0;
  attachStats.requests++;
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
      const look = caps.supportsImage === false ? '' : hostReadState.pdf === 'host'
        ? `\nNo page images were sent with this attachment; to look at a page: read { path: ${JSON.stringify(r.file)}, pages: "<page>", render: { dpi: <dpi> } }.`
        : `\nNo page images were sent with this attachment; to look at a page: document_read { path: ${JSON.stringify(r.file)}, range: "<page>", view: "image", image_format: "png", dpi: <dpi> }.`;
      content.push({ type: 'text', text: r.text + look, metadata: { document: {
        source_path: r.file, source_sha256: r.sourceSha256, page_count: r.pages, next: r.next,
      } } });
      attachStats.pdf_rewritten++;
      changed++;
      await attachLog(`pdf ${location ?? part.filename ?? 'inline'} -> ${r.text.length} chars (model pdf input: ${caps.supportsPdf})`);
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
      file: location, sourceSha256: sha, pages: null, next: null,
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
  const body = stripMachine(full).replace(/^- text only \(view auto\)[^\n]*\n?/gm, '');
  const continuation = long ? ` Initial pages only; read it by page windows: document_read { path: ${JSON.stringify(file)}, range: "<pages>" }; outline: document_inspect { path }; find: document_search { path, query }.` : '';
  return {
    text: `[Attached PDF: ${where} · ${pages ?? '?'} page(s) · ${size} — text extracted by document_read (${why}).${continuation}]\nSource sha256: ${sourceSha256}.\n${body}`,
    file, sourceSha256, pages, next: machine?.next ?? null,
  };
}
