"""Which OpenCode processes serve capabilities from a root, and with which kernel (2026-12-15, review 40b, finding 8).

The kernel before this one (0.1.8) cannot be changed: it reads ROOT/registry.json when its OpenCode starts and serves that, and it takes no lock
this kernel could hold it off with. So the rule is made the other way round: EVERY HOST OF THIS KERNEL SAYS SO BY A LOCK IT HOLDS FOR ITS WHOLE
LIFE, and every other OpenCode of the root is an older host.

  <account root>/kernel/hosts/<pid>.lock   "<pid> <start time>\n", flock-ed shared by the plugin (plugin/index.js hostLock) through a descriptor
                                           it keeps open until it is unloaded: the system lets go of it when the process ends, however it ends.
                                           No lease, no beat, no note left behind that could be taken for a live host.

An older host is a process that holds no such lock and
  (a) is an OpenCode that runs a server (its program is opencode*; `serve`, `web` or `acp`, or one with processes of its own, as a TUI that
      runs its server in itself has: a TUI that only shows another's server, `attach` or a client of the service, starts nothing and is none)
      whose capability root (OPENCODE_CAP_ROOT, else XDG_DATA_HOME or HOME) is this one, or
  (b) started a capability server for this root without this kernel's mark (a launcher whose argv sets OPENCODE_CAP_STATE=<root>/state/...
      and not OPENCODE_CAP_KERNEL): 0.1.8's own servers, whatever started them.
  (c) is an OpenCode that runs a server and whose configuration (the files it loads, read now: configs()) names an older kernel's plugin for
      this root, by its `root` option or by the root its environment gives (2026-12-15, review 41b, finding 6: a root named only in the
      configuration, with no server of it running yet).

ADMISSION (review 41b, finding 6; review 42b, findings 7 and 8). 0.1.8 is unchanged and takes no lock, so it cannot be fenced by a lock. What it
cannot do without is its registry: whatever starts it (the service, a TUI, a configuration nobody governs, another OPENCODE_CONFIG, a plugin folder
Core discovers, a program that loads its plugin by itself), it serves what ROOT/registry.json says and writes it by putting a new file in its place.
So exclusion is established THERE, once, by the go-live (`capctl admission --establish`, capctl "the fence"): the file is exchanged with a
directory of the same name, and kept aside unchanged (ROOT/registry.json.fenced); an older kernel then neither reads a registry (it serves nothing)
nor writes one. Before it is laid: no older host may run (older_hosts, looked for again once it stands), and the governed configuration files
(the account's global ones and those named) must name no older kernel for this root and must LOAD this kernel's protocol for it, positively
(loads: the directory Core loads, the server entry it resolves in it a host of this protocol, a capctl of this protocol, this root). Every change
that would serve a version checks all of it again, under the state lock, before and after its append (capctl.admit), and `desired` too: a fence
gone, an entry removed or replaced, an older kernel named again, and nothing but what the older kernel serves is switched on or served.
Not established (or no longer true), a root the older kernel has a registry in serves only what that kernel serves too, and nothing else,
a capability that kernel never had included.
EVERY REGISTRY ROOT (review 43b, finding 2): an older kernel serves whatever root it is given, a project's registry (<account>/projects/<key>)
as well as the account's, and begins a registry where there is none. So the fence stands at every registry root this kernel serves from (capctl
"every registry an older kernel can use"): the establishment lays it at the account's root and every project's, a root with no older registry
gets it at its first change that serves a version, and a project's older registry begun later gets it then too, under the account's admission;
the older hosts looked for are those of the account's root and of that root (older_hosts `also`). A loaded host asks again before its next call
once a file the admission was decided from changed (capctl admission_watch; plugin "the call gate", review 43b, finding 4).
WHAT AN ANSWER READ IS WHAT IS WATCHED (review 44b, finding 6). Every file and folder this module looks at to decide what a configuration loads
(the configuration files, the plugin folder and its listing, the entry, index and host files, the kernel's capkit, the seal) goes through one
place (_look), which takes its identity BEFORE it is read and, while an answer is being decided (recorded()), keeps it. So the watch of an answer
is exactly what that answer was decided from: the entry it resolved now (a server.js added after the establishment), the kernel folder the
configuration names now (B after a switch from A), never what an earlier answer resolved. A file changed after its look differs from what was
kept, and the host asks again.
A HOST IS A SEALED, COMPLETE IMPLEMENTATION (review 44b, finding 5). A source declaration (`export const HOST_PROTOCOL = 1`) proves nothing: a file
cut off after it, holding only it, or holding it inside a comment declares it too, and loads no kernel. What is admitted is the host
implementation its kernel ships, byte for byte: <kernel>/capkit/host.json (SEAL, written from the committed tree by `python3 capkit/hosts.py
--seal`) names the sha256 of every file the host loads (plugin/index.js, plugin/discovery.js, its package.json: HOST_FILES) and the host protocol
they keep; a plugin folder is this kernel's host only where each of them is a plain file with exactly those bytes, and the capctl it runs is that
same kernel's (paired). Anything else, a seal missing, cut off or naming other bytes included, is no host.
The way back (`capctl admission --release`) is refused while any host of this kernel runs; it lifts every fence of the account, the projects'
included, and puts each registry back as it was.
What this cannot stop: a person who puts the registry back by hand (or edits the fence away) and starts an older kernel; an older kernel told to
use another root (a copy) serves that copy, not this root.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

HOSTS = "hosts"
PROTOCOL = 1  # this kernel's admission protocol: a kernel whose capkit/hosts.py says PROTOCOL >= 1 holds a host lock for its life
MARK = "OPENCODE_CAP_KERNEL"  # set on every server this kernel starts (capctl launch_argv)


def start_of(pid) -> str | None:
    """The process's start time (boot-clock ticks), which tells it from a later process of the same number."""
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return s[s.rindex(")") + 2:].split()[19]


def parent_of(pid) -> str | None:
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return s[s.rindex(")") + 2:].split()[1]


def lock_path(account: Path, pid) -> Path:
    return Path(account) / "kernel" / HOSTS / f"{pid}.lock"


def instance_path(account: Path, pid, token: str) -> Path:
    return Path(account) / "kernel" / HOSTS / f"{pid}.{token}.lock"


def instance_alive(account: Path, owner) -> bool:
    """Whether the plugin instance that began a transition (capctl pending owner: {pid, token}) is still loaded: it holds
    <account>/kernel/hosts/<pid>.<token>.lock for as long as it is (plugin/index.js). A process that loads the plugin again (a configuration
    reload) is another instance: what the one before it began is nobody's."""
    if not isinstance(owner, dict) or not str(owner.get("token") or "").isalnum():
        return False
    return _held(instance_path(account, owner.get("pid"), owner["token"]), owner.get("pid"))


def is_new_host(account: Path, pid) -> bool:
    """Whether process `pid` holds its lock in this account's root now: the file names it (number and start time) and somebody holds it."""
    return _held(lock_path(account, pid), pid)


def _held(p: Path, pid) -> bool:
    try:
        fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        said = os.read(fd, 200).decode(errors="replace").split()
        if said[:2] != [str(pid), start_of(pid) or "-"]:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# --- every look this module takes, and what an answer was decided from (review 44b, finding 6) -------------------------------------------------------
_RECORDING: list[dict] = []  # the recorders open now (recorded()): {path: identity before its first look}


def identity(p: str) -> str:
    """What tells a file or folder from what it was: device, inode, size, mtime and ctime (ns), followed through links ("-" where it is not there).
    The plugin's call gate computes the same (plugin/index.js identityOf); ctime changes with every write in place, whatever mtime is set to."""
    try:
        st = os.stat(p)
    except OSError:
        return "-"
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _look(p) -> str:
    """Before anything of path `p` is read or tested: its identity kept by every open recorder (the first look's, so a change between two looks
    of one answer shows). Every file-system access of the admission's answer goes through here."""
    p = os.fspath(p)
    for seen in _RECORDING:
        if p not in seen:
            seen[p] = identity(p)
    return p


look = _look  # for capctl: a file its admission answer reads besides these (the fences, the account's ledger)


@contextmanager
def recorded():
    """{path: identity} of everything looked at (_look) while it is open: what the answer decided meanwhile rests on."""
    seen: dict[str, str] = {}
    _RECORDING.append(seen)
    try:
        yield seen
    finally:
        _RECORDING.remove(seen)


def _read_bytes(p) -> bytes:
    return Path(_look(p)).read_bytes()


def _read_text(p) -> str:
    return Path(_look(p)).read_text(errors="replace")


def _isdir(p) -> bool:
    return os.path.isdir(_look(p))


def _isfile(p) -> bool:
    return os.path.isfile(_look(p))


def _exists(p) -> bool:
    return os.path.exists(_look(p))


def _realpath(p) -> str:
    return os.path.realpath(_look(p))


def root_of(env: dict) -> str | None:
    if env.get("OPENCODE_CAP_ROOT"):
        return os.path.realpath(env["OPENCODE_CAP_ROOT"])
    base = env.get("XDG_DATA_HOME") or (env.get("HOME", "") + "/.local/share" if env.get("HOME") else "")
    return os.path.realpath(base + "/opencode-capabilities") if base else None


# --- the configuration an OpenCode loads ----------------------------------------------------------------------------------------------------------
def parse_jsonc(text: str):
    """JSON with comments (// and /* */) and trailing commas, as OpenCode reads its configuration. Raises ValueError."""
    out, i, n, string, comma = [], 0, len(text), False, None
    while i < n:
        ch = text[i]
        if string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            string = ch != '"'
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise ValueError("a comment without its end")
            i = j + 2
        elif ch.isspace():
            out.append(ch)
            i += 1
        else:
            if ch in "}]" and comma is not None:
                out[comma] = " "  # a trailing comma
            comma = len(out) if ch == "," else None
            string = ch == '"'
            out.append(ch)
            i += 1
    return json.loads("".join(out))


def global_configs(env: dict) -> list[str]:
    base = env.get("XDG_CONFIG_HOME") or (env["HOME"] + "/.config" if env.get("HOME") else "")
    found = [os.path.join(base, "opencode", n) for n in ("config.json", "opencode.json", "opencode.jsonc")] if base else []
    return ([env["OPENCODE_CONFIG"]] if env.get("OPENCODE_CONFIG") else []) + found


def configs(env: dict, cwd: str | None) -> list[str]:
    """The configuration files an OpenCode with this environment, opened in `cwd`, loads (those that exist): the global ones, the one
    OPENCODE_CONFIG names, and the project's own, from its folder up."""
    out = global_configs(env)
    d = os.path.realpath(cwd) if cwd else None
    while d:
        out += [os.path.join(d, n) for n in ("opencode.json", "opencode.jsonc", ".opencode/opencode.json", ".opencode/opencode.jsonc")]
        up = os.path.dirname(d)
        d = None if up == d else up
    return [p for p in dict.fromkeys(out) if _isfile(p)]


def kernel_of(plugin_path: str) -> tuple[str, int] | None:
    """(kernel folder, its admission protocol) of a plugin that is a capability kernel (its folder, or the file's, beside capkit/capctl.py), else None."""
    p = plugin_path[7:] if plugin_path.startswith("file://") else plugin_path
    d = p if _isdir(p) else os.path.dirname(p)
    for top in (os.path.dirname(d), d):
        if _isfile(os.path.join(top, "capkit", "capctl.py")):
            try:
                m = re.search(r"^PROTOCOL = (\d+)", _read_text(os.path.join(top, "capkit", "hosts.py")), re.M)
            except OSError:
                m = None
            return top, int(m.group(1)) if m else 0
    return None


# --- what a configuration actually loads (review 42b, finding 8; review 43b, finding 3) -----------------------------------------------------------
# A folder beside capkit/ is not a plugin that runs: Core loads a configured local plugin only from a DIRECTORY (a file is refused: core
# config/plugin/source.ts "configured plugin path must be a directory"), through the server entry it resolves in it (plugin/src/host.ts resolve():
# <dir>/server, else <dir>/index, each through the runtime's own resolver: runtime/import.bun.ts Bun.resolveSync, import.node.ts with its own list of
# extensions), which must lie inside that directory. WHICH file that is depends on the runtime: Bun takes server.ts, server.mjs, server.jsx, server.json
# or a folder server/ (its index) before server.js, Node takes server.js before server.mjs (measured with Bun 1.4.2, 2026-12-15). So the entry is
# proven, not guessed: the plugin folder holds NO name either resolver could take for `server` or `index` but plugin/server.js and plugin/index.js,
# plain files of that folder (no link, which a runtime follows to another folder), and then every runtime loads the same one: server.js where it is
# there, else index.js. That file is a host of this kernel only as one of exactly two things: plugin/index.js, byte for byte the sealed one (sealed), or a
# plugin/server.js that is EXACTLY the supported re-export of ./index.js (reexports_index: that one statement, line comments and blank lines, nothing
# else). An empty server.js, one of comments, one that re-exports another file or does anything besides loads no kernel, and is no host.
ENTRIES = ("server.js", "index.js")  # in Core's order (host.ts: "server", then "index")
CANDIDATE = re.compile(r"(?:server|index)(?:\..*)?", re.S)  # every name a resolver could take for either: as named, with any extension, or a folder
REEXPORT = re.compile(r"""[ \t]*export[ \t]*\{[ \t]*default[ \t]*\}[ \t]*from[ \t]*(?:"\./index\.js"|'\./index\.js')[ \t]*;?[ \t]*""")
LINE_COMMENT = re.compile(r"[ \t]*(?://[^\n\r\u2028\u2029]*)?")  # a blank line, or one that is a line comment from its first character on


def reexports_index(data: bytes) -> bool:
    """Whether a server.js is exactly the supported re-export: `export { default } from "./index.js"` once, around it only blank lines and whole-line
    `//` comments, split at JavaScript's own line ends (\\n \\r \\u2028 \\u2029). Nothing is read as a comment that JavaScript could read as code:
    no block comment, no string, no other statement is accepted at all."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    lines = re.split(r"\r\n|[\n\r\u2028\u2029]", text[1:] if text.startswith("\ufeff") else text)
    said = [ln for ln in lines if not LINE_COMMENT.fullmatch(ln)]
    return len(said) == 1 and REEXPORT.fullmatch(said[0]) is not None


def _plain(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(_look(path)).st_mode)
    except OSError:
        return False


def entrypoint(target: str) -> tuple[str | None, str | None]:
    """(the file Core loads for a configured local plugin `target`, None), or (None, why it is not one file that can be told): no directory, no
    entry, an entry that is no plain file of it, or another name beside them that a runtime could take first."""
    if not _isdir(target):
        return None, "it is no directory (Core loads a configured plugin from a directory)"
    top = _realpath(target)
    try:
        names = os.listdir(_look(top))
    except OSError as e:
        return None, f"it cannot be listed ({e.strerror})"
    found = {n for n in names if CANDIDATE.fullmatch(n)}
    other = sorted(found - set(ENTRIES))
    if other:
        return None, (f"it holds {', '.join(other[:4])} beside {' and '.join(sorted(found & set(ENTRIES))) or 'no entry'}: which of them Core loads depends "
                      "on its runtime's resolver, so none is taken for this kernel's host")
    for name in ENTRIES:
        if name in found:
            f = os.path.join(top, name)
            return (f, None) if _plain(f) else (None, f"its {name} is no plain file (a link or a folder)")
    return None, "it has no server or index entry"


SEAL = "host.json"  # <kernel>/capkit/host.json: the host implementation this kernel ships (seal(), verified by sealed())
SEAL_SCHEMA = "opencode.capability-kernel-host/v1"
HOST_FILES = ("plugin/index.js", "plugin/discovery.js", "plugin/package.json")  # every file the host loads (index.js imports ./discovery.js; package.json makes them modules)


def seal(kernel: str) -> dict:
    """The seal of a kernel's host implementation as its tree holds it now: {schema, protocol, files: {name: sha256}}. Made from the committed tree
    (`python3 capkit/hosts.py --seal`); the protocol is the one this kernel keeps (PROTOCOL), and its index.js must say the same."""
    files = {n: hashlib.sha256(Path(kernel, n).read_bytes()).hexdigest() for n in HOST_FILES}
    said = re.search(r"^export const HOST_PROTOCOL = (\d+)$", Path(kernel, "plugin", "index.js").read_text(), re.M)
    if not said or int(said.group(1)) != PROTOCOL:
        raise ValueError(f"{kernel}/plugin/index.js does not keep host protocol {PROTOCOL}")
    return {"schema": SEAL_SCHEMA, "protocol": PROTOCOL, "files": files}


def sealed(kernel: str) -> tuple[int | None, str | None]:
    """(the host protocol, None) where <kernel>/plugin is the complete host implementation <kernel>/capkit/host.json seals: every file of it
    (HOST_FILES) a plain file with exactly the sealed bytes; else (None, why). A declaration in a file is never taken for one."""
    at = os.path.join(kernel, "capkit", SEAL)
    try:
        doc = json.loads(_read_bytes(at))
    except OSError:
        return None, f"its kernel {kernel} seals no host implementation ({at} cannot be read)"
    except ValueError:
        return None, f"its kernel's seal {at} is not whole"
    doc = doc if isinstance(doc, dict) else {}
    files, protocol = doc.get("files"), doc.get("protocol")
    if doc.get("schema") != SEAL_SCHEMA or not isinstance(files, dict) or set(files) != set(HOST_FILES) or type(protocol) is not int:
        return None, f"its kernel's seal {at} is not one of this protocol's"
    for name in HOST_FILES:
        f = os.path.join(kernel, name)
        if not _plain(f):
            return None, f"{f} is no plain file"
        try:
            got = hashlib.sha256(_read_bytes(f)).hexdigest()
        except OSError as e:
            return None, f"{f} cannot be read ({e.strerror})"
        if got != files[name]:
            return None, f"{f} is not the host implementation its kernel ships (cut off, changed or replaced: its sha256 is not the sealed one)"
    return protocol, None


def host_of(entry: str) -> tuple[str, int] | str:
    """(kernel folder, its host protocol) of a plugin entry file that IS a capability kernel's complete host: plugin/index.js, or plugin/server.js
    that is exactly the re-export of the index.js beside it (reexports_index), of a kernel whose seal (sealed) that plugin folder is byte for byte,
    and whose capkit keeps a protocol at least that. Else why it is none (another file, an empty or commented-out server.js, a re-export of
    something else, an index.js cut off or holding a declaration only, an older kernel's plugin, a missing capkit or seal)."""
    d, name = os.path.dirname(entry), os.path.basename(entry)
    try:
        if name == "server.js":
            if not _plain(entry) or not reexports_index(_read_bytes(entry)):
                return f"{entry} is not exactly the supported re-export of ./index.js"
            entry = os.path.join(d, "index.js")
        elif name != "index.js":
            return f"{entry} is neither plugin/index.js nor plugin/server.js"
    except OSError as e:
        return f"{entry} cannot be read ({e.strerror})"
    if not _plain(entry):
        return f"{entry} is no plain file"
    k = kernel_of(entry)
    if not k or k[0] != os.path.dirname(d):
        return f"{entry} lies in no capability kernel's plugin folder"
    protocol, why = sealed(k[0])
    if protocol is None:
        return why
    if k[1] < protocol:
        return f"its kernel {k[0]} keeps protocol {k[1]}, below its host's {protocol}"
    return k[0], protocol


def host_protocol(entry: str) -> tuple[str, int] | None:
    """host_of, None where it is no host."""
    k = host_of(entry)
    return None if isinstance(k, str) else k


def _items(doc: dict):
    """(spec, options) of each plugin entry of a configuration object, and the targets it removes ("-<target>")."""
    adds, removes = [], []
    for key in ("plugin", "plugins"):
        for item in doc.get(key) or []:
            if isinstance(item, str):
                (removes if item.startswith("-") and len(item) > 1 else adds).append((item[1:], {}) if item.startswith("-") else (item, {}))
            elif isinstance(item, list) and item and isinstance(item[0], str):
                adds.append((item[0], item[1] if len(item) > 1 and isinstance(item[1], dict) else {}))
            elif isinstance(item, dict):
                adds.append((item.get("package") or item.get("path") or item.get("name") or "", item.get("options") or {}))
    return adds, [r for r, _ in removes]


def _target(spec: str, config: str) -> str | None:
    """A plugin spec as Core resolves it against its configuration file (file:// URL, ./ or ../ relative, absolute); None for a package name."""
    if spec.startswith("file://"):
        spec = spec[7:]
    elif spec.startswith(("./", "../")):
        spec = os.path.join(os.path.dirname(config), spec)
    return os.path.normpath(spec) if os.path.isabs(spec) else None


def loads(files, env: dict, roots) -> tuple[list[dict], list[str]]:
    """What these configuration files make an OpenCode load of this kernel's protocol for one of `roots`: ([{file, plugin, entry, kernel, capctl,
    root}] that resolve, positively, to a host of protocol >= PROTOCOL running a capctl of that protocol on that root), [why each other entry naming
    a kernel does not]. Raises ValueError for a file that cannot be read as a configuration."""
    good, bad, removed = [], [], set()
    parsed = []
    for f in files:
        if not _exists(f):
            continue
        try:
            doc = parse_jsonc(_read_bytes(f).decode())
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f"{f} cannot be read: {e}") from None
        if not isinstance(doc, dict):
            raise ValueError(f"{f} is not a configuration object")
        adds, removes = _items(doc)
        removed |= {t for r in removes if (t := _target(r, f))}
        parsed.append((f, adds))
    for f, adds in parsed:
        for spec, options in adds:
            target = _target(spec, f) if isinstance(spec, str) and spec else None
            if target is None:
                continue
            named = kernel_of(target)
            if not named:
                continue
            options = options if isinstance(options, dict) else {}
            root = os.path.realpath(options["root"]) if isinstance(options.get("root"), str) else root_of(env)
            say = f"{f}: {spec}"
            if root not in roots:
                continue  # another root's
            if target in removed:
                bad.append(f"{say} is removed again (\"-{target}\")")
                continue
            entry, why = entrypoint(target)
            if entry is None:
                bad.append(f"{say} loads no one entry of this kernel: {why}")
                continue
            k = host_of(entry)
            if isinstance(k, str) or k[1] < PROTOCOL:
                bad.append(f"{say} loads {entry}, which is no complete host of this kernel's protocol ({PROTOCOL}): "
                           + (k if isinstance(k, str) else f"its protocol is {k[1]}"))
                continue
            capctl = options.get("capctl") if isinstance(options.get("capctl"), str) else os.path.join(k[0], "capkit", "capctl.py")
            real = _realpath(capctl)
            ck = kernel_of(real) if os.path.basename(real) == "capctl.py" and _isfile(real) else None
            if not ck or os.path.join(ck[0], "capkit", "capctl.py") != real or ck[1] < PROTOCOL:
                bad.append(f"{say} runs capctl {capctl}, which is no capctl of this kernel's protocol ({PROTOCOL})")
                continue
            if ck[0] != k[0]:
                bad.append(f"{say} runs capctl {capctl} of {ck[0]}, not of the kernel its host is ({k[0]}): host and kernel are one release")
                continue
            good.append({"file": f, "plugin": target, "entry": entry, "kernel": k[0], "capctl": real, "root": root})
    return good, bad


def kernel_entries(path: str) -> list[dict]:
    """The capability kernels a configuration file loads: [{file, plugin, kernel, protocol, root}] (root: its `root` option, or None). Raises
    ValueError for a file that cannot be read as a configuration."""
    try:
        doc = parse_jsonc(_read_bytes(path).decode())
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"{path} cannot be read: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{path} is not a configuration object")
    out = []
    for key in ("plugin", "plugins"):
        for item in doc.get(key) or []:
            if isinstance(item, str):
                spec, options = item, {}
            elif isinstance(item, list) and item and isinstance(item[0], str):
                spec, options = item[0], item[1] if len(item) > 1 and isinstance(item[1], dict) else {}
            elif isinstance(item, dict):
                spec, options = item.get("package") or item.get("path") or item.get("name") or "", item.get("options") or {}
            else:
                continue
            if not isinstance(spec, str) or not spec:
                continue
            full = spec[7:] if spec.startswith("file://") else spec
            full = full if os.path.isabs(full) else os.path.join(os.path.dirname(path), full)
            k = kernel_of(full)
            if k:
                root = options.get("root") if isinstance(options, dict) and isinstance(options.get("root"), str) else None
                out.append({"file": path, "plugin": full, "kernel": k[0], "protocol": k[1], "root": root})
    return out


def older_kernels(files, env: dict, roots=None) -> list[dict]:
    """Of these configuration files: what would start an older kernel ({file, plugin, root, problem}), for one of `roots` (all where None). A file
    that cannot be read counts: what it starts cannot be told."""
    if roots is not None:
        return [e for e in older_kernels(files, env) if e["plugin"] is None or e["root"] in roots]
    out = []
    for f in files:
        if not _exists(f):
            continue
        try:
            for e in kernel_entries(f):
                if e["protocol"] < PROTOCOL:
                    out.append({**e, "root": os.path.realpath(e["root"]) if e["root"] else root_of(env), "problem": "an older capability kernel"})
        except ValueError as x:
            out.append({"file": f, "plugin": None, "root": None, "problem": str(x)})
    return out


def _environ(pid: str) -> dict | None:
    try:
        return dict(x.split("=", 1) for x in Path(f"/proc/{pid}/environ").read_bytes().decode(errors="surrogateescape").split("\0") if "=" in x)
    except OSError:
        return None


def _argv(pid: str) -> list[str]:
    try:
        return [x.decode(errors="surrogateescape") for x in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")]
    except OSError:
        return []


def older_hosts(account: Path, also=()) -> dict[str, dict]:
    """{pid: {"start", "how", "caps": {id: version}}} of the processes that may serve from this account's root, or from one of the registry roots
    `also` (a project's: <account>/projects/<key>; an older kernel serves whatever root it is given), with an older kernel."""
    account = Path(account)
    roots = list(dict.fromkeys(x for r in [str(account), *map(str, also)] for x in (r, os.path.realpath(r))))
    marks = tuple(f"--setenv=OPENCODE_CAP_STATE={r}/state/" for r in roots)
    me, found = str(os.getpid()), {}
    pids = [d for d in os.listdir("/proc") if d.isdigit()]
    parents = {parent_of(d) for d in pids}
    for d in pids:
        if d == me:
            continue
        argv = _argv(d)
        if not argv or not argv[0]:
            continue
        try:
            exe = os.path.basename(os.readlink(f"/proc/{d}/exe"))
        except OSError:
            exe = ""
        if exe.startswith("opencode"):
            if {"attach"} & set(argv[1:2]) or not ({"serve", "web", "acp"} & set(argv[1:3]) or d in parents):
                continue
            env = _environ(d)
            if env is None or is_new_host(account, d):
                continue
            if root_of(env) in roots:
                found.setdefault(d, {"start": start_of(d), "how": "an OpenCode of this root that holds no lock of this kernel's hosts", "caps": {}})
                continue
            try:
                cwd = os.readlink(f"/proc/{d}/cwd")
            except OSError:
                cwd = None
            named = older_kernels(configs(env, cwd), env, roots)
            if named:
                e = named[0]
                found.setdefault(d, {"start": start_of(d), "caps": {}, "how": f"an OpenCode whose configuration {e['file']} "
                                     + (f"starts the older kernel {e['plugin']} for this root" if e["plugin"] else f"cannot be read ({e['problem']})")})
            continue
        launcher = os.path.basename(argv[0]) == "systemd-run" or any(a.endswith("/capkit/launch.py") for a in argv[:3])
        if not launcher:
            continue
        state = next((a.split("=", 2)[2] for a in argv for m in marks if a.startswith(m)), None)
        if not state or any(a.startswith(f"--setenv={MARK}=") for a in argv):
            continue
        host = parent_of(d)
        if not host or host == me or any(x.endswith("capctl.py") for x in _argv(host)):
            continue  # a kernel's own trial of a version
        up = host  # the OpenCode that started it, where a wrapper (a checkpointing exec, a shell) stands between
        for _ in range(8):
            try:
                if os.path.basename(os.readlink(f"/proc/{up}/exe")).startswith("opencode"):
                    host = up
                    break
            except OSError:
                pass  # a wrapper whose program may not be read (another owner's, or set-id): its parent is looked at
            up = parent_of(up)
            if not up or up in ("0", "1"):
                break
        if host == me or is_new_host(account, host):
            continue
        cid = os.path.basename(state.rstrip("/"))
        ver = next((os.path.basename(a) for a in argv if os.path.basename(os.path.dirname(a)) == cid and "/packages/" in a), None)
        found.setdefault(host, {"start": start_of(host), "how": "it runs capability servers the older kernel started", "caps": {}})["caps"][cid] = ver
    return found


def new_hosts(account: Path) -> list[str]:
    """The processes that hold their lock as hosts of this kernel in this account's root now."""
    d = Path(account) / "kernel" / HOSTS
    try:
        names = os.listdir(d)
    except OSError:
        return []
    return sorted(n[:-5] for n in names if n.endswith(".lock") and n[:-5].isdigit() and is_new_host(account, n[:-5]))


if __name__ == "__main__":  # python3 capkit/hosts.py --seal: capkit/host.json from this tree's host files, after any change of them
    if sys.argv[1:] != ["--seal"]:
        sys.exit("usage: hosts.py --seal")
    kernel = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = Path(kernel, "capkit", SEAL)
    tmp = out.with_name(SEAL + ".tmp")
    tmp.write_text(json.dumps(seal(kernel), indent=1, sort_keys=True) + "\n")
    os.replace(tmp, out)
    print(out)
