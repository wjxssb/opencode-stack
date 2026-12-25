// A format no reader here takes, turned into a canonical one before anything reads it: Flat ODF, Works, Excel binary,
// drawings and SVG by LibreOffice; JPEG 2000, AVIF, HEIF and transparent images by ImageMagick. Every later step (parse,
// structure, render, search) reads the result, so each format is converted once, in one place, not patched in each tool.
//
// It runs in the read-side sandbox (no network, no GPU devices, cleared environment, a throwaway LibreOffice profile), on a
// staged copy of the source. The result is kept per source content and converter version (cas/normalized), so the same
// source always yields the same bytes and the parse cache keyed by those bytes holds. The result is checked to be the
// canonical format it claims before it is used; anything else is PARSE_FAILED with what the converter said.
import crypto from 'node:crypto';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { CAS, jobPaths } from './paths.js';
import { stageInput, cleanupJob } from './runner.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { libreOffice } from './convert.js';
import { runChild, mkdirp, newJobId, DocError, checkCancelled } from './util.js';

export const NORMALIZED = path.join(CAS, 'normalized');
const TIMEOUT_MS = () => Number(process.env.OPENCODE_DOCUMENT_NORMALIZE_TIMEOUT_MS) || 120_000;
// bump when what a conversion produces changes, so earlier results are not reused
const NORMALIZE_VERSION = 1;
const LO_FILTER = { docx: 'docx:MS Word 2007 XML', odt: 'odt', ods: 'ods', odp: 'odp', xlsx: 'xlsx:Calc MS Excel 2007 XML', pptx: 'pptx:Impress MS PowerPoint 2007 XML', pdf: 'pdf' };
const SIGNATURES = {
  pdf: (b) => b.subarray(0, 5).toString('latin1') === '%PDF-',
  png: (b) => b.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])),
  zip: (b) => b.length > 4 && b.readUInt32LE(0) === 0x04034b50,
};
// A ZIP package repacked as LibreOffice and every strict reader expect it: mimetype first and stored, the rest deflated, no
// data descriptors, no archive comment. Entry names were checked before this runs (container.js).
const REPACK_PY = String.raw`
import sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED) as zout:
    names = [i.filename for i in zin.infolist()]
    order = (['mimetype'] if 'mimetype' in names else []) + [n for n in names if n != 'mimetype']
    for n in order:
        data = zin.read(n)
        zout.writestr(zipfile.ZipInfo(n, (1980, 1, 1, 0, 0, 0)), data, compress_type=zipfile.ZIP_STORED if n == 'mimetype' else zipfile.ZIP_DEFLATED)
`;

// RFC 5322 to HTML with the standard library: headers, the HTML body or else the text body, and the attachments by name and
// size. Attachments are not unpacked; the reader says how to read one.
const MAIL_PY = String.raw`
import email, email.policy, html, sys
from email.utils import getaddresses
src, dst = sys.argv[1], sys.argv[2]
with open(src, 'rb') as f:
    msg = email.message_from_binary_file(f, policy=email.policy.default)
esc = lambda v: html.escape(str(v or ''))
rows = ''.join(f'<tr><th>{h}</th><td>{esc(msg[h])}</td></tr>' for h in ('From', 'To', 'Cc', 'Date', 'Subject') if msg[h])
body = msg.get_body(preferencelist=('html', 'plain'))
content = ''
if body is not None:
    text = body.get_content()
    content = text if body.get_content_type() == 'text/html' else '<pre>' + esc(text) + '</pre>'
files = [p for p in msg.iter_attachments()]
listed = ''.join(f'<li>{esc(p.get_filename() or "(unnamed)")} ({esc(p.get_content_type())}, {len(p.get_payload(decode=True) or b"")} bytes)</li>' for p in files)
att = f'<h2>Attachments</h2><ul>{listed}</ul><p>Attachments are listed, not read: save one and read it as its own file.</p>' if files else ''
with open(dst, 'w', encoding='utf-8') as f:
    f.write(f'<!doctype html><html><head><meta charset="utf-8"><title>{esc(msg["Subject"])}</title></head><body><table>{rows}</table><hr>{content}{att}</body></html>')
`;
const IMAGE_LIMITS = ['-limit', 'memory', '512MiB', '-limit', 'map', '1GiB', '-limit', 'area', '256MP', '-limit', 'width', '32KP', '-limit', 'height', '32KP'];

async function sha256Of(fd) {
  const hash = crypto.createHash('sha256');
  const buf = Buffer.alloc(1024 * 1024);
  for (let pos = 0; ;) {
    const { bytesRead } = await fd.read({ buffer: buf, offset: 0, length: buf.length, position: pos });
    if (!bytesRead) break;
    hash.update(buf.subarray(0, bytesRead));
    pos += bytesRead;
  }
  return hash.digest('hex');
}

/**
 * @param {object} prepared  openDocument() result {fd, st, realpath, filename}
 * @param {object} format    detectFormat() result with `normalize` {engine, to}
 * @returns {Promise<{fd, st, path, sourceSha256, cached, engine}>} the canonical copy, opened read-only
 */
export async function normalizeDocument(prepared, format, { signal } = {}) {
  checkCancelled(signal);
  const { engine, to } = format.normalize;
  const sourceSha256 = await sha256Of(prepared.fd);
  const lo = engine === 'lo' ? await libreOffice({ signal }) : null;
  if (engine === 'lo' && !lo.available) throw new DocError('UNSUPPORTED_FORMAT', `${format.label} is read through LibreOffice, which is not installed`);
  const version = engine === 'lo' ? `lo${lo.version}${format.repack ? '-repack' : ''}` : engine === 'mail' ? 'py' : engine === 'zip' ? 'zip' : 'im';
  const target = path.join(NORMALIZED, `${sourceSha256.slice(0, 32)}-${format.source}-${version}-v${NORMALIZE_VERSION}.${to}`);
  let cached = true;
  if (!fs.existsSync(target)) {
    cached = false;
    await convert(prepared, format, lo, target, signal);
  }
  const fd = await fsp.open(target, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  return { fd, st: await fd.stat(), path: target, sourceSha256, cached, engine: engine === 'lo' ? `LibreOffice ${lo.version}` : engine === 'mail' ? 'Python email' : engine === 'zip' ? 'ZIP repack' : 'ImageMagick' };
}

async function convert(prepared, format, lo, target, signal) {
  const jobId = newJobId('doc-norm');
  const p = jobPaths(jobId);
  const srcExt = format.sourceExt ?? format.source;
  try {
    const info = await stageInput(jobId, prepared.fd, `.${srcExt}`);
    if (info.bytes !== prepared.st.size) throw new DocError('UNREADABLE', 'file changed between validation and staging');
    await mkdirp(path.join(p.work, 'out'));
    let input = `/work/in/input.${srcExt}`;
    if (format.repack) {
      await fsp.writeFile(path.join(p.work, 'repack.py'), REPACK_PY);
      const repacked = `/work/in/repacked.${srcExt}`;
      const r = await runChild('bwrap', [...baseBwrapArgs(), '--bind', p.work, '/work', ...envArgs({ LANG: 'C.UTF-8', HOME: '/work' }), '--', '/usr/bin/python3', '-I', '-S', '/work/repack.py', input, repacked], { timeoutMs: TIMEOUT_MS(), signal });
      if (r.code !== 0) throw new DocError('PARSE_FAILED', `the ${format.label} package could not be repacked: ${String(r.stderr || r.stdout).trim().slice(-240)}`);
      input = repacked;
    }
    const { to } = format.normalize;
    let command;
    let produced;
    if (format.normalize.engine === 'zip') {
      command = ['/bin/cp', input, `/work/out/out.${to}`];
      produced = path.join(p.work, 'out', `out.${to}`);
    } else if (format.normalize.engine === 'mail') {
      await fsp.writeFile(path.join(p.work, 'mail.py'), MAIL_PY);
      command = ['/usr/bin/python3', '-I', '-S', '/work/mail.py', input, '/work/out/out.html'];
      produced = path.join(p.work, 'out', 'out.html');
    } else if (format.normalize.engine === 'lo') {
      await mkdirp(path.join(p.work, 'lo-profile'));
      command = [lo.path, '--headless', '--norestore', '--nolockcheck', '--nodefault', '--nologo', '-env:UserInstallation=file:///work/lo-profile',
        '--convert-to', LO_FILTER[to], '--outdir', '/work/out', input];
      produced = path.join(p.work, 'out', `input.${to}`);
    } else {
      // the first frame or page, flattened onto white: transparency is not ink, and OCR reads black on black as nothing
      // every frame as a PDF page for a paged image; otherwise the first frame or page, as PNG
      command = to === 'pdf'
        ? ['convert', ...IMAGE_LIMITS, input, '-auto-orient', '-background', 'white', '-alpha', 'remove', '-alpha', 'off', '-strip', 'pdf:/work/out/out.pdf']
        : ['convert', ...IMAGE_LIMITS, `${input}[0]`, '-auto-orient', '-background', 'white', '-alpha', 'remove', '-alpha', 'off', '-strip', `png:/work/out/out.png`];
      produced = path.join(p.work, 'out', to === 'pdf' ? 'out.pdf' : 'out.png');
    }
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', SAL_USE_VCLPLUGIN: 'svp', PATH: '/usr/bin:/bin', MAGICK_TEMPORARY_PATH: '/work' }),
      '--', ...command,
    ], { timeoutMs: TIMEOUT_MS(), signal });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.timedOut) throw new DocError('TIMEOUT', `converting ${format.label} exceeded ${TIMEOUT_MS()} ms`);
    let out;
    try { out = await fsp.readFile(produced); } catch {
      throw new DocError('PARSE_FAILED', `${format.label} could not be converted (rc=${r.code}): ${String(r.stderr || r.stdout || 'no output').trim().slice(0, 240)}`);
    }
    const check = to === 'pdf' ? SIGNATURES.pdf : to === 'png' ? SIGNATURES.png : to === 'html' ? (b) => b.subarray(0, 15).toString('latin1') === '<!doctype html>' : SIGNATURES.zip;
    if (!out.length || !check(out)) throw new DocError('PARSE_FAILED', `${format.label} conversion produced no valid ${to}`);
    checkCancelled(signal);
    await mkdirp(NORMALIZED);
    const tmp = `${target}.${process.pid}.${Date.now()}.tmp`;
    await fsp.writeFile(tmp, out, { mode: 0o600 });
    await fsp.rename(tmp, target);
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}
