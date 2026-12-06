#!/bin/bash
set -euo pipefail

echo "========================================================"
echo "          AI DEDICATED INFERENCE NODE STATUS"
echo "========================================================"
echo "Timestamp: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
echo "Boot ID:   $(cat /proc/sys/kernel/random/boot_id)"
echo "Uptime:    $(uptime -p)"
echo ""

echo "--- A. Systemd Target Status ---"
echo "ai-stack.target (is-enabled): $(systemctl is-enabled ai-stack.target 2>/dev/null || echo 'unknown')"
echo "ai-stack.target (is-active):  $(systemctl is-active ai-stack.target 2>/dev/null || echo 'unknown')"
echo "ai-gpu-baseline (is-active):  $(systemctl is-active ai-gpu-baseline.service 2>/dev/null || echo 'unknown')"
echo "ai-stack-inference (active):  $(systemctl is-active ai-stack-inference.service 2>/dev/null || echo 'unknown')"
echo "ai-stack-healthcheck (active):$(systemctl is-active ai-stack-healthcheck.service 2>/dev/null || echo 'unknown')"
echo ""

echo "--- B. GPU Hardware & Power Limits ---"
nvidia-smi --query-gpu=index,name,uuid,pci.bus_id,power.limit,power.default_limit,power.draw,temperature.gpu,utilization.gpu --format=csv
echo ""

echo "--- C. Topology & PCIe P2P Status ---"
echo "Root port 0000:00:01.1 ACS register: $(sudo setpci -s 0000:00:01.1 2a6.w)"
echo "Root port 0000:00:01.3 ACS register: $(sudo setpci -s 0000:00:01.3 2a6.w)"
echo "CUDA Peer Probe: $(/home/frank/p2p-stable/scripts/cuda_peer_probe 2>&1)"
echo "nvidia-smi topo -p2p r:"
nvidia-smi topo -p2p r | grep -E "GPU0|GPU1" || true
echo "nvidia-smi topo -p2p w:"
nvidia-smi topo -p2p w | grep -E "GPU0|GPU1" || true
echo ""

echo "--- D. Kernel & Xid Faults ---"
XID_COUNT=$(sudo journalctl -k -b | grep -i "NVRM: Xid" | wc -l || true)
echo "New Xid Errors since boot: $XID_COUNT"
echo ""

echo "--- E. Inference Stack Endpoints ---"
echo -n "Qwen Flash (:18083/health): "
curl -s -f http://127.0.0.1:18083/health >/dev/null && echo "PASS (200 OK)" || echo "FAIL"
echo -n "Gateway(:18080/health): "
curl -s -f http://127.0.0.1:18080/health >/dev/null && echo "PASS (200 OK)" || echo "FAIL"
echo ""

echo "--- F. Validation Log Record ---"
if [ -f /var/log/ai-stack/boot-validation.log ]; then
    tail -n 25 /var/log/ai-stack/boot-validation.log
fi
echo "========================================================"
