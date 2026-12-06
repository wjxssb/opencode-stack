#!/usr/bin/env bash
# Roll back the opencode-document deployment (updated: surgical, no full-file
# restore). Steps:
#   1. remove exactly the one plugins entry via scripts/register-plugin.mjs
#      --remove (array-only, idempotent, atomic write; other sessions'
#      content — e.g. the tokenizer families block — is never touched);
#      timestamped config backups are only used manually when the user
#      explicitly asks for a whole-file restore;
#   2. move ~/.config/opencode/skills/document-router to ~/backups/;
#   3. (user) opencode service restart;
#   4. optional: re-point current at a previous release — pass the release
#      tag as the first argument to do it here.
#
# Deliberately does NOT delete: CAS caches, venv, models (plan §8).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CFG="${OPENCODE_DOCUMENT_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"

echo "[1/3] removing the plugins entry (surgical, array-only):"
node "$ROOT/register-plugin.mjs" --remove --config "$CFG"

mkdir -p "$HOME/backups"
SK="$HOME/.config/opencode/skills/document-router"
echo "[2/3] skill:"
if [ -d "$SK" ]; then
  DESTB="$HOME/backups/document-router-skill-previous"
  rm -rf "$DESTB"
  mv "$SK" "$DESTB"
  echo "  moved to $DESTB"
else
  echo "  not installed (nothing to move)"
fi

echo "[3/3] next: opencode service restart (run it yourself)"
if [ $# -ge 1 ]; then
  exec "$ROOT/promote.sh" "$1"
fi
