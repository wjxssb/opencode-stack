"""A mirror card's picture follows the window (run with sealed.sh): what the desktop says has changed is drawn at once and
only there, a window that stands still is not read again, and a part drawn alone fits the picture around it.

2026-12-22: mirror_host.py asked for the desktop's change notices without the protocol's handshake, the X server refused
(host.log: "major_opcode = 143, minor_opcode = 1"), and a card showed its window as it was at the last look: one picture
a second, each of them all of the window read and made smaller again (11 % of a processor for a card nobody touched)."""
import json, os, random, signal, subprocess, sys, threading, time, types, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mirror_host  # noqa: E402
from test_mirror_host import MirrorHost, until  # noqa: E402
from test_view_host import grab, windows  # noqa: E402

BLUE = (0x22, 0x66, 0xCC)       # the stand-in window's colour (testkit_window.py 2266cc)


class Shrunk(unittest.TestCase):
    """mirror_host.shrunk: a part of the smaller picture is the same pixels as that part of the whole."""

    def picture(self, size, seed):
        from PIL import Image, ImageDraw
        rng = random.Random(seed)
        image = Image.new("RGB", size, (240, 240, 236))
        d = ImageDraw.Draw(image)
        for _ in range(400):
            x, y = rng.randrange(size[0]), rng.randrange(size[1])
            d.rectangle([x, y, x + rng.randrange(1, 90), y + rng.randrange(1, 40)],
                        fill=tuple(rng.randrange(256) for _ in range(3)))
            d.line([x, y, x + rng.randrange(-200, 200), y + rng.randrange(-60, 60)], fill=(0, 0, 0), width=1)
        return image

    def test_a_part_is_the_whole_s_pixels(self):
        from PIL import ImageChops
        rng = random.Random(7)
        # (the window and the card of 2026-12-22; whole pixels averaged 2 and 3 to one; none averaged; an odd size)
        for source, size in (((3708, 2096), (1600, 904)), ((1907, 1031), (571, 309)), ((1000, 700), (640, 448)),
                             ((1601, 901), (1001, 563))):
            image = self.picture(source, source[0])
            whole = mirror_host.shrunk(image, size)
            self.assertEqual(whole.size, size)
            for _ in range(12):
                x0, y0 = rng.randrange(size[0] - 1), rng.randrange(size[1] - 1)
                x1, y1 = rng.randrange(x0 + 1, size[0] + 1), rng.randrange(y0 + 1, size[1] + 1)
                part = mirror_host.shrunk(image, size, (x0, y0, x1, y1))
                self.assertEqual(part.size, (x1 - x0, y1 - y0))
                # (PIL takes the box of a resize as single-precision numbers: where a part begins is rounded otherwise
                # than where the whole does, and a pixel in a thousand comes out one step of 255 away, hardly ever two)
                away = ImageChops.difference(part, whole.crop((x0, y0, x1, y1)))
                self.assertLessEqual(max(high for _, high in away.getextrema()), 2, f"{source} to {size}, part {(x0, y0, x1, y1)}")
                differing = sum(1 for pixel in away.getdata() if max(pixel))
                self.assertLessEqual(differing, max(3, part.size[0] * part.size[1] // 100), f"{source} to {size}, part {(x0, y0, x1, y1)}")

    def test_a_change_reaches_no_further_than_reach(self):
        from PIL import ImageChops, ImageDraw
        rng = random.Random(11)
        for source, size in (((3708, 2096), (1600, 904)), ((1907, 1031), (571, 309)), ((1000, 700), (640, 448))):
            image = self.picture(source, source[1])
            before = mirror_host.shrunk(image, size)
            fx, fy = source[0] / size[0], source[1] / size[1]
            for _ in range(8):
                x, y = rng.randrange(source[0] - 2), rng.randrange(source[1] - 2)
                w, h = rng.randrange(1, min(300, source[0] - x)), rng.randrange(1, min(200, source[1] - y))
                changed = image.copy()
                ImageDraw.Draw(changed).rectangle([x, y, x + w - 1, y + h - 1], fill=(255, 0, 255))
                box = ImageChops.difference(before, mirror_host.shrunk(changed, size)).getbbox()
                if box is None:
                    continue
                reach = mirror_host.REACH
                self.assertGreaterEqual(box[0], int(x / fx) - reach)
                self.assertGreaterEqual(box[1], int(y / fy) - reach)
                self.assertLessEqual(box[2], int((x + w) / fx) + 1 + reach)
                self.assertLessEqual(box[3], int((y + h) / fy) + 1 + reach)

    def test_it_is_close_to_lanczos_alone(self):
        from PIL import Image, ImageChops, ImageStat
        image = self.picture((3708, 2096), 3)
        difference = ImageChops.difference(mirror_host.shrunk(image, (1600, 904)), image.resize((1600, 904), Image.LANCZOS))
        self.assertLess(sum(ImageStat.Stat(difference).mean) / 3, 4.0)

    def test_joined(self):
        self.assertIsNone(mirror_host.joined(None, None))
        self.assertEqual(mirror_host.joined(None, (1, 2, 3, 4)), (1, 2, 3, 4))
        self.assertEqual(mirror_host.joined((10, 10, 5, 5), (0, 12, 4, 20)), (0, 10, 15, 22))


class Pictures(MirrorHost):
    def test_mirror(self):
        pass                                        # (the inherited walk-through runs once, in MirrorHost)

    def test_program_closed_ends_the_mirror(self):
        pass

    def paint(self, x, y, w, h, colour, window=None):
        """Something drawn into the stand-in window (or another) by another client: a part of it changes, as when a program
        draws."""
        from Xlib import display
        d = display.Display(self.desk)
        try:
            window = d.create_resource_object("window", window or self.wechat)
            gc = window.create_gc(foreground=colour)
            window.fill_rectangle(gc, x, y, w, h)
            d.sync()
        finally:
            d.close()

    def ended(self, proc):
        """The host ended: what it says at its end (how often it read all, a part or nothing of the window, and how
        often it drew all or a part of the card), and all it said."""
        proc.send_signal(signal.SIGTERM)
        proc.wait(10)
        out = Path(os.environ.get("OUT", str(self.tmp))) / "host.out"
        said = [json.loads(line) for line in out.read_text().splitlines() if line.startswith("{")]
        return next(r for r in said if r.get("event") == "mirror_end"), out.read_text()

    def end(self, proc):
        record, said = self.ended(proc)
        return record["reads"], said

    def test_what_changes_is_drawn_at_once_and_only_there(self):
        proc, card, cx, cy = self.host()
        until(lambda: grab(self.agent, (cx + 300, cy + 200, 1, 1)).getpixel((0, 0)) == BLUE, what="the window in the card")
        time.sleep(0.3)
        began = time.monotonic()
        self.paint(100, 80, 60, 40, 0xFF8800)
        until(lambda: grab(self.agent, (cx + 120, cy + 100, 1, 1)).getpixel((0, 0)) == (0xFF, 0x88, 0x00), 0.5,
              what="the change in the card well before the next look (once a second)")
        took = time.monotonic() - began
        card_now = grab(self.agent, (cx, cy, 700, 500))
        self.assertEqual(card_now.getpixel((99, 79)), BLUE)
        self.assertEqual(card_now.getpixel((100, 80)), (0xFF, 0x88, 0x00))
        self.assertEqual(card_now.getpixel((159, 119)), (0xFF, 0x88, 0x00))
        self.assertEqual(card_now.getpixel((160, 120)), BLUE)
        reads, said = self.end(proc)
        self.assertNotIn("X protocol error", said)
        self.assertGreaterEqual(reads["part"], 1, f"{reads}: the change was read as a part ({took:.2f} s)")
        self.assertLessEqual(reads["all"], 2, f"{reads}: all of the window was read again for a small change")

    def test_a_window_that_stands_still_is_not_read_again(self):
        proc, card, cx, cy = self.host()
        until(lambda: grab(self.agent, (cx + 300, cy + 200, 1, 1)).getpixel((0, 0)) == BLUE, what="the window in the card")
        self.paint(10, 10, 20, 20, 0x00AA00)                  # the desktop's notices come for this window
        until(lambda: grab(self.agent, (cx + 15, cy + 15, 1, 1)).getpixel((0, 0)) == (0x00, 0xAA, 0x00), what="the change")

        def cpu():
            fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        before = cpu()
        time.sleep(5.2)                                       # five looks (LOOK is one second) at a window that stands still:
                                                              # the first reads the change once more, the others nothing
        used = cpu() - before
        stamp = (self.dir / "refreshed").stat().st_mtime
        self.assertLess(time.time() - stamp, 2.5, "the card is still said to be fresh while nothing changes")
        reads, _ = self.end(proc)
        self.assertGreaterEqual(reads["none"], 3, f"{reads}: looks that read nothing")
        self.assertLessEqual(reads["all"], 2, f"{reads}: all of the window read again though nothing was said to change")
        self.assertLess(used, 0.25, f"{used:.2f} s of CPU in 5 s for a window that stands still")

    def test_a_part_fits_the_smaller_picture_around_it(self):
        from PIL import Image, ImageChops, ImageDraw
        # A card smaller than the window by no whole number: 700x500 in 301x215
        proc, card, cx, cy = self.host("--width", "301", "--height", "215")
        scale, ox, oy, w, h = mirror_host.fit((700, 500), (301, 215))
        self.assertLess(scale, 1.0)
        middle = (cx + ox + w // 2, cy + oy + h // 2, 1, 1)
        until(lambda: grab(self.agent, middle).getpixel((0, 0)) == BLUE, what="the window in the card")
        model = Image.new("RGB", (700, 500), BLUE)
        for n, (x, y, bw, bh, colour) in enumerate(((333, 217, 41, 29, 0xFFFFFF), (3, 5, 120, 9, 0x101010),
                                                    (590, 430, 110, 70, 0xCC2244), (201, 301, 1, 1, 0xFFFF00))):
            self.paint(x, y, bw, bh, colour)
            ImageDraw.Draw(model).rectangle([x, y, x + bw - 1, y + bh - 1],
                                            fill=((colour >> 16) & 255, (colour >> 8) & 255, colour & 255))
            expected = mirror_host.shrunk(model, (w, h))

            def same():
                got = grab(self.agent, (cx + ox, cy + oy, w, h))
                return max(high for _, high in ImageChops.difference(got, expected).getextrema()) <= 1
            until(same, 3, what=f"change {n} in the card as the whole picture made smaller has it")
        reads, _ = self.end(proc)
        self.assertGreaterEqual(reads["part"], 3, f"{reads}")

    def test_a_dialog_that_went_leaves_the_window_as_it_is(self):
        # A dialog lying over the window is drawn over a copy of the kept picture, never into it: nothing tells the host
        # that the window's own pixels under it "changed back" when it goes.
        from Xlib import display
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 2)             # a middle press: a dialog of the program (magenta)
        until(lambda: any(t not in ("微信", "terminal") for t in windows(self.desk)), what="the dialog on the desktop")
        dialog = next(v for t, v in windows(self.desk).items() if t not in ("微信", "terminal"))
        wechat = windows(self.desk)["微信"]
        at = (dialog["x"] - wechat["x"] + 20, dialog["y"] - wechat["y"] + 20)
        if not (0 <= at[0] < 700 and 0 <= at[1] < 500):
            self.skipTest("the dialog does not lie over the window on this desktop")
        until(lambda: grab(self.agent, (cx + at[0], cy + at[1], 1, 1)).getpixel((0, 0)) == (0xAA, 0x22, 0xAA), 5,
              what="the dialog in the card")
        d = display.Display(self.desk)
        try:
            d.create_resource_object("window", dialog["id"]).unmap()
            d.sync()
        finally:
            d.close()
        until(lambda: all(t in ("微信", "terminal") for t in windows(self.desk)), what="the dialog gone from the desktop")
        beside = grab(self.agent, (cx + 650, cy + 450, 1, 1)).getpixel((0, 0))       # the window, where no dialog was
        self.assertNotEqual(beside, (0xAA, 0x22, 0xAA))
        until(lambda: grab(self.agent, (cx + at[0], cy + at[1], 1, 1)).getpixel((0, 0)) == beside, 5,
              what="the window's own colour again where the dialog was")

    def test_an_open_dialog_that_stands_still_is_not_drawn_again(self):
        # A dialog is read at every look (LOOK_OPEN: the desktop reports the window's changes, not its dialogs'), and
        # the card was drawn again whole each time: four times a second for as long as a dialog stayed open.
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 2)             # a middle press: a dialog of the program (magenta)
        until(lambda: any(t not in ("微信", "terminal") for t in windows(self.desk)), what="the dialog on the desktop")
        dialog = next(v for t, v in windows(self.desk).items() if t not in ("微信", "terminal"))
        wechat = windows(self.desk)["微信"]
        at = (dialog["x"] - wechat["x"] + 20, dialog["y"] - wechat["y"] + 20)
        if not (0 <= at[0] < 700 and 0 <= at[1] < 500):
            self.skipTest("the dialog does not lie over the window on this desktop")
        until(lambda: grab(self.agent, (cx + at[0], cy + at[1], 1, 1)).getpixel((0, 0)) == (0xAA, 0x22, 0xAA), 5,
              what="the dialog in the card")
        looks = 16
        time.sleep(looks * mirror_host.LOOK_OPEN)
        self.assertEqual(grab(self.agent, (cx + at[0], cy + at[1], 1, 1)).getpixel((0, 0)), (0xAA, 0x22, 0xAA))
        record, _ = self.ended(proc)
        self.assertLessEqual(record["draws"]["all"], 6, f"{record}: the card drawn whole again though nothing changed in {looks} looks")

    def beside_a_dialog(self, press, *room):
        """What changes in the window, or in the dialog open over it, is drawn alone, and the card shows both as they lie on
        the desktop after each change. PRESS: where in the card the dialog is opened."""
        from PIL import Image, ImageChops
        from Xlib import X, display
        proc, card, cx, cy = self.host("--width", str(room[0]), "--height", str(room[1]))
        middle = (cx + room[0] // 2, cy + room[1] // 2, 1, 1)
        until(lambda: grab(self.agent, middle).getpixel((0, 0)) == BLUE, what="the window in the card")
        self.xdotool(self.agent, "mousemove", cx + press[0], cy + press[1])
        self.xdotool(self.agent, "click", 2)             # a middle press: a dialog of the program (magenta)

        def there():
            return {t: v for t, v in windows(self.desk).items() if t != "terminal"}
        dialog = until(lambda: next((v["id"] for t, v in there().items() if t != "微信"), None), what="the dialog on the desktop")
        time.sleep(0.5)
        off = mirror_host.BACKDROP

        def own(window, w, h):
            """A window's own pixels: without its frame, and with what lies under another (the host has it redirected)."""
            d = display.Display(self.desk)
            try:
                raw = d.create_resource_object("window", window).get_image(0, 0, w, h, X.ZPixmap, 0xFFFFFFFF)
                return Image.frombytes("RGB", (w, h), raw.data, "raw", "BGRX")
            finally:
                d.close()

        def expected():
            found = there()
            at, sizes = found["微信"], {found["微信"]["id"]: (700, 500), dialog: (160, 120)}
            shown = sorted(found.values(), key=lambda v: v["id"] == dialog)            # the dialog last: on top
            boxes = [(v["x"] - at["x"], v["y"] - at["y"], *sizes[v["id"]]) for v in shown]
            x, y = min(b[0] for b in boxes), min(b[1] for b in boxes)
            box = (x, y, max(b[0] + b[2] for b in boxes) - x, max(b[1] + b[3] for b in boxes) - y)
            image = Image.new("RGB", box[2:], ((off >> 16) & 255, (off >> 8) & 255, off & 255))
            for v, b in zip(shown, boxes):
                image.paste(own(v["id"], b[2], b[3]), (b[0] - x, b[1] - y))
            scale, ox, oy, w, h = mirror_host.place((700, 500), box, room)
            return (image if scale == 1.0 else mirror_host.shrunk(image, (w, h))), (ox, oy, w, h), boxes[-1]

        def same():
            want, (ox, oy, w, h), _ = expected()
            got = grab(self.agent, (cx + ox, cy + oy, w, h))
            return max(high for _, high in ImageChops.difference(got, want).getextrema()) <= 1
        until(same, 5, what="the window and its dialog in the card")
        _, _, (dx, dy, dw, dh) = expected()
        changes = [(20, 20, 60, 40, 0xFF8800, None),                                       # away from the dialog
                   (max(0, dx - 30), max(0, dy - 20), 90, 70, 0x00AA00, None),             # half under it
                   (dx + 40, dy + 30, 30, 20, 0xFFFF00, None),                             # all under it: nothing to see
                   (10, 10, 50, 30, 0xFFFFFF, dialog), (0, 0, 160, 120, 0x303030, dialog),  # the dialog's own
                   (5, 300, 200, 100, 0x8800FF, None)]
        for n, (x, y, w, h, colour, window) in enumerate(changes):
            self.paint(x, y, w, h, colour, window)
            time.sleep(0.4)                              # (longer than LOOK_OPEN: a dialog is looked at, not watched)
            until(same, 3, what=f"change {n} in the card as it is on the desktop")
        d = display.Display(self.desk)
        try:
            d.create_resource_object("window", dialog).unmap()
            d.sync()
        finally:
            d.close()
        until(lambda: len(there()) == 1, what="the dialog gone from the desktop")
        until(same, 3, what="the window alone, with what was drawn under the dialog")
        record, said = self.ended(proc)
        self.assertNotIn("Traceback", said)
        # All of it when it was shown first, for the notices' first look, when the dialog came and when it went
        self.assertLessEqual(record["draws"]["all"], 6, f"{record}")
        self.assertGreaterEqual(record["draws"]["part"], len(changes) - 1, f"{record}")

    def test_a_change_beside_an_open_dialog_is_drawn_alone(self):
        self.beside_a_dialog((200, 150), 700, 500)

    def test_a_change_beside_a_dialog_that_reaches_beyond_the_window_is_drawn_alone(self):
        self.beside_a_dialog((310, 215), 333, 238)       # a card smaller than the window by no whole number

    # ---- one look after another, in this process ------------------------------------------------------------------
    def mirror(self, **more):
        """A mirror whose looks this test makes itself, one at a time: (it, where its card is on the agent screen)."""
        words = dict(dir=str(self.dir), title="微信 · panel-mirror1", host_display=self.agent, host_xauthority="", window=self.wechat,
                     source_display=self.desk, source_xauthority="", width=700, height=500, replaces="", handover=False)
        m = mirror_host.Mirror(types.SimpleNamespace(**{**words, **more}))
        self.addCleanup(m.close)
        card = until(lambda: windows(self.agent).get(words["title"]), what="the card's window")
        time.sleep(0.3)
        return m, card["x"], card["y"]

    def at(self, m, x, y):
        """What the agent screen shows there once all this mirror has drawn is on it."""
        m.dst.sync()
        return grab(self.agent, (x, y, 1, 1)).getpixel((0, 0))

    def unsaid(self, m):
        """What the desktop has said of the window since the last look is thrown away, as if it had said nothing."""
        for _ in range(2):
            m.src.sync()
            m.read_desktop()
            m.src.damage_subtract(m.damage)
        m.hurt = None

    def test_what_a_look_between_two_drawings_finds_is_drawn(self):
        # An agent's press is checked against the window as it is at that moment (verify_expect): a look that draws
        # nothing. What it found new was taken for drawn, and the card showed the old dialog, said to be fresh.
        m, cx, cy = self.mirror()
        self.xdotool(self.desk, "windowactivate", "--sync", self.wechat)
        main = windows(self.desk)["微信"]
        self.xdotool(self.desk, "mousemove", main["x"] + 200, main["y"] + 150)
        self.xdotool(self.desk, "click", 2)              # a middle press: a dialog of the program (magenta)
        dialog = until(lambda: next((v for t, v in windows(self.desk).items() if t not in ("微信", "terminal")), None), what="the dialog")
        self.xdotool(self.desk, "windowmove", "--sync", dialog["id"], main["x"] + 60, main["y"] + 60)
        time.sleep(0.3)

        def middle():
            now = next(v for v in windows(self.desk).values() if v["id"] == dialog["id"])
            return cx + now["x"] - main["x"] + 80, cy + now["y"] - main["y"] + 60
        magenta, first = (0xAA, 0x22, 0xAA), middle()
        self.assertTrue(m.paint())
        self.assertEqual(self.at(m, *first), magenta)
        self.xdotool(self.desk, "windowmove", "--sync", dialog["id"], main["x"] + 400, main["y"] + 300)
        time.sleep(0.3)
        self.assertNotEqual(middle(), first)
        self.unsaid(m)                                   # (GNOME keeps every window's pixels: the window under a dialog
                                                         # does not change when that one moves, and nothing is said of it)
        self.assertIsNotNone(m.card_canvas())            # the look in between
        self.assertTrue(m.paint())
        self.assertEqual(self.at(m, *middle()), magenta, "the dialog where it is now")
        self.assertNotEqual(self.at(m, *first), magenta, "nothing of it where it was")
        self.paint(0, 0, 160, 120, 0x303030, dialog["id"])
        self.assertIsNotNone(m.card_canvas())
        self.assertTrue(m.paint())
        self.assertEqual(self.at(m, *middle()), (0x30, 0x30, 0x30), "the dialog as it is now")

    def test_a_window_not_shown_any_more_is_not_said_to_be_fresh(self):
        # Minimized where that takes the window off the screen: nothing is said about its pixels, and they cannot be read.
        m, cx, cy = self.mirror()
        self.assertTrue(m.paint())
        self.xdotool(self.desk, "windowminimize", "--sync", self.wechat)
        until(lambda: not m.viewable(), what="the window off the screen")
        self.assertFalse(m.withdrawn(), "minimized, not put away in the tray")
        self.assertFalse(m.paint(), "the last picture kept, and not said to be the window as it is now")
        self.assertEqual(self.at(m, cx + 300, cy + 200), BLUE)
        self.xdotool(self.desk, "windowactivate", "--sync", self.wechat)
        self.paint(100, 80, 60, 40, 0xFF8800)
        until(m.paint, what="a fresh picture again")
        self.assertEqual(self.at(m, cx + 120, cy + 100), (0xFF, 0x88, 0x00))

    def test_what_was_read_at_a_notice_is_read_once_more(self):
        # As when the graphics card finishes a change after the desktop has said it: the end of it comes without a word.
        m, cx, cy = self.mirror()
        m.paint()
        self.paint(100, 80, 60, 40, 0xFF8800)
        m.paint()
        self.paint(100, 80, 60, 40, 0x00AA00)
        self.unsaid(m)
        m.paint()
        self.assertEqual(self.at(m, cx + 120, cy + 100), (0xFF, 0x88, 0x00), "(what was read when it was said)")
        time.sleep(mirror_host.LOOK)
        m.paint()
        self.assertEqual(self.at(m, cx + 120, cy + 100), (0x00, 0xAA, 0x00), "the end of the change, a look later")
        before = dict(m.reads)
        for _ in range(2):
            time.sleep(mirror_host.LOOK)
            m.paint()
        self.assertEqual(m.reads, {**before, "none": before["none"] + 2}, "read once more, not for ever")

    def test_a_card_that_takes_over_is_drawn_once_it_is_shown(self):
        # The window manager may show the new card after its first picture was drawn, and the host before it may need a
        # while to go: the word that the window is shown was read then and thrown away, and the card stayed empty.
        from Xlib import display
        old = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(flush=True); time.sleep(1.5)"],
                               stdout=subprocess.PIPE)
        self.procs.append(old)
        old.stdout.readline()
        m, _, _ = self.mirror(replaces=f"{old.pid}:{mirror_host.start_of(old.pid)}:0x1")
        old.stdout.close()
        m.host.unmap()
        m.dst.sync()

        def shown():
            d = display.Display(self.agent)
            d.create_resource_object("window", m.host.id).map()
            d.sync()
            d.close()
        later = threading.Timer(0.4, shown)
        later.start()
        self.assertIsNone(m.take_over([]))
        later.join()
        self.assertTrue(m.dirty, "drawn at once, not at the next look")
        m.paint()
        card = until(lambda: windows(self.agent).get("微信 · panel-mirror1"), what="the card's window")
        self.assertEqual(self.at(m, card["x"] + 300, card["y"] + 200), BLUE)

    def test_a_window_that_changes_all_the_time_is_followed(self):
        # (its own class would start the stand-in with --tick; here another client repaints all of it, 20 times a second)
        proc, card, cx, cy = self.host()
        until(lambda: grab(self.agent, (cx + 300, cy + 200, 1, 1)).getpixel((0, 0)) == BLUE, what="the window in the card")
        seen, end, n = set(), time.monotonic() + 2.0, 0
        while time.monotonic() < end:
            n += 1
            self.paint(0, 0, 700, 500, 0x400000 + (n * 0x030303 & 0xFFFFFF))
            time.sleep(0.05)
            seen.add(grab(self.agent, (cx + 300, cy + 200, 1, 1)).getpixel((0, 0)))
        self.assertGreaterEqual(len(seen), 12, f"{len(seen)} different pictures in the card in 2 s of {n} changes")


if __name__ == "__main__":
    unittest.main()
