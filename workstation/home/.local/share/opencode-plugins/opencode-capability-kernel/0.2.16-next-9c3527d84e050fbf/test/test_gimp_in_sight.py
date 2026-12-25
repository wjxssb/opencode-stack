"""GIMP works where the person sees it (2026-11-30, the user: no agent work out of sight): every GIMP session is a GUI
session on the agent screen, which OpenCode's side panel shows; headless is refused; while the agent screen is down
nothing starts; and the window belongs to the session whose call started it. No GIMP is started here: a stand-in worker."""
import importlib.util, os, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GIMP = ROOT / "capabilities" / "gimp"


def load():
    state = tempfile.mkdtemp(prefix="gimp-in-sight-")
    with mock.patch.dict(os.environ, {"OPENCODE_CAP_STATE": state, "OPENCODE_CAP_ROOTS": f'["{state}"]', "OPENCODE_CAP_READ_ROOTS": "[]",
                                      "OPENCODE_GIMP_AGENT_SCREEN_WAIT": "0"}):
        spec = importlib.util.spec_from_file_location("gimp_server_in_sight", GIMP / "server.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class Worker:
    started = []

    def __init__(self, sdir, ident, roots, read_roots=None, gui=False, geometry=None):
        self.gui, self.geometry, self.ident, self.up = gui, geometry, ident, False

    def alive(self):
        return self.up

    def start(self):
        Worker.started.append((self.ident, self.gui, tuple(self.geometry), getattr(self, "caller_session", None)))
        self.up = True


class Ctx:
    """As capkit's CallContext: session_id is a property."""

    def __init__(self, session):
        self.session = session

    @property
    def session_id(self):
        return self.session


class InSight(unittest.TestCase):
    def setUp(self):
        self.m = load()
        Worker.started = []
        self.patch = mock.patch.object(self.m, "GimpWorker", Worker)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_headless_is_refused_in_words(self):
        with self.assertRaises(self.m.ToolError) as caught:
            self.m.gui_mode("headless")
        self.assertEqual(caught.exception.code, "IN_SIGHT")
        self.assertEqual(self.m.gui_mode(None), "gui")
        self.assertEqual(self.m.gui_mode("gui"), "gui")

    def test_a_session_a_document_tool_starts_is_a_gui_session_of_the_calling_session(self):
        with mock.patch.object(self.m, "agent_screen_up", return_value=True):
            self.m.CALLER.session = "ses_caller000001"
            try:
                self.m.SESS.get("default")
            finally:
                self.m.CALLER.session = None
        self.assertEqual(Worker.started, [("default", True, tuple(self.m.GUI_DEFAULT), "ses_caller000001")])

    def test_a_recovery_launch_carries_the_calling_session_too(self):
        with mock.patch.object(self.m, "agent_screen_up", return_value=True):
            w = self.m.SESS.get("rec", start=False)
            w.stop = lambda: None
            self.m.CALLER.session = "ses_recover00001"
            try:
                with mock.patch.object(self.m.ENGINE, "meta", return_value={"session": "rec"}):
                    self.m.ADAPTER.recover("doc-1")
            finally:
                self.m.CALLER.session = None
        self.assertEqual(Worker.started[-1], ("rec", True, tuple(self.m.GUI_DEFAULT), "ses_recover00001"))

    def test_a_session_remembered_as_headless_is_shown_now(self):
        self.m.atomic_write_json(self.m.STATE / "sessions" / "old.json", {"mode": "headless", "geometry": [1920, 1080, 1.0]})
        with mock.patch.object(self.m, "agent_screen_up", return_value=True):
            w = self.m.SESS.get("old")
        self.assertTrue(w.gui)
        self.assertEqual(tuple(w.geometry), tuple(self.m.GUI_DEFAULT))

    def test_nothing_starts_while_the_agent_screen_is_down(self):
        with mock.patch.object(self.m, "agent_screen_up", return_value=False):
            with self.assertRaises(self.m.ToolError) as caught:
                self.m.SESS.get("default")
        self.assertEqual(caught.exception.code, "AGENT_SCREEN_DOWN")
        self.assertEqual(Worker.started, [])

    def test_every_tool_call_records_its_session_for_its_thread_only(self):
        seen = {}

        @self.m.srv.tool("in_sight_probe", "probe", {"type": "object"})
        def probe(args, ctx):
            seen["in"] = self.m.CALLER.session
            return {}
        tool = self.m.srv.tools["in_sight_probe"]
        tool.handler({}, Ctx("ses_probe0000001"))
        self.assertEqual((seen["in"], getattr(self.m.CALLER, "session", None)), ("ses_probe0000001", None))
        other = []
        t = threading.Thread(target=lambda: other.append(getattr(self.m.CALLER, "session", "unset")))
        t.start(); t.join()
        self.assertEqual(other, ["unset"])

    def test_only_the_kernels_tests_keep_headless(self):
        with mock.patch.dict(os.environ, {"OPENCODE_GIMP_TEST_HEADLESS": "1"}):
            m = load()
        self.assertEqual(m.gui_mode(None), "headless")
        self.assertEqual(m.gui_mode("headless"), "headless")
        self.assertFalse(self.m.TEST_HEADLESS)

    def test_the_gui_host_gets_the_session(self):
        sys.path.insert(0, str(GIMP))
        sys.path.insert(0, str(ROOT))
        spec = importlib.util.spec_from_file_location("gimp_host_in_sight", GIMP / "gimp_host.py")
        host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(host)
        w = host.GimpWorker(Path(tempfile.mkdtemp()), "x", ["/tmp"], gui=True, geometry=(800, 600, 1.0))
        self.assertNotIn("OPENCODE_SESSION_ID", w._env())
        w.caller_session = "ses_caller000001"
        self.assertEqual(w._env()["OPENCODE_SESSION_ID"], "ses_caller000001")

    def test_the_window_says_whose_it_is_and_why_it_did_not_open(self):
        """2026-12-23: the window server carries nothing of the application's environment, so the side panel read nobody from it;
        and a window that was ended by something else came back as the capability's own failure, three of which replaced it."""
        sys.path.insert(0, str(ROOT))
        from capkit import gui, units
        from capkit.mcp_stdio import ToolError
        d = Path(tempfile.mkdtemp())
        g = gui.GuiSession(d, "gimp", "x")

        def start(*a, **k):
            (d / "not-started.json").write_text('{"why": "its window server was ended by SIGKILL"}')
        with mock.patch.object(units, "start", start), mock.patch.object(units, "state", return_value={"active": "failed"}):
            with self.assertRaises(ToolError) as caught:
                g.start(["/usr/bin/true"], title="GIMP · x", width=800, height=600, scale=1.0, env={"OPENCODE_SESSION_ID": "ses_caller000001"})
        self.assertEqual((caught.exception.code, caught.exception.fault), ("WINDOW_NOT_OPENED", "state"))
        self.assertIn("SIGKILL", caught.exception.message)
        self.assertEqual(gui.read_json(d / "card.json")["session"], "ses_caller000001")


if __name__ == "__main__":
    unittest.main()
