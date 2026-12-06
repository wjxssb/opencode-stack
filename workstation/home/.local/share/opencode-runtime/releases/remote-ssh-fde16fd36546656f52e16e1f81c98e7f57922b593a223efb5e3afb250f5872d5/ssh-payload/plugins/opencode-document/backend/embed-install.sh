#!/usr/bin/env bash
# opencode-document semantic-search model (v3): multilingual-e5-small, int8
# quantized ONNX (Xenova export), CPU only — runs with the MinerU venv's
# onnxruntime (CPU EP) + tokenizers inside the read sandbox, no network.
# Files are pinned to a repository revision and their LFS sha256.
set -euo pipefail
REV="761b726dd34fb83930e26aab4e9ac3899aa1fa78"
BASE="https://huggingface.co/Xenova/multilingual-e5-small/resolve/${REV}"
DEST="${HOME}/ai/models/multilingual-e5-small-onnx"
declare -A PIN=(
  [onnx/model_quantized.onnx]="f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"
)
mkdir -p "$DEST/onnx"
for f in "${!PIN[@]}"; do
  if [[ -f "$DEST/$f" ]] && [[ "$(sha256sum "$DEST/$f" | awk '{print $1}')" == "${PIN[$f]}" ]]; then
    echo "ok  $f"; continue
  fi
  curl -fsSL -o "$DEST/$f.part" "$BASE/$f"
  [[ "$(sha256sum "$DEST/$f.part" | awk '{print $1}')" == "${PIN[$f]}" ]] || { echo "FAIL: sha256 mismatch for $f" >&2; exit 1; }
  mv "$DEST/$f.part" "$DEST/$f"; echo "got $f"
done
# small git (non-LFS) files: pinned by the revision; their sha256 is recorded
for f in tokenizer.json config.json special_tokens_map.json tokenizer_config.json; do
  [[ -f "$DEST/$f" ]] || curl -fsSL -o "$DEST/$f" "$BASE/$f"
done
( cd "$DEST" && sha256sum onnx/model_quantized.onnx tokenizer.json config.json > MANIFEST.sha256 )
echo "model ready: $DEST"
cat "$DEST/MANIFEST.sha256"
