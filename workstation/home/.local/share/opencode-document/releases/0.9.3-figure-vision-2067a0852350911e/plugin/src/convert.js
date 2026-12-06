// Office -> PDF conversion with headless LibreOffice (R-opt E3), used for
// page images of docx/pptx/xlsx/odt/odp/ods/doc/ppt/xls/rtf documents — the
// visual channel Claude's Office tooling gets from the same converter.
//
// Runs inside the read-side bwrap sandbox (no network, no GPU devices,
// cleared env); the LibreOffice user profile lives in the job scratch, so
// nothing persists between conversions. Results are content-addressed:
// renders/<sha16>-lo<version>.pdf. When LibreOffice is not installed the
// feature reports OFFICE_RENDER_UNAVAILABLE (a structured, non-retryable
// error) and everything else keeps working.
import fs from 'node:fs/promises';
import path from 'node:path';
import { jobPaths, VENV } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { RENDER_DIR } from './render.js';
import { runChild, mkdirp, atomicWriteFile, newJobId, DocError, checkCancelled } from './util.js';

// The canonical formats LibreOffice renders (formats.js)
export { OFFICE_CANONICAL as OFFICE_FORMATS } from './formats.js';
const SOFFICE_CANDIDATES = ['/usr/lib/libreoffice/program/soffice', '/usr/bin/soffice'];
const CONVERT_TIMEOUT_MS = () => Number(process.env.OPENCODE_DOCUMENT_OFFICE_TIMEOUT_MS) || 120_000;

// A positive probe is kept for the process lifetime; a negative one expires
// after 60 s so installing LibreOffice later takes effect without a restart.
let probe = null; // {available, path, version, at}
const NEGATIVE_TTL_MS = 60_000;
export async function libreOffice({ refresh = false, signal } = {}) {
  checkCancelled(signal);
  if (probe && !refresh && (probe.available || Date.now() - probe.at < NEGATIVE_TTL_MS)) return probe;
  for (const p of SOFFICE_CANDIDATES) {
    try { await fs.access(p); } catch { continue; }
    const v = await runChild(p, ['--version'], { timeoutMs: 30_000, signal });
    const m = /LibreOffice\s+([\d.]+)/.exec(v.stdout ?? '');
    if (v.code === 0 && m) {
      probe = { available: true, path: p, version: m[1], at: Date.now() };
      return probe;
    }
  }
  probe = { available: false, path: null, version: null, at: Date.now() };
  return probe;
}

/**
 * Convert an Office document to PDF (cached by source content).
 * @param {object} a {fd (FileHandle, consumed), ext}
 * @returns {{pdfPath, sha256, cached, version}}
 */
export async function officeToPdf({ fd, ext, signal }) {
  const jobId = newJobId('doc-lo');
  const p = jobPaths(jobId);
  try {
    const lo = await libreOffice({ signal });
    if (!lo.available) throw new DocError('OFFICE_RENDER_UNAVAILABLE', 'page images of Office documents need LibreOffice (headless) — not installed; the text/structure tools still work');
    const info = await stageInput(jobId, fd, `.${ext}`);
    const sha16 = info.sha256.slice(0, 16);
    const target = path.join(RENDER_DIR, `${sha16}-lo${lo.version}.pdf`);
    try {
      const st = await fs.stat(target);
      if (st.size > 0) return { pdfPath: target, sha256: info.sha256, cached: true, version: lo.version };
    } catch { /* not cached */ }
    await mkdirp(path.join(p.work, 'out'));
    await mkdirp(path.join(p.work, 'lo-profile'));
    const args = [
      ...baseBwrapArgs(),
      '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', SAL_USE_VCLPLUGIN: 'svp', PATH: '/usr/bin:/bin' }),
      '--', lo.path,
      '--headless', '--norestore', '--nolockcheck', '--nodefault', '--nologo',
      '-env:UserInstallation=file:///work/lo-profile',
      '--convert-to', 'pdf', '--outdir', '/work/out', `/work/in/input.${ext}`,
    ];
    const r = await runChild('bwrap', args, { timeoutMs: CONVERT_TIMEOUT_MS(), signal });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.timedOut) throw new DocError('TIMEOUT', `LibreOffice conversion exceeded ${CONVERT_TIMEOUT_MS()} ms`);
    let pdf;
    try { pdf = await fs.readFile(path.join(p.work, 'out', 'input.pdf')); } catch {
      throw new DocError('PARSE_FAILED', `LibreOffice produced no PDF (rc=${r.code}): ${String(r.stderr || r.stdout).trim().slice(0, 200)}`);
    }
    if (pdf.subarray(0, 5).toString('latin1') !== '%PDF-') throw new DocError('PARSE_FAILED', 'LibreOffice output is not a PDF');
    checkCancelled(signal);
    await atomicWriteFile(target, pdf);
    return { pdfPath: target, sha256: info.sha256, cached: false, version: lo.version };
  } finally {
    await fd?.close?.().catch(() => {});
    await cleanupJob(jobId).catch(() => {});
  }
}

/** Page count of a (trusted, self-produced) PDF via sandboxed pdfinfo. */
export async function pdfPageCount(pdfPath, signal) {
  checkCancelled(signal);
  const dir = path.dirname(pdfPath);
  const r = await runChild('bwrap', [
    ...baseBwrapArgs(), '--ro-bind', dir, '/pdf', ...envArgs({ LANG: 'C.UTF-8', HOME: '/tmp' }),
    '--', 'pdfinfo', `/pdf/${path.basename(pdfPath)}`,
  ], { timeoutMs: 30_000, signal });
  const m = /^Pages:\s*(\d+)/m.exec(r.stdout ?? '');
  return m ? Number(m[1]) : null;
}

// ---------------------------------------------------------------------------
// xlsx formula check (R-opt E3): LibreOffice loads the workbook, computes
// every formula that has no cached result (openpyxl writes none) and saves a
// copy with cached values; openpyxl (MinerU venv, read-only) then compares
// the formulas with their computed values and reports error cells.
// ---------------------------------------------------------------------------

const FORMULA_CHECK_PY = `
import json, sys, openpyxl
src, rec = sys.argv[1], sys.argv[2]
wf = openpyxl.load_workbook(src)
wv = openpyxl.load_workbook(rec, data_only=True)
# what the file itself stores for each formula: openpyxl writes none, so a viewer that does not recalculate shows blanks
ws_cached = openpyxl.load_workbook(src, data_only=True)
out = {"formulas": 0, "errors": [], "uncomputed": 0, "uncached": 0, "sample": []}
for ws in wf.worksheets:
    if ws.title not in wv.sheetnames:
        continue
    wsv = wv[ws.title]
    for row in ws.iter_rows():
        for c in row:
            if not (isinstance(c.value, str) and c.value.startswith("=")):
                continue
            out["formulas"] += 1
            if ws_cached[ws.title][c.coordinate].value is None:
                out["uncached"] += 1
            v = wsv[c.coordinate].value
            item = {"sheet": ws.title, "cell": c.coordinate, "formula": c.value[:200],
                    "value": v if isinstance(v, (int, float, bool)) or v is None else str(v)[:120]}
            if isinstance(v, str) and (v.startswith("#") or v.startswith("Err:")):
                if len(out["errors"]) < 50:
                    out["errors"].append(item)
            elif v is None:
                out["uncomputed"] += 1
            elif len(out["sample"]) < 10:
                out["sample"].append(item)
print(json.dumps(out, ensure_ascii=False, default=str))
`;

/**
 * @param {Buffer} bytes  xlsx package
 * @returns {{formulas, errors, uncomputed, sample, recalculated: Buffer|null, version}}
 */
export async function xlsxFormulaCheck(bytes) {
  const lo = await libreOffice();
  if (!lo.available) return null;
  const jobId = newJobId('doc-xlc');
  const p = jobPaths(jobId);
  try {
    await mkdirp(path.join(p.work, 'in'));
    await mkdirp(path.join(p.work, 'out'));
    await mkdirp(path.join(p.work, 'lo-profile'));
    await fs.writeFile(path.join(p.work, 'in', 'book.xlsx'), bytes);
    await fs.writeFile(path.join(p.work, 'check.py'), FORMULA_CHECK_PY);
    const script = [
      `${lo.path} --headless --norestore --nolockcheck --nodefault --nologo -env:UserInstallation=file:///work/lo-profile --convert-to xlsx --outdir /work/out /work/in/book.xlsx >/work/lo.log 2>&1`,
      'test -s /work/out/book.xlsx || { echo "NO-RECALC-OUTPUT"; cat /work/lo.log; exit 3; }',
      `${VENV}/bin/python /work/check.py /work/in/book.xlsx /work/out/book.xlsx`,
    ].join('\n');
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work', '--ro-bind', VENV, VENV,
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', SAL_USE_VCLPLUGIN: 'svp', PATH: '/usr/bin:/bin', PYTHONDONTWRITEBYTECODE: '1' }),
      '--', 'bash', '-c', script,
    ], { timeoutMs: CONVERT_TIMEOUT_MS() });
    if (r.timedOut) return { error: `formula check exceeded ${CONVERT_TIMEOUT_MS()} ms` };
    if (r.code !== 0) return { error: String(r.stdout || r.stderr).trim().split('\n').slice(-2).join(' ').slice(0, 200) };
    let res;
    try { res = JSON.parse(String(r.stdout).trim().split('\n').pop()); } catch { return { error: 'formula check produced no result' }; }
    const recalculated = await fs.readFile(path.join(p.work, 'out', 'book.xlsx'));
    return { ...res, recalculated, version: lo.version };
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}
