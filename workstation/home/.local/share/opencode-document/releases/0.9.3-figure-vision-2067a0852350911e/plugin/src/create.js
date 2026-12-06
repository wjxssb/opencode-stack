// document_create facade (M2-D2): generate pdf|docx|pptx|xlsx from
// markdown or a JSON spec, inside the SAME bwrap sandbox as parsing.
// Security: the target path resolves through the parent realpath; secret
// paths, system dirs, ~/.config/opencode and the opencode-document data
// root are refused; the write is atomic (same-dir temp + fsync + rename);
// overwrite=false refuses existing targets; overwrite=true backs the old
// file up to ~/backups/controlled-writes first.
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { DocError } from './util.js';
import { isSecretPath } from './open.js';
import { jobPaths } from './paths.js';
import { runChild } from './util.js';

const AUTHOR_ENV = path.join(os.homedir(), '.local/share/opencode-document/author/venv');
const TYPST_BIN = path.join(os.homedir(), '.local/share/opencode-document/bin/typst');
const SOURCE_MAX_BYTES = 1024 * 1024;
const ALLOWED_IMAGE_EXT = new Set(['.png', '.jpg', '.jpeg']);

// refused target roots (exact or prefix)
const REFUSED_ROOTS = ['/etc', '/usr', '/bin', '/sbin', '/boot', '/proc', '/sys', '/dev', '/run',
  os.homedir() + '/.config/opencode', os.homedir() + '/.ssh', os.homedir() + '/.gnupg',
  os.homedir() + '/.local/share/opencode-document', os.homedir() + '/.local/share/opencode-runtime'];
const REFUSED_PREFIX = ['/lib'];
const VAR_EXCEPTION = '/var/tmp';

export function validateTargetPath(target, locationDir) {
  const abs = path.isAbsolute(target) ? target : path.join(locationDir, target);
  const resolved = path.resolve(abs);
  if (resolved.includes('\0')) throw new DocError('TARGET_FORBIDDEN', 'path contains NUL');
  for (const root of REFUSED_ROOTS) {
    if (resolved === root || resolved.startsWith(root + '/')) {
      throw new DocError('TARGET_FORBIDDEN', `target is inside a refused root: ${root}`);
    }
  }
  for (const prefix of REFUSED_PREFIX) {
    if (resolved.startsWith(prefix + '/')) {
      throw new DocError('TARGET_FORBIDDEN', `target is inside a refused root: ${prefix}`);
    }
  }
  if (resolved === VAR_EXCEPTION || resolved.startsWith(VAR_EXCEPTION + '/')) {
    // allowed
  } else if (resolved === '/var' || resolved.startsWith('/var/')) {
    throw new DocError('TARGET_FORBIDDEN', 'target is inside /var');
  }
  // the parent directory must exist; resolve its realpath (symlinks resolved)
  const parent = path.dirname(resolved);
  let parentReal;
  try {
    parentReal = fsSync.realpathSync(parent);
  } catch {
    throw new DocError('NOT_FOUND', `target parent directory does not exist: ${parent}`);
  }
  const parentResolved = path.resolve(parentReal);
  for (const root of REFUSED_ROOTS) {
    if (parentResolved === root || parentResolved.startsWith(root + '/')) {
      throw new DocError('TARGET_FORBIDDEN', `parent resolves inside a refused root: ${root}`);
    }
  }
  const finalPath = path.join(parentResolved, path.basename(resolved));
  if (isSecretPath(finalPath) || isSecretPath(parentResolved)) {
    throw new DocError('SECRET_PATH', 'target resolves to a secret path');
  }
  return { abs: resolved, parent: parentResolved, finalPath, basename: path.basename(resolved) };
}

export async function validateTargetTarget(target, locationDir, overwrite) {
  const t = validateTargetPath(target, locationDir);
  let st = null;
  try {
    st = await fs.lstat(t.finalPath);
  } catch { /* absent — fine with overwrite or fresh create */ }
  if (st) {
    if (st.isSymbolicLink()) throw new DocError('TARGET_FORBIDDEN', 'target is a symlink');
    if (!st.isFile()) throw new DocError('TARGET_FORBIDDEN', 'target exists and is not a regular file');
    if (!overwrite) throw new DocError('EXISTS', `target already exists: ${t.finalPath} (overwrite=false)`);
  }
  return t;
}

// --- restricted spec validation ----------------------------------------------
const DOCX_BLOCK_TYPES = new Set(['heading', 'para', 'bullets', 'table']);
const SLIDE_KEYS = new Set(['title', 'bullets', 'image', 'notes']);
const SHEET_KEYS = new Set(['name', 'rows', 'col_widths', 'freeze']);

export function validateSpec(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) {
    throw new DocError('INVALID_SPEC', 'spec must be an object');
  }
  const fmt = spec.format;
  if (!['docx', 'pptx', 'xlsx'].includes(fmt)) {
    throw new DocError('INVALID_SPEC', `spec.format must be docx|pptx|xlsx (got ${fmt ?? 'missing'}); pdf is generated from markdown via typst`);
  }
  const allowed = { docx: new Set(['format', 'title', 'blocks']), pptx: new Set(['format', 'slides']), xlsx: new Set(['format', 'sheets']) };
  for (const key of Object.keys(spec)) {
    if (!allowed[fmt].has(key)) throw new DocError('INVALID_SPEC', `unknown spec key for ${fmt}: ${key}`);
  }
  if (fmt === 'docx') {
    for (const b of spec.blocks ?? []) {
      if (!DOCX_BLOCK_TYPES.has(b.type)) throw new DocError('INVALID_SPEC', `unknown docx block type: ${b.type}`);
    }
  }
  if (fmt === 'pptx') {
    for (const s of spec.slides ?? []) {
      for (const key of Object.keys(s)) {
        if (!SLIDE_KEYS.has(key)) throw new DocError('INVALID_SPEC', `unknown slide key: ${key}`);
      }
    }
  }
  if (fmt === 'xlsx') {
    for (const s of spec.sheets ?? []) {
      for (const key of Object.keys(s)) {
        if (!SHEET_KEYS.has(key)) throw new DocError('INVALID_SPEC', `unknown sheet key: ${key}`);
      }
    }
  }
  return spec;
}

// --- markdown -> the per-format intermediate ----------------------------------
// Minimal markdown: #/##/### headings, - bullets, | tables |, $...$ math,
// paragraphs. Everything else becomes a paragraph.

export function markdownToBlocks(md) {
  const blocks = [];
  for (const raw of md.split(/\n\n+/)) {
    const chunk = raw.trim();
    if (!chunk) continue;
    if (/^#{1,4}\s/.test(chunk)) {
      const level = chunk.match(/^#+/)[0].length;
      blocks.push({ type: 'heading', level, text: chunk.replace(/^#+\s*/, '') });
    } else if (/^[-*]\s/m.test(chunk) && chunk.split('\n').every((l) => /^[-*]\s/.test(l.trim()))) {
      blocks.push({ type: 'bullets', items: chunk.split('\n').map((l) => l.replace(/^[-*]\s*/, '').trim()) });
    } else if (/^\|.*\|$/m.test(chunk) && chunk.split('\n').every((l) => l.trim().startsWith('|'))) {
      const rows = chunk.split('\n')
        .filter((l) => !/^\|[\s:|-]+\|?$/.test(l.trim()))
        .map((l) => l.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim()));
      blocks.push({ type: 'table', rows });
    } else {
      blocks.push({ type: 'para', text: chunk.replace(/\n/g, ' ') });
    }
  }
  return blocks;
}

// --- markdown -> typst (ALL markup characters escaped) -------------------------
const TYPST_ESCAPE = /([#$*_`<>\[@\]\\])/g;

export function markdownToTypst(md) {
  const out = [];
  let mathMode = false;
  for (const rawLine of md.split('\n')) {
    let line = rawLine;
    if (/^\s*```/.test(line)) { out.push('```'); continue; }
    if (/^#{1,4}\s/.test(line)) {
      const level = Math.min(line.match(/^#+/)[0].length, 4);
      const text = line.replace(/^#+\s*/, '').replace(TYPST_ESCAPE, '\\$1');
      out.push(`= ${text}`);
      continue;
    }
    if (/^[-*]\s/.test(line.trim())) {
      const text = line.trim().replace(/^[-*]\s*/, '').replace(TYPST_ESCAPE, '\\$1');
      out.push(`- ${text}`);
      continue;
    }
    // $...$ and $$...$$ pass through as typst math (unsupported constructs
    // render literally inside math mode — accepted per spec)
    const escaped = line.replace(/\$([^$]+)\$/g, '$ $$$1 $$ ').replace(TYPST_ESCAPE, '\\$1')
      .replace(/\\\$ \$ /g, '$ ');
    out.push(escaped);
  }
  return out.join('\n');
}

export async function collectImages(md, locationDir) {
  const images = [];
  for (const m of md.matchAll(/!\[[^\]]*\]\(([^)]+)\)/g)) {
    const ref = m[1];
    if (/^https?:/i.test(ref)) throw new DocError('INVALID_SPEC', `remote images are not supported: ${ref}`);
    const abs = path.isAbsolute(ref) ? ref : path.join(locationDir, ref);
    let st;
    try { st = await fs.stat(abs); } catch { throw new DocError('NOT_FOUND', `image not found: ${abs}`); }
    if (!st.isFile()) throw new DocError('NOT_REGULAR', `image is not a regular file: ${abs}`);
    if (isSecretPath(abs)) throw new DocError('SECRET_PATH', `image resolves to a secret path: ${abs}`);
    if (!ALLOWED_IMAGE_EXT.has(path.extname(abs).toLowerCase())) {
      throw new DocError('INVALID_SPEC', `image format not allowed (png/jpeg only): ${abs}`);
    }
    if (st.size > 20 * 1024 * 1024) throw new DocError('TOO_LARGE', `image exceeds 20 MB: ${abs}`);
    images.push({ abs, name: path.basename(abs) });
  }
  return images;
}

export async function createDocument(a, locationDir) {
  const { format } = a;
  if (!['pdf', 'docx', 'pptx', 'xlsx'].includes(format)) {
    throw new DocError('INVALID_FORMAT', `format must be pdf|docx|pptx|xlsx (got ${format ?? 'missing'})`);
  }
  const source = a.source ?? {};
  const isMd = typeof source.markdown === 'string';
  const isSpec = source.spec != null;
  if (!isMd && !isSpec) throw new DocError('INVALID_SPEC', 'source must contain markdown (string) or spec (object)');
  let specJson, mdText;
  if (isMd) {
    mdText = source.markdown;
    if (Buffer.byteLength(mdText) > SOURCE_MAX_BYTES) throw new DocError('TOO_LARGE', `markdown exceeds ${SOURCE_MAX_BYTES} bytes`);
  } else {
    validateSpec(isSpec === true ? {} : source.spec);
    specJson = source.spec;
  }
  const ext = '.' + format;
  if (a.path && !a.path.toLowerCase().endsWith(ext)) {
    throw new DocError('INVALID_SPEC', `target extension must match the format (${ext})`);
  }
  const target = await validateTargetTarget(a.path, locationDir, a.overwrite === true);

  // staging dir (the ONLY writable sandbox location)
  const stamp = crypto.randomBytes(4).toString('hex');
  const staging = path.join(os.tmpdir(), `opencode-doc-create-${stamp}`);
  await fs.mkdir(staging, { recursive: true });
  try {
    let images = [];
    if (isMd) images = await collectImages(mdText, locationDir);
    for (const img of images) {
      await fs.copyFile(img.abs, path.join(staging, img.name));
    }

    if (format === 'pdf') {
      if (!isMd) throw new DocError('INVALID_SPEC', 'pdf requires source.markdown');
      const typstMarkup = markdownToTypst(mdText);
      await fs.writeFile(path.join(staging, 'doc.typ'), typstMarkup);
      for (const img of images) {
        // rewrite the image refs to the staged copies
      }
      const script = [
        `cd /work`,
        `typst compile --root /work --package-path /work/_pkg --package-cache-path /work/_pkgcache --font-path /usr/share/fonts doc.typ output.pdf`,
      ].join('\n');
      await fs.mkdir(path.join(staging, '_pkg'), { recursive: true });
      await fs.mkdir(path.join(staging, '_pkgcache'), { recursive: true });
      const inv = buildCreateInvocation({ staging, script });
      const r = await runChild(inv.cmd, inv.args, { timeoutMs: 120_000 });
      if (r.code !== 0) throw new DocError('PARSE_FAILED', `typst compile failed: ${String(r.stderr ?? '').slice(0, 300)}`);
      const pdfPath = path.join(staging, 'output.pdf');
      await fs.access(pdfPath);
    } else {
      if (!specJson) {
        specJson = { format, title: a.title, blocks: markdownToBlocks(mdText) };
        validateSpec(specJson);
      }
      await fs.writeFile(path.join(staging, 'spec.json'), JSON.stringify(specJson, null, 2));
      const genPy = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'backend', 'author', 'gen.py');
      const script = [
        `cd /work`,
        `${AUTHOR_ENV}/bin/python author_gen.py spec.json output.${format}`,
      ].join('\n');
      // bind gen.py into staging
      await fs.copyFile(genPy, path.join(staging, 'author_gen.py'));
      const inv = buildCreateInvocation({ staging, script, extraRw: [] });
      const r = await runChild(inv.cmd, inv.args, { timeoutMs: 120_000 });
      if (r.code !== 0) throw new DocError('PARSE_FAILED', `author generate failed: ${String(r.stderr ?? '').slice(0, 300)}`);
    }

    const stagedOut = path.join(staging, `output.${format}`);
    const outBuf = await fs.readFile(stagedOut);
    const sha256 = crypto.createHash('sha256').update(outBuf).digest('hex');

    // overwrite backup
    let backup = null;
    let targetSt = null;
    try { targetSt = await fs.lstat(target.finalPath); } catch { /* absent */ }
    if (targetSt && targetSt.isFile()) {
      const backupDir = path.join(os.homedir(), 'backups/controlled-writes');
      await fs.mkdir(backupDir, { recursive: true });
      const backupPath = path.join(backupDir, `${Date.now()}-${target.basename}`);
      await fs.copyFile(target.finalPath, backupPath);
      backup = backupPath;
    }

    // atomic write: same-dir temp + fsync + rename
    const tmpTarget = path.join(target.parent, `.${target.basename}.tmp-${stamp}`);
    const fh = await fs.open(tmpTarget, 'w');
    await fh.writeFile(outBuf);
    await fh.sync();
    await fh.close();
    await fs.rename(tmpTarget, target.finalPath);
    await fs.chmod(target.finalPath, 0o644 & ~process.umask());

    return { target: target.finalPath, format, bytes: outBuf.length, sha256, backup, staging };
  } catch (e) {
    await fs.rm(staging, { recursive: true, force: true }).catch(() => {});
    throw e;
  }
}

function buildCreateInvocation({ staging, script }) {
  // same bwrap base as the parse precheck: unshare-all, no GPU, clearenv;
  // ro: the author venv + typst + fonts; rw: ONLY the staging dir
  const authorVenv = AUTHOR_ENV;
  const typstBin = TYPST_BIN;
  const args = [
    '--unshare-all', '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
    '--hostname', 'docsandbox', '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
    '--ro-bind', '/usr', '/usr',
    '--ro-bind', authorVenv, '/author/venv',
    '--ro-bind', typstBin, '/bin/typst',
    '--ro-bind', '/etc/fonts', '/etc/fonts',
    '--ro-bind', '/etc/ld.so.cache', '/etc/ld.so.cache',
    '--bind', staging, '/work',
    '--chdir', '/work',
    '--', '/bin/bash', '-c', script,
  ];
  return { cmd: 'bwrap', args };
}
