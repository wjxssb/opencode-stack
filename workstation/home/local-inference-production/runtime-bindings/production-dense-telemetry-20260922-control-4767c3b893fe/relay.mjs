import http from 'node:http';
import { readFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';

const HOP = new Set(['connection', 'keep-alive', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade']);
function headers(source) {
  const excluded = new Set([...HOP, ...String(source.connection ?? '').toLowerCase().split(',').map(s => s.trim())]);
  return Object.fromEntries(Object.entries(source).filter(([key]) => !excluded.has(key.toLowerCase())));
}
function failure(code, id) {
  const messages = {
    qwen_backend_unavailable: 'Qwen is temporarily unavailable or restarting. Retry after the service is ready.',
    qwen_stream_interrupted: 'Qwen stopped before completing this response. The partial response is incomplete.',
    qwen_backend_error: 'Qwen closed the connection before returning a complete response.',
  };
  return { error: { message: messages[code], type: 'server_error', code, request_id: id } };
}
function recoveryState(path) {
  try {
    const state = JSON.parse(readFileSync(path, 'utf8'));
    return { phase: state.phase, reason: String(state.reason ?? '').slice(0, 512) };
  } catch { return { phase: 'unknown' }; }
}

export function createRelay({ upstreamPort = 18096, statePath,
  connectTimeoutMs = 3000, heartbeatMs = 15_000, log = row => console.log(JSON.stringify(row)) } = {}) {
  const server = http.createServer(async (req, res) => {
    const id = randomUUID();
    let upstream, response, heartbeatTimer, connected = false, finished = false, lastWriteAt = Date.now();
    const write = async data => {
      if (res.destroyed) throw new Error('client disconnected');
      lastWriteAt = Date.now();
      if (!res.write(data)) await new Promise((resolve, reject) => {
        const cleanup = () => { res.off('drain', drained); res.off('close', closed); };
        const drained = () => { cleanup(); resolve(); };
        const closed = () => { cleanup(); reject(new Error('client disconnected')); };
        res.once('drain', drained); res.once('close', closed);
      });
    };
    const record = (code, status) => log({ at: new Date().toISOString(), request_id: id,
      method: req.method, path: req.url?.split('?')[0], status, code });
    const jsonError = (code, status) => {
      if (res.destroyed || res.writableEnded) return;
      const value = failure(code, id);
      if (status === 503 && statePath) value.error.recovery = recoveryState(statePath);
      const data = JSON.stringify(value);
      res.writeHead(status, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data),
        'cache-control': 'no-store', 'x-request-id': id, ...(status === 503 ? { 'retry-after': '30' } : {}) });
      res.end(data); record(code, status);
    };
    const cancel = () => {
      if (!finished) { upstream?.destroy(); response?.destroy(); }
    };
    req.on('aborted', cancel);
    req.on('error', cancel);
    res.on('error', cancel);
    res.on('close', cancel);
    try {
      const requestHeaders = headers(req.headers);
      requestHeaders.host = `127.0.0.1:${upstreamPort}`;
      // Do not ask the backend for compressed SSE: framing must remain visible.
      requestHeaders['accept-encoding'] = 'identity';
      response = await new Promise((resolve, reject) => {
        upstream = http.request({ hostname: '127.0.0.1', port: upstreamPort,
          method: req.method, path: req.url, headers: requestHeaders, agent: false }, resolve);
        const timer = setTimeout(() => upstream.destroy(new Error('backend connect timeout')), connectTimeoutMs);
        upstream.on('socket', socket => {
          socket.once('connect', () => { connected = true; clearTimeout(timer); });
        });
        upstream.on('error', reject);
        upstream.on('close', () => clearTimeout(timer));
        req.pipe(upstream);
      });
      const responseHeaders = headers(response.headers);
      responseHeaders['x-request-id'] = id;
      const sse = /^text\/event-stream\b/i.test(String(response.headers['content-type'] ?? ''));
      if (!sse) {
        // JSON/error responses are checked before publishing HTTP success.
        const pieces = []; let size = 0, largeStreaming = false;
        for await (const piece of response) {
          size += piece.length;
          if (!largeStreaming && size <= 32 * 2**20) pieces.push(piece);
          else {
            // Large logprob/embedding payloads remain supported without an
            // unbounded RAM buffer. Once headers are sent, a truncated large
            // HTTP response necessarily retains normal connection-error semantics.
            if (!largeStreaming) {
              res.writeHead(response.statusCode, responseHeaders);
              for (const saved of pieces) await write(saved);
              pieces.length = 0; largeStreaming = true;
            }
            await write(piece);
          }
        }
        if (!response.complete) throw new Error('incomplete backend HTTP response');
        if (largeStreaming) { finished = true; res.end(); return; }
        const body = Buffer.concat(pieces);
        if (req.method !== 'HEAD') responseHeaders['content-length'] = body.length;
        res.writeHead(response.statusCode, responseHeaders);
        finished = true; res.end(body); return;
      }
      delete responseHeaders['content-length'];
      responseHeaders['cache-control'] = 'no-cache';
      res.writeHead(response.statusCode, responseHeaders); res.flushHeaders();
      // A queued request or long prefill can legitimately emit no tokens.
      // SSE comments keep the transport alive without asserting GPU progress
      // or completion; the existing inference watchdog still owns recovery.
      const heartbeat = async () => {
        if (finished || res.destroyed) return;
        try {
          if (Date.now() - lastWriteAt >= heartbeatMs) await write(': qwen keep-alive\n\n');
          if (!finished && !res.destroyed) heartbeatTimer = setTimeout(heartbeat, heartbeatMs);
        } catch { cancel(); }
      };
      heartbeatTimer = setTimeout(heartbeat, heartbeatMs);
      const path = req.url?.split('?')[0] ?? '';
      const completion = /\/(?:chat\/)?completions$/.test(path);
      const responses = /\/responses$/.test(path);
      let buffer = Buffer.alloc(0), sawDone = false, sawError = false;
      try {
        for await (const piece of response) {
          buffer = Buffer.concat([buffer, piece]);
          while (buffer.length) {
            const lf = buffer.indexOf('\n\n'), crlf = buffer.indexOf('\r\n\r\n');
            const useCRLF = crlf >= 0 && (lf < 0 || crlf < lf);
            const index = useCRLF ? crlf : lf;
            if (index < 0) break;
            const end = index + (useCRLF ? 4 : 2);
            const frame = buffer.subarray(0, end); buffer = buffer.subarray(end);
            const data = frame.toString('utf8').split(/\r?\n/)
              .filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
            if (data.trim() === '[DONE]') sawDone = true;
            else if (data) { try {
              const value = JSON.parse(data);
              if (value.error) sawError = true;
              if (responses && ['response.completed', 'response.failed', 'response.incomplete'].includes(value.type)) sawDone = true;
            } catch {} }
            await write(frame);
          }
          if (buffer.length > 8 * 2**20) throw new Error('backend SSE frame exceeds 8 MiB');
        }
        if (!response.complete || buffer.length || ((completion || responses) && !sawDone && !sawError))
          throw new Error('backend SSE ended without its terminal event');
      } catch (error) {
        if (!res.destroyed && !sawDone && !sawError) {
          // Only complete events were forwarded. Discard a truncated frame,
          // then publish an explicit error; never fabricate a successful stop.
          await write(`data: ${JSON.stringify(failure('qwen_stream_interrupted', id))}\n\n`);
          record('qwen_stream_interrupted', 502);
        }
      } finally {
        response.destroy(); finished = true; res.end();
      }
    } catch (error) {
      if (!res.headersSent) jsonError(connected ? 'qwen_backend_error' : 'qwen_backend_unavailable', connected ? 502 : 503);
      else res.destroy();
    } finally {
      clearTimeout(heartbeatTimer);
      req.unpipe(upstream); req.resume();
      finished = true; upstream?.destroy(); response?.destroy();
    }
  });
  // Long prefills are governed by the existing progress watchdog, not total
  // HTTP duration. No request is retried or replayed by this relay.
  server.requestTimeout = 0;
  server.headersTimeout = 60_000;
  return server;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const port = Number(process.env.QWEN_RELAY_PORT ?? 18094);
  const upstreamPort = Number(process.env.QWEN_RELAY_UPSTREAM_PORT ?? 18096);
  if (![port, upstreamPort].every(value => Number.isInteger(value) && value >= 0 && value <= 65535)) throw new Error('invalid relay port');
  const server = createRelay({ upstreamPort, statePath: '/home/frank/nvidia-dense-runtime/production-dense-telemetry-20260922/state/graph-prefix/active.json' });
  server.listen(port, '127.0.0.1', () => console.log(`QWEN_HTTP_RELAY_READY 127.0.0.1:${server.address().port} -> 127.0.0.1:${upstreamPort}`));
  for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => server.close(() => process.exit(0)));
}
