#!/usr/bin/env bash
# OpenCode GPU node installer: speech recognition (ASR), retrieval/document parsing (RAG), FLUX figures and log caps
# on one NVIDIA GPU, as systemd user services of the user who runs this script.
#
#   ./install.sh [--prefix DIR] [--only asr,rag,figures,logcap] [--no-models] [--dry-run] [--check [--fast]]
#                [--gpu-uuid GPU-…] [--no-venv] [--no-build] [--no-systemd] [--no-apt] [--deps-only]
#
# Supported: Debian 13 (trixie) and Ubuntu 24.04 (noble), x86_64, NVIDIA driver already installed.
# This script installs the Debian/Ubuntu packages the services need (with sudo when not root), then hands over to
# lib/gpunode.py, which does the per-user part. See docs/GPU-NODE.md.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

dry=0; no_apt=0; deps_only=0; check=0; no_build=0; only=""
args=("$@")
i=0
while [ $i -lt ${#args[@]} ]; do
  a="${args[$i]}"
  case "$a" in
    --dry-run) dry=1 ;;
    --no-apt) no_apt=1 ;;
    --deps-only) deps_only=1 ;;
    --check) check=1 ;;
    --no-build) no_build=1 ;;
    --only) i=$((i + 1)); only="$only,${args[$i]:-}" ;;
    --only=*) only="$only,${a#--only=}" ;;
    -h|--help) sed -n '2,11p' "$0"; echo; exec python3 "$here/lib/gpunode.py" --help ;;
  esac
  i=$((i + 1))
done
want() { [ -z "$only" ] || [[ ",$only," == *",$1,"* ]]; }

# ---------------------------------------------------------------- operating system
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
else
  ID=unknown; VERSION_ID=""
fi
case "${ID}:${VERSION_ID:-}" in
  debian:13|ubuntu:24.04) ;;
  *) echo "WARNING: tested on Debian 13 and Ubuntu 24.04 only; this is ${PRETTY_NAME:-unknown}. Going on." >&2 ;;
esac
[ "$(uname -m)" = x86_64 ] || echo "WARNING: the pinned wheels are for x86_64; this is $(uname -m)." >&2

# ---------------------------------------------------------------- system packages
pkgs=(python3 python3-venv python3-dev git curl ca-certificates)
want asr && pkgs+=(libsndfile1)
if want rag && [ "$no_build" = 0 ]; then pkgs+=(build-essential cmake pkg-config); fi

if [ "$check" = 0 ] && [ "$no_apt" = 0 ]; then
  missing=()
  for p in "${pkgs[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p")
  done
  if [ ${#missing[@]} -gt 0 ]; then
    if [ "$(id -u)" = 0 ]; then sudo_=(); else sudo_=(sudo); fi
    if [ "$dry" = 1 ]; then
      echo "[dry-run] run: ${sudo_[*]:+${sudo_[*]} }apt-get install -y --no-install-recommends ${missing[*]}"
    else
      echo "==> installing system packages: ${missing[*]}"
      "${sudo_[@]}" apt-get update
      "${sudo_[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
    fi
  else
    echo "==> system packages present"
  fi
fi
[ "$deps_only" = 1 ] && { echo "==> --deps-only: done"; exit 0; }

if [ "$(id -u)" = 0 ] && [ "$dry" = 0 ] && [ "$check" = 0 ]; then
  echo "ERROR: run the installer as the user who will own the services, not as root (it uses systemd --user)." >&2
  echo "       Install the packages first with: sudo $0 --deps-only" >&2
  exit 2
fi

command -v python3 >/dev/null || { echo "ERROR: python3 is missing (run without --no-apt, or install it)" >&2; exit 2; }
exec python3 -B "$here/lib/gpunode.py" "$@"
