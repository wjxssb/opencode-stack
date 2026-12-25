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
from testkit import CHROME, sealed_only  # noqa: E402
from test_cards_host import WithLab  # noqa: E402

A, B = "ses_aaaaaaaaaaaa", "ses_bbbbbbbbbbbb"


def card(ident="panel-1", **more):
    return N(**{"id": ident, "kind": "web", "owner": "user", "session": A, "url": "http://x/page", "url_from": "browser", "dir": None,
                "opener": None, "info": {}, "holder": {"who": "user", "state": "user"}, **more})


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


if __name__ == "__main__":
    unittest.main()
