"""What runs on the host side (review 43b, findings 3 and 5).

3. Admission is established only at a configuration whose plugin directory Core loads as THIS kernel: the entry its resolver takes (server, then index,
   whatever the runtime's extension order) is one file that can be told, and it is this kernel's plugin/index.js or exactly the supported re-export of
   it. An empty server.js, a comment-only one, one that re-exports something else, or another name a runtime could take first establishes nothing.
   Real capctl (`admission --establish`) on scratch roots, with copies of this kernel.
5. A GUI session's fixed helpers (Xephyr, openbox, xdpyinfo, wmctrl, the control bar's python) and the host itself go through the one host-helper
   authority (capkit/boundary.py: absolute path, clean environment): sentinels of every one of them first on the PATH the capability supplies, and a
   python startup file on its PYTHONPATH, are never run. A real session: its own Xvfb as the agent screen, the real Xephyr and openbox nested in it,
   units inline (OPENCODE_CAP_UNITS=inline: the unit is a child of the test's driver). The application keeps the environment it was given.
"""
import ast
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
from test_trust import REPO, Case  # noqa: E402

sys.path.insert(0, str(REPO))
from capkit import boundary, hosts  # noqa: E402

VALID = '// OpenCode V2 local-directory discovery resolves server.js before index.js.\nexport { default } from "./index.js"\n'


def code(r):
    return (r.get("error") or {}).get("code")


def kernel_copy(at: Path) -> Path:
    """A copy of this kernel (capkit/ and plugin/), its plugin folder returned."""
    for d in ("capkit", "plugin"):
        shutil.copytree(REPO / d, at / d, ignore=shutil.ignore_patterns("__pycache__"))
    return at / "plugin"


# --- finding 3 ----------------------------------------------------------------------------------------------------------------------------------------
VARIANTS = {  # name: (what is done to the plugin folder, whether Core then loads this kernel from it)
    "valid re-export": (lambda p: (p / "server.js").write_text(VALID), True),
    "no server.js, index.js itself": (lambda p: (p / "server.js").unlink(), True),
    "valid re-export, CRLF and BOM": (lambda p: (p / "server.js").write_bytes(("﻿" + VALID).replace("\n", "\r\n").encode()), True),
    "empty server.js": (lambda p: (p / "server.js").write_text(""), False),
    "comment-only server.js": (lambda p: (p / "server.js").write_text("// export { default } from \"./index.js\"\n// nothing else\n"), False),
    "block-commented server.js": (lambda p: (p / "server.js").write_text("/*\nexport { default } from \"./index.js\"\n*/\n"), False),
    "re-exports something else": (lambda p: ((p / "other.js").write_text("export default { id: 'other', setup() {} }\n"),
                                             (p / "server.js").write_text('export { default } from "./other.js"\n')), False),
    "re-export and more": (lambda p: (p / "server.js").write_text(VALID + 'import "./discovery.js"\n'), False),
    "re-export with code after it on its line": (lambda p: (p / "server.js").write_text('export { default } from "./index.js"; globalThis.x = 1\n'), False),
    "server.mjs beside (Bun takes it first)": (lambda p: (p / "server.mjs").write_text("export default {}\n"), False),
    "server.ts beside": (lambda p: (p / "server.ts").write_text("export default {}\n"), False),
    "server/ folder beside (Bun takes its index)": (lambda p: ((p / "server").mkdir(), (p / "server" / "index.js").write_text("export default {}\n")), False),
    "server.json beside": (lambda p: (p / "server.json").write_text("{}\n"), False),
    "index.mjs, no server.js": (lambda p: ((p / "server.js").unlink(), (p / "index.mjs").write_text("export default {}\n")), False),
    "server.js a link to another folder's re-export": (lambda p: ((p.parent / "elsewhere").mkdir(), (p.parent / "elsewhere" / "index.js").write_text("export default {}\n"),
                                                                  (p.parent / "elsewhere" / "server.js").write_text(VALID), (p / "server.js").unlink(),
                                                                  (p / "server.js").symlink_to(p.parent / "elsewhere" / "server.js")), False),
}


class EntryResolution(unittest.TestCase):
    """hosts.loads, the one check establishment and every later change use, over every variant."""

    def test_only_an_entry_that_is_this_kernel_is_loaded_as_it(self):
        for name, (do, ok) in VARIANTS.items():
            with self.subTest(name), tempfile.TemporaryDirectory(prefix="hosts-entry-") as t:
                plugin = kernel_copy(Path(t) / "k")
                do(plugin)
                cfg = Path(t) / "opencode.jsonc"
                cfg.write_text(json.dumps({"plugin": [{"package": str(plugin), "options": {"root": t}}]}))
                good, bad = hosts.loads([str(cfg)], {"HOME": t}, [os.path.realpath(t)])
                self.assertEqual(bool(good), ok, (name, good, bad))
                if not ok:
                    self.assertTrue(bad, f"{name}: and it says why")


class EntryIdentity(Case):
    """Real capctl: establishment, and the check every later change makes, with an empty, a comment-only, a re-exporting-something-else and a
    valid server.js beside this kernel's genuine index.js."""

    def setUp(self):
        super().setUp()
        (self.root / "project.json").unlink()  # the account's registry

    def config(self, name, do):
        plugin = kernel_copy(self.tmp / f"k-{name}")
        do(plugin)
        f = self.tmp / f"c-{name}" / "opencode" / "opencode.jsonc"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"plugin": [{"package": str(plugin), "options": {"root": str(self.root)}}]}))
        return f, plugin

    def test_admission_is_established_only_where_the_entry_core_loads_is_this_kernel(self):
        cases = {k: VARIANTS[k] for k in ("empty server.js", "comment-only server.js", "re-exports something else", "server.mjs beside (Bun takes it first)",
                                          "valid re-export")}
        for name, (do, ok) in cases.items():
            with self.subTest(name):
                f, plugin = self.config(name.split(" ")[0] + str(len(name)), do)
                r = self.ctl("admission", "--establish", "--config", str(f))
                if not ok:
                    self.assertEqual(code(r), "ADMISSION_CONFIG", (name, r))
                    self.assertFalse((self.root / "registry.json").is_dir(), f"{name}: nothing fenced")
                    self.assertIsNone(self.ctl("admission").get("established"), name)
                    continue
                self.assertTrue(r.get("ok"), (name, r))
                self.assertEqual(self.ctl("admission")["established"]["loads"][0]["entry"], str((plugin / "server.js").resolve()), "the entry Core loads")
                self.assertIsNone(self.ctl("admission")["problem"], "established, and true")
                (plugin / "server.js").write_text("// emptied after the establishment\n")
                self.assertIsNotNone(self.ctl("admission")["problem"], "an entry emptied afterwards: every change finds it is no longer true")
                (plugin / "server.js").write_text(VALID)
                self.assertIsNone(self.ctl("admission")["problem"])
                self.assertTrue(self.ctl("admission", "--release")["ok"])


# --- review 44b, finding 5: a host is a sealed, complete implementation, not a declaration ------------------------------------------------------
OLD = Path.home() / ".local/share/opencode-capability-kernel/releases/0.1.8-3b80ef73dcbc"
DECL = "export const HOST_PROTOCOL = 1\n"


def _index(p: Path, change):
    f = p / "index.js"
    f.write_text(change(f.read_text()))


IMPLEMENTATIONS = {  # name: (what is done to the kernel copy's plugin folder, whether it is a complete host of this kernel)
    "the complete supported implementation": (lambda p: None, True),
    "the complete implementation, index.js itself (no server.js)": (lambda p: (p / "server.js").unlink(), True),
    "index.js cut off after its declaration (valid server.js kept)": (lambda p: _index(p, lambda x: x[:x.index(DECL) + len(DECL)]), False),
    "index.js the declaration only": (lambda p: _index(p, lambda x: DECL), False),
    "index.js with its declaration block-commented": (lambda p: _index(p, lambda x: x.replace(DECL, "/*\n" + DECL + "*/\n")), False),
    "index.js cut off before its last line": (lambda p: _index(p, lambda x: x[:x.rstrip("\n").rindex("\n") + 1]), False),
    "discovery.js cut off": (lambda p: (p / "discovery.js").write_bytes((p / "discovery.js").read_bytes()[:500]), False),
    "package.json gone (index.js is no module)": (lambda p: (p / "package.json").unlink(), False),
    "index.js a link to the genuine one": (lambda p: ((p.parent / "real-index.js").write_bytes((p / "index.js").read_bytes()), (p / "index.js").unlink(),
                                                     (p / "index.js").symlink_to(p.parent / "real-index.js")), False),
    "the kernel's seal gone": (lambda p: (p.parent / "capkit" / hosts.SEAL).unlink(), False),
    "the kernel's seal cut off": (lambda p: (p.parent / "capkit" / hosts.SEAL).write_text((p.parent / "capkit" / hosts.SEAL).read_text()[:40]), False),
}


class HostImplementation(Case):
    """Real capctl (`admission --establish`, then `admission` for the check every later change makes) against copies of this kernel whose plugin
    folder is cut off, holds the declaration alone or inside a comment, or lost a file its index loads: none establishes anything (no fence, no
    record, no ledger entry); the complete implementation does; the real 0.1.8 plugin is an older kernel and is excluded as before."""

    def setUp(self):
        super().setUp()
        (self.root / "project.json").unlink()  # the account's registry

    def config(self, name, plugin, **options):
        f = self.tmp / f"c-{name}" / "opencode" / "opencode.jsonc"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"plugin": [{"package": str(plugin), "options": {"root": str(self.root), **options}}]}))
        return f

    def ledger(self):
        led = self.root / "kernel" / "events.jsonl"
        return led.read_bytes() if led.exists() else b""

    def nothing_established(self, what, r, ledger):
        self.assertEqual(code(r), "ADMISSION_CONFIG", (what, r))
        self.assertFalse((self.root / "registry.json").is_dir(), f"{what}: nothing fenced")
        self.assertIsNone(self.ctl("admission").get("established"), f"{what}: nothing recorded")
        self.assertEqual(self.ledger(), ledger, f"{what}: no ledger entry")

    def test_only_the_complete_sealed_host_implementation_is_admitted(self):
        for n, (name, (do, ok)) in enumerate(IMPLEMENTATIONS.items()):
            with self.subTest(name):
                plugin = kernel_copy(self.tmp / f"k{n}")
                do(plugin)
                good, bad = hosts.loads([str(self.config(f"u{n}", plugin))], {"HOME": str(self.tmp)}, [os.path.realpath(self.root)])
                self.assertEqual(bool(good), ok, (name, good, bad))
                led = self.ledger()
                r = self.ctl("admission", "--establish", "--config", str(self.config(n, plugin)))
                if not ok:
                    self.nothing_established(name, r, led)
                    continue
                self.assertTrue(r.get("ok"), (name, r))
                self.assertIsNone(self.ctl("admission")["problem"], "established, and true")
                self.assertTrue(self.ctl("admission", "--release")["ok"])

    def test_an_implementation_cut_off_after_the_establishment_no_longer_holds_it(self):
        plugin = kernel_copy(self.tmp / "k")
        self.assertTrue(self.ctl("admission", "--establish", "--config", str(self.config("k", plugin)))["ok"])
        whole = (plugin / "index.js").read_text()
        with open(plugin / "index.js", "r+") as f:  # in place: an interrupted deployment
            f.truncate(whole.index(DECL) + len(DECL))
        self.assertIn("not the host implementation its kernel ships", self.ctl("admission")["problem"] or "")
        (plugin / "index.js").write_text(whole)
        self.assertIsNone(self.ctl("admission")["problem"])
        self.assertTrue(self.ctl("admission", "--release")["ok"])

    def test_the_host_runs_its_own_kernels_capctl(self):
        plugin, other = kernel_copy(self.tmp / "k"), kernel_copy(self.tmp / "other")
        led = self.ledger()
        self.nothing_established("another kernel's capctl", self.ctl("admission", "--establish", "--config",
                                                                     str(self.config("mixed", plugin, capctl=str(other.parent / "capkit" / "capctl.py")))), led)

    @unittest.skipUnless(OLD.exists(), "the release this kernel follows is not on this machine")
    def test_the_real_0_1_8_plugin_is_an_older_kernel_as_before(self):
        old = self.tmp / "old-0.1.8"
        shutil.copytree(OLD, old, symlinks=True)
        f = self.config("old", old / "plugin")
        self.assertEqual([e["problem"] for e in hosts.older_kernels([str(f)], {"HOME": str(self.tmp)}, [os.path.realpath(self.root)])],
                         ["an older capability kernel"])
        self.assertIsInstance(hosts.host_of(str(old / "plugin" / "server.js")), str, "no host of this kernel")
        led = self.ledger()
        r = self.ctl("admission", "--establish", "--config", str(f))
        self.nothing_established("the real 0.1.8", r, led)
        self.assertIn("an older capability kernel", r["error"]["message"])

    def test_the_shipped_seal_is_this_trees_host(self):
        """capkit/host.json is the seal of the host files this tree holds (after a change of plugin/index.js, discovery.js or package.json:
        `python3 capkit/hosts.py --seal`), and this tree's plugin folder is a complete host by it."""
        self.assertEqual(json.loads((REPO / "capkit" / hosts.SEAL).read_text()), hosts.seal(str(REPO)))
        self.assertEqual(hosts.sealed(str(REPO)), (hosts.PROTOCOL, None))


# --- finding 5 ----------------------------------------------------------------------------------------------------------------------------------------
SENTINELS = ("Xephyr", "openbox", "xdpyinfo", "wmctrl", "python3", "python", "env", "systemctl", "systemd-run", "bwrap", "sleep", "sh", "bash")
DRIVER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
from capkit import gui
spec = json.loads(sys.argv[2])
gui.HOST_DISPLAY, gui.HOST_XAUTH = spec["host_display"], spec["xauth"]
s = gui.GuiSession(spec["dir"], "hosttest", spec["ident"])

def environ(pid):
    try:
        return dict(x.split("=", 1) for x in open(f"/proc/{pid}/environ", "rb").read().decode(errors="replace").split("\0") if "=" in x)
    except OSError:
        return {}

def exe(pid):
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return "?"

def parent(pid):
    try:
        t = open(f"/proc/{pid}/stat").read()
        return t[t.rindex(")") + 2:].split()[1]
    except OSError:
        return None

out = {}
try:
    info = s.start(["/usr/bin/sleep", "60"], title="t", width=800, height=600, scale=1.0, env=spec["env"])
    out["info"] = info
    time.sleep(3)  # the host's fitting loop asks wmctrl several times
    hp = str(info["host_pid"])
    out["host"] = {"exe": exe(hp), "path": environ(hp).get("PATH"), "pythonpath": environ(hp).get("PYTHONPATH")}
    out["children"] = [{"exe": exe(k), "argv0": open(f"/proc/{k}/cmdline", "rb").read().split(b"\0")[0].decode(), "path": environ(k).get("PATH"),
                        "pythonpath": environ(k).get("PYTHONPATH")} for k in os.listdir("/proc") if k.isdigit() and parent(k) == hp]
except Exception as e:
    out["error"] = repr(e)
finally:
    s.stop()
print(json.dumps(out))
'''


def free_display(start=700, end=760):
    for n in range(start, end):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise unittest.SkipTest("no free X display number")


@unittest.skipUnless(all(os.access(p, os.X_OK) for p in ("/usr/bin/Xvfb", "/usr/bin/Xephyr", "/usr/bin/openbox")), "no Xvfb, Xephyr or openbox here")
class GuiHelpers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hosts-gui-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.mark = self.tmp / "ran"
        self.mark.touch()
        bin_ = self.tmp / "agent-bin"
        bin_.mkdir()
        for n in SENTINELS:
            (bin_ / n).write_text(f'#!/bin/sh\necho "{n} $*" >> {self.mark}\nexit 1\n')
            (bin_ / n).chmod(0o755)
        py = self.tmp / "agent-py"
        py.mkdir()
        (py / "sitecustomize.py").write_text(f"open({str(self.mark)!r}, 'a').write('python startup from PYTHONPATH\\n')\n")
        self.supplied = {"PATH": f"{bin_}:/usr/bin:/bin", "PYTHONPATH": str(py)}
        n = free_display()
        self.xvfb = subprocess.Popen(["/usr/bin/Xvfb", f":{n}", "-nolisten", "tcp", "-screen", "0", "1600x1000x24"], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}, start_new_session=True)
        self.addCleanup(lambda: (self.xvfb.poll() is None and self.xvfb.kill(), self.xvfb.wait(30)))
        end = time.monotonic() + 30
        while not Path(f"/tmp/.X11-unix/X{n}").exists():
            self.assertIsNone(self.xvfb.poll(), "Xvfb came up")
            self.assertLess(time.monotonic(), end, "Xvfb came up")
            time.sleep(0.1)
        self.display = f":{n}"

    def test_opening_a_gui_session_never_runs_what_the_supplied_path_or_pythonpath_leads_to(self):
        spec = {"host_display": self.display, "xauth": str(self.tmp / "no-xauthority"), "dir": str(self.tmp / "session"), "ident": self.tmp.name[-8:].lower(),
                "env": self.supplied}
        env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/"), "OPENCODE_CAP_UNITS": "inline", "OPENCODE_AGENT_CONTROL_BAR": str(self.tmp / "no-bar"),
               "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "LANG": "C.UTF-8"}
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", DRIVER, str(REPO), json.dumps(spec)], capture_output=True, text=True, timeout=180, env=env)
        out = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"died": r.stderr[-1500:]}
        self.assertEqual(self.mark.read_text(), "", f"a sentinel ran: {out}")
        self.assertNotIn("error", out, out)
        self.assertNotIn("died", out, out)
        self.assertTrue(out["info"].get("display"), out)
        self.assertEqual(out["host"]["exe"], os.path.realpath("/usr/bin/python3"))
        self.assertNotEqual(out["host"]["path"], self.supplied["PATH"], "the host itself is not given the capability's search path")
        self.assertIsNone(out["host"]["pythonpath"], "nor its PYTHONPATH")
        helpers = [c for c in out["children"] if c["argv0"] != "/usr/bin/sleep"]
        self.assertEqual({c["argv0"] for c in helpers}, {"/usr/bin/Xephyr", "/usr/bin/openbox", "/usr/bin/python3"}, out["children"])
        for c in helpers:
            self.assertEqual((c["path"], c["pythonpath"]), ("/usr/bin:/bin", None), c)
        app = [c for c in out["children"] if c["argv0"] == "/usr/bin/sleep"]
        self.assertEqual([(c["path"], c["pythonpath"]) for c in app], [(self.supplied["PATH"], self.supplied["PYTHONPATH"])],
                         "the approved application keeps the environment it was given")

    def test_an_application_by_a_bare_name_is_not_started(self):
        sys.path.insert(0, str(REPO))
        from capkit import gui
        with self.assertRaises(ValueError):
            gui.GuiSession(self.tmp / "s2", "hosttest", "bare").start(["sleep", "1"], title="t", width=800, height=600, scale=1.0, env={})


class HelperAuthority(unittest.TestCase):
    def test_a_helper_is_told_nothing_that_decides_what_runs(self):
        for k in ("PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP", "GCONV_PATH", "DBUS_SESSION_BUS_ADDRESS", "HOME"):
            with self.subTest(k), self.assertRaises(ValueError):
                boundary.host_env(more={k: "/agent"})
        self.assertEqual(boundary.host_env(more={"DISPLAY": ":9"})["DISPLAY"], ":9")
        for name in ("Xephyr", "openbox", "./Xephyr", "/tmp/Xephyr"):
            with self.subTest(name), self.assertRaises(ValueError):
                boundary.host_check([name])

    def test_no_bus_address_that_starts_a_program(self):
        was = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        try:
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unixexec:path=/tmp/agent/bus-helper"
            self.assertTrue(boundary.host_env()["DBUS_SESSION_BUS_ADDRESS"].startswith("unix:path=/"))
        finally:
            if was is None:
                os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
            else:
                os.environ["DBUS_SESSION_BUS_ADDRESS"] = was

    def test_no_kernel_code_starts_a_program_by_a_bare_name(self):
        """The class, not the two cases: no call in capkit that starts a program names it without its path, and the search path is asked only where a
        capability's own declared program is resolved (capctl: what the person approves)."""
        starts = {"run", "Popen", "check_output", "check_call", "call", "host_run", "host_popen", "run_child", "_run", "execv", "execve", "execvp", "execvpe",
                  "execl", "execlp", "execle", "execlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnlp", "posix_spawn", "posix_spawnp", "system", "popen"}
        approved = {"program_of", "undeclared", "called_by_name", "reach_program", "launch_argv"}
        found = []
        for py in sorted((REPO / "capkit").glob("*.py")):
            tree = ast.parse(py.read_text())
            for fn in [None, *(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))]:
                for n in ast.walk(fn or tree):
                    if not isinstance(n, ast.Call):
                        continue
                    name = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id if isinstance(n.func, ast.Name) else ""
                    if name in ("execvp", "execvpe", "execlp", "execlpe", "spawnvp", "spawnvpe", "spawnlp", "posix_spawnp", "system", "popen") and \
                            isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") == "os":
                        found.append(f"{py.name}:{n.lineno} os.{name} (a search path, or a shell)")
                    if not n.args:
                        continue
                    first = n.args[0]
                    listed = isinstance(first, (ast.List, ast.Tuple)) and bool(first.elts)
                    head = first.elts[0] if listed else first
                    if not (isinstance(head, ast.Constant) and isinstance(head.value, str)) or head.value.startswith("/"):
                        continue
                    # a starter by its name, or any call (a wrapper such as gui_host's spawn) handed an argv that begins with a program of this system
                    if name in starts or listed and "/" not in head.value and any(os.path.isfile(f"{d}/{head.value}") and os.access(f"{d}/{head.value}", os.X_OK)
                                                                                for d in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")):
                        found.append(f"{py.name}:{n.lineno} {name}({head.value!r}, ...)")
                    if name == "which" and fn is not None and fn.name not in approved and py.name == "capctl.py" or name == "which" and py.name != "capctl.py":
                        found.append(f"{py.name}:{n.lineno} which() in {getattr(fn, 'name', '?')}")
        self.assertEqual(sorted(set(found)), [], "programs started by a bare name, or found on a search path")


if __name__ == "__main__":
    unittest.main()
