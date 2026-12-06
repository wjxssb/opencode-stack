#!/usr/bin/env bash
# Tesseract language data for figure-text OCR (v3): tessdata_fast (LSTM, CPU,
# small) pinned to a commit; eng + chi_sim + osd. The sha256
# values were measured on first download (2026-09-26) from that commit and are
# verified on every install.
set -euo pipefail
REV="87416418657359cb625c412a48b6e1d6d41c29bd"
DEST="${HOME}/.local/share/opencode-document/tessdata"
declare -A PIN=(
  [eng.traineddata]="7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2"
  [chi_sim.traineddata]="a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730"
  [osd.traineddata]="9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff"
)
mkdir -p "$DEST"
for f in "${!PIN[@]}"; do
  if [[ ! -f "$DEST/$f" ]]; then
    curl -fsSL -o "$DEST/$f.part" "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/${REV}/$f"
    mv "$DEST/$f.part" "$DEST/$f"
  fi
  sum="$(sha256sum "$DEST/$f" | awk '{print $1}')"
  if [[ "${PIN[$f]}" != "__PIN__" && "$sum" != "${PIN[$f]}" ]]; then echo "FAIL: sha256 mismatch for $f" >&2; rm -f "$DEST/$f"; exit 1; fi
  echo "$sum  $f"
done
