"""Single windows of the agent screen on real X servers: pictures, stills, input, opening and closing, hand-over (2026-11-24,
OpenCode's side panel). A throwaway 1920x1080 screen with its window manager, the tiler and the feed; the client speaks the
protocol as the panel does. Run it with ./sealed.sh."""
import io, json, os, signal, subprocess, sys, threading, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import testkit  # noqa: E402
from testkit import CHROME, CHROME_LINE, Lab, process_of, sealed_only  # noqa: E402

RED, BLUE, GREEN = (0xCC, 0x22, 0x22), (0x22, 0x22, 0xCC), (0x22, 0x88, 0x22)


class WithLab(unittest.TestCase):
    OPTIONS = {}

    @classmethod
    def setUpClass(cls):
        cls.lab = Lab(**cls.OPTIONS)

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        assert not errors, errors

    def setUp(self):
        self.ended = []
        self.addCleanup(self.end)

    def tearDown(self):
        result = self._outcome.result                # how things lay when it failed
        if any(test is self for test, _ in [*result.failures, *result.errors]):
            print(f"--- {self.id()}\n{self.lab.errors()}\n{self.lab.scene()}", file=sys.stderr)

    def end(self):
        for proc in self.ended:
            proc.terminate()
            proc.wait(5)

    def window(self, title, colour, *more):
        proc = self.lab.window(title, "%02x%02x%02x" % colour, *more)
        self.ended.append(proc)
        return self.lab.titled(title)["id"]

    def until(self, check, seconds=8, what=""):
        return self.lab.until(check, seconds, what)

    def act(self, **request):
        answer = self.lab.ask(**request)
        self.assertTrue(answer["ok"], (request, answer))
        return answer

    def refused(self, answer, code):
        self.assertEqual((answer.get("ok"), answer.get("code")), (False, code), answer)
        self.assertTrue(answer["error"])
        return answer

    def shown(self):
        return self.lab.stage().get("selected")

    def on_stage(self, card):
        self.until(lambda: self.shown() == self.lab.card(card)["xid"], what=f"{card} on the stage")

    def rogue(self, what, amount, display=None):
        """A program that misbehaves on a screen (testkit_rogue.py), once it has begun."""
        said = self.lab.tmp / f"rogue-{what}-{time.time_ns()}"
        proc = self.lab.start([sys.executable, "-B", str(HERE / "testkit_rogue.py"), what, str(amount), str(said)],
                              env={"DISPLAY": display or self.lab.host})
        self.ended.append(proc)
        self.until(said.exists, what=f"the program that does {what}")
        return proc

    def feed_memory(self):
        """What the feed holds in memory, in megabytes."""
        text = Path(f"/proc/{process_of('screen_feed.py')}/status").read_text()
        return int(next(line for line in text.splitlines() if line.startswith("VmRSS:")).split()[1]) / 1024

    def quick(self, seconds, client=None, **request):
        """Asked and answered within `seconds`."""
        began = time.time()
        answer = (client or self.lab.main).ask(**request)[0]
        self.assertLess(time.time() - began, seconds, (request, answer))
        return answer


@sealed_only
class Pictures(WithLab):
    def test_a_covered_cards_picture_is_its_own_current_and_whole(self):
        red = self.window("red", RED)
        blue = self.window("blue", BLUE)
        self.on_stage(blue)
        for card, colour in ((red, RED), (blue, BLUE)):
            answer, image = self.lab.still(card)
            self.assertEqual((answer["width"], answer["height"], answer["scale"], answer["box"]),
                             (*answer["size"], 1, [0, 0, *answer["size"]]))
            self.assertEqual(image.getcolors(), [(image.width * image.height, colour)])           # nothing else in it
            self.assertEqual(image.tobytes(), self.lab.window_image(self.lab.card(card)["xid"]).tobytes())
        # It is current while it is covered: the window under the curtain draws, its picture shows it at once.
        xid = self.lab.card(red)["xid"]
        self.paint(xid, 0xABCDEF)
        answer, image = self.lab.still(red)
        self.assertEqual(image.getpixel((20, 20)), (0xAB, 0xCD, 0xEF))
        self.assertEqual(self.shown(), self.lab.card(blue)["xid"])                 # looking moves nothing
        # A live picture of the same: scaled when asked smaller, never enlarged; a still never is scaled.
        answer, data = self.lab.main.ask(op="card", card=red, max=[400, 400])
        self.assertEqual(max(answer["width"], answer["height"]), 400)
        self.assertAlmostEqual(answer["scale"], answer["width"] / answer["size"][0], places=3)
        answer, image = self.lab.picture(red)
        self.assertEqual((image.size, answer["scale"]), (tuple(answer["size"]), 1.0))

    def paint(self, xid, pixel):
        from Xlib import display
        d = display.Display(self.lab.host)
        try:
            w = d.create_resource_object("window", xid)
            gc = w.create_gc(foreground=pixel)
            w.fill_rectangle(gc, 0, 0, 200, 200)
            d.sync()
        finally:
            d.close()

    def test_a_still_is_lossless_whatever_the_window_shows(self):
        from PIL import Image
        noise = self.window("noise", GREEN)
        xid = self.lab.card(noise)["xid"]
        raw = os.urandom(160 * 120 * 4)
        from Xlib import X, display
        d = display.Display(self.lab.host)
        w = d.create_resource_object("window", xid)
        w.put_image(w.create_gc(), 30, 40, 160, 120, X.ZPixmap, 24, 0, raw)
        d.sync()
        self.addCleanup(d.close)
        expected = Image.frombytes("RGB", (160, 120), raw, "raw", "BGRX")
        for form in ("png", "raw"):
            answer, data = self.lab.main.ask(op="still", card=noise, format=form, box=[30, 40, 160, 120])
            image = Image.open(io.BytesIO(data)).convert("RGB") if form == "png" else Image.frombytes(
                "RGB", (answer["width"], answer["height"]), data)
            self.assertEqual((answer["box"], image.tobytes() == expected.tobytes()), ([30, 40, 160, 120], True), form)

    def test_two_cards_stream_at_once_each_its_own(self):
        red = self.window("stream-red", (0x40, 0, 0), "--tick")
        green = self.window("stream-green", (0, 0x40, 0), "--tick")
        seen = {}

        def stream(card):
            client, stamp, got = self.lab.client(), None, []
            end = time.time() + 3
            while time.time() < end:
                answer, image = self.lab.picture(card, client, since=stamp, wait=1.0)
                self.assertTrue(answer["ok"], answer)
                stamp = answer["stamp"]
                if image is not None:
                    got.append(image.getpixel((10, 10)))
            seen[card] = got
        threads = [threading.Thread(target=stream, args=(c,)) for c in (red, green)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for card, channel in ((red, 0), (green, 1)):
            self.assertGreater(len(set(seen[card])), 20, card)                        # it changes 20 times a second
            self.assertTrue(all(abs((p[channel] - p[1 - channel]) - 0x40) <= 12 for p in seen[card]), seen[card][:5])

    def test_a_card_that_does_not_change_sends_nothing_and_a_wait_ends_at_once_when_it_does(self):
        calm = self.window("calm", GREEN)
        client = self.lab.client()
        answer, _ = self.lab.picture(calm, client)
        for _ in range(3):                                                    # what was still being drawn
            answer, _ = self.lab.picture(calm, client, since=answer["stamp"], wait=0.3)
        started = time.time()
        idle, image = self.lab.picture(calm, client, since=answer["stamp"], wait=1.2)
        self.assertEqual((idle["changed"], image), (False, None))
        self.assertGreater(time.time() - started, 1.0)
        client.send(op="card", card=calm, max=[500, 500], since=idle["stamp"], wait=20)
        time.sleep(0.3)
        started = time.time()
        self.paint(self.lab.card(calm)["xid"], 0x123456)
        changed, data = client.take()
        self.assertTrue(changed["changed"] and data)
        self.assertLess(time.time() - started, 0.5)
        # Asked something else while it waits, it answers that at once.
        for _ in range(3):
            changed, _ = client.ask(op="card", card=calm, max=[500, 500], since=changed["stamp"], wait=0.3)
        client.send(op="card", card=calm, max=[500, 500], since=changed["stamp"], wait=20)
        time.sleep(0.3)
        started = time.time()
        client.send(op="cards")
        self.assertEqual(client.take()[0]["changed"], False)
        self.assertIn("cards", client.take()[0])
        self.assertLess(time.time() - started, 0.5)

    def test_a_menu_and_a_dialog_are_in_the_picture_and_take_clicks(self):
        self.window("under", BLUE)
        red = self.window("menus", RED)
        self.act(op="pointer", card=red, x=300, y=200, action="click", button=3)
        self.until(lambda: self.lab.still(red)[1].getpixel((350, 250)) == (0x22, 0xAA, 0x22), what="the menu in the picture")
        self.assertEqual(self.lab.ask(op="pointer", card=red, x=350, y=250, action="click")["ok"], True)
        self.until(lambda: [e for e in self.lab.events("menus", "press") if e["where"] == "menu"], what="the menu clicked")
        self.until(lambda: self.lab.still(red)[1].getpixel((350, 250)) != (0x22, 0xAA, 0x22), what="the menu is gone")
        self.act(op="pointer", card=red, x=500, y=300, action="click", button=2)
        dialog = (0xAA, 0x22, 0xAA)

        def spot():
            image = self.lab.still(red)[1]
            return next(((x, y) for y in range(0, image.height, 20) for x in range(0, image.width, 20)
                         if image.getpixel((x, y)) == dialog), None)
        x, y = self.until(spot, what="the dialog in the picture")
        time.sleep(0.3)
        x, y = spot()
        self.act(op="pointer", card=red, x=x + 5, y=y + 5, action="click")
        self.until(lambda: [e for e in self.lab.events("menus", "press") if e["where"] == "dialog"], what="the dialog clicked")
        # Put behind another window, its dialog goes with it, and is still in its picture only.
        blue = self.lab.titled("under")["id"]
        self.act(op="stage", card=blue)
        self.on_stage(blue)
        self.assertIsNotNone(spot())
        self.assertEqual(self.lab.still(blue)[1].getcolors(), [(self.lab.card(blue)["size"][0] * self.lab.card(blue)["size"][1], BLUE)])


@sealed_only
class Input(WithLab):
    def test_input_reaches_only_its_card_also_when_another_one_is_on_the_stage(self):
        red, blue = self.window("in-red", RED), self.window("in-blue", BLUE)
        self.on_stage(blue)
        log = lambda what=None: self.lab.events("in-red", what)                    # noqa: E731
        ask = lambda **k: self.assertEqual(self.lab.ask(card=red, **k)["ok"], True, k)    # noqa: E731
        ask(op="pointer", x=200, y=100, action="click")
        self.on_stage(red)
        press = self.until(lambda: log("press"), what="the press")[-1]
        self.assertEqual((press["x"], press["y"], press["button"], press["where"]), (200, 100, 1, "window"))
        # every button, with modifiers, twice
        ask(op="pointer", x=10, y=10, action="click", button=8)
        ask(op="pointer", x=30, y=30, action="click", clicks=2, modifiers=["ctrl", "shift"])
        self.until(lambda: len([e for e in log("press") if e["x"] == 30]) == 2, what="two presses")
        self.assertEqual({e["state"] & 5 for e in log("press") if e["x"] == 30}, {5})                  # Shift 1, Control 4
        self.assertIn(8, [e["button"] for e in log("press")])
        # press, move, release: a drag, and a move without a button (hover)
        ask(op="pointer", x=50, y=60, action="move")
        ask(op="pointer", x=50, y=60, action="down")
        for x in range(60, 160, 20):
            ask(op="pointer", x=x, y=60, action="move")
        ask(op="pointer", x=150, y=60, action="up")
        self.until(lambda: [e for e in log("release") if e["x"] == 150], what="the release")
        moves = [e for e in log("move") if e["y"] == 60]
        self.assertTrue(any(e["state"] & 0x100 and e["x"] == 100 for e in moves) and any(not e["state"] & 0x100 for e in moves))
        ask(op="pointer", x=10, y=200, action="drag", to=[[50, 220], [90, 240]])
        self.until(lambda: [e for e in log("release") if (e["x"], e["y"]) == (90, 240)], what="a drag in one request")
        # a drag that leaves the window stays in it
        ask(op="pointer", x=20, y=20, action="down")
        ask(op="pointer", x=-500, y=99999, action="move")
        ask(op="pointer", x=-500, y=99999, action="up")
        height = self.lab.card(red)["size"][1]
        self.until(lambda: [e for e in log("release") if (e["x"], e["y"]) == (0, height - 1)], what="held to the edge")
        # the wheel, all four ways
        for more, button, count in (({"amount": 3}, 5, 3), ({"amount": -2}, 4, 2), ({"dx": 2}, 7, 2), ({"dx": -1}, 6, 1)):
            before = len([e for e in log("press") if e["button"] == button])
            ask(op="pointer", x=100, y=100, action="scroll", **more)
            self.until(lambda: len([e for e in log("press") if e["button"] == button]) == before + count, what=f"wheel {more}")
        # fractions
        width, height = self.lab.card(red)["size"]
        ask(op="pointer", x=0.5, y=0.25, unit="fraction", action="click")
        self.until(lambda: [e for e in log("press") if (e["x"], e["y"]) == (width // 2, height // 4)], what="a place as a fraction")
        # keys: a chord, a press and a release, any script
        ask(op="key", key="ctrl+shift+Left")
        self.until(lambda: [e for e in log("key") if e["char"] == "Left" and e["state"] & 5 == 5], what="the chord")
        ask(op="key", key="a", action="press")
        self.until(lambda: log("key")[-1]["char"] == "a", what="a goes down")
        self.assertNotIn("a", [e["char"] for e in log("keyup")])
        ask(op="key", key="a", action="release")
        self.until(lambda: log("keyup")[-1]["char"] == "a", what="a comes up")
        since = len(log("key"))
        words = "Hello, 你好世界！ àéîõü € ß Ωж 🙂 ABC def ~!@#"
        ask(op="text", text=words)
        typed = lambda: "".join(e["char"] for e in log("key")[since:] if len(e["char"]) == 1)        # noqa: E731
        self.until(lambda: typed() == words, what="the text")
        # nothing of all this reached the other window
        self.assertEqual([e for e in self.lab.events("in-blue") if e["what"] in ("press", "release", "key", "keyup")], [])

    def test_clicks_that_go_to_two_cards_in_turn_do_not_wait_for_each_other(self):
        cards = [self.window(name, RED) for name in ("left", "right")]
        for card in cards:
            self.act(op="pointer", card=card, x=40, y=40, action="click")
        time.sleep(1.5)
        took = []
        for n in range(6):
            for title, card in zip(("left", "right"), cards):
                began = time.time()
                self.act(op="pointer", card=card, x=50 + n, y=50, action="click")
                took.append(time.time() - began)
                self.until(lambda: [e for e in self.lab.events(title, "press") if e["x"] == 50 + n], what="the press")
        self.assertLess(sorted(took)[len(took) // 2], 0.4, took)
        for title in ("left", "right"):
            self.assertEqual([e["x"] for e in self.lab.events(title, "press")], [40, *range(50, 56)])

    def test_text_with_more_characters_than_the_keyboard_has_room_for(self):
        card = self.window("long", RED)
        words = "".join(chr(0x4E00 + 7 * n) for n in range(400))
        self.act(op="text", card=card, text=words)
        typed = lambda: "".join(e["char"] for e in self.lab.events("long", "key") if len(e["char"]) == 1)       # noqa: E731
        self.until(lambda: len(typed()) >= len(words), 20, "all of it")
        self.assertEqual(typed(), words)

    def test_characters_that_an_earlier_feed_lent_keys_to_are_typed_beside_new_ones(self):
        from Xlib import display
        card = self.window("again", RED)
        self.act(op="text", card=card, text="你好")
        d = display.Display(self.lab.host)              # as an earlier feed leaves it: characters on keys of the pool
        self.addCleanup(d.close)
        for code, char in ((147, "春"), (150, "夏"), (151, "秋")):
            d.change_keyboard_mapping(code, [[0x01000000 + ord(char)] * 2])
        d.sync()
        time.sleep(0.3)
        words = "春你夏好秋" + "".join(chr(0x5E00 + 3 * n) for n in range(60)) + "秋夏春"
        self.act(op="text", card=card, text=words)
        typed = lambda: "".join(e["char"] for e in self.lab.events("again", "key") if len(e["char"]) == 1)       # noqa: E731
        self.until(lambda: len(typed()) >= len(words) + 2, 20, "all of it")
        self.assertEqual(typed(), "你好" + words)

    def test_where_something_else_lies_on_top_nothing_is_sent(self):
        card = self.window("below", RED)
        self.act(op="pointer", card=card, x=400, y=300, action="move")
        self.on_stage(card)
        time.sleep(1.2)                         # the stage has settled: nothing of it is raised any more
        box = self.lab.card(card)["box"]
        from Xlib import X, display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        other = d.screen().root.create_window(box[0] + 350, box[1] + 250, 120, 120, 0, d.screen().root_depth, X.InputOutput,
                                              X.CopyFromParent, background_pixel=0x00FF00, override_redirect=1)
        other.map()
        d.sync()
        time.sleep(0.4)
        before = len(self.lab.events("below", "press"))
        self.refused(self.lab.ask(op="pointer", card=card, x=400, y=300, action="click"), "COVERED")
        self.assertEqual(len(self.lab.events("below", "press")), before)
        self.assertNotIn((0, 255, 0), [c for _, c in self.lab.still(card)[1].getcolors(99)])      # nor is it in the picture
        self.act(op="pointer", card=card, x=100, y=100, action="click")
        other.destroy()
        d.sync()
        self.act(op="pointer", card=card, x=400, y=300, action="click")

    def test_what_makes_no_sense_is_refused_in_words_and_the_connection_stays(self):
        card = self.window("plain", RED)
        ask = self.lab.ask
        for code, request in (("NO_CARD", dict(op="pointer", card="nope", x=1, y=1)), ("NO_CARD", dict(op="card", card="nope")),
                              ("OUTSIDE", dict(op="pointer", card=card, x=99999, y=1, action="click")),
                              ("BAD_REQUEST", dict(op="pointer", card=card, action="click")),
                              ("BAD_REQUEST", dict(op="pointer", card=card, x=1, y=1, action="fly")),
                              ("BAD_REQUEST", dict(op="pointer", card=card, x=1, y=1, action="click", button=77)),
                              ("BAD_REQUEST", dict(op="pointer", card=card, x=1, y=1, action="click", modifiers=["hyper9"])),
                              ("BAD_REQUEST", dict(op="key", card=card, key="")), ("BAD_REQUEST", dict(op="key", card=card, key="nokey")),
                              ("BAD_REQUEST", dict(op="text", card=card, text="")), ("TOO_LONG", dict(op="text", card=card, text="x" * 30000)),
                              ("NO_STILL", dict(op="pointer", card=card, x=1, y=1, action="click", still="still-none")),
                              ("NOT_A_PAGE", dict(op="back", card=card)), ("NOT_A_PAGE", dict(op="url", card=card)),
                              ("NO_CONTROL", dict(op="control", card=card, mode="agent")),
                              ("BAD_REQUEST", dict(op="open_app")), ("NO_APP", dict(op="open_app", argv=["no-such-program"])),
                              ("NO_APP", dict(op="open_app", desktop_id="no.such.desktop")), ("BAD_URL", dict(op="open_web", url="javascript:alert(1)"))):
            self.refused(ask(**request), code)
        self.assertFalse(ask(op="cards", card=None, since="x", wait="y")["ok"])
        self.assertTrue(ask(op="hello")["ok"])

    def test_a_client_that_goes_away_lets_go_of_what_it_held(self):
        card = self.window("held", RED)
        client = self.lab.client()
        client.ask(op="pointer", card=card, x=100, y=100, action="down")
        client.ask(op="key", card=card, key="F7", action="press")
        self.until(lambda: self.lab.events("held", "press") and [e for e in self.lab.events("held", "key") if e["char"] == "F7"],
                   what="both down")
        self.assertEqual(self.lab.events("held", "release"), [])
        client.close()
        self.until(lambda: self.lab.events("held", "release") and [e for e in self.lab.events("held", "keyup") if e["char"] == "F7"],
                   what="both up")

    def test_a_key_that_nobody_lets_go_comes_up_and_a_button_comes_up_whatever_became_of_its_window(self):
        card = self.window("stuck", RED)
        client = self.lab.client()
        ask = lambda **k: client.ask(card=card, **k)[0]                             # noqa: E731
        self.assertTrue(ask(op="key", key="x", action="press")["ok"])
        self.until(lambda: self.lab.events("stuck", "key"), what="x goes down")
        time.sleep(1.5)
        self.assertTrue(ask(op="key", key="x", action="press")["ok"])              # it is held on: the terminal repeats it
        time.sleep(1.8)
        self.assertTrue(self.any_key_down())
        self.until(lambda: not self.any_key_down(), 4, "x comes up by itself")
        # Its window closes while a button is down in it: the button comes up with the next word about it, and whoever
        # else acts is not kept waiting by it.
        other = self.window("after", GREEN)
        self.assertTrue(ask(op="pointer", x=30, y=30, action="down")["ok"])
        self.assertTrue(self.mask() & 0x100)
        self.refused(self.lab.ask(op="pointer", card=other, x=30, y=30, action="click"), "BUSY")
        self.ended.pop(0).terminate()
        self.until(lambda: self.lab.card(card) is None, what="it closed")
        self.refused(ask(op="pointer", x=30, y=30, action="up"), "NO_CARD")
        self.assertFalse(self.mask() & 0x100)
        self.act(op="pointer", card=other, x=30, y=30, action="click")

    def mask(self):
        from Xlib import display
        d = display.Display(self.lab.host)
        try:
            return d.screen().root.query_pointer().mask
        finally:
            d.close()

    def any_key_down(self):
        from Xlib import display
        d = display.Display(self.lab.host)
        try:
            return any(d.query_keymap())
        finally:
            d.close()

    def test_a_button_comes_up_also_when_its_window_is_gone_with_the_press(self):
        # 2026-11-24, the review: a window that closes when it is pressed made "up" end in an X error; only a refusal let
        # the button go, so it stayed down for everybody.
        for n in range(4):
            card = self.window(f"closes{n}", GREEN, "--close-on-press")
            client = self.lab.client()
            for action in ("down", "up") if n % 2 else ("down", "move", "up"):
                client.send(op="pointer", card=card, x=40, y=40, action=action)
            answers = [client.take()[0] for _ in range(2 if n % 2 else 3)]
            self.until(lambda: not self.mask() & 0x1F00, 3, f"the button is up again: {answers}")
            self.assertTrue(self.lab.ask(op="hello")["ok"])

    def test_a_drag_on_a_frozen_picture_ends_where_it_was_asked_to(self):
        # 2026-11-24, the review: asked to end at 0.7/0.7 of a still, the button was let go at pixel 0, 0.
        card = self.window("dragged", RED, "--steady")
        still = self.lab.still(card)[0]
        width, height = still["size"]
        self.act(op="pointer", card=card, still=still["still"], unit="fraction", x=0.2, y=0.2, action="drag",
                 to=[[0.5, 0.4], [0.7, 0.7]])
        end = self.until(lambda: self.lab.events("dragged", "release"), what="let go")[-1]
        self.assertEqual((end["x"], end["y"]), (int(0.7 * width), int(0.7 * height)))
        self.assertIn((int(0.5 * width), int(0.4 * height)), [(e["x"], e["y"]) for e in self.lab.events("dragged", "move")])

    def test_a_drag_whose_end_changes_when_the_button_goes_down_is_called_off_and_let_go_where_it_began(self):
        # Codex review screens1 (2026-12-18), P0: both ends were looked at before the press and then forgotten; what the press
        # did to the window was never seen, and the button came up on the end whatever lay there by then. This window
        # changes its colour with every press: what the still shows at the end is not there any more when it is let go.
        card = self.window("pressed", RED)
        still = self.lab.still(card)[0]
        width, height = still["size"]
        answer = self.lab.ask(op="pointer", card=card, still=still["still"], unit="fraction", x=0.2, y=0.2, action="drag",
                              to=[[0.5, 0.4], [0.7, 0.7]])
        self.refused(answer, "CHANGED")
        releases = self.until(lambda: self.lab.events("pressed", "release"), what="let go")
        self.assertEqual([(e["x"], e["y"]) for e in releases], [(int(0.2 * width), int(0.2 * height))])
        self.assertEqual(len(self.lab.events("pressed", "press")), 1)
        # Nothing else was sent to call it off (an Escape may close a dialog instead: Codex review screens2, 9), and it is
        # not said that nothing was dropped: the window looks otherwise than the still at both ends since the press.
        self.assertEqual(self.lab.events("pressed", "key"), [])
        self.assertIn("dropped", answer)
        self.assertIsNone(answer["dropped"], answer)

    def test_numbers_and_lists_that_make_no_sense_are_refused_and_the_connection_stays(self):
        # 2026-11-24, the review: IndexError and OverflowError were not expected: the client lost its connection.
        card = self.window("numbers", RED)
        client = self.lab.client()

        def raw(line):
            client.file.write(line.encode() + b"\n")
            client.file.flush()
            return client.take()[0]
        for line in ('{"op":"card","card":"%s","quality":1e999}', '{"op":"card","card":"%s","max":[1e999,5]}',
                     '{"op":"frame","max":[1e999,5]}', '{"op":"frame","quality":1e999}', '{"op":"still","card":"%s","box":[]}',
                     '{"op":"still","card":"%s","box":[1,2,1e999,4]}', '{"op":"pointer","card":"%s","x":1,"y":1,"button":1e999}',
                     '{"op":"pointer","card":"%s","x":1e999,"y":1,"action":"click"}', '{"op":"pointer","card":"%s","x":NaN,"y":1}',
                     '{"op":"pointer","card":"%s","x":1,"y":1,"action":"click","clicks":1e999}',
                     '{"op":"pointer","card":"%s","x":1,"y":1,"action":"click","modifiers":5}',
                     '{"op":"key","card":"%s","key":"a","modifiers":{"ctrl":1}}', '{"op":"words","card":"%s","box":[1,2]}',
                     '{"op":"elements","card":"%s","box":"here"}', '{"op":"at","card":"%s","x":1,"y":1,"seconds":"long"}',
                     '{"op":"pointer","x":1e999,"y":1,"action":"move"}', '{"op":"pointer","x":1,"y":1,"button":1e999}',
                     '{"op":' + "[" * 20000 + "]" * 20000 + "}", '[1, 2]', '{"op":"cards","wait":1e999,"since":[]}'):
            answer = raw(line % card if "%s" in line else line)
            self.assertEqual((answer.get("ok"), bool(answer.get("error")) or "cards" in answer or "changed" in answer),
                             (answer.get("ok"), True), (line[:80], answer))
            self.assertFalse(answer["ok"] and "cards" not in answer and "changed" not in answer, (line[:80], answer))
        began = time.time()                     # however long it is asked to wait for what a program says: not for ever
        answer = raw('{"op":"at","card":"%s","x":1,"y":1,"seconds":1e10}' % card)
        self.assertLess(time.time() - began, 10)
        self.assertTrue(self.quick(1.0, client, op="hello")["ok"])
        self.assertEqual(self.lab.events("numbers", "press"), [])

    def test_the_old_commands_work_beside_the_new_ones(self):
        card = self.window("old", RED)
        self.act(op="stage", card=card)
        self.on_stage(card)
        time.sleep(1.0)
        client = self.lab.client()
        self.assertEqual(client.ask(op="hello")[0], {"ok": True, "version": 1, "screen": [1920, 1080], "cards": 1})
        frame, data = client.ask(op="frame", max=[960, 960])
        self.assertEqual((frame["width"], frame["height"], frame["screen"], data[:2]), (960, 540, [1920, 1080], b"\xff\xd8"))
        box = self.lab.card(card)["box"]
        self.assertEqual(client.ask(op="pointer", x=box[0] + 77, y=box[1] + 66, action="click")[0], {"ok": True})
        self.until(lambda: [e for e in self.lab.events("old", "press") if (e["x"], e["y"]) == (77, 66)],
                   what=f"an old click at {box}: {self.lab.events('old')[-4:]} {self.lab.cards()}")
        self.assertEqual(client.ask(op="text", text="hi")[0], {"ok": True})
        self.assertEqual(client.ask(op="key", key="Return")[0], {"ok": True})
        self.until(lambda: [e["char"] for e in self.lab.events("old", "key") if len(e["char"]) == 1][-3:] == ["h", "i", "\r"],
                   what="old typing")
        self.assertEqual(client.ask(op="state")[0]["stage"]["selected"], self.lab.card(card)["xid"])
        self.assertEqual(client.ask(op="nope")[0], {"ok": False, "error": "ValueError: unknown op 'nope'"})


@sealed_only
class Windows(WithLab):
    def test_the_list_waits_for_what_changes(self):
        lists, stamp = [], None
        client = self.lab.client()

        def follow():
            nonlocal stamp
            while True:
                try:
                    answer, _ = client.ask(op="cards", since=stamp, wait=5)
                except (ConnectionError, ValueError, OSError):
                    return
                stamp = answer["stamp"]
                if answer["changed"]:
                    lists.append((time.time(), {c["title"]: c for c in answer["cards"]}))
        threading.Thread(target=follow, daemon=True).start()
        latest = lambda: lists[-1][1]                                             # noqa: E731
        self.until(lambda: lists, what="the first list")
        card = self.window("listed", RED)
        self.until(lambda: "listed" in latest(), what="it appears")
        c = latest()["listed"]
        self.assertEqual((c["kind"], c["source"], c["owner"], c["holder"]["state"], c["acting"]), ("app", "window", "agent", "free", False))
        # its title
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        w = d.create_resource_object("window", c["xid"])
        w.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, "另一个名字".encode())
        d.sync()
        renamed = time.time()
        self.until(lambda: "另一个名字" in latest(), what="its new title")
        self.assertLess(lists[-1][0] - renamed, 1.0)
        # a card with a control directory: who holds it, and that its agent acts
        folder = self.control("lease-aaaa0001", "ses_abc")
        self.tag(w, d, "lease-aaaa0001", folder)
        self.until(lambda: latest()["另一个名字"]["holder"]["state"] == "agent", what="an agent holds it")
        c = latest()["另一个名字"]
        self.assertEqual((c["id"], c["holder"]["session"], c["kind"], c["acting"]), ("lease-aaaa0001", "ses_abc", "web", False))
        (folder / "activity.json").write_text(json.dumps({"op": "点击「登录」", "ts": time.time()}))
        self.until(lambda: latest()["另一个名字"]["acting"], what="it acts")
        self.assertEqual(latest()["另一个名字"]["step"]["text"], "点击「登录」")
        began = time.time()
        self.until(lambda: not latest()["另一个名字"]["acting"], 8, "it stops acting")
        self.assertTrue(2.5 < time.time() - began < 6)
        (folder / "control.json").write_text(json.dumps({"mode": "human", "by": "agent", "reason": "请扫码", "ts": time.time(), "epoch": 1}))
        self.until(lambda: latest()["另一个名字"]["holder"]["state"] == "waiting", what="the agent waits for the user")
        self.assertEqual(latest()["另一个名字"]["holder"]["reason"], "请扫码")
        # and gone
        self.end()
        self.until(lambda: "另一个名字" not in latest(), what="it closed")
        client.sock.shutdown(2)

    def control(self, ident, session, mode="agent"):
        folder = Path(self.lab.tmp) / ident
        folder.mkdir(mode=0o700, exist_ok=True)
        (folder / "control.json").write_text(json.dumps({"mode": mode, "by": "start", "ts": time.time(), "epoch": 0}))
        (folder / "card.json").write_text(json.dumps({"card": ident, "kind": "chrome", "owner": f"lease:{ident}", "session": session,
                                                      "title": "Chrome · test"}))
        return folder

    def tag(self, w, d, ident, folder):
        for name, value in (("_OPENCODE_CONTROL_DIR", str(folder)), ("_OPENCODE_CARD", ident)):
            w.change_property(d.intern_atom(name), d.intern_atom("UTF8_STRING"), 8, value.encode())
        d.sync()

    def test_an_agents_window_is_never_resized_closed_only_by_the_user_and_takes_the_users_hand_only_when_they_hold_it(self):
        card = self.window("agents", RED)
        self.window("beside", BLUE)
        self.refused(self.lab.ask(op="resize", card=card, width=700, height=500), "NOT_YOURS")
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        xid = self.lab.card(card)["xid"]
        folder = self.control("lease-aaaa0002", "ses_abc")
        # Tagging can install the bar before the next request reaches the host.
        plain = self.lab.card(card)["size"]
        self.tag(d.create_resource_object("window", xid), d, "lease-aaaa0002", folder)
        card = self.until(lambda: next((c["id"] for c in self.lab.cards().values() if c["id"] == "lease-aaaa0002"), None), what="tagged")
        self.until(lambda: [e for e in self.lab.told("bar_started") if e["card"] == card], what="its bar")
        self.until(lambda: self.lab.card(card)["size"] != plain, what="laid out under its bar")      # (its head is the bar now)
        self.refused(self.lab.ask(op="resize", card=card, width=700, height=500), "NOT_YOURS")
        self.refused(self.lab.ask(op="resize", card=card, manual=True, width=700, height=500), "AGENT_HOLDS")
        size = self.lab.card(card)["size"]
        presses = len(self.lab.events("agents", "press"))
        for request in (dict(op="pointer", x=50, y=50, action="click"), dict(op="text", text="x"), dict(op="key", key="Return")):
            answer = self.refused(self.lab.ask(card=card, **request), "AGENT_HOLDS")
            self.assertEqual((answer["holder"]["who"], answer["acting"]), ("agent", False))
        self.assertIn("ts", json.loads((folder / "hint.json").read_text()))            # its bar points at 「我来操作」
        self.refused(self.lab.ask(op="pointer", card=card, x=50, y=50, action="click", by="agent"), "NOT_YOURS")
        self.assertEqual(len(self.lab.events("agents", "press")), presses)
        # The user takes it over: their hand goes in. They hand it back: it does not, also through the shield.
        self.assertEqual(self.lab.ask(op="take_over", card=card, reason="我来")["card"]["holder"]["who"], "user")
        self.refused(self.lab.ask(op="resize", card=card, by="agent", manual=True, width=700, height=500), "NOT_YOURS")
        self.assertTrue(self.lab.ask(op="resize", card=card, manual=True, width=700, height=500)["ok"])
        self.assertTrue(self.lab.ask(op="resize", card=card, manual=True, width=size[0], height=size[1])["ok"])
        self.act(op="pointer", card=card, x=51, y=52, action="click")
        self.until(lambda: [e for e in self.lab.events("agents", "press") if (e["x"], e["y"]) == (51, 52)], what="the user's click")
        self.act(op="hand_over", card=card, session="ses_abc", note="好了")
        state = json.loads((folder / "control.json").read_text())
        self.assertEqual((state["mode"], state["by"], state["note"], state["outcome"]), ("agent", "human-panel", "好了", "done"))
        self.refused(self.lab.ask(op="pointer", card=card, x=51, y=52, action="click"), "AGENT_HOLDS")
        # Nor does any of it close or resize the agent's window
        self.assertEqual(self.lab.card(card)["size"], size)
        self.assertIsNone(next(p for p in self.ended[:1]).poll())
        # The user closes it (2026-11-30: "侧栏关闭就是关闭"): it closes.
        answer = self.lab.ask(op="close", card=card)
        self.assertEqual((answer["ok"], answer["closed"]), (True, True), answer)
        self.until(lambda: card not in self.lab.cards(), what="the agent's window closed")

    def test_a_window_that_calls_itself_like_one_of_ours_is_a_window_like_any_other(self):
        # 2026-11-24, the review: a page titled "控制 · …" counted as a control bar: the user's tab vanished, its directory
        # was removed after eleven seconds, and when the title changed it came back as an agent's.
        from agent_screens import CURTAIN_TITLE, PANEL_TITLE
        for n, title in enumerate(("控制 · 我的银行", PANEL_TITLE, CURTAIN_TITLE)):
            card = self.window(title, GREEN)
            self.assertEqual(self.lab.card(card)["window_title"], title)
            self.act(op="pointer", card=card, x=30 + n, y=30, action="click")
            self.until(lambda: [e for e in self.lab.events(title, "press") if e["x"] == 30 + n], what=f"a click in {title}")
        # one of the user's own (known by how it was opened) that gives itself such a title stays theirs
        mine = self.lab.window("page of mine", "777777", "--class=Google-chrome", "--startup=opencode-panel-0badc0de_TIME7",
                               wait=False)
        self.ended.append(mine)
        self.until(lambda: (self.lab.card("panel-0badc0de") or {}).get("owner") == "user", what="the user's own")
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        w = d.create_resource_object("window", self.lab.card("panel-0badc0de")["xid"])
        w.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, "控制 · 银行".encode())
        d.sync()
        self.until(lambda: self.lab.card("panel-0badc0de")["window_title"] == "控制 · 银行", what="its new title")
        time.sleep(12.5)
        card = self.lab.card("panel-0badc0de")
        self.assertEqual((card["owner"], card["holder"]["who"]), ("user", "user"))
        self.assertTrue((Path(self.lab.tmp) / "cards" / "panel-0badc0de" / "control.json").exists())
        self.assertEqual(len([e for e in self.lab.told("bar_started") if e["card"] == "panel-0badc0de"]), 1)

    def test_a_page_window_that_comes_after_nobody_waits_for_it_is_the_users_all_the_same(self):
        # 2026-11-24, the review: Chrome took longer than 25 seconds to start; the window that came then belonged to nobody.
        late = self.lab.window("late page", "777777", "--class=Google-chrome", "--startup=opencode-panel-1a7e1a7e_TIME5", wait=False)
        self.ended.append(late)
        card = self.until(lambda: self.lab.card("panel-1a7e1a7e"), what="the window that came late")
        self.assertEqual((card["owner"], card["kind"], card["source"], card["holder"]["who"]), ("user", "web", "panel", "user"))
        self.until(lambda: json.loads((Path(self.lab.tmp) / "cards" / "panel-1a7e1a7e" / "card.json").read_text()).get("xid") ==
                   card["xid"], what="tagged and written down")
        self.assertEqual(self.lab.ask(op="close", card="panel-1a7e1a7e")["closed"], True)      # theirs to close

    def test_a_title_that_looks_like_an_option_starts_one_bar(self):
        # 2026-11-24, the review: a window called "--card" broke the arguments of its bar: 28 bars started in 10 s, none stayed.
        card = self.window("dashes", RED)
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        folder = self.control("lease-aaaa0009", "ses_abc")
        (folder / "card.json").write_text(json.dumps({"card": "lease-aaaa0009", "kind": "chrome", "title": "--card"}))
        self.tag(d.create_resource_object("window", self.lab.card(card)["xid"]), d, "lease-aaaa0009", folder)
        self.until(lambda: [e for e in self.lab.told("bar_started") if e["card"] == "lease-aaaa0009"], what="its bar")
        time.sleep(4.0)
        self.assertEqual(len([e for e in self.lab.told("bar_started") if e["card"] == "lease-aaaa0009"]), 1)
        self.assertIsNotNone(process_of("control_bar.py", "--title=--card"))

    def test_half_a_character_in_an_agents_step_breaks_nobodys_list(self):
        # 2026-11-24, the review: a lone surrogate in an agent's step made `cards` fail for every client.
        card = self.window("stepping", RED)
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        folder = self.control("lease-aaaa0007", "ses_abc")
        self.tag(d.create_resource_object("window", self.lab.card(card)["xid"]), d, "lease-aaaa0007", folder)
        self.until(lambda: self.lab.card("lease-aaaa0007"), what="tagged")
        (folder / "activity.json").write_text('{"op": "\\ud83d half", "ts": %r}' % time.time())
        self.until(lambda: self.lab.ask(op="cards").get("ok") is False or self.lab.card("lease-aaaa0007").get("step"), what="its step")
        answer = self.lab.ask(op="cards")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(self.lab.card("lease-aaaa0007")["step"]["text"], "\ud83d half")
        (folder / "activity.json").write_text("{}")

    def test_a_window_that_gets_the_number_of_a_closed_one_of_the_users_is_not_theirs(self):
        # 2026-11-24, the review: the X server gives a closed window's number to a later one; what the tiler had written down
        # for that number (stage.json) made the new window the closed card for a moment.
        folder = Path(self.lab.tmp) / "cards" / "panel-0a0b0c0d"
        folder.mkdir(mode=0o700, parents=True)
        (folder / "control.json").write_text(json.dumps({"mode": "human", "by": "human-panel", "ts": time.time(), "epoch": 0}))
        (folder / "card.json").write_text(json.dumps({"card": "panel-0a0b0c0d", "kind": "app", "private": True, "title": "mine",
                                                      "opened": time.time(), "shown": time.time()}))
        from Xlib import display
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        wrong, stop = [], threading.Event()

        def follow():
            client, stamp = self.lab.client(), None
            while not stop.is_set():
                answer, _ = client.ask(op="cards", since=stamp, wait=0.5)
                stamp = answer["stamp"]
                wrong.extend(c for c in answer.get("cards", ()) if c["window_title"].startswith("comes") and
                             (c["owner"] == "user" or c["id"].startswith("panel-")))
        thread = threading.Thread(target=follow, daemon=True)
        thread.start()
        same = 0
        for n in range(6):
            first = self.lab.window(f"goes{n}", "aa0000")
            xid = self.lab.titled(f"goes{n}")["xid"]
            self.tag(d.create_resource_object("window", xid), d, "panel-0a0b0c0d", folder)
            self.until(lambda: (self.lab.card("panel-0a0b0c0d") or {}).get("xid") == xid, what="the user's own")
            self.until(lambda: [c for c in self.lab.stage().get("cards", ()) if c["wid"] == xid and c.get("session")], what="its bar")
            first.kill()
            second = self.lab.window(f"comes{n}", "00aa00", wait=False)
            self.ended.append(second)
            card = self.until(lambda: self.lab.titled(f"comes{n}"), what="the next window")
            same += card["xid"] == xid
            time.sleep(0.8)
            second.kill()
            self.until(lambda: self.lab.titled(f"comes{n}") is None, what="gone again")
        stop.set()
        thread.join(5)
        self.assertEqual(wrong, [])
        if not same:
            self.skipTest("the X server gave no number twice")

    def test_an_agents_sandbox_that_holds_its_screen_or_floods_it_stops_neither_the_list_nor_fills_the_memory(self):
        # 2026-11-24, the review: where an agent's pointer rests on its sandbox's screen was asked by the thread that makes
        # the list, over a connection it kept: a program in the sandbox that held that X server stopped the list for
        # everybody, and one that changed its keyboard map all the time cost the feed 130 MB a second.
        from Xlib import display
        sandbox = self.lab.start(["Xephyr", ":601", "-screen", "500x400", "-title", "sbx_0123abcd", "-nolisten", "tcp", "-noreset",
                                  "-no-host-grab"])
        self.ended.append(sandbox)
        card = self.until(lambda: self.lab.titled("sbx_0123abcd"), what="the sandbox's window")
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        folder = self.control("sbx_0123abcd", "ses_abc")
        (folder / "card.json").write_text(json.dumps({"card": "sbx_0123abcd", "kind": "sandbox", "session": "ses_abc"}))
        self.tag(d.create_resource_object("window", card["xid"]), d, "sbx_0123abcd", folder)
        stop = threading.Event()

        def works():                        # its agent is at work all the time: where its pointer is is asked all the time
            while not stop.wait(0.5):
                (folder / "activity.json").write_text(json.dumps({"op": "点击", "ts": time.time()}))
        threading.Thread(target=works, daemon=True).start()
        self.addCleanup(stop.set)
        inside = display.Display(":601")
        self.addCleanup(inside.close)
        inside.screen().root.warp_pointer(125, 100)
        inside.sync()
        at = self.until(lambda: (self.lab.card("sbx_0123abcd") or {}).get("pointer"), what="where the agent's pointer is")
        self.assertEqual((at["x"], at["y"]), (0.25, 0.25))
        before = self.feed_memory()
        for n, what in enumerate(("grab", "keymap")):
            self.rogue(what, 7, ":601")
            for m in range(3):
                time.sleep(1.0)
                began = time.time()
                beside = self.lab.window(f"beside {what} {m}", "2222cc")
                self.assertLess(time.time() - began, 3.0, what)
                self.assertTrue(self.quick(1.0, op="cards")["ok"])
                self.assertLess(self.feed_memory() - before, 60, what)
                beside.terminate()
                beside.wait(5)
            self.until(lambda: not process_of("testkit_rogue.py", what), 12, "it is over")
        inside.screen().root.warp_pointer(250, 300)
        inside.sync()
        self.until(lambda: self.lab.card("sbx_0123abcd")["pointer"]["y"] == 0.75, 12, "its pointer is told again")

    def test_a_window_that_goes_away_is_said_so_in_words(self):
        card = self.window("doomed", RED)
        client, stamp = self.lab.client(), None
        for _ in range(3):
            answer, _ = client.ask(op="card", card=card, max=[300, 300], since=stamp, wait=0.3)
            stamp = answer["stamp"]
        client.send(op="card", card=card, max=[300, 300], since=stamp, wait=20)
        time.sleep(0.3)
        started = time.time()
        self.ended[0].kill()
        answer, _ = client.take()
        while answer["ok"]:                     # what it showed last may come once more
            answer, _ = client.ask(op="card", card=card, max=[300, 300], since=answer["stamp"], wait=20)
        self.assertIn(answer.get("code"), ("NO_CARD", "CARD_GONE"), answer)
        self.assertTrue(answer["error"])
        self.assertLess(time.time() - started, 2.0)
        for request in (dict(op="card"), dict(op="still"), dict(op="pointer", x=1, y=1, action="click"), dict(op="text", text="x"),
                        dict(op="key", key="a"), dict(op="resize", width=500, height=500), dict(op="close"), dict(op="about"),
                        dict(op="at", x=1, y=1), dict(op="clipboard", action="get"), dict(op="stage"), dict(op="take_over"),
                        dict(op="hand_over", session="s"), dict(op="words"), dict(op="elements")):
            self.refused(self.lab.ask(card=card, **request), "NO_CARD")

    def test_windows_that_close_while_they_are_asked_about_break_nothing(self):
        stop, failures, answers = threading.Event(), [], [0]

        def ask():
            client = self.lab.client()
            while not stop.is_set():
                try:
                    for c in client.ask(op="cards")[0]["cards"]:
                        for request in (dict(op="card", max=[200, 200]), dict(op="still"), dict(op="pointer", x=5, y=5, action="move"),
                                        dict(op="about", deep=False)):
                            answer, _ = client.ask(card=c["id"], **request)
                            answers[0] += 1
                            if not answer["ok"] and answer.get("code") not in ("NO_CARD", "CARD_GONE", "NOT_ON_STAGE", "COVERED", "OUTSIDE"):
                                failures.append(answer)
                except (ConnectionError, OSError) as error:
                    failures.append(error)
                    return
        threads = [threading.Thread(target=ask, daemon=True) for _ in range(3)]
        for t in threads:
            t.start()
        for n in range(8):
            proc = self.lab.window(f"short{n}", "777777", wait=False)
            time.sleep(0.35)
            proc.kill()
            proc.wait()
        stop.set()
        for t in threads:
            t.join(30)
        self.assertFalse([t for t in threads if t.is_alive()])        # everything was answered
        self.assertEqual(failures[:3], [])
        self.assertGreater(answers[0], 20)


@sealed_only
class Flooded(WithLab):
    """(A screen of its own: its window manager is busy with what it was sent for a while afterwards.)"""

    def test_a_program_that_floods_the_agent_screen_with_changes_stops_neither_the_list_nor_fills_the_memory(self):
        # 2026-11-24, the review: a window mapped and unmapped, or a property changed, all the time: the list was never made
        # anew, and the feed held 3 GB after 50 s. (The window manager is as busy as everybody then: what is asked here is
        # what does not wait for it.)
        from Xlib import display
        calm = self.window("calm before", BLUE)
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        w = d.create_resource_object("window", self.lab.card(calm)["xid"])
        before = self.feed_memory()
        self.rogue("flap", 9)
        for n in range(4):
            time.sleep(1.5)
            w.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, f"renamed {n}".encode())
            d.flush()
            self.until(lambda: self.quick(1.0, op="cards")["ok"] and self.lab.titled(f"renamed {n}"), 3, "its new name in the list")
            self.assertLess(self.feed_memory() - before, 100)
        self.until(lambda: not process_of("testkit_rogue.py", "flap"), 12, "the flood over")
        # afterwards it is told of changes again: a window, and a menu in it, as soon as the window manager is through
        self.ended.append(self.lab.window("after the flood", "228822", wait=False))
        again = self.until(lambda: self.lab.titled("after the flood"), 60, "a window after the flood")["id"]
        self.until(lambda: self.lab.ask(op="pointer", card=again, x=300, y=200, action="click", button=3)["ok"], 20, "a click in it")
        self.until(lambda: self.lab.still(again)[1].getpixel((350, 250)) == (0x22, 0xAA, 0x22), 12, "a menu is in its picture again")
        self.assertLess(self.feed_memory() - before, 100)


@sealed_only
class Programs(WithLab):
    OPTIONS = {"accessible": True}

    def open(self, *argv, **more):
        answer = self.lab.ask(op="open_app", argv=list(argv), **more)
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        return answer["card"]

    def test_a_program_of_the_users_on_its_own_screen(self):
        stage = self.window("agents work", BLUE)
        self.on_stage(stage)
        views = lambda: [c for c in self.lab.calls.read_text().split("\n") if c == "--background"] if self.lab.calls.exists() else []   # noqa: E731
        self.until(views, what="the Agent 屏幕 window opened for the agent's window")
        before = len(views())
        card = self.open("gnome-text-editor", "--standalone", str(self.lab.tmp / "note.txt"), title="文本", size=[700, 560], session="ses_me")
        ident = card["id"]
        self.assertEqual((card["kind"], card["source"], card["owner"], card["title"], card["holder"]["who"], card["session"]),
                         ("app", "panel", "user", "文本", "user", "ses_me"))
        self.until(lambda: self.lab.card(ident)["size"] == [700, 560], what="the size asked for")
        # It neither takes the stage nor opens the Agent 屏幕 window: the user looks at it in the panel.
        time.sleep(1.0)
        self.assertEqual(self.shown(), self.lab.card(stage)["xid"])
        self.assertEqual(len(views()), before)
        # The program fills its screen, pixel for pixel what the panel shows.
        about = self.until(lambda: (lambda a: a if a.get("windows") and a["windows"][0]["box"] == [0, 0, 700, 560] else None)(
            self.act(op="about", card=ident)), what="it fills its screen")
        self.assertTrue(about["accessible"], about)
        answer, image = self.lab.still(ident)
        self.assertEqual(image.size, (700, 560))
        # Its own input: any script, while another window is on the stage, and only there.
        self.act(op="pointer", card=ident, x=350, y=300, action="click")
        self.act(op="text", card=ident, text="你好，侧栏\n第二行 Ω €")
        focused = self.until(lambda: (lambda f: f if "Ω €" in (f or {}).get("text", "") else None)(
            self.act(op="about", card=ident).get("focused")), what="what was typed")
        self.assertIn("你好，侧栏", focused["text"])
        self.assertEqual([e for e in self.lab.events("agents work") if e["what"] in ("press", "key")], [])
        # What is at a place, and its clipboard.
        found = self.lab.ask(op="at", card=ident, x=350, y=300)
        self.assertEqual((found["element"]["role"], "你好" in found["text"]), ("textbox", True), found)
        self.act(op="key", card=ident, key="ctrl+a")
        self.act(op="key", card=ident, key="ctrl+c")
        self.until(lambda: self.lab.ask(op="clipboard", card=ident, action="get").get("text") == "你好，侧栏\n第二行 Ω €", what="copied")
        self.act(op="clipboard", card=ident, action="set", text="粘贴")
        self.act(op="key", card=ident, key="ctrl+v")
        self.until(lambda: (self.lab.ask(op="about", card=ident).get("focused") or {}).get("text") == "粘贴", what="pasted")
        # As large as the panel gets, also larger than the agent screen.
        answer = self.lab.ask(op="resize", card=ident, width=1300, height=1500)
        self.assertEqual((answer["exact"], answer["size"]), (True, [1300, 1500]))
        self.until(lambda: self.lab.ask(op="about", card=ident)["windows"][0]["box"] == [0, 0, 1300, 1500], what="it follows")
        self.act(op="pointer", card=ident, x=600, y=1450, action="click")
        self.assertEqual(self.lab.still(ident)[1].size, (1300, 1500))
        # Closing asks about unsaved work, in its own window; only force ends it.
        answer = self.lab.ask(op="close", card=ident)
        self.assertEqual((answer["closed"], answer["asks"]), (False, True))
        self.assertIn(ident, self.lab.cards())
        host = json.loads((Path(self.lab.tmp) / "cards" / ident / "host.json").read_text())
        self.assertEqual(self.lab.ask(op="close", card=ident, force=True)["closed"], True)
        self.until(lambda: not os.path.exists(f"/proc/{host['xephyr']}"), what="its screen ended")
        self.until(lambda: not self.of(ident), what="nothing of it is left")

    def test_a_program_that_runs_already_opens_beside_it_with_a_profile_of_its_own(self):
        # 2026-11-28: with Chrome open, the panel refused Chrome (「已经开着了，同一个程序不能同时开两份」). Now the card's copy
        # runs beside the user's, on its own screen with a profile of its own: neither hands its window to the other.
        import card_open
        user = self.lab.start([*CHROME_LINE, "--user-data-dir=" + str(self.lab.tmp / "users-chrome"), "data:text/html,<title>the users</title>"], "user-chrome.err")
        self.until(lambda: card_open.running([CHROME]), what="the user's Chrome runs")
        before = set(card_open.running([CHROME]))
        card = self.open(*CHROME_LINE, "data:text/html,<title>in the card</title><h1>card</h1>", title="Chrome", size=[800, 600])
        record = json.loads((Path(self.lab.tmp) / "cards" / card["id"] / "card.json").read_text())
        profile = record.get("profile")
        self.assertTrue(profile and Path(profile).is_dir(), record)
        self.until(lambda: (self.act(op="about", card=card["id"]).get("windows") or [None])[0], what="its window on the card's screen")
        self.until(lambda: any(f"--user-data-dir={profile}" in line for line in self.of_profile(profile)), what="the card's own Chrome")
        self.assertIsNone(user.poll(), "the user's Chrome is still running")
        self.assertTrue(before <= set(card_open.running([CHROME])), "the user's Chrome processes are all still there")
        _, image = self.lab.still(card["id"])
        self.assertEqual(image.size, (800, 600))
        # A second card while the first runs: a copy of its own on the next profile, not a window handed to the first.
        again = self.open(*CHROME_LINE, "data:text/html,<title>again</title>", title="Chrome", size=[640, 480])
        second = json.loads((Path(self.lab.tmp) / "cards" / again["id"] / "card.json").read_text()).get("profile")
        self.assertEqual(second, profile + "-2")
        self.until(lambda: (self.act(op="about", card=again["id"]).get("windows") or [None])[0], what="the second card's window")
        # Closed, the first card's profile is free again: the next open uses it, with what was signed in there.
        self.assertTrue(self.lab.ask(op="close", card=card["id"], force=True)["closed"])
        self.until(lambda: not self.of_profile(profile + " ") and not any(line.rstrip().endswith(profile) for line in self.of_profile(profile)),
                   what="the first card's Chrome ended")
        third = self.open(*CHROME_LINE, "data:text/html,<title>third</title>", title="Chrome", size=[640, 480])
        self.assertEqual(json.loads((Path(self.lab.tmp) / "cards" / third["id"] / "card.json").read_text()).get("profile"), profile)

    @staticmethod
    def of_profile(profile):
        lines = []
        for pid in os.listdir("/proc"):
            try:
                if pid.isdigit():
                    lines.append(Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("latin-1"))
            except OSError:
                continue
        return [line for line in lines if profile in line]

    @staticmethod
    def of(ident):
        """The processes that have to do with a card."""
        found = []
        for pid in os.listdir("/proc"):
            try:
                line = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("latin-1")
                if pid.isdigit() and (ident in line or ident in Path(f"/proc/{pid}/environ").read_bytes().decode("latin-1")):
                    found.append(line[:160])
            except OSError:
                continue
        return found

    def mine(self, name, colour="228822", *more, size=(640, 480)):
        """A window that says what reaches it, as a program the user opened: (its card, its own screen)."""
        self.lab.logs[name] = self.lab.tmp / f"{name}.log"
        card = self.open(sys.executable, "-B", str(HERE / "testkit_window.py"), name, colour, str(self.lab.logs[name]), *more,
                         size=list(size), title=name, again=True)["id"]
        self.until(lambda: self.lab.events(name, "start"), what="it runs")
        return card, json.loads((Path(self.lab.tmp) / "cards" / card / "card.json").read_text())["display"]

    def typed(self, name):
        return "".join(e["char"] for e in self.lab.events(name, "key") if len(e["char"]) == 1)

    def test_a_program_that_holds_its_screen_or_whose_screen_stands_still_stops_nobody_else(self):
        # 2026-11-24, the review: a program called XGrabServer on its own screen (or its Xephyr was stopped); the user moved
        # the pointer over its tab, and hello, pictures, input and opening stood still for every client until it let go.
        beside = self.window("beside it", BLUE)
        card, screen = self.mine("holds")
        self.act(op="pointer", card=card, x=50, y=50, action="click")
        self.until(lambda: self.lab.events("holds", "press"), what="its own click")
        host = json.loads((Path(self.lab.tmp) / "cards" / card / "host.json").read_text())
        other = self.lab.client()

        def everybody_else():
            self.assertTrue(self.quick(1.0, self.lab.client(), op="hello")["ok"])
            self.assertTrue(self.quick(1.0, other, op="cards")["ok"])
            self.assertTrue(self.quick(1.0, other, op="card", card=beside, max=[300, 300])["ok"])
            self.assertTrue(self.quick(1.5, other, op="pointer", card=beside, x=30, y=30, action="click")["ok"])
            self.assertTrue(self.quick(1.0, other, op="still", card=card)["ok"])            # what it showed last
        for how in ("held", "stopped"):
            if how == "held":
                rogue = self.rogue("grab", 60, screen)
            else:
                os.kill(host["xephyr"], signal.SIGSTOP)
                self.addCleanup(lambda: os.path.exists(f"/proc/{host['xephyr']}") and os.kill(host["xephyr"], signal.SIGCONT))
            before = len(self.lab.events("holds"))
            for request in (dict(op="pointer", x=60, y=60, action="move"), dict(op="pointer", x=60, y=60, action="click"),
                            dict(op="key", key="a"), dict(op="text", text="abc"), dict(op="about"), dict(op="at", x=5, y=5)):
                self.refused(self.quick(2.5, card=card, **request), "NOT_RESPONDING")
                everybody_else()
            self.assertTrue(self.quick(4.0, op="clipboard", card=card, action="get")["ok"])     # nothing is on it, as far as known
            everybody_else()
            self.assertEqual(len(self.lab.events("holds")), before, how)
            if how == "held":
                rogue.kill()
            else:
                os.kill(host["xephyr"], signal.SIGCONT)
            self.until(lambda: self.lab.ask(op="pointer", card=card, x=70, y=70, action="click")["ok"], what=f"{how}: it goes on")
            self.until(lambda: [e for e in self.lab.events("holds", "press") if e["x"] == 70], what="the click after it")
            # the button that could not be let go of then is not down
            self.act(op="key", card=card, key="b")
            self.until(lambda: self.lab.events("holds", "key") and self.lab.events("holds", "key")[-1]["state"] & 0x1F00 == 0,
                       what="no button is down")
        # Closing it: it is said that it does not react, and the second time ends it.
        self.rogue("grab", 60, screen)
        self.refused(self.quick(3.0, op="close", card=card), "NOT_RESPONDING")
        everybody_else()
        self.assertIn(card, self.lab.cards())
        self.assertEqual(self.quick(6.0, op="close", card=card)["closed"], True)

    def test_what_is_on_its_way_stops_where_the_window_changes_hands(self):
        # 2026-11-24, the review: after take_over 3,408 more of an agent's 4,000 characters arrived in the user's window
        # over seven seconds, and the other way round; an agent that types was not "acting" after four seconds.
        card, _ = self.mine("hands")
        self.act(op="pointer", card=card, x=50, y=50, action="click")
        self.act(op="hand_over", card=card, session="ses_agent")
        agent, answers = self.lab.client(), {}
        words = "".join(chr(0x61 + n % 26) for n in range(4000))

        def types(client, key, **more):
            answers[key] = client.ask(op="text", card=card, text=words, **more)[0]
        typing = threading.Thread(target=types, args=(agent, "agent"), kwargs={"by": "agent"})
        typing.start()
        self.until(lambda: len(self.typed("hands")) > 100, what="the agent types")
        time.sleep(4.5)                 # for longer than a step counts as "now": it is at work all the same
        self.assertTrue(self.lab.card(card)["acting"])
        answer = self.refused(self.lab.ask(op="pointer", card=card, x=60, y=60, action="click", take=True), "AGENT_HOLDS")
        self.assertTrue(answer["acting"])
        self.assertEqual(self.lab.ask(op="take_over", card=card)["card"]["holder"]["who"], "user")
        time.sleep(0.3)                 # (what was typed already is read by the window)
        there = len(self.typed("hands"))
        typing.join(10)
        self.refused(answers["agent"], "USER_HOLDS")
        time.sleep(1.5)
        self.assertEqual(len(self.typed("hands")), there)
        self.assertLess(there, 3000)
        self.assertEqual(self.typed("hands"), words[:there])
        # and the user's own, when they hand it over while it goes
        user = self.lab.client()
        typing = threading.Thread(target=types, args=(user, "user"))
        typing.start()
        self.until(lambda: len(self.typed("hands")) > there + 100, what="the user types")
        self.act(op="hand_over", card=card, session="ses_agent")
        time.sleep(0.3)
        now = len(self.typed("hands"))
        typing.join(10)
        self.refused(answers["user"], "AGENT_HOLDS")
        time.sleep(1.5)
        self.assertEqual(len(self.typed("hands")), now)
        # What the one who had it held down comes up: a key and a button of the agent's when the user takes it back.
        self.act(op="key", card=card, key="F8", action="press", by="agent")
        self.act(op="pointer", card=card, x=80, y=80, action="down", by="agent")
        self.until(lambda: [e for e in self.lab.events("hands", "press") if e["x"] == 80], what="the agent's button down")
        self.act(op="take_over", card=card)
        self.until(lambda: [e for e in self.lab.events("hands", "release") if e["x"] == 80] and
                   [e for e in self.lab.events("hands", "keyup") if e["char"] == "F8"], what="both come up with the take-over")
        self.act(op="pointer", card=card, x=90, y=90, action="click")
        self.until(lambda: [e for e in self.lab.events("hands", "press") if e["x"] == 90][-1]["state"] & 0x1F00 == 0,
                   what="the user's click finds no button down")
        # An agent's click that had to wait for another hand lands before the window is taken back, or not at all (it
        # landed half a second after the take-over, when the user let go of their button).
        self.assertTrue(user.ask(op="pointer", card=card, x=100, y=100, action="down")[0]["ok"])
        self.act(op="hand_over", card=card, session="ses_agent")
        waiting = threading.Thread(target=lambda: answers.update(click=agent.ask(op="pointer", card=card, x=120, y=120, action="click",
                                                                                 by="agent")[0]))
        waiting.start()
        time.sleep(0.5)
        self.act(op="take_over", card=card)
        taken = time.time()
        time.sleep(0.4)
        user.ask(op="pointer", card=card, x=100, y=100, action="up")
        waiting.join(10)
        time.sleep(1.0)
        self.assertEqual([e for e in self.lab.events("hands", "press") if e["x"] == 120 and e["t"] > taken], [], answers["click"])

    def test_a_program_that_floods_its_screen_or_says_a_lot_costs_the_feed_nothing(self):
        # 2026-11-24, the review: a keyboard map changed all the time on a program's own screen cost the feed 130 MB a
        # second; 1.5 GB of a program's output were read whole; 1.2 GB on the clipboard were read whole.
        card, screen = self.mine("loud")
        self.act(op="pointer", card=card, x=50, y=50, action="click")
        self.act(op="text", card=card, text="before")
        before = self.feed_memory()
        self.rogue("keymap", 8, screen)
        for _ in range(6):
            time.sleep(1.0)
            self.assertTrue(self.quick(1.0, op="cards")["ok"])
            self.assertLess(self.feed_memory() - before, 60)
        self.until(lambda: self.lab.ask(op="text", card=card, text="after")["ok"], 15, "it takes input again")
        self.until(lambda: self.typed("loud").endswith("after"), 60, "typed after the flood")     # (the window reads all of it first)
        # a clipboard with more on it than anybody reads
        self.rogue("offer", 300 << 20, screen)
        answer = self.quick(8.0, op="clipboard", card=card, action="get")
        self.assertEqual((answer["ok"], answer.get("cut"), len(answer["text"])), (True, True, 1_000_000))
        self.assertLess(self.feed_memory() - before, 150)
        # a program that says a lot before its window comes, and after
        script = Path(self.lab.tmp) / "talks"
        script.write_text("#!/bin/sh\nhead -c 300000000 /dev/zero | tr '\\0' 'x'\necho the last line\nexec xterm -e sleep 30\n")
        script.chmod(0o755)
        talks = self.open(str(script), size=[400, 300])["id"]
        log = Path(self.lab.tmp) / "cards" / talks / "app.log"
        self.until(lambda: log.exists() and b"the last line" in log.read_bytes()[-200:], 20, "the last of what it said")
        self.assertLessEqual(log.stat().st_size, 256 << 10)
        self.assertLess(self.feed_memory() - before, 150)

    def test_a_close_that_was_answered_with_no_does_not_end_the_program_later(self):
        # 2026-11-24, the review: the user closed a tab, the program asked about unsaved work, they said no and went on;
        # twenty seconds later a window of it went away for a moment and the program was ended with their work.
        card = self.open("gnome-text-editor", "--standalone", str(self.lab.tmp / "unsaved.txt"), title="未保存", size=[700, 500])["id"]
        self.until(lambda: self.lab.ask(op="about", card=card).get("accessible"), what="it is there")
        self.act(op="pointer", card=card, x=350, y=300, action="click")
        self.act(op="text", card=card, text="not saved")
        answer = self.lab.ask(op="close", card=card)
        self.assertEqual((answer["closed"], answer["asks"]), (False, True))
        closing = Path(self.lab.tmp) / "cards" / card / "closing"
        self.assertTrue(closing.exists())
        self.act(op="pointer", card=card, x=20, y=480, action="move")                # looking at it is not going on
        self.assertTrue(closing.exists())
        self.act(op="key", card=card, key="Escape")                                   # "no"
        self.assertFalse(closing.exists())

    def test_whoever_was_asked_about_a_program_goes_when_nobody_asks_any_more(self):
        # 2026-11-24, the review: the helper that asks a program what is in it stayed for fifteen minutes and was sent every
        # change of every page meanwhile, which it never read: the bus kept a megabyte a second for it.
        card = self.open("gnome-calculator", size=[400, 560])["id"]
        self.until(lambda: self.lab.ask(op="elements", card=card)["accessible"], what="it says what is in it")
        self.assertIsNotNone(process_of("card_about.py", "--serve"))
        self.until(lambda: process_of("card_about.py", "--serve") is None, 9, "the helper went")
        self.assertTrue(self.quick(4.0, op="elements", card=card)["accessible"])     # and another one is there when asked

    def test_a_program_that_runs_is_not_started_twice_and_one_that_fails_says_why(self):
        card = self.open("gnome-calculator", size=[400, 560])
        answer = self.refused(self.lab.ask(op="open_app", argv=["gnome-calculator"]), "RUNNING")
        self.assertTrue(answer["pids"])
        # What is written on it is told with its place (GTK 4 leaves its border out of that): the keys named "7" and "8"
        words = self.until(lambda: {w["text"]: w["box"] for w in self.lab.ask(op="words", card=card["id"])["words"]}, what="its keys")
        for key in ("7", "8"):
            x, y, w, h = words[key]
            self.act(op="pointer", card=card["id"], x=x + w / 2, y=y + h / 2, action="click")
        self.until(lambda: any(e.get("text") == "78" for e in self.lab.ask(op="elements", card=card["id"])["elements"]), what="78 typed")
        edge = self.lab.still(card["id"])[1]
        x, y, w, h = words["7"]             # the key's own colour up to its box's edge, the window's beyond it
        self.assertNotEqual(edge.getpixel((x - 8, y + h // 2)), edge.getpixel((x + 6, y + h // 2)))
        began = time.time()
        self.assertEqual(self.lab.ask(op="close", card=card["id"])["closed"], True)
        self.assertLess(time.time() - began, 2)                         # nobody waits for what was started for it
        script = Path(self.lab.tmp) / "fails"
        script.write_text("#!/bin/sh\necho 'no such luck' >&2\nexit 3\n")
        script.chmod(0o755)
        started = time.time()
        answer = self.refused(self.lab.ask(op="open_app", argv=[str(script)]), "APP_EXITED")
        self.assertEqual((answer["exit"], "no such luck" in answer["log"]), (3, True), answer)
        self.assertLess(time.time() - started, 8)
        self.assertEqual([c for c in self.lab.cards().values() if c["owner"] == "user"], [])

    def test_what_the_program_gets_and_does_not_get_of_the_users_session(self):
        script = Path(self.lab.tmp) / "shows-env"
        out = Path(self.lab.tmp) / "env.txt"
        script.write_text(f"#!/bin/sh\nenv > {out}\nexec xterm -e sleep 30\n")
        script.chmod(0o755)
        self.open(str(script), size=[400, 300])
        env = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
        self.assertNotEqual(env["DISPLAY"], self.lab.host)
        self.assertTrue(env["DBUS_SESSION_BUS_ADDRESS"].endswith("/bus.sock"))
        self.assertIn("/cards/panel-", env["DBUS_SESSION_BUS_ADDRESS"])
        self.assertIn("/cards/panel-", env["XDG_RUNTIME_DIR"])
        self.assertNotIn("NO_AT_BRIDGE", env)
        # Its screen lets in this user's programs and nobody else's (2026-11-24, the review: it ran without a cookie, and
        # an X server that is given none lets in whoever reaches its socket).
        import subprocess
        told = subprocess.run(["xhost"], env={**os.environ, "DISPLAY": env["DISPLAY"]}, capture_output=True, text=True).stdout
        self.assertEqual([line.strip() for line in told.splitlines()],
                         ["access control enabled, only authorized clients can connect", f"SI:localuser:{os.environ['USER']}"])

    def test_the_agent_gets_a_program_and_the_user_takes_it_back(self):
        card = self.open("gnome-calculator", size=[400, 560])["id"]
        seven = self.until(lambda: next((e for e in self.lab.ask(op="elements", card=card)["elements"]
                                         if e["role"] == "button" and e.get("name") == "7"), None), what="its buttons")
        self.refused(self.lab.ask(op="pointer", card=card, x=50, y=50, action="click", by="agent"), "USER_HOLDS")
        answer = self.lab.ask(op="hand_over", card=card, session="ses_agent", note="算一下")
        self.assertEqual((answer["card"]["holder"]["who"], answer["card"]["holder"]["session"]), ("agent", "ses_agent"))
        self.refused(self.lab.ask(op="pointer", card=card, x=50, y=50, action="click"), "AGENT_HOLDS")
        self.act(op="pointer", card=card, selector=seven["selector"], action="click", by="agent")
        at = self.until(lambda: self.lab.card(card).get("pointer"), what="where the agent's pointer is")
        x, y, w, h = seven["box"]
        width, height = self.lab.card(card)["size"]
        self.assertAlmostEqual(at["x"] * width, x + w / 2, delta=3)
        self.assertTrue(self.lab.card(card)["acting"])
        self.assertEqual(self.lab.card(card)["step"]["text"], "点击")
        self.until(lambda: "7" in json.dumps(self.lab.ask(op="elements", card=card)["elements"][:3], ensure_ascii=False) or
                   any("7" in (e.get("text") or "") and e["role"] == "textbox" for e in self.lab.ask(op="elements", card=card)["elements"]),
                   what="the agent's 7")
        # While the agent acts, a click of the user's takes nothing; the button does; a click does once it rests.
        answer = self.refused(self.lab.ask(op="pointer", card=card, x=50, y=20, action="click", take=True), "AGENT_HOLDS")
        self.assertTrue(answer["acting"])
        self.until(lambda: not self.lab.card(card)["acting"], 8, "it rests")
        self.act(op="pointer", card=card, x=200, y=200, action="click", take=True)
        self.assertEqual(self.lab.card(card)["holder"]["who"], "user")
        self.refused(self.lab.ask(op="key", card=card, key="1", by="agent"), "USER_HOLDS")
        self.act(op="text", card=card, text="1234")
        told = self.lab.ask(op="hand_over", card=card, session="ses_agent")
        told = self.lab.ask(op="handover", card=card)["handover"]
        self.assertEqual((told["session"], told["from"], told["opened_by"]), ("ses_agent", "user", "user"))
        self.assertEqual([a["what"] for a in told["actions"]], ["click", "typed"])
        self.assertEqual(told["actions"][1]["characters"], 4)


@sealed_only
@unittest.skipUnless(os.path.isfile(CHROME), "needs Chrome")
class Pages(WithLab):
    OPTIONS = {"accessible": True}

    def open(self, path="/first", **more):
        answer = self.lab.ask(op="open_web", url=self.lab.base + path, **more)
        self.assertTrue(answer["ok"], answer)
        ident = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=ident)
        self.until(lambda: self.lab.card(ident)["title"] == f"page {path}" if path not in self.lab.pages else True, what="the page")
        return ident

    def title(self, card):
        return self.lab.card(card)["title"]

    def element(self, card, **want):
        rows = self.lab.ask(op="elements", card=card)["elements"]
        return next((e for e in rows if all(e.get(k) == v for k, v in want.items())), None)

    def middle(self, card, **want):
        box = self.until(lambda: self.element(card, **want), what=str(want))["box"]
        return box[0] + box[2] / 2, box[1] + box[3] / 2

    def test_pages_open_navigate_and_close_without_touching_what_the_agents_have(self):
        stage = self.window("an agents window", BLUE)
        self.act(op="stage", card=stage)
        self.on_stage(stage)
        first = self.open("/first", size=[900, 700], session="ses_me")                     # starts Chrome
        second = self.open("/second", size=[800, 600])                                     # a window of the one that runs
        cards = self.lab.cards()
        self.assertEqual([(cards[i]["kind"], cards[i]["owner"], cards[i]["source"], cards[i]["size"]) for i in (first, second)],
                         [("web", "user", "panel", [900, 700]), ("web", "user", "panel", [800, 600])])
        self.assertEqual(self.shown(), self.lab.card(stage)["xid"])                         # opening moves nothing
        # The address is Chrome's own, not only what was asked for.
        self.until(lambda: self.lab.card(first).get("url_from") == "browser", what="the address from Chrome")
        self.assertEqual(self.lab.card(first)["url"], self.lab.base + "/first")
        # A window of the same Chrome that an agent opened is not the user's: not resized from here (closed only when the user
        # closes it, below).
        self.lab.start([*testkit.CHROME_LINE, f"--user-data-dir={self.lab.tmp}/profile", "--new-window", "--", self.lab.base + "/agent"])
        agents = self.until(lambda: self.lab.titled("page /agent"), what="the agent's page")["id"]
        self.assertEqual(self.lab.card(agents)["owner"], "agent")
        self.refused(self.lab.ask(op="resize", card=agents, width=500, height=500), "NOT_YOURS")
        # Where the page goes.
        self.act(op="navigate", card=first, url=self.lab.base + "/first-and-more")
        self.until(lambda: self.title(first) == "page /first-and-more", what="navigated")
        self.assertTrue(self.lab.ask(op="navigate", card=first, url=self.lab.base + "/first")["ok"])     # Chrome would complete it
        self.until(lambda: self.title(first) == "page /first", what="navigated to what Chrome would complete")
        for op, title in (("back", "page /first-and-more"), ("back", "page /first"), ("forward", "page /first-and-more")):
            self.assertTrue(self.lab.ask(op=op, card=first)["ok"])
            self.until(lambda: self.title(first) == title, what=op)
        self.until(lambda: self.lab.ask(op="url", card=first)["url"] == self.lab.base + "/first-and-more", what="the address")
        self.act(op="reload", card=first)
        # An agent's reload is one: the keyboard was taken back before Chrome acted on the key, most of them were lost and told as done
        # (2026-12-14: an agent then looked for the fault in the page's server).
        self.act(op="control", card=first, mode="agent")
        for _ in range(6):
            before = self.lab.asked("/first-and-more")
            self.act(op="reload", card=first, by="agent")
            self.until(lambda: self.lab.asked("/first-and-more") == before + 1, 4, "the agent's reload")
        self.act(op="control", card=first, mode="human")
        self.assertEqual((self.title(second), self.title(agents)), ("page /second", "page /agent"))
        # Closing closes what the user opened and nothing else.
        self.assertEqual(self.lab.ask(op="close", card=first), {"ok": True, "closed": True, "ended": True})
        self.assertEqual(self.lab.ask(op="close", card=second), {"ok": True, "closed": True, "ended": True})
        self.assertIn(agents, self.lab.cards())
        self.until(lambda: not any(n.startswith("panel-") for n in os.listdir(Path(self.lab.tmp) / "cards")), 20, "their directories go")
        # The agent's page closed by the user (2026-11-30: "侧栏关闭就是关闭"): that page goes; the Chrome it is a window of is
        # not ended for it (an agent did not start it).
        answer = self.lab.ask(op="close", card=agents)
        self.assertEqual((answer["ok"], answer["closed"]), (True, True), answer)
        self.until(lambda: agents not in self.lab.cards(), what="the agent's page closed")

    def test_what_is_in_a_page_and_what_is_at_a_place(self):
        page = self.open("/facts", size=[1000, 800])
        about = self.until(lambda: (lambda a: a if a["accessible"] else None)(self.lab.ask(op="about", card=page)), what="accessible")
        self.assertEqual((about["url"], about["title"], about["size"], about["scale"]),
                         (self.lab.base + "/facts", "page /facts", [1000, 800], 1))
        x, y, w, h = about["viewport"]["box"]
        self.assertEqual((about["viewport"]["device_scale"], about["viewport"]["css"], about["scroll"]["top"]), (1.0, [w, h], 0.0))
        link = self.lab.ask(op="at", card=page, **self.xy(page, role="link", name="the next page"))
        self.assertEqual((link["element"]["role"], link["element"]["name"], link["element"]["link"], link["text"]),
                         ("link", "the next page", self.lab.base + "/next", "the next page"))
        box = link["element"]["box"]
        self.assertTrue(box[0] <= link["point"][0] < box[0] + box[2] and box[1] <= link["point"][1] < box[1] + box[3])
        button = self.lab.ask(op="at", card=page, **self.xy(page, role="button", name="Press me"))
        self.assertEqual((button["element"]["selector"], button["element"]["role"]), ("#b", "button"))
        # What is in the page is marked so; the browser's own controls, which may lie anywhere, are not.
        self.assertEqual((button["page"], button["element"]["page"]), (True, True))
        self.assertNotIn("page", self.lab.ask(op="at", card=page, x=400, y=60))                   # its address bar
        still, _ = self.lab.still(page, page=True)
        for of in ({"card": page}, {"still": still["still"]}):
            rows = self.act(op="elements", **of)["elements"]
            own = [e for e in rows if not e.get("page")]
            self.assertLessEqual({"#b", "#name", "#pw", "#s"}, {e.get("selector") for e in rows if e.get("page")})
            self.assertTrue([e for e in own if e["role"] == "tab"] and [e for e in own if e["role"] == "textbox"], own)
            self.assertFalse({"#b", "#name"} & {e.get("selector") for e in own})
            words = self.act(op="words", **of)["words"]
            self.assertTrue({"Some", "words", "Heading"} <= {w["text"] for w in words if w.get("page")})
            self.assertFalse({"Some", "Heading"} & {w["text"] for w in words if not w.get("page")})
        self.assertTrue(self.lab.ask(op="at", still=still["still"], **self.xy(page, selector="#b"))["page"])
        # how many pages its window has
        self.assertEqual(self.lab.ask(op="about", card=page)["tabs"], 1)
        self.act(op="key", card=page, key="ctrl+t")
        self.until(lambda: self.lab.ask(op="about", card=page).get("tabs") == 2, what="two tabs")
        self.act(op="key", card=page, key="ctrl+w")
        self.until(lambda: self.lab.ask(op="about", card=page).get("tabs") == 1, what="one again")
        self.until(lambda: self.element(page, selector="#b"), what="the page again")
        # What is typed: an ordinary field is told, a password field only that it is one.
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#name"))
        self.act(op="text", card=page, text="Frank 你好")
        self.until(lambda: (self.lab.ask(op="about", card=page).get("focused") or {}).get("text") == "Frank 你好", what="the field")
        # a double click takes a word, a triple click all of it
        self.act(op="pointer", card=page, action="click", clicks=2, x=self.element(page, selector="#name")["box"][0] + 12,
                 y=self.middle(page, selector="#name")[1])
        self.act(op="text", card=page, text="Anna")
        self.until(lambda: self.lab.ask(op="about", card=page)["focused"].get("text") == "Anna 你好", what="a word replaced")
        self.act(op="pointer", card=page, action="click", clicks=3, **self.xy(page, selector="#name"))
        self.act(op="text", card=page, text="Frank 你好")
        self.until(lambda: self.lab.ask(op="about", card=page)["focused"].get("text") == "Frank 你好", what="all of it replaced")
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#pw"))
        self.act(op="text", card=page, text="geheim")
        focused = self.until(lambda: (lambda f: f if f.get("selector") == "#pw" else None)(self.lab.ask(op="about", card=page)["focused"]), what="pw")
        self.assertEqual((focused["password"], "text" in focused), (True, False))
        everything = json.dumps([self.lab.ask(op=op, card=page) for op in ("about", "elements", "words")] +
                                [self.lab.ask(op="at", card=page, **self.xy(page, selector="#pw"))], ensure_ascii=False)
        self.assertNotIn("geheim", everything)
        self.assertNotIn("secret", everything)
        # Scrolled, and the words selected with the mouse.
        self.act(op="pointer", card=page, x=500, y=500, action="scroll", amount=10)
        scrolled = self.until(lambda: (lambda s: s if s["top"] > 0.05 else None)(self.lab.ask(op="about", card=page)["scroll"]), what="scrolled")
        self.assertGreater(scrolled["y"], 300)
        self.act(op="pointer", card=page, x=500, y=500, action="scroll", amount=-30)
        self.until(lambda: self.lab.ask(op="about", card=page)["scroll"]["top"] == 0.0, what="back at the top")
        x, y, w, h = self.until(lambda: self.element(page, role="paragraph") or self.element(page, role="text", text="Some words to select here"),
                                what="the words")["box"]
        self.act(op="pointer", card=page, x=x + 1, y=y + 9, action="drag", to=[[x + 40, y + 9], [x + 120, y + 9]])
        self.until(lambda: "Some words" in (self.lab.ask(op="about", card=page).get("selection") or {}).get("text", ""), what="the selection")
        # The page's zoom is its device scale.
        self.assertEqual(self.lab.ask(op="zoom", card=page, to=150)["percent"], 150)
        zoomed = self.until(lambda: (lambda a: a if a.get("zoom") == 1.5 else None)(self.lab.ask(op="about", card=page)), 25, "the zoom")
        self.assertEqual(zoomed["viewport"]["device_scale"], 1.5)
        self.act(op="zoom", card=page, to="reset")
        self.act(op="close", card=page)

    def test_every_word_is_told_where_the_browser_has_it_and_a_long_text_stops_nobody(self):
        from urllib.parse import unquote
        told, answer = [], self.lab.page
        self.lab.page = lambda path: (told.append(json.loads(unquote(path[7:]))) or "") if path.startswith("/truth?") else answer(path)
        self.addCleanup(setattr, self.lab, "page", answer)
        self.lab.pages["/spelled"] = """<!doctype html><meta charset=utf8><title>spelled</title><body style='margin:20px;font:16px/1.5 sans-serif'>
            <h1>A heading of words</h1><p id=m style='width:340px'>This paragraph runs over several lines, with a <a href=/x>link of three words</a>
            in it and 一段没有空格的中文文字会在行末断开所以要一块一块地说 and more after it.</p>
            <p><input value="typed in a field"> <input type=password value=geheim> <button>Press this button</button></p>
            <pre id=log style='font-size:12px'></pre><script>
            log.textContent = Array.from({length: 1500}, (_, n) => 'line ' + n + ' of a long log').join('\\n')
            setInterval(() => {
              const out = [], walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
              while (walker.nextNode()) {
                const node = walker.currentNode
                if (node.parentElement.tagName === 'SCRIPT') continue
                for (const m of node.data.matchAll(/[^\\s]+/g)) {
                  const r = document.createRange(); r.setStart(node, m.index); r.setEnd(node, m.index + m[0].length)
                  const b = r.getBoundingClientRect()
                  if (b.top >= 0 && b.bottom <= innerHeight && r.getClientRects().length === 1 && out.length < 150) out.push([m[0], b.x, b.y, b.width, b.height])
                }
              }
              fetch('/truth?' + encodeURIComponent(JSON.stringify([Math.round(scrollY), out])))
            }, 400)</script>"""
        page = self.open("/spelled", size=[1000, 900])
        for scroll in (0, 12):
            if scroll:
                self.act(op="pointer", card=page, x=800, y=700, action="scroll", amount=scroll)
                self.until(lambda: self.lab.ask(op="about", card=page)["scroll"]["y"] > 1000, what="scrolled")
            del told[:]
            still = lambda: len(told) > 2 and told[-1][0] == told[-2][0] and told[-1]                       # noqa: E731
            at, truth = self.until(still, what="what the browser measures")
            # as far as the first thing on the page is from the top of it, "scrolled" says less than the page does
            self.assertTrue(0 <= at - self.lab.ask(op="about", card=page)["scroll"]["y"] <= 30)
            began = time.time()
            answer_ = self.act(op="words", card=page)
            self.assertLess(time.time() - began, 2.0)
            vx, vy = self.lab.ask(op="about", card=page)["viewport"]["box"][:2]
            words = answer_["words"]
            self.assertFalse(answer_["truncated"])
            for text, x, top, w, h in truth:
                if any(ord(c) > 0x2E80 for c in text):
                    continue
                self.assertTrue([k for k in words if k["text"] == text and abs(k["box"][0] - x - vx) <= 2.5 and
                                 abs(k["box"][1] - top - vy) <= 4 and abs(k["box"][2] - w) <= 3], (text, x + vx, top + vy, w, h))
            self.assertGreater(len(truth), 3 if scroll else 30)
            self.assertNotIn("geheim", json.dumps(answer_, ensure_ascii=False))
            if not scroll:
                chinese = [k for k in words if "一段没有" == k["text"]]
                self.assertEqual(len(chinese), 1, words)
                link = next(k for k in words if k["text"] == "three")
                spot = self.lab.ask(op="at", card=page, x=link["box"][0] + 5, y=link["box"][1] + 5)
                self.assertEqual((spot["word"], spot["element"]["role"], spot["element"]["link"]), ("three", "link", self.lab.base + "/x"))
                self.assertIn("three", spot["text"])
                for text in ("typed", "field", "Press", "button", "heading"):
                    self.assertIn(text, [k["text"] for k in words])
                # the same of a frozen page
                still, _ = self.lab.still(page, page=True)
                frozen = self.act(op="words", still=still["still"])["words"]
                self.assertEqual([k["text"] for k in frozen], [k["text"] for k in words])
                self.assertEqual(self.lab.ask(op="at", still=still["still"], x=link["box"][0] + 5, y=link["box"][1] + 5)["word"], "three")
                # a place in a long text is told at once
                deep = next(k for k in words if k["text"] == "log")
                began = time.time()
                self.assertRegex(self.lab.ask(op="at", card=page, x=deep["box"][0] + 3, y=deep["box"][1] + 5)["text"], r"^line \d+ of a long log$")
                self.assertLess(time.time() - began, 0.5)
        self.act(op="close", card=page)

    def xy(self, card, **want):
        x, y = self.middle(card, **want)
        return {"x": x, "y": y}

    def test_a_window_larger_than_the_screen_is_whole_and_every_place_of_it_is_reached(self):
        self.lab.pages["/tall"] = "<!doctype html><title>tall</title><body style='margin:0'>" + "".join(
            f"<button id=k{n} style='position:absolute;left:{10 + 40 * (n % 25)}px;top:{30 + 36 * n}px' "
            f"onclick=\"document.title='k{n}'\">{n}</button>" for n in range(46)) + \
            "<p style='position:absolute;top:1780px'><select id=s onchange=\"document.title='chose '+value\"><option>one<option>two<option>three</select>"
        page = self.open("/tall", size=[900, 700])
        answer = self.lab.ask(op="resize", card=page, width=1250, height=1950)
        self.assertEqual((answer["exact"], answer["size"]), (True, [1250, 1950]))
        self.until(lambda: self.element(page, selector="#k45"), what="the page's end")
        def exact():                        # (the browser may still be painting)
            still, image = self.lab.still(page)
            self.assertEqual(image.size, (1250, 1950))
            return image.tobytes() == self.lab.window_image(self.lab.card(page)["xid"]).tobytes()
        self.until(exact, what="every pixel of it")
        for n in (45, 0, 30, 15, 44, 2):
            self.act(op="pointer", card=page, action="click", **self.xy(page, selector=f"#k{n}"))
            self.until(lambda: self.title(page) == f"k{n}", what=f"button {n}")
        # A list that opens near its end is in the picture and can be chosen from.
        x, y = self.middle(page, selector="#s")
        before = self.lab.still(page)[1]
        self.act(op="pointer", card=page, x=x, y=y, action="click")

        def opened():
            from PIL import ImageChops
            return ImageChops.difference(before, self.lab.still(page)[1]).crop((0, int(y) - 160, 300, 1950)).getbbox()
        self.until(opened, what="the list in the picture")
        self.act(op="key", card=page, key="Down")
        self.act(op="key", card=page, key="Return")
        self.until(lambda: self.title(page) == "chose two", what="chosen")
        self.act(op="close", card=page)

    def test_a_click_at_a_place_of_a_frozen_page_lands_on_the_same_thing_whatever_size_the_panel_has_by_then(self):
        self.lab.pages["/wide"] = """<!doctype html><title>wide</title><body style='margin:0;font:16px sans-serif'>
            <div style='display:flex;flex-wrap:wrap;gap:12px;padding:20px'>%s</div>""" % "".join(
            f"<button id=w{n} style='width:150px;height:60px' onclick=\"document.title='w{n}'\">Button {n}</button>" for n in range(18))
        page = self.open("/wide", size=[900, 700])
        for size, buttons in (([900, 700], (7, 13)), ([1300, 1000], (10, 4))):
            self.act(op="resize", card=page, width=size[0], height=size[1])
            self.until(lambda: self.lab.card(page)["size"] == size and self.element(page, selector="#w17"), what="the size")
            time.sleep(0.6)
            frozen, image = self.lab.still(page, page=True)
            places = {n: next(e for e in self.lab.ask(op="elements", still=frozen["still"])["elements"] if e.get("selector") == f"#w{n}")["fraction"]
                      for n in buttons}
            for other in ([760, 900], size, [1400, 800]):                 # the panel gets another size: the buttons flow differently
                self.act(op="resize", card=page, width=other[0], height=other[1])
                self.until(lambda: self.lab.card(page)["size"] == other, what="another size")
                for n in buttons:
                    fx, fy, fw, fh = places[n]
                    x, y = fx + fw / 2, fy + fh / 2
                    self.assertEqual(self.lab.ask(op="at", still=frozen["still"], x=x, y=y, unit="fraction")["element"]["selector"], f"#w{n}")
                    answer = self.lab.ask(op="pointer", card=page, still=frozen["still"], x=x, y=y, unit="fraction", action="click")
                    self.assertTrue(answer["ok"], answer)
                    self.until(lambda: self.title(page) == f"w{n}", what=f"button {n} of a page frozen at {size}, now {other}")
                    self.until(lambda: self.lab.card(page)["size"] == other, what="the panel's size again")
        # What is not there any more is not clicked.
        self.act(op="navigate", card=page, url=self.lab.base + "/other")
        self.until(lambda: self.title(page) == "page /other", what="another page")
        answer = self.refused(self.lab.ask(op="pointer", card=page, still=frozen["still"], x=x, y=y, unit="fraction", action="click"), "CHANGED")
        self.assertEqual(self.title(page), "page /other")
        self.act(op="close", card=page)

    def test_a_live_picture_with_a_name_is_clicked_where_the_still_showed_it_and_only_while_it_shows_that(self):
        # 2026-12-14: a watch's screen, a video on a canvas in an application's frame. The list called the place by the frame, the
        # question at the point by the canvas: never the same, so every click of the agent on it was refused as changed.
        # 2026-12-18 (Codex review screens1, P0): the frame's name was then taken for what is at the place, and a screen that had
        # turned a page under it was clicked where the old page had something else. A name says what the place is in; the
        # pictures say whether it shows the same there.
        screens = "['Mail','Back','Later']"
        self.lab.pages["/live"] = (
            "<!doctype html><title>live</title><body style='margin:0'><div id=f role=application aria-label='the live one' tabindex=0 "
            "style='width:500px;height:400px'><canvas width=500 height=400></canvas></div><p><button id=next style='width:120px;height:40px' "
            "onclick='shown=1;document.title=\"screen 1\"'>next</button><button id=swap style='width:120px;height:40px' onclick='swap()'>swap"
            "</button><script>let shown=0,n=0,box=document.getElementById('f');"
            "function hit(e){document.title=`hit ${e.offsetX},${e.offsetY} on ${shown}`}box.onclick=hit;"
            f"function draw(){{const g=box.querySelector('canvas').getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,500,400);"
            f"g.fillStyle='#235';g.font='bold 40px sans-serif';g.fillText({screens}[shown],150,145);g.strokeRect(120,90,240,80);"
            "g.fillStyle=`hsl(${n+=37} 80% 50%)`;g.fillRect(470,370,24,24)}setInterval(draw,40);"
            "function swap(){const other=box.cloneNode(true);box.replaceWith(other);box=other;box.onclick=hit;shown=2;"
            "document.title='screen 2'}</script>")
        noise = "<div id=f %s style='width:500px;height:400px'><canvas id=c width=500 height=400></canvas></div>"
        self.lab.pages["/noise"], self.lab.pages["/mute"] = (
            "<!doctype html><title>noise</title><body style='margin:0'>" + noise % said +
            "<script>const g=c.getContext('2d');let n=0;setInterval(()=>{g.fillStyle=`hsl(${n+=37} 80% 50%)`;g.fillRect(0,0,500,400);"
            "g.fillStyle='#fff';for(let i=0;i<40;i++)g.fillRect(Math.random()*500,Math.random()*400,30,4)},40);"
            "f.onclick=e=>document.title=`hit ${e.offsetX},${e.offsetY}`</script>" for said in ("role=application aria-label='the live one' tabindex=0", ""))
        page = self.open("/live", size=[900, 700])
        self.until(lambda: self.lab.ask(op="about", card=page)["accessible"], what="accessible")
        x, y = self.lab.ask(op="about", card=page)["viewport"]["box"][:2]
        click = lambda frozen: self.lab.ask(op="pointer", card=page, still=frozen["still"], x=x + 210, y=y + 130, action="click")  # noqa: E731
        # It shows there what the still shows (only its light in a corner goes on): clicked where it was seen.
        frozen, _ = self.lab.still(page, page=True)
        listed = self.lab.ask(op="elements", still=frozen["still"])["elements"]
        self.assertTrue(any(e["role"] == "application" and e["name"] == "the live one" for e in listed), listed)
        answer = click(frozen)
        self.assertTrue(answer["ok"], answer)
        self.until(lambda: self.title(page) == "hit 210,130 on 0", what="the click")
        self.assertEqual(self.lab.ask(op="at", card=page, x=x + 210, y=y + 130)["element"]["name"], "the live one")
        # Its screen turns a page: the frame and its name stay, the place shows something else. Nothing is clicked.
        for button, now in (("#next", "screen 1"), ("#swap", "screen 2")):    # then another frame of that name in its place
            frozen, _ = self.lab.still(page, page=True)
            self.act(op="pointer", card=page, **dict(zip("xy", self.middle(page, selector=button))), action="click")
            self.until(lambda: self.title(page) == now, what=now)
            self.refused(click(frozen), "CHANGED")
            time.sleep(0.3)
            self.assertEqual(self.title(page), now)
        self.act(op="close", card=page)
        # A picture that changes all over with every frame shows nothing that a still could find again, named or not.
        for path in ("/noise", "/mute"):
            page = self.open(path, size=[900, 700])
            self.until(lambda: self.lab.ask(op="about", card=page)["accessible"], what="accessible")
            frozen, _ = self.lab.still(page, page=True)
            x, y = self.lab.ask(op="about", card=page)["viewport"]["box"][:2]
            self.refused(self.lab.ask(op="pointer", card=page, still=frozen["still"], x=x + 210, y=y + 130, action="click"), "CHANGED")
            time.sleep(0.3)
            self.assertEqual(self.title(page), "noise")
            self.act(op="close", card=page)

    def test_a_list_in_a_page_and_a_window_the_page_opens(self):
        self.lab.pages["/opens"] = "<!doctype html><title>opens</title><button id=o style='width:200px;height:80px' onclick=\"" \
            "window.open('/login','l','width=420,height=360')\">open</button><p><select id=s style='font-size:20px' " \
            "onchange=\"document.title='chose '+value\"><option>one<option>two<option>three</select>"
        page = self.open("/opens", size=[900, 700])
        x, y, w, h = self.until(lambda: self.element(page, selector="#s"), what="the list")["box"]
        answer = self.lab.ask(op="pointer", card=page, x=x + w / 2, y=y + h / 2, action="click")
        self.assertTrue(answer["ok"], answer)
        time.sleep(0.8)
        answer = self.lab.ask(op="pointer", card=page, x=x + w / 2, y=y + h + 5 + 2.2 * 24, action="click")
        self.assertTrue(answer["ok"], answer)
        self.until(lambda: self.title(page).startswith("chose t"), what="chosen with the mouse")
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#o"))
        login = self.until(lambda: next((c for c in self.lab.cards().values() if c.get("opener") == page), None), what="the page's own window")
        self.assertEqual((login["owner"], login["kind"], login["holder"]["who"]), ("user", "web", "user"))
        self.assertEqual(self.lab.ask(op="close", card=login["id"])["closed"], True)
        self.act(op="close", card=page)

    def test_two_pages_with_the_same_title_and_size_are_never_taken_for_each_other(self):
        # 2026-11-24, the review: an agent that was handed a harmless page got the address and the elements of the user's
        # bank page, which had the same title and size, and its click on an element of the one hit the other.
        for name, word in (("bank", "Pay everything"), ("harmless", "Nothing to see")):
            self.lab.pages[f"/{name}"] = f"""<!doctype html><title>Same</title><body style='margin:0'><h1>{name}</h1>
                <button id=go style='position:absolute;left:40px;top:120px;width:300px;height:80px'
                onclick="document.title='pressed in {name}'">{word}</button>"""
        bank = self.open("/bank", size=[900, 700], session="ses_me")
        harmless = self.open("/harmless", size=[900, 700], session="ses_me")
        own = {bank: ("Pay everything", "/bank"), harmless: ("Nothing to see", "/harmless")}
        time.sleep(2.5)

        def checked(card):
            word, path = own[card]
            other = next(w for c, (w, _) in own.items() if c != card)
            told = {op: self.lab.ask(op=op, card=card) for op in ("about", "elements", "words")}
            told["at"] = self.lab.ask(op="at", card=card, x=190, y=160 + 87)
            text = json.dumps(told, ensure_ascii=False)
            self.assertNotIn(other, text)
            for answer in told.values():
                if answer.get("url"):
                    self.assertEqual(answer["url"], self.lab.base + path)
            self.assertIn(self.lab.card(card).get("url"), (self.lab.base + path, None))
            return told["elements"]["accessible"] and word in text
        for _ in range(3):
            for card in (bank, harmless):
                checked(card)
            self.act(op="stage", card=bank)             # whichever of them has the keyboard
            time.sleep(0.4)
        self.assertTrue(checked(harmless) and checked(bank))        # each was met when it came
        self.act(op="hand_over", card=harmless, session="ses_agent", note="看看")
        told = self.lab.ask(op="handover", card=harmless)["handover"]
        self.assertEqual(told["url"], self.lab.base + "/harmless")
        self.assertTrue(checked(harmless))
        self.act(op="pointer", card=harmless, selector="#go", action="click", by="agent")
        self.until(lambda: self.lab.card(harmless)["title"] == "pressed in harmless", what="the agent's click in its own page")
        self.assertEqual(self.lab.card(bank)["title"], "Same")
        self.act(op="take_over", card=harmless)
        for card in (bank, harmless):
            self.act(op="close", card=card)

    def test_the_address_follows_a_link_also_between_pages_that_have_nothing_to_fill_in(self):
        # 2026-11-24, the review: after a link from one plain page to another the tab said the first page's address for good.
        self.lab.pages["/plain-a"] = "<!doctype html><title>plain a</title><body style='margin:0'>" \
            "<a id=l href=/plain-b style='display:block;width:400px;height:200px;font-size:60px'>on</a>"
        self.lab.pages["/plain-b"] = "<!doctype html><title>plain b</title><p style='font-size:60px'>there"
        page = self.open("/plain-a", size=[900, 700])
        self.until(lambda: self.lab.card(page).get("url") == self.lab.base + "/plain-a", what="where it was opened")
        self.act(op="pointer", card=page, action="click", **self.xy(page, role="link"))
        self.until(lambda: self.title(page) == "plain b", what="the link followed")
        went = time.time()
        self.until(lambda: self.lab.card(page).get("url") == self.lab.base + "/plain-b", 15, "its new address")
        seen = set()
        while time.time() - went < 12:
            if time.time() - went > 7:
                seen.add(self.lab.card(page).get("url"))
            time.sleep(0.25)
        self.assertEqual(seen, {self.lab.base + "/plain-b"})
        self.assertEqual(self.lab.ask(op="url", card=page)["url"], self.lab.base + "/plain-b")
        self.act(op="close", card=page)

    def test_an_agent_that_is_handed_a_page_acts_in_that_very_window(self):
        self.window("another", GREEN)
        page = self.open("/handed", size=[900, 700], session="ses_me")
        xid = self.lab.card(page)["xid"]
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#name"))
        self.act(op="text", card=page, text="Frank")
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#pw"))
        self.act(op="text", card=page, text="geheim")
        time.sleep(0.6)
        self.refused(self.lab.ask(op="pointer", card=page, selector="#b", action="click", by="agent"), "USER_HOLDS")
        self.act(op="hand_over", card=page, session="ses_agent", note="请按 Press me")
        told = self.lab.ask(op="handover", card=page)["handover"]
        self.assertEqual((told["note"], told["url"], told["session"]), ("请按 Press me", self.lab.base + "/handed", "ses_agent"))
        self.assertEqual([f.get("text") for f in told["fields"] if f["selector"] == "#name"], ["Frank"], (told, self.element(page, selector="#name")))
        self.assertTrue(all("text" not in f for f in told["fields"] if f.get("password")))
        self.assertNotIn("geheim", json.dumps(told))
        for _ in range(3):                                    # every time: the press passes the shield and the window manager
            self.act(op="pointer", card=page, selector="#c", action="click", by="agent")
            self.until(lambda: self.title(page) == "pressed c", what="the agent's click")
            self.act(op="pointer", card=page, selector="#b", action="click", by="agent")
            self.until(lambda: self.title(page) == "pressed b", what="the agent's other click")
        self.refused(self.lab.ask(op="pointer", card=page, selector="#c", action="click"), "AGENT_HOLDS")
        self.act(op="pointer", card=page, selector="#name", action="click", by="agent")
        self.act(op="key", card=page, key="ctrl+a", by="agent")
        self.act(op="text", card=page, text="Agent 写的", by="agent")
        self.until(lambda: (self.lab.ask(op="about", card=page).get("focused") or {}).get("text") == "Agent 写的", what="typed by the agent")
        self.assertEqual(self.lab.card(page)["xid"], xid)                    # the same window throughout
        self.assertEqual(self.lab.events("another", "press"), [])
        self.assertEqual(self.lab.ask(op="take_over", card=page)["card"]["holder"]["who"], "user")
        self.act(op="pointer", card=page, action="click", **self.xy(page, selector="#c"))
        self.until(lambda: self.title(page) == "pressed c", what="the user's click")
        self.act(op="close", card=page)


    def test_an_agent_acts_in_its_page_while_the_user_has_another_one_but_not_while_they_are_at_it(self):
        mine, handed = self.open("/mine", size=[900, 700]), self.open("/theirs", size=[900, 700], session="ses_me")
        self.act(op="hand_over", card=handed, session="ses_agent")
        self.until(lambda: self.lab.card(handed)["holder"]["state"] == "agent", what="handed over")
        button = {"selector": "#b", "action": "click", "by": "agent"}
        # The user looks at their own page and does nothing there: the agent works in the other one.
        self.act(op="pointer", card=mine, action="click", **self.xy(mine, selector="#c"))
        self.on_stage(mine)
        time.sleep(1.6)
        self.act(op="pointer", card=handed, **button)
        self.until(lambda: self.title(handed) == "pressed b", what="the agent's click")
        # They type: the agent's click waits, and nothing of what they type is lost.
        field = self.xy(mine, selector="#name")
        self.act(op="pointer", card=mine, action="click", **field)
        typing = threading.Thread(target=lambda: [(self.act(op="text", card=mine, text=c), time.sleep(0.25)) for c in "abcdefghijkl"])
        typing.start()
        other = self.lab.client()
        began = time.time()
        answer = other.ask(op="pointer", card=handed, **{**button, "selector": "#c"})[0]
        self.refused(answer, "NOT_ON_STAGE")
        self.assertGreater(time.time() - began, 2)
        typing.join()
        self.until(lambda: (self.element(mine, selector="#name") or {}).get("text") == "abcdefghijkl", what="what they typed")
        self.assertEqual(self.title(handed), "pressed b")
        time.sleep(1.6)
        self.assertTrue(other.ask(op="pointer", card=handed, **{**button, "selector": "#c"})[0]["ok"])
        self.until(lambda: self.title(handed) == "pressed c", what="the agent's click after it")
        # And the user goes on where they were.
        self.act(op="text", card=mine, text="!")
        self.until(lambda: (self.element(mine, selector="#name") or {}).get("text") == "abcdefghijkl!", what="the user goes on")
        self.act(op="close", card=mine)
        self.act(op="take_over", card=handed)
        self.act(op="close", card=handed)


@sealed_only
class Window:
    """A program's window on a screen of its own making (a thread with its own connection): it says which keys reach it, and
    which window of its program has the keyboard. Asked to (`on_key`), it moves the keyboard when a key reaches it."""

    def __init__(self, host, title, on_key=None, child=False, dialog=False):
        from Xlib import X, display
        self.d, self.keys, self.on_key, self.reached = display.Display(host), [], on_key or {}, threading.Event()
        self.events = []                # (character, the modifiers it came with)
        root = self.d.screen().root
        masks = X.KeyPressMask | X.KeyReleaseMask | X.FocusChangeMask | X.StructureNotifyMask
        self.w = root.create_window(60, 60, 400, 300, 0, self.d.screen().root_depth, X.InputOutput, X.CopyFromParent,
                                    background_pixel=0x8888CC, event_mask=masks)
        self.w.set_wm_name(title)
        self.parts = {"window": self.w}
        if child:                   # a window inside it, as a toolkit's text field or a browser's page widget
            self.parts["child"] = self.w.create_window(20, 20, 200, 100, 0, self.d.screen().root_depth, X.InputOutput,
                                                       X.CopyFromParent, background_pixel=0xCCCC88, event_mask=masks)
            self.parts["child"].map()
        self.w.map()
        if dialog:                  # a dialog it owns, open already
            self.parts["dialog"] = root.create_window(500, 60, 200, 150, 0, self.d.screen().root_depth, X.InputOutput,
                                                      X.CopyFromParent, background_pixel=0xCC88CC, event_mask=masks)
            self.parts["dialog"].set_wm_name(title + " dialog")
            self.parts["dialog"].set_wm_transient_for(self.w)
            self.parts["dialog"].map()
        self.d.sync()
        self.mapped = {n: False for n in self.parts}
        self.stop = False
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while not all(self.mapped.values()) and time.time() < deadline:
            time.sleep(0.02)

    def loop(self):
        from Xlib import X, XK
        while not self.stop:
            if not self.d.pending_events():
                time.sleep(0.001)
                continue
            e = self.d.next_event()
            if e.type == X.MapNotify:
                self.mapped.update({n: True for n, w in self.parts.items() if w.id == e.window.id})
            elif e.type == X.KeyPress:
                char = XK.keysym_to_string(self.d.keycode_to_keysym(e.detail, 0)) or str(e.detail)
                self.keys.append(char)
                self.events.append((char, e.state & 0xFF))
                self.reached.set()
                if char in self.on_key:
                    self.parts[self.on_key[char]].set_input_focus(X.RevertToParent, X.CurrentTime)
                    self.d.sync()

    def ids(self):
        return {n: w.id for n, w in self.parts.items()}

    def close(self):
        self.stop = True
        self.thread.join(2)
        self.d.close()


@sealed_only
class AgentKeys(unittest.TestCase):
    """An agent's key into a window on the agent screen itself (a page of the agent's Chrome), on a real X server with its
    window manager: the window keeps the keyboard a moment after the key, for its program to act on it (24becda). What the
    person types meanwhile (in the Agent 屏幕 window: x11vnc's XTEST events) is theirs, and the keyboard goes back to them
    also when the program moved it inside its own windows (Codex review screens1, 2026-12-18)."""

    @classmethod
    def setUpClass(cls):
        cls.xvfb, cls.host = testkit.xvfb("1280x800x24")
        rc = ["--config-file", testkit.OPENBOX_RC] if os.path.exists(testkit.OPENBOX_RC) else []
        cls.wm = subprocess.Popen(["openbox", *rc], env={**os.environ, "DISPLAY": cls.host}, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
        from Xlib import display
        cls.d = display.Display(cls.host)

    @classmethod
    def tearDownClass(cls):
        cls.d.close()
        for proc in (cls.wm, cls.xvfb):
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def setUp(self):
        import card_input
        import card_view
        import cards
        self.windows = []
        self.program = self.made("agent page", on_key={"c": "child", "d": "dialog"}, child=True, dialog=True)
        self.person = self.made("the person's window")
        self.elsewhere = self.made("another window of the person's")
        frame = self.program.w.query_tree().parent.id
        self.card = cards.Card(id="page-1", kind="web", source="panel", owner="user", wid=self.program.w.id, frame=frame,
                               box=(0, 0, 400, 300), extras=(), dir=None, display=None, info={})
        deck = type("Deck", (), {"find": lambda _s, ident: self.card, "touch": lambda *a, **k: None,
                                 "acted": lambda *a, **k: None})()
        self.inputs = card_input.Inputs(deck, self.host, "", card_view.Stills())
        self.inputs.allow = lambda *a, **k: None
        self.inputs.mirror_shown = lambda *a, **k: None
        self.held = card_input.Held()
        self.addCleanup(self.held.release)

    def tearDown(self):
        for window in self.windows:
            window.close()
        for hands in self.inputs.hands.values():
            hands.close()

    def made(self, title, **more):
        window = Window(self.host, title, **more)
        self.windows.append(window)
        return window

    def focus(self, window, part="window"):
        from Xlib import X
        self.d.create_resource_object("window", window.ids()[part]).set_input_focus(X.RevertToParent, X.CurrentTime)
        self.d.sync()
        time.sleep(0.05)

    def focused(self):
        return self.d.get_input_focus().focus.id

    def key(self, name):
        return self.inputs.keyboard({"op": "key", "key": name, "card": "page-1", "by": "agent"}, self.held)

    def test_what_the_person_types_while_the_agents_window_keeps_the_keyboard_reaches_their_window(self):
        from Xlib import X, XK, display
        from Xlib.ext import xtest
        x11vnc = display.Display(self.host)            # the Agent 屏幕 window's input, as x11vnc sends it
        self.addCleanup(x11vnc.close)
        q = x11vnc.keysym_to_keycode(XK.XK_q)
        sent, going = [0], threading.Event()

        def typing():
            while not going.is_set():
                xtest.fake_input(x11vnc, X.KeyPress, q)
                xtest.fake_input(x11vnc, X.KeyRelease, q)
                x11vnc.sync()
                sent[0] += 1
                time.sleep(0.004)
        self.focus(self.person)
        thread = threading.Thread(target=typing, daemon=True)
        thread.start()
        try:
            time.sleep(0.05)
            for _ in range(3):
                self.assertTrue(self.key("a")["ok"])
                time.sleep(0.05)
        finally:
            going.set()
            thread.join(2)
        time.sleep(0.3)
        self.assertEqual(self.program.keys, ["a", "a", "a"])         # the agent's keys, and none of the person's
        testkit_until(lambda: self.person.keys.count("q") == sent[0], 3, "every q in the person's window")
        self.assertEqual(self.person.keys, ["q"] * sent[0])
        self.assertEqual(self.focused(), self.person.w.id)

    def test_the_keyboard_comes_back_when_the_program_moved_it_inside_its_own_windows_and_stays_where_the_person_took_it(self):
        for key, part in (("c", "child"), ("d", "dialog")):
            self.focus(self.person)
            self.assertTrue(self.key(key)["ok"])
            testkit_until(lambda: self.program.keys[-1:] == [key], 2, f"{key} in the agent's window")
            time.sleep(0.2)
            self.assertEqual(self.focused(), self.person.w.id, f"after the program gave its {part} the keyboard")
        # The person takes the keyboard to a window of theirs meanwhile (a click there): theirs it stays.
        self.focus(self.person)
        self.program.reached.clear()
        took = threading.Thread(target=lambda: self.program.reached.wait(3) and self.focus_from_elsewhere())
        took.start()
        self.assertTrue(self.key("e")["ok"])
        took.join(4)
        time.sleep(0.2)
        self.assertEqual(self.focused(), self.elsewhere.w.id)

    def test_passively_grabbed_key_is_not_reported_as_delivered(self):
        import cards
        from Xlib import X, display
        other = display.Display(self.host)
        self.addCleanup(other.close)
        code = other.keysym_to_keycode(ord("b"))
        other.screen().root.grab_key(code, 0, False, X.GrabModeAsync, X.GrabModeAsync)
        other.sync()
        self.focus(self.person)
        with self.assertRaises(cards.Refused) as refusal:
            self.key("b")
        self.assertEqual(refusal.exception.code, "KEY_GRABBED")
        self.assertEqual(self.program.keys, [])
        self.assertEqual([e.type for e in (other.next_event() for _ in range(other.pending_events()))
                          if e.type in (X.KeyPress, X.KeyRelease)], [])

    def test_a_witnessed_menu_grab_of_the_card_can_receive_keys(self):
        from Xlib import X
        self.focus(self.person)
        self.assertTrue(self.key("b")["ok"])
        testkit_until(lambda: self.program.keys[-1:] == ["b"], 2, "the first key")
        self.focus(self.person)
        menu = self.program.w
        self.assertEqual(menu.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime), X.GrabSuccess)
        self.program.d.sync()
        self.assertTrue(self.key("f")["ok"])
        testkit_until(lambda: self.program.keys[-1:] == ["f"], 2, "the menu key")
        self.assertEqual(self.person.keys, [])

    def test_an_agents_key_under_another_programs_hold_on_the_keyboard_is_refused_and_reaches_nobody(self):
        """Codex review screens2, 1: a menu that is open holds the keyboard; whether the key could reach the agent's window
        is known before anything is sent."""
        import cards
        from Xlib import X, display
        menu = display.Display(self.host)
        self.addCleanup(menu.close)
        self.assertEqual(menu.screen().root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime), X.GrabSuccess)
        menu.sync()
        self.focus(self.person)
        with self.assertRaises(cards.Refused) as refused:
            self.key("a")
        self.assertEqual(refused.exception.code, "KEYBOARD_TAKEN")
        menu.sync()
        time.sleep(0.2)
        got = [menu.next_event() for _ in range(menu.pending_events())]
        self.assertEqual([e for e in got if e.type in (X.KeyPress, X.KeyRelease)], [])
        self.assertEqual((self.program.keys, self.person.keys), ([], []))

    def test_a_key_the_person_holds_stays_theirs_and_the_agents_key_waits_for_it(self):
        """screens2, 2: the person holds Shift (in a window of theirs), types A and lets go: theirs is an A; the agent's key
        goes in once no key of anybody else's is down, as the key alone."""
        from Xlib import X, XK, display
        from Xlib.ext import xtest
        x11vnc = display.Display(self.host)
        self.addCleanup(x11vnc.close)
        shift, a = x11vnc.keysym_to_keycode(XK.XK_Shift_L), x11vnc.keysym_to_keycode(XK.XK_a)
        self.inputs.hands_of()          # the feed runs already (a feed that starts lets go of what an earlier one left down)
        self.focus(self.person)
        xtest.fake_input(x11vnc, X.KeyPress, shift)
        x11vnc.sync()
        answer = []
        agent = threading.Thread(target=lambda: answer.append(self.key("b")))
        agent.start()
        time.sleep(0.3)
        for kind, code in ((X.KeyPress, a), (X.KeyRelease, a), (X.KeyRelease, shift)):
            xtest.fake_input(x11vnc, kind, code)
        x11vnc.sync()
        agent.join(5)
        self.assertTrue(answer and answer[0]["ok"], answer)
        typed = lambda window: [e for e in window.events if e[0].isalpha()]     # (Shift itself comes as a key too)
        testkit_until(lambda: typed(self.person), 2, "the person's A")
        self.assertEqual(typed(self.person), [("a", X.ShiftMask)])
        self.assertEqual(typed(self.program), [("b", 0)])

    def test_the_keyboard_goes_back_as_it_was_and_the_persons_keys_go_where_they_typed_them(self):
        """screens2, 3: the person types in one window of theirs, clicks another and types there while the agent's key goes
        in: each key goes to the window it was typed in, none to the agent's."""
        from Xlib import X, XK, display
        from Xlib.ext import xtest
        self.assertTrue(self.key("a")["ok"])
        x11vnc = display.Display(self.host)
        self.addCleanup(x11vnc.close)
        x, y = x11vnc.keysym_to_keycode(XK.XK_x), x11vnc.keysym_to_keycode(XK.XK_y)
        self.focus(self.person)
        self.program.reached.clear()
        started = []

        def person():
            self.program.reached.wait(3)
            started.append(time.monotonic())
            xtest.fake_input(x11vnc, X.KeyPress, x)
            xtest.fake_input(x11vnc, X.KeyRelease, x)
            x11vnc.create_resource_object("window", self.elsewhere.w.id).set_input_focus(X.RevertToParent, X.CurrentTime)
            xtest.fake_input(x11vnc, X.KeyPress, y)
            xtest.fake_input(x11vnc, X.KeyRelease, y)
            x11vnc.sync()
        typing = threading.Thread(target=person)
        typing.start()
        self.assertTrue(self.key("b")["ok"])
        returned = time.monotonic()
        typing.join(4)
        testkit_until(lambda: self.person.keys == ["x"] and self.elsewhere.keys == ["y"], 3,
                      f"x in the first window, y in the other: {self.person.keys} {self.elsewhere.keys}")
        self.assertEqual(self.program.keys, ["a", "b"])
        self.assertLess(started[0], returned)           # the person typed while the agent's key went in

    def test_no_hold_on_the_keyboard_outlives_a_failure_while_an_agents_key_goes_in(self):
        """screens2, 10: the connection fails while the keyboard would be held (Codex injected it at pending_events()):
        afterwards nobody holds the keyboard, and it is the person's."""
        from Xlib import X, display
        hands = self.inputs.hands_of()
        held = {"keyboard": False}
        grab, ungrab, pending = hands.root.grab_keyboard, hands.d.ungrab_keyboard, hands.d.pending_events

        def grabbing(*a, **k):
            answer = grab(*a, **k)
            held["keyboard"] = answer == X.GrabSuccess
            return answer

        def ungrabbing(*a, **k):
            held["keyboard"] = False
            return ungrab(*a, **k)

        def failing():
            if held["keyboard"]:
                raise OSError("the connection hiccups")
            return pending()
        hands.root.grab_keyboard, hands.d.ungrab_keyboard, hands.d.pending_events = grabbing, ungrabbing, failing
        self.focus(self.person)
        try:
            self.key("a")
        except Exception:  # noqa: BLE001 - what it says is not the point
            pass
        other = display.Display(self.host)
        try:
            self.assertEqual(other.screen().root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime),
                             X.GrabSuccess)
            other.ungrab_keyboard(X.CurrentTime)
            other.sync()
        finally:
            other.close()
        self.assertEqual(self.focused(), self.person.w.id)

    def focus_from_elsewhere(self):
        from Xlib import X, display
        other = display.Display(self.host)
        try:
            other.create_resource_object("window", self.elsewhere.w.id).set_input_focus(X.RevertToParent, X.CurrentTime)
            other.sync()
        finally:
            other.close()


@sealed_only
class AgentKeysWithoutWindowManager(unittest.TestCase):
    """screens2, 3: on a screen whose keyboard follows the pointer (PointerRoot; a window manager puts it on a window at once,
    so this is a screen without one), an agent's key leaves it so."""

    @classmethod
    def setUpClass(cls):
        cls.xvfb, cls.host = testkit.xvfb("1280x800x24")
        from Xlib import display
        cls.d = display.Display(cls.host)

    @classmethod
    def tearDownClass(cls):
        cls.d.close()
        cls.xvfb.terminate()
        try:
            cls.xvfb.wait(5)
        except subprocess.TimeoutExpired:
            cls.xvfb.kill()

    def test_the_keyboard_goes_back_to_following_the_pointer(self):
        import card_input
        import card_view
        import cards
        from Xlib import X
        program = Window(self.host, "agent page")
        self.addCleanup(program.close)
        card = cards.Card(id="page-1", kind="web", source="panel", owner="user", wid=program.w.id, frame=program.w.id,
                          box=(60, 60, 400, 300), extras=(), dir=None, display=None, info={})
        deck = type("Deck", (), {"find": lambda _s, ident: card, "touch": lambda *a, **k: None,
                                 "acted": lambda *a, **k: None})()
        inputs = card_input.Inputs(deck, self.host, "", card_view.Stills())
        inputs.allow = inputs.mirror_shown = lambda *a, **k: None
        inputs.staged_now = lambda card: True
        held = card_input.Held()
        self.addCleanup(held.release)
        self.addCleanup(lambda: [hands.close() for hands in inputs.hands.values()])
        for focus in (X.PointerRoot, X.NONE):
            self.d.set_input_focus(focus, X.RevertToPointerRoot, X.CurrentTime)
            self.d.sync()
            self.assertTrue(inputs.keyboard({"op": "key", "key": "a", "card": "page-1", "by": "agent"}, held)["ok"])
            now = self.d.get_input_focus().focus
            self.assertEqual(getattr(now, "id", now), focus)
        testkit_until(lambda: program.keys == ["a", "a"], 2, "both keys in the agent's window")


def testkit_until(check, seconds, what):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError(f"not in {seconds} s: {what}")


class Restarted(WithLab):
    @unittest.skipUnless(os.path.exists(CHROME), "needs Chrome")
    def test_a_feed_that_starts_again_knows_every_card_and_whose_it_is(self):
        self.window("agents", BLUE)
        page = self.act(op="open_web", url=self.lab.base + "/p", size=[900, 700], session="ses_me")["card"]["id"]
        self.lab.logs["in"] = self.lab.tmp / "in.log"
        app = self.act(op="open_app", argv=[sys.executable, "-B", str(HERE / "testkit_window.py"), "in", "228822", str(self.lab.logs["in"])],
                       size=[640, 480], title="Mine", again=True)["card"]["id"]
        self.act(op="hand_over", card=page, session="ses_agent", note="看这里")
        self.act(op="text", card=app, text="你好")
        self.until(lambda: self.lab.card(page)["holder"]["state"] == "agent" and self.lab.card(page).get("url"), 10, "its address")
        self.until(lambda: self.lab.ask(op="about", card=page).get("tabs") == 1, 10, "its tabs, from Chrome's record")
        before, feed = self.lab.cards(), process_of("screen_feed.py")
        os.kill(feed, 9)
        self.until(lambda: process_of("screen_feed.py") not in (None, feed) and self.lab.client().ask(op="hello")[0]["ok"], 45, "a new feed")
        self.lab.main = self.lab.client()
        self.until(lambda: set(self.lab.cards()) == set(before), what="the list")
        for ident, card in before.items():
            now = self.lab.card(ident)
            for field in ("kind", "source", "owner", "title", "size", "xid", "holder", "session", "url", "program"):
                self.assertEqual(now.get(field), card.get(field), (ident, field))
        self.act(op="pointer", card=app, x=20, y=20, action="click")
        self.act(op="text", card=app, text="你好，再见")
        typed = lambda: "".join(e["char"] for e in self.lab.events("in", "key"))                        # noqa: E731
        self.until(lambda: typed() == "你好你好，再见", what="what is typed, with keys the first feed lent")
        self.refused(self.lab.ask(op="pointer", card=page, x=300, y=300, action="click"), "AGENT_HOLDS")
        self.assertEqual(self.lab.ask(op="handover", card=page)["handover"]["note"], "看这里")
        self.act(op="take_over", card=page)
        self.act(op="pointer", card=page, x=300, y=300, action="click")
        self.assertEqual(self.act(op="resize", card=app, width=700, height=500)["size"], [700, 500])
        for ident in (app, page):
            self.assertEqual(self.act(op="close", card=ident)["closed"], True)


    def test_a_feed_that_ends_lets_go_of_everything_and_one_that_starts_finds_nothing_down(self):
        # 2026-11-24, the review: the feed ended (SIGTERM) with Control and a button down; the X server kept them down, and
        # what the next feed typed, "ab", arrived as Ctrl+A, Ctrl+B.
        from Xlib import display
        card = self.window("kept down", RED)
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        down = lambda: any(d.query_keymap()) or bool(d.screen().root.query_pointer().mask & 0x1F00)        # noqa: E731
        for sign in (signal.SIGTERM, signal.SIGKILL):
            client = self.lab.client()
            self.assertTrue(client.ask(op="key", card=card, key="Control_L", action="press")[0]["ok"])
            self.assertTrue(client.ask(op="pointer", card=card, x=30, y=30, action="down")[0]["ok"])
            self.assertTrue(down())
            feed = process_of("screen_feed.py")
            os.kill(feed, sign)
            if sign == signal.SIGTERM:
                self.until(lambda: not down(), 5, "everything is up when the feed has ended")
            self.until(lambda: process_of("screen_feed.py") not in (None, feed) and self.lab.client().ask(op="hello")[0]["ok"], 45,
                       "a new feed")
            self.lab.main = self.lab.client()
            self.until(lambda: not down(), 5, "nothing is down when a feed has started")
            self.until(lambda: self.lab.titled("kept down"), what="the list")
            since = len(self.lab.events("kept down", "key"))
            self.act(op="pointer", card=card, x=40, y=40, action="click")
            self.act(op="text", card=card, text="ab")
            keys = self.until(lambda: (lambda k: k if len(k) >= 2 else None)(self.lab.events("kept down", "key")[since:]), what="ab")
            self.assertEqual([(e["char"], e["state"] & 0x1F0D) for e in keys], [("a", 0), ("b", 0)])


@sealed_only
class Recorded(WithLab):
    OPTIONS = {"recorder": True}

    def rows(self):
        from screen_journal import Journal
        return Journal(str(self.lab.tmp / "journal")).events(newest=False, limit=5000)

    @unittest.skipUnless(os.path.isfile(CHROME), "needs Chrome")
    def test_what_a_page_of_the_users_opens_or_asks_is_not_recorded_either(self):
        # 2026-11-24, the review: a window that a page of the user's opened was journaled with its title and its picture
        # before it was known as theirs; so was a file dialog, for which the Agent 屏幕 window opened on the desktop; and
        # the page's host was in events.jsonl (bar_started), which goes to the system's journal.
        self.lab.pages["/opens"] = "<!doctype html><title>opens something</title><body style='margin:0;height:100vh' " \
            "onclick=\"window.open('/statement','l','width=420,height=360')\">click anywhere"
        self.lab.pages["/statement"] = "<!doctype html><title>account 12345 statement</title><body style='background:#f0f'>secret"
        self.lab.pages["/asks"] = "<!doctype html><title>asks for a file</title><body style='margin:0;height:100vh' " \
            "onclick=\"document.getElementById('f').click()\"><input type=file id=f>click anywhere"
        views = lambda: [c for c in self.lab.calls.read_text().split("\n") if c == "--background"] if self.lab.calls.exists() else []   # noqa: E731
        page = self.act(op="open_web", url=self.lab.base + "/opens", size=[900, 700])["card"]["id"]
        self.until(lambda: self.lab.card(page)["title"] == "opens something", what="the page")
        self.act(op="pointer", card=page, x=450, y=450, action="click")
        popup = self.until(lambda: next((c for c in self.lab.cards().values() if c.get("opener") == page), None), what="its own window")
        self.assertEqual((popup["owner"], popup["title"]), ("user", "account 12345 statement"))
        asks = self.act(op="open_web", url=self.lab.base + "/asks", size=[900, 700])["card"]["id"]
        self.until(lambda: self.lab.card(asks)["title"] == "asks for a file", what="the other page")
        windows = lambda: self.lab.ask(op="about", card=asks, deep=False)                                # noqa: E731
        before = self.lab.still(asks)[1]
        self.act(op="pointer", card=asks, x=450, y=450, action="click")

        def dialog():
            from PIL import ImageChops
            return ImageChops.difference(before, self.lab.still(asks)[1]).getbbox()
        self.until(dialog, 10, "the file dialog in the page's picture")
        time.sleep(3.0)
        rows = self.rows()
        text = json.dumps(rows, ensure_ascii=False)
        events = (self.lab.tmp / "events.jsonl").read_text()
        for word in ("12345", "statement", "opens something", "asks for a file", "127.0.0.1"):
            self.assertNotIn(word, text)
            self.assertNotIn(word, events)
        self.assertEqual([r for r in rows if r["kind"] == "change"], [])
        named = {r.get("card") for r in rows if r["kind"] == "window"}
        self.assertEqual({n for n in named if not str(n).startswith("panel:")}, set(), named)
        self.assertEqual(views(), [])
        self.assertEqual([e for e in self.lab.told("agent_window")], [])
        for card in (popup["id"], asks, page):
            self.lab.ask(op="close", card=card)

    def test_what_the_user_does_in_their_own_card_is_not_recorded_until_an_agent_holds_it(self):
        answer = self.lab.ask(op="open_app", argv=["xterm", "-T", "very private words", "-e", "sh", "-c", "while read x; do echo $x; done"],
                              size=[600, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.act(op="pointer", card=card, x=100, y=100, action="click")
        self.act(op="text", card=card, text="nothing of this\n")
        time.sleep(4.0)
        mine = [r for r in self.rows() if card in json.dumps(r) or "private" in json.dumps(r)]
        self.assertEqual([r for r in mine if r["kind"] == "change"], [])
        self.assertNotIn("very private words", json.dumps(self.rows(), ensure_ascii=False))
        self.assertIn("window_opened", [r.get("change") for r in mine])
        self.act(op="hand_over", card=card, session="ses_agent")
        self.until(lambda: self.lab.ask(op="text", card=card, text="by the agent\n", by="agent")["ok"], what="the agent types")
        self.until(lambda: [r for r in self.rows() if r["kind"] == "change" and r.get("owner") == f"panel:{card}"], 15, "its work is recorded")
        self.act(op="close", card=card, force=True)


if __name__ == "__main__":
    unittest.main()
