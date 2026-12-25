// Format detection by content (magic bytes), not by extension.
// Extension is only a hint for text-ish formats (csv/tsv/html/rtf) that have
// no reliable magic; binary formats are identified from the first bytes.
//
// MinerU 4.0.7 taxonomy (source: mineru/filetypes.py):
//   tiered (flash|basic):  pdf, images (png jpg jpeg webp gif bmp tiff jp2)
//   flash-only:            doc docx ppt pptx xls xlsx rtf odt ods odp
//                          html htm shtml mhtml mht csv tsv epub ofd
import path from 'node:path';
import { FORMATS, UNSUPPORTED, ODF_MIMETYPES, FLAT_ODF, OOXML_MAIN } from './formats.js';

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

const DETECT_TEXT_BYTES = 8192;

function docError(code, detail) {
  const err = new Error(`${code}: ${detail}`);
  err.code = code;
  return err;
}

// The first local entry, when it is a stored `mimetype` (ODF and EPUB write it first and uncompressed so a reader of the
// head alone can tell what the package is).
function headMimetype(head) {
  if (head.length < 30 || readU32(head, 0) !== ZIP) return undefined;
  const nameLen = head.readUInt16LE(26);
  const extraLen = head.readUInt16LE(28);
  if (head.subarray(30, 30 + nameLen).toString('latin1') !== 'mimetype' || head.readUInt16LE(8) !== 0) return undefined;
  const size = head.readUInt32LE(18);
  const at = 30 + nameLen + extraLen;
  return size > 0 && size < 256 && at + size <= head.length ? head.subarray(at, at + size).toString('latin1') : undefined;
}

function mainContentType(contentTypes) {
  if (!contentTypes) return undefined;
  for (const m of contentTypes.matchAll(/<Override\b[^>]*>/g)) {
    const ct = /ContentType="([^"]+)"/.exec(m[0])?.[1];
    if (ct && OOXML_MAIN[ct]) return OOXML_MAIN[ct];
  }
  return undefined;
}

/** The format info downstream readers take for a registry id: `format` and `ext` name the canonical form. */
export function infoFor(id, extra = {}) {
  const f = FORMATS[id];
  const as = f.as;
  const ext = f.normalize?.to ?? f.ext ?? (as === 'notebook' ? 'ipynb' : as);
  const fixed = as === 'pdf' || as === 'image';
  return {
    format: as, ext, mineruExt: f.native ? null : ext,
    tiered: fixed, flashOnly: !fixed, pageRangeAllowed: as === 'pdf' || as === 'notebook',
    ...(f.native ? { native: true } : {}),
    source: id, label: f.label, family: f.family, status: f.status,
    ...(f.normalize ? { normalize: f.normalize } : {}),
    ...(f.macros ? { macros: true } : {}),
    ...(f.note ? { note: f.note } : {}),
    ...extra,
  };
}

function refuse(id) {
  const u = UNSUPPORTED[id];
  return docError('UNSUPPORTED_FORMAT', `${u.label}: ${u.reason}. Instead: ${u.instead}`);
}

const pick = (extHint, table, fallback) => table.find(([exts]) => exts.includes(extHint))?.[1] ?? fallback;

/**
 * Detect a document's format from its content. `head` is the first bytes (>= 8 KiB when the file has them); `extra` is
 * the container probe (container.js), or, from older callers, the file's trailing bytes. The extension only chooses
 * between byte-identical variants (a Word 97 template is a .doc with a .dot name); it never decides the family.
 * Returns the format info (infoFor) or throws UNSUPPORTED_FORMAT, PARSE_FAILED, ENCRYPTED or UNSAFE_CONTAINER.
 */
export function detectFormat(buf, name, extra = null) {
  const extHint = path.extname(name).toLowerCase().replace(/^\./, '');
  const probe = extra && !Buffer.isBuffer(extra) ? extra : null;
  const tail = Buffer.isBuffer(extra) ? extra : null;

  // PDF: the header may follow up to 1 KiB of junk (PDF 1.7 annex H; poppler accepts it)
  if (buf.subarray(0, 1024).includes('%PDF-')) return infoFor('pdf');

  if (buf.length > 4 && (readU32(buf, 0) === ZIP || readU32(buf, 0) === 0x06054b50)) return detectZip(buf, extHint, probe, tail);

  if (buf.subarray(0, 8).equals(Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]))) return detectOle(extHint, probe);

  const latin = buf.subarray(0, 128).toString('latin1');
  if (/^\s*{\s*\\rtf[0-9]/.test(latin)) return infoFor('rtf');

  // Images: the pixel count is checked from the header, before anything decodes a pixel
  const image = (id, extra = {}) => {
    const dims = imageDims(buf, id);
    if (dims && dims.width * dims.height > MAX_IMAGE_PIXELS) {
      throw docError('TOO_LARGE', `image is ${dims.width}x${dims.height} (${Math.round((dims.width * dims.height) / 1e6)} MP), past the ${MAX_IMAGE_PIXELS / 1e6} MP bound; downscale or tile it first`);
    }
    return infoFor(id, { ...extra, ...(dims ? { pixels: [dims.width, dims.height] } : {}) });
  };
  const sig = (bytes, at = 0) => buf.length >= at + bytes.length && buf.subarray(at, at + bytes.length).equals(Buffer.from(bytes));
  if (sig([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])) return image('png', pngAlpha(buf) ? { alpha: true } : {});
  if (sig([0xff, 0xd8, 0xff])) return image('jpg');
  if (latin.startsWith('GIF8')) return image('gif');
  if (sig([0x49, 0x49, 0x2a, 0x00]) || sig([0x4d, 0x4d, 0x00, 0x2a]) || sig([0x49, 0x49, 0x2b, 0x00]) || sig([0x4d, 0x4d, 0x00, 0x2b])) {
    if (probe?.kind === 'tiff' && probe.frames > 1) return infoFor('tiff_pages', { frames: probe.frames, sourceExt: 'tiff' });
    return image('tiff');
  }
  if (latin.startsWith('RIFF') && latin.slice(8, 12) === 'WEBP') return image('webp', webpAlpha(buf) ? { alpha: true } : {});
  if (latin.startsWith('BM') && buf.length > 26 && buf.readUInt32LE(14) >= 12) return image('bmp');
  if (sig([0x00, 0x00, 0x00, 0x0c, 0x6a, 0x50, 0x20, 0x20, 0x0d, 0x0a, 0x87, 0x0a])) return infoFor('jp2');
  if (sig([0xff, 0x4f, 0xff, 0x51])) return infoFor('j2k');
  if (latin.slice(4, 8) === 'ftyp') {
    const brands = latin.slice(8, Math.min(64, 8 + Math.max(8, buf.length > 4 ? buf.readUInt32BE(0) - 8 : 0)));
    if (/avi[fs]/.test(brands)) return infoFor('avif');
    if (/hei[cxms]|hev[cx]|mif1|msf1/.test(brands)) return infoFor('heic');
  }
  // Recognized, not read here: say what it is
  if (latin.startsWith('AT&TFORM') && /DJV[MUI]/.test(latin.slice(12, 16))) throw refuse('djvu');
  if (buf.length >= 68 && /BOOKMOBI|TEXtREAd/.test(buf.subarray(60, 68).toString('latin1'))) throw refuse('mobi');
  if (latin.startsWith('ITSF')) throw refuse('chm');
  if (latin.startsWith('CAJ') || latin.startsWith('HN\x00') || latin.startsWith('%CAJ')) throw refuse('caj');

  if (looksLikeText(buf)) {
    const text = buf.subarray(0, DETECT_TEXT_BYTES).toString('utf8');
    const start = text.replace(/^﻿/, '').replace(/^\s*(<\?xml[^>]*\?>\s*)?(<!--[\s\S]*?-->\s*)*(<!DOCTYPE[^>]*>\s*)?/i, '');
    if (/^<office:document\b/.test(start)) {
      const mt = /office:mimetype="([^"]+)"/.exec(start)?.[1];
      if (mt && FLAT_ODF[mt]) return infoFor(FLAT_ODF[mt]);
      throw docError('UNSUPPORTED_FORMAT', `flat OpenDocument of type ${mt ?? 'unknown'} is not a text, spreadsheet, presentation or drawing`);
    }
    if (/^<svg\b/i.test(start)) return infoFor('svg');
    if (extHint === 'ipynb' && /^\s*\{/.test(text.slice(0, 64))) return infoFor('notebook');
    if (isMail(text)) return infoFor(/^content-type:\s*multipart\/related/im.test(headerBlock(text)) || ['mht', 'mhtml'].includes(extHint) ? 'mhtml' : 'eml');
    if (/^<(!doctype html|html\b)/i.test(start) || ['html', 'htm', 'shtml', 'xhtml'].includes(extHint)) return infoFor('html');
    if (extHint === 'csv') return infoFor('csv');
    if (extHint === 'tsv') return infoFor('tsv');
  }

  throw docError('UNSUPPORTED_FORMAT', `no recognized signature (hint ext: ${extHint || 'none'})`);
}

// What readers refuse in a valid ZIP (measured 2026-11-07): LibreOffice an archive comment or an ODF/EPUB mimetype entry not
// stored first without a data descriptor ("source file could not be loaded"); pandoc any ZIP64 ("Can't read ZIP64
// archive"). Such a package is repacked canonically first; files are capped at 200 MB, so the copy never needs ZIP64.
function needsRepack(probe) {
  if (!probe) return false;
  if (probe.comment > 0 || probe.zip64 || probe.zip64Entries) return true;
  const mt = probe.entries.find((e) => e.name === 'mimetype');
  return Boolean(mt && (mt.flags & 0x8 || mt.method !== 0 || probe.entries[0] !== mt));
}

function detectZip(head, extHint, probe, tail) {
  const info = detectZipFormat(head, extHint, probe, tail);
  if (!needsRepack(probe)) return info;
  // a format already converted by LibreOffice repacks first; one read as is is repacked into its own canonical form
  return { ...info, repack: true, ...(info.normalize ? {} : { normalize: { engine: 'zip', to: info.ext }, sourceExt: info.ext }) };
}

function detectZipFormat(head, extHint, probe, tail) {
  if (probe && !probe.ok) throw docError('PARSE_FAILED', `damaged ZIP container: ${probe.reason}`);
  if (probe?.issues.includes('unsafe_entry_name')) throw docError('UNSAFE_CONTAINER', 'the package has an entry name that leaves its directory (absolute, drive or "..") and is refused before any tool unpacks it');
  if (probe?.issues.includes('duplicate_entry_name')) throw docError('UNSAFE_CONTAINER', 'the package names one entry twice, which readers resolve differently; refused');
  if (probe?.issues.includes('expansion_bound')) throw docError('UNSAFE_CONTAINER', 'the package claims an uncompressed size past the bound for its own size (a ZIP bomb); refused');
  const names = probe ? probe.entries.map((e) => e.name) : (tail ? zipCentralDirectoryNames(tail) : null) ?? zipLocalNames(head);
  const mimetype = (probe?.mimetype ?? headMimetype(head))?.trim();
  if (probe?.issues.includes('encrypted_entry')) throw docError('ENCRYPTED', 'the package has password-encrypted entries; ask the user for the password');
  if (mimetype && ODF_MIMETYPES[mimetype]) {
    const id = ODF_MIMETYPES[mimetype];
    if (UNSUPPORTED[id]) throw refuse(id);
    return infoFor(id);
  }
  const main = mainContentType(probe?.contentTypes);
  if (main) {
    if (UNSUPPORTED[main]) throw refuse(main);
    return infoFor(main);
  }
  if (hasZipMarker(names, 'META-INF/container.xml')) return infoFor('epub');
  if (hasZipMarker(names, 'OFD.xml') || names.some((n) => n.startsWith('Doc_'))) return infoFor('ofd');
  if (names.some((n) => n.startsWith('Index/') && n.endsWith('.iwa')) || hasZipMarker(names, 'Index.zip')) throw refuse('iwork');
  if (hasZipMarker(names, 'FixedDocumentSequence.fdseq') || hasZipMarker(names, 'FixedDocSeq.fdseq')) throw refuse('xps');
  // No content type read (an older caller passed only the tail): the package's top directory says the family
  if (names.some((n) => n.startsWith('word/'))) return infoFor(pick(extHint, [[['dotx'], 'dotx'], [['docm'], 'docm'], [['dotm'], 'dotm']], 'docx'));
  if (names.some((n) => n.startsWith('ppt/'))) return infoFor(pick(extHint, [[['ppsx'], 'ppsx'], [['potx'], 'potx'], [['pptm'], 'pptm']], 'pptx'));
  if (names.some((n) => n.startsWith('xl/'))) return infoFor(pick(extHint, [[['xltx'], 'xltx'], [['xlsm'], 'xlsm'], [['xltm'], 'xltm']], 'xlsx'));
  if (names.some((n) => n.startsWith('visio/'))) return infoFor('vsdx');
  if (hasZipMarker(names, '[Content_Types].xml')) throw docError('UNSUPPORTED_FORMAT', `unknown Office Open XML package (hint ext: ${extHint || 'none'})`);
  throw docError('UNSUPPORTED_FORMAT', `ZIP container without recognized document entries (${names.length} entries)`);
}

function detectOle(extHint, probe) {
  // Without a probe (an older caller) only the extension can say; the probe reads the stream names
  const streams = probe?.kind === 'ole' ? new Set(probe.streams) : null;
  if (probe && probe.kind === 'ole' && !probe.ok) throw docError('PARSE_FAILED', `damaged compound file: ${probe.reason}`);
  const has = (n) => streams?.has(n);
  if (has('EncryptionInfo') && has('EncryptedPackage')) {
    throw docError('ENCRYPTED', 'a password-protected Office file (an encrypted OOXML package); ask the user for the password, then decrypt a copy. No password is guessed');
  }
  const word = streams ? has('WordDocument') : ['doc', 'dot', 'wps', 'wpt'].includes(extHint);
  const book = streams ? has('Workbook') || has('Book') : ['xls', 'xlt', 'et', 'ett'].includes(extHint);
  const show = streams ? has('PowerPoint Document') : ['ppt', 'pot', 'pps', 'dps', 'dpt'].includes(extHint);
  if (word) return infoFor(pick(extHint, [[['dot'], 'dot'], [['wps', 'wpt'], 'wps']], 'doc'));
  if (book) return infoFor(pick(extHint, [[['xlt'], 'xlt'], [['et', 'ett'], 'et']], 'xls'));
  if (show) return infoFor(pick(extHint, [[['pot'], 'pot'], [['pps'], 'pps'], [['dps', 'dpt'], 'dps']], 'ppt'));
  if (has('CONTENTS') && (has('MatOST') || has('SPELLING') || extHint === 'wps')) return infoFor('works');
  if (has('VisioDocument')) return infoFor('vsd');
  if (streams && [...streams].some((n) => n.startsWith('__substg1.0_'))) throw refuse('msg');
  throw docError('UNSUPPORTED_FORMAT', `compound (OLE2) file that is not a Word, Excel, PowerPoint, Works or Visio file${streams ? ` (streams: ${[...streams].slice(0, 6).join(', ')})` : ''}`);
}

// The same bound the visual tools decode under (visual.js MAX_IMAGE_PIXELS)
export const MAX_IMAGE_PIXELS = 150_000_000;

/** Width and height from an image header, without decoding; null when the header does not say. */
export function imageDims(buf, id) {
  try {
    if (id === 'png' && buf.length >= 24) return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20) };
    if (id === 'gif' && buf.length >= 10) return { width: buf.readUInt16LE(6), height: buf.readUInt16LE(8) };
    if (id === 'bmp' && buf.length >= 26) return { width: Math.abs(buf.readInt32LE(18)), height: Math.abs(buf.readInt32LE(22)) };
    if (id === 'webp' && buf.length >= 30) {
      const chunk = buf.subarray(12, 16).toString('latin1');
      if (chunk === 'VP8X') return { width: 1 + buf.readUIntLE(24, 3), height: 1 + buf.readUIntLE(27, 3) };
      if (chunk === 'VP8L') { const b = buf.readUInt32LE(21); return { width: 1 + (b & 0x3fff), height: 1 + ((b >> 14) & 0x3fff) }; }
      if (chunk === 'VP8 ') return { width: buf.readUInt16LE(26) & 0x3fff, height: buf.readUInt16LE(28) & 0x3fff };
    }
    if (id === 'jpg') {
      for (let at = 2; at + 9 < buf.length;) {
        if (buf[at] !== 0xff) { at++; continue; }
        const marker = buf[at + 1];
        if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) return { width: buf.readUInt16BE(at + 7), height: buf.readUInt16BE(at + 5) };
        at += 2 + buf.readUInt16BE(at + 2);
      }
    }
  } catch { /* a short or odd header says nothing */ }
  return null;
}

function pngAlpha(buf) {
  if (buf.length < 26) return false;
  const colorType = buf[25];
  if (colorType === 4 || colorType === 6) return true;
  // a tRNS chunk before the image data makes a palette or grey image transparent too
  for (let at = 8; at + 8 <= buf.length;) {
    const len = buf.readUInt32BE(at);
    const type = buf.subarray(at + 4, at + 8).toString('latin1');
    if (type === 'tRNS') return true;
    if (type === 'IDAT') return false;
    at += 12 + len;
  }
  return false;
}

function webpAlpha(buf) {
  const chunk = buf.subarray(12, 16).toString('latin1');
  if (chunk === 'VP8X') return buf.length > 20 && (buf[20] & 0x10) !== 0;
  if (chunk === 'VP8L') return buf.length > 25 && (buf[24] & 0x10) !== 0;
  return false;
}

const MAIL_HEADERS = /^(from|to|subject|date|message-id|mime-version|received|return-path|reply-to|cc|content-type|x-[a-z-]+):/i;

function headerBlock(text) {
  return text.split(/\r?\n\r?\n/, 1)[0];
}

/** RFC 5322: a block of header lines first, at least three of them known mail headers, From or a Received trail among them. */
function isMail(text) {
  const lines = headerBlock(text).split(/\r?\n/).filter((l) => l && !/^\s/.test(l));
  const known = lines.filter((l) => MAIL_HEADERS.test(l));
  return lines.length > 0 && known.length >= 3 && known.length >= lines.length * 0.6 && known.some((l) => /^(from|received|mime-version):/i.test(l));
}

// Tiers each format family may be requested with (production whitelist).
export function allowedTiers(formatInfo) {
  if (formatInfo.tiered) return ['flash', 'basic'];
  return ['flash'];
}
