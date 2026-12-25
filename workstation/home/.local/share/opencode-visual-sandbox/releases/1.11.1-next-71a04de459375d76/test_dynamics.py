"""The tail after an input: what appeared and vanished after the step's screenshot (the 2026-12-09 target picture:
Submit → Loading 0.2 s → error dialog 0.5–0.7 s → page as before at 1.0 s), what blinks, what keeps moving."""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from PIL import Image, ImageDraw
import dynamics as D

W, H = 1600, 1000


def screen(t, caret=False, loading=(0.2, 1.0), dialog=(0.5, 0.7), spinner=False, ball=None):
    im = Image.new("RGB", (W, H), (240, 240, 240))
    d = ImageDraw.Draw(im)
    d.rectangle([100, 100, 1500, 160], fill=(40, 60, 120))                    # a header
    d.rectangle([700, 800, 900, 860], fill=(30, 120, 30))                     # Submit
    d.rectangle([200, 300, 900, 340], outline=(0, 0, 0), fill=(255, 255, 255))  # a text field
    if caret:
        d.rectangle([210, 305, 212, 335], fill=(0, 0, 0))
    if loading and loading[0] <= t < loading[1]:
        d.rectangle([600, 400, 1000, 520], fill=(200, 200, 255))              # "Loading…"
        d.rectangle([640, 440, 960, 480], fill=(60, 60, 160))
    if dialog and dialog[0] <= t < dialog[1]:
        d.rectangle([560, 360, 1040, 600], fill=(255, 255, 255), outline=(200, 0, 0), width=6)
        d.rectangle([600, 420, 1000, 460], fill=(200, 0, 0))                  # "Error E…"
    if spinner:
        on = int(t * 4) % 2
        d.rectangle([1400, 900, 1440, 940], fill=(0, 0, 0) if on else (240, 240, 240))
    if ball is not None:
        x = int(100 + t * 200)
        d.ellipse([x, 650, x + 60, 710], fill=(200, 50, 50))
    return im


def run(seconds=2.0, hz=10, **kw):
    times = [i / hz for i in range(int(seconds * hz) + 1)]
    frames = [D.small(screen(t, caret=(int(t * 2) % 2 == 0), **kw)) for t in times]
    return D.events(frames, times, (W, H), 0.0)


class Tail(unittest.TestCase):
    def test_the_dialog_after_the_settled_screenshot_is_found_with_its_time_and_place(self):
        s = run()
        flashes = [e for e in s["events"] if e["kind"] == "appeared_and_vanished"]
        dialog = [e for e in flashes if 0.45 <= e["from_s"] <= 0.55]
        self.assertEqual(len(dialog), 1, s["events"])
        e = dialog[0]
        self.assertLessEqual(abs(e["to_s"] - 0.7), 0.11)
        x, y, w, h = e["region"]
        self.assertTrue(x <= 560 and y <= 360 and x + w >= 1040 and y + h >= 600, e["region"])   # covers the dialog
        self.assertLess(w * h, 4 * 480 * 240)                                                    # and not the page

    def test_the_loading_state_that_ended_is_its_own_event(self):
        s = run()
        self.assertTrue(any(0.15 <= e["from_s"] <= 0.25 and abs(e["to_s"] - 1.0) <= 0.11 for e in s["events"]), s["events"])

    def test_a_blinking_caret_is_never_an_event(self):
        s = run(loading=None, dialog=None)
        self.assertEqual(s["events"], [])
        self.assertFalse(s["still_moving"])

    def test_a_spinner_blinks_and_is_reported_apart(self):
        s = run(loading=None, dialog=None, spinner=True)
        self.assertEqual(s["events"], [])
        self.assertTrue(s["blinking"])

    def test_motion_to_the_end_is_still_moving_and_asks_for_a_continuous_look(self):
        s = run(seconds=6.0, loading=None, dialog=None, ball=True)
        self.assertTrue(s["still_moving"])
        self.assertTrue(D.temporal_reasons(s))

    def test_a_single_dialog_needs_no_continuous_model(self):
        # one popup is one picture: Qwen reads its original pixels; the 9B model is not loaded for it
        s = run(loading=None)
        self.assertEqual(len(s["events"]), 1)
        self.assertEqual(D.temporal_reasons(s), [])

    def test_a_lasting_change_is_lasting_not_an_event(self):
        times = [i / 10 for i in range(20)]
        frames = [D.small(screen(t, loading=(0.3, 99), dialog=None)) for t in times]
        s = D.events(frames, times, (W, H), 0.0)
        self.assertEqual(s["events"], [])
        self.assertTrue(s["lasting"])


if __name__ == "__main__":
    unittest.main()
