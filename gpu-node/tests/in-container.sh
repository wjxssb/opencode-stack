#!/usr/bin/env bash
# Inside a fresh debian:trixie (or ubuntu:24.04) container, as root. Called by docker-test.sh.
# Verifies: static checks, --dry-run changes nothing, --deps-only, a real per-user install of everything that needs no
# GPU (venvs, models and the llama.cpp build skipped), --check, idempotency, backups, token handling, and the generated
# socket/token paths against the packaged fake speech daemon and its client.
# shellcheck disable=SC2015,SC1091
set -uo pipefail
G=/src/gpu-node
UUID=GPU-ABCDEF00-1111-2222-3333-444444444444   # a made-up card
SKIP=(--gpu-uuid "$UUID" --skip-gpu-check --no-venv --no-models --no-build --no-systemd)
fail=0
ok() { printf 'PASS  %s\n' "$*"; }
bad() { printf 'FAIL  %s\n' "$*"; fail=1; }
section() { printf '\n######## %s\n' "$*"; }

section "tools for the test itself"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends shellcheck python3 systemd ca-certificates >/dev/null \
  && ok "apt: shellcheck python3 systemd" || bad "apt for test tools"
. /etc/os-release; echo "image: $PRETTY_NAME, python $(python3 -V 2>&1)"

section "static checks"
bash "$G/tests/static.sh" || bad "static checks"

section "--dry-run as root changes nothing"
touch /tmp/marker; sleep 1
out="$("$G/install.sh" --dry-run 2>&1)"; rc=$?
echo "$out" | tail -25
[ $rc = 0 ] && ok "install.sh --dry-run exit 0" || bad "install.sh --dry-run exit $rc"
new="$(find / -xdev -newer /tmp/marker \( -type f -o -type d -o -type l \) 2>/dev/null | grep -vE '^/(proc|sys|dev|run|tmp)(/|$)|^/var/(cache|lib/apt)' || true)"
[ -z "$new" ] && ok "dry run wrote nothing" || { bad "dry run wrote:"; echo "$new" | head; }
echo "$out" | grep -q '\[dry-run\] run: apt-get install' && ok "dry run shows the apt step" || bad "dry run apt step missing"
echo "$out" | grep -q 'download https://huggingface.co/black-forest-labs' && ok "dry run plans the gated FLUX download" || bad "dry run FLUX plan missing"

section "--deps-only as root"
"$G/install.sh" --deps-only >/tmp/deps.log 2>&1 && ok "install.sh --deps-only" || { bad "deps-only"; tail -20 /tmp/deps.log; }
for p in python3-venv git curl build-essential cmake libsndfile1; do
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || bad "package $p missing"
done
"$G/install.sh" "${SKIP[@]}" >/tmp/root.log 2>&1; [ $? = 2 ] && ok "a real install as root is refused" || bad "root install not refused"

section "real install as an ordinary user (no GPU: venvs, models, llama.cpp build and systemctl skipped)"
useradd -m -u 1234 -s /bin/bash tester
as() { runuser -u tester -- env HOME=/home/tester XDG_RUNTIME_DIR=/tmp/rt-1234 USER=tester "$@"; }
as mkdir -m 700 -p /tmp/rt-1234
as "$G/install.sh" "${SKIP[@]}" >/tmp/run1.log 2>&1; rc=$?
tail -12 /tmp/run1.log
[ $rc = 0 ] && ok "first install exit 0" || { bad "first install exit $rc"; tail -40 /tmp/run1.log; }
H=/home/tester; P=$H/.local/share/opencode-gpu
for f in "$P/asr/release/current/asrnode/server.py" "$P/rag/release/current/ragnode/server.py" \
         "$P/comfyui/opencode-figures/current/figgen.py" "$H/.local/share/logcap/current/logcap.py" \
         "$H/.config/opencode-asr/config.json" "$H/.config/opencode-rag/config.json" "$H/.config/logcap/rules.json" \
         "$H/.config/opencode-gpu/gpu.env" "$H/.config/opencode-gpu/install.json" \
         "$H/.config/systemd/user/opencode-asr.service" "$H/.config/systemd/user/opencode-rag.service" \
         "$H/.config/systemd/user/opencode-figures-comfy.service" "$H/.config/systemd/user/logcap.service" "$H/.config/systemd/user/logcap.timer"; do
  [ -e "$f" ] || bad "missing $f"
done
ok "expected files present"
for t in opencode-asr/client.token opencode-asr/scheduler.token opencode-rag/client.token; do
  f=$H/.local/state/$t
  [ "$(stat -c %a "$f")" = 600 ] && [ "$(stat -c %U "$f")" = tester ] && [ "$(tr -d '\n' < "$f" | wc -c)" -ge 32 ] || bad "token $t mode/owner/length"
done
[ "$(stat -c %a "$H/.local/state/opencode-asr")" = 700 ] || bad "token dir mode"
ok "tokens 0600, 32+ chars, owned by the user"
cmp -s "$H/.local/state/opencode-asr/client.token" "$H/.local/state/opencode-asr/scheduler.token" && bad "client and scheduler tokens equal" || ok "client and scheduler tokens differ"
[ "$(stat -c %a "$H/.config/opencode-asr/config.json")" = 600 ] && ok "configs 0600" || bad "config mode"
grep -q "COMFY = Path('$P/comfyui')" "$P/comfyui/opencode-figures/current/figgen.py" && ok "figgen.py points at the prefix" || bad "figgen patch"
grep -rq '/srv/' "$H/.config/systemd/user" "$H/.config/opencode-asr" "$H/.config/opencode-rag" && bad "a /srv path leaked into units/configs" || ok "no /srv paths in rendered units/configs"
grep -q 'ExecStart=%h/.local/share/opencode-gpu/asr/venv/bin/python' "$H/.config/systemd/user/opencode-asr.service" && ok "units use %h for a prefix under home" || bad "unit prefix rendering"
grep -q "\"gpu_uuid\": \"$UUID\"" "$H/.config/opencode-rag/config.json" && grep -q "CUDA_VISIBLE_DEVICES=$UUID" "$H/.config/opencode-gpu/gpu.env" && ok "GPU UUID rendered into config and gpu.env" || bad "GPU UUID rendering"
as test -w "$P/asr/release/current/asrnode/server.py" && bad "release files writable" || ok "release files read-only"

section "--check"
as "$G/install.sh" --check "${SKIP[@]}" >/tmp/check.log 2>&1; rc=$?
cat /tmp/check.log
[ $rc = 0 ] && ok "--check passes" || bad "--check exit $rc"

section "idempotency"
tok="$(sha256sum "$H/.local/state/opencode-rag/client.token")"
as "$G/install.sh" "${SKIP[@]}" >/tmp/run2.log 2>&1 || bad "second run failed"
grep -q 'files written: 0, unchanged: [0-9]*, backups kept: 0' /tmp/run2.log && ok "second run changes nothing ($(grep -o 'files written.*' /tmp/run2.log))" || { bad "second run changed files"; grep -E 'wrote|kept|files written' /tmp/run2.log; }
[ "$tok" = "$(sha256sum "$H/.local/state/opencode-rag/client.token")" ] && ok "tokens kept" || bad "token replaced"

section "a hand-edited file is backed up, not lost"
as sed -i 's/"pre_roll_ms": 400/"pre_roll_ms": 401/' "$H/.config/opencode-asr/config.json"
as "$G/install.sh" "${SKIP[@]}" >/tmp/run3.log 2>&1 || bad "third run failed"
compgen -G "$H/.config/opencode-asr/config.json.bak-*" >/dev/null && grep -q '"pre_roll_ms": 401' "$H"/.config/opencode-asr/config.json.bak-* && grep -q '"pre_roll_ms": 400' "$H/.config/opencode-asr/config.json" \
  && ok "edited config kept as config.json.bak-<time>, template restored" || bad "backup behaviour"
as bash -c "chmod u+w '$P/asr/release/current/PROTOCOL.md' && echo tampered >> '$P/asr/release/current/PROTOCOL.md'"
as "$G/install.sh" "${SKIP[@]}" --only asr >/tmp/run4.log 2>&1 || bad "fourth run failed"
compgen -G "$P/asr/release/asr-node-580533999022.bak-*" >/dev/null && ! grep -q tampered "$P/asr/release/current/PROTOCOL.md" \
  && ok "a modified release is set aside and reinstalled" || bad "release repair"

section "--only and the rag->asr dependency"
useradd -m -u 1235 -s /bin/bash tester2
runuser -u tester2 -- env HOME=/home/tester2 XDG_RUNTIME_DIR=/tmp/rt-1235 USER=tester2 "$G/install.sh" "${SKIP[@]}" --only rag >/tmp/only.log 2>&1
[ $? = 2 ] && grep -q 'rag needs asr' /tmp/only.log && ok "--only rag without asr is refused with a reason" || bad "--only rag dependency"
runuser -u tester2 -- env HOME=/home/tester2 XDG_RUNTIME_DIR=/tmp/rt-1235 USER=tester2 "$G/install.sh" "${SKIP[@]}" --only logcap,asr --prefix /home/tester2/gpu >/tmp/only2.log 2>&1 \
  && [ -e /home/tester2/gpu/asr/release/current ] && [ ! -e /home/tester2/gpu/rag ] && [ ! -e /home/tester2/gpu/comfyui ] \
  && grep -q 'ExecStart=%h/gpu/asr/venv/bin/python' /home/tester2/.config/systemd/user/opencode-asr.service \
  && ok "--only logcap,asr with a custom --prefix installs just those" || { bad "--only/--prefix"; tail -20 /tmp/only2.log; }

section "generated socket and token work with the packaged fake speech daemon and its client"
cfg=$H/.config/opencode-asr/config.json
sock="$(python3 -c "import json;print(json.load(open('$cfg'))['socket'])")"
tokf="$(python3 -c "import json;print(json.load(open('$cfg'))['token_file'])")"
as mkdir -m 700 -p "$(dirname "$sock")"
cd "$P/asr/release/current" || exit 1
as timeout 60 python3 -B -m asrnode.fake --socket "$sock" --token-file "$tokf" >/tmp/fake.log 2>&1 &
for _ in $(seq 50); do [ -S "$sock" ] && break; sleep 0.2; done
as timeout 30 python3 -B -m asrnode.client --socket "$sock" --token-file "$tokf" status >/tmp/status.json 2>&1 \
  && grep -q '"type": *"status"' /tmp/status.json && ok "asrnode.client status over the generated socket with the generated token" || { bad "fake daemon status"; cat /tmp/status.json /tmp/fake.log | head -20; }
echo wrongwrongwrongwrongwrongwrongwrong > /tmp/wrong.token; chown tester /tmp/wrong.token; chmod 600 /tmp/wrong.token
as timeout 30 python3 -B -m asrnode.client --socket "$sock" --token-file /tmp/wrong.token status >/tmp/status2.json 2>&1
grep -q UNAUTHORIZED /tmp/status2.json && ok "a wrong token is refused (UNAUTHORIZED)" || { bad "wrong token not refused"; head -5 /tmp/status2.json; }
pkill -u tester -f asrnode.fake; cd / || exit 1

section "packaged unit tests that need only the standard library"
cd "$P/asr/release/current" && as timeout 300 python3 -B -m unittest -q tests.test_protocol tests.test_guard tests.test_fake >/tmp/ut.log 2>&1 \
  && ok "asr-node unit tests (protocol, guard, fake): $(tail -1 /tmp/ut.log)" || { bad "asr-node unit tests"; tail -15 /tmp/ut.log; }
cd / || exit 1

section "pair-workstation.sh"
bash "$G/client-links/pair-workstation.sh" --help >/dev/null && ok "pair-workstation.sh --help" || bad "pair --help"

printf '\n%s\n' "$([ $fail = 0 ] && echo 'ALL CONTAINER TESTS PASSED' || echo 'SOME CONTAINER TESTS FAILED')"
exit $fail
