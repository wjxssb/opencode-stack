#!/usr/bin/env bash
# Verify a built release against its release-manifest.json:
#   1. every manifest file exists and its sha256 matches;
#   2. the payload is clean — no fake-mineru stubs, no tests/, no
#      audit/generator scripts.
# Usage: verify-release.sh <release-dir>     (e.g. .../releases/0.1.0-abc1234)
set -euo pipefail

DEST="$(cd "$1" && pwd)"
MAN="$DEST/release-manifest.json"
[ -f "$MAN" ] || { echo "FATAL: no release-manifest.json in $DEST" >&2; exit 1; }

node - "$DEST" "$MAN" <<'EOF'
import { promises as fsp } from 'node:fs';
import { createHash } from 'node:crypto';
import path from 'node:path';
const [dest, manPath] = process.argv.slice(2);
const man = JSON.parse(await fsp.readFile(manPath, 'utf8'));
let bad = 0;
for (const f of man.files) {
  const p = path.join(dest, f.path);
  try {
    const buf = await fsp.readFile(p);
    const sha = createHash('sha256').update(buf).digest('hex');
    if (sha !== f.sha256) { console.error(`HASH MISMATCH: ${f.path}`); bad++; }
    else if (buf.length !== f.bytes) { console.error(`SIZE MISMATCH: ${f.path}`); bad++; }
  } catch {
    console.error(`MISSING: ${f.path}`); bad++;
  }
}
if (bad) { console.error(`FATAL: ${bad} file(s) failed verification`); process.exit(1); }
console.log(`hashes OK: ${man.files.length} file(s) match the manifest`);
console.log(`git_sha=${man.git_sha} tree_hash=${man.tree_hash}`);
EOF

# payload scans
if find "$DEST" -iname '*fake-mineru*' | grep -q .; then
  echo "FATAL: fake-mineru stub present in the release" >&2; exit 1
fi
if [ -d "$DEST/plugin/tests" ]; then
  echo "FATAL: tests/ present in the release" >&2; exit 1
fi
if find "$DEST/plugin/scripts" \( -name 'qa-audit*' -o -name 'gen-*' \) 2>/dev/null | grep -q .; then
  echo "FATAL: audit/generator scripts present in the release" >&2; exit 1
fi
echo "payload clean: no fake-mineru stubs, no tests/, no audit/generator scripts"

# skill file-list cap: the harness samples AT MOST 10 non-SKILL.md files per
# skill (core packages/core/src/skill.ts:37-70, prepare() slices to 10), so a
# skill with more files would have unreachable references. Enforce <= 10.
for sk in "$DEST"/plugin/skill/*/; do
  [ -d "$sk" ] || continue
  name=$(basename "$sk")
  n=$(find "$sk" -type f ! -name 'SKILL.md' | wc -l)
  if [ "$n" -gt 10 ]; then
    echo "FATAL: skill $name has $n non-SKILL.md files (harness lists at most 10) — split or prune" >&2
    exit 1
  fi
done
echo "skill file-list cap OK (<=10 non-SKILL.md files per skill)"

# S2 audit hygiene: no stray suite logs in $HOME (the logs live in the repo's
# out/logs/ only)
if compgen -G "${HOME}/opencode-document-*.log" > /dev/null; then
  echo "FATAL: stray suite logs in \$HOME: ${HOME}/opencode-document-*.log — move them to the repo's out/logs/" >&2
  exit 1
fi
echo "no stray logs in \$HOME ✓"

# optional: assert the DEPLOYED skill matches this release (P3) — used by
# promote.sh as a post-condition and for drift checks after promotion
if [ "${2:-}" = "--check-deployed-skill" ]; then
  SK_REL="$DEST/plugin/skill/document-router/SKILL.md"
  SK_DEP="${OPENCODE_DOCUMENT_SKILLS:-$HOME/.config/opencode/skills}/document-router/SKILL.md"
  if [ -f "$SK_REL" ] && [ -f "$SK_DEP" ]; then
    a=$(sha256sum "$SK_REL" | cut -d' ' -f1)
    b=$(sha256sum "$SK_DEP" | cut -d' ' -f1)
    [ "$a" = "$b" ] || { echo "FATAL: deployed SKILL.md does not match this release" >&2; exit 1; }
    echo "deployed SKILL.md matches this release"
  fi
fi
