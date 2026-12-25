"""Exercise the actual Unix channel, the control record and the serial device sender."""
import json
import os
from pathlib import Path
import queue
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

import card_view
import device_host
import proxy_pointer as wire


class BoundGestures(unittest.TestCase):
    room = (400, 800)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ("panel-" + "x" * 100)
        self.path.mkdir(mode=0o700)
        self.wid = 17
        self.card = SimpleNamespace(wid=self.wid, dir=str(self.path))
        self.control("human", 1)
        wire.publish_feed(self.root)
        self.dropped = []
        self.open_port()
        self.patch = card_view.encode_patches([((190, 390, 20, 20), Image.new("RGB", (20, 20), "green"), "same")])

    def open_port(self):
        self.port = wire.Port(self.path, self.wid, self.dropped.append)
        self.addCleanup(self.port.close)
        record = wire.identity(os.getpid()) | {"windows": [self.wid]} | self.port.record()
        (self.path / "host.json").write_text(json.dumps(record))

    def control(self, mode, epoch):
        (self.path / "control.json").write_text(json.dumps(dict(mode=mode, epoch=epoch)))

    def connect(self):
        c = wire.Client(self.card, "user")
        self.addCleanup(c.close)
        return c

    def issue(self, c, action="click", button=1, point=(200, 400)):
        c.submit(action, button, point, self.room, self.patch)

    def test_competing_clicks_do_not_borrow_another_frame_or_reply(self):
        a, b = self.connect(), self.connect()
        self.issue(a)
        self.issue(b, point=(204, 405))
        first = self.port.poll(self.room)
        self.assertEqual(first.data["point"], [200, 400])
        self.assertIsNone(self.port.poll(self.room))
        first.finish(False, "COVERED")
        second = self.port.poll(self.room)
        self.assertEqual(second.data["point"], [204, 405])
        first.finish(True)
        second.finish(True)
        self.assertEqual(a.result()["code"], "COVERED")
        self.assertTrue(b.result()["ok"])
        self.assertFalse((self.path / "expect.json").exists())
        self.assertFalse((self.path / "ack.json").exists())

    def test_cancellation_expiry_changed_control_and_resize_revoke_commit(self):
        for change in ("disconnected", "expired", "handover", "resize", "new_host"):
            with self.subTest(change):
                self.control("human", 1)
                c = self.connect()
                self.issue(c)
                port = self.port
                check = port.poll(self.room)
                self.assertTrue(check.valid(self.room))
                room = self.room
                if change == "disconnected":
                    c.close()
                elif change == "expired":
                    check.data["expires"] = time.monotonic() - 1
                elif change == "handover":
                    self.control("agent", 2)
                    self.control("human", 3)
                elif change == "resize":
                    room = (500, 900)
                else:
                    self.open_port()
                self.assertFalse(check.valid(room))
                check.finish(False)

    def test_duplicate_and_skipped_sequence_never_dispatch_another_step(self):
        for seq in (0, 2):
            c = self.connect()
            self.issue(c, "down")
            self.port.poll(self.room).finish(True)
            self.assertTrue(c.result()["ok"])
            c.seq = seq
            self.issue(c, "up")
            self.assertIsNone(self.port.poll(self.room))
        self.assertEqual(self.dropped, [1, 1])

    def test_noninteger_sequences_cannot_start_or_end_a_gesture(self):
        for seq in (True, 1.0):
            c = self.connect()
            send = wire.send
            with patch.object(wire, "send", side_effect=lambda sock, data: send(sock, {**data, "seq": seq})):
                self.issue(c, "down")
            self.assertIsNone(self.port.poll(self.room))
            self.assertIsNone(self.port.held)

    def test_unregistered_feed_and_old_host_must_not_receive_input(self):
        c = self.connect()
        (self.root / wire.FEED).unlink()
        self.issue(c)
        self.assertIsNone(self.port.poll(self.room))
        (self.path / "host.json").write_text('{"windows":[17],"verifies_expect":true}')
        self.assertIsNone(wire.advertised(self.card))

    def device(self):
        h = device_host.Host.__new__(device_host.Host)
        h.port = self.port
        self.port.cancel = h.cancel_pointer
        h.room, h.screen, h.serial = self.room, SimpleNamespace(size=self.room), "fake"
        h.inputs, h.guarded_down, h.down = queue.Queue(), None, None
        return h

    def test_device_never_commits_a_cancelled_drag(self):
        h, c = self.device(), self.connect()
        self.issue(c, "down")
        h.guarded_pointer(self.port.poll(self.room))
        self.assertTrue(c.result()["ok"])
        self.issue(c, "move", point=(220, 440))
        h.guarded_pointer(self.port.poll(self.room))
        self.assertTrue(c.result()["ok"])
        c.close()
        self.assertIsNone(self.port.poll(self.room))
        self.assertIsNone(h.guarded_down)
        self.assertTrue(h.inputs.empty())

    def test_device_rechecks_both_ends_and_holder_after_waiting(self):
        h, c = self.device(), self.connect()
        self.issue(c, "down")
        h.guarded_pointer(self.port.poll(self.room))
        self.assertTrue(c.result()["ok"])
        self.issue(c, "up", point=(210, 410))
        h.guarded_pointer(self.port.poll(self.room))
        item = h.inputs.get_nowait()

        def verify(exp):
            self.assertEqual(len(exp["patches"]), 2)
            self.control("agent", 2)
            return True

        h.verify_expect = verify
        with patch.object(device_host.device_card, "adb") as adb:
            self.assertEqual(h.commit_pointer(item), (False, "CHANGED"))
            adb.assert_not_called()

    def test_wheel_ticks_are_checked_individually(self):
        h = self.device()
        with patch.object(device_host.device_card, "adb", return_value=(0, "")) as adb:
            for fresh in [True, False]:
                h.verify_expect = lambda _: fresh
                c = self.connect()
                self.issue(c, "wheel", 4)
                h.guarded_pointer(self.port.poll(self.room))
                item = h.inputs.get_nowait()
                item["guard"].finish(*h.commit_pointer(item))
                self.assertEqual(c.result()["ok"], fresh)
            adb.assert_called_once()
            self.assertEqual(adb.call_args.args[3], "swipe")

    def test_serial_queue_and_screen_verification_do_not_lengthen_a_tap(self):
        h, c = self.device(), self.connect()
        self.issue(c, "down")
        h.guarded_pointer(self.port.poll(self.room))
        self.assertTrue(c.result()["ok"])
        self.issue(c, "up")
        h.guarded_pointer(self.port.poll(self.room))
        item = h.inputs.get_nowait()
        h.verify_expect = lambda _: True
        with patch.object(device_host.device_card, "adb", return_value=(0, "")) as adb, \
                patch.object(device_host.time, "monotonic", return_value=time.monotonic() + 0.75):
            item["guard"].finish(*h.commit_pointer(item))
            self.assertEqual(adb.call_args.args[3], "tap")

    def test_a_multiple_click_crosses_the_channel_once_and_only_for_clicks(self):
        c = self.connect()
        c.submit("click", 1, (200, 400), self.room, self.patch, clicks=2)
        request = self.port.poll(self.room)
        self.assertEqual(request.data["clicks"], 2)
        request.finish(True)
        self.assertTrue(c.result()["ok"])
        for action, count in [("click", 4), ("click", True), ("down", 2), ("wheel", 2)]:
            c = self.connect()
            c.submit(action, 4 if action == "wheel" else 1, (200, 400), self.room, self.patch, clicks=count)
            self.assertIsNone(self.port.poll(self.room))


class PointerReplies(unittest.TestCase):
    def test_a_drag_cannot_report_success_without_an_explicit_matching_ack(self):
        from unittest.mock import Mock
        channel = wire.Client.__new__(wire.Client)
        channel.sock = Mock()
        channel.seq, channel.channel, channel.end = 1, "current", time.monotonic() + 1
        good = {"channel": "current", "seq": 1, "ok": True, "code": None}
        for changes in ({"seq": True}, {"seq": 1.0}, {"ok": "false"}, {"ok": 1}, {"ok": None},
                        {"ok": True, "code": "CHANGED"}, {"ok": False, "code": []}, {"channel": "old"}):
            with self.subTest(changes=changes):
                channel.sock.recv.return_value = json.dumps({**good, **changes}).encode()
                with self.assertRaises(OSError):
                    channel.result()
        for reply in [good, {**good, "ok": False, "code": "INPUT_RESULT_UNKNOWN"}]:
            channel.sock.recv.return_value = json.dumps(reply).encode()
            self.assertEqual(channel.result(), reply)
