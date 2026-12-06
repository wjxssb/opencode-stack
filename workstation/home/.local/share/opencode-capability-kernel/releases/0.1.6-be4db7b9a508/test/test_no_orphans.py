"""A server whose host disappears mid-call exits and takes its child processes with it; a child past its timeout is
killed with its whole process group (2026-11-08: 20-minute orphan servers and melt renders)."""
import os, subprocess, sys, threading, time, unittest, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_client import McpClient


def pids_with(marker):
    out = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out if int(x) != os.getpid()]


class NoOrphans(unittest.TestCase):
    def test_host_gone_mid_call(self):
        marker = "orphan-" + uuid.uuid4().hex
        c = McpClient([sys.executable, "-B", str(Path(__file__).with_name("fixture_long_server.py"))])
        c.initialize()
        threading.Thread(target=lambda: c.call("long", {"marker": marker}, timeout=60), daemon=True).start()
        time.sleep(1.5)
        self.assertTrue(pids_with(marker), "child did not start")
        server = c.p.pid
        c.p.stdin.close()  # the host goes away
        t0 = time.time()
        while time.time() - t0 < 15 and (c.p.poll() is None or pids_with(marker)):
            time.sleep(0.2)
        self.assertIsNotNone(c.p.poll(), "server lingered after its host closed stdin")
        self.assertEqual(pids_with(marker), [], "child outlived the server")
        self.assertLess(time.time() - t0, 10)

    def test_timeout_kills_group(self):
        marker = "timeout-" + uuid.uuid4().hex
        c = McpClient([sys.executable, "-B", str(Path(__file__).with_name("fixture_long_server.py"))])
        try:
            c.initialize()
            r = c.call("short_timeout", {"marker": marker}, timeout=30)
            self.assertTrue(r.get("isError"))
            self.assertIn("TIMEOUT", r["content"][0]["text"])
            time.sleep(0.3)
            self.assertEqual(pids_with(marker), [])
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
