// A note's strings are the model's typing, and they are stored and replayed. A long hex run or hash-named path it
// retyped becomes the host's short handle when the host can tell what it names, and one found verbatim in what the note
// cites stands. In a world fact any other is marked and the fact is not verified; in other text only what the host owns
// is judged (a handle, a media file), the way core's verifiedReferences leaves a commit or a digest of something else
// alone (2026-11-05: a summary lost ten characters from the middle of a hash and still read as fine).
import { archivedNames } from './media-files.js';
import { elide, shortRef } from './working-ledger.js';
import { stable } from './util.js';

const MARK = ' [unverified]';
const MEDIA_FILE = /\.(?:png|jpe?g|webp|gif|bmp|avif|tiff?|svg|mp4|m4v|mov|mkv|webm|avi|mp3|wav|flac|ogg|oga|opus|m4a|aac|pdf)$/;
const HOST_NAMED = /^(?:evidence[_:]|media:|pending:)/;
const CITED_ITEM_BYTES = 8 * 1024 * 1024;
const PATH = String.raw`(?:(?<![\p{L}\p{N}_.~\/+@:-])(?:file:\/\/)?[\p{L}\p{N}_.~\/+@-]*\/)?`;
const IDENTIFIER = new RegExp(PATH + String.raw`\b(?:(evidence:|media:)([a-f0-9]{12,})|(evidence_|sha256[:=]|pending:|[a-z0-9_]+_)?([a-fA-F0-9]{24,}))\b(?:\.[a-z0-9]{2,8}\b)?`, 'gu');

/** `citations`: the refs the checked text stands on. `resolution` collects what changed, for the note's result. */
export function identifierCheck(db, citations, resolution) {
  let names, cited;
  const archive = async () => names ??= await archivedNames().catch(() => []);
  const handle = async hex => {
    const all = await archive(), typed = all.filter(name => name.startsWith(hex));
    // A mangled hash still finds its file by its first characters, the way core's verifiedReferences does.
    const found = typed.length ? typed : all.filter(name => name.startsWith(hex.slice(0, 12)));
    if (found.length !== 1) return null;
    const sha = found[0].split('.')[0];
    return all.filter(name => name.startsWith(sha.slice(0, 12))).length > 1 ? `media:${sha}` : `media:${sha.slice(0, 12)}`;
  };
  const stored = hex => {
    for (const ref of [`evidence_${hex}`, `evidence:${hex}`, `evidence:${hex.slice(0, 12)}`]) {
      try { return shortRef(db.evidenceItem(ref).ref); } catch { /* the next, looser form */ }
    }
    return null;
  };
  const citedBytes = () => cited ??= (async () => {
    const parts = [];
    const item = async ref => {
      try { if (db.evidenceItem(ref).size <= CITED_ITEM_BYTES) parts.push(await db.evidenceBytes(ref)); } catch { /* unreadable evidence proves nothing */ }
    };
    for (const ref of citations) {
      if (/^evidence[_:]/.test(ref)) { await item(ref); continue; }
      const record = /^[rc][1-9]\d*$/.test(ref) ? db.find({ ref }) : null;
      if (!record) continue;
      parts.push(Buffer.from(stable(record)));
      for (const { ref: held } of record.evidence_refs ?? []) if (held?.startsWith('evidence_')) await item(held);
    }
    return parts;
  })();
  const resolve = async ([token, shortKind, shortHex, prefix, longHex]) => {
    const hex = (shortHex ?? longHex).toLowerCase();
    if (shortKind === 'media:') return handle(hex);
    if (shortKind === 'evidence:' || prefix === 'evidence_') return stored(hex);
    if (prefix === 'pending:') return db.call(hex) ? token : null;
    if (!prefix || prefix.startsWith('sha256')) {
      const named = await handle(hex) ?? stored(hex);
      if (named) return named;
    }
    return (await citedBytes()).some(part => part.includes(hex) || part.includes(longHex ?? shortHex)) ? token : null;
  };
  return {
    /** The text with its identifiers resolved, and how many could not be. `strict` judges every one; a key stays unmarked. */
    async text(value, { strict = false, mark = true } = {}) {
      if (typeof value !== 'string') return { text: value, unverified: 0 };
      let out = '', at = 0, unverified = 0;
      for (const match of value.matchAll(IDENTIFIER)) {
        const end = match.index + match[0].length, marked = value.startsWith(MARK, end);
        out += value.slice(at, match.index);
        at = marked ? end + MARK.length : end;
        const to = await resolve(match);
        if (to !== null) {
          out += to;
          if (to !== match[0] && resolution.length < 8) resolution.push({ from: elide(match[0], 24), to });
          continue;
        }
        if (!strict && !HOST_NAMED.test(match[1] ?? match[3] ?? '') && !MEDIA_FILE.test(match[0])) { out += match[0] + (marked ? MARK : ''); continue; }
        unverified++;
        out += match[0] + (mark || marked ? MARK : '');
        if (resolution.length < 8) resolution.push({ unverified: elide(match[0], 24) });
      }
      return { text: out + value.slice(at), unverified };
    },
  };
}
