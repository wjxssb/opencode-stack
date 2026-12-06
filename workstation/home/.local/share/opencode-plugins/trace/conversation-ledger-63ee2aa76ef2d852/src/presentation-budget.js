// A bound on the model-visible tool text, not a provider usage measurement or
// a whole-request bound. Byte-level BPE starts from bytes and merges them, so
// it cannot produce more tokens than the bytes of its normalized text. Cover
// the NFC/NFKC normalizers used by the host's supported offline tokenizers.
// The audited 8 KiB bound split useful source/search pages into extra calls.
// 16 KiB kept the same evidence together while still bounding dense/binary
// results below the old 24 KiB presentation ceiling.
export const PRESENTATION_TOKEN_UPPER_BOUND = 16384;
export const presentationTokenUpperBound = text => Math.max(
  Buffer.byteLength(text, 'utf8'),
  Buffer.byteLength(text.normalize('NFC'), 'utf8'),
  Buffer.byteLength(text.normalize('NFKC'), 'utf8'),
);

// Keep Store.expand's dual-encoding contract. Only the model presentation
// selects one reversible representation; metadata.raw and CAS retain both.
export function pagePresentation(value, encoding = 'auto') {
  if (!['auto', 'utf8', 'base64'].includes(encoding)) throw new Error('Invalid expansion encoding');
  if (value?.metadata_only || typeof value?.exact_base64 !== 'string') return value;
  // A page overlapping inline media shows its text with numbered markers instead of base64 payloads.
  if (value.media_elided && encoding !== 'base64') {
    const { exact_utf8: _u, exact_base64: _b, media_elided, ...metadata } = value;
    return { ...metadata, encoding: 'utf8_media_elided', text: media_elided.text, elided_media: media_elided.media,
      encoding_reason: 'inline media payloads are replaced by markers; offsets and next_offset still count the stored bytes; encoding:"base64" returns them exactly' };
  }
  const bytes = Buffer.from(value.exact_base64, 'base64');
  const exact = typeof value.exact_utf8 === 'string' && Buffer.from(value.exact_utf8, 'utf8').equals(bytes);
  const text = exact && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/u.test(value.exact_utf8);
  const selected = encoding === 'base64' || !exact || (encoding === 'auto' && !text) ? 'base64' : 'utf8';
  const { exact_utf8, exact_base64, ...metadata } = value;
  return { ...metadata, encoding: selected,
    ...(selected === 'utf8' ? { exact_utf8 } : { exact_base64 }),
    ...(encoding !== 'base64' && selected === 'base64'
      ? { encoding_reason: exact ? 'binary_control_bytes' : 'page_is_not_lossless_utf8' } : {}),
  };
}

// A presentation budget may shorten a requested page. The next offset always
// follows the bytes actually returned, including a split UTF-8 code point.
// Never advance to the originally requested end and silently skip a suffix.
export function shortenPage(value, length) {
  const bytes = Buffer.from(value.exact_base64, 'base64').subarray(0, length);
  return { ...value, requested_limit: value.requested_limit ?? value.limit,
    limit: bytes.length, returned_bytes: bytes.length,
    next_offset: value.offset + bytes.length < value.total_bytes ? value.offset + bytes.length : null,
    exact_utf8: bytes.toString('utf8'), exact_base64: bytes.toString('base64'),
    page_limited_by: 'presentation_token_upper_bound',
  };
}
