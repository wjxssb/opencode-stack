// Format detection by content (magic bytes), not by extension.
// Extension is only a hint for text-ish formats (csv/tsv/html/rtf) that have
// no reliable magic; binary formats are identified from the first bytes.
//
// MinerU 4.0.7 taxonomy (source: mineru/filetypes.py):
//   tiered (flash|basic):  pdf, images (png jpg jpeg webp gif bmp tiff jp2)
//   flash-only:            doc docx ppt pptx xls xlsx rtf odt ods odp
//                          html htm shtml mhtml mht csv tsv epub ofd
import path from 'node:path';

// ZIP local-file-header signature PK\x03\x04 as a little-endian uint32
const ZIP = 0x04034b50;

function readU32(buf, off) {
  return buf.readUInt32LE(off);
}

const ZIP64_EOCD = 0x06064b50;

// Walk the ZIP central directory (found via EOCD in the file tail) and
// return entry names (bounded). This is robust to data-descriptor local
// headers (python-docx et al.) whose compressed sizes are not in the
// local header.
export function zipCentralDirectoryNames(tail, maxEntries = 1000) {
  const names = [];
  // EOCD: PK\x05\x06 within the last 22+65535 bytes
  const searchStart = Math.max(0, tail.length - 22 - 65535);
  let eocd = -1;
  for (let i = tail.length - 22; i >= searchStart; i--) {
    if (i + 22 > tail.length) continue;
    if (tail.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) return null;
  const commentLen = tail.readUInt16LE(eocd + 20);
  // the real EOCD ends exactly at the end of `tail` (tail = last T bytes)
  if (eocd + 22 + commentLen !== tail.length) return null; // stray signature
  const cdSize = tail.readUInt32LE(eocd + 12);
  const cdOff = tail.readUInt32LE(eocd + 16);
  if (cdSize === 0xffffffff || cdOff === 0xffffffff) return null; // ZIP64: caller falls back
  // the central directory ends where the EOCD begins
  const cdStart = eocd - cdSize;
  if (cdStart < 0) return null; // CD not fully within the tail
  let off = cdStart;
  for (let i = 0; i < maxEntries; i++) {
    if (off + 46 > tail.length) break;
    if (tail.readUInt32LE(off) !== 0x02014b50) break;
    const nameLen = tail.readUInt16LE(off + 28);
    const extraLen = tail.readUInt16LE(off + 30);
    const commentLen = tail.readUInt16LE(off + 32);
    const name = tail.subarray(off + 46, off + 46 + nameLen).toString('utf8');
    names.push(name);
    off += 46 + nameLen + extraLen + commentLen;
  }
  return names;
}

// Fallback: scan ZIP local file headers in `head` when the central directory
// is not available (or head is the whole file). Handles headers without the
// data-descriptor bit; stops at the first ambiguous header.
function zipLocalNames(head, maxEntries = 512) {
  const names = [];
  let off = 0;
  for (let i = 0; i < maxEntries; i++) {
    if (off + 30 > head.length) break;
    if (head.readUInt32LE(off) !== ZIP) break;
    const flags = head.readUInt16LE(off + 6);
    const nameLen = head.readUInt16LE(off + 26);
    const extraLen = head.readUInt16LE(off + 28);
    const compSize = head.readUInt32LE(off + 18);
    if (off + 30 + nameLen + extraLen > head.length) break;
    const name = head.subarray(off + 30, off + 30 + nameLen).toString('utf8');
    names.push(name);
    if (flags & 0x08) break; // data descriptor: cannot skip payload
    off += 30 + nameLen + extraLen + compSize;
  }
  return names;
}

function hasZipMarker(names, marker) {
  return names.some((n) => n.includes(marker));
}

function looksLikeText(buf, n = 512) {
  const head = buf.subarray(0, Math.min(n, buf.length));
  let nonText = 0;
  for (const b of head) {
    if (b === 0) return false; // NUL byte: not text
    if (b < 9 || (b > 13 && b < 32)) nonText++;
  }
  return nonText / head.length < 0.05;
}

/**
 * Detect document format from leading bytes `buf` (>= 256 KiB) plus, for
 * ZIP containers, the trailing `tail` bytes (>= 384 KiB) which hold the
 * central directory. Extension is a fallback hint for text-ish formats.
 * Returns { format, ext, mineruExt, tiered, flashOnly, pageRangeAllowed }
 * or throws UNSUPPORTED_FORMAT (DocError).
 */
export function detectFormat(buf, name, tail = null) {
  const extHint = path.extname(name).toLowerCase().replace(/^\./, '');
  const fail = (detail) => {
    const err = new Error(`UNSUPPORTED_FORMAT: ${detail}`);
    err.code = 'UNSUPPORTED_FORMAT';
    throw err;
  };

  // PDF
  if (buf.subarray(0, 5).toString('latin1') === '%PDF-') {
    return { format: 'pdf', ext: 'pdf', mineruExt: 'pdf', tiered: true, flashOnly: false, pageRangeAllowed: true };
  }

  // ZIP-based: central directory from `tail` (robust), local headers from
  // `buf` as fallback.
  if (buf.length > 4 && readU32(buf, 0) === ZIP) {
    let names = tail ? zipCentralDirectoryNames(tail) : null;
    if (!names) names = zipLocalNames(buf);
    const scanned = names.length;
    if (hasZipMarker(names, 'META-INF/container.xml')) {
      return { format: 'epub', ext: 'epub', mineruExt: 'epub', tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    if (hasZipMarker(names, 'OFD.xml') || hasZipMarker(names, 'Doc_')) {
      return { format: 'ofd', ext: 'ofd', mineruExt: 'ofd', tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    if (hasZipMarker(names, 'word/')) {
      return { format: 'docx', ext: 'docx', mineruExt: 'docx', tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    if (hasZipMarker(names, 'ppt/')) {
      return { format: 'pptx', ext: 'pptx', mineruExt: 'pptx', tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    if (hasZipMarker(names, 'xl/')) {
      return { format: 'xlsx', ext: 'xlsx', mineruExt: 'xlsx', tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    if (hasZipMarker(names, '[Content_Types].xml')) {
      fail(`unknown ZIP office container (hint ext: ${extHint || 'none'})`);
    }
    fail(`ZIP container without recognized document entries (scanned ${scanned} names; pass tail for full CD)`);
  }

  // OLE2 (legacy Office)
  if (buf.subarray(0, 8).equals(Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]))) {
    if (['doc', 'ppt', 'xls'].includes(extHint)) {
      return { format: extHint, ext: extHint, mineruExt: extHint, tiered: false, flashOnly: true, pageRangeAllowed: false };
    }
    fail('OLE2 file with unrecognized extension hint');
  }

  // RTF
  const rtfHead = buf.subarray(0, 128).toString('latin1');
  if (/^\s*{\s*\\rtf[0-9]/.test(rtfHead)) {
    return { format: 'rtf', ext: 'rtf', mineruExt: 'rtf', tiered: false, flashOnly: true, pageRangeAllowed: false };
  }

  // Images
  if (buf.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) {
    return { format: 'image', ext: 'png', mineruExt: 'png', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }
  if (buf.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))) {
    return { format: 'image', ext: 'jpg', mineruExt: 'jpg', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }
  if (buf.subarray(0, 4).toString('latin1') === 'GIF8') {
    return { format: 'image', ext: 'gif', mineruExt: 'gif', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }
  if (buf.subarray(0, 4).equals(Buffer.from([0x49, 0x49, 0x2a, 0x00])) || buf.subarray(0, 4).equals(Buffer.from([0x4d, 0x4d, 0x00, 0x2a]))) {
    return { format: 'image', ext: 'tiff', mineruExt: 'tiff', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }
  if (buf.subarray(0, 4).toString('latin1') === 'RIFF' && buf.subarray(8, 12).toString('latin1') === 'WEBP') {
    return { format: 'image', ext: 'webp', mineruExt: 'webp', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }
  if (buf.subarray(0, 2).toString('latin1') === 'BM') {
    return { format: 'image', ext: 'bmp', mineruExt: 'bmp', tiered: true, flashOnly: false, pageRangeAllowed: false };
  }

  // Text-ish formats: no reliable magic; trust the extension only if content
  // is plausibly text.
  if (looksLikeText(buf)) {
    // Jupyter notebook (JSON): read natively (notebook.js), never by MinerU
    if (extHint === 'ipynb' && /^\s*\{/.test(buf.subarray(0, 64).toString('utf8'))) {
      return { format: 'notebook', ext: 'ipynb', mineruExt: null, tiered: false, flashOnly: true, pageRangeAllowed: true, native: true };
    }
    const textMap = {
      html: ['html', 'htm', 'shtml'], mhtml: ['mhtml', 'mht'],
      csv: ['csv'], tsv: ['tsv'],
    };
    for (const [format, exts] of Object.entries(textMap)) {
      if (exts.includes(extHint)) {
        return { format, ext: extHint, mineruExt: extHint, tiered: false, flashOnly: true, pageRangeAllowed: false };
      }
    }
  }

  fail(`no recognized signature (hint ext: ${extHint || 'none'})`);
}

// Tiers each format family may be requested with (production whitelist).
export function allowedTiers(formatInfo) {
  if (formatInfo.tiered) return ['flash', 'basic'];
  return ['flash'];
}
