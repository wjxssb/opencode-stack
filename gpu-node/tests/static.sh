#!/usr/bin/env bash
# Static checks that need no GPU and no network: shellcheck, Python syntax, JSON validity, source hashes against
# src/SOURCES.json, template placeholders, unit syntax (systemd-analyze when present) and a scan for private data.
# shellcheck disable=SC2015
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
fail=0
ok() { printf 'PASS  %s\n' "$*"; }
bad() { printf 'FAIL  %s\n' "$*"; fail=1; }

if command -v shellcheck >/dev/null; then
  if shellcheck install.sh client-links/pair-workstation.sh tests/*.sh; then ok "shellcheck"; else bad "shellcheck"; fi
else
  echo "SKIP  shellcheck (not installed)"
fi

python3 - <<'PY' && ok "python syntax (lib, tests, src) and JSON files" || bad "python syntax / JSON"
import json, pathlib, sys
root = pathlib.Path(".")
errors = 0
for p in sorted(root.rglob("*.py")):
    try:
        compile(p.read_text(), str(p), "exec")      # compile in memory: no __pycache__ in the tree
    except SyntaxError as exc:
        print("  syntax:", p, exc); errors += 1
for p in sorted(root.rglob("*.json")):
    try:
        json.loads(p.read_text())
    except ValueError as exc:
        print("  json:", p, exc); errors += 1
for p in sorted(root.glob("config/*.json.in")):
    import re
    try:
        json.loads(re.sub(r"@[A-Z_]+@", "X", p.read_text()))
    except ValueError as exc:
        print("  template:", p, exc); errors += 1
sys.exit(1 if errors else 0)
PY

python3 - <<'PY' && ok "src/ matches src/SOURCES.json (sha256 and file list)" || bad "src/SOURCES.json"
import hashlib, json, pathlib, sys
src = pathlib.Path("src")
doc = json.loads((src / "SOURCES.json").read_text())
errors = 0
for name, comp in doc["components"].items():
    have = {p.relative_to(src / name).as_posix(): p for p in (src / name).rglob("*") if p.is_file()}
    want = comp["files"]
    for rel in sorted(set(have) | set(want)):
        if rel not in have or rel not in want or hashlib.sha256(have[rel].read_bytes()).hexdigest() != want[rel]["sha256"]:
            print("  differs:", name, rel); errors += 1
sys.exit(1 if errors else 0)
PY

python3 - <<'PY' && ok "templates use only known placeholders" || bad "template placeholders"
import pathlib, re, sys
known = {"@PREFIX@", "@HOME@", "@STATE_DIR@", "@CONFIG_DIR@", "@RUNTIME_DIR@", "@GPU_UUID@", "@ASR_RELEASE@", "@RAG_RELEASE@", "@LLAMA_TAG@"}
unknown = set()
for p in list(pathlib.Path("units").glob("*.in")) + list(pathlib.Path("config").glob("*.in")):
    unknown |= set(re.findall(r"@[A-Z_]+@", p.read_text())) - known
print("  unknown:", sorted(unknown)) if unknown else None
sys.exit(1 if unknown else 0)
PY

# private data: IPs, host names, home paths of the reference machines, real GPU UUIDs, secrets
pattern='192\.168\.|100\.[0-9]+\.[0-9]+\.[0-9]+|dragonforge|/home/(frank|debian)|GPU-[0-9a-f]{8}|password|BEGIN .*PRIVATE'
hits="$(grep -rnIE "$pattern" . ../docs/GPU-NODE.md 2>/dev/null | grep -v 'tests/static.sh' | grep -v 'FAKE_GPU_UUID = "GPU-00000000-0000-0000-0000-00000000fa4e"' || true)"
if [ -z "$hits" ]; then ok "no private data patterns"; else bad "private data patterns:"; printf '%s\n' "$hits"; fi

if command -v systemd-analyze >/dev/null; then
  tmp="$(mktemp -d)"
  for f in units/*.in; do sed -e "s#@PREFIX@#/opt/opencode-gpu#g" "$f" > "$tmp/$(basename "${f%.in}")"; done
  cp client-links/*.service "$tmp/"
  # Missing executables are expected here (nothing is installed); anything else is reported.
  out="$(cd "$tmp" && systemd-analyze verify --man=no ./*.service ./*.timer 2>&1 | grep -v 'is not executable' || true)"
  if [ -z "$out" ]; then ok "systemd-analyze verify (syntax)"; else echo "$out"; bad "systemd-analyze verify"; fi
  rm -rf "$tmp"
else
  echo "SKIP  systemd-analyze (not installed)"
fi
exit $fail
