import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { VisualError, checkAbort } from '../core/contracts.js';

const workerPath = fileURLToPath(new URL('../../worker/pixels.py', import.meta.url));

/** A single bounded child; cancellation and timeout wait for process exit. */
export function runPixelWorker(request, { signal, timeoutMs = 30_000, maxOutput = 2_000_000 } = {}) {
  checkAbort(signal);
  if (!Number.isFinite(timeoutMs) || timeoutMs < 1 || timeoutMs > 30_000) {
    throw new VisualError('INVALID_WORKER_TIMEOUT', 'Worker deadline must be between 1 and 30000 ms');
  }
  const input = JSON.stringify(request);
  if (Buffer.byteLength(input) > 2_000_000) throw new VisualError('WORKER_INPUT_LIMIT', 'Image worker input exceeds 2 MB');
  return new Promise((resolve, reject) => {
    const child = spawn('/usr/bin/python3', ['-I', workerPath], {
      stdio: ['pipe', 'pipe', 'pipe'],
      env: { PATH: '/usr/bin:/bin', LANG: 'C.UTF-8', OPENBLAS_NUM_THREADS: '1', OMP_NUM_THREADS: '1' },
    });
    let stdout = '', stderr = '', stdoutBytes = 0, terminalError = null, settled = false;
    const stop = error => { terminalError ??= error; child.kill('SIGKILL'); };
    const abort = () => stop(new VisualError('CANCELLED', 'Image analysis cancelled', 'recoverable'));
    const timer = setTimeout(() => stop(new VisualError('WORKER_TIMEOUT', 'Image analysis exceeded its wall deadline', 'recoverable')), timeoutMs);
    signal?.addEventListener('abort', abort, { once: true });
    // Covers cancellation between the initial check and listener registration.
    if (signal?.aborted) abort();
    const finish = (error, value) => {
      if (settled) return;
      settled = true; clearTimeout(timer); signal?.removeEventListener('abort', abort);
      if (error) reject(error); else resolve(value);
    };
    child.on('error', error => finish(new VisualError('WORKER_START_FAILED', error.message)));
    child.stdout.on('data', chunk => {
      stdoutBytes += chunk.length;
      if (stdoutBytes > maxOutput) stop(new VisualError('WORKER_OUTPUT_LIMIT', `Image worker output exceeds ${maxOutput / 1e6} MB`));
      else stdout += chunk.toString('utf8');
    });
    child.stderr.on('data', chunk => { if (stderr.length < 4096) stderr += chunk.toString('utf8').slice(0, 4096 - stderr.length); });
    child.stdin.on('error', error => {
      if (error.code !== 'EPIPE') stop(new VisualError('WORKER_INPUT_FAILED', error.message));
    });
    child.on('close', code => {
      if (terminalError) return finish(terminalError);
      let parsed;
      try { parsed = JSON.parse(stdout); }
      catch { return finish(new VisualError('WORKER_FAILED', 'Image worker did not produce valid JSON', 'fatal', { exit_code: code, stderr })); }
      if (parsed.error?.code === 'SOURCE_DETAIL_BUDGET') return finish(new VisualError('SOURCE_DETAIL_BUDGET',
        'Native detail exceeds its view budget. Request a listed smaller bbox from the same source artifact; no resized detail was returned.',
        'recoverable', parsed.error.details));
      if (parsed.error?.code === 'SOURCE_PRECISION_UNSUPPORTED') return finish(new VisualError('SOURCE_PRECISION_UNSUPPORTED',
        'Native source mode/bit depth cannot be emitted as a lossless PNG detail by this decoder. No converted detail was returned; recover the source artifact or request its whole unchanged PNG when available and within budget.',
        'recoverable', parsed.error.details));
      if (code !== 0 || !parsed.ok) return finish(new VisualError('WORKER_FAILED', parsed.error?.message ?? 'Image worker failed', 'fatal', { exit_code: code, type: parsed.error?.type }));
      finish(null, parsed.result);
    });
    child.stdin.end(input);
  });
}
