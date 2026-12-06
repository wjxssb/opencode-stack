"""A sandbox meant for the agent screen is never moved to an Xvfb nobody sees: while that screen is down the open waits a
little and is then refused, and nothing is started (2026-11-30, the user: no agent work out of sight)."""
import importlib.util, os, tempfile, time, unittest
from pathlib import Path


class AgentScreenDown(unittest.TestCase):
    def load(self, **env):
        for key, value in env.items():
            os.environ[key] = value
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp()
        os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
        spec = importlib.util.spec_from_file_location("sandbox_down", Path(__file__).with_name("server.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def tearDown(self):
        for key in ("OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY", "OPENCODE_VISUAL_SANDBOX_AGENT_SCREEN_WAIT"):
            os.environ.pop(key, None)

    def test_an_open_while_the_agent_screen_is_down_is_refused_and_starts_nothing(self):
        m = self.load(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":379", OPENCODE_VISUAL_SANDBOX_AGENT_SCREEN_WAIT="2")
        spawned = []
        m.Sandbox.spawn = lambda self, *a, **k: spawned.append(a) or (_ for _ in ()).throw(AssertionError("started"))
        began = time.monotonic()
        with self.assertRaises(m.ToolError) as caught:
            m.t_open({"gui": True, "command": ["true"], "title": "nobody sees this", "startup_seconds": 0})
        self.assertEqual(caught.exception.code, "AGENT_SCREEN_DOWN")
        self.assertIn("nothing was started", caught.exception.message)
        self.assertGreaterEqual(time.monotonic() - began, 1.5, "the agent screen is waited for first")
        self.assertEqual((spawned, m.SANDBOXES), ([], {}))

    def test_without_an_agent_screen_configured_it_is_as_before(self):
        m = self.load()
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY", None)
        m = self.load()
        self.assertEqual(m.HOST_DISPLAY, "")
        self.assertEqual(m.AGENT_SCREEN_WAIT, 20.0)


if __name__ == "__main__":
    unittest.main()
