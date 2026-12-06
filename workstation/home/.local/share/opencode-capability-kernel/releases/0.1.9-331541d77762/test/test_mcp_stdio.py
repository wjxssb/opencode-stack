"""The protocol survives children that read stdin and write stdout (2026-11-08 melt hang)."""
import json, sys, threading, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_client import McpClient


class StdioIsolation(unittest.TestCase):
    def test_children_cannot_touch_protocol(self):
        c = McpClient([sys.executable, "-B", str(Path(__file__).with_name("fixture_noisy_server.py"))])
        try:
            c.initialize()
            out = {}
            t = threading.Thread(target=lambda: out.setdefault("r", c.call("noisy", {}, timeout=30)))
            t.start()
            time.sleep(0.5)
            pings = [c.request("ping", timeout=10) for _ in range(5)]  # sent while the child reads stdin
            t.join(30)
            self.assertEqual(pings, [{}] * 5)
            r = out["r"]
            self.assertFalse(r.get("isError"), r)
            self.assertEqual(r["structuredContent"]["stdin_is"], "/dev/null")
            self.assertIn("GARBAGE-ON-STDOUT", "".join(c.stderr))  # went to stderr, not into the replies
        finally:
            c.close()


class KeyErrors(unittest.TestCase):
    def test_missing_argument_is_callers_mistake_internal_key_is_not(self):
        c = McpClient([sys.executable, "-B", str(Path(__file__).with_name("fixture_noisy_server.py"))])
        try:
            c.initialize()
            r = c.call("lookup", {})
            self.assertTrue(r.get("isError"))
            self.assertEqual(r["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")
            r = c.call("lookup", {"need": "zzz"})
            self.assertEqual(r["structuredContent"]["error"]["code"], "INTERNAL")
            self.assertEqual(c.call("lookup", {"need": "a"})["structuredContent"]["v"], 1)
        finally:
            c.close()

if __name__ == "__main__":
    unittest.main()
