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
//   preview   the first pages as images for models that take images.
// Nothing here blocks a write (the loss guard does that); findings are listed
// in the result so the model fixes them in its generator.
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
import { renderPdfPages } from './render.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPTS = path.join(HERE, '..', 'scripts');
const QA_TIMEOUT_MS = () => Number(process.env.OPENCODE_DOCUMENT_QA_TIMEOUT_MS) || 60_000;
export const PREVIEW_PAGES = 4;
const RENDERABLE_OFFICE = new Set(['docx', 'docm', 'pptx', 'pptm', 'xlsx', 'xlsm', 'odt', 'ods', 'odp']);

async function sandboxJson(files, commands) {
  const jobId = newJobId('doc-qa');
  const p = jobPaths(jobId);
  try {
    await mkdirp(path.join(p.work, 'in'));
    await mkdirp(path.join(p.work, 'out'));
    for (const s of ['doc_qa.py', 'ooxml_facts.py']) await fs.copyFile(path.join(SCRIPTS, s), path.join(p.work, s));
    for (const [name, src] of Object.entries(files)) {
      if (Buffer.isBuffer(src)) await fs.writeFile(path.join(p.work, 'in', name), src);
      else await fs.copyFile(src, path.join(p.work, 'in', name));
    }
    const script = commands.map(([out, cmd]) => `${cmd} > /work/out/${out} 2>/work/out/${out}.err || echo '{"error":"exit '$?'"}' > /work/out/${out}`).join('\n');
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: '/usr/bin:/bin', PYTHONDONTWRITEBYTECODE: '1' }),
      '--', 'bash', '-c', script,
    ], { timeoutMs: QA_TIMEOUT_MS() });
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

/** Render-level checks + preview pages of one written output. */
export async function layoutQa({ finalPath, ext, previewPages = PREVIEW_PAGES }) {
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
    let preview = [];
    if (previewPages > 0 && total) {
      const want = Array.from({ length: Math.min(previewPages, total) }, (_, i) => i + 1);
      const p = await openRealpath(pdfPath);
      const sha16 = crypto.createHash('sha256').update(await fs.readFile(pdfPath)).digest('hex').slice(0, 16);
      const r = await renderPdfPages({ fd: p.fd, st: p.st, sha16, pages: want });
      preview = r.images;
    }
    return { rendered_via: via, pages: total, layout: qa.layout, preview };
  } catch (e) {
    return { error: String(e?.message ?? e).slice(0, 200) };
  }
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
      ? `- **${name}: layout issues in the rendering (${lay.rendered_via})**: ${probs.join('; ')} — fix sizes/positions, re-render and check again`
      : `- ${name}: rendered ${lay.pages} page(s) via ${lay.rendered_via}: no text off the page, no overlapping text${L.text_outside_shape ? ', no text outside its box' : ''}`);
  } else if (lay?.unavailable || lay?.error || L?.error) {
    out.push(`- ${name}: rendered checks not run (${lay?.unavailable ?? lay?.error ?? L?.error})`);
  }
  return out;
}
