#!/usr/bin/env python3
"""RFB proxy in front of `x11vnc -input C`: forwards pixel streams verbatim while executing client key/pointer events
through a normal X11 connection (`XTestGrabControl` left False) so `GrabServer()` holds are never bypassed (Codex screens3, 1)."""
import argparse
import os
import socket
import select
import time
import struct
import sys
import threading

from Xlib import X, XK, display as xdisplay
from Xlib.ext import xtest

LEND_HOLD = 1.5  # a slow client may translate a key after the X server acknowledged its release
MAX_CLIPBOARD_BYTES = 16 * 1024 * 1024


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("rfb eof")
        buf.extend(chunk)
    return bytes(buf)


def negotiate_security(client, upstream):
    # ProtocolVersion (12 bytes each side)
    s_ver = recv_exact(upstream, 12)
    client.sendall(s_ver)
    c_ver = recv_exact(client, 12)
    upstream.sendall(c_ver)
    try:
        minor = int(c_ver[8:11])
    except ValueError:
        minor = 8

    if minor >= 7:
        n_types = recv_exact(upstream, 1)
        count = n_types[0]
        if count == 0:
            rlen = struct.unpack("!I", recv_exact(upstream, 4))[0]
            reason = recv_exact(upstream, rlen)
            client.sendall(n_types + struct.pack("!I", rlen) + reason)
            return False
        types = recv_exact(upstream, count)
        client.sendall(n_types + types)
        chosen = recv_exact(client, 1)
        upstream.sendall(chosen)
        sec_type = chosen[0]
    else:
        sec_bytes = recv_exact(upstream, 4)
        client.sendall(sec_bytes)
        sec_type = struct.unpack("!I", sec_bytes)[0]
        if sec_type == 0:
            rlen = struct.unpack("!I", recv_exact(upstream, 4))[0]
            reason = recv_exact(upstream, rlen)
            client.sendall(struct.pack("!I", rlen) + reason)
            return False

    if sec_type == 2:  # VncAuth: 16B challenge -> 16B response -> 4B status
        challenge = recv_exact(upstream, 16)
        client.sendall(challenge)
        response = recv_exact(client, 16)
        upstream.sendall(response)
        status = recv_exact(upstream, 4)
        client.sendall(status)
        if struct.unpack("!I", status)[0] != 0:
            if minor >= 8:
                rlen_b = recv_exact(upstream, 4)
                rlen = struct.unpack("!I", rlen_b)[0]
                client.sendall(rlen_b + recv_exact(upstream, rlen))
            return False
    elif sec_type == 1:  # None
        if minor >= 8:
            status = recv_exact(upstream, 4)
            client.sendall(status)
            if struct.unpack("!I", status)[0] != 0:
                rlen_b = recv_exact(upstream, 4)
                rlen = struct.unpack("!I", rlen_b)[0]
                client.sendall(rlen_b + recv_exact(upstream, rlen))
                return False
    else:
        return False

    # ClientInit (1B) + ServerInit (24B + name_len)
    c_init = recv_exact(client, 1)
    upstream.sendall(c_init)
    s_init_head = recv_exact(upstream, 24)
    name_len = struct.unpack("!I", s_init_head[20:24])[0]
    name = recv_exact(upstream, name_len)
    client.sendall(s_init_head + name)
    return True


class XInjector:
    """Standard XTEST connection with `GrabControl(False)` so `GrabServer()` safely delays queued user events."""

    def __init__(self, display_name, auth=""):
        if auth:
            os.environ["XAUTHORITY"] = auth
        self.d = xdisplay.Display(display_name)
        xtest.grab_control(self.d, False)
        self.d.sync()
        self.prev_buttons = 0
        self.pressed_keys = set()
        self.borrowed = {}
        self.codes = {}
        self.released = {}

    def expire(self):
        now = time.monotonic()
        for code, deadline in list(self.released.items()):
            if now >= deadline:
                self.restore(code)
                self.released.pop(code, None)

    def wait_input(self, client):
        # Keep a lone release from pinning its borrowed mapping until the next keystroke.
        while self.released:
            self.expire()
            if not self.released or select.select([client], [], [], max(0, min(self.released.values()) - time.monotonic()))[0]:
                break

    def borrow(self, symbol):
        # Reserve an empty non-modifier under the X grab. Never replace a physical or already held key.
        self.d.grab_server()
        try:
            low, high = self.d.display.info.min_keycode, self.d.display.info.max_keycode
            rows = self.d.get_keyboard_mapping(low, high - low + 1)
            taken = {c for row in self.d.get_modifier_mapping() for c in row if c}
            held = self.d.query_keymap()
            for code in range(high, low - 1, -1):
                original = list(rows[code - low])
                if (any(original) or code in taken or code in self.pressed_keys
                        or held[code // 8] & (1 << (code % 8))):
                    continue
                self.d.change_keyboard_mapping(code, [[symbol, symbol]])
                actual = list(self.d.get_keyboard_mapping(code, 1)[0])
                self.borrowed[code] = (original, actual)
                return code
            raise RuntimeError("no free X keycode")
        finally:
            self.d.ungrab_server()
            self.d.sync()

    def restore(self, code):
        if code not in self.borrowed:
            return
        self.d.grab_server()
        try:
            original, actual = self.borrowed[code]
            if list(self.d.get_keyboard_mapping(code, 1)[0]) == actual:
                self.d.change_keyboard_mapping(code, [original])
            self.d.sync()
            del self.borrowed[code]
        finally:
            self.d.ungrab_server()
            self.d.sync()

    def code_for(self, keysym):
        for code in self.released:
            actual = self.borrowed[code][1]
            if actual[0] == keysym and list(self.d.get_keyboard_mapping(code, 1)[0]) == actual:
                return code
        code = self.d.keysym_to_keycode(keysym)
        if not code:
            return self.borrow(keysym)
        # RFB carries the resolved symbol. A French Shift+1 and a US 1 should both produce 1.
        # Keep physical modifiers down for shortcuts and other clients. If the target layout
        # would resolve this key differently, use a code with this symbol on both levels.
        if 0x20 <= keysym <= 0xff or keysym >= 0x01000000:
            mask = self.d.screen().root.query_pointer().mask
            row = self.d.get_keyboard_mapping(code, 1)[0]
            shifted = bool(mask & X.ShiftMask)
            if mask & X.LockMask and keysym <= 0xff and chr(keysym).isalpha():
                shifted = not shifted
            level = int(shifted)
            if level >= len(row) or row[level] != keysym:
                return self.borrow(keysym)
        return code

    def key_event(self, down, keysym):
        if not keysym:
            return
        code = self.codes.get(keysym)
        if down:
            if code is None:
                code = self.code_for(keysym)
                self.codes[keysym] = code
            self.released.pop(code, None)
            self.pressed_keys.add(code)
            xtest.fake_input(self.d, X.KeyPress, code)
            self.d.sync()
        elif code is not None:
            xtest.fake_input(self.d, X.KeyRelease, code)
            self.d.sync()
            del self.codes[keysym]
            self.pressed_keys.discard(code)
            if code in self.borrowed:
                self.released[code] = time.monotonic() + LEND_HOLD

    def pointer_event(self, mask, x, y):
        xtest.fake_input(self.d, X.MotionNotify, x=int(x), y=int(y))
        changed = self.prev_buttons ^ mask
        for bit in range(8):
            flag = 1 << bit
            if changed & flag:
                xtest.fake_input(self.d, X.ButtonPress if (mask & flag) else X.ButtonRelease, bit + 1)
        self.prev_buttons = mask
        self.d.sync()

    def release_all(self):
        try:
            for bit in range(8):
                if self.prev_buttons & (1 << bit):
                    xtest.fake_input(self.d, X.ButtonRelease, bit + 1)
            for code in list(self.pressed_keys):
                xtest.fake_input(self.d, X.KeyRelease, code)
            self.d.sync()
            # Release buttons and keys immediately. Leave only the temporary translations
            # available while readers drain the last queued key events.
            if self.borrowed:
                time.sleep(LEND_HOLD)
            self.pressed_keys.clear()
            self.codes.clear()
            for code in list(self.borrowed):
                self.restore(code)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.d.close()
        except Exception:  # noqa: BLE001
            pass


def pump_upstream_to_client(upstream, client):
    try:
        while True:
            data = upstream.recv(65536)
            if not data:
                break
            client.sendall(data)
    except OSError:
        pass
    finally:
        for s in (client, upstream):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle_client(client, upstream_port, display_name, auth):
    upstream = socket.create_connection(("127.0.0.1", upstream_port), timeout=10)
    upstream.settimeout(None)
    inj = None
    try:
        if not negotiate_security(client, upstream):
            return
        inj = XInjector(display_name, auth)
        t = threading.Thread(target=pump_upstream_to_client, args=(upstream, client), daemon=True)
        t.start()
        while True:
            inj.wait_input(client)
            msg_type_b = recv_exact(client, 1)
            mtype = msg_type_b[0]
            if mtype == 0:  # SetPixelFormat
                upstream.sendall(msg_type_b + recv_exact(client, 19))
            elif mtype == 2:  # SetEncodings
                head = recv_exact(client, 3)
                n_enc = struct.unpack("!H", head[1:3])[0]
                upstream.sendall(msg_type_b + head + recv_exact(client, 4 * n_enc))
            elif mtype == 3:  # FramebufferUpdateRequest
                upstream.sendall(msg_type_b + recv_exact(client, 9))
            elif mtype == 4:  # KeyEvent -> safe XTEST (never forwarded to x11vnc)
                body = recv_exact(client, 7)
                down, _pad, keysym = struct.unpack("!BHI", body)
                inj.key_event(bool(down), keysym)
            elif mtype == 5:  # PointerEvent -> safe XTEST (never forwarded to x11vnc)
                body = recv_exact(client, 5)
                mask, x, y = struct.unpack("!BHH", body)
                inj.pointer_event(mask, x, y)
            elif mtype == 6:  # ClientCutText
                head = recv_exact(client, 7)
                # ExtendedClipboard encodes its payload length as a negative signed integer. Treating that as an
                # unsigned length makes a small capability announcement look like ~4 GiB and blocks every later
                # framebuffer update request on this connection.
                length = abs(struct.unpack("!i", head[3:7])[0])
                if length > MAX_CLIPBOARD_BYTES:
                    return
                upstream.sendall(msg_type_b + head + recv_exact(client, length))
            elif mtype == 248:  # Fence
                head = recv_exact(client, 8)
                length = head[7]
                upstream.sendall(msg_type_b + head + recv_exact(client, length))
            elif mtype == 251:  # SetDesktopSize
                head = recv_exact(client, 7)
                n_screens = head[5]
                upstream.sendall(msg_type_b + head + recv_exact(client, 16 * n_screens))
            elif mtype == 255:  # QEMU client message
                sub = recv_exact(client, 1)
                if sub[0] == 0:  # ExtendedKeyEvent
                    body = recv_exact(client, 10)
                    down, keysym, _keycode = struct.unpack("!HII", body)
                    inj.key_event(bool(down), keysym)
                else:
                    return
            else:
                return
    except (EOFError, OSError):
        pass
    finally:
        if inj is not None:
            inj.release_all()
        for s in (client, upstream):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-port", type=int, required=True)
    ap.add_argument("--upstream-port", type=int, required=True)
    ap.add_argument("--display", required=True)
    ap.add_argument("--auth", default="")
    a = ap.parse_args()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", a.listen_port))
    srv.listen(16)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle_client, args=(conn, a.upstream_port, a.display, a.auth), daemon=True).start()


if __name__ == "__main__":
    main()
