"""Check the Xdnd feedback exception against independently observed native X events."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from Xlib import X, Xatom, display
from Xlib.ext import xinput

from pointer_gesture import Changed, PrivatePointer, RawTransitions


@unittest.skipUnless(shutil.which('Xvfb'), 'requires a private Xvfb server')
class NativeDragVisibility(unittest.TestCase):
    start = (105, 105)
    next = (113, 106)

    def setUp(self):
        self.xvfb = subprocess.Popen(['Xvfb', '-displayfd', '1', '-screen', '0', '420x300x24', '-nolisten', 'tcp'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(self.close_xvfb)
        number = int(self.xvfb.stdout.readline())
        self.app, self.other, self.observer = [display.Display(f':{number}') for _ in range(3)]
        for conn in (self.app, self.other, self.observer):
            self.addCleanup(conn.close)
        self.root = self.app.screen().root
        self.main = self.window(self.app, 20, 20, 350, 220)
        self.main.map()
        self.root.change_property(self.app.intern_atom('_NET_ACTIVE_WINDOW'), Xatom.WINDOW, 32, [self.main.id])
        self.main.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.app.sync()
        self.pointer = PrivatePointer(number, 1)
        self.addCleanup(self.pointer.display.close)
        self.pointer.initialize()
        self.raw = RawTransitions(self.observer, (xinput.RawButtonPress, xinput.RawButtonRelease, xinput.RawMotion))
        with self.pointer.locked():
            self.pointer.move(self.start)
        self.raw.drain()

    def close_xvfb(self):
        self.xvfb.terminate()
        self.xvfb.wait(5)
        self.xvfb.stdout.close()

    def window(self, conn, x, y, width, height, override=False):
        return conn.screen().root.create_window(x, y, width, height, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent, override_redirect=override)

    def overlay(self, conn=None, kind='DND', where=(100, 100, 32, 32), override=True, mapped=True):
        conn = conn or self.app
        w = self.window(conn, *where, override=override)
        w.change_property(conn.intern_atom('_NET_WM_WINDOW_TYPE'), Xatom.ATOM, 32, [conn.intern_atom('_NET_WM_WINDOW_TYPE_' + kind)])
        if mapped:
            w.map()
        conn.sync()
        return w

    def claim(self, conn=None):
        conn = conn or self.app
        owner = self.window(conn, -30, -30, 1, 1)
        atom = conn.intern_atom('XdndSelection')
        owner.set_selection_owner(atom, X.CurrentTime)
        conn.sync()
        self.assertEqual(conn.get_selection_owner(atom), owner)

    def press(self):
        with self.pointer.locked():
            self.pointer.press()
        self.assertEqual(self.raw.drain(), [(1, xinput.RawButtonPress)])

    def position(self):
        state = self.observer.screen().root.query_pointer()
        return (state.root_x, state.root_y, bool(state.mask & X.Button1Mask))

    def attempt(self, target=None, accept=False):
        target = target or self.next
        before = self.position()
        self.assertEqual(self.raw.drain(), [])
        with self.pointer.locked():
            if accept:
                self.pointer.move(target)
            else:
                with self.assertRaises(Changed):
                    self.pointer.move(target)
        after, observed = self.position(), self.raw.drain()
        if accept:
            self.assertEqual(after, (*target, before[2]))
            self.assertEqual(observed, [(0, xinput.RawMotion)])
        else:
            self.assertEqual(after, before)
            self.assertEqual(observed, [])
        with self.pointer.locked():
            released = self.pointer.release()
        released_events = self.raw.drain()
        self.assertEqual(released, before[2])
        self.assertEqual(released_events, [(1, xinput.RawButtonRelease)] if before[2] else [])
        self.assertFalse(self.position()[2])
        if os.environ.get('XDND_FIXTURE_RECEIPT'):
            receipt = {'case': self._testMethodName, 'accepted': accept, 'physical_before': before, 'physical_after': after,
                       'native_events_during_action': observed, 'native_events_during_own_release': released_events}
            with Path(os.environ['XDND_FIXTURE_RECEIPT']).open('a') as log:
                log.write(json.dumps(receipt) + '\n')

    def test_matching_owned_drag_icon(self):
        self.press()
        self.claim()
        self.overlay()
        self.attempt(accept=True)

    def test_no_owned_down(self):
        self.claim()
        self.overlay()
        self.attempt()

    def test_preexisting_unmapped_icon(self):
        self.claim()
        icon = self.overlay(mapped=False)
        self.press()
        icon.map()
        self.app.sync()
        self.attempt()

    def test_foreign_drag_icon(self):
        self.press()
        self.claim()
        self.overlay(self.other)
        self.attempt()

    def test_foreign_selection_owner(self):
        self.press()
        self.claim(self.other)
        self.overlay()
        self.attempt()

    def test_unowned_selection(self):
        self.press()
        self.overlay()
        self.attempt()

    def test_ordinary_same_client_overlay(self):
        self.press()
        self.claim()
        self.overlay(kind='TOOLTIP')
        self.attempt()

    def test_managed_overlay(self):
        self.press()
        self.claim()
        self.overlay(override=False)
        self.attempt()

    def test_other_occluder_under_drag_icon(self):
        self.press()
        self.claim()
        self.overlay(self.other, kind='NORMAL')
        self.overlay()
        self.attempt()

    def test_other_occluder_above_drag_icon(self):
        self.press()
        self.claim()
        self.overlay()
        self.overlay(self.other, kind='NORMAL')
        self.attempt()

    def test_large_drag_icon(self):
        self.press()
        self.claim()
        self.overlay(where=(95, 95, 155, 160))
        self.attempt()

    def test_icon_away_from_physical_pointer(self):
        self.press()
        self.claim()
        self.overlay(where=(190, 100, 32, 32))
        self.attempt((195, 105))

    def test_icon_cannot_change_identity_mid_gesture(self):
        self.press()
        self.claim()
        self.overlay()
        with self.pointer.locked():
            self.pointer.move(self.next)
        self.assertEqual(self.raw.drain(), [(0, xinput.RawMotion)])
        self.overlay()
        self.attempt((114, 105))

    def test_focus_change_aborts_drag(self):
        self.press()
        self.claim()
        self.overlay()
        focus = self.overlay(self.other, kind='NORMAL', where=(370, 200, 20, 20))
        focus.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.other.sync()
        self.attempt()


if __name__ == '__main__':
    unittest.main()
