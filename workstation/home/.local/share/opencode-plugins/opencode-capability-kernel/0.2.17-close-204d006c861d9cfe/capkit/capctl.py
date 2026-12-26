#!/usr/bin/env python3
"""Capability registry and the Plugin Creator pipeline: Discover → Specify → Generate → Build → Test → Inspect →
Stage → Activate → Monitor. The OpenCode plugin (plugin/index.js) calls this for everything that does not need the
running host; the host-bound steps (registering the MCP server, checking it connected) stay in the plugin.

Layout under ROOT (OPENCODE_CAP_ROOT, default ~/.local/share/opencode-capabilities):
  kernel/                  everything this kernel keeps, and nothing of the kernel before it (see "the kernel's own state" below):
    state.json             capabilities, versions, active/pinned version, state, failures, fixes, approvals; and the ledger entry of its last change
    events.jsonl           hash-chained ledger of every change, derived from state.json
    packages/<id>/<ver>-<sha12>/   immutable built versions (read-only files)
    frozen/                copies of what versions use outside themselves
    snapshots/             private copies of what lies outside a project, taken after the person's yes and compared with the copy the yes
                           was recorded with (the build's sandbox lays an equal one where it was copied from); gone when the command ends
    empty                  an empty file the sandboxes lay over files they hide
  registry.json, events.jsonl, packages/   the kernel before this one (0.1.8): read once, at the takeover, never written. Once exclusion is
                           established (capctl admission, "the fence") registry.json is a directory that names it, and the older kernel's file
                           is kept unchanged beside it as registry.json.fenced, until the release puts it back
  drafts/<id>/             the editable source (a git repository; code intelligence can bind to it), unless OPENCODE_CAP_DRAFTS
                           names another folder: then that holds the sources, agents may write them, and only
  history/<id>/            their git directory stays here
  state/<id>/              runtime state a capability may write
  logs/<id>/<ver>/         test and smoke logs

Every command prints one JSON object. Exit code 0 = ok, 1 = refused/failed (the JSON says why).
"""
from __future__ import annotations

import argparse
import fnmatch
import functools
import hashlib
import json
import keyword
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from capkit import boundary, closure, hosts, journal, store, viewfs  # noqa: E402
from capkit.store import Ledger, atomic_write_bytes, atomic_write_json, canonical, file_lock, fsync_dir, fsync_tree, fsync_up, read_json, sha256_bytes, tree_digest  # noqa: E402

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
# The editable sources. Apart from ROOT where a host protects ROOT from its agents (what is in it runs later): a draft runs
# nowhere but in the sandbox, so writing one needs nobody's approval.
DRAFTS = Path(os.environ.get("OPENCODE_CAP_DRAFTS") or ROOT / "drafts")
CAPKIT = HERE  # shared runtime library; every built version carries its own copy (RUNTIME_DIR)
AS_TESTED = "as-tested.json"  # beside it: what the version uses outside itself, for the launcher to compare
RUNTIME_DIR = ".runtime"  # <package>/.runtime/capkit: the exact runtime bytes the version was tested with
ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{1,60}$")
MCP_TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")  # a declared server names its own tools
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
    "~/.local/share/opencode-figures/sessions",            # figures shown to the user, pictures fetched for one among them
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
# A project's own registry (<account root>/projects/<key>) has a project.json naming the project's folders. What its
# capabilities may write without a question is what the project's own MCP servers may: the project.
PROJECT_FILE = "project.json"
# Written by the project but run outside any sandbox later (git hooks, the host's own configuration): never writable.
PROJECT_KEEP = (".git", ".opencode", ".claude", "opencode.json", "opencode.jsonc")
AUTO = {"network": False, "units": False, "gui": False, "gpu": False}
PROFILES = ("generated", "media")
# Which versions are the maintainer's own. Never read off a manifest: an agent writes that (2026-12-14 review: a draft calling itself
# first-party got the user's session bus without a question). It is said in the registry, which agents cannot write, by
# `capctl build --first-party`; those built before that flag are named here by the hash of their bytes, and this file comes with the kernel.
FIRST_PARTY = read_json(HERE / "first-party.json") or {}


def first_party(cid: str, v: dict | None) -> bool:
    return bool(v) and (v.get("first_party") is True or v.get("source_sha256") in FIRST_PARTY.get(cid, []))


class Refused(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def need(ok, code, message, **extra):
    if not ok:
        raise Refused(code, message, **extra)


def project_dirs() -> list[str]:
    return [os.path.realpath(d) for d in (read_json(ROOT / PROJECT_FILE) or {}).get("directories", [])]


def view_dirs() -> list[str]:
    """The folder of the project a capability of the account is started for: it sees that one, and no other."""
    try:
        said = json.loads(os.environ.get("OPENCODE_CAP_VIEW") or "[]")
    except ValueError:
        said = []
    return [d for d in (os.path.realpath(x) for x in said if isinstance(x, str) and os.path.isabs(x)) if os.path.isdir(d) and not within(HOMEDIR, [d])]


def within(path: str, folders) -> bool:
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in folders)


# --- the kernel's own state ----------------------------------------------------------------------------------------------------------------------------
# Everything this kernel keeps lies in a folder of its own, ROOT/kernel, where ROOT is OPENCODE_CAP_ROOT (the plugin's `root` option): never found
# by HOME or XDG, so a copy of a root is a whole rehearsal of it. The older kernel's files (ROOT/registry.json, ROOT/events.jsonl, their locks,
# ROOT/packages) are read at a takeover and never written, renamed, chmod-ed, touched or deleted here.
#
# ONE PUBLICATION AND RECOVERY PROTOCOL (2026-12-15, review 40b, findings 7, 9 to 12 and 14; journal.py says it whole):
#   kernel/events.jsonl     THE RECORD: a hash-chained ledger whose entries carry what they changed and the digest of the state they leave. A change
#                           is one append of a whole entry (fsynced, put in place whole). That append is the commit: before it nothing changed,
#                           after it the change is made. Nothing else is a commit point.
#   kernel/state.json       a checkpoint of the state at one entry of the ledger (seq, head, digest), written after the append. One that lags is
#                           brought level from the ledger, one that is gone is rebuilt from it (never taken for a first takeover), one that says
#                           anything else is refused.
#   kernel/state.lock       held by every command for its validation and for its change (locked(); re-entrant within a process). Every command
#                           first reads and checks THE WHOLE LEDGER (every entry: its place, the line before it, the state it leads to) and the
#                           checkpoint against it (current()); a command whose record is broken anywhere is refused before it does anything.
#   kernel/packages/<id>/<ver>/   immutable versions, each this kernel's own copy (never a link to another kernel's file), checked against its
#                           digest (tree_sha256) before it is published and by the launcher before every start. A package is put in its place
#                           under the lock, after the record was checked and just before the entry that names it is appended; one no entry names
#                           (a stop between) is the only kind ever replaced or taken away, and only under the lock.
#   kernel/frozen/          copies of what versions use outside themselves (the account's, also for its projects: store_root)
#                           Published packages (and the copies a version runs) are synced file by file and folder by folder, the deepest first,
#                           before they are named, and named before the entry (store.fsync_tree, fsync_up; review 41b, finding 10). A build's
#                           commit of its draft is staged (objects only, synced: boundary.harden) and made the draft's branch and index only
#                           after its entry (finding 9), which names what publishing it needs; one owed is published by the next build (review
#                           43b, findings 6 and 7: "a build's git commit and its ledger entry" below).
#   activation              pending (durable, its owner's trial only) → verified (what is served) or ended: "one activation protocol" below
#                           (review 41b, findings 5 and 11). `active` is always a version that came up, or one a maintainer recorded.
#   kernel/hosts/<pid>.lock held by every OpenCode that runs this kernel, for its life (hosts.py): every other OpenCode of the root is an older host,
#                           and so is one whose configuration starts the older kernel for it. <pid>.<token>.lock: one load of the plugin (an
#                           activation's owner). While an older host runs, nothing new is served (OLDER_HOST_RUNNING), and what is served is only
#                           what the older kernel serves too; where its registry is here, the same holds until exclusion is established at the
#                           configuration (admission --establish; ADMISSION_NOT_ESTABLISHED; review 41b, finding 6), at every registry root of
#                           the account, the projects' included (review 43b, finding 2: "every registry an older kernel can use").
# ROOT/state, ROOT/logs and ROOT/smoke are the capabilities' own data, shared by every version whichever kernel runs it.
KERNEL_DIR = "kernel"
STATE_SCHEMA = "opencode.capability-kernel/state-v2"  # v1 (0.2.11, never released): a state file the ledger followed
V1, V2 = "opencode.capability-registry/v1", "opencode.capability-registry/v2"  # the older kernels' registries, read at a takeover
SANDBOX = 2  # in a version's record: built for the closed sandbox
SERVING = ("active", "state", "pinned")  # what decides what is served
NOTES: list[str] = []  # what a command settled on its way (a checkpoint brought level or rebuilt), for its answer
store.FAIL_STOP = lambda message: print(json.dumps({"ok": False, "error": {"code": "LEDGER_UNSETTLED", "message": message}, "stopped": True,
                                                    **({"notes": NOTES} if NOTES else {})}, ensure_ascii=False, default=str), flush=True)
TAKEOVER_WAIT = float(os.environ.get("OPENCODE_CAP_TAKEOVER_WAIT") or 30)  # seconds the takeover waits for the older kernel to finish a change
INVALID = ("STATE_UNREADABLE", "LEDGER_BROKEN")  # the record itself is not what this kernel wrote: nothing is served or changed from it


def kernel_version() -> str:
    try:
        return json.loads((HERE.parent / "plugin" / "package.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return "unknown"


def kdir() -> Path:
    return ROOT / KERNEL_DIR


def state_path() -> Path:
    return kdir() / "state.json"


def reg_path() -> Path:
    """The record this kernel serves from (inspect names it)."""
    return state_path()


def packages_dir() -> Path:
    return kdir() / "packages"


_HELD: dict[str, int] = {}


@contextmanager
def locked():
    """The state lock (kernel/state.lock): re-entrant within this process, so that a command holding it may read the state again."""
    path = str(kdir() / "state.lock")
    if path in _HELD:
        _HELD[path] += 1
        try:
            yield
        finally:
            _HELD[path] -= 1
        return
    kdir().mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        _HELD[path] = 1
        try:
            yield
        finally:
            del _HELD[path]


def holds_lock() -> bool:
    return str(kdir() / "state.lock") in _HELD


def ledger() -> Ledger:
    """The kernel's ledger (its folder is made by the first change, not by looking)."""
    return Ledger(kdir() / "events.jsonl", make=holds_lock())


def legacy_paths() -> dict[str, Path]:
    """The older kernel's: read at a takeover, never written. Its registry is ROOT/registry.json, or, while exclusion is established (the fence
    stands there: fence_state), the same file put aside as ROOT/registry.json.fenced."""
    at = ROOT / "registry.json"
    reg = at
    if at.is_dir() and not at.is_symlink():
        reg = ROOT / FENCED
        if not reg.exists():  # a fence stopped after its exchange, before the registry was put aside under its name (settle_fence finishes it)
            reg = next((x for x in sorted(ROOT.glob(".registry-fence-*")) if x.is_file() and not x.is_symlink()), reg)
    return {"registry": reg, "ledger": ROOT / "events.jsonl", "lock": ROOT / "registry.lock", "packages": ROOT / "packages"}


# --- THE FENCE: no older kernel serves this root once exclusion is established (review 42b, finding 7) -------------------------------------------
# An older kernel (0.1.x, every 0.2.x before hosts.PROTOCOL) serves what ROOT/registry.json says, read by its own `desired` each time a host of
# it starts or changes something, and writes it the same way (a whole new file put in its place). Whatever starts it (the service, a TUI, a
# configuration nobody governs, an OPENCODE_CONFIG elsewhere, a plugin folder Core discovers, a node program that loads its plugin), it reads
# that file. So exclusion is made THERE, at the one thing every older host needs: `admission --establish` exchanges ROOT/registry.json with a
# directory of the same name (renameat2 RENAME_EXCHANGE: no moment without one or the other) holding a note (FENCE) of what it is, and keeps the
# file, unchanged (the same inode, bytes and mtime), as ROOT/registry.json.fenced. An older kernel then cannot read its registry (a directory:
# its read raises, its `desired` answers nothing and its host serves nothing) nor replace it (a file is not renamed over a directory); this
# kernel reads it from where it was put aside. `admission --release` puts it back, the same way, when no host of this kernel runs.
# A root without one gets the directory all the same: an older kernel cannot begin one there either.
FENCED = "registry.json.fenced"
FENCE_NOTE = "FENCE"


def fence_state(root: Path | None = None) -> dict:
    """{"fenced": the fence stands at <root>/registry.json (default ROOT), "token": what its note says (the admission names it), "kept": the older
    kernel's registry is put aside}."""
    root = ROOT if root is None else Path(root)
    at = root / "registry.json"
    token = None
    if at.is_dir() and not at.is_symlink():
        try:
            token = json.loads((at / FENCE_NOTE).read_text()).get("token")
        except (OSError, ValueError, AttributeError):
            token = None
    return {"fenced": token is not None, "token": token, "kept": (root / FENCED).is_file()}


def _exchange(a: Path, b: Path) -> None:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(str(a)), -100, os.fsencode(str(b)), 2) != 0:  # AT_FDCWD, RENAME_EXCHANGE
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), str(b))


def settle_fence(root: Path | None = None) -> list[str]:
    """What a stop in the middle of laying or lifting the fence left (a <root>/.registry-fence-* entry), finished or taken back. Under the state lock."""
    root = ROOT if root is None else Path(root)
    done, at = [], root / "registry.json"
    for x in sorted(root.glob(".registry-fence-*")):
        if x.is_file() and not x.is_symlink() and at.is_dir() and not (root / FENCED).exists():
            os.rename(x, root / FENCED)  # exchanged, not yet put aside under its name: the fence stands
            done.append(f"the older kernel's registry, exchanged with the fence, is put aside as {FENCED}")
        elif x.is_dir() and not x.is_symlink():
            shutil.rmtree(x)  # a fence that was never put in place, or one taken out
            done.append(f"{x.name}, a fence not in place, is removed")
    if done:
        fsync_dir(root)
    return done


def lay_fence(token: str, root: Path | None = None) -> None:
    root = ROOT if root is None else Path(root)
    at, kept = root / "registry.json", root / FENCED
    need(not at.is_symlink() and not kept.exists(), "FENCE_UNCLEAR", f"{at} is a link, or {kept} is there already: nothing is fenced while it is unclear which "
         "file the older kernel serves from", next_action=f"Look at {root}: restore registry.json as the older kernel left it, then establish again.")
    tmp = root / f".registry-fence-{token}"
    tmp.mkdir(mode=0o700)
    atomic_write_json(tmp / FENCE_NOTE, {"token": token, "kernel": kernel_version(), "at": time.time(), "what": "Exclusion of older capability "
                      "kernels (capctl admission): they serve what ROOT/registry.json says, and this directory says nothing. Their registry is kept "
                      f"unchanged as {FENCED}. `capctl admission --release` of the kernel that laid it puts it back; nothing else should."})
    _paused("fence")
    if at.is_file():
        _exchange(tmp, at)
        fsync_dir(root)
        _paused("fence_exchanged")
        os.rename(tmp, kept)
    else:
        try:
            os.rename(tmp, at)  # a directory is not renamed over a file: an older kernel that began its registry meanwhile keeps it
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise Refused("FENCE_UNCLEAR", f"an older kernel began its registry {at} while the fence was laid: nothing is fenced",
                          next_action="Do it again: that registry is fenced as every older registry is (it needs the account's admission).") from None
    fsync_dir(root)


def lift_fence(root: Path | None = None) -> None:
    root = ROOT if root is None else Path(root)
    at, kept = root / "registry.json", root / FENCED
    if not fence_state(root)["fenced"]:
        return
    tmp = root / f".registry-fence-{os.urandom(8).hex()}"
    if kept.is_file():
        os.rename(kept, tmp)
        fsync_dir(root)
        _exchange(tmp, at)  # the registry back in its place, the fence where it was put aside
    else:
        os.rename(at, tmp)
    fsync_dir(root)
    shutil.rmtree(tmp)
    fsync_dir(root)


def mark_active(c: dict) -> None:
    for k, v in c["versions"].items():
        if k == c.get("active"):
            v["status"] = "active"
        elif v.get("status") == "active":
            v["status"] = "retired"


def serving_of(c: dict | None) -> dict | None:
    return None if c is None else {k: c.get(k) for k in SERVING}


def digest(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()


def plain(x):
    return json.loads(json.dumps(x, default=str))


def served_by(c: dict | None) -> str | None:
    """The version a capability's record has served (desired; withholding aside), or None."""
    return c.get("active") if c and c.get("state") == "active" and c.get("active") in (c.get("versions") or {}) else None


def agrees(c: dict | None, said: dict) -> bool:
    if said.get("gone"):
        return c is None
    return c is not None and all(c.get(k) == said[k] for k in SERVING if k in said)


def committed(records: list) -> dict[str, dict]:
    """{capability: what the older kernel's ledger records leave it serving} (read at a takeover, to say where its registry differs)."""
    out: dict[str, dict] = {}
    for r in records:
        cid, op = r.get("id"), r.get("op")
        if r.get("superseded"):
            continue
        if isinstance(r.get("serving"), dict):
            for k, s in r["serving"].items():
                out[k] = dict(s) if s else {"active": None, "state": None, "gone": True}
        elif op == "activate":
            out[cid] = {**out.get(cid, {}), "active": r.get("active", r.get("version")), "state": "active"}
        elif op in ("disable", "enable", "quarantine", "unquarantine", "pin", "unpin", "shared") and cid:
            s = dict(out.get(cid, {}))
            if op in ("disable", "shared"):
                s["state"] = "disabled"
            elif op == "enable":
                s["state"] = "active"
            elif op == "quarantine":
                s["state"] = "quarantined"
            elif op == "unquarantine":
                if "active" in s:
                    s["state"] = "active" if s["active"] else "built"
                else:
                    s.pop("state", None)
            elif op == "pin":
                s["pinned"] = r.get("version")
            else:
                s["pinned"] = None
            out[cid] = s
        elif "active" in r and cid and op not in ("intent",):
            s = {**out.get(cid, {}), "active": r["active"]}
            s.pop("state", None)
            out[cid] = s
    return out


# --- what the state is, and how it changes ------------------------------------------------------------------------------------------------------------
def _broken(e: journal.Broken, where: Path) -> Refused:
    return Refused("LEDGER_BROKEN", f"{where} is not the record this kernel wrote: {e}. Nothing is served or changed from it", invalid=True,
                   at_entry=e.at, next_action="Restore kernel/ (events.jsonl with state.json) from a backup of the root. Nothing here rewrites it.")


def validated(root_kernel: Path) -> tuple[dict | None, int, str, list[bytes], dict | None]:
    """(the state, its seq, the ledger's head, the ledger's lines, the checkpoint as read) of a kernel folder, read and checked whole, writing
    nothing; the state None where nothing was ever recorded there. Raises Refused (invalid) where the ledger is broken anywhere or the checkpoint
    says anything but what the ledger says at its entry."""
    led, sp = Ledger(root_kernel / "events.jsonl", make=False), root_kernel / "state.json"
    lines = led.lines()
    try:
        state, seq, head, after = journal.fold(lines)
    except journal.Broken as e:
        raise _broken(e, led.path) from None
    try:
        data = sp.read_bytes()
    except FileNotFoundError:
        return (state if seq else None), seq, head, lines, None
    try:
        doc = json.loads(data)
    except ValueError:
        doc = None
    why = journal.check_checkpoint(doc, STATE_SCHEMA, seq, head, after, lines)
    if why:
        raise Refused("STATE_UNREADABLE", f"{sp} cannot be read as the state the ledger records: {why}. Nothing is served or changed from it, and the older "
                      "kernel's registry is not taken over in its place", invalid=True,
                      next_action="Restore kernel/state.json from a backup of the root, or remove it: then it is rebuilt from kernel/events.jsonl.")
    return state, seq, head, lines, doc


def current() -> dict | None:
    """THE state, checked whole (validated), or None where this root has never recorded anything (the takeover, or the first change, records the
    first). Called with the state lock held: a checkpoint that lags the ledger (a stop after an append), or that is gone, is written from the
    ledger here, and a piece of a line a stopped writer left at the ledger's end is put aside (events.jsonl.torn)."""
    if not kdir().is_dir():
        return None
    if (ledger().path.exists() or ledger().marker.exists()) and holds_lock():
        try:
            ledger().mend()
        except store.Unsettled as e:  # what it holds may not be what a power cut keeps, and nothing durable says what it is (review 42b, finding 9)
            raise Refused("LEDGER_UNSETTLED", f"kernel/events.jsonl cannot be read as decided: {e.strerror or e}. Nothing is served from it or changed "
                          "until its folder can be synced; what runs stays", next_action="Free the disk of its fault (its folder must be syncable), then any command settles it.") from None
        except OSError as e:  # a ledger that may not be written is read all the same: a piece at its end is no line, a line a mark voids is none
            NOTES.append(f"kernel/events.jsonl could not be mended ({e})")
    state, seq, head, _, doc = validated(kdir())
    if state is not None and holds_lock() and (doc is None or doc.get("seq") != seq):
        try:
            write_state(journal.checkpoint(state, seq, head, STATE_SCHEMA, kernel=kernel_version(), updated=time.time()))
            NOTES.append(f"kernel/state.json {'rebuilt' if doc is None else 'brought level'} from the ledger (entry {seq})")
        except OSError as e:
            NOTES.append(f"kernel/state.json could not be brought level with the ledger ({e}); the ledger is the record, and it is read")
    return state


def load() -> dict:
    """The state, checked whole (a copy to change). Where nothing was ever recorded, looking makes nothing (not even the kernel's folder)."""
    if not holds_lock() and not (state_path().exists() or ledger().path.exists()):
        return plain(journal.EMPTY)
    with locked():
        return plain(current() or journal.EMPTY)


def write_state(doc: dict) -> None:
    atomic_write_json(state_path(), doc)


def _paused(at: str) -> None:
    """A point of a change where a test stops or holds a command (it replaces this); nothing here."""


def save(reg, event: dict, undo: bool = False) -> dict:
    """One change of what this kernel keeps. The caller holds the state lock (locked()) and has put in place whatever the change names (a package):
    1. The state is read and checked whole (current); a broken record refuses the change, and nothing is changed.
    2. A change that would serve a version (what the record serves, or the trial of a transition) is admitted (admit): refused while an older
       host runs, or, without exclusion established at the configuration, unless the older kernel serves that version too. Admitted again after
       the append: one refused then is undone by the next entry (`undo`: that entry is the state before it, admitted as it was).
    3. The entry is made: what changed (journal.diff), the digest of the state after it, its place after the ledger's last line.
    4. It is appended (store.Ledger.append_entry: a whole new ledger, fsynced, put in place, its folder synced). THIS IS THE CHANGE, made when
       the append returns, and only then: one that fails, at any write or sync, is not made now or after any power cut (a durable mark voids its
       line: store.Ledger, review 42b, finding 9), and says so; one whose commit point cannot be made durable stops the process there
       (store.fail_stop: nothing told, no caller's cleanup), and the next command decides it once the folder can be synced.
    5. The checkpoint is written. A stop or a failure here changes nothing of what is made: the next command writes it from the ledger.
    The host follows this (plugin/index.js): it serves a version only once its entry is appended."""
    cur = current() or journal.EMPTY
    new = {k: x for k, x in plain(reg).items() if k not in journal.CHECKPOINT_KEYS}
    why = journal.well_formed(new)
    need(not why, "STATE_INVALID", f"{event.get('op')} of {event.get('id')} would leave a state no command makes ({why}); nothing was changed")
    before = cur.get("caps") or {}
    changed = [cid for cid in sorted({*before, *new["caps"]}) if serving_of(before.get(cid)) != serving_of(new["caps"].get(cid))]
    newly = {} if undo else {cid: v for cid in sorted(new["caps"]) if (v := serves(new["caps"][cid]) - {served_by(before.get(cid))})}
    moved = [cid for cid in changed if served_by(before.get(cid)) != served_by(new["caps"].get(cid))]
    if not undo:
        authorized(before, new["caps"], event, moved)
    what = f"{event.get('op')} of {', '.join(newly)}"
    with draining(moved):
        return _save(cur, new, event, changed, newly, what)


def _save(cur: dict, new: dict, event: dict, changed: list, newly: dict, what: str) -> dict:
    if newly:
        admit(newly, what, new)
    try:
        ledger().writable()
        lines = ledger().lines()
    except (OSError, TimeoutError) as e:
        raise Refused("LEDGER_PROBLEM", f"the ledger cannot be written ({e}), so nothing was changed",
                      next_action="Free space or make kernel/events.jsonl and its folder writable, then do it again.") from None
    entry = {"ts": round(time.time(), 3), **plain(event), "event": os.urandom(8).hex(), "kernel": kernel_version(),
             **({"serving": {cid: serving_of(new["caps"].get(cid)) for cid in changed}} if changed else {}),
             "seq": len(lines) + 1, "prev": sha256_bytes(lines[-1]) if lines else journal.ZERO,
             "changes": journal.diff(cur, new), "state": journal.digest(new)}
    _paused("append")
    try:
        ledger().append_entry(entry)  # returns once the entry is made, durably; raises where it is not, now or after any power cut
    except Exception as e:  # noqa: BLE001 - a full disk, a read-only file, a lock that cannot be had, a folder that could not be synced
        raise Refused("LEDGER_PROBLEM", f"{event.get('op')} of {event.get('id')}: its ledger entry could not be made durable ({e}), so nothing was changed",
                      next_action="Free space or make kernel/events.jsonl and its folder writable (and syncable), then do it again.") from None
    if newly:
        # looked at again once the change is durable: an older host that started between the look before it and its append is found now, before
        # anything serves what it admits, and the change is undone by the next entry (the state before it, whole)
        _paused("admitted")
        try:
            admit(newly, what, new)
        except Refused:
            save(cur, {"op": "undone", "of": entry["event"], "id": event.get("id"), "reason": "an older host or configuration was found after it was recorded"}, undo=True)
            raise
    _paused("checkpoint")
    try:
        write_state(journal.checkpoint(new, entry["seq"], sha256_bytes(canonical(entry)), STATE_SCHEMA, kernel=kernel_version(), updated=time.time()))
    except Exception as e:  # noqa: BLE001 - the change is made: the next command writes the checkpoint from the ledger
        NOTES.append(f"{event.get('op')} of {event.get('id')} is made; kernel/state.json follows with the next command ({e})")
    _paused("end")
    return entry


# --- THE ONE SERVING AUTHORITY (review 42b, findings 5 and 6) ---------------------------------------------------------------------------------------
# What the record serves of a capability (served_by: its active version, while its state is active) changes in one place, save(), and there
#   - a version becomes what is served ONLY as the end of its transition: the entry `activate` (verified) that closes the transition its owner began
#     (activation_pending), after that owner saw it come up healthy (a host: connected with exactly its tools; capctl itself, for a command line
#     that has no host: administer() runs it as hosts run it and checks the same). Every entry point is that protocol: the plugin's activate, its
#     rollback and its enable/unquarantine (activate with resume), `capctl commit` with or without a token, `capctl control enable|unquarantine`.
#     Anything else that would make a version served is refused (NOT_VERIFIED), whoever calls save. What is inherited is the exception, by name:
#     the takeover of what the older kernel served (taken_over, taken_over_again), and the undoing of an entry admit refused after its append.
#   - the change is appended only once no call of the capability runs anywhere on what it served before (draining): every host takes, for each
#     call of a capability's tool, ROOT/kernel/serving/<id>.lock shared (plugin/index.js lease) and checks, holding it, that what it loaded is
#     what the record serves now (the ledger's files unchanged since it read them); the change takes it exclusively around its append. So a call
#     runs on the version the record serves while it runs, in every host, and a host that has not followed a change yet follows it before it
#     makes the next call, or makes none.
INHERITED = ("taken_over", "taken_over_again")
DRAIN_WAIT = float(os.environ.get("OPENCODE_CAP_DRAIN_WAIT") or 60)  # seconds a change waits for the calls that run on what it replaces
_SERVING: dict[str, int] = {}


def authorized(before: dict, after: dict, event: dict, moved) -> None:
    """Refuses a change that would make a version served other than as the verified end of its transition (see above)."""
    for cid in moved:
        now = served_by(after.get(cid))
        if now is None or event.get("op") in INHERITED:
            continue  # taking a version out serves nothing new; the takeover serves what the older kernel served
        p = pending_of(before.get(cid))
        need(event.get("op") == "activate" and event.get("verified") is True and event.get("id") == cid and p is not None and p["version"] == now
             and pending_of(after.get(cid)) is None, "NOT_VERIFIED",
             f"{event.get('op')} of {event.get('id') or cid} would make {cid} {now} what is served without its activation: a version is served only "
             "once the transition its owner began (pending) was seen healthy by that owner and committed (verified); nothing was changed",
             next_action=f"capctl commit --id {cid} --version {now} (it starts it, checks it and commits it), or capability_activate in OpenCode.")


@contextmanager
def draining(cids):
    """ROOT/kernel/serving/<id>.lock of each capability whose served version changes, held exclusively for the change: it waits (DRAIN_WAIT) for
    the calls every host runs on what it served (each holds it shared for its call), and no call starts meanwhile. Re-entrant in this process."""
    import fcntl
    held = []
    try:
        for cid in sorted(set(cids)):
            path = str(kdir() / "serving" / f"{cid}.lock")
            if path in _SERVING:
                _SERVING[path] += 1
                held.append((path, None))
                continue
            (kdir() / "serving").mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            end = time.monotonic() + DRAIN_WAIT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        os.close(fd)
                        raise Refused("BUSY", f"{cid}: calls of it still run in an OpenCode after {DRAIN_WAIT:g} s on the version it serves now; it is not "
                                      "switched under them, and nothing was changed", next_action="Do it again when they are done.") from None
                    time.sleep(0.05)
            _SERVING[path] = 1
            held.append((path, fd))
        yield
    finally:
        for path, fd in reversed(held):
            if fd is None:
                _SERVING[path] -= 1
                continue
            del _SERVING[path]
            os.close(fd)


def preconditions(cid: str, c: dict, ver: str, *, resume: bool = False, force: bool = False) -> dict:
    """What every activation needs of a version, checked at each of its steps (plan, the pending entry, the verified entry; administer): tests
    passed for these exact bytes, the package and its runtime and programs as tested, the person's approval for what it asks, not quarantined
    (unless resumed), the pin. Returns its tier."""
    need(c["state"] != "quarantined" or force or resume, "QUARANTINED", f"{cid} is quarantined: {c.get('quarantine_reason')}",
         next_action="Fix and build a new version, then capability_control unquarantine.")
    need(ver in c["versions"], "VERSION_UNKNOWN", f"no version {ver} of {cid}")
    v = c["versions"][ver]
    # what can never start is said first, whatever its status: it is the reason, and testing again would not change it (a version whose
    # activation the rights gate refused was then told "it must pass its tests first", though its tests had passed)
    shared_writes(cid, v, held_apart(cid, v))
    if v["status"] == "failed_activation":
        why = next((x.get("summary") for x in reversed(c.get("failures") or []) if x.get("version") == ver and x.get("summary")), "")
        need(False, "NOT_TESTED", f"{ver} did not come up when it was switched on{f' ({why[:300]})' if why else ''}; build and test again",
             next_action="Fix it, build and test again (capability_build_test).")
    need(v["status"] in ("tested", "retired", "active"), "NOT_TESTED", f"{ver} status is {v['status']}; it must pass its tests first")
    need(v.get("source_sha256") and (v.get("test") or {}).get("source_sha256") == v["source_sha256"], "TEST_STALE", "the tests ran on other bytes")
    bad = package_changed(v)
    need(not bad, "PACKAGE_CHANGED", f"package files changed after build: {', '.join(bad[:5])}")
    stale = runtime_stale(v)
    need(not stale, "RUNTIME_CHANGED", stale or "", next_action="build and test again")
    # What was tested and approved is the version together with what it stands on. A version whose vendor's program moved on answers for
    # nothing any more, and that holds for one to go back to as well (until 0.2.1 an adapter got a warning here).
    gone = cannot_run(v)
    need(not gone, "PROGRAM_CHANGED", f"{ver} cannot run as it was tested: {gone}",
         next_action="capability_build_test makes a version with what is there now, and tests it.")
    t = requirements(cid, v)
    if t["tier"] != "auto":
        need(approved(c, ver, t["asks"]), "APPROVAL_REQUIRED", f"{ver} needs approval for: {', '.join(t['escalations'])}",
             next_action="capability_escalate asks the user; nothing is activated without it.")
    if c.get("pinned") and c["pinned"] != ver and not force:
        raise Refused("PINNED", f"{cid} is pinned to {c['pinned']}")
    return t


def begin(reg: dict, cid: str, ver: str, owner: dict, *, evidence=None, expect=None, expect_state=None, resume=False, force=False) -> dict:
    """The first step of every activation (the caller holds the state lock): the transition, owned by `owner` (a plugin instance, or capctl itself:
    {pid, token}, alive by the instance lock it holds), appended as PENDING after the version's preconditions. It changes nothing that is served."""
    c = cap(reg, cid)
    need(ver in c["versions"], "VERSION_UNKNOWN", f"no version {ver}")
    p = pending_of(c)
    if p:
        mine = (p.get("owner") or {}).get("token") == owner.get("token")
        need(mine or not owner_alive(p.get("owner")), "BUSY", f"{cid} is being switched to {p['version']} by another OpenCode (pid {(p.get('owner') or {}).get('pid')})",
             next_action="Wait until it is done (capability_inspect shows it), then do it again.")
        end_pending(c, "withdrawn" if mine else "interrupted")
    prev = c.get("active")
    if expect is not None:
        need((prev or "-") in (expect, ver), "CHANGED_MEANWHILE",
             f"{cid} was changed while {ver} was being switched on: {prev or 'nothing'} is active now, {expect} was when it was planned")
    if expect_state:
        need(c["state"] == expect_state, "CHANGED_MEANWHILE", f"{cid} was changed while {ver} was being switched on: it is {c['state']} now and was {expect_state}")
    preconditions(cid, c, ver, resume=resume, force=force)
    need(owner_alive(owner), "NO_OWNER", f"the activation of {cid} {ver} has no owner that holds its instance lock (<account>/kernel/hosts/<pid>.<token>.lock): "
         "a token names a loaded plugin, or capctl itself; nothing was changed",
         next_action="capability_activate in OpenCode, or capctl commit without --token (capctl runs the activation itself).")
    c["pending"] = {"version": ver, "previous": prev, "previous_state": c["state"], "restart": prev == ver, "at": time.time(), "owner": owner,
                    **({"resume": True} if resume else {}), **({"force": True} if force else {})}
    save(reg, {"op": "activation_pending", "id": cid, "version": ver, "previous": prev, "evidence": evidence or {}})
    return c["pending"]


def finish(reg: dict, cid: str, ver: str, token: str, health: dict | None = None) -> dict:
    """The last step (the caller holds the state lock): the owner of the transition saw its version come up healthy; it is still its owner, the
    version still meets its preconditions, and the admission holds (save): it becomes what the record serves."""
    c = cap(reg, cid)
    p = pending_of(c)
    need(p and p["version"] == ver and (p.get("owner") or {}).get("token") == token, "CHANGED_MEANWHILE",
         f"no activation of {cid} {ver} by this OpenCode is under way (it was ended meanwhile): {c.get('active') or 'nothing'} is what it serves")
    need(owner_alive(p.get("owner")), "NO_OWNER", f"the owner of the activation of {cid} {ver} no longer holds its instance lock: it is nobody's, and ended as such")
    preconditions(cid, c, ver, resume=bool(p.get("resume")), force=bool(p.get("force")))
    end_pending(c, "verified")
    save(reg, {"op": "activate", "id": cid, "version": ver, "active": ver, "previous": p["previous"], "verified": True, **({"health": health} if health else {})})
    return p


@contextmanager
def own_instance():
    """capctl as the owner of a transition it runs itself (administer): <account>/kernel/hosts/<pid>.<token>.lock held while it runs, as a loaded
    plugin holds its own (hosts.instance_alive). A stop anywhere lets go of it, and the transition is ended by the next command as nobody's."""
    import fcntl
    token = os.urandom(8).hex()
    path = hosts.instance_path(account_root(), os.getpid(), token)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, f"{os.getpid()} {hosts.start_of(os.getpid())}\n".encode())
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield {**(process(os.getpid()) or {"pid": os.getpid()}), "token": token}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
        os.close(fd)


def health(cid: str, c: dict, ver: str) -> dict:
    """A version run as every host runs it (its server config, a unit of its own) and seen to come up: it answers, with exactly the tools its
    manifest names (what a host's verify checks), and its health case passes where it has one. Nothing of any host's reaches it."""
    v = c["versions"][ver]
    m = v["manifest"]
    unit = run_unit("capactivate", cid)
    t0 = time.time()
    # started through THE rights gate, as a host's start of it is ("serve"): a version not approved for what it asks does not come up
    probe = Probe(launch_argv(m, Path(v["dir"]), unit=unit, grant=rights(cid, m, "serve", c=c, ver=ver, v=v), v=v), timeout=int((m.get("tests") or {}).get("timeout_s", 120)))
    out = {"unit": unit}
    try:
        probe.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "capctl-activate", "version": "1"}})
        names, want = sorted(t["name"] for t in probe.tools()), sorted(t["name"] for t in m["tools"])
        out.update(tools=names, ok=names == want)
        if names != want:
            out["reason"] = f"its tools are not the ones it was tested with (missing {sorted(set(want) - set(names))}, extra {sorted(set(names) - set(want))})"
        elif m.get("health"):
            h = m["health"]
            res = probe.rpc("tools/call", {"name": h["tool"], "arguments": h.get("arguments", {}),
                                           "_meta": {"ai.opencode/sessionID": "capctl-activate", "ai.opencode/idempotencyKey": f"health-{os.urandom(6).hex()}"}},
                            timeout=h.get("timeout_s", 120))
            errs = check_expect(res, h.get("expect", {"isError": False}))
            out.update(ok=not errs, **({"reason": f"its health case failed: {'; '.join(errs)[:400]}"} if errs else {}))
    except Refused as e:
        out.update(ok=False, reason=f"{e.code}: {e.message}"[:600])
    finally:
        tail = probe.close()
        boundary.stop_units(unit, home=HOMEDIR)
    if not out["ok"] and tail:
        out["stderr_tail"] = tail[-800:]
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def administer(cid: str, ver: str, *, resume=False, force=False, expect=None, expect_state=None, evidence=None) -> dict:
    """An activation with no host (a maintainer's `capctl commit`, `capctl control enable|unquarantine`): THE SAME PROTOCOL, owned by capctl. Pending
    (its preconditions, the admission), then the version run as hosts run it and checked (health), then verified or reverted. The version that
    was served stays served until the verified entry, and stays served when it does not come up."""
    with own_instance() as me:
        with locked():
            reg = load()
            p = begin(reg, cid, ver, me, evidence=evidence, expect=expect, expect_state=expect_state, resume=resume, force=force)
        prev = p["previous"]
        try:
            with locked():
                c_now = load()["caps"][cid]
            refused = None
            try:
                h = health(cid, c_now, ver)
            except Refused as e:  # refused before it started (the rights gate): it did not come up, and the refusal keeps its own name
                refused, h = e, {"ok": False, "reason": f"{e.code}: {e.message}"[:600]}
            with locked():
                reg = load()
                if h["ok"]:
                    finish(reg, cid, ver, me["token"], {k: h[k] for k in ("tools", "ms") if k in h})
                    return {"ok": True, "id": cid, "active": ver, "previous": prev, "health": h, **readback(reg, reg["caps"][cid])}
                c = cap(reg, cid)
                if (pending_of(c) or {}).get("owner", {}).get("token") == me["token"]:
                    end_pending(c, "failed", h.get("reason") or "")
                    save(reg, {"op": "activation_reverted", "id": cid, "version": ver, "active": c.get("active"), "reason": (h.get("reason") or "")[:500], "failed": True})
                if refused is not None:  # what the person is told is why (PRIVILEGED_SHARED_WRITES, APPROVAL_REQUIRED …), not "not healthy"
                    raise Refused(refused.code, f"{refused.message}; {c.get('active') or 'nothing'} is what it serves", **refused.extra)
                raise Refused("NOT_HEALTHY", f"{cid} {ver} did not come up healthy: {h.get('reason')}; {c.get('active') or 'nothing'} is what it serves",
                              health=h, next_action="Fix it, build and test again (capability_build_test).")
        except BaseException:
            with locked():  # a refusal at the verified entry, a stop of the health check: the transition is ended, and nothing else changes
                reg = load()
                c = reg["caps"].get(cid) or {}
                if (pending_of(c) or {}).get("owner", {}).get("token") == me["token"]:
                    end_pending(c, "withdrawn")
                    save(reg, {"op": "activation_reverted", "id": cid, "version": ver, "active": c.get("active"), "reason": "its activation did not complete"})
            raise


def readback(reg, c) -> dict:
    """What the record says of a capability (checked whole by every command before it answers: what it says is what the ledger says): what it
    serves (active, state: always a version that came up, or one a maintainer recorded) and the transition under way (pending), if one is."""
    p = pending_of(c)
    return {"active": c.get("active"), "state": c["state"], "seq": len(ledger().lines()), "open": bool(p), "ledger_active": c.get("active"), "consistent": True,
            **({"pending": p["version"], "pending_token": (p.get("owner") or {}).get("token"), "pending_alive": owner_alive(p.get("owner"))} if p else {})}


# --- ONE ACTIVATION PROTOCOL (2026-12-15, review 41b, findings 5 and 11) ----------------------------------------------------------------------------
# A host switches a version on in three steps, each a ledger entry:
#   activation_pending   {version, previous, owner: the plugin instance (pid, start, token), restart: the version is the active one}: DURABLE BEFORE
#                        ANYTHING SERVES IT. It changes nothing of what the record serves: `active` and `state` stay the version that came up last.
#                        Only its owner serves the new version, as a trial, to see it come up.
#   activate             (verified) the owner saw it come up healthy, under an admission checked again (admit): now it is what the record serves.
#   activation_reverted  it did not come up (--failed: a new version is marked failed_activation; a restart of the active version that failed is a
#                        failure noted against it, and it stays what it was: finding 11), or its owner withdrew it.
#   activation_interrupted   its owner is gone (the instance lock it held is free: hosts.instance_alive): ended by the next command that finds it
#                        (recover at every host's start and look; commit of the same capability), as the previous version, which came up before.
# So every host, at every moment, can serve what the record says (active), and the owner alone serves the trial; a stop anywhere leaves the
# record serving a version that came up, and its owner's trial ends with it.
def pending_of(c: dict | None) -> dict | None:
    p = (c or {}).get("pending")
    return p if isinstance(p, dict) and isinstance(p.get("version"), str) else None


def owner_alive(owner) -> bool:
    return hosts.instance_alive(account_root(), owner)


def end_pending(c: dict, how: str, reason: str = "") -> dict:
    """Ends the capability's transition: "verified" makes its version what is served (and ends what kept it out: quarantine, a note of a kernel
    up to 0.1.7); "failed", "withdrawn" and "interrupted" leave the record serving what it served. Returns the transition."""
    p = c.pop("pending")
    ver = p["version"]
    if how == "verified":
        prev = c.get("active")
        if prev and prev in c["versions"] and prev != ver:
            c["versions"][prev]["status"] = "retired"
        c["versions"][ver]["status"] = "active"
        c["versions"][ver]["activated"] = time.time()
        c["active"] = ver
        for k in ("quarantine_reason", "needs_approval", "resumed"):
            c.pop(k, None)
        c["state"] = "active"
        c["consecutive_failures"] = 0
    elif how == "failed":
        restart = ver == c.get("active")  # the version that is served did not come up again: it stays served, and is not a failed new version
        if not restart:
            c["versions"][ver]["status"] = "failed_activation"
        c["failures"] = (c.get("failures", []) + [{"version": ver, "stage": "restart" if restart else "activation", "at": time.time(),
                                                   "summary": (reason or "")[:1000], **({"counted": False} if restart else {})}])[-200:]
    return p


def end_dead_pending(reg: dict, cids=None) -> list[str]:
    """Every transition whose owner is gone, ended as the record served before it (one entry each). The caller holds the state lock."""
    done = []
    for cid in sorted(cids if cids is not None else reg["caps"]):
        c = reg["caps"].get(cid)
        p = pending_of(c)
        if p and not owner_alive(p.get("owner")):
            end_pending(c, "interrupted")
            save(reg, {"op": "activation_interrupted", "id": cid, "version": p["version"], "active": c.get("active"),
                       "reason": f"the OpenCode that began it (pid {(p.get('owner') or {}).get('pid')}) is gone"})
            done.append(f"{cid}: the activation of {p['version']} its OpenCode did not finish is ended; {c.get('active') or 'nothing'} is what it serves")
    return done


# --- older hosts and admission (review 40b, finding 8; review 41b, finding 6; hosts.py says it whole) ---------------------------------------------------
# EVERY REGISTRY AN OLDER KERNEL CAN USE IS FENCED BEFORE THIS KERNEL SERVES FROM IT (review 43b, finding 2; review 42b, finding 7). An older kernel
# serves whatever root it is given (its `root` option, OPENCODE_CAP_ROOT): the account's, and as well any project registry of it
# (<account>/projects/<key>), whether or not an older registry is there yet (one that is not there it begins). So the fence is not the account's
# alone; it stands at every registry root of the account (registry_roots), and is laid by the kernel's own flow:
#   - a root with no older registry (none ever, or none yet: a new project) is fenced at its first change that serves a version (admit): it costs
#     nothing of anybody's, and no older kernel can begin a registry there afterwards;
#   - a root with an older registry is fenced by the account's admission (`admission --establish` lays it at the account and at every project
#     root there is), or, for a project root that gets one later, at its first change that serves a version once the account's admission holds;
#     without that admission it serves only what the older kernel serves (ADMISSION_NOT_ESTABLISHED), as before;
#   - `admission --release` lifts every fence of the account, the projects' included, and puts every older registry back as it was.
# A project's exclusion is the account's admission (its record, its fence, its configuration) and the project's own fence standing.
def registry_roots(acct: Path | None = None) -> list[Path]:
    """The account's root and every project registry root under it (<account>/projects/<key>): every root an older kernel can be given."""
    acct = account_root() if acct is None else Path(acct)
    try:
        projects = sorted(p for p in (acct / "projects").iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        projects = []
    return [acct, *projects]


def is_project() -> bool:
    return account_root() != ROOT


def older_hosts(roots=None) -> dict[str, dict]:
    """The older hosts of the account's root and of this root (a project's), and of `roots` besides."""
    also = [str(ROOT), *(str(r) for r in roots or [])]
    return hosts.older_hosts(account_root(), also=also)


def serves(c: dict | None) -> set[str]:
    """The versions a capability's record has served: what it serves, and the trial of a transition under way (its owner serves that)."""
    p = pending_of(c)
    return {x for x in (served_by(c), p and p["version"]) if x}


def governed(doc: dict | None) -> list[str]:
    """The configuration files the admission governs: those it was established with, and the account's own (a new one may appear there)."""
    rec = (doc or {}).get("admission") or {}
    return list(dict.fromkeys([*(rec.get("configs") or []), *hosts.global_configs({"HOME": HOMEDIR})]))


def account_state() -> dict:
    """The account's state as its ledger records it (folded, read only, no lock: the ledger is replaced whole by each append), from a project's
    command; this root's own state where it is the account's. Raises Refused where that ledger is broken."""
    if not is_project():
        return load()
    led = Ledger(account_root() / KERNEL_DIR / "events.jsonl", make=False)
    try:
        state, seq, _, _ = journal.fold(led.lines())
    except journal.Broken as e:
        raise _broken(e, led.path) from None
    except store.Unsettled as e:
        raise Refused("LEDGER_UNSETTLED", f"the account's ledger cannot be read as decided: {e.strerror or e}") from None
    return plain(state if seq else journal.EMPTY)


def account_problem(doc: dict | None) -> str | None:
    """Why the account's admission does not hold now, or None (doc: the account's state). The same three things `admission --establish` checked
    (review 42b, findings 7 and 8):
    - the fence it laid stands at the account's root (fence_state: the token its record names), so no older kernel can serve or begin a registry there;
    - no governed configuration file starts an older kernel for a registry root of the account (or cannot be read);
    - one of them still loads this kernel's protocol for the account, POSITIVELY (hosts.loads: a plugin directory Core loads, whose server entry is a
      host of this protocol, running a capctl of it on this root): an entry removed, replaced, or naming a file that is not there no longer does."""
    acct = account_root()
    rec = (doc or {}).get("admission")
    if not rec:
        return "exclusion of older hosts was never established here (the go-live runs `capctl admission --establish`)"
    hosts.look(acct / "registry.json"), hosts.look(acct / "registry.json" / FENCE_NOTE)  # (admission_answer: what this was decided from)
    f = fence_state(acct)
    if not rec.get("fence") or f["token"] != rec["fence"]:
        return (f"the fence of the older kernel's registry is not in place ({acct / 'registry.json'} is "
                f"{'another fence' if f['fenced'] else 'no fence'}): an older host may serve from it")
    files = governed(doc)
    roots = list(dict.fromkeys(x for r in registry_roots(acct) for x in (str(r), os.path.realpath(r))))
    bad = hosts.older_kernels(files, {"HOME": HOMEDIR}, roots)
    if bad:
        return f"{bad[0]['file']} would start {bad[0]['plugin'] or 'something that cannot be told'} ({bad[0]['problem']}): exclusion established at it no longer holds"
    try:
        good, why = hosts.loads(files, {"HOME": HOMEDIR}, account_roots())
    except ValueError as e:
        return str(e)
    if not good:
        return (f"no governed configuration loads this kernel for {acct} any more ({'; '.join(why[:3]) or 'no entry names a capability kernel'}): "
                "the OpenCode it starts would not be a host of it")
    return None


def admission_problem(doc: dict | None) -> str | None:
    """Why exclusion is not established in this root now, or None. Checked at every change that serves a version (admit, before and after its
    append) and by every `desired`. The account's: account_problem. A project's: the account's admission holds (its own record, read here), and
    the fence stands at this project's registry too."""
    if not is_project():
        return account_problem(doc)
    try:
        hosts.look(account_root() / KERNEL_DIR / "events.jsonl")
        why = account_problem(account_state())
    except Refused as e:
        why = e.message
    if why:
        return f"at the account ({account_root()}): {why}"
    hosts.look(ROOT / "registry.json"), hosts.look(ROOT / "registry.json" / FENCE_NOTE)
    if not fence_state()["fenced"]:
        return f"the fence of this project's older registry is not in place ({ROOT / 'registry.json'}): an older host given this project's root may serve from it"
    return None


def admission_answer(doc: dict | None) -> tuple[str | None, dict[str, str]]:
    """(admission_problem(doc), its watch): {file: identity (hosts.identity), "-" where it is not there} of EVERYTHING that answer was decided
    from, each taken BEFORE it was read (hosts.recorded: every look of hosts.py goes through hosts._look): the governed configuration files, the
    plugin folder each entry names NOW and its listing, the entry it resolves NOW (a server.js added after the establishment included), the index
    and every sealed host file, the kernel's capkit files and seal, the capctl it runs, the fences and, for a project, the account's ledger.
    Never what an earlier answer or the establishment resolved (review 44b, finding 6: the watch of 0.2.14 followed the recorded entries, so a
    server.js added later, or a kernel folder B switched to from A, was answered once and then no longer watched). A host that finds any of it
    otherwise asks again before its next call (plugin "the call gate"); a change made after its look is never answered by it."""
    with hosts.recorded() as seen:
        why = admission_problem(doc)
    return why, dict(seen)


def exclude(what: str, token: str) -> None:
    """The fence laid at this root now (lay_fence), as the establishment lays it: no older host of it may run before (it read the registry it
    serves already), nor after (one that started meanwhile): then the fence laid here is lifted again and the change refused. Under the state lock."""
    fence_older_hosts(what)
    lay_fence(token)
    try:
        fence_older_hosts(what)
    except Refused:
        lift_fence()
        raise


def fence_token() -> str:
    """The token a fence laid now carries: the account's admission's where one is recorded (one exclusion, one name), else a new one."""
    try:
        acct = account_state() if is_project() else load()
    except Refused:
        acct = {}
    return ((acct.get("admission") or {}).get("fence")) or os.urandom(8).hex()


def admit(newly: dict[str, set], what: str, doc: dict) -> None:
    """A change that would serve a version (a trial, or what the record serves). Exclusion of older kernels at THIS root first (above):
    - fenced, and no older registry put aside here: nothing an older kernel serves or can begin here, admitted;
    - no older registry here, not fenced: the fence is laid now, then admitted;
    - an older registry here: refused while an older host runs (OLDER_HOST_RUNNING); a project's not fenced yet is fenced now where the account's
      admission holds; and where exclusion is not established (admission_problem), only the version the older kernel serves too
      (ADMISSION_NOT_ESTABLISHED).
    Checked before the change is appended and again after it (save)."""
    f, kept = fence_state(), legacy_paths()["registry"].exists()
    if f["fenced"] and not kept:
        return  # no older kernel serves anything of this root, nor can begin to
    if not f["fenced"] and not kept:
        # no older registry: an older host of this root (if one runs) serves nothing, and once the fence stands it cannot begin to; laid at
        # once (one that began its registry this moment keeps it: lay_fence refuses, and this root is one with an older registry)
        try:
            lay_fence(fence_token())
            return
        except Refused:
            f, kept = fence_state(), legacy_paths()["registry"].exists()
            if not kept:
                raise
    fence_older_hosts(what)
    if not f["fenced"] and is_project():
        try:
            acct_ok = account_problem(account_state()) is None
        except Refused:
            acct_ok = False
        if acct_ok:
            exclude(what, fence_token())  # the account's admission holds: this project's older registry is fenced as the establishment fences it
    why = admission_problem(doc)
    if why:
        # what the older kernel does not serve is not served here either, a capability it never had included (review 42b, finding 7)
        theirs = legacy_serves()
        other = sorted(f"{cid} {v}" for cid, vs in newly.items() for v in vs if theirs.get(cid) != v)
        need(not other, "ADMISSION_NOT_ESTABLISHED", f"{what}: {', '.join(other)} would be served while the older kernel may serve {', '.join(sorted({c.split()[0] for c in other}))} "
             f"otherwise (or not at all), and {why}", next_action="Once every OpenCode of this account loads this kernel (configuration switched, OpenCode restarted), run "
             "`capctl admission --establish` (the go-live does); then do it again.")


def fence_older_hosts(what: str, roots=None) -> None:
    """Refused while an OpenCode with the older kernel may serve from this root (or the account's, or `roots`): it would go on serving the older
    kernel's registry next to it."""
    found = older_hosts(roots)
    if found:
        pid, h = sorted(found.items())[0]
        raise Refused("OLDER_HOST_RUNNING", f"OpenCode process {pid} serves capabilities of this root with the older kernel ({h['how']}); {what} is not done while it "
                      "runs, or the two would serve different versions side by side", hosts=sorted(found),
                      next_action=f"Quit or restart that OpenCode (pid {', '.join(sorted(found))}): it then starts with this kernel. Then do it again.")


def legacy_serves() -> dict[str, str | None]:
    """{capability: version} that the older kernel serves from its registry, decided as its own `desired` decides it (0.1.8: an entry of
    "capabilities" that is active, with its active version among its versions)."""
    try:
        raw = json.loads(legacy_paths()["registry"].read_bytes())
    except (OSError, ValueError):
        return {}
    theirs = (raw.get("capabilities") if isinstance(raw, dict) else None) or {}
    return {cid: c.get("active") for cid, c in theirs.items() if isinstance(c, dict) and c.get("state") == "active" and c.get("active") in (c.get("versions") or {})}


# --- taking over from the kernel before this one ------------------------------------------------------------------------------------------------------
def take_over(again: bool = False, ids: list[str] | None = None) -> dict | None:
    """Once: where this kernel has recorded nothing yet, it takes over the capabilities of the registry under ROOT. All of it under the older
    kernel's own lock (registry.lock, flocked shared through a read-only descriptor: it waits, and no change of the older kernel's lands, until
    the takeover is committed or refused), and refused while an older host runs:
    - what each capability serves is what the older kernel's own serving code serves: for 0.1.8 its registry (its `desired` reads nothing else; a
      registry it wrote and a ledger line it did not, a stop between its two writes, is served as the registry says); a registry of a 0.2.x
      kernel whose ledger says otherwise of a capability is refused by name (LEGACY_AMBIGUOUS) rather than decided here;
    - every version it names is copied into kernel/packages/<id>/<ver> as this kernel's own copy, checked file by file against the hashes its
      record names, with nothing more in it; one missing, changed or with files of its own is refused by name (TAKEOVER_INCOMPLETE): nothing is
      taken over then;
    - then one entry records it all (save). A stop before that leaves nothing recorded (packages no entry names, replaced by the next try).

    Rollback and forward again. Going back to 0.1.8 serves exactly what it wrote last (this kernel never wrote its files). Coming forward again,
    this kernel's record exists, so there is no second takeover: THE RECORD WINS. What 0.1.8 changed meanwhile, added or deleted, is told by
    `desired`, `state` and `inspect` (legacy_drift) and taken in only when the person asks: `capctl takeover --again` takes the capabilities this
    kernel does not have; `capctl takeover --again --id X` takes X as 0.1.8 has it (its versions added, what it serves taken), this kernel's versions
    of X kept. A deletion there deletes nothing here."""
    if not again:
        if not legacy_paths()["registry"].exists():
            return None  # nothing to take over: the first change records the state, and looking records nothing
        if state_path().exists() or (ledger().path.exists() and ledger().lines()):
            return None  # recorded already (checked whole by every command, under its lock)
    with locked():
        doc = current()
        if doc is not None and not again:
            return None
        need(doc is not None or not again, "NOT_TAKEN_OVER", "nothing was taken over yet: any command takes over first")
        fence_older_hosts("taking over its registry" if not again else "taking in what the older kernel changed")
        with legacy_held():
            raw, records, digest_ = read_legacy()
            if raw is None and not again:
                return None  # gone since it was looked for: nothing to take over
            caps, notes = legacy_caps(raw, records)
            if again:
                have = doc["caps"]
                wanted = set(ids or []) or {cid for cid in caps if cid not in have}
                missing = sorted(set(ids or []) - set(caps))
                need(not missing, "CAPABILITY_UNKNOWN", f"the older kernel's registry has no {', '.join(missing)}")
                caps = {cid: c for cid, c in caps.items() if cid in wanted}
            mine = (doc or {}).get("caps") or {}
            copied = copy_packages(caps, {cid: set((mine.get(cid) or {}).get("versions") or {}) for cid in caps})
            now = legacy_snapshot(raw)
            if again:
                reg = load()
                reg.setdefault("taken_over", {}).setdefault("legacy", {}).update({cid: now[cid] for cid in caps if cid in now})
                for cid, c in caps.items():
                    m = reg["caps"].get(cid)
                    if m:  # asked for by name: its versions added, what it serves as 0.1.8 has it; this kernel's own versions kept as they are
                        c["versions"] = {**c["versions"], **m["versions"]}
                        for k in ("failures", "fixes", "lessons", "approvals", "sources_allowed"):
                            c[k] = (m.get(k) or []) + [x for x in c.get(k) or [] if x not in (m.get(k) or [])]
                        for k in ("draft", "description"):
                            if m.get(k) and not c.get(k):
                                c[k] = m[k]
                        mark_active(c)
                    reg["caps"][cid] = c
                if caps:
                    try:
                        save(reg, {"op": "taken_over_again", "ids": sorted(caps), "packages": copied, "notes": notes})
                    except BaseException:
                        unplace(copied)
                        raise
                return {"taken": sorted(caps), "packages": copied, **({"notes": notes} if notes else {})}
            reg = {"caps": caps, "taken_over": {"at": time.time(), "from": (raw or {}).get("schema"), "kernel": kernel_version(),
                                                "registry_sha256": digest_, "ledger_records": len(records), "legacy": now}}
            _paused("takeover")
            try:
                save(reg, {"op": "taken_over", "from": (raw or {}).get("schema"), "notes": notes, "packages": copied})
            except BaseException:
                unplace(copied)
                raise
            return {"taken": sorted(caps), "packages": copied, **({"notes": notes} if notes else {})}


@contextmanager
def legacy_held():
    """The older kernel's lock (registry.lock), held shared for as long as the block runs, through a read-only descriptor of its file: its file
    is opened, never written or made. Where there is none, nobody of it ever wrote under one. Waits TAKEOVER_WAIT for a change of its, then refuses."""
    import fcntl
    p = legacy_paths()["lock"]
    end = time.monotonic() + TAKEOVER_WAIT
    try:
        fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        fd = None
    try:
        while fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                need(time.monotonic() < end, "LEGACY_REGISTRY_BUSY", f"the older kernel holds {p} for more than {TAKEOVER_WAIT:g} s: nothing was taken over",
                     next_action="Let the older kernel's change finish (or end the process that holds it), then run any capctl command again.")
                time.sleep(0.05)
        yield
    finally:
        if fd is not None:
            os.close(fd)


def read_legacy() -> tuple[dict | None, list[dict], str | None]:
    """(the older kernel's registry, its ledger's records, the sha256 of the registry's bytes as read), read whole. Called under legacy_held. A
    registry that does not parse is read again until TAKEOVER_WAIT is over, then refused: nothing is taken over from a piece of one."""
    paths = legacy_paths()
    end = time.monotonic() + TAKEOVER_WAIT
    while True:
        try:
            data = paths["registry"].read_bytes()
        except FileNotFoundError:
            return None, [], None
        try:
            raw = json.loads(data)
        except ValueError:
            raw = None
        if isinstance(raw, dict):
            break
        need(time.monotonic() < end, "LEGACY_REGISTRY_UNREADABLE",
             f"{paths['registry']} does not parse after {TAKEOVER_WAIT:g} s (an older kernel writing it, or a broken file): nothing was taken over",
             next_action="Let the older kernel finish its change; if the file stays broken, restore it, then run any capctl command again.")
        time.sleep(0.1)
    try:
        lines = [ln for ln in paths["ledger"].read_bytes().split(b"\n")[:-1] if ln.strip()]
    except FileNotFoundError:
        lines = []
    records = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict):
            records.append(r)
    _paused("legacy_read")
    return raw, records, sha256_bytes(data)


def legacy_caps(raw: dict | None, records: list[dict]) -> tuple[dict, list[str]]:
    """The older kernel's capabilities as this kernel keeps them, serving what that kernel serves; and what is worth saying about them."""
    if not raw:
        return {}, []
    if ours_v2(raw):
        reg, _ = reconcile(raw, records)
        says, pending = committed(records), recorded_later(reg["caps"], records)
        odd = sorted(cid for cid, c in reg["caps"].items() if cid not in pending and says.get(cid) and not agrees(c, says[cid]))
        need(not odd, "LEGACY_AMBIGUOUS", f"the registry a 0.2.x kernel wrote says other than its ledger of {', '.join(odd)}: which of them that kernel served "
             "cannot be told from them, so nothing was taken over", ids=odd,
             next_action="Start that kernel once to settle it, or restore its registry and ledger together from a backup; then run any capctl command again.")
        caps = reg["caps"]
    else:
        caps = v1_caps(raw)
    notes = []
    says = committed(records)
    for cid, c in sorted(caps.items()):
        if c.get("active") is not None and c["active"] not in c["versions"]:
            notes.append(f"{cid}: its registry names {c['active']} active, which it does not have; nothing of it is served (0.1.8 serves nothing of it either)")
            c["active"] = None
        if c.get("pinned") is not None and c["pinned"] not in c["versions"]:
            c["pinned"] = None
        if says.get(cid) and not agrees(c, says[cid]) and not ours_v2(raw):
            notes.append(f"{cid}: the registry serves {c.get('active') or 'nothing'} ({c.get('state')}), the older kernel's ledger last recorded "
                         f"{says[cid].get('active') or 'nothing'}; taken as the registry is, which is what 0.1.8 serves")
        for k in ("failures", "fixes", "lessons", "approvals"):
            c.setdefault(k, [])
        c["id"] = cid
        c["state"] = c.get("state") if isinstance(c.get("state"), str) else "built"
    return caps, notes


def v1_caps(raw: dict) -> dict:
    """A registry 0.1.8 reads ("capabilities"), with the versions kernels 0.2.3 to 0.2.x kept beside it for themselves (capabilities_closed,
    held_for_newer_kernel) added. What is served is what 0.1.8 serves: the "capabilities" entry's; one only beside it is served by nothing."""
    raw = plain(raw)
    caps = {cid: c for cid, c in (raw.get("capabilities") or {}).items() if isinstance(c, dict)}
    for extra in (raw.get("capabilities_closed") or {}, raw.get("held_for_newer_kernel") or {}):
        for cid, x in extra.items():
            if not isinstance(x, dict):
                continue
            c = caps.get(cid)
            if c is None:
                c = caps[cid] = {**{k: v for k, v in x.items() if k not in ("shown", "versions")}, "id": cid, "active": None, "pinned": None, "state": "built", "versions": {}}
            c["versions"] = {**(x.get("versions") or {}), **(c.get("versions") or {})}
            for k in ("failures", "fixes", "lessons", "approvals"):
                c[k] = (c.get(k) or []) + [y for y in x.get(k) or [] if y not in (c.get(k) or [])]
    for c in caps.values():
        c.setdefault("versions", {})
        mark_active(c)
    return caps


def ours_v2(raw: dict) -> bool:
    return raw.get("schema") == V2 and isinstance(raw.get("caps"), dict)


def copy_packages(caps: dict, kept: dict[str, set]) -> dict:
    """Every version the capabilities name, as kernel/packages/<id>/<ver>: this kernel's own copy of its folder (files by their bytes and mode,
    links as links), checked against the hashes its record names before it is put in place, with nothing in it the record does not name. One that
    is not there, or not what its record says, refuses the takeover by name: nothing is taken over from it. Its record then names the copy and
    its digest (tree_sha256), which every start checks. A version this kernel has already (`kept`) is left as it is."""
    out = {"copied": 0, "reused": 0, "placed": []}
    try:
        _copy_packages(caps, kept, out)
    except BaseException:
        unplace(out)  # refused: none of what this takeover placed stays, so no package lies there that no entry names
        raise
    return out


def _copy_packages(caps: dict, kept: dict[str, set], out: dict) -> None:
    for cid, c in sorted(caps.items()):
        for ver, v in sorted((c.get("versions") or {}).items()):
            if ver in kept.get(cid, ()):
                continue
            src, dst = Path(v.get("dir") or "/nonexistent"), packages_dir() / cid / ver
            need(src.is_dir() and not src.is_symlink(), "TAKEOVER_INCOMPLETE", f"{cid} {ver}: its package {src} is not there, so nothing was taken over", ids=[cid],
                 next_action=f"Restore {src} (or take {cid} {ver} out of the older kernel's registry with that kernel), then run any capctl command again.")
            dst.parent.mkdir(parents=True, exist_ok=True)
            for left in dst.parent.glob(f".{ver}.takeover-*"):  # what a stopped takeover left (takeovers run under the state lock, held here)
                force_rmtree(left)
            stage = dst.with_name(f".{ver}.takeover-{os.getpid()}-{os.urandom(3).hex()}")
            try:
                copy_tree(src, stage)
                bad = not_as_recorded(v, stage)
                need(not bad, "TAKEOVER_INCOMPLETE", f"{cid} {ver}: its package {src} is not what its record says ({', '.join(bad[:5])}), so nothing was taken over",
                     ids=[cid], files=bad[:20], next_action=f"Restore {src} as it was built (or rebuild {cid} with the older kernel), then run any capctl command again.")
                tree = tree_digest(stage)
                if dst.exists() or dst.is_symlink():  # a takeover stopped before its entry: no entry names it
                    if not dst.is_symlink() and tree_digest(dst) == tree:
                        force_rmtree(stage)
                        out["reused"] += 1
                    else:
                        force_rmtree(dst)
                if not dst.exists():
                    fsync_tree(stage)  # its files and folders durable before it is named (review 41b, finding 10)
                    os.replace(stage, dst)
                    fsync_up(dst, kdir())
                    out["copied"] += 1
                    out["placed"].append(str(dst))
            except BaseException:
                if os.path.lexists(stage):
                    force_rmtree(stage)
                raise
            v.update({"dir": str(dst), "taken_from": str(src), "tree_sha256": tree})


def unplace(copied: dict) -> None:
    """What a takeover put in place, taken away again where its entry was not appended: nothing names it."""
    for p in copied.get("placed") or []:
        force_rmtree(Path(p))


def not_as_recorded(v: dict, d: Path) -> list[str]:
    """The files of package folder `d` that are not what version record `v` names: changed, missing, or not named at all."""
    named = {**(v.get("files") or {})}
    links = v.get("links") or {}
    bad = package_changed({**v, "dir": str(d), "files": named, "links": links})
    for here, dirs, files in os.walk(d):
        for n in [*files, *(x for x in dirs if os.path.islink(os.path.join(here, x)))]:
            rel = os.path.relpath(os.path.join(here, n), d)
            if rel not in named and rel not in links:
                bad.append(f"{rel} (not in its record)")
    return bad


def copy_tree(src: Path, dst: Path) -> None:
    """src as dst: its files copied (their bytes and mode), its links made again as links, its folders made with src's modes, set last. Nothing
    is shared with src: a change made there later is not here."""
    modes = []
    for here, dirs, files in os.walk(src, followlinks=False):
        rel = os.path.relpath(here, src)
        to = dst if rel == "." else dst / rel
        to.mkdir(mode=0o700)
        modes.append((to, stat.S_IMODE(os.lstat(here).st_mode)))
        for name in [*dirs, *files]:
            p, q = os.path.join(here, name), to / name
            info = os.lstat(p)
            if stat.S_ISLNK(info.st_mode):
                os.symlink(os.readlink(p), q)
                if name in dirs:
                    dirs.remove(name)
            elif stat.S_ISREG(info.st_mode):
                shutil.copyfile(p, q, follow_symlinks=False)
                os.chmod(q, stat.S_IMODE(info.st_mode) & 0o555)
    for d, mode in reversed(modes):
        os.chmod(d, mode & 0o555 or 0o555)
    fsync_tree(dst)  # every file (its bytes and mode) and every folder (its entries and mode), the deepest first


def legacy_snapshot(raw: dict | None) -> dict:
    """Of each capability of the older kernel's registry as it is written: what it serves and its versions (what legacy_drift compares)."""
    theirs = ((raw.get("caps") if ours_v2(raw) else raw.get("capabilities")) if isinstance(raw, dict) else None) or {}
    return {cid: {**serving_of(c), "versions": sorted(c.get("versions") or {})} for cid, c in sorted(theirs.items()) if isinstance(c, dict)}


def legacy_drift(doc: dict | None = None) -> list[dict]:
    """What the older kernel changed in its registry since this kernel took it over (a rollback, and forward again): capabilities it has that this
    kernel does not, whose served version, state, pin or versions it changed, AND those it no longer has (deleted there, or a registry from before
    them restored): the union of what was taken over and what is there now (2026-12-15, review 40b, finding 15). Read only; the record wins, and
    these are told, never taken in by themselves (take_over says how they are). A deletion there deletes nothing here."""
    p = legacy_paths()["registry"]
    doc = doc if doc is not None else (current() or {})
    took = doc.get("taken_over") or {}
    if not took:
        return []
    try:
        data = p.read_bytes()
        raw = json.loads(data)
    except FileNotFoundError:
        data, raw = b"", {}
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or took.get("registry_sha256") == sha256_bytes(data):
        return []
    was, mine, out = took.get("legacy") or {}, doc.get("caps") or {}, []
    theirs = (raw.get("caps") if ours_v2(raw) else raw.get("capabilities")) or {}
    now = legacy_snapshot(raw)
    for cid in sorted({*was, *now}):
        m = mine.get(cid)
        if cid not in now:
            out.append({"id": cid, "gone_there": True, "here": serving_of(m), "was_there": {k: was[cid].get(k) for k in SERVING},
                        "note": "deleted from the older kernel's registry; nothing of it changes here by that"})
            continue
        if was.get(cid) == now[cid]:
            continue
        new = sorted(set(now[cid]["versions"]) - set((m or {}).get("versions") or {}))
        if m is None:
            out.append({"id": cid, "only_there": True, "there": serving_of(theirs[cid]), "import": "capctl takeover --again"})
        else:
            out.append({"id": cid, "there": serving_of(theirs[cid]), "here": serving_of(m), **({"versions_only_there": new} if new else {}),
                        "import": f"capctl takeover --again --id {cid}"})
    return out


# The older kernels' registries, as this kernel takes them over (read only: the records are their ledger's).
def for_this_kernel(cid: str, v: dict) -> bool:
    """A version only a kernel from 0.2 runs: a declared server, or one built for the closed sandbox."""
    return is_mcp(v["manifest"]) or v.get("sandbox") == SANDBOX and not first_party(cid, v)


def view(cid: str, c: dict) -> dict:
    """What a kernel 0.2.x published of a capability for the kernels up to 0.1.9 (read back here, to tell what those changed in it)."""
    v = plain(c)
    newer = {k for k, x in c.get("versions", {}).items() if for_this_kernel(cid, x)}
    v["versions"] = {k: x for k, x in v.get("versions", {}).items() if k not in newer}
    if v.get("active") in newer:
        old = c.get("old_serving") if isinstance(c.get("old_serving"), dict) else {}
        state = old.get("state") or c.get("state")
        if old.get("active") in v["versions"]:
            v["active"], v["state"] = old["active"], state
        else:
            v["active"], v["state"] = None, "disabled" if state in (None, "active") else state
        v["pinned"] = old.get("pinned") if old.get("pinned") in v["versions"] else None
    if v.get("pinned") in newer:
        v["pinned"] = None
    mark_active(v)
    return v


def reconcile(raw: dict, records: list) -> tuple[dict, bool]:
    """A registry a kernel 0.2.x wrote ("caps", and "capabilities" for the older ones), with what an older kernel changed in "capabilities" since
    taken in."""
    caps = plain(raw.get("caps") or {})
    seen, shown = raw.get("view_of"), raw.get("capabilities")
    moved = [cid for cid, c in shown.items() if isinstance(c, dict) and (digest(c) != seen[cid] if cid in seen else cid not in caps)] \
        if isinstance(seen, dict) and isinstance(shown, dict) else []
    for cid in moved:
        theirs, mine = plain(shown[cid]), caps.get(cid)
        theirs.pop("held_by_newer_kernel", None)
        if mine:
            theirs["versions"] = {**{k: v for k, v in mine["versions"].items() if for_this_kernel(cid, v)}, **theirs.get("versions", {})}
            shown_mine = view(cid, mine)
            for k in SERVING:
                if theirs.get(k) == shown_mine.get(k):
                    theirs[k] = mine.get(k)
            if theirs.get("active") not in theirs["versions"]:
                theirs["active"] = None
            mark_active(theirs)
        caps[cid] = theirs
    for c in caps.values():
        c.pop("old_serving", None)
    return {"caps": caps}, bool(moved)


def recorded_later(caps: dict, records: list) -> set[str]:
    """The capabilities a change of 0.2.x wrote and stopped before its commit record (its file under ROOT/txn, read only): what that registry says
    of them stands."""
    out, events = set(), {r.get("event") for r in records}
    d = ROOT / "txn"
    for p in d.glob("*.json") if d.is_dir() else ():
        t = read_json(p, None)
        if not isinstance(t, dict) or not isinstance(t.get("event"), dict) or not isinstance(t.get("after"), dict):
            continue
        if all((None if caps.get(cid) is None else digest(plain(caps[cid]))) == x for cid, x in t["after"].items()) and t["event"].get("event") not in events:
            out.update(t["after"])
    return out


def _stat(pid) -> tuple[str, str] | None:
    """(parent, start time) of a process, or None."""
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = s[s.rindex(")") + 2:].split()
    return rest[1], rest[19]


def account_roots() -> list[str]:
    return list(dict.fromkeys([str(account_root()), os.path.realpath(account_root())]))


def account_root() -> Path:
    return ROOT.parent.parent if (ROOT / PROJECT_FILE).exists() and ROOT.parent.name == "projects" else ROOT


def cap(reg, cid, create=False):
    c = reg["caps"].get(cid)
    if c is None and create:
        c = reg["caps"][cid] = {"id": cid, "active": None, "pinned": None, "state": "draft", "versions": {},
                                        "failures": [], "fixes": [], "lessons": [], "approvals": []}
    need(c is not None, "CAPABILITY_UNKNOWN", f"no capability {cid!r}")
    return c


def make_writable(d: Path) -> None:
    for p in [d, *d.rglob("*")]:
        if not p.is_symlink():
            p.chmod(0o755 if p.is_dir() else 0o644)


def force_rmtree(d: Path) -> None:
    """A folder of this kernel's taken away. Only its folders are made writable (what deleting needs). Nothing of the older kernel's own tree is
    ever taken away (this kernel's packages are copies of its own, never links to that tree's files)."""
    d = Path(d)
    need(not within(os.path.abspath(d), [os.path.abspath(legacy_paths()["packages"])]), "LEGACY_FILES", f"{d} is the older kernel's: it is never deleted")
    if os.path.lexists(d):
        if d.is_dir() and not d.is_symlink():
            for here, dirs, _ in os.walk(d):
                for x in dirs:
                    if not os.path.islink(os.path.join(here, x)):
                        os.chmod(os.path.join(here, x), 0o755)
            os.chmod(d, 0o755)
            shutil.rmtree(d)
        else:
            os.unlink(d)


def tree_sha(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in d.rglob("*") if x.is_file() and ".git" not in x.parts and "__pycache__" not in x.parts):
        h.update(str(p.relative_to(d)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# --- manifest ----------------------------------------------------------------------------------------------------
def version_key(v: str) -> tuple[int, ...]:
    """Of a version ("0.2.0") or of a build of one ("0.2.0-1f3a…")."""
    return tuple(int(x) for x in v.split("-")[0].split("."))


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
    declared = is_mcp(m)
    if declared:
        if not isinstance(rt.get("command"), list) or not rt["command"] or any(not isinstance(x, str) or not x for x in rt["command"]):
            errs.append("runtime.command: the server's command as a list, e.g. [\"python3\", \"tools/server.py\"]")
        elif not program_of(m):
            errs.append(f"runtime.command: {rt['command'][0]!r} is not a program found here")
        elif unpinned(rt["command"]):
            errs.append(f"runtime.command: {' '.join(rt['command'][:2])} decides only when it starts what it runs; install the server in a folder "
                        "of the project and name its own program, e.g. [\"node\", \"node_modules/<server>/dist/index.js\"]")
        if not os.path.isdir(rt.get("cwd") or ""):
            errs.append("runtime.cwd: an existing folder")
    elif not isinstance(rt.get("command"), list) or not rt.get("command"):
        errs.append("runtime.command: list, e.g. [\"python3\", \"-B\", \"server.py\"]")
    elif rt["command"][0] not in ("python3", "node"):
        errs.append("runtime.command must start with python3 or node")
    tools = m.get("tools") or []
    name_re = MCP_TOOL_RE if declared else TOOL_RE
    if not tools or any(not name_re.match(str(t.get("name", ""))) or not t.get("summary") for t in tools):
        errs.append("tools: [{name, summary}] (at least one)" if declared else "tools: [{name: snake_case, summary}] (at least one)")
    if len({t.get("name") for t in tools}) != len(tools):
        errs.append("tool names must be unique")
    perms = m.get("permissions") or {}
    for k in perms:
        if k not in ("roots", "read_roots", "network", "units", "gui", "gpu", "profile", "secrets", "programs"):
            errs.append(f"unknown permission {k}")
    for k, what in (("programs", 'the programs it starts, by name or path, e.g. ["mytool"]'),):
        if not isinstance(perms.get(k, []), list) or any(not isinstance(x, str) or not x.strip() for x in perms.get(k, [])):
            errs.append(f"permissions.{k}: {what}")
    names = perms.get("secrets", {})
    if names and not isinstance(names, dict) or isinstance(names, dict) and any(not said_what_for(x) for x in names.values()):
        # the person is asked about each by what it is for: a name alone tells them nothing (2026-12-14, eighth review, finding 7)
        errs.append('permissions.secrets: each name with what it is for, in a sentence the person reads (at least three words, at most 300 characters), '
                    'e.g. {"pin": "the lock-screen password of the watch, typed on its keypad to unlock it"} (never a value)')
    elif not isinstance(names, dict) or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(n)) for n in names):
        errs.append('permissions.secrets: the names it keeps and what each is for, e.g. {"pin": "the lock-screen password of the watch"} (never a value)')
    elif names and (declared or perms.get("units") or perms.get("gui") or perms.get("profile", "generated") != "generated"):
        errs.append("permissions.secrets: only for a server written here, in the plain sandbox")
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
    keeps = m.get("keeps")
    if keeps is not None and not (isinstance(keeps, dict) and VER_RE.match(str(keeps.get("from", ""))) and isinstance(keeps.get("promise"), str) and keeps["promise"].strip()):
        errs.append('keeps: {"from": "MAJOR.MINOR.PATCH", "promise": "what every version from there on does for the person"}')
    res = m.get("resources") or {}
    if res.get("memory") and not re.fullmatch(r"\d+[MG]", str(res["memory"])):
        errs.append("resources.memory like 512M or 2G")
    for rel in [] if declared else [m.get("runtime", {}).get("command", [None, None, None])[-1]]:
        if rel and not (d / rel).exists():
            errs.append(f"entry {rel} not found in the package")
    return errs


def is_mcp(m: dict) -> bool:
    """An existing MCP server taken in by declaration: the package says how to start it and what it must offer, the
    program stays where it is."""
    return (m.get("runtime") or {}).get("type") == "mcp"


def find_program(name: str, cwd: str | None) -> str | None:
    """Where a command's program is: a path, from the folder it starts in; a bare name, as the search path finds it. Nothing that decides what
    a start may run calls this but Places.found (the rights gate's one resolution)."""
    first = home(name)
    if os.sep in first:
        first = os.path.join(cwd or "/", first)
        return first if os.access(first, os.X_OK) and os.path.isfile(first) else None
    return shutil.which(first)


def program_of(m: dict, places: "Places | None" = None) -> str | None:
    """A declared server's program, where it is found. `places`: as the rights gate found it (one resolution with what it starts)."""
    rt = m["runtime"]
    return places.found(rt["command"][0], rt.get("cwd"))[0] if places is not None else find_program(rt["command"][0], rt.get("cwd"))


RUNNERS = ("npx", "npm", "pnpm", "pnpx", "yarn", "bunx", "uvx", "uv", "pipx", "make", "just", "docker", "podman")
INTERPRETER = re.compile(r"^(python[\d.]*|node|nodejs|bun|deno|ruby[\d.]*|perl[\d.]*|php[\d.]*|bash|sh|dash|zsh)$")


def unpinned(command: list) -> bool:
    """A command that fetches or looks up what it runs when it starts: no version can hold that."""
    name = os.path.basename(command[0])
    return name in RUNNERS or name in ("bun", "deno") and command[1:2] in (["x"], ["run"], ["task"]) and not any("." in x for x in command[2:3])


def interpreted(m: dict, places: "Places | None" = None) -> bool:
    """Its program is an interpreter: the system's, the one found by its name, or that of a virtual environment. A file that only calls itself
    python3 is a program like any other."""
    first = home(m["runtime"]["command"][0])
    if not INTERPRETER.match(os.path.basename(first)) or os.sep not in first:
        return bool(INTERPRETER.match(os.path.basename(first)))
    real = places.found(first, m["runtime"].get("cwd"))[1] if places is not None else os.path.realpath(program_of(m) or first)
    return bool(real and system(real)) or bool(environment(m, places))


def script_of(m: dict, places: "Places | None" = None) -> str | None:
    """The file an interpreter in a declared server's command is given to run: the first one, whatever it is called (python3 server.csv). What follows is its data."""
    if not is_mcp(m) or not interpreted(m, places):
        return None
    real = places.real if places is not None else os.path.realpath
    for x in m["runtime"]["command"][1:]:
        if x in BY_NAME:
            return None
        p = real(os.path.join(m["runtime"].get("cwd") or "/", home(x.split("=", 1)[1] if x.startswith("--") and "=" in x else x)))
        if os.path.isfile(p):
            return p
    return None


def named_files(m: dict, places: "Places | None" = None) -> list[str]:
    """What a declared server's command names that is its code: its program, unless that is an interpreter or the system's, and every
    argument that is a program or a settings file. A data file its program is given stays what it is: data. `places`: the rights gate's
    one resolution, which the program it starts is taken from too (review 46b, finding 1: the classification resolved the program apart)."""
    if not is_mcp(m):
        return []
    rt, out = m["runtime"], []
    real = places.real if places is not None else os.path.realpath
    if not interpreted(m, places):
        prog = places.found(rt["command"][0], rt.get("cwd"))[1] if places is not None else os.path.realpath(program_of(m))
        out += [prog] if prog else []
    script = script_of(m, places)
    for x in rt["command"][1:]:
        p = real(os.path.join(rt.get("cwd") or "/", home(x)))
        if os.path.isfile(p) and (p == script or closure.is_code(os.path.basename(p), os.stat(p).st_mode) or p.endswith(closure.SETTINGS)):
            out.append(p)
    return sorted({p for p in out if not system(p)})


def environment(m: dict, places: "Places | None" = None) -> str | None:
    """The virtual environment a declared server's interpreter belongs to."""
    at = program_of(m, places) if is_mcp(m) else None
    return closure.environment_of(os.path.abspath(at)) if at else None


def foreign_files(m: dict, projects=None, places: "Places | None" = None) -> list[str]:
    """Of those, what is not this project's."""
    projects = (places.projects if places is not None else project_dirs()) if projects is None else projects
    env = environment(m, places)
    return [p for p in [*named_files(m, places), *([env] if env else [])] if not member(p, projects, projects)]


CODE_SUFFIXES = (".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl")
# What the system is: what its package manager installed. A folder that no package brought into /usr (a project under /usr/local/share, a tool
# somebody unpacked into /usr/lib) is a folder like any other, and is not shown unasked (2026-12-14, third and fourth review: whole subtrees of
# /usr were shown, and with them whatever else lay there).
SYSTEM_ELSE = ("/etc", "/proc", "/sys", "/dev", "/run", "/snap", "/nix")
MERGED = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")  # links into /usr where the system is merged
PACKAGES = Path("/var/lib/dpkg/info")
_hidden: dict | None = None
# What the packages' own scripts make of what they installed: caches and indexes, on every system the same kind of thing. Shown like the files of
# the packages; nothing else that no package installed is (2026-12-14, fifth review: a file put into /usr/share/doc was readable). Each pattern is
# matched one part of the path at a time ("*" never stands for a "/"), and a folder is always looked into: a pattern says which files are the
# system's, never that all below a folder is (sixth review: "/usr/share/mime/*" took in /usr/share/mime/private/source.txt).
GENERATED = ("/usr/lib/locale/locale-archive", "/usr/lib/udev/hwdb.bin", "/usr/lib/*/gdk-pixbuf-2.0/*/loaders.cache",
             "/usr/lib/*/gtk-*/*/immodules.cache", "/usr/lib/*/gio/modules/giomodule.cache", "/usr/lib/*/gtk-4.0/*/printbackends/giomodule.cache",
             "/usr/share/glib-2.0/schemas/gschemas.compiled", "/usr/share/icons/*/icon-theme.cache", "/usr/share/info/dir", "/usr/share/info/dir.old",
             "/usr/share/applications/mimeinfo.cache",
             *(f"/usr/share/mime/{x}" for x in ("aliases", "generic-icons", "globs", "globs2", "icons", "magic", "mime.cache", "subclasses", "treemagic",
                                                 "types", "version", "XMLnamespaces")))
# Each is a cache a package's own trigger writes, by that exact name, into a folder of that package: a file is taken for one only where the folder
# it lies in is a package's (2026-12-14, seventh review, finding 6: a file of anybody's named /usr/share/mime/text/project.xml matched a pattern).
# What else update-mime-database writes (a file for each type), the X core font indexes and the kernel's module lists are not shown: what a
# capability needs of them it reads from the caches above.


def _parts_match(path: str, pattern: str) -> bool:
    a, b = path.split("/"), pattern.split("/")
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if y.startswith("{") and y.endswith("}"):
            if x not in y[1:-1].split(","):
                return False
        elif not fnmatch.fnmatchcase(x, y):
            return False
    return True


def generated(path: str) -> bool:
    return any(_parts_match(path, g) for g in GENERATED)


def merged(path: str) -> str:
    """The path as it is under /usr where /bin, /lib … lead there."""
    top = "/" + path.split("/")[1] if path.count("/") > 1 else path
    return os.path.realpath(top) + path[len(top):] if top in MERGED and os.path.islink(top) else path


def usr_hidden() -> list[str]:
    """The folders under /usr that no package installed, outermost first (all of /usr/local is somebody's own)."""
    return usr_view()["dirs"]


def usr_hidden_files() -> list[str]:
    """The files that no package installed in folders that packages did (other than links, which show nothing of their own, and GENERATED)."""
    return usr_view()["files"]


def usr_view() -> dict:
    """{dirs, files}: what of /usr is not the system's. A list of what the walk saw, by folder and time, is kept so that a start reads the times only
    (a full walk takes two seconds); a file added to or taken from a folder changes the folder's time."""
    global _hidden
    if _hidden is not None:
        return _hidden
    if not PACKAGES.is_dir():  # no package database to ask: what is known not to be the system's
        _hidden = {"dirs": ["/usr/local"], "files": []}
        return _hidden
    cache = Path(os.environ.get("XDG_CACHE_HOME") or os.path.join(HOMEDIR, ".cache")) / "opencode-capabilities" / "usr-view.json"
    key = f"{PACKAGES.stat().st_mtime_ns}"
    was = read_json(cache) or {}
    try:
        if was.get("key") == key and isinstance(was.get("view"), dict) and all(os.stat(d).st_mtime_ns == m for d, m in was["seen"].items()):
            _hidden = was["view"]
            return _hidden
    except (OSError, KeyError, TypeError):
        pass
    owned = set()
    for lst in PACKAGES.glob("*.list"):
        with open(lst, encoding="utf-8", errors="surrogateescape") as fh:
            owned.update(merged(x.rstrip("\n")) for x in fh if x.startswith("/"))
    dirs, files, seen = unowned("/usr", owned, others=["/usr/local"])
    _hidden = {"dirs": dirs, "files": files}
    try:
        atomic_write_json(cache, {"key": key, "view": _hidden, "seen": seen})
    except OSError:
        pass
    return _hidden


def unowned(top: str, owned: set, others=(), made=generated) -> tuple[list[str], list[str], dict]:
    """(the outermost folders under `top` not in `owned`, the files not in it in folders that are, {folder: its time} of those walked). Links show
    nothing of their own: where they lead is seen or not by the same rules. What `made` says the packages' scripts made counts as theirs."""
    dirs, files, seen = [], [], {}

    def walk(d):
        try:
            seen[d] = os.stat(d).st_mtime_ns
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            if e.path in owned or e.is_symlink() or made(e.path) and d in owned:
                if e.is_dir(follow_symlinks=False):  # what lies in it is judged file by file
                    walk(e.path)
            elif e.is_dir(follow_symlinks=False):
                if e.path in others or e.name != "__pycache__":  # what the packages' own python made of them is theirs
                    dirs.append(e.path)
            elif not (os.path.basename(d) == "__pycache__" and e.name.endswith(".pyc")):
                files.append(e.path)
    walk(top)
    return dirs, files, seen


def system(path: str) -> bool:
    """Part of the system: shown to every capability, never part of a version. Only what the package manager installed is (review 40b, finding
    2): a runtime installed anywhere else (the node or the Core the host runs on, a python of its own) is no folder trusted as a whole, whoever
    runs on it. A capability that uses one is asked about it by its name and runs on the copy taken with the yes, as on anything else outside
    its project; the kernel itself runs on the system's python (HOST_PYTHON)."""
    path = merged(path)
    return within(path, SYSTEM_ELSE) or within(path, ["/usr"]) and not within(path, usr_hidden()) and path not in usr_hidden_files()


# How the kernel starts a python program of its own outside a sandbox or before one (the launcher, the keyring's edge, capctl itself in a sandbox
# of the build): the system's python, isolated (-I: no PYTHONPATH, PYTHONHOME, PYTHONSTARTUP or any PYTHON* variable, no user site, not the
# script's folder first), so that nothing on a path a caller's environment names runs before the kernel's code (review 40b, finding 1). What
# it needs, it imports from the kernel's own folder (sys.path is set by each script); none of them needs a package of the person's own.
HOST_PYTHON = (boundary.HOST["python3"], "-I", "-B")
# What of a version's variables the kernel names itself (launch_argv): the only ones given to what runs outside its sandbox (the unit, the edge)
KERNEL_ENV = ("OPENCODE_CAP_STATE", "OPENCODE_CAP_ROOTS", "OPENCODE_CAP_READ_ROOTS", "OPENCODE_CAP_VERSION", "OPENCODE_CAP_WORK_HINT",
              "OPENCODE_CAP_ID", "PYTHONDONTWRITEBYTECODE", "LANG", "CUDA_VISIBLE_DEVICES", hosts.MARK)


def helper_env() -> dict:
    """THE environment of a program of the kernel started outside a sandbox by a host that is not the kernel (the launcher Core starts): named
    here, nothing inherited (boundary.host_env, the one every program the kernel runs outside a sandbox gets). Enough for systemd-run --user to
    reach the user manager; what the capability gets is said inside its sandbox (launch_argv)."""
    return boundary.host_env(HOMEDIR)


def literals(file: Path) -> set[str]:
    """The texts a program spells out, which is where its paths are."""
    import ast
    text = file.read_text(encoding="utf-8", errors="replace")
    if is_python(file, text):
        try:
            found = {n.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        except (SyntaxError, ValueError):
            found = set()
    else:
        found = {x for pair in re.findall(r"""'([^'\n]+)'|"([^"\n]+)"|([\w./~-]*/[\w./-]+)""", text) for x in pair if x}
    return {x for x in found if re.fullmatch(r"[~/\w.@+-][\w.@+/ -]{0,400}", x) and x.strip("./ ") and not x.startswith("-")}


SPOKEN: dict[str, str] = {}  # {file: language} of those that only the command that runs them tells


def is_python(file: Path, text: str) -> bool:
    return SPOKEN.get(str(file)) == "python" or file.suffix == ".py" or text.startswith("#!") and "python" in text.split("\n", 1)[0]


# What makes a program run texts as code, in the languages that are not parsed here.
RUNS_TEXTS = {
    "js": re.compile(r"""(?<![\w.$])eval\s*\(|new\s+Function\b|['"](node:)?vm['"]|\._compile\b|\b(require|import)\s*\(\s*[^'"\s)]"""),
    "other": re.compile(r"\b(eval|instance_eval|class_eval|source)\b|^\s*\.\s+\S", re.M)}
LOADERS = {"runpy", "pickle", "cPickle", "dill", "cloudpickle", "marshal", "joblib", "shelve"}
STARTS_PROGRAMS = re.compile(r"subprocess|\bos\.(system|popen|exec|spawn|posix_spawn)|\bpty\b|pexpect|run_child|child_process")
AN_INTERPRETER = re.compile(r"(?:.*/)?(python[\d.]*|node|nodejs|bun|deno|ruby|perl|php|bash|sh|dash|zsh)")


def kind_of(file: Path, text: str) -> str:
    return SPOKEN.get(str(file)) or "python" if str(file) in SPOKEN or is_python(file, text) else "js" if file.suffix in (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts") or text.startswith("#!") and "node" in text.split("\n", 1)[0] else "other"


def runs_texts(file: Path, text: str) -> bool:
    """Whether it runs texts as code itself: then whatever it reads may be part of the program."""
    import ast
    kind = kind_of(file, text)
    if kind != "python":
        return bool(RUNS_TEXTS[kind].search(text))
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return True  # nothing can be said about it
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in ("exec", "eval", "execfile", "compile", "__builtins__", "__import__") or isinstance(n, ast.Attribute) and n.attr in ("spec_from_file_location", "SourceFileLoader", "SourcelessFileLoader") \
                or isinstance(n, ast.Import) and any(a.name.split(".")[0] in {*LOADERS, "builtins"} for a in n.names) \
                or isinstance(n, ast.ImportFrom) and ((n.module or "").split(".")[0] in {*LOADERS, "builtins"} or any(a.name in ("spec_from_file_location", "SourceFileLoader", "SourcelessFileLoader") for a in n.names)):
            return True
    return False


def first_given(words: list[str]) -> set[str]:
    """What the interpreters in a command line are given to run: the first word after one that is no option. What follows that is its data."""
    out, waits = set(), False
    for w in words:
        if AN_INTERPRETER.fullmatch(w) or w == "process.execPath":
            waits = True
        elif waits and w in ("-c", "-e", "-m", "-p"):  # a text, or a module's name
            waits = False
        elif waits and w and not w.startswith("-"):
            out.add(os.path.basename(w))
            waits = False
    return out


def given_to_interpreters(file: Path, text: str) -> set[str]:
    """The last parts of the paths that interpreters it starts are given to run. `sh` as the name of a value starts nothing, and what a script is
    told to read is data (2026-12-14: a file with a token was taken for a program because of one)."""
    import ast
    out = set()
    if kind_of(file, text) != "python":
        lines = text.splitlines()
        for n, line in enumerate(lines):
            if not (n == 0 and line.startswith("#!")) and not line.lstrip().startswith(("#", "//", "*")):
                said = [[w for w in re.split(r"""[\s'"`,;()\[\]|&]+""", x) if w] for x in (line, *lines[n + 1:n + 3])]
                here = first_given(said[0])
                out |= here or (first_given(sum(said, [])) if any(AN_INTERPRETER.fullmatch(w) or w == "process.execPath" for w in said[0]) else set())
        return out
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out
    values = {}

    def said(n) -> set[str]:
        return {v for x in ast.walk(n) for v in ([x.value] if isinstance(x, ast.Constant) and isinstance(x.value, str)
                                                 else values.get(x.id, ()) if isinstance(x, ast.Name) else values.get(x.attr, ()) if isinstance(x, ast.Attribute) else ())}

    def interpreter(n) -> bool:
        return isinstance(n, ast.Attribute) and n.attr in ("executable", "_base_executable") or any(AN_INTERPRETER.fullmatch(v) for v in (said(n) if isinstance(n, (ast.Constant, ast.Name, ast.Attribute)) else ()))
    for _ in range(2):  # a value made of another one
        for n in ast.walk(tree):
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
                for to in n.targets if isinstance(n, ast.Assign) else [n.target]:
                    if isinstance(to, (ast.Name, ast.Attribute)):
                        values.setdefault(to.id if isinstance(to, ast.Name) else to.attr, set()).update(said(n.value))
    for n in ast.walk(tree):
        waits = False
        for x in n.elts if isinstance(n, (ast.List, ast.Tuple)) else n.args if isinstance(n, ast.Call) else ():
            words = said(x)
            if waits and (words & {"-c", "-m"} or not words and not isinstance(x, ast.Starred)):
                break
            if waits and not all(w.startswith("-") for w in words):
                out |= {os.path.basename(w) for w in words if not w.startswith("-")}
                if not isinstance(x, ast.Starred):
                    break
            waits = waits or interpreter(x)
            if isinstance(x, (ast.Constant, ast.JoinedStr)):  # a line for a shell
                for w in words:
                    out |= first_given([y.strip("'\"") for y in re.split(r"[\s;&|()]+", w)]) if " " in w else set()
    return out


def instructions(file: Path, text: str, bases, skip=()) -> set[str]:
    """Files that are part of a program though nothing about their names says so: what it names and may run, itself (exec(open("rules.txt").read()))
    or with an interpreter it starts. One it names by a path outside the boundary is asked about by that path (review 38b, finding 1)."""
    runs, given = runs_texts(file, text), given_to_interpreters(file, text)
    if not runs and not given:
        return set()
    named = literals(file) | (set(re.findall(r"""(?:^|[;&|])\s*(?:source|\.)\s+([^\s;&|'"]+)""", text, re.M)) if kind_of(file, text) == "other" else set()) | {w for w in given if "." in w.strip(".")}
    out = set()
    for x in named:
        for base in bases:
            p = os.path.realpath(os.path.join(base, home(x)))
            wanted = os.path.basename(x) in given or runs
            if not in_bounds(p):
                if wanted and os.path.isabs(home(x)) and not within(p, skip) and ".git" not in Path(p).parts:
                    may_read(p)
                continue
            if os.path.isfile(p) and not system(p) and wanted:
                out.add(p)
    return out


def programs_named(m: dict) -> set[str]:
    """The programs a manifest names itself (permissions.programs): the only way for one that is chosen while the tool runs. Each has to be here;
    one outside the boundary is asked about first, by its name (reach_program)."""
    out, rt = set(), m.get("runtime") or {}
    for x in (m.get("permissions") or {}).get("programs", []):
        at = [os.path.join(b, home(x)) for b in ([rt["cwd"]] if is_mcp(m) else []) + project_dirs()] if os.sep in x and not os.path.isabs(home(x)) else []
        found = next((os.path.normpath(p) for p in at if os.path.isfile(p) and os.access(p, os.X_OK)), None)
        if not found:
            asked = len(NEEDS)
            found = reach_program(x, "/")
            if not found and len(NEEDS) > asked:
                continue
        need(found, "PROGRAM_NOT_FOUND", f"permissions.programs names {x!r}, and there is no such program here", next_action="Name it as a shell here finds it, or by its path.")
        out.add(found)
    return out


def undeclared(text: str, v: dict) -> str | None:
    """A failure that comes of a program of this computer the version does not name: what to write where. Where it lies is found as the search
    path finds it, by its name in each folder (a stat, as which_needs does): nothing there is opened."""
    for x in re.findall(r"""No such file or directory: ['"]([^'"\n]+)['"]|spawn (\S+) ENOENT|(?:^|[\s:])([\w./+-]+): (?:command )?not found|executable file not found[^"\n]*"([^"\n]+)\"""", text or ""):
        name = next(filter(None, x))
        at = shutil.which(name) if os.sep not in name else name if os.path.isfile(name) and os.access(name, os.X_OK) else None
        if at and not system(os.path.realpath(at)) and os.path.realpath(at) not in (v.get("external") or {}):
            return (f"{name} is a program of this computer ({at}) that this version does not name, so its sandbox does not have it. Add {json.dumps(name)} to permissions.programs "
                    "in the draft's capability.json, then build and test it again; the user is asked about a program from outside the project.")
    return None


def called_by_name(file: Path, text: str) -> set[str]:
    """The programs it starts by a bare name, as the search path has them."""
    import ast
    heads = lambda line: re.findall(r"(?:^|\||&&|;|\$\(|`)\s*(?:[A-Z_]+=\S*\s+|exec\s+|sudo\s+|env\s+)*([\w.+-]+)", line)  # noqa: E731
    names, starts = set(), STARTS_PROGRAMS.search(text)
    if is_python(file, text):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return set()
        said = lambda n: n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else said(n.values[0]) if isinstance(n, ast.JoinedStr) and n.values else None  # noqa: E731
        for n in ast.walk(tree):
            if isinstance(n, (ast.List, ast.Tuple)) and n.elts and starts:
                names.add(said(n.elts[0]))
            elif isinstance(n, ast.Call) and n.args and re.match(r"run|Popen|call|check_|getoutput|getstatusoutput|which|system|popen|exec|spawn|posix_spawn|create_subprocess",
                                                                 n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")):
                names |= {x for a in n.args[:2] for x in heads(said(a) or "")}
    elif kind_of(file, text) == "js":
        names |= {x for s in re.findall(r"""\b(?:spawn|exec|execFile|which)(?:Sync)?\s*\(\s*[`'"]([^`'"\n]+)""", text) for x in heads(s)}
        names |= set(re.findall(r"""\[\s*['"]([\w.+-]+)['"]""", text) if starts else ())
    else:
        names |= {x for line in text.splitlines() if not line.lstrip().startswith("#") for x in heads(line.strip())}
    found = {x: shutil.which(x) for x in names if x and re.fullmatch(r"[\w.+-]{1,64}", x) and not x.strip(".").isdigit()}
    return {p for p in found.values() if p and not system(os.path.realpath(p))}


def user_packages(files, module=None, kit=CAPKIT, found=(), texts=None) -> list[list[str]]:
    """(folders, files) of the packages installed for the user alone that this code imports, with what those need. The rest of that folder is
    nobody's business here (2026-12-14, second review: all of it was shown)."""
    import ast
    site = user_site()
    names, queue, done = {module.split(".")[0]} if module else set(), list(files), set()
    while queue:
        f = queue.pop()
        if f in done:
            continue
        done.add(f)
        try:  # `texts`: what the kernel read of them already (packages_now: of a project, with no link followed)
            tree = ast.parse(texts[f] if texts and f in texts else Path(f).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for n in ast.walk(tree):
            said = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module, *(f"{n.module}.{a.name}" for a in n.names)] if isinstance(n, ast.ImportFrom) and n.module and not n.level \
                else [n.args[0].value] if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) and getattr(n.func, "attr", getattr(n.func, "id", "")) in ("import_module", "__import__") else []
            names |= {x.split(".")[0] for x in said}
            queue += [Path(kit) / f"{x.split('.')[1]}.py" for x in said if x.startswith("capkit.")]  # the shared library needs some for what it does
    names -= set(sys.stdlib_module_names)
    if not in_bounds(site):  # the person's own: asked about, by what it is wanted for, when they are not the system's or its own
        from importlib.machinery import PathFinder
        # what it imports from where its own code and the folders kept with it (`found`) have it is no package of the person's
        inner = [os.path.join(t, n) for top in found if in_bounds(top) for t, subs, _ in os.walk(top) if t.count(os.sep) - top.count(os.sep) < 4 for n in subs]
        where = [*sys.path, str(Path(kit).parent), *{d for f in files for d in (os.path.dirname(str(f)), os.path.dirname(os.path.dirname(str(f))))}, *found, *inner]
        wanted = sorted(n for n in names if n.isidentifier() and not PathFinder.find_spec(n, where))
        if wanted:
            need_site(site, wanted)
        return [[], []]
    if not os.path.isdir(site) or not any(os.path.exists(os.path.join(site, n)) or any(x.startswith(f"{n}.") for x in os.listdir(site)) for n in names):
        return [[], []]
    paths = [os.path.join(site, x) for x in site_selection(site, names)]
    return [[p for p in paths if os.path.isdir(p) and not os.path.islink(p)], [p for p in paths if os.path.isfile(p) and not os.path.islink(p)]]


def imports(file: Path, text: str | None = None) -> list[str]:
    """The files beside a script that it loads by name."""
    import ast
    text, here, names = file.read_text(encoding="utf-8", errors="replace") if text is None else text, file.parent, set()
    if is_python(file, text):
        try:
            for n in ast.walk(ast.parse(text)):
                if isinstance(n, ast.Import):
                    names |= {a.name for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    names |= {n.module or "", *(f"{n.module}.{a.name}" if n.module else a.name for a in n.names)}
        except (SyntaxError, ValueError):
            return []
        out = []
        for name in filter(None, names):
            parts = name.split(".")
            out += [here.joinpath(*parts[:i], "__init__.py") for i in range(1, len(parts) + 1)] + [here.joinpath(*parts[:-1], parts[-1] + ".py")]
    else:
        out = [here / f"{x}{s}" for x in re.findall(r"""['"](\.{1,2}/[^'"\n]+)['"]""", text) for s in ("", ".js", ".mjs", ".cjs", ".ts", "/index.js")]
    return sorted({os.path.realpath(x) for x in out if x.is_file()})


def used_outside(d: Path, *, own=(), bases=None, texts=None, suffixes=(".py",), spelled=None, by_name=None, writes=(), named=()) -> list[str]:
    """Programs an adapter starts or reads where they are, so that its version is not all there is to it (2026-12-13: an agent wrote the work of a
    tool into a script of the project and only a shell around it into the draft; the repair after a vendor's update and the way back then went past
    versions, tests and rollback). Read off the paths the code spells out, and those of the scripts it leads to: what it puts together only while it
    runs is not seen. For a declared server (`bases`, `texts`): what its copied code still reaches by an absolute path."""
    own = [os.path.realpath(x) for x in (d, ROOT, CAPKIT, Path(f"{ROOT}-drafts"), os.environ.get("OPENCODE_CAP_DRAFTS") or d, *own)]
    found = []

    def program(p: str) -> bool:
        if within(p, own) or ".git" in Path(p).parts or p == os.path.realpath(sys.executable):
            return False
        if not in_bounds(p):  # of what lies outside the boundary only its name is known: one that names code is asked about by it
            if p.endswith(CODE_SUFFIXES) and not within(p, writes):
                may_read(p)
            return False
        return os.path.isfile(p) and not system(p) and (p.endswith(CODE_SUFFIXES) or os.access(p, os.X_OK))

    def lead_to(texts, bases):
        at = set()
        for x in map(home, texts):
            if x.startswith("/"):
                at.add(os.path.realpath(x))
                if spelled is not None and os.path.realpath(x) != os.path.normpath(x):
                    spelled.setdefault(os.path.realpath(x), set()).add(os.path.normpath(x))
        rel = [x for x in texts if not home(x).startswith("/")]
        folders = {x for x in at if os.path.isdir(x) and x != "/" and not system(x)} | set(bases)
        for _ in range(3):  # Path("/project") / "bin" / "tool"
            at |= {os.path.realpath(os.path.join(f, x)) for f in sorted(folders)[:200] for x in rel if os.path.exists(os.path.join(f, x))}
            more = {x for x in at if os.path.isdir(x)} - folders
            if not more:
                break
            folders |= more
        return sorted(x for x in at if program(x))

    texts, mine = set(texts or ()), []
    for p in d.rglob("*"):
        parts = p.relative_to(d).parts
        if (p.suffix in suffixes or str(p) in SPOKEN) and not p.is_symlink() and p.is_file() and p.stat().st_size < 1 << 20 and not {".git", "tests", "__pycache__"} & set(parts) and parts[0] != RUNTIME_DIR:
            texts |= literals(p)
            mine.append(p)
    queue = lead_to({x for x in texts if not (d / x).exists() or x.startswith("/")}, project_dirs() if bases is None else bases)

    def further(file: Path, bases) -> list[str]:
        """What the paths in it do not say: programs it starts by name, and files that are instructions to it."""
        text = file.read_text(encoding="utf-8", errors="replace")
        out = []
        for p in called_by_name(file, text):
            real = os.path.realpath(p)
            if program(real):
                out.append(real)
                if by_name is not None:
                    by_name.add(p)
        return out + [p for p in instructions(file, text, bases, skip=[*own, *writes]) if not within(p, own) and not within(p, writes) and ".git" not in Path(p).parts]
    for p in named:
        if program(os.path.realpath(p)):
            queue.append(os.path.realpath(p))
            if by_name is not None:
                by_name.add(p)
    for p in mine:
        queue += further(p, [str(p.parent), *(project_dirs() if bases is None else [])])
    while queue:
        following = []
        for p in queue:
            if p in found or not may_read(p):
                continue
            need(len(found) < 300, "CLOSURE_TOO_WIDE", "it leads to more than 300 programs outside itself: no version can hold that",
                 next_action="Put what it needs into the draft, or name the one program it starts.")
            found.append(p)
            with open(p, "rb") as f:
                script = f.read(2) == b"#!" or p.endswith(CODE_SUFFIXES)
            if script and os.path.getsize(p) < 1 << 20:
                following += lead_to(literals(Path(p)), [os.path.dirname(p)]) + [x for x in imports(Path(p)) if program(x)] + further(Path(p), [os.path.dirname(p)])
        queue = following
    return sorted(found)


def outside(external: dict) -> list[dict]:
    """Each of them as the person would name it, and whether the project's git has it (a file it does not have was most likely written for this)."""
    out, projects = [], project_dirs()
    by = {x: [p for p in external if within(p, [x]) and not any(within(p, [y]) for y in projects if len(y) > len(x))] for x in projects}
    known = {p for x, ps in by.items() for p in tracked(x, ps)}
    for p in external:
        project = next((x for x, ps in by.items() if p in ps), None)
        out.append({"path": p, "name": os.path.relpath(p, project) if project else p, "new": bool(project and p not in known and (Path(project) / ".git").is_dir())})
    return out


def uses(v: dict) -> dict:
    """For whoever serves it: the record of what it uses outside itself, to be compared before every call, and how to name those to a person."""
    record = Path(v["dir"]) / RUNTIME_DIR / AS_TESTED
    if first_party(v["manifest"]["id"], v) or not record.is_file() or with_copies(v).get("copied_later"):  # it runs copies: there is nothing to compare
        return {}
    return {"record": str(record), "check": str(CAPKIT / "closure.py"), "names": {x["path"]: x["name"] for x in outside(v.get("external") or {})}}


def file_hashes(paths) -> dict[str, str]:
    out = {}
    for p in paths:
        if not in_bounds(p):  # inside a build: what lies outside its boundary is asked about, never opened before the yes (review 38b, finding 1)
            continue
        try:
            out[p] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
        except OSError:
            out[p] = "unreadable"
    return out


_copied: dict = {}


def with_copies(v: dict | None) -> dict | None:
    """The version as it runs: with copies of what it uses outside itself. One built before versions kept copies (0.2.5) is given them when it is
    first wanted after that, from what is there then, if that is still what it was tested with: it stays a version to go back to, and from then on
    it runs what it was tested with (2026-12-14, fifth review: such versions were held back, and the check of what they use during a call was gone).
    Of one that cannot be given them, cannot_run says why. The copies are noted beside the store, not in the registry: nothing of a version's record
    changes."""
    if not v or v.get("frozen") is not None or first_party(v["manifest"]["id"], v) or not (v.get("external") or v.get("folders") or v.get("modules")):
        return v
    key = hashlib.sha256(str(v.get("dir")).encode() + b"\0" + str(v.get("source_sha256")).encode()).hexdigest()[:40]
    if key in _copied:
        return _copied[key]
    note = store_root() / "versions" / f"{key}.json"
    was = read_json(note)
    if isinstance(was, dict) and isinstance(was.get("frozen"), dict) and all(os.path.lexists(x) for x in was["frozen"].values()):
        _copied[key] = {**v, "frozen": was["frozen"], "by_path": was.get("by_path") or [], "copied_later": True}
        return _copied[key]
    why = old_without_copies(v)
    if why:
        return {**v, "no_copies": why}
    kept = {"folders": v.get("folders") or {}, "external": v.get("external") or {}, "modules": v.get("modules") or {}, "links": {}, "runs": v.get("runs") or {}, "py": v.get("py") or []}
    try:
        with copies_in_use(copies_size(kept)):  # as a build: space set aside, the store not cleared until the note names them
            frozen, by_path = freeze(kept, v["manifest"], Path(v["dir"]))
            atomic_write_json(note, {"version": v["manifest"]["version"], "dir": v.get("dir"), "frozen": frozen, "by_path": by_path, "at": int(time.time())})
    except Refused as e:
        return {**v, "no_copies": str(e)}
    except closure.OverBudget:
        return {**v, "no_copies": "its copies took more than was set aside for them"}
    _copied[key] = {**v, "frozen": frozen, "by_path": by_path, "copied_later": True}
    return _copied[key]


def old_without_copies(v: dict) -> str | None:
    """Why a version built before versions kept copies cannot be given them now (None: it can)."""
    if v.get("data") or any(closure.only(x) for x in (v.get("folders") or {}).values()):
        return ("it was built by a kernel that read some of what it uses where that lies at every call (" + ", ".join([*(v.get("data") or []),
                *(f for f, x in (v.get("folders") or {}).items() if closure.only(x))][:3]) + "), and a version no longer runs anything it did not keep")
    gone = closure.check({"files": {**(v.get("external") or {}), **(v.get("modules") or {})}, "folders": v.get("folders"), "data": []})[0]
    if gone:
        return f"{', '.join(x['name'] for x in outside(dict.fromkeys(gone[:5])))} changed since it was tested, so no copy of what it was tested with can be kept"
    return None


def drift(v: dict) -> list[str]:
    """What a version uses but does not hold that is no longer what it was tested with. The maintainer's own follow the system they are for.
    A version that runs copies (closure.freeze_tree) holds what it uses: only code that turned up where it reads data is drift."""
    v = with_copies(v)
    if v.get("no_copies"):
        return closure.check({"files": {**(v.get("external") or {}), **(v.get("modules") or {})}, "folders": v.get("folders"), "data": v.get("data")})[0]
    if v.get("frozen") is not None:
        return closure.check({"data": v.get("data"), "frozen": True})[0]
    return [] if first_party(v["manifest"]["id"], v) else closure.check({"files": {**(v.get("external") or {}), **(v.get("modules") or {})}, "folders": v.get("folders"), "data": v.get("data")})[0]


def source_moved(v: dict) -> list[str]:
    """Where the code a version holds a copy of has been worked on since."""
    was, v = v.get("sources") or {}, with_copies(v)
    now = file_hashes(was)
    copied = [] if v.get("frozen") is None else closure.check({"files": {**(v.get("external") or {}), **(v.get("modules") or {})}, "folders": v.get("folders")})[0]
    return [p for p, h in was.items() if now[p] != h] + copied


def cannot_run(v: dict) -> str | None:
    """Why a version cannot be started as it was tested (None: it can)."""
    if is_mcp(v["manifest"]) and "runs" not in v:
        return "it was built before a version kept the code it runs; capability_build_test makes one that does"
    v = with_copies(v)
    if v.get("no_copies"):
        return v["no_copies"] + "; capability_build_test makes one that keeps copies"
    if v.get("read_copies") and not all(os.path.lexists(x) for x in v["read_copies"].values()):
        return "the copies of what it reads were cleared away; capability_build_test makes it again"
    if v.get("frozen") is not None and not all(os.path.lexists(x) for x in v["frozen"].values()):
        return "the copies it ran were cleared away (it is not a version to go back to); capability_build_test makes it again"
    if v.get("frozen") is not None:
        p, projects = v["manifest"].get("permissions") or {}, list(dict.fromkeys([*project_dirs(), *view_dirs()]))
        mine = ["/"] if session_of(p) else [*(os.path.realpath(home(r)) for r in p.get("roots", [])), *(v.get("data") or [])]
        blocked = [k for k in v.get("by_path") or [] if within(k, mine)]
        if blocked:
            return f"it reaches {', '.join(blocked[:3])} by its path, which lies in a folder it writes or reads as data"
    gone = [] if runtime_stale(v) else drift(v)
    return runtime_stale(v) or (f"{', '.join(x['name'] for x in outside(dict.fromkeys(gone[:5])))} changed" if gone else None)


def top_of(path: str, projects: list[str]) -> str:
    """The folder whose code belongs together with this file's: its project, the repository it is in, else its own folder."""
    own = next((d for d in sorted(projects, key=len, reverse=True) if within(path, [d])), None)
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    if own:
        return own
    for d in [folder, *map(str, Path(folder).parents)]:
        if d in (HOMEDIR, "/"):
            break
        if os.path.exists(os.path.join(d, ".git")):
            return d
    return folder


PATH_LISTS = ("PYTHONPATH", "NODE_PATH", "PERL5LIB", "RUBYLIB")
BY_NAME = {"-m", "-c", "-e", "--eval", "-p", "--print"}


def store_root() -> Path:
    """Where copies are kept: the account's, also for its projects, so that a version shared from a project names the same copies."""
    return account_root() / KERNEL_DIR / "frozen"


def said_what_for(x) -> bool:
    return isinstance(x, str) and 12 <= len(x.strip()) <= 300 and len(x.split()) >= 3


def secret_names(p: dict) -> list[str]:
    """The names of the keyring entries it keeps: permissions.secrets is a list of them, or {name: what it is for}."""
    s = p.get("secrets") or []
    return sorted(s) if isinstance(s, (list, dict)) else []  # in one order, whichever order a record kept its keys in


def secret_purposes(p: dict) -> dict:
    s = p.get("secrets") or {}
    return {n: (s.get(n) if isinstance(s, dict) else None) for n in secret_names(p)}


def session_of(p: dict) -> bool:
    """It runs in the person's session: the whole disk as it is, and what it starts there runs outside it."""
    return bool(p.get("profile") == "media" or p.get("units") or p.get("gui"))


def beside_programs(kept: dict, m: dict) -> None:
    """What a program from outside the project needs where it is installed (the libraries beside it), and the interpreter of a declared server: kept
    with the version as folders."""
    projects, folders = project_dirs(), kept["folders"]
    at = [x for x in kept.get("external") or {} if os.access(x, os.X_OK)]
    if is_mcp(m) and program_of(m):
        at.append(program_of(m))
    for x in at:
        inst = installed_at(x) if x != (is_mcp(m) and program_of(m)) else install_of(x)
        if inst and not system(inst) and not within(inst, projects) and not within(inst, list(folders)) and may_read(inst, inst) and os.path.isdir(inst):
            folders[inst] = closure.folder_print(inst)  # all of the folder, not only the program the person was asked about: they are asked about it
        elif inst and os.path.isfile(inst) and not system(inst) and not within(inst, projects) and not within(inst, list(folders)) and may_read(inst, inst):
            # an interpreter installed in no folder of its own (a runtime lying by itself): the program alone, kept and run as the copy the yes was
            # for like any other, never where it lies (review 40b, finding 2)
            kept.setdefault("external", {}).update(file_hashes([inst]))


def freeze(kept: dict, m: dict, pkg: Path) -> tuple[dict, list]:
    """Copies of what a version uses outside itself, kept in the store (closure.py), and which of them it reaches only by their own path. Links of the
    version name the copies. What it reaches through the kernel is run from the copy: its command, its variables, the programs it starts by name,
    the user's python packages. What it names by path is shown there too, where no folder the sandbox shows as it is lies over it; elsewhere a
    version cannot keep it (2026-12-14, fourth review: a copy mounted inside a folder that is shown as it is is gone when that is replaced)."""
    store, folders, frozen = store_root(), kept.get("folders") or {}, {}

    def moved(p):
        live = next((x for x in sorted(frozen, key=len, reverse=True) if within(p, [x])), None)
        return frozen[live] + p[len(live):] if live else None
    try:
        for f in sorted(folders, key=lambda f: (not (closure.only(folders[f]) or folders[f].get("via")), os.path.exists(os.path.join(f, "pyvenv.cfg")), f)):
            frozen[f] = closure.freeze_tree(f, folders[f], store, {k: x for k, x in frozen.items() if os.path.isdir(x)})
        for p, sha in {**(kept.get("external") or {}), **(kept.get("modules") or {})}.items():
            if not moved(p):
                frozen[p] = closure.freeze_file(p, store, sha)
    except (closure.Moving, OSError) as e:
        raise Refused("CHANGED_WHILE_BUILDING", f"{e} changed while it was copied into the version; build again") from None
    links = kept.get("links") or {}
    reached = [x for x in links.values() if os.path.isabs(x)]
    for to, target in list(links.items()):
        if os.path.isabs(target) and moved(target):
            os.unlink(pkg / to)
            os.symlink(moved(target), pkg / to)
            links[to] = moved(target)
    rt, runs = m["runtime"], kept.get("runs") or {}
    if is_mcp(m):
        reached += [program_of(m) or "", *(os.path.normpath(os.path.join(rt.get("cwd") or "/", home(x))) for x in rt["command"][1:])]
    reached += [*(x for xs in (runs.get("env") or {}).values() for x in xs), *(runs.get("named") or {}).values(), *(kept.get("py") or []),
                *(f for f in folders if closure.only(folders[f]) == "code" or folders[f].get("via"))]  # sources an installed folder names, in the copy
    reached += [f for f in folders if any(within(f, [x]) or within(x, [f]) for x in reached if x)]
    by_path = sorted(k for k in frozen if not any(x and within(x, [k]) for x in reached))
    p = m.get("permissions") or {}
    projects = list(dict.fromkeys([*project_dirs(), *view_dirs()]))
    mine = ["/"] if session_of(p) else [*(os.path.realpath(home(r)) for r in p.get("roots", [])), *(kept.get("data") or [])]
    blocked = [k for k in by_path if within(k, mine)]
    need(not blocked, "CODE_IN_SHOWN_FOLDER", f"it reaches {', '.join(blocked[:5])} by its path, in "
         + ("your session, which it sees as it is" if session_of(p) else "a folder it writes or reads as data") + ": a version cannot keep it as it was tested",
         next_action="Put that code in the server's own folder (it is copied into the version), install it into an environment it runs from, or start the program by name and name it in permissions.programs.")
    return frozen, by_path


STORE_MAX = int(os.environ.get("OPENCODE_CAP_STORE_MAX_MB", str(32 << 10))) << 20  # what the copies of all versions may take together
UNUSED_FOR = 24 * 3600  # a copy nothing names is cleared away once nothing has used it for this long (a build that makes one names it within that)
KEPT_STATUS = ("tested", "retired", "active")  # versions to go back to: their copies stay as long as they do


def store_size(store: Path) -> int:
    """What the copies take: their bytes are all in blobs (trees hold links to them)."""
    try:
        return sum(e.stat(follow_symlinks=False).st_size for e in os.scandir(store / "blobs") if e.is_file(follow_symlinks=False))
    except FileNotFoundError:
        return 0


def store_named(store: Path, now: float) -> set[str]:
    """Every tree and file of the store that a version still names: in each registry that keeps its copies here (the account's and its projects'),
    whatever form the registry has, and the copies given to versions from before 0.2.5 whose version is still there. A version that never passed
    its tests and was built over a week ago keeps none: nothing can be started from it, and a new build makes them again."""
    named, prefix = set(), str(store).rstrip("/") + "/"

    def strings(x):
        if isinstance(x, str):
            if x.startswith(prefix):
                named.add("/".join(x[len(prefix):].split("/")[:2]))
        elif isinstance(x, dict):
            for k, y in x.items():
                if k == "versions" and isinstance(y, dict):
                    for v in y.values():
                        if not isinstance(v, dict) or v.get("status") in KEPT_STATUS or now - float(v.get("built") or now) < 7 * 86400 or v.get("status") is None:
                            strings(v)
                else:
                    strings(y)
        elif isinstance(x, list):
            for y in x:
                strings(y)
    account = store.parent.parent
    # every record that keeps its copies here, checked as every command checks its own (validated: the whole ledger, and the checkpoint against
    # it): one that is broken anywhere is not known to name nothing, so nothing is cleared (2026-12-15, review 40b, finding 12)
    for k in [account / KERNEL_DIR, *sorted(account.glob(f"projects/*/{KERNEL_DIR}"))]:
        try:
            r = validated(k)[0]
        except Refused as e:
            raise Refused(e.code, f"{e.message}; so it is not known which copies it names, and nothing was cleared away", invalid=True) from None
        strings(r or {})
    for note in (store / "versions").glob("*.json") if (store / "versions").is_dir() else ():
        n = read_json(note) or {}
        if n.get("dir") and os.path.isdir(n["dir"]):
            named.add(f"versions/{note.name}")
            strings(n.get("frozen") or {})
    return named


def store_gc(store: Path | None = None) -> dict:
    """Clears away the copies no version names (store_named) that nothing has used for UNUSED_FOR. Safe to stop at any point: a tree is first
    renamed out of the way (.gone-), and what was left half done is finished the next time."""
    store, now = store or store_root(), time.time()
    if not store.is_dir():
        return {"cleared": 0, "freed_mb": 0, "size_mb": 0}
    before = store_size(store)
    try:
        fd = _flock(store / "gc.lock", __import__("fcntl").LOCK_EX, 30)
    except TimeoutError:
        return {"cleared": 0, "freed_mb": 0, "size_mb": before >> 20, "busy": "a build is taking up copies; nothing was cleared"}
    try:
        named = store_named(store, now)
        cleared = 0
        for kind in ("trees", "versions", "blobs"):
            d = store / kind
            if not d.is_dir():
                continue
            for e in list(os.scandir(d)):
                rel = f"{kind}/{e.name}"
                try:
                    age = now - e.stat(follow_symlinks=False).st_mtime
                except FileNotFoundError:
                    continue
                if e.name.startswith(".gone-"):  # a clearing stopped half way
                    pass
                elif e.name.startswith(".") and (age > UNUSED_FOR or not _alive_maker(e.name)):  # what a stopped build left
                    pass
                elif e.name.startswith(".") or rel in named or age < UNUSED_FOR:
                    continue
                elif kind == "blobs" and e.stat(follow_symlinks=False).st_nlink > 1:  # a tree that is kept holds it
                    continue
                if e.is_dir(follow_symlinks=False):
                    gone = d / (e.name if e.name.startswith(".gone-") else f".gone-{e.name}")
                    if gone.name != e.name:
                        os.replace(e.path, gone)
                    closure._drop(gone)
                else:
                    os.unlink(e.path)
                cleared += 1
    finally:
        os.close(fd)
    return {"cleared": cleared, "freed_mb": max(0, before - store_size(store)) >> 20, "size_mb": store_size(store) >> 20}


# --- the source boundary (boundary.py) ---------------------------------------------------------------------------
# A build reads its project, the system and the kernel's own folders; anything else only after the person said yes to it by name, and then as a
# private copy taken under that yes (2026-12-15, review 39b, findings 1 to 4: an audit hook in this process saw neither git, nor native code, nor
# child processes, nor what changed between a check and an open; the manifest was read before it; a folder's place was taken for whose it is).
# Discovery, git and every copy run in a sandbox that holds only that (boundary.mounts): a path it does not hold does not exist there. What the
# search for what a capability uses finds outside it is recorded by its name (NEEDS) and asked about, all in one question; nothing there is opened,
# listed or looked at before the yes, and on a no nothing there was. A yes is recorded with the hash of a copy taken under it (cmd_record); each
# build copies again what it needs of it, and uses that copy, laid where it was copied from, only if it is the same (_build).
# What a sandbox shows is said in one place (mounts_of): a folder is shown with an empty folder over each project of its own below it (view), in
# the build, its lookups, its copies and git alike; and a runtime is no exception to any of it (system: review 40b, findings 2, 3 and 5).
BOUNDARY: dict | None = None  # inside a sandbox of a build: {"seen": [folders it holds], "hidden": [folders over which it has an empty one]}
READS: set = set()  # of NEEDS, what it names to read (permissions.read_roots)
UNFOUND: set = set()  # programs named by name alone that no place outside the boundary has (which_needs): no question
NEEDS: dict[str, list | dict | None] = {}  # {path: None, or the python modules it is wanted for} of what lies outside it and would be read
USER_SITE: str | None = None
SNAPSHOTS = "snapshots"  # under ROOT/kernel: the private copies a build reads of what lies outside its project, while it runs
ROUNDS = 8  # what a yes shows may lead further: each round is asked about by itself


class Needed(Exception):
    """What was found leads outside the boundary, and nothing more can be found before the person says it may be read."""


def in_bounds(p: str) -> bool:
    """Whether the sandbox holds `p`: the deepest of its folders that holds it is a shown one, not a hidden one. Outside a build: always."""
    if BOUNDARY is None:
        return True
    p, best, shown = os.path.normpath(p), -1, False
    for kind in ("hidden", "seen"):  # at the same depth a shown one (a snapshot) lies over a hidden one
        for x in BOUNDARY[kind]:
            if within(p, [x]) and len(x) >= best:
                best, shown = len(x), kind == "seen"
    return shown


def own_folder(p: str) -> bool:
    """The kernel's own folders: never asked about, never what a version uses outside itself."""
    return within(os.path.normpath(p), [os.path.normpath(str(x)) for x in (ROOT, CAPKIT, CAPKIT.parent, DRAFTS, f"{ROOT}-drafts", store_root())])


def may_read(p: str, ask: str | None = None) -> bool:
    """Whether a build may read `p` (it lies in its boundary). One that does not is recorded, by its name (`ask`: the name to ask about), unless
    it is the system's or the kernel's own, which nobody is asked about. Outside a build nothing is in the way."""
    if BOUNDARY is None or in_bounds(p):
        return True
    if not (system(os.path.normpath(p)) or own_folder(p)):
        NEEDS.setdefault(os.path.normpath(ask or p), None)
    return False


def need_site(site: str, names) -> None:
    """The person's own python packages, for the modules named: a selection of that folder, not all of it."""
    if site in NEEDS and NEEDS[site] is None:
        return
    NEEDS[site] = sorted({*(NEEDS.get(site) or []), *names})


def user_site() -> str:
    """Where python keeps the person's own packages (pip install --user), as python says it would, by its name alone: PYTHONUSERBASE's, else that of
    the account's home (HOMEDIR), whatever $HOME this process has: a capability is started by the systemd user manager with the account's own."""
    if USER_SITE:
        return USER_SITE
    import site
    import sysconfig
    if not os.environ.get("PYTHONUSERBASE") and HOMEDIR:
        try:
            return os.path.normpath(sysconfig.get_path("purelib", f"{os.name}_user", vars={"userbase": os.path.join(HOMEDIR, ".local")}))
        except (KeyError, ValueError):
            pass
    return os.path.normpath(site.getusersitepackages())


def install_by_name(p: str) -> str:
    """install_of, told by the path alone: the folder a program in a bin folder was installed in (~/.local/share/node-…/bin/node)."""
    folder = os.path.dirname(p)
    up = os.path.dirname(folder)
    return up if os.path.basename(folder) == "bin" and up not in (HOMEDIR, os.path.join(HOMEDIR, ".local")) and within(up, [HOMEDIR, "/opt", "/srv"]) else p


def reach_program(name: str, cwd: str = "/", interpreter: bool = False) -> str | None:
    """The program a command or permissions.programs names, where the boundary holds it; otherwise None, and what to ask about is recorded. One
    named by its path is asked about by that path (an interpreter with the folder it was installed in, which it needs); one named by its name, by
    each place the search path would look for it outside the boundary, names only. A link the boundary holds leads on, to where it leads."""
    named = home(name)
    if os.sep in named:
        p = os.path.normpath(os.path.join(cwd, named))
        real = os.path.realpath(p)
        if in_bounds(real):
            return p if os.path.isfile(real) and os.access(real, os.X_OK) else None
        may_read(install_by_name(real) if interpreter else real)
        return None
    found = shutil.which(named)
    if found and in_bounds(os.path.realpath(found)):
        return found
    # the places the search path looks before the first one the boundary holds that has it: which of them has it is told by the one who started
    # the build, by the name alone (lexists), as the search path itself would find it (which_needs); nothing there is opened
    before = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = os.path.normpath(d) if os.path.isabs(d) else ""
        if not d:
            continue
        if in_bounds(d) or system(d) or own_folder(d):
            if os.path.lexists(os.path.join(d, named)):
                break
        else:
            before.append(os.path.join(d, named))
    if before and named not in UNFOUND:
        NEEDS["which:" + named] = {"which": list(dict.fromkeys(before))}
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, named) if os.path.isabs(d) else ""
        if p and in_bounds(p) and os.path.islink(p) and not in_bounds(os.path.realpath(p)):
            may_read(install_by_name(os.path.realpath(p)) if interpreter else os.path.realpath(p))
    return None


def which_needs(needs: dict) -> dict:
    """Outside the sandbox: of a program named by its name alone, the first place on the search path that has it (by its name: a stat of that one
    path, as the search path does it), asked about by that path; one that none has is no question (its test fails, and says to name it)."""
    out = {}
    for k, x in needs.items():
        if isinstance(x, dict):
            hit = next((p for p in x.get("which") or [] if isinstance(p, str) and os.path.isabs(p) and os.path.lexists(p)), None)
            if hit:
                out.setdefault(os.path.normpath(hit), None)
        else:
            out[k] = x
    return out


def program_needs(m: dict) -> None:
    """What a declared server's command and folder name outside the boundary, asked about before anything of it is looked at (2026-12-14, eighth
    review, finding 5): its folder, its program (an interpreter with the folder it was installed in), the folder of each script it is given."""
    rt = m.get("runtime") or {}
    cmd = rt.get("command") if isinstance(rt.get("command"), list) else []
    if not cmd or not all(isinstance(x, str) and x for x in cmd):
        return
    cwd = os.path.normpath(home(rt.get("cwd") or "/"))
    if rt.get("cwd"):
        may_read(cwd, cwd)
    interp = bool(INTERPRETER.match(os.path.basename(cmd[0])))
    if reach_program(cmd[0], cwd, interp) is None and NEEDS:
        raise Needed
    waits = interp
    for x in cmd[1:]:
        if x in BY_NAME:
            break
        if x.startswith("-") and not (x.startswith("--") and "=" in x):
            continue
        p = os.path.normpath(os.path.join(cwd, home(x.split("=", 1)[1] if x.startswith("--") and "=" in x else x)))
        if not in_bounds(p) and not system(p) and (waits or p.endswith(CODE_SUFFIXES)):
            may_read(os.path.dirname(p), os.path.dirname(p))  # the folder its code belongs with is what would be copied
        elif not in_bounds(p) and p.endswith(closure.SETTINGS):
            may_read(p)
        waits = False
    if NEEDS:
        raise Needed


VIEWS: dict = {}  # {(folder, kept): the separate projects below it}: found once in a run of the kernel (view), and given to its sandboxes


def view(tops, keep=()) -> list[str]:
    """THE separate projects below these folders, which every sandbox that shows one of them shows as an empty folder (review 40b, findings 3 and
    5): one with its own repository (boundary.PROJECT_MARKS), wherever it lies below, whatever the folder above it says of it. Found in a sandbox
    that holds only these folders, by the names of the marks (boundary.nested): the only sandbox that shows them without it. `keep`: the draft,
    which is no other project, and the folders on the way to it. The one authority of what is a project's, for a build, for a version that runs
    and a declared server asked for its tools (closed_view), and for what a version is asked about (member) (2026-12-15, review 41b, finding 1).
    Inside a sandbox (where they are empty folders already) it is what the kernel found before it made the sandbox, never found again."""
    tops = sorted({os.path.normpath(str(x)) for x in tops if (BOUNDARY is not None or os.path.isdir(x) and not os.path.islink(x))})
    keep = tuple(sorted({os.path.normpath(str(x)) for x in keep}))
    want = [t for t in tops if (t, keep) not in VIEWS]
    if BOUNDARY is not None:  # inside: what the kernel told it; a folder it did not look below is shown to no sandbox of this one either
        return sorted({x for t in tops if (t, keep) in VIEWS for x in VIEWS[(t, keep)]})
    if want:
        r = _in_sandbox("_nested", {"tops": want, "keep": list(keep)}, _mounts(ro=want), env=None, timeout=3600, live=True)
        need(r.get("ok"), "BOUNDARY_FAILED", f"the projects below {', '.join(want)} could not be told apart: {(r.get('error') or {}).get('message')}")
        for t in want:
            VIEWS[(t, keep)] = list((r.get("below") or {}).get(t) or [])
    return sorted({x for t in tops for x in VIEWS[(t, keep)]})


def member(path: str, folders, projects=None) -> bool:
    """Whether `path` is of these folders (`folders`: the projects, and what else counts as the capability's own) and of no separate project below
    a project (view): one there is somebody else's, asked about by its own name, like a folder outside (2026-12-15, review 41b, finding 1)."""
    path = os.path.normpath(path)
    return within(path, folders) and not within(path, view(project_dirs() if projects is None else projects))


def mounts_of(*, own=(), ro=(), rw=(), hidden=(), snapshots=None, keep=()) -> tuple[list, dict]:
    """THE mounts of every sandbox of the build, git's too (boundary.mounts): the system and the kernel's own folders read-only, `own` read-only;
    `ro` read-only with an empty folder over each separate project below it (view: no sandbox shows such a folder otherwise); `rw`; an empty
    folder over each of `hidden`; the snapshots where they were copied from. (bwrap arguments, what the boundary holds)."""
    return _mounts(own=own, ro=ro, rw=rw, hidden=[*view(ro, keep), *hidden], snapshots=snapshots)


def _mounts(*, own=(), ro=(), rw=(), hidden=(), snapshots=None) -> tuple[list, dict]:
    usr = usr_view()
    empty = kdir() / "empty"
    kdir().mkdir(parents=True, exist_ok=True)
    if not empty.is_file() or empty.stat().st_size:
        atomic_write_bytes(empty, b"", 0o444)
    own = [str(CAPKIT.parent), *map(str, own)]
    shots = {to: x if isinstance(x, str) else x.get("copy", x) for to, x in (snapshots or {}).items()}
    bw = boundary.mounts(own=own, ro=[str(x) for x in ro], rw=[str(x) for x in rw], hidden=[str(x) for x in hidden], snapshots={k: x for k, x in shots.items() if isinstance(x, str)},
                         usr_hidden=usr["dirs"], usr_hidden_files=usr["files"], empty=str(empty), home=HOMEDIR)
    for to, x in sorted(shots.items()):
        if isinstance(x, dict) and "link" in x:  # a link the person said yes to stays a link: where it leads is asked about by its own name
            bw += ["--symlink", x["link"], to]
        elif isinstance(x, dict):  # nothing was there
            pass
    held = [*boundary.SYSTEM, "/proc", "/dev", *own, *map(str, ro), *map(str, rw), *shots]
    return bw, {"seen": held, "hidden": [*usr["dirs"], *map(str, hidden)], "usr": usr}


def sandbox(sub: str, req: dict, *, own=(), ro=(), rw=(), hidden=(), snapshots=None, keep=(), env: dict | None = None, timeout: float = 3600, pass_fds=()) -> dict:
    """`capctl <sub>` in a sandbox of the build (mounts_of); given `req` and what the boundary holds; its answer. What it is shown of a folder
    that may gain a child is served (viewed, as every version's sandbox is: review 43b, finding 1): a separate project below it, one the kernel
    found before (view) or one that comes while it runs, is an empty folder where the build looks; nothing of it is read. `keep`: the draft.
    `pass_fds`: descriptors of the host's the sandbox inherits (the publication authority: _git_sandbox)."""
    return _in_sandbox(sub, req, mounts_of(own=own, ro=ro, rw=rw, hidden=hidden, snapshots=snapshots, keep=keep), env=env, timeout=timeout, keep=keep, pass_fds=pass_fds)


def view_spec() -> dict:
    """What fence.py, and a sandbox of the build, need to serve a sandbox's shared folders (viewfs.viewed)."""
    return {"kernel": str(ROOT), "views": str(kdir() / "views"), "fixed": [str(CAPKIT.parent)]}


def run_viewed(inner: list[str], bw: list[str], *, keep=(), pass_fds=(), **kw) -> subprocess.CompletedProcess:
    """boundary.run with the shared folders of `bw` served (viewfs): the one way the kernel runs a sandbox of its own (a build, git)."""
    spec = view_spec()
    try:
        v, argv = viewfs.viewed([boundary.BWRAP, *bw], 1, base=spec["views"], kernel_root=spec["kernel"], keep=[str(k) for k in keep], fixed=spec["fixed"])
    except (viewfs.Refused, OSError) as e:
        raise Refused("BOUNDARY_UNSERVED", f"what the sandbox would see cannot be served: {e}") from None
    try:
        at = argv.index(boundary.BWRAP)
        # the view's own descriptors (viewfs: the enter socket, every held bind) and the caller's (the publication authority)
        return boundary.run(inner, argv[at + 1:], prefix=argv[:at], pass_fds=(*v.pass_fds(), *pass_fds), **kw)
    finally:
        v.close()


def _in_sandbox(sub: str, req: dict, made: tuple[list, dict], *, env: dict | None, timeout: float, keep=(), live: bool = False, pass_fds=()) -> dict:
    bw, held = made
    req = {**req, "boundary": {"seen": held["seen"], "hidden": held["hidden"]}, "usr": held["usr"], "user_site": user_site(),
           "views": [[t, list(k), x] for (t, k), x in sorted(VIEWS.items())]}
    env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": HOMEDIR, "LANG": "C.UTF-8", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", "OPENCODE_CAP_ROOT": str(ROOT),
           **{k: os.environ[k] for k in ("OPENCODE_CAP_DRAFTS", "OPENCODE_CAP_VIEW", "OPENCODE_CAP_EXTRA_READ_ROOTS", "OPENCODE_CAP_STORE_MAX_MB") if os.environ.get(k)}, **(env or {})}
    # live: the kernel's own look for the separate projects below (view), by the names of their marks, which must see them as they are
    r = (boundary.run if live else functools.partial(run_viewed, keep=keep))([*HOST_PYTHON, str(CAPKIT / "capctl.py"), sub], bw, env=env, stdin=json.dumps(req), timeout=timeout,
                                                                             pass_fds=tuple(pass_fds))
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise Refused("BOUNDARY_FAILED", f"the sandbox of the build ({sub}) gave no answer (rc {r.returncode}): {r.stderr.strip()[-1200:]}") from None


def entered(req: dict) -> None:
    """Inside a sandbox of the build: what it holds, as the one who made it said."""
    global BOUNDARY, _hidden, USER_SITE, UNFOUND
    BOUNDARY, _hidden, USER_SITE, UNFOUND = req["boundary"], req["usr"], req.get("user_site"), set(req.get("unfound") or [])
    VIEWS.update({(t, tuple(k)): list(x) for t, k, x in req.get("views") or []})
    NEEDS.clear()
    READS.clear()


def snapshot(root: str, select, into: Path) -> dict:
    """A private copy of what lies at `root` (of the person's python packages: the packages `select` names, with what they need), taken in a sandbox
    that holds only it and the copy: {hash, copy | link | absent, nested}. Only after the person's yes for it."""
    into.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(into.parent, 0o700)
    into.mkdir(mode=0o700)
    if os.path.islink(root):  # a link stays one: where it leads is another place, asked about by its name
        target = os.readlink(root)
        return {"hash": hashlib.sha256(f"link\0{target}".encode()).hexdigest(), "link": target, "nested": []}
    if select is None:
        rels, shown = None, [root]
    else:  # a selection: its sandbox shows only what is selected (and the one that selects, only the packages' records): nothing else is opened
        records = sorted(os.path.join(root, n) for n in os.listdir(root) if n.endswith((".dist-info", ".egg-info"))) if os.path.isdir(root) and not os.path.islink(root) else []
        r = sandbox("_select", {"root": root, "select": select}, ro=records) if records else {"ok": True, "rels": []}
        need(r.get("ok"), "SNAPSHOT_FAILED", f"what {root} holds for {', '.join(select)} could not be told: {(r.get('error') or {}).get('message')}")
        rels = r["rels"]
        shown = [os.path.join(root, x) for x in rels]
    # a part of a selection that is a project of its own (by the names of its marks) was not named by the person: shown as an empty folder
    apart = [x for x in shown if select is not None and os.path.isdir(x) and not os.path.islink(x) and boundary.marked(x)]
    r = sandbox("_snapshot", {"root": root, "into": str(into), "rels": rels, "budget": STORE_MAX}, ro=[x for x in shown if x not in apart], rw=[str(into)], hidden=apart)
    need(r.get("ok"), (r.get("error") or {}).get("code", "SNAPSHOT_FAILED"), f"{root} could not be copied: {(r.get('error') or {}).get('message')}")
    out = {"hash": r["hash"], "nested": r.get("nested") or [], "bytes": r.get("bytes", 0)}
    if not r.get("absent"):
        out["copy"] = str(into / "content")
    return out


class Snapshots:
    """The copies one build or record takes, each in a folder of its own under ROOT/snapshots (agents never see it), all gone when it ends."""

    def __init__(self):
        self.dir, self.n = kdir() / SNAPSHOTS / f".{os.getpid()}-{os.urandom(4).hex()}", 0

    def take(self, root: str, select=None) -> dict:
        self.n += 1
        return snapshot(root, select, self.dir / str(self.n))

    def drop(self, x: dict | None = None) -> None:
        d = Path(x["copy"]).parent if x and x.get("copy") else None if x else self.dir
        if d and d.exists():
            force_rmtree(d)


def approvals(c: dict) -> list[tuple[str, list | None, str]]:
    """(root, the modules a selection was for or None, the hash of the copy taken with the yes) of each yes. Records from before copies (stamps,
    or nothing) cover nothing: their paths are asked about again (2026-12-15, ninth review, finding 2)."""
    out = []
    for rec in c.get("sources_allowed") or []:
        for root, h in (rec.get("snapshots") or {}).items() if isinstance(rec.get("snapshots"), dict) else ():
            sel = (rec.get("select") or {}).get(root) if isinstance(rec.get("select"), dict) else None
            out.append((root, sorted(sel) if isinstance(sel, list) else None, h))
    return out


def site_selection(site: str, names) -> list[str]:
    """The parts of a folder of python packages that the packages of these modules are, with the packages they need (as their records say)."""
    import csv
    from importlib import metadata
    plain = lambda x: re.sub(r"[-_.]+", "-", x).lower()  # noqa: E731
    dists, tops = {}, {}
    for dist in metadata.distributions(path=[site]):
        if dist.metadata["Name"]:
            record = dist.read_text("RECORD")  # as written: dist.files leaves out what is not there, as in a copy without a project inside it
            listed = [row[0] for row in csv.reader(record.splitlines()) if row] if record else [str(f) for f in dist.files or []]
            top = {f.split("/", 1)[0] for f in listed if not f.startswith(("..", "/", "__pycache__")) and not f.endswith(".pth")}
            dists[plain(dist.metadata["Name"])] = (top, [plain(re.match(r"[\w.-]+", r).group()) for r in dist.requires or []])
            for x in top:
                tops.setdefault(x.split(".")[0], set()).add(plain(dist.metadata["Name"]))
    want, done = [d for n in names for d in tops.get(n, ())], set()
    while want:
        d = want.pop()
        if d in dists and d not in done:
            done.add(d)
            want += dists[d][1]
    return sorted({x for d in done for x in dists[d][0]})


def cmd__snapshot(a):
    """Inside its sandbox: the copy of one root (boundary.copy_root)."""
    req = json.loads(sys.stdin.read())
    entered(req)
    root, rels = req["root"], req.get("rels")
    try:
        out = boundary.copy_root(root, req["into"], rels, int(req.get("budget") or STORE_MAX), hidden=[x for x in BOUNDARY["hidden"] if within(x, [root])])
    except boundary.CopyFailed as e:  # nothing of it counts: no yes is recorded with it, no build uses it (review 40b, finding 4)
        raise Refused("SNAPSHOT_FAILED", f"{root} could not be copied whole: {e}", next_action="Free space where the kernel keeps its copies, then ask again.") from None
    except OverflowError:
        raise Refused("SNAPSHOT_TOO_LARGE", f"{root} holds more than copies may take ({STORE_MAX >> 20} MB)",
                      next_action="Name a smaller folder, or raise OPENCODE_CAP_STORE_MAX_MB for the kernel.") from None
    return {"ok": True, **out}


def cmd__select(a):
    """Inside its sandbox (the packages' records alone): the parts of a folder of python packages a selection is (site_selection)."""
    req = json.loads(sys.stdin.read())
    entered(req)
    return {"ok": True, "rels": site_selection(req["root"], req["select"])}


def cmd__nested(a):
    """Inside its sandbox: the separate projects below each project (boundary.nested)."""
    req = json.loads(sys.stdin.read())
    entered(req)
    below = {top: boundary.nested(top, req.get("keep") or []) for top in req["tops"]}
    return {"ok": True, "below": below, "nested": sorted({x for xs in below.values() for x in xs})}


def git_layout(d: Path) -> tuple[str, str] | None:
    """(git folder, work tree) of a draft's history: the kernel's (history/<id>) for a draft agents may write, else its own .git folder. A history
    that lies elsewhere (a .git file of a worktree or a submodule names it) is outside the boundary: such a draft's builds name no commit."""
    if apart(d):
        return str(ROOT / "history" / d.name), str(d)
    g = d / ".git"
    return (str(g), str(d)) if g.is_dir() and not g.is_symlink() else None


def git(git_dir: str, work_tree: str | None, *args: str, write: bool = False, init_in: str | None = None) -> subprocess.CompletedProcess:
    """git in a sandbox of the build (mounts_of: the work tree shown as every sandbox shows it, without the projects below it) that holds besides
    only its git folder, with no network, with nothing of a repository's own configuration that runs code (boundary.GIT_OFF), and only for a
    command that applies no filter or driver a repository selects (boundary.GIT_PLAIN): none of that depends on git's version."""
    try:
        tops, ro, rw, hidden, binds = boundary.git_mounts(git_dir, work_tree, write=write, parent_rw=init_in)
        argv = boundary.git_argv(*args)
    except ValueError as e:
        return subprocess.CompletedProcess(args, 128, "", str(e))
    bw, _ = mounts_of(own=ro, ro=tops, rw=rw, hidden=hidden, snapshots=binds)
    try:
        return run_viewed(argv, bw, env=boundary.git_env(git_dir, work_tree, HOMEDIR), cwd=work_tree or "/", timeout=600)
    except Refused as e:
        return subprocess.CompletedProcess(args, 128, "", e.message)


def commit_work_tree(git_dir: str, work_tree: str, message: str, publish: bool = True) -> dict:
    """The work tree as it is now, a commit on its HEAD: made in git's sandbox (git()'s mounts, the git folder writable) by boundary.commit, of
    git commands that apply no filter. {ok, commit, made, skipped} or {ok: False, error}. With publish=False the commit is STAGED: its objects
    are written and nothing else, the branch and the index (with what is staged in it) are as they were, and {head} says what it was made on;
    publish_commit then makes it the branch's (a build: after the ledger took its version, review 41b, finding 9)."""
    return _git_sandbox(git_dir, work_tree, {"work_tree": work_tree, "message": message, "publish": publish})


def publish_commit(git_dir: str, work_tree: str, commit: str, head: str, pre: dict | None = None, pre_blob: str | None = None) -> dict:
    """A recorded build's commit made the branch's, and the index its tree where the index is still `pre` (the preimage commit_work_tree took when
    it staged it, or the object `pre_blob` that holds it: what was staged since is kept), under git's index lock, a stop in between finished by
    the next git operation (boundary.publish_recorded, review 42b, finding 10; review 43b, finding 7). {ok, state: published | unpublished} or
    {ok: False}: nothing decided."""
    return _git_sandbox(git_dir, work_tree, {"work_tree": work_tree, "commit": commit, "head": head, "pre": pre, "pre_blob": pre_blob})


# --- A BUILD'S GIT COMMIT AND ITS LEDGER ENTRY: ONE DURABLE TRANSACTION (review 43b, findings 6 and 7) ---------------------------------------------
# 1. STAGED: the commit's objects, and the index's preimage as an object (pre_blob), written, each read back whole and synced with the folders that
#    name them (boundary.harden) before the commit is returned. Nothing names them yet: a stop here leaves objects nobody names.
# 2. THE DECISION: the version's ledger entry names the commit and its publication, pending: {state: "pending", head, pre} (git_publication). It is
#    the one commit point of both: before it the draft's branch and index are as they were, byte for byte; after it the publication is owed.
# 3. PUBLISHED: the branch moved and the index made (boundary.publish_recorded: its own journal makes the two one step), then the outcome recorded
#    by a second entry: "published", or "unpublished" (the branch moved meanwhile: for good, git_dirty).
# A stop between 2 and 3 leaves the entry pending: the next git operation of the kernel on that draft (settle_publication, before every build, so
# that a rebuild of the same bytes, `already_built`, cannot hide it) publishes it from what the entry names, or records that it is unpublished.
def owed(d: Path, reg: dict | None = None) -> list[tuple[str, str, dict]]:
    """(id, version, record) of every version built from the draft `d` whose publication is pending."""
    reg = reg if reg is not None else load()
    return [(cid, ver, v) for cid, c in sorted(reg["caps"].items()) if c.get("draft") and os.path.realpath(c["draft"]) == os.path.realpath(d)
            for ver, v in sorted(c["versions"].items(), key=lambda x: x[1].get("built") or 0)
            if (v.get("git_publication") or {}).get("state") == "pending" and v.get("git")]


def record_publication(cid: str, ver: str, commit: str, r: dict) -> dict:
    """What publishing a recorded version's commit decided (boundary.publish_recorded), recorded by its own entry; nothing where it decided nothing
    (the record stays pending, and says so). The record as it is after."""
    with locked():
        reg = load()
        v = (reg["caps"].get(cid) or {}).get("versions", {}).get(ver)
        if not v or v.get("git") != commit or (v.get("git_publication") or {}).get("state") != "pending":
            return (v or {}).get("git_publication") or {}
        if not r.get("ok") or r.get("state") not in ("published", "unpublished"):
            NOTES.append(f"{cid} {ver}: its commit {commit[:12]} is not published yet ({((r.get('error') or {}).get('message') or '')[:200]}); "
                         "the next build of the draft publishes it")
            return v["git_publication"]
        was = dict(v)
        v["git_publication"] = {"state": r["state"], **({"reason": r["reason"][:300]} if r.get("reason") else {})}
        if r["state"] == "unpublished":
            v["git_dirty"] = True
            NOTES.append(f"{cid} {ver}: the draft's branch was not moved to {commit[:12]} ({r.get('reason', '')[:200]})")
        try:
            save(reg, {"op": "git_" + r["state"], "id": cid, "version": ver, "git": commit})
        except Refused as e:  # not recorded: it stays owed, and the next build of the draft decides it again (from git, as it is then)
            NOTES.append(f"{cid} {ver}: what became of its commit {commit[:12]} is not recorded yet ({e.message[:200]})")
            return was["git_publication"]
        return v["git_publication"]


def settle_publication(d: Path) -> None:
    """Before anything else reads or writes the draft's history: a publication of a commit that a stop left half done (its journal in the git
    folder, or the kernel's index lock) finished (boundary.settle_publication); then every recorded version of the draft whose publication is
    still pending published, or recorded as unpublished (owed, record_publication)."""
    lay = git_layout(d) if has_history(d) else None
    if lay and os.path.isdir(lay[0]) and (any(os.path.exists(os.path.join(lay[0], x)) for x in (boundary.PUBLISH_JOURNAL, "index.lock"))
                                          or boundary.kernel_locks(lay[0])):  # a stopped kernel's git locks (HEAD.lock, a ref's) are removed too
        r = _git_sandbox(*lay, {"work_tree": lay[1], "settle": True})
        if not r.get("ok"):  # it stays owed: every publication below finds it unfinished, decides nothing and stays pending (review 44b, finding 7)
            NOTES.append(f"an interrupted publication of the draft's commit could not be finished: {(r.get('error') or {}).get('message', '')[:300]}")
    for cid, ver, v in owed(d) if lay and os.path.isdir(lay[0]) else ():
        p = v["git_publication"]
        _paused("git_recover")
        record_publication(cid, ver, v["git"], publish_commit(*lay, v["git"], p.get("head") or "", pre_blob=p.get("pre")))


def _git_sandbox(git_dir: str, work_tree: str, req: dict) -> dict:
    """git's sandbox (git_mounts, the git folder writable) running cmd__commit, given the repository's PUBLICATION AUTHORITY (review 44b, finding
    3): its lock file opened here, on the host, outside every view (boundary.publication_authority), and inherited by the sandbox, which locks
    that descriptor (boundary._PublishLock). Every sandbox and every kernel that publishes to the repository, whatever view it sees it through,
    meets that one lock; none takes over an index lock of the kernel's without holding it."""
    try:
        tops, ro, rw, hidden, binds = boundary.git_mounts(git_dir, work_tree, write=True)
        authority = boundary.publication_authority(git_dir)
    except (ValueError, OSError) as e:
        return {"ok": False, "error": {"code": "GIT_FAILED", "message": f"the repository's publication lock cannot be opened: {e}" if isinstance(e, OSError) else str(e)}}
    try:
        return sandbox("_commit", req, own=ro, ro=tops, rw=rw, hidden=hidden, snapshots=binds, timeout=900, pass_fds=(authority,),
                       env={**boundary.git_env(git_dir, work_tree, HOMEDIR), boundary.AUTHORITY_ENV: str(authority)})
    finally:
        os.close(authority)  # a sandbox stopped while it held the lock frees it here


def cmd__commit(a):
    """Inside git's sandbox: boundary.commit (staged where publish is false), or boundary.published of a staged one."""
    req = json.loads(sys.stdin.read())
    entered(req)
    try:
        if req.get("settle"):
            return {"ok": True, "settled": boundary.settle_publication(req["work_tree"])}
        if "commit" in req:
            return {"ok": True, **boundary.publish_recorded(req["work_tree"], req["commit"], req["head"], req.get("pre"), req.get("pre_blob"))}
        return {"ok": True, **boundary.commit(req["work_tree"], req["message"], req.get("publish", True))}
    except (boundary.GitFailed, ValueError, OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": {"code": "GIT_FAILED", "message": str(e)}}


def tracked(project: str, paths) -> set[str]:
    """Which of these the project's git has (its own .git folder; read in the sandbox git runs in)."""
    g = Path(project) / ".git"
    if not paths or not g.is_dir() or g.is_symlink():
        return set()
    r = git(str(g), project, "ls-files", "-z", "--", *(os.path.relpath(p, project) for p in paths))
    return {os.path.normpath(os.path.join(project, x)) for x in r.stdout.split("\0") if x} if r.returncode == 0 else set()

def read_snapshot(roots: list[str]) -> tuple[dict, list, list]:
    """What a version reads, as it is now: ({path: folder_print "whole" | {"sha256"}}, the ones not there, what cannot be copied). Everything in a
    folder is part of it, hidden files and empty folders too (seventh review, finding 10). A link in it must lead to what the version reads as
    copies too: one that leads elsewhere would read that live (seventh review, finding 5)."""
    out, absent, skipped = {}, [], []
    for r in roots:
        if not os.path.lexists(r):
            absent.append(r)
            continue
        if os.path.isdir(r):
            for d, subs, names in os.walk(r):
                for n in [*subs, *names]:
                    p = os.path.join(d, n)
                    info = os.lstat(p)
                    if stat.S_ISLNK(info.st_mode):
                        to = os.path.realpath(p)
                        need(within(to, roots), "READ_LINK_OUTSIDE", f"{p} leads to {to}, which it does not read as a copy: it would read that as it is at each call",
                             next_action=f"Name {to} in permissions.read_roots too, or take the link out of {r}.")
                    elif not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                        skipped.append(p)  # a socket, a pipe, a device: nothing to copy
            out[r] = closure.folder_print(r, "whole")
        else:
            out[r] = {"sha256": closure.sha_file(r)}
    return out, absent, skipped


def copies_size(kept: dict) -> int:
    """At most what copies of these take: all their bytes (what is in the store already costs nothing, so it is less)."""
    n = 0
    listed = {**{f: closure.only(x) if isinstance(x, dict) else "" for f, x in (kept.get("folders") or {}).items()},
              **{x: "whole" for x in kept.get("reads") or [] if os.path.isdir(x)}}  # a read snapshot is all of it (2026-12-14, eighth review, finding 8)
    for f, kind in listed.items():
        n += sum(info.st_size for _, p, info in closure._listed(f, kind) if stat.S_ISREG(info.st_mode))
    for p in [*{**(kept.get("external") or {}), **(kept.get("modules") or {})}, *(x for x in kept.get("reads") or [] if not os.path.isdir(x))]:
        try:
            n += os.path.getsize(p)
        except OSError:
            pass
    return n + (1 << 20)  # what pyvenv.cfg and the like become when they name the copies


def _flock(path: Path, how: int, wait: float):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > end:
                os.close(fd)
                raise TimeoutError(str(path))
            time.sleep(0.05)


class copies_in_use:
    """While a build (or a migration) makes copies and until its version names them: (1) the space they may take is set aside, so that no two
    builds together go over STORE_MAX, and copying stops at that (closure.BUDGET); (2) the store is held shared, so that store_gc, which holds it
    alone, never clears a copy that is being taken up (2026-12-14, sixth review, findings 8 and 9). A reservation of a process that is gone counts
    for nothing."""

    def __init__(self, want: int):
        self.want, self.fd, self.note = want, None, None

    def __enter__(self):
        store = store_root()
        want = self.want
        for attempt in (0, 1):
            fd = _flock(store / "space.lock", __import__("fcntl").LOCK_EX, 60)
            try:
                held = 0
                for r in (store / "reserved").glob("*.json") if (store / "reserved").is_dir() else ():
                    x = read_json(r, None) or {}
                    if _stat(str(x.get("pid"))) and _stat(str(x.get("pid")))[1] == x.get("start"):
                        held += int(x.get("bytes") or 0)
                    else:
                        r.unlink(missing_ok=True)
                size = store_size(store)
                if size + held + want <= STORE_MAX:
                    self.note = store / "reserved" / f"{os.getpid()}-{os.urandom(4).hex()}.json"
                    atomic_write_json(self.note, {"pid": os.getpid(), "start": _stat(os.getpid())[1], "bytes": want})
                    break
            finally:
                os.close(fd)
            if attempt == 0:
                store_gc(store)
        else:
            raise Refused("STORE_FULL", f"copies of what it uses take up to {want >> 20} MB; the store holds {size >> 20} MB and {held >> 20} MB are set aside for "
                          f"builds under way, of the {STORE_MAX >> 20} MB copies may take, and what is there belongs to versions that are kept",
                          next_action="Let go of versions no longer needed, or raise OPENCODE_CAP_STORE_MAX_MB for the kernel.")
        self.fd = _flock(store / "gc.lock", __import__("fcntl").LOCK_SH, 600)
        closure.BUDGET[:] = [want]
        return self

    def __exit__(self, *exc):
        closure.BUDGET[:] = []
        if self.fd is not None:
            os.close(self.fd)
        if self.note:
            self.note.unlink(missing_ok=True)
        return False


def _alive_maker(name: str) -> bool:
    """Whether the process that is making this piece (.<pid>.<x> or .<tree>.<pid>.<x>) still runs."""
    parts = name.split(".")
    pid = next((p for p in reversed(parts[:-1]) if p.isdigit()), None)
    return bool(pid and _stat(pid))


def cmd_gc(a):
    """Clears away copies no version names."""
    return {"ok": True, **store_gc()}


def keep_code(m: dict, pkg: Path) -> dict:
    """Copies the code a declared server runs into the version (closure.py) and says how it is started from there:
    {runs: {map, cwd, env, shown}, external, folders, data, code, links}."""
    rt, projects = m["runtime"], project_dirs()
    cwd = os.path.realpath(rt["cwd"])
    named, env, script = named_files(m), environment(m), script_of(m)
    if script and not script.endswith(CODE_SUFFIXES):
        name = os.path.basename(rt["command"][0])
        SPOKEN[script] = "python" if name.startswith("python") else "js" if re.match(r"node|bun|deno", name) else "other"
    live, folders, starts = [], {}, []
    # what would be copied is the folder its code belongs with (top_of): that is what the person is asked about (program_needs asked first)
    asked = len(NEEDS)  # what it reads (read_roots) is asked about already, in the same question
    for x in dict.fromkeys([*(top_of(p, projects) for p in [cwd, *named]), *([env] if env else [])]):
        may_read(x, x)
    if len(NEEDS) > asked:  # its code lies outside: nothing further is found before the yes
        raise Needed

    def whole(x: str, what: str) -> dict:
        """All of a folder it reads its code from, as it is now, whatever its files are called: a program may take any of them for instructions
        (2026-12-14, fifth review: a .csv beside it, left where it was, ran as code under an old yes)."""
        size = [os.path.getsize(p) for _, p, info in closure._listed(x) if stat.S_ISREG(info.st_mode)]
        need(len(size) <= closure.MOST_FILES and sum(size) <= closure.MOST_BYTES, "CLOSURE_TOO_WIDE", f"{x} ({what}) holds more than a version can keep a copy of "
             f"({len(size)} files, {sum(size) >> 20} MB; at most {closure.MOST_FILES} and {closure.MOST_BYTES >> 20} MB)",
             next_action="Install it as a package rather than in place, or read the large files from a folder named in permissions.read_roots, which the person approves.")
        return {**closure.folder_print(x), "via": what}

    def installed(folder: str) -> None:
        if folder in folders or system(folder) or not may_read(folder, folder):
            return
        folders[folder] = closure.folder_print(folder)
        for x in closure.leads_out(folder, lambda x: os.path.isdir(x) or not in_bounds(x)):
            if x not in folders and not (system(x) or within(x, folders)) and may_read(x, x):
                folders[x] = whole(x, "the sources an installed package of it points at")
    if env:
        installed(env)
    for p in named:
        with open(p, "rb") as f:
            text = p == script or f.read(2) == b"#!" or p.endswith((*CODE_SUFFIXES, *closure.SETTINGS))
        if closure.environment_of(p):
            installed(closure.environment_of(p))
        elif text or within(p, projects):
            starts.append(p)
        else:
            live.append(p)  # somebody's compiled program: where it is, with the libraries beside it
    by_name = interpreted(m) and (bool(BY_NAME & set(rt["command"][1:])) or not (starts or folders.keys() - {env}))
    tops, bases, code, links, held = [], [], {}, {}, {}
    for start, must in [*((p, True) for p in starts), *([(cwd, by_name)] if by_name or within(cwd, projects) else [])]:
        if within(start, bases):
            continue
        top = top_of(start, projects)
        try:
            base, seen = closure.widest(start if os.path.isdir(start) else os.path.dirname(start), top, named)
        except closure.TooMuch:
            need(not must, "CLOSURE_TOO_WIDE", f"the code around {start} is too much to keep in a version (over {closure.MOST_FILES} files)",
                 next_action="Give the server a folder of its own, and name that as mcp.cwd.")
            continue
        if top not in tops:
            tops.append(top)
        into = Path(RUNTIME_DIR) / "code" / str(tops.index(top))
        bases.append(base)
        at = into / os.path.relpath(base, top)
        for rel, source in seen["files"].items():
            to = os.path.normpath(at / rel)
            try:
                code[to] = closure.copy(source, pkg / to)
            except (closure.Moving, OSError) as e:
                raise Refused("CHANGED_WHILE_BUILDING", f"{source} changed while it was copied ({type(e).__name__}); build again") from None
            held[source] = to
            if source in SPOKEN:
                SPOKEN[str(pkg / to)] = SPOKEN[source]
        links.update({os.path.normpath(at / rel): target for rel, target in seen["links"].items()})
        for x in seen["folders"]:
            installed(x)
        above = Path(top)
        for part in ("", *Path(os.path.relpath(base, top)).parts) if base != top else ():  # what lies on the way down: installed packages are looked for upwards
            above = above / part
            if str(above) == base:
                break
            for e in os.scandir(above):
                to = os.path.normpath(into / os.path.relpath(e.path, top))
                if e.is_dir() and closure.installed(e.path, e.name):
                    installed(e.path)
                    links[to] = e.path
                elif e.is_file() and not closure.is_code(e.name, e.stat().st_mode):
                    links[to] = os.path.realpath(e.path)
    for to, target in links.items():
        (pkg / to).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, pkg / to)

    def inside(p: str) -> str | None:
        base = next((b for b in bases if within(p, [b])), None)
        top = next((x for x in tops if within(p, [x])), None)
        return os.path.normpath(Path(RUNTIME_DIR) / "code" / str(tops.index(top)) / os.path.relpath(p, top)) if base and top else None
    at = lambda x: os.path.realpath(os.path.join(rt["cwd"], home(x)))  # noqa: E731
    given, run_env = {k: str(x) for k, x in (rt.get("env") or {}).items()}, {}
    for k in PATH_LISTS:
        if given.get(k):
            run_env[k] = []
            for x in filter(None, given[k].split(os.pathsep)):
                p = at(x)
                if not inside(p) and not (system(p) or within(p, folders)) and may_read(p, p) and os.path.isdir(p):
                    folders[p] = whole(p, f"what {k} names")
                run_env[k].append(inside(p) or p)
    runs = {"map": {p: held[p] for p in named if p in held}, "env": run_env, "shown": [*tops, *([cwd] if not within(cwd, tops) else [])]}
    start_in = next((x for x in tops if within(cwd, [x])), None)
    if start_in:
        runs["cwd"] = os.path.normpath(Path(RUNTIME_DIR) / "code" / str(tops.index(start_in)) / os.path.relpath(cwd, start_in))
        os.makedirs(pkg / runs["cwd"], exist_ok=True)
    words = {w for x in [*(x for x in rt["command"][1:] if at(x) not in held), *(x for k, x in given.items() if k not in PATH_LISTS)] for w in re.split(r"[\s=:,;]+", x) if home(w).startswith("/")}
    spelled = {}
    by_names, writes = set(), [*(os.path.realpath(home(r)) for r in (m.get("permissions") or {}).get("roots", []))]
    live += used_outside(pkg / RUNTIME_DIR / "code", own=folders, bases=[], texts=words, suffixes=CODE_SUFFIXES, spelled=spelled, by_name=by_names, named=programs_named(m), writes=writes)
    if by_names:
        runs["path"] = sorted({os.path.dirname(x) for x in by_names})
        runs["named"] = {os.path.basename(x): os.path.realpath(x) for x in sorted(by_names)}
        runs_shown = sorted(by_names)
    else:
        runs_shown = []
    # What it reads beside its code is kept with it as it is now, whatever it is called: no name or extension says a program will not run it.
    as_code = False
    for source in held:
        if source.endswith(CODE_SUFFIXES) or source in SPOKEN or open(source, "rb").read(2) == b"#!":
            text = Path(source).read_text(encoding="utf-8", errors="replace")
            as_code = as_code or runs_texts(Path(source), text)
            live += [p for p in instructions(Path(source), text, [os.path.dirname(source), cwd, *tops]) if p not in held and not within(p, [*folders, *writes])]
    runs["spelled"] = sorted({*runs_shown, *(y for x in live for y in spelled.get(x, ()))})
    live += [at(x) for x in rt["command"][1:] if os.path.isfile(at(x)) and at(x) not in held and not (system(at(x)) or within(at(x), [*folders, *writes]))]
    live += [x for x in links.values() if os.path.isabs(x) and os.path.isfile(x) and not within(x, [*writes, *folders]) and not system(x)]
    for x in sorted({x for x in links.values() if os.path.isabs(x) and os.path.isdir(x) and x not in folders and not within(x, writes) and not system(x)}):
        folders[x] = whole(x, "a folder beside its code")
    data = []
    packages, modules = user_packages([p for p in held if p.endswith(".py") or SPOKEN.get(p) == "python"], next((b for a, b in zip(rt["command"], rt["command"][1:]) if a == "-m"), None),
                                      found=list(folders)) if interpreted(m) and not env and "python" in os.path.basename(rt["command"][0]) else ([], [])
    folders.update({p: closure.folder_print(p) for p in packages})
    if as_code:
        runs["texts"] = True
        unbound = read_roots_of(m)
        need(not unbound, "CODE_INPUTS_UNBOUND", f"its code runs texts as code, and it would read them from {', '.join(unbound)} as they are then: no version can stand for that",
             next_action="Take the files it runs into the server's folder (they become part of the version), or read them from a folder in permissions.roots, which the user is told it runs code from.")
    return {"runs": runs, "external": file_hashes(sorted(set(live))), "modules": file_hashes(modules), "folders": folders, "data": data, "code": code, "links": links,
            "sources": {p: code[to] for p, to in held.items()}, **({"py": sorted([*packages, *modules])} if packages or modules else {})}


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


def beyond_agent(escalations) -> bool:
    """Whether a yes gives a version more than the agent has: the network, a secret, folders outside the project, another profile, the session."""
    return any(not (e == "code-exec" or e.startswith(("programs:", "mcp-program:", "interpreter:"))) for e in escalations)


def acts_beyond(escalations) -> bool:
    """Whether a yes lets a version act where an agent cannot: the network, a secret, another profile, the session. Writing or reading a folder
    outside the project is what an agent's own tools do too."""
    return any(not (e == "code-exec" or e.startswith(("programs:", "mcp-program:", "interpreter:", "roots:", "reads:"))) for e in escalations)


SEES = 2  # what a version of this kernel sees: one allowed more than an agent has sees of what agents can change only copies made at its build


def held_apart(cid: str, v: dict | None, escalations=None, places: "Places | None" = None) -> bool:
    """Whether a version sees nothing agents can change after the person's yes: it was allowed more than an agent has, outside the person's
    session (one in the session sees all of it as it is, and the question says so). It writes only its own state folder, and of what it reads
    besides it has copies made when it was built (permissions.read_roots): what it was asked about is what it acts on (2026-12-14, sixth review,
    findings 5 and 7)."""
    if not v or first_party(cid, v) or session_of(v["manifest"].get("permissions") or {}):
        return False  # a version from before 0.2.7 is held apart too, with no copies: it runs, and sees nothing an agent can change (legacy_view)
    return beyond_agent(tier_of(cid, v, places)["escalations"] if escalations is None else escalations)


def shared_writes(cid: str, v: dict | None, asked: bool, places: "Places | None" = None) -> None:
    """Where every version starts (launch_argv): one allowed more than an agent has (held_apart) that would write a folder agents write too does not
    start, whenever it was built (2026-12-15, ninth review, finding 3: a version from before the build refused this still had the project bound
    live, writable, beside its network; an instruction an agent left there after the yes would act with what was allowed). Its next build says
    what to change, and the person is asked about that version."""
    if not asked or not v:
        return
    own = os.path.realpath(ROOT / "work" / cid)
    pl = places or Places(v["manifest"], v)
    writes = [r for r in pl.roots if not within(r, [own])]
    acts = [e for e in tier_of(cid, v, pl)["escalations"] if acts_beyond([e])]
    need(not (writes and acts), "PRIVILEGED_SHARED_WRITES",
         f"{cid} {v['manifest'].get('version')} may do more than an agent ({', '.join(acts)}) and would write {', '.join(writes)}, where agents write too: "
         "what lies there after the person's yes would act with what they allowed, so it does not start",
         next_action=f"Build it again writing only its own folder ({own}) or $OPENCODE_CAP_STATE; the person is asked about the new version.")


def legacy_view(cid: str, v: dict) -> str | None:
    """What to say of a version that was allowed more than an agent has when versions still saw the live project (before 0.2.7): it goes on as it
    was allowed (2026-12-14, seventh review, finding 9: such versions were withheld on the upgrade), and the next one is built to see copies."""
    if v.get("sees") == SEES or first_party(cid, v) or session_of(v["manifest"].get("permissions") or {}) or not beyond_agent(tier_of(cid, v)["escalations"]):
        return None
    return ("allowed before 0.2.7, when versions saw the project as it is: it goes on running, but sees nothing of your projects, which an agent "
            "could change after the yes (2026-12-14, eighth review, finding 2). A version built now reads copies, made at its build, of the folders "
            "named in permissions.read_roots, and is asked about again")


def tier(m: dict, code: list[str] | None = None, *, first: bool = False, external=(), shown=(), texts=False, places: "Places | None" = None,
         version: dict | None = None) -> dict:
    """auto: the capability may be created, tested and activated without asking a person; otherwise the escalations
    must be approved (capability_escalate, which the host asks the user for). `first`: the maintainer's own (first_party). `places`: the one
    resolution of the places it names (the rights gate's: what is compared is what is granted); a build's classification makes its own."""
    p = m.get("permissions") or {}
    pl = places or Places(m, version)
    roots = list(pl.roots)
    projects = pl.projects
    own = [*projects, os.path.realpath(ROOT / "work" / str(m.get("id"))), *(map(os.path.realpath, DEFAULT_ROOTS) if first else [])]
    outside = [r for r in roots if not member(r, own, projects)]  # a folder in a separate project below the project is not the project's (view)
    asks = [ask(k) for k, v in AUTO.items() if p.get(k, v) != v] + ([ask("roots", outside)] if outside else [])
    reads = [r for r in pl.reads if not member(r, own, projects)]
    if reads and not first:
        asks.append(ask("reads", reads))
    if p.get("profile", "generated") != "generated" and not first:
        asks.append(ask("profile", [p["profile"]]))
    if secret_names(p):
        asks.append(ask("secrets", secret_names(p)))
    if (code or texts) and not first:
        asks.append(ask("code-exec"))
    shown = [x for x in shown if not member(x, projects, projects)]
    if shown and not first:
        asks.append(ask("reads", shown))
        reads = [*reads, *shown]
    beyond = sorted(x for x in external if not member(x, projects, projects))
    if beyond and not first:
        asks.append(ask("programs", beyond))
    # the interpreters it starts that are installed outside the system: asked about by where they are installed, whatever their name (review
    # 47b, finding 1); the one decision every start is granted by (program_decision)
    # (inside a build's sandbox the kernel's search path is not there: the build's tier is given them outside it, with_program_asks)
    runs_on = [] if first or BOUNDARY is not None else program_asks(m, version, pl)
    asks += runs_on
    if is_mcp(m) and not first:
        # a project's own program may run for the project, as a server of the project's configuration does (fenced); the
        # interpreter in front of it is no program of anybody's. Anything else is a person's to allow.
        if foreign_files(m, projects, pl) or not any(member(f, projects, projects) for f in named_files(m, pl)):  # python3 -c …, python3 -m …: no file of the project
            asks.append(ask("mcp-program", [" ".join(m["runtime"]["command"])[:200]]))
    esc = [shown_ask(x) for x in asks]
    out = {"tier": "auto" if not esc else "escalated", "escalations": esc, "asks": asks}
    means = [*(["starts programs in your session, outside the sandbox; they can do what you can, and run as they are on the disk when they start, not as they were tested"]
               if p.get("units") or p.get("gui") or p.get("profile", "generated") != "generated" else []),
             *([f"reads: {', '.join(reads)}"] if reads else []), *([f"uses programs outside the project, and sees their folders: {', '.join(beyond)}"] if beyond else []),
             *([f"runs on an interpreter installed outside the system, and sees the folder it is installed in, as it is: {', '.join(a['names'][0] for a in runs_on)}"] if runs_on else [])]
    if session_of(p) and not first:
        means.append("sees your whole session as it is, your projects and files included: what an agent changes there after your yes, it acts on with what you allow it")
    elif beyond_agent(esc) and not first:
        every = read_roots_of(m, places=pl)
        means.append(f"reads only copies, made when it was built, of: {', '.join(every)}" if every else "reads none of your files")
        means.append("what an agent changes after your yes reaches it only with a new version and a new yes" + (". It writes only folders of its own" if acts_beyond(esc) else ""))
    for name, why in secret_purposes(p).items():
        means.append(f"keyring entry {name}: {why or 'it does not say what for'}")
    if texts and not first:
        means.append("runs texts it reads as code: all it reads beside its code is kept in this version, whatever it is called; what it finds in the folders it may write is run as it is then")
    if means:
        out["means"] = means
    if code:
        out["code_exec_findings"] = code[:20]
    return out


def tier_of(cid: str, v: dict, places: "Places | None" = None) -> dict:
    """A version classified with today's checks (`places`: as tier)."""
    return tier(v["manifest"], code_findings(Path(v["dir"])), first=first_party(cid, v), external=v.get("external") or (), shown=v.get("origin") or (),
                texts=bool((v.get("runs") or {}).get("texts")), places=places, version=v)


def requirements(cid: str, v: dict, places: "Places | None" = None) -> dict:
    """THE approval requirements of a version as they are NOW: what a person has to have said yes to (`asks`, typed; `escalations` to read; `means`)
    for it to be tested, started, activated or served, and what the person is asked about (capability_escalate: capctl requirements). One answer
    for every one of them (review 48b, finding 2): its build's classification made again with today's checks and today's places, the programs it
    starts decided where they are now (program_decision). An interpreter that moved (an OpenCode update puts release B's toolchain where release
    A's was on the search path) is asked about where it is now, in place of where it was: never both, and never as its build found it. A yes
    is compared with these exactly (approved). The tier the build recorded (v["tier"]) is what was found then: nothing is decided by it."""
    return tier_of(cid, v, places)


def before_approval(t: dict, v: dict, places: "Places | None" = None) -> list[dict]:
    """What of a version's requirements (`t`: requirements) has to be allowed before anything of it runs, a test included. Code that starts
    programs, and a program that is the system's, stay in the closed sandbox: no network, nothing to see but the project, nothing to write but its roots."""
    foreign = foreign_files(v["manifest"], places=places)
    return [a for a in asks_of(t, v) if a.get("kind") != "code-exec" and not (a.get("kind") == "mcp-program" and not foreign)]


def read_roots_of(m: dict, first: bool = False, places: "Places | None" = None) -> list[str]:
    """Folders a capability takes inputs from besides its project and its roots: what it names itself, which the person was asked about, and for the
    maintainer's own the folders the agent's other tools fill. Those hold what every project's sessions made, so nobody else gets them unasked."""
    try:
        extra = json.loads(os.environ.get("OPENCODE_CAP_EXTRA_READ_ROOTS") or "[]")
    except ValueError:
        extra = []
    own = (m.get("permissions") or {}).get("read_roots", [])
    seen, out = set(), []
    for r in (DEFAULT_READ_ROOTS + list(extra) if first else []) + [x for x in own if isinstance(x, str)]:
        real = (places.real(r) if places else os.path.realpath(home(r))) if isinstance(r, str) else ""
        if os.path.isabs(real) and real not in seen:
            seen.add(real)
            out.append(real)
    return out


# --- sandbox -----------------------------------------------------------------------------------------------------
def install_of(program: str, real: str | None = None) -> str | None:
    """The folder an interpreter outside the system was installed in (~/.local/share/uv/python/…, a node's, bun's). `real`: what the name was
    resolved to once already (Places): never resolved again."""
    real = os.path.realpath(program) if real is None else real
    if system(real):
        return None
    folder = os.path.dirname(real)
    up = os.path.dirname(folder)
    return up if os.path.basename(folder) == "bin" and up not in (HOMEDIR, os.path.join(HOMEDIR, ".local")) and within(up, [HOMEDIR, "/opt", "/srv"]) else real


def installed_at(program: str, real: str | None = None) -> str:
    """What has to be there for a program to run: the folder it is installed in, else the one it lies in; alone where that is a folder for
    everything (the home, ~/bin, ~/.local/bin, ~/Documents). `real`: as install_of."""
    up, beside = install_of(program, real), os.path.dirname(program)
    if up and os.path.isdir(up):
        return up
    return program if within(HOMEDIR, [beside]) or os.path.dirname(beside) in (HOMEDIR, os.path.join(HOMEDIR, ".local")) else beside


def packages_now(m: dict, pkg: Path | None) -> list[str]:
    """The user's own packages for what no record names them of: a version from before they were recorded, or a declared server that is asked for
    its tools before there is a version of it. (Found by the rights gate, for the start it decides: Grant.packages.)"""
    rt = m["runtime"]
    if not is_mcp(m):
        if pkg is None or not rt.get("command"):
            return []
        own = pkg / RUNTIME_DIR / "capkit"  # the shared library as that version carries it
        return sum(user_packages([p for p in pkg.rglob("*.py") if p.relative_to(pkg).parts[0] != RUNTIME_DIR], kit=own if own.is_dir() else CAPKIT), []) if rt["command"][0] == "python3" else []
    if "python" not in os.path.basename(rt["command"][0]):
        return []
    cwd, module = home(rt.get("cwd") or HOMEDIR), next((b for a, b in zip(rt["command"], rt["command"][1:]) if a == "-m"), None)
    queue = [os.path.join(cwd, x) for x in rt["command"][1:] if x.endswith(".py")]
    if module:
        at = Path(cwd, *module.split("."))
        queue += [str(at) + ".py", *map(str, at.glob("*.py"))]
    # read on the kernel's side, before any question (a declared server asked for its tools): only what is its project's (member: no file of a
    # separate project below it, no file elsewhere), each opened from / with no link followed (2026-12-15, review 41b, findings 1 and 3)
    projects, texts = list(dict.fromkeys([*project_dirs(), *view_dirs()])), {}
    while queue and len(texts) < 2000:
        f = os.path.normpath(queue.pop())
        if f in texts or not member(os.path.realpath(f), projects, projects):
            continue
        try:
            texts[f] = boundary.read_nofollow(os.path.realpath(os.path.dirname(f)) + os.sep + os.path.basename(f)).decode("utf-8", "replace")
        except OSError:
            continue
        queue += [x for x in imports(Path(f), texts[f]) if x.endswith(".py")]
    return sum(user_packages(list(texts), module, texts=texts), [])


def git_homes(projects: list[str]) -> dict[str, str]:
    """Where the history of a project lies that is a worktree: in another folder, and its all the same ({project: that folder}). Found by the
    rights gate (Places), never by what makes the command. Only where the repository itself names this very worktree back (git's own record
    of it, <common>/worktrees/<name>/gitdir, is this project's .git): a .git file says what anybody wrote there, and an agent that rewrote it
    to name another repository's history ("gitdir: /other/.git/worktrees/x") would have had that repository shown to every capability of
    the project (review 46b, finding 1, the same class: a place shown that no gate decided). A history named elsewhere that is not such a
    worktree's is not shown: git in the sandbox does without it."""
    out = {}
    for d in projects:
        own = os.path.join(os.path.realpath(d), ".git")
        try:  # a .git that is a link (to another project's file) is not followed: boundary.read_nofollow
            said = boundary.read_nofollow(own).decode(errors="replace")
        except OSError:
            continue
        if not said.startswith("gitdir: "):
            continue
        git = Path(os.path.realpath(os.path.join(d, said[8:].strip())))
        if git.parent.name != "worktrees":
            continue
        common = git.parent.parent
        try:
            back = boundary.read_nofollow(os.path.realpath(git) + os.sep + "gitdir").decode(errors="replace").strip()
        except OSError:
            continue
        if os.path.realpath(back) == own and (common.name == ".git" or (common / "HEAD").is_file()):
            out[d] = str(common)
    return out


def bind_live(paths, apart=(), sources=None) -> list[str]:
    """Binds of folders as they are. Where a copy of something the version runs is to stand inside one (`apart`), the folders on the way are made
    for the sandbox and what else is in them is bound one by one: a copy mounted inside a folder bound as a whole is gone for the sandbox when that
    folder's entry is replaced from outside (measured 2026-12-14). What is in those folders is what was there at the start."""
    out, sources = [], sources or {}
    for p in paths:
        if not any(within(x, [p]) for x in apart):
            out += ["--ro-bind-try", sources.get(p, p), p]  # `sources`: a program found by a link, bound from where it led when its start was decided
        elif p not in apart and os.path.isdir(p) and not os.path.islink(p):
            out += ["--dir", p]
            out += bind_live(sorted(e.path for e in os.scandir(p)), apart)
    return out


def root_binds(r: str, projects: list[str]) -> list[str]:
    """A folder it writes (permissions.roots), writable; where that is or holds a project, what agents' hosts keep there stays read-only."""
    bw = ["--bind", r, r]
    if within(r, projects) or any(within(d, [r]) for d in projects):
        for base in sorted({r, *[d for d in projects if within(d, [r])]}):
            for keep in PROJECT_KEEP:
                bw += ["--ro-bind-try", os.path.join(base, keep), os.path.join(base, keep)]
    return bw


def closed_view(m: dict, projects: list[str], shown: list[str], network: bool, apart=(), writable=(), keeps=None, sources=None, homes=()) -> tuple[list[str], dict]:
    """What a capability sees that nobody opened anything for: the system, its project, and of what is installed elsewhere (/opt, the user's own
    packages) what its version names; writable, the folders it writes. The rest of the disk is not there: a list
    of folders it is asked to keep to binds only code that keeps to it (2026-12-14 review: a generated tool could read every other project).
    Below every folder it sees or writes as it is, a separate project is an empty folder, unless the version names a place in it by its own name
    (a program, a folder it reads or writes, which the person was asked about): that place is laid over the empty folder again (2026-12-15,
    review 41b, finding 1). Which folders those are is decided where the sandbox looks, at every lookup: fence.py serves every folder here that
    may gain a child (viewfs), so a repository that comes while it runs is an empty folder the moment it is there (review 43b, finding 1;
    until 0.2.13 the list was made when the command was written, and 0.2.14 stopped the sandbox after a watcher saw one come).
    (bwrap arguments; what fence.py needs: the places named by their own names)."""
    bw = []
    for p in ("/usr", "/etc", "/sys", "/snap", "/nix", "/var/cache/fontconfig"):
        bw += ["--ro-bind-try", p, p]
    for p in usr_hidden():
        bw += ["--tmpfs", p]
    loose = usr_hidden_files()
    if loose:  # its name stays in the folder's list; what is in it does not
        nothing = kdir() / "empty"
        if not nothing.is_file() or nothing.stat().st_size:
            atomic_write_bytes(nothing, b"", 0o444)
        for p in loose:
            bw += ["--ro-bind-try", str(nothing), p]
    for p in ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32"):
        bw += ["--symlink", os.readlink(p), p] if os.path.islink(p) else ["--ro-bind-try", p, p]
    bw += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run", "--dir", HOMEDIR]
    if network:  # names are looked up through the system's resolver
        bw += ["--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    seen = []  # `homes`: the histories of the projects that are worktrees, as the rights gate found them (Places.homes)
    for p in [*shown, *homes, *projects]:
        if not within(p, seen):
            seen.append(p)
    tops = sorted(x for x in seen if not any(y != x and within(x, [y]) for y in seen))
    bw += bind_live(tops, apart, sources)
    keeps = projects if keeps is None else keeps  # the projects whose hosts' files stay read-only where it writes (root_binds)
    for r in writable:
        bw += root_binds(r, keeps)
    return bw, {"named": list(dict.fromkeys([*shown, *projects, *writable]))}


# --- the pre-launch rights gate ---------------------------------------------------------------------------------------------------------------
# What a start may mount or reach is decided in ONE place, from the typed escalations of what is started (tier: its asks) and what the person said
# yes to (approved), and nowhere else (2026-12-15, review 42b, finding 1: a declared server asked for its tools had a folder of another project
# bound writable, before any question; the probe's own checks named the network and programs, not the folders it writes). launch_argv takes a Grant
# and mounts what the Grant holds, never what a manifest says: every start (a declared server asked for its tools, a version's unit tests and
# smoke test, a version that runs) passes here, and what is started sees it through fence.py, which serves every folder that may gain a repository (viewfs).
# - "probe": a declared server, before there is a version or a question. What it would reach beyond what an agent has and can do without (folders
#   outside the project to write or read, the network) is left out: it is not mounted, not made, not named to it. What it cannot start without (a
#   program of somebody else's, another profile, its secrets, the session) is not started (APPROVAL_REQUIRED).
# - "test": a version's unit tests and smoke test. Everything that opens its sandbox (before_approval) needs the person's yes for these bytes first;
#   code that runs inside the closed sandbox may be tested before (as `capctl test --approved-only` did, now for every caller).
# - "serve": a version that runs: every escalation needs the yes (as approval_gap and plan say).
PURPOSES = ("probe", "test", "serve")
LEFT_OUT = ("roots", "reads", "network")  # what a probe is started without, rather than not at all


class Places:
    """THE ONE RESOLUTION of the places a start names by a path (2026-12-16, review 45b, finding 1): the folders it writes (roots) and reads
    (read_roots), the projects, the programs of somebody else's it was allowed (external). Made by the rights gate BEFORE it compares what is
    asked with what the person said yes to; that comparison (tier) reads these resolutions, and the Grant carries exactly them into the command
    (launch_argv) and on to the fence, which holds each from / with no link followed (viewfs.pin). Nothing resolves a granted name again: until
    review 45b launch_argv named every bound place by what it resolved to after the gate (viewfs.resolved), so a link put in place of an approved
    folder between the gate and that pass was bound in its stead. A link put there later is no place that was granted: nothing starts. A real
    folder made again under the granted name (`rm -rf out && mkdir out`) is that name, and starts."""

    def __init__(self, m: dict, v: dict | None = None):
        self.memo: dict[str, str] = {}
        self.found_: dict[tuple, tuple] = {}
        p = m.get("permissions") or {}
        self.roots = [self.real(r) for r in p.get("roots", []) if isinstance(r, str)]
        self.reads = [self.real(r) for r in p.get("read_roots", []) if isinstance(r, str)]
        self.projects, self.views = project_dirs(), view_dirs()
        self.programs = {str(x): self.real(str(x)) for x in ((v or {}).get("external") or ())}
        self.homes = git_homes(list(dict.fromkeys([*self.projects, *self.views])))  # the histories of worktrees, verified (git_homes)

    def real(self, name: str) -> str:
        x = home(name)
        if x not in self.memo:
            self.memo[x] = os.path.realpath(x)
        return self.memo[x]

    def found(self, name: str, cwd: str | None) -> tuple[str | None, str | None]:
        """A command's program: where it is found (a path from `cwd`, a bare name on the search path) and what that leads to, ONCE (review 46b,
        finding 1): the program a start runs, the classification of a declared server's program (named_files, interpreted, environment) and
        what is shown of it (start_program) all read this."""
        key = (home(name), cwd or "/")
        if key not in self.found_:
            at = find_program(name, cwd)
            self.found_[key] = (at, self.real(at) if at else None)
        return self.found_[key]


class Program:
    """The program one start runs, as the rights gate found and decided it (program_decision): `run`, what the command starts (the path found for
    a declared server, run by that name; for the others where it leads); `real`, where it led at the gate (a program found by a link is bound
    from there, under the name it is run by); `shows`, what of it the sandbox is shown live (the program, the folder it is installed in);
    `asks`, what of that a person has to have said yes to first (an interpreter installed outside the system: "interpreter"); `refused`, why it
    may not start at all. Nothing resolves the program again after the gate."""
    __slots__ = ("name", "at", "real", "run", "shows", "asks", "refused")

    def __init__(self, name: str, at: str | None, real: str | None, run: str, shows: list[str], asks=(), refused: str | None = None):
        self.name, self.at, self.real, self.run, self.shows, self.asks, self.refused = name, at, real, run, shows, list(asks), refused


def install_refused(inst: str, pl: Places) -> str | None:
    """Why an installation folder outside the system may not be shown at all, however its program was named: it is, lies in, or holds a
    separate project (a folder with a mark, PROJECT_MARKS, on the way to it or on it; one of the projects), or the kernel's own folder. Only its
    marks' names are looked at; nothing in it is opened. (A separate project deeper inside an installation that is shown is an empty folder
    to the sandbox: the view serves every folder it is shown, viewfs.)"""
    kroot = os.path.realpath(ROOT)
    if within(inst, [kroot]) or within(kroot, [inst]):
        return f"{inst} is or holds the kernel's own folder"
    held = [p for p in [*pl.projects, *pl.views] if within(p, [inst])]
    if held:
        return f"{inst} holds the project {held[0]}"
    parts = [x for x in inst.split(os.sep) if x]
    for i in range(len(parts) + 1):
        d = os.sep + os.sep.join(parts[:i])
        if os.path.isdir(d) and not os.path.islink(d) and boundary.marked(d):
            return f"{inst} lies in the separate project {d}" if d != inst else f"{inst} is a separate project"
    return None


def program_decision(m: dict, v: dict | None, pl: Places, first: bool = False) -> Program:
    """THE decision of what program a start runs and what of it the sandbox is shown, and what a person has to have said yes to for that
    (review 46b, finding 1; review 47b, finding 1). Found once (pl.found, the resolution the classification of a declared server's program
    reads too) from where the start runs; then decided by WHERE it is, never by how it was named:
    - the system's (what its package manager installed): run, nothing more to show; a declared server's program found by a link outside the
      system that leads there is bound from there, under its name;
    - a file of the version's own package, or of a copy kept with the version (its build's `frozen`: a runtime approved and copied then):
      run, nothing live shown (the copy lies where the original was);
    - a file of the project: run where the project is seen, nothing else shown;
    - the maintainer's own (first_party): as it asks;
    - a program of somebody else's the version names (`external`, asked about at its build): shown as it was approved;
    - anything else is installed outside the system, the package and the project, and its installation (install_of: its prefix, the narrowest
      folder it needs) is refused outright where it is, lies in or holds a separate project or the kernel's folder (install_refused). Else:
      a declared server's own program: what its classification (tier: mcp-program) asks; an interpreter called by its bare name (node,
      python3 found on the kernel's search path, ~/.local/share/node-v22…, a pyenv, an nvm): asked about by its installation ("interpreter"),
      like any program from outside (until review 47b the bare name alone showed its folder: /srv/other-project for a node lying in
      /srv/other-project/bin); any other: not started (PROGRAM_NOT_GRANTED; the version names it in permissions.programs, its build keeps a
      copy, and the person is asked about it by its name).
    The same decision is what tier() asks of a start (program_asks) and what start_program grants, for a probe, a unit test and serving alike."""
    rt = m["runtime"]
    mcp, runs = is_mcp(m), (v or {}).get("runs") or {}
    cwd = rt.get("cwd") if mcp else (os.path.join(v["dir"], runs["cwd"]) if runs.get("cwd") else v["dir"]) if v else None
    name = rt["command"][0]
    at, real = pl.found(name, cwd)
    if at is None:  # nothing of that name here: the command is given as it is, and the sandbox finds what it shows by that name, or nothing
        return Program(name, None, None, name, [])
    by = at if mcp else real  # a declared server's program runs by the name it was found by; the others where it leads
    if system(real):
        return Program(name, at, real, by, [at] if mcp and not system(at) else [])
    pkg = pl.real(v["dir"]) if v else None
    if pkg and within(real, [pkg]):
        return Program(name, at, real, real, [])
    projects = list(dict.fromkeys([*pl.projects, *pl.views]))
    if member(real, projects, projects):
        return Program(name, at, real, by, [])
    inst = install_of(at, real) or real
    if first:  # the maintainer's own: runs what it is shown as it is (no copies: launch_argv)
        return Program(name, at, real, by, [x for x in dict.fromkeys((by, inst)) if x])
    if within(real, list((v or {}).get("frozen") or {})):  # its copy, laid where the original was
        return Program(name, at, real, real, [])
    why = install_refused(inst, pl)
    if why:
        return Program(name, at, real, by, [], refused=f"{' '.join(rt['command'])[:200]} starts {real}, installed in {inst}: {why}. It is not shown, "
                       "and not asked about")
    bare = home(name)
    if INTERPRETER.match(os.path.basename(bare)) and os.sep not in bare:
        return Program(name, at, real, by, [x for x in dict.fromkeys((by, inst)) if x], asks=[ask("interpreter", [inst])])
    if mcp:
        return Program(name, at, real, by, [x for x in dict.fromkeys((at, inst)) if x])
    if real in pl.programs.values() or real in pl.programs:
        return Program(name, at, real, by, [real])
    return Program(name, at, real, by, [], refused=f"{' '.join(rt['command'])[:200]} starts {real}, a program outside the project and the system "
                   "that this version does not name")


def program_asks(m: dict, v: dict | None, pl: Places, first: bool = False) -> list[dict]:
    """What a person has to have said yes to for the programs a capability starts (program_decision): its command's, and a version's unit
    tests' (each start is decided alike; asked once, with the version). A manifest that starts nothing (no runtime: one being classified for what
    its code does) has no program to ask about."""
    out, seen = [], set()
    for x in [m, *([unit_of(v["manifest"])] if v and (v["manifest"].get("tests") or {}).get("unit") else [])]:
        if not ((x.get("runtime") or {}).get("command")):
            continue
        for a in program_decision(x, v, pl, first).asks:
            if ask_key(a) not in seen:
                seen.add(ask_key(a))
                out.append(a)
    return out


def with_program_asks(cid: str, v: dict, t: dict) -> dict:
    """A build's tier (made in its sandbox, where the kernel's search path is not) with what the programs it starts ask (program_asks), found
    where they are started: by the kernel, outside it. What the person is asked at its build is what every start of it is granted by."""
    if first_party(cid, v):
        return t
    had = {ask_key(a) for a in t.get("asks") or []}
    more = [a for a in program_asks(v["manifest"], v, Places(v["manifest"], v)) if ask_key(a) not in had]
    if not more:
        return t
    return {**t, "tier": "escalated", "escalations": [*t.get("escalations", []), *map(shown_ask, more)], "asks": [*t.get("asks", []), *more],
            "means": [*t.get("means", []), "runs on an interpreter installed outside the system, and sees the folder it is installed in, as it is: "
                      + ", ".join(a["names"][0] for a in more)]}


def start_program(cid: str, m: dict, v: dict | None, pl: Places) -> Program:
    """The program a start runs, as program_decision decides it; one that may not start at all is refused here, before anything is asked."""
    pr = program_decision(m, v, pl, first_party(cid, v))
    need(not pr.refused, "PROGRAM_NOT_GRANTED", f"{cid}: {pr.refused}: it is not started", program=pr.real,
         next_action=f"Add {json.dumps(pr.name)} to permissions.programs in the draft's capability.json (a program outside any project), then build and test it again: "
         "its build keeps a copy of it, and the person is asked about it by its name.")
    return pr


class Grant:
    """What one start may mount and reach. Made by rights() alone (launch_argv refuses anything else). `places`: the gate's one resolution of
    every place it names (Places), which launch_argv uses as it is. `runtime`: the very command (and how it runs) the decision was made for:
    launch_argv starts that and nothing else (review 46b, finding 1: a version's unit tests were started on its server's grant). `program`: the
    program it runs, found and decided at the gate (start_program). `python`, `packages`: the kernel's interpreter and the user's packages it is
    shown (a version from before packages were recorded, a declared server asked for its tools), found at the gate."""
    __slots__ = ("purpose", "roots", "read_roots", "network", "left_out", "places", "runtime", "program", "python", "packages")
    _made = object()

    def __init__(self, made, *, purpose: str, roots: list[str], read_roots: list[str], network: bool, left_out: list[dict], places: Places | None = None,
                 runtime: dict | None = None, program: Program | None = None, python: str | None = None, packages=()):
        need(made is Grant._made, "NOT_GRANTED", "a start's rights are given by the rights gate alone")
        self.purpose, self.roots, self.read_roots, self.network, self.left_out, self.places = purpose, roots, read_roots, network, left_out, places
        self.runtime, self.program, self.python, self.packages = runtime, program, python, list(packages)


def consented(c: dict, ver: str, asks) -> bool:
    """A person said yes to these escalations of these bytes (the same comparison activation and serving use: approved)."""
    return not asks or approved(c, ver, asks)


def unit_of(m: dict) -> dict:
    """A version's unit tests as a start of their own: its manifest, with the test command for its command (run in the version's package, as a
    program of its own: never as its declared server). What the rights gate decides for it is decided for that command (review 46b, finding 1)."""
    return {**m, "runtime": {"command": list((m.get("tests") or {}).get("unit") or [])}}


def rights(cid: str, m: dict, purpose: str, *, c: dict | None = None, ver: str | None = None, v: dict | None = None) -> Grant:
    """THE pre-launch rights gate (see above): the Grant of one start of `m` (`v`: its version's record, `c` its capability's), or Refused. Every
    start is its own decision, for its own command (a version's server, its unit tests: unit_of), and the Grant holds that command and its
    program as decided here (start_program); launch_argv starts nothing else."""
    need(purpose in PURPOSES, "NOT_GRANTED", f"no start is for {purpose!r}")
    p = m.get("permissions") or {}
    pl = Places(m, v)  # resolved once, here, before the comparison: what is compared is what is granted (review 45b, finding 1)
    roots = list(pl.roots)
    network = bool(p.get("network"))
    if v is not None:  # a version starts its own command, or (to test it) its own unit tests: nothing else is decided for it
        own = v["manifest"]
        need({k: x for k, x in m.items() if k != "runtime"} == {k: x for k, x in own.items() if k != "runtime"}
             and (m.get("runtime") == own.get("runtime") or purpose == "test" and (own.get("tests") or {}).get("unit") and m == unit_of(own)),
             "NOT_GRANTED", f"{cid}: a start of a version runs its own command, or for its test its unit tests")

    prog = start_program(cid, m, v, pl)  # decided first: a program that may not start at all is not asked about (review 47b, finding 1)

    def made(**k):  # what every Grant holds of the start itself, as found here
        return Grant(Grant._made, purpose=purpose, places=pl, runtime=json.loads(json.dumps(m["runtime"])), program=prog,
                     python=pl.real(sys.executable), packages=packages_now(m, Path(v["dir"]) if v else None) if (v or {}).get("sandbox") != SANDBOX else (), **k)
    if purpose == "probe":
        need(v is None, "NOT_GRANTED", "a version is started for its tests or to run, not probed")
        asks = tier(m, places=pl)["asks"]
        opens = [a for a in asks if a["kind"] != "code-exec" and not (a["kind"] == "mcp-program" and not foreign_files(m, places=pl))]
        left = [a for a in opens if a["kind"] in LEFT_OUT]
        rest = [a for a in opens if a["kind"] not in LEFT_OUT]
        need(not rest, "APPROVAL_REQUIRED", f"{cid} is not started before the person approves: {', '.join(map(shown_ask, rest))}", asks=rest)
        out = {n for a in left if a["kind"] in ("roots", "reads") for n in a["names"]}
        return made(roots=[r for r in roots if r not in out], read_roots=[r for r in read_roots_of(m, places=pl) if r not in out],
                    network=network and not any(a["kind"] == "network" for a in left), left_out=left)
    need(v is not None and c is not None and ver in (c.get("versions") or {}) and c["versions"][ver] is v, "NOT_GRANTED", f"{cid}: a start of a version names its record")
    # what it needs now (requirements: the one answer the question, activation and serving have too, review 48b, finding 2), with the places
    # as this gate resolved them: a folder that leads elsewhere than at its build, an interpreter that moved, is what is asked about
    t = requirements(cid, v, pl)
    needs = before_approval(t, v, pl) if purpose == "test" else ([] if t["tier"] == "auto" else t["asks"])
    need(consented(c, ver, needs), "APPROVAL_REQUIRED", f"{ver} cannot be {'tested' if purpose == 'test' else 'started'} before it is approved for: {', '.join(map(shown_ask, needs))}",
         version=ver, escalations=t["escalations"], asks=asks_of(t, v), next_action=f"capability_escalate with version {ver}: the user is asked. Then capability_build_test again.")
    return made(roots=roots, read_roots=read_roots_of(m, first_party(cid, v), places=pl), network=network, left_out=[])


def launch_argv(m: dict, pkg: Path, *, unit: str, grant: Grant, extra_env: dict | None = None, trial: bool = False, v: dict | None = None, speaks: str = "mcp") -> list[str]:
    """systemd-run --user --pipe (outside the host's change-capture seccomp, cgroup limits) → fence.py (the folders that may gain a repository
    served, decided at every lookup: viewfs) → bwrap (read-only system, project and what was approved; writable only its state dir and declared roots; no network/D-Bus/X
    unless permitted). What it writes, reads and reaches is what `grant` holds (rights: the one gate every start passes), never the manifest's
    word. `v`: the version's record; without one (a declared server asked for its tools) the program runs where it is. `speaks`: "mcp" (a
    server: a changed boundary makes its sandbox again, its host's connection kept) or "plain" (a unit test: it ends the run)."""
    cid = m["id"]
    need(isinstance(grant, Grant) and isinstance(grant.places, Places) and isinstance(grant.program, Program) and speaks in ("mcp", "plain"), "NOT_GRANTED",
         f"{cid} is started only with what the rights gate gives it")
    need(grant.runtime == m["runtime"], "NOT_GRANTED", f"{cid}: this command is not the one the rights gate decided for (every start is its own decision: review 46b, finding 1)")
    p = {**(m.get("permissions") or {}), "network": grant.network}
    res = m.get("resources") or {}
    v = with_copies(v)
    first, runs = first_party(cid, v), (v or {}).get("runs") or {}
    state = ROOT / "state" / cid
    state.mkdir(parents=True, exist_ok=True)
    roots = list(grant.roots)  # nothing the person did not say yes to is made, mounted or named to it (rights)
    smoke = ROOT / "smoke" / cid  # scratch root for smoke tests ("{smoke}" in test arguments)
    smoke.mkdir(parents=True, exist_ok=True)
    for r in roots:  # made where the gate resolved it, no link followed on the way: one put there since is refused, never followed to make a folder where it leads
        try:
            viewfs.make_dirs(r)
        except OSError as e:
            need(False, "NOT_GRANTED", f"{cid}: {r} is not the folder that was granted (a link on its way since: {e.strerror or e}); nothing is started",
                 next_action="Put the folder back where it was approved, or build a version that names where it is now; the person is asked about it.")
    roots.append(str(smoke))
    read_roots = list(grant.read_roots)
    # One the person allowed more than an agent has (beyond_agent) sees nothing an agent can change after the yes but the folders the yes names
    # (roots, read_roots): what is there may steer it, and it would act with what was allowed (2026-12-14, fifth review: a file of the project,
    # changed after the yes, ran as its code; no name or scan of its code says which files a program takes for instructions). One that may do
    # nothing an agent cannot (it starts programs in the sandbox, it runs a copy of a program from elsewhere) reads the project as it is.
    pl = grant.places  # the gate's one resolution of every place it names: used as it is, never resolved again (review 45b, finding 1)
    projects = list(dict.fromkeys([*pl.projects, *pl.views]))
    asked = held_apart(cid, v, places=pl)
    shared_writes(cid, v, asked, pl)
    read_copies = (v or {}).get("read_copies") or {} if asked else {}
    if asked:  # of the folders it reads, the copies made at its build, where they were
        read_roots = sorted(read_copies)
    # a session's own folder under the default work root is its work package: refusals point there, because a file
    # copied to the top of ~/opencode/work belongs to no package (2026-11-10: a session did exactly that)
    in_work = any(r == a or r.startswith(a + os.sep) for r in roots for a in map(os.path.realpath, DEFAULT_ROOTS))
    # a built version runs on the capkit copy inside it, so a later kernel change neither alters a tested version nor
    # makes the older versions unusable as rollback targets; packages from before vendoring use the live copy
    rt = pkg / RUNTIME_DIR if (pkg / RUNTIME_DIR / "capkit").is_dir() else CAPKIT.parent
    if is_mcp(m):
        rt = pkg
    own_env = {k: str(x) for k, x in (m["runtime"].get("env") or {}).items()} if is_mcp(m) else {}
    if not first:
        own_env.setdefault("PYTHONPYCACHEPREFIX", "/tmp/pycache")  # what lies compiled beside a source is nobody's tested bytes
    for k, rel in (runs.get("env") or {}).items():
        own_env[k] = os.pathsep.join(str(pkg / x) if not os.path.isabs(x) else x for x in rel)
    env = {"OPENCODE_CAP_STATE": str(state), "OPENCODE_CAP_ROOTS": json.dumps(roots), "OPENCODE_CAP_READ_ROOTS": json.dumps([*read_roots, *([] if first or asked else projects)]),
           "OPENCODE_CAP_VERSION": m["version"], **({"OPENCODE_CAP_WORK_HINT": "your work package ($OPENCODE_WORK)"} if in_work else {}),
           "OPENCODE_CAP_ID": cid, "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8",
           **({"PATH": os.pathsep.join([*runs["path"], "/usr/local/bin", "/usr/bin", "/bin", "/usr/games", "/snap/bin"])} if runs.get("path") and not first else {}),
           "CUDA_VISIBLE_DEVICES": "", **({} if is_mcp(m) else {"PYTHONPATH": str(rt)}), **(extra_env or {}), **own_env}
    frozen = (v or {}).get("frozen") if not first else None
    kept = {}  # what it runs from the store, outside what the sandbox shows as it is

    def moved(p):
        live = next((x for x in sorted(frozen, key=len, reverse=True) if within(p, [x])), None)
        return frozen[live] + p[len(live):] if live else None
    if frozen is not None:
        named, py = runs.get("named") or {}, (v or {}).get("py") or []
        for k, rel in (runs.get("env") or {}).items():
            own_env[k] = os.pathsep.join(str(pkg / x) if not os.path.isabs(x) else moved(x) or x for x in rel)
        if named:
            env["PATH"] = os.pathsep.join(["/run/capkit/bin", "/usr/bin", "/bin", "/usr/games", "/snap/bin"])
        if py:
            env["PYTHONPATH"] = os.pathsep.join(["/run/capkit/py", *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])])
            env["PYTHONNOUSERSITE"] = "1"
        env.update(own_env)
        kept = {"bin": {n: moved(x) or x for n, x in named.items()}, "py": {os.path.basename(x): moved(x) or x for x in py}}
    env[hosts.MARK] = kernel_version()  # a server of this kernel's: no older host started it (hosts.older_hosts)
    # What runs outside the sandbox (systemd-run's unit, the keyring's side, bwrap itself) is given only what the kernel names, never a name the
    # capability chose: its own variables (a declared server's env, the search paths of its build, PATH, PYTHONPATH) are given inside the
    # sandbox alone (bwrap --setenv), where a LD_PRELOAD, a PATH or a PYTHONPATH of its own reaches only itself (2026-12-15, review 41b, finding 2)
    unit_env = {k: x for k, x in env.items() if k in KERNEL_ENV and k not in own_env and k not in (extra_env or {})}
    inner_env = {k: x for k, x in env.items() if k not in unit_env}
    # The launcher and the keyring's side run outside the sandbox: always the kernel's own, never a version's copy.
    tested = pkg / RUNTIME_DIR / AS_TESTED
    # Started by the host (Core) with its own environment: given only the kernel's (helper_env), on the isolated system python (HOST_PYTHON)
    sd = [boundary.HOST["env"], "-i", *(f"{k}={x}" for k, x in sorted(helper_env().items())), *HOST_PYTHON, str(CAPKIT / "launch.py"),  # unique unit per process (one server per workspace)
          # one that runs copies has nothing to compare where it lies; one given its copies later carries a record of before (sixth review, 3)
          *(["--as-tested", str(tested)] if tested.is_file() and not first and frozen is None else []),
          # every start checks the package is what was published (2026-12-15, review 40b, finding 10): one changed since is not started
          *(["--package", str(pkg), v["tree_sha256"]] if (v or {}).get("tree_sha256") else []),
          boundary.HOST["systemd-run"], "--user", "--pipe", "--quiet", "--collect", f"--unit={unit}-@RAND@",
          "-p", f"MemoryMax={res.get('memory', '1G')}", "-p", "MemorySwapMax=0", "-p", f"CPUQuota={res.get('cpu', '200%')}",
          "-p", f"RuntimeMaxSec={int(res.get('max_runtime_s', 12 * 3600))}", "-p", f"TasksMax={int(res.get('tasks', 64))}",
          "-p", "Nice=5", "-p", "KillMode=control-group"]
    for k, x in unit_env.items():
        sd.append(f"--setenv={k}={x}")
    # the program as the gate found and decided it (start_program), never found again here (review 46b, finding 1: launch_argv found it itself, after
    # the gate, and showed the folder it was installed in): one installed behind a link (~/.local/bin/node) is bound from where the link led at the
    # gate, under the name it is run by (bind_live `sources`)
    pr = grant.program
    cmd = [pr.run, *m["runtime"]["command"][1:]]
    real0 = pr.real or pr.run
    sources = {pr.run: real0} if real0 != pr.run else {}
    session = session_of(p)  # the person was asked, or it is the maintainer's: their whole session
    seen_projects = [] if asked and not session else projects
    if session:
        bw = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run"]
        for d in projects:  # a project under /tmp is hidden by the private /tmp above
            bw += ["--ro-bind-try", d, d]
    elif frozen is not None:
        shown = [x for x in [pr.run if pr.run in pr.shows and not moved(pr.run) else None, *([] if asked else read_roots), *([] if asked else runs.get("shown") or [])] if x]
        own = [*roots, *((v or {}).get("data") or [])]
        bw, view_ = closed_view(m, seen_projects, shown, bool(p.get("network")), apart=[k for k in frozen if not within(k, own)], writable=roots, keeps=projects,
                                sources=sources, homes=[pl.homes[d] for d in seen_projects if d in pl.homes])
    else:
        external = (v or {}).get("external") or {}
        shown = [x for x in [*pr.shows, grant.python if grant.python and not system(grant.python) else None,
                             *([] if asked else read_roots), *([] if asked else runs.get("shown") or []), *((v or {}).get("folders") or {}), *((v or {}).get("modules") or {}), *(runs.get("spelled") or []),
                             *grant.packages, *(installed_at(x, pl.programs.get(x)) for x in external if not member(x, projects, projects))] if x]
        bw, view_ = closed_view(m, seen_projects, shown, bool(p.get("network")), writable=roots, keeps=projects, sources=sources,
                                homes=[pl.homes[d] for d in seen_projects if d in pl.homes])
    if session:  # the whole disk as it is: what it writes, writable (closed_view lays them for the others)
        for r in roots:
            bw += root_binds(r, projects)
    bw += ["--bind", str(state), str(state), "--ro-bind", str(pkg), str(pkg), "--ro-bind", str(rt), str(rt)]
    writable = [*roots, str(state)]
    need(not any(within(r, [w]) or within(w, [r]) for r in read_copies for w in writable), "READ_WRITE_OVERLAP",
         f"{cid} {m['version']} would read copies where it also writes: it does not run so", next_action="Build it again without the overlap.")
    for live, copy in sorted(read_copies.items()):  # last: nothing writable is laid over what was approved
        bw += ["--ro-bind", copy, live]
    if frozen is not None:
        mine = [*roots, *((v or {}).get("data") or [])]
        blocked = [k for k in (v or {}).get("by_path") or [] if within(k, ["/"] if session else mine)]
        need(not blocked, "CODE_IN_SHOWN_FOLDER", f"{cid} reaches {', '.join(blocked[:3])} by its path, in a folder it is shown as that is here; it is not started")
        for copy in sorted(set(frozen.values())):
            bw += ["--ro-bind", copy, copy]
        for k, copy in sorted(frozen.items()):  # where it is reached by its own name too; never inside a folder it writes (it runs the copy there by the copy's name)
            if not within(k, mine):
                bw += ["--ro-bind", copy, k]
        for where, names in (("/run/capkit/bin", kept["bin"]), ("/run/capkit/py", kept["py"])):
            if names:
                bw += ["--dir", where] + [x for n, copy in sorted(names.items()) for x in ("--symlink", copy, f"{where}/{n}")]
    if session:
        uid = os.getuid()
        bw += ["--bind", f"/run/user/{uid}", f"/run/user/{uid}", "--bind", "/tmp/.X11-unix", "/tmp/.X11-unix",
               "--ro-bind", home("~/.local/state/opencode-browser-private-display"),
               home("~/.local/state/opencode-browser-private-display")]
        # no PID namespace here: D-Bus peer authentication fails across it ("Failed to connect to bus: No data
        # available", 2026-11-08), and this profile must start units through the user manager
        bw += ["--unshare-user", "--unshare-ipc", "--unshare-uts"] + ([] if p.get("network") else ["--unshare-net"])
    else:
        bw += ["--remount-ro", "/", "--unshare-all"] + (["--share-net"] if p.get("network") else [])
    bw = [boundary.BWRAP, *bw, "--die-with-parent", "--new-session", "--cap-drop", "ALL", *(x for k, x in inner_env.items() for x in ("--setenv", k, x)), "--chdir", str(pkg / runs["cwd"]) if runs.get("cwd") else m["runtime"]["cwd"] if is_mcp(m) else str(pkg)]
    if is_mcp(m):  # the copies of its code, from inside the version
        at = lambda x: os.path.realpath(os.path.join(m["runtime"].get("cwd") or "/", home(x)))
        held = runs.get("map") or {}
        cmd = [str(pkg / held[real0]) if real0 in held else cmd[0], *(str(pkg / held[at(x)]) if at(x) in held else x for x in cmd[1:])]
        if frozen is not None:  # and of what it uses from elsewhere: a virtual environment's interpreter by its own path, so that it finds its packages
            near = lambda x: os.path.normpath(os.path.join(m["runtime"].get("cwd") or "/", home(x)))  # noqa: E731
            cmd = [moved(near(x)) or x if os.sep in x or x == cmd[0] else x for x in cmd]
    edge = []  # what it uses it holds: nothing is compared during a call (one that cannot hold it is not started: cannot_run)
    if secret_names(p):  # its names in the keyring, for it alone; a test never sees what the person keeps there
        edge += ["--secrets", cid, str(ROOT), ",".join(secret_names(p)), "memory" if trial else "keyring"]
    front = [*HOST_PYTHON, str(CAPKIT / "edge.py"), *edge, "--"] if edge else []  # outside the sandbox, in the unit's environment (its PYTHONPATH is the capability's)
    bw = front + bw
    if session:  # the whole disk as it is, which the person said yes to: no boundary below it to keep
        return sd + ["--"] + bw + ["--"] + cmd
    # what it is shown is named as the gate resolved it (grant.places), never resolved again: the fence holds each name with no link on its way,
    # and refuses one that has become a link since (review 44b, finding 1; review 45b, finding 1)
    view_ = {**view_, **view_spec()}
    # in the unit, in front of the edge and the sandbox: what may gain a child is served, decided at every lookup (review 43b, finding 1)
    return sd + ["--", *HOST_PYTHON, str(CAPKIT / "fence.py"), "--view", json.dumps(view_, separators=(",", ":")), *(["--mcp"] if speaks == "mcp" else []), "--"] + bw + ["--"] + cmd


# --- MCP smoke client --------------------------------------------------------------------------------------------
class Probe:
    def __init__(self, argv, timeout=60):
        import queue
        import threading
        self.p = boundary.host_popen(argv, home=HOMEDIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.timeout = timeout
        self.n = 0
        # every line it writes, as it comes: a select on the pipe misses a line that a readline already took into its buffer with the one before
        # (a progress notice and the answer written together: the answer waited there until the call's time was up)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=lambda: ([self.lines.put(x) for x in iter(self.p.stdout.readline, "")], self.lines.put("")), daemon=True).start()

    def rpc(self, method, params=None, timeout=None):
        import queue
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            try:
                line = self.lines.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                continue
            if not line:
                raise Refused("SERVER_EXITED", "the capability server exited", stderr=self.p.stderr.read()[-2000:])
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # a line that is no message (a banner on stdout): the host skips it too
            if isinstance(msg, dict) and msg.get("id") == self.n and "method" not in msg:
                if "error" in msg:
                    raise Refused("RPC_ERROR", str(msg["error"]))
                if method == "initialize":
                    self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
                    self.p.stdin.flush()
                return msg["result"]
        raise Refused("TIMEOUT", f"{method} did not answer in {timeout or self.timeout}s")

    def tools(self) -> list[dict]:
        out, cursor = [], None
        while True:
            page = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            out += page["tools"]
            cursor = page.get("nextCursor")
            if not cursor:
                return out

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
{description}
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
def {function}(args, ctx):
    # TODO: implement. Return a dict (structured result) or Result(text, structured, images=[(mime, bytes)]).
    raise ToolError("NOT_IMPLEMENTED", {name!r} + " is not implemented yet")
'''


# What a tool can have beyond its answers. Said with every new draft: a session that took in a finished folder saw no README (2026-12-13).
BEYOND = (
    "- A program that is not the system's: one the code names is found when it is built; one chosen while it runs goes into `permissions.programs` (names or paths). "
    "Each is part of the version, and the user is asked about those from outside the project. Every file and folder beside its code is kept with the version as it is "
    "when it is built, whatever it is called (a program may take any of them for instructions); what it should read as it is at each call lies in a folder of "
    "`permissions.roots` or `permissions.read_roots`, which the user is told of. Code that runs texts (exec, pickle, eval) reads nothing that may change under it but the folders it writes.\n"
    "- A password or key only the user knows: name it in capability.json `permissions.secrets` with what it is for (e.g. `{\"pin\": \"the watch's lock-screen password, typed on its keypad to unlock it\"}`; the user is asked, and told that), let them type it on a page "
    "of the tool, and keep it with `capkit.vault` (`put`, `get`, `drop`; `\"pin:<which one>\"` where each device or account has its own): it lives in the system keyring, for this capability alone. The sandbox reaches no keyring "
    "otherwise; never a file, an argument or a log. Whatever is offered to `put`, kept or refused, is struck out of all the tool writes, and a picture or file whose bytes hold it "
    "is withheld; nothing that holds it is ever written: one that every message of the protocol carries (`2.0`, `jsonrpc`, a line break) is refused, and stops the tool.\n"
    "- A page the tool serves (network, 127.0.0.1) or a file it made shows itself in the user's side panel when a result carries "
    "`Result(..., meta={\"ai.opencode/panel\": {\"url\": \"http://127.0.0.1:…\"}})` (or `path`): opened once in a session, left closed when they closed it. "
    "Keep the port the same from start to start, and let an open page load itself again when a newer version answers it (its state carries a mark of the page, e.g. a hash): "
    "the user has it open while you activate the next one. Every program of this computer reaches such a page, and results are kept and read by others: no address that lets somebody in goes into a text, a result or a file. "
    "Put a ticket after the # of the panel's address (random, good once and for a minute or two); the page turns it in for a pass, keeps that in localStorage (a cookie goes to every port of 127.0.0.1) and sends it as a header; "
    "check it and the Host header on every request. The key the pass is made from is kept like a password (`capkit.vault`). "
    "What the user types to let something in (a pairing code, a password) is typed on such a page, never an argument of a tool. "
    "Show what an action answered: one that failed silently looks like one that worked. A picture that moves by itself and is clicked on needs a role and a name "
    "(`role=application aria-label=…`), or your own `panel` act cannot click it either.\n"
    "- Before you say such a page is done, look at it as its user will: `panel` look, at the panel's width and at about 400 px, in every state it has; use every control "
    "once through the page itself, not through your tool, and see that it did what it says. What you could not try, say.\n")


def docstring(text):
    """A text as a module's docstring: quotes and backslashes in it end or change nothing. It stays plain where it can, for whoever reads the draft."""
    return f'"""{text}"""' if not re.search(r'\\|"""|"$', text) else repr(text)


def cmd_scaffold(a):
    cid = a.id
    need(ID_RE.match(cid), "ID_INVALID", "lowercase letters, digits and '-'")
    spec = json.loads(a.spec)
    reg = load()
    need(cid not in reg["caps"] or not reg["caps"][cid]["versions"] or a.force, "EXISTS",
         f"{cid} exists; edit its draft at {(reg['caps'].get(cid) or {}).get('draft') or DRAFTS / cid} or pass force")
    d = DRAFTS / cid
    need(not d.exists() or a.force, "DRAFT_EXISTS", f"draft {d} exists")
    if spec.get("mcp"):
        return declare_mcp(a, spec, d)
    if spec.get("from"):
        return take_in(a, spec)
    tools = spec.get("tools") or []
    need(tools, "SPEC", "spec.tools: [{name, description, input_schema}]")

    def write():
        put = draft_writer(d)
        tool_code = "".join(TEMPLATE_TOOL.format(name=t["name"], function=t["name"] + "_" * keyword.iskeyword(t["name"]), description=t.get("description", t["name"]),
                                                 schema=repr(t.get("input_schema") or {"type": "object", "properties": {}}))  # Python's own words: JSON's false is a NameError
                            for t in tools)
        put("server.py", TEMPLATE_SERVER.format(description=docstring(spec.get("description") or cid), cid=cid, tools=tool_code))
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
        put("capability.json", manifest)
        put("tests/test_unit.py",
            "# Unit tests run inside the same sandbox as the server. Exit non-zero on failure.\n"
            "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
            "import server  # noqa: F401  (import must succeed)\nprint('ok')\n")
        put("README.md",
            f"# {cid}\n\n{spec.get('description', '')}\n\n"
            "## How this runs\n"
            "- `capability_build_test` copies this folder into an immutable version and runs `tests.unit` and every `tests.smoke` case **inside the sandbox**: "
            "it sees the system, this project and what capability.json names (`permissions.read_roots` for other folders), not the rest of the user's files; no network, writable only the roots in capability.json and the capability's state dir.\n"
            "- It has 1G of memory and 64 threads and processes together; `resources` in capability.json raises them (`memory`, `tasks`).\n"
            "- What you write for this tool goes in this folder: a version holds it, its tests cover it and a rollback brings it back. A script written into the project "
            "is none of that. Only what others keep (a vendor's program, the project's data) is used where it is.\n"
            "- In the sandbox `capkit` is importable (PYTHONPATH is set); outside it is not, so test with `capability_build_test`, not with your shell.\n"
            "- Python standard library and numpy are available. No pip installs.\n"
            + BEYOND +
            "- Every tool's input schema must be `{\"type\": \"object\", \"properties\": {...}}` (OpenCode rejects other shapes).\n"
            "- Return a dict, or `Result(text, structured, images=[(mime, bytes)])`; raise `ToolError(code, message)` for refusals.\n"
            "- Env: OPENCODE_CAP_ROOTS (JSON list of writable roots), OPENCODE_CAP_READ_ROOTS (JSON list of folders other tools write, "
            "readable as inputs), OPENCODE_CAP_STATE (state dir), OPENCODE_CAP_VERSION.\n"
            "- Paths: `PATHS.writable(path)` for anything you create, `PATHS.readable(path)` for an input file; both return the real path "
            "or raise a short refusal.\n")
        commit_draft(d, f"scaffold {cid}")

    def record():
        reg = load()
        c = cap(reg, cid, create=True)
        c["draft"] = str(d)
        c["description"] = spec.get("description", "")
        save(reg, {"op": "scaffold", "id": cid})
    draft_change(d, a.force, write, record)
    return {"ok": True, "id": cid, "draft": str(d), "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file() and ".git" not in p.parts),
            "next": "Implement the tools in server.py with your edit or write tool (the shell is fenced to the project). All you write for them goes in this folder, not into a script of the project: only then do versions, tests and rollback cover it. Add smoke cases to capability.json tests.smoke and unit tests, then capability_build_test."}


def draft_writer(d: Path):
    """put(rel, text or a JSON value): a file of the draft `d` written on the kernel's side, made if it is not there; every name on its way below the
    real path of the drafts' folder opened with no link followed (boundary.write_below): a name an agent made a link to another project's file
    or folder is replaced, never written through (2026-12-15, review 41b, finding 3)."""
    d.parent.mkdir(parents=True, exist_ok=True)
    top = os.path.join(os.path.realpath(d.parent), d.name)
    try:
        os.mkdir(top, 0o755)
    except FileExistsError:
        pass

    def put(rel: str, value) -> None:
        data = value.encode() if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False, default=str).encode() + b"\n"
        boundary.write_below(top, rel, data, 0o644)
    return put


def draft_change(d: Path, force: bool, write, record) -> None:
    """A draft written and its entry appended as one change (2026-12-15, review 40b, finding 11): under the state lock, after the record was checked
    whole; what write() made of the draft (its files, its git history) is taken back again when the entry is not appended (a refusal, a full disk),
    so a refused change leaves the draft as it was. A stop between the two leaves a draft no entry names: the next scaffold of it asks for force."""
    with locked():
        current()
        need(not d.exists() or force, "DRAFT_EXISTS", f"draft {d} exists")
        hist = ROOT / "history" / d.name
        existed, had_history, had_git = d.exists(), os.path.lexists(hist), os.path.lexists(d / ".git")
        missing = [p for p in [d.parent, *d.parent.parents] if not p.exists()]  # the folders write() makes to hold it
        # what to put back, read on the kernel's side from the draft, which agents write: every name of it opened from the descriptor of its folder,
        # none followed if it is a link (boundary.files_below), so that one swapped for a link to another project between a look and a read opens
        # nothing there (2026-12-15, review 41b, finding 3). The draft's own folder is reached from the real path of the drafts' folder.
        top = os.path.join(os.path.realpath(d.parent), d.name)
        need(not existed or not os.path.islink(d), "DRAFT_LINK", f"draft {d} is a link: it is not followed")
        before = boundary.files_below(top, skip_top=(".git",)) if existed else {}
        try:
            write()
            record()
        except BaseException:
            if not existed:
                force_rmtree(d)
                for p in missing:
                    try:
                        p.rmdir()
                    except OSError:
                        break
            else:  # put back as it was, through the same descriptors: a name that is a link now is taken away as a name, never written through
                boundary.put_back(top, before, skip_top=(".git",))
                if not had_git and os.path.lexists(d / ".git"):
                    force_rmtree(d / ".git")
            if not had_history and os.path.lexists(hist):
                force_rmtree(hist)
            raise


def json_nofollow(p) -> dict | None:
    """A JSON file of a draft or a project, read on the kernel's side: from /, no name on its way followed if it is a link (boundary.read_nofollow;
    2026-12-15, review 41b, finding 3). None if it is not there, not a file, or no JSON."""
    try:
        return json.loads(boundary.read_nofollow(str(p)))
    except (OSError, ValueError):
        return None


def take_in(a, spec: dict) -> dict:
    """A capability from a package that is there already: a folder of the project with a capability.json. The folder stays the source:
    every version is a copy of it as it is when it is built. 2026-12-13: a session spent sixty calls reading this kernel to find out how a
    finished connector in its project becomes a capability; the next one got a copy as its draft, and carried every later change over by hand."""
    src = Path(os.path.realpath(home(spec["from"])))
    projects = project_dirs()
    need(within(str(src), projects), "SOURCE_OUTSIDE", f"{src} is not a folder of this project")
    # one that is a separate project below it (its own repository: view) is somebody else's: a build reads all of its draft, and nothing of such a
    # project is read before the person is asked about it by its own name (2026-12-15, review 41b, finding 1)
    apart_ = next((x for x in view(projects) if within(str(src), [x]) or within(x, [str(src)])), None)
    need(not apart_, "SOURCE_APART", f"{apart_} is a project of its own below this project (its own repository): {src} is not taken in as a draft",
         next_action="Scaffold a draft and put the files the capability needs into it, or name what it reads in permissions.read_roots (the person is asked about it).")
    strange = [x for x in foreign(src) if not x.startswith(".git:")]  # before anything in it is read: a link out of it is not followed
    need(not strange, "SOURCE_FOREIGN", "; ".join(strange[:5]))
    m = json_nofollow(src / "capability.json")
    need(m, "NO_MANIFEST", f"{src}/capability.json is missing", next_action="With tools: [{name, description, input_schema}] a draft with one is made; put your files there.")
    need(m.get("id") == a.id, "ID_MISMATCH", f"its capability.json says id {m.get('id')!r}, not {a.id!r}")
    with locked():
        reg = load()
        c = cap(reg, a.id, create=True)
        c["draft"] = str(src)
        c["description"] = m.get("description") or spec.get("description", "")
        save(reg, {"op": "scaffold", "id": a.id, "from": str(src)})
    errs = validate_manifest(m, src)
    return {"ok": True, "id": a.id, "draft": str(src), "files": sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_file() and not {".git", "__pycache__"} & set(p.parts)),
            "beyond": BEYOND, "next": "This folder stays the source: change it there, and each capability_build_test makes a version of it as it then is. " + (f"Its capability.json needs: {'; '.join(errs)}. Then " if errs else "Next: ") + "capability_build_test."}


def apart(d: Path) -> bool:
    return d.parent == DRAFTS and DRAFTS != ROOT / "drafts"


def has_history(d: Path) -> bool:
    return git_layout(d) is not None and (os.path.isdir(git_layout(d)[0]) or os.path.isfile(git_layout(d)[0]))


def commit_draft(d: Path, message: str) -> None:
    """A new draft's first commit. git runs in its sandbox (git(), commit_work_tree): a draft agents may write keeps its git directory in ROOT,
    where its configuration is the kernel's."""
    if not has_history(d):
        if apart(d):
            (ROOT / "history").mkdir(parents=True, exist_ok=True)
            git_dir, parent = str(ROOT / "history" / d.name), str(ROOT / "history")
        else:
            git_dir, parent = str(d / ".git"), str(d)
        git(git_dir, str(d), "init", "-q", "-b", "main", init_in=parent)
        if os.path.isdir(git_dir):  # the git folder's own entry durable (what is in it: boundary.harden, with the first commit's objects)
            fsync_up(os.path.join(git_dir, "HEAD"), ROOT if apart(d) else parent)
        if apart(d):
            draft_writer(d)(".git", f"gitdir: {ROOT / 'history' / d.name}\n")  # for reading the history in place
        commit_work_tree(git_dir, str(d), message)


def foreign(d: Path) -> list[str]:
    """What a draft must not bring along: links to files outside it (the build would copy what they point at) and repositories of its own inside
    it. A link is judged by what it says, never followed: where it leads may be another project, which nothing opens before the person says so
    (review 39b, finding 1: a manifest that was a link to another project was read before this). With every link leading into the draft, no chain
    of them leads out."""
    top, out = os.path.realpath(d), []
    for at, subs, names in os.walk(top):
        for n in [*subs, *names]:
            p = os.path.join(at, n)
            if os.path.islink(p) and not within(os.path.normpath(os.path.join(at, os.readlink(p))), [top]):
                out.append(f"{os.path.relpath(p, top)}: a link to something outside the draft")
            elif n in boundary.PROJECT_MARKS and at != top:
                out.append(f"{os.path.relpath(p, top)}: a repository inside the draft")
        subs[:] = [x for x in subs if x not in boundary.PROJECT_MARKS]
    return out


def declare_mcp(a, spec: dict, d: Path) -> dict:
    """A draft that declares an existing local MCP server. The server is started once in the sandbox to read its tool
    list, so the declaration says what is there; from then on a different list fails the tests."""
    src = spec["mcp"]
    folders = project_dirs()
    cwd = os.path.realpath(home(src.get("cwd") or (folders[-1] if folders else str(ROOT))))
    perms = {"profile": "generated", "roots": spec.get("roots") or [], "network": bool(src.get("network")), "units": False, "gui": False, "gpu": False,
             **({"programs": src["programs"]} if src.get("programs") else {})}
    m = {"schema": "opencode.capability/v1", "id": a.id, "version": spec.get("version") or "0.1.0", "description": spec.get("description", ""),
         "provenance": "declared", "runtime": {"type": "mcp", "command": src.get("command"), "cwd": cwd, **({"env": src["env"]} if src.get("env") else {})},
         "tools": [{"name": t["name"], "summary": (t.get("description") or t["name"])[:200]} for t in spec.get("tools") or []],
         "permissions": perms, "resources": {"memory": "1G", "cpu": "200%", "max_runtime_s": 12 * 3600},
         "side_effects": spec.get("side_effects") or ["what the server itself does, inside the sandbox"],
         "rollback": "activate the previous version (capability_control rollback)", "tests": {"smoke": spec.get("smoke") or []}}
    need(isinstance(src.get("command"), list) and src["command"] and program_of(m), "PROGRAM_NOT_FOUND", f"mcp.command does not name a program found here: {src.get('command')}")
    need(os.path.isdir(cwd), "CWD_INVALID", f"mcp.cwd {cwd} is not a folder")
    found = []
    d.parent.mkdir(parents=True, exist_ok=True)
    need(not unpinned(src["command"]), "COMMAND_UNPINNED", f"{' '.join(src['command'][:2])} decides only when it starts what it runs",
         next_action="Install the server in a folder of the project and name its own program, e.g. [\"node\", \"node_modules/<server>/dist/index.js\"].")
    strange = foreign_files(m)
    if within(cwd, folders) and not member(cwd, folders, folders):  # its folder lies in a separate project below this one (view)
        strange.append(cwd)
    grant = None
    if not m["tools"] and not perms["network"] and not strange:
        try:  # what it is started with is what the rights gate gives a server nobody was asked about yet (review 42b, finding 1)
            grant = rights(a.id, m, "probe")
        except Refused as e:
            strange.append(e.message)
    if grant is not None:
        unit = run_unit("capprobe", a.id)
        probe = Probe(launch_argv(m, d.parent, unit=unit, grant=grant), timeout=60)
        try:
            probe.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "capctl", "version": "1"}})
            found = probe.tools()
        finally:
            probe.close()
            boundary.stop_units(unit, home=HOMEDIR)
        m["tools"] = [{"name": t["name"], "summary": (t.get("description") or t["name"])[:200]} for t in found]
    need(m["tools"], "TOOLS_UNKNOWN", f"{'it is not a program of this project (' + ', '.join(strange[:3]) + ')' if strange else 'with network'}: the server is not started before the user approves it. "
         "Name its tools yourself (tools: [{name, description}])")

    def write():
        draft_writer(d)("capability.json", m)
        commit_draft(d, f"declare {a.id}")

    def record():
        reg = load()
        c = cap(reg, a.id, create=True)
        c["draft"] = str(d)
        c["description"] = m["description"]
        save(reg, {"op": "scaffold", "id": a.id, "mcp": True})
    draft_change(d, a.force, write, record)
    return {"ok": True, "id": a.id, "draft": str(d), "files": ["capability.json"], "tools": [{"name": t["name"], "description": (t.get("description") or "")[:400], "input_schema": t.get("inputSchema")} for t in found],
            **({"asked_without": [shown_ask(x) for x in grant.left_out]} if grant is not None and grant.left_out else {}),
            "next": ("The declaration has its smoke cases: run capability_build_test." if m["tests"]["smoke"] else
                     "Add at least one smoke case that really calls a tool to tests.smoke in capability.json (with your edit or write tool: the shell is fenced to the project), then capability_build_test.")}


def cmd_build(a):
    """A version of the draft. What the build reads, it reads in its sandbox (build_inside): the draft, its project, the system, the kernel's own
    folders, and the copies of what the person said yes to, laid where they were copied from. What it would read besides is asked about first, all
    of it in one question (SOURCE_APPROVAL_REQUIRED): nothing there is opened before the yes. A version is the capability's bytes, the shared
    runtime (capkit) it runs on and, for a declared server, the code it runs: any of them changing makes a new version."""
    reg = load()
    c = cap(reg, a.id)
    d = Path(a.source or c.get("draft") or "")
    need(d.is_absolute() and d.is_dir(), "NO_SOURCE", f"no source directory {d}")
    settle_publication(d)
    c = cap(load(), a.id)  # as the settlement left it: what this build answers is the record after it (review 44b, finding 9)
    packages = packages_dir() / a.id
    packages.mkdir(parents=True, exist_ok=True)
    shots = Snapshots()
    try:
        return _build(a, c, d, packages, shots)
    finally:
        shots.drop()


def _build(a, c: dict, d: Path, packages: Path, shots: Snapshots) -> dict:
    import contextlib
    projects = [x for x in dict.fromkeys(os.path.realpath(x) for x in [*project_dirs(), *view_dirs()]) if os.path.isdir(x)]
    known = {k: v.get("source_sha256") for k, v in c["versions"].items()}
    mounted: dict[str, dict] = {}
    for _ in range(ROUNDS):
        look, tmp = inside_build(a, d, packages, "look", projects, mounted, known)
        force_rmtree(tmp)
        if look.get("needs"):
            needs = which_needs(look["needs"])
            if needs:
                mount_approved(c, needs, mounted, shots)
                continue
            look, tmp = inside_build(a, d, packages, "look", projects, mounted, known, unfound=[k[6:] for k in look["needs"] if k.startswith("which:")])
            force_rmtree(tmp)
        if look.get("needs"):
            raise Refused("SOURCE_ROUNDS", "what it uses could not be settled", needs=sorted(look["needs"]))
        if not look.get("ok"):
            raise Refused(look["error"]["code"], look["error"]["message"], **{k: x for k, x in look.items() if k not in ("ok", "error")})
        if look.get("already"):
            return already_built(a, c, look)
        with copies_in_use(look["want"]) if look["want"] else contextlib.nullcontext():  # space set aside, the store not cleared until the version names its copies
            made, tmp = inside_build(a, d, packages, "make", projects, mounted, known, budget=look["want"])
            try:
                if made.get("needs"):
                    needs = which_needs(made["needs"])
                    need(needs, "SOURCE_ROUNDS", "what it uses could not be settled", needs=sorted(made["needs"]))
                    mount_approved(c, needs, mounted, shots)
                    continue
                if not made.get("ok"):
                    raise Refused(made["error"]["code"], made["error"]["message"], **{k: x for k, x in made.items() if k not in ("ok", "error")})
                if made.get("already"):
                    return already_built(a, c, made)
                return finish_build(a, d, made, tmp)
            finally:
                force_rmtree(tmp)
    raise Refused("SOURCE_ROUNDS", f"what it uses led further than {ROUNDS} questions", next_action="Put what it needs into the draft, or name it in capability.json.")


def inside_build(a, d: Path, packages: Path, phase: str, projects, mounted, known, budget: int = 0, unfound=()) -> tuple[dict, Path]:
    """One run of build_inside in the build's sandbox: the system and the kernel read-only, the draft and its projects read-only with an empty
    folder over each separate project below them (nested), the copies the person said yes to where they were copied from, and writable only the
    folder the version is made in (and, to make it, the store of copies)."""
    tmp = packages / f".build-{os.urandom(4).hex()}"
    tmp.mkdir()
    store = store_root()
    if phase == "make":
        store.mkdir(parents=True, exist_ok=True)
    req = {"id": a.id, "draft": str(d), "tmp": str(tmp), "phase": phase, "first_party": bool(a.first_party), "known": known, "budget": budget,
           **({"unfound": list(unfound)} if unfound else {})}
    try:
        view(project_dirs())  # what is the project's (member) inside, as it is told outside: the sandbox is given it (_in_sandbox)
        return sandbox("_inside", req, own=[d, *([ROOT / PROJECT_FILE] if (ROOT / PROJECT_FILE).is_file() else [])], ro=projects, keep=[d],
                       rw=[tmp, *([store] if phase == "make" else [])], hidden=[x for s in mounted.values() for x in s.get("nested") or []],
                       snapshots=mounted), tmp
    except BaseException:
        force_rmtree(tmp)
        raise


def mount_approved(c: dict, needs: dict, mounted: dict, shots: Snapshots) -> None:
    """What the build would read outside its boundary: where a yes covers it, a copy taken now, which is laid where it was copied from if it is the
    copy the yes was taken with. Anything else is asked about (SOURCE_APPROVAL_REQUIRED): nothing of it was opened, and a copy that is not what the
    yes was for is thrown away unread by the build (review 39b, finding 3)."""
    yes, unasked, changed, select = approvals(c), [], [], {}
    for p, sel in sorted(needs.items()):
        if sel is not None:
            cands = [(r, s, h) for r, s, h in yes if r == p and s is not None]
            root = p if cands else None
        else:
            cands = [(r, s, h) for r, s, h in yes if s is None and within(p, [r])]
            root = max((r for r, _, _ in cands), key=len, default=None)
        if root in mounted:  # asked again while what it leads to was not laid yet (a link to an install): it is there now
            continue
        if root is None:
            unasked.append(p)
            if sel is not None:
                select[p] = sel
            continue
        snap = shots.take(root, sel)
        if snap["hash"] in {h for r, _, h in cands if r == root}:
            mounted[root] = snap
            continue
        shots.drop(snap)
        changed.append(root)
        unasked.append(root)
        if sel is not None:
            select[root] = sel
    if not unasked:
        return
    asked = sorted(x for x in set(unasked) if not any(x != y and within(x, [y]) and y not in select for y in unasked))
    for_ = {x: select[x] for x in asked if x in select}
    raise Refused("SOURCE_APPROVAL_REQUIRED", f"it uses {', '.join(asked)}, outside this project"
                  + (f" ({'; '.join(f'{x}: for the python modules {', '.join(s)}' for x, s in for_.items())})" if for_ else "")
                  + (f"; {', '.join(changed)} {'is' if len(changed) == 1 else 'are'} not what the person said yes to (it changed, or more of it is used)" if changed else "")
                  + ": nothing there is opened or copied before the person says it may be",
                  source_reads=asked, **({"source_select": for_} if for_ else {}), **({"changed": changed} if changed else {}),
                  next_action="capability_build_test asks the person; with their yes a copy of what lies there then is taken, and versions use only that copy.")


def already_built(a, c: dict, said: dict) -> dict:
    """The answer for a version that is there already: from the record as it is NOW (not as the caller read it before a settlement or a
    publication changed it: review 44b, finding 9)."""
    ver, beside = said["already"], {**said["beside"], **({"outside": outside(said["external"])} if said.get("external") else {})}
    c = cap(load(), a.id)
    v = c["versions"][ver]
    need(v["source_sha256"] == said["sha"], "VERSION_COLLISION", f"{ver} exists with other bytes", next_action="Give it another version number.")
    if a.first_party and not v.get("first_party"):
        with locked():
            reg = load()
            v = cap(reg, a.id)["versions"][ver]
            v["first_party"] = True
            v["tier"] = tier_of(a.id, v)
            save(reg, {"op": "first_party", "id": a.id, "version": ver})
    # what it needs now, not what its first build found (line A, review 48b, finding 2: an interpreter that moved since is asked about where it is)
    return {"ok": True, "id": a.id, "version": ver, "already_built": True, "dir": v["dir"], "status": v["status"], "tier": requirements(a.id, v), "files": len(v["files"]),
            "git": v.get("git"), "git_dirty": bool(v.get("git_dirty")), **({"git_publication": v["git_publication"].get("state")} if v.get("git_publication") else {}), **beside}


def finish_build(a, d: Path, made: dict, tmp: Path) -> dict:
    """The version made in the sandbox: its draft committed (in git's sandbox), it put in its place, and recorded."""
    ver, v, beside = made["version"], made["v"], made["beside"]
    if v.get("external"):
        beside["outside"] = outside(v["external"])
    sha_git = dirty = None
    lay = git_layout(d)
    committed = {}
    if lay and has_history(d):
        # every built version is a commit of the draft, so a failure, its fix and the test that proves it can be traced. STAGED until the ledger
        # took the version (review 41b, finding 9): its objects are written, the draft's branch, index (what is staged in it) and files are as
        # they were; a build refused or stopped before its entry leaves them so, byte for byte
        committed = commit_work_tree(*lay, f"build {ver}", publish=False)
        sha_git = committed.get("commit") or None
        dirty = not committed.get("ok") or committed.get("skipped")
        if not committed.get("ok"):
            NOTES.append(f"the draft's commit was not made ({((committed.get('error') or {}).get('message') or '')[:200]}): the version names none")
    out = packages_dir() / a.id / ver
    _paused("publish")
    with locked():  # publication: one at a time, on the record as it is now (2026-12-15, review 40b, finding 14)
        reg = load()
        c = cap(reg, a.id)
        if ver in c["versions"]:  # published meanwhile (the same bytes: the version names their hash): what is there is kept as it is
            return {**already_built(a, c, {"already": ver, "sha": v["source_sha256"], "beside": beside, "external": v.get("external")}), "published_meanwhile": True}
        for x in (v.get("frozen") or {}).values():  # the copies it runs, durable before the entry that names them (review 41b, finding 10)
            if os.path.lexists(x):
                fsync_tree(x)
                fsync_up(x, store_root())
        place(tmp, out)
        v = c["versions"][ver] = {**v, "dir": str(out), "git": sha_git, "git_dirty": bool(dirty), "built": time.time(), "status": "built", "tree_sha256": tree_digest(out)}
        if committed.get("ok") and sha_git:  # what publishing it needs, decided with the version (review 43b, finding 7)
            v["git_publication"] = {"state": "pending", "head": committed.get("head") or "", "pre": committed.get("pre_blob")}
        v["tier"] = with_program_asks(a.id, v, made["tier"])  # line A (review 47b, finding 1): what its programs ask, found outside the build's sandbox
        c["state"] = c.get("state") if c.get("active") else "built"
        try:
            save(reg, {"op": "build", "id": a.id, "version": ver, "source_sha256": v["source_sha256"], "git": sha_git, **({"first_party": True} if a.first_party else {})})
        except BaseException:
            force_rmtree(out)  # no entry names it
            raise
    publication = None
    if committed.get("ok") and sha_git:
        _paused("git_publish")
        moved = publish_commit(*lay, sha_git, committed.get("head") or "", committed.get("pre"))
        publication = record_publication(a.id, ver, sha_git, moved)
        if publication.get("state") != "published":  # the version is made; its commit stays an object of the draft's history the branch does not name
            dirty = True
    return {"ok": True, "id": a.id, "version": ver, "dir": str(out), "files": len(v["files"]), "tier": v["tier"], "git": sha_git,
            "git_dirty": bool(dirty), **({"git_publication": publication.get("state")} if publication else {}), **beside,
            "next": "capability_build_test runs the tests next"}


def place(tmp: Path, out: Path) -> None:
    """A made package put in its place, under the state lock, for an entry that names it next. What lies there already is named by no entry (the
    caller checked the record under this lock, and every package is named in the entry that follows its placing under it): what a stop between
    the two left. It is taken out of the way whole first (renamed, then removed), so that nothing ever finds half of either."""
    assert holds_lock()
    fsync_tree(tmp)  # made in a sandbox: its files and folders durable before it is named, and named before the entry (review 41b, finding 10)
    if os.path.lexists(out):
        gone = out.with_name(f".{out.name}.gone-{os.getpid()}-{os.urandom(3).hex()}")
        os.replace(out, gone)
        force_rmtree(gone)
    _paused("place")
    os.replace(tmp, out)
    fsync_up(out, ROOT)


def cmd__inside(a):
    """Inside the sandbox of a build: build_inside, or what it would read outside its boundary ({needs})."""
    req = json.loads(sys.stdin.read())
    entered(req)
    try:
        out = build_inside(req)
    except Needed:
        out = None
    except Refused:
        # what is refused may be so only because a part of its code is not seen yet: that is asked about first. What it only reads changes no
        # refusal: nobody is asked for a yes that would be refused anyway
        if not set(NEEDS) - READS:
            raise
        out = None
    return {"ok": True, "needs": dict(NEEDS)} if NEEDS else out


def build_inside(req: dict) -> dict:
    """What a build reads and makes, in its sandbox (inside_build). "look": what it would use, and the space its copies may take; "make": the
    version in `tmp`, with copies of what it uses in the store, and its record."""
    d, tmp, cid, make = Path(req["draft"]), Path(req["tmp"]), req["id"], req["phase"] == "make"
    strange = foreign(d)  # first: a manifest that is a link out of the draft is not followed (review 39b, finding 1); outside, nothing is there
    need(not strange, "SOURCE_FOREIGN", "; ".join(strange[:5]), next_action="Put the file itself into the draft, or remove it.")
    m = read_json(d / "capability.json")
    need(isinstance(m, dict), "NO_MANIFEST", "capability.json missing")
    if is_mcp(m):
        program_needs(m)
    errs = validate_manifest(m, d)
    need(not errs, "MANIFEST_INVALID", "; ".join(errs), errors=errs)
    need(m["id"] == cid, "ID_MISMATCH", f"manifest id {m['id']} != {cid}")
    for py in d.rglob("*.py"):
        if ".git" in py.parts:
            continue
        try:
            compile(py.read_text(encoding="utf-8"), str(py), "exec")  # syntax check, writes nothing
        except SyntaxError as e:
            raise Refused("SYNTAX", f"{py.name}:{e.lineno}: {e.msg}", file=str(py), line=e.lineno)
    if not (req["first_party"] or session_of(m.get("permissions") or {})):  # what it reads outside is copied too: one question for all of it
        for r in read_roots_of(m):
            if not may_read(r, r):
                READS.add(os.path.normpath(r))
    capkit_sha = tree_sha(CAPKIT)
    shutil.copytree(d, tmp, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", RUNTIME_DIR), dirs_exist_ok=True)
    make_writable(tmp)  # the source may be an immutable (read-only) release; modes are fixed below
    need(read_json(tmp / "capability.json") == m, "CHANGED_WHILE_BUILDING", "capability.json changed while it was built; build again")
    spelled, by_names = {}, set()
    if is_mcp(m):
        kept = keep_code(m, tmp)
    elif req["first_party"] and session_of(m.get("permissions") or {}):
        # The maintainer's own in the person's session follow the system they are for (drift, with_copies), as every one that is served does. Asked
        # to hold copies like the others, no new GIMP could be built at all: its program is reached by its path, in a disk shown as it is (2026-12-24)
        kept = {"external": {}, "folders": {}}
    else:
        kept = {"external": file_hashes(used_outside(d, spelled=spelled, by_name=by_names, named=programs_named(m),
                                                            writes=[*(os.path.realpath(home(x)) for x in (m.get("permissions") or {}).get("roots", []))])), "folders": {}}
        packages, modules = user_packages([*(p for p in tmp.rglob("*.py")), *(p for p in kept["external"] if p.endswith(".py"))]) if m["runtime"]["command"][0] == "python3" else ([], [])
        packages, modules = [p for p in packages if may_read(p)], [p for p in modules if may_read(p)]
        kept["folders"].update({p: closure.folder_print(p) for p in packages})
        kept["modules"] = file_hashes(modules)
        if packages or modules:
            kept["py"] = sorted([*packages, *modules])
        for p in kept["external"]:
            e = closure.environment_of(p)
            if e and e not in kept["folders"] and may_read(e, e):
                kept["folders"][e] = closure.folder_print(e)
        names = sorted({*by_names, *(y for x in kept["external"] for y in spelled.get(x, ()))})
        if names:
            kept["runs"] = {"spelled": names, **({"path": sorted({os.path.dirname(x) for x in by_names}),
                                                  "named": {os.path.basename(x): os.path.realpath(x) for x in sorted(by_names)}} if by_names else {})}
    beside_programs(kept, m)
    if NEEDS:
        raise Needed
    external = kept["external"]
    beside = {"draft": str(d), **({"copied": len(kept["code"])} if kept.get("code") else {})}
    stood_on = {**{k: x for k, x in kept.items() if k != "sources"}, "folders": {p: x["content"] for p, x in kept["folders"].items()}}
    sha = hashlib.sha256((tree_sha_of_draft(tmp) + capkit_sha + (json.dumps(stood_on, sort_keys=True) if is_mcp(m) or external or kept["folders"] or kept.get("modules") else "")).encode()).hexdigest()
    first = req["first_party"] or sha in FIRST_PARTY.get(cid, [])
    perms = m.get("permissions") or {}
    need(first or not session_of(perms), "SESSION_FIRST_PARTY_ONLY",
         "it would run in the person's session (units, gui or the media profile), where it sees every file as it is and starts programs outside any sandbox: "
         "nothing an agent changes there after the person's yes could be kept from it. Only the maintainer's own capabilities run so",
         next_action="Make it work in the sandbox (no units, gui or profile): it reads copies of what it names, writes its own folders, and asks for the network if it needs it.")
    draft_v = {"manifest": m, "source_sha256": sha, "sees": SEES, **({"first_party": True} if req["first_party"] else {})}
    apart_ = held_apart(cid, draft_v, tier(m, first=first, external=external)["escalations"])
    snapshot = {}
    if apart_:
        own = os.path.realpath(ROOT / "work" / cid)  # its own, as its state folder is: what it makes for the person
        writes = [r for r in (os.path.realpath(home(x)) for x in perms.get("roots", [])) if not within(r, [own])]
        acts = [e for e in tier(m, first=first)["escalations"] if acts_beyond([e])]
        need(not (writes and acts), "PRIVILEGED_SHARED_WRITES",
             f"it may do more than an agent ({', '.join(acts)}) and would write {', '.join(writes)}, where agents "
             "write too: what lies there after the person's yes (a file it reads back as instructions) would act with what they allowed",
             next_action=f"Write results to its own folder ({own}) or its state folder ($OPENCODE_CAP_STATE), and drop the others from permissions.roots; or split it into one that writes the project "
                         "without network or secrets, and one allowed more that does not write it.")
        mounts = [*(os.path.realpath(home(x)) for x in perms.get("roots", [])), own, os.path.realpath(ROOT / "state" / cid), os.path.realpath(ROOT / "smoke" / cid)]
        both = sorted({r for r in read_roots_of(m) for w in mounts if within(r, [w]) or within(w, [r])})
        need(not both, "READ_WRITE_OVERLAP", f"it would read {', '.join(both)} as copies made at its build and also write there: what it or an agent writes there "
             "after the person's yes would be read as it is (2026-12-14, eighth review, finding 2)",
             next_action="Read from folders it does not write: keep what it writes in its own folder or $OPENCODE_CAP_STATE, and name only other folders in permissions.read_roots.")
        snapshot, beside["reads_not_there"], skipped = read_snapshot(read_roots_of(m))
        if skipped:
            beside["not_copied"] = skipped
        if not beside["reads_not_there"]:
            del beside["reads_not_there"]
        kept["read_copies"] = {}
        # what it reads is part of what it is: another key, another input, another version (seventh review, finding 10)
        sha = hashlib.sha256((sha + json.dumps({r: x.get("content") or x.get("sha256") for r, x in snapshot.items()}, sort_keys=True)).encode()).hexdigest()
    ver = f"{m['version']}-{sha[:12]}"
    if ver in req["known"]:
        return {"ok": True, "already": ver, "sha": sha, "beside": beside, "external": external}
    reads = sorted(snapshot)
    copying = external or kept["folders"] or kept.get("modules") or reads
    if not make:
        return {"ok": True, "want": copies_size({**kept, "reads": reads}) if copying else 0}
    shutil.copytree(CAPKIT, tmp / RUNTIME_DIR / "capkit", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    need(tree_sha(tmp / RUNTIME_DIR / "capkit") == capkit_sha, "RUNTIME_CHANGED", "capkit changed while building; build again")
    if copying:
        closure.BUDGET[:] = [int(req.get("budget") or 0)]  # what the one who started the build set aside for them
        try:
            if external or kept["folders"] or kept.get("modules"):
                kept["frozen"], kept["by_path"] = freeze(kept, m, tmp)
            for r in reads:  # what it reads, as it was when it was named in the version: what the person is asked about
                kept["read_copies"][r] = (closure.freeze_tree(r, snapshot[r], store_root()) if "content" in snapshot[r]
                                          else closure.freeze_file(r, store_root(), snapshot[r]["sha256"]))
        except closure.Moving as e:
            raise Refused("CHANGED_WHILE_BUILDING", f"{e} changed while it was copied into the version; build again") from None
        except closure.OverBudget:
            raise Refused("STORE_FULL", f"the copies of what it uses took more than was set aside for them ({copies_size(kept) >> 20} MB)",
                          next_action="Build again; if it is refused again, let go of versions no longer needed or raise OPENCODE_CAP_STORE_MAX_MB.") from None
    if external or kept["folders"] or kept.get("modules") or kept.get("data"):
        atomic_write_json(tmp / RUNTIME_DIR / AS_TESTED, closure.record_of({**external, **(kept.get("modules") or {})}, kept["folders"], kept.get("data") or []), 0o444)
    files = seal(tmp)
    v = {"dir": str(tmp), "manifest": m, "source_sha256": sha, "capkit_sha256": capkit_sha, "files": files, "sandbox": SANDBOX,
         **{k: kept[k] for k in ("external", "modules", "folders", "data", "links", "runs", "sources", "frozen", "by_path", "py", "read_copies") if kept.get(k)},
         **({"first_party": True} if req["first_party"] else {}), "sees": SEES}
    return {"ok": True, "version": ver, "v": v, "tier": tier_of(cid, v), "beside": beside}


def tree_sha_of_draft(tmp: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in tmp.rglob("*") if x.is_file() and x.relative_to(tmp).parts[0] != RUNTIME_DIR):
        h.update(str(p.relative_to(tmp)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def seal(d: Path) -> dict[str, str]:
    """Makes a package read-only and says what its files are. A link in it leads to something that is not its own, and is left alone."""
    files = {}
    for p in sorted(d.rglob("*")):
        if p.is_file() and not p.is_symlink():
            files[str(p.relative_to(d))] = closure.sha_file(p)
            p.chmod(0o555 if RUNTIME_DIR in p.parts and p.stat().st_mode & stat.S_IXUSR else 0o444)
    for p in sorted(d.rglob("*"), reverse=True):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o555)
    d.chmod(0o555)
    return files


def package_changed(v: dict) -> list[str]:
    d = Path(v["dir"])
    bad = []
    for f, h in v["files"].items():
        try:
            same = not (d / f).is_symlink() and closure.sha_file(d / f) == h
        except OSError:
            same = False
        if not same:
            bad.append(f)
    return bad + [f for f, target in (v.get("links") or {}).items() if not (d / f).is_symlink() or os.readlink(d / f) != target]


# What a person is told with a question, by kind of escalation, in the version that is asked now. A yes to an earlier wording does not cover what
# it left out (2026-12-14, fourth review: secrets were allowed before it said what a program can do with one).
TERMS = {"secrets": 3}  # 3 (2026-12-14, seventh review): it says what each entry is for


def terms(asks) -> dict:
    return {k: n for k, n in TERMS.items() if any(isinstance(a, dict) and a.get("kind") == k for a in asks)}


# What a person is asked to allow, and what a yes is compared with, is typed (review 41b, finding 8): each escalation is a kind and the exact
# names of what it reaches, {"kind": "reads", "names": ["/work/a", "/work/b"]}, carried as such through the build's tier (`asks`), the question,
# the approval record and the comparison. A set is the same set in any order (round 41: the ledger keeps keys sorted, and "secrets:pin,page" came
# back as "secrets:page,pin"); it is never read back out of a display string, where the one folder "/work/b,/work/a" and the two folders
# /work/a and /work/b are written alike. `escalations` stays beside it, for people to read and for what only asks of a kind.
SET_KINDS = ("reads", "secrets", "programs", "roots")  # those that name several things; profile and mcp-program name one, the rest none


def ask(kind: str, names=()) -> dict:
    return {"kind": kind, "names": [str(n) for n in names]}


def shown_ask(a: dict) -> str:
    """How an escalation is written for a person (and was compared, up to 0.2.12). A name of a set that holds a comma is quoted, so that what is
    written says how many there are; the comparison never reads this."""
    if a.get("names") is None:
        return str(a.get("unread") or a.get("kind"))
    if not a["names"]:
        return a["kind"]
    if a["kind"] not in SET_KINDS:
        return f"{a['kind']}:{a['names'][0]}"
    return a["kind"] + ":" + ",".join(json.dumps(n) if "," in n or n.startswith('"') else n for n in a["names"])


def ask_key(a) -> tuple | None:
    """What an escalation is, for comparing: its kind and the set of its names; None for what is not one (it neither needs nor grants)."""
    if not isinstance(a, dict) or not isinstance(a.get("kind"), str) or not isinstance(a.get("names"), list) or not all(isinstance(n, str) for n in a["names"]):
        return None
    return a["kind"], frozenset(a["names"])


def names_of(kind: str, v: dict) -> list[str]:
    """Every name a version can be asked about in a set of this kind: what its manifest declares (resolved as tier() resolves it), and what
    was found beside it at its build. Fixed by the version's bytes and build, whatever the projects are now."""
    p = v["manifest"].get("permissions") or {}
    if kind == "roots":
        return [os.path.realpath(home(r)) for r in p.get("roots", []) if isinstance(r, str)]
    if kind == "reads":
        return [*(os.path.realpath(home(r)) for r in p.get("read_roots", []) if isinstance(r, str)), *(v.get("origin") or [])]
    if kind == "secrets":
        return secret_names(p)
    if kind == "programs":
        return [str(x) for x in (v.get("external") or ())]
    return []


def read_as_sets(rest: str, names: list[str]) -> set:
    """The sets of the version's own names that, joined with commas, are written `rest`: up to two (more say nothing more)."""
    toks, known, out = rest.split(","), set(names), set()

    def go(i, acc):
        if len(out) > 1:
            return
        if i == len(toks):
            out.add(frozenset(acc))
            return
        for j in range(i + 1, len(toks) + 1):
            if ",".join(toks[i:j]) in known:
                go(j, [*acc, ",".join(toks[i:j])])
    go(0, [])
    return out


def legacy_ask(e, v: dict) -> dict:
    """An escalation as written by a kernel up to 0.2.12 (a display string), read against the version it was for. A set's names are only those
    the version can name (names_of): a string that reads as exactly one set of them is that set; one that reads as none, or as more than one
    (a name of the version that holds a comma), is no escalation at all: it neither needs nor grants, and the person is asked again."""
    kind, sep, rest = str(e).partition(":")
    if not sep:
        return ask(kind)
    if kind not in SET_KINDS:
        return ask(kind, [rest])
    sets = read_as_sets(rest, names_of(kind, v))
    return {"kind": kind, "names": sorted(next(iter(sets)))} if len(sets) == 1 else {"kind": kind, "names": None, "unread": str(e), "readings": len(sets)}


def asks_of(x: dict, v: dict) -> list[dict]:
    """The typed escalations of a tier or an approval: as written since 0.2.13 (`asks`), or read from the display strings of one written before."""
    if "asks" in x:
        return x["asks"] if isinstance(x["asks"], list) else []
    return [legacy_ask(e, v) for e in x.get("escalations") or []]


def approved(c: dict, ver: str, needs) -> bool:
    """A person said yes to these very bytes doing this, told what it means now. `needs`: typed escalations (asks); each is covered by one of the
    yes of the same kind and the same set of names. (Records of a kernel up to 0.2.1 name the version only, which carries 12 digits of the hash.)"""
    v = c["versions"][ver]
    sha, need_ = v.get("source_sha256"), terms(needs)
    want = [ask_key(a) for a in needs]
    if None in want:
        return False
    return any(x["version"] == ver and x.get("source_sha256", sha) == sha and set(want) <= {k for a in asks_of(x, v) if (k := ask_key(a))}
               and all((x.get("terms") or {}).get(k, 1) >= n for k, n in need_.items()) for x in c.get("approvals", []))


def cmd_test(a):
    reg = load()
    c = cap(reg, a.id)
    need(c["versions"], "NOT_BUILT", "nothing built yet; build first")
    ver = a.version or max(c["versions"], key=lambda v: c["versions"][v]["built"])
    v = c["versions"].get(ver)
    need(v, "VERSION_UNKNOWN", f"no version {ver}")
    pkg = Path(v["dir"])
    m = v["manifest"]
    # A test runs the version with the reach it asks for. Code that starts programs stays inside the sandbox (no network, nothing writable but its
    # roots), so it may be tested first; anything that opens the sandbox may not: for every caller (rights; until 0.2.13 only with --approved-only)
    grant = rights(a.id, m, "test", c=c, ver=ver, v=v)
    # its unit tests: a start of their own, decided for their own command (review 46b, finding 1: they ran on the server's grant, and launch_argv
    # found their program itself, after the gate): decided before anything of it runs
    tm = unit_of(m) if m["tests"].get("unit") else None
    unit_grant = rights(a.id, tm, "test", c=c, ver=ver, v=v) if tm else None
    logs = ROOT / "logs" / a.id / ver
    logs.mkdir(parents=True, exist_ok=True)
    report = {"id": a.id, "version": ver, "started": time.time(), "unit": None, "smoke": [], "tools_match": None}
    ok = True
    # 1. integrity: the package still has the bytes that were built
    bad = package_changed(v)
    if bad:
        ok = False
        report["integrity"] = {"ok": False, "changed": bad}
    # 2. unit tests inside the sandbox
    if ok and m["tests"].get("unit"):
        argv = launch_argv(tm, pkg, unit=run_unit("captest", a.id), grant=unit_grant, trial=True, v=v, speaks="plain")
        r = boundary.host_run(argv, home=HOMEDIR, capture_output=True, text=True, timeout=int((m.get("tests") or {}).get("timeout_s", 300)), stdin=subprocess.DEVNULL)
        (logs / "unit.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
        report["unit"] = {"ok": r.returncode == 0, "rc": r.returncode, "tail": (r.stdout + r.stderr)[-1500:], "log": str(logs / "unit.log")}
        ok = ok and r.returncode == 0
    # 3. start the server in its sandbox and check the tool list, smoke cases and health
    if ok:
        unit = run_unit("capsmoke", a.id)
        report["unit"] = unit
        probe = Probe(launch_argv(m, pkg, unit=unit, grant=grant, trial=True, v=v), timeout=int((m.get("tests") or {}).get("timeout_s", 120)))
        try:
            init = probe.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "capctl", "version": "1"}})
            tools = probe.tools()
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
                hint = undeclared("\n".join([text, *errs]), v) if errs else None
                errs += [hint] if hint else []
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
            boundary.stop_units(unit, home=HOMEDIR)
    running = c["versions"].get(c.get("active") or "", {}).get("manifest", {})
    if running and c["active"] != ver:
        kept = {json.dumps([x["tool"], x.get("arguments", {})], sort_keys=True) for x in m["tests"]["smoke"]}
        report["dropped_smoke"] = [x.get("name") or x["tool"] for x in running["tests"]["smoke"]
                                   if json.dumps([x["tool"], x.get("arguments", {})], sort_keys=True) not in kept] if running.get("tests") else []
        have, now = {t["name"] for t in running["tools"]}, {t["name"] for t in m["tools"]}
        report["tools_removed"] = sorted(have - now)
    report["ok"] = ok
    report["finished"] = time.time()
    atomic_write_json(logs / "test-report.json", report)
    with locked():
        reg = load()
        c = cap(reg, a.id)
        vv = c["versions"][ver]
        vv["status"] = "tested" if ok else "failed_tests"
        vv["test"] = {"ok": ok, "report": str(logs / "test-report.json"), "at": time.time(), "source_sha256": vv["source_sha256"]}
        if not ok:
            c["failures"].append({"version": ver, "stage": "test", "at": time.time(), "summary": _summary(report)})
        save(reg, {"op": "test", "id": a.id, "version": ver, "ok": ok})
    return {"ok": ok, "id": a.id, "version": ver, "report": str(logs / "test-report.json"), **{k: report.get(k) for k in ("tools_match", "tools_diff", "unit", "smoke", "error", "dropped_smoke", "tools_removed")}}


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


def run_unit(kind: str, cid: str) -> str:
    """The unit prefix of one probe, test or smoke run: its own, whatever else runs. Its units are stopped by this prefix
    (boundary.stop_units), so two runs of one capability in one second (two sessions, two test suites) never share it: the
    first to finish stopped the other's server, which then exited with nothing said (SERVER_EXITED, or a call that never
    answered)."""
    return f"opencode-capx-{kind}-{cid}-{int(time.time())}-{os.urandom(4).hex()}"


def server_config(c, ver):
    v = c["versions"][ver]
    m = v["manifest"]
    unit = f"opencode-capx-cap-{c['id']}-{ver.split('-')[-1][:8]}"
    return {"type": "local", "command": launch_argv(m, Path(v["dir"]), unit=unit, grant=rights(c["id"], m, "serve", c=c, ver=ver, v=v), v=v), "codemode": False,
            "timeout": {"startup": 60000, "catalog": 30000, "execution": int((m.get("resources") or {}).get("tool_timeout_ms", 1800000))}}


def runtime_stale(v: dict) -> str | None:
    """Why a version cannot run on the runtime it was tested with (None: it can). Vendored versions carry their capkit
    and the file hashes cover it; only packages built before vendoring depend on the live copy."""
    if (Path(v["dir"]) / RUNTIME_DIR / "capkit").is_dir():
        return None
    if v.get("capkit_sha256") == tree_sha(CAPKIT):
        return None
    return "the shared runtime (capkit) changed since this version was built and tested"


def namespace(server: str) -> str:
    """A server's name as it appears in tool names (core/src/tool/mcp.ts `namespace`)."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", server)


def tool_id(server: str, tool: str) -> str:
    return f"{namespace(server)}_{namespace(tool)}"


def check_names(c: dict, a, mine: set[str]) -> None:
    """Refuse a version whose server or tool names belong to something else that runs.

    The host drops both servers when two names become one namespace, and both tools when two become one name; and a
    capability registered under a configured server's name takes its place. So what decides is who owns a name, never
    what the name looks like: a server "media_x" with a tool "look" and a capability "media" with a tool "x_look" meet
    in media_x_look (until 0.1.9 every name starting with "media_" was taken for the capability's own).

    --existing: {"servers": [{"name", "owner"}], "tools": [{"id", "owner"}]} from the running host; owner "self" is the
    version of this capability that runs now. --existing-tools: bare names, from a command line without a host; the
    running version's own tools are then known from the registry."""
    if a.existing:
        host = json.loads(a.existing)
        for s in host.get("servers", []):
            need(s["owner"] == "self" or namespace(s["name"]) != namespace(c["id"]), "SERVER_NAME_COLLISION",
                 f"the name {c['id']} belongs to {s['owner']}: MCP server {s['name']!r} is already there, and activating would replace it",
                 next_action="Give the capability another id (capability_create), or use the server that has the name.")
        taken = {t["id"]: t["owner"] for t in host.get("tools", []) if t["owner"] != "self"}
    else:
        running = c["versions"].get(c.get("active") or "") if c.get("state") == "active" else None
        own = {tool_id(c["id"], t["name"]) for t in running["manifest"]["tools"]} if running else set()
        taken = {n: "another tool" for n in json.loads(a.existing_tools or "[]") if n not in own}
    clash = sorted(mine & set(taken))
    need(not clash, "TOOL_NAME_COLLISION", "tool names already taken: " + ", ".join(f"{n} ({taken[n]})" for n in clash[:8]),
         next_action="Rename the tool in server.py and capability.json, then build and test again.")


def cmd_plan(a):
    """What activation needs: the exact server config, and every precondition checked again (tests passed for these
    exact bytes, approval for escalations, no tool-name collision with tools of other owners)."""
    reg = load()
    c = cap(reg, a.id)
    need(c["state"] != "quarantined" or a.force or a.resume, "QUARANTINED", f"{a.id} is quarantined: {c.get('quarantine_reason')}",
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
    t = preconditions(a.id, c, ver, resume=a.resume, force=a.force)
    mine = {tool_id(a.id, x["name"]) for x in v["manifest"]["tools"]}
    check_names(c, a, mine)
    return {"ok": True, "id": a.id, "version": ver, "previous": c.get("active"), "server": a.id, "config": server_config(c, ver), "mcp": is_mcp(v["manifest"]),
            "expected_tools": sorted(mine), **uses(v), "tier": t, "base": {"active": c.get("active"), "state": c["state"]},
            **({"warning": f"{ver} was tripped by the breaker: {v['tripped']['reason'][:300]}"} if v.get("tripped") else {})}


def cmd_commit(a):
    """Switch a version on: THE ONE ACTIVATION PROTOCOL (above, "the one serving authority"), whoever asks.
    With --token (a host: the plugin instance, --owner its pid, holding its instance lock) the transition is begun: PENDING, durable before
    anything serves it; the host runs it as a trial, and `verified` makes it what the record serves once it came up healthy.
    Without (a maintainer, outside any host) capctl runs the whole of it itself (administer): pending, the version run and checked as a host
    checks it, verified; one that does not come up is reverted, and what was served stays served (until 0.2.13 this made it active at once).
    With --expect (the version that was served when it was planned; "-" for none) the change is refused when something else was activated
    meanwhile: every open folder has its own host."""
    evidence = json.loads(a.evidence or "{}")
    if not a.token:
        return administer(a.id, a.version, resume=a.resume, force=a.force, expect=a.expect, expect_state=a.expect_state, evidence=evidence)
    with locked():
        reg = load()
        owner = {**(process(a.owner) or {"pid": a.owner}), "token": a.token}
        p = begin(reg, a.id, a.version, owner, evidence=evidence, expect=a.expect, expect_state=a.expect_state, resume=a.resume, force=a.force)
        return {"ok": True, "id": a.id, "pending": a.version, "previous": p["previous"]}


def cmd_verified(a):
    """The host that began a transition (its --token) saw its version come up healthy: it becomes what the record serves (finish), once its
    owner, its preconditions and the admission are checked again, for the trial has run meanwhile."""
    with locked():
        reg = load()
        finish(reg, a.id, a.version, a.token)
        return {"ok": True, "id": a.id, **readback(reg, reg["caps"][a.id])}


def cmd_caps(a):
    """The capabilities as the record keeps them, read of the ledger and checked whole (main): what a host routes by (plugin registered)."""
    return {"ok": True, "caps": load()["caps"]}


def cmd_state(a):
    """What the record says about a capability: the ledger, read and checked whole before anything is answered (main), and what it leaves."""
    reg = load()
    c = cap(reg, a.id)
    drift = [x for x in legacy_drift(reg) if x["id"] == a.id]
    return {"ok": True, "id": a.id, **readback(reg, c), **({"legacy_drift": drift} if drift else {})}


def cmd_restore(a):
    """An activation that did not count is ended: the record goes on serving what it served (its transition ended, one change). With --failed the
    version did not come up healthy (plugin activate): a new version is marked so, with its failure; the version that was served already, started
    again, keeps its record and stays served, with the failure noted (review 41b, finding 11). Without, it passed its tests and did nothing wrong
    (its owner withdrew it), so it can be activated again. Nothing under way for that version: nothing to end, and the answer says what is served."""
    with locked():
        reg = load()
        c = cap(reg, a.id)
        p = pending_of(c)
        if p and p["version"] == a.version:
            mine = a.token and (p.get("owner") or {}).get("token") == a.token
            need(mine or not owner_alive(p.get("owner")), "BUSY", f"{a.id} {a.version} is being switched on by another OpenCode")
            end_pending(c, "failed" if a.failed else "withdrawn" if mine else "interrupted", a.reason or "")
            save(reg, {"op": "activation_reverted", "id": a.id, "version": a.version, "active": c.get("active"), "reason": (a.reason or "")[:500],
                       **({"failed": True} if a.failed else {})})
        return {"ok": True, "id": a.id, **readback(reg, c)}


def cmd_fail(a):
    with locked():
        reg = load()
        c = cap(reg, a.id)
        if a.version in c["versions"]:
            c["versions"][a.version]["status"] = "failed_activation"
        c["failures"].append({"version": a.version, "stage": a.stage or "activation", "at": time.time(), "summary": a.reason[:1000]})
        save(reg, {"op": "activation_failed", "id": a.id, "version": a.version, "reason": a.reason[:500]})
    return {"ok": True}


def cmd_control(a):
    if a.op in ("enable", "unquarantine"):
        c = cap(load(), a.id)
        if c.get("active") and c["state"] != "active" and (a.op == "enable" or c["state"] == "quarantined"):
            # what it serves again is switched on as every version is (administer): it comes up first, under the admission
            r = administer(a.id, c["active"], resume=True, evidence={"why": a.op})
            return {**r, "op": a.op, "state": "active"}
    with locked():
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
            ok = [x for x, v in c["versions"].items() if v["status"] in ("tested", "retired", "active") and not cannot_run(v)]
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
            # What the running version promises the person (its manifest's `keeps`) holds for the one that replaces it by itself: on
            # 2026-12-23 the breaker went from GIMP 0.1.18 to 0.1.17, which works without a window, and the person saw nothing being
            # painted. Naming a version still works.
            keeps = c["versions"].get(c.get("active"), {}).get("manifest", {}).get("keeps") or {}
            unusable = {x: cannot_run(c["versions"][x]) or (c["versions"][x].get("tripped") and "tripped by the breaker: "
                                                               + c["versions"][x]["tripped"]["reason"][:120])
                        or (keeps and version_key(x) < version_key(keeps["from"]) and f"it does not keep the promise that {keeps['promise']}") for x in older}
            cands = sorted((x for x in older if not unusable[x]), key=lambda x: c["versions"][x].get("activated") or 0, reverse=True)
            need(a.version or cands, "NO_ROLLBACK_TARGET", "no earlier version that can run as tested"
                 + (f" ({len(unusable)} older: {'; '.join(f'{x}: {r}' for x, r in unusable.items() if r)[:300]})" if older else ""))
            return {"ok": True, "id": a.id, "target": a.version or cands[0]}
        else:
            raise Refused("OP_UNKNOWN", op)
        save(reg, {"op": op, "id": a.id, "version": a.version, "reason": a.reason})
        out["state"] = c["state"]
        return out


def source_yes(cid: str, rec: dict) -> None:
    """The person let it read these, outside its project, by their names (the question's source_reads; for the person's own python packages, the
    modules it is for: source_select). What the yes covers is what is copied now, under it: each is copied (snapshot) and the record keeps the hash
    of that copy. A build uses a copy of its own only if it is the same (mount_approved): what changes after the yes is asked about again, and is
    not read into a version before (review 39b, finding 3). What the question named is all a yes is for: nothing is looked up in its place."""
    cap(load(), cid)
    paths = sorted({os.path.normpath(home(x)) for x in rec.get("paths") or [] if isinstance(x, str) and os.path.isabs(home(x))})
    need(paths, "SOURCE_PATHS_MISSING", "a yes for what lies outside the project names what it is for: the paths of the question (source_reads)",
         next_action="Record the paths of the SOURCE_APPROVAL_REQUIRED that asked about them (capability_build_test does).")
    given = rec.get("select") if isinstance(rec.get("select"), dict) else {}
    select = {p: sorted(str(x) for x in given[p]) for p in paths if isinstance(given.get(p), list)}
    shots, hashes = Snapshots(), {}
    try:
        for p in paths:
            hashes[p] = shots.take(p, select.get(p))["hash"]
    finally:
        shots.drop()
    rec.pop("stamps", None)
    rec.update({"paths": paths, "snapshots": hashes, **({"select": select} if select else {})})


def asked(rec: dict, v: dict) -> list[dict]:
    """The typed escalations an approval being recorded is for. Given typed (`asks`), they are taken as they are, each checked to be a kind and a
    list of names. Given as display strings only (a host or a maintainer of before 0.2.13), each is read as a record of before is read (legacy_ask):
    one that reads as more than one set is refused, for nobody can say which the person allowed; one that names nothing of the version grants
    nothing (as before, when it never equalled what the version asked)."""
    if "asks" in rec:
        given = rec["asks"]
        need(isinstance(given, list) and all(ask_key(x) for x in given), "BAD_RECORD",
             'asks is a list of {"kind": "...", "names": ["...", ...]}, as the version\'s tier says')
        return [ask(x["kind"], x["names"]) for x in given]
    read = [legacy_ask(e, v) for e in rec.get("escalations") or []]
    unclear = [x["unread"] for x in read if x.get("names") is None and x.get("readings", 0) > 1]
    need(not unclear, "APPROVAL_AMBIGUOUS", f"{', '.join(unclear)} can be read as more than one set of what {rec.get('version')} names (a name holds a comma): "
         "nobody can say which was allowed", next_action="Record it with asks, the typed escalations of the version's tier (capability_escalate does).")
    return [ask(x["kind"], x["names"]) for x in read if x.get("names") is not None]


def cmd_record(a):
    """failure / fix / lesson / approval records, each tied to a version (and a commit and trace call when known)."""
    rec = json.loads(a.record)
    if rec.get("kind") == "source":
        source_yes(a.id, rec)
    with locked():
        reg = load()
        c = cap(reg, a.id)
        kind = rec.pop("kind")
        rec["at"] = time.time()
        key = {"failure": "failures", "fix": "fixes", "lesson": "lessons", "approval": "approvals", "source": "sources_allowed"}[kind]
        if kind == "failure":
            msg, code = str(rec.get("message") or ""), rec.get("code")
            rec.setdefault("summary", (msg if code and msg.startswith(code) else ": ".join(str(x) for x in (code, msg) if x))[:300] or None)
            c["consecutive_failures"] = c.get("consecutive_failures", 0) + 1
            c["failures"] = (c["failures"] + [rec])[-200:]
        else:
            if kind == "approval":
                need(rec.get("version") in c["versions"], "VERSION_UNKNOWN", f"no version {rec.get('version')}")
                untold = [n for n, why in secret_purposes(c["versions"][rec["version"]]["manifest"].get("permissions") or {}).items() if not said_what_for(why)]
                need(not untold, "SECRET_PURPOSE_MISSING", f"{rec['version']} does not say what {', '.join(untold)} {'is' if len(untold) == 1 else 'are'} for: "
                     "nobody can be asked about it", next_action="Say what each is for in permissions.secrets ({name: what for}), build and ask again.")
                rec["asks"] = asked(rec, c["versions"][rec["version"]])
                rec["escalations"] = [shown_ask(x) for x in rec["asks"]]
                rec["source_sha256"] = c["versions"][rec["version"]].get("source_sha256")
                rec["terms"] = terms(rec["asks"])  # what this kernel's question says
            c[key] = (c.get(key, []) + [rec])[-200:]
            if kind == "fix":
                c["consecutive_failures"] = 0
        if kind == "success":
            c["consecutive_failures"] = 0
        save(reg, {"op": "record", "id": a.id, "kind": kind, "record": rec})
        v = c["versions"].get(rec.get("version") or "")
        adapter = kind == "failure" and v and not is_mcp(v["manifest"])
        return {"ok": True, "kind": kind, "consecutive_failures": c.get("consecutive_failures", 0),
                **({"undeclared": hint} if kind == "failure" and v and (hint := undeclared(str(rec.get("message") or ""), v)) else {}),
                **({"draft": c.get("draft"), "moved": [x["name"] for x in outside(dict.fromkeys(drift(v)))]} if adapter else {})}


def cmd_requirements(a):
    """What a version needs a person's yes to now (requirements), and whether a recorded yes covers it: the question capability_escalate asks
    (review 48b, finding 2: it read the tier the build recorded, and asked about an interpreter where it no longer is). Changes nothing."""
    c = cap(load(), a.id)
    v = (c.get("versions") or {}).get(a.version)
    need(v, "VERSION_UNKNOWN", f"{a.id} has no version {a.version}")
    t = requirements(a.id, v)
    return {"ok": True, "id": a.id, "version": a.version, "tier": t, "approved": t["tier"] == "auto" or approved(c, a.version, t["asks"])}


def cmd_success(a):
    with locked():
        reg = load()
        c = cap(reg, a.id)
        if c.get("consecutive_failures"):
            c["consecutive_failures"] = 0
            save(reg, {"op": "success", "id": a.id})
    return {"ok": True}


def cmd_inspect(a):
    reg = load()
    ids = [a.id] if a.id else sorted(reg["caps"])
    out = []
    for cid in ids:
        c = cap(reg, cid)
        vers = {k: {kk: v.get(kk) for kk in ("status", "built", "activated", "tier", "git", "git_dirty", "git_publication", "source_sha256", "dir", "test", "tripped")}
                for k, v in c["versions"].items()}
        act = c["versions"].get(c.get("active") or "", {})
        # what `desired` would answer for it now; a state "needs_approval" written by a kernel up to 0.1.7 keeps its note
        gap = approval_gap(c) if c.get("state") == "active" and c.get("active") in c["versions"] else c.get("needs_approval")
        p = pending_of(c)
        out.append({"id": cid, "state": c["state"], "active": c.get("active"), "pinned": c.get("pinned"), "draft": c.get("draft"),
                    **({"pending": {"version": p["version"], "since": p.get("at"), "by": (p.get("owner") or {}).get("pid"), "alive": owner_alive(p.get("owner"))}} if p else {}),
                    **({"withheld": gap} if gap else {}),
                    **({"legacy": said} if act and (said := legacy_view(cid, act)) else {}),
                    "description": c.get("description") or (act.get("manifest") or {}).get("description"),
                    "tools": [t["name"] for t in (act.get("manifest") or {}).get("tools", [])],
                    "permissions": (act.get("manifest") or {}).get("permissions"), "side_effects": (act.get("manifest") or {}).get("side_effects"),
                    "versions": vers, "consecutive_failures": c.get("consecutive_failures", 0),
                    "last_failures": c["failures"][-5:], "fixes": c.get("fixes", [])[-5:], "lessons": c.get("lessons", [])[-10:],
                    "quarantine_reason": c.get("quarantine_reason"),
                    "origin": (act.get("manifest") or {}).get("provenance"),
                    **({"program": act["manifest"]["runtime"]["command"]} if act and is_mcp(act["manifest"]) else {}), **({"outside": outside(act["external"])} if act.get("external") else {}),
                    **({"drift": [x["name"] for x in outside(dict.fromkeys(drift(act)))], "source_moved": [x["name"] for x in outside(dict.fromkeys(source_moved(act)))]} if act else {}),
                    "approvals": [{k: x.get(k) for k in ("version", "escalations", "asks", "approved_via", "at") if k in x} for x in c.get("approvals", [])[-5:]],
                    "tests": [x.get("name") or x["tool"] for x in ((act.get("manifest") or {}).get("tests") or {}).get("smoke", [])],
                    "rollback_to": next(iter(sorted((k for k, v in c["versions"].items() if k != c.get("active") and v["status"] in ("retired", "tested")
                                                     and not v.get("tripped") and not cannot_run(v)), key=lambda k: c["versions"][k].get("activated") or 0, reverse=True)), None),
                    "reload": "hot (MCP server swap, no OpenCode restart)"})
    moved = legacy_drift(reg)
    return {"ok": True, "registry": str(reg_path()), "ledger": ledger().verify(), "capabilities": out,
            **({"legacy_drift": moved} if moved else {})}


def approval_gap(c: dict) -> dict | None:
    """What keeps an active capability from being served now, or None. The rules apply to what is already active too:
    it is classified again with today's checks, and escalations need an approval recorded for that version."""
    v = c["versions"][c["active"]]
    gone = None if runtime_stale(v) else cannot_run(v)  # one from before versions carried their runtime goes on as it did; it is no target to switch to
    if gone:
        return {"version": c["active"], "needs_approval_for": [], "changed": gone}
    t = requirements(c["id"], v)
    if t["tier"] == "auto" or approved(c, c["active"], t["asks"]):
        return None
    return {"version": c["active"], "needs_approval_for": t["escalations"], "asks": t["asks"], "findings": t.get("code_exec_findings")}


def cmd_desired(a):
    """The servers the plugin should register now: active, not disabled or quarantined, with their configs.

    This is a question: it changes nothing of what was decided (it may write the checkpoint from the ledger: current). Until 0.1.7 it wrote state
    "needs_approval" for every capability it withheld; asked from the wrong place once (see account_home), that took gimp out of production. A
    withheld capability is in the answer and in `inspect`, and it is served again as soon as what holds it back is gone:
    - an approval its escalations need (approval_gap);
    - a package that is not what was published (its files, or its digest: tree_sha256): it was changed after it was built (PACKAGE_CHANGED);
    - an older host that runs (hosts.py), while this would serve another version of it than that host's kernel serves (OLDER_HOST_RUNNING): the
      two would serve different versions side by side. What both serve alike stays served.
    - where the older kernel has its registry here and exclusion is not established at the configuration (admission_problem: an older host may
      start at any moment), a version other than the one the older kernel serves of it (ADMISSION_NOT_ESTABLISHED).
    What is served is what the record says, checked whole before this answers (main): a record broken anywhere serves nothing. With it goes what
    the admission was decided from (admission_answer: what this answer looked at, each before it was read): a host asks again once any of it changed
    (review 43b, finding 4; review 44b, finding 6)."""
    reg = load()
    drift = legacy_drift(reg)
    legacy = bool(reg["caps"]) and legacy_paths()["registry"].exists()
    older = older_hosts() if legacy else {}
    # the admission decided here, and with it exactly what it was decided from, each looked at before it was read (review 44b, finding 6)
    why, watch = admission_answer(reg)
    unadmitted = why if legacy and not older else None
    theirs = legacy_serves() if older or unadmitted else {}
    out, withheld = {}, {}
    for cid, c in reg["caps"].items():
        if c.get("state") == "active" and c.get("active") in c["versions"]:
            gap = approval_gap(c)
            if gap:
                withheld[cid] = gap
                continue
            v = c["versions"][c["active"]]
            bad = published_changed(v)
            if bad:
                withheld[cid] = {"version": c["active"], "code": "PACKAGE_CHANGED", "message": f"its package is not what was published: {', '.join(bad[:5])}",
                                 "next_action": "capability_build_test makes a new version of it; the changed one is not started"}
                continue
            if older and theirs.get(cid) != c["active"]:
                pid = sorted(older)[0]
                withheld[cid] = {"version": c["active"], "code": "OLDER_HOST_RUNNING",
                                 "message": f"OpenCode process {pid} serves {cid} {theirs.get(cid) or '(nothing)'} with the older kernel: {c['active']} is not served beside it",
                                 "next_action": f"Quit or restart OpenCode process {', '.join(sorted(older))}; it then starts with this kernel.", "hosts": sorted(older)}
                continue
            if unadmitted and theirs.get(cid) != c["active"]:
                withheld[cid] = {"version": c["active"], "code": "ADMISSION_NOT_ESTABLISHED",
                                 "message": f"the older kernel serves {cid} {theirs.get(cid) or '(nothing)'} from its registry, and {unadmitted}: {c['active']} is not served beside what it may serve",
                                 "next_action": "Once every OpenCode of this account loads this kernel, `capctl admission --establish` (the go-live runs it)."}
                continue
            try:
                config = server_config(c, c["active"])
            except Refused as e:  # it does not start (shared_writes): withheld, with what to do, and the others are served
                withheld[cid] = {"version": c["active"], "code": e.code, "message": e.message, **e.extra}
                continue
            out[cid] = {"mcp": is_mcp(v["manifest"]), "version": c["active"], "config": config,
                        "expected_tools": sorted(tool_id(cid, t["name"]) for t in v["manifest"]["tools"]), **uses(v),
                        **({"legacy": said} if (said := legacy_view(cid, v)) else {})}
    return {"ok": True, "servers": out, "withheld": withheld, **({"legacy_drift": drift} if drift else {}), **({"older_hosts": sorted(older)} if older else {}),
            **({"admission_watch": watch} if watch else {})}


def published_changed(v: dict) -> list[str]:
    """What of a version's package is not what was published: its named files, and where its record has one, its whole folder's digest (a file
    added, or one its files map never named). A record that names no files cannot be checked: it is not served."""
    if not isinstance(v.get("files"), dict):
        return [f"{v.get('dir')} (its record names none of its files, so it cannot be checked)"]
    bad = package_changed(v)
    if not bad and v.get("tree_sha256"):
        try:
            same = tree_digest(v["dir"]) == v["tree_sha256"]
        except OSError:
            same = False
        if not same:
            bad = [f"{v['dir']} (a file added, removed or changed)"]
    return bad


def cmd_register(a):
    """Register an existing package directory (first-party capabilities such as gimp and kdenlive) as a draft source."""
    src = Path(a.source).resolve()
    strange = [x for x in foreign(src) if not x.startswith(".git:")]  # a manifest that is a link out of it is not followed (review 39b, finding 1)
    need(not strange, "SOURCE_FOREIGN", "; ".join(strange[:5]))
    m = json_nofollow(src / "capability.json")
    need(m, "NO_MANIFEST", f"{src}/capability.json missing")
    with locked():
        reg = load()
        c = cap(reg, m["id"], create=True)
        c["draft"] = str(src)
        c["description"] = m.get("description")
        save(reg, {"op": "register", "id": m["id"], "source": str(src)})
    return {"ok": True, "id": m["id"], "draft": str(src)}


class at_root:
    """The registry of another root, for the one operation that spans two."""

    def __init__(self, root):
        self.root = Path(root)

    def __enter__(self):
        global ROOT
        self.was, ROOT = ROOT, self.root
        try:
            take_over()  # its own state, before its lock is taken
        except BaseException:
            ROOT = self.was
            raise

    def __exit__(self, *_):
        global ROOT
        ROOT = self.was


def cmd_import(a):
    """Take a project's tested version into this registry as it is: the same bytes under the same name, to be tested and approved here. Building it
    again could only make something else of it (2026-12-14 review: what the person was asked about and what ran for every project were two builds)."""
    with at_root(a.from_root):
        c = cap(load(), a.id)
        need(a.version in c["versions"], "VERSION_UNKNOWN", f"no version {a.version} of {a.id}")
        v, home_dirs, draft = json.loads(json.dumps(c["versions"][a.version])), project_dirs(), c.get("draft")
    gone = package_changed(v)
    need(not gone, "PACKAGE_CHANGED", f"package files changed after build: {', '.join(gone[:5])}")
    need(not cannot_run(v), "PROGRAM_CHANGED", f"{a.version} cannot run as it was tested: {cannot_run(v)}")
    src, p = Path(v["dir"]), v["manifest"].get("permissions") or {}
    v.pop("first_party", None)
    # it goes on seeing the project it came from only where it works with it
    texts = {home(x) for f in src.rglob("*.py") if f.relative_to(src).parts[0] != RUNTIME_DIR for x in literals(f)}
    needs = [*(v.get("external") or {}), *(os.path.realpath(home(r)) for r in p.get("roots", [])), *((v.get("runs") or {}).get("shown") or []), *(x for x in texts if x.startswith("/"))]
    v["origin"] = [d for d in home_dirs if any(within(os.path.normpath(x), [d]) for x in needs)]
    if v["origin"]:
        v["runs"] = {**(v.get("runs") or {}), "shown": sorted({*((v.get("runs") or {}).get("shown") or []), *v["origin"]})}
    t = requirements(a.id, v)  # what it needs there now: what the person is asked about, and what the yes there is compared with
    if a.look:
        return {"ok": True, "id": a.id, "version": a.version, "tier": t, "origin": v["origin"]}
    out = packages_dir() / a.id / a.version
    with locked():
        reg = load()
        known = reg["caps"].get(a.id)
        need(not known or (known.get("shared_from") or {}).get("root") == str(a.from_root) and known["state"] != "active", "EXISTS", f"{a.id} exists here")
        had = (known or {}).get("versions", {}).get(a.version)
        placed = False
        if had:  # recorded here already (an earlier share): its package is kept as it is, never replaced
            need(not published_changed(had), "PACKAGE_CHANGED", f"{a.id} {a.version} here is not what was published")
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(f".build-{os.urandom(4).hex()}")
            try:
                shutil.copytree(src, tmp, symlinks=True)
                need(not package_changed({**v, "dir": str(tmp)}), "PACKAGE_CHANGED", "the copy differs from the version")
                place(tmp, out)
                placed = True
            finally:
                if os.path.lexists(tmp):
                    force_rmtree(tmp)
        c = cap(reg, a.id, create=True)
        c["draft"], c["description"] = draft, v["manifest"].get("description")
        c["shared_from"] = {"root": str(a.from_root), "version": a.version}
        if not had:
            c["versions"][a.version] = {**{k: x for k, x in v.items() if k not in ("test", "activated", "tripped")}, "dir": str(out), "status": "built", "tier": t,
                                        "tree_sha256": tree_digest(out)}
        c["state"] = "built"
        try:
            save(reg, {"op": "import", "id": a.id, "version": a.version, "source": str(src), "source_sha256": v["source_sha256"]})
        except BaseException:
            if placed:
                force_rmtree(out)  # no entry names it
            raise
    return {"ok": True, "id": a.id, "version": a.version, "tier": t}


def alive(owner: dict | None) -> bool:
    """Whether the process that began something is still the one under that number."""
    return bool(owner) and owner == process(owner.get("pid"))


def process(pid) -> dict | None:
    try:
        began = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19]
        return {"pid": int(pid), "began": began, "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    except (OSError, ValueError, TypeError, IndexError):
        return None


def cmd_share(a):
    """The project's side of handing a capability to the account. `begin` is written before anything is done there, `end` after: whatever
    happens between, the project's entry keeps serving it, and settle_share knows from the two registries which way it went."""
    with locked():
        reg = load()
        c = cap(reg, a.id)
        if a.step == "begin":
            need(c["state"] == "active" and c.get("active") == a.version, "CHANGED_MEANWHILE", f"{a.id} {a.version} is not what runs in this project")
            need(not alive((c.get("sharing") or {}).get("owner")) or c["sharing"]["owner"]["pid"] == a.owner, "BUSY", f"{a.id} is being shared from another window")
            c["sharing"] = {"version": a.version, "owner": process(a.owner), "at": time.time()}
            save(reg, {"op": "share_begun", "id": a.id, "version": a.version})
            return {"ok": True, "id": a.id}
    return {"ok": True, "id": a.id, "shared": settle_share(a.id, a.account)}


def settle_share(cid: str, account: str) -> bool:
    """True when the account has it running: then the project's entry steps back. Else what was begun there is taken away again."""
    here = str(ROOT)
    version = (load()["caps"][cid].get("sharing") or {}).get("version")
    with at_root(account), locked():
        reg = load()
        c = reg["caps"].get(cid) or {}
        mine = (c.get("shared_from") or {}).get("root") == here
        done = mine and c.get("state") == "active" and c.get("active") == version
        if mine and not done and not any(v.get("activated") for v in c["versions"].values()):
            dirs = [Path(v["dir"]) for v in c["versions"].values()]
            del reg["caps"][cid]
            save(reg, {"op": "share_undone", "id": cid, "version": version, "active": None})
            for d in dirs:  # named by no entry from here on: a package is taken away only after the entry that lets it go
                force_rmtree(d)
    with locked():
        reg = load()
        c = reg["caps"][cid]
        if c.pop("sharing", None):
            if done:
                c["state"] = "disabled"
            save(reg, {"op": "shared" if done else "share_undone", "id": cid, "version": version, **({"reason": "every project has it now"} if done else {})})
    return done


@contextmanager
def rooted(root: Path):
    """THIS process's commands on another registry root of the account for a while (a project's, by the account's admission): its state lock,
    its fence. Nothing is taken over there."""
    global ROOT
    was, ROOT = ROOT, Path(root)
    try:
        yield
    finally:
        ROOT = was


def cmd_admission(a):
    """Exclusion of older hosts, established at the one thing every one of them needs, at EVERY registry root of the account (THE FENCE, above;
    "every registry an older kernel can use", above; hosts.py "ADMISSION"; review 41b, finding 6; review 42b, findings 7 and 8; review 43b, finding 2).
    --establish [--config FILE ...]: the go-live's step, once every OpenCode of the account was stopped or restarted with this kernel. The
      configuration files (default: the account's global ones; with --config, these besides) must start no older kernel and must LOAD this
      kernel's protocol for this root (hosts.loads: the plugin directory Core loads, its entry a host of this protocol, its capctl one too, on this
      root); no older host may run, of the account's root or of any project's. Then the fence is laid at the account's root and at every project
      registry root (an older registry put aside, unchanged; where there is none, none can be begun) and that is recorded (one entry); the older
      hosts are looked for once more after it, and where one started meanwhile the fences laid are lifted again and nothing is established.
      From then on every change that serves a version checks all of it again (admit), and `desired` too; a project root made later is fenced at
      its first change that serves a version (admit). In a project's root: its own fence, where the account's admission holds (admit does the
      same by itself).
    --release: the way back to an older kernel: refused while a host of this kernel runs or an activation is under way, in the account or any of
      its projects (they serve what the older kernel may not), then every fence is lifted (each older registry back, as it was) and that is
      recorded. Switch the configuration back after it, and only then start an OpenCode.
    Without either: what holds now."""
    acct = account_root()
    files = list(dict.fromkeys([*(os.path.abspath(f) for f in (a.config or [])), *hosts.global_configs({"HOME": HOMEDIR})]))
    projects = registry_roots(acct)[1:]
    if not a.establish and not a.release:
        doc = load()
        return {"ok": True, "established": ((account_state() if is_project() else doc).get("admission") or None),
                "problem": admission_problem(doc) if (account_state() if is_project() else doc).get("admission") else None,
                "fence": fence_state(), "projects": {p.name: fence_state(p) for p in projects}, "configs": governed(doc),
                "older_hosts": sorted(older_hosts(projects)), "hosts": hosts.new_hosts(acct)}
    if is_project():
        need(a.establish, "NOT_AN_ACCOUNT_ROOT", f"{ROOT} is a project's registry: the release is the account's ({acct}), and lifts every fence of it")
        with locked():
            settled = settle_fence()
            why = account_problem(account_state())
            need(why is None, "ADMISSION_NOT_ESTABLISHED", f"the account's admission does not hold ({why}): a project's registry is fenced by it",
                 next_action=f"`capctl admission --establish` at the account ({acct}) fences every project's registry with it.")
            if not fence_state()["fenced"]:
                exclude("establishing exclusion", fence_token())
            return {"ok": True, "fence": fence_state(), **({"settled": settled} if settled else {})}
    with locked(), ExitStack() as held:
        for p in projects:  # every project's state lock, for the whole of it: no change there fences or serves meanwhile
            with rooted(p):
                held.enter_context(locked())
        settled = settle_fence()
        reg = load()
        if a.release:
            busy = sorted(cid for cid, c in reg["caps"].items() if pending_of(c))
            for p in projects:
                with rooted(p), locked():
                    settled += settle_fence()
                    busy += sorted(f"{cid} (project {p.name})" for cid, c in load()["caps"].items() if pending_of(c))
            need(not busy, "BUSY", f"an activation is under way: {', '.join(busy)}")
            running = hosts.new_hosts(acct)
            need(not running, "HOSTS_RUNNING", f"OpenCode process {', '.join(running)} runs this kernel: it serves what the older kernel may not",
                 next_action="Stop every OpenCode of this account first (opencode.service and every TUI), then release, switch the configuration back, start.")
            lifted = []
            for p in projects:  # the projects' first: a stop between leaves the account's admission recorded, and a project unfenced serves only what its older kernel serves
                with rooted(p), locked():
                    if fence_state()["fenced"]:
                        lift_fence()
                        lifted.append(p.name)
            lift_fence()
            if reg.pop("admission", None) is not None:
                save(reg, {"op": "admission_released", **({"projects": lifted} if lifted else {})})
            return {"ok": True, "released": True, "fence": fence_state(), **({"projects": lifted} if lifted else {}), **({"settled": settled} if settled else {})}
        present = [f for f in files if os.path.isfile(f)]
        need(present, "NO_CONFIGURATION", f"none of {', '.join(files)} exists")
        roots = list(dict.fromkeys(x for r in registry_roots(acct) for x in (str(r), os.path.realpath(r))))
        bad = hosts.older_kernels(present, {"HOME": HOMEDIR}, roots)
        need(not bad, "ADMISSION_CONFIG", "; ".join(f"{b['file']}: {b['problem']} {b['plugin'] or ''}".strip() for b in bad[:5]) + ": an OpenCode started from it would serve beside this kernel",
             next_action="Make every capability kernel these files name this kernel (or one of its protocol), restart OpenCode, then establish again.")
        try:
            mine, why = hosts.loads(present, {"HOME": HOMEDIR}, account_roots())
        except ValueError as e:
            raise Refused("ADMISSION_CONFIG", str(e)) from None
        need(mine, "ADMISSION_CONFIG", f"none of {', '.join(present)} loads this kernel for {acct}: its hosts would not run it"
             + (f" ({'; '.join(why[:3])})" if why else ""),
             next_action="Name this kernel's plugin directory (…/plugin) in the configuration, with its root, then establish again.")
        fence_older_hosts("establishing exclusion", projects)
        f = fence_state()
        token = f["token"] if f["fenced"] else os.urandom(8).hex()  # a fence laid by an establishment that stopped before its entry is this one's
        laid = []  # the roots fenced here: lifted again where nothing is established
        try:
            if not f["fenced"]:
                lay_fence(token)
                laid.append(None)
            for p in projects:
                with rooted(p), locked():
                    settled += settle_fence()
                    if not fence_state()["fenced"]:
                        lay_fence(token)
                        laid.append(p)
            # one that started while the fences were laid read a registry before it: it serves beside
            fence_older_hosts("establishing exclusion", projects)
            reg["admission"] = {"configs": present, "at": time.time(), "kernel": kernel_version(), "protocol": hosts.PROTOCOL, "fence": token,
                                "loads": [{k: e[k] for k in ("file", "plugin", "entry", "capctl", "root")} for e in mine]}
            save(reg, {"op": "admission_established", "configs": present, "fence": token, **({"projects": [p.name for p in laid if p]} if any(laid) else {})})
        except BaseException:
            for p in reversed(laid):
                if p is None:
                    lift_fence()
                else:
                    with rooted(p), locked():
                        lift_fence()
            raise
        return {"ok": True, "established": reg["admission"], "fence": fence_state(), "projects": {p.name: fence_state(p) for p in projects},
                **({"settled": settled} if settled else {})}


def cmd_recover(a):
    """What a stop in the middle left open, closed from what is on disk: a checkpoint behind the ledger (written by the check every command makes,
    current), an activation whose OpenCode is gone (end_dead_pending), a handing-over to the account that nobody is at any more. Asked at every start of a host; it writes nothing where nothing is open."""
    reg = load()
    done = list(NOTES)
    if any(ROOT.glob(".registry-fence-*")):
        with locked():
            done += settle_fence()
    if any(pending_of(c) and not owner_alive(pending_of(c).get("owner")) for c in reg["caps"].values()):
        with locked():
            reg = load()
            done += end_dead_pending(reg)
    for cid, c in reg["caps"].items():
        if c.get("sharing") and a.account and not alive(c["sharing"].get("owner")):
            done.append(f"{cid}: the interrupted sharing with every project is " + ("finished" if settle_share(cid, a.account) else "undone; it is still this project's"))
    return {"ok": True, "settled": done}


def cmd_takeover(a):
    """Without --again: whether, when and from what this kernel took over. With --again: what the older kernel has that this kernel's record does not
    is taken in (take_over says what and why); with --id, those capabilities as the older kernel has them now. Nothing of the older kernel's is written."""
    if not a.again:
        took = take_over()
        doc = load()
        drift = legacy_drift(doc)
        return {"ok": True, "state": str(state_path()), "taken_over": doc.get("taken_over"), **({"now": took} if took else {}), **({"legacy_drift": drift} if drift else {})}
    take_over()
    r = take_over(again=True, ids=a.id or None)
    return {"ok": True, **r, "state": str(state_path())}


def gate() -> None:
    """The one gate every command passes before it does anything (2026-12-15, review 40b, finding 11): under the state lock, the whole ledger and
    the checkpoint are read and checked (current). A record broken anywhere refuses the command here, before a draft, a package, the state or the
    ledger is touched; a command that changes something checks again under the lock when it commits (save)."""
    if kdir().is_dir() and (state_path().exists() or ledger().path.exists()):
        with locked():
            current()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scaffold"); s.add_argument("--id", required=True); s.add_argument("--spec", required=True); s.add_argument("--force", action="store_true")
    s = sub.add_parser("register"); s.add_argument("--source", required=True)
    s = sub.add_parser("build"); s.add_argument("--id", required=True); s.add_argument("--source"); s.add_argument("--first-party", action="store_true", help="the maintainer's own capability: never passed by the plugin")
    s = sub.add_parser("test"); s.add_argument("--id", required=True); s.add_argument("--version"); s.add_argument("--approved-only", action="store_true")
    s = sub.add_parser("plan"); s.add_argument("--id", required=True); s.add_argument("--version"); s.add_argument("--existing-tools"); s.add_argument("--existing"); s.add_argument("--force", action="store_true"); s.add_argument("--resume", action="store_true")
    s = sub.add_parser("commit"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--evidence"); s.add_argument("--expect"); s.add_argument("--expect-state"); s.add_argument("--owner", type=int); s.add_argument("--token"); s.add_argument("--resume", action="store_true"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("verified"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--token", required=True)
    s = sub.add_parser("state"); s.add_argument("--id", required=True)
    sub.add_parser("caps")
    s = sub.add_parser("restore"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--to"); s.add_argument("--state"); s.add_argument("--reason"); s.add_argument("--failed", action="store_true"); s.add_argument("--token")
    s = sub.add_parser("fail"); s.add_argument("--id", required=True); s.add_argument("--version", required=True); s.add_argument("--reason", required=True); s.add_argument("--stage")
    s = sub.add_parser("control"); s.add_argument("--id", required=True); s.add_argument("--op", required=True); s.add_argument("--version"); s.add_argument("--reason")
    s = sub.add_parser("record"); s.add_argument("--id", required=True); s.add_argument("--record", required=True)
    s = sub.add_parser("success"); s.add_argument("--id", required=True)
    s = sub.add_parser("requirements"); s.add_argument("--id", required=True); s.add_argument("--version", required=True)
    s = sub.add_parser("inspect"); s.add_argument("--id")
    s = sub.add_parser("import"); s.add_argument("--id", required=True); s.add_argument("--from-root", required=True); s.add_argument("--version", required=True); s.add_argument("--look", action="store_true")
    s = sub.add_parser("share"); s.add_argument("--id", required=True); s.add_argument("--step", choices=("begin", "end"), required=True); s.add_argument("--account", required=True); s.add_argument("--version"); s.add_argument("--owner", type=int)
    s = sub.add_parser("recover"); s.add_argument("--account")
    s = sub.add_parser("admission"); s.add_argument("--establish", action="store_true"); s.add_argument("--release", action="store_true"); s.add_argument("--config", action="append")
    sub.add_parser("desired")
    s = sub.add_parser("takeover"); s.add_argument("--again", action="store_true"); s.add_argument("--id", action="append")
    sub.add_parser("gc")
    for x in ("_inside", "_snapshot", "_select", "_nested", "_commit"):  # run by the kernel itself, in a sandbox of a build (sandbox()): never by hand
        sub.add_parser(x)
    a = ap.parse_args()
    try:
        need(HOME_PROBLEM is None, "ACCOUNT_HOME_UNKNOWN",
             f"{HOME_PROBLEM}. Every folder under ~ would be judged against the wrong home, so nothing was read or changed.",
             next_action="Run it as the account that owns the registry. Inside a user namespace, keep the uid: "
                         "unshare --user --map-user=$(id -u) --map-group=$(id -g) …")
        if not a.cmd.startswith("_"):  # inside a build's sandbox the registry is not there: what it does is told by who started it
            ROOT.mkdir(parents=True, exist_ok=True)
            if a.cmd != "takeover":
                take_over()
            gate()
        out = globals()["cmd_" + a.cmd](a)
        if NOTES and isinstance(out, dict) and a.cmd != "recover":
            out["notes"] = [*out.get("notes", []), *NOTES]
        print(json.dumps(out, ensure_ascii=False, default=str))
        return 0 if out.get("ok", True) else 1
    except Refused as e:
        print(json.dumps({"ok": False, "error": {"code": e.code, "message": e.message}, **e.extra, **({"notes": NOTES} if NOTES else {})}, ensure_ascii=False, default=str))
        return 1
    except TimeoutError as e:  # a lock held past its time: nothing was changed by this command
        print(json.dumps({"ok": False, "error": {"code": "BUSY", "message": f"{e}: nothing was changed"}}, ensure_ascii=False))
        return 1
    except OSError as e:  # a full disk, a busy lock: how far the change got is for `state` to say
        print(json.dumps({"ok": False, "error": {"code": "STORAGE", "message": f"{type(e).__name__}: {e}"}}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
