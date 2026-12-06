#!/usr/bin/env python3
"""A program for the tests that does to its X server (DISPLAY) what an untrusted one may: hold it, flood everybody with news,
offer text without an end. It writes READY into FILE once it has begun.

  testkit_rogue.py grab SECONDS [FILE]       XGrabServer, kept for that long
  testkit_rogue.py keymap SECONDS [FILE]     the keyboard map changed all the time (told to every client of the server)
  testkit_rogue.py flap SECONDS [FILE]       a window of its own (as a menu is) mapped, unmapped and renamed all the time
  testkit_rogue.py offer BYTES [FILE]        owns PRIMARY and CLIPBOARD and hands out that much text, whoever asks
"""
import struct
import sys
import time


def ready(path):
    if path:
        with open(path, "w") as f:
            f.write("READY")


def main():
    from Xlib import X, Xatom, display
    from Xlib.protocol import event
    what, amount = sys.argv[1], float(sys.argv[2])
    path = sys.argv[3] if len(sys.argv) > 3 else None
    d = display.Display()
    root = d.screen().root
    end = time.time() + amount
    if what == "grab":
        d.grab_server()
        d.sync()
        ready(path)
        time.sleep(amount)
    elif what == "keymap":
        low = d.display.info.max_keycode - 20
        ready(path)
        n = 0
        while time.time() < end:
            for _ in range(200):
                n += 1
                d.change_keyboard_mapping(low + n % 8, [[0x01000000 + 0x4E00 + n % 5000] * 2])
            d.flush()
    elif what == "flap":
        w = root.create_window(10, 10, 300, 200, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent,
                               background_pixel=0x555555, override_redirect=1)
        d.sync()
        ready(path)
        # As fast as the X server takes it: the requests packed once and written again and again (X11 protocol: MapWindow 8,
        # UnmapWindow 10, ChangeProperty 18). A window of its own that no window manager looks after, as a menu is.
        name, utf8 = d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING")
        once = b""
        for n in range(2):
            title = f"flap-{n:03}".encode()
            once += struct.pack("<BxHI", 8, 2, w.id) + struct.pack("<BxHI", 10, 2, w.id)
            once += struct.pack("<BBHIIIBxxxI", 18, 0, 6 + len(title) // 4, w.id, name, utf8, 8, len(title)) + title
        sock = d.display.socket
        sock.setblocking(True)
        many = once * 200
        while time.time() < end:
            sock.sendall(many)
    elif what == "offer":
        size = int(amount)
        w = root.create_window(-9, -9, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent)
        for name in ("PRIMARY", "CLIPBOARD"):
            w.set_selection_owner(d.intern_atom(name), X.CurrentTime)
        d.sync()
        ready(path)
        text, sending = b"0123456789abcdef" * (1 << 12), {}            # 64 KB at a time, as large selections are handed over
        while True:
            e = d.next_event()
            if e.type == X.PropertyNotify and e.state == X.PropertyDelete and (e.window.id, e.atom) in sending:
                target, kind, left = sending[e.window.id, e.atom]
                piece = text[:min(len(text), left)]                     # the last one is empty: that was all
                target.change_property(e.atom, kind, 8, piece)
                sending[e.window.id, e.atom][2] = left - len(piece)
                if not piece:
                    del sending[e.window.id, e.atom]
                d.flush()
                continue
            if e.type != X.SelectionRequest:
                continue
            target = e.requestor
            if e.target == d.intern_atom("TARGETS"):
                target.change_property(e.property, Xatom.ATOM, 32, [d.intern_atom("UTF8_STRING")])
            elif size <= len(text):
                target.change_property(e.property, e.target, 8, text[:size])
            else:
                target.change_attributes(event_mask=X.PropertyChangeMask)
                target.change_property(e.property, d.intern_atom("INCR"), 32, [size])
                sending[target.id, e.property] = [target, e.target, size]
            target.send_event(event.SelectionNotify(time=e.time, requestor=target, selection=e.selection, target=e.target,
                                                    property=e.property))
            d.flush()

if __name__ == "__main__":
    main()
