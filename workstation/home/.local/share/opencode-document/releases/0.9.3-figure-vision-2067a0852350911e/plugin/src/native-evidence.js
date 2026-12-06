// Auxiliary native PDF text stays explicitly separate from GPU OCR interpretation.
export function nativeTextEvidence(allPages, selected, maxChars) {
  let remaining = Math.max(0, maxChars);
  return (allPages ?? []).filter(p => selected.includes(p.page_idx + 1) && p.native_evidence?.markdown).map(p => {
    const e = p.native_evidence, text = String(e.markdown), excerpt = text.slice(0, remaining);
    remaining -= excerpt.length;
    return { page:p.page_idx + 1, source_kind:'native_auxiliary', engine:e.engine,
      text:excerpt, original_chars:text.length, truncated:excerpt.length < text.length,
      differs_from_ocr:p.text_sources_differ === true,
      warning:'PDF text layer may be hidden or stale; compare visible pixels when sources disagree.' };
  });
}
