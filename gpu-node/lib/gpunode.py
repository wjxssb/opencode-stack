#!/usr/bin/env python3
"""Installer core for the OpenCode GPU node (speech recognition, retrieval, figures, log caps).

Called by ../install.sh after the system packages are in place. Standard library only (Python 3.11+).

Everything is per user: files under the install prefix, ~/.config, ~/.local/state and ~/.config/systemd/user. Nothing
needs root except `loginctl enable-linger` (tried, and explained when it is refused). Re-running is safe: unchanged files
are left alone, a changed file is moved to <name>.bak-<timestamp> before the new one is written, tokens are only ever
created, never replaced.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # the gpu-node/ directory of the repository
COMPONENTS = ("logcap", "asr", "rag", "figures")       # install order
SERVICES = {"asr": "opencode-asr.service", "rag": "opencode-rag.service", "figures": "opencode-figures-comfy.service"}
ASR_RELEASE = "asr-node-580533999022"
RAG_RELEASE = "rag-node-272eb969727d"
FIGURES_RELEASE = "0.1.10-a8113c1f4008"
LOGCAP_RELEASE = "logcap-c2b47b7f76f8"
LLAMA_TAG, LLAMA_COMMIT = "b11988", "abb76ab380c7f3f731e365a859fb4cc64e939bb8"
COMFY_COMMIT = "2c75dc1b379a59e0880619d029607af5169a62ef"
PIP_VERSION = "26.3"
TORCH_INDEX = "https://download.pytorch.org/whl/cu126"
PYPI_INDEX = "https://pypi.org/simple"
FIGGEN_LINE = "COMFY = Path('/srv/homelab-bulk/comfyui')"
# VRAM the services hold or may take on the card (MiB), measured on a 16 GiB V100
VRAM_MIB = {"asr": 5120, "rag": 7000, "figures": 1536}
STAMP = ".opencode-gpu-verified.json"


class Fail(Exception):
    pass


class Installer:
    def __init__(self, args):
        self.a = args
        self.home = Path.home()
        self.prefix = Path(os.path.expanduser(args.prefix)).absolute()
        self.config = self.home / ".config"
        self.state = self.home / ".local" / "state"
        self.unit_dir = self.config / "systemd" / "user"
        self.runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        self.stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.models = json.loads((ROOT / "models.json").read_text())
        self.sources = json.loads((ROOT / "src" / "SOURCES.json").read_text())
        self.changed: set[str] = set()      # components whose files changed in this run (restart them)
        self.counts = {"written": 0, "unchanged": 0, "backups": 0}
        self.warnings: list[str] = []
        self.gpu = None

    # ---------------------------------------------------------------- output and primitives
    def say(self, msg):
        print(msg, flush=True)

    def step(self, msg):
        self.say(f"==> {msg}")

    def warn(self, msg):
        self.warnings.append(msg)
        self.say(f"WARNING: {msg}")

    def run(self, cmd, *, cwd=None, env=None, check=True, capture=False, quiet=False):
        shown = " ".join(str(c) for c in cmd)
        if self.a.dry_run:
            self.say(f"[dry-run] run: {shown}" + (f"   (in {cwd})" if cwd else ""))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if not quiet:
            self.say(f"    $ {shown}")
        full_env = None if env is None else {**os.environ, **env}
        return subprocess.run([str(c) for c in cmd], cwd=cwd, env=full_env, check=check, text=True,
                              capture_output=capture)

    def mkdir(self, path: Path, mode=0o755):
        if path.is_dir():
            return
        if self.a.dry_run:
            self.say(f"[dry-run] mkdir -m {mode:o} {path}")
            return
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)

    def backup(self, path: Path):
        target = path.with_name(f"{path.name}.bak-{self.stamp}")
        if self.a.dry_run:
            self.say(f"[dry-run] keep the old version: mv {path} {target}")
        else:
            os.rename(path, target)
            self.say(f"    kept the old version as {target}")
        self.counts["backups"] += 1

    def write(self, path: Path, content, mode=0o644, component=None) -> bool:
        """Write a file only when it differs; an existing different file is kept as a timestamped backup."""
        data = content.encode() if isinstance(content, str) else content
        if path.is_symlink() or path.exists():
            if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
                if stat.S_IMODE(path.stat().st_mode) != mode and not self.a.dry_run:
                    os.chmod(path, mode)
                self.counts["unchanged"] += 1
                return False
            self.backup(path)
        if self.a.dry_run:
            self.say(f"[dry-run] write {path} (mode {mode:o}, {len(data)} bytes)")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
            self.say(f"    wrote {path}")
        self.counts["written"] += 1
        if component:
            self.changed.add(component)
        return True

    def symlink(self, link: Path, target: Path):
        if link.is_symlink() and os.readlink(link) == str(target):
            return
        if link.is_symlink() or link.exists():
            self.backup(link)
        if self.a.dry_run:
            self.say(f"[dry-run] ln -s {target} {link}")
        else:
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, link)

    # ---------------------------------------------------------------- hashing with a cache
    def sha256(self, path: Path) -> str:
        cache_file = self.prefix / ".state" / "hashes.json"
        try:
            cache = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            cache = {}
        st = path.stat()
        key = str(path)
        hit = cache.get(key)
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            return hit[2]
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(8 << 20), b""):
                digest.update(chunk)
        value = digest.hexdigest()
        if not self.a.dry_run and cache_file.parent.is_dir():
            cache[key] = [st.st_size, st.st_mtime_ns, value]
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache))
            os.replace(tmp, cache_file)
        return value

    # ---------------------------------------------------------------- preflight
    def detect_gpu(self, selected):
        if self.a.gpu_uuid and self.a.skip_gpu_check:
            self.gpu = {"uuid": self.a.gpu_uuid, "name": "(not checked)", "memory_mib": 0, "compute_cap": "0.0", "driver": "?"}
            self.warn("GPU checks skipped (--skip-gpu-check); the services will only work on a card with that UUID")
            return
        smi = shutil.which("nvidia-smi")
        if not smi:
            if self.a.dry_run or self.a.check:
                self.warn("nvidia-smi not found: no NVIDIA driver. The plan below uses a placeholder GPU UUID.")
                self.gpu = {"uuid": "GPU-<detected-at-install>", "name": "?", "memory_mib": 0, "compute_cap": "0.0", "driver": "?"}
                return
            raise Fail("nvidia-smi not found. Install the NVIDIA driver first (see docs/GPU-NODE.md, 硬件与驱动).")
        out = subprocess.run([smi, "--query-gpu=index,uuid,name,memory.total,compute_cap,driver_version",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            raise Fail(f"nvidia-smi failed: {out.stderr.strip()[:300]}")
        cards = []
        for line in out.stdout.strip().splitlines():
            index, uuid, name, mem, cap, driver = [c.strip() for c in line.split(",")]
            cards.append({"index": int(index), "uuid": uuid, "name": name, "memory_mib": int(float(mem)),
                          "compute_cap": cap, "driver": driver})
        if self.a.gpu_uuid:
            match = [c for c in cards if c["uuid"] == self.a.gpu_uuid]
            if not match:
                raise Fail(f"no GPU with UUID {self.a.gpu_uuid}; nvidia-smi -L lists: " + ", ".join(c["uuid"] for c in cards))
            card = match[0]
        elif len(cards) == 1:
            card = cards[0]
        else:
            listing = "\n".join(f"  {c['index']}: {c['uuid']}  {c['name']}  {c['memory_mib']} MiB" for c in cards)
            raise Fail("several GPUs found; choose one with --gpu-uuid:\n" + listing)
        self.gpu = card
        self.say(f"    GPU: {card['name']}, {card['memory_mib']} MiB, compute capability {card['compute_cap']}, driver {card['driver']}")
        major = int(card["driver"].split(".")[0]) if card["driver"][0].isdigit() else 0
        if major and major < 525:
            raise Fail(f"driver {card['driver']} is too old for the CUDA 12.6 wheels (need 525 or newer; 560+ recommended)")
        if major and major < 560:
            self.warn(f"driver {card['driver']} runs CUDA 12.6 wheels only through minor-version compatibility; 560+ is recommended")
        cc = float(card["compute_cap"] or 0)
        if cc and cc < 7.0:
            raise Fail(f"compute capability {card['compute_cap']} is below 7.0; the pinned torch/llama.cpp builds need Volta or newer")
        if cc >= 10.0:
            self.warn(f"compute capability {card['compute_cap']} (Blackwell or newer) is not covered by the pinned cu126 torch wheels; "
                      "see docs/GPU-NODE.md (其他显卡) before going on")
        need = sum(VRAM_MIB[c] for c in selected if c in VRAM_MIB)
        if card["memory_mib"] and card["memory_mib"] < need + 1024:
            self.warn(f"{card['memory_mib']} MiB of VRAM is tight for {', '.join(c for c in selected if c in VRAM_MIB)} "
                      f"(about {need} MiB plus headroom); 16 GiB is what this layout was measured on")

    def check_tools(self, selected):
        missing = [t for t in ("git", "curl", "python3") if not shutil.which(t)]
        if not self.a.no_build and "rag" in selected:
            missing += [t for t in ("cmake", "c++", "make") if not shutil.which(t)]
            if not (shutil.which("nvcc") or Path("/usr/local/cuda/bin/nvcc").exists()):
                msg = ("nvcc (CUDA toolkit 12.x) is needed to build llama-server for document parsing; install it (see docs/GPU-NODE.md) "
                       "or re-run with --no-build and build later")
                if self.a.dry_run:
                    self.warn(msg)
                else:
                    raise Fail(msg)
        if missing:
            msg = "missing tools: " + ", ".join(sorted(set(missing))) + " (install.sh installs them unless --no-apt)"
            if self.a.dry_run:
                self.warn(msg)
            else:
                raise Fail(msg)
        if sys.version_info < (3, 11):
            raise Fail("Python 3.11 or newer is needed")
        if sys.version_info[:2] != (3, 13):
            self.warn(f"the locks were produced with Python 3.13.5 (Debian 13); this is {sys.version.split()[0]}. "
                      "pip may not find every pinned wheel; see docs/GPU-NODE.md (Ubuntu 24.04)")

    def check_disk(self, selected):
        need = 0
        if not self.a.no_models:
            need += sum(m["total_bytes"] for m in self.models["models"] if self.component_of(m) in selected)
        if not self.a.no_venv:
            need += sum({"asr": 8, "rag": 8, "figures": 8}.get(c, 0) for c in selected) << 30
        probe = self.prefix
        while not probe.exists():
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        self.say(f"    disk: about {need / 2**30:.1f} GiB needed at most, {free / 2**30:.1f} GiB free under {probe}")
        if need > free:
            self.warn("not enough free space for a full install under this prefix (already present files are not counted)")

    @staticmethod
    def component_of(model):
        return model["service"]

    # ---------------------------------------------------------------- shared pieces
    def placeholders(self):
        uuid = self.gpu["uuid"] if self.gpu else "GPU-<detected-at-install>"
        return {"@PREFIX@": str(self.prefix), "@HOME@": str(self.home), "@STATE_DIR@": str(self.state),
                "@CONFIG_DIR@": str(self.config), "@RUNTIME_DIR@": self.runtime, "@GPU_UUID@": uuid,
                "@ASR_RELEASE@": ASR_RELEASE, "@RAG_RELEASE@": RAG_RELEASE, "@LLAMA_TAG@": LLAMA_TAG}

    def render(self, text, unit=False):
        values = self.placeholders()
        if unit:
            # units reach the prefix through %h when it lies under the home directory
            home = str(self.home).rstrip("/") + "/"
            p = str(self.prefix)
            values["@PREFIX@"] = "%h/" + p[len(home):] if p.startswith(home) else p
        for key, value in values.items():
            text = text.replace(key, value)
        left = re.findall(r"@[A-Z_]+@", text)
        if left:
            raise Fail(f"unfilled placeholders {sorted(set(left))}")
        return text

    def install_release(self, name: str, src: Path, dest: Path, component: str, transform=None):
        """Copy a source tree into an immutable release directory; verify it against SOURCES.json."""
        expected = (self.sources["components"].get(src.name) or {}).get("files", {})
        if dest.exists():
            bad = self.compare_tree(src, dest, transform)
            if not bad:
                self.counts["unchanged"] += 1
                return
            self.say(f"    {dest} differs from the packaged source ({len(bad)} files), replacing it")
            if not self.a.dry_run:
                self.make_writable(dest)
            self.backup(dest)
        if self.a.dry_run:
            self.say(f"[dry-run] copy {src} -> {dest} (read-only release, {len(expected) or 'n'} files)")
            self.changed.add(component)
            return
        tmp = dest.with_name(f".{dest.name}.tmp")
        if tmp.exists():
            self.make_writable(tmp)
            shutil.rmtree(tmp)
        shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "SOURCES.json"))
        if transform:
            transform(tmp)
        for root, dirs, files in os.walk(tmp):
            for f in files:
                p = os.path.join(root, f)
                os.chmod(p, 0o555 if os.stat(p).st_mode & 0o111 else 0o444)
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o555)
        os.chmod(tmp, 0o555)
        os.rename(tmp, dest)
        self.say(f"    installed {dest}")
        self.counts["written"] += 1
        self.changed.add(component)

    @staticmethod
    def make_writable(path: Path):
        for root, dirs, files in os.walk(path):
            os.chmod(root, 0o755)
            for f in files:
                os.chmod(os.path.join(root, f), 0o644)

    def compare_tree(self, src: Path, dest: Path, transform=None):
        """Files that differ between the packaged source (after transform) and an installed release."""
        with tempfile.TemporaryDirectory() as tmp:
            ref = Path(tmp) / "ref"
            shutil.copytree(src, ref, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "SOURCES.json"))
            if transform:
                transform(ref)
            want = {p.relative_to(ref).as_posix(): p.read_bytes() for p in ref.rglob("*") if p.is_file()}
        have = {p.relative_to(dest).as_posix(): p for p in dest.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
        bad = [k for k in want if k not in have or have[k].read_bytes() != want[k]]
        bad += [k for k in have if k not in want]
        return bad

    def venv(self, name: str, venv: Path, req_dir: Path, component: str, extra=None):
        if self.a.no_venv:
            self.say(f"    skipping the {name} virtualenv (--no-venv)")
            return
        lock = req_dir / "requirements.lock"
        constraints = req_dir / "constraints.txt"
        marker = venv / ".opencode-gpu-lock.sha256"
        want = hashlib.sha256(lock.read_bytes() + constraints.read_bytes() + json.dumps(extra or []).encode()).hexdigest()
        if marker.exists() and marker.read_text().strip() == want and (venv / "bin" / "python").exists():
            self.say(f"    {name} virtualenv already matches its lock")
            self.counts["unchanged"] += 1
            return
        py = venv / "bin" / "python"
        if not py.exists():
            self.run([sys.executable, "-m", "venv", venv])
        self.run([py, "-m", "pip", "install", "--disable-pip-version-check", f"pip=={PIP_VERSION}"])
        self.run([py, "-m", "pip", "install", "--disable-pip-version-check", "--index-url", PYPI_INDEX,
                  "--extra-index-url", TORCH_INDEX, "-r", lock, "-c", constraints])
        for item in extra or []:
            self.run([py, "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", item])
        if not self.a.dry_run:
            self.verify_freeze(py, lock, name)
            marker.write_text(want + "\n")
        self.changed.add(component)

    def verify_freeze(self, py: Path, lock: Path, name: str):
        frozen = subprocess.run([str(py), "-m", "pip", "freeze", "--exclude-editable"], capture_output=True, text=True).stdout
        norm = lambda text: {re.sub(r"[-_.]+", "-", l.split("==")[0].lower()): l.split("==")[1]
                             for l in text.splitlines() if "==" in l and not l.startswith("#")}
        want, have = norm(lock.read_text()), norm(frozen)
        diff = sorted(k for k in set(want) | set(have) if want.get(k) != have.get(k) and k not in ("pip", "gguf"))
        if diff:
            self.warn(f"{name} virtualenv differs from its lock in: " + ", ".join(f"{k} {want.get(k)}->{have.get(k)}" for k in diff[:12]))
        else:
            self.say(f"    {name} virtualenv matches requirements.lock exactly")

    # ---------------------------------------------------------------- models
    def hf_token_header(self):
        token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
        path = Path(os.environ.get("HF_HOME", self.home / ".cache" / "huggingface")) / "token"
        if not token and path.exists():
            token = path.read_text().strip()
        if not token:
            return None
        fd, name = tempfile.mkstemp(prefix="hfauth.")
        with os.fdopen(fd, "w") as handle:
            handle.write(f"Authorization: Bearer {token}\n")
        os.chmod(name, 0o600)
        return name

    def fetch_model(self, model):
        dest = self.prefix / model["dest"]
        if model["source"]["type"] == "derived":
            return
        self.mkdir(dest)
        stamp_path = dest / STAMP
        try:
            verified = json.loads(stamp_path.read_text())
        except (OSError, ValueError):
            verified = {}
        header = None
        if model.get("gated") and not self.a.dry_run:
            header = self.hf_token_header()
            if not header:
                raise Fail(f"{model['id']} is gated on Hugging Face ({model['source']['repo']}). Accept its license on the model page, "
                           "then export HF_TOKEN=<read token> (or `hf auth login`) and run install.sh again. "
                           "Use --only asr,rag,logcap to install without figures.")
        try:
            for f in model["files"]:
                target = dest / f["path"]
                if target.exists() and target.stat().st_size == f["size"]:
                    rec = verified.get(f["path"])
                    st = target.stat()
                    if rec == [f["size"], st.st_mtime_ns, f["sha256"]]:
                        continue
                    if self.a.dry_run:
                        self.say(f"[dry-run] verify {target}")
                        continue
                    if self.sha256(target) == f["sha256"]:
                        verified[f["path"]] = [f["size"], st.st_mtime_ns, f["sha256"]]
                        continue
                    self.say(f"    {target} has the right size but the wrong sha256; downloading it again")
                    self.backup(target)
                self.download(f, target, header)
                if not self.a.dry_run:
                    st = target.stat()
                    verified[f["path"]] = [f["size"], st.st_mtime_ns, f["sha256"]]
                    stamp_path.write_text(json.dumps(verified, indent=1))
            if not self.a.dry_run:
                stamp_path.write_text(json.dumps(verified, indent=1))
        finally:
            if header:
                os.unlink(header)

    def download(self, f, target: Path, header):
        part = target.with_name(target.name + ".part")
        if self.a.dry_run:
            self.say(f"[dry-run] download {f['url']} -> {target} ({f['size'] / 2**20:.1f} MiB, sha256 {f['sha256'][:12]}…)")
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if part.exists() and part.stat().st_size > f["size"]:
            part.unlink()
        if not (part.exists() and part.stat().st_size == f["size"]):
            cmd = ["curl", "-fL", "--retry", "8", "--retry-delay", "5", "--retry-all-errors", "--connect-timeout", "30",
                   "-C", "-", "-o", str(part)]
            cmd += ["--progress-bar"] if sys.stdout.isatty() else ["-sS"]
            if header:
                cmd += ["-H", f"@{header}"]
            self.say(f"    downloading {target.name} ({f['size'] / 2**20:.1f} MiB)")
            done = subprocess.run(cmd + [f["url"]])
            if done.returncode != 0:
                raise Fail(f"download failed ({done.returncode}): {f['url']} - run install.sh again to resume")
        digest = self.sha256(part)
        if digest != f["sha256"]:
            part.unlink()
            raise Fail(f"sha256 mismatch for {target.name}: got {digest}, expected {f['sha256']} (the partial file was removed)")
        os.replace(part, target)
        self.counts["written"] += 1

    def model(self, mid):
        return next(m for m in self.models["models"] if m["id"] == mid)

    # ---------------------------------------------------------------- components
    def do_tokens(self):
        for path in (self.state / "opencode-asr" / "client.token", self.state / "opencode-asr" / "scheduler.token",
                     self.state / "opencode-rag" / "client.token"):
            self.mkdir(path.parent, 0o700)
            if path.exists():
                if stat.S_IMODE(path.stat().st_mode) & 0o077 and not self.a.dry_run:
                    os.chmod(path, 0o600)
                continue
            if self.a.dry_run:
                self.say(f"[dry-run] create a fresh token {path} (0600)")
                continue
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(secrets.token_urlsafe(32) + "\n")
            self.say(f"    created token {path} (0600; never printed)")

    def gpu_env(self):
        self.mkdir(self.config / "opencode-gpu", 0o700)
        self.write(self.config / "opencode-gpu" / "gpu.env",
                   "# Written by the OpenCode GPU node installer: the card the services use (see nvidia-smi -L).\n"
                   f"CUDA_DEVICE_ORDER=PCI_BUS_ID\nCUDA_VISIBLE_DEVICES={self.placeholders()['@GPU_UUID@']}\n", 0o644)

    def unit(self, name: str, component: str):
        text = self.render((ROOT / "units" / f"{name}.in").read_text(), unit=True)
        self.mkdir(self.unit_dir)
        self.write(self.unit_dir / name, text, 0o644, component)

    def do_logcap(self):
        self.step("logcap: hourly size caps for logs nobody else rotates")
        base = self.home / ".local" / "share" / "logcap"
        rel = base / "releases" / LOGCAP_RELEASE
        self.mkdir(rel.parent)
        self.install_release(LOGCAP_RELEASE, ROOT / "src" / "logcap", rel, "logcap")
        self.symlink(base / "current", rel)
        self.mkdir(self.config / "logcap")
        rules = json.loads(self.render((ROOT / "config" / "logcap.rules.json.in").read_text()))
        if "rag" not in self.selected and not (self.prefix / "rag").exists():
            rules["rules"] = []
        self.write(self.config / "logcap" / "rules.json", json.dumps(rules, indent=1) + "\n", 0o644, "logcap")
        self.unit("logcap.service", "logcap")
        self.unit("logcap.timer", "logcap")

    def do_asr(self):
        self.step("asr: speech recognition daemon (Qwen3-ASR-1.7B)")
        base = self.prefix / "asr"
        for d in ("", "release", "models", "logs"):
            self.mkdir(base / d)
        self.install_release(ASR_RELEASE, ROOT / "src" / "asr-node", base / "release" / ASR_RELEASE, "asr")
        self.symlink(base / "release" / "current", Path(ASR_RELEASE))
        self.venv("asr", base / "venv", ROOT / "requirements" / "asr", "asr")
        if not self.a.no_models:
            for mid in ("qwen3-asr-1.7b", "silero-vad-6.2.3"):
                self.say(f"    model {mid}")
                self.fetch_model(self.model(mid))
        self.do_tokens()
        self.mkdir(self.config / "opencode-asr", 0o700)
        cfg = json.loads(self.render((ROOT / "config" / "asr.config.json.in").read_text()))
        self.write(self.config / "opencode-asr" / "config.json", json.dumps(cfg, indent=2) + "\n", 0o600, "asr")
        self.unit("opencode-asr.service", "asr")

    def llama(self):
        src = self.prefix / "rag" / "build" / f"llama.cpp-{LLAMA_TAG}"
        if self.a.no_build:
            self.say("    skipping the llama.cpp build (--no-build)")
            return src
        self.mkdir(src.parent)
        if not (src / ".git").exists():
            self.run(["git", "clone", "--filter=blob:none", "--no-checkout", "https://github.com/ggml-org/llama.cpp", src])
        if self.a.dry_run or self.git_head(src) != LLAMA_COMMIT:
            self.run(["git", "-C", src, "fetch", "--depth", "1", "origin", LLAMA_COMMIT], check=False)
            self.run(["git", "-C", src, "-c", "advice.detachedHead=false", "checkout", "--force", LLAMA_COMMIT])
        server = src / "build" / "bin" / "llama-server"
        marker = src / "build" / ".opencode-gpu-built"
        arch = (self.gpu or {}).get("compute_cap", "7.0").replace(".", "") or "70"
        want = f"{LLAMA_COMMIT} sm{arch}"
        if server.exists() and marker.exists() and marker.read_text().strip() == want:
            self.say("    llama-server already built for this card")
            return src
        nvcc = shutil.which("nvcc") or "/usr/local/cuda/bin/nvcc"
        self.run(["cmake", "-S", src, "-B", src / "build", "-DCMAKE_BUILD_TYPE=Release", "-DGGML_CUDA=ON", "-DBUILD_SHARED_LIBS=ON",
                  f"-DCMAKE_CUDA_ARCHITECTURES={arch if arch != '00' else '70'}", f"-DCMAKE_CUDA_COMPILER={nvcc}",
                  "-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_EXAMPLES=OFF"])
        self.run(["cmake", "--build", src / "build", "--target", "llama-server", "-j", str(max(1, (os.cpu_count() or 2) - 1))])
        if not self.a.dry_run:
            marker.write_text(want + "\n")
        self.changed.add("rag")
        return src

    @staticmethod
    def git_head(path: Path):
        done = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    def convert_glm(self, llama: Path):
        model = self.model("glm-ocr-f16-gguf")
        out_dir = self.prefix / model["dest"]
        self.mkdir(out_dir)
        py = self.prefix / "rag" / "venv" / "bin" / "python"
        src = self.prefix / self.model("zai-org_GLM-OCR")["dest"]
        script = llama / "convert_hf_to_gguf.py"
        for f, extra in zip(model["files"], ([], ["--mmproj"])):
            target = out_dir / f["path"]
            if target.exists():
                continue
            if self.a.no_build or self.a.no_venv:
                self.warn(f"{target.name} is not built yet (needs the rag venv and llama.cpp; re-run without --no-build/--no-venv)")
                continue
            tmp = target.with_name(target.name + ".part")
            self.run([py, script, src, *extra, "--outtype", "f16", "--outfile", tmp], env={"CUDA_VISIBLE_DEVICES": ""})
            if not self.a.dry_run:
                os.replace(tmp, target)
                digest = self.sha256(target)
                if digest == f["sha256"]:
                    self.say(f"    {target.name}: sha256 matches the reference node")
                else:
                    self.warn(f"{target.name} differs from the reference node's file (sha256 {digest[:12]}… vs {f['sha256'][:12]}…). "
                              "It still works; the parser identity differs, so parse checkpoints from another node are not reused.")

    def do_rag(self):
        self.step("rag: embeddings, reranking, document parsing (Qwen3-Embedding/Reranker-0.6B, PP-DocLayoutV3, GLM-OCR)")
        if "asr" not in self.selected and not (self.prefix / "asr" / "release" / "current").exists():
            raise Fail("rag needs asr on the same node (they share the card through the speech daemon's scheduler, and "
                       "speech.transcribe/speech.align use its client and venv). Install with --only asr,rag.")
        base = self.prefix / "rag"
        for d in ("", "release", "models", "build", "logs", "logs/thermal"):
            self.mkdir(base / d)
        self.install_release(RAG_RELEASE, ROOT / "src" / "rag-node", base / "release" / RAG_RELEASE, "rag")
        self.symlink(base / "release" / "current", Path(RAG_RELEASE))
        llama = self.llama()
        gguf_py = [] if self.a.no_build else [str(llama / "gguf-py")]
        self.venv("rag", base / "venv", ROOT / "requirements" / "rag", "rag", extra=gguf_py)
        if not self.a.no_models:
            for mid in ("Qwen_Qwen3-Embedding-0.6B", "Qwen_Qwen3-Reranker-0.6B", "PaddlePaddle_PP-DocLayoutV3_safetensors",
                        "zai-org_GLM-OCR", "qwen3-forced-aligner-0.6b"):
                self.say(f"    model {mid}")
                self.fetch_model(self.model(mid))
            self.convert_glm(llama)
        self.do_tokens()
        self.mkdir(self.state / "opencode-rag" / "parse", 0o700)
        self.mkdir(self.config / "opencode-rag", 0o700)
        cfg = json.loads(self.render((ROOT / "config" / "rag.config.json.in").read_text()))
        cfg["parse"]["parser"]["model_versions"] = self.parser_versions()
        self.write(self.config / "opencode-rag" / "config.json", json.dumps(cfg, indent=2) + "\n", 0o600, "rag")
        self.gpu_env()
        self.unit("opencode-rag.service", "rag")

    def parser_versions(self):
        """Hashes of the parser's weights, as the daemon reports them; from the files when present, else the pinned values."""
        layout = self.model("PaddlePaddle_PP-DocLayoutV3_safetensors")
        gguf = self.model("glm-ocr-f16-gguf")
        def entry(model, names):
            out = []
            for f in model["files"]:
                if f["path"] not in names:
                    continue
                p = self.prefix / model["dest"] / f["path"]
                if p.exists() and not self.a.dry_run:
                    out.append({"name": f["path"], "bytes": p.stat().st_size, "sha256": self.sha256(p)})
                else:
                    out.append({"name": f["path"], "bytes": f["size"], "sha256": f["sha256"]})
            return {"files": out}
        return {"layout": entry(layout, ("config.json", "model.safetensors", "preprocessor_config.json")),
                "glm_f16": entry(gguf, ("GLM-OCR-f16-local.gguf",)),
                "glm_projector": entry(gguf, ("mmproj-GLM-OCR-f16-local.gguf",))}

    def patch_figgen(self, tree: Path):
        p = tree / "figgen.py"
        text = p.read_text()
        if text.count(FIGGEN_LINE) != 1:
            raise Fail("figgen.py no longer has the expected COMFY line; update FIGGEN_LINE in lib/gpunode.py")
        p.write_text(text.replace(FIGGEN_LINE, f"COMFY = Path({str(self.prefix / 'comfyui')!r})"))
        os.chmod(p, 0o755)

    def do_figures(self):
        self.step("figures: ComfyUI + FLUX 3 Klein, started per picture by figgen.py")
        base = self.prefix / "comfyui"
        for d in ("", "output", "tmp", "user", "models", "opencode-figures", "opencode-figures/releases"):
            self.mkdir(base / d)
        comfy = base / "ComfyUI"
        if not (comfy / ".git").exists():
            self.run(["git", "clone", "--filter=blob:none", "https://github.com/Comfy-Org/ComfyUI", comfy])
        if self.a.dry_run or self.git_head(comfy) != COMFY_COMMIT:
            self.run(["git", "-C", comfy, "-c", "advice.detachedHead=false", "checkout", "--force", COMFY_COMMIT])
            self.changed.add("figures")
        self.venv("comfyui", base / "venv", ROOT / "requirements" / "comfyui", "figures")
        model = self.model("flux3-image-klein-int8")
        if not self.a.no_models:
            self.say("    model flux3-image-klein-int8 (gated)")
            self.fetch_model(model)
        for src_rel, link_rel in model["links"].items():
            self.symlink(base / link_rel, self.prefix / model["dest"] / src_rel)
        rel = base / "opencode-figures" / "releases" / FIGURES_RELEASE
        self.install_release(FIGURES_RELEASE, ROOT / "src" / "figures", rel, "figures", transform=self.patch_figgen)
        self.symlink(base / "opencode-figures" / "current", rel)
        self.gpu_env()
        self.unit("opencode-figures-comfy.service", "figures")

    # ---------------------------------------------------------------- systemd
    def systemd_ok(self):
        if self.a.no_systemd:
            return False
        if not shutil.which("systemctl"):
            self.warn("systemctl not found; units were written but not enabled")
            return False
        done = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True)
        if done.returncode != 0:
            self.warn("no systemd user manager reachable (log in through ssh or a desktop session, not su/sudo); "
                      "units were written but not enabled")
            return False
        return True

    def activate(self):
        self.step("systemd user units")
        if not self.systemd_ok():
            return
        self.run(["systemctl", "--user", "daemon-reload"])
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        linger = subprocess.run(["loginctl", "show-user", user, "-p", "Linger", "--value"], capture_output=True, text=True).stdout.strip()
        if linger != "yes":
            done = self.run(["loginctl", "enable-linger", user], check=False)
            if done.returncode != 0:
                self.warn(f"could not enable lingering; run `sudo loginctl enable-linger {user}` so the services run without a login")
        models_ready = not self.a.no_models
        if "logcap" in self.selected:
            self.run(["systemctl", "--user", "enable", "--now", "logcap.timer"])
        for comp in ("asr", "rag"):
            if comp not in self.selected:
                continue
            unit = SERVICES[comp]
            self.run(["systemctl", "--user", "enable", unit])
            if not models_ready:
                self.say(f"    {unit} enabled; not started because models were skipped (--no-models)")
                continue
            if self.a.no_build and comp == "rag":
                self.say(f"    {unit} enabled; start it once llama-server and the GLM-OCR GGUF files exist")
                continue
            verb = "restart" if comp in self.changed else "start"
            self.run(["systemctl", "--user", verb, unit])
        if "figures" in self.selected:
            self.say("    opencode-figures-comfy.service is started per picture by figgen.py (not enabled at boot)")

    # ---------------------------------------------------------------- install / check
    def manifest(self):
        path = self.config / "opencode-gpu" / "install.json"
        try:
            old = json.loads(path.read_text())
        except (OSError, ValueError):
            old = {}
        comps = sorted(set(old.get("components", [])) | set(self.selected))
        data = {"schema": "opencode-gpu-node.install/v1", "prefix": str(self.prefix), "components": comps,
                "releases": {"asr": ASR_RELEASE, "rag": RAG_RELEASE, "figures": FIGURES_RELEASE, "logcap": LOGCAP_RELEASE},
                "figures_runner": str(self.prefix / "comfyui" / "opencode-figures" / "current" / "figgen.py"),
                "sockets": {"asr": f"{self.runtime}/opencode-asr/asr.sock", "rag": f"{self.runtime}/opencode-rag/rag.sock"},
                "tokens": {"asr_client": str(self.state / "opencode-asr" / "client.token"),
                           "rag_client": str(self.state / "opencode-rag" / "client.token")}}
        self.mkdir(path.parent, 0o700)
        self.write(path, json.dumps(data, indent=1) + "\n", 0o644)

    def install(self):
        self.step(f"OpenCode GPU node: {', '.join(self.selected)} under {self.prefix}" + ("  [dry run: nothing is changed]" if self.a.dry_run else ""))
        self.detect_gpu(self.selected)
        self.check_tools(self.selected)
        self.check_disk(self.selected)
        self.mkdir(self.prefix)
        self.mkdir(self.prefix / ".state", 0o700)
        for comp in COMPONENTS:
            if comp in self.selected:
                getattr(self, f"do_{comp}")()
        self.manifest()
        self.activate()
        self.step("done")
        verb = "would be written" if self.a.dry_run else "written"
        self.say(f"    files {verb}: {self.counts['written']}, unchanged: {self.counts['unchanged']}, backups kept: {self.counts['backups']}")
        for w in self.warnings:
            self.say(f"    warning: {w}")
        self.say("\nPair the workstation (on the workstation, from this repository):\n"
                 "    gpu-node/client-links/pair-workstation.sh <ssh-alias-of-this-node>\n"
                 f"Check this node at any time:  {ROOT / 'install.sh'} --check --prefix {self.prefix}")

    def check(self):
        ok = True
        def report(good, what):
            nonlocal ok
            ok &= bool(good)
            self.say(f"{'PASS' if good else 'FAIL'}  {what}")
        self.detect_gpu(self.selected)
        rels = {"asr": (self.prefix / "asr" / "release" / ASR_RELEASE, "asr-node", None),
                "rag": (self.prefix / "rag" / "release" / RAG_RELEASE, "rag-node", None),
                "figures": (self.prefix / "comfyui" / "opencode-figures" / "releases" / FIGURES_RELEASE, "figures", self.patch_figgen),
                "logcap": (self.home / ".local" / "share" / "logcap" / "releases" / LOGCAP_RELEASE, "logcap", None)}
        for comp in self.selected:
            dest, src, transform = rels[comp]
            report(dest.is_dir() and not self.compare_tree(ROOT / "src" / src, dest, transform), f"{comp}: release {dest} matches the packaged source")
        for comp, py in (("asr", self.prefix / "asr/venv/bin/python"), ("rag", self.prefix / "rag/venv/bin/python"),
                         ("figures", self.prefix / "comfyui/venv/bin/python")):
            if comp in self.selected:
                if self.a.no_venv:
                    self.say(f"SKIP  {comp}: virtualenv (--no-venv)")
                elif py.exists():
                    before = len(self.warnings)
                    self.verify_freeze(py, ROOT / "requirements" / ("comfyui" if comp == "figures" else comp) / "requirements.lock", comp)
                    report(len(self.warnings) == before, f"{comp}: virtualenv matches its lock")
                else:
                    report(False, f"{comp}: virtualenv {py.parent.parent} exists")
        for m in self.models["models"]:
            if m["service"] not in self.selected:
                continue
            if self.a.no_models:
                self.say(f"SKIP  model {m['id']} (--no-models)")
                continue
            bad = []
            for f in m["files"]:
                p = self.prefix / m["dest"] / f["path"]
                if not p.exists() or p.stat().st_size != f["size"]:
                    bad.append(f["path"] + " (missing or wrong size)")
                elif not self.a.fast and self.sha256(p) != f["sha256"]:
                    bad.append(f["path"] + " (sha256)")
            derived = m["source"]["type"] == "derived"
            label = f"model {m['id']}" + (" (sizes only, --fast)" if self.a.fast else " (sha256)")
            if derived and bad and all("sha256" in b for b in bad):
                self.say(f"WARN  {label}: built locally, differs from the reference node's bytes: {', '.join(bad)}")
            else:
                report(not bad, label + (": " + ", ".join(bad[:4]) if bad else ""))
        if "rag" in self.selected and not self.a.no_build:
            report((self.prefix / "rag" / "build" / f"llama.cpp-{LLAMA_TAG}" / "build" / "bin" / "llama-server").exists(), "rag: llama-server built")
        files = {"asr": [self.config / "opencode-asr/config.json"], "rag": [self.config / "opencode-rag/config.json", self.config / "opencode-gpu/gpu.env"],
                 "figures": [self.config / "opencode-gpu/gpu.env"], "logcap": [self.config / "logcap/rules.json"]}
        for comp in self.selected:
            for p in files[comp]:
                good = p.exists()
                if good and p.suffix == ".json":
                    try:
                        json.loads(p.read_text())
                    except ValueError:
                        good = False
                report(good, f"{comp}: {p} present and valid")
        if {"asr", "rag"} & set(self.selected):
            names = ["opencode-asr/client.token", "opencode-asr/scheduler.token"] if "asr" in self.selected else []
            names += ["opencode-rag/client.token"] if "rag" in self.selected else []
            for name in names:
                p = self.state / name
                good = p.exists() and not stat.S_IMODE(p.stat().st_mode) & 0o077 and len(p.read_text().strip()) >= 32
                report(good, f"token {p} exists, 0600, 32+ characters")
        units = {"asr": ["opencode-asr.service"], "rag": ["opencode-rag.service"], "figures": ["opencode-figures-comfy.service"],
                 "logcap": ["logcap.service", "logcap.timer"]}
        for comp in self.selected:
            for name in units[comp]:
                p = self.unit_dir / name
                want = self.render((ROOT / "units" / f"{name}.in").read_text(), unit=True)
                report(p.exists() and p.read_text() == want, f"{comp}: unit {name} installed as rendered")
        if self.systemd_ok():
            for comp, name in (("asr", "opencode-asr.service"), ("rag", "opencode-rag.service"), ("logcap", "logcap.timer")):
                if comp in self.selected:
                    state = subprocess.run(["systemctl", "--user", "is-active", name], capture_output=True, text=True).stdout.strip()
                    report(state == "active", f"{name} is {state}")
            for comp, mod, sock, token in (("asr", "asrnode.client", "opencode-asr/asr.sock", "opencode-asr/client.token"),
                                            ("rag", "ragnode.client", "opencode-rag/rag.sock", "opencode-rag/client.token")):
                if comp not in self.selected:
                    continue
                base = self.prefix / comp
                done = subprocess.run([str(base / "venv/bin/python"), "-B", "-m", mod, "--socket", f"{self.runtime}/{sock}",
                                       "--token-file", str(self.state / token), "status"],
                                      cwd=base / "release" / "current", capture_output=True, text=True, timeout=60) \
                    if (base / "venv/bin/python").exists() else None
                report(done is not None and done.returncode == 0, f"{comp}: authenticated status call over {sock}")
        self.say("all checks passed" if ok else "some checks FAILED")
        return 0 if ok else 1


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="install.sh", description="Install or check the OpenCode GPU node.")
    ap.add_argument("--prefix", default="~/.local/share/opencode-gpu", help="install prefix (default ~/.local/share/opencode-gpu)")
    ap.add_argument("--only", action="append", default=[], help="asr, rag, figures, logcap (comma list or repeated)")
    ap.add_argument("--no-models", action="store_true", help="do not download, convert or check models")
    ap.add_argument("--check", action="store_true", help="verify an existing install and exit")
    ap.add_argument("--fast", action="store_true", help="with --check: compare model sizes only, no sha256")
    ap.add_argument("--dry-run", action="store_true", help="print what would be done and change nothing")
    ap.add_argument("--gpu-uuid", help="use this card (required when the host has several)")
    ap.add_argument("--skip-gpu-check", action="store_true", help="with --gpu-uuid: do not ask nvidia-smi (tests, no driver yet)")
    ap.add_argument("--no-venv", action="store_true", help="do not create the Python virtualenvs")
    ap.add_argument("--no-build", action="store_true", help="do not build llama.cpp (document parsing stays unavailable)")
    ap.add_argument("--no-systemd", action="store_true", help="write units but do not call systemctl/loginctl")
    ap.add_argument("--no-apt", action="store_true", help="(handled by install.sh) do not install system packages")
    ap.add_argument("--deps-only", action="store_true", help="(handled by install.sh) only install system packages")
    a = ap.parse_args(argv)
    chosen = [p.strip() for item in a.only for p in item.split(",") if p.strip()]
    bad = [c for c in chosen if c not in COMPONENTS]
    if bad:
        ap.error(f"unknown component(s) {bad}; choose from {', '.join(COMPONENTS)}")
    a.selected = [c for c in COMPONENTS if c in chosen] if chosen else list(COMPONENTS)
    if a.skip_gpu_check and not a.gpu_uuid:
        ap.error("--skip-gpu-check needs --gpu-uuid")
    if a.gpu_uuid and not re.fullmatch(r"GPU-[0-9a-fA-F-]{36}", a.gpu_uuid):
        ap.error("--gpu-uuid looks like GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx (see nvidia-smi -L)")
    return a


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    inst = Installer(a)
    inst.selected = a.selected
    try:
        return inst.check() if a.check else (inst.install() or 0)
    except Fail as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: command failed ({exc.returncode}): {' '.join(map(str, exc.cmd))}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
