"""Read-only production identity capture for the memory rollout.

Never persists credentials. Never calls a mutating endpoint. Output is JSON on
stdout or a file; `--receipt` additionally writes an immutable (0444) receipt
whose name contains the SHA256 of the captured document.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
CONFIG = HOME / ".config/opencode/opencode.jsonc"
REGISTRY = HOME / ".config/opencode/service-local.json"
SECRET_KEY = re.compile(r"key|token|secret|password|authorization|credential|bearer", re.I)

PROTECTED = [
    "~/.config/opencode/opencode.jsonc",
    "~/.config/opencode/service-local.json",
    "~/.local/share/opencode-runtime/current/source-binding.json",
    "~/.local/share/opencode-runtime/current/release-manifest.json",
    "~/.local/state/cwk/protected/host.json",
    "~/.local/share/cwk/current/native/opencode",
    "~/.local/share/cwk/current/cwkd",
]
REPOS = ["~/opencode-canonical/core", "~/opencode-canonical/trace", "~/opencode-canonical/supervisor",
         "~/opencode-canonical/strata", "~/opencode-harness-consolidation", "~/agent-memory-s-tier-20261007"]
SERVICES_USER = ["cwkd-protected.service", "qwen-flash.service", "qwen-flash-watchdog.service",
                 "local-model-switch.service", "engineering-memory.target", "engineering-memory-hindsight.service",
                 "engineering-memory-bridge.service", "engineering-memory-capture.service"]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def redact(value, key=""):
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if key and SECRET_KEY.search(key) and isinstance(value, str):
        return "<redacted sha256:%s>" % hashlib.sha256(value.encode()).hexdigest()[:12]
    return value


def proc_identity(pid):
    proc = Path("/proc") / str(pid)
    try:
        stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        exe = os.readlink(proc / "exe")
        args = (proc / "cmdline").read_bytes().split(b"\0")
        return {"pid": pid, "start_ticks": int(stat[19]), "exe": exe, "exe_sha256": sha256(proc / "exe"),
                "argv": [a.decode(errors="replace") for a in args if a][:8]}
    except OSError as exc:
        return {"pid": pid, "error": type(exc).__name__}


def db_fds(pid):
    out = set()
    try:
        for entry in (Path("/proc") / str(pid) / "fd").iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if re.search(r"\.(db|sqlite)(-wal|-shm)?$", target):
                out.add(target)
    except OSError:
        pass
    return sorted(out)


def api():
    reg = json.loads(REGISTRY.read_text())
    base = "http://%s:%s" % (reg["hostname"], reg["port"])
    auth = base64.b64encode(("opencode:" + reg["password"]).encode()).decode()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Authorization": "Basic " + auth})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)
    return base, get


def load_config():
    text = CONFIG.read_text()
    return json.loads(re.sub(r"(?m)^\s*//.*$", "", text))


def pids_by_exe_suffix(suffix):
    found = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            if os.readlink(p / "exe").endswith(suffix):
                found.append(int(p.name))
        except OSError:
            pass
    return sorted(found)


def unit_state(unit):
    r = subprocess.run(["systemctl", "--user", "show", unit, "-p", "ActiveState,SubState,MainPID,UnitFileState,FragmentPath"],
                       capture_output=True, text=True)
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def git_head(path):
    p = Path(path).expanduser()
    r = subprocess.run(["git", "-C", str(p), "rev-parse", "HEAD"], capture_output=True, text=True)
    d = subprocess.run(["git", "-C", str(p), "status", "--porcelain"], capture_output=True, text=True)
    return {"path": str(p), "head": r.stdout.strip() or None, "dirty_entries": len(d.stdout.splitlines()) if r.returncode == 0 else None}


def get_json(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:  # noqa: BLE001 - recorded, not raised
        return {"error": type(exc).__name__}


def listening():
    r = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True)
    rows = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and (parts[3].startswith("127.0.0.1:") or parts[3].startswith("[::1]:") or parts[3].startswith("0.0.0.0:")):
            rows.append({"local": parts[3], "proc": parts[5] if len(parts) > 5 else None})
    return rows


def capture():
    base, get = api()
    info = get("/api/info")
    plugins = get("/api/plugin")["data"]
    providers = get("/api/provider")["data"]
    cfg = load_config()
    pid = info["pid"]
    oc_pids = pids_by_exe_suffix("/libexec/opencode")
    plugin_files = []
    for p in plugins:
        path = p.get("source", {}).get("path")
        if path:
            plugin_files.append({"id": p["id"], "path": path, "sha256": sha256(path), "status": p["state"]["status"]})
    protected = []
    for raw in PROTECTED:
        path = Path(raw).expanduser()
        try:
            protected.append({"path": str(path), "resolved": str(path.resolve()), "sha256": sha256(path)})
        except OSError as exc:
            protected.append({"path": str(path), "error": type(exc).__name__})
    gateway = get_json("http://127.0.0.1:18080/switch/status")
    models = get_json("http://127.0.0.1:18083/v1/models")
    metrics = get_json("http://127.0.0.1:18083/metrics")
    qwen_pid = gateway.get("pid") if isinstance(gateway, dict) else None
    docker = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
                            capture_output=True, text=True).stdout.splitlines()
    return {
        "observed_utc": datetime.now(timezone.utc).isoformat(),
        "observer": "agent-memory production rollout baseline.py (read-only)",
        "opencode": {
            "api_base": base, "api_info": info, "server_identity": proc_identity(pid),
            "all_opencode_processes": [proc_identity(p) for p in oc_pids],
            "db_fds": db_fds(pid),
            "builtin_plugin_count": sum(1 for p in plugins if p["source"]["type"] == "builtin"),
            "local_plugins": plugin_files,
            "config_sha256": sha256(CONFIG),
            "config_plugins": redact(cfg.get("plugins")),
            "provider_config": redact(cfg.get("providers")),
            "default_model": cfg.get("model"), "agents_models": {k: v.get("model") for k, v in (cfg.get("agents") or {}).items() if isinstance(v, dict)},
            "provider_policies": cfg.get("experimental", {}).get("policies"),
            "provider_ids_loaded": [p.get("id") for p in providers],
            "compaction": cfg.get("compaction"), "tokenizer": cfg.get("tokenizer"), "lsp": cfg.get("lsp"),
        },
        "authorities": {
            "native_compaction": "OpenCode SessionRunner (compaction.auto=%s)" % (cfg.get("compaction") or {}).get("auto"),
            "acp": "OpenCode core ACP (compaction.acp=%s)" % json.dumps((cfg.get("compaction") or {}).get("acp")),
            "trace": next((x for x in plugin_files if x["id"] == "opencode-trace"), None),
            "supervisor": next((x for x in plugin_files if x["id"].startswith("opencode-supervisor")), None),
            "cwk_plugin": next((x for x in plugin_files if x["id"] == "codewhale-kernel"), None),
            "cwkd": proc_identity(int(unit_state("cwkd-protected.service").get("MainPID", "0") or 0)),
        },
        "local_qwen": {"models": models, "gateway": gateway, "backend_live": metrics.get("live") if isinstance(metrics, dict) else metrics,
                       "backend_identity": proc_identity(qwen_pid) if qwen_pid else None},
        "services": {u: unit_state(u) for u in SERVICES_USER},
        "listening": listening(),
        "docker": docker,
        "protected_files": protected,
        "repositories": [git_head(r) for r in REPOS],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--receipt-dir")
    ap.add_argument("--label", default="baseline")
    a = ap.parse_args()
    doc = capture()
    body = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if a.out:
        Path(a.out).write_text(body)
    if a.receipt_dir:
        digest = hashlib.sha256(body.encode()).hexdigest()
        path = Path(a.receipt_dir) / ("%s-%s-%s.json" % (a.label, doc["observed_utc"][:19].replace(":", ""), digest[:16]))
        path.write_text(body)
        os.chmod(path, 0o444)
        print(json.dumps({"receipt": str(path), "sha256": digest}))
    if not a.out and not a.receipt_dir:
        sys.stdout.write(body)


if __name__ == "__main__":
    main()
