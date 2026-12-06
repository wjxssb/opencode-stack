// bwrap sandbox construction for the opencode-document backend.
//
// Layout (proven by backend/sandbox-selftest.sh, Phase 1):
//   bwrap --unshare-all --die-with-parent --new-session --cap-drop ALL
//         --clearenv --dev /dev --proc /proc --tmpfs /tmp
//   ro:   /usr /lib /lib64 /bin /etc /sys, venv, config.yaml, model base dir
//   rw:   /work (job scratch), models/.locks (scratch)
//   MINERU_HOME = /work/home/.mineru (tmpfs, per-job; CAS is authoritative)
//
// Isolation invariants (NOT downgradable):
//   - no /dev/nvidia*, no /dev/dri, no /dev/kfd  (device namespace)
//   - network namespace unshared (no network)
//   - all caps dropped, env cleared (whitelist below)
// Resource limits (systemd scope) are downgradable; bwrap is not.
import path from 'node:path';
import { VENV, SBX_WORK, SBX_HOME } from './paths.js';
import { runChild } from './util.js';

const ROOT_RO_BINDS = ['/usr', '/lib', '/lib64', '/bin', '/etc', '/sys'];

// Whitelisted sandbox environment (everything else is dropped by --clearenv).
export function sandboxEnv() {
  return {
    PATH: `${VENV}/bin:/usr/bin:/bin`,
    HOME: SBX_HOME,

    // override the host-absolute base_dir from config.yaml to the sandbox bind

    LANG: 'C.UTF-8',

    HF_HUB_OFFLINE: '1',
    TRANSFORMERS_OFFLINE: '1',
    HF_HUB_DISABLE_TELEMETRY: '1',
    CUDA_VISIBLE_DEVICES: '',
    NVIDIA_VISIBLE_DEVICES: 'void',
    HIP_VISIBLE_DEVICES: '',
    ROCR_VISIBLE_DEVICES: '',
    VK_ICD_FILENAMES: '/nonexistent',
    VK_DRIVER_FILES: '/nonexistent',
    GGML_VK_VISIBLE_DEVICES: '',
    OMP_NUM_THREADS: '8',
  };
}

// Namespace + root binds shared by every sandbox invocation.
export function baseBwrapArgs() {
  const args = [
    '--unshare-all',
    '--die-with-parent',
    '--new-session',
    '--hostname', 'docsandbox',
    '--cap-drop', 'ALL',
    '--clearenv',
    '--dev', '/dev',
    '--proc', '/proc',
    '--tmpfs', '/tmp',
  ];
  for (const p of ROOT_RO_BINDS) args.push('--ro-bind', p, p);
  return args;
}

// Job-specific binds on top of baseBwrapArgs().
// hostPaths: work (rw -> /work), locks (rw -> $MINERU_HOME/models/.locks).
// Flash + txt and Poppler precheck do not load models: give them an empty per-job model directory. Basic/OCR keep
// the required read-only model bind. Neither path changes the network/device isolation or the offline env.
export function jobBwrapArgs({ work, locks, needsModels = true }) {
  const args = baseBwrapArgs();
  args.push('--bind', work, SBX_WORK);
  args.push('--ro-bind', VENV, VENV);
  return args;
}

// Environment as explicit --setenv args (bwrap --clearenv wipes inherited
// env; only whitelisted vars survive).
export function envArgs(env = sandboxEnv()) {
  const args = [];
  for (const [k, v] of Object.entries(env)) args.push('--setenv', k, v);
  return args;
}

// Full argv for a parse invocation inside the sandbox.
// hostWork = host dir bound to /work; the staged input must be at
// <hostWork>/in/input.<ext> and passed as inputSbx (sandbox path).
//
// ocrMode is ALWAYS passed explicitly (mineru-kit default is `auto`):
//   flash -> 'txt'  : the only zero-model path (flash_txt_mode = effort==flash
//                     && parse_mode==txt); native text layer only, so scanned
//                     pages yield no text and the quality gate routes them to
//                     basic (plan §4.3, source: mineru/kit/commands/parse.py).
//   basic -> 'auto' : per-document classify() (txt for electronic pages,
//                     ocr for scanned) — the source default, source-verified.
// fakeMineru is a test hook: when set (by runner.js from the
// OPENCODE_DOCUMENT_FAKE_MINERU env var, off by default) the venv
// mineru-kit is replaced by a deterministic stub copied into /work.
export function buildParseInvocation({ hostWork, locks, tier, pages, ocrMode, inputSbx, fakeMineru }) {
  if (!['txt', 'auto', 'ocr'].includes(ocrMode)) {
    throw new Error(`buildParseInvocation: invalid ocrMode ${ocrMode}`);
  }
  if (!['flash','basic'].includes(tier)) throw new Error('invalid internal parse tier');
  if (!fakeMineru && (tier !== 'flash' || !/\.(doc|docx|ppt|pptx|xls|xlsx|rtf|odt|ods|odp|epub|html|csv|tsv|mhtml|ofd)$/.test(inputSbx ?? '')))
    throw new Error('GPU_DOCUMENT_REQUIRED: local parsing accepts deterministic Office/EPUB/HTML/CSV only');
  const program = fakeMineru
    ? ['/usr/bin/python3', fakeMineru]
    : [`${VENV}/bin/python`, '/work/native_document.py'];
  const parseArgs = fakeMineru ? [
    ...program, 'parse', inputSbx ?? '/work/in/input.pdf', '-o', '/work/out', '-f', 'middle_json', '--tier', tier, '--ocr-mode', ocrMode,
  ] : [...program, inputSbx ?? '/work/in/input.pdf', '/work/out'];
  if (pages && fakeMineru) parseArgs.push('-p', pages);
  return {
    cmd: 'bwrap',
    args: [...jobBwrapArgs({ work: hostWork, locks, needsModels: !fakeMineru && !(tier === 'flash' && ocrMode === 'txt') }),
      ...envArgs(), '--', ...parseArgs],
    env: sandboxEnv(), // recorded in job records; bwrap applies via --setenv
  };
}

// Poppler precheck invocation (pdfinfo + pdftotext + pdfimages -list) on the
// staged input, written to <hostWork>/precheck/{info,text,images}.txt.
// PDF-only. Runs sandboxed like every other untrusted-file operation.
export function buildPrecheckInvocation({ hostWork, locks, inputSbx }) {
  const script = [
    'mkdir -p /work/precheck',
    `pdfinfo ${inputSbx} > /work/precheck/info.txt 2> /work/precheck/pdfinfo.err || true`,
    `pdfinfo -f 1 -l 9999 ${inputSbx} > /work/precheck/pages.txt 2>> /work/precheck/pdfinfo.err || true`,
    `pdftotext ${inputSbx} /work/precheck/text.txt 2> /work/precheck/pdftotext.err || true`,
    `pdfimages -list ${inputSbx} > /work/precheck/images.txt 2> /work/precheck/pdfimages.err || true`,
    'echo PRECHECK-DONE',
  ].join('\n');
  return {
    cmd: 'bwrap',
    args: [...jobBwrapArgs({ work: hostWork, locks, needsModels: false }), ...envArgs(), '--', 'bash', '-c', script],
    env: sandboxEnv(),
  };
}

// Lightweight probe used by document_status(selftest) and plugin load:
// proves device isolation + no network, without running any model (~2 s).
export async function sandboxSelftest() {
  const which = await runChild('bwrap', ['--version'], { timeoutMs: 5000 });
  if (which.spawnError || which.code !== 0) {
    return { ok: false, code: 'SANDBOX_UNAVAILABLE', detail: 'bwrap not executable' };
  }
  const probeScript = [
    'if ls /dev | grep -Eq "nvidia|dri|kfd"; then echo GPU-DEVICE-VISIBLE; exit 1; fi',
    'if python3 -c "import socket; s=socket.socket(); s.settimeout(2); s.connect((\'1.1.1.1\',443))" 2>/dev/null; then echo NET-REACHABLE; exit 1; fi',
    'echo probe-ok',
  ].join('\n');
  const probe = await runChild('bwrap', [
    ...baseBwrapArgs(),
    '--', 'bash', '-c', probeScript,
  ], { timeoutMs: 15000 });
  if (probe.code !== 0 || !probe.stdout.includes('probe-ok')) {
    return { ok: false, code: 'SANDBOX_SELFTEST_FAILED', detail: (probe.stderr || probe.stdout).slice(0, 200) };
  }
  return { ok: true, detail: 'device-isolation+no-network' };
}
