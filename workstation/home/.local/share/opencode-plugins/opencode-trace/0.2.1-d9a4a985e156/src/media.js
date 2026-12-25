// Inline media (data: URIs) inside stored evidence: screenshots and images that tools returned. Trace stores
// them losslessly in event payloads, but a page of base64 shows the model nothing about an image. Expansion
// lists them, elides their payloads from text pages (offsets and stored bytes are untouched), and returns
// chosen originals as attachments. encoding:'base64' still pages the exact raw bytes.
export const MEDIA_ROWS = 64;
export const MEDIA_PER_CALL = 6;
export const MEDIA_BYTES_PER_CALL = 8 * 1024 * 1024;
const MIN_ELIDE = 256;
const DATA_URI = /data:([a-zA-Z]+\/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/]+={0,2})/g;
const BASE64 = /^[A-Za-z0-9+/]+={0,2}$/;
const MIME = /^[a-zA-Z]+\/[a-zA-Z0-9.+-]+$/;
const decodedBytes = payload => Math.floor(payload.length * 3 / 4) - (payload.endsWith('==') ? 2 : payload.endsWith('=') ? 1 : 0);

/** Every inline media payload of a stored blob, numbered from 1 in byte order. */
export function indexMedia(buffer) {
  const text = buffer.toString('latin1'); // 1 char per byte: match offsets are byte offsets
  const rows = [];
  for (const match of text.matchAll(DATA_URI)) {
    const payload = match[2];
    if (payload.length < MIN_ELIDE) continue;
    const start = match.index + match[0].length - payload.length;
    // The name sits in the same JSON object, before the URI when keys are sorted (stored payloads) or after it.
    const NAME = /"name"\s*:\s*"([^"\\]{1,200})"/;
    const before = text.slice(Math.max(0, match.index - 600), match.index);
    const after = text.slice(start + payload.length, start + payload.length + 400);
    const name = NAME.exec(before.slice(before.lastIndexOf('{') + 1))?.[1] ?? NAME.exec(after.slice(0, after.indexOf('}') + 1 || undefined))?.[1];
    rows.push({ mime: match[1].toLowerCase(), start, end: start + payload.length, bytes: decodedBytes(payload), ...(name ? { name } : {}) });
  }
  rows.push(...attachmentRows(buffer, text));
  // Both passes in byte order; elidePage walks rows by start, so overlaps are dropped and numbers follow the bytes.
  rows.sort((a, b) => a.start - b.start);
  return rows.filter((row, i, all) => i === 0 || row.start >= all[i - 1].end).map((row, i) => ({ n: i + 1, ...row }));
}

/**
 * Attachments stored as {data: <bare base64>, mime, name?} objects (host user message files). Read structurally:
 * sorted keys put other fields (description, mention{...}) between data and mime, so no sibling regex is reliable.
 * Stored payloads are stable() JSON without spaces, and a key-order walk follows text order, so each payload is
 * found by a forward search from the previous one.
 */
function attachmentRows(buffer, text) {
  let json;
  try { json = JSON.parse(buffer.toString('utf8')); } catch { return []; }
  const rows = [];
  let cursor = 0;
  const visit = value => {
    if (!value || typeof value !== 'object') return;
    if (Array.isArray(value)) { for (const item of value) visit(item); return; }
    const { data, name } = value;
    const mime = value.mime ?? value.mimeType;
    if (typeof data === 'string' && data.length >= MIN_ELIDE && typeof mime === 'string' && MIME.test(mime) && BASE64.test(data)) {
      const at = text.indexOf(`"data":"${data}"`, cursor);
      if (at >= 0) {
        const start = at + 8;
        cursor = start + data.length;
        rows.push({ mime: mime.toLowerCase(), start, end: cursor, bytes: decodedBytes(data), ...(typeof name === 'string' && name ? { name: name.slice(0, 200) } : {}) });
      }
    }
    for (const key of Object.keys(value)) visit(value[key]);
  };
  visit(json);
  return rows;
}

export const publicRow = ({ start: _s, end: _e, ...row }) => row;

/** A page's text with media payloads it overlaps replaced by numbered markers. */
export function elidePage(buffer, offset, length, rows) {
  const end = offset + length;
  const overlapping = rows.filter(row => row.start < end && row.end > offset);
  if (!overlapping.length) return null;
  const parts = [];
  let at = offset;
  for (const row of overlapping) {
    const from = Math.max(row.start, offset), to = Math.min(row.end, end);
    if (from > at) parts.push(buffer.subarray(at, from).toString('utf8'));
    parts.push(`[media ${row.n}: ${row.mime}${row.name ? ` "${row.name}"` : ''}, ${row.bytes} bytes; payload elided from text — trace_expand media:[${row.n}] returns it]`);
    at = to;
  }
  if (at < end) parts.push(buffer.subarray(at, end).toString('utf8'));
  return { text: parts.join(''), media: overlapping.map(row => row.n) };
}

/** Chosen originals as host attachments, bounded per call; the rest is reported, never dropped. */
export function selectMedia(buffer, rows, wanted) {
  if (!Array.isArray(wanted) || !wanted.length || wanted.length > MEDIA_PER_CALL || wanted.some(n => !Number.isInteger(n) || n < 1))
    throw new Error(`media takes 1..${MEDIA_PER_CALL} numbers from the expansion's media list`);
  const returned = [], unavailable = [], deferred = [], attachments = [];
  let total = 0;
  for (const n of [...new Set(wanted)]) {
    const row = rows[n - 1];
    if (!row) { unavailable.push(n); continue; }
    if (attachments.length && total + row.bytes > MEDIA_BYTES_PER_CALL) { deferred.push(n); continue; }
    total += row.bytes;
    returned.push(publicRow(row));
    attachments.push({ type: 'file', mime: row.mime, name: row.name ?? `trace-media-${n}`,
      uri: `data:${row.mime};base64,${buffer.subarray(row.start, row.end).toString('latin1')}` });
  }
  return { returned, unavailable, deferred, attachments };
}
