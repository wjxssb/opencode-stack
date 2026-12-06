"""Native owner/session binding and owned per-Location process lifecycle.

The transport is local stdio on the remote machine. There is no request to the
local workstation's graph, registry, most recent repo, or credentials.
"""
import hashlib
import fcntl
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import signal
import stat
import subprocess
import threading
import time
import urllib.request

ACTIVE = None
MAXIMUM = 8 * 1024 * 1024

def private_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > MAXIMUM:
            raise RuntimeError("CIP_PRIVATE_RECORD_INVALID")
        chunks = []
        size = 0
        while True:
            data = os.read(fd, min(65536, MAXIMUM + 1 - size))
            if not data:
                break
            size += len(data)
            if size > MAXIMUM:
                raise RuntimeError("CIP_PRIVATE_RECORD_TOO_LARGE")
            chunks.append(data)
        after = os.fstat(fd)
        if (info.st_ino, info.st_size, info.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError("CIP_PRIVATE_RECORD_CHANGED")
        return json.loads(b"".join(chunks))
    finally:
        os.close(fd)

def stable_owner(owner):
    db = owner["database"]
    return {"owner_id": owner["owner_id"], "epoch": owner["epoch"]["id"], "process": owner["process"],
            "database": {key: db.get(key) for key in ("kind", "path", "dev", "ino", "instance_id")}}

def json_request(url, headers, payload=None):
    req = urllib.request.Request(url, data=None if payload is None else json.dumps(payload).encode(),
                                 headers={**headers, "Content-Type": "application/json"})
    # Loopback credentials must never follow a redirect to another endpoint.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=10) as response:
        data = response.read(MAXIMUM + 1)
        if len(data) > MAXIMUM:
            raise RuntimeError("CIP_RESPONSE_TOO_LARGE")
        return json.loads(data)

class OwnerBinding:
    def __init__(self, binding_file):
        import base64
        from urllib.parse import urlsplit
        self.config = private_json(binding_file)
        if self.config.get("schema") != "opencode.cip.owner-binding/v1":
            raise RuntimeError("CIP_BINDING_SCHEMA_REQUIRED")
        self.expected = self.config["owner"]
        self.allowed = [Path(value) for value in self.config.get("authorizedRoots", [self.config["allowedRoot"]])]
        self.directory_policy = self.config.get("directoryPolicy", "roots")
        if self.directory_policy not in {"roots", "native-location"}:
            raise RuntimeError("CIP_DIRECTORY_POLICY_INVALID")
        self.directory = Path.cwd().resolve()
        if not self.allowed or len(self.allowed) > 16 or any(not value.is_absolute() or value.resolve() != value or value == Path("/") for value in self.allowed) or self.directory_policy == "roots" and not any(self.directory.is_relative_to(value) for value in self.allowed):
            raise RuntimeError("CIP_LOCATION_OUTSIDE_OWNER")
        self.registration = self.config["registrationFile"]
        reg = private_json(self.registration)
        url = urlsplit(reg["url"])
        if url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or not url.port or url.path not in {"", "/"} or url.query or url.fragment or url.username:
            raise RuntimeError("CIP_NATIVE_LOOPBACK_REQUIRED")
        self.native = reg["url"].rstrip("/")
        self.headers = {"Authorization": "Basic " + base64.b64encode(("opencode:" + reg["password"]).encode()).decode()}
        self.verify()
        self.project = self.directory
        git = subprocess.run(["/usr/bin/git", "-C", str(self.directory), "rev-parse", "--show-toplevel"], capture_output=True,
                             env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}, timeout=5)
        if git.returncode == 0:
            self.project = Path(git.stdout.decode().strip()).resolve()
        # HOME may contain unrelated repositories, release payloads and large
        # caches. Only the real UID's non-Git home defers implicit indexing;
        # HOME supplied by an environment or a tool argument is not authority.
        self.automatic_index = git.returncode == 0 or self.project != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        if self.directory_policy == "native-location":
            self.verify_scope(self.project)
        elif not any(self.project.is_relative_to(value) for value in self.allowed):
            raise RuntimeError("CIP_PROJECT_OUTSIDE_OWNER")
        state = Path(self.config["stateRoot"])
        if not state.is_absolute() or state.resolve() != state:
            raise RuntimeError("CIP_STATE_NOT_CANONICAL")
        self.root = state / self.expected["owner_id"] / hashlib.sha256(str(self.directory).encode()).hexdigest()
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.root.resolve() != self.root or self.root.stat().st_mode & 0o077:
            raise RuntimeError("CIP_STATE_NOT_PRIVATE")
        self.child = None
        self.lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.daemon = None
        self.closed = False
        self.location_lock = None

    def verify(self, session_id=None):
        from urllib.parse import quote
        actual = json_request(self.native + "/api/experimental/owner/identity", self.headers)
        if stable_owner(actual) != stable_owner(self.expected):
            raise RuntimeError("CIP_NATIVE_OWNER_CHANGED")
        if self.directory_policy == "native-location":
            self.verify_scope(self.directory)
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.startswith("ses_") or len(session_id) > 132:
                raise RuntimeError("CIP_NATIVE_SESSION_REQUIRED")
            session = json_request(self.native + "/api/experimental/owner/session/" + quote(session_id, safe=""), self.headers,
                                   {"owner_id": actual["owner_id"], "epoch_id": actual["epoch"]["id"], "directory": str(self.directory),
                                    "operation": {"type": "inspect"}})["data"]
            if session["id"] != session_id or session["location"]["directory"] != str(self.directory) or session["time"].get("archived"):
                raise RuntimeError("CIP_SESSION_DIRECTORY_CHANGED")

    def verify_scope(self, directory):
        directory = Path(directory)
        if not directory.is_absolute() or directory.resolve() != directory:
            raise RuntimeError("CIP_NATIVE_SCOPE_DIRECTORY_CHANGED")
        actual = json_request(self.native + "/api/experimental/owner/scope", self.headers,
                              {"owner_id": self.expected["owner_id"], "epoch_id": self.expected["epoch"]["id"],
                               "directory": str(directory)})
        scope = actual.get("scope", {})
        if (actual.get("schema") != "opencode-owner-scope/v1" or actual.get("directory") != str(directory)
                or stable_owner(actual.get("owner", {})) != stable_owner(self.expected) or not isinstance(actual.get("project_id"), str) or not actual["project_id"]
                or not {"account_id", "project_id", "workspace_id", "repo_id", "branch", "worktree_id", "trust_domain"}.issubset(scope)
                or any(not isinstance(scope.get(key), str) or not scope[key] for key in
                       ("account_id", "project_id", "workspace_id", "worktree_id", "trust_domain"))
                or any(scope.get(key) is not None and not isinstance(scope[key], str) for key in ("repo_id", "branch"))):
            raise RuntimeError("CIP_NATIVE_SCOPE_CHANGED")
        return actual

    def prepare(self, session_id, arguments):
        if session_id is None:
            raise RuntimeError("CIP_NATIVE_SESSION_REQUIRED")
        self.verify(session_id)
        want = arguments.get("repo")
        if want and want not in {str(self.project), self.project.name}:
            raise RuntimeError("CIP_UNRELATED_REPOSITORY_REFUSED")
        self.start()
        args = {**arguments, "repo": str(self.project)}
        os.environ["CGCI_NATIVE_SESSION_ID"] = session_id
        return args

    def repository_registration(self):
        return {"path": str(self.project), "index": self.automatic_index,
                "defer_home_index": not self.automatic_index}

    def start(self):
        with self.lock:
            if self.closed:
                raise RuntimeError("CIP_OWNER_CLOSED")
            if self.child is not None:
                if self.child.poll() is not None:
                    raise RuntimeError("CIP_OWNED_DAEMON_LOST")
                return
            from cgci import APPLIANCE_ROOT
            root = Path(APPLIANCE_ROOT)
            descriptor = os.open(self.root / "owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                os.close(descriptor)
                raise RuntimeError("CIP_LOCATION_LOCK_INVALID")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                raise RuntimeError("CIP_LOCATION_ALREADY_OWNED")
            self.location_lock = descriptor
            for name in ("home", "cache", "logs", "run"):
                (self.root / name).mkdir(mode=0o700, exist_ok=True)
            endpoint = self.root / "run" / (secrets.token_hex(8) + ".json")
            socket_root = Path("/tmp") / ("opencode-cip-" + str(os.getuid()))
            socket_root.mkdir(mode=0o700, exist_ok=True)
            if socket_root.resolve() != socket_root or socket_root.stat().st_uid != os.getuid() or socket_root.stat().st_mode & 0o077:
                raise RuntimeError("CIP_SOCKET_ROOT_INVALID")
            # Unique generation; stale state cannot become a new worker's UDS.
            uds = socket_root / (secrets.token_hex(16) + ".sock")
            release = Path(os.environ["OPENCODE_RELEASE"])
            env = {"PATH": str(root / "tools/bin") + ":" + str(release / "toolchain/bin") + ":/usr/bin:/bin",
                   "HOME": str(self.root / "home"), "LANG": "C.UTF-8", "OPENCODE_RELEASE": str(release),
                   "CGCI_STATE_DIR": str(self.root), "CGCI_PROJECT_DIRECTORY": str(self.project), "CGCI_NATIVE_DIRECTORY": str(self.directory),
                   "CGCI_API_TOKEN": self.token, "CGCI_ENDPOINT_FILE": str(endpoint), "CGCI_PARENT_PID": str(os.getpid()), "CGCI_LOCK_FD": str(descriptor), "CGC_RUNTIME_DB_TYPE": "falkordb",
                   "SCIP_INDEXER": "true", "SCIP_LANGUAGES": "python,typescript,javascript,cpp,c", "SCIP_LOCAL_INDEXER_TIMEOUT_SECONDS": "3600", "CGCI_ALLOW_DOCKER_INDEXER": "0",
                   "FALKORDB_PATH": str(self.root / "graph.rdb"), "FALKORDB_SOCKET_PATH": str(uds), "FALKORDB_PORT": "0",
                   "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_CONFIG_HOME": str(self.root / "home/.config"),
                   "PYTHONDONTWRITEBYTECODE": "1"}
            # bin/python invokes the fixed portable loader with --library-path.
            # Exporting its libc directory instead breaks the host /bin/sh on
            # Debian before that wrapper can select the matching interpreter.
            cache = self.root / "cache/tree-sitter-language-pack"
            if not cache.exists():
                shutil.copytree(root / "parser-cache", cache)
            env["CGCI_PARSER_CACHE"] = str(cache)
            for key in ("memoryBridgeURL", "memoryBridgeTokenFile"):
                if key in self.config:
                    env[{"memoryBridgeURL": "CGCI_MEMORY_URL", "memoryBridgeTokenFile": "CGCI_MEMORY_TOKEN_FILE"}[key]] = self.config[key]
            log = (self.root / "logs/daemon.log").open("ab")
            os.chmod(log.name, 0o600)
            self.child = subprocess.Popen([str(root / "bin/python"), str(root / "owner_daemon.py")], cwd=self.directory,
                                          env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, pass_fds=(descriptor,))
            log.close()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if self.child.poll() is not None:
                    raise RuntimeError("CIP_DAEMON_START_FAILED")
                if endpoint.exists():
                    record = private_json(endpoint)
                    if record["pid"] != self.child.pid:
                        raise RuntimeError("CIP_ENDPOINT_PROCESS_CHANGED")
                    self.daemon = "http://127.0.0.1:" + str(record["port"])
                    try:
                        json_request(self.daemon + "/health", {"Authorization": "Bearer " + self.token})
                        break
                    except Exception:
                        pass
                time.sleep(0.05)
            else:
                raise RuntimeError("CIP_DAEMON_READINESS_TIMEOUT")
            from cgci import mcp_server
            mcp_server.DAEMON = self.daemon
            os.environ["CGCI_API_TOKEN"] = self.token
            registered = json_request(self.daemon + "/repos", {"Authorization": "Bearer " + self.token})
            if any(Path(rec["path"]).resolve() != self.project for rec in registered):
                raise RuntimeError("CIP_UNRELATED_REGISTRY_REFUSED")
            if not registered:
                json_request(self.daemon + "/repos/add", {"Authorization": "Bearer " + self.token}, self.repository_registration())

    def close(self):
        with self.lock:
            self.closed = True
            if self.child is None:
                if self.location_lock is not None:
                    os.close(self.location_lock); self.location_lock = None
                return
            if self.child.poll() is None:
                os.killpg(self.child.pid, signal.SIGTERM)
                try:
                    self.child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(self.child.pid, signal.SIGKILL)
                    self.child.wait(timeout=5)
            # Completion is not declared by a timeout; all live owned group
            # members must have actually exited before this close succeeds.
            for record in Path("/proc").glob("[0-9]*/stat"):
                try:
                    fields = record.read_text().rsplit(") ", 1)[1].split()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if int(fields[2]) == self.child.pid and fields[0] != "Z":
                    raise RuntimeError("CIP_OWNED_PROCESS_DRAIN_NOT_PROVEN")
            if self.location_lock is not None:
                os.close(self.location_lock); self.location_lock = None
