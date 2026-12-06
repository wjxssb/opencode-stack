"""Asking the registry what should run changes nothing, and capctl refuses to judge when it cannot tell whose home "~" is.

2026-11-21: a test process inside `unshare --user` (uid 65534, home /nonexistent in the password database) loaded the
production plugin, which asked the live registry `desired`. GIMP's work root then looked like a folder outside the work
area, and `desired` wrote state "needs_approval": gimp did not start after the next restart of the service.

capctl is run the way the plugin runs it (a process per command, OPENCODE_CAP_ROOT naming a scratch registry). The
commands need the account's real home, so inside a user namespace run this file with the uid kept:
  unshare --user --map-user=$(id -u) --map-group=$(id -g) --pid --fork --mount-proc python3 test/test_registry_reads.py
The last test starts a namespace WITHOUT a mapping itself; it is skipped where that is not allowed (inside another one)."""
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
        self.registry = {"schema": "opencode.capability-registry/v1", "capabilities": {"probe": {
            "id": "probe", "active": VERSION, "pinned": None, "state": "active", "failures": [], "fixes": [], "lessons": [], "approvals": [],
            "versions": {VERSION: {"dir": str(package), "manifest": manifest, "status": "active", "built": time.time()}}}}}

    def write(self):
        (self.root / "registry.json").write_text(json.dumps(self.registry, indent=1))
        return (self.root / "registry.json").read_bytes()

    def state(self):
        return json.loads((self.root / "registry.json").read_text())["capabilities"]["probe"]


@unittest.skipUnless(capctl.HOME_PROBLEM is None, f"capctl cannot tell the account's home here ({capctl.HOME_PROBLEM}): keep the uid with --map-user")
class Reads(Scratch):
    def test_desired_withholds_without_writing(self):
        before = self.write()
        code, out = run(self.root, "desired")
        self.assertEqual((code, out["ok"], out["servers"]), (0, True, {}))
        self.assertEqual(out["withheld"]["probe"]["version"], VERSION)
        self.assertEqual(sorted(out["withheld"]["probe"]["needs_approval_for"]), sorted(self.escalations))
        # the registry is byte for byte what it was, and no event was written: the question changed nothing
        self.assertEqual((self.root / "registry.json").read_bytes(), before)
        self.assertFalse((self.root / "events.jsonl").exists())
        self.assertEqual(self.state()["state"], "active")

    def test_inspect_says_it_is_not_served_and_why(self):
        before = self.write()
        code, out = run(self.root, "inspect", "--id", "probe")
        self.assertEqual(code, 0)
        shown = out["capabilities"][0]
        self.assertEqual(shown["state"], "active")
        self.assertEqual(sorted(shown["withheld"]["needs_approval_for"]), sorted(self.escalations))
        self.assertEqual((self.root / "registry.json").read_bytes(), before)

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
        self.registry["capabilities"]["probe"]["approvals"] = [{"version": VERSION, "escalations": ["units"]}]
        self.write()
        self.assertIn("probe", run(self.root, "desired")[1]["withheld"])

    def test_enable_clears_the_note_an_older_kernel_left(self):
        probe = self.registry["capabilities"]["probe"]
        probe["state"] = "needs_approval"
        probe["needs_approval"] = {"version": VERSION, "needs_approval_for": self.escalations}
        self.write()
        # a state written by a kernel up to 0.1.7 is left as it is by the question, and shown with its note
        code, out = run(self.root, "desired")
        self.assertEqual((out["servers"], out["withheld"]), ({}, {}))
        self.assertEqual(run(self.root, "inspect", "--id", "probe")[1]["capabilities"][0]["withheld"]["needs_approval_for"], self.escalations)
        self.assertEqual(self.state()["state"], "needs_approval")
        code, out = run(self.root, "control", "--id", "probe", "--op", "enable")
        self.assertEqual((code, out["state"]), (0, "active"))
        self.assertNotIn("needs_approval", self.state())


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


def unmapped_namespace_allowed():
    try:
        return subprocess.run(["unshare", "--user", "true"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@unittest.skipUnless(unmapped_namespace_allowed(), "cannot start a user namespace here (already inside one)")
class UnknownHome(Scratch):
    def test_inside_a_namespace_without_a_uid_mapping_every_command_is_refused_and_nothing_changes(self):
        probe = self.registry["capabilities"]["probe"]
        # what production looked like: approved for what it needs under the real home
        self.work = Path(capctl.DEFAULT_ROOTS[0])
        probe["versions"][VERSION]["manifest"]["permissions"]["roots"] = [str(self.work)]
        probe["approvals"] = [{"version": VERSION, "escalations": ["units"]}]
        before = self.write()
        os.chmod(self.tmp, 0o755)  # the namespace's account must be able to read the scratch registry
        for command in (["desired"], ["inspect"], ["control", "--id", "probe", "--op", "disable"]):
            code, out = run(self.root, *command, prefix=("unshare", "--user"))
            self.assertEqual((code, out["ok"], out["error"]["code"]), (1, False, "ACCOUNT_HOME_UNKNOWN"), command)
            self.assertIn("nothing was read or changed", out["error"]["message"])
        self.assertEqual((self.root / "registry.json").read_bytes(), before)
        self.assertFalse((self.root / "events.jsonl").exists())
        # with the uid kept, the same question is answered, and gimp-like capabilities stay served
        mapped = ("unshare", "--user", f"--map-user={os.getuid()}", f"--map-group={os.getgid()}")
        code, out = run(self.root, "desired", prefix=mapped)
        self.assertEqual((code, list(out["servers"]), out["withheld"]), (0, ["probe"], {}))


if __name__ == "__main__":
    unittest.main()
