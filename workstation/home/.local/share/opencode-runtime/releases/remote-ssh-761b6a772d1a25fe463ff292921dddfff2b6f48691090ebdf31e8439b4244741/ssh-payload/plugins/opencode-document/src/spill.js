// Oversized results saved to a file (v2; Claude Code parity: a tool result
// over the token cap is persisted and the model gets the path, the size, a
// preview and instructions to read it in chunks — persisted-output logic,
// preview 2000 chars `Eye`, persist limit 64 MiB `Vne`, 2.1.280).
//
// For documents the saved text is the locator-headed projection of every
// requested page, so the built-in read (offset/limit) and grep work on it and
// every hit still carries its locator. Files are content-addressed under
// <data root>/exports/ and reused.
import fs from 'node:fs/promises';
import path from 'node:path';
import { ROOT } from './paths.js';
import { atomicWriteFile, sha256Bytes, serializePages } from './util.js';

export const SPILL_DIR = path.join(ROOT, 'exports');
export const PERSIST_MAX_BYTES = 64 * 1024 * 1024;
export const PREVIEW_CHARS = 2000;

function cutUtf8(buf, max) {
  if (buf.length <= max) return buf;
  let end = max;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end--;
  return buf.subarray(0, end);
}

/**
 * @param {object} a {doc16, filename, pages:number[]|null, text}
 * @returns {{path, bytes, chars, lines, truncatedAtBytes, pages}}
 */
export async function writeSpill({ doc16, filename, pages, text }) {
  const head = `# ${filename} — ${pages?.length ? `pages ${serializePages(pages)}` : 'full text'} (doc:${doc16})\n\n`;
  const full = Buffer.from(head + text, 'utf8');
  const data = cutUtf8(full, PERSIST_MAX_BYTES);
  const name = `${doc16}-${sha256Bytes(data).slice(0, 16)}.md`;
  const file = path.join(SPILL_DIR, name);
  try { await fs.access(file); } catch { await atomicWriteFile(file, data); }
  const str = data.toString('utf8');
  return {
    path: file,
    bytes: full.length,
    chars: str.length,
    lines: str.split('\n').length,
    truncatedAtBytes: data.length < full.length ? PERSIST_MAX_BYTES : null,
    pages: pages?.length ? serializePages(pages) : null,
  };
}

/** Model-facing notice (Claude Code's wording, adapted to documents). */
export function spillNotice(s, { reason }) {
  return [
    `- ${reason}. The full text${s.pages ? ` of pages ${s.pages}` : ''} was saved to ${s.path} (${s.chars.toLocaleString()} characters across ${s.lines.toLocaleString()} lines; locator-headed Markdown).`,
    '  - Read it with the read tool in sequential chunks (offset/limit) or grep it; every block keeps its [doc:…] locator for citation.',
    '  - Before producing ANY summary or analysis, state which portion you have read; if you did not read all of it, say so explicitly.',
    s.truncatedAtBytes ? `  - Note: the text exceeded the ${Math.round(s.truncatedAtBytes / 1048576)} MiB persist limit; only the first part was saved.` : null,
  ].filter(Boolean).join('\n');
}
