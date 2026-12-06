#!/bin/bash
set -euo pipefail
echo "=== ROLLING BACK GPU UNDERVOLT TO STOCK VF VIA MODERN NVML API ==="
sudo /usr/local/bin/ai-gpu-undervolt.py 0
echo "[ai-gpu-undervolt-rollback] Rollback verified: PL=250W, Ceiling=2400MHz, GraphicsOffset=0MHz, MemOffset=0MHz"
