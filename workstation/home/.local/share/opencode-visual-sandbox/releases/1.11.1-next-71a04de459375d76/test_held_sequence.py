"""A lost parent pipe must return an owned key and button on a still-running display."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from Xlib import X, Xatom, XK, display

from composite_action import operations
from cu_step import Task
from held_pointer import Lease
from held_sequence import RemoteHand
from gesture_sequence import PRESS_S, compile_events


class SegmentContracts(unittest.TestCase):
    def test_resumed_modifier_is_part_of_a_native_save(self):
        tail = compile_events([{'op':'key_down','key':'s'},{'op':'key_up','key':'s'},{'op':'key_up','key':'ctrl'}],
                              initial=[('key','Control_L')])
        ops, _ = operations(tail, previous_keys=['Control_L'])
        self.assertEqual(ops[0], ('key',None,'ctrl+s'))

    @unittest.skipUnless(shutil.which('Xvfb'), 'requires an independent private X server')
    def test_parent_channel_closes_but_the_private_display_remains(self):
        self.ends(lambda worker: worker.stdin.close(), 'channel_closed', lambda final: final['release_confirmed'] and final['receipt']['cleanup_releases'])

    @unittest.skipUnless(shutil.which('Xvfb'), 'requires an independent private X server')
    def test_the_worker_is_killed(self):
        self.ends(lambda worker: worker.kill(), 'worker_unavailable', lambda final: final['confirmed_cleanup_releases'])

    def ends(self, how, reason, releases):
        proc = subprocess.Popen(['Xvfb','-displayfd','1','-screen','0','350x220x24','-nolisten','tcp'],
                                stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait,5)
        self.addCleanup(proc.terminate)
        number = int(proc.stdout.readline())
        app = display.Display(f':{number}')
        self.addCleanup(app.close)
        root = app.screen().root
        win = root.create_window(8,8,260,175,0,X.CopyFromParent,X.InputOutput,X.CopyFromParent,event_mask=X.KeyPressMask|X.KeyReleaseMask)
        win.map()
        root.change_property(app.intern_atom('_NET_ACTIVE_WINDOW'),Xatom.WINDOW,32,[win.id])
        win.set_input_focus(X.RevertToParent,X.CurrentTime)
        app.sync()
        ctrl = app.keysym_to_keycode(XK.string_to_keysym('Control_L'))
        def down():
            return (bool(app.query_keymap()[ctrl//8] & 1<<(ctrl%8)),bool(root.query_pointer().mask & X.Button1Mask))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{'OPENCODE_CU_STATE':directory}):
            Task('owned', root=directory)
            (Path(directory)/'control.json').write_text(json.dumps({'mode':'agent','epoch':2}))
            box = SimpleNamespace(display=number,root=directory,id='isolated')
            lease = Lease(box,'owned',2,'view',None,10000,(win.id,win.id),mode='sequence')
            try:
                hand = RemoteHand(lease,lease.request())
                events = compile_events([{'op':'move','x':50,'y':55}, {'op':'key_down','key':'a'}, {'op':'key_up','key':'a'},
                                         {'op':'key_down','key':'ctrl'}, {'op':'button_down','button':'left'}], allow_held=True)
                hand.prepare(events)
                hand.execute(events,lambda:None,lambda *_:None,lambda *_:None)
                self.assertEqual(down(),(True,True))
                # Each event goes to the worker on its own, and a tap is as long as in any other gesture.
                app.sync()
                pressed, released = [e.time for e in (app.next_event() for _ in range(app.pending_events())) if e.type in (X.KeyPress,X.KeyRelease)][:2]
                self.assertGreaterEqual(released-pressed, 1000*PRESS_S-2)
                # Closing the parent in the middle of a three-second event must interrupt that event.
                lease.send({'phase':'event','event':{'op':'wait','ms':3000}})
                time.sleep(.1)
                started = time.monotonic()
                how(lease.worker)
                final = lease.request()
                self.assertLess(time.monotonic()-started, 1)
                self.assertEqual(final['reason'],reason)
                self.assertEqual(releases(final),2)
                self.assertEqual(down(),(False,False))
            finally:
                lease.close()
                lease.worker.wait(5)
