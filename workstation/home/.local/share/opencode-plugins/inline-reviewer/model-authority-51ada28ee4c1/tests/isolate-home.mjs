// Test-process-only home and XDG state isolation. The real HOME is untouched.
import os from 'node:os';
import fs from 'node:fs';
import path from 'node:path';
import { syncBuiltinESMExports } from 'node:module';
const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'review-trace-worker-home-'));
os.homedir = () => sandbox;
process.env.XDG_DATA_HOME = path.join(sandbox, ".local", "share");
syncBuiltinESMExports();
process.on('exit', () => fs.rmSync(sandbox, { recursive: true, force: true }));

// The managed-review fixture has an additional isolated XDG contract. Apply it
// only to that test worker; overriding every test's data root breaks the older
// sandbox-home sentinel and unrelated context fixtures.
if (process.argv[1]?.endsWith("/supertask-review.test.js")) {
  await import("./supertask-isolation.mjs");
}
