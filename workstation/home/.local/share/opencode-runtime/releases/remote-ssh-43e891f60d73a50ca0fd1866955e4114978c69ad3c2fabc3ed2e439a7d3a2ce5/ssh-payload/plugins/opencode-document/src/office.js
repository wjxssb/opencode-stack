// Office structure complement (plan §4.5 "Office structure").
//
// MinerU flash provides the primary structure (docx: 1 page with title/text/
// table blocks; pptx: N pages = N slides; xlsx: 1 page with a table block),
// but slide NAMES, sheet names + used ranges, and the docx heading outline
// are not fully present in its output. ooxml_outline.py (stdlib only:
// zipfile + xml.etree) runs inside the sandbox on the staged input and
// fills in:
//   slides: [{n, name}]        pptx (n = slide order = MinerU page order)
//   sheets: [{name, range}]    xlsx (A1 used-range corner per sheet)
//   titles: [{level, text}]    docx heading outline (fallback)
//
// Absent structure is a valid result (empty lists), not an error.
import fs from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { jobPaths } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { newJobId, runChild, mkdirp, DocError } from './util.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT_HOST = path.join(HERE, '..', 'scripts', 'ooxml_outline.py');

/**
 * @param {object} a {fd, st, realpath, ext, format} — ext without dot
 * @returns {Promise<{format:string, slides:{n:number,name:string}[],
 *                    sheets:{name:string,range:string}[],
 *                    titles:{level:number,text:string}[]}|null>}
 *          null when the format is not OOXML (docx|pptx|xlsx).
 */
export async function officeStructure({ fd, st, ext, format, signal }) {
  if (!['docx', 'pptx', 'xlsx'].includes(format)) return null;
  const jobId = newJobId('doc-office');
  const p = jobPaths(jobId);
  try {
    const info = await stageInput(jobId, fd, `.${ext}`);
    if (info.bytes !== st.size) {
      throw new DocError('UNREADABLE', 'file changed between validation and staging');
    }
    await mkdirp(path.join(p.work, 'out'));
    await fs.copyFile(SCRIPT_HOST, path.join(p.work, 'ooxml_outline.py'));
    const inputSbx = `/work/in/input.${ext}`;
    const args = [
      ...baseBwrapArgs(),
      '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work' }),
      '--', '/usr/bin/python3', '/work/ooxml_outline.py', inputSbx, '/work/out/office.json',
    ];
    const r = await runChild('bwrap', args, { timeoutMs: 30_000, signal });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.code !== 0) {
      throw new DocError('PARSE_FAILED', `ooxml outline failed rc=${r.code}: ${(r.stderr || '').slice(0, 150)}`);
    }
    const raw = await fs.readFile(path.join(p.work, 'out', 'office.json'), 'utf8');
    const data = JSON.parse(raw);
    if (!data || typeof data !== 'object') throw new DocError('PARSE_FAILED', 'ooxml outline: bad JSON');
    return {
      format: data.format ?? format,
      slides: Array.isArray(data.slides) ? data.slides : [],
      sheets: Array.isArray(data.sheets) ? data.sheets : [],
      titles: Array.isArray(data.titles) ? data.titles : [],
    };
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

// One sheet's cell data as CSV (stdlib-only sandbox pass, same pattern as
// officeStructure). The Python script emits the CSV on stdout.
export async function officeSheetCsv({ fd, st, ext, sheet, signal }) {
  if (typeof sheet !== 'string' || !sheet) throw new DocError('INVALID_RANGE', 'sheet name required');
  const jobId = newJobId('doc-office');
  const p = jobPaths(jobId);
  try {
    const info = await stageInput(jobId, fd, `.${ext}`);
    if (info.bytes !== st.size) {
      throw new DocError('UNREADABLE', 'file changed between validation and staging');
    }
    await mkdirp(path.join(p.work, 'out'));
    await fs.copyFile(SCRIPT_HOST, path.join(p.work, 'ooxml_outline.py'));
    const args = [
      ...baseBwrapArgs(),
      '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work' }),
      '--', '/usr/bin/python3', '/work/ooxml_outline.py', `/work/in/input.${ext}`, '/work/out/office.json', sheet,
    ];
    const r = await runChild('bwrap', args, { timeoutMs: 30_000, maxBuffer: 16 * 1024 * 1024, signal });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.code === 3) throw new DocError('INVALID_RANGE', `sheet not found: ${sheet}`);
    if (r.code !== 0) {
      throw new DocError('PARSE_FAILED', `sheet csv failed rc=${r.code}: ${(r.stderr || '').slice(0, 150)}`);
    }
    return r.stdout;
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}
