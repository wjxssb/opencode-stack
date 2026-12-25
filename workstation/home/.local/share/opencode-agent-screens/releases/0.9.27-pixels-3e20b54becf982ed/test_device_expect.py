"""Device dispatch needs a frame newer than the last device input."""
import base64
import io
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image
import device_host


class DeviceExpectation(unittest.TestCase):
    def test_a_matching_cached_frame_does_not_authorize_a_changed_device(self):
        cached = Image.new("RGB", (32, 32), (120, 120, 120))
        changed = Image.new("RGB", (32, 32), (255, 0, 0))
        encoded = io.BytesIO()
        changed.save(encoded, format="PNG")
        host = device_host.Host.__new__(device_host.Host)
        host.serial = "test-device"
        host.screen = SimpleNamespace(lock=threading.Lock(), frame=cached, at=3.0, streaming=True, size=cached.size,
                                      put=lambda frame: None)
        host.last_adb_at = 2.0
        host.room, host.info, host.round_face, host.fonts = cached.size, {}, False, None
        host.holder_user = lambda: False
        exp = {"after": 1.0, "patches": [{"box": [0, 0, 32, 32], "rgb_b64": base64.b64encode(cached.tobytes()).decode()}]}
        with mock.patch.object(device_host.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=encoded.getvalue())), \
                mock.patch.object(device_host, "compose", side_effect=lambda room, frame, *a: frame):
            self.assertFalse(host.verify_expect(exp))

    def test_a_fresh_matching_frame_authorizes_a_queued_input(self):
        image = Image.new("RGB", (32, 32), (120, 120, 120))
        encoded = io.BytesIO()
        image.save(encoded, format="PNG")
        host = device_host.Host.__new__(device_host.Host)
        host.serial = "test-device"
        host.screen = SimpleNamespace(lock=threading.Lock(), frame=image, at=3.0, streaming=True, size=image.size,
                                      put=lambda frame: None)
        host.last_adb_at = 2.0
        host.room, host.info, host.round_face, host.fonts = image.size, {}, False, None
        host.holder_user = lambda: False
        exp = {"after": 1.0, "patches": [{"box": [0, 0, 32, 32], "rgb_b64": base64.b64encode(image.tobytes()).decode()}]}
        with mock.patch.object(device_host.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=encoded.getvalue())), \
                mock.patch.object(device_host, "compose", return_value=image):
            self.assertTrue(host.verify_expect(exp))

    def test_a_stale_frame_cannot_authorize_a_queued_input(self):
        image = Image.new("RGB", (32, 32), (120, 120, 120))
        host = device_host.Host.__new__(device_host.Host)
        host.serial = "test-device"
        host.screen = SimpleNamespace(lock=threading.Lock(), frame=image, at=1.0, streaming=True, size=image.size,
                                      put=lambda frame: None)
        host.last_adb_at = 2.0
        host.room, host.info, host.round_face, host.fonts = image.size, {}, False, None
        host.holder_user = lambda: False
        exp = {"after": 1.0, "patches": [{"box": [0, 0, 32, 32], "rgb_b64": base64.b64encode(image.tobytes()).decode()}]}
        with mock.patch.object(device_host.subprocess, "run", side_effect=subprocess.TimeoutExpired("adb", 0.45)), \
                mock.patch.object(device_host, "compose", return_value=image):
            self.assertFalse(host.verify_expect(exp))


if __name__ == "__main__":
    unittest.main()

class PaintedProof(unittest.TestCase):
    def test_annotation_uses_the_painted_timestamp_but_device_pixels_are_fresh(self):
        frame = Image.new("RGB", (64, 64), "white")
        buf = io.BytesIO()
        frame.save(buf, format="PNG")
        host = device_host.Host.__new__(device_host.Host)
        host.serial, host.last_adb_at = "test", 0
        host.room, host.info, host.activity = frame.size, {}, {"ts": 300}
        host.round_face, host.fonts, host.holder_user = False, None, lambda: False
        host.screen = SimpleNamespace(size=frame.size, put=lambda _: None)
        host.painted_overlay = ({"ts": 1, "tap": [32, 32]}, 1.25)
        expected = {"patches": [{"box": [0, 0, 64, 64], "rgb_b64": base64.b64encode(frame.tobytes()).decode()}]}
        with mock.patch.object(device_host.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=buf.getvalue())), \
                mock.patch.object(device_host, "compose", return_value=frame) as draw:
            self.assertTrue(host.verify_expect(expected))
            self.assertEqual(draw.call_args.args[4], host.painted_overlay[0])
            self.assertEqual(draw.call_args.args[-1], 1.25)
