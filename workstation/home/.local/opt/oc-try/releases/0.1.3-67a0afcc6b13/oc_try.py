#!/usr/bin/env python3
"""oc-try: apply an OpenCode config or plugin change with a way back.

  check   load the candidate on a scratch server (private directories, live ELF); changes nothing live
  apply   pre-flight, pre-image, atomic write, live check, and a guard that puts the pre-image back
          unless `keep` confirms the change before the deadline
  keep    confirm a change        back    put the pre-image back now        status  list changes

Never prints config contents: only hashes, plugin directories and statuses. Standard library only.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
GLOBAL_CONFIG_DIR = os.path.join(HOME, ".config/opencode")
DEFAULT_LIVE = os.path.join(GLOBAL_CONFIG_DIR, "opencode.jsonc")
DEFAULT_STATE = os.path.join(HOME, ".local/state/oc-try")
SERVICE_FILE = os.path.join(HOME, ".local/state/opencode/service.json")
LAUNCHER = os.path.join(HOME, ".local/bin/opencode")
LOG_BAD = ("skipped malformed recognized value", "rejected malformed JSON", "failed to load plugin",
           "failed to restore plugin", "disabled plugin after transform failure", "failed to reload plugins",
           "Skipping invalid tool registration")
GUARD_THREADS = []  # in-process guards (OC_TRY_GUARD=inprocess), so a test can join them


class Refuse(Exception):
    """Nothing was changed; the message says why."""


class Conflict(Refuse):
    """The file no longer holds what oc-try last saw."""


# ---------------------------------------------------------------- JSONC

def _skip_string(t, i):
    j = i + 1
    while j < len(t) and t[j] != "\n":
        if t[j] == "\\":
            j += 2
        elif t[j] == '"':
            return j + 1
        else:
            j += 1
    raise Refuse("not valid JSONC: unterminated string")


def _is_comment(t, i):
    return t.startswith("//", i) or t.startswith("/*", i)


def _comment_end(t, i):
    if t.startswith("//", i):
        j = t.find("\n", i)
        return len(t) if j < 0 else j
    j = t.find("*/", i + 2)
    if j < 0:
        raise Refuse("not valid JSONC: unterminated comment")
    return j + 2


def _skip_blank(t, i):
    """Index of the first character at or after i that is neither whitespace nor comment."""
    while i < len(t):
        if t[i] in " \t\r\n":
            i += 1
        elif _is_comment(t, i):
            i = _comment_end(t, i)
        else:
            break
    return i


def blank_jsonc(t):
    """The same text, same length, with comments and trailing commas (outside strings) turned into spaces."""
    out, i, last = list(t), 0, ""  # last: the previous character that is neither whitespace nor comment
    while i < len(t):
        if t[i] == '"':
            i, last = _skip_string(t, i), '"'
        elif _is_comment(t, i):
            j = _comment_end(t, i)
            for k in range(i, j):
                if out[k] not in "\r\n":
                    out[k] = " "
            i = j
        else:
            if t[i] == "," and last not in ("", "{", "[", ","):
                j = _skip_blank(t, i + 1)
                if j < len(t) and t[j] in "}]":
                    out[i] = " "
            if t[i] not in " \t\r\n":
                last = t[i]
            i += 1
    return "".join(out)


def parse_jsonc(t):
    try:
        return json.loads(blank_jsonc(t))
    except json.JSONDecodeError as e:
        raise Refuse("not valid JSONC: %s at line %d column %d" % (e.msg, e.lineno, e.colno))


def _value_end(t, i):
    """Index just after the value that starts at t[i] (in the original text, comments included)."""
    if t[i:i + 1] == '"':
        return _skip_string(t, i)
    if t[i:i + 1] in ("{", "["):
        depth = 0
        while i < len(t):
            if t[i] == '"':
                i = _skip_string(t, i)
                continue
            if _is_comment(t, i):
                i = _comment_end(t, i)
                continue
            if t[i] in "{[":
                depth += 1
            elif t[i] in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise Refuse("not valid JSONC: unbalanced brackets")
    j = i
    while j < len(t) and t[j] not in ",]}/ \t\r\n":
        j += 1
    if j == i:
        raise Refuse("not valid JSONC: value expected")
    return j


def _members(t, i):
    """t[i] is '{': [(key, value_start, value_end)] for each member."""
    found, i = [], _skip_blank(t, i + 1)
    while i < len(t) and t[i] != "}":
        if t[i] != '"':
            raise Refuse("not valid JSONC: key expected")
        e = _skip_string(t, i)
        key = json.loads(t[i:e])
        i = _skip_blank(t, e)
        if t[i:i + 1] != ":":
            raise Refuse("not valid JSONC: ':' expected")
        start = _skip_blank(t, i + 1)
        end = _value_end(t, start)
        found.append((key, start, end))
        i = _skip_blank(t, end)
        if t[i:i + 1] == ",":
            i = _skip_blank(t, i + 1)
    return found


def plugins_span(t):
    """(index of '[', index of ']', [(start, end) of each element]) of the top-level plugins array."""
    i = _skip_blank(t, 0)
    if t[i:i + 1] != "{":
        raise Refuse("cannot edit: the config is not an object")
    hits = [(s, e) for key, s, e in _members(t, i) if key == "plugins"]
    if len(hits) != 1 or t[hits[0][0]] != "[":
        raise Refuse('cannot edit: need exactly one top-level "plugins" array, found %d' % len(hits))
    start = hits[0][0]
    spans, i = [], _skip_blank(t, start + 1)
    while i < len(t) and t[i] != "]":
        e = _value_end(t, i)
        spans.append((i, e))
        i = _skip_blank(t, e)
        if t[i:i + 1] == ",":
            i = _skip_blank(t, i + 1)
    return start, i, spans


def pkg(entry):
    return entry if isinstance(entry, str) else entry.get("package") if isinstance(entry, dict) else None


def edit_plugins(text, add=None, remove=None, replace=None):
    """Add, remove or re-point exactly one element of `plugins` in the original text; everything else stays."""
    doc = parse_jsonc(text)
    start, close, spans = plugins_span(text)
    plugins = doc["plugins"]
    if len(spans) != len(plugins):
        raise Refuse("cannot edit: the plugins array could not be located unambiguously")
    pkgs = [pkg(e) for e in plugins]
    want = json.loads(json.dumps(doc))

    def only(d):
        at = [i for i, p in enumerate(pkgs) if p == d]
        if len(at) != 1:
            raise Refuse("%s is in the plugin list %d times; need exactly once" % (d, len(at)))
        return at[0]

    if add:
        if add in pkgs:
            raise Refuse("%s is already in the plugin list" % add)
        new = '{ "package": %s }' % json.dumps(add, ensure_ascii=False)
        want["plugins"].append({"package": add})
        if not spans:
            if text[start + 1:close].strip():
                raise Refuse("cannot edit: the empty plugins array holds comments")
            out = text[:start + 1] + new + text[close:]
        else:
            s, e = spans[-1]
            comma = "," in blank_jsonc(text[e:close])
            q = close
            while text[q - 1] in " \t\r\n":
                q -= 1
            line = text.rfind("\n", 0, s) + 1
            own_line = not text[line:s].strip() and "\n" in text[start:close]
            sep = "\n" + text[line:s] if own_line else " "
            out = text[:e] + ("" if comma else ",") + text[e:q] + sep + new + ("," if comma else "") + text[q:]
    elif replace:
        old, new_dir = replace
        at = only(old)
        if new_dir in pkgs:
            raise Refuse("%s is already in the plugin list" % new_dir)
        s, e = spans[at]
        if text[s] != '"':
            hits = [(vs, ve) for key, vs, ve in _members(text, s) if key == "package"]
            if len(hits) != 1:
                raise Refuse("cannot edit: the entry of %s has no single package key" % old)
            s, e = hits[0]
        out = text[:s] + json.dumps(new_dir, ensure_ascii=False) + text[e:]
        want["plugins"][at] = new_dir if isinstance(plugins[at], str) else dict(plugins[at], package=new_dir)
    else:
        at = only(remove)
        s, e = spans[at]
        del want["plugins"][at]
        j = e
        while text[j] in " \t":
            j += 1
        before = None  # index of the comma before the element, when that is the one to drop
        if text[j] == ",":
            e = j + 1
        elif at > 0:
            c = s
            while text[c - 1] in " \t\r\n":
                c -= 1
            if text[c - 1] != ",":
                raise Refuse("cannot remove unambiguously: a comment sits between the entry and the comma before it")
            before = c - 1
        line, nl = text.rfind("\n", 0, s) + 1, text.find("\n", e)
        if not text[line:s].strip() and nl >= 0 and not text[e:nl].strip():
            out = text[:line] + text[nl + 1:]
            if before is not None:
                out = out[:before] + out[before + 1:]
        else:
            while text[e:e + 1] in (" ", "\t"):
                e += 1
            out = text[:s if before is None else before] + text[e:]
    if parse_jsonc(out) != want:
        raise Refuse("cannot edit: the edited text does not hold the intended plugin list")
    return out


def shape_problems(doc):
    """(problems, plugin directories that do not exist) for a parsed config."""
    if not isinstance(doc, dict):
        return ["the config is not an object"], []
    problems, missing = [], []
    plugins = doc.get("plugins", [])
    if not isinstance(plugins, list):
        problems.append("plugins is not an array")
        plugins = []
    for i, e in enumerate(plugins):
        if not (isinstance(e, str) or isinstance(e, dict) and isinstance(e.get("package"), str)
                and isinstance(e.get("options", {}), dict)):
            problems.append("plugins[%d] is neither a string nor {package, options}" % i)
        elif pkg(e).startswith("/") and not os.path.isdir(pkg(e)):
            missing.append(pkg(e))
    mcp = doc.get("mcp", {})
    servers = mcp.get("servers", {}) if isinstance(mcp, dict) else None
    if not isinstance(servers, dict):
        problems.append("mcp is not an object with an optional servers object")
        servers = {}
    for name, s in servers.items():
        local = isinstance(s, dict) and s.get("type") == "local" and isinstance(s.get("command"), list) \
            and s["command"] and all(isinstance(x, str) for x in s["command"])
        remote = isinstance(s, dict) and s.get("type") == "remote" and isinstance(s.get("url"), str)
        if not (local or remote):
            problems.append("mcp.servers.%s is neither local {command: [...]} nor remote {url}" % name)
    return problems + ["plugin directory does not exist: " + d for d in missing], missing


# ---------------------------------------------------------------- files and records

def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise Refuse("cannot read %s: %s" % (path, e.strerror))


def atomic_write(target, data, mode):
    """Temp file beside the target, same mode, fsync, rename."""
    folder = os.path.dirname(target)
    fd, tmp = tempfile.mkstemp(prefix=".oc-try-", dir=folder)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    dfd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def guarded_write(target, expect_sha, data):
    """Write only if the file still holds what was read; the mode is kept."""
    if sha(read_bytes(target)) != expect_sha:
        raise Conflict("%s changed since oc-try read it; nothing written" % target)
    atomic_write(target, data, stat.S_IMODE(os.stat(target).st_mode))


@contextlib.contextmanager
def locked(state_dir):
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(state_dir, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def change_dir(state_dir, change_id):
    if not change_id or os.sep in change_id or change_id.startswith("."):
        raise Refuse("not a change id: %r" % change_id)
    return os.path.join(state_dir, change_id)


def load(state_dir, change_id):
    try:
        with open(os.path.join(change_dir(state_dir, change_id), "apply.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        raise Refuse("no change %s under %s" % (change_id, state_dir))


def save(state_dir, rec, event=None, **fields):
    rec.update(fields)
    if event:
        rec["events"].append(dict(event, at=iso(time.time())))
    atomic_write(os.path.join(change_dir(state_dir, rec["id"]), "apply.json"),
                 json.dumps(rec, indent=1, ensure_ascii=False).encode(), 0o600)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))


def put_back(state_dir, rec):
    """'reverted', 'already' (the file holds the pre-image) or 'conflict' (it holds something else: untouched)."""
    try:
        pre = read_bytes(os.path.join(change_dir(state_dir, rec["id"]), "preimage"))
        current = sha(read_bytes(rec["live_config"]))
    except Refuse:
        return "conflict"
    if sha(pre) != rec["preimage_sha256"]:
        return "conflict"
    if current == rec["preimage_sha256"]:
        return "already"
    if current != rec["postimage_sha256"]:
        return "conflict"
    atomic_write(rec["live_config"], pre, int(rec["mode"], 8))
    return "reverted"


def settle(state_dir, rec, by, why=None):
    """Put the pre-image back under the hash condition and record the outcome. Call with the lock held."""
    outcome = put_back(state_dir, rec)
    event = {"by": by, "outcome": outcome}
    if why:
        event["why"] = why
    if outcome == "conflict":
        event["note"] = "the file holds neither the applied content nor the pre-image; left untouched"
    save(state_dir, rec, event, state="conflict" if outcome == "conflict" else "reverted")
    return outcome


# ---------------------------------------------------------------- live API

class Api:
    """GET against an OpenCode server. The server answers per location (a directory): a request names one with
    the query parameter location[directory]; without it the server uses its own working directory."""

    def __init__(self, url, password, location=None):
        self.url = url.rstrip("/")
        self.query = "?" + urllib.parse.urlencode({"location[directory]": location}) if location else ""
        self.auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path, timeout=10):
        request = urllib.request.Request(self.url + path + self.query, headers={"authorization": self.auth})
        with self.opener.open(request, timeout=timeout) as response:
            body = json.loads(response.read() or b"null")
        return body["data"] if isinstance(body, dict) and "data" in body else body


def target_location(live_config, explicit=None):
    """The directory whose location on the live service reads this config; None: every location (the global one)."""
    if explicit:
        return os.path.abspath(explicit)
    path = os.path.abspath(live_config)
    if any(under(p, d) for p in (path, os.path.realpath(path))
           for d in (GLOBAL_CONFIG_DIR, os.path.realpath(GLOBAL_CONFIG_DIR))):
        return None
    folder, name = os.path.split(path)
    if name not in ("opencode.json", "opencode.jsonc"):
        raise Refuse("cannot tell which location of the live service reads %s; pass --location DIR" % path)
    return os.path.dirname(folder) if os.path.basename(folder) == ".opencode" else folder


def live_api(args, location=None):
    if args.api:
        return Api(args.api, os.environ.get("OC_TRY_API_PASSWORD", ""), location)
    try:
        with open(SERVICE_FILE) as f:
            record = json.load(f)
        url = record.get("url") or "http://%s:%s" % (record.get("hostname", "127.0.0.1"), record["port"])
        return Api(url, record["password"], location)
    except (OSError, ValueError, KeyError):
        raise Refuse("cannot find the live service in %s; pass --api" % SERVICE_FILE)


def live_state(api):
    """({plugin key: (status, error)}, {mcp server: status}); a local plugin's key is its entry file."""
    plugins = {}
    for p in api.get("/api/plugin"):
        source, state = p.get("source", {}), p.get("state", {})
        key = source.get("path") if source.get("type") == "local" else p.get("id")
        plugins[key or json.dumps(source, sort_keys=True)] = (state.get("status"), state.get("error"))
    mcp = {s["name"]: s.get("status", {}).get("status") for s in api.get("/api/mcp")}
    return plugins, mcp


def under(path, folder):
    """A loaded plugin is listed by its entry file, one that failed to load by its directory."""
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def judge(api, before, must_active, must_gone, mcp_excused):
    """(problems, final): what is wrong on the live service now; final means waiting will not help."""
    try:
        plugins, mcp = live_state(api)
    except Exception as e:
        return ["the live API did not answer: %s" % type(e).__name__], False
    problems, final = [], False
    for d in must_active:
        states = [v for k, v in plugins.items() if under(k, d)]
        if not states:
            problems.append("plugin %s is not loaded" % d)
        for status, error in states:
            if status != "active":
                problems.append("plugin %s is %s: %s" % (d, status, str(error)[:300]))
                final = True
    for d in must_gone:
        if any(under(k, d) for k in plugins):
            problems.append("plugin %s is still loaded" % d)
    for key, (status, _) in before[0].items():
        if status != "active" or any(under(key, d) for d in must_gone):
            continue
        now = plugins.get(key)
        if now is None:
            problems.append("plugin %s was active and is now missing" % key)
        elif now[0] != "active":
            problems.append("plugin %s was active and is now %s: %s" % (key, now[0], str(now[1])[:300]))
            final = True
    for name, status in before[1].items():
        if status == "connected" and name not in mcp_excused and mcp.get(name) != "connected":
            problems.append("MCP server %s was connected and is now %s" % (name, mcp.get(name, "gone")))
    return problems, final


def watch(api, before, must_active, must_gone, mcp_excused, timeout, settle_s):
    time.sleep(settle_s)
    end = time.time() + timeout
    while True:
        problems, final = judge(api, before, must_active, must_gone, mcp_excused)
        if not problems or final or time.time() >= end:
            return problems
        time.sleep(0.5)


# ---------------------------------------------------------------- scratch pre-flight

def find_elf(args):
    if args.elf:
        return args.elf
    real = os.path.realpath(LAUNCHER)
    for candidate in (real, os.path.join(os.path.dirname(os.path.dirname(real)), "libexec/opencode")):
        try:
            with open(candidate, "rb") as f:
                if f.read(4) == b"\x7fELF":
                    return candidate
        except OSError:
            pass
    raise Refuse("cannot find the live ELF behind %s; pass --elf" % LAUNCHER)


def scratch_check(elf, entries, expect_tools, timeout):
    """Boot a private server holding only `entries`, no MCP servers, no providers; report what loaded."""
    res = {"elf": elf, "plugins": [], "tools_checked": False, "missing_tools": [], "log_problems": [], "problems": []}
    root = tempfile.mkdtemp(prefix="oc-try-")
    proc, end = None, time.time() + timeout
    try:
        paths = {n: os.path.join(root, n) for n in ("config", "data", "cache", "state", "home", "workspace")}
        config_dir = os.path.join(paths["config"], "opencode")
        for d in list(paths.values()) + [config_dir]:
            os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(config_dir, "opencode.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"plugins": entries, "mcp": {"servers": {}}, "update": "disable", "snapshots": False}, f)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {"PATH": os.path.join(HOME, ".bun/bin") + ":/usr/bin:/bin", "LANG": "C.UTF-8", "NO_COLOR": "1",
               "HOME": paths["home"], "OPENCODE_CONFIG_DIR": config_dir, "OPENCODE_DATA_ROOT": paths["data"],
               "XDG_CONFIG_HOME": paths["config"], "XDG_DATA_HOME": paths["data"], "XDG_CACHE_HOME": paths["cache"],
               "XDG_STATE_HOME": paths["state"], "OPENCODE_EXECUTION_JOURNAL": "shadow"}
        log_path = os.path.join(root, "serve.log")
        with open(log_path, "wb") as log:
            proc = subprocess.Popen([elf, "serve", "--port", str(port), "--hostname", "127.0.0.1"], env=env,
                                    cwd=paths["workspace"], stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True)

        def waiting(what):
            if proc.poll() is not None:
                raise Refuse("the scratch server exited with code %s while %s" % (proc.returncode, what))
            if time.time() >= end:
                raise Refuse("timed out while %s" % what)
            time.sleep(0.3)

        while True:
            text = read_bytes(log_path).decode("utf-8", "replace")
            if "server listening on http://" in text and "server password " in text:
                break
            waiting("waiting for the scratch server to start")
        api = Api("http://" + text.split("server listening on http://", 1)[1].split()[0],
                  text.split("server password ", 1)[1].split()[0])
        while True:
            try:
                res["version"] = api.get("/api/info").get("version")
                break
            except Exception:
                waiting("waiting for the scratch server to answer")
        dirs = [pkg(e) for e in entries]
        while True:
            listed = [p for p in api.get("/api/plugin") if p.get("source", {}).get("type") != "builtin"]
            paths_listed = [p["source"].get("path", "") for p in listed]
            if all(any(under(path, d) for path in paths_listed) for d in dirs if d.startswith("/")):
                break
            try:
                waiting("waiting for the candidate plugins to be listed")
            except Refuse as e:
                res["problems"].append(str(e))
                break
        for p in listed:
            state = p.get("state", {})
            res["plugins"].append({"id": p.get("id"), "path": p["source"].get("path") or p["source"].get("target"),
                                   "status": state.get("status"), "error": state.get("error") and str(state["error"])[:300]})
            if state.get("status") != "active":
                res["problems"].append("plugin %s is %s: %s" % (p.get("id") or p["source"].get("path"),
                                                               state.get("status"), str(state.get("error"))[:300]))
        for d in dirs:
            if d.startswith("/") and not any(under(path, d) for path in paths_listed):
                res["plugins"].append({"id": None, "path": d, "status": "not listed", "error": None})
                res["problems"].append("plugin %s was not loaded by the scratch server" % d)
        # Until there is a tool list with nothing missing, ask again for a few seconds: one request can fail, the
        # location may not be listed yet, and a tool may register a moment after its plugin turns active.
        tools_until = min(end, time.time() + 5)
        while True:
            try:
                locations = api.get("/api/experimental/runtime/catalog").get("locations", [])
                if any("registeredTools" in loc for loc in locations):
                    names = {t.get("name") for loc in locations for t in loc.get("registeredTools", [])}
                    res["tools_checked"], res["registered_tools"] = True, len(names)
                    res["missing_tools"] = [t for t in expect_tools if t not in names]
            except Exception:
                pass
            if res["tools_checked"] and not res["missing_tools"] or time.time() >= tools_until:
                break
            time.sleep(0.3)
        res["problems"] += ["tool %s is not registered" % t for t in res["missing_tools"]]
        if not res["tools_checked"]:
            res["tools_note"] = "tool presence was NOT checked: /api/experimental/runtime/catalog gave no tool list"
            if expect_tools:
                res["problems"].append(res["tools_note"])
    except Refuse as e:
        res["problems"].append(str(e))
    except Exception as e:
        res["problems"].append("the scratch check failed: %s: %s" % (type(e).__name__, e))
    finally:
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(15)
        for folder, _, files in os.walk(root):
            for name in files:
                if name.endswith(".log"):
                    with open(os.path.join(folder, name), "rb") as f:
                        for line in f.read().decode("utf-8", "replace").splitlines():
                            if any(bad in line for bad in LOG_BAD):
                                res["log_problems"].append(line.strip()[:300])
        shutil.rmtree(root, ignore_errors=True)
        res["scratch_removed"] = not os.path.exists(root)
    if res["log_problems"]:
        res["problems"].append("the scratch server log has %d plugin or config failure lines" % len(res["log_problems"]))
    return res


def preflight(doc, live_doc, args, scratch=True):
    """Shape checks, then a scratch boot of the plugin entries that are not in the live config as they stand."""
    problems, missing = shape_problems(doc)
    res = {"problems": problems, "missing_plugin_dirs": missing}
    if problems:
        res["scratch"] = {"skipped": "the candidate failed the static checks"}
    elif not scratch:
        res["scratch"] = {"skipped": "--no-check"}
    elif live_doc is None:
        res["scratch"] = {"skipped": "the live config cannot be read or parsed"}
        problems.append("cannot tell which plugin entries differ from the live config: it cannot be read or parsed")
    else:
        live_plugins = live_doc.get("plugins", []) if isinstance(live_doc, dict) else []
        entries = [e for e in doc.get("plugins", []) if e not in live_plugins]
        if entries:
            res["scratch"] = scratch_check(find_elf(args), entries, args.expect_tool, args.timeout)
            problems += res["scratch"].pop("problems")
        else:
            res["scratch"] = {"skipped": "no new or changed plugin entry to load"}
            if args.expect_tool:
                problems.append("tool presence was NOT checked: nothing was loaded")
    res["ok"] = not problems
    return res


def read_doc(path):
    """(bytes, parsed or None, why not)."""
    raw = read_bytes(path)
    try:
        return raw, parse_jsonc(raw.decode("utf-8")), None
    except UnicodeDecodeError:
        return raw, None, "not UTF-8"
    except Refuse as e:
        return raw, None, str(e)


# ---------------------------------------------------------------- guard

def self_command(*args):
    return [sys.executable, "-B", os.path.abspath(__file__)] + list(args)


def start_guard(state_dir, change_id):
    """Start the process that puts the pre-image back at the deadline. Returns how it runs."""
    how = os.environ.get("OC_TRY_GUARD", "auto")
    command = self_command("guard", change_id, "--state-dir", state_dir)
    if how == "inprocess":
        thread = threading.Thread(target=guard_run, args=(state_dir, change_id))
        thread.start()
        GUARD_THREADS.append(thread)
        return {"how": "inprocess"}
    if how in ("auto", "systemd") and shutil.which("systemd-run") and shutil.which("systemctl") and subprocess.run(
            ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        unit = "oc-try-guard-" + change_id
        done = subprocess.run(["systemd-run", "--user", "--unit", unit, "--collect", "--quiet"] + command,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if done.returncode == 0:
            return {"how": "systemd", "unit": unit}
    if how == "systemd":
        raise Refuse("the guard could not be started with systemd-run; nothing written")
    # Double fork: a helper in its own session forks once more and leaves; the grandchild becomes the guard.
    helper = "import os, sys\nif os.fork():\n    os._exit(0)\nos.execv(sys.argv[1], sys.argv[1:])"
    done = subprocess.run([sys.executable, "-c", helper] + command, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if done.returncode != 0:
        raise Refuse("the guard could not be started; nothing written")
    return {"how": "fork"}


def guard_run(state_dir, change_id):
    rec = load(state_dir, change_id)
    kept = os.path.join(change_dir(state_dir, change_id), "kept")
    while time.time() < rec["deadline"]:
        if os.path.exists(kept) or load(state_dir, change_id)["state"] in ("reverted", "conflict"):
            break
        time.sleep(min(0.5, max(0.0, rec["deadline"] - time.time())))
    with locked(state_dir):
        rec = load(state_dir, change_id)
        if os.path.exists(kept):
            save(state_dir, rec, {"by": "guard", "outcome": "kept, nothing done"})
        elif rec["state"] not in ("reverted", "conflict"):
            settle(state_dir, rec, "guard", "not confirmed before the deadline")
    return 0


# ---------------------------------------------------------------- commands

def emit(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def cmd_check(args):
    if args.plugin:
        doc, live_doc = {"plugins": [{"package": os.path.abspath(args.plugin)}]}, {}
        subject = {"plugin": os.path.abspath(args.plugin)}
    else:
        raw, doc, why = read_doc(args.config)
        subject = {"config": os.path.abspath(args.config), "sha256": sha(raw)}
        if doc is None:
            emit({"ok": False, "command": "check", **subject, "problems": [why]})
            return 1
        live_doc = read_doc(os.path.realpath(args.live_config))[1] if os.path.exists(args.live_config) else None
    res = preflight(doc, live_doc, args)
    emit({"command": "check", **subject, **res})
    return 0 if res["ok"] else 1


def cmd_apply(args):
    state_dir = os.path.abspath(args.state_dir)
    target = os.path.realpath(args.live_config)
    location = target_location(args.live_config, args.location)
    raw, live_doc, why = read_doc(target)
    mode = stat.S_IMODE(os.stat(target).st_mode)
    if args.config:
        post, doc, bad = read_doc(args.config)
        if doc is None:
            raise Refuse("%s: %s" % (args.config, bad))
        request = {"op": "config", "file": os.path.abspath(args.config)}
    else:
        if live_doc is None:
            raise Refuse("the live config cannot be edited (%s); repair it with --config FILE" % why)
        if args.plugin_add:
            request = {"op": "plugin-add", "dir": os.path.abspath(args.plugin_add)}
            text = edit_plugins(raw.decode("utf-8"), add=request["dir"])
        elif args.plugin_replace:
            request = {"op": "plugin-replace", "old": os.path.abspath(args.plugin_replace[0]),
                       "new": os.path.abspath(args.plugin_replace[1])}
            text = edit_plugins(raw.decode("utf-8"), replace=(request["old"], request["new"]))
        else:
            request = {"op": "plugin-remove", "dir": os.path.abspath(args.plugin_remove)}
            text = edit_plugins(raw.decode("utf-8"), remove=request["dir"])
        post, doc = text.encode("utf-8"), parse_jsonc(text)
    if post == raw:
        raise Refuse("the candidate is identical to the live config; nothing to apply")
    pre = preflight(doc, live_doc, args, scratch=not args.no_check)
    if not pre["ok"]:
        emit({"ok": False, "command": "apply", "request": request, "refused": "pre-flight failed; nothing changed",
              "preflight": pre})
        return 1
    old = live_doc.get("plugins", []) if isinstance(live_doc, dict) else []
    new = doc.get("plugins", [])
    must_active = [pkg(e) for e in new if e not in old and pkg(e).startswith("/")]
    must_gone = [p for p in map(pkg, old) if p not in list(map(pkg, new)) and isinstance(p, str) and p.startswith("/")]
    servers = lambda d: set((d.get("mcp") or {}).get("servers") or {}) if isinstance(d, dict) else set()
    # A server the candidate removes or switches off is meant to go: Core reports an explicit `disabled: true` as
    # "disabled", which is the change asked for, not a lost connection.
    off = lambda d: {name for name, entry in ((d.get("mcp") or {}).get("servers") or {}).items()
                     if isinstance(entry, dict) and entry.get("disabled") is True} if isinstance(d, dict) else set()
    mcp_excused = sorted((servers(live_doc) - servers(doc)) | off(doc))
    api = live_api(args, location)  # the inventory before and after is that of the location reading this config
    try:
        before = live_state(api)
    except Exception as e:
        raise Refuse("the live API did not answer (%s); nothing changed" % type(e).__name__)

    now = time.time()
    change_id = time.strftime("%Y%m%dT%H%M%S", time.localtime(now)) + "-" + os.urandom(3).hex()
    folder = change_dir(state_dir, change_id)
    rec = {"id": change_id, "state": "prepared", "request": request, "at": iso(now), "pid": os.getpid(),
           "ppid": os.getppid(), "cwd": os.getcwd(), "live_config": target, "location": location,
           "mode": "%04o" % mode,
           "preimage_sha256": sha(raw), "postimage_sha256": sha(post), "deadline": now + args.confirm_within,
           "deadline_at": iso(now + args.confirm_within),
           "before": {"plugins_active": sorted(k for k, v in before[0].items() if v[0] == "active" and k.startswith("/")),
                      "mcp_connected": sorted(k for k, v in before[1].items() if v == "connected")},
           "expect": {"active": must_active, "gone": must_gone, "mcp_may_go": mcp_excused}, "events": []}
    with locked(state_dir):
        for name in os.listdir(state_dir):  # two unconfirmed changes on one file would put back the wrong content
            other = load(state_dir, name) if os.path.isfile(os.path.join(state_dir, name, "apply.json")) else None
            if other and other["live_config"] == target and (
                    other["state"] == "applied" or other["state"] == "prepared" and other["deadline"] > now):
                raise Refuse("change %s on this file still waits for keep or back; nothing changed" % name)
        os.mkdir(folder, 0o700)
        atomic_write(os.path.join(folder, "preimage"), raw, 0o600)
        save(state_dir, rec)
    out = {"command": "apply", "id": change_id, "request": request, "live_config": target, "location": location,
           "preimage_sha256": rec["preimage_sha256"], "postimage_sha256": rec["postimage_sha256"], "preflight": pre}
    try:
        rec["guard"] = start_guard(state_dir, change_id)
        with locked(state_dir):
            if load(state_dir, change_id)["state"] != "prepared":
                raise Refuse("the confirm deadline passed before the write; nothing written")
            guarded_write(target, rec["preimage_sha256"], post)
            save(state_dir, rec, {"by": "apply", "outcome": "written"}, state="applied")
    except Refuse as e:
        with locked(state_dir):
            save(state_dir, rec, {"by": "apply", "outcome": "not written", "why": str(e)},
                 state="conflict" if isinstance(e, Conflict) else "reverted")
        emit({"ok": False, **out, "state": rec["state"], "refused": str(e)})
        return 1

    problems = watch(api, before, must_active, must_gone, mcp_excused, args.watch_timeout, args.settle)
    if problems:
        with locked(state_dir):
            rec = load(state_dir, change_id)
            outcome = settle(state_dir, rec, "apply", "; ".join(problems))
        emit({"ok": False, **out, "state": rec["state"], "problems": problems, "put_back": outcome})
        return 1
    # The live check took time: the guard, `back` or another writer may have acted meanwhile. Report what is true now.
    with locked(state_dir):
        rec = load(state_dir, change_id)
        try:
            intact = sha(read_bytes(target)) == rec["postimage_sha256"]
        except Refuse:
            intact = False
        if rec["state"] in ("applied", "kept") and not intact:
            settle(state_dir, rec, "apply", "the file no longer holds what apply wrote")
    if rec["state"] not in ("applied", "kept"):
        last = rec["events"][-1]
        what = {"guard": "the confirm deadline passed during the live check and the guard settled the change",
                "back": "`back` was run during the live check",
                "apply": "the file was changed by someone else during the live check"}.get(last["by"], last["by"])
        emit({"ok": False, **out, "state": rec["state"], "put_back": last["outcome"],
              "problems": ["%s: %s" % (what, last.get("note") or "the pre-image is back in place")]})
        return 1
    tail = "" if state_dir == DEFAULT_STATE else " --state-dir " + state_dir
    me = "oc-try" if os.path.basename(sys.argv[0]) == "oc-try" else "python3 " + os.path.abspath(__file__)
    if rec["state"] == "kept":
        emit({"ok": True, **out, "state": "kept", "guard": rec.get("guard"), "back": "%s back %s%s" % (me, change_id, tail)})
        return 0
    emit({"ok": True, **out, "state": "applied", "guard": rec.get("guard"), "deadline": rec["deadline_at"],
          "confirm_within_s": args.confirm_within, "keep": "%s keep %s%s" % (me, change_id, tail),
          "back": "%s back %s%s" % (me, change_id, tail),
          "note": "the pre-image is put back at the deadline unless the keep command is run first"})
    return 0


def cmd_keep(args):
    state_dir = os.path.abspath(args.state_dir)
    with locked(state_dir):
        rec = load(state_dir, args.id)
        if rec["state"] != "applied":
            raise Refuse("change %s is %s, not applied" % (args.id, rec["state"]))
        fd = os.open(os.path.join(change_dir(state_dir, args.id), "kept"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        save(state_dir, rec, {"by": "keep", "outcome": "kept"}, state="kept")
    emit({"ok": True, "command": "keep", "id": args.id, "state": "kept"})
    return 0


def cmd_back(args):
    state_dir = os.path.abspath(args.state_dir)
    with locked(state_dir):
        rec = load(state_dir, args.id)
        outcome = settle(state_dir, rec, "back")
    emit({"ok": outcome != "conflict", "command": "back", "id": args.id, "state": rec["state"], "put_back": outcome,
          "live_config": rec["live_config"]})
    return 0 if outcome != "conflict" else 1


def cmd_status(args):
    state_dir = os.path.abspath(args.state_dir)
    ids = [args.id] if args.id else sorted(n for n in (os.listdir(state_dir) if os.path.isdir(state_dir) else [])
                                           if os.path.isfile(os.path.join(state_dir, n, "apply.json")))
    changes = []
    for change_id in ids:
        rec = load(state_dir, change_id)
        changes.append({k: rec.get(k) for k in ("id", "state", "request", "at", "deadline_at", "live_config", "location",
                                                "preimage_sha256", "postimage_sha256", "guard", "events")})
    emit({"ok": True, "command": "status", "state_dir": state_dir, "changes": changes})
    return 0


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--live-config", default=DEFAULT_LIVE, metavar="PATH", help="default: %(default)s")
    common.add_argument("--state-dir", default=DEFAULT_STATE, metavar="PATH", help="default: %(default)s")
    common.add_argument("--api", metavar="URL", help="live API (password in OC_TRY_API_PASSWORD); default: from " + SERVICE_FILE)
    common.add_argument("--elf", metavar="PATH", help="OpenCode binary for the scratch server; default: behind " + LAUNCHER)
    p = argparse.ArgumentParser(prog="oc-try", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check", parents=[common], help="pre-flight only; changes nothing live")
    what = c.add_mutually_exclusive_group(required=True)
    what.add_argument("--plugin", metavar="DIR")
    what.add_argument("--config", metavar="FILE")
    a = sub.add_parser("apply", parents=[common], help="pre-flight, write, verify, guard")
    what = a.add_mutually_exclusive_group(required=True)
    what.add_argument("--plugin-add", metavar="DIR")
    what.add_argument("--plugin-replace", nargs=2, metavar=("OLD", "NEW"))
    what.add_argument("--plugin-remove", metavar="DIR")
    what.add_argument("--config", metavar="FILE")
    a.add_argument("--location", metavar="DIR", help="location of the live service to verify in; default: none for "
                   "the global config, the project directory for <project>/[.opencode/]opencode.json[c]")
    a.add_argument("--confirm-within", type=float, default=180, metavar="S")
    a.add_argument("--no-check", action="store_true", help="skip the scratch server (static checks still run)")
    a.add_argument("--watch-timeout", type=float, default=20, metavar="S", help="how long to wait for the live service")
    a.add_argument("--settle", type=float, default=2, metavar="S", help="pause before the first live check")
    for s in (c, a):
        s.add_argument("--expect-tool", action="append", default=[], metavar="NAME")
        s.add_argument("--timeout", type=float, default=90, metavar="S", help="scratch server time limit")
    for name, text in (("keep", "confirm a change"), ("back", "put the pre-image back now"),
                       ("guard", "internal: wait for the deadline of a change, then settle it")):
        s = sub.add_parser(name, parents=[common], help=text)
        s.add_argument("id", metavar="ID")
    s = sub.add_parser("status", parents=[common], help="list changes and their state")
    s.add_argument("id", nargs="?", metavar="ID")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "guard":
            return guard_run(os.path.abspath(args.state_dir), args.id)
        return {"check": cmd_check, "apply": cmd_apply, "keep": cmd_keep, "back": cmd_back,
                "status": cmd_status}[args.command](args)
    except Refuse as e:
        emit({"ok": False, "command": args.command, "refused": str(e)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
