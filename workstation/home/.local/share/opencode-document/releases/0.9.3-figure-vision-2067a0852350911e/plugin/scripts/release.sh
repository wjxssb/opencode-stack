#!/usr/bin/env bash
# Build a release from a CLEAN git HEAD via git archive (plan §3 + R-audit):
#
#   ~/.local/share/opencode-document/
#     releases/<ver>-<shortsha>/{plugin/, backend/, release-manifest.json}
#     current -> releases/<ver>-<shortsha>
#
# Hard rules (R-audit):
#   - dirty worktree = REFUSE (a release is exactly HEAD, never the worktree)
#   - payload excludes tests/, fixtures, fake-mineru stubs and the
#     audit/generator scripts (qa-audit*, gen-*)
#   - release-manifest.json carries the FULL git sha and the tree hash
set -euo pipefail

ROOT="${OPENCODE_DOCUMENT_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SHARE="${OPENCODE_DOCUMENT_HOME:-$HOME/.local/share/opencode-document}"
RELEASES="$SHARE/releases"

VER="$(node -e "process.stdout.write(require('$ROOT/package.json').version)")"
[ $# -ge 1 ] && VER="$1"
SHA="$(git -C "$ROOT" rev-parse HEAD)"
TREE="$(git -C "$ROOT" rev-parse 'HEAD^{tree}')"
TAG="${VER}-$(git -C "$ROOT" rev-parse --short HEAD)"
DEST="$RELEASES/$TAG"

if [ -e "$DEST" ]; then
  echo "release $TAG already exists: $DEST" >&2
  exit 1
fi
if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
  echo "FATAL: worktree is dirty — a release is built from a clean HEAD only" >&2
  git -C "$ROOT" status --short >&2
  exit 1
fi

mkdir -p "$DEST/plugin"
git -C "$ROOT" archive --format=tar HEAD | tar -x -C "$DEST/plugin"

# strip what a release must not carry (skill/ travels in the payload; docs/ and
# tests/ do not; backend/ is MOVED to the release root below)
rm -rf "$DEST/plugin/tests" "$DEST/plugin/out" "$DEST/plugin/docs"
rm -f "$DEST/plugin/scripts/qa-audit.mjs" "$DEST/plugin/scripts/qa-audit2.mjs" \
      "$DEST/plugin/scripts/gate-audit.mjs" \
      "$DEST/plugin/scripts/gen-qa-samples.py" "$DEST/plugin/scripts/gen-test-fixtures.py" \
      "$DEST/plugin/scripts/gen-gate-samples.py"
rm -f "$DEST/plugin/scripts/qa-audit.mjs" "$DEST/plugin/scripts/qa-audit2.mjs" \
      "$DEST/plugin/scripts/gen-qa-samples.py" "$DEST/plugin/scripts/gen-test-fixtures.py"

# backend/ lives at the release root (install/ops tooling, not plugin code)
if [ -d "$DEST/plugin/backend" ]; then mv "$DEST/plugin/backend" "$DEST/backend"; fi

# payload sanity: no stubs, no tests, no audit/generator scripts
if find "$DEST" -iname '*fake-mineru*' | grep -q .; then
  echo "FATAL: fake-mineru stub found in the payload" >&2; rm -rf "$DEST"; exit 1
fi
if [ -d "$DEST/plugin/tests" ]; then
  echo "FATAL: tests/ found in the payload" >&2; rm -rf "$DEST"; exit 1
fi
if find "$DEST/plugin/scripts" -name 'qa-audit*' -o -name 'gen-*' 2>/dev/null | grep -q .; then
  echo "FATAL: audit/generator scripts found in the payload" >&2; rm -rf "$DEST"; exit 1
fi

# release-manifest.json: full sha + tree hash + per-file sha256
node - "$DEST" "$VER" "$SHA" "$TREE" <<'EOF'
import { promises as fsp } from 'node:fs';
import { existsSync } from 'node:fs';
import { createHash } from 'node:crypto';
import path from 'node:path';
const [dest, ver, sha, tree] = process.argv.slice(2);
async function walk(dir, out) {
  for (const e of await fsp.readdir(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) { await walk(p, out); continue; }
    const buf = await fsp.readFile(p);
    out.push({ path: path.relative(dest, p), sha256: createHash('sha256').update(buf).digest('hex'), bytes: buf.length });
  }
}
const files = [];
await walk(path.join(dest, 'plugin'), files);
if (existsSync(path.join(dest, 'backend'))) await walk(path.join(dest, 'backend'), files);
const manifest = {
  release: `${ver}-${sha.slice(0, 7)}`, version: ver,
  git_sha: sha, tree_hash: tree,
  created_at: new Date().toISOString(),
  entry: 'plugin/server.js',
  files: files.sort((a, b) => a.path.localeCompare(b.path)),
};
await fsp.writeFile(path.join(dest, 'release-manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(`manifest written: ${files.length} file(s); git_sha=${sha.slice(0, 12)}…; tree=${tree.slice(0, 12)}…`);
EOF

echo "release $TAG ready: $DEST (build + manifest only — P3: release.sh never switches current)"
echo "next: bash scripts/verify-release.sh $DEST && standalone regression && bash scripts/promote.sh $TAG"
