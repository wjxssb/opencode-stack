#!/bin/bash
set -euo pipefail

RECEIPT_FILE="/run/ai-stack/gpu-baseline.verified"

if [ ! -f "$RECEIPT_FILE" ]; then
    echo "[ai-gpu-baseline-gate] FATAL: Receipt $RECEIPT_FILE does not exist. AI GPU baseline has not run or failed!" >&2
    exit 1
fi

CURRENT_BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)

CHECK_RESULT=$(python3 - << PYEOF
import json, sys

try:
    with open("$RECEIPT_FILE") as f:
        data = json.load(f)
except Exception as e:
    print(f"FAILED_TO_PARSE: {e}")
    sys.exit(2)

if data.get("boot_id") != "$CURRENT_BOOT_ID":
    print(f"BOOT_ID_MISMATCH: receipt={data.get('boot_id')} current=$CURRENT_BOOT_ID")
    sys.exit(3)

if data.get("status") != "VERIFIED_PASS":
    print(f"STATUS_NOT_PASS: {data.get('status')}")
    sys.exit(4)

if data.get("power_limit_gpu0") != "250W" or data.get("power_limit_gpu1") != "250W":
    print("POWER_LIMIT_NOT_250W")
    sys.exit(5)

if data.get("p2p_correctness") != "PASS" or data.get("p2p_probe") != "PASS":
    print("P2P_NOT_VERIFIED")
    sys.exit(6)

if data.get("new_xid_count", -1) != 0:
    print("XID_ERRORS_DETECTED")
    sys.exit(7)

print("GATE_PASS")
sys.exit(0)
PYEOF
)

if [ "$CHECK_RESULT" != "GATE_PASS" ]; then
    echo "[ai-gpu-baseline-gate] HARD GATE REJECTION: $CHECK_RESULT" >&2
    exit 1
fi

echo "[ai-gpu-baseline-gate] Current boot AI GPU Baseline Verified: PASS"
exit 0
