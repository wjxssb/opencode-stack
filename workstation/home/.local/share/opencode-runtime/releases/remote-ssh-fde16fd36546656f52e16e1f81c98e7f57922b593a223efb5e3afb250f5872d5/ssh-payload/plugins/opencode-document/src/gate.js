// Deterministic per-page quality gate (plan §4.3). Pure functions, no I/O,
// no model. Every threshold is a single named constant; Phase 7 calibrates
// them against fixtures and the record goes to QUALIFICATION.md.
//
// Signals:
//   needs_ocr      flash page non-whitespace chars < 16 AND poppler text-layer
//                  chars < 16 AND (image coverage >= 30% OR >= 1 image).
//   corrupted_text page has >= 50 chars AND (U+FFFD + PUA U+E000–F8FF +
//                  "(cid:N)" + control chars) occupy >= 20%.
//   flash_failed   document-level: rc != 0, middle_json missing/malformed, or
//                  parsed page count != pdfinfo page count.
//
// Explicitly NOT triggered (by construction): blank pages (no text and no
// images), low-text slides/tables/forms (any text-layer chars >= 16), short
// documents.
export const GATE = {
  minChars: 16,
  corruptedMinChars: 50,
  corruptedRatio: 0.2,
  minImageCoverage: 0.30,
  basicAcceptChars: 16,
  // S2-rework (G1/G2): density = max(flash, poppler)/pageArea; the trigger
  // also requires a large image. Derived from samples: watermark trap
  // 6.2e-5, chart-only 2e-6, sparsest legitimate page 4.5e-4 → threshold
  // 2e-4 sits ~3× above the trap and ~2× below the sparsest legit page.
  imageDominantMinCoverage: 0.5,
  imageDominantCharsPerArea: 2e-4,
};

export function nonWhitespaceCount(text) {
  if (!text) return 0;
  return text.replace(/\s+/g, '').length;
}

const CID_RE = /\(cid:\d+\)/g;

// Fraction of code points that are garbage: U+FFFD, PUA, (cid:N) runs, C0
// control chars (tab/newline/CR excluded).
export function garbageRatio(text) {
  if (!text) return 0;
  const cps = [...text];
  if (!cps.length) return 0;
  let bad = 0;
  for (const ch of cps) {
    const cp = ch.codePointAt(0);
    if (cp === 0xfffd) bad++;
    else if (cp >= 0xe000 && cp <= 0xf8ff) bad++;
    else if (cp < 0x20 && cp !== 0x09 && cp !== 0x0a && cp !== 0x0d) bad++;
  }
  bad += (text.match(CID_RE) ?? []).length;
  return bad / cps.length;
}

/**
 * Gate one flash page.
 * @param {object} a
 * @param {string} a.text        decoded flash text of the page (joined blocks)
 * @param {number} a.popplerChars  non-whitespace chars from the poppler precheck
 * @param {number} a.imageCount     images on the page (precheck)
 * @param {number} a.imageCoverage  fraction of page area covered (0..1)
 * @returns {{pass: boolean, reasons: string[], signals: object}}
 */
export function gateFlashPage({ text, popplerChars, imageCount, imageCoverage, imageCoverageUnknown, pageArea }) {
  const flashChars = nonWhitespaceCount(text);
  const coverageKnown = imageCoverage != null;
  const reasons = [];
  if (
    flashChars < GATE.minChars &&
    (popplerChars ?? 0) < GATE.minChars &&
    (coverageKnown ? imageCoverage >= GATE.minImageCoverage : (imageCount ?? 0) >= 1)
  ) {
    reasons.push('needs_ocr');
  }
  // S2-rework (G1/G2, 2026-09-25): flash and poppler read the SAME text
  // layer — summing double-counts. Density = max(flash, poppler)/pageArea.
  // Measured (chars/pt²): watermark trap max(31,31)=31 → 6.2e-5; chart-only
  // max(1,1)=1 → 2e-6; generated normal 225 → 4.5e-4; sparsest real text
  // page (MT_Discontinuities) ≈ 383 → 7.7e-4. Threshold 2e-4 sits ~3× above
  // the trap and ~2× below the sparsest legitimate page.
  // Trigger (G2) requires a LARGE image (coverage ≥ 0.5) AND sparse
  // density; a small logo (placed ≪ page) stays under the coverage line.
  // When coverage is unavailable (undefined/0) the rule does NOT trigger —
  // fail-open to flash, recorded as a warning by the router.
  const densityChars = Math.max(flashChars, popplerChars ?? 0);
  const charsPerArea = pageArea > 0 ? densityChars / pageArea : null;
  if (
    coverageKnown &&
    (imageCount ?? 0) >= 1 &&
    imageCoverage >= GATE.imageDominantMinCoverage &&
    charsPerArea !== null &&
    charsPerArea < GATE.imageDominantCharsPerArea
  ) {
    reasons.push('image_dominant');
  }
  if (flashChars >= GATE.corruptedMinChars && garbageRatio(text) >= GATE.corruptedRatio) {
    reasons.push('corrupted_text');
  }
  return {
    pass: reasons.length === 0,
    reasons,
    signals: { flashChars, popplerChars, imageCount, imageCoverage, pageArea, charsPerArea: charsPerArea === null ? null : +charsPerArea.toFixed(7) },
  };
}

/**
 * Document-level flash failure check.
 * requestedCount: number of pages requested (null for full-document parse).
 */
export function flashDocumentLevelFailure({ exitCode, middleJsonOk, pdfinfoPages, middlePageCount, middlePagesLength, requestedCount }) {
  if (exitCode != null && exitCode !== 0) return `flash_failed_rc${exitCode}`;
  if (middleJsonOk === false) return 'flash_failed_output';
  if (requestedCount != null) {
    if (middlePagesLength != null && middlePagesLength !== requestedCount) return 'flash_failed_pagecount';
  } else if (pdfinfoPages != null && middlePageCount != null && pdfinfoPages !== middlePageCount) {
    return 'flash_failed_pagecount';
  }
  return null;
}

// basic acceptance: chars >= 16 OR block count >= 1, else requires_visual_fallback
export function acceptBasicPage({ basicChars, blockCount }) {
  return (basicChars ?? 0) >= GATE.basicAcceptChars || (blockCount ?? 0) >= 1;
}
