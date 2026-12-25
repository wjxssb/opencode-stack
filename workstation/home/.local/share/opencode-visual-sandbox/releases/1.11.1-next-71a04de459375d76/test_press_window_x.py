"""private_layout.window_at asks a real X server which top-level window holds a root point (require_window)."""
import shutil
import subprocess
import unittest

from Xlib import X, display

import private_layout


@unittest.skipUnless(shutil.which('Xvfb'), 'requires a private Xvfb server')
class WindowAt(unittest.TestCase):
    def setUp(self):
        self.xvfb = subprocess.Popen(['Xvfb', '-displayfd', '1', '-screen', '0', '1200x800x24', '-nolisten', 'tcp'],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(self.close_xvfb)
        self.number = int(self.xvfb.stdout.readline())
        self.d = display.Display(f':{self.number}')
        self.addCleanup(self.d.close)
        self.root = self.d.screen().root

    def close_xvfb(self):
        self.xvfb.terminate()
        self.xvfb.wait(5)
        self.xvfb.stdout.close()

    def window(self, x, y, w, h, border=0, override=False, cls=X.InputOutput, mapped=True):
        win = self.root.create_window(x, y, w, h, border, 0 if cls == X.InputOnly else self.d.screen().root_depth,
                                      window_class=cls, override_redirect=override,
                                      **({} if cls == X.InputOnly else {'background_pixel': self.d.screen().white_pixel}))
        if mapped:
            win.map()
        self.d.sync()
        return win

    def test_the_round4_calculator_geometry(self):
        self.window(487, 209, 226, 394)
        self.assertEqual(private_layout.window_at(self.number, 650, 550), (True, []))     # G6
        self.assertEqual(private_layout.window_at(self.number, 650, 650), (False, [[487, 209, 226, 394]]))  # G7
        self.assertEqual(private_layout.window_at(self.number, 750, 550), (False, [[487, 209, 226, 394]]))  # H6
        self.assertEqual(private_layout.window_at(self.number, 712, 602)[0], True)       # last pixel inside
        self.assertEqual(private_layout.window_at(self.number, 713, 602)[0], False)      # first pixel outside

    def test_border_popup_and_unmapped_windows(self):
        self.window(100, 100, 50, 50, border=3)
        self.window(400, 100, 80, 120, override=True)            # a menu: override-redirect, not a client
        hidden = self.window(700, 100, 80, 80, mapped=False)
        self.assertTrue(private_layout.window_at(self.number, 101, 101)[0])          # on the border (the outer corner is at x, y)
        self.assertFalse(private_layout.window_at(self.number, 99, 99)[0])
        self.assertTrue(private_layout.window_at(self.number, 420, 150)[0])          # on the popup
        hit, frames = private_layout.window_at(self.number, 720, 120)               # where the unmapped one would be
        self.assertFalse(hit)
        self.assertEqual(frames, [[100, 100, 56, 56], [400, 100, 80, 120]])
        hidden.map()
        self.d.sync()
        self.assertTrue(private_layout.window_at(self.number, 720, 120)[0])

    def test_an_input_only_window_counts_as_a_hit_but_is_not_listed(self):
        self.window(0, 0, 50, 50, cls=X.InputOnly)
        self.window(600, 0, 50, 50)
        self.assertEqual(private_layout.window_at(self.number, 10, 10), (True, []))
        self.assertEqual(private_layout.window_at(self.number, 300, 300), (False, [[600, 0, 50, 50]]))

    def test_an_unreachable_display_is_not_called_bare(self):
        self.assertEqual(private_layout.window_at(self.number + 4000, 1, 1), (True, []))


if __name__ == '__main__':
    unittest.main()
