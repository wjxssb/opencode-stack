// Figure text for models without vision (v3). A text-only model reading a
// page with charts/diagrams otherwise gets only "(figure)"; here each figure
// region the layout tier found is cropped (poppler, 200 dpi) and read by
// tesseract (LSTM, CPU; eng + chi_sim from the pinned tessdata_fast) inside
// the read sandbox: axis labels, legends, callouts, text in diagrams.
// Results are cached per document page and figure box.
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { CAS } from './paths.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { runChild, mkdirp, atomicWriteFile, checkCancelled } from './util.js';

export const TESSDATA = process.env.OPENCODE_DOCUMENT_TESSDATA ?? path.join(os.homedir(), '.local/share/opencode-document/tessdata');
const STORE = path.join(CAS, 'figocr');
const DPI = 200;
export const FIGURE_OCR_MAX_PAGES = 4;

export function figureOcrAvailable() {
  return fsSync.existsSync('/usr/bin/tesseract') && fsSync.existsSync(path.join(TESSDATA, 'eng.traineddata'));
}

const langs = () => (fsSync.existsSync(path.join(TESSDATA, 'chi_sim.traineddata')) ? 'chi_sim+eng' : 'eng');

/**
 * @param {object} a {session (staged PDF), sha16, page, boxes: [[l,t,r,b] normalised], pageSizePt: [w,h]}
 * @returns {Promise<Array<{box, text}>>}
 */
export async function figureText({ session, sha16, page, boxes, pageSizePt }) {
  checkCancelled(session.signal);
  if (!boxes.length) return [];
  const key = crypto.createHash('sha1').update(JSON.stringify(boxes)).digest('hex').slice(0, 12);
  const file = path.join(STORE, `${sha16}-p${page}-${key}.json`);
  try { return JSON.parse(await fs.readFile(file, 'utf8')); } catch { /* not cached */ }
  const work = (await session.stage()).work;
  const dir = `figocr-${page}-${key}`;
  await mkdirp(path.join(work, dir));
  const [pw, ph] = pageSizePt ?? [595, 842];
  const scale = DPI / 72;
  const cmds = boxes.map((b, i) => {
    const x = Math.max(0, Math.floor(b[0] * pw * scale));
    const y = Math.max(0, Math.floor(b[1] * ph * scale));
    const w = Math.max(8, Math.ceil((b[2] - b[0]) * pw * scale));
    const h = Math.max(8, Math.ceil((b[3] - b[1]) * ph * scale));
    return `pdftoppm -r ${DPI} -f ${page} -l ${page} -x ${x} -y ${y} -W ${w} -H ${h} -singlefile -png /work/in/input.pdf /work/${dir}/f${i} && tesseract --tessdata-dir /tessdata /work/${dir}/f${i}.png /work/${dir}/f${i} -l ${langs()} --psm 11 >/dev/null 2>&1 || true`;
  });
  await runChild('bwrap', [
    ...baseBwrapArgs(), '--bind', work, '/work', '--ro-bind', TESSDATA, '/tessdata',
    ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', PATH: '/usr/bin:/bin', OMP_THREAD_LIMIT: '2' }),
    '--', 'bash', '-c', cmds.join('\n'),
  ], { timeoutMs: 120_000, signal: session.signal });
  const out = [];
  for (let i = 0; i < boxes.length; i++) {
    const t = await fs.readFile(path.join(work, dir, `f${i}.txt`), 'utf8').catch(() => '');
    // --psm 11 (sparse text) returns one fragment per line; keep the non-empty ones
    const text = t.split('\n').map((l) => l.trim()).filter(Boolean).join(' · ');
    out.push({ box: boxes[i], text });
  }
  await mkdirp(STORE);
  await atomicWriteFile(file, JSON.stringify(out));
  return out;
}
