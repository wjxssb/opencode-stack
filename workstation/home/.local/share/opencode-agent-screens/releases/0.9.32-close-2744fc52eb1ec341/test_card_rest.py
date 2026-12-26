"""What the user opened and nobody has looked at for long ends by itself, unless something would be lost (card_rest.py). The
rules on cards of the test's own; pages and programs on real X servers: run those with ./sealed.sh."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import card_rest  # noqa: E402
import panel_open  # noqa: E402
from testkit import CHROME, sealed_only  # noqa: E402
from test_cards_host import WithLab  # noqa: E402

A, B = "ses_aaaaaaaaaaaa", "ses_bbbbbbbbbbbb"


def card(ident="panel-1", **more):
    return N(**{"id": ident, "kind": "web", "owner": "user", "session": A, "url": "http://x/page", "url_from": "browser", "dir": None,
                "opener": None, "info": {}, "step": None, "pid": None, "holder": {"who": "user", "state": "user"}, **more})


class Rules(unittest.TestCase):
    def setUp(self):
        self.deck = N(cards={}, lock=threading.RLock(), done={})
        self.about = mock.Mock()
        self.about.filled.return_value = {"texts": [], "secret": False, "ticked": False}
        self.path = Path(tempfile.mkdtemp()) / "rested.json"
        self.rest = card_rest.Rest(self.deck, mock.Mock(), mock.Mock(), self.about, self.path)

    def why(self, one, done=None):
        if done is not None:
            self.deck.done[one.id] = done
        return self.rest.holds(one, self.rest.looked.get(one.id, 10.0))

    def test_what_nobody_touched_has_nothing_to_lose_and_is_not_even_asked(self):
        self.assertIsNone(self.why(card(), set()))
        self.about.filled.assert_not_called()

    def test_a_page_with_something_in_a_field_stays_unless_its_address_has_it(self):
        self.about.filled.return_value = {"texts": ["dear all"], "secret": False, "ticked": False}
        self.assertIn("written", self.why(card(), {"typed"}))
        self.assertIsNone(self.why(card(), {"pressed"}))                        # it was there before anybody typed
        self.about.filled.return_value["texts"] = ["牛肉 面"]
        self.assertIsNone(self.why(card(url="http://x/find?q=%E7%89%9B%E8%82%89+%E9%9D%A2"), {"typed"}))
        self.about.filled.return_value.update(texts=[], secret=True)
        self.assertIn("written", self.why(card(), {"typed"}))

    def test_a_page_with_a_ticked_box_stays_once_somebody_pressed_in_it(self):
        self.about.filled.return_value["ticked"] = True
        self.assertIsNone(self.why(card(), {"typed"}))
        self.assertIn("ticked", self.why(card(), {"pressed"}))

    def test_a_page_that_does_not_say_and_one_nobody_can_open_again_stay(self):
        self.about.filled.return_value = None
        self.assertIn("does not say", self.why(card(), {"typed"}))
        self.assertIn("does not say", self.why(card("panel-2")))                # from before this feed: nobody knows what was done
        self.assertIn("nobody knows", self.why(card(url=None), set()))
        self.assertIn("nobody knows", self.why(card(url="blob:http://x/1"), set()))
        self.assertIn("nobody knows", self.why(card(url_from="asked"), set()))

    def test_what_an_agent_has_or_waits_in_or_did_unseen_stays(self):
        self.assertIn("agent", self.why(card(holder={"who": "agent", "state": "agent"}), set()))
        self.assertIn("agent", self.why(card(holder={"who": "user", "state": "waiting"}), set()))
        self.rest.used["panel-1"] = 20.0
        self.assertIn("not seen", self.why(card(), set()))
        self.rest.looked["panel-1"] = 30.0
        self.assertIsNone(self.why(card(), set()))

    def test_a_window_of_the_desktop_that_is_only_shown_here_goes_back_to_it(self):
        self.assertIsNone(self.why(card(kind="app", info={"mirror": True})))

    def test_a_program_that_works_stays_and_one_that_does_not_goes(self):
        import cards
        for line, works in (("while True: pass", True), ("import time; time.sleep(60)", False)):
            with self.subTest(line=line):
                proc = subprocess.Popen([sys.executable, "-c", line])
                self.addCleanup(proc.kill)
                folder = Path(tempfile.mkdtemp())
                (folder / "host.json").write_text(json.dumps({"pid": proc.pid, "start": cards.process_start(proc.pid)}))
                one = card(f"panel-{proc.pid}", kind="app", dir=str(folder))
                self.assertTrue(self.why(one))                      # not known yet
                time.sleep(0.6)
                self.assertEqual(bool(self.why(one)), works)
                proc.kill()

    def test_a_window_that_went_while_nobody_looked_is_told_also_after_a_restart(self):
        now = time.monotonic()
        self.rest.looked.update({"panel-1": now - 600, "panel-2": now, "panel-3": now - 600, "win-1": now - 600})
        for one in (card("panel-1"), card("panel-2"), card("panel-3", opener="panel-1"), card("win-1", owner="agent")):
            self.rest.gone(one)
        self.assertEqual(self.rest.listed(), ["panel-1"])           # not one somebody closed, a sign-in that is done, an agent's
        self.assertEqual(card_rest.Rest(self.deck, None, None, None, self.path).listed(), ["panel-1"])

    def test_one_that_asks_first_stays_and_is_left_alone_as_long_again(self):
        one = card(kind="app", dir=tempfile.mkdtemp())
        (Path(one.dir) / "closing").touch()
        opener = self.rest.opener
        opener.close.return_value, opener.until_gone.return_value = {"ok": True, "closed": False, "asks": True}, False
        opener.unanswered = {}
        self.rest.looked[one.id] = 10.0
        self.rest.end(one, 10.0)
        self.assertEqual(self.rest.listed(), [])
        self.assertFalse((Path(one.dir) / "closing").exists())
        self.assertEqual(self.rest.inputs.keyboard.call_args.args[0]["key"], "Escape")
        self.assertGreater(self.rest.looked[one.id], 10.0)


FORM = """<!doctype html><meta charset=utf8><title>%s</title><body style='margin:0;font:20px sans-serif'>
<textarea id=t style='position:absolute;left:0;top:0;width:600px;height:200px'>%s</textarea><p style='margin-top:260px'>words"""


class Closed(unittest.TestCase):
    """A closed panel ends what it held (2026-12-26). The clock is the test's."""

    def setUp(self):
        self.now = 1000.0
        for at in ("card_rest.time.monotonic",):
            patched = mock.patch(at, lambda: self.now)
            patched.start()
            self.addCleanup(patched.stop)
        self.panels, self.turns = panel_open.Panels(lambda: self.now), panel_open.Turns(lambda: self.now)
        self.deck = N(cards={}, lock=threading.RLock(), done={}, download_list=[])
        self.about = mock.Mock()
        self.about.filled.return_value = {"texts": [], "secret": False, "ticked": False}
        self.opener = mock.Mock(unanswered={})
        self.opener.close.side_effect = lambda request: self.deck.cards.pop(request["card"]) and {"ok": True, "closed": True}
        self.rest = card_rest.Rest(self.deck, self.opener, mock.Mock(), self.about, None, self.panels, self.turns)
        self.rest.browser = mock.Mock()
        self.poll = None

    def panel(self, shown, present=(), panel=None):
        self.panels.end(1)
        if shown is not None:
            self.panels.begin(1, shown, present, panel)

    def cards(self, *those):
        self.deck.cards.update({c.id: c for c in those})

    def after(self, seconds):
        """What is still there then; the turns are told of all the while, as the plugin does."""
        until = self.now + seconds
        while self.now < until:
            self.now += 2.0
            if self.turns.known():
                self.turns.say("1", self.running)
            self.rest.look()
        return set(self.deck.cards)

    def turn(self, *running):
        self.running = running
        self.turns.say("1", running)

    def test_a_closed_panel_ends_the_users_and_the_agents_and_an_open_one_nothing(self):
        self.turn()
        self.cards(card("panel-1"), card("panel-2", kind="app"), card("web-1", owner="agent", holder={"who": "agent", "state": "agent"}),
                   card("panel-3", session=B))
        self.panel([A], [A])
        self.assertEqual(len(self.after(4000)), 3)              # B was turned away from long ago
        self.panel([], [A])
        self.assertEqual(len(self.after(8)), 3)                 # out of the way for a moment
        self.assertEqual(self.after(12), set())
        self.assertEqual(self.rest.listed(), ["panel-1", "panel-2", "panel-3", "web-1"])     # their tabs stay

    def test_the_home_screens_panel_ends_what_it_held_too(self):
        self.turn()
        self.cards(card("panel-1", session=None), card("panel-2", session=None, kind="app"), card("panel-3", session=None))
        self.panel([], [], {"open": True, "cards": ["panel-1", "panel-2"]})
        self.assertEqual(len(self.after(4000)), 3)
        self.panel([], [], {"open": False, "cards": ["panel-1", "panel-2"]})
        self.assertEqual(self.after(20), {"panel-3"})           # it is in no panel that was closed
        self.cards(card("panel-1", session=None))
        self.panel([A], [A], {"open": True, "cards": ["panel-1"]})      # taken along into a conversation, and closed there
        self.after(4)
        self.turn(A)
        self.panel([], [A], {"open": False, "cards": ["panel-1"]})
        self.assertIn("panel-1", self.after(100))               # its agent works
        self.turn()
        self.assertNotIn("panel-1", self.after(20))

    def test_a_page_of_opencode_in_front_of_the_panel_does_not_close_it(self):
        self.turn()
        self.cards(card("panel-1"))
        self.panel([A], [A], {"open": True, "cards": ["panel-1"]})
        self.after(4)
        self.panel([], [A], {"open": True, "cards": ["panel-1"]})
        self.assertEqual(self.after(600), {"panel-1"})

    def test_never_an_agents_window_of_nobody_knows_which_conversation_while_an_agent_works(self):
        self.turn(B)
        self.cards(card("app-1", kind="app", owner="agent", session=None), card("panel-1", session=None))
        self.panel([], [], {"open": False, "cards": ["app-1", "panel-1"]})
        self.assertEqual(self.after(1000), {"app-1"})
        self.turn()
        self.assertEqual(self.after(card_rest.UNSEEN + 20), set())

    def test_never_under_an_agent_that_works_only_once_its_turn_is_over(self):
        self.turn(B)
        self.cards(card("web-1", owner="agent"), card("panel-1"))
        self.panel([A, B], [A, B])                              # B works for A
        self.after(4)
        self.panel([], [A, B])
        self.assertEqual(len(self.after(4000)), 2)
        self.turn()
        self.assertEqual(self.after(16), set())

    def test_what_an_agent_did_unseen_is_left_a_while(self):
        self.turn(A)
        self.panel([], [A])
        self.cards(card("web-1", owner="agent"))
        self.after(60)
        self.turn()
        self.assertEqual(len(self.after(card_rest.UNSEEN - 10)), 1)
        self.assertEqual(self.after(20), set())

    def test_a_panel_opened_again_in_time_keeps_everything(self):
        self.turn()
        self.cards(card("panel-1"))
        self.panel([A], [A])
        self.after(4)
        self.panel([], [A])
        self.after(8)
        self.panel([A], [A])
        self.assertEqual(self.after(600), {"panel-1"})

    def test_opencode_that_starts_anew_finds_its_windows_and_one_that_is_gone_does_not(self):
        self.turn()
        self.cards(card("panel-1"))
        self.panel([A], [A])
        self.after(4)
        self.panel(None)
        self.assertEqual(self.after(card_rest.GONE - 10), {"panel-1"})
        self.assertEqual(self.after(30), set())

    def test_something_written_a_render_and_a_program_that_asks_stay(self):
        self.turn()
        self.about.filled.return_value["texts"] = ["dear all"]
        self.cards(card("panel-1"), card("blender-1", kind="app", owner="agent", info={"kind": "blender"}))
        self.panel([A], [A])
        self.after(4)
        self.panel([], [A])
        with mock.patch("card_rest.blender_card.running_work", return_value=[("job-1", 1, None)]):
            self.assertEqual(self.after(400), {"panel-1", "blender-1"})
        self.assertLess(self.about.filled.call_count, 10)       # it is not asked at every look
        self.assertEqual(self.after(70), {"panel-1"})
        self.opener.close.side_effect = lambda request: {"ok": True, "closed": False, "asks": True}
        self.opener.until_gone.return_value = False
        self.about.filled.return_value["texts"] = []
        self.opener.close.reset_mock()
        self.assertEqual(self.after(1000), {"panel-1"})
        self.opener.close.assert_called_once()                  # one that asks first is not asked again and again

    def test_an_agent_whose_turns_nobody_tells_of_is_not_disturbed_in_the_middle(self):
        step = {"text": "x", "at": time.time()}
        self.cards(card("web-1", owner="agent", step=step))
        self.panel([A], [A])
        self.after(4)
        self.panel([], [A])
        with mock.patch("card_rest.time.time", lambda: step["at"] + self.now - 1000.0):
            self.assertEqual(self.after(card_rest.SILENT - 10), {"web-1"})
            self.assertEqual(self.after(card_rest.UNSEEN + 20), set())


class Browser(unittest.TestCase):
    """The agents' browser with nothing open in it ends; a program of the test's own stands for it."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        (self.state / "chrome").mkdir()
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={self.state}/chrome"])
        self.addCleanup(self.proc.kill)
        (self.state / "chrome/SingletonLock").symlink_to(f"host-{self.proc.pid}")
        (self.state / "browser-activity").touch()
        self.deck = N(cards={}, lock=threading.RLock(), download_list=[], refresh_for_close=lambda: True)
        self.turns = panel_open.Turns()
        self.turns.say("1", [])
        self.browser = card_rest.Browser(self.deck, self.turns, self.state)
        self.browser.EMPTY, self.browser.AT_WORK = 0.5, 60.0

    def looks(self, seconds=1.2):
        until = time.monotonic() + seconds
        while time.monotonic() < until and self.proc.poll() is None:
            self.browser.look()
            time.sleep(0.1)
        return self.proc.poll() is None

    def test_one_with_only_its_blank_window_ends(self):
        self.deck.cards["win-1"] = card("win-1", owner="agent", pid=self.proc.pid, url="chrome://newtab/")
        self.assertFalse(self.looks())
        self.browser.look()                                     # and nothing is left to end

    def test_one_with_a_page_a_download_or_an_agent_that_works_goes_on(self):
        self.deck.cards["web-1"] = card("web-1", owner="agent", pid=self.proc.pid, dir="/x", url="chrome://newtab/")
        self.assertTrue(self.looks())
        self.deck.cards.clear()
        self.deck.download_list = [{"state": "downloading"}]
        self.assertTrue(self.looks())
        self.deck.download_list = []
        self.turns.say("1", [A])
        self.assertTrue(self.looks())
        self.turns.say("1", [])
        self.assertFalse(self.looks())

    def test_another_browser_is_never_meant(self):
        (self.state / "chrome/SingletonLock").unlink()
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={self.state}/chrome-user"])
        self.addCleanup(other.kill)
        (self.state / "chrome/SingletonLock").symlink_to(f"host-{other.pid}")
        self.looks()
        self.assertIsNone(other.poll())


@sealed_only
@unittest.skipUnless(os.path.isfile(CHROME), "needs Chrome")
class Windows(WithLab):
    OPTIONS = {"accessible": True, "env": {"OPENCODE_SCREEN_REST_SECONDS": "6"}}

    def listing(self, **more):
        return self.act(op="cards", **more)

    def watching(self, *sessions):
        """A side panel shows these conversations, until what this returns is called."""
        client, done = self.lab.client(), threading.Event()

        def ask():
            while not done.is_set():
                client.ask(op="cards", sessions=list(sessions))
                done.wait(1.0)
        thread = threading.Thread(target=ask, daemon=True)
        thread.start()

        def stop():
            done.set()
            thread.join(5)
        self.addCleanup(stop)
        return stop

    def page(self, path, **more):
        ident = self.act(op="open_web", url=self.lab.base + path, size=[700, 500], **more)["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=ident)
        return ident

    def app(self, *argv, **more):
        ident = self.act(op="open_app", argv=list(argv), size=[500, 300], **more)["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=ident, force=True)
        return ident

    def test_what_nobody_looks_at_ends_and_what_would_be_lost_does_not(self):
        self.lab.pages["/draft"] = FORM % ("a draft", "")
        self.lab.pages["/find?q=needle+two"] = FORM % ("found", "needle two")
        still = self.watching(A, B)
        window = lambda title, *more: [sys.executable, "-B", str(HERE / "testkit_window.py"), title, "228822",       # noqa: E731
                                       str(self.lab.tmp / f"{title}.log"), *more]
        read = self.page("/read", session=A)
        seen = self.page("/seen", session=B)
        draft = self.page("/draft", session=A)
        found = self.page("/find?q=needle+two", session=A)
        plain = self.app("xev", title="plain", session=A)
        asks = self.app(*window("asks", "--ask-first"), title="asks", session=A)
        busy = self.app("xterm", "-e", "sh", "-c", "while :; do :; done", title="busy", session=A)
        for ident, text in ((draft, "dear all"), (found, " ")):
            self.act(op="pointer", card=ident, x=300, y=120, action="click")
            self.act(op="text", card=ident, text=text)
        everything = {read, seen, draft, found, plain, asks, busy}
        self.assertLessEqual(everything, set(self.lab.cards()))
        self.assertNotIn("rested", self.listing())
        still()
        self.watching(B)                                            # the other conversation is shown all the time

        def gone():
            return everything - set(self.lab.cards())
        self.until(lambda: gone() == {read, found, plain}, 40, "what nobody would miss is gone")
        time.sleep(3.0)
        self.assertEqual(gone(), {read, found, plain})
        self.assertEqual(set(self.listing()["rested"]), {read, found, plain})
        # What it asked was taken back.
        self.lab.logs["asks"] = self.lab.tmp / "asks.log"
        self.until(lambda: self.lab.events("asks", "close"), 20, "it was asked to close")
        self.until(lambda: any(e["char"] == "\x1b" for e in self.lab.events("asks", "key")), 20, "Escape")

        # The draft is sent: nothing is left in it.
        self.act(op="key", card=draft, key="ctrl+a")
        self.act(op="key", card=draft, key="Delete")
        self.until(lambda: draft in gone(), 40, "the page whose draft was sent")
        # Closed by the user: it takes its tab along.
        self.act(op="close", card=seen)
        self.assertNotIn(seen, self.listing()["rested"])


@sealed_only
@unittest.skipUnless(os.path.isfile(CHROME), "needs Chrome")
class ClosedPanel(WithLab):
    """The panel is closed: what it held ends, processes and all, and the agents' browser with it (2026-12-26)."""
    OPTIONS = {"accessible": True, "env": {"OPENCODE_SCREEN_CLOSED_SECONDS": "3", "OPENCODE_SCREEN_BROWSER_SECONDS": "3",
                                           "OPENCODE_SCREEN_UNSEEN_SECONDS": "6"}}

    def panel(self, shown, present, running=(), panel=None):
        client, done = self.lab.client(), threading.Event()

        def ask():
            while not done.is_set():
                client.ask(op="cards", sessions=list(shown), present=list(present), **({"panel": panel} if panel else {}))
                client.ask(op="turns", **{"from": "1", "running": list(running)})
                done.wait(0.5)
        thread = threading.Thread(target=ask, daemon=True)
        thread.start()

        def stop():
            done.set()
            thread.join(5)
        self.addCleanup(stop)
        return stop

    def test_everything_of_a_closed_panel_ends_once_the_agent_is_done(self):
        env = {**self.lab.env, "OPENCODE_SESSION_ID": A}
        stop = self.panel([A], [A], running=[A])
        page = self.act(op="open_web", url=self.lab.base + "/read", size=[700, 500], session=A)["card"]
        mine = self.act(op="open_app", argv=["xev"], title="mine", size=[500, 300], session=A)["card"]
        other = self.act(op="open_app", argv=[sys.executable, "-B", str(HERE / "testkit_window.py"), "other", "228822",
                                              str(self.lab.tmp / "other.log")], title="other", size=[500, 300], session=B)["card"]
        self.addCleanup(self.lab.ask, op="close", card=other["id"], force=True)
        agents = subprocess.Popen(["xterm", "-T", "agents", "-e", "sleep", "600"], env=env)
        self.addCleanup(agents.kill)
        self.until(lambda: self.lab.titled("agents"), 10, "the agent's window")
        lock = self.lab.tmp / "browser/chrome/SingletonLock"
        chrome = int(os.readlink(lock).rsplit("-", 1)[1])
        (self.lab.tmp / "browser/browser-activity").touch()         # the browser agent leaves this at every call
        time.sleep(3)
        stop()
        stop = self.panel([], [A, B], running=[A])                  # closed, and the agent still works
        time.sleep(14)
        self.assertLessEqual({page["id"], mine["id"]}, set(self.lab.cards()))
        self.assertIsNone(agents.poll())
        stop()
        self.panel([], [A], running=[])                             # its turn is over
        self.until(lambda: not {page["id"], mine["id"]} & set(self.lab.cards()) and agents.poll() is not None, 40, "all of it ended")
        self.until(lambda: not Path(f"/proc/{chrome}").exists(), 40, "the browser ended")
        left = [p for p in Path("/proc").iterdir() if p.name.isdigit() and b"--user-data-dir=" in (p / "cmdline").read_bytes()]
        self.assertEqual(left, [])
        self.assertIn(other["id"], self.lab.cards())                # another conversation's is not touched
        self.assertLessEqual({page["id"], mine["id"]}, set(self.act(op="cards")["rested"]))      # their tabs stay
        # And it is there again for the next page.
        again = self.act(op="open_web", url=self.lab.base + "/again", size=[700, 500], session=A)["card"]
        self.until(lambda: again["id"] in self.lab.cards(), 20, "a page in a browser started anew")

    def test_what_was_opened_on_the_home_screen_ends_with_its_panel(self):
        page = self.act(op="open_web", url=self.lab.base + "/read", size=[700, 500])["card"]
        mine = self.act(op="open_app", argv=["xev"], title="mine", size=[500, 300])["card"]
        both = {page["id"], mine["id"]}
        stop = self.panel([], [], panel={"open": True, "cards": sorted(both)})
        time.sleep(12)
        self.assertLessEqual(both, set(self.lab.cards()))
        stop()
        self.panel([], [], panel={"open": False, "cards": sorted(both)})
        self.until(lambda: not both & set(self.lab.cards()), 30, "both ended")
        self.assertLessEqual(both, set(self.act(op="cards")["rested"]))


if __name__ == "__main__":
    unittest.main()
