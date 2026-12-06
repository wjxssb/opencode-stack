// document_author output QA (v3) — the checks Claude's Office skills ask the
// model to run by hand (validate.py, redline --author, recalc, render and
// look), done by the tool on every output and reported as facts:
//   package   OOXML integrity (scripts/doc_qa.py validate): parts without a
//             content type, broken relationships, malformed XML, chart axis
//             ids PowerPoint/Excel reject, dangling comment/footnote/numbering
//             references, bad shared-string indexes, duplicate sheet names;
//   redline   docx edited from a clean same-format input and carrying tracked
//             changes: rejecting them must give back the input text, so an
//             edit made without <w:ins>/<w:del> is named;
//   xlsx      functions LibreOffice cannot compute here, post-2007 functions
//             without the _xlfn. prefix (#NAME? in Excel), external refs;
//   layout    the rendered PDF (LibreOffice for Office files): text beyond the
//             page, words drawn over words, pptx text outside its shape;
//   whitespace low-resolution complete-page pixels, including images: large
//             blank bands warrant review; never an aesthetic pass/fail;
//   preview   every page, in order, as whole-page images for models that take
//             images, within the call's image budget; the pages that do not
//             fit are named with the calls that show them.
// Nothing here blocks a write (the loss guard does that); findings are listed
// in the result so the model fixes them in its generator.
import { LO_SOURCE_EXTS } from './formats.js';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { jobPaths } from './paths.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { runChild, mkdirp, newJobId } from './util.js';
import { cleanupJob } from './runner.js';
import { officeToPdf, libreOffice, pdfPageCount } from './convert.js';
import { openRealpath } from './open.js';
import { renderPdfPages, imageLimits, RENDER_MAX_PAGES } from './render.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPTS = path.join(HERE, '..', 'scripts');
const QA_TIMEOUT_MS = () => Number(process.env.OPENCODE_DOCUMENT_QA_TIMEOUT_MS) || 60_000;
const PIXEL_PDF_MAX_BYTES = 64 * 1024 * 1024;
// Every output LibreOffice can render for checks (formats.js): .doc, .rtf and templates too, not only OOXML and ODF
const RENDERABLE_OFFICE = new Set([...LO_SOURCE_EXTS].filter((e) => !['svg', 'odg', 'otg', 'fodg', 'vsd', 'vsdx', 'vsdm', 'vst', 'vstx'].includes(e)));

async function sandboxJson(files, commands, { scripts = ['doc_qa.py', 'ooxml_facts.py'], timeoutMs = QA_TIMEOUT_MS() } = {}) {
  const jobId = newJobId('doc-qa');
  const p = jobPaths(jobId);
  try {
    await mkdirp(path.join(p.work, 'in'));
    await mkdirp(path.join(p.work, 'out'));
    for (const s of scripts) await fs.copyFile(path.join(SCRIPTS, s), path.join(p.work, s));
    for (const [name, src] of Object.entries(files)) {
      if (Buffer.isBuffer(src)) await fs.writeFile(path.join(p.work, 'in', name), src);
      else await fs.copyFile(src, path.join(p.work, 'in', name));
    }
    const script = commands.map(([out, cmd]) => `${cmd} > /work/out/${out} 2>/work/out/${out}.err || echo '{"error":"exit '$?'"}' > /work/out/${out}`).join('\n');
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: '/usr/bin:/bin', PYTHONDONTWRITEBYTECODE: '1' }),
      '--', 'bash', '-c', script,
    ], { timeoutMs });
    const out = {};
    for (const [name] of commands) {
      try {
        out[name.replace(/\.json$/, '')] = JSON.parse(await fs.readFile(path.join(p.work, 'out', name), 'utf8'));
      } catch {
        const err = await fs.readFile(path.join(p.work, 'out', `${name}.err`), 'utf8').catch(() => '');
        out[name.replace(/\.json$/, '')] = { error: r.timedOut ? 'timeout' : (err.trim().split('\n').pop() || 'no result').slice(0, 200) };
      }
    }
    return out;
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

const PY = '/usr/bin/python3 /work/doc_qa.py';

export async function verifyLayout(pdfPath, contract) {
  const st = await fs.stat(pdfPath);
  if (!st.isFile() || st.size > PIXEL_PDF_MAX_BYTES) return { status: 'NOT_MEASURED', reason: 'PDF_SIZE_OR_TYPE_LIMIT', visual_review: 'NOT_PERFORMED' };
  const qa = await sandboxJson({ 'r.pdf': pdfPath, 'contract.json': Buffer.from(JSON.stringify(contract)) }, [
    ['layout_contract.json', '/usr/bin/python3 /work/verify_layout.py /work/in/r.pdf /work/in/contract.json'],
  ], { scripts: ['verify_layout.py', 'page_whitespace_advisory.py'], timeoutMs: 90_000 });
  const result = qa.layout_contract;
  if (result?.schema !== 'opencode.document.layout-contract/v1') {
    return { status: 'NOT_MEASURED', reason: result?.error ?? 'INVALID_MEASUREMENT_RESULT', visual_review: 'NOT_PERFORMED' };
  }
  return result;
}

// An independent advisory failure must not discard the existing geometry QA.
export async function pixelAdvisory(pdfPath, total, pages = null) {
  const unreviewed = (reason) => ({ status: 'NOT_REVIEWED', visualReview: 'NOT_PERFORMED', reason });
  if (!Number.isSafeInteger(total) || total < 1 || total > 1_000_000) return unreviewed('PAGE_COUNT_UNAVAILABLE');
  if (pages !== null && (!Array.isArray(pages) || !pages.length || pages.length > 20 || pages.some(p => !Number.isSafeInteger(p) || p < 1 || p > total))) return unreviewed('INVALID_PAGE_SELECTION');
  try {
    const st = await fs.stat(pdfPath);
    if (!st.isFile() || st.size > PIXEL_PDF_MAX_BYTES) return unreviewed('PDF_SIZE_OR_TYPE_LIMIT');
    const qa = await sandboxJson({ 'r.pdf': pdfPath }, [
      ['pixel_advisory.json', `/usr/bin/python3 /work/page_whitespace_advisory.py /work/in/r.pdf ${total}${pages ? ' '+pages.join(',') : ''}`],
    ], { scripts: ['page_whitespace_advisory.py'], timeoutMs: 25_000 });
    const result = qa.pixel_advisory;
    if (result?.schema !== 'opencode.document.pixel-whitespace-advisory/v1') return unreviewed(result?.error ? 'ADVISORY_EXECUTION_UNAVAILABLE' : 'INVALID_ADVISORY_RESULT');
    return result;
  } catch {
    return unreviewed('ADVISORY_EXECUTION_UNAVAILABLE');
  }
}

/** Byte-level checks of one output (before it is written). */
export async function packageQa({ buf, ext, baselineBuf = null }) {
  const x = ext.toLowerCase();
  if (!['docx', 'docm', 'pptx', 'pptm', 'xlsx', 'xlsm'].includes(x)) return null;
  const files = { [`out.${x}`]: buf };
  const cmds = [['validate.json', `${PY} validate /work/in/out.${x}`]];
  if ((x === 'docx' || x === 'docm') && baselineBuf) {
    files[`base.${x}`] = baselineBuf;
    cmds.push(['redline.json', `${PY} redline /work/in/base.${x} /work/in/out.${x}`]);
  }
  if (x === 'xlsx' || x === 'xlsm') cmds.push(['xlsx_lint.json', `${PY} xlsx-lint /work/in/out.${x}`]);
  try {
    return await sandboxJson(files, cmds);
  } catch (e) {
    return { error: String(e?.message ?? e).slice(0, 200) };
  }
}

/**
 * Render-level checks + preview pages of one written output.
 * @param {object} a {finalPath, ext, preview: null (no page images) or {budgetBytes, limits}: whole-page images of every
 *   page in order, within the calling model's limits, until `budgetBytes` is spent; `preview_omitted` lists the rest}
 */
export async function layoutQa({ finalPath, ext, preview = null }) {
  const x = ext.toLowerCase();
  let pdfPath = null;
  let via = null;
  try {
    if (x === 'pdf') { pdfPath = finalPath; via = 'pdf'; }
    else if (RENDERABLE_OFFICE.has(x)) {
      const lo = await libreOffice();
      if (!lo.available) return { unavailable: 'LibreOffice not installed — no rendered checks' };
      const o = await openRealpath(finalPath);
      const conv = await officeToPdf({ fd: o.fd, ext: x });
      pdfPath = conv.pdfPath;
      via = `LibreOffice ${conv.version}`;
    } else return null;
    const files = { 'r.pdf': pdfPath };
    const cmds = [];
    const pre = [];
    if (x === 'pptx' || x === 'pptm') {
      files[`src.${x}`] = finalPath;
      pre.push(`${PY} pptx-boxes /work/in/src.${x} > /work/out/boxes.json`);
    }
    cmds.push(['layout.json', `${pre.length ? `${pre.join(' && ')} && ` : ''}pdftotext -bbox-layout /work/in/r.pdf /work/out/r.html && ${PY} layout /work/out/r.html${pre.length ? ' /work/out/boxes.json' : ''}`]);
    const qa = await sandboxJson(files, cmds);
    const total = await pdfPageCount(pdfPath);
    const whitespace = await pixelAdvisory(pdfPath, total);
    const shown = preview && total ? await previewPagesOf(pdfPath, total, preview) : [];
    const omitted = preview && total ? Array.from({ length: total - shown.length }, (_, i) => shown.length + i + 1) : [];
    const rawGeometry = qa.layout;
    const geometry = rawGeometry && typeof rawGeometry === 'object' && !Array.isArray(rawGeometry)
      ? { ...rawGeometry } : { error: 'GEOMETRY_RESULT_MISSING' };
    if (!geometry.error && (!Number.isInteger(geometry.pages) || geometry.pages < 0
      || !Array.isArray(geometry.off_page) || !Array.isArray(geometry.overlapping_text))) {
      geometry.error = 'GEOMETRY_RESULT_INVALID';
    }
    // execAuthor keeps l.layout, not arbitrary top-level layoutQa fields.
    // Preserve a geometry error while carrying this independent advisory.
    return { rendered_via: via, pages: total, layout: { ...geometry,
      pixel_whitespace_advisory: whitespace,
      visual_review: { status: 'NOT_PERFORMED', scope: 'GEOMETRY_CHECKS_AND_PIXEL_ADVISORIES_ONLY', preview_pages: shown.map((image) => image.page) } },
    preview: shown, preview_omitted: omitted };
  } catch (e) {
    return { error: String(e?.message ?? e).slice(0, 200) };
  }
}

/**
 * Whole-page images of pages 1, 2, … of a rendered output while they fit `budgetBytes`: a prefix, so what is left out
 * is one range. Each batch is about what the rest of the budget holds at the pages' average size, so a long document
 * is not drawn past the budget. The DPI is the tool's choice here: a page over the per-image budget is drawn smaller.
 */
async function previewPagesOf(pdfPath, total, { budgetBytes, limits = imageLimits() }) {
  const shown = [];
  let left = budgetBytes;
  const sha16 = crypto.createHash('sha256').update(await fs.readFile(pdfPath)).digest('hex').slice(0, 16);
  while (shown.length < total && left > 0) {
    const used = budgetBytes - left;
    const first = shown.length + 1;
    const n = Math.min(RENDER_MAX_PAGES, total - shown.length, shown.length ? Math.ceil(left / (used / shown.length)) + 1 : RENDER_MAX_PAGES);
    const p = await openRealpath(pdfPath);
    let r;
    try {
      r = await renderPdfPages({ fd: p.fd, st: p.st, sha16, pages: Array.from({ length: n }, (_, i) => first + i), limits, fitBytes: true });
    } catch (e) {
      // a page that fits the image budget at no DPI ends the preview there; it is listed with the rest left out
      if (e?.code === 'TOO_LARGE') return shown;
      throw e;
    }
    for (const im of r.images) {
      if (im.bytes > left) return shown;
      shown.push(im);
      left -= im.bytes;
    }
  }
  return shown;
}

/** Markdown lines for one output's findings. */
export function qaLines(name, pkg, lay) {
  const out = [];
  const v = pkg?.validate;
  if (v?.errors?.length) out.push(`- **${name}: package errors — Office may refuse or repair the file**: ${v.errors.slice(0, 6).join('; ')}${v.errors.length > 6 ? ` … (${v.errors.length})` : ''}`);
  else if (v && !v.error) out.push(`- ${name}: package valid (${v.parts} parts)${v.warnings?.length ? ` · warnings: ${v.warnings.slice(0, 3).join('; ')}` : ''}`);
  const rl = pkg?.redline;
  if (rl?.checked && rl.ok) out.push(`- ${name}: redline complete — every change is tracked (${rl.revisions} revision(s) by ${rl.authors.join(', ') || 'unknown'})`);
  else if (rl?.checked) out.push(`- **${name}: untracked edits** (text changed without <w:ins>/<w:del>; rejecting all changes does not restore the input): ${rl.untracked.slice(0, 4).map((u) => `"${u.baseline.join(' / ')}" → "${u.output_with_changes_rejected.join(' / ')}"`).join('; ')}`);
  const xl = pkg?.xlsx_lint;
  if (xl?.bare_new_functions?.length) out.push(`- **${name}: ${xl.bare_new_functions.length} formula(s) use newer functions without the _xlfn. prefix → #NAME? in Excel**: ${xl.bare_new_functions.slice(0, 5).map((f) => `${f.cell} ${f.function} (write _xlfn.${f.function})`).join('; ')}`);
  if (xl?.not_computable_here?.length) out.push(`- ${name}: ${xl.not_computable_here.length} formula(s) use functions this LibreOffice cannot compute (${[...new Set(xl.not_computable_here.map((f) => f.function))].join(', ')}) — not verified by the formula check; dynamic-array results need Excel's spill metadata (openpyxl writes none): prefer INDEX/MATCH, SUMIFS, or compute in python`);
  if (xl?.external_references?.length) out.push(`- ${name}: ${xl.external_references.length} formula(s) reference other workbooks (${xl.external_references.slice(0, 3).map((f) => f.cell).join(', ')}) — their values are only the cached ones`);
  const L = lay?.layout;
  if (L && !L.error) {
    const probs = [];
    if (L.off_page?.length) probs.push(`text beyond the page edge on page(s) ${[...new Set(L.off_page.map((i) => i.page))].join(',')}`);
    if (L.overlapping_text?.length) probs.push(`words drawn over other words on page(s) ${[...new Set(L.overlapping_text.map((i) => i.page))].join(',')} (e.g. "${L.overlapping_text[0].a}" × "${L.overlapping_text[0].b}")`);
    if (L.text_outside_shape?.length) probs.push(`text outside its text box (overflow) on slide(s) ${[...new Set(L.text_outside_shape.map((i) => i.page))].join(',')} (e.g. "${L.text_outside_shape[0].text}")`);
    out.push(probs.length
      ? `- **${name}: geometry issues in the rendering (${lay.rendered_via})**: ${probs.join('; ')} — fix sizes/positions, re-render and check again`
      : `- ${name}: geometry checks only (${lay.pages} rendered page(s) via ${lay.rendered_via}): no text off the page, no overlapping text${L.text_outside_shape ? ', no text outside its box' : ''}; this is not a complete visual review`);
  } else if (lay?.unavailable || lay?.error || L?.error) {
    out.push(`- ${name}: rendered checks not run (${lay?.unavailable ?? lay?.error ?? L?.error})`);
  }
  const B = lay?.layout?.page_boundary_advisory;
  if (B?.status === 'ADVISORY_AVAILABLE') {
    const suggested = (B.pairs ?? []).filter(pair => pair.reviewSuggested).slice(0, 3);
    for (const pair of suggested) {
      const tail = pair.tail?.map(line => line.text).join(' / ') ?? '';
      const head = pair.head?.map(line => line.text).join(' / ') ?? '';
      out.push(`- ${name}: page-boundary review ${pair.fromPage}→${pair.toPage}: page tail ${JSON.stringify(tail)}; next-page head ${JSON.stringify(head)}. Check the adjacent page images and paragraph flow; this is geometric text context, not a proven defect or visual PASS.`);
    }
    if (B.unreviewedPairs) out.push(`- ${name}: ${B.unreviewedPairs} further page boundaries NOT_REVIEWED by this bounded advisory; inspect requested page ranges separately.`);
  }
  const W = lay?.layout?.pixel_whitespace_advisory;
  if (W?.status === 'ADVISORY_AVAILABLE') {
    const pages = W.reviewSuggestedPages ?? [];
    out.push(`- ${name}: pixel whitespace advisory scanned ${W.pages?.length ?? 0}/${lay.pages} page(s), including images${pages.length ? `; review large blank areas on page(s) ${pages.join(', ')}` : '; no large gaps observed at this resolution'} — advisory only; covers, image pages or intentional breaks may explain whitespace. Check page images and paragraph flow; visual review is NOT_PERFORMED.`);
    if (W.unreviewed?.length) out.push(`- ${name}: pixel advisory NOT_REVIEWED on page range(s) ${W.unreviewed.map((r) => r.first === r.last ? String(r.first) : `${r.first}-${r.last}`).join(', ')} (page/time/render limits)`);
  } else if (lay) {
    out.push(`- ${name}: pixel whitespace advisory NOT_REVIEWED (${W?.reason ?? 'unavailable'}); visual review is NOT_PERFORMED`);
  }
  return out;
}
