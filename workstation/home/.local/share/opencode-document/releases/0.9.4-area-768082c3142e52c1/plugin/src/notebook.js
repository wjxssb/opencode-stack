// Jupyter notebooks (.ipynb, nbformat 4) — parity with Claude Code's Read,
// which returns every cell with its outputs (text and images).
//
// A notebook is plain JSON, parsed in-process (no native parser, no
// sandbox needed). It is projected into the parse-index shape used by every
// other format, one PAGE PER CELL, so locators (doc:…/tier:flash/page:<cell>
// /block:<k>), windows, cursors, search and cite work unchanged:
//   block 0      the cell source (markdown headings become title blocks)
//   blocks 1..   outputs: stream / execute_result / display_data text,
//                errors (ANSI stripped), and image placeholders
// Image outputs (png/jpeg/gif/webp) are returned separately for attachment
// to vision models, with their size and bytes; one over the calling model's
// image limits is prepared smaller by document_read (visual.js), never left
// out for its size.
import crypto from 'node:crypto';
import { buildParseIndex } from './parse-index.js';
import { imageSize } from './render.js';
import { DocError } from './util.js';

export const NOTEBOOK_MAX_BYTES = 64 * 1024 * 1024;
const IMAGE_MIMES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];
// the picture bytes a base64 string holds
const decodedBytes = (b64) => Math.floor(b64.length / 4) * 3 - (b64.endsWith('==') ? 2 : b64.endsWith('=') ? 1 : 0);
const ANSI = /\u001b\[[0-9;]*[A-Za-z]/g;

const joinSrc = (v) => (Array.isArray(v) ? v.join('') : String(v ?? ''));

/** Read + parse a notebook from an opened FileHandle (consumed). */
export async function loadNotebook(fd, st) {
  if (st.size > NOTEBOOK_MAX_BYTES) {
    await fd.close().catch(() => {});
    throw new DocError('TOO_LARGE', `notebook is ${st.size} bytes (limit ${NOTEBOOK_MAX_BYTES}); use document_analyze to process it`);
  }
  let buf;
  try { buf = await fd.readFile(); } finally { await fd.close().catch(() => {}); }
  const sha256 = crypto.createHash('sha256').update(buf).digest('hex');
  let nb;
  try { nb = JSON.parse(buf.toString('utf8')); } catch (e) {
    throw new DocError('PARSE_FAILED', `notebook is not valid JSON: ${String(e.message).slice(0, 120)}`);
  }
  if (!nb || !Array.isArray(nb.cells)) throw new DocError('PARSE_FAILED', 'notebook has no cells array (nbformat 4 expected)');
  const language = nb.metadata?.kernelspec?.language ?? nb.metadata?.language_info?.name ?? 'python';
  return { sha256, nb, language };
}

function textBlock(text, extra = {}) {
  return { type: 'text', content: [{ type: 'text', content: text }], ...extra };
}

/**
 * Notebook -> {index, images: [{cell, n, mime, data, width, height, bytes, attachable, why}], cells}
 * (width/height null when the header does not say: GIF, WebP, a JPEG with a long preamble)
 */
export function notebookIndex({ nb, language }) {
  const pages = [];
  const images = [];
  nb.cells.forEach((cell, i) => {
    const n = i + 1;
    const blocks = [];
    const src = joinSrc(cell.source);
    if (cell.cell_type === 'markdown') {
      const lines = src.split('\n');
      const m = /^(#{1,6})\s+(.*)$/.exec(lines[0] ?? '');
      if (m) {
        blocks.push({ type: 'paragraph_title', level: m[1].length, content: [{ type: 'text', content: m[2].trim() }] });
        const rest = lines.slice(1).join('\n').trim();
        if (rest) blocks.push(textBlock(rest));
      } else if (src.trim()) {
        blocks.push(textBlock(src));
      }
    } else if (cell.cell_type === 'code') {
      const exec = cell.execution_count != null ? ` [${cell.execution_count}]` : '';
      blocks.push(textBlock(`In${exec}:\n\`\`\`${language}\n${src}\n\`\`\``, { type: 'code' }));
      let k = 0;
      for (const out of cell.outputs ?? []) {
        k += 1;
        if (out.output_type === 'stream') {
          blocks.push(textBlock(`Out (${out.name ?? 'stream'}):\n${joinSrc(out.text).replace(ANSI, '')}`));
        } else if (out.output_type === 'error') {
          const tb = (out.traceback ?? []).join('\n').replace(ANSI, '');
          blocks.push(textBlock(`Error: ${out.ename ?? ''}: ${out.evalue ?? ''}${tb ? `\n${tb}` : ''}`));
        } else if (out.output_type === 'execute_result' || out.output_type === 'display_data') {
          const data = out.data ?? {};
          const mime = IMAGE_MIMES.find((m) => data[m]);
          if (mime) {
            const b64 = joinSrc(data[mime]).replace(/\s+/g, '');
            const dims = imageSize(Buffer.from(b64.slice(0, 4096), 'base64'));
            images.push({
              cell: n, n: k, mime, data: b64, width: dims?.width ?? null, height: dims?.height ?? null, bytes: decodedBytes(b64),
              attachable: b64.length > 0, why: b64.length > 0 ? null : 'empty image output',
            });
            blocks.push(textBlock(`[image output ${k}: ${mime}${dims ? ` ${dims.width}×${dims.height}` : ''}]`, { type: 'image_output' }));
          }
          const text = data['text/plain'] ?? data['text/markdown'];
          if (text != null) blocks.push(textBlock(`Out${out.execution_count != null ? ` [${out.execution_count}]` : ''}:\n${joinSrc(text)}`));
          else if (!mime && data['text/html']) blocks.push(textBlock(`Out (html):\n${joinSrc(data['text/html']).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 4000)}`));
        }
      }
    } else if (src.trim()) {
      blocks.push(textBlock(src, { type: 'raw' }));
    }
    pages.push({ page_idx: i, blocks });
  });
  const index = buildParseIndex({ metadata: { document: { page_count: nb.cells.length } }, pages });
  return { index, images, cells: nb.cells.length };
}
