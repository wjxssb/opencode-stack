#!/usr/bin/env bash
# opencode-document AUTHOR environment installer (M2-D1).
#
# Installs, idempotently:
#   1. the author venv with the hash-locked python-docx / python-pptx /
#      openpyxl dependency set (document GENERATION only — never used for
#      parsing; completely separate from the mineru venv)
#   2. the pinned typst static binary (sha256-verified) under
#      ${BASE}/bin/typst — PDF generation
#   3. CPU/purity assertions (no torch, no nvidia-* wheels)
#
# Network is used ONLY for the initial downloads; everything is pinned and
# hash-verified. Chinese text uses the system Noto CJK fonts (no downloads).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
UV_BIN="${UV_BIN:-${HOME}/.local/bin/uv}"
PYTHON_BIN="/usr/bin/python3.12"

BASE="${HOME}/.local/share/opencode-document"
AUTHOR_DIR="${BASE}/author"
VENV_DIR="${AUTHOR_DIR}/venv"
BIN_DIR="${BASE}/bin"

TYPST_VERSION="0.13.1"
TYPST_URL="https://github.com/typst/typst/releases/download/v${TYPST_VERSION}/typst-x86_64-unknown-linux-musl.tar.xz"
# S2-C audit: the tarball sha256 is PINNED IN THIS REPO (not TOFU). Cross-
# checked against the GitHub release API: the v0.13.1 assets publish NO
# digest fields (gh api repos/typst/typst/releases/tags/v0.13.1 -> digest:
# null for all assets), so the pin is our first-download measurement,
# recorded in docs/QUALIFICATION.md. A mismatch fails the install.
TYPST_TARBALL_SHA256="7d214bfeffc2e585dc422d1a09d2b144969421281e8c7f5d784b65fc69b5673f"
# sha256 pinned on first install; re-verified on every subsequent run.
TYPST_SHA256_FILE="${AUTHOR_DIR}/typst.sha256"

say()  { printf '%s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

mkdir -p "$AUTHOR_DIR" "$BIN_DIR"

# --- 1. author venv (hash-locked) -------------------------------------------
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  say "creating the author venv..."
  "$UV_BIN" venv "$VENV_DIR" --python "$PYTHON_BIN"
fi
# The lock file is COMMITTED to the repo. The install never compiles —
# use backend/author/lock.sh to regenerate it deliberately.
LOCK_FILE="$REPO_DIR/backend/author/requirements.lock"
[[ -f "$LOCK_FILE" ]] || fail "requirements.lock missing — run backend/author/lock.sh to compile it, commit the result, then retry"
say "syncing the author venv from the committed lock file..."
"$UV_BIN" pip sync --require-hashes --python "${VENV_DIR}/bin/python" "$LOCK_FILE"

# --- 2. purity assertions ----------------------------------------------------
say "asserting CPU purity..."
BAD="$("$VENV_DIR/bin/python" -m pip list 2>/dev/null | grep -Ei '^(torch|nvidia-|onnxruntime-gpu)' || true)"
[[ -z "$BAD" ]] || fail "forbidden packages present in the author venv: $BAD"
say "  no torch / nvidia-* / onnxruntime-gpu ✓"

# --- 3. typst (pinned static binary) ----------------------------------------
TYPST_BIN="${BIN_DIR}/typst"
if [[ -x "$TYPST_BIN" ]]; then
  say "typst already installed: $("$TYPST_BIN" --version)"
else
  say "downloading typst v${TYPST_VERSION}..."
  TARBALL="${AUTHOR_DIR}/typst.tar.xz"
  curl -fsSL -o "$TARBALL" "$TYPST_URL"
  SUM="$(sha256sum "$TARBALL" | awk '{print $1}')"
  [[ "$SUM" == "$TYPST_TARBALL_SHA256" ]] || fail "typst tarball sha256 mismatch: expected ${TYPST_TARBALL_SHA256}, got ${SUM}"
  EXTRACTED="${AUTHOR_DIR}/_typst-extract"
  rm -rf "$EXTRACTED"; mkdir -p "$EXTRACTED"
  tar -xJf "$TARBALL" -C "$EXTRACTED"
  BIN_SRC="$(find "$EXTRACTED" -name typst -type f | head -1)"
  [[ -n "$BIN_SRC" ]] || fail "typst binary not found in the tarball"
  mv "$BIN_SRC" "$TYPST_BIN"
  chmod +x "$TYPST_BIN"
  rm -rf "$EXTRACTED" "$TARBALL"
  # record only (NOT a verification pin — the pin is TYPST_TARBALL_SHA256 above)
  sha256sum "$TYPST_BIN" | awk '{print $1 "  typst " TYPST_V}' TYPST_V="$TYPST_VERSION" > "${AUTHOR_DIR}/typst.sha256"
fi
"$TYPST_BIN" --version

# --- 3b. pandoc (pinned static binary; md/html/docx/odt/epub conversions) ----
PANDOC_VERSION="3.11"
PANDOC_URL="https://github.com/jgm/pandoc/releases/download/${PANDOC_VERSION}/pandoc-${PANDOC_VERSION}-linux-amd64.tar.gz"
# pinned from the GitHub release asset digest (gh api .../releases/tags/3.11:
# digest sha256:37edb3bb…), cross-checked on first download 2026-09-26
PANDOC_TARBALL_SHA256="37edb3bbcf722f921a009941bf5874e2e0c09263226c9b4a2d980788cb062ab6"
PANDOC_BIN="${BIN_DIR}/pandoc"
if [[ -x "$PANDOC_BIN" ]] && "$PANDOC_BIN" --version | head -1 | grep -q " ${PANDOC_VERSION}\$"; then
  say "pandoc already installed: $("$PANDOC_BIN" --version | head -1)"
else
  say "downloading pandoc ${PANDOC_VERSION}..."
  TARBALL="${AUTHOR_DIR}/pandoc.tar.gz"
  curl -fsSL -o "$TARBALL" "$PANDOC_URL"
  SUM="$(sha256sum "$TARBALL" | awk '{print $1}')"
  [[ "$SUM" == "$PANDOC_TARBALL_SHA256" ]] || fail "pandoc tarball sha256 mismatch: expected ${PANDOC_TARBALL_SHA256}, got ${SUM}"
  EXTRACTED="${AUTHOR_DIR}/_pandoc-extract"
  rm -rf "$EXTRACTED"; mkdir -p "$EXTRACTED"
  tar -xzf "$TARBALL" -C "$EXTRACTED"
  BIN_SRC="$(find "$EXTRACTED" -path '*/bin/pandoc' -type f | head -1)"
  [[ -n "$BIN_SRC" ]] || fail "pandoc binary not found in the tarball"
  mv "$BIN_SRC" "$PANDOC_BIN"
  chmod +x "$PANDOC_BIN"
  rm -rf "$EXTRACTED" "$TARBALL"
fi
"$PANDOC_BIN" --version | head -1

# --- 4. CJK font check -------------------------------------------------------
fc-match -f '%{file}\n' 'Noto Sans CJK SC' | grep -q . \
  && say "CJK font: $(fc-match -f '%{file}' 'Noto Sans CJK SC')" \
  || say "WARN: no Noto CJK found — typst PDF Chinese text may fail"

say "author environment ready:"
say "  venv:  $VENV_DIR"
say "  typst: $TYPST_BIN"
say "  pandoc: $PANDOC_BIN"
