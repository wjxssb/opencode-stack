"""opencode-remote-pack full mode: the other machine runs this machine's whole OpenCode — the same Core, every plugin,
every MCP server, the Kernel, the agent screen and its browser, the same config and units — installed byte for byte
by the opencode-setup installer from a snapshot of what is live here, and this machine's TUI works on it through
`opencode ssh <name>` (Core's full-fork path: the remote service runs everything, the TUI attaches through SSH).

Why (2026-11-14, the user: 「远程 SSH要求本地用的一切东西，那边都能用 mcp 插件 运行架构逻辑什么的都一样」): the class-B
pack carries only what a host view runs; the tools that act on a screen still ran here. In full mode nothing runs here
but the TUI: the remote's own service loads the identical stack, and the connection is refused unless its executable,
release and database identity are the ones pinned in the profile (written from this machine's live identity).

  pack.py full-install NAME --target T [ssh options] [--remote-packs DIR] [--apt] [--with PROFILES] [--with-keys]
  pack.py profile NAME --target T [ssh options] [--model-relay] [--apply]   the ssh.json profile pinned to this machine
  pack.py check NAME                                                         opencode ssh --profile NAME --check, and
                                                                             the plugins/MCP it shows against this machine's
  pack.py connect NAME                                                       opencode ssh --profile NAME (the TUI)

Limits, said plainly: the installer writes the paths of this machine, so the remote account's home must be the same
(/home/frank; another user name with that home works, as in the rebuild VM); hardware stays where it is (the local
model is reached through a reverse tunnel, --model-relay); secrets travel only with --with-keys.
"""
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
SETUP = HOME / "opencode-setup"
SSH_JSON = HOME / ".config/opencode/ssh.json"
RUNTIME = HOME / ".local/share/opencode-runtime/current"
SERVICE = HOME / ".local/state/opencode/service.json"
CONFIG = HOME / ".config/opencode/opencode.jsonc"
REMOTE_ROOT = ".cache/opencode-remote-full"


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def local_identity():
    """This machine's live full-fork identity: what the remote must equal."""
    release = RUNTIME.resolve()
    manifest = json.loads((release / "ssh-release-manifest.json").read_text())
    unsigned = {k: v for k, v in manifest.items() if k != "digest"}
    digest = hashlib.sha256(json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != manifest["digest"]:
        raise Refused("LOCAL_RELEASE_MANIFEST_DAMAGED", str(release))
    exe = release / manifest["executable"]
    return {"release": str(release), "releaseDigest": digest, "executableSha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
            "database": str(HOME / ".local/share/opencode/opencode.db")}


def local_catalog():
    """The plugins and MCP servers this machine runs for its home directory (its own runtime catalog)."""
    import base64, urllib.parse, urllib.request
    reg = json.loads(SERVICE.read_text())
    auth = "Basic " + base64.b64encode(("opencode:" + reg["password"]).encode()).decode()
    url = reg["url"].rstrip("/") + "/api/experimental/runtime/catalog?" + urllib.parse.urlencode({"directory": str(HOME)})
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": auth}), timeout=15) as r:
        catalog = json.loads(r.read())
    here = next((l for l in catalog.get("locations", []) if l.get("directory") == str(HOME) and not l.get("workspaceID")), None)
    if not here:
        raise Refused("LOCAL_CATALOG_NOT_LOADED", "this machine has no loaded location for its home directory")
    # External plugins only (the remote probe lists those; built-in ones come with the executable).
    plugins = sorted({p["id"] for p in here.get("plugins", []) if p.get("id") and (p.get("source") or {}).get("type") != "builtin"
                      and (p.get("state") or {}).get("status") == "active"})
    mcp = sorted({m["name"] for m in here.get("mcp", []) if m.get("name") and (m.get("status") or {}).get("status") == "connected"})
    return {"plugins": plugins, "mcp": mcp}


def local_model_ports(config=CONFIG):
    """The loopback ports this machine's providers are reached at (local-qwen-auto: the gateway in front of Bonsai,
    127.0.0.1:18080): the remote's identical config points at the same ports, so each one is forwarded back here."""
    import re
    from urllib.parse import urlsplit
    sys_path_pack = __import__("pack")
    cfg = sys_path_pack.load_jsonc(config)
    ports = set()
    # the providers, and the admission queue's load probes (Bonsai's /v1/load at 127.0.0.1:18086): the remote's
    # admission then reads the same backend load this machine's does
    sources = [*(cfg.get("providers") or {}).values(), *((cfg.get("admission") or {}).get("backends") or {}).values()]
    for provider in sources:
        if not isinstance(provider, dict):
            continue
        for value in re.findall(r'"(?:baseURL|baseUrl|url|loadURL)"\s*:\s*"([^"]+)"', json.dumps(provider)):
            u = urlsplit(value)
            if u.hostname in ("127.0.0.1", "localhost") and u.port:
                ports.add(u.port)
    return sorted(port for port in ports if listening(port))


def listening(port):
    """Something answers on 127.0.0.1:port here (a provider that is not running is not forwarded)."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def profile(name, target, model_relay=True, expected=None):
    ident = expected or local_identity()
    cat = local_catalog() if expected is None else {"plugins": expected.get("plugins", []), "mcp": expected.get("mcp", [])}
    p = {"target": target, "directory": str(HOME),
         "release": "~/.local/share/opencode-runtime/current", "registration": "~/.local/state/opencode/service.json",
         "expected": {"executableSha256": ident["executableSha256"], "releaseDigest": ident["releaseDigest"],
                      "database": ident["database"], "plugins": cat["plugins"], "mcp": cat["mcp"]}}
    if model_relay:
        p["reverse"] = [{"remote": port, "local": port} for port in local_model_ports()]
    return p


def write_profile(name, prof, path=SSH_JSON):
    """Add or replace one profile in ssh.json; the previous file is kept beside it and its mode is kept."""
    path = Path(path)
    doc = json.loads(path.read_text()) if path.exists() else {"schema": "opencode.ssh.profiles.v1", "profiles": {}}
    backup = None
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
        shutil.copy2(path, backup)
    doc["profiles"][name] = prof
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return {"written": str(path), "backup": str(backup) if backup else None}


def preflight(host):
    code, out, err = host.ssh('uname -m; . /etc/os-release 2>/dev/null; echo "$ID $VERSION_ID"; printf "%s\\n" "$HOME"; '
                              'for p in python3 git rsync docker; do command -v $p >/dev/null && echo "has $p"; done; '
                              'sudo -n true 2>/dev/null && echo "sudo-ok"; df -Pk "$HOME" | tail -1 | awk "{print \\$4}"')
    if code != 0:
        raise Refused("SSH_FAILED", (err or out).strip()[-400:])
    lines = out.splitlines()
    facts = {"arch": lines[0], "os": lines[1], "home": lines[2], "has": [l[4:] for l in lines if l.startswith("has ")],
             "sudo": "sudo-ok" in lines, "free_kib": int(lines[-1]) if lines[-1].isdigit() else 0}
    problems = []
    if facts["arch"] != "x86_64":
        problems.append(f"architecture {facts['arch']}: the snapshot is x86_64")
    if facts["home"] != str(HOME):
        problems.append(f"home {facts['home']}: the installer writes {HOME} paths; give the remote account the home {HOME}")
    for need in ("python3", "git", "rsync"):
        if need not in facts["has"]:
            problems.append(f"{need} is not installed on the remote")
    if facts["free_kib"] < 40 * 1024 * 1024:
        problems.append(f"{facts['free_kib'] // 1024 // 1024} GiB free under the home: the install needs about 40 GiB")
    return facts, problems


def snapshot_head(setup=SETUP):
    status = subprocess.run(["git", "-C", str(setup), "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
    if status:
        raise Refused("SETUP_NOT_COMMITTED", f"{setup} has uncommitted changes: commit the snapshot run first")
    head = subprocess.run(["git", "-C", str(setup), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    snap = json.loads((setup / "manifest/snapshot.json").read_text())
    return head, snap


def needed_packs(setup=SETUP):
    packs = json.loads((setup / "manifest/packs.json").read_text())
    rows = packs.get("packs", packs) if isinstance(packs, dict) else packs
    return [{"name": r.get("asset") or r.get("name"), "size": r.get("size"), "sha256": r.get("sha256")} for r in rows]


def full_install(host, name, remote_packs=None, apt=False, with_profiles=None, with_keys=False, setup=SETUP, log=print,
                 keep_local_model=True):
    facts, problems = preflight(host)
    if problems:
        raise Refused("REMOTE_NOT_READY", "; ".join(problems))
    head, snap = snapshot_head(setup)
    root = f"{host.home()}/{REMOTE_ROOT}"
    host.ssh(f"mkdir -p {shlex.quote(root)}")
    work = Path(tempfile.mkdtemp(prefix="opencode-remote-full-"))
    try:
        bundle = work / "setup.bundle"
        # A remote that already has an older snapshot gets only what is new since it (the whole history is gigabytes).
        theirs = host.ssh("git -C ~/opencode-setup rev-parse HEAD 2>/dev/null")[1].strip()
        basis = []
        if len(theirs) == 40 and subprocess.run(["git", "-C", str(setup), "merge-base", "--is-ancestor", theirs, "HEAD"]).returncode == 0:
            basis = [f"^{theirs}"]
        subprocess.run(["git", "-C", str(setup), "bundle", "create", str(bundle), *basis, "HEAD"], check=True, capture_output=True)
        host.copy([bundle], root)
        log(f"setup {head[:8]} copied")
        code, out, err = host.ssh(
            f"set -e; cd {shlex.quote(host.home())}; "
            f"if [ -d opencode-setup/.git ]; then test -z \"$(git -C opencode-setup status --porcelain)\" || {{ echo DIRTY; exit 3; }}; "
            f"git -C opencode-setup fetch -q {root}/setup.bundle HEAD && git -C opencode-setup checkout -q --detach FETCH_HEAD; "
            f"else git clone -q {root}/setup.bundle opencode-setup && git -C opencode-setup checkout -q --detach {head}; fi; "
            f"git -C opencode-setup rev-parse HEAD", timeout=1800)
        if code != 0 or head not in out:
            raise Refused("REMOTE_SETUP_CHECKOUT", (out + err).strip()[-400:])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    packs = needed_packs(setup)
    if remote_packs:
        listing = host.ssh(f"cd {shlex.quote(remote_packs)} && stat -c '%n %s' " + " ".join(shlex.quote(p["name"]) for p in packs),
                           timeout=300)[1]
        have = {line.rsplit(" ", 1)[0]: int(line.rsplit(" ", 1)[1]) for line in listing.splitlines() if " " in line}
        missing = [p["name"] for p in packs if have.get(p["name"]) != p["size"]]
        if missing:
            raise Refused("REMOTE_PACKS_MISSING", f"{len(missing)} pack(s) not in {remote_packs}: {missing[:5]}")
        pack_dir = remote_packs
    else:
        pack_dir = f"{root}/packs"
        host.ssh(f"mkdir -p {shlex.quote(pack_dir)}")
        listfile = Path(tempfile.mkstemp(prefix="packs-")[1])
        listfile.write_text("\n".join(p["name"] for p in packs) + "\n")
        try:
            argv = ["rsync", "-a", "--partial", "--files-from", str(listfile), "-e", " ".join(["ssh", *host.opts, *(["-p", str(host.port)] if host.port else [])]),
                    str(setup / ".build/packs") + "/", f"{host.target}:{pack_dir}/"]
            r = subprocess.run(argv, capture_output=True, text=True, timeout=6 * 3600)
            if r.returncode != 0:
                raise Refused("PACK_COPY_FAILED", (r.stderr or r.stdout).strip()[-400:])
        finally:
            listfile.unlink(missing_ok=True)
        log(f"{len(packs)} packs copied")
    if apt:
        code, out, err = host.ssh("cd ~/opencode-setup && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "
                                  "$(grep -v -E '^\\s*(#|$)' manifest/apt-packages.txt)", timeout=3600)
        if code != 0:
            raise Refused("APT_FAILED", (err or out).strip()[-400:])
    flags = ["--packs", pack_dir, *(["--with", with_profiles] if with_profiles else []), "--start"]
    if not facts["sudo"]:
        flags.append("--skip-system")
    # the model stays here and reaches the remote through the profile's reverse forwards, so the roles that name the
    # local model keep it (an installer without the option, from an older snapshot, moves them to the cloud model)
    if keep_local_model and "gpu-host" not in (with_profiles or "") and "--keep-local-model" in (setup / "tools/install.py").read_text():
        flags.append("--keep-local-model")
    code, out, err = host.ssh("cd ~/opencode-setup && python3 -I tools/install.py " + " ".join(shlex.quote(f) for f in flags)
                              + f" > {root}/install.log 2>&1; echo INSTALL_EXIT=$?", timeout=6 * 3600)
    exit_line = next((l for l in out.splitlines() if l.startswith("INSTALL_EXIT=")), "INSTALL_EXIT=?")
    tail = host.ssh(f"tail -25 {root}/install.log")[1]
    result = {"ok": exit_line == "INSTALL_EXIT=0", "snapshot": head, "snapshotTag": snap.get("tag"), "install": exit_line,
              "installLogTail": tail[-3000:], "remote": facts, "packs": pack_dir, "installFlags": flags}
    result["images"] = pull_images(host, facts)
    if with_keys:
        result["keys"] = copy_keys(host, setup)
    return result


def pinned_images(config=CONFIG):
    """Images an MCP server starts with `docker run` by digest (the GitHub server): not in the snapshot's docker
    set, so a new host would fetch them on first use; full mode fetches them while installing."""
    import re
    return sorted(set(re.findall(r'"((?:ghcr\.io|docker\.io|quay\.io)/[^"@\s]+@sha256:[0-9a-f]{64})"', Path(config).read_text())))


def pull_images(host, facts):
    if "docker" not in facts.get("has", []):
        return {"skipped": "docker is not installed on the remote"}
    done = {}
    for image in pinned_images():
        code, out, err = host.ssh(f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1 || docker pull -q {shlex.quote(image)}",
                                  timeout=1800)
        done[image] = "present" if code == 0 else (err or out).strip()[-200:]
    return done


def remote_notes(prof):
    """What the remote's installer changed for that host (host-adjustments.json) and whether its GitHub login is there:
    the differences a check reports by name instead of as missing servers."""
    target = shlex.split(prof["target"])
    script = ("cat ~/.local/state/opencode-setup/host-adjustments.json 2>/dev/null || echo '[]'; echo '@@'; "
              "gh auth status --hostname github.com >/dev/null 2>&1 && echo gh-ok || echo gh-none")
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", *target, script], capture_output=True, text=True, timeout=60)
    adjusted_text, _, gh = r.stdout.partition("@@")
    try:
        adjusted = [{"path": x["path"], "why": x["why"]} for x in json.loads(adjusted_text or "[]")]
    except (ValueError, KeyError, TypeError):
        adjusted = []
    return {"adjusted": adjusted, "github_login": gh.strip() == "gh-ok" if r.returncode == 0 else None,
            "ssh_target": " ".join(target)}


def copy_keys(host, setup=SETUP):
    """The secrets a person types in or logs in for (provider keys, auth.json), copied as they are; never the ones the
    installer generates per machine (service passwords). Only on --with-keys: the user's explicit word."""
    comps = json.loads((setup / "manifest/components.json").read_text())
    copied, absent = [], []
    for s in comps.get("secrets", []):
        if s.get("how") not in ("paste", "login"):
            continue
        src = HOME / s["path"]
        if not src.is_file():
            absent.append(s["path"])
            continue
        parent = str(Path(s["path"]).parent)
        host.ssh(f"mkdir -p -m 700 {shlex.quote(host.home() + '/' + parent)}")
        host.copy([src], f"{host.home()}/{parent}")
        host.ssh(f"chmod {oct(src.stat().st_mode & 0o777)[2:]} {shlex.quote(host.home() + '/' + s['path'])}")
        copied.append(s["path"])
    return {"copied": copied, "absent_here": absent}


def check(name, opencode=None, config_dir=None):
    """opencode ssh --profile NAME --check, and what the remote runs against what this machine runs. config_dir: another
    OpenCode config folder holding ssh.json (tests)."""
    opencode = opencode or str(HOME / ".local/bin/opencode")
    env = {**os.environ, **({"OPENCODE_CONFIG_DIR": str(config_dir)} if config_dir else {})}
    r = subprocess.run([opencode, "ssh", "--profile", name, "--check"], capture_output=True, text=True, timeout=180, cwd=str(HOME), env=env)
    try:
        report = json.loads(r.stdout)
    except ValueError:
        raise Refused("CHECK_FAILED", (r.stderr or r.stdout).strip()[-600:])
    prof = json.loads((Path(config_dir) / "ssh.json" if config_dir else SSH_JSON).read_text())["profiles"][name]
    exp = prof.get("expected", {})
    active = {p["id"] for p in report.get("plugins", []) if p.get("active")}
    connected = {m["name"] for m in report.get("mcp", []) if m.get("connected")}
    ident = report.get("identity") or {}
    parity = {
        "executable": ident.get("executableSha256") == exp.get("executableSha256"),
        "release": ident.get("releaseDigest") == exp.get("releaseDigest"),
        "database": ident.get("database") == exp.get("database"),
        "plugins_missing": sorted(set(exp.get("plugins", [])) - active),
        "plugins_extra": sorted(active - set(exp.get("plugins", []))),
        "mcp_missing": sorted(set(exp.get("mcp", [])) - connected),
        "mcp_extra": sorted(connected - set(exp.get("mcp", []))),
    }
    same = (report.get("status") == "PASS" and parity["executable"] and parity["release"] and parity["database"]
            and not parity["plugins_missing"] and not parity["mcp_missing"])
    if not active and not connected and report.get("status") == "PASS":
        # plugins and MCP servers load per directory, when a session first opens it; nothing loaded is not "missing"
        return {"ok": False, "status": "CATALOG_NOT_LOADED", "reasons": ["open a session on the remote first (pack.py connect "
                f"{name}), then check again: the remote has not loaded this directory's plugins yet"], "parity": parity,
                "checks": report.get("checks"), "exit": r.returncode}
    notes = remote_notes(prof) if prof.get("target") else {}
    waiting = []
    if "github" in parity["mcp_missing"] and notes.get("github_login") is False:
        # gh keeps the login in that machine's keyring; nothing here can or should carry it over
        waiting.append({"mcp": "github", "do": f"ssh -t {notes['ssh_target']} gh auth login --hostname github.com",
                        "why": "the GitHub server starts with `gh auth token`, and the remote has no GitHub login"})
    return {"ok": same, "status": report.get("status"), "reasons": report.get("reasons"), "parity": parity,
            "waiting_on_you": waiting, "remote_adjusted": notes.get("adjusted", []),
            "checks": report.get("checks"), "exit": r.returncode}
