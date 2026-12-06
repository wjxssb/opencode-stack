#!/usr/bin/env bash
# opencode-document sandbox self-test (Phase 1).
#
# Proves the production bwrap sandbox, against the PRODUCTION paths:
#   1. no GPU device nodes (/dev)
#   2. no network
#   3. onnxruntime CPU-only providers
#   4. models verify (tier basic, onnx)
#   5. flash parse smoke (electronic PDF, 3 pages; page_idx + page_count check)
#   6. basic parse smoke (2 pages, cold ONNX load)
#   7. standard tier fails CLOSED inside the sandbox (RC=1, no crash)
#   8. host model base dir untouched (file inventory + sizes)
#
# Exit 0 only if every check passes. bwrap missing => hard fail (isolation
# cannot be downgraded).
set -u

VENV="${HOME}/.local/share/opencode-document/mineru/4.0.7/venv"
MINERU_HOME="${HOME}/.local/share/opencode-document/mineru"
CONFIG="${MINERU_HOME}/config.yaml"
MODEL_BASE_DIR="${HOME}/ai/models/mineru-4.0.7-onnx"
TEST_PDF="/usr/share/doc/shared-mime-info/shared-mime-info-spec.pdf"
SCRATCH="${TMPDIR:-/tmp}/opencode/document-selftest"

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf 'PASS: %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf 'FAIL: %s\n' "$1"; }

[[ -x "${VENV}/bin/mineru-kit" ]] || { echo "FAIL: production venv missing: $VENV" >&2; exit 1; }
[[ -f "$CONFIG" ]] || { echo "FAIL: production config missing: $CONFIG" >&2; exit 1; }
[[ -d "${MODEL_BASE_DIR}/MinerU-4_models_onnx" ]] || { echo "FAIL: model base missing: $MODEL_BASE_DIR" >&2; exit 1; }
[[ -f "$TEST_PDF" ]] || { echo "FAIL: test pdf missing: $TEST_PDF" >&2; exit 1; }
command -v bwrap >/dev/null 2>&1 || { echo "FAIL: bwrap not available (isolation cannot be downgraded)" >&2; exit 1; }

# .locks must pre-exist inside the (ro-bound) base dir so the rw nested bind
# has a mount point
mkdir -p "${MODEL_BASE_DIR}/.locks"
rm -rf "$SCRATCH"
mkdir -p "$SCRATCH/work/home" "$SCRATCH/work/in" "$SCRATCH/work/out" "$SCRATCH/locks"
cp "$TEST_PDF" "$SCRATCH/work/in/sample.pdf"

inventory() {
  find "$MODEL_BASE_DIR" -type f -print0 2>/dev/null | sort -z \
    | xargs -0 stat -c '%n %s %Y' 2>/dev/null
}
INV_BEFORE="$(inventory)"

run_sandbox() {
  # $1 = script path under $SCRATCH/work (visible as /work inside sandbox)
  exec bwrap \
    --unshare-all \
    --die-with-parent \
    --new-session \
    --hostname docsandbox \
    --cap-drop ALL \
    --clearenv \
    --dev /dev \
    --proc /proc \
    --tmpfs /tmp \
    --bind "$SCRATCH/work" /work \
    --tmpfs /work/home/.mineru \
    --ro-bind "$CONFIG" /work/home/.mineru/config.yaml \
    --ro-bind "$MODEL_BASE_DIR" /work/home/.mineru/models \
    --bind "$SCRATCH/locks" /work/home/.mineru/models/.locks \
    --ro-bind "$VENV" "$VENV" \
    --ro-bind /usr /usr \
    --ro-bind /lib /lib \
    --ro-bind /lib64 /lib64 \
    --ro-bind /bin /bin \
    --ro-bind /etc /etc \
    --ro-bind /sys /sys \
    --setenv PATH "$VENV/bin:/usr/bin:/bin" \
    --setenv HOME /work/home \
    --setenv MINERU_HOME /work/home/.mineru \
    --setenv MINERU_MODEL_BASE_DIR /work/home/.mineru/models \
    --setenv LANG C.UTF-8 \
    --setenv MINERU_TABLE_DEVICE cpu \
    --setenv HF_HUB_OFFLINE 1 \
    --setenv TRANSFORMERS_OFFLINE 1 \
    --setenv HF_HUB_DISABLE_TELEMETRY 1 \
    --setenv CUDA_VISIBLE_DEVICES "" \
    --setenv NVIDIA_VISIBLE_DEVICES void \
    --setenv HIP_VISIBLE_DEVICES "" \
    --setenv ROCR_VISIBLE_DEVICES "" \
    --setenv VK_ICD_FILENAMES /nonexistent \
    --setenv VK_DRIVER_FILES /nonexistent \
    --setenv GGML_VK_VISIBLE_DEVICES "" \
    --setenv OMP_NUM_THREADS 8 \
    -- bash /work/"$1"
}

# --- check 1: /dev contents ---------------------------------------------------
cat > "$SCRATCH/work/ck-dev.sh" <<'EOF'
set -e
if ls /dev | grep -Eq 'nvidia|dri|kfd'; then
  echo "GPU-DEVICE-VISIBLE: $(ls /dev | grep -E 'nvidia|dri|kfd' | tr '\n' ' ')"
  exit 1
fi
echo "dev-ok: $(ls /dev | tr '\n' ' ')"
EOF
if out="$(run_sandbox ck-dev.sh 2>&1)"; then ok "/dev contains no nvidia*/dri/kfd"; else bad "/dev check failed: $out"; fi

# --- check 2: network unreachable ----------------------------------------------
cat > "$SCRATCH/work/ck-net.sh" <<EOF
set -e
"${VENV}/bin/python" - <<'PY'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(3)
try:
    s.connect(("1.1.1.1", 443))
except OSError as e:
    print("net-ok:", e.__class__.__name__, e)
else:
    raise SystemExit("NET-REACHABLE")
PY
EOF
if out="$(run_sandbox ck-net.sh 2>&1)"; then ok "network unreachable in sandbox"; else bad "network check failed: $out"; fi

# --- check 3: onnxruntime providers ----------------------------------------------
cat > "$SCRATCH/work/ck-ort.sh" <<EOF
set -e
"${VENV}/bin/python" - <<'PY'
import onnxruntime as ort
ps = ort.get_available_providers()
assert "CPUExecutionProvider" in ps, ps
assert not any("CUDA" in p or "Vulkan" in p for p in ps), ps
print("ort-ok:", ps)
PY
EOF
if out="$(run_sandbox ck-ort.sh 2>&1)"; then ok "onnxruntime providers CPU-only"; else bad "ort check failed: $out"; fi

# --- check 4: models verify -------------------------------------------------------
cat > "$SCRATCH/work/ck-verify.sh" <<EOF
set -e
"${VENV}/bin/mineru-kit" models verify --tier basic --small-backend onnx
EOF
if out="$(run_sandbox ck-verify.sh 2>&1)"; then ok "models verify --tier basic in sandbox"; else bad "models verify failed: $out"; fi

# --- check 5: flash smoke (electronic, 3 pages) -----------------------------------
cat > "$SCRATCH/work/ck-flash.sh" <<EOF
set -e
"${VENV}/bin/mineru-kit" parse /work/in/sample.pdf -o /work/out/flash \
  -f middle_json -p 2-4 --tier flash
test -s /work/out/flash/sample.json
"${VENV}/bin/python" - <<'PY'
import json
d = json.load(open("/work/out/flash/sample.json"))
assert [p["page_idx"] for p in d["pages"]] == [1, 2, 3], [p["page_idx"] for p in d["pages"]]
assert d["metadata"]["document"]["page_count"] == 19
assert d["extensions"]["mineru"] == {"tier": "flash", "parse_mode": "txt"}
print("flash-ok")
PY
EOF
if out="$(run_sandbox ck-flash.sh 2>&1)"; then ok "flash parse 3 pages (page_idx 1-3, full page_count 19)"; else bad "flash smoke failed: $out"; fi

# --- check 6: basic smoke (2 pages, cold model load) --------------------------------
cat > "$SCRATCH/work/ck-basic.sh" <<EOF
set -e
"${VENV}/bin/mineru-kit" parse /work/in/sample.pdf -o /work/out/basic \
  -f middle_json -p 1-2 --tier basic
"${VENV}/bin/python" - <<'PY'
import json
d = json.load(open("/work/out/basic/sample.json"))
assert [p["page_idx"] for p in d["pages"]] == [0, 1]
assert d["extensions"]["mineru"]["tier"] == "basic"
assert sum(len(p.get("blocks", [])) for p in d["pages"]) > 0
print("basic-ok")
PY
EOF
if out="$(run_sandbox ck-basic.sh 2>&1)"; then ok "basic parse 2 pages (cold ONNX load, CPU)"; else bad "basic smoke failed: $out"; fi

# --- check 7: standard tier fails closed ----------------------------------------------
cat > "$SCRATCH/work/ck-standard.sh" <<EOF
"${VENV}/bin/mineru-kit" parse /work/in/sample.pdf -o /work/out/std \
  -f middle_json -p 1 --tier standard
rc=\$?
echo "STD-RC=\$rc"
tail -1
EOF
out="$(run_sandbox ck-standard.sh 2>&1)"; rc=$?
std_rc="$(grep -o 'STD-RC=[0-9]*' <<<"$out" | head -1 | cut -d= -f2)"
if [[ "$rc" -eq 0 && -n "$std_rc" && "$std_rc" -ne 0 ]]; then
  ok "standard tier fails closed in sandbox (mineru rc=$std_rc, msg: $(grep -m1 '错误' <<<"$out" | head -c 100))"
else
  bad "standard tier did not fail closed: wrapper rc=$rc mineru rc='${std_rc:-?}' out=$(tail -3 <<<"$out")"
fi

# --- check 8: host model base untouched --------------------------------------------------
INV_AFTER="$(inventory)"
if [[ "$INV_BEFORE" == "$INV_AFTER" ]]; then
  ok "host model base dir untouched (inventory+sizes)"
else
  bad "host model base dir changed"; diff <(echo "$INV_BEFORE") <(echo "$INV_AFTER") | head >&2
fi

# --- summary --------------------------------------------------------------------------
echo
echo "selftest: PASS=$PASS FAIL=$FAIL"
if [[ $FAIL -gt 0 ]]; then exit 1; fi
echo "ALL CHECKS PASSED"
