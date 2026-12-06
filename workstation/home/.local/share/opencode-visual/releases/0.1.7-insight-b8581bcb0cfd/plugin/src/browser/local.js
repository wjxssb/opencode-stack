// Local HTML pages in the isolated browser (design: ~/opencode-actor-audit-20261020/LOCAL-HTML-DESIGN.md, option (d),
// user decision 2026-10-20: network "local" by default, "live" opt-in per call).
//
// The page loads as https://visual-local.invalid/<path>. Every request to that origin is answered by context.route
// from this module: there is no listening socket, and `.invalid` never resolves, so nothing else on the host can
// reach the files and an escaped request goes nowhere. The page's script can read only regular files under the
// page's own directory that pass refusalReason(); in network "local" mode nothing it reads can leave the browser.
import { readFile, realpath, stat } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import os from 'node:os';
import path from 'node:path';
import { VisualError } from '../core/contracts.js';

export const LOCAL_ORIGIN = 'https://visual-local.invalid';
export const LOCAL_FILE_LIMIT = 64 * 1024 * 1024;
export const LOCAL_CAPTURE_LIMIT = 256 * 1024 * 1024;
export const NETWORK_MODES = new Set(['local', 'live']);
export const isLocalHTMLPath = file => /\.html?$/i.test(file);

// Credential-shaped basenames (lower-cased). Dot-named files and directories are refused separately.
const CREDENTIAL = [/^id_(rsa|dsa|ecdsa|ed25519)/, /\.(pem|key|p12|pfx|jks|keystore|kdbx|bearer|asc|gpg)$/, /secret|token|passw(or)?d|credential/,
  /^(service\.json|authorized_keys|known_hosts)$/];
const MIME = { html: 'text/html; charset=utf-8', htm: 'text/html; charset=utf-8', js: 'text/javascript; charset=utf-8', mjs: 'text/javascript; charset=utf-8',
  css: 'text/css; charset=utf-8', json: 'application/json', map: 'application/json', txt: 'text/plain; charset=utf-8', csv: 'text/csv; charset=utf-8',
  xml: 'application/xml', svg: 'image/svg+xml', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
  avif: 'image/avif', ico: 'image/x-icon', woff: 'font/woff', woff2: 'font/woff2', ttf: 'font/ttf', otf: 'font/otf', wasm: 'application/wasm',
  mp4: 'video/mp4', webm: 'video/webm', mp3: 'audio/mpeg', wav: 'audio/wav', ogg: 'audio/ogg' };
const mimeOf = file => MIME[path.extname(file).slice(1).toLowerCase()] ?? 'application/octet-stream';

/** Why a root-relative POSIX path must not be served, or null. */
export function refusalReason(relative) {
  const parts = relative.split('/').filter(Boolean);
  if (!parts.length) return 'directory';
  if (parts.some(part => part.startsWith('.'))) return 'dotfile';
  if (CREDENTIAL.some(pattern => pattern.test(parts.at(-1).toLowerCase()))) return 'credential_name';
  return null;
}

/** The served root for a canonical page path: its directory, never `/`, $HOME or an ancestor of $HOME. */
export async function localRoot(file) {
  const root = path.dirname(file);
  const home = await realpath(os.homedir()).catch(() => path.resolve(os.homedir()));
  if (root === path.parse(root).root || root === home || home.startsWith(root + path.sep))
    throw new VisualError('LOCAL_ROOT_FORBIDDEN', `A local HTML page is served with its whole directory (${root}); that may not be /, the home directory or one of its parents. Copy the page and its assets into a folder of their own.`, 'recoverable');
  return { root, entry: path.basename(file), url: `${LOCAL_ORIGIN}/${encodeURIComponent(path.basename(file))}` };
}

/**
 * The route handler for LOCAL_ORIGIN. `assertExternal(file)` (the store's assertExternalSourcePath) refuses visual's
 * own storage. `emit(type, data)` records local_served / local_refused events.
 */
export function localServer({ root, entry }, { assertExternal = async () => {}, emit = () => {} } = {}) {
  let servedBytes = 0;
  const refused = [];
  async function resolve(pathname) {
    let decoded;
    try { decoded = decodeURIComponent(pathname); } catch { return { status: 400, reason: 'bad_path' }; }
    if (decoded.includes('\0') || decoded.includes('\\')) return { status: 400, reason: 'bad_path' };
    let relative = decoded.replace(/^\/+/, '');
    if (relative === '' || relative.endsWith('/')) relative += 'index.html';
    // Refused before normalizing: `..` is a dot segment, so traversal never reaches path.join.
    const explicit = relative === entry;
    const reason = explicit ? null : refusalReason(relative);
    if (reason) return { status: 404, reason, relative };
    let real;
    try { real = await realpath(path.join(root, ...relative.split('/'))); }
    catch { return { status: 404, reason: 'not_found', relative }; }
    const inside = path.relative(root, real);
    if (!inside || inside.startsWith('..' + path.sep) || inside === '..' || path.isAbsolute(inside)) return { status: 404, reason: 'outside_root', relative };
    // A symlink that stays inside the root still may not land on a refused name.
    const target = inside.split(path.sep).join('/');
    if (!(explicit && target === entry)) { const targetReason = refusalReason(target); if (targetReason) return { status: 404, reason: targetReason, relative }; }
    try { await assertExternal(real); } catch { return { status: 404, reason: 'visual_store', relative }; }
    const info = await stat(real);
    if (!info.isFile()) return { status: 404, reason: 'not_a_file', relative };
    if (info.size > LOCAL_FILE_LIMIT) return { status: 413, reason: 'file_too_large', relative };
    if (servedBytes + info.size > LOCAL_CAPTURE_LIMIT) return { status: 413, reason: 'capture_budget', relative };
    return { status: 200, file: real, relative, size: info.size };
  }
  async function serve(route) {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    let result;
    if (method !== 'GET' && method !== 'HEAD') result = { status: 405, reason: 'method', relative: url.pathname };
    else result = await resolve(url.pathname).catch(() => ({ status: 404, reason: 'unreadable', relative: url.pathname }));
    if (result.status !== 200) {
      const item = { path: String(result.relative ?? url.pathname).slice(0, 300), reason: result.reason };
      refused.push(item); emit('local_refused', item);
      return route.fulfill({ status: result.status, contentType: 'text/plain; charset=utf-8', headers: { 'cache-control': 'no-store' }, body: `visual local page: ${result.reason}` });
    }
    const body = await readFile(result.file);
    servedBytes += body.length;
    emit('local_served', { path: result.relative.slice(0, 300), bytes: body.length, sha256: createHash('sha256').update(body).digest('hex') });
    return route.fulfill({ status: 200, contentType: mimeOf(result.file), headers: { 'cache-control': 'no-store' }, body: method === 'HEAD' ? '' : body });
  }
  return { serve, refused, served: () => servedBytes };
}
