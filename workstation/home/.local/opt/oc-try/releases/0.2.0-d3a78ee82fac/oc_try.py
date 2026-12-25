#!/usr/bin/env python3
"""oc-try: change the OpenCode this runs in, with a way back whatever happens.

  check    load the candidate (plugins, MCP servers) on a scratch server (private directories, live ELF); changes nothing live
  preview  keep such a server up and say how to open its real window, to look at the candidate before it goes live
  apply    pre-flight, pre-image, atomic write, live check, and a guard that puts the pre-image back (and brings the
           service back) unless `keep` confirms the change before the deadline, or as soon as OpenCode stops answering
  keep     confirm a change       back   put the pre-image back now       status   changes, sets that worked, what was put back
  note     remember files another tool is about to change       adopt    put that change on trial once it is made
  boot     before the service starts: a configuration that cannot be read, or a crash loop, takes the last set that worked
  tend     every two minutes: keep the sets that really worked; bring back a service that no longer answers
  core     OpenCode's own source: a working copy of what runs now, and its build, which `apply --runtime` puts in force (oc_core.py)

How a change got in does not matter to `boot` and `tend`. Never prints config contents: only hashes, paths and statuses.
Standard library only.
"""
import argparse
import base64
import concurrent.futures
import contextlib
import fcntl
import fnmatch
import glob
import hashlib
import importlib.util
import json
import os
import pty
import pwd
import re
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import string
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
GLOBAL_CONFIG_DIR = os.path.join(HOME, ".config/opencode")
DEFAULT_LIVE = os.path.join(GLOBAL_CONFIG_DIR, "opencode.jsonc")
DEFAULT_STATE = os.path.join(HOME, ".local/state/oc-try")
SERVICE_FILE = os.path.join(HOME, ".local/state/opencode/service.json")
LAUNCHER = os.path.join(HOME, ".local/bin/opencode")
RUNTIME_LINK = os.path.join(HOME, ".local/share/opencode-runtime/current")
SESSIONS = os.path.join(HOME, ".local/share/opencode/opencode.db")
NET = os.path.join(HOME, ".local/opt/oc-try/current")  # the version of this program that `boot` and `tend` run from
UNIT_DIR = os.path.join(HOME, ".config/systemd/user")
UNIT = "opencode.service"
RECORDERS = ("execution.json", "execution-capabilities.json")  # what is recorded and checked of the agent's own calls: a change there is named as such
WINDOW = "cli.json"  # what its window reads: how it looks, and the plugins that have nothing for the service
OWN_NAMES = ("opencode.jsonc", "opencode.json", "execution.json", "tools-on-demand.json", WINDOW)  # what can keep OpenCode from working
CODE = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")
KEEP_SETS, KEEP_CHANGES = 4, 50
PROVE_S, SILENT_S, QUIET_S, RESTART_S, CRASH_WINDOW_S, AGAIN_S, TELL_S, LOOK_S = 600, 240, 60, 300, 900, 1800, 600, 5
UNCONFIRMED = "not confirmed before the deadline"
GUARDS = ("safety-guard", "self-change")  # plugins that hold the others: each change of one is asked, whatever was answered for good
LOG_BAD = ("skipped malformed recognized value", "rejected malformed JSON", "failed to load plugin",
           "failed to restore plugin", "disabled plugin after transform failure", "failed to reload plugins",
           "Skipping invalid tool registration")
UPDATE = 'ocsvc update --authorize "user: <their words>" -- oc-try %s ...'
GUARD_THREADS = []  # in-process guards (OC_TRY_GUARD=inprocess), so a test can join them


class Refuse(Exception):
    """Nothing was changed; the message says why."""


class Held(Refuse):
    """A change of the same file is on trial."""

    def __init__(self, rec, what):
        super().__init__("change %s (%s) on this file still waits for keep or back; %s" % (rec["id"], rec.get("summary") or "no summary", what))
        self.change = rec["id"]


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


def edit_member(text, trail, name, value):
    """Set (or, with value None, take out) one member of the object at `trail` in the original text; everything else stays."""
    want, at = parse_jsonc(text), _skip_blank(text, 0)
    if text[at:at + 1] != "{":
        raise Refuse("cannot edit: the config is not an object")
    holder = want
    for depth, key in enumerate(trail):
        hits = [s for k, s, _ in _members(text, at) if k == key]
        if not hits and value is not None:  # not there yet: it comes with the new member in it
            nested = {name: value}
            for k in reversed(trail[depth + 1:]):
                nested = {k: nested}
            return edit_member(text, trail[:depth], key, nested)
        if len(hits) != 1 or text[hits[0]] != "{":
            raise Refuse("cannot edit: need exactly one object %s, found %d" % (".".join(trail[:depth + 1]), len(hits)))
        at, holder = hits[0], holder[key]
    members, close = _members(text, at), _value_end(text, at) - 1
    names = [k for k, _, _ in members]
    if names.count(name) > 1:
        raise Refuse("cannot edit: %s is there twice" % name)
    starts = [text.rfind(json.dumps(k, ensure_ascii=False), at, s) for k, s, _ in members]  # where each key begins
    last = starts[-1] if members else -1
    line = text.rfind("\n", 0, last) + 1
    pad = text[line:last] if last >= 0 and not text[line:last].strip() else None  # None: the members do not stand on lines of their own
    if value is None:
        if name not in names:
            raise Refuse("%s is not in %s" % (name, ".".join(trail) or "the config"))
        i = names.index(name)
        s, e = starts[i], members[i][2]
        if s < 0:
            raise Refuse("cannot edit: the key %s is written in an unusual way" % name)
        after = _skip_blank(text, e)
        if text[after:after + 1] == ",":
            e = after + 1
            line, nl = text.rfind("\n", 0, s) + 1, text.find("\n", e)
            own = not text[line:s].strip() and nl >= 0 and not text[e:nl].strip()
            out = text[:line] + text[nl + 1:] if own else text[:s] + text[e:].lstrip(" \t")
        else:
            out = text[:members[i - 1][2] if i else s] + text[e:]
        del holder[name]
    else:
        body = json.dumps(value, ensure_ascii=False) if pad is None else json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n" + pad)
        new = json.dumps(name, ensure_ascii=False) + ": " + body
        if name in names:
            _, s, e = members[names.index(name)]
            out = text[:s] + body + text[e:]
        elif members:
            e = members[-1][2]
            after = _skip_blank(text, e)
            comma = text[after:after + 1] == ","
            head, rest = (text[:after + 1], after + 1) if comma else (text[:e] + ",", e)
            nl = text.find("\n", rest)
            tail = text[rest:nl].strip()
            if pad is not None and nl >= 0 and (tail.startswith("//") or tail.startswith("/*") and tail.endswith("*/")):  # it is about the one before
                head, rest = head + text[rest:nl], nl
            out = head + (" " if pad is None else "\n" + pad) + new + ("," if comma else "") + text[rest:]
        elif text[at + 1:close].strip():
            raise Refuse("cannot edit: the empty object holds comments")
        else:
            out = text[:at + 1] + new + text[close:]
        holder[name] = value
    if parse_jsonc(out) != want:
        raise Refuse("cannot edit: the edited text does not hold the intended configuration")
    return out


def _strings(t, s, e, f):
    """t[s:e] with every string in it that is a value, not a key, put through f; everything else stays."""
    out, i, last = [], s, s
    while i < e:
        if t[i] == '"':
            j = _skip_string(t, i)
            if t[_skip_blank(t, j):][:1] != ":":
                old = json.loads(t[i:j])
                new = f(old)
                if new != old:
                    out += [t[last:i], json.dumps(new, ensure_ascii=False)]
                    last = j
            i = j
        elif _is_comment(t, i):
            i = _comment_end(t, i)
        else:
            i += 1
    return "".join(out) + t[last:e]


def _mapped(value, f):
    if isinstance(value, str):
        return f(value)
    return [_mapped(v, f) for v in value] if isinstance(value, list) else {k: _mapped(v, f) for k, v in value.items()} if isinstance(value, dict) else value


def pkg(entry):
    return entry if isinstance(entry, str) else entry.get("package") if isinstance(entry, dict) else None


def edit_plugins(text, add=None, remove=None, replace=None, follow=None):
    """Add, remove or re-point exactly one element of `plugins` in the original text; everything else stays. follow: what becomes of a string in the
    settings of the one that is re-pointed, and of one elsewhere that names the old version (another plugin's, an MCP server's command)."""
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
        put = lambda v: new_dir if v == old else follow(v) if follow else v

        def elsewhere(v):
            with contextlib.suppress(Refuse):  # a pattern, or a file the new version does not have: not judged, it stays
                return v if v in pkgs or not follow else follow(v)
            return v
        out = _strings(text, 0, s, elsewhere) + _strings(text, s, e, put) + _strings(text, e, len(text), elsewhere)
        want = _mapped(want, elsewhere)
        want["plugins"][at] = _mapped(plugins[at], put)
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
def locked(state_dir, seconds=None):
    """One writer at a time. With `seconds`, gives up after that long: what starts the service must not wait on what restarts it."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(state_dir, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.time() + (seconds or 0)
        while seconds is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= end:
                    raise Refuse("another oc-try is at work")
                time.sleep(0.1)
        else:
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


def value_of(item):
    """What an item holds now: a file's hash, a link's target; None when it is not there."""
    if item["kind"] == "link":
        return os.readlink(item["path"]) if os.path.islink(item["path"]) else None
    try:
        with open(item["path"], "rb") as f:
            return sha(f.read())
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refuse("cannot read %s: %s" % (item["path"], e.strerror))


def set_link(path, target):
    tmp = "%s.oc-try-%s" % (path, os.urandom(4).hex())
    os.symlink(target, tmp)
    os.rename(tmp, path)


def put_item(item, value, data=None):
    """Make the item hold `value`: a link's target, or a file with this data; None takes it away."""
    if value is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(item["path"])
    elif item["kind"] == "link":
        set_link(item["path"], value)
    else:
        os.makedirs(os.path.dirname(item["path"]), exist_ok=True)
        atomic_write(item["path"], data, int(item["mode"], 8))


def make_item(path, post=None, link=None, pre=None):
    """An item of a change: what is there now (or `pre`, bytes or False for nothing) and what is to be there. -> (item, pre bytes)"""
    if link is not None:
        return {"path": path, "kind": "link", "pre": os.readlink(path) if os.path.islink(path) else None, "post": link}, None
    if pre is None:
        pre = read_bytes(path) if os.path.exists(path) else False
    mode = stat.S_IMODE(os.stat(path).st_mode) if os.path.exists(path) else 0o600 if "/.config/" in path else 0o644
    return {"path": path, "kind": "file", "pre": None if pre is False else sha(pre), "post": None if post is None else sha(post),
            "mode": "%04o" % mode}, None if pre is False else pre


def pre_path(state_dir, rec, n):
    return os.path.join(change_dir(state_dir, rec["id"]), "preimage" if n == 0 else "preimage-%d" % n)


def put_back(state_dir, rec):
    """'reverted', 'already' (everything holds its pre-image) or 'conflict' (something holds neither: nothing is touched)."""
    todo = []
    try:
        for n, item in enumerate(rec["items"]):
            data, now = None, value_of(item)
            if item["kind"] == "file" and item["pre"] is not None:
                data = read_bytes(pre_path(state_dir, rec, n))
                if sha(data) != item["pre"]:
                    return "conflict"
            if now == item["pre"]:
                continue
            if now != item["post"]:
                return "conflict"
            todo.append((n, item, data))
    except Refuse:
        return "conflict"
    for n, item, data in todo:  # what is taken out stays in the change's folder, to be looked at and mended
        if item["kind"] == "file" and item["post"] is not None:
            atomic_write(pre_path(state_dir, rec, n).replace("preimage", "taken-out"), read_bytes(item["path"]), 0o600)
        put_item(item, item["pre"], data)
    return "reverted" if todo else "already"


def settle(state_dir, rec, by, why=None, **more):
    """Put the pre-images back under the hash condition and record the outcome. Call with the lock held."""
    outcome = put_back(state_dir, rec)
    event = {"by": by, "outcome": outcome, **more}
    if why:
        event["why"] = why
    if outcome == "conflict":
        event["note"] = "a file holds neither the applied content nor the pre-image; left untouched"
    save(state_dir, rec, event, state="conflict" if outcome == "conflict" else "reverted")
    return outcome


def changes(state_dir):
    """Every recorded change, oldest first."""
    found = []
    for name in sorted(os.listdir(state_dir)) if os.path.isdir(state_dir) else []:
        if os.path.isfile(os.path.join(state_dir, name, "apply.json")):
            with contextlib.suppress(Refuse):
                found.append(load(state_dir, name))
    return [r for r in found if "made" in r]  # oc-try 0.1 kept its records another way: they are history


def on_trial(state_dir):
    return [rec for rec in changes(state_dir) if rec["state"] == "applied"]


# ---------------------------------------------------------------- live API

class Api:
    """An OpenCode server. It answers per location (a directory): a request names one with
    the query parameter location[directory]; without it the server uses its own working directory."""

    def __init__(self, url, password, location=None):
        self.url, self.password = url.rstrip("/"), password
        self.query = "?" + urllib.parse.urlencode({"location[directory]": location}) if location else ""
        self.auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path, timeout=10):
        request = urllib.request.Request(self.url + path + self.query, headers={"authorization": self.auth})
        return self.answer(request, timeout)

    def answer(self, request, timeout):
        with self.opener.open(request, timeout=timeout) as response:
            body = json.loads(response.read() or b"null")
        return body["data"] if isinstance(body, dict) and "data" in body else body

    def post(self, path, body, timeout=15):
        return self.answer(urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST", headers={
            "authorization": self.auth, "content-type": "application/json"}), timeout)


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


ABLE = ("read", "edit", "shell", "execute", "self_change")  # what an agent needs to put right what it changed
GONE = ["the agent itself"]


def denied(api, agent):
    """Which of those the agent's rules take away wholly (the last rule that names a tool decides, as in Core); None: cannot be told."""
    if not agent:
        return None
    try:
        found = [a for a in api.get("/api/agent") if a.get("id") == agent]
    except Exception:
        return None
    if not found:
        return GONE
    out = []
    for tool in ABLE:
        rules = [r for r in found[0].get("permissions") or [] if fnmatch.fnmatchcase(tool, str(r.get("action", "")))]
        if rules and rules[-1].get("resource") == "*" and rules[-1].get("effect") == "deny":
            out.append(tool)
    return out


def live_state(api, agent=None):
    """({plugin key: (status, error)}, {mcp server: status}, tools taken from the agent); a local plugin's key is its entry file."""
    plugins = {}
    for p in api.get("/api/plugin"):
        source, state = p.get("source", {}), p.get("state", {})
        key = source.get("path") if source.get("type") == "local" else p.get("id")
        plugins[key or json.dumps(source, sort_keys=True)] = (state.get("status"), state.get("error"))
    mcp = {s["name"]: s.get("status", {}).get("status") for s in api.get("/api/mcp")}
    return plugins, mcp, denied(api, agent)


def under(path, folder):
    """A loaded plugin is listed by its entry file, one that failed to load by its directory."""
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def expected(live_doc, doc, agent=None):
    """What the live service must show once `doc` is in force instead of `live_doc`."""
    plugins = lambda d: d.get("plugins", []) if isinstance(d, dict) and isinstance(d.get("plugins", []), list) else []
    servers = lambda d: ((d.get("mcp") or {}).get("servers") or {}) if isinstance(d, dict) and isinstance(d.get("mcp") or {}, dict) else {}
    # A server the candidate removes or switches off is meant to go: Core reports an explicit `disabled: true` as
    # "disabled", which is the change asked for, not a lost connection.
    off = {n for n, e in servers(doc).items() if isinstance(e, dict) and e.get("disabled") is True}
    old, new = plugins(live_doc), plugins(doc)
    local = lambda p: isinstance(p, str) and p.startswith("/")
    return {"active": [pkg(e) for e in new if e not in old and local(pkg(e))],
            "gone": [p for p in map(pkg, old) if p not in list(map(pkg, new)) and local(p)],
            "mcp_may_go": sorted((set(servers(live_doc)) - set(servers(doc))) | off),
            "connect": sorted(n for n, e in servers(doc).items() if n not in off and servers(live_doc).get(n) != e), "agent": agent}


def judge(api, before, expect):
    """(problems, final): what is wrong on the live service now; final means waiting will not help."""
    try:
        plugins, mcp, lost = live_state(api, expect.get("agent"))
    except Exception as e:
        return ["the live API did not answer: %s" % type(e).__name__], False
    problems, final = [], False
    for d in expect["active"]:
        states = [v for k, v in plugins.items() if under(k, d)]
        if not states:
            problems.append("plugin %s is not loaded" % d)
        for status, error in states:
            if status != "active":
                problems.append("plugin %s is %s: %s" % (d, status, str(error)[:300]))
                final = True
    for d in expect["gone"]:
        if any(under(k, d) for k in plugins):
            problems.append("plugin %s is still loaded" % d)
    for key, (status, _) in before[0].items():
        if status != "active" or any(under(key, d) for d in expect["gone"]):
            continue
        now = plugins.get(key)
        if now is None:
            problems.append("plugin %s was active and is now missing" % key)
        elif now[0] != "active":
            problems.append("plugin %s was active and is now %s: %s" % (key, now[0], str(now[1])[:300]))
            final = True
    for name, status in before[1].items():
        if status == "connected" and name not in expect["mcp_may_go"] and mcp.get(name) != "connected":
            problems.append("MCP server %s was connected and is now %s" % (name, mcp.get(name, "gone")))
    for name in expect.get("connect", []):  # one that waits for the person's sign-in is there as far as it can be
        if mcp.get(name) not in ("connected", "needs_auth") and before[1].get(name) != "connected":
            problems.append("MCP server %s is %s" % (name, mcp.get(name, "not there")))
    taken = [t for t in lost or [] if t not in ((before[2] if len(before) > 2 else None) or [])]
    if taken == GONE and before[2:] and before[2] is not None:
        problems.append("agent %s is not there" % expect["agent"])  # just after a start it is not there yet
    elif taken and before[2:] and before[2] is not None:
        problems.append("agent %s may no longer use %s: it could not put this right" % (expect["agent"], ", ".join(taken)))
        final = True
    return problems, final


def watch(api, before, expect, timeout, settle_s):
    time.sleep(settle_s)
    end = time.time() + timeout
    while True:
        problems, final = judge(api, before, expect)
        if not problems or final or time.time() >= end:
            return problems
        time.sleep(0.5)


# ---------------------------------------------------------------- the window

QUIET_LOG_S, AFTER_KEY_S, NO_WORD_S, SHUT_S = 1.2, 0.7, 12, 40  # how long its log must be still, what is watched after the key, when it is asked without a word of its log, the end
ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[ -/]*[0-~])")


def has(folder, *names):
    """Whether a plugin's folder has an entry of one of these names, as Core looks for it: `tui` is its part in the window, `server` or `index` the one
    in the service."""
    return any(os.path.isfile(os.path.join(folder, at + e)) for n in names for at in (n, os.path.join(n, "index")) for e in CODE)


def windows_own(folder):
    """A plugin with nothing for the service: only the window's own list brings it in."""
    return has(folder, "tui") and not has(folder, "server", "index")


def family(pid):
    """A process and all that it started: [(pid, start ticks)]."""
    kids, out = {}, [(pid, None)]
    for p in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError, IndexError):
            with open("/proc/%s/stat" % p) as f:
                rest = f.read().rsplit(")", 1)[1].split()
            kids.setdefault(int(rest[1]), []).append((int(p), rest[19]))
    for one, _ in out:
        out += kids.get(one, [])
    return out[1:]


def as_text(drawn):
    """What a window drew as lines of text: a jump within a row is a gap between words, one to the next row begins a line, one elsewhere a paragraph."""
    row = [0]

    def seam(m):
        at = re.fullmatch(r"\x1b\[(\d+);\d+H", m.group())
        if not at:
            return ""
        step, row[0] = int(at[1]) - row[0], int(at[1])
        return " " if not step else "\n" if step == 1 else "\n\n"
    return re.sub("\n{2,}", "\n\n", "\n".join(" ".join(x.split()) for x in ESCAPES.sub(seam, drawn).replace("\0", "").splitlines())).strip()


def scratch_folder(prefix):
    """(a folder for a while, what holds it): held by this process and whom it hands that on to, for as long as one of them lives. Those nobody holds
    any more, because their program was killed before it could clean up, are taken away first."""
    for held in glob.glob(os.path.join(tempfile.gettempdir(), "oc-try-*", "held")):
        with contextlib.suppress(OSError), open(held, "rb") as f:
            if os.fstat(f.fileno()).st_uid == os.getuid():
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(os.path.dirname(held), ignore_errors=True)
    root = tempfile.mkdtemp(prefix=prefix)
    fd = os.open(os.path.join(root, "taking"), os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.rename(os.path.join(root, "taking"), os.path.join(root, "held"))
    return root, fd


def look(command, env, password):
    """Open OpenCode's window on a terminal of its own, as a person does, press a key, close it. It only reads from the server, and what it keeps goes to a
    folder of this look. -> {opens: True, False, or None when there is nothing to open; why; parts: {plugin: what is wrong with its part in the window}}"""
    (root, held), got, began, started, code = scratch_folder("oc-try-window-"), [], time.time(), [], None
    env = {k: v for k, v in env.items() if k not in ("NO_COLOR", "DISPLAY", "WAYLAND_DISPLAY") and (not k.startswith("OPENCODE_") or k.startswith(("OPENCODE_OWNER_", "OPENCODE_CONFIG_")))}
    env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor", "OPENCODE_PASSWORD": password, "OPENCODE_DATA_ROOT": root, "OPENCODE_DB": os.path.join(root, "opencode.db"),
                **{"XDG_%s_HOME" % n: os.path.join(root, n.lower()) for n in ("DATA", "STATE", "CACHE")}})
    main, inner = pty.openpty()

    def read(wait):
        """Whether it drew something; what it drew is kept."""
        with contextlib.suppress(OSError):  # it has let go of its terminal
            if select.select([main], [], [], wait)[0]:
                got.append(os.read(main, 65536))
                return True
            return False

    def log():
        out = []
        for at, _, names in os.walk(root):
            for name in names:
                if name.endswith(".log"):
                    with contextlib.suppress(OSError), open(os.path.join(at, name), errors="replace") as f:
                        out.append(f.read())
        return "\n".join(out)

    try:
        fcntl.ioctl(inner, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 180, 0, 0))
        p = subprocess.Popen(command, env=env, cwd=root, stdin=inner, stdout=inner, stderr=inner, start_new_session=True, pass_fds=(held,))
    except OSError as e:
        os.close(main)
        shutil.rmtree(root, ignore_errors=True)
        os.close(held)
        return {"opens": None, "why": "%s cannot be started: %s" % (command[0], e.strerror), "parts": {}}
    finally:
        os.close(inner)
    try:
        pressed = heard = counted = None
        since = again = began
        while p.poll() is None and time.time() - began < SHUT_S and not (heard and time.time() - heard > AFTER_KEY_S):
            drew = read(0.1)
            if drew is None:
                time.sleep(0.1)
            elif drew and pressed and not heard:
                heard = time.time()
            if got and not pressed and time.time() >= again:
                again, said = time.time() + 0.3, log()
                now = [said.count("plugin reconciliation " + x) for x in ("started", "completed")]
                if now != counted:
                    counted, since = now, time.time()
                # Its plugins are in, as its log says; one whose log does not say it, or never says it, is given time.
                if now[1] and now[0] == now[1] and time.time() - since > QUIET_LOG_S or time.time() - began > NO_WORD_S:
                    os.write(main, b"x")
                    pressed = time.time()
        code, started = p.poll(), family(p.pid)
        if code is None:
            os.killpg(p.pid, signal.SIGTERM)
        end = time.time() + 3
        while read(0.1) or p.poll() is None and time.time() < end:
            pass
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        for one, ticks in started:  # a window that hangs hears nothing, and the program a person starts puts it in a session of its own
            with contextlib.suppress(OSError, IndexError):
                if age_of(one)[0] == ticks:
                    os.kill(one, signal.SIGKILL)
        p.wait()
        os.close(main)
        said = log()
        shutil.rmtree(root, ignore_errors=True)
        os.close(held)
    drawn, parts = b"".join(got).decode("utf-8", "replace"), {}
    text, last = as_text(drawn), drawn.rsplit("\x1b[?1049l", 1)[-1]  # what it said when its own screen was gone; what stood on that screen is no reason
    for line in said.splitlines():
        if 'message="plugin operation failed"' in line:
            field = lambda n: next(iter(re.findall(r'(?<=\s)%s=("(?:[^"\\]|\\.)*"|\S+)' % n, line)), "").strip('"')
            parts[field("target") or field("plugin")] = field("error")[:300]
    for name, where, why in re.findall(r"(\S+)\s+crashed\s+in\s+(slot\s+\S+|route):\s*([^\n]*(?:\n[^\n]+){0,2})", text):
        parts[name] = "it could not draw (%s): %s" % (" ".join(where.split()), " ".join(re.sub("[\u2500-\u259f]", " ", why).split())[:200])
    why = "it ended by itself with %s%s" % (code, ": " + " ".join(as_text(last).split())[-400:] if last.strip() and "\x1b[?1049h" not in last else "") if code is not None else "it drew nothing" if not got else None if heard else "it does not answer the keyboard"
    return {"opens": why is None, **({"why": why} if why else {}), "parts": parts, "s": round(time.time() - began, 1)}


def look_live(api, where=None):
    """The window a person gets: opened with the program they start, on the running service, in a folder it has loaded."""
    if not where:
        try:
            where = next(x["directory"] for x in api.get("/api/experimental/runtime/catalog")["locations"] if os.path.isdir(x["directory"]))
        except Exception:
            where = HOME
    return look([LAUNCHER, "--server", api.url, where], dict(os.environ, HOME=HOME, OPENCODE_CONFIG_DIR=GLOBAL_CONFIG_DIR), api.password)


def opened_before(state_dir):
    """What is known of the window without a look: that it opened on the last set that worked."""
    sets = read_state(state_dir, "good/sets.json", [])
    return {"opens": True, "parts": {}} if sets and sets[0].get("window") else None


def window_trouble(api, before, where=None):
    """What is wrong with the window now and was not `before`. One that does not open is opened once more before that is said."""
    if not before or not before["opens"]:
        return []
    now = look_live(api, where)
    if now["opens"] is False:
        now = look_live(api, where)
    if now["opens"] is False:
        return ["OpenCode's window does not open any more: " + now["why"]]
    return ["%s does not work in OpenCode's window: %s" % x for x in now["parts"].items() if x[0] not in before["parts"]]


# ---------------------------------------------------------------- the service and its unit

def sc(*args, seconds=20):
    try:
        r = subprocess.run(["systemctl", "--user", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=seconds)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def unit_of(cgroup):
    """The service unit a process belongs to, from its cgroup file."""
    try:
        with open(cgroup) as f:
            names = [n for n in f.read().strip().split("::", 1)[-1].split("/") if n.endswith(".service") and not n.startswith("user@")]
        return names[-1] if names else None
    except OSError:
        return None


def age_of(pid):
    """(start ticks, seconds since) of a process; raises OSError when it is gone."""
    with open("/proc/%d/stat" % pid) as f:
        started = f.read().rsplit(")", 1)[1].split()[19]
    with open("/proc/uptime") as f:
        return started, float(f.read().split()[0]) - int(started) / os.sysconf("SC_CLK_TCK")


def service(state_dir=None):
    """The running service this home records: {api, pid, unit, age}, or None. `unit` is only ever one whose main process it is,
    so nothing that runs elsewhere (another home, production seen from a test) can be restarted for it. With `state_dir`, also one
    that hangs before it has said where it listens: the unit `boot` saw start, without an api."""
    try:
        with open(SERVICE_FILE) as f:
            record = json.load(f)
        pid = int(record["pid"])
        started, age = age_of(pid)
        if record.get("start") and str(record["start"]) != started:
            raise ValueError("another process has that number now")
        url = record.get("url") or "http://%s:%s" % (record.get("hostname", "127.0.0.1"), record["port"])
        api = Api(url, record["password"])
    except (OSError, ValueError, KeyError, IndexError):
        unit = read_state(state_dir, "watch.json", {}).get("unit") if state_dir else None
        pid = sc("show", unit, "-p", "MainPID", "--value") if unit else None
        try:
            return {"api": None, "pid": int(pid), "unit": unit, "age": age_of(int(pid))[1]} if pid and int(pid) else None
        except (OSError, ValueError, IndexError):
            return None
    unit = unit_of("/proc/%d/cgroup" % pid)
    if unit and sc("show", unit, "-p", "MainPID", "--value") != str(pid):
        unit = None
    return {"api": api, "pid": pid, "unit": unit, "age": age}


def fallen(state_dir):
    """The service, as `service` gives it, when it does not run though nobody stopped it: its unit cannot be read, or fails at every start. None too while nothing wants it (nobody has signed in)."""
    unit = read_state(state_dir, "watch.json", {}).get("unit")  # as `boot` saw it
    has = dict(x.split("=", 1) for x in (sc("show", unit, "-p", "LoadState,ActiveState,SubState,WantedBy") or "").splitlines() if "=" in x) if unit else {}
    if has.get("LoadState") not in ("bad-setting", "error") and has.get("ActiveState") != "failed" and has.get("SubState") not in ("auto-restart", "start-pre"):
        return None
    wanted = has.get("WantedBy", "").split()
    return None if wanted and not any(sc("is-active", t) for t in wanted) else {"api": None, "pid": 0, "unit": unit, "age": float("inf")}


def service_at(url, state_dir=None):
    """That service if the change was made on it. A change made on another server (a test's, a scratch one) never touches this one."""
    s = service(state_dir)
    return s if s and (s["api"] is None or s["api"].url == url) else None


def mine(state_dir):
    """`boot` and `tend` act on this home's service: from the person's own home only with the records that belong to it."""
    if HOME == pwd.getpwuid(os.getuid()).pw_dir and state_dir != DEFAULT_STATE:
        raise Refuse("%s is not where this home keeps its changes" % state_dir)


def answers(s, timeout=20):
    try:
        s["api"].get("/api/info", timeout=timeout)  # without an api: no
        return True
    except Exception:
        return False


def revive(s):
    """Restart a service that runs and does not answer; one that hears no signal is not waited for. -> what was done, or None."""
    if not s or not s["unit"] or sc("restart", "--no-block", s["unit"]) is None:
        return None
    for _ in range(20):
        time.sleep(0.5)
        if sc("show", s["unit"], "-p", "MainPID", "--value") != str(s["pid"]):
            return "restarted " + s["unit"]
    if not s["pid"]:
        return "asked to start %s, which has not started yet" % s["unit"]
    sc("kill", "--kill-whom=main", "--signal=KILL", s["unit"])
    return "restarted " + s["unit"] + " (it heard no signal)"


def bring_up(unit, old_pid, timeout):
    """Restart the unit and wait for another process that answers. -> that service, or None."""
    sc("daemon-reload")
    sc("reset-failed", unit)
    if sc("restart", "--no-block", unit) is None:
        return None
    end = time.time() + timeout
    while time.time() < end:
        s = service()
        if s and s["pid"] != old_pid and s["unit"] == unit and answers(s, 8):
            return s
        time.sleep(1)
    return None


def runs_this(s, files):
    """Whether the running service is what these files make: a version or a unit changed since it started is not proven by it."""
    if os.path.islink(RUNTIME_LINK) and not under(os.path.realpath("/proc/%d/exe" % s["pid"]), os.path.realpath(RUNTIME_LINK)):
        return False
    return not any(os.stat(f).st_mtime > time.time() - s["age"] for f in files if under(f, os.path.realpath(UNIT_DIR)))


def ended_well(api, since):
    """How the turns that ended since then ended: True when one did well, False when all failed, None when there was none."""
    turns = [t for t in api.get("/api/session?limit=20") if ((t.get("time") or {}).get("idle") or 0) / 1000 > since]
    return any(t.get("outcome") == "succeeded" for t in turns) if turns else None


def updating():
    """An `ocsvc update` runs: it has its own way back."""
    listed = sc("list-units", "ocsvc-update-*.service", "--no-legend", "--plain")
    return bool(listed)


def say(title, text):
    """Tell the person on their desktop; only from their own home."""
    if HOME != pwd.getpwuid(os.getuid()).pw_dir or not shutil.which("notify-send"):
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["notify-send", "-a", "OpenCode", "-u", "critical", title, text], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- the sets that really worked

def along(path, links):
    """Where a path really leads; each link of this person's own on the way there is added to `links`."""
    todo, at = os.path.abspath(path).strip("/").split("/"), "/"
    for _ in range(400):
        if not todo:
            break
        at = os.path.join(at, todo.pop(0))
        if os.path.islink(at):
            if os.lstat(at).st_uid == os.getuid():
                links.add(at)
            todo, at = os.path.normpath(os.path.join(os.path.dirname(at), os.readlink(at))).strip("/").split("/") + todo, "/"
    return at


def by_presence():
    """The folders whose files count by merely being there."""
    return [os.path.realpath(d) for d in [os.path.join(GLOBAL_CONFIG_DIR, n) for n in ("agent", "agents", "plugin", "plugins")]
            + [os.path.join(UNIT_DIR, UNIT + ".d")]]


def own_paths():
    """(files, links): everything that can keep OpenCode from working: its configuration, what it loads from there by itself, the
    code the configuration names, its unit, its version. Files by where they really are, so a link and what is behind it stay apart."""
    links = set()
    files = [along(os.path.join(GLOBAL_CONFIG_DIR, n), links) for n in OWN_NAMES] + [along(os.path.join(UNIT_DIR, UNIT), links)]
    folders = by_presence()
    for link in (RUNTIME_LINK, LAUNCHER, NET):
        along(link, links)
    for name in (*OWN_NAMES[:2], WINDOW):
        with contextlib.suppress(Refuse):
            folders += [along(at, links) for at in named_folders(read_doc(os.path.join(GLOBAL_CONFIG_DIR, name))[1])]
    for folder in folders:
        inside = []
        for at, dirs, names in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "__pycache__")]
            inside += [os.path.join(at, n) for n in names if not os.path.islink(os.path.join(at, n))]
            if len(inside) > 3000:  # a working tree, not a release: only its place is kept
                inside = []
                break
        files += inside
    return [f for f in dict.fromkeys(files) if os.path.isfile(f)], sorted(links)


def own_set(state_dir):
    """{path: [sha, mode]} of the files and {link: target} as they are now, with their common hash. Hashes are kept by size and time."""
    known_at = os.path.join(state_dir, "good", "hashes.json")
    try:
        with open(known_at) as f:
            known = json.load(f)
    except (OSError, ValueError):
        known = {}
    files, seen = {}, {}
    paths, links = own_paths()
    for path in paths:
        with contextlib.suppress(OSError, Refuse):
            st = os.stat(path)
            if st.st_size > 64 << 20:
                continue
            key = [st.st_size, st.st_mtime_ns, st.st_ino]
            was = known.get(path)
            digest = was[1] if was and was[0] == key else sha(read_bytes(path))
            seen[path], files[path] = [key, digest], [digest, "%04o" % stat.S_IMODE(st.st_mode)]
    if seen != known:
        os.makedirs(os.path.dirname(known_at), mode=0o700, exist_ok=True)
        atomic_write(known_at, json.dumps(seen).encode(), 0o600)
    links = {l: os.readlink(l) for l in links}
    return {"files": files, "links": links, "hash": sha(json.dumps([files, links], sort_keys=True).encode())}


def read_state(state_dir, name, empty):
    try:
        with open(os.path.join(state_dir, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return empty


def write_state(state_dir, name, value):
    path = os.path.join(state_dir, name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    atomic_write(path, json.dumps(value, indent=1, ensure_ascii=False).encode(), 0o600)


def keep_set(state_dir, now, at):
    """Put the set as it is now first among those that worked: a copy of each file, by its hash."""
    objects = os.path.join(state_dir, "good", "objects")
    os.makedirs(objects, mode=0o700, exist_ok=True)
    for path, (digest, _) in now["files"].items():
        if not os.path.exists(os.path.join(objects, digest)):
            data = read_bytes(path)
            if sha(data) != digest:
                return False  # it changed while it was read: the next look takes it
            atomic_write(os.path.join(objects, digest), data, 0o600)
    sets = [dict(now, at=at)] + [x for x in read_state(state_dir, "good/sets.json", []) if x["hash"] != now["hash"]]
    write_state(state_dir, "good/sets.json", sets[:KEEP_SETS])
    wanted = {digest for x in sets[:KEEP_SETS] for digest, _ in x["files"].values()}
    for name in os.listdir(objects):
        if name not in wanted:
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(objects, name))
    return True


def named_folders(doc):
    """Where the plugins are that a configuration names by their place."""
    return [pkg(e) for e in doc["plugins"] if isinstance(pkg(e), str) and pkg(e).startswith("/")] if isinstance(doc, dict) and isinstance(doc.get("plugins"), list) else []


def whole(state_dir, row):
    """Whether all that a set which worked needs is still there: what its links lead to, the copies of its files, the plugins it names. (Old versions get cleared away.)"""
    copy = lambda digest: os.path.join(state_dir, "good", "objects", digest)
    need = [os.path.join(os.path.dirname(link), to) for link, to in row["links"].items()] + [copy(digest) for digest, _ in row["files"].values()]
    for path in {along(os.path.join(GLOBAL_CONFIG_DIR, n), set()) for n in (*OWN_NAMES[:2], WINDOW)} & row["files"].keys():
        with contextlib.suppress(Refuse):
            need += named_folders(read_doc(copy(row["files"][path][0]))[1])
    return all(map(os.path.exists, need))


def take_set(state_dir, wanted, why, by):
    """Make the files and links what they were in a set that worked. What is taken out is kept beside, in broken/<time>."""
    aside = os.path.join(state_dir, "broken", time.strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(2).hex())
    back, missing = [], []

    def lay_aside(path):
        os.makedirs(os.path.dirname(aside + path), mode=0o700, exist_ok=True)
        atomic_write(aside + path, read_bytes(path), 0o600)

    presence, config = by_presence(), os.path.realpath(GLOBAL_CONFIG_DIR)
    for path in own_paths()[0]:  # what came since and counts by being there
        if path not in wanted["files"] and (any(under(path, d) for d in presence) or os.path.dirname(path) == config):
            lay_aside(path)
            os.unlink(path)
            back.append(path + " (taken away)")
    for path, (digest, mode) in sorted(wanted["files"].items()):
        item = {"path": path, "kind": "file", "mode": mode}
        with contextlib.suppress(Refuse):
            if value_of(item) == digest:
                continue
        try:
            data = read_bytes(os.path.join(state_dir, "good", "objects", digest))
        except Refuse:
            missing.append(path)
            continue
        if os.path.exists(path):
            lay_aside(path)
        put_item(item, digest, data)
        back.append(path)
    for path, target in sorted(wanted["links"].items()):
        was = os.readlink(path) if os.path.islink(path) else None
        if was == target:
            continue
        if not os.path.exists(os.path.join(os.path.dirname(path), target)) or was is None and os.path.exists(path):
            missing.append("%s -> %s" % (path, target))
            continue
        set_link(path, target)
        back.append("%s (was %s)" % (path, was or "not there"))
    if any(under(p.split(" (")[0], os.path.realpath(UNIT_DIR)) for p in back):
        sc("daemon-reload")
    row = {"at": iso(time.time()), "ts": time.time(), "by": by, "why": why, "set": wanted["hash"][:12], "worked_at": iso(wanted["at"]), "put_back": back,
           "taken_out": aside if os.path.isdir(aside) else None, "missing": missing}
    if back:
        write_state(state_dir, "restored.json", (read_state(state_dir, "restored.json", []) + [row])[-50:])
        say("OpenCode 出了问题，已退回上一套能用的版本", "退回了 %d 处，时间是 %s 的那一套。换下来的都留着：%s" % (
            len(back), time.strftime("%m-%d %H:%M", time.localtime(wanted["at"])), row["taken_out"] or state_dir))
    return row


def step_back(state_dir, w, why, by):
    """One step back: a change nobody confirmed, else the last set that worked, else (that one failing too) the one before; first those that are still whole.
    -> what was put back, [] when there is nothing to put back. Call with the lock held."""
    done = [{"change": r["id"], "files": [i["path"] for i in r["items"]]} for r in on_trial(state_dir) if settle(state_dir, r, by, why) == "reverted"]
    if done:
        say("OpenCode 出了问题，刚才的改动已放回", "共 %d 处改动。经过记在 oc-try status 里。" % len(done))
        return done
    now, sets = own_set(state_dir), read_state(state_dir, "good/sets.json", [])
    at = next((i for i, x in enumerate(sets) if x["hash"] == now["hash"]), -1)
    if at >= 0:  # the set that worked is what fails: once may be chance
        again = time.time() - w.get("failed", {}).get(now["hash"], 0) < AGAIN_S
        w["failed"] = {now["hash"]: time.time()}
        if not again:
            return []
    at = next((i for i in range(at + 1, len(sets)) if whole(state_dir, sets[i])), at + 1)
    if at >= len(sets):
        return []
    row = take_set(state_dir, sets[at], why, by)
    write_state(state_dir, "good/sets.json", sets[at + bool(row["missing"] or not row["put_back"]):])  # one that cannot be reached is not tried again
    return [row] if row["put_back"] else []


def config_problem():
    """Why the global configuration would give the service nothing at all, or None."""
    for name in OWN_NAMES[:2]:
        path = os.path.join(GLOBAL_CONFIG_DIR, name)
        if os.path.exists(path):
            try:
                doc, why = read_doc(path)[1:]
            except Refuse as e:
                return str(e)
            if doc is None:
                return "%s: %s" % (name, why)
            wrong = [x for x in shape_problems(doc)[0] if x.startswith(("the config is not", "plugins is not", "mcp is not"))]
            if wrong:
                return "%s: %s" % (name, wrong[0])
    return None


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


class Scratch:
    """A private OpenCode holding only these plugin entries and MCP servers, and this for its window: directories, port, password and (without `db`) session
    database of its own."""

    def __init__(self, elf, entries, servers, timeout, more=None, window=None, db=None):
        self.elf, self.entries, self.servers, self.more, self.window, self.end = elf, entries, servers, more or {}, window, time.time() + timeout
        self.root, self.held = scratch_folder("oc-try-")
        self.proc, self.log_path, self.db = None, os.path.join(self.root, "serve.log"), db or os.path.join(self.root, "opencode.db")

    def __enter__(self):
        paths = {n: os.path.join(self.root, n) for n in ("config", "data", "cache", "state", "home", "workspace")}
        config_dir = os.path.join(paths["config"], "opencode")
        for d in list(paths.values()) + [config_dir]:
            os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(config_dir, "opencode.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"plugins": self.entries, "mcp": {"servers": self.servers}, "update": "disable", "snapshots": False, **self.more}, f)
        if self.window is not None:
            atomic_write(os.path.join(config_dir, WINDOW), json.dumps(self.window).encode(), 0o600)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.env = {"PATH": os.path.join(HOME, ".bun/bin") + ":/usr/bin:/bin", "LANG": "C.UTF-8", "NO_COLOR": "1",
                    "HOME": paths["home"], "OPENCODE_CONFIG_DIR": config_dir, "OPENCODE_DATA_ROOT": paths["data"], "OPENCODE_DB": self.db,
                    "XDG_CONFIG_HOME": paths["config"], "XDG_DATA_HOME": paths["data"], "XDG_CACHE_HOME": paths["cache"],
                    "XDG_STATE_HOME": paths["state"], "OPENCODE_EXECUTION_JOURNAL": "shadow"}
        self.workspace = paths["workspace"]
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen([self.elf, "serve", "--port", str(port), "--hostname", "127.0.0.1"], env=self.env,
                                         cwd=self.workspace, stdin=subprocess.DEVNULL, stdout=log,
                                         stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(self.held,))
        return self

    def waiting(self, what):
        if self.proc.poll() is not None:
            raise Refuse("the scratch server exited with code %s while %s" % (self.proc.returncode, what))
        if time.time() >= self.end:
            raise Refuse("timed out while %s" % what)
        time.sleep(0.3)

    def ready(self):
        """Its version, once it answers."""
        while True:
            text = read_bytes(self.log_path).decode("utf-8", "replace")
            if "server listening on http://" in text and "server password " in text:
                break
            self.waiting("waiting for the scratch server to start")
        self.url = "http://" + text.split("server listening on http://", 1)[1].split()[0]
        self.password = text.split("server password ", 1)[1].split()[0]
        self.api = Api(self.url, self.password)
        while True:
            try:
                return self.api.get("/api/info").get("version")
            except Exception:
                self.waiting("waiting for the scratch server to answer")

    def look(self):
        """What is wrong with its window, as it opens and with a session in it (what a plugin adds beside a session is drawn only there)."""
        session = self.api.post("/api/session", {"location": {"directory": self.workspace}})["id"]
        with concurrent.futures.ThreadPoolExecutor(2) as both:
            seen = list(both.map(lambda more: look([self.elf, "--server", self.url, *more, self.workspace], self.env, self.password), ([], ["--session", session])))
        shut = ["OpenCode's window does not open with it: " + x["why"] for x in seen if not x["opens"]]
        return shut[:1] or ["%s does not work in OpenCode's window: %s" % x for x in {**seen[1]["parts"], **seen[0]["parts"]}.items()]

    def __exit__(self, _, error, __):
        if self.proc is not None and self.proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(15)
        self.bad_lines, said = [], []
        for folder, _, files in os.walk(self.root):
            for name in files:
                if name.endswith(".log"):
                    with open(os.path.join(folder, name), "rb") as f:
                        for line in f.read().decode("utf-8", "replace").splitlines():
                            if any(bad in line for bad in LOG_BAD):
                                self.bad_lines.append(line.strip()[:300])
                            if " http.status=5" in line:  # what it answered is empty; why is only in here
                                said += re.findall(r' cause="(.{1,300}?)(?:\\n|"(?: |$))', line)
        shutil.rmtree(self.root, ignore_errors=True)
        os.close(self.held)
        self.removed = not os.path.exists(self.root)
        if isinstance(error, urllib.error.HTTPError) and said:
            raise Refuse("the scratch server answered %d: %s" % (error.code, said[-1]))


def scratch_check(elf, entries, servers, expect_tools, timeout, window=None, boot=False):
    """Boot a private server holding only `entries` and `servers`, no providers; report what loaded and what connected. Where the window has a part in it
    (`window`: what it is to read; a plugin's `tui`; a new version) it is opened too."""
    res = {"elf": elf, "plugins": [], "mcp": {}, "tools_checked": False, "missing_tools": [], "log_problems": [], "problems": []}
    box = Scratch(elf, entries, servers, timeout, window=window)
    try:
        ours = boot and os.path.isfile(SESSIONS)
        if ours:
            like_ours(box.db)
        with box:
            res["version"], api = box.ready(), box.api
            if ours:
                res["database_changes"] = sorted(made_of(box.db)[0] - made_of(SESSIONS)[0])
            dirs = [pkg(e) for e in entries]
            while True:
                listed = [p for p in api.get("/api/plugin") if p.get("source", {}).get("type") != "builtin"]
                paths_listed = [p["source"].get("path", "") for p in listed]
                if all(any(under(path, d) for path in paths_listed) for d in dirs if d.startswith("/")):
                    break
                try:
                    box.waiting("waiting for the candidate plugins to be listed")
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
            while servers:
                now = {x["name"]: x.get("status", {}) for x in api.get("/api/mcp")}
                res["mcp"] = {n: {k: str(v)[:300] for k, v in now.get(n, {"status": "not there"}).items()} for n in servers}
                if all(x.get("status") not in ("pending", "not there") for x in res["mcp"].values()):
                    break
                try:
                    box.waiting("waiting for the MCP servers to connect")
                except Refuse as e:
                    res["problems"].append(str(e))
                    break
            res["problems"] += ["MCP server %s is %s: %s" % (n, x.get("status"), x.get("error", "no reason given"))
                                for n, x in res["mcp"].items() if x.get("status") not in ("connected", "needs_auth")]
            # Until there is a tool list with nothing missing, ask again for a few seconds: one request can fail, the
            # location may not be listed yet, and a tool may register a moment after its plugin turns active.
            tools_until = min(box.end, time.time() + 5)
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
            if not res["problems"] and (window is not None or boot or any(has(d, "tui") for d in dirs)):
                res["problems"] += box.look()
                res["window"] = "opens and answers" if not res["problems"] else "does not work"
    except Refuse as e:
        res["problems"].append(str(e))
    except Exception as e:
        res["problems"].append("the scratch check failed: %s: %s" % (type(e).__name__, e))
    res["log_problems"], res["scratch_removed"] = box.bad_lines, box.removed
    if res["log_problems"]:
        res["problems"].append("the scratch server log has %d plugin or config failure lines" % len(res["log_problems"]))
    return res


# ---------------------------------------------------------------- the session database, when OpenCode itself is exchanged

def opened(path, how="ro"):
    return contextlib.closing(sqlite3.connect("file:%s?mode=%s" % (urllib.parse.quote(path), how), uri=True, timeout=5))


def made_of(path):
    """(the changes made to a session database so far, {table: {column: whether a row can be added without it}})"""
    with opened(path) as db:
        tables = [n for n, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        done = {i for i, in db.execute("SELECT id FROM migration")} if "migration" in tables else set()
        return done, {n: {c[1]: bool(not c[3] or c[4] is not None or c[5] and c[2].upper() == "INTEGER") for c in db.execute('PRAGMA table_info("%s")' % n)} for n in tables}


def like_ours(to):
    """The session database as it is, with nothing in it but the list of the changes made to it: what a new version finds when it starts here."""
    with opened(SESSIONS) as ours, opened(to, "rwc") as db, db:
        for sql, in ours.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type != 'table', rowid"):
            db.execute(sql)
        if "migration" in made_of(SESSIONS)[1]:
            db.executemany("INSERT INTO migration (id, time_completed) VALUES (?, ?)", ours.execute("SELECT id, time_completed FROM migration"))


def sessions_trouble(new, old, timeout):
    """Whether the version in use could go on with the session database once the new one has changed it: it writes a session, the new one is started on that, then
    it again. What it asks of the database is what it makes when there is none. -> what is wrong, or None"""
    root, held = scratch_folder("oc-try-sessions-")
    db, place = os.path.join(root, "opencode.db"), os.path.join(root, "workspace")
    os.mkdir(place)

    def run(elf, act=lambda api: None):
        with Scratch(elf, [], {}, timeout, db=db) as box:
            box.ready()
            return act(box.api)

    def write(api):
        session = api.post("/api/session", {"location": {"directory": place}})["id"]
        api.post("/api/session/%s/synthetic" % session, {"text": "the way back", "resume": False})
        return session, read(api, session)

    def read(api, session):
        return api.get("/api/session/" + session).get("title"), [(m["id"], m["type"], m.get("text")) for m in api.get("/api/session/%s/message" % session)]
    try:
        (session, said), needs = run(old, write), made_of(db)[1]
        run(new)
        has = made_of(db)[1]
        wrong = ["%s is gone" % t if t not in has else "%s.%s is gone" % (t, c) for t in needs for c in (needs[t] if t in has else [""]) if c not in has.get(t, {})]
        wrong += ["%s.%s has to be filled in and has no default" % (t, c) for t in needs if t in has for c, free in has[t].items() if c not in needs[t] and not free]
        if not wrong:
            try:
                now = run(old, lambda api: (read(api, session), write(api))[0])
                wrong = [] if now == said else ["what it wrote reads %r and no longer %r" % (now, said)]
            except Exception as e:
                wrong = ["it says %s" % (str(e) or type(e).__name__)]
    except Exception as e:
        return "whether the version in use could go on with the session database after it could not be tried: %s: %s" % (type(e).__name__, e)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        os.close(held)
    return wrong and ("OpenCode could not go back: this version changes the session database so that the one in use cannot go on with it (%s). Only add to it: new tables, and new columns that may stay "
                      "empty or have a default; leave what is there as it is. What the version in use no longer needs, a later version can take out." % "; ".join(wrong[:8])) or None


def changed_parts(doc, live_doc):
    """(plugin entries, MCP servers) of the candidate that are not in the live config as they stand."""
    live_plugins = live_doc.get("plugins", []) if isinstance(live_doc, dict) else []
    servers = lambda d: ((d.get("mcp") or {}).get("servers") or {}) if isinstance(d, dict) else {}
    return ([e for e in doc.get("plugins", []) if e not in live_plugins],
            {n: e for n, e in servers(doc).items() if servers(live_doc).get(n) != e and not (isinstance(e, dict) and e.get("disabled") is True)})


def unit_trouble(files):
    """What systemd would find wrong with the units that files belong to: [(path, as it was, as it is to be)], None for one that is not there. Nothing is written where it looks. -> what is new"""
    base, said = os.path.realpath(UNIT_DIR), []
    files = [(os.path.relpath(p, base), was, now) for p, was, now in ((os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p)), was, now) for p, was, now in files) if under(p, base)]
    units = {name.split("/")[0].removesuffix(".d") for name, _, _ in files} - {name for name, _, now in files if now is None and name != UNIT}
    for state in (1, 2) if units else ():
        with tempfile.TemporaryDirectory(prefix="oc-try-units-") as at:
            for one in files:
                to = os.path.join(at, "units", one[0])
                os.makedirs(os.path.dirname(to), exist_ok=True)
                os.symlink("/dev/null", to) if one[state] is None else atomic_write(to, one[state], 0o600)
            os.mkdir(os.path.join(at, "run"), 0o700)  # it opens a manager's door in there, in place of the one it finds: never this person's own runtime folder
            try:
                r = subprocess.run(["systemd-analyze", "--user", "verify", *sorted(units)], capture_output=True, text=True, timeout=30, env={
                    **{k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}, "XDG_RUNTIME_DIR": os.path.join(at, "run"),
                    "SYSTEMD_UNIT_PATH": ":".join((os.path.join(at, "units"), base, "/etc/systemd/user", "/usr/lib/systemd/user"))})
            except (OSError, subprocess.TimeoutExpired):
                return []
            said.append([line.replace(os.path.join(at, "units"), base) for line in (r.stdout + r.stderr).splitlines() if line.strip()])
    return [line for line in said[1] if line not in said[0]] if said else []


def preflight(doc, live_doc, args, scratch=True, boot=False, window=None):
    """Shape checks, then a scratch boot of the plugin entries and MCP servers that are not in the live config as they stand
    (with `boot`, also when there are none: it is the binary that is new; with `window`: what the window is to read)."""
    problems, missing = shape_problems(doc)
    if window is not None:
        problems += ["%s: %s" % (WINDOW, x) for x in shape_problems(window)[0]]
    res = {"problems": problems, "missing_plugin_dirs": missing}
    if problems:
        res["scratch"] = {"skipped": "the candidate failed the static checks"}
    elif not scratch:
        res["scratch"] = {"skipped": "--no-check"}
    elif live_doc is None:
        res["scratch"] = {"skipped": "the live config cannot be read or parsed"}
        problems.append("cannot tell which plugin entries differ from the live config: it cannot be read or parsed")
    else:
        entries, servers = changed_parts(doc, live_doc)
        if entries or servers or boot or window is not None:
            res["scratch"] = scratch_check(find_elf(args), entries, servers, args.expect_tool, args.timeout, window, boot)
            problems += res["scratch"].pop("problems")
            if res["scratch"].get("database_changes") and not problems:
                worse = sessions_trouble(find_elf(args), os.path.join(os.path.realpath(RUNTIME_LINK), "libexec/opencode"), args.timeout)
                problems += [worse] if worse else []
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
    return [sys.executable, "-B", os.path.realpath(__file__)] + list(args)  # this version, also when the change is one of this very program


def start_guard(state_dir, change_id):
    """Start the process that puts the pre-image back at the deadline. Returns how it runs."""
    how = os.environ.get("OC_TRY_GUARD", "auto")
    command = self_command("guard", change_id, "--state-dir", state_dir)
    home = ["--setenv=HOME=" + HOME]  # the guard looks after this home's service, not after whoever starts units
    if how == "inprocess":
        thread = threading.Thread(target=guard_run, args=(state_dir, change_id))
        thread.start()
        GUARD_THREADS.append(thread)
        return {"how": "inprocess"}
    if how in ("auto", "systemd") and shutil.which("systemd-run") and shutil.which("systemctl") and subprocess.run(
            ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        unit = "oc-try-guard-" + change_id
        done = subprocess.run(["systemd-run", "--user", "--unit", unit, "--collect", "--quiet"] + home + command,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if done.returncode == 0:
            return {"how": "systemd", "unit": unit}
    if how == "systemd":
        raise Refuse("the guard could not be started with systemd-run; nothing written")
    # Double fork: a helper in its own session forks once more and leaves; the grandchild becomes the guard.
    helper = "import os, sys\nif os.fork():\n    os._exit(0)\nos.execv(sys.argv[1], sys.argv[1:])"
    done = subprocess.run([sys.executable, "-c", helper] + command, start_new_session=True, env=dict(os.environ, HOME=HOME),
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if done.returncode != 0:
        raise Refuse("the guard could not be started; nothing written")
    return {"how": "fork"}


def undo(state_dir, change_id, by, why, **more):
    """Take a change back, and bring the service up on what is back when only a restart puts that in force. -> outcome"""
    with locked(state_dir):
        rec = load(state_dir, change_id)
        if rec["state"] in ("reverted", "conflict") and by != "back":
            return rec["state"]
        outcome = settle(state_dir, rec, by, why, **more)
    s = service_at(rec.get("api"), state_dir)
    if outcome != "conflict" and rec.get("restart") and rec["unit"]:
        up = bring_up(rec["unit"], s and s["pid"], RESTART_S)
        done = "restarted " + rec["unit"] if up else "restarted %s; it does not answer yet" % rec["unit"]
    elif s and not rec.get("restart") and by != "back" and not any(answers(s, 8) for _ in range(3)):
        done = revive(s) or "not restarted"  # what the change left hanging does not come back by the files alone
        say("OpenCode 改坏了，已自动放回并重启", "刚才的改动让 OpenCode 没有反应，已经放回原样。")
    else:
        return outcome
    with locked(state_dir):
        save(state_dir, load(state_dir, change_id), {"by": by, "outcome": done})
    return outcome


def works(rec):
    """Whether a new version or unit does its work although nobody said so: everything is up as before and the turns do not all fail."""
    s = service_at(rec.get("api"))
    if not s or not s["api"] or rec.get("restart") and not s["unit"]:
        return False
    before = [{k: ("active", None) for k in rec["before"]["plugins_active"]}, {n: "connected" for n in rec["before"]["mcp_connected"]}, None]
    try:
        since = time.time() - s["age"] if rec.get("restart") else rec["made"]
        return not judge(s["api"], before, rec["expect"])[0] and ended_well(s["api"], since) is not False and not window_trouble(s["api"], rec["before"].get("window"), rec.get("location"))
    except Exception:
        return False


def due(state_dir, rec, by):
    """The deadline of a change nobody confirmed. One OpenCode made to itself goes back: that disturbs nobody. A version that works
    stays, since going back would end every running turn, and so does an edit the person asked another tool for."""
    if (rec.get("restart") or rec["request"]["op"] == "edit") and works(rec):
        with locked(state_dir):
            save(state_dir, load(state_dir, rec["id"]), {"by": by, "outcome": "kept", "why": "nobody confirmed it, and it works"}, state="kept")
        return
    undo(state_dir, rec["id"], by, UNCONFIRMED)


def guard_run(state_dir, change_id):
    rec = load(state_dir, change_id)
    if rec.get("home", HOME) != HOME:
        raise Refuse("change %s belongs to another home" % change_id)
    kept, quiet, looked = os.path.join(change_dir(state_dir, change_id), "kept"), None, time.time()
    watched, patience = service_at(rec.get("api")) is not None, RESTART_S + 60 if rec.get("restart") else QUIET_S  # a restart takes less
    while time.time() < rec["deadline"]:
        state = load(state_dir, change_id)["state"]
        if os.path.exists(kept) or state in ("reverted", "conflict"):
            break
        if watched and time.time() - looked >= LOOK_S:  # gone quiet since the change is reason enough: no need to wait for the deadline
            s, looked = service_at(rec["api"], state_dir), time.time()
            well = s and answers(s, 8)
            quiet = None if well else quiet or looked
            if quiet and time.time() - quiet >= patience and state == "applied":
                undo(state_dir, change_id, "guard", "OpenCode stopped answering after the change")
                break
            if well:
                tell(state_dir, change_id, s["api"])
        time.sleep(min(0.5, max(0.0, rec["deadline"] - time.time())))
    with locked(state_dir):
        rec = load(state_dir, change_id)
        if os.path.exists(kept):
            save(state_dir, rec, {"by": "guard", "outcome": "kept, nothing done"})
            return 0
    if rec["state"] in ("prepared", "applied"):
        due(state_dir, rec, "guard")
    elif watched and rec["events"][-1]["by"] == "apply":  # put back at once by apply: a service left hanging still needs bringing back
        s = service_at(rec["api"], state_dir)
        if s and not any(answers(s, 8) for _ in range(3)):
            with locked(state_dir):
                save(state_dir, load(state_dir, change_id), {"by": "guard", "outcome": revive(s) or "not restarted"})
            say("OpenCode 改坏了，已自动放回并重启", "刚才的改动让 OpenCode 没有反应，已经放回原样。")
    end = time.time() + TELL_S
    while untold(load(state_dir, change_id)) and time.time() < end:  # it may be starting, or shut before a restart
        s = service_at(rec["api"], state_dir)
        if not (s and s["api"] and tell(state_dir, change_id, s["api"])):
            time.sleep(LOOK_S)
    return 0


# ---------------------------------------------------------------- what the session is told

LAST_ID = [0, 0]


def message_id():
    """An id as OpenCode makes them (schema/identifier.ts): in the order of time."""
    now, letters = int(time.time() * 1000), string.digits + string.ascii_uppercase + string.ascii_lowercase
    LAST_ID[:] = [now, LAST_ID[1] + 1 if LAST_ID[0] == now else 1]
    return "msg_%012x" % ((now * 0x1000 + LAST_ID[1]) % (1 << 48)) + "".join(letters[b % 62] for b in os.urandom(14))


def news(state_dir, rec, busy=False):
    """(kind, what the model reads, the line the person sees) of what the session that made a change cannot know yet, or None: what
    came after the answer its call got. `kind` is told once."""
    if not rec.get("session") or not rec["events"]:
        return None
    name = rec.get("summary") or ", ".join(os.path.basename(i["path"]) for i in rec["items"][:3])
    this = "Your change %s to OpenCode (%s%s)" % (rec["id"], name, ", made by call %s" % rec["call"] if rec.get("call") else "")
    until = time.strftime("%H:%M", time.localtime(rec["deadline"]))
    look = ("Look at it now: use what it changed, and where it shows on screen open OpenCode's window (sandbox_open without a command) and look at the picture. "
            "Then self_change keep with what you saw, or self_change back.")
    if rec["state"] == "applied" and rec["request"]["op"] != "edit":
        if rec.get("restart"):
            up = [e for e in rec["events"] if e["outcome"] == "runs"]
            return up and ("trial", "%s is in force: OpenCode was restarted and runs %s. It is on trial until %s: a version that works stays then, one that does not goes "
                           "back by itself, and it goes back at once when OpenCode stops answering. %s" % (this, up[-1].get("version") or "it", until, look),
                           "自改已生效，等核实：%s" % name) or None
        return None if busy else ("trial", "%s is still on trial, and your turn ended without a word on it. It goes back by itself at %s. %s" % (this, until, look),
                                  "自改还没核实，%s 会自动放回：%s" % (until, name))
    if rec["state"] == "dropped":
        return ("outcome", "%s was never made: it waits until no turn runs in OpenCode, and one always did. Nothing changed. Say so to the user, and plan it again when it "
                "suits them (`ocsvc update-status` says what the last try met)." % this, "自改没有执行，一直有会话在跑：%s" % name)
    ended = [e for e in rec["events"] if e["outcome"] in ("reverted", "already", "conflict")][-1:]
    if ended and ended[0]["by"] == "back" and ended[0]["outcome"] != "conflict" and (rec.get("restart") or by_hand(rec)):
        return ("outcome", "%s was taken back%s. OpenCode is as it was before it." % (this, " by hand" if by_hand(rec) else ", as you asked: OpenCode was restarted on the version before"),
                ("自改已被手动放回：%s" if by_hand(rec) else "已换回改之前的版本：%s") % name)
    if not ended or ended[0]["by"] not in ("guard", "boot", "tend") and not (rec.get("restart") and ended[0]["by"] == "apply"):
        return None
    why, aside = ended[0].get("why") or "it did not work", os.path.join(state_dir, rec["id"])
    if ended[0]["outcome"] == "conflict":
        return ("outcome", "%s was to be put back (%s) and could not be: a file holds neither what you wrote nor what was there before. Look at %s and put it right." % (
            this, why, ", ".join(i["path"] for i in rec["items"])), "自改没能自动放回，文件又被改过：%s" % name)
    return ("outcome", "%s was put back by itself: %s. OpenCode is as it was before it. Put back: %s. What was taken out is in %s (taken-out*). %sIf the change is still wanted, find the cause first (`oc-try check` or `oc-try preview` "
            "runs it beside OpenCode), mend it and apply it again. Tell the user in a line what happened." % (
                this, why, ", ".join(i["path"] for i in rec["items"]), aside, "If call %s is listed with an unknown effect, this is what became of it: settle it with obligation_resolve (effects). " % rec["call"] if rec.get("call") else ""),
            "自改已自动放回，OpenCode 和之前一样：%s" % name)


def by_hand(rec):
    """Whether somebody else than the session that made it took a change back: it is told so, and not woken for it."""
    last = [e for e in rec["events"] if e["by"] == "back"][-1:]
    return bool(last) and last[0].get("asked") != rec.get("session")


def untold(rec, kinds=("outcome",)):
    """Whether something the session has to know is still to be said."""
    said = news("", rec)
    return bool(said) and said[0] in kinds and not (rec.get("told") or {}).get(said[0], {}).get("sent")


def send(api, session, mid, text, line, meta, wake=True):
    """Put a message into a session. -> True when it is there, or can never be."""
    at = "/api/session/" + urllib.parse.quote(session)
    try:
        if wake:  # not one the person stopped or put away; but one that failed because OpenCode went down with its change is to go on
            about = api.get(at)
            wake = about.get("outcome") != "interrupted" and not (about.get("time") or {}).get("archived")
        api.post(at + "/synthetic", {"id": mid, "text": text, "description": line, "metadata": dict(meta, source="self_change"), "resume": wake})
        return True
    except urllib.error.HTTPError as e:
        return e.code in (400, 404, 409)  # no such session, or it holds this message already
    except Exception:
        return False


def tell(state_dir, change_id, api):
    """Say it in the session that made the change, once: the message's id is written down before it is sent, so that a second one is refused. -> whether all is said"""
    rec, busy = load(state_dir, change_id), False
    if rec["state"] == "applied" and rec.get("session") and not rec.get("restart"):
        try:
            busy = rec["session"] in api.get("/api/session/active")
        except Exception:
            return False
    said = news(state_dir, rec, busy)
    if not said or (rec.get("told") or {}).get(said[0], {}).get("sent"):
        return True
    with locked(state_dir):
        rec = load(state_dir, change_id)
        mid = rec.setdefault("told", {}).setdefault(said[0], {"id": message_id()})["id"]
        save(state_dir, rec)
    if not send(api, rec["session"], mid, said[1], said[2], {"state": rec["state"], "change": rec["id"], "by": rec["events"][-1]["by"], **({"call": rec["call"]} if rec.get("call") else {})}, not by_hand(rec)):
        return False
    with locked(state_dir):
        rec = load(state_dir, change_id)
        rec["told"][said[0]]["sent"] = iso(time.time())
        save(state_dir, rec)
    return True


def tell_restored(state_dir, api):
    """A whole set was put back with no change on record: the sessions at work just before may have made it. They read it at their next turn; none is woken."""
    rows, now = read_state(state_dir, "restored.json", []), time.time()
    todo = [r for r in rows if r.get("ts") and "told" not in r and now - r["ts"] < 86400]
    if not todo:
        return
    try:
        sessions = api.get("/api/session?limit=20")
    except Exception:
        return
    for row in todo:
        near = [x["id"] for x in sessions if row["ts"] - 1800 < ((x.get("time") or {}).get("updated") or 0) / 1000 < row["ts"] + 60 and not x.get("parentID")][:3]
        text = ("OpenCode was put back to its own files as they last worked (%s), because: %s. Put back: %s. What was taken out is in %s. If this session changed one of these, "
                "that change is not in force any more: find the cause, then make it with self_change, which tries it first." % (
                    row["worked_at"], row["why"], ", ".join(row["put_back"][:12]), row["taken_out"] or "nothing"))
        for session in near:
            send(api, session, message_id(), text, "OpenCode 出了问题，已退回 %s 能用的那一套" % row["worked_at"][5:16].replace("T", " "), {"state": "restored", "by": row["by"]}, wake=False)
        row["told"] = near
    with locked(state_dir):
        fresh = {(r["at"], r["set"]): r["told"] for r in todo}
        write_state(state_dir, "restored.json", [dict(r, told=fresh[(r["at"], r["set"])]) if (r["at"], r["set"]) in fresh else r for r in read_state(state_dir, "restored.json", [])])


# ---------------------------------------------------------------- what the person is asked

def label(folder):
    """(name, version) of a plugin's folder."""
    try:
        with open(os.path.join(folder, "package.json")) as f:
            about = json.load(f)
        name, version = str(about.get("name") or ""), str(about.get("version") or "")
    except (OSError, ValueError, AttributeError):
        name = version = ""
    return name.split("/")[-1] or os.path.basename(os.path.dirname(folder) if under(folder, os.path.join(HOME, ".local/share")) else folder), version


def guards(folder):
    return any(g in folder.split("/") or g == label(folder)[0] for g in GUARDS)


def relied_on(plugin):
    """Programs outside a new version whose checksums were brought up to date for it (renew)."""
    out = set()
    for at in {plugin, version_of(plugin)[0]}:
        for name in os.listdir(at) if os.path.isdir(at) else ():
            if name.endswith(".json") and os.path.getsize(os.path.join(at, name)) < 4 << 20:
                try:
                    changed = json.loads(read_bytes(os.path.join(at, name)))["changed"]
                    out |= {n for n in changed["files"] if n.startswith("/")} if changed["by"] == "oc-try" else set()
                except (ValueError, KeyError, TypeError):
                    pass
    return sorted(out)


def rule_changes(old, new):
    """What a changed configuration means for what the person is asked first: read from the rules themselves, not from what the agent says of them."""
    means = {"allow": "不问就做", "ask": "先问你", "deny": "不许做"}

    def rules(d):
        d = d if isinstance(d, dict) else {}
        named = [("", d)] + [(n, a) for n, a in (d.get("agents") if isinstance(d.get("agents"), dict) else {}).items() if isinstance(a, dict)]
        return [(n, json.dumps(r, sort_keys=True, ensure_ascii=False)) for n, a in named for r in (a["permissions"] if isinstance(a.get("permissions"), list) else [a["permissions"]] if a.get("permissions") else [])]

    def said(x):
        r = json.loads(x[1])
        text = "%s %s：%s" % (r.get("action"), r.get("resource", "*"), means.get(r.get("effect"), r.get("effect"))) if isinstance(r, dict) and "action" in r else x[1][:120]
        return text + ("（%s）" % x[0] if x[0] else "")
    was, now = rules(old), rules(new)
    if was == now:
        return []
    lines = ["新规则 " + said(x) for x in now if x not in was] + ["去掉规则 " + said(x) for x in was if x not in now]
    return ["注意：这次改了「什么要先问你」的规则" + ("" if lines else "的先后")] + lines[:6] + (["还有 %d 条" % (len(lines) - 6)] if len(lines) > 6 else [])


def asking(parts, doc, live_doc, before):
    """What the person has to know to answer, a line each, and the answers for good that would cover it (none: this is asked every time)."""
    own = "给自己加插件和 MCP 服务、换成新版本（先在一旁试过，坏了自动放回；插件在 OpenCode 里运行，能做它能做的一切）"
    version, lines, needs = "把自己换成新版本（没有会话在跑时重启，坏了自动换回）", [], set()
    named = lambda d: " ".join(filter(None, label(d)))
    short = lambda t: re.sub(r"(?<![\w/.-])%s(?=/)" % re.escape(HOME), "~", t)
    entry = lambda n: (((doc or {}).get("mcp") or {}).get("servers") or {}).get(n) or {}
    for x in parts:
        op, each, kind = x["op"], own, "窗口插件" if x.get("window") else "插件"
        if op == "plugin-add":
            lines.append("加%s %s：%s" % (kind, named(x["dir"]), short(x["dir"])))
        elif op == "plugin-replace":
            lines.append("换%s %s → %s：%s" % (kind, named(x["old"]), named(x["new"]), short(x["new"])))
            if x.get("also"):
                lines.append("别处指着旧版本的设置一起改：%s" % "、".join(x["also"]))
            outside = relied_on(x["new"])
            if outside:
                lines.append("它依赖的这些程序变过，按现在的样子重新认可：%s" % "、".join(map(short, outside)))
            if x.get("itself"):
                lines.append("这就是它改自己用的工具：新版已通过现在这一版的「改坏了要放回」测试，试用时由现在这一版看着")
            each = own if label(x["old"])[0] == label(x["new"])[0] and not guards(x["old"]) and not x.get("itself") else None
        elif op == "plugin-remove":
            lines.append("停用%s %s（文件还在）" % (kind, named(x["dir"])))
            each = None
        elif op == "mcp-add":
            e = entry(x["name"])
            lines.append("%s MCP 服务 %s：%s" % ("改" if x.get("there") else "加", x["name"], short(e.get("url") or " ".join(map(str, e.get("command") or [])))))
            each = None if x.get("there") else own
        elif op == "mcp-remove":
            lines.append("去掉 MCP 服务 %s" % x["name"])
            each = None
        elif op == "runtime":
            lines.append("把 OpenCode 换成 %s；等没有会话在跑时重启，坏了自动换回" % (x.get("version") or os.path.basename(x["release"])))
            if x.get("database"):
                lines.append("它会给会话数据库加 %d 处结构，原有内容不动；试过，换回来后现在这一版还能接着用" % x["database"])
            each = version
        elif op == "file":
            lines.append("%s %s" % ("改文件" if x.get("sha") else "删文件", short(x["path"])))
            each = None
        else:
            keys = sorted(k for k in set(doc or {}) | set(live_doc or {}) if (doc or {}).get(k) != (live_doc or {}).get(k))
            lines.append("改配置：%s" % "、".join(keys))
            each = None
        needs.add(each)
    if live_doc is not None:
        lines += rule_changes(live_doc, doc)
    if any(x["op"] == "file" and os.path.basename(x["path"]) in RECORDERS for x in parts):
        lines.append("注意：这次改了执行记录和安全检查的设置")
    if before:
        lines.append("同样的改动 %s 被自动放回过：%s" % (before["at"][5:16].replace("T", " "), before["why"]))
        needs.add(None)
    return {"lines": lines, "standing": [] if None in needs else sorted(needs)}


def put_back_before(state_dir, parts):
    """The last time one of these very changes was made and did not hold."""
    for rec in reversed(changes(state_dir)):
        ended = [e for e in rec["events"] if e["outcome"] == "reverted" and e["by"] != "back" and e.get("why") != UNCONFIRMED]
        if rec["state"] == "reverted" and ended and any(x in parts or x.get("sha") and x["op"] == "runtime" and x["sha"] in {p.get("sha") for p in parts}
                                                        for x in rec["request"].get("parts") or [rec["request"]]):
            return {"id": rec["id"], "at": ended[-1]["at"], "why": ended[-1].get("why") or "it did not work"}
    return None


# ---------------------------------------------------------------- a place of its own for what OpenCode loads

def tree_of(folder):
    """{relative path: ("file", real path, executable) or ("link", target)}: a folder as it is to be installed. A link that leads out of it is
    followed: what OpenCode runs must not hang on a folder someone works in. Its history stays behind."""
    top, found, size = os.path.realpath(folder), {}, 0

    def walk(at, rel, above):
        nonlocal size
        for e in sorted(os.scandir(at), key=lambda e: e.name):
            name, real = os.path.join(rel, e.name), os.path.realpath(e.path)
            if e.name in (".git", "__pycache__"):
                continue
            if e.is_symlink() and (under(real, top) or real.startswith(("/usr/", "/lib/", "/etc/")) or not os.path.exists(real)):
                found[name] = ("link", os.readlink(e.path))
            elif e.is_dir():
                if real not in above:
                    walk(e.path, name, above | {real})
            elif e.is_file():
                st = e.stat()
                size += st.st_size
                found[name] = ("file", real, bool(st.st_mode & 0o100))
            if len(found) > 40000 or size > 600 << 20:
                raise Refuse("%s is too big to install (more than 40,000 files or 600 MB): give the folder of the built plugin or server alone" % folder)

    walk(top, "", {top})
    return found


SOURCES = {}  # of the copies made in this run: where each came from


def installed(folder, kind, inside="", was=None):
    """The folder as a release: what already is one stays, anything else is copied to a place named by its content. inside: where in it the plugin is;
    was: the version it takes the place of."""
    folder = os.path.realpath(os.path.expanduser(folder))
    if any(under(folder, os.path.join(HOME, d)) for d in (".local/share", ".local/opt")):
        return folder
    if not os.path.isdir(folder):
        raise Refuse("%s is not a folder" % folder)
    files, digest = tree_of(folder), hashlib.sha256()
    for name, what in files.items():
        digest.update(json.dumps([name, what[1] if what[0] == "link" else [sha(read_bytes(what[1])), what[2]]]).encode())
    name, version = label(os.path.join(folder, inside))
    name = "".join(c if c.isalnum() or c in "._-" else "-" for c in name).strip(".-") or kind
    to = os.path.join(HOME, ".local/share/opencode-%s" % kind, name, "-".join(filter(None, (version, digest.hexdigest()[:12]))))
    SOURCES[to] = folder
    if os.path.isdir(to):
        return to
    os.makedirs(os.path.dirname(to), exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".new-", dir=os.path.dirname(to))
    try:
        for name, what in files.items():
            at = os.path.join(tmp, name)
            os.makedirs(os.path.dirname(at), exist_ok=True)
            if what[0] == "link":
                os.symlink(what[1], at)
            else:
                shutil.copyfile(what[1], at)
                os.chmod(at, 0o755 if what[2] else 0o644)
        if was:
            renew(tmp, was)
        os.chmod(tmp, 0o755)
        os.rename(tmp, to)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return to


def version_of(package):
    """(the folder that one version of a plugin is, the plugin's place in it): …/releases/0.1.7/plugin → (…/releases/0.1.7, "plugin")."""
    at, inside = package, []
    for _ in range(4):
        above = os.path.dirname(at)
        if os.path.basename(above) == "releases" or os.path.basename(os.path.dirname(above)) == "opencode-plugins":
            return at, "/".join(inside)
        inside.insert(0, os.path.basename(at))
        at = above
    return package, ""


def replacement(new, was, inside, install):
    """(the plugin, its version's folder) for what takes the place of the version `was`. Given may be the plugin or the whole version; the whole goes along,
    for a plugin reads what lies beside it (a seal, the programs it starts)."""
    new = os.path.realpath(os.path.expanduser(new))
    whole = new[:-len(inside) - 1] if inside and new.endswith("/" + inside) else new
    if not os.path.isdir(os.path.join(whole, inside)):
        whole, inside = new, ""
    if install:
        whole = installed(whole, "plugins", inside, was)
    return os.path.join(whole, inside).rstrip("/"), whole


def way_back_trouble(was, now):
    """Whether a new version of this very program still brings OpenCode back: the tests of the version in use are put to it. -> what is wrong, or None"""
    if not os.path.isfile(os.path.join(now, "oc_try.py")):
        return "%s has no oc_try.py: start from a copy of the whole version (cp -r %s <folder>)" % (now, was)
    root, held = scratch_folder("oc-try-itself-")
    try:
        for folder, names in ((now, [n for n in os.listdir(now) if n.endswith(".py")]), (was, ["test_oc_try.py"])):
            for name in names:
                shutil.copyfile(os.path.join(folder, name), os.path.join(root, name))
        run = "import sys, unittest; sys.path.insert(0, %r); unittest.main('test_oc_try', argv=sys.argv, verbosity=0)" % root
        one = lambda part: subprocess.run([sys.executable, "-I", "-B", "-c", run, part], cwd=root, capture_output=True, text=True, errors="replace", timeout=600)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            done = list(pool.map(one, ("BootTest", "TendTest", "ApplyTest", "VersionTest")))
        said = "\n".join(d.stderr for d in done if d.returncode)
        lines = re.findall(r"(?m)^(?:FAIL|ERROR): \w+|^\w*(?:Error|Exception): .*", said)
        return said and "it does not bring OpenCode back as the version in use does, whose tests say: " + (" | ".join(dict.fromkeys(lines)) or said)[:1500] or None
    finally:
        shutil.rmtree(root, ignore_errors=True)
        os.close(held)


def follows(was, now):
    """What becomes of a string in a plugin's settings when `now` takes the place of the version `was`: a place in the old version, or the checksum of one of
    its files, becomes that of the new one. Left as they are they would mix two versions, or call the new one damaged."""
    sums = {}

    def lacks(what):
        raise Refuse("its settings name %s of the version in use, and %s has no such file: start from a copy of the whole version (cp -r %s <folder>) and change that" % (what, now, was))

    def follow(value):
        if re.fullmatch("[0-9a-f]{64}", value):
            if not sums:
                sums[""] = None
                for name, what in tree_of(was).items():
                    if what[0] == "file":
                        sums.setdefault(sha(read_bytes(what[1])), name)
            name = sums.get(value)
            if name:
                at = os.path.join(now, name)
                return sha(read_bytes(at)) if os.path.isfile(at) else lacks("the checksum of " + name)
        elif value == was or value.startswith(was + "/"):
            at = now + value[len(was):]
            return at if os.path.exists(at) else lacks(value[len(was) + 1:])
        return value
    return follow


def went_along(before, after, old):
    """Where else in the settings the old version was named: that names the new one now."""
    servers = lambda d: (d.get("mcp") or {}).get("servers") or {}
    return (["插件 " + label(pkg(e))[0] for e, f in zip(before["plugins"], after["plugins"]) if e != f and pkg(e) != old] + ["MCP 服务 " + n for n, e in servers(before).items() if e != servers(after).get(n)]
            + [k for k in before if k not in ("plugins", "mcp") and before[k] != after.get(k)])


def still_named(was):
    """OpenCode's other files that name this version of a plugin: they are not changed with it."""
    files = [os.path.join(GLOBAL_CONFIG_DIR, n) for n in (*OWN_NAMES, WINDOW)] + glob.glob(os.path.join(UNIT_DIR, "opencode*.service")) + glob.glob(os.path.join(UNIT_DIR, "opencode*.service.d", "*.conf"))
    return [f for f in dict.fromkeys(files) if os.path.isfile(f) and os.path.getsize(f) < 4 << 20 and (was + "/").encode() in read_bytes(f)]


def renew(top, was):
    """A version's own lists of its files with their checksums (manifest.json, RELEASE.json, a seal), brought up to date with the files as they are: made for
    the version this one was changed from, they would call every changed file damaged. A new file is added where the old list was complete."""
    here, there = tree_of(top), tree_of(was)
    of = lambda tree, name: sha(read_bytes(tree[name][1])) if tree.get(name, ("",))[0] == "file" else None
    for at in sorted((n for n in here if n.endswith(".json") and n.count("/") < 2 and here[n][0] == "file"), key=lambda n: -n.count("/")):
        try:
            doc = json.loads(read_bytes(here[at][1])) if os.path.getsize(here[at][1]) < 4 << 20 else None
        except ValueError:
            continue
        files = doc.get("files") if isinstance(doc, dict) else None
        rows = files if isinstance(files, dict) else {f["path"]: f for f in files if isinstance(f, dict) and isinstance(f.get("path"), str)} if isinstance(files, list) else {}
        said = lambda row: row.get("sha256") if isinstance(row, dict) else row
        above = os.path.dirname(at)
        # names count from the list's own folder, the one above it, or the plugin's: from where most of them were right in the old version
        right, base = max((sum(1 for n, row in rows.items() if said(row) and said(row) == of(there, os.path.normpath(os.path.join(b, n)))), b)
                          for b in dict.fromkeys((above, os.path.dirname(above), os.path.join(above, "plugin"))))
        if not right:
            continue
        full, place = lambda n: os.path.normpath(os.path.join(base, n)), lambda n: (os.path.dirname(n), os.path.splitext(n)[1])
        inside = lambda tree: {os.path.relpath(n, base or ".") for n in tree if tree[n][0] == "file" and (not base or n.startswith(base + "/")) and n != at}
        unlisted, changed = {place(n) for n in inside(there) - set(rows)}, []
        for n in [n for n in rows if full(n) in there and full(n) not in here]:
            changed.append(n)
            files.pop(n) if isinstance(files, dict) else files.remove(rows[n])
            del rows[n]
        for n in sorted(rows) + sorted(n for n in inside(here) - inside(there) - set(rows) if place(n) in {place(r) for r in rows} - unlisted):
            new = of(here, full(n))
            if new and new != said(rows.get(n)):
                changed.append(n)
                like = next(iter(rows.values()))
                row = {"path": n, "sha256": new, "bytes": os.path.getsize(here[full(n)][1])} if isinstance(like, dict) else new
                if isinstance(row, dict):
                    row = dict(rows.get(n) or {}, **{k: v for k, v in row.items() if k in like})
                if isinstance(files, dict):
                    files[n] = row
                elif n in rows:
                    rows[n].update(row)
                else:
                    files.append(row)
        needs = doc.get("dependencies")  # programs elsewhere it relies on: as they are now, as its maker does it for each version
        for n in needs if isinstance(needs, dict) else ():
            if n.startswith("/") and os.path.isfile(n) and re.fullmatch("[0-9a-f]{64}", str(needs[n])) and sha(read_bytes(n)) != needs[n]:
                needs[n] = sha(read_bytes(n))
                changed.append(n)
        if changed:
            doc["changed"] = {"by": "oc-try", "from": was, "files": sorted(changed)}
            atomic_write(here[at][1], (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode(), 0o644)


# ---------------------------------------------------------------- commands

def core(what, *args):
    """What oc_core.py, beside this file, does with OpenCode's own source."""
    if "oc_core" not in sys.modules:
        spec = importlib.util.spec_from_file_location("oc_core", os.path.join(os.path.dirname(os.path.realpath(__file__)), "oc_core.py"))
        sys.modules["oc_core"] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules["oc_core"])
    try:
        return getattr(sys.modules["oc_core"], what)(*args)
    except sys.modules["oc_core"].No as e:
        raise Refuse(str(e))


def cmd_core(args):
    emit({"ok": True, "command": "core " + args.step, **(
        {"release": core("stage", os.path.realpath(os.path.expanduser(args.folder)), RUNTIME_LINK, HOME)} if args.step == "stage" else
        core("source", args.folder, args.branch, RUNTIME_LINK) if args.step == "source" else core("build", args.folder or ".", args.version, RUNTIME_LINK))})
    return 0


def emit(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def new_elf(args):
    """--runtime of `check` and `preview`: the new version's program takes the place of the one in use."""
    if args.runtime:
        build = core("built", os.path.realpath(os.path.expanduser(args.runtime)))
        args.elf = build["binary"] if build else os.path.join(args.runtime, "libexec/opencode")
        if not os.access(args.elf, os.X_OK):
            raise Refuse("%s is neither what `oc-try core build` made nor a release" % args.runtime)


def named_in(folders):
    """(entries for the service, what the window is to read or None): where new plugins are named. One with nothing for the service is the window's."""
    alone = [d for d in map(os.path.abspath, folders) if windows_own(d)]
    return [{"package": d} for d in map(os.path.abspath, folders) if d not in alone], {"plugins": [{"package": d} for d in alone]} if alone else None


def cmd_check(args):
    new_elf(args)
    window = None
    if args.plugin or args.mcp or args.runtime and not args.config:
        servers, (entries, window) = dict(mcp_entry(x) for x in args.mcp), named_in(args.plugin)
        doc, live_doc = {"plugins": entries, "mcp": {"servers": servers}}, {}
        subject = {"plugin": [os.path.abspath(d) for d in args.plugin], "mcp": sorted(servers), **({"runtime": args.runtime} if args.runtime else {})}
    else:
        raw, doc, why = read_doc(args.config)
        subject = {"config": os.path.abspath(args.config), "sha256": sha(raw)}
        if doc is None:
            emit({"ok": False, "command": "check", **subject, "problems": [why]})
            return 1
        live_doc = read_doc(os.path.realpath(args.live_config))[1] if os.path.exists(args.live_config) else None
    res = preflight(doc, live_doc, args, boot=bool(args.runtime), window=window)
    emit({"command": "check", **subject, **res})
    return 0 if res["ok"] else 1


def cmd_preview(args):
    """A server of its own with the candidate in it, kept up to be looked at, and the command that opens its real window."""
    new_elf(args)
    live = read_doc(os.path.realpath(args.live_config))[1] if os.path.exists(args.live_config) else {}
    more, window = {k: live[k] for k in ("providers", "model") if isinstance(live, dict) and k in live}, None
    if args.config:
        doc = read_doc(args.config)[1]
        if doc is None:
            raise Refuse("%s is not valid JSONC" % args.config)
        entries, servers = changed_parts(doc, live)
        more.update({k: doc[k] for k in ("providers", "model", "agents", "permissions") if k in doc})
    else:
        (entries, window), servers = named_in(args.plugin), dict(mcp_entry(x) for x in args.mcp)
    elf, stop = find_elf(args), []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    with Scratch(elf, entries, servers, args.timeout, more, window) as box:
        version = box.ready()
        opener = os.path.join(box.root, "open")
        fd = os.open(opener, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        with os.fdopen(fd, "w") as f:
            f.write("#!/bin/sh\n# The window of this preview, for sandbox_open {command: [this file]}.\nunset NO_COLOR\nexport TERM=\"${TERM:-xterm-256color}\" "
                    + " ".join("%s=%s" % (k, shlex.quote(v)) for k, v in box.env.items() if k != "NO_COLOR")
                    + " OPENCODE_PASSWORD=%s\nexec %s --server %s %s\n" % tuple(map(shlex.quote, (box.password, elf, box.url, box.workspace))))
        until = time.time() + args.minutes * 60
        emit({"ok": True, "command": "preview", "version": version, "open": [opener], "url": box.url, "until": iso(until), "pid": os.getpid(),
              "workspace": box.workspace, "plugins": [pkg(e) for e in entries + (window or {}).get("plugins", [])], "mcp": sorted(servers),
              "next": "sandbox_open with command [open] shows it on the agent's own screen: use what you made there and look at the picture. "
                      "Stop this command when you have seen it; it ends by itself at `until`."})
        sys.stdout.flush()
        while time.time() < until and not stop and box.proc.poll() is None:
            time.sleep(0.5)
    return 0


def mcp_entry(text, install=False):
    """NAME=JSON -> (name, entry); the JSON is what mcp.servers.NAME will hold. With "dir", the folder of the server's own program, {dir}
    in the rest stands for where that folder is: itself for a try, its installed copy for a change."""
    name, _, body = text.partition("=")
    try:
        entry = json.loads(body)
    except ValueError:
        raise Refuse("give an MCP server as NAME={JSON}, e.g. notes={\"type\":\"local\",\"command\":[\"python3\",\"/path/server.py\"]}")
    if not name or not isinstance(entry, dict):
        raise Refuse("an MCP server needs a name and an object")
    folder = entry.pop("dir", None)
    if folder is None:
        return name, entry
    if not isinstance(folder, str) or not os.path.isdir(os.path.expanduser(folder)):
        raise Refuse("the dir of MCP server %s is not a folder: %s" % (name, folder))
    folder = installed(folder, "mcp") if install else os.path.realpath(os.path.expanduser(folder))
    filled = lambda v: v.replace("{dir}", folder) if isinstance(v, str) else [filled(x) for x in v] if isinstance(v, list) else {k: filled(x) for k, x in v.items()} if isinstance(v, dict) else v
    return name, filled(entry)


def own_file(path, live_doc):
    """The path if it is one of OpenCode's own files a change may cover; a Refuse says why not."""
    path = os.path.abspath(os.path.expanduser(path))
    real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    if under(real, os.path.realpath(GLOBAL_CONFIG_DIR)):
        rel = os.path.relpath(real, os.path.realpath(GLOBAL_CONFIG_DIR))
        if rel.split("/")[0] == "secrets" or "/" not in rel and fnmatch.fnmatch(rel, "service*.json") or rel in ("hosts.json", "ssh.json", "devices.json"):
            raise Refuse("%s holds access to this machine and its devices: only the person changes it" % rel)
        return path
    unit = os.path.relpath(real, os.path.realpath(UNIT_DIR)).split("/")  # a unit of OpenCode's (opencode.service, opencode-stack-heal.timer …), or what is added to one (….d/x.conf)
    if unit[0].startswith(UNIT[:-8]) and (len(unit) == 1 or len(unit) == 2 and unit[0].endswith(".d")):
        return path
    dirs = [pkg(e) for e in (live_doc or {}).get("plugins", [])] if isinstance(live_doc, dict) else []
    if any(isinstance(d, str) and d.startswith("/") and under(real, os.path.realpath(d)) for d in dirs):
        return path
    raise Refuse("%s is not one of OpenCode's own files (its configuration folder, its unit, a plugin it loads)" % path)


def new_change(state_dir, args, request, items, pres, more):
    """Write down a change before it is made: its record and the pre-images. -> record"""
    now, planned = time.time(), getattr(args, "planned", None)
    if args.confirm_within is None:
        args.confirm_within = 1800 if more.get("restart") else 180
    rec = {"id": planned or time.strftime("%Y%m%dT%H%M%S", time.localtime(now)) + "-" + os.urandom(3).hex(), "state": "prepared", "request": request,
           "at": iso(now), "made": now, "pid": os.getpid(), "home": HOME, "session": args.session, "agent": args.agent, "call": args.call, "summary": args.summary, "items": items,
           "deadline": now + args.confirm_within, "deadline_at": iso(now + args.confirm_within), "events": [], **more}
    for other in changes(state_dir):  # two unconfirmed changes on one file would put back the wrong content
        both = {x["path"] for x in other["items"]} & {x["path"] for x in items}
        if both and other["state"] == "applied" and other["request"]["op"] == "edit":  # it was looked at when it was made; the next one goes on from it
            open(os.path.join(change_dir(state_dir, other["id"]), "kept"), "w").close()
            save(state_dir, other, {"by": "oc-try", "outcome": "kept", "why": "the same file is changed again, by %s" % (args.call or "another change")}, state="kept")
        elif both and (other["state"] == "applied" or other["state"] == "prepared" and other["deadline"] > now):
            raise Held(other, "nothing changed")
    os.mkdir(change_dir(state_dir, rec["id"]), 0o700)
    for n, data in enumerate(pres):
        if data is not None:
            atomic_write(pre_path(state_dir, rec, n), data, 0o600)
    save(state_dir, rec)
    return rec


def public(rec):
    return {k: rec.get(k) for k in ("id", "state", "restart", "request", "summary", "session", "call", "at", "deadline_at", "location", "guard", "events", "told")} | {
        **({"sources": rec["sources"]} if rec.get("sources") else {}),
        "files": [{k: i[k] for k in ("path", "pre", "post")} for i in rec["items"]]}


def cmd_apply(args):
    state_dir = os.path.abspath(args.state_dir)
    target = os.path.realpath(args.live_config)
    location = target_location(args.live_config, args.location)
    raw, live_doc, why = read_doc(target)
    parts, text, doc, post = [], None, live_doc, raw
    shown_at = os.path.realpath(os.path.join(GLOBAL_CONFIG_DIR, WINDOW))  # what the window reads
    shown_raw, shown, shown_bad = read_doc(shown_at) if os.path.exists(shown_at) else (None, {}, None)
    shown_text, shown_new, window = None, None, None
    listed = lambda d: [pkg(e) for e in d["plugins"]] if isinstance(d, dict) and isinstance(d.get("plugins"), list) else []
    if args.config:
        post, doc, bad = read_doc(args.config)
        if doc is None:
            raise Refuse("%s: %s" % (args.config, bad))
        parts.append({"op": "config", "file": os.path.abspath(args.config)})
    place = (lambda d: installed(d, "plugins")) if args.install else os.path.abspath
    edits, itself = [("plugin-add", {"dir": d}, dict(add=d)) for d in map(place, args.plugin_add)], None  # itself: (was, now) when this very program is replaced
    for old, new in args.plugin_replace:
        old = os.path.abspath(old)
        was, inside = version_of(old)
        new, now = replacement(new, was, inside, args.install)
        if os.path.realpath(NET) == os.path.realpath(was):
            itself = (was, now)
        edits.append(("plugin-replace", {"old": old, "new": new, **({"itself": True} if itself and itself[1] == now else {})}, dict(replace=(old, new), follow=follows(was, now))))
    edits += [("plugin-remove", {"dir": os.path.abspath(d)}, dict(remove=os.path.abspath(d))) for d in args.plugin_remove]
    if edits or args.mcp_add or args.mcp_remove:
        if args.config:
            raise Refuse("give either a whole configuration or single edits, not both")
        if live_doc is None:
            raise Refuse("the live config cannot be edited (%s); repair it with --config FILE" % why)
        text = raw.decode("utf-8")
        for op, said, how in edits:
            it = how.get("add") or how.get("remove") or how["replace"][0]
            if windows_own(it) if op == "plugin-add" else it in listed(shown) and it not in listed(live_doc):
                if shown is None:
                    raise Refuse("%s cannot be edited (%s)" % (shown_at, shown_bad))
                if shown_text is None:
                    shown_text = (shown_raw or b'{\n  "$schema": "https://opencode.ai/v2/cli.json"\n}\n').decode("utf-8")
                    if "plugins" not in shown:
                        shown_text = edit_member(shown_text, (), "plugins", [])
                was_text, shown_text, said = shown_text, edit_plugins(shown_text, **how), {**said, "window": True}
                now_text = shown_text
            else:
                was_text, text = text, edit_plugins(text, **how)
                now_text = text
            also = went_along(parse_jsonc(was_text), parse_jsonc(now_text), it) if op == "plugin-replace" else []
            parts.append({"op": op, **said, **({"also": also} if also else {})})
        servers = (live_doc.get("mcp") or {}).get("servers") or {} if isinstance(live_doc.get("mcp") or {}, dict) else {}
        for name, entry in (mcp_entry(x, args.install) for x in args.mcp_add):
            text = edit_member(text, ("mcp", "servers"), name, entry)
            parts.append({"op": "mcp-add", "name": name, "sha": sha(json.dumps(entry, sort_keys=True).encode()), **({"there": True} if name in servers else {})})
        for name in args.mcp_remove:
            text = edit_member(text, ("mcp", "servers"), name, None)
            parts.append({"op": "mcp-remove", "name": name})
        post, doc = text.encode("utf-8"), parse_jsonc(text)
    items, pres, posts = [], [], []
    if parts and post != raw:
        item, pre = make_item(target, post, pre=raw)
        items, pres, posts = [item], [pre], [post]
    if shown_text is not None:
        item, pre = make_item(shown_at, shown_text.encode("utf-8"), pre=False if shown_raw is None else shown_raw)
        items, pres, posts, shown_new = items + [item], pres + [pre], posts + [shown_text.encode("utf-8")], parse_jsonc(shown_text)
    if parts and not items:
        raise Refuse("the candidate is identical to the live config; nothing to apply")
    if itself:
        items, pres, posts = items + [make_item(NET, link=itself[1])[0]], pres + [None], posts + [None]
    for one in args.file:
        path, _, source = one.partition("=")
        path, data = own_file(path, live_doc), read_bytes(os.path.expanduser(source)) if source else None
        if os.path.realpath(path) == target:
            raise Refuse("change the configuration with --config or the single edits: they are checked first")
        if os.path.realpath(path) == shown_at:
            if shown_new is not None:
                raise Refuse("%s changes with the plugins already: give either its text or the plugins" % WINDOW)
            shown_new = parse_jsonc(data.decode("utf-8", "replace")) if data is not None else {}
            if not isinstance(shown_new, dict):
                raise Refuse("%s does not hold an object" % source)
        item, pre = make_item(path, data)
        if item["pre"] == item["post"]:
            raise Refuse("%s already holds that; nothing to apply" % path)
        items, pres, posts = items + [item], pres + [pre], posts + [data]
        if not under(os.path.realpath(path), os.path.realpath(GLOBAL_CONFIG_DIR)) and not under(os.path.realpath(path), os.path.realpath(UNIT_DIR)):
            raise Refuse("a plugin's code is changed in a copy: copy its folder, change it there, and replace the plugin (--plugin-replace OLD NEW). "
                         "OpenCode loads code when the entry changes, and the folder that works stays as it is")
        parts.append({"op": "file", "path": path, "sha": item["post"]})
    unit = None
    if args.runtime:
        release, what = os.path.realpath(os.path.expanduser(args.runtime)), {}
        build = core("built", release)
        if build:  # not a release yet: to try it, its program is enough
            args.elf, what = args.elf or build["binary"], {"version": build["version"], "sha": build["binarySHA256"]}
            release = os.path.join(os.path.dirname(os.path.realpath(RUNTIME_LINK)), "(new)") if args.dry_run else core("stage", release, RUNTIME_LINK, HOME)
        staged = os.path.realpath(os.path.join(os.path.dirname(RUNTIME_LINK), "releases"))
        if not (build and args.dry_run) and (os.path.dirname(release) != staged or not os.access(os.path.join(release, "bin/opencode"), os.X_OK)):
            raise Refuse("%s is neither what `oc-try core build` made nor a staged release (a folder of %s with bin/opencode)" % (release, staged))
        if not build:
            with contextlib.suppress(Exception):
                known = core("in_use", release)[1]["core"]
                what = {"version": known["version"], "sha": known["binary_sha256"]}
        args.elf = args.elf or os.path.join(release, "libexec/opencode")
        for path, to in ((RUNTIME_LINK, release), (LAUNCHER, os.path.join(release, "bin/opencode"))):
            if not os.path.islink(path) or os.readlink(path) != to:
                items, pres, posts = items + [make_item(path, link=to)[0]], pres + [None], posts + [None]
        parts.append({"op": "runtime", "release": release, **what})
    restart = bool(args.runtime) or any(under(i["path"], UNIT_DIR) for i in items)
    if not items:
        raise Refuse("say what to change: a plugin, an MCP server, a file, a version or a whole configuration")
    request = parts[0] if len(parts) == 1 else {"op": "several", "parts": parts}
    still = sorted({f for old, _ in args.plugin_replace for f in still_named(version_of(os.path.abspath(old))[0])} - {i["path"] for i in items})
    still = {"still_old": still} if still else {}
    if shown_new is not None:
        old = shown.get("plugins") if isinstance(shown, dict) else None
        window = {**shown_new, "plugins": [e for e in shown_new.get("plugins") or [] if e not in (old or [])]}
    if doc is not live_doc or args.runtime:
        pre = preflight(doc, live_doc, args, scratch=not args.no_check, boot=bool(args.runtime), window=window)
    elif window is not None:
        pre = preflight({}, {}, args, scratch=not args.no_check, window=window)
    else:
        pre = {"ok": True, "scratch": {"skipped": "the configuration stays as it is"}}
    for x in parts:
        if x["op"] == "runtime" and (pre.get("scratch") or {}).get("database_changes"):
            x["database"] = len(pre["scratch"]["database_changes"])
    if itself and pre["ok"] and not args.no_check:
        worse = way_back_trouble(*itself)
        pre.update({"ok": not worse, "way_back": worse or "as before"}, problems=(pre.get("problems") or []) + [worse] * bool(worse))
    wrong = [] if args.no_check else unit_trouble([(i["path"], was, now) for i, was, now in zip(items, pres, posts) if i["kind"] == "file"])
    if wrong:
        pre.update(ok=False, problems=(pre.get("problems") or []) + wrong)
    if not pre["ok"]:
        emit({"ok": False, "command": "apply", "request": request, "refused": "pre-flight failed; nothing changed",
              "preflight": pre})
        return 1
    if args.dry_run:
        before, plan = put_back_before(state_dir, parts), {}
        if args.plan:
            with locked(state_dir):
                rec = new_change(state_dir, args, request, [], [], {"live_config": target, "location": location, "api": None, "restart": restart, "unit": None})
                save(state_dir, rec, {"by": "apply", "outcome": "planned"}, state="planned", deadline=time.time() + args.plan, deadline_at=iso(time.time() + args.plan))
            plan = {"id": rec["id"]}
        emit({"ok": True, "command": "apply", **plan, "request": request, "dry_run": True, "restart": restart, "files": [i["path"] for i in items], **still, "preflight": pre,
              "asks": asking(parts, doc, live_doc, before), **({"put_back_before": before} if before else {})})
        return 0
    expect = expected(live_doc, doc, args.agent)
    api = live_api(args, location)  # the inventory before and after is that of the location reading this config
    try:
        before = live_state(api, args.agent)
    except Exception as e:
        raise Refuse("the live API did not answer (%s); nothing changed" % type(e).__name__)
    seen = look_live(api, location) if window is not None or args.runtime or doc is not live_doc and any(
        has(pkg(e), "tui") for e in changed_parts(doc, live_doc or {})[0] if isinstance(pkg(e), str)) else None
    if restart:
        unit = restartable(api.url, "apply")
    with locked(state_dir):
        if args.planned and load(state_dir, args.planned)["state"] == "planned":
            shutil.rmtree(change_dir(state_dir, args.planned))  # it is made now
        rec = new_change(state_dir, args, request, items, pres, {"live_config": target, "location": location, "api": api.url, "expect": expect, "restart": restart, "unit": unit, **({"sources": dict(SOURCES)} if SOURCES else {}),
            "before": {"plugins_active": sorted(k for k, v in before[0].items() if v[0] == "active" and k.startswith("/")),
                       "mcp_connected": sorted(k for k, v in before[1].items() if v == "connected"), "window": seen}})
    change_id = rec["id"]
    out = {"command": "apply", "id": change_id, "request": request, "live_config": target, "location": location,
           "files": [i["path"] for i in items], **still, "preflight": pre}
    try:
        rec["guard"] = start_guard(state_dir, change_id)
        with locked(state_dir):
            if load(state_dir, change_id)["state"] != "prepared":
                raise Refuse("the confirm deadline passed before the write; nothing written")
            for item in items:
                if value_of(item) != item["pre"]:
                    raise Conflict("%s changed since oc-try read it; nothing written" % item["path"])
            save(state_dir, rec, {"by": "apply", "outcome": "written"}, state="applied")  # first: a write cut short is put back too
            for item, data in zip(items, posts):
                put_item(item, item["post"], data)
    except Refuse as e:
        with locked(state_dir):
            save(state_dir, rec, {"by": "apply", "outcome": "not written", "why": str(e)},
                 state="conflict" if isinstance(e, Conflict) else "reverted")
        emit({"ok": False, **out, "state": rec["state"], "refused": str(e)})
        return 1
    if restart:
        s = service_at(api.url)
        up = bring_up(unit, s and s["pid"], RESTART_S)
        if load(state_dir, change_id)["state"] == "applied" and not up:
            undo(state_dir, change_id, "apply", "OpenCode did not answer after the restart")
        if load(state_dir, change_id)["state"] != "applied":  # by us just now, or by `boot` when it ended at once
            rec = load(state_dir, change_id)
            emit({"ok": False, **out, "state": rec["state"], "put_back": rec["state"],
                  "problems": [e["why"] for e in rec["events"] if e.get("why")][-1:] or ["it was put back"]})
            return 1
        api, out["version"] = live_api(args, location), up["api"].get("/api/info").get("version")
    return on_trial_now(args, state_dir, rec, api, before, expect, out)


def restartable(url, command):
    """The unit to restart for a change that only a restart puts in force; a Refuse when it must not be done from here."""
    s = service_at(url)
    if not s or not s["unit"]:
        raise Refuse("the service that answers is not a unit of this home: a new version or unit cannot be put in force here")
    if unit_of("/proc/self/cgroup") == s["unit"]:
        raise Refuse("this restarts the service it runs in; run it outside: " + UPDATE % command)
    if HOME == pwd.getpwuid(os.getuid()).pw_dir and not updating():
        raise Refuse("this restarts OpenCode, so it waits until no turn runs and needs the person's word: " + UPDATE % command)
    return s["unit"]


def on_trial_now(args, state_dir, rec, api, before, expect, out):
    """The change is made: look at the live service, put it back at once if it is wrong, else say how it is kept."""
    change_id = rec["id"]
    problems = watch(api, before, expect, RESTART_S if rec.get("restart") else args.watch_timeout, args.settle)  # after a restart everything loads anew
    seen = rec["before"].get("window")
    if not problems and seen:
        problems = window_trouble(api, seen, rec.get("location"))
        out["window"] = "opens and answers" if seen["opens"] and not problems else problems[0] if problems else "not judged: it did not open before the change either (%s)" % seen["why"]
    if not problems and rec.get("restart"):
        with locked(state_dir):
            save(state_dir, load(state_dir, change_id), {"by": "apply", "outcome": "runs", "version": out.get("version")})
    if problems:
        if rec.get("restart"):
            outcome = undo(state_dir, change_id, "apply", "; ".join(problems))
            rec = load(state_dir, change_id)
        else:
            with locked(state_dir):
                rec = load(state_dir, change_id)
                outcome = settle(state_dir, rec, "apply", "; ".join(problems))
        emit({"ok": False, **out, "state": rec["state"], "problems": problems, "put_back": outcome})
        return 1
    # The live check took time: the guard, `back` or another writer may have acted meanwhile. Report what is true now.
    with locked(state_dir):
        rec = load(state_dir, change_id)
        try:
            intact = all(value_of(i) == i["post"] for i in rec["items"])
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
          "note": "at the deadline a version that works stays, one that does not goes back" if rec.get("restart") else
                  "at the deadline it stays if OpenCode works, and goes back if it does not" if rec["request"]["op"] == "edit" else
                  "the pre-image is put back at the deadline unless the keep command is run first"})
    return 0


def small_files():
    """OpenCode's own files without its plugins' code: what a command let out of the fence may have changed."""
    return [os.path.join(GLOBAL_CONFIG_DIR, n) for n in OWN_NAMES] + [os.path.join(UNIT_DIR, UNIT)] + [
        os.path.join(at, n) for d in by_presence() for at, _, names in os.walk(d) for n in names]


def cmd_note(args):
    """Another tool is about to change these files: remember them, and how the service stands."""
    state_dir, live_doc = os.path.abspath(args.state_dir), read_doc(os.path.realpath(args.live_config))[1] if os.path.exists(args.live_config) else None
    files = [own_file(f, live_doc) for f in args.file]
    tried = {i["path"] for r in on_trial(state_dir) if r["request"]["op"] != "edit" for i in r["items"]} - set(files)  # they have their own way back
    files += [f for f in map(os.path.realpath, small_files()) if os.path.isfile(f) and f not in tried] if args.own else []
    if not files:
        raise Refuse("say which files: --file PATH, or --own")
    made = [make_item(f) for f in dict.fromkeys(files)]
    api = live_api(args)
    try:
        before = live_state(api, args.agent)
    except Exception:
        before = [{}, {}, None]
    with locked(state_dir):
        rec = new_change(state_dir, args, {"op": "edit", "by": args.by}, [i for i, _ in made], [pre for _, pre in made],
                         {"live_config": os.path.realpath(args.live_config), "location": None, "api": api.url, "restart": False, "unit": None,
                          "noted": {"own": args.own, "before": before, "left": sorted(tried)}})
        save(state_dir, rec, state="noted", deadline=time.time() + 86400)  # the edit may wait for the person's answer
    emit({"ok": True, "command": "note", "id": rec["id"]})
    return 0


def cmd_adopt(args):
    """The files `note` remembered have been changed: put that change on trial like one oc-try made."""
    state_dir = os.path.abspath(args.state_dir)
    if not args.id:
        args.id = next((r["id"] for r in reversed(changes(state_dir)) if r["state"] == "noted" and args.call and r.get("call") == args.call), None)
        if not args.id:
            emit({"ok": True, "command": "adopt", "id": None, "state": "nothing noted"})
            return 0
    with locked(state_dir):
        rec = load(state_dir, args.id)
        if rec["state"] != "noted":
            raise Refuse("change %s is %s, not noted" % (args.id, rec["state"]))
        since = {(i["path"], i["post"]) for r in changes(state_dir) if r["state"] in ("applied", "kept") and r["made"] >= rec["made"] for i in r["items"]}
        if rec["noted"]["own"]:  # what came new
            known = {i["path"] for i in rec["items"]} | set(rec["noted"]["left"])
            rec["items"] += [make_item(f, pre=False)[0] for f in map(os.path.realpath, small_files()) if os.path.isfile(f) and f not in known]
        for item in rec["items"]:
            item["post"] = value_of(item)
        changed = [n for n, i in enumerate(rec["items"]) if i["post"] != i["pre"] and (i["path"], i["post"]) not in since]  # not what oc-try itself made meanwhile
        for to, n in enumerate(changed):  # only what changed is on trial; each keeps its own pre-image
            if to != n and os.path.exists(pre_path(state_dir, rec, n)):
                os.replace(pre_path(state_dir, rec, n), pre_path(state_dir, rec, to))
            elif to != n and os.path.exists(pre_path(state_dir, rec, to)):
                os.unlink(pre_path(state_dir, rec, to))
        rec["items"] = [rec["items"][n] for n in changed]
        for n in range(len(changed), 1000):
            if not os.path.exists(pre_path(state_dir, rec, n)):
                break
            os.unlink(pre_path(state_dir, rec, n))
        if not changed:
            shutil.rmtree(change_dir(state_dir, rec["id"]))
            emit({"ok": True, "command": "adopt", "id": args.id, "state": "nothing changed"})
            return 0
        noted, now, args.confirm_within = rec.pop("noted"), time.time(), args.confirm_within or 180
        rec.update(made=now, deadline=now + args.confirm_within, deadline_at=iso(now + args.confirm_within), before={
            "plugins_active": sorted(k for k, v in noted["before"][0].items() if v[0] == "active" and k.startswith("/")),
            "mcp_connected": sorted(k for k, v in noted["before"][1].items() if v == "connected"),
            "window": opened_before(state_dir) if any(i["path"] == os.path.realpath(os.path.join(GLOBAL_CONFIG_DIR, WINDOW)) for i in rec["items"]) else None})
        was = pre_path(state_dir, rec, next((n for n, i in enumerate(rec["items"]) if i["path"] == rec["live_config"]), -1))
        try:
            old, new = read_doc(was)[1] if os.path.exists(was) else None, read_doc(rec["live_config"])[1]
        except Refuse:
            old = new = None
        rec["expect"] = expected(old, new, rec["agent"]) if old is not None and new is not None else expected({}, {}, rec["agent"])
        save(state_dir, rec, {"by": "adopt", "outcome": "written"}, state="applied")
    out = {"command": "adopt", "id": rec["id"], "request": rec["request"], "files": [i["path"] for i in rec["items"]]}
    content = lambda path: read_bytes(path) if os.path.exists(path) else None
    broken = config_problem() if any(i["path"] == rec["live_config"] for i in rec["items"]) else None
    broken = broken or "; ".join(unit_trouble([(i["path"], content(pre_path(state_dir, rec, n)), content(i["path"])) for n, i in enumerate(rec["items"]) if i["kind"] == "file"]))
    if broken:  # Core goes on with the last valid text while it runs, and has nothing when it starts again
        with locked(state_dir):
            rec = load(state_dir, rec["id"])
            outcome = settle(state_dir, rec, "adopt", broken)
        emit({"ok": False, **out, "state": rec["state"], "problems": [broken], "put_back": outcome})
        return 1
    rec["guard"] = start_guard(state_dir, rec["id"])
    before = [{k: tuple(v) for k, v in noted["before"][0].items()}, noted["before"][1], noted["before"][2]]
    return on_trial_now(args, state_dir, rec, live_api(args), before, rec["expect"], out)


def cmd_keep(args):
    state_dir = os.path.abspath(args.state_dir)
    with locked(state_dir):
        rec = load(state_dir, args.id)
        if rec["state"] != "applied":
            raise Refuse("change %s is %s, not applied" % (args.id, rec["state"]))
        if any(value_of(i) != i["post"] for i in rec["items"]):
            raise Refuse("a file of change %s was changed again since; put it on trial again or take it back" % args.id)
        fd = os.open(os.path.join(change_dir(state_dir, args.id), "kept"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        save(state_dir, rec, {"by": "keep", "outcome": "kept", **({"saw": args.saw} if args.saw else {})}, state="kept")
    emit({"ok": True, "command": "keep", "id": args.id, "state": "kept"})
    return 0


def taken_up(rec, timeout=30):
    """Waits until the live service shows what a change took away again, and no longer what it brought. -> what is still missing"""
    was, brought = rec["before"], rec["expect"]
    s = service_at(rec.get("api"))
    if not s or not s["api"] or not any(brought.get(k) for k in ("active", "gone", "mcp_may_go", "connect")):
        return []
    again = {"active": [d for d in brought["gone"] if any(under(k, d) for k in was["plugins_active"])], "gone": brought["active"], "mcp_may_go": [],
             "connect": [n for n in brought["mcp_may_go"] + brought["connect"] if n in was["mcp_connected"]]}
    return watch(s["api"], [{}, {}, None], again, timeout, 0.3)


def cmd_back(args):
    state_dir = os.path.abspath(args.state_dir)
    rec = load(state_dir, args.id)
    if rec.get("restart"):
        restartable(rec["api"], "back")
    outcome = undo(state_dir, args.id, "back", None, asked=args.session)
    rec = load(state_dir, args.id)
    emit({"ok": outcome != "conflict", "command": "back", "id": args.id, "state": rec["state"], "put_back": outcome,
          "live_config": rec["live_config"], "files": [i["path"] for i in rec["items"]], **({"not_yet": late} if (late := outcome != "conflict" and not rec.get("restart") and taken_up(rec)) else {})})
    return 0 if outcome != "conflict" else 1


def cmd_status(args):
    state_dir = os.path.abspath(args.state_dir)
    listed = [load(state_dir, args.id)] if args.id else [r for r in changes(state_dir) if not args.session or r.get("session") == args.session]
    sets = read_state(state_dir, "good/sets.json", [])
    emit({"ok": True, "command": "status", "state_dir": state_dir, "changes": [public(r) for r in listed[-args.last:]], "worked": [
        {"set": x["hash"][:12], "at": iso(x["at"]), "files": len(x["files"]), "links": x["links"]} for x in sets],
        "restored": read_state(state_dir, "restored.json", [])[-5:]})
    return 0


def cmd_boot(args):
    """Just before the service starts. Never stops a start: whatever goes wrong here is said and left."""
    state_dir, now = os.path.abspath(args.state_dir), time.time()
    mine(state_dir)
    unit = unit_of("/proc/self/cgroup")
    count = sc("show", unit, "-p", "NRestarts", "--value", seconds=5) if unit else None
    count = int(count) if count and count.isdigit() else None
    with locked(state_dir, 5):
        w = read_state(state_dir, "watch.json", {})
        crashed = count is not None and count > (w.get("restarts") or 0) and count > 0  # systemd brought it back after a failure
        w["restarts"], w["silent"], w["unit"] = count, [], unit
        w["crashes"] = [t for t in w.get("crashes", []) if now - t < CRASH_WINDOW_S] + ([now] if crashed else [])
        was, done = config_problem(), []
        bad = was
        while bad and len(done) < 4:
            step = step_back(state_dir, w, "the configuration could not be read (%s)" % bad, "boot")
            if not step:
                break
            done, bad = done + step, config_problem()
        if not was and crashed and not updating() and (on_trial(state_dir) or len(w["crashes"]) >= 2):
            done = step_back(state_dir, w, "OpenCode ended by itself %d time(s) in %d minutes" % (len(w["crashes"]), CRASH_WINDOW_S // 60), "boot")
        if done:
            w["crashes"] = []
        write_state(state_dir, "watch.json", w)
    emit({"ok": True, "command": "boot", "crashed": crashed, "crashes": len(w["crashes"]), "config": was, "done": done})
    return 0


def cmd_tend(args):
    """Every two minutes, from outside the service."""
    state_dir, now, act = os.path.abspath(args.state_dir), time.time(), None
    mine(state_dir)
    for rec in on_trial(state_dir):  # its guard is gone (the machine restarted, say)
        if now > rec["deadline"] + 60:
            due(state_dir, rec, "tend")
    with locked(state_dir, 30):
        for rec in changes(state_dir):
            if rec["state"] in ("prepared", "noted") and now > rec["deadline"] + 60:
                shutil.rmtree(change_dir(state_dir, rec["id"]), ignore_errors=True)
            if rec["state"] == "planned" and now > rec["deadline"]:
                save(state_dir, rec, {"by": "tend", "outcome": "not made"}, state="dropped")
        for rec in [r for r in changes(state_dir) if r["state"] in ("kept", "reverted", "conflict", "dropped")][:-KEEP_CHANGES]:
            shutil.rmtree(change_dir(state_dir, rec["id"]), ignore_errors=True)
        aside = os.path.join(state_dir, "broken")
        for name in sorted(os.listdir(aside))[:-10] if os.path.isdir(aside) else []:
            shutil.rmtree(os.path.join(aside, name), ignore_errors=True)
    s = service(state_dir) or fallen(state_dir)
    if not s or s["age"] < args.young:
        emit({"ok": True, "command": "tend", "service": "starting" if s else "not running", "done": []})
        return 0
    well = answers(s, args.answer_within) or answers(s, args.answer_within)
    if well:
        for rec in changes(state_dir):
            if untold(rec, ("outcome", "trial") if rec.get("restart") else ("outcome",)) and now - os.path.getmtime(os.path.join(change_dir(state_dir, rec["id"]), "apply.json")) < 86400:
                tell(state_dir, rec["id"], s["api"])
        tell_restored(state_dir, s["api"])
    seen, back = look_at_new(state_dir, s["api"], args) if well else None, []
    with locked(state_dir, 30):
        w, learned = read_state(state_dir, "watch.json", {}), None
        if well:
            w["silent"] = []
            if seen:
                back = window_shut(state_dir, w, seen)
            learned = learn(state_dir, w, s, args.prove_after)
        elif not updating():
            w["silent"] = [t for t in w.get("silent", []) if now - t < 3600] + [now]
            proven = [x["hash"] for x in read_state(state_dir, "good/sets.json", [])[:1]] == [own_set(state_dir)["hash"]]
            if len(w["silent"]) >= 3 and now - w["silent"][0] >= args.silent_for * (2 if proven else 1):
                act = step_back(state_dir, w, "OpenCode has not answered for %d s" % (now - w["silent"][0]), "tend")
                w["silent"] = []
        write_state(state_dir, "watch.json", w)
    if act or act is not None and s["pid"]:  # not under the lock: what starts the service takes it too (one that failed on files that are as they were is stack-heal's)
        act = act + [{"service": revive(s) or "not restarted: it is not a unit of this home"}]
        if len(act) == 1:
            say("OpenCode 没有反应，已自动重启", "没有需要放回的改动。")
    emit({"ok": True, "command": "tend", "service": "answers" if well else "silent" if s["pid"] else "does not start", "learned": learned, "done": (act or []) + back})
    return 0


def look_at_new(state_dir, api, args):
    """Whether OpenCode's window opens on a set of files that is new, however it came. Asked once for each set, again two minutes later when it did not open,
    then every ten. -> what was seen, or None when there was nothing to ask"""
    now, sets, known = own_set(state_dir), read_state(state_dir, "good/sets.json", []), read_state(state_dir, "watch.json", {}).get("window") or {}
    if sets and sets[0]["hash"] == now["hash"] or known.get("hash") == now["hash"] and (not known["bad"] or known["bad"] > 1 and time.time() - known["at"] < 600):
        return None
    seen = {**look_live(api), "hash": now["hash"], "bad": 0, "at": time.time()}
    if seen["opens"] is False:
        seen["bad"] = 1 + (known["bad"] if known.get("hash") == now["hash"] else 0)
        if seen["bad"] > 1:  # is it the set? A bare window is asked, and nothing that only a restart puts in force may differ
            unit = lambda x: {p: v for p, v in x["files"].items() if under(p, os.path.realpath(UNIT_DIR))}
            with contextlib.suppress(Exception), Scratch(find_elf(args), [], {}, 60) as box:
                box.ready()
                seen["sure"] = not box.look() and bool(sets and sets[0].get("window")) and sets[0]["links"] == now["links"] and unit(sets[0]) == unit(now)
    return seen


def window_shut(state_dir, w, seen):
    """Take in what was seen of the window; when a new set keeps it from opening, go back to the last one it opened on. -> what was put back"""
    w["window"], why = seen, "OpenCode's window does not open: %s" % seen.get("why")
    if seen["bad"] < 2 or own_set(state_dir)["hash"] != seen["hash"]:
        return []
    back = step_back(state_dir, w, why, "tend") if seen.get("sure") and not updating() else []
    if not back and seen["bad"] == 2:
        say("OpenCode 的窗口打不开", "服务还在运行。原因：%s" % seen.get("why"))
    return back


def learn(state_dir, w, s, prove_after):
    """Whether the set as it is now has proved itself: nothing on trial, every plugin it names active, up for a while, and a turn that ended well on it."""
    now, sets = own_set(state_dir), read_state(state_dir, "good/sets.json", [])
    if sets and sets[0]["hash"] == now["hash"]:
        w.pop("trying", None)
        return None
    window = w.get("window") if (w.get("window") or {}).get("hash") == now["hash"] else {}
    if sets and sets[0].get("window") and window.get("opens") is not True and window.get("opens", False) is not None:
        return "not proven: OpenCode's window does not open on it"
    since = (w.get("trying") or {}).get("since") if (w.get("trying") or {}).get("hash") == now["hash"] else None
    if not runs_this(s, now["files"]):
        w.pop("trying", None)
        return "not proven: the service that runs was started before this version or unit came"
    if since is None or since < time.time() - s["age"]:  # what counts is this run of the service on this very set
        w["trying"] = {"hash": now["hash"], "since": time.time()}
        return "watching a set that is new"
    if time.time() - since < prove_after or on_trial(state_dir):
        return "watching a set that is new"
    try:
        if any(state != "active" for key, (state, _) in live_state(s["api"])[0].items() if key.startswith("/")):
            return "not proven: a plugin is not active"
        if not ended_well(s["api"], since):
            return "not proven: no turn has ended well on it yet"
    except Exception as e:
        return "not proven: %s" % type(e).__name__
    if not keep_set(state_dir, dict(now, window=bool(window.get("opens"))), time.time()):
        return "not proven: a file changed meanwhile"
    w.pop("trying", None)
    w["failed"] = {}
    return "kept as a set that works"


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--live-config", default=DEFAULT_LIVE, metavar="PATH", help="default: %(default)s")
    common.add_argument("--state-dir", default=DEFAULT_STATE, metavar="PATH", help="default: %(default)s")
    common.add_argument("--api", metavar="URL", help="live API (password in OC_TRY_API_PASSWORD); default: from " + SERVICE_FILE)
    common.add_argument("--elf", metavar="PATH", help="OpenCode binary for the scratch server; default: behind " + LAUNCHER)
    p = argparse.ArgumentParser(prog="oc-try", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    many = dict(action="append", default=[])
    c = sub.add_parser("check", parents=[common], help="pre-flight only; changes nothing live")
    v = sub.add_parser("preview", parents=[common], help="keep a scratch server with the candidate up and say how to open its window")
    v.add_argument("--minutes", type=float, default=20, metavar="M")
    for s in (c, v):
        s.add_argument("--plugin", metavar="DIR", **many)
        s.add_argument("--mcp", metavar="NAME=JSON", help="an MCP server as mcp.servers.NAME would hold it", **many)
        s.add_argument("--config", metavar="FILE", help="a whole candidate configuration instead")
        s.add_argument("--runtime", metavar="DIR", help="with this new version of OpenCode: what `core build` made, or a release")
    a = sub.add_parser("apply", parents=[common], help="pre-flight, write, verify, guard; several of these make one change")
    a.add_argument("--plugin-add", metavar="DIR", **many)
    a.add_argument("--plugin-replace", nargs=2, metavar=("OLD", "NEW"), **many)
    a.add_argument("--plugin-remove", metavar="DIR", **many)
    a.add_argument("--mcp-add", metavar="NAME=JSON", help="add or replace mcp.servers.NAME", **many)
    a.add_argument("--mcp-remove", metavar="NAME", **many)
    a.add_argument("--file", metavar="PATH=SOURCE", help="make this file of OpenCode's own hold what SOURCE holds (PATH= takes it away)", **many)
    a.add_argument("--runtime", metavar="DIR", help="a new version of OpenCode itself: what `core build` made, or a staged release; run under `ocsvc update`")
    a.add_argument("--config", metavar="FILE", help="a whole configuration instead of single edits")
    a.add_argument("--location", metavar="DIR", help="location of the live service to verify in; default: none for "
                   "the global config, the project directory for <project>/[.opencode/]opencode.json[c]")
    a.add_argument("--install", action="store_true", help="copy a plugin's folder, or the \"dir\" of an MCP server, to a release of its own first (what is under ~/.local/share already stays)")
    a.add_argument("--dry-run", action="store_true", help="compose and check it all, say what the person is asked; nothing OpenCode uses changes")
    a.add_argument("--plan", type=float, metavar="S", help="with --dry-run: put it on record as waiting for S seconds until no turn runs")
    a.add_argument("--planned", metavar="ID", help="make the change that waits on record as ID")
    a.add_argument("--no-check", action="store_true", help="skip the scratch server (static checks still run)")
    n = sub.add_parser("note", parents=[common], help="remember files another tool is about to change")
    n.add_argument("--file", metavar="PATH", **many)
    n.add_argument("--own", action="store_true", help="every small file of OpenCode's own: for a command that may change any of them")
    n.add_argument("--by", default="a tool", metavar="TOOL")
    d = sub.add_parser("adopt", parents=[common], help="put a noted change on trial once it is made")
    d.add_argument("id", metavar="ID", nargs="?", help="default: what was noted for --call")
    for s in (a, n, d):
        s.add_argument("--confirm-within", type=float, metavar="S", help="default: 180, and 1800 after a restart of OpenCode")
        s.add_argument("--session", metavar="ID", help="the session it is for: it is told what becomes of the change")
        s.add_argument("--call", metavar="ID", help="the tool call that makes it")
        s.add_argument("--agent", metavar="NAME", help="the agent that makes it: the change must leave it able to put things right")
        s.add_argument("--summary", metavar="TEXT", help="one plain sentence: what changes for the person")
    for s in (a, d):
        s.add_argument("--watch-timeout", type=float, default=20, metavar="S", help="how long to wait for the live service")
        s.add_argument("--settle", type=float, default=2, metavar="S", help="pause before the first live check")
    k = sub.add_parser("core", parents=[common], help="OpenCode's own source: a working copy of what runs, its build")
    k.add_argument("step", choices=["source", "build", "stage"])
    k.add_argument("folder", nargs="?", metavar="DIR")
    k.add_argument("--branch", metavar="NAME", help="source: the branch to make (default: a name with the time)")
    k.add_argument("--version", metavar="V", help="build: default is the next one after the version that runs")
    sub.add_parser("boot", parents=[common], help="for the service's unit (ExecStartPre)")
    t = sub.add_parser("tend", parents=[common], help="for a timer, every two minutes")
    t.add_argument("--prove-after", type=float, default=PROVE_S, metavar="S", help="how long a set must run before it counts as one that works")
    t.add_argument("--silent-for", type=float, default=SILENT_S, metavar="S", help="how long the service must be silent before it is restarted")
    t.add_argument("--answer-within", type=float, default=20, metavar="S", help="how long one answer may take; asked twice")
    t.add_argument("--young", type=float, default=120, metavar="S", help="a service younger than this is left to start")
    for s in (c, v, a):
        s.add_argument("--timeout", type=float, default=90, metavar="S", help="scratch server time limit")
    for s in (c, a):
        s.add_argument("--expect-tool", metavar="NAME", **many)
    for name, text in (("keep", "confirm a change"), ("back", "put the pre-image back now"),
                       ("guard", "internal: wait for the deadline of a change, then settle it")):
        s = sub.add_parser(name, parents=[common], help=text)
        s.add_argument("id", metavar="ID")
        if name == "keep":
            s.add_argument("--saw", metavar="TEXT", help="what you looked at that shows it works")
        if name == "back":
            s.add_argument("--session", metavar="ID", help="the OpenCode session that asks for it")
    s = sub.add_parser("status", parents=[common], help="changes, the sets that worked, what was put back")
    s.add_argument("id", nargs="?", metavar="ID")
    s.add_argument("--session", metavar="ID")
    s.add_argument("--last", type=int, default=10, metavar="N")
    return p


def main(argv=None):
    sys.dont_write_bytecode = True  # oc_core.py is loaded from here: nothing is left beside it
    args = parser().parse_args(argv)
    with contextlib.suppress(ValueError):  # not in the main thread
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # stopped on the way: the scratch server goes too
    try:
        if args.command == "guard":
            return guard_run(os.path.abspath(args.state_dir), args.id)
        if args.command in ("check", "preview") and not (args.plugin or args.mcp or args.config or args.runtime):
            raise Refuse("say what to look at: --plugin DIR, --mcp NAME=JSON, --runtime DIR or --config FILE")
        if args.command == "core" and args.step != "build" and not args.folder:
            raise Refuse("say which folder")
        return {"check": cmd_check, "preview": cmd_preview, "apply": cmd_apply, "note": cmd_note, "adopt": cmd_adopt, "keep": cmd_keep,
                "core": cmd_core, "back": cmd_back, "status": cmd_status, "boot": cmd_boot, "tend": cmd_tend}[args.command](args)
    except Refuse as e:
        emit({"ok": False, "command": args.command, "refused": str(e), **({"held_by": e.change} if isinstance(e, Held) else {})})
        return 2


if __name__ == "__main__":
    sys.exit(main())
