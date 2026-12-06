// middle_json -> index.json: per-page block summaries for routing,
// projection and locator resolution.
//
// Block schema (mineru 4.0.7, measured):
//   {type, index, bbox?: [l,t,r,b] normalized, content: [{type, content?, ...}], level?}
//   - text-like: content: [{type:"text", content:"..."}]
//   - table:     content: [{type:"table_body", index, content:"<table>..."}]
//   - title:     doc_title / paragraph_title carry level (1/2)
//   - formula/equation (basic tier, measured 2026-09-24): content is a RAW
//     STRING of LaTeX (e.g. "\\mathsf { E } = ...") — not a span array.
export function extractBlockText(block) {
  const content = block?.content;
  if (typeof content === 'string') return content.trim();
  const parts = [];
  const walk = (items) => {
    for (const item of items ?? []) {
      if (typeof item === 'string') { parts.push(item); continue; }
      if (typeof item.content === 'string') { parts.push(item.content); continue; }
      if (Array.isArray(item.content)) walk(item.content); // e.g. image_caption spans nested in image blocks
    }
  };
  walk(content ?? []);
  return parts.join('\n').trim();
}

export function extractBlockTableHtml(block) {
  const content = block?.content;
  if (typeof content === 'string') return null; // formula/text blocks carry no table
  for (const item of content ?? []) {
    if (item && item.type === 'table_body' && typeof item.content === 'string') {
      return item.content;
    }
  }
  return null;
}

/**
 * Build the parse index from a parsed middle_json object.
 * Returns {schema, document, mineru, pages:[{page, page_idx, blocks, char_count}]}.
 */
export function buildParseIndex(middle) {
  const pages = (middle.pages ?? []).map((p) => {
    const blocks = (p.blocks ?? []).map((b) => ({
      index: b.index ?? 0,
      type: b.type ?? 'unknown',
      text: b.type === 'table' ? '' : extractBlockText(b),
      table_html: b.type === 'table' ? extractBlockTableHtml(b) : null,
      bbox: b.bbox ?? null,
      level: b.level ?? null,
    }));
    const charCount = blocks.reduce((n, b) => n + b.text.length, 0);
    return {
      page: (p.page_idx ?? 0) + 1, // 1-based UI page
      page_idx: p.page_idx ?? 0,
      blocks,
      char_count: charCount,
    };
  });
  return {
    schema: 1,
    document: {
      page_count: middle.metadata?.document?.page_count ?? pages.length,
      title: middle.metadata?.document?.title ?? null,
    },
    mineru: middle.extensions?.mineru ?? null,
    ooxml: middle.extensions?.ooxml ?? null,
    pages,
  };
}

// Compact per-page text for quality-gate heuristics (non-whitespace chars).
export function pageNonWhitespaceChars(indexPage) {
  return (indexPage?.blocks ?? [])
    .map((b) => b.text.replace(/\s+/g, ''))
    .join('')
    .length;
}
