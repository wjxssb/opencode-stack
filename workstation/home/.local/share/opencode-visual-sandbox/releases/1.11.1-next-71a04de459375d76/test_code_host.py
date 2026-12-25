"""VS Code (Electron) on a private screen (run under unshare --user --pid): which parts it gives the sandbox, started
as an agent would start it (no accessibility flag) and with --force-renderer-accessibility. The measurement decides
whether the code family gets the flag the Chromium family gets (c04ce2d), as the CU review asked (2026-12-09)."""
import json, os, shutil, tempfile, time, unittest
import test_steps_host as H

CODE = shutil.which("code")


def file_to_edit():
    d = tempfile.mkdtemp(prefix="code-host-")
    p = os.path.join(d, "notes.txt")
    with open(p, "w") as f:
        f.write("alpha line\nbeta line\ngamma line\n")
    return p


class Base(unittest.TestCase):
    setUp = H.StepsHost.setUp
    tearDown = H.StepsHost.tearDown
    FLAG = []

    def command(self):
        return [CODE, "--no-sandbox", "--disable-gpu", f"--user-data-dir={tempfile.mkdtemp()}", "--disable-workspace-trust",
                "--skip-welcome", "--skip-release-notes", *self.FLAG, file_to_edit()]

    def parts(self, seconds=40):
        rows, deadline = [], time.time() + seconds
        while time.time() < deadline:
            rows = (self.m.read_parts(self.box, "aim") or {}).get("items", [])
            if any(p.get("role") in ("text", "entry", "document web", "document frame") for p in rows):
                break
            time.sleep(2)
        return rows

    def report(self, rows):
        roles = {}
        for p in rows:
            roles[p.get("role")] = roles.get(p.get("role"), 0) + 1
        print(json.dumps({"flag": bool(self.FLAG), "parts": len(rows), "roles": roles,
                          "unlocated": sum(1 for p in rows if p.get("located") is False),
                          "names": [p.get("name") for p in rows if p.get("name")][:25]}, ensure_ascii=False))


@unittest.skipUnless(CODE, "needs VS Code")
class CodeAsStarted(Base):
    def test_parts_as_an_agent_starts_it(self):
        rows = self.parts()
        self.report(rows)
        self.assertTrue(rows)              # the sandbox adds --force-renderer-accessibility itself


@unittest.skipUnless(CODE, "needs VS Code")
class CodeWithFlag(Base):
    FLAG = ["--force-renderer-accessibility"]

    def test_parts_with_renderer_accessibility(self):
        rows = self.parts()
        self.report(rows)
        self.assertTrue(rows)
        self.assertEqual([p.get("name") for p in rows if p.get("located") is False], [])


@unittest.skipUnless(CODE, "needs VS Code")
class CodeOutlivesItsLauncher(Base):
    """`code` forks Electron and exits 0; the private session used to end with it and take VS Code down (no process
    left, a black screen: the CU E2E run r2, 2026-12-09). Started as an agent starts it, the sandbox adds the flag."""
    def test_the_window_stays_and_has_parts_after_the_launcher_exits(self):
        deadline = time.time() + 30
        while time.time() < deadline and self.box.app.poll() is None and not self.box.windows():
            time.sleep(1)
        time.sleep(8)
        self.assertTrue([w for w in self.box.windows() if "Visual Studio Code" in (w.get("title") or "")])
        self.assertTrue(self.parts())


if __name__ == "__main__":
    unittest.main()
