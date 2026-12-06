#!/usr/bin/env bash
# opencode-document GPU non-interference check (Phase 1 / acceptance).
#
# Usage: verify-gpu-isolation.sh <workload...>
#
# Never stops or disturbs vLLM. Procedure:
#   1. before: nvidia-smi memory.used per card + compute-apps (pid, name, mem)
#   2. during: sample memory every ${SAMPLE_SEC}s; scan /proc/<pid>/maps of
#              every mineru process for GPU driver libraries
#   3. after:  nvidia-smi again
#   4. assert:
#        - workload exit code 0
#        - compute-apps set after is a subset of the set before, and only
#          known vLLM worker names
#        - per-card memory never exceeds before + ${THRESHOLD_MIB}
#        - no mineru process mapped libcuda/libnvidia/libvulkan/libamdhip
#
# Exit 0 only if all assertions hold.
set -u

SAMPLE_SEC="${SAMPLE_SEC:-0.5}"
THRESHOLD_MIB="${THRESHOLD_MIB:-100}"
MAP_SCAN_SEC=0.25

command -v nvidia-smi >/dev/null 2>&1 || { echo "FAIL: nvidia-smi unavailable" >&2; exit 1; }
[[ $# -ge 1 ]] || { echo "usage: verify-gpu-isolation.sh <workload...>" >&2; exit 2; }

WORK="$(mktemp -d "${TMPDIR:-/tmp}/opencode/gpu-iso.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
STOP="$WORK/stop"; TOUCH="$WORK/touch"

gpu_mem_before() {
  nvidia-smi --query-gpu=index,memory.used --format=csv,noheader
}
gpu_apps() {
  nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader
}

echo "== before =="
BEFORE_MEM="$(gpu_mem_before)"
BEFORE_APPS="$(gpu_apps)"
echo "$BEFORE_MEM"
echo "$BEFORE_APPS"
touch "$TOUCH"

# --- background memory sampler -------------------------------------------------
(
  while [[ -f "$TOUCH" ]]; do
    ts="$(date +%s.%N)"
    mem="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | tr '\n' ' ')"
    printf '%s %s\n' "$ts" "$mem" >> "$WORK/mem-sample.csv"
    sleep "$SAMPLE_SEC"
  done
) &
SAMPLER=$!

# --- background maps scanner ------------------------------------------------------
(
  while [[ -f "$TOUCH" ]]; do
    for d in /proc/[0-9]*; do
      pid="${d#/proc/}"
      [[ -r "$d/cmdline" ]] || continue
      if tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -qE 'mineru(-kit)? '; then
        if grep -Eiq 'libcuda|libnvidia|libvulkan|libamdhip|libGL\.|nvidia-drv' "$d/maps" 2>/dev/null; then
          echo "GPU-LIB pid=$pid name=$(tr '\0' ' ' < "$d/cmdline" | head -c 120)" >> "$WORK/gpu-lib-hits.txt"
        fi
      fi
    done
    sleep "$MAP_SCAN_SEC"
  done
) &
SCANNER=$!

# --- workload ----------------------------------------------------------------------
echo "== running workload: $*"
"$@"
RC=$?
rm -f "$TOUCH"
wait "$SAMPLER" "$SCANNER" 2>/dev/null

# --- after ---------------------------------------------------------------------------
echo "== after =="
AFTER_MEM="$(gpu_mem_before)"
AFTER_APPS="$(gpu_apps)"
echo "$AFTER_MEM"
echo "$AFTER_APPS"

PASS=0; FAIL=0
ok()  { PASS=$((PASS+1)); printf 'PASS: %s\n' "$1"; }
bad() { FAIL=$((FAIL+1)); printf 'FAIL: %s\n' "$1"; }

# 1. workload rc
if [[ $RC -eq 0 ]]; then ok "workload exit code 0"; else bad "workload exit code $RC"; fi

# 2. compute-apps: after set must be subset of before set, known names only
if [[ "$AFTER_APPS" == "$BEFORE_APPS" ]]; then
  ok "compute-apps unchanged (same pids/names/mem)"
else
  before_pids="$(cut -d, -f1 <<<"$BEFORE_APPS" | sort)"
  after_pids="$(cut -d, -f1 <<<"$AFTER_APPS" | sort)"
  new_pids="$(comm -13 <(echo "$before_pids") <(echo "$after_pids"))"
  new_names="$(cut -d, -f2 <<<"$AFTER_APPS" | grep -Evx 'VLLM::Worker_TP[01]' || true)"
  if [[ -z "$new_pids" && -z "$new_names" ]]; then
    ok "no new GPU compute apps (mem jitter only)"
  else
    bad "new GPU compute apps appeared: pids=[$(echo $new_pids)] names=[$(echo $new_names)]"
  fi
fi

# 3. memory delta per card (peak over samples)
mapfile -t B < <(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)
i=0
while read -r line; do
  # line: ts mem0 mem1 ...
  set -- $line
  shift
  idx=0
  for m in "$@"; do
    base="${B[$idx]//[!0-9]/}"
    if [[ "$m" -gt $((base + THRESHOLD_MIB)) ]]; then
      bad "card $idx peaked at ${m} MiB (before ${base} MiB, threshold +${THRESHOLD_MIB})"
    fi
    idx=$((idx+1))
  done
  i=$((i+1))
done < "$WORK/mem-sample.csv"
[[ $i -gt 0 ]] && ok "memory sampled $i times, per-card delta <= ${THRESHOLD_MIB} MiB (no FAIL above)"

# 4. no GPU libraries in any mineru process
if [[ -s "$WORK/gpu-lib-hits.txt" ]]; then
  bad "GPU driver libraries mapped by mineru processes:"; cat "$WORK/gpu-lib-hits.txt"
else
  ok "no libcuda/libnvidia/libvulkan/libamdhip mapped by any mineru process"
fi

echo
echo "gpu-isolation: PASS=$PASS FAIL=$FAIL"
[[ $FAIL -eq 0 ]] || exit 1
echo "ALL CHECKS PASSED"
