// Media FILES a tool call names (screenshots saved to disk, videos it observed, recordings, PDFs): Trace keeps their
// bytes in its own content-addressed blob store when the call completes, so the evidence survives /tmp cleanup,
// a later file written under the same name, or the source moving. A stored path alone is not evidence: it can
// point at different bytes, or at nothing, by the time anyone looks (2026-10-18 audit; user rule: long-lived
// records never rely on a bare path, a temp folder or a reusable file name).
import fs from 'node:fs/promises';
import { constants as fsConstants } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { isSensitiveFilePath } from './file-privacy.js';
import { atomic } from './util.js';

export const MEDIA_TYPES = Object.freeze({
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif', bmp: 'image/bmp',
  avif: 'image/avif', svg: 'image/svg+xml', tif: 'image/tiff', tiff: 'image/tiff', pdf: 'application/pdf',
  mp4: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime', mkv: 'video/x-matroska', avi: 'video/x-msvideo',
  wav: 'audio/wav', mp3: 'audio/mpeg', ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/opus', m4a: 'audio/mp4',
  flac: 'audio/flac', aac: 'audio/aac',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  doc: 'application/msword', xls: 'application/vnd.ms-excel', ppt: 'application/vnd.ms-powerpoint',
  odt: 'application/vnd.oasis.opendocument.text', epub: 'application/epub+zip',
  txt: 'text/plain', md: 'text/markdown', csv: 'text/csv', json: 'application/json',
  blend: 'application/x-blender', glb: 'model/gltf-binary', gltf: 'model/gltf+json', obj: 'model/obj',
});
export const MEDIA_FILES_PER_CALL = 16;
export const MEDIA_FILE_MAX_BYTES = 64 * 1024 * 1024;
export const MEDIA_FILES_MAX_BYTES_PER_CALL = 192 * 1024 * 1024;

// An absolute path (or file:// URL, or ~/ path) ending in a media extension. The body stops at whitespace,
// quotes and the delimiters JSON, shells and Markdown put around paths.
const PATH = /(?:^|[\s"'`(<\[{=])(?:file:\/\/)?((?:\/(?!\/)|~\/)[^\s"'`<>|;()[\]{}\\]+?\.([A-Za-z0-9]{2,5}))(?=$|[\s"'`<>|;()[\]{},:\\])/g;

function strings(value, out, depth = 0) {
  if (depth > 12 || out.length > 4096) return out;
  if (typeof value === 'string') { if (!value.startsWith('data:')) out.push(value); return out; }
  if (Array.isArray(value)) { for (const item of value) strings(item, out, depth + 1); return out; }
  if (value && typeof value === 'object') for (const key of Object.keys(value).sort()) strings(value[key], out, depth + 1);
  return out;
}

/** Absolute media file paths named anywhere in these values, in first-seen order, without duplicates. */
export function mediaPaths(values, home = os.homedir()) {
  const seen = new Set(), found = [];
  for (const text of strings(values, [])) {
    for (const match of text.matchAll(PATH)) {
      const ext = match[2].toLowerCase();
      if (!MEDIA_TYPES[ext]) continue;
      let file = match[1];
      try { file = decodeURI(file); } catch {}
      file = path.resolve(file.startsWith('~/') ? path.join(home, file.slice(2)) : file);
      if (seen.has(file)) continue;
      seen.add(file); found.push(file);
    }
  }
  return found;
}

/**
 * The bytes of each named media file, stored as blobs. Rows say what happened to every path (captured, missing,
 * too large, sensitive, not a regular file): nothing is dropped silently. Sensitive paths are never read.
 */
export async function captureMediaFiles(store, files, mimes = {}) {
  const rows = [];
  let total = 0;
  for (const file of files.slice(0, MEDIA_FILES_PER_CALL)) {
    const mime = mimes[file] ?? MEDIA_TYPES[path.extname(file).slice(1).toLowerCase()];
    try {
      if (isSensitiveFilePath(file)) { rows.push({ path: file, mime, captured: false, reason: 'sensitive_path' }); continue; }
      const resolved = await fs.realpath(file);
      if (isSensitiveFilePath(resolved)) { rows.push({ path: file, mime, captured: false, reason: 'sensitive_path' }); continue; }
      const handle = await fs.open(resolved, fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK);
      let data;
      try {
        const info = await handle.stat();
        if (!info.isFile()) { rows.push({ path: file, mime, captured: false, reason: 'not_regular_file' }); continue; }
        if (info.size > MEDIA_FILE_MAX_BYTES || total + info.size > MEDIA_FILES_MAX_BYTES_PER_CALL) {
          rows.push({ path: file, mime, captured: false, reason: 'too_large', bytes: info.size }); continue;
        }
        data = await handle.readFile();
      } finally { await handle.close(); }
      total += data.length;
      const blob = await store.blob(data, 'bytes', file);
      rows.push({ path: file, ...(resolved !== file ? { realpath: resolved } : {}), mime, captured: true, ref: blob.ref, sha256: blob.sha256, bytes: blob.bytes });
    } catch (error) {
      rows.push({ path: file, mime, captured: false, reason: error?.code === 'ENOENT' ? 'missing' : String(error?.code ?? 'read_error') });
    }
  }
  if (files.length > MEDIA_FILES_PER_CALL) rows.push({ captured: false, reason: 'per_call_limit', more: files.length - MEDIA_FILES_PER_CALL });
  return rows;
}

/** The media list entries trace_expand shows for an event's captured files, numbered after its inline media. */
export function fileRows(mediaFiles, firstNumber) {
  return (mediaFiles ?? []).filter((row) => row && row.captured).map((row, i) => ({
    n: firstNumber + i, mime: row.mime, name: path.basename(row.path), bytes: row.bytes, path: row.path, ref: row.ref, sha256: row.sha256, file: true,
  }));
}

/** Mirrors core MediaArchive.directory(): OPENCODE_MEDIA_ARCHIVE, else <opencode data root>/media-archive. */
export function mediaArchiveDirectory(env = process.env) {
  if (env.OPENCODE_MEDIA_ARCHIVE !== undefined) return env.OPENCODE_MEDIA_ARCHIVE;
  const data = env.OPENCODE_DATA_ROOT ?? path.join(env.XDG_DATA_HOME || path.join(os.homedir(), '.local', 'share'), 'opencode');
  return path.join(data, 'media-archive');
}

/** The files Core's handles can name, without its staging and quarantine files. */
export async function archivedNames(directory = mediaArchiveDirectory()) {
  const names = await fs.readdir(directory).catch(error => { if (error.code === 'ENOENT') return []; throw error; });
  return names.filter(name => /^[a-f0-9]{64}\.[a-z0-9]{1,8}$/.test(name));
}

/** The image type of stored bytes. Pinned files are stored as octet-stream, so for those the bytes say what they are. */
export function imageMime(mime, bytes) {
  if (mime?.startsWith('image/')) return mime.split(';')[0].trim().toLowerCase();
  if (mime !== 'application/octet-stream') return null;
  const head = bytes.toString('latin1', 0, 12);
  if (head.startsWith('\x89PNG')) return 'image/png';
  if (head.startsWith('\xFF\xD8\xFF')) return 'image/jpeg';
  if (head.startsWith('GIF8')) return 'image/gif';
  if (head.startsWith('RIFF') && head.slice(8) === 'WEBP') return 'image/webp';
  if (head.slice(4) === 'ftypavif') return 'image/avif';
  if (head.startsWith('BM') && bytes.length >= 6 && bytes.readUInt32LE(2) === bytes.length) return 'image/bmp';
  if (head.startsWith('II*\0') || head.startsWith('MM\0*')) return 'image/tiff';
  return null;
}

// Core's archive name for an image: its table first, else the subtype (media-archive.ts extension()).
const ARCHIVE_EXTENSIONS = { 'image/svg+xml': 'svg', 'image/x-icon': 'ico', 'image/vnd.microsoft.icon': 'ico', 'image/jpg': 'jpeg', 'image/tif': 'tiff' };
const archiveExtension = mime => ARCHIVE_EXTENSIONS[mime] ?? (mime.split('/')[1].replace(/[^a-z0-9]/g, '').slice(0, 8) || 'bin');

/**
 * The media: handle every tool takes for these bytes. A handle Core cannot resolve finds nothing, so bytes the archive
 * does not hold yet go in under Core's content-addressed name. Undefined when they cannot: the caller still has them.
 */
export async function mediaHandle(sha256, bytes, mime, directory = mediaArchiveDirectory()) {
  try {
    const names = await archivedNames(directory);
    if (!names.some(name => name.startsWith(`${sha256}.`))) await atomic(path.join(directory, `${sha256}.${archiveExtension(mime)}`), bytes, true);
    const short = sha256.slice(0, 12);
    return names.some(name => name.startsWith(short) && !name.startsWith(sha256)) ? `media:${sha256}` : `media:${short}`;
  } catch { return undefined; }
}
