// document_author executor (M2-D2'): runs a model-authored script inside the
// SAME bwrap sandbox as parsing, with the author venv (python) or typst,
// and copies ONLY the declared outputs to their targets with the full
// target-path safety chain. The staging dirs are the only writable paths.
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { DocError, runChild } from './util.js';
import { isSecretPath, openDocument } from './open.js';
import { jobPaths, TMP, realOr, AUTHOR_HOME, BIN_HOME } from './paths.js';
import { fileURLToPath } from 'node:url';
import { baseBwrapArgs } from './sandbox.js';
import { pipeline } from 'node:stream/promises';
import { systemctlRun, scopeUnitName, stopScope, scopeAvailable } from './runner.js';
import { ooxmlInventory, comparePreservation, OOXML_EXTS } from './preserve.js';
import { xlsxFormulaCheck } from './convert.js';
import { packageQa } from './quality.js';
import { imageLimits, imageSize } from './render.js';
import { prepareImageBuffer, needsPreparation } from './visual.js';

const AUTHOR_ENV = realOr(path.join(AUTHOR_HOME, 'venv'));
const TYPST_BIN = realOr(path.join(BIN_HOME, 'typst'));
// pinned static binaries (typst, pandoc) — on PATH inside the sandbox
const AUTHOR_BIN = path.dirname(TYPST_BIN);
const SCRIPT_MAX_BYTES = 200 * 1024;
// off-by-default test hook (same pattern as the other *_TIMEOUT_MS hooks)
const TIMEOUT_MS = Number(process.env.OPENCODE_DOCUMENT_AUTHOR_TIMEOUT_MS) || 120_000;
const OUTPUT_STD_MAX = 8 * 1024;

const REFUSED_ROOTS = ['/etc', '/usr', '/bin', '/sbin', '/boot', '/proc', '/sys', '/dev', '/run',
  os.homedir() + '/.config/opencode', os.homedir() + '/.ssh', os.homedir() + '/.gnupg',
  os.homedir() + '/.local/share/opencode-document', os.homedir() + '/.local/share/opencode-runtime',
  // the same trees where symlinks put them
  ...[os.homedir() + '/.local/share/opencode-document', os.homedir() + '/.local/share/opencode-runtime', os.homedir() + '/.config/opencode'].map(realOr)];
const REFUSED_PREFIX = ['/lib'];
const VAR_EXCEPTION = '/var/tmp';

export function validateTargetForWrite(target, locationDir) {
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
  if (resolved === '/var' || resolved.startsWith('/var/')) {
    if (!(resolved === VAR_EXCEPTION || resolved.startsWith(VAR_EXCEPTION + '/'))) {
      throw new DocError('TARGET_FORBIDDEN', 'target is inside /var');
    }
  }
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
  for (const prefix of REFUSED_PREFIX) {
    if (parentResolved.startsWith(prefix + '/')) {
      throw new DocError('TARGET_FORBIDDEN', `parent resolves inside a refused root: ${prefix}`);
    }
  }
  const finalPath = path.join(parentResolved, path.basename(resolved));
  if (isSecretPath(finalPath) || isSecretPath(parentResolved)) {
    throw new DocError('SECRET_PATH', 'target resolves to a secret path');
  }
  return { finalPath, basename: path.basename(resolved), parent: parentResolved };
}

export async function validateOutputTarget(output, locationDir, overwrite) {
  const t = validateTargetForWrite(output.path, locationDir);
  const ext = '.' + String(output.format ?? '').toLowerCase();
  if (!t.finalPath.toLowerCase().endsWith(ext)) {
    throw new DocError('INVALID_SPEC', `output extension must match the format (${ext}): ${t.finalPath}`);
  }
  let st = null;
  try { st = await fs.lstat(t.finalPath); } catch { /* absent */ }
  if (st) {
    if (st.isSymbolicLink()) throw new DocError('TARGET_FORBIDDEN', 'target is a symlink');
    if (!st.isFile()) throw new DocError('TARGET_FORBIDDEN', 'target exists and is not a regular file');
    if (!overwrite) throw new DocError('EXISTS', `target already exists: ${t.finalPath} (overwrite=false)`);
  }
  return t;
}

async function sha256File(file) {
  const buf = await fs.readFile(file);
  return crypto.createHash('sha256').update(buf).digest('hex');
}

// Sandbox environment for author/analyze scripts (bwrap --clearenv wipes the
// inherited env): a writable HOME/cache on the tmpfs, headless matplotlib
// with CJK-capable fonts, and the GPU/offline guards of the parse sandbox.
const SANDBOX_ENV = {
  PATH: '/author/venv/bin:/author/bin:/usr/bin:/bin',
  HOME: '/tmp',
  XDG_CACHE_HOME: '/tmp/.cache',
  MPLBACKEND: 'Agg',
  MPLCONFIGDIR: '/tmp/mpl',
  MATPLOTLIBRC: '/work/.matplotlibrc',
  LANG: 'C.UTF-8',
  PYTHONDONTWRITEBYTECODE: '1',
  PYTHONUNBUFFERED: '1',
  OMP_NUM_THREADS: '4',
  CUDA_VISIBLE_DEVICES: '',
  NVIDIA_VISIBLE_DEVICES: 'void',
  VK_ICD_FILENAMES: '/nonexistent',
  SAL_USE_VCLPLUGIN: 'svp',
};
const MATPLOTLIBRC = [
  'backend: Agg',
  'font.family: sans-serif',
  'font.sans-serif: Noto Sans CJK SC, Noto Sans CJK JP, DejaVu Sans',
  'axes.unicode_minus: False',
  // charts the model reads (analysis) or a document carries (author): the default 6.4 x 4.8 in figure is 1280 x 960 px
  'savefig.dpi: 200',
  'figure.dpi: 100',
].join('\n') + '\n';

const ANALYZE_IMAGE_MAX = 4;
// a saved picture is prepared for the model (visual.js: fitted to its limits, JPEG before smaller), never dropped for
// its size; past this it is not read at all
const ANALYZE_IMAGE_READ_MAX_BYTES = 64 * 1024 * 1024;
// the per-call image budget used by every document tool (tools.js PREVIEW_BYTES: 10 MiB of base64)
const ANALYZE_IMAGES_TOTAL_BYTES = 7_864_320;
const ANALYZE_STDOUT_MAX = 16 * 1024;
const IMAGE_MIMES = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp' };

/**
 * mode 'author'  (document_author): declared outputs are written to host
 *   targets (full target-path chain, backup, atomic write, loss guard).
 * mode 'analyze' (document_analyze): read-only — no host writes at all;
 *   stdout plus up to 4 images the script saved under /out are returned.
 */
export async function authorDocument(a, locationDir, { mode = 'author', imageLimits: limits = imageLimits() } = {}) {
  const analyze = mode === 'analyze';
  const lang = analyze ? (a.lang ?? 'python') : a.lang;
  if (!['python', 'typst'].includes(lang) || (analyze && lang !== 'python')) {
    throw new DocError('INVALID_SPEC', analyze ? 'document_analyze runs python only' : `lang must be python|typst (got ${lang ?? 'missing'})`);
  }
  let scriptText = a.script;
  if (a.script_path) {
    if (typeof a.script === 'string' && a.script) throw new DocError('INVALID_SPEC', 'pass either script or script_path, not both');
    // script_path goes through the same read validation as document_read
    const o = await openDocument(a.script_path, { locationDir, maxBytes: SCRIPT_MAX_BYTES });
    try { scriptText = (await o.fd.readFile()).toString('utf8'); } finally { await o.fd.close().catch(() => {}); }
  }
  if (typeof scriptText !== 'string' || !scriptText) throw new DocError('INVALID_SPEC', 'script is required');
  if (Buffer.byteLength(scriptText) > SCRIPT_MAX_BYTES) throw new DocError('TOO_LARGE', `script exceeds ${SCRIPT_MAX_BYTES} bytes`);
  const outputs = a.outputs ?? [];
  if (analyze && outputs.length) throw new DocError('INVALID_SPEC', 'document_analyze writes nothing to the host; use document_author to create files');
  if (!analyze && (!Array.isArray(outputs) || !outputs.length)) throw new DocError('INVALID_SPEC', 'outputs must be a non-empty array');
  const targets = [];
  for (const o of outputs) {
    if (!o || typeof o.path !== 'string' || !o.format) throw new DocError('INVALID_SPEC', 'each output needs path and format');
    targets.push({ ...(await validateOutputTarget(o, locationDir, a.overwrite === true)), format: String(o.format).toLowerCase() });
  }

  // inputs: the SAME read-side validation as document_read — openDocument
  // resolves the realpath, checks the secret paths on BOTH the requested and
  // the real paths, opens with O_NOFOLLOW, and fstats the fd; the copy comes
  // FROM THE FD (no symlink following after the checks).
  const inputs = [];
  const seenInputNames = new Set();
  try {
    for (const inp of a.inputs ?? []) {
      const o = await openDocument(inp, { locationDir });
      const base = path.basename(o.realpath);
      if (seenInputNames.has(base)) {
        await o.fd.close().catch(() => {});
        throw new DocError('INVALID_INPUT', `duplicate input basename: ${base} (rename one input)`);
      }
      seenInputNames.add(base);
      inputs.push({ ...o, base });
    }
  } catch (err) {
    for (const inp of inputs) await inp.fd.close().catch(() => {});
    throw err;
  }

  // staging: the data-root tmp/, mkdtemp (0700 by default), deleted
  // unconditionally in the finally (all three exit paths)
  const stamp = crypto.randomBytes(4).toString('hex');
  await fs.mkdir(TMP, { recursive: true, mode: 0o700 });
  const staging = await fs.mkdtemp(path.join(TMP, analyze ? 'analyze-' : 'author-'), { mode: 0o700 });
  const unit = scopeUnitName(`doc-author-${stamp}`);
  try {
    const workDir = path.join(staging, 'work');
    const outDir = path.join(staging, 'out');
    const inDir = path.join(staging, 'in');
    await fs.mkdir(workDir, { recursive: true });
    await fs.mkdir(outDir, { recursive: true });
    await fs.mkdir(inDir, { recursive: true });
    const scriptExt = lang === 'python' ? 'script.py' : 'script.typ';
    await fs.writeFile(path.join(workDir, scriptExt), scriptText);
    await fs.writeFile(path.join(workDir, '.matplotlibrc'), MATPLOTLIBRC);
    const inputShas = {};
    for (const inp of inputs) {
      const dest = path.join(inDir, inp.base);
      const rs = inp.fd.createReadStream({ autoClose: false });
      await pipeline(rs, fsSync.createWriteStream(dest, { mode: 0o600 }));
      inputShas[inp.base] = await sha256File(dest);
    }
    const scriptSha = crypto.createHash('sha256').update(scriptText).digest('hex');

    let inner;
    if (lang === 'python') {
      inner = '/author/venv/bin/python /work/script.py';
    } else {
      await fs.mkdir(path.join(workDir, '_pkg'), { recursive: true });
      await fs.mkdir(path.join(workDir, '_pkgcache'), { recursive: true });
      const outBase = path.basename(targets[0].finalPath);
      inner = '/author/typst compile --root /work --package-path /work/_pkg --package-cache-path /work/_pkgcache --font-path /usr/share/fonts /work/script.typ /out/' + outBase;
    }
    const envArgsList = [];
    for (const [k, v] of Object.entries(SANDBOX_ENV)) envArgsList.push('--setenv', k, v);
    // the declared outputs as sandbox paths — host paths are not visible
    // inside the sandbox (measured: GLM saved to the host path, then to the
    // cwd, before finding /out)
    envArgsList.push('--setenv', 'OUT_DIR', '/out');
    targets.forEach((t, i) => envArgsList.push('--setenv', `OUTPUT_${i + 1}`, `/out/${t.basename}`));
    const bwrapArgs = [
      // the minimal bind set — matching the read side's executable support
      // (/usr, /lib, /lib64, /bin); NOT the whole /etc and /sys (only
      // ld.so.cache + fonts, which the author tools need)
      '--unshare-all', '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
      '--hostname', 'docauthor', '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
      '--ro-bind', '/usr', '/usr',
      '--ro-bind', '/lib', '/lib',
      '--ro-bind', '/lib64', '/lib64',
      '--ro-bind', '/bin', '/bin',
      '--ro-bind', '/etc/ld.so.cache', '/etc/ld.so.cache',
      '--ro-bind', '/etc/fonts', '/etc/fonts',
      // LibreOffice (headless conversions, docx/pptx → pdf) reads its
      // registry and sofficerc from here; nothing else of /etc is needed
      ...(fsSync.existsSync('/etc/libreoffice') ? ['--ro-bind', '/etc/libreoffice', '/etc/libreoffice'] : []),
      '--ro-bind', AUTHOR_ENV, '/author/venv',
      '--ro-bind', TYPST_BIN, '/author/typst',
      '--ro-bind', AUTHOR_BIN, '/author/bin',
      '--ro-bind', inDir, '/in',
      '--ro-bind', path.join(ROOT_SKILLS()), '/skills',
      '--bind', workDir, '/work',
      // Typst resolves both /in/name and in/name inside its --root /work.
      // Expose the same validated, read-only inputs there; keep Python's /in.
      ...(lang === 'typst' ? ['--ro-bind', inDir, '/work/in'] : []),
      '--bind', outDir, '/out',
      '--chdir', '/work',
      ...envArgsList,
      '--', '/bin/bash', '-c', inner,
    ];
    // systemd-run resource shell (CPUWeight=20, MemoryMax=4G); the timeout
    // kills the WHOLE scope (systemctl kill), not just the systemd-run proc
    const scoped = ['--user', '--scope', '--quiet', '--unit', unit, '-p', 'CPUWeight=20', '-p', 'MemoryMax=4G', 'bwrap', ...bwrapArgs];
    let timedOut = false;
    let r;
    let degraded = null;
    // Without a user bus systemd-run cannot make the scope ("Failed to connect to bus"): run the same sandbox at low
    // priority without the CPU/memory scope, as the parse runner does, and say so, instead of failing every script
    const scope = await scopeAvailable();
    if (!scope) {
      r = await runChild('nice', ['-n', '10', 'bwrap', ...bwrapArgs], { timeoutMs: TIMEOUT_MS });
      timedOut = Boolean(r.timedOut);
      degraded = 'resource scope unavailable (no user systemd bus): ran at nice 10 without the CPU/memory limits';
    } else {
      const timer = setTimeout(() => {
        timedOut = true;
        systemctlRun('systemctl', ['--user', 'kill', '--signal=SIGKILL', unit], { timeoutMs: 5000 }).catch(() => {});
      }, TIMEOUT_MS);
      try {
        r = await systemctlRun('systemd-run', scoped, { timeoutMs: TIMEOUT_MS + 10_000 });
      } finally {
        clearTimeout(timer);
      }
    }
    const stdoutMax = analyze ? ANALYZE_STDOUT_MAX : OUTPUT_STD_MAX;
    const stdoutFull = String(r.stdout ?? '');
    const stdout = stdoutFull.slice(0, stdoutMax);
    const stderr = String(r.stderr ?? '').slice(0, OUTPUT_STD_MAX);
    if (r.code !== 0) {
      // a file error on an absolute path outside the sandbox layout means the
      // script used a host path
      const hostPath = [...stderr.matchAll(/(?:No such file or directory|Read-only file system|Permission denied):\s*'(\/[^']+)'/g)]
        .some((m) => !/^\/(in|out|work|skills|author)(\/|$)/.test(m[1]));
      const hint = hostPath ? ' — hint: the sandbox cannot see host paths; read inputs from /in/<name> and save outputs to /out/<name> (env OUTPUT_1, OUTPUT_2 …)' : '';
      throw new DocError('SCRIPT_FAILED', `script exited ${r.code}${timedOut ? ' (timeout, scope killed)' : ''}: ${stderr.slice(-600)}${hint}`);
    }
    const authorEnv = await authorEnvVersions();

    if (analyze) {
      // read-only: return stdout + images saved under /out; nothing is written
      const names = (await fs.readdir(outDir)).sort();
      const images = [];
      const discarded = [];
      let total = 0;
      for (const n of names) {
        const mime = IMAGE_MIMES[path.extname(n).toLowerCase()];
        const st = await fs.lstat(path.join(outDir, n));
        if (!st.isFile()) { discarded.push({ name: n, reason: 'not a regular file' }); continue; }
        if (!mime) { discarded.push({ name: n, reason: 'not an image (analysis writes nothing to the host)' }); continue; }
        if (images.length >= ANALYZE_IMAGE_MAX) { discarded.push({ name: n, reason: `more than ${ANALYZE_IMAGE_MAX} images` }); continue; }
        if (st.size > ANALYZE_IMAGE_READ_MAX_BYTES) { discarded.push({ name: n, reason: `image file over ${ANALYZE_IMAGE_READ_MAX_BYTES / 1048576} MiB` }); continue; }
        let buf = await fs.readFile(path.join(outDir, n));
        let shown = { mime };
        const size = imageSize(buf);
        if (needsPreparation({ width: size?.width, height: size?.height, bytes: buf.length }, limits)) {
          // over the model's side, pixel or byte limit: the same picture, fitted (lossless first, JPEG before smaller)
          let p;
          try { p = await prepareImageBuffer({ buf, ext: path.extname(n).slice(1).toLowerCase(), limits }); } catch (e) {
            discarded.push({ name: n, reason: `could not be prepared for the model: ${String(e?.message ?? e).slice(0, 160)}` });
            continue;
          }
          buf = await fs.readFile(p.path);
          shown = {
            mime: p.mime, width: p.w, height: p.h,
            prepared: { source_width: p.src_w, source_height: p.src_h, source_bytes: st.size, encoding: p.format, quality: p.quality, subsampling: p.subsampling, reduced_by: p.reduced ?? [] },
          };
        }
        if (total + buf.length > ANALYZE_IMAGES_TOTAL_BYTES) { discarded.push({ name: n, reason: `over the ${Math.round((ANALYZE_IMAGES_TOTAL_BYTES / 1048576) * 10) / 10} MiB image budget of one call (the images before it took it)` }); continue; }
        total += buf.length;
        images.push({ name: n, ...shown, bytes: buf.length, sha256: crypto.createHash('sha256').update(buf).digest('hex'), data: buf.toString('base64') });
      }
      return {
        mode, images, discarded, stdout, stdout_truncated: stdoutFull.length > stdoutMax, stderr,
        scriptSha, inputShas, authorEnv, unit, ...(degraded ? { degraded } : {}),
      };
    }

    // collect ONLY the declared outputs
    const collected = [];
    for (const t of targets) {
      // /out/<basename> is the contract; a file saved under the same name in
      // the working directory (/work, the cwd) is accepted too
      let buf = null;
      for (const cand of [path.join(outDir, t.basename), path.join(workDir, t.basename)]) {
        try {
          const st0 = await fs.lstat(cand);
          if (st0.isFile()) { buf = await fs.readFile(cand); break; }
        } catch { /* try the next location */ }
      }
      if (!buf) {
        const list = async (d) => (await fs.readdir(d).catch(() => [])).filter((n) => !n.startsWith('.') && !['script.py', 'script.typ', '_pkg', '_pkgcache'].includes(n)).slice(0, 12);
        throw new DocError('OUTPUT_MISSING', `declared output ${t.basename} was not produced: save it as /out/${t.basename} (env OUTPUT_${targets.indexOf(t) + 1}); /out has [${(await list(outDir)).join(', ')}], the working dir /work has [${(await list(workDir)).join(', ')}]`);
      }
      let st = null;
      try { st = await fs.lstat(t.finalPath); } catch { /* absent */ }
      // loss guard (OOXML): compare against the file being replaced, else the
      // single same-format input the script edited
      const ext = path.extname(t.finalPath).toLowerCase().slice(1);
      let preservation = null;
      let baseline = null;
      if (OOXML_EXTS.has(ext)) {
        let baselineLabel = null;
        if (st && st.isFile()) {
          baseline = await fs.readFile(t.finalPath);
          baselineLabel = 'existing target';
        } else {
          const same = inputs.filter((i) => path.extname(i.base).toLowerCase() === `.${ext}`);
          if (same.length === 1) {
            baseline = await fs.readFile(path.join(inDir, same[0].base));
            baselineLabel = `input ${same[0].base}`;
          }
        }
        if (baseline) {
          const before = ooxmlInventory(baseline);
          const after = ooxmlInventory(buf);
          if (before && !after) throw new DocError('OUTPUT_INVALID', `output ${t.basename} is not a readable ${ext} package`);
          const cmp = comparePreservation(before, after);
          const replacing = baselineLabel === 'existing target';
          preservation = { baseline: baselineLabel, before, after, lost: cmp.lost, blocking: replacing };
          // Replacing a file: a shrinking part inventory blocks the write.
          // A NEW file derived from a same-format input may legitimately hold
          // less (a summary deck, one extracted sheet) — reported, not blocked.
          if (!cmp.ok && replacing && a.allow_loss !== true) {
            const what = Object.entries(cmp.lost).map(([k, v]) => `${k} ${v.before}→${v.after}`).join(', ');
            throw new DocError('LOSS_DETECTED', `${t.basename} would lose content compared with the ${baselineLabel}: ${what}. Nothing was written. If this removal is intended pass allow_loss: true; otherwise modify the original package in place instead of rebuilding it from extracted data (e.g. openpyxl load_workbook + save, docx.Document(path) + save — not pandas to_excel or a fresh Document/Presentation).`);
          }
        }
      }
      // xlsx: LibreOffice computes every formula (openpyxl stores none) and
      // the result is checked for error cells; recalculate:true keeps the
      // recalculated copy (cached values) if the round-trip loses no parts
      let formulaCheck = null;
      // every OOXML workbook is checked; storing LibreOffice's recalculated copy is for .xlsx only, as its round-trip
      // writes a plain workbook that would strip a macro-enabled one
      if (['xlsx', 'xlsm', 'xltx', 'xltm'].includes(ext)) {
        const fc = await xlsxFormulaCheck(buf);
        if (!fc) formulaCheck = { unavailable: 'LibreOffice not installed — formulas are not computed; open the file in Excel/LibreOffice to see results' };
        else if (fc.error) formulaCheck = { error: fc.error };
        else {
          formulaCheck = { engine: `LibreOffice ${fc.version}`, formulas: fc.formulas, errors: fc.errors, uncomputed: fc.uncomputed, uncached: fc.uncached ?? null, sample: fc.sample, recalculated: false };
          if (a.recalculate === true && fc.formulas > 0 && ext !== 'xlsx') {
            formulaCheck.recalculate_skipped = `recalculated results are stored for .xlsx only: LibreOffice's round-trip would turn this .${ext} into a plain workbook`;
          } else if (a.recalculate === true && fc.formulas > 0) {
            const cmp = comparePreservation(ooxmlInventory(buf), ooxmlInventory(fc.recalculated));
            if (cmp.ok) {
              buf = fc.recalculated;
              formulaCheck.recalculated = true;
            } else {
              formulaCheck.recalculate_skipped = `the LibreOffice round-trip would drop ${Object.keys(cmp.lost).join(', ')}; kept the original output`;
            }
          }
        }
      }
      // package integrity / redline completeness / formula lint (quality.js)
      const qa = await packageQa({ buf, ext, baselineBuf: baseline });
      const sha256 = crypto.createHash('sha256').update(buf).digest('hex');
      // backup + atomic write
      let backup = null;
      if (st && st.isFile()) {
        const backupDir = path.join(os.homedir(), 'backups/controlled-writes');
        await fs.mkdir(backupDir, { recursive: true });
        const backupPath = path.join(backupDir, `${Date.now()}-${t.basename}`);
        await fs.copyFile(t.finalPath, backupPath);
        backup = backupPath;
      }
      const tmpTarget = path.join(t.parent, `.${t.basename}.tmp-${stamp}`);
      const fh = await fs.open(tmpTarget, 'w');
      await fh.writeFile(buf);
      await fh.sync();
      await fh.close();
      await fs.rename(tmpTarget, t.finalPath);
      await fs.chmod(t.finalPath, 0o644 & ~process.umask());
      collected.push({ path: t.finalPath, bytes: buf.length, sha256, backup, format: t.format, preservation, formula_check: formulaCheck, qa });
    }
    return { mode, collected, stdout, stderr, scriptSha, inputShas, authorEnv, staging, unit, ...(degraded ? { degraded } : {}) };
  } finally {
    await stopScope(unit).catch(() => {});
    // the bwrap mount release can lag the kill — retry the staging removal
    for (let i = 0; i < 10; i++) {
      await fs.rm(staging, { recursive: true, force: true }).catch(() => {});
      let gone = false;
      try { await fs.access(staging); } catch { gone = true; }
      if (gone) break;
      await new Promise((res) => setTimeout(res, 500));
    }
    for (const inp of inputs) { await inp.fd.close().catch(() => {}); }
  }
}

let envVersionsMemo = null;
async function authorEnvVersions() {
  if (envVersionsMemo) return envVersionsMemo;
  const py = await runChild(AUTHOR_ENV + '/bin/python', ['-c', [
    'import importlib.metadata as m, sys',
    'v = {"python": sys.version.split()[0]}',
    'for p in ("python-docx","python-pptx","openpyxl","pandas","matplotlib","pypdf","pdfplumber","reportlab","pikepdf"):',
    '    try: v[p] = m.version(p)',
    '    except Exception: v[p] = None',
    'import json; print(json.dumps(v))',
  ].join('\n')], { timeoutMs: 15000 });
  let versions = {};
  try { versions = JSON.parse(String(py.stdout).trim().split('\n').pop()); } catch { /* optional */ }
  const typst = (await runChild(TYPST_BIN, ['--version'], { timeoutMs: 5000 })).stdout?.trim() ?? null;
  const pandoc = (await runChild(path.join(AUTHOR_BIN, 'pandoc'), ['--version'], { timeoutMs: 5000 })).stdout?.split('\n')[0]?.trim() || null;
  envVersionsMemo = { ...versions, typst, pandoc };
  return envVersionsMemo;
}

function ROOT_SKILLS() {
  // the skill scripts dir (this repo's skill/ tree, deployed layout):
  // the release payload ships skill/document-author-*/scripts — mounted ro.
  return path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'skill');
}
