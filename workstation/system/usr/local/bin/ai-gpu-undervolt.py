#!/usr/bin/env python3
"""Production NVML Clock Offset & Power Profile Helper
Strictly uses NVIDIA modern NVML API:
  - nvmlDeviceSetClockOffsets
  - nvmlDeviceGetClockOffsets
UUID-first, idempotent, fail-safe.
"""
import sys
import os
import ctypes as C

# Expected hardware inventory mapping
INVENTORY = {
    "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584": {"expected_bdf": "00000000:01:00.0", "vendor": "PNY"},
    "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175": {"expected_bdf": "00000000:03:00.0", "vendor": "MSI"},
}

NVML_CLOCK_OFFSET_V1 = 0x1000018
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2
NVML_PSTATE_0 = 0

class nvmlClockOffset_t(C.Structure):
    _fields_ = [
        ('version', C.c_uint),
        ('type', C.c_uint),
        ('pstate', C.c_uint),
        ('clockOffsetMHz', C.c_int),
        ('minClockOffsetMHz', C.c_int),
        ('maxClockOffsetMHz', C.c_int),
    ]

class nvmlPciInfo_t(C.Structure):
    _fields_ = [
        ('busIdLegacy', C.c_char * 16),
        ('domain', C.c_uint),
        ('bus', C.c_uint),
        ('device', C.c_uint),
        ('pciDeviceId', C.c_uint),
        ('pciSubSystemId', C.c_uint),
        ('busId', C.c_char * 32),
    ]

def get_nvml():
    lib = C.CDLL('libnvidia-ml.so.1')
    ret = lib.nvmlInit_v2()
    if ret != 0:
        raise RuntimeError(f"nvmlInit_v2 failed with return code {ret}")
    return lib

def apply_safe_fallback(lib, uuid_str):
    """Emergency fail-safe: resets offsets to 0, keeps 250W power limit & 2400MHz ceiling."""
    try:
        dev = C.c_void_p()
        if lib.nvmlDeviceGetHandleByUUID(uuid_str.encode('utf-8'), C.byref(dev)) == 0:
            lib.nvmlDeviceSetPowerManagementLimit(dev, 250000)
            lib.nvmlDeviceSetGpuLockedClocks(dev, 0, 2400)
            
            # Reset graphics offset to 0
            g_info = nvmlClockOffset_t()
            g_info.version = NVML_CLOCK_OFFSET_V1
            g_info.type = NVML_CLOCK_GRAPHICS
            g_info.pstate = NVML_PSTATE_0
            g_info.clockOffsetMHz = 0
            lib.nvmlDeviceSetClockOffsets(dev, C.byref(g_info))
            
            # Reset mem offset to 0
            m_info = nvmlClockOffset_t()
            m_info.version = NVML_CLOCK_OFFSET_V1
            m_info.type = NVML_CLOCK_MEM
            m_info.pstate = NVML_PSTATE_0
            m_info.clockOffsetMHz = 0
            lib.nvmlDeviceSetClockOffsets(dev, C.byref(m_info))
            print(f"[ai-gpu-undervolt] SAFE FALLBACK APPLIED for {uuid_str}: 250W, 2400MHz, Offset 0", file=sys.stderr)
    except Exception as e:
        print(f"[ai-gpu-undervolt] CRITICAL: Fallback application failed for {uuid_str}: {e}", file=sys.stderr)

def configure_device(lib, uuid_str, target_gpc_offset=150, target_mem_offset=0, target_pl_w=250, max_clk_mhz=2400):
    meta = INVENTORY[uuid_str]
    dev = C.c_void_p()
    ret = lib.nvmlDeviceGetHandleByUUID(uuid_str.encode('utf-8'), C.byref(dev))
    if ret != 0:
        raise RuntimeError(f"nvmlDeviceGetHandleByUUID failed for {uuid_str} with code {ret}")

    # Verify BDF binding
    pci = nvmlPciInfo_t()
    ret_pci = lib.nvmlDeviceGetPciInfo_v3(dev, C.byref(pci))
    bdf = pci.busId.decode('utf-8').strip().lower()
    if bdf != meta['expected_bdf'].lower():
        raise RuntimeError(f"BDF mismatch for {uuid_str}: actual {bdf} != expected {meta['expected_bdf']}")

    # 1. Power Limit = 250W
    ret_pl = lib.nvmlDeviceSetPowerManagementLimit(dev, target_pl_w * 1000)
    if ret_pl != 0:
        raise RuntimeError(f"Failed to set Power Limit on {uuid_str}: code {ret_pl}")

    # 2. Locked Graphics Clocks = 0, 2400 MHz
    ret_clk = lib.nvmlDeviceSetGpuLockedClocks(dev, 0, max_clk_mhz)
    if ret_clk != 0:
        raise RuntimeError(f"Failed to set Locked Clocks on {uuid_str}: code {ret_clk}")

    # 3. New NVML API: Set Graphics Clock Offset
    g_info = nvmlClockOffset_t()
    g_info.version = NVML_CLOCK_OFFSET_V1
    g_info.type = NVML_CLOCK_GRAPHICS
    g_info.pstate = NVML_PSTATE_0
    g_info.clockOffsetMHz = target_gpc_offset
    ret_g = lib.nvmlDeviceSetClockOffsets(dev, C.byref(g_info))
    if ret_g != 0:
        raise RuntimeError(f"nvmlDeviceSetClockOffsets(GRAPHICS={target_gpc_offset}) failed on {uuid_str}: code {ret_g}")

    # 4. New NVML API: Set Memory Clock Offset (Stock = 0)
    m_info = nvmlClockOffset_t()
    m_info.version = NVML_CLOCK_OFFSET_V1
    m_info.type = NVML_CLOCK_MEM
    m_info.pstate = NVML_PSTATE_0
    m_info.clockOffsetMHz = target_mem_offset
    ret_m = lib.nvmlDeviceSetClockOffsets(dev, C.byref(m_info))
    if ret_m != 0:
        raise RuntimeError(f"nvmlDeviceSetClockOffsets(MEM={target_mem_offset}) failed on {uuid_str}: code {ret_m}")

    # 5. Readback Verification
    g_read = nvmlClockOffset_t()
    g_read.version = NVML_CLOCK_OFFSET_V1
    g_read.type = NVML_CLOCK_GRAPHICS
    g_read.pstate = NVML_PSTATE_0
    ret_gr = lib.nvmlDeviceGetClockOffsets(dev, C.byref(g_read))
    if ret_gr != 0 or g_read.clockOffsetMHz != target_gpc_offset:
        raise RuntimeError(f"Readback mismatch GRAPHICS offset on {uuid_str}: {g_read.clockOffsetMHz} != {target_gpc_offset}")

    m_read = nvmlClockOffset_t()
    m_read.version = NVML_CLOCK_OFFSET_V1
    m_read.type = NVML_CLOCK_MEM
    m_read.pstate = NVML_PSTATE_0
    ret_mr = lib.nvmlDeviceGetClockOffsets(dev, C.byref(m_read))
    if ret_mr != 0 or m_read.clockOffsetMHz != target_mem_offset:
        raise RuntimeError(f"Readback mismatch MEM offset on {uuid_str}: {m_read.clockOffsetMHz} != {target_mem_offset}")

    pl_read = C.c_uint()
    lib.nvmlDeviceGetPowerManagementLimit(dev, C.byref(pl_read))
    if pl_read.value // 1000 != target_pl_w:
        raise RuntimeError(f"Readback mismatch Power Limit on {uuid_str}: {pl_read.value // 1000}W != {target_pl_w}W")

    print(f"[ai-gpu-undervolt] [OK] {meta['vendor']} ({uuid_str} @ {bdf}): PL={pl_read.value // 1000}W, Ceiling={max_clk_mhz}MHz, GraphicsOffset=+{g_read.clockOffsetMHz}MHz, MemOffset={m_read.clockOffsetMHz}MHz")

def main():
    target_offset = 150
    if len(sys.argv) > 1:
        target_offset = int(sys.argv[1])

    lib = get_nvml()
    errors = []

    for uuid_str in INVENTORY:
        try:
            configure_device(lib, uuid_str, target_gpc_offset=target_offset, target_mem_offset=0, target_pl_w=250, max_clk_mhz=2400)
        except Exception as e:
            print(f"[ai-gpu-undervolt] ERROR: Failed configuring {uuid_str}: {e}", file=sys.stderr)
            apply_safe_fallback(lib, uuid_str)
            errors.append((uuid_str, str(e)))

    if errors:
        print(f"[ai-gpu-undervolt] FAIL: {len(errors)} device(s) failed configuration.", file=sys.stderr)
        sys.exit(1)

    print(f"[ai-gpu-undervolt] SUCCESS: All GPUs configured and verified via modern NVML API.")
    sys.exit(0)

if __name__ == '__main__':
    main()
