// Public CLI boundary for the fixed OpenCode 2.0.7 migration release.
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
export const OPENCODE_BIN = 'opencode';
export const TEST_RUNNER = path.join(root, 'scripts', 'test-runner');
export const models = JSON.parse(fs.readFileSync(path.join(root, 'models.json'), 'utf8'));
const operations = new Map(['create','get','interrupt','compact','remove'].map(name => ['v2.session.'+name, 'session.'+name]));
export function operationID(operation) {
  const mapped = operations.get(operation);
  if (!mapped) throw new Error('Unsupported OpenCode 2.0.7 operation: '+operation);
  return mapped;
}
