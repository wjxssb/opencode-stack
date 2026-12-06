#!/usr/bin/env python3
"""opencode-remote-pack: put OpenCode's host-side capabilities on a machine you reach over SSH, so a session whose
workspace is that host (`opencode ssh <name>`) has them there, not only its shell and files.

Why (2026-11-14, the user: 「我要做一个远程ssh的sever，这样远程连接直接在对面下这个sever就能动用全部能力了」): since Core 5.20
the controller installs its runtime binary on a host by itself, and the host loads class-B capabilities (core
remote/classification.ts: the Kernel driver, SuperTask, document and visual plugins, code-intelligence) from hosts.json's
runtimeConfig, but nothing ever put those packages on a new host, so they were "unavailable, with the reason" there.
A pack is that missing piece: the class-B plugins of this workstation's live config with everything their options name
under ~/.local/{share,opt,bin} (secrets and runtime state never: the host has its own), sealed by sha256.

  pack.py build      [--config FILE] [--out DIR]                 a pack from the live config (nothing is changed)
  pack.py install    --target T [--pack TAR] [ssh options]      copy, verify on the host, switch at once, run the doctor
  pack.py doctor     --target T [ssh options]                   what the host can run now, and why not the rest
  pack.py rollback   --target T [ssh options]                   the host goes back to its previous pack
  pack.py hosts-entry NAME --target T [--dir D] [--apply]       the hosts.json entry (runtimeConfig of the ready
                                                                   capabilities); --apply writes it (backup kept), then
                                                                   `opencode ssh sync NAME` applies it to the host
Full mode (full.py): the remote runs this machine's whole stack and the TUI attaches to it (`opencode ssh NAME`):
  pack.py full-install NAME --target T [--remote-packs DIR] [--apt] [--with PROFILES] [--with-keys]
  pack.py profile NAME --target T [--no-model-relay] [--apply]  the ssh.json profile pinned to this machine's identity
  pack.py check NAME                                             parity of the remote with this machine
  pack.py connect NAME                                           open the TUI on the remote (opencode ssh --profile NAME)
ssh options: [--port N] [--identity KEY] [--root DIR on the host, default ~/.local/share/opencode-remote-pack]
             [--accept-new-host-key]  (otherwise the host key must already be known: StrictHostKeyChecking=yes)

The pack can also be carried by hand: copy pack-<id>.tar.gz and host.py to the host and run
`python3 host.py install --root ~/.local/share/opencode-remote-pack --tarball pack-<id>.tar.gz`, then `host.py doctor`.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))   # full.py beside it, also when started through ~/.local/bin/opencode-remote-pack
HOME = Path(os.path.expanduser("~"))
CONFIG = HOME / ".config/opencode/opencode.jsonc"
HOSTS = HOME / ".config/opencode/hosts.json"
DEFAULT_ROOT = ".local/share/opencode-remote-pack"   # relative to the host's home

# core remote/classification.ts pluginRules, class B: they execute on the bound host (keep the two in step)
CLASS_B_PLUGINS = {
    "/opencode-plugins/kernel/": ("kernel", "the Kernel driver: jobs, waits and messages between sessions"),
    "/opencode-supertask/": ("supertask", "SuperTask: background jobs and their waits"),
    "/opencode-document/": ("document", "documents: read, search, cite, compare PDF/Office files on the host"),
    "/opencode-visual/": ("visual", "visual perception of pages, media, PDF and PPTX on the host"),
}
CLASS_B_MCP = {"code-intelligence"}
# What to tell the user when a capability is not ready on a host.
FIX = {
    "kernel": "start the Kernel daemon (cwkd) on the host; its socket must answer where the plugin's option says",
    "supertask": "start the Kernel daemon (cwkd) with SuperTask on the host and give it its own bearer file",
    "visual": "install python3 on the host (the visual runtime launcher is a Python script)",
    "document": "install what the doctor names (python3; poppler-utils for PDF pages)",
}
SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|bearer(?!File))", re.I)


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def load_jsonc(path):
    """opencode.jsonc as data: comments and trailing commas removed outside strings."""
    src = Path(path).read_text()
    out, i, in_str, esc = [], 0, False, False
    while i < len(src):
        c = src[i]
        if in_str:
            out.append(c)
            esc = (not esc) and c == "\\"
            if c == '"' and not esc:
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = len(src) if j < 0 else j
            continue
        if src.startswith("/*", i):
            i = src.find("*/", i) + 2
            continue
        out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def under(path, base):
    try:
        Path(path).relative_to(base)
        return True
    except ValueError:
        return False


def release_root(path, home=HOME):
    """What to carry for a path a capability names: its release directory (…/releases/<id>, or
    opencode-plugins/<name>/<id>), else the file itself (a program such as node, resolved through its link)."""
    p = Path(os.path.realpath(path))
    parts = p.parts
    for i, part in enumerate(parts):
        if part == "releases" and i + 1 < len(parts):
            return Path(*parts[: i + 2])
        if part == "opencode-plugins" and i + 2 < len(parts):
            return Path(*parts[: i + 3])
    return p


def walk_strings(value, fn):
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [walk_strings(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: walk_strings(v, fn) for k, v in value.items()}
    return value


def check_no_secrets(name, value, trail=""):
    if isinstance(value, dict):
        for k, v in value.items():
            if SECRET_KEY.search(k) and isinstance(v, str) and not v.startswith("/"):
                raise Refused("SECRET_IN_OPTIONS", f"{name}: option {trail}{k} holds a credential; a pack never carries one")
            check_no_secrets(name, v, f"{trail}{k}.")
    elif isinstance(value, list):
        for v in value:
            check_no_secrets(name, v, trail)


def plan(cfg, home=HOME):
    """The class-B capabilities of a config, each with what to carry, its host config template and what it needs."""
    items = []
    for entry in cfg.get("plugins", []):
        pkg = entry["package"] if isinstance(entry, dict) else entry
        match = next((v for frag, v in CLASS_B_PLUGINS.items() if frag in pkg), None)
        if not match:
            continue
        name, what = match
        options = entry.get("options", {}) if isinstance(entry, dict) else {}
        check_no_secrets(name, options)
        carry, needs, programs = {release_root(pkg, home)}, [], set()

        def rewrite(s, carry=carry, needs=needs, programs=programs):
            if not s.startswith("/"):
                return s
            p = Path(s)
            if under(p, home / ".local/state") or under(p, home / ".config"):
                host = "${HOME}/" + str(p.relative_to(home))
                low = s.lower()
                if s.endswith(".sock"):
                    needs.append({"kind": "socket", "path": host, "what": f"the service {p.name} of {name}"})
                elif any(w in low for w in ("secret", ".bearer", "token", ".key")):
                    needs.append({"kind": "secret", "path": host, "what": f"{name}'s credential {p.name}"})
                return host
            if under(p, home):
                if not p.exists() and not p.is_symlink():
                    return "${HOME}/" + str(p.relative_to(home))
                root = release_root(p, home)
                carry.add(root)
                real = Path(os.path.realpath(p))
                return "${PACK}/home/" + str(real.relative_to(home))
            if os.access(s, os.X_OK) and Path(s).is_file():
                needs.append({"kind": "executable", "path": s, "what": f"{Path(s).name} (used by {name})"})
            return s

        config = {"package": rewrite(pkg), **({"options": walk_strings(options, rewrite)} if options else {})}
        needs.insert(0, {"kind": "file", "path": config["package"] + "/package.json", "what": f"{name}'s package"})
        items.append({"kind": "plugin", "name": name, "what": what, "config": config, "carry": sorted(str(c) for c in carry),
                      "needs": needs, "programs": sorted(programs), "fix": FIX.get(name)})
    for name, server in (cfg.get("mcp", {}).get("servers", cfg.get("mcp", {})) or {}).items():
        if name in CLASS_B_MCP and isinstance(server, dict) and not server.get("disabled"):
            items.append({"kind": "mcp", "name": name, "what": "code intelligence", "config": server, "carry": [], "needs": [],
                          "programs": [], "fix": "code-intelligence runs as a service of its own on the host"})
    return items


def build(config=CONFIG, out=None, home=HOME):
    cfg = load_jsonc(config)
    items = plan(cfg, home)
    if not items:
        raise Refused("NOTHING_TO_PACK", "the config has no class-B capability")
    out = Path(out or tempfile.mkdtemp(prefix="opencode-remote-pack-"))
    out.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=out))
    try:
        for root in sorted({c for item in items for c in item["carry"]}):
            src = Path(root)
            dst = stage / "home" / src.relative_to(home)
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        shutil.copy2(HERE / "host.py", stage / "host.py")
        files = {str(p.relative_to(stage)): sha(p) for p in sorted(stage.rglob("*")) if p.is_file()}
        pack_id = "pack-" + hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:12]
        manifest = {"schema": "opencode.remote-pack/v1", "id": pack_id, "built": time.time(), "controllerHome": str(home),
                    "config": str(config), "items": [{k: v for k, v in i.items() if k != "carry"} for i in items],
                    "carried": sorted({c.replace(str(home), "~") for i in items for c in i["carry"]}), "files": files}
        final = out / pack_id
        if final.exists():
            shutil.rmtree(final)
        os.replace(stage, final)
        (final / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
        tarball = out / f"{pack_id}.tar.gz"
        with tarfile.open(tarball, "w:gz") as tf:
            tf.add(final, arcname=pack_id)
        return {"ok": True, "pack": pack_id, "tarball": str(tarball), "dir": str(final),
                "items": [{"name": i["name"], "kind": i["kind"]} for i in items], "files": len(files),
                "bytes": tarball.stat().st_size}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


class Host:
    """One SSH target, used through the system's ssh and scp (BatchMode; the host key must be known unless asked)."""

    def __init__(self, target, port=None, identity=None, root=None, accept_new=False, extra=(), config=None):
        self.target, self.root_arg = target, root
        self.opts = [*(["-F", config] if config else []), "-o", "BatchMode=yes", "-o",
                     f"StrictHostKeyChecking={'accept-new' if accept_new else 'yes'}",
                     "-o", "ConnectTimeout=15", "-o", "ForwardX11=no", "-o", "ForwardAgent=no"]
        for option in extra:
            self.opts += ["-o", option]
        if identity:
            self.opts += ["-i", identity]
        self.port = port
        self._home = None

    def ssh(self, command, timeout=600):
        argv = ["ssh", *self.opts, *(["-p", str(self.port)] if self.port else []), self.target, command]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def home(self):
        if self._home is None:
            code, out, err = self.ssh('printf %s "$HOME"; echo; command -v python3 >/dev/null && echo has-python3')
            if code != 0:
                raise Refused("SSH_FAILED", (err or out).strip()[-400:])
            lines = out.splitlines()
            if "has-python3" not in lines:
                raise Refused("HOST_NEEDS_PYTHON3", "python3 is not installed on the host; the pack's host side needs it")
            self._home = lines[0]
        return self._home

    @property
    def root(self):
        root = self.root_arg or DEFAULT_ROOT
        return root if root.startswith("/") else f"{self.home()}/{root}"

    def copy(self, files, dest):
        argv = ["scp", "-q", *self.opts, *(["-P", str(self.port)] if self.port else []), *map(str, files), f"{self.target}:{dest}/"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise Refused("COPY_FAILED", (r.stderr or r.stdout).strip()[-400:])

    def host_py(self, *args, use_incoming=False):
        script = f"{self.root}/incoming/host.py" if use_incoming else f"{self.root}/packs/current/host.py"
        code, out, err = self.ssh(" ".join(shlex.quote(a) for a in ["python3", "-I", "-B", script, *args]))
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Refused("HOST_SIDE_FAILED", (err or out).strip()[-400:] or f"exit {code}")


def install(host, tarball):
    tarball = Path(tarball)
    code, out, err = host.ssh(f"mkdir -p {shlex.quote(host.root)}/incoming")
    if code != 0:
        raise Refused("SSH_FAILED", (err or out).strip()[-400:])
    host.copy([tarball, HERE / "host.py"], f"{host.root}/incoming")
    result = host.host_py("install", "--root", host.root, "--tarball", f"{host.root}/incoming/{tarball.name}", use_incoming=True)
    if not result.get("ok"):
        return result
    host.ssh(f"rm -f {shlex.quote(host.root)}/incoming/{shlex.quote(tarball.name)}")
    return {**result, "doctor": host.host_py("doctor", "--root", host.root)}


def hosts_entry(name, host, directory=None, apply=False, hosts_file=HOSTS):
    doc = host.host_py("doctor", "--root", host.root)
    if not doc.get("ok"):
        return doc
    entry_update = {"target": host.target, "runtimeConfig": doc["runtimeConfig"]}
    if directory:
        entry_update["directory"] = directory
    result = {"ok": True, "host": name, "entry": entry_update, "ready": doc["ready"], "unavailable": doc["unavailable"]}
    if not apply:
        return {**result, "next": f"pack.py hosts-entry {name} --target {host.target} --apply, then: opencode ssh sync {name}"}
    hosts_file = Path(hosts_file)
    data = json.loads(hosts_file.read_text()) if hosts_file.exists() else {"schema": "opencode.remote.hosts.v1", "hosts": {}}
    backup = hosts_file.with_name(f"{hosts_file.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
    if hosts_file.exists():
        shutil.copy2(hosts_file, backup)
    previous = data["hosts"].get(name, {})
    data["hosts"][name] = {**previous, **entry_update}
    mode = hosts_file.stat().st_mode & 0o777 if hosts_file.exists() else 0o600
    tmp = hosts_file.with_name(f".{hosts_file.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, hosts_file)
    return {**result, "written": str(hosts_file), "backup": str(backup) if backup.exists() else None,
            "next": f"opencode ssh sync {name}   (applies it on the host; opencode ssh rollback {name} undoes it)"}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("--config", default=str(CONFIG)); b.add_argument("--out")
    for name in ("install", "doctor", "rollback", "hosts-entry", "full-install", "profile"):
        s = sub.add_parser(name)
        if name in ("full-install", "profile"):
            s.add_argument("name")
        if name == "full-install":
            s.add_argument("--remote-packs", help="the packs are already readable on the remote here (no copy)")
            s.add_argument("--apt", action="store_true", help="install manifest/apt-packages.txt with sudo first")
            s.add_argument("--with", dest="with_profiles", help="installer hardware profiles, e.g. gpu-host")
            s.add_argument("--with-keys", action="store_true", help="also copy provider keys and logins (the user's explicit word)")
            s.add_argument("--setup", help="the opencode-setup checkout to install from (default ~/opencode-setup)")
            s.add_argument("--no-model-relay", action="store_true",
                           help="the remote reaches no model of this machine: let its installer move local-model roles to the cloud model")
        if name == "profile":
            s.add_argument("--no-model-relay", action="store_true")
            s.add_argument("--apply", action="store_true")
        if name == "hosts-entry":
            s.add_argument("name"); s.add_argument("--dir"); s.add_argument("--apply", action="store_true")
            s.add_argument("--hosts-file", default=str(HOSTS))
        if name == "install":
            s.add_argument("--pack", help="a pack tarball (default: build one now from the live config)")
            s.add_argument("--config", default=str(CONFIG))
        s.add_argument("--target", required=True); s.add_argument("--port", type=int); s.add_argument("--identity")
        s.add_argument("--root"); s.add_argument("--accept-new-host-key", action="store_true")
        s.add_argument("--ssh-option", action="append", default=[], help="another ssh -o option, e.g. UserKnownHostsFile=FILE")
        s.add_argument("--ssh-config", help="an ssh config file (-F) holding the host, port, key and known hosts")
    for name in ("check", "connect"):
        s = sub.add_parser(name)
        s.add_argument("name")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            out = build(a.config, a.out)
        elif a.cmd == "check":
            import full
            out = full.check(a.name)
        elif a.cmd == "connect":
            os.execv(str(HOME / ".local/bin/opencode"), ["opencode", "ssh", "--profile", a.name])
        else:
            host = Host(a.target, a.port, a.identity, a.root, a.accept_new_host_key,
                        [*a.ssh_option], config=a.ssh_config)
            if a.cmd == "full-install":
                import full
                out = full.full_install(host, a.name, a.remote_packs, a.apt, a.with_profiles, a.with_keys,
                                        setup=Path(a.setup).resolve() if a.setup else full.SETUP,
                                        log=lambda m: print(m, file=sys.stderr), keep_local_model=not a.no_model_relay)
            elif a.cmd == "profile":
                import full
                target = " ".join([*(["-F", a.ssh_config] if a.ssh_config else []), *(["-p", str(a.port)] if a.port else []),
                                   *(["-i", a.identity] if a.identity else []), a.target])
                prof = full.profile(a.name, target, model_relay=not a.no_model_relay)
                out = {"ok": True, "profile": prof, **(full.write_profile(a.name, prof) if a.apply else
                                                       {"next": f"pack.py profile {a.name} ... --apply"})}
            elif a.cmd == "install":
                out = install(host, a.pack or build(a.config)["tarball"])
            elif a.cmd == "doctor":
                out = host.host_py("doctor", "--root", host.root)
            elif a.cmd == "rollback":
                out = host.host_py("rollback", "--root", host.root)
            else:
                out = hosts_entry(a.name, host, a.dir, a.apply, a.hosts_file)
    except Refused as error:
        print(json.dumps({"ok": False, "code": error.code, "message": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
