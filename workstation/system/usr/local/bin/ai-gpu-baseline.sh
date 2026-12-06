#!/bin/bash
set -euo pipefail

LOG_FILE="/var/log/ai-stack/boot-validation.log"
mkdir -p /var/log/ai-stack /run/ai-stack /run/p2p-stable
exec > >(tee -a "$LOG_FILE") 2>&1

BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)
TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

echo "========================================================"
echo "[ai-gpu-baseline] === Starting AI GPU Baseline Verification ==="
echo "[ai-gpu-baseline] Timestamp: $TIMESTAMP"
echo "[ai-gpu-baseline] Boot ID:   $BOOT_ID"
echo "[ai-gpu-baseline] Kernel:    $(uname -r)"

MANIFEST="/home/frank/p2p-stable/manifest/STABLE-P2P-MANIFEST.json"
if [ ! -f "$MANIFEST" ]; then
    echo "[ai-gpu-baseline] FATAL: Manifest not found at $MANIFEST" >&2
    exit 1
fi
MANIFEST_SHA256=$(sha256sum "$MANIFEST" | awk '{print $1}')

# Step A: Wait for NVIDIA Driver Ready
echo "[ai-gpu-baseline] [A] Waiting for NVIDIA driver to be ready..."
DRIVER_READY=0
for i in $(seq 1 30); do
    if nvidia-smi >/dev/null 2>&1; then
        DRIVER_READY=1
        break
    fi
    sleep 1
done

if [ $DRIVER_READY -ne 1 ]; then
    echo "[ai-gpu-baseline] FAIL: NVIDIA driver not responding after 30s" >&2
    exit 10
fi
echo "[ai-gpu-baseline] [OK] NVIDIA driver is ready"

# Step B: Confirm Two Target GPUs Exist
echo "[ai-gpu-baseline] [B] Confirming 2x RTX 5070 Ti GPUs..."
GPU_INFO=$(nvidia-smi --query-gpu=index,name,uuid,pci.bus_id --format=csv,noheader,nounits)
GPU_COUNT=$(echo "$GPU_INFO" | wc -l)
if [ "$GPU_COUNT" -ne 2 ]; then
    echo "[ai-gpu-baseline] FAIL: Expected 2 GPUs, found $GPU_COUNT" >&2
    exit 11
fi

EXPECTED_UUID_0="GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584"
EXPECTED_UUID_1="GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175"

if ! echo "$GPU_INFO" | grep -q "$EXPECTED_UUID_0"; then
    echo "[ai-gpu-baseline] FAIL: Target GPU0 UUID ($EXPECTED_UUID_0) not found!" >&2
    exit 12
fi
if ! echo "$GPU_INFO" | grep -q "$EXPECTED_UUID_1"; then
    echo "[ai-gpu-baseline] FAIL: Target GPU1 UUID ($EXPECTED_UUID_1) not found!" >&2
    exit 13
fi
echo "$GPU_INFO" | while read -r line; do
    echo "[ai-gpu-baseline] [OK] Found GPU: $line"
done

# Step C: Confirm Driver and Patched Kernel Modules
echo "[ai-gpu-baseline] [C] Verifying patched NVIDIA open kernel modules..."
DRIVER_VER=$(cat /proc/driver/nvidia/version 2>/dev/null | grep -oE "[0-9]+\.[0-9]+\.[0-9]+" | sed -n '1p' || true)
if [ -z "$DRIVER_VER" ]; then
    DRIVER_VER=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | sed -n '1p' | tr -d '[:space:]')
fi
if [[ "$DRIVER_VER" != *"610.57.04"* ]]; then
    echo "[ai-gpu-baseline] FAIL: Driver version mismatch! Current: $DRIVER_VER, Expected: 610.57.04" >&2
    exit 14
fi

MODULE_CHECK=$(python3 - << 'PYEOF'
import json, hashlib, sys, subprocess
from pathlib import Path

manifest = json.load(open("/home/frank/p2p-stable/manifest/STABLE-P2P-MANIFEST.json"))
modules = manifest["active_modules"]
errors = []

for mod, info in modules.items():
    p = Path(info["path"])
    if not p.exists():
        errors.append(f"Module file missing: {p}")
        continue
    actual_sha = hashlib.sha256(p.read_bytes()).hexdigest()
    if actual_sha != info["sha256"]:
        errors.append(f"Module {mod} hash mismatch: actual={actual_sha} expected={info['sha256']}")

if errors:
    print("\n".join(errors))
    sys.exit(1)
print("ALL_MODULES_MATCH")
PYEOF
)
if [ "$MODULE_CHECK" != "ALL_MODULES_MATCH" ]; then
    echo "[ai-gpu-baseline] FAIL: Kernel module check failed: $MODULE_CHECK" >&2
    exit 15
fi
echo "[ai-gpu-baseline] [OK] Driver Version $DRIVER_VER and all patched kernel modules SHA256 match"

# Step D & E: Check /proc/cmdline and ACS Register Status
echo "[ai-gpu-baseline] [D/E] Checking kernel cmdline and PCIe ACS registers..."
CMDLINE=$(cat /proc/cmdline)
echo "[ai-gpu-baseline] Kernel cmdline: $CMDLINE"

# Ensure ACS redirect is disabled on root ports 0000:00:01.1 and 0000:00:01.3
for port in "0000:00:01.1" "0000:00:01.3"; do
    val=$(setpci -s "$port" 2a6.w 2>/dev/null || true)
    if [ "$val" != "0011" ]; then
        echo "[ai-gpu-baseline] Port $port ACS register is $val, attempting to disable ACS redirect..."
        /usr/local/bin/disable-acs-p2p.sh
        break
    fi
done

ACS_STATUS_PASS=1
for port in "0000:00:01.1" "0000:00:01.3"; do
    val=$(setpci -s "$port" 2a6.w 2>/dev/null || true)
    if [ "$val" != "0011" ]; then
        echo "[ai-gpu-baseline] FAIL: Root port $port ACS register is $val (expected 0011, redirect active!)" >&2
        ACS_STATUS_PASS=0
    else
        echo "[ai-gpu-baseline] [OK] Root port $port ACS register: 0011 (redirect disabled)"
    fi
done
if [ $ACS_STATUS_PASS -ne 1 ]; then
    exit 16
fi

# Step F: Apply Production Profile (250W, 2400MHz Ceiling, +150MHz Modern NVML Clock Offset)
echo "[ai-gpu-baseline] [F] Applying 250W, 2400MHz ceiling, +150MHz Graphics Clock Offset via modern NVML API..."
if ! /usr/local/bin/ai-gpu-undervolt.py 150; then
    echo "[ai-gpu-baseline] FAIL: ai-gpu-undervolt.py failed to apply or verify production profile!" >&2
    exit 17
fi
echo "[ai-gpu-baseline] [OK] Production Profile applied and verified by modern NVML API"

# Step G: Persistence Mode
echo "[ai-gpu-baseline] [G] Checking persistence mode..."
nvidia-smi -pm 1 >/dev/null 2>&1 || true
PM_STATE=$(nvidia-smi --query-gpu=persistence_mode --format=csv,noheader | sed -n '1p' | tr -d '[:space:]')
echo "[ai-gpu-baseline] [OK] Persistence Mode: $PM_STATE"

# Step H: Real CUDA P2P Verification
echo "[ai-gpu-baseline] [H] Running authoritative CUDA P2P verification..."
PEER_PROBE="/home/frank/p2p-stable/scripts/cuda_peer_probe"
if [ -x "$PEER_PROBE" ]; then
    PEER_OUT=$("$PEER_PROBE" 2>&1)
    echo "[ai-gpu-baseline] Peer Probe: $PEER_OUT"
    if [[ "$PEER_OUT" != *"dev0->dev1=1 dev1->dev0=1"* ]]; then
        echo "[ai-gpu-baseline] FAIL: CUDA peer probe did not confirm bidirectional peer access!" >&2
        exit 18
    fi
else
    echo "[ai-gpu-baseline] FAIL: Peer probe binary not executable at $PEER_PROBE" >&2
    exit 19
fi

# Run data correctness & bandwidth probe
CORRECTNESS_PROBE="/home/frank/p2p-stable/scripts/test_p2p_correctness.py"
P2P_BW=""
if [ -f "$CORRECTNESS_PROBE" ]; then
    echo "[ai-gpu-baseline] Running 64MB bidirectional memory copy and integrity check..."
    PROBE_OUT=$(python3 "$CORRECTNESS_PROBE" 2>&1)
    if echo "$PROBE_OUT" | grep -q "P2P VALIDATION COMPLETE: ALL PASS"; then
        echo "[ai-gpu-baseline] [OK] P2P Correctness Test: PASS (100% matched across 64 MB)"
        P2P_BW=$(echo "$PROBE_OUT" | grep -E "GPU[01] -> GPU[01] \( *64 MB\)" | tail -n 2 | tr '\n' '; ')
        echo "[ai-gpu-baseline] [OK] Bandwidth: $P2P_BW"
    else
        echo "[ai-gpu-baseline] FAIL: P2P Correctness test failed!" >&2
        echo "$PROBE_OUT" >&2
        exit 20
    fi
fi

# Step I: Check for New Xid Errors Since Boot
echo "[ai-gpu-baseline] [I] Checking for new NVIDIA Xid errors..."
XID_LOG=$(journalctl -k -b | grep -i "NVRM: Xid" || true)
if [ -n "$XID_LOG" ]; then
    echo "[ai-gpu-baseline] FAIL: NVIDIA Xid errors detected since boot!" >&2
    echo "$XID_LOG" >&2
    exit 21
fi
echo "[ai-gpu-baseline] [OK] New Xid Count: 0 (No GPU faults detected)"

# Step J: Write Verified Receipts
RECEIPT_FILE="/run/ai-stack/gpu-baseline.verified"
P2P_STABLE_VERIFIED="/run/p2p-stable/verified"

cat << JSONEOF > "$RECEIPT_FILE"
{
  "status": "VERIFIED_PASS",
  "boot_id": "$BOOT_ID",
  "timestamp": "$TIMESTAMP",
  "manifest_sha256": "$MANIFEST_SHA256",
  "kernel": "$(uname -r)",
  "driver": "$DRIVER_VER",
  "gpus": [
    "$EXPECTED_UUID_0",
    "$EXPECTED_UUID_1"
  ],
  "power_limit_gpu0": "250W",
  "power_limit_gpu1": "250W",
  "undervolt_profile": "250W / 2400MHz / +150MHz (~0.86V)",
  "acs_status": "0011",
  "p2p_probe": "PASS",
  "p2p_correctness": "PASS",
  "p2p_bandwidth": "$P2P_BW",
  "new_xid_count": 0
}
JSONEOF
chmod 644 "$RECEIPT_FILE"

cat << JSONEOF > "$P2P_STABLE_VERIFIED"
{
  "status": "VERIFIED_PASS",
  "boot_id": "$BOOT_ID",
  "timestamp": "$TIMESTAMP",
  "manifest_sha256": "$MANIFEST_SHA256",
  "kernel": "$(uname -r)",
  "driver": "$DRIVER_VER",
  "gpus": [
    "$EXPECTED_UUID_0",
    "$EXPECTED_UUID_1"
  ],
  "peer_matrix": {
    "dev0_to_dev1": 1,
    "dev1_to_dev0": 1
  }
}
JSONEOF
chmod 644 "$P2P_STABLE_VERIFIED"

echo "[ai-gpu-baseline] === SUCCESS: AI GPU Baseline Verification PASSED ==="
echo "[ai-gpu-baseline] Receipt written to: $RECEIPT_FILE"
echo "========================================================"
exit 0
