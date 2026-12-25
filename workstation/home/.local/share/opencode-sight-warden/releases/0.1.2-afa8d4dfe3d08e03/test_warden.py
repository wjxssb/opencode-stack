"""The warden on real processes, inside a PID namespace of their own (run_tests.sh: unshare --pid --mount-proc), so that
it sees and can end nothing but what the tests start (2026-11-29: a kill test on the live host ended the user's game).

Programs are stand-ins named like the real ones (a symlink to sleep called chromium, Xvfb, …): the warden judges a
process by its names and words, never by what the binary is."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import warden  # noqa: E402

# The live warden of this computer sees these processes too (a PID namespace hides nothing from the one above it) and judged them
# first: the tests' agents carry a mark of their own.
MARK = "OPENCODE_SESSION_ID_OF_A_WARDEN_TEST"
warden.MARK = MARK.encode() + b"="
ISOLATED = os.environ.get("SIGHT_WARDEN_ISOLATED") == "1" and os.getpid() < 100


@unittest.skipUnless(ISOLATED, "only in a PID namespace of its own (run_tests.sh)")
class Warden(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        # A stand-in that takes any words and lives as long as its last number says (sleep refuses unknown options).
        source = self.tmp / "standin.c"
        source.write_text('#include <stdlib.h>\n#include <unistd.h>\nint main(int c, char **v) {'
                          ' double s = c > 1 ? atof(v[c - 1]) : 0; usleep((useconds_t)(s * 1e6)); return 0; }\n')
        sleep = self.tmp / "standin"
        subprocess.run(["gcc", "-O1", "-o", str(sleep), str(source)], check=True)
        for name in ("chromium", "google-chrome", "chrome-headless-shell", "firefox", "Xvfb", "Xephyr", "Xnest", "qemu-system-x86_64", "weston"):
            (self.bin / name).symlink_to(sleep)
        warden.STATE = self.tmp / "state"
        self.w = warden.Warden()
        self.w.tick()                                   # what runs already is not new
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            try:
                p.kill()
                p.wait(2)
            except Exception:
                pass
            for stream in (p.stdout, p.stderr):
                stream.close()

    def env(self, agent=True, **more):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", **more}
        if agent:
            env[MARK] = "ses_testwarden01"
        return env

    def start(self, script, agent=True, **more):
        p = subprocess.Popen(["/bin/sh", "-c", script], env=self.env(agent, **more), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def watch(self, p, seconds=3.0):
        """Passes of the warden until the command ends or `seconds` pass; the command's (exit, stderr)."""
        until = time.monotonic() + seconds
        while time.monotonic() < until and p.poll() is None:
            self.w.tick()
            time.sleep(0.05)
        if p.poll() is None:
            return None, ""
        return p.returncode, p.stderr.read()

    def test_an_agents_headless_browser_is_ended_and_the_agent_reads_why(self):
        code, err = self.watch(self.start("chromium --headless=new 30"))
        self.assertIsNotNone(code)
        self.assertIn("[in-sight] Ended `chromium --headless=new 30`: a browser started headless", err)

    def test_one_started_by_exec_after_the_shell_was_seen_is_ended_too(self):
        p = self.start("sleep 0.4; exec chromium --headless 30")
        code, err = self.watch(p)
        self.assertIsNotNone(code)
        self.assertIn("a browser started headless", err)

    def test_one_with_its_environment_emptied_is_still_the_agents(self):
        code, err = self.watch(self.start(f"env -i {self.bin}/google-chrome --headless 30; echo after"))
        self.assertIsNotNone(code)
        self.assertIn("a browser started headless", err)

    def test_a_program_a_script_starts_by_its_full_path(self):
        script = self.tmp / "launch.py"
        script.write_text(f"import subprocess\nsubprocess.run(['{self.bin}/chrome-headless-shell', '30'])\n")
        code, err = self.watch(self.start(f"python3 {script}"))
        self.assertIsNotNone(code)
        self.assertIn("no window at all", err)

    def test_screens_emulators_and_headless_compositors(self):
        for line, words in (("Xvfb :77", "a screen of its own (Xvfb)"),
                            ("qemu-system-x86_64 -nographic 30", "without its window"),
                            ("qemu-system-x86_64 -display none 30", "without its window"),
                            ("weston --backend=headless 30", "headless backend")):
            with self.subTest(line=line):
                code, err = self.watch(self.start(line.replace(":77", ":77 30")))
                self.assertIsNotNone(code)
                self.assertIn(words, err)

    def test_a_window_screen_goes_with_the_unseen_screen_it_is_on(self):
        p = self.start("Xvfb :77 30 & DISPLAY=:77 Xephyr :91 1.5 & wait")
        code, err = self.watch(p)
        self.assertIsNotNone(code)
        self.assertIn("(Xvfb)", err)
        self.assertNotIn("(Xephyr)", err)

    def test_firefox_headless_by_its_environment(self):
        code, err = self.watch(self.start("firefox 30", MOZ_HEADLESS="1"))
        self.assertIsNotNone(code)
        self.assertIn("a browser started headless", err)

    def test_what_has_its_window_or_is_not_an_agents_is_left_alone(self):
        for script, agent in (("chromium --user-data-dir=/tmp/x 30", True),   # headed: on the agent screen
                              ("chromium --headless 30", False),             # not an agent's command
                              ("firefox --profile /tmp/p --no-remote 30", True),
                              ("qemu-system-x86_64 30", True),
                              ("weston 30", True),
                              ("Xephyr :91 -screen 1920x1080 -title GIMP 30", True),   # a window on the screen it is started on
                              ("Xnest :92 30", True)):
            with self.subTest(script=script, agent=agent):
                p = self.start(script.replace(" 30", " 1.2"), agent=agent)
                code, err = self.watch(p, seconds=3.0)
                self.assertEqual(code, 0, err)
                self.assertNotIn("[in-sight]", err)

    def test_asked_for_its_version_only(self):
        p = self.start("chromium --version", agent=True)
        code, err = self.watch(p)
        # sleep refuses --version's argument form differently; what matters is that the warden did not end it
        self.assertNotIn("[in-sight]", err)

    def test_a_program_that_becomes_the_agents_by_exec_is_judged_again_while_young(self):
        # review S3: first seen before its exec brought the session variable
        script = f"sleep 0.4; exec env {MARK}=ses_testwarden01 {self.bin}/chromium --headless 30"
        code, err = self.watch(self.start(script, agent=False))
        self.assertIsNotNone(code)

    def test_the_reason_never_goes_into_a_file_the_command_wrote_to(self):
        # review S2: only the agent shell's stderr, a pipe; the redirect target stays the command's own
        out = self.tmp / "out.txt"
        # as OpenCode runs a command: a shell that stays (bash -c eval …), whose stderr is the tool's pipe
        # (bash, as OpenCode's shell: dash applies a redirection to itself while the command runs)
        p = subprocess.Popen(["/bin/bash", "-c", f"chromium --headless 30 > {out} 2>&1; true"], env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        code, err = self.watch(p)
        self.assertIsNotNone(code)
        self.assertNotIn("[in-sight]", out.read_text())        # (the shell's own "Killed" may be there: that is its)
        self.assertIn("a browser started headless", err)

    def test_each_end_is_logged(self):
        self.watch(self.start("chromium --headless 30"))
        lines = (warden.STATE / "events.jsonl").read_text().splitlines()
        self.assertTrue(any('"event": "ended"' in line and "ses_testwarden01" in line for line in lines))


class Judging(unittest.TestCase):
    """What counts as out of sight, by words alone (no processes)."""
    def judge(self, *argv, env=b""):
        return warden.unseen(999999999, list(argv), env)

    def test_words(self):
        self.assertTrue(self.judge("/opt/pw/chrome-linux/chrome", "--headless=old", "--no-sandbox"))
        self.assertTrue(self.judge("/usr/bin/chromium", "--ozone-platform=headless"))
        self.assertTrue(self.judge("/x/chrome-headless-shell", "--remote-debugging-port=0"))
        self.assertTrue(self.judge("/usr/lib/firefox/firefox", "-headless"))
        self.assertTrue(self.judge("firefox", env=b"A=1\0MOZ_HEADLESS=1\0"))
        self.assertTrue(self.judge("/usr/bin/Xvfb", ":5"))
        self.assertTrue(self.judge("emulator", "-avd", "x", "-no-window"))
        self.assertFalse(self.judge("/usr/bin/chromium", "--user-data-dir=/tmp/a"))
        self.assertFalse(self.judge("/usr/bin/chromium", "--version"))
        self.assertFalse(self.judge("python3", "-c", "print('--headless')"))
        self.assertFalse(self.judge("soffice", "--headless", "--convert-to", "pdf", "a.docx"))
        self.assertFalse(self.judge("/opt/chrome/chrome", "--type=renderer"))


if __name__ == "__main__":
    unittest.main()
