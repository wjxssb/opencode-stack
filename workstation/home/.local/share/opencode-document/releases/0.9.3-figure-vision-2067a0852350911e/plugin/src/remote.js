// Basic-tier parsing on Debian's V100 (opencode-rag, PROTOCOL.md 1.0): PP-DocLayoutV3 + GLM-OCR, reached through the
// SSH-forwarded Unix socket. The answer is rewritten as MinerU middle_json (the 4.0.7 block shapes parse-index.js reads), so
// the router, cache, gate and every tool see the same structure whichever engine parsed the page.
//
// A missing socket or token, a typed refusal (GPU_HOT, GPU_LOST, GPU_BUSY, QUEUE_FULL, ...), or an expired wait returns
// {ok:false, code}; the caller surfaces the failure without invoking a local OCR model. The document leaves this host only
// over the SSH link, and opencode-rag deletes it once parsed.
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

export const REMOTE_SOCKET = process.env.OPENCODE_DOCUMENT_RAG_SOCKET
  ?? path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${os.userInfo().uid}`, 'opencode-rag', 'rag.sock');
export const REMOTE_TOKEN = process.env.OPENCODE_DOCUMENT_RAG_TOKEN ?? path.join(os.homedir(), '.local', 'state', 'opencode-rag', 'client.token');
const env = (name, dflt) => (process.env[name] ? Number(process.env[name]) : dflt);
export const REMOTE_WAIT_MS = () => env('OPENCODE_DOCUMENT_REMOTE_WAIT_MS', 20_000);   // queued for the card at most this long
export const REMOTE_TOTAL_MS = () => env('OPENCODE_DOCUMENT_REMOTE_TOTAL_MS', 170_000); // within the basic tier's 180 s budget

export function remoteEnabled() {
  const v = process.env.OPENCODE_DOCUMENT_REMOTE;
  if (v === 'off' || v === '0') return false;
  if (v === 'on' || v === '1') return true;
  // hermetic test layouts (data root under the system temp dir) never reach the live service unless asked to
  const root = process.env.OPENCODE_DOCUMENT_ROOT;
  return !(root && path.resolve(root).startsWith(os.tmpdir().replace(/\/+$/, '') + path.sep));
}

class Conn {
  constructor(sock) {
    this.sock = net.createConnection(sock);
    this.buf = Buffer.alloc(0);
    this.waiters = [];
    this.error = null;
    this.sock.on('data', (d) => { this.buf = Buffer.concat([this.buf, d]); this.drain(); });
    this.sock.on('error', (e) => { this.error = e; this.fail(); });
    this.sock.on('close', () => { this.error ??= new Error('closed'); this.fail(); });
  }
  ready() {
    return new Promise((resolve, reject) => {
      this.sock.once('connect', resolve);
      this.sock.once('error', reject);
    });
  }
  fail() { while (this.waiters.length) this.waiters.shift().reject(this.error); }
  drain() {
    while (this.waiters.length && this.buf.length >= 5) {
      const n = this.buf.readUInt32BE(1);
      if (this.buf.readUInt8(0) !== 0x4a || n > 8 * 1024 * 1024) {
        this.error = Object.assign(new Error('invalid remote frame'), { code: 'BAD_RESULT' });
        this.fail();
        this.sock.destroy();
        return;
      }
      if (this.buf.length < 5 + n) return;
      const body = this.buf.subarray(5, 5 + n);
      this.buf = this.buf.subarray(5 + n);
      let value;
      try { value = JSON.parse(body.toString('utf8')); }
      catch {
        this.error = Object.assign(new Error('invalid remote JSON'), { code: 'BAD_RESULT' });
        this.fail();
        this.sock.destroy();
        return;
      }
      this.waiters.shift().resolve(value);
    }
  }
  send(obj, binary) {
    const body = Buffer.from(JSON.stringify(obj), 'utf8');
    const head = Buffer.alloc(5); head.writeUInt8(0x4a, 0); head.writeUInt32BE(body.length, 1);
    const parts = [head, body];
    if (binary) { const h2 = Buffer.alloc(5); h2.writeUInt8(0x42, 0); h2.writeUInt32BE(binary.length, 1); parts.push(h2, binary); }
    this.sock.write(Buffer.concat(parts));
  }
  recv(timeoutMs) {
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(Object.assign(new Error('timeout'), { code: 'DEADLINE' })), timeoutMs);
      this.waiters.push({ resolve: (v) => { clearTimeout(t); resolve(v); }, reject: (e) => { clearTimeout(t); reject(e); } });
      this.drain();
    });
  }
  async call(obj, timeoutMs, binary) { this.send(obj, binary); return this.recv(timeoutMs); }
  close() { this.sock.destroy(); }
}

let pinnedParser = null;
export async function remoteParserIdentity() {
  const st = await fs.stat(REMOTE_TOKEN);
  if (!st.isFile() || st.mode & 0o077) throw Object.assign(new Error('credential not private'), { code: 'TOKEN_NOT_PRIVATE' });
  const token = (await fs.readFile(REMOTE_TOKEN, 'utf8')).trim();
  const conn = new Conn(REMOTE_SOCKET);
  try {
    await conn.ready();
    const welcome = await conn.call({ type: 'hello', protocol: [1], token, client: { name: 'document-identity', version: '0.8.0' } }, 5_000);
    const identity = welcome.tiers?.find((t) => t.tier === 'parse')?.parser;
    if (welcome.type !== 'welcome' || typeof identity !== 'string') throw Object.assign(new Error('parser identity unavailable'), { code: welcome.code ?? 'BAD_RESULT' });
    if (pinnedParser && pinnedParser !== identity) throw Object.assign(new Error('parser changed; reload client before using its cache'), { code: 'MODEL_MISMATCH' });
    pinnedParser = identity;
    return identity;
  } finally { conn.close(); }
}

async function retrievalCall(request) {
  let token;
  try {
    const st = await fs.stat(REMOTE_TOKEN);
    if (st.mode & 0o077) throw Object.assign(new Error('token is not private'), { code: 'TOKEN_NOT_PRIVATE' });
    token = (await fs.readFile(REMOTE_TOKEN, 'utf8')).trim();
  } catch (e) {
    throw Object.assign(new Error('V100 retrieval credential or socket unavailable'), { code: e?.code === 'TOKEN_NOT_PRIVATE' ? e.code : 'UNREACHABLE' });
  }
  const conn = new Conn(REMOTE_SOCKET);
  try {
    await conn.ready();
    const welcome = await conn.call({ type: 'hello', protocol: [1], token, client: { name: 'opencode-document-search', version: '0.8.0' } }, 5_000);
    if (welcome.type !== 'welcome') throw Object.assign(new Error('V100 authentication failed'), { code: welcome.code ?? 'UNAUTHORIZED' });
    if (!(welcome.capabilities ?? []).includes(request.type)) throw Object.assign(new Error('V100 capability unavailable'), { code: 'UNSUPPORTED' });
    const answer = await conn.call(request, request.type === 'rerank' ? 30_000 : 120_000);
    if (answer.type === 'error') throw Object.assign(new Error('V100 retrieval refused'), { code: answer.code ?? 'REMOTE_ERROR' });
    return answer;
  } catch (e) {
    if (e?.code && !['ENOENT', 'ECONNREFUSED', 'ECONNRESET', 'EPIPE'].includes(e.code)) throw e;
    throw Object.assign(new Error('V100 retrieval unavailable'), { code: 'UNREACHABLE' });
  } finally {
    conn.close();
  }
}

function float16(n) {
  const sign = n & 0x8000 ? -1 : 1;
  const exponent = (n >> 10) & 0x1f;
  const fraction = n & 0x3ff;
  if (exponent === 0) return sign * 2 ** -14 * (fraction / 1024);
  if (exponent === 31) return fraction ? NaN : sign * Infinity;
  return sign * 2 ** (exponent - 15) * (1 + fraction / 1024);
}

/** V100 embeddings, with the server's model identity and dimension retained. */
export async function remoteEmbed(texts, { query = false, expect } = {}) {
  const answer = await retrievalCall({ type: 'embed', texts, kind: query ? 'query' : 'passage', task: 'docs', ...(expect ? { expect } : {}) });
  const v = answer.vectors;
  if (answer.type !== 'vectors' || typeof answer.model !== 'string' || !v || !Number.isInteger(v.dim) || v.dim < 1
      || v.n !== texts.length || typeof v.f16 !== 'string') throw Object.assign(new Error('invalid embedding response'), { code: 'BAD_RESULT' });
  const raw = Buffer.from(v.f16, 'base64');
  if (raw.length !== v.n * v.dim * 2) throw Object.assign(new Error('invalid embedding length'), { code: 'BAD_RESULT' });
  const vectors = Array.from({ length: v.n }, (_, i) => {
    const row = new Float32Array(v.dim);
    for (let j = 0; j < v.dim; j++) {
      row[j] = float16(raw.readUInt16LE((i * v.dim + j) * 2));
      if (!Number.isFinite(row[j])) throw Object.assign(new Error('non-finite embedding'), { code: 'BAD_RESULT' });
    }
    return row;
  });
  if (expect && answer.model !== expect) throw Object.assign(new Error('embedding model changed'), { code: 'MODEL_MISMATCH' });
  return { model: answer.model, dim: v.dim, vectors };
}

export async function remoteRerank(query, texts) {
  const answer = await retrievalCall({ type: 'rerank', query, texts, task: 'docs', within_ms: 25_000 });
  if (answer.type !== 'scores' || typeof answer.model !== 'string' || !Array.isArray(answer.scores)
      || answer.scores.length !== texts.length || answer.scores.some((s) => !Number.isFinite(s))) {
    throw Object.assign(new Error('invalid reranker response'), { code: 'BAD_RESULT' });
  }
  return { model: answer.model, scores: answer.scores };
}

const TITLE = { doc_title: ['doc_title', 1], paragraph_title: ['paragraph_title', 2] };

/** opencode-rag page blocks -> MinerU 4.0.7 middle_json blocks (types and nesting as parse-index.js reads them). */
export function toMiddleBlocks(blocks) {
  const out = [];
  for (const b of blocks ?? []) {
    const index = out.length;
    const bbox = Array.isArray(b.bbox) ? b.bbox.map((v) => Math.round(v * 1000) / 1000) : null;
    const text = (t) => [{ type: 'text', content: t ?? '' }];
    switch (b.type) {
      case 'title': {
        const [type, level] = TITLE[b.label] ?? ['paragraph_title', 2];
        out.push({ type, index, bbox, content: text(b.text), level });
        break;
      }
      case 'table':
        out.push({ type: 'table', index, bbox, content: [{ type: 'table_body', index, bbox, content: b.html ?? '' }] });
        break;
      case 'formula':
        // MinerU keeps display LaTeX bare; the VLM wraps it in $$ … $$ or \[ … \]
        out.push({ type: 'equation', index, bbox, content: (b.latex ?? '').trim().replace(/^\$\$\s*([\s\S]*?)\s*\$\$$/, '$1').replace(/^\\\[\s*([\s\S]*?)\s*\\\]$/, '$1').trim() });
        break;
      case 'figure':
        out.push({ type: 'image', index, bbox, content: [{ type: 'image_body', index, bbox, content: '' }] });
        break;
      case 'header': case 'footer': case 'page_number': case 'code':
        out.push({ type: b.type, index, bbox, content: text(b.text) });
        break;
      case 'footnote':
        out.push({ type: 'page_footnote', index, bbox, content: text(b.text) });
        break;
      case 'formula_number':
        break;
      default:
        if (b.text) out.push({ type: 'text', index, bbox, content: text(b.text) });
    }
  }
  return out;
}

function pageList(spec) {
  if (!spec) return null;
  const out = [];
  for (const part of String(spec).split(',')) {
    const [a, b] = part.split('-').map((x) => Number(x));
    for (let n = a; n <= (Number.isFinite(b) ? b : a); n++) out.push(n);
  }
  return out;
}

/**
 * Parse the staged input on the V100. On success writes <outDir>/input.json (middle_json) and returns
 * {ok:true, parser, pages, seconds}; otherwise {ok:false, code} and writes nothing.
 */
export async function remoteBasic({ staged, pages, outDir, signal, jobId, mode = 'ocr', socket = REMOTE_SOCKET, tokenFile = REMOTE_TOKEN, intent = '' }) {
  const began = Date.now();
  let token;
  try {
    const st = await fs.stat(tokenFile);
    if (st.mode & 0o077) return { ok: false, code: 'TOKEN_NOT_PRIVATE' };
    token = (await fs.readFile(tokenFile, 'utf8')).trim();
    await fs.access(socket);
  } catch { return { ok: false, code: 'UNREACHABLE' }; }
  let conn;
  try {
    const connect = async () => {
      conn?.close();
      conn = new Conn(socket);
      await conn.ready();
      const welcome = await conn.call({ type: 'hello', protocol: [1], token, client: { name: 'opencode-document', version: '0.8.0' } }, 5_000);
      if (welcome.type !== 'welcome') throw Object.assign(new Error('hello refused'), { code: welcome.code ?? 'UNAUTHORIZED' });
      const caps = welcome.capabilities ?? [];
      if (!(welcome.tiers ?? []).some((t) => t.tier === 'parse') || !caps.includes('parse')) throw Object.assign(new Error('no parse tier'), { code: 'NO_PARSE_TIER' });
      if (!['parse_integrity_v1', 'parse_idempotency_v1', 'parse_cancel_queued'].every((c) => caps.includes(c))) {
        throw Object.assign(new Error('server lacks document integrity protocol'), { code: 'PROTOCOL_UPGRADE_REQUIRED' });
      }
      if (mode !== 'ocr' && !caps.includes('document.analyze')) throw Object.assign(new Error('server lacks native routing'), { code: 'PROTOCOL_UPGRADE_REQUIRED' });
      if (mode === 'review' && !caps.includes('document.visual_review')) throw Object.assign(new Error('pixel reviewer unavailable'), {code:'VISUAL_VERIFICATION_UNAVAILABLE'});
      if (mode === 'words' && !caps.includes('document.ocr.words')) throw Object.assign(new Error('server lacks word geometry'), { code: 'PROTOCOL_UPGRADE_REQUIRED' });
      if (["ocr", "review", "words"].includes(mode) && !caps.includes("full_quality_v1")) throw Object.assign(new Error("server lacks GPU-only full quality"), {code:"PROTOCOL_UPGRADE_REQUIRED"});
      return welcome;
    };
    const welcome = await connect();
    const parserId = (welcome.tiers ?? []).find((tier) => tier.tier === 'parse')?.parser;
    if (typeof parserId !== 'string' || !parserId) return { ok: false, code: 'BAD_RESULT' };
    if (pinnedParser && pinnedParser !== parserId) return { ok: false, code: 'MODEL_MISMATCH' };
    const limit = welcome.limits?.max_binary_bytes ?? 200 * 1024 * 1024;
    if ((await fs.stat(staged)).size > limit) return { ok: false, code: 'TOO_LARGE' };
    const data = await fs.readFile(staged);
    if (data.length > limit) return { ok: false, code: 'TOO_LARGE' };
    const sha256 = crypto.createHash('sha256').update(data).digest('hex');
    const selectedPages = pageList(pages);
    const requestKey = crypto.createHash('sha256').update(JSON.stringify(['opencode-document-v2', jobId ?? crypto.randomUUID(), sha256, selectedPages, parserId, mode, intent])).digest('hex');
    const call = async (request, timeout, binary) => {
      try { return await conn.call(request, timeout, binary); }
      catch {
        await connect();
        return conn.call(request, timeout, binary);
      }
    };
    const sub = await call({ type: mode === 'text' ? 'document.analyze' : mode === 'auto' ? 'document.parse' : mode === 'words' ? 'document.ocr' : 'parse_submit',
      ...(mode === 'words' ? { geometry: 'words' } : {}), mode, ...(intent ? {intent}: {}), pages: selectedPages, bytes: data.length, sha256, request_key: requestKey, expect_parser: parserId }, 60_000, data);
    if (sub.type !== 'parse_job') return { ok: false, code: sub.code ?? 'PARSE_REFUSED' };
    if (sub.sha256 !== sha256) return { ok: false, code: 'CHECKSUM_MISMATCH' };
    if (sub.parser !== parserId) return { ok: false, code: 'MODEL_MISMATCH' };
    let waitingSince = null;
    for (;;) {
      if (signal?.aborted || Date.now() - began > REMOTE_TOTAL_MS()) {
        await call({ type: 'parse_cancel', job: sub.job }, 5_000).catch(() => {});
        return { ok: false, code: signal?.aborted ? 'CANCELLED' : 'DEADLINE', remote_job: sub.job };
      }
      const st = await call({ type: 'parse_status', job: sub.job }, 10_000);
      if (st.type !== 'parse_job') return { ok: false, code: st.code ?? 'NO_JOB' };
      if (st.state === 'DONE') break;
      if (st.state === 'FAILED') return { ok: false, code: st.reason ?? 'PARSE_FAILED' };
      if (st.state === 'CANCELLED') return { ok: false, code: 'CANCELLED_REMOTE' };
      if (st.state === 'WAITING_GPU' || st.state === 'QUEUED') {
        waitingSince ??= Date.now();
        if (Date.now() - waitingSince > REMOTE_WAIT_MS()) {
          const stopped = await call({ type: 'parse_cancel', job: sub.job }, 5_000);
          if (stopped.cancelled || stopped.state === 'CANCELLED') return { ok: false, code: `WAITING:${st.reason ?? st.state}` };
          waitingSince = null; // it began running while cancellation was in flight
        }
      } else waitingSince = null;
      await new Promise((r) => setTimeout(r, 500));
    }
    const res = await call({ type: 'parse_result', job: sub.job, drop: false }, 60_000);
    if (res.type !== 'parse_result' || !Array.isArray(res.pages)) return { ok: false, code: res.code ?? 'BAD_RESULT' };
    if (res.sha256 !== sha256) return { ok: false, code: 'CHECKSUM_MISMATCH' };
    if (res.parser !== parserId) return { ok: false, code: 'MODEL_MISMATCH' };
    if (['ocr','words','review'].includes(mode) && res.compute_device !== 'v100') return {ok:false, code:'DEVICE_MISMATCH'};
    const middle = {
      pages: res.pages.map((p) => ({ page_idx: p.page - 1, blocks: toMiddleBlocks(p.blocks),
        ...(p.decision ? { remote_decision: p.decision } : {}),
        source_kind: p.source_kind ?? 'ocr_or_layout', native_evidence:p.native_evidence ?? null,text_sources_differ:p.text_sources_differ ?? null, stages:p.stages ?? null, uncertainty: p.uncertainty ?? [], ...(p.review ? {visual_review:p.review}: {}) })),
      metadata: { gpu_execution:res.gpu_execution ?? null, compute_device:res.compute_device ?? null, quality_profile:res.quality_profile ?? null, model_versions:res.model_versions ?? {}, engine: 'opencode-rag', parser: res.parser, backend_engine: res.engine ?? null, seconds: res.seconds, source_sha256: sha256, remote_job: sub.job },
    };
    await fs.writeFile(path.join(outDir, 'input.json'), JSON.stringify(middle));
    return { ok: true, visual_pages:mode === 'review' ? res.pages : undefined, parser: res.parser, engine: res.engine ?? null, pages: middle.pages.length, seconds: (Date.now() - began) / 1000, sha256, remote_job: sub.job,
      ...(mode === 'words' ? { word_pages: res.pages.map((p) => ({ page: p.page, words: p.words, dpi: p.dpi })) } : {}) };
  } catch (e) {
    const codes = ['DEADLINE', 'UNAUTHORIZED', 'NO_PARSE_TIER', 'PROTOCOL_UPGRADE_REQUIRED', 'BAD_RESULT'];
    return { ok: false, code: codes.includes(e?.code) ? e.code : 'UNREACHABLE' };
  } finally {
    conn?.close();
  }
}
