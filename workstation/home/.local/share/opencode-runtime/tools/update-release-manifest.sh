#!/usr/bin/env bash
# Re-pin release-manifest.json + rescue profile after replacing files in the
# active release (libexec/opencode, the inline-reviewer gateway.js and the trace plugin sources).
set -euo pipefail
R=/home/frank/.local/share/opencode-runtime/releases/2.0.7-cache22-5331d6cc
P=/home/frank/.config/opencode/rescue/profile.json
B=/home/frank/.local/share/opencode-runtime/release-manifest-backup-$(date +%Y%m%d%H%M%S)
mkdir -p "$B"
cp "$R/release-manifest.json" "$P" "$B/"
echo "backup: $B"
R="$R" P="$P" python3 - <<'EOF'
import json, hashlib, os
R, P = os.environ["R"], os.environ["P"]
mp = R + "/release-manifest.json"
m = json.load(open(mp))
for k in ["libexec/opencode", "plugins/inline-reviewer/src/gateway.js",
          "plugins/trace/src/compact.js", "plugins/trace/src/trace.js", "plugins/trace/src/store.js", "plugins/trace/src/handles.js",
          "plugins/trace/src/note-validation.js", "plugins/trace/src/present.js", "plugins/trace/src/tools.js", "plugins/trace/package.json",
          "plugins/inline-reviewer/activation.js", "plugins/inline-reviewer/src/index.js", "plugins/inline-reviewer/src/context-pack.js", "plugins/inline-reviewer/src/handoff-builder.js",
          "source-binding.json",
          # Supervisor plugin, installed from ~/src/opencode-supervisor (its RUNTIME_BASELINE.json).
          "plugins/supervisor/package.json", "plugins/supervisor/server.js",
          *sorted("plugins/supervisor/src/" + f for f in os.listdir(R + "/plugins/supervisor/src") if f.endswith(".js"))]:
    old = m["files"][k]["sha256"]
    m["files"][k]["sha256"] = hashlib.sha256(open(R + "/" + k, "rb").read()).hexdigest()
    print(f"{k}: {old[:12]} -> {m['files'][k]['sha256'][:12]}")
m["content_sha256"] = hashlib.sha256(json.dumps(m["files"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
open(mp, "w").write(json.dumps(m, indent=2) + "\n")
p = json.load(open(P))
p["release_manifest_sha256"] = hashlib.sha256(open(mp, "rb").read()).hexdigest()
open(P, "w").write(json.dumps(p, indent=2) + "\n")
bad = []
for rel, e in m["files"].items():
    a = os.path.join(R, rel)
    if e["type"] == "symlink":
        if os.readlink(a) != e["target"]: bad.append(rel)
    elif os.path.islink(a) or hashlib.sha256(open(a, "rb").read()).hexdigest() != e["sha256"] \
            or os.stat(a).st_mode & 0o777 != e["mode"]:
        bad.append(rel)
print(f"verified {len(m['files'])} entries, mismatches: {bad or 'none'}")
# Build identity: a version string can name several builds, so the record must name the exact one.
import subprocess, re
core = json.load(open(R + "/source-binding.json"))["core"]
binary = R + "/libexec/opencode"
sha = hashlib.sha256(open(binary, "rb").read()).hexdigest()
out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
built = re.search(r"\(build ([^)]+)\)", out)
problems = []
if core.get("binary_sha256") != sha: problems.append(f"source-binding binary_sha256 {str(core.get('binary_sha256'))[:12]} != installed {sha[:12]}")
if not built: problems.append(f"binary reports no build identity: {out!r}")
elif built.group(1).endswith("-dirty"): problems.append(f"binary was built from a dirty tree: {built.group(1)}")
elif not str(core.get("source_commit", "")).startswith(built.group(1)[:10]) and not built.group(1).startswith(str(core.get("source_commit", ""))):
    problems.append(f"binary build {built.group(1)} != source-binding source_commit {core.get('source_commit')}")
print(f"build identity: {out} sha256 {sha[:16]}; problems: {problems or 'none'}")
if problems: raise SystemExit(1)
EOF
