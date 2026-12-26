#!/usr/bin/env bash
# Regenerate backend/author/requirements.lock from requirements.in.
# DELIBERATE, REVIEWED operation: run this only when the dependency set
# changes, inspect the diff, commit the lock file. The install never
# compiles (lock-only per the S2 audit).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
UV_BIN="${UV_BIN:-${HOME}/.local/bin/uv}"
PYTHON_BIN="/usr/bin/python3.12"

cd "$REPO_DIR/backend/author"
"$UV_BIN" pip compile --generate-hashes -o requirements.lock requirements.in --python "$PYTHON_BIN"
git diff --stat -- requirements.lock || true
echo "review the diff, then commit requirements.lock"
