#!/usr/bin/env bash
# Promote a verified release (P3 flow): verify integrity → switch current →
# sync the skill (atomic copy + backup of the previous version) → post-check
# that the deployed SKILL.md matches this release → write a promotion record
# (carries the previous release for rollback).
#
# Usage: promote.sh <release-tag | absolute-path> [--prune]
set -euo pipefail

SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHARE="${OPENCODE_DOCUMENT_HOME:-$HOME/.local/share/opencode-document}"
VERIFY="$SCRIPTS_DIR/verify-release.sh"

PRUNE=""
if [ "${2:-}" = "--prune" ]; then PRUNE="--prune"; fi
[ $# -ge 1 ] && [ $# -le 2 ] || { echo "usage: promote.sh <release> [--prune]" >&2; exit 2; }
case "$1" in
  /*) DEST="$1" ;;
  *)  DEST="$SHARE/releases/$1" ;;
esac
[ -d "$DEST/plugin" ] || { echo "no release with plugin/ at $DEST" >&2; exit 1; }
[ -f "$DEST/release-manifest.json" ] || { echo "missing release-manifest.json at $DEST" >&2; exit 1; }

PREV="$(readlink "$SHARE/current" 2>/dev/null || true)"

# deployment hygiene: refuse to promote from a dirty SOURCE worktree (S2
# audit). The repo root honors OPENCODE_DOCUMENT_REPO_ROOT so tests can point
# it at a throwaway repo.
REPO_DIR="${OPENCODE_DOCUMENT_REPO_ROOT:-$(cd "$SCRIPTS_DIR/.." && pwd)}"
if [ -n "$(git -C "$REPO_DIR" status --porcelain 2>/dev/null || true)" ]; then
  echo "FATAL: worktree is dirty — commit or stash before promoting" >&2
  exit 1
fi

echo "[1/3] verify release integrity (blocking):"
bash "$VERIFY" "$DEST"

LN="$SHARE/.current-tmp-$$"
ln -sfn "$DEST" "$LN"
mv -T "$LN" "$SHARE/current"
echo "[2/3] current -> $DEST"

echo "[3/3] skill sync (all skill/ subdirectories):"
SK_SRC_ROOT="$DEST/plugin/skill"
SK_DST_ROOT="${OPENCODE_DOCUMENT_SKILLS:-$HOME/.config/opencode/skills}"
if [ -d "$SK_SRC_ROOT" ]; then
  mkdir -p "$SK_DST_ROOT" "$HOME/backups"
  for sk in "$SK_SRC_ROOT"/*/; do
    name=$(basename "$sk")
    dst="$SK_DST_ROOT/$name"
    if [ -d "$dst" ]; then
      # one rolling backup per skill: only the version this promotion replaces
      if [ -d "$HOME/backups/${name}-skill-previous" ]; then chmod -R u+w "$HOME/backups/${name}-skill-previous"; fi
      rm -rf "$HOME/backups/${name}-skill-previous"
      mv "$dst" "$HOME/backups/${name}-skill-previous"
    fi
    stage="$SK_DST_ROOT/.${name}-stage-$$"
    rm -rf "$stage"
    cp -R "$sk" "$stage"
    # a sealed release's files are read-only; the deployed copy is the user's and must stay replaceable
    chmod -R u+w "$stage"
    mv -T "$stage" "$dst"
    echo "  synced $name"
  done
  # post-check: every synced SKILL.md matches the release
  sync_ok=1
  for sk in "$SK_SRC_ROOT"/*/; do
    name=$(basename "$sk")
    a=$(sha256sum "$sk/SKILL.md" | cut -d' ' -f1)
    b=$(sha256sum "$SK_DST_ROOT/$name/SKILL.md" | cut -d' ' -f1)
    [ "$a" = "$b" ] || { echo "FATAL: deployed $name SKILL.md does not match the release" >&2; sync_ok=0; }
  done
  [ "$sync_ok" = "1" ] && echo "  all deployed SKILL.md files match the release"
else
  echo "  release carries no skill/ — deployed skills left untouched"
fi

# promotion record (previous release kept for rollback)
mkdir -p "$SHARE/promotions"
node - "$DEST" "$PREV" "$SHARE" <<'EOF'
import { promises as fsp } from 'node:fs';
import path from 'node:path';
const [dest, prev, share] = process.argv.slice(2);
const man = JSON.parse(await fsp.readFile(path.join(dest, 'release-manifest.json'), 'utf8'));
const prevTag = prev ? path.basename(prev) : null;
let prevSha = null;
try { prevSha = prev ? JSON.parse(await fsp.readFile(path.join(prev, 'release-manifest.json'), 'utf8')).git_sha : null; } catch {}
// stage-release.py writes release_id; older manifests wrote release
const tag = man.release ?? man.release_id;
const rec = {
  release: tag, git_sha: man.git_sha, tree_hash: man.tree_hash,
  previous: prevTag,
  promoted_at: new Date().toISOString(),
  previous_git_sha: prevSha,
  // Only the promoted release stays installed; rolling back means rebuilding the previous commit.
  // The previous release stays installed (sweepRetired keeps it), so rolling back is promoting it again.
  rollback: prevTag ? `bash scripts/promote.sh ${prevTag} && restart OpenCode` : 'restart OpenCode (no previous release recorded)',
};
await fsp.writeFile(path.join(share, 'promotions', `${tag}.json`), JSON.stringify(rec, null, 2) + '\n');
console.log(`  promotion record: promotions/${tag}.json (previous=${prevTag ?? 'none'})`);
EOF

# Older releases stay installed: the previous one is the rollback target, and sealed ones are audit records. Pass --prune
# to remove the retirable ones (never current, its previous, a loaded one, the newest few, or a sealed one).
SWEEP="$SCRIPTS_DIR/../src/releases.js"
if [ -f "$SWEEP" ]; then
  node --input-type=module - "$SWEEP" "$SHARE" "${PRUNE:-}" <<'EOF'
const [sweep, share, prune] = process.argv.slice(2);
const { sweepRetired } = await import(sweep);
const tags = await sweepRetired(share, { dryRun: prune !== '--prune' });
if (!tags.length) console.log('  no retirable releases');
else console.log(`  ${prune === '--prune' ? 'removed' : 'retirable (kept; --prune removes them)'}: ${tags.join(', ')}`);
EOF
fi
echo "promoted. rollback: bash scripts/promote.sh <previous tag> (kept installed), then restart OpenCode"
