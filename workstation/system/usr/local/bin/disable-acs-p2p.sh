#!/bin/bash
set -euo pipefail

# Root ports for dual RTX 5070 Ti on MINISFORUM DeskMini (AMD Ryzen 7 7745HX)
PORTS=("0000:00:01.1" "0000:00:01.3")
EXPECTED_PCI_ID="1022:14db"
ACS_CTRL_OFFSET="2a6.w"
TARGET_VAL="0011"

echo "[disable-acs-p2p] Starting ACS redirect disable for P2P..."

for port in "${PORTS[@]}"; do
    # 1. Verify device exists
    if ! lspci -s "$port" >/dev/null 2>&1; then
        echo "[disable-acs-p2p] ERROR: PCIe device $port does not exist!" >&2
        exit 1
    fi

    # 2. Verify vendor/device ID
    actual_id=$(lspci -n -s "$port" | awk '{print $3}')
    if [ "$actual_id" != "$EXPECTED_PCI_ID" ]; then
        echo "[disable-acs-p2p] ERROR: PCIe device $port has ID $actual_id, expected $EXPECTED_PCI_ID!" >&2
        exit 1
    fi

    # 3. Read current ACS Control register
    val_before=$(setpci -s "$port" "$ACS_CTRL_OFFSET")

    # 4. Write target value (clear ReqRedir bit 2 and CmpltRedir bit 3)
    setpci -s "$port" "${ACS_CTRL_OFFSET}=${TARGET_VAL}"

    # 5. Readback verification
    val_after=$(setpci -s "$port" "$ACS_CTRL_OFFSET")
    if [ "$val_after" != "$TARGET_VAL" ]; then
        echo "[disable-acs-p2p] ERROR: Readback mismatch on $port! Wrote $TARGET_VAL, got $val_after" >&2
        exit 1
    fi

    echo "[disable-acs-p2p] Port $port: before=$val_before -> after=$val_after (SUCCESS)"
done

echo "[disable-acs-p2p] All target root ports verified with ACS redirect disabled."
