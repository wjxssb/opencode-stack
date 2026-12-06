#!/usr/bin/env bash
# opencode-document backend installer (Phase 1).
#
# Installs, idempotently:
#   1. user-level standalone uv (pinned version + sha256)
#   2. production venv with the hash-locked mineru==4.0.7 dependency set
#   3. production config.yaml (model.source=local, onnx, no VLM assets)
#   4. ONNX model bundle (basic tier) under ~/ai/models/mineru-4.0.7-onnx
#   5. CPU-only assertions + model verification + bundle manifest
#
# Telemetry note (source-verified, 4.0.7): the `mineru-kit` parse path has no
# telemetry code; `mineru telemetry *` is a proxy to the doclib server which
# this project never starts. Nothing to disable by flag — see
# docs/MINERU-INTERFACE.md §2.4.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UV_BIN="${UV_BIN:-${HOME}/.local/bin/uv}"
UV_VERSION="0.12.18"
UV_SHA256="b97ae0e1ed3661fcd0c446cc59d81f5720c24d35627b21814a7581fb67eba673"
MINERU_VERSION="4.0.7"
PYTHON_BIN="/usr/bin/python3.12"

BASE="${HOME}/.local/share/opencode-document"
MINERU_HOME="${BASE}/mineru"
VENV_DIR="${MINERU_HOME}/${MINERU_VERSION}/venv"
CONFIG="${MINERU_HOME}/config.yaml"
MODEL_BASE_DIR="${MODEL_BASE_DIR:-${HOME}/ai/models/mineru-${MINERU_VERSION}-onnx}"
MANIFEST="${MINERU_HOME}/model-bundle.sha256"
STATE="${BASE}/install-state.json"

say()  { printf '%s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# --- 1. uv -----------------------------------------------------------------
ensure_uv() {
  if [[ -x "$UV_BIN" ]] && [[ "$("$UV_BIN" --version 2>/dev/null | awk '{print $2}')" == "$UV_VERSION" ]]; then
    local sum
    sum="$(sha256sum "$UV_BIN" | awk '{print $1}')"
    [[ "$sum" == "$UV_SHA256" ]] || fail "uv present but hash mismatch (expected ${UV_SHA256})"
    say "uv ${UV_VERSION} already installed (sha256 ok)"
    return
  fi
  say "installing standalone uv ${UV_VERSION} from pinned GitHub release..."
  local url tmp tgz
  url="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/uv.XXXXXX")"
  trap 'rm -rf "$tmp"' RETURN
  curl -fsSL -o "$tmp/uv.tar.gz" "$url" || fail "uv download failed: $url"
  tar -xzf "$tmp/uv.tar.gz" -C "$tmp"
  local bin="${tmp}/uv-x86_64-unknown-linux-gnu/uv"
  [[ -x "$bin" ]] || fail "uv binary missing in tarball"
  local sum
  sum="$(sha256sum "$bin" | awk '{print $1}')"
  [[ "$sum" == "$UV_SHA256" ]] || fail "uv binary sha256 mismatch (got $sum)"
  mkdir -p "$(dirname "$UV_BIN")"
  install -m 0755 "$bin" "$UV_BIN"
  say "uv ${UV_VERSION} installed at $UV_BIN (sha256 ok)"
}

# --- 2. venv + hash-locked sync --------------------------------------------
ensure_venv() {
  local lock="${REPO_DIR}/backend/requirements.lock"
  [[ -f "$lock" ]] || fail "requirements.lock missing: $lock"
  if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    say "creating venv at ${VENV_DIR} (python ${PYTHON_BIN})"
    "$UV_BIN" venv --python "$PYTHON_BIN" "$VENV_DIR"
  fi
  say "syncing venv from requirements.lock (hashes enforced)"
  "$UV_BIN" pip sync --require-hashes --python "${VENV_DIR}/bin/python" "$lock"
}

# --- 3. CPU-only assertion ---------------------------------------------------
assert_cpu_only() {
  local py="${VENV_DIR}/bin/python"
  "$py" -c "import torch" 2>/dev/null && fail "torch importable — venv is not CPU-only"
  if "$UV_BIN" pip list --python "$py" | grep -Eiq '^(torch|nvidia-|onnxruntime-gpu)[[:space:]]'; then
    fail "GPU packages present in venv"
  fi
  local providers
  providers="$("$py" -c 'import onnxruntime as ort; print(" ".join(ort.get_available_providers()))')"
  [[ "$providers" == *"CPUExecutionProvider"* ]] || fail "CPUExecutionProvider missing: $providers"
  [[ "$providers" != *"CUDAExecutionProvider"* ]] || fail "CUDAExecutionProvider present: $providers"
  say "CPU-only assertion ok (providers: $providers)"
}

# --- 4. config.yaml ----------------------------------------------------------
deploy_config() {
  mkdir -p "$MINERU_HOME"
  local tmpl="${REPO_DIR}/backend/config.yaml.tmpl"
  [[ -f "$tmpl" ]] || fail "config template missing: $tmpl"
  if [[ -f "$CONFIG" ]] && cmp -s "$tmpl" "$CONFIG"; then
    say "config.yaml unchanged"
  else
    install -m 0644 "$tmpl" "$CONFIG"
    say "config.yaml deployed to $CONFIG"
  fi
}

# --- 5. models ----------------------------------------------------------------
ensure_models() {
  local kit="${VENV_DIR}/bin/mineru-kit"
  local repo="${MODEL_BASE_DIR}/MinerU-4_models_onnx"
  export MINERU_HOME
  if [[ -d "$repo" ]]; then
    say "model repo present at $repo"
  else
    say "downloading basic-tier ONNX models to $MODEL_BASE_DIR (huggingface)..."
    mkdir -p "$MODEL_BASE_DIR"
    "$kit" models download --tier basic --small-backend onnx --source huggingface \
      || fail "model download failed"
  fi
  "$kit" models verify --tier basic --small-backend onnx || fail "model verify failed"
  say "model verify ok (tier basic, backend onnx)"

  # bundle manifest: per-file sha256 over model files (sorted, no .cache),
  # paths relative to the model base dir (repo dir prefixed) for stability
  (
    cd "$MODEL_BASE_DIR"
    find MinerU-4_models_onnx -type f -not -path 'MinerU-4_models_onnx/.cache/*' -print0 \
      | sort -z | xargs -0 sha256sum
  ) > "$MANIFEST"
  say "model bundle manifest written: $MANIFEST ($(wc -l < "$MANIFEST") files)"
}

# --- 6. state record ------------------------------------------------------------
write_state() {
  local mineru_ver
  mineru_ver="$("${VENV_DIR}/bin/mineru-kit" --version | head -1 | awk '{print $3}')"
  local ts
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cat > "$STATE" <<EOF
{
  "installed_at": "${ts}",
  "uv_version": "${UV_VERSION}",
  "uv_sha256": "${UV_SHA256}",
  "mineru_version": "${mineru_ver}",
  "python": "$( "${VENV_DIR}/bin/python" -c 'import sys; print(sys.version.split()[0])' )",
  "venv": "${VENV_DIR}",
  "config": "${CONFIG}",
  "config_sha256": "$(sha256sum "$CONFIG" | awk '{print $1}')",
  "model_base_dir": "${MODEL_BASE_DIR}",
  "model_bundle_manifest": "${MANIFEST}",
  "model_bundle_sha256": "$(sha256sum "$MANIFEST" | awk '{print $1}')",
  "requirements_lock_sha256": "$(sha256sum "${REPO_DIR}/backend/requirements.lock" | awk '{print $1}')"
}
EOF
  say "install state written: $STATE"
}

main() {
  ensure_uv
  ensure_venv
  assert_cpu_only
  deploy_config
  ensure_models
  write_state
  say "backend install complete (CPU-only, offline-ready)"
}
main "$@"
