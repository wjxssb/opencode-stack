// What a container file holds, read from the file itself with bounded random access (no extraction, no decompression of
// payloads beyond two small named entries).
//
// ZIP: the end-of-central-directory record is found in the last 64 KiB + 22 bytes, ZIP64 through its locator, and the
// central directory is then read at its own offset, wherever it lies, so the entry list does not depend on how much of
// the head or tail someone happened to buffer. Local headers are never walked: an entry written with a data descriptor
// (LibreOffice, EPUB writers, any streaming writer) has no sizes there. Two entries are read when present and small:
// `mimetype` (ODF and EPUB store their type in it, uncompressed, first) and `[Content_Types].xml` (the OOXML main part
// says whether a package is a document, a template or macro-enabled).
//
// OLE2 (compound file): the header, the FAT through the DIFAT, and the directory chain give the stream names, which say
// what a legacy Office file is (WordDocument, Workbook/Book, PowerPoint Document) whatever its extension, and whether it
// is an encrypted OOXML package (EncryptionInfo + EncryptedPackage).
//
// Every read is bounded; a file that breaks a bound is reported as such (`issues`), never decoded further.
import zlib from 'node:zlib';

export const ZIP_LIMITS = Object.freeze({
  centralDirectoryBytes: 16 * 1024 * 1024,
  entries: 100_000,
  // The sum of uncompressed sizes a package may claim, and the ratio to its own size past which it is a bomb, not a document.
  expandedBytes: 4 * 1024 * 1024 * 1024,
  ratio: 1000,
  smallEntryBytes: 1024 * 1024,
});
export const OLE_LIMITS = Object.freeze({ fatSectors: 4096, directorySectors: 4096, entries: 65_536 });

const SIG = { local: 0x04034b50, central: 0x02014b50, eocd: 0x06054b50, zip64Locator: 0x07064b50, zip64Eocd: 0x06064b50 };
const OLE_MAGIC = Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]);

async function readAt(fd, position, length) {
  const buf = Buffer.alloc(length);
  let done = 0;
  while (done < length) {
    const { bytesRead } = await fd.read({ buffer: buf, offset: done, length: length - done, position: position + done });
    if (!bytesRead) break;
    done += bytesRead;
  }
  return buf.subarray(0, done);
}

/**
 * @param {import('node:fs/promises').FileHandle} fd
 * @param {number} size  file size in bytes
 * @param {Buffer} head  the first bytes of the file
 * @returns {Promise<null | ZipProbe | OleProbe>}
 */
export async function probeContainer(fd, size, head) {
  if (head.length >= 4 && (head.readUInt32LE(0) === SIG.local || head.readUInt32LE(0) === SIG.eocd)) return probeZip(fd, size);
  if (head.length >= 8 && head.subarray(0, 8).equals(OLE_MAGIC)) return probeOle(fd, size);
  if (head.length >= 8 && /^(II\*\0|MM\0\*|II\+\0|MM\0\+)$/.test(head.subarray(0, 4).toString('latin1'))) return probeTiff(fd, size, head);
  return null;
}

export const TIFF_LIMITS = Object.freeze({ frames: 1000 });

/** How many images (IFDs) a TIFF holds, by walking the IFD chain: a scanner's or fax's multi-page file is one frame per page. */
export async function probeTiff(fd, size, head) {
  const le = head[0] === 0x49;
  const big = (le ? head.readUInt16LE(2) : head.readUInt16BE(2)) === 43;
  const u16 = (b, o) => (le ? b.readUInt16LE(o) : b.readUInt16BE(o));
  const u32 = (b, o) => (le ? b.readUInt32LE(o) : b.readUInt32BE(o));
  const u64 = (b, o) => Number(le ? b.readBigUInt64LE(o) : b.readBigUInt64BE(o));
  let next = big ? u64(head, 8) : u32(head, 4);
  const seen = new Set();
  let frames = 0;
  while (next > 0 && next < size && !seen.has(next)) {
    if (frames >= TIFF_LIMITS.frames) return { kind: 'tiff', ok: false, frames, reason: `more than ${TIFF_LIMITS.frames} images` };
    seen.add(next);
    const countBytes = await readAt(fd, next, big ? 8 : 2);
    if (countBytes.length < (big ? 8 : 2)) break;
    const entries = big ? u64(countBytes, 0) : u16(countBytes, 0);
    const linkAt = next + (big ? 8 + entries * 20 : 2 + entries * 12);
    const link = await readAt(fd, linkAt, big ? 8 : 4);
    frames++;
    if (link.length < (big ? 8 : 4)) break;
    next = big ? u64(link, 0) : u32(link, 0);
  }
  return { kind: 'tiff', ok: true, frames };
}

/** @typedef {{kind:'zip', ok:boolean, reason?:string, zip64:boolean, entries:ZipEntry[], issues:string[], mimetype?:string, contentTypes?:string}} ZipProbe */
/** @typedef {{name:string, method:number, flags:number, compressed:number, size:number, offset:number}} ZipEntry */

export async function probeZip(fd, size) {
  const result = { kind: 'zip', ok: false, zip64: false, entries: [], issues: [] };
  const tailLength = Math.min(size, 65_535 + 22);
  const tail = await readAt(fd, size - tailLength, tailLength);
  let eocd = -1;
  for (let i = tail.length - 22; i >= 0; i--) {
    // the comment length must take the record exactly to the end of the file: a stray signature in data does not
    if (tail.readUInt32LE(i) === SIG.eocd && i + 22 + tail.readUInt16LE(i + 20) === tail.length) { eocd = i; break; }
  }
  if (eocd < 0) return { ...result, reason: 'no end-of-central-directory record: the file is truncated or not a ZIP' };
  const eocdAt = size - tailLength + eocd;
  result.comment = tail.readUInt16LE(eocd + 20);
  let total = tail.readUInt16LE(eocd + 10);
  let cdSize = tail.readUInt32LE(eocd + 12);
  let cdOffset = tail.readUInt32LE(eocd + 16);
  if (total === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) {
    const loc = eocd - 20;
    if (loc < 0 || tail.readUInt32LE(loc) !== SIG.zip64Locator) return { ...result, reason: 'ZIP64 fields without a ZIP64 locator' };
    const recordAt = Number(tail.readBigUInt64LE(loc + 8));
    const record = recordAt >= 0 && recordAt + 56 <= size ? await readAt(fd, recordAt, 56) : Buffer.alloc(0);
    if (record.length < 56 || record.readUInt32LE(0) !== SIG.zip64Eocd) return { ...result, reason: 'ZIP64 end-of-central-directory record missing' };
    total = Number(record.readBigUInt64LE(32));
    cdSize = Number(record.readBigUInt64LE(40));
    cdOffset = Number(record.readBigUInt64LE(48));
    result.zip64 = true;
  }
  if (cdSize > ZIP_LIMITS.centralDirectoryBytes) return { ...result, reason: `central directory of ${cdSize} bytes is past the ${ZIP_LIMITS.centralDirectoryBytes}-byte bound` };
  if (total > ZIP_LIMITS.entries) return { ...result, reason: `${total} entries is past the ${ZIP_LIMITS.entries}-entry bound` };
  if (cdOffset + cdSize > eocdAt) return { ...result, reason: 'central directory overlaps its end record: the file is damaged' };
  const cd = await readAt(fd, cdOffset, cdSize);
  let off = 0;
  let expanded = 0;
  const seen = new Set();
  for (let i = 0; i < total; i++) {
    if (off + 46 > cd.length || cd.readUInt32LE(off) !== SIG.central) return { ...result, reason: `central directory entry ${i} is damaged` };
    // version needed 4.5 is ZIP64: some writers put the ZIP64 field only in the local header, where readers that cannot
    // take it fail (pandoc), while the central directory sizes look ordinary
    if (cd.readUInt16LE(off + 6) >= 45) result.zip64Entries = true;
    const flags = cd.readUInt16LE(off + 8);
    const method = cd.readUInt16LE(off + 10);
    let compressed = cd.readUInt32LE(off + 20);
    let uncompressed = cd.readUInt32LE(off + 24);
    const nameLength = cd.readUInt16LE(off + 28);
    const extraLength = cd.readUInt16LE(off + 30);
    const commentLength = cd.readUInt16LE(off + 32);
    let offset = cd.readUInt32LE(off + 42);
    if (off + 46 + nameLength + extraLength > cd.length) return { ...result, reason: `central directory entry ${i} runs past the directory` };
    const rawName = cd.subarray(off + 46, off + 46 + nameLength);
    // bit 11: UTF-8; otherwise CP437, which matches ASCII for every name a document format uses
    const name = rawName.toString(flags & 0x800 ? 'utf8' : 'latin1');
    const extra = cd.subarray(off + 46 + nameLength, off + 46 + nameLength + extraLength);
    for (let e = 0; e + 4 <= extra.length;) {
      const id = extra.readUInt16LE(e);
      const len = extra.readUInt16LE(e + 2);
      if (id === 0x0001) {
        result.zip64Entries = true;
        let p = e + 4;
        const take = () => { const v = p + 8 <= e + 4 + len ? Number(extra.readBigUInt64LE(p)) : null; p += 8; return v; };
        if (uncompressed === 0xffffffff) uncompressed = take() ?? uncompressed;
        if (compressed === 0xffffffff) compressed = take() ?? compressed;
        if (offset === 0xffffffff) offset = take() ?? offset;
      }
      e += 4 + len;
    }
    if (unsafeName(name) && !result.issues.includes('unsafe_entry_name')) result.issues.push('unsafe_entry_name');
    if (seen.has(name) && !result.issues.includes('duplicate_entry_name')) result.issues.push('duplicate_entry_name');
    seen.add(name);
    if (flags & 0x1 && !result.issues.includes('encrypted_entry')) result.issues.push('encrypted_entry');
    expanded += uncompressed;
    result.entries.push({ name, method, flags, compressed, size: uncompressed, offset });
    off += 46 + nameLength + extraLength + commentLength;
  }
  if (expanded > ZIP_LIMITS.expandedBytes || (expanded > 64 * 1024 * 1024 && expanded / Math.max(1, size) > ZIP_LIMITS.ratio)) result.issues.push('expansion_bound');
  result.ok = true;
  result.mimetype = await smallEntryText(fd, size, result.entries.find((e) => e.name === 'mimetype'), 256);
  result.contentTypes = await smallEntryText(fd, size, result.entries.find((e) => e.name === '[Content_Types].xml'), ZIP_LIMITS.smallEntryBytes);
  return result;
}

/** An entry name that could leave the directory it is extracted into, or that no extractor would agree on. */
export function unsafeName(name) {
  if (!name || name.includes('\0')) return true;
  const parts = name.replaceAll('\\', '/').split('/');
  return name.startsWith('/') || name.startsWith('\\') || /^[A-Za-z]:/.test(name) || parts.includes('..');
}

async function smallEntryText(fd, size, entry, maxBytes) {
  if (!entry || entry.size > maxBytes || entry.compressed > maxBytes || entry.flags & 0x1 || (entry.method !== 0 && entry.method !== 8)) return undefined;
  const header = entry.offset + 30 <= size ? await readAt(fd, entry.offset, 30) : Buffer.alloc(0);
  if (header.length < 30 || header.readUInt32LE(0) !== SIG.local) return undefined;
  const dataAt = entry.offset + 30 + header.readUInt16LE(26) + header.readUInt16LE(28);
  if (dataAt + entry.compressed > size) return undefined;
  const data = await readAt(fd, dataAt, entry.compressed);
  try {
    const raw = entry.method === 0 ? data : zlib.inflateRawSync(data, { maxOutputLength: maxBytes });
    return raw.toString('utf8');
  } catch {
    return undefined;
  }
}

/** @typedef {{kind:'ole', ok:boolean, reason?:string, streams:string[]}} OleProbe */

export async function probeOle(fd, size) {
  const result = { kind: 'ole', ok: false, streams: [] };
  const header = await readAt(fd, 0, 512);
  if (header.length < 512) return { ...result, reason: 'compound file header is truncated' };
  const shift = header.readUInt16LE(30);
  if (shift !== 9 && shift !== 12) return { ...result, reason: `sector shift ${shift} is not 9 or 12` };
  const sector = 1 << shift;
  const fatCount = header.readUInt32LE(44);
  const dirStart = header.readUInt32LE(48);
  let difatNext = header.readUInt32LE(68);
  const difatCount = header.readUInt32LE(72);
  if (fatCount > OLE_LIMITS.fatSectors) return { ...result, reason: `${fatCount} FAT sectors is past the bound` };
  const sectorAt = (n) => (n + 1) * sector;
  const fatSectors = [];
  for (let i = 0; i < 109 && fatSectors.length < fatCount; i++) fatSectors.push(header.readUInt32LE(76 + i * 4));
  for (let d = 0; d < difatCount && fatSectors.length < fatCount && difatNext < 0xfffffffa; d++) {
    if (sectorAt(difatNext) + sector > size) return { ...result, reason: 'DIFAT sector outside the file' };
    const block = await readAt(fd, sectorAt(difatNext), sector);
    for (let i = 0; i < sector / 4 - 1 && fatSectors.length < fatCount; i++) fatSectors.push(block.readUInt32LE(i * 4));
    difatNext = block.readUInt32LE(sector - 4);
  }
  const fat = [];
  for (const s of fatSectors) {
    if (sectorAt(s) + sector > size) return { ...result, reason: 'FAT sector outside the file' };
    const block = await readAt(fd, sectorAt(s), sector);
    for (let i = 0; i < sector / 4; i++) fat.push(block.readUInt32LE(i * 4));
  }
  const seen = new Set();
  for (let s = dirStart, n = 0; s < 0xfffffffa; s = fat[s] ?? 0xfffffffe, n++) {
    if (n >= OLE_LIMITS.directorySectors || seen.has(s)) return { ...result, reason: 'directory chain loops or is past the bound' };
    seen.add(s);
    if (sectorAt(s) + sector > size) return { ...result, reason: 'directory sector outside the file' };
    const block = await readAt(fd, sectorAt(s), sector);
    for (let e = 0; e + 128 <= block.length; e += 128) {
      const type = block[e + 66];
      if (type !== 1 && type !== 2) continue; // storage or stream; root and empty entries carry no name worth knowing
      const nameBytes = Math.min(64, block.readUInt16LE(e + 64));
      const name = block.subarray(e, e + Math.max(0, nameBytes - 2)).toString('utf16le');
      if (name) result.streams.push(name);
      if (result.streams.length >= OLE_LIMITS.entries) return { ...result, reason: 'directory has more entries than the bound' };
    }
  }
  result.ok = true;
  return result;
}
