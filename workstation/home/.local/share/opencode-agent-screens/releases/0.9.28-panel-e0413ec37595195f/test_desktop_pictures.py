"""The 「整个桌面」 card's host draws when what it shows changed, not at every pass (desktop_host.py, 2026-12-22: it read
all of the desktop joined into one answer at every look, and composed and compared its whole picture four times a second).

  python3 -B -m unittest test_desktop_pictures
"""
import itertools, os, sys, time, unittest

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import desktop_card  # noqa: E402
import desktop_host  # noqa: E402
from test_desktop_card import begin, end  # noqa: E402


class Bar(unittest.TestCase):
    def test_the_same_bar_is_the_same_picture(self):
        # Host.paint composes the card only when bar_shown (with the room, the desktop's picture and what could not be
        # read) differs from the last pass. So two moments with the same bar_shown must be the same picture: whatever
        # compose draws of the state or the time has to be in it.
        from PIL import Image
        now = 1_800_000_000.0
        room = (960, 600)
        picture = desktop_host.scaled(Image.new("RGB", (1920, 1080), (40, 90, 160)), room)
        fonts = desktop_host.Fonts()
        rows = {
            "nothing yet": [],
            "a step in progress": [begin(now - 3)],
            "a step in progress without a reason": [begin(now - 3, why="")],
            "done just now": [begin(now - 9), end(now - 2)],
            "stopped by the user": [begin(now - 9), end(now - 2, outcome="interrupted")],
            "called off": [begin(now - 9), end(now - 2, outcome="cancelled")],
            "not done": [begin(now - 9), end(now - 2, outcome="failed")],
            "no outcome said": [begin(now - 9), end(now - 2, outcome="")],
            "long ago": [begin(now - 5000), end(now - 4000)],
        }
        moments = [0.0, 0.2, 0.9, 1.1, 2.0, 7.5, 30.0, 59.0, 61.0, 125.0, 3700.0]
        same, other = 0, 0
        for (name, steps), pressed in itertools.product(rows.items(), (False, True, "left")):
            seen = {}
            for after in moments:
                at = now + after
                state = desktop_card.state(steps, at)
                bar = desktop_host.bar_shown(state, pressed, at)
                drawn = desktop_host.compose(room, picture, state, pressed, "", fonts, at).tobytes()
                if bar in seen:
                    same += 1
                    self.assertEqual(seen[bar], drawn, f"{name}, pressed {pressed!r}, {after} s on: the same bar {bar}, another picture")
                else:
                    other += 1
                    seen[bar] = drawn
        self.assertGreater(same, 20, "moments that share a bar (else this says nothing)")
        self.assertGreater(other, 40, "bars that differ")

    def test_the_bar_changes_when_the_card_does(self):
        # ...and a bar that says the same while the picture should change would leave the card behind: the seconds of a
        # step in progress, and a step that ended a while ago going back to the quiet row.
        now = 1_800_000_000.0
        running = [begin(now - 3)]
        self.assertNotEqual(desktop_host.bar_shown(desktop_card.state(running, now), False, now),
                            desktop_host.bar_shown(desktop_card.state(running, now + 1), False, now + 1))
        ended = [begin(now - 9), end(now - 2)]
        late = now + desktop_card.DONE_SHOWN + 1
        self.assertNotEqual(desktop_host.bar_shown(desktop_card.state(ended, now), False, now),
                            desktop_host.bar_shown(desktop_card.state(ended, late), False, late))
        self.assertNotEqual(desktop_host.bar_shown(desktop_card.state([], now), False, now),
                            desktop_host.bar_shown(desktop_card.state([], now), True, now))


if __name__ == "__main__":
    unittest.main()
