"""Asking the registry what should run changes nothing, and capctl refuses to judge when it cannot tell whose home "~" is.

2026-11-21: a test process inside `unshare --user` (uid 65534, home /nonexistent in the password database) loaded the
production plugin, which asked the live registry `desired`. GIMP's work root then looked like a folder outside the work
area, and `desired` wrote state "needs_approval": gimp did not start after the next restart of the service.

capctl is run the way the plugin runs it (a process per command, OPENCODE_CAP_ROOT naming a scratch registry). The
commands need the account's real home, so inside a user namespace run this file with the uid kept:
  unshare --user --map-user=$(id -u) --map-group=$(id -g) --pid --fork --mount-proc python3 test/test_registry_reads.py
The last two start namespaces themselves, one without a mapping and one with; each is skipped where that is not allowed."""
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("OPENCODE_CAP_ROOT", tempfile.mkdtemp(prefix="capctl-reads-import-"))

from capkit import capctl  # noqa: E402

CAPCTL = ROOT / "capkit" / "capctl.py"
VERSION = "0.0.1-aaaaaaaaaaaa"


def run(root: Path, *args: str, prefix: tuple[str, ...] = ()):
    done = subprocess.run([*prefix, sys.executable, "-B", str(CAPCTL), *args], env={**os.environ, "OPENCODE_CAP_ROOT": str(root)},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    return done.returncode, json.loads(done.stdout.strip().split("\n")[-1])


class Scratch(unittest.TestCase):
    """A registry with one active capability whose permissions (units, a root outside the work area) need an approval."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="capctl-reads-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "registry"
        self.root.mkdir()
        package = self.tmp / "package"
        package.mkdir()
        (package / "server.py").write_text("print('probe')\n")
        self.work = self.tmp / "work"
        manifest = {"id": "probe", "version": "0.0.1", "description": "test capability", "tools": [{"name": "noop"}],
                    "permissions": {"roots": [str(self.work)], "units": True}, "runtime": {"command": ["python3", "server.py"]}}
        self.escalations = ["units", "roots:" + os.path.realpath(self.work)]
        self.registry = {"schema": "opencode.capability-registry/v2", "caps": {"probe": {
            "id": "probe", "active": VERSION, "pinned": None, "state": "active", "failures": [], "fixes": [], "lessons": [], "approvals": [],
            "versions": {VERSION: {"dir": str(package), "manifest": manifest, "status": "active", "built": time.time(),
                                   "files": {"server.py": hashlib.sha256(b"print('probe')\n").hexdigest()}}}}}}

    def write(self):
        """The kernel's own state, recorded as a change of the test's own (op "fixture": its ledger entry, then its checkpoint kernel/state.json);
        2026-12-15: a state.json no ledger entry made is refused by every command."""
        done = subprocess.run([sys.executable, "-B", "-c", "import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom capkit import capctl\n"
                               "capctl.authorized = lambda *a, **k: None\nwith capctl.locked():\n    capctl.save(json.loads(sys.stdin.read()), {'op': 'fixture'})\n", str(ROOT)],
                              input=json.dumps({"caps": self.registry["caps"]}), capture_output=True, text=True, timeout=120,
                              env={**os.environ, "OPENCODE_CAP_ROOT": str(self.root)})
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])
        return self.file().read_bytes()

    def file(self):
        return self.root / "kernel" / "state.json"

    def ledger(self):
        return self.root / "kernel" / "events.jsonl"

    def state(self):
        return json.loads(self.file().read_text())["caps"]["probe"]


@unittest.skipUnless(capctl.HOME_PROBLEM is None, f"capctl cannot tell the account's home here ({capctl.HOME_PROBLEM}): keep the uid with --map-user")
class Reads(Scratch):
    def test_a_registry_of_an_older_kernel_is_taken_over_once_then_questions_change_nothing(self):
        """2026-12-15: taken over at the first command into the kernel's own state; the older kernel's registry is read, never written."""
        old = {"schema": "opencode.capability-registry/v1", "capabilities": self.registry["caps"]}
        (self.root / "registry.json").write_text(json.dumps(old, indent=1))
        legacy = (self.root / "registry.json").read_bytes()
        self.assertEqual(run(self.root, "desired")[1]["withheld"]["probe"]["version"], VERSION)
        now = json.loads(self.file().read_text())
        self.assertEqual((now["schema"], now["caps"]["probe"]["active"], now["seq"]), (capctl.STATE_SCHEMA, VERSION, 1))
        self.assertEqual(now["taken_over"]["from"], "opencode.capability-registry/v1")
        self.assertEqual([e["op"] for e in map(json.loads, self.ledger().read_text().splitlines())], ["taken_over"])
        self.assertEqual((self.root / "registry.json").read_bytes(), legacy)
        self.assertFalse((self.root / "events.jsonl").exists(), "nothing written beside the older kernel's registry")
        before = [p.read_bytes() for p in (self.file(), self.ledger())]
        run(self.root, "desired"), run(self.root, "inspect")
        self.assertEqual([p.read_bytes() for p in (self.file(), self.ledger())], before)
        self.assertEqual((self.root / "registry.json").read_bytes(), legacy)

    def test_desired_withholds_without_writing(self):
        before = self.write()
        code, out = run(self.root, "desired")
        self.assertEqual((code, out["ok"], out["servers"]), (0, True, {}))
        self.assertEqual(out["withheld"]["probe"]["version"], VERSION)
        self.assertEqual(sorted(out["withheld"]["probe"]["needs_approval_for"]), sorted(self.escalations))
        # the registry is byte for byte what it was, and no event was written: the question changed nothing
        self.assertEqual(self.file().read_bytes(), before)
        self.assertEqual(len(self.ledger().read_text().splitlines()), 1, "the fixture's entry, and nothing after it")
        self.assertEqual(self.state()["state"], "active")

    def test_inspect_says_it_is_not_served_and_why(self):
        before = self.write()
        code, out = run(self.root, "inspect", "--id", "probe")
        self.assertEqual(code, 0)
        shown = out["capabilities"][0]
        self.assertEqual(shown["state"], "active")
        self.assertEqual(sorted(shown["withheld"]["needs_approval_for"]), sorted(self.escalations))
        self.assertEqual(self.file().read_bytes(), before)

    def test_an_approval_that_covers_it_is_enough_to_serve_it_again(self):
        self.write()
        approval = {"kind": "approval", "version": VERSION, "escalations": self.escalations, "reason": "test"}
        self.assertEqual(run(self.root, "record", "--id", "probe", "--record", json.dumps(approval))[0], 0)
        code, out = run(self.root, "desired")
        self.assertEqual((code, out["withheld"]), (0, {}))
        self.assertEqual(out["servers"]["probe"]["version"], VERSION)
        self.assertEqual(out["servers"]["probe"]["expected_tools"], ["probe_noop"])
        self.assertNotIn("withheld", run(self.root, "inspect", "--id", "probe")[1]["capabilities"][0])
        # one that covers less is not enough
        self.registry["caps"]["probe"]["approvals"] = [{"version": VERSION, "escalations": ["units"]}]
        self.write()
        self.assertIn("probe", run(self.root, "desired")[1]["withheld"])

    def test_what_the_running_version_promises_the_person_holds_for_the_one_that_replaces_it(self):
        # 2026-12-23: the breaker went from GIMP 0.1.18, which works before the person's eyes, to 0.1.17, which works without a window.
        versions = self.registry["caps"]["probe"]["versions"]
        made = versions.pop(VERSION)
        for at, (name, status) in enumerate((("0.1.17-aaaaaaaaaaaa", "retired"), ("0.2.0-bbbbbbbbbbbb", "retired"), ("0.2.1-cccccccccccc", "active"))):
            versions[name] = {**made, "capkit_sha256": capctl.tree_sha(capctl.CAPKIT), "status": status, "activated": 100 - at, "manifest": {**made["manifest"], "version": name.split("-")[0]}}
        self.registry["caps"]["probe"]["active"] = "0.2.1-cccccccccccc"
        self.write()
        # The one that ran last goes first where nothing is promised.
        code, out = run(self.root, "control", "--id", "probe", "--op", "rollback_target")
        self.assertEqual((code, out.get("target")), (0, "0.1.17-aaaaaaaaaaaa"), out)
        versions["0.2.1-cccccccccccc"]["manifest"] = {**versions["0.2.1-cccccccccccc"]["manifest"], "keeps": {"from": "0.1.18", "promise": "they see it work"}}
        self.write()
        code, out = run(self.root, "control", "--id", "probe", "--op", "rollback_target")
        self.assertEqual((code, out.get("target")), (0, "0.2.0-bbbbbbbbbbbb"), out)
        del versions["0.2.0-bbbbbbbbbbbb"]
        self.write()
        code, out = run(self.root, "control", "--id", "probe", "--op", "rollback_target")
        self.assertNotEqual(code, 0)
        self.assertIn("it does not keep the promise that they see it work", json.dumps(out))
        # Somebody who names a version means it.
        self.assertEqual(run(self.root, "control", "--id", "probe", "--op", "rollback_target", "--version", "0.1.17-aaaaaaaaaaaa")[0], 0)

    def test_enable_clears_the_note_an_older_kernel_left(self):
        probe = self.registry["caps"]["probe"]
        probe["state"] = "needs_approval"
        probe["needs_approval"] = {"version": VERSION, "needs_approval_for": self.escalations}
        self.write()
        # a state written by a kernel up to 0.1.7 is left as it is by the question, and shown with its note
        code, out = run(self.root, "desired")
        self.assertEqual((out["servers"], out["withheld"]), ({}, {}))
        self.assertEqual(run(self.root, "inspect", "--id", "probe")[1]["capabilities"][0]["withheld"]["needs_approval_for"], self.escalations)
        self.assertEqual(self.state()["state"], "needs_approval")
        # (2026-12-15, review 42b, finding 5: enable switches a version on, so it is an activation: its preconditions, then it is run and seen to
        # come up. This record's version was never tested on its bytes (the fixture has none), so it is refused and nothing changes; the verified
        # end of an activation clears the note (capctl end_pending). Until then enable cleared it and served the version unchecked.)
        code, out = run(self.root, "control", "--id", "probe", "--op", "enable")
        self.assertEqual(out.get("error", {}).get("code"), "TEST_STALE", out)
        self.assertEqual((self.state()["state"], self.state()["needs_approval"]["version"]), ("needs_approval", VERSION))
        c = json.loads(json.dumps(self.state()))
        c["pending"] = {"version": VERSION, "previous": VERSION, "previous_state": "needs_approval"}
        capctl.end_pending(c, "verified")
        self.assertEqual(c["state"], "active")
        self.assertNotIn("needs_approval", c)


class AccountHome(unittest.TestCase):
    def entry(self, home):
        return lambda uid: pwd.struct_passwd(("someone", "x", uid, uid, "", home, "/bin/sh"))

    def test_a_home_that_exists_and_is_the_accounts_own_is_believed(self):
        mine = tempfile.mkdtemp(prefix="capctl-home-")
        self.addCleanup(shutil.rmtree, mine, ignore_errors=True)
        self.assertEqual(capctl.account_home(os.getuid(), self.entry(mine)), (mine, None))

    def test_the_overflow_accounts_home_is_not(self):
        home, problem = capctl.account_home(65534, self.entry("/nonexistent"))
        self.assertEqual(home, "/nonexistent")
        self.assertIn("/nonexistent, which does not exist", problem)

    def test_someone_elses_folder_a_file_or_no_entry_is_not(self):
        other = os.getuid() + 1
        mine = tempfile.mkdtemp(prefix="capctl-home-")
        self.addCleanup(shutil.rmtree, mine, ignore_errors=True)
        self.assertIn(f"belongs to uid {os.getuid()}", capctl.account_home(other, self.entry(mine))[1])
        file = Path(mine) / "file"
        file.write_text("")
        self.assertIn("is not a folder", capctl.account_home(os.getuid(), self.entry(str(file)))[1])

        def missing(uid):
            raise KeyError(uid)
        self.assertEqual(capctl.account_home(4242, missing), ("", "uid 4242 has no entry in the password database"))


def namespace_allowed(*mapping):
    """Asked with what the test does: where AppArmor restricts them (a systemd unit), a namespace can be begun and no mapping be written into it."""
    try:
        return subprocess.run(["unshare", "--user", *mapping, "true"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


KEPT = (f"--map-user={os.getuid()}", f"--map-group={os.getgid()}")


class UnknownHome(Scratch):
    @unittest.skipUnless(namespace_allowed(), "cannot start a user namespace here (already inside one)")
    def test_inside_a_namespace_without_a_uid_mapping_every_command_is_refused_and_nothing_changes(self):
        before = self.production()
        for command in (["desired"], ["inspect"], ["control", "--id", "probe", "--op", "disable"]):
            code, out = run(self.root, *command, prefix=("unshare", "--user"))
            self.assertEqual((code, out["ok"], out["error"]["code"]), (1, False, "ACCOUNT_HOME_UNKNOWN"), command)
            self.assertIn("nothing was read or changed", out["error"]["message"])
        self.assertEqual(self.file().read_bytes(), before)
        self.assertEqual(len(self.ledger().read_text().splitlines()), 1, "the fixture's entry, and nothing after it")

    @unittest.skipUnless(namespace_allowed(*KEPT), "this process may not keep its uid in a namespace (AppArmor, or already inside one)")
    def test_with_the_uid_kept_the_question_is_answered_and_what_runs_stays_served(self):
        self.production()
        code, out = run(self.root, "desired", prefix=("unshare", "--user", *KEPT))
        self.assertEqual((code, list(out["servers"]), out["withheld"]), (0, ["probe"], {}))

    def production(self):
        probe = self.registry["caps"]["probe"]
        # what production looked like: approved for what it needs under the real home
        self.work = Path(capctl.DEFAULT_ROOTS[0])
        probe["versions"][VERSION]["manifest"]["permissions"]["roots"] = [str(self.work)]
        probe["versions"][VERSION]["first_party"] = True
        probe["approvals"] = [{"version": VERSION, "escalations": ["units"]}]
        before = self.write()
        os.chmod(self.tmp, 0o755)  # the namespace's account must be able to read the scratch registry
        return before


if __name__ == "__main__":
    unittest.main()
