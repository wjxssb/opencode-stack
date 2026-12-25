"""The viewer's clipboard messages must not block later framebuffer requests."""
import socket
import struct
import threading
import unittest
from unittest import mock

import view_rfb_gate


class ClipboardForwarding(unittest.TestCase):
    def forwards_clipboard_then_update(self, length, payload):
        client, gate_client = socket.socketpair()
        gate_upstream, upstream = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(upstream.close)
        upstream.settimeout(2)
        injector = mock.Mock()
        with mock.patch.object(view_rfb_gate.socket, "create_connection", return_value=gate_upstream), \
                mock.patch.object(view_rfb_gate, "negotiate_security", return_value=True), \
                mock.patch.object(view_rfb_gate, "XInjector", return_value=injector):
            thread = threading.Thread(target=view_rfb_gate.handle_client, args=(gate_client, 1, ":test", ""), daemon=True)
            thread.start()
            clipboard = b"\x06\x00\x00\x00" + struct.pack("!i", length) + payload
            update = b"\x03" + b"\x00" * 9
            client.sendall(clipboard + update)
            self.assertEqual(view_rfb_gate.recv_exact(upstream, len(clipboard + update)), clipboard + update)
            client.shutdown(socket.SHUT_RDWR)
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_standard_clipboard_preserves_the_following_frame_request(self):
        self.forwards_clipboard_then_update(5, b"hello")

    def test_extended_clipboard_preserves_the_following_frame_request(self):
        self.forwards_clipboard_then_update(-8, b"12345678")

    def test_oversized_clipboard_is_rejected_without_waiting_for_its_payload(self):
        client, gate_client = socket.socketpair()
        gate_upstream, upstream = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(upstream.close)
        upstream.settimeout(2)
        with mock.patch.object(view_rfb_gate.socket, "create_connection", return_value=gate_upstream), \
                mock.patch.object(view_rfb_gate, "negotiate_security", return_value=True), \
                mock.patch.object(view_rfb_gate, "XInjector", return_value=mock.Mock()):
            thread = threading.Thread(target=view_rfb_gate.handle_client, args=(gate_client, 1, ":test", ""), daemon=True)
            thread.start()
            client.sendall(b"\x06\x00\x00\x00" + struct.pack("!i", -(view_rfb_gate.MAX_CLIPBOARD_BYTES + 1)))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(upstream.recv(1), b"")


if __name__ == "__main__":
    unittest.main()
