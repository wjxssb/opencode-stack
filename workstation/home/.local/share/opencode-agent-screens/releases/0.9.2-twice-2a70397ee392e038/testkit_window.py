#!/usr/bin/env python3
"""A window for the tests that says what reaches it: one line of JSON per event in LOG, and it changes its colour with
every press. A right press opens a menu over it (a window its program manages itself, as toolkits do), a middle press a
dialog that is transient for it.

  testkit_window.py TITLE RRGGBB LOG [WIDTHxHEIGHT] [--tick] [--class=NAME] [--startup=ID] [--role=ROLE] [--close-on-press]
                    [--transient-for=WINDOW]

--class: what it says it is (WM_CLASS), --startup: what it was started for (_NET_STARTUP_ID), --close-on-press: it is gone
with the first press in it.
"""
import json
import os
import select
import sys
import time


def main():
    from Xlib import X, XK, Xatom, display
    title, colour, log = sys.argv[1], int(sys.argv[2], 16), open(sys.argv[3], "a", buffering=1)
    size = next((tuple(int(v) for v in a.split("x")) for a in sys.argv[4:] if "x" in a and a[0].isdigit()), (600, 400))
    tick = "--tick" in sys.argv
    option = lambda name: next((a.split("=", 1)[1] for a in sys.argv[4:] if a.startswith(f"--{name}=")), None)   # noqa: E731
    d = display.Display()
    root = d.screen().root
    masks = (X.ButtonPressMask | X.ButtonReleaseMask | X.PointerMotionMask | X.KeyPressMask | X.KeyReleaseMask |
             X.StructureNotifyMask | X.ExposureMask | X.FocusChangeMask)
    w = root.create_window(40, 40, *size, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent,
                           background_pixel=colour, event_mask=masks)
    w.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, title.encode())
    w.set_wm_name(title.encode("ascii", "replace").decode())        # (the old name of it holds no other letters)
    w.set_wm_class((option("class") or "testkit").lower(), option("class") or "Testkit")
    if option("startup"):
        w.change_property(d.intern_atom("_NET_STARTUP_ID"), d.intern_atom("UTF8_STRING"), 8, option("startup").encode())
    if option("role"):
        w.change_property(d.intern_atom("WM_WINDOW_ROLE"), Xatom.STRING, 8, option("role").encode())
    if option("transient-for"):
        w.set_wm_transient_for(d.create_resource_object("window", int(option("transient-for"), 0)))
    w.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
    w.set_wm_protocols([d.intern_atom("WM_DELETE_WINDOW")])
    w.map()
    d.flush()
    others, shown, n, ticked, stale = {}, colour, 0, 0.0, False
    low, high = d.display.info.min_keycode, d.display.info.max_keycode

    def say(**record):
        log.write(json.dumps({"t": time.time(), **record}, ensure_ascii=False) + "\n")

    def paint(window, pixel):
        window.change_attributes(background_pixel=pixel)
        window.clear_area(0, 0, 0, 0)
        d.flush()

    def another(kind, x, y):
        pixel = 0x22AA22 if kind == "menu" else 0xAA22AA
        o = root.create_window(x, y, 160, 120, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent,
                               background_pixel=pixel, event_mask=X.ButtonPressMask | X.KeyPressMask,
                               override_redirect=1 if kind == "menu" else 0)
        if kind == "dialog":
            o.set_wm_transient_for(w)
            o.set_wm_name(title.encode("ascii", "replace").decode() + " dialog")
            o.set_wm_normal_hints(flags=1 << 0, x=x, y=y)
        o.map()
        d.flush()
        others[o.id] = (o, kind)

    say(what="start", wid=w.id)
    while True:
        if not d.pending_events():
            select.select([d.fileno()], [], [], 0.05)
            if tick and time.time() - ticked > 0.05:
                ticked = time.time()
                n += 1
                paint(w, (colour + n * 0x010101) & 0xFFFFFF)
            if not d.pending_events():
                continue
        e = d.next_event()
        where = others.get(e.window.id, (None, "window"))[1] if hasattr(e, "window") else "window"
        if e.type == X.ButtonPress:
            say(what="press", where=where, button=e.detail, x=e.event_x, y=e.event_y, state=e.state)
            if "--close-on-press" in sys.argv:
                w.destroy()
                d.sync()
                return
            if where == "menu":
                others.pop(e.window.id)[0].destroy()
                d.flush()
            elif where == "window" and e.detail in (1, 3, 2):
                n += 1
                shown = (colour ^ 0x404040) if n % 2 else colour
                paint(w, shown)
                if e.detail == 3:
                    another("menu", e.root_x, e.root_y)
                elif e.detail == 2:
                    another("dialog", e.root_x, e.root_y)
        elif e.type == X.ButtonRelease:
            say(what="release", where=where, button=e.detail, x=e.event_x, y=e.event_y, state=e.state)
        elif e.type == X.MotionNotify:
            say(what="move", where=where, x=e.event_x, y=e.event_y, state=e.state)
        elif e.type in (X.KeyPress, X.KeyRelease):
            if stale:                   # read once, however often it changed (a program may change it all the time)
                stale = False
                d._update_keymap(low, high - low + 1)
            index = 1 if e.state & X.ShiftMask else 0
            sym = d.keycode_to_keysym(e.detail, index) or d.keycode_to_keysym(e.detail, 0)
            char = chr(sym - 0x01000000) if sym >= 0x01000000 else chr(sym) if 0x20 <= sym <= 0xFF else \
                XK.keysym_to_string(sym) or next((k[3:] for k in dir(XK) if k.startswith("XK_") and getattr(XK, k) == sym), hex(sym))
            say(what="key" if e.type == X.KeyPress else "keyup", where=where, char=char, state=e.state)
        elif e.type == X.MappingNotify:
            stale = True
        elif e.type == X.ConfigureNotify and e.window.id == w.id:
            say(what="size", width=e.width, height=e.height)
        elif e.type == X.ClientMessage:
            say(what="close")
            return
        elif e.type in (X.FocusIn, X.FocusOut):
            say(what="focus" if e.type == X.FocusIn else "blur")


if __name__ == "__main__":
    main()
