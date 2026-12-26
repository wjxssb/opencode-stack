"""The one activation and admission authority (review 42b, findings 5, 7 and 8; finding 6 is plugin_authority.test.mjs).

5. Every activation is the protocol: pending (its preconditions), the version seen healthy by its owner, then committed (verified). `capctl commit`
   without a token runs it itself; a token names a plugin instance that holds its lock; `control enable|unquarantine` is an activation; and no
   change of the record makes a version served otherwise (save: NOT_VERIFIED).
7. Before exclusion is established, nothing the older kernel does not serve is switched on or served, a capability it never had included. Once it
   is, the older kernel's registry is fenced: the REAL 0.1.8, started through a configuration nobody governs at any boundary of a change, serves
   nothing from this root; release puts its registry back as it was.
8. Establishment needs a configuration entry Core actually loads as a host of this kernel, for this root, with a capctl of it; every change checks
   that again, so an entry removed or replaced afterwards refuses the change.

Real capctl of both kernels on scratch roots (the test's own OPENCODE_CAP_ROOT, OPENCODE_CAP_DRAFTS, XDG_CACHE_HOME)."""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_trust import LOOK, OLD, REPO, Case  # noqa: E402
from test_own_state import HostsAt  # noqa: E402

NODE = "/home/frank/.local/share/node-v22.16.0-linux-x64/bin/node"
# a server that does not come up once its state folder holds "break" (it came up when it was tested)
BREAKS = 'import os, sys\nif os.path.exists(os.path.join(os.environ.get("OPENCODE_CAP_STATE", "/nonexistent"), "break")):\n    sys.exit(3)\n' + LOOK


def code(r):
    return (r.get("error") or {}).get("code")


class ActivationProtocol(Case):
    """Finding 5: with A served, B is switched on only through the protocol, by every entry point; otherwise A stays served and usable."""

    def built(self, body=LOOK, tested=True):
        self.package(code=body)
        b = self.ctl("build", "--id", "looker")
        self.assertTrue(b["ok"], b)
        if tested:
            self.assertTrue(self.ctl("test", "--id", "looker", "--version", b["version"])["ok"])
        return b["version"]

    def served(self):
        return {k: v["version"] for k, v in self.ctl("desired")["servers"].items()}

    def a_served(self, body=LOOK):
        a = self.built(body)
        r = self.ctl("commit", "--id", "looker", "--version", a)
        self.assertTrue(r["ok"], r)
        return a

    def still(self, a, what):
        s = self.ctl("state", "--id", "looker")
        self.assertEqual((s["active"], s["state"], s.get("pending")), (a, "active", None), what)
        self.assertEqual(self.served(), {"looker": a}, what)
        self.assertEqual(self.call("looker", a, "look", path="/")[:4], "dir ", f"{what}: and it is usable")

    def test_commit_without_a_token_of_an_untested_version_changes_nothing(self):
        a = self.a_served()
        b = self.built(LOOK + "# b, built and never tested\n", tested=False)
        r = self.ctl("commit", "--id", "looker", "--version", b)
        self.assertEqual(code(r), "NOT_TESTED", r)
        self.still(a, "untested")

    def test_commit_without_a_token_of_a_version_that_does_not_come_up_leaves_the_one_served(self):
        a = self.a_served()
        b = self.built(BREAKS + "# b\n")
        (self.root / "state" / "looker" / "break").touch()
        r = self.ctl("commit", "--id", "looker", "--version", b)
        self.assertEqual(code(r), "NOT_HEALTHY", r)
        self.still(a, "unhealthy")
        ops = [e["op"] for e in map(json.loads, (self.root / "kernel" / "events.jsonl").read_text().splitlines())][-2:]
        self.assertEqual(ops, ["activation_pending", "activation_reverted"])
        self.assertEqual(self.ctl("inspect", "--id", "looker")["capabilities"][0]["versions"][b]["status"], "failed_activation")
        (self.root / "state" / "looker" / "break").unlink()
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", b)["ok"], "tested again")
        r = self.ctl("commit", "--id", "looker", "--version", b)
        self.assertEqual((r["ok"], r.get("health", {}).get("tools")), (True, ["look"]), "once it comes up, it is switched on, seen to come up")

    def test_enable_and_unquarantine_switch_on_only_what_comes_up(self):
        a = self.a_served(BREAKS)
        (self.root / "state" / "looker" / "break").touch()
        for off, on in (("disable", "enable"), ("quarantine", "unquarantine")):
            with self.subTest(on=on):
                self.assertTrue(self.ctl("control", "--id", "looker", "--op", off)["ok"])
                r = self.ctl("control", "--id", "looker", "--op", on)
                self.assertEqual(code(r), "NOT_HEALTHY", r)
                self.assertEqual(self.ctl("state", "--id", "looker")["state"], "disabled" if off == "disable" else "quarantined")
                self.assertEqual(self.served(), {}, f"{on}: nothing is served that did not come up")
                (self.root / "state" / "looker" / "break").unlink()
                self.assertTrue(self.ctl("control", "--id", "looker", "--op", on)["ok"])
                self.still(a, on)
                (self.root / "state" / "looker" / "break").touch()

    def test_a_token_names_an_owner_that_holds_its_instance_lock(self):
        a = self.a_served()
        b = self.built(LOOK + "# b\n")
        entries = len((self.root / "kernel" / "events.jsonl").read_text().splitlines())
        r = self.ctl("commit", "--id", "looker", "--version", b, "--token", "a1b2c3d4", "--owner", str(os.getpid()))
        self.assertEqual(code(r), "NO_OWNER", r)
        r = self.ctl("verified", "--id", "looker", "--version", b, "--token", "a1b2c3d4")
        self.assertEqual(code(r), "CHANGED_MEANWHILE", r)
        self.assertEqual(len((self.root / "kernel" / "events.jsonl").read_text().splitlines()), entries, "nothing recorded")
        self.still(a, "a token of nobody's")

    def test_no_change_of_the_record_serves_a_version_but_the_verified_end_of_its_transition(self):
        a = self.a_served()
        b = self.built(LOOK + "# b\n")
        forged = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom capkit import capctl\n"
                  "try:\n    with capctl.locked():\n        reg = capctl.load()\n        c = reg['caps']['looker']\n"
                  "        c['active'], c['state'] = sys.argv[2], 'active'\n        capctl.mark_active(c)\n"
                  "        capctl.save(reg, {'op': 'activate', 'id': 'looker', 'version': sys.argv[2], 'active': sys.argv[2]})\n    print('made')\n"
                  "except capctl.Refused as e:\n    print(e.code)\n")
        out = subprocess.run([sys.executable, "-B", "-c", forged, str(REPO), b], capture_output=True, text=True, timeout=120,
                             env={**os.environ, "OPENCODE_CAP_ROOT": str(self.root), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts"), "XDG_CACHE_HOME": str(self.tmp / "cache")})
        self.assertEqual(out.stdout.strip(), "NOT_VERIFIED", out.stderr[-800:])
        self.still(a, "a change that skips the protocol")


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class Exclusion(HostsAt):
    """Findings 7 and 8, with the real 0.1.8 (its capctl, and its plugin as Core starts it through a configuration file)."""

    def ready(self):
        """0.1.8's capabilities taken over, and a version of this kernel's own of looker, tested."""
        first, second, ruler = self.legacy()
        self.assertTrue(self.ctl("desired")["ok"])
        self.package(code=LOOK + "# this kernel's own\n")
        mine = self.ctl("build", "--id", "looker")["version"]
        self.assertTrue(self.ctl("test", "--id", "looker", "--version", mine)["ok"])
        return first, second, ruler, mine

    def alternate(self):
        """A configuration nobody governs (an OPENCODE_CONFIG of its own, elsewhere) that starts the real 0.1.8 for this root."""
        f = self.tmp / "elsewhere" / "alternate.jsonc"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"plugin": [{"package": str(OLD.parent.parent / "plugin"), "options": {"root": str(self.root), "python": sys.executable}}]}))
        return f

    def old_host(self, config):
        """What the real 0.1.8 plugin, started as Core starts it from `config`, serves: {server: version}."""
        out = subprocess.run([NODE, str(REPO / "test" / "old_host.mjs"), str(config)], capture_output=True, text=True, timeout=180,
                             env={**self.env(), "HOME": str(self.tmp / "elsewhere"), "OPENCODE_CONFIG": str(config)})
        self.assertEqual(out.returncode, 0, out.stderr[-1500:])
        return json.loads(out.stdout.strip().splitlines()[-1])[str(OLD.parent.parent / "plugin")]

    def registry_file(self, p):
        st = os.lstat(p)
        return (st.st_ino, st.st_mtime_ns, p.read_bytes())

    def test_before_exclusion_a_capability_the_older_kernel_never_had_is_neither_switched_on_nor_served(self):
        self.ready()
        d = self.written(self.ctl, cid="fresh", code=LOOK + "# only this kernel's\n")
        self.assertTrue(self.ctl("register", "--source", str(d))["ok"])
        fresh = self.ctl("build", "--id", "fresh")["version"]
        self.assertTrue(self.ctl("test", "--id", "fresh", "--version", fresh)["ok"])
        r = self.ctl("commit", "--id", "fresh", "--version", fresh)
        self.assertEqual(code(r), "ADMISSION_NOT_ESTABLISHED", r)
        self.assertNotIn("fresh", self.ctl("desired")["servers"])
        self.admit()
        self.assertTrue(self.ctl("commit", "--id", "fresh", "--version", fresh)["ok"])
        self.assertEqual(self.ctl("desired")["servers"]["fresh"]["version"], fresh)
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        d = self.ctl("desired")
        self.assertNotIn("fresh", d["servers"], "released: the older kernel serves nothing of it, and neither does this one")
        self.assertEqual(d["withheld"]["fresh"]["code"], "ADMISSION_NOT_ESTABLISHED")

    def test_once_established_the_real_0_1_8_serves_nothing_from_this_root_however_and_whenever_it_starts(self):
        first, second, ruler, mine = self.ready()
        alt, reg = self.alternate(), self.root / "registry.json"
        self.assertEqual(self.old_host(alt), {"looker": second, "ruler": ruler}, "before: it serves its registry")
        was = self.registry_file(reg)
        self.admit()
        self.assertEqual(self.old_host(alt), {}, "the real 0.1.8, started through a configuration nobody governs, serves nothing")
        self.assertTrue(reg.is_dir(), "the fence stands where 0.1.8 reads its registry")
        kept = self.root / "registry.json.fenced"
        self.assertEqual(self.registry_file(kept), was, "its registry, put aside unchanged")
        self.assertFalse(self.old("desired").get("ok"), "its capctl reads no registry")
        self.assertFalse(self.old("control", "--id", "ruler", "--op", "disable").get("ok"), "nor changes one")
        self.assertFalse(self.old("commit", "--id", "looker", "--version", first).get("ok"))
        n = 0
        for at in ("append", "admitted", "checkpoint"):
            for target in (mine, second):
                with self.subTest(at=at, target=target):
                    n += 1
                    p, gate = self.paused(at, "commit", "--id", "looker", "--version", target, name=f"gate-{n}")
                    self.assertEqual(self.old_host(alt), {}, f"0.1.8 started at {at}: it serves nothing beside the change")
                    rc, r = self.finish(p, gate)
                    self.assertTrue(r.get("ok"), (at, r))
                    self.assertEqual(self.ctl("desired")["servers"]["looker"]["version"], target)
                    self.assertEqual(self.old_host(alt), {})
        self.assertEqual(self.registry_file(kept), was, "0.1.8's registry was never written")
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(self.registry_file(reg), was, "released: the same file in its place, as it was")
        self.assertFalse(kept.exists())
        self.assertEqual(self.old_host(alt), {"looker": second, "ruler": ruler}, "and 0.1.8 serves what it served before")

    def test_a_fence_stopped_half_laid_is_finished_by_the_next_command_and_never_leaves_0_1_8_a_registry_to_write(self):
        first, second, ruler, mine = self.ready()
        reg, kept = self.root / "registry.json", self.root / "registry.json.fenced"
        was = self.registry_file(reg)
        g = self.oc_config("governed", REPO / "plugin")
        rc, _ = self.stopped("fence_exchanged", "admission", "--establish", "--config", str(g))
        self.assertEqual(rc, 9 if rc > 0 else -9, "killed between the exchange and putting the registry aside")
        self.assertTrue(reg.is_dir(), "the fence stands from the exchange on")
        self.assertFalse(self.old("desired").get("ok"))
        self.assertTrue(self.ctl("recover")["ok"])
        self.assertEqual(self.registry_file(kept), was, "put aside by the next command")
        self.assertEqual(code(self.ctl("commit", "--id", "looker", "--version", mine)), "ADMISSION_NOT_ESTABLISHED", "nothing established yet")
        self.assertTrue(self.ctl("admission", "--establish", "--config", str(g))["ok"])
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(self.registry_file(reg), was)

    def entry(self, name, plugin, **options):
        f = self.tmp / name / "opencode" / "opencode.jsonc"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"plugin": [{"package": str(plugin), "options": {"root": str(self.root), **options}}]}))
        return f

    def test_establishment_needs_an_entry_core_loads_as_this_kernel_and_every_change_checks_it_again(self):
        first, second, ruler, mine = self.ready()
        broken = {"a plugin file that is not there": self.entry("missing-file", REPO / "plugin" / "missing.js"),
                  "a plugin folder that is not there": self.entry("missing-dir", REPO / "plugin-gone"),
                  "a file (Core loads a configured plugin from a folder)": self.entry("a-file", REPO / "plugin" / "index.js"),
                  "this kernel's plugin running the older kernel's capctl": self.entry("old-capctl", REPO / "plugin", capctl=str(OLD)),
                  "no plugin at all": self.entry("none", REPO / "plugin-none")}
        (self.tmp / "none" / "opencode" / "opencode.jsonc").write_text("{\n  // nothing\n  \"plugin\": []\n}\n")
        for what, f in broken.items():
            with self.subTest(what=what):
                r = self.ctl("admission", "--establish", "--config", str(f))
                self.assertEqual(code(r), "ADMISSION_CONFIG", (what, r))
                self.assertFalse((self.root / "registry.json").is_dir(), f"{what}: nothing fenced")
        g = self.admit()
        good = g.read_text()
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", mine)["ok"])
        for what, f in broken.items():
            with self.subTest(after=what):
                g.write_text(f.read_text())
                entries = len(self.ledger().lines())
                r = self.ctl("commit", "--id", "looker", "--version", first)  # (what 0.1.8 serves, `second`, may always be switched on)
                self.assertEqual(code(r), "ADMISSION_NOT_ESTABLISHED", (what, r))
                self.assertEqual(len(self.ledger().lines()), entries, f"{what}: nothing recorded")
                self.assertIsNotNone(self.ctl("admission")["problem"], what)
                self.assertEqual(self.ctl("desired")["withheld"]["looker"]["code"], "ADMISSION_NOT_ESTABLISHED", f"{what}: `mine` is not served either")
                g.write_text(good)
        self.assertTrue(self.ctl("commit", "--id", "looker", "--version", first)["ok"], "the entry back: changes are made again")


@unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
class EveryRegistry(HostsAt):
    """Review 43b, finding 2 (42b, finding 7): exclusion is established at EVERY registry an older kernel can use, a project's included, and one
    with no older registry in it before this kernel first serves from it. With a COPY of the real 0.1.8 (its capctl, and its plugin as Core starts it
    through a configuration file) given a project's registry root (<account>/projects/<key>), as an older kernel is given any root."""

    def setUp(self):
        super().setUp()
        self.old_release = self.tmp / "old-0.1.8"
        shutil.copytree(OLD.parent.parent, self.old_release, symlinks=True)
        self.proj = self.root / "projects" / "k1"
        self.proj.mkdir(parents=True)
        (self.proj / "project.json").write_text(json.dumps({"directories": [str(self.project)]}))

    def pctl(self, *args, **env):
        """This kernel's capctl on the project's registry (as the plugin runs it for a project: OPENCODE_CAP_ROOT is the project's root)."""
        return self.ctl(*args, root=self.proj, OPENCODE_CAP_DRAFTS=str(self.tmp / "drafts-p"), **env)

    def oldp(self, *args):
        """The copied 0.1.8's capctl, given the project's registry root."""
        out = subprocess.run([sys.executable, "-B", str(self.old_release / "capkit" / "capctl.py"), *args], capture_output=True, text=True, timeout=600,
                             env={**os.environ, "OPENCODE_CAP_ROOT": str(self.proj), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts-old"), "XDG_CACHE_HOME": str(self.tmp / "cache")})
        lines = out.stdout.strip().splitlines()
        return json.loads(lines[-1]) if lines else {"ok": False, "died": out.stderr.strip().splitlines()[-1:]}

    def old_config(self):
        """A configuration nobody governs that starts the copied 0.1.8 for the project's registry root."""
        f = self.tmp / "elsewhere" / "project-old.jsonc"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"plugin": [{"package": str(self.old_release / "plugin"), "options": {"root": str(self.proj), "python": sys.executable}}]}))
        return f

    def old_host(self):
        """What the copied 0.1.8 plugin, started as Core starts it, serves from the project's root: {server: version}."""
        config = self.old_config()
        out = subprocess.run([NODE, str(REPO / "test" / "old_host.mjs"), str(config)], capture_output=True, text=True, timeout=180,
                             env={**self.env(), "HOME": str(self.tmp / "elsewhere"), "OPENCODE_CONFIG": str(config)})
        self.assertEqual(out.returncode, 0, out.stderr[-1500:])
        return json.loads(out.stdout.strip().splitlines()[-1])[str(self.old_release / "plugin")]

    def old_makes(self, cid, **over):
        """0.1.8 registers, builds, tests and switches on `cid` in the project's root: (ok, its answers)."""
        d = self.written(self.oldp, cid=cid, **over)
        said = [self.oldp("register", "--source", str(d))]
        if said[-1].get("ok"):
            said.append(self.oldp("build", "--id", cid))
        if said[-1].get("ok") and "version" in said[-1]:
            v = said[-1]["version"]
            said += [self.oldp("test", "--id", cid, "--version", v), self.oldp("commit", "--id", cid, "--version", v)]
        return all(x.get("ok") for x in said) and len(said) == 4, said

    def registry_file(self, p):
        st = os.lstat(p)
        return (st.st_ino, st.st_mtime_ns, p.read_bytes())

    def test_a_project_without_an_older_registry_is_fenced_before_it_first_serves_and_0_1_8_never_begins_one_there(self):
        mine = self.made(self.pctl, "looker", code=LOOK + "# the project's own\n")
        self.assertEqual(self.pctl("desired")["servers"]["looker"]["version"], mine)
        self.assertEqual(self.old_host(), {}, "0.1.8 given the project's root serves nothing")
        ok, said = self.old_makes("theirs", code=LOOK + "# 0.1.8's in the project\n")
        self.assertFalse(ok, f"0.1.8 cannot begin a registry in a project this kernel serves from: {said}")
        self.assertEqual(self.old_host(), {}, "and it still serves nothing there")
        self.assertTrue((self.proj / "registry.json").is_dir(), "the fence stands at the project's registry")
        self.assertEqual(self.pctl("desired")["servers"]["looker"]["version"], mine, "this kernel serves on")
        # the way back covers projects: the release lifts their fences too
        r = self.ctl("admission", "--release")
        self.assertTrue(r["ok"], r)
        self.assertFalse((self.proj / "registry.json").exists(), "released: no fence at the project, and nothing put back (there was nothing)")
        ok, said = self.old_makes("theirs", code=LOOK + "# 0.1.8's in the project\n")
        self.assertTrue(ok, said)
        self.assertEqual(set(self.old_host()), {"theirs"}, "after the release 0.1.8 serves the project again")

    def project_taken_over(self):
        """0.1.8's registry in the project (two versions of looker), taken over by this kernel; a version of this kernel's own, tested."""
        first = self.made(self.oldp, "looker")
        second = self.made(self.oldp, "looker", code=LOOK + "# its second\n")
        self.assertEqual({k: v["version"] for k, v in self.pctl("desired")["servers"].items()}, {"looker": second}, "taken over as 0.1.8 serves it")
        self.written(self.pctl, cid="looker", code=LOOK + "# this kernel's own\n")
        mine = self.pctl("build", "--id", "looker")["version"]
        self.assertTrue(self.pctl("test", "--id", "looker", "--version", mine)["ok"])
        return first, second, mine

    def test_an_existing_project_registry_is_fenced_by_the_account_admission_and_given_back_by_its_release(self):
        first, second, mine = self.project_taken_over()
        reg, kept = self.proj / "registry.json", self.proj / "registry.json.fenced"
        was = self.registry_file(reg)
        self.assertEqual(self.old_host(), {"looker": second}, "before: 0.1.8 serves the project's registry")
        self.assertEqual(code(self.pctl("commit", "--id", "looker", "--version", mine)), "ADMISSION_NOT_ESTABLISHED", "nothing established yet")
        self.admit()
        self.assertTrue(reg.is_dir(), "the account's admission fenced the project's registry too")
        self.assertEqual(self.registry_file(kept), was, "put aside unchanged")
        self.assertIsNone(self.pctl("admission")["problem"])
        r = self.pctl("commit", "--id", "looker", "--version", mine)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.pctl("desired")["servers"]["looker"]["version"], mine)
        self.assertEqual(self.old_host(), {}, "0.1.8 given the project's root serves nothing")
        self.assertFalse(self.oldp("commit", "--id", "looker", "--version", first).get("ok"), "nor changes it")
        self.assertEqual(self.registry_file(kept), was, "0.1.8's registry was never written")
        r = self.ctl("admission", "--release")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r.get("projects"), ["k1"], r)
        self.assertEqual(self.registry_file(reg), was, "released: the project's registry in its place, as it was")
        self.assertEqual(self.old_host(), {"looker": second}, "and 0.1.8 serves what it served before")
        self.assertEqual(self.pctl("desired")["withheld"]["looker"]["code"], "ADMISSION_NOT_ESTABLISHED", "and this kernel no longer serves `mine` beside it")

    def test_a_project_registry_begun_after_the_admission_is_fenced_at_its_first_serving_never_while_its_older_host_runs(self):
        shutil.rmtree(self.proj)  # the project is opened only after the account's admission was established
        self.admit()
        self.proj.mkdir(parents=True)
        (self.proj / "project.json").write_text(json.dumps({"directories": [str(self.project)]}))
        first = self.made(self.oldp, "looker")
        second = self.made(self.oldp, "looker", code=LOOK + "# its second\n")
        reg, kept = self.proj / "registry.json", self.proj / "registry.json.fenced"
        was = self.registry_file(reg)
        server = subprocess.Popen(self.oldp("desired")["servers"]["looker"]["config"]["command"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True, env=self.env())
        self.addCleanup(lambda: (server.poll() is None and os.killpg(server.pid, 9), server.wait(30)))
        time.sleep(1)
        r = self.pctl("desired")
        self.assertEqual(code(r), "OLDER_HOST_RUNNING", f"a server 0.1.8 started for the project runs: {r}")
        self.assertTrue(reg.is_file(), "nothing taken over or fenced while it runs")
        server.stdin.close()
        server.wait(30)
        self.assertEqual({k: v["version"] for k, v in self.pctl("desired")["servers"].items()}, {"looker": second}, "taken over as 0.1.8 serves it")
        self.assertTrue(reg.is_dir(), "fenced at the project's first serving (its takeover), by the account's admission")
        self.assertEqual(self.registry_file(kept), was)
        self.written(self.pctl, cid="looker", code=LOOK + "# this kernel's own\n")
        mine = self.pctl("build", "--id", "looker")["version"]
        self.assertTrue(self.pctl("test", "--id", "looker", "--version", mine)["ok"])
        r = self.pctl("commit", "--id", "looker", "--version", mine)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.old_host(), {}, "0.1.8 given the project's root serves nothing")
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(self.registry_file(reg), was)


    def test_an_establishment_stopped_at_a_project_fence_leaves_0_1_8_no_registry_and_is_finished_by_the_next_command(self):
        first, second, mine = self.project_taken_over()
        reg, kept = self.proj / "registry.json", self.proj / "registry.json.fenced"
        was = self.registry_file(reg)
        g = self.oc_config("governed", REPO / "plugin")
        rc, _ = self.stopped("fence_exchanged", "admission", "--establish", "--config", str(g))
        self.assertEqual(rc, 9 if rc > 0 else -9, "killed between the project registry's exchange and putting it aside")
        self.assertTrue(reg.is_dir(), "the project's fence stands from the exchange on")
        self.assertEqual(self.old_host(), {}, "0.1.8 given the project's root serves nothing")
        self.assertEqual(code(self.pctl("commit", "--id", "looker", "--version", mine)), "ADMISSION_NOT_ESTABLISHED", "nothing established yet")
        self.assertTrue(self.pctl("recover")["ok"])
        self.assertEqual(self.registry_file(kept), was, "put aside by the project's next command")
        self.assertTrue(self.ctl("admission", "--establish", "--config", str(g))["ok"])
        self.assertTrue(self.pctl("commit", "--id", "looker", "--version", mine)["ok"])
        self.assertTrue(self.ctl("admission", "--release")["ok"])
        self.assertEqual(self.registry_file(reg), was, "released: as it was")


if __name__ == "__main__":
    unittest.main()
