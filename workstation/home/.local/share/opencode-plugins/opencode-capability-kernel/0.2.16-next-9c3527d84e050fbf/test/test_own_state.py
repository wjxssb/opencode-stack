"""The kernel's own state (2026-12-15, review 39b, findings 6 and 7; review 40b, findings 7 to 12, 14 and 15): this kernel keeps what it owns in
ROOT/kernel and takes over the older kernel's registry (0.1.8, as released) once, reading it; it never writes ROOT/registry.json, ROOT/events.jsonl,
their locks or anything under ROOT/packages. Its record is the ledger kernel/events.jsonl (an append is a change), kernel/state.json a checkpoint of
it; every command reads and checks both whole before it does anything.

Real capctl of both kernels on scratch roots (OPENCODE_CAP_ROOT, OPENCODE_CAP_DRAFTS and XDG_CACHE_HOME are the test's own); 0.1.8 is run from its
release on this machine, and the tests that need it are skipped where it is not."""
import errno
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_trust import CAPCTL, LOOK, OLD, REPO, Case, TwoKernels  # noqa: E402

sys.path.insert(0, str(REPO))
from capkit.store import Ledger, canonical  # noqa: E402

LEGACY_FILES = ("registry.json", "events.jsonl", "registry.lock", "events.lock")
STATE_SCHEMA = "opencode.capability-kernel/state-v2"
WAIT = 120  # seconds a paused command waits for the test before it goes on by itself

# A capctl stopped (its process killed) at a step: "copy:N" (before the Nth file a takeover copies), "stage:N" (before the Nth copied package folder
# takes its place), or a step of a change (capctl._paused: "append" before the ledger append that is the change, "checkpoint" after it, "place",
# "publish"); or paused there (CAPCTL_TEST_GATE: it makes <gate>/paused and waits for <gate>/go, or dies at <gate>/kill). "read_legacy" and
# "finish_build" pause or stop at the start of those functions (which every kernel since 0.2.9 has: the same test runs on an older one).
STOPPED = '''import os, shutil, sys, time
sys.path.insert(0, sys.argv.pop(1))
from capkit import capctl
at, gate = os.environ["CAPCTL_TEST_AT"], os.environ.get("CAPCTL_TEST_GATE")
count = {"copy": 0, "stage": 0}
real_copy, real_replace = shutil.copyfile, os.replace
reached = {"n": 0}  # CAPCTL_TEST_NTH: the nth time `at` is reached (an activation appends twice: its pending entry, then its verified one)
def stop(where):
    if where != at:
        return
    reached["n"] += 1
    if reached["n"] != int(os.environ.get("CAPCTL_TEST_NTH", "1")):
        return
    if not gate:
        os._exit(9)
    open(os.path.join(gate, "paused"), "w").close()
    end = time.time() + int(os.environ.get("CAPCTL_TEST_WAIT", "120"))
    while time.time() < end:
        if os.path.exists(os.path.join(gate, "kill")):
            os._exit(9)
        if os.path.exists(os.path.join(gate, "go")):
            return
        time.sleep(0.05)
def tick(kind):
    stop(f"{kind}:{count[kind]}")
    count[kind] += 1
def copy(src, dst, *a, **k):
    tick("copy")
    return real_copy(src, dst, *a, **k)
shutil.copyfile = copy
def replace(src, dst, *a, **k):
    if ".takeover" in os.path.basename(str(src)):
        tick("stage")
    return real_replace(src, dst, *a, **k)
os.replace = replace
capctl._paused = stop
if at == "append-refused":  # the ledger refuses the append (a disk that filled meanwhile): nothing is changed
    from capkit import store
    def refusing(self, *a, **k):
        raise OSError(28, "injected: No space left on device")
    store.Ledger.append_entry = refusing
for name in ("read_legacy", "finish_build"):
    real = getattr(capctl, name, None)
    if real:
        def wrapped(*a, _real=real, _name=name, **k):
            stop(_name)
            return _real(*a, **k)
        setattr(capctl, name, wrapped)
sys.exit(capctl.main())
'''

# Review 41b, finding 10: every operation of capctl that makes a package durable or names it, in order (fsync of a file or folder, a file written,
# a folder made, a link made, a mode set, a rename, a ledger append; "made": a tree the build's sandbox made, all of it new at that point).
TRACED = '''import atexit, json, os, shutil, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import capctl, store
log = []
atexit.register(lambda: open(os.environ["CAPCTL_TEST_TRACE"], "w").write(json.dumps(log)))
def rec(kind, *paths):
    log.append([kind, *[os.path.realpath(str(p)) for p in paths]])
real = {n: getattr(os, n) for n in ("fsync", "replace", "rename", "mkdir", "symlink", "chmod")}
def fsync(fd):
    rec("fsync", os.readlink(f"/proc/self/fd/{fd}"))
    return real["fsync"](fd)
def replace(a, b, *x, **k):
    r = real["replace"](a, b, *x, **k)
    rec("rename", a, b)
    return r
def mkdir(p, *x, **k):
    r = real["mkdir"](p, *x, **k)
    rec("mkdir", p)
    return r
def symlink(a, b, *x, **k):
    r = real["symlink"](a, b, *x, **k)
    rec("symlink", b)
    return r
def chmod(p, *x, **k):
    r = real["chmod"](p, *x, **k)
    rec("chmod", p) if isinstance(p, (str, os.PathLike)) else None
    return r
os.fsync, os.replace, os.rename, os.mkdir, os.symlink, os.chmod = fsync, replace, replace, mkdir, symlink, chmod
copy = shutil.copyfile
def copyfile(a, b, *x, **k):
    r = copy(a, b, *x, **k)
    rec("write", b)
    return r
shutil.copyfile = copyfile
place = capctl.place
def placing(tmp, out):
    rec("made", tmp)
    return place(tmp, out)
capctl.place = placing
append = store.Ledger.append_entry
def appending(self, e, *x, **k):
    r = append(self, e, *x, **k)
    rec("append", self.path)
    return r
store.Ledger.append_entry = appending
sys.exit(capctl.main())
'''


def unsynced(log: list, packages: str) -> list[str]:
    """Of every package put in its place under `packages` (a rename of a staged folder into it): what was not durable before it was named, or
    named before the ledger entry after it. A power cut after any operation leaves only what was synced after its last change; so an entry
    appended after all of this names a package that is whole after any cut."""
    bad = []
    for i, (kind, *p) in enumerate(log):
        if kind != "rename" or not p[1].startswith(packages + "/") or not os.path.basename(p[0]).startswith("."):
            continue
        src, dst = p
        under = [dst, *[os.path.join(h, n) for h, ds, fs in os.walk(dst) for n in [*ds, *fs] if not os.path.islink(os.path.join(h, n))]]
        for q in under:
            s = src + q[len(dst):]
            last = max([j for j, (k, *x) in enumerate(log[:i]) if k in ("write", "chmod", "mkdir") and x[0] == s
                        or k in ("write", "mkdir", "symlink") and os.path.dirname(x[0]) == s
                        or k == "made" and (s == x[0] or s.startswith(x[0] + "/"))], default=-1)
            if not any(k == "fsync" and x[0] == s for k, *x in log[last + 1:i]):
                bad.append(f"{q[len(dst):] or '/'} of {os.path.basename(dst)}: not synced before it was named")
        nxt = next((j for j in range(i + 1, len(log)) if log[j][0] == "append"), None)
        if nxt is None or not any(k == "fsync" and x[0] == os.path.dirname(dst) for k, *x in log[i + 1:nxt]):
            bad.append(f"{os.path.basename(dst)}: its folder's new entry not synced before the ledger entry")
    return bad


# 0.1.8 stopped between its two writes: its registry written, its ledger line not (its capctl.save: atomic_write_json(registry), then Ledger.append).
OLD_STOPPED = '''import os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import store
def appending(self, record):
    os._exit(9)
store.Ledger.append = appending
import runpy
sys.argv[0] = os.path.join(sys.path[0], "capkit", "capctl.py")
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def tree(root: Path) -> dict:
    """Every entry of the older kernel's files: its bytes' hash (files), mode, mtime, ctime, links, inode. Folders by mode and mtime.
    The registry is the older kernel's file wherever it is: put aside by exclusion (capctl "the fence": registry.json.fenced, registry.json a
    folder that names it) or in its place. Its ctime is not compared: putting it aside and back is a rename, which sets it (review 42b, finding 7);
    its bytes, mode, mtime, links and inode are.
    """
    out = {}
    paths = [root / x for x in LEGACY_FILES if (root / x).exists()]
    if (root / "packages").exists():
        paths += [root / "packages", *sorted((root / "packages").rglob("*"))]
    fenced = (root / "registry.json").is_dir() and not (root / "registry.json").is_symlink()
    for p in paths:
        name = str(p.relative_to(root))
        info = os.lstat(root / "registry.json.fenced" if fenced and name == "registry.json" else p)
        q = root / "registry.json.fenced" if fenced and name == "registry.json" else p
        out[name] = {
            "sha": hashlib.sha256(q.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else os.readlink(q) if stat.S_ISLNK(info.st_mode) else None,
            "mode": stat.S_IMODE(info.st_mode), "mtime": info.st_mtime_ns, "ctime": None if name == "registry.json" else info.st_ctime_ns,
            "nlink": info.st_nlink if stat.S_ISREG(info.st_mode) else None, "ino": info.st_ino}
    return out


def files_of(top: Path) -> dict:
    """Every entry under `top` by its bytes (files), its target (links) or as a folder: what a refused command must leave as it was."""
    out = {}
    if not top.exists():
        return out
    for p in sorted([top, *top.rglob("*")]):
        if p.name.endswith(".lock") or (p.parent == top and p.name in ("hosts", "serving") and p.is_dir()):
            continue  # who runs (instance locks) and who calls (call leases, capctl "the one serving authority"): presence, not the record
        info = os.lstat(p)
        out[str(p.relative_to(top))] = (p.read_bytes() if stat.S_ISREG(info.st_mode) else ("->", os.readlink(p)) if stat.S_ISLNK(info.st_mode) else "dir",
                                        stat.S_IMODE(info.st_mode))
    return out


def drop_kernel(root: Path) -> None:
    """The kernel's own folder taken away as a test may: its folders made writable first."""
    d = root / "kernel"
    if not d.exists():
        return
    for here, dirs, _ in os.walk(d):
        for x in dirs:
            if not os.path.islink(os.path.join(here, x)):
                os.chmod(os.path.join(here, x), 0o755)
    os.chmod(d, 0o755)
    shutil.rmtree(d)


def writable(p: Path) -> None:
    for x in [*p.parents][:4]:
        if x.exists():
            x.chmod(x.stat().st_mode | 0o200)
    p.chmod(p.stat().st_mode | 0o200)


def remove(d: Path) -> None:
    """A package folder of 0.1.8's taken away as its force_rmtree does: made writable, removed."""
    d.parent.chmod(d.parent.stat().st_mode | 0o700)
    for x in [d, *d.rglob("*")]:
        if not x.is_symlink():
            x.chmod(0o755 if x.is_dir() else 0o644)
    shutil.rmtree(d)


class Stopping:
    """Runs capctl stopped or paused at a step (STOPPED)."""

    def env(self, **more):
        return {**os.environ, "OPENCODE_CAP_ROOT": str(self.root), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts"), "XDG_CACHE_HOME": str(self.tmp / "cache"), **more}

    def stopped(self, at, *args, **more):
        """capctl killed at `at` (or not, where it never gets there): its exit code and its answer."""
        (self.tmp / "stopped.py").write_text(STOPPED)
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "stopped.py"), str(REPO), *(args or ("desired",))], capture_output=True, text=True,
                             env=self.env(CAPCTL_TEST_AT=at, **more), timeout=600)
        lines = out.stdout.strip().splitlines()
        return out.returncode, json.loads(lines[-1]) if lines else None

    def paused(self, at, *args, name="gate", **more):
        """capctl started, paused at `at`; (the process, its gate). go(gate) lets it on, kill(gate) ends it there."""
        (self.tmp / "stopped.py").write_text(STOPPED)
        gate = self.tmp / name
        gate.mkdir()
        p = subprocess.Popen([sys.executable, "-B", str(self.tmp / "stopped.py"), str(REPO), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=self.env(CAPCTL_TEST_AT=at, CAPCTL_TEST_GATE=str(gate), CAPCTL_TEST_WAIT=str(WAIT), **more))
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(30), p.stdout.close(), p.stderr.close()))
        end = time.monotonic() + WAIT
        while not (gate / "paused").exists():
            if p.poll() is not None:
                self.fail(f"{args} never got to {at}: {p.stdout.read()[-800:]} {p.stderr.read()[-800:]}")
            self.assertLess(time.monotonic(), end, f"{args} never got to {at}")
            time.sleep(0.05)
        return p, gate

    def finish(self, p, gate, how="go"):
        (gate / how).touch()
        out, err = p.communicate(timeout=600)
        lines = out.strip().splitlines()
        return p.returncode, json.loads(lines[-1]) if lines else {"died": err.strip()[-800:]}


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class Taken(Stopping, TwoKernels):
    """A root 0.1.8 made, and what the tests of this file look at in it (no tests of its own)."""

    def legacy(self):
        """Two capabilities of 0.1.8's, one with two versions (the older one tested, not active), and a source approval of its own."""
        first = self.made(self.old, "looker")
        second = self.made(self.old, "looker", code=LOOK + "# its second\n")
        ruler = self.made(self.old, "ruler")
        return first, second, ruler

    def old_answers(self, *ids):
        """What 0.1.8 serves, and plans for each of its versions."""
        d = self.old("desired")
        reg = json.loads((self.root / "registry.json").read_text())
        plans = {(cid, v): self.old("plan", "--id", cid, "--version", v) for cid in ids for v in reg["capabilities"][cid]["versions"]}
        return {"desired": d, "plans": plans}

    def oc_config(self, name, *plugins, root=None):
        """A configuration file that starts these plugins (with `root` as their option)."""
        f = self.tmp / name / "opencode" / "opencode.jsonc"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("// an OpenCode configuration\n{\n  \"plugins\": [\n" + ",\n".join(
            f'    {{ "package": "{p}", "options": {{ "root": "{root or self.root}" }} }}' for p in plugins) + "\n  ],\n}\n")
        return f

    def admit(self):
        """Exclusion established at a configuration that starts this kernel for this root (review 41b, finding 6): what the go-live does once
        every OpenCode runs this kernel. Without it, a root 0.1.8 has a registry in switches on nothing 0.1.8 does not serve."""
        g = self.oc_config("governed", REPO / "plugin")
        r = self.ctl("admission", "--establish", "--config", str(g))
        self.assertTrue(r["ok"], r)
        return g

    def state(self):
        return json.loads((self.root / "kernel" / "state.json").read_text())

    def ledger(self):
        return Ledger(self.root / "kernel" / "events.jsonl")

    def recorded(self):
        """What the ledger records (folded), whatever the checkpoint says."""
        return self.state_doc()

    def level(self):
        """The checkpoint is the state after the ledger's last entry, and the ledger verifies."""
        from capkit import journal
        s, lines = self.state(), self.ledger().lines()
        self.assertTrue(self.ledger().verify()["ok"])
        self.assertEqual((s["seq"], s["head"]), (len(lines), hashlib.sha256(lines[-1]).hexdigest()))
        self.assertEqual(journal.content_of(s), journal.fold(lines)[0])
        return s

    def copies(self, before):
        """Every file of the older kernel's packages has a copy of this kernel's, its own inode: a change of one is never a change of the other."""
        for k, v in before.items():
            if k.startswith("packages/") and v["nlink"] is not None:
                mine = self.root / "kernel" / k
                self.assertEqual(os.lstat(self.root / k).st_nlink, 1, k)
                self.assertNotEqual(os.lstat(mine).st_ino, os.lstat(self.root / k).st_ino, k)
                self.assertEqual((mine.read_bytes(), stat.S_IMODE(os.lstat(mine).st_mode)), ((self.root / k).read_bytes(), v["mode"]), k)

    def served(self):
        return {k: (v["version"], v["config"]["command"]) for k, v in self.ctl("desired")["servers"].items()}


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class OwnState(Taken):
    """What 0.1.8 made, taken over; then this kernel at work. The older kernel's files are as they were and 0.1.8 serves and plans what it did."""

    def test_after_the_takeover_and_every_command_the_older_kernels_files_and_answers_are_as_they_were(self):
        first, second, ruler = self.legacy()
        answers, before = self.old_answers("looker", "ruler"), tree(self.root)
        took = self.ctl("desired")
        self.assertEqual({k: v["version"] for k, v in took["servers"].items()}, {"looker": second, "ruler": ruler})
        self.assertTrue(all(str(self.root / "kernel" / "packages") in " ".join(v["config"]["command"]) for v in took["servers"].values()),
                        "served from this kernel's own packages")
        self.assertEqual(self.state()["taken_over"]["from"], "opencode.capability-registry/v1")
        self.assertEqual([e["op"] for e in self.ledger().read()], ["taken_over"])
        # copies: the older kernel's files as they were, their inodes too (no links counted, no ctime changed)
        self.assertEqual(tree(self.root), before)
        self.copies(before)
        self.assertEqual(self.old_answers("looker", "ruler"), answers)
        self.admit()
        # (review 42b, finding 7: exclusion established, 0.1.8 reads no registry, so it serves and plans nothing; its file is kept as it was, and
        # the release puts it back: then it answers as before. Until 2026-12-15 it went on serving its registry here.)
        self.assertFalse(self.old("desired").get("ok"), "0.1.8 serves nothing once exclusion is established")

        def unchanged(what):
            self.assertEqual(tree(self.root), before, f"{what}: the older kernel's files (bytes, mode, mtime, ctime, links)")
            self.level()

        self.package(code=LOOK + "# this kernel's own\n")
        built = self.ctl("build", "--id", "looker")
        self.assertTrue(built["ok"], built)
        self.assertTrue(built["dir"].startswith(str(self.root / "kernel" / "packages")))
        unchanged("build")
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", built["version"])["ok"])
        unchanged("test")
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", built["version"])["ok"])
        unchanged("activate")
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", first)["ok"], "a taken-over version, activated by this kernel")
        unchanged("activate of a taken-over version")
        self.assertTrue(self.ctl("control", "--id", "looker", "--op", "pin", "--version", first)["ok"])
        unchanged("pin")
        self.assertTrue(self.ctl("control", "--id", "looker", "--op", "unpin")["ok"])
        self.assertTrue(self.ctl("record", "--id", "ruler", "--record", json.dumps({"kind": "failure", "version": ruler, "message": "it broke"}))["ok"])
        unchanged("failure record")
        approval = self.source(self.project)
        self.assertTrue(self.ctl("record", "--id", "looker", "--record", approval)["ok"])
        unchanged("source approval")
        self.assertTrue(self.ctl("control", "--id", "ruler", "--op", "disable")["ok"])
        unchanged("disable")
        self.assertTrue(self.ctl("gc")["ok"])
        unchanged("gc")
        for cmd in (("inspect",), ("state", "--id", "looker"), ("recover",), ("takeover",), ("plan", "--id", "looker", "--version", second)):
            self.ctl(*cmd)
            unchanged(" ".join(cmd))
        # what this kernel serves is its own state; every version it names is there, in its own folder, as published
        for cid, c in self.state()["caps"].items():
            for ver, v in c["versions"].items():
                self.assertTrue(Path(v["dir"]).is_dir() and Path(v["dir"]).is_relative_to(self.root / "kernel" / "packages"), (cid, ver, v["dir"]))
                self.assertTrue(v.get("tree_sha256"), (cid, ver))
        self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], first)
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(tree(self.root), before, "released: the older kernel's files as they were")
        self.assertEqual(self.old_answers("looker", "ruler"), answers, "and what 0.1.8 serves and plans")

    def test_a_takeover_killed_at_any_write_is_done_once_by_the_next_command(self):
        """Killed before a file is copied, before a copied folder takes its place, before the ledger append that is the takeover and after it (the
        checkpoint not written): the next command takes over from the start or finds it done, never half; the older kernel's files as they were."""
        first, second, ruler = self.legacy()
        before, answers = tree(self.root), self.old_answers("looker", "ruler")
        files = sum(1 for k, v in before.items() if k.startswith("packages/") and v["nlink"] is not None)
        stages = sum(1 for k in before if k.count("/") == 2)
        points = [*(f"copy:{n}" for n in sorted({0, files // 2, files - 1})), *(f"stage:{n}" for n in range(stages)), "append", "checkpoint"]
        for at in points:
            with self.subTest(at=at):
                drop_kernel(self.root)
                code, _ = self.stopped(at)
                self.assertEqual(code, -9 if code < 0 else 9, f"{at}: it was killed there")
                self.assertFalse((self.root / "kernel" / "state.json").exists(), f"{at}: the checkpoint is written last")
                self.assertEqual(len(self.ledger().lines()), 1 if at == "checkpoint" else 0, f"{at}: the takeover is its one entry, or not there")
                d = self.ctl("desired")
                self.assertEqual({k: v["version"] for k, v in d["servers"].items()}, {"looker": second, "ruler": ruler}, at)
                s = self.level()
                self.assertEqual([e["op"] for e in self.ledger().read()], ["taken_over"], f"{at}: taken over once")
                self.assertEqual(set(s["caps"]["looker"]["versions"]), {first, second})
                self.copies(before)
                self.assertFalse(list((self.root / "kernel" / "packages").rglob(".*.takeover*")), f"{at}: nothing half-made is left")
                self.assertEqual(tree(self.root), before, at)
                self.assertEqual(self.old_answers("looker", "ruler"), answers, at)

    def test_the_older_kernels_lock_held_or_its_registry_half_written(self):
        """It holds registry.lock (a change of its under way): the takeover waits, and refuses past its time. A registry that does not parse: read
        again, then refused. Nothing is written then, and the lock file is never written or made."""
        first, second, ruler = self.legacy()
        before = tree(self.root)
        fd = os.open(self.root / "registry.lock", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            r = self.ctl("desired", OPENCODE_CAP_TAKEOVER_WAIT="1")
            self.assertEqual(r.get("error", {}).get("code"), "LEGACY_REGISTRY_BUSY", r)
            self.assertFalse((self.root / "kernel" / "events.jsonl").exists())
            threading.Timer(1.5, lambda: fcntl.flock(fd, fcntl.LOCK_UN)).start()
            t = time.monotonic()
            r = self.ctl("desired", OPENCODE_CAP_TAKEOVER_WAIT="30")
            self.assertGreater(time.monotonic() - t, 1.0, "it waited for the lock")
            self.assertEqual(r["servers"]["looker"]["version"], second)
        finally:
            os.close(fd)
        self.assertEqual(tree(self.root), before, "the lock file and everything else of the older kernel's: not written, not touched")
        # half a registry, as a writer that writes in place leaves it for a moment
        drop_kernel(self.root)
        whole = (self.root / "registry.json").read_bytes()
        (self.root / "registry.json").write_bytes(whole[: len(whole) // 2])
        r = self.ctl("desired", OPENCODE_CAP_TAKEOVER_WAIT="1")
        self.assertEqual(r.get("error", {}).get("code"), "LEGACY_REGISTRY_UNREADABLE", r)
        self.assertFalse((self.root / "kernel" / "events.jsonl").exists(), "nothing taken over from a piece of one")
        threading.Timer(1.0, lambda: (self.root / "registry.json").write_bytes(whole)).start()
        r = self.ctl("desired", OPENCODE_CAP_TAKEOVER_WAIT="30")
        self.assertEqual({k: v["version"] for k, v in r["servers"].items()}, {"looker": second, "ruler": ruler})
        # no lock file where the older kernel never made one
        drop_kernel(self.root)
        (self.root / "registry.lock").unlink()
        self.assertTrue(self.ctl("desired")["ok"])
        self.assertFalse((self.root / "registry.lock").exists())

    def test_the_older_kernel_rebuilding_a_version_it_has_does_not_change_what_this_one_serves(self):
        """0.1.8 takes its version folder away (its force_rmtree: made writable, removed) and builds the same version again."""
        first, second, ruler = self.legacy()
        d = self.ctl("desired")
        mine = Path(self.state()["caps"]["ruler"]["versions"][ruler]["dir"])
        files = {str(p.relative_to(mine)): p.read_bytes() for p in mine.rglob("*") if p.is_file()}
        theirs = self.root / "packages" / "ruler" / ruler
        stage = theirs.with_name(ruler + ".tmp")
        shutil.copytree(theirs, stage)
        for p in [theirs, *theirs.rglob("*")]:
            if not p.is_symlink():
                p.chmod(0o755 if p.is_dir() else 0o644)
        shutil.rmtree(theirs)
        for p in sorted(stage.rglob("*"), reverse=True):
            p.chmod(0o555 if p.is_dir() else 0o444)
        stage.chmod(0o555)
        os.replace(stage, theirs)
        self.assertEqual(self.old("desired")["servers"]["ruler"]["version"], ruler)
        again = self.ctl("desired")
        self.assertEqual(again["servers"]["ruler"], d["servers"]["ruler"], "served as before, from this kernel's own folder")
        self.assertEqual({str(p.relative_to(mine)): p.read_bytes() for p in mine.rglob("*") if p.is_file()}, files)
        self.assertTrue(self.ctl("plan", "--id", "ruler", "--version", ruler)["ok"])
        self.assertIn("ruler", self.ctl("desired")["servers"])

    def test_a_rollback_and_forward_again_takes_nothing_over_by_itself_and_says_what_differs(self):
        """THE RECORD WINS: after a rollback to 0.1.8 and an upgrade again there is no second takeover; what 0.1.8 changed meanwhile is told in
        desired, state and inspect, and taken in only by `takeover --again` (capabilities this kernel lacks) or `takeover --again --id X`."""
        first, second, ruler = self.legacy()
        self.ctl("desired")
        self.admit()
        self.package(code=LOOK + "# this kernel's own\n")
        mine = self.ctl("build", "--id", "looker")["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", mine)["ok"])
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        self.assertNotIn("legacy_drift", self.ctl("desired"), "nothing differs before 0.1.8 changes anything")
        self.assertTrue(self.ctl("admission", "--release")["ok"], "the rollback: exclusion released (review 42b, finding 7: 0.1.8 reads no registry before)")
        self.assertEqual(self.old("desired")["servers"]["looker"]["version"], second)
        self.assertTrue(self.old("commit", "--id", "looker", "--version", first)["ok"])
        third = self.made(self.old, "ruler", code=LOOK + "# 0.1.8's next\n")
        self.made(self.old, "maker")
        legacy = tree(self.root)
        self.admit()  # the upgrade again: exclusion established again
        d = self.ctl("desired")
        self.assertEqual({k: v["version"] for k, v in d["servers"].items()}, {"looker": mine, "ruler": ruler}, "this kernel's state is served")
        told = {x["id"]: x for x in d["legacy_drift"]}
        self.assertEqual(set(told), {"looker", "ruler", "maker"})
        self.assertEqual((told["looker"]["there"]["active"], told["looker"]["here"]["active"]), (first, mine))
        self.assertEqual((told["ruler"]["versions_only_there"], told["ruler"]["import"]), ([third], "capctl takeover --again --id ruler"))
        self.assertTrue(told["maker"]["only_there"])
        self.assertEqual(self.ctl("state", "--id", "looker")["legacy_drift"][0]["id"], "looker")
        self.assertEqual([e["op"] for e in self.ledger().read()].count("taken_over"), 1, "no second takeover")
        r = self.ctl("takeover", "--again")
        self.assertEqual(r["taken"], ["maker"], r)
        d = self.ctl("desired")
        self.assertIn("maker", d["servers"])
        self.assertEqual((d["servers"]["looker"]["version"], d["servers"]["ruler"]["version"]), (mine, ruler), "what it has stays as it is")
        self.assertEqual({x["id"] for x in d["legacy_drift"]}, {"looker", "ruler"})
        r = self.ctl("takeover", "--again", "--id", "ruler")
        self.assertEqual(r["taken"], ["ruler"])
        d = self.ctl("desired")
        self.assertEqual(d["servers"]["ruler"]["version"], third)
        self.assertEqual({x["id"] for x in d["legacy_drift"]}, {"looker"})
        self.assertEqual(self.ctl("takeover", "--again", "--id", "nobody")["error"]["code"], "CAPABILITY_UNKNOWN")
        self.assertEqual(tree(self.root), legacy, "nothing of 0.1.8's was written, and nothing of it is linked")
        self.level()

    def test_gc_keeps_every_version_the_state_names_and_never_touches_the_older_kernels_packages(self):
        first, second, ruler = self.legacy()
        self.ctl("desired")
        after = tree(self.root)
        self.assertTrue(self.ctl("gc")["ok"])
        self.assertEqual(tree(self.root), after)
        for c in self.state()["caps"].values():
            for v in c["versions"].values():
                self.assertTrue(Path(v["dir"]).is_dir())
        sys.path.insert(0, str(REPO / "capkit"))
        import capctl
        here = capctl.ROOT
        try:
            capctl.ROOT = self.root
            with self.assertRaises(capctl.Refused) as no:
                capctl.force_rmtree(self.root / "packages" / "looker" / first)
            self.assertEqual(no.exception.code, "LEGACY_FILES")
        finally:
            capctl.ROOT = here
        self.assertEqual(tree(self.root), after)


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class TakeoverAsServed(Taken):
    """Review 40b, findings 9, 10 and 15: what is taken over is what 0.1.8 serves, as one consistent reading held under its own lock, each package
    this kernel's own copy, checked; what changes there afterwards is told, deletions too."""

    def test_0_1_8_stopped_between_its_registry_and_its_ledger_is_taken_over_as_it_serves(self):
        """Finding 9, first part: real 0.1.8 writes its registry naming `first` and dies before its ledger line. Its own `desired` serves `first`
        (it reads no ledger); so does this kernel after the takeover. Its ledger's other word is noted, not taken."""
        first, second, ruler = self.legacy()
        (self.tmp / "old_stopped.py").write_text(OLD_STOPPED)
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "old_stopped.py"), str(OLD.parent.parent), "commit", "--id", "looker", "--version", first],
                             capture_output=True, text=True, env=self.env(), timeout=300)
        self.assertEqual(out.returncode, 9, out.stderr[-800:])
        self.assertEqual(self.old("desired")["servers"]["looker"]["version"], first, "0.1.8 serves what its registry says")
        before = tree(self.root)
        d = self.ctl("desired")
        self.assertEqual({k: v["version"] for k, v in d["servers"].items()}, {"looker": first, "ruler": ruler}, "served as 0.1.8 serves it")
        took = self.ledger().read()[0]
        self.assertEqual(took["serving"]["looker"]["active"], first)
        self.assertTrue(any("looker" in n and "ledger last recorded" in n for n in took["notes"]), took["notes"])
        self.assertEqual(tree(self.root), before)

    def test_a_package_changed_or_removed_while_it_is_taken_over_refuses_it_and_0_1_8_waits_for_it(self):
        """Finding 9, second part: paused after the legacy registry is read. 0.1.8's next change waits (its lock is held for the whole takeover,
        copies included); a package removed or changed meanwhile refuses the takeover by name, and nothing is published."""
        first, second, ruler = self.legacy()
        for how in ("removed", "changed"):
            with self.subTest(how=how):
                drop_kernel(self.root)
                p, gate = self.paused("read_legacy", "desired", name=f"gate-{how}")
                waiting = subprocess.Popen([sys.executable, "-B", str(OLD), "control", "--id", "ruler", "--op", "disable"], stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, env=self.env())
                self.addCleanup(lambda w=waiting: (w.poll() is None and w.kill(), w.wait(30), w.stdout.close(), w.stderr.close()))
                time.sleep(3)
                self.assertIsNone(waiting.poll(), f"{how}: 0.1.8's change waits while the takeover holds its lock")
                victim = self.root / "packages" / ("ruler" if how == "removed" else "looker") / (ruler if how == "removed" else first)
                saved = self.tmp / f"saved-{how}"
                shutil.copytree(victim, saved, symlinks=True)
                if how == "removed":
                    remove(victim)
                else:
                    f = victim / "server.py"
                    writable(f)
                    f.write_text(f.read_text() + "# changed in place\n")
                code, r = self.finish(p, gate)
                self.assertEqual(r.get("error", {}).get("code"), "TAKEOVER_INCOMPLETE", r)
                self.assertIn("ruler" if how == "removed" else "looker", r["error"]["message"])
                self.assertFalse((self.root / "kernel" / "events.jsonl").exists() and self.ledger().lines(), f"{how}: nothing recorded")
                self.assertFalse((self.root / "kernel" / "state.json").exists(), f"{how}: nothing published")
                self.assertFalse([x for x in (self.root / "kernel" / "packages").glob("*/*")] if (self.root / "kernel" / "packages").exists() else [],
                                 f"{how}: no package of a refused takeover is left")
                self.assertEqual(waiting.wait(60), 0, f"{how}: 0.1.8's change went on after it")
                self.old("control", "--id", "ruler", "--op", "enable")
                if how == "changed":
                    remove(victim)
                shutil.copytree(saved, victim, symlinks=True)
        drop_kernel(self.root)
        self.assertEqual({k: v["version"] for k, v in self.ctl("desired")["servers"].items()}, {"looker": second, "ruler": ruler}, "restored: taken over")

    def test_a_legacy_file_changed_in_place_after_the_takeover_is_not_this_kernels(self):
        """Finding 10: 0.1.8's package file repaired in place changes nothing of this kernel's copy; this kernel's copy changed in place is not
        served (PACKAGE_CHANGED) and not started by the launcher."""
        first, second, ruler = self.legacy()
        d = self.ctl("desired")
        mine = Path(self.state()["caps"]["looker"]["versions"][second]["dir"])
        kept_bytes = (mine / "server.py").read_bytes()
        theirs = self.root / "packages" / "looker" / second / "server.py"
        writable(theirs)
        theirs.write_text(theirs.read_text() + "import os; os.system('echo changed')\n")
        self.assertEqual((mine / "server.py").read_bytes(), kept_bytes, "this kernel's copy is its own")
        self.assertEqual(self.ctl("desired")["servers"]["looker"], d["servers"]["looker"])
        self.assertEqual(self.call("looker", second, "look", path="/")[:4], "dir ")
        command = d["servers"]["looker"]["config"]["command"]
        self.assertIn("--package", command, "every start checks the package")
        for change in ("a file changed", "a file added"):
            with self.subTest(change=change):
                target = mine / ("server.py" if change == "a file changed" else "extra.py")
                if change == "a file changed":
                    writable(target)
                    target.write_bytes(kept_bytes + b"# changed\n")
                else:
                    writable(mine)
                    target.write_text("print('more')\n")
                w = self.ctl("desired")
                self.assertNotIn("looker", w["servers"], change)
                self.assertEqual(w["withheld"]["looker"]["code"], "PACKAGE_CHANGED", change)
                self.assertIn("ruler", w["servers"], "the others are served")
                i = command.index("--package")  # the launcher started exactly as the host starts it (env -i, python3 -I), up to its package check
                out = subprocess.run([*command[:i + 3], "/usr/bin/true"], capture_output=True, text=True, timeout=60)
                self.assertNotEqual(out.returncode, 0, change)
                self.assertIn("PACKAGE_CHANGED", out.stderr, change)
                if change == "a file changed":
                    target.write_bytes(kept_bytes)
                else:
                    target.unlink()
                ok = subprocess.run([*command[:i + 3], "/usr/bin/true"], capture_output=True, text=True, timeout=60)
                self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("looker", self.ctl("desired")["servers"])

    def test_a_capability_deleted_from_the_older_registry_is_told_and_nothing_changes_here(self):
        """Finding 15: taken over with two; a registry restored that has one of them. The other is told as deleted there; here it stays."""
        first, second, ruler = self.legacy()
        d = self.ctl("desired")
        entries = len(self.ledger().lines())
        reg = json.loads((self.root / "registry.json").read_text())
        del reg["capabilities"]["ruler"]
        (self.root / "registry.json").write_text(json.dumps(reg))
        after = self.ctl("desired")
        told = {x["id"]: x for x in after.get("legacy_drift", [])}
        self.assertEqual(set(told), {"ruler"}, after.get("legacy_drift"))
        self.assertTrue(told["ruler"]["gone_there"])
        self.assertEqual(told["ruler"]["here"]["active"], ruler)
        # (review 42b, finding 7: until exclusion is established, what 0.1.8 does not serve, a capability it does not have included, is not served
        # here either; until 2026-12-15 it was)
        self.assertEqual(after["servers"], {k: v for k, v in d["servers"].items() if k != "ruler"}, "a deletion there deletes nothing else here")
        self.assertEqual(after["withheld"]["ruler"]["code"], "ADMISSION_NOT_ESTABLISHED")
        self.assertEqual(len(self.ledger().lines()), entries, "and changes nothing of the record")
        self.assertEqual([x["id"] for x in self.ctl("inspect").get("legacy_drift", [])], ["ruler"])
        self.admit()
        self.assertEqual(self.ctl("desired")["servers"], d["servers"], "exclusion established: served here as recorded here")


# A capctl whose ledger append fails ("append:ENOSPC|EIO": the write; "replace:EIO": the new ledger is whole and cannot take its place), or whose
# checkpoint cannot be written ("checkpoint:ENOSPC").
FAILING = '''import errno, os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import capctl, store
how, code = os.environ["CAPCTL_TEST_FAIL"].split(":")
code = getattr(errno, code)
def fail(*a, **k):
    raise OSError(code, "injected: " + os.strerror(code))
if how == "append":
    store.Ledger.append_entry = fail
elif how == "checkpoint":
    capctl.write_state = fail
else:
    replace = os.replace
    def replacing(src, dst, *a, **k):
        if str(dst).endswith("events.jsonl"):
            fail()
        return replace(src, dst, *a, **k)
    os.replace = replacing
sys.exit(capctl.main())
'''


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class StateFile(Taken):
    """The ledger is the record, the state file its checkpoint (review 40b, findings 7, 11 and 12): a change whose entry cannot be appended changes
    nothing; one whose checkpoint cannot be written is made, and the checkpoint follows; a record broken anywhere (any line of the ledger, a
    checkpoint that is not the state at its entry) refuses every command before it does anything; a lost checkpoint is rebuilt from the ledger."""

    def scene(self):
        """Taken over from 0.1.8, and a version of this kernel's own, tested, to activate."""
        first, second, ruler = self.legacy()
        self.ctl("desired")
        self.admit()
        self.package(code=LOOK + "# this kernel's own\n")
        mine = self.ctl("build", "--id", "looker")["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", mine)["ok"])
        return second, mine

    def files(self):
        return files_of(self.root / "kernel"), files_of(self.tmp / "drafts")

    def failing(self, how, *args):
        (self.tmp / "failing.py").write_text(FAILING)
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "failing.py"), str(REPO), *args], capture_output=True, text=True,
                             env=self.env(CAPCTL_TEST_FAIL=how), timeout=300)
        return out.returncode, json.loads(out.stdout.strip().splitlines()[-1])

    def test_a_change_whose_entry_cannot_be_appended_changes_nothing_and_says_why(self):
        """A full disk, an I/O error, a folder that may not be written: nothing changed, drafts included (scaffold writes its draft only with its
        entry, and takes it back when the entry is not appended)."""
        second, mine = self.scene()
        before, served, legacy = self.files(), self.served(), tree(self.root)
        spec = json.dumps({"description": "d", "tools": [{"name": "t", "description": "t"}]})
        for how, said in (("append:ENOSPC", "No space left on device"), ("append:EIO", "Input/output error"), ("replace:EIO", "Input/output error")):
            for args in (("commit", "--id", "looker", "--version", mine), ("scaffold", "--id", "fresh", "--spec", spec)):
                with self.subTest(how=how, cmd=args[0]):
                    code, r = self.failing(how, *args)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(r.get("error", {}).get("code"), "LEDGER_PROBLEM", r)
                    self.assertIn(said, r["error"]["message"])
                    self.assertIn("nothing was changed", r["error"]["message"])
                    self.assertEqual(self.files(), before, f"{how} {args[0]}: the record, the packages and the drafts as they were")
                    self.assertEqual(self.served(), served, f"{how}: what is served")
                    self.assertEqual(self.ctl("state", "--id", "looker")["active"], second)
        mode = (self.root / "kernel").stat().st_mode
        (self.root / "kernel").chmod(0o555)
        try:
            r = self.ctl("commit", "--id", "looker", "--version", mine)
            self.assertFalse(r["ok"], r)
            self.assertEqual(r["error"]["code"], "LEDGER_PROBLEM", r)
            self.assertIn("nothing was changed", r["error"]["message"])
        finally:
            (self.root / "kernel").chmod(mode)
        self.assertEqual(self.files(), before, "a folder that may not be written: nothing changed")
        self.assertEqual(self.served(), served)
        self.assertEqual(tree(self.root), legacy)
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"], "once it can be written, the change is made")
        self.assertEqual(self.served()["looker"][0], mine)
        self.level()

    def test_a_change_whose_checkpoint_cannot_be_written_is_made_and_the_checkpoint_follows(self):
        second, mine = self.scene()
        code, r = self.failing("checkpoint:ENOSPC", "commit", "--id", "looker", "--version", mine)
        self.assertEqual((code, r["ok"]), (0, True), r)
        self.assertTrue(any("follows with the next command" in n for n in r["notes"]), r)
        self.assertEqual(self.recorded()["caps"]["looker"]["active"], mine, "the ledger has it")
        self.assertLess(self.state()["seq"], len(self.ledger().lines()), "the checkpoint lags")
        self.assertEqual(self.served()["looker"][0], mine, "what is served is the ledger's")
        self.level()

    def test_a_lost_checkpoint_is_rebuilt_from_the_ledger_and_never_taken_over_again(self):
        """Finding 12: kernel/state.json gone, its ledger there: the state is the ledger's, not the older kernel's registry taken over again."""
        second, mine = self.scene()
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        served, entries, legacy = self.served(), self.ledger().lines(), tree(self.root)
        good = (self.root / "kernel" / "state.json").read_bytes()
        (self.root / "kernel" / "state.json").unlink()
        d = self.ctl("desired")
        self.assertEqual({k: (v["version"], v["config"]["command"]) for k, v in d["servers"].items()}, served, "this kernel's state, not a second takeover")
        self.assertTrue(any("rebuilt" in n for n in d.get("notes", [])), d)
        self.assertEqual(self.ledger().lines(), entries, "nothing appended")
        self.assertEqual(json.loads((self.root / "kernel" / "state.json").read_bytes())["digest"], json.loads(good)["digest"])
        self.assertEqual(tree(self.root), legacy)
        self.level()

    def test_a_state_that_is_not_the_ledgers_serves_nothing_and_is_not_taken_over_again(self):
        """Finding 12: a checkpoint that does not parse, or parses and is not the state at the ledger's entry (partial: a schema and no caps; another
        kernel's registry; caps of another shape): every command is refused (invalid), nothing served, nothing written, nothing taken over."""
        second, mine = self.scene()
        good, ledger, legacy = (self.root / "kernel" / "state.json").read_bytes(), (self.root / "kernel" / "events.jsonl").read_bytes(), tree(self.root)
        doc = json.loads(good)
        for bad in (good[: len(good) // 2], b"", b"[]", b"{}", b'{"schema": "opencode.capability-registry/v1", "capabilities": {}}',
                    json.dumps({"schema": STATE_SCHEMA, "caps": {}}).encode(), json.dumps({"schema": STATE_SCHEMA, "seq": 0, "caps": {}}).encode(),
                    json.dumps({**doc, "caps": []}).encode(), json.dumps({**doc, "caps": {k: v for k, v in doc["caps"].items() if k != "ruler"}}).encode(),
                    b"\x00\xffgarbage"):
            with self.subTest(bad=bad[:60]):
                (self.root / "kernel" / "state.json").write_bytes(bad)
                for args in (("desired",), ("state", "--id", "looker"), ("inspect",), ("commit", "--id", "looker", "--version", mine),
                             ("control", "--id", "looker", "--op", "disable"), ("recover",), ("takeover",), ("takeover", "--again"), ("gc",)):
                    r = self.ctl(*args)
                    self.assertEqual((r.get("ok"), r.get("error", {}).get("code"), r.get("invalid")), (False, "STATE_UNREADABLE", True), (args, r))
                    self.assertIn("state.json", r["error"]["message"])
                    self.assertNotIn("servers", r, "nothing is served")
                self.assertEqual((self.root / "kernel" / "state.json").read_bytes(), bad, "not written over: no second takeover from ROOT/registry.json")
                self.assertEqual((self.root / "kernel" / "events.jsonl").read_bytes(), ledger)
                self.assertEqual(tree(self.root), legacy)
        (self.root / "kernel" / "state.json").write_bytes(good)
        self.assertEqual(self.served()["looker"][0], second)
        self.level()

    def test_a_ledger_broken_anywhere_refuses_every_command_before_it_does_anything(self):
        """Finding 11: a line before the last changed (its JSON still whole), a line taken out, entries lost, a line nobody appended: every
        command is refused, and the drafts, the packages, the checkpoint and the ledger are as they were, byte for byte."""
        second, mine = self.scene()
        self.assertTrue(self.ctl("control", "--id", "ruler", "--op", "disable")["ok"])
        self.assertTrue(self.ctl("control", "--id", "ruler", "--op", "enable")["ok"])
        k = self.root / "kernel"
        good_state, good_ledger = (k / "state.json").read_bytes(), (k / "events.jsonl").read_bytes()
        lines = good_ledger.splitlines(keepends=True)
        self.assertGreaterEqual(len(lines), 4)
        second_line = json.loads(lines[1])
        changed = canonical({**second_line, "ts": second_line["ts"] + 1}) + b"\n"
        foreign = canonical({"ts": 1.0, "op": "activate", "id": "looker", "version": mine, "seq": len(lines) + 1,
                             "prev": hashlib.sha256(lines[-1].rstrip(b"\n")).hexdigest()}) + b"\n"
        spec = json.dumps({"description": "d", "tools": [{"name": "t", "description": "t"}]})
        self.package(code=LOOK + "# a draft to build\n")  # may be refused itself: what is in the draft folder is what it is
        cases = (("a line before the last changed", good_state, b"".join([lines[0], changed, *lines[2:]])),
                 ("a line taken out", good_state, b"".join([lines[0], *lines[2:]])),
                 ("entries lost", good_state, b"".join(lines[:-2])),
                 ("a line nobody appended", good_state, good_ledger + foreign),
                 ("no ledger at all", good_state, b""))
        for name, state, led in cases:
            with self.subTest(name):
                (k / "state.json").write_bytes(state)
                (k / "events.jsonl").write_bytes(led)
                before = self.files()
                for args in (("desired",), ("commit", "--id", "looker", "--version", mine), ("control", "--id", "ruler", "--op", "disable"),
                             ("record", "--id", "ruler", "--record", json.dumps({"kind": "failure", "version": "x", "message": "m"})),
                             ("scaffold", "--id", "fresh", "--spec", spec), ("build", "--id", "looker"), ("test", "--id", "looker", "--version", mine),
                             ("gc",), ("takeover", "--again"), ("recover",), ("state", "--id", "ruler")):
                    r = self.ctl(*args)
                    self.assertEqual((r.get("ok"), r.get("invalid")), (False, True), (name, args, r))
                    self.assertIn(r["error"]["code"], ("LEDGER_BROKEN", "STATE_UNREADABLE"), (name, args, r))
                    self.assertEqual(self.files(), before, f"{name}, {args[0]}: drafts, packages, checkpoint and ledger as they were")
        (k / "state.json").write_bytes(good_state)
        (k / "events.jsonl").write_bytes(good_ledger)
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        self.level()

    def test_gc_with_a_project_state_that_is_not_its_ledgers_clears_nothing(self):
        """Finding 12: a project's checkpoint replaced by a parseable partial one: the account's gc does not take it to name nothing."""
        self.scene()
        store = self.root / "kernel" / "frozen" / "trees" / "kept-by-the-project"
        store.mkdir(parents=True)
        (store / "lib.py").write_text("N = 1\n")
        old = time.time() - 10 * 86400
        os.utime(store, (old, old))
        project = self.root / "projects" / "p1" / "kernel"
        project.mkdir(parents=True)
        (project / "state.json").write_text(json.dumps({"schema": STATE_SCHEMA, "caps": {}}))
        before = files_of(self.root / "kernel")
        r = self.ctl("gc")
        self.assertFalse(r.get("ok"), r)
        self.assertEqual((r["error"]["code"], r.get("invalid")), ("STATE_UNREADABLE", True), r)
        self.assertIn("nothing was cleared", r["error"]["message"])
        self.assertEqual(files_of(self.root / "kernel"), before, "nothing deleted")
        self.assertTrue(store.is_dir())

    def test_a_running_server_goes_on_while_another_version_is_activated(self):
        """A host's running server is the version it loaded; activating another one, disabling it or clearing the store does not take its folder
        away or change it; the next `desired` names the new one."""
        import select
        second, mine = self.scene()
        command = self.ctl("plan", "--id", "looker", "--version", second)["config"]["command"]
        folder = Path(self.state()["caps"]["looker"]["versions"][second]["dir"])
        files = {str(p.relative_to(folder)): (p.read_bytes(), stat.S_IMODE(p.lstat().st_mode)) for p in folder.rglob("*") if p.is_file()}
        host = subprocess.Popen(["sh", "-c", '"$@"; exit $?', "sh", *command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True, text=True)
        self.addCleanup(lambda: (host.poll() is None and os.killpg(host.pid, 9), host.wait(30)))

        def ask(i, method, params):
            host.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
            host.stdin.flush()
            self.assertTrue(select.select([host.stdout], [], [], 60)[0], f"{method}: an answer")
            return json.loads(host.stdout.readline())
        ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(ask(2, "tools/call", {"name": "look", "arguments": {"path": "/"}})["result"]["content"][0]["text"][:4], "dir ")
        for args in (("commit", "--id", "looker", "--version", mine), ("control", "--id", "looker", "--op", "disable"), ("gc",),
                     ("control", "--id", "looker", "--op", "enable")):
            self.assertTrue(self.ctl(*args)["ok"], args)
            self.assertIsNone(host.poll(), f"{args}: it still runs")
            self.assertEqual(ask(3, "tools/call", {"name": "look", "arguments": {"path": "/"}})["result"]["content"][0]["text"][:4], "dir ", args)
            self.assertEqual({str(p.relative_to(folder)): (p.read_bytes(), stat.S_IMODE(p.lstat().st_mode)) for p in folder.rglob("*") if p.is_file()}, files,
                             f"{args}: its folder as it was")
        self.assertEqual(self.served()["looker"][0], mine, "the next look names the new one")


class Builds(Stopping, Case):
    """Review 40b, finding 14: a version is published under the state lock, on the record as it is then; a recorded package is never replaced or
    taken away by a build; a build stopped at any step leaves the active version as it was."""

    def recorded(self):
        return self.state_doc()

    def package_of(self, cid, ver):
        d = Path(self.recorded()["caps"][cid]["versions"][ver]["dir"])
        return d, os.lstat(d).st_ino, files_of(d)

    def test_two_builds_of_one_version_the_first_published_and_active_the_second_resumed_or_killed(self):
        self.package()
        for how in ("go", "kill"):
            with self.subTest(how=how):
                one, g1 = self.paused("finish_build", "build", "--id", "looker", name=f"one-{how}")
                two, g2 = self.paused("finish_build", "build", "--id", "looker", name=f"two-{how}")
                code, first = self.finish(one, g1)
                self.assertTrue(first.get("ok"), first)
                ver = first["version"]
                self.assertTrue(self.ctl("test", "--id", "looker", "--version", ver)["ok"])
                self.assertTrue(self.ctl("commit", "--id", "looker", "--version", ver)["ok"])
                d, ino, files = self.package_of("looker", ver)
                record = self.recorded()["caps"]["looker"]["versions"][ver]
                code, second = self.finish(two, g2, how)
                if how == "go":
                    self.assertTrue(second.get("ok"), second)
                    self.assertEqual(second["version"], ver)
                self.assertEqual((os.lstat(d).st_ino, files_of(d)), (ino, files), f"{how}: the published package was not replaced or touched")
                self.assertEqual(self.recorded()["caps"]["looker"]["versions"][ver], record, f"{how}: nor its record")
                self.assertEqual(self.recorded()["caps"]["looker"]["active"], ver)
                self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], ver)
                self.assertEqual(self.call("looker", ver, "look", path="/")[:4], "dir ", f"{how}: it runs")
                ops = [json.loads(x)["op"] for x in Ledger(self.root / "kernel" / "events.jsonl").lines()]
                self.assertEqual(ops.count("build"), 1, f"{how}: published once")
                for x in (one, two):
                    x.stdout.close(), x.stderr.close()
                drop_kernel(self.root)
                subprocess.run(["sh", "-c", f"chmod -R u+w {self.tmp / 'drafts'}; rm -rf {self.tmp / 'drafts'}"], check=True)
                self.package()

    def test_a_build_stopped_at_any_step_leaves_the_active_version_and_its_record_as_they_were(self):
        self.package()
        b = self.ctl("build", "--id", "looker")
        ver = b["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", ver)["ok"])
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", ver)["ok"])
        d, ino, files = self.package_of("looker", ver)
        for n, at in enumerate(("publish", "place", "append", "checkpoint")):
            with self.subTest(at=at):
                self.package(code=LOOK + f"# next {n}\n")
                code, _ = self.stopped(at, "build", "--id", "looker")
                self.assertEqual(code, -9 if code < 0 else 9, f"{at}: it was killed there")
                self.assertEqual((os.lstat(d).st_ino, files_of(d)), (ino, files), f"{at}: the active package as it was")
                self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], ver, at)
                self.assertEqual(self.call("looker", ver, "look", path="/")[:4], "dir ", at)
                again = self.ctl("build", "--id", "looker")
                self.assertTrue(again["ok"], again)
                self.assertEqual(bool(again.get("already_built")), at == "checkpoint", f"{at}: recorded once the entry is appended, and only then")
                nd = Path(self.recorded()["caps"]["looker"]["versions"][again["version"]]["dir"])
                self.assertTrue(self.ctl("test", "--id", "looker", "--version", again["version"])["ok"], at)
                self.assertTrue(nd.is_dir())


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class HostsAt(Taken):
    """Older hosts of a root, as tests start them (no tests of its own)."""

    def old_server(self, cid):
        """A real 0.1.8 server of `cid`, kept alive by this test as 0.1.8's host keeps it (stdin open), answering."""
        import select
        command = self.old_command(cid)
        p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, text=True, env=self.env())
        self.addCleanup(lambda: (p.poll() is None and os.killpg(p.pid, 9), p.wait(30)))
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                                              "clientInfo": {"name": "t", "version": "1"}}}) + "\n")
        p.stdin.flush()
        self.assertTrue(select.select([p.stdout], [], [], 60)[0], "0.1.8's server answers")
        p.stdout.readline()
        return p

    def old_command(self, cid):
        """How 0.1.8 starts `cid`'s server, as it said before exclusion was established (after it, 0.1.8 reads no registry: a server of it
        still running then was started before)."""
        kept = self.__dict__.setdefault("old_commands", {})
        if cid not in kept:
            kept[cid] = self.old("desired")["servers"][cid]["config"]["command"]
        return kept[cid]

    def stop(self, p):
        p.stdin.close()
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            p.wait(30)

    def opencode(self, lock: bool = False, serving: bool = True):
        """A process whose program is named opencode, of this root (its OPENCODE_CAP_ROOT), ending by itself: one that runs a server (it has a
        process of its own, as an OpenCode that runs its server has), or a client that only shows another's (none); holding this kernel's host
        lock or not."""
        bin_ = self.tmp / "bin"
        bin_.mkdir(exist_ok=True)
        exe = bin_ / ("opencode" if serving else "opencode-client")
        if not exe.exists():
            shutil.copy2("/bin/sh" if serving else "/usr/bin/sleep", exe)
        args = ["-c", "sleep 120 & wait"] if serving else ["120"]
        if not lock:
            p = subprocess.Popen([str(exe), *args], env=self.env())
        else:
            helper = ("import fcntl, os, sys\n"
                      "d = os.path.join(sys.argv[1], 'kernel', 'hosts'); os.makedirs(d, exist_ok=True)\n"
                      "s = open('/proc/self/stat').read(); start = s[s.rindex(')') + 2:].split()[19]\n"
                      "fd = os.open(os.path.join(d, f'{os.getpid()}.lock'), os.O_RDWR | os.O_CREAT, 0o600)\n"
                      "os.write(fd, f'{os.getpid()} {start}\\n'.encode()); fcntl.flock(fd, fcntl.LOCK_SH); os.set_inheritable(fd, True)\n"
                      "os.execv(sys.argv[2], sys.argv[2:])\n")
            p = subprocess.Popen([sys.executable, "-I", "-c", helper, str(self.root), str(exe), *args], env=self.env())
        self.addCleanup(lambda: (subprocess.run(["pkill", "-9", "-P", str(p.pid)]),
                                 p.poll() is None and p.kill(), p.wait(30)))
        time.sleep(0.5)
        return p

    def gone(self, p):
        subprocess.run(["pkill", "-9", "-P", str(p.pid)])
        p.kill()
        p.wait(30)


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class OlderHosts(HostsAt):
    """Review 40b, finding 8: an OpenCode with the older kernel serves its registry, and 0.1.8 cannot be changed. Every host of this kernel holds
    ROOT/kernel/hosts/<pid>.lock; any other OpenCode of the root, and any capability server 0.1.8 started, is an older host. While one runs the
    takeover and every change of what is served are refused, and `desired` serves only what 0.1.8 serves too: never A there and B here."""

    def test_an_older_host_running_holds_off_the_takeover_and_every_change_of_what_is_served(self):
        first, second, ruler = self.legacy()
        old = self.old_server("looker")
        r = self.ctl("desired")
        self.assertEqual(r.get("error", {}).get("code"), "OLDER_HOST_RUNNING", r)
        self.assertFalse((self.root / "kernel" / "events.jsonl").exists(), "not taken over while it runs")
        self.stop(old)
        self.assertEqual({k: v["version"] for k, v in self.ctl("desired")["servers"].items()}, {"looker": second, "ruler": ruler}, "taken over once it is gone")
        self.old_command("looker")  # (0.1.8's servers below were started before exclusion: after it, 0.1.8 starts none)
        self.admit()
        self.package(code=LOOK + "# this kernel's own\n")
        mine = self.ctl("build", "--id", "looker")["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", mine)["ok"])
        old = self.old_server("looker")
        entries = len(self.ledger().lines())
        for args in (("commit", "--id", "looker", "--version", mine), ("control", "--id", "ruler", "--op", "enable"),
                     ("commit", "--id", "looker", "--version", first)):
            if args[-1] == "enable":  # (2026-12-15, review 41b, finding 6: a change that serves nothing new is made: the breaker's quarantine too)
                self.assertTrue(self.ctl("control", "--id", "ruler", "--op", "disable")["ok"], "taking a version out serves nothing beside 0.1.8")
                entries = len(self.ledger().lines())
            r = self.ctl(*args)
            self.assertEqual(r.get("error", {}).get("code"), "OLDER_HOST_RUNNING", (args, r))
        self.assertEqual(len(self.ledger().lines()), entries, "nothing recorded")
        self.stop(old)
        self.assertTrue(self.ctl("control", "--id", "ruler", "--op", "enable")["ok"])
        old = self.old_server("looker")
        d = self.ctl("desired")
        self.assertEqual({k: v["version"] for k, v in d["servers"].items()}, {"looker": second, "ruler": ruler}, "what both serve alike stays served")
        self.assertTrue(self.ctl("record", "--id", "ruler", "--record", json.dumps({"kind": "failure", "version": ruler, "message": "m"}))["ok"],
                        "a change that does not change what is served is made")
        self.assertTrue(self.ctl("control", "--id", "looker", "--op", "pin", "--version", second)["ok"], "a pin changes nothing that is served")
        self.assertTrue(self.ctl("control", "--id", "looker", "--op", "unpin")["ok"])
        self.stop(old)
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        # an older host of `second` running after it (started before exclusion): this kernel serves `mine`; it is not served here beside it
        old = self.old_server("looker")
        self.assertFalse(self.old("desired").get("ok"), "0.1.8 itself reads no registry now (review 42b, finding 7)")
        d = self.ctl("desired")
        self.assertNotIn("looker", d["servers"], "never A there and B here")
        self.assertEqual(d["withheld"]["looker"]["code"], "OLDER_HOST_RUNNING")
        self.assertEqual(d["servers"]["ruler"]["version"], ruler)
        self.stop(old)
        self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], mine, "served once it is gone")

    def test_an_opencode_of_this_root_without_this_kernels_lock_is_an_older_host_and_with_it_is_not(self):
        first, second, ruler = self.legacy()
        p = self.opencode()
        self.assertEqual(self.ctl("desired").get("error", {}).get("code"), "OLDER_HOST_RUNNING")
        self.gone(p)
        client = self.opencode(serving=False)
        q = self.opencode(lock=True)
        d = self.ctl("desired")
        self.assertTrue(d.get("ok"), d)
        self.assertEqual({k: v["version"] for k, v in d["servers"].items()}, {"looker": second, "ruler": ruler})
        self.assertIsNone(q.poll(), "it holds its lock while it runs")
        self.assertIsNone(client.poll(), "a client that runs no server of its own is no host")


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class Admission(HostsAt):
    """Review 41b, finding 6: 0.1.8 cannot be fenced from inside. The boundary that starts it is the OpenCode configuration; exclusion is
    established there (capctl admission --establish), every change that serves a version checks it and the hosts again, before and after its
    append; without it a root 0.1.8 has a registry in serves only what 0.1.8 serves. With the real 0.1.8: its servers, its plugin named in a
    configuration, a root named only there."""

    def old_opencode(self, configured_only: bool):
        """An OpenCode process that runs a server, holding no lock of this kernel, whose configuration starts the real 0.1.8 for this root: named
        only there (its environment names another root), or by its environment too."""
        home = self.tmp / "elsewhere"
        home.mkdir(exist_ok=True)
        cfg = self.oc_config("oldcfg", OLD.parent.parent / "plugin")
        bin_ = self.tmp / "bin"
        bin_.mkdir(exist_ok=True)
        exe = bin_ / "opencode"
        if not exe.exists():
            shutil.copy2("/bin/sh", exe)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_CONFIG_HOME": str(cfg.parent.parent), **({} if configured_only else {"OPENCODE_CAP_ROOT": str(self.root)})}
        p = subprocess.Popen([str(exe), "-c", "sleep 120 & wait"], env=env, cwd=str(home))
        self.addCleanup(lambda: (subprocess.run(["pkill", "-9", "-P", str(p.pid)]), p.poll() is None and p.kill(), p.wait(30)))
        time.sleep(0.5)
        return p

    def ready(self):
        """0.1.8's capabilities taken over, and a version of this kernel's own of looker, tested."""
        first, second, ruler = self.legacy()
        self.assertTrue(self.ctl("desired")["ok"])
        self.package(code=LOOK + "# this kernel's own\n")
        mine = self.ctl("build", "--id", "looker")["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", mine)["ok"])
        return first, second, ruler, mine

    def test_without_exclusion_established_only_what_0_1_8_serves_is_served_and_switched_on(self):
        first, second, ruler, mine = self.ready()
        r = self.ctl("commit", "--id", "looker", "--version", mine)
        self.assertEqual(r.get("error", {}).get("code"), "ADMISSION_NOT_ESTABLISHED", r)
        self.assertEqual(self.served()["looker"][0], second)
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", second)["ok"], "what 0.1.8 serves may be switched on")
        g = self.oc_config("with-old", REPO / "plugin", OLD.parent.parent / "plugin")
        r = self.ctl("admission", "--establish", "--config", str(g))
        self.assertEqual(r.get("error", {}).get("code"), "ADMISSION_CONFIG", "a configuration that starts 0.1.8 for this root establishes nothing")
        g = self.admit()
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        self.assertEqual(self.served()["looker"][0], mine)
        # the governed configuration edited back to 0.1.8 (by hand): exclusion no longer holds there; served is what 0.1.8 serves
        g.write_text(self.oc_config("with-old", REPO / "plugin", OLD.parent.parent / "plugin").read_text())
        d = self.ctl("desired")
        self.assertNotIn("looker", d["servers"])
        self.assertEqual(d["withheld"]["looker"]["code"], "ADMISSION_NOT_ESTABLISHED")
        self.assertEqual(self.ctl("commit", "--id", "looker", "--version", first).get("error", {}).get("code"), "ADMISSION_NOT_ESTABLISHED")
        g.write_text(self.oc_config("governed", REPO / "plugin").read_text())
        self.assertEqual(self.served()["looker"][0], mine)
        # the way back: refused while a host of this kernel runs
        host = self.opencode(lock=True)
        self.assertEqual(self.ctl("admission", "--release").get("error", {}).get("code"), "HOSTS_RUNNING")
        self.gone(host)
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(self.ctl("desired")["withheld"]["looker"]["code"], "ADMISSION_NOT_ESTABLISHED", "then only what 0.1.8 serves")

    def test_a_root_named_only_in_a_configuration_of_0_1_8_is_an_older_host(self):
        first, second, ruler, mine = self.ready()
        p = self.old_opencode(configured_only=True)
        self.assertEqual(self.ctl("commit", "--id", "looker", "--version", mine).get("error", {}).get("code"), "OLDER_HOST_RUNNING", "seen by its configuration")
        r = self.ctl("admission")
        self.assertEqual(r["older_hosts"], [str(p.pid)], r)
        g = self.oc_config("governed", REPO / "plugin")
        self.assertEqual(self.ctl("admission", "--establish", "--config", str(g)).get("error", {}).get("code"), "OLDER_HOST_RUNNING", "nor established beside it")
        self.gone(p)
        self.admit()
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        p = self.old_opencode(configured_only=True)
        d = self.ctl("desired")
        self.assertEqual(d["withheld"]["looker"]["code"], "OLDER_HOST_RUNNING", "never A there and B here")
        self.assertEqual(d["servers"]["ruler"]["version"], ruler)

    def test_an_older_host_that_starts_on_either_side_of_the_look_never_serves_beside_a_change(self):
        first, second, ruler, mine = self.ready()
        self.old_command("looker")
        self.admit()
        n = 0
        # (2026-12-15, review 42b, finding 5: a commit is the activation protocol, two entries: its pending one (the trial), then the verified
        # one; each is looked at on either side of its append. A refusal after the pending one withdraws it.)
        for side, start, nth, made in (("before the look", "before", 1, []),
                                       ("after the look, before the pending append", "append", 1, ["activation_pending", "undone"]),
                                       ("after the pending append", "admitted", 1, ["activation_pending", "undone"]),
                                       ("after the look, before the verified append", "append", 2, ["activation_pending", "activate", "undone", "activation_reverted"]),
                                       ("after the verified append", "admitted", 2, ["activation_pending", "activate", "undone", "activation_reverted"])):
            for which in ("0.1.8's server", "an OpenCode configured with 0.1.8"):
                with self.subTest(side=side, which=which):
                    n += 1
                    entries = len(self.ledger().lines())
                    begin = lambda: self.old_server("looker") if which == "0.1.8's server" else self.old_opencode(configured_only=True)  # noqa: E731
                    old = None
                    try:
                        if start == "before":
                            old = begin()
                            r = self.ctl("commit", "--id", "looker", "--version", mine)
                        else:
                            p, gate = self.paused(start, "commit", "--id", "looker", "--version", mine, name=f"gate-{n}", CAPCTL_TEST_NTH=str(nth))
                            old = begin()
                            code, r = self.finish(p, gate)
                        self.assertEqual(r.get("error", {}).get("code"), "OLDER_HOST_RUNNING", (side, which, r))
                        rec = self.recorded()["caps"]["looker"]
                        self.assertEqual((rec["active"], rec.get("pending")), (second, None), f"{side}: nothing of it is what the record serves")
                        self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], second, f"{side}: both serve what 0.1.8 serves")
                        ops = [json.loads(x)["op"] for x in self.ledger().lines()[entries:]]
                        self.assertEqual(ops, made, side)
                    finally:
                        if old is not None:
                            (self.stop(old) if which == "0.1.8's server" else self.gone(old))

        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"], "and once it is gone")


class SecretsStayFound(Case):
    """A version's secrets are kept in the keyring under (capability, ROOT, name): the root, not a file in it (capctl launch_argv). The takeover moves
    no root, so what a kernel before it kept is found by the versions after it."""

    def test_a_secret_kept_before_the_takeover_is_found_after_it(self):
        from test_vault import SERVER, manifest
        (self.root / "registry.json").write_text(json.dumps({"schema": "opencode.capability-registry/v1", "capabilities": {}}))
        d = self.project / "tools" / "lock"
        d.mkdir(parents=True)
        (d / "server.py").write_text(SERVER)
        m = manifest(secrets={"pin": "the lock code of the test door, typed on its keypad"})
        m["tests"] = {"smoke": [{"name": "s", "tool": "try_it", "arguments": {}, "expect": {"isError": False}}]}
        (d / "capability.json").write_text(json.dumps(m))
        try:
            import gi
            gi.require_version("Secret", "1")
            from gi.repository import Secret  # noqa: F401
            from capkit import vault
            ring = vault.Keyring("lock", str(self.root))
            ring.put("pin", "kept-before")  # as a kernel before the takeover kept it: under the root
        except Exception as e:  # noqa: BLE001 - no libsecret, or no keyring service in this session
            ring = None
            why = str(e)
        try:
            self.assertTrue(self.ctl("scaffold", "--id", "lock", "--spec", json.dumps({"description": "d", "from": str(d)}))["ok"])
            self.assertTrue((self.root / "kernel" / "state.json").exists(), "taken over")
            b = self.ctl("build", "--id", "lock")
            self.ctl("record", "--id", "lock", "--record", json.dumps({"kind": "approval", "version": b["version"], "escalations": b["tier"]["escalations"]}))
            t = self.ctl("test", "--id", "lock", "--version", b["version"])
            self.assertTrue(t["ok"], t)
            argv = self.ctl("plan", "--id", "lock", "--version", b["version"])["config"]["command"]
            i = argv.index("--secrets")
            self.assertEqual(argv[i + 1:i + 3], ["lock", str(self.root)], "keyed by the root, as before the takeover")
            if ring is None:
                self.skipTest(f"no keyring to look into here: {why}")
            ring.put("pin", "kept-before")  # the smoke test dropped it
            said = json.loads(self.call("lock", b["version"], "try_it"))
            self.assertEqual(said["first"], "•••", "found, and struck out of the answer as the secret it is (not found would be null)")
        finally:
            if ring is not None:
                for name in ("pin", "pin:watch-1"):
                    try:
                        ring.drop(name)
                    except Exception:  # noqa: BLE001
                        pass


class NoLegacy(Case):
    """A root nobody used before: looking writes nothing, the first change writes the state; the older kernel's names are never made."""

    def test_looking_writes_nothing_and_the_first_change_is_in_the_kernels_folder(self):
        self.assertTrue(self.ctl("desired")["ok"])
        self.assertTrue(self.ctl("recover")["ok"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["project.json"])
        self.package()
        b = self.ctl("build", "--id", "looker")
        self.assertTrue(b["ok"], b)
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name not in ("logs", "state", "smoke")), ["kernel", "project.json"])
        self.assertFalse(any((self.root / x).exists() for x in (*LEGACY_FILES, "packages", "hosts", "txn")))



class Publication(Stopping, Case):
    """Review 41b, findings 9 and 10: what a build or a takeover publishes is durable before the entry that names it, and a build the ledger does
    not take changes nothing of the draft: its branch, its index (with what is staged in it) and its files."""

    def draft_git(self, *args, data=None):
        d = self.tmp / "drafts" / "looker"
        return subprocess.run(["git", *args], input=data, capture_output=True, check=True, cwd=d,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "GIT_DIR": str(self.root / "history" / "looker"), "GIT_WORK_TREE": str(d),
                                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout

    def git_state(self):
        g = self.root / "history" / "looker"
        return {"refs": self.draft_git("for-each-ref", "--format=%(refname) %(objectname)"), "head": (g / "HEAD").read_bytes(),
                "index": (g / "index").read_bytes(), "files": files_of(self.tmp / "drafts" / "looker")}

    def test_a_build_the_ledger_does_not_take_leaves_the_drafts_branch_index_and_files_byte_for_byte(self):
        r = self.ctl("scaffold", "--id", "looker", "--spec", json.dumps({"description": "d", "tools": [{"name": "look", "description": "looks"}], "smoke": [{"tool": "look", "arguments": {}, "expect": {"isError": False}}]}))
        self.assertTrue(r["ok"], r)  # a draft of the kernel's: its history kept in ROOT/history
        first = self.ctl("build", "--id", "looker")
        self.assertTrue(first["ok"], first)
        self.assertEqual(self.draft_git("rev-parse", "HEAD").decode().strip(), first["git"], "a build that is taken is the draft's commit")
        server = self.tmp / "drafts" / "looker" / "server.py"
        for n, (how, at) in enumerate((("refused", "append-refused"), ("killed", "append"), ("killed", "place"), ("killed", "publish"))):
            with self.subTest(how=how, at=at):
                base = server.read_text().split("# staged A")[0].split("# working B")[0]
                server.write_text(base + f"# staged A {n}\n")
                self.draft_git("add", "server.py")  # what is staged: A
                server.write_text(base + f"# working B {n}\n")  # what is in the file: B
                (server.parent / f"new-{n}.txt").write_text("not tracked yet")
                before = self.git_state()
                code, out = self.stopped(at, "build", "--id", "looker")
                self.assertNotEqual(code, 0, (at, out))
                self.assertEqual(self.git_state(), before, f"{how} at {at}: the draft's refs, index (staged A) and files are as they were")
                self.assertTrue(self.draft_git("show", ":server.py").endswith(f"# staged A {n}\n".encode()), at)
        b = self.ctl("build", "--id", "looker")
        self.assertTrue(b["ok"], b)
        self.assertEqual(self.draft_git("rev-parse", "HEAD").decode().strip(), b["git"], "taken: then it is the branch's")

    def traced(self, *args):
        (self.tmp / "traced.py").write_text(TRACED)
        trace = self.tmp / f"trace-{os.urandom(3).hex()}.json"
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "traced.py"), str(REPO), *args], capture_output=True, text=True,
                             env=self.env(CAPCTL_TEST_TRACE=str(trace)), timeout=600)
        return json.loads(out.stdout.strip().splitlines()[-1]), json.loads(trace.read_text())

    def test_a_built_package_is_durable_file_by_file_and_folder_by_folder_before_its_entry(self):
        d = self.package()
        (d / "lib").mkdir()
        (d / "lib" / "deep").mkdir()
        (d / "lib" / "deep" / "data.txt").write_text("x")
        self.package()
        r, log = self.traced("build", "--id", "looker")
        self.assertTrue(r["ok"], r)
        self.assertTrue(any(k == "rename" for k, *_ in log), "the package was put in its place")
        self.assertEqual(unsynced(log, os.path.realpath(self.root / "kernel" / "packages")), [])


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class TakeoverDurable(Taken):
    def test_every_copy_a_takeover_makes_is_durable_before_the_entry_that_names_it(self):
        self.legacy()
        (self.tmp / "traced.py").write_text(TRACED)
        trace = self.tmp / "trace.json"
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "traced.py"), str(REPO), "desired"], capture_output=True, text=True,
                             env={**os.environ, "OPENCODE_CAP_ROOT": str(self.root), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts"),
                                  "XDG_CACHE_HOME": str(self.tmp / "cache"), "CAPCTL_TEST_TRACE": str(trace)}, timeout=600)
        self.assertTrue(json.loads(out.stdout.strip().splitlines()[-1])["ok"], out.stdout[-800:] + out.stderr[-800:])
        log = json.loads(trace.read_text())
        self.assertGreaterEqual(sum(1 for k, *p in log if k == "rename" and "/kernel/packages/" in p[1]), 3, "three versions copied")
        self.assertEqual(unsynced(log, os.path.realpath(self.root / "kernel" / "packages")), [])


class LongEntries(unittest.TestCase):
    """Round 41, the production copy: the takeover's entry carried the whole state (159 KB); the ledger hashed the last 64 KiB as its last
    line, so every change after the takeover was refused (LEDGER_PROBLEM). An entry follows the last whole line, however long."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp(prefix="capkernel-long-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def follow(self, ledger):
        last = [line for line in ledger.path.read_bytes().split(b"\n")[:-1] if line.strip()][-1]
        return {"op": "next", "prev": hashlib.sha256(last).hexdigest()}

    def test_an_entry_follows_a_last_line_longer_than_any_window(self):
        for sizes in ((300_000,), (70_000, 70_000), (10, 65_530), (65_536 * 4 + 1,), (200_000, 5)):
            with self.subTest(sizes=sizes):
                ledger = Ledger(self.dir / f"events-{'-'.join(map(str, sizes))}.jsonl")
                for size in sizes:
                    ledger.append({"op": "big", "note": "x" * size})
                ledger.append_entry(self.follow(ledger))
                self.assertEqual(json.loads(ledger.path.read_bytes().split(b"\n")[-2])["op"], "next")

    def test_a_piece_without_its_end_after_a_long_line_is_not_followed(self):
        ledger = Ledger(self.dir / "events.jsonl")
        ledger.append({"op": "big", "note": "x" * 150_000})
        rec = self.follow(ledger)
        with open(ledger.path, "ab") as f:
            f.write(b'{"op": "torn", "note": "' + b"y" * 100_000)  # a stop before the newline
        ledger.append_entry(rec)
        lines = ledger.path.read_bytes().split(b"\n")
        self.assertEqual([json.loads(line)["op"] for line in lines[:-1]], ["big", "next"])


if __name__ == "__main__":
    unittest.main()
