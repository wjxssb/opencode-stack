// Candidate-only relocation; unset variables preserve the installed layout.
import path from 'node:path';
export const ASSETS_ROOT = process.env.OPENCODE_DOCUMENT_ASSETS_ROOT ? path.resolve(process.env.OPENCODE_DOCUMENT_ASSETS_ROOT) : undefined;
export function portableBwrapArgs() {
  if (!ASSETS_ROOT) return [];
  const native = path.join(ASSETS_ROOT, 'native');
  return ['--ro-bind', ASSETS_ROOT, ASSETS_ROOT, '--ro-bind', native + '/usr', '/usr',
    '--ro-bind', native + '/usr/lib', '/lib', '--ro-bind', native + '/lib64', '/lib64',
    '--ro-bind', native + '/usr/bin', '/bin', '--ro-bind', native + '/etc/fonts', '/etc/fonts',
    '--ro-bind', native + '/etc/libreoffice', '/etc/libreoffice'];
}
export function portableEnv() { return ASSETS_ROOT ? { OPENCODE_DOCUMENT_ASSETS_ROOT: ASSETS_ROOT } : {}; }
