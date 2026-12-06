// P2-B: production-store sentinel. Fails when the test process is NOT
// isolated (i.e. could resolve into the real production Reviewer store).
// Safe: metadata inspection only; never mutates production.
import test from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import fs from 'node:fs';

test('P2-B sentinel: test process is XDG-isolated away from the production Reviewer store', () => {
  const xdg = process.env.XDG_DATA_HOME;
  assert.ok(xdg, 'XDG_DATA_HOME must be set for the test process');
  const sandbox = os.homedir();
  assert.ok(xdg.startsWith(sandbox), `XDG_DATA_HOME (${xdg}) must live under the sandboxed home (${sandbox})`);
  assert.ok(sandbox.startsWith(os.tmpdir()), `sandbox (${sandbox}) must be a fresh tmp root, not the real HOME`);
  // The production store path must NOT resolve inside the sandbox.
  const prodLike = path.join(os.homedir(), '.local', 'share', 'opencode', 'inline-reviewer');
  assert.ok(fs.existsSync(prodLike) === false || !prodLike.startsWith(process.env.XDG_DATA_HOME),
    'production store must not be reachable inside the sandbox');
});
