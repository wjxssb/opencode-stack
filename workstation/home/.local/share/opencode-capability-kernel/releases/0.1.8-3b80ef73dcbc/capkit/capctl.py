#!/usr/bin/env python3
"""Capability registry and the Plugin Creator pipeline: Discover → Specify → Generate → Build → Test → Inspect →
Stage → Activate → Monitor. The OpenCode plugin (plugin/index.js) calls this for everything that does not need the
running host; the host-bound steps (registering the MCP server, checking it connected) stay in the plugin.

Layout under ROOT (default ~/.local/share/opencode-capabilities):
  registry.json            capabilities, versions, active/pinned version, state, failures, fixes, approvals
  events.jsonl             hash-chained ledger of every registry change
  drafts/<id>/             the editable source (a git repository; code intelligence can bind to it)
  packages/<id>/<ver>-<sha12>/   immutable built versions (read-only files)
  state/<id>/              runtime state a capability may write
  logs/<id>/<ver>/         test and smoke logs

Every command prints one JSON object. Exit code 0 = ok, 1 = refused/failed (the JSON says why).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from capkit.store import Ledger, atomic_write_json, file_lock, read_json  # noqa: E402

def account_home(uid: int | None = None, lookup=pwd.getpwuid) -> tuple[str, str | None]:
    """(home, problem). "~" means the account's home, not $HOME: capctl may run under an isolated HOME (test instances)
    while capabilities are started by the systemd user manager with the real one. So the home comes from the password
    database, and it is believed only if that folder exists and belongs to the uid asked about.

    Inside a user namespace without a uid mapping (`unshare --user`) the process runs as the overflow uid, the password
    database calls it "nobody" with the home /nonexistent, and every root under "~" then looks like a folder outside
    the work area. On 2026-11-21 a test process in such a namespace asked the live registry what to run, took GIMP's
    work root for a new permission and marked gimp as needing approval. With a problem here, main() refuses every
    command before the registry is read."""
    uid = os.getuid() if uid is None else uid
    try:
        found = lookup(uid).pw_dir
    except KeyError:
        return "", f"uid {uid} has no entry in the password database"
    try:
        info = os.stat(found)
    except OSError:
        return found, f"the home of uid {uid} is {found}, which does not exist"
    if not stat.S_ISDIR(info.st_mode):
        return found, f"the home of uid {uid} is {found}, which is not a folder"
    if info.st_uid != uid:
        return found, f"the home of uid {uid} is {found}, which belongs to uid {info.st_uid}"
    return found, None


HOMEDIR, HOME_PROBLEM = account_home()


def home(p: str) -> str:
    return HOMEDIR + p[1:] if p == "~" or p.startswith("~/") else p


ROOT = Path(os.environ.get("OPENCODE_CAP_ROOT", home("~/.local/share/opencode-capabilities")))
CAPKIT = HERE  # shared runtime library; every built version carries its own copy (RUNTIME_DIR)
RUNTIME_DIR = ".runtime"  # <package>/.runtime/capkit: the exact runtime bytes the version was tested with
ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{1,60}$")
VER_RE = re.compile(r"^\d+\.\d+\.\d+$")
DEFAULT_ROOTS = [home("~/opencode/work")]
# Where the agent's other tools leave files. A capability may take inputs from these folders and never writes there:
# what the agent just captured, generated or rendered can be opened where it is (2026-11-10: GIMP refused a screenshot
# from the screen journal). The plugin's readRoots option adds folders (OPENCODE_CAP_EXTRA_READ_ROOTS); a capability's
# permissions.read_roots adds its own. Folders with files taken from the web as they came (the browser's quarantine)
# are left out on purpose.
DEFAULT_READ_ROOTS = [home(p) for p in (
    "~/.local/share/opencode-screen-journal/objects",      # screenshots and recordings of the agent's screens
    "~/.local/share/opencode/media-archive",               # images and media attached to or returned in sessions
    "~/.local/share/opencode-comfy/images",                # image generation
    "~/.local/share/opencode-video/media",                 # video generation (not its keys folder)
    "~/.local/share/opencode-video/jobs",
    "~/.local/share/opencode-document/renders",            # page images of documents
    "~/.local/share/opencode-blender/frames",              # Blender renders
    "~/.local/share/opencode-blender/jobs",
    "~/.local/state/opencode-runtime/blender",
    "~/.local/state/opencode-browser-agent/screenshots",   # the agent browser's screenshots and tab recordings
    "~/.local/state/opencode-browser-agent/watch",
    "~/.local/share/opencode-visual-sandbox/watch",
    "~/.local/share/opencode-capabilities/state",          # another capability's revisions and exports
)]
AUTO = {"network": False, "units": False, "gui": False, "gpu": False}
PROFILES = ("generated", "media")


class Refused(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def need(ok, code, message, **extra):
    if not ok:
        raise Refused(code, message, **extra)


def reg_path():
    return ROOT / "registry.json"


def load():
    return read_json(reg_path(), {"schema": "opencode.capability-registry/v1", "capabilities": {}}) or {"capabilities": {}}


def save(reg, event: dict):
    reg["updated"] = time.time()
    atomic_write_json(reg_path(), reg)
    Ledger(ROOT / "events.jsonl").append(event)


def cap(reg, cid, create=False):
    c = reg["capabilities"].get(cid)
    if c is None and create:
        c = reg["capabilities"][cid] = {"id": cid, "active": None, "pinned": None, "state": "draft", "versions": {},
                                        "failures": [], "fixes": [], "lessons": [], "approvals": []}
    need(c is not None, "CAPABILITY_UNKNOWN", f"no capability {cid!r}")
    return c


def make_writable(d: Path) -> None:
    for p in [d, *d.rglob("*")]:
        if not p.is_symlink():
            p.chmod(0o755 if p.is_dir() else 0o644)


def force_rmtree(d: Path) -> None:
    if d.exists():
        make_writable(d)
        shutil.rmtree(d)


def tree_sha(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in d.rglob("*") if x.is_file() and ".git" not in x.parts and "__pycache__" not in x.parts):
        h.update(str(p.relative_to(d)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# --- manifest ----------------------------------------------------------------------------------------------------
def validate_manifest(m: dict, d: Path) -> list[str]:
    errs = []
    if m.get("schema") != "opencode.capability/v1":
        errs.append("schema must be opencode.capability/v1")
    if not ID_RE.match(str(m.get("id", ""))):
        errs.append("id: lowercase letters, digits, '-' (2-41 chars)")
    if not VER_RE.match(str(m.get("version", ""))):
        errs.append("version: MAJOR.MINOR.PATCH")
    for k in ("description", "runtime", "tools", "permissions", "tests"):
        if k not in m:
            errs.append(f"missing {k}")
    rt = m.get("runtime") or {}
    if not isinstance(rt.get("command"), list) or not rt.get("command"):
        errs.append("runtime.command: list, e.g. [\"python3\", \"-B\", \"server.py\"]")
    elif rt["command"][0] not in ("python3", "node"):
        errs.append("runtime.command must start with python3 or node")
    tools = m.get("tools") or []
    if not tools or any(not TOOL_RE.match(str(t.get("name", ""))) or not t.get("summary") for t in tools):
        errs.append("tools: [{name: snake_case, summary}] (at least one)")
    if len({t.get("name") for t in tools}) != len(tools):
        errs.append("tool names must be unique")
    perms = m.get("permissions") or {}
    for k in perms:
        if k not in ("roots", "read_roots", "network", "units", "gui", "gpu", "profile"):
            errs.append(f"unknown permission {k}")
    if perms.get("profile", "generated") not in PROFILES:
        errs.append(f"permissions.profile one of {PROFILES}")
    for r in list(perms.get("roots", [])) + list(perms.get("read_roots", [])):
        if not os.path.isabs(home(r)):
            errs.append(f"root {r} must be absolute")
    t = m.get("tests") or {}
    if not t.get("smoke"):
        errs.append("tests.smoke: at least one {tool, arguments, expect} case is required before activation")
    for f in ("health",):
        if m.get(f) is not None and not isinstance(m[f], dict):
            errs.append("health: {tool, arguments}")
    res = m.get("resources") or {}
    if res.get("memory") and not re.fullmatch(r"\d+[MG]", str(res["memory"])):
        errs.append("resources.memory like 512M or 2G")
    for rel in [m.get("runtime", {}).get("command", [None, None, None])[-1]]:
        if rel and not (d / rel).exists():
            errs.append(f"entry {rel} not found in the package")
    return errs


CODE_EXEC_CALLS = {"exec", "eval", "compile", "__import__", "execfile"}
CODE_EXEC_MODULES = {"subprocess", "pty", "ctypes", "multiprocessing", "importlib", "runpy", "code", "codeop"}
CODE_EXEC_ATTRS = {("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execve"), ("os", "execvp"), ("os", "spawnv"),
                   ("os", "fork"), ("os", "posix_spawn")}
# capkit's own launchers run any argv: reaching them is the same as importing subprocess (the narrow helpers such as
# mediaqa, which run one fixed program with fixed arguments, are fine)
CODE_EXEC_CAPKIT = {"run_child"}
CODE_EXEC_CAPKIT_MODULES = {"capkit.units", "capkit.launch", "capkit.gui_host"}


def code_findings(d: Path) -> list[str]:
    """Static scan of a generated capability for ways to run arbitrary code or programs. A capability that can do that
    is a general execution endpoint, not a narrow tool, and needs the user's approval (2026-11-08: the agent minted a
    'run python' capability through the automatic tier to get a numpy scratchpad)."""
    import ast
    found = []
    for py in sorted(d.rglob("*.py")):
        if ".git" in py.parts or "tests" in py.parts or RUNTIME_DIR in py.parts:  # the vendored capkit is first-party
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = py.relative_to(d)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id in CODE_EXEC_CALLS:
                    found.append(f"{rel}:{node.lineno} {f.id}()")
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (f.value.id, f.attr) in CODE_EXEC_ATTRS:
                    found.append(f"{rel}:{node.lineno} {f.value.id}.{f.attr}()")
                elif isinstance(f, ast.Attribute) and f.attr in CODE_EXEC_CAPKIT:
                    found.append(f"{rel}:{node.lineno} {f.attr}()")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for n in names:
                    if n.split(".")[0] in CODE_EXEC_MODULES or n in CODE_EXEC_CAPKIT_MODULES:
                        found.append(f"{rel}:{node.lineno} import {n}")
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "capkit":
                    for al in node.names:
                        if al.name in CODE_EXEC_CAPKIT or f"capkit.{al.name}" in CODE_EXEC_CAPKIT_MODULES:
                            found.append(f"{rel}:{node.lineno} import {node.module}.{al.name}")
    return found


def tier(m: dict, code: list[str] | None = None) -> dict:
    """auto: the capability may be created, tested and activated without asking a person; otherwise the escalations
    must be approved (capability_escalate, which the host asks the user for)."""
    p = m.get("permissions") or {}
    roots = [os.path.realpath(home(r)) for r in p.get("roots", [])]
    outside = [r for r in roots if not any(r == a or r.startswith(a + os.sep) for a in map(os.path.realpath, DEFAULT_ROOTS))]
    esc = [k for k, v in AUTO.items() if p.get(k, v) != v] + (["roots:" + ",".join(outside)] if outside else [])
    if p.get("profile", "generated") != "generated" and m.get("provenance") != "first-party":
        esc.append("profile:" + p["profile"])
    if code and m.get("provenance") != "first-party":
        esc.append("code-exec")
    out = {"tier": "auto" if not esc else "escalated", "escalations": esc}
    if code:
        out["code_exec_findings"] = code[:20]
    return out


def read_roots_of(m: dict) -> list[str]:
    """Folders a capability takes inputs from besides its roots. The sandbox already shows the whole file system
    read-only, so this list is the capability's own rule about what it opens, not a mount."""
    try:
        extra = json.loads(os.environ.get("OPENCODE_CAP_EXTRA_READ_ROOTS") or "[]")
    except ValueError:
        extra = []
    own = (m.get("permissions") or {}).get("read_roots", [])
    seen, out = set(), []
    for r in DEFAULT_READ_ROOTS + [x for x in list(extra) + list(own) if isinstance(x, str)]:
        real = os.path.realpath(home(r))
        if os.path.isabs(real) and real not in seen:
            seen.add(real)
            out.append(real)
    return out


# --- sandbox -----------------------------------------------------------------------------------------------------
def launch_argv(m: dict, pkg: Path, *, unit: str, extra_env: dict | None = None) -> list[str]:
    """systemd-run --user --pipe (outside the host's change-capture seccomp, cgroup limits) → bwrap (read-only
    system and home, writable only its state dir and declared roots, no network/D-Bus/X unless permitted)."""
    cid = m["id"]
    p = m.get("permissions") or {}
    res = m.get("resources") or {}
    state = ROOT / "state" / cid
    state.mkdir(parents=True, exist_ok=True)
    roots = [os.path.realpath(home(r)) for r in p.get("roots", [])]
    smoke = ROOT / "smoke" / cid  # scratch root for smoke tests ("{smoke}" in test arguments)
    smoke.mkdir(parents=True, exist_ok=True)
    roots.append(str(smoke))
    for r in roots:
        os.makedirs(r, exist_ok=True)
    read_roots = read_roots_of(m)
    # a session's own folder under the default work root is its work package: refusals point there, because a file
    # copied to the top of ~/opencode/work belongs to no package (2026-11-10: a session did exactly that)
    in_work = any(r == a or r.startswith(a + os.sep) for r in roots for a in map(os.path.realpath, DEFAULT_ROOTS))
    # a built version runs on the capkit copy inside it, so a later kernel change neither alters a tested version nor
    # makes the older versions unusable as rollback targets; packages from before vendoring use the live copy
    rt = pkg / RUNTIME_DIR if (pkg / RUNTIME_DIR / "capkit").is_dir() else CAPKIT.parent
    env = {"OPENCODE_CAP_STATE": str(state), "OPENCODE_CAP_ROOTS": json.dumps(roots), "OPENCODE_CAP_READ_ROOTS": json.dumps(read_roots),
           "OPENCODE_CAP_VERSION": m["version"], **({"OPENCODE_CAP_WORK_HINT": "your work package ($OPENCODE_WORK)"} if in_work else {}),
           "OPENCODE_CAP_ID": cid, "PYTHONPATH": str(rt), "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8",
           "CUDA_VISIBLE_DEVICES": "", **(extra_env or {})}
    sd = ["/usr/bin/python3", "-B", str(rt / "capkit" / "launch.py"),  # unique unit per process (one server per workspace)
          "systemd-run", "--user", "--pipe", "--quiet", "--collect", f"--unit={unit}-@RAND@",
          "-p", f"MemoryMax={res.get('memory', '1G')}", "-p", "MemorySwapMax=0", "-p", f"CPUQuota={res.get('cpu', '200%')}",
          "-p", f"RuntimeMaxSec={int(res.get('max_runtime_s', 12 * 3600))}", "-p", f"TasksMax={int(res.get('tasks', 64))}",
          "-p", "Nice=5", "-p", "KillMode=control-group"]
    for k, v in env.items():
        sd.append(f"--setenv={k}={v}")
    bw = ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
          "--bind", str(state), str(state), "--ro-bind", str(pkg), str(pkg), "--ro-bind", str(rt), str(rt),
          "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--chdir", str(pkg)]
    for r in roots:
        bw += ["--bind", r, r]
    if p.get("profile") == "media" or p.get("units") or p.get("gui"):
        uid = os.getuid()
        bw += ["--bind", f"/run/user/{uid}", f"/run/user/{uid}", "--bind", "/tmp/.X11-unix", "/tmp/.X11-unix",
               "--ro-bind", home("~/.local/state/opencode-browser-private-display"),
               home("~/.local/state/opencode-browser-private-display")]
        # no PID namespace here: D-Bus peer authentication fails across it ("Failed to connect to bus: No data
        # available", 2026-11-08), and this profile must start units through the user manager
        bw += ["--unshare-user", "--unshare-ipc", "--unshare-uts"] + ([] if p.get("network") else ["--unshare-net"])
    else:
        bw += ["--unshare-all"] + (["--share-net"] if p.get("network") else [])
    cmd = list(m["runtime"]["command"])
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    return sd + ["--"] + bw + ["--"] + cmd


# --- MCP smoke client --------------------------------------------------------------------------------------------
class Probe:
    def __init__(self, argv, timeout=60):
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.timeout = timeout
        self.n = 0

    def rpc(self, method, params=None, timeout=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        import select
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            r, _, _ = select.select([self.p.stdout], [], [], max(0.05, deadline - time.time()))
            if not r:
                continue
            line = self.p.stdout.readline()
            if not line:
                raise Refused("SERVER_EXITED", "the capability server exited", stderr=self.p.stderr.read()[-2000:])
            msg = json.loads(line)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise Refused("RPC_ERROR", str(msg["error"]))
                return msg["result"]
        raise Refused("TIMEOUT", f"{method} did not answer in {timeout or self.timeout}s")

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(10)
        except Exception:  # noqa: BLE001
            self.p.kill()
        return self.p.stderr.read()[-3000:] if self.p.stderr else ""


def check_expect(res: dict, exp: dict) -> list[str]:
    errs = []
    text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
    if "isError" in exp and bool(res.get("isError")) != bool(exp["isError"]):
        errs.append(f"isError {res.get('isError')} != {exp['isError']}: {text[:300]}")
    for s in exp.get("text_contains", []):
        if s not in text:
            errs.append(f"text lacks {s!r}")
    sc = res.get("structuredContent") or {}
    for k, v in (exp.get("structured") or {}).items():
        cur = sc
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if isinstance(v, dict) and set(v) <= {"min", "max"}:
            if not isinstance(cur, (int, float)) or cur < v.get("min", -1e18) or cur > v.get("max", 1e18):
                errs.append(f"{k}={cur} not in {v}")
        elif cur != v:
            errs.append(f"{k}={cur!r} != {v!r}")
    for f in exp.get("files_exist", []):
        if not os.path.isfile(f):
            errs.append(f"file {f} missing")
    return errs


# --- commands ----------------------------------------------------------------------------------------------------
TEMPLATE_SERVER = '''#!/usr/bin/env python3
"""{description}"""
import json, os, sys
from pathlib import Path
from capkit.mcp_stdio import Server, Result, ToolError
from capkit.paths import Roots

STATE = Path(os.environ.get("OPENCODE_CAP_STATE", "."))
PATHS = Roots.from_env()  # PATHS.writable(path): an output inside the roots; PATHS.readable(path): an existing input
srv = Server({cid!r}, os.environ.get("OPENCODE_CAP_VERSION", "dev"))

{tools}

if __name__ == "__main__":
    srv.serve()
'''

TEMPLATE_TOOL = '''
@srv.tool({name!r}, {description!r}, {schema})
def {name}(args, ctx):
    # TODO: implement. Return a dict (structured result) or Result(text, structured, images=[(mime, bytes)]).
    raise ToolError("NOT_IMPLEMENTED", {name!r} + " is not implemented yet")
'''


def cmd_scaffold(a):
    cid = a.id
    need(ID_RE.match(cid), "ID_INVALID", "lowercase letters, digits and '-'")
    spec = json.loads(a.spec)
    reg = load()
    need(cid not in reg["capabilities"] or not reg["capabilities"][cid]["versions"] or a.force, "EXISTS",
         f"{cid} exists; edit its draft at {ROOT / 'drafts' / cid} or pass force")
    d = ROOT / "drafts" / cid
    need(not d.exists() or a.force, "DRAFT_EXISTS", f"draft {d} exists")
    (d / "tests").mkdir(parents=True, exist_ok=True)
    tools = spec.get("tools") or []
    need(tools, "SPEC", "spec.tools: [{name, description, input_schema}]")
    tool_code = "".join(TEMPLATE_TOOL.format(name=t["name"], description=t.get("description", t["name"]),
                                             schema=json.dumps(t.get("input_schema") or {"type": "object", "properties": {}}, ensure_ascii=False))
                        for t in tools)
    (d / "server.py").write_text(TEMPLATE_SERVER.format(description=spec.get("description", cid), cid=cid, tools=tool_code))
    roots = spec.get("roots") or [str(ROOT / "work" / cid)]
    manifest = {"schema": "opencode.capability/v1", "id": cid, "version": spec.get("version", "0.1.0"),
                "description": spec.get("description", ""), "provenance": "generated",
                "runtime": {"command": ["python3", "-B", "server.py"], "language": "python"},
                "tools": [{"name": t["name"], "summary": t.get("description", "")[:200]} for t in tools],
                "permissions": {"profile": "generated", "roots": roots, "network": False, "units": False, "gui": False, "gpu": False},
                "resources": {"memory": "1G", "cpu": "200%", "max_runtime_s": 3600},
                "side_effects": spec.get("side_effects", ["writes files only inside its roots"]),
                "requires": spec.get("requires", {}), "compat": {"opencode": ">=2.0.48", "capkit": "1"},
                "trace": True, "checkpoint": spec.get("checkpoint", "files it writes are returned as paths; Trace pins them"),
                "rollback": "activate the previous version (capability_control rollback)",
                "tests": {"unit": ["python3", "-B", "tests/test_unit.py"], "smoke": spec.get("smoke", [])},
                "health": spec.get("health")}
    atomic_write_json(d / "capability.json", manifest, 0o644)
    (d / "tests" / "test_unit.py").write_text(
        "# Unit tests run inside the same sandbox as the server. Exit non-zero on failure.\n"
        "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "import server  # noqa: F401  (import must succeed)\nprint('ok')\n")
    (d / "README.md").write_text(
        f"# {cid}\n\n{spec.get('description', '')}\n\n"
        "## How this runs\n"
        "- `capability_build_test` copies this folder into an immutable version and runs `tests.unit` and every `tests.smoke` case **inside the sandbox**: "
        "read-only system and home, no network, writable only the roots in capability.json and the capability's state dir.\n"
        "- In the sandbox `capkit` is importable (PYTHONPATH is set); outside it is not, so test with `capability_build_test`, not with your shell.\n"
        "- Python standard library and numpy are available. No pip installs.\n"
        "- Every tool's input schema must be `{\"type\": \"object\", \"properties\": {...}}` (OpenCode rejects other shapes).\n"
        "- Return a dict, or `Result(text, structured, images=[(mime, bytes)])`; raise `ToolError(code, message)` for refusals.\n"
        "- Env: OPENCODE_CAP_ROOTS (JSON list of writable roots), OPENCODE_CAP_READ_ROOTS (JSON list of folders other tools write, "
        "readable as inputs), OPENCODE_CAP_STATE (state dir), OPENCODE_CAP_VERSION.\n"
        "- Paths: `PATHS.writable(path)` for anything you create, `PATHS.readable(path)` for an input file; both return the real path "
        "or raise a short refusal.\n")
    if not (d / ".git").exists():
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=d)
        subprocess.run(["git", "-c", "user.name=opencode-capability", "-c", "user.email=capability@localhost", "add", "-A"], cwd=d)
        subprocess.run(["git", "-c", "user.name=opencode-capability", "-c", "user.email=capability@localhost", "commit", "-q", "-m", f"scaffold {cid}"], cwd=d)
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, cid, create=True)
        c["draft"] = str(d)
        c["description"] = spec.get("description", "")
        save(reg, {"op": "scaffold", "id": cid})
    return {"ok": True, "id": cid, "draft": str(d), "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file() and ".git" not in p.parts),
            "next": "Implement the tools in server.py, add smoke cases to capability.json tests.smoke and unit tests, then capability_build_test."}


def cmd_build(a):
    reg = load()
    c = cap(reg, a.id)
    d = Path(a.source or c.get("draft") or "")
    need(d.is_dir(), "NO_SOURCE", f"no source directory {d}")
    m = read_json(d / "capability.json")
    need(m, "NO_MANIFEST", "capability.json missing")
    errs = validate_manifest(m, d)
    need(not errs, "MANIFEST_INVALID", "; ".join(errs), errors=errs)
    need(m["id"] == a.id, "ID_MISMATCH", f"manifest id {m['id']} != {a.id}")
    for py in d.rglob("*.py"):
        if ".git" in py.parts:
            continue
        try:
            compile(py.read_text(encoding="utf-8"), str(py), "exec")  # syntax check, writes nothing
        except SyntaxError as e:
            raise Refused("SYNTAX", f"{py.name}:{e.lineno}: {e.msg}", file=str(py), line=e.lineno)
    # a version is the capability's bytes AND the shared runtime (capkit) it runs on: either changing makes a new version
    capkit_sha = tree_sha(CAPKIT)
    sha = hashlib.sha256((tree_sha(d) + capkit_sha).encode()).hexdigest()
    ver = f"{m['version']}-{sha[:12]}"
    if ver in c["versions"]:
        return {"ok": True, "id": a.id, "version": ver, "already_built": True, "dir": c["versions"][ver]["dir"], "status": c["versions"][ver]["status"]}
    git = dirty = None
    if (d / ".git").exists():
        # every built version is a commit of the draft, so a failure, its fix and the test that proves it can be traced
        gitc = ["git", "-c", "user.name=opencode-capability", "-c", "user.email=capability@localhost"]
        if subprocess.run(["git", "status", "--porcelain"], cwd=d, capture_output=True, text=True).stdout.strip():
            subprocess.run([*gitc, "add", "-A"], cwd=d, capture_output=True)
            subprocess.run([*gitc, "commit", "-q", "-m", f"build {m['version']}-{sha[:12]}"], cwd=d, capture_output=True)
        git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=d, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=d, capture_output=True, text=True).stdout.strip()
    out = ROOT / "packages" / a.id / ver
    tmp = out.with_name(out.name + ".tmp")
    force_rmtree(tmp)  # a build that died half-way left it read-only
    shutil.copytree(d, tmp, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", RUNTIME_DIR))
    make_writable(tmp)  # the source may be an immutable (read-only) release; modes are fixed below
    shutil.copytree(CAPKIT, tmp / RUNTIME_DIR / "capkit", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    need(tree_sha(tmp / RUNTIME_DIR / "capkit") == capkit_sha, "RUNTIME_CHANGED", "capkit changed while building; build again")
    files = {}
    for p in sorted(tmp.rglob("*")):
        if p.is_file():
            files[str(p.relative_to(tmp))] = hashlib.sha256(p.read_bytes()).hexdigest()
            p.chmod(0o444)
    for p in sorted(tmp.rglob("*"), reverse=True):
        if p.is_dir():
            p.chmod(0o555)
    tmp.chmod(0o555)
    os.replace(tmp, out)
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        c["versions"][ver] = {"dir": str(out), "manifest": m, "source_sha256": sha, "capkit_sha256": capkit_sha, "files": files, "git": git, "git_dirty": bool(dirty),
                              "built": time.time(), "status": "built", "tier": tier(m, code_findings(out))}
        c["state"] = c.get("state") if c.get("active") else "built"
        save(reg, {"op": "build", "id": a.id, "version": ver, "source_sha256": sha, "git": git})
    return {"ok": True, "id": a.id, "version": ver, "dir": str(out), "files": len(files), "tier": c["versions"][ver]["tier"], "git": git,
            "git_dirty": bool(dirty), "next": "capability_build_test runs the tests next"}


def cmd_test(a):
    reg = load()
    c = cap(reg, a.id)
    need(c["versions"], "NOT_BUILT", "nothing built yet; build first")
    ver = a.version or max(c["versions"], key=lambda v: c["versions"][v]["built"])
    v = c["versions"].get(ver)
    need(v, "VERSION_UNKNOWN", f"no version {ver}")
    pkg = Path(v["dir"])
    m = v["manifest"]
    logs = ROOT / "logs" / a.id / ver
    logs.mkdir(parents=True, exist_ok=True)
    report = {"id": a.id, "version": ver, "started": time.time(), "unit": None, "smoke": [], "tools_match": None}
    ok = True
    # 1. integrity: the package still has the bytes that were built
    bad = [f for f, h in v["files"].items() if hashlib.sha256((pkg / f).read_bytes()).hexdigest() != h]
    if bad:
        ok = False
        report["integrity"] = {"ok": False, "changed": bad}
    # 2. unit tests inside the sandbox
    if ok and m["tests"].get("unit"):
        tm = dict(m)
        tm["runtime"] = {"command": m["tests"]["unit"]}
        argv = launch_argv(tm, pkg, unit=f"opencode-capx-captest-{a.id}-{int(time.time())}")
        r = subprocess.run(argv, capture_output=True, text=True, timeout=int((m.get("tests") or {}).get("timeout_s", 300)), stdin=subprocess.DEVNULL)
        (logs / "unit.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
        report["unit"] = {"ok": r.returncode == 0, "rc": r.returncode, "tail": (r.stdout + r.stderr)[-1500:], "log": str(logs / "unit.log")}
        ok = ok and r.returncode == 0
    # 3. start the server in its sandbox and check the tool list, smoke cases and health
    if ok:
        unit = f"opencode-capx-capsmoke-{a.id}-{int(time.time())}"
        report["unit"] = unit
        probe = Probe(launch_argv(m, pkg, unit=unit), timeout=int((m.get("tests") or {}).get("timeout_s", 120)))
        try:
            init = probe.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "capctl", "version": "1"}})
            tools = probe.rpc("tools/list")["tools"]
            names = sorted(t["name"] for t in tools)
            want = sorted(t["name"] for t in m["tools"])
            # the host's own rules for a tool list (2026-11-08: a version passed its tests, then OpenCode rejected
            # its schemas at activation): an object schema with object properties for every tool
            bad_schema = [t["name"] for t in tools if not isinstance(t.get("inputSchema"), dict) or t["inputSchema"].get("type") != "object"
                          or not isinstance(t["inputSchema"].get("properties", {}), dict) or not t.get("description")]
            report["schema_ok"] = not bad_schema
            if bad_schema:
                ok = False
                report["schema_errors"] = {n: "inputSchema must be {\"type\": \"object\", \"properties\": {...}} and the tool needs a description" for n in bad_schema}
            report["tools_match"] = names == want
            report["tools"] = names
            if names != want:
                ok = False
                report["tools_diff"] = {"missing": sorted(set(want) - set(names)), "extra": sorted(set(names) - set(want))}
            for i, case in enumerate(m["tests"]["smoke"] + ([dict(m["health"], expect=m["health"].get("expect", {"isError": False}), name="health")] if m.get("health") else [])):
                t0 = time.time()
                try:
                    args_ = json.loads(json.dumps(case.get("arguments", {})).replace("{rand}", os.urandom(4).hex())
                                       .replace("{smoke}", str(ROOT / "smoke" / a.id)))
                    res = probe.rpc("tools/call", {"name": case["tool"], "arguments": args_,
                                                   "_meta": {"ai.opencode/sessionID": "capctl-test", "ai.opencode/idempotencyKey": f"smoke-{ver}-{i}-{time.time()}"}},
                                    timeout=case.get("timeout_s", 120))
                    errs = check_expect(res, case.get("expect", {"isError": False}))
                except Refused as e:
                    res, errs = {}, [f"{e.code}: {e.message}"]
                text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
                report["smoke"].append({"name": case.get("name", f"case{i}"), "tool": case["tool"], "ok": not errs, "errors": errs,
                                        "ms": int((time.time() - t0) * 1000), "text": text[:600],
                                        "structured": json.loads(json.dumps(res.get("structuredContent") or {}, default=str)[:4000] or "{}")
                                        if len(json.dumps(res.get("structuredContent") or {}, default=str)) <= 4000 else {"truncated": True}})
                ok = ok and not errs
            report["server_info"] = init.get("serverInfo")
        except Refused as e:
            ok = False
            report["error"] = {"code": e.code, "message": e.message, **e.extra}
        finally:
            report["stderr_tail"] = probe.close()
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.service"], capture_output=True)
    report["ok"] = ok
    report["finished"] = time.time()
    atomic_write_json(logs / "test-report.json", report)
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        vv = c["versions"][ver]
        vv["status"] = "tested" if ok else "failed_tests"
        vv["test"] = {"ok": ok, "report": str(logs / "test-report.json"), "at": time.time(), "source_sha256": vv["source_sha256"]}
        if not ok:
            c["failures"].append({"version": ver, "stage": "test", "at": time.time(), "summary": _summary(report)})
        save(reg, {"op": "test", "id": a.id, "version": ver, "ok": ok})
    return {"ok": ok, "id": a.id, "version": ver, "report": str(logs / "test-report.json"), **{k: report.get(k) for k in ("tools_match", "tools_diff", "unit", "smoke", "error")}}


def _summary(report):
    bits = []
    if report.get("integrity", {}).get("ok") is False:
        bits.append("package bytes changed")
    if report.get("unit") and isinstance(report["unit"], dict) and not report["unit"]["ok"]:
        bits.append("unit tests failed")
    if report.get("tools_match") is False:
        bits.append(f"tools differ {report.get('tools_diff')}")
    if report.get("schema_ok") is False:
        bits.append(f"schemas rejected by the host's rules: {sorted(report.get('schema_errors', {}))}")
    bits += [f"smoke {s['name']}: {'; '.join(s['errors'])[:200]}" for s in report.get("smoke", []) if not s["ok"]]
    if report.get("error"):
        bits.append(f"{report['error']['code']}: {report['error']['message'][:200]}")
    return "; ".join(bits)[:1000]


def server_config(c, ver):
    v = c["versions"][ver]
    m = v["manifest"]
    unit = f"opencode-capx-cap-{c['id']}-{ver.split('-')[-1][:8]}"
    return {"type": "local", "command": launch_argv(m, Path(v["dir"]), unit=unit), "codemode": False,
            "timeout": {"startup": 60000, "catalog": 30000, "execution": int((m.get("resources") or {}).get("tool_timeout_ms", 1800000))}}


def runtime_stale(v: dict) -> str | None:
    """Why a version cannot run on the runtime it was tested with (None: it can). Vendored versions carry their capkit
    and the file hashes cover it; only packages built before vendoring depend on the live copy."""
    if (Path(v["dir"]) / RUNTIME_DIR / "capkit").is_dir():
        return None
    if v.get("capkit_sha256") == tree_sha(CAPKIT):
        return None
    return "the shared runtime (capkit) changed since this version was built and tested"


def cmd_plan(a):
    """What activation needs: the exact server config, and every precondition checked again (tests passed for these
    exact bytes, approval for escalations, no tool-name collision with tools of other owners)."""
    reg = load()
    c = cap(reg, a.id)
    need(c["state"] != "quarantined" or a.force, "QUARANTINED", f"{a.id} is quarantined: {c.get('quarantine_reason')}",
         next_action="Fix and build a new version, then capability_control unquarantine.")
    if a.version and a.version not in c["versions"]:
        # "0.1.3" names the release; versions carry the content hash ("0.1.3-5d0e19aa93a6"): accept an unambiguous prefix
        hits = [x for x in c["versions"] if x.startswith(a.version + "-")]
        if len(hits) > 1:  # several builds of one release: the one that passed its tests is meant
            usable = [x for x in hits if c["versions"][x]["status"] in ("tested", "retired", "active") and not c["versions"][x].get("tripped")]
            need(len(usable) == 1, "VERSION_AMBIGUOUS", f"{a.version!r} names {len(hits)} builds of {a.id}: "
                 + ", ".join(f"{x} ({c['versions'][x]['status']})" for x in hits) + "; name one exactly")
            hits = usable
        need(len(hits) == 1, "VERSION_UNKNOWN", f"{a.version!r} is not a version of {a.id}; versions: "
             + ", ".join(f"{x} ({c['versions'][x]['status']})" for x in sorted(c["versions"], key=lambda x: c["versions"][x]["built"])))
        a.version = hits[0]
    ver = a.version or max((x for x in c["versions"] if c["versions"][x]["status"] in ("tested", "retired", "active")
                            and not c["versions"][x].get("tripped")), key=lambda x: c["versions"][x]["built"], default=None)
    need(ver and ver in c["versions"], "NO_TESTED_VERSION", "no tested version; run capability_build_test first")
    v = c["versions"][ver]
    need(v["status"] in ("tested", "retired", "active"), "NOT_TESTED", f"{ver} status is {v['status']}; it must pass its tests first")
    need(v.get("test", {}).get("source_sha256") == v["source_sha256"], "TEST_STALE", "the tests ran on other bytes")
    bad = [f for f, h in v["files"].items() if hashlib.sha256((Path(v["dir"]) / f).read_bytes()).hexdigest() != h]
    need(not bad, "PACKAGE_CHANGED", f"package files changed after build: {', '.join(bad[:5])}")
    stale = runtime_stale(v)
    need(not stale, "RUNTIME_CHANGED", stale or "", next_action="build and test again")
    t = v["tier"]
    if t["tier"] != "auto":
        ok = any(x["version"] == ver and set(x["escalations"]) >= set(t["escalations"]) for x in c.get("approvals", []))
        need(ok, "APPROVAL_REQUIRED", f"{ver} needs approval for: {', '.join(t['escalations'])}",
             next_action="capability_escalate asks the user; nothing is activated without it.")
    existing = json.loads(a.existing_tools or "[]")
    mine = {f"{a.id}_{x['name']}" for x in v["manifest"]["tools"]}
    clash = sorted(mine & {n for n in existing if not n.startswith(a.id + "_")})
    need(not clash, "TOOL_NAME_COLLISION", f"tool names already taken: {clash}")
    if c.get("pinned") and c["pinned"] != ver and not a.force:
        raise Refused("PINNED", f"{a.id} is pinned to {c['pinned']}")
    return {"ok": True, "id": a.id, "version": ver, "previous": c.get("active"), "server": a.id, "config": server_config(c, ver),
            "expected_tools": sorted(mine), "tier": t,
            **({"warning": f"{ver} was tripped by the breaker: {v['tripped']['reason'][:300]}"} if v.get("tripped") else {})}


def cmd_commit(a):
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        prev = c.get("active")
        if prev and prev in c["versions"] and prev != a.version:
            c["versions"][prev]["status"] = "retired"
        c["versions"][a.version]["status"] = "active"
        c["versions"][a.version]["activated"] = time.time()
        c["active"] = a.version
        c["state"] = "active"
        c["consecutive_failures"] = 0
        evidence = json.loads(a.evidence or "{}")
        save(reg, {"op": "activate", "id": a.id, "version": a.version, "previous": prev, "evidence": evidence})
    return {"ok": True, "id": a.id, "active": a.version, "previous": prev}


def cmd_fail(a):
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        if a.version in c["versions"]:
            c["versions"][a.version]["status"] = "failed_activation"
        c["failures"].append({"version": a.version, "stage": a.stage or "activation", "at": time.time(), "summary": a.reason[:1000]})
        save(reg, {"op": "activation_failed", "id": a.id, "version": a.version, "reason": a.reason[:500]})
    return {"ok": True}


def cmd_control(a):
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        op = a.op
        out = {"ok": True, "id": a.id, "op": op}
        if op == "disable":
            c["state"] = "disabled"
        elif op == "enable":
            need(c.get("active"), "NO_ACTIVE", "nothing to enable; activate a version")
            c["state"] = "active"
            c.pop("needs_approval", None)  # the note a kernel up to 0.1.7 left with state "needs_approval"
        elif op == "quarantine":
            c["state"] = "quarantined"
            c["quarantine_reason"] = a.reason or "manual"
        elif op == "unquarantine":
            c["state"] = "active" if c.get("active") else "built"
            c.pop("quarantine_reason", None)
            c["consecutive_failures"] = 0
        elif op == "pin":
            need(a.version in c["versions"], "VERSION_UNKNOWN", a.version or "")
            c["pinned"] = a.version
        elif op == "unpin":
            c["pinned"] = None
        elif op == "trip":
            # the breaker saw this version fail in use: automation (rollback targets, "latest tested") never picks it
            # again; naming it explicitly still works, with the record shown (the cause may have been the environment)
            need(a.version in c["versions"], "VERSION_UNKNOWN", a.version or "")
            c["versions"][a.version]["tripped"] = {"at": time.time(), "reason": (a.reason or "")[:500]}
        elif op == "resume_target":
            # what enable/unquarantine should run: the newest version that can run as tested and has not failed in use;
            # else the current one (the cause may have been outside it, e.g. a read-only directory), with its record
            ok = [x for x, v in c["versions"].items() if v["status"] in ("tested", "retired", "active") and not runtime_stale(v)]
            fresh = sorted((x for x in ok if not c["versions"][x].get("tripped")), key=lambda x: c["versions"][x]["built"], reverse=True)
            target = a.version or (fresh[0] if fresh else (c.get("active") if c.get("active") in ok else None))
            need(target, "NO_RUNNABLE_VERSION", "no version can run as tested; build and test one (capability_build_test)")
            tv = c["versions"][target]
            return {"ok": True, "id": a.id, "target": target, "state": c["state"], "reason": c.get("quarantine_reason"),
                    **({"warning": f"{target} was tripped by the breaker: {tv['tripped']['reason'][:300]}"} if tv.get("tripped") else {})}
        elif op == "rollback_target":
            # the newest version that was active before and can still be activated as tested (a breaker rollback to a
            # version the plan then refuses would only waste the one automatic attempt)
            older = [x for x in c["versions"] if x != c.get("active") and c["versions"][x]["status"] in ("retired", "tested")]
            unusable = {x: runtime_stale(c["versions"][x]) or (c["versions"][x].get("tripped") and "tripped by the breaker: "
                                                               + c["versions"][x]["tripped"]["reason"][:120]) for x in older}
            cands = sorted((x for x in older if not unusable[x]), key=lambda x: c["versions"][x].get("activated") or 0, reverse=True)
            need(a.version or cands, "NO_ROLLBACK_TARGET", "no earlier version that can run as tested"
                 + (f" ({len(unusable)} older: {'; '.join(f'{x}: {r}' for x, r in unusable.items() if r)[:300]})" if older else ""))
            return {"ok": True, "id": a.id, "target": a.version or cands[0]}
        else:
            raise Refused("OP_UNKNOWN", op)
        save(reg, {"op": op, "id": a.id, "version": a.version, "reason": a.reason})
        out["state"] = c["state"]
        return out


def cmd_record(a):
    """failure / fix / lesson / approval records, each tied to a version (and a commit and trace call when known)."""
    rec = json.loads(a.record)
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        kind = rec.pop("kind")
        rec["at"] = time.time()
        key = {"failure": "failures", "fix": "fixes", "lesson": "lessons", "approval": "approvals"}[kind]
        if kind == "failure":
            msg, code = str(rec.get("message") or ""), rec.get("code")
            rec.setdefault("summary", (msg if code and msg.startswith(code) else ": ".join(str(x) for x in (code, msg) if x))[:300] or None)
            c["consecutive_failures"] = c.get("consecutive_failures", 0) + 1
            c["failures"] = (c["failures"] + [rec])[-200:]
        else:
            if kind == "approval":
                rec["escalations"] = rec.get("escalations", [])
            c[key] = (c.get(key, []) + [rec])[-200:]
            if kind == "fix":
                c["consecutive_failures"] = 0
        if kind == "success":
            c["consecutive_failures"] = 0
        save(reg, {"op": "record", "id": a.id, "kind": kind, "record": rec})
        return {"ok": True, "kind": kind, "consecutive_failures": c.get("consecutive_failures", 0)}


def cmd_success(a):
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, a.id)
        if c.get("consecutive_failures"):
            c["consecutive_failures"] = 0
            save(reg, {"op": "success", "id": a.id})
    return {"ok": True}


def cmd_inspect(a):
    reg = load()
    ids = [a.id] if a.id else sorted(reg["capabilities"])
    out = []
    for cid in ids:
        c = cap(reg, cid)
        vers = {k: {kk: v.get(kk) for kk in ("status", "built", "activated", "tier", "git", "git_dirty", "source_sha256", "dir", "test", "tripped")}
                for k, v in c["versions"].items()}
        act = c["versions"].get(c.get("active") or "", {})
        # what `desired` would answer for it now; a state "needs_approval" written by a kernel up to 0.1.7 keeps its note
        gap = approval_gap(c) if c.get("state") == "active" and c.get("active") in c["versions"] else c.get("needs_approval")
        out.append({"id": cid, "state": c["state"], "active": c.get("active"), "pinned": c.get("pinned"), "draft": c.get("draft"),
                    **({"withheld": gap} if gap else {}),
                    "description": c.get("description") or (act.get("manifest") or {}).get("description"),
                    "tools": [t["name"] for t in (act.get("manifest") or {}).get("tools", [])],
                    "permissions": (act.get("manifest") or {}).get("permissions"), "side_effects": (act.get("manifest") or {}).get("side_effects"),
                    "versions": vers, "consecutive_failures": c.get("consecutive_failures", 0),
                    "last_failures": c["failures"][-5:], "fixes": c.get("fixes", [])[-5:], "lessons": c.get("lessons", [])[-10:],
                    "quarantine_reason": c.get("quarantine_reason"),
                    "reload": "hot (MCP server swap, no OpenCode restart)"})
    return {"ok": True, "registry": str(reg_path()), "ledger": Ledger(ROOT / "events.jsonl").verify(), "capabilities": out}


def approval_gap(c: dict) -> dict | None:
    """What keeps an active capability from being served now, or None. The rules apply to what is already active too:
    it is classified again with today's checks, and escalations need an approval recorded for that version."""
    v = c["versions"][c["active"]]
    t = tier(v["manifest"], code_findings(Path(v["dir"])))
    if t["tier"] == "auto" or any(x["version"] == c["active"] and set(x["escalations"]) >= set(t["escalations"])
                                  for x in c.get("approvals", [])):
        return None
    return {"version": c["active"], "needs_approval_for": t["escalations"], "findings": t.get("code_exec_findings")}


def cmd_desired(a):
    """The servers the plugin should register now: active, not disabled or quarantined, with their configs.

    This is a question, and it changes nothing. Until 0.1.7 it wrote state "needs_approval" for every capability it
    withheld; asked from the wrong place once (see account_home), that took gimp out of production. A withheld
    capability is in the answer and in `inspect`, and it is served again as soon as an approval covers it."""
    reg = load()
    out, withheld = {}, {}
    for cid, c in reg["capabilities"].items():
        if c.get("state") == "active" and c.get("active") in c["versions"]:
            gap = approval_gap(c)
            if gap:
                withheld[cid] = gap
                continue
            v = c["versions"][c["active"]]
            out[cid] = {"version": c["active"], "config": server_config(c, c["active"]),
                        "expected_tools": sorted(f"{cid}_{t['name']}" for t in v["manifest"]["tools"])}
    return {"ok": True, "servers": out, "withheld": withheld}


def cmd_register(a):
    """Register an existing package directory (first-party capabilities such as gimp and kdenlive) as a draft source."""
    src = Path(a.source).resolve()
    m = read_json(src / "capability.json")
    need(m, "NO_MANIFEST", f"{src}/capability.json missing")
    with file_lock(ROOT / "registry.lock"):
        reg = load()
        c = cap(reg, m["id"], create=True)
        c["draft"] = str(src)
        c["description"] = m.get("description")
        save(reg, {"op": "register", "id": m["id"], "source": str(src)})
    return {"ok": True, "id": m["id"], "draft": str(src)}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scaffold"); s.add_argument("--id", required=True); s.add_argument("--spec", required=True); s.add_argument("--force", action="store_true")
    s = sub.add_parser("register"); s.add_argument("--source", required=True)
    s = sub.add_parser("build"); s.add_argument("--id", required=True); s.add_argument("--source")
    s = sub.add_parser("test"); s.add_argument("--id", required=True); s.add_argument("--version")
    s = sub.add_parser("plan"); s.add_argument("--id", required=True); s.add_argument("--version"); s.add_argument("--existing-tools"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("commit"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--evidence")
    s = sub.add_parser("fail"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--reason", required=True); s.add_argument("--stage")
    s = sub.add_parser("control"); s.add_argument("--id", required=True); s.add_argument("--op", required=True); s.add_argument("--version"); s.add_argument("--reason")
    s = sub.add_parser("record"); s.add_argument("--id", required=True); s.add_argument("--record", required=True)
    s = sub.add_parser("success"); s.add_argument("--id", required=True)
    s = sub.add_parser("inspect"); s.add_argument("--id")
    sub.add_parser("desired")
    a = ap.parse_args()
    try:
        need(HOME_PROBLEM is None, "ACCOUNT_HOME_UNKNOWN",
             f"{HOME_PROBLEM}. Every folder under ~ would be judged against the wrong home, so nothing was read or changed.",
             next_action="Run it as the account that owns the registry. Inside a user namespace, keep the uid: "
                         "unshare --user --map-user=$(id -u) --map-group=$(id -g) …")
        ROOT.mkdir(parents=True, exist_ok=True)
        out = globals()["cmd_" + a.cmd](a)
        print(json.dumps(out, ensure_ascii=False, default=str))
        return 0 if out.get("ok", True) else 1
    except Refused as e:
        print(json.dumps({"ok": False, "error": {"code": e.code, "message": e.message}, **e.extra}, ensure_ascii=False, default=str))
        return 1


if __name__ == "__main__":
    sys.exit(main())
