// Image-coverage signals from `pdfimages -list` rows (shared by the poppler
// page store and the tests).

export function detectPdfimagesPageBase(rows, pageCount) {
  const maxPg = rows.reduce((n, r) => Math.max(n, r.page), 0);
  const firstPg = rows.length ? rows[0].page : 0;
  if (maxPg === pageCount) return 1;
  if (maxPg === pageCount - 1) return firstPg === 0 ? 0 : 1;
  return 1;
}

// S2-C1: real displayed-area coverage. pdfimages -list reports each image's
// pixel size AND its placed resolution (x-ppi/y-ppi), so the on-page area is
// (w/xppi*72) x (h/yppi*72) pt². Images without a usable ppi make the page's
// coverage UNKNOWN (null — not 0, not pixels); the gate fails open for those
// pages and the router records a warning.
export function imageCoveragePerPage(rows, pages, areas) {
  const byPage = new Map();
  const unknownPages = [];
  for (const r of rows) {
    const pg = r.page;
    const e = byPage.get(pg) ?? { count: 0, area_pt2: 0, unknown: false };
    e.count += 1;
    if (r.xppi > 0 && r.yppi > 0) {
      e.area_pt2 += (r.w / r.xppi * 72) * (r.h / r.yppi * 72);
    } else {
      e.unknown = true;
      if (!unknownPages.includes(pg)) unknownPages.push(pg);
    }
    byPage.set(pg, e);
  }
  const perPage = {};
  // pages: a page count (1..n) or an explicit list of 1-based pages
  const list = Array.isArray(pages) ? pages : Array.from({ length: pages }, (_, k) => k + 1);
  for (const i of list) {
    const e = byPage.get(i) ?? { count: 0, area_pt2: 0, unknown: false };
    const area = areas[i] ?? null;
    perPage[i] = {
      images: e.count,
      image_coverage: e.unknown || !area ? null : Math.min(1, e.area_pt2 / area),
      image_area_pt2: +e.area_pt2.toFixed(1),
      image_coverage_unknown: e.unknown,
    };
  }
  return { perPage, unknownPages };
}
