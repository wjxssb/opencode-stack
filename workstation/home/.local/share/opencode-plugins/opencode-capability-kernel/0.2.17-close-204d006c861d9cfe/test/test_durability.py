"""Durability decisions (review 42b, findings 9 and 10). Real capctl on scratch roots, and the git publication helpers on scratch repositories.

Finding 9: the ledger put in its place, then its folder cannot be synced (from that sync on, or from a later one: a failing disk fails every sync
after). The command is stopped at each later write, or not at all; then a power cut keeps any subset of what was not durable at the kernel's folder
(each rename or removal there since its last successful sync: a cut keeps some of them and loses the others). The next command, on a healthy disk,
must find a consistent working version: the ledger verifies, the checkpoint is level, what is served is what is recorded, the version that was
served before is still served, a version answered as built is in the record, and every version in the record has its package.

Finding 10: a build's commit is published while the person stages a newer edit (git add) in its draft; and a publication is stopped between the
branch's move (update-ref) and the index (at every step of it): after the next git operation of the kernel the branch and the index are what they
should be, and nothing the person staged is lost.

Review 43b, findings 6 and 7 (GitLedgerTransaction): a build is stopped at every boundary from its staged objects through its ledger entry and the
publication's journal to the branch's move and the index; then a power cut drops every write that was not made durable (POWERCUT records each
fsync: a file keeps the bytes it was last synced with, a folder the entries it had when it was last synced; whatever was never synced is lost, a
file never synced is left empty), or none (a plain stop). After a restart (the same bytes built again, which must not hide anything), the branch,
the index, the recorded Git status and the rebuild's answer agree, and every commit the record or the branch names is readable with its tree."""
import hashlib
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_trust import LOOK, REPO, Case  # noqa: E402
from test_own_state import STOPPED, Stopping  # noqa: E402

sys.path.insert(0, str(REPO))
from capkit import boundary  # noqa: E402
from capkit.store import Ledger  # noqa: E402

# capctl with a disk whose kernel folder cannot be synced from the FAULT_FROM-th sync after the ledger's new file took its place (0: that very
# sync), stopped (os._exit) at its CRASH_AT-th write after it (-1: never). What a power cut could take back is written to MODEL: every rename and
# removal in the kernel's folder since its last successful sync, in order, with each path's bytes before the first of them.
FAULTY = '''import atexit, json, os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import capctl, store
kdir = os.path.realpath(os.path.join(os.environ["OPENCODE_CAP_ROOT"], "kernel"))
fault_from, crash_at, model = int(os.environ["FAULT_FROM"]), int(os.environ["CRASH_AT"]), os.environ["MODEL"]
st = {"armed": False, "syncs": 0, "writes": 0, "crashed": False}
orig, ops = {}, []
RECORD = ("events.jsonl", "events.jsonl.unsettled", "state.json")  # what the record is (temporaries and locks beside it are never read as it)
def here(p):
    return os.path.dirname(os.path.realpath(str(p))) == kdir
def record(p):
    return here(p) and os.path.basename(str(p)) in RECORD
def content(p):
    try:
        with open(p, "rb") as f:
            return f.read().hex()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
def dump():
    with open(model, "w") as f:
        json.dump({"orig": orig, "ops": ops, "armed": st["armed"], "writes": st["writes"], "crashed": st["crashed"]}, f)
real_exit = os._exit
def exiting(code):
    dump()
    real_exit(code)
os._exit = exiting
atexit.register(dump)
def point():
    if st["armed"]:
        if st["writes"] == crash_at:
            st["crashed"] = True
            exiting(9)
        st["writes"] += 1
def track(p, before):
    p = os.path.realpath(str(p))
    if p not in orig:
        orig[p] = before
    ops.append([p, content(p)])
real_replace, real_rename, real_unlink = os.replace, os.rename, os.unlink
def moving(real):
    def move(src, dst, *a, **k):
        if not here(dst) and not here(src):
            return real(src, dst, *a, **k)
        point()
        before = content(dst)
        r = real(src, dst, *a, **k)
        if not st["armed"] and os.path.basename(str(dst)) == "events.jsonl":
            st["armed"] = True
        if st["armed"] and record(dst):
            track(dst, before)  # (a temporary it came from is cleared by the next writer either way)
        return r
    return move
os.replace, os.rename = moving(real_replace), moving(real_rename)
def unlink(p, *a, **k):
    if not here(p) or k.get("dir_fd") is not None:
        return real_unlink(p, *a, **k)
    point()
    before = content(p)
    r = real_unlink(p, *a, **k)
    if st["armed"] and record(p):
        track(p, before)
    return r
os.unlink = unlink
def syncing(real):
    def sync(p):
        if st["armed"] and os.path.realpath(str(p)) == kdir:
            point()
            n = st["syncs"]
            st["syncs"] += 1
            if n >= fault_from:
                raise OSError(5, "injected: the kernel folder cannot be synced")
            r = real(p)
            orig.clear()
            ops.clear()  # durable now
            return r
        return real(p)
    return sync
store.fsync_dir = syncing(store.fsync_dir)
capctl.fsync_dir = store.fsync_dir
store._fsync_path = syncing(store._fsync_path)
for name in ("force_rmtree", "place"):
    real = getattr(capctl, name)
    def wrapped(*a, _real=real, **k):
        point()
        return _real(*a, **k)
    setattr(capctl, name, wrapped)
sys.exit(capctl.main())
'''

# A disk whose kernel folder cannot be synced at all (every command, from its start).
BROKEN_DISK = '''import os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import capctl, store
kdir = os.path.realpath(os.path.join(os.environ["OPENCODE_CAP_ROOT"], "kernel"))
def syncing(real):
    def sync(p):
        if os.path.realpath(str(p)) == kdir:
            raise OSError(5, "injected: the kernel folder cannot be synced")
        return real(p)
    return sync
store.fsync_dir = syncing(store.fsync_dir)
capctl.fsync_dir = store.fsync_dir
store._fsync_path = syncing(store._fsync_path)
sys.exit(capctl.main())
'''


def set_file(path: str, hexed) -> None:
    if hexed is None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    else:
        with open(path, "wb") as f:
            f.write(bytes.fromhex(hexed))


class LedgerDurability(Case):
    """Review 42b, finding 9."""

    def setUp(self):
        super().setUp()
        (self.root / "project.json").unlink()
        (self.tmp / "faulty.py").write_text(FAULTY)
        (self.tmp / "broken.py").write_text(BROKEN_DISK)

    def env(self, **more):
        return {**os.environ, "OPENCODE_CAP_ROOT": str(self.root), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts"), "XDG_CACHE_HOME": str(self.tmp / "cache"), **more}

    def run_script(self, script, *args, **more):
        out = subprocess.run([sys.executable, "-B", str(self.tmp / script), str(REPO), *args], capture_output=True, text=True, env=self.env(**more), timeout=600)
        lines = out.stdout.strip().splitlines()
        try:
            return out.returncode, json.loads(lines[-1]) if lines else None, out.stderr
        except ValueError:
            return out.returncode, None, out.stderr

    def snapshot(self, into: Path) -> None:
        subprocess.run(["sh", "-c", f"chmod -R u+w {into} 2>/dev/null; rm -rf {into}"], check=True)
        shutil.copytree(self.root, into, symlinks=True)

    def restore(self, src: Path) -> None:
        subprocess.run(["sh", "-c", f"chmod -R u+w {self.root} 2>/dev/null; rm -rf {self.root}"], check=True)
        shutil.copytree(src, self.root, symlinks=True)

    def source(self, code=LOOK):
        self.package(code=code)
        r = self.ctl("register", "--source", str(self.project / "tools" / "looker"))
        self.assertTrue(r["ok"], r)

    def consistent(self, what: str, answered_ok: bool, served_before):
        """The record after recovery on a healthy disk: whole, level, served as recorded; the version served before still served; the version
        answered as built in it; every version in it with its package. The version B, if it is in the record."""
        s, d = self.ctl("state", "--id", "looker"), self.ctl("desired")
        self.assertTrue(s.get("ok", True) and "error" not in s, (what, s))
        self.assertTrue(s["consistent"] and not s.get("open"), (what, s))
        led = Ledger(self.root / "kernel" / "events.jsonl", make=False)
        self.assertTrue(led.verify()["ok"], what)
        lines = led.lines()
        st = json.loads((self.root / "kernel" / "state.json").read_text())
        self.assertEqual((st["seq"], st["head"]), (len(lines), hashlib.sha256(lines[-1]).hexdigest()), f"{what}: the checkpoint is level")
        self.assertEqual(s["active"], served_before, f"{what}: the version served before is served")
        self.assertEqual(d["servers"].get("looker", {}).get("version"), served_before, (what, d))
        c = self.reg("looker")
        for ver, v in c["versions"].items():
            self.assertTrue(os.path.isdir(v["dir"]), f"{what}: {ver} is in the record without its package")
        return c

    def test_a_folder_that_cannot_be_synced_after_the_ledger_took_its_place(self):
        self.source()
        a = self.ctl("build", "--id", "looker")
        self.assertTrue(a["ok"], a)
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", a["version"])["ok"])
        served = a["version"] if self.ctl("commit", "--id", "looker", "--version", a["version"]).get("ok") else None
        self.source(LOOK + "# the next one\n")
        base = self.tmp / "base"
        self.snapshot(base)
        model = self.tmp / "model.json"
        tried = 0
        for fault_from in (0, 1, 2):
            crash_at, m = 0, {"crashed": True}
            while m["crashed"] and crash_at < 40:
                m = {"crashed": False}
                with self.subTest(fault_from=fault_from, crash_at=crash_at):
                    self.restore(base)
                    model.unlink(missing_ok=True)
                    code, said, err = self.run_script("faulty.py", "build", "--id", "looker", FAULT_FROM=str(fault_from), CRASH_AT=str(crash_at), MODEL=str(model))
                    m = json.loads(model.read_text())
                    self.assertTrue(m["armed"], (said, err[-800:]))
                    answered_ok = bool(said and said.get("ok")) and not m["crashed"]
                    b = said.get("version") if answered_ok else None
                    after = self.tmp / "after"
                    self.snapshot(after)
                    n = len(m["ops"])
                    for keep in itertools.product((False, True), repeat=n):
                        what = f"fault from sync {fault_from}, stopped at write {crash_at}{' (not reached)' if not m['crashed'] else ''}, a cut keeping {keep} of {[os.path.basename(p) for p, _ in m['ops']]}"
                        self.restore(after)
                        final = dict(m["orig"])
                        for (p, now), kept in zip(m["ops"], keep):
                            if kept:
                                final[p] = now
                        for p, x in final.items():
                            set_file(p, x)
                        c = self.consistent(what, answered_ok, served)
                        if answered_ok:
                            self.assertIn(b, c["versions"], f"{what}: answered as built ({said}), and not in the record after the cut")
                        tried += 1
                crash_at += 1
        self.assertGreater(tried, 6)

    def test_an_undecided_commit_point_stops_and_nothing_is_read_until_the_folder_syncs(self):
        """The sync after the mark is removed fails (fault from the second sync): whether the entry survives a cut cannot be told, so the command
        stops with nothing told; while the folder still cannot be synced, nothing is read as decided; once it can, the next command decides."""
        self.source()
        a = self.ctl("build", "--id", "looker")
        self.assertTrue(a["ok"], a)
        self.source(LOOK + "# the next one\n")
        model = self.tmp / "model.json"
        code, said, err = self.run_script("faulty.py", "build", "--id", "looker", FAULT_FROM="1", CRASH_AT="-1", MODEL=str(model))
        self.assertFalse(said and said.get("ok"), (said, err[-800:]))
        code, look, err = self.run_script("broken.py", "state", "--id", "looker")
        self.assertEqual((look or {}).get("error", {}).get("code"), "LEDGER_UNSETTLED", (look, err[-800:]))
        c = self.consistent("after the disk is healthy again", False, None)
        for ver, v in c["versions"].items():
            self.assertTrue(os.path.isdir(v["dir"]), ver)

    def test_a_failed_sync_after_the_rename_is_not_made_and_the_ledger_is_whole(self):
        """At the level of the ledger: the line after a failed sync is void for every reader at once, and the next writer takes it out."""
        from capkit import store
        led = Ledger(self.tmp / "l" / "events.jsonl")
        led.append({"op": "a"})
        before = led.path.read_bytes()
        real_sync, real_replace, seen = store.fsync_dir, os.replace, []

        def replace(src, dst, *x, **k):
            r = real_replace(src, dst, *x, **k)
            if str(dst).endswith("events.jsonl"):
                seen.append("replaced")
            return r

        def sync(p):
            if seen:
                raise OSError(5, "injected")
            return real_sync(p)
        os.replace, store.fsync_dir = replace, sync
        try:
            with self.assertRaises(OSError):
                led.append({"op": "b"})
            self.assertEqual([r["op"] for r in led.read()], ["a"], "not made: no reader sees it")
            self.assertTrue(led.verify()["ok"])
        finally:
            os.replace, store.fsync_dir = real_replace, real_sync
        led.append({"op": "c"})
        self.assertEqual([r["op"] for r in led.read()], ["a", "c"])
        self.assertTrue(led.path.read_bytes().startswith(before))


# The publication helpers on a scratch repository, as git's sandbox runs them (GIT_DIR, GIT_WORK_TREE): a commit staged, then published, the
# process stopped (os._exit) at its STOP_AT-th step of the publication (a git command, a rename or removal of a file of the git folder), or never.
PUBLISH = '''import json, os, subprocess, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import boundary
os.environ[boundary.AUTHORITY_ENV] = str(boundary.publication_authority(os.environ["GIT_DIR"]))  # as capctl hands it to git's sandbox
wt, stop_at, out = os.environ["GIT_WORK_TREE"], int(os.environ["STOP_AT"]), os.environ["OUT"]
staged = json.loads(open(os.environ["STAGED"]).read())
n = [0]
def step():
    if n[0] == stop_at:
        os._exit(9)
    n[0] += 1
real_git = boundary._git
def git(*a, **k):
    step()
    r = real_git(*a, **k)
    return r
boundary._git = git
for name in ("replace", "unlink", "link"):
    real = getattr(os, name)
    def wrapped(*a, _real=real, **k):
        if str(a[0]).startswith(os.environ["GIT_DIR"]):
            step()
        return _real(*a, **k)
    setattr(os, name, wrapped)
args = [staged["commit"], staged["head"]] + ([staged["pre"]] if "pre" in staged else [])
r = boundary.published(wt, *args)
open(out, "w").write(json.dumps({"steps": n[0], **r}))
'''

STAGE = '''import json, os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import boundary
os.environ[boundary.AUTHORITY_ENV] = str(boundary.publication_authority(os.environ["GIT_DIR"]))  # as capctl hands it to git's sandbox
print(json.dumps(boundary.commit(os.environ["GIT_WORK_TREE"], sys.argv[1], publish=False)))
'''


class GitPublication(unittest.TestCase):
    """Review 42b, finding 10, on the publication helpers themselves."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="capkernel-publish-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "publish.py").write_text(PUBLISH)
        (self.tmp / "stage.py").write_text(STAGE)

    def repo(self, name):
        wt, gd = self.tmp / name / "wt", self.tmp / name / "gd"
        wt.mkdir(parents=True)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "LANG": "C.UTF-8", "GIT_DIR": str(gd), "GIT_WORK_TREE": str(wt),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "init", "-q", "-b", "main", str(gd)], check=True, env=env, capture_output=True)
        for f, x in (("a.txt", "a\n"), ("b.txt", "b\n"), ("c.txt", "c\n")):
            (wt / f).write_text(x)
        self.git(env, "add", "-A")
        self.git(env, "commit", "-qm", "first")
        return wt, env

    def git(self, env, *args, check=True):
        r = subprocess.run(["git", *args], cwd=env["GIT_WORK_TREE"], env=env, capture_output=True)
        if check and r.returncode:
            raise AssertionError(r.stderr.decode())
        return r.stdout

    def stage(self, env, message="build"):
        r = subprocess.run([sys.executable, "-I", "-B", str(self.tmp / "stage.py"), str(REPO), message], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def publish(self, env, staged, stop_at=-1):
        (self.tmp / "staged.json").write_text(json.dumps(staged))
        out = self.tmp / "published.json"
        out.unlink(missing_ok=True)
        r = subprocess.run([sys.executable, "-I", "-B", str(self.tmp / "publish.py"), str(REPO)], env={**env, "STOP_AT": str(stop_at), "OUT": str(out),
                           "STAGED": str(self.tmp / "staged.json")}, capture_output=True, text=True, timeout=120)
        return r.returncode, json.loads(out.read_text()) if out.exists() else None, r.stderr

    def entries(self, env, index_of=None):
        """{path: (mode, object, stage)} of the index (or of a commit's tree)."""
        if index_of:
            raw = self.git(env, "ls-tree", "-r", "-z", index_of)
            return {r.split(b"\t", 1)[1]: (r.split()[0], r.split()[2]) for r in raw.split(b"\0") if r}
        raw = self.git(env, "ls-files", "--stage", "-z")
        return {r.split(b"\t", 1)[1]: (r.split()[0], r.split()[1]) for r in raw.split(b"\0") if r}

    def head(self, env):
        return self.git(env, "rev-parse", "HEAD").decode().strip()

    def test_a_newer_staged_edit_is_kept_when_the_build_is_published(self):
        wt, env = self.repo("concurrent")
        (wt / "a.txt").write_text("A\n")
        self.git(env, "add", "a.txt")  # staged A
        (wt / "b.txt").write_text("b, unstaged\n")  # in the work tree only: the build commits it
        staged = self.stage(env)
        (wt / "a.txt").write_text("A2\n")
        self.git(env, "add", "a.txt")  # a newer edit staged while the build is being published
        code, r, err = self.publish(env, staged)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.head(env), staged["commit"], "the build's commit is the branch's")
        tree, index = self.entries(env, staged["commit"]), self.entries(env)
        self.assertEqual(self.git(env, "show", ":a.txt"), b"A2\n", "the newer staged edit is in the index")
        self.assertEqual(self.git(env, "show", "HEAD:a.txt"), b"A\n")
        self.assertEqual({k: v for k, v in index.items() if k != b"a.txt"}, {k: v for k, v in tree.items() if k != b"a.txt"},
                         "everything else in the index is the build's tree")
        self.assertFalse((Path(env["GIT_DIR"]) / "index.lock").exists())

    def test_without_a_newer_edit_the_index_is_the_builds_tree(self):
        wt, env = self.repo("plain")
        (wt / "a.txt").write_text("A\n")
        self.git(env, "add", "a.txt")
        (wt / "b.txt").write_text("b, unstaged\n")
        staged = self.stage(env)
        code, r, err = self.publish(env, staged)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.entries(env), self.entries(env, staged["commit"]))
        self.assertEqual(self.git(env, "diff", "--cached", "--name-only", "HEAD"), b"")

    def test_a_publication_stopped_at_every_step_is_finished_by_the_next_git_operation(self):
        """Stopped at each step (between update-ref and the index above all), with or without a newer edit staged before it: after the next
        operation of the kernel on that history (a commit staged), the branch is the head it was made on with the index as it was, or the build's
        commit with the index its tree and the newer edit."""
        stop_at, seen_moved_unindexed = 0, False
        while True:
            for newer in (False, True):
                with self.subTest(stop_at=stop_at, newer=newer):
                    wt, env = self.repo(f"stop-{stop_at}-{int(newer)}")
                    (wt / "a.txt").write_text("A\n")
                    self.git(env, "add", "a.txt")
                    (wt / "b.txt").write_text("b, unstaged\n")
                    old_head = self.head(env)
                    staged = self.stage(env)
                    if newer:
                        (wt / "a.txt").write_text("A2\n")
                        self.git(env, "add", "a.txt")
                    before = self.entries(env)
                    code, r, err = self.publish(env, staged, stop_at)
                    done = r is not None
                    if not done:
                        moved = self.head(env) == staged["commit"]
                        if moved and self.entries(env) != self.entries(env, staged["commit"]):
                            seen_moved_unindexed = True  # stopped between update-ref and the index
                    self.stage(env, "the next")  # the next git operation of the kernel on this history (its commit is not published)
                    now, index, tree = self.head(env), self.entries(env), self.entries(env, staged["commit"])
                    expect = {**tree, **({b"a.txt": before[b"a.txt"]} if newer else {})}
                    if now == old_head:
                        self.assertEqual(index, before, "not published: the index as it was")
                    else:
                        self.assertEqual(now, staged["commit"])
                        self.assertEqual(index, expect, "published: the index is the build's tree, with the newer staged edit")
                    self.assertFalse((Path(env["GIT_DIR"]) / "index.lock").exists(), "no lock is left to the person")
                    self.git(env, "add", "c.txt")  # the person's git works on it
            if done:
                break
            stop_at += 1
        self.assertTrue(seen_moved_unindexed, "a stop between update-ref and the index was tried")

    def test_an_object_a_power_cut_left_empty_is_written_again(self):
        """Review 43b, finding 6: git never writes an object again that it finds there, whatever the file holds. An empty object file (what a
        power cut leaves of one never synced) must not become part of a commit the kernel names: it is found, taken away and written whole."""
        wt, env = self.repo("emptied")
        (wt / "a.txt").write_text("A, after a power cut\n")
        oid = self.git(env, "hash-object", "a.txt").decode().strip()  # its name (not written)
        obj = Path(env["GIT_DIR"]) / "objects" / oid[:2] / oid[2:]
        obj.parent.mkdir(exist_ok=True)
        obj.write_bytes(b"")  # left empty by a power cut after an earlier write of the same bytes
        r = subprocess.run([sys.executable, "-I", "-B", str(self.tmp / "stage.py"), str(REPO), "build"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, f"the commit could not be made: {r.stderr[-600:]}")
        staged = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(self.git(env, "cat-file", "-p", f"{staged['commit']}:a.txt"), b"A, after a power cut\n")
        self.assertEqual(self.git(env, "fsck", "--strict", "--no-dangling"), b"", "the repository is whole")


class BuildPublication(Stopping, Case):
    """Review 42b, finding 10, end to end: a real build paused before its commit is published, a newer edit staged, then let on."""

    def draft_git(self, *args, data=None, check=True):
        d = self.tmp / "drafts" / "looker"
        r = subprocess.run(["git", *args], input=data, capture_output=True, cwd=d,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "GIT_DIR": str(self.root / "history" / "looker"), "GIT_WORK_TREE": str(d),
                                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        if check and r.returncode:
            raise AssertionError(r.stderr.decode())
        return r.stdout

    def test_a_build_published_after_a_newer_edit_was_staged_keeps_it(self):
        r = self.ctl("scaffold", "--id", "looker", "--spec", json.dumps({"description": "d", "tools": [{"name": "look", "description": "looks"}], "smoke": [{"tool": "look", "arguments": {}, "expect": {"isError": False}}]}))
        self.assertTrue(r["ok"], r)
        first = self.ctl("build", "--id", "looker")
        self.assertTrue(first["ok"], first)
        server = self.tmp / "drafts" / "looker" / "server.py"
        base = server.read_text()
        server.write_text(base + "# A\n")
        self.draft_git("add", "server.py")  # staged A
        p, gate = self.paused("git_publish", "build", "--id", "looker")
        server.write_text(base + "# A2\n")
        self.draft_git("add", "server.py")  # a newer edit staged before the build's commit is published
        code, said = self.finish(p, gate)
        self.assertTrue(said.get("ok"), said)
        self.assertEqual(self.draft_git("rev-parse", "HEAD").decode().strip(), said["git"], "the build's commit is the branch's")
        self.assertTrue(self.draft_git("show", "HEAD:server.py").endswith(b"# A\n"))
        self.assertTrue(self.draft_git("show", ":server.py").endswith(b"# A2\n"), "the newer staged edit is still staged")
        others = lambda raw: sorted(x for x in raw.split(b"\0") if x and not x.endswith(b"\tserver.py"))  # noqa: E731
        self.assertEqual(others(self.draft_git("ls-files", "--stage", "-z")),
                         others(b"\0".join(b"%s %s 0\t%s" % (r.split()[0], r.split()[2], r.split(b"\t", 1)[1]) for r in self.draft_git("ls-tree", "-r", "-z", "HEAD").split(b"\0") if r)),
                         "everything else in the index is the build's tree")
        self.assertFalse((self.root / "history" / "looker" / "index.lock").exists())



# capctl stopped (os._exit) at its CRASH_AT-th boundary (-1: never): before each git command of a commit or a publication, each fsync, rename,
# removal or link in the draft's git folder or the kernel's own folder (kernel/, not the packages below it), and each of capctl's pause points.
# Every fsync in the watched folders (WATCH) is recorded to RECORD: a folder's entries as they are then, a file's bytes as they are then; that is
# all a power cut keeps of what was written since the base; a sync of the whole file system (boundary._syncfs, review 46b) records every watched
# folder and file as it then is. git's sandbox runs in this process (its boundary code as it is: cmd__commit), so that its fsyncs are seen;
# FSYNC_FAIL: an fsync of a path with this in it fails (EIO), and so does a sync of the whole file system that holds it.
POWERCUT = r"""import io, json, os, sys
sys.path.insert(0, sys.argv.pop(1))
from capkit import boundary, capctl
crash_at, record, fail = int(os.environ["CRASH_AT"]), os.environ["RECORD"], os.environ.get("FSYNC_FAIL")
watch = [os.path.realpath(x) for x in os.environ["WATCH"].split(":")]
deep, shallow = os.path.realpath(os.environ["POINTS_DEEP"]), os.path.realpath(os.environ["POINTS_SHALLOW"])
st = {"n": 0, "crashed": False, "dirs": {}, "files": {}, "at": []}
def within(p, tops):
    p = os.path.realpath(str(p)) if not os.path.islink(str(p)) else os.path.join(os.path.realpath(os.path.dirname(str(p))), os.path.basename(str(p)))
    return any(p == t or p.startswith(t + os.sep) for t in tops)
def pointed(p, folder=False):
    # a boundary: a name in the git folder (at any depth), or in the kernel's own folder itself (not the packages below it)
    p = os.path.realpath(str(p)) if folder else os.path.join(os.path.realpath(os.path.dirname(str(p))), os.path.basename(str(p)))
    d = p if folder else os.path.dirname(p)
    return d == deep or d.startswith(deep + os.sep) or d == shallow
def dump():
    with open(record, "w") as f:
        json.dump({"n": st["n"], "crashed": st["crashed"], "dirs": st["dirs"], "files": st["files"], "at": st["at"]}, f)
def point(what):
    if st["n"] == crash_at:
        st["crashed"] = True
        st["at"].append(what)
        dump()
        os._exit(9)
    st["n"] += 1
def listing(path):
    out = {}
    for e in os.scandir(path):
        i = e.stat(follow_symlinks=False)
        kind = "d" if e.is_dir(follow_symlinks=False) else "l" if e.is_symlink() else "f" if e.is_file(follow_symlinks=False) else "o"
        out[e.name] = [i.st_ino, kind, i.st_mode & 0o7777, os.readlink(e.path) if kind == "l" else None, i.st_ctime_ns]
    return out
real_fsync = os.fsync
def fsync(fd):
    fd = fd if isinstance(fd, int) else fd.fileno()
    path = os.readlink(f"/proc/self/fd/{fd}")
    seen = any(path == t or path.startswith(t + os.sep) for t in watch)
    if seen and pointed(path, os.path.isdir(path)):
        point(f"fsync {path}")
    if fail and fail in path:
        raise OSError(5, "injected: the disk cannot sync " + path)
    real_fsync(fd)
    if seen:
        i = os.fstat(fd)
        if os.path.isdir(path):
            st["dirs"][str(i.st_ino)] = listing(path)
        else:
            with open(f"/proc/self/fd/{fd}", "rb") as f:
                st["files"][str(i.st_ino)] = [f.read().hex(), i.st_ctime_ns]
os.fsync = fsync
for name in ("replace", "rename", "unlink", "link"):
    real = getattr(os, name)
    def wrapped(*a, _real=real, _name=name, **k):
        if k.get("dir_fd") is None and any(pointed(x) for x in a[:2] if isinstance(x, (str, bytes, os.PathLike))):
            point(f"{_name} {a[-1] if _name != 'unlink' else a[0]}")
        return _real(*a, **k)
    setattr(os, name, wrapped)
if hasattr(boundary, "_syncfs"):  # the repository's whole file system synced (review 46b): a boundary, and every watched folder durable as it is
    real_syncfs = boundary._syncfs
    def syncfs():
        point("syncfs")
        if fail and any(within(fail, [t]) for t in watch):
            raise OSError(5, "injected: the disk cannot sync " + fail)
        real_syncfs()
        for top in watch:
            for here, subs, names in os.walk(top):
                st["dirs"][str(os.lstat(here).st_ino)] = listing(here)
                for n in names:
                    p = os.path.join(here, n)
                    i = os.lstat(p)
                    if os.path.isfile(p) and not os.path.islink(p):
                        with open(p, "rb") as f:
                            st["files"][str(i.st_ino)] = [f.read().hex(), i.st_ctime_ns]
    boundary._syncfs = syncfs
real_git = boundary._git
def git(*a, **k):
    point("git " + a[0])
    return real_git(*a, **k)
boundary._git = git
real_paused = capctl._paused
def paused(at):
    point("pause " + at)
capctl._paused = paused
def in_process(git_dir, work_tree, req):
    env, saved, stdin, entered = boundary.git_env(git_dir, work_tree, capctl.HOMEDIR), dict(os.environ), sys.stdin, capctl.entered
    authority = boundary.publication_authority(git_dir)  # as capctl._git_sandbox hands it to git's sandbox
    os.environ.update(env)
    os.environ[boundary.AUTHORITY_ENV] = str(authority)
    sys.stdin, capctl.entered = io.StringIO(json.dumps(req)), (lambda r: None)
    try:
        return capctl.cmd__commit(None)
    finally:
        os.close(authority)
        os.environ.clear()
        os.environ.update(saved)
        sys.stdin, capctl.entered = stdin, entered
capctl._git_sandbox = in_process
try:
    code = capctl.main()
finally:
    dump()
sys.exit(code)
"""


def capture(tops) -> dict:
    """What the watched folders hold now, in the form POWERCUT records (taken as durable: the base)."""
    dirs, files = {}, {}
    for top in tops:
        for here, subs, names in os.walk(top):
            i = os.lstat(here)
            dirs[str(i.st_ino)] = {}
            for n in [*subs, *names]:
                p = os.path.join(here, n)
                e = os.lstat(p)
                kind = "d" if os.path.isdir(p) and not os.path.islink(p) else "l" if os.path.islink(p) else "f" if os.path.isfile(p) else "o"
                dirs[str(i.st_ino)][n] = [e.st_ino, kind, e.st_mode & 0o7777, os.readlink(p) if kind == "l" else None, e.st_ctime_ns]
                if kind == "f":
                    with open(p, "rb") as f:
                        files[str(e.st_ino)] = [f.read().hex(), e.st_ctime_ns]
    return {"dirs": dirs, "files": files, "tops": {top: str(os.lstat(top).st_ino) for top in tops}}


def power_cut(base: dict, rec: dict) -> int:
    """Each watched folder made what a power cut keeps of it: a folder the entries it had when it was last synced (or at the base, if it never
    was since), a file the bytes it was last synced with (or its bytes at the base, if it is that same file unchanged), else nothing (empty).
    How many names the cut took away or changed."""
    dirs, files, lost = {**base["dirs"], **rec["dirs"]}, rec["files"], [0]

    def data(ino, ctime):
        if str(ino) in files:
            return bytes.fromhex(files[str(ino)][0])
        b = base["files"].get(str(ino))
        if b and b[1] == ctime:  # the same file as at the base, not changed since
            return bytes.fromhex(b[0])
        lost[0] += 1
        return b""

    def make(path, ino, modes):
        os.makedirs(path, exist_ok=True)
        for name, (eino, kind, mode, target, ctime) in sorted(dirs.get(str(ino), {}).items()):
            p = os.path.join(path, name)
            if kind == "d":
                make(p, eino, modes)
                modes.append((p, mode))
            elif kind == "l":
                os.symlink(target, p)
            elif kind == "f":
                with open(p, "wb") as f:
                    f.write(data(eino, ctime))
                modes.append((p, mode))

    def seen(top):
        out = {}
        for here, subs, names in os.walk(top):
            for n in names:
                p = os.path.join(here, n)
                if os.path.islink(p):
                    out[p] = "link " + os.readlink(p)
                elif os.path.isfile(p):
                    with open(p, "rb") as f:
                        out[p] = hashlib.sha256(f.read()).hexdigest()
        return out

    changed = 0
    for top, ino in base["tops"].items():
        before = seen(top)
        subprocess.run(["sh", "-c", f"chmod -R u+w '{top}' 2>/dev/null; rm -rf '{top}'"], check=True)
        modes = []
        make(top, ino, modes)
        for p, mode in sorted(modes, key=lambda x: -x[0].count("/")):
            os.chmod(p, mode)
        after = seen(top)
        changed += sum(1 for p in before if after.get(p) != before[p])
    return changed


class GitLedgerTransaction(Stopping, Case):
    """Review 43b, findings 6 and 7: a build's git objects, its ledger entry and the draft's branch and index as one durable transaction."""

    def draft_git(self, *args, check=True):
        d = self.tmp / "drafts" / "looker"
        r = subprocess.run(["git", *args], capture_output=True, cwd=d,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "GIT_DIR": str(self.root / "history" / "looker"), "GIT_WORK_TREE": str(d),
                                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        if check and r.returncode:
            raise AssertionError(f"git {' '.join(args)}: {r.stderr.decode()[-600:]}")
        return r.stdout

    def setUp(self):
        super().setUp()
        (self.tmp / "powercut.py").write_text(POWERCUT)
        r = self.ctl("scaffold", "--id", "looker", "--spec", json.dumps({"description": "d", "tools": [{"name": "look", "description": "looks"}], "smoke": [{"tool": "look", "arguments": {}, "expect": {"isError": False}}]}))
        self.assertTrue(r["ok"], r)
        self.first = self.ctl("build", "--id", "looker")
        self.assertTrue(self.first["ok"], self.first)
        server = self.tmp / "drafts" / "looker" / "server.py"
        server.write_text(server.read_text() + "# the next version\n")
        self.gd, self.kernel = self.root / "history" / "looker", self.root / "kernel"

    def cut(self, crash_at, **more):
        """The build stopped at its crash_at-th boundary: (stopped, where, its answer, the record of what was synced)."""
        rec = self.tmp / "record.json"
        rec.unlink(missing_ok=True)
        out = subprocess.run([sys.executable, "-B", str(self.tmp / "powercut.py"), str(REPO), "build", "--id", "looker"], capture_output=True, text=True, timeout=600,
                             env=self.env(CRASH_AT=str(crash_at), RECORD=str(rec), WATCH=f"{self.gd}:{self.kernel}", POINTS_DEEP=str(self.gd), POINTS_SHALLOW=str(self.kernel), **more))
        r = json.loads(rec.read_text())
        lines = out.stdout.strip().splitlines()
        try:
            said = json.loads(lines[-1]) if lines else None
        except ValueError:
            said = None
        self.assertTrue(r["crashed"] or said is not None, out.stderr[-1500:])
        return r["crashed"], (r["at"] or [None])[-1], said, r

    def readable(self, commit, what):
        """The commit, every commit before it and every tree and blob they name: each read back whole, its bytes hashing to its name."""
        objs = self.draft_git("rev-list", "--objects", commit).split()
        ids = sorted({x for x in objs if len(x) == 40})
        out = subprocess.run(["git", "cat-file", "--batch"], input=b"".join(i + b"\n" for i in ids), capture_output=True, cwd=self.tmp / "drafts" / "looker",
                             env={"PATH": "/usr/bin:/bin", "GIT_DIR": str(self.gd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        self.assertEqual(out.returncode, 0, f"{what}: {commit[:12]} cannot be read whole: {out.stderr.decode()[-400:]}")
        data, n = out.stdout, 0
        while data:
            head, _, data = data.partition(b"\n")
            oid, kind, size = head.split()
            body, data = data[:int(size)], data[int(size) + 1:]
            self.assertEqual(hashlib.sha1(kind + b" " + size + b"\0" + body).hexdigest().encode(), oid, f"{what}: {oid.decode()[:12]} is not what it names")
            n += 1
        self.assertEqual(n, len(ids), what)

    def contains(self, commit, head):
        return subprocess.run(["git", "merge-base", "--is-ancestor", commit, head], capture_output=True, cwd=self.tmp / "drafts" / "looker",
                              env={"PATH": "/usr/bin:/bin", "GIT_DIR": str(self.gd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}).returncode == 0

    def agree(self, what, said, old_head):
        """After the restart (`said`: the build of the same bytes again): the record, the branch, the index and the answer agree; every commit the
        record or the branch names is readable."""
        self.assertTrue(said.get("ok"), (what, said))
        s = self.ctl("state", "--id", "looker")
        self.assertTrue(s.get("consistent") and not s.get("open"), (what, s))
        c = self.reg("looker")
        head = self.draft_git("rev-parse", "HEAD").decode().strip()
        self.readable(head, f"{what}: the branch")
        for ver, v in c["versions"].items():
            if v.get("git"):
                self.readable(v["git"], f"{what}: {ver} in the record")
        v = c["versions"][said["version"]]
        pub = (v.get("git_publication") or {}).get("state")
        self.assertNotEqual(pub, "pending", f"{what}: a publication is still owed after the restart")
        if "git" in said:
            self.assertEqual(said.get("git"), v.get("git"), f"{what}: the answer names another commit than the record")
        in_branch = bool(v.get("git")) and self.contains(v["git"], head)
        claims = bool(v.get("git")) and not v.get("git_dirty") and pub in (None, "published")
        self.assertEqual(claims, in_branch, f"{what}: the record says {v.get('git')} is {'' if claims else 'not '}the draft's published history "
                         f"(git_dirty {v.get('git_dirty')}, {pub}), the branch is at {head[:12]} (before the build: {old_head[:12]})")
        self.assertEqual(bool(said.get("git_dirty")), bool(v.get("git_dirty")), (what, said, v))
        if claims and head == v["git"]:
            index = sorted(x for x in self.draft_git("ls-files", "--stage", "-z").split(b"\0") if x)
            tree = sorted(b"%s %s 0\t%s" % (r.split()[0], r.split()[2], r.split(b"\t", 1)[1]) for r in self.draft_git("ls-tree", "-r", "-z", head).split(b"\0") if r)
            self.assertEqual(index, tree, f"{what}: published, and the index is not its tree")
        self.assertFalse((self.gd / "index.lock").exists(), f"{what}: a lock is left to the person")

    def test_a_build_stopped_at_every_boundary_then_a_power_cut(self):
        base = self.tmp / "base"
        self.snapshot(base)
        old_head = self.draft_git("rev-parse", "HEAD").decode().strip()
        crash_at, crashed, tried, lost_seen, between = 0, True, 0, 0, False
        while crashed:
            self.restore(base)
            b = capture([str(self.gd), str(self.kernel)])
            crashed, at, said, rec = self.cut(crash_at)
            between = between or at == "pause git_publish"  # after the version's entry, before its publication began (finding 7)
            stopped = self.tmp / "stopped"
            self.snapshot(stopped)
            for cut in (False, True):
                what = f"stopped at boundary {crash_at} ({at or 'not reached: the build ended'}){', then a power cut' if cut else ''}"
                with self.subTest(crash_at=crash_at, cut=cut):
                    self.restore(stopped)
                    if cut:
                        lost_seen += power_cut(b, rec)
                    self.agree(what, self.ctl("build", "--id", "looker"), old_head)
                    tried += 1
            crash_at += 1
        self.assertGreater(tried, 10)
        self.assertTrue(between, "a stop between the version's entry and its publication was tried")
        self.assertGreater(lost_seen, 0, "the power cut took something")

    def test_an_object_that_cannot_be_synced_is_named_by_nothing(self):
        """Review 43b, finding 6: a sync of the commit's objects fails (the disk): the build may still be made, but neither its ledger entry nor
        the branch names the commit, and the answer says so."""
        old_head = self.draft_git("rev-parse", "HEAD").decode().strip()
        crashed, at, said, rec = self.cut(-1, FSYNC_FAIL=f"{self.gd}/objects/")
        self.assertFalse(crashed)
        self.assertTrue(said and said.get("ok"), said)
        v = self.reg("looker")["versions"][said["version"]]
        self.assertIsNone(v.get("git"), f"the record names {v.get('git')}, whose objects could not be made durable")
        self.assertIsNone(said.get("git"), said)
        self.assertTrue(said.get("git_dirty") and v.get("git_dirty"), (said, v))
        self.assertEqual(self.draft_git("rev-parse", "HEAD").decode().strip(), old_head, "the branch names no commit of it")

    def snapshot(self, into: Path) -> None:
        subprocess.run(["sh", "-c", f"chmod -R u+w {into} 2>/dev/null; rm -rf {into}"], check=True)
        shutil.copytree(self.root, into, symlinks=True)

    def restore(self, src: Path) -> None:
        subprocess.run(["sh", "-c", f"chmod -R u+w {self.root} 2>/dev/null; rm -rf {self.root}"], check=True)
        shutil.copytree(src, self.root, symlinks=True)



# Review 44b, findings 3, 7 and 9, through the REAL path: capctl on the host, git's sandbox (bwrap) with the draft's own .git served through its
# FUSE view, cmd__commit in it. The kernel run is a copy of this tree (KIT) whose boundary.py has these points added at its end, each read from
# a file the test puts in the git folder (the one folder both sides see): `capctl-test-stop-<step>` stops git's sandbox there (os._exit, once),
# `capctl-test-fail-next_index` makes the publication's next index fail (a full disk), `capctl-test-hold-<step>` holds the first sandbox that gets
# there (it takes the file: `.taken-<token>`) until `.taken-<token>.go` is there, and every flock the boundary asks for is announced by
# `capctl-test-locking-<token>` first. <step>: next_index (its index computed, the index lock held, the journal not written: review 44b,
# finding 3's moment) or between-moved (the branch moved, the index not yet: finding 7's).
HOOKS = r"""

# --- test points (this copy of the kernel only: test_durability.Review44b) ---
import fcntl as _real_fcntl
_TOKEN = os.urandom(4).hex()


def _test_point(step):
    gd = os.environ.get("GIT_DIR")
    if not gd:
        return
    stop = os.path.join(gd, "capctl-test-stop-" + step)
    try:
        os.rename(stop, stop + ".taken")
        os._exit(9)
    except FileNotFoundError:
        pass
    hold = os.path.join(gd, "capctl-test-hold-" + step)
    mine = hold + ".taken-" + _TOKEN
    try:
        os.rename(hold, mine)
    except FileNotFoundError:
        return
    end = time.monotonic() + 300
    while not os.path.exists(mine + ".go") and time.monotonic() < end:
        time.sleep(0.05)


_real_next_index = next_index


def next_index(*a, **k):
    gd = os.environ.get("GIT_DIR")
    if gd and os.path.exists(os.path.join(gd, "capctl-test-fail-next_index")):
        raise GitFailed("injected: the next index cannot be written (No space left on device)")
    out = _real_next_index(*a, **k)
    _test_point("next_index")
    return out


def _between(step):
    _test_point("between-" + step)


class _AnnouncingFcntl:
    LOCK_EX, LOCK_NB, LOCK_UN, LOCK_SH = _real_fcntl.LOCK_EX, _real_fcntl.LOCK_NB, _real_fcntl.LOCK_UN, _real_fcntl.LOCK_SH

    @staticmethod
    def flock(fd, op):
        gd = os.environ.get("GIT_DIR")
        if gd and op & _real_fcntl.LOCK_EX:
            open(os.path.join(gd, "capctl-test-locking-" + _TOKEN), "w").close()
        return _real_fcntl.flock(fd, op)


fcntl = _AnnouncingFcntl


# Review 45b finding 4, review 46b findings 4 and 5. In the git folder:
#   `capctl-test-fail-fsync`: lines `<rel>` or `<rel> <oid>`: an fsync of <rel> fails (EIO) (with an oid: only while <rel> does not hold it), and
#     so does a sync of the whole file system (_syncfs, where the kernel has it) while any line holds: a disk that cannot write <rel> back;
#   `capctl-test-fsync-log`: every fsync in the git folder is appended (its path, inode, ctime, a file's bytes, a folder's entries: what a power
#     cut keeps of it, by inode), every whole sync of the file system with every folder and file of the git folder as it then is, and each
#     removal of the journal; each line carries the process's token (one sandbox run);
#   `capctl-test-after-sync` (JSON {do, after, count, other}): right after each of the next `count` syncs (an fsync of a path in `after`, or a
#     whole sync) the person's git runs (real git, as maintenance runs meanwhile): do "pack-refs" (git pack-refs --all: packed-refs replaced by a
#     new file, same values) or "away-back" (a detached HEAD moved to `other` and back: HEAD replaced twice, same value); its outcome is logged.
import json as _json


def _test_log(rec):
    gd = os.environ.get("GIT_DIR")
    log = gd and os.path.join(gd, "capctl-test-fsync-log")
    if log and os.path.exists(log):
        with open(log, "a") as f:
            f.write(_json.dumps({"tok": _TOKEN, **rec}) + "\n")


def _test_faults(top):
    try:
        with open(os.path.join(top, "capctl-test-fail-fsync")) as f:
            lines = [x.split() for x in f if x.strip()]
    except FileNotFoundError:
        return []
    out = []
    for x in lines:
        if len(x) > 1:
            try:
                with open(os.path.join(top, x[0])) as g:
                    if x[1] in g.read():
                        continue
            except FileNotFoundError:
                pass
        out.append(x[0])
    return out


def _test_entry(path):
    i = os.lstat(path)
    kind = "d" if stat.S_ISDIR(i.st_mode) else "l" if stat.S_ISLNK(i.st_mode) else "f" if stat.S_ISREG(i.st_mode) else "o"
    return [i.st_ino, kind, i.st_mode & 0o7777, os.readlink(path) if kind == "l" else None, i.st_ctime_ns]


def _test_listing(path):
    return {e.name: _test_entry(e.path) for e in os.scandir(path)}


def _test_after(rel):
    gd = os.environ.get("GIT_DIR")
    spec_at = gd and os.path.join(os.path.realpath(gd), "capctl-test-after-sync")
    try:
        with open(spec_at) as f:
            spec = _json.load(f)
    except (TypeError, FileNotFoundError, ValueError):
        return
    if rel is not None and rel not in spec.get("after", ()):
        return
    spec["count"] -= 1
    if spec["count"] <= 0:
        os.unlink(spec_at)
    else:
        with open(spec_at, "w") as f:
            _json.dump(spec, f)
    env = {k: v for k, v in os.environ.items() if k.startswith("GIT_") or k in ("PATH", "HOME", "LANG")}
    if spec["do"] == "pack-refs":
        runs = [["/usr/bin/git", "pack-refs", "--all"]]
    else:
        now = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], capture_output=True, env=env).stdout.decode().strip()
        runs = [["/usr/bin/git", "update-ref", "--no-deref", "HEAD", spec["other"]], ["/usr/bin/git", "update-ref", "--no-deref", "HEAD", now]]
    for argv in runs:
        r = subprocess.run(argv, capture_output=True, env=env, cwd=os.environ.get("GIT_WORK_TREE") or "/")
        _test_log({"ev": "inject", "do": spec["do"], "argv": argv[1:], "rc": r.returncode, "err": r.stderr.decode()[-300:]})
        if r.returncode:
            break


# Review 47b, finding 2: `capctl-test-pairs` (JSON {ref, other, count, back}): while the publication's journal is there, right before each
# whole sync and each fsync of HEAD, packed-refs or a ref (the next `count` of them), the person's git moves `ref` to `other` (real git
# update-ref --no-deref: a new file); right after that sync, back to the value it had (a new file again, the same value).
def _test_pair(when, rel):
    gd = os.environ.get("GIT_DIR")
    top = gd and os.path.realpath(gd)
    spec_at = top and os.path.join(top, "capctl-test-pairs")
    try:
        with open(spec_at) as f:
            spec = _json.load(f)
    except (TypeError, FileNotFoundError, ValueError):
        return
    if rel is not None and not (rel in ("HEAD", "packed-refs") or rel.startswith("refs" + os.sep)):
        return
    env = {k: v for k, v in os.environ.items() if k.startswith("GIT_") or k in ("PATH", "HOME", "LANG")}
    cwd = os.environ.get("GIT_WORK_TREE") or "/"
    if when == "before":
        if spec["count"] <= 0 or spec.get("back") or not os.path.exists(os.path.join(top, PUBLISH_JOURNAL)):
            return
        spec["count"] -= 1
        was = subprocess.run(["/usr/bin/git", "rev-parse", spec["ref"]], capture_output=True, env=env, cwd=cwd).stdout.decode().strip()
        r = subprocess.run(["/usr/bin/git", "update-ref", "--no-deref", spec["ref"], spec["other"]], capture_output=True, env=env, cwd=cwd)
        _test_log({"ev": "inject", "do": "away", "at": rel, "rc": r.returncode, "err": r.stderr.decode()[-300:]})
        if r.returncode == 0:
            spec["back"] = was
    elif spec.get("back"):
        r = subprocess.run(["/usr/bin/git", "update-ref", "--no-deref", spec["ref"], spec["back"]], capture_output=True, env=env, cwd=cwd)
        _test_log({"ev": "inject", "do": "back", "at": rel, "rc": r.returncode, "err": r.stderr.decode()[-300:]})
        spec["back"] = None
    with open(spec_at, "w") as f:
        _json.dump(spec, f)


# Review 48b, finding 3: `capctl-test-fail-inventory`: the inventory of the branch's storage fails (a ref that cannot be read: EIO) whenever
# it is taken while the kernel holds HEAD.lock: the revalidation under the locks, never the first pass.
if "_inventory" in globals():
    _real_inventory = _inventory

    def _inventory(gd):
        if os.path.exists(os.path.join(gd, "capctl-test-fail-inventory")) and _kernels(os.path.join(gd, "HEAD.lock")):
            _test_log({"ev": "inject", "do": "fail-inventory"})
            _EIO["armed"] = True
            raise GitFailed("injected: a ref cannot be read (Input/output error)")
        return _real_inventory(gd)


# Review 49b, finding 1: `capctl-test-eio` (lines; once per process each): `link <name>`: os.link that made the lock <name> (HEAD.lock,
# refs/heads/main.lock, ...) raises EIO right after it made it; `release once`: after a fault of this kind (the link's, or the failed
# inventory's), the first read (lstat) of any *.lock raises EIO; `release <name> always`: after such a fault every read of <name> does.
_EIO = {"armed": False, "fired": set()}


def _eio_spec():
    gd = os.environ.get("GIT_DIR")
    try:
        with open(os.path.join(gd, "capctl-test-eio")) as f:
            return [x.split() for x in f if x.strip()]
    except (TypeError, OSError):
        return []


_real_os_link, _real_os_lstat = os.link, os.lstat


def _test_link(src, dst, *a, **k):
    out = _real_os_link(src, dst, *a, **k)
    for line in _eio_spec():
        if line[0] == "link" and str(dst).endswith(os.sep + line[1]) and ("link", line[1]) not in _EIO["fired"]:
            _EIO["fired"].add(("link", line[1]))
            _EIO["armed"] = True
            _test_log({"ev": "inject", "do": "eio-after-link", "at": line[1]})
            raise OSError(errno.EIO, "Input/output error (injected, right after the link)", str(dst))
    return out


def _test_lstat(path, *a, **k):
    p = os.fspath(path)
    if _EIO["armed"] and isinstance(p, str) and p.endswith(".lock"):
        for line in _eio_spec():
            if line[0] != "release":
                continue
            if line[1] == "once" and ("release", "once") not in _EIO["fired"]:
                _EIO["fired"].add(("release", "once"))
            elif not (len(line) > 2 and line[2] == "always" and p.endswith(os.sep + line[1])):
                continue
            _test_log({"ev": "inject", "do": "eio-release-lookup", "at": p})
            raise OSError(errno.EIO, "Input/output error (injected, a release's lookup)", p)
    return _real_os_lstat(path, *a, **k)


os.link, os.lstat = _test_link, _test_lstat

_real_os_fsync = os.fsync


def _test_fsync(fd):
    fd = fd if isinstance(fd, int) else fd.fileno()
    gd = os.environ.get("GIT_DIR")
    if gd:
        top = os.path.realpath(gd)
        path = os.readlink(f"/proc/self/fd/{fd}")
        if path == top or path.startswith(top + os.sep):
            rel = os.path.relpath(path, top)
            if rel in _test_faults(top):
                raise OSError(5, "injected: the disk cannot sync " + rel)
            _test_pair("before", rel)
            _real_os_fsync(fd)
            info = os.fstat(fd)
            rec = {"ev": "fsync", "rel": rel, "ino": info.st_ino, "ctime": info.st_ctime_ns}
            if stat.S_ISDIR(info.st_mode):
                rec["list"] = _test_listing(path)
            elif stat.S_ISREG(info.st_mode):
                rec["data"] = os.pread(fd, max(info.st_size, 1) + (1 << 16), 0).hex()
            _test_log(rec)
            _test_pair("after", rel)
            _test_after(rel)
            return
    _real_os_fsync(fd)


os.fsync = _test_fsync
_real_journal = _journal


def _journal(gd, j):
    if j is None and os.path.exists(os.path.join(gd, PUBLISH_JOURNAL)):
        _test_log({"ev": "journal-removed"})
    return _real_journal(gd, j)


if "_syncfs" in globals():
    _real_syncfs = _syncfs

    def _syncfs():
        gd = os.environ.get("GIT_DIR")
        top = gd and os.path.realpath(gd)
        if top and _test_faults(top):
            raise OSError(5, "injected: the disk cannot write back " + ", ".join(_test_faults(top)))
        _test_pair("before", None)
        _real_syncfs()
        if top:
            dirs, files = {}, {}
            for here, subs, names in os.walk(top):
                dirs[str(os.lstat(here).st_ino)] = _test_listing(here)
                for n in names:
                    p = os.path.join(here, n)
                    e = _test_entry(p)
                    if e[1] == "f":
                        with open(p, "rb") as f:
                            files[str(e[0])] = [f.read().hex(), e[4]]
            _test_log({"ev": "syncfs", "dirs": dirs, "files": files})
            _test_pair("after", None)
            _test_after(None)
"""


class RealPublication(Stopping, Case):
    """The publication of a build's commit to a repository of the draft's own (its .git outside the kernel's root, served to git's sandbox
    through a FUSE view of its own at every run), by a copy of this kernel with the test points of HOOKS."""

    def setUp(self):
        super().setUp()
        self.kit = self.tmp / "kit"
        for part in ("capkit", "capabilities", "plugin"):
            shutil.copytree(REPO / part, self.kit / part, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        with open(self.kit / "capkit" / "boundary.py", "a") as f:
            f.write(HOOKS)
        (self.tmp / "stopped.py").write_text(STOPPED)
        self.d = self.package()
        for c in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "the person's first"]):
            self.git(*c)
        self.gd = self.d / ".git"
        first = self.kctl("build", "--id", "looker")
        self.assertTrue(first.get("ok") and first.get("git_publication") == "published", first)
        self.first = first

    def git(self, *args, check=True):
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.d, capture_output=True, timeout=120,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        if check and r.returncode:
            raise AssertionError(f"git {' '.join(args)}: {r.stderr.decode()[-600:]}")
        return r

    def kctl(self, *args, **more):
        out = subprocess.run([sys.executable, "-s", "-B", str(self.kit / "capkit" / "capctl.py"), *args], capture_output=True, text=True, timeout=900, env=self.env(**more))
        try:
            return json.loads(out.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            raise AssertionError(f"capctl {args}: no answer (rc {out.returncode}): {out.stderr[-1500:]}")

    def started(self, *args, at="none", gate=None):
        """capctl of the kit started, its host side held at `at` with `gate` (STOPPED)."""
        more = {"CAPCTL_TEST_AT": at, **({"CAPCTL_TEST_GATE": str(gate), "CAPCTL_TEST_WAIT": "600"} if gate else {})}
        p = subprocess.Popen([sys.executable, "-B", str(self.tmp / "stopped.py"), str(self.kit), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=self.env(**more))
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(30), p.stdout.close(), p.stderr.close()))
        return p

    def answer(self, p, timeout=600):
        out, err = p.communicate(timeout=timeout)
        lines = out.strip().splitlines()
        try:
            return json.loads(lines[-1])
        except (IndexError, ValueError):
            return {"died": p.returncode, "err": err.strip()[-1500:]}

    def wait_for(self, what, cond, secs=240):
        end = time.monotonic() + secs
        while not cond():
            self.assertLess(time.monotonic(), end, f"never: {what}")
            time.sleep(0.05)

    def markers(self, kind):
        return {x.name for x in self.gd.iterdir() if x.name.startswith(kind)}

    def index_is_tree(self, commit):
        index = sorted(x for x in self.git("ls-files", "--stage", "-z").stdout.split(b"\0") if x)
        tree = sorted(b"%s %s 0\t%s" % (r.split()[0], r.split()[2], r.split(b"\t", 1)[1]) for r in self.git("ls-tree", "-r", "-z", commit).stdout.split(b"\0") if r)
        return index == tree


class Review44b(RealPublication):
    """Review 44b, findings 3, 7 and 9."""

    def test_finding_3_two_publishers_in_two_views_share_one_lock_and_no_live_index_lock_is_taken(self):
        """Publisher A (a build) is held inside git's sandbox with its marked index.lock and its next index computed, before its journal. Build B
        starts in a view of its own and, finding the lock, settles: it must wait for A (one authority across views), never take A's lock. The
        person stages an edit meanwhile (refused while A holds the index lock, as git refuses it, or after); A's publication must not erase it."""
        server = self.d / "server.py"
        server.write_text(server.read_text() + "# the next version\n")
        (self.gd / "capctl-test-hold-next_index").touch()
        a = self.started("build", "--id", "looker")
        self.wait_for("A held in its publication", lambda: self.markers("capctl-test-hold-next_index.taken-") or a.poll() is not None)
        if a.poll() is not None:
            self.fail(f"A ended before it was held: {self.answer(a)}")
        held = next(iter(self.markers("capctl-test-hold-next_index.taken-")))
        lock = self.gd / "index.lock"
        self.assertTrue(lock.read_bytes().startswith(b"capctl-publish "), "A holds the index lock of the kernel's")
        before = self.markers("capctl-test-locking-")
        gate = self.tmp / "gate-b"
        gate.mkdir()
        b = self.started("build", "--id", "looker", at="git_recover", gate=gate)  # B's host side held after its settlement, before it publishes
        self.wait_for("B asked for the publication lock", lambda: self.markers("capctl-test-locking-") - before or b.poll() is not None)
        time.sleep(3)  # B's settlement, given time to do what it would
        lock_kept = lock.exists() and lock.read_bytes().startswith(b"capctl-publish ")
        (self.d / "notes.txt").write_text("the person's staged edit\n")
        staged_while_held = self.git("add", "notes.txt", check=False).returncode == 0
        (self.gd / (held + ".go")).touch()  # A goes on
        said_a = self.answer(a)
        end = time.monotonic() + 120
        while not staged_while_held:  # refused while A held the index lock (git's own refusal): the person stages it now (B may hold it a moment)
            if self.git("add", "notes.txt", check=False).returncode == 0:
                break
            self.assertLess(time.monotonic(), end, "the person's git add never got the index after A")
            time.sleep(0.2)
        after_a = self.git("show", ":notes.txt", check=False).stdout
        (gate / "go").touch()
        said_b = self.answer(b)
        self.assertTrue(lock_kept, "B took over A's live index lock (two views, two local locks): the person's git could then write the index under A")
        self.assertTrue(said_a.get("ok"), said_a)
        self.assertEqual(after_a, b"the person's staged edit\n", f"A's publication erased the person's staged edit (staged while A held its lock: {staged_while_held})")
        self.assertTrue(said_b.get("ok"), said_b)
        self.assertEqual(self.git("show", ":notes.txt", check=False).stdout, b"the person's staged edit\n", "the person's staged edit after B")
        v = self.reg("looker")["versions"][said_a["version"]]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", v)
        self.assertEqual(self.git("merge-base", "--is-ancestor", v["git"], "HEAD", check=False).returncode, 0, "A's commit is in the branch's history")
        self.assertFalse(lock.exists(), "no lock is left to the person")
        self.assertFalse((self.gd / boundary.PUBLISH_JOURNAL).exists())

    def test_finding_7_a_recovery_that_fails_leaves_the_publication_pending_until_it_finishes(self):
        """A build's publication is stopped inside git's sandbox after the branch moved, before the index. The rebuild's recovery cannot write the
        next index (injected): the publication must stay pending (record and answer), its journal kept. Once it can, the rebuild finishes it."""
        server = self.d / "server.py"
        server.write_text(server.read_text() + "# the next version\n")
        (self.gd / "capctl-test-stop-between-moved").touch()
        said = self.kctl("build", "--id", "looker")  # its publication's sandbox stops: the build answers that it could not finish it
        self.assertTrue((self.gd / "capctl-test-stop-between-moved.taken").exists(), f"the publication never got to the branch's move: {said}")
        ver = next(v for v, x in self.reg("looker")["versions"].items() if v != self.first["version"])
        v = self.reg("looker")["versions"][ver]
        head = self.git("rev-parse", "HEAD").stdout.decode().strip()
        self.assertEqual(head, v["git"], "stopped after the branch moved")
        self.assertFalse(self.index_is_tree(head), "stopped before the index")
        self.assertEqual(v["git_publication"]["state"], "pending")
        self.assertTrue((self.gd / boundary.PUBLISH_JOURNAL).exists())
        (self.gd / "capctl-test-fail-next_index").touch()
        for attempt in (1, 2):
            again = self.kctl("build", "--id", "looker")
            v = self.reg("looker")["versions"][ver]
            what = f"recovery failing (rebuild {attempt}): {again}"
            self.assertEqual((v.get("git_publication") or {}).get("state"), "pending", f"{what}: the record says the publication is done")
            self.assertEqual(again.get("git_publication"), "pending", what)
            self.assertTrue((self.gd / boundary.PUBLISH_JOURNAL).exists(), f"{what}: the unfinished publication's journal is gone")
            self.assertFalse(self.index_is_tree(head), what)
        (self.gd / "capctl-test-fail-next_index").unlink()
        done = self.kctl("build", "--id", "looker")
        v = self.reg("looker")["versions"][ver]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", (done, v))
        self.assertEqual(done.get("git_publication"), "published", done)
        self.assertFalse(done.get("git_dirty") or v.get("git_dirty"), (done, v))
        self.assertTrue(self.index_is_tree(head), "published, and the index is its tree")
        self.assertFalse((self.gd / boundary.PUBLISH_JOURNAL).exists())
        self.assertFalse((self.gd / "index.lock").exists())

    def test_finding_9_a_rebuild_answers_from_the_record_its_settlement_left(self):
        """Stopped after the build's entry, before its publication; the person moves the branch elsewhere; the same bytes built again: the
        settlement records the publication as unpublished (git_dirty), and the rebuild's answer says what the record now says."""
        server = self.d / "server.py"
        server.write_text(server.read_text() + "# the next version\n")
        p = self.started("build", "--id", "looker", at="git_publish")  # no gate: stopped there (os._exit)
        self.answer(p)
        ver = next(v for v, x in self.reg("looker")["versions"].items() if v != self.first["version"])
        self.assertEqual(self.reg("looker")["versions"][ver]["git_publication"]["state"], "pending")
        self.git("commit", "-q", "--allow-empty", "-m", "the person's own, meanwhile")  # the branch moved elsewhere
        again = self.kctl("build", "--id", "looker")
        v = self.reg("looker")["versions"][ver]
        self.assertTrue(again.get("ok") and again.get("already_built"), again)
        self.assertEqual(v["git_publication"]["state"], "unpublished", v)
        self.assertEqual((again.get("git_publication"), bool(again.get("git_dirty"))), ("unpublished", True),
                         f"the answer contradicts the record it left: {again} against {v}")


class CutPublication(RealPublication):
    """A real publication's syncs logged (HOOKS), then power cuts by inode (power_cut): at the end, and after every logged event."""

    def branch(self):
        return self.git("symbolic-ref", "HEAD").stdout.decode().strip()

    def log(self):
        p = self.gd / "capctl-test-fsync-log"
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []

    def changed_build(self, mark="# the next version\n"):
        server = self.d / "server.py"
        server.write_text(server.read_text() + mark)

    def pending_version(self):
        return next(v for v in self.reg("looker")["versions"] if v != self.first["version"])

    def durable_base(self):
        """Everything on stable storage now (the host's sync), the git folder taken as the base of the cuts, and the log started afresh."""
        (self.gd / "capctl-test-fsync-log").write_text("")
        os.sync()
        return capture([str(self.gd)])

    @staticmethod
    def kept(events):
        """What the logged syncs made durable: a folder's entries by its inode (the last sync of it), and every synced content of a file by its
        inode, with the ctime it then had (an inode number is reused once a file is gone: the content a folder names is the last one synced no
        later than the incarnation it names; git and the kernel never rewrite a named file of the git folder in place)."""
        dirs, files = {}, {}
        for e in events:
            if e["ev"] == "fsync" and "list" in e:
                dirs[str(e["ino"])] = e["list"]
            elif e["ev"] == "fsync" and "data" in e:
                files.setdefault(str(e["ino"]), []).append((e["ctime"], e["data"]))
            elif e["ev"] == "syncfs":
                dirs.update(e["dirs"])
                for ino, (data, ctime) in e["files"].items():
                    files.setdefault(ino, []).append((ctime, data))
        return {"dirs": dirs, "files": files}

    def cut(self, base, events):
        """A power cut by inode: the git folder made what the logged syncs (kept) and the base keep of it; whatever was never synced is lost
        (a file never synced: empty; a folder entry never synced: gone, or as it was at the base)."""
        rec = self.kept(events)
        dirs = {**base["dirs"], **rec["dirs"]}

        def data(ino, ctime):
            synced = [d for c, d in rec["files"].get(str(ino), []) if c <= ctime]
            if synced:
                return bytes.fromhex(synced[-1])
            b = base["files"].get(str(ino))
            return bytes.fromhex(b[0]) if b and b[1] == ctime else b""

        def make(path, ino, modes):
            os.makedirs(path, exist_ok=True)
            for name, (eino, kind, mode, target, ctime) in sorted(dirs.get(str(ino), {}).items()):
                p = os.path.join(path, name)
                if kind == "d":
                    make(p, eino, modes)
                    modes.append((p, mode))
                elif kind == "l":
                    os.symlink(target, p)
                elif kind == "f":
                    with open(p, "wb") as f:
                        f.write(data(eino, ctime))
                    modes.append((p, mode))

        for top, ino in base["tops"].items():
            subprocess.run(["sh", "-c", f"chmod -R u+w '{top}' 2>/dev/null; rm -rf '{top}'"], check=True)
            modes = []
            make(top, ino, modes)
            for p, mode in sorted(modes, key=lambda x: -x[0].count("/")):
                os.chmod(p, mode)

    def head_or_none(self):
        return self.git("rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).stdout.decode().strip()

    def every_cut(self, base, events, commit, old):
        """A power cut after each logged event (and before the first): the branch always names `old` (nothing published yet) or `commit`, never
        a lost or broken ref; and once the publication's journal was removed (a decision taken), wherever it is gone the branch names `commit`.
        The git folder is left as the last cut made it."""
        removed = next((i for i, e in enumerate(events) if e["ev"] == "journal-removed"), None)
        for i in range(len(events) + 1):
            with self.subTest(cut_after=i, at=(events[i - 1].get("ev"), events[i - 1].get("rel"), events[i - 1].get("tok")) if i else None):
                self.cut(base, events[:i])
                now = self.head_or_none()
                self.assertIn(now, (old, commit), f"a cut after event {i}: the branch names {now[:12] or 'nothing'} (a ref lost or broken)")
                if removed is not None and i > removed and not (self.gd / boundary.PUBLISH_JOURNAL).exists():
                    self.assertEqual(now, commit, f"a cut after event {i}: the journal is removed and the branch does not name {commit[:12]}")

    def after_cut(self, base, events, ver, commit):
        """The cut after everything the run did; then the record, the branch and the index agree, and the next build keeps them so."""
        self.cut(base, events)
        for x in ("capctl-test-fail-fsync", "capctl-test-after-sync"):  # the test's own controls, not the repository's state
            (self.gd / x).unlink(missing_ok=True)
        v = self.reg("looker")["versions"][ver]
        if (v.get("git_publication") or {}).get("state") == "published":
            self.assertEqual(self.head_or_none(), commit, "the ledger says published; after the power cut the branch does not name the commit")
        again = self.kctl("build", "--id", "looker")
        v = self.reg("looker")["versions"][ver]
        self.assertTrue(again.get("ok"), again)
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", (again, v))
        self.assertEqual(self.head_or_none(), commit)
        self.assertTrue(self.index_is_tree(commit))
        fsck = self.git("fsck", "--connectivity-only", check=False)
        self.assertEqual(fsck.returncode, 0, fsck.stderr.decode()[-800:] + fsck.stdout.decode()[-800:])

    def fail_ref_sync(self, rel, old):
        """The disk cannot write `rel` back once it no longer holds `old` (the branch moved): its fsync fails, and so does a whole sync."""
        (self.gd / "capctl-test-fail-fsync").write_text(f"{rel} {old}\n")

    def held_after_move(self, rel):
        """A build whose publication moves the branch (update-ref succeeds) and then cannot make it durable: pending, journal kept."""
        old = self.head_or_none()
        self.fail_ref_sync(rel, old)
        self.changed_build()
        said = self.kctl("build", "--id", "looker")
        ver = self.pending_version()
        v = self.reg("looker")["versions"][ver]
        self.assertEqual(self.head_or_none(), v["git"], f"update-ref succeeded (the branch names the commit): {said}")
        self.assertEqual(v["git_publication"]["state"], "pending", (said, v))
        self.assertTrue((self.gd / boundary.PUBLISH_JOURNAL).exists(), "the publication's journal is kept")
        return ver, v["git"], old


class Review45b(CutPublication):
    """Review 45b, findings 4 and 5, through the real path (host capctl, git's sandbox, the FUSE view of the draft's own .git, real git)."""

    def test_finding_4_recovery_hardens_a_visible_ref_before_it_settles_and_a_power_cut_keeps_it(self):
        """The publication moves the branch (update-ref succeeds), then the disk cannot write the ref back (EIO). Recovery with that fault still
        there must keep the publication pending, its journal kept: a branch that names the commit is not yet one a power cut keeps. Once the
        disk writes back, recovery makes the branch durable before it removes the journal: a power cut after any step of it, by inode, never
        leaves the journal gone and the branch elsewhere; after a cut at the end the record, the branch and the index agree."""
        base = self.durable_base()  # every write after this is durable only as far as a logged sync made it
        ver, head, old = self.held_after_move(self.branch())
        for attempt in (1, 2):
            again = self.kctl("build", "--id", "looker")  # recovery, the fault still there
            v = self.reg("looker")["versions"][ver]
            what = f"recovery {attempt} with the ref's write-back failing: {again}"
            self.assertEqual((v.get("git_publication") or {}).get("state"), "pending", f"{what}: published without a durable ref")
            self.assertEqual(again.get("git_publication"), "pending", what)
            self.assertTrue((self.gd / boundary.PUBLISH_JOURNAL).exists(), f"{what}: the journal is gone")
        self.assertFalse(any(e["ev"] == "journal-removed" for e in self.log()), "the journal was removed while the ref could not be synced")
        (self.gd / "capctl-test-fail-fsync").unlink()
        done = self.kctl("build", "--id", "looker")
        v = self.reg("looker")["versions"][ver]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", (done, v))
        self.assertEqual(done.get("git_publication"), "published", done)
        self.assertFalse((self.gd / boundary.PUBLISH_JOURNAL).exists())
        events = self.log()
        self.assertTrue(any(e["ev"] == "journal-removed" for e in events))
        self.every_cut(base, events, head, old)
        self.after_cut(base, events, ver, head)

    def test_finding_5_a_held_ref_lock_with_the_branch_unchanged_stays_pending_and_is_published_once_released(self):
        """Another git holds the branch's ref lock (refs/heads/<b>.lock) while the build publishes: update-ref fails with HEAD still the head the
        commit was made on. That is no movement: the publication stays pending, its journal kept. Released, the next build publishes it."""
        ref = self.branch()
        lock = self.gd / (ref + ".lock")
        old = self.git("rev-parse", "HEAD").stdout.decode().strip()
        lock.write_text(old + "\n")  # as git holds it while it updates the ref
        self.changed_build()
        said = self.kctl("build", "--id", "looker")
        ver = self.pending_version()
        v = self.reg("looker")["versions"][ver]
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.decode().strip(), old, "the branch did not move (its lock was held)")
        self.assertEqual((v.get("git_publication") or {}).get("state"), "pending", f"a held ref lock was recorded as movement: {said} {v}")
        self.assertEqual(said.get("git_publication"), "pending", said)
        self.assertTrue((self.gd / boundary.PUBLISH_JOURNAL).exists(), "the obligation's journal is kept")
        again = self.kctl("build", "--id", "looker")  # still held: still pending
        v = self.reg("looker")["versions"][ver]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "pending", (again, v))
        lock.unlink()  # the other git is done
        done = self.kctl("build", "--id", "looker")
        v = self.reg("looker")["versions"][ver]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", (done, v))
        self.assertEqual(done.get("git_publication"), "published", done)
        self.assertFalse(done.get("git_dirty") or v.get("git_dirty"), (done, v))
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.decode().strip(), v["git"])
        self.assertTrue(self.index_is_tree(v["git"]))
        self.assertFalse((self.gd / boundary.PUBLISH_JOURNAL).exists())
        self.assertFalse((self.gd / "index.lock").exists())


class Review46b(CutPublication):
    """Review 46b, findings 4 and 5, through the real path (host capctl, git's sandbox, the FUSE view of the draft's own .git, real git as the
    person's concurrent maintenance), every sync logged by inode and power cuts applied by inode (power_cut)."""

    def injected(self, events, do):
        return [e for e in events if e["ev"] == "inject" and e["do"] == do]

    def recovery_with(self, spec):
        (self.gd / "capctl-test-after-sync").write_text(json.dumps(spec))
        done = self.kctl("build", "--id", "looker")
        self.assertTrue(done.get("ok"), done)
        return done

    def test_finding_4_packed_refs_replaced_with_the_same_value_while_recovery_hardens(self):
        """The publication moved the branch and could not make it durable (pending). The person's git packs the refs (the branch now lives in
        packed-refs only). During the recovery's hardening the person's maintenance replaces packed-refs again with a new file holding the same
        value. Whatever the recovery decides, a power cut by inode after any step of it never leaves the journal gone and the branch elsewhere,
        and after a cut at the end the record, the branch and the index agree and the history is connected."""
        base = self.durable_base()
        ver, head, old = self.held_after_move(self.branch())
        (self.gd / "capctl-test-fail-fsync").unlink()
        self.git("pack-refs", "--all")
        self.assertFalse((self.gd / self.branch()).exists(), "the branch is packed")
        self.recovery_with({"do": "pack-refs", "after": ["packed-refs"], "count": 2})
        events = self.log()
        self.assertTrue(any(e["rc"] == 0 for e in self.injected(events, "pack-refs")), f"packed-refs was replaced during the recovery: {self.injected(events, 'pack-refs')}")
        self.every_cut(base, events, head, old)
        self.after_cut(base, events, ver, head)

    def test_finding_4_detached_head_moved_away_and_back_while_recovery_hardens(self):
        """The same with a detached HEAD: during the recovery's hardening the person's git moves HEAD away and back (HEAD replaced twice, the
        same value in the end)."""
        self.git("checkout", "-q", "--detach")
        base = self.durable_base()
        ver, head, old = self.held_after_move("HEAD")
        (self.gd / "capctl-test-fail-fsync").unlink()
        self.recovery_with({"do": "away-back", "other": old, "after": ["HEAD"], "count": 2})
        events = self.log()
        self.assertTrue(any(e["rc"] == 0 for e in self.injected(events, "away-back")), f"HEAD was moved during the recovery: {self.injected(events, 'away-back')}")
        self.every_cut(base, events, head, old)
        self.after_cut(base, events, ver, head)

    def test_finding_5_a_durable_kernel_commit_never_names_a_parent_a_power_cut_loses(self):
        """The person commits (git's defaults: its loose objects and its ref left unsynced). The kernel builds and publishes its child. A power cut
        by inode when the ledger first names the child (its staging done) and at the end: the child's whole history is there (git fsck
        --connectivity-only of the child, then of the whole repository), not only the child's tree."""
        base = self.durable_base()
        (self.d / "person.txt").write_text("the person's own work, not yet on disk\n")
        self.git("add", "person.txt")
        self.git("commit", "-qm", "the person's commit")
        parent = self.head_or_none()
        self.changed_build()
        said = self.kctl("build", "--id", "looker")
        ver = self.pending_version()
        v = self.reg("looker")["versions"][ver]
        self.assertEqual((v.get("git_publication") or {}).get("state"), "published", (said, v))
        commit = v["git"]
        self.assertEqual(self.git("rev-parse", commit + "^").stdout.decode().strip(), parent, "the kernel's commit is the person's commit's child")
        events = self.log()
        self.assertTrue(events, "the build's syncs were logged")
        staging = events[0]["tok"]
        named = max(i for i, e in enumerate(events) if e["tok"] == staging) + 1  # the staging sandbox ended: the ledger entry names the commit next
        self.cut(base, events[:named])
        fsck = self.git("fsck", "--connectivity-only", commit, check=False)
        self.assertEqual(fsck.returncode, 0, "a power cut when the ledger names the kernel's commit loses its history: "
                         + fsck.stderr.decode()[-800:] + fsck.stdout.decode()[-800:])
        self.cut(base, events)
        fsck = self.git("fsck", "--connectivity-only", check=False)
        self.assertEqual(fsck.returncode, 0, "after a power cut at the end the published history is broken: " + fsck.stderr.decode()[-800:] + fsck.stdout.decode()[-800:])
        self.assertEqual(self.head_or_none(), commit)
        self.assertEqual(self.git("rev-parse", commit + "^").stdout.decode().strip(), parent)
        self.after_cut(base, events, ver, commit)


class Review47b(CutPublication):
    """Review 47b, findings 2 and 3, through the real path (host capctl, git's sandbox, the FUSE view of the draft's own .git, real git)."""

    def test_finding_2_a_symbolic_chain_terminal_replaced_with_the_same_value_while_recovery_hardens(self):
        """HEAD -> refs/heads/alias -> refs/heads/sub/main. The publication moved the branch (git follows the chain to sub/main) and could not
        make it durable (pending). During the recovery, around every sync of it while the journal is there, the person's git moves the terminal
        ref sub/main away and back (each a new file; the same value in the end). A power cut by inode after any step never leaves the journal
        gone and the branch elsewhere; after a cut at the end the record, the branch and the index agree."""
        self.git("update-ref", "refs/heads/sub/main", "HEAD")
        self.git("symbolic-ref", "refs/heads/alias", "refs/heads/sub/main")
        self.git("symbolic-ref", "HEAD", "refs/heads/alias")
        self.assertEqual(self.git("rev-parse", "--symbolic-full-name", "HEAD").stdout.decode().strip(), "refs/heads/sub/main")
        base = self.durable_base()
        ver, head, old = self.held_after_move("refs/heads/sub/main")
        self.assertEqual(self.git("rev-parse", "refs/heads/sub/main").stdout.decode().strip(), head, "the terminal ref was moved")
        (self.gd / "capctl-test-fail-fsync").unlink()
        (self.gd / "capctl-test-pairs").write_text(json.dumps({"ref": "refs/heads/sub/main", "other": old, "count": 8, "back": None}))
        done = self.kctl("build", "--id", "looker")
        self.assertTrue(done.get("ok"), done)
        events = self.log()
        self.assertTrue(any(e["ev"] == "inject" and e["do"] == "away" and e["rc"] == 0 for e in events), f"the terminal ref was moved during the recovery: {[e for e in events if e['ev'] == 'inject']}")
        self.every_cut(base, events, head, old)
        (self.gd / "capctl-test-pairs").unlink(missing_ok=True)
        self.after_cut(base, events, ver, head)
        self.assertEqual((self.gd / "HEAD").read_text().strip(), "ref: refs/heads/alias", "the chain is kept")

    # finding 3: a store whose parent history lies on another file system, behind a file bind mount: the object (or the pack) copied to
    # /dev/shm (tmpfs: another file system than the git folder's) and that copy mounted over the file in the git folder, in a user and mount
    # namespace of the test's own (bwrap: the one way to one an unprivileged unit is given here) in which capctl runs; all else is the host's
    def bound(self, rel, *args):
        target = self.gd / rel
        held = Path(tempfile.mkdtemp(prefix="capctl-other-fs-", dir="/dev/shm")) / "held"
        self.addCleanup(shutil.rmtree, held.parent, True)
        shutil.copy2(target, held)
        return self.in_namespace([(held, target)], *args)

    def in_namespace(self, binds, *args):
        """capctl (the kit's) run in a user and mount namespace of the test's own where each (source, target) of `binds` is mounted (bwrap)."""
        for src, target in binds:
            self.assertNotEqual(os.stat(src).st_dev, os.stat(self.gd).st_dev, "the source is on another file system")
        out = subprocess.run([boundary.BWRAP, "--dev-bind", "/", "/", *(x for src, target in binds for x in ("--bind", str(src), str(target))),
                              "--die-with-parent", "--", sys.executable, "-s", "-B", str(self.kit / "capkit" / "capctl.py"), *args],
                             capture_output=True, text=True, timeout=900, env=self.env())
        try:
            return json.loads(out.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            raise AssertionError(f"capctl in the namespace: no answer (rc {out.returncode}): {out.stderr[-1500:]}")

    def persons_parent(self):
        (self.d / "person.txt").write_text("the person's own work\n")
        self.git("add", "person.txt")
        self.git("commit", "-qm", "the person's commit")
        return self.head_or_none()

    def refused_store(self, said, parent, what, why="mounted inside"):
        self.assertTrue(said.get("ok"), said)
        c = self.reg("looker")
        named = {v: x["git"] for v, x in c["versions"].items() if x.get("git")}
        for v, commit in named.items():
            parents = self.git("rev-parse", commit + "^@", check=False).stdout.decode().split()
            self.assertNotIn(parent, parents, f"{what}: version {v} names {commit[:12]}, a child of {parent[:12]}, whose store was not synced")
        self.assertIsNone(said.get("git"), f"{what}: {said}")
        self.assertTrue(said.get("git_dirty"), said)
        self.assertEqual(self.head_or_none(), parent, "the branch names no commit of the kernel's")
        self.assertTrue(any(why in n for n in said.get("notes", [])), said.get("notes"))

    def test_finding_3_a_parent_object_bind_mounted_from_another_file_system_is_refused(self):
        parent = self.persons_parent()
        self.changed_build()
        said = self.bound(os.path.join("objects", parent[:2], parent[2:]), "build", "--id", "looker")
        self.refused_store(said, parent, "the parent commit's object on another file system")

    def test_finding_3_a_pack_of_the_parent_history_bind_mounted_from_another_file_system_is_refused(self):
        parent = self.persons_parent()
        self.git("repack", "-a", "-d", "-q")
        packs = sorted(p.name for p in (self.gd / "objects" / "pack").glob("*.pack"))
        self.assertEqual(len(packs), 1, packs)
        self.assertFalse((self.gd / "objects" / parent[:2] / parent[2:]).exists(), "the parent is packed")
        self.changed_build()
        said = self.bound(os.path.join("objects", "pack", packs[0]), "build", "--id", "looker")
        self.refused_store(said, parent, "the pack of the parent history on another file system")


class Review48b(Review47b):
    """Review 48b, findings 1 and 3, through the real path (host capctl, git's sandbox, the FUSE view of the draft's own .git, real git)."""

    # Review47b's own tests are its (inherited here for its helpers only)
    test_finding_2_a_symbolic_chain_terminal_replaced_with_the_same_value_while_recovery_hardens = None
    test_finding_3_a_parent_object_bind_mounted_from_another_file_system_is_refused = None
    test_finding_3_a_pack_of_the_parent_history_bind_mounted_from_another_file_system_is_refused = None

    def test_finding_1_a_parent_behind_a_symlinked_fanout_folder_on_another_file_system_is_refused(self):
        """The person keeps objects in a cache folder of the project (object-cache/, excluded from git) on another file system: the git folder's
        fan-out folder of the person's new, unsynced parent commit is a symbolic link into it (objects/ab -> <project>/object-cache/ab, as review
        48b has it). capctl runs in a namespace of the test's own where object-cache/ is a tmpfs folder (/dev/shm's) bind-mounted over the
        project's (the host's own copy holds the same objects: the host's git reads them, for the test's checks). The kernel builds a changed
        version: the store must be refused before any version names a child of that parent. Then a power cut by inode of the git folder (what
        the logged syncs kept) and of the other file system (the kernel never synced it: the parent there is lost): every commit the record names
        is whole and connected."""
        base = self.durable_base()
        with open(self.gd / "info" / "exclude", "a") as f:
            f.write("/object-cache/\n")
        parent = self.persons_parent()
        fan = parent[:2]
        cache = self.d / "object-cache"
        cache.mkdir()
        shutil.move(self.gd / "objects" / fan, cache / fan)
        os.symlink(cache / fan, self.gd / "objects" / fan)
        other = Path(tempfile.mkdtemp(prefix="capctl-object-cache-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, other, True)
        shutil.copytree(cache / fan, other / fan)
        self.assertEqual(self.git("cat-file", "-t", parent).stdout.strip(), b"commit", "git reads the parent through the link")
        self.changed_build()
        said = self.in_namespace([(other, cache)], "build", "--id", "looker")
        self.refused_store(said, parent, "the parent behind a symlinked fan-out folder on another file system", why="symbolic link")
        events = self.log()
        shutil.rmtree(cache / fan)  # the other file system, never synced by the kernel: lost with the power
        self.cut(base, events)
        for ver, v in self.reg("looker")["versions"].items():
            if v.get("git"):
                fsck = self.git("fsck", "--connectivity-only", v["git"], check=False)
                self.assertEqual(fsck.returncode, 0, f"after the power cut {ver}'s commit is not whole: {fsck.stderr.decode()[-600:]}")

    def test_finding_3_a_failed_revalidation_under_the_locks_releases_every_lock_it_took(self):
        """The inventory taken again under the kernel's ref locks fails (a ref that cannot be read). The decision fails (the publication stays
        pending), every lock the kernel took is removed at once, the person's own lock of another ref is still there, and the person's ordinary
        git (a commit: HEAD.lock, the branch's lock, index.lock) proceeds immediately, before any later kernel run."""
        (self.gd / "capctl-test-fsync-log").write_text("")
        personal = self.gd / "refs" / "heads" / "feature.lock"
        personal.write_text(self.head_or_none() + "\n")
        (self.gd / "capctl-test-fail-inventory").touch()
        self.changed_build()
        said = self.kctl("build", "--id", "looker")
        ver = self.pending_version()
        self.assertTrue(any(e["ev"] == "inject" and e["do"] == "fail-inventory" for e in self.log()), "the revalidation under the locks failed")
        self.assertEqual((self.reg("looker")["versions"][ver].get("git_publication") or {}).get("state"), "pending", said)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [], "a lock the kernel took is left behind")
        self.assertTrue(personal.exists(), "the person's own lock was removed")
        (self.gd / "capctl-test-fail-inventory").unlink()
        r = self.git("commit", "-q", "--allow-empty", "-m", "the person's, right after", check=False)
        self.assertEqual(r.returncode, 0, f"the person's git is kept out: {r.stderr.decode()[-400:]}")
        self.assertTrue(personal.exists())
        personal.unlink()
        again = self.kctl("build", "--id", "looker")
        self.assertTrue(again.get("ok"), again)
        self.assertNotEqual((self.reg("looker")["versions"][ver].get("git_publication") or {}).get("state"), "pending", again)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [])


class Review49b(CutPublication):
    """Review 49b, finding 1: the ref locks' ownership is tracked from before each link, and the release tries every lock of the kernel's, each
    on its own, a transient failure again; what it still cannot remove stays marked for the next settlement. Through the real path (host
    capctl, git's sandbox, the FUSE view of the draft's own .git, real git); filesystem errors injected in the kit's own os.link/os.lstat."""

    def run_faulted(self, spec, inventory=False):
        (self.gd / "capctl-test-fsync-log").write_text("")
        personal = self.gd / "refs" / "heads" / "feature.lock"
        personal.write_text(self.head_or_none() + "\n")
        (self.gd / "capctl-test-eio").write_text(spec)
        if inventory:
            (self.gd / "capctl-test-fail-inventory").touch()
        self.changed_build()
        said = self.kctl("build", "--id", "looker")
        ver = self.pending_version()
        self.assertEqual((self.reg("looker")["versions"][ver].get("git_publication") or {}).get("state"), "pending", said)
        (self.gd / "capctl-test-eio").unlink()
        (self.gd / "capctl-test-fail-inventory").unlink(missing_ok=True)
        return said, ver, personal, [e for e in self.log() if e["ev"] == "inject"]

    def person_proceeds_then_settles(self, ver, personal):
        r = self.git("commit", "-q", "--allow-empty", "-m", "the person's, right after", check=False)
        self.assertEqual(r.returncode, 0, f"the person's git is kept out: {r.stderr.decode()[-400:]}")
        self.assertTrue(personal.exists(), "the person's own lock was removed")
        personal.unlink()
        again = self.kctl("build", "--id", "looker")
        self.assertTrue(again.get("ok"), again)
        self.assertNotEqual((self.reg("looker")["versions"][ver].get("git_publication") or {}).get("state"), "pending", again)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [])

    def test_finding_1_eio_right_after_a_lock_is_linked_then_in_the_first_release_lookup(self):
        """HEAD.lock made, then EIO at once (before anything records it); the release's first lookup EIO too. Once the transient fault clears
        (within the release), no lock of the kernel's is left, the person's own lock is there, the publication stays pending, and the person's
        git proceeds at once: no kernel settlement in between."""
        said, ver, personal, inj = self.run_faulted("link HEAD.lock\nrelease once\n")
        self.assertEqual(inj[0]["do"], "eio-after-link", inj)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [], "a lock the kernel made is left behind")
        self.assertEqual([e["do"] for e in inj], ["eio-after-link", "eio-release-lookup"], inj)
        self.person_proceeds_then_settles(ver, personal)

    def test_finding_1_eio_in_the_first_release_lookup_after_a_failed_revalidation(self):
        """Every lock made (HEAD.lock, the branch's, packed-refs.lock), the revalidation under them fails, and the release's first lookup EIO:
        the release goes on with the others and takes the failed one again; none is left, the person's own lock is there."""
        said, ver, personal, inj = self.run_faulted("release once\n", inventory=True)
        self.assertEqual([e["do"] for e in inj], ["fail-inventory", "eio-release-lookup"], inj)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [], "a lock the kernel made is left behind")
        self.person_proceeds_then_settles(ver, personal)

    def test_finding_1_a_lock_that_stays_unreadable_is_kept_for_the_next_settlement_and_the_others_go(self):
        """The branch's lock (refs/heads/<branch>.lock: released before HEAD.lock) keeps failing its lookup for the whole run: every other
        lock of the kernel's is removed all the same; that one stays, marked as the kernel's; the next settlement (the next build) removes it and
        settles the publication; then the person's git proceeds."""
        branch = (self.gd / "HEAD").read_text().split("ref:", 1)[1].strip()
        said, ver, personal, inj = self.run_faulted(f"release {branch}.lock always\n", inventory=True)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [str(self.gd / f"{branch}.lock")], "only the unreadable one stays, marked")
        self.assertGreaterEqual(sum(e["do"] == "eio-release-lookup" for e in inj), 2, "taken again")
        self.assertTrue(personal.exists())
        personal.unlink()
        again = self.kctl("build", "--id", "looker")
        self.assertTrue(again.get("ok"), again)
        self.assertNotEqual((self.reg("looker")["versions"][ver].get("git_publication") or {}).get("state"), "pending", again)
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [])
        r = self.git("commit", "-q", "--allow-empty", "-m", "the person's, after the settlement", check=False)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-400:])


if __name__ == "__main__":
    unittest.main()
